"""CD2UploadNotify 核心逻辑单元测试。"""

from __future__ import annotations

import importlib.util
import logging
import sys
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins.v3" / "cd2uploadnotify"
# 构造轻量化虚拟包，避免在无 MoviePilot 宿主的本地环境触发 __init__.py 对 app.sdk 的导入
_pkg = types.ModuleType("cd2uploadnotify")
_pkg.__path__ = [str(PLUGIN_DIR)]
sys.modules["cd2uploadnotify"] = _pkg

_spec = importlib.util.spec_from_file_location(
    "cd2uploadnotify.monitor", PLUGIN_DIR / "monitor.py"
)
assert _spec and _spec.loader
_monitor_mod = importlib.util.module_from_spec(_spec)
sys.modules["cd2uploadnotify.monitor"] = _monitor_mod
_spec.loader.exec_module(_monitor_mod)

_emby_spec = importlib.util.spec_from_file_location(
    "cd2uploadnotify.emby_check", PLUGIN_DIR / "emby_check.py"
)
assert _emby_spec and _emby_spec.loader
_emby_mod = importlib.util.module_from_spec(_emby_spec)
sys.modules["cd2uploadnotify.emby_check"] = _emby_mod
_emby_spec.loader.exec_module(_emby_mod)

DEFAULT_PREFERRED_TEAMS = _emby_mod.DEFAULT_PREFERRED_TEAMS
EmbyCheckConfig = _emby_mod.EmbyCheckConfig
EmbyCloudChecker = _emby_mod.EmbyCloudChecker
parse_preferred_teams = _emby_mod.parse_preferred_teams
parse_version_spec = _emby_mod.parse_version_spec
score_version_spec = _emby_mod.score_version_spec

_up_spec = importlib.util.spec_from_file_location(
    "cd2uploadnotify.uploader", PLUGIN_DIR / "uploader.py"
)
assert _up_spec and _up_spec.loader
_uploader_mod = importlib.util.module_from_spec(_up_spec)
sys.modules["cd2uploadnotify.uploader"] = _uploader_mod
_up_spec.loader.exec_module(_uploader_mod)

AutoUploadConfig = _uploader_mod.AutoUploadConfig
CONFLICT_OVERWRITE = _uploader_mod.CONFLICT_OVERWRITE
CONFLICT_SKIP = _uploader_mod.CONFLICT_SKIP
CloudDriveCopyUploader = _uploader_mod.CloudDriveCopyUploader
DownloadBatchHintCache = _uploader_mod.DownloadBatchHintCache
build_upload_job = _uploader_mod.build_upload_job
classify_transfer_batch = _uploader_mod.classify_transfer_batch
detect_multi_episode_source_dir = _uploader_mod.detect_multi_episode_source_dir
extract_local_transfer_paths = _uploader_mod.extract_local_transfer_paths
is_multi_episode_from_meta = _uploader_mod.is_multi_episode_from_meta
parse_extensions = _uploader_mod.parse_extensions
parse_mapping_rules = _uploader_mod.parse_mapping_rules

CloudDriveUploadMonitor = _monitor_mod.CloudDriveUploadMonitor
FS_CHANGE_CREATE = _monitor_mod.FS_CHANGE_CREATE
FS_CHANGE_RENAME = _monitor_mod.FS_CHANGE_RENAME
MonitorConfig = _monitor_mod.MonitorConfig
OPERATOR_BACKUP_FILE = _monitor_mod.OPERATOR_BACKUP_FILE
PUSH_TYPE_FILE_SYSTEM_CHANGE = _monitor_mod.PUSH_TYPE_FILE_SYSTEM_CHANGE
PUSH_TYPE_UPLOADER_COUNT = _monitor_mod.PUSH_TYPE_UPLOADER_COUNT
STATUS_CANCELLED = _monitor_mod.STATUS_CANCELLED
STATUS_ERROR = _monitor_mod.STATUS_ERROR
STATUS_FINISH = _monitor_mod.STATUS_FINISH
STATUS_INQUEUE = _monitor_mod.STATUS_INQUEUE
STATUS_PREPROCESSING = _monitor_mod.STATUS_PREPROCESSING
STATUS_SKIPPED = _monitor_mod.STATUS_SKIPPED
STATUS_TRANSFER = _monitor_mod.STATUS_TRANSFER
UploadDebounceTracker = _monitor_mod.UploadDebounceTracker
classify_upload_transfer_mode = _monitor_mod.classify_upload_transfer_mode
clean_api_token = _monitor_mod.clean_api_token
classify_upload_status = _monitor_mod.classify_upload_status
normalize_cloud_path = _monitor_mod.normalize_cloud_path
parse_watch_dirs = _monitor_mod.parse_watch_dirs
path_matches_watch_dirs = _monitor_mod.path_matches_watch_dirs


class FakeClock:
    """可控虚拟时钟，用于精确验证 10 秒静默防抖与重试时间。"""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakePermissionDenied(Exception):
    """模拟 gRPC PERMISSION_DENIED 异常。"""

    def code(self):
        return "StatusCode.PERMISSION_DENIED"


