# PaperPipe-V2

项目交付与运维文档：[现网运行与直接交接说明](docs/ops/RUNTIME_STATUS_AND_HANDOVER.md) · [完整开发演进记录](docs/DEVELOPMENT_RECORD.md) · [生产部署与运维手册](docs/ops/OPERATIONS_AND_MAINTENANCE_MANUAL.md) · [运维与台账总索引](docs/ops/README.md) · [上游 MIT 同步门禁](docs/UPSTREAM_SYNC.md)。

接入 CropCanon 新版文件接口：[发送端配置与验收](docs/records/cropcanon-integration.md) · [给 CropCanon agent 的完整提示词](docs/records/cropcanon-agent-prompt.md)。

**PaperPipe-V2** 是纯 Python 3.11+ 单栈、MIT 合规的全能通用学术文献发现、多渠道下载（合法 OA + 全球联邦 SSO/CARSI + 中文学术全栈 + 147 高校 WebVPN/EZProxy）、分级高保真解析与 RAG 标准化归档引擎。

- **零 Node.js 运行时、零外置 CLI 子进程**：全栈纯 Python 实现（`httpx`、`patchright`、`pymupdf4llm`、`fastapi`、`mcp`、`typer`、`cryptography`）。
- **100% MIT 许可合规**：所有吸收重构的声明式 Profile、联盟配置与算法均源自 MIT 参考快照（见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)），严禁混入任何 `AGPL-3.0-only` 代码。
- **100% 向后兼容 `PaperPipe-V1`**：完全兼容四件套归档结构（`paper.pdf`、`paper.md`、`metadata.json`、`citation.bib`）、核心 REST API 路由与 7 个基础 `paperpipe_*` MCP 工具，并支持无损只读导入 V1 历史文献库（零重复下载）。

---

## 核心能力全景（M1–M4）

| 模块 | 覆盖范围与亮点 |
| :--- | :--- |
| **多源发现 (`paperpipe/discovery/`)** | **23 个纯 Python 国际检索源**（OpenAlex、arXiv、Crossref、Semantic Scholar、PubMed、EuropePMC、PMC、bioRxiv/medRxiv、CORE、OpenAIRE、DBLP、ACM、IEEE、ScienceDirect、Scopus、Springer、WoS、Unpaywall、OpenReview、USENIX、IACR、Google Scholar）+ **10 大中文学术/专利/数据检索源** + 期刊 RSS `AND/OR/NOT` 布尔过滤与每日摘要 + 正反向引文滚雪球（Snowballing）+ EasyScholar/JCR/中科院分区与 6 大学科来源路由 Profile + WoS CARSI 会话导出 |
| **五层全能下载 (`paperpipe/download/`)** | 1) 直链 `oa_url` 校验直下；2) **22 源合法 OA 竞速引擎**（默认锁死 `legal_only` 零 Tor、多版本终稿 PDF 去重）；3) **46 个国际出版商声明式 JSON Profile**（完整移植 34 家国际基线 + 新增补齐广西大学 12 类外文 CARSI/订阅缺口：`ProQuest PQDT`、`Emerald`、`EBSCOhost`、`Web of Science`、`Cambridge Core (CUP)`、`ASM`、`ASME`、`ICE Virtual Library`、`JSTOR`、`INFORMS`、`Global Science Press`、`SciEngine` + 单刊直通规则如 `Sugar Industry Abstracts`）+ 泛型 `SiteProfile` 动态兜底；4) **中文全栈（完整覆盖广西大学 15 项中文 CARSI 资源清单）**（CNKI `CARSI ↔ WebVPN ↔ 个人漫游` 三通道容错、CNKI 中国经济社会大数据研究平台 `data.cnki.net`、万方期刊/专利、维普 TLS 兼容、超星发现/百链/读秀、台湾学术文献库 Airiti、人大复印报刊资料、皮书、中经网产业/统计/专网三子库、壹专利 `patyee.com`，以及玛格泰克/勤云/仁和汇智 + `chndoi.org` + `SciEngine` 采编直采模板）；5) **147 高校 WebVPN**（新增内置广西大学 `vpn.gxu.edu.cn` 短信 2FA 会话复用与 OS TrustStore 证书链校验）与海外 EZProxy |
| **机构认证与安全隔离 (`paperpipe/auth/`)** | 7 大全球学术联盟（CARSI / OpenAthens / GakuNin / HKAF / KAFE / SGAF / SIFULAN）；CARSI 服务时间窗守卫（默认 `07:00–23:00` Asia/Shanghai，窗外自动延后不盲重试）；**CARSI 与 WebVPN 物理隔离双浏览器 Profile + 跨进程互斥锁**；严格只读系统代理探测 + 国内学术域名 `NO_PROXY` 分流 |
| **筛选、解析、归档与同步** | 规则预过滤（年份/中科院分区/JCR/IF/语言/黑名单）+ OpenAI 兼容 LLM 批量打分与结构化抽取（Key 仅从 env/Keychain 读取）；分级 PDF 解析路由（本地 `pymupdf4llm` + 可选远程 GPU Docling/DeepDoc 接口自动降级 + SI 补充材料）；标准四件套 + BibTeX/RIS/CSL-JSON/Zotero 导出；RAGFlow Dataset & CropCanon 双向 Sink（SQLite 持久化远程 `document_id` 幂等增量同步）；定时守护进程与 Webhook/飞书/企微/邮件健康告警 |
| **接口与全景控制台 (`paperpipe/interfaces/`)** | `paperpipe` Typer CLI、FastAPI REST API、兼容 `mcp 2.x/1.x` 的 11 工具 MCP Server、升级版全景 Web 控制台（文献库 + 侧滑详情抽屉 + 57 项出版商/CARSI 健康矩阵 + 主题调度 + 2FA 人工接管队列） |

