# 试灯 + 灯光提示单 API（FastAPI + SQLite）

灯光师分轮试灯、查明每盏灯所接通道的小服务。录入 2～8 个灯号和同数通道
（实接一灯一路，即排列问题），系统逐轮发试灯单；灯光师凭单号回填实际亮起的
灯号。服务在**至多一轮整份记录有误**的前提下给出推断：

- 接法唯一 → 交灯号↔通道对照表；
- 仍有多解 → 继续试灯；
- 无任何相容接法 → 报记录矛盾。

在试灯收口、**接线唯一**的任务上，再提供一套**提示单（cue sheet）API**：
按顺序录入最多 5000 条提示，每条只写要改的灯（0～100 整数亮度），其余灯沿
用此前最近设置、开场前全灭；灯光师可在单条提示内补录/更正/删去某盏灯的设
置；跳到任一条提示即按**核定接线**查全场通道亮度；舞监提交刚查到的整套亮度
即可锁定该条（对不上 409 退回、原状态保留），锁定只固定这一条的出光，改早
段提示后会标出“过期预览”，解锁即恢复按当前提示单出光。改单与跳查都走索引
聚合，不逐条重写或回放，重启后提示单与锁定状态仍在。

## 1. 原理

### 编码

每路通道分配一个二进制码字，码字第 r 位为 1 表示该通道在第 r 轮点亮。
灯在各轮“亮/灭”的观测序列就是它所接通道的码字（可能含错）。

码本由汉明 (7,4) 码**缩短**得到，任意两个码字的汉明距离 ≥ 3：

| 灯/通道数 n | 码本来源 | 轮数 |
|---|---|---|
| 2 | 3 位重复码 `{000,111}` | 3 |
| 3, 4 | 汉明 (7,4) 缩短 2 次 | 5 |
| 5, 6, 7, 8 | 汉明 (7,4) 缩短 1 次 | 6 |

最多 6 轮，满足“最多 7 轮查清”的约束。启动时会对所有 n 自检码距与码长。

### 容错证明（至多一轮整份记录有误）

设错误轮集合为 B，|B| ≤ 1，真实排列为 P*：

1. P* 与全部记录不一致的轮数恰为 |B| ≤ 1，必为候选；
2. 任意其他排列 P 至少把一盏灯接到不同通道；两通道码距 ≥ 3，即至少 3 轮的
   点亮集合不同，其中至多 |B| 轮是错误轮，因此 P 至少有 3−|B| ≥ 2 轮与
   记录不一致，不可能进入候选（候选门槛：不一致轮数 ≤ 1）。

故约定模型下推断永远唯一，且能指出疑似误记轮。若 ≥ 2 轮记录有问题，则可能
出现候选归零（报矛盾）或仍多解（在 7 轮上限内自动加试，仍不收敛则 409 提示
人工复核）。

### 推断实现

n ≤ 8 时全部排列仅 8! = 40320 个，直接枚举每个排列与已回填记录的不一致轮数，
保留 ≤ 1 的候选，简单、确定、可解释，无需近似。

## 2. 接口（启动后在 `/docs` 交互试用）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/sessions` | 录入灯号/通道号，生成整套试灯单 |
| POST | `/sessions/{id}/ticket` | 取当前未回填试灯单；未回填时重复取返回原单 |
| POST | `/sessions/{id}/rounds/{no}/result` | 回填该轮亮起的灯号 |
| GET  | `/sessions/{id}` | 查进度、候选数、对照表/矛盾状态 |
| GET  | `/health` | 健康检查 |

重传语义：

- 同一轮号、同一结果（按集合比较，顺序不限）重传 → 幂等，只算一次，200；
- 同一轮号、不同结果重传 → **409 退回**，原记录不覆盖，响应体带
  `existing` / `rejected` 便于核对。

任务状态：`open`（多解/进行中）、`unique`（对照表已确定）、
`contradiction`（记录矛盾）。

### 典型流程

```bash
# 1) 建任务
curl -X POST localhost:8000/sessions -H 'Content-Type: application/json' \
  -d '{"lights":["L1","L2","L3","L4"],"channels":[101,102,103,104]}'

# 2) 取单（返回 round_no 与本轮 lit_channels，其余通道关闭）
curl -X POST localhost:8000/sessions/<id>/ticket

# 3) 回填本轮亮起的灯号
curl -X POST localhost:8000/sessions/<id>/rounds/1/result \
  -H 'Content-Type: application/json' -d '{"lights_on":["L2","L4"]}'

# 4) 查结果
curl localhost:8000/sessions/<id>
```

## 2.5 提示单 API（走台跳查 / 锁定 / 解锁）

