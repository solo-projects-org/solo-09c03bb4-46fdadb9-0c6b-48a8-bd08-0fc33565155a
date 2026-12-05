"""FastAPI 路由与应用装配。"""
from __future__ import annotations

import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from . import db
from .schemas import (
    CollectionCityStatOut,
    CollectionMonthlyOut,
    CollectionTotalsOut,
    CutoffChangeOut,
    CutoffHistoryOut,
    CutoffOut,
    CutoffRegisterIn,
    EntryOut,
    MonthlyStatOut,
    OrderCorrection,
    OrderOut,
    OrderSubmit,
    RecomputeResult,
    TripOut,
    WithdrawIn,
)

DB_PATH = os.environ.get("STATS_DB_PATH", "/data/stats.db")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    conn = db.connect(DB_PATH)
    db.init_db(conn)
    _app.state.conn = conn
    try:
        yield
    finally:
        conn.close()


app = FastAPI(
    title="文旅住宿人夜数供数 API",
    description=(
        "按单号成批新增/更正/撤回住宿单, 自动重算受影响旅客的连续旅程 "
        "与各城市单城程/多城程人夜月表; 并支持全域住宿报送收齐日登记, "
        "按收齐口径输出已定单城/已定多城/待定三类人夜数。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


def get_conn() -> sqlite3.Connection:
    return app.state.conn


@app.exception_handler(sqlite3.Error)
def _sqlite_error_handler(_request, exc: sqlite3.Error):  # pragma: no cover
    return JSONResponse(status_code=500, content={"detail": f"数据库错误: {exc}"})


def _handle_write_error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    return HTTPException(status_code=500, detail=f"处理失败, 数据已回滚: {exc}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# 住宿单写入
# --------------------------------------------------------------------------- #
def _insert_order(conn: sqlite3.Connection, payload: OrderSubmit) -> list[str]:
    existing = conn.execute(
        "SELECT 1 FROM orders WHERE order_no = ?", (payload.order_no,)
    ).fetchone()
    if existing is not None:
        raise HTTPException(status_code=409, detail=f"单号 {payload.order_no} 已存在")

    now = _now()
    conn.execute(
        "INSERT INTO orders (order_no, status, created_at, updated_at, version)"
        " VALUES (?, 'active', ?, ?, 1)",
        (payload.order_no, now, now),
    )
    passengers: set[str] = set()
    for e in payload.entries:
        conn.execute(
            "INSERT INTO order_entries"
            " (order_no, passenger_code, city, check_in, check_out)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                payload.order_no,
                e.passenger_code,
                e.city,
                e.check_in.isoformat(),
                e.check_out.isoformat(),
            ),
        )
        passengers.add(e.passenger_code)
    return sorted(passengers)


@app.post("/orders", response_model=RecomputeResult, status_code=201)
def submit_order(payload: OrderSubmit, conn: sqlite3.Connection = Depends(get_conn)):
    """成批新增一张住宿单, 并重算其涉及旅客。

    若新条目在当前已收齐范围内产生过夜记录, 收齐日在同一事务内
    自动退到最早变动夜的前一天; 任一步失败整体回滚。
    """
    cutoff_change = None
    try:
        with db.transaction(conn):
            passengers = _insert_order(conn, payload)
            for p in passengers:
                db.recompute_passenger(conn, p)
            new_map = db.order_interval_map(conn, payload.order_no)
            change = db.retreat_cutoff_for_order(
                conn, {}, new_map, payload.order_no, _now()
            )
            if change is not None:
                cutoff_change = CutoffChangeOut(**change)
    except Exception as exc:
        raise _handle_write_error(exc)
    return RecomputeResult(
        order_no=payload.order_no,
        action="submitted",
        recomputed_passengers=passengers,
        cutoff_change=cutoff_change,
    )


@app.post("/orders/correct", response_model=RecomputeResult)
def correct_order(payload: OrderCorrection, conn: sqlite3.Connection = Depends(get_conn)):
    """更正住宿单: 整体替换条目, 新旧条目涉及的旅客全部重算。

    补报使旅程接通、或更正使旅程拆开时, 该旅客历史各月归类随之更新。
    若更正改变已收齐范围内的过夜记录, 收齐日按最早变动夜自动回退。
    """
    cutoff_change = None
    try:
        with db.transaction(conn):
            row = conn.execute(
                "SELECT status, version FROM orders WHERE order_no = ?",
                (payload.order_no,),
            ).fetchone()
            if row is None:
                raise HTTPException(
                    status_code=404, detail=f"单号 {payload.order_no} 不存在"
                )
            if row["status"] != "active":
                raise HTTPException(
                    status_code=409, detail=f"单号 {payload.order_no} 已撤回, 不能更正"
                )

            old_passengers = set(db.affected_passengers_of_order(conn, payload.order_no))
            # 更正前的旧条目区间, 用于按对称差定位最早变动夜。
            old_map = db.order_interval_map(conn, payload.order_no)
            conn.execute(
                "DELETE FROM order_entries WHERE order_no = ?", (payload.order_no,)
            )
            new_passengers: set[str] = set()
            for e in payload.entries:
                conn.execute(
                    "INSERT INTO order_entries"
                    " (order_no, passenger_code, city, check_in, check_out)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        payload.order_no,
                        e.passenger_code,
                        e.city,
                        e.check_in.isoformat(),
                        e.check_out.isoformat(),
                    ),
                )
                new_passengers.add(e.passenger_code)

            conn.execute(
                "UPDATE orders SET status='active', updated_at=?, version=? WHERE order_no=?",
                (_now(), row["version"] + 1, payload.order_no),
            )

            for p in sorted(old_passengers | new_passengers):
                db.recompute_passenger(conn, p)

            new_map = db.order_interval_map(conn, payload.order_no)
            change = db.retreat_cutoff_for_order(
                conn, old_map, new_map, payload.order_no, _now()
            )
            cutoff_change = CutoffChangeOut(**change) if change is not None else None
    except Exception as exc:
        raise _handle_write_error(exc)
    return RecomputeResult(
        order_no=payload.order_no,
        action="corrected",
        recomputed_passengers=sorted(old_passengers | new_passengers),
        cutoff_change=cutoff_change,
    )


@app.post("/orders/withdraw", response_model=RecomputeResult)
def withdraw_order(payload: WithdrawIn, conn: sqlite3.Connection = Depends(get_conn)):
    """撤回住宿单: 订单标记 withdrawn, 其夜晚从统计中移除并重算。

    撤回若移走了已收齐范围内的过夜记录, 收齐日在同一事务内自动回退。
    """
    cutoff_change = None
    try:
        with db.transaction(conn):
            row = conn.execute(
                "SELECT status, version FROM orders WHERE order_no = ?",
                (payload.order_no,),
            ).fetchone()
            if row is None:
                raise HTTPException(
                    status_code=404, detail=f"单号 {payload.order_no} 不存在"
                )
            if row["status"] == "withdrawn":
                raise HTTPException(
                    status_code=409, detail=f"单号 {payload.order_no} 已撤回"
                )

            passengers = db.affected_passengers_of_order(conn, payload.order_no)
            # 撤回后订单不再有活跃过夜覆盖: 旧区间 vs 空覆盖做对称差。
            old_map = db.order_interval_map(conn, payload.order_no)
            conn.execute(
                "UPDATE orders SET status='withdrawn', updated_at=?, version=?"
                " WHERE order_no=?",
                (_now(), row["version"] + 1, payload.order_no),
            )
            for p in passengers:
                db.recompute_passenger(conn, p)

            change = db.retreat_cutoff_for_order(
                conn, old_map, {}, payload.order_no, _now()
            )
            if change is not None:
                cutoff_change = CutoffChangeOut(**change)
    except Exception as exc:
        raise _handle_write_error(exc)
    return RecomputeResult(
        order_no=payload.order_no,
        action="withdrawn",
        recomputed_passengers=passengers,
        cutoff_change=cutoff_change,
    )


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #
@app.get("/orders/{order_no}", response_model=OrderOut)
def get_order(order_no: str, conn: sqlite3.Connection = Depends(get_conn)):
    row = conn.execute(
        "SELECT * FROM orders WHERE order_no = ?", (order_no,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"单号 {order_no} 不存在")
    entries = [
        EntryOut(
            passenger_code=r["passenger_code"],
            city=r["city"],
            check_in=r["check_in"],
            check_out=r["check_out"],
            nights=(
                datetime.fromisoformat(r["check_out"]).date()
                - datetime.fromisoformat(r["check_in"]).date()
            ).days,
        )
        for r in conn.execute(
            "SELECT * FROM order_entries WHERE order_no = ? ORDER BY id",
            (order_no,),
        ).fetchall()
    ]
    return OrderOut(
        order_no=row["order_no"],
        status=row["status"],
        version=row["version"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        entries=entries,
    )


@app.get("/stats/monthly", response_model=list[MonthlyStatOut])
def monthly_stats(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    city: str | None = Query(None, description="可选, 仅查某城市"),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """月报: 直接读预聚合表, 不回读住宿单、不逐日展开。

    每夜归入实际过夜所在月份; 返回各城市单城程与多城程人夜数。
    """
    sql = (
        "SELECT city, year, month, trip_type, SUM(nights) AS nights"
        " FROM passenger_monthly_stats"
        " WHERE year = ? AND month = ?"
    )
    params: list = [year, month]
    if city is not None:
        sql += " AND city = ?"
        params.append(city.strip())
    sql += " GROUP BY city, year, month, trip_type ORDER BY city"

    bucket: dict[str, dict[str, int]] = {}
    for r in conn.execute(sql, params).fetchall():
        b = bucket.setdefault(r["city"], {"single": 0, "multi": 0})
        b[r["trip_type"]] = r["nights"]

    return [
        MonthlyStatOut(
            city=c,
            year=year,
            month=month,
            single_city_nights=b["single"],
            multi_city_nights=b["multi"],
            total_nights=b["single"] + b["multi"],
        )
        for c, b in sorted(bucket.items())
    ]


# --------------------------------------------------------------------------- #
# 全域收齐日 + 收齐口径三类人夜(已定单城 / 已定多城 / 待定)
# --------------------------------------------------------------------------- #
@app.post("/collection/cutoff", response_model=CutoffOut)
@app.put("/collection/cutoff", response_model=CutoffOut)
def register_collection_cutoff(
    payload: CutoffRegisterIn, conn: sqlite3.Connection = Depends(get_conn)
):
    """统计员登记全域住宿报送收齐日(含当天), 并可继续确认到更晚日期。

    手工登记只允许向后(或相同日期幂等); 更早的日期返回 409。
    数据写入造成的回退由 /orders* 接口在同一事务内自动完成。
    """
    try:
        with db.transaction(conn):
            info = db.register_cutoff(conn, payload.cutoff_date, _now())
    except db.CutoffConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise _handle_write_error(exc)
    return CutoffOut(
        cutoff_date=info["cutoff_date"],
        version=info["version"],
        registered_at=info["created_at"],
        updated_at=info["updated_at"],
    )


@app.get("/collection/cutoff", response_model=CutoffOut)
def get_collection_cutoff(conn: sqlite3.Connection = Depends(get_conn)):
    """查询当前全域收齐日; 尚未登记时返回 cutoff_date=null。"""
    row = db.get_cutoff_row(conn)
    if row is None:
        return CutoffOut(cutoff_date=None, version=0)
    return CutoffOut(
        cutoff_date=date.fromisoformat(row["cutoff_date"]),
        version=row["version"],
        registered_at=row["created_at"],
        updated_at=row["updated_at"],
    )


@app.get("/collection/cutoff/history", response_model=list[CutoffHistoryOut])
def collection_cutoff_history(conn: sqlite3.Connection = Depends(get_conn)):
    """收齐日登记/确认/自动回退的审计记录(最新在前)。"""
    return [
        CutoffHistoryOut(
            id=r["id"],
            cutoff_date=date.fromisoformat(r["cutoff_date"]),
            action=r["action"],
            reason=r["reason"],
            order_no=r["order_no"],
            changed_night=(
                date.fromisoformat(r["changed_night"])
                if r["changed_night"]
                else None
            ),
            created_at=r["created_at"],
        )
        for r in db.list_cutoff_history(conn)
    ]


@app.get("/stats/collection-monthly", response_model=CollectionMonthlyOut)
def collection_monthly_stats(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    city: str | None = Query(None, description="可选, 仅查某城市"),
):
    """收齐口径月报: 返回当前全域收齐日与各城市三类人夜数。

    只用夜日期 <= 收齐日且归属唯一(多城冲突夜已按原口径剔除)的过夜日,
    按原口径连程后定类:

    * ``confirmed_multi_nights`` 已定多城: 一程涉及两城及以上;
    * ``confirmed_single_nights`` 已定单城: 仅一城且较早结束的单城程;
    * ``pending_nights`` 待定: 仅一城且连续到收齐日(覆盖收齐当天夜)。

    使用独立只读快照连接计算, 写入/重算期间查询照常读取已提交数据。
    """
    city_filter = city.strip() if city is not None and city.strip() else None
    reader = db.connect_snapshot_reader(DB_PATH)
    try:
        reader.execute("BEGIN")
        cutoff_row = db.get_cutoff_row(reader)
        cutoff = (
            date.fromisoformat(cutoff_row["cutoff_date"])
            if cutoff_row is not None
            else None
        )
        agg = db.compute_collection_monthly(
            reader, year, month, city_filter, cutoff
        )
        reader.execute("COMMIT")
    except Exception:
        try:
            reader.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        reader.close()

    items: list[CollectionCityStatOut] = []
    totals = {"confirmed_single": 0, "confirmed_multi": 0, "pending": 0}
    for c in sorted(agg):
        b = agg[c]
        single = b["confirmed_single"]
        multi = b["confirmed_multi"]
        pending = b["pending"]
        items.append(
            CollectionCityStatOut(
                city=c,
                confirmed_single_nights=single,
                confirmed_multi_nights=multi,
                pending_nights=pending,
                total_nights=single + multi + pending,
            )
        )
        totals["confirmed_single"] += single
        totals["confirmed_multi"] += multi
        totals["pending"] += pending

    return CollectionMonthlyOut(
        year=year,
        month=month,
        cutoff_date=cutoff,
        items=items,
        totals=CollectionTotalsOut(
            confirmed_single_nights=totals["confirmed_single"],
            confirmed_multi_nights=totals["confirmed_multi"],
            pending_nights=totals["pending"],
            total_nights=sum(totals.values()),
        ),
    )


# 便于按直觉命名调用的同义路径。
app.add_api_route(
    "/stats/collection",
    collection_monthly_stats,
    methods=["GET"],
    response_model=CollectionMonthlyOut,
    include_in_schema=True,
)


@app.get("/passengers/{passenger_code}/trips", response_model=list[TripOut])
def passenger_trips(passenger_code: str, conn: sqlite3.Connection = Depends(get_conn)):
    """查询某旅客当前归属的全部连续旅程, 便于核对补报接通/更正拆开。"""
    rows = conn.execute(
        "SELECT * FROM passenger_trips WHERE passenger_code = ? ORDER BY trip_seq",
        (passenger_code,),
    ).fetchall()
    return [
        TripOut(
            passenger_code=r["passenger_code"],
            trip_seq=r["trip_seq"],
            trip_type=r["trip_type"],
            start_date=r["start_date"],
            end_date=r["end_date"],
            cities=r["cities"].split(",") if r["cities"] else [],
        )
        for r in rows
    ]


@app.get("/health")
def health(conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("SELECT 1").fetchone()
    return {"status": "ok"}
