# 目标

从零构建全能通用、纯 Python 单栈、MIT 合规的学术文献发现、多渠道下载与 RAG 归档引擎 `PaperPipe-V2`（远端 `git@github.com:Elixk/PaperPipe-V2.git`）：合法吸收融合本地 MIT 参考项目（`PaperSearch-v0.6.1/school`、`PaperSearch-v0.6.1/src`、`scansci-pdf-v1.21.0`、`paper-feed-d1109`、`academic-search-d1109`）的全套出版商、联邦认证、OA 竞速、中文库与 WebVPN 适配代码，**全面补齐广西大学 CARSI 及正式订阅的全部外文与中文学术服务缺口**，并拓展引文滚雪球、期刊分区筛选、分级高保真解析与下游知识库双向同步，同时保持与 `PaperPipe-V1` 100% 兼容的四件套归档、REST API 与 MCP 契约。

科研工作台接受一篇已知论文，也接受一句尚未形成检索式的研究需求。AI 拆解后者，PaperPipe 核验顶刊顶会依据、收集文献并自动获取全文。用户能继续浏览，只有确需确认或登录时才介入。

# 范围

## 目录结构

### 新建

- `pyproject.toml` — 纯 Python 3.11+ 项目定义（`uv`、`httpx`、`patchright`、`pymupdf`、`pymupdf4llm`、`beautifulsoup4`、`feedparser`、`fastapi`、`uvicorn`、`pydantic`、`mcp`、`pytest`），零 Node 运行时依赖。
- `THIRD_PARTY_NOTICES.md` — 完整保留 5 个 MIT 参考项目版权与移植来源清单，明确声明零混入 `papersearch@0.8.1/school`（`AGPL-3.0-only`）。
- `paperpipe/core/` — 统一配置（含 CARSI 时间窗与只读代理/国内 `NO_PROXY`）、论文数据模型与规范化去重、SQLite + FTS5 全文索引账本、任务调度器。
- `paperpipe/discovery/` — 纯 Python 多源发现插件：
  - `international/` — 移植整合 20+ 国际检索源（OpenAlex、arXiv、Crossref、Semantic Scholar、PubMed、EuropePMC、PMC、bioRxiv/medRxiv、CORE、OpenAIRE、DBLP、ACM、IEEE、ScienceDirect、Scopus、Springer、WoS、Unpaywall、OpenReview、USENIX、IACR、Google Scholar）。
  - `domestic_cn/` — 中文库检索器（CNKI、万方、维普、超星发现/百链、台湾学术文献库 Airiti、人大复印报刊资料、皮书数据库）。
  - `rss.py` — 吸收 `paper-feed` 的期刊 RSS 追踪、`AND/OR/NOT` 布尔过滤与每日摘要。
  - `snowball.py` — 引文滚雪球（正向施引 + 反向参考文献递归挖掘）。
  - `metrics.py` — 期刊指标与学科路由（EasyScholar / JCR / 中科院分区 / `academic-search` 学科 Profile）。
  - 自然语言发现模块 — 复用配置的模型生成结构化检索计划，使用限定来源、可核验的学科等级依据与现有检索接口执行计划。
  - `wos_carsi.py` — 基于 CARSI 浏览器会话的 Web of Science 检索、题录与引文/JCR 导出。
- `paperpipe/screening/` — 规则预过滤（年份/分区/IF/语言/黑名单）与 OpenAI 兼容 LLM 批量相关性打分及结构化元数据抽取。
- `paperpipe/auth/` — 统一机构认证中心：
  - `browser_pool.py` — 基于 `patchright + 本机 Chrome` 的持久化浏览器管理，实现 **CARSI 与 WebVPN 物理隔离双 Profile + 互斥通道锁**。
  - `federations/` — 吸收 7 大全球学术联盟 JSON（`carsi`、`openathens`、`gakunin`、`hkaf`、`kafe`、`sgaf`、`sifulan`）与高校 IdP 目录（含广西大学 `idp.gxu.edu.cn`）。
  - `carsi_broker.py` — CARSI 统一门户（`ds.carsi.edu.cn`）与单库签入、Cookie 持久化、健康度探活与服务时间窗守卫（默认 `07:00–23:00`）。
  - `webvpn.py` & `data/webvpn.json` — 吸收 145+ 高校 WebVPN 并**新增内置广西大学 `vpn.gxu.edu.cn`（支持人工短信 2FA 一次签入后复用会话）**。
  - `ezproxy.py` — 海外高校 EZProxy 适配。
