"""Public response models for the assistant."""

from typing import Literal

from pydantic import BaseModel, Field


class Capabilities(BaseModel):
    source: Literal["GPCS"] = "GPCS"
    scopeKey: str | None = None
    scopeLabel: str = "访问范围待核实"
    accessMode: Literal["shared", "authenticated"] | None = None
    readOnly: Literal[True] = True
    recordTypes: list[Literal["part", "experiment", "measurement"]] = Field(
        default_factory=list
    )
    available: bool = False
    reasonCode: Literal["scope_unresolved", "gpcs_unavailable"] | None = "scope_unresolved"
