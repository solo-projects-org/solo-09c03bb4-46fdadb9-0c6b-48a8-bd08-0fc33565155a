# 文旅住宿人夜数供数 API

基于 **FastAPI + SQLite** 的住宿单供数服务: 按单号成批新增、更正、撤回住宿单,
自动区分**单城程 / 多城程**并按月核算各城市住宿人夜数; 并支持统计员登记
**全域住宿报送收齐日(含当天)**, 只对已收齐且归属唯一的过夜日按原口径连程,
输出**已定单城 / 已定多城 / 待定**三类人夜数, 供公报编制员优先使用已能定类的人夜。

## 一、口径与规则

1. **人夜计算**: 入住日至离店前一日各计一夜, 即半开区间
   `[check_in, check_out)`, 夜数 = `check_out - check_in`(天)。
2. **同人同夜同城去重**: 同一旅客同一城市的重叠/相邻住宿先合并, 不重复计夜。
3. **多城同报夜不计**: 同一夜被两个及以上不同城市申报(冲突夜), 该夜从所有城市
   统计中剔除; 冲突造成的空档会把旅程断开。首尾相接(前一单离店日 = 后一单入住日)
   不算冲突。
4. **旅程归属**: 同一旅客归属唯一、连续的过夜日期连成一程; 缺报夜或冲突夜断开。
   整程只涉及一城为 **单城程(single)**, 否则为 **多城程(multi)**。
5. **月份归属**: 每一夜归入实际过夜所在的自然月; 跨月住宿按夜拆分到不同月份。
6. **增量重算**: 补报接通、更正拆开旅程时, 受影响旅客历史各月的归类同步更新。
   重算范围仅限订单新旧条目涉及的旅客, 其他旅客数据不触碰。
7. **不逐日展开**: 长住记录在数据库里始终是 1 条区间; 重算全程做区间运算,
   月报只读预聚合表 `passenger_monthly_stats`, 不回读住宿单逐日计算。
8. **事务原子性**: 住宿单落库与统计重算在同一个 `BEGIN IMMEDIATE` 事务内,
   任一步失败整体回滚, 已提交结果保持可查; 写入串行化、WAL 模式下读不阻塞写。
9. **全域收齐日(收齐口径三类人夜)**:
   - 统计员可登记全域收齐日 `C`(**含当天**), 即夜日期 `d <= C` 才算已收齐
     (半开边界为 `C+1`); 可重复确认到更晚日期(向后单调; 更早的手工登记返回 409)。
   - 收齐月报 `GET /stats/collection-monthly` 只使用**已收齐且归属唯一**的过夜日
     (先裁到 `C+1`, 再走第 2–4 条原口径), 连程后按程定三类:
     - **已定多城 `confirmed_multi`**: 一程涉及两城及以上(即使该程抵到收齐日);
     - **待定 `pending`**: 只涉及一城且连续到收齐日(该程包含收齐当天的夜,
       裁剪后右端恰为 `C+1`)——后续补报可能把它延长为单城或接通成多城;
     - **已定单城 `confirmed_single`**: 只涉及一城且在收齐日之前较早结束。
   - **收齐日自动回退**: 新增/更正/撤回若改变当前已收齐范围内
     **同一单、同一旅客、同一城市**的过夜记录(按新旧区间对称差定位),
     收齐日退到**最早变动夜的前一天**; 该回退与住宿单写入、统计重算在同一事务
     生效, 失败照旧整体回滚。写入响应的 `cutoff_change` 字段带回退明细,
     `GET /collection/cutoff/history` 保留全部登记/扩展/回退审计。
   - 收齐月报使用独立只读快照连接计算, 写入/重算处理期间新查询照常读取已提交数据;
     长住裁剪与定类全程区间运算, 不逐日展开。
   - 原 `/stats/monthly`(全量已提交区间的 single/multi 两分类)语义保持不变,
     与收齐口径视图并存。

## 二、目录结构

