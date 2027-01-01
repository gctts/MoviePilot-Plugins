#!/usr/bin/env python3
"""Sync SubscribeAssistantEnhanced (v3) from InfinityPacer/MoviePilot-Plugins and
apply the per-media TransferIntercept wash cleanup concurrency lock patch.

Exit codes:
  0 - Sync succeeded (patch applied or upstream already fixed)
  1 - Fatal error (upstream layout changed, patch failed, or syntax invalid)
"""

from __future__ import annotations

import argparse
import ast
import json
import py_compile
import re
import shutil
import sys
from pathlib import Path

PLUGIN_ID = "SubscribeAssistantEnhanced"
PLUGIN_DIR_NAME = "subscribeassistantenhanced"
PATCH_MARKER = "GCTTS_WASH_CONCURRENCY_LOCK"
RAW_ICON_URL = (
    "https://raw.githubusercontent.com/gctts/MoviePilot-Plugins/main/"
    "icons/subscribeassistantenhanced.png"
)

LOCK_HELPER_BLOCK = """
# GCTTS_WASH_CONCURRENCY_LOCK: serialize concurrent TransferIntercept cleanups per media
class _MediaCleanupLock:
    __slots__ = ("lock", "__weakref__")

    def __init__(self):
        self.lock = threading.RLock()


_MEDIA_CLEANUP_LOCKS_GUARD = threading.Lock()
_MEDIA_CLEANUP_LOCKS: "weakref.WeakValueDictionary[tuple[str, str], _MediaCleanupLock]" = (
    weakref.WeakValueDictionary()
)


def _get_media_cleanup_lock(media_source: str, media_id: str) -> _MediaCleanupLock:
    key = (str(media_source), str(media_id))
    with _MEDIA_CLEANUP_LOCKS_GUARD:
        box = _MEDIA_CLEANUP_LOCKS.get(key)
        if box is None:
            box = _MediaCleanupLock()
            _MEDIA_CLEANUP_LOCKS[key] = box
        return box
"""

WRAPPER_METHOD_TEMPLATE = """{indent}def handle_history_clear(self, event) -> bool:
{indent}    \"\"\"TransferIntercept 阶段按清理快照删除旧媒体库目标文件（按媒体维度加锁防并发误删）。\"\"\"
{indent}    data = getattr(event, "event_data", None)
{indent}    if not data or getattr(data, "cancel", False):
{indent}        return False
{indent}    mediainfo = getattr(data, "mediainfo", None)
{indent}    media_source = getattr(mediainfo, "media_source", None) if mediainfo else None
{indent}    media_id = getattr(mediainfo, "media_id", None) if mediainfo else None
{indent}    if not media_source or not media_id:
{indent}        return self._handle_history_clear_unlocked(event)
{indent}    # GCTTS_WASH_CONCURRENCY_LOCK
{indent}    box = _get_media_cleanup_lock(str(media_source), str(media_id))
{indent}    with box.lock:
{indent}        return self._handle_history_clear_unlocked(event)

"""


