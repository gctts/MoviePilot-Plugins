"""MdcCd2Notify 插件单元测试：覆盖门控状态机、CD2 队列复核、超时兜底、Webhook 鉴权与 CMS 通知。"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest


ROOT_DIR = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT_DIR / "plugins.v3" / "mdccd2notify"

_monitor_spec = importlib.util.spec_from_file_location(
    "mdccd2notify_monitor", str(PLUGIN_DIR / "monitor.py")
)
assert _monitor_spec and _monitor_spec.loader
_monitor_mod = importlib.util.module_from_spec(_monitor_spec)
sys.modules["mdccd2notify_monitor"] = _monitor_mod
_monitor_spec.loader.exec_module(_monitor_mod)

FS_CHANGE_CREATE = _monitor_mod.FS_CHANGE_CREATE
MdcCd2Monitor = _monitor_mod.MdcCd2Monitor
MdcMonitorConfig = _monitor_mod.MdcMonitorConfig
PUSH_TYPE_FILE_SYSTEM_CHANGE = _monitor_mod.PUSH_TYPE_FILE_SYSTEM_CHANGE
PUSH_TYPE_UPLOADER_COUNT = _monitor_mod.PUSH_TYPE_UPLOADER_COUNT
STATUS_FINISH = _monitor_mod.STATUS_FINISH
STATUS_TRANSFER = _monitor_mod.STATUS_TRANSFER
WebhookGatedTracker = _monitor_mod.WebhookGatedTracker
clean_api_token = _monitor_mod.clean_api_token
normalize_cloud_path = _monitor_mod.normalize_cloud_path
parse_watch_dirs = _monitor_mod.parse_watch_dirs
path_matches_watch_dirs = _monitor_mod.path_matches_watch_dirs


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def debug(self, msg: str) -> None:
        self.records.append(("debug", msg))

    def info(self, msg: str) -> None:
        self.records.append(("info", msg))

    def warning(self, msg: str) -> None:
        self.records.append(("warning", msg))

    def error(self, msg: str) -> None:
        self.records.append(("error", msg))


class TestHelpers(unittest.TestCase):
    def test_clean_token_strips_bearer(self) -> None:
        self.assertEqual(clean_api_token("  Bearer abc123  "), "abc123")
        self.assertEqual(clean_api_token("bearer xyz"), "xyz")
        self.assertEqual(clean_api_token("plain_tok"), "plain_tok")

    def test_watch_dir_matching(self) -> None:
        dirs = parse_watch_dirs(
            "/459T/Cloud-Media-SynC/Media_115_Strm/9KG\n/459T/Cloud-Media-SynC/Media_115_Strm/修仙/"
        )
        self.assertTrue(
            path_matches_watch_dirs(
                "/459T/Cloud-Media-SynC/Media_115_Strm/9KG/中字有码/ABC-123/poster.jpg",
                dirs,
            )
        )
        self.assertFalse(
            path_matches_watch_dirs(
                "/459T/Cloud-Media-SynC/待整理文件夹/movie.mkv",
                dirs,
            )
        )
        self.assertTrue(path_matches_watch_dirs("/any/path/file.jpg", []))
        self.assertEqual(normalize_cloud_path("459T\\a//b/"), "/459T/a/b")


class TestWebhookGatedTracker(unittest.TestCase):
    def test_cd2_activity_without_webhook_does_not_trigger_when_gated(self) -> None:
        clock = FakeClock()
        tracker = WebhookGatedTracker(
            watch_dirs=["/459T/9KG"],
            initial_wait_seconds=15,
            debounce_seconds=20,
            require_webhook=True,
            clock=clock,
        )
        tracker.handle_upload_info(
            key="k1",
            dest_path="/459T/9KG/A/poster.jpg",
            status_enum=STATUS_TRANSFER,
            status_text="Transfer",
        )
        tracker.handle_upload_info(
            key="k1",
            dest_path="/459T/9KG/A/poster.jpg",
            status_enum=STATUS_FINISH,
            status_text="Finish",
        )
        clock.advance(60)
        self.assertIsNone(tracker.ready_reason())

    def test_webhook_waits_for_initial_wait_and_active_uploads_and_debounce(self) -> None:
        clock = FakeClock()
        tracker = WebhookGatedTracker(
            watch_dirs=["/459T/9KG"],
            initial_wait_seconds=15,
            debounce_seconds=20,
            require_webhook=True,
            clock=clock,
        )
        info = tracker.arm_webhook("batch_finished · 共 5 项")
        self.assertTrue(info["is_new_batch"])
        self.assertEqual(info["batch_id"], 1)

        # 刚收到回调 5 秒，即便队列为空也还在初始观察期，不能触发
        clock.advance(5)
        self.assertIsNone(tracker.ready_reason())

        # CD2 进入活跃上传
        tracker.handle_upload_info(
            key="u1",
            dest_path="/459T/9KG/中字有码/TEST-001/poster.jpg",
            status_enum=STATUS_TRANSFER,
            status_text="Transfer",
        )
        clock.advance(30)
        # 活跃任务未结束，绝不触发
        self.assertIsNone(tracker.ready_reason())

        # 上传完成
        tracker.handle_upload_info(
            key="u1",
            dest_path="/459T/9KG/中字有码/TEST-001/poster.jpg",
            status_enum=STATUS_FINISH,
            status_text="Finish",
        )
        clock.advance(19)
        # 静默未满 20 秒
        self.assertIsNone(tracker.ready_reason())

        clock.advance(1)
        self.assertEqual(tracker.ready_reason(), "webhook_cd2_done")
        payload = tracker.begin_dispatch()
        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload.webhook_count, 1)
        self.assertEqual(payload.uploaded_files, ["/459T/9KG/中字有码/TEST-001/poster.jpg"])
        tracker.finish_dispatch(payload, success=True)

        # 触发完成后恢复空闲
        self.assertFalse(tracker.snapshot_status()["armed"])
        self.assertIsNone(tracker.ready_reason())

    def test_multiple_webhooks_merge_and_preserve_new_webhook_during_dispatch(self) -> None:
        clock = FakeClock()
        tracker = WebhookGatedTracker(
            watch_dirs=["/459T/9KG"],
            initial_wait_seconds=10,
            debounce_seconds=10,
            clock=clock,
        )
        tracker.arm_webhook("batch #1")
        clock.advance(8)
        # 第二次回调合并进来并重置计时
        info2 = tracker.arm_webhook("batch #2")
        self.assertFalse(info2["is_new_batch"])
        self.assertEqual(info2["webhook_count"], 2)

        clock.advance(5)
        self.assertIsNone(tracker.ready_reason())

        clock.advance(5)
        payload = tracker.begin_dispatch()
        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload.webhook_count, 2)

        # 模拟通知 CMS 期间又来了一次新回调
        tracker.arm_webhook("batch #3")
        tracker.finish_dispatch(payload, success=True)

        # 不应被误清空，仍保持 armed 等待第 3 批
        snap = tracker.snapshot_status()
        self.assertTrue(snap["armed"])
        self.assertEqual(snap["webhook_count"], 1)
        self.assertEqual(snap["webhook_summaries"], ["batch #3"])

    def test_reconcile_promotes_disappeared_tasks_and_detects_new_active(self) -> None:
        clock = FakeClock()
        tracker = WebhookGatedTracker(
            watch_dirs=["/459T/9KG"],
            initial_wait_seconds=5,
            debounce_seconds=10,
            clock=clock,
        )
        tracker.arm_webhook("batch")
        active_item = SimpleNamespace(
            key="k1",
            destPath="/459T/9KG/A/fanart.jpg",
            operatorType=0,
            statusEnum=STATUS_TRANSFER,
            status="Transfer",
            errorMessage="",
        )
        diff1 = tracker.reconcile_upload_snapshot([active_item])
        self.assertEqual(diff1["active"], 1)
        clock.advance(20)
        self.assertIsNone(tracker.ready_reason())

        # 任务从快照消失（秒传/离队）
        diff2 = tracker.reconcile_upload_snapshot([])
        self.assertEqual(diff2["active"], 0)
        self.assertEqual(diff2["promoted"], 1)
        clock.advance(10)
        self.assertEqual(tracker.ready_reason(), "webhook_cd2_done")

    def test_max_wait_timeout_fallback_and_abort(self) -> None:
        clock = FakeClock()
        tracker_fb = WebhookGatedTracker(
            watch_dirs=["/459T/9KG"],
            initial_wait_seconds=10,
            debounce_seconds=10,
            max_wait_seconds=60,
            trigger_on_max_wait_timeout=True,
            clock=clock,
        )
        tracker_fb.arm_webhook("stuck batch")
        tracker_fb.handle_upload_info(
            key="stuck",
            dest_path="/459T/9KG/A/big.mp4",
            status_enum=STATUS_TRANSFER,
            status_text="Transfer",
        )
        clock.advance(60)
        self.assertEqual(tracker_fb.ready_reason(), "webhook_timeout_fallback")

        tracker_ab = WebhookGatedTracker(
            watch_dirs=["/459T/9KG"],
            initial_wait_seconds=10,
            debounce_seconds=10,
            max_wait_seconds=60,
            trigger_on_max_wait_timeout=False,
            clock=clock,
        )
        tracker_ab.arm_webhook("stuck batch")
        tracker_ab.handle_upload_info(
            key="stuck",
            dest_path="/459T/9KG/A/big.mp4",
            status_enum=STATUS_TRANSFER,
            status_text="Transfer",
        )
        clock.advance(60)
        self.assertEqual(tracker_ab.ready_reason(), "webhook_timeout_abort")

    def test_retry_after_cms_failure(self) -> None:
        clock = FakeClock()
        tracker = WebhookGatedTracker(
            watch_dirs=["/459T/9KG"],
            initial_wait_seconds=5,
            debounce_seconds=5,
            retry_delay_seconds=15,
            max_retries=2,
            clock=clock,
        )
        tracker.arm_webhook("batch")
        clock.advance(5)
        p1 = tracker.begin_dispatch()
        assert p1 is not None
        tracker.finish_dispatch(p1, success=False)

        clock.advance(10)
        self.assertIsNone(tracker.ready_reason())
        clock.advance(5)
        self.assertEqual(tracker.ready_reason(), "webhook_cd2_done")


class TestMonitorIntegration(unittest.TestCase):
    def test_pre_trigger_recheck_blocks_when_cd2_still_uploading(self) -> None:
        logger = FakeLogger()
        triggered: list = []

        class FakeClient:
            def __init__(self, items):
                self._items = items

            def get_upload_file_list(self, get_all=True):
                return SimpleNamespace(uploadFiles=self._items, totalCount=len(self._items))

            def close(self):
                pass

        queue_items = [
            SimpleNamespace(
                key="live1",
                destPath="/459T/9KG/中字有码/X/nfo.nfo",
                operatorType=0,
                statusEnum=STATUS_TRANSFER,
                status="Transfer",
                errorMessage="",
            )
        ]
        cfg = MdcMonitorConfig(
            host="10.10.10.50",
            port="19798",
            api_token="tok",
            watch_dirs=["/459T/9KG"],
            initial_wait_seconds=1,
            debounce_seconds=1,
        )
        mon = MdcCd2Monitor(
            config=cfg,
            on_trigger=lambda p: (triggered.append(p), True)[1],
            logger=logger,
            client_factory=lambda _: FakeClient(queue_items),
        )
        mon.receive_webhook("test")
        # 复核发现还有活跃任务，返回 False 拦截触发
        self.assertFalse(mon._verify_queue_idle(reason="pre_trigger"))
        self.assertEqual(mon.get_status()["active_count"], 1)

        # 队列清空后再复核，返回 True
        queue_items.clear()
        self.assertTrue(mon._verify_queue_idle(reason="pre_trigger"))
        self.assertEqual(mon.get_status()["active_count"], 0)
        self.assertEqual(mon.get_status()["completed_count"], 1)

    def test_push_message_consume(self) -> None:
        logger = FakeLogger()
        cfg = MdcMonitorConfig(host="10.10.10.50", api_token="t", watch_dirs=["/459T/9KG"])
        mon = MdcCd2Monitor(config=cfg, on_trigger=lambda p: True, logger=logger)
        mon.receive_webhook("batch")

        msg_upload = SimpleNamespace(
            messageType=PUSH_TYPE_UPLOADER_COUNT,
            transferTaskStatus=SimpleNamespace(
                uploadCount=1,
                uploadFileStatusChanges=[
                    SimpleNamespace(
                        key="f1",
                        destPath="/459T/9KG/A/poster.jpg",
                        statusEnum=STATUS_TRANSFER,
                        status="Transfer",
                        operatorType=0,
                        errorMessage="",
                    )
                ],
            ),
        )
        mon._consume_push_message(msg_upload)
        self.assertEqual(mon.get_status()["active_count"], 1)

        msg_zero = SimpleNamespace(
            messageType=PUSH_TYPE_UPLOADER_COUNT,
            transferTaskStatus=SimpleNamespace(uploadCount=0, uploadFileStatusChanges=[]),
        )
        mon._consume_push_message(msg_zero)
        self.assertEqual(mon.get_status()["active_count"], 0)
        self.assertEqual(mon.get_status()["completed_count"], 1)

        msg_fs = SimpleNamespace(
            messageType=PUSH_TYPE_FILE_SYSTEM_CHANGE,
            fileSystemChange=SimpleNamespace(
                changeType=FS_CHANGE_CREATE,
                isDirectory=False,
                path="/459T/9KG/A/extra.jpg",
                newPath="",
            ),
        )
        mon._consume_push_message(msg_fs)
        self.assertEqual(mon.get_status()["completed_count"], 2)


class TestPluginWebhookAndCms(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Stub minimal MoviePilot SDK modules for local unit testing without MP container
        cls._orig_modules = {}
        fake_resp_calls: list = []
        cls._fake_resp_calls = fake_resp_calls

        def register(name: str, mod: ModuleType) -> None:
            cls._orig_modules[name] = sys.modules.get(name)
            sys.modules[name] = mod

        # fastapi stubs
        fastapi_mod = ModuleType("fastapi")
        fastapi_mod.Request = object  # type: ignore[attr-defined]
        fastapi_resp = ModuleType("fastapi.responses")

        class FakeJSONResponse:
            def __init__(self, status_code: int, content: dict) -> None:
                self.status_code = status_code
                self.content = content

        fastapi_resp.JSONResponse = FakeJSONResponse  # type: ignore[attr-defined]
        register("fastapi", fastapi_mod)
        register("fastapi.responses", fastapi_resp)

        # app.* stubs
        for name in (
            "app",
            "app.schemas",
            "app.schemas.types",
            "app.sdk",
            "app.sdk.logging",
            "app.sdk.network",
            "app.sdk.plugin",
        ):
            register(name, ModuleType(name))

        class FakeResponse:
            def __init__(self, success: bool = True, message: str = "", data=None) -> None:
                self.success = success
                self.message = message
                self.data = data

        sys.modules["app.schemas"].Response = FakeResponse  # type: ignore[attr-defined]
        sys.modules["app.schemas.types"].MessageType = SimpleNamespace(Plugin="plugin")  # type: ignore[attr-defined]
        sys.modules["app.sdk.logging"].logger = FakeLogger()  # type: ignore[attr-defined]

        class FakeRequestUtils:
            def __init__(self, timeout: int = 30) -> None:
                self.timeout = timeout

            def get_res(self, url: str, params: dict | None = None):
                fake_resp_calls.append((url, dict(params or {})))
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {"code": 200, "msg": "ok"},
                )

        sys.modules["app.sdk.network"].RequestUtils = FakeRequestUtils  # type: ignore[attr-defined]

        class FakePluginBase:
            def __init__(self) -> None:
                self._store: dict = {}
                self._cfg: dict = {}

            def get_data(self, key: str):
                return self._store.get(key)

            def save_data(self, key: str, value) -> None:
                self._store[key] = value

            def update_config(self, cfg: dict) -> None:
                self._cfg = dict(cfg)

            def post_message(self, **kwargs) -> None:
                pass

        sys.modules["app.sdk.plugin"]._PluginBase = FakePluginBase  # type: ignore[attr-defined]

        spec = importlib.util.spec_from_file_location(
            "mdccd2notify",
            str(PLUGIN_DIR / "__init__.py"),
            submodule_search_locations=[str(PLUGIN_DIR)],
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules["mdccd2notify"] = mod
        spec.loader.exec_module(mod)
        cls.plugin_mod = mod

    @classmethod
    def tearDownClass(cls) -> None:
        for name, orig in cls._orig_modules.items():
            if orig is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = orig

    def test_webhook_auth_and_payload_summary(self) -> None:
        mod = self.plugin_mod
        self.assertEqual(
            mod.extract_webhook_token(authorization="Bearer secret123"),
            "secret123",
        )
        summary, dry = mod.summarize_mdc_webhook_payload(
            method="POST",
            query_params={},
            body_data={
                "event": "batch_finished",
                "total_count": 10,
                "succeeded_count": 9,
                "skipped_count": 1,
                "failed_count": 0,
            },
        )
        self.assertFalse(dry)
        self.assertIn("batch_finished", summary)
        self.assertIn("共 10 项", summary)

        plugin = mod.MdcCd2Notify()
        plugin._enabled = True
        plugin._webhook_token = "my-secret"
        plugin._monitor = MdcCd2Monitor(
            config=MdcMonitorConfig(host="10.10.10.50", api_token="t"),
            on_trigger=lambda p: True,
            logger=FakeLogger(),
        )

        class FakeReq:
            def __init__(self, method="POST", query=None, headers=None, raw=b"") -> None:
                self.method = method
                self.query_params = query or {}
                self.headers = headers or {}
                self._raw = raw

            async def body(self) -> bytes:
                return self._raw

        # 错误密钥返回 401
        res_bad = asyncio.run(
            plugin.api_webhook(FakeReq(query={"token": "wrong"}))
        )
        self.assertEqual(res_bad.status_code, 401)

        # 正确密钥成功武装
        res_ok = asyncio.run(
            plugin.api_webhook(
                FakeReq(
                    method="POST",
                    query={"token": "my-secret"},
                    raw=b'{"event":"batch_finished","total_count":3,"succeeded_count":3}',
                )
            )
        )
        self.assertTrue(res_ok.success)
        self.assertTrue(plugin._monitor.get_status()["armed"])

    def test_notify_cms_default_omits_type_param(self) -> None:
        self._fake_resp_calls.clear()
        plugin = self.plugin_mod.MdcCd2Notify()
        plugin._cms_domain = "http://10.10.10.40:9525"
        plugin._cms_api_token = "cloud_media_sync"
        plugin._cms_notify_type = "default"

        from mdccd2notify.monitor import DispatchPayload

        payload = DispatchPayload(
            batch_id=1,
            reason="webhook_cd2_done",
            webhook_count=1,
            webhook_summaries=["batch_finished"],
            uploaded_files=["/459T/9KG/A/poster.jpg"],
            failed_files=[],
            active_at_trigger=0,
            waited_seconds=25.0,
            triggered_at="2026-12-25 21:00:00",
        )
        ok = plugin._notify_cms(payload)
        self.assertTrue(ok)
        self.assertEqual(
            self._fake_resp_calls[-1],
            (
                "http://10.10.10.40:9525/api/sync/lift_by_token",
                {"token": "cloud_media_sync"},
            ),
        )


if __name__ == "__main__":
    unittest.main()
