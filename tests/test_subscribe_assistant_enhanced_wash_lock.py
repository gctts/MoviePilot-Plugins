import gc
import importlib
import py_compile
import sys
import threading
import time
import types
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins.v3" / "subscribeassistantenhanced"


def _install_mp_stubs() -> None:
    """Install minimal MoviePilot stubs so cleanup/subscription.py can be imported without MP."""
    if "app.sdk.logging" in sys.modules:
        return

    def _pkg(name: str) -> types.ModuleType:
        mod = sys.modules.get(name)
        if mod is None:
            mod = types.ModuleType(name)
            mod.__path__ = []  # type: ignore[attr-defined]
            sys.modules[name] = mod
        return mod

    _pkg("app")
    _pkg("app.sdk")
    _pkg("app.schemas")

    logging_mod = types.ModuleType("app.sdk.logging")

    class _DummyLogger:
        def info(self, *a, **kw): pass
        def warning(self, *a, **kw): pass
        def error(self, *a, **kw): pass
        def debug(self, *a, **kw): pass

    logging_mod.logger = _DummyLogger()  # type: ignore[attr-defined]
    sys.modules["app.sdk.logging"] = logging_mod

    media_mod = types.ModuleType("app.sdk.media")
    media_mod.MetaInfo = object  # type: ignore[attr-defined]
    sys.modules["app.sdk.media"] = media_mod

    util_mod = types.ModuleType("app.sdk.utilities")
    util_mod.StringUtils = object  # type: ignore[attr-defined]
    sys.modules["app.sdk.utilities"] = util_mod

    types_mod = types.ModuleType("app.schemas.types")

    class _MediaType:
        MOVIE = "movie"
        TV = "tv"

    types_mod.MediaType = _MediaType  # type: ignore[attr-defined]
    sys.modules["app.schemas.types"] = types_mod


def _load_subscription_module():
    _install_mp_stubs()
    # Register synthetic package hierarchy pointing to plugins.v3/subscribeassistantenhanced
    pkg_name = "_sae_test_pkg"
    if pkg_name not in sys.modules:
        root_pkg = types.ModuleType(pkg_name)
        root_pkg.__path__ = [str(PLUGIN_DIR)]  # type: ignore[attr-defined]
        sys.modules[pkg_name] = root_pkg

    shared_pkg = f"{pkg_name}.shared"
    if shared_pkg not in sys.modules:
        sp = types.ModuleType(shared_pkg)
        sp.__path__ = [str(PLUGIN_DIR / "shared")]  # type: ignore[attr-defined]
        sys.modules[shared_pkg] = sp

    # Stub sibling shared modules imported by cleanup/subscription.py to avoid deep MP imports
    log_mod = types.ModuleType(f"{pkg_name}.shared.log")
    log_mod.detail = lambda *a, **kw: None  # type: ignore[attr-defined]
    sys.modules[f"{pkg_name}.shared.log"] = log_mod

    notif_mod = types.ModuleType(f"{pkg_name}.shared.notification")
    notif_mod.NOTICE_CLEANUP = "cleanup"  # type: ignore[attr-defined]
    sys.modules[f"{pkg_name}.shared.notification"] = notif_mod

    sub_shared_mod = types.ModuleType(f"{pkg_name}.shared.subscribe")
    sub_shared_mod.format_subscribe_desc = lambda *a, **kw: ""  # type: ignore[attr-defined]
    sub_shared_mod.is_full_best_version_subscribe = lambda *a, **kw: False  # type: ignore[attr-defined]
    sub_shared_mod.is_tv_episode_best_version_subscribe = lambda *a, **kw: False  # type: ignore[attr-defined]
    sub_shared_mod.resolve_subscribe_media_type = lambda *a, **kw: None  # type: ignore[attr-defined]
    sys.modules[f"{pkg_name}.shared.subscribe"] = sub_shared_mod

    cleanup_pkg = f"{pkg_name}.cleanup"
    if cleanup_pkg not in sys.modules:
        cp = types.ModuleType(cleanup_pkg)
        cp.__path__ = [str(PLUGIN_DIR / "cleanup")]  # type: ignore[attr-defined]
        sys.modules[cleanup_pkg] = cp

    return importlib.import_module(f"{pkg_name}.cleanup.subscription")


