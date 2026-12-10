"""V1.5 Business Understanding -> Playbook -> Provisioning kernel.

The LLM is an untrusted interpreter. Playbooks and provisioning are
deterministic and workspace-scoped. Provisioning never grants execution
authority; worker identity, permissions, policy, approvals and Action
Kernel remain separate.

V1.5.1 (2026-10-28) — SIGNATURE FIX FOR GATEWAY CALL:

  Removed the `capability="structured_json"` kwarg from the
  `complete_async_structured()` call. That method hardcodes capability
  internally; passing it explicitly raised:

      LLMGateway.complete_structured() got an unexpected keyword argument
      'capability'

  Every understand_business call was falling through to the deterministic
  fallback because of this TypeError.

V1.5 (2026-10-27) — INTERNAL GATEWAY EXTRACTION:

  `understand_business` previously reached an external OpenAI-compatible
  endpoint gated on KDO_AI_BASE_URL and KDO_AI_API_KEY. Neither was ever
  set in production, so every call returned the deterministic fallback
  (source="deterministic", confidence=0.55, generic goals, empty audience).

  Now: calls the platform's internal LLM gateway directly via
  get_llm_gateway().complete_async_structured(). No external HTTP, no
  env vars, no proxy. Same gateway used by content_engine, tool_agent,
  and the Director.
"""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger("kanyoza.services.business_onboarding")


def _resolve_onboarding_registry_backend(workers, registry_dsn: str) -> str:
    """Select the only supported persistence plane for worker identities."""
    if not workers:
        return "none"
    if not str(registry_dsn or "").strip():
        raise RuntimeError("onboarding_registry_store_required")
    return "postgres_v71"


def _persist_onboarding_default_denials(registry_store, identity, plan_id: str) -> None:
    """Persist explicit DENY rows for every onboarding capability.

    Onboarding creates proposed identities only. Declaring a capability is not
    permission to use it, so every declared capability starts with a durable
    DENY. The deterministic permission IDs make retries idempotent; existing
    records are verified and never overwritten.
    """
    import hashlib
    from services.v71_2_agent_capability_permissions import (
        AgentCapabilityPermission, PermissionEffect,
    )

    existing = {
        str(row.get("permission_id")): row
        for row in registry_store.list_permissions(identity.workspace_id)
    }
    for capability in sorted(set(identity.declared_capabilities)):
        digest = hashlib.sha256(
            f"{plan_id}:{identity.workspace_id}:{identity.agent_id}:{capability}".encode()
        ).hexdigest()[:32]
        permission = AgentCapabilityPermission(
            permission_id=f"onboard-deny-{digest}",
            workspace_id=identity.workspace_id,
            agent_id=identity.agent_id,
            capability=capability,
            effect=PermissionEffect.DENY,
            scope={},
            version="1",
        )
        permission = AgentCapabilityPermission(**{
            **permission.__dict__,
            "permission_fingerprint": permission.fingerprint(),
        })
        row = existing.get(permission.permission_id)
        expected = {
            "permission_id": permission.permission_id,
            "workspace_id": permission.workspace_id,
            "agent_id": permission.agent_id,
            "capability": permission.capability,
            "effect": permission.effect.value,
            "scope_json": "{}",
            "version": permission.version,
            "permission_fingerprint": permission.permission_fingerprint,
        }
        if row is None:
            registry_store.save_permission(permission)
        elif any(
            (row.get(key) if key != "scope_json" else (
                row.get(key) if isinstance(row.get(key), str) else
                json.dumps(row.get(key) or {}, sort_keys=True, separators=(",", ":"))
            )) != value
            for key, value in expected.items()
        ):
            raise ValueError("onboarding_default_permission_conflict")

PLAYBOOK_DIR = Path(__file__).resolve().parent.parent / "playbooks"
SUPPORTED = {"creative_agency", "coffee_shop", "generic"}


# ═══════════════════════════════════════════════════════════════════════════
# Data types
# ═══════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class BusinessProfile:
    business_type: str
    industry: str
    size: str
    location: str
    goals: tuple[str, ...]
    channels: tuple[str, ...]
    products: tuple[str, ...]
    audience: str
    confidence: float
    source: str


@dataclass(frozen=True)
class Playbook:
    business_type: str
    industry: str
    default_workers: tuple[dict[str, Any], ...]
    default_connectors: tuple[str, ...]
    default_content_pillars: tuple[str, ...]
    default_rules: tuple[dict[str, Any], ...]


