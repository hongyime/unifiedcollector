"""T14: restore-drill guardrails (checksum, target safety, disk, count compare)."""

import hashlib
import importlib.util
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "pg_restore_drill", ROOT / "scripts" / "pg_restore_drill.py"
)
drill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drill)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_verify_checksum_ok_mismatch_and_missing(tmp_path):
    dump = tmp_path / "x.dump"
    dump.write_bytes(b"payload")
    assert drill.verify_checksum(dump, {"sha256": _sha(b"payload")}) == (True, "ok")
    ok, detail = drill.verify_checksum(dump, {"sha256": _sha(b"other")})
    assert not ok and detail.startswith("checksum_mismatch")
    ok, detail = drill.verify_checksum(dump, {})
    assert not ok and detail == "missing_checksum"


def test_safe_target_rejects_prod_and_unprefixed():
    drill.assert_safe_target("uc_restore_drill_123", "unifiedcollector")
    with pytest.raises(ValueError):
        drill.assert_safe_target("unifiedcollector", "unifiedcollector")
    with pytest.raises(ValueError):
        drill.assert_safe_target("some_other_db", "unifiedcollector")


def test_disk_space_ok_uses_free_space(tmp_path, monkeypatch):
    dump = tmp_path / "x.dump"
    dump.write_bytes(b"x" * 100)
    real = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(
        drill.shutil, "disk_usage",
        lambda p: type("U", (), {"free": real.free})(),
    )
    assert drill.disk_space_ok(dump, 100) is True
    assert drill.disk_space_ok(dump, real.free + 1) is False


def test_compare_counts_exact_and_mismatch():
    assert drill.compare_counts({"a": 3, "b": 0}, {"a": 3, "b": 0}) == []
    assert drill.compare_counts({"a": 3}, {"a": 2}) == ["a: manifest=3 drill=2"]
    # Negative manifest values are pre-existing fingerprint failures: skip.
    assert drill.compare_counts({"a": -1}, {"a": 0}) == []


@pytest.mark.asyncio
async def test_run_drill_refuses_unsafe_target_without_dump(tmp_path, monkeypatch):
    monkeypatch.setenv("POSTGRES_DB", "unifiedcollector")
    args = type("A", (), {
        "dump": "", "backup_dir": str(tmp_path), "db_name": "unifiedcollector",
        "media_root": "", "media_sample_limit": 20, "keep_db": False,
    })()
    report = await drill.run_drill(args)
    assert report["status"] == "fail"
    assert report["reasons"][0].startswith("unsafe_target")


@pytest.mark.asyncio
async def test_run_drill_fails_loud_on_checksum_mismatch(tmp_path, monkeypatch):
    monkeypatch.setenv("POSTGRES_DB", "unifiedcollector")
    dump = tmp_path / "20261216T0000.dump"
    dump.write_bytes(b"corrupt")
    (tmp_path / "20261216T0000.manifest.json").write_text(
        '{"sha256": "deadbeef", "row_counts_after": {}}', encoding="utf-8"
    )
    args = type("A", (), {
        "dump": str(dump), "backup_dir": str(tmp_path), "db_name": "uc_restore_drill_test",
        "media_root": "", "media_sample_limit": 20, "keep_db": False,
    })()
    report = await drill.run_drill(args)
    assert report["status"] == "fail"
    assert any(r.startswith("checksum_mismatch") for r in report["reasons"])
    assert report["checksum_ok"] is False
