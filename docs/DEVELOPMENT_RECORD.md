# PaperPipe-V2 完整开发演进与交付记录文档

> **文档日期**：`2026-12-15` ｜ **代码基线**：`main @ 0705289`（主实例已切换接入 CropCanon 并启用标题强过滤与无日上限节流策略）  
> **目标读众**：接手项目的研发、运维与科研团队成员  
> **配套手册**：[`docs/ops/OPERATIONS_AND_MAINTENANCE_MANUAL.md`](ops/OPERATIONS_AND_MAINTENANCE_MANUAL.md) · [`docs/ops/README.md`](ops/README.md) · [`docs/UPSTREAM_SYNC.md`](UPSTREAM_SYNC.md)

---

## 一、项目定位与总体架构演进

**PaperPipe-V2** 是面向高校科研场景（默认深度预置**广西大学** CARSI / WebVPN / 图书馆全类订阅资源）构建的**纯 Python 3.11+ 单栈、100% MIT 许可**全能学术文献引擎。它把此前分散在多个外置工具（`PaperSearch`、`scansci-pdf`、`instsci`、`academic-search`、`paper-feed`）与 `PaperPipe-V1` 编排层中的能力收敛为单一独立系统，覆盖**多源发现 → 合法 OA 竞速 → 国际/中文机构认证下载 → 分级高保真解析 → 四件套归档 → CropCanon/RAGFlow 增量同步**完整链路。

### 1.1 核心架构原则与合规边界

1. **纯 Python 单栈零外置 CLI**：不再依赖 Node.js 运行时或 `paper-search` / `paper-search-school` / `scansci-pdf` 等外置子进程，全部能力收口至 `paperpipe/` 包（`httpx`、`patchright`、`pymupdf4llm`、`fastapi`、`typer`、`mcp`、`cryptography`、`truststore`）。
2. **100% MIT 许可与合法渠道红线**：
   - 仅从已核验的 **MIT 快照**（`PaperSearch-v0.6.1`、`scansci-pdf-v1.21.0`、`instsci-v0.2.0`、`academic-search-d1109`）按 clean-room 方式吸收重构并登记在 [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)；
   - 内置 [`paperpipe/ops/upstream.py`](../paperpipe/ops/upstream.py) 与 `paperpipe upstream check` 许可证硬门禁，永久阻断强传染许可版本（如 `dr-dumpling/PaperSearch > v0.6.1`）；
   - 默认锁死 `legal_only=True`，严禁接入 Sci-Hub、LibGen、Tor 或自动绕过/代点 Cloudflare Turnstile 验证码。
3. **100% 向后兼容 `PaperPipe-V1`**：完整兼容四件套归档结构（`paper.pdf`、`paper.md`、`metadata.json`、`citation.bib`）、核心 REST API 与基础 `paperpipe_*` MCP 工具，并提供 `paperpipe import-v1` 无损只读导入历史 V1 文献库。
4. **认证隔离与代理只读红线**：CARSI 与 WebVPN 使用物理隔离双浏览器 Profile 与跨进程文件锁（`.auth_channel.lock`）；系统代理严格只读感知（`scutil --proxy` / 环境变量），绝不修改宿主机网络或代理软件配置。

### 1.2 从 V1 到 V2 的核心痛点与架构对照

