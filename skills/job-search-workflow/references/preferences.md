# 配置字段

先用 `workflow.py init` 生成本地 `preferences.json`。 [发行模板](../assets/preferences.json)中的空字符串和空数组留给使用者填写。

| 字段 | 内容 |
| --- | --- |
| `resume_root` | 本机简历材料目录，初始化为配置目录的 `resumes`。放置人工审阅后的 PDF 和 manifest。 |
| `evidence_index` | 本人可用素材的 JSON 文件路径，建议填绝对路径。初始化指向 `evidence.json`，文件只有空 `items`；先录入本人证据再评估。`doctor` 报告文件是否存在，`assess` 验证素材 ID 有效且可用，投递筛选校验素材文件与评估时的一致性。 |
| `data_roles.live_root` | 正式账本目录。标准布局下使用 `--root` 指向同一目录，正式库为 `workflow.sqlite3`。 |
| `data_roles.discovery_root` | 独立的发现工作区，初始化为同级目录。两个数据根须各自明确、互不嵌套。 |
| `discovery.sources` | 可选的非空源名称列表，按顺序运行。省略时只运行 `offerio`，命令行 `--sources` 可覆盖。 |
| `discovery.source_options` | 按源名配置抓取参数，使用下方示例。 |
| `profile` | 本人已确认的学历、毕业时间、方向、语言和到岗情况。 |
| `search` | 已确认的城市、岗位方向、职业匹配要求和薪资策略。发现硬筛使用 `allowed_cities`。薪资策略可用 `null` 表示未配置，或提供 `default_floor` 与 `city_floors`。 |
| `execution` | 默认 `discovery_only`。实际投递前确认范围、额度和评估有效期，按所选入口启用执行模式。每份计划仍须单独授权。 |
| `submission_channels` | 邮件和网页各自的开关与配置。邮件填发件邮箱、服务商 SMTP 和 IMAP 主机，保持 465/993。 |

素材索引最小样例如下。真实使用时，`usable: true` 代表用户已核实并允许引用。

```json
{
  "items": [
    {
      "id": "S01",
      "text": "示例申请人完成了模拟岗位所需的技术报告",
      "source": "示例已核实的本地原件",
      "usable": true
    }
  ]
}
```

## 多源发现

`discovery` 是 `preferences.json` 的可选顶层配置。启用新源时填入对应企业或岗位清单。

```json
{
  "discovery": {
    "sources": ["offerio", "greenhouse_ats", "json_feed"],
    "source_options": {
      "offerio": {"query": "", "job_type": "校招", "max_pages": 2, "page_size": 50},
      "greenhouse_ats": {
        "companies": [{"board": "cloudflare", "company": "Cloudflare"}]
      },
      "json_feed": {
        "feeds": [{"name": "campus_export", "path": "feeds/campus.json"}]
      }
    }
  }
}
```

- `offerio` 还支持 `city` 和 `degree`。发现管线显式传入的 `--query`、`--job-type`、`--max-pages`、`--page-size` 优先于配置。独立 Offerio CLI 沿用原来的参数和默认值。
- `greenhouse_ats` 按公开招聘页的 board token 配置公司。每家公司读取一次完整公开列表，保留来源公告的地点描述。
- `json_feed` 的每个 feed 配置唯一 `name`，再提供 `path` 或 `url`。本地路径以发现根为基准，只能读取该根内的文件。远程地址使用免登录 HTTPS，接受 robots 门禁检查。输入为 UTF-8 JSON 顶层数组，每个岗位提供 `source_id` 或 `id`、`company`、`title`、`city`，可选 `url`、`apply_link`、`jd_text`、`deadline`、`salary_raw` 等候选字段。企业官网或飞书导出先整理成该结构，文件只包含公开岗位信息。

```json
[
  {"id": "J123", "company": "示例企业", "title": "校招质量工程师", "city": "上海"}
]
```

## 邮件确认与凭据

业务偏好由 `preferences.json` 保存。在 Windows 本机终端执行 `submissions.py setup-mail` 后，用户确认的 SMTP/IMAP 主机、端口与账号写入数据目录的 `private/mail-endpoint.json`。授权码另存为 Windows DPAPI 加密文件，并绑定账号和确认的端点。端点变更后须重新确认并配置授权码。实际邮箱配置和凭据仅留在本机。
