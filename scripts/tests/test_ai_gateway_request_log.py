# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Tests for the AI Gateway image's per-request log callback.

LiteLLM is not installed for these tests: the callback only subclasses
LiteLLM's CustomLogger, which is replaced by a stand-in, and the payloads below
follow LiteLLM's StandardLoggingPayload.
"""

import asyncio
import importlib.util
import io
import json
import pathlib
import random
import sys
import time
import types
import unittest

PACKAGE = pathlib.Path(__file__).resolve().parents[2] / "app/cetirun-ai-gateway/cetirun_ai_gateway"


class CustomLogger:
    def __init__(self, *args, **kwargs):
        pass


def load_request_log():
    stubs = {
        "litellm": types.ModuleType("litellm"),
        "litellm.integrations": types.ModuleType("litellm.integrations"),
        "litellm.integrations.custom_logger": types.ModuleType("litellm.integrations.custom_logger"),
    }
    stubs["litellm.integrations.custom_logger"].CustomLogger = CustomLogger
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("gateway_request_log", PACKAGE / "request_log.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


def success_payload(**overrides):
    payload = {
        "id": "chatcmpl-123",
        "litellm_call_id": "call-1",
        "trace_id": "trace-1",
        "call_type": "acompletion",
        "stream": True,
        "status": "success",
        "response_cost": 0.0125,
        "custom_llm_provider": "azure",
        "prompt_tokens": 1200,
        "completion_tokens": 300,
        "total_tokens": 1500,
        "startTime": 1791460800.0,
        "completionStartTime": 1791460800.4,
        "endTime": 1791460802.5,
        "model": "gpt-4o",
        "model_id": "deployment-hash",
        "model_group": "gpt-4o",
        "api_base": "https://user:secret@example.openai.azure.com/openai/deployments/prod?api-version=1",
        "cache_hit": None,
        "end_user": None,
        "requester_ip_address": "10.0.0.7",
        "user_agent": "OpenClaw/1.0",
        "request_tags": ["User-Agent: OpenClaw"],
        "messages": [{"role": "user", "content": "private question"}],
        "response": {"choices": [{"message": {"content": "private answer"}}]},
        "error_str": None,
        "error_information": None,
        "hidden_params": {"litellm_model_name": "azure/prod", "api_base": None},
        "metadata": {
            "user_api_key_hash": "88dc28d0f030c55ed4ab77ed8faf098196cb1c05df778539800c9f1243fe6b4b",
            "user_api_key_alias": "cetirun-alice-agent-1234",
            "user_api_key_user_id": "alice",
            "user_api_key_team_id": "cetirun-team-research",
            "user_api_key_team_alias": "research",
            "user_api_key_request_route": "/v1/chat/completions",
            "user_api_key_auth_metadata": {
                "cetirun_agent": "alice-agent",
                "cetirun_agent_uid": "1234",
                "cetirun_user": "alice",
                "cetirun_team": "research",
                "other": "not logged",
            },
            "usage_object": {
                "prompt_tokens": 1200,
                "completion_tokens": 300,
                "prompt_tokens_details": {"cached_tokens": 1024},
                "completion_tokens_details": {"reasoning_tokens": 64},
            },
        },
    }
    payload.update(overrides)
    return payload


def failure_payload(**overrides):
    payload = success_payload(
        status="failure",
        end_user="alice-end-user",
        error_information={
            "error_class": "BadRequestError",
            "error_code": "400",
            "llm_provider": "azure",
            "error_message": "bad request",
            "error_rate_limit_type": "tokens",
            "error_budget_entity_type": "key",
        },
    )
    payload.update(overrides)
    return payload


def flooded(value, text, keep=("status",)):
    """value with every string in it replaced by text(), apart from the keys in keep."""
    if isinstance(value, str):
        return text()
    if isinstance(value, dict):
        return {key: item if key in keep else flooded(item, text, keep) for key, item in value.items()}
    if isinstance(value, list):
        return [flooded(item, text, keep) for item in value]
    return value


def strings_in(value, path=()):
    """(path, string) for every string in value."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from strings_in(item, path + (key,))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from strings_in(item, path + (index,))


