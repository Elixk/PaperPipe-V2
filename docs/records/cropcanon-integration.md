# PaperPipe-V2 接入 CropCanon：从 mac2 发一份论文

发送端在 mac2，接收端是 linux5 的 CropCanon 新版实例。首次联调请用**独立的 PaperPipe 数据目录、专用订阅和 CropCanon 测试库**。不要直接对现有 34 条归档或正式甘蔗论文库启用。发送端不需要 Linux 数据库、对象存储或管理员凭据。接收端的操作范围见[交接提示词](cropcanon-agent-prompt.md)。

## 2026-12-12 接入验证记录

初次在 mac2 的临时目录运行更新后的 PaperPipe，132 项测试通过（含 2 项真实浏览器及 4 项公开联网测试），Ruff 检查通过。以 12 月 6–12 日为发表窗口实测：Crossref 分页返回 23 条，OpenAlex 匿名请求返回 HTTP 429，已保留 Crossref 结果并报告窗口不完整。授权后的复测见下文 P0-2。

从中选择 5 篇尝试公开全文获取，3 篇 PDF 首页的标题及 DOI 均匹配，另外两个直链复查分别为 403、连接错误。第一轮向回环地址的模拟接收端发送 3 份 PDF，逐篇核对内容和来源。重启发送进程后只发 3 次 GET，第三轮没有重复 POST。

### 双机隔离联调（北京时间 19:04–19:08）

第二轮在 mac2 独立目录重新获取这 3 篇公开正文。经临时 SSH 加密隧道连接 linux5 的 `pp-1212-r1`，核对专用凭据只绑定验收库、权限仅 `ingest` 和 `retrieve`。订阅 `cane-daily-test` 预演选中 3 篇，共 17,293,672 字节。`paperpipe cropcanon-sync --limit 3` 用时 3.28 秒，3 篇均获受理。下表耗时按接收端 `processed_at - created_at` 计算，含排队，不含采集和上传；SHA-256 由发送端对原 PDF 计算。

| DOI | 字节 | 受理至解析完成 | 源文件 SHA-256 |
|---|---:|---:|---|
| `10.3390/crops6060125` | 12,935,566 | 95.599 秒 | `e0d825197bbd0c30f9858bb638a01c64530230ba64882b39d360b41bd6e0908c` |
| `10.3389/fpls.2026.1869825` | 3,702,856 | 92.301 秒 | `76d1ca7285dd96a4d9e3ed95c37c858fd3af16bd214a0ebb54b81fb681b29b0a` |
| `10.9734/ajaees/2026/v44i123062` | 655,250 | 84.856 秒 | `411b86fbd9d7cc8acf27497f201e48f9da1a5877eb74139a4e9bec3913239360` |

每轮均启动新发送进程，按持久化回执依次查 3、3、3、1 条，最终均为 `completed`、`enabled`、`parse_risk=false`，发送端均为 `ready`。回读的 DOI、订阅、规范标识和 `paperpipe_sha256` 均匹配。再次运行同步命令，待发 0 条。

另用独立空回执库模拟发送端丢失回执，保留原回执不动。重复 POST 均返回 HTTP 409，发送端逐篇校验冲突响应并取回原文档 ID，后续 3 次 GET 均返回 200。创建时间、解析完成时间均未变化。验收库由 1 份增至 4 份，重放新增 0 份；正式库前后均为 1,256 份、解析完成 1,170 份，未出现本次 3 个 DOI 或测试订阅记录。

接收方在 P0-1 恢复演练中报告三份原件的校验值均匹配。正文切片、向量、关键词与混合召回及风险隔离以接收方独立验收为准。三篇正常样本不能验证异常样本的隔离行为。

### P0-2：授权检索、重试和常驻连接

2026-12-12 在 mac2 复测同一 7 日窗口、同一关键词 `sugarcane`：OpenAlex 两页 60 条，Crossref 23 条，重叠 23 个 DOI。合并后 60 条（58 个唯一 DOI、2 条无 DOI），第二次写入隔离测试库新增 0 条。此次返回完整窗口，不能据此推断所有主题的覆盖率。137 项测试通过，含浏览器与公开联网测试。

