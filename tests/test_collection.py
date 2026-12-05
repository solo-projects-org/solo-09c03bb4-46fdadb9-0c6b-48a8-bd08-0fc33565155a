"""收齐日登记 + 收齐口径三类人夜(已定单城/已定多城/待定)端到端测试。

覆盖:
* 收齐日登记/幂等/向后确认/拒绝更早日期/校验;
* 三类定类核心口径(含连到收齐日、多城抵界仍为已定多城、冲突剔除、裁剪);
* 跨月与长住仍按区间分桶; 城市过滤与同义路径;
* 新增/更正/撤回触发收齐日自动回退(对称差、最早变动夜、含当天边界);
* 回退与住宿单同事务(失败整体回滚); 审计历史; 并发读不阻塞。
"""
import concurrent.futures as cf
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import db
from app.logic import (
    CATEGORY_CONFIRMED_MULTI,
    CATEGORY_CONFIRMED_SINGLE,
    CATEGORY_PENDING,
    Interval,
    build_collection_trips,
    earliest_changed_night,
)
from app.main import app, get_conn

client = TestClient(app)
D = date.fromisoformat


def entry(passenger, city, ci, co):
    return {
        "passenger_code": passenger,
        "city": city,
        "check_in": ci,
        "check_out": co,
    }


def submit(order_no, entries):
    r = client.post("/orders", json={"order_no": order_no, "entries": entries})
    assert r.status_code == 201, r.text
    return r.json()


def correct(order_no, entries):
    r = client.post("/orders/correct", json={"order_no": order_no, "entries": entries})
    assert r.status_code == 200, r.text
    return r.json()


def withdraw(order_no):
    r = client.post("/orders/withdraw", json={"order_no": order_no})
    assert r.status_code == 200, r.text
    return r.json()


def register(cutoff, method="POST"):
    return client.request(method, "/collection/cutoff", json={"cutoff_date": cutoff})


def get_cutoff():
    return client.get("/collection/cutoff")


def coll(year, month, city=None, path="/stats/collection-monthly"):
    params = {"year": year, "month": month}
    if city:
        params["city"] = city
    r = client.get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def history():
    return client.get("/collection/cutoff/history")


@pytest.fixture(autouse=True)
def clean_collection_db():
    conn = get_conn()
    with db.transaction(conn):
        conn.execute("DELETE FROM collection_cutoff_history")
        conn.execute("DELETE FROM collection_cutoff")
        conn.execute("DELETE FROM passenger_monthly_stats")
        conn.execute("DELETE FROM passenger_trips")
        conn.execute("DELETE FROM order_entries")
        conn.execute("DELETE FROM orders")
    yield


def _rows_by_city(payload):
    return {row["city"]: row for row in payload["items"]}


# --------------------------------------------------------------------------- #
# 收齐日登记
# --------------------------------------------------------------------------- #
def test_cutoff_unset_returns_null_and_empty_stats():
    r = get_cutoff()
    assert r.status_code == 200
    assert r.json() == {"cutoff_date": None, "version": 0,
                        "registered_at": None, "updated_at": None}

    payload = coll(2026, 3)
    assert payload["cutoff_date"] is None
    assert payload["items"] == []
    assert payload["totals"]["total_nights"] == 0


def test_register_lifecycle_idempotent_extend_and_reject_earlier():
    r = register("2026-03-10")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cutoff_date"] == "2026-03-10" and body["version"] == 1

    # 相同日期幂等, 版本不变
    r = register("2026-03-10")
    assert r.status_code == 200
    assert r.json()["version"] == 1

    # PUT 同义方法 + 向后确认
    r = register("2026-03-15", method="PUT")
    assert r.status_code == 200
    body = r.json()
    assert body["cutoff_date"] == "2026-03-15" and body["version"] == 2

    # 更早日期被拒绝
    r = register("2026-03-01")
    assert r.status_code == 409
    assert "只能向后确认" in r.json()["detail"]

    # 非法日期 422
    assert register("not-a-date").status_code == 422
    assert register("2026-13-01").status_code == 422

    actions = [h["action"] for h in history().json()]
    assert actions == ["extended", "registered"]  # 最新在前; unchanged 不记审计


