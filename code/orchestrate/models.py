"""Typed Pydantic v2 models for dataset records, evidence, and output contracts."""

from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field

MetricStatus = Literal["confirmed", "pending", "unavailable", "partial_window", "projected"]


class MarketingRequest(BaseModel):
    case_id: str
    campaign_id: str
    question: str
    as_of: str
    decision_deadline: str
    budget_usd: float
    objective: Literal["cost_per_outcome", "net_value", "max_confirmed_outcomes"]
    success_event: str
    outcome_value_usd: float | None = None
    incentive_cost_usd: float | None = None
    secondary_metric: str
    secondary_operator: Literal["<=", ">="]
    secondary_limit_pct: float


class CampaignBrief(BaseModel):
    campaign_id: str
    title: str
    markdown: str
    file_path: str


class CaseScope(BaseModel):
    scope_id: str
    case_id: str | None = None
    country: str
    region: str | None = None
    audience: str
    platform: str
    channel: str
    device: str | None = None
    os: str | None = None
    language: str | None = None
    age_band: str | None = None
    eligible: int | None = None
    max_spend_usd: float | None = None


class AdRecord(BaseModel):
    ad_id: str
    campaign_id: str
    ad_copy: str | None = None
    cta: str | None = None
    media_path: str = ""
    ad_source: Literal["campaign", "peer"]
    brand: str


class AdLimit(BaseModel):
    limit_id: str
    scope_id: str
    ad_id: str
    max_spend_usd: float | None = None
    remaining_capacity: int | None = None
    effective_on: str
    reported_on: str
    reason: str


class DeliveryRow(BaseModel):
    delivery_id: str
    scope_id: str
    delivery_date: str
    impressions: int
    clicks: int
    interactions: int | None = None
    video_starts: int | None = None
    spend_usd: float
    ad_id: str


class OutcomeSnapshot(BaseModel):
    report_id: str
    delivery_id: str
    event: str
    stage: Literal["funnel", "outcome"]
    count: int | None = None
    reported_on: str
    settles_on: str | None = None
    measurement_definition: str | None = None


class SecondarySnapshot(BaseModel):
    report_id: str
    delivery_id: str
    metric: str
    numerator: int | None = None
    denominator: int | None = None
    window_days: int
    reported_on: str
    settles_on: str | None = None


class ScopeRef(BaseModel):
    scope_id: str


class PrimaryMetricResult(BaseModel):
    name: str
    unit: str
    value: float | int | None
    status: MetricStatus


class SecondaryMetricResult(BaseModel):
    name: str
    unit: str
    value: float | None
    status: MetricStatus
    limit: float
    operator: Literal["<=", ">="]
    meets_limit: bool | None
    numerator: int | None = None
    denominator: int | None = None
    settles_on: str | None = None


class PlacementEvaluation(BaseModel):
    ad_variant_id: str
    scope_id: str
    eligible: bool
    scope_max_spend_usd: float | None
    ad_max_spend_usd: float | None
    effective_cap_usd: float | None
    remaining_capacity: int | None = None
    delivery_ids: list[str] = Field(default_factory=list)
    spend_usd: float
    qualifying_outcomes: int | None
    funnel_events: dict[str, int] = Field(default_factory=dict)
    primary: PrimaryMetricResult
    secondary: SecondaryMetricResult
    active_limit: AdLimit | None = None
    outcome_report_ids: list[str] = Field(default_factory=list)
    secondary_report_ids: list[str] = Field(default_factory=list)
    is_reservation_alternative: bool = False
    is_complete_block_alternative: bool = False
    signed_contribution_per_order: float | None = None
    projected_outcomes: int | None = None
    projected_net_value: float | None = None


class AllocationItem(BaseModel):
    ad_variant_id: str
    scope: ScopeRef
    allocation_usd: float | int


class AllocationPlan(BaseModel):
    case_id: str
    allocations: list[AllocationItem] = Field(default_factory=list)
    unallocated_budget_usd: float | int
    placements: list[PlacementEvaluation] = Field(default_factory=list)


