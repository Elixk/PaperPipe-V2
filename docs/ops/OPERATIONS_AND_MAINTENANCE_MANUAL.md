# PaperPipe-V2 生产部署、操作与维护手册

> **生效日期**：`2026-12-15` ｜ **线上基线**：`main @ 0705289`（主实例已切换接入 CropCanon，启用 `title_keywords` 强过滤与无日上限小批节流）  
> **配套开发记录**：[`docs/DEVELOPMENT_RECORD.md`](../DEVELOPMENT_RECORD.md) · **上游同步台账**：[`docs/UPSTREAM_SYNC.md`](../UPSTREAM_SYNC.md) · **CropCanon 联调记录**：[`docs/records/cropcanon-integration.md`](../records/cropcanon-integration.md)

---

## 一、系统总体拓扑：机器归属、模型分布与每机服务清单

`PaperPipe-V2` 以 **`mac2`** 为唯一主运行机，向下游 **`linux5`** 上的 `CropCanon` 知识库推送每日公开甘蔗文献，并通过 OpenAI 兼容接口调用云端轻量推理模型（密钥仅存 macOS Keychain 或受限权限文件，不出本机、不入代码库）；**本地 Windows 开发机** 仅存放 Git 源码与离线测试，不承担线上常驻服务。

```text
+-------------------------------------------------------------------------+
| 本地 Windows 开发机（仅源码、离线回归、真实 Chromium E2E、Git 推送）        |
+-----------------------------------+-------------------------------------+
                                    | GitHub (origin/main) / git bundle 离线同步
                                    v
+-------------------------------------------------------------------------+
| mac2 (Apple M3 Ultra / 32 核 / 512 GiB / macOS 26.4.1 / Chrome 158)      |
|  1. local.paperpipe.v2        *:8766 (Aqua)  Web 科研工作台 / REST / MCP |
|     └─ ~/Documents/rag/PaperPipe-V2/data/ (SQLite FTS5 + 文献库 + 双Profile)
|  2. local.paperpipe.cropcanon 127.0.0.1:29522 (Aqua) 受控 SSH 转发中继    |
|  3. local.paperpipe.daemon    每300s轮询 (Aqua) 主实例定时采集+CropCanon推送 |
|     └─ 共享主库 + .daemon.lock + CARSI 07:00-23:00守卫 + 标题强过滤 + 小批节流 |
+------------------+-----------------------------------+------------------+
                   | SSH 固定转发 (127.0.0.1:29522)     | HTTPS (Keychain 鉴权)
                   v                                   v
+--------------------------------------+   +-------------------------------+
| linux5 (下游接收端，仅读收稿接口)       |   | 云端 OpenAI 兼容 LLM 端点      |
|  CropCanon 新版 Web/API (:19522)      |   |  deepseek/deepseek-v4.1-flash |
|  └─ 接收 cane-daily 推送至「甘蔗论文」库 |   |  (发现拆解与相关性打分)         |
+--------------------------------------+   +-------------------------------+
```

### 1.1 四类节点职责总览

| 节点 | 存放的系统与数据 | 实际运行的模型 / 引擎 |
|---|---|---|
| **`mac2`**（Apple M3 Ultra / 32 核 / 512 GiB / macOS 26.4.1） | `PaperPipe-V2` 主程序与文献库（`~/Documents/rag/PaperPipe-V2/`）、独立 `cane-daily` OA 日更库与 SSH 中继配置（`~/.config/paperpipe-v2/`）、macOS Keychain 密钥 | 纯 Python 3.13.12 引擎 + 本地 CPU `pymupdf4llm` 解析 + Patchright 驱动本机 **Google Chrome 158**（不跑本地 LLM） |
| **`linux5`**（下游知识库宿主机） | 下游接收端 `CropCanon` 新版服务（`:19522`），存放由 `cane-daily` 推送进入的「甘蔗论文」知识库文档 | 无 `PaperPipe` 进程；`mac2` 仅通过专用受限 SSH 转发与单库绑定 Key 投递文件 |
| **云端 LLM 接口**（在 `config/llm.json` 指定端点） | 无持久化业务文献库（仅传递检索词、标题与摘要进行打分与计划生成） | `deepseek/deepseek-v4.1-flash`（可通过 `config/llm.json` 或环境变量切换任意 OpenAI 兼容模型） |
| **本地 Windows 开发机** | Git 源码仓库 `PaperPipe-V2/`、开发测试与文档 | 无线上常驻服务或生产数据 |