class RequestLogTest(unittest.TestCase):
    def setUp(self):
        self.module = load_request_log()

    def handler(self):
        return self.module.RequestLog(stream=io.StringIO())

    def test_success_record_carries_metadata_only(self):
        record = self.handler().record(success_payload())
        self.assertEqual(record["log_type"], "cetirun.ai_gateway.request")
        self.assertEqual(record["status"], "success")
        self.assertEqual(record["time"], "2026-10-08T12:00:02.500Z")
        self.assertEqual(record["duration_ms"], 2500)
        self.assertEqual(record["time_to_first_token_ms"], 400)
        self.assertEqual(record["model"], "gpt-4o")
        self.assertEqual(record["provider_model"], "azure/prod")
        self.assertEqual(record["api_base"], "https://example.openai.azure.com")
        self.assertEqual(record["cached_tokens"], 1024)
        self.assertEqual(record["reasoning_tokens"], 64)
        self.assertEqual(record["spend"], 0.0125)
        self.assertEqual(record["key_metadata"], {
            "cetirun_agent": "alice-agent",
            "cetirun_agent_uid": "1234",
            "cetirun_user": "alice",
            "cetirun_team": "research",
        })
        self.assertEqual(record["route"], "/v1/chat/completions")
        for field in ("request", "response", "messages", "content_truncated", "error_message", "end_user",
                      "response_cache_hit"):
            self.assertNotIn(field, record)
        self.assertNotIn("private", json.dumps(record))
        self.assertNotIn("secret", json.dumps(record))

    def test_failure_record_carries_the_error(self):
        payload = success_payload(
            status="failure",
            response_cost=0,
            error_information={
                "error_class": "RateLimitError",
                "error_code": 429,
                "llm_provider": "azure",
                "error_message": "x" * 5000,
                "error_rate_limit_type": "budget",
            },
        )
        record = self.handler().record(payload)
        self.assertEqual(record["status"], "failure")
        self.assertEqual(record["error_class"], "RateLimitError")
        self.assertEqual(record["error_code"], "429")
        self.assertEqual(record["rate_limit_type"], "budget")
        self.assertEqual(len(record["error_message"]), self.module.ERROR_MESSAGE_MAX_CHARS)
        self.assertNotIn("private", json.dumps(record))

    def test_responses_api_usage_shape(self):
        payload = success_payload(stream=False)
        payload["metadata"]["usage_object"] = {
            "input_tokens_details": {"cached_tokens": 512},
            "output_tokens_details": {"reasoning_tokens": 8},
        }
        record = self.handler().record(payload)
        self.assertEqual(record["cached_tokens"], 512)
        self.assertEqual(record["reasoning_tokens"], 8)
        self.assertNotIn("time_to_first_token_ms", record)

    def test_anthropic_cache_fields(self):
        payload = success_payload()
        payload["metadata"]["usage_object"] = {"cache_read_input_tokens": 900, "cache_creation_input_tokens": 100}
        record = self.handler().record(payload)
        self.assertEqual(record["cached_tokens"], 900)
        self.assertEqual(record["cache_creation_tokens"], 100)

    def test_free_text_from_the_client_is_capped(self):
        payload = success_payload(
            end_user="e" * 5000,
            user_agent="a" * 5000,
            request_tags=["t" * 5000] * 100,
        )
        payload["metadata"]["user_api_key_auth_metadata"]["cetirun_agent"] = "n" * 5000
        record = self.handler().record(payload)
        limit = self.module.FREE_TEXT_MAX_CHARS
        self.assertEqual(len(record["end_user"]), limit)
        self.assertEqual(len(record["user_agent"]), limit)
        self.assertEqual(len(record["request_tags"]), self.module.MAX_REQUEST_TAGS)
        self.assertTrue(all(len(tag) == limit for tag in record["request_tags"]))
        self.assertEqual(len(record["key_metadata"]["cetirun_agent"]), limit)

    def test_line_stays_under_the_collector_limit(self):
        payload = success_payload(
            status="failure",
            messages=[{"role": "user", "content": "\u00e9\"\n" * 20000}],
            response={"text": "\u4e2d" * 20000},
            error_information={"error_class": "BadRequestError", "error_message": "\u4e2d\"" * 5000},
            request_tags=["\u4e2d" * 300] * 100,
        )
        payload["metadata"]["user_api_key_auth_metadata"].update(
            {f"cetirun_extra_{i}": "\u4e2d" * 300 for i in range(40)})
        line = self.handler().line(payload)
        self.assertLessEqual(len(line.encode("utf-8")), self.module.MAX_LINE_BYTES)
        record = json.loads(line)
        self.assertEqual(record["key_alias"], "cetirun-alice-agent-1234")
        self.assertEqual(record["error_class"], "BadRequestError")
        self.assertNotIn("request", record)

    def test_identifiers_the_client_chooses_are_capped(self):
        # LiteLLM records a request's metadata.session_id as trace_id; clients
        # also choose the call ID header, the model name and their address.
        payload = success_payload(
            trace_id="s" * 100_000,
            litellm_call_id="c" * 100_000,
            requester_ip_address="i" * 100_000,
            model_group="m" * 100_000,
            custom_llm_provider="p" * 100_000,
            call_type="t" * 100_000,
            model_id="d" * 100_000,
        )
        payload["metadata"]["user_api_key_request_route"] = "/v1/" + "r" * 100_000
        record = self.handler().record(payload)
        for field in ("trace_id", "call_id", "client_ip", "model", "provider", "call_type", "deployment_id", "route"):
            self.assertEqual(len(record[field]), self.module.FREE_TEXT_MAX_CHARS, field)
        line = self.handler().line(payload)
        self.assertLessEqual(len(line.encode("utf-8")), self.module.MAX_LINE_BYTES)
        self.assertNotIn("truncated", json.loads(line))

    def test_every_string_in_a_record_is_capped(self):
        record = self.handler().record(flooded(failure_payload(), lambda: "x" * 100_000))
        limits = {"request_id": self.module.REQUEST_ID_MAX_CHARS, "error_message": self.module.ERROR_MESSAGE_MAX_CHARS}
        for path, value in strings_in(record):
            self.assertLessEqual(len(value), limits.get(path[0], self.module.FREE_TEXT_MAX_CHARS), path)
        self.assertEqual(len(record["request_tags"]), 1)
        self.assertEqual(len(record["key_metadata"]), 4)

    def test_a_line_never_exceeds_the_limit(self):
        # A control character takes six bytes in JSON, so capped strings can
        # still add up to more than the limit.
        payload = flooded(failure_payload(), lambda: "\x01" * 100_000)
        payload["metadata"]["user_api_key_hash"] = "88dc28d0f030c55ed4ab77ed8faf098196cb1c05df778539800c9f1243fe6b4b"
        line = self.handler().line(payload)
        self.assertLessEqual(len(line.encode("utf-8")), self.module.MAX_LINE_BYTES)
        record = json.loads(line)
        self.assertIs(record["truncated"], True)
        self.assertEqual(record["log_type"], "cetirun.ai_gateway.request")
        self.assertEqual(record["status"], "failure")
        self.assertEqual(record["key_hash"], payload["metadata"]["user_api_key_hash"])

    def test_a_line_fits_whatever_the_strings(self):
        rng = random.Random(166)
        alphabet = ["a", "\u00e9", "\u4e2d", "\U0001f600", '"', "\\", "\n", "\x01", "\u2028"]
        for _ in range(100):
            def text():
                return "".join(rng.choices(alphabet, k=rng.choice([0, 10, 300, 1100])))
            payload = flooded(failure_payload() if rng.random() < 0.5 else success_payload(), text)
            line = self.handler().line(payload)
            self.assertLessEqual(len(line.encode("utf-8")), self.module.MAX_LINE_BYTES)
            self.assertNotIn("\n", line)
            json.loads(line, parse_constant=self.fail)

    def test_numbers_json_cannot_carry_are_left_out(self):
        payload = success_payload(response_cost=float("nan"), prompt_tokens=float("inf"))
        payload["metadata"]["user_api_key_auth_metadata"]["cetirun_ratio"] = float("-inf")
        record = json.loads(self.handler().line(payload), parse_constant=self.fail)
        self.assertNotIn("spend", record)
        self.assertNotIn("prompt_tokens", record)
        self.assertNotIn("cetirun_ratio", record["key_metadata"])

    def test_only_the_call_is_identified_when_nothing_else_fits(self):
        huge = 10 ** 4000
        payload = success_payload(prompt_tokens=huge, completion_tokens=huge, total_tokens=huge, response_cost=huge)
        payload["metadata"]["usage_object"] = {"cache_read_input_tokens": huge, "cache_creation_input_tokens": huge}
        expected = {
            "log_type": "cetirun.ai_gateway.request",
            "schema_version": 1,
            "time": "2026-10-08T12:00:02.500Z",
            "status": "success",
            "call_id": "call-1",
            "truncated": True,
        }
        line = self.handler().line(payload)
        self.assertLessEqual(len(line.encode("utf-8")), self.module.MAX_LINE_BYTES)
        self.assertEqual(json.loads(line), expected)
        # The Gateway's ID of the request also identifies the call.
        line = self.handler().line(payload, request="f" * 32)
        self.assertEqual(json.loads(line), {**expected, "gateway_request_id": "f" * 32})

    def test_events_write_one_line_each(self):
        handler = self.handler()
        asyncio.run(handler.async_log_success_event({"standard_logging_object": success_payload()}, None, None, None))
        asyncio.run(handler.async_log_failure_event(
            {"standard_logging_object": success_payload(status="failure")}, None, None, None))
        asyncio.run(handler.async_log_success_event({}, None, None, None))
        lines = handler.stream.getvalue().splitlines()
        self.assertEqual([json.loads(line)["status"] for line in lines], ["success", "failure"])

    def test_user_agent_tags_are_left_to_their_own_field(self):
        payload = success_payload(request_tags=["User-Agent: OpenClaw", "User-Agent: OpenClaw/1.0", "nightly"])
        record = self.handler().record(payload)
        self.assertEqual(record["request_tags"], ["nightly"])
        self.assertEqual(record["user_agent"], "OpenClaw/1.0")

    def test_health_check_probes_are_marked(self):
        # LiteLLM calls its background probes as this key, alias and Team.
        payload = success_payload(request_tags=["litellm-internal-health-check"])
        payload["metadata"].update({
            "user_api_key_hash": "litellm-internal-health-check",
            "user_api_key_alias": "litellm-internal-health-check",
            "user_api_key_team_id": "litellm-internal-health-check",
            "user_api_key_auth_metadata": {},
        })
        handler = self.handler()
        asyncio.run(handler.async_log_success_event({"standard_logging_object": payload}, None, None, None))
        record = json.loads(handler.stream.getvalue())
        self.assertEqual(record["call_origin"], "health_check")
        self.assertEqual(record["key_alias"], "litellm-internal-health-check")

    def test_a_client_tag_does_not_mark_a_call_as_a_probe(self):
        record = self.handler().record(success_payload(request_tags=["litellm-internal-health-check"]))
        self.assertNotIn("call_origin", record)
        self.assertEqual(record["request_tags"], ["litellm-internal-health-check"])

    def test_calls_litellm_makes_itself_carry_their_origin(self):
        handler = self.handler()
        for bucket in ("metadata", "litellm_metadata"):
            kwargs = {
                "standard_logging_object": success_payload(),
                "litellm_params": {bucket: {"internal_call_origin": "autorouter_classifier"}},
            }
            asyncio.run(handler.async_log_success_event(kwargs, None, None, None))
        asyncio.run(handler.async_log_success_event({"standard_logging_object": success_payload()}, None, None, None))
        origins = [json.loads(line).get("call_origin") for line in handler.stream.getvalue().splitlines()]
        self.assertEqual(origins, ["autorouter_classifier", "autorouter_classifier", None])

    def test_requests_are_left_to_the_guard(self):
        # The guard, registered whether or not the request log is, drops the
        # fields that would add content to the log or change the retries. The
        # request log's pre-call hook only gives the request its ID.
        data = {"metadata": {"user_api_key_auth": object()}, "litellm_request_debug": True, "num_retries": 9}
        asyncio.run(self.handler().async_pre_call_hook(None, None, data, "acompletion"))
        self.assertEqual((data["litellm_request_debug"], data["num_retries"]), (True, 9))
        self.assertEqual(set(data), {"metadata", "litellm_request_debug", "num_retries"})
        self.assertEqual(set(data["metadata"]), {"user_api_key_auth", "cetirun_gateway_request"})

    def test_an_auto_router_decision_is_recorded_without_the_prompt(self):
        payload = success_payload(model_group="auto", model="gpt-4o-mini")
        payload["metadata"]["routing_decision"] = {
            "router_model_name": "auto",
            "router_type": "complexity",
            "routed_model": "gpt-4o-mini",
            "cause": "heuristic_scorer",
            "tier": "SIMPLE",
            "score": -0.15,
            "classifier_cost": 0.00002,
            "classifier_model": "gpt-4o-mini",
            "escalated": False,
            "context_escalated": True,
            "context_escalation_original_tier": "SIMPLE",
            "signals": ["simple (private question)"],
            "matched_keyword": "private question",
            "tier_litellm_params": {"api_key": "sk-not-for-the-log"},
        }
        handler = self.handler()
        record = handler.record(payload)
        self.assertEqual(record["model"], "auto")
        self.assertEqual(record["provider_model"], "azure/prod")
        self.assertEqual(record["routing_tier"], "SIMPLE")
        self.assertEqual(record["routing_cause"], "heuristic_scorer")
        self.assertEqual(record["routing_score"], -0.15)
        self.assertEqual(record["classifier_cost"], 0.00002)
        self.assertEqual(record["classifier_model"], "gpt-4o-mini")
        self.assertIs(record["routing_escalated"], True)
        line = handler.line(payload)
        self.assertNotIn("private question", line)
        self.assertNotIn("sk-not-for-the-log", line)

    def test_a_request_left_on_its_tier_is_not_marked_escalated(self):
        payload = success_payload(model_group="auto")
        payload["metadata"]["routing_decision"] = {"tier": "MEDIUM", "escalated": False, "context_escalated": False}
        self.assertNotIn("routing_escalated", self.handler().record(payload))

    def test_a_call_without_a_router_has_no_routing_fields(self):
        record = self.handler().record(success_payload())
        for name in ("routing_tier", "routing_cause", "routing_score", "classifier_cost", "classifier_model",
                     "routing_escalated", "call_origin"):
            self.assertNotIn(name, record)

    def test_a_call_litellm_makes_itself_is_marked(self):
        handler = self.handler()
        kwargs = {
            "standard_logging_object": success_payload(),
            "litellm_params": {"metadata": {"internal_call_origin": "autorouter_classifier"}},
        }
        asyncio.run(handler.async_log_success_event(kwargs, None, None, None))
        self.assertEqual(json.loads(handler.stream.getvalue())["call_origin"], "autorouter_classifier")

    def test_a_fallback_records_the_model_the_request_was_for(self):
        # LiteLLM 1.105.6 keeps these in the call's metadata, chat completions
        # in metadata, the Responses and Messages APIs in litellm_metadata.
        handler = self.handler()
        for bucket in ("metadata", "litellm_metadata"):
            kwargs = {
                "standard_logging_object": success_payload(model_group="gpt-4o"),
                "litellm_params": {bucket: {
                    "original_model_group": "auto", "attempted_fallbacks": 1,
                    "previous_models": [{"model_group": "auto", "exception_type": "ServiceUnavailableError",
                                         "exception_string": "no healthy upstream"}],
                }},
            }
            asyncio.run(handler.async_log_success_event(kwargs, None, None, None))
        for line in handler.stream.getvalue().splitlines():
            record = json.loads(line)
            self.assertEqual(record["model"], "gpt-4o")
            self.assertEqual(record["fallback_from"], "auto")
            self.assertEqual(record["attempted_fallbacks"], 1)
            self.assertEqual(record["fallback_cause"], "ServiceUnavailableError")
            self.assertNotIn("no healthy upstream", line)

    def test_a_first_attempt_is_no_fallback(self):
        # LiteLLM records the requested model and no attempt before the first try.
        handler = self.handler()
        kwargs = {
            "standard_logging_object": success_payload(),
            "litellm_params": {"metadata": {"original_model_group": "auto", "attempted_fallbacks": 0}},
        }
        asyncio.run(handler.async_log_success_event(kwargs, None, None, None))
        asyncio.run(handler.async_log_success_event({"standard_logging_object": success_payload()}, None, None, None))
        for line in handler.stream.getvalue().splitlines():
            record = json.loads(line)
            for name in ("fallback_from", "attempted_fallbacks", "fallback_cause"):
                self.assertNotIn(name, record)

    def test_a_request_gets_the_gateways_id_in_the_metadata_that_holds_the_calling_key(self):
        handler = self.handler()
        # LiteLLM calls the pre-call hook of a callback whose class defines one.
        self.assertIn("async_pre_call_hook", vars(self.module.RequestLog))
        caller = object()
        # Chat completions keep the calling key in metadata. A value that a client sent there is replaced.
        chat = {"metadata": {"user_api_key_auth": caller, "cetirun_gateway_request": "a" * 32 + "." + "b" * 32}}
        self.assertIsNone(asyncio.run(handler.async_pre_call_hook(None, None, chat, "acompletion")))
        marked = chat["metadata"]["cetirun_gateway_request"]
        self.assertRegex(marked, r"^[0-9a-f]{32}\.[0-9a-f]{32}$")
        self.assertNotEqual(marked, "a" * 32 + "." + "b" * 32)
        # The Responses and Messages APIs keep it in litellm_metadata. Their metadata is the client's, which goes
        # to the provider, and stays as it was.
        responses = {"litellm_metadata": {"user_api_key_auth": caller}, "metadata": {"user_api_key_auth": "client"}}
        asyncio.run(handler.async_pre_call_hook(None, None, responses, "aresponses"))
        self.assertRegex(responses["litellm_metadata"]["cetirun_gateway_request"], r"^[0-9a-f]{32}\.[0-9a-f]{32}$")
        self.assertEqual(responses["metadata"], {"user_api_key_auth": "client"})
        # Each request gets an ID of its own.
        again = {"metadata": {"user_api_key_auth": caller}}
        asyncio.run(handler.async_pre_call_hook(None, None, again, "acompletion"))
        self.assertNotEqual(again["metadata"]["cetirun_gateway_request"].split(".")[0], marked.split(".")[0])
        # A request without the calling key gets none.
        for bare in ({"metadata": {"session_id": "s"}}, {}, None):
            before = json.dumps(bare)
            asyncio.run(handler.async_pre_call_hook(None, None, bare, "acompletion"))
            self.assertEqual(json.dumps(bare), before)

    def test_the_calls_for_one_request_share_its_id_which_a_client_cannot_choose(self):
        handler = self.handler()
        first = {"metadata": {"user_api_key_auth": object()}}
        asyncio.run(handler.async_pre_call_hook(None, None, first, "acompletion"))
        # LiteLLM carries the request's metadata to every call that it makes for the request: a failed attempt,
        # then a fallback.
        asyncio.run(handler.async_log_failure_event(
            {"standard_logging_object": failure_payload(), "litellm_params": {"metadata": first["metadata"]}},
            None, None, None))
        fallback = {**first["metadata"], "original_model_group": "auto", "attempted_fallbacks": 1}
        asyncio.run(handler.async_log_success_event(
            {"standard_logging_object": success_payload(), "litellm_params": {"metadata": fallback}}, None, None, None))
        # Another request with the same call ID, which a client can choose with a header.
        second = {"litellm_metadata": {"user_api_key_auth": object()}}
        asyncio.run(handler.async_pre_call_hook(None, None, second, "aresponses"))
        asyncio.run(handler.async_log_success_event(
            {"standard_logging_object": success_payload(), "litellm_params": {"litellm_metadata": second["litellm_metadata"]}},
            None, None, None))
        lines = handler.stream.getvalue().splitlines()
        records = [json.loads(line) for line in lines]
        self.assertEqual([record["call_id"] for record in records], ["call-1"] * 3)
        ids = [record["gateway_request_id"] for record in records]
        self.assertEqual(ids[0], first["metadata"]["cetirun_gateway_request"].split(".")[0])
        self.assertEqual(ids[1], ids[0])
        self.assertEqual(ids[2], second["litellm_metadata"]["cetirun_gateway_request"].split(".")[0])
        self.assertNotEqual(ids[2], ids[0])
        # The tag stays out of the line.
        for marked in (first["metadata"], second["litellm_metadata"]):
            self.assertNotIn(marked["cetirun_gateway_request"].split(".")[1], handler.stream.getvalue())

    def test_a_value_that_this_process_did_not_make_is_not_logged(self):
        # A client can send the key in its metadata, and a request that fails before the pre-call hook keeps it.
        made = self.module.new_gateway_request()
        ident, tag = made.split(".")
        elsewhere = load_request_log().new_gateway_request()
        for value in (None, 123, "", "a" * 32, ident, f"{ident}.", f"{ident}.{'0' * 32}", f"{ident[:-1]}x.{tag}",
                      f"{ident}.{tag}0", f"{ident}.{tag[:-1]}\u00e9", f"{ident}0.{tag}", elsewhere):
            handler = self.handler()
            for bucket in ("metadata", "litellm_metadata"):
                asyncio.run(handler.async_log_failure_event(
                    {"standard_logging_object": failure_payload(),
                     "litellm_params": {bucket: {"cetirun_gateway_request": value}}}, None, None, None))
            for line in handler.stream.getvalue().splitlines():
                self.assertNotIn("gateway_request_id", json.loads(line), value)
        handler = self.handler()
        asyncio.run(handler.async_log_failure_event(
            {"standard_logging_object": failure_payload(), "litellm_params": {"metadata": {"cetirun_gateway_request": made}}},
            None, None, None))
        self.assertEqual(json.loads(handler.stream.getvalue())["gateway_request_id"], ident)

    def test_no_content_setting_remains(self):
        source = (PACKAGE / "request_log.py").read_text(encoding="utf-8")
        self.assertNotIn("CETIRUN_REQUEST_LOG_CONTENT", source)

    def test_module_exposes_the_configured_instance(self):
        self.assertIsInstance(self.module.handler, self.module.RequestLog)