| 维度 | `PaperPipe-V1`（外置引擎编排栈） | `PaperPipe-V2`（现行独立聚合旗舰栈） |
|---|---|---|
| **运行时与维护成本** | Python 编排 + Node.js + 3 个独立隔离虚拟环境/CLI | 单一纯 Python 3.11+ (`uv`) 仓库，**0 Node.js、0 外置 CLI** |
| **国际出版商与联邦 SSO** | 依赖外部 `paper-search-school` 黑盒调用 | 内置 **46 份出版商声明式 Profile** + **7 大全球联盟** + `SsoNavigator` 自动机构选校/广西大学「信息发布」属性页自动放行 |
| **广西大学全类资源** | 仅覆部分外文期刊 | 官方一手核验 **38 项活跃资源**（26 期刊、24 电子书/古籍、7 中外报刊）+ **15 项中文 CARSI 全栈** + **9 项 2026 年度停订护栏** |
| **浏览器捕获与反检测** | 外部有头 Patchright 进程 | 同等隐身有头 Patchright+Chrome（`--test-type`、`chromium_sandbox=True`、原生系统分流）、CDP `Fetch` HTTP 204 原字节截获、内嵌 `<iframe>` / IEEE `stampPDF/getPDF.jsp` 直取、`DevToolsActivePort` 温热日常浏览器无损接管、惰性 `batch_session` 跨篇复用 |
| **科研交互与下游同步** | 偏命令/基础面板 | 完整**科研工作台**（自然语言「发现」、文献库、待办机构登录、订阅调度）+ **隔离型 `cane-daily` 纯 OA 每日推送栈**直连 `CropCanon` |
| **上游持续跟进** | 无统一门禁，存在误引传染许可风险 | `paperpipe upstream check` 一键检查 5 仓版本并自动执行 `MIT_ONLY_STRICT` 许可证拦截 |

---

## 二、分阶段开发演进明细（截至 `2026-12-15`）

### 2.1 阶段一：M1–M4 核心纯 Python 引擎与科研工作台（`db2d84d`）

- **多源文献发现（`paperpipe/discovery/`）**：
  - 实现 **23 个国际学术检索源**（OpenAlex、arXiv、Crossref、Semantic Scholar、PubMed、EuropePMC、PMC、bioRxiv/medRxiv、CORE、OpenAIRE、DBLP、ACM、IEEE、ScienceDirect、Scopus、Springer、WoS、Unpaywall、OpenReview、USENIX、IACR、Google Scholar）与 **10 大中文检索源**；
  - 集成期刊 RSS `AND/OR/NOT` 布尔筛选、正反向引文滚雪球（持久化至 `citation_edges`）、EasyScholar/JCR/中科院分区缓存与学科路由 Profile、WoS CARSI 导出及 `venue-ranks.json` 证据化顶刊顶会核验。
- **五层多渠道下载与认证底座（`paperpipe/download/`、`paperpipe/auth/`）**：
  - 22 源并发合法 OA 竞速引擎（`OARacingEngine`，严格 PDF 魔数与页数质检、终稿优先去重）；
  - 46 份国际出版商声明式 JSON Profile（34 家国际基线 + 补齐广西大学 12 类外文订阅缺口：`ProQuest PQDT`、`Emerald`、`EBSCOhost`、`Web of Science`、`Cambridge Core`、`ASM`、`ASME`、`ICE`、`JSTOR`、`INFORMS`、`Global Science Press`、`SciEngine`）+ 泛型 `SiteProfile`；
  - 覆盖广西大学全部 15 项中文 CARSI 资源清单的中文全栈适配器（CNKI `CARSI ↔ WebVPN ↔ 个人漫游` 三通道容错、CNKI 经济社会大数据平台 `data.cnki.net`、万方、维普旧 TLS 兼容、超星/百链/读秀、Airiti、人大复印、皮书、中经网三子库、壹专利 `patyee.com` 以及玛格泰克/勤云/仁和汇智/`chndoi.org` 采编直采）；
  - 147 高校 WebVPN（内置广西大学 `vpn.gxu.edu.cn` 与 `truststore` 系统根证书链校验）、海外 EZProxy、CARSI `07:00–23:00`（Asia/Shanghai）时间窗守卫，以及 CARSI/WebVPN 物理双 Profile 与跨进程锁。
- **筛选、解析、归档与全景接口**：
  - 规则预过滤 + OpenAI 兼容 LLM 批量打分（密钥仅由环境变量或 macOS Keychain 解析）；
  - 分级 PDF 解析（本地 `pymupdf4llm` + 可选远程 GPU Docling/DeepDoc 自动降级 + SI 补充材料分离）；
  - 四件套归档、SQLite FTS5 全文索引、BibTeX/RIS/CSL-JSON/Zotero 导出、RAGFlow/CropCanon 双向幂等 Sink；
  - 统一对外暴露 Typer CLI、FastAPI REST API、11 工具 MCP Server（兼容 `mcp 2.x/1.x`）与现代科研工作台前端（`paperpipe/workbench.py` + `paperpipe/interfaces/web/`）。

