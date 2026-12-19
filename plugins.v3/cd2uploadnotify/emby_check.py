"""上传前检查 Emby Cloud 库版本并与 CMS-9526 tidy.yaml 同口径比对画质。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from threading import RLock
from time import monotonic
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .monitor import normalize_cloud_path, parse_watch_dirs


# 与 CMS-9526 config/tidy.yaml 电影 + 剧集洗版策略保持 100% 一致的优质制作组白名单
DEFAULT_PREFERRED_TEAMS = (
    "MWeb,NGB,HiveWeb,HHWEB,HDSWEB,CHDWEB,ADWeb,NTb,FFans,OurTV,UBWEB,"
    "AY,CHD,CHDBits,HDSky,WiKi,OurBits,CMCT,CMCTV,BHDstudio,DreamHD,"
    "MTeam,Audies,ADE,BeiTai,SSD,PTer,LemonHD,DON,CtrlHD,SA89,D-Z0N3,"
    "FLUX,HDU,U2,QHstudio,UBits,HDHIVE,DBTV"
)

_RE_2160P = re.compile(r"(?:^|[^a-z0-9])(?:2160p|4k|uhd)(?:$|[^a-z0-9])", re.I)
_RE_1080P = re.compile(r"(?:^|[^a-z0-9])1080[pi]?(?:$|[^a-z0-9])", re.I)
_RE_720P = re.compile(r"(?:^|[^a-z0-9])720p(?:$|[^a-z0-9])", re.I)

_RE_REMUX = re.compile(r"(?:^|[^a-z0-9])remux(?:$|[^a-z0-9])", re.I)
_RE_BLURAY = re.compile(
    r"(?:^|[^a-z0-9])(?:blu-?ray|bdrip|bdmv)(?:$|[^a-z0-9])", re.I
)
_RE_WEBDL = re.compile(
    r"(?:^|[^a-z0-9])(?:web-?dl|web\.dl)(?:$|[^a-z0-9])", re.I
)
_RE_WEBRIP = re.compile(r"(?:^|[^a-z0-9])web-?rip(?:$|[^a-z0-9])", re.I)

_RE_DV = re.compile(
    r"(?:^|[^a-z0-9])(?:dv|dovi|dolby[\s._-]*vision)(?:$|[^a-z0-9])", re.I
)
_RE_HDR = re.compile(
    r"(?:^|[^a-z0-9])(?:hdr10\+|hdr10|hdr|hlg)(?:$|[^a-z0-9])", re.I
)

_RE_TMDB_IN_PATH = re.compile(r"\{(?:tmdb|tmdbid)[=:](\d+)\}", re.I)
_RE_SE_EP = re.compile(r"(?:^|[^a-z0-9])S(\d{1,2})\s*E(\d{1,3})(?:$|[^a-z0-9])", re.I)
_RE_TRAIL_TEAM = re.compile(r"-([A-Za-z0-9@]+)$")
_NON_TEAM_TOKENS = {"dl", "rip", "ray", "hd", "uhd", "web", "hdr", "dv", "sdr", "hevc", "avc"}


def parse_preferred_teams(raw: str | Sequence[str] | None) -> Set[str]:
    """解析优质制作组白名单（统一转为小写集合）。"""
    if not raw:
        return set()
    if isinstance(raw, str):
        parts = raw.replace(";", ",").replace("\n", ",").split(",")
    else:
        parts = [str(item) for item in raw]
    return {p.strip().lower() for p in parts if p and p.strip()}


def extract_tmdb_id_from_path(path: str) -> Optional[int]:
    """从规范路径（如 `功夫 (2026) {tmdbid=1272405}`）兜底提取 TMDB ID。"""
    m = _RE_TMDB_IN_PATH.search(str(path or ""))
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def extract_season_episode_from_path(path: str) -> Tuple[Optional[int], Optional[int]]:
    """从文件名或路径提取 (season, episode)。"""
    name = PurePosixPath(str(path or "").replace("\\", "/")).name
    m = _RE_SE_EP.search(name)
    if not m:
        return None, None
    try:
        return int(m.group(1)), int(m.group(2))
    except ValueError:
        return None, None


@dataclass(frozen=True)
class VersionSpec:
    """对齐 CMS-9526 tidy.yaml 的视频版本规格。"""

    pix: str  # "2160p" | "1080p" | "720p" | "other"
    source: str  # "remux" | "bluray" | "web-dl" | "other"
    effect: str  # "dv" | "hdr" | "sdr"
    team: str = ""
    is_preferred_team: bool = False

    @property
    def summary(self) -> str:
        pix_label = "4K" if self.pix == "2160p" else (self.pix or "未知分辨率")
        src_map = {
            "remux": "Remux",
            "bluray": "BluRay",
            "web-dl": "WEB-DL",
            "other": "其他片源",
        }
        eff_map = {"dv": "DV", "hdr": "HDR", "sdr": "SDR"}
        parts = [pix_label, src_map.get(self.source, self.source), eff_map.get(self.effect, self.effect)]
        if self.team:
            parts.append(f"[{self.team}{'*' if self.is_preferred_team else ''}]")
        return " ".join(parts)


@dataclass
class EmbyCheckConfig:
    """Emby Cloud 库洗版去重检查配置。"""

    enabled: bool = False
    host: str = "http://10.10.10.40:8096"
    api_key: str = ""
    cloud_path_prefixes: List[str] = field(default_factory=lambda: ["/Cloud"])
    skip_equal: bool = True
    preferred_teams: Set[str] = field(
        default_factory=lambda: parse_preferred_teams(DEFAULT_PREFERRED_TEAMS)
    )
    timeout: int = 10

    def __post_init__(self) -> None:
        self.host = str(self.host or "").strip().rstrip("/")
        self.api_key = str(self.api_key or "").strip()
        self.cloud_path_prefixes = parse_watch_dirs(self.cloud_path_prefixes) or ["/Cloud"]
        self.timeout = max(2, int(self.timeout))


@dataclass(frozen=True)
class EmbyCompareDecision:
    """上传前 Emby Cloud 版本比对结论。"""

    should_upload: bool
    reason: str
    cloud_best_path: str = ""
    cloud_best_summary: str = ""
    local_summary: str = ""
    cloud_score: int = -1
    local_score: int = -1


def _extract_team_from_stem(stem: str, preferred_teams: Set[str]) -> Tuple[str, bool]:
    """
    提取制作组名并判断是否命中优质小组白名单。

    优先按白名单精确词边界匹配（兼容带连字符的 `D-Z0N3` 等组名），
    未命中时再回退匹配末尾 `-Team`。
    """
    if preferred_teams:
        # 按长度降序，避免短名字抢匹配长名字
        for team_low in sorted(preferred_teams, key=len, reverse=True):
            pat = re.compile(
                rf"(?:^|[-.\s\[])({re.escape(team_low)})(?:$|[-.\s\]])", re.I
            )
            m = pat.search(stem)
            if m:
                return m.group(1), True

    m_trail = _RE_TRAIL_TEAM.search(stem)
    if m_trail:
        cand = m_trail.group(1).strip()
        if cand and cand.lower() not in _NON_TEAM_TOKENS:
            return cand, cand.lower() in preferred_teams
    return "", False


def _pix_from_media_source(media_source: Optional[Dict[str, Any]]) -> str:
    if not isinstance(media_source, dict):
        return "other"
    streams = media_source.get("MediaStreams") or []
    video = next((s for s in streams if isinstance(s, dict) and s.get("Type") == "Video"), None)
    if not video:
        return "other"
    try:
        width = int(video.get("Width") or 0)
        height = int(video.get("Height") or 0)
    except (TypeError, ValueError):
        width, height = 0, 0
    if width >= 3000 or height >= 1600:
        return "2160p"
    if width >= 1800 or height >= 900:
        return "1080p"
    if width >= 1200 or height >= 600:
        return "720p"
    return "other"


def _effect_from_media_source(media_source: Optional[Dict[str, Any]]) -> str:
    if not isinstance(media_source, dict):
        return "sdr"
    streams = media_source.get("MediaStreams") or []
    video = next((s for s in streams if isinstance(s, dict) and s.get("Type") == "Video"), None)
    if not video:
        return "sdr"
    combined = " ".join(
        str(video.get(k) or "")
        for k in ("VideoRange", "VideoRangeType", "DisplayTitle")
    )
    if _RE_DV.search(combined):
        return "dv"
    if _RE_HDR.search(combined):
        return "hdr"
    return "sdr"


def parse_version_spec(
    path_or_name: str,
    *,
    preferred_teams: Optional[Set[str]] = None,
    media_source: Optional[Dict[str, Any]] = None,
    meta_pix: str = "",
    meta_effect: str = "",
    meta_team: str = "",
) -> VersionSpec:
    """结合文件名、Emby MediaSource 与 MP Meta 解析统一口径的版本规格。"""
    teams = preferred_teams if preferred_teams is not None else set()
    posix = PurePosixPath(str(path_or_name or "").replace("\\", "/"))
    stem = posix.stem or posix.name

    # 1. 分辨率：优先文件名 + meta_pix，其次 Emby MediaSource 宽高
    pix_text = f"{stem} {meta_pix}".strip()
    if _RE_2160P.search(pix_text):
        pix = "2160p"
    elif _RE_1080P.search(pix_text):
        pix = "1080p"
    elif _RE_720P.search(pix_text):
        pix = "720p"
    else:
        pix = _pix_from_media_source(media_source)

    # 2. 片源（Remux > BluRay(!Remux) > WEB-DL > other）
    if _RE_REMUX.search(stem):
        source = "remux"
    elif _RE_BLURAY.search(stem):
        source = "bluray"
    elif _RE_WEBDL.search(stem) and not _RE_WEBRIP.search(stem):
        source = "web-dl"
    else:
        source = "other"

    # 3. 色彩特效（DV > HDR > SDR）
    eff_text = f"{stem} {meta_effect}".strip()
    if _RE_DV.search(eff_text):
        effect = "dv"
    elif _RE_HDR.search(eff_text):
        effect = "hdr"
    else:
        effect = _effect_from_media_source(media_source)

    # 4. 制作组
    team, is_pref = _extract_team_from_stem(stem, teams)
    if not team and meta_team:
        team = str(meta_team).strip()
        is_pref = team.lower() in teams
    elif team and not is_pref and meta_team and str(meta_team).strip().lower() in teams:
        team = str(meta_team).strip()
        is_pref = True

    return VersionSpec(
        pix=pix,
        source=source,
        effect=effect,
        team=team,
        is_preferred_team=is_pref,
    )


def score_version_spec(spec: VersionSpec, media_type: str = "movie") -> int:
    """
    严格按 CMS-9526 config/tidy.yaml 的洗版梯队打分（分数越高越顶配，不按体积）。

    电影梯队：
      4K Remux (600..650) > 4K BluRay (500..550) > 4K WEB-DL (400..450)
      > 1080p Remux (300..310) > 1080p BluRay (200..210) > 兜底 (0)
    剧集梯队：
      4K Remux (600..650) > 4K BluRay (500..550) > 4K WEB-DL (400..450) > 兜底 (0)
    """
    mtype = str(media_type or "movie").strip().lower()
    effect_bonus = {"dv": 40, "hdr": 20, "sdr": 0}.get(spec.effect, 0)
    team_bonus = 10 if spec.is_preferred_team else 0

    if spec.pix == "2160p":
        if spec.source == "remux":
            return 600 + effect_bonus + team_bonus
        if spec.source == "bluray":
            return 500 + effect_bonus + team_bonus
        if spec.source == "web-dl":
            return 400 + effect_bonus + team_bonus
        return 0

    if mtype == "movie" and spec.pix == "1080p":
        if spec.source == "remux":
            return 300 + team_bonus
        if spec.source == "bluray":
            return 200 + team_bonus

    return 0


def _path_in_prefixes(path: str, prefixes: Sequence[str]) -> bool:
    norm = normalize_cloud_path(path)
    if not norm:
        return False
    for prefix in prefixes:
        if prefix == "/":
            return True
        if norm == prefix or norm.startswith(f"{prefix}/"):
            return True
    return False


class EmbyCloudChecker:
    """查询 Emby Cloud 媒体库并按 CMS-9526 tidy.yaml 同口径判断是否需要上传。"""

    _CACHE_TTL_SECONDS = 60.0

    def __init__(
        self,
        config: EmbyCheckConfig,
        logger: Any,
        http_get_json: Optional[Callable[[str, Dict[str, Any], int], Any]] = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._config = config
        self._logger = logger
        self._http_get_json = http_get_json or self._default_http_get_json
        self._clock = clock
        self._lock = RLock()
        self._series_cache: Dict[int, Tuple[List[str], float]] = {}
        self._episodes_cache: Dict[str, Tuple[List[Dict[str, Any]], float]] = {}

    @staticmethod
    def _default_http_get_json(url: str, params: Dict[str, Any], timeout: int) -> Any:
        qs = urlencode(params)
        full_url = f"{url}?{qs}" if qs else url
        req = Request(full_url, headers={"Accept": "application/json"})
        with urlopen(req, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                raise RuntimeError(f"Emby HTTP {resp.status}")
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _query_emby_items(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        query = dict(params)
        query["api_key"] = self._config.api_key
        url = f"{self._config.host}/emby/Items"
        data = self._http_get_json(url, query, self._config.timeout)
        if isinstance(data, dict):
            items = data.get("Items")
            if isinstance(items, list):
                return [x for x in items if isinstance(x, dict)]
        return []

    def _find_cloud_movies(self, tmdb_id: int) -> List[Dict[str, Any]]:
        items = self._query_emby_items(
            {
                "Recursive": "true",
                "IncludeItemTypes": "Movie",
                "AnyProviderIdEquals": f"tmdb.{tmdb_id}",
                "Fields": "Path,ProviderIds,MediaSources",
            }
        )
        return [
            it
            for it in items
            if _path_in_prefixes(
                str(it.get("Path") or ""), self._config.cloud_path_prefixes
            )
        ]

    def _find_cloud_series_ids(self, tmdb_id: int) -> List[str]:
        now = self._clock()
        with self._lock:
            cached = self._series_cache.get(tmdb_id)
            if cached is not None and (now - cached[1]) < self._CACHE_TTL_SECONDS:
                return list(cached[0])

        items = self._query_emby_items(
            {
                "Recursive": "true",
                "IncludeItemTypes": "Series",
                "AnyProviderIdEquals": f"tmdb.{tmdb_id}",
                "Fields": "Path,ProviderIds",
            }
        )
        series_ids = [
            str(it.get("Id"))
            for it in items
            if it.get("Id")
            and _path_in_prefixes(
                str(it.get("Path") or ""), self._config.cloud_path_prefixes
            )
        ]
        with self._lock:
            self._series_cache[tmdb_id] = (series_ids, now)
        return list(series_ids)

    def _find_cloud_episodes(
        self, tmdb_id: int, season: int, episode: int
    ) -> List[Dict[str, Any]]:
        series_ids = self._find_cloud_series_ids(tmdb_id)
        if not series_ids:
            return []

        matched: List[Dict[str, Any]] = []
        now = self._clock()
        for sid in series_ids:
            with self._lock:
                cached = self._episodes_cache.get(sid)
                if cached is not None and (now - cached[1]) < self._CACHE_TTL_SECONDS:
                    all_eps = cached[0]
                else:
                    all_eps = None

            if all_eps is None:
                all_eps = self._query_emby_items(
                    {
                        "ParentId": sid,
                        "Recursive": "true",
                        "IncludeItemTypes": "Episode",
                        "Fields": "Path,MediaSources",
                    }
                )
                with self._lock:
                    self._episodes_cache[sid] = (all_eps, now)

            for ep in all_eps:
                if (
                    ep.get("ParentIndexNumber") == season
                    and ep.get("IndexNumber") == episode
                    and _path_in_prefixes(
                        str(ep.get("Path") or ""), self._config.cloud_path_prefixes
                    )
                ):
                    matched.append(ep)
        return matched

    def check_should_upload(
        self,
        *,
        local_path: str,
        media_type: str,
        tmdb_id: Optional[int],
        season: Optional[int] = None,
        episode: Optional[int] = None,
        meta_pix: str = "",
        meta_effect: str = "",
        meta_team: str = "",
    ) -> EmbyCompareDecision:
        """
        检查 Emby Cloud 库是否已存在更高（或同等）版本。

        任何配置缺失、无 TMDB ID 或查询异常均默认放行上传，避免误漏。
        """
        if not self._config.enabled:
            return EmbyCompareDecision(True, "未开启 Emby Cloud 去重检查")
        if not self._config.host or not self._config.api_key:
            return EmbyCompareDecision(True, "Emby 地址或 API Key 未配置，默认放行")

        mtype = str(media_type or "").strip().lower()
        if mtype not in ("movie", "tv"):
            # 兜底根据季集信息猜测类型
            se, ep = extract_season_episode_from_path(local_path)
            mtype = "tv" if (season is not None or se is not None) else "movie"

        resolved_tmdb = tmdb_id or extract_tmdb_id_from_path(local_path)
        if not resolved_tmdb:
            return EmbyCompareDecision(True, "缺少 TMDB ID，默认放行上传")

        if mtype == "tv":
            se_p, ep_p = extract_season_episode_from_path(local_path)
            resolved_season = season if season is not None else se_p
            resolved_episode = episode if episode is not None else ep_p
            if resolved_season is None or resolved_episode is None:
                return EmbyCompareDecision(True, "剧集缺少季/集号，默认放行上传")
        else:
            resolved_season, resolved_episode = None, None

        local_spec = parse_version_spec(
            local_path,
            preferred_teams=self._config.preferred_teams,
            meta_pix=meta_pix,
            meta_effect=meta_effect,
            meta_team=meta_team,
        )
        local_score = score_version_spec(local_spec, media_type=mtype)

        try:
            if mtype == "movie":
                cloud_items = self._find_cloud_movies(int(resolved_tmdb))
            else:
                assert resolved_season is not None and resolved_episode is not None
                cloud_items = self._find_cloud_episodes(
                    int(resolved_tmdb), int(resolved_season), int(resolved_episode)
                )
        except Exception as err:
            self._logger.warning(
                f"[CD2自动上传] 查询 Emby Cloud 库失败（默认放行上传）：{type(err).__name__}"
            )
            return EmbyCompareDecision(
                True,
                f"查询 Emby 失败({type(err).__name__})，默认放行",
                local_summary=local_spec.summary,
                local_score=local_score,
            )

        if not cloud_items:
            return EmbyCompareDecision(
                True,
                "Emby Cloud 库尚无此条目，放行上传",
                local_summary=local_spec.summary,
                local_score=local_score,
            )

        best_score = -1
        best_spec: Optional[VersionSpec] = None
        best_path = ""

        for item in cloud_items:
            item_path = str(item.get("Path") or "")
            media_sources = item.get("MediaSources") or [None]
            for ms in media_sources:
                ms_path = str(ms.get("Path") or "") if isinstance(ms, dict) else ""
                spec = parse_version_spec(
                    ms_path or item_path,
                    preferred_teams=self._config.preferred_teams,
                    media_source=ms if isinstance(ms, dict) else None,
                )
                sc = score_version_spec(spec, media_type=mtype)
                if sc > best_score:
                    best_score = sc
                    best_spec = spec
                    best_path = ms_path or item_path

        assert best_spec is not None
        skip = (
            best_score >= local_score
            if self._config.skip_equal
            else best_score > local_score
        )
        if skip:
            op_text = "高于或等于" if best_score == local_score else "高于"
            cmp_sym = ">=" if best_score == local_score else ">"
            return EmbyCompareDecision(
                should_upload=False,
                reason=(
                    f"Emby Cloud 已有{op_text}本地的版本："
                    f"Cloud {best_spec.summary}({best_score}) {cmp_sym} "
                    f"本地 {local_spec.summary}({local_score})"
                ),
                cloud_best_path=best_path,
                cloud_best_summary=best_spec.summary,
                local_summary=local_spec.summary,
                cloud_score=best_score,
                local_score=local_score,
            )

        return EmbyCompareDecision(
            should_upload=True,
            reason=(
                f"本地版本更高，放行上传洗版："
                f"本地 {local_spec.summary}({local_score}) > "
                f"Cloud {best_spec.summary}({best_score})"
            ),
            cloud_best_path=best_path,
            cloud_best_summary=best_spec.summary,
            local_summary=local_spec.summary,
            cloud_score=best_score,
            local_score=local_score,
        )
