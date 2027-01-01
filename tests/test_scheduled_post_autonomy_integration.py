"""Composed scheduled-post autonomy contract tests (no real publishing).

The suite uses a disposable local PostgreSQL database and composes:

    Scheduler._check_scheduled_posts
        -> scheduled_posts claim RPC
        -> durable Director inbox RPC
        -> EventConsumer scheduled-post handler
        -> real ScheduledMissionProposalProcessor.process (blocked-policy path)
        -> durable proposal persistence and replay acknowledgement

The registered Director publish-handoff HTTP endpoint is exercised for both
rejection and successful queue admission. The success case validates the
persisted mission/source/task/evidence and workload-grant contracts, issues
the real internal authorization decision, writes to the real PostgreSQL
publish outbox, links the exact scheduled_posts row, and records the receipt.
Only the canonical-pipeline connector adapter is replaced with a test adapter;
no social provider is called. The outbox worker/finalizer lifecycle is also
exercised against real SQL functions with provider execution intercepted below
the Action Kernel and non-loopback outbound networking blocked.

The production feature flag is enabled only inside the test process. No
production environment, database, or social account is touched.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import re
import socket
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb
import pytest

DSN = os.environ.get("KDO_SCHEDULED_POST_RUNTIME_TEST_DSN", "")
if not DSN:
    pytest.skip(
        "KDO_SCHEDULED_POST_RUNTIME_TEST_DSN not set", allow_module_level=True
    )
PARAMS = conninfo_to_dict(DSN)
if (
    PARAMS.get("dbname") != "scheduled-post-runtime-tests"
    or PARAMS.get("host") not in ("localhost", "127.0.0.1", "::1")
):
    pytest.skip(
        "Refusing destructive test outside local scheduled-post-runtime-tests database",
        allow_module_level=True,
    )

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _migration(pattern: str) -> pathlib.Path:
    matches = sorted((ROOT / "migrations").glob(pattern))
    assert len(matches) == 1, f"{pattern} matched {len(matches)} files"
    return matches[0]


# Order matters: base claim/intake contract first, then outbox pillars.
MIGRATIONS = [
    _migration("*scheduled_post_claim_reconciliation.sql"),
    _migration("*director_scheduled_mission_request_inbox.sql"),
    _migration("*director_scheduled_mission_proposals.sql"),
    _migration("*preserve_scheduler_director_intake_after_job_archive.sql"),
    _migration("*hold_scheduler_director_intake_conflicts.sql"),
    _migration("*scheduled_post_director_atomic_intake.sql"),
    _migration("*_publish_outbox.sql"),
    _migration("*_publish_spine.sql"),
    _migration("*_external_side_effect_idempotency.sql"),
    _migration("*_publish_outbox_tenant_idempotency.sql"),
    _migration("*_external_reconciliation_contract.sql"),
    _migration("*_publish_uncertain_quarantine.sql"),
    _migration("*_phase6_failure_storm.sql"),
]

BASE_SCHEMA = """
DROP SCHEMA public CASCADE;
CREATE SCHEMA public;
DO $roles$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
    CREATE ROLE anon;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
    CREATE ROLE authenticated;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
    CREATE ROLE service_role;
  END IF;
END
$roles$;

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE public.brands (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    name TEXT,
    slug TEXT,
    tone TEXT,
    language TEXT,
    audience_description TEXT,
    style_category TEXT,
    custom_style_guide TEXT,
    hashtags JSONB,
    topic_categories JSONB,
    custom_topics JSONB,
    posting_schedule JSONB,
    UNIQUE (workspace_id, id)
);

CREATE TABLE public.automation_jobs (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    brand_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL,
    platform_post_id TEXT,
    result JSONB,
    social_account_id TEXT,
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    duration_ms INTEGER
);

CREATE TABLE public.automation_job_recovery_archive (
    job_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    brand_id TEXT NOT NULL,
    attempt_count INTEGER NOT NULL,
    archive_reason TEXT NOT NULL,
    archived_at TIMESTAMPTZ NOT NULL,
    archived_job JSONB NOT NULL
);

