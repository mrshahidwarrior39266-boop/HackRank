"""Paths and configuration constants for dataset access."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = CODE_DIR.parent
DEFAULT_DATASET_DIR = REPO_ROOT / "dataset"


@dataclass(frozen=True)
class DatasetPaths:
    """Resolved paths to all participant kickoff dataset files."""

    dataset_dir: Path = DEFAULT_DATASET_DIR

    @property
    def marketing_requests_csv(self) -> Path:
        return self.dataset_dir / "marketing_requests.csv"

    @property
    def sample_marketing_requests_csv(self) -> Path:
        return self.dataset_dir / "sample_marketing_requests.csv"

    @property
    def sample_output_csv(self) -> Path:
        return self.dataset_dir / "sample_output.csv"

    @property
    def campaign_briefs_dir(self) -> Path:
        return self.dataset_dir / "campaign_briefs"

    @property
    def media_dir(self) -> Path:
        return self.dataset_dir / "media"

    @property
    def case_scopes_db(self) -> Path:
        return self.dataset_dir / "case_scopes.sqlite"

    @property
    def ad_limits_db(self) -> Path:
        return self.dataset_dir / "ad_limits.sqlite"

    @property
    def ads_db(self) -> Path:
        return self.dataset_dir / "ads.sqlite"

    @property
    def delivery_report_db(self) -> Path:
        return self.dataset_dir / "delivery_report.sqlite"

    @property
    def outcome_reports_db(self) -> Path:
        return self.dataset_dir / "outcome_reports.sqlite"

    @property
    def secondary_reports_db(self) -> Path:
        return self.dataset_dir / "secondary_reports.sqlite"

    @property
    def ab_tests_db(self) -> Path:
        return self.dataset_dir / "ab_tests.sqlite"

    @property
    def video_segment_metrics_db(self) -> Path:
        return self.dataset_dir / "video_segment_metrics.sqlite"
