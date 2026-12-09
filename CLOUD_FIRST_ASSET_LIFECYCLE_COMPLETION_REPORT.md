# SMM 统一 Mod 资产生命周期验收

**最终判定 `BLOCKED`。** 正式 WPF + WebView2 宿主完成了三个 Anno 1800 实样本的本地源目录物理删除、重启、浏览、编辑、部署和撤出。该次宿主测试的云端传输由协议替身承载。真实 Google Drive 授权请求在本机代理连接处超时，隔离云端的验收条件尚未满足。

## 资产生命周期与生产数据保护

```mermaid
flowchart TD
    A[下载到本地] --> B[注册并导入]
    B --> C[上传和远端 SHA-256 验证]
    C --> D[提交 mod.json 与 SQLite 当前引用]
    D --> E[逐 Mod 验证并清理托管源文件]
    D --> F[从当前资产准备编辑或部署文件]
    F --> C
```

- 常规注册和导入仍落到本地，用户可以继续使用同一组列表和操作入口。云端入库通过单项或游戏级迁移显式提交，未完成提交的 Mod 保留原有源文件。已有 UUID、游戏归属、部署归属和来源关系继续沿用。
- `CurrentAssets`、`CurrentRepository` 和 SQLite `cloud_current_assets` 负责当前引用、Manifest ID、账户绑定、资产 SHA-256 和字节数、同步时间与任务状态。列表直接读取 SQLite。文件索引保留原有选择和备注，旧记录的资源包路径在入库时转换为相对路径，旧版缺失的非 Steam 归档索引根据发布时的实际清单补齐。
- 上传摘要一致的远端当前对象经过身份、大小和内容验证后可复用。已索引 Mod 的更新先上传并验证新对象，再切换 `mod.json`、提交 SQLite，最后处理旧对象。已发现其他有效引用或身份无法证明的旧对象保留。云端发布意图与本地清理待办分别落盘，恢复时可以接着提交或清理。
- 清理之前再次读取当前远端 Manifest、校验对象并证明源目录归属，核对待删除文件的 SHA-256 和变更戳。本地发现额外文件或内容被修改时，保留托管内容。仍为 Steam 工坊活动 Junction 提供内容的目录也受保护。当前实现按文件清理经过验证的托管内容，必要的 `.info` 可保留，宿主验收另外物理删除了整个隔离源目录。
- 测试使用 `_tmp/agent_runs/cf3` 中的独立数据库和游戏目标，生产 Anno 数据仅用 SQLite 只读连接计数并读取三份样本。未执行生产迁移，未写入生产 Drive，未 Git commit 或 push。

## 业务改动与验收范围

| 功能 | 实现与已取得证据 |
| --- | --- |
| 列表、详情、文件系统 | 已提交资产从 SQLite 索引和缓存显示。已脱离源目录的官方刷新、Nexus 离线附件与网页离线保存走独立元数据工作区。WPF 实样本显示了三条记录和对应的资源包索引。 |
| 名称、备注和封面 | 名称和备注可以在源目录不存在时写入 SQLite。封面走独立资源及缓存。协议测试核对已提交的主体对象未重传，以及元数据失败或重启后的待同步状态。WPF 实样本核对了名称和备注落库，真实 Drive 封面的独立上传仍待验收。 |
| 手动编辑工作区 | 编辑副本与已提交资产分离，结合文件事件、增量指纹及重启或提交前最终核对。上传时冻结快照，失败保留用户内容。WPF 截图和重启检查确认源目录删除后仍能检测已存在的未上传改动。成功上传与失败恢复证据来自协议测试。 |
| ZIP 替换 | 保留已有资产上的替换入口，通过宿主取得目标卡片和本地 ZIP 文件。上传直接处理 ZIP 原始字节，解包校验推迟到实际使用。协议测试覆盖原始字节、指针切换、中断恢复与失败保护。真实 Windows 原生拖放接续真实 Drive 成功替换仍待验证。 |
| Steam 同步 | 保留既有 Steam 下载与同步路径，已入库 Mod 按实际文件内容计算指纹。协议测试覆盖同内容跳过和变化待上传。真实 Steam 在线更新及后续 Drive 上传未完成验收。 |
| 部署、缓存和撤出 | 通过当前资产生成临时部署源，校验 SHA-256，复用已验证缓存，并复用原 `ModDeployer` 与游戏路径规则。WPF 三个 Anno 实样本逐个部署和撤出。Cyberpunk 2077 与 Stellar Blade 的规则回归由自动化覆盖，真实宿主的批量部署及这两款游戏和 Steam 实样本的云端部署验收仍缺证据。 |
| 副本隔离与撤出校验 | 缩短 Windows 部署暂存路径，隔离环境的 Anno 蓝图目标定向到测试根。部署事务将归档成员的部署目标哈希写入部署 Manifest，撤出使用成员哈希。回归验证正常撤出可用，外部修改后仍拒绝删除文件。 |
| 历史与恢复 | 已提交资产走当前版本恢复入口。旧批次保留执行记录，当前资产和有效历史引用受到保护。旧版显式覆盖恢复先下载校验再替换。尚无真实 Drive 全库旧归档审计及退役结果。 |
| SQLite 和安全凭据 | 对 `cloud_current_assets` 增加 `release_pending`，保留现有当前引用和任务日志。导出的数据库副本保留已提交索引，去除传输会话、临时任务和路径。应用沿用 OAuth、DPAPI 和 TLS 校验，Drive 请求与 OAuth 使用 SMM 的显式代理设置。 |

## 删除源目录后的 Windows 宿主证据

