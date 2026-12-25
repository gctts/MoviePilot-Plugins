"""MDC-NG Webhook 门控 + CloudDrive2 上传任务实时监控与防抖状态机。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from threading import Event, RLock, Thread
from time import monotonic
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from grpc import RpcError, StatusCode
except ImportError:  # pragma: no cover - 仅在未安装 grpc 的本地单测环境兜底
    RpcError = Exception  # type: ignore[assignment]
    StatusCode = None  # type: ignore[assignment]


# CloudDrive2 UploadFileInfo.Status 枚举值（对照 clouddrive.proto）
STATUS_WAIT_PREPROCESS = 0
STATUS_PREPROCESSING = 1
STATUS_CANCELLED = 2
STATUS_TRANSFER = 3
STATUS_PAUSE = 4
STATUS_FINISH = 5
STATUS_SKIPPED = 6
STATUS_INQUEUE = 7
STATUS_IGNORED = 8
STATUS_ERROR = 9
STATUS_FATAL_ERROR = 10

ACTIVE_STATUS_CODES = {
    STATUS_WAIT_PREPROCESS,
    STATUS_PREPROCESSING,
    STATUS_TRANSFER,
    STATUS_PAUSE,
    STATUS_INQUEUE,
}
TERMINAL_NON_SUCCESS_CODES = {
    STATUS_CANCELLED,
    STATUS_SKIPPED,
    STATUS_IGNORED,
    STATUS_ERROR,
    STATUS_FATAL_ERROR,
}

# UploadFileInfo.OperatorType 枚举值
OPERATOR_BACKUP_FILE = 2

# CloudDrivePushMessage.MessageType 枚举值
PUSH_TYPE_UPLOADER_COUNT = 1
PUSH_TYPE_FORCE_EXIT = 3
PUSH_TYPE_FILE_SYSTEM_CHANGE = 4

# FileSystemChange.ChangeType 枚举值
FS_CHANGE_CREATE = 0
FS_CHANGE_DELETE = 1
FS_CHANGE_RENAME = 2

DEFAULT_GRPC_OPTIONS: Tuple[Tuple[str, Any], ...] = (
    ("grpc.keepalive_time_ms", 30000),
    ("grpc.keepalive_timeout_ms", 10000),
    ("grpc.keepalive_permit_without_calls", True),
    ("grpc.http2.max_pings_without_data", 0),
)


def normalize_cloud_path(path: str) -> str:
    """标准化网盘路径为以 `/` 开头、无末尾 `/`（根目录除外）的 POSIX 形式。"""
    cleaned = str(path or "").strip().replace("\\", "/")
    if not cleaned:
        return ""
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    if not cleaned.startswith("/"):
        cleaned = f"/{cleaned}"
    if len(cleaned) > 1:
        cleaned = cleaned.rstrip("/")
    return cleaned


def parse_watch_dirs(raw_dirs: str | Sequence[str] | None) -> List[str]:
    """解析多行、分号或逗号分隔的监控目录列表。"""
    if not raw_dirs:
        return []
    if isinstance(raw_dirs, str):
        parts = [
            line.strip()
            for line in raw_dirs.replace(";", "\n").splitlines()
        ]
    else:
        parts = [str(item).strip() for item in raw_dirs]
    seen = set()
    result: List[str] = []
    for item in parts:
        norm = normalize_cloud_path(item)
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def path_matches_watch_dirs(path: str, watch_dirs: Sequence[str]) -> bool:
    """判断路径是否命中任一监控目录（未配置监控目录时默认全部命中）。"""
    norm_path = normalize_cloud_path(path)
    if not norm_path:
        return False
    if not watch_dirs:
        return True
    for watch_dir in watch_dirs:
        if watch_dir == "/":
            return True
        if norm_path == watch_dir or norm_path.startswith(f"{watch_dir}/"):
            return True
    return False


def classify_upload_status(status_enum: Any, status_text: Any) -> str:
    """将 CloudDrive2 上传任务状态归类为 active / finish / failed / unknown。"""
    text = str(status_text or "").strip().lower()
    if text:
        if text in ("finish", "finished", "completed", "done", "已完成", "完成"):
            return "finish"
        if text in (
            "cancelled",
            "canceled",
            "skipped",
            "ignored",
            "error",
            "fatalerror",
            "fatal_error",
            "failed",
            "已取消",
            "已跳过",
            "已忽略",
            "错误",
            "失败",
        ):
            return "failed"
        if text in (
            "waitforpreprocessing",
            "preprocessing",
            "transfer",
            "transferring",
            "uploading",
            "pause",
            "paused",
            "inqueue",
            "queued",
            "排队中",
            "传输中",
            "上传中",
            "预处理中",
            "已暂停",
        ):
            return "active"

    try:
        code = int(status_enum)
    except (TypeError, ValueError):
        return "unknown"

    if code == STATUS_FINISH:
        return "finish"
    if code in TERMINAL_NON_SUCCESS_CODES:
        return "failed"
    if code in ACTIVE_STATUS_CODES:
        return "active"
    return "unknown"


def is_backup_operator(operator_type: Any) -> bool:
    """判断上传任务是否由 CloudDrive2 备份任务发起。"""
    if isinstance(operator_type, str):
        return operator_type.strip().lower() in ("backupfile", "backup", "2")
    try:
        return int(operator_type) == OPERATOR_BACKUP_FILE
    except (TypeError, ValueError):
        return False


def is_permission_denied_error(error: Exception) -> bool:
    """识别 gRPC PERMISSION_DENIED 错误。"""
    code_fn = getattr(error, "code", None)
    if callable(code_fn):
        try:
            code = code_fn()
            if StatusCode is not None and code == StatusCode.PERMISSION_DENIED:
                return True
            if "PERMISSION_DENIED" in str(code):
                return True
        except Exception:
            pass
    msg = str(error).lower()
    return "permission_denied" in msg or "permission required" in msg


def is_cancelled_error(error: Exception) -> bool:
    """识别 gRPC CANCELLED 错误（通常由主动停机取消流导致）。"""
    code_fn = getattr(error, "code", None)
    if callable(code_fn):
        try:
            code = code_fn()
            if StatusCode is not None and code == StatusCode.CANCELLED:
                return True
            if "CANCELLED" in str(code):
                return True
        except Exception:
            pass
    return False


def clean_api_token(raw_token: str) -> str:
    """清理 API 令牌首尾空白及误粘贴的 Bearer 前缀。"""
    token = str(raw_token or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def format_bytes(size_bytes: int) -> str:
    """将字节数格式化为易读大小（KB/MB/GB）。"""
    size = float(max(0, int(size_bytes or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.2f} TB"


@dataclass
class MdcMonitorConfig:
    """MDC-NG → CloudDrive2 → CMS 监控配置。"""

    host: str = "10.10.10.50"
    port: str = "19798"
    api_token: str = ""
    username: str = ""
    password: str = ""
    watch_dirs: List[str] = field(
        default_factory=lambda: ["/459T/Cloud-Media-SynC/Media_115_Strm/9KG"]
    )
    initial_wait_seconds: int = 15
    debounce_seconds: int = 20
    max_wait_seconds: int = 7200
    trigger_on_max_wait_timeout: bool = True
    poll_interval: int = 3
    active_recheck_seconds: int = 10
    only_backup: bool = False
    watch_fs_change: bool = True
    require_webhook: bool = True
    retry_delay_seconds: int = 15
    max_retries: int = 3

    def __post_init__(self) -> None:
        self.api_token = clean_api_token(self.api_token)
        self.initial_wait_seconds = max(0, int(self.initial_wait_seconds))
        self.debounce_seconds = max(1, int(self.debounce_seconds))
        self.max_wait_seconds = max(0, int(self.max_wait_seconds))
        self.poll_interval = max(1, int(self.poll_interval))
        self.active_recheck_seconds = max(3, int(self.active_recheck_seconds))

    @property
    def address(self) -> str:
        host = (self.host or "127.0.0.1").strip()
        port = str(self.port or "19798").strip()
        if ":" in host and not host.startswith("["):
            return host
        return f"{host}:{port}"

    @property
    def auth_mode(self) -> str:
        if (self.api_token or "").strip():
            return "API 令牌"
        if (self.username or "").strip():
            return "账号密码"
        return "未配置"


@dataclass
class DispatchPayload:
    """触发 CMS 增量同步的批次上下文。"""

    batch_id: int
    reason: str  # "webhook_cd2_done" | "webhook_timeout_fallback" | "cd2_only" | "manual"
    webhook_count: int
    webhook_summaries: List[str]
    uploaded_files: List[str]
    failed_files: List[str]
    active_at_trigger: int
    waited_seconds: float
    triggered_at: str


class WebhookGatedTracker:
    """
    MDC-NG Webhook 门控 + CloudDrive2 上传完成防抖状态机（纯内存、线程安全、便于单元测试）。

    核心状态流转：
    1. 默认（`require_webhook=True`）时，仅靠 CD2 自身上传不会触发 CMS；
       必须先收到至少一次 MDC-NG Webhook（调用 `arm_webhook`），系统进入武装等待态。
    2. 进入武装态后：
       - 先满足 `initial_wait_seconds`（距离最后一次 Webhook 到达的初始观察期），
         给 CD2 挂载层留足时间将 MDC-NG 刚写入的文件刷入上传队列；
       - 只要匹配目录在 CD2 中仍有活跃上传任务（`active_tasks` 非空），绝对禁止触发，
         并持续刷新 `last_activity_ts`；
       - 期间如再次收到 MDC-NG Webhook，合并进同一批次并重置初始观察期与静默计时；
       - 当 `active_tasks` 归零，且距离最后一次上传活动/文件变动/Webhook 已超过 `debounce_seconds`
         （同时满足 `initial_wait_seconds`），才允许进入触发前队列二次复核并通知 CMS。
    3. 极端兜底：若武装等待总时长超过 `max_wait_seconds`（>0），即使仍有僵死活跃任务，
       也可按 `trigger_on_max_wait_timeout` 选择兜底触发一次 CMS 或放弃本批并复位。
    """

    def __init__(
        self,
        watch_dirs: Sequence[str],
        *,
        initial_wait_seconds: int = 15,
        debounce_seconds: int = 20,
        max_wait_seconds: int = 7200,
        trigger_on_max_wait_timeout: bool = True,
        only_backup: bool = False,
        watch_fs_change: bool = True,
        require_webhook: bool = True,
        retry_delay_seconds: int = 15,
        max_retries: int = 3,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._lock = RLock()
        self._watch_dirs = parse_watch_dirs(list(watch_dirs))
        self._initial_wait_seconds = max(0, int(initial_wait_seconds))
        self._debounce_seconds = max(1, int(debounce_seconds))
        self._max_wait_seconds = max(0, int(max_wait_seconds))
        self._trigger_on_max_wait_timeout = bool(trigger_on_max_wait_timeout)
        self._only_backup = bool(only_backup)
        self._watch_fs_change = bool(watch_fs_change)
        self._require_webhook = bool(require_webhook)
        self._retry_delay_seconds = max(3, int(retry_delay_seconds))
        self._max_retries = max(0, int(max_retries))
        self._clock = clock

        self._batch_seq: int = 0
        self._armed: bool = False
        self._armed_since_ts: float = 0.0
        self._last_webhook_ts: float = 0.0
        self._webhook_count: int = 0
        self._webhook_summaries: List[str] = []

        self._active_tasks: Dict[str, str] = {}
        self._completed_files: Dict[str, str] = {}
        self._failed_files: Dict[str, str] = {}
        self._last_activity_ts: float = 0.0
        self._next_retry_ts: float = 0.0
        self._retry_count: int = 0
        self._dispatching: bool = False
        self._need_immediate_recheck: bool = False
        self._recent_events: Deque[str] = deque(maxlen=50)

    def _matches_upload_item(self, dest_path: str, operator_type: Any) -> bool:
        if self._only_backup and not is_backup_operator(operator_type):
            return False
        return path_matches_watch_dirs(dest_path, self._watch_dirs)

    def arm_webhook(self, summary: str = "MDC-NG 刮削完成") -> Dict[str, Any]:
        """收到 MDC-NG Webhook 回调：武装等待态（或合并进当前未触发批次）。"""
        now = self._clock()
        clean_summary = str(summary or "MDC-NG 刮削完成").strip()
        with self._lock:
            is_new_batch = not self._armed
            if is_new_batch:
                self._batch_seq += 1
                self._armed = True
                self._armed_since_ts = now
                self._webhook_count = 0
                self._webhook_summaries = []
                self._completed_files.clear()
                self._failed_files.clear()
                self._retry_count = 0
                self._next_retry_ts = 0.0
            self._webhook_count += 1
            if clean_summary:
                self._webhook_summaries.append(clean_summary)
                if len(self._webhook_summaries) > 20:
                    self._webhook_summaries = self._webhook_summaries[-20:]
            self._last_webhook_ts = now
            self._last_activity_ts = now
            self._next_retry_ts = 0.0
            self._retry_count = 0
            self._need_immediate_recheck = True
            return {
                "batch_id": self._batch_seq,
                "is_new_batch": is_new_batch,
                "webhook_count": self._webhook_count,
                "active_count": len(self._active_tasks),
            }

    def consume_immediate_recheck_flag(self) -> bool:
        """检查并清除“刚收到 Webhook 需立刻查询 CD2 队列”的标记。"""
        with self._lock:
            flag = self._need_immediate_recheck
            self._need_immediate_recheck = False
            return flag

    def cancel_armed_batch(self) -> bool:
        """手动取消当前等待中的 Webhook 批次。"""
        with self._lock:
            if not self._armed and not self._completed_files:
                return False
            self._armed = False
            self._armed_since_ts = 0.0
            self._last_webhook_ts = 0.0
            self._webhook_count = 0
            self._webhook_summaries = []
            self._completed_files.clear()
            self._failed_files.clear()
            self._retry_count = 0
            self._next_retry_ts = 0.0
            self._need_immediate_recheck = False
            return True

    def handle_upload_info(
        self,
        *,
        key: str,
        dest_path: str,
        status_enum: Any,
        status_text: Any,
        operator_type: Any = 0,
        error_message: str = "",
    ) -> Optional[str]:
        """处理单条 CD2 UploadFileInfo 状态推送。"""
        norm_path = normalize_cloud_path(dest_path)
        if not self._matches_upload_item(norm_path, operator_type):
            return None

        task_key = str(key or norm_path)
        state = classify_upload_status(status_enum, status_text)
        now = self._clock()

        with self._lock:
            if state == "active":
                self._active_tasks[task_key] = norm_path
                self._last_activity_ts = now
                self._next_retry_ts = 0.0
                return "active"

            if state == "finish":
                self._active_tasks.pop(task_key, None)
                if self._armed or not self._require_webhook:
                    self._completed_files[task_key] = norm_path
                self._last_activity_ts = now
                self._next_retry_ts = 0.0
                self._retry_count = 0
                return "finish"

            if state == "failed":
                self._active_tasks.pop(task_key, None)
                if self._armed or not self._require_webhook:
                    err_label = f"{norm_path} ({error_message})" if error_message else norm_path
                    self._failed_files[task_key] = err_label
                self._last_activity_ts = now
                return "failed"

        return None

    def handle_upload_count_zero(self) -> int:
        """处理 CD2 推送 uploadCount == 0：将残留活跃任务归档为已完成。"""
        now = self._clock()
        with self._lock:
            if not self._active_tasks:
                return 0
            moved = len(self._active_tasks)
            for k, path in self._active_tasks.items():
                if self._armed or not self._require_webhook:
                    self._completed_files[k] = path
            self._active_tasks.clear()
            self._last_activity_ts = now
            self._next_retry_ts = 0.0
            self._retry_count = 0
            return moved

    def handle_fs_change(
        self,
        *,
        change_type: Any,
        is_directory: bool,
        path: str,
        new_path: str = "",
    ) -> bool:
        """处理 CD2 FileSystemChange 推送：武装态下捕获目录新文件/重命名，刷新防抖计时。"""
        if not self._watch_fs_change or is_directory:
            return False
        try:
            ctype = int(change_type)
        except (TypeError, ValueError):
            return False
        if ctype not in (FS_CHANGE_CREATE, FS_CHANGE_RENAME):
            return False

        target = normalize_cloud_path(new_path if ctype == FS_CHANGE_RENAME and new_path else path)
        if not path_matches_watch_dirs(target, self._watch_dirs):
            return False

        now = self._clock()
        with self._lock:
            if self._require_webhook and not self._armed:
                return False
            if target in self._completed_files.values():
                return False
            self._completed_files[f"fs:{target}"] = target
            self._last_activity_ts = now
            self._next_retry_ts = 0.0
            self._retry_count = 0
        return True

    def reconcile_upload_snapshot(self, upload_files: Iterable[Any]) -> Dict[str, int]:
        """用一次 GetUploadFileList 全量快照与状态机对账。"""
        now = self._clock()
        seen_active: Dict[str, str] = {}
        seen_finish: Dict[str, str] = {}
        seen_failed: Dict[str, str] = {}

        for item in upload_files:
            dest_path = normalize_cloud_path(getattr(item, "destPath", "") or "")
            operator_type = getattr(item, "operatorType", 0)
            if not self._matches_upload_item(dest_path, operator_type):
                continue
            key = str(getattr(item, "key", "") or dest_path)
            s_enum = getattr(item, "statusEnum", 0)
            s_text = getattr(item, "status", "")
            state = classify_upload_status(s_enum, s_text)
            if state == "active":
                seen_active[key] = dest_path
            elif state == "finish":
                seen_finish[key] = dest_path
            elif state == "failed":
                err_msg = str(getattr(item, "errorMessage", "") or "").strip()
                seen_failed[key] = f"{dest_path} ({err_msg})" if err_msg else dest_path

        promoted = 0
        with self._lock:
            prev_active = dict(self._active_tasks)
            self._active_tasks = dict(seen_active)
            record_completions = self._armed or not self._require_webhook

            for old_key, old_path in prev_active.items():
                if old_key not in seen_active and old_key not in seen_failed:
                    if record_completions:
                        self._completed_files[old_key] = old_path
                    promoted += 1

            if record_completions:
                for k, path in seen_finish.items():
                    if k not in self._completed_files:
                        self._completed_files[k] = path
                        promoted += 1
                for k, label in seen_failed.items():
                    if k in prev_active:
                        self._failed_files[k] = label

            if seen_active or promoted > 0:
                self._last_activity_ts = now
                self._next_retry_ts = 0.0
                if promoted > 0:
                    self._retry_count = 0

        return {
            "active": len(seen_active),
            "promoted": promoted,
        }

    def needs_recheck(self, recheck_seconds: float) -> bool:
        """判断是否需要主动对账（存在活跃任务或已武装等待中且超过对账间隔）。"""
        now = self._clock()
        with self._lock:
            if self._dispatching:
                return False
            if not self._active_tasks and not self._armed:
                return False
            return (now - self._last_activity_ts) >= max(1.0, float(recheck_seconds))

    def _is_max_wait_exceeded_locked(self, now: float) -> bool:
        if not self._armed or self._max_wait_seconds <= 0 or self._armed_since_ts <= 0:
            return False
        return (now - self._armed_since_ts) >= self._max_wait_seconds

    def ready_reason(self) -> Optional[str]:
        """
        检查是否满足通知 CMS 的条件。

        返回 None 表示继续等待；返回非空字符串表示触发原因：
        - `"webhook_cd2_done"`: 已收到 Webhook、CD2 队列为空、满足初始观察期与静默防抖；
        - `"webhook_timeout_fallback"`: 武装等待超过 `max_wait_seconds` 且允许超时兜底触发；
        - `"webhook_timeout_abort"`: 武装等待超过 `max_wait_seconds` 且配置为放弃；
        - `"cd2_only"`: 未开启 Webhook 门控模式下，CD2 独立完成静默防抖。
        """
        now = self._clock()
        with self._lock:
            if self._dispatching:
                return None
            if self._next_retry_ts and now < self._next_retry_ts:
                return None

            if self._armed:
                if self._is_max_wait_exceeded_locked(now):
                    return (
                        "webhook_timeout_fallback"
                        if self._trigger_on_max_wait_timeout
                        else "webhook_timeout_abort"
                    )
                if self._active_tasks:
                    return None
                if (now - self._last_webhook_ts) < self._initial_wait_seconds:
                    return None
                if (now - self._last_activity_ts) < self._debounce_seconds:
                    return None
                return "webhook_cd2_done"

            if not self._require_webhook:
                if self._active_tasks or not self._completed_files:
                    return None
                if (now - self._last_activity_ts) < self._debounce_seconds:
                    return None
                return "cd2_only"

            return None

    def begin_dispatch(self, *, force_reason: Optional[str] = None) -> Optional[DispatchPayload]:
        """锁定当前批次并生成触发载荷。"""
        now = self._clock()
        with self._lock:
            reason = force_reason or self.ready_reason()
            if not reason:
                return None
            if reason == "webhook_timeout_abort":
                self.cancel_armed_batch()
                return None
            self._dispatching = True
            waited = max(0.0, now - self._armed_since_ts) if self._armed_since_ts > 0 else 0.0
            return DispatchPayload(
                batch_id=self._batch_seq,
                reason=reason,
                webhook_count=self._webhook_count,
                webhook_summaries=list(self._webhook_summaries),
                uploaded_files=list(dict.fromkeys(self._completed_files.values())),
                failed_files=list(dict.fromkeys(self._failed_files.values())),
                active_at_trigger=len(self._active_tasks),
                waited_seconds=round(waited, 1),
                triggered_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )

    def finish_dispatch(self, payload: DispatchPayload, success: bool) -> None:
        """结束一次通知：成功则清理本批次状态（保留通知期间新到来的 Webhook/文件）；失败则安排重试。"""
        now = self._clock()
        with self._lock:
            self._dispatching = False
            if success:
                # 若发送 CMS 请求期间又有新 Webhook 到来，则继续保留 armed 状态等待下一轮
                has_newer_webhook = (
                    self._armed and self._webhook_count > payload.webhook_count
                )
                if not has_newer_webhook:
                    self._armed = False
                    self._armed_since_ts = 0.0
                    self._last_webhook_ts = 0.0
                    self._webhook_count = 0
                    self._webhook_summaries = []
                else:
                    self._webhook_count -= payload.webhook_count
                    self._webhook_summaries = self._webhook_summaries[
                        len(payload.webhook_summaries) :
                    ]
                    self._armed_since_ts = self._last_webhook_ts

                notified_files = set(payload.uploaded_files)
                self._completed_files = {
                    k: v
                    for k, v in self._completed_files.items()
                    if v not in notified_files
                }
                notified_fails = set(payload.failed_files)
                self._failed_files = {
                    k: v
                    for k, v in self._failed_files.items()
                    if v not in notified_fails
                }
                self._retry_count = 0
                self._next_retry_ts = 0.0
            else:
                self._retry_count += 1
                if self._retry_count > self._max_retries:
                    self._armed = False
                    self._armed_since_ts = 0.0
                    self._last_webhook_ts = 0.0
                    self._webhook_count = 0
                    self._webhook_summaries = []
                    self._completed_files.clear()
                    self._failed_files.clear()
                    self._retry_count = 0
                    self._next_retry_ts = 0.0
                else:
                    self._next_retry_ts = now + self._retry_delay_seconds

    def snapshot_status(self) -> Dict[str, Any]:
        """返回只读运行状态快照（供详情页与 API 展示）。"""
        now = self._clock()
        with self._lock:
            active_cnt = len(self._active_tasks)
            remaining = 0.0
            stage = "空闲（等待 MDC-NG 回调）"
            if self._dispatching:
                stage = "正在通知 CMS 增量同步"
            elif self._armed:
                if active_cnt > 0:
                    stage = f"等待 CD2 上传完成（活跃 {active_cnt} 个）"
                else:
                    rem_init = max(0.0, self._initial_wait_seconds - (now - self._last_webhook_ts))
                    rem_deb = max(0.0, self._debounce_seconds - (now - self._last_activity_ts))
                    remaining = max(rem_init, rem_deb)
                    if remaining > 0:
                        stage = f"CD2 队列已空，静默防抖倒计时 ({remaining:.0f}s)"
                    else:
                        stage = "准备复核队列并触发 CMS"
            elif not self._require_webhook:
                if active_cnt > 0:
                    stage = f"CD2 活跃上传中（{active_cnt} 个）"
                elif self._completed_files:
                    remaining = max(0.0, self._debounce_seconds - (now - self._last_activity_ts))
                    stage = f"静默防抖倒计时 ({remaining:.0f}s)"
                else:
                    stage = "空闲（监听 CD2 上传）"

            waited = max(0.0, now - self._armed_since_ts) if (self._armed and self._armed_since_ts > 0) else 0.0
            return {
                "stage": stage,
                "armed": self._armed,
                "batch_id": self._batch_seq,
                "webhook_count": self._webhook_count,
                "webhook_summaries": list(self._webhook_summaries)[-5:],
                "active_count": active_cnt,
                "active_files": list(self._active_tasks.values())[:8],
                "completed_count": len(self._completed_files),
                "completed_files": list(dict.fromkeys(self._completed_files.values()))[:5],
                "failed_count": len(self._failed_files),
                "waited_seconds": round(waited, 1),
                "debounce_remaining_secs": round(remaining, 1),
                "retry_count": self._retry_count,
                "dispatching": self._dispatching,
            }


class MdcCd2Monitor:
    """后台监控 CloudDrive2 上传任务，并在 MDC-NG 回调 + CD2 上传完成后触发 CMS 增量同步。"""

    def __init__(
        self,
        config: MdcMonitorConfig,
        on_trigger: Callable[[DispatchPayload], bool],
        logger: Any,
        client_factory: Optional[Callable[[MdcMonitorConfig], Any]] = None,
    ) -> None:
        self._config = config
        self._on_trigger = on_trigger
        self._logger = logger
        self._client_factory = client_factory or self._default_create_client

        self._tracker = WebhookGatedTracker(
            watch_dirs=config.watch_dirs,
            initial_wait_seconds=config.initial_wait_seconds,
            debounce_seconds=config.debounce_seconds,
            max_wait_seconds=config.max_wait_seconds,
            trigger_on_max_wait_timeout=config.trigger_on_max_wait_timeout,
            only_backup=config.only_backup,
            watch_fs_change=config.watch_fs_change,
            require_webhook=config.require_webhook,
            retry_delay_seconds=config.retry_delay_seconds,
            max_retries=config.max_retries,
        )

        self._stop_event = Event()
        self._state_lock = RLock()
        self._active_stream: Any = None
        self._active_client: Any = None
        self._stream_thread: Optional[Thread] = None
        self._dispatch_thread: Optional[Thread] = None

        self._mode: str = "未启动"
        self._last_error: str = ""
        self._last_connected_at: str = ""
        self._can_query_transfer_tasks: bool = True
        self._last_logged_active_count: Optional[int] = None

    @staticmethod
    def _default_create_client(config: MdcMonitorConfig) -> Any:
        from clouddrive2_client import CloudDriveClient

        client = CloudDriveClient(config.address, options=DEFAULT_GRPC_OPTIONS)
        token = (config.api_token or "").strip()
        if token:
            client.jwt_token = token
            return client

        username = (config.username or "").strip()
        password = config.password or ""
        if not username or not password:
            client.close()
            raise RuntimeError("请填写 CloudDrive2 API 令牌，或填写用户名与密码")

        try:
            if not client.authenticate(username, password):
                raise RuntimeError("CloudDrive2 用户名或密码认证失败")
        except Exception:
            client.close()
            raise
        return client

    @staticmethod
    def _empty_pb() -> Any:
        from google.protobuf import empty_pb2

        return empty_pb2.Empty()

    @staticmethod
    def _authorized_metadata(client: Any) -> List[Tuple[str, str]]:
        creator = getattr(client, "_create_authorized_metadata", None)
        if callable(creator):
            return creator()
        token = getattr(client, "jwt_token", None)
        return [("authorization", f"Bearer {token}")] if token else []

    def receive_webhook(self, summary: str = "MDC-NG 刮削完成") -> Dict[str, Any]:
        """接收 MDC-NG Webhook 回调并激活本轮 CD2 上传监控等待。"""
        info = self._tracker.arm_webhook(summary)
        self._logger.info(
            f"[MDC-CD2联动] 收到 MDC-NG 回调（批次 #{info['batch_id']}，累计 {info['webhook_count']} 次）："
            f"{summary}；开始等待 CD2({self._config.address}) 上传完成并静默"
        )
        return info

    def cancel_pending(self) -> bool:
        """手动取消当前等待中的批次。"""
        ok = self._tracker.cancel_armed_batch()
        if ok:
            self._logger.info("[MDC-CD2联动] 已手动取消当前等待中的同步批次")
        return ok

    def test_connection(self) -> Dict[str, Any]:
        """主动检测目标 CloudDrive2 连通性及 API 权限。"""
        result: Dict[str, Any] = {
            "ok": False,
            "address": self._config.address,
            "auth_mode": self._config.auth_mode,
            "system_ready": False,
            "can_get_upload_list": False,
            "can_push_message": False,
            "active_upload_count": 0,
            "matched_active_count": 0,
            "message": "",
        }
        client = None
        try:
            client = self._client_factory(self._config)
            md = self._authorized_metadata(client)
            sys_info = client.stub.GetSystemInfo(self._empty_pb(), metadata=md, timeout=8)
            result["system_ready"] = bool(getattr(sys_info, "SystemReady", True))

            missing_perms: List[str] = []
            try:
                ul = client.get_upload_file_list(get_all=True)
                result["can_get_upload_list"] = True
                files = list(getattr(ul, "uploadFiles", None) or [])
                result["active_upload_count"] = int(getattr(ul, "totalCount", len(files)) or len(files))
                matched = 0
                for item in files:
                    dp = normalize_cloud_path(getattr(item, "destPath", "") or "")
                    st = classify_upload_status(getattr(item, "statusEnum", 0), getattr(item, "status", ""))
                    if st == "active" and path_matches_watch_dirs(dp, self._config.watch_dirs):
                        matched += 1
                result["matched_active_count"] = matched
            except Exception as err:
                if is_permission_denied_error(err):
                    missing_perms.append("获取传输任务(allow_get_transfer_tasks)")
                else:
                    raise

            try:
                stream = client.stub.PushMessage(self._empty_pb(), metadata=md, timeout=1.5)
                try:
                    next(iter(stream))
                except StopIteration:
                    pass
                result["can_push_message"] = True
            except Exception as err:
                if is_permission_denied_error(err):
                    missing_perms.append("推送消息(allow_push_message)")
                else:
                    code_fn = getattr(err, "code", None)
                    code = code_fn() if callable(code_fn) else None
                    if (StatusCode is not None and code == StatusCode.DEADLINE_EXCEEDED) or (
                        "DEADLINE_EXCEEDED" in str(code)
                    ):
                        result["can_push_message"] = True
                    else:
                        result["can_push_message"] = False

            result["ok"] = result["can_get_upload_list"] or result["can_push_message"]
            if missing_perms:
                result["message"] = (
                    f"已连接 CD2({self._config.address})，但缺少权限：{', '.join(missing_perms)}。"
                    "请在 CloudDrive2 → API 令牌 中补齐权限。"
                )
            else:
                result["message"] = (
                    f"连接正常（{self._config.address} / {self._config.auth_mode}），"
                    f"实时推送与上传队列查询权限就绪，当前总队列：{result['active_upload_count']}，"
                    f"命中监控目录活跃任务：{result['matched_active_count']}"
                )
        except Exception as err:
            result["message"] = f"连接 CloudDrive2({self._config.address}) 失败：{type(err).__name__}: {err}"
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        return result

    def start(self) -> None:
        """启动实时监听与门控分发后台线程。"""
        with self._state_lock:
            if self._stream_thread and self._stream_thread.is_alive():
                return
            self._stop_event.clear()
            self._mode = "正在连接"
            self._last_error = ""
            self._stream_thread = Thread(
                target=self._watch_loop,
                name="mdc-cd2-watch",
                daemon=True,
            )
            self._dispatch_thread = Thread(
                target=self._dispatch_loop,
                name="mdc-cd2-dispatch",
                daemon=True,
            )
            self._stream_thread.start()
            self._dispatch_thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """停止后台线程并释放 gRPC 连接。"""
        self._stop_event.set()
        self._close_active_client()
        with self._state_lock:
            self._mode = "已停止"
        for t in (self._stream_thread, self._dispatch_thread):
            if t and t.is_alive():
                t.join(timeout=timeout)
        self._stream_thread = None
        self._dispatch_thread = None

    def _set_status(self, mode: str, error: str = "") -> None:
        with self._state_lock:
            self._mode = mode
            self._last_error = error
            if not error and ("实时" in mode or "轮询" in mode):
                self._last_connected_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _close_active_client(self) -> None:
        with self._state_lock:
            stream = self._active_stream
            client = self._active_client
            self._active_stream = None
            self._active_client = None
        if stream is not None:
            cancel = getattr(stream, "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception:
                    pass
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _consume_push_message(self, msg: Any) -> None:
        mtype = int(getattr(msg, "messageType", -1))
        if mtype == PUSH_TYPE_UPLOADER_COUNT:
            status = getattr(msg, "transferTaskStatus", None)
            if status is None:
                return
            changes = getattr(status, "uploadFileStatusChanges", None) or []
            for item in changes:
                self._tracker.handle_upload_info(
                    key=getattr(item, "key", ""),
                    dest_path=getattr(item, "destPath", ""),
                    status_enum=getattr(item, "statusEnum", 0),
                    status_text=getattr(item, "status", ""),
                    operator_type=getattr(item, "operatorType", 0),
                    error_message=getattr(item, "errorMessage", ""),
                )
            if int(getattr(status, "uploadCount", 0) or 0) == 0:
                moved = self._tracker.handle_upload_count_zero()
                if moved > 0:
                    self._logger.info(
                        f"[MDC-CD2联动] CD2 上传队列已清空（归档 {moved} 个任务），进入静默防抖倒计时"
                    )
        elif mtype == PUSH_TYPE_FILE_SYSTEM_CHANGE:
            fs = getattr(msg, "fileSystemChange", None)
            if fs is None:
                return
            matched = self._tracker.handle_fs_change(
                change_type=getattr(fs, "changeType", -1),
                is_directory=bool(getattr(fs, "isDirectory", False)),
                path=getattr(fs, "path", ""),
                new_path=getattr(fs, "newPath", ""),
            )
            if matched:
                target = getattr(fs, "newPath", "") or getattr(fs, "path", "")
                self._logger.debug(f"[MDC-CD2联动] 捕获目录新文件写入：{target}")
        elif mtype == PUSH_TYPE_FORCE_EXIT:
            self._logger.warning("[MDC-CD2联动] 收到 CloudDrive2 退出/重启通知，准备重连")

    def _run_push_stream(self, client: Any) -> bool:
        md = self._authorized_metadata(client)
        try:
            stream = client.stub.PushMessage(self._empty_pb(), metadata=md)
            with self._state_lock:
                self._active_stream = stream
            self._set_status("实时流监听中 (PushMessage)")
            self._logger.info(
                f"[MDC-CD2联动] 已建立 CloudDrive2 实时推送流：{self._config.address}（{self._config.auth_mode}）"
            )
            for msg in stream:
                if self._stop_event.is_set():
                    break
                self._consume_push_message(msg)
            return True
        except Exception as err:
            if self._stop_event.is_set() or is_cancelled_error(err):
                return True
            if is_permission_denied_error(err):
                self._logger.warning(
                    "[MDC-CD2联动] 当前令牌未开启推送消息权限(allow_push_message)，自动降级为轮询监控"
                )
                return False
            raise

    def _run_poll_loop(self, client: Any) -> None:
        interval = max(1, int(self._config.poll_interval))
        self._set_status(f"轮询监听中 (每 {interval} 秒)")
        self._logger.info(f"[MDC-CD2联动] 启动轮询监听模式，间隔 {interval} 秒")
        while not self._stop_event.is_set():
            res = client.get_upload_file_list(get_all=True)
            files = getattr(res, "uploadFiles", None) or []
            self._tracker.reconcile_upload_snapshot(files)
            self._stop_event.wait(interval)

    def _watch_loop(self) -> None:
        backoff = 3
        prefer_push = True
        while not self._stop_event.is_set():
            try:
                client = self._client_factory(self._config)
                with self._state_lock:
                    self._active_client = client
                backoff = 3

                if prefer_push:
                    ok = self._run_push_stream(client)
                    if not ok:
                        prefer_push = False
                        self._run_poll_loop(client)
                else:
                    self._run_poll_loop(client)
            except Exception as err:
                if self._stop_event.is_set() or is_cancelled_error(err):
                    break
                if is_permission_denied_error(err):
                    msg = (
                        "CloudDrive2 令牌权限不足：请在 CD2 API 令牌中开启 "
                        "「获取传输任务」与「推送消息」权限"
                    )
                    self._set_status("权限不足", msg)
                    self._logger.error(f"[MDC-CD2联动] {msg}")
                    backoff = 30
                else:
                    msg = f"{type(err).__name__}: {err}"
                    self._set_status(f"连接中断，{backoff}秒后重连", msg)
                    self._logger.warning(
                        f"[MDC-CD2联动] gRPC 连接中断（{backoff}s 后重试）：{msg}"
                    )
            finally:
                self._close_active_client()

            if not self._stop_event.is_set():
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2, 60)

    def _query_upload_files(self) -> List[Any]:
        with self._state_lock:
            shared_client = self._active_client
        if shared_client is not None:
            try:
                res = shared_client.get_upload_file_list(get_all=True)
                return list(getattr(res, "uploadFiles", None) or [])
            except Exception as err:
                if is_permission_denied_error(err):
                    raise
                self._logger.debug(
                    f"[MDC-CD2联动] 复用长连接查询队列失败，回退临时连接：{type(err).__name__}"
                )

        temp_client = None
        try:
            temp_client = self._client_factory(self._config)
            res = temp_client.get_upload_file_list(get_all=True)
            return list(getattr(res, "uploadFiles", None) or [])
        finally:
            if temp_client is not None:
                try:
                    temp_client.close()
                except Exception:
                    pass

    def _verify_queue_idle(self, *, reason: str = "pre_trigger") -> bool:
        """通过 GetUploadFileList 复核 CD2 上传队列是否已全部清零。"""
        if not self._can_query_transfer_tasks:
            return True
        try:
            files = self._query_upload_files()
            diff = self._tracker.reconcile_upload_snapshot(files)
            active = diff["active"]
            promoted = diff["promoted"]
            if active > 0:
                if reason in ("pre_trigger", "webhook_arrived"):
                    self._logger.info(
                        f"[MDC-CD2联动] 队列核查（{reason}）：当前仍有 {active} 个活跃上传任务，继续等待"
                    )
                    self._last_logged_active_count = active
                elif self._last_logged_active_count != active:
                    self._logger.info(
                        f"[MDC-CD2联动] 活跃上传对账：当前仍有 {active} 个任务传输中，继续等待"
                    )
                    self._last_logged_active_count = active
                return False

            self._last_logged_active_count = None
            if promoted > 0:
                self._logger.info(
                    f"[MDC-CD2联动] 队列对账：CD2 上传队列已清空（归档 {promoted} 个已完成任务），进入防抖倒计时"
                )
            return True
        except Exception as err:
            if is_permission_denied_error(err):
                self._can_query_transfer_tasks = False
                self._logger.warning(
                    "[MDC-CD2联动] 当前令牌未开启获取传输任务权限(allow_get_transfer_tasks)，"
                    "将仅依赖实时推送事件判断"
                )
            else:
                self._logger.warning(
                    f"[MDC-CD2联动] 复核 CD2 上传队列失败（按当前状态放行）：{type(err).__name__}"
                )
            return True

    def _dispatch_loop(self) -> None:
        recheck_secs = self._config.active_recheck_seconds
        while not self._stop_event.is_set():
            try:
                if self._tracker.consume_immediate_recheck_flag():
                    self._verify_queue_idle(reason="webhook_arrived")
                elif self._tracker.needs_recheck(recheck_secs):
                    self._verify_queue_idle(reason="active_recheck")

                reason = self._tracker.ready_reason()
                if reason == "webhook_timeout_abort":
                    self._logger.warning(
                        f"[MDC-CD2联动] 等待 CD2 上传超过最大时长 ({self._config.max_wait_seconds}s)，已按配置放弃本批次"
                    )
                    self._tracker.cancel_armed_batch()
                elif reason is not None:
                    if reason != "webhook_timeout_fallback":
                        if not self._verify_queue_idle(reason="pre_trigger"):
                            self._stop_event.wait(1.0)
                            continue
                    payload = self._tracker.begin_dispatch(force_reason=reason)
                    if payload is not None:
                        success = False
                        try:
                            success = bool(self._on_trigger(payload))
                        except Exception as err:
                            self._logger.error(
                                f"[MDC-CD2联动] 调用 CMS 回调异常：{type(err).__name__}"
                            )
                        finally:
                            self._tracker.finish_dispatch(payload, success=success)
            except Exception as err:
                self._logger.error(f"[MDC-CD2联动] 分发线程异常：{type(err).__name__}: {err}")
            self._stop_event.wait(1.0)

    def get_status(self) -> Dict[str, Any]:
        with self._state_lock:
            status = {
                "mode": self._mode,
                "address": self._config.address,
                "auth_mode": self._config.auth_mode,
                "last_connected_at": self._last_connected_at,
                "last_error": self._last_error,
                "watch_dirs": list(self._config.watch_dirs),
                "initial_wait_seconds": self._config.initial_wait_seconds,
                "debounce_seconds": self._config.debounce_seconds,
                "max_wait_seconds": self._config.max_wait_seconds,
                "require_webhook": self._config.require_webhook,
            }
        status.update(self._tracker.snapshot_status())
        return status