### 2.2 阶段二：CDP `Fetch` 原字节截获、会话生存与温热接管（`420c294`）

- 引入 [`CdpPdfInterceptor`](../paperpipe/download/publishers/browser_capture.py) 在 Chromium 网络层 `Fetch.requestPaused`（Response 阶段）通过 `Fetch.getResponseBody` 直接截获 PDF 原字节并以 HTTP 204 结束请求，彻底解决内置 PDF 查看器吞流和污染 `~/Downloads` 的问题。
- 为 ScienceDirect 引入 PII 绑定的同标签页 `View PDF` 点击器（排除右侧推荐栏与 `mmc*` 补充材料），并增加 PyMuPDF 首页正文校验以剔除独立补充材料 PDF。
- 引入 `.paperpipe_session_cookies.json` 18 小时会话 Cookie 跨重启持久化与非破坏性 `AttachedContextProxy`（仅关闭自建标签页，不修改用户原有标签与 Cookie）。

### 2.3 阶段三：CropCanon 接入与主实例统一日更推送栈（`c9d4a1b` → `cd93ae6` → `037296f`）

- 早期通过独立隔离模块 [`paperpipe/ops/cane_daily.py`](../paperpipe/ops/cane_daily.py) 验证了 `mac2` → `linux5` 受控 SSH 隧道（`local.paperpipe.cropcanon`，`127.0.0.1:29522` → `linux5:19522`）纯 OA 推送闭环（详见 [`docs/records/cropcanon-integration.md`](records/cropcanon-integration.md)）。
- 现已完成**主 `PaperPipe-V2` 实例正式对接与平滑切流（`0661a6f` → `037296f`）**：
  - 在 [`models.py`](../paperpipe/core/models.py)、[`db.py`](../paperpipe/core/db.py) 与 [`cropcanon_files.py`](../paperpipe/sinks/cropcanon_files.py) 统一了 `download_channel` 白名单（公开合法通道：`oa:*` / `scansci:*` / `chrome_oa` / `direct` / `enriched_oa`；受控机构通道：`carsi` / `carsi:*` / `webvpn` / `webvpn:*` / `ezproxy` / `ezproxy:*` / `institutional:*`）；
  - 新增 `config/cropcanon_targets.json` 多 Topic → 多知识库映射（只读引用 `0600` 密钥文件，零明文入库）、可选 SQLite `cropcanon_daily_budget` 日上限与 `oa_daily_cap` 机构配额预留能力（线上 `cane-daily` 现设为 `daily_cap=0` / `oa_daily_cap=0` 无日上限，靠每 5 分钟 `--limit 3` 节流与 `CarsiWindowGuard` 平滑控速）、`title_keywords` 双层标题强匹配（在发现/续抓阶段与投递闸门同步拦下标题不含甘蔗的主题漂移论文）、`verify_cropcanon_pdf_body()` 终稿正文质检及 `_LoopbackJsonTransport`（强制 `Accept-Encoding: identity` 防止回环隧道 EOF 挂起）；
  - `PaperPipeDaemon` 支持多目标 CropCanon 推送、跨进程非阻塞锁 `.daemon.lock` 与 `CarsiWindowGuard` 协同（`07:00–23:00 CST` 跑 OA + CARSI，夜间仅跑 OA 与回传并自动延后付费篇次日 07:00 续抓）；`mac2` 已由 **`local.paperpipe.daemon`**（Aqua / 每 300s）正式接管并安全卸载归档旧版 `local.paperpipe.cane-daily`。

### 2.4 阶段四：广西大学全类资源整合、MIT 上游吸收与 CARSI 体验对齐 V1（`c072d57` → `550aeb3`）

