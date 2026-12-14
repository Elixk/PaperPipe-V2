# PaperPipe-V2 上游参考仓同步台账与 MIT 许可证门禁

`PaperPipe-V2` 是独立、纯 Python、**MIT 许可**的全能学术文献引擎。为持续学习跟进上游优秀下载与检索项目的工程演进，同时严守 MIT 开源合规红线，所有上游跟进必须通过内置命令核查：

```bash
paperpipe upstream check
```

## 一、许可证硬门禁（强制执行）

1. **`ALLOWED_MIT`**：仅当上游仓库目标提交/发行版明确为 `MIT` 许可时，才允许审阅其差异并按 clean-room 重构方式择优吸收，同时同步更新 [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)。
2. **`BLOCKED_LICENSE`**：凡上游切换为 `AGPL-3.0`、`GPL-*`、`LGPL-*`、`SSPL` 或 `BUSL` 等传染性/受限许可的仓库或版本，**永久禁止阅读、拷贝或派生其新版代码**。
3. **`REVIEW_LICENSE_REQUIRED`**：GitHub API 未识别出标准 SPDX 标识（如 `null` / `NOASSERTION`）时，必须先人工核验仓库根目录 `LICENSE` 文件后方可决定是否吸收。

## 二、当前追踪台账（核验基线：`2026-12-14`）

| 上游仓库 | 本地基线快照 | 远端许可 | 门禁判定 | 最近核查结论与吸收记录 |
| :--- | :--- | :--- | :--- | :--- |
| `Rimagination/scansci-pdf` | `scansci-pdf-v1.21.0` | `MIT` | `ALLOWED_MIT` | 2026-12-14 核查 `v1.21.0..58d246e`：全部 40 笔提交仅为 `star-history.svg`、`README.md` 与 npm CI，无 Python 核心代码变更。 |
| `Rimagination/instsci` | `instsci-v0.2.0` | `MIT` | `ALLOWED_MIT` | 2026-12-14 已吸收：Elsevier `FULL XML -> object-eid -> MAIN PDF` 校园直通（`paperpipe/download/publishers/elsevier_api.py`）、OpenAIRE Graph v3（`paperpipe/download/oa/racing.py`）与失败分级冷却策略（`paperpipe/download/retry_policy.py`）。 |
| `dr-dumpling/PaperSearch` | `PaperSearch-v0.6.1` (`MIT`) | `AGPL-3.0` (新版) | `BLOCKED_LICENSE` | 仅从本地 **MIT `v0.6.1`** 吸收 34 出版商 Profile、联邦注册表、CDP `Fetch`、`DevToolsActivePort` 自动发现与 WAYF/SSO 导航逻辑；**严禁触碰 `> v0.6.1`（含 `v0.8.1` / `v0.9.4`）**。 |
| `ustc-ai4science/academic-search` | `academic-search-d1109` (`b9b692e`) | `MIT` | `ALLOWED_MIT` | 已与远端 HEAD 一致（无新提交）。 |
| `Jarvis-Towne/paper-feed` | `paper-feed-d1109` | 无标准 SPDX | `REVIEW_LICENSE_REQUIRED` | 远端有更新但无标准 SPDX 标识，保持冻结直至人工复核其 `LICENSE` 文件。 |

## 三、标准跟进流程

1. 运行 `paperpipe upstream check` 查看远端版本与门禁结果；
2. 仅对 `license_gate == "ALLOWED_MIT"` 且 `up_to_date == false` 的仓库查看 commit 差异；
3. 提炼通用机制并在 `PaperPipe-V2` 中以 MIT 风格实现与编写可证伪回归测试；
4. 同步更新本文件台账日期与 [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)。