# --------------------------------------------------------------------------- #
# 三类人夜核心口径(先报送数据, 后登记收齐日)
# --------------------------------------------------------------------------- #
def test_three_categories_core():
    # P-A: 较早结束的单城程 北京 03-01..03-05 = 4 夜 -> 已定单城
    submit("C1", [entry("PA", "北京", "2026-03-01", "2026-03-05")])
    # P-B: 北京 03-02..03-04(2) 与 天津 03-04..03-07(3) 首尾相接 -> 已定多城
    submit("C2", [
        entry("PB", "北京", "2026-03-02", "2026-03-04"),
        entry("PB", "天津", "2026-03-04", "2026-03-07"),
    ])
    # P-C: 天津 03-05..03-12, 覆盖收齐当天 03-10 的夜 -> 待定 6 夜
    submit("C3", [entry("PC", "天津", "2026-03-05", "2026-03-12")])
    # P-D: 上海长住 2026 全年区间, 裁到 03-11 边界 -> 待定
    submit("C4", [entry("PD", "上海", "2026-01-01", "2027-01-01")])

    assert register("2026-03-10").status_code == 200

    march = coll(2026, 3)
    assert march["cutoff_date"] == "2026-03-10"
    rows = _rows_by_city(march)

    bj = rows["北京"]
    assert bj["confirmed_single_nights"] == 4
    assert bj["confirmed_multi_nights"] == 2
    assert bj["pending_nights"] == 0
    assert bj["total_nights"] == 6

    tj = rows["天津"]
    assert tj["confirmed_multi_nights"] == 3
    assert tj["confirmed_single_nights"] == 0
    assert tj["pending_nights"] == 6  # 03-05..03-10 共 6 夜; 03-11 夜超出收齐日
    assert tj["total_nights"] == 9

    sh = rows["上海"]
    assert sh["pending_nights"] == 10  # 03-01..03-10
    assert sh["total_nights"] == 10

    # 月份归属: 长住 1 月 31 夜、2 月 28 夜(2026 平年)均为待定
    jan = _rows_by_city(coll(2026, 1))["上海"]
    assert jan["pending_nights"] == 31
    feb = _rows_by_city(coll(2026, 2))["上海"]
    assert feb["pending_nights"] == 28

    # 总量与各行自洽
    for row in march["items"]:
        assert row["total_nights"] == (
            row["confirmed_single_nights"]
            + row["confirmed_multi_nights"]
            + row["pending_nights"]
        )
    assert march["totals"]["total_nights"] == sum(
        r["total_nights"] for r in march["items"]
    )
    assert march["totals"]["pending_nights"] == 16  # 上海 10 + 天津 6


def test_pending_becomes_confirmed_single_after_cutoff_extends_past_trip():
    submit("C1", [entry("PC", "天津", "2026-03-05", "2026-03-12")])  # 7 夜
    register("2026-03-10")
    row = _rows_by_city(coll(2026, 3))["天津"]
    assert row["pending_nights"] == 6
    assert row["confirmed_single_nights"] == 0

    # 收齐日延到 03-15: 程在 03-12 已结束(最后一夜 03-11), 改为已定单城 7 夜
    register("2026-03-15")
    row = _rows_by_city(coll(2026, 3))["天津"]
    assert row["confirmed_single_nights"] == 7
    assert row["pending_nights"] == 0
    assert row["confirmed_multi_nights"] == 0


def test_multi_trip_reaching_cutoff_is_still_confirmed_multi():
    # 天津 [03-08,03-10) 与北京 [03-10,03-13) 首尾相接;
    # 收齐日 03-12, 北京段抵到边界, 但全程两城 -> 已定多城而非待定。
    submit("C1", [
        entry("PM", "天津", "2026-03-08", "2026-03-10"),
        entry("PM", "北京", "2026-03-10", "2026-03-13"),
    ])
    register("2026-03-12")
    rows = _rows_by_city(coll(2026, 3))
    assert rows["天津"]["confirmed_multi_nights"] == 2
    assert rows["北京"]["confirmed_multi_nights"] == 3
    assert rows["北京"]["pending_nights"] == 0
    assert rows["天津"]["pending_nights"] == 0


