"""Durable multi-process worker for governed ActionIntent outbox rows.

Ownership model (WP2):
  - Cross-process exclusivity is enforced by the ``claim_action_outbox`` RPC,
    which hands out row leases with a per-claim ``lease_token``. Two workers can
    never own the same row; a stale owner is fenced out of ``renew``/``finalize``.
  - Within one process, a module-level owner guard refuses a second drainer loop.
    That keeps a single authoritative owner even if a process is accidentally
    started with more than one entrypoint.
  - The web process must never import this module. A dedicated worker process
    (``python -m workers.action_outbox``) is the only supported launcher.
"""
from __future__ import annotations
import asyncio
import logging
import os
import threading
import uuid
from typing import Any

logger = logging.getLogger("kanyoza.action_outbox_worker")

# Process-wide owner guard. The database lease fences ownership *across*
# processes; this guard fences it *within* one process so at most one drainer
# loop can run per interpreter. threading.Lock is deliberate: the guard must not
# bind to a specific asyncio loop (tests create fresh loops per case).
_owner_guard = threading.Lock()
_active_owner: str | None = None


def _acquire_process_owner(owner_id: str) -> bool:
    global _active_owner
    with _owner_guard:
        # Strictly exclusive: a second loop (even from the same worker instance)
        # must not run in this interpreter.
        if _active_owner is not None:
            return False
        _active_owner = owner_id
        return True


def _release_process_owner(owner_id: str) -> None:
    global _active_owner
    with _owner_guard:
        if _active_owner == owner_id:
            _active_owner = None


def process_owner_id() -> str | None:
    """Return the id of the drainer that currently owns this process, if any."""
    with _owner_guard:
        return _active_owner


