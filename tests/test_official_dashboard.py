"""Exercise plugin panel and provider discovery through the official host APIs."""

import importlib.util
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import jwt
import pytest


@pytest.mark.asyncio
async def test_native_panel_refresh_binding_and_disconnect():
    pytest.importorskip("astrbot.api.web")
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    from astrbot.core.star.context import Context
    from astrbot.dashboard.api.plugins import legacy_router
    from astrbot.dashboard.responses import ApiError
    from main import OAuthPlugOpenAICodexPlugin

    context = Context.__new__(Context)
    context.registered_web_apis = []
    config = {"oauth": {}}
    plugin = OAuthPlugOpenAICodexPlugin(context, config)
    await plugin.initialize()
    try:
        plugin.service.complete_flow = AsyncMock(return_value={"account_id": "fixture-account"})
        plugin.service.refresh = AsyncMock(return_value={"account_id": "fixture-account"})
        plugin.service.test_connection = AsyncMock(return_value={"model": "gpt-6.2-sol", "latency_ms": 7})

        async def api_error(_request, error):
            return JSONResponse({"status": "error"}, status_code=error.status_code)

        app = FastAPI(exception_handlers={ApiError: api_error})
        app.state.core_lifecycle = SimpleNamespace(star_context=context)
        app.state.jwt_secret = "isolated-dashboard-test-key-32-bytes"
        app.include_router(legacy_router)

        path = "/api/plug/oauth-plug-openai-codex/"
        token = jwt.encode({"username": "fixture-admin"}, app.state.jwt_secret, algorithm="HS256")
        auth = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            denied = await client.post(path + "complete", json={"input": "fixture#state"})
            assert denied.status_code == 401
            plugin.service.complete_flow.assert_not_awaited()

            started = await client.post(path + "start", headers=auth)
            assert started.json()["status"] == "ok"
            assert started.json()["data"]["state"]
            missing = await client.post(path + "complete", json=["not an object"], headers=auth)
            assert missing.json()["status"] == "error"
            plugin.service.complete_flow.assert_not_awaited()

            completed = await client.post(path + "complete", json={"input": "fixture#state"}, headers=auth)
            assert completed.json()["data"]["account_id"] == "fixture-account"
            plugin.service.complete_flow.assert_awaited_once_with("fixture#state", "default")

            refreshed = await client.post(path + "refresh", headers=auth)
            assert refreshed.json()["status"] == "ok"
            plugin.service.refresh.assert_awaited_once_with()

            tested = await client.post(path + "test", json={"model": "gpt-6.2-sol"}, headers=auth)
            assert tested.json()["data"]["model"] == "gpt-6.2-sol"
            plugin.service.test_connection.assert_awaited_once_with("gpt-6.2-sol")

            disconnected = await client.post(path + "disconnect", headers=auth)
            assert disconnected.json()["status"] == "ok"
            assert not plugin.service.shared_state.snapshot().get("oauth_access_token")

            await plugin.terminate()
            removed = await client.post(path + "start", headers=auth)
            assert removed.json()["status"] == "error"
    finally:
        if not plugin.usage_service.closed:
            await plugin.terminate()


@pytest.mark.asyncio
async def test_official_provider_schema_and_raw_model_catalog():
    if importlib.util.find_spec("astrbot.dashboard") is None:
        pytest.skip("Requires official AstrBot host")
    from astrbot.core.provider.manager import ProviderManager
    from astrbot.dashboard.services.config_service import ProviderConfigService
    from oauth_plug_openai_codex.provider import ProviderOAuthPlugOpenAICodex
    from oauth_plug_openai_codex.registration import (
        DEFAULT_PROVIDER_CONFIG,
        register_provider_adapter,
        unregister_provider_adapter,
    )
    from oauth_plug_openai_codex.service import PROVIDER_TYPE

    source = {
        **DEFAULT_PROVIDER_CONFIG,
        "id": "fixture-source",
        "oauth_access_token": "fixture-access",
        "oauth_account_id": "fixture-account",
    }
    manager = ProviderManager.__new__(ProviderManager)
    service = ProviderConfigService(SimpleNamespace(
        astrbot_config={"provider": [], "provider_sources": [source]},
        provider_manager=manager,
    ))
    requests = []

    def models(request):
        requests.append(request)
        return httpx.Response(200, json={"models": [
            {"slug": "fixture-catalog-model", "visibility": "list", "context_window": 32000},
            {"slug": "fixture-hidden-model", "visibility": "hide"},
        ]})

    def open_client(_provider, **_kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(models))

    register_provider_adapter()
    try:
        templates = service.get_provider_schema()["config_schema"]["provider"]["config_template"]
        assert any(template.get("type") == PROVIDER_TYPE for template in templates.values())
        with patch.object(ProviderOAuthPlugOpenAICodex, "_open_oauth_http_client", open_client):
            result = await service.list_provider_source_models("fixture-source")
        assert "fixture-catalog-model" in result["models"]
        assert "fixture-hidden-model" not in result["models"]
        assert len(requests) == 1
        assert requests[0].url.path.endswith("/models")
        assert requests[0].headers["Authorization"] == "Bearer fixture-access"
    finally:
        unregister_provider_adapter()


@pytest.mark.asyncio
async def test_stable_quart_panel_reads_object_json_only():
    if not importlib.util.find_spec("astrbot.dashboard"):
        pytest.skip("Requires official AstrBot host")
    from quart import Quart

    from main import OAuthPlugOpenAICodexPlugin

    app = Quart(__name__)
    plugin = OAuthPlugOpenAICodexPlugin(SimpleNamespace(), {})
    plugin.service.test_connection = AsyncMock(return_value={"model": "gpt-6.2-sol", "latency_ms": 7})
    app.add_url_rule("/test", "test", plugin.api_test, methods=["POST"])
    try:
        with patch("main.plugin_request", None):
            response = await app.test_client().post("/test", json={"model": "gpt-6.2-sol"})
            assert (await response.get_json())["status"] == "ok"
            plugin.service.test_connection.assert_awaited_once_with("gpt-6.2-sol")

            response = await app.test_client().post("/test", json=["not an object"])
            assert (await response.get_json())["status"] == "ok"
            assert plugin.service.test_connection.await_args.args == (None,)
    finally:
        await plugin.terminate()
