"""Focused tests for the PostgreSQL/Supabase intelligence adapters.

A postgrest-shaped in-memory double exercises the real adapter code path:
select/eq/gte/lte/or_/order/range/limit/count, upsert with ignore-duplicates,
and the transactional evidence-snapshot RPC. The SQLite repositories remain the
compatibility baseline.
"""
from __future__ import annotations

import ast
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from services.ai_provider import AIReceipt
from services.intelligence_ai_chain_recovery import IntelligenceAIChainRecoveryRepository
from services.intelligence_ai_fabric import (
    AIReceiptRepository,
    ingest_ai_receipt_as_interpretation,
    receipt_fingerprint,
)
from services.intelligence_brain_read_model import (
    STATE_EMPTY,
    STATE_OBSERVED,
    STATE_UNAVAILABLE,
    BrainRepositories,
    IntelligenceBrainReadModel,
    get_brain_repositories,
)
from services.intelligence_decision_engine import (
    IntelligenceDecisionEngine,
    IntelligenceDecisionPolicy,
)
from services.intelligence_decision_replay import IntelligenceDecisionReplayRepository
from services.intelligence_evidence_graph import IntelligenceEvidenceGraph
from services.intelligence_evidence_persistence import IntelligenceEvidenceRepository
from services.intelligence_postgres_repositories import (
    PostgresAIReceiptRepository,
    PostgresIntelligenceAIChainRecoveryRepository,
    PostgresIntelligenceDecisionReplayRepository,
    PostgresIntelligenceEvidenceRepository,
)

WS_A = "ws-a"
WS_B = "ws-b"
POSITIONED_TABLES = {
    "ai_receipts",
    "intelligence_decision_replays",
    "intelligence_ai_chain_manifests",
}


class _Result:
    def __init__(self, data: list[dict[str, Any]], count: int | None = None) -> None:
        self.data = data
        self.count = count


class _Mutation:
    def __init__(self, action) -> None:
        self._action = action

    def execute(self):
        return self._action()


class _RpcCall:
    def __init__(self, action) -> None:
        self._action = action

    def execute(self):
        return self._action()


class _Query:
    def __init__(self, client: "_FakeClient", table: str) -> None:
        self._client = client
        self._table = table
        self._columns = "*"
        self._count: str | None = None
        self._filters: list[tuple[str, str, Any]] = []
        self._or_filters: list[tuple[str, str, Any]] = []
        self._orders: list[tuple[str, bool]] = []
        self._range: tuple[int, int] | None = None
        self._limit: int | None = None

    def select(self, columns: str, count: str | None = None):
        self._columns = columns
        self._count = count
        return self

    def eq(self, column: str, value: Any):
        self._filters.append(("eq", column, value))
        return self

    def gte(self, column: str, value: Any):
        self._filters.append(("gte", column, value))
        return self

    def lte(self, column: str, value: Any):
        self._filters.append(("lte", column, value))
        return self

    def or_(self, expression: str):
        for part in expression.split(","):
            column, operator, value = part.split(".", 2)
            assert operator == "eq"
            self._or_filters.append((column, operator, value))
        return self

    def order(self, column: str, desc: bool = False):
        self._orders.append((column, desc))
        return self

    def range(self, start: int, end: int):
        self._range = (start, end)
        return self

    def limit(self, value: int):
        self._limit = value
        return self

    def upsert(self, row: dict[str, Any], *, on_conflict: str | None = None, ignore_duplicates: bool = False):
        return _Mutation(
            lambda: self._client._write(
                self._table,
                dict(row),
                on_conflict=on_conflict,
                ignore_duplicates=ignore_duplicates,
            )
        )

    def insert(self, row: dict[str, Any]):
        return _Mutation(
            lambda: self._client._write(
                self._table, dict(row), on_conflict=None, ignore_duplicates=False
            )
        )

    def _matches(self, row: dict[str, Any]) -> bool:
        for op, column, value in self._filters:
            actual = row.get(column)
            if op == "eq" and actual != value:
                return False
            if op == "gte" and str(actual or "") < str(value):
                return False
            if op == "lte" and str(actual or "") > str(value):
                return False
        if self._or_filters and not any(
            row.get(column) == value for column, _op, value in self._or_filters
        ):
            return False
        return True

    def execute(self):
        rows = [dict(row) for row in self._client._rows(self._table)]
        rows = [row for row in rows if self._matches(row)]
        total = len(rows)
        for column, desc in reversed(self._orders):
            rows.sort(
                key=lambda row: (
                    row.get(column) is None,
                    row.get(column) if row.get(column) is not None else "",
                ),
                reverse=desc,
            )
        if self._range is not None:
            start, end = self._range
            rows = rows[start : end + 1]
        if self._limit is not None:
            rows = rows[: self._limit]
        if self._columns != "*":
            columns = [column.strip() for column in self._columns.split(",")]
            rows = [{column: row.get(column) for column in columns} for row in rows]
        return _Result(rows, total if self._count == "exact" else None)