CREATE TABLE public.events (
    id BIGSERIAL PRIMARY KEY,
    event_name TEXT NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE public.scheduled_posts (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    brand_id TEXT NOT NULL,
    caption TEXT NOT NULL,
    scheduled_for TIMESTAMPTZ,
    status TEXT NOT NULL,
    started_at TIMESTAMPTZ,
    outbox_id TEXT,
    error TEXT,
    completed_at TIMESTAMPTZ
);
"""


@pytest.fixture(scope="session", autouse=True)
def schema():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(BASE_SCHEMA)
        for migration in MIGRATIONS:
            conn.execute(migration.read_text(encoding="utf-8"))
    yield
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")


# ═══════════════════════════════════════════════════════════════════════════
# PostgREST-shaped transport shim over psycopg
#
# The application talks to Supabase through a tiny PostgREST client surface
# (table/select/eq/update/upsert/rpc). Production uses a real PostgREST; this
# test maps that surface onto the same PostgreSQL instance. All business
# logic, SQL functions and constraints stay real. Identifiers are validated
# against a per-table allowlist so the shim cannot widen the schema.
# ═══════════════════════════════════════════════════════════════════════════

_ALLOWED_COLUMNS = {
    "brands": {
        "id", "workspace_id", "status", "name", "slug", "tone", "language",
        "audience_description", "style_category", "custom_style_guide",
        "hashtags", "topic_categories", "custom_topics", "posting_schedule",
    },
    "automation_jobs": {
        "id", "workspace_id", "brand_id", "job_id", "idempotency_key",
        "status", "platform_post_id", "result", "social_account_id",
        "started_at", "completed_at", "updated_at", "duration_ms",
    },
    "scheduled_posts": {
        "id", "workspace_id", "brand_id", "caption", "scheduled_for",
        "status", "started_at", "outbox_id", "error", "completed_at",
        "lease_token", "lease_owner", "lease_expires_at", "attempts",
        "idempotency_key", "director_request_id", "director_automation_job_id",
    },
    "publish_outbox": {
        "id", "workspace_id", "brand_id", "platform", "decision_id",
        "correlation_id", "caption", "topic", "risk_level", "payload",
        "status", "attempts", "max_attempts", "last_error",
        "platform_post_id", "available_at", "created_at", "updated_at",
        "published_at", "locked_until", "locked_by", "idempotency_key",
        "automation_job_id", "reconciliation_attempts",
        "last_reconciled_at", "reconciliation_error",
        "consecutive_not_found",
    },
    "director_scheduled_mission_requests": {"*"},
    "director_scheduled_mission_proposals": {"*"},
}

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


class _Result:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _Query:
    def __init__(self, client, table):
        self._client = client
        self._table = table
        self._op = "select"
        self._columns = "*"
        self._rows = None
        self._filters: list[str] = []
        self._params: list = []
        self._order = None
        self._limit = None
        self._single = False

    def select(self, columns="*", count=None):
        self._columns = columns
        self._count = count
        return self

    def insert(self, rows):
        self._op = "insert"
        self._rows = rows
        return self

    def upsert(self, rows):
        self._op = "upsert"
        self._rows = rows
        return self

    def update(self, values):
        self._op = "update"
        self._rows = values
        return self

    def _column(self, column: str) -> str:
        assert _IDENT.match(column), f"unsafe column {column!r}"
        allowed = _ALLOWED_COLUMNS.get(self._table)
        if allowed and "*" not in allowed:
            assert column in allowed, f"{column!r} not allowed on {self._table}"
        return column

    def eq(self, column, value):
        self._filters.append(f'"{self._column(column)}" = %s')
        self._params.append(value)
        return self

    def is_(self, column, value):
        assert value == "null", f"unsupported is_ {value!r}"
        self._filters.append(f'"{self._column(column)}" IS NULL')
        return self

    def in_(self, column, values):
        self._filters.append(f'"{self._column(column)}" = ANY(%s)')
        self._params.append(list(values))
        return self

    def gte(self, column, value):
        self._filters.append(f'"{self._column(column)}" >= %s')
        self._params.append(value)
        return self

    def or_(self, expression):
        terms = []
        for term in expression.split(","):
            match = re.match(r"^([a-z_][a-z0-9_]*)\.(is|eq)\.(.+)$", term.strip())
            assert match, f"unsupported or_ term {term!r}"
            column, op, value = match.groups()
            column = self._column(column)
            if op == "is":
                assert value == "null"
                terms.append(f'"{column}" IS NULL')
            else:
                terms.append(f'"{column}" = %s')
                self._params.append(value)
        self._filters.append("(" + " OR ".join(terms) + ")")
        return self

    def order(self, column, desc=False):
        self._order = (self._column(column), desc)
        return self

    def limit(self, value):
        self._limit = int(value)
        return self

    def maybe_single(self):
        self._single = True
        return self

    def execute(self):
        return self._client._execute(self)

    # Column list resolution for RETURNING clauses.
    def resolved_columns(self) -> str:
        if self._columns == "*":
            return "*"
        parts = [p.strip() for p in self._columns.split(",") if p.strip()]
        return ", ".join(f'"{self._column(p)}"' for p in parts)


class _PostgresRestClient:
    """Minimal PostgREST substitute used only by this test module."""

    def __init__(self, dsn: str):
        self._dsn = dsn

    def table(self, name: str) -> _Query:
        assert name in _ALLOWED_COLUMNS, f"unexpected table {name!r}"
        return _Query(self, name)

    def rpc(self, name: str, args: dict):
        return _Rpc(self, name, args)

    # ── SQL execution ────────────────────────────────────────────────
    def _connect(self):
        return psycopg.connect(self._dsn)

    def _execute(self, query: _Query) -> _Result:
        where = ""
        if query._filters:
            where = " WHERE " + " AND ".join(query._filters)
        with self._connect() as conn:
            if query._op == "select":
                sql = f'SELECT {query.resolved_columns()} FROM public."{query._table}"{where}'
                if query._order:
                    column, desc = query._order
                    sql += f' ORDER BY "{column}" {"DESC" if desc else "ASC"}'
                if query._limit is not None:
                    sql += f" LIMIT {query._limit}"
                data = _rows_from_cursor(conn, sql, query._params)
                if query._single:
                    return _Result(data[0] if data else None)
                return _Result(data)
            if query._op == "insert":
                rows = query._rows if isinstance(query._rows, list) else [query._rows]
                out = []
                for row in rows:
                    cols = list(row)
                    for column in cols:
                        query._column(column)
                    placeholders = ", ".join(["%s"] * len(cols))
                    col_sql = ", ".join(f'"{c}"' for c in cols)
                    values = [_to_db(row[c]) for c in cols]
                    sql = (
                        f'INSERT INTO public."{query._table}" ({col_sql}) '
                        f"VALUES ({placeholders}) RETURNING *"
                    )
                    out.extend(_rows_from_cursor(conn, sql, values))
                return _Result(out)
            if query._op == "upsert":
                row = query._rows
                cols = list(row)
                for column in cols:
                    query._column(column)
                placeholders = ", ".join(["%s"] * len(cols))
                col_sql = ", ".join(f'"{c}"' for c in cols)
                updates = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in cols if c != "id")
                sql = (
                    f'INSERT INTO public."{query._table}" ({col_sql}) '
                    f"VALUES ({placeholders}) ON CONFLICT (id) DO UPDATE SET {updates} "
                    f"RETURNING *"
                )
                values = [_to_db(row[c]) for c in cols]
                return _Result(_rows_from_cursor(conn, sql, values))
            if query._op == "update":
                values = query._rows
                sets = []
                params = []
                for column, value in values.items():
                    query._column(column)
                    sets.append(f'"{column}" = %s')
                    params.append(_to_db(value))
                sql = (
                    f'UPDATE public."{query._table}" SET {", ".join(sets)}{where} '
                    f'RETURNING {query.resolved_columns()}'
                )
                return _Result(_rows_from_cursor(conn, sql, params + query._params))
            raise AssertionError(f"unsupported op {query._op}")


def _to_db(value):
    if isinstance(value, (dict, list)):
        return Jsonb(value)
    return value


def _rows_from_cursor(conn, sql, params):
    cur = conn.execute(sql, params)
    names = [d.name for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


# ═══════════════════════════════════════════════════════════════════════════
# Fixtures and recorders
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def shim():
    return _PostgresRestClient(DSN)


@pytest.fixture(autouse=True)
def empty_tables():
    with psycopg.connect(DSN, autocommit=True) as conn:
        names = [
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        ]
        if names:
            conn.execute(
                "TRUNCATE " + ", ".join(f'public."{n}"' for n in names) + " CASCADE"
            )
    yield


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    original = socket.socket.connect

    def guarded(sock, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"outbound network blocked by test: {address!r}")
        return original(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)
    yield


@pytest.fixture()
def wired(shim, monkeypatch):
    """Point the application's client seams at the disposable database."""
    import services.supabase as supabase_module
    from core.decision_gate import decision_gate
    from core.publish_outbox import publish_outbox

    monkeypatch.setattr(supabase_module, "_service_client", shim)

    class _NoDurableDecisionStore:
        def table(self, *_args, **_kwargs):
            raise RuntimeError("durable decision store intentionally absent in test")

    decision_gate._decisions.clear()
    monkeypatch.setattr(decision_gate, "_db", _NoDurableDecisionStore())

    publish_outbox._mem.clear()
    monkeypatch.setattr(publish_outbox, "_db", shim)
    monkeypatch.setattr(publish_outbox, "_container", None, raising=False)
    return shim


class _RecordingBus:
    def __init__(self):
        self.events = []

    def publish_event(self, event_name, payload):
        self.events.append((event_name, payload))
        return True


class _RecordingProcessor:
    calls = []

    def __init__(self, **_kwargs):
        pass

    async def process(self, request):
        _RecordingProcessor.calls.append(request)
        return True


class _RecordingJobService:
    """JobService transport double that persists the real derived identity.

    ``AutomationJob.for_scheduled_post`` derives the deterministic job
    identity; this double only writes/reads the six columns the durable inbox
    RPC binds, which is the exact surface that matters for this composition.
    """

    def __init__(self, shim):
        self._shim = shim
        self.transitions = []

    def create_scheduled_post_job(self, **kwargs):
        from models.automation_job import AutomationJob, JobStatus

        job = AutomationJob.for_scheduled_post(**kwargs)
        existing = (
            self._shim.table("automation_jobs")
            .select("*")
            .eq("idempotency_key", job.idempotency_key)
            .eq("workspace_id", job.workspace_id)
            .limit(1)
            .execute()
            .data
        )
        if existing:
            job.id = existing[0]["id"]
            job.status = JobStatus(existing[0]["status"])
            return job
        db_id = uuid.uuid4().hex
        self._shim.table("automation_jobs").insert(
            {
                "id": db_id,
                "workspace_id": job.workspace_id,
                "brand_id": job.brand_id,
                "job_id": job.job_id,
                "idempotency_key": job.idempotency_key,
                "status": job.status.value,
            }
        ).execute()
        job.id = db_id
        return job

    def transition(self, job, status):
        from models.automation_job import JobStatus

        job.status = status
        values = {"status": JobStatus(status).value}
        if job.result is not None:
            values["result"] = job.result
        self._shim.table("automation_jobs").update(values).eq(
            "id", job.id
        ).execute()
        self.transitions.append((job.id, JobStatus(status).value))
        return job


WORKSPACE = "ws-scheduled-autonomy"
BRAND = "brand-scheduled-autonomy"
CAPTION = "Scheduled devotional: hope anchors the weary heart."
TIMEZONE = "Africa/Blantyre"


def _brand():
    return SimpleNamespace(
        id=BRAND,
        workspace_id=WORKSPACE,
        name="Scheduled Autonomy Brand",
        status="active",
        timezone=TIMEZONE,
        platform="facebook",
        posting_schedule={"timezone": TIMEZONE, "enabled": True},
        metadata={"publication_enabled": True},
    )


def _scheduler(job_service, bus):
    from scheduler.brand_scheduler import BrandScheduler
    from zoneinfo import ZoneInfo

    scheduler = object.__new__(BrandScheduler)
    scheduler.brand = _brand()
    scheduler.timezone_name = TIMEZONE
    scheduler.timezone = ZoneInfo(TIMEZONE)
    scheduler._job_service = job_service
    scheduler._event_bus = bus
    scheduler._event_loop = None
    return scheduler


def _seed_due_post(conn, *, caption=CAPTION):
    conn.execute(
        "INSERT INTO public.brands(id, workspace_id, status) VALUES (%s, %s, 'active')",
        (BRAND, WORKSPACE),
    )
    # Anchor the due slot at the current hour boundary. It is always due,
    # and the Director route's current-brand-window check sees the same slot
    # even when CI happens to start immediately after an hour boundary.
    scheduled_for = datetime.now(timezone.utc).replace(
        minute=0, second=0, microsecond=0
    )
    post_id = f"scheduled-post-{uuid.uuid4().hex[:10]}"
    conn.execute(
        """
        INSERT INTO public.scheduled_posts(
            id, workspace_id, brand_id, caption, scheduled_for, status
        ) VALUES (%s, %s, %s, %s, %s, 'queued')
        """,
        (post_id, WORKSPACE, BRAND, caption, scheduled_for),
    )
    return post_id, scheduled_for


def _patch_real_director_processor(monkeypatch, shim):
    """Use the production proposal processor, with only brand policy made deterministic."""
    import services.director as director_package
    from services.director.scheduled_mission_processor import ScheduledMissionProposalProcessor

    director = SimpleNamespace(store=SimpleNamespace(supabase=shim))

    async def fake_get_director():
        return director

    def processor_factory(*, director_store, supabase_client):
        # Intake has already persisted the request and atomically moved the
        # scheduled_posts row. Make the existing brand inactive before the
        # real processor reads it, exercising its durable blocked-proposal
        # branch without an LLM call, swarm dispatch, or external side effect.
        supabase_client.table("brands").update({"status": "inactive"}).eq(
            "id", BRAND
        ).eq("workspace_id", WORKSPACE).execute()
        return ScheduledMissionProposalProcessor(
            director_store=director_store,
            supabase_client=supabase_client,
        )

    monkeypatch.setattr(director_package, "get_director", fake_get_director)
    from core.event_consumer import EventConsumer
    consumer = EventConsumer(
        supabase_client=shim,
        scheduled_mission_processor_factory=processor_factory,
    )
    # Replace the initially-created consumer so this test exercises the
    # public constructor seam rather than mutating a private attribute.
    return consumer


def _patch_director_seams(monkeypatch, shim):
    import services.director as director_package
    import services.director.scheduled_mission_processor as processor_module

    async def fake_get_director():
        return SimpleNamespace(store=SimpleNamespace(supabase=shim))

    monkeypatch.setattr(director_package, "get_director", fake_get_director)
    _RecordingProcessor.calls = []
    monkeypatch.setattr(
        processor_module,
        "ScheduledMissionProposalProcessor",
        _RecordingProcessor,
    )


def _claim_and_emit(monkeypatch, shim):
    # This helper exercises the optional Director mission-intake contract;
    # ordinary scheduled posts now use the BrandScheduler routine route.
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ENABLED", "true")
    """Run the real scheduler intake and return the emitted Director event."""
    from core.event_consumer import EventConsumer

    job_service = _RecordingJobService(shim)
    bus = _RecordingBus()
    scheduler = _scheduler(job_service, bus)
    monkeypatch.setenv("KDO_DIRECTOR_SCHEDULED_POST_INTAKE_ENABLED", "1")
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    scheduler._check_scheduled_posts()
    assert len(bus.events) == 1, "scheduler must emit exactly one Director request"
    event_name, payload = bus.events[0]
    return {
        "consumer": EventConsumer(supabase_client=shim),
        "event_name": event_name,
        "payload": payload,
        "job_service": job_service,
        "bus": bus,
        "scheduler": scheduler,
    }


def test_real_publish_handoff_http_route_rejects_non_review_mission(
    monkeypatch,
):
    """Exercise the registered HTTP endpoint and its workload authority guard."""
    from services.director import Director, create_app

    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "1")
    app = create_app(Director(supabase_client=None))

    class Runtime:
        store = SimpleNamespace(
            get_mission=lambda **_kwargs: pytest.fail("non-review mission must stop before plan lookup")
        )

        async def load_snapshot(self, *, mission_id, workspace_id):
            assert mission_id == "mission-not-finalized"
            assert workspace_id == WORKSPACE
            return SimpleNamespace(
                status="completed",
                phase="complete",
                state_snapshot={},
                task_ids=[],
            )

    app.state.director_mission_runtime = Runtime()

    @app.middleware("http")
    async def trusted_workload_context(request, call_next):
        principal_id = "director-integration-test-agent"
        request.state.request_context = SimpleNamespace(
            workspace_id=WORKSPACE,
            principal_id=principal_id,
            role="operator",
            species_privileges=False,
            principal_type="agent",
            auth_method="workload_token",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        request.state.workload_principal = SimpleNamespace(
            agent_id=principal_id,
            workspace_id=WORKSPACE,
            actor_type="agent",
            scopes={"director:publish_handoff"},
        )
        return await call_next(request)

    response = TestClient(app).post(
        "/missions/mission-not-finalized/orchestration/publish/handoff",
        headers={"Authorization": "Bearer integration-test-workload"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Only a finalized advisory mission in review can enter the publish handoff"
    )


def test_real_publish_handoff_http_route_queues_exact_scheduled_post_outbox(
    wired, monkeypatch
):
    """Run the successful HTTP handoff route through the real durable outbox."""
    from services.director import Director, create_app
    from services.director.scheduled_mission_admission import (
        workspace_mission_plan_fingerprint,
    )
    from core.publish_outbox import publish_outbox

    shim = wired
    with psycopg.connect(DSN) as conn:
        post_id, scheduled_for = _seed_due_post(conn)
    ctx = _claim_and_emit(monkeypatch, shim)
    _patch_director_seams(monkeypatch, shim)
    assert ctx["consumer"]._handle_scheduled_content_mission_request(
        dict(ctx["payload"])
    ) is True
    request = dict(ctx["payload"])
    request.pop("_source_claim", None)

    mission_id = f"mission-{uuid.uuid4().hex[:12]}"
    plan_id = f"plan-{uuid.uuid4().hex[:12]}"
    kb_task_id = f"kb-{uuid.uuid4().hex[:10]}"
    draft_task_id = f"draft-{uuid.uuid4().hex[:10]}"
    topic = f"Scheduled KB topic {uuid.uuid4().hex[:8]}"
    caption = "A grounded scheduled post from the brand Knowledge Base."
    source_job = {
        "source_type": "scheduled_automation_job",
        "workspace_id": WORKSPACE,
        "brand_id": BRAND,
        "automation_job_id": request["automation_job_id"],
        "scheduler_job_id": request["job_id"],
        "automation_job_idempotency_key": request["automation_job_idempotency_key"],
        "idempotency_key": request["idempotency_key"],
        "request_id": request["request_id"],
        "correlation_id": request["correlation_id"],
        "request_fingerprint": request["request_fingerprint"],
    }
    plan = {
        "workspace_id": WORKSPACE,
        "mission_id": mission_id,
        "brand_id": BRAND,
        "platform": request["platform"],
        "trigger_source": "scheduled",
        "request_id": request["request_id"],
        "correlation_id": request["correlation_id"],
        "request_fingerprint": request["request_fingerprint"],
        "source_job": source_job,
        "source_record": dict(request["source_record"]),
        "scheduled_slot": dict(request["scheduled_slot"]),
        "canonical_task_ids": [kb_task_id, draft_task_id],
    }
    plan["plan_fingerprint"] = workspace_mission_plan_fingerprint(plan)

    kb_payload = {
        "workspace_id": WORKSPACE,
        "mission_id": mission_id,
        "brand_id": BRAND,
        "scope_type": "workspace",
        "authority": "none",
        "advisory_only": True,
        "engine_id": "knowledge_base",
        "capability": "knowledge.retrieve_brand_material",
    }
    draft_payload = {
        "workspace_id": WORKSPACE,
        "mission_id": mission_id,
        "brand_id": BRAND,
        "scope_type": "workspace",
        "authority": "none",
        "advisory_only": True,
        "execution_authority_granted": False,
        "external_actions_authorized": False,
        "engine_id": "content_drafting",
        "capability": "content.draft_text",
        "depends_on": [kb_task_id],
    }
    agents = {
        "kb-agent": {
            "task_id": kb_task_id,
            "engine_id": "knowledge_base",
            "capability": "knowledge.retrieve_brand_material",
            "status": "completed",
            "contribution": {
                "status": "completed",
                "authority": "none",
                "side_effect_class": "advisory_only",
                "summary": f"KB_TOPIC: {topic}\\nKB_SOURCE_MATERIAL: verified brand note",
                "evidence": [{"ref": f"kdo-kb:{BRAND}:note-1", "title": "Brand note"}],
            },
        },
        "draft-agent": {
            "task_id": draft_task_id,
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
            "status": "completed",
            "contribution": {
                "status": "completed",
                "authority": "none",
                "side_effect_class": "advisory_only",
                "summary": caption,
            },
        },
    }
    snapshot = SimpleNamespace(
        status="partial",
        phase="review",
        task_ids=[kb_task_id, draft_task_id],
        state_snapshot={
            "authority": "none",
            "advisory_only": True,
            "execution_authority_granted": False,
            "external_actions_authorized": False,
            "agents": agents,
        },
    )
    source_job_record = {
        "id": request["automation_job_id"],
        "job_id": request["job_id"],
        "status": "DELEGATED",
        "result": {"director_delegation": {"request_id": request["request_id"]}},
    }

    class RuntimeStore:
        _store = SimpleNamespace(supabase=shim)

        async def get_mission(self, **_kwargs):
            return {
                "mission_id": mission_id,
                "workspace_id": WORKSPACE,
                "workspace_plan_id": plan_id,
                "task_ids": [kb_task_id, draft_task_id],
            }

        async def get_workspace_mission_plan(self, **_kwargs):
            return {
                "plan_id": plan_id,
                "schema_version": "kdo.director.workspace-mission-plan.v1",
                "plan_fingerprint": plan["plan_fingerprint"],
                "plan_payload": plan,
            }

        async def get_source_automation_job(self, **_kwargs):
            return source_job_record

        async def get_workspace_task(self, *, task_id, **_kwargs):
            payload = kb_payload if task_id == kb_task_id else draft_payload
            return {"task_id": task_id, "status": "planned", "payload": payload}

    class Runtime:
        store = RuntimeStore()

        async def load_snapshot(self, **_kwargs):
            return snapshot

        async def record_publication_receipt(self, **_kwargs):
            return True

    class Redis:
        def set(self, *_args, **_kwargs):
            return True

    brand = SimpleNamespace(
        id=BRAND,
        workspace_id=WORKSPACE,
        status="active",
        metadata={"publication_enabled": True},
        timezone=TIMEZONE,
        content_hours=list(range(24)),
        max_posts_per_day=10,
        post_interval_hours=0,
        posting_schedule={
            "timezone": TIMEZONE,
            "enabled": True,
            "content_hours": list(range(24)),
            "max_posts_per_day": 10,
            "min_interval_minutes": 0,
        },
    )
    import repositories.brand_repository as brand_repository_module

    class BrandRepository:
        def __init__(self, _supabase):
            pass

        def find_by_id(self, _brand_id):
            return brand

    monkeypatch.setattr(brand_repository_module, "BrandRepository", BrandRepository)

    async def enqueue_canonical_publish(**kwargs):
        item = publish_outbox.enqueue(
            workspace_id=kwargs["workspace_id"],
            decision_id=kwargs["decision_id"],
            correlation_id=kwargs["correlation_id"],
            brand_id=kwargs["brand_id"],
            platform=kwargs["platform"],
            caption=kwargs["caption"],
            topic=kwargs["topic"],
            risk_level=kwargs["risk_level"],
            payload={
                "topic": kwargs["topic"],
                "caption": kwargs["caption"],
                "brand_id": kwargs["brand_id"],
                "platform": kwargs["platform"],
                "source": kwargs["source"],
                "idempotency_key": kwargs["idempotency_key"],
                "dry_run": False,
                "director_handoff": kwargs["director_handoff"],
                "scheduled_post_id": kwargs["scheduled_post_id"],
            },
            automation_job_id=kwargs["automation_job_id"],
            idempotency_key=kwargs["idempotency_key"],
        )
        return {
            "ok": True,
            "queued": True,
            "outbox_id": item.id,
            "decision_id": item.decision_id,
        }

    import domain.publishing.canonical_pipeline as canonical_pipeline_module
    monkeypatch.setattr(
        canonical_pipeline_module, "run_canonical_publish", enqueue_canonical_publish
    )
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "1")
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_ISSUER", raising=False)
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_AUDIENCE", raising=False)
    app = create_app(Director(supabase_client=None), redis_client=Redis())
    app.state.director_mission_runtime = Runtime()

    @app.middleware("http")
    async def trusted_workload_context(request, call_next):
        principal_id = "director-integration-test-agent"
        request.state.request_context = SimpleNamespace(
            workspace_id=WORKSPACE,
            principal_id=principal_id,
            role="operator",
            species_privileges=False,
            principal_type="agent",
            auth_method="workload_token",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        request.state.workload_principal = SimpleNamespace(
            agent_id=principal_id,
            workspace_id=WORKSPACE,
            actor_type="agent",
            scopes={"director:publish_handoff"},
        )
        return await call_next(request)

    response = TestClient(app).post(
        f"/missions/{mission_id}/orchestration/publish/handoff",
        headers={"Authorization": "Bearer integration-test-workload"},
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "queued_for_publication"
    assert result["human_approval_required"] is False
    assert result["provider_publication_confirmed"] is False
    assert result["canonical_task_state_changed"] is False
    expected_outbox_id = "obx_" + hashlib.sha256(
        f"{WORKSPACE}|director-mission-publish:{mission_id}".encode("utf-8")
    ).hexdigest()[:24]
    assert result["outbox_id"] == expected_outbox_id

    with psycopg.connect(DSN) as conn:
        source = _row(
            conn, "SELECT * FROM public.scheduled_posts WHERE id = %s", (post_id,)
        )
        outbox = _row(
            conn, "SELECT * FROM public.publish_outbox WHERE id = %s",
            (expected_outbox_id,),
        )
    assert source["status"] == "director_pending"
    assert source["outbox_id"] == expected_outbox_id
    assert outbox is not None
    assert outbox["automation_job_id"] == request["automation_job_id"]
    assert outbox["payload"]["director_handoff"]["mission_id"] == mission_id


def _row(conn, sql, params=()):
    cur = conn.execute(sql, params)
    names = [d.name for d in cur.description]
    row = cur.fetchone()
    return dict(zip(names, row)) if row else None


def _rows(conn, sql, params=()):
    cur = conn.execute(sql, params)
    names = [d.name for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _canonical_fingerprint(request):
    from services.director.scheduled_mission_requests import _canonical_sha256

    return _canonical_sha256(request)


# Explicit RPC table. Each entry is (SQL, ordered argument names, shape).
# A missing mapping fails the test loudly: it proves the composed path only
# touches these real database surfaces.
_RPC_SQL = {
    "list_due_scheduled_posts_for_director": (
        "SELECT * FROM public.list_due_scheduled_posts_for_director(%s, %s, %s)",
        ("p_workspace_id", "p_brand_id", "p_limit"),
        "rows",
    ),
    "claim_scheduled_post_for_director": (
        "SELECT * FROM public.claim_scheduled_post_for_director(%s, %s, %s, %s, %s)",
        ("p_id", "p_worker", "p_workspace_id", "p_brand_id", "p_lease_seconds"),
        "rows",
    ),
    "record_director_scheduled_post_mission_request": (
        "SELECT public.record_director_scheduled_post_mission_request(%s, %s) AS receipt",
        ("p_request", "p_lease_token"),
        "scalar",
    ),
    "claim_director_scheduled_mission_request": (
        "SELECT public.claim_director_scheduled_mission_request(%s, %s, %s) AS receipt",
        ("p_workspace_id", "p_request_id", "p_lease_seconds"),
        "scalar",
    ),
    "record_director_scheduled_mission_proposal": (
        "SELECT public.record_director_scheduled_mission_proposal(%s, %s, %s, %s, %s, %s, %s) AS receipt",
        (
            "p_workspace_id", "p_request_id", "p_processing_token",
            "p_proposal_id", "p_proposal_fingerprint", "p_status", "p_payload",
        ),
        "scalar",
    ),
    "release_director_scheduled_mission_request": (
        "SELECT public.release_director_scheduled_mission_request(%s, %s, %s) AS receipt",
        ("p_workspace_id", "p_request_id", "p_processing_token"),
        "scalar",
    ),
    "record_director_scheduled_mission_intake_hold": (
        "SELECT public.record_director_scheduled_mission_intake_hold(%s, %s) AS receipt",
        ("p_request", "p_reason_code"),
        "scalar",
    ),
    "claim_publish_outbox": (
        "SELECT * FROM public.claim_publish_outbox(%s, %s)",
        ("p_limit", "p_lease_seconds"),
        "rows",
    ),
    "complete_publish_outbox": (
        "SELECT * FROM public.complete_publish_outbox(%s, %s, %s, %s, %s, %s)",
        (
            "p_id", "p_locked_by", "p_status", "p_error",
            "p_platform_post_id", "p_retry_delay_seconds",
        ),
        "rows",
    ),
    "quarantine_publish_outbox": (
        "SELECT * FROM public.quarantine_publish_outbox(%s, %s, %s, %s, %s)",
        ("p_id", "p_locked_by", "p_status", "p_error", "p_platform_post_id"),
        "rows",
    ),
}


class _Rpc:
    def __init__(self, client, name, args):
        self._client = client
        self._name = name
        self._args = args or {}

    def execute(self):
        assert self._name in _RPC_SQL, f"unexpected rpc {self._name!r}"
        sql, names, shape = _RPC_SQL[self._name]
        values = [_to_db(self._args[name]) for name in names]
        with psycopg.connect(self._client._dsn) as conn:
            rows = _rows_from_cursor(conn, sql, values)
        if shape == "scalar":
            assert len(rows) == 1
            return _Result(rows[0]["receipt"])
        return _Result(rows)


# ═══════════════════════════════════════════════════════════════════════════
# 1. Scheduler -> event -> durable inbox
# ═══════════════════════════════════════════════════════════════════════════


def test_scheduler_to_inbox_preserves_identity_lease_and_idempotent_intake(
    wired, monkeypatch
):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    shim = wired
    with psycopg.connect(DSN) as conn:
        post_id, scheduled_for = _seed_due_post(conn)

    ctx = _claim_and_emit(monkeypatch, shim)
    payload = ctx["payload"]
    assert ctx["event_name"] == "director.scheduled_content_mission.requested"
    request = dict(payload)
    claim = request.pop("_source_claim")

    # Source identity is carried verbatim into the Director request.
    assert request["workspace_id"] == WORKSPACE
    assert request["brand_id"] == BRAND
    source = request["source_record"]
    assert source["type"] == "scheduled_post"
    assert source["id"] == post_id
    assert source["caption"] == CAPTION
    assert datetime.fromisoformat(
        source["scheduled_for"].replace("Z", "+00:00")
    ) == scheduled_for.astimezone(timezone.utc)

    # The emitted lease token is the claim's lease token, not a synthetic one.
    with psycopg.connect(DSN) as conn:
        claimed = _row(
            conn, "SELECT * FROM public.scheduled_posts WHERE id = %s", (post_id,)
        )
        job_row = _row(
            conn,
            "SELECT * FROM public.automation_jobs WHERE id = %s",
            (request["automation_job_id"],),
        )
    assert claimed["status"] == "processing"
    assert claimed["attempts"] == 1
    assert claimed["lease_owner"].startswith("kdo-scheduler:")
    assert claim["lease_token"] == claimed["lease_token"]
    assert job_row is not None
    assert job_row["job_id"] == request["job_id"]
    assert job_row["workspace_id"] == WORKSPACE
    assert job_row["brand_id"] == BRAND
    assert job_row["idempotency_key"] == request["automation_job_idempotency_key"]
    assert job_row["status"] == "DELEGATED"
    assert ctx["job_service"].transitions == [
        (request["automation_job_id"], "DELEGATED")
    ]

    # The real consumer handler persists the durable inbox receipt and hands
    # the exact source row to Director state, clearing its lease atomically.
    _patch_director_seams(monkeypatch, shim)
    assert ctx["consumer"]._handle_scheduled_content_mission_request(
        dict(payload)
    ) is True
    assert len(_RecordingProcessor.calls) == 1
    assert _RecordingProcessor.calls[0]["request_id"] == request["request_id"]

    with psycopg.connect(DSN) as conn:
        inbox = _row(
            conn,
            "SELECT * FROM public.director_scheduled_mission_requests WHERE request_id = %s",
            (request["request_id"],),
        )
        handed_off = _row(
            conn, "SELECT * FROM public.scheduled_posts WHERE id = %s", (post_id,)
        )
    assert inbox is not None
    assert inbox["status"] == "received"
    assert inbox["request_fingerprint"] == request["request_fingerprint"]
    assert handed_off["status"] == "director_pending"
    assert handed_off["director_request_id"] == request["request_id"]
    assert handed_off["director_automation_job_id"] == request["automation_job_id"]
    assert handed_off["lease_token"] is None
    assert handed_off["lease_owner"] is None
    assert handed_off["outbox_id"] is None

    # Redelivery is acknowledged without a second inbox row or a second
    # source-row transition: intake is idempotent.
    assert ctx["consumer"]._handle_scheduled_content_mission_request(
        dict(payload)
    ) is True
    with psycopg.connect(DSN) as conn:
        inbox_count = conn.execute(
            "SELECT count(*) FROM public.director_scheduled_mission_requests"
        ).fetchone()[0]
        replay_row = _row(
            conn, "SELECT * FROM public.scheduled_posts WHERE id = %s", (post_id,)
        )
    assert inbox_count == 1
    assert replay_row["status"] == "director_pending"
    assert replay_row["director_request_id"] == request["request_id"]

    # The scheduler cannot reclaim a row it already handed off.
    emitted = len(ctx["bus"].events)
    ctx["scheduler"]._check_scheduled_posts()
    assert len(ctx["bus"].events) == emitted
    assert len(ctx["job_service"].transitions) == 1


# ═══════════════════════════════════════════════════════════════════════════
# 2. Lease and source identity are enforced by the real SQL functions
# ═══════════════════════════════════════════════════════════════════════════


def test_real_proposal_processor_persists_blocked_result_and_acknowledges_replay(
    wired, monkeypatch
):
    """Exercise EventConsumer -> the real processor -> durable proposal SQL."""
    shim = wired
    with psycopg.connect(DSN) as conn:
        post_id, _ = _seed_due_post(conn)
    ctx = _claim_and_emit(monkeypatch, shim)
    ctx["consumer"] = _patch_real_director_processor(
        monkeypatch, shim
    )

    assert ctx["consumer"]._handle_scheduled_content_mission_request(
        dict(ctx["payload"])
    ) is True

    request = dict(ctx["payload"])
    request.pop("_source_claim", None)
    with psycopg.connect(DSN) as conn:
        proposal = _row(
            conn,
            "SELECT * FROM public.director_scheduled_mission_proposals WHERE request_id = %s",
            (request["request_id"],),
        )
        inbox = _row(
            conn,
            "SELECT * FROM public.director_scheduled_mission_requests WHERE request_id = %s",
            (request["request_id"],),
        )
        source = _row(
            conn, "SELECT * FROM public.scheduled_posts WHERE id = %s", (post_id,)
        )

    assert proposal is not None
    assert proposal["status"] == "blocked"
    assert proposal["payload"]["block_reasons"] == ["brand_not_active_at_processing_time"]
    assert inbox["status"] == "blocked"
    assert source["status"] == "director_pending"

    # A durable terminal policy outcome is acknowledged on replay; it is not
    # re-claimed, re-planned, or duplicated.
    assert ctx["consumer"]._handle_scheduled_content_mission_request(
        dict(ctx["payload"])
    ) is True
    with psycopg.connect(DSN) as conn:
        count = conn.execute(
            "SELECT count(*) FROM public.director_scheduled_mission_proposals WHERE request_id = %s",
            (request["request_id"],),
        ).fetchone()[0]
    assert count == 1


def test_stale_lease_is_acknowledged_without_consuming_the_source(
    wired, monkeypatch
):
    shim = wired
    with psycopg.connect(DSN) as conn:
        post_id, _ = _seed_due_post(conn)
    ctx = _claim_and_emit(monkeypatch, shim)

    stale = json.loads(json.dumps(ctx["payload"]))
    stale["_source_claim"]["lease_token"] = "0" * 64

    _patch_director_seams(monkeypatch, shim)
    assert ctx["consumer"]._handle_scheduled_content_mission_request(stale) is True

    with psycopg.connect(DSN) as conn:
        row = _row(
            conn, "SELECT * FROM public.scheduled_posts WHERE id = %s", (post_id,)
        )
        inbox_count = conn.execute(
            "SELECT count(*) FROM public.director_scheduled_mission_requests"
        ).fetchone()[0]
    assert row["status"] == "processing"
    assert row["director_request_id"] is None
    assert row["lease_token"] is not None
    assert inbox_count == 0


def test_tampered_source_caption_is_quarantined_not_handed_off(
    wired, monkeypatch
):
    shim = wired
    with psycopg.connect(DSN) as conn:
        post_id, _ = _seed_due_post(conn)
    ctx = _claim_and_emit(monkeypatch, shim)

    tampered = json.loads(json.dumps(ctx["payload"]))
    tampered["source_record"]["caption"] = CAPTION + " (tampered)"
    body = {
        k: v for k, v in tampered.items()
        if k not in ("_source_claim", "request_fingerprint")
    }
    tampered["request_fingerprint"] = _canonical_fingerprint(body)

    _patch_director_seams(monkeypatch, shim)
    assert ctx["consumer"]._handle_scheduled_content_mission_request(tampered) is True

    with psycopg.connect(DSN) as conn:
        row = _row(
            conn, "SELECT * FROM public.scheduled_posts WHERE id = %s", (post_id,)
        )
        holds = _rows(
            conn, "SELECT * FROM public.director_scheduled_mission_intake_holds"
        )
        inbox_count = conn.execute(
            "SELECT count(*) FROM public.director_scheduled_mission_requests"
        ).fetchone()[0]
    assert inbox_count == 0
    assert row["status"] == "held_for_reconciliation"
    assert row["director_request_id"] is None
    assert row["lease_token"] is None
    assert len(holds) == 1
    assert holds[0]["reason_code"] == "scheduled_post_source_identity_conflict"


# ═══════════════════════════════════════════════════════════════════════════
# 3-5. Director authorization -> outbox source binding -> finalizer
# ═══════════════════════════════════════════════════════════════════════════


def _hand_off_and_compose(monkeypatch, shim):
    """Run intake to director_pending, then compose the publish handoff."""
    from core.publish_authorization import issue_internal_publish_decision
    from core.publish_outbox import publish_outbox
    from services.director.api import _director_handoff_authorization_parameters

    with psycopg.connect(DSN) as conn:
        post_id, scheduled_for = _seed_due_post(conn)
    ctx = _claim_and_emit(monkeypatch, shim)
    _patch_director_seams(monkeypatch, shim)
    request = dict(ctx["payload"])
    request.pop("_source_claim")
    assert ctx["consumer"]._handle_scheduled_content_mission_request(
        dict(ctx["payload"])
    ) is True

    with psycopg.connect(DSN) as conn:
        row = _row(
            conn, "SELECT * FROM public.scheduled_posts WHERE id = %s", (post_id,)
        )
    assert row["status"] == "director_pending"

    automation_job_id = request["automation_job_id"]
    platform = request["platform"]
    caption = row["caption"]
    mission_id = f"dir-mission-{uuid.uuid4().hex[:12]}"
    workspace_plan_id = f"dir-plan-{uuid.uuid4().hex[:12]}"
    topic = f"Scheduled brand slot {uuid.uuid4().hex[:8]}"
    evidence = [{"ref": f"kdo-kb:{BRAND}:brand-note", "title": "Brand note"}]
    correlation_id = request["correlation_id"]
    idempotency_key = f"director-mission-publish:{mission_id}"

    decision_parameters = _director_handoff_authorization_parameters(
        brand_id=BRAND,
        platform=platform,
        topic=topic,
        caption=caption,
        automation_job_id=automation_job_id,
        scheduled_post_id=post_id,
    )
    decision = issue_internal_publish_decision(
        workspace_id=WORKSPACE,
        source="scheduled",
        risk_level="low",
        correlation_id=correlation_id,
        brand_id=BRAND,
        platform=platform,
        action_parameters=decision_parameters,
    )

    caption_digest = hashlib.sha256(caption.strip().encode("utf-8")).hexdigest()
    source_record = request["source_record"]
    action_parameters = {
        "workspace_id": WORKSPACE,
        "mission_id": mission_id,
        "brand_id": BRAND,
        "platform": platform,
        "topic": topic,
        "caption_sha256": caption_digest,
        "knowledge_refs": [item["ref"] for item in evidence],
        "trigger_source": "scheduled",
        "idempotency_key": idempotency_key,
        "correlation_id": correlation_id,
        "scheduled_post_id": post_id,
        "scheduled_post_source_sha256": hashlib.sha256(
            json.dumps(
                dict(source_record), sort_keys=True,
                separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest(),
    }
    handoff = {
        "mission_id": mission_id,
        "workspace_plan_id": workspace_plan_id,
        "trigger_source": "scheduled",
        "director_agent_id": "content_drafting",
        "draft_task_id": f"task-{uuid.uuid4().hex[:8]}",
        "knowledge_task_id": f"kb-{uuid.uuid4().hex[:8]}",
        "source_request_id": request["request_id"],
        "knowledge_evidence": evidence,
        "plan_fingerprint": hashlib.sha256(
            f"plan-{mission_id}".encode("utf-8")
        ).hexdigest(),
        "caption_sha256": caption_digest,
        "action_parameters": action_parameters,
        "source_record": source_record,
        "decision_parameters": decision_parameters,
    }
    content = {
        "topic": topic,
        "caption": caption,
        "brand_id": BRAND,
        "platform": platform,
        "risk_level": "low",
        "source": "scheduled",
        "idempotency_key": idempotency_key,
        "dry_run": False,
    }
    item = publish_outbox.enqueue(
        workspace_id=WORKSPACE,
        decision_id=decision.decision_id,
        correlation_id=correlation_id,
        brand_id=BRAND,
        platform=platform,
        caption=caption,
        topic=topic,
        risk_level="low",
        payload={
            **content,
            "director_handoff": handoff,
            "scheduled_post_id": post_id,
        },
        automation_job_id=automation_job_id,
        idempotency_key=idempotency_key,
    )
    return {
        "post_id": post_id,
        "request": request,
        "item": item,
        "decision": decision,
        "handoff": handoff,
        "automation_job_id": automation_job_id,
        "platform": platform,
        "caption": caption,
    }


def _process_one(monkeypatch, *, provider_result):
    from core.publish_outbox import publish_outbox
    import services.publish_orchestration as orchestration

    calls = []

    async def fake_execute(**kwargs):
        calls.append(kwargs)
        return provider_result

    monkeypatch.setattr(orchestration, "execute_governed_publish", fake_execute)
    claimed = asyncio.run(_claim_only())
    assert len(claimed) == 1
    processed = asyncio.run(publish_outbox.process_item(claimed[0]))
    return processed, calls


async def _claim_only():
    from core.publish_outbox import publish_outbox

    return publish_outbox.claim_batch(limit=1)


def test_director_authorization_outbox_binding_and_finalizer(wired, monkeypatch):
    shim = wired
    composed = _hand_off_and_compose(monkeypatch, shim)

    synthetic_post_id = f"synthetic-provider-post-{uuid.uuid4().hex[:10]}"
    processed, calls = _process_one(
        monkeypatch,
        provider_result={
            "status": "ok",
            "platform_post_id": synthetic_post_id,
            "page_id": "page-test",
            "account_id": "account-test",
            "mode": "test",
        },
    )

    assert processed is True
    assert len(calls) == 1, "provider boundary must be invoked exactly once"
    call = calls[0]
    assert call["scheduled_post_id"] == composed["post_id"]
    assert call["decision_id"] == composed["decision"].decision_id
    assert call["automation_job_id"] == composed["automation_job_id"]
    assert call["caption"] == composed["caption"]
    assert call["workspace_id"] == WORKSPACE
    assert call["brand_id"] == BRAND

    with psycopg.connect(DSN) as conn:
        outbox = _row(
            conn,
            "SELECT * FROM public.publish_outbox WHERE id = %s",
            (composed["item"].id,),
        )
        source = _row(
            conn,
            "SELECT * FROM public.scheduled_posts WHERE id = %s",
            (composed["post_id"],),
        )
        job_row = _row(
            conn,
            "SELECT * FROM public.automation_jobs WHERE id = %s",
            (composed["automation_job_id"],),
        )

    # The durable outbox row bound the exact source identity and reached a
    # published state with the synthetic provider receipt.
    assert outbox["status"] == "published"
    assert outbox["platform_post_id"] == synthetic_post_id
    assert outbox["payload"]["scheduled_post_id"] == composed["post_id"]
    assert (
        outbox["payload"]["director_handoff"]["action_parameters"]["scheduled_post_id"]
        == composed["post_id"]
    )
    assert outbox["automation_job_id"] == composed["automation_job_id"]
    assert outbox["idempotency_key"] == composed["item"].idempotency_key
    assert (
        outbox["payload"]["director_handoff"]["source_request_id"]
        == composed["request"]["request_id"]
    )
    assert (
        outbox["payload"]["director_handoff"]["source_record"]["id"]
        == composed["post_id"]
    )

    # Director authorization is a real DecisionGate DIRECTOR_AUTO decision.
    from core.decision_gate import decision_gate

    decision = decision_gate.get(composed["decision"].decision_id)
    assert decision is not None
    assert decision.source.value == "director_auto"
    assert decision.approved is True
    assert decision.action_name == "publish"
    assert decision.correlation_id == composed["request"]["correlation_id"]

    # Finalizer transition: the exact source row becomes published and points
    # at this single outbox id.
    assert source["status"] == "published"
    assert source["outbox_id"] == composed["item"].id
    assert source["completed_at"] is not None
    assert source["director_request_id"] == composed["request"]["request_id"]

    # The delegated automation job is reconciled from the durable receipt.
    assert job_row["status"] == "PUBLISHED"
    assert job_row["platform_post_id"] == synthetic_post_id


def test_tampered_source_identity_blocks_the_provider(wired, monkeypatch):
    shim = wired
    composed = _hand_off_and_compose(monkeypatch, shim)

    # Change the source row after the outbox was queued: the handoff digest no
    # longer matches the durable source, so authorization must fail closed.
    with psycopg.connect(DSN) as conn:
        conn.execute(
            "UPDATE public.scheduled_posts SET caption = %s WHERE id = %s",
            (CAPTION + " (mutated)", composed["post_id"]),
        )

    processed, calls = _process_one(
        monkeypatch,
        provider_result={"status": "ok", "platform_post_id": "must-not-happen"},
    )
    assert calls == [], "no provider invocation is permitted for a stale handoff"
    assert processed is False

    with psycopg.connect(DSN) as conn:
        outbox = _row(
            conn,
            "SELECT * FROM public.publish_outbox WHERE id = %s",
            (composed["item"].id,),
        )
        source = _row(
            conn,
            "SELECT * FROM public.scheduled_posts WHERE id = %s",
            (composed["post_id"],),
        )
    assert outbox["status"] == "uncertain"
    assert source["status"] == "uncertain"
    assert source["outbox_id"] == composed["item"].id
    assert source["status"] != "published"