class TestSubscribeAssistantEnhancedWashLock(unittest.TestCase):
    def test_all_python_files_compile(self):
        self.assertTrue(PLUGIN_DIR.is_dir(), f"Missing plugin directory: {PLUGIN_DIR}")
        py_files = list(PLUGIN_DIR.rglob("*.py"))
        self.assertGreater(len(py_files), 10)
        for py_file in py_files:
            py_compile.compile(str(py_file), doraise=True)

    def test_same_media_concurrent_transfer_intercept_waits_for_cleanup(self):
        sub_mod = _load_subscription_module()
        SubscriptionCleanup = sub_mod.SubscriptionCleanup

        cleanup_calls = 0
        cleanup_end = None
        claimed = {"done": False}
        claim_guard = threading.Lock()

        class _TestCleanup(SubscriptionCleanup):
            def _claim_clear_history_task(self, media_source, media_id, event_data):
                with claim_guard:
                    if not claimed["done"]:
                        claimed["done"] = True
                        return {"subscribe_desc": "test", "histories": []}
                    return None

            def clear_transfer_dest_histories(self, task, mediainfo=None, meta=None):
                nonlocal cleanup_calls, cleanup_end
                cleanup_calls += 1
                time.sleep(0.25)
                cleanup_end = time.monotonic()
                return True

        sc = _TestCleanup(task_data_update=lambda *a, **kw: None)
        ev = types.SimpleNamespace(
            event_data=types.SimpleNamespace(
                cancel=False,
                mediainfo=types.SimpleNamespace(media_source="tmdb", media_id="254364"),
                meta=None,
            )
        )

        barrier = threading.Barrier(8)
        exits: list[float] = []
        exits_lock = threading.Lock()

        def worker():
            barrier.wait()
            sc.handle_history_clear(ev)
            with exits_lock:
                exits.append(time.monotonic())

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(cleanup_calls, 1)
        self.assertIsNotNone(cleanup_end)
        self.assertEqual(len(exits), 8)
        for ts in exits:
            self.assertGreaterEqual(
                ts,
                cleanup_end - 0.005,
                "Sibling thread exited TransferIntercept BEFORE old Emby files finished deleting!",
            )

        gc.collect()
        if hasattr(sub_mod, "_MEDIA_CLEANUP_LOCKS"):
            self.assertEqual(len(sub_mod._MEDIA_CLEANUP_LOCKS), 0)

    def test_different_media_runs_in_parallel(self):
        sub_mod = _load_subscription_module()
        SubscriptionCleanup = sub_mod.SubscriptionCleanup

        class _ParallelCleanup(SubscriptionCleanup):
            def _claim_clear_history_task(self, media_source, media_id, event_data):
                return {"subscribe_desc": media_id, "histories": []}

            def clear_transfer_dest_histories(self, task, mediainfo=None, meta=None):
                time.sleep(0.2)
                return True

        sc = _ParallelCleanup(task_data_update=lambda *a, **kw: None)
        ev1 = types.SimpleNamespace(
            event_data=types.SimpleNamespace(
                cancel=False,
                mediainfo=types.SimpleNamespace(media_source="tmdb", media_id="1001"),
                meta=None,
            )
        )
        ev2 = types.SimpleNamespace(
            event_data=types.SimpleNamespace(
                cancel=False,
                mediainfo=types.SimpleNamespace(media_source="tmdb", media_id="1002"),
                meta=None,
            )
        )

        t0 = time.monotonic()
        t1 = threading.Thread(target=sc.handle_history_clear, args=(ev1,))
        t2 = threading.Thread(target=sc.handle_history_clear, args=(ev2,))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.35, f"Different media blocked each other: elapsed={elapsed:.3f}s")


if __name__ == "__main__":
    unittest.main()
