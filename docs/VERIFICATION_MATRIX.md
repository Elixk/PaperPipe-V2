# PaperPipe-V2 实机与离线验收矩阵（M1–M4）

- **测试日期**：2026-12-02
- **目标运行机**：macOS ARM64（独立沙盒目录、独立双 Profile、隔离测试端口 `8766` / 临时调试端口 `9229` 测完已释放，全程只读感知系统代理、未干扰 V1 `8765` 生产服务）
- **状态口径**：
  - `VERIFIED`：已真实跑通并核验合法 `%PDF-` 终稿 / 无乱码 Markdown / 四件套归档或活跃机构 CARSI 联邦签入；
  - `no_entitlement`：真实访问目标站（含活跃广西大学 CARSI 身份下）并准确判定机构未订购该单刊或卷期，未将 HTML 误判为 PDF；
  - `needs_human_auth`：准确识别机构 CARSI / Shibboleth / SSO 登录拦截或二次属性发布确认页，未将 HTML/JSON 误判为 PDF；
  - `external_blocked`：受上游 Cloudflare / WAF 质询或上游节点断连等外部环境限制，已由引擎准确分类且不静默失败、不推导伪 PDF 链接。

---

## 1. M1 离线基线与真机实测（A1 / A2 / A3）

| 验收维度 | 离线单测结果 | 目标运行机（macOS ARM64）实测结果 | 证据结论 |
| :--- | :--- | :--- | :--- |
| MIT 合规、零 Node/CLI 依赖、零敏感泄露 | `tests/test_compliance.py` 3/3 PASSED | `paperpipe doctor`: `node_required=false`, `external_cli_required=false`, `legal_only=true`，`pyproject.toml` 显式声明 `truststore` | `VERIFIED` |
| 23 国际纯 Python 检索源 + RSS 布尔过滤 + 22 合法 OA 竞速 | `tests/test_m1_discovery_oa.py` 12/12 PASSED | `tests/test_live_mac2.py` 实网 OpenAlex/arXiv/Crossref 检索 + arXiv `1706.03762` OA 下载四件套归档 + 二次抓取 100% 幂等 | `VERIFIED` |
| 34 内置国际出版商 + 7 全球联盟 + 泛型 `SiteProfile` | `tests/test_m2_auth_and_gxu_intl.py` 46/46 Schema 校验 PASSED | `doctor` 报告国际内置 34 + 新增 12 = 46，中文矩阵 11（总计 57 项）、7 联盟、147 高校 WebVPN、15 项广西大学中文 CARSI 目录 | `VERIFIED` |
| PaperPipe-V1 历史四件套导入 + REST/MCP 100% 兼容 | `tests/test_v1_compat_and_e2e.py` 4/4 PASSED | 只读副本导入真实 V1 `sugarcane-smart-ag` 历史库 2 篇文献（0 错误、0 重复下载）；11 个 MCP 工具（含全部 7 个 V1 基础工具）注册通过 | `VERIFIED` |

---

## 2. M2 广西大学 12 类新增外文 CARSI 缺口 + 单刊规则逐库对账（A4 / A5 / A12）

