"""MoviePilot V3 插件：接收 MDC-NG 刮削完成回调，监控 CloudDrive2 上传队列清空并静默后再通知 CMS 增量同步。"""

from __future__ import annotations

from datetime import datetime
import hmac
import json
from threading import RLock
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Request
from fastapi.responses import JSONResponse

from app.schemas import Response
from app.schemas.types import MessageType
from app.sdk.logging import logger
from app.sdk.network import RequestUtils
from app.sdk.plugin import _PluginBase

from .monitor import (
    DispatchPayload,
    MdcCd2Monitor,
    MdcMonitorConfig,
    parse_watch_dirs,
)


def _safe_int(value: Any, default: int, minimum: int = 0, maximum: int = 86400) -> int:
    """将表单字符串或数值安全转为范围受限的整数。"""
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def extract_webhook_token(
    *,
    query_token: str = "",
    header_token: str = "",
    authorization: str = "",
) -> str:
    """按优先级提取 Webhook 请求中的鉴权令牌。"""
    for candidate in (query_token, header_token):
        cleaned = str(candidate or "").strip()
        if cleaned:
            return cleaned
    auth = str(authorization or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return auth


def summarize_mdc_webhook_payload(
    *,
    method: str,
    query_params: Dict[str, Any],
    body_data: Any,
) -> Tuple[str, bool]:
    """
    将 MDC-NG 回调载荷提取为易读中文摘要，并判断是否为显式测试探测（dry_run）。

    返回 `(summary, is_dry_run)`。
    """
    is_dry_run = str(query_params.get("dry_run") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    data = body_data if isinstance(body_data, dict) else {}
    event_name = str(
        data.get("event")
        or query_params.get("event")
        or data.get("trigger")
        or query_params.get("trigger")
        or ""
    ).strip()

    if event_name.lower() == "test":
        return "MDC-NG 回调连通性测试", True

    parts: List[str] = []
    if event_name:
        parts.append(event_name)

    total = data.get("total_count")
    succeeded = data.get("succeeded_count")
    skipped = data.get("skipped_count")
    failed = data.get("failed_count")
    if any(v is not None for v in (total, succeeded, skipped, failed)):
        stat = f"共 {total if total is not None else '-'} 项"
        sub: List[str] = []
        if succeeded is not None:
            sub.append(f"成功 {succeeded}")
        if skipped is not None:
            sub.append(f"跳过 {skipped}")
        if failed is not None:
            sub.append(f"失败 {failed}")
        if sub:
            stat = f"{stat}（{' / '.join(sub)}）"
        parts.append(stat)

    number = str(data.get("number") or query_params.get("number") or "").strip()
    title = str(data.get("title") or query_params.get("title") or "").strip()
    if number or title:
        item_label = f"{number} {title}".strip()
        parts.append(item_label[:60])

    if not parts:
        parts.append(f"MDC-NG {method.upper()} 回调")

    return " · ".join(parts), is_dry_run


class MdcCd2Notify(_PluginBase):
    """接收 MDC-NG 刮削完成回调，等待 CloudDrive2 上传全部完成并静默后通知 CMS 增量同步。"""

    # 插件名称
    plugin_name = "MDC刮削上传通知CMS"
    # 插件描述
    plugin_desc = "接收 MDC-NG 刮削完成 Webhook 回调，监控 CloudDrive2 上传队列清空并静默防抖后，再通知 CMS 9525 执行增量同步，彻底避免文件未传完就同步导致漏图/漏NFO。"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/gctts/MoviePilot-Plugins/main/icons/cd2uploadnotify.png"
    # 插件版本
    plugin_version = "1.0.0"
    # 插件作者
    plugin_author = "gctts"
    # 作者主页
    author_url = "https://github.com/gctts/MoviePilot-Plugins"
    # 插件配置项 ID 前缀
    plugin_config_prefix = "mdccd2notify_"
    # 加载顺序
    plugin_order = 21
    # 可使用的用户级别
    auth_level = 1

    _MAX_HISTORY = 30

    def __init__(self) -> None:
        super().__init__()
        self._lock = RLock()
        self._enabled: bool = False
        self._monitor: Optional[MdcCd2Monitor] = None
        self._config: Dict[str, Any] = {}
        self._webhook_token: str = ""
        self._cms_domain: str = "http://10.10.10.40:9525"
        self._cms_api_token: str = "cloud_media_sync"
        self._cms_notify_type: str = "default"
        self._send_notify: bool = False
        self._last_check_result: Optional[Dict[str, Any]] = None

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """加载配置，按需执行一次自检/手动触发，并重启后台监控线程。"""
        self.stop_service()
        cfg = dict(config or {})

        with self._lock:
            self._config = cfg
            self._enabled = bool(cfg.get("enabled", False))
            self._webhook_token = str(cfg.get("webhook_token") or "").strip()
            self._cms_domain = (
                str(cfg.get("cms_domain") or "http://10.10.10.40:9525")
                .strip()
                .rstrip("/")
            )
            self._cms_api_token = str(
                cfg.get("cms_api_token") or "cloud_media_sync"
            ).strip()
            self._cms_notify_type = str(
                cfg.get("cms_notify_type") or "default"
            ).strip()
            self._send_notify = bool(cfg.get("send_notify", False))

            watch_dirs = parse_watch_dirs(
                cfg.get("watch_dirs")
                if cfg.get("watch_dirs") is not None
                else "/459T/Cloud-Media-SynC/Media_115_Strm/9KG"
            )
            monitor_cfg = MdcMonitorConfig(
                host=str(cfg.get("cd2_host") or "10.10.10.50").strip(),
                port=str(cfg.get("cd2_port") or "19798").strip(),
                api_token=str(cfg.get("cd2_api_token") or "").strip(),
                username=str(cfg.get("cd2_username") or "").strip(),
                password=str(cfg.get("cd2_password") or ""),
                watch_dirs=watch_dirs,
                initial_wait_seconds=_safe_int(
                    cfg.get("initial_wait_seconds"), default=15, minimum=0, maximum=1800
                ),
                debounce_seconds=_safe_int(
                    cfg.get("debounce_seconds"), default=20, minimum=1, maximum=3600
                ),
                max_wait_seconds=_safe_int(
                    cfg.get("max_wait_seconds"), default=7200, minimum=0, maximum=86400
                ),
                trigger_on_max_wait_timeout=bool(
                    cfg.get("trigger_on_max_wait_timeout", True)
                ),
                poll_interval=_safe_int(
                    cfg.get("poll_interval"), default=3, minimum=1, maximum=300
                ),
                active_recheck_seconds=_safe_int(
                    cfg.get("active_recheck_seconds"), default=10, minimum=3, maximum=300
                ),
                only_backup=bool(cfg.get("only_backup", False)),
                watch_fs_change=bool(cfg.get("watch_fs_change", True)),
                require_webhook=bool(cfg.get("require_webhook", True)),
            )

            monitor = MdcCd2Monitor(
                config=monitor_cfg,
                on_trigger=self._notify_cms,
                logger=logger,
            )
            self._monitor = monitor

        # 一次性操作按钮开关：执行后自动复位
        test_now = bool(cfg.get("test_connection_now", False))
        trigger_now = bool(cfg.get("trigger_now", False))
        if test_now or trigger_now:
            cfg["test_connection_now"] = False
            cfg["trigger_now"] = False
            self.update_config(cfg)

        if test_now:
            check_res = monitor.test_connection()
            check_res["checked_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with self._lock:
                self._last_check_result = check_res
            self.save_data("last_check", check_res)
            if check_res.get("ok"):
                logger.info(f"[MDC-CD2联动] 连接自检通过：{check_res.get('message')}")
            else:
                logger.warning(f"[MDC-CD2联动] 连接自检未通过：{check_res.get('message')}")

        if trigger_now:
            manual_payload = DispatchPayload(
                batch_id=0,
                reason="manual",
                webhook_count=0,
                webhook_summaries=["配置页手动触发测试"],
                uploaded_files=[],
                failed_files=[],
                active_at_trigger=0,
                waited_seconds=0.0,
                triggered_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            self._notify_cms(manual_payload, manual=True)

        if self._enabled:
            if not monitor_cfg.api_token and not (
                monitor_cfg.username and monitor_cfg.password
            ):
                logger.warning(
                    "[MDC-CD2联动] 插件已启用，但尚未配置 CloudDrive2 API 令牌或账号密码，暂不启动后台监听"
                )
                return
            monitor.start()

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_service(self) -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """注册供 MDC-NG 回调调用的 Webhook 接口及详情页控制接口。"""
        return [
            {
                "path": "/webhook",
                "endpoint": self.api_webhook,
                "allow_anonymous": True,
                "methods": ["GET", "POST"],
                "summary": "接收 MDC-NG 刮削完成回调并开始等待 CD2 上传完成",
            },
            {
                "path": "/status",
                "endpoint": self.api_status,
                "auth": "bear",
                "methods": ["GET"],
                "summary": "获取插件实时监控与等待状态",
            },
            {
                "path": "/trigger_now",
                "endpoint": self.api_trigger_now,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "立即手动触发 CMS 增量同步",
            },
            {
                "path": "/cancel_pending",
                "endpoint": self.api_cancel_pending,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "取消当前等待中的同步批次",
            },
        ]

    async def api_webhook(self, request: Request, token: str = "") -> Any:
        """
        接收 MDC-NG 刮削完成的 Webhook 回调（兼容 GET 与 POST JSON）。

        URL 示例：
        `http://10.10.10.40:3000/api/v1/plugin/MdcCd2Notify/webhook?token=你的密钥`
        """
        with self._lock:
            enabled = self._enabled
            expected_token = self._webhook_token
            monitor = self._monitor

        provided = extract_webhook_token(
            query_token=token or request.query_params.get("token", ""),
            header_token=request.headers.get("x-webhook-token", ""),
            authorization=request.headers.get("authorization", ""),
        )
        if expected_token and not hmac.compare_digest(provided, expected_token):
            logger.warning("[MDC-CD2联动] 拒绝未授权的 MDC-NG Webhook 请求（密钥不匹配）")
            return JSONResponse(
                status_code=401,
                content={"success": False, "message": "Webhook 密钥校验失败"},
            )

        body_data: Any = None
        if request.method.upper() == "POST":
            try:
                raw_body = await request.body()
                if raw_body:
                    body_data = json.loads(raw_body.decode("utf-8", errors="ignore"))
            except Exception:
                body_data = None

        query_dict = dict(request.query_params)
        summary, is_dry_run = summarize_mdc_webhook_payload(
            method=request.method,
            query_params=query_dict,
            body_data=body_data,
        )

        if not enabled or monitor is None:
            self._append_webhook_history(
                summary=summary,
                accepted=False,
                detail="插件未启用，已忽略",
            )
            return JSONResponse(
                status_code=503,
                content={"success": False, "message": "插件尚未启用，请先在 MoviePilot 中启用并保存配置"},
            )

        if is_dry_run:
            self._append_webhook_history(
                summary=summary,
                accepted=True,
                detail="连通性测试通过（未触发 CMS）",
            )
            return Response(
                success=True,
                message="MDC-CD2 联动插件连通性测试正常",
                data={"dry_run": True, "summary": summary},
            )

        info = monitor.receive_webhook(summary)
        self._append_webhook_history(
            summary=summary,
            accepted=True,
            detail=(
                f"批次 #{info['batch_id']}（累计 {info['webhook_count']} 次回调，"
                f"当前活跃上传 {info['active_count']} 个）"
            ),
        )
        return Response(
            success=True,
            message="已接收 MDC-NG 回调，正在监控 CloudDrive2 上传任务，完成后自动通知 CMS 增量同步",
            data=info,
        )

    def api_status(self) -> Response:
        with self._lock:
            enabled = self._enabled
            monitor = self._monitor
            last_check = self._last_check_result or self.get_data("last_check")
        status = monitor.get_status() if monitor is not None else {"mode": "未启用"}
        return Response(
            success=True,
            message="ok",
            data={
                "enabled": enabled,
                "status": status,
                "last_check": last_check,
            },
        )

    def api_trigger_now(self) -> Response:
        with self._lock:
            monitor = self._monitor
        payload = DispatchPayload(
            batch_id=0,
            reason="manual",
            webhook_count=0,
            webhook_summaries=["详情页手动立即触发"],
            uploaded_files=[],
            failed_files=[],
            active_at_trigger=0,
            waited_seconds=0.0,
            triggered_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        ok = self._notify_cms(payload, manual=True)
        if ok and monitor is not None:
            monitor.cancel_pending()
        return Response(
            success=ok,
            message="已发送 CMS 增量同步通知" if ok else "通知 CMS 失败，请查看详情页日志",
        )

    def api_cancel_pending(self) -> Response:
        with self._lock:
            monitor = self._monitor
        if monitor is None:
            return Response(success=False, message="监控未启动")
        cancelled = monitor.cancel_pending()
        return Response(
            success=True,
            message="已取消当前等待批次" if cancelled else "当前没有等待中的批次",
            data={"cancelled": cancelled},
        )

    def _notify_cms(self, payload: DispatchPayload, manual: bool = False) -> bool:
        """向 CMS 9525 发送增量同步触发请求并记录历史。"""
        with self._lock:
            domain = self._cms_domain
            token = self._cms_api_token
            notify_type = self._cms_notify_type or "default"
            send_notify = self._send_notify

        if not domain or not token:
            msg = "CMS 地址或 Token 未配置，跳过通知"
            logger.error(f"[MDC-CD2联动] {msg}")
            self._append_cms_history(payload, notify_type, False, msg, manual=manual)
            return False

        url = f"{domain}/api/sync/lift_by_token"
        params: Dict[str, str] = {"token": token}
        if notify_type and notify_type != "default":
            params["type"] = notify_type

        type_label = {
            "default": "增量同步(默认)",
            "lift_sync": "增量同步(lift_sync)",
            "auto_organize": "增量同步+自动整理",
        }.get(notify_type, notify_type)

        try:
            response = RequestUtils(timeout=30).get_res(url, params=params)
        except Exception as err:
            msg = f"请求 CMS 异常：{type(err).__name__}"
            logger.error(f"[MDC-CD2联动] {msg}")
            self._append_cms_history(payload, notify_type, False, msg, manual=manual)
            return False

        if response is None:
            msg = "请求 CMS 未收到响应"
            logger.error(f"[MDC-CD2联动] {msg}")
            self._append_cms_history(payload, notify_type, False, msg, manual=manual)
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

        reason_label = {
            "webhook_cd2_done": "MDC回调→CD2传完",
            "webhook_timeout_fallback": "MDC回调→等待超时兜底",
            "cd2_only": "CD2传完自动触发",
            "manual": "手动触发",
        }.get(payload.reason, payload.reason)

        if ok:
            logger.info(
                f"[MDC-CD2联动] 已通知 CMS 执行「{type_label}」"
                f"（{reason_label}，等待 {payload.waited_seconds:.0f}s，合并 {payload.webhook_count} 次回调，"
                f"捕获 {len(payload.uploaded_files)} 个上传文件）：{resp_msg}"
            )
            self._append_cms_history(payload, notify_type, True, resp_msg, manual=manual)
            if send_notify:
                summary_text = "\n".join(f"• {s}" for s in payload.webhook_summaries[:5]) or "无"
                try:
                    self.post_message(
                        mtype=MessageType.Plugin,
                        title=f"MDC 刮削上传完成 → 已通知 CMS ({type_label})",
                        text=(
                            f"触发方式：{reason_label}\n"
                            f"触发时间：{payload.triggered_at}\n"
                            f"等待耗时：{payload.waited_seconds:.0f} 秒\n"
                            f"CD2 捕获上传完成：{len(payload.uploaded_files)} 个（失败 {len(payload.failed_files)} 个）\n"
                            f"CMS 响应：{resp_msg}\n"
                            f"MDC 回调摘要：\n{summary_text}"
                        ),
                    )
                except Exception as err:
                    logger.warning(f"[MDC-CD2联动] 发送 MP 消息通知失败：{type(err).__name__}")
            return True

        logger.error(f"[MDC-CD2联动] 通知 CMS 失败：{resp_msg}")
        self._append_cms_history(payload, notify_type, False, resp_msg, manual=manual)
        return False

    def _append_webhook_history(self, *, summary: str, accepted: bool, detail: str) -> None:
        with self._lock:
            try:
                history = self.get_data("webhook_history") or []
                if not isinstance(history, list):
                    history = []
                history.insert(
                    0,
                    {
                        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "summary": summary,
                        "accepted": accepted,
                        "detail": detail,
                    },
                )
                self.save_data("webhook_history", history[: self._MAX_HISTORY])
            except Exception as err:
                logger.warning(f"[MDC-CD2联动] 保存 Webhook 历史失败：{type(err).__name__}")

    def _append_cms_history(
        self,
        payload: DispatchPayload,
        notify_type: str,
        success: bool,
        detail: str,
        manual: bool = False,
    ) -> None:
        with self._lock:
            try:
                history = self.get_data("cms_history") or []
                if not isinstance(history, list):
                    history = []
                reason_label = {
                    "webhook_cd2_done": "MDC→CD2完成",
                    "webhook_timeout_fallback": "超时兜底",
                    "cd2_only": "CD2自动",
                    "manual": "手动触发",
                }.get(payload.reason, payload.reason)
                history.insert(
                    0,
                    {
                        "time": payload.triggered_at,
                        "mode": "手动触发" if manual else reason_label,
                        "notify_type": notify_type,
                        "webhook_count": payload.webhook_count,
                        "file_count": len(payload.uploaded_files),
                        "waited_seconds": payload.waited_seconds,
                        "sample": (
                            payload.webhook_summaries[-1]
                            if payload.webhook_summaries
                            else (payload.uploaded_files[0] if payload.uploaded_files else "-")
                        ),
                        "success": success,
                        "detail": detail,
                    },
                )
                self.save_data("cms_history", history[: self._MAX_HISTORY])
            except Exception as err:
                logger.warning(f"[MDC-CD2联动] 保存 CMS 触发历史失败：{type(err).__name__}")

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """配置表单（原生 Vuetify 布局，开箱即用）。"""
        with self._lock:
            tok = self._webhook_token
        webhook_hint = (
            f"http://10.10.10.40:3000/api/v1/plugin/MdcCd2Notify/webhook?token={tok}"
            if tok
            else "http://10.10.10.40:3000/api/v1/plugin/MdcCd2Notify/webhook"
        )
        form = [
            {
                "component": "VForm",
                "content": [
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
                                                f"MDC-NG 通知回调目标 URL（支持 GET 或 POST JSON）：{webhook_hint}"
                                                "  ｜  收到回调后会自动等待 CloudDrive2 上传任务全部完成并静默，再通知 CMS 9525 执行增量同步。"
                                            ),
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
                                            "model": "require_webhook",
                                            "label": "仅在收到 MDC 回调后触发",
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
                                            "label": "触发后发送 MP 消息通知",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "webhook_token",
                                            "label": "Webhook 访问密钥（可选）",
                                            "placeholder": "留空则内网免密",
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
                                            "placeholder": "10.10.10.50",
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
                                            "label": "CD2 端口",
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
                                            "label": "CloudDrive2 API 令牌（推荐，离线本地认证）",
                                            "type": "password",
                                            "placeholder": "CD2 系统管理 → API 令牌（需勾选 获取传输任务 + 推送消息）",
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
                                            "label": "CD2 用户名（未填令牌时使用）",
                                            "placeholder": "可选",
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
                                            "label": "CD2 密码（未填令牌时使用）",
                                            "type": "password",
                                            "placeholder": "可选",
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
                                            "model": "watch_dirs",
                                            "label": "监控的 CD2 上传目录（每行一个，留空则监控该 CD2 全部上传任务）",
                                            "rows": 2,
                                            "placeholder": "/459T/Cloud-Media-SynC/Media_115_Strm/9KG",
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
                                        "component": "VTextField",
                                        "props": {
                                            "model": "initial_wait_seconds",
                                            "label": "回调后初始观察(秒)",
                                            "type": "number",
                                            "placeholder": "15",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "debounce_seconds",
                                            "label": "队列清空静默防抖(秒)",
                                            "type": "number",
                                            "placeholder": "20",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "max_wait_seconds",
                                            "label": "最长等待超时(秒，0无限)",
                                            "type": "number",
                                            "placeholder": "7200",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "poll_interval",
                                            "label": "轮询降级间隔(秒)",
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
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "watch_fs_change",
                                            "label": "监听目录新建/重命名防秒传漏检",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "trigger_on_max_wait_timeout",
                                            "label": "超时后仍兜底触发一次 CMS",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "only_backup",
                                            "label": "仅监控 CD2 备份来源任务",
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
                                "props": {"cols": 12, "md": 5},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cms_domain",
                                            "label": "CMS 地址",
                                            "placeholder": "http://10.10.10.40:9525",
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
                                            "label": "CMS API Token",
                                            "type": "password",
                                            "placeholder": "cloud_media_sync",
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
                                            "model": "cms_notify_type",
                                            "label": "CMS 同步类型",
                                            "items": [
                                                {"title": "默认增量同步(不传type)", "value": "default"},
                                                {"title": "增量同步 (lift_sync)", "value": "lift_sync"},
                                                {"title": "增量+自动整理 (auto_organize)", "value": "auto_organize"},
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
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "test_connection_now",
                                            "label": "保存时立刻测试 CD2 连接与权限（单次生效）",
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
                                            "model": "trigger_now",
                                            "label": "保存时立刻发送一次 CMS 增量测试（单次生效）",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                ],
            }
        ]
        defaults = {
            "enabled": False,
            "require_webhook": True,
            "send_notify": False,
            "webhook_token": "",
            "cd2_host": "10.10.10.50",
            "cd2_port": "19798",
            "cd2_api_token": "",
            "cd2_username": "",
            "cd2_password": "",
            "watch_dirs": "/459T/Cloud-Media-SynC/Media_115_Strm/9KG",
            "initial_wait_seconds": 15,
            "debounce_seconds": 20,
            "max_wait_seconds": 7200,
            "poll_interval": 3,
            "active_recheck_seconds": 10,
            "watch_fs_change": True,
            "trigger_on_max_wait_timeout": True,
            "only_backup": False,
            "cms_domain": "http://10.10.10.40:9525",
            "cms_api_token": "cloud_media_sync",
            "cms_notify_type": "default",
            "test_connection_now": False,
            "trigger_now": False,
        }
        return form, defaults

    def get_page(self) -> List[dict]:
        """详情监控页：展示实时门控状态、活跃上传队列、Webhook 与 CMS 触发历史。"""
        with self._lock:
            monitor = self._monitor
            enabled = self._enabled
            last_check = self._last_check_result or self.get_data("last_check")
            tok = self._webhook_token
            cms_domain = self._cms_domain

        status = monitor.get_status() if monitor is not None else {"mode": "未启用", "stage": "未启用"}
        webhook_history = self.get_data("webhook_history") or []
        cms_history = self.get_data("cms_history") or []

        mode = str(status.get("mode") or "未启动")
        stage = str(status.get("stage") or "未启动")
        last_error = str(status.get("last_error") or "")
        watch_dirs = status.get("watch_dirs") or []
        watch_dirs_text = ", ".join(watch_dirs) if watch_dirs else "全部目录"
        webhook_url = (
            f"http://10.10.10.40:3000/api/v1/plugin/MdcCd2Notify/webhook?token={tok}"
            if tok
            else "http://10.10.10.40:3000/api/v1/plugin/MdcCd2Notify/webhook"
        )

        cards: List[dict] = [
            {
                "component": "VAlert",
                "props": {
                    "type": "error" if last_error else ("warning" if status.get("armed") else ("success" if enabled and "监听中" in mode else "info")),
                    "variant": "tonal",
                    "class": "mb-3",
                    "text": (
                        f"当前阶段：{stage} ｜ CD2 连接：{mode}（{status.get('address', '-')} / {status.get('auth_mode', '-')}）"
                        f" ｜ 监控目录：{watch_dirs_text}"
                        f" ｜ 活跃上传：{status.get('active_count', 0)}"
                        f" ｜ 本批回调：{status.get('webhook_count', 0)} 次"
                        f" ｜ 本批已传完：{status.get('completed_count', 0)} 个"
                        + (f" ｜ 已等待：{status.get('waited_seconds', 0)}s" if status.get("armed") else "")
                        + (f" ｜ 目标 CMS：{cms_domain}" if cms_domain else "")
                        + (f" ｜ 错误：{last_error}" if last_error else "")
                    ),
                },
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "outlined",
                    "class": "mb-3",
                    "text": f"MDC-NG Webhook 回调地址：{webhook_url}",
                },
            },
            {
                "component": "div",
                "props": {"class": "d-flex ga-2 mb-4 flex-wrap"},
                "content": [
                    {
                        "component": "VBtn",
                        "props": {"size": "small", "color": "primary", "variant": "tonal"},
                        "text": "立即通知 CMS 增量同步",
                        "events": {
                            "click": {
                                "api": "plugin/MdcCd2Notify/trigger_now",
                                "method": "post",
                            }
                        },
                    },
                    {
                        "component": "VBtn",
                        "props": {"size": "small", "color": "warning", "variant": "tonal"},
                        "text": "取消当前等待批次",
                        "events": {
                            "click": {
                                "api": "plugin/MdcCd2Notify/cancel_pending",
                                "method": "post",
                            }
                        },
                    },
                ],
            },
        ]

        if isinstance(last_check, dict) and last_check.get("message"):
            cards.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "success" if last_check.get("ok") else "warning",
                        "variant": "tonal",
                        "class": "mb-3",
                        "text": f"上次 CD2 自检（{last_check.get('checked_at', '-')}）：{last_check.get('message')}",
                    },
                }
            )

        active_files = status.get("active_files") or []
        if active_files:
            cards.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "class": "mb-3",
                        "text": "CD2 正在上传中的文件（样例）：" + " ｜ ".join(active_files[:5]),
                    },
                }
            )

        # CMS 触发历史表
        cms_rows = []
        for item in cms_history[:20]:
            ok = bool(item.get("success"))
            cms_rows.append(
                {
                    "component": "tr",
                    "content": [
                        {"component": "td", "text": str(item.get("time", ""))},
                        {"component": "td", "text": str(item.get("mode", ""))},
                        {"component": "td", "text": f"{item.get('waited_seconds', 0)}s"},
                        {"component": "td", "text": f"{item.get('webhook_count', 0)} / {item.get('file_count', 0)}"},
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
                            "props": {"colspan": 7, "class": "text-center"},
                            "text": "暂无 CMS 增量触发记录",
                        }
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
                        "props": {"class": "px-4 py-2 text-subtitle-2 font-weight-bold"},
                        "text": "CMS 增量同步触发历史",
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
                                            {"component": "th", "text": "触发时间"},
                                            {"component": "th", "text": "方式"},
                                            {"component": "th", "text": "等待耗时"},
                                            {"component": "th", "text": "回调/上传数"},
                                            {"component": "th", "text": "摘要"},
                                            {"component": "th", "text": "结果"},
                                            {"component": "th", "text": "详情"},
                                        ],
                                    }
                                ],
                            },
                            {"component": "tbody", "content": cms_rows},
                        ],
                    },
                ],
            }
        )

        # MDC Webhook 接收历史表
        wh_rows = []
        for item in webhook_history[:15]:
            wh_rows.append(
                {
                    "component": "tr",
                    "content": [
                        {"component": "td", "text": str(item.get("time", ""))},
                        {"component": "td", "text": str(item.get("summary", ""))},
                        {"component": "td", "text": "已接收" if item.get("accepted") else "已忽略"},
                        {"component": "td", "text": str(item.get("detail", ""))},
                    ],
                }
            )
        if not wh_rows:
            wh_rows.append(
                {
                    "component": "tr",
                    "content": [
                        {
                            "component": "td",
                            "props": {"colspan": 4, "class": "text-center"},
                            "text": "暂无 MDC-NG Webhook 回调记录",
                        }
                    ],
                }
            )

        cards.append(
            {
                "component": "VCard",
                "props": {"variant": "outlined"},
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "px-4 py-2 text-subtitle-2 font-weight-bold"},
                        "text": "MDC-NG Webhook 接收记录",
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
                                            {"component": "th", "text": "接收时间"},
                                            {"component": "th", "text": "回调摘要"},
                                            {"component": "th", "text": "状态"},
                                            {"component": "th", "text": "详情"},
                                        ],
                                    }
                                ],
                            },
                            {"component": "tbody", "content": wh_rows},
                        ],
                    },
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
        """停止后台监控线程并释放 gRPC 连接。"""
        with self._lock:
            monitor = self._monitor
            self._monitor = None
            self._enabled = False
        if monitor is not None:
            monitor.stop()
