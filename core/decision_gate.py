"""
Phase B — Decision Gate.

No hand (pipeline publish / scheduler force-post) may run without a
decision_id issued by:
  - Reflex allow (tier-0 / not blocked), or
  - Director governance approve, or
  - Director auto on trivial risk

Species/master operators may supply decision_id="species_override:<reason>"
for emergency publish.
"""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Sequence

logger = logging.getLogger("kanyoza.core.decision_gate")


class DecisionSource(str, Enum):
    REFLEX_ALLOW = "reflex_allow"
    COUNCIL = "council"
    # Alias: the governance plane replaced the governance runtime, but the
    # persisted decision-source value stays "council" so stored DecisionGate
    # records keep resolving.
    GOVERNANCE = "council"
    DIRECTOR_AUTO = "director_auto"
    SPECIES_OVERRIDE = "species_override"
    LEGACY = "legacy"  # transition only
    ADVISORY = "advisory"  # advisory evidence; never authorizes execution


# Internal issuers that may mint a platform-scope decision for cross-workspace
# system workflows. This is an explicit allowlist, not a client-controlled
# string: request bodies never reach ``issue`` with this argument.
_TRUSTED_PLATFORM_SYSTEM_ISSUERS = frozenset({
    "publish_authorization.issue_internal_publish_decision",
    "recovery_guardian.governed_recovery",
})


@dataclass(frozen=True)
class PlatformSystemIssuer:
    """Server-side issuer identity for platform-scope system decisions."""

    name: str

    def __post_init__(self) -> None:
        if self.name not in _TRUSTED_PLATFORM_SYSTEM_ISSUERS:
            raise ValueError(f"untrusted platform system issuer: {self.name}")


def _authorized_platform_principal(principal: Any) -> bool:
    """Accept only a server-bound, human platform principal.

    Mirrors ``RequestContext.has_permission``: platform grants are human-only,
    Supabase-JWT, non-species, and require the narrow ``platform:authorize``
    permission (or a super-admin platform grant).
    """
    if principal is None:
        return False
    if getattr(principal, "principal_type", "") != "human":
        return False
    if getattr(principal, "auth_method", "") != "supabase_jwt":
        return False
    if bool(getattr(principal, "species_privileges", False)):
        return False
    if getattr(principal, "platform_role", "") != "super_admin":
        return False
    meta = getattr(principal, "metadata", None) or {}
    if (
        meta.get("authority_source") != "verified_kcpg_hmac"
        or meta.get("platform_role_source") != "verified_kcpg_hmac"
    ):
        return False
    has_permission = getattr(principal, "has_permission", None)
    if not callable(has_permission):
        return False
    try:
        return bool(has_permission("platform:authorize"))
    except Exception:
        return False


@dataclass
class Decision:
    decision_id: str
    source: DecisionSource
    workspace_id: str
    action_name: str
    approved: bool
    correlation_id: str
    risk_level: str = "unknown"
    reason: str = ""
    votes: list = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    metadata: Dict[str, Any] = field(default_factory=dict)
    # Sprint 2 — outcome feedback
    outcome: Optional[str] = None  # success | failure | partial | unknown
    outcome_at: Optional[datetime] = None
    outcome_score: Optional[float] = None
    outcome_source: Optional[str] = None  # bus | engagement | human | plugin
    platform_post_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "source": self.source.value,
            "workspace_id": self.workspace_id,
            "action_name": self.action_name,
            "approved": self.approved,
            "correlation_id": self.correlation_id,
            "risk_level": self.risk_level,
            "reason": self.reason,
            "votes": self.votes,
            "created_at": self.created_at.isoformat(),
            "outcome": self.outcome,
            "outcome_at": self.outcome_at.isoformat() if self.outcome_at else None,
            "outcome_score": self.outcome_score,
            "outcome_source": self.outcome_source,
            "platform_post_id": self.platform_post_id,
            **self.metadata,
        }


class DecisionGateError(PermissionError):
    """Raised when an action lacks a valid decision_id."""


