"""T15: read-only media-vault integrity sweep on a seeded fixture tree."""

import hashlib
from pathlib import Path

from src.core.vault_sweep import sweep_rows


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tree_hash(root: Path) -> dict:
    return {
        p.relative_to(root).as_posix(): _sha(p.read_bytes())
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def _fixture(tmp_path: Path):
    vault = tmp_path / "vault"
    (vault / "sub").mkdir(parents=True)
    files = {
        "good.jpg": b"good-bytes",
        "badhash.jpg": b"real-bytes",
        "badsize.jpg": b"size-me",
        "zero.jpg": b"",
        "sub/nested.jpg": b"nested",
    }
    for name, data in files.items():
        (vault / name).write_bytes(data)
    (vault / "orphan.txt").write_bytes(b"unreferenced")
    (vault / "sub" / "orphan2.bin").write_bytes(b"also unreferenced")

    rows = [
        {"id": "good", "file_path": "good.jpg", "file_size": 10, "sha256": _sha(b"good-bytes")},
        {"id": "nested", "file_path": "/vault/sub/nested.jpg", "file_size": 6,
         "sha256": _sha(b"nested")},
        {"id": "badhash", "file_path": "badhash.jpg", "file_size": 10,
         "sha256": _sha(b"different")},
        {"id": "badsize", "file_path": "badsize.jpg", "file_size": 999,
         "sha256": _sha(b"size-me")},
        {"id": "zero", "file_path": "zero.jpg", "file_size": 0, "sha256": _sha(b"")},
        {"id": "missing", "file_path": "gone.jpg", "file_size": 3, "sha256": _sha(b"abc")},
        {"id": "nopath", "file_path": "", "file_size": None, "sha256": None},
    ]
    return vault, rows


def test_sweep_reports_exact_ids_and_modifies_nothing(tmp_path):
    vault, rows = _fixture(tmp_path)
    before = _tree_hash(vault)

    report = sweep_rows(rows, vault)

    assert report["rows_scanned"] == 7
    assert report["ok"] == 2
    assert report["missing_ids"] == ["missing"]
    assert report["no_path_ids"] == ["nopath"]
    assert report["zero_byte_ids"] == ["zero"]
    assert sorted(report["corrupt_ids"]) == ["badhash", "badsize", "zero"]
    assert report["orphans"] == ["orphan.txt", "sub/orphan2.bin"]
    assert report["orphan_truncated"] is False
    assert _tree_hash(vault) == before


def test_sweep_hash_limit_leaves_rest_unverified_not_corrupt(tmp_path):
    vault, rows = _fixture(tmp_path)
    report = sweep_rows(rows, vault, hash_limit=1)
    # Only the first hashable row (good) is hashed; badhash/badsize sizing
    # still classify by size/stat without hashing.
    assert report["hashed"] == 1
    assert report["unverified_hash"] >= 1
    assert "badhash" not in report["corrupt_ids"]


def test_sweep_orphan_walk_truncates_at_cap(tmp_path):
    vault, rows = _fixture(tmp_path)
    report = sweep_rows(rows, vault, max_scan_files=2)
    assert report["orphan_truncated"] is True
    assert report["files_scanned"] == 3
