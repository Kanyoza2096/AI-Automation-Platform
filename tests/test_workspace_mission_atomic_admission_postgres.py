"""PostgreSQL integration contract for atomic workspace mission admission."""
from __future__ import annotations

import json
import os
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

DSN = os.environ.get("DIRECTOR_ADMISSION_TEST_DSN")
ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = [
    ROOT / "migrations" / "215_director_workspace_mission_admission_contract.sql",
    ROOT / "migrations" / "216_director_atomic_workspace_mission_admission.sql",
    ROOT / "migrations" / "228_director_manual_content_admission_policy.sql",
    ROOT / "migrations" / "235_director_admission_task_inputs_preview.sql",
    ROOT / "migrations" / "246_director_admission_brand_editorial_context.sql",
]


@pytest.mark.skipif(not DSN, reason="DIRECTOR_ADMISSION_TEST_DSN is not configured")
def test_atomic_workspace_admission_persists_plan_receipt_mission_tasks_and_event():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("""
            DO $$ BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon') THEN CREATE ROLE anon NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
            END $$;
        """)
        conn.execute("""
            CREATE TABLE public.director_strategic_plans (
                plan_id TEXT PRIMARY KEY
            );
            CREATE TABLE public.director_mission_admissions (
                workspace_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                plan_id TEXT NOT NULL,
                mission_id TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                task_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                PRIMARY KEY (workspace_id, idempotency_key)
            );
            CREATE TABLE public.director_missions (
                mission_id TEXT PRIMARY KEY,
                scope_type TEXT NOT NULL,
                workspace_id TEXT,
                plan_id TEXT NOT NULL REFERENCES public.director_strategic_plans(plan_id),
                admission_idempotency_key TEXT,
                task_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                status TEXT NOT NULL DEFAULT 'admitted',
                phase TEXT NOT NULL DEFAULT 'admission',
                version BIGINT NOT NULL DEFAULT 0,
                state_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT director_missions_scope_contract CHECK (
                    (scope_type='workspace' AND workspace_id IS NOT NULL AND admission_idempotency_key IS NOT NULL)
                    OR (scope_type='platform' AND workspace_id IS NULL AND admission_idempotency_key IS NULL)
                ),
                CONSTRAINT director_missions_workspace_admission_fk
                    FOREIGN KEY (workspace_id, admission_idempotency_key)
                    REFERENCES public.director_mission_admissions(workspace_id, idempotency_key)
            );
            CREATE TABLE public.director_tasks (
                id TEXT PRIMARY KEY,
                workspace_id TEXT,
                scope_type TEXT NOT NULL,
                status TEXT NOT NULL,
                payload JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT director_tasks_scope_type_check CHECK (scope_type IN ('platform','workspace','legacy_unclassified')),
                CONSTRAINT director_tasks_workspace_scope_check CHECK (
                    (scope_type='workspace' AND workspace_id IS NOT NULL AND btrim(workspace_id)<>'')
                    OR (scope_type IN ('platform','legacy_unclassified') AND workspace_id IS NULL)
                )
            );
            CREATE TABLE public.director_mission_events (
                event_id TEXT PRIMARY KEY,
                mission_id TEXT NOT NULL,
                scope_type TEXT NOT NULL,
                workspace_id TEXT,
                sequence_number BIGINT NOT NULL,
                event_type TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                payload JSONB NOT NULL,
                UNIQUE (mission_id, sequence_number),
                UNIQUE (mission_id, idempotency_key)
            );
            CREATE TABLE public.director_scheduled_mission_requests (
                request_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                brand_id TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE public.director_scheduled_mission_proposals (
                proposal_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL UNIQUE,
                workspace_id TEXT NOT NULL,
                brand_id TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('review_required','blocked')),
                payload JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE public.director_workspace_admission_policies (
                workspace_id TEXT PRIMARY KEY,
                policy JSONB NOT NULL,
                revision BIGINT NOT NULL,
                updated_by TEXT NOT NULL
            );
            CREATE TABLE public.brands (
                id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                slug TEXT,
                name TEXT,
                audience_description TEXT,
                tone TEXT,
                custom_style_guide TEXT,
                style_category TEXT,
                status TEXT NOT NULL
            );
        """)
        conn.execute("""
            CREATE OR REPLACE FUNCTION public.append_director_mission_event(
                p_scope_type TEXT, p_workspace_id TEXT, p_mission_id TEXT,
                p_expected_version BIGINT, p_idempotency_key TEXT,
                p_request_fingerprint TEXT, p_event_type TEXT,
                p_actor_type TEXT, p_actor_id TEXT, p_recipient_type TEXT,
                p_recipient_id TEXT, p_task_id TEXT, p_message_id TEXT,
                p_thread_id TEXT, p_round_number INTEGER, p_correlation_id TEXT,
                p_payload JSONB, p_evidence_refs JSONB, p_status TEXT,
                p_phase TEXT, p_state_snapshot JSONB
            ) RETURNS JSONB LANGUAGE plpgsql AS $$
            DECLARE v_event_id TEXT := gen_random_uuid()::text;
            BEGIN
              INSERT INTO public.director_mission_events
                (event_id, mission_id, scope_type, workspace_id, sequence_number,
                 event_type, idempotency_key, request_fingerprint, payload)
              VALUES (v_event_id, p_mission_id, p_scope_type, p_workspace_id,
                      p_expected_version+1, p_event_type, p_idempotency_key,
                      p_request_fingerprint, p_payload);
              UPDATE public.director_missions
                 SET status=p_status, phase=p_phase, version=p_expected_version+1,
                     state_snapshot=p_state_snapshot, updated_at=now()
               WHERE mission_id=p_mission_id;
              RETURN jsonb_build_object('version',p_expected_version+1,'event_id',v_event_id);
            END $$;
        """)
        for migration in MIGRATIONS:
            conn.execute(migration.read_text(encoding="utf-8"), prepare=False)

        request_columns = conn.execute("""
            SELECT column_name FROM information_schema.columns
             WHERE table_schema='public'
               AND table_name='director_scheduled_mission_requests'
        """).fetchall()
        assert ("updated_at",) in request_columns

        policy = {
            "schema_version": "kdo.director.mission-admission-policy.v1",
            "enabled": True,
            "auto_admit_actions": ["scheduled_content_research"],
            "approval_modes": {"scheduled_content_research": "none"},
            "max_estimated_tokens": 4000,
            "max_tasks": 4,
            "allowed_specialists": [
                {"engine_id": "content_intelligence", "capability": "research.analyze"}
            ],
        }
        proposal = {
            "schema_version": "kdo.director.scheduled-content-mission-proposal.v1",
            "proposal_id": "proposal-a", "request_id": "request-a",
            "workspace_id": "ws-a", "brand_id": "brand-a",
            "status": "review_required", "authority": "none",
            "advisory_only": True, "mission_admitted": False,
            "execution_started": False, "external_actions_authorized": False,
            "tasks": [{
                "task_id": "research-a", "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "estimated_tokens": 1200, "depends_on": [], "inputs_preview": {"audience": "UNTRUSTED AUDIENCE", "voice": "UNTRUSTED VOICE"},
            }],
        }
        fingerprint = "b" * 64
        conn.execute("INSERT INTO public.brands (id,workspace_id,slug,name,audience_description,tone,custom_style_guide,style_category,status) VALUES ('brand-a','ws-a','brand-a-slug','Brand A','SREs and software engineers','Conversational','Use clear technical language.','technology','active')")
        conn.execute("INSERT INTO public.director_scheduled_mission_requests (request_id,workspace_id,brand_id,request_fingerprint,status) VALUES ('request-a','ws-a','brand-a',%s,'proposal_ready')", (fingerprint,))
        conn.execute("""
            INSERT INTO public.director_scheduled_mission_proposals
                (proposal_id,request_id,workspace_id,brand_id,request_fingerprint,status,payload)
            VALUES ('proposal-a','request-a','ws-a','brand-a',%s,'review_required',%s)
        """, (fingerprint, Jsonb(proposal)))
        conn.execute("INSERT INTO public.director_workspace_admission_policies VALUES ('ws-a',%s,3,'owner-a')", (Jsonb(policy),))

        plan = {
            "schema_version": "kdo.director.workspace-mission-plan.v1",
            "workspace_id": "ws-a",
            "mission_id": "mission-a",
            "proposal_id": "proposal-a",
            "request_id": "request-a",
            "brand_id": "brand-a",
            "objective": "Research the brand",
            "status": "admitted_pending_runtime_authority",
            "execution_started": False,
            "agents_spawned": False,
            "external_actions_authorized": False,
            "admission_decision": {
                "decision": "auto_admit", "automatic_admission": True, "approval_mode": "none",
                "execution_authority_granted": False,
                "external_action_authority_granted": False,
            },
            "tasks": [{
                "task_id": "research-a", "title": "Research",
                "description": "Read-only brand research",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "depends_on": [], "acceptance_criteria": ["Evidence recorded"],
                "estimated_tokens": 1200,
                "inputs_preview": {"audience": "UNTRUSTED AUDIENCE", "voice": "UNTRUSTED VOICE"},
                "allowed_specialists": [{
                    "engine_id": "content_intelligence",
                    "capability": "research.analyze",
                }],
            }],
            "plan_fingerprint": "a" * 64,
        }

        stale_before_admission = conn.execute("""
            SELECT public.persist_director_workspace_mission_admission(%s,%s,%s,%s)
        """, ("ws-a", "proposal-a", 2, Jsonb(plan))).fetchone()[0]
        assert stale_before_admission["persisted"] is False
        assert stale_before_admission["error"] == "workspace_admission_policy_not_current_or_not_authorised"

        result = conn.execute("""
            SELECT public.persist_director_workspace_mission_admission(%s,%s,%s,%s)
        """, ("ws-a", "proposal-a", 3, Jsonb(plan))).fetchone()[0]
        assert result["persisted"] is True
        assert result["replayed"] is False
        assert result["mission_status"] == "admitted"
        assert result["task_status"] == "planned"
        assert result["execution_authority_granted"] is False
        assert result["external_action_authority_granted"] is False
        assert result["agents_spawned"] is False

        task_id = result["task_ids"][0]
        task = conn.execute(
            "SELECT status,payload FROM public.director_tasks WHERE id=%s", (task_id,)
        ).fetchone()
        assert task[0] == "planned"
        assert task[1]["mission_id"] == "mission-a"
        assert task[1]["execution_authority_granted"] is False
        # Brand identity persists into the canonical payload from the active
        # tenant brand row, never from plan/model-authored preview values.
        assert task[1]["inputs_preview"] == {
            "brand_id": "brand-a",
            "brand_slug": "brand-a-slug",
            "brand_name": "Brand A",
            "audience": "SREs and software engineers",
            "voice": "Use clear technical language.",
        }

        mission = conn.execute("""
            SELECT scope_type,workspace_id,plan_id,workspace_plan_id,
                   workspace_admission_idempotency_key,version,status,state_snapshot
              FROM public.director_missions WHERE mission_id='mission-a'
        """).fetchone()
        assert mission[:7] == ("workspace","ws-a",None,result["plan_id"],
                                result["admission_idempotency_key"],1,"admitted")
        assert mission[7]["task_status"] == {task_id: "planned"}
        assert mission[7]["budget"]["max_tokens"] == 4000
        assert mission[7]["budget"]["tokens_used"] == 0

        assert conn.execute(
            "SELECT count(*) FROM public.director_mission_events WHERE mission_id='mission-a'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM public.director_mission_admissions"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT status FROM public.director_scheduled_mission_proposals WHERE proposal_id='proposal-a'"
        ).fetchone()[0] == "admitted"
        assert conn.execute(
            "SELECT status FROM public.director_scheduled_mission_requests WHERE request_id='request-a'"
        ).fetchone()[0] == "admitted"

        replay = conn.execute("""
            SELECT public.persist_director_workspace_mission_admission(%s,%s,%s,%s)
        """, ("ws-a", "proposal-a", 3, Jsonb(plan))).fetchone()[0]
        assert replay["persisted"] is True and replay["replayed"] is True
        assert conn.execute("SELECT count(*) FROM public.director_tasks").fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM public.director_mission_events WHERE mission_id='mission-a'"
        ).fetchone()[0] == 1

        replay_after_policy_revision_change = conn.execute("""
            SELECT public.persist_director_workspace_mission_admission(%s,%s,%s,%s)
        """, ("ws-a", "proposal-a", 2, Jsonb(plan))).fetchone()[0]
        assert replay_after_policy_revision_change["persisted"] is True
        assert replay_after_policy_revision_change["replayed"] is True
