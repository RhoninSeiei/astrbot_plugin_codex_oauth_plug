import asyncio
import json
import sys
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx

import test_provider as provider_helpers
import test_provider_image_websocket as websocket_helpers
from oauth_plug_openai_codex.openai_oauth_sse import iter_json_sse_events, iter_json_sse_text


def frame(event, pretty=False):
    return "".join("data: " + line + "\n" for line in json.dumps(event, indent=2 if pretty else None).split("\n")) + "\n"


class EventStream(httpx.AsyncByteStream):
    def __init__(self, body, forbid_late_read=False):
        self.body = body
        self.forbid_late_read = forbid_late_read
        self.closed = False

    async def __aiter__(self):
        yield self.body.encode()
        if self.forbid_late_read:
            raise AssertionError("read past terminal event")

    async def aclose(self):
        self.closed = True


class ImageSSEFollowupTests(unittest.IsolatedAsyncioTestCase):
    def provider(self):
        provider = provider_helpers.ProviderImageGenerationTests()._make_provider("unused")
        provider._ensure_fresh_oauth_token = AsyncMock()
        provider._record_provider_stat = AsyncMock()
        return provider

    def install_http(self, provider, response_factory):
        @asynccontextmanager
        async def client(**kwargs):
            async with httpx.AsyncClient(transport=httpx.MockTransport(response_factory)) as instance:
                yield instance
        provider._open_oauth_http_client = client

    async def test_multiline_http_terminal_usage_and_cleanup(self):
        for terminal in ("response.completed", "response.failed", "response.incomplete", "response.error", "error"):
            with self.subTest(terminal=terminal):
                provider = self.provider()
                response = {"status": "completed", "output": [], "usage": {"input_tokens": 7, "output_tokens": 2}}
                if terminal != "response.completed":
                    response["error"] = {"code": "rate_limit_exceeded", "status_code": 429}
                stream = EventStream(frame({"type": terminal, "response": response}, pretty=True), True)
                self.install_http(provider, lambda request: httpx.Response(200, stream=stream))
                if terminal == "response.completed":
                    result = await provider._request_image_backend({})
                    self.assertEqual(result["usage"]["input_tokens"], 7)
                else:
                    with self.assertRaises(Exception) as caught:
                        await provider.generate_image("synthetic")
                    self.assertEqual(caught.exception._astrbot_token_usage.output, 2)
                    self.assertEqual(provider._record_provider_stat.call_args.kwargs["usage"].output, 2)
                self.assertTrue(stream.closed)

    async def test_invalid_event_warns_once_and_does_not_expose_body(self):
        provider = self.provider()
        stream = EventStream('data: {"PRIVATE":\ndata: invalid-PRIVATE\n\n')
        self.install_http(provider, lambda request: httpx.Response(200, stream=stream))
        with patch("oauth_plug_openai_codex.provider.logger.warning") as warning:
            with self.assertRaises(ValueError) as caught:
                await provider._request_image_backend({})
        self.assertNotIn("PRIVATE", str(caught.exception))
        self.assertNotIn("PRIVATE", str(warning.call_args_list))
        warning.assert_called_once()
        self.assertTrue(stream.closed)

    async def test_extraction_failure_keeps_usage_once_for_new_and_old_recorders(self):
        for managed in (False, True):
            with self.subTest(managed=managed):
                provider = self.provider()
                provider._usage_recording_enabled = managed
                provider._request_image_backend = AsyncMock(return_value={
                    "output": [], "usage": {"input_tokens": 7, "output_tokens": 2},
                })
                provider._extract_generated_images = AsyncMock(side_effect=ValueError("invalid image"))
                with self.assertRaises(ValueError):
                    await provider.generate_image("synthetic")
                provider._record_provider_stat.assert_awaited_once()
                recorded = provider._record_provider_stat.call_args.kwargs
                self.assertEqual(recorded["status"], "error")
                self.assertEqual(recorded["usage"].input_other, 7)
                self.assertEqual(recorded["usage"].output, 2)

    async def test_http_error_body_allows_auth_retry_and_plain_json_success(self):
        provider = self.provider()
        provider._refresh_after_auth_failure = AsyncMock(return_value=True)
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(401, text="data: invalid-PRIVATE") if len(calls) == 1 else httpx.Response(200, json={"status": "completed", "output": []})
        self.install_http(provider, handler)
        self.assertEqual((await provider._request_image_backend({}))["status"], "completed")
        self.assertEqual(len(calls), 2)
        provider._refresh_after_auth_failure.assert_awaited_once()

    async def test_heartbeats_done_and_eof_keep_complete_events(self):
        event = {"type": "response.completed", "response": {"status": "completed"}}
        for heartbeat in ("data:\n\n", "data:\ndata:\n\n"):
            transcript = heartbeat + frame(event) + "data: [DONE]\n\n"
            async def lines():
                for line in transcript.splitlines():
                    yield line
            self.assertEqual(list(iter_json_sse_text(transcript)), [event])
            self.assertEqual([item async for item in iter_json_sse_events(lines())], [event])
        self.assertEqual(list(iter_json_sse_text(frame(event).rstrip("\n"))), [event])

    async def test_image_frame_above_text_limit_remains_supported(self):
        provider = self.provider()
        result = "x" * (4 * 1024 * 1024 + 1)
        item = {"id": "image", "type": "image_generation_call", "result": result}
        body = frame({"type": "response.output_item.done", "item": item}) + frame({"type": "response.completed", "response": {"status": "completed", "output": []}})
        stream = EventStream(body)
        self.install_http(provider, lambda request: httpx.Response(200, stream=stream))
        self.assertEqual((await provider._request_image_backend({}))["output"][0]["result"], result)

    async def test_pretty_websocket_json_preserves_image_and_usage(self):
        class PrettySocket(websocket_helpers.Socket):
            async def __anext__(self):
                message = await super().__anext__()
                message.data = json.dumps(json.loads(message.data), indent=2)
                return message
        provider = self.provider()
        socket = PrettySocket(websocket_helpers.image_events())
        session = websocket_helpers.Session(socket)
        with patch.dict(sys.modules, {"aiohttp": websocket_helpers.FakeAiohttp([session])}):
            response = await provider._request_image_backend_websocket({}, timeout=10)
        self.assertEqual(response["usage"], {"input_tokens": 1, "output_tokens": 2})
        self.assertEqual(response["output"][0]["type"], "image_generation_call")
        self.assertTrue(socket.closed and session.closed)

    async def test_websocket_failed_event_preserves_usage_without_raw_error(self):
        provider = self.provider()
        socket = websocket_helpers.Socket([{
            "type": "response.failed", "response": {
                "error": {"code": "rate_limit_exceeded", "message": "PRIVATE"},
                "usage": {"input_tokens": 5, "output_tokens": 2},
            },
        }])
        session = websocket_helpers.Session(socket)
        with patch.dict(sys.modules, {"aiohttp": websocket_helpers.FakeAiohttp([session])}):
            with self.assertRaises(Exception) as caught:
                await provider.generate_image("synthetic", transport="websocket")
        self.assertNotIn("PRIVATE", str(caught.exception))
        self.assertEqual(caught.exception._astrbot_token_usage.output, 2)
        self.assertEqual(provider._record_provider_stat.call_args.kwargs["usage"].output, 2)
        self.assertTrue(socket.closed and session.closed)

    async def test_http_event_limit_and_missing_terminal_do_not_return_partial_results(self):
        from oauth_plug_openai_codex import provider as module

        provider = self.provider()
        item = frame({"type": "response.output_item.done", "item": {"result": "AAAA"}})
        done = frame({"type": "response.completed", "response": {"output": []}})
        for body in (item, item + item + done):
            with self.subTest(size=len(body)), patch.object(module, "IMAGE_WEBSOCKET_MAX_EVENTS", 2):
                stream = EventStream(body)
                self.install_http(provider, lambda request: httpx.Response(200, stream=stream))
                with self.assertRaises(Exception):
                    await provider._request_image_backend({})
                self.assertTrue(stream.closed)

    async def test_http_rejects_unterminated_oversized_line_before_next_chunk(self):
        from oauth_plug_openai_codex import provider as module

        provider = self.provider()
        stream = EventStream("data: " + "x" * 200, forbid_late_read=True)
        self.install_http(provider, lambda request: httpx.Response(200, stream=stream))
        with patch.object(module, "IMAGE_WEBSOCKET_MAX_MESSAGE_BYTES", 64):
            with self.assertRaises(ValueError):
                await provider._request_image_backend({})
        self.assertTrue(stream.closed)

    async def test_http_oversized_error_preserves_status_and_stops_reading(self):
        provider = self.provider()
        stream = EventStream("x" * (1024 * 1024 + 1), forbid_late_read=True)
        self.install_http(provider, lambda request: httpx.Response(429, stream=stream))
        with self.assertRaisesRegex(Exception, "status=429"):
            await provider._request_image_backend({})
        self.assertTrue(stream.closed)

    async def test_http_does_not_reparse_the_transcript(self):
        provider = self.provider()
        body = frame({"type": "response.output_item.done", "item": {"id": "image"}})
        body += frame({"type": "response.completed", "response": {"output": []}})
        self.install_http(provider, lambda request: httpx.Response(200, stream=EventStream(body)))
        with patch("oauth_plug_openai_codex.provider.iter_json_sse_text", side_effect=AssertionError):
            response = await provider._request_image_backend({})
        self.assertEqual(response["output"], [{"id": "image"}])

    async def test_split_crlf_counts_every_byte_and_preserves_utf8(self):
        from oauth_plug_openai_codex.openai_oauth_sse import bounded_lines

        data = "中文\r\n\r\nx\n".encode()

        async def chunks():
            for byte in data:
                yield bytes([byte])

        lines = bounded_lines(chunks(), max_line_bytes=6, max_total_bytes=len(data))
        self.assertEqual([line async for line in lines], ["中文", "", "x"])
        with self.assertRaises(ValueError):
            async for _ in bounded_lines(chunks(), max_line_bytes=6, max_total_bytes=len(data) - 1):
                pass

    async def test_nonterminal_json_status_does_not_deliver_an_image(self):
        provider = self.provider()
        body = json.dumps({"status": "in_progress", "output": [{"result": "AAAA"}]}, indent=2)
        stream = EventStream(body)
        self.install_http(provider, lambda request: httpx.Response(200, stream=stream))
        with self.assertRaises(ValueError):
            await provider._request_image_backend({})
        self.assertTrue(stream.closed)

    async def test_cancelled_http_releases_stream_after_partial_usage(self):
        ready = asyncio.Event()

        class WaitingStream(EventStream):
            async def __aiter__(self):
                yield self.body.encode()
                ready.set()
                await asyncio.Event().wait()

        provider = self.provider()
        stream = WaitingStream(frame({"type": "response.in_progress", "response": {
            "usage": {"input_tokens": 4, "output_tokens": 1}
        }}))
        self.install_http(provider, lambda request: httpx.Response(200, stream=stream))
        task = asyncio.create_task(provider.generate_image("synthetic"))
        await asyncio.wait_for(ready.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(stream.closed)
        provider._record_provider_stat.assert_awaited_once()
        self.assertEqual(provider._record_provider_stat.call_args.kwargs["usage"].input_other, 4)

    async def test_reference_budget_checks_once_per_image_and_stops_early(self):
        from oauth_plug_openai_codex import provider as module

        provider = self.provider()
        with (
            patch.object(module, "reference_image_url", return_value="abcd") as convert,
            patch.object(module, "MAX_REFERENCE_URL_BYTES", 7),
            self.assertRaises(ValueError),
        ):
            await provider._build_image_generation_input("prompt", ["a", "b", "c"], gif_input_mode="reject")
        self.assertEqual(convert.call_count, 2)

    async def test_websocket_limits_preserve_observed_usage_and_do_not_resubmit(self):
        from oauth_plug_openai_codex import provider as module

        initial = {"type": "response.in_progress", "response": {"usage": {"input_tokens": 4}}}
        preview = {"type": "response.image_generation_call.partial_image", "partial_image_b64": "X" * 256}
        for name in ("IMAGE_WEBSOCKET_MAX_MESSAGE_BYTES", "IMAGE_WEBSOCKET_MAX_TRANSCRIPT_BYTES"):
            provider = self.provider()
            socket = websocket_helpers.Socket([initial, preview, *websocket_helpers.image_events()])
            session = websocket_helpers.Session(socket)
            with (
                self.subTest(limit=name),
                patch.dict(sys.modules, {"aiohttp": websocket_helpers.FakeAiohttp([session])}),
                patch.object(module, name, 180),
            ):
                with self.assertRaises(Exception) as caught:
                    await provider.generate_image("synthetic", transport="websocket")
                self.assertEqual(caught.exception.reason_code, "outcome_unknown")
                self.assertEqual(len(socket.sent), 1)
                self.assertTrue(socket.closed and session.closed)
                provider._record_provider_stat.assert_awaited_once()
                self.assertEqual(provider._record_provider_stat.call_args.kwargs["usage"].input_other, 4)

    async def test_http_total_byte_limit_preserves_known_usage(self):
        from oauth_plug_openai_codex import provider as module

        initial = frame({"type": "response.in_progress", "response": {"usage": {"input_tokens": 3}}})
        body = initial + frame({"type": "response.completed", "response": {"output": []}})
        stream = EventStream(body, forbid_late_read=True)
        provider = self.provider()
        self.install_http(provider, lambda request: httpx.Response(200, stream=stream))
        with patch.object(module, "IMAGE_WEBSOCKET_MAX_TRANSCRIPT_BYTES", len(initial) + 2):
            with self.assertRaises(ValueError):
                await provider.generate_image("synthetic")
        self.assertTrue(stream.closed)
        provider._record_provider_stat.assert_awaited_once()
        self.assertEqual(provider._record_provider_stat.call_args.kwargs["usage"].input_other, 3)
