import os
import re
import threading
import time
import traceback
from pathlib import Path
from typing import List, Tuple, Dict, Any, Optional, Set, Callable

from watchfiles import Change, watch
from app.core.config import settings
from app.db.transferhistory_oper import TransferHistoryOper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import NotificationType
from app.core.event import eventmanager
from app.schemas.types import EventType

state_lock = threading.Lock()

# 默认视为刮削/附属文件的扩展名（含海报、背景图、clearlogo.png、NFO、字幕等）
DEFAULT_SCRAPE_EXTS: Set[str] = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".tbn",
    ".svg",
    ".nfo",
    ".bif",
    ".srt",
    ".ass",
    ".ssa",
    ".sub",
    ".idx",
    ".vtt",
    ".sup",
    ".lrc",
}


def _parse_extensions(raw: Optional[str]) -> Set[str]:
    """
    解析自定义扩展名字符串（支持逗号、分号、空格、换行分隔），统一规范为小写并带前导点号。
    """
    if not raw:
        return set()
    result: Set[str] = set()
    for token in re.split(r"[\s,;，；]+", str(raw).strip()):
        ext = token.strip().casefold()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = f".{ext}"
        result.add(ext)
    return result


def _unlinkat(file_path: Path) -> None:
    """
    使用 unlinkat(dir_fd, name) 删除文件，规避极空间 zfsv3 (kufs) 路径缓存导致单次 os.unlink 残留的问题。
    """
    p = Path(file_path)
    if hasattr(os, "O_RDONLY") and os.name == "posix":
        dir_fd = os.open(p.parent, os.O_RDONLY)
        try:
            os.unlink(p.name, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    else:
        os.unlink(p)


def _unlink_with_zfsv3_retry(
    file_path: Path,
    expected_inode: Optional[Tuple[int, int]] = None,
    peer_paths: Optional[List[Path]] = None,
) -> bool:
    """
    安全删除硬链接文件，兼容极空间 zfsv3 (kufs) 硬链接 unlink 残留行为。

    在 zfsv3 上删除硬链接或曾经硬链接过的文件时，单次 unlink 可能只释放一端或仍把目标目录项
    留在盘上（st_nlink == 1）。此处先对关联路径做一次 lexists 触发 kufs 刷新失效目录项，
    再用 unlinkat 删除；仅当删除后同一 (st_dev, st_ino) 仍在盘上且 st_nlink == 1 时补删，
    绝不误伤其它硬链接或并发新建的同名文件。
    :return: 目标文件已被确认删除（或本就不存在）返回 True，否则返回 False
    """
    p = Path(file_path)
    for peer in peer_paths or []:
        try:
            os.path.lexists(peer)
        except OSError:
            pass

    target_identity = expected_inode
    if target_identity is None:
        try:
            st = os.lstat(p)
            target_identity = (st.st_dev, st.st_ino)
        except FileNotFoundError:
            return True
        except OSError:
            pass

    try:
        _unlinkat(p)
    except FileNotFoundError:
        return True

    if target_identity is not None:
        for _ in range(2):
            try:
                after = os.lstat(p)
            except FileNotFoundError:
                return True
            if (after.st_dev, after.st_ino) == tuple(target_identity) and after.st_nlink == 1:
                try:
                    _unlinkat(p)
                    logger.info(f"检测到 zfsv3 硬链接删除残留（nlink=1），已补删：{p}")
                except FileNotFoundError:
                    return True
            else:
                break

    return not os.path.lexists(p)


def _has_suffix_in(file_path: Path, extensions: List[str]) -> bool:
    """
    判断文件后缀是否命中给定扩展名列表。
    """
    if not file_path.suffix:
        return False
    return file_path.suffix.casefold() in {ext.casefold() for ext in extensions}


def _is_download_tmp_file(file_path: Path) -> bool:
    """
    判断文件是否为下载器尚未完成的临时文件。
    """
    return _has_suffix_in(file_path, settings.DOWNLOAD_TMPEXT + [".mp"])


def _is_media_file(file_path: Path) -> bool:
    """
    判断文件是否为媒体文件本体（视频），而不是刮削文件。
    """
    return _has_suffix_in(file_path, settings.RMT_MEDIAEXT)


def _find_tmp_alias(file_path: Path, identity: Tuple[int, int]) -> Optional[Path]:
    """
    查找被下载器改名为临时文件、但仍指向同一文件实体的路径。

    Transmission 开启 rename-partial-files、qBittorrent 开启“未完成文件添加扩展名”后，
    校验或续传时会把未完成的 X.mkv 改名为 X.mkv.part / X.mkv.!qB，文件实体（设备号+inode）
    并未删除。此时不能按“源文件被删除”去清理它的硬链接、刮削文件和转移记录。
    :param file_path: 收到删除事件的原路径
    :param identity: 原文件的 (st_dev, st_ino)
    :return: 仍指向同一实体的临时文件路径，没有则返回 None
    """
    for suffix in settings.DOWNLOAD_TMPEXT + [".mp"]:
        candidate = file_path.with_name(file_path.name + suffix)
        try:
            stat_info = candidate.stat()
        except OSError:
            continue
        if (stat_info.st_dev, stat_info.st_ino) == tuple(identity):
            return candidate
    return None


class WatchfilesEvent:
    """
    watchfiles 目录监控事件。
    """

    def __init__(self, src_path: str, is_directory: bool):
        """
        初始化目录监控事件。
        :param src_path: 事件路径
        :param is_directory: 是否为目录
        """
        self.src_path = src_path
        self.dest_path = src_path
        self.is_directory = is_directory


class WatchfilesObserver:
    """
    基于 watchfiles 的目录监控适配器。
    """

    def __init__(self, timeout: int = 10, force_polling: Optional[bool] = None):
        """
        初始化目录监控适配器。
        :param timeout: 兼容模式轮询间隔秒数
        :param force_polling: 是否强制轮询，None 表示自动选择平台原生模式
        """
        self._force_polling = force_polling
        self._poll_delay_ms = max(int(timeout * 1000), 300)
        self._stop_event = threading.Event()
        self._thread = None
        self._handler = None
        self._path = None
        self._recursive = True

    def schedule(self, handler: Any, path: str, recursive: bool = True):
        """
        设置监控处理器和路径。
        :param handler: 事件处理器
        :param path: 监控路径
        :param recursive: 是否递归监控
        """
        self._handler = handler
        self._path = path
        self._recursive = recursive

    def start(self):
        """
        启动目录监控线程。
        """
        if not self._handler or not self._path:
            raise ValueError("目录监控处理器或路径未设置")
        if not Path(self._path).exists():
            raise FileNotFoundError(f"监控目录不存在：{self._path}")
        if not Path(self._path).is_dir():
            raise NotADirectoryError(f"监控路径不是目录：{self._path}")
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        """
        停止目录监控线程。
        """
        self._stop_event.set()

    def join(self, timeout: Optional[float] = None):
        """
        等待目录监控线程退出。
        :param timeout: 最大等待秒数
        """
        if self._thread:
            self._thread.join(timeout=timeout)

    def _run(self):
        """
        运行 watchfiles 监控循环，快速模式异常时回退到轮询。
        """
        try:
            self._run_watch(force_polling=self._force_polling)
        except Exception as err:
            if self._stop_event.is_set():
                return
            if self._force_polling is True:
                logger.error(f"{self._path} 目录监控发生错误：{err}")
                logger.debug(traceback.format_exc())
                return
            logger.warn(f"{self._path} 快速模式监控失败，自动切换到兼容模式：{err}")
            try:
                self._run_watch(force_polling=True)
            except Exception as fallback_err:
                if not self._stop_event.is_set():
                    logger.error(f"{self._path} 兼容模式监控失败：{fallback_err}")
                    logger.debug(traceback.format_exc())

    def _run_watch(self, force_polling: Optional[bool]):
        """
        执行 watchfiles 监控。
        :param force_polling: 是否强制轮询
        """
        for changes in watch(
                self._path,
                stop_event=self._stop_event,
                rust_timeout=1000,
                yield_on_timeout=True,
                force_polling=force_polling,
                poll_delay_ms=self._poll_delay_ms,
                recursive=self._recursive,
                ignore_permission_denied=True):
            if self._stop_event.is_set():
                break
            if not changes:
                continue
            if hasattr(self._handler, "dispatch_changes"):
                self._handler.dispatch_changes(changes=changes)
            else:
                for change_type, event_path in sorted(changes, key=lambda item: item[1]):
                    self._handler.dispatch(change_type=change_type, event_path=event_path)


class FileMonitorHandler:
    """
    目录监控处理。
    """

    def __init__(self, monpath: str, sync: Any):
        """
        初始化目录监控处理器。
        :param monpath: 监控目录
        :param sync: 插件实例
        """
        self._watch_path = monpath
        self.sync = sync

    def dispatch_changes(self, changes: set[tuple[Change, str]]):
        """
        批量分发 watchfiles 事件，避免同批次移动事件被误判为删除。
        :param changes: watchfiles 事件集合
        """
        sorted_changes = sorted(changes, key=lambda item: item[1])
        added_inodes = set()
        for change_type, event_path in sorted_changes:
            if change_type not in {Change.added, Change.modified}:
                continue
            self.dispatch(change_type=change_type, event_path=event_path)
            inode = self.sync.state_set.get(str(Path(event_path)))
            if inode:
                added_inodes.add(inode)
        for change_type, event_path in sorted_changes:
            if change_type != Change.deleted:
                continue
            file_path = Path(event_path)
            deleted_inode = self.sync.state_set.get(str(file_path))
            if deleted_inode and deleted_inode in added_inodes:
                logger.info(f"监测到文件移动：{file_path}，跳过删除联动")
                with state_lock:
                    self.sync.state_set.pop(str(file_path), None)
                continue
            self.dispatch(change_type=change_type, event_path=event_path)

    def dispatch(self, change_type: Change, event_path: str):
        """
        分发 watchfiles 事件。
        :param change_type: 事件类型
        :param event_path: 事件路径
        """
        if change_type in {Change.added, Change.modified}:
            path = Path(event_path)
            if not path.exists():
                return
            event = WatchfilesEvent(src_path=event_path, is_directory=path.is_dir())
            self.on_created(event)
        elif change_type == Change.deleted:
            event = WatchfilesEvent(
                src_path=event_path,
                is_directory=self.sync.is_known_directory(event_path)
            )
            self.on_deleted(event)

    def on_created(self, event):
        """
        处理新增或修改事件，维护文件 inode 状态。
        :param event: 目录监控事件
        """
        if event.is_directory:
            self.sync.dir_state_set.add(str(Path(event.src_path)))
            return
        file_path = Path(event.src_path)
        if _is_download_tmp_file(file_path):
            return
        logger.info(f"监测到新增文件：{file_path}")
        if self.sync.exclude_keywords:
            for keyword in self.sync.exclude_keywords.split("\n"):
                if keyword and keyword in str(file_path):
                    logger.info(f"{file_path} 命中过滤关键字 {keyword}，不处理")
                    return
        # 新增文件记录
        with state_lock:
            try:
                stat_info = file_path.stat()
                self.sync.state_set[str(file_path)] = (stat_info.st_dev, stat_info.st_ino)
            except Exception as e:
                logger.error(f"新增文件记录失败：{str(e)}")

    def on_moved(self, event):
        """
        处理移动事件，兼容旧事件调用语义。
        :param event: 目录监控事件
        """
        if event.is_directory:
            return
        file_path = Path(event.dest_path)
        if _is_download_tmp_file(file_path):
            return
        logger.info(f"监测到新增文件：{file_path}")
        if self.sync.exclude_keywords:
            for keyword in self.sync.exclude_keywords.split("\n"):
                if keyword and keyword in str(file_path):
                    logger.info(f"{file_path} 命中过滤关键字 {keyword}，不处理")
                    return
        # 新增文件记录
        with state_lock:
            stat_info = file_path.stat()
            self.sync.state_set[str(file_path)] = (stat_info.st_dev, stat_info.st_ino)

    def on_deleted(self, event):
        """
        处理删除事件。
        :param event: 目录监控事件
        """
        file_path = Path(event.src_path)
        if event.is_directory:
            self.sync.dir_state_set.discard(str(file_path))
            # 单独处理文件夹删除触发删除种子
            if self.sync._delete_torrents:
                # 发送事件
                logger.info(f"监测到删除文件夹：{file_path}")
                eventmanager.send_event(
                    EventType.DownloadFileDeleted, {"src": str(file_path)}
                )
            return
        if _is_download_tmp_file(file_path):
            return
        logger.info(f"监测到删除文件：{file_path}")
        # 命中过滤关键字不处理
        if self.sync.exclude_keywords:
            for keyword in self.sync.exclude_keywords.split("\n"):
                if keyword and keyword in str(file_path):
                    logger.info(f"{file_path} 命中过滤关键字 {keyword}，不处理")
                    return
        # 删除硬链接文件
        self.sync.handle_deleted(file_path)


def updateState(
    monitor_dirs: List[str],
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Tuple[Dict[str, Tuple[int, int]], set[str]]:
    """
    更新监控目录的文件列表（基于 os.scandir 迭代遍历，支持取消检查且无需长持锁）。
    """
    # 记录开始时间
    start_time = time.time()
    state_set: Dict[str, Tuple[int, int]] = {}
    dir_state_set: set[str] = set()
    for mon_path in monitor_dirs:
        mon_path = mon_path.strip()
        if not mon_path:
            continue
        stack = [mon_path]
        while stack:
            if cancel_check and cancel_check():
                logger.info("检测到插件重载/停止，中止旧的文件索引构建")
                return state_set, dir_state_set
            current = stack.pop()
            dir_state_set.add(str(Path(current)))
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                dir_state_set.add(str(Path(entry.path)))
                                stack.append(entry.path)
                            else:
                                stat_info = entry.stat(follow_symlinks=True)
                                state_set[str(Path(entry.path))] = (
                                    stat_info.st_dev,
                                    stat_info.st_ino,
                                )
                        except OSError:
                            continue
            except OSError:
                continue
    # 记录结束时间
    end_time = time.time()
    # 计算耗时
    elapsed_time = end_time - start_time
    logger.info(f"更新文件列表完成，共计{len(state_set)}个文件，耗时：{elapsed_time:.2f}秒")

    return state_set, dir_state_set


class RemoveLink(_PluginBase):
    # 插件名称
    plugin_name = "清理硬链接"
    # 插件描述
    plugin_desc = "监控目录内文件被删除时，同步删除监控目录内所有和它硬链接的文件，支持完整刮削/字幕清理与极空间 zfsv3 硬链接删除兼容。"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/gctts/MoviePilot-Plugins/main/icons/Ombi_A.png"
    # 插件版本
    plugin_version = "2.4.1"
    # 插件作者
    plugin_author = "gctts"
    # 作者主页
    author_url = "https://github.com/gctts/MoviePilot-Plugins"
    # 插件配置项ID前缀
    plugin_config_prefix = "linkdeleted_"
    # 加载顺序
    plugin_order = 0
    # 可使用的用户级别
    auth_level = 1

    # private property defaults
    monitor_dirs = ""
    exclude_dirs = ""
    exclude_keywords = ""
    custom_scrap_extensions = ""
    _enabled = False
    _notify = False
    _delete_scrap_infos = False
    _delete_torrents = False
    _delete_history = False
    _observer: List[Any] = []
    # 监控目录的文件列表，值为 (st_dev, st_ino)，同一文件实体的硬链接二者都相同
    state_set: Dict[str, Tuple[int, int]] = {}
    # 监控目录的目录列表，用于删除事件识别目录
    dir_state_set: set[str] = set()

    def __init__(self):
        super().__init__()
        self._observer = []
        self.state_set = {}
        self.dir_state_set = set()
        self._lifecycle_lock = threading.Lock()
        self._init_generation = 0
        self._bootstrap_thread: Optional[threading.Thread] = None

    def init_plugin(self, config: dict = None):
        logger.info(f"Hello, RemoveLink! config {config}")
        if config:
            self._enabled = bool(config.get("enabled"))
            self._notify = bool(config.get("notify"))
            self.monitor_dirs = config.get("monitor_dirs") or ""
            self.exclude_dirs = config.get("exclude_dirs") or ""
            self.exclude_keywords = config.get("exclude_keywords") or ""
            self.custom_scrap_extensions = config.get("custom_scrap_extensions") or ""
            self._delete_scrap_infos = bool(config.get("delete_scrap_infos"))
            self._delete_torrents = bool(config.get("delete_torrents"))
            self._delete_history = bool(config.get("delete_history"))

        # 停止现有任务并推进代际号，确保旧的后台初始化线程自动退出
        self.stop_service()

        if self._enabled:
            # 读取目录配置
            monitor_dirs = [d.strip() for d in self.monitor_dirs.split("\n") if d.strip()]
            logger.info(f"监控目录：{monitor_dirs}")
            if not monitor_dirs:
                return
            with self._lifecycle_lock:
                generation = self._init_generation
            # 异步后台启动目录监控与构建文件索引，避免同步阻塞 MoviePilot 插件变更锁
            self._bootstrap_thread = threading.Thread(
                target=self._bootstrap_monitors,
                args=(generation, monitor_dirs),
                name=f"RemoveLinkBootstrap-{generation}",
                daemon=True,
            )
            self._bootstrap_thread.start()
            logger.info(f"已提交后台目录监控初始化（共 {len(monitor_dirs)} 个目录）")

    def _bootstrap_monitors(self, generation: int, monitor_dirs: List[str]):
        """
        在后台线程中启动目录监控并构建文件 inode 索引。
        """
        def _is_cancelled() -> bool:
            return self._init_generation != generation

        with state_lock:
            if _is_cancelled():
                return
            self.state_set = {}
            self.dir_state_set = set()

        for mon_path in monitor_dirs:
            if _is_cancelled():
                return
            try:
                observer = WatchfilesObserver(timeout=10, force_polling=None)
                observer.schedule(
                    FileMonitorHandler(mon_path, self), mon_path, recursive=True
                )
                observer.daemon = True
                observer.start()
                with self._lifecycle_lock:
                    if _is_cancelled():
                        observer.stop()
                        return
                    self._observer.append(observer)
                logger.info(f"{mon_path} 的目录监控服务启动")
            except Exception as e:
                err_msg = str(e)
                logger.error(f"{mon_path} 启动目录监控失败：{err_msg}")
                if getattr(self, "systemmessage", None):
                    self.systemmessage.put(f"{mon_path} 启动目录监控失败：{err_msg}", title="清理硬链接")

        # 扫描盘面时不持有 state_lock，避免阻塞实时事件；完成后再短持锁合并
        new_state, new_dirs = updateState(monitor_dirs, cancel_check=_is_cancelled)
        if _is_cancelled():
            return
        with state_lock:
            if _is_cancelled():
                return
            merged_state = dict(new_state)
            merged_state.update(self.state_set)
            self.state_set = merged_state
            self.dir_state_set = new_dirs | self.dir_state_set

    def __update_config(self):
        """
        更新配置
        """
        self.update_config(
            {
                "enabled": self._enabled,
                "notify": self._notify,
                "monitor_dirs": self.monitor_dirs,
                "exclude_dirs": self.exclude_dirs,
                "exclude_keywords": self.exclude_keywords,
                "custom_scrap_extensions": self.custom_scrap_extensions,
                "delete_scrap_infos": self._delete_scrap_infos,
                "delete_torrents": self._delete_torrents,
                "delete_history": self._delete_history,
            }
        )

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        pass

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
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
                                            "model": "enabled",
                                            "label": "启用插件",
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
                                            "model": "notify",
                                            "label": "发送通知",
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
                                            "model": "delete_scrap_infos",
                                            "label": "清理刮削文件(beta)",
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
                                            "model": "delete_torrents",
                                            "label": "联动删除种子",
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
                                            "model": "delete_history",
                                            "label": "删除历史记录",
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
                                            "model": "monitor_dirs",
                                            "label": "监控目录",
                                            "rows": 5,
                                            "placeholder": "源目录及硬链接目录均需加入监控，每一行一个目录",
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
                                            "model": "exclude_dirs",
                                            "label": "不删除目录",
                                            "rows": 5,
                                            "placeholder": "该目录下的文件不会被动删除，一行一个目录",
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
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "exclude_keywords",
                                            "label": "排除关键词",
                                            "rows": 2,
                                            "placeholder": "每一行一个关键词",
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
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "custom_scrap_extensions",
                                            "label": "自定义刮削文件后缀（可选）",
                                            "placeholder": "默认已含 jpg/jpeg/png/webp/tbn/svg/nfo/bif 及常见字幕后缀，可额外补充如 .txt,.xml",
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
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "联动删除种子需安装插件[下载器助手]并打开监听源文件事件",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "开启清理刮削文件后，删除单集仅清理该集附属文件；若整部剧/电影目录内仅剩刮削图（含 clearlogo.png 等）与字幕时，会自动清空并删除空剧集文件夹。",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "监控目录如有多个需换行，源目录和硬链接目录都需要添加到监控目录中；如需实现删除硬链接时不删除源文件，可把源文件目录配置到不删除目录中。",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "notify": False,
            "delete_scrap_infos": False,
            "delete_torrents": False,
            "delete_history": False,
            "monitor_dirs": "",
            "exclude_dirs": "",
            "exclude_keywords": "",
            "custom_scrap_extensions": "",
        }

    def get_page(self) -> List[dict]:
        pass

    def stop_service(self):
        """
        退出插件（推进代际号取消进行中的后台初始化，并对监控线程做有界等待避免卡死）。
        """
        with self._lifecycle_lock:
            self._init_generation += 1
            observers = list(self._observer)
            self._observer = []
        for observer in observers:
            try:
                observer.stop()
                observer.join(timeout=2.0)
            except Exception as e:
                print(str(e))
                logger.error(f"停止目录监控失败：{str(e)}")

    def _get_scrape_exts(self) -> Set[str]:
        """
        返回默认刮削/字幕扩展名与用户自定义扩展名的并集（全小写含前导点号）。
        """
        return DEFAULT_SCRAPE_EXTS | _parse_extensions(self.custom_scrap_extensions)

    def _get_monitor_root_paths(self) -> Set[Path]:
        """
        返回规范化后的监控根目录 Path 集合，用于阻止空目录清理向上越界。
        """
        return {Path(d.strip()) for d in (self.monitor_dirs or "").split("\n") if d.strip()}

    def __is_excluded(self, file_path: Path) -> bool:
        """
        是否排除目录
        """
        for exclude_dir in (self.exclude_dirs or "").split("\n"):
            exclude_dir = exclude_dir.strip()
            if exclude_dir and exclude_dir in str(file_path):
                return True
        return False

    def is_known_directory(self, event_path: str) -> bool:
        """
        判断删除事件路径是否为已知目录。
        :param event_path: 事件路径
        """
        return str(Path(event_path)) in self.dir_state_set

    def scrape_files_left(self, path: Path) -> bool:
        """
        检查 path 目录是否只包含刮削/附属文件（不包含子目录或视频等非刮削文件）。
        """
        # 检查 path 下是否有目录
        for dir_name in os.listdir(path):
            if os.path.isdir(os.path.join(path, dir_name)):
                return False

        scrape_exts = self._get_scrape_exts()
        # 检查 path 下是否有非刮削文件
        for file in path.iterdir():
            if file.suffix.casefold() not in scrape_exts:
                return False
        return True

    def delete_scrap_infos(self, path: Path):
        """
        清理 path 相关的刮削文件
        """
        if not self._delete_scrap_infos:
            return
        path = Path(path)
        # 文件所在目录已被删除则退出
        if not os.path.exists(path.parent):
            return
        scrape_exts = self._get_scrape_exts()
        try:
            if path.suffix.casefold() not in scrape_exts:
                # 清理与 path 相关的刮削文件
                name_prefix = path.stem
                for file in path.parent.iterdir():
                    if file.is_dir():
                        continue
                    if not file.name.startswith(name_prefix):
                        continue
                    # X.mkv.part / X.mkv.!qB 是下载器正在校验或续传的数据本体，
                    # 同名的其它视频文件也不是刮削文件，都不能按前缀误删
                    if _is_download_tmp_file(file) or _is_media_file(file):
                        logger.info(f"跳过非刮削文件：{file}")
                        continue
                    _unlinkat(file)
                    logger.info(f"删除刮削文件：{file}")
        except Exception as e:
            logger.error(f"清理刮削文件发生错误：{str(e)}.")
        # 清理空目录
        self.delete_empty_folders(path)

    def delete_history(self, path: str):
        """
        清理 path 相关的历史记录
        """
        if not self._delete_history:
            return
        # 查找历史记录
        _transferhistory = TransferHistoryOper()
        transfer_history = _transferhistory.get_by_src(path)
        if transfer_history:
            # 删除历史记录
            _transferhistory.delete(transfer_history.id)
            logger.info(f"删除历史记录：{transfer_history.id}")

    def delete_empty_folders(self, path: Path):
        """
        从指定路径开始，逐级向上层目录检测并删除空目录，直到遇到非空目录或到达指定监控目录为止
        """
        path = Path(path)
        monitor_roots = self._get_monitor_root_paths()
        while True:
            parent_path = path.parent
            if parent_path == path:
                break
            if self.__is_excluded(parent_path):
                break
            # parent_path 如已被删除则退出检查
            if not os.path.exists(parent_path):
                break
            # 如果当前路径等于监控目录之一，停止向上检查（Path 与 Path 比较，修复原版 Path/str 永不相等问题）
            if parent_path in monitor_roots:
                break

            # 若目录下只剩刮削文件，则清空文件夹
            try:
                if self.scrape_files_left(parent_path):
                    # 清除目录下所有文件
                    for file in parent_path.iterdir():
                        if file.is_dir():
                            continue
                        _unlinkat(file)
                        logger.info(f"删除刮削文件：{file}")
            except Exception as e:
                logger.error(f"清理刮削文件发生错误：{str(e)}.")

            try:
                if not os.listdir(parent_path):
                    os.rmdir(parent_path)
                    self.dir_state_set.discard(str(parent_path))
                    logger.info(f"清理空目录：{parent_path}")
                    if self._notify:
                        self.post_message(
                            mtype=NotificationType.SiteMessage,
                            title="【清理硬链接】",
                            text=f"清理空文件夹：[{parent_path}]\n",
                        )
                else:
                    break
            except Exception as e:
                logger.error(f"清理空目录发生错误：{str(e)}")
                break

            # 更新路径为父目录，准备下一轮检查
            path = parent_path

    def handle_deleted(self, file_path: Path):
        """
        处理删除事件
        """
        file_path = Path(file_path)
        # 删除的文件对应的监控信息
        with state_lock:
            # 下载器校验/续传把 X.mkv 改名为 X.mkv.part 时，文件实体仍在，不是删除；
            # watchfiles 只会给出 deleted 事件，临时文件又不进入监控，这里按磁盘实体判断
            known_inode = self.state_set.get(str(file_path))
            if known_inode:
                tmp_alias = _find_tmp_alias(file_path, known_inode)
                if tmp_alias:
                    logger.info(
                        f"文件 {file_path} 已被下载器改名为临时文件 {tmp_alias.name}，实体仍存在，跳过删除联动"
                    )
                    self.state_set.pop(str(file_path), None)
                    return
            # 清理源侧刮削文件
            self.delete_scrap_infos(file_path)
            if self._delete_torrents:
                # 发送事件
                eventmanager.send_event(
                    EventType.DownloadFileDeleted, {"src": str(file_path)}
                )
            # 删除历史记录
            self.delete_history(str(file_path))
            # 删除的文件 (设备号, inode)
            deleted_inode = self.state_set.get(str(file_path))
            if not deleted_inode:
                logger.info(f"文件 {file_path} 未在监控列表中，不处理")
                return
            self.state_set.pop(str(file_path), None)

            peer_paths = [
                Path(path)
                for path, inode in self.state_set.copy().items()
                if inode == deleted_inode
            ]
            all_related = [file_path, *peer_paths]

            try:
                # 在 state_set 中查找与被删文件设备号和 inode 都相同的文件并删除
                for file in peer_paths:
                    path = str(file)
                    if self.__is_excluded(file):
                        logger.info(f"文件 {file} 在不删除目录中，不处理")
                        continue
                    logger.info(f"删除硬链接文件：{path}， inode: {deleted_inode}")
                    try:
                        _unlink_with_zfsv3_retry(
                            file,
                            expected_inode=deleted_inode,
                            peer_paths=all_related,
                        )
                    except Exception as unlink_err:
                        logger.error(
                            "删除硬链接文件发生错误：%s - %s"
                            % (str(unlink_err), traceback.format_exc())
                        )
                        continue
                    self.state_set.pop(path, None)
                    # 清理被联动删除端的刮削文件及空目录（修复原版误传 file_path 的问题）
                    self.delete_scrap_infos(file)
                    if self._delete_torrents:
                        # 发送被联动删除端路径，确保删除 Emby 端时能通知下载器删除对应源种子
                        eventmanager.send_event(
                            EventType.DownloadFileDeleted, {"src": path}
                        )
                    # 删除历史记录
                    self.delete_history(path)
                    if self._notify:
                        self.post_message(
                            mtype=NotificationType.SiteMessage,
                            title="【清理硬链接】",
                            text=f"监控到删除源文件：[{file_path}]\n"
                                 f"同步删除硬链接文件：[{path}]",
                        )

                # 兜底：极空间 zfsv3 洗版/覆盖删除硬链接时可能错删对端而把 file_path 自身留在盘上（nlink=1）
                if peer_paths and os.path.lexists(file_path):
                    try:
                        st = os.lstat(file_path)
                        if (st.st_dev, st.st_ino) == tuple(deleted_inode) and st.st_nlink == 1:
                            _unlink_with_zfsv3_retry(
                                file_path,
                                expected_inode=deleted_inode,
                                peer_paths=all_related,
                            )
                            self.delete_scrap_infos(file_path)
                    except FileNotFoundError:
                        pass
            except Exception as e:
                logger.error(
                    "删除硬链接文件发生错误：%s - %s" % (str(e), traceback.format_exc())
                )
