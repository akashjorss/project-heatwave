"""Strict Pydantic v2 schemas for structured agent outputs and validation."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DemandCorrectionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    date: str
    factor: float = Field(gt=0.5, lt=1.5)
    reason: str = ""


class DemandReviewOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    forecast_review: str
    corrections: list[DemandCorrectionItem] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high"] = "medium"


class FlowReviewOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    flow_review: str
    shift_pct: float = Field(default=0.0, ge=-30.0, le=30.0)
    confidence: Literal["low", "medium", "high"] = "medium"


class PlantSetpointChoice(BaseModel):
    model_config = ConfigDict(extra="ignore")
    power_pct: float = Field(ge=0.0, le=100.0)
    start_hour_offset: int = Field(default=1, ge=1)
    action: Literal[
        "MAINTAIN_CURRENT_PLAN",
        "REDUCE_POWER",
        "RAISE_POWER",
        "SHUT_DOWN",
    ] = "MAINTAIN_CURRENT_PLAN"


class PlantSimReportOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    decision: PlantSetpointChoice
    summary: str
    key_risks: list[str] = Field(default_factory=list)


class PlantNoticeReportOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    summary: str
    derogation_case: str
    key_risks: list[str] = Field(default_factory=list)


class DerogationRequestChoice(BaseModel):
    model_config = ConfigDict(extra="ignore")
    plant_key: str
    rationale: str


class OrchestratorDecisionOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    derogation_requests: list[DerogationRequestChoice] = Field(default_factory=list)
    no_request_reason: str | None = None
    saint_laurent_rationale: str = ""
    plant_rationales: dict[str, str] = Field(default_factory=dict)
    tradeoff_summary: str
    headline: str