def test_conflict_nights_excluded_in_collection_view_and_breaks_trip():
    submit("C1", [entry("PE", "北京", "2026-03-01", "2026-03-10")])  # 9 夜
    submit("C2", [entry("PE", "天津", "2026-03-05", "2026-03-12")])  # 7 夜
    register("2026-03-10")
    rows = _rows_by_city(coll(2026, 3))
    # 冲突夜 [03-05,03-10) 5 夜全部剔除;
    # 北京剩 03-01..03-04 共 4 夜(较早结束 -> 已定单城);
    # 天津扣除冲突后剩 [03-10,03-11) 1 夜且抵收齐边界 -> 待定。
    assert rows["北京"]["confirmed_single_nights"] == 4
    assert rows["北京"]["confirmed_multi_nights"] == 0
    assert rows["天津"]["pending_nights"] == 1
    assert rows["天津"]["confirmed_single_nights"] == 0
    assert sum(r["total_nights"] for r in rows.values()) == 5


def test_city_filter_and_alias_path():
    submit("C1", [entry("PA", "北京", "2026-03-01", "2026-03-05")])
    submit("C2", [entry("PB", "上海", "2026-03-01", "2026-03-04")])
    register("2026-03-10")

    filtered = coll(2026, 3, city="北京")
    assert [r["city"] for r in filtered["items"]] == ["北京"]
    assert filtered["items"][0]["confirmed_single_nights"] == 4

    # 中文城市参数经 query 编码同样可用(TestClient 自动编码)
    filtered2 = coll(2026, 3, city="上海", path="/stats/collection")
    assert [r["city"] for r in filtered2["items"]] == ["上海"]

    # 空月份
    assert coll(2026, 4)["items"] == []


def test_collection_view_coexists_with_full_monthly_view():
    # 同一数据: 原 /stats/monthly 按全部已提交区间定类(单城 7 夜),
    # 收齐口径在 C=03-10 下只认 6 个收齐夜且列为待定。
    submit("C1", [entry("PC", "天津", "2026-03-05", "2026-03-12")])
    register("2026-03-10")

    full = client.get("/stats/monthly", params={"year": 2026, "month": 3}).json()
    tj_full = {r["city"]: r for r in full}["天津"]
    assert tj_full["single_city_nights"] == 7
    assert tj_full["multi_city_nights"] == 0

    coll_row = _rows_by_city(coll(2026, 3))["天津"]
    assert coll_row["pending_nights"] == 6
    assert coll_row["confirmed_single_nights"] == 0


# --------------------------------------------------------------------------- #
# 写入触发收齐日自动回退
# --------------------------------------------------------------------------- #
def test_submit_retreats_to_day_before_earliest_changed_night():
    assert register("2026-03-15").status_code == 200

    body = submit("R1", [entry("P1", "北京", "2026-03-14", "2026-03-16")])
    change = body["cutoff_change"]
    assert change == {
        "order_no": "R1",
        "previous_cutoff_date": "2026-03-15",
        "cutoff_date": "2026-03-13",
        "changed_night": "2026-03-14",
        "version": 2,
    }

    cutoff = get_cutoff().json()
    assert cutoff["cutoff_date"] == "2026-03-13" and cutoff["version"] == 2

    records = history().json()
    assert records[0]["action"] == "retreated"
    assert records[0]["order_no"] == "R1"
    assert records[0]["changed_night"] == "2026-03-14"
    assert records[0]["cutoff_date"] == "2026-03-13"

    # 回退后 03-14 的变动夜落在新收齐日之后, 收齐月报不再计入该单
    assert coll(2026, 3)["items"] == []

    # 统计员重新确认到 03-15(向前), 新单的 2 个收齐夜列为待定
    assert register("2026-03-15").status_code == 200
    row = _rows_by_city(coll(2026, 3))["北京"]
    assert row["pending_nights"] == 2  # 03-14、03-15
    assert row["confirmed_single_nights"] == 0


def test_submit_after_cutoff_or_on_boundary_inclusive():
    # 全部夜都晚于收齐日: 不回退
    register("2026-03-01")
    body = submit("F1", [entry("P1", "北京", "2026-06-01", "2026-06-05")])
    assert body["cutoff_change"] is None
    assert get_cutoff().json()["cutoff_date"] == "2026-03-01"

    # 入住日 = 收齐日次日(夜 03-02 > C=03-01): 不在已收齐范围, 不回退
    body = submit("F2", [entry("P2", "北京", "2026-03-02", "2026-03-03")])
    assert body["cutoff_change"] is None
    assert get_cutoff().json()["cutoff_date"] == "2026-03-01"

    # 入住日恰为收齐日(覆盖收齐当天夜): 最早变动夜 03-01 -> 退到 02-28
    body = submit("F3", [entry("P3", "北京", "2026-03-01", "2026-03-02")])
    change = body["cutoff_change"]
    assert change["changed_night"] == "2026-03-01"
    assert change["cutoff_date"] == "2026-02-28"


