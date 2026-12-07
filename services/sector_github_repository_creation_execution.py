"""Governed GitHub repository creation action for the KDO Action Kernel."""
from __future__ import annotations

import asyncio
from typing import Any

from services.action_kernel import ActionContract


GITHUB_REPOSITORY_CREATE_ACTION = "github_repository_create"
GITHUB_REPOSITORY_CREATE_DECISION = "github_repository_create"


def register_github_repository_creation_action(
    kernel: Any,
    github_adapter: Any,
    *,
    workspace_id: str,
) -> str:
    """Register a durable, decision-bound repository creation side effect."""
    if kernel is None or not callable(getattr(kernel, "register", None)):
        raise ValueError("canonical_action_kernel_required")
    if github_adapter is None or not callable(getattr(github_adapter, "create_repository", None)):
        raise ValueError("github_repository_creation_adapter_required")
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise ValueError("github_repository_creation_workspace_required")

    bound_workspace = workspace_id.strip()

    async def execute(parameters: dict[str, Any], intent: Any) -> dict[str, Any]:
        if str(intent.workspace_id or "").strip() != bound_workspace:
            return {
                "ok": False,
                "outcome": "failed",
                "error": "GitHub repository creation workspace mismatch",
            }
        if parameters.get("decision_id") != intent.decision_id:
            return {
                "ok": False,
                "outcome": "failed",
                "error": "GitHub repository creation decision binding mismatch",
            }
        if parameters.get("confirm") is not True:
            return {
                "ok": False,
                "outcome": "failed",
                "error": "explicit repository creation confirmation required",
            }
        try:
            receipt = await asyncio.to_thread(
                github_adapter.create_repository,
                str(parameters["name"]),
                owner=parameters.get("owner"),
                owner_type=str(parameters.get("owner_type") or "user"),
                private=parameters.get("private", True),
                description=str(parameters.get("description") or ""),
                confirm=True,
            )
        except Exception as exc:
            # The adapter can fail after the provider has accepted the request.
            # Keep the external action uncertain rather than invite a blind retry.
            return {
                "ok": False,
                "outcome": "uncertain",
                "status": "uncertain",
                "error": type(exc).__name__,
                "reconciliation_required": True,
            }

        if not isinstance(receipt, dict):
            return {
                "ok": False,
                "outcome": "uncertain",
                "status": "uncertain",
                "error": "invalid GitHub repository creation receipt",
                "reconciliation_required": True,
            }
        provider_status = str(receipt.get("status") or "").strip().lower()
        metadata = receipt.get("metadata") if isinstance(receipt.get("metadata"), dict) else {}
        if provider_status == "succeeded" and receipt.get("object_id"):
            return {
                "ok": True,
                "outcome": "succeeded",
                "status": "succeeded",
                "provider_object_id": str(receipt["object_id"]),
                "request_id": receipt.get("request_id"),
                "repository": metadata,
            }
        if provider_status == "uncertain":
            return {
                "ok": False,
                "outcome": "uncertain",
                "status": "uncertain",
                "request_id": receipt.get("request_id"),
                "repository": metadata,
                "reconciliation_required": True,
            }
        return {
            "ok": False,
            "outcome": "failed",
            "status": "failed",
            "request_id": receipt.get("request_id"),
            "error": str(receipt.get("error") or "GitHub repository creation failed"),
        }

    kernel.register(
        ActionContract(
            action_type=GITHUB_REPOSITORY_CREATE_ACTION,
            risk_level="high",
            required_parameters=("name", "private", "decision_id", "confirm"),
            irreversible=True,
            requires_approval=True,
            inline_with_decision=True,
            autonomous_retryable=False,
            decision_action=GITHUB_REPOSITORY_CREATE_DECISION,
            handler=execute,
        )
    )
    return GITHUB_REPOSITORY_CREATE_ACTION
