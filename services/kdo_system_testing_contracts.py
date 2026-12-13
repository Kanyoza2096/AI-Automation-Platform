"""Shared, storage-agnostic contracts for the KDO System Testing Engine.

Both the SQLite local store and the PostgreSQL durable store compute evidence
identities with these helpers. Keeping the hash input in one place means a
chain written by one backend verifies with the other.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping

GENESIS_HASH = "0" * 64
MAX_EVIDENCE_BYTES = 1_000_000

EVIDENCE_BINDING_FIELDS = (
    "tenant_id",
    "workspace_id",
    "run_id",
    "scope_seq",
    "event_type",
    "payload_sha256",
    "previous_hash",
    "created_at",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def evidence_record_hash(
    *,
    tenant_id: str,
    workspace_id: str,
    run_id: str,
    scope_seq: int,
    event_type: str,
    payload_sha256: str,
    previous_hash: str,
    created_at: str,
) -> str:
    return sha256_text(
        canonical_json(
            {
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "run_id": run_id,
                "scope_seq": int(scope_seq),
                "event_type": event_type,
                "payload_sha256": payload_sha256,
                "previous_hash": previous_hash,
                "created_at": created_at,
            }
        )
    )


def verify_evidence_rows(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Verify an ordered per-workspace evidence chain.

    ``rows`` must be ordered by ``scope_seq`` ascending and contain the
    persisted column values. This function trusts nothing else: it recomputes
    the payload digest, the record hash and the chain linkage.
    """
    previous = GENESIS_HASH
    expected_seq = 1
    for row in rows:
        seq = int(row["scope_seq"])
        if seq != expected_seq:
            return {
                "valid": False,
                "records": len(rows),
                "head": previous,
                "first_invalid_scope_seq": seq,
                "reason": "sequence_gap",
            }
        if sha256_text(str(row["payload_json"])) != row["payload_sha256"]:
            return {
                "valid": False,
                "records": len(rows),
                "head": previous,
                "first_invalid_scope_seq": seq,
                "reason": "payload_digest_mismatch",
            }
        expected_hash = evidence_record_hash(
            tenant_id=str(row["tenant_id"]),
            workspace_id=str(row["workspace_id"]),
            run_id=str(row["run_id"]),
            scope_seq=seq,
            event_type=str(row["event_type"]),
            payload_sha256=str(row["payload_sha256"]),
            previous_hash=previous,
            created_at=str(row["created_at"]),
        )
        if expected_hash != row["record_hash"] or row["previous_hash"] != previous:
            return {
                "valid": False,
                "records": len(rows),
                "head": previous,
                "first_invalid_scope_seq": seq,
                "reason": "hash_chain_mismatch",
            }
        previous = str(row["record_hash"])
        expected_seq += 1
    return {
        "valid": True,
        "records": len(rows),
        "head": previous,
        "first_invalid_scope_seq": None,
        "reason": None,
    }