class _FakeClient:
    """Small postgrest-shaped double with transactional evidence RPC semantics."""

    def __init__(self, tables: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self._tables: dict[str, list[dict[str, Any]]] = {
            name: [dict(row) for row in rows]
            for name, rows in (tables or {}).items()
        }
        self._sequences: dict[str, int] = {}
        self._lock = threading.RLock()
        self.fail_next_write = False

    def _rows(self, table: str) -> list[dict[str, Any]]:
        return self._tables.setdefault(table, [])

    def table(self, name: str) -> _Query:
        return _Query(self, name)

    def rpc(self, name: str, params: dict[str, Any]) -> _RpcCall:
        return _RpcCall(lambda: self._append_evidence(params))

    def _next_position(self, table: str) -> int:
        self._sequences[table] = self._sequences.get(table, 0) + 1
        return self._sequences[table]

    def _write(
        self,
        table: str,
        row: dict[str, Any],
        *,
        on_conflict: str | None,
        ignore_duplicates: bool,
    ) -> _Result:
        with self._lock:
            if self.fail_next_write:
                self.fail_next_write = False
                raise RuntimeError(
                    "duplicate key value violates unique constraint 23505 "
                    f"(Key ({on_conflict or 'id'}))"
                )
            rows = self._rows(table)
            if on_conflict:
                conflict_columns = [column.strip() for column in on_conflict.split(",")]
                existing = next(
                    (
                        item for item in rows
                        if all(item.get(column) == row.get(column) for column in conflict_columns)
                    ),
                    None,
                )
                if existing is not None:
                    if ignore_duplicates:
                        return _Result([])
                    raise RuntimeError("duplicate key value violates unique constraint 23505")
            stored = dict(row)
            if table in POSITIONED_TABLES:
                stored["position"] = self._next_position(table)
            rows.append(stored)
            return _Result([dict(stored)])

    def _append_evidence(self, params: dict[str, Any]) -> _Result:
        nodes = list(params.get("p_nodes") or [])
        edges = list(params.get("p_edges") or [])
        with self._lock:
            node_rows = [dict(row) for row in self._rows("intelligence_evidence_nodes")]
            edge_rows = [dict(row) for row in self._rows("intelligence_evidence_edges")]

            for node in nodes:
                if not str(node.get("workspace_id") or "").strip():
                    raise RuntimeError("evidence_node_workspace_required")
                if any(item.get("node_id") == node.get("node_id") for item in node_rows):
                    continue
                if any(item.get("fingerprint") == node.get("fingerprint") for item in node_rows):
                    raise RuntimeError("duplicate fingerprint")
                node_rows.append(dict(node))

            for edge in edges:
                source = next(
                    (item for item in node_rows if item.get("node_id") == edge.get("source_node_id")),
                    None,
                )
                target = next(
                    (item for item in node_rows if item.get("node_id") == edge.get("target_node_id")),
                    None,
                )
                if source is None or target is None:
                    raise RuntimeError("evidence_edge_workspace_mismatch")
                if (
                    source.get("workspace_id") != edge.get("workspace_id")
                    or target.get("workspace_id") != edge.get("workspace_id")
                ):
                    raise RuntimeError("evidence_edge_workspace_mismatch")
                if any(item.get("edge_id") == edge.get("edge_id") for item in edge_rows):
                    continue
                edge_rows.append(dict(edge))

            # Commit only after every validation passed: one transaction.
            self._tables["intelligence_evidence_nodes"] = node_rows
            self._tables["intelligence_evidence_edges"] = edge_rows
            return _Result([])


class _BrokenClient:
    def table(self, _name: str):
        raise RuntimeError("database_unreachable")

    def rpc(self, _name: str, _params: dict[str, Any]):
        raise RuntimeError("database_unreachable")


def _repos(client: Any) -> BrainRepositories:
    return BrainRepositories(
        evidence=PostgresIntelligenceEvidenceRepository(client),
        receipts=PostgresAIReceiptRepository(client),
        replays=PostgresIntelligenceDecisionReplayRepository(client),
        chains=PostgresIntelligenceAIChainRecoveryRepository(client),
        backend="postgres",
    )


def _graph(workspace_id: str = WS_A, *, prefix: str = "") -> IntelligenceEvidenceGraph:
    graph = IntelligenceEvidenceGraph()
    signal = graph.add_node(
        node_type="signal",
        workspace_id=workspace_id,
        payload={"kind": "inventory_low", "title": "Inventory low"},
        provenance={"source": "monitor"},
        node_id=f"{prefix}signal",
        created_at="2026-12-14T10:00:00+00:00",
    )
    interpretation = graph.add_node(
        node_type="interpretation",
        workspace_id=workspace_id,
        payload={"meaning": "replenish"},
        provenance={"signal_node_id": signal.node_id},
        node_id=f"{prefix}interpretation",
        created_at="2026-12-14T10:01:00+00:00",
    )
    decision = graph.add_node(
        node_type="decision",
        workspace_id=workspace_id,
        payload={"decision": "replenish", "rationale": "below threshold"},
        provenance={"interpretation_node_id": interpretation.node_id},
        node_id=f"{prefix}decision",
        created_at="2026-12-14T10:02:00+00:00",
    )
    recommendation = graph.add_node(
        node_type="recommendation",
        workspace_id=workspace_id,
        payload={
            "action_type": "supply_chain.replenish",
            "risk_class": "LOW",
            "confidence": 0.9,
            "uncertainty": 0.0,
            "evidence_refs": [signal.node_id],
            "autonomy_level": "L2",
        },
        provenance={"decision_node_id": decision.node_id},
        node_id=f"{prefix}recommendation",
        created_at="2026-12-14T10:03:00+00:00",
    )
    action_intent = graph.add_action_intent(
        workspace_id=workspace_id,
        action_intent={"action_type": "supply_chain.replenish", "idempotency_key": "idem-1"},
        recommendation_node_id=recommendation.node_id,
        provenance={},
    )
    graph.link(signal.node_id, interpretation.node_id, relation="interprets")
    graph.link(interpretation.node_id, decision.node_id, relation="supports")
    graph.link(decision.node_id, recommendation.node_id, relation="recommends")
    return graph


def _receipt(*, correlation_id: str = "corr-1", model: str = "model-v1") -> AIReceipt:
    return AIReceipt(
        status="succeeded",
        provider="cloudflare_ai",
        model=model,
        raw_output="ok",
        structured_output={"meaning": "replenish"},
        usage=None,
        correlation_id=correlation_id,
        request_fingerprint=f"req-{correlation_id}",
    )


def _decision(
    graph: IntelligenceEvidenceGraph,
    interpretation_node_id: str,
    *,
    workspace_id: str = WS_A,
):
    return IntelligenceDecisionEngine().construct(
        graph=graph,
        interpretation_node_id=interpretation_node_id,
        policy=IntelligenceDecisionPolicy(policy_id="p", workspace_id=workspace_id),
        decision={"decision": "replenish"},
        recommendation={
            "action_type": "supply_chain.replenish",
            "risk_class": "LOW",
            "confidence": 0.95,
            "uncertainty": 0.0,
            "evidence_refs": ["x"],
            "autonomy_level": "L2",
        },
    )


# ── workspace isolation ───────────────────────────────────────────────────


def test_evidence_reads_are_workspace_scoped():
    client = _FakeClient()
    repo = PostgresIntelligenceEvidenceRepository(client)
    repo.append_snapshot(_graph(WS_A).snapshot())
    repo.append_snapshot(_graph(WS_B, prefix="b-").snapshot())

    assert repo.count_nodes(WS_A) == 5
    assert repo.count_nodes(WS_B) == 5
    assert all(row["workspace_id"] == WS_A for row in repo.list_nodes(WS_A, limit=50))
    assert repo.get_node(WS_B, "b-signal") is not None
    assert repo.get_node(WS_A, "missing") is None
    assert all(row["workspace_id"] == WS_A for row in repo.list_edges(WS_A, limit=100))

    graph = repo.load_workspace(WS_A)
    assert graph.snapshot()["schema_version"] == "KDO.IntelligenceEvidenceGraph/v1"
    lineages = repo.project_action_intents(WS_A)
    assert len(lineages) == 1
    assert lineages[0]["complete"] is True
    assert len(repo.project_action_intents(WS_B)) == 1


def test_receipts_and_replays_are_workspace_scoped():
    client = _FakeClient()
    receipts = PostgresAIReceiptRepository(client)
    receipts.append(_receipt(correlation_id="a"), workspace_id=WS_A)
    receipts.append(_receipt(correlation_id="b"), workspace_id=WS_B)

    assert receipts.count_receipts(workspace_id=WS_A) == 1
    assert [row["correlation_id"] for row in receipts.list_receipts(workspace_id=WS_A)] == ["a"]

    # Receipt fingerprints intentionally describe provider output, not tenant
    # placement. The exact same receipt must be independently addressable in
    # two workspaces without changing the historical fingerprint algorithm.
    shared_receipt = _receipt(correlation_id="shared")
    shared_a = receipts.append(shared_receipt, workspace_id=WS_A)
    shared_a_duplicate = receipts.append(shared_receipt, workspace_id=WS_A)
    shared_b = receipts.append(shared_receipt, workspace_id=WS_B)
    assert shared_a.receipt_fingerprint == shared_a_duplicate.receipt_fingerprint
    assert shared_a.receipt_fingerprint == shared_b.receipt_fingerprint
    assert receipts.get_receipt(shared_a.receipt_fingerprint, workspace_id=WS_A) == shared_receipt
    assert receipts.get_receipt(shared_b.receipt_fingerprint, workspace_id=WS_B) == shared_receipt
    assert receipts.count_receipts(workspace_id=WS_A) == 2
    assert receipts.count_receipts(workspace_id=WS_B) == 2
    assert [row["correlation_id"] for row in receipts.list_receipts(workspace_id=WS_B)] == ["shared", "b"]
    with pytest.raises(PermissionError):
        receipts.get_receipt(
            receipts.append(_receipt(correlation_id="c"), workspace_id=WS_A).receipt_fingerprint,
            workspace_id=WS_B,
        )

    graph = _graph(WS_A)
    replay_repo = PostgresIntelligenceDecisionReplayRepository(client)
    snapshot = replay_repo.capture(
        graph=graph, result=_decision(graph, "interpretation")
    )
    graph_b = _graph(WS_B, prefix="b-")
    replay_repo.capture(
        graph=graph_b,
        result=_decision(graph_b, "b-interpretation", workspace_id=WS_B),
    )
    assert replay_repo.count_replays(WS_A) == 1
    assert replay_repo.count_replays(WS_B) == 1
    assert replay_repo.list_replays(WS_A)[0]["replay_id"] == snapshot.replay_id
    with pytest.raises(PermissionError):
        replay_repo.replay(snapshot.replay_id, workspace_id=WS_B)


# ── idempotency and transaction safety ───────────────────────────────────


def test_evidence_append_is_idempotent_and_atomic():
    client = _FakeClient()
    repo = PostgresIntelligenceEvidenceRepository(client)
    snapshot = _graph(WS_A).snapshot()
    repo.append_snapshot(snapshot)
    repo.append_snapshot(snapshot)
    assert repo.count_nodes(WS_A) == 5
    assert len(repo.list_edges(WS_A, limit=100)) == 4

    # An edge that binds a node from another workspace is rejected and the
    # whole append rolls back: no partial nodes are persisted.
    bad = _graph(WS_A, prefix="bad-").snapshot()
    bad["edges"][0]["workspace_id"] = WS_B
    with pytest.raises(Exception, match="evidence_edge_workspace_mismatch"):
        repo.append_snapshot(bad)
    assert repo.count_nodes(WS_A) == 5
    assert repo.count_nodes(WS_B) == 0
    assert repo.get_node(WS_A, "bad-signal") is None


def test_concurrent_duplicate_append_is_safe():
    client = _FakeClient()
    repo = PostgresIntelligenceEvidenceRepository(client)
    snapshot = _graph(WS_A).snapshot()

    def append(_index: int) -> None:
        repo.append_snapshot(snapshot)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(append, range(8)))

    assert repo.count_nodes(WS_A) == 5
    assert len(repo.list_edges(WS_A, limit=100)) == 4


