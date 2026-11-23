# Job Search Workflow

面向个人求职的本地工作流。把核实过的岗位、评估、简历版本、投递和反馈放进可查的 SQLite 账本。默认从本地 JSON 导入岗位，支持手动运行一个 offerio.work 公开岗位适配器。高校就业网和企业官网线索可以手动导入。

- **发现与初筛。** 候选岗位去重、过期清扫、硬条件筛选与评估缓存。待评分队列由使用者或宿主处理。
- **评估与投递。** 按本人确认的素材评估岗位，绑定当前 JD 对应的已审阅 PDF，逐计划确认，记录发送结果。
- **投递结果。** 对本地回信记录生成分类建议，人工核对后记入正式账本。校准建议经用户确认才生效。

从[快速开始](docs/quickstart.md)运行一遍，再按[配置说明](skills/job-search-workflow/references/preferences.md)填入本人的求职范围和素材。

## 兼容性

| 功能 | 环境 |
| --- | --- |
| 导入、台账、迁移、发现、结果记录、CSV | Python 3.11，标准库、SQLite、JSON。手动运行或由能执行 shell 的 Agent 调用。 |
| Skill 自动加载 | 依赖宿主对 [SKILL.md](skills/job-search-workflow/SKILL.md) 的支持。CLI 可独立运行。 |
| LLM 评分 | 由宿主通过 Python 为 `triage.batch_triage(..., scorer=...)` 提供评分器。硬筛和缓存命中可离线完成，需要新评分而未提供评分器时会报错。 |
| 简历 | 使用自备 PDF 和本地 manifest。安装 [requirements.txt](requirements.txt) 中的 pypdf 读取 PDF 页数和正文。本版与简历制作流程解耦。 |
| 邮件 | Windows 和当前用户的 DPAPI 凭据。用 `submissions.py setup-mail` 在本机交互终端确认端点，SMTP 465、IMAP 993 使用 TLS。收件箱只读，读取邮件使用 BODY.PEEK。 |
| 网页执行 | 实验性入口，需用户配置 Node.js 与 Playwright，并在目标网页上核验。 |

配置目录保存 `preferences.json`，常规安装下也是正式账本目录。发现管线的候选库、锁、快照和待评分队列只写入另设的发现工作区。把发现副本中的已晋升岗位合并到正式账本时，通过 `bridge_to_live.py` 并保留该批次的人工确认。

见[命令表](skills/job-search-workflow/references/commands.md)及[免责声明](DISCLAIMER.md)。采用 [MIT 许可](LICENSE)。

## 复现发行包

在发行根运行 `python -B build_release.py job-search-workflow-v0.1.zip`。ZIP 只包含 `MANIFEST` 明列的源文件、文档与离线测试。文本的 CRLF 换行在构建时统一为 LF。
