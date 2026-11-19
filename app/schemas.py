"""请求体的 Pydantic 模型（结构校验；几何语义校验在 geo.py 中做）。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

MAX_PARCELS = 40
MAX_WELLS = 100


def _coerce_id(v: Any) -> Any:
    """编号允许字符串或整数，统一归一成字符串。"""
    if isinstance(v, bool):
        raise ValueError("编号必须是非空字符串或整数")
    if isinstance(v, int):
        return str(v)
    return v


class ParcelIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    geometry: dict[str, Any]

    _coerce = field_validator("id", mode="before")(_coerce_id)


class WellIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    geometry: dict[str, Any]

    _coerce = field_validator("id", mode="before")(_coerce_id)


class InitRequest(BaseModel):
    """首次提交：区域 + 全部宗地 + 全部井。"""
    region: dict[str, Any]
    parcels: list[ParcelIn] = Field(min_length=1, max_length=MAX_PARCELS)
    wells: list[WellIn] = Field(default_factory=list, max_length=MAX_WELLS)


class ReplaceRequest(BaseModel):
    """整批替换指定宗地：携带所见修订号 + 这些宗地的完整新边界。"""
    base_revision: int = Field(ge=1)
    parcels: list[ParcelIn] = Field(min_length=1, max_length=MAX_PARCELS)


class BoundaryIn(BaseModel):
    """外业核定界线：一条有唯一编号的直线段 + 两侧已有宗地编号。

    两端坐标与宗地边界同处一个平面，必须是整数；两侧宗地号必须不同。
    """
    id: str = Field(min_length=1, max_length=64)
    start: list[Any]
    end: list[Any]
    left_parcel_id: str = Field(min_length=1, max_length=64)
    right_parcel_id: str = Field(min_length=1, max_length=64)

    _coerce_id = field_validator("id", "left_parcel_id", "right_parcel_id",
                                 mode="before")(_coerce_id)

    @model_validator(mode="after")
    def _check_sides(self):
        if self.left_parcel_id == self.right_parcel_id:
            raise ValueError("界线两侧的宗地编号必须不同")
        return self
