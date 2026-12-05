# 实现说明、实测结果与未完成项

## 一、实现内容

### 1. 数据模型(SQLite, 见 `app/db.py`)

| 表 | 作用 |
| --- | --- |
| `orders` | 单号主表, 状态 `active/withdrawn`、版本号 `version`、时间戳 |
| `order_entries` | 住宿条目(旅客代号、城市、入住日、离店日), 只存区间, **不按天展开** |
| `passenger_trips` | 重算出的旅客连续旅程(单城/多城、起止、城市列表), 供核对 |
| `passenger_monthly_stats` | 预聚合月报: (旅客, 城市, 年, 月, 旅程类型) → 人夜数 |

所有日期以 ISO 文本存半开区间 `[check_in, check_out)`。开启 WAL、外键、
`busy_timeout=5000`。

### 2. 重算流水线(`app/logic.py` + `db.recompute_passenger`)

1. 取该旅客全部 **active** 住宿条目, 按城市合并重叠/相邻区间;
2. 扫线法找出被 ≥2 个城市同时覆盖的**冲突夜区间**(同日期先处理 end 再处理
   start, 保证首尾相接不误判);
3. 各城区间扣除冲突夜, 得到有效分段;
4. 有效分段按时间排序, 首尾相接拼成连续旅程, 空档(缺报/冲突)断开;
   整程一城为 single, 否则 multi;
5. 分段按实际过夜月份切桶(迭代次数 = 跨越月数, 与天数无关), upsert 进月表。

重算先删该旅客旧旅程/旧月表再重建, 因此补报接通、更正拆开时历史月份归类自动更新;
范围只限订单涉及旅客。

### 3. 事务与并发

- 每个写接口整体包在 `db.transaction()` 的 `BEGIN IMMEDIATE` 中, 住宿单写入与
  统计重算同提交同回滚; 校验类错误在进入事务前由 Pydantic 拦截(422)。
- 进程内 `threading.RLock` 串行化写事务(单连接手工事务不可跨线程交错);
  WAL 下读不拿写锁, 重算期间月报查询照常返回已提交结果。

### 4. 接口

新增 `POST /orders`、更正 `POST /orders/correct`、撤回 `POST /orders/withdraw`、
单查询 `GET /orders/{no}`、月报 `GET /stats/monthly`、旅客旅程
`GET /passengers/{code}/trips`、`GET /health`。错误码: 404/409/422/500,
500 时数据已回滚、服务继续可用。

### 5. 部署与演示

`Dockerfile`(python:3.11-slim) + `docker-compose.yml`(命名卷持久化 `/data`、
healthcheck); `demo/` 下 6 个 payload 与可重入的 `demo.sh`。

## 二、实测结果(本机, Python 3.11.2)

> 本沙箱未安装 Docker, 故 Docker Compose 配置仅做静态检查, 运行实测使用
> 等效的本地 `uvicorn` 进程(同一应用代码与 SQLite 库)。

1. **自动化测试**: `python -m pytest tests/ -q` → **27 passed**。
   覆盖: 夜数口径、同城去重、多城冲突剔除与断程、首尾相接不算冲突、
   补报接通、更正后历史月份 single↔multi 重分类、撤回移除、跨月归属、
   长住 365 夜仅 1 条住宿记录 + 12 行月聚合、批量多旅客、404/409/422、
   重算抛错时整单回滚且服务可查、并发 8 线程 16 写 + 32 读无 500 且读不阻塞。
2. **端到端演示**: `demo/demo.sh` 在干净库上跑通, 8 个成功写(5×201/3×200)、
   4 个预期错误码(2×409、404、422), 无传输/解析错误。关键实测:
   - 多城冲突 5 夜全部剔除, 旅程断成两个单城程(北京 4 夜 + 天津 2 夜);
   - 更正使冲突解除并首尾相接后, 合成 1 个多城程, 天津 7 夜/北京 3 夜改归
     multi_city, 版本号升至 2;
   - 跨月单 01-30..02-02 正确拆为 1 月 2 夜、2 月 1 夜, 撤回后两月同步移除;
   - 长住 2026 全年: 住宿条目仍为 1 条, 月表 12 行合计 365 夜。
3. **并发实测**: 20 个并发更正 + 60 次并发月报查询, 读 **60/60 成功**且
   `total = single + multi` 不变量始终成立; 写仅出现 200 与预期 409, 无 500。
4. **SQLite 核验**: `PRAGMA journal_mode = wal`; 撤回单保留为 withdrawn。

