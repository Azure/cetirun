# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Exercise Hermes title generation and pricing against a synthetic Gateway."""

import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

import httpx


GATEWAY = "http://gateway.example.svc.cluster.local:4000/v1"
OTHER = "http://gateway.example.svc.cluster.local:4000/other/v1"
MODEL = "example-chat"


def main():
    home = Path(os.environ["HERMES_HOME"])
    if not home.is_absolute() or any(home.iterdir()):
        raise SystemExit("HERMES_HOME must be a new empty directory")
    os.environ.update(CETIRUN_AI_GATEWAY="true", CETIRUN_GATEWAY_API_KEY="sk-dummy")
    (home / "config.yaml").write_text(json.dumps({
        "model": {"default": MODEL, "provider": "cetirun-gateway"},
        "providers": {"cetirun-gateway": {
            "name": "CetiRun AI Gateway", "api": GATEWAY, "key_env": "CETIRUN_GATEWAY_API_KEY",
            "transport": "chat_completions", "default_model": MODEL, "discover_models": False,
            "models": {MODEL: {"context_length": 128000}},
        }},
    }), encoding="utf-8")

    from agent.model_metadata import fetch_endpoint_model_metadata
    from agent.title_generator import auto_title_session
    from agent.usage_pricing import get_pricing_entry
    from hermes_cli.runtime_provider import resolve_runtime_provider

    requests = []
    public_catalogs = {OTHER + "/models"}

    def answer(_transport, request):
        url = str(request.url)
        authorized = "authorization" in request.headers
        requests.append((request.method, url, authorized))
        if url == GATEWAY + "/chat/completions":
            return httpx.Response(200, json={
                "id": "synthetic", "object": "chat.completion", "created": 100, "model": MODEL,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"title":"Reading list"}'},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 301, "completion_tokens": 11, "total_tokens": 312},
            })
        if url in public_catalogs or (url == GATEWAY + "/models" and authorized):
            return httpx.Response(200, json={"data": [{"id": MODEL, "pricing": {"prompt": "0.000002"}}]})
        return httpx.Response(401)

    with patch.object(httpx.HTTPTransport, "handle_request", answer):
        runtime = resolve_runtime_provider(requested="cetirun-gateway", target_model=MODEL)
        runtime.update(model=MODEL, session_id="example")
        book = Mock()
        book.get_session_title_source.return_value = "derived"
        book.get_conversation_root.return_value = "example"
        auto_title_session(book, "example", "How can I organize my books?", main_runtime=runtime)
        book.set_auto_title.assert_called_once_with("example", "Reading list", source="llm")
        book.record_auxiliary_usage.assert_called_once()
        usage = book.record_auxiliary_usage.call_args
        assert usage.args == ("example", "title_generation")
        assert usage.kwargs["billing_base_url"].rstrip("/") == GATEWAY
        assert (usage.kwargs["input_tokens"], usage.kwargs["output_tokens"]) == (301, 11)
        assert usage.kwargs["estimated_cost_usd"] is None
        # Accounting tolerates a pricing exception. Check the result directly as well.
        assert get_pricing_entry(MODEL, provider="custom", base_url=GATEWAY) is None
        assert get_pricing_entry("gpt-4o", provider="openai", base_url=GATEWAY).source == "official_docs_snapshot"
        for refresh in (False, True):
            assert fetch_endpoint_model_metadata(GATEWAY + "/", force_refresh=refresh) == {}
        assert requests == [("POST", GATEWAY + "/chat/completions", True)], requests

        catalog = get_pricing_entry(MODEL, provider="custom", base_url=GATEWAY, api_key="sk-dummy")
        other = get_pricing_entry(MODEL, provider="custom", base_url=OTHER)
        assert catalog.input_cost_per_million == other.input_cost_per_million == 2
        assert ("GET", GATEWAY + "/models", True) in requests
        assert ("GET", OTHER + "/models", False) in requests

        requests.clear()
        assert MODEL in fetch_endpoint_model_metadata(GATEWAY, api_key="sk-dummy", force_refresh=True)
        assert MODEL in fetch_endpoint_model_metadata(OTHER, force_refresh=True)
        assert ("GET", GATEWAY + "/models", True) in requests
        assert ("GET", OTHER + "/models", False) in requests

        # Seed the anonymous cache through a real lookup outside managed mode.
        requests.clear()
        public_catalogs.add(GATEWAY + "/models")
        with patch.dict(os.environ, CETIRUN_AI_GATEWAY="false"):
            cached = fetch_endpoint_model_metadata(GATEWAY)
            assert MODEL in cached
            assert fetch_endpoint_model_metadata(GATEWAY, force_refresh=True) == cached
        assert requests.count(("GET", GATEWAY + "/models", False)) == 2

        requests.clear()
        assert fetch_endpoint_model_metadata(GATEWAY) == cached
        assert fetch_endpoint_model_metadata(GATEWAY, force_refresh=True) == {}
        assert fetch_endpoint_model_metadata(GATEWAY) == cached
        assert not requests, requests


if __name__ == "__main__":
    main()
