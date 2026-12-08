# OAuth 客户端 JSON 导入验收

**总状态为 PARTIAL。正式 WPF + WebView2 真选文件仍未验证。**

| Gate | Result | 证据 |
| --- | --- | --- |
| ROOT CAUSE | CONFIRMED | 修复前合成样本已落盘，旧 RPC 只有已入队响应，页面没有终态。用户那次原生返回未取证 |
| NATIVE FILE PICKER RETURN | NOT VERIFIED | 当前正式宿主在打开文件选择器之前就停止启动 |
| WPF / BRIDGE IPC | FAIL / NOT VERIFIED | 正式 WPF 启动握手 Windows 错误 5。真实 Python Named Pipe 对宿主响应替身的命令与路径回传通过 |
| JSON VALIDATION | PASS | Desktop 通过，Web、损坏、丢失和只读错误区分 |
| CONFIG PERSISTENCE | PASS | 真实 Windows DPAPI 加密和原子写入，失败及相同客户端重导入保留原字节 |
| UI SUCCESS FEEDBACK | PASS（Qt） | 实际 Qt 页面经文件选择器响应替身触发导入。提交前等待，提交后显示成功和尚未授权 |
| CANCEL / ERROR FEEDBACK | PASS（Qt / Bridge） | 用户取消、格式错误、宿主返回错误和空路径分开处理。取消或失败后按钮恢复 |
| RUNTIME RESTART | PASS（Python Runtime） | 实际关闭并重启 Python 子进程，同一隔离根仍读回客户端配置 |
| QT REGRESSION | PASS | 云端专项、原云端业务与实际 Qt 页面共 21 项通过 |
| REAL WEBVIEW2 E2E | NOT VERIFIED | 脱离 stub 的正式 OAuth 场景在 `CreateFile named pipe failed` 错误 5 阶段退出 |
| REAL GOOGLE AUTH | USER PENDING | 合成导入不打开浏览器。真实用户首次授权与 Drive 验收独立进行 |
| PRODUCTION SAFETY | PASS | 业务验证使用 `_tmp` 中的合成文件和独立 SQLite。无生产 Mod、游戏目录、部署 manifest 或 steamX 凭证写入 |

## 复核入口

隔离 Qt 测试和协议帧测试共 21 项通过。实际 Python Named Pipe Runtime 测试另有 1 项通过。静态模态隔离和 Nexus 离线注册共 4 项通过，两个正式 WebView2 模态运行检查均在握手处失败。

```powershell
tools/run_tests.ps1 tests/test_oauth_json_import.py tests/test_cloud_backup.py tests/test_cloud_backup_ui.py
tools/run_tests.ps1 tests/test_oauth_json_import_ipc.py
tools/run_tests.ps1 tests/test_dialog_display_isolation_static.py tests/test_modal_isolation_webview2.py tests/test_offline_registration_contract.py
```

正式探测保留在 `_tmp/agent_runs/oauth-json-import`。`baseline/evidence` 和 `formal/evidence` 提供前后两次启动证据。`python-stderr.log` 记录 Python 的错误 5。`probe.json` 记录宿主阶段为 `startup` 且 `ok=false`。正式启动命令可在宿主关闭后返回 0，验收以探测文件中的终态及原生返回记录为准。本轮沿用原 Named Pipe ACL 和沙箱。

在能启动正式宿主的 Windows 会话使用以下探测。第一条会打开真实 WPF 文件选择器，手动选择 `_tmp/agent_runs/oauth-json-import/contract-baseline/desktop-fixture.json`。第二条使用同一隔离库重启并检查已配置状态。真实账号配置请在日常应用中手动导入，后续另行完成浏览器授权。

```powershell
$run = (Resolve-Path .\_tmp\agent_runs\oauth-json-import).Path
$env:SMM_WEBVIEW2_HOST_DIR = "$run\host"
python main.py --host webview2 --isolated-root "$run\fixed\lib" --writable --evidence "$run\manual-import" --user-data "$run\manual-view" --probe --scenario oauth-json-import
python main.py --host webview2 --isolated-root "$run\fixed\lib" --writable --evidence "$run\manual-restart" --user-data "$run\manual-view" --probe --scenario oauth-json-restart
```

