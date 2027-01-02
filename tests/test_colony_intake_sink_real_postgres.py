"""ColonyMissionRpcSink driven through a real RPC against real PostgreSQL.

The unit tests use a recording fake; this file does not. It wires the sink to a
psycopg-backed RPC that calls ``public.stage_colony_mission`` against a
disposable database migrated with the genuine director mission chain, so the
adapter path, the service, the SQL function and its triggers all execute
together.

Opt-in: ``KDO_COLONY_REAL_DSN``; the database name must contain "test".
Concurrency uses one connection per task (asyncio.to_thread), so the claim is
about independent sessions, not one shared transaction.

Restart: ``test_process_restart_*`` starts a **separate Python interpreter** to
admit, then another to retry. That is a real process restart of the admitting
process - not a simulated one - though the database stays up.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")

from services.director.orchestration.mission_intake import (  # noqa: E402
    INTAKE_CONTRACT_VERSION,
    ColonyMissionRpcSink,
    MissionIntakeService,
)

WS = "ws-real"
CATALOGUE = ("content_engine", "quality_gate")


def dsn() -> str:
    value = os.environ.get("KDO_COLONY_REAL_DSN", "").strip()
    if not value:
        pytest.skip("KDO_COLONY_REAL_DSN not set; disposable PostgreSQL required")
    if "test" not in value.rsplit("/", 1)[-1]:
        pytest.skip("refusing to run: database name must contain 'test'")
    return value


def psycopg_rpc(connection_dsn: str, *, fail_with: str | None = None):
    """An RPC that really calls the SQL function, one connection per call."""

    async def rpc(name: str, params: dict):
        if fail_with:
            raise psycopg.OperationalError(fail_with)

        def call():
            with psycopg.connect(connection_dsn, autocommit=True) as conn:
                cur = conn.execute(
                    f"SELECT public.{name}(%s, %s, %s, %s, %s::jsonb, %s, %s)",
                    (
                        params["p_workspace_id"],
                        params["p_idempotency_key"],
                        params["p_mission_id"],
                        params["p_request_fingerprint"],
                        __import__("json").dumps(params["p_tasks"]),
                        params["p_origin_engine"],
                        params["p_contract_version"],
                    ),
                )
                return cur.fetchone()[0]

        return await asyncio.to_thread(call)

    return rpc


def service(connection_dsn: str, **kwargs):
    return MissionIntakeService(
        sink=ColonyMissionRpcSink(psycopg_rpc(connection_dsn, **kwargs)),
        capability_catalogue=CATALOGUE,
    )


def payload(key: str, **overrides):
    base = {
        "contract_version": INTAKE_CONTRACT_VERSION,
        "idempotency_key": key,
        "objective": "Real-schema admission",
        "expected_outcome": "One durable mission",
        "requested_capabilities": ["content_engine", "quality_gate"],
        "priority": "normal",
        "authorization_ref": "approval:brand-1:slot-1",
    }
    base.update(overrides)
    return base


def mission_rows(connection_dsn: str, mission_id: str):
    with psycopg.connect(connection_dsn, autocommit=True) as conn:
        return conn.execute(
            "SELECT plan_id, version, status FROM public.director_missions WHERE mission_id = %s",
            (mission_id,),
        ).fetchall()


def key() -> str:
    return f"real-{uuid.uuid4().hex[:12]}"


# --- the adapter path, end to end ----------------------------------------


def test_the_sink_admits_through_the_real_function():
    connection = dsn()
    k = key()

    async def go():
        return await service(connection).submit(
            payload(k), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is True
    rows = mission_rows(connection, receipt.mission_id)
    assert len(rows) == 1
    plan_id, version, status = rows[0]
    assert plan_id is None
    assert version == 0
    assert status == "admitted"
    # admission still grants nothing
    assert receipt.to_operator_view()["grants_publish_authority"] is False


def test_a_retry_through_the_sink_is_idempotent():
    connection = dsn()
    k = key()

    async def go():
        svc = service(connection)
        first = await svc.submit(payload(k), trusted_producer_id="scheduler", trusted_workspace_id=WS)
        second = await svc.submit(payload(k), trusted_producer_id="scheduler", trusted_workspace_id=WS)
        return first, second

    first, second = asyncio.run(go())

    assert first.duplicate is False
    assert second.duplicate is True
    assert first.mission_id == second.mission_id
    assert len(mission_rows(connection, first.mission_id)) == 1


def test_conflicting_key_reuse_is_refused_through_the_sink():
    connection = dsn()
    k = key()

    async def go():
        svc = service(connection)
        await svc.submit(payload(k), trusted_producer_id="scheduler", trusted_workspace_id=WS)
        return await svc.submit(
            payload(k, objective="Different work"), trusted_producer_id="scheduler",
            trusted_workspace_id=WS,
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is False
    # refused either by the in-process guard or by the database, never accepted
    assert (
        "admission_refused_by_store" in receipt.reason_codes
        or "idempotency_key_reused_with_different_request" in receipt.reason_codes
    )


def test_a_database_error_is_not_reported_as_success():
    connection = dsn()

    async def go():
        return await service(connection, fail_with="connection failed").submit(
            payload(key()), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    with pytest.raises(psycopg.OperationalError):
        asyncio.run(go())


def test_concurrent_same_key_submissions_through_the_sink_admit_once():
    """Six independent sessions, one key, through the adapter path."""
    connection = dsn()
    k = key()
    svc = service(connection)

    async def go():
        return await asyncio.gather(
            *[
                svc.submit(payload(k), trusted_producer_id="scheduler", trusted_workspace_id=WS)
                for _ in range(6)
            ]
        )

    receipts = asyncio.run(go())

    assert all(receipt.accepted for receipt in receipts)
    mission_ids = {receipt.mission_id for receipt in receipts}
    assert len(mission_ids) == 1
    with psycopg.connect(connection, autocommit=True) as conn:
        count = conn.execute(
            "SELECT count(*) FROM public.director_missions WHERE mission_id = %s",
            (mission_ids.pop(),),
        ).fetchone()[0]
    assert count == 1


def test_concurrent_distinct_keys_through_the_sink_all_admit():
    connection = dsn()
    svc = service(connection)
    keys = [key() for _ in range(5)]

    async def go():
        return await asyncio.gather(
            *[
                svc.submit(payload(k), trusted_producer_id="scheduler", trusted_workspace_id=WS)
                for k in keys
            ]
        )

    receipts = asyncio.run(go())

    assert len({receipt.mission_id for receipt in receipts}) == 5


# --- a real process restart ----------------------------------------------

ADMIT_SCRIPT = """
import asyncio, os, sys
sys.path.insert(0, os.getcwd())
from services.director.orchestration.mission_intake import (
    INTAKE_CONTRACT_VERSION, ColonyMissionRpcSink, MissionIntakeService)