前置条件：试灯任务 `status=unique`（`GET /sessions/{id}` 给出唯一 `mapping`）。
首次调用 `POST /sessions/{id}/cue-sheet` 开通提示单时，把这份**核定接线**
（灯号→通道号）固化为快照；之后所有亮度查询都按该快照折算通道，即使试灯记录
后续有变动也不影响已核定的接线。对 `open`/`contradiction` 任务开通返回 409。

### 接口一览（均在 `/docs` 的 “提示单 Cue Sheet” 分组下可试）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/sessions/{id}/cue-sheet` | 开通提示单并固化核定接线；重复调用幂等返回原单（200） |
| GET  | `/sessions/{id}/cue-sheet` | 提示单元信息、核定接线、提示条数、已锁定提示号 |
| POST | `/sessions/{id}/cues` | 按顺序追加下一条提示（`title?` + 稀疏 `entries`），最多 5000 条，超限 409 |
| GET  | `/sessions/{id}/cues` | 全部提示及其显式灯设置（按提示号、接线灯序） |
| GET  | `/sessions/{id}/cues/{no}` | 单条提示的标题与稀疏设置 |
| GET  | `/sessions/{id}/cues/{no}/brightness` | **跳到任一条提示，查全场各通道亮度**（核心查询） |
| PUT  | `/sessions/{id}/cues/{no}/entries` | 补录/更正若干灯的亮度（按 灯+提示 upsert，0～100 整数） |
| DELETE | `/sessions/{id}/cues/{no}/entries/{light}` | 删去某盏灯在该条的设置（路径按灯号字符串匹配；重复删幂等） |
| DELETE | `/sessions/{id}/cues/{no}/entries` | 同上，请求体 `{"light": ...}` 按原始 int/str 类型删 |
| POST | `/sessions/{id}/cues/{no}/lock` | 舞监提交刚查到的整套亮度锁定该条；不符 409 退回、状态不变 |
| POST | `/sessions/{id}/cues/{no}/unlock` | 解锁，该条立即恢复按当前提示单出光（幂等） |

灯号/通道号沿用试灯 API 的 `int | str` 原样保留（响应里接线用
`[{"light": …, "channel": …}]` 数组，不经过 JSON 对象键，类型不丢失）。

### 继承与“开场前全灭”

每条提示只存**要改的灯**的一行（`cue_entries`，主键
`(session_id, cue_no, light_key)`）。某灯在第 `n` 条的有效亮度为：

```
value(灯 L, 提示 n) = 该灯 cue_no ≤ n 的最近一条显式设置；若从无设置则为 0
```

显式填 `0` 表示该提示让此灯明确熄灭（仍参与继承链）；**删去**某行则表示该灯
在本条不再有设置，重新沿用更早的最近值。锁定不进入继承链——后续提示永远只按
稀疏设置计算。

### 锁定的比较语义与“过期预览”

`GET .../brightness` 返回：

- `channels`：当前实际出光的全场通道亮度（未锁定=提示单计算值；锁定=锁定快照）；
- `by_channel`：`{通道号字符串: 亮度}`，可原样作为 `POST .../lock` 的
  `{"brightness": ...}` 提交（也接受 `[{"channel", "brightness"}, ...]` 数组）；
- `sheet_channels`：始终按**当前提示单**重算的该条亮度；
- `locked` / `lock`：锁定标记与快照（含 `locked_at`、`locked_by`）；
- `drift`：已锁定且锁定快照与当前提示单重算值不一致——即锁定后有人改了早段
  提示、锁定预览已过期。

锁定是一次 compare-and-set：服务端在同一个 `BEGIN IMMEDIATE` 事务内重算整套
亮度并与提交值逐通道比对，不一致返回 **409**，响应体带 `expected` /
`submitted`，且不写锁定、不动原状态（已锁定的提示再次锁定也返回 409，须先
解锁）。锁定只固定**这一条**的出光；解锁后 `channels` 立即等于
`sheet_channels`。

### 为什么上千条间隔也不用逐条重写/回放

- 跳查是一条 `MAX(cue_no) GROUP BY light_key` 的 greatest-n-per-group SQL，
  配合索引 `idx_cue_entries_light(session_id, light_key, cue_no)` 与主键
  自动索引完成（`EXPLAIN QUERY PLAN` 为覆盖索引搜索 + 主键回表），应用层不
  回放提示；
- 改单（补录/更正/删除）只对 `cue_entries` 一行做 upsert/delete，不重写任何
  后续提示，也不维护冗余的“每条每灯亮度”物化行；
- 实测（n=8 满配、5000 条提示、5000 条条目，TestClient 全栈）：跳到第 5000 条
  平均约 **8 ms/次**，早段单行改单约 **8 ms**，`GET /cues`（约 0.9 MB JSON）
  约 **0.3 s**；第 5001 条返回 409。

