"""Closed, request-owned coding failures must survive provider cleanup safely."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from copilot.session_events import SessionErrorData, UserMessageData
from pydantic import ValidationError

import sage.coding_contracts as coding
from sage.providers.base import CodingProviderError
from tests.helpers.coding_fake import make_proposal
from tests.helpers.copilot_fake import FakeSdk
from tests.unit.test_provider_contract import backend


def code_request(identifier: str = "request-1") -> coding.CodeModelRequest:
    return coding.CodeModelRequest(
        job_id="job-1",
        revision=1,
        account_generation=0,
        user_text="PRIVATE_PROMPT",
        backend="copilot",
        disclosure_hash="a" * 64,
        request_id=identifier,
        deadline=datetime.now(UTC) + timedelta(seconds=120),
        mode="create_focus_project",
        files=(),
    )


def test_failure_contract_is_closed_and_optional_fields_are_omitted() -> None:
    failure = coding.CodeFailure(code="runtime_error", stage="runtime_start", category="io_error")
    assert failure.model_dump() == {
        "code": "runtime_error",
        "stage": "runtime_start",
        "category": "io_error",
    }
    with pytest.raises(ValidationError):
        failure.code = "PRIVATE_EXCEPTION"  # type: ignore[assignment]
    for changed in (
        {"code": "PRIVATE_EXCEPTION"},
        {"stage": "PRIVATE_PATH"},
        {"category": "PRIVATE_TOKEN"},
        {"message": "PRIVATE_EXCEPTION"},
        {"http_status": True},
        {"http_status": 99},
        {"http_status": 600},
        {"http_status": "403"},
    ):
        with pytest.raises(ValidationError):
            coding.CodeFailure.model_validate({**failure.model_dump(), **changed})
    with_status = coding.CodeFailure.model_validate({**failure.model_dump(), "http_status": 403})
    assert with_status.http_status == 403


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("auth", {"code": "auth_required", "stage": "response_wait", "category": "io_error"}),
        (
            "quota",
            {"code": "quota_exhausted", "stage": "response_wait", "category": "unexpected_error"},
        ),
        ("io", {"code": "runtime_error", "stage": "response_wait", "category": "io_error"}),
        (
            "malformed",
            {"code": "malformed_output", "stage": "response_decode", "category": "contract_error"},
        ),
        ("cleanup", {"code": "session_cleanup_failed", "stage": "cleanup", "category": "io_error"}),
    ],
)
def test_coding_error_retains_fault_and_stage_without_private_exception_text(
    tmp_path: Path, kind: str, expected: dict[str, str]
) -> None:
    async def run() -> None:
        sdk = FakeSdk()
        provider = backend(tmp_path, sdk, coding=True)
        if kind == "auth":
            sdk.error = PermissionError("PRIVATE_EXCEPTION")
        elif kind == "quota":
            sdk.error = RuntimeError("429 quota PRIVATE_EXCEPTION")
        elif kind == "io":
            sdk.error = OSError("PRIVATE_EXCEPTION")
        elif kind == "cleanup":
            sdk.stop_error = True
            proposal = make_proposal()
            sdk.output = json.dumps(
                {"explanation": proposal["explanation"], "files": proposal["files"]}
            )
        try:
            with pytest.raises(ValueError) as captured:
                await provider.propose_code(code_request())
            error = captured.value
            failure = getattr(error, "failure", None)
            assert failure is not None, "The provider must preserve its request failure"
            assert failure.model_dump() == expected
            assert "PRIVATE_" not in str(error) + failure.model_dump_json()
            assert sdk.stopped == 1
            assert not list((tmp_path / "sessions").iterdir())
        finally:
            await provider.aclose()

    asyncio.run(run())


def test_cleanup_failure_keeps_primary_failure_and_still_prevents_reuse(tmp_path: Path) -> None:
    async def run() -> None:
        sdk = FakeSdk()
        sdk.error = OSError("PRIVATE_EXCEPTION")
        sdk.stop_error = True
        provider = backend(tmp_path, sdk, coding=True)
        try:
            with pytest.raises(ValueError) as captured:
                await provider.propose_code(code_request())
            failure = getattr(captured.value, "failure", None)
            assert failure is not None
            assert failure.model_dump() == {
                "code": "runtime_error",
                "stage": "response_wait",
                "category": "io_error",
                "cleanup_failed": True,
            }
            assert provider.readiness().explanation == "session_cleanup_failed"
            with pytest.raises(ValueError) as again:
                await provider.propose_code(code_request("request-2"))
            assert again.value.failure.code == "session_cleanup_failed"  # type: ignore[attr-defined]
            assert sdk.created == 1
        finally:
            await provider.aclose()

    asyncio.run(run())


def test_output_overflow_keeps_cleanup_failure_sticky(tmp_path: Path) -> None:
    async def run() -> None:
        sdk = FakeSdk()
        sdk.deltas = ["x" * 400001, "x" * 400001]
        sdk.stop_error = True
        provider = backend(tmp_path, sdk, coding=True)
        try:
            with pytest.raises(ValueError) as captured:
                await provider.propose_code(code_request())
            failure = getattr(captured.value, "failure", None)
            assert failure is not None
            assert failure.model_dump() == {
                "code": "malformed_output",
                "stage": "response_decode",
                "category": "contract_error",
                "cleanup_failed": True,
            }
            assert provider.readiness().explanation == "session_cleanup_failed"
        finally:
            await provider.aclose()

    asyncio.run(run())


def test_failure_is_owned_by_request_even_when_readiness_changes_during_cleanup(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        sdk = FakeSdk()
        sdk.error = OSError("PRIVATE_EXCEPTION")
        stopping, release = asyncio.Event(), asyncio.Event()
        provider = backend(tmp_path, sdk, coding=True)
        original_stop = sdk.stop

        async def delayed_stop() -> None:
            stopping.set()
            await release.wait()
            await original_stop()

        sdk.stop = delayed_stop  # type: ignore[method-assign]
        first = asyncio.create_task(provider.propose_code(code_request()))
        try:
            await stopping.wait()
            provider._token_source = None
            with pytest.raises(ValueError):
                await provider.propose_code(code_request("request-2"))
            assert provider.readiness().explanation == "protected_auth_required"
            release.set()
            with pytest.raises(ValueError) as captured:
                await first
            failure = getattr(captured.value, "failure", None)
            assert failure is not None, "A later readiness result must not replace this failure"
            assert failure.model_dump() == {
                "code": "runtime_error",
                "stage": "response_wait",
                "category": "io_error",
            }
        finally:
            release.set()
            await asyncio.gather(first, return_exceptions=True)
            await provider.aclose()

    asyncio.run(run())


def test_job_view_serializes_failure_only_when_present() -> None:
    fixture = Path(__file__).parents[1] / "fixtures/coding-contracts.json"
    corpus = json.loads(fixture.read_text(encoding="utf-8"))
    view = next(
        row["value"] for row in corpus["cases"] if row["kind"] == "job_view" and row["valid"]
    )
    legacy = coding.CodeJobView.model_validate(view)
    assert "failure" not in legacy.model_dump()
    failure = {"code": "auth_required", "stage": "token_source", "category": "unknown"}
    accepted = coding.CodeJobView.model_validate(
        {**view, "state": "failed", "diagnostic": "provider_error", "failure": failure}
    )
    assert accepted.model_dump()["failure"] == failure


def test_typed_error_revalidates_failure_instead_of_carrying_arbitrary_text() -> None:
    failure = coding.CodeFailure(code="unknown", stage="unknown", category="unknown")
    error = CodingProviderError(failure)
    assert error.failure == failure
    forged = failure.model_copy(update={"code": "PRIVATE_EXCEPTION"})
    with pytest.raises(ValidationError):
        CodingProviderError(forged)


def test_coding_schema_sends_portable_shape_but_still_bounds_results(tmp_path: Path) -> None:
    schemas: list[dict[str, object]] = []

    class SchemaSdk(FakeSdk):
        async def send(self, prompt: str, **kwargs: Any) -> Any:
            schemas.append(kwargs["response_schema"])
            return await super().send(prompt, **kwargs)

    async def run() -> None:
        sdk = SchemaSdk()
        proposal = make_proposal()
        sdk.output = json.dumps({"explanation": "x" * 2001, "files": proposal["files"]})
        provider = backend(tmp_path, sdk, coding=True)
        try:
            with pytest.raises(CodingProviderError) as captured:
                await provider.propose_code(code_request())
            assert captured.value.failure.code == "malformed_output"
            assert captured.value.failure.stage == "response_decode"
            [schema] = schemas
            assert schema["additionalProperties"] is False
            assert schema["required"] == ["explanation", "files"]
            assert "maxLength" not in json.dumps(schema)
            assert "maxItems" not in json.dumps(schema)
        finally:
            await provider.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "agent", "same_error", "after", "oversized", "expected_status", "expected_code"),
    [
        (400, None, True, "other-turn", False, 400, "runtime_error"),
        (400, None, True, "this-turn", False, 400, "runtime_error"),
        (403, None, True, None, False, 403, "auth_required"),
        (429, None, True, None, False, 429, "quota_exhausted"),
        (True, None, True, None, False, None, "runtime_error"),
        (400, "child-agent", True, None, False, None, "runtime_error"),
        (400, None, False, None, False, None, "runtime_error"),
        (400, None, True, None, True, None, "runtime_error"),
    ],
)
def test_response_wait_keeps_only_the_matching_root_http_status(
    tmp_path: Path,
    status: int,
    agent: str | None,
    same_error: bool,
    after: str | None,
    oversized: bool,
    expected_status: int | None,
    expected_code: str,
) -> None:
    async def run() -> None:
        message = "synthetic-private-marker" + ("x" * 4096 if oversized else "")

        class SessionErrorSdk(FakeSdk):
            async def send(self, prompt: str, **kwargs: Any) -> Any:
                self.error = RuntimeError("Session error: " + (message if same_error else "other"))
                event = SimpleNamespace(
                    type="session.error",
                    agent_id=agent,
                    data=SessionErrorData(
                        error_type="synthetic",
                        message=message,
                        status_code=status,
                        originating_message_id="this-turn",
                        url="https://example.invalid/synthetic-private-marker",
                    ),
                )
                for handler in self.handlers:
                    handler(
                        SimpleNamespace(
                            type="user.message",
                            data=UserMessageData(content=prompt, message_id="this-turn"),
                        )
                    )
                    handler(event)
                    if after:
                        handler(
                            SimpleNamespace(
                                type="session.error",
                                data=SessionErrorData(
                                    error_type="synthetic",
                                    message=message,
                                    status_code=429,
                                    originating_message_id=after,
                                ),
                            )
                        )
                return await super().send(prompt, **kwargs)

        provider = backend(tmp_path, SessionErrorSdk(), coding=True)
        try:
            with pytest.raises(CodingProviderError) as captured:
                await provider.propose_code(code_request())
            failure = captured.value.failure
            assert failure.stage == "response_wait"
            assert failure.http_status == expected_status
            assert failure.code == expected_code
            assert message not in failure.model_dump_json()
        finally:
            await provider.aclose()

    asyncio.run(run())
