# 帧灯底片·原卷检片优先编排

原始未剪辑电影胶卷的保护室需在有限灯箱运转时间里复查接片与齿孔等不同损伤；值班交接将截止日和风险写回，已完成段及时从待查编排消失。

交接结果为检查时长内兼顾紧迫度与损伤类别覆盖的原卷复查编排单。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
python3 -m app walkthrough
python3 -m unittest
```

逐步执行同一流程时，使用一个新的 SQLite 文件。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
```

正常样例首条结果为 `FR-100`。异常样例命令报告结构化输入错误。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 业务流程

- 08:40 打开原卷 REEL-A9 待检查登记。
- 输入本班六十秒灯箱预算。
- 按风险、期限和损伤类别联合作业选择。
- 记录现场检查结论及完成日。
- 重新生成本班未完成片段列表。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19903，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，同页列出上线与回滚规则。

## 交班完成率对账

原卷保护室交班时，灯箱领班与配片员按两版交接单的完成率决定报哪一版的卷号：上一版 2001 张开出片段的单、这一版 2000 张，各有一张完工。完成率差值用分数精确计算（初始为 `1/2001 - 1/2000 = -1/4002000`，保留负号，误差不超过十亿分之一）；空单不进分母，一张单任一片段完工即整张完成。旧版第二张单的晚到回执确认后，差值翻转为 `1999/4002000`（正），胜出版本变为旧版。

```sh
# 按题面时间线自检：精确差值/正负、空单分母、4 终端×10 次 p95≤100ms、
# 相隔一秒取单与回执翻转、重试幂等、确认两秒后两人读到同一反转读数、轮次钉读
python3 -m app handover-story
# 快速回归（压缩真实等待）
python3 -m app handover-story --gap 0.05 --settle 0.05

export CATALOG_DB=data/handover.sqlite3
python3 -m app handover-seed
python3 -m app handover-sheet                      # 最新一致性交接单
python3 -m app handover-sheet --round SHIFT-01 --pin   # 领班钉住本轮读数
printf '%s' '{"receipt_id":"RCP-OLD-0002-LATE","version":"old","order_id":"OLD-0002"}' \
  | python3 -m app handover-receipt -
python3 -m app handover-sheet --round SHIFT-01    # 同轮配片员读到同一张单
python3 -m app handover-sheet                      # 新快照立即反映晚到回执
```

HTTP 对应 `GET /v1/handover/sheet`、`POST /v1/handover/receipt`、`POST/GET /v1/handover/round`、`GET /v1/handover/benchmark`，字段与一致性/幂等约定见 [HTTP 字段](docs/http.md#交班完成率对账)。核心实现为 `app/handover.py`（精确比率、同快照交接单、幂等回执、轮次钉读、并发基准）与 `app/handover_story.py`（题面时间线自检），验收测试在 `tests/test_handover.py`。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  handover.py        交班两版完成率精确对账、同快照交接单、幂等完工回执与轮次钉读
  handover_story.py  题面一秒/两秒时间线与 4×10 p95 自检
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择
    workflow.py     业务变更校验及生成记录变更
    inspection.py    查询和写入共用的业务规则
tests/               unittest 业务规则、并发、发布与端到端测试
examples/            正常查询、异常查询和上线操作 JSON
docs/                HTTP 合约和发布运行说明
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
