"""CloudDrive2 上传任务实时监控与防抖状态机。"""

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
    """解析多行或逗号分隔的监控目录列表。"""
    if not raw_dirs:
        return []
    if isinstance(raw_dirs, str):
        parts = [line.strip() for line in raw_dirs.replace(";", "\n").splitlines()]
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
    """
    将 CloudDrive2 上传任务状态归类为 active / finish / failed / unknown。

    protobuf 中枚举默认值 0 对应 WaitforPreprocessing，因此同时参考 status 文本兜底。
    """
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


@dataclass
class MonitorConfig:
    """CloudDrive2 监控器运行配置。"""

    host: str = "10.10.10.40"
    port: str = "19798"
    api_token: str = ""
    username: str = ""
    password: str = ""
    watch_dirs: List[str] = field(
        default_factory=lambda: ["/459T/Cloud-Media-SynC/待整理文件夹"]
    )
    debounce_seconds: int = 10
    multi_debounce_seconds: int = 120
    poll_interval: int = 3
    active_recheck_seconds: int = 0
    only_backup: bool = False
    watch_fs_change: bool = True
    retry_delay_seconds: int = 15
    max_retries: int = 3

    def __post_init__(self) -> None:
        self.api_token = clean_api_token(self.api_token)
        self.debounce_seconds = max(1, int(self.debounce_seconds))
        self.multi_debounce_seconds = max(
            self.debounce_seconds, int(self.multi_debounce_seconds)
        )

    @property
    def effective_active_recheck_seconds(self) -> int:
        if self.active_recheck_seconds > 0:
            return max(1, int(self.active_recheck_seconds))
        return max(15, int(self.poll_interval) * 5)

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
class BatchPayload:
    """待通知 CMS 的批次摘要。"""

    keys: List[str]
    files: List[str]
    triggered_at: str


@dataclass(frozen=True)
class UploadTaskOutcome:
    """单个上传任务在 CloudDrive2 结束后的最终结果（区分秒传/流量上传/失败/跳过）。"""

    dest_path: str
    status: str  # "秒传成功" | "流量上传" | "上传失败" | "CD2跳过" | "已取消"
    size: int = 0
    transfer_seconds: float = 0.0
    detail: str = ""


