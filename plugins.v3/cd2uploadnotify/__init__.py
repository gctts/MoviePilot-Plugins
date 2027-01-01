"""MoviePilot V3 插件：监控 MP 整理自动提交 CloudDrive2 上传，并在上传静默防抖后通知 CMS 自动整理与增量同步。"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import PurePosixPath
from threading import RLock
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Body

from app.schemas import Response
from app.schemas.types import EventType, MessageType
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.network import RequestUtils
from app.sdk.plugin import _PluginBase

from .emby_check import (
    DEFAULT_PREFERRED_TEAMS,
    EmbyCheckConfig,
    EmbyCloudChecker,
    parse_preferred_teams,
)
from .monitor import (
    BatchPayload,
    CloudDriveUploadMonitor,
    MonitorConfig,
    UploadTaskOutcome,
    normalize_cloud_path,
    parse_watch_dirs,
)
from .uploader import (
    AutoUploadConfig,
    CloudDriveCopyUploader,
    DEFAULT_UPLOAD_EXTENSIONS,
    DEFAULT_UPLOAD_MAPPINGS,
    DownloadBatchHintCache,
    classify_transfer_batch,
    detect_disc_structure_root,
    evaluate_upload_delay,
    extract_local_transfer_paths,
    extract_transfer_media_context,
    parse_extensions,
    parse_mapping_rules,
)


def _safe_int(value: Any, default: int, minimum: int = 1, maximum: int = 3600) -> int:
    """将表单输入的字符串或数值安全转为范围受限的整数。"""
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


class CD2UploadNotify(_PluginBase):
    """监控 MP 整理硬链接自动触发 CloudDrive2 原生秒传/上传，并在上传完成静默防抖后通知 CMS。"""

    # 插件名称
    plugin_name = "洗版上传云盘"
    # 插件描述
    plugin_desc = "MP 整理硬链接后按 Emby Cloud 洗版去重自动投递 CloudDrive2 上传（区分秒传成功/流量上传），上传完成智能静默防抖后通知 CMS 自动整理与增量同步。"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/gctts/MoviePilot-Plugins/main/icons/cd2uploadnotify.png"
    # 插件版本
    plugin_version = "1.6.6"
    # 插件作者
    plugin_author = "gctts"
    # 作者主页
    author_url = "https://github.com/gctts/MoviePilot-Plugins"
    # 插件配置项 ID 前缀
    plugin_config_prefix = "cd2uploadnotify_"
    # 加载顺序
    plugin_order = 20
    # 可使用的用户级别
    auth_level = 1

    _MAX_HISTORY = 30

    def __init__(self) -> None:
        super().__init__()
        self._lock = RLock()
        self._enabled: bool = False
        self._monitor: Optional[CloudDriveUploadMonitor] = None
        self._uploader: Optional[CloudDriveCopyUploader] = None
        self._download_hints = DownloadBatchHintCache()
        self._upload_extensions = parse_extensions(DEFAULT_UPLOAD_EXTENSIONS)
        self._upload_config = AutoUploadConfig()
        self._config: Dict[str, Any] = {}
        self._cms_domain: str = "http://10.10.10.40:9526"
        self._cms_api_token: str = "cloud_media_sync"
        self._cms_notify_type: str = "auto_organize"
        self._send_notify: bool = False
        self._last_check_result: Optional[Dict[str, Any]] = None

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """加载配置，按需执行一次自检/手动触发，并重启后台监控与自动上传线程。"""
        self.stop_service()
        cfg = dict(config or {})

        with self._lock:
            self._config = cfg
            self._enabled = bool(cfg.get("enabled", False))
            self._cms_domain = str(cfg.get("cms_domain") or "").strip().rstrip("/")
            self._cms_api_token = str(cfg.get("cms_api_token") or "").strip()
            self._cms_notify_type = str(
                cfg.get("cms_notify_type") or "auto_organize"
            ).strip()
            self._send_notify = bool(cfg.get("send_notify", False))

            watch_dirs = parse_watch_dirs(cfg.get("watch_dirs"))
            single_debounce = _safe_int(
                cfg.get("debounce_seconds"), default=10, minimum=1, maximum=1800
            )
            multi_debounce = _safe_int(
                cfg.get("multi_debounce_seconds"),
                default=120,
                minimum=single_debounce,
                maximum=3600,
            )
            monitor_cfg = MonitorConfig(
                host=str(cfg.get("cd2_host") or "10.10.10.40").strip(),
                port=str(cfg.get("cd2_port") or "19798").strip(),
                api_token=str(cfg.get("cd2_api_token") or "").strip(),
                username=str(cfg.get("cd2_username") or "").strip(),
                password=str(cfg.get("cd2_password") or ""),
                watch_dirs=watch_dirs,
                debounce_seconds=single_debounce,
                multi_debounce_seconds=multi_debounce,
                poll_interval=_safe_int(
                    cfg.get("poll_interval"), default=3, minimum=1, maximum=300
                ),
                only_backup=bool(cfg.get("only_backup", False)),
                watch_fs_change=bool(cfg.get("watch_fs_change", True)),
            )

            extensions = parse_extensions(
                cfg.get("upload_extensions")
                if cfg.get("upload_extensions") is not None
                else DEFAULT_UPLOAD_EXTENSIONS
            )
            self._upload_extensions = extensions
            if "p4" in extensions and "mp4" not in extensions:
                logger.warning(
                    "[CD2自动上传] 检测到后缀白名单含 `p4` 且缺少 `mp4`，疑似拼写漏字，请检查插件配置！"
                )
            upload_cfg = AutoUploadConfig(
                enabled=bool(cfg.get("auto_upload_enabled", False)),
                mappings=parse_mapping_rules(cfg.get("upload_mappings")),
                extensions=extensions,
                conflict_policy=str(cfg.get("copy_conflict_policy") or "skip").strip().lower(),
                preserve_structure=True,
                delay_upload_enabled=bool(cfg.get("delay_upload_enabled", False)),
                delay_upload_mode=str(cfg.get("delay_upload_mode") or "fresh_full_pack").strip().lower(),
                delay_upload_minutes=_safe_int(
                    cfg.get("delay_upload_minutes"), default=60, minimum=1, maximum=1440
                ),
                delay_fresh_hours=_safe_int(
                    cfg.get("delay_fresh_hours"), default=6, minimum=1, maximum=168
                ),
                delay_when_no_pubdate=bool(cfg.get("delay_when_no_pubdate", True)),
            )
            self._upload_config = upload_cfg

            test_connection = bool(cfg.get("test_connection", False))
            trigger_now = bool(cfg.get("trigger_now", False))

            if test_connection or trigger_now:
                reset_cfg = dict(cfg)
                reset_cfg["test_connection"] = False
                reset_cfg["trigger_now"] = False
                self._config = reset_cfg
                try:
                    self.update_config(reset_cfg)
                except Exception as err:
                    logger.warning(f"[CD2上传监控] 重置一次性开关失败：{type(err).__name__}")

            emby_cfg = EmbyCheckConfig(
                enabled=bool(cfg.get("emby_check_enabled", False)),
                host=str(cfg.get("emby_host") or "http://10.10.10.40:8096").strip(),
                api_key=str(cfg.get("emby_api_key") or "").strip(),
                cloud_path_prefixes=parse_watch_dirs(
                    cfg.get("emby_cloud_dirs") or "/Cloud"
                ),
                skip_equal=bool(cfg.get("emby_skip_equal", True)),
                preferred_teams=parse_preferred_teams(
                    cfg.get("preferred_teams")
                    if cfg.get("preferred_teams") is not None
                    else DEFAULT_PREFERRED_TEAMS
                ),
            )
            emby_checker = EmbyCloudChecker(config=emby_cfg, logger=logger)

            monitor = CloudDriveUploadMonitor(
                config=monitor_cfg,
                on_trigger=self._notify_cms,
                logger=logger,
                on_task_outcome=self._update_upload_history_outcome,
            )
            uploader = CloudDriveCopyUploader(
                monitor_config=monitor_cfg,
                upload_config=upload_cfg,
                logger=logger,
                shared_client_getter=monitor.get_shared_client,
                emby_checker=emby_checker,
                on_record=self._append_upload_history,
                on_delayed_changed=self._save_delayed_jobs,
            )
            try:
                saved_delayed = self.get_data("delayed_jobs") or []
                if isinstance(saved_delayed, list) and saved_delayed:
                    uploader.load_delayed_jobs(saved_delayed)
            except Exception as err:
                logger.warning(f"[CD2自动上传] 恢复延迟上传队列失败：{type(err).__name__}")
            self._monitor = monitor
            self._uploader = uploader

        if test_connection:
            check_res = monitor.test_connection()
            check_res["checked_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with self._lock:
                self._last_check_result = check_res
            self.save_data("last_check", check_res)
            if check_res.get("ok"):
                logger.info(f"[CD2上传监控] 连接自检通过：{check_res.get('message')}")
            else:
                logger.warning(f"[CD2上传监控] 连接自检未通过：{check_res.get('message')}")

        if trigger_now:
            manual_payload = BatchPayload(
                keys=["manual"],
                files=["手动触发测试"],
                triggered_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            self._notify_cms(manual_payload, manual=True)

        if self._enabled:
            if not monitor_cfg.api_token and not (
                monitor_cfg.username and monitor_cfg.password
            ):
                logger.warning(
                    "[CD2上传监控] 插件已启用，但尚未配置 CloudDrive2 API 令牌或账号密码，暂不启动监听"
                )
                return
            monitor.start()
            if upload_cfg.enabled:
                if not upload_cfg.mappings:
                    logger.warning(
                        "[CD2自动上传] 已开启 MP 整理自动上传，但尚未配置有效的路径映射规则"
                    )
                else:
                    uploader.start()
                    logger.info(
                        f"[CD2自动上传] 已启用，加载 {len(upload_cfg.mappings)} 条映射规则，"
                        f"冲突策略：{upload_cfg.conflict_policy}"
                    )

    @eventmanager.register(EventType.DownloadAdded)
    def on_download_added(self, event: Event) -> None:
        """监听 MP 添加下载事件，预先识别电影/单集与多集/整季包并按 hash 缓存。"""
        with self._lock:
            enabled = self._enabled
        if not enabled:
            return
        recorded = self._download_hints.record_download_added(event.event_data)
        if recorded is not None:
            dl_hash, is_multi, reason = recorded
            if is_multi:
                logger.info(
                    f"[CD2上传监控] 捕获多集/整季下载任务（hash={dl_hash[:8]}，{reason}），"
                    "后续整理上传将自动启用多集长静默防抖"
                )

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Event) -> None:
        """监听 MoviePilot 原生整理完成事件：智能判定单集/多集防抖，并按需投递 CD2 CopyFile。"""
        with self._lock:
            enabled = self._enabled
            monitor = self._monitor
            uploader = self._uploader
            extensions = set(self._upload_extensions)
        if not enabled:
            return
        local_paths = extract_local_transfer_paths(event.event_data)
        if not local_paths:
            # 整目录转移（如 BDMV/CERTIFICATE 原盘）在 TransferComplete 中可能没有文件列表，这里补充一条明确拦截日志
            if uploader is not None:
                data = event.event_data if isinstance(event.event_data, dict) else {}
                ti = (
                    data.get("transferinfo")
                    if isinstance(data, dict)
                    else getattr(event.event_data, "transferinfo", None)
                )
                if ti is not None and (
                    ti.get("success", False) if isinstance(ti, dict) else getattr(ti, "success", False)
                ):
                    t_item = ti.get("target_item") if isinstance(ti, dict) else getattr(ti, "target_item", None)
                    t_dir = ti.get("target_diritem") if isinstance(ti, dict) else getattr(ti, "target_diritem", None)
                    t_path = ""
                    for obj in (t_item, t_dir):
                        if obj is None:
                            continue
                        p = obj.get("path") if isinstance(obj, dict) else getattr(obj, "path", "")
                        if p:
                            t_path = str(p)
                            break
                    if t_path:
                        disc_root = detect_disc_structure_root(t_path)
                        if not disc_root:
                            try:
                                if os.path.isdir(t_path):
                                    children = {name.lower() for name in os.listdir(t_path)}
                                    if children & {"bdmv", "certificate", "video_ts"}:
                                        disc_root = t_path
                            except OSError:
                                pass
                        if disc_root:
                            logger.info(
                                f"[CD2自动上传] 已拦截原盘目录（不上传云盘）：{disc_root}"
                            )
            return

        if monitor is not None:
            is_multi, reason = classify_transfer_batch(
                event.event_data,
                local_paths,
                hint_cache=self._download_hints,
                extensions=extensions,
            )
            if is_multi:
                monitor.mark_batch_multi_episode(reason)

        if uploader is not None:
            with self._lock:
                upload_cfg = self._upload_config
            delay_secs, delay_reason = evaluate_upload_delay(
                event.event_data,
                upload_cfg,
                hint_cache=self._download_hints,
            )
            media_ctx = extract_transfer_media_context(
                event.event_data, single_file=(len(local_paths) == 1)
            )
            uploader.enqueue_local_paths(
                local_paths,
                media_context=media_ctx,
                delay_seconds=delay_secs,
                delay_reason=delay_reason,
            )

    def _save_delayed_jobs(self, payload: List[Dict[str, Any]]) -> None:
        self.save_data("delayed_jobs", payload)

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """本插件暂不注册远程斜杠命令。"""
        return []

    @staticmethod
    def get_render_mode() -> Tuple[str, str]:
        """使用 Vue 模块联邦组件渲染三栏现代配置界面，构建产物随插件发布。"""
        return "vue", "frontend/dist/assets"

    def get_api(self) -> List[Dict[str, Any]]:
        """注册供 Vue 配置页与详情页延迟队列按钮调用的接口。"""
        return [
            {
                "path": "/summary",
                "endpoint": self.api_summary,
                "auth": "bear",
                "methods": ["GET"],
                "summary": "获取插件实时运行概况（供配置页右侧状态栏）",
            },
            {
                "path": "/detail",
                "endpoint": self.api_detail,
                "auth": "bear",
                "methods": ["GET"],
                "summary": "获取插件详情页运行数据（含延迟队列、上传结果与 CMS 历史）",
            },
            {
                "path": "/flush_delayed",
                "endpoint": self.api_flush_delayed,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "立即投递延迟上传任务",
            },
            {
                "path": "/cancel_delayed",
                "endpoint": self.api_cancel_delayed,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "取消延迟上传任务",
            },
        ]

    def api_summary(self) -> Response:
        with self._lock:
            enabled = self._enabled
            monitor = self._monitor
            uploader = self._uploader
            upload_cfg = self._upload_config
            last_check = self._last_check_result or self.get_data("last_check") or {}

        m_status = monitor.get_status() if monitor is not None else {}
        u_status = uploader.get_status() if uploader is not None else {}
        data = {
            "enabled": enabled,
            "mode": str(m_status.get("mode") or ("未启用" if not enabled else "启动中")),
            "auth_mode": str(m_status.get("auth_mode") or "未配置"),
            "active_count": int(m_status.get("active_count") or 0),
            "pending_count": int(m_status.get("pending_count") or 0),
            "delayed_count": int(u_status.get("delayed_count") or 0),
            "queue_size": int(u_status.get("queue_size") or 0),
            "debounce_seconds": int(m_status.get("debounce_seconds") or 10),
            "multi_debounce_seconds": int(m_status.get("multi_debounce_seconds") or 120),
            "delay_upload_enabled": bool(upload_cfg.delay_upload_enabled),
            "delay_upload_mode": str(upload_cfg.delay_upload_mode or "fresh_full_pack"),
            "delay_upload_minutes": int(upload_cfg.delay_upload_minutes or 60),
            "delay_fresh_hours": int(upload_cfg.delay_fresh_hours or 6),
            "auto_upload_enabled": bool(upload_cfg.enabled),
            "emby_check_enabled": bool(u_status.get("emby_check_enabled")),
            "last_error": str(m_status.get("last_error") or ""),
            "last_check_ok": last_check.get("ok") if isinstance(last_check, dict) else None,
            "last_check_at": str(last_check.get("checked_at") or "") if isinstance(last_check, dict) else "",
        }
        return Response(success=True, message="ok", data=data)

    def api_detail(self) -> Response:
        summary_res = self.api_summary()
        with self._lock:
            uploader = self._uploader
            last_check = self._last_check_result or self.get_data("last_check")
        delayed_jobs = uploader.get_delayed_jobs_snapshot() if uploader is not None else []
        upload_history = list(self.get_data("upload_history") or [])[:30]
        cms_history = list(self.get_data("history") or [])[:30]
        return Response(
            success=True,
            message="ok",
            data={
                "summary": summary_res.data or {},
                "delayed_jobs": delayed_jobs,
                "upload_history": upload_history,
                "cms_history": cms_history,
                "last_check": last_check if isinstance(last_check, dict) else None,
            },
        )

    def api_flush_delayed(
        self,
        job_id: str = "",
        payload: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Response:
        body = payload if isinstance(payload, dict) else {}
        target_id = str(body.get("job_id") if body.get("job_id") is not None else job_id).strip()
        with self._lock:
            uploader = self._uploader
        if uploader is None:
            return Response(success=False, message="自动上传模块未启动")
        count = uploader.flush_delayed_jobs(target_id)
        return Response(success=True, message=f"已立即投递 {count} 个延迟任务", data={"count": count})

    def api_cancel_delayed(
        self,
        job_id: str = "",
        payload: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Response:
        body = payload if isinstance(payload, dict) else {}
        target_id = str(body.get("job_id") if body.get("job_id") is not None else job_id).strip()
        with self._lock:
            uploader = self._uploader
        if uploader is None:
            return Response(success=False, message="自动上传模块未启动")
        count = uploader.cancel_delayed_jobs(target_id)
        return Response(success=True, message=f"已取消 {count} 个延迟任务", data={"count": count})

    def get_service(self) -> List[Dict[str, Any]]:
        """使用独立守护线程维持 gRPC 实时流与异步投递队列，无需额外 Cron 定时任务。"""
        return []

    def _notify_cms(self, payload: BatchPayload, manual: bool = False) -> bool:
        """向 CMS 发送增量同步 / 自动整理触发请求，并记录历史。"""
        with self._lock:
            domain = self._cms_domain
            token = self._cms_api_token
            notify_type = self._cms_notify_type or "auto_organize"
            send_notify = self._send_notify

        if not domain or not token:
            msg = "CMS 地址或 CMS_API_TOKEN 未配置，跳过通知"
            logger.error(f"[CD2上传监控] {msg}")
            self._append_history(payload, notify_type, False, msg, manual=manual)
            return False

        url = f"{domain}/api/sync/lift_by_token"
        params = {"token": token, "type": notify_type}
        type_label = "增量同步+自动整理" if notify_type == "auto_organize" else "增量同步"

        try:
            response = RequestUtils(timeout=30).get_res(
                url, params=params, raise_exception=True
            )
        except Exception as err:
            # 避免在日志中暴露带 token 的完整 URL，仅归类异常原因
            err_name = type(err).__name__
            err_low = err_name.lower()
            if "timeout" in err_low:
                msg = f"请求 CMS 超时（{domain}）：{err_name}"
            elif "connection" in err_low:
                msg = f"无法连接 CMS（容器可能未启动或端口不可达，{domain}）：{err_name}"
            else:
                msg = f"请求 CMS 异常（{domain}）：{err_name}"
            logger.error(f"[CD2上传监控] {msg}")
            self._append_history(payload, notify_type, False, msg, manual=manual)
            return False

        if response is None:
            msg = "请求 CMS 未收到响应"
            logger.error(f"[CD2上传监控] {msg}")
            self._append_history(payload, notify_type, False, msg, manual=manual)
            return False

        ok = 200 <= response.status_code < 300
        resp_msg = f"HTTP {response.status_code}"
        try:
            data = response.json()
            if isinstance(data, dict):
                code = data.get("code")
                detail = data.get("msg") or data.get("message") or ""
                if code is not None and str(code) not in ("200", "0"):
                    ok = False
                if detail:
                    resp_msg = f"{resp_msg} - {detail}"
        except Exception:
            pass

        if ok:
            logger.info(
                f"[CD2上传监控] 已通知 CMS 执行「{type_label}」"
                f"（本批 {len(payload.files)} 个文件）：{resp_msg}"
            )
            self._append_history(payload, notify_type, True, resp_msg, manual=manual)
            if send_notify:
                sample = "\n".join(f"• {p}" for p in payload.files[:5])
                if len(payload.files) > 5:
                    sample += f"\n…等共 {len(payload.files)} 个文件"
                try:
                    self.post_message(
                        mtype=MessageType.Plugin,
                        title=f"CD2 上传完成 → 已通知 CMS ({type_label})",
                        text=f"触发时间：{payload.triggered_at}\n触发结果：{resp_msg}\n涉及文件：\n{sample}",
                    )
                except Exception as err:
                    logger.warning(f"[CD2上传监控] 发送 MP 消息通知失败：{type(err).__name__}")
            return True

        logger.error(f"[CD2上传监控] 通知 CMS 失败：{resp_msg}")
        self._append_history(payload, notify_type, False, resp_msg, manual=manual)
        return False

    def _append_history(
        self,
        payload: BatchPayload,
        notify_type: str,
        success: bool,
        detail: str,
        manual: bool = False,
    ) -> None:
        """持久化最近 N 条 CMS 通知记录供详情页查看。"""
        try:
            history = self.get_data("history") or []
            if not isinstance(history, list):
                history = []
            entry = {
                "time": payload.triggered_at,
                "mode": "手动测试" if manual else "自动触发",
                "notify_type": notify_type,
                "file_count": len(payload.files),
                "sample": payload.files[0] if payload.files else "",
                "success": success,
                "detail": detail,
            }
            history.insert(0, entry)
            self.save_data("history", history[: self._MAX_HISTORY])
        except Exception as err:
            logger.warning(f"[CD2上传监控] 保存触发历史失败：{type(err).__name__}")

    def _append_upload_history(self, record: Dict[str, Any]) -> None:
        """持久化最近 N 条 MP 整理自动投递 CD2 记录。"""
        with self._lock:
            try:
                history = self.get_data("upload_history") or []
                if not isinstance(history, list):
                    history = []
                history.insert(0, record)
                self.save_data("upload_history", history[: self._MAX_HISTORY])
            except Exception as err:
                logger.warning(f"[CD2自动上传] 保存投递历史失败：{type(err).__name__}")

    def _update_upload_history_outcome(self, outcome: UploadTaskOutcome) -> None:
        """收到 CD2 上传终态后，自动将对应记录更新为「秒传成功 / 流量上传 / 上传失败」等。"""
        target_norm = normalize_cloud_path(outcome.dest_path)
        if not target_norm:
            return
        target_posix = PurePosixPath(target_norm)
        target_dir = str(target_posix.parent)
        target_name = target_posix.name
        is_ok = outcome.status in ("秒传成功", "流量上传", "CD2跳过")

        with self._lock:
            try:
                history = self.get_data("upload_history") or []
                if not isinstance(history, list):
                    history = []

                updated = False
                for entry in history:
                    if not isinstance(entry, dict):
                        continue
                    cur_status = str(entry.get("status") or "")
                    # 仅回填尚在等待中的投递记录（不覆盖已跳过或已完成的历史）
                    if cur_status not in ("", "已投递", "成功"):
                        continue
                    entry_dest_file = normalize_cloud_path(str(entry.get("dest_file") or ""))
                    if entry_dest_file and entry_dest_file == target_norm:
                        matched = True
                    else:
                        entry_dir = normalize_cloud_path(str(entry.get("dest_dir") or ""))
                        entry_src_name = PurePosixPath(
                            str(entry.get("source") or "").replace("\\", "/")
                        ).name
                        matched = (entry_dir == target_dir and entry_src_name == target_name)

                    if matched:
                        entry["status"] = outcome.status
                        entry["success"] = is_ok
                        entry["detail"] = outcome.detail
                        entry["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        updated = True
                        break

                if not updated:
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    history.insert(
                        0,
                        {
                            "time": now_str,
                            "finished_at": now_str,
                            "source": target_name,
                            "dest_dir": target_dir,
                            "dest_file": target_norm,
                            "success": is_ok,
                            "status": outcome.status,
                            "detail": outcome.detail,
                        },
                    )
                self.save_data("upload_history", history[: self._MAX_HISTORY])
            except Exception as err:
                logger.warning(f"[CD2上传监控] 更新上传结果历史失败：{type(err).__name__}")

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """拼装插件配置表单与默认值。"""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "send_notify",
                                            "label": "发送MP通知",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "test_connection",
                                            "label": "保存后测试连接",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "trigger_now",
                                            "label": "保存后立即触发CMS",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cd2_host",
                                            "label": "CloudDrive2 地址",
                                            "placeholder": "10.10.10.40",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 2},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cd2_port",
                                            "label": "端口",
                                            "placeholder": "19798",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cd2_api_token",
                                            "label": "CloudDrive2 API 令牌（推荐，纯内网认证）",
                                            "type": "password",
                                            "placeholder": "在 CD2 网页端 → API令牌 中获取",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cd2_username",
                                            "label": "CloudDrive2 用户名（可选，仅未填令牌时使用）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cd2_password",
                                            "label": "CloudDrive2 密码（可选，仅未填令牌时使用）",
                                            "type": "password",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "auto_upload_enabled",
                                            "label": "MP整理硬链接后自动触发CD2上传",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "copy_conflict_policy",
                                            "label": "CD2重名冲突策略",
                                            "items": [
                                                {"title": "跳过 (Skip)", "value": "skip"},
                                                {"title": "覆盖 (Overwrite)", "value": "overwrite"},
                                                {"title": "重命名 (Rename)", "value": "rename"},
                                            ],
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "upload_extensions",
                                            "label": "自动上传后缀白名单（自动拦截 BDMV/VIDEO_TS 原盘目录）",
                                            "placeholder": DEFAULT_UPLOAD_EXTENSIONS,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "upload_mappings",
                                            "label": "MP整理自动上传映射规则（每行一条：MP本地路径|CD2源路径|CD2目标目录，保留相对子目录结构）",
                                            "rows": 3,
                                            "placeholder": DEFAULT_UPLOAD_MAPPINGS,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "delay_upload_enabled",
                                            "label": "延迟上传（等别人先传命中秒传）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "delay_upload_mode",
                                            "label": "延迟对象",
                                            "items": [
                                                {"title": "仅新发布全集包（推荐）", "value": "fresh_full_pack"},
                                                {"title": "所有全集包", "value": "all_full_pack"},
                                                {"title": "所有新发布资源（含电影单集）", "value": "fresh_all"},
                                            ],
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 2},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "delay_upload_minutes",
                                            "label": "延迟分钟",
                                            "type": "number",
                                            "placeholder": "60",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 2},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "delay_fresh_hours",
                                            "label": "新发布阈值(小时)",
                                            "type": "number",
                                            "placeholder": "6",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 2},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "delay_when_no_pubdate",
                                            "label": "无发布时间仍延迟",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "emby_check_enabled",
                                            "label": "上传前检查 Emby Cloud 库洗版去重（对齐 CMS tidy.yaml）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "emby_skip_equal",
                                            "label": "Cloud 与本地同级版本也跳过上传",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "emby_host",
                                            "label": "Emby 地址",
                                            "placeholder": "http://10.10.10.40:8096",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "emby_api_key",
                                            "label": "Emby API Key",
                                            "type": "password",
                                            "placeholder": "Emby 后台 → API 密钥",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "emby_cloud_dirs",
                                            "label": "Emby Cloud 库路径前缀",
                                            "placeholder": "/Cloud",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "preferred_teams",
                                            "label": "优质制作组白名单（同规格内加分，逗号分隔，默认对齐 CMS tidy.yaml）",
                                            "rows": 2,
                                            "placeholder": DEFAULT_PREFERRED_TEAMS,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "watch_dirs",
                                            "label": "监控目标目录（每行一个，上传完成静默防抖后通知CMS；留空则监控全部上传）",
                                            "rows": 2,
                                            "placeholder": "/459T/Cloud-Media-SynC/待整理文件夹",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "debounce_seconds",
                                            "label": "电影/单集静默时间（秒）",
                                            "type": "number",
                                            "placeholder": "10",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "multi_debounce_seconds",
                                            "label": "多集/整部剧静默时间（秒）",
                                            "type": "number",
                                            "placeholder": "120",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "poll_interval",
                                            "label": "轮询降级间隔（秒）",
                                            "type": "number",
                                            "placeholder": "3",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "only_backup",
                                            "label": "仅监控备份任务",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "watch_fs_change",
                                            "label": "监听目录新建/移入（防秒传漏检）",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cms_domain",
                                            "label": "CMS 地址",
                                            "placeholder": "http://10.10.10.40:9526",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cms_api_token",
                                            "label": "CMS_API_TOKEN",
                                            "type": "password",
                                            "placeholder": "cloud_media_sync",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "cms_notify_type",
                                            "label": "CMS 通知类型",
                                            "items": [
                                                {
                                                    "title": "增量同步+自动整理",
                                                    "value": "auto_organize",
                                                },
                                                {
                                                    "title": "仅增量同步",
                                                    "value": "lift_sync",
                                                },
                                            ],
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": (
                                                "开启「MP整理硬链接后自动触发CD2上传」后，插件会通过 CD2 原生 CopyFile "
                                                "直接提交上传（自动优先 115 秒传，不能秒传时走流量上传），建议同时关闭 CD2 "
                                                "中重复的实时备份任务，并将「仅监控备份任务」保持关闭。"
                                            ),
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "send_notify": False,
            "test_connection": False,
            "trigger_now": False,
            "cd2_host": "10.10.10.40",
            "cd2_port": "19798",
            "cd2_api_token": "",
            "cd2_username": "",
            "cd2_password": "",
            "auto_upload_enabled": False,
            "copy_conflict_policy": "skip",
            "upload_extensions": DEFAULT_UPLOAD_EXTENSIONS,
            "upload_mappings": DEFAULT_UPLOAD_MAPPINGS,
            "delay_upload_enabled": False,
            "delay_upload_mode": "fresh_full_pack",
            "delay_upload_minutes": 60,
            "delay_fresh_hours": 6,
            "delay_when_no_pubdate": True,
            "emby_check_enabled": False,
            "emby_skip_equal": True,
            "emby_host": "http://10.10.10.40:8096",
            "emby_api_key": "",
            "emby_cloud_dirs": "/Cloud",
            "preferred_teams": DEFAULT_PREFERRED_TEAMS,
            "watch_dirs": "/459T/Cloud-Media-SynC/待整理文件夹",
            "debounce_seconds": 10,
            "multi_debounce_seconds": 120,
            "poll_interval": 3,
            "only_backup": False,
            "watch_fs_change": True,
            "cms_domain": "http://10.10.10.40:9526",
            "cms_api_token": "cloud_media_sync",
            "cms_notify_type": "auto_organize",
        }

    def get_page(self) -> List[dict]:
        """渲染运行状态、自动上传投递记录与 CMS 通知历史详情页。"""
        with self._lock:
            monitor = self._monitor
            uploader = self._uploader
            last_check = self._last_check_result or self.get_data("last_check")

        status = monitor.get_status() if monitor else {}
        upload_status = uploader.get_status() if uploader else {}
        history = self.get_data("history") or []
        if not isinstance(history, list):
            history = []
        upload_history = self.get_data("upload_history") or []
        if not isinstance(upload_history, list):
            upload_history = []

        mode = status.get("mode") or ("未启用" if not self._enabled else "未启动")
        last_error = status.get("last_error") or ""
        watch_dirs_text = "、".join(status.get("watch_dirs") or []) or "全部目录"

        debounce_mode = status.get("debounce_mode") or "单集快速"
        effective_debounce = status.get("effective_debounce_seconds") or status.get(
            "debounce_seconds", 10
        )
        multi_reason = status.get("multi_reason") or ""

        cards: List[dict] = [
            {
                "component": "VAlert",
                "props": {
                    "type": "error" if last_error else ("success" if "监听中" in mode else "info"),
                    "variant": "tonal",
                    "class": "mb-3",
                    "text": (
                        f"状态：{mode} ｜ 地址：{status.get('address', '-')}（{status.get('auth_mode', '-')}）"
                        f" ｜ 监控目录：{watch_dirs_text}"
                        f" ｜ 防抖策略：{debounce_mode}({effective_debounce}s"
                        + (f"·{multi_reason}" if multi_reason else "")
                        + ")"
                        f" ｜ 活跃上传：{status.get('active_count', 0)}"
                        f" ｜ 待触发文件：{status.get('pending_count', 0)}"
                        + (
                            f" ｜ 防抖倒计时：{status.get('debounce_remaining_secs', 0)}s"
                            if status.get("pending_count", 0) > 0
                            else ""
                        )
                        + (f" ｜ 错误：{last_error}" if last_error else "")
                    ),
                },
            }
        ]

        if upload_status:
            up_enabled = bool(upload_status.get("enabled"))
            emby_on = bool(upload_status.get("emby_check_enabled"))
            cards.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "success" if up_enabled else "info",
                        "variant": "tonal",
                        "class": "mb-3",
                        "text": (
                            f"MP整理自动上传：{'已启用' if up_enabled else '未启用'}"
                            f" ｜ 映射规则：{upload_status.get('rules_count', 0)} 条"
                            f" ｜ 冲突策略：{upload_status.get('conflict_policy', 'skip')}"
                            f" ｜ Emby Cloud洗版去重：{'已启用' if emby_on else '未启用'}"
                            f" ｜ 待投递队列：{upload_status.get('queue_size', 0)}"
                            f" ｜ 已投递：{upload_status.get('submitted_count', 0)}"
                            f"（跳过 {upload_status.get('skipped_count', 0)}，失败 {upload_status.get('failed_count', 0)}）"
                        ),
                    },
                }
            )

        if isinstance(last_check, dict) and last_check.get("message"):
            cards.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "success" if last_check.get("ok") else "warning",
                        "variant": "tonal",
                        "class": "mb-3",
                        "text": f"上次自检（{last_check.get('checked_at', '-')}）：{last_check.get('message')}",
                    },
                }
            )

        # CMS 通知记录表
        cms_rows = []
        for item in history[:15]:
            ok = bool(item.get("success"))
            cms_rows.append(
                {
                    "component": "tr",
                    "content": [
                        {"component": "td", "text": str(item.get("time", ""))},
                        {"component": "td", "text": str(item.get("mode", ""))},
                        {"component": "td", "text": str(item.get("file_count", 0))},
                        {"component": "td", "text": str(item.get("sample", ""))},
                        {"component": "td", "text": "成功" if ok else "失败"},
                        {"component": "td", "text": str(item.get("detail", ""))},
                    ],
                }
            )
        if not cms_rows:
            cms_rows.append(
                {
                    "component": "tr",
                    "content": [
                        {
                            "component": "td",
                            "props": {"colspan": 6, "class": "text-center"},
                            "text": "暂无 CMS 触发记录",
                        }
                    ],
                }
            )

        cards.append(
            {
                "component": "VTable",
                "props": {"hover": True, "density": "compact", "class": "mb-4"},
                "content": [
                    {
                        "component": "thead",
                        "content": [
                            {
                                "component": "tr",
                                "content": [
                                    {"component": "th", "text": "CMS触发时间"},
                                    {"component": "th", "text": "方式"},
                                    {"component": "th", "text": "文件数"},
                                    {"component": "th", "text": "样例路径"},
                                    {"component": "th", "text": "结果"},
                                    {"component": "th", "text": "详情"},
                                ],
                            }
                        ],
                    },
                    {"component": "tbody", "content": cms_rows},
                ],
            }
        )

        # 延迟待投递队列（重启持久化，支持立即投递/取消）
        delayed_items = uploader.get_delayed_jobs_snapshot() if uploader is not None else []
        if delayed_items:
            d_rows = []
            for d_item in delayed_items[:20]:
                jid = str(d_item.get("job_id") or "")
                d_rows.append(
                    {
                        "component": "tr",
                        "content": [
                            {"component": "td", "text": str(d_item.get("source") or "")},
                            {"component": "td", "text": str(d_item.get("delay_reason") or "")},
                            {
                                "component": "td",
                                "props": {"class": "text-no-wrap"},
                                "text": f"{d_item.get('due_at', '')}（剩 {d_item.get('remaining_minutes', 0)} 分钟）",
                            },
                            {
                                "component": "td",
                                "props": {"class": "text-no-wrap"},
                                "content": [
                                    {
                                        "component": "VBtn",
                                        "props": {"size": "x-small", "color": "primary", "variant": "tonal", "class": "mr-1"},
                                        "text": "立即投递",
                                        "events": {
                                            "click": {
                                                "api": "plugin/CD2UploadNotify/flush_delayed",
                                                "method": "post",
                                                "params": {"job_id": jid},
                                            }
                                        },
                                    },
                                    {
                                        "component": "VBtn",
                                        "props": {"size": "x-small", "color": "error", "variant": "text"},
                                        "text": "取消",
                                        "events": {
                                            "click": {
                                                "api": "plugin/CD2UploadNotify/cancel_delayed",
                                                "method": "post",
                                                "params": {"job_id": jid},
                                            }
                                        },
                                    },
                                ],
                            },
                        ],
                    }
                )
            cards.append(
                {
                    "component": "VCard",
                    "props": {"variant": "outlined", "class": "mb-4"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "d-flex justify-space-between align-center px-4 py-2 ga-2 flex-wrap"},
                            "content": [
                                {
                                    "component": "span",
                                    "props": {"class": "text-subtitle-2 font-weight-bold"},
                                    "text": f"延迟待投递队列（共 {len(delayed_items)} 个，到期自动重新检查 Emby 洗版去重）",
                                },
                                {
                                    "component": "div",
                                    "props": {"class": "d-flex ga-2"},
                                    "content": [
                                        {
                                            "component": "VBtn",
                                            "props": {"size": "x-small", "color": "primary", "variant": "tonal"},
                                            "text": "全部立即投递",
                                            "events": {
                                                "click": {
                                                    "api": "plugin/CD2UploadNotify/flush_delayed",
                                                    "method": "post",
                                                    "params": {"job_id": ""},
                                                }
                                            },
                                        },
                                        {
                                            "component": "VBtn",
                                            "props": {"size": "x-small", "color": "error", "variant": "text"},
                                            "text": "全部取消",
                                            "events": {
                                                "click": {
                                                    "api": "plugin/CD2UploadNotify/cancel_delayed",
                                                    "method": "post",
                                                    "params": {"job_id": ""},
                                                }
                                            },
                                        },
                                    ],
                                },
                            ],
                        },
                        {
                            "component": "VTable",
                            "props": {"hover": True, "density": "compact"},
                            "content": [
                                {
                                    "component": "thead",
                                    "content": [
                                        {
                                            "component": "tr",
                                            "content": [
                                                {"component": "th", "text": "CD2源文件"},
                                                {"component": "th", "text": "延迟原因"},
                                                {"component": "th", "text": "预计投递时间"},
                                                {"component": "th", "text": "操作"},
                                            ],
                                        }
                                    ],
                                },
                                {"component": "tbody", "content": d_rows},
                            ],
                        },
                    ],
                }
            )

        # MP 自动投递 CD2 记录表
        if upload_history or upload_status.get("enabled"):
            up_rows = []
            for item in upload_history[:15]:
                ok = bool(item.get("success"))
                status_text = str(item.get("status") or ("成功" if ok else "失败"))
                up_rows.append(
                    {
                        "component": "tr",
                        "content": [
                            {"component": "td", "text": str(item.get("time", ""))},
                            {"component": "td", "text": str(item.get("source", ""))},
                            {"component": "td", "text": str(item.get("dest_dir", ""))},
                            {"component": "td", "text": status_text},
                            {"component": "td", "text": str(item.get("detail", ""))},
                        ],
                    }
                )
            if not up_rows:
                up_rows.append(
                    {
                        "component": "tr",
                        "content": [
                            {
                                "component": "td",
                                "props": {"colspan": 5, "class": "text-center"},
                                "text": "暂无 MP 自动投递 CD2 记录",
                            }
                        ],
                    }
                )

            cards.append(
                {
                    "component": "VTable",
                    "props": {"hover": True, "density": "compact"},
                    "content": [
                        {
                            "component": "thead",
                            "content": [
                                {
                                    "component": "tr",
                                    "content": [
                                        {"component": "th", "text": "投递时间"},
                                        {"component": "th", "text": "CD2源文件"},
                                        {"component": "th", "text": "目标目录"},
                                        {"component": "th", "text": "结果"},
                                        {"component": "th", "text": "详情"},
                                    ],
                                }
                            ],
                        },
                        {"component": "tbody", "content": up_rows},
                    ],
                }
            )

        return [
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": cards,
                    }
                ],
            }
        ]

    def stop_service(self) -> None:
        """停止后台监控与自动上传线程并释放资源。"""
        with self._lock:
            monitor = self._monitor
            uploader = self._uploader
            self._monitor = None
            self._uploader = None
            self._enabled = False
        if uploader is not None:
            uploader.stop()
        if monitor is not None:
            monitor.stop()