# ═══════════════════════════════════════════════════════════════════════════
# Deterministic fallback (keyword-based extraction)
# ═══════════════════════════════════════════════════════════════════════════


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]+", text.lower()))


def _fallback_profile(description: str) -> BusinessProfile:
    """Deterministic keyword-based extraction. Always available."""
    t = _tokens(description)
    agency = bool(t & {"agency", "photography", "photographer", "video", "editing", "creative"})
    coffee = bool(t & {"coffee", "cafe", "café", "shop", "regulars", "customers"}) and bool(t & {"coffee", "cafe", "café"})
    if agency:
        bt, industry = "creative_agency", "media_services"
        products = tuple(
            x for x, present in [
                ("photography", "photograph" in t or "photography" in t),
                ("video_editing", "video" in t or "editing" in t),
                ("social_media_management", "social" in t),
            ] if present
        )
    elif coffee:
        bt, industry = "coffee_shop", "food_and_beverage"
        products = ("coffee", "food_and_beverage")
    else:
        bt, industry = "generic", "general"
        products = ()
    goals = []
    mapping = [
        ("acquire_more_clients", {"clients", "client", "acquire", "customers", "customer"}),
        ("consistent_social_presence", {"post", "posting", "social", "instagram"}),
        ("lead_follow_up", {"lead", "follow", "followup", "follow_up"}),
        ("customer_retention", {"regulars", "retention", "repeat", "back"}),
        ("website_presence", {"website", "site"}),
    ]
    for goal, words in mapping:
        if t & words:
            goals.append(goal)
    channels = [x for x in ("instagram", "linkedin", "whatsapp", "website") if x in t]
    if bt == "creative_agency" and not channels:
        channels = ["instagram", "linkedin", "website", "whatsapp"]
    if bt == "coffee_shop" and not channels:
        channels = ["instagram", "website", "whatsapp"]
    return BusinessProfile(
        bt, industry,
        "micro" if len(description) < 1000 else "small",
        "", tuple(dict.fromkeys(goals)), tuple(channels), products, "",
        0.55, "deterministic",
    )


# ═══════════════════════════════════════════════════════════════════════════
# LLM-backed extraction (via internal gateway)
# ═══════════════════════════════════════════════════════════════════════════


async def understand_business(description: str) -> BusinessProfile:
    """Extract a business profile via the internal LLM gateway.

    Deterministic extraction always runs first as a baseline. If the
    gateway returns a valid structured payload, the LLM-extracted profile
    is returned (source="ai"). Otherwise the deterministic fallback is
    returned (source="deterministic").

    The LLM path is not gated on any env var — the gateway is a
    first-class platform service. If the caller is not in the gateway's
    LLM_ALLOWED_CALLERS list, the gateway returns ok=False and we log a
    warning. Add "business_onboarding" to _DEFAULT_ALLOWED_CALLERS in
    ai/gateway.py to enable.
    """
    description = str(description or "").strip()
    if not description:
        raise ValueError("business description is required")

    fallback = _fallback_profile(description)

    try:
        from ai.gateway import get_llm_gateway
    except Exception as exc:
        logger.warning(
            "understand_business: gateway import failed (%s) — deterministic fallback",
            exc,
        )
        return fallback

    schema = {
        "business_type": "creative_agency|coffee_shop|generic",
        "industry": "string",
        "size": "micro|small|medium|unknown",
        "location": "string",
        "goals": ["string"],
        "channels": ["instagram|linkedin|whatsapp|website|email|other"],
        "products": ["string"],
        "audience": "string",
        "confidence": 0.0,
    }
    prompt = (
        "Extract a business profile from the user's description. "
        "Return JSON only. Never invent facts. Use generic when uncertain. "
        "Schema: " + json.dumps(schema) + "\n\n"
        "Description:\n" + description[:6000]
    )

    try:
        # NOTE: complete_async_structured() hardcodes capability internally.
        # Do NOT pass capability="structured_json" — the method does not
        # accept it and every call would raise TypeError.
        result = await get_llm_gateway().complete_async_structured(
            prompt,
            required_keys=["business_type", "goals", "channels"],
            caller="business_onboarding",
            temperature=0,
            max_tokens=1500,
        )
    except Exception as exc:
        logger.warning(
            "understand_business: gateway call raised (%s) — deterministic fallback",
            exc,
        )
        return fallback

    if not result.ok:
        logger.warning(
            "understand_business: gateway declined (reason=%s mode=%s) "
            "— deterministic fallback",
            result.reason,
            getattr(result.mode, "value", result.mode),
        )
        return fallback

    data = result.data or {}
    if not isinstance(data, dict):
        logger.warning(
            "understand_business: gateway returned non-dict (%s) — deterministic fallback",
            type(data).__name__,
        )
        return fallback

    bt = str(data.get("business_type") or "generic").strip().lower()
    if bt not in SUPPORTED:
        bt = "generic"

    try:
        confidence = max(0.0, min(1.0, float(data.get("confidence", 0))))
    except (TypeError, ValueError):
        confidence = 0.5

    logger.info(
        "understand_business: LLM extraction ok type=%s confidence=%.2f "
        "provider=%s model=%s latency_ms=%.0f",
        bt, confidence, result.provider, result.model, result.latency_ms,
    )

    return BusinessProfile(
        bt,
        str(data.get("industry") or fallback.industry)[:120],
        str(data.get("size") or "unknown"),
        str(data.get("location") or "")[:120],
        tuple(str(x) for x in data.get("goals") or [])[:20],
        tuple(str(x) for x in data.get("channels") or [])[:20],
        tuple(str(x) for x in data.get("products") or [])[:20],
        str(data.get("audience") or "")[:500],
        confidence,
        "ai",
    )