### 1.2 `mac2` PaperPipe-V2 服务、守护进程与端口明细

三项常驻/定时任务均以用户级 **`Aqua` 桌面会话 LaunchAgent** 运行（位于 `~/Library/LaunchAgents/`），确保主工作台有头 Chrome 可正常渲染于桌面窗口服务中：

| LaunchAgent Label | 运行策略与端口 | 启动入口与关键环境 | 日志与数据位置 |
|---|---|---|---|
| **`local.paperpipe.v2`** | `Aqua` / `RunAtLoad` / `KeepAlive`；监听 **`*:8766`** | `.venv/bin/paperpipe serve --host 0.0.0.0 --port 8766 --home ~/Documents/rag/PaperPipe-V2`；加载 `OPENALEX_API_KEY_FILE` | 错误日志：`~/.config/paperpipe-v2/logs/local.paperpipe.v2.err`<br>主数据：`~/Documents/rag/PaperPipe-V2/data/` |
| **`local.paperpipe.cropcanon`** | `Aqua` / `RunAtLoad` / `KeepAlive`；仅监听 **`127.0.0.1:29522`** | `python3.13 -IB ~/.config/paperpipe-v2/ssh/relay.py`（固定转发至 `linux5:19522`） | 错误日志：`~/.config/paperpipe-v2/logs/local.paperpipe.cropcanon.err`<br>SSH 密钥：`~/.config/paperpipe-v2/ssh/` |
| **`local.paperpipe.daemon`** | `Aqua` / `RunAtLoad` / **`StartInterval=300`**（每 5 分钟） | `.venv/bin/paperpipe daemon --once --cropcanon --limit 3 --home ~/Documents/rag/PaperPipe-V2`；读取 `config/cropcanon_targets.json`，受 `.daemon.lock`、CARSI 窗守卫、每 5 分钟小批节流与 `title_keywords` 强过滤保护 | 标准/错误日志：`~/.config/paperpipe-v2/logs/local.paperpipe.daemon.{out,err}`<br>共享主数据：`~/Documents/rag/PaperPipe-V2/data/` |

### 1.3 数据目录、配置与密钥存放边界（实测盘点 `2026-12-15`）

| 路径 | 当前规模 / 状态 | 用途与安全要求 |
|---|---|---|
| `~/Documents/rag/PaperPipe-V2/data/paperpipe.db` | `212 KiB`（34 篇 `archived`，FTS5 同步） | 主工作台文献索引、主题、队列与运行记录 |
| `~/Documents/rag/PaperPipe-V2/data/library/` | `232 MiB` | 标准化四件套归档（`paper.pdf`、`paper.md`、`metadata.json`、`citation.bib`） |
| `~/Documents/rag/PaperPipe-V2/data/browser_profiles/` | `218 MiB`（`carsi/` 与 `webvpn/` 物理分离） | Patchright 持久化浏览器配置与 `.paperpipe_session_cookies.json` 18 小时会话快照 |
| `~/Documents/rag/PaperPipe-V2/data/cookies/` | `28 KiB`（86 条有效 CARSI/IdP Cookie） | 只读导出的跨站 CARSI/WebVPN Cookie（严禁提交至 Git） |
| `~/Documents/rag/PaperPipe-V2/config/llm.json` | 非敏感配置文件 | 存放 `<LLM_BASE_URL>`、`model`、`keychain_service`（严禁写入明文 API Key） |
| macOS Keychain（`paper-download-llm-api-key`） | 加密凭据 | 主工作台 LLM API Key（代码亦支持环境变量 `AI_API_KEY` / `PAPERPIPE_API_KEY`） |
| `~/.config/paperpipe-v2/openalex.key` | `0600` 受限文件 | OpenAlex API Key（供 `v2` 与 `cane-daily` 提升发现与 Content 配额） |
| `~/Documents/rag/PaperPipe-V2/config/cropcanon_targets.json` | `0600` 多库映射 | 绑定 `topic_slug -> kb_id`（只读引用 `binding.json` 中 `key`、`allow_institutional: true`、`daily_cap: 0` / `oa_daily_cap: 0` 无日上限、`title_keywords` 标题强过滤 + `verify_body: true`） |
| `~/.config/paperpipe-v2/cane-daily/` | `71 MiB`（历史只读备份） | 已退役旧 `cane-daily` 的历史库与 `binding.json` 凭据源文件（`0600`），保留勿删 |
| `~/.config/paperpipe-v2/backups/` | 历史切换备份 | 保留升级前快照（含 `before-c9d4a1b/` 数据库与旧代码备份） |