async def main():
    dsn, key = sys.argv[1], sys.argv[2]
    def call(name, params):
        import psycopg, json
        with psycopg.connect(dsn, autocommit=True) as conn:
            cur = conn.execute(
                "SELECT public.%s(%%s,%%s,%%s,%%s,%%s::jsonb,%%s,%%s)" % name,
                (params["p_workspace_id"], params["p_idempotency_key"],
                 params["p_mission_id"], params["p_request_fingerprint"],
                 json.dumps(params["p_tasks"]), params["p_origin_engine"],
                 params["p_contract_version"]))
            return cur.fetchone()[0]
    async def rpc(name, params):
        return await asyncio.to_thread(call, name, params)
    svc = MissionIntakeService(sink=ColonyMissionRpcSink(rpc),
                               capability_catalogue=("content_engine",))
    receipt = await svc.submit(
        {"contract_version": INTAKE_CONTRACT_VERSION, "idempotency_key": key,
         "objective": "restart probe", "expected_outcome": "one mission",
         "requested_capabilities": ["content_engine"], "authorization_ref": "a"},
        trusted_producer_id="scheduler", trusted_workspace_id="ws-real")
    print(receipt.mission_id, receipt.duplicate)

asyncio.run(main())
"""


def _run_admit(connection: str, k: str) -> str:
    out = subprocess.run(
        [sys.executable, "-c", ADMIT_SCRIPT, connection, k],
        capture_output=True, text=True, timeout=120, cwd=os.getcwd(),
    )
    assert out.returncode == 0, out.stderr[-800:]
    return out.stdout.strip()


def test_a_real_process_restart_retries_onto_the_same_mission():
    connection = dsn()
    k = key()

    first = _run_admit(connection, k)
    second = _run_admit(connection, k)

    first_id, first_dup = first.split()
    second_id, second_dup = second.split()

    assert first_id == second_id
    assert first_dup == "False"
    assert second_dup == "True"
    assert len(mission_rows(connection, first_id)) == 1