## 三、未完成项 / 已知边界

1. **Docker 未在本机实跑**: 环境无 docker 可执行文件, `docker compose up`
   未做真机验证, 仅保证 Dockerfile/compose 语法与应用启动命令正确, 需在有
   Docker 的环境复验一次。
2. **多副本部署**: 当前写锁为进程内锁, 适合 compose 单副本; 若横向扩多副本
   共享同一 SQLite 文件, 需依赖 `BEGIN IMMEDIATE + busy_timeout` 重试, 或改用
   PostgreSQL 等网络数据库(接口与逻辑层无需改动, 仅替换存储层)。
3. **认证鉴权/限流**: 未实现, 默认可信内网使用; 公网部署需在网关或中间件补充。
4. **分页与时间范围**: 月报按"年+月"精确查询, 未做区间多月汇总接口;
   订单/旅程查询未加分页(当前数据量下足够)。
5. **时区**: 日期按自然日处理(无时区概念), 符合统计口径; 若来源带时间戳需
   先在入库前统一到目标时区的日期。
6. **演示脚本依赖 curl + jq**, 极简环境可用 `/docs` Swagger 手工替代。

---

## 四、收齐日 + 三类人夜(2026-12-05 本次新增)

需求: 公报编制员先用已能定类的住宿人夜。统计员登记**全域**住宿报送收齐到哪一天
(含当天, 可继续确认到更晚); 按月、城市查收齐日与**三类人夜数**; 只用已收齐且
归属唯一的过夜日、按原口径连程; 两城及以上=已定多城, 仅一城且连到收齐日=待定,
较早结束的单城程=已定单城; 新增/更正/撤回若改变已收齐范围内同一单/旅客/城市的
过夜记录, 收齐日退到最早变动夜前一天; 住宿单与收齐日一同生效、失败照旧;
长住仍按区间算; 处理期间新查询照常读已提交数据; Docker Compose 启动并附可试跑请求。

### 4.1 实际完成的改动

| 文件 | 改动 |
| --- | --- |
| `app/logic.py` | 新增 `collected_boundary`(C+1 半开边界)、`clip_intervals_to_collected`(区间裁剪, 不展开)、`CollectionTrip` 与 `build_collection_trips`(裁剪→原冲突扣除→连程→三类定类)、`earliest_changed_night`(新旧 `(旅客,城市)` 区间对称差求最早变动夜); 三个类别常量 |
| `app/db.py` | 新增 `collection_cutoff` 单行表(id=1)与 `collection_cutoff_history` 审计表(建表 IF NOT EXISTS, 旧库启动自动迁移); `register_cutoff`(registered/extended/unchanged, 更早抛 `CutoffConflict`)、`retreat_cutoff_for_order`(同事务回退+审计)、`order_interval_map`、`list_cutoff_history`、`connect_snapshot_reader`(独立快照读连接)、`compute_collection_monthly`(逐旅客走收齐流水线并按月分桶) |
| `app/schemas.py` | 新增 `CutoffRegisterIn/CutoffOut/CutoffHistoryOut/CutoffChangeOut/CollectionCityStatOut/CollectionTotalsOut/CollectionMonthlyOut`; `RecomputeResult` 增加可选 `cutoff_change`(旧客户端不受影响) |
| `app/main.py` | 新增 `POST|PUT /collection/cutoff`、`GET /collection/cutoff`、`GET /collection/cutoff/history`、`GET /stats/collection-monthly`(别名 `GET /stats/collection`); 三个写接口在同一 `db.transaction` 内接入收齐日回退并在响应返回 `cutoff_change`; 收齐月报用独立只读快照连接 `BEGIN` 一致读 |
| `tests/test_collection.py` | 新增 20 个测试(见 4.3) |
| `tests/test_api.py` | 清理夹具一并清空两张收齐表 |
| `demo/coll_01..06_*.json`、`demo/collection_demo.sh` | 6 个场景 payload + 可执行一键试跑脚本(含逐步预期说明) |
| `README.md` | 口径第 9 条、API 表、5.1 可试跑 curl 与预期数值、测试清单 |

关键语义决策(与需求逐条对应):

- **含当天**: 收齐日 C 的夜对应半开区间 `[C, C+1)`, 裁剪边界取 `C+1`;
  程裁剪后右端恰为 `C+1` 即"连到收齐日"→ 待定(覆盖收齐当天夜)。