def test_correct_retreats_on_added_night_symmetric_diff():
    submit("K1", [entry("PC", "天津", "2026-03-05", "2026-03-12")])
    register("2026-03-15")

    # 更正为: 原天津区间不变 + 新增北京段并首尾相接;
    # 对称差中的最早变动夜是新增北京段首夜 03-12 -> 退到 03-11。
    body = correct("K1", [
        entry("PC", "天津", "2026-03-05", "2026-03-12"),
        entry("PC", "北京", "2026-03-12", "2026-03-15"),
    ])
    change = body["cutoff_change"]
    assert change["previous_cutoff_date"] == "2026-03-15"
    assert change["changed_night"] == "2026-03-12"
    assert change["cutoff_date"] == "2026-03-11"

    # 回退后收齐口径: 北京 03-12 起的夜被裁掉, 天津 7 夜抵边界 -> 待定
    rows = _rows_by_city(coll(2026, 3))
    assert "北京" not in rows
    assert rows["天津"]["pending_nights"] == 7

    # 重新确认到 03-15 后, 合成两城程 -> 已定多城
    register("2026-03-15")
    rows = _rows_by_city(coll(2026, 3))
    assert rows["天津"]["confirmed_multi_nights"] == 7
    assert rows["北京"]["confirmed_multi_nights"] == 3
    assert rows["天津"]["pending_nights"] == 0


def test_correct_identical_entries_does_not_retreat():
    submit("K2", [entry("P1", "北京", "2026-03-01", "2026-03-05")])
    register("2026-03-10")
    body = correct("K2", [entry("P1", "北京", "2026-03-01", "2026-03-05")])
    assert body["cutoff_change"] is None
    assert get_cutoff().json()["cutoff_date"] == "2026-03-10"


def test_correct_removing_early_night_retreats():
    submit("K3", [entry("P1", "北京", "2026-03-01", "2026-03-05")])
    register("2026-03-10")
    # 把 3 月单整体改到 4 月: 旧覆盖的最早变动夜为 03-01 -> 退到 02-28
    body = correct("K3", [entry("P1", "北京", "2026-04-01", "2026-04-05")])
    change = body["cutoff_change"]
    assert change["changed_night"] == "2026-03-01"
    assert change["cutoff_date"] == "2026-02-28"


def test_withdraw_retreats_and_removes_nights():
    submit("W1", [entry("P1", "北京", "2026-03-03", "2026-03-08")])  # 5 夜
    register("2026-03-10")
    body = withdraw("W1")
    change = body["cutoff_change"]
    assert change["changed_night"] == "2026-03-03"
    assert change["cutoff_date"] == "2026-03-02"
    # 撤回后活跃数据为空
    assert coll(2026, 3)["items"] == []
    assert client.get("/orders/W1").json()["status"] == "withdrawn"


def test_withdraw_order_entirely_after_cutoff_no_retreat():
    submit("W2", [entry("P2", "北京", "2026-05-01", "2026-05-02")])
    register("2026-03-01")
    body = withdraw("W2")
    assert body["cutoff_change"] is None
    assert get_cutoff().json()["cutoff_date"] == "2026-03-01"


def test_no_retreat_before_cutoff_registered():
    # 未登记收齐日时写入正常, 不产生收齐日行
    body = submit("N1", [entry("P1", "北京", "2026-03-01", "2026-03-05")])
    assert body["cutoff_change"] is None
    assert get_cutoff().json()["cutoff_date"] is None
    assert history().json() == []


