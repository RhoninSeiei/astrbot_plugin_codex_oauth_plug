# SPDX-FileCopyrightText: 2022-2099 Soulter
# SPDX-License-Identifier: AGPL-3.0-only

"""Bounded JSON Server-Sent Events parser adapted from AstrBot's OAuth SSE."""

import json
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from typing import Any

DEFAULT_MAX_EVENT_BYTES = 4 * 1024 * 1024
MAX_ERROR_BYTES = 1024 * 1024
_LINE_END = re.compile(rb"\r\n|\r|\n")


async def read_error_text(response) -> str:
    """Keep the HTTP status even if an oversized diagnostic body is discarded."""
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > MAX_ERROR_BYTES:
            return ""
        body.extend(chunk)
    return body.decode("utf-8", errors="replace")


async def bounded_lines(
    chunks: AsyncIterator[bytes], *, max_line_bytes: int, max_total_bytes: int
) -> AsyncIterator[str]:
    """Split CR, LF and CRLF before decoding, bounding even an unfinished line."""
    pending = bytearray()
    total = 0
    after_cr = False
    async for chunk in chunks:
        if not chunk:
            continue
        start = int(after_cr and chunk.startswith(b"\n"))
        total += start
        after_cr = chunk.endswith(b"\r")
        for match in _LINE_END.finditer(chunk, start):
            total += match.end() - start
            if total > max_total_bytes or len(pending) + match.start() - start > max_line_bytes:
                raise ValueError("Codex response exceeds size limit")
            pending.extend(chunk[start:match.start()])
            line = pending.decode("utf-8", errors="replace")
            pending.clear()
            start = match.end()
            yield line
            del line
        total += len(chunk) - start
        if total > max_total_bytes or len(pending) + len(chunk) - start > max_line_bytes:
            raise ValueError("Codex response exceeds size limit")
        pending.extend(chunk[start:])
    if pending:
        yield pending.decode("utf-8", errors="replace")


async def iter_response_events(
    chunks: AsyncIterator[bytes], *, max_event_bytes: int, max_total_bytes: int
) -> AsyncIterator[dict[str, Any]]:
    """Accept a plain JSON response or an SSE stream without retaining its wire log."""
    stream = bounded_lines(
        chunks, max_line_bytes=max_event_bytes + 9, max_total_bytes=max_total_bytes
    )
    async with aclosing(stream) as lines:
        async for first in lines:
            first = first.removeprefix("\ufeff")
            if first.strip():
                break
        else:
            return
        if first.lstrip().startswith("{"):
            # A JSON document may be pretty-printed or sent without Content-Type.
            body = bytearray(first, "utf-8")
            del first
            async for line in lines:
                body.extend(b"\n")
                body.extend(line.encode("utf-8"))
            value = json.loads(body)
            del body
            if not isinstance(value, dict):
                raise ValueError("Expected a JSON object")
            if not str(value.get("type", "")).startswith("response.") and value.get("type") != "error":
                value = {"type": "response.completed", "response": value}
            yield value
            return

        async def prefixed_lines():
            nonlocal first
            yield first
            del first
            async for line in lines:
                yield line

        events = iter_json_sse_events(prefixed_lines(), max_event_bytes=max_event_bytes)
        async with aclosing(events):
            async for event in events:
                yield event
                del event


def iter_json_sse_text(text: str, *, max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES) -> Iterator[dict[str, Any]]:
    """Decode a buffered SSE response with the same framing as a live stream."""
    if max_event_bytes <= 0:
        raise ValueError("SSE 事件大小上限必须大于零。")
    data_lines: list[str] = []
    data_bytes = 0
    for line in [*re.split(r"\r\n|\r|\n", text.removeprefix("\ufeff")), ""]:
        if line == "":
            if not data_lines:
                continue
            payload = "\n".join(data_lines)
            data_lines = []
            data_bytes = 0
            if not payload.strip():
                continue
            if payload.strip() == "[DONE]":
                return
            try:
                event = json.loads(payload)
            except (json.JSONDecodeError, UnicodeError):
                raise ValueError("OpenAI OAuth SSE 事件包含无效 JSON。") from None
            if not isinstance(event, dict):
                raise ValueError("OpenAI OAuth SSE 事件必须是 JSON 对象。")
            yield event
            continue
        field, separator, value = line.partition(":")
        if field != "data":
            continue
        value = value.removeprefix(" ") if separator else ""
        data_bytes += len(value.encode("utf-8")) + bool(data_lines)
        if data_bytes > max_event_bytes:
            raise ValueError("OpenAI OAuth SSE 事件超过大小上限。")
        data_lines.append(value)


async def iter_json_sse_events(
    lines: AsyncIterator[str],
    *,
    max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES,
) -> AsyncIterator[dict[str, Any]]:
    """Yield JSON objects from an asynchronous stream of SSE lines.

    Args:
        lines: SSE lines with or without trailing newline characters.
        max_event_bytes: Maximum UTF-8 byte size of one joined ``data`` event.

    Yields:
        Each decoded JSON object, in stream order.

    Raises:
        ValueError: If the size limit is invalid, an event is too large, or an
            event does not contain a valid JSON object.
    """
    if max_event_bytes <= 0:
        raise ValueError("SSE 事件大小上限必须大于零。")

    iterator = lines.__aiter__()
    # Bound multiline framing overhead even for millions of empty data fields.
    data = bytearray()
    has_data = False
    first_line = True

    while True:
        try:
            line = await anext(iterator)
            reached_eof = False
        except StopAsyncIteration:
            line = ""
            reached_eof = True

        if first_line:
            line = line.removeprefix("\ufeff")
            first_line = False
        line = line.removesuffix("\n").removesuffix("\r")

        if line == "":
            if has_data:
                payload = data.decode("utf-8")
                data.clear()
                has_data = False

                if not payload.strip():
                    if reached_eof:
                        return
                    continue
                if payload.strip() == "[DONE]":
                    return

                try:
                    event = json.loads(payload)
                except (json.JSONDecodeError, UnicodeError):
                    raise ValueError("OpenAI OAuth SSE 事件包含无效 JSON。") from None
                if not isinstance(event, dict):
                    raise ValueError("OpenAI OAuth SSE 事件必须是 JSON 对象。")
                del payload
                yield event
                del event

            if reached_eof:
                return
            continue

        if line.startswith(":"):
            continue

        field, separator, value = line.partition(":")
        if not separator:
            value = ""
        elif value.startswith(" "):
            value = value[1:]
        if field != "data":
            continue

        encoded = value.encode("utf-8")
        if len(data) + int(has_data) + len(encoded) > max_event_bytes:
            raise ValueError("OpenAI OAuth SSE 事件超过大小上限。")
        if has_data:
            data.append(10)
        data.extend(encoded)
        has_data = True
        del encoded, value, line
