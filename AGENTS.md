# PaperPipe-V2 Agent 协作规范

本仓库为 **`PaperPipe-V2`**（纯 Python 全能通用学术文献发现、多渠道下载与 RAG 归档引擎），对应远端 `git@github.com:Elixk/PaperPipe-V2.git`，独立推进 Comet Native 正式任务 `paperpipe-v2-universal`。

## 核心边界与红线

1. **职责边界**：仅修改 `PaperPipe-V2/` 内文件；严禁修改 `../PaperPipe-V1/`、`../PaperPipe/` 或 `../reference/`（`../reference/papers_download/` 仅作只读参考来源）。
2. **MIT 许可证合规红线**：
   - 允许合法吸收重构并注明出处的本地 MIT 快照：`../reference/papers_download/PaperSearch-v0.6.1/school`、`PaperSearch-v0.6.1/src`、`scansci-pdf-v1.21.0`、`paper-feed-d1109`、`academic-search-d1109`；
   - **严禁拷贝或派生上游 `papersearch@0.8.1/school`（`AGPL-3.0-only`）的任何源码**；
   - 必须维护完整的 `THIRD_PARTY_NOTICES.md` 保留 MIT 版权与移植来源说明。
3. **广西大学 CARSI 与正式订阅全覆盖约束**：
   - 完整对照清单与缺口定义位于父工作区 `../.trellis/research/paperpipe-gxu-carsi-and-mit-audit.md` 与 `../.agents/notes/proposed/architecture/2026-12-02-paperpipe-dual-track-v1-v2.md`；
   - 必须尊重广西大学 CARSI 官方服务时间窗 `07:00–23:00` 及 CARSI/WebVPN 互斥隔离规则（物理独立双 Profile + 互斥锁）。
4. **开源脱敏与隐私红线**：严禁写入真实姓名、系统用户名、私有 API 中转域名、内网 IP、明文密钥或个人机构 Cookie。
5. **网络代理只读红线**：严禁停止、重启或修改用户代理软件或系统网络配置；仅允许进程级环境变量与只读代理探测。
6. **共享契约与实机隔离**：100% 向后兼容 `PaperPipe-V1` 四件套、核心 REST API 与 `paperpipe_*` MCP 工具；在目标运行机开展实测时必须使用独立数据目录、独立浏览器 Profile 与独立测试端口（如 `8766`），绝不干扰 V1 生产服务。
7. **Git 推送门禁**：各里程碑验收通过后停止于本地提交态，未经用户明确确认严禁执行 `git push`。

<comet-ambient-resume>
<!-- Contract: comet.resume_probe.v2 -->

## Comet Ambient Resume

在这个仓库中，开始处理需要改动或调查的任务前，把当前用户请求传入只读探针：`comet resume-probe . --stdin --json`。

- 存在 active change `paperpipe-v2-universal` 时，遵循 `comet native` 命令推进并保持独立只读 Verifier 验收要求。
</comet-ambient-resume>
