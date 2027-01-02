# DeepSearch 网页版

一个本地单页搜索界面，直接打 **DeepSeek 官方 Search / Fetch 接口**（`/v1/tools/search`、`/v1/tools/fetch`）。
界面照知乎那条答主自建客户端的思路做：把官方返回的元数据全部摆到明面上 —— 缓存命中 / 实时请求、耗时、单次上限、`rerank_score` 与 `authority`。

## 一分钟启动

```
双击 start.bat
```

或者命令行：

```powershell
cd deepsearch-web
python server.py            # 默认 http://127.0.0.1:8765
python server.py --port 8888
```

只需要 **Python 3.9+**，不装任何第三方包（纯标准库）。

## 密钥怎么给（不复制、不落盘、不打印）

服务端按这个顺序找 `DEEPSEEK_API_KEY`：

1. 环境变量 `DEEPSEEK_API_KEY`
2. `%USERPROFILE%\.deepseek_key` 单行文本（可选兜底）
3. **DSH 凭据库**：`$DSH_HOME\.credentials.yaml` 的 `refs.DEEPSEEK_API_KEY`
   —— **默认不读**；需要时用 `--allow-dsh-credentials` 显式开启（公开版不在陌生机器上自动翻凭据库）

密钥**只在服务端内存里**，页面永远拿不到；`/api/health` 只回显来源名和前 4 位。
服务端日志只记方法+状态码，**不记查询词、不记请求头**。

## 计费口径（官方文档原话）

| 项 | 规则 |
|---|---|
| 单价 | Search / Fetch 都是 **5 元 / 1000 次成功请求** |
| 计费条件 | 只有 **HTTP 200 且产生结果** 才计费；失败、空结果、超时**不计费** |
| `count` | 只控制条数（1–50），**不影响单次价格** ⇒ 能拉满就拉满 |
| 限速 | Search 100 QPS、Fetch 25 QPS（账号级，429 时退避重试） |

页面右下角有个本地小账本（存 `localStorage`），只统计「计费成功」的次数 × 0.005 元，**是估算**，以官方账单为准。
同样的 query 在 10 分钟内会走**本地缓存**（页面标「缓存命中」，不计费）。

## 功能

- **搜索语法原样透传**：`site:` `-site:` `"精确短语"` `-排除词` `lang:` `after:` `before:`
- 时间筛选（全部/近一天/一周/一月/一年）自动拼 `after:YYYY-MM-DD`，语言下拉拼 `lang:`
- 排序（相关度 / 时间）、每条 10/20/50 条、`need_content` 开关
- 结果卡显示：站点名 + 路径、标题、摘要（点摘要展开长摘要）、发布时间
  - `相关` = `rerank_score`（≥1.5 打「高相关」）
  - `权威` = `authority`（≥3 打「权威」；`-1` 打「权威未知」）
- **抓正文**：结果自带 `content` 就直接开，否则当场调 Fetch 接口
- 快捷键：`/` 聚焦搜索框，`Esc` 关正文弹层

## 文件

```
deepsearch-web/
├─ server.py           # 本地服务：静态托管 + 两个代理接口 + TTL 缓存
├─ start.bat           # ASCII + LF，双击即用
├─ ci/test.yml         # CI 模板（需复制到 .github/workflows/ 启用）
├─ README.md           # 英文版
├─ README.zh.md        # 本文件
├─ LICENSE
└─ static/
   ├─ index.html
   ├─ style.css
   └─ app.js
```

## 上游地址覆盖（测试 / 本地网关用）

默认代理到 `https://api.deepseek.com`。可通过 `--upstream-base` 参数或环境变量
`DEEPSEARCH_UPSTREAM` 覆盖上游 base URL（命令行参数优先，结尾斜杠会归一化去掉）。
例如：`python server.py --upstream-base http://127.0.0.1:9000`。

## 测试

零第三方依赖，直接用标准库运行：

```
python -B -m unittest discover -s tests -v
```

**测试口径（Testing scope）：** 全部测试只对本机 `127.0.0.1` 随机端口上的本地 mock 上游运行，
**未调用真实 DeepSeek 搜索/抓取 API**（因为测试刻意使用假密钥、不走公网）。测试不会读取你真实的
`.deepseek_key` 或凭据库（显式传入临时用户目录）。CI 模板位于 `ci/test.yml`
（`permissions: contents: read`，Python 3.10–3.12 matrix），需复制到 `.github/workflows/` 后启用。

## 边界（说清楚，不装作能）

- 只监听 `127.0.0.1`，**不是**对外服务；别改成 `0.0.0.0` 除非你清楚在做什么。
- 「缓存命中」是**本地**缓存，不是接口返回的字段（接口响应里没有缓存标志）。
- Fetch 受目标站点策略影响，`403/404` 是常态，按官方口径这两种**不计费**。
- `402` 一律是余额问题，不是代码问题。
