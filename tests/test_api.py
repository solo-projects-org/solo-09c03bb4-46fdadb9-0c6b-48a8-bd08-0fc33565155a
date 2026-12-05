"""API 端到端集成测试: 住宿单生命周期 + 旅程/月报重算。"""
import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app, get_conn

client = TestClient(app)


def entry(passenger, city, ci, co):
    return {"passenger_code": passenger, "city": city, "check_in": ci, "check_out": co}


def submit(order_no, entries):
    r = client.post("/orders", json={"order_no": order_no, "entries": entries})
    assert r.status_code == 201, r.text
    return r.json()


def monthly(year, month, city=None):
    params = {"year": year, "month": month}
    if city:
        params["city"] = city
    r = client.get("/stats/monthly", params=params)
    assert r.status_code == 200, r.text
    return {row["city"]: row for row in r.json()}


def trips(passenger):
    r = client.get(f"/passengers/{passenger}/trips")
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture(autouse=True)
def clean_db():
    conn = get_conn()
    with db.transaction(conn):
        conn.execute("DELETE FROM collection_cutoff_history")
        conn.execute("DELETE FROM collection_cutoff")
        conn.execute("DELETE FROM passenger_monthly_stats")
        conn.execute("DELETE FROM passenger_trips")
        conn.execute("DELETE FROM order_entries")
        conn.execute("DELETE FROM orders")
    yield


# --------------------------------------------------------------------------- #
# 基础: 单城程人夜数, 入住日至离店前一日
# --------------------------------------------------------------------------- #
def test_basic_single_city_nights():
    submit("O1", [entry("P1", "北京", "2026-03-01", "2026-03-05")])  # 4 夜
    stats = monthly(2026, 3)
    assert stats["北京"]["single_city_nights"] == 4
    assert stats["北京"]["multi_city_nights"] == 0
    assert stats["北京"]["total_nights"] == 4
    assert trips("P1")[0]["trip_type"] == "single"


def test_night_attribution_to_actual_month():
    # 1/30, 1/31 两夜归 1 月; 2/1 一夜归 2 月
    submit("O1", [entry("P1", "北京", "2026-01-30", "2026-02-02")])
    jan, feb = monthly(2026, 1), monthly(2026, 2)
    assert jan["北京"]["single_city_nights"] == 2
    assert feb["北京"]["single_city_nights"] == 1


# --------------------------------------------------------------------------- #
# 同人同夜同城去重
# --------------------------------------------------------------------------- #
def test_same_person_same_city_overlap_dedup():
    submit("O1", [entry("P1", "北京", "2026-03-01", "2026-03-10")])  # 9 夜
    submit("O2", [entry("P1", "北京", "2026-03-05", "2026-03-15")])  # 重叠部分不重复
    stats = monthly(2026, 3)
    assert stats["北京"]["single_city_nights"] == 14  # 03-01 .. 03-15
    assert len(trips("P1")) == 1


# --------------------------------------------------------------------------- #
# 多城连住 -> 多城程; 多城同报夜全部不计
# --------------------------------------------------------------------------- #
def test_multi_city_trip_adjacent():
    submit("O1", [entry("P1", "北京", "2026-03-01", "2026-03-05")])  # 4 夜
    submit("O2", [entry("P1", "上海", "2026-03-05", "2026-03-08")])  # 3 夜, 首尾相接
    t = trips("P1")
    assert len(t) == 1 and t[0]["trip_type"] == "multi"
    stats = monthly(2026, 3)
    assert stats["北京"]["multi_city_nights"] == 4
    assert stats["上海"]["multi_city_nights"] == 3
    assert stats["北京"]["single_city_nights"] == 0


def test_multi_city_conflict_nights_excluded_and_trip_broken():
    # 北京 03-01..03-10, 天津 03-05..03-12; 重叠 03-05..03-10 五夜全部不计
    submit("O1", [entry("P1", "北京", "2026-03-01", "2026-03-10")])
    submit("O2", [entry("P1", "天津", "2026-03-05", "2026-03-12")])
    t = trips("P1")
    # 冲突空档把旅程切成两个单城程
    assert len(t) == 2
    assert all(x["trip_type"] == "single" for x in t)
    stats = monthly(2026, 3)
    assert stats["北京"]["single_city_nights"] == 4   # 03-01..03-05
    assert stats["天津"]["single_city_nights"] == 2   # 03-10..03-12
    # 5 个冲突夜完全消失
    assert sum(r["total_nights"] for r in stats.values()) == 6