def test_unique_violation_on_write_is_treated_as_idempotent():
    client = _FakeClient()
    repo = PostgresAIReceiptRepository(client)
    client.fail_next_write = True
    evidence = repo.append(_receipt(), workspace_id=WS_A)
    assert repo.count_receipts(workspace_id=WS_A) == 0
    # The adapter surfaced the fingerprint even though the duplicate was ignored.
    assert evidence.receipt_fingerprint


# ── receipt fingerprint and replay compatibility ─────────────────────────


def test_receipt_fingerprint_matches_sqlite_backend(tmp_path):
    receipt = _receipt()
    sqlite_repo = AIReceiptRepository(tmp_path / "ai.sqlite")
    postgres_repo = PostgresAIReceiptRepository(_FakeClient())

    sqlite_evidence = sqlite_repo.append(receipt, workspace_id=WS_A)
    postgres_evidence = postgres_repo.append(receipt, workspace_id=WS_A)

    assert sqlite_evidence.receipt_fingerprint == postgres_evidence.receipt_fingerprint
    sqlite_receipt = sqlite_repo.get_receipt(
        sqlite_evidence.receipt_fingerprint, workspace_id=WS_A
    )
    postgres_receipt = postgres_repo.get_receipt(
        postgres_evidence.receipt_fingerprint, workspace_id=WS_A
    )
    assert receipt_fingerprint(sqlite_receipt) == receipt_fingerprint(postgres_receipt)
    assert receipt_fingerprint(postgres_receipt) == postgres_evidence.receipt_fingerprint


