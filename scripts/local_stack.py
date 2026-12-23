#!/usr/bin/env python3
"""Local-only KDO development stack helper.

Subcommands
-----------
check          Prove the current environment is local-only (isolation guard).
wait-db        Block until the local PostgreSQL is accepting connections.
bootstrap-db   Apply the Supabase-compatibility bootstrap to the local DB.
               ``--profile full`` also attempts every migration and reports the
               first failure honestly (the from-zero chain is not contiguous).
rest-smoke     Prove the local Supabase-compatible REST plane is reachable and
               a real round-trip works (PostgREST via the rest-v1 shim).

Every subcommand refuses a non-local environment via
``services.local_environment_guard``. Nothing here connects to a remote host.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services import local_environment_guard as guard  # noqa: E402

COMPAT_SQL = ROOT / "deploy" / "local" / "bootstrap_supabase_compat.sql"
MIGRATIONS = sorted((ROOT / "migrations").glob("*.sql"))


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
                    "  note: the from-zero chain is not contiguous; the repo's "
                    "own postgres tests apply targeted subsets to a fresh DB. "
                    "Use --profile compat and run those tests instead."
                )
                return 3
        print(f"full chain: OK ({applied} files)")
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
    boot.add_argument("--profile", choices=("compat", "full"), default="compat")
    sub.add_parser("rest-smoke")
    args = parser.parse_args(argv)

    if args.command == "check":
        return cmd_check()
    if args.command == "wait-db":
        return cmd_wait_db(args.timeout)
    if args.command == "bootstrap-db":
        return cmd_bootstrap_db(args.profile)
    if args.command == "rest-smoke":
        return cmd_rest_smoke()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
