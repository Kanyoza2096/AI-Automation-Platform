"""
Kanyoza Dream System v1.0
==========================

Processes past decisions when the system is idle.
Like the brain consolidating memories during sleep.

DREAMS:
  - Review all decisions from the day
  - Calculate success rates
  - Update persona reliability
  - Generate insights for tomorrow
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger("kanyoza.dreams")


class DreamSystem:
    """
    Runs "dreams" — offline learning during idle periods.
    
    Processes past decisions, updates reliability,
    and generates insights without affecting live operations.
    """
    
    VERSION = "1.0.0"
    
    def __init__(self, container=None, council=None, workspace_id: Optional[str] = None):
        self._container = container
        self._council = council
        self.workspace_id = str(workspace_id).strip() if workspace_id else None
        self._running = False
        self._dream_task: Optional[asyncio.Task] = None
        self._dream_count = 0
        self._last_dream_time: Optional[datetime] = None
        self._insights: List[Dict[str, Any]] = []
    
    @property
    def service_name(self) -> str:
        return "dream_system"
    
    async def start(self) -> None:
        """Start dreaming (runs nightly)."""
        if self._running:
            return
        
        self._running = True
        self._dream_task = asyncio.create_task(
            self._dream_loop(),
            name="dream-loop",
        )
        logger.info("💭 Dream system started — will dream during idle hours")
    
    async def stop(self) -> None:
        """Stop dreaming."""
        self._running = False
        if self._dream_task and not self._dream_task.done():
            self._dream_task.cancel()
            try:
                await self._dream_task
            except asyncio.CancelledError:
                pass
    
    async def _dream_loop(self) -> None:
        """Main dream loop — runs every hour, checks if it's dream time."""
        while self._running:
            try:
                hour = datetime.now(timezone.utc).hour
                
                # Dream between 1 AM and 5 AM (quiet hours)
                if 1 <= hour <= 5:
                    await self._dream()
                else:
                    logger.debug("💭 Not dream time yet (hour=%d)", hour)
                
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Dream loop error: %s", exc)
            
            await asyncio.sleep(3600)  # Check every hour
    
    async def _dream(self) -> None:
        """Execute a dream — process past data and learn."""
        self._dream_count += 1
        self._last_dream_time = datetime.now(timezone.utc)
        
        logger.info("💭 Dream #%d starting...", self._dream_count)
        
        # Dream Phase 1: Review decisions
        decisions = await self._collect_today_decisions()
        
        # Dream Phase 2: Calculate success rates
        insights = self._analyze_decisions(decisions)
        
        # Dream Phase 3: Update reliability
        if self._council:
            await self._update_council_reliability(insights)
        
        # Dream Phase 4: Generate tomorrow's insights
        self._insights.extend(insights)
        self._insights = self._insights[-100:]  # Keep last 100
        
        logger.info("💭 Dream #%d complete — %d insights generated", self._dream_count, len(insights))
    
    async def _collect_today_decisions(self) -> List[Dict[str, Any]]:
        """Load only durable, independently verified business outcomes for this workspace.

        Council memory and the in-process event bus are useful live projections,
        but they are not restart-safe and may duplicate the same outcome. The
        append-only decision_outcomes table is the source of truth for learning.
        """
        ws = str(getattr(self, "workspace_id", "") or "").strip()
        if not ws or ws in {"default", "platform"}:
            return []

        try:
            from core.decision_gate import decision_gate

            db = getattr(decision_gate, "_get_db", lambda: None)()
            if db is None:
                return []

            today = datetime.now(timezone.utc).date()
            start = datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc)
            end = start + timedelta(days=1)
            response = (
                db.table("decision_outcomes")
                .select(
                    "decision_id,workspace_id,outcome,score,verified,outcome_kind,"
                    "evidence_refs,provenance,created_at"
                )
                .eq("workspace_id", ws)
                .eq("verified", True)
                .eq("outcome_kind", "business_outcome")
                .gte("created_at", start.isoformat())
                .lt("created_at", end.isoformat())
                .order("created_at", desc=True)
                .limit(500)
                .execute()
            )
            rows = getattr(response, "data", None) or []
        except Exception as exc:
            logger.warning(
                "Dream: durable business-outcome read unavailable; learning withheld: %s",
                exc,
            )
            return []

        # Decision approval state is optional after a process restart. Never
        # infer it from the outcome row or treat an unknown decision as approved.
        decision_states: Dict[str, str] = {}
        try:
            for decision in list(getattr(decision_gate, "_decisions", {}).values()):
                decision_workspace = getattr(decision, "workspace_id", None)
                if decision_workspace != ws:
                    continue
                decision_states[str(getattr(decision, "decision_id", ""))] = (
                    "approved" if bool(getattr(decision, "approved", False)) else "rejected"
                )
        except Exception:
            pass

        # Query is newest-first. Keep only the latest verified result per
        # decision so duplicate writes/replays cannot inflate the denominator.
        latest_by_decision: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("workspace_id") != ws or row.get("verified") is not True:
                continue
            if row.get("outcome_kind") != "business_outcome":
                continue
            refs = row.get("evidence_refs")
            provenance = row.get("provenance")
            if (
                not isinstance(refs, (list, tuple))
                or not any(isinstance(ref, str) and ref.strip() for ref in refs)
                or not isinstance(provenance, dict)
                or provenance.get("verified_by") != "server_business_outcome_verifier"
                or provenance.get("verifier") != "business_outcome_verification_service"
                or not all(str(provenance.get(key) or "").strip() for key in (
                    "objective_id", "metric", "measurement_id", "provider", "measured_at"
                ))
            ):
                continue
            outcome = str(row.get("outcome") or "").lower()
            if outcome not in {"success", "failure"}:
                continue
            decision_id = str(row.get("decision_id") or "").strip()
            if not decision_id or decision_id in latest_by_decision:
                continue
            latest_by_decision[decision_id] = {
                "proposal_id": decision_id,
                "decision": decision_states.get(decision_id, "unknown"),
                "actual_outcome": outcome,
                "success_metric": row.get("score"),
                "verified_business_outcome": True,
                "workspace_id": ws,
                "source": "durable_verified_business_outcome",
            }

        return list(latest_by_decision.values())

    def _analyze_decisions(self, decisions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Analyze only independently verified business outcomes."""
        insights = []
        measured = [
            d for d in decisions
            if d.get("verified_business_outcome") is True
            and d.get("actual_outcome") in {"success", "failure"}
        ]

        if not measured:
            insights.append({
                "type": "no_verified_outcome_data",
                "message": "No independently verified business outcomes are available; reliability was not recalibrated.",
                "observed_decision_count": len(decisions),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
            return insights

        # Unmeasured decisions and execution receipts are not failures and
        # must never dilute the measured business-outcome denominator.
        successes = sum(1 for d in measured if d.get("actual_outcome") == "success")
        total = len(measured)
        success_rate = successes / total if total > 0 else 0
        
        insights.append({
            "type": "daily_summary",
            "message": f"Today: {successes}/{total} decisions succeeded ({success_rate:.0%})",
            "success_rate": round(success_rate, 4),
            "total_decisions": total,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        
        # Identify patterns
        approved_success = [
            d for d in decisions
            if d.get("decision") == "approved" and d.get("actual_outcome") == "success"
        ]
        approved_fail = [
            d for d in decisions
            if d.get("decision") == "approved" and d.get("actual_outcome") == "failure"
        ]
        rejected_success = [
            d for d in decisions
            if d.get("decision") in ("rejected", "blocked") and d.get("actual_outcome") == "failure"
        ]
        
        if approved_fail:
            insights.append({
                "type": "false_approval",
                "message": f"⚠️ {len(approved_fail)} approvals led to failures — Council may be too lenient",
                "count": len(approved_fail),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
        
        if rejected_success:
            insights.append({
                "type": "false_rejection",
                "message": f"⚠️ {len(rejected_success)} rejections blocked successful outcomes — Council may be too strict",
                "count": len(rejected_success),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
        
        if success_rate < 0.5 and total >= 5:
            insights.append({
                "type": "poor_performance",
                "message": f"🔴 Overall success rate below 50% — review Council thresholds",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
        
        return insights
    
    async def _update_council_reliability(self, insights: List[Dict[str, Any]]) -> None:
        """Update Council persona reliability and config thresholds from dream analysis."""
        try:
            success_rate = None
            for insight in insights:
                if insight.get("type") == "daily_summary":
                    success_rate = insight.get("success_rate")
                if insight.get("type") == "false_approval":
                    logger.info("💭 Dream insight: Council may be too lenient — consider raising approval threshold")
                elif insight.get("type") == "false_rejection":
                    logger.info("💭 Dream insight: Council may be too strict — consider lowering rejection threshold")

            # Push reliability into personas if they expose update_reliability
            if self._council and success_rate is not None:
                personas = getattr(self._council, "_personas", None) or getattr(self._council, "personas", None)
                if isinstance(personas, dict):
                    for persona in personas.values():
                        if hasattr(persona, "update_reliability"):
                            try:
                                persona.update_reliability(float(success_rate))
                            except Exception:
                                pass
                cfg = getattr(self._council, "config", None) or getattr(self._council, "_config", None)
                if cfg is not None and success_rate is not None:
                    # Nudge thresholds gently (bounded)
                    if success_rate < 0.5 and hasattr(cfg, "approval_threshold"):
                        cfg.approval_threshold = min(0.75, float(cfg.approval_threshold) + 0.02)
                    elif success_rate > 0.8 and hasattr(cfg, "approval_threshold"):
                        cfg.approval_threshold = max(0.45, float(cfg.approval_threshold) - 0.01)

            # Publish dream.insight on the nerve for Director morning briefing
            try:
                from core.unified_bus import get_bus_sync
                bus = get_bus_sync()
                # A platform-level DreamSystem has no tenant authority.
                # Only a workspace-owned DreamSystem may publish tenant events.
                ws = getattr(self, "workspace_id", None)
                if bus and insights and isinstance(ws, str) and ws.strip():
                    await bus.publish(
                        "dream.insight",
                        {
                            "workspace_id": ws,
                            "insights": insights[-10:],
                            "dream_count": self._dream_count,
                        },
                        source="dream_system",
                        workspace_id=ws,
                    )
            except Exception:
                pass
        except Exception as exc:
            logger.debug("Dream: Failed to update reliability: %s", exc)
    
    async def run_once(self) -> Dict[str, Any]:
        """Force a single dream cycle (Director learning capability)."""
        await self._dream()
        return self.get_status()

    def get_status(self) -> Dict[str, Any]:
        """Get dream system status."""
        return {
            "version": self.VERSION,
            "running": self._running,
            "dream_count": self._dream_count,
            "last_dream_time": self._last_dream_time.isoformat() if self._last_dream_time else None,
            "insights_count": len(self._insights),
            "recent_insights": self._insights[-5:],
        }


# Global dream system
dream_system = DreamSystem()


async def init_dream_system(container=None, council=None) -> DreamSystem:
    """Initialize dream system."""
    dream_system._container = container
    dream_system._council = council
    await dream_system.start()
    return dream_system


async def shutdown_dream_system() -> None:
    """Stop dreaming."""
    await dream_system.stop()


__all__ = [
    "DreamSystem",
    "dream_system",
    "init_dream_system",
    "shutdown_dream_system",
]