> 全部 12 类外文库 + `Sugar Industry Abstracts` 单刊规则均具备离线 HTML/DOM Fixture 单测与防误判回归单测（`tests/fixtures/gxu_intl/` + `tests/test_m2_auth_and_gxu_intl.py` **41/41 PASSED**，覆盖 HTTP 404/未跳转 `doi.org`、HTTP 200 WAF `Client Challenge`、裸 SPA、`<header>` OA 菜单、ProQuest 认证页隐藏登录框、GSP 无权限横幅、`SciEngine` v2 `articleBaseId` 及 OS TrustStore 校验）。
>
> **目标运行机活跃广西大学 CARSI 实测汇总**（人工在隔离 Chrome 完成 `idp.gxu.edu.cn` 签入，持有活跃 `__Host-shib_idp_session` / `__Host-JSESSIONID`；全部 10 项 DOI 均经 Crossref 实存校验、`0` 个 HTTP 404、`0` 个假 PDF）：
> - **`VERIFIED`（CARSI 机构鉴权下载 & 端到端 PDF 归档）**：**2 项**
>   - `ProQuest PQDT`：活跃广西大学 CARSI（`accountid=27403`）自动联邦签入、检索并下载 **20,626,969 字节（20.6 MB）**合法 `%PDF-`（38 页、`sha256` 前缀 `ca12cd709e63e7b2`）、解析 **96,987 字符** Markdown 与完整四件套；
>   - `Cambridge Core (CUP)`：活跃广西大学 CARSI（`_shibsession_*`、`gxu=True`）识别广西大学身份，精准判定未订购过刊 `10.1017/S0022112000001804` 为 `no_entitlement`；并端到端实机下载归档 `10.1017/jns.2016.41`（652,862 字节、15 页、84,833 字 Markdown）与 `10.1017/s0007114507336763`（116,831 字节、8 页、47,492 字 Markdown，经无 Cookie 对照确认为开放可读）；
> - **`no_entitlement`（活跃 CARSI 身份下精准判定未订购卷期）**：**1 项**（`Global Science Press` 经官方 `/carsi` 自动签入并显示 `GuangXi University`，`/api/public/access/whoami` 确认 `No institutional access`，0 假 PDF）；
> - **`needs_human_auth`**：**4 项**（`Web of Science` 已抵达 `idp.gxu.edu.cn` 广西大学 `member@gxu.edu.cn` 信息发布确认页；`EBSCOhost` 拦截 `EBSCO Sign In`；`JSTOR` 未开通机构自动签入且拦截 `Client Challenge`；`SciEngine` 渲染直连并由 v2 接口解析 `articleBaseId: 996FE853A9684D42B5461302C56AE5D5`，旧直链 JSON `20001` 被 `is_valid_pdf_payload` 拦截）；
> - **`external_blocked`**：**6 项**（`Emerald`、`ASM`、`ASME`、`ICE Virtual Library` 上游迁至 Emerald、`INFORMS`、`Sugar Industry Abstracts` 均遇上游 Cloudflare HTTP 403，`pdf_candidates=[]`）。

| 序号 | 数据库 / 出版商 | 适配器 Key | 实测 DOI / 门户入口 | 离线 Fixture 单测 | 真机实测状态（活跃 CARSI） | 实测对账说明 |
| :---: | :--- | :--- | :--- | :---: | :---: | :--- |
| 1 | ProQuest PQDT | `proquest-pqdt` | `https://www.proquest.com/pqdtglobal` (`docview/3417881185`) | PASSED | HTTP 200 · **`VERIFIED`** | 广西大学 CARSI（`accountid=27403`）自动签入，检索甘蔗论文并下载归档 **20,626,969 字节 / 38 页** `%PDF-`（`sha256` 前缀 `ca12cd709e63e7b2`，**96,987 字符** Markdown 四件套） |
| 2 | Emerald Insight | `emerald` | `10.1108/scm-02-2025-0108` (Crossref ✓) | PASSED | HTTP 403 · `external_blocked` | 路由命中（含 WAYF 修复），落至 `www.emerald.com` 触发上游 Cloudflare 403，`pdf_candidates=[]` |
| 3 | EBSCOhost (ASC/BSC/FSS) | `ebscohost` | `https://search.ebscohost.com/` | PASSED | HTTP 200 · `needs_human_auth` | 路由命中，跳转 `login.ebsco.com`，精准识别 `EBSCO Sign In`（`auth_title`）并拦截 |
| 4 | Web of Science (CARSI) | `webofscience` | `https://www.webofscience.com/wos/woscc/basic-search` | PASSED | HTTP 200 · `needs_human_auth` | CARSI 联邦跳转至 `idp.gxu.edu.cn` 信息发布页（确认 `Clarivate Analytics SP` 与 `member@gxu.edu.cn`）；停于二次属性发布确认页；离线单测覆盖检索/引文/JCR 导出 |
| 5 | Cambridge Core (CUP) | `cambridge-core` | `10.1017/S0022112000001804` & `10.1017/jns.2016.41` (Crossref ✓) | PASSED | HTTP 200 · **`VERIFIED`** | 活跃 CARSI 识别广西大学（`gxu=True`）并精准判别未订购过刊 `10.1017/S0022112000001804` 为 `no_entitlement`；端到端下载归档 `10.1017/jns.2016.41`（652,862B / 15 页 / 84,833 字 MD）与 `10.1017/s0007114507336763`（116,831B / 8 页 / 47,492 字 MD） |
| 6 | ASM Journals | `asm` | `10.1128/msystems.00009-15` (Crossref ✓) | PASSED | HTTP 403 · `external_blocked` | 路由命中，落至 `journals.asm.org` 触发 Cloudflare 403，`pdf_candidates=[]`；离线验证 `/doi/epub/` 改写 `/doi/pdf/` |
| 7 | ASME Digital Collection | `asme` | `10.1115/1.4063400` (Crossref ✓) | PASSED | HTTP 403 · `external_blocked` | 路由命中，落至 `asmedigitalcollection.asme.org` 触发 Cloudflare 403，`pdf_candidates=[]` |
| 8 | ICE Virtual Library | `ice-virtual-library` | `10.1680/jgere.24.00029` (Crossref ✓) | PASSED | HTTP 403 · `external_blocked` | 路由命中，上游 301 迁移至 `www.emerald.com` 触发 Cloudflare 403，`pdf_candidates=[]` |
| 9 | JSTOR | `jstor` | `10.2307/2171946` (Crossref ✓) | PASSED | HTTP 200 · `needs_human_auth` | 路由命中；非浏览器拦截 HTTP 200 `Client Challenge` WAF（`waf_or_bot_challenge`），浏览器渲染未授权详情页保持 `analysis_status=unknown`、`pdf_candidates=[]` |
| 10 | INFORMS PubsOnLine | `informs` | `10.1287/mnsc.18.8.b367` (Crossref ✓) | PASSED | HTTP 403 · `external_blocked` | 路由命中，落至 `pubsonline.informs.org` 触发 Cloudflare 403，`pdf_candidates=[]` |
| 11 | Global Science Press | `global-science-press` | `10.4208/cicp.OA-2020-0193` (Crossref ✓) | PASSED | HTTP 200 · `no_entitlement` | 经官方 `/carsi` 自动签入并识别 `GuangXi University`，页面及 `/api/public/access/whoami` 明确返回 `No institutional access`，0 假 PDF |
| 12 | SciEngine / 《中国科学》 | `sciengine` | `10.1360/tb-2019-0191` (Crossref ✓) | PASSED | HTTP 200 · `needs_human_auth` | 国内 `NO_PROXY` 直连渲染详情页并通过 `/sci-open/api/v1/open/article/route` 解析出真实 `articleBaseId: 996FE853A9684D42B5461302C56AE5D5`；旧直链 JSON `code=20001` 与空字节被 `is_valid_pdf_payload` 拦截 |
| 13 | Sugar Industry Abstracts（单刊规则） | `sugar-industry-abstracts` | `10.1079/cpc.49801.20210102676` (Crossref ✓) | PASSED | HTTP 403 · `external_blocked` | 单刊规则（ISSN `0957-5022`）路由命中，落至 CABI 触发 Cloudflare 403，`pdf_candidates=[]` |