- **三类互斥、按程定类**: 先按原口径(同城合并→多城冲突夜全剔→首尾相接拼程)
  在**裁剪后的已收齐夜域**上连程; 程内城市数 ≥2 一律已定多城(即使抵界);
  仅一城且 `end == C+1` 为待定; 仅一城且 `end < C+1` 为已定单城。
  冲突夜仍从所有类别剔除, 不计入任何一类("归属唯一")。
- **回退触发面**: 只检查被写订单自身的 `(旅客,城市)` 分组; 新增取新覆盖全部夜,
  更正/撤回取新旧覆盖对称差(含被删的旧夜与新增的夜), 与 C 比较后取最早变动夜;
  变动夜全部晚于 C 则不回退。回退目标 `最早变动夜 - 1 天`, 必然早于当前 C。
- **单调登记**: 手工登记只接受 ≥ 当前值(相等幂等 200; 更早 409), 向后推进;
  向后回退只允许由写入规则自动发生, 并留审计。
- **原子性**: 收齐日 UPDATE/审计 INSERT 与订单写入、条目替换、旅客重算在同一
  `BEGIN IMMEDIATE` 事务; 重算抛错时订单与收齐日一起回滚(有测试)。
- **并发读**: 收齐月报不使用写连接, 而用独立连接在显式 `BEGIN` 快照中读取,
  WAL 下读到的是事务开始时已提交的一致状态; 写入串行化锁与 busy_timeout 不变。
- **长住**: 裁剪、对称差、月份分桶全部区间运算; 365 夜长住只产生 1 条住宿记录,
  收齐裁剪后按桶计数(实测 1 月 31、2 月 28、3 月至 C=03-10 为 10)。
- 旧 `/stats/monthly` 两分类口径与预聚合表完全未改, 两套视图并存。

### 4.2 本机验证(实际执行)

> 沙箱无 docker 可执行文件/守护进程(自身运行在容器内, 无 docker socket),
> 故 Docker Compose 仍未真机 `up`; 运行实测使用 uv 建的 `.venv`
> (Python 3.11.2 + 项目锁定依赖)起 uvicorn, 与容器内同一应用代码。

1. **全量自动化测试**: `.venv/bin/python -m pytest tests/ -q`
   → **47 passed**(原 27 个全部保持通过 + 新增 20 个)。
2. **收齐演示端到端**: 全新临时库 `STATS_DB_PATH=/tmp/coll_e2e/stats.db` 起
   uvicorn(127.0.0.1:8000), 运行 `demo/collection_demo.sh`(exit=0),
   服务日志无 5xx/Traceback(写请求 5×201 + 1×200 更正, 登记/查询均 200)。
   实测关键数值与脚本预期逐条一致:
   - C=2026-03-10 的 2026-03: 北京 单城 4/多城 2; 天津 多城 3/待定 6;
     上海 待定 10; 合计 pending=16。2026-01 上海待定 31。
   - 延至 C=03-15: P-COL-C 天津程转为已定单城 7; 上海 3 月待定 15。
   - 更正 C3 增北京段: 响应 `cutoff_change` =
     `{previous 2026-03-15, cutoff 2026-03-11, changed_night 2026-03-12, version 3}`,
     同事务生效; 回退视图中 C3 天津 7 夜为待定、新增北京段被裁掉。
   - 重新确认 03-15 后 C3 合成多城: 天津多城 7、北京多城 3。
   - 新增 C5(北京 03-14..16)触发回退到 03-13(最早变动夜 03-14);
     该单在回退视图中整单不计; 再确认 03-15 后终态:
     北京 单城 4/多城 5/待定 2, 天津 多城 10, 上海 待定 15(三类齐全)。
   - `/collection/cutoff/history` 完整记录 registered/extended/retreated 6 条。
3. **基线演示回归**: 同一服务(已含收齐数据与收齐日)上运行原 `demo/demo.sh`,
   退出码 0, HTTP 码序列与基线完全一致: health 200、5×201、更正 200、撤回 200、
   预期错误 409/404/422/409, 无 5xx。混合写入还自然验证了回退链:
   基线 5 单依次把收齐日从 03-15 经 02-28、01-29 最终退到 2025-12-31
   (长住单最早夜 2026-01-01 驱动); 此时收齐月报 2026-03 为空,
   旧月报 2026-03 仍正确给出两数据集合并的
   上海 single 62、北京 single 10/multi 10、天津 multi 20, 账目自洽。
