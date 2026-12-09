# SMM 云端正式资产架构验收报告

**交付状态 `PARTIAL`。真实 Google Drive 端到端验收 `BLOCKED`。**

正式 WPF + WebView2 通过 `python main.py` 的隔离入口启动。Anno 1800 测试 Mod 的原托管目录已物理删除。宿主从 SQLite 显示该 Mod，识别工作区的未上传修改，使用已做 SHA-256 校验的归档缓存完成部署，随后按独立持久化的部署 Manifest 撤出。验收使用隔离样本和 Drive 协议替身生成的缓存。真实 Drive 上传、下载、远端对象及真实 Mod 批量业务的验收仍缺失。

## 资产架构与兼容性

| 范围 | 本轮实现及验证 |
|---|---|
| 资产权威 | 新增 `CurrentAssets` 和 `CurrentRepository`。SQLite `cloud_current_assets` 按 Mod UUID 保存当前资产引用、帐户和命名空间、SHA-256、大小、Manifest ID、同步状态及待提交事务。Drive 正式清单和物料使用独立的 Current Asset 目录。 |
| 上传、提交与恢复 | 复用 ZIP64 和 Drive 续传。验证对象 SHA-256，发布或替换当前 `mod.json`，读回后再提交 SQLite。旧对象在本地提交后清理。隔离测试验证云端响应丢失、SQLite 提交失败和重启恢复，旧正式对象及外部原文件在提交前仍可读取。 |
| 迁移 | 现有资产通过单 Mod 和当前游戏入口进入逐项迁移。可复用同一 Mod 路径下摘要完全一致的已验证 Drive 对象。本地清理仅接受能证明归属且与归档成员通过逐项摘要复核的文件。摘要不符时保留源文件。已有 Steam Junction 仍指向托管本体时保留该本体。生产迁移未执行。 |
| 列表与元数据 | 已发布 Mod 按 SQLite 快速读取名称、业务文件索引和状态。本地覆盖封面可独立缓存，资源缺失时可使用已缓存的封面。名称、备注、封面和文件条目更新进入元数据同步，隔离测试证明名称、备注或封面更新没有重传主体归档。离线页面打开可以使用已有的本地归档缓存。 |
| 手动更新 | 原「打开资产目录」入口对已发布资产打开工作区。文件监控与增量扫描识别变化，提交前完整复核独立快照。隔离测试验证新增、删除、提交、旧对象替换和上传失败保留编辑文件。Windows 宿主实际观察到 `UPDATE_PENDING`。 |
| 原始 ZIP | 文件选择和 WebView2 卡片拖放将目标锁定为 Mod UUID。传输原始 bytes，上传阶段保持 ZIP 内容透明。隔离测试禁用 ZIP 读取后仍完成替换，验证了外部输入保留。正式宿主拖放至真实 Drive 的链路尚未验收。 |
| Steam Workshop | 接入同步完成后的内容指纹比较并提供确认上传路径。协议环境验证内容相同不重复上传、变化标记待上传，以及发布期间保留 Steam 输入目录。真实 Steam 客户端、原生 Junction 与 Drive 的组合尚未验收。 |
| 部署、撤出和缓存 | 将已发布资产的来源解析接入现有 `ModDeployer`。下载缓存核对大小和 SHA-256，使用临时目录恢复。部署所有权 Manifest 独立保存，撤出可在清除部署暂存后运行。Anno 1800 的部署和撤出已在 WPF + WebView2 验证。Cyberpunk 2077 和 Stellar Blade 的原路径策略通过现有定向回归，尚缺云端来源端到端实测。 |
| 历史与当前恢复 | 新业务向用户提供当前资产恢复。已迁移的 Mod 在旧批次中标记为当前资产管辖，旧版版本入口受限。替换后的上一份当前正式对象在验证和提交后清理。全量历史归档和旧批次引用的物理清理未完成。 |

## 真实环境阻塞与仍待闭环

- 使用项目虚拟环境和既有隔离环境的 DPAPI 授权副本尝试真实 Drive。连接在帐户查询 `about` 处失败。独立请求复现 `ProxyError`，因此没有生成可作为验收证据的真实 Drive 对象。
- 整库迁移、真实 Anno 多 Mod 样本、真实文件拖放和真实 Steam 同步缺少完整的在线闭环。旧版官方元数据刷新、写入离线页面以及特殊游戏投影仍有依赖本地目录或外部工具的入口，不能将全业务解耦标为通过。历史 Drive 对象的全量退役同样尚未完成。
- canonical Qt 封面探针已显式选择 Qt 只读宿主。1728×900 与 1280×800 两次探针均被应用实例锁挡住，未得到实际 DPR 或图像测量。另有 Qt WebEngine 自动化在初始化时以 `0x80000003` 退出，未修改基线可复现。视觉状态保留 `NOT VERIFIED` 与 `USER VISUAL REVIEW PENDING`。
- 必跑回归存在两项 WH3 布局断言失败。Anno 旧路径测试另有一项未选中旧条目用例失败。三项均在未经本轮修改的 `HEAD 04018e8` 副本复现，整体门禁仍未通过。

## 验收索引

| 证据 | 结果 |
|---|---|
| `current-assets-final.log` | 7 项通过。覆盖物理删除后读取、迁移与清理、封面、ZIP 直传、事务恢复、部署和 Workshop 内容指纹。 |
| `cloud-final-tests.log` | 122 项通过，2 项跳过。包含已有 ZIP64、Drive 协议、云端 UI、注册、Cyberpunk 2077 和 Stellar Blade 定向测试。 |
| `required-final-gates.log` | 147 项通过，1 项跳过，2 项 WH3 布局失败。WebView2 弹窗静态和运行时门禁通过。 |
| `lifecycle-offline-final.log` | 16 项通过，覆盖封面所有权、可见子控件、成功交互和 Nexus 离线注册。 |
| `baseline-gate.log` 和 `baseline-qt-webengine.log` | 记录未改动基线的 WH3、Anno 断言失败和 Qt WebEngine 初始化崩溃。 |
| `asset-integrity-evidence.json` | WPF 验收前后源路径均不存在。SQLite 最终为 `not_deployed`。包含协议替身的对象 ID、Manifest ID、大小及一致的 SHA-256。 |
| `webview2-final/probe.json` 和 `webview2-final/scenes/` | 正式宿主验证、资产列表、工作区更新提示和部署截图。 |
| `final-working-tree.patch` | 从当前 Git HEAD 导出的工作树差异，包含测试开始时已有的未提交改动及本轮新增文件。 |

证据目录为 `_tmp/agent_runs/cloud-first`。本轮未执行生产迁移、未删除生产资产，也未提交或推送 Git。