- **自动 SSO / WAYF 引擎与广西大学全类目录（`c072d57`、`14ab71f`）**：
  - 新建 [`paperpipe/download/publishers/sso_navigator.py`](../paperpipe/download/publishers/sso_navigator.py)，驱动全部 46 份出版商 Profile 与广西大学身份：自动选校（中文页填 `广西大学`、国际 WAYF 填 `Guangxi University`）、自动放行广西大学中文 Shibboleth「信息发布」属性确认页、3 次重复选校熔断器，并严守 `idp.gxu.edu.cn` 密码页防误填护栏；
  - 新增 `DevToolsActivePort` 温热日常浏览器（Chrome / Ego）自动发现、惰性批量会话 `batch_session`（纯 OA 批次 0 启动 Chrome，命中机构捕获才拉起并全批共享）、修复工作台机构登录透传真实出版商 URL，新增 `paperpipe auth status|login|test-carsi`、`paperpipe library gxu` 与 `--headed` 参数；
  - 基于 2026-12-14 实访广西大学图书馆官方页面沉淀 [`gxu_library_resources.json`](../paperpipe/auth/data/gxu_library_resources.json) 与 [`gxu_library.py`](../paperpipe/auth/gxu_library.py)（38 项活跃资源：26 期刊、24 电子书/古籍、7 报刊含 CNKI CCND / 人大复印 / EBSCO Newspaper Source，外加 9 项 2026 官方停订预警），并为中文库首次接入浏览器 CDP 回退（直连免代理，同步扩充 `DEFAULT_CN_NO_PROXY`）。
- **合规吸收 MIT `instsci-v0.2.0` 与上游门禁（`c072d57`）**：
  - 新增 [`elsevier_api.py`](../paperpipe/download/publishers/elsevier_api.py)（可选 `ELSEVIER_API_KEY` 走 `FULL XML -> object-eid -> MAIN PDF` 校园直通）、OpenAIRE 升级至 **Graph v3**（保留旧接口回退）、[`retry_policy.py`](../paperpipe/download/retry_policy.py) 失败分级冷却、[`upstream.py`](../paperpipe/ops/upstream.py) + `paperpipe upstream check` 许可证硬门禁及 [`docs/UPSTREAM_SYNC.md`](UPSTREAM_SYNC.md)。
- **V1 深度对等对齐与真机打磨（`77f53f7` → `4541d13` → `a9d5ffa` → `550aeb3`）**：
  - GUI 桌面主机（macOS/Windows）默认启用有头隐身 Patchright+Chrome（`default_browser_headless()`，`pytest`/无头 Linux 仍自动无头），Chrome 启动开关与原生 OS/FlClash 分流路由完全对齐 V1/MIT 基线；
  - 适配 ACS 2026 Silverchair（`/article-pdf/`、`<meta name="citation_pdf_url">`、`button.at-institution`）；
  - 修复 IEEE Xplore 两段式站内弹窗（先检测可见 `input.inst-typeahead-input` 逐字键入触发 Angular 联想）并新增 `extract_ieee_pdf_urls()` + `_try_embedded_iframe_pdf()` / `_try_context_request_pdf()`（带 `Referer` 透传），打通 IEEE `stampPDF/getPDF.jsp` 及 ProQuest/EBSCO/中文库内嵌阅读器；
  - 收窄 `CDP_PDF_URL_PATTERNS` 避免暂停 ScienceDirect/ACS 静态资源，并在有头模式遇 Cloudflare 或 IdP 登录时自动调用 `page.bring_to_front()` 切至前台等待人工处理。

---

## 三、关键源码目录、接口与测试索引

### 3.1 核心源码树（`paperpipe/` 共 93 个 Python 模块）

