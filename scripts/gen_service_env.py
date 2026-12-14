#!/usr/bin/env python3
"""Sync per-service runtime env files from their tracked templates.

For every docker/env/<name>.env.example with a sibling <name>.env,
append any keys missing from the runtime file using the template's
default value. Existing values are NEVER overwritten or printed.
Empty template defaults are skipped (unset != empty for many pg/client libs).
Idempotent: a second run adds 0 keys.
"""
from pathlib import Path

ENV_DIR = Path(__file__).resolve().parent.parent / "docker" / "env"


def _keys(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        out[key.strip()] = val.strip()
    return out


def sync(env_dir: Path = ENV_DIR) -> dict[str, int]:
    added: dict[str, int] = {}
    for tpl in sorted(env_dir.glob("*.env.example")):
        runtime = tpl.with_name(tpl.name[: -len(".example")])
        if not runtime.exists():
            continue
        have = _keys(runtime)
        missing = [(k, v) for k, v in _keys(tpl).items() if k not in have and v != ""]
        if not missing:
            added[runtime.name] = 0
            continue
        with runtime.open("a", encoding="utf-8") as fh:
            fh.write("\n# --- synced from template by scripts/gen_service_env.py ---\n")
            for key, val in missing:
                fh.write(f"{key}={val}\n")
        added[runtime.name] = len(missing)
    return added


if __name__ == "__main__":
    for name, count in sync().items():
        print(f"{name}: +{count}")
