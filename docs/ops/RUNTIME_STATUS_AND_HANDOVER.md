# PaperPipe-V2 现网运行情况与成品直接交接说明

> **快照核验时间**：`2026-12-15 09:55 CST` ｜ **线上代码版本**：`main @ cad7042`（GitHub / 本地 / `mac2` 三端一致）  
> **适用对象**：直接接手现网成品并继续使用/值守的科研或运维人员（**无需重新部署或迁移，当前已在 `mac2` 稳定在线运行**）  
> **延伸文档**：[完整开发演进记录](../DEVELOPMENT_RECORD.md) · [生产部署与深度维护手册](OPERATIONS_AND_MAINTENANCE_MANUAL.md) · [运维文档总索引](README.md)

---

## 一、一页总览：系统现在是什么状态？

**结论：`PaperPipe-V2` 成品已在 `mac2` 完整部署并进入无人值守稳态运行，已与下游 `CropCanon`（`linux5:19522`「甘蔗论文」库）正式联通并完成停旧切流；接手方无需做任何迁移、装机或重新配置，直接打开浏览器工作台即可使用。**

| 核验维度 | 当前现网实测状态（`2026-12-15 09:55 CST`） |
|---|---|
| **运行宿主机** | `mac2`（Apple M3 Ultra / 32 核 / 512 GiB 统一内存 / macOS 26.4.1 / Python 3.13.12 / Chrome 158） |
| **Web 工作台入口** | `http://<mac2-host>:8766`（`local.paperpipe.v2`，`HTTP 200`，LLM 密钥与模型 `deepseek/deepseek-v4.1-flash` 就绪） |
| **后台自动采集推送** | `local.paperpipe.daemon` 已连续运行 **98 次**，`last exit code = 0`，错误日志 **`0 B`**；最近一次心跳 `09:51:05 CST`（`ok: true`, `errors: []`） |
| **CropCanon 加密隧道** | `local.paperpipe.cropcanon` 持续监听 `127.0.0.1:29522` → `linux5:19522`，错误日志 **`0 B`** |
| **旧独立脚本状态** | 旧版 `local.paperpipe.cane-daily` 已正式卸载归档（`UNLOADED`），无双跑冲突；其历史目录与 `binding.json` 原样保留只读 |
| **广西大学 CARSI 状态** | `window_allowed: true`（`07:00–23:00 CST`），`ready_for_browser_carsi: true`，持久化 Profile 存活 **95 条**跨站 CARSI/IdP Cookie |
| **当前主库规模** | 共 `111` 条记录：**`61` 篇已归档**（`cane-daily` 27 篇 + `icaps2027-crop-pcc` 32 篇 + `sugarcane-smart-ag` 2 篇）、`39` 篇已初筛剔除、`7` 篇待人工点击、`3` 篇失败、`1` 篇无机构权限 |
| **CropCanon 同步账本** | **`21` 篇 `ready`（已解析启用）**；自动拦截隔离 `6` 篇（`title_mismatch` 2 篇、`body_mismatch` 3 篇、`parse_risk` 1 篇），**`icaps2027-crop-pcc` 0 混入** |
| **磁盘占用** | 主数据目录 `~/Documents/rag/PaperPipe-V2/data/` 共 **`641 MiB`**（文献四件套 `319 MiB`、浏览器 Profile `234 MiB`）；配置与历史备份 `~/.config/paperpipe-v2/` 共 **`75 MiB`** |

---

## 二、现在已经自动在跑的服务与每日工作流

### 2.1 `mac2` 上的 3 个现网常驻/定时任务（均为 `Aqua` 桌面会话）

| 服务标识（LaunchAgent） | 端口 / 频率 | 当前职责 | 日志位置 |
|---|---|---|---|
| **`local.paperpipe.v2`** | **`*:8766`**（常驻） | 提供 Web 科研工作台、REST API、单篇下载、主题发现与机构登录接管 | `~/.config/paperpipe-v2/logs/local.paperpipe.v2.err` |
| **`local.paperpipe.daemon`** | **每 5 分钟**（`StartInterval=300`） | 定时执行 `cane-daily` 采集、小批下载（每次 `--limit 3`）、自动回读与推送至 `CropCanon` | `~/.config/paperpipe-v2/logs/local.paperpipe.daemon.{out,err}` |
| **`local.paperpipe.cropcanon`** | **`127.0.0.1:29522`**（常驻） | 固定受控 SSH 回环隧道，仅把本地 `29522` 转发至 `linux5:19522` 接收端 | `~/.config/paperpipe-v2/logs/local.paperpipe.cropcanon.err` |

