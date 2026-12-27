"""PostgreSQL/Supabase adapters for the Phase 5 intelligence stores.

The canonical Phase 5 repositories were SQLite-only. A local file is not
durable on an ephemeral filesystem and is not shared between instances, so the
AI Brain reported the evidence graph, AI receipt journal, decision replay and
chain recovery sources as ``UNAVAILABLE`` in production.

These adapters expose the same method contracts as the SQLite repositories and
use the existing server-side service-role Supabase client. They never create
decisions, evaluate governance, admit ActionIntents, dispatch missions or call
the Action Kernel. They only append and read the records that existing
producers and replay verifiers already own.

Storage contract: ``migrations/232_intelligence_brain_durable_stores.sql``.
Every read is workspace-scoped. Every write carries the workspace identity and
the database re-validates it (evidence edges use composite foreign keys; the
evidence snapshot RPC validates both endpoints atomically).
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from services.ai_provider import AIReceipt, AIUsage
from services.intelligence_ai_chain_recovery import (
    SCHEMA as AI_CHAIN_SCHEMA,
    AIChainManifest,
    RecoveredAIChain,
)
from services.intelligence_ai_fabric import (
    SCHEMA_VERSION as AI_FABRIC_SCHEMA,
    AIReceiptEvidence,
    interpretation_semantic_fingerprint,
    receipt_fingerprint,
)
from services.intelligence_decision_engine import (
    IntelligenceDecisionResult,
    decision_semantic_fingerprint,
)
from services.intelligence_decision_replay import (
    SCHEMA as DECISION_REPLAY_SCHEMA,
    DecisionReplaySnapshot,
)
from services.intelligence_evidence_graph import (
    SCHEMA_VERSION as EVIDENCE_SCHEMA,
    IntelligenceEvidenceGraph,
)

EVIDENCE_NODES_TABLE = "intelligence_evidence_nodes"
EVIDENCE_EDGES_TABLE = "intelligence_evidence_edges"
AI_RECEIPTS_TABLE = "ai_receipts"
DECISION_REPLAYS_TABLE = "intelligence_decision_replays"
AI_CHAIN_MANIFESTS_TABLE = "intelligence_ai_chain_manifests"

APPEND_EVIDENCE_SNAPSHOT_RPC = "intelligence_append_evidence_snapshot"

EVIDENCE_NODE_COLUMNS = (
    "node_id,node_type,workspace_id,payload,provenance,created_at,"
    "schema_version,fingerprint"
)
EVIDENCE_EDGE_COLUMNS = (
    "edge_id,source_node_id,target_node_id,source_type,target_type,"
    "workspace_id,relation,created_at,schema_version"
)
AI_RECEIPT_LIST_COLUMNS = (
    "position,receipt_fingerprint,provider,model,correlation_id,"
    "request_fingerprint,status,receipt_json"
)
DECISION_REPLAY_LIST_COLUMNS = (
    "position,replay_id,workspace_id,decision_fingerprint,"
    "learning_context_id,ai_receipt_fingerprint,ai_provider,ai_model,"
    "ai_correlation_id,ai_request_fingerprint,ai_status,"
    "ai_interpretation_semantic_fingerprint,decision,recommendation,"
    "interpretation"
)


class IntelligencePostgresError(RuntimeError):
    """The durable Postgres store is unavailable or returned an unusable row."""


# ── serialization helpers ─────────────────────────────────────────────────


def _rows(result: Any) -> list[dict[str, Any]]:
    return [row for row in (getattr(result, "data", None) or []) if isinstance(row, dict)]


def _exact_count(result: Any) -> int | None:
    value = getattr(result, "count", None)
    return int(value) if isinstance(value, int) else None


def _as_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return list(parsed) if isinstance(parsed, list) else []
    return []


def _is_unique_violation(exc: Exception, conflict_column: str) -> bool:
    text = str(exc).lower()
    if not ("23505" in text or "duplicate" in text or "unique" in text):
        return False
    # When the driver names the violated key, only swallow a conflict on the
    # idempotency key this call targets. A conflict on another unique column
    # must propagate exactly as SQLite would.
    if "key (" in text:
        # Postgres reports composite conflict targets as "Key (a, b)" while
        # PostgREST accepts the same target as "a,b".
        normalized_text = text.replace(" ", "")
        normalized_columns = conflict_column.lower().replace(" ", "")
        return normalized_columns in normalized_text
    return True


def _fp(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _node_fingerprint(node: Any) -> str:
    return str(node.to_dict()["fingerprint"])


class _PostgresRepository:
    """Shared client handling. The service-role client is injected, never built."""

    def __init__(self, client: Any) -> None:
        if client is None:
            raise ValueError("supabase service client is required")
        self._db = client

    def close(self) -> None:
        # The service client is a process-wide singleton; this adapter owns no
        # connection of its own, so close is intentionally a no-op.
        return None

    def _append_ignore(self, table: str, row: Mapping[str, Any], conflict_column: str) -> None:
        """Insert a row idempotently, preserving ON CONFLICT DO NOTHING semantics."""
        try:
            self._db.table(table).upsert(
                dict(row), on_conflict=conflict_column, ignore_duplicates=True
            ).execute()
            return
        except TypeError:
            # Older supabase-py without ignore_duplicates. A unique violation is
            # the same outcome as ON CONFLICT DO NOTHING.
            try:
                self._db.table(table).insert(dict(row)).execute()
                return
            except Exception as exc:  # noqa: BLE001
                if _is_unique_violation(exc, conflict_column):
                    return
                raise
        except Exception as exc:  # noqa: BLE001
            if _is_unique_violation(exc, conflict_column):
                return
            raise


# ── evidence graph ────────────────────────────────────────────────────────


class PostgresIntelligenceEvidenceRepository(_PostgresRepository):
    """Append-only evidence graph nodes and edges backed by PostgreSQL."""

    def append_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        if snapshot.get("schema_version") != EVIDENCE_SCHEMA:
            raise ValueError("unsupported evidence graph schema")
        nodes = [dict(node) for node in snapshot.get("nodes", [])]
        edges = [dict(edge) for edge in snapshot.get("edges", [])]
        for item in (*nodes, *edges):
            if not str(item.get("workspace_id") or "").strip():
                raise ValueError("workspace_id is required")
        # One transactional RPC: nodes then edges, idempotent on node_id/edge_id,
        # with database-side workspace identity validation for both edge ends.
        self._db.rpc(
            APPEND_EVIDENCE_SNAPSHOT_RPC,
            {"p_nodes": nodes, "p_edges": edges},
        ).execute()

    def _node_query(
        self,
        workspace_id: str,
        *,
        node_type: str | None = None,
        since: str | None = None,
        until: str | None = None,
        columns: str = EVIDENCE_NODE_COLUMNS,
        count: str | None = None,
    ) -> Any:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        if count is None:
            query = self._db.table(EVIDENCE_NODES_TABLE).select(columns)
        else:
            query = self._db.table(EVIDENCE_NODES_TABLE).select(columns, count=count)
        query = query.eq("workspace_id", workspace_id)
        if node_type:
            query = query.eq("node_type", node_type)
        if since:
            query = query.gte("created_at", since)
        if until:
            query = query.lte("created_at", until)
        return query

    @staticmethod
    def _node_row(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "node_id": row["node_id"],
            "node_type": row["node_type"],
            "workspace_id": row["workspace_id"],
            "payload": _as_mapping(row.get("payload")),
            "provenance": _as_mapping(row.get("provenance")),
            "created_at": row["created_at"],
            "schema_version": row["schema_version"],
            "fingerprint": row["fingerprint"],
        }

    def load_workspace(self, workspace_id: str) -> IntelligenceEvidenceGraph:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        graph = IntelligenceEvidenceGraph()
        nodes = _rows(
            self._node_query(workspace_id)
            .order("created_at", desc=False)
            .order("node_id", desc=False)
            .execute()
        )
        for row in nodes:
            if row.get("workspace_id") != workspace_id:
                raise PermissionError("evidence node is outside workspace scope")
            graph.add_node(
                node_type=row["node_type"],
                workspace_id=row["workspace_id"],
                payload=_as_mapping(row.get("payload")),
                provenance=_as_mapping(row.get("provenance")),
                node_id=row["node_id"],
                created_at=row["created_at"],
            )
            loaded = graph.get_node(row["node_id"])
            if loaded.to_dict()["fingerprint"] != row["fingerprint"]:
                raise ValueError("stored evidence node fingerprint mismatch")

        edges = _rows(
            self._db.table(EVIDENCE_EDGES_TABLE)
            .select(EVIDENCE_EDGE_COLUMNS)
            .eq("workspace_id", workspace_id)
            .order("created_at", desc=False)
            .order("edge_id", desc=False)
            .execute()
        )
        for row in edges:
            if row.get("workspace_id") != workspace_id:
                raise PermissionError("evidence edge is outside workspace scope")
            graph.link(
                row["source_node_id"], row["target_node_id"], relation=row["relation"]
            )
        return graph

    def project_action_intents(self, workspace_id: str) -> list[dict[str, Any]]:
        graph = self.load_workspace(workspace_id)
        rows = _rows(
            self._node_query(workspace_id, node_type="action_intent")
            .order("created_at", desc=False)
            .order("node_id", desc=False)
            .execute()
        )
        return [graph.validate_lineage(row["node_id"]) for row in rows]

    def list_nodes(
        self,
        workspace_id: str,
        *,
        node_type: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 50,
        offset: int = 0,
        order: str = "desc",
    ) -> list[dict[str, Any]]:
        if limit < 1 or offset < 0:
            raise ValueError("limit must be >= 1 and offset must be >= 0")
        descending = str(order).lower() == "desc"
        rows = _rows(
            self._node_query(
                workspace_id, node_type=node_type, since=since, until=until
            )
            .order("created_at", desc=descending)
            .order("node_id", desc=descending)
            .range(offset, offset + limit - 1)
            .execute()
        )
        return [self._node_row(row) for row in rows]

    def count_nodes(
        self,
        workspace_id: str,
        *,
        node_type: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> int:
        result = self._node_query(
            workspace_id,
            node_type=node_type,
            since=since,
            until=until,
            columns="node_id",
            count="exact",
        ).execute()
        count = _exact_count(result)
        if count is None:
            raise IntelligencePostgresError("evidence node count unavailable")
        return count

    def get_node(self, workspace_id: str, node_id: str) -> dict[str, Any] | None:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        rows = _rows(
            self._db.table(EVIDENCE_NODES_TABLE)
            .select(EVIDENCE_NODE_COLUMNS)
            .eq("workspace_id", workspace_id)
            .eq("node_id", node_id)
            .limit(1)
            .execute()
        )
        if not rows:
            return None
        if rows[0].get("workspace_id") != workspace_id:
            raise PermissionError("evidence node is outside workspace scope")
        return self._node_row(rows[0])

    def list_edges(
        self,
        workspace_id: str,
        *,
        node_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        if limit < 1 or offset < 0:
            raise ValueError("limit must be >= 1 and offset must be >= 0")
        query = (
            self._db.table(EVIDENCE_EDGES_TABLE)
            .select(EVIDENCE_EDGE_COLUMNS)
            .eq("workspace_id", workspace_id)
        )
        if node_id:
            query = query.or_(
                f"source_node_id.eq.{node_id},target_node_id.eq.{node_id}"
            )
        rows = _rows(
            query.order("created_at", desc=True)
            .order("edge_id", desc=True)
            .range(offset, offset + limit - 1)
            .execute()
        )
        for row in rows:
            if row.get("workspace_id") != workspace_id:
                raise PermissionError("evidence edge is outside workspace scope")
        return [dict(row) for row in rows]


# ── AI receipt journal ────────────────────────────────────────────────────


class PostgresAIReceiptRepository(_PostgresRepository):
    """Append-only AI receipt journal backed by PostgreSQL."""

    def append(self, receipt: AIReceipt, *, workspace_id: str) -> AIReceiptEvidence:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        fingerprint = receipt_fingerprint(receipt)
        evidence = AIReceiptEvidence(
            receipt_fingerprint=fingerprint,
            provider=receipt.provider,
            model=receipt.model,
            correlation_id=receipt.correlation_id,
            request_fingerprint=receipt.request_fingerprint,
            status=receipt.status,
            workspace_id=workspace_id,
        )
        self._append_ignore(
            AI_RECEIPTS_TABLE,
            {
                "receipt_fingerprint": fingerprint,
                "workspace_id": workspace_id,
                "provider": receipt.provider,
                "model": receipt.model,
                "correlation_id": receipt.correlation_id,
                "request_fingerprint": receipt.request_fingerprint,
                "status": receipt.status,
                "receipt_json": json.dumps(receipt.to_dict(), sort_keys=True),
                "schema_version": AI_FABRIC_SCHEMA,
            },
            "workspace_id,receipt_fingerprint",
        )
        return evidence

    def _receipt_row(self, fingerprint: str, *, workspace_id: str) -> dict[str, Any]:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        rows = _rows(
            self._db.table(AI_RECEIPTS_TABLE)
            .select(
                "receipt_fingerprint,workspace_id,provider,model,correlation_id,"
                "request_fingerprint,status,receipt_json,schema_version"
            )
            .eq("receipt_fingerprint", fingerprint)
            .eq("workspace_id", workspace_id)
            .limit(1)
            .execute()
        )
        if not rows:
            raise PermissionError("AI receipt is absent or outside workspace scope")
        if rows[0].get("workspace_id") != workspace_id:
            raise PermissionError("AI receipt is absent or outside workspace scope")
        return rows[0]

    def get_receipt(self, fingerprint: str, *, workspace_id: str) -> AIReceipt:
        row = self._receipt_row(fingerprint, workspace_id=workspace_id)
        value = _as_mapping(row.get("receipt_json"))
        if not value:
            raise IntelligencePostgresError("stored AI receipt JSON is unreadable")
        usage = value.get("usage")
        receipt = AIReceipt(
            status=value["status"],
            provider=value["provider"],
            model=value["model"],
            raw_output=value["raw_output"],
            structured_output=value.get("structured_output"),
            usage=AIUsage(**usage) if usage else None,
            correlation_id=value["correlation_id"],
            request_fingerprint=value["request_fingerprint"],
            error=value.get("error"),
            finish_reason=value.get("finish_reason"),
        )
        if receipt_fingerprint(receipt) != fingerprint:
            raise ValueError("stored AI receipt fingerprint mismatch")
        denormalized = {
            "provider": row["provider"],
            "model": row["model"],
            "correlation_id": row["correlation_id"],
            "request_fingerprint": row["request_fingerprint"],
            "status": row["status"],
        }
        actual = {
            "provider": receipt.provider,
            "model": receipt.model,
            "correlation_id": receipt.correlation_id,
            "request_fingerprint": receipt.request_fingerprint,
            "status": receipt.status,
        }
        if denormalized != actual:
            raise ValueError("stored AI receipt metadata mismatch")
        return receipt

    def get(self, fingerprint: str, *, workspace_id: str) -> AIReceiptEvidence:
        receipt = self.get_receipt(fingerprint, workspace_id=workspace_id)
        return AIReceiptEvidence(
            receipt_fingerprint=fingerprint,
            provider=receipt.provider,
            model=receipt.model,
            correlation_id=receipt.correlation_id,
            request_fingerprint=receipt.request_fingerprint,
            status=receipt.status,
            workspace_id=workspace_id,
            schema_version=AI_FABRIC_SCHEMA,
        )

    def _receipt_query(
        self,
        workspace_id: str,
        status: str | None,
        provider: str | None,
        model: str | None,
        *,
        columns: str = AI_RECEIPT_LIST_COLUMNS,
        count: str | None = None,
    ) -> Any:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        if count is None:
            query = self._db.table(AI_RECEIPTS_TABLE).select(columns)
        else:
            query = self._db.table(AI_RECEIPTS_TABLE).select(columns, count=count)
        query = query.eq("workspace_id", workspace_id)
        if status:
            query = query.eq("status", status)
        if provider:
            query = query.eq("provider", provider)
        if model:
            query = query.eq("model", model)
        return query

    def list_receipts(
        self,
        *,
        workspace_id: str,
        status: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if limit < 1 or offset < 0:
            raise ValueError("limit must be >= 1 and offset must be >= 0")
        rows = _rows(
            self._receipt_query(workspace_id, status, provider, model)
            .order("position", desc=True)
            .range(offset, offset + limit - 1)
            .execute()
        )
        projected: list[dict[str, Any]] = []
        for row in rows:
            value = _as_mapping(row.get("receipt_json"))
            raw_output = value.get("raw_output") or ""
            projected.append(
                {
                    "position": row["position"],
                    "receipt_fingerprint": row["receipt_fingerprint"],
                    "provider": row["provider"],
                    "model": row["model"],
                    "correlation_id": row["correlation_id"],
                    "request_fingerprint": row["request_fingerprint"],
                    "status": row["status"],
                    "finish_reason": value.get("finish_reason"),
                    "usage": value.get("usage"),
                    "error": value.get("error"),
                    "structured_output": value.get("structured_output"),
                    "raw_output_chars": len(raw_output),
                }
            )
        return projected

    def count_receipts(
        self,
        *,
        workspace_id: str,
        status: str | None = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> int:
        result = self._receipt_query(
            workspace_id,
            status,
            provider,
            model,
            columns="receipt_fingerprint",
            count="exact",
        ).execute()
        count = _exact_count(result)
        if count is None:
            raise IntelligencePostgresError("AI receipt count unavailable")
        return count


# ── decision replay ───────────────────────────────────────────────────────


class PostgresIntelligenceDecisionReplayRepository(_PostgresRepository):
    """Durable decision snapshots with deterministic replay verification."""

    def capture(
        self,
        *,
        graph: IntelligenceEvidenceGraph,
        result: IntelligenceDecisionResult,
    ) -> DecisionReplaySnapshot:
        decision = result.decision.to_dict()
        recommendation = result.recommendation.to_dict()
        interpretation_id = str(decision["provenance"].get("interpretation_node_id") or "")
        if not interpretation_id:
            raise ValueError("decision interpretation identity is required")
        interpretation = graph.get_node(interpretation_id).to_dict()
        if decision["workspace_id"] != recommendation["workspace_id"]:
            raise ValueError("decision/recommendation workspace mismatch")
        provenance = recommendation["provenance"]
        ai_keys = (
            "ai_receipt_fingerprint",
            "ai_interpretation_semantic_fingerprint",
            "ai_provider",
            "ai_model",
            "ai_correlation_id",
            "ai_request_fingerprint",
            "ai_status",
        )
        ai_values = {key: provenance.get(key) for key in ai_keys}
        decision_fingerprint = str(provenance.get("decision_fingerprint") or "")
        if not decision_fingerprint:
            raise ValueError("decision fingerprint is required")
        if decision["provenance"].get("decision_fingerprint") != decision_fingerprint:
            raise ValueError("decision fingerprint provenance mismatch")
        snapshot = graph.snapshot()
        ids = {node["node_id"] for node in snapshot["nodes"]}
        if decision["node_id"] not in ids or recommendation["node_id"] not in ids:
            raise ValueError("decision is not present in supplied evidence graph")
        reconstructed = decision_semantic_fingerprint(
            policy_id=str(provenance.get("learning_use_policy_id") or ""),
            workspace_id=decision["workspace_id"],
            learning_use_mode=str(provenance.get("learning_use_mode") or ""),
            learning_context_id=provenance.get("learning_context_id"),
            learning_source_fingerprints=tuple(provenance.get("learning_source_fingerprints", [])),
            ai_provenance={key: ai_values[key] for key in ai_values},
            interpretation=interpretation,
            decision=decision["payload"],
            recommendation=recommendation["payload"],
        )
        if reconstructed != decision_fingerprint:
            raise ValueError("decision semantic fingerprint mismatch")
        replay_id = (
            "idr_"
            + _fp(
                {
                    "workspace_id": decision["workspace_id"],
                    "decision_fingerprint": decision_fingerprint,
                }
            )[:24]
        )
        row = DecisionReplaySnapshot(
            replay_id=replay_id,
            workspace_id=decision["workspace_id"],
            decision_fingerprint=decision_fingerprint,
            learning_context_id=provenance.get("learning_context_id"),
            learning_source_fingerprints=tuple(provenance.get("learning_source_fingerprints", [])),
            ai_receipt_fingerprint=ai_values["ai_receipt_fingerprint"],
            ai_provider=ai_values["ai_provider"],
            ai_model=ai_values["ai_model"],
            ai_correlation_id=ai_values["ai_correlation_id"],
            ai_request_fingerprint=ai_values["ai_request_fingerprint"],
            ai_status=ai_values["ai_status"],
            ai_interpretation_semantic_fingerprint=ai_values[
                "ai_interpretation_semantic_fingerprint"
            ],
            decision=decision,
            recommendation=recommendation,
            interpretation=interpretation,
        )
        self._append_ignore(
            DECISION_REPLAYS_TABLE,
            {
                "replay_id": row.replay_id,
                "workspace_id": row.workspace_id,
                "decision_fingerprint": row.decision_fingerprint,
                "learning_context_id": row.learning_context_id,
                "learning_source_fingerprints": list(row.learning_source_fingerprints),
                "ai_receipt_fingerprint": row.ai_receipt_fingerprint,
                "ai_provider": row.ai_provider,
                "ai_model": row.ai_model,
                "ai_correlation_id": row.ai_correlation_id,
                "ai_request_fingerprint": row.ai_request_fingerprint,
                "ai_status": row.ai_status,
                "ai_interpretation_semantic_fingerprint": row.ai_interpretation_semantic_fingerprint,
                "decision": row.decision,
                "recommendation": row.recommendation,
                "interpretation": row.interpretation,
                "schema_version": DECISION_REPLAY_SCHEMA,
            },
            "decision_fingerprint",
        )
        return row

    def replay(
        self,
        replay_id: str,
        *,
        current_learning_context: Mapping[str, Any] | None = None,
        ai_receipt_repository: Any | None = None,
        workspace_id: str | None = None,
    ) -> DecisionReplaySnapshot:
        rows = _rows(
            self._db.table(DECISION_REPLAYS_TABLE)
            .select("*")
            .eq("replay_id", replay_id)
            .limit(1)
            .execute()
        )
        if not rows:
            raise KeyError(replay_id)
        row = rows[0]
        source_fps = tuple(str(value) for value in _as_list(row.get("learning_source_fingerprints")))
        interpretation = _as_mapping(row.get("interpretation"))
        decision = _as_mapping(row.get("decision"))
        recommendation = _as_mapping(row.get("recommendation"))
        ai_provenance = {
            "ai_receipt_fingerprint": row.get("ai_receipt_fingerprint"),
            "ai_interpretation_semantic_fingerprint": row.get(
                "ai_interpretation_semantic_fingerprint"
            ),
            "ai_provider": row.get("ai_provider"),
            "ai_model": row.get("ai_model"),
            "ai_correlation_id": row.get("ai_correlation_id"),
            "ai_request_fingerprint": row.get("ai_request_fingerprint"),
            "ai_status": row.get("ai_status"),
        }
        if (
            ai_receipt_repository is not None
            and row.get("ai_receipt_fingerprint")
            and row.get("ai_interpretation_semantic_fingerprint")
        ):
            receipt_for_semantic_check = ai_receipt_repository.get_receipt(
                row["ai_receipt_fingerprint"], workspace_id=row["workspace_id"]
            )
            expected_ai_semantic = interpretation_semantic_fingerprint(
                receipt=receipt_for_semantic_check, workspace_id=row["workspace_id"]
            )
            if expected_ai_semantic != row["ai_interpretation_semantic_fingerprint"]:
                raise ValueError(
                    "historical decision replay interpretation semantic mismatch"
                )
        reconstructed = decision_semantic_fingerprint(
            policy_id=str(
                _as_mapping(recommendation.get("provenance")).get(
                    "learning_use_policy_id"
                )
                or ""
            ),
            workspace_id=row["workspace_id"],
            learning_use_mode=str(
                _as_mapping(recommendation.get("provenance")).get("learning_use_mode")
                or ""
            ),
            learning_context_id=row.get("learning_context_id"),
            learning_source_fingerprints=source_fps,
            ai_provenance=ai_provenance,
            interpretation=interpretation,
            decision=decision["payload"],
            recommendation=recommendation["payload"],
        )
        if reconstructed != row["decision_fingerprint"]:
            raise ValueError("historical decision semantic fingerprint mismatch")
        if workspace_id is not None and workspace_id != row["workspace_id"]:
            raise PermissionError("decision replay workspace mismatch")
        if ai_receipt_repository is not None and row.get("ai_receipt_fingerprint"):
            receipt = ai_receipt_repository.get_receipt(
                row["ai_receipt_fingerprint"], workspace_id=row["workspace_id"]
            )
            expected = {
                "provider": row.get("ai_provider"),
                "model": row.get("ai_model"),
                "correlation_id": row.get("ai_correlation_id"),
                "request_fingerprint": row.get("ai_request_fingerprint"),
                "status": row.get("ai_status"),
            }
            actual = {
                "provider": receipt.provider,
                "model": receipt.model,
                "correlation_id": receipt.correlation_id,
                "request_fingerprint": receipt.request_fingerprint,
                "status": receipt.status,
            }
            if actual != expected:
                raise ValueError("historical decision replay AI receipt identity mismatch")
            if row.get("ai_interpretation_semantic_fingerprint"):
                expected_semantic = interpretation_semantic_fingerprint(
                    receipt=receipt, workspace_id=row["workspace_id"]
                )
                if expected_semantic != row["ai_interpretation_semantic_fingerprint"]:
                    raise ValueError(
                        "historical decision replay interpretation semantic mismatch"
                    )
            if receipt.status != "succeeded":
                raise ValueError(
                    "historical decision replay requires the original successful AI receipt"
                )
        if current_learning_context is not None:
            current_id = current_learning_context.get("context_id")
            current_fps = tuple(current_learning_context.get("source_fingerprints", []))
            if current_id != row.get("learning_context_id") or current_fps != source_fps:
                raise ValueError(
                    "historical decision replay cannot use a different learning context"
                )
        return DecisionReplaySnapshot(
            replay_id=row["replay_id"],
            workspace_id=row["workspace_id"],
            decision_fingerprint=row["decision_fingerprint"],
            learning_context_id=row.get("learning_context_id"),
            learning_source_fingerprints=source_fps,
            ai_receipt_fingerprint=row.get("ai_receipt_fingerprint"),
            ai_provider=row.get("ai_provider"),
            ai_model=row.get("ai_model"),
            ai_correlation_id=row.get("ai_correlation_id"),
            ai_request_fingerprint=row.get("ai_request_fingerprint"),
            ai_status=row.get("ai_status"),
            ai_interpretation_semantic_fingerprint=row.get(
                "ai_interpretation_semantic_fingerprint"
            ),
            decision=decision,
            recommendation=recommendation,
            interpretation=interpretation,
        )

    def list_replays(
        self,
        workspace_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        if limit < 1 or offset < 0:
            raise ValueError("limit must be >= 1 and offset must be >= 0")
        rows = _rows(
            self._db.table(DECISION_REPLAYS_TABLE)
            .select(DECISION_REPLAY_LIST_COLUMNS)
            .eq("workspace_id", workspace_id)
            .order("position", desc=True)
            .range(offset, offset + limit - 1)
            .execute()
        )
        return [
            {
                "position": row["position"],
                "replay_id": row["replay_id"],
                "workspace_id": row["workspace_id"],
                "decision_fingerprint": row["decision_fingerprint"],
                "learning_context_id": row.get("learning_context_id"),
                "ai_receipt_fingerprint": row.get("ai_receipt_fingerprint"),
                "ai_provider": row.get("ai_provider"),
                "ai_model": row.get("ai_model"),
                "ai_correlation_id": row.get("ai_correlation_id"),
                "ai_request_fingerprint": row.get("ai_request_fingerprint"),
                "ai_status": row.get("ai_status"),
                "ai_interpretation_semantic_fingerprint": row.get(
                    "ai_interpretation_semantic_fingerprint"
                ),
                "decision": _as_mapping(row.get("decision")),
                "recommendation": _as_mapping(row.get("recommendation")),
                "interpretation": _as_mapping(row.get("interpretation")),
            }
            for row in rows
        ]

    def count_replays(self, workspace_id: str) -> int:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        result = (
            self._db.table(DECISION_REPLAYS_TABLE)
            .select("replay_id", count="exact")
            .eq("workspace_id", workspace_id)
            .execute()
        )
        count = _exact_count(result)
        if count is None:
            raise IntelligencePostgresError("decision replay count unavailable")
        return count


# ── AI chain recovery ─────────────────────────────────────────────────────


class PostgresIntelligenceAIChainRecoveryRepository(_PostgresRepository):
    """Durable manifest binding AI receipt evidence to its historical decision."""

    def capture(
        self,
        *,
        graph: IntelligenceEvidenceGraph,
        decision_replay: Any,
        decision_replay_id: str,
        ai_receipt_repository: Any,
        workspace_id: str,
    ) -> AIChainManifest:
        from services.intelligence_ai_fabric import AIReceiptReplayVerifier

        snapshot = decision_replay.replay(
            decision_replay_id,
            ai_receipt_repository=ai_receipt_repository,
            workspace_id=workspace_id,
        )
        decision = graph.get_node(snapshot.decision["node_id"])
        recommendation = graph.get_node(snapshot.recommendation["node_id"])
        interpretation_id = str(decision.provenance.get("interpretation_node_id") or "")
        interpretation = graph.get_node(interpretation_id)
        signal_id = str(interpretation.provenance.get("signal_node_id") or "")
        signal = graph.get_node(signal_id)
        if any(
            node.workspace_id != workspace_id
            for node in (signal, interpretation, decision, recommendation)
        ):
            raise PermissionError("AI chain workspace mismatch")
        if snapshot.ai_receipt_fingerprint != interpretation.provenance.get(
            "ai_receipt_fingerprint"
        ):
            raise ValueError("AI chain receipt identity mismatch")
        interpretation_semantic = str(
            interpretation.provenance.get("ai_interpretation_semantic_fingerprint") or ""
        )
        if snapshot.ai_interpretation_semantic_fingerprint != interpretation_semantic:
            raise ValueError("AI chain interpretation semantic identity mismatch")
        AIReceiptReplayVerifier(ai_receipt_repository).verify_interpretation(
            graph=graph,
            interpretation_node_id=interpretation.node_id,
            workspace_id=workspace_id,
        )
        if recommendation.provenance.get("decision_node_id") != decision.node_id:
            raise ValueError("AI chain recommendation lineage mismatch")
        if snapshot.decision_fingerprint != decision.provenance.get("decision_fingerprint"):
            raise ValueError("AI chain decision fingerprint mismatch")

        required_edges = {
            (signal.node_id, interpretation.node_id, "supports"),
            (interpretation.node_id, decision.node_id, "supports"),
            (decision.node_id, recommendation.node_id, "recommends"),
        }
        actual_edges = {
            (edge["source_node_id"], edge["target_node_id"], edge["relation"])
            for edge in graph.snapshot()["edges"]
        }
        if not required_edges.issubset(actual_edges):
            raise ValueError("AI chain lineage edges are incomplete")

        material = {
            "workspace_id": workspace_id,
            "signal_node_id": signal.node_id,
            "interpretation_node_id": interpretation.node_id,
            "decision_node_id": decision.node_id,
            "recommendation_node_id": recommendation.node_id,
            "signal_fingerprint": _node_fingerprint(signal),
            "interpretation_fingerprint": _node_fingerprint(interpretation),
            "decision_fingerprint": _node_fingerprint(decision),
            "recommendation_fingerprint": _node_fingerprint(recommendation),
            "ai_receipt_fingerprint": snapshot.ai_receipt_fingerprint,
            "interpretation_semantic_fingerprint": interpretation_semantic,
            "decision_replay_id": snapshot.replay_id,
            "schema_version": AI_CHAIN_SCHEMA,
        }
        manifest_fp = _fp(material)
        chain_id = "iac_" + manifest_fp[:24]
        manifest = AIChainManifest(
            chain_id=chain_id, manifest_fingerprint=manifest_fp, **material
        )
        self._append_ignore(
            AI_CHAIN_MANIFESTS_TABLE,
            {
                "chain_id": manifest.chain_id,
                "workspace_id": manifest.workspace_id,
                "signal_node_id": manifest.signal_node_id,
                "interpretation_node_id": manifest.interpretation_node_id,
                "decision_node_id": manifest.decision_node_id,
                "recommendation_node_id": manifest.recommendation_node_id,
                "signal_fingerprint": manifest.signal_fingerprint,
                "interpretation_fingerprint": manifest.interpretation_fingerprint,
                "decision_fingerprint": manifest.decision_fingerprint,
                "recommendation_fingerprint": manifest.recommendation_fingerprint,
                "ai_receipt_fingerprint": manifest.ai_receipt_fingerprint,
                "interpretation_semantic_fingerprint": manifest.interpretation_semantic_fingerprint,
                "decision_replay_id": manifest.decision_replay_id,
                "manifest_fingerprint": manifest.manifest_fingerprint,
                "schema_version": AI_CHAIN_SCHEMA,
            },
            "manifest_fingerprint",
        )
        return manifest

    def _manifest_from_row(
        self, row: Mapping[str, Any], *, verify: bool = True
    ) -> AIChainManifest:
        material = {
            key: row[key]
            for key in (
                "workspace_id",
                "signal_node_id",
                "interpretation_node_id",
                "decision_node_id",
                "recommendation_node_id",
                "signal_fingerprint",
                "interpretation_fingerprint",
                "decision_fingerprint",
                "recommendation_fingerprint",
                "ai_receipt_fingerprint",
                "interpretation_semantic_fingerprint",
                "decision_replay_id",
                "schema_version",
            )
        }
        if verify and _fp(material) != row["manifest_fingerprint"]:
            raise ValueError("stored AI chain manifest fingerprint mismatch")
        return AIChainManifest(
            chain_id=row["chain_id"],
            manifest_fingerprint=row["manifest_fingerprint"],
            **material,
        )

    def get(self, chain_id: str, *, workspace_id: str) -> AIChainManifest:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        rows = _rows(
            self._db.table(AI_CHAIN_MANIFESTS_TABLE)
            .select("*")
            .eq("chain_id", chain_id)
            .eq("workspace_id", workspace_id)
            .limit(1)
            .execute()
        )
        if not rows:
            raise PermissionError("AI chain is absent or outside workspace scope")
        if rows[0].get("workspace_id") != workspace_id:
            raise PermissionError("AI chain is absent or outside workspace scope")
        return self._manifest_from_row(rows[0])

    def recover(
        self,
        chain_id: str,
        *,
        evidence_repository: Any,
        decision_replay: Any,
        ai_receipt_repository: Any,
        workspace_id: str,
    ) -> RecoveredAIChain:
        from services.intelligence_ai_fabric import AIReceiptReplayVerifier

        manifest = self.get(chain_id, workspace_id=workspace_id)
        graph = evidence_repository.load_workspace(workspace_id)
        nodes = [
            graph.get_node(node_id)
            for node_id in (
                manifest.signal_node_id,
                manifest.interpretation_node_id,
                manifest.decision_node_id,
                manifest.recommendation_node_id,
            )
        ]
        fingerprints = [
            manifest.signal_fingerprint,
            manifest.interpretation_fingerprint,
            manifest.decision_fingerprint,
            manifest.recommendation_fingerprint,
        ]
        for node, expected in zip(nodes, fingerprints):
            if _node_fingerprint(node) != expected:
                raise ValueError(
                    f"AI chain historical node fingerprint mismatch: {node.node_type}"
                )
        replayed = decision_replay.replay(
            manifest.decision_replay_id,
            ai_receipt_repository=ai_receipt_repository,
            workspace_id=workspace_id,
        )
        if replayed.ai_receipt_fingerprint != manifest.ai_receipt_fingerprint:
            raise ValueError("AI chain historical receipt mismatch")
        if (
            replayed.ai_interpretation_semantic_fingerprint
            != manifest.interpretation_semantic_fingerprint
        ):
            raise ValueError("AI chain historical interpretation semantic mismatch")
        if (
            replayed.decision_fingerprint != manifest.decision_fingerprint
            and replayed.decision_fingerprint
            != graph.get_node(manifest.decision_node_id).provenance.get(
                "decision_fingerprint"
            )
        ):
            raise ValueError("AI chain historical decision mismatch")
        AIReceiptReplayVerifier(ai_receipt_repository).verify_interpretation(
            graph=graph,
            interpretation_node_id=manifest.interpretation_node_id,
            workspace_id=workspace_id,
        )
        return RecoveredAIChain(
            manifest=manifest, graph=graph, decision_replay=replayed
        )

    def list_chains(
        self,
        workspace_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AIChainManifest]:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        if limit < 1 or offset < 0:
            raise ValueError("limit must be >= 1 and offset must be >= 0")
        rows = _rows(
            self._db.table(AI_CHAIN_MANIFESTS_TABLE)
            .select("*")
            .eq("workspace_id", workspace_id)
            .order("position", desc=True)
            .range(offset, offset + limit - 1)
            .execute()
        )
        return [self._manifest_from_row(row, verify=False) for row in rows]

    def count_chains(self, workspace_id: str) -> int:
        if not workspace_id.strip():
            raise ValueError("workspace_id is required")
        result = (
            self._db.table(AI_CHAIN_MANIFESTS_TABLE)
            .select("chain_id", count="exact")
            .eq("workspace_id", workspace_id)
            .execute()
        )
        count = _exact_count(result)
        if count is None:
            raise IntelligencePostgresError("AI chain count unavailable")
        return count


__all__ = [
    "APPEND_EVIDENCE_SNAPSHOT_RPC",
    "IntelligencePostgresError",
    "PostgresAIReceiptRepository",
    "PostgresIntelligenceAIChainRecoveryRepository",
    "PostgresIntelligenceDecisionReplayRepository",
    "PostgresIntelligenceEvidenceRepository",
]
