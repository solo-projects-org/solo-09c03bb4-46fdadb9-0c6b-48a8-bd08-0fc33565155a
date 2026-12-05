"""纯函数业务逻辑层。

区间约定: 所有日期区间均为半开区间 [start_date, end_date),
即 start 当天计入、end 当天不计入。住宿单的 nights 恰好等于
(end_date - start_date).days, 与"入住日至离店前一日各计一夜"一致。

本层不做任何 IO, 方便单元测试。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Mapping, Sequence


@dataclass(frozen=True)
class Interval:
    start: date
    end: date

    @property
    def nights(self) -> int:
        return (self.end - self.start).days


# --------------------------------------------------------------------------- #
# 区间基础运算
# --------------------------------------------------------------------------- #
def merge_intervals(intervals: Sequence[Interval]) -> list[Interval]:
    """合并相互重叠或首尾相接的区间。

    同一旅客同一城市的若干住宿区间会被合并成最大连续区间, 后续
    旅程拼接只依赖"是否相接", 因此必须在合并后的区间上进行。
    """
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda iv: (iv.start, iv.end))
    merged: list[Interval] = [ordered[0]]
    for iv in ordered[1:]:
        last = merged[-1]
        if iv.start <= last.end:  # 重叠或首尾相接(end==start)
            merged[-1] = Interval(last.start, max(last.end, iv.end))
        else:
            merged.append(iv)
    return merged


def union_conflicts(conflicts: Sequence[Interval]) -> list[Interval]:
    """把扫线得到的多城冲突夜区间去重叠合并。"""
    return merge_intervals(conflicts)


def subtract_intervals(
    intervals: Sequence[Interval], blockers: Sequence[Interval]
) -> list[Interval]:
    """从一组已合并区间中扣除 blocker 覆盖的部分, 返回剩余的不相交区间。"""
    result: list[Interval] = []
    for iv in intervals:
        pieces = [iv]
        for block in blockers:
            next_pieces: list[Interval] = []
            for piece in pieces:
                if block.end <= piece.start or block.start >= piece.end:
                    next_pieces.append(piece)  # 不相交
                    continue
                if block.start > piece.start:
                    next_pieces.append(Interval(piece.start, block.start))
                if block.end < piece.end:
                    next_pieces.append(Interval(block.end, piece.end))
            pieces = next_pieces
            if not pieces:
                break
        result.extend(p for p in pieces if p.end > p.start)
    return result


# --------------------------------------------------------------------------- #
# 多城冲突夜识别
# --------------------------------------------------------------------------- #
def find_conflict_intervals(
    city_intervals: dict[str, list[Interval]],
) -> list[Interval]:
    """找出被两个及以上不同城市同时覆盖的夜晚区间。

    扫线事件按 (日期, 类型) 排序: 同一日期先处理 end 再处理 start,
    保证首尾相接(前一单离店日 = 后一单入住日)的两城不会被误判为冲突。
    """
    events: list[tuple[date, int, str]] = []  # (日期, 类型 0=end/1=start, 城市)
    for city, intervals in city_intervals.items():
        for iv in intervals:
            if iv.end <= iv.start:
                continue
            events.append((iv.start, 1, city))
            events.append((iv.end, 0, city))
    events.sort(key=lambda e: (e[0], e[1]))

    active: dict[str, int] = {}
    conflicts: list[Interval] = []
    prev_date: date | None = None
    prev_multi = False

    for d, kind, city in events:
        if prev_date is not None and d > prev_date and prev_multi:
            conflicts.append(Interval(prev_date, d))
        if kind == 1:
            active[city] = active.get(city, 0) + 1
        else:
            count = active.get(city, 0) - 1
            if count <= 0:
                active.pop(city, None)
            else:
                active[city] = count
        prev_date = d
        prev_multi = len(active) >= 2
    return union_conflicts(conflicts)


# --------------------------------------------------------------------------- #
# 旅程
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Segment:
    """旅程内一段连续的同城过夜区间。"""

    city: str
    start: date
    end: date

    @property
    def nights(self) -> int:
        return (self.end - self.start).days


@dataclass(frozen=True)
class Trip:
    trip_type: str  # "single" 单城程 / "multi" 多城程
    start_date: date
    end_date: date
    segments: tuple[Segment, ...]

    @property
    def cities(self) -> tuple[str, ...]:
        seen: list[str] = []
        for seg in self.segments:
            if seg.city not in seen:
                seen.append(seg.city)
        return tuple(seen)


def build_trips(valid_segments: Iterable[Segment]) -> list[Trip]:
    """把有效(已扣除冲突夜)区间按时间顺序拼成连续旅程。

    相邻两段首尾相接(end == start)即属于同一程; 中间出现任何
    缺报或冲突造成的空档都会断开为两程。
    """
    ordered = sorted(valid_segments, key=lambda s: (s.start, s.end))
    trips: list[Trip] = []
    current: list[Segment] = []
    current_end: date | None = None

    for seg in ordered:
        if not current:
            current = [seg]
            current_end = seg.end
            continue
        assert current_end is not None
        if seg.start == current_end:
            current.append(seg)
            current_end = max(current_end, seg.end)
        else:
            trips.append(_finalize(current))
            current = [seg]
            current_end = seg.end
    if current:
        trips.append(_finalize(current))
    return trips


def _finalize(segments: list[Segment]) -> Trip:
    cities = {seg.city for seg in segments}
    trip_type = "single" if len(cities) == 1 else "multi"
    return Trip(
        trip_type=trip_type,
        start_date=segments[0].start,
        end_date=max(seg.end for seg in segments),
        segments=tuple(segments),
    )


# --------------------------------------------------------------------------- #
# 月份归集
# --------------------------------------------------------------------------- #
def iter_month_buckets(start: date, end: date) -> Iterable[tuple[int, int, int]]:
    """把 [start, end) 的夜按实际过夜月份拆分, 产出 (year, month, nights)。

    长住记录不逐日展开: 每个月份桶只算一次, 迭代次数等于跨越的月数,
    与住宿天数无关。
    """
    if end <= start:
        return
    year, month = start.year, start.month
    cursor = start
    while cursor < end:
        if month == 12:
            next_year, next_month = year + 1, 1
        else:
            next_year, next_month = year, month + 1
        month_start = date(year, month, 1)
        next_month_start = date(next_year, next_month, 1)
        seg_start = max(cursor, month_start)
        seg_end = min(end, next_month_start)
        nights = (seg_end - seg_start).days
        if nights > 0:
            yield year, month, nights
        cursor = seg_end
        year, month = next_year, next_month


# --------------------------------------------------------------------------- #
# 全域收齐日口径: 已收齐夜域裁剪 + 三类定类 + 变动夜定位
# --------------------------------------------------------------------------- #
# 三类人夜:
#   confirmed_multi   已定多城: 一程涉及两城及以上
#   confirmed_single  已定单城: 只涉一城且在收齐日之前较早结束
#   pending           待定:     只涉一城且连续到收齐日(覆盖收齐当天的夜)
CATEGORY_CONFIRMED_MULTI = "confirmed_multi"
CATEGORY_CONFIRMED_SINGLE = "confirmed_single"
CATEGORY_PENDING = "pending"

COLLECTION_CATEGORIES = (
    CATEGORY_CONFIRMED_SINGLE,
    CATEGORY_CONFIRMED_MULTI,
    CATEGORY_PENDING,
)


def collected_boundary(cutoff: date) -> date:
    """收齐日(含当天)对应的半开区间右端: ``cutoff + 1 天``。

    夜按过夜日期计; 收齐当天(日期 C)的夜对应区间 [C, C+1),
    因此已收齐夜域在半开意义下为 ``(-inf, C+1)``。
    """
    return cutoff + timedelta(days=1)


def clip_intervals_to_collected(
    city_intervals: Mapping[str, Sequence[Interval]],
    cutoff: date,
) -> dict[str, list[Interval]]:
    """把各城市已合并区间裁到已收齐夜域 ``(-inf, cutoff+1)``。

    只做区间截断, 不逐日展开; 裁剪后再次合并以保证后续连程口径不变。
    """
    boundary = collected_boundary(cutoff)
    clipped: dict[str, list[Interval]] = {}
    for city, intervals in city_intervals.items():
        pieces: list[Interval] = []
        for iv in merge_intervals(list(intervals)):
            if iv.start >= boundary:
                continue  # 整个区间的夜都晚于收齐日
            end = min(iv.end, boundary)
            if end > iv.start:
                pieces.append(Interval(iv.start, end))
        if pieces:
            clipped[city] = merge_intervals(pieces)
    return clipped


@dataclass(frozen=True)
class CollectionTrip:
    """收齐口径下的一程及其三类定类结果。"""

    category: str
    trip: Trip

    @property
    def segments(self) -> tuple[Segment, ...]:
        return self.trip.segments


def build_collection_trips(
    city_intervals: Mapping[str, Sequence[Interval]],
    cutoff: date,
) -> list[CollectionTrip]:
    """收齐口径流水线, 与原口径完全一致, 仅在最前面裁剪已收齐夜域:

    1. 各城区间裁到收齐日(含当天);
    2. 多城冲突夜识别与扣除(归属不唯一的夜不计);
    3. 有效分段首尾相接连程;
    4. 定类: 两城及以上 -> 已定多城; 仅一城且右端抵到收齐边界
       (即覆盖收齐当天夜) -> 待定; 仅一城且较早结束 -> 已定单城。
    """
    boundary = collected_boundary(cutoff)
    clipped = clip_intervals_to_collected(city_intervals, cutoff)

    conflicts = find_conflict_intervals(clipped)

    valid_segments: list[Segment] = []
    for city, intervals in sorted(clipped.items()):
        for piece in subtract_intervals(intervals, conflicts):
            valid_segments.append(Segment(city, piece.start, piece.end))

    trips = build_trips(valid_segments)

    result: list[CollectionTrip] = []
    for trip in trips:
        if len(trip.cities) >= 2:
            category = CATEGORY_CONFIRMED_MULTI
        elif trip.end_date == boundary:
            # 裁剪后旅程右端不可能超过 boundary; 恰等于 boundary 说明
            # 该程包含收齐当天 C 的夜, 即"连到收齐日"。
            category = CATEGORY_PENDING
        else:
            category = CATEGORY_CONFIRMED_SINGLE
        result.append(CollectionTrip(category=category, trip=trip))
    return result


def earliest_changed_night(
    old_by_key: Mapping[tuple[str, str], Sequence[Interval]],
    new_by_key: Mapping[tuple[str, str], Sequence[Interval]],
    cutoff: date,
) -> date | None:
    """定位一次写入在已收齐范围内的最早变动夜。

    比较同一订单下各 ``(旅客, 城市)`` 分组新旧过夜覆盖的对称差
    (旧有新无 = 删除/缩短; 新有旧无 = 新增/延长), 只保留夜日期
    ``<= cutoff`` 的变动, 返回其中最早的夜日期; 没有则返回 None。

    全程区间运算(差集/合并), 长住不逐日展开。
    """
    boundary = collected_boundary(cutoff)
    earliest: date | None = None
    for key in set(old_by_key) | set(new_by_key):
        old_merged = merge_intervals(list(old_by_key.get(key, ())))
        new_merged = merge_intervals(list(new_by_key.get(key, ())))
        changed = subtract_intervals(old_merged, new_merged)
        changed.extend(subtract_intervals(new_merged, old_merged))
        for piece in changed:
            # piece.start 即该变动段包含的最早夜日期;
            # start < cutoff+1 等价于该段与已收齐夜域相交。
            if piece.start >= boundary:
                continue
            if earliest is None or piece.start < earliest:
                earliest = piece.start
    return earliest
