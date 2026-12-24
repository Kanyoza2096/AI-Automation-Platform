#!/usr/bin/env python3
"""Local-only KDO development stack helper.

Subcommands
-----------
check          Prove the current environment is local-only (isolation guard).
wait-db        Block until the local PostgreSQL is accepting connections.
bootstrap-db   Apply the Supabase-compatibility bootstrap to the local DB.
               ``--profile director`` additionally applies a curated, ordered
               subset of migrations that produces the core Director / outbox /
               colony tables (safe local-only; no history rewriting).
               ``--profile full`` attempts every migration and reports the first
               failure honestly (the from-zero chain is not contiguous).
readiness      Report the precise local profile: which core tables exist, which
               scenarios are supported, and which services are unavailable.
egress-check   Prove the host has no outbound egress to provider endpoints.
rest-smoke     Prove the local Supabase-compatible REST plane is reachable and
               a real round-trip works (PostgREST via the rest-v1 shim).

Every subcommand refuses a non-local environment via
``services.local_environment_guard``. Nothing here connects to a remote host.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services import local_environment_guard as guard  # noqa: E402

COMPAT_SQL = ROOT / "deploy" / "local" / "bootstrap_supabase_compat.sql"
MIGRATIONS = sorted((ROOT / "migrations").glob("*.sql"))

# Curated, order-sensitive subset that applies cleanly from zero on top of the
# compatibility bootstrap and yields the core Director / outbox / colony tables.
# This is NOT the production chain (that is not contiguous from zero: migration
# 022 assumes a reshaped production table). It is an explicit local profile.
DIRECTOR_PROFILE = (
    "017_publish_outbox",
    "019_missing_core_tables",
    "153_director_mission_admissions",
    "154_director_strategic_plans",
    "163_u2_director_strategic_plans",
    "166_u2_platform_state_snapshots",
    "175_director_mission_admission_scope_contract",
    "176_director_mission_runtime_and_event_journal",
    "212_director_scheduled_mission_request_inbox",
    "213_director_scheduled_mission_proposals",
    "214_director_workspace_admission_policy",
    "215_director_workspace_mission_admission_contract",
    "216_director_atomic_workspace_mission_admission",
    "228_director_manual_content_admission_policy",
    "234_director_bounded_swarm_colony",
    "235_director_admission_task_inputs_preview",
    "236_director_colony_integrity_fencing",
    "237_director_colony_artifact_provenance_fencing",
    "238_director_colony_expired_release_fencing",
    "239_director_colony_release_linearization",
    "240_director_ooda_durable_learning",
    "242_director_skill_ecosystem",
)

REQUIRED_LOCAL_TABLES = (
    "publish_outbox",
    "director_missions",
    "director_tasks",
    "director_mission_events",
    "director_mission_admissions",
    "director_strategic_plans",
    "director_scheduled_mission_requests",
    "director_scheduled_mission_proposals",
    "director_workspace_admission_policies",
    "director_colony_blackboard",
    "director_colony_signals",
    "director_colony_claims",
    "platform_state_snapshots",
)

UNAVAILABLE_LOCAL_SERVICES = (
    "external model providers (no gateway; adapters report dependency_unavailable)",
    "KDO Command Center (separate repository, not vendored)",
    "KCPG Gateway (separate repository, not vendored)",
)


def _connect_parts() -> dict:
    dsn = os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DB_URL")
    parts = guard.local_database_target(dsn)
    if parts is None:
        raise SystemExit(
            "refusing: DATABASE_URL is missing or not a local disposable database"
        )
    return parts


def cmd_check() -> int:
    report = guard.enforce(os.environ)
    print("isolation: OK")
    for item in report.checked:
        print(f"  checked: {item}")
    return 0


def cmd_wait_db(timeout: float) -> int:
    import psycopg

    parts = _connect_parts()
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            with psycopg.connect(**{**parts, 'connect_timeout': 3}) as conn:
                conn.execute("SELECT 1")
            print(f"db: ready ({parts['host']}:{parts.get('port', 5432)}/{parts['dbname']})")
            return 0
        except Exception as exc:  # noqa: BLE001 - retry until timeout
            last = exc
            time.sleep(1.5)
    raise SystemExit(f"db: not ready after {timeout}s: {last}")


def _apply_file(conn, path: Path) -> None:
    conn.execute(path.read_text(encoding="utf-8"), prepare=False)


def _present_tables(conn, names) -> tuple[set[str], set[str]]:
    rows = conn.execute(
        "SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'r'"
    ).fetchall()
    present = {row[0] for row in rows}
    wanted = set(names)
    return present & wanted, wanted - present


def _readiness_report(conn) -> dict:
    present, missing = _present_tables(conn, REQUIRED_LOCAL_TABLES)
    return {
        "local_profile": "director-subset",
        "profile_ready": not missing,
        "tables": {"present": sorted(present), "missing": sorted(missing)},
        "supported_scenarios": [
            "director admission (scheduled and manual)",
            "director mission runtime tables",
            "bounded colony claims and coordination tables",
            "governed publish handoff binding",
            "non-delivering local publish sink",
        ],
        "unavailable_services": list(UNAVAILABLE_LOCAL_SERVICES),
        # Never fabricate readiness: the app's /health/ready stays 503 because it
        # also needs model gateways and tables outside this local profile.
        "app_ready_endpoint_expected": (
            "503 by design; requires external model gateways and tables outside "
            "the director-subset profile. /health/live is 200."
        ),
    }


def cmd_bootstrap_db(profile: str) -> int:
    import psycopg

    parts = _connect_parts()
    with psycopg.connect(autocommit=True, **parts) as conn:
        print(f"applying compatibility bootstrap -> {parts['dbname']}")
        _apply_file(conn, COMPAT_SQL)
        conn.execute("NOTIFY pgrst, 'reload schema'")
        print("compatibility bootstrap: OK")
        if profile == "compat":
            return 0

        if profile == "director":
            by_name = {path.stem: path for path in MIGRATIONS}
            applied = 0
            for stem in DIRECTOR_PROFILE:
                migration = by_name.get(stem)
                if migration is None:
                    print(f"director profile: MISSING migration file {stem}.sql")
                    return 3
                try:
                    with psycopg.connect(autocommit=False, **parts) as tx:
                        _apply_file(tx, migration)
                        tx.commit()
                    applied += 1
                except Exception as exc:  # noqa: BLE001 - report and stop
                    first = str(exc).strip().splitlines()[0]
                    print(f"director profile: STOPPED at {migration.name} after {applied}")
                    print(f"  reason: {first}")
                    return 3
            with psycopg.connect(autocommit=True, **parts) as verify:
                verify.execute("NOTIFY pgrst, 'reload schema'")
                report = _readiness_report(verify)
            print(f"director profile: applied {applied} migrations")
            print(json.dumps(report, indent=2))
            return 0 if report["profile_ready"] else 4

        print(f"attempting full migration chain ({len(MIGRATIONS)} files)")
        applied = 0
        for migration in MIGRATIONS:
            try:
                # Each migration runs in its own transaction so a failure is
                # isolated and reported at the exact file.
                with psycopg.connect(autocommit=False, **parts) as tx:
                    _apply_file(tx, migration)
                    tx.commit()
                applied += 1
            except Exception as exc:  # noqa: BLE001 - report and stop
                first = str(exc).strip().splitlines()[0]
                print(
                    f"full chain: STOPPED at {migration.name} after {applied} applied"
                )
                print(f"  reason: {first}")
                print(
                    "  note: the from-zero chain is not contiguous (022 assumes a "
                    "reshaped production table). Use --profile director for the "
                    "documented local subset, or --profile compat plus targeted tests."
                )
                return 3
        print(f"full chain: OK ({applied} files)")
    return 0


def cmd_readiness() -> int:
    import psycopg

    parts = _connect_parts()
    with psycopg.connect(**{**parts, "connect_timeout": 5}) as conn:
        report = _readiness_report(conn)
    print(json.dumps(report, indent=2))
    return 0 if report["profile_ready"] else 4


def cmd_egress_check() -> int:
    """Prove there is no outbound egress to provider endpoints."""
    guard.enforce(os.environ)
    targets = ("api.openai.com", "api.anthropic.com", "graph.facebook.com", "api.linkedin.com")
    reachable: list[str] = []
    for host in targets:
        try:
            with socket.create_connection((host, 443), timeout=4):
                reachable.append(host)
        except OSError:
            pass
    if reachable:
        print(f"egress-check: FAIL, external egress reachable -> {reachable}")
        return 5
    print(f"egress-check: OK (no egress to {', '.join(targets)})")
    return 0


def cmd_rest_smoke() -> int:
    """Round-trip a row through the local PostgREST shim via the app's client."""
    import psycopg
    import httpx

    parts = _connect_parts()
    base = guard.local_supabase_url(os.environ.get("SUPABASE_URL"))
    if base is None:
        raise SystemExit("refusing: SUPABASE_URL is missing or not a local emulation")

    # Create a throwaway probe table directly, then read it back through the
    # Supabase-compatible REST plane the application actually uses.
    with psycopg.connect(autocommit=True, **parts) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS public.kdo_local_probe "
            "(id serial primary key, note text not null)"
        )
        conn.execute("TRUNCATE public.kdo_local_probe")
        conn.execute("INSERT INTO public.kdo_local_probe (note) VALUES ('hello-local')")
        # PostgREST caches the schema; announce the new table so the shim sees it.
        conn.execute("NOTIFY pgrst, 'reload schema'")

    import time as _time

    url = f"{base.rstrip('/')}/rest/v1/kdo_local_probe?select=note"
    deadline = _time.time() + 10
    rows = None
    resp = None
    while _time.time() < deadline:
        resp = httpx.get(url, timeout=10)
        if resp.status_code == 200:
            rows = resp.json()
            break
        _time.sleep(0.5)
    if resp is None or resp.status_code != 200:
        raise SystemExit(f"rest-smoke: FAIL {getattr(resp, 'status_code', 'no-response')}")
    if not rows or rows[0].get("note") != "hello-local":
        raise SystemExit(f"rest-smoke: FAIL unexpected body {rows!r}")
    print(f"rest-smoke: OK ({len(rows)} row via {url})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    wait = sub.add_parser("wait-db")
    wait.add_argument("--timeout", type=float, default=60.0)
    boot = sub.add_parser("bootstrap-db")
    boot.add_argument(
        "--profile", choices=("compat", "director", "full"), default="compat"
    )
    sub.add_parser("readiness")
    sub.add_parser("egress-check")
    sub.add_parser("rest-smoke")
    args = parser.parse_args(argv)

    if args.command == "check":
        return cmd_check()
    if args.command == "wait-db":
        return cmd_wait_db(args.timeout)
    if args.command == "bootstrap-db":
        return cmd_bootstrap_db(args.profile)
    if args.command == "readiness":
        return cmd_readiness()
    if args.command == "egress-check":
        return cmd_egress_check()
    if args.command == "rest-smoke":
        return cmd_rest_smoke()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
