# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |
| GET | /v1/handover/sheet | 交班交接单：两版张数、精确完成率差值、正负、胜出版本与卷号；可选 `round`、`pin=true` |
| GET | /v1/handover/round | 查询已登记轮次及其钉住的交接单，参数 `round_id` |
| GET | /v1/handover/benchmark | 四终端各十次取单的 p95 等耗时统计，参数 `terminals`、`reads` |
| POST | /v1/handover/receipt | 确认片段完工回执（回执号幂等），body 含 receipt_id、version、order_id 等 |
| POST | /v1/handover/round | 创建交班轮次，body 含可选 round_id、label |
| POST | /v1/handover/seed | 播种 2001/2000 标准交班场景（需 editor 及以上） |

`/v1/handover`、`/v1/handover/snapshot`、`/v1/handover/difference` 与 `/v1/handover/sheet` 等价；`/v1/handover/completion`、`/v1/handover/confirm` 与 `/v1/handover/receipt` 等价。

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

## 交班完成率对账

两版分别为上一版（`old`，2001 张开出片段的单）与这一版（`new`，2000 张）。分母只统计至少登记一个片段的单；没有片段的空单不计入分母。一张单只要有任意片段完工，该单按一张完成计数。

差值约定为 `旧版完成率 - 新版完成率`，使用 `Fraction` 精确计算并同时给出：

- `difference`：JSON 浮点数（正确舍入，误差远小于 1e-9）；
- `difference_exact`：`{"numerator": -1, "denominator": 4002000}` 形式的约分分数；
- `difference_decimal`：18 位定点小数字符串；
- `difference_sign`：`-1` / `0` / `1`；`winner` 为 `new`（初始，新版高）或 `old`（旧版第二张回执到达后反超）。

每张交接单的两版张数、比率与差值都在同一个 SQLite WAL 读事务快照中算出，`state_revision` 单调递增，保证对应同一时刻。`roll_numbers` 是胜出版本全部开出片段单的卷号，`pending_roll_numbers` 为其中尚未完工的卷号。

完工回执以 `receipt_id` 为自然幂等键：同号同内容重试返回 `deduplicated=true` 且不重复计数；同号不同内容返回 409。回执上的版本必须与订单归属一致；省略版本时按订单归属，因此旧版晚到记录仍计入旧版。回执确认在写事务内提交并立即推进 `state_revision`，之后的新取单立即可见（无需轮询延迟）。

同一轮交班的两个终端可共用 `round`：首次 `GET /v1/handover/sheet?round=R&pin=true`（或 `POST /v1/handover/round` 后 `pin_round`）把当前快照固化到 `ho_sheets`；之后带同一 `round` 的取单返回同一 `sheet_id`、同一版本读数，避免一秒窗口内回执翻转导致两人报不同版本。需要采纳新回执时，对该轮再次 `pin=true` 重新钉点，或不带 `round` 直接取最新快照。

本地自检（含题面 1 秒间隔、回执中途到达、重试与确认后 2 秒双取单，以及 4×10 p95 ≤ 100ms）：

```sh
python3 -m app handover-story
python3 -m app handover-story --gap 0.05 --settle 0.05   # 快速回归
python3 -m app --db data/handover.sqlite3 handover-seed
python3 -m app --db data/handover.sqlite3 handover-sheet
```



## 变更发布

导入采用按记录单调递增的序列号。同序列重放只允许内容完全相同。撤回使用 withdrawn=true。
把一页的 ceiling 和返回的 after 带到下一页，可以稳定遍历一次相同的草稿输入区间。

线上返回 generation、revision 和 snapshot，可复核实际使用的发布、策略和文档快照。
预览在同一事务上读取草稿输入和策略。发布可以比较 expected_high_water、expected_checksum 或 expected_preview_checksum。
同时指定 examples 和 require_match=true 时，发布要求每条业务样例命中预期首条结果。
发生写竞争时，先读当前发布，再由操作人决定是否重新提交。

回滚使用目标历史版本的成员范围，在里面使用现行记录和现行策略。已撤回的数据继续保持撤回。

可观察查询把命中结果挂到当时的 generation。回执只接受实际曝光的条目及同一身份，重复事件计一次。

如果导入草稿或回滚后的在线成员范围与输入不一致，业务操作返回版本冲突。发布员明确发布后，业务操作才会继续。