def test_decision_replay_verifies_through_postgres_receipts():
    client = _FakeClient()
    receipts = PostgresAIReceiptRepository(client)
    graph = IntelligenceEvidenceGraph()
    signal = graph.add_node(
        node_type="signal", workspace_id=WS_A, payload={"x": 1}, provenance={"source": "test"}
    )
    _, interpretation = ingest_ai_receipt_as_interpretation(
        graph=graph,
        repository=receipts,
        receipt=_receipt(),
        workspace_id=WS_A,
        signal_node_id=signal.node_id,
    )
    result = _decision(graph, interpretation.node_id)

    replays = PostgresIntelligenceDecisionReplayRepository(client)
    snapshot = replays.capture(graph=graph, result=result)
    replayed = replays.replay(
        snapshot.replay_id, ai_receipt_repository=receipts, workspace_id=WS_A
    )

    assert replayed.decision_fingerprint == snapshot.decision_fingerprint
    assert replayed.ai_receipt_fingerprint == snapshot.ai_receipt_fingerprint
    assert replayed.ai_interpretation_semantic_fingerprint == (
        snapshot.ai_interpretation_semantic_fingerprint
    )


def test_chain_capture_and_recovery_through_postgres():
    client = _FakeClient()
    receipts = PostgresAIReceiptRepository(client)
    evidence = PostgresIntelligenceEvidenceRepository(client)
    replays = PostgresIntelligenceDecisionReplayRepository(client)
    chains = PostgresIntelligenceAIChainRecoveryRepository(client)

    graph = IntelligenceEvidenceGraph()
    signal = graph.add_node(
        node_type="signal", workspace_id=WS_A, payload={"x": 1}, provenance={"source": "test"}
    )
    _, interpretation = ingest_ai_receipt_as_interpretation(
        graph=graph,
        repository=receipts,
        receipt=_receipt(),
        workspace_id=WS_A,
        signal_node_id=signal.node_id,
    )
    result = _decision(graph, interpretation.node_id)
    snapshot = replays.capture(graph=graph, result=result)
    evidence.append_snapshot(graph.snapshot())

    manifest = chains.capture(
        graph=graph,
        decision_replay=replays,
        decision_replay_id=snapshot.replay_id,
        ai_receipt_repository=receipts,
        workspace_id=WS_A,
    )
    assert chains.capture(
        graph=graph,
        decision_replay=replays,
        decision_replay_id=snapshot.replay_id,
        ai_receipt_repository=receipts,
        workspace_id=WS_A,
    ).manifest_fingerprint == manifest.manifest_fingerprint
    assert chains.count_chains(WS_A) == 1

    # "Restart": new adapters over the same durable client.
    recovered = PostgresIntelligenceAIChainRecoveryRepository(client).recover(
        manifest.chain_id,
        evidence_repository=PostgresIntelligenceEvidenceRepository(client),
        decision_replay=PostgresIntelligenceDecisionReplayRepository(client),
        ai_receipt_repository=PostgresAIReceiptRepository(client),
        workspace_id=WS_A,
    )
    assert recovered.manifest.manifest_fingerprint == manifest.manifest_fingerprint
    with pytest.raises(PermissionError):
        chains.get(manifest.chain_id, workspace_id=WS_B)


