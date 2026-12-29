"""Reads the small forms the reader's pages post: sign-in and preferences.

How it fits: `reader.auth` (the sign-in form) and `reader.pages` (the preferences form) call
`read_form`; nothing else in the service accepts a form.

Design pointer: docs/ROADMAP.md "The reader".

Non-obvious constraints:

* **Parsed with the standard library, not `python-multipart`.** That package is installed only
  because the MCP SDK brings it; the reader's forms are a few short url-encoded fields, and
  reading them here keeps the size limit and the failure modes in one visible place.
* **Bounded before it is read.** A declared length over the limit is refused without reading the
  body, and a body that turns out longer than declared is cut off at the limit.
* **Bounded in time too.** A body that has not arrived within the timeout, or a client that goes
  away before it has, is a `FormError` like any other: the sign-in form needs no key, so a stalled
  post must not be held open for ever, and a closed tab must not log a crash.
* **A `FormError` never carries what was posted**: the sign-in form holds a key.
"""

from __future__ import annotations

import asyncio
from typing import Final
from urllib.parse import parse_qs

from starlette.requests import ClientDisconnect, Request

#: The most bytes a reader form may hold. A client key is 64 characters and a `next` path is a
#: reader URL, so 4 KiB is generous.
MAX_FORM_BYTES: Final = 4096

#: The longest a form's body may take to arrive: 4 KiB on a LAN is one packet or three, so ten
#: seconds only ever ends a client that has stopped sending.
FORM_TIMEOUT_SECONDS: Final = 10.0

#: The most fields a reader form may hold; the largest (preferences) has fewer than ten.
_MAX_FIELDS: Final = 16

_FORM_TYPE: Final = "application/x-www-form-urlencoded"


class FormError(ValueError):
    """A posted form could not be read; the message is a short fixed reason, never the content."""


async def read_form(
    request: Request,
    *,
    max_bytes: int = MAX_FORM_BYTES,
    timeout: float = FORM_TIMEOUT_SECONDS,
) -> dict[str, str]:
    """Read a url-encoded form body into a dict of its fields.

    Args:
        request: The POST request. Its body is consumed.
        max_bytes: The most bytes the body may hold.
        timeout: Seconds the whole body may take to arrive.

    Returns:
        Field name to value. A field sent more than once keeps its first value; a blank field is
        an empty string.

    Raises:
        FormError: The content type is not a url-encoded form, the body is over `max_bytes`, the
            client went away or took longer than `timeout`, or the body is not UTF-8 or has too
            many fields.
    """
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != _FORM_TYPE:
        msg = "not a url-encoded form"
        raise FormError(msg)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > max_bytes:
        msg = "form too large"
        raise FormError(msg)
    body = bytearray()
    try:
        async with asyncio.timeout(timeout):
            async for piece in request.stream():
                body += piece
                if len(body) > max_bytes:
                    msg = "form too large"
                    raise FormError(msg)
    except TimeoutError:
        msg = "form took too long"
        raise FormError(msg) from None
    except ClientDisconnect:
        msg = "form was cut off"
        raise FormError(msg) from None
    try:
        fields = parse_qs(
            body.decode("utf-8"),
            keep_blank_values=True,
            max_num_fields=_MAX_FIELDS,
        )
    except UnicodeDecodeError:
        msg = "form is not UTF-8"
        raise FormError(msg) from None
    except ValueError:
        # parse_qs raises ValueError for too many fields; its message is a count, but the fixed
        # reason keeps every FormError free of anything derived from the body.
        msg = "form has too many fields"
        raise FormError(msg) from None
    return {name: values[0] for name, values in fields.items()}
