"""请求/响应 Pydantic 模型。"""
from __future__ import annotations

import datetime as _dt

from pydantic import BaseModel, Field, field_validator


class EntryIn(BaseModel):
    """一张住宿单里的一条住宿条目。"""

    passenger_code: str = Field(..., min_length=1, description="匿名旅客代号")
    city: str = Field(..., min_length=1, description="城市")
    check_in: _dt.date = Field(..., description="入住日期(含)")
    check_out: _dt.date = Field(..., description="离店日期(不含, 须晚于入住)")

    @field_validator("passenger_code", "city")
    @classmethod
    def _strip_nonempty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空字符串")
        return v

    @field_validator("check_out")
    @classmethod
    def _check_out_after_check_in(cls, v: _dt.date, info) -> _dt.date:
        check_in = info.data.get("check_in")
        if check_in is not None and v <= check_in:
            raise ValueError("离店日期必须晚于入住日期(至少计一夜)")
        return v


class OrderSubmit(BaseModel):
    order_no: str = Field(..., min_length=1)
    entries: list[EntryIn] = Field(..., min_length=1)

    @field_validator("order_no")
    @classmethod
    def _strip_order_no(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("单号不能为空")
        return v


class OrderCorrection(BaseModel):
    """更正: 用 entries 整体替换原单条目。"""

    order_no: str = Field(..., min_length=1)
    entries: list[EntryIn] = Field(..., min_length=1)

    @field_validator("order_no")
    @classmethod
    def _strip_order_no(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("单号不能为空")
        return v


class WithdrawIn(BaseModel):
    order_no: str = Field(..., min_length=1)

    @field_validator("order_no")
    @classmethod
    def _strip_order_no(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("单号不能为空")
        return v


class CutoffRegisterIn(BaseModel):
    """统计员登记/向后确认全域住宿报送收齐日(日期含当天)。"""

    cutoff_date: _dt.date = Field(..., description="收齐日(含当天), ISO 日期")


class CutoffOut(BaseModel):
    cutoff_date: _dt.date | None = Field(
        None, description="当前全域收齐日; 尚未登记时为 null"
    )
    version: int = Field(0, description="收齐日登记/变更版本号")
    registered_at: str | None = None
    updated_at: str | None = None


class CutoffHistoryOut(BaseModel):
    id: int
    cutoff_date: _dt.date
    action: str
    reason: str
    order_no: str | None = None
    changed_night: _dt.date | None = None
    created_at: str


class CutoffChangeOut(BaseModel):
    """一次住宿单写入触发的收齐日自动回退(与住宿单同事务生效)。"""

    order_no: str
    previous_cutoff_date: _dt.date
    cutoff_date: _dt.date
    changed_night: _dt.date
    version: int


class CollectionCityStatOut(BaseModel):
    city: str
    confirmed_single_nights: int = Field(
        ..., description="已定单城人夜: 仅一城且较早结束的单城程"
    )
    confirmed_multi_nights: int = Field(
        ..., description="已定多城人夜: 涉及两城及以上的旅程"
    )
    pending_nights: int = Field(
        ..., description="待定人夜: 仅一城且连续到收齐日的旅程"
    )
    total_nights: int


class CollectionTotalsOut(BaseModel):
    confirmed_single_nights: int
    confirmed_multi_nights: int
    pending_nights: int
    total_nights: int


class CollectionMonthlyOut(BaseModel):
    year: int
    month: int
    cutoff_date: _dt.date | None = Field(
        ..., description="查询时刻的全域收齐日(含当天); 未登记为 null"
    )
    items: list[CollectionCityStatOut]
    totals: CollectionTotalsOut


class EntryOut(BaseModel):
    passenger_code: str
    city: str
    check_in: _dt.date
    check_out: _dt.date
    nights: int


class OrderOut(BaseModel):
    order_no: str
    status: str
    version: int
    created_at: str
    updated_at: str
    entries: list[EntryOut]


class RecomputeResult(BaseModel):
    order_no: str
    action: str
    recomputed_passengers: list[str]
    cutoff_change: CutoffChangeOut | None = Field(
        None,
        description="若本次写入触发收齐日自动回退, 给出回退前后日期与最早变动夜",
    )


class MonthlyStatOut(BaseModel):
    city: str
    year: int
    month: int
    single_city_nights: int
    multi_city_nights: int
    total_nights: int


class TripOut(BaseModel):
    passenger_code: str
    trip_seq: int
    trip_type: str
    start_date: _dt.date
    end_date: _dt.date
    cities: list[str]