4. **旧库迁移**: 复制仓库自带 `data/demo.db`(基线演示后的 WAL 库, 无收齐表)
   到 `/tmp/migrate/demo.db` 并以其启动 8011 实例: 启动自动建表成功;
   旧月报数值不变(上海 single 31、北京 single 4/multi 5、天津 multi 10);
   登记 C=03-15 后收齐月报: 上海待定 15(长住抵界)、北京单城 4/多城 5、
   天津多城 10, 与手算一致。
5. **配置静态核对**: `docker-compose.yml` YAML 解析通过, 服务/端口/卷/环境变量/
   healthcheck 完整; `Dockerfile` 的 `COPY app ./app` 覆盖新代码、
   `requirements.txt` 未变(新功能只用标准库 datetime/sqlite/collections);
   `demo/collection_demo.sh` 与 `demo.sh` 均 `bash -n` 通过。
   (曾尝试下载独立 docker-compose 二进制做 `compose config`, 网络下载超时未完成;
   compose 文件相对基线未改动。)

### 4.3 新增测试清单(`tests/test_collection.py`, 20 个)

- 未登记收齐日: GET cutoff 为 null/version 0; 收齐月报空 items + 零总量。
- 登记生命周期: 首次 registered v1、同日幂等不增版本、PUT 同义、向后扩展 v2、
  更早 409 且提示、非法日期 422、审计动作顺序。
- 三类核心数值(4 个场景单 + 长住): 与 4.2 手算一致; 1/2/3 月分桶
  (31/28/10)、行内与总量自洽。
- 延期使"抵界待定"转为"较早结束已定单城"(6→7)。
- 两城程抵收齐边界仍判已定多城(不进待定)。
- 收齐口径下冲突 5 夜剔除并断程, 残余天津尾段 1 夜判待定。
- city 过滤、中文 query 编码、别名 `/stats/collection`、空月份。
- 新旧两套月报视图并存且数值不同(全量 single 7 vs 收齐 pending 6)。
- 新增回退: 03-14 变动 → C 03-15 退到 03-13; 回退后变动夜被裁; 重新确认后待定 2。
- 边界: 全部夜晚于 C 不回退; 入住日=C+1(夜晚于 C)不回退; 入住日=C(含当天)退到 C-1。
- 更正对称差: 增北京段最早夜 03-12 → 退 03-11; 同区间更正不回退;
  把早夜整体移到 4 月 → 最早删除夜 03-01 → 退 02-28。
- 撤回回退(03-03 首夜 → 03-02)且数据移除; 撤回全在收齐日后不回退。
- 未登记时写入不产生收齐行/历史。
- 重算 monkeypatch 抛错 → 500, 订单与收齐回退一并撤销, 历史无 retreated, 服务可查。
- 并发 12 更正 + 40 收齐查询(8 线程): 无 500, 写码全 200, 读响应不变量成立。
- 纯函数: `earliest_changed_night` 区间数学(新增/全晚/删早夜/长住起点)与
  `build_collection_trips` 三类判定 + 收齐日前无夜返回空。

### 4.4 仍未完成 / 已知边界(本次更新)

1. **Docker Compose 真机启动仍未验证**: 本沙箱无 docker CLI/守护进程且无 root,
   未能执行 `docker compose up -d --build`; 已用同代码本地 uvicorn 完成等价
   端到端验证, compose/Dockerfile 仅做 YAML/引用静态核对。需在带 Docker 的
   环境按 README 方式复验(建议 `docker compose down -v && docker compose up -d --build`
   后跑 `./demo/collection_demo.sh`)。
2. **收齐日为全局单值**: 按需求"全域"实现为单行登记表, 不支持按城市/月份分别
   设收齐日; 若未来需要分城市收齐进度, 表结构与查询需扩展。
3. **手工登记单调约束**: `POST /collection/cutoff` 拒绝早于当前的日期(409);
   向后回退只能由写入规则自动触发。若业务上需要统计员手工强制回退, 需另加
   带审计的管理接口(当前未提供, 测试中通过直接清表重置)。
4. **收齐月报为读时区间计算**: 不新增预聚合表, 数据量很大时每个查询逐旅客
   重走流水线(与现有旅客级重算同量级); 当前演示/测试规模秒级返回。后续可按
   `(cutoff_date, year, month)` 维护物化结果或加缓存。
5. 基线 NOTES 第三节的多副本、鉴权限流、分页、时区、jq 依赖等边界仍然存在,
   本次未改动。
