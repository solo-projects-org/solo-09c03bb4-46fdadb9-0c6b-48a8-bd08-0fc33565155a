"""SQLite 存储层: 建表、连接管理、增量重算。

设计要点
--------
* ``orders`` / ``order_entries`` 只保存住宿单事实, 不按天展开。
* ``passenger_trips`` 保存按旅客重算出的连续旅程(可查、可核对)。
* ``passenger_monthly_stats`` 是预聚合的供数结果, 月报只读它,
  绝不回读住宿单逐日重算。
* 所有写操作在单个事务里完成: 住宿单落库与统计结果同生共死,
  任一步失败整体回滚, 旧结果保持可查。
"""
from __future__ import annotations

import sqlite3
import threading
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Iterator

from .logic import (
    Interval,
    Segment,
    build_collection_trips,
    build_trips,
    earliest_changed_night,
    find_conflict_intervals,
    iter_month_buckets,
    merge_intervals,
    subtract_intervals,
)


class CutoffConflict(Exception):
    """手工登记的收齐日早于当前收齐日(登记只允许向后确认)。"""

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS orders (
    order_no      TEXT PRIMARY KEY,
    status        TEXT NOT NULL CHECK (status IN ('active', 'withdrawn')),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    version       INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS order_entries (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no       TEXT NOT NULL REFERENCES orders(order_no) ON DELETE CASCADE,
    passenger_code TEXT NOT NULL,
    city           TEXT NOT NULL,
    check_in       TEXT NOT NULL,   -- 入住日(含)
    check_out      TEXT NOT NULL,   -- 离店日(不含), 即半开区间右端
    CHECK (check_out > check_in)
);

CREATE INDEX IF NOT EXISTS idx_entries_passenger
    ON order_entries(passenger_code);
CREATE INDEX IF NOT EXISTS idx_entries_order
    ON order_entries(order_no);

CREATE TABLE IF NOT EXISTS passenger_trips (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    passenger_code TEXT NOT NULL,
    trip_seq       INTEGER NOT NULL,
    trip_type      TEXT NOT NULL CHECK (trip_type IN ('single', 'multi')),
    start_date     TEXT NOT NULL,
    end_date       TEXT NOT NULL,
    cities         TEXT NOT NULL,
    UNIQUE (passenger_code, trip_seq)
);
CREATE INDEX IF NOT EXISTS idx_trips_passenger
    ON passenger_trips(passenger_code);

CREATE TABLE IF NOT EXISTS passenger_monthly_stats (
    passenger_code TEXT NOT NULL,
    city           TEXT NOT NULL,
    year           INTEGER NOT NULL,
    month          INTEGER NOT NULL CHECK (month BETWEEN 1 AND 12),
    trip_type      TEXT NOT NULL CHECK (trip_type IN ('single', 'multi')),
    nights         INTEGER NOT NULL CHECK (nights >= 0),
    PRIMARY KEY (passenger_code, city, year, month, trip_type)
);
CREATE INDEX IF NOT EXISTS idx_stats_city_month
    ON passenger_monthly_stats(city, year, month);

-- 全域住宿报送收齐日(单行登记表, id 恒为 1)。
-- cutoff_date 含当天: 夜日期 <= cutoff_date 视为已收齐。
CREATE TABLE IF NOT EXISTS collection_cutoff (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    cutoff_date  TEXT NOT NULL,
    version      INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

-- 收齐日变更审计: 手工登记/向后确认, 以及写入触发的自动回退。
CREATE TABLE IF NOT EXISTS collection_cutoff_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    cutoff_date   TEXT NOT NULL,
    action        TEXT NOT NULL CHECK (action IN
                    ('registered', 'extended', 'unchanged', 'retreated')),
    reason        TEXT NOT NULL,
    order_no      TEXT,
    changed_night TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cutoff_history_time
    ON collection_cutoff_history(created_at);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    # check_same_thread=False: 配合 BEGIN IMMEDIATE + busy_timeout,
    # 允许 uvicorn 线程池共享同一连接(本服务写入均为短事务)。
    conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


# 进程内写锁: 单连接 + 手工事务必须串行写入, 避免多线程交错 BEGIN/COMMIT。
# WAL 模式下读操作不持有此锁, 重算期间月报查询照常进行。
_write_lock = threading.RLock()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式立即事务: 写锁在事务开始时获取, 避免写-写死锁。

    with 块内任何异常都会回滚, 保证"住宿单与供数一同生效, 失败照旧"。
    进程内通过 _write_lock 串行化; SQLite 层 BEGIN IMMEDIATE + busy_timeout
    再负责跨进程(如多容器挂载同一卷)的锁等待。
    """
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


# --------------------------------------------------------------------------- #
# 读取活跃住宿单
# --------------------------------------------------------------------------- #
def _load_active_intervals(
    conn: sqlite3.Connection, passenger_code: str
) -> dict[str, list[Interval]]:
    rows = conn.execute(
        """
        SELECT e.city, e.check_in, e.check_out
        FROM order_entries AS e
        JOIN orders AS o ON o.order_no = e.order_no
        WHERE e.passenger_code = ? AND o.status = 'active'
        """,
        (passenger_code,),
    ).fetchall()
    by_city: dict[str, list[Interval]] = defaultdict(list)
    for row in rows:
        by_city[row["city"]].append(
            Interval(
                date.fromisoformat(row["check_in"]),
                date.fromisoformat(row["check_out"]),
            )
        )
    return {city: merge_intervals(ivs) for city, ivs in by_city.items()}


# --------------------------------------------------------------------------- #
# 旅客级全量重算(增量范围仅限受影响旅客)
# --------------------------------------------------------------------------- #
def recompute_passenger(conn: sqlite3.Connection, passenger_code: str) -> None:
    """删除并重建某旅客的全部旅程与月度统计。

    只处理传入旅客, 不触碰其他旅客; 长住区间全程按区间运算, 不逐日展开。
    """
    city_intervals = _load_active_intervals(conn, passenger_code)

    # 1. 多城冲突夜: 同夜被两个城市申报, 该夜全部不计。
    conflicts = find_conflict_intervals(city_intervals)

    # 2. 各城合并区间扣除冲突夜, 得到有效分段。
    valid_segments: list[Segment] = []
    for city, intervals in sorted(city_intervals.items()):
        for iv in subtract_intervals(intervals, conflicts):
            valid_segments.append(Segment(city, iv.start, iv.end))

    # 3. 相邻分段拼接成连续旅程, 缺报/冲突空档断开。
    trips = build_trips(valid_segments)

    # 4. 旧结果整体清除后重建。
    conn.execute(
        "DELETE FROM passenger_trips WHERE passenger_code = ?",
        (passenger_code,),
    )
    conn.execute(
        "DELETE FROM passenger_monthly_stats WHERE passenger_code = ?",
        (passenger_code,),
    )

    for seq, trip in enumerate(trips, start=1):
        conn.execute(
            """
            INSERT INTO passenger_trips
                (passenger_code, trip_seq, trip_type, start_date, end_date, cities)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                passenger_code,
                seq,
                trip.trip_type,
                trip.start_date.isoformat(),
                trip.end_date.isoformat(),
                ",".join(trip.cities),
            ),
        )
        for seg in trip.segments:
            for year, month, nights in iter_month_buckets(seg.start, seg.end):
                # 同一旅程跨月时同一(城市,月,类型)可能多次出现, 用 upsert 累加。
                conn.execute(
                    """
                    INSERT INTO passenger_monthly_stats
                        (passenger_code, city, year, month, trip_type, nights)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (passenger_code, city, year, month, trip_type)
                    DO UPDATE SET nights = nights + excluded.nights
                    """,
                    (
                        passenger_code,
                        seg.city,
                        year,
                        month,
                        trip.trip_type,
                        nights,
                    ),
                )


