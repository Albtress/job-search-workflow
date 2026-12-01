# 命令表

在发行根使用 `python skills/job-search-workflow/scripts/<脚本名>.py`，并传入配置目录 `--root`。带子命令的脚本把 `--root` 写在子命令前。运行 `--help` 查看完整参数。

| 操作 | 入口 |
| --- | --- |
| 初始化、诊断、导入、评估、绑定 | `workflow.py init / doctor / import / assess / bind`。旧执行入口也在 `workflow.py`。 |
| 投递计划、明确授权、执行和导出 | `submissions.py prepare / show / authorize / open-run / execute / report`。CSV 的实现位于 `report.py`，经 `submissions.py report --csv PATH` 调用。 |
| 本机邮件配置 | `submissions.py setup-mail`。交互终端确认端点并输入授权码。 |
| 发现库迁移及候选查询 | `migrate.py --db PATH`、`candidate_store.py --db PATH list / stats`。 |
| 单次公开抓取 | `offerio_scraper.py --db PATH`。可选查询、城市、页数及发现工作区内的快照路径。 |
| 手工线索入发现库 | `intake.py --root CONFIG_DIR --db PATH --format FORMAT --source-label LABEL --input PATH`，格式为 `csv`、`json` 或 `text`。也可用 `--stdin`。 |
| 公司口碑与面经 | `company_intel.py --root CONFIG_DIR --db PATH` 后接 `migrate`、`import`、`fetch-feed`、`list`、`summary` 或 `export-md`。 |
| 面试准备包 | `interview_prep.py --root CONFIG_DIR --job-id JOB_ID`，也可用 `--candidate-key KEY --discovery-db PATH`。 |
| 发现管线 | `discovery_cron.py --mode discovery_only --root CONFIG_DIR --db PATH`。未配置发现源时只运行 Offerio。显式选择可加 `--sources offerio,greenhouse_ats,json_feed`。 |
| 待评分与晋升 | `triage.py --db PATH` 输出筛选结果。新评分需宿主通过 Python 传入评分器。经核对的选项交 `promote.py --db PATH --selections FILE`。 |
| 合并已晋升岗位 | `bridge_to_live.py --db PATH --allow-live --note NOTE`。NOTE 为该批的用户确认原文。 |
| 投递结果 | `outcomes.py suggest / confirm / no-response / calibrate / followup`。从本地 JSON 读取回信和投递摘要，在正式库的 `job_outcomes` 记录事件。首次使用需要对正式库执行 `migrate.py --allow-live --db PATH`。 |

## 多源发现运行状态

各源使用独立子进程和超时，运行摘要通过 `sources` 报告每个源的抓取、入库或错误。至少一个源成功时，一轮结束后合并执行一次硬筛。全部成功返回 `0`，部分成功或抓取异常返回 `1`，全部被门禁或熔断拦截返回 `2`，重叠运行跳过返回 `3`。快照与候选库在发现根内。

`cron-state.json` 按源记录连续失败。某源连续至少失败 3 次且首末跨度至少 48 小时后暂停该源。人工核对后，可用 `--sources SOURCE --reset-failures` 重置并重跑指定源。旧版单源失败状态沿用为 Offerio 的状态。

## 人工线索离线入库

把飞书或表格导出的 UTF-8 CSV、浏览器摘录的 JSON 或人工复制的岗位正文放入发现根。JSON 可用单个对象或对象数组，岗位至少包含 `company`、`title`、`city`。CSV 支持这些字段的中英文表头，岗位职责和任职要求会合并进正文。`--column-map` 可指定 JSON 字典，例如 `{"导出公司名":"company","职位详情":"jd_text"}`，用于补充或覆盖默认映射。

```powershell
python skills/job-search-workflow/scripts/intake.py --root CONFIG_DIR --db candidates.sqlite3 --format csv --source-label manual_feishu --input inbox/jobs.csv --dry-run --export-feed feeds/jobs.json
python skills/job-search-workflow/scripts/intake.py --root CONFIG_DIR --db candidates.sqlite3 --format text --source-label manual_boss --input inbox/job.txt --company 示例企业 --title 质量工程师 --city 上海 --run-triage
```

