# 文旅住宿人夜数供数 API

基于 **FastAPI + SQLite** 的住宿单供数服务: 按单号成批新增、更正、撤回住宿单,
自动区分**单城程 / 多城程**并按月核算各城市住宿人夜数。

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

## 二、目录结构

```
app/
  logic.py    纯函数: 区间合并、多城冲突识别、区间扣除、旅程拼接、月份分桶
  db.py       SQLite 连接、建表、事务、旅客级增量重算
  schemas.py  Pydantic 请求/响应模型与入参校验
  main.py     FastAPI 路由与应用装配
tests/        pytest 单元测试 + API 集成测试(27 个)
demo/         演示 payload 与一键演示脚本 demo.sh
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
| POST | `/orders` | 成批新增住宿单(单号 + 多条住宿条目) |
| POST | `/orders/correct` | 更正住宿单(整体替换条目, 新旧旅客均重算) |
| POST | `/orders/withdraw` | 撤回住宿单(标记 withdrawn, 夜晚移出统计) |
| GET | `/orders/{order_no}` | 查询住宿单与条目(含状态、版本号) |
| GET | `/stats/monthly?year=&month=[&city=]` | 各城市单城/多城人夜月报 |
| GET | `/passengers/{code}/trips` | 某旅客当前归属的连续旅程 |
| GET | `/health` | 健康检查 |

状态码: `201` 新增成功 / `200` 成功 / `404` 单号不存在 / `409` 重复单号、
已撤回等冲突 / `422` 入参校验失败 / `500` 内部失败(事务已回滚)。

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

## 六、测试

```bash
python -m pytest tests/ -q
```

- `tests/test_logic.py`: 区间合并、冲突识别、扣除、旅程拼接、月份分桶纯函数测试。
- `tests/test_api.py`: 端到端集成测试, 含去重、冲突断程、补报接通、更正重分类、
  撤回、错误码、事务回滚、长住不展开、批量、并发读写无 500 等场景。

## 七、实现说明与未完成项

见本仓库根目录 `NOTES.md`。