- `paperpipe/download/` — 五层全能下载引擎：
  - `router.py` — 统一降级编排（`oa_url` 直下 → 合法 OA 竞速 → CARSI 国际/中文出版商 → WebVPN/EZProxy → 泛型站点兜底）+ 终稿去重 + 无权限期刊记忆表。
  - `oa/` — 吸收 `scansci-pdf` 20+ 合法 OA 竞速引擎（默认锁死 `legal_only` 零 Tor）。
  - `publishers/` — 吸收 `PaperSearch-v0.6.1/school` 声明式 JSON Schema、34 个原有国际内置出版商与泛型 `SiteProfile` 动态引擎，**并新增补齐广西大学全部外文缺口（共 45+ 内置国际出版商）**：`ProQuest PQDT`、`Emerald`、`EBSCOhost`、`Cambridge Core (CUP)`、`ASM`、`ASME`、`ICE Virtual Library`、`JSTOR`、`INFORMS`、`Global Science Press`、`SciEngine` 与单刊直通规则（如 `Sugar Industry Abstracts`）。
  - `domestic_cn/` — 加固 **CNKI（`CARSI ↔ WebVPN ↔ 个人漫游` 三通道自动容错）**、万方、维普（修复 TLS 兼容）；**新增补齐广西大学中文 CARSI 学术库**：`超星发现/百链/读秀`、`台湾学术文献库 Airiti`、`人大复印报刊资料`、`皮书数据库`、`中经网系列`；并新增**国内核心期刊通用采编系统直采模板引擎**（玛格泰克/勤云/仁和汇智 + `chndoi.org` + `SciEngine`）。
- `paperpipe/parsing/` — 分级高保真解析（本地 `pymupdf4llm` + 可选远程 GPU 节点 Docling/DeepDoc 路由 + 补充材料 SI 下载）。
- `paperpipe/archive/` — 100% 兼容 V1 四件套归档（`paper.pdf`、`paper.md`、`metadata.json`、`citation.bib`）+ BibTeX/RIS/CSL-JSON/Zotero 导出 + SHA-256 校验。
- `paperpipe/sinks/` — 插件式下游同步（RAGFlow Dataset API、`CropCanon` Sync、本地导出、Webhook，支持记录远程 `document_id` 与状态追踪）。
- `paperpipe/ops/` — 守护进程定时调度器、CARSI/WebVPN 会话健康巡检、2FA/掉线告警（Webhook/飞书/企微/邮件）与渠道成功率统计。
- `paperpipe/interfaces/` — `paperpipe` CLI、FastAPI REST API、兼容 `mcp 2.x/1.x` 的 MCP Server、升级版 Web 控制台（含 50+ 出版商与 CARSI 健康矩阵面板、人工复核与 2FA 接管队列）。
- `tests/` — 离线单测、V1 契约兼容测试、全部新增出版商 HTML/DOM Fixture 测试与 `-m live` 实机验收测试集。

### 修改

- `README.md` — 随 M1–M4 推进同步更新安装方式、支持出版商矩阵与真机实测通过表。
- `paperpipe/core/`、`paperpipe/pipeline.py` 和 `paperpipe/ops/` — 持久化新增工作台任务的阶段与结果，处理暂停、恢复、候选确认、认证复核和可调度重试；保持旧接口响应语义。
- `paperpipe/interfaces/api.py` 与 `paperpipe/interfaces/web/` — 增加工作台接口与等价于已确认效果图的导航、文献详情、发现、待处理、订阅和诊断；统一状态文案和动效。
- `tests/` — 补充任务接口、期刊/会议证据、状态恢复、登录后的续跑以及宽窄屏与减少动态效果的验收记录。交付报告引用已运行的检查。

### 删除

无

### 明确不建

- 不引入任何 Node.js 运行时或外置 `PaperSearch`/`scansci-pdf` CLI 子进程调用 — V2 为纯 Python 自主维护单栈引擎。
- 不纳入非论文类学习考试/题库/思政平台（如新东方学习库、起点考研、银符题库、课程思政、可知电子书） — 聚焦期刊论文、会议论文、硕博学位论文、标准与研究报告。
- 不内嵌或默认启用任何灰色/Tor 绕过通道 — 默认坚持合法 OA、机构 CARSI/WebVPN/EZProxy 与开放期刊官方渠道。

# 非目标

- 不直接拷贝上游 `papersearch@0.8.1/school`（`AGPL-3.0-only`）的任何代码。
- 不修改 `../PaperPipe-V1/` 或 `../PaperPipe/` 内的任何代码与生产数据，也不占用 V1 默认生产服务端口。
- 不在未经用户明确确认前执行 `git push`。
- 不以内置聊天机器人代替工作台，不让模型执行任意工具调用或绕过认证；不把预印本、无等级证据的论文或只有题录的结果标成已验证的顶刊顶会全文。

# 验收示例

