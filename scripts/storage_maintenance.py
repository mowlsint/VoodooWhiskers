#!/usr/bin/env python3
"""Daily bounded storage maintenance; no provider calls or history rewriting."""
import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import fetch_contacts as routes
import repo_storage_guard as guard

ROOT = Path(__file__).resolve().parents[1]
ACTIVE_TARGET = 180 * 1024 * 1024
REPOSITORY_TARGET = 400 * 1024 * 1024


def maintain():
    now = datetime.now(timezone.utc)
    before = guard.active_vessel_bytes(ROOT)
    # Do not recreate missing files or migrate identities during maintenance.
    # A corrupt source is a failure, not a reason to overwrite evidence.
    state_path = ROOT / routes.RUSSIAN_ROUTE_STATE_PATH
    event_path = ROOT / routes.RUSSIAN_PORTCALL_HISTORY_PATH
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("vessels"), dict):
            raise ValueError("Invalid route-state schema; refusing maintenance")
        bounded = routes.bound_russian_route_state(state, now)
        if bounded != state:
            routes.atomic_json_write(state_path, bounded)
    if event_path.exists():
        routes.append_russian_route_events([], now=now)
    print(json.dumps({"maintenance_active_bytes_before": before,
                      "maintenance_active_bytes_after": guard.active_vessel_bytes(ROOT)}))


def report():
    policy = json.loads((ROOT / "config/storage_policy.json").read_text())
    remote = guard.repository_size_bytes(os.environ.get("GITHUB_REPOSITORY", "mowlsint/VoodooWhiskers"))
    active = guard.active_vessel_bytes(ROOT)
    errors = guard.budget_errors(policy, remote, 0, active)
    status = "RED" if errors else "AMBER" if remote >= REPOSITORY_TARGET or active >= ACTIVE_TARGET else "GREEN"
    payload = {"status": status, "repository_bytes": remote,
               "active_vessel_bytes": active, "repository_target_bytes": REPOSITORY_TARGET,
               "active_target_bytes": ACTIVE_TARGET, "errors": errors,
               "largest_dynamic_files": sorted(
                   [{"path": p.relative_to(ROOT).as_posix(), "bytes": p.stat().st_size}
                    for folder in ("data", "public/data", "public/downloads")
                    for p in (ROOT / folder).rglob("*") if p.is_file()],
                   key=lambda row: (-row["bytes"], row["path"]))[:15]}
    print(json.dumps(payload, sort_keys=True))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("## VoodooWhiskers Storage Maintenance\n\n")
            handle.write(f"**{status}** — repository {remote / 2**20:.1f} MiB; active vessel products {active / 2**20:.1f} MiB.\n\n")
            for error in errors:
                handle.write(f"- {error}\n")
    if status != "GREEN":
        print(f"::warning::Storage status {status}; review target headroom")
    return int(bool(errors))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    if args.report_only:
        raise SystemExit(report())
    maintain()