### 认证隔离与时间窗验证（A5 / A13）

- **CARSI 服务时间窗守卫（默认 `07:00–23:00` Asia/Shanghai）**：离线单测验证窗外（`02:15` / `23:30`）自动返回 `deferred_window` 与次日 `07:00` 开放时间，不发起无效登录；目标运行机 `doctor` 实时识别当前处于窗内。
- **CARSI / WebVPN 物理隔离双 Profile + 跨进程互斥锁**：离线多进程与同进程单测均验证冲突抛出 `AuthChannelConflictError`；目标运行机确认 `carsi` 与 `webvpn` Profile 目录物理分离。
- **广西大学 WebVPN (`vpn.gxu.edu.cn`) 与 OS TrustStore 证书链校验**：内置入 `paperpipe/auth/data/webvpn.json`（全量 147 所高校），WRDVPN AES-128-CFB 加解密与人工短信 2FA Cookie 会话复用通过离线单测；`pyproject.toml` 显式声明 `truststore>=0.10.0`，`WebVPNClient.is_session_valid()` 与 `WebVPNClient.fetch()` 均启用 `create_os_trust_ssl_context()`（`verify_mode != CERT_NONE`），目标运行机实测 `https://vpn.gxu.edu.cn/` 通过 TLS 校验返回 **HTTP 200**。
- **只读系统代理感知**：目标运行机通过 `scutil --proxy` 只读识别宿主机代理配置，实测前后系统代理未做任何修改，且隔离服务与临时调试 Chrome（PID `65172`）退出后 `lsof` 确认仅保留 V1 `8765` 端口。

---

## 3. M3 广西大学中文 CARSI 全栈、CNKI 三通道容错与国内期刊直采（A6 / A14）