# ── read-model source state and backend selection ────────────────────────


def test_read_model_reports_configured_empty_sources_as_empty():
    model = IntelligenceBrainReadModel(WS_A, repositories=_repos(_FakeClient()))
    overview = model.overview()

    for name in (
        "evidence_graph",
        "ai_receipt_journal",
        "decision_replay",
        "recovery_chains",
    ):
        assert overview["sources"][name]["state"] == STATE_EMPTY, name
    assert overview["counts"]["ai_receipts"] == 0
    assert overview["counts"]["decision_replays"] == 0
    assert overview["counts"]["recovery_chains"] == 0


def test_read_model_reports_configured_sources_as_observed():
    client = _FakeClient()
    repos = _repos(client)
    repos.evidence.append_snapshot(_graph(WS_A).snapshot())
    repos.receipts.append(_receipt(), workspace_id=WS_A)

    overview = IntelligenceBrainReadModel(WS_A, repositories=repos).overview()
    assert overview["sources"]["evidence_graph"]["state"] == STATE_OBSERVED
    assert overview["sources"]["ai_receipt_journal"]["state"] == STATE_OBSERVED
    assert overview["sources"]["decision_replay"]["state"] == STATE_EMPTY


def test_read_model_reports_backend_errors_as_unavailable():
    overview = IntelligenceBrainReadModel(
        WS_A, repositories=_repos(_BrokenClient())
    ).overview()
    for name in (
        "evidence_graph",
        "ai_receipt_journal",
        "decision_replay",
        "recovery_chains",
    ):
        assert overview["sources"][name]["state"] == STATE_UNAVAILABLE, name


