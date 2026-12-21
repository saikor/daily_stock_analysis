"""Public headers and detail records from the immutable board archive."""

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class BoardReviewRun(BaseModel):
    id: int
    trade_date: date
    observed_at: datetime
    schema_version: int = Field(alias="schema")
    sources: dict[str, dict[str, Any]]
    quality: Literal["complete", "partial"]
    is_backfill: bool
    closed: int | None
    broken: int | None
    theme_count: int
    member_count: int
    evidence_count: int
    attributed_count: int


class BoardReviewHistory(BaseModel):
    items: list[BoardReviewRun]


class BoardReviewDetail(BoardReviewRun):
    stocks: list[dict[str, Any]]
    themes: list[dict[str, Any]]
    items: list[dict[str, Any]]


class BoardReviewBar(BaseModel):
    date: str
    source: str
    open_fen: int
    close_fen: int
    high_fen: int
    low_fen: int
    volume_shares: int | None
    amount_yuan: int | None
    pre_close_fen: int | None
    observed_at: str


class BoardReviewStockInsights(BaseModel):
    trail: list[str]
    bars: list[BoardReviewBar]
    price_status: str


class BoardReviewRole(BaseModel):
    label: str
    basis: str
    leader: str | None
    gap_pp: float | None


class BoardReviewOutcome(BaseModel):
    code: str
    name: str
    streak: int | None
    outcome: str


class BoardReviewGroup(BaseModel):
    key: str
    name: str
    counts: list[int | None]
    stage: str
    note: str
    broken: int | None
    firsts: int | None
    earliest: list[str]
    yesterday: list[BoardReviewOutcome]
    roles: dict[str, BoardReviewRole]


class BoardReviewInsights(BaseModel):
    version: int
    dates: list[str]
    run_ids: list[int | None]
    mixed_sources: bool
    groups: list[BoardReviewGroup]
    stocks: dict[str, BoardReviewStockInsights]
    quality_overview: dict[str, Any]
    coverage_trend: dict[str, Any]
    revision: dict[str, Any] | None = None
