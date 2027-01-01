"""MoviePilot 整理完成事件到 CloudDrive2 原生 CopyFile 上传的异步投递器。"""

from __future__ import annotations

import os
import re
import time
import uuid
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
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

DEFAULT_UPLOAD_EXTENSIONS = "mp4,mkv,iso,avi,wmv,rmvb,flac,ts"
DEFAULT_UPLOAD_MAPPINGS = (
    "/Media/Emby/电影|/Emby/电影|/459T/Cloud-Media-SynC/待整理文件夹\n"
    "/Media/Emby/电视剧|/Emby/电视剧|/459T/Cloud-Media-SynC/待整理文件夹"
)
# 蓝光/DVD 原盘文件夹目录段（不上传至云盘；单文件 .iso 及独立 .ts/.m2ts 不受影响）
DISC_STRUCTURE_DIR_NAMES = frozenset({"bdmv", "certificate", "video_ts"})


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
    media_type: str = ""
    tmdb_id: Optional[int] = None
    season: Optional[int] = None
    episode: Optional[int] = None
    meta_pix: str = ""
    meta_effect: str = ""
    meta_team: str = ""
    job_id: str = ""
    due_at_ts: float = 0.0
    delay_reason: str = ""
    batch_label: str = ""

    def to_delayed_dict(self) -> Dict[str, Any]:
        """序列化为可持久化到插件数据库的延迟队列记录。"""
        return {
            "job_id": self.job_id,
            "local_path": self.local_path,
            "cd2_source_path": self.cd2_source_path,
            "cd2_dest_base": self.cd2_dest_base,
            "rel_parent": self.rel_parent,
            "cd2_dest_dir": self.cd2_dest_dir,
            "created_at": self.created_at,
            "media_type": self.media_type,
            "tmdb_id": self.tmdb_id,
            "season": self.season,
            "episode": self.episode,
            "meta_pix": self.meta_pix,
            "meta_effect": self.meta_effect,
            "meta_team": self.meta_team,
            "due_at_ts": float(self.due_at_ts),
            "delay_reason": self.delay_reason,
            "batch_label": self.batch_label,
        }

    @classmethod
    def from_delayed_dict(cls, data: Mapping[str, Any]) -> Optional["UploadJob"]:
        """从持久化记录恢复 UploadJob。"""
        local_p = str(data.get("local_path") or "").strip()
        src_p = str(data.get("cd2_source_path") or "").strip()
        dst_base = str(data.get("cd2_dest_base") or "").strip()
        dst_dir = str(data.get("cd2_dest_dir") or "").strip()
        if not (local_p and src_p and dst_base and dst_dir):
            return None
        return cls(
            local_path=local_p,
            cd2_source_path=src_p,
            cd2_dest_base=dst_base,
            rel_parent=str(data.get("rel_parent") or ""),
            cd2_dest_dir=dst_dir,
            created_at=str(data.get("created_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            media_type=str(data.get("media_type") or ""),
            tmdb_id=data.get("tmdb_id"),
            season=data.get("season"),
            episode=data.get("episode"),
            meta_pix=str(data.get("meta_pix") or ""),
            meta_effect=str(data.get("meta_effect") or ""),
            meta_team=str(data.get("meta_team") or ""),
            job_id=str(data.get("job_id") or uuid.uuid4().hex[:12]),
            due_at_ts=float(data.get("due_at_ts") or 0.0),
            delay_reason=str(data.get("delay_reason") or ""),
            batch_label=str(data.get("batch_label") or ""),
        )


@dataclass
class AutoUploadConfig:
    """MP 整理完成自动投递 CD2 CopyFile 配置。"""

    enabled: bool = False
    mappings: List[PathMappingRule] = field(default_factory=list)
    extensions: Set[str] = field(default_factory=set)
    conflict_policy: str = "skip"
    preserve_structure: bool = True
    dedupe_window_seconds: int = 30
    # 延迟上传配置（等别人先传完再命中 115 秒传）
    delay_upload_enabled: bool = False
    delay_upload_mode: str = "fresh_full_pack"  # fresh_full_pack | all_full_pack | fresh_all
    delay_upload_minutes: int = 60
    delay_fresh_hours: int = 6
    delay_when_no_pubdate: bool = True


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


def detect_disc_structure_root(path: str) -> str:
    """
    若路径位于蓝光/DVD 原盘文件夹结构内（BDMV / CERTIFICATE / VIDEO_TS），
    返回匹配到的原盘根目录路径；否则返回空字符串。
    """
    norm = normalize_cloud_path(path)
    if not norm or norm == "/":
        return ""
    posix = PurePosixPath(norm)
    parts = posix.parts
    for idx, part in enumerate(parts[:-1]):
        if part.lower() in DISC_STRUCTURE_DIR_NAMES:
            return str(PurePosixPath(*parts[: idx + 1]))
    if not posix.suffix and posix.name.lower() in DISC_STRUCTURE_DIR_NAMES:
        return norm
    return ""


def is_disc_structure_path(path: str) -> bool:
    """
    判断路径是否位于蓝光/DVD 原盘文件夹结构内（如 BDMV / CERTIFICATE / VIDEO_TS）。

    仅按完整目录段名匹配（忽略大小写），避免误伤文件名中带有 `BDMV` 字样的单文件（如 `xxx.BDMV.Remux.mkv`）
    以及单文件 `.iso`、独立 `.ts`/`.m2ts`。
    """
    return bool(detect_disc_structure_root(path))


def build_upload_job(
    local_file_path: str,
    rules: Sequence[PathMappingRule],
    extensions: Set[str],
    preserve_structure: bool = True,
    media_context: Optional[Dict[str, Any]] = None,
) -> Optional[UploadJob]:
    """根据映射规则、原盘目录硬拦截与后缀白名单，将 MP 本地文件路径转换为 CD2 CopyFile 任务。"""
    norm_local = normalize_cloud_path(local_file_path)
    if not norm_local or norm_local == "/":
        return None

    # 硬拦截蓝光/DVD 原盘文件夹（BDMV / CERTIFICATE / VIDEO_TS），单文件 .iso 与独立 .ts 正常放行
    if is_disc_structure_path(norm_local):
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

    ctx = media_context or {}
    return UploadJob(
        local_path=norm_local,
        cd2_source_path=cd2_source_path,
        cd2_dest_base=matched_rule.cd2_dest_prefix,
        rel_parent=rel_parent if preserve_structure else "",
        cd2_dest_dir=cd2_dest_dir,
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        media_type=str(ctx.get("media_type") or ""),
        tmdb_id=ctx.get("tmdb_id"),
        season=ctx.get("season"),
        episode=ctx.get("episode"),
        meta_pix=str(ctx.get("meta_pix") or ""),
        meta_effect=str(ctx.get("meta_effect") or ""),
        meta_team=str(ctx.get("meta_team") or ""),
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


# 共享顶层分类目录名黑名单，避免将直接平铺下载到分类总目录的单集/电影误判为多集种子目录
_GENERIC_CATEGORY_DIRS = {
    "download",
    "downloads",
    "media",
    "emby",
    "movie",
    "movies",
    "tv",
    "tvs",
    "series",
    "anime",
    "电影",
    "电视剧",
    "国产剧",
    "欧美剧",
    "日剧",
    "韩剧",
    "港台剧",
    "动漫",
    "日番",
    "国漫",
    "综艺",
    "纪录片",
    "短剧",
    "儿童",
    "华语电影",
    "外语电影",
    "动画电影",
    "未分类",
    "待整理",
    "待整理文件夹",
}

_MULTI_EPISODE_TITLE_PATTERNS = (
    re.compile(r"\b(?:e|ep)\s*\d{1,3}\s*[-~～]\s*(?:e|ep)?\s*\d{1,3}\b", re.I),
    re.compile(r"第\s*\d{1,3}\s*[-~～至到]\s*\d{1,3}\s*[集话話]"),
    re.compile(r"全\s*\d{1,3}\s*[集话話]"),
    re.compile(r"(?:全集|合集|complete\s+season|complete\s+series)", re.I),
)
# 精确区分「真全集包」vs「连载更新（如 第13-14集 / 更新至14集）」
_FULL_PACK_EXPLICIT_PATTERN = re.compile(
    r"(?:全\s*\d{1,4}\s*[集期话話]|共\s*\d{1,4}\s*[集期话話]|全集|合集|完结|complete(?:\s*(?:season|series))?|season\s*pack)",
    re.I,
)
_ONGOING_EPISODE_EXCLUDE_PATTERN = re.compile(
    r"(?:\bE\d{1,4}\b|\bEP\d{1,4}\b|第\s*\d{1,4}(?:\s*[-~～至到]\s*\d{1,4})?\s*[集期话話]|更(?:新)?至\s*(?:第\s*)?\d{1,4}\s*[集期话話])",
    re.I,
)
_SINGLE_EPISODE_TITLE_PATTERN = re.compile(
    r"(?:\bS\d{1,2}\s*E\d{1,3}\b|\bEP?\d{1,3}\b|第\s*\d{1,3}\s*[集话話])", re.I
)
_SEASON_TITLE_PATTERN = re.compile(r"(?:\bS\d{1,2}\b|Season\s*\d{1,2}|第\s*[0-9一二三四五六七八九十]+\s*季)", re.I)


def parse_pubdate_timestamp(raw: Any) -> Optional[float]:
    """将 MP torrent_info.pubdate 安全解析为 UNIX epoch 秒数。"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 1e12:
            val /= 1000.0
        return val if val > 0 else None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc).timestamp() if False else raw.timestamp()
        return raw.timestamp()
    text = str(raw).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        val = float(text)
        if val > 1e12:
            val /= 1000.0
        return val if val > 0 else None
    norm = text.replace("Z", "+00:00").replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            dt = datetime.strptime(norm, fmt)
            return dt.timestamp()
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(norm)
        return dt.timestamp()
    except ValueError:
        return None


def is_full_season_pack_from_meta(
    media_type: Any,
    meta: Any = None,
    torrent_title: str = "",
    torrent_desc: str = "",
) -> Tuple[bool, str]:
    """
    精确判定是否属于「真正的整季/全集包」（修正 MP 连载 `第13-14集` / `更新至14集` 误判问题）。
    """
    mtype = _normalize_media_type(media_type)
    if mtype == "unknown" and meta is not None:
        mtype = _normalize_media_type(_field(meta, "type"))
    if mtype == "movie":
        return False, ""

    combined = " ".join(part for part in (str(torrent_title or "").strip(), str(torrent_desc or "").strip()) if part)
    if combined and _FULL_PACK_EXPLICIT_PATTERN.search(combined):
        return True, "标题/副标题标明全集/完结包"

    # 若主标题或副标题明确写了单集或连载范围（第13-14集 / 更新至14集 / E13），则不是全集包
    if combined and _ONGOING_EPISODE_EXCLUDE_PATTERN.search(combined):
        return False, ""

    if meta is not None:
        ep_list = _field(meta, "episode_list") or []
        begin_ep = _field(meta, "begin_episode")
        end_ep = _field(meta, "end_episode")
        begin_season = _field(meta, "begin_season")
        if (
            mtype == "tv"
            and begin_season is not None
            and begin_ep is None
            and end_ep is None
            and not ep_list
        ):
            return True, f"整季包(S{int(begin_season):02d})"

    if mtype == "tv" and combined and _SEASON_TITLE_PATTERN.search(combined):
        return True, "标题为整季包且无单集/连载标记"

    return False, ""


def _normalize_media_type(raw_type: Any) -> str:
    """将 MediaType 枚举或字符串统一为 movie / tv / unknown。"""
    if raw_type is None:
        return "unknown"
    val = getattr(raw_type, "value", raw_type)
    text = str(val or "").strip().lower()
    if text in ("电影", "movie", "mediatype.movie"):
        return "movie"
    if text in ("电视剧", "tv", "mediatype.tv", "series"):
        return "tv"
    return "unknown"


def is_multi_episode_from_meta(
    media_type: Any,
    meta: Any = None,
    torrent_title: str = "",
) -> Tuple[bool, str]:
    """
    根据媒体类型、Meta 信息和种子标题判断是否属于多集或整部剧。

    - 电影明确返回 (False, "")，走快速静默（默认 10 秒）。
    - 单集剧集返回 (False, "")，走快速静默（默认 10 秒）。
    - 多集/整季包返回 (True, 原因)，走长静默（默认 120 秒）。
    """
    mtype = _normalize_media_type(media_type)
    if mtype == "unknown" and meta is not None:
        mtype = _normalize_media_type(_field(meta, "type"))

    if mtype == "movie":
        return False, ""

    title = str(torrent_title or "").strip()

    if meta is not None:
        ep_list = _field(meta, "episode_list") or []
        if isinstance(ep_list, (list, tuple, set)) and len(ep_list) >= 2:
            return True, f"多集列表({len(ep_list)}集)"

        begin_ep = _field(meta, "begin_episode")
        end_ep = _field(meta, "end_episode")
        if begin_ep is not None and end_ep is not None:
            try:
                if int(end_ep) > int(begin_ep):
                    return True, f"多集区间(E{int(begin_ep)}-E{int(end_ep)})"
            except (TypeError, ValueError):
                pass

        total_ep = _field(meta, "total_episode")
        if total_ep is not None:
            try:
                total_num = int(total_ep)
                if total_num >= 2 and (
                    begin_ep is None or (end_ep is not None and int(end_ep) > int(begin_ep))
                ):
                    return True, f"多集任务({total_num}集)"
            except (TypeError, ValueError):
                pass

        # 电视剧且无单集号（通常是整季包，如 S01）
        if mtype == "tv" and begin_ep is None and end_ep is None:
            begin_season = _field(meta, "begin_season")
            if begin_season is not None:
                return True, f"整季包(S{int(begin_season):02d})"

    if title:
        for pat in _MULTI_EPISODE_TITLE_PATTERNS:
            if pat.search(title):
                return True, "种子标题为多集/合集"
        if (
            mtype == "tv"
            and _SEASON_TITLE_PATTERN.search(title)
            and not _SINGLE_EPISODE_TITLE_PATTERN.search(title)
        ):
            return True, "种子标题为整季包"

    return False, ""


class DownloadBatchHintCache:
    """按 download_hash 缓存 MP DownloadAdded 事件的单集/多集、全集包与发布时间(pubdate)信息。"""

    _TTL_SECONDS = 24 * 3600.0
    _MAX_ENTRIES = 500

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self._lock = RLock()
        self._clock = clock
        self._entries: Dict[str, Tuple[bool, str, float]] = {}
        self._details: Dict[str, Dict[str, Any]] = {}

    def _prune(self, now: float) -> None:
        expired = [k for k, (_, _, ts) in self._entries.items() if (now - ts) > self._TTL_SECONDS]
        for k in expired:
            self._entries.pop(k, None)
            self._details.pop(k, None)
        while len(self._entries) > self._MAX_ENTRIES:
            oldest_key = min(self._entries.items(), key=lambda item: item[1][2])[0]
            self._entries.pop(oldest_key, None)
            self._details.pop(oldest_key, None)

    def record_download_added(
        self, event_data: Any
    ) -> Optional[Tuple[str, bool, str]]:
        """解析并缓存 EventType.DownloadAdded 事件中的种子类型与发布时间。"""
        dl_hash = str(_field(event_data, "hash") or "").strip().lower()
        if not dl_hash:
            return None
        context = _field(event_data, "context")
        media_info = _field(context, "media_info") if context is not None else None
        meta_info = _field(context, "meta_info") if context is not None else None
        torrent_info = _field(context, "torrent_info") if context is not None else None

        media_type = _field(media_info, "type")
        torrent_title = str(
            _field(torrent_info, "title")
            or _field(meta_info, "org_string")
            or _field(meta_info, "title")
            or ""
        )
        torrent_desc = str(_field(torrent_info, "description") or "")
        pubdate_ts = parse_pubdate_timestamp(_field(torrent_info, "pubdate"))

        is_multi, reason = is_multi_episode_from_meta(
            media_type=media_type,
            meta=meta_info,
            torrent_title=torrent_title,
        )
        is_full_pack, full_reason = is_full_season_pack_from_meta(
            media_type=media_type,
            meta=meta_info,
            torrent_title=torrent_title,
            torrent_desc=torrent_desc,
        )
        now = self._clock()
        with self._lock:
            self._prune(now)
            self._entries[dl_hash] = (is_multi, reason, now)
            self._details[dl_hash] = {
                "is_multi": is_multi,
                "reason": reason,
                "is_full_pack": is_full_pack,
                "full_reason": full_reason,
                "pubdate_ts": pubdate_ts,
                "torrent_title": torrent_title,
                "torrent_desc": torrent_desc,
                "media_type": _normalize_media_type(media_type),
                "ts": now,
            }
        return dl_hash, is_multi, reason

    def lookup(self, download_hash: Any) -> Optional[Tuple[bool, str]]:
        dl_hash = str(download_hash or "").strip().lower()
        if not dl_hash:
            return None
        now = self._clock()
        with self._lock:
            item = self._entries.get(dl_hash)
            if item is None:
                return None
            is_multi, reason, ts = item
            if (now - ts) > self._TTL_SECONDS:
                self._entries.pop(dl_hash, None)
                self._details.pop(dl_hash, None)
                return None
            return is_multi, reason

    def lookup_detail(self, download_hash: Any) -> Optional[Dict[str, Any]]:
        dl_hash = str(download_hash or "").strip().lower()
        if not dl_hash:
            return None
        now = self._clock()
        with self._lock:
            detail = self._details.get(dl_hash)
            if detail is None:
                return None
            if (now - float(detail.get("ts") or 0.0)) > self._TTL_SECONDS:
                self._entries.pop(dl_hash, None)
                self._details.pop(dl_hash, None)
                return None
            return dict(detail)


def evaluate_upload_delay(
    event_data: Any,
    upload_config: AutoUploadConfig,
    hint_cache: Optional[DownloadBatchHintCache] = None,
    wall_clock: Callable[[], float] = time.time,
) -> Tuple[float, str]:
    """
    判定一次 TransferComplete 是否应延迟投递至 CD2（返回 `(delay_seconds, reason)`）。

    支持 3 种模式：
    - `fresh_full_pack`：仅对「新发布（pubdate ≤ fresh_hours）的真全集包」延迟；
    - `all_full_pack`：对所有「真全集包」延迟（不看发布时间）；
    - `fresh_all`：对所有新发布资源（含电影/单集/连载）延迟。
    """
    if not upload_config.delay_upload_enabled:
        return 0.0, ""
    delay_secs = max(0, int(upload_config.delay_upload_minutes or 0)) * 60.0
    if delay_secs <= 0:
        return 0.0, ""

    mode = str(upload_config.delay_upload_mode or "fresh_full_pack").strip().lower()
    fresh_secs = max(1, int(upload_config.delay_fresh_hours or 6)) * 3600.0
    dl_hash = _field(event_data, "download_hash")
    detail = hint_cache.lookup_detail(dl_hash) if (hint_cache is not None and dl_hash) else None

    mediainfo = _field(event_data, "mediainfo")
    meta = _field(event_data, "meta")
    media_type = _normalize_media_type(_field(mediainfo, "type"))
    if media_type == "unknown" and meta is not None:
        media_type = _normalize_media_type(_field(meta, "type"))

    if detail is not None:
        is_full_pack = bool(detail.get("is_full_pack"))
        full_reason = str(detail.get("full_reason") or "")
        pubdate_ts = detail.get("pubdate_ts")
    else:
        src_title = str(_field(meta, "org_string") or "")
        is_full_pack, full_reason = is_full_season_pack_from_meta(
            media_type=media_type,
            meta=meta,
            torrent_title=src_title,
        )
        pubdate_ts = None

    now = wall_clock()
    is_fresh: Optional[bool] = None
    age_desc = ""
    if pubdate_ts is not None:
        age_secs = max(0.0, now - float(pubdate_ts))
        is_fresh = age_secs <= fresh_secs
        age_hours = age_secs / 3600.0
        age_desc = f"发布于{age_hours:.1f}小时前" if age_hours >= 1.0 else f"发布于{int(age_secs // 60)}分钟前"

    if mode == "all_full_pack":
        if is_full_pack:
            return delay_secs, f"全集包延迟上传（{full_reason}）"
        return 0.0, ""

    if mode == "fresh_all":
        if is_fresh is True:
            return delay_secs, f"新发布资源延迟上传（{age_desc}）"
        if is_fresh is None and upload_config.delay_when_no_pubdate:
            return delay_secs, "未获取到发布时间，按规则延迟上传"
        return 0.0, ""

    # 默认: fresh_full_pack
    if not is_full_pack:
        return 0.0, ""
    if is_fresh is True:
        return delay_secs, f"新发布全集包延迟上传（{full_reason}，{age_desc}）"
    if is_fresh is None and upload_config.delay_when_no_pubdate:
        return delay_secs, f"全集包延迟上传（{full_reason}，未获取到发布时间）"
    return 0.0, ""


def detect_multi_episode_source_dir(
    src_file_path: str,
    extensions: Set[str],
    min_video_bytes: int = 50 * 1024 * 1024,
) -> Tuple[bool, str]:
    """
    兜底检查独立种子下载目录内是否包含 >= 2 个视频文件。

    仅针对非共享顶层分类目录执行快速非递归扫描，排除 sample 样片，毫秒级短路返回。
    """
    if not src_file_path:
        return False, ""
    try:
        parent = Path(src_file_path).parent
        parent_name = parent.name.strip()
        if not parent_name or parent_name.lower() in _GENERIC_CATEGORY_DIRS:
            return False, ""
        if not parent.is_dir():
            return False, ""

        video_count = 0
        with os.scandir(parent) as entries:
            for entry in entries:
                if not entry.is_file():
                    continue
                name_low = entry.name.lower()
                if "sample" in name_low or "trailer" in name_low:
                    continue
                ext = Path(entry.name).suffix.lower().lstrip(".")
                if extensions and ext not in extensions:
                    continue
                try:
                    if min_video_bytes > 0 and entry.stat().st_size < min_video_bytes:
                        continue
                except OSError:
                    continue
                video_count += 1
                if video_count >= 2:
                    return True, f"同下载目录含多集视频({parent_name})"
    except OSError:
        return False, ""
    return False, ""


def classify_transfer_batch(
    event_data: Any,
    local_paths: Sequence[str],
    hint_cache: Optional[DownloadBatchHintCache] = None,
    extensions: Optional[Set[str]] = None,
    min_video_bytes: int = 50 * 1024 * 1024,
) -> Tuple[bool, str]:
    """
    综合判断一次 TransferComplete 是否属于「多集/整部剧」批次。

    判定优先级：
    1. 命中 MP DownloadAdded 缓存的种子属性（按 download_hash）；
    2. 单次整理结果包含 >= 2 个视频文件，或 meta 信息为多集/整季；
    3. 电视剧且源下载目录是独立种子目录、内含 >= 2 个视频文件。
    """
    mediainfo = _field(event_data, "mediainfo")
    meta = _field(event_data, "meta")
    transfer = _field(event_data, "transferinfo")
    fileitem = _field(event_data, "fileitem") or _field(transfer, "fileitem")
    dl_hash = _field(event_data, "download_hash")

    media_type = _normalize_media_type(_field(mediainfo, "type"))
    if media_type == "unknown" and meta is not None:
        media_type = _normalize_media_type(_field(meta, "type"))

    # 1. 优先命中 DownloadAdded 记录
    if hint_cache is not None and dl_hash:
        cached = hint_cache.lookup(dl_hash)
        if cached is not None:
            is_multi, reason = cached
            if is_multi:
                return True, f"MP下载任务为多集({reason})"
            if media_type == "movie":
                return False, ""

    # 2. 单次整理事件本身包含多个视频文件
    exts = extensions if extensions is not None else parse_extensions(DEFAULT_UPLOAD_EXTENSIONS)
    media_paths = [
        p
        for p in local_paths
        if not exts or PurePosixPath(p).suffix.lower().lstrip(".") in exts
    ]
    if len(media_paths) >= 2:
        return True, f"单次整理包含 {len(media_paths)} 个媒体文件"

    file_count = _field(transfer, "file_count")
    try:
        if file_count is not None and int(file_count) >= 2:
            return True, f"单次整理 file_count={int(file_count)}"
    except (TypeError, ValueError):
        pass

    # 3. 检查 meta / 源文件名
    src_path = str(_field(fileitem, "path") or "")
    is_multi_meta, meta_reason = is_multi_episode_from_meta(
        media_type=media_type,
        meta=meta,
        torrent_title=str(_field(meta, "org_string") or ""),
    )
    if is_multi_meta:
        return True, meta_reason

    # 4. 电影明确走快速模式，不扫描下载目录；电视剧兜底扫描独立种子目录
    if media_type == "movie":
        return False, ""

    if media_type == "tv" and src_path:
        is_multi_dir, dir_reason = detect_multi_episode_source_dir(
            src_path, extensions=exts, min_video_bytes=min_video_bytes
        )
        if is_multi_dir:
            return True, dir_reason

    return False, ""


def extract_transfer_media_context(
    event_data: Any, single_file: bool = True
) -> Dict[str, Any]:
    """从 TransferComplete 事件提取用于 Emby Cloud 版本比对的元数据上下文。"""
    mediainfo = _field(event_data, "mediainfo")
    meta = _field(event_data, "meta")

    mtype = _normalize_media_type(_field(mediainfo, "type"))
    if mtype == "unknown" and meta is not None:
        mtype = _normalize_media_type(_field(meta, "type"))

    raw_tmdb = _field(mediainfo, "tmdb_id")
    tmdb_id: Optional[int] = None
    if raw_tmdb is not None:
        try:
            tmdb_id = int(raw_tmdb)
        except (TypeError, ValueError):
            tmdb_id = None

    season: Optional[int] = None
    episode: Optional[int] = None
    if single_file and meta is not None:
        raw_s = _field(meta, "begin_season")
        raw_e = _field(meta, "begin_episode")
        try:
            if raw_s is not None:
                season = int(raw_s)
        except (TypeError, ValueError):
            pass
        try:
            if raw_e is not None:
                episode = int(raw_e)
        except (TypeError, ValueError):
            pass

    return {
        "media_type": "" if mtype == "unknown" else mtype,
        "tmdb_id": tmdb_id,
        "season": season,
        "episode": episode,
        "meta_pix": str(_field(meta, "resource_pix") or ""),
        "meta_effect": str(_field(meta, "resource_effect") or ""),
        "meta_team": str(_field(meta, "resource_team") or ""),
    }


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
        emby_checker: Any = None,
        on_record: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_delayed_changed: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
        clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._monitor_config = monitor_config
        self._upload_config = upload_config
        self._logger = logger
        self._client_factory = client_factory or self._default_create_client
        self._shared_client_getter = shared_client_getter
        self._emby_checker = emby_checker
        self._on_record = on_record
        self._on_delayed_changed = on_delayed_changed
        self._clock = clock
        self._wall_clock = wall_clock

        self._queue: "Queue[Optional[UploadJob]]" = Queue()
        self._stop_event = Event()
        self._lock = RLock()
        self._worker: Optional[Thread] = None
        self._recent_submitted: Dict[str, float] = {}
        self._delayed_jobs: List[UploadJob] = []
        self._ensured_dirs: Dict[str, float] = {}
        self._records: Deque[Dict[str, Any]] = deque(maxlen=self._MAX_RECORDS)
        self._submitted_count: int = 0
        self._skipped_count: int = 0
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

    def _persist_delayed_locked(self) -> None:
        if not callable(self._on_delayed_changed):
            return
        payload = [j.to_delayed_dict() for j in self._delayed_jobs]
        try:
            self._on_delayed_changed(payload)
        except Exception as err:
            self._logger.warning(f"[CD2自动上传] 持久化延迟队列失败：{type(err).__name__}")

    def load_delayed_jobs(self, raw_jobs: Optional[Sequence[Mapping[str, Any]]]) -> int:
        """从插件持久化数据恢复未到期的延迟上传任务。"""
        restored: List[UploadJob] = []
        seen_keys: Set[str] = set()
        for item in raw_jobs or []:
            if not isinstance(item, Mapping):
                continue
            job = UploadJob.from_delayed_dict(item)
            if job is None:
                continue
            dk = f"{job.cd2_source_path}->{job.cd2_dest_dir}"
            if dk in seen_keys:
                continue
            seen_keys.add(dk)
            restored.append(job)
        with self._lock:
            self._delayed_jobs = restored
        if restored:
            self._logger.info(f"[CD2自动上传] 已恢复 {len(restored)} 个延迟待投递任务")
        return len(restored)

    def promote_due_delayed_jobs(self) -> int:
        """将所有已到期的延迟任务移入即时投递队列。"""
        now_wall = self._wall_clock()
        due: List[UploadJob] = []
        with self._lock:
            remaining: List[UploadJob] = []
            for job in self._delayed_jobs:
                if job.due_at_ts <= now_wall:
                    due.append(job)
                else:
                    remaining.append(job)
            if not due:
                return 0
            self._delayed_jobs = remaining
            self._persist_delayed_locked()
            for job in due:
                self._queue.put(job)
                self._logger.info(
                    f"[CD2自动上传] 延迟到期，开始投递（将重新执行 Emby 洗版去重）：{job.cd2_source_path}"
                )
        return len(due)

    def flush_delayed_jobs(self, job_id: str = "") -> int:
        """手动立即投递全部或指定延迟任务。"""
        target_id = str(job_id or "").strip()
        flushed: List[UploadJob] = []
        with self._lock:
            remaining: List[UploadJob] = []
            for job in self._delayed_jobs:
                if not target_id or job.job_id == target_id:
                    flushed.append(job)
                else:
                    remaining.append(job)
            if not flushed:
                return 0
            self._delayed_jobs = remaining
            self._persist_delayed_locked()
            for job in flushed:
                self._queue.put(job)
        self._logger.info(f"[CD2自动上传] 手动立即投递 {len(flushed)} 个延迟任务")
        return len(flushed)

    def cancel_delayed_jobs(self, job_id: str = "") -> int:
        """取消全部或指定延迟任务。"""
        target_id = str(job_id or "").strip()
        cancelled = 0
        with self._lock:
            remaining: List[UploadJob] = []
            for job in self._delayed_jobs:
                if not target_id or job.job_id == target_id:
                    cancelled += 1
                else:
                    remaining.append(job)
            if not cancelled:
                return 0
            self._delayed_jobs = remaining
            self._persist_delayed_locked()
        self._logger.info(f"[CD2自动上传] 已取消 {cancelled} 个延迟待投递任务")
        return cancelled

    def get_delayed_jobs_snapshot(self) -> List[Dict[str, Any]]:
        """返回供详情页展示的延迟队列快照。"""
        now_wall = self._wall_clock()
        with self._lock:
            items = sorted(self._delayed_jobs, key=lambda j: j.due_at_ts)
            result: List[Dict[str, Any]] = []
            for j in items:
                rem_secs = max(0.0, j.due_at_ts - now_wall)
                due_str = datetime.fromtimestamp(j.due_at_ts).strftime("%Y-%m-%d %H:%M:%S")
                result.append(
                    {
                        "job_id": j.job_id,
                        "source": j.cd2_source_path,
                        "dest_dir": j.cd2_dest_dir,
                        "due_at": due_str,
                        "remaining_minutes": round(rem_secs / 60.0, 1),
                        "delay_reason": j.delay_reason,
                        "created_at": j.created_at,
                    }
                )
            return result

    def enqueue_local_paths(
        self,
        local_paths: Sequence[str],
        media_context: Optional[Dict[str, Any]] = None,
        delay_seconds: float = 0.0,
        delay_reason: str = "",
    ) -> int:
        """过滤并投递一批 MP 本地文件路径到即时或延迟 CopyFile 队列，返回实际入队数量。"""
        if not self._upload_config.enabled or not self._upload_config.mappings:
            return 0

        now = self._clock()
        now_wall = self._wall_clock()
        dedupe_secs = max(1, int(self._upload_config.dedupe_window_seconds))
        use_delay = float(delay_seconds or 0.0) > 0.0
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
            delayed_keys = {f"{j.cd2_source_path}->{j.cd2_dest_dir}" for j in self._delayed_jobs}
            blocked_disc_counts: Dict[str, int] = {}

            for raw_path in local_paths:
                disc_root = detect_disc_structure_root(raw_path)
                if disc_root:
                    blocked_disc_counts[disc_root] = blocked_disc_counts.get(disc_root, 0) + 1
                    continue
                job = build_upload_job(
                    local_file_path=raw_path,
                    rules=self._upload_config.mappings,
                    extensions=self._upload_config.extensions,
                    preserve_structure=self._upload_config.preserve_structure,
                    media_context=media_context,
                )
                if job is None:
                    ext = PurePosixPath(normalize_cloud_path(raw_path)).suffix.lower().lstrip(".")
                    if ext and self._upload_config.extensions and ext not in self._upload_config.extensions:
                        self._logger.debug(
                            f"[CD2自动上传] 后缀 .{ext} 不在白名单，跳过：{raw_path}"
                        )
                    continue
                dedupe_key = f"{job.cd2_source_path}->{job.cd2_dest_dir}"
                if dedupe_key in self._recent_submitted or dedupe_key in delayed_keys:
                    self._logger.debug(
                        f"[CD2自动上传] 跳过短时间内重复或已在延迟队列中的任务：{job.cd2_source_path}"
                    )
                    continue
                if use_delay:
                    due_ts = now_wall + float(delay_seconds)
                    delayed_job = UploadJob(
                        local_path=job.local_path,
                        cd2_source_path=job.cd2_source_path,
                        cd2_dest_base=job.cd2_dest_base,
                        rel_parent=job.rel_parent,
                        cd2_dest_dir=job.cd2_dest_dir,
                        created_at=job.created_at,
                        media_type=job.media_type,
                        tmdb_id=job.tmdb_id,
                        season=job.season,
                        episode=job.episode,
                        meta_pix=job.meta_pix,
                        meta_effect=job.meta_effect,
                        meta_team=job.meta_team,
                        job_id=uuid.uuid4().hex[:12],
                        due_at_ts=due_ts,
                        delay_reason=delay_reason,
                        batch_label=str((media_context or {}).get("batch_label") or ""),
                    )
                    self._delayed_jobs.append(delayed_job)
                    delayed_keys.add(dedupe_key)
                    enqueued += 1
                    due_str = datetime.fromtimestamp(due_ts).strftime("%H:%M:%S")
                    self._logger.info(
                        f"[CD2自动上传] 已加入延迟队列（{delay_reason}，预计 {due_str} 投递）：{job.cd2_source_path}"
                    )
                else:
                    self._recent_submitted[dedupe_key] = now
                    self._queue.put(job)
                    enqueued += 1
                    self._logger.info(
                        f"[CD2自动上传] 已加入上传队列：{job.cd2_source_path} → {job.cd2_dest_dir}"
                    )
            for disc_root, cnt in blocked_disc_counts.items():
                self._logger.info(
                    f"[CD2自动上传] 已拦截原盘目录（跳过 {cnt} 个文件，不上传云盘）：{disc_root}"
                )
            if use_delay and enqueued > 0:
                self._persist_delayed_locked()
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

    @staticmethod
    def _is_not_found_error(error: Exception) -> bool:
        code_fn = getattr(error, "code", None)
        if callable(code_fn):
            try:
                code = code_fn()
                if "NOT_FOUND" in str(code):
                    return True
            except Exception:
                pass
        msg = str(error).lower()
        return "not_found" in msg or "not found" in msg

    @staticmethod
    def _is_rate_limit_error(error: Exception) -> bool:
        msg = str(error).lower()
        return "770004" in msg or "访问上限" in msg or "rate limit" in msg or "too many requests" in msg

    def _refresh_source_dir_cache(self, client: Any, source_path: str) -> None:
        """强制刷新 CD2 源目录缓存，缓解 file_watcher/inotify 失效导致的 NOT_FOUND。"""
        parent_dir = str(PurePosixPath(normalize_cloud_path(source_path)).parent)
        if not parent_dir or parent_dir == ".":
            return
        stub = getattr(client, "stub", None)
        get_sub = getattr(stub, "GetSubFiles", None)
        if not callable(get_sub):
            return
        try:
            from clouddrive2_client.proto import clouddrive_pb2

            req = clouddrive_pb2.ListSubFileRequest(path=parent_dir, forceRefresh=True)
            for _ in get_sub(req, metadata=self._authorized_metadata(client), timeout=15):
                pass
        except Exception as err:
            self._logger.debug(
                f"[CD2自动上传] 刷新源目录缓存异常 ({parent_dir}): {type(err).__name__}"
            )

    def _invoke_copy_rpc(self, client: Any, job: UploadJob) -> Any:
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
            return copy_rpc(req, metadata=self._authorized_metadata(client))
        return client.copy_file([job.cd2_source_path], job.cd2_dest_dir)

    def _submit_copy_with_client(self, client: Any, job: UploadJob) -> None:
        self._ensure_remote_dir(client, job.cd2_dest_base, job.rel_parent)

        refreshed = False
        rate_retries = 0
        while True:
            try:
                res = self._invoke_copy_rpc(client, job)
                break
            except Exception as err:
                if not refreshed and self._is_not_found_error(err):
                    refreshed = True
                    parent_dir = str(PurePosixPath(normalize_cloud_path(job.cd2_source_path)).parent)
                    self._logger.info(
                        f"[CD2自动上传] CD2 未找到源文件，刷新源目录缓存后自动重试一次：{parent_dir}"
                    )
                    self._refresh_source_dir_cache(client, job.cd2_source_path)
                    continue
                if rate_retries < 2 and self._is_rate_limit_error(err):
                    rate_retries += 1
                    wait_secs = 2.0 * rate_retries
                    self._logger.warning(
                        f"[CD2自动上传] 触发 115 访问上限 (770004)，{wait_secs:.0f}s 后第 {rate_retries} 次重试：{job.cd2_source_path}"
                    )
                    if self._stop_event.wait(wait_secs):
                        raise
                    continue
                raise

        if res is not None and hasattr(res, "success") and not res.success:
            err_msg = str(getattr(res, "errorMessage", "") or "未知错误")
            raise RuntimeError(f"CD2 CopyFile 返回失败: {err_msg}")

    def _process_job(self, job: UploadJob) -> None:
        dest_file = _join_cloud_path(
            job.cd2_dest_dir, PurePosixPath(job.cd2_source_path).name
        )
        # 1. 上传前检查 Emby Cloud 库版本（若已有更高/同等版本则直接跳过，不调 CD2 CopyFile）
        emby_note = ""
        if self._emby_checker is not None:
            try:
                decision = self._emby_checker.check_should_upload(
                    local_path=job.local_path,
                    media_type=job.media_type,
                    tmdb_id=job.tmdb_id,
                    season=job.season,
                    episode=job.episode,
                    meta_pix=job.meta_pix,
                    meta_effect=job.meta_effect,
                    meta_team=job.meta_team,
                )
                if not decision.should_upload:
                    record = {
                        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "source": job.cd2_source_path,
                        "dest_dir": job.cd2_dest_dir,
                        "dest_file": dest_file,
                        "success": True,
                        "status": "已跳过",
                        "detail": decision.reason,
                    }
                    with self._lock:
                        self._records.appendleft(record)
                        self._skipped_count += 1
                    self._logger.info(
                        f"[CD2自动上传] 跳过上传：{job.cd2_source_path} | {decision.reason}"
                    )
                    if callable(self._on_record):
                        try:
                            self._on_record(record)
                        except Exception:
                            pass
                    return
                if decision.cloud_best_summary:
                    emby_note = f"（{decision.reason}）"
            except Exception as err:
                self._logger.warning(
                    f"[CD2自动上传] Emby 版本比对异常，默认放行上传：{type(err).__name__}"
                )

        # 2. 投递给 CloudDrive2 原生 CopyFile
        shared_client = (
            self._shared_client_getter() if callable(self._shared_client_getter) else None
        )
        ok = False
        detail = ""

        if shared_client is not None:
            try:
                self._submit_copy_with_client(shared_client, job)
                ok = True
                detail = f"已投递 CD2 队列，等待上传结果…{emby_note}"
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
                detail = f"已投递 CD2 队列，等待上传结果…{emby_note}"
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
            "dest_file": dest_file,
            "success": ok,
            "status": "已投递" if ok else "投递失败",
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
                f"[CD2自动上传] 投递成功：{job.cd2_source_path} → {job.cd2_dest_dir}{emby_note}"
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
                self.promote_due_delayed_jobs()
            except Exception as err:
                self._logger.error(f"[CD2自动上传] 检查延迟队列异常：{type(err).__name__}: {err}")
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
                "emby_check_enabled": bool(
                    self._emby_checker is not None
                    and getattr(getattr(self._emby_checker, "_config", None), "enabled", False)
                ),
                "queue_size": self._queue.qsize(),
                "delayed_count": len(self._delayed_jobs),
                "delay_upload_enabled": self._upload_config.delay_upload_enabled,
                "delay_upload_mode": self._upload_config.delay_upload_mode,
                "delay_upload_minutes": self._upload_config.delay_upload_minutes,
                "delay_fresh_hours": self._upload_config.delay_fresh_hours,
                "submitted_count": self._submitted_count,
                "skipped_count": self._skipped_count,
                "failed_count": self._failed_count,
                "recent": list(self._records)[:10],
            }