def test_backend_selection_prefers_postgres_when_sqlite_path_is_unset(monkeypatch):
    monkeypatch.delenv("KDO_INTELLIGENCE_STORE_PATH", raising=False)
    client = _FakeClient()
    repos = get_brain_repositories(client)
    assert repos.backend == "postgres"
    assert isinstance(repos.evidence, PostgresIntelligenceEvidenceRepository)


def test_default_brain_model_uses_postgres_without_sqlite_env(monkeypatch):
    from services import intelligence_brain_read_model as read_model

    monkeypatch.delenv("KDO_INTELLIGENCE_STORE_PATH", raising=False)
    client = _FakeClient()
    monkeypatch.setattr(read_model, "default_supabase_client", lambda: client)

    model = read_model.build_default_brain_model(WS_A)
    assert model.repositories.backend == "postgres"
    overview = model.overview()
    for name in (
        "evidence_graph",
        "ai_receipt_journal",
        "decision_replay",
        "recovery_chains",
    ):
        assert overview["sources"][name]["state"] == STATE_EMPTY, name


def test_backend_selection_keeps_explicit_sqlite_for_tests(tmp_path, monkeypatch):
    path = tmp_path / "intelligence.sqlite"
    monkeypatch.setenv("KDO_INTELLIGENCE_STORE_PATH", str(path))
    repos = get_brain_repositories(_FakeClient())
    try:
        assert repos.backend == "sqlite"
        assert isinstance(repos.evidence, IntelligenceEvidenceRepository)
        assert isinstance(repos.receipts, AIReceiptRepository)
        assert isinstance(repos.replays, IntelligenceDecisionReplayRepository)
        assert isinstance(repos.chains, IntelligenceAIChainRecoveryRepository)
    finally:
        for repository in (repos.evidence, repos.receipts, repos.replays, repos.chains):
            if repository is not None:
                repository.close()


