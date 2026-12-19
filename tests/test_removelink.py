"""Unit tests for plugins.v3.removelink."""

from __future__ import annotations

import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def _load_removelink_module():
    """Load plugins.v3/removelink/__init__.py with lightweight MoviePilot stubs."""
    # Stub watchdog
    watchdog_mod = types.ModuleType("watchdog")
    watchdog_events = types.ModuleType("watchdog.events")

    class _FakeHandler:
        pass

    watchdog_events.FileSystemEventHandler = _FakeHandler
    watchdog_observers = types.ModuleType("watchdog.observers")
    watchdog_polling = types.ModuleType("watchdog.observers.polling")

    class _FakeObserver:
        def __init__(self, *args, **kwargs):
            self.daemon = False
            self.started = False
            self.stopped = False
            self.scheduled = []

        def schedule(self, handler, path, recursive=True):
            self.scheduled.append((handler, path, recursive))

        def start(self):
            self.started = True

        def stop(self):
            self.stopped = True

        def join(self, timeout=None):
            pass

    watchdog_observers.Observer = _FakeObserver
    watchdog_polling.PollingObserver = _FakeObserver

    # Stub app.*
    app_mod = types.ModuleType("app")
    app_core = types.ModuleType("app.core")
    app_core_config = types.ModuleType("app.core.config")
    app_core_config.settings = types.SimpleNamespace(
        DOWNLOAD_TMPEXT=[".!qB", ".part"],
        RMT_MEDIAEXT=[".mkv", ".mp4", ".avi", ".ts"],
    )
    app_core_event = types.ModuleType("app.core.event")
    events_sent = []
    app_core_event.eventmanager = types.SimpleNamespace(
        send_event=lambda etype, data: events_sent.append((etype, data))
    )

    app_db = types.ModuleType("app.db")
    app_db_th = types.ModuleType("app.db.transferhistory_oper")
    deleted_histories = []

    class _FakeTransferHistoryOper:
        records = {}

        def get_by_src(self, path):
            rec_id = self.records.get(path)
            return types.SimpleNamespace(id=rec_id) if rec_id is not None else None

        def delete(self, rec_id):
            deleted_histories.append(rec_id)

    app_db_th.TransferHistoryOper = _FakeTransferHistoryOper

    app_log = types.ModuleType("app.log")
    app_log.logger = types.SimpleNamespace(
        info=lambda *a, **kw: None,
        warn=lambda *a, **kw: None,
        warning=lambda *a, **kw: None,
        error=lambda *a, **kw: None,
        debug=lambda *a, **kw: None,
    )

    app_plugins = types.ModuleType("app.plugins")

    class _FakePluginBase:
        def __init__(self):
            self.messages = []

        def post_message(self, **kwargs):
            self.messages.append(kwargs)

    app_plugins._PluginBase = _FakePluginBase

    app_schemas = types.ModuleType("app.schemas")
    app_schemas.NotificationType = types.SimpleNamespace(SiteMessage="SiteMessage")
    app_schemas_types = types.ModuleType("app.schemas.types")
    app_schemas_types.EventType = types.SimpleNamespace(
        DownloadFileDeleted="DownloadFileDeleted"
    )

    stubs = {
        "watchdog": watchdog_mod,
        "watchdog.events": watchdog_events,
        "watchdog.observers": watchdog_observers,
        "watchdog.observers.polling": watchdog_polling,
        "app": app_mod,
        "app.core": app_core,
        "app.core.config": app_core_config,
        "app.core.event": app_core_event,
        "app.db": app_db,
        "app.db.transferhistory_oper": app_db_th,
        "app.log": app_log,
        "app.plugins": app_plugins,
        "app.schemas": app_schemas,
        "app.schemas.types": app_schemas_types,
    }

    old = {k: sys.modules.get(k) for k in stubs}
    sys.modules.update(stubs)
    try:
        mod_path = Path(__file__).resolve().parents[1] / "plugins.v3" / "removelink" / "__init__.py"
        spec = importlib.util.spec_from_file_location("_test_removelink", mod_path)
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(module)
        return module, events_sent, deleted_histories, _FakeTransferHistoryOper
    finally:
        for k, v in old.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


