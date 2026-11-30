"""Coding failures remain useful, source-free facts after their owner is gone."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sage.coding_contracts import CodeFailure, CodeModelRequest, CodeProposal
from sage.contracts import ProviderReadiness
from sage.providers.base import CodingProviderError
from sage.service import CoreService
from sage.storage import StorageError, Store
from tests.helpers.coding_fake import DeferredCodingBackend, make_proposal
from tests.integration.test_coding_provider import capture, enabled_core


def test_unknown_provider_exception_is_not_replaced_by_readiness_or_private_text(
    tmp_path: Path,
) -> None:
    class ChangedReadiness(DeferredCodingBackend):
        faulted = False

        def coding_readiness(self) -> ProviderReadiness:
            return ProviderReadiness(
                provider="copilot",
                status="error" if self.faulted else "not_configured",
                evidence=(),
                explanation="auth_required"
                if self.faulted
                else "explicit_connection_check_required",
            )

    async def run() -> None:
        backend = ChangedReadiness()
        backend.error = RuntimeError("PRIVATE_EXCEPTION bearer gho_PRIVATE")
        core = enabled_core(tmp_path, backend)
        try:
            await core.coding.start(capture(core))
            work = core.coding._work
            assert work is not None
            backend.faulted = True
            backend.release.set()
            await work
            view = core.coding.get("job-1")
            assert view.state == "failed"
            assert view.diagnostic == "provider_error"
            assert view.model_dump().get("failure") == {
                "code": "unknown",
                "stage": "unknown",
                "category": "unknown",
            }
            assert "PRIVATE_" not in view.model_dump_json()
            with core.store.transaction() as db:
                persisted = db.execute(
                    "SELECT view_json FROM coding_jobs WHERE id='job-1'"
                ).fetchone()[0]
            assert "PRIVATE_" not in persisted
            assert json.loads(persisted)["failure"]["code"] == "unknown"
        finally:
            await core.aclose()

    asyncio.run(run())


def test_typed_failure_remains_in_history_after_disconnect_and_cold_restart(tmp_path: Path) -> None:
    class IdentityRejected(DeferredCodingBackend):
        async def propose_code(self, request: CodeModelRequest) -> CodeProposal:
            raise CodingProviderError(
                CodeFailure(
                    code="identity_rejected",
                    stage="identity_response",
                    category="io_error",
                    http_status=403,
                )
            )

    async def run() -> None:
        core = enabled_core(tmp_path, IdentityRejected())
        expected = {
            "code": "identity_rejected",
            "stage": "identity_response",
            "category": "io_error",
            "http_status": 403,
        }
        try:
            await core.coding.start(capture(core))
            work = core.coding._work
            assert work is not None
            await work
            assert core.coding.list().items[0].model_dump().get("failure") == expected
            await core.select_account(
                {
                    "version": 1,
                    "kind": "host_copilot_selection",
                    "id": "disconnect",
                    "boot_id": "d" * 32,
                    "generation": 1,
                    "account": None,
                }
            )
            core.coding.cancel("job-1")
            assert core.coding.list().items[0].model_dump().get("failure") == expected
        finally:
            await core.aclose()
        restarted = CoreService(Store.open(tmp_path / "core.sqlite"))
        try:
            history = restarted.coding.list().items[0]
            assert history.state == "failed"
            assert history.model_dump().get("failure") == expected
            assert "PRIVATE_" not in history.model_dump_json()
        finally:
            await restarted.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("days_late", [0, 31], ids=["expiry", "retention"])
def test_late_failure_preserves_expiry_and_retention(tmp_path: Path, days_late: int) -> None:
    async def run() -> None:
        now = datetime(2035, 1, 2, tzinfo=UTC)

        class ExpiringFailure(DeferredCodingBackend):
            async def propose_code(self, request: CodeModelRequest) -> CodeProposal:
                nonlocal now
                now = request.deadline + timedelta(days=days_late)
                raise CodingProviderError(
                    CodeFailure(code="quota_exhausted", stage="response_wait", category="unknown")
                )

        core = enabled_core(tmp_path, ExpiringFailure(), lambda: now)
        try:
            await core.coding.start(capture(core))
            work = core.coding._work
            assert work is not None
            await work
            if days_late:
                # Read directly so a second pass cannot hide a rolled-back purge.
                with core.store.transaction() as db:
                    assert db.execute("SELECT count(*) FROM coding_jobs").fetchone()[0] == 0
            else:
                view = core.coding.get("job-1")
                assert view.state == "cancelled"
                assert view.diagnostic == "expired"
                assert view.failure is None
        finally:
            await core.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["cancel", "pair", "account", "expiry", "rollback", "shutdown"])
def test_late_provider_failure_cannot_replace_a_new_owner_outcome(
    tmp_path: Path, change: str
) -> None:
    async def run() -> None:
        now = datetime(2035, 1, 2, tzinfo=UTC)
        backend = DeferredCodingBackend()
        backend.swallow = True
        backend.error = CodingProviderError(
            CodeFailure(code="quota_exhausted", stage="response_wait", category="unknown")
        )
        core = enabled_core(tmp_path, backend, lambda: now)
        cleanup: asyncio.Task[Any] | None = None
        try:
            await core.coding.start(capture(core))
            work = core.coding._work
            assert work is not None
            await backend.entered.wait()
            if change == "cancel":
                core.coding.cancel("job-1")
            elif change == "pair":
                core.coding.revoke_pair("pair-1")
            elif change == "account":
                cleanup = asyncio.create_task(
                    core.select_account(
                        {
                            "version": 1,
                            "kind": "host_copilot_selection",
                            "id": "account",
                            "boot_id": "d" * 32,
                            "generation": 1,
                            "account": None,
                        }
                    )
                )
            elif change == "expiry":
                now += timedelta(seconds=120)
                core.coding.expire()
            elif change == "rollback":
                now -= timedelta(seconds=1)
                core.coding.expire()
            else:
                cleanup = asyncio.create_task(core.coding.aclose())
            await asyncio.sleep(0)
            backend.release.set()
            if cleanup is not None:
                await cleanup
            await work
            view = core.coding.get("job-1")
            assert view.state != "failed"
            assert view.cancel_requested
            assert view.model_dump().get("failure") is None
        finally:
            backend.release.set()
            await core.aclose()

    asyncio.run(run())


def test_invalid_proposal_is_distinguished_from_provider_execution(tmp_path: Path) -> None:
    class InvalidProposal(DeferredCodingBackend):
        async def propose_code(self, request: CodeModelRequest) -> CodeProposal:
            return CodeProposal.model_validate(make_proposal(revision=request.revision + 1))

    async def run() -> None:
        core = enabled_core(tmp_path, InvalidProposal())
        try:
            await core.coding.start(capture(core))
            work = core.coding._work
            assert work is not None
            await work
            view = core.coding.get("job-1")
            assert view.state == "failed"
            assert view.model_dump().get("failure") == {
                "code": "proposal_invalid",
                "stage": "proposal_validation",
                "category": "contract_error",
            }
            assert not view.receipts and not view.hashes
        finally:
            await core.aclose()

    asyncio.run(run())


def test_proposal_write_failure_rolls_back_then_records_storage_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        backend = DeferredCodingBackend()
        core = enabled_core(tmp_path, backend)
        original_save = core.coding._save

        def fail_review_write(db: Any, view: Any, now: datetime) -> None:
            if view.state == "review_required":
                raise StorageError("PRIVATE_STORAGE_PATH")
            original_save(db, view, now)

        monkeypatch.setattr(core.coding, "_save", fail_review_write)
        try:
            await core.coding.start(capture(core))
            work = core.coding._work
            assert work is not None
            backend.release.set()
            await work
            view = core.coding.get("job-1")
            assert view.state == "failed"
            assert view.model_dump().get("failure") == {
                "code": "storage_error",
                "stage": "proposal_storage",
                "category": "io_error",
            }
            assert not view.receipts and not view.hashes
            assert "PRIVATE_" not in view.model_dump_json()
        finally:
            await core.aclose()

    asyncio.run(run())