- **离线 Fixture 全套**：`tests/fixtures/gxu_cn/`（30 个中文库与采编系统离线夹具）+ `tests/test_m3_domestic_cn.py` **18/18 PASSED**，覆盖 10 大中文检索与下载适配器：
  - CNKI 知网（`fsso.cnki.net:443` `ConnectTimeout`/`ConnectError` 自动切换 WebVPN / 个人漫游）、**CNKI 中国经济社会大数据研究平台（`data.cnki.net`，新增 CARSI↔WebVPN 降级与统计表转 Markdown）**、万方（期刊/专利）、维普（旧 TLS `SSLContext` 兼容）、超星发现/百链/读秀、台湾 Airiti、人大复印报刊资料（官方 `/CarsiOAuth/CarsiLogin`）、皮书数据库（`ssologin?siteId=14`）、中经网系列（显式映射产业/统计/专网三子库 `cyk.cei.cn`/`db.cei.cn`/`www.cei.cn`）、**壹专利检索分析数据库（`www.patyee.com`，新增专利说明书 PDF 与权利要求 Markdown）**，以及玛格泰克/勤云/仁和汇智/`chndoi.org`/`SciEngine` 采编直采模板；
  - `paperpipe/auth/data/gxu_carsi_cn_catalog.json` 完整登记广西大学图书馆官方全部 **15 项中文 CARSI 资源**（10 项学术文献/专利/数据引擎 + 5 项非文献类考试/课程门户元数据）。
- **目标运行机活跃 CARSI 自动签入与中文全文归档实测**：
  - **中文 CARSI 活跃会话自动联邦签入（`VERIFIED`）**：复用同一广西大学 `idp.gxu.edu.cn` 会话，在 `mac2` 实机自动完成 **万方数据**（`gxu_recognized=true`）、**人大复印报刊资料**（`/CarsiOAuth/CarsiLogin`，`gxu_recognized=true`）、**皮书数据库**（`carsiLogin()`，`gxu_recognized=true`）三家中文 CARSI 库的机构身份签入；
  - **中文核心期刊采编直采 + 无乱码中文 Markdown（`VERIFIED`）**：通过玛格泰克（`magtech`）直采模板，从《智慧农业(中英文)》(`smartag.net.cn`) 真实解析并下载《青贮机铁磁性金属异物智能检测报警系统》（12 页，2,074,294 字节合法 PDF），经 `PaperArchiver` (`pymupdf4llm`) 生成完整四件套，输出 **24,601 字符中文 Markdown（含 8,534 个清晰汉字，0 个 `\ufffd` 乱码符）**；
  - **其余国内中文学术节点直连可达性实测（`NO_PROXY` 直连）**：
    - `VERIFIED`（HTTP 200 直连可达）：CNKI 中国经济社会大数据研究平台 (`data.cnki.net`)、壹专利 (`www.patyee.com/home`)、中经网 (`www.cei.cn`)、台湾学术文献库 Airiti (`airitilibrary.cn/Institution/InstitutionalCertification`)、`chndoi.org`；
    - 维普 (`qikan.cqvip.com`)：返回 HTTP 412（需浏览器 Cookie 质询）；
    - 超星 (`fsso.zhizhen.com`)：首次探活 HTTP 200，二次探活出现偶发连接重置；
    - 知网 (`fsso.cnki.net:443`)：真机复现 `ConnectTimeout`，直接印证 CNKI `CARSI ↔ WebVPN ↔ 个人漫游` 三通道自动容错的必要性。

---

## 4. M4 高阶科研闭环与 Web 控制台多态浏览器核验（A7 / A8 / A15 / A16）

- **引文滚雪球、分区筛选、分级解析、多格式导出、RAGFlow/CropCanon 双向 Sink**：`tests/test_m4_advanced_rag.py` **9/9 PASSED**；目标运行机 `test_live_m4_snowball_real_doi` 实网对 `10.1038/nature14539` 完成正反向引文雪球并持久化至 SQLite `citation_edges`（`VERIFIED`）。
- **Web 控制台隔离端口 `8766` 真机 Chrome 多态验收（`VERIFIED`）**：
  - 在目标运行机以隔离数据目录和 `127.0.0.1:8766` 启动服务，使用真实 Google Chrome（1440×900）依次加载并截屏核查 5 大状态：
    1. 文献库列表（含导入的 2 篇 V1 历史文献 + 1 篇实测归档中文文献，状态筛选含 `screened_out` 等完整枚举）；
    2. 侧滑文献二级详情抽屉（Markdown 预览、BibTeX、PDF/MD/RIS/CSL-JSON 导出按钮）；
    3. 出版商与 CARSI 健康矩阵（34 国际基线 + 12 广西大学新增外文 + 11 中文全栈 = **57 项**）；
    4. 主题订阅、布尔 RSS 与调度配置视图；
    5. 2FA 人工接管队列、无权限缓存、下游 Sink 同步与只读代理诊断视图。
  - **控制台零报错**：`console_errors = 0`，`page_errors = 0`；嵌套层级 ≤ 3 层，首屏 KPI 卡片严格 4 个，单行胶囊与按钮对齐清晰无溢出。

