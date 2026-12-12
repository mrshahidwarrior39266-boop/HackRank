"""Validate output.csv and stage clean submission archives per SUBMISSION.md."""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
import zipfile
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from orchestrate.config import REPO_ROOT, DatasetPaths

EXCLUDE_DIRS = {
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "venv",
    ".cache",
    ".git",
    "submission-stage",
}
EXCLUDE_FILES = {
    ".env",
    "sample_output_run.csv",
}
EXCLUDE_SUFFIXES = {".pyc", ".pyo"}


def validate_output_csv(
    csv_path: Path = REPO_ROOT / "output.csv",
    requests_csv: Path | None = None,
) -> tuple[bool, list[str]]:
    """Verify exact header, row count, case_id coverage, LF line endings, and JSON cells."""
    errors: list[str] = []
    if not csv_path.exists():
        return False, [f"Missing output CSV at {csv_path}"]

    raw = csv_path.read_bytes()
    if b"\r\n" in raw:
        errors.append("output.csv contains CRLF line endings; expected LF.")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return False, [f"output.csv is not valid UTF-8: {exc}"]

    paths = DatasetPaths()
    req_path = requests_csv or paths.marketing_requests_csv
    expected_header = (paths.dataset_dir / "output.csv").read_text(encoding="utf-8").strip().split(",")

    with req_path.open("r", encoding="utf-8", newline="") as f:
        expected_ids = [r["case_id"] for r in csv.DictReader(f)]

    lines = text.splitlines()
    if not lines:
        return False, ["output.csv is empty."]

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != expected_header:
            errors.append(f"Header mismatch: {reader.fieldnames} != {expected_header}")
        rows = list(reader)

    if len(rows) != len(expected_ids):
        errors.append(f"Row count mismatch: {len(rows)} != {len(expected_ids)}")

    got_ids = [r["case_id"] for r in rows]
    if set(got_ids) != set(expected_ids):
        errors.append("case_id coverage mismatch against marketing_requests.csv.")

    json_cols = [
        "allocations_json",
        "decision_metrics_json",
        "creative_recommendations_json",
        "comparisons_json",
        "evidence_refs_json",
    ]
    for r in rows:
        for col in json_cols:
            cell = r.get(col, "")
            if "\n" in cell or "\r" in cell:
                errors.append(f"{r.get('case_id')} {col} contains newline.")
                break
            try:
                parsed = json.loads(cell)
                if not isinstance(parsed, list):
                    errors.append(f"{r.get('case_id')} {col} is not a JSON array.")
                    break
            except json.JSONDecodeError as exc:
                errors.append(f"{r.get('case_id')} {col} invalid JSON: {exc}")
                break

    return not errors, errors


def build_code_zip(
    source_code_dir: Path = CODE_DIR,
    dest_zip: Path = REPO_ROOT / "code.zip",
    stage_dir: Path = REPO_ROOT / "submission-stage",
) -> Path:
    """Stage clean code/ tree and package code.zip with integrity verification."""
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    if dest_zip.exists():
        dest_zip.unlink()

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            p = Path(directory) / name
            if name in EXCLUDE_DIRS or name in EXCLUDE_FILES or (name.startswith(".env.") and name != ".env.example"):
                ignored.add(name)
            elif p.is_file() and p.suffix in EXCLUDE_SUFFIXES:
                ignored.add(name)
        return ignored

    shutil.copytree(source_code_dir, stage_dir, ignore=_ignore)

    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(stage_dir.rglob("*")):
            if file_path.is_file():
                arcname = file_path.relative_to(stage_dir).as_posix()
                zf.write(file_path, arcname)

    with zipfile.ZipFile(dest_zip, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"Corrupt ZIP entry in {dest_zip}: {bad}")

    shutil.rmtree(stage_dir, ignore_errors=True)
    return dest_zip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate output.csv and build clean code.zip.")
    parser.add_argument("--skip-zip", action="store_true", help="Only validate output.csv.")
    args = parser.parse_args(argv)

    ok, errs = validate_output_csv()
    if not ok:
        print("output.csv validation FAILED:")
        for e in errs:
            print(" -", e)
        return 1
    print("output.csv validation PASSED (500 rows, UTF-8/LF, valid schema).")

    if not args.skip_zip:
        zpath = build_code_zip()
        print(f"Built verified {zpath}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