# ═══════════════════════════════════════════════════════════════════════════
# Playbook loading + plan construction (deterministic)
# ═══════════════════════════════════════════════════════════════════════════


def load_playbook(business_type: str) -> Playbook:
    safe = business_type if business_type in SUPPORTED else "generic"
    data = yaml.safe_load((PLAYBOOK_DIR / f"{safe}.yaml").read_text(encoding="utf-8"))
    return Playbook(
        str(data["business_type"]),
        str(data.get("industry") or "general"),
        tuple(data.get("default_workers") or ()),
        tuple(data.get("default_connectors") or ()),
        tuple(data.get("default_content_pillars") or ()),
        tuple(data.get("default_rules") or ()),
    )


def build_business_plan(profile: BusinessProfile, playbook: Playbook) -> dict[str, Any]:
    goals = set(profile.goals)
    workers = [
        w for w in playbook.default_workers
        if not (
            w["role"] == "customer_retention"
            and "customer_retention" not in goals
            and profile.business_type != "coffee_shop"
        )
    ]
    connectors = list(playbook.default_connectors)
    return {
        "plan_id": "plan_" + uuid.uuid4().hex[:20],
        "business_profile": profile.__dict__ | {
            "goals": list(profile.goals),
            "channels": list(profile.channels),
            "products": list(profile.products),
        },
        "playbook": playbook.business_type,
        "workers": workers,
        "connectors": connectors,
        "content_pillars": list(playbook.default_content_pillars),
        "rules": list(playbook.default_rules),
        "readiness": "needs_connectors" if connectors else "ready",
    }


# ═══════════════════════════════════════════════════════════════════════════
# Kernel (workspace-scoped, deterministic persistence)
# ═══════════════════════════════════════════════════════════════════════════


