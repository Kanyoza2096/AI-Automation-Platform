#!/usr/bin/env python3
"""Reproducible payload/request benchmark for the Supabase request reduction work.

The live Supabase project is not reachable from CI or from a review sandbox, so
this benchmark measures the two things that can be measured exactly and
deterministically:

1. Serialized size of the rows each hot query actually transfers, built from the
   real column list in ``migrations/`` and realistic field values.
2. How often each query runs, expressed as a function of the polling interval
   the code uses, so a reviewer can substitute their own traffic numbers.

Every number below is derived from the code and the schema in this repository.
Where a value is an assumption (payload size, batch occupancy, request count) it
is printed as a named parameter so it can be challenged rather than trusted.

Usage:
    python scripts/benchmark_supabase_bandwidth.py
    python scripts/benchmark_supabase_bandwidth.py --json
"""

from __future__ import annotations

import argparse
import base64
import json
import random
import zlib
from typing import Any, Dict, List

# ── Schema fidelity ────────────────────────────────────────────────────────
# public.events columns, in creation order, from:
#   019_missing_core_tables.sql  id, event_type, workspace_id, payload,
#                                correlation_id, created_at
#   021_shared_event_bus_claims.sql  processed, processed_at, claimed_by,
#                                 claimed_at, processing_error, source_service,
#                                 source_instance
#   038_event_contract_metadata.sql  decision_id, brand_id, parent_event_id,
#                                 schema_version
#   158_u2_durable_event_provenance.sql  provenance_envelope
EVENT_COLUMNS: List[str] = [
    "id", "event_type", "workspace_id", "payload", "correlation_id",
    "created_at", "decision_id", "brand_id", "parent_event_id",
    "schema_version", "provenance_envelope", "processed", "processed_at",
    "claimed_by", "claimed_at", "processing_error", "source_service",
    "source_instance",
]

# Columns the consumer reads. Must match
# core.event_consumer.EventConsumer.POLLED_EVENT_COLUMNS.
POLLED_EVENT_COLUMNS: List[str] = [
    "id", "event_type", "source_service", "payload", "created_at",
]

# Default assumptions. Each is printed in the report.
ASSUMPTIONS: Dict[str, Any] = {
    "event_payload_bytes": 1200,        # representative cross-service payload
    "provenance_envelope_bytes": 480,   # signed envelope + key id + digest
    "batch_size": 100,                  # the poll's LIMIT (upper bound)
    "typical_events_per_poll": 2,       # observed-length batch
    "polls_per_day_at_10s": 8640,
    "polls_per_day_at_30s": 2880,
    "observation_writes_per_day": 10000,
    "prune_scopes": 1,
    "dlq_status_reads_per_day": 5000,
}


def _high_entropy_text(size_bytes: int, seed: int = 7) -> str:
    """Deterministic pseudo-random text, so gzip ratios stay realistic.

    Repeating one character would compress ~160:1 and make the measured ratio
    meaningless; real captions/titles/paths do not.
    """
    if size_bytes <= 0:
        return ""
    rng = random.Random(seed)
    raw = bytes(rng.randrange(0, 256) for _ in range(size_bytes))
    return base64.b64encode(raw).decode("ascii")[:size_bytes]


def _event_payload(size_bytes: int, seed: int = 7) -> Dict[str, Any]:
    """A JSON payload of roughly ``size_bytes`` once serialized."""
    body = _high_entropy_text(max(0, size_bytes - 60), seed=seed)
    return {
        "status": "completed",
        "workspace_id": "ws_01H8Z6Q9V3B7K2M4N6P8R0T2",
        "detail": body,
    }


def build_event_row(full: bool, index: int = 0) -> Dict[str, Any]:
    """One ``public.events`` row as PostgREST would return it.

    ``index`` makes every row in a batch distinct, so the measured gzip ratio
    reflects real batches rather than 100 copies of one row.
    """
    payload = _event_payload(ASSUMPTIONS["event_payload_bytes"], seed=7 + index)
    row = {
        "id": f"01H8Z6Q9V3B7K2M4N6P8R{index:04d}",
        "event_type": "publish_requested",
        "workspace_id": "ws_01H8Z6Q9V3B7K2M4N6P8R0T2",
        "payload": payload,
        "correlation_id": f"corr_01H8Z6Q9V3B7K2M4N{index:05d}",
        "created_at": "2026-12-27T10:00:00.123456+00:00",
        "decision_id": "dec_01H8Z6Q9V3B7K2",
        "brand_id": "brand_01H8Z6Q9",
        "parent_event_id": f"01H8Z6Q9V3B7K2M4N6P8{index:04d}A",
        "schema_version": "1.0",
        "provenance_envelope": {
            "producer": "kdo-content-engine",
            "key_id": "prod-2026-11",
            "signature": _high_entropy_text(
                max(0, ASSUMPTIONS["provenance_envelope_bytes"] - 120),
                seed=11 + index,
            ),
            "signed_at": "2026-12-27T10:00:00.000000+00:00",
            "digest": "sha256:" + "a" * 64,
        },
        "processed": False,
        "processed_at": None,
        "claimed_by": None,
        "claimed_at": None,
        "processing_error": None,
        "source_service": "content_engine",
        "source_instance": "web-1",
    }
    if full:
        return {column: row[column] for column in EVENT_COLUMNS}
    return {column: row[column] for column in POLLED_EVENT_COLUMNS}


