# WebView2 Python 日常入口

本文记录 `python main.py` 默认宿主切换后的开发入口约定。不改变业务规则、SQLite schema 或部署 Strategy。

## 启动矩阵

| 命令 | 宿主 | 数据 |
|------|------|------|
| `python main.py` | WPF + WebView2（默认） | 现有生产根，可写 |
| `python main.py --host webview2` | 同上 | 同上 |
| `python main.py --host qt` | 旧 Qt WebEngine | 现有生产根，可写（与切换前一致） |
| `python main.py --read-only` | WebView2 | 生产根，只读 |
| `python main.py --host webview2 --read-only` | WebView2 | 生产根，只读 |
| `python main.py --isolated-root <dir> --writable` | WebView2 | `_tmp` 隔离根，可写 |

日常开发不需要输入 `--allow-production`。

前端源码改完后重新运行 `python main.py` 即加载仓库内最新 HTML/CSS/JS；不要求 PyInstaller 或安装 EXE。WPF 宿主自身变更时由开发启动器按需编译到 `_tmp`。

## 生产数据根

WebView2 日常可写路径与 Qt 共用同一解析：

1. QSettings `SteamModManager` / `WorkshopLibrary` 的 `paths/application_dir`
2. 该根下必须已有 `data/mod_manager.db`（不存在则拒绝，不新建空白生产库）
3. 继续使用原 manifest、备份、封面、归档目录与 `paths/target_dir`

不复制、不迁移、不新建第二套生产库。

## 单写者锁

可写实例对数据根旁的 `data/app_instance.lock` 取排他锁（`services.app_instance`）。同一数据根第二个可写进程被拒绝。只读生产预览不走可写准入；隔离可写使用隔离库旁的同名锁文件。

## 只读

`--read-only` 优先于默认可写。宿主在未获生产可写准入且无隔离根时，向 Python 后端传递 `--read-only`。只读进程不得激活生产 mutation context 写入。

## 生产可写准入边界

| 来源 | 默认可写？ | 机制 |
|------|------------|------|
| `python main.py` / `desktop.webview2_dev_launch` 日常路径 | 是 | 启动器向宿主传 `--allow-production`，并设 `SMM_PYTHON_DAILY_ENTRY=1`；后端仍执行 `require_production_admission` + 写锁 |
| 显式 `--allow-production` | 是 | 同上门禁；不可与 `--read-only` / `--isolated-root` 合用 |
| 安装候选版 Start Menu（`SmmDesktop.exe` 无参数） | **否** | Inno 快捷方式无 `Parameters: "--allow-production"`；宿主对无准入启动向后端传 `--read-only`，并清除子进程上的 `SMM_PYTHON_DAILY_ENTRY` / `SMM_ALLOW_PRODUCTION_BACKEND` |
| Pytest / `SMM_TEST_DB` | **否** | `require_production_admission` 拒绝生产可写 |

`SMM_PYTHON_DAILY_ENTRY` 仅由 `desktop.webview2_dev_launch.launch_webview2_host(..., python_daily_entry=True)` 设置。打包候选版不经过该模块，因此不会因默认入口切换而自动获得生产写入权限。

宿主在 `AllowProduction == false` 时还会从 Python 子进程环境中移除 `SMM_PYTHON_DAILY_ENTRY` 与 `SMM_ALLOW_PRODUCTION_BACKEND`，避免用户环境变量泄漏到候选版/只读启动。该防护位于 `MainWindow.xaml.cs`；开发宿主 EXE 在空闲时由启动器按源码时间戳自动重编译。

## Qt 回退

```powershell
python main.py --host qt
python main.py --host qt --read-only
```

Qt WebEngine 源码与 `--host qt` 路径保留，本迁移不删除。

## 相关测试（最小入口）

```powershell
tools/run_tests.ps1 tests/test_webview2_default_switch.py tests/test_webview2_dev_entry.py
```