def format_bytes(size_bytes: int) -> str:
    """将字节数格式化为易读大小（KB/MB/GB）。"""
    size = float(max(0, int(size_bytes or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.2f} TB"


def classify_upload_transfer_mode(
    *,
    size: int,
    saw_transfer: bool,
    transfer_seconds: float,
    partial_progress_count: int,
) -> Tuple[str, str]:
    """
    根据上传过程特征区分「秒传成功」与「流量上传」。

    - 未进入 Transfer 阶段直接完成 → 秒传成功；
    - 进入了 Transfer 但持续极短（大文件 >=20MB 在 3 秒内完成且无持续分片进度，或小文件 <=1.5s 无部分字节进度）→ 秒传成功；
    - 经过实质分片传输或传输耗时明显 → 流量上传（并附平均速率）。
    """
    size_text = format_bytes(size) if size > 0 else ""
    secs = max(0.0, float(transfer_seconds))

    is_rapid = False
    if not saw_transfer:
        is_rapid = True
    elif partial_progress_count == 0 and (
        (size >= 20 * 1024 * 1024 and secs <= 3.0) or secs <= 1.5
    ):
        is_rapid = True
    elif size >= 200 * 1024 * 1024 and secs <= 2.5:
        # 200MB 以上文件 2.5 秒内完成（> 80 MB/s），几乎必为秒传
        is_rapid = True

    if is_rapid:
        parts = [p for p in [size_text, "115秒传"] if p]
        if secs > 0:
            parts.append(f"耗时 {secs:.1f}s")
        return "秒传成功", " · ".join(parts)

    parts = [p for p in [size_text, "流量上传"] if p]
    if secs > 0:
        parts.append(f"耗时 {secs:.1f}s")
        if size > 0:
            speed = size / secs
            parts.append(f"{format_bytes(int(speed))}/s")
    return "流量上传", " · ".join(parts)


@dataclass
class _UploadTrace:
    """内部追踪单个活跃上传任务的字节进度与传输耗时。"""

    dest_path: str
    first_seen_ts: float
    size: int = 0
    saw_transfer: bool = False
    transfer_started_ts: Optional[float] = None
    max_partial_bytes: int = 0
    partial_progress_count: int = 0


class UploadDebounceTracker:
    """
    上传完成批次聚合与防抖状态机（纯内存、线程安全、便于单元测试）。

    核心规则：
    1. 只要命中监控目录的任务处于活跃状态，则标记活跃并不断刷新最后活动时间，不允许触发。
    2. 任务变为 Finish，或曾经活跃且在队列清空/列表消失时（兼容 115 秒传未发 Finish 场景），
       计入 completed_files 并刷新最后活动时间。
    3. 仅当 active_tasks 为空、completed_files 非空、且距离 last_activity_ts 超过 debounce_seconds 时，
       才允许进入触发流程。
    4. 通知成功后仅移除本次快照包含的 key，避免请求期间新到来的文件被误清空。
    """

    def __init__(
        self,
        watch_dirs: Sequence[str],
        debounce_seconds: int = 10,
        multi_debounce_seconds: Optional[int] = None,
        only_backup: bool = False,
        watch_fs_change: bool = True,
        retry_delay_seconds: int = 15,
        max_retries: int = 3,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._lock = RLock()
        self._watch_dirs = parse_watch_dirs(list(watch_dirs))
        self._debounce_seconds = max(1, int(debounce_seconds))
        self._multi_debounce_seconds = (
            max(self._debounce_seconds, int(multi_debounce_seconds))
            if multi_debounce_seconds is not None
            else self._debounce_seconds
        )
        self._only_backup = bool(only_backup)
        self._watch_fs_change = bool(watch_fs_change)
        self._retry_delay_seconds = max(3, int(retry_delay_seconds))
        self._max_retries = max(0, int(max_retries))
        self._clock = clock

        self._active_tasks: Dict[str, str] = {}
        self._completed_files: Dict[str, str] = {}
        self._task_traces: Dict[str, _UploadTrace] = {}
        self._emitted_outcomes: Deque[UploadTaskOutcome] = deque(maxlen=200)
        self._batch_multi_episode: bool = False
        self._batch_multi_reason: str = ""
        self._last_activity_ts: float = 0.0
        self._next_retry_ts: float = 0.0
        self._retry_count: int = 0
        self._dispatching: bool = False

    def pop_outcomes(self) -> List[UploadTaskOutcome]:
        """取出待回填的上传任务终态结果列表。"""
        with self._lock:
            items = list(self._emitted_outcomes)
            self._emitted_outcomes.clear()
            return items

    def _update_trace(
        self,
        task_key: str,
        norm_path: str,
        *,
        size: int,
        transferred_bytes: int,
        is_transfer_phase: bool,
        now: float,
    ) -> _UploadTrace:
        trace = self._task_traces.get(task_key)
        if trace is None:
            trace = _UploadTrace(dest_path=norm_path, first_seen_ts=now, size=max(0, size))
            self._task_traces[task_key] = trace
        else:
            if norm_path:
                trace.dest_path = norm_path
            if size > trace.size:
                trace.size = size
        if is_transfer_phase:
            if not trace.saw_transfer:
                trace.saw_transfer = True
                trace.transfer_started_ts = now
            if 0 < transferred_bytes < trace.size:
                if transferred_bytes > trace.max_partial_bytes:
                    trace.max_partial_bytes = transferred_bytes
                    trace.partial_progress_count += 1
        return trace

    def _record_finish_outcome(
        self,
        task_key: str,
        norm_path: str,
        *,
        size: int = 0,
        now: float,
    ) -> None:
        trace = self._task_traces.pop(task_key, None)
        final_size = max(size, trace.size if trace else 0)
        saw_transfer = trace.saw_transfer if trace else False
        transfer_secs = (
            max(0.0, now - trace.transfer_started_ts)
            if (trace and trace.transfer_started_ts is not None)
            else 0.0
        )
        partial_cnt = trace.partial_progress_count if trace else 0
        status_label, detail = classify_upload_transfer_mode(
            size=final_size,
            saw_transfer=saw_transfer,
            transfer_seconds=transfer_secs,
            partial_progress_count=partial_cnt,
        )
        self._emitted_outcomes.append(
            UploadTaskOutcome(
                dest_path=norm_path,
                status=status_label,
                size=final_size,
                transfer_seconds=round(transfer_secs, 2),
                detail=detail,
            )
        )

    def _record_failed_outcome(
        self,
        task_key: str,
        norm_path: str,
        *,
        status_enum: Any,
        status_text: Any,
        error_message: str,
        size: int = 0,
    ) -> None:
        trace = self._task_traces.pop(task_key, None)
        final_size = max(size, trace.size if trace else 0)
        text = str(status_text or "").strip().lower()
        try:
            code = int(status_enum)
        except (TypeError, ValueError):
            code = -1

        if code == STATUS_CANCELLED or text in ("cancelled", "canceled", "已取消"):
            label = "已取消"
            detail = error_message or "CD2 上传任务已取消"
        elif code in (STATUS_SKIPPED, STATUS_IGNORED) or text in (
            "skipped",
            "ignored",
            "已跳过",
            "已忽略",
        ):
            label = "CD2跳过"
            detail = error_message or "CD2 已跳过（目标已存在或被规则忽略）"
        else:
            label = "上传失败"
            detail = f"CD2上传失败：{error_message}" if error_message else "CD2上传失败"

        self._emitted_outcomes.append(
            UploadTaskOutcome(
                dest_path=norm_path,
                status=label,
                size=final_size,
                detail=detail,
            )
        )

    def _auto_upgrade_multi_if_needed(self) -> None:
        """若本批次累计出现 >= 2 个不同目标文件，自动升级为多集长静默模式。"""
        if self._batch_multi_episode:
            return
        if self._multi_debounce_seconds <= self._debounce_seconds:
            return
        distinct_files = set(self._completed_files.values()) | set(
            self._active_tasks.values()
        )
        if len(distinct_files) >= 2:
            self._batch_multi_episode = True
            self._batch_multi_reason = f"批次累计 {len(distinct_files)} 个文件"

    def mark_multi_episode(self, reason: str = "多集/整部剧") -> bool:
        """
        主动将当前（或即将开始的）上传批次标记为多集长静默模式。

        返回 True 表示本次首次触发模式切换（便于去重打印日志）。
        """
        with self._lock:
            changed = not self._batch_multi_episode
            self._batch_multi_episode = True
            if reason and (changed or not self._batch_multi_reason):
                self._batch_multi_reason = reason
            if self._completed_files or self._active_tasks:
                self._last_activity_ts = self._clock()
            return changed

    def current_debounce_seconds(self) -> int:
        """返回当前批次实际生效的静默等待秒数。"""
        with self._lock:
            if self._batch_multi_episode:
                return self._multi_debounce_seconds
            return self._debounce_seconds

    def _matches_upload_item(self, dest_path: str, operator_type: Any) -> bool:
        if self._only_backup and not is_backup_operator(operator_type):
            return False
        return path_matches_watch_dirs(dest_path, self._watch_dirs)

    def handle_upload_info(
        self,
        key: str,
        dest_path: str,
        status_enum: Any,
        status_text: Any = "",
        operator_type: Any = 0,
        size: int = 0,
        transferred_bytes: int = 0,
        error_message: str = "",
    ) -> Optional[str]:
        """处理单条 UploadFileInfo 变更，返回处理动作名（active/finish/failed/None）。"""
        norm_path = normalize_cloud_path(dest_path)
        if not self._matches_upload_item(norm_path, operator_type):
            return None

        task_key = str(key or norm_path)
        state = classify_upload_status(status_enum, status_text)
        now = self._clock()
        try:
            int_size = int(size or 0)
            int_transferred = int(transferred_bytes or 0)
        except (TypeError, ValueError):
            int_size, int_transferred = 0, 0

        text_low = str(status_text or "").strip().lower()
        try:
            code_num = int(status_enum)
        except (TypeError, ValueError):
            code_num = -1
        is_transfer_phase = code_num == STATUS_TRANSFER or text_low in (
            "transfer",
            "transferring",
            "uploading",
            "传输中",
            "上传中",
        )

        with self._lock:
            if state == "active":
                self._active_tasks[task_key] = norm_path
                self._update_trace(
                    task_key,
                    norm_path,
                    size=int_size,
                    transferred_bytes=int_transferred,
                    is_transfer_phase=is_transfer_phase,
                    now=now,
                )
                self._auto_upgrade_multi_if_needed()
                self._last_activity_ts = now
                self._next_retry_ts = 0.0
                return "active"
            if state == "finish":
                self._active_tasks.pop(task_key, None)
                self._completed_files[task_key] = norm_path
                self._record_finish_outcome(
                    task_key, norm_path, size=int_size, now=now
                )
                self._auto_upgrade_multi_if_needed()
                self._last_activity_ts = now
                self._next_retry_ts = 0.0
                self._retry_count = 0
                return "finish"
            if state == "failed":
                self._active_tasks.pop(task_key, None)
                self._record_failed_outcome(
                    task_key,
                    norm_path,
                    status_enum=status_enum,
                    status_text=status_text,
                    error_message=str(error_message or "").strip(),
                    size=int_size,
                )
                if self._completed_files:
                    self._last_activity_ts = now
                return "failed"
        return None

    def handle_upload_count_zero(self) -> int:
        """
        当收到全局 uploadCount == 0 时，将残留的本地活跃任务视为已结束离队。

        返回转换计入 completed_files 的任务数。
        """
        now = self._clock()
        promoted = 0
        with self._lock:
            if self._active_tasks:
                for key, path in list(self._active_tasks.items()):
                    self._completed_files[key] = path
                    self._record_finish_outcome(key, path, now=now)
                    promoted += 1
                self._active_tasks.clear()
                self._last_activity_ts = now
                self._next_retry_ts = 0.0
                self._retry_count = 0
        return promoted

    def handle_fs_change(
        self,
        change_type: Any,
        is_directory: bool,
        path: str,
        new_path: str = "",
    ) -> bool:
        """处理 FileSystemChange 事件，作为 115 秒传与网盘移入的双保险。"""
        if not self._watch_fs_change or self._only_backup or is_directory:
            return False

        try:
            ctype = int(change_type)
        except (TypeError, ValueError):
            return False

        target = ""
        if ctype == FS_CHANGE_CREATE:
            target = normalize_cloud_path(path)
        elif ctype == FS_CHANGE_RENAME:
            target = normalize_cloud_path(new_path)
        else:
            return False

        if not path_matches_watch_dirs(target, self._watch_dirs):
            return False

        now = self._clock()
        with self._lock:
            # 若同一目标路径已由 UploadFileInfo 记录为完成，忽略重复的目录变更推送，避免重置静默防抖计时器
            if target in self._completed_files.values():
                return False
            self._completed_files[f"fs:{target}"] = target
            self._auto_upgrade_multi_if_needed()
            self._last_activity_ts = now
            self._next_retry_ts = 0.0
            self._retry_count = 0
        return True

    def reconcile_upload_snapshot(self, upload_files: Iterable[Any]) -> Dict[str, int]:
        """
        用一次全量 GetUploadFileList 快照与本地状态对账（用于轮询模式或触发前复核）。

        - 列表中仍处于活跃态的匹配任务：更新到 active_tasks 并刷新 last_activity_ts。
        - 列表中处于 Finish 的匹配任务：记录到 completed_files。
        - 之前在 active_tasks 中，但本次快照里已经彻底消失的任务：视为上传完成离队并计入 completed_files。
        """
        now = self._clock()
        seen_active: Dict[str, str] = {}
        seen_active_meta: Dict[str, Tuple[int, int, bool]] = {}
        seen_finish: Dict[str, Tuple[str, int]] = {}
        seen_failed: Dict[str, Tuple[str, Any, Any, str, int]] = {}

        for item in upload_files:
            dest_path = normalize_cloud_path(getattr(item, "destPath", "") or "")
            operator_type = getattr(item, "operatorType", 0)
            if not self._matches_upload_item(dest_path, operator_type):
                continue
            key = str(getattr(item, "key", "") or dest_path)
            s_enum = getattr(item, "statusEnum", 0)
            s_text = getattr(item, "status", "")
            state = classify_upload_status(s_enum, s_text)
            try:
                sz = int(getattr(item, "size", 0) or 0)
                tr = int(getattr(item, "transferedBytes", 0) or 0)
            except (TypeError, ValueError):
                sz, tr = 0, 0

            if state == "active":
                seen_active[key] = dest_path
                t_low = str(s_text or "").strip().lower()
                is_tr = (int(s_enum) == STATUS_TRANSFER if str(s_enum).isdigit() else False) or t_low in (
                    "transfer",
                    "transferring",
                    "uploading",
                    "传输中",
                    "上传中",
                )
                seen_active_meta[key] = (sz, tr, is_tr)
            elif state == "finish":
                seen_finish[key] = (dest_path, sz)
            elif state == "failed":
                seen_failed[key] = (
                    dest_path,
                    s_enum,
                    s_text,
                    str(getattr(item, "errorMessage", "") or "").strip(),
                    sz,
                )

        promoted = 0
        with self._lock:
            prev_active = dict(self._active_tasks)
            self._active_tasks = dict(seen_active)

            for key, path in seen_active.items():
                sz, tr, is_tr = seen_active_meta[key]
                self._update_trace(
                    key,
                    path,
                    size=sz,
                    transferred_bytes=tr,
                    is_transfer_phase=is_tr,
                    now=now,
                )

            # 之前活跃、如今既不在活跃态也不在失败态的任务，视作已传完离队
            for old_key, old_path in prev_active.items():
                if old_key not in seen_active and old_key not in seen_failed:
                    self._completed_files[old_key] = old_path
                    self._record_finish_outcome(old_key, old_path, now=now)
                    promoted += 1

            for key, (path, sz) in seen_finish.items():
                if key not in self._completed_files:
                    self._completed_files[key] = path
                    self._record_finish_outcome(key, path, size=sz, now=now)
                    promoted += 1

            for key, (path, s_enum, s_text, err_msg, sz) in seen_failed.items():
                if key in prev_active or key in self._task_traces:
                    self._record_failed_outcome(
                        key,
                        path,
                        status_enum=s_enum,
                        status_text=s_text,
                        error_message=err_msg,
                        size=sz,
                    )

            if seen_active or promoted > 0:
                self._auto_upgrade_multi_if_needed()
                self._last_activity_ts = now
                self._next_retry_ts = 0.0
                if promoted > 0:
                    self._retry_count = 0

        return {
            "active": len(seen_active),
            "promoted": promoted,
        }

    def needs_active_recheck(self, stale_seconds: float) -> bool:
        """当存在活跃任务且超过指定秒数未收到推送更新时，主动对账防止状态卡死。"""
        now = self._clock()
        with self._lock:
            if self._dispatching or not self._active_tasks:
                return False
            return (now - self._last_activity_ts) >= max(1.0, float(stale_seconds))

    def ready_to_dispatch(self) -> bool:
        """检查当前是否满足静默防抖与重试时间，可以准备通知 CMS。"""
        now = self._clock()
        with self._lock:
            if self._dispatching:
                return False
            if self._active_tasks or not self._completed_files:
                return False
            if self._next_retry_ts and now < self._next_retry_ts:
                return False
            target_debounce = (
                self._multi_debounce_seconds
                if self._batch_multi_episode
                else self._debounce_seconds
            )
            return (now - self._last_activity_ts) >= target_debounce

    def begin_dispatch(self) -> Optional[BatchPayload]:
        """锁定并取出当前批次快照准备发送。"""
        with self._lock:
            if not self.ready_to_dispatch():
                return None
            self._dispatching = True
            keys = list(self._completed_files.keys())
            files = list(dict.fromkeys(self._completed_files.values()))
            return BatchPayload(
                keys=keys,
                files=files,
                triggered_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )

    def finish_dispatch(self, payload: BatchPayload, success: bool) -> None:
        """结束一次通知：成功则移除已通知 key 并在队列清空时复位多集标记；失败则保留批次重试。"""
        now = self._clock()
        with self._lock:
            self._dispatching = False
            if success:
                for key in payload.keys:
                    self._completed_files.pop(key, None)
                self._retry_count = 0
                self._next_retry_ts = 0.0
                if not self._completed_files and not self._active_tasks:
                    self._batch_multi_episode = False
                    self._batch_multi_reason = ""
            else:
                self._retry_count += 1
                if self._retry_count > self._max_retries:
                    for key in payload.keys:
                        self._completed_files.pop(key, None)
                    self._retry_count = 0
                    self._next_retry_ts = 0.0
                    if not self._completed_files and not self._active_tasks:
                        self._batch_multi_episode = False
                        self._batch_multi_reason = ""
                else:
                    self._next_retry_ts = now + self._retry_delay_seconds

    def snapshot_status(self) -> Dict[str, Any]:
        """返回供详情页展示的只读状态快照。"""
        now = self._clock()
        with self._lock:
            effective_debounce = (
                self._multi_debounce_seconds
                if self._batch_multi_episode
                else self._debounce_seconds
            )
            remaining = 0.0
            if self._completed_files and not self._active_tasks:
                remaining = max(0.0, effective_debounce - (now - self._last_activity_ts))
            return {
                "active_count": len(self._active_tasks),
                "active_files": list(self._active_tasks.values())[:5],
                "pending_count": len(self._completed_files),
                "pending_files": list(dict.fromkeys(self._completed_files.values()))[:5],
                "debounce_mode": "多集长静默" if self._batch_multi_episode else "单集快速",
                "effective_debounce_seconds": effective_debounce,
                "multi_reason": self._batch_multi_reason,
                "debounce_remaining_secs": round(remaining, 1),
                "retry_count": self._retry_count,
                "dispatching": self._dispatching,
            }


class CloudDriveUploadMonitor:
    """CloudDrive2 上传任务后台监听器（gRPC 实时流 + 轮询自动降级 + 触发前复核）。"""

    def __init__(
        self,
        config: MonitorConfig,
        on_trigger: Callable[[BatchPayload], bool],
        logger: Any,
        client_factory: Optional[Callable[[MonitorConfig], Any]] = None,
        on_task_outcome: Optional[Callable[[UploadTaskOutcome], None]] = None,
    ) -> None:
        self._config = config
        self._on_trigger = on_trigger
        self._on_task_outcome = on_task_outcome
        self._logger = logger
        self._client_factory = client_factory or self._default_create_client

        self._tracker = UploadDebounceTracker(
            watch_dirs=config.watch_dirs,
            debounce_seconds=config.debounce_seconds,
            multi_debounce_seconds=config.multi_debounce_seconds,
            only_backup=config.only_backup,
            watch_fs_change=config.watch_fs_change,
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
    def _default_create_client(config: MonitorConfig) -> Any:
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

    def test_connection(self) -> Dict[str, Any]:
        """主动检测 CloudDrive2 连通性及 API 权限（用于配置页自检）。"""
        result: Dict[str, Any] = {
            "ok": False,
            "address": self._config.address,
            "auth_mode": self._config.auth_mode,
            "system_ready": False,
            "can_get_upload_list": False,
            "can_push_message": False,
            "active_upload_count": 0,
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
                result["active_upload_count"] = int(getattr(ul, "totalCount", 0) or 0)
            except Exception as err:
                if is_permission_denied_error(err):
                    missing_perms.append("获取传输任务(allow_get_transfer_tasks)")
                else:
                    raise

            # 探测 PushMessage 权限：设置极短超时，若返回 DEADLINE_EXCEEDED 说明流已成功建立（有权限）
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
                    if StatusCode is not None and code == StatusCode.DEADLINE_EXCEEDED:
                        result["can_push_message"] = True
                    elif "DEADLINE_EXCEEDED" in str(code):
                        result["can_push_message"] = True
                    else:
                        result["can_push_message"] = False

            result["ok"] = result["can_get_upload_list"] or result["can_push_message"]
            if missing_perms:
                result["message"] = (
                    f"已连接 CD2，但令牌缺少权限：{', '.join(missing_perms)}。"
                    "请在 CloudDrive2 → API 令牌 中补齐权限。"
                )
            else:
                result["message"] = (
                    f"连接正常（{self._config.auth_mode}），实时推送与上传队列查询权限均已就绪，"
                    f"当前队列任务数：{result['active_upload_count']}"
                )
        except Exception as err:
            result["message"] = f"连接 CloudDrive2 失败：{type(err).__name__}: {err}"
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        return result

    def start(self) -> None:
        """启动实时监听与防抖分发两个后台守护线程。"""
        with self._state_lock:
            if self._stream_thread and self._stream_thread.is_alive():
                return
            self._stop_event.clear()
            self._mode = "正在连接"
            self._last_error = ""
            self._stream_thread = Thread(
                target=self._watch_loop,
                name="cd2-upload-watch",
                daemon=True,
            )
            self._dispatch_thread = Thread(
                target=self._dispatch_loop,
                name="cd2-upload-dispatch",
                daemon=True,
            )
            self._stream_thread.start()
            self._dispatch_thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """停止监听线程并释放 gRPC 连接。"""
        self._stop_event.set()
        with self._state_lock:
            stream = self._active_stream
            client = self._active_client
            self._active_stream = None
            self._active_client = None
            self._mode = "已停止"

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

    def _flush_outcomes(self) -> None:
        """将新产生的单文件上传终态（秒传成功/流量上传/失败）回调给上层记录。"""
        outcomes = self._tracker.pop_outcomes()
        if not outcomes:
            return
        for outcome in outcomes:
            self._logger.info(
                f"[CD2上传监控] 上传结果：{outcome.status} ｜ {outcome.dest_path} ｜ {outcome.detail}"
            )
            if callable(self._on_task_outcome):
                try:
                    self._on_task_outcome(outcome)
                except Exception as err:
                    self._logger.warning(
                        f"[CD2上传监控] 回填上传结果异常：{type(err).__name__}"
                    )

    def _consume_push_message(self, msg: Any) -> None:
        mtype = int(getattr(msg, "messageType", -1))
        if mtype == PUSH_TYPE_UPLOADER_COUNT:
            status = getattr(msg, "transferTaskStatus", None)
            if status is None:
                return
            changes = getattr(status, "uploadFileStatusChanges", None) or []
            for item in changes:
                action = self._tracker.handle_upload_info(
                    key=getattr(item, "key", ""),
                    dest_path=getattr(item, "destPath", ""),
                    status_enum=getattr(item, "statusEnum", 0),
                    status_text=getattr(item, "status", ""),
                    operator_type=getattr(item, "operatorType", 0),
                    size=getattr(item, "size", 0),
                    transferred_bytes=getattr(item, "transferedBytes", 0),
                    error_message=getattr(item, "errorMessage", ""),
                )
                if action == "finish":
                    self._logger.debug(
                        f"[CD2上传监控] 捕获上传完成：{getattr(item, 'destPath', '')}"
                    )
                elif action == "active":
                    self._logger.debug(
                        f"[CD2上传监控] 捕获上传中：{getattr(item, 'destPath', '')}"
                    )
            if int(getattr(status, "uploadCount", 0) or 0) == 0:
                promoted = self._tracker.handle_upload_count_zero()
                if promoted > 0:
                    self._logger.info(
                        f"[CD2上传监控] CD2 上传队列已清空，归档 {promoted} 个已结束任务进入防抖倒计时"
                    )
            self._flush_outcomes()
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
                self._logger.info(f"[CD2上传监控] 捕获目录新文件事件：{target}")
        elif mtype == PUSH_TYPE_FORCE_EXIT:
            self._logger.warning("[CD2上传监控] 收到 CloudDrive2 服务端重启/退出通知，准备重连")

    def _run_push_stream(self, client: Any) -> bool:
        """
        运行 PushMessage 实时流。

        返回 True 表示正常结束或需要重连；返回 False 表示缺少推送权限，应降级为轮询。
        """
        md = self._authorized_metadata(client)
        try:
            stream = client.stub.PushMessage(self._empty_pb(), metadata=md)
            with self._state_lock:
                self._active_stream = stream
            self._set_status("实时流监听中 (PushMessage)")
            self._logger.info(
                f"[CD2上传监控] 已建立 CloudDrive2 实时推送流：{self._config.address}（{self._config.auth_mode}）"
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
                    "[CD2上传监控] 当前令牌未开启推送消息权限(allow_push_message)，自动降级为轮询监控模式"
                )
                return False
            raise

    def _run_poll_loop(self, client: Any) -> None:
        """高频轮询降级模式：按 poll_interval 秒轮询 GetUploadFileList。"""
        interval = max(1, int(self._config.poll_interval))
        self._set_status(f"轮询监听中 (每 {interval} 秒)")
        self._logger.info(f"[CD2上传监控] 启动轮询监听模式，间隔 {interval} 秒")
        while not self._stop_event.is_set():
            res = client.get_upload_file_list(get_all=True)
            files = getattr(res, "uploadFiles", None) or []
            diff = self._tracker.reconcile_upload_snapshot(files)
            self._flush_outcomes()
            if diff["promoted"] > 0:
                self._logger.info(
                    f"[CD2上传监控] 轮询捕获 {diff['promoted']} 个上传完成文件，当前活跃：{diff['active']}"
                )
            self._stop_event.wait(interval)

    def _watch_loop(self) -> None:
        """后台连接管理与自动重连主循环。"""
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
                    self._logger.error(f"[CD2上传监控] {msg}")
                    backoff = 30
                else:
                    msg = f"{type(err).__name__}: {err}"
                    self._set_status(f"连接中断，{backoff}秒后重连", msg)
                    self._logger.warning(
                        f"[CD2上传监控] gRPC 连接中断（{backoff}s 后重试）：{msg}"
                    )
            finally:
                self._close_active_client()

            if not self._stop_event.is_set():
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2, 60)

    def _query_upload_files(self) -> List[Any]:
        """查询当前上传队列；优先复用活跃 gRPC 长连接，失败时回退临时连接。"""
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
                    f"[CD2上传监控] 复用长连接查询队列失败，改用临时连接重试：{type(err).__name__}"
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
        """
        对 CD2 上传队列做一次对账复核。

        - reason == "pre_trigger": 临触发 CMS 前的精确复核，拦截时打印 INFO；
        - reason == "active_recheck": 大文件传输期防卡死兜底对账，活跃数未变化时降级 DEBUG 避免刷屏。

        返回 True 表示确认无匹配目录的活跃上传；返回 False 表示仍有活跃上传任务。
        """
        if not self._can_query_transfer_tasks:
            return True

        try:
            files = self._query_upload_files()
            diff = self._tracker.reconcile_upload_snapshot(files)
            self._flush_outcomes()
            active = diff["active"]
            promoted = diff["promoted"]

            if active > 0:
                if reason == "pre_trigger":
                    self._logger.info(
                        f"[CD2上传监控] 触发前复核发现仍有 {active} 个活跃上传任务，延后通知 CMS"
                    )
                    self._last_logged_active_count = active
                else:
                    if self._last_logged_active_count != active:
                        self._logger.info(
                            f"[CD2上传监控] 活跃上传对账：当前仍有 {active} 个任务传输中，继续等待"
                        )
                        self._last_logged_active_count = active
                    else:
                        self._logger.debug(
                            f"[CD2上传监控] 活跃上传对账：仍有 {active} 个任务传输中"
                        )
                return False

            self._last_logged_active_count = None
            if reason == "active_recheck" and promoted > 0:
                self._logger.info(
                    f"[CD2上传监控] 活跃上传对账：队列已清空，归档 {promoted} 个已完成任务进入防抖倒计时"
                )
            return True
        except Exception as err:
            if is_permission_denied_error(err):
                self._can_query_transfer_tasks = False
                self._logger.warning(
                    "[CD2上传监控] 当前令牌未开启获取传输任务权限(allow_get_transfer_tasks)，"
                    "跳过触发前队列复核，仅依赖实时推送事件判断"
                )
            else:
                self._logger.warning(
                    f"[CD2上传监控] 复核上传队列失败（将按本地状态放行）：{type(err).__name__}"
                )
            return True

    def _dispatch_loop(self) -> None:
        """每秒巡检防抖状态机，条件满足时复核队列并通知 CMS。"""
        recheck_secs = self._config.effective_active_recheck_seconds
        while not self._stop_event.is_set():
            try:
                if self._tracker.needs_active_recheck(recheck_secs):
                    self._verify_queue_idle(reason="active_recheck")
                if self._tracker.ready_to_dispatch():
                    if not self._verify_queue_idle(reason="pre_trigger"):
                        self._stop_event.wait(1.0)
                        continue
                    payload = self._tracker.begin_dispatch()
                    if payload is not None:
                        success = False
                        try:
                            success = bool(self._on_trigger(payload))
                        except Exception as err:
                            self._logger.error(
                                f"[CD2上传监控] 回调通知 CMS 异常：{type(err).__name__}"
                            )
                        finally:
                            self._tracker.finish_dispatch(payload, success=success)
            except Exception as err:
                self._logger.error(f"[CD2上传监控] 分发线程异常：{type(err).__name__}: {err}")
            self._stop_event.wait(1.0)

    def mark_batch_multi_episode(self, reason: str = "多集/整部剧") -> None:
        """将当前或即将到来的上传批次切换为多集长静默防抖模式。"""
        if self._tracker.mark_multi_episode(reason):
            self._logger.info(
                f"[CD2上传监控] 检测到多集/整部剧（{reason}），本批次静默防抖延长至 "
                f"{self._config.multi_debounce_seconds} 秒"
            )

    def get_shared_client(self) -> Any:
        """返回当前活跃的 gRPC 客户端（若已连接），供同插件内安全复用。"""
        with self._state_lock:
            return self._active_client

    def get_status(self) -> Dict[str, Any]:
        """返回完整运行状态，供插件详情页渲染。"""
        with self._state_lock:
            status = {
                "mode": self._mode,
                "address": self._config.address,
                "auth_mode": self._config.auth_mode,
                "last_connected_at": self._last_connected_at,
                "last_error": self._last_error,
                "watch_dirs": list(self._config.watch_dirs),
                "debounce_seconds": self._config.debounce_seconds,
                "multi_debounce_seconds": self._config.multi_debounce_seconds,
                "only_backup": self._config.only_backup,
                "watch_fs_change": self._config.watch_fs_change,
            }
        status.update(self._tracker.snapshot_status())
        return status
