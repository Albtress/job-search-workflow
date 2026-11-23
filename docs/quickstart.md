# 快速开始

在解压后的发行目录打开终端。以下用 `python` 运行 Python 3.11。首次使用可将 `workflow-data` 换成新建的本机数据目录。示例数据为虚构材料。

## 初始化并试跑

```text
python -m pip install -r requirements.txt
python skills/job-search-workflow/scripts/workflow.py --root workflow-data init
python skills/job-search-workflow/scripts/workflow.py --root workflow-data doctor
```

初始化生成 `workflow-data/preferences.json`、`workflow-data/evidence.json`、空正式库和同级的空发现库。检查 `doctor` 中的 `data_roles`、`evidence_exists` 和 `resume_root_exists`。

下面把发行包里的虚构示例拆成三个可供 CLI 读取的文件。请只在新建的演示目录里运行，已存在的样例文件会使写入报错。

```text
python -c "import json; from pathlib import Path; src=json.loads(Path('skills/job-search-workflow/assets/examples.json').read_text(encoding='utf-8')); out=Path('workflow-data'); [(out/(name+'.json')).open('x',encoding='utf-8').write(json.dumps(src[key],ensure_ascii=False,indent=2)) for key,name in [('evidence','sample-evidence'),('jobs','sample-jobs'),('assessment','sample-assessment')]]"
```

用文本编辑器打开 `workflow-data/preferences.json`，把 `evidence_index` 改为 `sample-evidence.json` 的完整路径，再执行下面命令。导入结果中的 `id` 替换下文的 `JOB_ID`。示例评估的状态应为 `review`，因为示例资格仍待核实。

```text
python skills/job-search-workflow/scripts/workflow.py --root workflow-data import --file workflow-data/sample-jobs.json
python skills/job-search-workflow/scripts/workflow.py --root workflow-data assess --id JOB_ID --file workflow-data/sample-assessment.json
python skills/job-search-workflow/scripts/submissions.py --root workflow-data report --csv workflow-data/applications.csv
```

发行版的离线投递演示包含合成 PDF、确认端点、逐计划授权、假 SMTP 和 CSV 核验。在发行根运行下面命令查看结果。

```text
python -B -m unittest discover -s tests -p test_workflow.py
```

## 用实际岗位投递

1. 另建实际数据目录，运行 `init` 和 `doctor`。按照[配置说明](../skills/job-search-workflow/references/preferences.md)填写本人的城市、素材和渠道。
2. 邮件需 Windows。在已填写发件邮箱及服务商端点后，在本机交互终端运行 `python skills/job-search-workflow/scripts/submissions.py --root workflow-data setup-mail`。核对显示的端点后输入 `yes`，再输入服务商授权码。
3. 导入本人核实的 JD，按真实素材生成岗位评估。自备一页可复制正文的 PDF，人工检查版面和内容。按[绑定说明](../skills/job-search-workflow/references/commands.md#简历绑定)保存 manifest，再执行 `workflow.py --root workflow-data bind --id JOB_ID --manifest MANIFEST_PATH`。
4. 参照 `assets/examples.json` 的 `email` 对象，保存招聘方公开的收件邮箱及来源页、主题和正文为 `mail.json`。下列命令的 `PLAN_ID` 和 `RUN_ID` 分别来自 `prepare` 和 `open-run`。授权文字填用户对该具体计划的确认。

```text
python skills/job-search-workflow/scripts/submissions.py --root workflow-data prepare --job JOB_ID --channel email --file mail.json
python skills/job-search-workflow/scripts/submissions.py --root workflow-data show --plan PLAN_ID
python skills/job-search-workflow/scripts/submissions.py --root workflow-data authorize --plan PLAN_ID --note "用户的实际确认原文"
python skills/job-search-workflow/scripts/workflow.py --root workflow-data mode --value official_and_email
python skills/job-search-workflow/scripts/submissions.py --root workflow-data open-run
python skills/job-search-workflow/scripts/submissions.py --root workflow-data execute --plan PLAN_ID --run RUN_ID
python skills/job-search-workflow/scripts/submissions.py --root workflow-data report --csv workflow-data/applications.csv
```

`execute` 会使用确认的账号实际发信。`smtp_accepted` 表示 SMTP 服务器接收，招聘方处理进度需另行核查。出现 `unknown` 时先核对原始记录。

## 手动运行发现管线

初始化后先在 `preferences.json` 中填好用于硬筛的个人条件和城市范围。以下只适用于默认发现库位置，若改过 `data_roles.discovery_root`，请同步修改 `--db`。

```text
python skills/job-search-workflow/scripts/migrate.py --root workflow-data --db workflow-data-discovery/candidates.sqlite3
python skills/job-search-workflow/scripts/discovery_cron.py --mode discovery_only --root workflow-data --db workflow-data-discovery/candidates.sqlite3 --query "质量工程师" --max-pages 1
```

第二条命令会访问 offerio.work，并在发现工作区写入快照、队列和运行状态。返回 `wake_llm: true` 代表有待评分候选。