class TestPathAndStatusHelpers(unittest.TestCase):
    def test_normalize_and_match_watch_dirs(self) -> None:
        dirs = parse_watch_dirs(
            "/459T/Cloud-Media-SynC/待整理文件夹/\n  /459T/其它目录  \n"
        )
        self.assertEqual(
            dirs,
            ["/459T/Cloud-Media-SynC/待整理文件夹", "/459T/其它目录"],
        )
        self.assertTrue(
            path_matches_watch_dirs(
                "/459T/Cloud-Media-SynC/待整理文件夹/电影/test.mkv", dirs
            )
        )
        # 防止同前缀不同目录名误匹配
        self.assertFalse(
            path_matches_watch_dirs(
                "/459T/Cloud-Media-SynC/待整理文件夹2/test.mkv", dirs
            )
        )
        self.assertFalse(path_matches_watch_dirs("/43T/电影/test.mkv", dirs))
        self.assertEqual(normalize_cloud_path(r"\459T\a\\b\ "), "/459T/a/b")

    def test_clean_api_token(self) -> None:
        self.assertEqual(clean_api_token("  Bearer abc-123  "), "abc-123")
        self.assertEqual(clean_api_token("bearer xyz"), "xyz")
        self.assertEqual(clean_api_token("plain-token"), "plain-token")
        cfg = MonitorConfig(api_token="Bearer my-tok")
        self.assertEqual(cfg.api_token, "my-tok")
        self.assertEqual(cfg.effective_active_recheck_seconds, 15)

    def test_classify_upload_status(self) -> None:
        self.assertEqual(classify_upload_status(STATUS_FINISH, ""), "finish")
        self.assertEqual(classify_upload_status(0, "Finish"), "finish")
        self.assertEqual(classify_upload_status(STATUS_TRANSFER, ""), "active")
        self.assertEqual(classify_upload_status(STATUS_INQUEUE, "Inqueue"), "active")
        self.assertEqual(classify_upload_status(STATUS_ERROR, ""), "failed")
        self.assertEqual(classify_upload_status(STATUS_SKIPPED, ""), "failed")
        self.assertEqual(classify_upload_status(STATUS_CANCELLED, ""), "failed")


class TestUploadDebounceTracker(unittest.TestCase):
    WATCH = ["/459T/Cloud-Media-SynC/待整理文件夹"]

    def test_batch_upload_waits_all_finish_and_10s_debounce(self) -> None:
        clock = FakeClock()
        tracker = UploadDebounceTracker(
            watch_dirs=self.WATCH, debounce_seconds=10, clock=clock
        )

        # 两个文件依次进入上传队列
        tracker.handle_upload_info(
            "k1",
            "/459T/Cloud-Media-SynC/待整理文件夹/ep01.mkv",
            STATUS_TRANSFER,
            operator_type=OPERATOR_BACKUP_FILE,
        )
        tracker.handle_upload_info(
            "k2",
            "/459T/Cloud-Media-SynC/待整理文件夹/ep02.mkv",
            STATUS_INQUEUE,
            operator_type=0,  # 非备份来源也应匹配（默认 only_backup=False）
        )

        # k1 先传完，但 k2 还在队列，即使过了 30 秒也不触发
        tracker.handle_upload_info(
            "k1",
            "/459T/Cloud-Media-SynC/待整理文件夹/ep01.mkv",
            STATUS_FINISH,
            operator_type=OPERATOR_BACKUP_FILE,
        )
        clock.advance(30)
        self.assertFalse(tracker.ready_to_dispatch())

        # k2 传完后开始 10 秒倒计时
        tracker.handle_upload_info(
            "k2",
            "/459T/Cloud-Media-SynC/待整理文件夹/ep02.mkv",
            STATUS_FINISH,
            operator_type=0,
        )
        clock.advance(9.9)
        self.assertFalse(tracker.ready_to_dispatch())

        clock.advance(0.2)
        self.assertTrue(tracker.ready_to_dispatch())

        payload = tracker.begin_dispatch()
        assert payload is not None
        self.assertEqual(len(payload.files), 2)

        # 通知进行期间又来了一个新文件，不应被本次 finish_dispatch 清空
        tracker.handle_upload_info(
            "k3",
            "/459T/Cloud-Media-SynC/待整理文件夹/ep03.mkv",
            STATUS_FINISH,
            operator_type=0,
        )
        tracker.finish_dispatch(payload, success=True)

        self.assertEqual(tracker.snapshot_status()["pending_count"], 1)
        clock.advance(10.1)
        self.assertTrue(tracker.ready_to_dispatch())

    def test_upload_count_zero_promotes_vanished_active_tasks(self) -> None:
        clock = FakeClock()
        tracker = UploadDebounceTracker(
            watch_dirs=self.WATCH, debounce_seconds=10, clock=clock
        )

        tracker.handle_upload_info(
            "fast1",
            "/459T/Cloud-Media-SynC/待整理文件夹/instant.mkv",
            STATUS_TRANSFER,
        )
        promoted = tracker.handle_upload_count_zero()
        self.assertEqual(promoted, 1)

        clock.advance(10.0)
        self.assertTrue(tracker.ready_to_dispatch())

    def test_fs_change_captures_instant_create_and_rename(self) -> None:
        clock = FakeClock()
        tracker = UploadDebounceTracker(
            watch_dirs=self.WATCH,
            debounce_seconds=10,
            watch_fs_change=True,
            clock=clock,
        )

        # 目录创建忽略
        self.assertFalse(
            tracker.handle_fs_change(
                FS_CHANGE_CREATE,
                True,
                "/459T/Cloud-Media-SynC/待整理文件夹/新剧",
            )
        )
        # 文件移入命中
        self.assertTrue(
            tracker.handle_fs_change(
                FS_CHANGE_RENAME,
                False,
                "/459T/临时/a.mkv",
                "/459T/Cloud-Media-SynC/待整理文件夹/a.mkv",
            )
        )
        clock.advance(10.0)
        self.assertTrue(tracker.ready_to_dispatch())

    def test_only_backup_filter_and_failed_status_do_not_trigger(self) -> None:
        clock = FakeClock()
        tracker = UploadDebounceTracker(
            watch_dirs=self.WATCH,
            debounce_seconds=10,
            only_backup=True,
            clock=clock,
        )

        # 非备份来源被忽略
        self.assertIsNone(
            tracker.handle_upload_info(
                "mount1",
                "/459T/Cloud-Media-SynC/待整理文件夹/m.mkv",
                STATUS_FINISH,
                operator_type=0,
            )
        )
        # 备份来源但失败/跳过不触发
        tracker.handle_upload_info(
            "bk1",
            "/459T/Cloud-Media-SynC/待整理文件夹/skip.mkv",
            STATUS_TRANSFER,
            operator_type=OPERATOR_BACKUP_FILE,
        )
        tracker.handle_upload_info(
            "bk1",
            "/459T/Cloud-Media-SynC/待整理文件夹/skip.mkv",
            STATUS_SKIPPED,
            operator_type=OPERATOR_BACKUP_FILE,
        )
        clock.advance(20)
        self.assertFalse(tracker.ready_to_dispatch())

    def test_retry_after_cms_failure(self) -> None:
        clock = FakeClock()
        tracker = UploadDebounceTracker(
            watch_dirs=self.WATCH,
            debounce_seconds=10,
            retry_delay_seconds=15,
            max_retries=2,
            clock=clock,
        )
        tracker.handle_upload_info(
            "k1",
            "/459T/Cloud-Media-SynC/待整理文件夹/movie.mkv",
            STATUS_FINISH,
        )
        clock.advance(10)
        payload = tracker.begin_dispatch()
        assert payload is not None
        tracker.finish_dispatch(payload, success=False)

        # 失败后 14 秒内不应重试
        clock.advance(14)
        self.assertFalse(tracker.ready_to_dispatch())
        # 15 秒后允许重试
        clock.advance(2)
        self.assertTrue(tracker.ready_to_dispatch())

    def test_reconcile_snapshot_detects_active_and_disappeared_tasks(self) -> None:
        clock = FakeClock()
        tracker = UploadDebounceTracker(
            watch_dirs=self.WATCH, debounce_seconds=10, clock=clock
        )

        # 第一次轮询：文件传输中
        diff1 = tracker.reconcile_upload_snapshot(
            [
                SimpleNamespace(
                    key="p1",
                    destPath="/459T/Cloud-Media-SynC/待整理文件夹/s01e01.mkv",
                    statusEnum=STATUS_TRANSFER,
                    status="Transfer",
                    operatorType=OPERATOR_BACKUP_FILE,
                )
            ]
        )
        self.assertEqual(diff1["active"], 1)
        self.assertFalse(tracker.ready_to_dispatch())

        # 第二次轮询：列表已空，说明已上传完成离队
        diff2 = tracker.reconcile_upload_snapshot([])
        self.assertEqual(diff2["active"], 0)
        self.assertEqual(diff2["promoted"], 1)

        clock.advance(10)
        self.assertTrue(tracker.ready_to_dispatch())