| 目录 / 文件 | 核心职责 |
|---|---|
| `paperpipe/core/` | 运行时配置与环境变量/Keychain 解析（`config.py`）、SQLite + FTS5 数据层（`db.py`）、规范数据模型（`models.py`）、定时调度器（`scheduler.py`） |
| `paperpipe/auth/` | 物理隔离浏览器池与 `DevToolsActivePort` / `batch_session`（`browser_pool.py`）、CARSI 会话与时间窗（`carsi_broker.py`）、7 联盟注册表（`federations/`）、广西大学 38 活跃资源与停订目录（`gxu_library.py`、`data/gxu_library_resources.json`）、147 校 WebVPN（`webvpn.py`）、EZProxy（`ezproxy.py`）、只读代理探测（`proxy.py`） |
| `paperpipe/discovery/` | 23 国际检索源（`international/`）、10 中文检索源（`domestic_cn/`）、RSS 布尔订阅（`rss.py`）、正反向引文雪球（`snowball.py`）、期刊指标与学科路由（`metrics.py`、`venue-ranks.json`）、WoS CARSI（`wos_carsi.py`） |
| `paperpipe/download/oa/` | 22 源并发合法 OA 竞速引擎（`racing.py`，含 OpenAIRE Graph v3）与 PDF 字节/结构质检（`pdf_guard.py`） |
| `paperpipe/download/publishers/` | 46 份出版商声明式 JSON Profile（`builtin/*.json`）、路由注册表（`registry.py`）、广西大学外文适配器（`adapters_gxu.py`）、自动 SSO/WAYF 导航器（`sso_navigator.py`）、CDP `Fetch` + iframe 捕获器（`browser_capture.py`）、可选 Elsevier API 直通（`elsevier_api.py`） |
| `paperpipe/download/domestic_cn/` | 11 个中文学术/专利/报刊库下载适配器 + 采编直采模板 + 统一路由与浏览器回退（`router_cn.py`） |
| `paperpipe/download/` | 总控五层下载路由器（`router.py`）、失败分级冷却策略（`retry_policy.py`） |
| `paperpipe/screening/`、`parsing/`、`archive/`、`sinks/` | 规则与 LLM 筛选、分级 PDF 解析、四件套归档与多格式导出、RAGFlow/CropCanon 增量 Sink（含 `cropcanon_files.py`） |
| `paperpipe/ops/` | 独立纯 OA 甘蔗每日推送引擎（`cane_daily.py`）与上游 MIT 许可证门禁巡检（`upstream.py`） |
| `paperpipe/pipeline.py`、`workbench.py` | 端到端编排主服务与科研工作台状态机（发现、核验、单篇获取、机构待办恢复） |
| `paperpipe/interfaces/` | Typer CLI（`cli.py`）、FastAPI REST API（`api.py`）、11 工具 MCP Server（`mcp_server.py`）、Web 控制台静态资源（`web/`） |

### 3.2 对外接口与测试资产

- **CLI 主命令（`paperpipe`）**：`version`、`doctor`、`publishers`、`topic add|list|delete`、`run`、`fetch`、`auth status|login|test-carsi`、`library gxu`、`upstream check`、`import-v1`、`snowball`、`export`、`serve`、`mcp`、`cropcanon-sync`、`daemon`。
- **REST API 核心组（默认线上 `mac2:8766`）**：健康与体检（`/api/health`、`/api/doctor`、`/api/auth/status`、`/api/gxu/resources`、`/api/publishers/matrix`）、工作台（`/api/workbench/jobs*`、`/api/workbench/topics`、`/api/workbench/auth/{task_id}/adopt`）、文献与同步（`/api/papers*`、`/api/topics*`、`/api/auth/queue*`、`/api/sinks/records`、`/api/library/import-v1`）。
- **MCP 工具（11 个）**：`paperpipe_doctor`、`paperpipe_list_topics`、`paperpipe_upsert_topic`、`paperpipe_run_topic`、`paperpipe_fetch_paper`、`paperpipe_search_library`、`paperpipe_read_markdown`、`paperpipe_publisher_matrix`、`paperpipe_snowball`、`paperpipe_export_citations`、`paperpipe_import_v1_library`。
- **自动化测试套（`tests/` 共 14 个测试文件）**：覆盖 M1–M4 全链路、合规/反泄露（`test_compliance.py`）、CDP 捕获（`test_browser_capture_and_cdp.py`）、自动 SSO/GXU/上游门禁（`test_carsi_sso_gxu_and_upstream.py`）、科研工作台与真实浏览器 UI（`test_workbench.py`、`test_workbench_browser.py`）、CropCanon 投递与 `cane-daily`（`test_cropcanon_delivery.py`、`test_cane_daily.py`、`test_daily_papers.py`）及 V1 兼容与 `mac2` 实网测试。