class BusinessOnboardingKernel:
    """Deterministic provisioning kernel. DB client is required."""

    def __init__(self, db):
        if db is None:
            raise ValueError(
                "BusinessOnboardingKernel requires a non-None db client. "
                "See BusinessOnboardingServiceAdapter.__init__ for the "
                "resolution chain."
            )
        self.db = db

    async def plan(self, workspace_id: str, description: str) -> dict[str, Any]:
        profile = await understand_business(description)
        playbook = load_playbook(profile.business_type)
        return build_business_plan(profile, playbook)

    def _read_one(self, table: str, **filters: str) -> dict[str, Any] | None:
        query = self.db.table(table).select("*")
        for key, value in filters.items():
            query = query.eq(key, value)
        result = query.maybe_single().execute()
        data = getattr(result, "data", None)
        return dict(data) if isinstance(data, dict) else None

    @staticmethod
    def _same_fields(existing: dict[str, Any], expected: dict[str, Any], fields: tuple[str, ...]) -> bool:
        return all(existing.get(field) == expected.get(field) for field in fields)

    def _find_onboarding_brand(self, workspace_id: str, plan_id: str) -> dict[str, Any] | None:
        query = (
            self.db.table("brands").select("*")
            .eq("workspace_id", workspace_id)
            .contains("metadata", {"onboarding_plan_id": plan_id})
            .limit(2)
        )
        result = query.execute()
        rows = list(getattr(result, "data", None) or [])
        if len(rows) > 1:
            raise ValueError("onboarding_brand_reconciliation_ambiguous")
        return dict(rows[0]) if rows else None

    def _save_checkpoint(self, workspace_id: str, plan_id: str, provisioned: dict[str, Any],
                         *, status: str = "provisioning") -> None:
        self.db.table("business_onboarding_plans").update({
            "status": status, "provisioned": provisioned,
        }).eq("workspace_id", workspace_id).eq("plan_id", plan_id).execute()

    def provision(
        self,
        workspace_id: str,
        plan: dict[str, Any],
        *,
        activate: bool = False,
    ) -> dict[str, Any]:
        """Provision as a resumable saga; each resource is insert-once and verified on replay.

        The plan row is the saga coordinator. Supabase and the separate V71
        registry are not one transaction, so recovery is reconciliation rather
        than a claim of cross-database atomicity. Provisioning never activates
        workers or enables automation rules.
        """
        ws = str(workspace_id or "").strip()
        profile = plan["business_profile"]
        plan_id = str(plan["plan_id"] or "").strip()
        if not ws or not plan_id:
            raise ValueError("workspace_id and plan_id are required")

        workers = plan.get("workers", [])
        registry_dsn = os.getenv("KDO_AGENT_REGISTRY_DATABASE_URL", "").strip()
        # Worker identities and default-deny permissions share the
        # restricted registry persistence plane; there is no legacy fallback.
        configured_backend = _resolve_onboarding_registry_backend(workers, registry_dsn)
        existing = self._read_one(
            "business_onboarding_plans", workspace_id=ws, plan_id=plan_id
        )
        registry_store = None
        if existing:
            stored_plan = existing.get("plan")
            if stored_plan != plan:
                raise ValueError("onboarding_plan_id_conflict")
            if existing.get("status") in {"ready", "needs_connectors", "active"}:
                return {"plan": existing, "replayed": True}
            if existing.get("status") not in {"provisioning", "failed"}:
                raise ValueError("onboarding_plan_not_resumable")
            provisioned = dict(existing.get("provisioned") or {})
            if workers and "registry_backend" not in provisioned:
                raise RuntimeError(
                    "onboarding_registry_backend_unrecorded_requires_manual_reconciliation"
                )
            recorded_backend = provisioned.get("registry_backend", configured_backend)
            if recorded_backend != configured_backend:
                # Do not resume a legacy Supabase-backed saga: it may contain
                # identities without matching explicit DENY rows. Manual
                # reconciliation is required before it can be resumed.
                raise RuntimeError("onboarding_registry_backend_changed")
            configured_backend = recorded_backend
        else:
            if configured_backend == "postgres_v71":
                from services.v71_19_agent_registry_postgres_repository import PostgresAgentRegistryRepository
                registry_store = PostgresAgentRegistryRepository(database_url=registry_dsn)
                registry_store.verify(ws)
            self.db.table("business_onboarding_plans").insert({
                "plan_id": plan_id,
                "workspace_id": ws,
                "business_type": profile["business_type"],
                "profile": profile,
                "plan": plan,
                "status": "provisioning",
                "provisioned": {"workers": [], "rules": [], "brand": None,
                                "registry_backend": configured_backend},
            }).execute()
            provisioned = {"workers": [], "rules": [], "brand": None,
                           "registry_backend": configured_backend}

        if configured_backend == "postgres_v71" and registry_store is None:
            from services.v71_19_agent_registry_postgres_repository import PostgresAgentRegistryRepository
            registry_store = PostgresAgentRegistryRepository(database_url=registry_dsn)
            registry_store.verify(ws)
        stage = "brand"
        try:
            slug = re.sub(r"[^a-z0-9]+", "-", profile.get("business_type", "business").lower()).strip("-") or "business"
            recorded_brand_id = str(provisioned.get("brand") or "").strip()
            current_brand = (
                self._read_one("brands", id=recorded_brand_id)
                if recorded_brand_id else self._find_onboarding_brand(ws, plan_id)
            )
            # Older onboarding attempts used random brand IDs. Reuse a
            # recorded or metadata-discovered brand rather than orphaning it
            # and creating a second brand during recovery.
            brand_id = (
                str(current_brand.get("id"))
                if current_brand else (
                    recorded_brand_id or
                    "onboard_" + uuid.uuid5(uuid.NAMESPACE_URL, f"kdo:onboarding:{ws}:{plan_id}").hex[:16]
                )
            )
            brand = {
                "id": brand_id,
                "workspace_id": ws,
                "name": profile.get("business_type", "Business").replace("_", " ").title(),
                "slug": f"{slug}-{brand_id[-6:]}",
                "tone": "professional, warm",
                "language": "en",
                "audience_description": profile.get("audience") or "",
                "topic_categories": plan.get("content_pillars", []),
                "custom_topics": {},
                "posting_schedule": {"timezone": "UTC", "max_posts_per_day": 3},
                # Onboarding only registers a draft operational identity.
                # Active brands are discovered by BrandSchedulerManager and
                # can become eligible for scheduled content generation.
                "status": "paused",
                "metadata": {"onboarding_plan_id": plan_id},
            }
            if current_brand:
                if not self._same_fields(current_brand, brand, (
                    "id", "workspace_id", "name", "slug", "metadata"
                )):
                    raise ValueError("onboarding_brand_resource_conflict")
            else:
                self.db.table("brands").insert(brand).execute()
            provisioned["brand"] = brand_id
            self._save_checkpoint(ws, plan_id, provisioned)

            from services.v71_1_agent_identity import AgentIdentity, AgentStatus
            for worker in workers:
                stage = f"worker:{worker['role']}"
                aid = f"{worker['role']}:{ws}"
                identity = AgentIdentity(
                    agent_id=aid, workspace_id=ws,
                    name=worker["role"].replace("_", " ").title(),
                    purpose=str(worker["purpose"]), agent_class="business_worker",
                    version="1", status=AgentStatus.PROPOSED,
                    declared_capabilities=tuple(sorted({
                        str(cap) for cap in worker.get("capabilities", []) if str(cap).strip()
                    })),
                    metadata={"onboarding_plan_id": plan_id, "role": worker["role"]},
                )
                identity = AgentIdentity(**{
                    **identity.__dict__, "identity_fingerprint": identity.fingerprint(),
                })
                row = {
                    "workspace_id": ws, "agent_id": aid, "name": identity.name,
                    "purpose": identity.purpose, "agent_class": identity.agent_class,
                    "version": identity.version, "status": identity.status.value,
                    "declared_capabilities": list(identity.declared_capabilities),
                    "metadata": dict(identity.metadata),
                    "identity_fingerprint": identity.identity_fingerprint,
                }
                if registry_store is not None:
                    current = registry_store.get_agent_identity(workspace_id=ws, agent_id=aid)
                    if current is None:
                        registry_store.create_identity(identity)
                    elif not self._same_fields(current, row, tuple(row.keys())):
                        raise ValueError("onboarding_agent_identity_conflict")
                    _persist_onboarding_default_denials(registry_store, identity, plan_id)
                else:
                    raise RuntimeError("onboarding_registry_store_required")
                if aid not in provisioned.setdefault("workers", []):
                    provisioned["workers"].append(aid)
                    self._save_checkpoint(ws, plan_id, provisioned)

            for rule in plan.get("rules", []):
                stage = f"rule:{rule['id']}"
                rid = f"{plan_id}:{rule['id']}"
                expected = {
                    "rule_id": rid, "workspace_id": ws, "name": rule["name"],
                    "enabled": False, "condition": {}, "action": rule["action"],
                    "parameters": {"trigger": rule["trigger"], "onboarding_plan_id": plan_id},
                    "risk": rule.get("risk", "medium"), "version": 1,
                }
                current = self._read_one("business_automation_rules", rule_id=rid)
                if current is None:
                    self.db.table("business_automation_rules").insert(expected).execute()
                elif not self._same_fields(current, expected, tuple(expected.keys())):
                    raise ValueError("onboarding_rule_resource_conflict")
                if rid not in provisioned.setdefault("rules", []):
                    provisioned["rules"].append(rid)
                    self._save_checkpoint(ws, plan_id, provisioned)

            provisioned.pop("recovery", None)
            status = "needs_connectors" if plan.get("connectors") else "ready"
            self._save_checkpoint(ws, plan_id, provisioned, status=status)
            return {
                "plan_id": plan_id, "status": status, "provisioned": provisioned,
                "required_connectors": plan.get("connectors", []),
                "activation_allowed": bool(activate and status == "ready"),
            }
        except Exception:
            # Preserve completed checkpoints and leave a resumable failed plan.
            try:
                provisioned["recovery"] = {"last_failed_stage": stage}
                self._save_checkpoint(ws, plan_id, provisioned, status="failed")
            except Exception:
                logger.exception("business onboarding could not persist failure checkpoint plan_id=%s", plan_id)
            raise