class ABTestRow(BaseModel):
    comparison_id: str
    arm_id: str
    delivery_id: str
    assignment_method: str
    changed_element: str
    held_fixed: str
    reported_on: str


class ABArmDeliverySummary(BaseModel):
    delivery_id: str
    ad_id: str
    scope_id: str
    spend_usd: float
    qualifying_outcomes: int | None
    primary_value: float | int | None
    primary_status: MetricStatus
    secondary_value: float | None
    secondary_numerator: int | None = None
    secondary_denominator: int | None = None
    secondary_status: MetricStatus
    meets_limit: bool | None = None
    outcome_report_id: str | None = None
    secondary_report_id: str | None = None
    settles_on: str | None = None


class ABArmSummary(BaseModel):
    arm_id: str
    delivery_ids: list[str]
    ad_ids: list[str]
    scope_ids: list[str]
    assignment_methods: list[str]
    changed_element: str
    held_fixed: str
    pooling_valid: bool
    pooling_note: str
    deliveries: list[ABArmDeliverySummary]
    pooled_spend_usd: float
    pooled_qualifying_outcomes: int | None
    pooled_primary_value: float | int | None
    pooled_primary_status: MetricStatus
    pooled_secondary_value: float | None
    pooled_secondary_numerator: int | None = None
    pooled_secondary_denominator: int | None = None
    pooled_secondary_status: MetricStatus
    pooled_meets_limit: bool | None = None


class ABComparisonSummary(BaseModel):
    comparison_id: str
    reported_on: str
    arms: list[ABArmSummary]


class TestFeasibility(BaseModel):
    arm_cost_usd: float | None = None
    setup_fee_usd: float = 0.0
    estimated_cost_usd: float | None = None
    available_for_test_usd: float
    fits_budget: bool | None = None
    start_date: str | None = None
    required_per_arm: int | None = None
    daily_capacity_per_arm: int | None = None
    delivery_days: int | None = None
    review_days: int | None = None
    estimated_result_date: str | None = None
    target_deadline: str | None = None
    fits_deadline: bool | None = None
    selected_slot_name: str | None = None
    slot_evaluations: list[dict[str, object]] = Field(default_factory=list)
    source_limit_id: str | None = None
    notes: list[str] = Field(default_factory=list)


class VideoSegmentMetric(BaseModel):
    segment_report_id: str
    delivery_id: str
    ad_id: str
    scope_id: str
    segment_start_ms: int
    segment_end_ms: int
    timestamp_range: str
    playbacks_at_start: int
    playbacks_at_end: int
    completion_rate_pct: float | None
    cta_clicks: int | None = None
    cta_clicks_per_100_starts: float | None = None
    reported_on: str


class PeerDeliveryBenchmark(BaseModel):
    ad: AdRecord
    scope: CaseScope
    delivery: DeliveryRow
    outcome_event: str | None = None
    qualifying_outcomes: int | None = None
    measurement_definition: str | None = None
    cost_per_outcome: float | None = None
    outcome_status: MetricStatus = "unavailable"
    secondary_metric: str | None = None
    secondary_value: float | None = None
    secondary_window_days: int | None = None
    secondary_status: MetricStatus = "unavailable"
    outcome_report_id: str | None = None
    secondary_report_id: str | None = None
    comparable_notes: list[str] = Field(default_factory=list)


class MediaAssetDescriptor(BaseModel):
    media_path: str
    media_type: Literal["image", "video", "unknown"]
    sha256: str
    file_size_bytes: int
    width: int | None = None
    height: int | None = None
    duration_sec: float | None = None
    ad_ids: list[str] = Field(default_factory=list)
    brand: str | None = None
    ad_copy: str | None = None
    cta: str | None = None
    visual_summary: str = ""
    key_scenes: list[dict[str, str]] = Field(default_factory=list)
    audio_summary: str = ""
    on_screen_text: list[str] = Field(default_factory=list)
    enrichment_source: Literal["local_metadata", "gemini_multimodal"] = "local_metadata"

