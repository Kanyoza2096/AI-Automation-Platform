import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api.routers import ai_chat

class FakeCollaborationQuery:
    def __init__(self, db, operation="select", values=None):
        self.db = db
        self.operation = operation
        self.values = values or {}

    def select(self, *_args):
        self.operation = "select"
        return self

    def update(self, values):
        self.operation = "update"
        self.values = values
        return self

    def eq(self, *_args):
        return self

    def limit(self, *_args):
        return self

    def execute(self):
        if self.operation == "select":
            return SimpleNamespace(data=[{"evidence_summary": self.db.evidence_summary}])
        self.db.last_update = dict(self.values)
        self.db.consultations = self.values.get("consultations", self.db.consultations)
        self.db.evidence_summary = self.values.get("evidence_summary", self.db.evidence_summary)
        return SimpleNamespace(data=[])


class FakeCollaborationDB:
    def __init__(self):
        self._director_attempt_test_fallback = True
        self.evidence_summary = {}
        self.consultations = []
        self.last_update = {}

    def table(self, _name):
        return FakeCollaborationQuery(self)



def test_collaboration_engine_allowlist_is_closed_and_deduplicated():
    assert ai_chat._normalize_collaboration_engines(["guardian", "ai_brain", "guardian"]) == [
        "guardian", "ai_brain"
    ]
    with pytest.raises(HTTPException):
        ai_chat._normalize_collaboration_engines(["director"])
    with pytest.raises(HTTPException):
        ai_chat._normalize_collaboration_engines(["general"])
    with pytest.raises(HTTPException):
        ai_chat._normalize_collaboration_engines([])


def test_director_collaboration_runs_read_only_consults_then_synthesis(monkeypatch):
    calls = []

    async def fake_context(db, workspace_id, engine):
        assert workspace_id == "workspace-a"
        return {
            "observed_at": "2026-11-16T00:00:00+00:00",
            "sources": {
                "tables": [f"{engine}_records"],
                "status": {f"{engine}_records": {"status": "available", "records": 1}},
                "partial": False,
                "unavailable_tables": [],
            },
            "evidence": {"sample": [{"id": engine}]},
            "execution_authority": "none",
        }

    class FakeGateway:
        async def complete_async(self, prompt, **kwargs):
            calls.append((prompt, kwargs))
            return SimpleNamespace(
                ok=True,
                text=f"advisory from {kwargs['caller']}",
                provider="test-provider",
                model="test-model",
                ai_receipt=None,
                request_id=kwargs.get("correlation_id"),
            )

        async def complete_async_structured(self, *_args, **_kwargs):
            return SimpleNamespace(
                ok=False, data=None, provider="test-provider", model="test-model",
                request_id=_kwargs.get("correlation_id"),
            )

    monkeypatch.setattr(ai_chat, "_load_engine_context", fake_context)
    db = FakeCollaborationDB()
    reply, result, consultations, comparison, recommendation = asyncio.run(
        ai_chat._run_engine_collaboration(
            FakeGateway(), db, "workspace-a",
            "Investigate a reliability concern", ["guardian", "ai_brain"], "run-123"
        )
    )

    assert len(calls) == 7
    assert calls[0][1]["caller"] == "ai_chat"
    assert calls[1][1]["caller"] == "ai_chat"
    assert calls[2][1]["caller"] == "ai_chat"
    assert [item[1]["correlation_id"] for item in calls] == [
        "run-123:consultation:guardian",
        "run-123:consultation:ai_brain",
        "run-123:followup-question:guardian:ai_brain",
        "run-123:followup-answer:guardian:ai_brain",
        "run-123:followup-question:ai_brain:guardian",
        "run-123:followup-answer:ai_brain:guardian",
        "run-123:final-synthesis",
    ]
    assert "Guardian consultation" in reply
    assert "Ai Brain consultation" in reply
    assert "advisory from ai_chat" in reply
    assert "Authoritative structured Director recommendation" in reply
    assert "Structured evidence comparison" in reply
    assert "no execution permitted" in reply.lower()
    assert [item["engine"] for item in consultations] == ["guardian", "ai_brain"]
    assert all(item["status"] == "completed" for item in consultations)
    assert result.provider == "test-provider"
    assert db.evidence_summary["phase"] == "final_synthesis_result_persisted"
    assert db.evidence_summary["synthesis_attempt"]["status"] == "result_persisted"
    assert db.evidence_summary["final_synthesis"]["text"]
    assert db.evidence_summary["final_synthesis"]["gateway_correlation_id"] == "run-123:final-synthesis"
    assert db.evidence_summary["comparison"]["gateway_correlation_id"] == "run-123:comparison:recovery"
    assert db.evidence_summary["comparison"]["recovery_attempt_status"] == "result_persisted"
    assert db.evidence_summary["recommendation"]["gateway_correlation_id"] == "run-123:recommendation:recovery"
    assert db.evidence_summary["recommendation"]["recovery_attempt_status"] == "result_persisted"
    assert len(db.evidence_summary["progress_events"]) >= 5
    assert db.evidence_summary["progress_events"][-1]["engines"][0]["engine"] == "guardian"
    assert comparison["status"] == "unavailable"
    assert recommendation["status"] == "unavailable"


