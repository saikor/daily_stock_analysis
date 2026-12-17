"""Typed inputs for the personal post-close notebook."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PracticeDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{8,64}$")
    run_id: int = Field(ge=1, le=2**63 - 1)
    code: str = Field(pattern=r"^[0-9]{6}$")
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    role: Literal["龙头", "补涨", "前排", "跟随", "未确定", "其他"] = "未确定"
    call: Literal["yes", "no", "skip"]
    reason: str = Field(min_length=1, max_length=500)
    watch: str = Field(default="", max_length=300)
    invalidation: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def require_conditions(self):
        if self.call != "skip" and not (self.watch and self.invalidation):
            raise ValueError("An observation and an invalidation condition are required")
        return self


class PracticeReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    tag: Literal["", "角色判错", "题材分歧", "催化误读", "执行假设", "数据缺失", "主动放弃", "符合预期", "其他"] = ""
    note: str = Field(default="", max_length=1000)