class TestCloudDriveUploadMonitorIntegration(unittest.TestCase):
    def test_push_stream_with_queue_recheck_and_trigger(self) -> None:
        triggered = []
        queue_snapshots = [
            # 第一次复核假装仍有活跃任务 → 延后
            [
                SimpleNamespace(
                    key="k_late",
                    destPath="/459T/Cloud-Media-SynC/待整理文件夹/late.mkv",
                    statusEnum=STATUS_TRANSFER,
                    status="Transfer",
                    operatorType=OPERATOR_BACKUP_FILE,
                )
            ],
            # 第二次复核队列已清空 → 放行触发
            [],
        ]
        snapshot_idx = {"i": 0}

        stop_stream = SimpleNamespace(flag=False)
        from threading import Event
        stream_release = Event()

        class FakeStub:
            def PushMessage(self, empty, metadata=None):
                yield SimpleNamespace(
                    messageType=PUSH_TYPE_UPLOADER_COUNT,
                    transferTaskStatus=SimpleNamespace(
                        uploadCount=0,
                        uploadFileStatusChanges=[
                            SimpleNamespace(
                                key="k_init",
                                destPath="/459T/Cloud-Media-SynC/待整理文件夹/first.mkv",
                                statusEnum=STATUS_FINISH,
                                status="Finish",
                                operatorType=OPERATOR_BACKUP_FILE,
                            )
                        ],
                    ),
                )
                stream_release.wait(5)

        class FakeClient:
            def __init__(self) -> None:
                self.stub = FakeStub()
                self.jwt_token = "tok"

            def _create_authorized_metadata(self):
                return [("authorization", "Bearer tok")]

            def get_upload_file_list(self, get_all=True):
                idx = min(snapshot_idx["i"], len(queue_snapshots) - 1)
                snapshot_idx["i"] += 1
                return SimpleNamespace(uploadFiles=queue_snapshots[idx], totalCount=len(queue_snapshots[idx]))

            def close(self) -> None:
                stream_release.set()

        created_clients = {"count": 0}

        def make_client(_):
            created_clients["count"] += 1
            return FakeClient()

        cfg = MonitorConfig(
            api_token="tok",
            watch_dirs=["/459T/Cloud-Media-SynC/待整理文件夹"],
            debounce_seconds=1,
            multi_debounce_seconds=1,
            poll_interval=1,
            active_recheck_seconds=1,
        )
        monitor = CloudDriveUploadMonitor(
            config=cfg,
            on_trigger=lambda payload: (triggered.append(payload) or True),
            logger=logging.getLogger("test"),
            client_factory=make_client,
        )
        monitor._empty_pb = lambda: None  # type: ignore[method-assign]
        monitor.start()
        try:
            deadline = time.time() + 6.0
            while not triggered and time.time() < deadline:
                time.sleep(0.1)
            self.assertEqual(len(triggered), 1)
            self.assertGreaterEqual(snapshot_idx["i"], 2)
            # 复用已建立的长连接，不应为每次队列复核新建客户端
            self.assertEqual(created_clients["count"], 1)
            self.assertIn(
                "/459T/Cloud-Media-SynC/待整理文件夹/first.mkv",
                triggered[0].files,
            )
        finally:
            monitor.stop(timeout=2.0)

    def test_active_recheck_deduplicates_info_logs(self) -> None:
        info_logs = []
        debug_logs = []

        class CaptureLogger:
            def info(self, msg, *args):
                info_logs.append(msg % args if args else msg)

            def debug(self, msg, *args):
                debug_logs.append(msg % args if args else msg)

            def warning(self, msg, *args):
                pass

            def error(self, msg, *args):
                pass

        active_items = [
            SimpleNamespace(
                key="a1",
                destPath="/459T/Cloud-Media-SynC/待整理文件夹/big1.mkv",
                statusEnum=STATUS_TRANSFER,
                status="Transfer",
                operatorType=OPERATOR_BACKUP_FILE,
            ),
            SimpleNamespace(
                key="a2",
                destPath="/459T/Cloud-Media-SynC/待整理文件夹/big2.mkv",
                statusEnum=STATUS_INQUEUE,
                status="Inqueue",
                operatorType=OPERATOR_BACKUP_FILE,
            ),
        ]

        class SharedClient:
            def get_upload_file_list(self, get_all=True):
                return SimpleNamespace(uploadFiles=active_items, totalCount=len(active_items))

            def close(self) -> None:
                pass

        cfg = MonitorConfig(
            api_token="tok",
            watch_dirs=["/459T/Cloud-Media-SynC/待整理文件夹"],
        )
        monitor = CloudDriveUploadMonitor(
            config=cfg,
            on_trigger=lambda _: True,
            logger=CaptureLogger(),
        )
        monitor._active_client = SharedClient()

        # 连续 3 次对账活跃数都是 2：仅第 1 次打活跃对账 INFO，后 2 次降级 DEBUG
        self.assertFalse(monitor._verify_queue_idle(reason="active_recheck"))
        self.assertFalse(monitor._verify_queue_idle(reason="active_recheck"))
        self.assertFalse(monitor._verify_queue_idle(reason="active_recheck"))
        recheck_infos = [m for m in info_logs if "活跃上传对账" in m]
        self.assertEqual(len(recheck_infos), 1)
        self.assertEqual(len(debug_logs), 2)

        # 活跃数降为 1 时再次打 1 条活跃对账 INFO（同时产出 big2 的上传结果日志）
        active_items.pop()
        self.assertFalse(monitor._verify_queue_idle(reason="active_recheck"))
        recheck_infos = [m for m in info_logs if "活跃上传对账" in m]
        self.assertEqual(len(recheck_infos), 2)

        # 队列清空时打 1 条归档完成 INFO
        active_items.clear()
        self.assertTrue(monitor._verify_queue_idle(reason="active_recheck"))
        recheck_infos = [m for m in info_logs if "活跃上传对账" in m]
        self.assertEqual(len(recheck_infos), 3)
        outcome_infos = [m for m in info_logs if "上传结果：" in m]
        self.assertEqual(len(outcome_infos), 2)

    def test_fallback_to_polling_when_push_permission_denied(self) -> None:
        triggered = []
        poll_calls = {"n": 0}

        class DeniedPushStub:
            def PushMessage(self, empty, metadata=None):
                raise FakePermissionDenied("push message permission required")

        class PollingClient:
            def __init__(self) -> None:
                self.stub = DeniedPushStub()
                self.jwt_token = "tok"

            def _create_authorized_metadata(self):
                return [("authorization", "Bearer tok")]

            def get_upload_file_list(self, get_all=True):
                poll_calls["n"] += 1
                if poll_calls["n"] == 1:
                    return SimpleNamespace(
                        uploadFiles=[
                            SimpleNamespace(
                                key="poll1",
                                destPath="/459T/Cloud-Media-SynC/待整理文件夹/p.mkv",
                                statusEnum=STATUS_TRANSFER,
                                status="Transfer",
                                operatorType=0,
                            )
                        ],
                        totalCount=1,
                    )
                return SimpleNamespace(uploadFiles=[], totalCount=0)

            def close(self) -> None:
                pass

        cfg = MonitorConfig(
            api_token="tok",
            watch_dirs=["/459T/Cloud-Media-SynC/待整理文件夹"],
            debounce_seconds=1,
            poll_interval=1,
        )
        monitor = CloudDriveUploadMonitor(
            config=cfg,
            on_trigger=lambda payload: (triggered.append(payload) or True),
            logger=logging.getLogger("test"),
            client_factory=lambda _: PollingClient(),
        )
        monitor._empty_pb = lambda: None  # type: ignore[method-assign]
        monitor.start()
        try:
            deadline = time.time() + 6.0
            while not triggered and time.time() < deadline:
                time.sleep(0.1)
            self.assertEqual(len(triggered), 1)
            self.assertIn("轮询", monitor.get_status()["mode"])
        finally:
            monitor.stop(timeout=2.0)