# --------------------------------------------------------------------------- #
# 补报接通旅程 / 更正拆开旅程, 历史月份归类同步更新
# --------------------------------------------------------------------------- #
def test_supplement_merges_trips():
    submit("O1", [entry("P1", "北京", "2026-03-01", "2026-03-03")])
    submit("O2", [entry("P1", "北京", "2026-03-05", "2026-03-07")])
    assert len(trips("P1")) == 2  # 中间缺 03-03、03-04 两夜
    # 补报接通
    submit("O3", [entry("P1", "北京", "2026-03-03", "2026-03-05")])
    t = trips("P1")
    assert len(t) == 1
    assert t[0]["start_date"] == "2026-03-01" and t[0]["end_date"] == "2026-03-07"
    assert monthly(2026, 3)["北京"]["single_city_nights"] == 6


def test_correction_reclassifies_history_and_splits_trip():
    submit("A", [entry("P1", "北京", "2026-03-01", "2026-03-04")])  # 单城 3 夜
    submit("B", [entry("P1", "北京", "2026-03-06", "2026-03-09")])  # 单城 3 夜
    assert monthly(2026, 3)["北京"]["single_city_nights"] == 6

    # 把 B 更正为上海且与 A 首尾相接: 合成一个多城程, 北京 3 夜改归多城
    r = client.post(
        "/orders/correct",
        json={
            "order_no": "B",
            "entries": [entry("P1", "上海", "2026-03-04", "2026-03-06")],
        },
    )
    assert r.status_code == 200, r.text
    t = trips("P1")
    assert len(t) == 1 and t[0]["trip_type"] == "multi"
    stats = monthly(2026, 3)
    assert stats["北京"]["single_city_nights"] == 0
    assert stats["北京"]["multi_city_nights"] == 3
    assert stats["上海"]["multi_city_nights"] == 2

    # 再更正 B 回北京远端: 旅程重新拆开为两个单城程, 归类恢复
    r = client.post(
        "/orders/correct",
        json={"order_no": "B", "entries": [entry("P1", "北京", "2026-03-06", "2026-03-09")]},
    )
    assert r.status_code == 200
    assert len(trips("P1")) == 2
    stats = monthly(2026, 3)
    assert stats["北京"]["single_city_nights"] == 6
    assert stats["北京"]["multi_city_nights"] == 0


# --------------------------------------------------------------------------- #
# 撤回
# --------------------------------------------------------------------------- #
def test_withdraw_removes_nights():
    submit("O1", [entry("P1", "北京", "2026-03-01", "2026-03-05")])
    r = client.post("/orders/withdraw", json={"order_no": "O1"})
    assert r.status_code == 200
    assert monthly(2026, 3) == {}
    assert trips("P1") == []

    r = client.get("/orders/O1")
    assert r.json()["status"] == "withdrawn"


# --------------------------------------------------------------------------- #
# 错误码与校验
# --------------------------------------------------------------------------- #
def test_duplicate_and_missing_and_double_withdraw():
    submit("O1", [entry("P1", "北京", "2026-03-01", "2026-03-05")])
    assert client.post("/orders", json={"order_no": "O1", "entries": [
        entry("P1", "北京", "2026-03-01", "2026-03-02")]}).status_code == 409
    assert client.post("/orders/correct", json={"order_no": "NOPE", "entries": [
        entry("P1", "北京", "2026-03-01", "2026-03-02")]}).status_code == 404
    client.post("/orders/withdraw", json={"order_no": "O1"})
    assert client.post("/orders/withdraw", json={"order_no": "O1"}).status_code == 409
    assert client.post("/orders/correct", json={"order_no": "O1", "entries": [
        entry("P1", "北京", "2026-03-01", "2026-03-02")]}).status_code == 409


def test_invalid_date_range_rejected():
    r = client.post("/orders", json={
        "order_no": "BAD",
        "entries": [entry("P1", "北京", "2026-03-05", "2026-03-01")],
    })
    assert r.status_code == 422


