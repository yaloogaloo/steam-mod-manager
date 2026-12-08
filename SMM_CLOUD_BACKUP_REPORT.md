# SMM 0.3.2 云端备份候选报告

交付状态为 **PARTIAL**。隔离业务及 Qt WebEngine 页面已验证。真实 Google OAuth、Google Drive API 和当前环境下的默认 WebView2 启动仍有验收缺口。

## 源码复用与修改边界

| steamX v0.7.1 实际源码 | SMM 处理 |
| --- | --- |
| `resourcemgr/cloud_auth.py` | 移植原回环监听、PKCE、state、客户端端点校验和 DPAPI。将保存位置、应用标识和解除关联行为适配 SMM |
| `resourcemgr/google_drive.py` | 移植 Drive v3、分块、偏移查询、有限重试和流式校验。增加按父目录批量查询及 SMM 标记 |
| `cloud_backup.py` 的 `open_drive` | 保留 Google Auth `AuthorizedSession`、刷新时限和刷新后的安全持久化 |
| `cloud_backup.py` 的 `Queue` 与上传流程 | 延用 SQLite、预留 Drive ID、上传会话和状态回写。适配 SMM 文件关系、下载任务、范围预检、进度及后台暂停 |
| `cloud_page.py` 与 STAGE-011B | 沿用紧凑连接区、资产表优先及传输和策略分区。SMM 侧使用既有 Web UI 组件及 Bridge |
| steamX Lua / Manifest、核心组件、Ludusavi 与 PySide Widget | 属于 steamX 业务，没有引入 SMM |

阅读了本地 STAGE-010、STAGE-011、STAGE-011B 以及 `CLOUD_BACKUP_CONTRACT.md`。SMM 资产权威为真实 Mod 所属游戏、`mods.internal_id`、`mods.mod_files`、托管目录及 Sidecar。当前 CAS 承载封面和离线信息资产等内容，不是原始 Mod 资源库，云端去重以统一资产对象的摘要为准。仍使用现有 Mod 目录命名和内容状态求值。

修改范围为新增 `services/cloud_backup/`、云端 Bridge 适配、独立 Web 工作区、依赖与候选打包接入、隔离恢复入口、专项测试及本次合同。生产 schema、注册、来源解析、部署和撤出算法、卡片封面及 Inspector 业务逻辑无本专项改动。steamX 工程只读取证。

## 状态与反向验收

| 情况 | 实际处理 |
| --- | --- |
| 未连接、授权取消、到期 | 原有业务继续运行。云端页显示连接状态，授权可取消或重新连接 |
| 部分文件缺失 | 可提交已有文件，版本状态保持部分备份 |
| 重新备份或 Mod 改名 | 相同摘要复用远端文件，元数据产生对应恢复点 |
| HTTP 成功、本地提交失败 | 下次发现先验证已有对象及预留 ID，避免重复创建 |
| 上传失败或队列重启 | 本地归档事务独立。任务保留状态，续传由 Drive 确认偏移 |
| 恢复冲突、已部署资源、数据库恢复 | 拒绝静默覆盖。现有部署状态保留，快照输出至独立目录 |
| 本地删除、解除关联 | 云端历史仍在。SMM 不调用云端删除或共享项目授权撤销 |

## 本地证据与未关闭验收

- 云端专项、Qt 真渲染、静态对话框和 Nexus 离线注册共 20 项通过。专项验证使用真实 SQLite、原始字节、目录、DPAPI、本机回环监听及 Drive 协议替身。包含 Nexus 多文件、GitHub 两类文件、Steam 散装目录、Other 未关联游戏、共享对象、远端提交重入、摘要、防覆盖、隔离恢复和快照脱敏。
- 续传用 20 MiB 以上的文件验证从远端确认偏移恢复，发送块大小至多 4 MiB。3,500 个合成资产的枚举与分页结果约 0.03 至 0.05 秒。此数据集验证列表和分页开销，未代表大量真实 GB 级网络上传吞吐。
- Qt WebEngine 以 1280×720 和 1672×941 的逻辑尺寸、DPR 1.0 和 1.25 验证浅色、深色、长名称、操作列边界、任务进度和返回资产库。截图为隔离数据，保存在 `_tmp/agent_runs/smm-cloud/ui/`。
- 既有业务回归为 85 通过，1 项 Inspector 断言失败。同一断言在从未修改的 `HEAD` 导出的隔离基线复现。另有旧版启动路由测试在等待 .NET 构建时超时，该项未计入 85 项通过结果。
- WebView2 模态隔离的两个运行测试均停在启动阶段。Python 后端的 `CreateFile named pipe failed` 返回 Windows 错误 5，未到达页面，记为 **NOT VERIFIED**。在当前会话不能判定默认 `python main.py` 已通过完整运行验收。
- 真实 Google OAuth、Drive 上传下载、双应用同时联网，均为 **USER ACCEPTANCE PENDING**。程序中已提供应用内真实诊断。用户必须亲自完成首次浏览器授权，才能执行真实诊断。
- 候选构建在依赖预检处中止。当前 Python 缺少 `google-auth` 与 `google-auth-oauthlib`，PyPI 安装和官方 wheel 获取在本地代理路径超时。系统 PATH 上的 SDK 为 .NET 8，WebView2 项目要求 .NET 10。本轮未产出候选安装包或上传 GitHub。
- 数据库恢复支持隔离导出及预检。生产库切换、真实账户授权及多工作站并发创建远端目录未验收。