### 1.4 严禁触碰的共存禁区与安全红线

1. **旧版 `PaperPipe-V1` 对照兜底栈（零触碰）**：`~/Documents/rag/paper_download/` 及 `:8765` 端口监听进程完整保留，维护 V2 时严禁修改其目录、数据库或终止其进程。
2. **同机 `CropCanon` 支撑服务（零触碰）**：`~/cropcanon-embed/`（`:18181` 嵌入、`:18182` 重排）、`local.cropcanon.opencode-relay`（`:29625`）、`local.cropcanon.ocr-relay`（`:29624`）。
3. **本机其他常驻服务与用户代理软件（严格只读）**：`llama-server`（`:18080`）、`LM Studio`（`:41343`）、`exo`（`:52415`）、`plant3d_cluster` 及用户代理软件（`127.0.0.1:7890`）。**严禁执行停止、重启、卸载用户代理或修改 `scutil`/系统网络配置的操作**；网络排查一律仅使用只读命令。
4. **CARSI 与合规红线**：
   - 严守广西大学 CARSI 官方服务时间窗 **`07:00–23:00`（Asia/Shanghai）**，窗外自动延后不盲重试；
   - 严禁同时混用 CARSI 与 WebVPN（已由 `.auth_channel.lock` 与双 Profile 物理隔离）；
   - 严禁给 `cane-daily` 开启机构浏览器捕获或允许推送非 OA 论文至 `CropCanon`；
   - 严禁绕过 Cloudflare/Turnstile 验证码，严禁引入非 MIT 许可上游代码。

---

## 二、日常使用操作指南（科研人员 & 管理员）

### 2.1 Web 科研工作台（`http://<mac2-host>:8766`）

- **单篇获取（「文献库」页）**：直接粘贴 DOI、国际出版商文章/电子书章节链接、或广西大学中文库/报刊链接（CNKI、万方、人大复印、超星/汇雅电子书、EBSCO 报纸等），后台自动完成 OA 竞速 → 机构浏览器捕获 → PDF 校验 → Markdown 解析四件套归档。
- **主题发现（「发现」页）**：输入自然语言科研需求，LLM 生成检索计划与相关性评分，PaperPipe 基于 `venue-ranks.json` 核验顶刊顶会并自动拉取全文；可一键保存为持续订阅。
- **机构登录与前台接管（「待处理角标」）**：
  - 仅当目标站点确需人工统一身份认证、短信 2FA 或 Cloudflare 勾选时才进入待办角标；
  - 因 `local.paperpipe.v2` 运行在 `mac2` 桌面 **`Aqua` 会话** 中，有头 Chrome 遇到验证页会自动 `bring_to_front()` 弹到前台；在 `mac2` 屏幕完成一次认证或轻点一次验证框后，工作台在原标签页继续截获 PDF 并将 Cookie 持久化保存 18 小时。

### 2.2 两种机构登录方式（推荐配合日常使用）

| 方式 | 适用场景 | 操作步骤 |
|---|---|---|
| **方式 A：温热日常 Chrome 无损接管（最省事）** | 你日常已在 `mac2` 的 Chrome 中登录广西大学 CARSI / 通过 Cloudflare | 在日常 Chrome 地址栏打开 `chrome://inspect/#remote-debugging` 允许远程调试；`PaperPipe-V2` 通过 `DevToolsActivePort` 自动发现并复用登录态（仅关闭自建标签页，绝不改动你的个人标签与 Cookie） |
| **方式 B：V2 独立持久化 Chrome 登录（18 小时跨重启有效）** | 不希望开启日常浏览器远程调试 | 在 `mac2` 桌面终端（或工作台登录按钮）运行 `paperpipe auth login --url https://fsso.cnki.net/`，自动选好「广西大学」停在 `idp.gxu.edu.cn`，完成一次统一身份认证即可跨站通用 Springer、IEEE、知网、人大复印、超星等 |

### 2.3 高频 CLI 命令速查（在 `~/Documents/rag/PaperPipe-V2` 下执行）