---

## 四、实测验证总览（截至 `2026-12-15`，基于提交 `550aeb3`）

### 4.1 双端自动化测试与合规门禁（全部 `VERIFIED`）

| 验收项 | 运行环境 | 实测结果 |
|---|---|---|
| 静态代码检查 | Windows 本地 | `uv run ruff check --isolated --select E,F,W --ignore E501 paperpipe tests` — **All checks passed** |
| 合规与隐私门禁 | Windows / `mac2` | `test_compliance.py` 与全量 diff 扫描 **0 违规**（无非 MIT 源码、无硬编码密钥/隐私路径） |
| 专项 + 真实浏览器 E2E | Windows 本地（Chromium） | **23 passed**（56.60s，含自动 SSO/WAYF 选广西大学 + Shibboleth 确认 + CDP 204 截获全链路） |
| 全量离线回归 | Windows 本地 | **167 passed, 1 skipped, 7 deselected**（99.17s） |
| 专项 + 真实 Chrome E2E | `mac2` ARM64（macOS 26.4.1 / Chrome 158） | **23 passed**（24.76s） |
| 全量离线回归 | `mac2` ARM64 | **172 passed, 7 deselected**（15.00s） |
| 上游许可证门禁实网检查 | `paperpipe upstream check` | `MIT_ONLY_STRICT`：**3 仓 `ALLOWED_MIT`**、**1 仓 `BLOCKED_LICENSE`**（`PaperSearch v0.9.4`）、**1 仓 `REVIEW_LICENSE_REQUIRED`**（`paper-feed`） |

### 4.2 `mac2` 真机广西大学 CARSI 跨站实测与生产实况

| 测试平台 / 链路 | 样本与操作 | 实测结论（`VERIFIED`） |
|---|---|---|
| **CNKI 知网 CARSI** | `fsso.cnki.net` 统一身份认证一次 | 签发 `idp.gxu.edu.cn` 主会话，跨站持久化 **86–89 条** CARSI/IdP Cookie |
| **Springer** | *Plant and Soil* (`10.1007/s11104-026-09204-0`) | **0 点击拿下 18 页完整 PDF（1.38 MB）**；重启 Chrome 凭持久化快照再次 0 点击通过 |
| **IEEE Xplore（付费同款 ×2 + 近期 ×1）** | `10.1109/tcst.2015.2432155`（7p / 574 KB）、`10.1109/tac.2013.2266831`（15p / 3.76 MB）、`10.1109/TVCG.2024.3383431`（14p / 4.05 MB） | 3 篇均 **0 点击穿透**（含与 V1 归档同款的两篇付费 IEEE 论文），自动过站内弹窗、广西大学「信息发布」页并直取 `stampPDF/getPDF.jsp` |
| **人大复印报刊资料** | `rdfybk.com` | **0 点击免密登录**（自动填校 + 自动放行「信息发布」属性页） |
| **超星发现 / 汇雅电子书** | `fsso.zhizhen.com` | **0 点击免密登录** |
| **中文核心期刊采编直采** | 《智慧农业(中英文)》玛格泰克模板 | 12 页合法 PDF（2.07 MB）→ **24,601 字符中文 Markdown（0 个 `\ufffd` 乱码）** |
| **主实例 CropCanon 自动推送与切流** | `local.paperpipe.daemon`（`cane-daily` → `51ed73b6-...`） | OA 论文 `10.5281/zenodo.25044938`（`20f94e43-...`）及今晨 07:00 CARSI 抓回的 *Sugar Tech*（`10.1007/s12355-026-01849-6` → `4f937f05-d1b8-4cbf-9663-85477bb53bd6`）与 *BMC Plant Biology*（`10.1186/s12870-026-10274-6` → `9b036895-a1f7-4c8c-86e8-0e1c9953ef03`）均全链路 `HTTP 200` → **`ready`**；2 篇漂移论文被 `title_keywords` 拦截为 `quarantined / title_mismatch`（0 上传）；`409 duplicate_file` 与 `hybrid-search` 实测通过；旧 `local.paperpipe.cane-daily` 已停用归档 |
| **主工作台服务（`mac2:8766`）** | `local.paperpipe.v2`（Aqua LaunchAgent） | `HTTP 200`，`total_papers: 34`（全部 `archived`，`data/library` 232 MiB），`pending_auth_tasks: 0`，`api_key_available: true` |

