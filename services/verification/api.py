"""Narrow internal API for the isolated KDO Verification Engine.

The router is not mounted automatically. The application must inject a
cryptographic workload authenticator, canonical task source, engine and
append-only store during service composition. Missing dependencies fail closed.
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from services.director.evidence_verification import VerificationRecord
from .engine import NativeKdoVerificationEngine, VerificationTask


@dataclass(frozen=True)
class VerificationCaller:
    service_id: str
    workspace_id: str
    scopes: tuple[str, ...]
    principal_type: str = "service"


class WorkloadAuthenticator(Protocol):
    async def authenticate(self, request: Request) -> VerificationCaller: ...


class CanonicalVerificationTaskSource(Protocol):
    async def load_task(
        self, *, workspace_id: str, mission_id: str, task_id: str
    ) -> VerificationTask: ...


class VerificationRequestBody(BaseModel):
    class Config:
        extra = "forbid"
    verification_id: str = Field(..., min_length=1, max_length=160)


def _dependencies(request: Request):
    state = request.app.state
    authenticator = getattr(state, "kdo_verification_authenticator", None)
    task_source = getattr(state, "kdo_verification_task_source", None)
    engine = getattr(state, "kdo_verification_engine", None)
    store = getattr(state, "kdo_verification_record_store", None)
    authority = getattr(state, "kdo_verification_authority", None)
    expected_caller = str(
        getattr(state, "kdo_verification_director_service_id", "") or ""
    ).strip()
    if (
        authenticator is None or task_source is None or engine is None
        or store is None or authority is None or not callable(getattr(authority, "verify_signature", None))
        or not expected_caller
    ):
        raise HTTPException(503, "KDO verification service is not configured")
    return authenticator, task_source, engine, store, authority, expected_caller


async def _verified_caller(
    request: Request, *, workspace_id: str, required_scope: str
) -> VerificationCaller:
    authenticator, _, _, _, _, expected_caller = _dependencies(request)
    try:
        caller = authenticator.authenticate(request)
        if inspect.isawaitable(caller):
            caller = await caller
    except Exception as exc:
        raise HTTPException(401, "Verified internal workload identity is required") from exc
    if not isinstance(caller, VerificationCaller):
        raise HTTPException(401, "Verified internal workload identity is required")
    if (
        caller.principal_type != "service"
        or caller.service_id != expected_caller
        or caller.workspace_id != workspace_id
        or required_scope not in caller.scopes
    ):
        raise HTTPException(403, "Internal workload scope does not permit this verification request")
    return caller


def create_verification_router() -> APIRouter:
    router = APIRouter(prefix="/internal/verification", tags=["internal-verification"])

    @router.post(
        "/workspaces/{workspace_id}/missions/{mission_id}/tasks/{task_id}",
        status_code=201,
    )
    async def verify_task(
        workspace_id: str,
        mission_id: str,
        task_id: str,
        body: VerificationRequestBody,
        request: Request,
    ) -> Mapping[str, Any]:
        _, task_source, engine, store, authority, _ = _dependencies(request)
        await _verified_caller(
            request, workspace_id=workspace_id, required_scope="verification:request"
        )
        try:
            # The verification ID is the durable idempotency key. Return the
            # already-persisted signed record on retry instead of invoking the
            # independent reviewer a second time.
            existing_result = store.get(
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                verification_id=body.verification_id,
            )
            if inspect.isawaitable(existing_result):
                existing_result = await existing_result
            if existing_result is not None:
                if (
                    not isinstance(existing_result, VerificationRecord)
                    or existing_result.workspace_id != workspace_id
                    or existing_result.mission_id != mission_id
                    or existing_result.task_id != task_id
                    or existing_result.verification_id != body.verification_id
                    or existing_result.signer_key_id != existing_result.verifier_id
                    or not existing_result.independent
                    or not existing_result.producer_id
                    or existing_result.producer_id == existing_result.verifier_id
                    or not authority.verify_signature(existing_result)
                ):
                    raise ValueError("persisted_verification_record_untrusted")
                return existing_result.to_dict()

            task = task_source.load_task(
                workspace_id=workspace_id, mission_id=mission_id, task_id=task_id
            )
            if inspect.isawaitable(task):
                task = await task
            if not isinstance(task, VerificationTask):
                raise ValueError("canonical_verification_task_contract_invalid")
            if (
                task.workspace_id != workspace_id
                or task.mission_id != mission_id
                or task.task_id != task_id
            ):
                raise ValueError("canonical_verification_task_scope_mismatch")
            record = await engine.verify_task(
                task=task, verification_id=body.verification_id
            )
            if (
                not isinstance(record, VerificationRecord)
                or record.workspace_id != workspace_id
                or record.mission_id != mission_id
                or record.task_id != task_id
                or not record.signature.startswith("ed25519:")
                or record.signer_key_id != record.verifier_id
                or not record.independent
                or not record.producer_id
                or record.producer_id == record.verifier_id
                or not authority.verify_signature(record)
            ):
                raise ValueError("verification_engine_returned_untrusted_record")
        except ValueError as exc:
            raise HTTPException(422, "Canonical task could not be verified") from exc
        except Exception as exc:
            # Engine and store errors are deliberately sanitized at the boundary.
            raise HTTPException(503, "Independent verification is unavailable") from exc
        return record.to_dict()

    @router.get(
        "/workspaces/{workspace_id}/missions/{mission_id}/tasks/{task_id}/{verification_id}"
    )
    async def get_verification(
        workspace_id: str,
        mission_id: str,
        task_id: str,
        verification_id: str,
        request: Request,
    ) -> Mapping[str, Any]:
        _, _, _, store, authority, _ = _dependencies(request)
        await _verified_caller(
            request, workspace_id=workspace_id, required_scope="verification:read"
        )
        try:
            record_result = store.get(
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                verification_id=verification_id,
            )
            if inspect.isawaitable(record_result):
                record_result = await record_result
            record = record_result
        except Exception as exc:
            raise HTTPException(503, "Verification record store is unavailable") from exc
        if not isinstance(record, VerificationRecord):
            raise HTTPException(404, "Verification record not found")
        if (
            record.workspace_id != workspace_id
            or record.mission_id != mission_id
            or record.task_id != task_id
            or record.verification_id != verification_id
            or record.signer_key_id != record.verifier_id
            or not record.independent
            or not record.producer_id
            or record.producer_id == record.verifier_id
            or not authority.verify_signature(record)
        ):
            raise HTTPException(422, "Persisted verification signature or scope is invalid")
        return record.to_dict()

    return router


__all__ = [
    "CanonicalVerificationTaskSource",
    "VerificationCaller",
    "VerificationRequestBody",
    "WorkloadAuthenticator",
    "create_verification_router",
]
