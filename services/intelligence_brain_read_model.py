"""Evidence-backed AI Brain read model.

This module is a projection over canonical KDO intelligence components. It
does not construct decisions, evaluate policy, govern ActionIntents, or invoke
the Action Kernel. Every value it returns is either read from an existing
durable record or explicitly reported as absent (``UNKNOWN``/``UNAVAILABLE``).

Sources, in canonical order:

  * ``director_collaboration_attempt_receipts`` — durable provider-attempt
    receipts with provider/model, state, timestamps, error code and the
    persisted result (including the gateway's ``attempted`` fallback list).
  * ``council_decisions`` and ``director_decisions`` — existing workspace
    decision records (the same tables and columns used by
    ``api/routers/ai_chat._load_engine_context``).
  * ``agent_workforce_events`` and ``director_observations`` — the existing
    AI Brain cognition evidence tables.
  * ``intelligence_evidence_nodes`` / ``intelligence_evidence_edges`` —
    the Phase 5 evidence graph (Signal → Interpretation → Decision →
    Recommendation → ActionIntent).
  * ``ai_receipts`` — the Phase 5.7 append-only AI receipt journal.
  * ``intelligence_decision_replays`` — durable decision snapshots.
  * ``intelligence_ai_chain_manifests`` — recoverable AI chain manifests.

The Phase 5 stores are durable in PostgreSQL/Supabase through the server-side
service-role client (``services.intelligence_postgres_repositories``). When a
service client is configured the Brain reads those tables by default. A local
SQLite file remains supported only when ``KDO_INTELLIGENCE_STORE_PATH`` is set
explicitly for isolated tests or backward compatibility; production must not
set it. When neither backend is configured the read model reports those sources
as ``UNAVAILABLE`` instead of fabricating rows. No schema is created in a
production database by this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
import re
import threading
from typing import Any, Mapping

logger = logging.getLogger("kanyoza.intelligence.brain")

CONTRACT = "kdo.intelligence-brain/v1"
SCHEMA_VERSION = "KDO.IntelligenceBrainReadModel/v1"

ADVISORY_AUTHORITY = "none"
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_OFFSET = 10_000

# A source state is never inferred from another source. OBSERVED means rows
# were returned, EMPTY means the source was reachable with no matching rows,
# UNAVAILABLE means the source could not be read at all.
STATE_OBSERVED = "OBSERVED"
STATE_EMPTY = "EMPTY"
STATE_UNAVAILABLE = "UNAVAILABLE"
STATE_UNKNOWN = "UNKNOWN"

FRESHNESS_FRESH = "FRESH"
FRESHNESS_STALE = "STALE"
FRESHNESS_UNKNOWN = "UNKNOWN"

EVIDENCE_KINDS = ("signal", "interpretation", "decision", "recommendation", "action_intent")

_MAX_DEPTH = 6
_MAX_STRING = 2_000
_MAX_LIST = 50
_MAX_KEYS = 100

_SENSITIVE_KEY = re.compile(
    r"(secret|token|password|passwd|authorization|credential|api[_-]?key|private[_-]?key|system[_-]?prompt)",
    re.IGNORECASE,
)
# Model prompts and raw completions are not needed to prove that a receipt
# exists. They are disclosed as a redacted marker with a length only.
_MODEL_OUTPUT_KEYS = frozenset({"prompt", "raw_output", "text", "completion", "response_text", "content"})
# Token counters are measurements, not credentials. Without this exemption the
# generic "token" secret pattern would hide the very usage data a receipt
# truthfully reported.
_TOKEN_METRIC_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "reasoning_tokens",
    }
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _age_seconds(value: Any) -> float | None:
    parsed = _parse_time(value)
    if parsed is None:
        return None
    return round((datetime.now(timezone.utc) - parsed).total_seconds(), 1)


def redact_payload(value: Any, depth: int = 0) -> Any:
    """Bound and redact a record before it leaves the backend.

    The projection is deterministic: the same input always produces the same
    output. Redaction never removes a key, so consumers can distinguish
    "present but withheld" from "absent".
    """
    if depth > _MAX_DEPTH:
        return "[depth limit]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) > _MAX_STRING:
            return value[:_MAX_STRING] + f"…[truncated {len(value) - _MAX_STRING} chars]"
        return value
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_payload(item, depth + 1) for item in list(value)[:_MAX_LIST]]
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_KEYS:
                output["__truncated__"] = True
                break
            name = str(key)
            is_token_metric = name.lower() in _TOKEN_METRIC_KEYS and isinstance(item, (int, float))
            if (not is_token_metric) and (
                _SENSITIVE_KEY.search(name) or name.lower() in _MODEL_OUTPUT_KEYS
            ):
                output[name] = (
                    f"[redacted:{len(item)} chars]" if isinstance(item, str) else "[redacted]"
                )
                continue
            output[name] = redact_payload(item, depth + 1)
        return output
    return str(value)[:_MAX_STRING]


def _first_string(source: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _bounded(limit: int, offset: int) -> tuple[int, int]:
    if limit < 1 or limit > MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    if offset < 0 or offset > MAX_OFFSET:
        raise ValueError(f"offset must be between 0 and {MAX_OFFSET}")
    return limit, offset


# ── source adapters ───────────────────────────────────────────────────────


class SourceUnavailable(RuntimeError):
    """The source is not configured or could not be read."""


@dataclass(frozen=True)
class SupabaseTableSource:
    """Read-only projection over one workspace-scoped Supabase table."""

    db: Any
    table: str
    columns: str
    order_column: str
    id_column: str = "id"

    @property
    def configured(self) -> bool:
        return self.db is not None

    def page(
        self,
        workspace_id: str,
        *,
        limit: int,
        offset: int,
        since: str | None = None,
        until: str | None = None,
        filters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.db is None:
            raise SourceUnavailable("source_not_configured")
        query = self.db.table(self.table).select(self.columns, count="exact")
        query = query.eq("workspace_id", workspace_id)
        for key, value in (filters or {}).items():
            if value is None or value == "":
                continue
            query = query.eq(key, value)
        if since:
            query = query.gte(self.order_column, since)
        if until:
            query = query.lte(self.order_column, until)
        result = (
            query.order(self.order_column, desc=True)
            .range(offset, offset + limit - 1)
            .execute()
        )
        rows = [row for row in (getattr(result, "data", None) or []) if isinstance(row, dict)]
        total = _as_int(getattr(result, "count", None))
        return {"rows": rows, "total": total}

    def get(self, workspace_id: str, *, value: str) -> dict[str, Any] | None:
        if self.db is None:
            raise SourceUnavailable("source_not_configured")
        result = (
            self.db.table(self.table)
            .select(self.columns)
            .eq("workspace_id", workspace_id)
            .eq(self.id_column, value)
            .limit(1)
            .execute()
        )
        rows = [row for row in (getattr(result, "data", None) or []) if isinstance(row, dict)]
        return rows[0] if rows else None


@dataclass(frozen=True)
class BrainRepositories:
    """Canonical repositories for one backend, or None when none is configured."""

    evidence: Any | None = None
    receipts: Any | None = None
    replays: Any | None = None
    chains: Any | None = None
    store_path: str | None = None
    store_error: str | None = None
    backend: str | None = None


_REPO_LOCK = threading.Lock()
# The canonical repositories hold a sqlite3 connection created on the calling
# thread. Cache one bundle per (path, thread) so a connection is never used
# from a thread other than the one that opened it.
_REPO_CACHE: dict[tuple[str, int], BrainRepositories] = {}


def intelligence_store_path() -> str | None:
    value = (os.getenv("KDO_INTELLIGENCE_STORE_PATH") or "").strip()
    return value or None


def _open_repositories(path: str) -> BrainRepositories:
    from services.intelligence_ai_chain_recovery import IntelligenceAIChainRecoveryRepository
    from services.intelligence_ai_fabric import AIReceiptRepository
    from services.intelligence_decision_replay import IntelligenceDecisionReplayRepository
    from services.intelligence_evidence_persistence import IntelligenceEvidenceRepository

    return BrainRepositories(
        evidence=IntelligenceEvidenceRepository(path),
        receipts=AIReceiptRepository(path),
        replays=IntelligenceDecisionReplayRepository(path),
        chains=IntelligenceAIChainRecoveryRepository(path),
        store_path=path,
        backend="sqlite",
    )


def _open_postgres_repositories(client: Any) -> BrainRepositories:
    from services.intelligence_postgres_repositories import (
        PostgresAIReceiptRepository,
        PostgresIntelligenceAIChainRecoveryRepository,
        PostgresIntelligenceDecisionReplayRepository,
        PostgresIntelligenceEvidenceRepository,
    )

    return BrainRepositories(
        evidence=PostgresIntelligenceEvidenceRepository(client),
        receipts=PostgresAIReceiptRepository(client),
        replays=PostgresIntelligenceDecisionReplayRepository(client),
        chains=PostgresIntelligenceAIChainRecoveryRepository(client),
        backend="postgres",
    )


def get_brain_repositories(client: Any | None = None) -> BrainRepositories:
    """Return the canonical repositories for the configured backend.

    Selection order:

    1. An explicit ``KDO_INTELLIGENCE_STORE_PATH`` keeps the SQLite repositories
       for isolated tests and backward compatibility. Production must not set
       it (Render's filesystem is ephemeral).
    2. A configured server-side Supabase service client selects the PostgreSQL
       adapters. This is the production default and the only backend that uses
       a shared durable store.
    3. Otherwise no backend is configured and callers report ``UNAVAILABLE``.

    SQLite bundles are cached per (path, thread) because a sqlite3 connection
    must not cross threads. Postgres adapters own no connection and are cheap.
    """
    if not (os.getenv("KDO_INTELLIGENCE_STORE_PATH") or "").strip():
        resolved = client if client is not None else default_supabase_client()
        if resolved is not None:
            return _open_postgres_repositories(resolved)

    path = intelligence_store_path()
    if not path:
        return BrainRepositories()
    key = (path, threading.get_ident())
    with _REPO_LOCK:
        cached = _REPO_CACHE.get(key)
        if cached is not None:
            return cached
        try:
            bundle = _open_repositories(path)
        except Exception as exc:  # noqa: BLE001 - report, never fabricate
            logger.warning("Intelligence brain store unavailable: %s", type(exc).__name__)
            bundle = BrainRepositories(
                store_path=path, store_error=type(exc).__name__, backend="sqlite"
            )
        _REPO_CACHE[key] = bundle
        return bundle


def default_supabase_client() -> Any:
    try:
        from services.supabase import supabase_service

        # Backend projections must use the service-role client so workspace
        # RLS cannot silently turn a permitted read into an empty page. If it
        # is not configured, the caller reports UNAVAILABLE.
        return getattr(supabase_service, "service_client", None)
    except Exception:  # noqa: BLE001 - absence is reported, not raised
        return None


def build_default_brain_model(workspace_id: str) -> "IntelligenceBrainReadModel":
    client = default_supabase_client()
    repositories = get_brain_repositories(client)
    decision_source = (
        SupabaseTableSource(
            client,
            "council_decisions",
            "id,topic,decision,approved,created_at,action_name,decision_ref",
            "created_at",
        )
        if client is not None
        else None
    )
    director_decision_source = (
        SupabaseTableSource(
            client,
            "director_decisions",
            "id,payload,timestamp",
            "timestamp",
        )
        if client is not None
        else None
    )
    workforce_source = (
        SupabaseTableSource(
            client,
            "agent_workforce_events",
            "event_id,event_type,actor_type,actor_id,payload_json,occurred_at",
            "occurred_at",
            id_column="event_id",
        )
        if client is not None
        else None
    )
    observation_source = (
        SupabaseTableSource(
            client,
            "director_observations",
            "id,payload,timestamp",
            "timestamp",
        )
        if client is not None
        else None
    )
    attempt_source = (
        SupabaseTableSource(
            client,
            "director_collaboration_attempt_receipts",
            "attempt_id,workspace_id,run_id,stage_key,request_fingerprint,state,result_payload,"
            "provider,model,provider_request_id,error_code,started_at,result_persisted_at,updated_at",
            "started_at",
            id_column="attempt_id",
        )
        if client is not None
        else None
    )
    return IntelligenceBrainReadModel(
        workspace_id,
        decision_source=decision_source,
        director_decision_source=director_decision_source,
        workforce_source=workforce_source,
        observation_source=observation_source,
        attempt_source=attempt_source,
        repositories=repositories,
    )


# ── read model ────────────────────────────────────────────────────────────


class IntelligenceBrainReadModel:
    """Deterministic, advisory-only read projection for one workspace."""

    def __init__(
        self,
        workspace_id: str,
        *,
        decision_source: SupabaseTableSource | None = None,
        director_decision_source: SupabaseTableSource | None = None,
        workforce_source: SupabaseTableSource | None = None,
        observation_source: SupabaseTableSource | None = None,
        attempt_source: SupabaseTableSource | None = None,
        repositories: BrainRepositories | None = None,
    ) -> None:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ValueError("workspace_id is required")
        self.workspace_id = workspace_id
        self.decision_source = decision_source
        self.director_decision_source = director_decision_source
        self.workforce_source = workforce_source
        self.observation_source = observation_source
        self.attempt_source = attempt_source
        self.repositories = repositories or BrainRepositories()

    # ── shared helpers ────────────────────────────────────────────────

    def _table_page(
        self,
        source: SupabaseTableSource | None,
        *,
        limit: int,
        offset: int,
        since: str | None = None,
        until: str | None = None,
        filters: Mapping[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], int | None, str, str | None]:
        if source is None or not source.configured:
            return [], None, STATE_UNAVAILABLE, "source_not_configured"
        try:
            page = source.page(
                self.workspace_id,
                limit=limit,
                offset=offset,
                since=since,
                until=until,
                filters=filters,
            )
        except Exception as exc:  # noqa: BLE001 - no fabricated rows
            return [], None, STATE_UNAVAILABLE, type(exc).__name__
        rows = page["rows"]
        total = page["total"]
        state = STATE_OBSERVED if rows else STATE_EMPTY
        return rows, total, state, None

    def _repo_page(
        self,
        repository: Any | None,
        method: str,
        *,
        limit: int,
        offset: int,
        **kwargs: Any,
    ) -> tuple[list[dict[str, Any]], str, str | None]:
        if repository is None:
            return [], STATE_UNAVAILABLE, "store_not_configured"
        try:
            rows = getattr(repository, method)(
                workspace_id=self.workspace_id, limit=limit, offset=offset, **kwargs
            )
        except Exception as exc:  # noqa: BLE001
            return [], STATE_UNAVAILABLE, type(exc).__name__
        return rows, (STATE_OBSERVED if rows else STATE_EMPTY), None

    def _repo_count(self, repository: Any | None, method: str, **kwargs: Any) -> int | None:
        if repository is None:
            return None
        try:
            return int(getattr(repository, method)(workspace_id=self.workspace_id, **kwargs))
        except Exception:  # noqa: BLE001
            return None

    def _evidence_counts(self) -> dict[str, int | None]:
        return {kind: self._repo_count(self.repositories.evidence, "count_nodes", node_type=kind) for kind in EVIDENCE_KINDS}

    @staticmethod
    def _source_descriptor(
        *,
        state: str,
        records: int | None,
        latest_observed_at: str | None,
        detail: str,
    ) -> dict[str, Any]:
        return {
            "state": state,
            "records": records,
            "latest_observed_at": latest_observed_at,
            "detail": detail,
        }

    # ── overview ──────────────────────────────────────────────────────

    def overview(self) -> dict[str, Any]:
        decision_rows, decision_total, decision_state, decision_detail = self._table_page(
            self.decision_source, limit=50, offset=0
        )
        director_decision_rows, director_decision_total, director_decision_state, director_decision_detail = self._table_page(
            self.director_decision_source, limit=50, offset=0
        )
        workforce_rows, workforce_total, workforce_state, workforce_detail = self._table_page(
            self.workforce_source, limit=50, offset=0
        )
        observation_rows, observation_total, observation_state, observation_detail = self._table_page(
            self.observation_source, limit=50, offset=0
        )
        attempt_rows, attempt_total, attempt_state, attempt_detail = self._table_page(
            self.attempt_source, limit=MAX_LIMIT, offset=0
        )

        evidence_rows, evidence_state, evidence_detail = self._repo_page(
            self.repositories.evidence, "list_nodes", limit=50, offset=0
        )
        receipt_rows, receipt_state, receipt_detail = self._repo_page(
            self.repositories.receipts, "list_receipts", limit=MAX_LIMIT, offset=0
        )
        replay_rows, replay_state, replay_detail = self._repo_page(
            self.repositories.replays, "list_replays", limit=1, offset=0
        )
        chain_rows, chain_state, chain_detail = self._repo_page(
            self.repositories.chains, "list_chains", limit=1, offset=0
        )

        evidence_counts = self._evidence_counts()
        receipt_count = self._repo_count(self.repositories.receipts, "count_receipts")
        replay_count = self._repo_count(self.repositories.replays, "count_replays")
        chain_count = self._repo_count(self.repositories.chains, "count_chains")

        latest_decision = _first_string(decision_rows[0], ("created_at",)) if decision_rows else None
        latest_director_decision = _first_string(director_decision_rows[0], ("timestamp",)) if director_decision_rows else None
        latest_workforce = _first_string(workforce_rows[0], ("occurred_at",)) if workforce_rows else None
        latest_observation = _first_string(observation_rows[0], ("timestamp",)) if observation_rows else None
        latest_attempt = None
        if attempt_rows:
            latest_attempt = _first_string(attempt_rows[0], ("result_persisted_at", "started_at"))
        latest_evidence = _first_string(evidence_rows[0], ("created_at",)) if evidence_rows else None

        sources = {
            "council_decisions": self._source_descriptor(
                state=decision_state,
                records=_records(decision_total, decision_rows, decision_state),
                latest_observed_at=latest_decision,
                detail=decision_detail or "council_decisions",
            ),
            "director_decisions": self._source_descriptor(
                state=director_decision_state,
                records=_records(director_decision_total, director_decision_rows, director_decision_state),
                latest_observed_at=latest_director_decision,
                detail=director_decision_detail or "director_decisions",
            ),
            "agent_workforce_events": self._source_descriptor(
                state=workforce_state,
                records=_records(workforce_total, workforce_rows, workforce_state),
                latest_observed_at=latest_workforce,
                detail=workforce_detail or "agent_workforce_events",
            ),
            "director_observations": self._source_descriptor(
                state=observation_state,
                records=_records(observation_total, observation_rows, observation_state),
                latest_observed_at=latest_observation,
                detail=observation_detail or "director_observations",
            ),
            "provider_attempt_receipts": self._source_descriptor(
                state=attempt_state,
                records=_records(attempt_total, attempt_rows, attempt_state),
                latest_observed_at=latest_attempt,
                detail=attempt_detail or "director_collaboration_attempt_receipts",
            ),
            "evidence_graph": self._source_descriptor(
                state=evidence_state,
                records=sum(v for v in evidence_counts.values() if v is not None)
                if evidence_state != STATE_UNAVAILABLE
                else None,
                latest_observed_at=latest_evidence,
                detail=evidence_detail or "intelligence_evidence_nodes",
            ),
            "ai_receipt_journal": self._source_descriptor(
                state=receipt_state,
                records=receipt_count if receipt_count is not None else _records(None, receipt_rows, receipt_state),
                latest_observed_at=None,
                detail=receipt_detail or "ai_receipts",
            ),
            "decision_replay": self._source_descriptor(
                state=replay_state,
                records=replay_count if replay_count is not None else _records(None, replay_rows, replay_state),
                latest_observed_at=None,
                detail=replay_detail or "intelligence_decision_replays",
            ),
            "recovery_chains": self._source_descriptor(
                state=chain_state,
                records=chain_count if chain_count is not None else _records(None, chain_rows, chain_state),
                latest_observed_at=None,
                detail=chain_detail or "intelligence_ai_chain_manifests",
            ),
        }

        routing = self._routing_summary(attempt_rows, receipt_rows, attempt_state, receipt_state)
        freshness = self._freshness(
            {
                "council_decisions": latest_decision,
                "director_decisions": latest_director_decision,
                "agent_workforce_events": latest_workforce,
                "director_observations": latest_observation,
                "provider_attempt_receipts": latest_attempt,
                "evidence_graph": latest_evidence,
            }
        )
        unknowns = self._unknowns(
            decision_state=decision_state,
            decision_total=decision_total,
            director_decision_state=director_decision_state,
            director_decision_total=director_decision_total,
            workforce_state=workforce_state,
            workforce_total=workforce_total,
            observation_state=observation_state,
            observation_total=observation_total,
            attempt_state=attempt_state,
            attempt_total=attempt_total,
            attempt_rows=attempt_rows,
            receipt_state=receipt_state,
            receipt_rows=receipt_rows,
            evidence_state=evidence_state,
            evidence_counts=evidence_counts,
            replay_state=replay_state,
            chain_state=chain_state,
        )

        return {
            "contract": CONTRACT,
            "schema_version": SCHEMA_VERSION,
            "workspace_id": self.workspace_id,
            "generated_at": _now(),
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
            "sources": sources,
            "counts": {
                "council_decisions": decision_total,
                "director_decisions": director_decision_total,
                "workforce_events": workforce_total,
                "director_observations": observation_total,
                "provider_attempt_receipts": attempt_total,
                "ai_receipts": receipt_count,
                "evidence_nodes": evidence_counts,
                "decision_replays": replay_count,
                "recovery_chains": chain_count,
            },
            "routing": routing,
            "freshness": freshness,
            "unknowns": unknowns,
            "provenance": self._provenance(sources),
        }

    def _routing_summary(
        self,
        attempt_rows: list[dict[str, Any]],
        receipt_rows: list[dict[str, Any]],
        attempt_state: str,
        receipt_state: str,
    ) -> dict[str, Any]:
        buckets: dict[tuple[str, str, str], dict[str, int]] = {}
        for row in attempt_rows:
            provider = str(row.get("provider") or STATE_UNKNOWN)
            model = str(row.get("model") or STATE_UNKNOWN)
            item = self._attempt_status(row)
            bucket = buckets.setdefault(
                ("director_collaboration_attempt_receipts", provider, model),
                {"succeeded": 0, "failed": 0, "in_progress": 0, "unknown": 0},
            )
            bucket[item] += 1
        for row in receipt_rows:
            provider = str(row.get("provider") or STATE_UNKNOWN)
            model = str(row.get("model") or STATE_UNKNOWN)
            status = str(row.get("status") or STATE_UNKNOWN)
            normalized = "succeeded" if status == "succeeded" else "failed" if status == "failed" else "unknown"
            bucket = buckets.setdefault(
                ("ai_receipt_journal", provider, model),
                {"succeeded": 0, "failed": 0, "in_progress": 0, "unknown": 0},
            )
            bucket[normalized] += 1

        by_route = [
            {
                "source": source,
                "provider": provider,
                "model": model,
                **counts,
            }
            for (source, provider, model), counts in sorted(buckets.items())
        ]
        unavailable = attempt_state == STATE_UNAVAILABLE or receipt_state == STATE_UNAVAILABLE
        observed = attempt_state in (STATE_OBSERVED, STATE_EMPTY) or receipt_state in (STATE_OBSERVED, STATE_EMPTY)
        if unavailable and not observed:
            state = STATE_UNAVAILABLE
        elif unavailable:
            state = "PARTIAL"
        elif not by_route:
            state = STATE_EMPTY
        else:
            state = STATE_OBSERVED
        return {
            "state": state,
            "by_route": by_route,
            "observed_rows": len(attempt_rows) + len(receipt_rows),
            "provenance": "derived_from_persisted_receipts",
        }

    def _freshness(self, latest_by_source: Mapping[str, str | None]) -> dict[str, Any]:
        try:
            threshold = int(os.getenv("KDO_INTELLIGENCE_BRAIN_STALE_AFTER_SECONDS", "86400"))
        except ValueError:
            threshold = 86400
        per_source: dict[str, Any] = {}
        latest_value: str | None = None
        latest_parsed: datetime | None = None
        for name, value in latest_by_source.items():
            age = _age_seconds(value)
            parsed = _parse_time(value)
            if parsed is not None and (latest_parsed is None or parsed > latest_parsed):
                latest_parsed = parsed
                latest_value = value
            per_source[name] = {
                "latest_observed_at": value,
                "age_seconds": age,
                "state": FRESHNESS_UNKNOWN
                if age is None
                else FRESHNESS_FRESH
                if age <= threshold
                else FRESHNESS_STALE,
            }
        overall_age = _age_seconds(latest_value)
        if overall_age is None:
            state = FRESHNESS_UNKNOWN
        elif overall_age <= threshold:
            state = FRESHNESS_FRESH
        else:
            state = FRESHNESS_STALE
        return {
            "state": state,
            "latest_observed_at": latest_value,
            "age_seconds": overall_age,
            "stale_after_seconds": threshold,
            "per_source": per_source,
        }

    def _unknowns(
        self,
        *,
        decision_state: str,
        decision_total: int | None,
        director_decision_state: str,
        director_decision_total: int | None,
        workforce_state: str,
        workforce_total: int | None,
        observation_state: str,
        observation_total: int | None,
        attempt_state: str,
        attempt_total: int | None,
        attempt_rows: list[dict[str, Any]],
        receipt_state: str,
        receipt_rows: list[dict[str, Any]],
        evidence_state: str,
        evidence_counts: Mapping[str, int | None],
        replay_state: str,
        chain_state: str,
    ) -> list[str]:
        unknowns: list[str] = []
        if decision_state == STATE_UNAVAILABLE:
            unknowns.append("governance_decisions_unavailable")
        elif decision_total is None:
            unknowns.append("governance_decision_total_unavailable")
        if director_decision_state == STATE_UNAVAILABLE:
            unknowns.append("director_decisions_unavailable")
        elif director_decision_total is None:
            unknowns.append("director_decision_total_unavailable")
        if workforce_state == STATE_UNAVAILABLE:
            unknowns.append("agent_workforce_events_unavailable")
        elif workforce_total is None:
            unknowns.append("workforce_event_total_unavailable")
        if observation_state == STATE_UNAVAILABLE:
            unknowns.append("director_observations_unavailable")
        elif observation_total is None:
            unknowns.append("director_observation_total_unavailable")
        if attempt_state == STATE_UNAVAILABLE:
            unknowns.append("provider_attempt_receipts_unavailable")
        elif attempt_total is None:
            unknowns.append("provider_attempt_total_unavailable")
        if receipt_state == STATE_UNAVAILABLE:
            unknowns.append("ai_receipt_journal_not_configured")
        if evidence_state == STATE_UNAVAILABLE:
            unknowns.append("evidence_graph_not_configured")
        elif any(value is None for value in evidence_counts.values()):
            unknowns.append("evidence_node_total_unavailable")
        if replay_state == STATE_UNAVAILABLE:
            unknowns.append("decision_replay_not_configured")
        if chain_state == STATE_UNAVAILABLE:
            unknowns.append("recovery_chains_not_configured")

        if any(_as_float(_payload_of(row).get("latency_ms")) is None for row in attempt_rows):
            unknowns.append("provider_attempt_latency_not_reported")
        if any(_payload_of(row).get("usage") is None for row in attempt_rows):
            unknowns.append("provider_attempt_usage_not_reported")
        if any(not _payload_of(row).get("attempted") for row in attempt_rows):
            unknowns.append("provider_attempt_fallback_list_not_persisted")
        if receipt_rows:
            unknowns.append("ai_receipt_timestamp_not_persisted")
            unknowns.append("ai_receipt_fallback_attempts_not_persisted")
            if any(row.get("usage") is None for row in receipt_rows):
                unknowns.append("ai_receipt_usage_not_reported")
        return unknowns

    @staticmethod
    def _provenance(sources: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "contract": CONTRACT,
            "schema_version": SCHEMA_VERSION,
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
            "sources": sorted(sources),
            "source_states": {name: value["state"] for name, value in sorted(sources.items())},
            "note": "Projection over existing records. No decision, governance, or execution path is invoked.",
        }

    # ── activity (evidence graph) ─────────────────────────────────────

    def activity(
        self,
        *,
        kind: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        order: str = "desc",
    ) -> dict[str, Any]:
        limit, offset = _bounded(limit, offset)
        if kind is not None and kind not in EVIDENCE_KINDS:
            raise ValueError(f"unsupported evidence kind: {kind}")
        direction = "desc" if str(order).lower() == "desc" else "asc"
        rows, state, detail = self._repo_page(
            self.repositories.evidence,
            "list_nodes",
            limit=limit,
            offset=offset,
            node_type=kind,
            since=since,
            until=until,
            order=direction,
        )
        total = self._repo_count(
            self.repositories.evidence,
            "count_nodes",
            node_type=kind,
            since=since,
            until=until,
        )
        items = [self._activity_item(row) for row in rows]
        return {
            "contract": CONTRACT,
            "workspace_id": self.workspace_id,
            "generated_at": _now(),
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
            "filters": {"kind": kind, "since": since, "until": until, "order": direction},
            "items": items,
            "page": _page(limit, offset, len(items), total),
            "source": self._source_descriptor(
                state=state,
                records=total if total is not None else (len(items) if state != STATE_UNAVAILABLE else None),
                latest_observed_at=_first_string(rows[0], ("created_at",)) if rows else None,
                detail=detail or "intelligence_evidence_nodes",
            ),
            "unknowns": [] if state != STATE_UNAVAILABLE else ["evidence_graph_not_configured"],
            "provenance": {
                "contract": CONTRACT,
                "advisory_only": True,
                "execution_authority": ADVISORY_AUTHORITY,
                "source": "intelligence_evidence_graph",
            },
        }

    def _activity_item(self, row: Mapping[str, Any]) -> dict[str, Any]:
        payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
        provenance = row.get("provenance") if isinstance(row.get("provenance"), Mapping) else {}
        return {
            "kind": row.get("node_type"),
            "id": row.get("node_id"),
            "occurred_at": row.get("created_at"),
            "title": _first_string(payload, ("title", "summary", "decision", "meaning", "action_type", "label", "kind")),
            "summary": _first_string(payload, ("rationale", "reason", "summary", "detail", "status", "meaning", "description")),
            "payload": redact_payload(payload),
            "provenance": redact_payload(provenance),
            "fingerprint": row.get("fingerprint"),
            "source": "intelligence_evidence_graph",
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
        }

    def node(self, node_id: str) -> dict[str, Any] | None:
        if self.repositories.evidence is None:
            raise SourceUnavailable("evidence_graph_not_configured")
        row = self.repositories.evidence.get_node(self.workspace_id, node_id)
        if row is None:
            return None
        edges = self.repositories.evidence.list_edges(self.workspace_id, node_id=node_id, limit=100)
        lineage: dict[str, Any] | None = None
        lineage_state = "NOT_APPLICABLE"
        if row.get("node_type") == "action_intent":
            try:
                graph = self.repositories.evidence.load_workspace(self.workspace_id)
                lineage = graph.validate_lineage(node_id)
                lineage_state = "VALID"
            except ValueError:
                lineage_state = "INCOMPLETE"
        return {
            "contract": CONTRACT,
            "workspace_id": self.workspace_id,
            "generated_at": _now(),
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
            "item": self._activity_item(row),
            "edges": redact_payload(edges),
            "lineage_state": lineage_state,
            "lineage": redact_payload(lineage) if lineage is not None else None,
        }

    # ── decision records ──────────────────────────────────────────────

    DECISION_SOURCES = ("council_decisions", "governance_decisions", "director_decisions")

    # ``council_decisions`` is the persisted table name. It is kept as the
    # canonical source key (and accepted as an alias) so stored rows and
    # existing callers keep working; ``governance_decisions`` is the name
    # callers should use now that the governance runtime is retired.
    _SOURCE_ALIASES = {"governance_decisions": "council_decisions"}

    def _decision_source_for(self, source: str) -> SupabaseTableSource | None:
        return self.director_decision_source if source == "director_decisions" else self.decision_source

    def decisions(
        self,
        *,
        source: str = "council_decisions",
        since: str | None = None,
        until: str | None = None,
        action_name: str | None = None,
        approved: bool | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit, offset = _bounded(limit, offset)
        source = (source or "governance_decisions").strip()
        source = self._SOURCE_ALIASES.get(source, source)
        if source not in self.DECISION_SOURCES:
            raise ValueError(f"unsupported decision source: {source}")
        filters: dict[str, Any] = {}
        if source == "council_decisions":
            if action_name:
                filters["action_name"] = action_name
            if approved is not None:
                filters["approved"] = approved
        elif action_name or approved is not None:
            raise ValueError("action_name/approved filters require council_decisions")
        rows, total, state, detail = self._table_page(
            self._decision_source_for(source),
            limit=limit,
            offset=offset,
            since=since,
            until=until,
            filters=filters,
        )
        items = [self._decision_item(row, source) for row in rows]
        return {
            "contract": CONTRACT,
            "workspace_id": self.workspace_id,
            "generated_at": _now(),
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
            "filters": {
                "source": source,
                "since": since,
                "until": until,
                "action_name": action_name,
                "approved": approved,
            },
            "items": items,
            "page": _page(limit, offset, len(items), total),
            "source": self._source_descriptor(
                state=state,
                records=_records(total, items, state),
                latest_observed_at=_first_string(
                    rows[0], ("created_at", "timestamp")
                )
                if rows
                else None,
                detail=detail or source,
            ),
            "unknowns": [] if state != STATE_UNAVAILABLE else [f"{source}_unavailable"],
            "provenance": {
                "contract": CONTRACT,
                "advisory_only": True,
                "execution_authority": ADVISORY_AUTHORITY,
                "source": source,
            },
        }

    def decision(self, decision_id: str, *, source: str = "governance_decisions") -> dict[str, Any] | None:
        source = (source or "governance_decisions").strip()
        source = self._SOURCE_ALIASES.get(source, source)
        if source not in self.DECISION_SOURCES:
            raise ValueError(f"unsupported decision source: {source}")
        decision_source = self._decision_source_for(source)
        if decision_source is None or not decision_source.configured:
            raise SourceUnavailable(f"{source}_unavailable")
        row = decision_source.get(self.workspace_id, value=decision_id)
        if row is None:
            return None
        return {
            "contract": CONTRACT,
            "workspace_id": self.workspace_id,
            "generated_at": _now(),
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
            "item": self._decision_item(row, source),
            "provenance": {
                "contract": CONTRACT,
                "source": source,
                "record_id": decision_id,
                "advisory_only": True,
                "execution_authority": ADVISORY_AUTHORITY,
            },
        }

    def _decision_item(self, row: Mapping[str, Any], source: str) -> dict[str, Any]:
        record_id = row.get("id") or row.get("decision_id")
        approved = row.get("approved")
        payload = row.get("payload")
        return {
            "kind": "decision",
            "id": str(record_id) if record_id is not None else None,
            "occurred_at": row.get("created_at") or row.get("timestamp"),
            "topic": row.get("topic"),
            "decision": row.get("decision"),
            "approved": approved if isinstance(approved, bool) else None,
            "action_name": row.get("action_name"),
            "decision_ref": row.get("decision_ref"),
            "payload": redact_payload(payload) if payload is not None else None,
            "source": source,
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
        }

    # ── cognition events (existing AI Brain evidence tables) ──────────

    COGNITION_SOURCES = ("agent_workforce_events", "director_observations")

    def _cognition_source_for(self, source: str) -> SupabaseTableSource | None:
        return self.observation_source if source == "director_observations" else self.workforce_source

    def cognition(
        self,
        *,
        source: str = "agent_workforce_events",
        event_type: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit, offset = _bounded(limit, offset)
        source = (source or "agent_workforce_events").strip()
        if source not in self.COGNITION_SOURCES:
            raise ValueError(f"unsupported cognition source: {source}")
        filters: dict[str, Any] = {}
        if source == "agent_workforce_events":
            if event_type:
                filters["event_type"] = event_type
        elif event_type:
            raise ValueError("event_type filter requires agent_workforce_events")
        rows, total, state, detail = self._table_page(
            self._cognition_source_for(source),
            limit=limit,
            offset=offset,
            since=since,
            until=until,
            filters=filters,
        )
        items = [self._cognition_item(row, source) for row in rows]
        return {
            "contract": CONTRACT,
            "workspace_id": self.workspace_id,
            "generated_at": _now(),
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
            "filters": {
                "source": source,
                "event_type": event_type,
                "since": since,
                "until": until,
            },
            "items": items,
            "page": _page(limit, offset, len(items), total),
            "source": self._source_descriptor(
                state=state,
                records=_records(total, items, state),
                latest_observed_at=_first_string(rows[0], ("occurred_at", "timestamp"))
                if rows
                else None,
                detail=detail or source,
            ),
            "unknowns": [] if state != STATE_UNAVAILABLE else [f"{source}_unavailable"],
            "provenance": {
                "contract": CONTRACT,
                "advisory_only": True,
                "execution_authority": ADVISORY_AUTHORITY,
                "source": source,
            },
        }

    def _cognition_item(self, row: Mapping[str, Any], source: str) -> dict[str, Any]:
        raw_payload = row.get("payload_json") if source == "agent_workforce_events" else row.get("payload")
        payload: Mapping[str, Any]
        if isinstance(raw_payload, Mapping):
            payload = raw_payload
        elif isinstance(raw_payload, str) and raw_payload.strip():
            try:
                parsed = json.loads(raw_payload)
            except ValueError:
                parsed = {"raw_payload": raw_payload}
            payload = parsed if isinstance(parsed, Mapping) else {"raw_payload": parsed}
        else:
            payload = {}
        return {
            "kind": "cognition_event",
            "id": row.get("event_id") or row.get("id"),
            "occurred_at": row.get("occurred_at") or row.get("timestamp"),
            "event_type": row.get("event_type"),
            "actor_type": row.get("actor_type"),
            "actor_id": row.get("actor_id"),
            "title": _first_string(payload, ("title", "summary", "event_type", "action", "kind")),
            "summary": _first_string(payload, ("summary", "detail", "reason", "status", "description", "message")),
            "payload": redact_payload(payload),
            "source": source,
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
        }

    # ── provider / model receipts ─────────────────────────────────────

    def receipts(
        self,
        *,
        status: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        source: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit, offset = _bounded(limit, offset)
        source = (source or "").strip() or None
        allowed_sources = {"director_collaboration_attempt_receipts", "ai_receipt_journal"}
        if source is not None and source not in allowed_sources:
            raise ValueError(f"unsupported receipt source: {source}")

        merged = source is None
        attempt_post_filter = source in (None, "director_collaboration_attempt_receipts") and status is not None
        if merged and offset + limit > MAX_LIMIT:
            raise ValueError("merged receipt pagination requires a source filter")
        if attempt_post_filter and offset + limit > MAX_LIMIT:
            raise ValueError("attempt status filtering requires offset + limit <= 200")

        items: list[dict[str, Any]] = []
        source_states: dict[str, str] = {}
        totals: list[int | None] = []

        if source in (None, "director_collaboration_attempt_receipts"):
            filters: dict[str, Any] = {}
            if provider:
                filters["provider"] = provider
            if model:
                filters["model"] = model
            post_paged = merged or attempt_post_filter
            rows, total, state, _ = self._table_page(
                self.attempt_source,
                limit=MAX_LIMIT if post_paged else limit,
                offset=0 if post_paged else offset,
                since=since,
                until=until,
                filters=filters,
            )
            source_states["director_collaboration_attempt_receipts"] = state
            # Status is derived from the persisted result payload, so the
            # database total cannot be filtered by it.
            totals.append(None if status is not None else total)
            items.extend(
                item
                for item in (self._attempt_item(row) for row in rows)
                if status is None or item["status"] == status
            )

        if source in (None, "ai_receipt_journal"):
            rows, state, _ = self._repo_page(
                self.repositories.receipts,
                "list_receipts",
                limit=MAX_LIMIT if merged else limit,
                offset=0 if merged else offset,
                status=status,
                provider=provider,
                model=model,
            )
            source_states["ai_receipt_journal"] = state
            totals.append(
                self._repo_count(
                    self.repositories.receipts,
                    "count_receipts",
                    status=status,
                    provider=provider,
                    model=model,
                )
            )
            items.extend(self._journal_item(row) for row in rows)

        items.sort(key=_receipt_sort_key)
        total = None if any(value is None for value in totals) else sum(value or 0 for value in totals)
        post_has_more: bool | None = None
        if merged or attempt_post_filter:
            matched = len(items)
            items = items[offset : offset + limit]
            post_has_more = matched > offset + len(items)
        if total is not None:
            has_more = offset + len(items) < total
        elif post_has_more is not None:
            has_more = post_has_more
        else:
            has_more = len(items) == limit and len(items) > 0

        unavailable = [name for name, value in source_states.items() if value == STATE_UNAVAILABLE]
        return {
            "contract": CONTRACT,
            "workspace_id": self.workspace_id,
            "generated_at": _now(),
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
            "filters": {
                "status": status,
                "provider": provider,
                "model": model,
                "source": source,
                "since": since,
                "until": until,
            },
            "items": items,
            "page": {
                "limit": limit,
                "offset": offset,
                "returned": len(items),
                "total": total,
                "has_more": has_more,
            },
            "source_states": source_states,
            "unknowns": [f"{name}_unavailable" for name in sorted(unavailable)],
            "provenance": {
                "contract": CONTRACT,
                "advisory_only": True,
                "execution_authority": ADVISORY_AUTHORITY,
                "sources": sorted(source_states),
                "note": "Provider/model/latency/usage values are reported only when persisted by the canonical receipt store.",
            },
        }

    @staticmethod
    def _attempt_status(row: Mapping[str, Any]) -> str:
        state = str(row.get("state") or "")
        payload = _payload_of(row)
        if state == "result_persisted":
            if not payload:
                return "unknown"
            return "succeeded" if payload.get("ok") is True else "failed"
        if state == "dispatching":
            return "in_progress"
        return "unknown"

    def _attempt_item(self, row: Mapping[str, Any]) -> dict[str, Any]:
        payload = _payload_of(row)
        attempted_value = payload.get("attempted")
        attempted = (
            [str(item) for item in attempted_value][:8]
            if isinstance(attempted_value, (list, tuple)) and attempted_value
            else None
        )
        fallback_attempts = max(0, len(attempted) - 1) if attempted else None
        latency_ms = _as_float(payload.get("latency_ms"))
        usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else None
        unknowns: list[str] = []
        if latency_ms is None:
            unknowns.append("latency_not_reported")
        if usage is None:
            unknowns.append("usage_not_reported")
        if attempted is None:
            unknowns.append("fallback_attempts_not_persisted")
        return {
            "receipt_id": row.get("attempt_id"),
            "kind": "provider_attempt",
            "source": "director_collaboration_attempt_receipts",
            "run_id": row.get("run_id"),
            "stage_key": row.get("stage_key"),
            "state": row.get("state"),
            "status": self._attempt_status(row),
            "provider": row.get("provider"),
            "model": row.get("model"),
            "provider_request_id": row.get("provider_request_id"),
            "error_code": row.get("error_code"),
            "started_at": row.get("started_at"),
            "completed_at": row.get("result_persisted_at"),
            "latency_ms": latency_ms,
            "usage": redact_payload(usage) if usage is not None else None,
            "finish_reason": payload.get("finish_reason"),
            "attempted": attempted,
            "fallback_attempts": fallback_attempts,
            "request_fingerprint": row.get("request_fingerprint"),
            "payload": redact_payload(payload) if payload else None,
            "unknowns": unknowns,
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
        }

    def _journal_item(self, row: Mapping[str, Any]) -> dict[str, Any]:
        usage = row.get("usage") if isinstance(row.get("usage"), Mapping) else None
        status = str(row.get("status") or STATE_UNKNOWN)
        unknowns = ["timestamp_not_persisted", "fallback_attempts_not_persisted"]
        if usage is None:
            unknowns.append("usage_not_reported")
        return {
            "receipt_id": row.get("receipt_fingerprint"),
            "kind": "ai_receipt",
            "source": "ai_receipt_journal",
            "state": None,
            "status": status,
            "provider": row.get("provider"),
            "model": row.get("model"),
            "correlation_id": row.get("correlation_id"),
            "provider_request_id": None,
            "error_code": redact_payload(row.get("error")),
            "started_at": None,
            "completed_at": None,
            "latency_ms": None,
            "usage": redact_payload(usage) if usage is not None else None,
            "finish_reason": row.get("finish_reason"),
            "attempted": None,
            "fallback_attempts": None,
            "request_fingerprint": row.get("request_fingerprint"),
            "structured_output": redact_payload(row.get("structured_output")),
            "raw_output_chars": row.get("raw_output_chars"),
            "unknowns": unknowns,
            "advisory_only": True,
            "execution_authority": ADVISORY_AUTHORITY,
        }

    # ── mind projection (additive GET /organism/mind section) ─────────

    def mind_projection(self, *, limit: int = 20) -> dict[str, Any]:
        limit, _ = _bounded(limit, 0)
        council = self.decisions(source="council_decisions", limit=limit, offset=0)
        director = self.decisions(source="director_decisions", limit=limit, offset=0)
        decision_rows = [
            _mind_row(item, "decision", "decision_id")
            for item in council["items"] + director["items"]
        ]

        workforce = self.cognition(source="agent_workforce_events", limit=limit, offset=0)
        observations = self.cognition(source="director_observations", limit=limit, offset=0)
        events = [
            _mind_row(item, "event", "event_id")
            for item in workforce["items"] + observations["items"]
        ]

        evidence_rows, evidence_state, _ = self._repo_page(
            self.repositories.evidence,
            "list_nodes",
            limit=limit,
            offset=0,
            order="desc",
        )
        proposals: list[dict[str, Any]] = []
        conditions: list[dict[str, Any]] = []
        for row in evidence_rows:
            item = self._activity_item(row)
            kind = item["kind"]
            if kind == "decision":
                decision_rows.append(_mind_row(item, "decision", "decision_id"))
            elif kind == "recommendation":
                proposals.append(_mind_row(item, "proposal", "proposal_id"))
            elif kind == "signal":
                conditions.append(_mind_row(item, "condition", "condition_id"))
            else:
                events.append(_mind_row(item, "event", "event_id"))

        sources = {
            "council_decisions": council["source"]["state"],
            "director_decisions": director["source"]["state"],
            "agent_workforce_events": workforce["source"]["state"],
            "director_observations": observations["source"]["state"],
            "evidence_graph": evidence_state,
        }
        unknowns: list[str] = []
        for name in (
            "council_decisions",
            "director_decisions",
            "agent_workforce_events",
            "director_observations",
        ):
            if sources[name] == STATE_UNAVAILABLE:
                unknowns.append(f"{name}_unavailable")
        if evidence_state == STATE_UNAVAILABLE:
            unknowns.append("evidence_graph_not_configured")
        return {
            "decisions": decision_rows,
            "proposals": proposals,
            "conditions": conditions,
            "events": events,
            "sources": sources,
            "unknowns": unknowns,
            "provenance": {
                "contract": CONTRACT,
                "advisory_only": True,
                "execution_authority": ADVISORY_AUTHORITY,
                "sources": [
                    "council_decisions",
                    "director_decisions",
                    "agent_workforce_events",
                    "director_observations",
                    "intelligence_evidence_graph",
                ],
            },
        }


def _payload_of(row: Mapping[str, Any]) -> dict[str, Any]:
    value = row.get("result_payload")
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _records(total: int | None, rows: list[dict[str, Any]], state: str) -> int | None:
    if total is not None:
        return total
    return len(rows) if state != STATE_UNAVAILABLE else None


def _page(limit: int, offset: int, returned: int, total: int | None) -> dict[str, Any]:
    return {
        "limit": limit,
        "offset": offset,
        "returned": returned,
        "total": total,
        "has_more": (offset + returned < total) if total is not None else False,
    }


def _receipt_sort_key(item: Mapping[str, Any]) -> tuple[int, float, str]:
    timestamp = _parse_time(item.get("completed_at") or item.get("started_at"))
    # Records without a persisted timestamp sort last, deterministically.
    if timestamp is None:
        return (1, 0.0, str(item.get("receipt_id") or ""))
    return (0, -timestamp.timestamp(), str(item.get("receipt_id") or ""))


def _mind_row(item: Mapping[str, Any], category: str, id_key: str) -> dict[str, Any]:
    record_id = item.get("id")
    payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
    title = (
        item.get("title")
        or item.get("topic")
        or item.get("decision")
        or _first_string(payload, ("title", "summary", "decision", "action", "kind"))
        or item.get("event_type")
    )
    detail = (
        item.get("summary")
        or item.get("decision")
        or item.get("status")
        or _first_string(payload, ("summary", "detail", "reason", "status", "description", "message"))
    )
    occurred_at = item.get("occurred_at")
    return {
        "id": record_id,
        id_key: record_id,
        "category": category,
        "event_name": f"intelligence.{category}",
        "title": title,
        "summary": detail,
        "description": detail,
        "status": item.get("status"),
        "occurred_at": occurred_at,
        "created_at": occurred_at,
        "source": item.get("source"),
        "provenance": item.get("provenance"),
        "advisory_only": True,
        "execution_authority": ADVISORY_AUTHORITY,
    }


__all__ = [
    "CONTRACT",
    "SCHEMA_VERSION",
    "EVIDENCE_KINDS",
    "STATE_OBSERVED",
    "STATE_EMPTY",
    "STATE_UNAVAILABLE",
    "STATE_UNKNOWN",
    "BrainRepositories",
    "SupabaseTableSource",
    "SourceUnavailable",
    "IntelligenceBrainReadModel",
    "redact_payload",
    "intelligence_store_path",
    "get_brain_repositories",
    "build_default_brain_model",
]
