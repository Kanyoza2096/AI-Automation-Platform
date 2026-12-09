"""
HealCommandConsumer — converts OODA `heal_command` events into governed commands.

OODA publishes heal_command when it detects a degraded service. Without this
consumer, the event is a no-op. With it, the event becomes a real Action Kernel
transaction that requires operator approval before executing.

Approval tier: operator. Restarting a service is reversible but impactful;
the human should approve before the command runs.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from core.unified_bus import UnifiedEventBus

logger = logging.getLogger("kanyoza.workforce.consumers.heal_command")


# Map engine names to the governed command they should trigger.
# Keys are the "engine" field from the heal_command payload.
HEAL_COMMANDS: Dict[str, str] = {
    "scheduler":            "scheduler.restart",
    "dream_system":         "dream_system.restart",
    "autonomous_loop":      "autonomous_loop.restart",
    "meta_engine":          "service.restart",
    "director":             "service.restart",
    "condition_engine":     "service.restart",
    "redis":                "service.restart",
    "supabase":             "service.restart",
}


class HealCommandConsumer:
    def __init__(self, bus: UnifiedEventBus, container: Any = None):
        self._bus = bus
        self._container = container
        self._subscribed = False
        self._events_handled = 0
        self._events_failed = 0
        self._events_ignored = 0
        self._last_dispatch_at: Dict[str, float] = {}
        self.HEAL_COMMAND_COOLDOWN_SECONDS = 300

    async def start(self) -> None:
        if self._subscribed:
            return
        try:
            await self._bus.subscribe("heal_command", self._on_heal_command)
            self._subscribed = True
            logger.info("HealCommandConsumer started")
        except Exception as exc:
            logger.error("HealCommandConsumer subscribe failed: %s", exc)

    async def _on_heal_command(self, event: Any = None, payload: Optional[Dict[str, Any]] = None, **kwargs) -> None:
        try:
            raw = payload if isinstance(payload, dict) else (event if isinstance(event, dict) else {})
            nested = raw.get("payload") if isinstance(raw, dict) else None
            # UnifiedEventBus handlers receive an envelope, not the raw payload.
            # Preserve envelope correlation metadata while preferring domain fields.
            data = {**raw, **nested} if isinstance(nested, dict) else raw
            if not data:
                return

            engine = str(data.get("engine", "")).strip()
            reason = str(data.get("reason", "OODA proactive heal")).strip()
            workspace_id = str(data.get("workspace_id") or "").strip()

            if not engine:
                logger.warning("heal_command missing engine — skipping")
                return
            if not workspace_id:
                # A tenantless health signal must never become a platform-scoped
                # restart. Keep it advisory until a trusted envelope binds it.
                self._events_ignored += 1
                logger.warning(
                    "heal_command withheld: missing trusted workspace_id engine=%s",
                    engine,
                )
                return

            # Only explicitly supported recovery actions may enter Action Kernel.
            # Unknown engines (including job queue health signals) are advisory;
            # they must never fall through to a generic service restart.
            command_id = HEAL_COMMANDS.get(engine)
            if command_id is None:
                self._events_ignored += 1
                logger.warning(
                    "heal_command ignored: no approved recovery mapping for engine=%s",
                    engine,
                )
                return

            # Collapse repeated health alerts while an operator reviews the
            # existing governed transaction. This is a per-engine cooldown.
            now = time.monotonic()
            last_dispatch = self._last_dispatch_at.get(engine)
            if (
                last_dispatch is not None
                and now - last_dispatch < self.HEAL_COMMAND_COOLDOWN_SECONDS
            ):
                self._events_ignored += 1
                logger.info(
                    "heal_command suppressed by cooldown: engine=%s remaining_seconds=%.0f",
                    engine, self.HEAL_COMMAND_COOLDOWN_SECONDS - (now - last_dispatch),
                )
                return
            self._last_dispatch_at[engine] = now

            # Route the command through Action Kernel. The kernel enforces
            # approval tier and creates a pending transaction.
            result = await self._dispatch(command_id, {
                "target": engine,
                "reason": reason,
                "workspace_id": workspace_id,
                "correlation_id": str(data.get("correlation_id") or ""),
                "requested_by": "autonomous_loop",
            })

            transaction_id = result.get("transaction_id") or result.get("transactionId")
            accepted = result.get("ok") is True or result.get("accepted") is True or bool(transaction_id)
            if accepted:
                self._events_handled += 1
                logger.info(
                    "heal_command accepted: engine=%s command=%s transaction=%s",
                    engine, command_id, transaction_id or "not_returned",
                )
            else:
                self._events_failed += 1
                logger.error(
                    "heal_command dispatch rejected: engine=%s command=%s error=%s",
                    engine, command_id, result.get("error") or result.get("detail") or "missing acceptance evidence",
                )
        except Exception as exc:
            self._events_failed += 1
            logger.exception("heal_command handling failed: %s", exc)

    async def _dispatch(self, command_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        """No proven governed command contract is registered for self-heal.

        The previous HTTP fallback targeted routes that do not exist. Until an
        Action Kernel contract and DecisionGate/approval path are registered,
        this consumer stays advisory-only and never executes a restart.
        """
        logger.warning(
            "self-heal dispatch unavailable: command=%s workspace=%s",
            command_id,
            body.get("workspace_id"),
        )
        return {
            "ok": False,
            "error": "self_heal_automation_unavailable",
            "advisory_only": True,
            "command_id": command_id,
        }

    def get_status(self) -> Dict[str, Any]:
        return {
            "consumer": "heal_command",
            "subscribed": self._subscribed,
            "events_handled": self._events_handled,
            "events_failed": self._events_failed,
            "events_ignored": self._events_ignored,
            "supported_engines": list(HEAL_COMMANDS.keys()),
            "self_heal_available": False,
            "self_heal_unavailable_reason": "governed_self_heal_contract_not_registered",
        }