class TestAutoUploadCopyUploader(unittest.TestCase):
    def test_parse_mapping_rules_longest_prefix_and_preserve_structure(self) -> None:
        rules = parse_mapping_rules(
            "/Media/Emby|/Emby|/459T/Cloud-Media-SynC/通用\n"
            "/Media/Emby/电影|/Emby/电影|/459T/Cloud-Media-SynC/待整理文件夹\n"
            "/Media/Emby/电视剧|/Emby/电视剧|/459T/Cloud-Media-SynC/待整理文件夹\n"
        )
        self.assertEqual(len(rules), 3)
        exts = parse_extensions("mp4, mkv, iso, avi, flac")

        # 命中更长的 /Media/Emby/电影 规则并保留相对目录结构
        job = build_upload_job(
            "/Media/Emby/电影/华语电影/功夫 (2026) {tmdbid=1272405}/功夫.mkv",
            rules,
            exts,
            preserve_structure=True,
        )
        assert job is not None
        self.assertEqual(
            job.cd2_source_path,
            "/Emby/电影/华语电影/功夫 (2026) {tmdbid=1272405}/功夫.mkv",
        )
        self.assertEqual(
            job.cd2_dest_dir,
            "/459T/Cloud-Media-SynC/待整理文件夹/华语电影/功夫 (2026) {tmdbid=1272405}",
        )

        # 非白名单后缀（如 .nfo / .jpg）直接忽略
        self.assertIsNone(
            build_upload_job(
                "/Media/Emby/电影/华语电影/功夫 (2026) {tmdbid=1272405}/功夫.nfo",
                rules,
                exts,
            )
        )

    def test_extract_local_transfer_paths(self) -> None:
        # 多文件本地整理
        ev_local = {
            "transferinfo": SimpleNamespace(
                success=True,
                target_diritem=SimpleNamespace(storage="local", path="/Media/Emby/电视剧/剧A"),
                target_item=SimpleNamespace(storage="local", type="dir", path="/Media/Emby/电视剧/剧A"),
                file_list_new=[
                    "/Media/Emby/电视剧/剧A/Season 01/S01E01.mkv",
                    "/Media/Emby/电视剧/剧A/Season 01/S01E02.mkv",
                ],
            )
        }
        self.assertEqual(len(extract_local_transfer_paths(ev_local)), 2)

        # 云盘直接整理应跳过
        ev_cloud = {
            "transferinfo": SimpleNamespace(
                success=True,
                target_diritem=SimpleNamespace(storage="u115", path="/115/剧A"),
                target_item=SimpleNamespace(storage="u115", type="file", path="/115/剧A/S01E01.mkv"),
                file_list_new=["/115/剧A/S01E01.mkv"],
            )
        }
        self.assertEqual(extract_local_transfer_paths(ev_cloud), [])

        # 单文件整理无 file_list_new 时兜底取 target_item.path
        ev_single = {
            "transferinfo": SimpleNamespace(
                success=True,
                target_diritem=SimpleNamespace(storage="local", path="/Media/Emby/电影/片A"),
                target_item=SimpleNamespace(storage="local", type="file", path="/Media/Emby/电影/片A/片A.mkv"),
                file_list_new=[],
            )
        }
        self.assertEqual(
            extract_local_transfer_paths(ev_single),
            ["/Media/Emby/电影/片A/片A.mkv"],
        )

    def test_copy_uploader_creates_subdirs_caches_and_deduplicates(self) -> None:
        created_folders = []
        copied_calls = []
        records = []

        class FakeCopyClient:
            def __init__(self) -> None:
                self.stub = SimpleNamespace()
                self.jwt_token = "tok"

            def create_folder(self, parent_path: str, folder_name: str):
                created_folders.append((parent_path, folder_name))
                return SimpleNamespace(result=SimpleNamespace(success=True, errorMessage=""))

            def copy_file(self, paths, dest_path):
                copied_calls.append((list(paths), dest_path))
                return SimpleNamespace(success=True, errorMessage="")

            def close(self) -> None:
                pass

        clock = FakeClock()
        shared = FakeCopyClient()
        rules = parse_mapping_rules(
            "/Media/Emby/电视剧|/Emby/电视剧|/459T/Cloud-Media-SynC/待整理文件夹"
        )
        uploader = CloudDriveCopyUploader(
            monitor_config=MonitorConfig(api_token="tok"),
            upload_config=AutoUploadConfig(
                enabled=True,
                mappings=rules,
                extensions=parse_extensions("mkv,mp4"),
                conflict_policy="overwrite",
                preserve_structure=True,
                dedupe_window_seconds=30,
            ),
            logger=logging.getLogger("test_uploader"),
            shared_client_getter=lambda: shared,
            on_record=lambda r: records.append(r),
            clock=clock,
        )
        uploader.start()
        try:
            count1 = uploader.enqueue_local_paths(
                [
                    "/Media/Emby/电视剧/国产剧/新聊斋 (2026)/Season 01/S01E01.mkv",
                    "/Media/Emby/电视剧/国产剧/新聊斋 (2026)/Season 01/S01E01.nfo",
                    "/Media/Emby/电视剧/国产剧/新聊斋 (2026)/Season 01/S01E02.mkv",
                ]
            )
            self.assertEqual(count1, 2)
            # 30 秒内重复投递同一文件应去重
            count_dup = uploader.enqueue_local_paths(
                ["/Media/Emby/电视剧/国产剧/新聊斋 (2026)/Season 01/S01E01.mkv"]
            )
            self.assertEqual(count_dup, 0)

            deadline = time.time() + 3.0
            while len(records) < 2 and time.time() < deadline:
                time.sleep(0.05)

            self.assertEqual(len(records), 2)
            self.assertTrue(all(r["success"] for r in records))
            # 同一剧集两集共享 3 级父目录，借助缓存只建 3 次而不是 6 次
            self.assertEqual(
                created_folders,
                [
                    ("/459T/Cloud-Media-SynC/待整理文件夹", "国产剧"),
                    ("/459T/Cloud-Media-SynC/待整理文件夹/国产剧", "新聊斋 (2026)"),
                    ("/459T/Cloud-Media-SynC/待整理文件夹/国产剧/新聊斋 (2026)", "Season 01"),
                ],
            )
            self.assertEqual(
                copied_calls,
                [
                    (
                        ["/Emby/电视剧/国产剧/新聊斋 (2026)/Season 01/S01E01.mkv"],
                        "/459T/Cloud-Media-SynC/待整理文件夹/国产剧/新聊斋 (2026)/Season 01",
                    ),
                    (
                        ["/Emby/电视剧/国产剧/新聊斋 (2026)/Season 01/S01E02.mkv"],
                        "/459T/Cloud-Media-SynC/待整理文件夹/国产剧/新聊斋 (2026)/Season 01",
                    ),
                ],
            )
        finally:
            uploader.stop(timeout=2.0)