```bash
# 1) 环境、权限、代理与时间窗体检
PAPERPIPE_HOME="$PWD" uv run paperpipe doctor
PAPERPIPE_HOME="$PWD" uv run paperpipe auth status

# 2) 查看广西大学官方 38 项活跃资源与 9 项 2026 停订清单
PAPERPIPE_HOME="$PWD" uv run paperpipe library gxu --type all
PAPERPIPE_HOME="$PWD" uv run paperpipe library gxu --type ebook
PAPERPIPE_HOME="$PWD" uv run paperpipe library gxu --type newspaper
PAPERPIPE_HOME="$PWD" uv run paperpipe library gxu --type discontinued

# 3) 交互式触发一次广西大学 CARSI 登录或单篇实测
PAPERPIPE_HOME="$PWD" uv run paperpipe auth login --url https://fsso.cnki.net/
PAPERPIPE_HOME="$PWD" uv run paperpipe auth test-carsi 10.1109/tcst.2015.2432155

# 4) 单篇下载（桌面有头可接管模式）与主题运行
PAPERPIPE_HOME="$PWD" uv run paperpipe fetch --doi 10.1007/s11104-026-09204-0 --headed
PAPERPIPE_HOME="$PWD" uv run paperpipe run <topic_slug> --headed

# 5) 检查上游 5 仓版本并执行 MIT 许可证硬门禁
uv run paperpipe upstream check

# 6) 无损只读导入 PaperPipe-V1 历史文献库（不重复下载）
PAPERPIPE_HOME="$PWD" uv run paperpipe import-v1 ~/Documents/rag/paper_download/data/library
```

### 2.4 MCP 智能体接入

```bash
# 校验 11 个 paperpipe_* MCP 工具自检通过
PAPERPIPE_HOME=~/Documents/rag/PaperPipe-V2 uv run paperpipe mcp --check
# 以 stdio 方式启动 MCP Server（供 Claude Desktop / Codex / Antigravity 等客户端挂载）
PAPERPIPE_HOME=~/Documents/rag/PaperPipe-V2 uv run paperpipe mcp
```

---

## 三、常规运维与巡检 SOP

### 3.1 一键 `mac2` 全栈健康巡检命令

```bash
# 在 mac2 执行只读全量巡检（不修改任何服务或代理）
echo "=== 1. LaunchAgents 状态 ==="
for svc in local.paperpipe.v2 local.paperpipe.cropcanon local.paperpipe.daemon; do
  launchctl print "gui/$(id -u)/$svc" 2>&1 | grep -E "state =|pid =|last exit code =" | sed "s/^/[$svc] /"
done

echo "=== 2. 端口监听（核对 8766 / 29522 / 8765 共存） ==="
lsof -nP -iTCP -sTCP:LISTEN | grep -E ":8766|:29522|:8765"

echo "=== 3. V2 HTTP 接口体检 ==="
curl -sS http://127.0.0.1:8766/api/health; echo ""
curl -sS http://127.0.0.1:8766/api/auth/status; echo ""

echo "=== 4. 主实例 daemon 最新运行记录与错误日志体积 ==="
tail -n 40 ~/.config/paperpipe-v2/logs/local.paperpipe.daemon.out
ls -lh ~/.config/paperpipe-v2/logs/local.paperpipe.*.err
```

### 3.2 服务启停与安全热重启

> **注意**：务必使用 `launchctl kickstart -k gui/$(id -u)/<label>` 让服务保持在桌面 **`Aqua` 会话** 中重启；避免通过 `ssh` 裸启带界面 Chrome（否则进程落在 `Background` 无窗口域，桌面不可见）。

```bash
# 安全热重启主 Web 工作台（mac2:8766）
launchctl kickstart -k "gui/$(id -u)/local.paperpipe.v2"

# 安全热重启 CropCanon SSH 转发中继（127.0.0.1:29522）
launchctl kickstart -k "gui/$(id -u)/local.paperpipe.cropcanon"

# 手动立即触发一轮主实例 daemon 轮询（受 .daemon.lock 保护不会并发冲突）
launchctl kickstart "gui/$(id -u)/local.paperpipe.daemon"

# 停用某项 LaunchAgent（如需临时下线，不删除 plist 文件）
# launchctl bootout "gui/$(id -u)/local.paperpipe.daemon"
# 重新加载：
# launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/local.paperpipe.daemon.plist
```

### 3.3 主实例 CropCanon 推送暂停与恢复

主实例 `CropCanonFileSink` 支持无停机控制开关（在不中断本地文献采集与已上传回读 `GET` 的前提下暂停新文件 `POST`）：

```bash
# 暂停向 CropCanon 推送新 PDF（本地采集与已上传回读照常运行）
touch ~/Documents/rag/PaperPipe-V2/data/.cropcanon_send.paused

# 恢复向 CropCanon 推送（移走标记文件或重命名留痕）
mv ~/Documents/rag/PaperPipe-V2/data/.cropcanon_send.paused \
   ~/Documents/rag/PaperPipe-V2/data/.cropcanon_send.resumed-$(date +%Y%m%dT%H%M%S)
```