def _copy_plugin_dir(src_dir: Path, dst_dir: Path) -> None:
    if not src_dir.is_dir():
        raise RuntimeError(f"Upstream plugin directory missing: {src_dir}")
    if dst_dir.exists():
        shutil.rmtree(dst_dir)

    def _ignore(_directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            if name in {"__pycache__", "node_modules", ".pytest_cache", ".DS_Store"}:
                ignored.add(name)
            elif name.endswith((".pyc", ".pyo")):
                ignored.add(name)
        return ignored

    shutil.copytree(src_dir, dst_dir, ignore=_ignore)


def _upstream_already_has_lock(tree: ast.Module, method_node: ast.FunctionDef) -> bool:
    """Detect whether upstream itself added a threading lock around handle_history_clear."""
    method_src_has_with = any(isinstance(n, (ast.With, ast.AsyncWith)) for n in ast.walk(method_node))
    if not method_src_has_with:
        return False
    for node in ast.walk(method_node):
        if isinstance(node, ast.With):
            for item in node.items:
                ctx_dump = ast.dump(item.context_expr).lower()
                if "lock" in ctx_dump:
                    return True
    return False


def _ensure_imports(text: str) -> str:
    need_threading = re.search(r"^\s*import\s+threading\b", text, re.MULTILINE) is None
    need_weakref = re.search(r"^\s*import\s+weakref\b", text, re.MULTILINE) is None
    if not need_threading and not need_weakref:
        return text

    insert_lines: list[str] = []
    if need_threading:
        insert_lines.append("import threading")
    if need_weakref:
        insert_lines.append("import weakref")
    insertion = "\n".join(insert_lines) + "\n"

    m = re.search(r"^import\s+time\s*$", text, re.MULTILINE)
    if m:
        pos = m.end() + 1 if m.end() < len(text) and text[m.end()] == "\n" else m.end()
        return text[:pos] + insertion + text[pos:]

    # Fallback: insert before the first import statement
    m = re.search(r"^(?:import|from)\s+", text, re.MULTILINE)
    if not m:
        raise RuntimeError("Could not locate import block in cleanup/subscription.py")
    return text[: m.start()] + insertion + text[m.start() :]


def _insert_lock_helpers(text: str) -> str:
    m = re.search(r"^class\s+SubscriptionCleanup\b", text, re.MULTILINE)
    if not m:
        raise RuntimeError("Could not locate class SubscriptionCleanup in cleanup/subscription.py")
    return text[: m.start()] + LOCK_HELPER_BLOCK.lstrip("\n") + "\n\n" + text[m.start() :]


def _patch_subscription_py(sub_py: Path) -> str:
    """Apply the concurrency lock patch. Returns 'patched' or 'upstream_fixed'."""
    if not sub_py.is_file():
        raise RuntimeError(f"Expected file not found: {sub_py}")

    original = sub_py.read_text(encoding="utf-8")
    if PATCH_MARKER in original:
        return "patched"

    tree = ast.parse(original, filename=str(sub_py))
    target_cls = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "SubscriptionCleanup":
            target_cls = node
            break
    if target_cls is None:
        raise RuntimeError("class SubscriptionCleanup not found in cleanup/subscription.py")

    target_method = None
    for item in target_cls.body:
        if isinstance(item, ast.FunctionDef) and item.name == "handle_history_clear":
            target_method = item
            break
    if target_method is None:
        raise RuntimeError(
            "SubscriptionCleanup.handle_history_clear not found in cleanup/subscription.py"
        )

    if _upstream_already_has_lock(tree, target_method):
        return "upstream_fixed"

    # Step 1: Add imports and lock helpers above SubscriptionCleanup
    updated = _ensure_imports(original)
    updated = _insert_lock_helpers(updated)

    # Step 2: Re-parse to get exact line number of handle_history_clear
    tree2 = ast.parse(updated, filename=str(sub_py))
    method_lineno = None
    for node in tree2.body:
        if isinstance(node, ast.ClassDef) and node.name == "SubscriptionCleanup":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "handle_history_clear":
                    method_lineno = item.lineno
                    break
    if method_lineno is None:
        raise RuntimeError("Failed to re-locate handle_history_clear after inserting helpers")

    lines = updated.splitlines(keepends=True)
    def_line = lines[method_lineno - 1]
    m_def = re.match(r"^(\s*)def\s+handle_history_clear\b", def_line)
    if not m_def:
        raise RuntimeError(f"Unexpected handle_history_clear definition line: {def_line!r}")

    indent = m_def.group(1)
    # Rename original method to _handle_history_clear_unlocked without touching its body
    lines[method_lineno - 1] = def_line.replace(
        "def handle_history_clear", "def _handle_history_clear_unlocked", 1
    )
    wrapper_code = WRAPPER_METHOD_TEMPLATE.format(indent=indent)
    lines.insert(method_lineno - 1, wrapper_code)

    final_text = "".join(lines)
    # Verify AST & bytecode compilation
    ast.parse(final_text, filename=str(sub_py))
    sub_py.write_text(final_text, encoding="utf-8")
    py_compile.compile(str(sub_py), doraise=True)
    return "patched"


def _compile_all_py(plugin_dir: Path) -> int:
    count = 0
    for py_file in sorted(plugin_dir.rglob("*.py")):
        py_compile.compile(str(py_file), doraise=True)
        count += 1
    return count


def _sync_package_manifest(
    upstream_pkg_path: Path,
    repo_pkg_path: Path,
    has_local_icon: bool,
    patch_status: str,
) -> str:
    upstream_pkg = json.loads(upstream_pkg_path.read_text(encoding="utf-8"))
    if PLUGIN_ID not in upstream_pkg:
        raise RuntimeError(f"{PLUGIN_ID} not found in upstream {upstream_pkg_path}")

    entry = dict(upstream_pkg[PLUGIN_ID])
    version = str(entry.get("version") or "").strip()
    if not version:
        raise RuntimeError(f"{PLUGIN_ID} has empty version in upstream manifest")

    if has_local_icon:
        entry["icon"] = RAW_ICON_URL
    entry["release"] = True

    history = dict(entry.get("history") or {})
    ver_key = f"v{version}"
    note_prefix = (
        "[含 gctts 洗版并发锁补丁] "
        if patch_status == "patched"
        else "[gctts 同步上游，上游已含并发锁] "
    )
    if ver_key in history:
        if not str(history[ver_key]).startswith(note_prefix):
            history[ver_key] = note_prefix + str(history[ver_key])
    else:
        history = {ver_key: note_prefix + f"同步上游 {ver_key}", **history}
    entry["history"] = history

    repo_pkg = json.loads(repo_pkg_path.read_text(encoding="utf-8")) if repo_pkg_path.exists() else {}
    repo_pkg[PLUGIN_ID] = entry
    repo_pkg_path.write_text(
        json.dumps(repo_pkg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return version


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync SubscribeAssistantEnhanced with concurrency lock patch")
    parser.add_argument("--upstream-dir", required=True, type=Path)
    parser.add_argument("--repo-dir", required=True, type=Path)
    args = parser.parse_args()

    upstream_dir: Path = args.upstream_dir.resolve()
    repo_dir: Path = args.repo_dir.resolve()

    src_plugin = upstream_dir / "plugins.v3" / PLUGIN_DIR_NAME
    dst_plugin = repo_dir / "plugins.v3" / PLUGIN_DIR_NAME

    _copy_plugin_dir(src_plugin, dst_plugin)

    sub_py = dst_plugin / "cleanup" / "subscription.py"
    patch_status = _patch_subscription_py(sub_py)
    compiled = _compile_all_py(dst_plugin)

    src_icon = upstream_dir / "icons" / f"{PLUGIN_DIR_NAME}.png"
    dst_icon = repo_dir / "icons" / f"{PLUGIN_DIR_NAME}.png"
    has_local_icon = False
    if src_icon.is_file():
        dst_icon.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_icon, dst_icon)
        has_local_icon = True

    version = _sync_package_manifest(
        upstream_pkg_path=upstream_dir / "package.v3.json",
        repo_pkg_path=repo_dir / "package.v3.json",
        has_local_icon=has_local_icon,
        patch_status=patch_status,
    )

    print(
        f"SYNC_OK plugin={PLUGIN_ID} version={version} patch_status={patch_status} "
        f"compiled_py={compiled} local_icon={has_local_icon}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"SYNC_FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