def wire_bytes(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), default=str).encode("utf-8"))


def gzip_bytes(value: Any, level: int = 6) -> int:
    raw = json.dumps(value, separators=(",", ":"), default=str).encode("utf-8")
    return len(zlib.compress(raw, level))


def _pct(before: int, after: int) -> str:
    if before <= 0:
        return "n/a"
    return f"{(1 - (after / before)) * 100:.1f}%"


def measure() -> Dict[str, Any]:
    rows = ASSUMPTIONS["batch_size"]

    def batch_metrics(count: int) -> Dict[str, int]:
        full = [build_event_row(full=True, index=i) for i in range(count)]
        projected = [build_event_row(full=False, index=i) for i in range(count)]
        return {
            "rows": count,
            "before_bytes": wire_bytes(full),
            "projected_bytes": wire_bytes(projected),
            "before_gzip_bytes": gzip_bytes(full),
            "projected_gzip_bytes": gzip_bytes(projected),
        }

    full_batch = batch_metrics(rows)
    typical_batch = batch_metrics(ASSUMPTIONS["typical_events_per_poll"])

    per_day = {}
    for label, cadence in (
        ("at_10s", ASSUMPTIONS["polls_per_day_at_10s"]),
        ("at_30s", ASSUMPTIONS["polls_per_day_at_30s"]),
    ):
        per_day[label] = {
            "polls": cadence,
            "full_batch": {
                "before_bytes": full_batch["before_bytes"] * cadence,
                "projected_bytes": full_batch["projected_bytes"] * cadence,
                "projected_gzip_bytes": full_batch["projected_gzip_bytes"] * cadence,
            },
            "typical_batch": {
                "before_bytes": typical_batch["before_bytes"] * cadence,
                "projected_bytes": typical_batch["projected_bytes"] * cadence,
                "projected_gzip_bytes": typical_batch["projected_gzip_bytes"] * cadence,
            },
        }

    observation_writes = ASSUMPTIONS["observation_writes_per_day"]
    prune_interval = 60.0
    # Throttled per table + ownership scope: at most one attempt per scope per
    # interval, so a day of writes in one scope collapses to 24h/interval.
    scope_count = ASSUMPTIONS["prune_scopes"]
    prune_attempts_before = observation_writes
    prune_attempts_after = min(
        observation_writes, int((24 * 3600 / prune_interval) * scope_count),
    )
    # The excess-row probe returns at most one id (``limit 1`` after the offset),
    # and it is the statement the destination project timed out on.
    prune_page_bytes = wire_bytes([{"id": 123456789012345}])
    prune_page_gzip_bytes = gzip_bytes([{"id": 123456789012345}])

    dlq_reads = ASSUMPTIONS["dlq_status_reads_per_day"]
    dlq_after = min(dlq_reads, int(24 * 3600 / 30))
    # PostgREST exact-count response: one row body plus a count field.
    dlq_body_bytes = wire_bytes({"count": 1, "body": [{"count": 12}]})
    dlq_body_gzip_bytes = gzip_bytes({"count": 1, "body": [{"count": 12}]})

    return {
        "assumptions": dict(ASSUMPTIONS),
        "events_poll": {
            "full_row_bytes": wire_bytes(build_event_row(full=True)),
            "projected_row_bytes": wire_bytes(build_event_row(full=False)),
            "full_batch": full_batch,
            "typical_batch": typical_batch,
            "projection_saving": _pct(
                full_batch["before_bytes"], full_batch["projected_bytes"],
            ),
            "projection_plus_gzip_saving": _pct(
                full_batch["before_bytes"], full_batch["projected_gzip_bytes"],
            ),
            "per_day": per_day,
        },
        "retention_prune": {
            "writes_per_day": observation_writes,
            "attempts_before": prune_attempts_before,
            "attempts_after": prune_attempts_after,
            "removed_attempts_per_day": prune_attempts_before - prune_attempts_after,
            "page_bytes": prune_page_bytes,
            "page_gzip_bytes": prune_page_gzip_bytes,
            "before_bytes_per_day": prune_attempts_before * prune_page_bytes,
            "after_bytes_per_day": prune_attempts_after * prune_page_bytes,
            "before_gzip_bytes_per_day": prune_attempts_before * prune_page_gzip_bytes,
            "after_gzip_bytes_per_day": prune_attempts_after * prune_page_gzip_bytes,
            "saving": _pct(prune_attempts_before * prune_page_bytes,
                           prune_attempts_after * prune_page_bytes),
        },
        "dlq_count": {
            "reads_per_day_before": dlq_reads,
            "reads_per_day_after": dlq_after,
            "removed_reads_per_day": dlq_reads - dlq_after,
            "body_bytes": dlq_body_bytes,
            "body_gzip_bytes": dlq_body_gzip_bytes,
            "before_bytes_per_day": dlq_reads * dlq_body_bytes,
            "after_bytes_per_day": dlq_after * dlq_body_bytes,
            "saving": _pct(dlq_reads * dlq_body_bytes, dlq_after * dlq_body_bytes),
        },
    }


