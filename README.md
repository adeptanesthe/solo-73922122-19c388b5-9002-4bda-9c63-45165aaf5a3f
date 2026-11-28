# 还券召回决策 API（单标的，离线）

FastAPI + SQLite 的单标的还券召回试算服务。交易员录入现券股数、还券期限与
借出批次后，服务给出**费用最低的新增召回清单**（整批召回），并可在发函后
持续试算。无解时列出全部批次都已发函情况下各到期日的最坏缺口。

## 快速启动

```bash
docker compose up --build
# API:      http://127.0.0.1:8000
# Swagger:  http://127.0.0.1:8000/docs
# 健康检查:  http://127.0.0.1:8000/health
```

数据保存在命名卷 `recall-data` 的 `/data/recall.db`。

本地不用 Docker 时：

```bash
python3 -m pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

### 一键演示

服务启动后执行合成请求演示（发函、改预计日、到账、冲正、补到、欠券与结清）：

```bash
sh demo/demo.sh
# 自定义地址：BASE=http://127.0.0.1:8000 sh demo/demo.sh
```

演示假设空账簿（新数据卷）。重复演示前先 `docker compose down -v` 再
`docker compose up --build`。演示的最后几步会看到：冲正后 `available_shares=0`、
`owed_shares=300`；后续到账先抵欠券；`/api/batches/{id}/supplement` 凭回单补到
后欠券清零、余券进入可用；重复补到返回 409。

### 在 `/docs` 手动演示欠券与补到

打开 <http://127.0.0.1:8000/docs>，按顺序 Try it out（`batch_id` 以实际返回
编号为准）：

1. `PUT /api/book` → `{"symbol":"600519","on_hand_shares":0}`
2. `POST /api/obligations` → `{"due_date":"2027-01-05","shares":200}`
3. `POST /api/batches` → `{"borrower":"中信证券","shares":300,"expected_arrival":"2027-01-03","recall_fee":400}`
4. `POST /api/recalls` → `{"batch_ids":[1]}`
5. `POST /api/batches/1/arrive` → 可用 300；`POST /api/obligations/1/settle`
   → 结清 200，可用 100
6. `POST /api/batches/1/reverse` → `{"new_expected_arrival":"2027-01-09"}`；
   `GET /api/state` 可见可用 0、欠券 200
7. `POST /api/batches/1/supplement` → `{"receipt_no":"CUST-2027-0001"}`；
   300 股先抵 200 欠券，余 100 进入可用（`available_shares=100, owed_shares=0`）
8. 再调一次 `supplement`（可换回单号）→ 409，不会二次入账

## 业务规则

- 单标的：一本账。`on_hand_shares` 是现券底数；账面分列**可用股数**
  与**欠券股数**：净额 = 现券底数 + 已确认到账批次 − 已结清还券，
  净额为正记入可用，为负记入欠券。`/api/state` 与 `/api/plan` 同时给出
  `available_shares`/`owed_shares`（以及 `net_shares`/`net_available_shares`）。
- 录入上限：还券记录 **至多 12 笔**，借出批次 **至多 18 批**；超出返回 409。
  股数必须为正整数，整批召回费必须为**非负整数**。
- 预计到券日**当日**即计入试算（`expected_arrival <= due_date`）。
- 稳健性：对**任一借券方**，假设其全部未到账批次同时落空，各到期日的
  累计可用券仍须覆盖累计还券需求。同一时点只考虑一个借券方整体落空；
  基准为**可用股数减欠券股数**（净额），发函/已发函批次按预计到账日贡献。
  冲正批次仍计入其借券方，按冲正时填的新预计到账日贡献。
- 未发函（`pending`）批次在试算中不贡献股票；选中即视为发出新召回函并
  计入整批召回费。已发函（`recalled`）批次贡献股票但**不再计费**。已到账
  （`arrived`）批次已在可用股数中，不重复计入。
- 费用相同者优先选择**批次更少**的方案，再按批次 ID 升序字典序决定。
  无法在任何到期日前到账的新批次不会入选（只增费用）。
- 无解时返回 `feasible=false`，`no_solution.dates` 给出“所有剩余批次都
  发函”下每个到期日的：全到账累计、最坏到券累计、最坏缺口 `gap`、
  全到账缺口 `all_batches_gap`，以及 `worst_gap_total`。
- 已发函批次**不可撤回**：重复对已发函批次调用发函接口是幂等的空操作，
  不会重复计费。
- 发函后可修改预计到账日；已到账批次不可再改；**已冲正批次也不可再改期**。
- 整批到账每批**只入账一次**：重复确认返回 200 但不会二次加股。

### 冲正与补到

- **冲正误记到账**：`POST /api/batches/{id}/reverse`，请求体
  `{"new_expected_arrival": "YYYY-MM-DD"}`。仅接受已到账（`arrived`）批次，
  每批**只能冲正一次**。冲正后该批恢复为已发函（`recalled`），保留原
  `recalled_at`（原召回函、原费用不变），`arrived_at` 清空，
  `reversed_at` 记录冲正时间；已结清的还券记录保持结清。冲正把该批股票
  从账面移出；若净额因此为负，差额记入欠券，可用股数不会为负。
- 冲正批次在试算中以**新的预计到账日**计入，仍按原借券方的失约规则参与
  最坏情形，且**不再计费、不再出现在新增召回清单**。
- 冲正后重报：发函接口对该批是幂等空操作；改期接口返回 409；旧到账接口
  `POST /api/batches/{id}/arrive` 返回 409，不能把该批补回。
- **欠券与结清**：还券结清要求欠券为 0 且可用券足额；欠券未清时一律 409。
  后续到账（含补到）**先抵欠券**，抵完后的余券才进入可用股数。
- **补到确认**：`POST /api/batches/{id}/supplement`，请求体
  `{"receipt_no": "..."}`。只适用于已冲正的批次，每批**限一次**；需要新
  回单号且回单号全局唯一。确认后批次回到 `arrived`，记录
  `supplement_receipt_no` 与 `supplemented_at`，按“先抵欠券、余券入可用”
  入账。重复确认（即使换回单号）返回 409，不会二次加股。
- **更正现券**：`PUT /api/book` 重算净额，净额必须非负；欠券只能由冲正
  产生，不能用更正现券制造或掩盖欠券。
- **重启**：启动时自动补齐旧库缺失的列（`owed_shares`、`reversed_at`、
  `supplement_receipt_no`、`supplemented_at`）并按台账重算可用/欠券分列；
  已有 SQLite 账簿可直接继续使用，规则在重启后不变。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/api/state` | 账面、还券记录、借出批次全量视图 |