def test_collaboration_unavailable_consultation_is_not_a_negative_finding(monkeypatch):
    async def fake_context(db, workspace_id, engine):
        return {
            "observed_at": "2026-11-16T00:00:00+00:00",
            "sources": {"tables": [], "status": {}, "partial": True, "unavailable_tables": ["daily_summaries"]},
            "evidence": {},
            "execution_authority": "none",
        }

    class FakeGateway:
        async def complete_async_structured(self, *_args, **_kwargs):
            return SimpleNamespace(ok=False, data=None, provider=None, model=None)

        async def complete_async(self, prompt, **kwargs):
            if kwargs["max_tokens"] == 700:
                return SimpleNamespace(ok=False, text="", provider=None, model=None)
            return SimpleNamespace(
                ok=True, text="Synthesis notes unavailable consultation as unknown.",
                provider="test-provider", model="test-model", ai_receipt=None, request_id="final"
            )

    monkeypatch.setattr(ai_chat, "_load_engine_context", fake_context)
    db = FakeCollaborationDB()
    reply, _, consultations, _, _ = asyncio.run(
        ai_chat._run_engine_collaboration(
            FakeGateway(), db, "workspace-a", "Check security posture", ["guardian"], "run-456"
        )
    )
    assert consultations[0]["status"] == "outcome_unknown"
    assert "not treated as a negative finding" in reply


def test_director_structured_stages_use_gateway_supported_signature():
    class StrictStructuredGateway:
        def __init__(self):
            self.correlations = []

        async def complete_async_structured(
            self, prompt, *, schema_hint, workspace_id, temperature,
            max_tokens, required_keys, caller, response_schema, correlation_id=None,
        ):
            self.correlations.append(correlation_id)
            assert workspace_id == "workspace-a"
            assert caller == "director"
            assert response_schema["type"] == "object"
            if "agreements" in required_keys:
                data = {
                    "agreements": [],
                    "disagreements": [],
                    "unresolved_questions": [],
                    "limitations": [],
                }
            else:
                data = {
                    "headline": "Assessment complete",
                    "recommendation": "Continue advisory validation.",
                    "priority_actions": [],
                    "supporting_engines": ["guardian", "ai_brain"],
                    "risks": [],
                    "unresolved_questions": [],
                    "success_criteria": ["Both stages return validated structured data."],
                    "constraints": ["Advisory only; no execution authority."],
                }
            return SimpleNamespace(
                ok=True, data=data, provider="test-provider", model="test-model",
                reason=None, finish_reason="stop", request_id=correlation_id,
            )

    consultations = [
        {
            "engine": engine,
            "status": "completed",
            "consultation": f"{engine} advisory",
            "sources": {
                "partial": False,
                "status": {f"{engine}_records": {"status": "available", "records": 1}},
            },
        }
        for engine in ("guardian", "ai_brain")
    ]
    gateway = StrictStructuredGateway()

    comparison = asyncio.run(ai_chat._compare_engine_evidence(
        gateway, "workspace-a", "Assess readiness", consultations,
        correlation_id="run-structured:comparison",
    ))
    recommendation = asyncio.run(ai_chat._build_director_recommendation(
        gateway, "workspace-a", "Assess readiness", consultations, comparison,
        correlation_id="run-structured:recommendation",
    ))

    assert comparison["status"] == "available"
    assert recommendation["status"] == "available"
    assert recommendation["authority"] == "none"
    assert gateway.correlations == ["run-structured:comparison", "run-structured:recommendation"]


