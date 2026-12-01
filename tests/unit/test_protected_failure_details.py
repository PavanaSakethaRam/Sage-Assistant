"""Acquisition diagnostics classify only fixed outcomes, never credential content."""

import asyncio
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sage.providers import protected_auth as auth
from sage.providers.base import CodingProviderError


class Writer:
    def __init__(self) -> None:
        self.closed = False

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        (
            "missing",
            {
                "code": "credential_unavailable",
                "stage": "protected_store_read",
                "category": "unknown",
            },
        ),
        (
            "malformed_token",
            {
                "code": "credential_unavailable",
                "stage": "protected_store_read",
                "category": "contract_error",
            },
        ),
        (
            "helper_timeout",
            {"code": "timeout", "stage": "protected_store_read", "category": "io_error"},
        ),
        ("tls", {"code": "tls_error", "stage": "identity_connect", "category": "io_error"}),
        ("io", {"code": "runtime_error", "stage": "identity_connect", "category": "io_error"}),
        ("timeout", {"code": "timeout", "stage": "identity_connect", "category": "io_error"}),
        (
            "http401",
            {
                "code": "identity_rejected",
                "stage": "identity_response",
                "category": "contract_error",
                "http_status": 401,
            },
        ),
        (
            "http403",
            {
                "code": "identity_rejected",
                "stage": "identity_response",
                "category": "contract_error",
                "http_status": 403,
            },
        ),
        (
            "http429",
            {
                "code": "identity_rejected",
                "stage": "identity_response",
                "category": "contract_error",
                "http_status": 429,
            },
        ),
        (
            "bad_status",
            {
                "code": "identity_invalid",
                "stage": "identity_response",
                "category": "contract_error",
            },
        ),
        (
            "bad_json",
            {
                "code": "identity_invalid",
                "stage": "identity_validate",
                "category": "contract_error",
            },
        ),
        (
            "mismatch",
            {
                "code": "identity_mismatch",
                "stage": "identity_validate",
                "category": "contract_error",
            },
        ),
    ],
)
def test_typed_acquisition_distinguishes_failure_without_leaking_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    expected: dict[str, Any],
) -> None:
    source = auth.ProtectedSource(tmp_path / "unexecuted-gh", tmp_path / "owned", "synthetic-user")
    writer = Writer()

    async def helper(*_: Any) -> bytes | None:
        if case == "missing":
            return None
        if case == "helper_timeout":
            raise TimeoutError("PRIVATE_EXCEPTION")
        return b"gho_\xff" if case == "malformed_token" else b"gho_synthetic"

    async def connection(*_: Any, **__: Any) -> tuple[asyncio.StreamReader, Writer]:
        if case == "tls":
            raise ssl.SSLCertVerificationError("PRIVATE_EXCEPTION")
        if case == "io":
            raise OSError("PRIVATE_EXCEPTION")
        if case == "timeout":
            raise TimeoutError("PRIVATE_EXCEPTION")
        status = case.removeprefix("http") if case.startswith("http") else "200"
        if case == "bad_status":
            status = "PRIVATE_STATUS"
        body = b"PRIVATE_BAD_JSON" if case == "bad_json" else b'{"login":"different-user","id":1}'
        reader = asyncio.StreamReader()
        reader.feed_data(
            (
                f"HTTP/1.1 {status} {'OK' if status == '200' else 'Rejected'}\r\n"
                f"Content-Length: {len(body)}\r\n\r\n"
            ).encode()
            + body
        )
        reader.feed_eof()
        return reader, writer

    monkeypatch.setattr(auth, "run_helper", helper)
    monkeypatch.setattr(asyncio, "open_connection", connection)
    with pytest.raises(CodingProviderError) as captured:
        asyncio.run(source.acquire("request", datetime.now(UTC) + timedelta(seconds=3)))
    failure = captured.value.failure
    assert failure.model_dump() == expected
    assert "PRIVATE_" not in str(captured.value) + failure.model_dump_json()
    assert asyncio.run(source("request", datetime.now(UTC) + timedelta(seconds=3))) is None
    observed = capsys.readouterr()
    assert observed.out == "" and observed.err == ""
    if case not in {"missing", "malformed_token", "helper_timeout", "tls", "io", "timeout"}:
        assert writer.closed


def test_typed_acquisition_keeps_cancellation_and_success_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = auth.ProtectedSource(tmp_path / "unexecuted-gh", tmp_path / "owned", "synthetic-user")

    async def helper(*_: Any) -> bytes:
        return b"gho_synthetic"

    async def identity(*_: Any) -> bool:
        return True

    monkeypatch.setattr(auth, "run_helper", helper)
    monkeypatch.setattr(auth.ProtectedSource, "_identity", identity)
    assert (
        asyncio.run(source.acquire("request", datetime.now(UTC) + timedelta(seconds=3)))
        == "gho_synthetic"
    )

    async def cancel(*_: Any) -> bytes:
        raise asyncio.CancelledError

    monkeypatch.setattr(auth, "run_helper", cancel)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(source.acquire("request", datetime.now(UTC) + timedelta(seconds=3)))