### `/docs` 演练脚本（锁定后改早段提示）

```bash
BASE=http://localhost:8000
# 1) 先按 README 前文走完试灯，拿到 status=unique 的 SID 与 mapping
SID=<试灯任务 id>

# 2) 开通提示单并录 3 条（L1->101, L2->102, L3->103, L4->104）
curl -X POST $BASE/sessions/$SID/cue-sheet
curl -X POST $BASE/sessions/$SID/cues -H 'Content-Type: application/json' \
  -d '{"title":"开场","entries":[{"light":"L1","value":10},{"light":"L2","value":20}]}'
curl -X POST $BASE/sessions/$SID/cues -H 'Content-Type: application/json' \
  -d '{"entries":[{"light":"L1","value":50}]}'
curl -X POST $BASE/sessions/$SID/cues -H 'Content-Type: application/json' -d '{"entries":[]}'

# 3) 灯光师跳到 cue3 查整套亮度：{"101":50,"102":20,"103":0,"104":0}
curl $BASE/sessions/$SID/cues/3/brightness

# 4) 舞监把刚查到的整套亮度提交锁定 cue3
curl -X POST $BASE/sessions/$SID/cues/3/lock -H 'Content-Type: application/json' \
  -d '{"brightness":{"101":50,"102":20,"103":0,"104":0},"locked_by":"stage-manager"}'

# 5) 灯光师改早段 cue1：更正 L2 20->5、补录 L3=9
curl -X PUT $BASE/sessions/$SID/cues/1/entries -H 'Content-Type: application/json' \
  -d '{"entries":[{"light":"L2","value":5},{"light":"L3","value":9}]}'

# 6) 再跳 cue3：channels 仍是锁定旧值（102=20），drift=true，
#    sheet_channels 已是新继承值（102=5,103=9）——这就是“过期预览”
curl $BASE/sessions/$SID/cues/3/brightness

# 7) 解锁：该条立即按当前提示单出光（101=50,102=5,103=9,104=0）
curl -X POST $BASE/sessions/$SID/cues/3/unlock
```

若第 4 步提交的是改单前的旧整套，锁定会直接 409 并回带 `expected`/
`submitted`，提示保持未锁定；用最新查询值重提即可锁定。

## 3. 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

SQLite 数据存放在命名卷 `lighttest-data`（容器内 `/data/lighttest.db`），
容器重启后任务、回填记录、提示单、条目与锁定状态都在，可继续取单/回填/跳查/
解锁。新增的提示单表在服务启动时 `CREATE TABLE IF NOT EXISTS` 自动建好，旧
数据卷无需迁移。

### 本地直接运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
LIGHTTEST_DB=data/lighttest.db uvicorn app.main:app --reload --port 8000
```

## 4. 自测

```bash
python tests/selftest.py        # 试灯 API：8 组用例，无需 pytest
python tests/cue_selftest.py    # 提示单 API：9 组用例，无需 pytest
```

`tests/selftest.py` 覆盖：码本码距/轮数自检、n=8 全流程、一轮误记仍唯一且定位
误记轮、两轮误记报矛盾、同值重传幂等/异值重传 409、重复取单返回原单、SQLite
重启续做、入参校验、收口后取单 409。

`tests/cue_selftest.py` 覆盖：开通门槛（未收口 409/不存在 404/重复开通幂等）、
稀疏继承与开场全灭、按核定接线折算通道、补录/更正/删除（含幂等删除与 int 灯号
+str 通道）、亮度整数与越界校验、锁定 CAS 成功/过期 409 退回且状态不变/重复
锁定 409、**锁定后改早段的 `drift` 过期预览与解锁跟随当前单**、后续提示不受
锁定影响、重启后提示单与锁定状态可查且可解锁、5000 条上限与千条跨度跳查/改单
性能、`/docs` 与 OpenAPI 暴露新接口。

## 5. 目录

```
app/
  codes.py        # 汉明码码本构造与自检
  solver.py       # 排列枚举推断（不一致轮数 ≤ 1 为候选）
  db.py           # SQLite 持久化（sessions/rounds 与 cue_sheets/cues/cue_entries/cue_locks，WAL）
  schemas.py      # Pydantic 模型（试灯 + 提示单）
  cue_router.py   # 提示单路由：录入/跳查/条目增改删/锁定 CAS/解锁/过期比对
  main.py         # FastAPI 路由与试灯状态机，挂载 cue_router
tests/
  selftest.py       # 试灯 API 自测
  cue_selftest.py   # 提示单 API 自测（含 5000 条规模与重启）
Dockerfile, docker-compose.yml
```