项目的 Python 入口使用 `python -B main.py --isolated-root <测试根> --writable --evidence <证据根> --user-data <测试配置根> --probe --scenario cloud-current-local`。该模式启动正式 WPF + WebView2 宿主。三个样本的归档字节来自 Anno 1800 的实际文件。发布前有本地源，测试完成后再次检查三个源目录均不存在，三个部署状态均为 `not_deployed`，隔离游戏目标目录剩余文件数为 0。

| AppID 916440 实样本 | 归档字节 | Manifest、SQLite 与缓存一致的 SHA-256 | 宿主文件索引 |
| --- | ---: | --- | ---: |
| Other 目录型蓝图 | 2,211,018 | `29375a6df33f778cfe59a794977b35026088339f4c1e47bcefc4e94bde1ced8e` | 2 |
| Mod.io 单 ZIP | 1,586 | `50ffc21b1141db919b70c2a10de470579ab2dba4342befc3532b028eb22de481` | 1 |
| Nexus 多资源包 | 100,903 | `3d8517f5d9c97a642727db80e687cb74366543e250739bd88be03cb385d9f384` | 2 |

生产库只读查询得到 Anno 1800 共 106 条登记记录。实际执行了三个样本的物理删除测试。106 项全量云端入库与删除后的宿主验收未执行。

- [源目录物理删除、SHA-256 对照、替身对象与部署后核对](_tmp/agent_runs/cloud-first/unified-lifecycle/source-deletion-post-restart.json) · [只读计数](_tmp/agent_runs/cloud-first/unified-lifecycle/production-read-only-count.json)
- [宿主探针结果](_tmp/agent_runs/cloud-first/unified-lifecycle/wpf-real-samples-rerun/probe.json) · [正式宿主部署和撤出日志](_tmp/agent_runs/cloud-first/unified-lifecycle/wpf-real-samples-rerun/python-backend.log)
- [Mod 列表截图](_tmp/agent_runs/cloud-first/unified-lifecycle/wpf-real-samples-rerun/scenes/library.png) · [部署截图](_tmp/agent_runs/cloud-first/unified-lifecycle/wpf-real-samples-rerun/scenes/cloud-current-deployed.png) · [检测更新截图](_tmp/agent_runs/cloud-first/unified-lifecycle/wpf-real-samples-rerun/scenes/cloud-current-update-detected.png)

## 回归、真实网络与未关闭事项

| 检查 | 结果 |
| --- | --- |
| 当前资产最终测试 | 11 通过，覆盖发布和远端确认后的重启恢复、SQLite 提交失败、托管源文件变更或出现额外文件、缓存损坏、封面独立同步、Steam 内容指纹和旧对象引用保护。 |
| 最终受影响业务集成 | 258 通过、2 跳过、3 失败。三项失败在未修改的 `04018e8` 基线上均可复现，分别为 WH3 排序视图尺寸、WH3 筛选行高度和 Anno 目录型 Mod 残留未选项。WebView2 对话框静态与运行时隔离通过。 |
| 元数据、Nexus 离线注册、封面归属与 UI 生命周期 | 67 通过，其中包含早期版本的 9 条当前资产测试，与最终测试有重叠。 |
| Qt 封面视觉 | 两个视口的规范只读探针均受现有 SMM 实例锁阻塞。封面测试套件在 Qt WebEngine 初始化处中止，原始基线也出现 `0x80000003`。实际 DPR、截图视觉检查与用户视觉确认均待验证。 |
| 真实 Google Drive | 现有隔离 OAuth 凭据可用 DPAPI 解密。Python 的 HTTPS 代理和 SMM 的 Windows 自动代理指向 `127.0.0.1:12450`，运行环境对该地址的 TCP 连接超时。已认证 `about` 调用在刷新凭据时止于代理连接，尚未取得 Google API 响应。真实对象 ID、Google 返回的 SHA-256 与真实隔离命名空间内的远端变更日志均无证据。 |
| 仍需真实服务验收 | 多 Mod 上传、校验及物理删除，ZIP 原生拖放上传，Steam 在线更新，封面及元数据远端对照，旧对象退役，以及断网、配额、OAuth 失效等真实故障。协议及已完成的宿主数据用于证明对应的局部行为。 |

- [最终受影响业务测试](_tmp/agent_runs/cloud-first/unified-lifecycle/final-affected-suite.log) · [当前资产最终测试](_tmp/agent_runs/cloud-first/unified-lifecycle/final-current-assets.log) · [元数据与离线注册回归](_tmp/agent_runs/cloud-first/unified-lifecycle/lifecycle-gates.log) · [原始基线复现](_tmp/agent_runs/cloud-first/baseline-gate.log)
- [真实代理诊断](_tmp/agent_runs/cloud-first/unified-lifecycle/network-diagnostic.log) · [本轮真实 Drive 重试](_tmp/agent_runs/cloud-first/unified-lifecycle/real-drive-retry.log) · [Qt 1280×800](_tmp/agent_runs/cloud-first/unified-lifecycle/qt-cover-1280.log) · [Qt 1728×900](_tmp/agent_runs/cloud-first/unified-lifecycle/qt-cover-1728.log)

## 工作树与交付

本轮沿用 Git HEAD `04018e8` 和任务开始时的未提交实现。续开发文件以开始前工作树校验和逐文件比对得出。完整 Git Diff 从 `04018e8` 到当前工作树，包含任务开始前已有的改动与未跟踪实现。

- [本轮实际修改文件清单](_tmp/agent_runs/cloud-first/unified-lifecycle/modified-files.json) · [最终工作树 Git Diff](_tmp/agent_runs/cloud-first/unified-lifecycle/unified-working-tree.patch)
