"""Advisory-only performance signals derived from signed verified outcomes.

This is the Director-facing consumer of the verifier's durable verified-outcome
projection. It is deliberately narrow and fail-closed:

* it is **default-off** — with no explicit enable flag, trusted verifier keys or
  reader it returns no signals, so adaptive allocation falls back to pure
  exploration;
* it consumes only rows whose Ed25519 signature validates against an
  operator-configured trusted verifier **public** key. It never holds a private
  key and never reads the isolated verification ledger directly;
* a row contributes only when it is an independent PASS/FAIL with canonical
  attribution (``engine_id == producer_id`` and ``verifier_id != producer_id``),
  matches the requested workspace/engine/capability, is fresh and not duplicated;
* a reader error, malformed row or missing trust configuration yields no signals
  (safe exploration), never a fabricated or negative ranking;
* it grants no execution, admission or publish authority.

The only import from the verifier package is the pure signed-outcome contract
(schema, signing payload and signature verification). The verifier runtime, app
and database adapters are never imported here.
"""
from __future__ import annotations

import inspect
import json
import os
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Sequence

from .adaptive_allocation import (
    TRUST_VERIFIED,
    PerformanceSignal,
)
from services.verification.verified_outcomes import (
    OUTCOME_RESULTS,
    VerifiedOutcome,
    VerifiedOutcomeError,
    normalize_trusted_verifiers,
    verify_verified_outcome_signature,
)

ENABLE_ENV = "KDO_DIRECTOR_VERIFIED_PERFORMANCE_ENABLED"
TRUSTED_KEYS_ENV = "KDO_DIRECTOR_TRUSTED_VERIFIER_KEYS"
DEFAULT_RETENTION_SECONDS = 30 * 24 * 3600.0
DEFAULT_MAX_OUTCOMES_PER_KEY = 200
PRODUCED_BY = "verified_outcome_projection"


class VerifiedOutcomeReader(Protocol):
    def outcomes_for(
        self,
        *,
        workspace_id: str,
        engine_id: str,
        capability: str,
        limit: int = 200,
    ) -> Sequence[Any]: ...


class InMemoryVerifiedOutcomeReader:
    """Deterministic reader for tests and explicit operator wiring."""

    def __init__(self, outcomes: Sequence[Any] = (), *, fail: bool = False) -> None:
        self._outcomes = list(outcomes)
        self._fail = fail

    def add(self, outcome: Any) -> None:
        self._outcomes.append(outcome)

    def outcomes_for(
        self,
        *,
        workspace_id: str,
        engine_id: str,
        capability: str,
        limit: int = 200,
    ) -> Sequence[Any]:
        if self._fail:
            raise RuntimeError("verified outcome reader unavailable")
        workspace = str(workspace_id or "").strip()
        engine = str(engine_id or "").strip()
        cap = str(capability or "").strip()
        matched = [
            item
            for item in self._outcomes
            if _field(item, "workspace_id") == workspace
            and _field(item, "engine_id") == engine
            and _field(item, "capability") == cap
        ]
        return tuple(matched[: max(0, int(limit))])


def _field(item: Any, name: str) -> str:
    if isinstance(item, Mapping):
        return str(item.get(name) or "").strip()
    return str(getattr(item, name, "") or "").strip()