在隔离订阅注入一次 HTTP 503 并模拟其他公开来源均不可用。重启后重放同一条真实题录，采用更新的全文链接。即使本轮下载额度已用完，记录仍会排队；下个进程用 3.47 秒取得 13 页正文，SHA-256 与上表第三篇相同，再运行没有重复归档。只有每日窗口重新发现该文献时才将 `oa_not_available` 重新排队；每次轮询不会反复请求失败链接。窗口已经滑过的记录需补查。

桌面登录会话只常驻两个 LaunchAgent：

- `local.paperpipe.v2` 运行工作台 `serve`，保留原有 V2 数据目录与 8766 端口。通过 `OPENALEX_API_KEY_FILE` 指定仓库外的私有文件，使用 [OpenAlex Bearer 认证](https://help.openalex.org/api/authentication/)，不把密钥写进 URL。命令行另行使用时可设置 `export OPENALEX_API_KEY_FILE="$HOME/.config/paperpipe-v2/openalex.key"`。显式传入的密钥和已有 `OPENALEX_API_KEY` 优先。文件缺失或权限过宽时，日检索报告该源配置错误，保留 Crossref 成功结果。
- `local.paperpipe.cropcanon` 使用 `paperpipe/ops/cropcanon_tunnel.py`，只监听 `127.0.0.1:29522`，后续发送端固定使用 `CROPCANON_BASE_URL=http://127.0.0.1:29522`。专用 SSH 身份固定主机公钥，接收机只允许指定来源，使用 [restrict 和强制命令](https://man.openbsd.org/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT) 连接本机 19522，禁用任意命令与端口转发。四个并发请求共用一条 SSH 连接。实测终止专用 SSH 主进程后，1.21 秒恢复首页 200，受保护接口未认证返回 401。若机器地址或主机公钥变更，须重新核验配对；不要关闭主机校验。

检查两个服务：`launchctl print gui/$(id -u)/local.paperpipe.v2`、`launchctl print gui/$(id -u)/local.paperpipe.cropcanon`。服务依赖 macOS 用户已登录、机器唤醒及网络可用。配置和运行日志位于 `~/.config/paperpipe-v2/`，不要把内容复制进项目或提交。按组件停用时使用 `launchctl bootout gui/$(id -u)/<服务标签>`；重新加载对应的 `~/Library/LaunchAgents/<服务标签>.plist` 前先确认端口空闲。还原代码前保留当前 SQLite 一致性快照，不用旧快照覆盖后续新增数据。

上述两个服务均不运行 `daemon`。P0-3 只给独立发送进程提供正式库凭据。P0-4 使用下列专用入口，不复用验收订阅。

### P0-4：甘蔗公开正文每日发送

仅在 mac2 的登录会话运行一个 `local.paperpipe.cane-daily` 用户任务。启动时及每 300 秒执行一次 `python -IB -m paperpipe.ops.cane_daily`，进程退出后由 launchd 等待下轮。非阻塞文件锁排除手动触发与正在运行的任务重叠。不要再运行通用 `daemon --loop`、第二个定时器或手动的 `cropcanon-sync` 来处理这份订阅。

- 独立目录 `~/.config/paperpipe-v2/cane-daily/`（0700），专用 `binding.json`（0600）只由发送进程读取，不写入工作台、启动参数或全局环境。通过已有回环隧道访问固定的「甘蔗论文」，逐轮校验库 ID 和名称。启动前确认凭据仅绑定该库，只有 `ingest`、`retrieve`；密钥轮换不得重建状态库。
- `cane-daily` 每个北京时间自然日首次轮询执行 7 日窗口检索。OpenAlex 与 Crossref 分页合并，按甘蔗题名和公开获取标记筛选，排除接收端初始 DOI 清单。每轮最多下载 3 篇，不允许机构渠道，不调用远端解析或模型。仅发送专用订阅中带公开证据、来源为 `oa:` 且文件摘要与归档一致的正文；前两页须匹配题名和已知 DOI。单页、单独补充材料、已知文件指纹或无法核对身份的文件留在本地，不发出。严格核对可能漏掉没有印刷 DOI 的合法正文。
- 计量单位为一次文件 POST。发送前用 SQLite `BEGIN IMMEDIATE` 对当日额度做条件更新，并在同一事务记录预留。每日上限 20，首次接入把当天已经写入的 PaperPipe 文档计入 `carried`。超时、冲突、进程崩溃后均不退回已预留额度；再次 POST 消耗新额度。状态 GET 不占额度，到限后仍执行。日期按 UTC+8 在预留时计算，重启、重复轮询和更换凭据均不刷新额度。严禁删除或重建 `data/paperpipe.db`；该文件含 `cane_binding`、`cane_budget`、`cane_posts` 和交付回执，缺失即停止。
- 监控专用任务的 `usage`（日期、历史量、已预留次数、剩余量）、`results`（当轮结果）、`states`（累计回执状态）及 `incomplete`（检索缺页）。`ready` 只代表解析启用、无风险标记。恢复旧快照前需与接收端核对当天累计量和在途请求，避免回退额度。暂停时卸载此任务，不停止工作台或共享隧道。

## 接收方先提供什么

| 配置 | 要求 |
|---|---|
| `CROPCANON_BASE_URL` | 仅服务根地址，不附加 /api/v1 或路径。使用证书有效的 HTTPS；HTTP 只接受已受保护隧道的本机回环地址。跨机直连健康检查成功不能代替加密传输。 |
| `CROPCANON_KB_ID` | 由接收方核准的具体库 ID，先测试后正式。 |
| `CROPCANON_API_KEY` | 只允许该库的 ingest 和 retrieve；安全注入到独立发送进程。不放进命令行参数、文档、浏览器、配置示例或日志。 |
| `CROPCANON_TOPIC` | 只发这一个订阅已有及新增的合格归档；订阅必须已启用。首次建议 cane-daily-test。 |

不要把这些凭据注入对外开放的工作台或旧版服务。发送进程使用独立 HTTP 客户端，不跟随重定向，也不继承浏览器登录状态。默认仅选 `oa:` 渠道。确认机构条款允许相应存储与共享、且目标库可见范围符合授权后，才能为这一进程显式设置 `CROPCANON_ALLOW_INSTITUTIONAL=1`；这会允许机构下载和交付 `carsi:`、`webvpn:`、`ezproxy:` 归档。其他来源不自动交付。题录无正文时不创建空知识条目。

## 小批量验证

以下命令供获准后在安装了本次改动的 mac2 环境运行。先设置独立的 `PAPERPIPE_HOME`，从安全配置注入上表变量，确认 `CROPCANON_TOPIC=cane-daily-test`。不要复用已存在的同名订阅；`topic add` 会更新同名配置。首次打开旧库前备份数据库，PaperPipe 会自动为 sync_records 增加 retry_at 和 failures 两列。

```sh
paperpipe topic add --slug cane-daily-test --name '甘蔗' \
  --queries 'sugarcane;sugar cane;Saccharum;甘蔗;cana-de-açúcar' \
  --sources openalex,crossref --lookback-days 7 --max-per-query 50 --max-pages 5 --min-score 4
paperpipe cropcanon-sync --dry-run --limit 3
```

预览只统计当前到期的**本地**归档和状态查询，不请求 CropCanon，也不会预先检索论文。空目录返回 0 属正常。对一个已有合格归档的隔离订阅，执行 `paperpipe cropcanon-sync --limit 3` 可只测发送；若从空订阅开始，执行：

```sh
paperpipe daemon --cropcanon --once --limit 3
# 等至少 30 秒。后续只核查回执或发送仍到期的归档，不重新发现。
paperpipe cropcanon-sync --limit 3
```

`--limit` 是每轮下载和交付各自的上限，不是终生总数。接收方解析未结束时，下一轮仍查同一个 id。确认没有其他待发记录后再重跑，已完成的同一版本不新增 POST。按接收方返回的 id 逐篇核对原文、正文切片、向量和真实检索；这一步需要接收端配合。

## 日常运行

下述通用守护命令仅适用于没有每日硬上限的其他订阅：`paperpipe daemon --cropcanon --loop --limit 10`。不要用它替代上面的甘蔗专用任务。没有 `--cropcanon` 时，原 daemon 不自动发送文件。启动 `paperpipe serve` 只提供工作台，不能代替定时采集。

- 新订阅默认每 24 小时发现一次，按北京时间含当天向前 7 天。每 300 秒检查一次，每轮继续处理已排队的下载、已开放服务时段的待获取正文及到期回执。暂停该订阅可阻止新的自动任务，已发出的请求不会撤回。
- 只在启用 `--lookback-days` 时，OpenAlex 按标题和摘要查文章、综述并排除已标记撤稿；Crossref 用书目关键词查期刊文章。各来源分开分页，每个词每个源最多取每页条数乘以页数上限；日期不确定的记录不冒充当日发表。页数不足或来源失败会报窗口不完整，保留已成功的页。下个发现周期滚动补查；长时间离线需单独补查旧日期。接入细节见 [OpenAlex](https://help.openalex.org/api/searching/) 和 [Crossref](https://www.crossref.org/documentation/retrieve-metadata/rest-api/tips-for-using-the-crossref-rest-api/)。
- 采集进程也要显式设置 `OPENALEX_API_KEY_FILE`，不继承工作台的环境变量。OpenAlex 限流时检查用量并确认实网窗口完整。来源故障不会清除另一来源的结果。没有模型密钥时普通订阅按关键词降级，须抽查相关性；不保证能代替模型评审。
- 需要机构访问时仍遵守 CARSI 07:00–23:00 服务窗。首次登录、会话过期与验证码由人处理，独立浏览器配置不得跨机传输。

## 接口与失败恢复

1. `POST /api/v1/knowledge-bases/{kb_id}/knowledge/file` 使用 X-API-Key 和 multipart/form-data。发送 file、清理过的题名 fileName、channel=api 及字符串字典 metadata。正文必须是资料目录内的 paper.pdf，可读、与归档 SHA-256 相同且不超过 100 MiB。服务端可以规定更小的上限。只发送来源标识与书目字段，不传登录数据、文件路径、下载 URL 或其他附件。
2. HTTP 200 必须有 success=true 及目标库匹配的 data.id。409 必须为 duplicate_file，且库、MD5、大小及可用的 SHA-256 一致才接续已有文档。POST 只算受理。持久化 id 后只调用 `GET /api/v1/knowledge/{id}`。同一内容切换服务地址或库会产生新的交付记录。使用 SSH 隧道时，重连须保持发送端回环地址和端口不变，避免已交付的文件再次上传。
3. `pending` 表示待重试；`parsing` 表示已受理或处理未结束；`ready` 表示回读确认 completed、enabled 且没有风险标记；`quarantined` 是解析隔离。ready 不替代向量与检索实测。终态失败、隔离不自动重复上传。接收方修复后可用 `paperpipe cropcanon-sync --retry-failed --limit 3` 复查；已有 id 的只查询状态。
4. 超时、网络中断、HTTP 408/429/5xx 会记录下一次尝试时间，退避从 30 秒开始，尊重 Retry-After。401/403 先修复授权，413 核对体积限制，其他冲突交人工。切勿通过删除回执来强制重发。若已接收但 POST 响应丢失，重放依赖接收方正确返回重复文件回执。
5. 查看命令输出的 deliveries、errors、runs[].summary 和现有 `GET /api/sinks/records`，按 `cropcanon-file:` 前缀及目标标识区分。首次预览不会检验远端凭据。原 CropCanonSink 的 JSON 模式供历史客户端使用；新接入不调用 `/documents/sync`。回退时停用专用发送进程，保留本地归档和回执，不动既有服务。
