"""Phase 5 tests for .env loading, batched LLM mode, output.csv validator, and code.zip staging."""

from __future__ import annotations

import json
import os
import sys
import zipfile
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

import main as cli_main
import package_submission as pkg
from orchestrate.agent import run_cases_batch
from orchestrate.config import DatasetPaths
from orchestrate.db import DatasetRepository
from orchestrate.llm_client import CachedLLMClient, LLMResult, load_dotenv_files
from orchestrate.media_index import build_media_index


def test_dotenv_loader_reads_env_file(tmp_path: Path, monkeypatch) -> None:
    fake_repo = tmp_path / "repo"
    fake_code = fake_repo / "code"
    fake_code.mkdir(parents=True)
    (fake_repo / ".env").write_text("TEST_ORCHESTRATE_KEY='secret123'\n# comment\n", encoding="utf-8")

    monkeypatch.delenv("TEST_ORCHESTRATE_KEY", raising=False)
    monkeypatch.setattr("orchestrate.llm_client.REPO_ROOT", fake_repo)
    monkeypatch.setattr("orchestrate.llm_client.CODE_DIR", fake_code)

    load_dotenv_files()
    assert os.environ.get("TEST_ORCHESTRATE_KEY") == "secret123"


def test_batched_live_llm_mode_with_mock(tmp_path: Path) -> None:
    repo = DatasetRepository()
    samples = repo.load_requests(sample=True)[:3]
    media_idx = build_media_index(repo=repo, cache_path=tmp_path / "m.json", enrich_with_llm=False)

    class MockLLM(CachedLLMClient):
        def __init__(self) -> None:
            super().__init__(provider="deterministic", cache_db=tmp_path / "cache.sqlite")
            self.provider = "gemini"
            self.model = "gemini-2.5-flash"
            self.api_key = "fake-key"
            self.calls = 0

        @property
        def is_live_llm(self) -> bool:
            return True

        def generate_json(self, system_prompt: str, user_prompt: str, max_retries: int = 5) -> LLMResult:
            self.calls += 1
            payload = {
                r.case_id: {
                    "creative_recommendations": [],
                    "comparisons": [],
                    "extra_evidence_notes": [],
                    "rationale": f"Verified batch rationale for {r.case_id}.",
                }
                for r in samples
            }
            self.ledger.record("gemini", "gemini-2.5-flash", 500, 150, cached=False)
            return LLMResult("gemini", "gemini-2.5-flash", json.dumps(payload), 500, 150)

    mock = MockLLM()
    mock.ledger.requests_count = 3
    rows = run_cases_batch(
        requests=samples,
        repo=repo,
        media_index=media_idx,
        llm=mock,
        batch_size=3,
        traces_dir=tmp_path / "traces",
    )
    assert mock.calls == 1
    assert len(rows) == 3
    assert rows[0].rationale == f"Verified batch rationale for {samples[0].case_id}."


def test_output_validator_and_clean_zip_staging(tmp_path: Path) -> None:
    # Generate valid 37-row sample CSV and validate against sample_marketing_requests.csv
    sample_csv = tmp_path / "out.csv"
    assert (
        cli_main.main(
            [
                "--sample",
                "--provider",
                "deterministic",
                "--output",
                str(sample_csv),
                "--traces-dir",
                str(tmp_path / "traces"),
                "--usage-ledger",
                str(tmp_path / "ledger.json"),
            ]
        )
        == 0
    )
    ok, errs = pkg.validate_output_csv(
        csv_path=sample_csv,
        requests_csv=DatasetPaths().sample_marketing_requests_csv,
    )
    assert ok, errs

    # Stage a mock code directory containing .env and .cache/ and verify exclusion
    mock_code = tmp_path / "code"
    (mock_code / ".cache").mkdir(parents=True)
    (mock_code / ".cache" / "secret.json").write_text("{}", encoding="utf-8")
    (mock_code / ".env").write_text("GEMINI_API_KEY=leak", encoding="utf-8")
    (mock_code / "main.py").write_text("print('ok')", encoding="utf-8")
    (mock_code / "evaluation").mkdir()
    (mock_code / "evaluation" / "evaluation.md").write_text("# eval", encoding="utf-8")

    dest_zip = tmp_path / "code.zip"
    pkg.build_code_zip(source_code_dir=mock_code, dest_zip=dest_zip, stage_dir=tmp_path / "stage")
    with zipfile.ZipFile(dest_zip, "r") as zf:
        names = set(zf.namelist())
    assert "main.py" in names
    assert "evaluation/evaluation.md" in names
    assert ".env" not in names
    assert ".cache/secret.json" not in names
