# SMM WebView2 候选版 — 安装与人工验收

正式入口仍是 `python main.py`。本包不能替换正式 Qt 版。

## 产物位置（构建后）

- 安装包：`_tmp/agent_runs/webview2_p3/installer/SMM-WebView2-Candidate-Setup.exe`
- 免安装目录：`_tmp/agent_runs/webview2_p3/payload/SmmDesktop.exe`
- Python 后端：同目录 `SmmRuntime.exe`

构建：`powershell -File desktop/packaging/build_release.ps1`

P4 系统回归证据：`_tmp/agent_runs/webview2_p4/`。P0 白屏修复证据：`_tmp/agent_runs/webview2_p0/`。最新安装包：`_tmp/agent_runs/webview2_p0/installer/SMM-WebView2-Candidate-Setup.exe`（0.3.1）。

## 数据位置（不迁移）

| 类别 | 权威位置 | 候选版行为 |
|---|---|---|
| SQLite | `QSettings SteamModManager/WorkshopLibrary` 的 `paths/application_dir` 下 `data/mod_manager.db` | 沿用；没有现有库则拒绝创建 |
| 用户设置 | 同一 QSettings | 沿用 |
| Mod 资产 | `paths/target_dir` 或 `<application_dir>/mod` | 不改路径 |
| 部署 manifest / 备份 | 现有 `data/deploy_backup` 与 Mod 目录 sidecar | 不改 |
| 封面 / Asset Store | `data/` 既有树 | 不改 |
| 自定义功能归档记录 | `data/custom_features/mod_archive_records.db` | 不改 |
| 游戏目录 | 用户已保存的游戏路径 | 不改 |
| WebView2 配置 | `%LocalAppData%\SteamModManager\SmmDesktop\EBWebView` | 新建，可删 |
| 宿主/后端日志 | `%LocalAppData%\SteamModManager\SmmDesktop\logs` 或隔离根 | 可删 |

安装目录（默认 `%LocalAppData%\Programs\SMM-WebView2-Candidate`）只含程序文件。卸载不删上表业务数据。

开始菜单快捷方式无参数，默认只读预览。不要与 Qt 正式版同时写同一 SQLite。

隔离测试：`SmmDesktop.exe --isolated-root <dir> --writable`

生产写入（仅候选、未授权切换）：`SmmDesktop.exe --allow-production`

## 回退

继续使用仓库里的 `python main.py` 或既有 Qt `SMM.exe`。不要卸载候选版来“修复”正式版。候选开始菜单名是 **SMM 候选版 (WebView2)**。

## 人工验收清单

在真实桌面打开候选版（不要只看无人值守截图）。每项记 PASS / FAIL / NOT TESTED。

1. 开始菜单无参数打开：标题含「只读」，已有资产库出现；无额外 Python 控制台。生产写入不会自动打开。
2. 资产库列表出现；关闭后再开，选择仍在。写入须另行 `--allow-production`，且不可与 Qt 正式版同时写。
3. 文件选择 / 目录选择对话框：确认、取消、初始目录记忆。
4. 资源管理器打开（打开文件夹）。
5. 页面拖放（部署列表 / 合集，若本页支持）。
6. Ctrl / Esc 等页面快捷键。
7. 最大化、还原、连续改窗口大小。
8. 大量滚动卡片；Inspector 来回切换。
9. 本机实际 DPI：100% / 125% / 150%（没有的档位记 NOT TESTED）。
10. 多显示器拖动（没有则 NOT TESTED）。
11. 有无撕扯、控件变形、闪烁。
12. 小规模部署 / 撤出 / 自定义压缩（工具可用时）。

动态稳定性以你实际看到的为准。Agent 不得代填 PASS。
