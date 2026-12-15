"""WP13 canonical evidence hydration from the signed Facebook health source.

This is a producer-specific adapter, not a universal trust shortcut. It reads
only durable signed events and their verified receipt chain, then binds those
source records to an exact task using the canonical Director mission journal.
Other evidence producers remain unsupported until they have their own verified
source adapters.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from .evidence_verification import (
    EvidenceRecord,
    EvidenceRegistry,
    VerificationRecord,
)
from .supervision.contracts import ScopeType, SupervisorScope
from .supervision.observation_adapters import (
    ObservationBatchStatus,
    TenantFacebookHealthObservationAdapter,
)


_HASH_RE = re.compile(r"(?:^|:)hash:([0-9a-f]{64})$")


@dataclass(frozen=True)
class EvidenceHydrationResult:
    connected: bool
    registered_refs: tuple[str, ...] = ()
    diagnostics: tuple[str, ...] = ()


class FacebookMissionTaskEvidenceSource:
    """Hydrate only task-referenced evidence proven by the signed FB health source."""

    def __init__(self, supabase_client: Any, provenance_verifier: Any) -> None:
        if supabase_client is None:
            raise ValueError("wp13_evidence_service_role_client_required")
        if not callable(provenance_verifier):
            raise ValueError("wp13_evidence_provenance_verifier_required")
        self._client = supabase_client
        self._verifier = provenance_verifier

    async def hydrate(
        self,
        runtime: Any,
        *,
        registry: EvidenceRegistry,
        workspace_id: str,
        mission_id: str,
        task_id: str,
        verification: Mapping[str, Any] | VerificationRecord | None = None,
    ) -> EvidenceHydrationResult:
        workspace = str(workspace_id or "").strip()
        mission = str(mission_id or "").strip()
        task = str(task_id or "").strip()
        if not workspace or not mission or not task:
            raise ValueError("wp13_evidence_scope_required")

        task_row = await runtime.store.get_workspace_task(
            task_id=task,
            workspace_id=workspace,
            mission_id=mission,
        )
        if not isinstance(task_row, Mapping):
            raise ValueError("wp13_canonical_task_not_found")
        snapshot = await runtime.load_snapshot(
            mission_id=mission, workspace_id=workspace
        )
        state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
        task_results = state.get("task_results")
        task_result = task_results.get(task) if isinstance(task_results, Mapping) else None
        task_result = task_result if isinstance(task_result, Mapping) else {}

        task_refs: set[str] = set()
        for item in state.get("evidence_refs") or ():
            if isinstance(item, Mapping) and item.get("task_id") == task and item.get("ref"):
                task_refs.add(str(item["ref"]).strip())
        for item in task_result.get("evidence_refs") or ():
            if isinstance(item, Mapping):
                item = item.get("ref")
            if isinstance(item, str) and item.strip():
                task_refs.add(item.strip())
        task_refs.discard("")
        if len(task_refs) > 100 or any(len(ref) > 512 for ref in task_refs):
            raise ValueError("wp13_task_evidence_reference_limit_exceeded")
        if not task_refs:
            return EvidenceHydrationResult(
                connected=True, diagnostics=("task_has_no_canonical_evidence_refs",)
            )

        adapter = TenantFacebookHealthObservationAdapter(
            self._client,
            workspace_id=workspace,
            provenance_verifier=self._verifier,
            max_records=100,
        )
        scope = SupervisorScope(ScopeType.WORKSPACE, workspace)
        registered: set[str] = set()
        diagnostics: list[str] = []
        offset = 0
        for _page in range(10):
            batch = await adapter.read(scope, offset=offset)
            if batch.status in {
                ObservationBatchStatus.UNAVAILABLE,
                ObservationBatchStatus.FAILED,
            }:
                return EvidenceHydrationResult(
                    connected=False,
                    registered_refs=tuple(sorted(registered)),
                    diagnostics=tuple(batch.diagnostics) or ("facebook_evidence_source_unavailable",),
                )
            for observation in batch.observations:
                match = _HASH_RE.search(observation.source_version)
                if (
                    observation.provenance.value != "verified"
                    or match is None
                    or observation.observed_at is None
                ):
                    continue
                content_hash = "sha256:" + match.group(1)
                for ref in set(observation.evidence_refs).intersection(task_refs):
                    record = EvidenceRecord(
                        evidence_id=ref,
                        workspace_id=workspace,
                        mission_id=mission,
                        task_id=task,
                        source=observation.producer_id,
                        source_type=observation.source_type,
                        content_hash=content_hash,
                        observed_at=observation.observed_at.isoformat(),
                        trust_class="authoritative",
                        provenance={
                            "verification": "ed25519_signed_event_and_receipt_chain",
                            "producer_id": observation.producer_id,
                            "contract_name": observation.contract_name,
                            "source_event_id": observation.source_id,
                            "source_version": observation.source_version,
                            "source_status": observation.source_status,
                        },
                        limitations=(
                            ("source_observation_stale",)
                            if observation.status == "stale"
                            else ()
                        ),
                    )
                    registry.add_evidence(record)
                    registered.add(ref)
            diagnostics.extend(batch.diagnostics)
            if not batch.next_cursor:
                break
            offset = int(batch.next_cursor)
        else:
            diagnostics.append("facebook_evidence_scan_page_limit_reached")

        candidate = verification
        if candidate is None:
            candidate = task_result.get("verification_record")
        if candidate is not None:
            try:
                record = (
                    candidate
                    if isinstance(candidate, VerificationRecord)
                    else VerificationRecord.from_mapping(candidate)
                )
                if (
                    record.workspace_id != workspace
                    or record.mission_id != mission
                    or record.task_id != task
                ):
                    diagnostics.append("verification_record_scope_mismatch")
                else:
                    checked_hashes = set(record.checked_evidence_hashes)
                    hashes_valid = all(
                        (evidence_record := registry.get_evidence(ref)) is not None
                        and evidence_record.content_hash in checked_hashes
                        for ref in record.evidence_refs
                    )
                    if not hashes_valid:
                        diagnostics.append("verification_did_not_check_canonical_evidence_hash")
                    else:
                        try:
                            registry.add_verification(record)
                        except Exception:
                            diagnostics.append("verification_record_not_accepted")
            except Exception:
                diagnostics.append("verification_record_invalid")

        return EvidenceHydrationResult(
            connected=True,
            registered_refs=tuple(sorted(registered)),
            diagnostics=tuple(dict.fromkeys(diagnostics))[:20],
        )


__all__ = ["EvidenceHydrationResult", "FacebookMissionTaskEvidenceSource"]