| PUT | `/api/book` | 建立/更正现券账簿并重算可用股数 |
| POST | `/api/obligations` | 新增还券记录（期限、股数），最多 12 笔 |
| POST | `/api/batches` | 新增借出批次（借券方、股数、预计到账日、整批召回费），最多 18 批 |
| GET | `/api/plan` | 按最新账面求最低费用新增召回清单；无解返回最坏缺口 |
| POST | `/api/recalls` | 发出召回函（提交批次 ID，幂等） |
| PATCH | `/api/batches/{id}/expected-arrival` | 发函后修改预计到账日（冲正批次不可改） |
| POST | `/api/batches/{id}/reverse` | 凭批次号冲正误记的整批到账并填新预计到账日（每批一次） |
| POST | `/api/batches/{id}/supplement` | 凭批次号和新回单号确认托管行实际补到（每批一次） |
| POST | `/api/batches/{id}/arrive` | 确认整批到账（仅一次入账；冲正批次拒绝） |
| POST | `/api/obligations/{id}/settle` | 欠券为 0 且足额时整笔结清还券 |

`GET /api/plan` 主要字段：

```json
{
  "feasible": true,
  "current_available_shares": 900,
  "current_owed_shares": 0,
  "net_available_shares": 900,
  "open_requirement_shares": 1500,
  "new_recalls": [1, 2, 4, 5, 6],
  "new_recall_letters": [{"batch_id": 1, "borrower": "中信证券", "shares": 300,
                           "expected_arrival": "2027-01-03", "recall_fee": 400}],
  "new_recall_shares": 1150,
  "new_fee_total": 1330,
  "already_recalled": [],
  "projection": [
    {"due_date": "2027-01-05", "required_cumulative": 300,
     "all_batches_available_cumulative": 1200,
     "worst_case_available_cumulative": 900,
     "worst_case_failed_borrower": "中信证券", "buffer": 600}
  ],
  "no_solution": null
}
```

`projection` 中的 `all_batches_available_cumulative` 是该方案下（含已发函
批次与新增批次）全部按期到账的累计值；`worst_case_available_cumulative`
是再叠加“某一借券方整体落空”后的最坏累计值，`buffer` 为最坏值与需求的差。

## 测试

```bash
python3 -m pytest -q
```

- `tests/test_planner.py`：费用最优、到账日边界、单借券方整体落空、
  同费平局、无解缺口、以可用减欠券为起点、冲正批次按新预计日且不计费等
  纯逻辑用例。
- `tests/test_api.py`：上限、校验、发函幂等、改期、到账只记一次、
  券不足账面不变、重复结清拒绝、冲正与重报/旧接口拒绝、欠券先抵后结清、
  补到限一次与回单号唯一、重启与旧库迁移等端到端用例。

## 目录

```
app/
  main.py      FastAPI 路由与业务编排
  planner.py   纯函数规划器（费用最优 + 最坏情形）
  db.py        SQLite 模式、事务与账本重算
  schemas.py   Pydantic 请求/响应模型
tests/         单元与 API 集成测试
demo/demo.sh   合成请求一键演示
```