```
app/
  logic.py    纯函数: 区间合并、多城冲突识别、区间扣除、旅程拼接、月份分桶、
              收齐域裁剪、三类定类、最早变动夜定位
  db.py       SQLite 连接、建表、事务、旅客级增量重算、收齐日登记/回退/收齐月报
  schemas.py  Pydantic 请求/响应模型与入参校验
  main.py     FastAPI 路由与应用装配
tests/        pytest 单元测试 + API 集成测试(47 个)
demo/         演示 payload 与一键演示脚本 demo.sh、收齐口径演示 collection_demo.sh
Dockerfile
docker-compose.yml
requirements.txt
```

## 三、启动

### 方式 A: Docker Compose(推荐)

```bash
docker compose up -d --build
# 服务监听 http://localhost:8000, 数据持久化在命名卷 stats-data
curl http://localhost:8000/health
```

### 方式 B: 本地 Python

```bash
pip install -r requirements.txt
STATS_DB_PATH=./data/stats.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

交互式文档: `http://localhost:8000/docs`(Swagger UI)。

## 四、API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/orders` | 成批新增住宿单(单号 + 多条住宿条目); 可能在响应 `cutoff_change` 中回退收齐日 |
| POST | `/orders/correct` | 更正住宿单(整体替换条目, 新旧旅客均重算); 同上可能回退收齐日 |
| POST | `/orders/withdraw` | 撤回住宿单(标记 withdrawn, 夜晚移出统计); 同上可能回退收齐日 |
| GET | `/orders/{order_no}` | 查询住宿单与条目(含状态、版本号) |
| GET | `/stats/monthly?year=&month=[&city=]` | 各城市单城/多城人夜月报(全量已提交口径) |
| **POST/PUT** | **`/collection/cutoff`** | **统计员登记/向后确认全域收齐日 `{"cutoff_date":"YYYY-MM-DD"}`(含当天)** |
| **GET** | **`/collection/cutoff`** | **查询当前收齐日与版本(未登记时 `cutoff_date=null`)** |
| **GET** | **`/collection/cutoff/history`** | **收齐日登记/扩展/自动回退审计记录** |
| **GET** | **`/stats/collection-monthly?year=&month=[&city=]`** | **收齐口径月报: 收齐日 + 各城市已定单城/已定多城/待定三类人夜(别名 `/stats/collection`)** |
| GET | `/passengers/{code}/trips` | 某旅客当前归属的连续旅程 |
| GET | `/health` | 健康检查 |

状态码: `201` 新增成功 / `200` 成功 / `404` 单号不存在 / `409` 重复单号、
已撤回等冲突、手工登记早于当前收齐日 / `422` 入参校验失败 / `500` 内部失败
(事务已回滚)。

## 五、演示请求

服务启动后执行(脚本可重复运行, 开头会先清理演示单号):

```bash
./demo/demo.sh
```

演示覆盖: 批量多旅客新增、多城连住归类、多城冲突夜剔除与断程、跨月归属、
长住不逐日展开、更正后旅程接通与历史月份重分类、撤回移除、各类错误码。
也可手工调用, 例如:

```bash
curl -X POST http://localhost:8000/orders \
  -H 'Content-Type: application/json' \
  -d '{"order_no":"ORD-001","entries":[
    {"passenger_code":"T-A1B2","city":"北京",
     "check_in":"2026-03-01","check_out":"2026-03-05"}]}'

curl "http://localhost:8000/stats/monthly?year=2026&month=3"
```

### 5.1 收齐日与三类人夜(本次新增, 可直接试跑)

一键脚本(建议在干净库上运行; 脚本会逐步打印预期与实际 JSON):

```bash
./demo/collection_demo.sh          # 默认 http://localhost:8000
# 或: BASE_URL=http://localhost:8000 ./demo/collection_demo.sh
```

手工可试跑的 API 请求(按顺序; 先报送数据, 再登记收齐日):

