"""Independent raw-SQLite + raw-CSV auditor with ZERO imports from orchestrate.*."""

from __future__ import annotations

import csv
import json
import math
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

_TS_RE = re.compile(r"\d{2}:\d{2}(?:\.\d+)?\s*[–-]\s*\d{2}:\d{2}(?:\.\d+)?")
_SCOPE_TOK_RE = re.compile(r"\bscope_\d+\b")


def _fmt_ms(ms: int) -> str:
    sec = ms / 1000.0
    m = int(sec // 60)
    s = sec - m * 60
    if abs(s - round(s)) < 1e-6:
        return f"{m:02d}:{int(round(s)):02d}"
    return f"{m:02d}:{s:04.1f}"


def _raw_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


@dataclass
class IndependentAuditResult:
    case_id: str
    passed: bool
    failures: list[str] = field(default_factory=list)


def audit_output_against_raw_tables(
    output_csv: Path,
    dataset_dir: Path,
    sample: bool = False,
) -> dict[str, IndependentAuditResult]:
    """Independently verify output.csv directly from raw SQLite tables and request CSVs."""
    req_csv = dataset_dir / (
        "sample_marketing_requests.csv" if sample else "marketing_requests.csv"
    )
    with req_csv.open("r", encoding="utf-8", newline="") as f:
        reqs = {r["case_id"]: r for r in csv.DictReader(f)}

    with output_csv.open("r", encoding="utf-8", newline="") as f:
        rows = {r["case_id"]: r for r in csv.DictReader(f)}

    conn_cs = _raw_ro(dataset_dir / "case_scopes.sqlite")
    conn_al = _raw_ro(dataset_dir / "ad_limits.sqlite")
    conn_ad = _raw_ro(dataset_dir / "ads.sqlite")
    conn_dr = _raw_ro(dataset_dir / "delivery_report.sqlite")
    conn_or = _raw_ro(dataset_dir / "outcome_reports.sqlite")
    conn_sr = _raw_ro(dataset_dir / "secondary_reports.sqlite")
    conn_ab = _raw_ro(dataset_dir / "ab_tests.sqlite")
    conn_vs = _raw_ro(dataset_dir / "video_segment_metrics.sqlite")

    all_del_scope = dict(
        conn_dr.execute("SELECT delivery_id, scope_id FROM delivery_report").fetchall()
    )
    all_ads_media = dict(
        conn_ad.execute("SELECT ad_id, media_path FROM ads").fetchall()
    )

    results: dict[str, IndependentAuditResult] = {}
    try:
        for cid, req in reqs.items():
            fails: list[str] = []
            row = rows.get(cid)
            if row is None:
                results[cid] = IndependentAuditResult(cid, False, ["Missing row in CSV."])
                continue

            as_of = req["as_of"]
            budget = float(req["budget_usd"])
            sec_metric = req["secondary_metric"]
            sec_op = req["secondary_operator"]
            sec_lim = float(req["secondary_limit_pct"])
            success_ev = req["success_event"]

            # 1. Raw scopes & deliveries <= as_of
            scopes = {
                r["scope_id"]: dict(r)
                for r in conn_cs.execute(
                    "SELECT * FROM case_scopes WHERE case_id=?", (cid,)
                ).fetchall()
            }
            sids = list(scopes.keys())
            sph = ",".join("?" for _ in sids)
            dels = (
                [
                    dict(r)
                    for r in conn_dr.execute(
                        f"SELECT * FROM delivery_report WHERE scope_id IN ({sph}) AND delivery_date <= ?",
                        [*sids, as_of],
                    ).fetchall()
                ]
                if sids
                else []
            )
            dids = [d["delivery_id"] for d in dels]
            dph = ",".join("?" for _ in dids)

            # 2. Raw latest ad_limits <= as_of
            active_limits: dict[tuple[str, str], dict[str, Any]] = {}
            if sids:
                for r in conn_al.execute(
                    f"SELECT * FROM ad_limits WHERE scope_id IN ({sph}) AND reported_on <= ? AND effective_on <= ? "
                    f"ORDER BY effective_on ASC, reported_on ASC, limit_id ASC",
                    [*sids, as_of, as_of],
                ).fetchall():
                    active_limits[(r["scope_id"], r["ad_id"])] = dict(r)

            # 3. Raw latest outcome & secondary snapshots <= as_of
            out_snaps: dict[str, dict[str, Any]] = {}
            sec_snaps: dict[str, dict[str, Any]] = {}
            if dids:
                for r in conn_or.execute(
                    f"SELECT * FROM outcome_reports WHERE delivery_id IN ({dph}) AND event=? AND reported_on <= ? "
                    f"ORDER BY reported_on ASC, report_id ASC",
                    [*dids, success_ev, as_of],
                ).fetchall():
                    out_snaps[r["delivery_id"]] = dict(r)
                for r in conn_sr.execute(
                    f"SELECT * FROM secondary_reports WHERE delivery_id IN ({dph}) AND metric=? AND reported_on <= ? "
                    f"ORDER BY reported_on ASC, report_id ASC",
                    [*dids, sec_metric, as_of],
                ).fetchall():
                    sec_snaps[r["delivery_id"]] = dict(r)

            # 4. Raw budget, eligibility, caps, and secondary check on allocations_json
            allocs = json.loads(row["allocations_json"])
            unalloc = float(row["unallocated_budget_usd"])
            total_alloc = 0.0
            scope_totals: dict[str, float] = {}
            for a in allocs:
                aid = a["ad_variant_id"]
                sid = a["scope"]["scope_id"]
                amt = float(a["allocation_usd"])
                total_alloc += amt
                scope_totals[sid] = scope_totals.get(sid, 0.0) + amt

                sc = scopes.get(sid)
                if not sc or sc["eligible"] != 1:
                    fails.append(f"Raw audit: allocation {aid}/{sid} is ineligible.")
                lim = active_limits.get((sid, aid))
                if lim:
                    if lim["remaining_capacity"] == 0 or (
                        lim["max_spend_usd"] is not None and amt > lim["max_spend_usd"] + 1e-6
                    ):
                        fails.append(
                            f"Raw audit: allocation {aid}/{sid}=${amt} exceeds active ad_limit."
                        )

                # Recompute secondary rate directly from raw deliveries
                pair_dels = [d for d in dels if d["scope_id"] == sid and d["ad_id"] == aid]
                ss = [sec_snaps.get(d["delivery_id"]) for d in pair_dels]
                if not ss or any(
                    x is None or x["numerator"] is None or x["settles_on"] is not None
                    for x in ss
                ):
                    fails.append(f"Raw audit: allocation {aid}/{sid} has unsettled secondary metric.")
                else:
                    num = sum(x["numerator"] for x in ss if x)
                    den = sum(x["denominator"] for x in ss if x)
                    pct = 100.0 * num / den if den > 0 else None
                    ok = (pct <= sec_lim) if (pct is not None and sec_op == "<=") else (
                        pct >= sec_lim if pct is not None else False
                    )
                    if not ok:
                        fails.append(f"Raw audit: allocation {aid}/{sid} violates secondary limit ({pct:.2f}%).")

            for sid, sp in scope_totals.items():
                sc = scopes.get(sid)
                if sc and sc["max_spend_usd"] is not None and sp > sc["max_spend_usd"] + 1e-6:
                    fails.append(f"Raw audit: scope {sid} spend ${sp} exceeds cap ${sc['max_spend_usd']}.")
            if abs(total_alloc + unalloc - budget) > 1e-5:
                fails.append(f"Raw audit: budget {total_alloc} + {unalloc} != {budget}.")

            # 4a. Check "Require at least N confirmed outcomes" and "must reserve one workspace creative"
            m_min_out = re.search(r"Require\s+at\s+least\s+(\d+)\s+confirmed\s+outcomes\b", req["question"], re.I)
            if m_min_out:
                min_out = int(m_min_out.group(1))
                for a in allocs:
                    aid, sid = a["ad_variant_id"], a["scope"]["scope_id"]
                    pair_dels = [d for d in dels if d["scope_id"] == sid and d["ad_id"] == aid]
                    os_list = [out_snaps.get(d["delivery_id"]) for d in pair_dels]
                    cnt = sum(x["count"] for x in os_list if x and x["count"] is not None)
                    if cnt < min_out:
                        fails.append(
                            f"Raw audit: allocation {aid}/{sid} has {cnt} confirmed outcomes < required floor {min_out}."
                        )
            if re.search(r"must\s+reserve\s+one\s+workspace\s+creative\b", req["question"], re.I):
                funded_ads = {a["ad_variant_id"] for a in allocs}
                if len(funded_ads) > 1:
                    fails.append(f"Raw audit: reserved {len(funded_ads)} creatives; must reserve at most one.")

            # 4b. Recompute decision_metrics_json directly from raw SQLite rows
            for dm in json.loads(row["decision_metrics_json"]):
                aid = dm.get("ad_variant_id")
                sid = (dm.get("scope") or {}).get("scope_id")
                sc = scopes.get(sid)
                if not sc or sc["eligible"] != 1:
                    fails.append(f"Raw audit: decision_metrics includes ineligible {aid}/{sid}.")
                    continue
                pair_dels = [d for d in dels if d["scope_id"] == sid and d["ad_id"] == aid]
                spend = round(sum(d["spend_usd"] for d in pair_dels), 2)
                os_list = [out_snaps.get(d["delivery_id"]) for d in pair_dels]
                if any(x and (x["count"] is None or x["settles_on"] is not None) for x in os_list):
                    exp_p_status = "pending"
                    exp_out = None
                elif not os_list or any(x is None for x in os_list):
                    exp_p_status = "unavailable"
                    exp_out = None
                else:
                    exp_out = sum(x["count"] for x in os_list if x)
                    exp_p_status = (
                        "unavailable"
                        if (req["objective"] == "cost_per_outcome" and exp_out == 0)
                        else "confirmed"
                    )
                got_p = dm.get("primary") or {}
                if got_p.get("status") not in (exp_p_status, "projected"):
                    fails.append(f"Raw audit: {aid}/{sid} primary status {got_p.get('status')} != {exp_p_status}.")
                elif exp_p_status == "confirmed" and req["objective"] == "cost_per_outcome" and exp_out:
                    exp_cpo = round(spend / exp_out, 2)
                    if got_p.get("value") != exp_cpo:
                        fails.append(f"Raw audit: {aid}/{sid} CPO {got_p.get('value')} != {exp_cpo}.")

            # 5. Raw delivery_XX scope accuracy in evidence_refs_json (catches case_73)
            for ref in json.loads(row["evidence_refs_json"]):
                sid = ref.get("source_id", "")
                if sid.startswith("delivery_") and sid in all_del_scope:
                    true_sc = all_del_scope[sid]
                    mentioned = _SCOPE_TOK_RE.findall(ref.get("detail", ""))
                    if mentioned and true_sc not in mentioned:
                        fails.append(
                            f"Raw audit: evidence_ref {sid} cites scope {mentioned} instead of true {true_sc}."
                        )

            # 6. Raw video_segment_metrics timestamp citation check (catches defect 5)
            vsm_rows = (
                [
                    dict(r)
                    for r in conn_vs.execute(
                        f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({dph}) AND reported_on <= ?",
                        [*dids, as_of],
                    ).fetchall()
                ]
                if dids
                else []
            )
            vsm_by_id = {r["segment_report_id"]: r for r in vsm_rows}
            del_ad = {d["delivery_id"]: d["ad_id"] for d in dels}
            vsm_by_ad: dict[str, list[dict[str, Any]]] = {}
            for vr in vsm_rows:
                ad_for_seg = del_ad.get(vr["delivery_id"])
                if ad_for_seg:
                    vsm_by_ad.setdefault(ad_for_seg, []).append(vr)

            for cr in json.loads(row["creative_recommendations_json"]):
                ref_txt = cr.get("reference") or ""
                src = cr.get("source_id") or ""
                aid = cr.get("ad_variant_id")
                if _TS_RE.search(ref_txt):
                    ad_segs = vsm_by_ad.get(aid, []) if aid else vsm_rows
                    if ad_segs:
                        if not src.startswith("video-segment_") or src not in vsm_by_id:
                            fails.append(
                                f"Raw audit: timestamped creative '{ref_txt}' cites '{src}' instead of a valid video-segment_*."
                            )
                        else:
                            seg = vsm_by_id[src]
                            exp_ts = f"{_fmt_ms(seg['segment_start_ms'])}–{_fmt_ms(seg['segment_end_ms'])}"
                            if ref_txt != exp_ts:
                                fails.append(
                                    f"Raw audit: timestamp '{ref_txt}' does not match {src} bounds '{exp_ts}'."
                                )
                    else:
                        # No VSM rows for this ad -> must cite ad_XX and be an mp4
                        if src != aid or not str(all_ads_media.get(aid, "")).endswith(".mp4"):
                            fails.append(
                                f"Raw audit: timestamped creative '{ref_txt}' lacks video-segment evidence and cites '{src}'."
                            )

            # 7. Independent raw-text test cost & deadline feasibility audit (catches case_50, case_433, case_459)
            parsed_comps = json.loads(row["comparisons_json"])
            for comp in parsed_comps:
                if comp.get("status") == "proposed":
                    arms_txt = " ".join(comp.get("arms") or []).lower()
                    if (
                        not comp.get("arms")
                        or "current control creative" in arms_txt
                        or "single-variable treatment creative" in arms_txt
                    ):
                        fails.append("Raw audit: proposed comparison uses generic filler arms instead of grounded creatives.")
            _audit_raw_feasibility(
                req=req,
                active_limits=list(active_limits.values()),
                unalloc=unalloc,
                comparisons=parsed_comps,
                fails=fails,
            )

            # 8. Deterministic prose claim verification on rationale
            rationale_txt = row.get("rationale") or ""
            for m_del in re.finditer(r"\b(delivery_\d+)\b", rationale_txt):
                did_tok = m_del.group(1)
                if did_tok in all_del_scope:
                    true_sc = all_del_scope[did_tok]
                    # Check a local 80-char window around delivery_XX mention for wrong scope_YY
                    win_start = max(0, m_del.start() - 40)
                    win_end = min(len(rationale_txt), m_del.end() + 60)
                    window_scopes = _SCOPE_TOK_RE.findall(rationale_txt[win_start:win_end])
                    if window_scopes and true_sc not in window_scopes:
                        fails.append(
                            f"Raw audit: rationale pairs {did_tok} with {window_scopes} instead of true {true_sc}."
                        )
            for comp in parsed_comps:
                if comp.get("status") == "proposed" and comp.get("fits_deadline") is False:
                    if re.search(r"\b(?:meets|fits|can\s+report\s+by)\b[^.]{0,30}\bdeadline\b", rationale_txt, re.I) and not re.search(
                        r"\b(?:miss|misses|cannot|not\s+meet|fails)\b", rationale_txt, re.I
                    ):
                        fails.append("Raw audit: rationale claims deadline is met while fits_deadline=False.")

            results[cid] = IndependentAuditResult(cid, not fails, fails)
    finally:
        for c in (conn_cs, conn_al, conn_ad, conn_dr, conn_or, conn_sr, conn_ab, conn_vs):
            c.close()

    return results


def _audit_raw_feasibility(
    req: dict[str, str],
    active_limits: list[dict[str, Any]],
    unalloc: float,
    comparisons: list[dict[str, Any]],
    fails: list[str],
) -> None:
    """Independently parse raw question + ad_limits reasons for test cost/deadline checks."""
    texts = [req["question"]] + [lim["reason"] for lim in active_limits]
    joined = "\n".join(texts)
    as_of = req["as_of"]
    year = int(as_of[:4])

    # Parse target deadline
    target_dl: str | None = None
    m_iso = re.search(r"\b(?:by|before)\s+(\d{4}-\d{2}-\d{2})\b", req["question"], re.I)
    if m_iso:
        target_dl = m_iso.group(1)
    else:
        m_md = re.search(
            r"(?:\b(?:by|before|is\s+on)\s+(?:the\s+)?|\bthe\s+)"
            r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})"
            r"(?:\s+result\s+deadline|\s+readout|\s+review)?\b",
            req["question"],
            re.I,
        )
        if m_md:
            target_dl = datetime.strptime(
                f"{m_md.group(1)} {m_md.group(2)} {year}", "%B %d %Y"
            ).date().isoformat()

    # Check dual-slot quotes
    slot_re = re.compile(r"\b(Standard|Accelerated)\s+costs\s+\$([0-9]+(?:\.[0-9]+)?)\s+total[^.]*\.", re.I)
    slots = list(slot_re.finditer(joined))
    prop = next((c for c in comparisons if c.get("status") == "proposed"), None)
    if slots and prop is not None:
        m_start = re.search(r"\bStart\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})\b", joined, re.I)
        start_dt = (
            datetime.strptime(f"{m_start.group(1)} {m_start.group(2)} {year}", "%B %d %Y").date()
            if m_start
            else date.fromisoformat(as_of)
        )
        m_rev = re.search(r"Allow\s+(\w+)\s+(?:more\s+)?days?\s+after\s+delivery", joined, re.I)
        rev_days = {"one": 1, "two": 2, "three": 3}.get((m_rev.group(1) if m_rev else "").lower(), 0)
        if m_rev and m_rev.group(1).isdigit():
            rev_days = int(m_rev.group(1))

        feasible_slots = []
        for sm in slots:
            sent = sm.group(0)
            cost = float(sm.group(2))
            needs = int(re.search(r"needs\s+(\d+)", sent, re.I).group(1))
            avail = int(re.search(r"has\s+(\d+)", sent, re.I).group(1))
            daily = int(re.search(r"(?:delivers|can\s+deliver)\s+(\d+)", sent, re.I).group(1))
            res_dt = (start_dt + timedelta(days=math.ceil(needs / daily) + rev_days)).isoformat()
            dl_ok = (res_dt <= target_dl) if target_dl else True
            if avail >= needs and unalloc + 1e-9 >= cost and dl_ok:
                feasible_slots.append((sm.group(1), cost, dl_ok))
        if prop.get("estimated_cost_usd") is None or prop.get("fits_deadline") is None:
            fails.append("Raw audit: dual-slot test proposal missing estimated_cost_usd or fits_deadline.")
        elif not feasible_slots and prop.get("fits_deadline") is not False:
            fails.append("Raw audit: no slot fits inventory+deadline, yet fits_deadline != False.")
        elif feasible_slots:
            best_cost = feasible_slots[-1][1] if len(feasible_slots) == 1 else max(feasible_slots, key=lambda x: x[1])[1]
            if abs(float(prop.get("estimated_cost_usd", -1)) - best_cost) > 1e-6 or prop.get("fits_deadline") is not True:
                fails.append(f"Raw audit: expected feasible slot cost ${best_cost} and fits_deadline=True.")
        return

    # Single-arm pricing audit
    m_arm = re.search(
        r"(?:\$([0-9]+(?:\.[0-9]+)?)\s*(?:of\s+media\s+)?(?:for\s+each|per)\s+arm|\$([0-9]+(?:\.[0-9]+)?)-per-arm|Media\s+is\s+\$([0-9]+(?:\.[0-9]+)?)\s+per\s+arm|media\s+floor\s+is\s+\$([0-9]+(?:\.[0-9]+)?)\s+for\s+each\s+arm)",
        joined,
        re.I,
    )
    if m_arm and prop is not None:
        arm_cost = float(next(g for g in m_arm.groups() if g is not None))
        m_setup = re.search(
            r"(?:one-time\s+\$([0-9]+(?:\.[0-9]+)?)\s+setup\s+(?:fee|charge)|setup\s+(?:fee|charge)\s+of\s+\$([0-9]+(?:\.[0-9]+)?)|setup\s+is\s+\$([0-9]+(?:\.[0-9]+)?)\s*(?:once)?)",
            joined,
            re.I,
        )
        setup = float(next(g for g in m_setup.groups() if g is not None)) if m_setup else 0.0
        exp_cost = round(2.0 * arm_cost + setup, 2)
        if abs(float(prop.get("estimated_cost_usd", -1)) - exp_cost) > 1e-6:
            fails.append(
                f"Raw audit: proposed test cost got {prop.get('estimated_cost_usd')}, expected {exp_cost}."
            )
        m_req_u = re.search(r"(?:takes|must\s+book)\s+(\d+)\s+(?:unique|distinct)\s+eligible\b", joined, re.I)
        m_cap_d = re.search(r"(?:(?:assign|assigned)\s+(\d+)|(\d+)\s+assigned)\s+per\s+arm\s+(?:each|per)\s+day", joined, re.I)
        m_rev_s = re.search(r"Allow\s+(\w+)\s+(?:more\s+)?days?\s+after\s+delivery", joined, re.I)
        if m_req_u and m_cap_d and target_dl:
            req_u = int(m_req_u.group(1))
            cap_d = int(next(g for g in m_cap_d.groups() if g is not None))
            rev_d = {"one": 1, "two": 2, "three": 3}.get((m_rev_s.group(1) if m_rev_s else "").lower(), 0)
            m_b = re.search(r"begins\s+(\d{4}-\d{2}-\d{2})", joined, re.I)
            m_sm = re.search(
                r"(?:\bStart\b|test\s+slot\s+is)\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})\b",
                joined,
                re.I,
            )
            if m_b:
                st_dt = date.fromisoformat(m_b.group(1))
            elif m_sm:
                st_dt = datetime.strptime(f"{m_sm.group(1)} {m_sm.group(2)} {year}", "%B %d %Y").date()
            else:
                st_dt = date.fromisoformat(as_of)
            exp_res = (st_dt + timedelta(days=math.ceil(req_u / cap_d) + rev_d)).isoformat()
            exp_dl = exp_res <= target_dl
            if prop.get("fits_deadline") != exp_dl:
                fails.append(
                    f"Raw audit: proposed fits_deadline got {prop.get('fits_deadline')}, expected {exp_dl} ({exp_res} vs {target_dl})."
                )