---

## 五、当前未完全收尾的边界与后续计划（诚实披露）

`PaperPipe-V2` 核心发现、OA 竞速、广西大学多站 CARSI 免密捕获、科研工作台及 `cane-daily` 每日向 CropCanon 推送均已可投入日常使用；按“彻底替代 V1 并覆盖全部长尾站点”的标准，以下 **5 项非阻断边界** 留待后续按需推进：

1. **Elsevier / ACS 的 Cloudflare Turnstile 人工协同实机复核**：
   - 因严守“绝不自动绕过或代点 Cloudflare/Turnstile”的合规红线，经 SSH `Background` 会话远程脚本测试 ScienceDirect（`10.1016/j.atech.2026.102585` / `10.1016/j.indcrop.2026.124927`）与 ACS（`10.1021/acs.jafc.6c07582`）时停在 `cloudflare_or_bot_challenge`；
   - `550aeb3` 已收窄静态资源拦截并补齐有头模式遇校验自动 `bring_to_front()`，待科研人员直接在 `mac2:8766` 桌面 `Aqua` 会话（或开启日常 Chrome `chrome://inspect/#remote-debugging`）勾选 1 次 Turnstile 实测持久化 `cf_clearance` 复用；若申请免费 `ELSEVIER_API_KEY`，校园/VPN 下可直接走 MIT `FULL XML -> MAIN PDF` 绕过浏览器。
2. **`PaperPipe-V1`（`:8765`）与 `PaperPipe-V2`（`:8766`）双栈并存未执行端口切流**：
   - `mac2` 上旧版 `PaperPipe-V1`（`~/Documents/rag/paper_download`，`:8765`，4 篇归档）完整保留作为对照兜底；建议在 V2 连续稳定运行一个观察周期并确认所有常用库顺畅后，再决定是否退役 V1 或统一端口。
3. **广西大学长尾中文库与试用库按需打磨**：
   - 维普（`qikan.cqvip.com`）存在 HTTP 412 浏览器 Cookie 质询、超星偶发连接重置，试用数据库按学校规定须走 WebVPN（`vpn.gxu.edu.cn`，人工短信 2FA）；9 项 2026 官方停订资源（如可知、PNAS 订阅、World Library、RESSET 等）仅保留合法 OA 通道并已在目录中标注预警。
4. **内置期刊等级目录扩展与可选外部密钥**：
   - 内置 `venue-ranks.json` 目前收录首批已核对的计算机与农学顶刊顶会，后续可直接在 `PAPERPIPE_HOME/venue-ranks.json` 按规范增补本学科目录；`ELSEVIER_API_KEY`、`EASYSCHOLAR_SECRET_KEY` 及远程 GPU Docling/DeepDoc 解析端点均为可选能力，按需配置即可自动生效。
5. **上游持续同步与 `paper-feed` 许可证人工核验**：
   - `Jarvis-Towne/paper-feed` 因 GitHub API 未识别标准 SPDX 暂保持冻结，需人工核查其仓库 `LICENSE` 后再决定是否吸收；后续跟进上游项目统一通过 `paperpipe upstream check` 执行 `MIT_ONLY_STRICT` 门禁。