def test_empty_successful_sources_are_valid_evidence_references():
    class EmptyEvidenceGateway:
        async def complete_async_structured(self, prompt, *, schema_hint, workspace_id,
                                           temperature, max_tokens, required_keys,
                                           caller, response_schema, correlation_id=None):
            if "agreements" in required_keys:
                assert '"ai_brain:workforce_events"' in prompt
                data = {"agreements": [], "disagreements": [], "unresolved_questions": [], "limitations": []}
            else:
                data = {
                    "headline": "Evidence incomplete", "recommendation": "Defer readiness.",
                    "priority_actions": [], "supporting_engines": ["guardian", "ai_brain"],
                    "risks": [], "unresolved_questions": [], "success_criteria": [], "constraints": [],
                }
            return SimpleNamespace(ok=True, data=data, provider="test", model="test")

    consultations = [
        {"engine": "guardian", "status": "completed", "consultation": "Evidence present.",
         "sources": {"status": {"daily_summaries": {"status": "available", "records": 1}}}},
        {"engine": "ai_brain", "status": "completed", "consultation": "No workforce events found.",
         "sources": {"status": {"workforce_events": {"status": "empty", "records": 0}}}},
    ]
    comparison = asyncio.run(ai_chat._compare_engine_evidence(
        EmptyEvidenceGateway(), "workspace-a", "Assess evidence", consultations
    ))
    assert comparison["status"] == "available"


def test_structured_stage_recovery_retries_once_and_requires_complete_keys():
    class RecoveryGateway:
        def __init__(self):
            self.calls = 0
        async def complete_async_structured(self, prompt, *, schema_hint, workspace_id,
                                           temperature, max_tokens, required_keys,
                                           caller, response_schema, correlation_id=None):
            self.calls += 1
            return SimpleNamespace(ok=True, data={key: [] for key in required_keys}, provider="test", model="recovered")
    gateway = RecoveryGateway()
    schema = {"type": "object"}
    keys = ["agreements", "disagreements", "unresolved_questions", "limitations"]
    result = asyncio.run(ai_chat._retry_structured_stage(gateway, "task", schema, keys, "workspace-a", "test"))
    assert result.ok is True
    assert result.data.keys() == set(keys)
    assert gateway.calls == 1



def test_structured_payload_validation_rejects_missing_and_wrong_typed_fields():
    schema = {"type": "object", "properties": {
        "headline": {"type": "string"},
        "risks": {"type": "array"},
    }}
    required = ["headline", "risks"]
    assert not ai_chat._structured_payload_is_valid(
        SimpleNamespace(ok=True, data={"headline": "Ready"}), required, schema
    )
    assert not ai_chat._structured_payload_is_valid(
        SimpleNamespace(ok=True, data={"headline": "Ready", "risks": "none"}), required, schema
    )
    assert not ai_chat._structured_payload_is_valid(
        SimpleNamespace(ok=False, data={"headline": "Ready", "risks": []}), required, schema
    )
    assert ai_chat._structured_payload_is_valid(
        SimpleNamespace(ok=True, data={"headline": "Defer", "risks": []}), required, schema
    )


def test_structured_recovery_rejects_wrong_typed_required_fields():
    class WrongTypeRecoveryGateway:
        async def complete_async_structured(self, prompt, *, schema_hint, workspace_id,
                                           temperature, max_tokens, required_keys,
                                           caller, response_schema, correlation_id=None):
            return SimpleNamespace(ok=True, data={key: "not-an-array" for key in required_keys},
                                   provider="test", model="invalid")
    schema = {"type": "object", "required": ["risks"],
              "properties": {"risks": {"type": "array"}}}
    result = asyncio.run(ai_chat._retry_structured_stage(
        WrongTypeRecoveryGateway(), "task", schema, ["risks"], "workspace-a", "test"
    ))
    assert result.ok is True
    assert not ai_chat._structured_payload_is_valid(result, ["risks"], schema)