- 文本文件可在空行前写 `公司: 示例企业`、`岗位: 质量工程师`、`城市: 上海`，每行一个字段。显式命令行参数优先。也可用 `--stdin` 输入 UTF-8 内容，或用 `--help` 查看可选元数据参数。
- 来源名使用 `manual_` 前缀，例如 `manual_official`、`manual_feishu`、`manual_boss`、`manual_51job`、`manual_xhs` 或 `manual_other`。来源名标记线索出处，导入摘要保留 `officially_verified: false`。无岗位编号时按来源、公司、岗位、城市和批次去重。
- 数据库、输入、列映射、快照和导出路径都在发现根内。相对路径以发现根为基准，原始输入和 `summary.json` 默认写到发现库同级的 `discovery` 子目录，可用 `--snapshot-dir` 指定其他发现根内目录。请提供只含岗位资料的文件。
- `--dry-run` 生成快照且跳过入库和硬筛。只有显式提供 `--export-feed` 时才额外导出 JSON 数组，导出路径须为新文件。可将该文件填入 `json_feed` 的本地 `path`，空岗位编号继续按岗位字段去重。
- 入库后清扫过期岗位，摘要包含 `sweep` 和 `stats`。如有 `--run-triage`，清扫后再运行一次纯 Python 硬筛并返回统计。缺少公司、岗位或城市的条目会出现在 `item_errors`。成功时向标准输出写入 JSON 摘要并返回 `0`。失败时向标准错误写入 JSON，配置或护栏拦截返回 `2`，其他失败返回 `1`。

## 公司口碑与面经

把 `--root` 和 `--db` 放在子命令之前。数据库须已存在于发现根内。所有数据路径以发现根为相对路径基准。输入、快照和 Markdown 导出均限发现根内的本机普通文件路径。Markdown 导出必须使用新文件名。

```powershell
python skills/job-search-workflow/scripts/company_intel.py --root CONFIG_DIR --db candidates.sqlite3 migrate
python skills/job-search-workflow/scripts/company_intel.py --root CONFIG_DIR --db candidates.sqlite3 import --format csv --input inbox/intel.csv --dry-run
python skills/job-search-workflow/scripts/company_intel.py --root CONFIG_DIR --db candidates.sqlite3 import --format text --input inbox/interview.txt --company 示例企业 --category interview --source nowcoder --role-hint 质量控制
python skills/job-search-workflow/scripts/company_intel.py --root CONFIG_DIR --db candidates.sqlite3 fetch-feed --url https://example.invalid/news.xml --company 示例企业 --dry-run
python skills/job-search-workflow/scripts/company_intel.py --root CONFIG_DIR --db candidates.sqlite3 list --company 示例企业 --category interview --source nowcoder
python skills/job-search-workflow/scripts/company_intel.py --root CONFIG_DIR --db candidates.sqlite3 summary --company 示例企业 --role 质量控制
python skills/job-search-workflow/scripts/company_intel.py --root CONFIG_DIR --db candidates.sqlite3 export-md --company 示例企业 --output cards/intel.md
```

