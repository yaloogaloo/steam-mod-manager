# OAuth 客户端 JSON 导入无反馈根因

**已确认导入完成反馈缺失。用户当次操作的原生文件返回结果仍未取证。**

修复前用合成 Desktop JSON 调用原 HostOps 适配与云端工作线程。原命令只返回 `{"started":true}`。随后从 DPAPI 文件实际解密读回客户端，确认配置已经写入。连接状态仍为 `disconnected`，工作区反馈为空。证据位于 `_tmp/agent_runs/oauth-json-import/baseline-contract.json`。

原工作区将「已入队」响应当作普通命令结束。JavaScript 清空操作提示，仅再次查询云端状态。工作线程在保存时没有向原请求回传导入成功结果。页面把连接状态直接翻译为「未连接」，即使 `client` 已为真，账号区域也缺少「已配置、尚未授权」的区分。旧实现将读取、解析和类型错误归并为一条格式提示。工作线程其他操作可重置共享消息，导入失败也缺少独立反馈。

## 调用链与证据

| 环节 | 源码入口 | 证据 |
| --- | --- | --- |
| 点击导入、等待响应 | `frontend/web/cloud_backup.js`，原 `cloudCommand` 第 13 行，现 `importCloudClient` 第 25 行 | 原 Promise 可被「已入队」响应完成，导入业务结果随后丢失 |
| WebView2 消息路由 | `frontend/web/app.js:74`、`frontend/web/qwebchannel_compat.js:26`、`desktop/webview2_host/MainWindow.xaml.cs:188` | 发送带请求 ID 的命令，宿主转发给 Python |
| Runtime 与 Bridge | `desktop/smm_runtime/__main__.py:167`、`frontend/web_bridge.py:246`、`frontend/cloud_backup.py:24` | 隔离 Python Runtime 命令测试收到原请求对应的导入终态 |
| WPF 原生文件选择 | `desktop/webview2_host/NativeDialogs.cs:95` 的 `PickFile`、`MainWindow.xaml.cs` 的 `ReadBackend` | 源码返回 `cancelled` 和字符串 `path` 并序列化成 `host_res`。当前环境未到达实际选择阶段 |
| Named Pipe 路径回传 | `desktop/smm_runtime/pipe_session.py:45` 的 `host_call`、第 105 行的 `IpcHostOps.pick_open_file` | 真实 Python Named Pipe 测试由宿主响应替身返回含中文的路径，Runtime 读入并保存该文件 |
| 校验、DPAPI 和状态 | `services/cloud_backup/cloud_auth.py:96`、第 120 行、`services/cloud_backup/controller.py:261` | DPAPI 实际加密保存。同一 Runtime 与重启后的 Runtime 均可读回客户端配置 |
| 返回页面 | `MainWindow.xaml.cs:540`、`frontend/web/app.js` 的 `bridge.response` 处理、`cloud_backup.js:123` | Qt 真渲染验证原请求结果驱动导入提示和「尚未授权」。正式 WebView2 回传待验 |

Qt 和 WPF 都通过同一个 Python `cloud_command` 入口导入。已确认的缺陷位于共用反馈链。源码审查未发现 WPF 选择路径采用另一套 OAuth 业务，当前证据不足以裁决用户当次是否另有原生文件选择器返回问题。WPF 使用当前用户的 pipe ACL 并通过 `Process.Start` 启动 Python，未申请提权。本环境未能取得用户当次两个进程的完整性级别，也未将启动错误归因于已确认的导入缺陷。

本机的 Google SDK 未安装。读取 JSON 和写入 DPAPI 没有 SDK 依赖，隔离导入实验仍成功。执行浏览器授权或启动 Drive 会话时才加载 SDK。

