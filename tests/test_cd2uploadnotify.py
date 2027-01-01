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
DEFAULT_UPLOAD_EXTENSIONS = _uploader_mod.DEFAULT_UPLOAD_EXTENSIONS
DownloadBatchHintCache = _uploader_mod.DownloadBatchHintCache
build_upload_job = _uploader_mod.build_upload_job
classify_transfer_batch = _uploader_mod.classify_transfer_batch
detect_disc_structure_root = _uploader_mod.detect_disc_structure_root
detect_multi_episode_source_dir = _uploader_mod.detect_multi_episode_source_dir
evaluate_upload_delay = _uploader_mod.evaluate_upload_delay
extract_local_transfer_paths = _uploader_mod.extract_local_transfer_paths
is_disc_structure_path = _uploader_mod.is_disc_structure_path
is_full_season_pack_from_meta = _uploader_mod.is_full_season_pack_from_meta
is_multi_episode_from_meta = _uploader_mod.is_multi_episode_from_meta
parse_extensions = _uploader_mod.parse_extensions
parse_mapping_rules = _uploader_mod.parse_mapping_rules
parse_pubdate_timestamp = _uploader_mod.parse_pubdate_timestamp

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


class TestDiscStructureGuardAndTsWhitelist(unittest.TestCase):
    def test_ts_default_and_bdmv_hard_block(self) -> None:
        rules = parse_mapping_rules(
            "/Media/Emby/电影|/Emby/电影|/459T/Cloud-Media-SynC/转存文件夹\n"
            "/Media/Emby/电视剧|/Emby/电视剧|/459T/Cloud-Media-SynC/转存文件夹"
        )
        default_exts = parse_extensions(DEFAULT_UPLOAD_EXTENSIONS)
        self.assertEqual(
            default_exts,
            {"mp4", "mkv", "iso", "avi", "wmv", "rmvb", "flac", "ts"},
        )

        # 1. 独立 .ts 与 .iso 单文件正常放行
        ts_job = build_upload_job(
            "/Media/Emby/电视剧/纪录片/春晚 (2026)/CCTV4K.2026.2160p.HDTV.H265.ts",
            rules,
            default_exts,
        )
        self.assertIsNotNone(ts_job)
        self.assertEqual(
            ts_job.cd2_source_path,
            "/Emby/电视剧/纪录片/春晚 (2026)/CCTV4K.2026.2160p.HDTV.H265.ts",
        )

        iso_job = build_upload_job(
            "/Media/Emby/电影/华语电影/功夫 (2026) {tmdbid=1272405}/功夫.BluRay.iso",
            rules,
            default_exts,
        )
        self.assertIsNotNone(iso_job)

        # 2. 文件名仅含 BDMV 字样的 Remux 单文件不会被误伤
        remux_job = build_upload_job(
            "/Media/Emby/电影/欧美电影/沙丘 (2021)/Dune.2021.BDMV.Remux.2160p.mkv",
            rules,
            default_exts,
        )
        self.assertIsNotNone(remux_job)

        # 3. BDMV / CERTIFICATE / VIDEO_TS 目录内文件一律硬拦截（即便白名单包含 m2ts/mkv/ts）
        wide_exts = default_exts | {"m2ts", "vob", "bdmv"}
        blocked_paths = [
            "/Media/Emby/电影/欧美电影/沙丘 (2021)/BDMV/STREAM/00001.m2ts",
            "/Media/Emby/电影/欧美电影/沙丘 (2021)/bdmv/STREAM/extra.mkv",
            "/Media/Emby/电影/欧美电影/沙丘 (2021)/CERTIFICATE/backup/test.ts",
            "/Media/Emby/电影/老电影 (1999)/VIDEO_TS/VTS_01_1.vob",
            "/Media/Emby/电影/欧美电影/沙丘 (2021)/BDMV",
        ]
        for p in blocked_paths:
            self.assertTrue(is_disc_structure_path(p), f"应识别为原盘目录: {p}")
            self.assertIsNone(build_upload_job(p, rules, wide_exts), f"应硬拦截: {p}")

        # 4. 不在 BDMV 目录内的独立 .m2ts，若用户自行加入白名单仍可正常放行
        standalone_m2ts = build_upload_job(
            "/Media/Emby/电影/演唱会/周杰伦 (2024)/Concert.2024.1080p.m2ts",
            rules,
            wide_exts,
        )
        self.assertIsNotNone(standalone_m2ts)


