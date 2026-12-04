from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "director_phase0_evidence.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("director_phase0_evidence", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeQuery:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.filters = {}

    def select(self, *_args):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def in_(self, key, values):
        self.filters[key] = set(values)
        return self

    def lte(self, key, value):
        self.filters[key] = ("lte", value)
        return self

    def order(self, *_args, **_kwargs):
        return self

    def limit(self, _count):
        return self

    def execute(self):
        if self.table in self.db.unavailable:
            raise RuntimeError("relation does not exist")
        rows = list(self.db.rows.get(self.table, []))
        for key, expected in self.filters.items():
            if isinstance(expected, tuple) and expected[0] == "lte":
                rows = [row for row in rows if str(row.get(key) or "") <= str(expected[1])]
            elif isinstance(expected, set):
                rows = [row for row in rows if row.get(key) in expected]
            else:
                rows = [row for row in rows if str(row.get(key)) == str(expected)]
        return SimpleNamespace(data=rows)


class FakeDB:
    def __init__(self, rows, unavailable=()):
        self.rows = rows
        self.unavailable = set(unavailable)

    def table(self, name):
        return FakeQuery(self, name)


def test_probe_source_is_read_only():
    import ast

    tree = ast.parse(SCRIPT.read_text())
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    ]
    assert any(node.func.attr == "select" for node in calls)
    forbidden = {"insert", "update", "upsert", "delete", "rpc"}
    write_calls = [
        node for node in calls
        if node.func.attr in forbidden
        and not (
            node.func.attr == "insert"
            and ast.unparse(node.func.value) == "sys.path"
        )
    ]
    assert write_calls == []
    assert "read_only" in SCRIPT.read_text()


def test_collect_evidence_holds_unknown_run_without_receipts():
    module = _load_script()
    db = FakeDB({
        "director_collaboration_runs": [{
            "id": "run-1",
            "workspace_id": "ws-1",
            "status": "running",
            "requested_engines": ["brain"],
            "consultations": [],
            "synthesis": None,
            "evidence_summary": {},
            "completed_at": None,
        }],
        "director_collaboration_attempt_receipts": [],
        "director_worker_waves": [{
            "wave_id": "wave-1",
            "mission_id": "mission-1",
            "workspace_id": "ws-1",
            "status": "running",
            "lease_expires_at": "2000-01-01T00:00:00+00:00",
        }],
    })

    report = asyncio.run(module.collect_evidence(
        db, workspace_id="ws-1", run_limit=25, wave_limit=100,
    ))

    assert report["read_only"] is True
    assert report["provider_replay_invoked"] is False
    assert report["execution_authority_changed"] is False
    assert report["collaboration"]["recent_status_counts"] == {"running": 1}
    assessment = report["collaboration"]["assessments"][0]
    assert assessment["classification"] == "outcome_unknown"
    assert assessment["recovery_action"] == "hold_for_authoritative_reconciliation"
    assert assessment["safe_to_replay"] is False
    assert report["worker_waves"]["stale_wave_count"] == 1
    assert report["worker_waves"]["reconciliation_invoked"] is False


def test_collect_evidence_skips_assessment_without_workspace():
    module = _load_script()
    db = FakeDB({
        "director_collaboration_runs": [{
            "id": "run-1",
            "workspace_id": "ws-1",
            "status": "completed",
        }],
        "director_collaboration_attempt_receipts": [],
        "director_worker_waves": [],
    })

    report = asyncio.run(module.collect_evidence(db))

    assert report["collaboration"]["assessments"] == []
    assert report["collaboration"]["assessment_skipped"]
    assert report["collaboration"]["recent_status_counts"] == {"completed": 1}


def test_collect_evidence_reports_missing_optional_tables():
    module = _load_script()
    db = FakeDB(
        rows={
            "director_collaboration_runs": [{
                "id": "run-1",
                "workspace_id": "ws-1",
                "status": "running",
                "requested_engines": ["brain"],
                "consultations": [],
                "synthesis": None,
                "evidence_summary": {},
                "completed_at": None,
            }],
        },
        unavailable=(
            "director_collaboration_attempt_receipts",
            "director_worker_waves",
        ),
    )

    report = asyncio.run(module.collect_evidence(db, workspace_id="ws-1"))

    collaboration = report["collaboration"]
    assert collaboration["collaboration_runs_available"] is True
    assert collaboration["attempt_receipts_available"] is False
    assert collaboration["attempt_receipt_rows_read"] is None
    assert collaboration["assessments"][0]["error"] == "RuntimeError"
    assert report["worker_waves"]["stale_waves_available"] is False
    assert report["worker_waves"]["stale_wave_count"] is None
    assert report["worker_waves"]["reconciliation_invoked"] is False