class RecordingStream(io.StringIO):
    """A stream that keeps each write, to see what one write carries."""

    def __init__(self, failures=0):
        super().__init__()
        self.writes = []
        self.failures = failures

    def write(self, text):
        if self.failures:
            self.failures -= 1
            raise OSError("stdout is gone")
        self.writes.append(text)
        return super().write(text)


def wait_for(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.01)


class HeartbeatTest(unittest.TestCase):
    """The heartbeat lines that let the logs tell a time without calls from a
    time whose lines did not arrive."""

    def setUp(self):
        self.module = load_request_log()

    def heartbeat(self, stream, interval):
        heartbeat = self.module.Heartbeat(stream=stream, interval=interval, clock=lambda: 1795651200.25)
        self.addCleanup(heartbeat.stop, 5)
        return heartbeat

    def test_a_heartbeat_line_names_its_type_time_and_interval(self):
        self.assertEqual(json.loads(self.module.heartbeat_line(1795651200.25)), {
            "log_type": "cetirun.ai_gateway.heartbeat", "schema_version": 1,
            "time": "2026-11-26T00:00:00.250Z", "interval_seconds": 300})
        self.assertEqual(json.loads(self.module.heartbeat_line(1795651200.25, 60))["interval_seconds"], 60)

    def test_the_first_line_comes_at_once_and_stop_ends_the_wait(self):
        stream = RecordingStream()
        heartbeat = self.heartbeat(stream, 60).start()
        wait_for(lambda: stream.writes)
        heartbeat.stop(5)
        self.assertFalse(heartbeat.thread.is_alive())
        self.assertEqual(len(stream.writes), 1)
        self.assertTrue(heartbeat.thread.daemon, "A heartbeat never keeps the process alive")

    def test_lines_follow_the_interval_from_one_thread(self):
        stream = RecordingStream()
        heartbeat = self.heartbeat(stream, 0.02)
        heartbeat.start()
        thread = heartbeat.thread
        heartbeat.start()
        self.assertIs(heartbeat.thread, thread)
        wait_for(lambda: len(stream.writes) >= 4)
        heartbeat.stop(5)
        for text in stream.writes:
            self.assertEqual(json.loads(text)["log_type"], "cetirun.ai_gateway.heartbeat")

    def test_every_line_is_one_write_while_calls_are_logged(self):
        stream = RecordingStream()
        heartbeat = self.heartbeat(stream, 0.001)
        handler = self.module.RequestLog(stream=stream)
        heartbeat.start()
        for _ in range(200):
            handler.write({"standard_logging_object": success_payload()})
        heartbeat.stop(5)
        types_seen = set()
        for text in stream.writes:
            self.assertTrue(text.endswith("\n") and text.count("\n") == 1, text[:80])
            types_seen.add(json.loads(text)["log_type"])
        self.assertEqual(types_seen, {"cetirun.ai_gateway.request", "cetirun.ai_gateway.heartbeat"})

    def test_a_failed_write_does_not_end_the_heartbeats(self):
        stream = RecordingStream(failures=2)
        self.heartbeat(stream, 0.01).start()
        wait_for(lambda: len(stream.writes) >= 2)

    def test_the_module_heartbeat_writes_to_stdout_every_five_minutes(self):
        heartbeat = self.module.heartbeat
        self.assertIsInstance(heartbeat, self.module.Heartbeat)
        self.assertEqual(heartbeat.interval, 300)
        self.assertIsNone(heartbeat.stream)
        self.assertIsNone(heartbeat.thread, "The entrypoint starts it, not the import")


if __name__ == "__main__":
    unittest.main()
