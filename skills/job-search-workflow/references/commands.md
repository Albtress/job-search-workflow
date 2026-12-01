# 命令表

在发行根使用 `python skills/job-search-workflow/scripts/<脚本名>.py`，并传入配置目录 `--root`。带子命令的脚本把 `--root` 写在子命令前。运行 `--help` 查看完整参数。

| 操作 | 入口 |
| --- | --- |
| 初始化、诊断、导入、评估、绑定 | `workflow.py init / doctor / import / assess / bind`。旧执行入口也在 `workflow.py`。 |
| 投递计划、明确授权、执行和导出 | `submissions.py prepare / show / authorize / open-run / execute / report`。CSV 的实现位于 `report.py`，经 `submissions.py report --csv PATH` 调用。 |
| 本机邮件配置 | `submissions.py setup-mail`。交互终端确认端点并输入授权码。 |
| 发现库迁移及候选查询 | `migrate.py --db PATH`、`candidate_store.py --db PATH list / stats`。 |
| 单次公开抓取 | `offerio_scraper.py --db PATH`。可选查询、城市、页数及发现工作区内的快照路径。 |
| 发现管线 | `discovery_cron.py --mode discovery_only --root CONFIG_DIR --db PATH`。未配置发现源时只运行 Offerio。显式选择可加 `--sources offerio,greenhouse_ats,json_feed`。 |
| 待评分与晋升 | `triage.py --db PATH` 输出筛选结果。新评分需宿主通过 Python 传入评分器。经核对的选项交 `promote.py --db PATH --selections FILE`。 |
| 合并已晋升岗位 | `bridge_to_live.py --db PATH --allow-live --note NOTE`。NOTE 为该批的用户确认原文。 |
| 投递结果 | `outcomes.py suggest / confirm / no-response / calibrate / followup`。从本地 JSON 读取回信和投递摘要，在正式库的 `job_outcomes` 记录事件。首次使用需要对正式库执行 `migrate.py --allow-live --db PATH`。 |

## 多源发现运行状态

各源使用独立子进程和超时，运行摘要通过 `sources` 报告每个源的抓取、入库或错误。至少一个源成功时，一轮结束后合并执行一次硬筛。全部成功返回 `0`，部分成功或抓取异常返回 `1`，全部被门禁或熔断拦截返回 `2`，重叠运行跳过返回 `3`。快照与候选库在发现根内。

`cron-state.json` 按源记录连续失败。某源连续至少失败 3 次且首末跨度至少 48 小时后暂停该源。人工核对后，可用 `--sources SOURCE --reset-failures` 重置并重跑指定源。旧版单源失败状态沿用为 Offerio 的状态。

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
