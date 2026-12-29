"""Qualifies the reader's form reading: fields, limits and refusals.

Failure paths named here: a wrong content type, a declared length over the limit (refused before
the body is read), a body longer than it declared, a client that goes away or stops sending
mid-body, bytes that are not UTF-8 and too many fields; and no `FormError` repeats what was posted.
See docs/ROADMAP.md "The reader".
"""

from __future__ import annotations

import asyncio

import pytest
from starlette.requests import Request

from wiki_mirror.reader.forms import MAX_FORM_BYTES, FormError, read_form

pytestmark = pytest.mark.unit

_FORM = "application/x-www-form-urlencoded"


def _request(
    body: bytes,
    *,
    content_type: str = _FORM,
    declared: int | None = None,
    pieces: int = 1,
) -> tuple[Request, list[int]]:
    """A POST request over `body`, and a list that records each time a body piece is read."""
    headers = [
        (b"content-type", content_type.encode()),
        (b"content-length", str(len(body) if declared is None else declared).encode()),
    ]
    step = max(1, len(body) // pieces)
    chunks = [body[start : start + step] for start in range(0, len(body), step)] or [b""]
    reads: list[int] = []

    async def receive() -> dict[str, object]:
        reads.append(1)
        chunk = chunks.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

    scope = {"type": "http", "method": "POST", "path": "/reader/sign-in", "headers": headers}
    return Request(scope, receive), reads


def _interrupted_request(*messages: dict[str, object]) -> Request:
    """A POST request that gets `messages` and then nothing more, ever."""
    waiting = list(messages)
    never = asyncio.Event()

    async def receive() -> dict[str, object]:
        if not waiting:
            await never.wait()
        return waiting.pop(0)

    headers = [(b"content-type", _FORM.encode())]
    scope = {"type": "http", "method": "POST", "path": "/reader/sign-in", "headers": headers}
    return Request(scope, receive)


#: A first piece of a body that says there is more to come.
_FIRST_PIECE: dict[str, object] = {
    "type": "http.request",
    "body": b"key=s3cret-key-material",
    "more_body": True,
}


@pytest.mark.asyncio
async def test_read_form_client_that_goes_away_mid_body_is_refused_without_its_content() -> None:
    request = _interrupted_request(_FIRST_PIECE, {"type": "http.disconnect"})
    with pytest.raises(FormError, match="form was cut off") as caught:
        await read_form(request)
    assert "s3cret" not in str(caught.value)
    assert caught.value.__suppress_context__


@pytest.mark.asyncio
async def test_read_form_body_that_stalls_is_refused_without_its_content() -> None:
    # A timeout of zero expires at the first wait, so no real time passes.
    request = _interrupted_request(_FIRST_PIECE)
    with pytest.raises(FormError, match="form took too long") as caught:
        await read_form(request, timeout=0)
    assert "s3cret" not in str(caught.value)
    assert caught.value.__suppress_context__


@pytest.mark.asyncio
async def test_read_form_returns_the_fields_decoded() -> None:
    request, _ = _request(b"key=abc%2Fdef&next=%2Freader%2Fwiki%2FCaf%C3%A9&blank=")
    assert await read_form(request) == {"key": "abc/def", "next": "/reader/wiki/Café", "blank": ""}


@pytest.mark.asyncio
async def test_read_form_repeated_field_keeps_its_first_value() -> None:
    request, _ = _request(b"mode=hybrid&mode=lexical")
    assert await read_form(request) == {"mode": "hybrid"}


@pytest.mark.asyncio
async def test_read_form_content_type_with_a_charset_is_accepted() -> None:
    request, _ = _request(b"a=1", content_type=f"{_FORM}; charset=UTF-8")
    assert await read_form(request) == {"a": "1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["application/json", "multipart/form-data", ""])
async def test_read_form_other_content_type_is_refused(content_type: str) -> None:
    request, _ = _request(b"a=1", content_type=content_type)
    with pytest.raises(FormError, match="not a url-encoded form"):
        await read_form(request)


@pytest.mark.asyncio
async def test_read_form_declared_length_over_the_limit_is_refused_without_reading() -> None:
    request, reads = _request(b"a=1", declared=MAX_FORM_BYTES + 1)
    with pytest.raises(FormError, match="form too large"):
        await read_form(request)
    assert reads == []


@pytest.mark.asyncio
async def test_read_form_body_longer_than_declared_is_cut_off_at_the_limit() -> None:
    request, reads = _request(b"a=" + b"x" * 400, declared=10, pieces=8)
    with pytest.raises(FormError, match="form too large"):
        await read_form(request, max_bytes=100)
    assert len(reads) < 8


@pytest.mark.asyncio
async def test_read_form_body_exactly_at_the_limit_is_read() -> None:
    body = b"a=" + b"x" * 98
    request, _ = _request(body)
    assert await read_form(request, max_bytes=100) == {"a": "x" * 98}


@pytest.mark.asyncio
async def test_read_form_bytes_that_are_not_utf8_are_refused() -> None:
    request, _ = _request(b"key=\xff\xfe")
    with pytest.raises(FormError, match="not UTF-8"):
        await read_form(request)


@pytest.mark.asyncio
async def test_read_form_too_many_fields_is_refused() -> None:
    request, _ = _request("&".join(f"f{n}=1" for n in range(40)).encode())
    with pytest.raises(FormError, match="too many fields"):
        await read_form(request)


@pytest.mark.asyncio
async def test_read_form_error_never_repeats_what_was_posted() -> None:
    secret = "s3cret-key-material"
    request, _ = _request(f"key={secret}".encode(), content_type="text/plain")
    with pytest.raises(FormError) as caught:
        await read_form(request)
    assert secret not in str(caught.value)