class DecisionGate:
    """In-memory + optional DB registry of decisions for the process."""

    def __init__(self, supabase_client=None) -> None:
        self._decisions: Dict[str, Decision] = {}
        self._db = supabase_client
        # Development/test fallback only; production uses the database row lock.
        self._consumption_lock = threading.RLock()

    def set_supabase(self, client) -> None:
        self._db = client

    def _get_db(self):
        if self._db is not None:
            return self._db
        try:
            from services.supabase import supabase_service
            return supabase_service.service_client or supabase_service.client
        except Exception:
            return None

    def _persist(self, decision: Decision) -> bool:
        db = self._get_db()
        if db is None:
            if self._is_production():
                raise RuntimeError("Durable decision store unavailable in production")
            return False
        try:
            db.table("decisions").upsert({
                "decision_id": decision.decision_id,
                "workspace_id": decision.workspace_id,
                "source": decision.source.value,
                "action_name": decision.action_name,
                "approved": decision.approved,
                "correlation_id": decision.correlation_id,
                "risk_level": decision.risk_level,
                "reason": decision.reason,
                "votes": decision.votes,
                "metadata": decision.metadata,
                "outcome": decision.outcome,
                "outcome_at": decision.outcome_at.isoformat() if decision.outcome_at else None,
                "outcome_score": decision.outcome_score,
                "outcome_source": decision.outcome_source,
                "platform_post_id": decision.platform_post_id,
                "created_at": decision.created_at.isoformat(),
            }).execute()
            return True
        except Exception as exc:
            logger.warning("Decision persistence failed id=%s: %s", decision.decision_id, exc)
            if self._is_production():
                raise RuntimeError("Decision persistence unavailable in production") from exc
            return False

    @staticmethod
    def _is_production() -> bool:
        import os
        return (os.getenv("ENVIRONMENT") or os.getenv("ENV") or "development").lower() in ("production", "prod", "staging")

    @staticmethod
    def _from_row(row: dict) -> Decision:
        def dt(v):
            if not v:
                return None
            if isinstance(v, datetime):
                return v
            return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        source = DecisionSource(row.get("source", DecisionSource.LEGACY.value))
        metadata = dict(row.get("metadata") or {})
        # Dedicated columns are the authoritative, concurrency-safe ledger.
        # Mirror them into metadata for existing consumers of consumed_at.
        if row.get("consumed_at"):
            consumed_at = dt(row.get("consumed_at"))
            metadata.update({
                "consumed": True,
                "consumed_at": consumed_at.isoformat() if consumed_at else str(row.get("consumed_at")),
                "consumption_key": row.get("consumption_key"),
                "consumed_action": row.get("consumed_action"),
                "consumed_workspace_id": row.get("consumed_workspace_id"),
                "consumed_parameter_digest": row.get("consumed_parameter_digest"),
            })
        return Decision(
            decision_id=row["decision_id"], source=source, workspace_id=row.get("workspace_id") or "",
            action_name=row.get("action_name") or "", approved=bool(row.get("approved")),
            correlation_id=row.get("correlation_id") or uuid.uuid4().hex, risk_level=row.get("risk_level") or "unknown",
            reason=row.get("reason") or "", votes=row.get("votes") or [], created_at=dt(row.get("created_at")) or datetime.now(timezone.utc),
            metadata=metadata, outcome=row.get("outcome"), outcome_at=dt(row.get("outcome_at")),
            outcome_score=row.get("outcome_score"), outcome_source=row.get("outcome_source"), platform_post_id=row.get("platform_post_id"),
        )

    def issue(
        self,
        *,
        source: DecisionSource,
        workspace_id: str,
        action_name: str,
        approved: bool,
        correlation_id: Optional[str] = None,
        risk_level: str = "unknown",
        reason: str = "",
        votes: Optional[list] = None,
        metadata: Optional[Dict[str, Any]] = None,
        scope: Optional[str] = None,
        platform_principal: Any | None = None,
        trusted_system_issuer: PlatformSystemIssuer | None = None,
        target_workspace_ids: Sequence[str] | None = None,
        platform_global_action: bool = False,
        parameter_digest: str | None = None,
    ) -> Decision:
        if source is DecisionSource.SPECIES_OVERRIDE:
            raise DecisionGateError(
                "species_override must be verified through the authenticated override token path"
            )
        if approved and source in {
            DecisionSource.COUNCIL,
            DecisionSource.REFLEX_ALLOW,
            DecisionSource.ADVISORY,
            DecisionSource.LEGACY,
        }:
            raise DecisionGateError(
                f"{source.value} is advisory and cannot issue an approved decision"
            )
        requested_scope = str(scope or "").strip().lower()
        if not requested_scope:
            requested_scope = "platform" if str(workspace_id).strip() == "platform" else "workspace"
        if requested_scope not in {"workspace", "platform"}:
            raise DecisionGateError("Decision scope must be workspace or platform")
        decision_meta: Dict[str, Any] = dict(metadata or {})
        if parameter_digest:
            decision_meta["action_parameter_digest"] = str(parameter_digest).strip()
        if requested_scope == "platform":
            if str(workspace_id).strip() != "platform":
                raise DecisionGateError("Platform-scope decision requires workspace_id='platform'")
            targets = tuple(sorted({
                str(item).strip() for item in (target_workspace_ids or ())
                if str(item).strip() and str(item).strip() != "platform"
            }))
            if platform_global_action:
                if _authorized_platform_principal(platform_principal):
                    if not platform_principal.has_permission("platform:decisions:global"):
                        raise DecisionGateError(
                            "Platform-global action requires platform:decisions:global"
                        )
                elif not isinstance(trusted_system_issuer, PlatformSystemIssuer):
                    raise DecisionGateError(
                        "Platform-global action requires an authenticated principal "
                        "or an allowlisted server-side system issuer"
                    )
                decision_meta.update({
                    "platform_scope": "platform",
                    "platform_authorized": True,
                    "platform_global_action": True,
                    "platform_authorization": (
                        "authenticated_platform_principal"
                        if _authorized_platform_principal(platform_principal)
                        else "trusted_system"
                    ),
                })
            elif _authorized_platform_principal(platform_principal):
                if not targets:
                    raise DecisionGateError(
                        "Platform-scope grant must bind at least one target workspace"
                    )
                decision_meta.update({
                    "platform_scope": "platform",
                    "platform_authorized": True,
                    "platform_authorization": "authenticated_platform_principal",
                    "platform_principal_id": str(getattr(platform_principal, "principal_id", "")),
                    "platform_authorization_method": str(getattr(platform_principal, "auth_method", "")),
                    "allowed_workspace_ids": list(targets),
                })
            elif isinstance(trusted_system_issuer, PlatformSystemIssuer):
                if not targets:
                    raise DecisionGateError(
                        "Platform-scope grant must bind at least one target workspace"
                    )
                decision_meta.update({
                    "platform_scope": "platform",
                    "platform_authorized": True,
                    "platform_authorization": "trusted_system",
                    "platform_issuer": trusted_system_issuer.name,
                    "allowed_workspace_ids": list(targets),
                })
            else:
                raise DecisionGateError(
                    "Platform-scope decision requires an authenticated platform "
                    "principal or an allowlisted server-side system issuer"
                )
        else:
            decision_meta.setdefault("platform_scope", "workspace")
            if platform_principal is not None or trusted_system_issuer is not None:
                raise DecisionGateError(
                    "Platform issuer authority cannot be attached to a workspace-scope decision"
                )
        decision = Decision(
            decision_id=f"dec_{uuid.uuid4().hex[:16]}",
            source=source,
            workspace_id=workspace_id,
            action_name=action_name,
            approved=approved,
            correlation_id=correlation_id or uuid.uuid4().hex,
            risk_level=risk_level,
            reason=reason,
            votes=votes or [],
            metadata=decision_meta,
        )
        # Persist before publishing into the process cache. A production
        # decision that cannot be durably recorded must never become usable.
        self._persist(decision)
        self._decisions[decision.decision_id] = decision
        # Cap memory
        if len(self._decisions) > 5000:
            for key in list(self._decisions.keys())[:1000]:
                del self._decisions[key]
        logger.info(
            "Decision issued id=%s source=%s approved=%s action=%s ws=%s",
            decision.decision_id,
            source.value,
            approved,
            action_name,
            workspace_id,
        )
        return decision

    def get(self, decision_id: str, *, fresh: bool = False) -> Optional[Decision]:
        """Return a decision; ``fresh=True`` bypasses the process cache.

        Revocation and consumption are persisted as decision metadata. A
        process that only reads its own cache can keep accepting a decision
        that another process has revoked. Authorization checks therefore pass
        ``fresh=True`` when a database is available and fail closed if the
        fresh read cannot be completed in production.
        """
        if not decision_id:
            return None
        if decision_id.startswith("species_override:"):
            # Format: species_override:<secret>:<reason>
            # Secret must match SPECIES_OVERRIDE_SECRET env (never trust prefix alone).
            import hmac
            import os
            parts = decision_id.split(":", 2)
            if len(parts) < 3:
                logger.warning("Rejected forgeable species_override (missing secret segment)")
                return None
            _, token, reason = parts[0], parts[1], parts[2]
            expected = (os.getenv("SPECIES_OVERRIDE_SECRET") or "").strip()
            if not expected:
                logger.warning(
                    "Rejected species_override: SPECIES_OVERRIDE_SECRET not configured"
                )
                return None
            if not hmac.compare_digest(token, expected):
                logger.warning("Rejected species_override: invalid secret token")
                return None
            # Prefer already-issued override decisions in registry
            existing = self._decisions.get(decision_id)
            if existing is not None:
                return existing
            decision = Decision(
                decision_id=decision_id,
                source=DecisionSource.SPECIES_OVERRIDE,
                workspace_id="platform",
                action_name="override",
                approved=True,
                correlation_id=uuid.uuid4().hex,
                reason=reason[:200] or "species_override",
                metadata={"override_authenticated": True},
            )
            self._decisions[decision_id] = decision
            logger.info("Species override accepted reason=%s", reason[:80])
            return decision
        cached = self._decisions.get(decision_id)
        if cached is not None and not fresh:
            return cached
        db = self._get_db()
        if db is not None:
            try:
                res = db.table("decisions").select("*").eq("decision_id", decision_id).limit(1).execute()
                if res.data:
                    decision = self._from_row(res.data[0])
                    self._decisions[decision.decision_id] = decision
                    return decision
                if fresh:
                    # A fresh read that no longer finds the row is authoritative:
                    # the decision was deleted or is no longer visible.
                    self._decisions.pop(decision_id, None)
                    return None
            except Exception as exc:
                logger.warning("Decision lookup failed id=%s: %s", decision_id, exc)
                if self._is_production():
                    return None
        elif fresh and self._is_production():
            return None
        return cached

    @staticmethod
    def _assert_decision_scope(
        decision: Decision,
        *,
        requested_workspace: str,
        species_override: bool,
    ) -> None:
        if species_override or decision.workspace_id == requested_workspace:
            return
        if decision.workspace_id != "platform":
            raise DecisionGateError(
                f"Decision workspace mismatch "
                f"({decision.workspace_id} != {requested_workspace})"
            )
        meta = decision.metadata or {}
        if meta.get("platform_scope") != "platform" or meta.get("platform_authorized") is not True:
            raise DecisionGateError("Platform decision lacks explicit platform authorization")
        if meta.get("platform_global_action") is True:
            return
        allowed = meta.get("allowed_workspace_ids") or []
        if requested_workspace not in allowed:
            raise DecisionGateError(
                "Platform decision does not bind the requested target workspace"
            )

    @staticmethod
    def _is_verified_species_override(decision: Decision) -> bool:
        """Only the HMAC-token path may produce an override exemption.

        A persisted ``dec_*`` row with source=species_override is not proof:
        the id format and the authenticated metadata must both match the
        token path, and ``get()`` re-validates the token before returning it.
        """
        return (
            decision.source is DecisionSource.SPECIES_OVERRIDE
            and str(decision.decision_id).startswith("species_override:")
            and (decision.metadata or {}).get("override_authenticated") is True
        )

    @staticmethod
    def _assert_active(decision: Decision, *, allow_consumed_replay: bool = False) -> None:
        """Refuse decisions that have been revoked, consumed, or have expired.

        Revocation/consumption/expiry are carried in decision metadata so the
        contract works without a schema change. Malformed expiry metadata is
        treated as inactive rather than silently ignored.
        """
        meta = decision.metadata or {}
        if meta.get("revoked") is True or meta.get("revoked_at"):
            raise DecisionGateError("Decision has been revoked")
        if (meta.get("consumed") is True or meta.get("consumed_at")) and not allow_consumed_replay:
            raise DecisionGateError("Decision has already been consumed")
        expires_raw = meta.get("expires_at")
        if expires_raw:
            try:
                if isinstance(expires_raw, datetime):
                    expires_at = expires_raw
                else:
                    expires_at = datetime.fromisoformat(
                        str(expires_raw).replace("Z", "+00:00")
                    )
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) >= expires_at:
                    raise DecisionGateError("Decision has expired")
            except DecisionGateError:
                raise
            except Exception as exc:
                raise DecisionGateError(
                    "Decision expiry metadata is invalid"
                ) from exc

    @staticmethod
    def canonical_parameter_digest(parameters: Mapping[str, Any] | None) -> str:
        """Digest the caller-visible action payload, excluding runtime refs."""
        import hashlib
        import json

        def sanitize(value: Any) -> Any:
            if isinstance(value, Mapping):
                return {
                    str(key): sanitize(item)
                    for key, item in value.items()
                    if str(key) not in {"decision_id", "container", "container_ref"}
                }
            if isinstance(value, (list, tuple)):
                return [sanitize(item) for item in value]
            if isinstance(value, (str, int, float, bool)) or value is None:
                return value
            return f"<runtime:{type(value).__name__}>"

        raw = json.dumps(sanitize(parameters or {}), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    def require_for_action(
        self,
        decision_id: Optional[str],
        *,
        action_name: str,
        workspace_id: str,
        fresh: bool = False,
        platform_principal: Any | None = None,
        parameters: Mapping[str, Any] | None = None,
        consumption_key: str | None = None,
    ) -> Decision:
        """Require an existing, approved, action- and workspace-bound decision.

        Unlike the legacy publish compatibility path, this method is always
        strict. It never treats an unknown decision as a legacy approval.
        """
        decision_key = str(decision_id or "").strip()
        requested_action = str(action_name or "").strip()
        requested_workspace = str(workspace_id or "").strip()
        if not decision_key or not requested_action or not requested_workspace:
            raise DecisionGateError("A decision, action, and workspace are required")

        decision = self.get(decision_key, fresh=fresh)
        if decision is None:
            raise DecisionGateError("Unknown or unavailable decision")
        if not decision.approved:
            raise DecisionGateError("Decision is not approved")
        decision_meta = decision.metadata or {}
        actual_parameter_digest = self.canonical_parameter_digest(parameters)
        allow_consumed_replay = bool(
            consumption_key
            and decision_meta.get("consumption_key") == consumption_key
            and decision_meta.get("consumed_action") == requested_action
            and decision_meta.get("consumed_workspace_id") == requested_workspace
            and decision_meta.get("consumed_parameter_digest") == actual_parameter_digest
        )
        self._assert_active(decision, allow_consumed_replay=allow_consumed_replay)
        if decision.source not in {
            DecisionSource.DIRECTOR_AUTO,
            DecisionSource.SPECIES_OVERRIDE,
        }:
            raise DecisionGateError(
                f"Decision source '{decision.source.value}' cannot authorize execution"
            )
        species_override = self._is_verified_species_override(decision)
        if decision.source is DecisionSource.SPECIES_OVERRIDE and not species_override:
            raise DecisionGateError("Species override lacks authenticated token issuance evidence")

        bound_digest = str((decision.metadata or {}).get("action_parameter_digest") or "").strip()
        if bound_digest:
            if parameters is None:
                raise DecisionGateError(
                    "Decision is parameter-bound but no action parameters were supplied"
                )
            actual_digest = self.canonical_parameter_digest(parameters)
            import hmac
            if not hmac.compare_digest(bound_digest, actual_digest):
                raise DecisionGateError(
                    "Decision parameter binding does not match this action payload"
                )

        # get() verifies a species override against the configured secret.
        if not species_override:
            if decision.action_name != requested_action:
                raise DecisionGateError(
                    f"Decision authorizes '{decision.action_name}', not '{requested_action}'"
                )
            if decision.workspace_id not in (requested_workspace, "platform"):
                raise DecisionGateError("Decision workspace mismatch")
            if decision.workspace_id == "platform":
                meta = decision.metadata or {}
                if meta.get("platform_authorized") is not True:
                    raise DecisionGateError(
                        "Platform-scope decision lacks authenticated issuance evidence"
                    )
                if meta.get("platform_scope") != "platform":
                    raise DecisionGateError("Platform-scope decision scope is invalid")
                if platform_principal is not None and not _authorized_platform_principal(platform_principal):
                    raise DecisionGateError("Platform principal is not authorized")
                if meta.get("platform_global_action") is True:
                    if meta.get("platform_authorization") not in {
                        "authenticated_platform_principal",
                        "trusted_system",
                    }:
                        raise DecisionGateError(
                            "Platform-global decision lacks issuance evidence"
                        )
                else:
                    allowed = {
                        str(item).strip()
                        for item in (meta.get("allowed_workspace_ids") or ())
                        if str(item).strip()
                    }
                    if requested_workspace not in allowed:
                        raise DecisionGateError(
                            "Platform-scope decision does not authorize this workspace"
                        )
        return decision

    def consume_for_action(
        self,
        decision_id: Optional[str],
        *,
        action_name: str,
        workspace_id: str,
        parameters: Mapping[str, Any] | None,
        consumption_key: str,
    ) -> Dict[str, Any]:
        """Consume a decision for one stable ActionIntent, atomically in production.

        Replays by the exact same intent key are idempotent. A different intent
        cannot reuse the approval. The in-memory fallback is development/test
        only; production requires the row-locking database RPC.
        """
        decision_key = str(decision_id or "").strip()
        requested_action = str(action_name or "").strip()
        requested_workspace = str(workspace_id or "").strip()
        consumer_key = str(consumption_key or "").strip()
        if not all((decision_key, requested_action, requested_workspace, consumer_key)):
            raise DecisionGateError("Decision consumption scope is incomplete")

        parameter_digest = self.canonical_parameter_digest(parameters)
        self.require_for_action(
            decision_key,
            action_name=requested_action,
            workspace_id=requested_workspace,
            fresh=True,
            parameters=parameters,
            consumption_key=consumer_key,
        )

        db = self._get_db()
        if db is None:
            if self._is_production():
                raise DecisionGateError("Durable DecisionGate consumption unavailable")
            with self._consumption_lock:
                decision = self._decisions.get(decision_key)
                if decision is None:
                    raise DecisionGateError("Decision unavailable during consumption")
                meta = decision.metadata
                consumed_at = meta.get("consumed_at")
                if consumed_at:
                    same_intent = (
                        meta.get("consumption_key") == consumer_key
                        and meta.get("consumed_action") == requested_action
                        and meta.get("consumed_workspace_id") == requested_workspace
                        and meta.get("consumed_parameter_digest") == parameter_digest
                    )
                    if same_intent:
                        return {
                            "allowed": True,
                            "replayed": True,
                            "reason": "same_action_intent_already_consumed",
                            "decision_id": decision_key,
                            "consumed_at": consumed_at,
                        }
                    raise DecisionGateError("Decision has already been consumed")
                consumed_at = datetime.now(timezone.utc).isoformat()
                meta.update({
                    "consumed": True,
                    "consumed_at": consumed_at,
                    "consumption_key": consumer_key,
                    "consumed_action": requested_action,
                    "consumed_workspace_id": requested_workspace,
                    "consumed_parameter_digest": parameter_digest,
                })
                return {
                    "allowed": True,
                    "replayed": False,
                    "reason": "decision_consumed",
                    "decision_id": decision_key,
                    "consumed_at": consumed_at,
                }

        try:
            response = db.rpc(
                "consume_decision_for_action",
                {
                    "p_decision_id": decision_key,
                    "p_workspace_id": requested_workspace,
                    "p_action_name": requested_action,
                    "p_parameter_digest": parameter_digest,
                    "p_consumption_key": consumer_key,
                },
            ).execute()
            data = getattr(response, "data", None)
            if isinstance(data, list):
                data = data[0] if data else None
            if isinstance(data, str):
                import json
                data = json.loads(data)
        except Exception as exc:
            logger.warning(
                "Decision consumption RPC failed id=%s error=%s",
                decision_key,
                type(exc).__name__,
            )
            raise DecisionGateError("Atomic decision consumption unavailable") from exc

        if not isinstance(data, Mapping) or data.get("allowed") is not True:
            reason = data.get("reason") if isinstance(data, Mapping) else "invalid_rpc_response"
            raise DecisionGateError(f"Decision consumption denied: {reason}")

        cached = self._decisions.get(decision_key)
        if cached is not None:
            cached.metadata.update({
                "consumed": True,
                "consumed_at": data.get("consumed_at") or datetime.now(timezone.utc).isoformat(),
                "consumption_key": consumer_key,
                "consumed_action": requested_action,
                "consumed_workspace_id": requested_workspace,
                "consumed_parameter_digest": parameter_digest,
            })
        return dict(data)

    @staticmethod
    def _assert_legacy_publish_enabled() -> None:
        import os
        env = (os.getenv("ENVIRONMENT") or os.getenv("ENV") or "development").lower()
        enabled = (os.getenv("KDO_ENABLE_LEGACY_PUBLISH_DECISIONS") or "0").lower() in {
            "1", "true", "yes", "on",
        }
        if env in {"production", "prod", "staging"} or not enabled:
            raise DecisionGateError(
                "Legacy publish compatibility is disabled; a real Director decision is required"
            )

    def require_for_publish(
        self,
        decision_id: Optional[str],
        *,
        workspace_id: str,
        strict: bool = True,
        fresh: bool = True,
    ) -> Decision:
        """
        Validate decision before publish.

        strict=True (Phase B default for new code): missing/invalid/rejected
        raises DecisionGateError.
        """
        if not decision_id:
            if strict:
                raise DecisionGateError(
                    "Publish blocked: missing decision_id "
                    "(Director governance/Director/Reflex must authorize first)"
                )
            self._assert_legacy_publish_enabled()
            logger.warning(
                "Publish without decision_id (legacy) workspace=%s",
                workspace_id,
            )
            return self.issue(
                source=DecisionSource.LEGACY,
                workspace_id=workspace_id,
                action_name="publish",
                approved=True,
                reason="legacy_no_decision",
            )

        decision = self.get(decision_id, fresh=fresh)
        if decision is None:
            if strict:
                raise DecisionGateError(
                    f"Publish blocked: unknown decision_id '{decision_id}'"
                )
            self._assert_legacy_publish_enabled()
            logger.warning("Unknown decision_id %s — allowing legacy", decision_id)
            return self.issue(
                source=DecisionSource.LEGACY,
                workspace_id=workspace_id,
                action_name="publish",
                approved=True,
                reason=f"unknown_decision:{decision_id}",
            )

        if not decision.approved:
            raise DecisionGateError(
                f"Publish blocked: decision {decision_id} was not approved "
                f"({decision.reason})"
            )
        self._assert_active(decision)

        # A valid decision is action-scoped.  Possessing an approved decision
        # for another operation must never authorize publishing.
        species_override = self._is_verified_species_override(decision)
        if decision.source is DecisionSource.SPECIES_OVERRIDE and not species_override:
            raise DecisionGateError("Species override lacks authenticated token issuance evidence")
        if not species_override and decision.source is not DecisionSource.DIRECTOR_AUTO:
            raise DecisionGateError(
                f"Decision source '{decision.source.value}' cannot authorize publish"
            )
        if not species_override and decision.action_name != "publish":
            raise DecisionGateError(
                f"Publish blocked: decision {decision_id} authorizes "
                f"'{decision.action_name}', not 'publish'"
            )

        self._assert_decision_scope(
            decision,
            requested_workspace=workspace_id,
            species_override=species_override,
        )

        return decision

    def record_outcome(
        self,
        decision_id: Optional[str] = None,
        *,
        correlation_id: Optional[str] = None,
        outcome: str,
        score: Optional[float] = None,
        source: str = "system",
        platform_post_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        workspace_id: Optional[str] = None,
    ) -> Optional[Decision]:
        """Attach real-world outcome to a decision (Sprint 2)."""
        d = None
        if decision_id:
            d = self.get(decision_id)
        if d is None and correlation_id:
            d = self.find_by_correlation(correlation_id, workspace_id=workspace_id)
        if d is None and platform_post_id:
            d = self.find_by_platform_post(platform_post_id, workspace_id=workspace_id)
        if d is None:
            logger.debug(
                "Outcome orphan: decision=%s corr=%s post=%s outcome=%s",
                decision_id, correlation_id, platform_post_id, outcome,
            )
            return None
        d.outcome = outcome
        d.outcome_at = datetime.now(timezone.utc)
        d.outcome_score = score
        d.outcome_source = source
        if platform_post_id:
            d.platform_post_id = platform_post_id
        if metadata:
            d.metadata.update(metadata)
        # Persist the mutated decision. Outcome feedback must survive process
        # restarts; otherwise the learning loop would train on volatile state.
        self._persist(d)
        logger.info(
            "Outcome recorded decision=%s outcome=%s score=%s source=%s",
            d.decision_id, outcome, score, source,
        )
        return d

    def bind_published_object(
        self,
        decision_id: str,
        *,
        workspace_id: str,
        brand_id: str,
        platform: str,
        platform_post_id: str,
        objective_id: str | None = None,
    ) -> Decision:
        """Persist the exact provider object created by a successful governed action.

        This binds evidence identity only; it does not record an outcome or
        change the decision's approval/consumption state.
        """
        decision_key = str(decision_id or "").strip()
        workspace = str(workspace_id or "").strip()
        brand = str(brand_id or "").strip()
        channel = str(getattr(platform, "value", platform) or "").strip().lower()
        object_id = str(platform_post_id or "").strip()
        objective = str(objective_id or "").strip()
        if not all((decision_key, workspace, brand, channel, object_id)):
            raise DecisionGateError("published_object_binding_identity_required")

        decision = self.get(decision_key, fresh=True)
        if decision is None:
            raise DecisionGateError("published_object_decision_not_found")
        if decision.workspace_id != workspace:
            raise DecisionGateError("published_object_workspace_mismatch")
        if decision.approved is not True:
            raise DecisionGateError("published_object_decision_not_approved")

        metadata = dict(decision.metadata or {})
        if str(metadata.get("brand_id") or "").strip() != brand:
            raise DecisionGateError("published_object_brand_mismatch")
        if str(metadata.get("platform") or "").strip().lower() != channel:
            raise DecisionGateError("published_object_platform_mismatch")

        existing_object = str(
            decision.platform_post_id or metadata.get("platform_post_id") or ""
        ).strip()
        if existing_object and existing_object != object_id:
            raise DecisionGateError("published_object_identity_conflict")
        existing_objective = str(metadata.get("objective_id") or "").strip()
        if objective and existing_objective and existing_objective != objective:
            raise DecisionGateError("published_object_objective_mismatch")
        if objective:
            metadata["objective_id"] = objective

        metadata["platform_post_id"] = object_id
        metadata["published_object_binding"] = {
            "platform": channel,
            "brand_id": brand,
            "bound_at": datetime.now(timezone.utc).isoformat(),
            "source": "governed_publish_provider_receipt",
        }
        decision.platform_post_id = object_id
        decision.metadata = metadata
        if not self._persist(decision):
            raise DecisionGateError("published_object_binding_persistence_unavailable")
        self._decisions[decision_key] = decision
        return decision

    def find_by_correlation(
        self, correlation_id: str, *, workspace_id: Optional[str] = None
    ) -> Optional[Decision]:
        if not correlation_id:
            return None
        for d in reversed(list(self._decisions.values())):
            if d.correlation_id == correlation_id and (
                workspace_id is None or d.workspace_id == workspace_id
            ):
                return d
        db = self._get_db()
        if db is not None:
            try:
                query = db.table("decisions").select("*").eq("correlation_id", correlation_id)
                if workspace_id:
                    query = query.eq("workspace_id", workspace_id)
                res = query.order("created_at", desc=True).limit(1).execute()
                if res.data:
                    d = self._from_row(res.data[0])
                    self._decisions[d.decision_id] = d
                    return d
            except Exception as exc:
                logger.warning("Decision correlation lookup failed corr=%s: %s", correlation_id, exc)
        return None

    def find_by_platform_post(
        self, platform_post_id: str, *, workspace_id: Optional[str] = None
    ) -> Optional[Decision]:
        if not platform_post_id:
            return None
        for d in reversed(list(self._decisions.values())):
            if workspace_id is not None and d.workspace_id != workspace_id:
                continue
            if d.platform_post_id == platform_post_id:
                return d
            if (d.metadata or {}).get("platform_post_id") == platform_post_id:
                return d
        db = self._get_db()
        if db is not None:
            try:
                query = db.table("decisions").select("*").eq("platform_post_id", platform_post_id)
                if workspace_id:
                    query = query.eq("workspace_id", workspace_id)
                res = query.order("created_at", desc=True).limit(1).execute()
                if res.data:
                    d = self._from_row(res.data[0])
                    self._decisions[d.decision_id] = d
                    return d
            except Exception as exc:
                logger.warning("Decision post lookup failed post=%s: %s", platform_post_id, exc)
        return None

    def list_for_workspace(self, workspace_id: str, limit: int = 50) -> list:
        if not workspace_id:
            return []
        rows = [d for d in self._decisions.values() if d.workspace_id == workspace_id]
        db = self._get_db()
        if db is not None:
            try:
                res = db.table("decisions").select("*").eq("workspace_id", workspace_id).order(
                    "created_at", desc=True
                ).limit(limit).execute()
                if res.data:
                    rows = [self._from_row(r) for r in res.data]
                    for d in rows:
                        self._decisions[d.decision_id] = d
            except Exception as exc:
                logger.warning("Decision workspace listing failed ws=%s: %s", workspace_id, exc)
        rows.sort(key=lambda x: x.created_at, reverse=True)
        return rows[:limit]



decision_gate = DecisionGate()