### 3.4 凭据轮换与可选密钥配置

- **LLM API Key 轮换（macOS Keychain）**：
  ```bash
  security add-generic-password -U -a "$USER" -s "paper-download-llm-api-key" -w "<NEW_API_KEY>"
  launchctl kickstart -k "gui/$(id -u)/local.paperpipe.v2"
  ```
- **模型或端点切换**：编辑 `~/Documents/rag/PaperPipe-V2/config/llm.json`（只写 `base_url`、`model`、`keychain_service`，严禁写明文 Key），随后 `launchctl kickstart -k` 热重启即可生效。
- **OpenAlex Key 轮换**：更新 `~/.config/paperpipe-v2/openalex.key`（保持权限 `chmod 600`），重启 `local.paperpipe.v2`；`cane-daily` 下次轮询（5 分钟内）自动生效。
- **可选 Elsevier 直通（校园/VPN 绕开浏览器）**：在运行环境中注入 `ELSEVIER_API_KEY` 后，Elsevier 论文自动优先尝试 MIT `FULL XML -> object-eid -> MAIN PDF` 直通。

---

## 四、数据备份、升级发版与回滚 SOP

### 4.1 关键状态冷备命令（不中断服务，SQLite 在线一致快照）

```bash
BK_DIR=~/.config/paperpipe-v2/backups/manual-$(date +%Y%m%d-%H%M%S)
mkdir -p "$BK_DIR"

# 1) SQLite 在线一致备份（主库 + cane-daily 独立库）
sqlite3 ~/Documents/rag/PaperPipe-V2/data/paperpipe.db ".backup '$BK_DIR/paperpipe.db'"
sqlite3 ~/.config/paperpipe-v2/cane-daily/data/paperpipe.db ".backup '$BK_DIR/cane_daily.db'"

# 2) 配置与 LaunchAgent 模板留档（不含浏览器大缓存与个人明文凭据）
cp ~/Documents/rag/PaperPipe-V2/config/llm.json "$BK_DIR/llm.json"
cp ~/Library/LaunchAgents/local.paperpipe.*.plist "$BK_DIR/"

# 3) 如需全量文献四件套备份（约 232 MiB + 71 MiB）
tar -czf "$BK_DIR/library_all.tar.gz" \
  -C ~/Documents/rag/PaperPipe-V2/data library \
  -C ~/.config/paperpipe-v2/cane-daily/data library
```

### 4.2 标准升级发版流程（本地验证 → 远端同步 → `mac2` 零中断更新）

```bash
# [步骤 1：本地开发机] 静态检查、双套回归与合规扫描
uv run ruff check --isolated --select E,F,W --ignore E501 paperpipe tests
PAPERPIPE_RUN_BROWSER=1 uv run pytest -q tests/test_carsi_sso_gxu_and_upstream.py tests/test_browser_capture_and_cdp.py
uv run pytest -q -m "not live and not browser"

# [步骤 2：经确认后推送远端]
git push origin main

# [步骤 3：mac2 同步与热重启]（支持直拉 GitHub 或 git bundle 离线快进）
cd ~/Documents/rag/PaperPipe-V2
git fetch origin && git pull --ff-only origin main
# 若 pyproject.toml / uv.lock 有依赖变动再执行：uv sync --extra dev
uv run --extra dev pytest -q -m "not live and not browser"
launchctl kickstart -k "gui/$(id -u)/local.paperpipe.v2"
sleep 2 && curl -sS http://127.0.0.1:8766/api/health
```

### 4.3 快速回滚方法

- **代码快速回滚**：
  ```bash
  cd ~/Documents/rag/PaperPipe-V2
  git log --oneline -5
  git checkout --detach <LAST_GOOD_SHA>   # 或在确认后创建 revert 提交
  launchctl kickstart -k "gui/$(id -u)/local.paperpipe.v2"
  ```
- **数据库回滚**：先 `launchctl bootout "gui/$(id -u)/local.paperpipe.v2"` 停服，将当前 `paperpipe.db` 备份改名后，从 `~/.config/paperpipe-v2/backups/<snapshot>/paperpipe.db` 拷回原位，再 `bootstrap` 拉起验证 `/api/health`。

### 4.4 上游 MIT 仓定期合规跟进 SOP