class TestDelayedUploadForRapidUpload(unittest.TestCase):
    def test_full_pack_excludes_ongoing_multi_episode_range(self) -> None:
        # 憨憨风格：主标题只有 S01，副标题写 第13-14集 或 更新至14集 → 不是全集包！
        ok_ongoing_1, _ = is_full_season_pack_from_meta(
            "tv",
            meta=SimpleNamespace(type="电视剧", begin_season=1, begin_episode=None, end_episode=None, episode_list=[]),
            torrent_title="Liao.Zhai.S01.2026.2160p.WEB-DL-HHWEB",
            torrent_desc="新聊斋 第13-14集 4K DV",
        )
        self.assertFalse(ok_ongoing_1)

        ok_ongoing_2, _ = is_full_season_pack_from_meta(
            "tv",
            meta=SimpleNamespace(type="电视剧", begin_season=1, begin_episode=None, end_episode=None, episode_list=[]),
            torrent_title="Liao.Zhai.S01.2026.2160p.WEB-DL-HHWEB",
            torrent_desc="新聊斋 更新至14集",
        )
        self.assertFalse(ok_ongoing_2)

        # 真全集包：明确标了 全24集 / Complete / 纯 S01 无单集标记
        ok_full_1, _ = is_full_season_pack_from_meta(
            "tv",
            meta=SimpleNamespace(type="电视剧", begin_season=1, begin_episode=None, end_episode=None, episode_list=[]),
            torrent_title="Show.S01.2026.Complete.2160p.WEB-DL",
            torrent_desc="全24集",
        )
        self.assertTrue(ok_full_1)

        ok_full_2, _ = is_full_season_pack_from_meta(
            "tv",
            meta=SimpleNamespace(type="电视剧", begin_season=1, begin_episode=None, end_episode=None, episode_list=[]),
            torrent_title="Show.S01.2026.2160p.WEB-DL",
            torrent_desc="某剧 第一季 4K",
        )
        self.assertTrue(ok_full_2)

    def test_evaluate_delay_and_persistent_queue_lifecycle(self) -> None:
        wall = FakeClock(1_800_000_000.0)
        mono = FakeClock(100.0)
        cache = DownloadBatchHintCache(clock=mono)

        # 1. 新发布真全集包（1 小时前发布）
        cache.record_download_added(
            {
                "hash": "hash_fresh_pack",
                "context": {
                    "media_info": {"type": "电视剧"},
                    "meta_info": {"type": "电视剧", "begin_season": 1},
                    "torrent_info": {
                        "title": "NewShow.S01.Complete.2160p.WEB-DL",
                        "description": "全20集",
                        "pubdate": wall() - 3600.0,
                    },
                },
            }
        )
        # 2. 老全集包（24 小时前发布）
        cache.record_download_added(
            {
                "hash": "hash_old_pack",
                "context": {
                    "media_info": {"type": "电视剧"},
                    "meta_info": {"type": "电视剧", "begin_season": 1},
                    "torrent_info": {
                        "title": "OldShow.S01.Complete.2160p.WEB-DL",
                        "description": "全集",
                        "pubdate": wall() - 24 * 3600.0,
                    },
                },
            }
        )
        # 3. 新发布连载 第13-14集
        cache.record_download_added(
            {
                "hash": "hash_ongoing",
                "context": {
                    "media_info": {"type": "电视剧"},
                    "meta_info": {"type": "电视剧", "begin_season": 1},
                    "torrent_info": {
                        "title": "Liao.Zhai.S01.2026.2160p",
                        "description": "新聊斋 第13-14集",
                        "pubdate": wall() - 1800.0,
                    },
                },
            }
        )

        cfg = AutoUploadConfig(
            enabled=True,
            mappings=parse_mapping_rules("/Media/Emby/电视剧|/Emby/电视剧|/459T/Cloud-Media-SynC/转存文件夹"),
            extensions=parse_extensions("mp4,mkv"),
            delay_upload_enabled=True,
            delay_upload_mode="fresh_full_pack",
            delay_upload_minutes=60,
            delay_fresh_hours=6,
        )

        d_fresh, r_fresh = evaluate_upload_delay({"download_hash": "hash_fresh_pack"}, cfg, hint_cache=cache, wall_clock=wall)
        self.assertEqual(d_fresh, 3600.0)
        self.assertIn("新发布全集包", r_fresh)

        d_old, _ = evaluate_upload_delay({"download_hash": "hash_old_pack"}, cfg, hint_cache=cache, wall_clock=wall)
        self.assertEqual(d_old, 0.0)

        d_ongoing, _ = evaluate_upload_delay({"download_hash": "hash_ongoing"}, cfg, hint_cache=cache, wall_clock=wall)
        self.assertEqual(d_ongoing, 0.0)

        # all_full_pack 模式也延迟老全集包
        cfg.delay_upload_mode = "all_full_pack"
        d_old2, _ = evaluate_upload_delay({"download_hash": "hash_old_pack"}, cfg, hint_cache=cache, wall_clock=wall)
        self.assertEqual(d_old2, 3600.0)

        # 持久化 + 重启恢复 + 到期提升 + 立即投递/取消
        saved = []
        up1 = CloudDriveCopyUploader(
            MonitorConfig(host="127.0.0.1", port="19798", api_token="tok"),
            cfg,
            logging.getLogger("test"),
            on_delayed_changed=lambda payload: saved.append(payload),
            clock=mono,
            wall_clock=wall,
        )
        cnt = up1.enqueue_local_paths(
            ["/Media/Emby/电视剧/国产剧/新剧/Season 01/S01E01.mkv", "/Media/Emby/电视剧/国产剧/新剧/Season 01/S01E02.mkv"],
            delay_seconds=3600.0,
            delay_reason=r_fresh,
        )
        self.assertEqual(cnt, 2)
        self.assertEqual(len(saved[-1]), 2)
        self.assertEqual(up1.get_status()["delayed_count"], 2)
        self.assertEqual(up1.get_status()["queue_size"], 0)

        # 模拟 MP 重启：用新实例恢复
        up2 = CloudDriveCopyUploader(
            MonitorConfig(host="127.0.0.1", port="19798", api_token="tok"),
            cfg,
            logging.getLogger("test"),
            on_delayed_changed=lambda payload: saved.append(payload),
            clock=mono,
            wall_clock=wall,
        )
        self.assertEqual(up2.load_delayed_jobs(saved[-1]), 2)
        wall.advance(1800.0)
        self.assertEqual(up2.promote_due_delayed_jobs(), 0)
        self.assertEqual(up2.get_status()["delayed_count"], 2)

        # 取消 1 个，再推进到 3600s 触发剩余 1 个自动进入投递队列
        snap = up2.get_delayed_jobs_snapshot()
        self.assertEqual(up2.cancel_delayed_jobs(snap[0]["job_id"]), 1)
        wall.advance(1801.0)
        self.assertEqual(up2.promote_due_delayed_jobs(), 1)
        self.assertEqual(up2.get_status()["delayed_count"], 0)
        self.assertEqual(up2.get_status()["queue_size"], 1)

    def test_fs_change_skips_duplicate_completed_file(self) -> None:
        clock = FakeClock()
        tracker = UploadDebounceTracker(
            watch_dirs=["/459T/Cloud-Media-SynC/转存文件夹"],
            debounce_seconds=10,
            multi_debounce_seconds=120,
            watch_fs_change=True,
            clock=clock,
        )
        dest = "/459T/Cloud-Media-SynC/转存文件夹/电视剧/测试剧/S01E01.mkv"
        tracker.handle_upload_info("k1", dest, 5, "Finish")
        # 60s 后收到同路径 FileSystemChange CREATE 事件，不应重置防抖计时器
        clock.advance(60.0)
        matched = tracker.handle_fs_change(0, False, dest)
        self.assertFalse(matched)
        self.assertTrue(tracker.ready_to_dispatch())

        # 新路径仍正常触发
        dest2 = "/459T/Cloud-Media-SynC/转存文件夹/电视剧/测试剧/S01E02.mkv"
        self.assertTrue(tracker.handle_fs_change(0, False, dest2))
        self.assertFalse(tracker.ready_to_dispatch())

    def test_monitor_status_includes_multi_debounce_seconds(self) -> None:
        cfg = MonitorConfig(
            host="127.0.0.1",
            port="19798",
            api_token="tok",
            debounce_seconds=15,
            multi_debounce_seconds=180,
        )
        mon = CloudDriveUploadMonitor(cfg, lambda p: True, logging.getLogger("test"))
        st = mon.get_status()
        self.assertEqual(st["debounce_seconds"], 15)
        self.assertEqual(st["multi_debounce_seconds"], 180)

    def test_disc_structure_intercept_logs_grouped_info(self) -> None:
        bdmv_root = "/Media/Emby/电影/华语电影/测试原盘 (2026)/BDMV"
        self.assertEqual(
            detect_disc_structure_root(f"{bdmv_root}/STREAM/00000.m2ts"),
            bdmv_root,
        )
        self.assertEqual(
            detect_disc_structure_root("/Media/Emby/电影/测试.BDMV.Remux.mkv"),
            "",
        )

        logs: List[str] = []

        class CapturingLogger:
            def info(self, msg: str) -> None:
                logs.append(msg)

            def debug(self, msg: str) -> None:
                pass

            def warning(self, msg: str) -> None:
                pass

            def error(self, msg: str) -> None:
                pass

        up_cfg = AutoUploadConfig(
            enabled=True,
            mappings=parse_mapping_rules(
                "/Media/Emby/电影|/Emby/电影|/459T/Cloud-Media-SynC/转存文件夹"
            ),
            extensions=parse_extensions("mp4,mkv,iso,ts"),
        )
        up = CloudDriveCopyUploader(
            MonitorConfig(host="127.0.0.1", port="19798", api_token="tok"),
            up_cfg,
            CapturingLogger(),
        )
        enqueued = up.enqueue_local_paths(
            [
                f"{bdmv_root}/STREAM/00000.m2ts",
                f"{bdmv_root}/STREAM/00001.m2ts",
                f"{bdmv_root}/index.bdmv",
            ]
        )
        self.assertEqual(enqueued, 0)
        self.assertEqual(len(logs), 1)
        self.assertIn("已拦截原盘目录", logs[0])
        self.assertIn("3 个文件", logs[0])
        self.assertIn(bdmv_root, logs[0])

    def test_copyfile_refreshes_source_cache_and_retries_on_not_found(self) -> None:
        class FakeNotFoundError(Exception):
            def code(self) -> str:
                return "StatusCode.NOT_FOUND"

        calls = {"copy": 0, "refresh": []}

        class FakeStub:
            def CreateFolder(self, req, metadata=None):
                return SimpleNamespace(result=SimpleNamespace(success=True, errorMessage=""))

            def GetSubFiles(self, req, metadata=None, timeout=15):
                calls["refresh"].append((req.path, req.forceRefresh))
                return iter([])

            def CopyFile(self, req, metadata=None):
                calls["copy"] += 1
                if calls["copy"] == 1:
                    raise FakeNotFoundError("find by path not found")
                return SimpleNamespace(success=True, errorMessage="")

        class FakeClient:
            def __init__(self) -> None:
                self.stub = FakeStub()

            def _create_authorized_metadata(self):
                return [("authorization", "Bearer tok")]

            def create_folder(self, parent_path, folder_name):
                return SimpleNamespace(result=SimpleNamespace(success=True, errorMessage=""))

            def close(self) -> None:
                pass

        # 本地环境未安装 clouddrive2_client 时注入轻量 stub
        fake_pb2 = types.SimpleNamespace(
            ListSubFileRequest=lambda path, forceRefresh=False: SimpleNamespace(
                path=path, forceRefresh=forceRefresh
            ),
            CopyFileRequest=lambda theFilePaths, destPath, conflictPolicy: SimpleNamespace(
                theFilePaths=theFilePaths, destPath=destPath, conflictPolicy=conflictPolicy
            ),
            CreateFolderRequest=lambda parentPath, folderName: SimpleNamespace(
                parentPath=parentPath, folderName=folderName
            ),
        )
        fake_proto = types.ModuleType("clouddrive2_client.proto")
        fake_proto.clouddrive_pb2 = fake_pb2
        fake_root = types.ModuleType("clouddrive2_client")
        fake_root.proto = fake_proto
        prev_root = sys.modules.get("clouddrive2_client")
        prev_proto = sys.modules.get("clouddrive2_client.proto")
        prev_pb2 = sys.modules.get("clouddrive2_client.proto.clouddrive_pb2")
        sys.modules["clouddrive2_client"] = fake_root
        sys.modules["clouddrive2_client.proto"] = fake_proto
        sys.modules["clouddrive2_client.proto.clouddrive_pb2"] = fake_pb2
        try:
            up_cfg = AutoUploadConfig(
                enabled=True,
                mappings=parse_mapping_rules(
                    "/Media/Emby/电视剧|/Emby/电视剧|/459T/Cloud-Media-SynC/转存文件夹"
                ),
                extensions=parse_extensions("mp4,mkv"),
            )
            up = CloudDriveCopyUploader(
                MonitorConfig(host="127.0.0.1", port="19798", api_token="tok"),
                up_cfg,
                logging.getLogger("test"),
                client_factory=lambda _cfg: FakeClient(),
            )
            job = build_upload_job(
                "/Media/Emby/电视剧/国产剧/测试剧 (2026)/Season 01/S01E11.mkv",
                up_cfg.mappings,
                up_cfg.extensions,
            )
            assert job is not None
            up._process_job(job)
            self.assertEqual(calls["copy"], 2)
            self.assertEqual(
                calls["refresh"],
                [("/Emby/电视剧/国产剧/测试剧 (2026)/Season 01", True)],
            )
            self.assertEqual(up.get_status()["submitted_count"], 1)
            self.assertEqual(up.get_status()["failed_count"], 0)
        finally:
            for k, v in (
                ("clouddrive2_client", prev_root),
                ("clouddrive2_client.proto", prev_proto),
                ("clouddrive2_client.proto.clouddrive_pb2", prev_pb2),
            ):
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

    def test_copyfile_retries_on_770004_rate_limit(self) -> None:
        calls = {"copy": 0}

        class FakeRateLimitError(Exception):
            pass

        class FakeStub:
            def CopyFile(self, req, metadata=None):
                calls["copy"] += 1
                if calls["copy"] == 1:
                    raise FakeRateLimitError(
                        "api error: code: 770004, message: 已达到当前访问上限，请稍后再试"
                    )
                return SimpleNamespace(success=True, errorMessage="")

        class FakeClient:
            def __init__(self) -> None:
                self.stub = FakeStub()

            def _create_authorized_metadata(self):
                return [("authorization", "Bearer tok")]

            def create_folder(self, parent_path, folder_name):
                return SimpleNamespace(result=SimpleNamespace(success=True, errorMessage=""))

            def close(self) -> None:
                pass

        fake_pb2 = types.SimpleNamespace(
            CopyFileRequest=lambda theFilePaths, destPath, conflictPolicy: SimpleNamespace(
                theFilePaths=theFilePaths, destPath=destPath, conflictPolicy=conflictPolicy
            ),
        )
        fake_proto = types.ModuleType("clouddrive2_client.proto")
        fake_proto.clouddrive_pb2 = fake_pb2
        fake_root = types.ModuleType("clouddrive2_client")
        fake_root.proto = fake_proto
        prev = {
            k: sys.modules.get(k)
            for k in (
                "clouddrive2_client",
                "clouddrive2_client.proto",
                "clouddrive2_client.proto.clouddrive_pb2",
            )
        }
        sys.modules["clouddrive2_client"] = fake_root
        sys.modules["clouddrive2_client.proto"] = fake_proto
        sys.modules["clouddrive2_client.proto.clouddrive_pb2"] = fake_pb2
        try:
            up_cfg = AutoUploadConfig(
                enabled=True,
                mappings=parse_mapping_rules(
                    "/Media/Emby/电视剧|/Emby/电视剧|/459T/Cloud-Media-SynC/转存文件夹"
                ),
                extensions=parse_extensions("mp4,mkv"),
            )
            up = CloudDriveCopyUploader(
                MonitorConfig(host="127.0.0.1", port="19798", api_token="tok"),
                up_cfg,
                logging.getLogger("test"),
                client_factory=lambda _cfg: FakeClient(),
            )
            # 跳过真实等待时间加速单测
            up._stop_event.wait = lambda _secs: False  # type: ignore[method-assign]
            job = build_upload_job(
                "/Media/Emby/电视剧/国产剧/测试剧 (2026)/Season 01/S01E32.mkv",
                up_cfg.mappings,
                up_cfg.extensions,
            )
            assert job is not None
            up._process_job(job)
            self.assertEqual(calls["copy"], 2)
            self.assertEqual(up.get_status()["submitted_count"], 1)
            self.assertEqual(up.get_status()["failed_count"], 0)
        finally:
            for k, v in prev.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v


if __name__ == "__main__":
    unittest.main()