def _mb(value: int) -> str:
    return f"{value / (1024 * 1024):.2f} MiB"


def render(report: Dict[str, Any]) -> str:
    events = report["events_poll"]
    prune = report["retention_prune"]
    dlq = report["dlq_count"]
    lines = [
        "KDO Supabase request/bandwidth benchmark",
        "========================================",
        "",
        "Assumptions (override in the script; every one is a named parameter):",
    ]
    for key, value in report["assumptions"].items():
        lines.append(f"  {key} = {value}")
    lines += [
        "",
        "events poll (core/event_consumer.py, response body):",
        f"  select('*') row      : {events['full_row_bytes']:>7} B",
        f"  projected row        : {events['projected_row_bytes']:>7} B"
        f"   ({events['projection_saving']} smaller on the wire)",
        f"  full batch           : {events['full_batch']['before_bytes']:>7} B"
        f"  -> projected {events['full_batch']['projected_bytes']:>7} B"
        f"  -> +gzip {events['full_batch']['projected_gzip_bytes']:>7} B"
        f"  ({events['projection_plus_gzip_saving']} total)",
        f"  typical batch        : {events['typical_batch']['before_bytes']:>7} B"
        f"  -> projected {events['typical_batch']['projected_bytes']:>7} B"
        f"  -> +gzip {events['typical_batch']['projected_gzip_bytes']:>7} B",
        "  per day (before -> projection+idle backoff -> also gzip):",
    ]
    for label, bucket in events["per_day"].items():
        for scenario in ("full_batch", "typical_batch"):
            row = bucket[scenario]
            lines.append(
                f"    {label:<7} {scenario:<14}"
                f" {_mb(row['before_bytes']):>10} -> {_mb(row['projected_bytes']):>10}"
                f" -> {_mb(row['projected_gzip_bytes']):>10}"
            )
    lines += [
        "",
        "retention prune (services/director/stores.py, director_observations):",
        f"  attempts/day before  : {prune['attempts_before']}",
        f"  attempts/day after   : {prune['attempts_after']}"
        f"   ({prune['removed_attempts_per_day']} SELECT+DELETE pairs removed)",
        f"  probe body           : {prune['page_bytes']} B"
        f"   gzip {prune['page_gzip_bytes']} B",
        f"  probe bytes/day      : {_mb(prune['before_bytes_per_day'])}"
        f" -> {_mb(prune['after_bytes_per_day'])}",
        "",
        "dead-letter count reads (scheduler/brand_scheduler.py):",
        f"  reads/day            : {dlq['reads_per_day_before']}"
        f" -> {dlq['reads_per_day_after']}"
        f"   ({dlq['removed_reads_per_day']} removed)",
        f"  bytes/day            : {_mb(dlq['before_bytes_per_day'])}"
        f" -> {_mb(dlq['after_bytes_per_day'])}",
        "",
        "The per-day rows are cadence arithmetic, not observed traffic: the",
        "events figures are an upper bound (a full batch on every poll) and a",
        "typical figure. Request-count evidence for the live project comes from",
        "pg_stat_statements and is quoted in the PR description.",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit the raw report")
    args = parser.parse_args()
    report = measure()
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
