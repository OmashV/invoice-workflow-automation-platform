import json
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from scripts.fixture_data import CATEGORY_COUNTS, EXTENSION_COUNTS, cents, line_amounts
from scripts.generate_fixtures import generate_fixtures
from scripts.verify_fixtures import compare_fixtures, verify_fixtures


@pytest.fixture(scope="module")
def generated_dataset(tmp_path_factory):
    root = tmp_path_factory.mktemp("invoice-fixtures")
    generate_fixtures(root)
    return root


def test_generate_and_verify_dataset(generated_dataset):
    summary = verify_fixtures(generated_dataset)
    assert summary["file_count"] == 50
    assert summary["unique_sha256_count"] == 46
    assert summary["by_category"] == CATEGORY_COUNTS
    assert summary["by_extension"] == EXTENSION_COUNTS
    assert summary["by_expected_validation_outcome"] == {"valid": 39, "duplicate": 7, "invalid": 4}


def test_generation_is_reproducible(generated_dataset, tmp_path):
    generate_fixtures(tmp_path)
    compare_fixtures(generated_dataset, tmp_path)


def test_verifier_command_returns_nonzero_for_wrong_hash(generated_dataset, tmp_path):
    tampered = tmp_path / "tampered"
    shutil.copytree(generated_dataset, tampered)
    rows = (tampered / "ground_truth.jsonl").read_text(encoding="utf-8").splitlines()
    record = json.loads(rows[0])
    file = tampered / record["relative_filename"]
    with file.open("ab") as stream:
        stream.write(b"changed")
    command = [sys.executable, "-m", "scripts.verify_fixtures", "--input-dir", str(tampered)]
    result = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
    assert result.returncode == 1
    assert "file hash mismatch" in result.stderr


def test_verifier_rejects_duplicate_split_leakage(generated_dataset, tmp_path):
    tampered = tmp_path / "tampered"
    shutil.copytree(generated_dataset, tampered)
    manifest = tampered / "ground_truth.jsonl"
    rows = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()]
    duplicate = next(row for row in rows if row["source_fixture_id"] is not None)
    duplicate["dataset_split"] = "development" if duplicate["dataset_split"] == "evaluation" else "evaluation"
    manifest.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate group crosses splits"):
        verify_fixtures(tampered)


@pytest.mark.parametrize(
    ("value", "expected"), [("1.004", "1.00"), ("1.005", "1.01"), ("-1.005", "-1.01")],
)
def test_cents_rounds_half_up(value, expected):
    assert cents(Decimal(value)) == Decimal(expected)


def test_line_tax_is_computed_on_the_rounded_net():
    net, tax = line_amounts(Decimal("0.5"), Decimal("0.09"), Decimal("0.10"))
    assert (net, tax) == (Decimal("0.05"), Decimal("0.01"))