---

## 5. Target Cycle 2 科研工作台融合验收与目标运行机复验（A17–A20 + M2/M3 复核）

- **跨平台句柄修复与打包完整性**：
  - 在目标运行机（macOS ARM64，Python 3.13.12，默认 `ulimit -n=256`）实跑 1,000 条题录工作台浏览器测试时捕获到 `PaperPipeDB._connect()` 未显式关闭 `sqlite3.Connection` 引发的 `EMFILE: Too many open files`；现已将 `paperpipe/core/db.py` 改为 `@contextmanager` 并在 `finally` 中显式 `conn.close()`，补充回归测试 `test_db_closes_sqlite_connections_without_fd_leak`。
  - 修正 `.gitignore` 第 8 行 `data/` → `/data/`，确保源码包内置资源 `paperpipe/auth/data/gxu_carsi_cn_catalog.json` 正常受 Git 跟踪，且 `pyproject.toml` 已同时声明 `auth/data/*.json` 与 `discovery/venue-ranks.json`。
- **双端离线与工作台浏览器回归（`VERIFIED`）**：
  - 本地 Windows 与目标运行机 macOS ARM64（Python 3.13.12）离线单测均为 **94 passed, 5 deselected (live/browser), 0 failed**，`ruff` 零告警，`paperpipe mcp --check` 注册 11 个工具（含全部 7 个 V1 基础工具）；
  - 目标运行机真实 macOS Chrome 运行 `PAPERPIPE_RUN_BROWSER=1 pytest tests/test_workbench_browser.py -v` **1 passed（13.35s）**，覆盖 1,000 条题录、390/768/1440 px、深浅色、减少动态效果、快速切换文献防覆盖、焦点恢复与同源校验；
  - 目标运行机实网测试 `PAPERPIPE_RUN_LIVE=1 pytest tests/test_live_mac2.py -m live -v` **4 passed（9.75s）**。
- **合并工作台候选下的目标运行机真机机构与中文全链路复验（`VERIFIED`）**：
  - **广西大学活跃 CARSI 会话复验**：在目标运行机隔离调试 Chrome 持有活跃 `idp.gxu.edu.cn` 与 `shibboleth-sp.prod.proquest.com` 会话下，复核 **ProQuest（`accountid=27403`）** 页面识别 `accountid_gxu=true`、`analysis_status=pdf_available`（同日同代码 `paperpipe/download/` 已实证归档 20,626,969 字节 / 38 页合法 PDF 与 96,987 字 Markdown 四件套）、**Global Science Press** 经官方 `/carsi` 自动联邦签入 `gxu_recognized=true`、以及 **万方数据、人大复印报刊资料、皮书数据库** 全部自动联邦签入 `gxu_recognized=true`；
  - **WebVPN OS TrustStore 与中文全文归档复验**：`https://vpn.gxu.edu.cn/` 经 `create_os_trust_ssl_context()`（`CERT_REQUIRED`）返回 **HTTP 200**；V1 历史库只读副本 2 篇文献零错误导入工作台 SQLite，12 页中文期刊全文（2,074,294 字节）经合并后的 `PaperArchiver.archive()` 落盘完整四件套并生成 **24,601 字符无乱码中文 Markdown（8,534 汉字、0 `\ufffd`）**；
  - **新版科研工作台隔离端口 `8766` 真实 macOS Chrome 6 态复验**：依次截屏核验文献库、宽屏并排详情、发现、待处理、订阅、设置/诊断二级入口，`console_errors = 0`、`page_errors = 0`；复测结束后已关闭隔离调试浏览器与 `8766` 端口，仅保留原 V1 `8765` 监听且 `scutil --proxy` 未改动。
- **诚实披露未验证项**：目标运行机已有 `llm.json` 指向 macOS Keychain 条目 `paper-download-llm-api-key`，非交互式 SSH 进程受 macOS 单项钥匙串 ACL 保护返回 `rc=36 (errSecInteractionNotAllowed)`，遵循不绕过系统权限边界原则未在无头 SSH 下强读密钥；生产模型实际外呼仍需在桌面 GUI 交互进程或显式环境变量下按需验证。