class RemoveLinkTests(unittest.TestCase):
    def setUp(self):
        self.mod, self.events, self.deleted_histories, self.th_cls = _load_removelink_module()
        self.th_cls.records = {}

    def _make_plugin(self, monitor_dirs: list[Path], **kwargs):
        plugin = self.mod.RemoveLink()
        plugin.monitor_dirs = "\n".join(str(d) for d in monitor_dirs)
        plugin._delete_scrap_infos = kwargs.get("delete_scrap_infos", True)
        plugin._delete_torrents = kwargs.get("delete_torrents", True)
        plugin._delete_history = kwargs.get("delete_history", True)
        plugin.exclude_dirs = kwargs.get("exclude_dirs", "")
        plugin.custom_scrap_extensions = kwargs.get("custom_scrap_extensions", "")
        return plugin

    def test_scrape_files_left_recognizes_png_and_subtitles(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            movie_dir = root / "Emby" / "电影" / "测试电影 (2026)"
            movie_dir.mkdir(parents=True)
            (movie_dir / "poster.jpg").write_bytes(b"jpg")
            (movie_dir / "clearlogo.png").write_bytes(b"png")
            (movie_dir / "movie.nfo").write_text("<movie/>", encoding="utf-8")
            (movie_dir / "movie.zh.ass").write_text("sub", encoding="utf-8")

            plugin = self._make_plugin([root / "Emby" / "电影"])
            self.assertTrue(plugin.scrape_files_left(movie_dir))

            # Extra custom extension
            (movie_dir / "extra.xml").write_text("<x/>", encoding="utf-8")
            self.assertFalse(plugin.scrape_files_left(movie_dir))
            plugin.custom_scrap_extensions = ".xml, txt"
            self.assertTrue(plugin.scrape_files_left(movie_dir))

            # Video file remaining -> must return False
            (movie_dir / "movie.mkv").write_bytes(b"video")
            self.assertFalse(plugin.scrape_files_left(movie_dir))

    def test_partial_delete_keeps_show_folder_and_other_episodes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl_root = root / "Download" / "电视剧"
            emby_root = root / "Emby" / "电视剧"
            dl_show = dl_root / "TestShow"
            emby_season = emby_root / "国产剧" / "TestShow" / "Season 01"
            dl_show.mkdir(parents=True)
            emby_season.mkdir(parents=True)

            dl_e1 = dl_show / "TestShow.S01E01.mkv"
            dl_e2 = dl_show / "TestShow.S01E02.mkv"
            dl_e1.write_bytes(b"ep1")
            dl_e2.write_bytes(b"ep2")

            emby_e1 = emby_season / "TestShow S01E01.mkv"
            emby_e2 = emby_season / "TestShow S01E02.mkv"
            os.link(dl_e1, emby_e1)
            os.link(dl_e2, emby_e2)
            emby_e1_nfo = emby_season / "TestShow S01E01.nfo"
            emby_e1_nfo.write_text("<ep1/>", encoding="utf-8")
            (emby_season.parent / "clearlogo.png").write_bytes(b"logo")

            plugin = self._make_plugin([dl_root, emby_root])
            plugin.state_set, plugin.dir_state_set = self.mod.updateState(
                [str(dl_root), str(emby_root)]
            )

            # Delete only E01 in Download
            os.unlink(dl_e1)
            plugin.handle_deleted(dl_e1)

            self.assertFalse(emby_e1.exists())
            self.assertFalse(emby_e1_nfo.exists())
            self.assertTrue(emby_e2.exists())
            self.assertTrue(emby_season.exists())
            self.assertTrue((emby_season.parent / "clearlogo.png").exists())

    def test_full_delete_cleans_clearlogo_and_stops_at_monitor_root(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl_root = root / "Download" / "电影"
            emby_root = root / "Emby" / "电影"
            dl_movie = dl_root / "MovieA"
            emby_movie = emby_root / "MovieA (2026)"
            dl_movie.mkdir(parents=True)
            emby_movie.mkdir(parents=True)

            dl_mkv = dl_movie / "MovieA.mkv"
            dl_mkv.write_bytes(b"movie")
            emby_mkv = emby_movie / "MovieA.mkv"
            os.link(dl_mkv, emby_mkv)
            (emby_movie / "clearlogo.png").write_bytes(b"logo")
            (emby_movie / "poster.jpg").write_bytes(b"poster")
            (emby_movie / "MovieA.nfo").write_text("<movie/>", encoding="utf-8")
            (emby_movie / "MovieA.srt").write_text("1", encoding="utf-8")

            self.th_cls.records[str(dl_mkv)] = 9001

            plugin = self._make_plugin([dl_root, emby_root])
            plugin.state_set, plugin.dir_state_set = self.mod.updateState(
                [str(dl_root), str(emby_root)]
            )

            # Simulate qB deleting dl_mkv
            os.unlink(dl_mkv)
            plugin.handle_deleted(dl_mkv)

            # Emby video + clearlogo.png + movie folder must all be removed
            self.assertFalse(emby_mkv.exists())
            self.assertFalse(emby_movie.exists())
            # Monitor roots MUST NOT be deleted even when empty!
            self.assertTrue(emby_root.exists())
            self.assertTrue(dl_root.exists())
            # Both src and dest events fired, and history deleted
            self.assertIn(("DownloadFileDeleted", {"src": str(emby_mkv)}), self.events)
            self.assertIn(9001, self.deleted_histories)

    def test_delete_emby_side_sends_download_src_for_torrent_and_history(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl_root = root / "Download" / "电影"
            emby_root = root / "Emby" / "电影"
            dl_movie = dl_root / "MovieB"
            emby_movie = emby_root / "MovieB (2026)"
            dl_movie.mkdir(parents=True)
            emby_movie.mkdir(parents=True)

            dl_mkv = dl_movie / "MovieB.mkv"
            dl_mkv.write_bytes(b"movieB")
            emby_mkv = emby_movie / "MovieB.mkv"
            os.link(dl_mkv, emby_mkv)
            self.th_cls.records[str(dl_mkv)] = 9002

            plugin = self._make_plugin([dl_root, emby_root])
            plugin.state_set, plugin.dir_state_set = self.mod.updateState(
                [str(dl_root), str(emby_root)]
            )

            # Delete Emby side -> should delete Download side, send Download path event, delete history
            os.unlink(emby_mkv)
            plugin.handle_deleted(emby_mkv)

            self.assertFalse(dl_mkv.exists())
            self.assertIn(("DownloadFileDeleted", {"src": str(dl_mkv)}), self.events)
            self.assertIn(9002, self.deleted_histories)

    def test_zfsv3_residual_single_link_retry(self):
        """Simulate zfsv3 where first unlink fails to remove the dentry while nlink drops to 1."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / "ghost.mkv"
            p.write_bytes(b"ghost")
            st = os.lstat(p)
            calls = []
            real_unlinkat = self.mod._unlinkat

            def flaky_unlinkat(path):
                calls.append(Path(path))
                if len(calls) == 1:
                    # First unlink returns without removing the dentry (simulating kufs bug)
                    return
                real_unlinkat(path)

            with patch.object(self.mod, "_unlinkat", side_effect=flaky_unlinkat):
                ok = self.mod._unlink_with_zfsv3_retry(
                    p, expected_inode=(st.st_dev, st.st_ino), peer_paths=[p]
                )
            self.assertTrue(ok)
            self.assertFalse(p.exists())
            self.assertEqual(len(calls), 2)

    def test_init_plugin_is_non_blocking_and_cancels_on_stop(self):
        import threading
        import time

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            mon = root / "Download"
            mon.mkdir()
            (mon / "a.mkv").write_bytes(b"a")

            started = threading.Event()
            release = threading.Event()

            def slow_update_state(dirs, cancel_check=None):
                started.set()
                release.wait(timeout=2.0)
                if cancel_check and cancel_check():
                    return {}, set()
                return {str(mon / "a.mkv"): (1, 1)}, {str(mon)}

            plugin = self.mod.RemoveLink()
            with patch.object(self.mod, "updateState", side_effect=slow_update_state):
                t0 = time.monotonic()
                plugin.init_plugin({
                    "enabled": True,
                    "monitor_dirs": str(mon),
                })
                elapsed = time.monotonic() - t0
                # init_plugin MUST return immediately without waiting for slow_update_state
                self.assertLess(elapsed, 0.2)
                self.assertTrue(started.wait(timeout=1.0))

                # Calling stop_service cancels the in-flight bootstrap cleanly
                plugin.stop_service()
                release.set()
                if plugin._bootstrap_thread:
                    plugin._bootstrap_thread.join(timeout=1.0)
                self.assertEqual(plugin.state_set, {})

    def test_on_moved_handles_qb_tmp_rename_and_dir_rename(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            mon = root / "Download"
            show_old = mon / "OldDir"
            show_new = mon / "NewDir"
            show_old.mkdir(parents=True)
            f_mkv = show_old / "ep01.mkv"
            f_mkv.write_bytes(b"video")

            plugin = self._make_plugin([mon])
            handler = self.mod.FileMonitorHandler(str(mon), plugin)

            # 1) .!qB -> .mkv should register inode without triggering delete
            ev_done = types.SimpleNamespace(
                is_directory=False,
                src_path=str(show_old / "ep01.mkv.!qB"),
                dest_path=str(f_mkv),
            )
            handler.on_moved(ev_done)
            self.assertIn(str(f_mkv), plugin.state_set)

            # 2) Directory rename should remap state_set & dir_state_set
            plugin.dir_state_set.add(str(show_old))
            ev_dir = types.SimpleNamespace(
                is_directory=True,
                src_path=str(show_old),
                dest_path=str(show_new),
            )
            handler.on_moved(ev_dir)
            self.assertNotIn(str(show_old), plugin.dir_state_set)
            self.assertIn(str(show_new), plugin.dir_state_set)
            self.assertIn(str(show_new / "ep01.mkv"), plugin.state_set)
            self.assertEqual(self.events, [])

            # 3) .mkv -> .mkv.!qB should pop old key and NOT trigger delete linkage
            ev_recheck = types.SimpleNamespace(
                is_directory=False,
                src_path=str(show_new / "ep01.mkv"),
                dest_path=str(show_new / "ep01.mkv.!qB"),
            )
            handler.on_moved(ev_recheck)
            self.assertNotIn(str(show_new / "ep01.mkv"), plugin.state_set)
            self.assertEqual(self.events, [])

    def test_watchdog_observer_falls_back_to_polling_on_inotify_error(self):
        with TemporaryDirectory() as tmp:
            mon = Path(tmp)

            class _FailingObserver:
                daemon = False

                def schedule(self, *a, **kw):
                    pass

                def start(self):
                    raise OSError("inotify watch limit reached")

                def stop(self):
                    pass

                def join(self, timeout=None):
                    pass

            created_polling = []

            class _FakePolling:
                def __init__(self, timeout=10):
                    self.timeout = timeout
                    self.daemon = False
                    self.started = False
                    created_polling.append(self)

                def schedule(self, *a, **kw):
                    pass

                def start(self):
                    self.started = True

            with patch.object(self.mod, "Observer", _FailingObserver), patch.object(
                self.mod, "PollingObserver", _FakePolling
            ):
                obs = self.mod._create_watchdog_observer(object(), str(mon), poll_timeout=7)
            self.assertEqual(len(created_polling), 1)
            self.assertIs(obs, created_polling[0])
            self.assertTrue(obs.started)
            self.assertEqual(obs.timeout, 7)


if __name__ == "__main__":
    unittest.main()
