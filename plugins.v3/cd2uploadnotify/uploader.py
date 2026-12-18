"""MoviePilot 整理完成事件到 CloudDrive2 原生 CopyFile 上传的异步投递器。"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from queue import Empty, Queue
from threading import Event, RLock, Thread
from time import monotonic
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Set, Tuple

from .monitor import (
    DEFAULT_GRPC_OPTIONS,
    MonitorConfig,
    is_permission_denied_error,
    normalize_cloud_path,
)

# CopyFileRequest.ConflictPolicy 枚举值（对照 clouddrive.proto）
CONFLICT_OVERWRITE = 0
CONFLICT_RENAME = 1
CONFLICT_SKIP = 2

CONFLICT_POLICY_MAP: Dict[str, int] = {
    "overwrite": CONFLICT_OVERWRITE,
    "rename": CONFLICT_RENAME,
    "skip": CONFLICT_SKIP,
}

DEFAULT_UPLOAD_EXTENSIONS = "mp4,mkv,iso,avi,flac"
DEFAULT_UPLOAD_MAPPINGS = (
    "/Media/Emby/电影|/Emby/电影|/459T/Cloud-Media-SynC/待整理文件夹\n"
    "/Media/Emby/电视剧|/Emby/电视剧|/459T/Cloud-Media-SynC/待整理文件夹"
)


@dataclass(frozen=True)
class PathMappingRule:
    """单条路径映射规则：MP 本地路径 -> CD2 本地源路径 -> CD2 目标目录。"""

    local_prefix: str
    cd2_source_prefix: str
    cd2_dest_prefix: str


@dataclass(frozen=True)
class UploadJob:
    """单个待投递的 CD2 CopyFile 任务。"""

    local_path: str
    cd2_source_path: str
    cd2_dest_base: str
    rel_parent: str
    cd2_dest_dir: str
    created_at: str


@dataclass
class AutoUploadConfig:
    """MP 整理完成自动投递 CD2 CopyFile 配置。"""

    enabled: bool = False
    mappings: List[PathMappingRule] = field(default_factory=list)
    extensions: Set[str] = field(default_factory=set)
    conflict_policy: str = "skip"
    preserve_structure: bool = True
    dedupe_window_seconds: int = 30


def parse_extensions(raw: str | Sequence[str] | None) -> Set[str]:
    """解析逗号/换行/空格分隔的后缀白名单（统一为无点号小写）。"""
    if not raw:
        return set()
    if isinstance(raw, str):
        tokens = raw.replace(";", ",").replace("\n", ",").replace(" ", ",").split(",")
    else:
        tokens = [str(item) for item in raw]
    result: Set[str] = set()
    for token in tokens:
        ext = token.strip().lower().lstrip(".")
        if ext:
            result.add(ext)
    return result


def parse_mapping_rules(raw: str | Sequence[str] | None) -> List[PathMappingRule]:
    """
    解析多条映射规则。

    每行格式：`MP本地路径|CD2源路径|CD2目标目录`（也兼容 `=>` 或 `->` 分隔符）。
    返回按 `local_prefix` 长度降序排列的规则列表，确保优先命中更具体的目录。
    """
    if not raw:
        return []
    lines = raw.splitlines() if isinstance(raw, str) else [str(item) for item in raw]
    rules: List[PathMappingRule] = []
    seen: Set[Tuple[str, str, str]] = set()
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if "|" in text:
            parts = [p.strip() for p in text.split("|")]
        elif "=>" in text:
            parts = [p.strip() for p in text.split("=>")]
        elif "->" in text:
            parts = [p.strip() for p in text.split("->")]
        else:
            continue
        if len(parts) != 3:
            continue
        local_p = normalize_cloud_path(parts[0])
        src_p = normalize_cloud_path(parts[1])
        dst_p = normalize_cloud_path(parts[2])
        if not (local_p and src_p and dst_p):
            continue
        key = (local_p, src_p, dst_p)
        if key not in seen:
            seen.add(key)
            rules.append(
                PathMappingRule(
                    local_prefix=local_p,
                    cd2_source_prefix=src_p,
                    cd2_dest_prefix=dst_p,
                )
            )
    rules.sort(key=lambda r: len(r.local_prefix), reverse=True)
    return rules


def _join_cloud_path(base: str, rel: str) -> str:
    base_norm = normalize_cloud_path(base)
    rel_clean = str(rel or "").strip().replace("\\", "/").strip("/")
    if not rel_clean or rel_clean == ".":
        return base_norm
    if base_norm == "/":
        return f"/{rel_clean}"
    return f"{base_norm}/{rel_clean}"


def build_upload_job(
    local_file_path: str,
    rules: Sequence[PathMappingRule],
    extensions: Set[str],
    preserve_structure: bool = True,
) -> Optional[UploadJob]:
    """根据映射规则与后缀白名单，将 MP 本地文件路径转换为 CD2 CopyFile 任务。"""
    norm_local = normalize_cloud_path(local_file_path)
    if not norm_local or norm_local == "/":
        return None

    posix = PurePosixPath(norm_local)
    ext = posix.suffix.lower().lstrip(".")
    if extensions and ext not in extensions:
        return None

    matched_rule: Optional[PathMappingRule] = None
    rel_path = ""
    for rule in rules:
        if rule.local_prefix == "/":
            matched_rule = rule
            rel_path = norm_local.lstrip("/")
            break
        prefix_slash = f"{rule.local_prefix}/"
        if norm_local.startswith(prefix_slash):
            matched_rule = rule
            rel_path = norm_local[len(prefix_slash) :]
            break

    if matched_rule is None or not rel_path:
        return None

    rel_posix = PurePosixPath(rel_path)
    rel_parent = "" if str(rel_posix.parent) in ("", ".") else str(rel_posix.parent)
    cd2_source_path = _join_cloud_path(matched_rule.cd2_source_prefix, rel_path)
    cd2_dest_dir = (
        _join_cloud_path(matched_rule.cd2_dest_prefix, rel_parent)
        if preserve_structure and rel_parent
        else matched_rule.cd2_dest_prefix
    )

    return UploadJob(
        local_path=norm_local,
        cd2_source_path=cd2_source_path,
        cd2_dest_base=matched_rule.cd2_dest_prefix,
        rel_parent=rel_parent if preserve_structure else "",
        cd2_dest_dir=cd2_dest_dir,
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )


def _field(value: Any, key: str, default: Any = None) -> Any:
    """兼容 dict 与 Pydantic 模型字段读取。"""
    if value is None:
        return default
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


def extract_local_transfer_paths(event_data: Any) -> List[str]:
    """
    从 MoviePilot `TransferComplete` 事件中提取所有刚整理完成的本地文件路径。

    - 仅处理 `transferinfo.success == True` 的事件；
    - 仅处理本地存储（`storage` 为空或 `"local"`），跳过云盘直接整理。
    """
    transfer = _field(event_data, "transferinfo")
    if not transfer or not _field(transfer, "success", False):
        return []

    target_diritem = _field(transfer, "target_diritem")
    target_item = _field(transfer, "target_item")
    storage = (
        _field(target_diritem, "storage")
        or _field(target_item, "storage")
        or "local"
    )
    if str(storage).strip().lower() not in ("", "local"):
        return []

    paths: List[str] = []
    seen: Set[str] = set()

    file_list_new = _field(transfer, "file_list_new") or []
    if isinstance(file_list_new, (list, tuple)):
        for p in file_list_new:
            norm = normalize_cloud_path(str(p or ""))
            if norm and norm not in seen:
                seen.add(norm)
                paths.append(norm)

    if not paths and target_item is not None:
        item_type = str(_field(target_item, "type") or "").strip().lower()
        item_path = normalize_cloud_path(str(_field(target_item, "path") or ""))
        if item_path and item_type != "dir" and item_path not in seen:
            seen.add(item_path)
            paths.append(item_path)

    return paths


class CloudDriveCopyUploader:
    """后台单线程串行执行 CD2 原生 CopyFile，避免阻塞 MP 事件总线。"""

    _MAX_RECORDS = 30
    _DIR_CACHE_TTL_SECONDS = 300.0

    def __init__(
        self,
        monitor_config: MonitorConfig,
        upload_config: AutoUploadConfig,
        logger: Any,
        client_factory: Optional[Callable[[MonitorConfig], Any]] = None,
        shared_client_getter: Optional[Callable[[], Any]] = None,
        on_record: Optional[Callable[[Dict[str, Any]], None]] = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._monitor_config = monitor_config
        self._upload_config = upload_config
        self._logger = logger
        self._client_factory = client_factory or self._default_create_client
        self._shared_client_getter = shared_client_getter
        self._on_record = on_record
        self._clock = clock

        self._queue: "Queue[Optional[UploadJob]]" = Queue()
        self._stop_event = Event()
        self._lock = RLock()
        self._worker: Optional[Thread] = None
        self._recent_submitted: Dict[str, float] = {}
        self._ensured_dirs: Dict[str, float] = {}
        self._records: Deque[Dict[str, Any]] = deque(maxlen=self._MAX_RECORDS)
        self._submitted_count: int = 0
        self._failed_count: int = 0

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
    def _authorized_metadata(client: Any) -> List[Tuple[str, str]]:
        creator = getattr(client, "_create_authorized_metadata", None)
        if callable(creator):
            return creator()
        token = getattr(client, "jwt_token", None)
        return [("authorization", f"Bearer {token}")] if token else []

    def start(self) -> None:
        with self._lock:
            if self._worker and self._worker.is_alive():
                return
            self._stop_event.clear()
            self._worker = Thread(
                target=self._worker_loop,
                name="cd2-copy-uploader",
                daemon=True,
            )
            self._worker.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._queue.put(None)
        worker = self._worker
        if worker and worker.is_alive():
            worker.join(timeout=timeout)
        self._worker = None

    def enqueue_local_paths(self, local_paths: Sequence[str]) -> int:
        """过滤并投递一批 MP 本地文件路径到异步 CopyFile 队列，返回实际入队数量。"""
        if not self._upload_config.enabled or not self._upload_config.mappings:
            return 0

        now = self._clock()
        dedupe_secs = max(1, int(self._upload_config.dedupe_window_seconds))
        enqueued = 0

        with self._lock:
            # 清理过期的去重记录
            expired = [
                key
                for key, ts in self._recent_submitted.items()
                if (now - ts) >= dedupe_secs
            ]
            for key in expired:
                self._recent_submitted.pop(key, None)

            for raw_path in local_paths:
                job = build_upload_job(
                    local_file_path=raw_path,
                    rules=self._upload_config.mappings,
                    extensions=self._upload_config.extensions,
                    preserve_structure=self._upload_config.preserve_structure,
                )
                if job is None:
                    continue
                dedupe_key = f"{job.cd2_source_path}->{job.cd2_dest_dir}"
                if dedupe_key in self._recent_submitted:
                    self._logger.debug(
                        f"[CD2自动上传] 跳过短时间内重复任务：{job.cd2_source_path}"
                    )
                    continue
                self._recent_submitted[dedupe_key] = now
                self._queue.put(job)
                enqueued += 1
                self._logger.info(
                    f"[CD2自动上传] 已加入上传队列：{job.cd2_source_path} → {job.cd2_dest_dir}"
                )
        return enqueued

    def _ensure_remote_dir(self, client: Any, base_dir: str, rel_parent: str) -> None:
        """在 CD2 目标目录下逐级确保相对子目录存在（带短时缓存减少重复 RPC）。"""
        if not rel_parent:
            return
        now = self._clock()
        current = normalize_cloud_path(base_dir)
        for segment in PurePosixPath(rel_parent).parts:
            if not segment or segment in (".", "/", "\\"):
                continue
            target = _join_cloud_path(current, segment)
            cached_ts = self._ensured_dirs.get(target)
            if cached_ts is not None and (now - cached_ts) < self._DIR_CACHE_TTL_SECONDS:
                current = target
                continue

            res = client.create_folder(current, segment)
            op = getattr(res, "result", None)
            if op is not None and not getattr(op, "success", True):
                err_msg = str(getattr(op, "errorMessage", "") or "")
                low = err_msg.lower()
                if not any(
                    hint in low
                    for hint in ("exist", "already", "已存在", "重复", "duplicate")
                ):
                    raise RuntimeError(f"创建目标子目录失败 ({target}): {err_msg}")
            self._ensured_dirs[target] = now
            current = target

    def _submit_copy_with_client(self, client: Any, job: UploadJob) -> None:
        self._ensure_remote_dir(client, job.cd2_dest_base, job.rel_parent)

        policy_key = str(self._upload_config.conflict_policy or "skip").strip().lower()
        policy_enum = CONFLICT_POLICY_MAP.get(policy_key, CONFLICT_SKIP)

        stub = getattr(client, "stub", None)
        copy_rpc = getattr(stub, "CopyFile", None)
        if callable(copy_rpc):
            from clouddrive2_client.proto import clouddrive_pb2

            req = clouddrive_pb2.CopyFileRequest(
                theFilePaths=[job.cd2_source_path],
                destPath=job.cd2_dest_dir,
                conflictPolicy=policy_enum,
            )
            res = copy_rpc(req, metadata=self._authorized_metadata(client))
        else:
            res = client.copy_file([job.cd2_source_path], job.cd2_dest_dir)

        if res is not None and hasattr(res, "success") and not res.success:
            err_msg = str(getattr(res, "errorMessage", "") or "未知错误")
            raise RuntimeError(f"CD2 CopyFile 返回失败: {err_msg}")

    def _process_job(self, job: UploadJob) -> None:
        shared_client = (
            self._shared_client_getter() if callable(self._shared_client_getter) else None
        )
        ok = False
        detail = ""

        if shared_client is not None:
            try:
                self._submit_copy_with_client(shared_client, job)
                ok = True
                detail = "已投递 CD2 CopyFile（优先秒传，不支持时自动走流量上传）"
            except Exception as err:
                if is_permission_denied_error(err):
                    detail = f"权限不足：{err}"
                else:
                    self._logger.debug(
                        f"[CD2自动上传] 复用连接投递失败，改用临时连接重试：{type(err).__name__}"
                    )

        if not ok and not detail.startswith("权限不足"):
            temp_client = None
            try:
                temp_client = self._client_factory(self._monitor_config)
                self._submit_copy_with_client(temp_client, job)
                ok = True
                detail = "已投递 CD2 CopyFile（优先秒传，不支持时自动走流量上传）"
            except Exception as err:
                detail = f"{type(err).__name__}: {err}"
            finally:
                if temp_client is not None:
                    try:
                        temp_client.close()
                    except Exception:
                        pass

        record = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": job.cd2_source_path,
            "dest_dir": job.cd2_dest_dir,
            "success": ok,
            "detail": detail,
        }
        with self._lock:
            self._records.appendleft(record)
            if ok:
                self._submitted_count += 1
            else:
                self._failed_count += 1

        if ok:
            self._logger.info(
                f"[CD2自动上传] 投递成功：{job.cd2_source_path} → {job.cd2_dest_dir}"
            )
        else:
            self._logger.error(
                f"[CD2自动上传] 投递失败：{job.cd2_source_path} → {job.cd2_dest_dir} | {detail}"
            )

        if callable(self._on_record):
            try:
                self._on_record(record)
            except Exception:
                pass

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                job = self._queue.get(timeout=1.0)
            except Empty:
                continue
            if job is None:
                break
            try:
                self._process_job(job)
            except Exception as err:
                self._logger.error(f"[CD2自动上传] 处理任务异常：{type(err).__name__}: {err}")

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._upload_config.enabled,
                "rules_count": len(self._upload_config.mappings),
                "conflict_policy": self._upload_config.conflict_policy,
                "queue_size": self._queue.qsize(),
                "submitted_count": self._submitted_count,
                "failed_count": self._failed_count,
                "recent": list(self._records)[:10],
            }