- A1（合规与骨架）：仓库 100% 纯 MIT 合规（具备 `LICENSE`、`THIRD_PARTY_NOTICES.md`，源码仅吸收自 MIT 参考快照，零 `0.8.1/school` AGPL 代码、零 Node 依赖、零硬编码敏感信息/私有 IP/用户名），且分 M1→M4 里程碑可独立验证。
- A2（M1 发现与 OA 全通）：不依赖任何外部 CLI，纯 Python 跑通 20+ 国际检索源、RSS 布尔过滤与 20+ 合法 OA 竞速引擎（`legal_only` 零 Tor、终稿去重），并将 `PaperSearch-v0.6.1/school` 原有 34 个国际出版商 Profile + 7 联盟 + 泛型 `SiteProfile` 完整移植且通过离线测试。
- A3（M1 契约兼容）：V2 产出的四件套目录（`paper.pdf`、`paper.md`、`metadata.json`、`citation.bib`）、核心 REST API 路由、以及 7 个基础 `paperpipe_*` MCP 工具与 V1 100% 向后兼容，可无缝读取 V1 历史文献库。
- A4（M2 广西大学外文 CARSI 缺口补齐）：完成全部 12 类新增外文适配器/Profile（`ProQuest PQDT`、`Emerald`、`EBSCOhost`、`Web of Science CARSI`、`Cambridge Core (CUP)`、`ASM`、`ASME`、`ICE`、`JSTOR`、`INFORMS`、`Global Science Press`、`SciEngine`），全部具备离线 Fixture 单测，且在目标运行机通过广西大学 CARSI 实测并输出逐库权限与实测状态矩阵（区分 `VERIFIED` 与 `no_entitlement`）。
- A5（M2/M3 认证隔离与时间窗）：实现 CARSI 服务时间窗守卫（默认 `07:00–23:00`）以及 CARSI 与 WebVPN 物理隔离双 Profile 互斥锁；WebVPN 目录内置广西大学 `vpn.gxu.edu.cn` 并支持人工短信 2FA 会话复用，不干扰用户系统代理设置。
- A6（M3 广西大学中文 CARSI 全栈与直采）：重构 CNKI（实现 `CARSI ↔ WebVPN ↔ 个人漫游` 三路降级）、万方、维普，新增 `超星发现/百链/读秀`、`台湾学术文献库 Airiti`、`人大复印报刊资料`、`皮书数据库`、`中经网` 适配器以及中文期刊通用采编系统直采模板，通过离线 Fixture 单测及目标运行机中文全文下载与中文 Markdown 转换实测。
- A7（M4 高阶科研与 RAG 闭环）：上线引文滚雪球、EasyScholar/JCR 分区过滤、分级解析路由（本地 `pymupdf4llm` + 可选远程 GPU Docling/DeepDoc 接口）、多格式引文导出（BibTeX/RIS/CSL-JSON）及 RAGFlow/`CropCanon` 双向 Sink 适配（含远程 ID 追踪单测）。
- A8（M4 Web 工作台与可观测性）：工作台保留 50+ 出版商/CARSI 健康矩阵、主题订阅、筛选结果与 2FA 人工接管能力；诊断放在二级入口，真实浏览器核验各工作视图及控制台错误。

# 约束与不变量

- **MIT 许可证红线**：只允许引用与吸收 `../reference/papers_download/` 中的 MIT 版本（`PaperSearch-v0.6.1/school`、`PaperSearch-v0.6.1/src`、`scansci-pdf-v1.21.0`、`paper-feed-d1109`、`academic-search-d1109`）；严禁从 `papersearch@0.8.1/school`（`AGPL-3.0-only`）复制代码。
- **广西大学实测运行约束**：CARSI 服务时间窗为 `07:00–23:00`；CARSI 与 WebVPN 严禁在同一浏览器 Profile 并发运行；代理配置全程只读。
- **防开盒与安全**：零明文密钥、零真实姓名/OS 用户名、零私有域名/内网 IP 硬编码。
- **多 Agent 隔离**：在目标运行机开展实机验证时，使用独立数据目录、独立浏览器 Profile 与独立测试端口（如 `8766`），绝不抢占 V1 已运行的生产端口与浏览器 Profile。
- **权威调研依据**：完整订阅对账清单与缺口明细见父工作区 `../.trellis/research/paperpipe-gxu-carsi-and-mit-audit.md` 与架构决策 `../.agents/notes/proposed/architecture/2026-12-02-paperpipe-dual-track-v1-v2.md`。

# 关键决定

- 采用声明式 JSON Schema 驱动出版商 Profile 扩展，将 45+ 国际出版商与未知站点泛型兜底统一在同一驱动框架内，控制维护复杂度。
- 按 M1 → M2 → M3 → M4 四个可验证里程碑滚动施工，每个里程碑均需完成离线单测与目标运行机真机验证后再推进下一阶段。
- 自然语言发现以结构化任务计划驱动；AI 决定查什么和相关性排序，可信数据决定等级，PaperPipe 控制执行与状态。第一个合理范围可直接开跑；仅无法可靠判断时才请求确认。一次性发现不会自动创建长期订阅。

# 验收预期

- 每个里程碑完工均需通过 `pytest` 离线全套（含全部新增出版商 Fixture 测试与 V1 契约兼容测试）、全仓脱敏与 MIT 合规检查。
- M1/M2/M3/M4 关键实网路径需在目标运行机使用真实广西大学 CARSI / WebVPN 会话与隔离测试端口逐项验证，并如实区分 `VERIFIED`、`no_entitlement` 与外部节点受阻项。
- 新增工作台行为以完整目标规格的 R9–R11 情景验收。独立 GPT 审查逐项复核实现和证据；汇报分列实网、隔离浏览器、模拟服务和未验证的结果。
