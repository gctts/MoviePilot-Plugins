# 清理硬链接（RemoveLink）

基于官方 `jxxghp/MoviePilot-Plugins` `RemoveLink v2.3.3`（提交 `d18d705`）适配 MoviePilot V3 的自用增强版（`v2.4.2`）。

## 相比官方原版的主要改动

1. **切换 `watchdog` 监听 + 异步后台初始化（`v2.4.1`–`v2.4.2`）**
   - 监听层由 `watchfiles` 改为 `watchdog`（原生 `Observer` 释放 Python GIL，不再在重启或重载时假死卡住 WebUI、健康检查和定时任务；遇 inotify 上限时自动回退 `PollingObserver`）；
   - `init_plugin` 毫秒级返回并由后台线程建索引，彻底解决“插件变更正忙”无法保存其他插件的问题；
   - 文件索引扫描改用 `os.scandir` 且扫描期间不持有 `state_lock`，支持重载/停止时通过代际号立即中止旧扫描，并在 `stop_service` 中做 2 秒有界等待。
2. **兼容极空间 `zfsv3 (kufs)` 硬链接删除残留**
   - 统一使用 `unlinkat(dir_fd, name)` 并在删除前对关联硬链接路径做 `lexists` 刷新 `kufs` 目录项缓存；
   - 删除后仅当**同一 `(st_dev, st_ino)` 仍在盘上且 `st_nlink == 1`** 时才安全补删，避免洗版覆盖或 qB 删种删文件后在 Emby 端残留 `nlink=1` 孤儿文件。
2. **修复联动删除时清理目标路径传错的 Bug**
   - 原版在删除硬链接 `file` 后误将 `file_path` 再次传给 `delete_scrap_infos`、`DownloadFileDeleted` 与 `delete_history`；现已改为传入被联动删除的 `file` 路径，确保：
     - qB 删源文件时，Emby 侧同名刮削文件与空目录会被正确清理；
     - Emby 删硬链接时，下载器侧能收到正确的源文件路径触发删种与历史清理。
3. **补全刮削文件与字幕后缀，并支持自定义刮削后缀**
   - 默认刮削/附属文件后缀扩展为：`.jpg` / `.jpeg` / `.png`（如 `clearlogo.png`）/ `.webp` / `.tbn` / `.svg` / `.nfo` / `.bif` / `.srt` / `.ass` / `.ssa` / `.sub` / `.idx` / `.vtt` / `.sup` / `.lrc`；
   - 新增「自定义刮削文件后缀」表单项，可按需补充（如 `.txt,.xml`）；
   - 单集删除仅清理该集同名附属文件，整部剧/电影视频全部删除后会自动清空残余海报/Logo/字幕并删除空剧集文件夹。
4. **修复空目录清理边界检查**
   - 修复原版 `Path in list[str]` 永远为 `False` 的比较缺陷，严格在配置的「监控目录」根路径处停止，避免误删监控根目录。