class ActionOutboxWorker:
    def __init__(
        self,
        db=None,
        *,
        batch_size: int = 20,
        lease_seconds: int = 120,
        max_concurrency: int = 1,
        poll_interval: float = 2.0,
        error_backoff_seconds: float = 5.0,
        connector_authorizer=None,
    ):
        self.db = db
        self.batch_size = max(1, min(int(batch_size), 100))
        self.lease_seconds = max(30, min(int(lease_seconds), 600))
        # Serial execution is the safe default; the bound is configurable and
        # always capped so a misconfiguration cannot exhaust the provider.
        self.max_concurrency = max(1, min(int(max_concurrency), 16))
        self.poll_interval = max(0.1, float(poll_interval))
        self.error_backoff_seconds = max(0.0, float(error_backoff_seconds))
        # Optional authoritative connector-policy resolver. Connector actions
        # fail closed when the worker is not configured with one.
        self.connector_authorizer = connector_authorizer
        self.worker_id = f"action-worker:{os.getpid()}:{uuid.uuid4().hex[:12]}"
        self._stop_event: asyncio.Event | None = None
        # Optional process-health observer. The slim automation process uses
        # this to distinguish a successful durable poll from mere liveness.
        self.on_cycle = None

    def _notify_cycle(self, result: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        callback = self.on_cycle
        if not callable(callback):
            return
        try:
            callback(result, error)
        except Exception:
            # Health reporting must never stop the governed drainer.
            logger.exception("action outbox health callback failed")

    def _db_client(self):
        if self.db is not None:
            return self.db
        try:
            from services.supabase import supabase_service
            self.db = supabase_service.service_client or supabase_service.client
        except Exception:
            self.db = None
        return self.db

    async def claim(self) -> list[dict[str, Any]]:
        db = self._db_client()
        if db is None:
            raise RuntimeError("durable action outbox database is required")
        result = await asyncio.to_thread(lambda: db.rpc("claim_action_outbox", {
            "p_limit": self.batch_size, "p_lease_seconds": self.lease_seconds, "p_worker_id": self.worker_id,
        }).execute())
        data = result.data or []
        return data if isinstance(data, list) else [data]

    async def _renew_lease(self, row: dict[str, Any]) -> bool:
        """Renew the claimed outbox lease using all ownership fences."""
        db = self._db_client()
        if db is None or not row.get("lease_token"):
            return False
        result = await asyncio.to_thread(lambda: db.rpc("renew_action_outbox_lease", {
            "p_intent_id": row.get("intent_id"),
            "p_workspace_id": row.get("workspace_id"),
            "p_lease_token": row.get("lease_token"),
            "p_lease_seconds": self.lease_seconds,
        }).execute())
        return bool(getattr(result, "data", False))

    async def _heartbeat(self, row: dict[str, Any], stop: asyncio.Event, *, interval: int | None = None) -> None:
        """Keep an owned outbox lease live while a slow action is executing.

        A failed renewal is deliberately non-authoritative: execution ownership
        remains fenced by the Execution Ledger and final outbox finalization still
        requires the original lease token.
        """
        interval = interval if interval is not None else max(10, self.lease_seconds // 3)
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                try:
                    if not await self._renew_lease(row):
                        logger.warning("action outbox lease renewal rejected intent=%s", row.get("intent_id"))
                        return
                except Exception:
                    logger.exception("action outbox lease heartbeat failed intent=%s", row.get("intent_id"))
                    return

    async def process_row(self, row: dict[str, Any]) -> dict[str, Any]:
        from services.action_kernel import build_default_action_kernel
        db = self._db_client()
        if self.connector_authorizer is None:
            # Preserve compatibility with existing builder overrides/mocks
            # when no connector execution path is configured.
            kernel = build_default_action_kernel(db, allow_in_memory=False)
        else:
            kernel = build_default_action_kernel(
                db, allow_in_memory=False,
                connector_authorizer=self.connector_authorizer,
            )
        heartbeat_stop = asyncio.Event()

        heartbeat_task = asyncio.create_task(self._heartbeat(row, heartbeat_stop)) if row.get("lease_token") else None
        try:
            result = await kernel.process_outbox_row(row)
            status = str(result.get("status") or "")
            # A recovery release is control-plane evidence only. Close it as
            # recovered *only* after this exact outbox intent reports terminal
            # success. The DB RPC re-checks plan, workspace, intent, execution,
            # and authoritative outbox state under row locks.
            if status == "succeeded" and row.get("recovery_plan_id"):
                try:
                    from services.v67_recovery_lifecycle import recovery_success_rpc_payload
                    closure = await asyncio.to_thread(lambda: db.rpc("mark_recovery_recovered", recovery_success_rpc_payload(
                        plan_id=str(row.get("recovery_plan_id")),
                        intent_id=str(row.get("intent_id") or ""),
                        workspace_id=str(row.get("workspace_id") or ""),
                        execution_id=str(result.get("execution_id") or "") or None,
                    )).execute())
                    result["recovery_closure"] = {"ok": bool(getattr(closure, "data", False)), "state": "recovered" if getattr(closure, "data", False) else "not_closed"}
                except Exception as exc:
                    # Do not turn an actual execution success into a false
                    # execution failure. Closure is control-plane bookkeeping;
                    # its failure creates repairable recovery-state debt.
                    logger.exception("failed to close recovery lifecycle intent=%s", row.get("intent_id"))
                    result["recovery_closure"] = {"ok": False, "state": "closure_pending", "error": str(exc)[:500]}
            if status in {"failed", "uncertain", "reconciliation_required"}:
                contract = kernel._contracts.get(str(row.get("action_type") or ""))
                from services.autonomous_exception_recovery import RecoveryCoordinator
                coordinator = RecoveryCoordinator(db)
                recovery = await coordinator.handle_failure(
                    row=row, result=result,
                    idempotent=bool(contract and contract.autonomous_retryable),
                    irreversible=bool(contract and contract.irreversible),
                    requires_approval=bool(contract and contract.requires_approval),
                    has_reconciler=bool(contract and contract.reconciler),
                )
                result["recovery"] = recovery
            return result
        except Exception as exc:
            intent_id = str(row.get("intent_id") or "")
            workspace_id = str(row.get("workspace_id") or "")
            error_message = str(exc)[:1000]
            logger.exception("action intent failed intent=%s: %s", intent_id, exc)
            # A worker crash/transport exception is deliberately represented as
            # reconciliation_required rather than a false success. The execution
            # ledger is authoritative for whether an external side effect occurred.
            failure_result = {
                "ok": False,
                "status": "reconciliation_required",
                "intent_id": intent_id,
                "execution_id": str(row.get("execution_id") or intent_id),
                "error": error_message,
                "reconciliation_required": True,
            }
            if intent_id and workspace_id and row.get("lease_token"):
                try:
                    await asyncio.to_thread(lambda: db.rpc("finalize_action_outbox", {
                        "p_intent_id": intent_id, "p_workspace_id": workspace_id,
                        "p_lease_token": row.get("lease_token"), "p_status": "reconciliation_required",
                        "p_error": error_message,
                    }).execute())
                except Exception:
                    logger.exception("failed to persist action uncertainty intent=%s", intent_id)
                # A worker-level exception used to terminate here without entering
                # V67. That created a blind spot: failures occurring outside the
                # normal kernel result path received no durable exception evidence
                # or recovery classification. Feed the same conservative
                # uncertainty signal into the recovery coordinator. Because the
                # result is explicitly reconciliation_required, V67 can never
                # turn this path into a blind autonomous retry.
                try:
                    contract = kernel._contracts.get(str(row.get("action_type") or ""))
                    from services.autonomous_exception_recovery import RecoveryCoordinator
                    recovery = await RecoveryCoordinator(db).handle_failure(
                        row=row, result=failure_result,
                        idempotent=bool(contract and contract.autonomous_retryable),
                        irreversible=bool(contract and contract.irreversible),
                        requires_approval=bool(contract and contract.requires_approval),
                        has_reconciler=bool(contract and contract.reconciler),
                    )
                    failure_result["recovery"] = recovery
                except Exception:
                    logger.exception("failed to persist/classify V67 recovery intent=%s", intent_id)
            return failure_result
        finally:
            heartbeat_stop.set()
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass

    async def drain_once(self) -> dict[str, Any]:
        """Claim and process one bounded batch, then return execution counts.

        Rows run with bounded concurrency. Every claimed row is processed to a
        terminal/leased outcome by ``process_row``; a stop signal does not abort
        an already-claimed row, so a deploy cannot abandon a governed action in
        an ambiguous state (the lease and execution ledger remain authoritative
        if the process is killed before finalization).
        """
        rows = await self.claim()
        if not rows:
            return {"claimed": 0, "published": 0, "failed": 0, "results": []}

        semaphore = asyncio.Semaphore(self.max_concurrency)

        async def _bounded(row: dict[str, Any]) -> dict[str, Any]:
            async with semaphore:
                return await self.process_row(row)

        tasks = [asyncio.create_task(_bounded(row)) for row in rows]
        try:
            results = await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        except Exception:
            # A single unexpected row failure must not orphan its siblings.
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        terminal_failures = {"failed", "uncertain", "reconciliation_required", "cancelled"}
        published = 0
        failed = 0
        for result in results:
            status = str((result or {}).get("status") or "")
            if status in {"succeeded", "ok", "published"}:
                published += 1
            elif status in terminal_failures:
                failed += 1
        return {
            "claimed": len(rows),
            "published": published,
            "failed": failed,
            # Held = non-terminal outcomes (approval_required, governance_required,
            # in_progress). They are not failures; they are waiting on authority or
            # another lease holder.
            "held": len(results) - published - failed,
            "results": list(results),
        }

    async def run_once(self) -> dict[str, Any]:
        return await self.drain_once()

    def request_stop(self) -> None:
        """Ask a running drainer to finish its current batch and exit."""
        if self._stop_event is not None:
            self._stop_event.set()

    async def _wait_for_stop(self, stop_event: asyncio.Event, timeout: float) -> None:
        events = [stop_event]
        if self._stop_event is not None and self._stop_event is not stop_event:
            events.append(self._stop_event)
        waiters = [asyncio.ensure_future(event.wait()) for event in events]
        try:
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                if not waiter.done():
                    waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)

    async def run(self, stop_event: asyncio.Event, interval_seconds: float | None = None) -> None:
        """Own this process and drain until ``stop_event`` is set.

        Raises ``RuntimeError`` if another drainer already owns the process. The
        loop is exception resilient: a failed claim/cycle is logged, backed off
        within a bounded delay, and retried rather than terminating the worker.
        """
        if not _acquire_process_owner(self.worker_id):
            raise RuntimeError("action outbox drainer already owns this process")

        interval = self.poll_interval if interval_seconds is None else max(0.1, float(interval_seconds))
        max_backoff = 60.0
        try:
            self._stop_event = asyncio.Event()
            logger.info("action outbox drainer started worker=%s", self.worker_id)
            while not stop_event.is_set() and not self._stop_event.is_set():
                delay = interval
                try:
                    result = await self.drain_once()
                    self._notify_cycle(result=result)
                    if result["claimed"]:
                        logger.info(
                            "action outbox processed=%d published=%d failed=%d",
                            result["claimed"], result.get("published", 0), result.get("failed", 0),
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._notify_cycle(error=exc)
                    logger.exception("action outbox dispatch cycle failed")
                    delay = min(max(interval, self.error_backoff_seconds), max_backoff)
                try:
                    await self._wait_for_stop(stop_event, delay)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("action outbox stop wait failed")
        finally:
            self._stop_event = None
            _release_process_owner(self.worker_id)
            logger.info("action outbox drainer stopped worker=%s", self.worker_id)


async def run(stop_event: asyncio.Event, interval_seconds: float | None = None) -> None:
    await ActionOutboxWorker().run(stop_event, interval_seconds=interval_seconds)