1. 运行 `uv run paperpipe upstream check` 检查 5 个追踪上游仓版本与门禁判定；
2. **仅对 `license_gate == "ALLOWED_MIT"` 且 `up_to_date == false` 的仓库**审阅 commit 差异；遇到 `BLOCKED_LICENSE`（如 `PaperSearch > v0.6.1`）立即跳过、严禁阅读其源码；
3. 按 clean-room 方式合入改进并补齐回归测试后，同步更新 [`docs/UPSTREAM_SYNC.md`](../UPSTREAM_SYNC.md) 与 [`THIRD_PARTY_NOTICES.md`](../../THIRD_PARTY_NOTICES.md)。

---

## 五、常见故障排查速查表

| 现象 | 优先排查原因 | 处理步骤 |
|---|---|---|
| `/api/auth/status` 显示 `window_allowed: false` / `ready_for_browser_carsi: false` | **正常时间窗护栏**：当前已超出广西大学 CARSI `07:00–23:00`（Asia/Shanghai）服务窗口 | 窗外仅执行 OA 渠道；待次日 `07:00 CST` 自动开放（`next_open_at` 字段给出精确时间） |
| 经 SSH 跑 `paperpipe auth login` 在 `mac2` 桌面看不到 Chrome 窗口 | 原始 SSH 子进程落在 macOS `Background` 无窗口域，无法附着桌面 WindowServer | 直接在 `mac2:8766` 网页工作台点击登录（原生运行在 `Aqua` 域），或在 `mac2` 本地图形终端执行命令 |
| Elsevier / ACS 停在 `cloudflare_or_bot_challenge` | 代理出口 IP 触发 Cloudflare Turnstile 真人验证（V2 严禁自动绕过验证码） | 在 `mac2:8766` 桌面会话等标签自动切前台后轻点一次验证框（保存 `cf_clearance`），或开启日常 Chrome `chrome://inspect/#remote-debugging` 温热接管，或配置 `ELSEVIER_API_KEY` |
| 报错 `AuthChannelConflictError`（锁冲突） | 试图同时启用 CARSI 与 WebVPN，触发 `.auth_channel.lock` 互斥保护 | 等待当前通道任务结束，或用 `curl -s http://127.0.0.1:8766/api/auth/status` 检查 `active_lock` 持有者 PID |
| 知网 `fsso.cnki.net` 连接超时或国内库走代理失败 | 校外网络对知网 FSSO 偶发超时，或自定义代理未绕过国内域名 | V2 已默认将全部中文库域名加入 `DEFAULT_CN_NO_PROXY` 且 CNKI 自动在 `CARSI ↔ WebVPN ↔ 个人漫游` 间降级；只读排查 `scutil --proxy`（严禁重启用户代理） |
| `cane-daily` 报 `ConnectionError` 或推送卡住 | `local.paperpipe.cropcanon`（`127.0.0.1:29522`）SSH 隧道断连或 `linux5:19522` 不可达 | 1) 检查 `lsof -nP -iTCP:29522`；2) 执行 `launchctl kickstart -k "gui/$(id -u)/local.paperpipe.cropcanon"`；3) 确认 `linux5:19522` 在线 |
| `cane-daily` 日志连续显示 `delivery_paused: true` | 存在人工暂停标记文件 `~/.config/paperpipe-v2/cane-daily/send.paused` | 确认 `CropCanon` 接收端可正常入库后，按第 3.3 节移走 `send.paused` 恢复推送 |
| 某篇甘蔗论文已下载但在 `cane-daily` 被标 `quarantined` | 命中防污染护栏：`already_present`（CropCanon 已存在同 DOI/SHA256）、`nonfinal_version`（预印本/接收稿）或 `body_mismatch`（补充材料/非终稿正文） | **正常质检行为**，保护下游知识库不被重复或预印本污染；无需干预 |
| 粘贴广西大学某数据库链接提示“2026 已停订” | 命中广西大学图书馆 2025-09-05 停订公示（如可知、PNAS 订阅、World Library、RESSET 等 9 项） | 自动改走合法 OA 渠道（如存在 OA 版本），不再无效触发 CARSI 登录 |
| 网页工作台显示过期未解决的机构认证角标 | 此前登录任务超时遗留 `auth_queue` 记录 | 在工作台点击解决，或调用 `curl -sS -X POST -H "Origin: http://127.0.0.1:8766" http://127.0.0.1:8766/api/auth/queue/<task_id>/resolve` 清理 |