### 2.2 后台 `cane-daily` 自动流水线现行策略

当前已启用自动化订阅 `cane-daily`（`甘蔗文献自动采集（OA+CARSI）`），定向投递至 `CropCanon` 正式库 **`甘蔗论文`**（`kb_id: 51ed73b6-d244-4821-a454-38239613e8d0`）：

1. **每日发现与节流**：每 24 小时从 OpenAlex + Crossref 检索近 7 天新发表甘蔗文献；每 5 分钟小批拉取与回传（`--limit 3`），**不设每日总数上限**（`daily_cap=0`），既持续完整入库又防止触发出版社频控或打满下游解析队列。
2. **双层标题强过滤（防漂移）**：强制要求论文标题命中甘蔗核心词（`sugarcane` / `sugar cane` / `saccharum` / `甘蔗` / `cana-de-açúcar` 等），在发现/续抓前置阶段与投递闸门双层拦截仅正文顺口提及甘蔗的离题论文。
3. **24 小时分时下载（`CarsiWindowGuard`）**：
   - **`07:00–23:00 CST`**：同时执行公开 OA 与广西大学 CARSI 机构下载（如 *Sugar Tech*、*BMC Plant Biology*、Springer、IEEE 等）；
   - **`23:00–次日 07:00 CST`**：仅执行公开 OA 抓取与已上传文档回读，付费篇自动挂起为 `deferred_window`，次日 `07:00 CST` 自动续抓。
4. **多 Topic 硬隔离**：另一个现存 Topic `icaps2027-crop-pcc`（32 篇跨作物点云补全论文）未绑定至「甘蔗论文」库，**绝不会混推**；后续如需对接其他独立知识库，仅需在 `config/cropcanon_targets.json` 追加一条 `(topic, kb_id, api_key)` 配置即可，无需改代码。

---

## 三、接手人零门槛日常使用说明

### 3.1 直接用 Web 科研工作台（`http://<mac2-host>:8766`）

- **查/下任意单篇文献、电子书或报刊**：在「文献库」输入框直接粘贴 DOI、外文出版商文章/电子书章节链接，或广西大学图书馆中文库/报刊链接（知网、万方、人大复印、超星/汇雅电子书、EBSCO 外文报纸等），系统自动归档为四件套（`paper.pdf`、`paper.md`、`metadata.json`、`citation.bib`）。
- **按研究方向自动找顶刊顶会论文**：在「发现」页输入一句中文或英文科研需求，模型自动拆解检索并筛选下载，可一键保存为持续订阅。
- **遇到「待处理角标」（机构登录或 Cloudflare 人机勾选）**：
  - 当前 `mac2` 持久化 Profile 已有 95 条有效 CARSI Cookie，知网、Springer、IEEE、人大复印、超星均可 **0 点击自动下载**；
  - 若 CARSI 会话过期（通常约 18 小时后）或 Elsevier/ACS 弹出 Cloudflare 真人验证框，系统运行在 `mac2` 桌面 `Aqua` 会话中会自动把验证标签切到前台，在 `mac2` 屏幕完成一次登录或轻点一次验证框即可自动续抓；
  - **更省事的替代方式**：在 `mac2` 日常 Chrome 地址栏打开 `chrome://inspect/#remote-debugging` 勾选允许远程调试，`PaperPipe-V2` 会自动无损借用你日常 Chrome 的登录态（只关自建标签页，不动你的个人标签与 Cookie）。

### 3.2 只读查看今天自动抓了/推了什么（3 条直接可用命令）

```bash
# 1) 一眼看主服务、CARSI 窗口与持久化 Cookie 状态
curl -sS http://127.0.0.1:8766/api/health; echo ""
curl -sS http://127.0.0.1:8766/api/auth/status; echo ""

# 2) 看最近一次 5 分钟后台守护进程运行结果
tail -n 40 ~/.config/paperpipe-v2/logs/local.paperpipe.daemon.out

# 3) 查看广西大学 38 项可用期刊/电子书/报刊与 9 项 2026 停订清单
cd ~/Documents/rag/PaperPipe-V2 && PAPERPIPE_HOME="$PWD" uv run paperpipe library gxu --type all
```

---

## 四、接手人必须记住的凭据有效期与运维边界

### 4.1 凭据位置与到期提醒（重要）

