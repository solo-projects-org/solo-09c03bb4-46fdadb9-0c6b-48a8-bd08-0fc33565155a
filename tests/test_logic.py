"""逻辑层纯函数单元测试。"""
from datetime import date

from app.logic import (
    Interval,
    Segment,
    build_trips,
    find_conflict_intervals,
    iter_month_buckets,
    merge_intervals,
    subtract_intervals,
)

D = date.fromisoformat


def iv(a: str, b: str) -> Interval:
    return Interval(D(a), D(b))


def seg(city: str, a: str, b: str) -> Segment:
    return Segment(city, D(a), D(b))


# --------------------------------------------------------------------------- #
# 合并
# --------------------------------------------------------------------------- #
def test_merge_overlapping_and_touching():
    assert merge_intervals([iv("2026-01-01", "2026-01-05")]) == [
        iv("2026-01-01", "2026-01-05")
    ]
    # 首尾相接合并
    assert merge_intervals([iv("2026-01-01", "2026-01-05"), iv("2026-01-05", "2026-01-08")]) == [
        iv("2026-01-01", "2026-01-08")
    ]
    # 重叠合并
    assert merge_intervals([iv("2026-01-10", "2026-01-20"), iv("2026-01-15", "2026-01-25")]) == [
        iv("2026-01-10", "2026-01-25")
    ]
    # 有间隔不合并
    assert merge_intervals([iv("2026-01-01", "2026-01-03"), iv("2026-01-05", "2026-01-08")]) == [
        iv("2026-01-01", "2026-01-03"),
        iv("2026-01-05", "2026-01-08"),
    ]


# --------------------------------------------------------------------------- #
# 冲突
# --------------------------------------------------------------------------- #
def test_conflict_overlapping_cities():
    city_iv = {
        "北京": [iv("2026-03-01", "2026-03-10")],
        "天津": [iv("2026-03-05", "2026-03-12")],
    }
    assert find_conflict_intervals(city_iv) == [iv("2026-03-05", "2026-03-10")]


def test_touching_cities_are_not_conflict():
    # 北京离店日 = 天津入住日: 没有同夜重叠
    city_iv = {
        "北京": [iv("2026-03-01", "2026-03-05")],
        "天津": [iv("2026-03-05", "2026-03-08")],
    }
    assert find_conflict_intervals(city_iv) == []


def test_no_conflict_same_city():
    city_iv = {"北京": [iv("2026-03-01", "2026-03-05"), iv("2026-03-04", "2026-03-08")]}
    assert find_conflict_intervals(city_iv) == []


# --------------------------------------------------------------------------- #
# 扣除
# --------------------------------------------------------------------------- #
def test_subtract_middle_blocker():
    res = subtract_intervals(
        [iv("2026-01-01", "2026-01-10")], [iv("2026-01-04", "2026-01-06")]
    )
    assert res == [iv("2026-01-01", "2026-01-04"), iv("2026-01-06", "2026-01-10")]


def test_subtract_fully_covered():
    res = subtract_intervals([iv("2026-01-01", "2026-01-05")], [iv("2025-12-31", "2026-01-10")])
    assert res == []


# --------------------------------------------------------------------------- #
# 旅程
# --------------------------------------------------------------------------- #
def test_trips_split_on_gap_and_type():
    # 北京两段首尾相接合成一程; 天津段与北京段相接 -> 该程为多城程
    segments = [
        seg("北京", "2026-01-01", "2026-01-03"),
        seg("北京", "2026-01-03", "2026-01-06"),  # 与上一段相接
        seg("天津", "2026-01-06", "2026-01-08"),  # 与上一段相接 -> 多城
    ]
    trips = build_trips(segments)
    assert len(trips) == 1
    assert trips[0].trip_type == "multi"
    assert trips[0].cities == ("北京", "天津")
    assert (trips[0].end_date - trips[0].start_date).days == 7


def test_trips_split_on_missing_night():
    segments = [
        seg("北京", "2026-01-01", "2026-01-03"),
        seg("北京", "2026-01-05", "2026-01-08"),  # 缺 1/3、1/4 两夜
    ]
    trips = build_trips(segments)
    assert len(trips) == 2
    assert all(t.trip_type == "single" for t in trips)


def test_single_vs_multi_trip():
    single = build_trips([seg("北京", "2026-01-01", "2026-01-05")])
    assert single[0].trip_type == "single"
    multi = build_trips(
        [seg("北京", "2026-01-01", "2026-01-03"), seg("上海", "2026-01-03", "2026-01-05")]
    )
    assert multi[0].trip_type == "multi"


# --------------------------------------------------------------------------- #
# 月份分桶(长住不逐日展开)
# --------------------------------------------------------------------------- #
def test_month_buckets_cross_year():
    buckets = list(iter_month_buckets(D("2025-12-30"), D("2026-01-03")))
    assert buckets == [(2025, 12, 2), (2026, 1, 2)]
    assert sum(n for *_x, n in buckets) == 4


def test_month_buckets_long_stay_constant_iterations():
    # 一整年的长住: 只产生 12 个桶, 不产生 365 个夜记录
    buckets = list(iter_month_buckets(D("2026-01-01"), D("2027-01-01")))
    assert len(buckets) == 12
    assert sum(n for *_x, n in buckets) == 365
    assert buckets[0] == (2026, 1, 31)
    assert buckets[-1] == (2026, 12, 31)


def test_empty_bucket():
    assert list(iter_month_buckets(D("2026-01-01"), D("2026-01-01"))) == []