---

## 快速开始

```bash
# 1. 使用 uv 安装纯 Python 3.11+ 环境（含开发测试依赖）
uv sync --extra dev

# 2. 运行离线全套单测（87 项，零网络/外部 CLI 依赖）
uv run --extra dev pytest -v

# 3. 环境与合规体检
uv run paperpipe doctor
uv run paperpipe mcp --check

# 4. 导入历史 PaperPipe-V1 文献库（无损只读索引，不重复下载）
uv run paperpipe import-v1 /path/to/v1/data/library

# 5. 启动 REST API 与升级版 Web 控制台（建议测试使用独立端口）
uv run paperpipe serve --host 127.0.0.1 --port 8766
```

### 使用科研工作台

- **知道是哪篇论文**：在「文献库」输入 DOI、受支持的论文链接或标题。后台跟踪获取进度；多个相近题名只需要选择一次。
- **只有研究方向**：在「发现」输入问题，例如「找甘蔗产量预测的顶刊顶会论文，优先遥感和无人机」。已配置的大语言模型 (Large Language Model, LLM) 负责生成检索计划和相关性评分，PaperPipe 按证据匹配等级、获取并验证 PDF。等级未核验的相关题录单列。
- **机构登录**：只有需要登录的论文进入待处理角标。使用工作台打开隔离浏览器，在学校页面输入凭据；校验会话后恢复原任务。
- **持续收集**：保存发现任务为订阅会保留检索计划和等级口径。运行 `paperpipe daemon --loop` 定期处理启用的订阅，或由既有系统调度调用 `paperpipe daemon --once`。没有定时服务时，可以在工作台点「现在查找」。

「发现」使用本项目已有的模型设置和密钥解析逻辑（如环境变量 `PAPERPIPE_API_KEY`）；请在运行环境配置，勿写入仓库。没有模型时，单篇获取继续可用，普通订阅明确按原主题降级。内置等级目录只覆盖已核对的部分计算机与农业期刊/会议。安装者可在 `PAPERPIPE_HOME/venue-ranks.json` 追加本机构认可的目录条目：`kind`、`venue`、`rank`、`eligible`、`source`、`version`、`url` 必填，`aliases`、`disciplines`、`issn` 可选。只有符合学科且来源版本匹配的条目说明等级；模型分数不会产生顶刊顶会标签。

### 实机联网验收（可选）

```bash
PAPERPIPE_RUN_LIVE=1 uv run --extra dev pytest -m live -v
```

完整逐库实测对账矩阵（区分 `VERIFIED` / `no_entitlement` / `needs_human_auth` / `external_blocked`）见 [`docs/VERIFICATION_MATRIX.md`](docs/VERIFICATION_MATRIX.md)。

---

## 许可证与版权声明

本项目基于 [MIT License](LICENSE) 开源；全部吸收重构的 MIT 参考项目清单与 AGPL 零混入声明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