def test_interrupted_collaboration_persistence_uses_schema_supported_running_status():
    db = FakeCollaborationDB()
    db.evidence_summary = {"phase": "consulting", "progress_events": [{"sequence": 1}]}
    result = asyncio.run(ai_chat._persist_interrupted_collaboration_unknown(
        db, "workspace-a", "run-unknown", RuntimeError("provider interruption")
    ))
    assert result["phase"] == "interrupted_unknown"
    assert result["interruption"]["classification"] == "outcome_unknown"
    assert result["progress_events"] == [{"sequence": 1}]
    assert db.last_update.keys() == {"evidence_summary"}
    assert "status" not in db.last_update
    assert "completed_at" not in db.last_update


def test_engine_context_distinguishes_empty_success_from_unavailable_query():
    class Query:
        def __init__(self, db, table):
            self.db = db
            self.table = table
            self.filters = []
            self.ordering = None
            self.row_limit = None

        def select(self, *_args):
            return self

        def eq(self, column, value):
            self.filters.append((column, value))
            return self

        def order(self, column, *, desc=False):
            self.ordering = (column, desc)
            return self

        def limit(self, value):
            self.row_limit = value
            return self

        def execute(self):
            self.db.calls.append({
                "table": self.table,
                "filters": list(self.filters),
                "ordering": self.ordering,
                "limit": self.row_limit,
            })
            if self.table == "director_observations":
                raise RuntimeError("simulated source query failure")
            return SimpleNamespace(data=[])

    class DB:
        def __init__(self):
            self.calls = []

        def table(self, name):
            return Query(self, name)

    db = DB()
    context = asyncio.run(ai_chat._load_engine_context(db, "workspace-a", "ai_brain"))

    statuses = context["sources"]["status"]
    assert statuses["agent_workforce_events"] == {"status": "empty", "records": 0}
    assert statuses["director_observations"] == {"status": "unavailable", "records": 0}
    assert context["sources"]["partial"] is True
    assert context["sources"]["unavailable_tables"] == ["director_observations"]
    assert context["evidence"]["workforce_events"] == []
    assert context["evidence"]["director_observations"] == []
    assert [call["table"] for call in db.calls] == [
        "agent_workforce_events", "director_observations"
    ]
    assert all(call["filters"] == [("workspace_id", "workspace-a")] for call in db.calls)
    assert db.calls[0]["ordering"] == ("occurred_at", True)
    assert db.calls[1]["ordering"] == ("timestamp", True)
    assert all(call["limit"] > 0 for call in db.calls)


def test_content_engine_context_is_workspace_scoped_and_classifies_empty_vs_unavailable():
    class Query:
        def __init__(self, db, table):
            self.db = db
            self.table = table
            self.filters = []
            self.ordering = None
            self.row_limit = None

        def select(self, *_args):
            return self

        def eq(self, column, value):
            self.filters.append((column, value))
            return self

        def order(self, column, *, desc=False):
            self.ordering = (column, desc)
            return self

        def limit(self, value):
            self.row_limit = value
            return self

        def execute(self):
            self.db.calls.append({
                "table": self.table,
                "filters": list(self.filters),
                "ordering": self.ordering,
                "limit": self.row_limit,
            })
            if self.table == "ai_profiles":
                raise RuntimeError("simulated profile source failure")
            return SimpleNamespace(data=[])

    class DB:
        def __init__(self):
            self.calls = []

        def table(self, name):
            return Query(self, name)

    db = DB()
    context = asyncio.run(ai_chat._load_engine_context(db, "workspace-content-a", "content"))

    statuses = context["sources"]["status"]
    assert statuses["post_history"] == {"status": "empty", "records": 0}
    assert statuses["ai_profiles"] == {"status": "unavailable", "records": 0}
    assert context["sources"]["partial"] is True
    assert context["sources"]["unavailable_tables"] == ["ai_profiles"]
    assert context["evidence"]["recent_content"] == []
    assert context["evidence"]["writing_profiles"] == []
    assert [call["table"] for call in db.calls] == ["post_history", "ai_profiles"]
    assert all(call["filters"] == [("workspace_id", "workspace-content-a")] for call in db.calls)
    assert db.calls[0]["ordering"] == ("created_at", True)
    assert db.calls[1]["ordering"] == ("updated_at", True)
    assert all(call["limit"] > 0 for call in db.calls)