```bash
# 1) 报送 4 张场景单(也可用 demo/coll_01..04 四个 payload 文件)
curl -X POST http://localhost:8000/orders -H 'Content-Type: application/json' \
  -d '{"order_no":"COL-01","entries":[
    {"passenger_code":"P-A","city":"北京","check_in":"2026-03-01","check_out":"2026-03-05"}]}'
curl -X POST http://localhost:8000/orders -H 'Content-Type: application/json' \
  -d '{"order_no":"COL-02","entries":[
    {"passenger_code":"P-B","city":"北京","check_in":"2026-03-02","check_out":"2026-03-04"},
    {"passenger_code":"P-B","city":"天津","check_in":"2026-03-04","check_out":"2026-03-07"}]}'
curl -X POST http://localhost:8000/orders -H 'Content-Type: application/json' \
  -d '{"order_no":"COL-03","entries":[
    {"passenger_code":"P-C","city":"天津","check_in":"2026-03-05","check_out":"2026-03-12"}]}'
curl -X POST http://localhost:8000/orders -H 'Content-Type: application/json' \
  -d '{"order_no":"COL-04","entries":[
    {"passenger_code":"P-D","city":"上海","check_in":"2026-01-01","check_out":"2027-01-01"}]}'

# 2) 统计员登记全域收齐日 = 2026-03-10(含当天); 重复登记同一天幂等
curl -X POST http://localhost:8000/collection/cutoff \
  -H 'Content-Type: application/json' -d '{"cutoff_date":"2026-03-10"}'

# 3) 按月(可加 &city=北京)查收齐日与三类人夜
curl -G "http://localhost:8000/stats/collection-monthly" \
  --data-urlencode year=2026 --data-urlencode month=3
curl -G "http://localhost:8000/stats/collection-monthly" \
  --data-urlencode year=2026 --data-urlencode month=1 --data-urlencode city=上海

# 4) 继续确认到更晚日期(更早日期返回 409)
curl -X POST http://localhost:8000/collection/cutoff \
  -H 'Content-Type: application/json' -d '{"cutoff_date":"2026-03-15"}'

# 5) 更正 COL-03 增加北京段并与天津首尾相接 -> 响应 cutoff_change 显示
#    收齐日自动退到最早变动夜 2026-03-12 的前一天 2026-03-11
curl -X POST http://localhost:8000/orders/correct -H 'Content-Type: application/json' \
  -d '{"order_no":"COL-03","entries":[
    {"passenger_code":"P-C","city":"天津","check_in":"2026-03-05","check_out":"2026-03-12"},
    {"passenger_code":"P-C","city":"北京","check_in":"2026-03-12","check_out":"2026-03-15"}]}'

# 6) 查看当前收齐日与审计历史
curl http://localhost:8000/collection/cutoff
curl http://localhost:8000/collection/cutoff/history
```

在上述数据、`C=2026-03-10` 下, `2026-03` 收齐月报的关键结果为:
北京 `confirmed_single=4, confirmed_multi=2`; 天津 `confirmed_multi=3, pending=6`;
上海 `pending=10`(长住 3 月只计 01–10 共 10 夜); `2026-01` 上海 `pending=31`。
完整"登记 → 三类查询 → 延期 → 更正触发回退 → 重新确认 → 新增再回退 → 终态"
流程见 `demo/collection_demo.sh` 的实测输出(已在本机干净库跑通)。

## 六、测试

```bash
python -m pytest tests/ -q
```

- `tests/test_logic.py`: 区间合并、冲突识别、扣除、旅程拼接、月份分桶纯函数测试。
- `tests/test_api.py`: 端到端集成测试, 含去重、冲突断程、补报接通、更正重分类、
  撤回、错误码、事务回滚、长住不展开、批量、并发读写无 500 等场景。
- `tests/test_collection.py`: 收齐日登记生命周期、三类定类(含抵收齐日的单城程
  待定、抵界多城仍已定多城、冲突在收齐口径下剔除)、跨月/长住裁剪、城市过滤、
  新增/更正/撤回的收齐日自动回退(对称差与最早变动夜、含当天边界)、回退与写入
  同事务回滚、审计历史、收齐查询并发无 500 等 20 个场景。

## 七、实现说明与未完成项

见本仓库根目录 `NOTES.md`。
