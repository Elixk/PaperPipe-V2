# CropCanon agent 接手提示词：接收 mac2 每日采集的论文

你负责 `CropCanon/` 与 `linux5` 上新版 CropCanon 的接收、查重、入库、存储、检索验收和备份。另一位 agent 负责 `PaperPipe-V2/` 和 `mac2` 的检索、浏览器登录、下载、归档、定时发送与失败重试。请直接沿用这个分工，避免两端重复调度采集。我们最终要做到：每天自动发现的甘蔗论文在 CropCanon 可查、可追溯、可恢复；其他作物以后按知识库分别授权。

## 先核实环境与边界

1. 读 CropCanon 自己的 AGENTS.md、.trellis/spec/index.md、.trellis/research/2026-12-12-stage2-handover-codex.md、docs/comet/specs/cropcanon-ingestion-quarantine/spec.md 和 cropcanon-retrieval-verification/spec.md。检查本地分支、未提交改动及部署差异，保留其他 agent 的工作。按项目协作规则执行。查阅 PaperPipe-V2/docs/records/cropcanon-integration.md 仅用于核对发送契约；两端版本不同以现场证据为准，及时反馈差异。
2. 只操作新版隔离栈 `linux5:/data/cropcanon-v2/`（前端 19522，应用 19580，容器 cropcanon-stage-*）。不改旧版 CropCanon、RAGFlow、宿主代理、训练任务或 mac2 上的服务。新版组件不使用 linux5 双 4090；沿用既有嵌入及重排服务。禁止修改 PaperPipe 或另装一套采集器。不得输出、落库或提交真实用户路径、内网地址、密钥、签名链接和机构 Cookie。未经用户另行批准，不调用计费外部解析或模型服务。
3. 此提示词只划分任务，不授予写权限。先只读核实；写文件、建测试库、签发凭据、启动备份、实机联调等按用户授权范围执行；缺授权时一次说明具体路径、数据、影响和回滚方式并等待批准。不得以此提示词授权生产导入、数据清理、重建索引、改配置、重启、定时任务或推送。
4. 2026-12-12 18:01（北京时间）的只读快照供核对：8 库 1,439 条未删除文档，1,345 已完成，217 条 ParseRisk，94 条失败；114,822 条 2048 维向量。主库「甘蔗论文」1,256 条，1,170 已完成（其中 113 风险隔离），默认检索候选 1,057。完成的论文中 238 条缺 DOI，69 个 DOI 对应 147 个不同文件。请按现场只读结果重算，不能将这些数字用作固定验收值。不得把试运行库、政策专利或统计数据计入甘蔗论文库。

## 优先复用现有接口

核对 internal/router/routes_knowledge.go、internal/handler/knowledge.go、internal/application/service/knowledge_create.go、knowledge_util.go、internal/application/repository/knowledge.go、internal/types/knowledge.go 与实际部署版本。优先通过现有文件接口接入，无需实现旧模拟接口 /api/v1/documents/sync 或搭建新服务。

- 身份：目标知识库限定的 `X-API-Key`，最小能力 `ingest` 和 `retrieve`，不使用管理员令牌。只通过已验证的 HTTPS 或受保护隧道传输，不将密钥贴进对话或写入文档。给 PaperPipe agent 的只需安全端点获取方式、测试/正式 KB 标识的安全配置渠道、凭据引用名、大小限制及接收方就绪状态。确认测试密钥禁止跨库读写。
- 上传：`POST /api/v1/knowledge-bases/{kb_id}/knowledge/file`，multipart/form-data。file 为一份正文 PDF，fileName 为清理过的题名加短指纹和 .pdf 扩展名，channel=api，metadata 是 JSON 对象字符串，值全为字符串。标识字段为 paperpipe_canonical_id、paperpipe_sha256（PDF 字节的 SHA-256）、paperpipe_topic；可选 doi、title、authors（JSON 数组序列化字符串）、journal、year、published_date、language、discovery_source。保留来源元数据，不允许客户端控制 parse_risk、权限、处理结果或内置标签。核实生产端上传大小和解析策略。不得把同一论文的 Markdown、BibTeX 又各自建成文档。
- 成功受理：HTTP 200，success=true，data.id 和 data.knowledge_base_id。重复：HTTP 409、code=duplicate_file、data 为现有知识条目；核实返回正确库、文件 hash、文件大小与现有 id。当前 file_hash 为 MD5，不要当成 paperpipe_sha256。其他冲突不得伪装成功。检查重复上传是否改写 created_at，以及失败记录、并发重放是否会重复建档；在不改变普通用户上传语义的前提下给出最小修复及回归证据。
- 状态：`GET /api/v1/knowledge/{knowledge_id}`。返回 success、data.id、data.knowledge_base_id、data.parse_status、data.enable_status、data.metadata。pending / processing / finalizing 持续等待。completed 且 enabled 且没有风险标记只表示接收端处理完成；还要独立验证原件可读、切片与向量数量匹配、默认检索命中。parse_risk 或 quarantine_tag_id=parse_risk 计为隔离，禁止当正常检索成功；failed、cancelled、deleting、禁用和未知状态单列。不要让上传 HTTP 200 代替入库成功。
- 去重以租户和知识库为边界，接收端核对实际文件字节，不能只信调用方提交的 hash 或 DOI。相同内容只保留一个有效知识条目；同 DOI 不同内容比较题名、作者、年份及版本，冲突转人工复核，禁止误删。缺 DOI 仍可凭文件指纹入库。验收前核对旧库 p0_sha256、file_hash 与新元数据口径。

## 按顺序执行

1. **只读盘点与恢复准备。** 分库汇总上传、完成、失败、隔离、在途、实际可检索、切片与向量数；检查 MinIO 对象、PostgreSQL、Neo4j、统计表、应用配额、磁盘和最新备份。此前新版 backups 下只发现批量导入前的一份数据库备份，先查其他备份证据。正式接入前，经授权做一致性备份并在隔离环境试恢复，核对数据库、对象、图谱和必要配置。不得覆盖在线数据。
2. **隔离接收验收。** 经授权建专用临时「甘蔗论文接入验收」库，使用与目标主库一致的文档/向量配置，禁止以正式库试写。先独立验证接收协议，再与 PaperPipe agent 配对：mac2 发 3–5 份有权存储的公开正文，至少核验一篇中文或多语言元数据。模拟无效密钥、越权、超限、迟到回执、网络中断重试、同内容重复上传、同 DOI 不同文件、无 DOI、风险件和解析失败。失败场景使用隔离夹具，不停线上服务。重复和并发重放后新增有效文档数须为 0；新增正常正文至少各有一个可检索切片，并能追到原文。核对 2048 维向量、关键词与向量召回、风险默认排除和审计可见。实测未完成的项目明示“未验证”。
3. **存量修复另列。** 对 89 份疑似单页件、5 份解析失败、217 份风险件、1 份超限件重新分类；统计类单页先核对结构化表。需补正文的交给 PaperPipe，按题名、DOI、缺失原因给脱敏清单。不要为接入新文献而先批量改历史数据。甘蔗书籍与其他作物后续另排。
4. **交付。** 给用户一份简洁的实测报告：版本与时间、分库数据、上传/重复/解析/检索逐项证据、变更路径、备份恢复结果、失败与回滚方式。给 PaperPipe agent 回传脱敏的成功/重复/失败响应样例、目标库配置引用、有效权限、解析耗时和未解决的接口差异。隔离测试完按批准范围清理临时数据；正式切换另等用户确认。
