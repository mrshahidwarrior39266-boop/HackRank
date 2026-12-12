"""Read-only SQLite, CSV, and campaign brief repository with strict as_of filtering."""

from __future__ import annotations

import csv
import re
import sqlite3
from pathlib import Path

from orchestrate.config import DatasetPaths
from orchestrate.models import (
    ABTestRow,
    AdLimit,
    AdRecord,
    CampaignBrief,
    CaseScope,
    DeliveryRow,
    MarketingRequest,
    OutcomeSnapshot,
    SecondarySnapshot,
)

_CAMPAIGN_ID_RE = re.compile(r"\*\*Campaign ID\*\*\s+`([^`]+)`")


def _opt_float(val: str | None) -> float | None:
    if val is None or val == "":
        return None
    return float(val)


class DatasetRepository:
    """Thread-safe read-only loader for kickoff CSVs, briefs, and SQLite tables."""

    def __init__(self, paths: DatasetPaths | None = None) -> None:
        self.paths = paths or DatasetPaths()
        self._briefs_cache: dict[str, CampaignBrief] | None = None

    def _connect(self, db_path: Path) -> sqlite3.Connection:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def load_requests(self, sample: bool = False) -> list[MarketingRequest]:
        csv_path = (
            self.paths.sample_marketing_requests_csv
            if sample
            else self.paths.marketing_requests_csv
        )
        with csv_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            return [
                MarketingRequest(
                    case_id=row["case_id"],
                    campaign_id=row["campaign_id"],
                    question=row["question"],
                    as_of=row["as_of"],
                    decision_deadline=row["decision_deadline"],
                    budget_usd=float(row["budget_usd"]),
                    objective=row["objective"],  # type: ignore[arg-type]
                    success_event=row["success_event"],
                    outcome_value_usd=_opt_float(row.get("outcome_value_usd")),
                    incentive_cost_usd=_opt_float(row.get("incentive_cost_usd")),
                    secondary_metric=row["secondary_metric"],
                    secondary_operator=row["secondary_operator"],  # type: ignore[arg-type]
                    secondary_limit_pct=float(row["secondary_limit_pct"]),
                )
                for row in reader
            ]

    def load_briefs(self) -> dict[str, CampaignBrief]:
        if self._briefs_cache is not None:
            return self._briefs_cache
        briefs: dict[str, CampaignBrief] = {}
        for md_path in sorted(self.paths.campaign_briefs_dir.glob("*.md")):
            text = md_path.read_text(encoding="utf-8")
            m = _CAMPAIGN_ID_RE.search(text)
            if not m:
                continue
            cid = m.group(1).strip()
            first_line = text.splitlines()[0].lstrip("# ").strip() if text else cid
            briefs[cid] = CampaignBrief(
                campaign_id=cid,
                title=first_line,
                markdown=text,
                file_path=str(md_path.relative_to(self.paths.dataset_dir.parent)).replace("\\", "/"),
            )
        self._briefs_cache = briefs
        return briefs

    def get_brief(self, campaign_id: str) -> CampaignBrief:
        briefs = self.load_briefs()
        if campaign_id not in briefs:
            raise KeyError(f"Campaign brief not found for {campaign_id}")
        return briefs[campaign_id]

    def get_case_scopes(self, case_id: str) -> list[CaseScope]:
        with self._connect(self.paths.case_scopes_db) as conn:
            rows = conn.execute(
                "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
                (case_id,),
            ).fetchall()
        return [CaseScope(**dict(r)) for r in rows]

    def get_ads_for_campaign(self, campaign_id: str) -> dict[str, AdRecord]:
        with self._connect(self.paths.ads_db) as conn:
            rows = conn.execute(
                "SELECT * FROM ads WHERE campaign_id = ? ORDER BY ad_id",
                (campaign_id,),
            ).fetchall()
        return {r["ad_id"]: AdRecord(**dict(r)) for r in rows}

    def get_deliveries(self, scope_ids: list[str], as_of: str) -> list[DeliveryRow]:
        if not scope_ids:
            return []
        placeholders = ",".join("?" for _ in scope_ids)
        sql = (
            f"SELECT * FROM delivery_report "
            f"WHERE scope_id IN ({placeholders}) AND delivery_date <= ? "
            f"ORDER BY delivery_id"
        )
        with self._connect(self.paths.delivery_report_db) as conn:
            rows = conn.execute(sql, [*scope_ids, as_of]).fetchall()
        return [DeliveryRow(**dict(r)) for r in rows]

    def get_latest_outcomes(
        self, delivery_ids: list[str], as_of: str
    ) -> dict[tuple[str, str], OutcomeSnapshot]:
        if not delivery_ids:
            return {}
        placeholders = ",".join("?" for _ in delivery_ids)
        sql = (
            f"SELECT * FROM outcome_reports "
            f"WHERE delivery_id IN ({placeholders}) AND reported_on <= ? "
            f"ORDER BY reported_on ASC, report_id ASC"
        )
        with self._connect(self.paths.outcome_reports_db) as conn:
            rows = conn.execute(sql, [*delivery_ids, as_of]).fetchall()
        latest: dict[tuple[str, str], OutcomeSnapshot] = {}
        for r in rows:
            snap = OutcomeSnapshot(**dict(r))
            latest[(snap.delivery_id, snap.event)] = snap
        return latest

    def get_all_outcomes_for_deliveries(
        self, delivery_ids: list[str], as_of: str
    ) -> dict[str, list[OutcomeSnapshot]]:
        """Return latest snapshot per (delivery_id, event) grouped by delivery_id."""
        latest = self.get_latest_outcomes(delivery_ids, as_of)
        grouped: dict[str, list[OutcomeSnapshot]] = {did: [] for did in delivery_ids}
        for (_, _), snap in latest.items():
            grouped.setdefault(snap.delivery_id, []).append(snap)
        return grouped

    def get_latest_secondary(
        self, delivery_ids: list[str], metric: str, as_of: str
    ) -> dict[str, SecondarySnapshot]:
        if not delivery_ids:
            return {}
        placeholders = ",".join("?" for _ in delivery_ids)
        sql = (
            f"SELECT * FROM secondary_reports "
            f"WHERE delivery_id IN ({placeholders}) AND metric = ? AND reported_on <= ? "
            f"ORDER BY reported_on ASC, report_id ASC"
        )
        with self._connect(self.paths.secondary_reports_db) as conn:
            rows = conn.execute(sql, [*delivery_ids, metric, as_of]).fetchall()
        latest: dict[str, SecondarySnapshot] = {}
        for r in rows:
            snap = SecondarySnapshot(**dict(r))
            latest[snap.delivery_id] = snap
        return latest

    def get_active_ad_limits(
        self, scope_ids: list[str], as_of: str
    ) -> dict[tuple[str, str], AdLimit]:
        if not scope_ids:
            return {}
        placeholders = ",".join("?" for _ in scope_ids)
        sql = (
            f"SELECT * FROM ad_limits "
            f"WHERE scope_id IN ({placeholders}) "
            f"AND reported_on <= ? AND effective_on <= ? "
            f"ORDER BY effective_on ASC, reported_on ASC, limit_id ASC"
        )
        with self._connect(self.paths.ad_limits_db) as conn:
            rows = conn.execute(sql, [*scope_ids, as_of, as_of]).fetchall()
        active: dict[tuple[str, str], AdLimit] = {}
        for r in rows:
            lim = AdLimit(**dict(r))
            active[(lim.scope_id, lim.ad_id)] = lim
        return active

    def get_all_ads(self) -> list[AdRecord]:
        with self._connect(self.paths.ads_db) as conn:
            rows = conn.execute("SELECT * FROM ads ORDER BY ad_id").fetchall()
        return [AdRecord(**dict(r)) for r in rows]

    def get_deliveries_by_ids(self, delivery_ids: list[str], as_of: str) -> dict[str, DeliveryRow]:
        if not delivery_ids:
            return {}
        placeholders = ",".join("?" for _ in delivery_ids)
        sql = (
            f"SELECT * FROM delivery_report "
            f"WHERE delivery_id IN ({placeholders}) AND delivery_date <= ?"
        )
        with self._connect(self.paths.delivery_report_db) as conn:
            rows = conn.execute(sql, [*delivery_ids, as_of]).fetchall()
        return {r["delivery_id"]: DeliveryRow(**dict(r)) for r in rows}

    def get_scopes_by_ids(self, scope_ids: list[str]) -> dict[str, CaseScope]:
        if not scope_ids:
            return {}
        placeholders = ",".join("?" for _ in scope_ids)
        sql = f"SELECT * FROM case_scopes WHERE scope_id IN ({placeholders})"
        with self._connect(self.paths.case_scopes_db) as conn:
            rows = conn.execute(sql, scope_ids).fetchall()
        return {r["scope_id"]: CaseScope(**dict(r)) for r in rows}

    def get_ab_tests_for_deliveries(
        self, delivery_ids: list[str], as_of: str
    ) -> list[ABTestRow]:
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        sql = (
            f"SELECT DISTINCT comparison_id FROM ab_tests "
            f"WHERE delivery_id IN ({placeholders}) AND reported_on <= ?"
        )
        with self._connect(self.paths.ab_tests_db) as conn:
            cmp_ids = [r["comparison_id"] for r in conn.execute(sql, [*delivery_ids, as_of]).fetchall()]
            if not cmp_ids:
                return []
            cph = ",".join("?" for _ in cmp_ids)
            rows = conn.execute(
                f"SELECT * FROM ab_tests WHERE comparison_id IN ({cph}) AND reported_on <= ? "
                f"ORDER BY comparison_id, arm_id, delivery_id",
                [*cmp_ids, as_of],
            ).fetchall()
        return [ABTestRow(**dict(r)) for r in rows]

    def get_video_segment_rows(
        self, delivery_ids: list[str], as_of: str
    ) -> list[dict]:
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        sql = (
            f"SELECT * FROM video_segment_metrics "
            f"WHERE delivery_id IN ({placeholders}) AND reported_on <= ? "
            f"ORDER BY delivery_id, segment_start_ms, segment_report_id"
        )
        with self._connect(self.paths.video_segment_metrics_db) as conn:
            rows = conn.execute(sql, [*delivery_ids, as_of]).fetchall()
        return [dict(r) for r in rows]

    def get_peer_deliveries_for_campaign(
        self, campaign_id: str, as_of: str
    ) -> list[DeliveryRow]:
        ads = [a for a in self.get_ads_for_campaign(campaign_id).values() if a.ad_source == "peer"]
        if not ads:
            return []
        ad_ids = [a.ad_id for a in ads]
        placeholders = ",".join("?" for _ in ad_ids)
        sql = (
            f"SELECT * FROM delivery_report "
            f"WHERE ad_id IN ({placeholders}) AND delivery_date <= ? "
            f"ORDER BY delivery_id"
        )
        with self._connect(self.paths.delivery_report_db) as conn:
            rows = conn.execute(sql, [*ad_ids, as_of]).fetchall()
        return [DeliveryRow(**dict(r)) for r in rows]

    def get_all_secondary_for_deliveries(
        self, delivery_ids: list[str], as_of: str
    ) -> dict[str, SecondarySnapshot]:
        """Return latest secondary snapshot (any metric) per delivery_id."""
        if not delivery_ids:
            return {}
        placeholders = ",".join("?" for _ in delivery_ids)
        sql = (
            f"SELECT * FROM secondary_reports "
            f"WHERE delivery_id IN ({placeholders}) AND reported_on <= ? "
            f"ORDER BY reported_on ASC, report_id ASC"
        )
        with self._connect(self.paths.secondary_reports_db) as conn:
            rows = conn.execute(sql, [*delivery_ids, as_of]).fetchall()
        latest: dict[str, SecondarySnapshot] = {}
        for r in rows:
            snap = SecondarySnapshot(**dict(r))
            latest[snap.delivery_id] = snap
        return latest