- `migrate` 幂等维护独立的 `company_intel` 表。`migrate --rollback` 会删除该情报表及其数据。
- `import` 接收 UTF-8 JSON 对象或数组、带中英文表头的 CSV，以及纯文本文件或 `--stdin`。情报至少有 `company`、`category`、`source` 和 `body`。文本中的空行分隔键值头和正文，例如 `公司: 示例企业`、`分类: interview`、`来源: nowcoder` 各占一行。显式字段优先，`--tags` 接受 JSON 字符串数组或逗号分隔文本。
- 分类为 `interview`、`review_positive`、`review_negative`、`salary_report` 和 `company_news`。人工导入默认 `unverified_community`。官方公告及公开新闻可明确标注为 `official_notice` 或 `public_news`。已知社区来源只使用 `unverified_community`。
- `fetch-feed` 接收免登录 HTTPS JSON 数组、RSS 或 Atom。RSS 和 Atom 需指定 `--company`。显式 `--source` 优先，其次是 JSON 条目的来源。来源缺省时，JSON 为 `other`，RSS 和 Atom 为 `rss`。可信度由最终来源和命令行决定。社区来源只能使用 `unverified_community`，其他来源默认 `public_news` 或采用显式的 `--trust-level`。拉取先检查 `robots.txt`，XML 禁止 DTD。示例地址需替换为已确认的公开 feed。
- 导入和成功拉取在发现根的 `discovery/` 保存原始输入及运行摘要，可用 `--snapshot-dir` 指定其他发现根内目录。`import --dry-run` 仅解析和生成快照。`fetch-feed --dry-run` 执行门禁校验、解析和快照落盘，不写入数据库。重复情报按来源与规范化链接更新，缺少链接时用公司、分类、标题和正文计算去重键。
- `list`、`summary`、`export-md` 都使用只读连接。可用 `--role` 筛岗位线索，摘要和 Markdown 卡附待核实提示。成功的 JSON 写到标准输出并返回 `0`，配置或门禁拦截写到标准错误并返回 `2`，其他失败写到标准错误并返回 `1`。

## 面试准备包

```powershell
python skills/job-search-workflow/scripts/interview_prep.py --root CONFIG_DIR --job-id official:example --discovery-db candidates.sqlite3 --role 质量控制 --output prep/面试准备.md
python skills/job-search-workflow/scripts/interview_prep.py --root CONFIG_DIR --candidate-key manual_official:example --discovery-db candidates.sqlite3
```

- 正式岗位来自配置的 `live_root/workflow.sqlite3`，包含已记录的投递和确认事件。候选入口只读发现库，以候选 `content_hash` 标记 JD 口径；已关联正式岗位的候选也需通过正式入口核对投递状态。
- 正式入口可省略 `--discovery-db`。未提供时 `intel_status` 为 `not_requested`，未迁移情报表时为 `missing_table`，查询完成时为 `available`。可用 `--role` 筛选公司情报。
- 正式入口只核对 `resume_root` 内的绑定 PDF。摘要返回 `verified`、`mismatch`、`missing` 或 `unbound`。素材索引使用配置的 `evidence_index`，相对路径以配置目录为准。当前仍标记为 `usable: true` 的素材才会展开原文。
- 省略 `--output` 时只输出 JSON。指定时使用发现根内的新 Markdown 路径，发现库和输出的相对路径均以发现根为基准。命令全程只读账本。退出码 `0` 输出 JSON 到标准输出，`2` 为配置或护栏拦截，`1` 为目标不存在或其他失败，错误 JSON 写到标准错误。

## 简历绑定

manifest 与成品都放在配置的 `resume_root` 下。从当前 `assess` 的输出取得 `jd_hash`，也可在 `workflow.py list --id JOB_ID` 的 `assessment.jd_hash` 查看。在终端用下列命令得到 PDF 的 SHA-256。

```text
python -c "import hashlib; from pathlib import Path; print(hashlib.sha256(Path('YOUR_PDF_PATH').read_bytes()).hexdigest())"
```

```json
{
  "company": "示例公司",
  "role": "示例研究岗位",
  "jd_hash": "当前岗位的 jd_hash",
  "pdf": "/absolute/path/to/resumes/sample.pdf",
  "verification": {
    "visual_reviewed": true,
    "text_complete": true,
    "pages": 1,
    "pdf_sha256": "实际 PDF 的 SHA-256"
  }
}
```

只有完成实际目检和正文核对才将核验字段填写为 `true`。绑定会读取 PDF 以确认只有一页及至少 30 个可复制字符。随附 DOCX 时补上绝对路径 `docx`、`verification.docx_sha256` 和真实的 `verification.native_word_export`。