def test_rollback_on_recompute_failure(monkeypatch):
    """重算失败时, 同一事务里已插入的住宿单必须回滚。"""
    def boom(_conn, _p):
        raise RuntimeError("recompute exploded")

    monkeypatch.setattr(db, "recompute_passenger", boom)
    r = client.post("/orders", json={
        "order_no": "TX", "entries": [entry("P9", "北京", "2026-03-01", "2026-03-05")]
    })
    assert r.status_code == 500
    monkeypatch.undo()

    conn = get_conn()
    assert conn.execute("SELECT COUNT(*) c FROM orders WHERE order_no='TX'").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM order_entries WHERE order_no='TX'").fetchone()["c"] == 0
    # 服务依旧可查可用
    assert client.get("/health").status_code == 200


# --------------------------------------------------------------------------- #
# 长住不逐日展开: 一张跨年订单只产生按月聚合行
# --------------------------------------------------------------------------- #
def test_long_stay_not_expanded_daily():
    submit("LONG", [entry("P1", "北京", "2026-01-01", "2027-01-01")])  # 365 夜
    conn = get_conn()
    entry_rows = conn.execute(
        "SELECT COUNT(*) c FROM order_entries WHERE order_no='LONG'"
    ).fetchone()["c"]
    stat_rows = conn.execute(
        "SELECT COUNT(*) c FROM passenger_monthly_stats WHERE passenger_code='P1'"
    ).fetchone()["c"]
    assert entry_rows == 1          # 住宿单仍是 1 条, 没有逐日展开
    assert stat_rows == 12          # 每月最多 1 行聚合
    total = sum(r["total_nights"] for r in (
        monthly(2026, m).get("北京", {"total_nights": 0}) for m in range(1, 13)
    ))
    assert total == 365


# --------------------------------------------------------------------------- #
# 批量: 一张单号携带多名旅客多条目
# --------------------------------------------------------------------------- #
def test_batch_order_multiple_passengers():
    r = client.post("/orders", json={
        "order_no": "BATCH",
        "entries": [
            entry("P1", "北京", "2026-03-01", "2026-03-03"),
            entry("P2", "上海", "2026-03-01", "2026-03-04"),
            entry("P2", "上海", "2026-03-04", "2026-03-06"),
        ],
    })
    assert r.status_code == 201
    assert sorted(r.json()["recomputed_passengers"]) == ["P1", "P2"]
    stats = monthly(2026, 3)
    assert stats["北京"]["total_nights"] == 2
    assert stats["上海"]["total_nights"] == 5  # 同城相接合并 03-01..03-06


def test_monthly_filter_by_city_and_empty_month():
    submit("O1", [entry("P1", "北京", "2026-03-01", "2026-03-05")])
    assert monthly(2026, 4) == {}
    r = client.get("/stats/monthly", params={"year": 2026, "month": 3, "city": "北京"})
    assert len(r.json()) == 1 and r.json()[0]["city"] == "北京"


# --------------------------------------------------------------------------- #
# 并发: 多线程写 + 读, 写事务串行化, 读不阻塞, 不允许出现 500
# --------------------------------------------------------------------------- #
def test_concurrent_writes_serialized_no_500():
    import concurrent.futures as cf

    submit("BASE", [entry("P1", "北京", "2026-03-01", "2026-03-05")])

    def correct(i):
        return client.post(
            "/orders/correct",
            json={
                "order_no": "BASE",
                "entries": [entry(
                    "P1", "北京",
                    f"2026-03-{(i % 20) + 1:02d}",
                    f"2026-03-{min(28, (i % 20) + 4):02d}",
                )],
            },
        ).status_code

    def query(_):
        r = client.get("/stats/monthly", params={"year": 2026, "month": 3})
        assert r.status_code == 200
        for row in r.json():
            assert row["total_nights"] == row["single_city_nights"] + row["multi_city_nights"]

    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        codes = list(ex.map(correct, range(16)))
        list(ex.map(query, range(32)))

    assert 500 not in codes
    assert set(codes) <= {200}
    # 最终状态可查、数据自洽
    final = client.get("/stats/monthly", params={"year": 2026, "month": 3}).json()
    assert final[0]["total_nights"] > 0
