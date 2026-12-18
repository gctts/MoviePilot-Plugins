"""MoviePilot V3 插件：监控 CloudDrive2 上传任务并在静默期后通知 CMS 自动整理与增量同步。"""

from __future__ import annotations

from datetime import datetime
from threading import RLock
from typing import Any, Dict, List, Optional, Tuple

from app.schemas.types import MessageType
from app.sdk.logging import logger
from app.sdk.network import RequestUtils
from app.sdk.plugin import _PluginBase

from .monitor import (
    BatchPayload,
    CloudDriveUploadMonitor,
    MonitorConfig,
    parse_watch_dirs,
)


def _safe_int(value: Any, default: int, minimum: int = 1, maximum: int = 3600) -> int:
    """将表单输入的字符串或数值安全转为范围受限的整数。"""
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


class CD2UploadNotify(_PluginBase):
    """监控 CloudDrive2 目标目录上传任务，上传完成静默防抖后通知 CMS 自动整理与增量同步。"""

    # 插件名称
    plugin_name = "CD2上传通知CMS"
    # 插件描述
    plugin_desc = "实时监控 CloudDrive2 上传任务，目标目录上传完成静默防抖后自动通知 CMS 执行自动整理与增量同步。"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/gctts/MoviePilot-Plugins/main/icons/cd2uploadnotify.png"
    # 插件版本
    plugin_version = "1.0.1"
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
        self._config: Dict[str, Any] = {}
        self._cms_domain: str = "http://10.10.10.40:9526"
        self._cms_api_token: str = "cloud_media_sync"
        self._cms_notify_type: str = "auto_organize"
        self._send_notify: bool = False
        self._last_check_result: Optional[Dict[str, Any]] = None

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """加载配置，按需执行一次自检/手动触发，并重启后台监控线程。"""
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
            monitor_cfg = MonitorConfig(
                host=str(cfg.get("cd2_host") or "10.10.10.40").strip(),
                port=str(cfg.get("cd2_port") or "19798").strip(),
                api_token=str(cfg.get("cd2_api_token") or "").strip(),
                username=str(cfg.get("cd2_username") or "").strip(),
                password=str(cfg.get("cd2_password") or ""),
                watch_dirs=watch_dirs,
                debounce_seconds=_safe_int(
                    cfg.get("debounce_seconds"), default=10, minimum=1, maximum=1800
                ),
                poll_interval=_safe_int(
                    cfg.get("poll_interval"), default=3, minimum=1, maximum=300
                ),
                only_backup=bool(cfg.get("only_backup", False)),
                watch_fs_change=bool(cfg.get("watch_fs_change", True)),
            )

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

            monitor = CloudDriveUploadMonitor(
                config=monitor_cfg,
                on_trigger=self._notify_cms,
                logger=logger,
            )
            self._monitor = monitor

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

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """本插件暂不注册远程斜杠命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """本插件不额外暴露 HTTP 接口。"""
        return []

    def get_service(self) -> List[Dict[str, Any]]:
        """使用独立守护线程维持 gRPC 实时流，无需额外 Cron 定时任务。"""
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
            response = RequestUtils(timeout=30).get_res(url, params=params)
        except Exception as err:
            # 避免在日志中暴露带 token 的完整 URL，仅记录异常类型
            msg = f"请求 CMS 异常：{type(err).__name__}"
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
        """持久化最近 N 条通知记录供详情页查看。"""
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
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "watch_dirs",
                                            "label": "监控目标目录（每行一个，留空则监控全部上传）",
                                            "rows": 3,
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
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "debounce_seconds",
                                            "label": "静默等待时间（秒）",
                                            "type": "number",
                                            "placeholder": "10",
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
                                            "label": "轮询降级间隔（秒）",
                                            "type": "number",
                                            "placeholder": "3",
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
                                            "model": "only_backup",
                                            "label": "仅监控备份任务",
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
                                                "推荐在 CloudDrive2 网页端「系统管理 → API 令牌」中勾选："
                                                "「获取传输任务 (allow_get_transfer_tasks)」与"
                                                "「推送消息 (allow_push_message)」。使用 API 令牌为纯内网本地认证，"
                                                "不受官方账号服务器网络波动影响。"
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
            "watch_dirs": "/459T/Cloud-Media-SynC/待整理文件夹",
            "debounce_seconds": 10,
            "poll_interval": 3,
            "only_backup": False,
            "watch_fs_change": True,
            "cms_domain": "http://10.10.10.40:9526",
            "cms_api_token": "cloud_media_sync",
            "cms_notify_type": "auto_organize",
        }

    def get_page(self) -> List[dict]:
        """渲染运行状态与最近通知历史详情页。"""
        with self._lock:
            monitor = self._monitor
            last_check = self._last_check_result or self.get_data("last_check")

        status = monitor.get_status() if monitor else {}
        history = self.get_data("history") or []
        if not isinstance(history, list):
            history = []

        mode = status.get("mode") or ("未启用" if not self._enabled else "未启动")
        last_error = status.get("last_error") or ""
        watch_dirs_text = "、".join(status.get("watch_dirs") or []) or "全部目录"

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

        rows = []
        for item in history[:20]:
            ok = bool(item.get("success"))
            rows.append(
                {
                    "component": "tr",
                    "content": [
                        {"component": "td", "text": str(item.get("time", ""))},
                        {"component": "td", "text": str(item.get("mode", ""))},
                        {"component": "td", "text": str(item.get("file_count", 0))},
                        {"component": "td", "text": str(item.get("sample", ""))},
                        {
                            "component": "td",
                            "text": "成功" if ok else "失败",
                        },
                        {"component": "td", "text": str(item.get("detail", ""))},
                    ],
                }
            )

        if not rows:
            rows.append(
                {
                    "component": "tr",
                    "content": [
                        {
                            "component": "td",
                            "props": {"colspan": 6, "class": "text-center"},
                            "text": "暂无触发记录",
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
                                    {"component": "th", "text": "时间"},
                                    {"component": "th", "text": "方式"},
                                    {"component": "th", "text": "文件数"},
                                    {"component": "th", "text": "样例路径"},
                                    {"component": "th", "text": "结果"},
                                    {"component": "th", "text": "详情"},
                                ],
                            }
                        ],
                    },
                    {"component": "tbody", "content": rows},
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
        """停止后台监控线程并释放资源。"""
        with self._lock:
            monitor = self._monitor
            self._monitor = None
            self._enabled = False
        if monitor is not None:
            monitor.stop()