def test_retreat_rolls_back_with_failed_recompute(monkeypatch):
    """重算失败时: 住宿单与收齐日回退在同一事务, 全部恢复旧态。"""
    register("2026-03-15")

    def boom(_conn, _passenger):
        raise RuntimeError("recompute exploded")

    monkeypatch.setattr(db, "recompute_passenger", boom)
    r = client.post("/orders", json={
        "order_no": "TXCOLL",
        "entries": [entry("P9", "北京", "2026-03-14", "2026-03-16")],
    })
    assert r.status_code == 500, r.text
    monkeypatch.undo()

    conn = get_conn()
    assert conn.execute(
        "SELECT COUNT(*) c FROM orders WHERE order_no='TXCOLL'"
    ).fetchone()["c"] == 0
    # 收齐日回退也随事务撤销, 仍为 03-15
    assert get_cutoff().json()["cutoff_date"] == "2026-03-15"
    actions = [h["action"] for h in history().json()]
    assert actions == ["registered"]
    # 服务依旧可用
    assert client.get("/health").status_code == 200


# --------------------------------------------------------------------------- #
# 并发: 收齐查询使用独立快照连接, 与写入并发不出现 500
# --------------------------------------------------------------------------- #
def test_concurrent_collection_reads_with_writes():
    submit("BASE", [entry("P1", "北京", "2026-03-01", "2026-03-05")])
    register("2026-03-31")

    def correct(i):
        return client.post("/orders/correct", json={
            "order_no": "BASE",
            "entries": [entry(
                "P1", "北京",
                f"2026-03-{(i % 20) + 1:02d}",
                f"2026-03-{min(28, (i % 20) + 4):02d}",
            )],
        }).status_code

    def query(_):
        r = client.get(
            "/stats/collection-monthly",
            params={"year": 2026, "month": 3},
        )
        assert r.status_code == 200, r.text
        for row in r.json()["items"]:
            assert row["total_nights"] == (
                row["confirmed_single_nights"]
                + row["confirmed_multi_nights"]
                + row["pending_nights"]
            )
        return r.status_code

    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        write_codes = list(ex.map(correct, range(12)))
        read_codes = list(ex.map(query, range(40)))

    assert 500 not in write_codes and 500 not in read_codes
    assert set(write_codes) <= {200}


# --------------------------------------------------------------------------- #
# 纯函数补充
# --------------------------------------------------------------------------- #
def test_earliest_changed_night_interval_math():
    # 新增区间与收齐域相交
    e = earliest_changed_night(
        {}, {("P", "北京"): [Interval(D("2026-03-14"), D("2026-03-16"))]},
        D("2026-03-15"),
    )
    assert e == D("2026-03-14")

    # 全部晚于收齐日
    assert earliest_changed_night(
        {}, {("P", "北京"): [Interval(D("2026-06-01"), D("2026-06-02"))]},
        D("2026-03-15"),
    ) is None

    # 更正把早夜移除 + 晚夜新增: 最早变动夜取旧覆盖首夜
    old = {("P", "北京"): [Interval(D("2026-03-01"), D("2026-03-05"))]}
    new = {("P", "北京"): [Interval(D("2026-04-01"), D("2026-04-05"))]}
    assert earliest_changed_night(old, new, D("2026-03-10")) == D("2026-03-01")

    # 长住撤回: 最早变动夜就是区间起点(不逐日展开)
    long_old = {("P", "上海"): [Interval(D("2026-01-01"), D("2027-01-01"))]}
    assert earliest_changed_night(long_old, {}, D("2026-03-10")) == D("2026-01-01")


def test_build_collection_trips_categories_pure():
    pending = build_collection_trips(
        {"北京": [Interval(D("2026-03-05"), D("2026-03-12"))]},
        D("2026-03-10"),
    )
    assert len(pending) == 1
    assert pending[0].category == CATEGORY_PENDING

    ended = build_collection_trips(
        {"北京": [Interval(D("2026-03-01"), D("2026-03-05"))]},
        D("2026-03-10"),
    )
    assert ended[0].category == CATEGORY_CONFIRMED_SINGLE

    multi = build_collection_trips(
        {
            "北京": [Interval(D("2026-03-01"), D("2026-03-05"))],
            "天津": [Interval(D("2026-03-05"), D("2026-03-08"))],
        },
        D("2026-03-10"),
    )
    assert len(multi) == 1
    assert multi[0].category == CATEGORY_CONFIRMED_MULTI

    # 收齐日之前无任何夜
    empty = build_collection_trips(
        {"北京": [Interval(D("2026-03-01"), D("2026-03-05"))]},
        D("2026-02-28"),
    )
    assert empty == []