| 凭据 / 配置 | 存放位置（仅在 `mac2` 本地，未入 Git 仓库） | 有效期与维护方式 |
|---|---|---|
| **CropCanon 推送 API Key**（`paperpipe-cane-daily-p04`） | `~/.config/paperpipe-v2/cane-daily/binding.json`（`0600`，由 `config/cropcanon_targets.json` 只读引用） | **到期日：`2027-01-11 20:01:35 CST`**；到期前在 CropCanon 管理端重签同库（`51ed73b6-d244-4821-a454-38239613e8d0`）`ingest+retrieve` 权限 Key 并更新该 JSON 中 `key` 字段即可 |
| **LLM API Key** | macOS Keychain（服务名 `paper-download-llm-api-key`）；端点与模型见 `config/llm.json` | 如需换 Key，执行 `security add-generic-password -U -a "$USER" -s "paper-download-llm-api-key" -w "<NEW_KEY>"` 后热重启 `local.paperpipe.v2` |
| **OpenAlex API Key** | `~/.config/paperpipe-v2/openalex.key`（`0600`） | 替换文件内容并保持 `chmod 600` 即可 |
| **广西大学 CARSI 登录态** | `~/Documents/rag/PaperPipe-V2/data/browser_profiles/carsi/` | 单次登录约 18 小时有效，仅在 `07:00–23:00 CST` 服务窗可用；过期后在工作台或 `mac2` 终端执行 `paperpipe auth login --url https://fsso.cnki.net/` 重登一次 |

### 4.2 最常用的 3 条运维操作（平时零维护，有需要时直接用）

```bash
# 1) 暂停向 CropCanon 推送新论文（不停止本地采集与已上传回读）
touch ~/Documents/rag/PaperPipe-V2/data/.cropcanon_send.paused

# 2) 恢复向 CropCanon 推送
mv ~/Documents/rag/PaperPipe-V2/data/.cropcanon_send.paused \
   ~/Documents/rag/PaperPipe-V2/data/.cropcanon_send.resumed-$(date +%Y%m%dT%H%M%S)

# 3) 异常时安全热重启 Web 工作台或 SSH 转发隧道（保持在 Aqua 桌面会话）
launchctl kickstart -k "gui/$(id -u)/local.paperpipe.v2"
launchctl kickstart -k "gui/$(id -u)/local.paperpipe.cropcanon"
```

### 4.3 严禁触碰的同机共存禁区

`mac2` 上还同时运行着 CropCanon 的向量/重排/中继服务与其他常驻工具，接手运维 `PaperPipe-V2` 时**请勿触碰以下进程、端口与目录**：

- **旧版 `PaperPipe-V1` 对照兜底栈**：`~/Documents/rag/paper_download/` 及端口 `:8765`；
- **`CropCanon` 本地向量与受控中继**：`~/cropcanon-embed/`（`:18181` 嵌入、`:18182` 重排）、`local.cropcanon.opencode-relay`（`127.0.0.1:29625`）、`local.cropcanon.ocr-relay`（`127.0.0.1:29624`）；
- **其他本机常驻服务与用户网络代理**：`llama-server`（`:18080`）、`LM Studio`（`:41343`）、`exo`（`:52415`）、`plant3d_cluster` 及系统代理（`127.0.0.1:7890`，排查网络一律只读，严禁启停或改代理配置）；
- **历史备份目录**：`~/.config/paperpipe-v2/cane-daily/`（内含现网仍在引用的 `binding.json`，**切勿删除**）。

---

## 五、如实披露的当前边界（接手方须知）

1. **Elsevier / ACS 人机验证需人工勾选**：合规红线严禁自动绕过 Cloudflare Turnstile，目前 `cane-daily` 中 `7` 篇处于 `needs_human_auth` 的 Elsevier/外文论文需在 `mac2` 桌面窗口点一次验证框（或开启日常 Chrome 远程调试无缝复用，或选配免费 `ELSEVIER_API_KEY` 走校园直通）。
2. **广西大学停订与试用库规则**：9 项 2026 停订数据库（可知、PNAS 订阅、World Library、RESSET 等）系统已自动预警并仅走合法 OA；试用数据库按学校规定走 WebVPN（`vpn.gxu.edu.cn`，人工短信 2FA），且 CARSI 与 WebVPN 严禁混用（系统已通过文件锁与双 Profile 物理隔离）。
3. **长期上游更新与合规门禁**：如需跟进上游开源文献工具改进，统一运行 `uv run paperpipe upstream check`，**仅允许吸收门禁判定为 `ALLOWED_MIT` 的更新**，严禁引入强传染许可或非合法下载源。
