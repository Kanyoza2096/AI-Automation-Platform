"""Recurring personal Gmail cleanup using the existing web-process lifecycle.

The durable per-account lease prevents duplicate cleanup cycles across workers.
No Director supervisor flag is changed or activated by this scheduler.
"""
from __future__ import annotations

import asyncio
import logging
import os
from uuid import uuid4

logger = logging.getLogger("kanyoza.email_cleanup_scheduler")

DEFAULT_INTERVAL_SECONDS = 900
MIN_INTERVAL_SECONDS = 300
MAX_INTERVAL_SECONDS = 3600
MAX_ACCOUNTS_PER_CYCLE = 10
MAX_MESSAGES_PER_ACCOUNT_CYCLE = 100
CLEANUP_BATCH_SIZE = 20
CLEANUP_BATCHES_PER_CYCLE = MAX_MESSAGES_PER_ACCOUNT_CYCLE // CLEANUP_BATCH_SIZE
LEASE_SECONDS = 1800
ACCOUNT_TIMEOUT_SECONDS = 240

_scheduler_task: asyncio.Task | None = None


def _enabled() -> bool:
    raw = os.getenv("KDO_EMAIL_CLEANUP_AUTOMATION_ENABLED", "true").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    required = (
        "GOOGLE_OAUTH_CLIENT_ID",
        "GOOGLE_OAUTH_CLIENT_SECRET",
        "GOOGLE_OAUTH_REDIRECT_URI",
    )
    if any(not os.getenv(name, "").strip() for name in required):
        logger.info("personal_gmail_cleanup_waiting_for_google_oauth_configuration")
        return False
    return True


def _interval_seconds() -> int:
    raw = os.getenv("KDO_EMAIL_CLEANUP_INTERVAL_SECONDS", str(DEFAULT_INTERVAL_SECONDS))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("invalid_email_cleanup_interval; using default=%d", DEFAULT_INTERVAL_SECONDS)
        return DEFAULT_INTERVAL_SECONDS
    return max(MIN_INTERVAL_SECONDS, min(value, MAX_INTERVAL_SECONDS))


async def run_email_cleanup_once() -> dict[str, int]:
    """Run a bounded cleanup cycle only for accounts with owner-enabled policy."""
    from services.email_triage_engine import EmailTriageEngine, EmailTriageStore
    from services.gmail_client import GmailClient

    store = EmailTriageStore()
    gmail = GmailClient.from_env()
    engine = EmailTriageEngine(store=store, gmail=gmail)
    totals = {"accounts_seen": 0, "accounts_claimed": 0,
              "messages_processed": 0, "messages_trashed": 0, "llm_calls": 0}
    try:
        accounts = store.list_auto_cleanup_accounts(limit=MAX_ACCOUNTS_PER_CYCLE)
        totals["accounts_seen"] = len(accounts)
        for account in accounts:
            owner_id = str(account.get("owner_id") or "")
            account_id = str(account.get("id") or "")
            workspace_id = str(account.get("workspace_id") or "")
            if not owner_id or not account_id or not workspace_id:
                continue
            lease_token = str(uuid4())
            if not store.claim_cleanup_lease(
                owner_id, account_id, lease_token, lease_seconds=LEASE_SECONDS
            ):
                continue
            totals["accounts_claimed"] += 1
            account_totals = {"messages_processed": 0, "messages_trashed": 0, "llm_calls": 0}
            try:
                # Each engine call evaluates at most 20 new message records.
                # Five sequential batches therefore cap this account at 100
                # newly processed messages per scheduler cycle.
                for _ in range(CLEANUP_BATCHES_PER_CYCLE):
                    result = await asyncio.wait_for(
                        engine.cleanup_account(
                            owner_id=owner_id,
                            workspace_id=workspace_id,
                            account_id=account_id,
                            max_messages=CLEANUP_BATCH_SIZE,
                        ),
                        timeout=ACCOUNT_TIMEOUT_SECONDS,
                    )
                    scanned = int(result.get("scanned") or 0)
                    already_processed = int(result.get("already_processed") or 0)
                    newly_processed = max(0, scanned - already_processed)
                    account_totals["messages_processed"] += newly_processed
                    account_totals["messages_trashed"] += int(result.get("trashed") or 0)
                    account_totals["llm_calls"] += int(result.get("llm_calls") or 0)
                    if not result.get("enabled") or newly_processed < CLEANUP_BATCH_SIZE:
                        break
                for key, value in account_totals.items():
                    totals[key] += value
                logger.info(
                    "personal_gmail_cleanup_account_completed",
                    extra={
                        "event": "personal_gmail_cleanup_account_completed",
                        **account_totals,
                        "account_cycle_limit": MAX_MESSAGES_PER_ACCOUNT_CYCLE,
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(
                    "personal_gmail_cleanup_account_failed",
                    extra={"event": "personal_gmail_cleanup_account_failed", "error_class": type(exc).__name__},
                )
            finally:
                try:
                    store.release_cleanup_lease(account_id, lease_token)
                except Exception:
                    logger.exception("personal_gmail_cleanup_lease_release_failed")
        return totals
    finally:
        await engine.aclose()
        await gmail.aclose()


async def _periodic_email_cleanup() -> None:
    interval = _interval_seconds()
    logger.info(
        "personal_gmail_cleanup_loop_started",
        extra={"event": "personal_gmail_cleanup_loop_started", "interval_seconds": interval},
    )
    await asyncio.sleep(30)
    while True:
        try:
            result = await run_email_cleanup_once()
            logger.info(
                "personal_gmail_cleanup_cycle_completed",
                extra={"event": "personal_gmail_cleanup_cycle_completed", **result},
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(
                "personal_gmail_cleanup_cycle_failed",
                extra={"event": "personal_gmail_cleanup_cycle_failed", "error_class": type(exc).__name__},
            )
        await asyncio.sleep(interval)


async def start_email_cleanup_scheduler() -> None:
    """Start one recurring task; account policy and DB leases gate all mailbox writes."""
    global _scheduler_task
    if not _enabled():
        logger.info("personal_gmail_cleanup_disabled_by_configuration")
        return
    if _scheduler_task is None or _scheduler_task.done():
        _scheduler_task = asyncio.create_task(
            _periodic_email_cleanup(), name="personal-gmail-cleanup"
        )
        logger.info(
            "personal_gmail_cleanup_scheduler_started",
            extra={"event": "personal_gmail_cleanup_scheduler_started", "interval_seconds": _interval_seconds()},
        )


async def stop_email_cleanup_scheduler() -> None:
    """Cancel and await the recurring task during application shutdown."""
    global _scheduler_task
    task = _scheduler_task
    _scheduler_task = None
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("personal_gmail_cleanup_scheduler_shutdown_failed")