# ── append-only and no-dispatch boundaries ───────────────────────────────


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_migration_enforces_append_only_and_private_access():
    root = Path(__file__).resolve().parents[2]
    migration = (
        root / "migrations/232_intelligence_brain_durable_stores.sql"
    ).read_text()

    for table in (
        "intelligence_evidence_nodes",
        "intelligence_evidence_edges",
        "ai_receipts",
        "intelligence_decision_replays",
        "intelligence_ai_chain_manifests",
    ):
        assert f"public.{table}" in migration
        assert f"'{table}'" in migration
    assert "trg_%1$s_no_update" in migration
    assert "trg_%1$s_no_delete" in migration
    assert "ENABLE ROW LEVEL SECURITY" in migration
    assert "REVOKE ALL ON TABLE public.intelligence_evidence_nodes" in migration
    assert "GRANT SELECT, INSERT ON TABLE public.ai_receipts TO service_role" in migration
    assert "PRIMARY KEY (workspace_id, receipt_fingerprint)" in migration
    assert "intelligence_append_evidence_snapshot" in migration
    assert "SECURITY DEFINER" in migration


def test_adapters_do_not_import_or_invoke_execution_authority():
    root = Path(__file__).resolve().parents[2]
    imported = _imported_modules(
        root / "services/intelligence_postgres_repositories.py"
    )
    forbidden = {
        "services.action_kernel",
        "services.intelligence_policy_governance",
        "services.intelligence_action_intent_admission",
        "services.intelligence_action_kernel_handoff",
        "services.director",
    }
    assert forbidden.isdisjoint(imported)

    tree = ast.parse(
        (root / "services/intelligence_postgres_repositories.py").read_text()
    )
    referenced = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name)
    } | {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
    }
    for forbidden_name in (
        "IntelligencePolicyGovernor",
        "ActionKernel",
        "IntelligenceDecisionEngine",
        "CognitiveDecisionPlane",
        "dispatch_mission",
    ):
        assert forbidden_name not in referenced


def test_adapters_expose_no_mutating_update_or_delete_contract():
    for adapter in (
        PostgresIntelligenceEvidenceRepository,
        PostgresAIReceiptRepository,
        PostgresIntelligenceDecisionReplayRepository,
        PostgresIntelligenceAIChainRecoveryRepository,
    ):
        assert not hasattr(adapter, "update")
        assert not hasattr(adapter, "delete")
        assert not hasattr(adapter, "upsert")