def _enabled_flag(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _parse_timestamp(value: str) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class VerifiedOutcomeSignalProvider:
    """Advisory performance signals from signature-verified durable outcomes."""

    def __init__(
        self,
        *,
        reader: VerifiedOutcomeReader | None = None,
        trusted_verifiers: Mapping[str, Any] | None = None,
        enabled: bool = False,
        retention_seconds: float | None = DEFAULT_RETENTION_SECONDS,
        max_outcomes_per_key: int = DEFAULT_MAX_OUTCOMES_PER_KEY,
        source: str = "verified_outcomes",
        now: Any = None,
    ) -> None:
        self._reader = reader
        self._now = now
        self._source = str(source or "verified_outcomes").strip()[:80]
        if retention_seconds is not None:
            if float(retention_seconds) <= 0:
                raise ValueError("retention_seconds_must_be_positive")
            self._retention = float(retention_seconds)
        else:
            self._retention = None
        if isinstance(max_outcomes_per_key, bool) or not isinstance(max_outcomes_per_key, int):
            raise ValueError("max_outcomes_per_key_invalid")
        if max_outcomes_per_key < 1 or max_outcomes_per_key > 100_000:
            raise ValueError("max_outcomes_per_key_invalid")
        self._max_outcomes = max_outcomes_per_key
        self._requested_enabled = bool(enabled)
        self._configuration_error = ""
        try:
            self._trusted = normalize_trusted_verifiers(trusted_verifiers)
        except VerifiedOutcomeError as exc:
            self._trusted = {}
            self._configuration_error = f"trusted_verifiers_invalid:{exc}"
        self._enabled = (
            self._requested_enabled
            and reader is not None
            and bool(self._trusted)
            and not self._configuration_error
        )

    @classmethod
    def from_environment(
        cls,
        *,
        reader: VerifiedOutcomeReader | None,
        environ: Mapping[str, str] | None = None,
    ) -> "VerifiedOutcomeSignalProvider":
        source = os.environ if environ is None else environ
        enabled = _enabled_flag(source.get(ENABLE_ENV))
        raw_keys = str(source.get(TRUSTED_KEYS_ENV, "") or "").strip()
        trusted: Mapping[str, Any] | None = None
        config_error = ""
        if raw_keys:
            try:
                parsed = json.loads(raw_keys)
                if isinstance(parsed, Mapping):
                    trusted = parsed
                else:
                    config_error = "trusted_verifiers_config_must_be_object"
            except json.JSONDecodeError:
                config_error = "trusted_verifiers_config_invalid"
        provider = cls(
            reader=reader,
            trusted_verifiers=trusted,
            enabled=enabled,
            source="verified_outcomes",
        )
        if config_error:
            provider._configuration_error = config_error
            provider._enabled = False
        return provider

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def requested_enabled(self) -> bool:
        return self._requested_enabled

    @property
    def configuration_error(self) -> str:
        return self._configuration_error

    @property
    def grants_publish_authority(self) -> bool:
        return False

    @property
    def execution_authority_granted(self) -> bool:
        return False

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "provider": "verified_outcome_signal_provider",
            "enabled": self._enabled,
            "requested_enabled": self._requested_enabled,
            "configuration_error": self._configuration_error,
            "source": self._source,
            "retention_seconds": self._retention,
            "max_outcomes_per_key": self._max_outcomes,
            "authority": "advisory_only",
            "execution_authority_granted": self.execution_authority_granted,
            "grants_publish_authority": self.grants_publish_authority,
        }

    def _reference_now(self) -> datetime:
        candidate = self._now() if callable(self._now) else self._now
        if isinstance(candidate, datetime):
            if candidate.tzinfo is None:
                candidate = candidate.replace(tzinfo=timezone.utc)
            return candidate.astimezone(timezone.utc)
        return datetime.now(timezone.utc)

    def signals_for(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        engine_id: str,
        capability: str,
    ) -> Sequence[PerformanceSignal]:
        if not self._enabled:
            return ()
        try:
            raw = self._reader.outcomes_for(
                workspace_id=workspace_id,
                engine_id=engine_id,
                capability=capability,
                limit=self._max_outcomes,
            )
            if inspect.isawaitable(raw):
                return ()
            rows = tuple(raw)
        except Exception:
            # A signal source failure must never block a mission or fabricate a
            # ranking; the candidate falls back to exploration.
            return ()

        now = self._reference_now()
        seen: set[str] = set()
        usable = 0
        passes = 0
        latest: datetime | None = None
        for item in rows:
            try:
                outcome = (
                    item
                    if isinstance(item, VerifiedOutcome)
                    else VerifiedOutcome.from_mapping(item)
                )
            except (VerifiedOutcomeError, TypeError, ValueError):
                continue
            if outcome.verification_id in seen:
                continue
            seen.add(outcome.verification_id)
            if outcome.workspace_id != str(workspace_id or "").strip():
                continue
            if outcome.engine_id != str(engine_id or "").strip():
                continue
            if outcome.capability != str(capability or "").strip():
                continue
            if outcome.result not in OUTCOME_RESULTS:
                continue
            if outcome.engine_id != outcome.producer_id:
                continue
            if outcome.verifier_id == outcome.producer_id:
                continue
            if not verify_verified_outcome_signature(outcome, self._trusted):
                continue
            observed = _parse_timestamp(outcome.verified_at)
            if observed is None:
                continue
            if self._retention is not None and (
                now - observed
            ).total_seconds() > self._retention:
                continue
            usable += 1
            if outcome.result == "PASS":
                passes += 1
            if latest is None or observed > latest:
                latest = observed
            if usable >= self._max_outcomes:
                break

        if usable == 0 or latest is None:
            return ()
        score = passes / usable
        return (
            PerformanceSignal(
                capability=capability,
                engine_id=engine_id,
                workspace_id=workspace_id,
                mission_id=None,
                source=self._source,
                trust=TRUST_VERIFIED,
                score=score,
                sample_count=usable,
                observed_at=latest.isoformat(),
                produced_by=PRODUCED_BY,
                independent=True,
            ),
        )


__all__ = [
    "DEFAULT_MAX_OUTCOMES_PER_KEY",
    "DEFAULT_RETENTION_SECONDS",
    "ENABLE_ENV",
    "InMemoryVerifiedOutcomeReader",
    "PRODUCED_BY",
    "TRUSTED_KEYS_ENV",
    "VerifiedOutcomeReader",
    "VerifiedOutcomeSignalProvider",
]
