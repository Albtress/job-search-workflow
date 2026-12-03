# Job Search Workflow

面向个人求职的开源本地工作流（Agent Skill + Python CLI）。把多渠道岗位线索、公司正负面口碑与面经、真实素材匹配评估、单页简历哈希绑定、逐单人工授权投递、回信追踪与一键面试准备包，全部放进隔离且可核验的本地 SQLite 工作区。

- **多源发现与按源熔断。** 可插拔多源适配器（内置 `offerio`、`greenhouse_ats`、`json_feed`），全强度 TLS 校验与 RFC 9309 `robots.txt` 门禁；某源故障或受限不影响其他源，无待评分候选时零 LLM 额度静默退出。
- **强反爬与表格安全导入（`intake.py`）。** 不硬爬 BOSS / 前程无忧 / 小红书，支持离线导入飞书/表格导出的 CSV、浏览器摘录 JSON 或手工复制文本，自动清洗、去重、清扫过期岗位并留存原始快照，零封号风险。
- **公司正负面口碑与面经情报（`company_intel.py`）。** 在发现库独立表按公司归档负面风险、正面亮点、薪资爆料、面试经验与公司动态，支持离线导入与公开免登录 JSON/RSS/Atom 拉取，严格标注“社区观点待核实”，绝不污染官方 JD。
- **真实素材评估与简历绑定。** 仅引用本人核实且 `usable: true` 的素材评估岗位；自备 PDF 经页数、正文与 SHA-256 哈希绑定当前 JD；投递需逐计划人工明确授权。
- **回信追踪与一键面试准备包（`interview_prep.py`）。** 对本地回信生成双重核对建议并经人工确认；收到面试时，双库严格只读汇聚 JD、绑定简历哈希复核、匹配素材与缺口、投递/面试记录及公司面经口碑，一键导出 Markdown 面试准备包。

从[快速开始](docs/quickstart.md)用独立临时目录试跑一遍，再按[配置说明](skills/job-search-workflow/references/preferences.md)填入本人的求职范围和素材。

## 兼容性

| 功能 | 环境 |
| --- | --- |
| 发现、导入、情报、面试准备包、台账、迁移、结果记录、CSV | Python 3.11+（标准库、SQLite、JSON），手动运行或由支持 Shell 的 Agent 调用。 |
| Skill 自动加载 | 遵循通用 [SKILL.md](skills/job-search-workflow/SKILL.md) 规范（兼容 Qoder、Codex、Claude Code、SkillHub 等客户端），CLI 亦可独立运行。 |
| LLM 评分 | 由宿主通过 Python 为 `triage.batch_triage(..., scorer=...)` 提供评分器。硬筛和缓存命中可离线完成，需要新评分而未提供评分器时会报错。 |
| 简历绑定 | 使用自备 PDF 和本地 manifest。安装 [requirements.txt](requirements.txt) 中的 `pypdf` 校验 PDF 页数和可复制正文。本仓库与具体简历排版工具解耦。 |
| 邮件投递与查信 | Windows 当前用户 DPAPI 凭据加密。用 `submissions.py setup-mail` 在本机交互终端确认端点，SMTP 465、IMAP 993 强制 TLS。收件箱只读（`BODY.PEEK`）。 |
| 网页执行 | 实验性入口，需用户配置 Node.js 与 Playwright，并在目标网页上逐站核验。 |

## 数据角色隔离与安全边界

- **双区隔离**：配置目录（`live_root`）存放正式账本与确认的邮件端点；发现、导入、情报和面试准备导出全部锁定在独立的发现工作区（`discovery_root`），代码级拒绝越界、UNC 路径和 Windows 保留文件名。
- **静态无发信隔离**：发现、导入、情报与面试准备脚本均纳入静态 AST 测试，代码级禁止导入任何发信或投递模块。
- **离线可验证**：内置 390 项全离线单元测试（`python -B -m unittest discover -s tests -v`），GitHub Actions 持续在 Ubuntu 与 Windows 双平台验证。

完整命令见[命令表](skills/job-search-workflow/references/commands.md)及[免责声明](DISCLAIMER.md)。采用 [MIT 许可](LICENSE)。

## 复现发行包与 Skill 上传包

- 完整开源发行包（含全部源码、文档与离线测试）：
  ```text
  python -B build_release.py job-search-workflow-v0.2.0.zip
  ```
- Skill 市场专用上传包（解压顶层直接包含 `SKILL.md`、`scripts/`、`references/`、`assets/`、`LICENSE`、`DISCLAIMER.md`，可直接上传至 Qoder 技能市场、腾讯云 SkillHub 等平台）：
  ```text
  python -B build_release.py --skill-only job-search-workflow-skill-v0.2.0.zip
  ```
ZIP 仅打包 `MANIFEST` 明列的纯文本文件，构建时统一换行符为 LF 并使用确定性时间戳。
