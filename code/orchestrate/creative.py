"""Video segment metric alignment and peer ad benchmark retrieval."""

from __future__ import annotations

from orchestrate.db import DatasetRepository
from orchestrate.models import (
    CaseScope,
    DeliveryRow,
    MarketingRequest,
    PeerDeliveryBenchmark,
    VideoSegmentMetric,
)


def _format_ms(ms: int) -> str:
    total_sec = ms / 1000.0
    mins = int(total_sec // 60)
    secs = total_sec - mins * 60
    if abs(secs - round(secs)) < 1e-6:
        return f"{mins:02d}:{int(round(secs)):02d}"
    return f"{mins:02d}:{secs:04.1f}"


def format_timestamp_range(start_ms: int, end_ms: int) -> str:
    """Format millisecond bounds as MM:SS–MM:SS (preserving fractional seconds when present)."""
    return f"{_format_ms(start_ms)}–{_format_ms(end_ms)}"


def get_case_video_segments(
    deliveries: list[DeliveryRow],
    as_of: str,
    repo: DatasetRepository,
) -> list[VideoSegmentMetric]:
    """Retrieve and enrich video segment metrics visible by as_of."""
    if not deliveries:
        return []
    del_by_id = {d.delivery_id: d for d in deliveries}
    raw_rows = repo.get_video_segment_rows(list(del_by_id.keys()), as_of)
    results: list[VideoSegmentMetric] = []
    for row in raw_rows:
        d = del_by_id[row["delivery_id"]]
        p_start = int(row["playbacks_at_start"])
        p_end = int(row["playbacks_at_end"])
        cta = row.get("cta_clicks")
        comp_rate = round(100.0 * p_end / p_start, 2) if p_start > 0 else None
        cta_rate = (
            round(100.0 * int(cta) / p_start, 2)
            if cta is not None and p_start > 0
            else None
        )
        results.append(
            VideoSegmentMetric(
                segment_report_id=row["segment_report_id"],
                delivery_id=row["delivery_id"],
                ad_id=d.ad_id,
                scope_id=d.scope_id,
                segment_start_ms=int(row["segment_start_ms"]),
                segment_end_ms=int(row["segment_end_ms"]),
                timestamp_range=format_timestamp_range(
                    int(row["segment_start_ms"]), int(row["segment_end_ms"])
                ),
                playbacks_at_start=p_start,
                playbacks_at_end=p_end,
                completion_rate_pct=comp_rate,
                cta_clicks=int(cta) if cta is not None else None,
                cta_clicks_per_100_starts=cta_rate,
                reported_on=row["reported_on"],
            )
        )
    return results


def get_peer_benchmarks(
    req: MarketingRequest,
    campaign_scopes: list[CaseScope],
    repo: DatasetRepository,
) -> list[PeerDeliveryBenchmark]:
    """Retrieve peer ad creative & performance benchmarks visible by as_of."""
    ads_by_id = repo.get_ads_for_campaign(req.campaign_id)
    peer_deliveries = repo.get_peer_deliveries_for_campaign(req.campaign_id, req.as_of)
    if not peer_deliveries:
        return []

    peer_scope_ids = sorted({d.scope_id for d in peer_deliveries})
    peer_scopes = repo.get_scopes_by_ids(peer_scope_ids)
    dids = [d.delivery_id for d in peer_deliveries]
    outcomes_by_did = repo.get_all_outcomes_for_deliveries(dids, req.as_of)
    sec_by_did = repo.get_all_secondary_for_deliveries(dids, req.as_of)

    eligible_scopes = [s for s in campaign_scopes if s.eligible == 1]
    eligible_countries = {s.country for s in eligible_scopes}
    eligible_regions = {s.region for s in eligible_scopes if s.region}

    benchmarks: list[PeerDeliveryBenchmark] = []
    for d in peer_deliveries:
        ad = ads_by_id.get(d.ad_id)
        scope = peer_scopes.get(d.scope_id)
        if ad is None or scope is None:
            continue

        snaps = [s for s in outcomes_by_did.get(d.delivery_id, []) if s.stage == "outcome"]
        out_snap = next((s for s in snaps if s.event == req.success_event), snaps[0] if snaps else None)

        if out_snap is None:
            o_status = "unavailable"
            o_cnt = None
            cpo = None
        elif out_snap.count is None or out_snap.settles_on is not None:
            o_status = "pending"
            o_cnt = None
            cpo = None
        else:
            o_status = "confirmed"
            o_cnt = out_snap.count
            cpo = round(d.spend_usd / o_cnt, 2) if o_cnt and o_cnt > 0 else None

        sec_snap = sec_by_did.get(d.delivery_id)
        if sec_snap is None:
            s_status = "unavailable"
            s_val = None
        elif sec_snap.numerator is None or sec_snap.settles_on is not None:
            s_status = "pending"
            s_val = None
        elif not sec_snap.denominator or sec_snap.denominator <= 0:
            s_status = "unavailable"
            s_val = None
        else:
            s_status = "confirmed"
            s_val = round(100.0 * sec_snap.numerator / sec_snap.denominator, 2)

        notes: list[str] = []
        if out_snap and out_snap.event != req.success_event:
            notes.append(f"Different outcome event ({out_snap.event} vs {req.success_event}).")
        if scope.country not in eligible_countries:
            notes.append(f"Different country ({scope.country} vs {sorted(eligible_countries)}).")
        elif scope.region and eligible_regions and scope.region not in eligible_regions:
            notes.append(f"Different region ({scope.region} vs {sorted(eligible_regions)}).")
        if not notes:
            notes.append("Comparable market and qualifying outcome definition.")

        benchmarks.append(
            PeerDeliveryBenchmark(
                ad=ad,
                scope=scope,
                delivery=d,
                outcome_event=out_snap.event if out_snap else None,
                qualifying_outcomes=o_cnt,
                measurement_definition=out_snap.measurement_definition if out_snap else None,
                cost_per_outcome=cpo,
                outcome_status=o_status,  # type: ignore[arg-type]
                secondary_metric=sec_snap.metric if sec_snap else None,
                secondary_value=s_val,
                secondary_window_days=sec_snap.window_days if sec_snap else None,
                secondary_status=s_status,  # type: ignore[arg-type]
                outcome_report_id=out_snap.report_id if out_snap else None,
                secondary_report_id=sec_snap.report_id if sec_snap else None,
                comparable_notes=notes,
            )
        )

    return benchmarks