def affected_passengers_of_order(
    conn: sqlite3.Connection, order_no: str
) -> list[str]:
    """订单新旧条目涉及的全部旅客(去重), 用于确定增量重算范围。"""
    rows = conn.execute(
        "SELECT DISTINCT passenger_code FROM order_entries WHERE order_no = ?",
        (order_no,),
    ).fetchall()
    return [r["passenger_code"] for r in rows]


# --------------------------------------------------------------------------- #
# 全域收齐日登记 / 自动回退 / 收齐口径三类人夜
# --------------------------------------------------------------------------- #
CUTOFF_SINGLETON_ID = 1


def get_cutoff_row(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM collection_cutoff WHERE id = ?",
        (CUTOFF_SINGLETON_ID,),
    ).fetchone()


def register_cutoff(
    conn: sqlite3.Connection, cutoff: date, now: str
) -> dict:
    """登记或向后确认全域收齐日(须在调用方事务内)。

    - 首次登记: action=registered;
    - 与当前相同: action=unchanged(幂等, 版本不变);
    - 更晚日期: action=extended, 版本 +1;
    - 更早日期: 抛 ``CutoffConflict``(409)。回退只能由数据写入按规则自动发生。
    """
    iso = cutoff.isoformat()
    row = get_cutoff_row(conn)
    if row is None:
        conn.execute(
            "INSERT INTO collection_cutoff"
            " (id, cutoff_date, version, created_at, updated_at)"
            " VALUES (?, ?, 1, ?, ?)",
            (CUTOFF_SINGLETON_ID, iso, now, now),
        )
        conn.execute(
            "INSERT INTO collection_cutoff_history"
            " (cutoff_date, action, reason, order_no, changed_night, created_at)"
            " VALUES (?, 'registered', ?, NULL, NULL, ?)",
            (iso, "统计员登记全域住宿报送收齐日(含当天)", now),
        )
        return {
            "cutoff_date": cutoff,
            "previous_cutoff_date": None,
            "action": "registered",
            "version": 1,
            "created_at": now,
            "updated_at": now,
        }

    current = date.fromisoformat(row["cutoff_date"])
    if cutoff < current:
        raise CutoffConflict(
            f"收齐日只能向后确认: 当前收齐日为 {current.isoformat()}, "
            f"不能登记更早的 {iso}; 已收齐范围内的数据变更会由写入接口"
            "按规则自动回退收齐日。"
        )
    if cutoff == current:
        return {
            "cutoff_date": current,
            "previous_cutoff_date": current,
            "action": "unchanged",
            "version": row["version"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    new_version = row["version"] + 1
    conn.execute(
        "UPDATE collection_cutoff SET cutoff_date = ?, version = ?, updated_at = ?"
        " WHERE id = ?",
        (iso, new_version, now, CUTOFF_SINGLETON_ID),
    )
    conn.execute(
        "INSERT INTO collection_cutoff_history"
        " (cutoff_date, action, reason, order_no, changed_night, created_at)"
        " VALUES (?, 'extended', ?, NULL, NULL, ?)",
        (iso, "统计员确认全域收齐范围延至更晚日期", now),
    )
    return {
        "cutoff_date": cutoff,
        "previous_cutoff_date": current,
        "action": "extended",
        "version": new_version,
        "created_at": row["created_at"],
        "updated_at": now,
    }


def order_interval_map(
    conn: sqlite3.Connection, order_no: str
) -> dict[tuple[str, str], list[Interval]]:
    """读取一张订单全部条目的区间, 按 (旅客, 城市) 分组(不合并)。"""
    rows = conn.execute(
        "SELECT passenger_code, city, check_in, check_out"
        " FROM order_entries WHERE order_no = ?",
        (order_no,),
    ).fetchall()
    mapping: dict[tuple[str, str], list[Interval]] = defaultdict(list)
    for r in rows:
        mapping[(r["passenger_code"], r["city"])].append(
            Interval(
                date.fromisoformat(r["check_in"]),
                date.fromisoformat(r["check_out"]),
            )
        )
    return dict(mapping)


def retreat_cutoff_for_order(
    conn: sqlite3.Connection,
    old_map: dict[tuple[str, str], list[Interval]],
    new_map: dict[tuple[str, str], list[Interval]],
    order_no: str,
    now: str,
) -> dict | None:
    """写入后按规则回退收齐日(须在同一事务内)。

    若本次写入改变了当前已收齐范围内同一订单/旅客/城市的过夜记录,
    把收齐日退到最早变动夜的前一天, 并写审计; 否则返回 None。
    尚未登记收齐日时不动作。
    """
    row = get_cutoff_row(conn)
    if row is None:
        return None
    cutoff = date.fromisoformat(row["cutoff_date"])
    earliest = earliest_changed_night(old_map, new_map, cutoff)
    if earliest is None:
        return None

    new_cutoff = earliest - timedelta(days=1)
    previous = cutoff
    new_version = row["version"] + 1
    conn.execute(
        "UPDATE collection_cutoff SET cutoff_date = ?, version = ?, updated_at = ?"
        " WHERE id = ?",
        (new_cutoff.isoformat(), new_version, now, CUTOFF_SINGLETON_ID),
    )
    reason = (
        f"订单 {order_no} 的新增/更正/撤回改变了已收齐范围内同一订单、"
        f"同一旅客、同一城市的过夜记录; 最早变动夜为 {earliest.isoformat()}, "
        f"收齐日退到其前一天 {new_cutoff.isoformat()}"
    )
    conn.execute(
        "INSERT INTO collection_cutoff_history"
        " (cutoff_date, action, reason, order_no, changed_night, created_at)"
        " VALUES (?, 'retreated', ?, ?, ?, ?)",
        (new_cutoff.isoformat(), reason, order_no, earliest.isoformat(), now),
    )
    return {
        "previous_cutoff_date": previous,
        "cutoff_date": new_cutoff,
        "changed_night": earliest,
        "order_no": order_no,
        "version": new_version,
    }


def list_cutoff_history(
    conn: sqlite3.Connection, limit: int = 100
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM collection_cutoff_history ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()


def connect_snapshot_reader(db_path: str | Path) -> sqlite3.Connection:
    """给收齐月报用的独立只读快照连接。

    与写连接分开: WAL 下读事务只看到开始时已提交的一致快照,
    重算/写入期间新查询不会读到半提交状态, 也不与写事务共用连接。
    """
    conn = sqlite3.connect(
        str(db_path), isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def compute_collection_monthly(
    conn: sqlite3.Connection,
    year: int,
    month: int,
    city: str | None,
    cutoff: date | None,
) -> dict[str, dict[str, int]]:
    """按收齐口径计算 (城市 -> 三类人夜数) 的指定年月聚合。

    对每位有活跃住宿单的旅客重走"裁剪收齐域 -> 原口径冲突扣除 ->
    连程 -> 三类定类"流水线(全程区间运算); 旅程连续性基于全部已收齐
    夜, 月份只在最后分桶时过滤, 因此跨月程在各月的定类保持一致。
    """
    if cutoff is None:
        return {}

    passenger_rows = conn.execute(
        "SELECT DISTINCT e.passenger_code"
        " FROM order_entries AS e"
        " JOIN orders AS o ON o.order_no = e.order_no"
        " WHERE o.status = 'active'"
    ).fetchall()

    agg: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "confirmed_single": 0,
            "confirmed_multi": 0,
            "pending": 0,
        }
    )
    for row in passenger_rows:
        passenger_code = row["passenger_code"]
        city_intervals = _load_active_intervals(conn, passenger_code)
        for collection_trip in build_collection_trips(city_intervals, cutoff):
            category = collection_trip.category
            for seg in collection_trip.segments:
                if city is not None and seg.city != city:
                    continue
                for y, m, nights in iter_month_buckets(seg.start, seg.end):
                    if y == year and m == month:
                        agg[seg.city][category] += nights
    return dict(agg)