class TestAdaptiveDebounceAndDownloadClassification(unittest.TestCase):
    WATCH = ["/459T/Cloud-Media-SynC/待整理文件夹"]

    def test_single_vs_multi_debounce_and_reset_after_dispatch(self) -> None:
        clock = FakeClock()
        tracker = UploadDebounceTracker(
            watch_dirs=self.WATCH,
            debounce_seconds=10,
            multi_debounce_seconds=120,
            clock=clock,
        )

        # 场景 1：单部电影 → 10 秒触发
        tracker.handle_upload_info(
            "m1",
            "/459T/Cloud-Media-SynC/待整理文件夹/华语电影/功夫 (2026)/功夫.mkv",
            STATUS_FINISH,
        )
        self.assertEqual(tracker.current_debounce_seconds(), 10)
        clock.advance(9.5)
        self.assertFalse(tracker.ready_to_dispatch())
        clock.advance(0.6)
        self.assertTrue(tracker.ready_to_dispatch())
        p1 = tracker.begin_dispatch()
        assert p1 is not None
        tracker.finish_dispatch(p1, success=True)

        # 场景 2：MP 提前标记整季剧（第 1 集刚上传完就应等待 120 秒而非 10 秒）
        self.assertTrue(tracker.mark_multi_episode("MP下载任务为多集(整季包)"))
        tracker.handle_upload_info(
            "tv1",
            "/459T/Cloud-Media-SynC/待整理文件夹/国产剧/古乐风华录/Season 01/S01E01.mkv",
            STATUS_FINISH,
        )
        self.assertEqual(tracker.current_debounce_seconds(), 120)
        clock.advance(60)
        self.assertFalse(tracker.ready_to_dispatch())
        clock.advance(60.5)
        self.assertTrue(tracker.ready_to_dispatch())
        p2 = tracker.begin_dispatch()
        assert p2 is not None
        tracker.finish_dispatch(p2, success=True)

        # 触发完成后应自动复位为 10 秒快速模式
        self.assertEqual(tracker.current_debounce_seconds(), 10)

        # 场景 3：未提前标记，但同一批次累计 >= 2 个文件 → 自动升级为 120 秒
        tracker.handle_upload_info(
            "b1",
            "/459T/Cloud-Media-SynC/待整理文件夹/国产剧/新聊斋/S01E01.mkv",
            STATUS_FINISH,
        )
        self.assertEqual(tracker.current_debounce_seconds(), 10)
        tracker.handle_upload_info(
            "b2",
            "/459T/Cloud-Media-SynC/待整理文件夹/国产剧/新聊斋/S01E02.mkv",
            STATUS_FINISH,
        )
        self.assertEqual(tracker.current_debounce_seconds(), 120)
        clock.advance(30)
        self.assertFalse(tracker.ready_to_dispatch())
        clock.advance(91)
        self.assertTrue(tracker.ready_to_dispatch())

    def test_download_added_hint_and_meta_classification(self) -> None:
        cache = DownloadBatchHintCache()

        # 电影下载
        res_movie = cache.record_download_added(
            {
                "hash": "HASH_MOVIE",
                "context": SimpleNamespace(
                    media_info=SimpleNamespace(type="电影"),
                    meta_info=SimpleNamespace(type="电影", begin_episode=None, end_episode=None),
                    torrent_info=SimpleNamespace(title="Kungfu.2026.2160p.WEB-DL.mkv"),
                ),
            }
        )
        self.assertEqual(res_movie[:2], ("hash_movie", False))

        # 单集剧集下载
        res_single_ep = cache.record_download_added(
            {
                "hash": "HASH_SINGLE_EP",
                "context": SimpleNamespace(
                    media_info=SimpleNamespace(type="电视剧"),
                    meta_info=SimpleNamespace(
                        type="电视剧",
                        begin_season=1,
                        begin_episode=5,
                        end_episode=None,
                        episode_list=[5],
                    ),
                    torrent_info=SimpleNamespace(title="新聊斋.S01E05.2160p.WEB-DL.mkv"),
                ),
            }
        )
        self.assertEqual(res_single_ep[:2], ("hash_single_ep", False))

        # 整季包下载（无单集号，仅有季号）
        res_season = cache.record_download_added(
            {
                "hash": "HASH_SEASON",
                "context": SimpleNamespace(
                    media_info=SimpleNamespace(type="电视剧"),
                    meta_info=SimpleNamespace(
                        type="电视剧",
                        begin_season=1,
                        begin_episode=None,
                        end_episode=None,
                        episode_list=[],
                    ),
                    torrent_info=SimpleNamespace(title="[古乐风华录].The.Melody.of.Love.S01.2026.2160p"),
                ),
            }
        )
        self.assertTrue(res_season[1])

        # TransferComplete 第 1 集通过 hash 命中整季缓存 → 立刻识别多集
        is_multi, reason = classify_transfer_batch(
            {
                "download_hash": "HASH_SEASON",
                "mediainfo": SimpleNamespace(type="电视剧"),
                "meta": SimpleNamespace(type="电视剧", begin_episode=1, end_episode=None, episode_list=[1]),
                "transferinfo": SimpleNamespace(file_count=1),
            },
            ["/Media/Emby/电视剧/国产剧/古乐风华录/Season 01/S01E01.mkv"],
            hint_cache=cache,
        )
        self.assertTrue(is_multi)
        self.assertIn("MP下载任务为多集", reason)

        # TransferComplete 单集剧集 → 不切多集，走 10 秒快速
        is_multi_single, _ = classify_transfer_batch(
            {
                "download_hash": "HASH_SINGLE_EP",
                "mediainfo": SimpleNamespace(type="电视剧"),
                "meta": SimpleNamespace(type="电视剧", begin_episode=5, end_episode=None, episode_list=[5]),
                "transferinfo": SimpleNamespace(file_count=1),
            },
            ["/Media/Emby/电视剧/国产剧/新聊斋/Season 01/S01E05.mkv"],
            hint_cache=cache,
        )
        self.assertFalse(is_multi_single)

    def test_source_dir_fallback_for_multi_episode_and_generic_dir_guard(self) -> None:
        import tempfile

        exts = parse_extensions("mkv,mp4")
        with tempfile.TemporaryDirectory() as td:
            # 独立剧集种子目录包含 2 个视频 → 识别为多集
            season_dir = Path(td) / "[古乐风华录].S01.2026"
            season_dir.mkdir()
            f1 = season_dir / "S01E01.mkv"
            f2 = season_dir / "S01E02.mkv"
            f1.write_bytes(b"0" * 1024)
            f2.write_bytes(b"0" * 1024)
            ok, reason = detect_multi_episode_source_dir(
                str(f1), extensions=exts, min_video_bytes=100
            )
            self.assertTrue(ok)
            self.assertIn("同下载目录含多集视频", reason)

            # 通用顶层分类目录（如 华语电影）即使多个文件也绝不误判
            generic_dir = Path(td) / "华语电影"
            generic_dir.mkdir()
            g1 = generic_dir / "a.mkv"
            g2 = generic_dir / "b.mkv"
            g1.write_bytes(b"0" * 1024)
            g2.write_bytes(b"0" * 1024)
            ok_generic, _ = detect_multi_episode_source_dir(
                str(g1), extensions=exts, min_video_bytes=100
            )
            self.assertFalse(ok_generic)


class TestEmbyCloudVersionCheck(unittest.TestCase):
    TEAMS = parse_preferred_teams(DEFAULT_PREFERRED_TEAMS)

    def test_tidy_yaml_priority_ordering(self) -> None:
        samples_movie_desc = [
            "Movie.2026.2160p.UHD.BluRay.Remux.DV.HEVC-WiKi.mkv",
            "Movie.2026.2160p.UHD.BluRay.Remux.DV.HEVC-NoGroup.mkv",
            "Movie.2026.2160p.UHD.BluRay.Remux.HDR.HEVC-CHD.mkv",
            "Movie.2026.2160p.UHD.BluRay.Remux.HEVC-MTeam.mkv",
            "Movie.2026.2160p.UHD.BluRay.DV.x265-CMCT.mkv",
            "Movie.2026.2160p.UHD.BluRay.HDR.x265-HDSky.mkv",
            "Movie.2026.2160p.WEB-DL.DV.H265-CHDWEB.mkv",
            "Movie.2026.2160p.WEB-DL.DV.H265-Random.mkv",
            "Movie.2026.2160p.WEB-DL.HDR.H265-HHWEB.mkv",
            "Movie.2026.2160p.WEB-DL.H265-HHWEB.mkv",
            "Movie.2026.1080p.BluRay.Remux.AVC-WiKi.mkv",
            "Movie.2026.1080p.BluRay.x264-CMCT.mkv",
            "Movie.2026.1080p.WEB-DL.H264-HHWEB.mkv",
        ]
        scores = [
            score_version_spec(
                parse_version_spec(name, preferred_teams=self.TEAMS),
                media_type="movie",
            )
            for name in samples_movie_desc
        ]
        # 严格单调递减，与 CMS-9526 tidy.yaml 一字不差
        for i in range(len(scores) - 1):
            self.assertGreater(
                scores[i],
                scores[i + 1],
                f"Expected {samples_movie_desc[i]}({scores[i]}) > {samples_movie_desc[i+1]}({scores[i+1]})",
            )

        # 剧集 1080p 落入兜底 0 分，4K WEB-DL 严格高于 1080p
        tv_4k = score_version_spec(
            parse_version_spec("Show.S01E01.2160p.WEB-DL.H265-OurTV.mkv", preferred_teams=self.TEAMS),
            media_type="tv",
        )
        tv_1080 = score_version_spec(
            parse_version_spec("Show.S01E01.1080p.BluRay.Remux-WiKi.mkv", preferred_teams=self.TEAMS),
            media_type="tv",
        )
        self.assertGreater(tv_4k, tv_1080)
        self.assertEqual(tv_1080, 0)

    def test_emby_movie_and_episode_skip_or_upgrade(self) -> None:
        calls = []

        def fake_http(url, params, timeout):
            calls.append(params.get("IncludeItemTypes"))
            itype = params.get("IncludeItemTypes")
            if itype == "Movie":
                return {
                    "Items": [
                        # Local 库有 4K Remux，但必须被路径前缀 /Cloud 忽略！
                        {
                            "Id": "local-1",
                            "Path": "/local/Emby/电影/华语电影/功夫 (2026)/功夫.2160p.BluRay.Remux.DV-WiKi.mkv",
                            "MediaSources": [],
                        },
                        # Cloud 库有 4K WEB-DL DV [CHDWEB]
                        {
                            "Id": "cloud-1",
                            "Path": "/Cloud/电影/华语电影/功夫 (2026) {tmdb=1272405}/功夫.2026.2160p.NF.WEB-DL.DV.H265-CHDWEB.strm",
                            "MediaSources": [],
                        },
                    ]
                }
            if itype == "Series":
                return {
                    "Items": [
                        {"Id": "s-cloud", "Path": "/Cloud/电视剧/国产剧/新聊斋 (2026) {tmdb=284200}"},
                        {"Id": "s-local", "Path": "/local/Emby/电视剧/国产剧/新聊斋 (2026) {tmdbid=284200}"},
                    ]
                }
            if itype == "Episode":
                return {
                    "Items": [
                        {
                            "Id": "ep-3",
                            "ParentIndexNumber": 1,
                            "IndexNumber": 3,
                            "Path": "/Cloud/电视剧/国产剧/新聊斋 (2026) {tmdb=284200}/Season 01/新聊斋.2026.S01E03.2160p.WEB-DL.HDR.H265-Random.strm",
                            "MediaSources": [],
                        }
                    ]
                }
            return {"Items": []}

        checker = EmbyCloudChecker(
            EmbyCheckConfig(
                enabled=True,
                host="http://10.10.10.40:8096",
                api_key="testkey",
                cloud_path_prefixes=["/Cloud"],
                skip_equal=True,
                preferred_teams=self.TEAMS,
            ),
            logger=logging.getLogger("test_emby"),
            http_get_json=fake_http,
        )

        # 电影：本地是 4K WEB-DL HDR（低于 Cloud 的 4K WEB-DL DV [CHDWEB]）→ 跳过上传
        d_skip = checker.check_should_upload(
            local_path="/Media/Emby/电影/华语电影/功夫 (2026) {tmdbid=1272405}/功夫.2026.2160p.WEB-DL.HDR-HHWEB.mkv",
            media_type="movie",
            tmdb_id=1272405,
        )
        self.assertFalse(d_skip.should_upload)
        self.assertIn("Cloud", d_skip.reason)

        # 电影：本地是同级 4K WEB-DL DV [HHWEB]（同分 450）→ skip_equal=True 时跳过
        d_equal = checker.check_should_upload(
            local_path="/Media/Emby/电影/华语电影/功夫 (2026) {tmdbid=1272405}/功夫.2026.2160p.WEB-DL.DV-HHWEB.mkv",
            media_type="movie",
            tmdb_id=1272405,
        )
        self.assertFalse(d_equal.should_upload)

        # 电影：本地是 4K BluRay DV（高于 Cloud 的 4K WEB-DL DV，且忽略 Local 库的 Remux）→ 放行上传洗版！
        d_upgrade = checker.check_should_upload(
            local_path="/Media/Emby/电影/华语电影/功夫 (2026) {tmdbid=1272405}/功夫.2026.2160p.BluRay.DV-CMCT.mkv",
            media_type="movie",
            tmdb_id=1272405,
        )
        self.assertTrue(d_upgrade.should_upload)
        self.assertIn("洗版", d_upgrade.reason)

        # 剧集：Cloud S01E03 是 HDR-Random(420)，本地是 DV-UBWEB(450) → 放行上传洗版！
        d_tv_up = checker.check_should_upload(
            local_path="/Media/Emby/电视剧/国产剧/新聊斋 (2026) {tmdbid=284200}/Season 01/新聊斋 S01E03 2160p.WEB-DL DoVi.H265-UBWEB.mkv",
            media_type="tv",
            tmdb_id=284200,
        )
        self.assertTrue(d_tv_up.should_upload)

        # 剧集：Cloud 尚无 S01E08 → 放行上传，且复用缓存不再重复请求 Emby！
        prev_calls = len(calls)
        d_tv_new = checker.check_should_upload(
            local_path="/Media/Emby/电视剧/国产剧/新聊斋 (2026) {tmdbid=284200}/Season 01/新聊斋 S01E08 2160p.WEB-DL.mkv",
            media_type="tv",
            tmdb_id=284200,
        )
        self.assertTrue(d_tv_new.should_upload)
        self.assertEqual(len(calls), prev_calls)

    def test_uploader_skips_copyfile_when_emby_cloud_is_better(self) -> None:
        copied = []
        records = []

        class FakeCopyClient:
            def __init__(self) -> None:
                self.stub = SimpleNamespace()
                self.jwt_token = "tok"

            def create_folder(self, parent_path: str, folder_name: str):
                return SimpleNamespace(result=SimpleNamespace(success=True, errorMessage=""))

            def copy_file(self, paths, dest_path):
                copied.append((list(paths), dest_path))
                return SimpleNamespace(success=True, errorMessage="")

            def close(self) -> None:
                pass

        def fake_http(url, params, timeout):
            return {
                "Items": [
                    {
                        "Id": "m1",
                        "Path": "/Cloud/电影/华语电影/功夫 (2026) {tmdb=1272405}/功夫.2026.2160p.BluRay.Remux.DV-WiKi.strm",
                        "MediaSources": [],
                    }
                ]
            }

        checker = EmbyCloudChecker(
            EmbyCheckConfig(
                enabled=True,
                host="http://10.10.10.40:8096",
                api_key="k",
                cloud_path_prefixes=["/Cloud"],
                preferred_teams=self.TEAMS,
            ),
            logger=logging.getLogger("test_emby_up"),
            http_get_json=fake_http,
        )
        uploader = CloudDriveCopyUploader(
            monitor_config=MonitorConfig(api_token="tok"),
            upload_config=AutoUploadConfig(
                enabled=True,
                mappings=parse_mapping_rules(
                    "/Media/Emby/电影|/Emby/电影|/459T/Cloud-Media-SynC/待整理文件夹"
                ),
                extensions=parse_extensions("mkv"),
            ),
            logger=logging.getLogger("test_up"),
            shared_client_getter=lambda: FakeCopyClient(),
            emby_checker=checker,
            on_record=lambda r: records.append(r),
        )
        uploader.start()
        try:
            uploader.enqueue_local_paths(
                ["/Media/Emby/电影/华语电影/功夫 (2026) {tmdbid=1272405}/功夫.2026.2160p.WEB-DL.DV-CHDWEB.mkv"],
                media_context={"media_type": "movie", "tmdb_id": 1272405},
            )
            deadline = time.time() + 3.0
            while not records and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["status"], "已跳过")
            self.assertEqual(copied, [])
            self.assertEqual(uploader.get_status()["skipped_count"], 1)
        finally:
            uploader.stop(timeout=2.0)


    def test_upload_outcome_distinguishes_rapid_vs_traffic_vs_error(self) -> None:
        clock = FakeClock()
        tracker = UploadDebounceTracker(
            watch_dirs=["/459T/Cloud-Media-SynC/待整理文件夹"],
            debounce_seconds=10,
            clock=clock,
        )

        # 1. Preprocessing 直接 Finish → 秒传成功
        tracker.handle_upload_info(
            "rapid1",
            "/459T/Cloud-Media-SynC/待整理文件夹/剧A/S01E01.mkv",
            STATUS_PREPROCESSING,
            status_text="Preprocessing",
            size=1_800_000_000,
        )
        clock.advance(2.0)
        tracker.handle_upload_info(
            "rapid1",
            "/459T/Cloud-Media-SynC/待整理文件夹/剧A/S01E01.mkv",
            STATUS_FINISH,
            status_text="Finish",
            size=1_800_000_000,
        )

        # 2. Transfer 持续 40 秒且有分片字节增长 → 流量上传
        tracker.handle_upload_info(
            "traffic1",
            "/459T/Cloud-Media-SynC/待整理文件夹/剧A/S01E02.mkv",
            STATUS_TRANSFER,
            status_text="Transfer",
            size=2_000_000_000,
            transferred_bytes=200_000_000,
        )
        clock.advance(20.0)
        tracker.handle_upload_info(
            "traffic1",
            "/459T/Cloud-Media-SynC/待整理文件夹/剧A/S01E02.mkv",
            STATUS_TRANSFER,
            status_text="Transfer",
            size=2_000_000_000,
            transferred_bytes=1_200_000_000,
        )
        clock.advance(20.0)
        tracker.handle_upload_info(
            "traffic1",
            "/459T/Cloud-Media-SynC/待整理文件夹/剧A/S01E02.mkv",
            STATUS_FINISH,
            status_text="Finish",
            size=2_000_000_000,
            transferred_bytes=2_000_000_000,
        )

        # 3. 报错 → 上传失败（带错误信息）
        tracker.handle_upload_info(
            "err1",
            "/459T/Cloud-Media-SynC/待整理文件夹/剧A/S01E03.mkv",
            STATUS_ERROR,
            status_text="FatalError",
            size=1_300_000_000,
            error_message="Reqwest timeout",
        )

        outcomes = tracker.pop_outcomes()
        self.assertEqual(len(outcomes), 3)
        self.assertEqual(outcomes[0].status, "秒传成功")
        self.assertIn("115秒传", outcomes[0].detail)
        self.assertEqual(outcomes[1].status, "流量上传")
        self.assertIn("耗时 40.0s", outcomes[1].detail)
        self.assertEqual(outcomes[2].status, "上传失败")
        self.assertIn("Reqwest timeout", outcomes[2].detail)


if __name__ == "__main__":
    unittest.main()
