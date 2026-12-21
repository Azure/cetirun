# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Checks the CetiRun AI Gateway applies to every request.

The image's entrypoint registers ``handler`` with LiteLLM before the proxy
loads its configuration, always, unlike the request log, which the chart can
turn off. Settings saved in LiteLLM's database cannot remove it either.

Request fields a caller could use to change the Gateway for its own call are
dropped:

- litellm_request_debug makes LiteLLM print that request's prompt and the
  provider's raw response to the log.
- num_retries, in the body or the x-litellm-num-retries header, which LiteLLM
  copies into num_retries before this callback sees the request, and
  model_group_retry_policy turn the Gateway's retries back on. The Gateway does
  not retry: agents retry on their own, and the two multiply. Each made one
  failing request four upstream calls. The same fields are removed from
  router_settings_override, a set of router settings LiteLLM adds to the
  request after this callback runs, and takes from the request body when
  neither the key nor its team has router settings of its own.

A request for one of LiteLLM's complexity routers (auto routers) that fails at
the model of the tier the router chose goes on to the router's other models
rather than failing: a tier whose model is unavailable, such as an Agent's
GitHub Copilot model while its proxy is down, failed with 503 although the
router's other tiers could answer. The guard gives such a request fallbacks of
its own, for this request only: for each model of the router, the other models
of its tier, the models of the tiers above it in order, then the router's
default model, then the models of the tiers below it. LiteLLM tries them in
that order, each only if the calling key may use it and only before a response
has started. Fallbacks the administrator configured for a model, or for the
router's name, apply instead; a client that sends fallbacks of its own, or
none, keeps them. A refusal by the guard or another check, which is not the
model's failure, goes to no other model.

LiteLLM appends its internal names to an error it returns to a caller: the
model groups a request went to, their fallbacks, deployments' timeouts. For a
Team's router, the model group is its internal name. The guard turns that off
(litellm.expose_router_debug_in_errors) when it is loaded; litellm_settings in
the Gateway's configuration can turn it on again.

A key the CetiRun operator gives an alias for a Team's router, the router's
name for its internal name, lists the router under its name only: LiteLLM
lists a key alias next to its target in GET /v1/models.

A per-Agent GitHub Copilot route, a deployment in an access group named
cetirun-copilot-<Agent UID>, is offered only to a key that holds that group.
LiteLLM lets a key granted every model, such as the master key, reach every
deployment; a key reaches these only if it holds the route's access group.

A key the CetiRun operator issued reaches only the deployments in its access
groups, whichever way a request gets to them. LiteLLM checks a key against the
model the request names; when that is an auto router, the model the router
picks is not checked against the key, as LiteLLM's own access-group filter
stops when the key holds none of that model's groups. The operator grants a
router only to Agents that may use every model it sends requests to; this holds
each request to that, also before the operator has withdrawn a grant after a
configuration change. A model the key may not use at all is refused with 403,
which LiteLLM passes on unchanged, without retrying, falling back or cooling
the model down. When the key may use the model but none of its deployments is
available, LiteLLM's own error applies. The call a router makes to classify a
request is exempt: the router makes it on the key's behalf, to a model of its
own configuration that the key need not hold.

A decision model, one whose deployments LiteLLM lists with the evaluation mode,
such as Microsoft-Decision-1, answers only LiteLLM's Decisions API
(/v1/systemone and /v1/decisions). Asked for through any other API, such as
chat completions, the provider refused the request with 404 and LiteLLM cooled
the deployment down, so every router classifying with it fell back to its
default classifier, for every caller, for a few seconds. Such a request is
refused with 400 before any deployment is called, for every caller; a key the
CetiRun operator issued gets the 403 above for any request of its own to a
decision model.

A router's request to a decision model to classify a request is held to the
model's context. LiteLLM sends a jev classifier the caller's whole system
prompt and its latest user messages, however long they are;
Microsoft-Decision-1 refused a request over its 32,768 tokens with 422, and
the router then classified the request with its fallback instead, without an
error. Such a request is shortened to as many bytes as the model takes tokens,
less its questions and a reserve: the newest message stays whole where it
fits, the rest keeps its beginning and its end, and each change is logged. A
client's own call to the Decisions API is left as it is.

Error messages returned to callers no longer include LiteLLM's internal list of
deployments in cooldown: when no deployment of a model is available, LiteLLM's
message lists the IDs of every deployment in cooldown, of any model. The proxy
builds the response from the error after the failure hook runs, so the hook
removes the list from the error's message in place. The status (429), the
"Try again in N seconds" wording and the retry-after header, which LiteLLM
derives from the error, stay as they are.

A request refused because a budget is spent (LiteLLM's BudgetExceededError)
gets the Gateway's own message, replaced in place the same way. LiteLLM's,
"Budget has been exceeded! Key=<alias> (sk-...<last 4>) Current cost: ...,
Max budget: ...", showed the key's alias and the end of its secret, and said
neither whose budget it was nor what to do. The Gateway's names the budget
that is spent: the calling key's own, which is the Agent's for a key the
CetiRun operator issued, its team's, or another that applies to it. It gives
the amounts, when the key's own budget resets if it has a reset period, and
that a CetiRun administrator can raise the budget. The status
(budgetExceededStatusCode, 402 by default) and the error type budget_exceeded
stay. The message names no limit, quota, retry or wait: OpenClaw 2026.9.6
retries a 402 whose text reads like a periodic limit, as it retries a rate
limit, and Hermes 0.22.7 one that names a usage limit or a quota next to a
wait or a reset. Hermes shows the message; OpenClaw shows its own text for a
billing error instead, which the CetiRun OpenClaw image replaces with one about
the CetiRun budget (agents/openclaw/compat/apply-gateway-budget.mjs of the
runtime chart).

A provider that refuses the Gateway's own credentials for a deployment (LiteLLM's
AuthenticationError, HTTP 401) is answered with 502 and a CetiRun message
instead. A refusal of the calling user's own provider connection
(CallerCredentialAuthenticationError, for LiteLLM's per-user GitHub Copilot
sign-in) is about the caller, and keeps LiteLLM's 401 and message. The calling
key passed the Gateway's checks, so the provider's 401 is
not about it, but clients read a 401 as their own key being wrong: Hermes asks
the user to update an API key that the user cannot change. The message says that
the key is not the cause, and who can fix the credentials: a CetiRun
administrator for a shared model; for an Agent's GitHub Copilot route (through
its Copilot proxy), the owner by signing in to GitHub Copilot again. The error
carries the answer too, because LiteLLM's Anthropic Messages route answers from
the error and ignores what a failure hook returns. The provider's own message
goes to the Gateway's log. LiteLLM then keeps the deployment in cooldown for some
seconds and refuses requests for the model with a 429 that does not say why;
when the router's record of each such cooldown has the provider's 401, the
answer is the same 502. Its OpenAI error code, cetirun_provider_credentials, or
cetirun_copilot_credentials for an Agent's GitHub Copilot route, tells it from
other upstream failures: the CetiRun Agent images stop the turn at once for it,
OpenClaw with its own text for the code and Hermes with its own text and this
message in the details, where both would otherwise retry a 502 for minutes. It
says x-should-retry: false, which OpenAI's SDKs follow.

LiteLLM asks the upstream of an OpenAI-compatible deployment that has an
api_base, such as one with the provider openai or hosted_vllm, for the token
limits of its models every five minutes, and forgets them ten minutes after
the upstream last answered. When
the upstream refuses the Gateway's credentials or does not answer, the limits
fall back to LiteLLM's own table, at once in a replica that starts meanwhile.
The CetiRun operator puts the limits into each Agent's configuration, so it
restarted every Agent with the model, and again when the upstream answered.
The guard keeps the limits that an upstream advertised last for each deployment
while it does not answer. Each answer is an observation of the read of the
listing, between LiteLLM's request and the answer. The guard keeps the newest
observation in the Gateway's Redis, so that the replicas agree, and in the
replica for when Redis does not answer. A replica dates each of its reads once
by Redis's clock, with a round trip, in an epoch of the clock. A read is not
later than another when Redis's clock stepped since the replica's last round
trip before the request. A new epoch begins when Redis lost its data or its
clock went back, and an observation keeps the time of its read in it. At each
refresh it combines the observation in Redis with its own: the read that
certainly happened later wins, and of two reads that Redis's clock cannot order,
the smaller limit of each kind. It writes the result in place of the value that
it read. An answer without limits for the model, also an empty listing,
withdraws them, and the router stops serving them at once.

Encrypted reasoning without the Gateway's mark is removed from Responses API
requests while encrypted content affinity is on for the model. A client that
keeps no state on the provider, such as OpenClaw, sends every earlier
reasoning item back, encrypted by the deployment that produced it, which alone
can read it. With affinity on, LiteLLM marks each item it returns with that
deployment and routes or strips by the mark; an item without one, from before
affinity was turned on or from elsewhere, is forwarded as it is, and a
deployment of another provider account refuses the whole request (400
invalid_encrypted_content). The item keeps its readable summary, as LiteLLM
keeps it when it strips a marked item. Encrypted content a client shortened,
which no deployment can read, is removed the same way.

The mark is written in a form clients keep. LiteLLM writes it as
litellm_enc:<base64>;<content>; OpenClaw keeps encrypted reasoning only when
it looks like an opaque token (letters, digits, + / _ - and trailing =), and
otherwise stores it through its secret redaction, which shortens the
provider's gAAAA... content to 11 characters. Every following turn then sent
that back, the deployment refused it, and OpenClaw retried without its
reasoning. The guard replaces LiteLLM's two functions that write and read the
mark: it writes ctrnenc<hex of the deployment ID>x<content>, and reads both
forms, so items marked before the change still route. LiteLLM 1.108.3 calls
them by public names and keeps the private names of 1.105.6 as aliases, so
each name is replaced: with the private names alone, LiteLLM wrote its own form
again, and sent an item in the Gateway's form to the provider with the mark
(400 invalid_encrypted_content).

A request whose encrypted reasoning a deployment could not read (400
invalid_encrypted_content) does not go on to the model's fallbacks: their
deployments cannot read it either, so each fallback fails the same way, and
the client, which handles this error by sending the request again without the
reasoning, gets the first error instead of the last.

A GitHub Copilot model returns its reasoning items with a status, and a client
that keeps no state on the provider sends them back as they are. Azure OpenAI
refuses that field on a reasoning item (400 unknown_parameter
"input[n].status"), and an item ID longer than 64 characters, such as
Copilot's IDs for a Grok model's messages. A conversation that moved from a
Copilot model to an Azure deployment, by an auto router's tier or a failover,
failed there, although encrypted content affinity removed the reasoning's
encrypted content. The guard removes both from a request to an Azure OpenAI
deployment, and logs each change.

LiteLLM prices each request that an auto router answers against the most
expensive model of the router's hardest tier (proxy/spend_tracking/savings.py),
after the response. It names that model's provider with get_llm_provider. For
the github_copilot provider, the provider of a GitHub Copilot model whose
base_model is github_copilot/<id>, get_llm_provider asks GitHub for a token: in
the Gateway, which has none, it started GitHub's interactive device sign-in and
blocked the worker for about three minutes, until the liveness probe restarted
the container. LiteLLM's other callers take such a provider from the name
(declared_authenticating_provider). The guard replaces the savings module's
lookup with one that does the same, and asks get_llm_provider for every other
name.

A request to a model of the GPT-5 or GPT-6 series that reasons, asked for by
name or chosen by an auto router, loses its sampling parameters: temperature
other than 1, top_p, logprobs and top_logprobs. LiteLLM, the Gateway's for an
Azure, Azure AI Foundry or OpenAI deployment and the Copilot proxy's for a
Copilot route, refuses such a request with 400 unless the reasoning effort
resolves to none. Hermes sends its side tasks, such as a conversation title,
with temperature 0 to the model the user chose or to auto; with a reasoning
model each failed, out of the user's sight. LiteLLM's own rules decide, read
from LiteLLM, for the provider through which LiteLLM calls the deployment, the
model that it judges for the call and the effort that it sends. LiteLLM calls an
Azure AI Foundry deployment of a model that OpenAI's catalogue lists through
Azure, unless its api_base is Foundry's model inference endpoint; a stored
credential that the deployment names can give that api_base. On Chat
Completions: for Azure, the call's base_model, else the model; for OpenAI,
Foundry and a Copilot route, the model; the effort rounded to the levels that
the deployment declares, without what the call's additional_drop_params remove,
or the model's default effort for a level that LiteLLM drops with the call's
drop_params. On the Responses API, LiteLLM's mapper of that API for the provider
decides, by the name of the model and the reasoning object that LiteLLM sends
after the call's additional_drop_params; it refuses temperature and top_p, and
the reasoning of a model that does not reason, also when the call allows them,
unless the call's drop_params have LiteLLM drop them and put back what the call
allows. It sends the call's reasoning object, else its reasoning_effort, so the
guard keeps or removes both. A Responses API call that LiteLLM makes through Chat
Completions (use_chat_completions_api, or a provider without that API) is judged
as that call, and so is a Messages API call that LiteLLM sends through the
Responses API or Chat Completions. Each change is logged.

The parameters that a deployment refuses are removed just before LiteLLM calls
it, for each call, a retry or a fallback too, by that deployment alone: under a
model name whose deployments differ, a call keeps a parameter that its own
deployment takes. A deployment that does not reason loses the reasoning
parameters, by LiteLLM's own list of the parameters the model takes, unless the
levels that it declares (reasoning_effort_levels in its model_info) take the
effort: LiteLLM then sends it. A parameter that the call allows
(allowed_openai_params) stays where LiteLLM's check lets it through. A router's
call to a decision model is shortened there too. LiteLLM 1.110.1 gives the
filter of the deployments a copy of the request: what the guard removed there
still reached the deployment, and LiteLLM refused the request with 400.

A reasoning effort that the called deployment does not take is changed there,
in the Chat Completions form (reasoning_effort) and the Responses API form
(reasoning.effort), to one it takes: a stronger level, the weakest of those
that are at least as strong, or else its strongest, or for a deployment that
declares its levels as LiteLLM rounds it there (reasoning_effort_rounding); for
none, a model that cannot stop reasoning gets its weakest level. Removing none
instead, as LiteLLM's drop_params does, would have the model reason at its
default effort: more than the caller asked for. The guard sends that level also
with drop_params, and before it removes the effort of a model that does not
reason. A request without an effort keeps none. The guard judges the effort
that LiteLLM sends: not one that the call's additional_drop_params remove, and
on the Responses API the reasoning object's, else reasoning_effort, which
LiteLLM sends in its place; with a reasoning object that the guard removes, it
removes reasoning_effort too. What a deployment takes is the levels that its own
model_info lists (reasoning_effort_levels), none for an empty list, as LiteLLM
rounds by them; LiteLLM's router copies them to the price table's entry of the
model, where they are not another deployment's. Else it is LiteLLM's own answer
(resolve_supported_reasoning_efforts, which its /model_group/info shows): the
levels that the price table lists or marks for the model. A level that LiteLLM's
own check refuses for the call is not among them, unless the deployment
declares it: on Chat Completions by the rules that LiteLLM applies to the call
as for the sampling parameters, so Azure OpenAI takes none only from a model
that the price table marks for it, and max, which these rules leave to the
Responses API, only on a call that LiteLLM sends through that API; on the
Responses API by LiteLLM's mapper of that API, for the model name that the
Responses API dispatches, or else on the Chat Completions call through which
LiteLLM makes it. For an Agent's
GitHub Copilot route, it is the list GitHub gave the owner's sign-in for the
model, which the operator writes into the route's model info
(cetirun_reasoning_efforts), without a level that LiteLLM in the Agent's
Copilot proxy refuses for a model of the GPT-5 or GPT-6 series. The levels
differ between models and providers: Azure OpenAI's gpt-6-astra takes no none,
GitHub Copilot's Claude models take low to max, its Gemini models low to high.
A Copilot route without a list keeps the effort as sent. So does a deployment
whose levels LiteLLM does not know, unless LiteLLM's own check refuses the
level for the call: then the guard removes the effort, as LiteLLM's
drop_params would, and the model reasons at its default effort. Each change is
logged.
"""

import asyncio
import base64
import contextlib
import contextvars
import datetime
import hashlib
import importlib
import importlib.util
import inspect
import json
import math
import os
import re
import secrets
import sys
import time
from types import MappingProxyType

import litellm
from fastapi import HTTPException
from litellm._logging import verbose_logger, verbose_proxy_logger, verbose_router_logger
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import ProxyException, UserAPIKeyAuth

# A request body field that makes LiteLLM log that request's content.
DEBUG_PARAMETER = "litellm_request_debug"
# Request fields that change the Gateway's retries for that request.
RETRY_PARAMETERS = ("num_retries", "model_group_retry_policy")
REQUEST_PARAMETERS = (DEBUG_PARAMETER, *RETRY_PARAMETERS)
# Router settings LiteLLM merges into the request after the pre-call hooks:
# those of the key or its team, or the request body's own when neither has
# any (route_llm_request.py).
ROUTER_SETTINGS_OVERRIDE = "router_settings_override"
# The request fields that set or turn off a request's fallbacks, the key of a
# fallback list entry that applies to every model, and LiteLLM's model value
# for its complexity routers, under the prefix of all its auto routers.
FALLBACKS = "fallbacks"
DISABLE_FALLBACKS = "disable_fallbacks"
GENERIC_FALLBACK = "*"
AUTO_ROUTER_PREFIX = "auto_router/"
COMPLEXITY_ROUTER = "auto_router/complexity_router"
# LiteLLM's tiers, lowest first, and the tiers it takes a complexity router's
# default model from when the router names none (router.py), after the
# configuration's fallback_tier.
TIER_ORDER = ("NON_REASONING", "SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
DEFAULT_MODEL_TIERS = ("MEDIUM", "SIMPLE")

# The access groups the CetiRun operator gives each Agent's GitHub Copilot
# routes: this prefix and the Agent's UID.
COPILOT_GROUP_PREFIX = "cetirun-copilot-"
# A key the CetiRun operator issued holds access groups under this prefix only
# (shared models, model routers, the Agent's Copilot routes), or, with none,
# LiteLLM's no-access placeholder. The Gateway chart refuses model names under
# the prefix, so a key granted models by name never looks like one.
OPERATOR_GROUP_PREFIX = "cetirun-"
NO_MODELS = "no-default-models"
# Where the proxy puts the calling key on a request: chat completions use
# metadata, the Responses and Anthropic Messages APIs litellm_metadata.
METADATA_BUCKETS = ("litellm_metadata", "metadata")
CALLER_KEY = "user_api_key_auth"
# How LiteLLM marks the call an auto router makes to classify a request. The
# proxy removes the field from the metadata a client sends.
CALL_ORIGIN = "internal_call_origin"
CLASSIFIER_ORIGIN = "autorouter_classifier"
# Where the proxy keeps the request's logging object, which records the API the
# request came through as its call type, and the call types of LiteLLM's
# Decisions API, the only API a decision model answers.
LOGGING_OBJECT = "litellm_logging_obj"
DECISIONS_CALL_TYPES = frozenset(("adecisions", "decisions", "asystemone", "systemone"))
# The request fields that ask a model to reason: the Chat Completions form and
# the Responses API form. The providers whose support for them the guard does
# not look up: another LiteLLM proxy (an Agent's GitHub Copilot routes) knows
# its own models, and a provider that signs in on lookup would start a sign-in
# in the Gateway.
REASONING_PARAMETERS = ("reasoning_effort", "reasoning")
UNCHECKED_REASONING_PROVIDERS = frozenset(("litellm_proxy", "github_copilot", "chatgpt"))
# The proxy's module, which holds the live router. Read from sys.modules only:
# the callback never imports the proxy itself.
PROXY_SERVER_MODULE = "litellm.proxy.proxy_server"

# LiteLLM's message when no deployment of a model can take a request, and the
# list it appends: cooldown_list=['<deployment id>', ...].
NO_DEPLOYMENTS = "No deployments available"
COOLDOWN_LIST = re.compile(r",?\s*cooldown_list=\[[^\]]*\]")

# The budgets LiteLLM's BudgetExceededError names (entity_type) that the
# Gateway's message tells apart: the calling key's own and its team's.
KEY_BUDGET = "key"
TEAM_BUDGET = "team"

# The marks LiteLLM's encrypted content affinity puts on the items it returns:
# the producing deployment in the item's ID, and in its encrypted_content.
MARKED_ITEM_ID = "encitem_"
MARKED_CONTENT = "litellm_enc:"
# The Gateway's form of the mark in encrypted_content: this prefix, the
# deployment ID in lowercase hex, an x, then the provider's content. Only
# characters an opaque token may hold.
GATEWAY_MARK = "ctrnenc"
GATEWAY_MARK_FORM = re.compile(r"ctrnenc((?:[0-9a-f]{2})+)x(.+)", re.DOTALL)
# LiteLLM's functions that write and read the mark in encrypted_content
# (ResponsesAPIRequestUtils): the names LiteLLM 1.108.3 calls them by, then the
# names LiteLLM 1.105.6 calls them by, which 1.108.3 keeps as aliases.
MARK_WRITERS = ("wrap_encrypted_content_with_model_id", "_wrap_encrypted_content_with_model_id")
MARK_READERS = ("unwrap_encrypted_content_with_model_id", "_unwrap_encrypted_content_with_model_id")
# A client's shortened copy of a long value: kept start, ellipsis, kept end.
SHORTENED = "\u2026"
# LiteLLM's callback for encrypted content affinity, found by name so the
# check needs no import of LiteLLM's internals.
AFFINITY_CHECK = "EncryptedContentAffinityCheck"
# How a provider refuses encrypted reasoning it cannot read.
UNREADABLE_REASONING = ("invalid_encrypted_content", "could not be verified", "could not be decrypted")
# A field GitHub Copilot puts on the reasoning items it returns, which Azure
# OpenAI refuses on a reasoning item a request sends back (400,
# unknown_parameter "input[n].status"), and the longest item ID Azure OpenAI
# takes: Copilot's IDs for a Grok model's messages had 396 characters (400,
# "Invalid 'input[n].id': string too long").
REASONING_STATUS = "status"
AZURE_MAX_ITEM_ID = 64

# LiteLLM's module that prices an auto router's request against its savings
# baseline, and the module of its helper that names a provider that signs in
# to answer get_llm_provider (github_copilot, chatgpt) from the model name.
SAVINGS_MODULE = "litellm.proxy.spend_tracking.savings"
PROVIDER_LOGIC_MODULE = "litellm.litellm_core_utils.get_llm_provider_logic"

# Sampling parameters a model of the GPT-5 and GPT-6 series accepts only while
# its reasoning effort is none; LiteLLM refuses the request (400) otherwise,
# temperature only when it is not 1.
SAMPLING_PARAMETERS = ("temperature", "top_p", "logprobs", "top_logprobs")
# LiteLLM's modules with its rules for the GPT-5 and GPT-6 series, for OpenAI
# and for Azure: the name LiteLLM 1.110.1 gives them, then the earlier name.
REASONING_RULE_MODULES = ("gpt_reasoning_transformation", "gpt_5_transformation")
# The parameters that a call allows LiteLLM to send as they are, in the
# request or the deployment's litellm_params: LiteLLM's check of the parameters
# lets them through.
ALLOWED_PARAMETERS = "allowed_openai_params"
# The reasoning efforts in LiteLLM's order (REASONING_EFFORT): none, which stops
# a model from reasoning, then the levels by strength, the weakest first.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
EFFORT_STRENGTHS = REASONING_EFFORTS[1:]
# The effort that asks for the model's own default (LiteLLM's _DEFAULT_EFFORT):
# LiteLLM sends no effort for it to a deployment that declares its levels, also
# an empty list, and sends it as it is to one without a declaration.
DEFAULT_EFFORT = "default"
# LiteLLM's module that answers which reasoning efforts a deployment takes,
# reads those it declares in its model_info (reasoning_effort_levels), and
# resolves the effort of a call to the deployment with them; LiteLLM takes a
# declared effort that its price table does not mark for the model.
EFFORT_CAPABILITY_MODULE = "litellm.litellm_core_utils.reasoning_effort_capability"
# The model info of an Agent's GitHub Copilot route that lists the reasoning
# efforts GitHub takes for its model, which the operator writes from the model
# list that the owner's sign-in read.
COPILOT_REASONING_EFFORTS = "cetirun_reasoning_efforts"
# The reasoning efforts that a deployment declares in its model_info, and
# LiteLLM's module with its catalog as loaded (GetModelCostMap), without what
# its router copied onto an entry for the deployments of a model: a deployment's
# declaration among them, which counts for that deployment only.
DECLARED_EFFORTS = "reasoning_effort_levels"
# The marks of the reasoning efforts that LiteLLM's catalog gives a model one by
# one (supports_<level>_reasoning_effort); it takes medium and high from every
# model that reasons.
EFFORT_MARKS = tuple(f"supports_{level}_reasoning_effort" for level in ("none", "minimal", "low", "xhigh", "max"))
# The fields of a catalog entry that state which reasoning efforts its model takes: the marks and the declared levels.
LEVEL_FIELDS = (*EFFORT_MARKS, DECLARED_EFFORTS)
COST_MAP_MODULE = "litellm.litellm_core_utils.get_model_cost_map"
# LiteLLM's module that rounds a level onto the levels that a deployment
# declares (nearest_declared_reasoning_effort).
EFFORT_STRENGTH_MODULE = "litellm.litellm_core_utils.reasoning_effort_strength"
# LiteLLM's module that tells if it sends a Chat Completions call through its
# Responses API (responses_api_bridge_check), and the one that reads
# the reasoning summary that a call asks for (peek_reasoning_summary_aliases).
BRIDGE_CHECK_MODULE = "litellm.responses.bridge_check"
PARAM_HELPER_MODULE = "litellm.litellm_core_utils.model_param_helper"
# LiteLLM's module that builds the extra_body of a Chat Completions call
# (add_provider_specific_params_to_optional_params), and its module with the
# parameters of Chat Completions (DEFAULT_CHAT_COMPLETION_PARAM_VALUES).
OPTIONAL_PARAMS_MODULE = "litellm.utils"
CHAT_PARAMS_MODULE = "litellm.constants"
# The argument with which LiteLLM keeps on Chat Completions the call that it
# makes for a Responses API call through Chat Completions: that call does not
# go through its Responses API, whatever its answer above says.
SKIP_RESPONSES_BRIDGE = "_skip_responses_api_bridge"
# What the guard records for a reasoning_effort that it removes from a
# Responses API call with the reasoning object that LiteLLM would have sent in
# its place (send_taken_effort).
IN_PLACE_OF_REASONING = "in place of reasoning"
# What it records for an effort of none that it removes from a Chat Completions
# call, where a level in its place would have LiteLLM send the call through its
# Responses API, which the deployment may not serve (send_taken_effort).
KEPT_ON_CHAT = "kept on Chat Completions"
# The reasoning_effort of a call's extra_body, as the guard names it: LiteLLM
# sends it on a Chat Completions call as it is, and the OpenAI SDK merges it
# over a reasoning_effort at the top (requested_levels).
EXTRA_BODY_EFFORT = "extra_body.reasoning_effort"
# The reasoning object of a Responses API call's extra_body, as the guard names
# it: LiteLLM's Responses API lays the extra_body over the request that it
# built, so this object replaces the call's own on the wire (requested_levels).
EXTRA_BODY_REASONING = "extra_body.reasoning"
# Why a default effort in a Responses API call's extra_body would not reach the
# provider in the call's own reasoning, which goes through LiteLLM's mapper and
# the call's drops, as the extra_body does not (default_reasoning_lost).
DROPS_LOSE_REASONING = "the call's additional_drop_params"
MAPPER_LOSES_REASONING = "LiteLLM's mapper, which takes no reasoning for the model"
# The fields that hold a reasoning object of the Responses API, which keeps its
# other settings, such as the summary, when its effort goes.
REASONING_OBJECTS = frozenset(("reasoning", EXTRA_BODY_REASONING))
# The names of a reasoning summary that LiteLLM's bridge to its Responses API
# reads (peek_reasoning_summary_aliases). They are not OpenAI parameters of Chat
# Completions, so LiteLLM packs a call's own into its extra_body for OpenAI,
# Azure and Azure AI Foundry before the call's additional_drop_params apply.
SUMMARY_ALIASES = ("reasoningSummary", "reasoning_summary")
# LiteLLM's module with its rules for the GPT-5 and GPT-6 series on Azure AI
# Foundry (AzureAIGPT5Config): OpenAI's rules, which read the price table's
# azure_ai/ row of a model where the table has one.
FOUNDRY_RULES_MODULE = "litellm.llms.azure_ai.chat.transformation"
# The providers for which the guard reads LiteLLM's own list of the parameters
# that it takes for a model.
LISTED_PROVIDERS = frozenset(("openai", "azure", "azure_ai"))
# The call types of LiteLLM's Responses API. LiteLLM maps the parameters of
# such a call with the provider's configuration of that API, and those of any
# other call as a Chat Completions call.
RESPONSES_CALL_TYPES = frozenset(("aresponses", "responses"))
# The call type of a connection to a provider's native Responses WebSocket
# (CallTypes.aresponses_websocket), and LiteLLM's function, in
# RESPONSES_MAIN_MODULE, that builds the deployment's defaults for the
# connection's turns. LiteLLM runs the deployment hook when the connection
# opens, with those defaults, and fills them into each turn's response.create
# frame where the frame sets none (ResponsesWebSocketRequestDefaults); it sends
# the frame to the provider without its mapper.
RESPONSES_WEBSOCKET_CALL_TYPES = frozenset(("_aresponses_websocket",))
WEBSOCKET_DEFAULTS = "_build_responses_websocket_request_defaults"
# LiteLLM's module that fills those defaults into each turn
# (ResponsesWebSocketStreaming._with_request_defaults).
RESPONSES_STREAMING_MODULE = "litellm.responses.streaming_iterator"
# The sampling parameters that LiteLLM's mapper of the Responses API refuses
# while a model of the GPT-5 or GPT-6 series reasons.
RESPONSES_SAMPLING_PARAMETERS = ("temperature", "top_p")
# LiteLLM's modules that pick a provider's configuration of the Responses API
# for a call, or make the call through Chat Completions instead
# (will_bridge_to_chat_completions), and map the parameters of a call with a
# configuration (_provider_mapped_params).
RESPONSES_MAIN_MODULE = "litellm.responses.main"
RESPONSES_UTILS_MODULE = "litellm.responses.utils"
# The litellm_params of a deployment that make LiteLLM call Chat Completions for
# a Responses API call, and what responses_route answers for such a call.
USE_CHAT_COMPLETIONS = "use_chat_completions_api"
CHAT_COMPLETIONS = "chat_completions"
# The parameters that a call has LiteLLM remove before it maps the call's
# parameters (additional_drop_params): names, and paths into a parameter such
# as reasoning.effort; and LiteLLM's module that deletes such a path
# (delete_nested_value).
ADDITIONAL_DROPS = "additional_drop_params"
NESTED_PATHS_MODULE = "litellm.litellm_core_utils.dot_notation_indexing"
# The call types of LiteLLM's Messages API, its module that tells to which API
# it sends such a call (messages_target), and the targets that translate it.
MESSAGES_CALL_TYPES = frozenset(("aanthropic_messages", "anthropic_messages"))
MESSAGES_DISPATCH_MODULE = "litellm.messages.dispatch"
TRANSLATED_MESSAGES = frozenset((CHAT_COMPLETIONS, "responses"))
# The argument of a call that names a stored credential (litellm_credential_name), LiteLLM's module that finds such a
# credential (CredentialAccessor), and its module that fills a call's arguments from it (with_named_credential).
CREDENTIAL_NAME = "litellm_credential_name"
CREDENTIAL_ACCESSOR_MODULE = "litellm.litellm_core_utils.credential_accessor"
NAMED_CREDENTIAL_MODULE = "litellm.utils"
# Where an auto router records its choice on a request, with its own name.
ROUTING_DECISION = "routing_decision"
ROUTER_NAME = "router_model_name"
# The model of the tier that the router chose, in its routing decision, and the
# model name that the router records for each call.
ROUTED_MODEL = "routed_model"
MODEL_GROUP = "model_group"
# The modes of a model Agents can hold a conversation with; a deployment without one counts.
CHAT_MODES = (None, "", "chat", "completion", "responses")

# The line LiteLLM's complexity router writes before the newest user message in
# the request it sends a classifier, last; the caller's system prompt, earlier
# user messages and the conversation's length come before it
# (complexity_router.py, _build_classifier_user_payload).
CLASSIFY_MARKER = "\nClassify this message:\n"
# Microsoft-Decision-1's context in tokens, for a decision model whose
# deployments state none in model_info.max_input_tokens. It refuses a longer
# request with 422: "invalid model request: Question prompt exceeds the
# 32768-token context limit including the decision token".
DECISION_CONTEXT_TOKENS = 32768
# Bytes left for the service's own template around the request and for the
# decision token, and the fewest bytes a request is shortened to.
DECISION_RESERVE_BYTES = 512
DECISION_MINIMUM_BYTES = 1024
# LiteLLM quotes a long message by its beginning and its end, 30% and 70% of
# the room (complexity_router.py, _truncate); the guard splits the same way.
HEAD_SHARE = 0.3
ELISION = "\n[...]\n"
# What a shortened request keeps, for the warning.
KEPT_NEWEST = "the newest message whole and the beginning and the end of the rest"
KEPT_BOTH_ENDS = "the beginning and the end of the newest message and of the rest"
KEPT_REQUEST_ENDS = "the beginning and the end of the request"


def mark_encrypted_content(encrypted_content, model_id):
    """encrypted_content with the producing deployment's ID, in the Gateway's form."""
    return f"{GATEWAY_MARK}{str(model_id).encode('utf-8').hex()}x{encrypted_content}"


def read_marked_content(content, legacy=None):
    """(deployment ID or None, provider content) of encrypted_content in either form of the mark.

    legacy reads LiteLLM's own litellm_enc: form; without it that form is
    returned unread.
    """
    if isinstance(content, str) and content.startswith(GATEWAY_MARK):
        match = GATEWAY_MARK_FORM.fullmatch(content)
        if match:
            try:
                return bytes.fromhex(match.group(1)).decode("utf-8"), match.group(2)
            except ValueError:
                pass
        return None, content
    if legacy is not None:
        return legacy(content)
    return None, content


def install_mark_form():
    """Make LiteLLM write the Gateway's form of the mark and read both forms.

    Each name that ResponsesAPIRequestUtils has for the two functions is replaced: LiteLLM 1.108.3 calls
    them by the public names and keeps the private names as aliases, and LiteLLM 1.105.6 has only the
    private names.
    """
    try:
        from litellm.responses.utils import ResponsesAPIRequestUtils
    except Exception:  # noqa: BLE001
        return False
    writers = [name for name in MARK_WRITERS if name in ResponsesAPIRequestUtils.__dict__]
    readers = [name for name in MARK_READERS if name in ResponsesAPIRequestUtils.__dict__]
    if not writers or not readers:
        return False
    current = ResponsesAPIRequestUtils.__dict__[readers[0]]
    legacy = getattr(current, "__func__", current)
    if getattr(legacy, "cetirun_mark_form", False):
        return True

    def unwrap(wrapped_content):
        return read_marked_content(wrapped_content, legacy)

    unwrap.cetirun_mark_form = True
    for name in writers:
        setattr(ResponsesAPIRequestUtils, name, staticmethod(mark_encrypted_content))
    for name in readers:
        setattr(ResponsesAPIRequestUtils, name, staticmethod(unwrap))
    return True


FAILOVER_EXCLUDED = "_excluded_deployment_ids"


def deployment_id(raw_deployment):
    """The ID of a deployment, a model_list entry or a router's record of one, or None. The affinity failover
    filter and the discovery of each deployment's limits both use it."""
    info = field_of(raw_deployment, "model_info")
    model_id = field_of(info, "id") if info is not None else None
    return model_id if isinstance(model_id, str) and model_id else None


def install_failover_past_affinity():
    """Let a request's failover leave the deployment that key affinity kept it on.

    LiteLLM 1.105.6, like 1.105.1, runs its deployment-affinity filter before
    it removes the deployments a weighted failover already tried. A key kept on
    a deployment that fails is narrowed to that deployment, which the exclusion
    then removes: no deployment is left, so the failover is not attempted and
    the key's requests fail until the deployment is in cooldown. Here the
    filter is given the deployments the failover may still use, so a kept
    deployment that already failed this request is not chosen again and
    affinity applies among the others.
    """
    try:
        from litellm.router_utils.pre_call_checks.deployment_affinity_check import DeploymentAffinityCheck
    except Exception:  # noqa: BLE001
        return False
    current = DeploymentAffinityCheck.__dict__.get("async_filter_deployments")
    if current is None or getattr(current, "cetirun_failover", False):
        return current is not None

    async def async_filter_deployments(self, model, healthy_deployments, messages, request_kwargs=None,
                                       parent_otel_span=None):
        excluded = (request_kwargs or {}).get(FAILOVER_EXCLUDED)
        if excluded and isinstance(healthy_deployments, list):
            excluded = set(excluded)
            healthy_deployments = [d for d in healthy_deployments if deployment_id(d) not in excluded]
        return await current(self, model, healthy_deployments, messages, request_kwargs=request_kwargs,
                             parent_otel_span=parent_otel_span)

    async_filter_deployments.cetirun_failover = True
    async_filter_deployments.cetirun_original = current
    DeploymentAffinityCheck.async_filter_deployments = async_filter_deployments
    return True


# The internal names the CetiRun operator registers a Team's routers under.
TEAM_ROUTER_PREFIX = "cetirun-router-"
LISTING_MODULE = "litellm.proxy.common_utils.model_listing_utils"


def without_aliased_routers(entries):
    """The (listed name, model) rows of a model listing without a Team router's internal name where the
    caller's alias lists the router."""
    aliased = {model for listed, model in entries
               if listed != model and isinstance(model, str) and model.startswith(TEAM_ROUTER_PREFIX)}
    return tuple(entry for entry in entries if not (entry[0] == entry[1] and entry[0] in aliased))


def install_router_alias_listing():
    """List a Team's router that a key reaches under an alias only under the alias.

    The CetiRun operator gives an Agent's key an alias for each Team router the Agent may use: the router's
    name for its internal name, cetirun-router-<hash>. LiteLLM lists a key alias next to its target in
    GET /v1/models, so the router was listed twice, once under a name that means nothing to the Agent's
    owner. LiteLLM's alias_listing_entries, which adds the aliases' rows, is replaced by one that then
    leaves the internal name out. The replacement passes on every argument it gets: LiteLLM 1.108.3 added
    a third one, and a replacement that took only the two of LiteLLM 1.105.6 failed every GET /v1/models
    with 500. The proxy module imports the function by name, so it is replaced there too when the proxy
    is already loaded. A lookup of the internal name still answers.
    """
    try:
        listing = importlib.import_module(LISTING_MODULE)
    except Exception:  # noqa: BLE001
        return False
    current = getattr(listing, "alias_listing_entries", None)
    if current is None:
        return False
    if not getattr(current, "cetirun_router_aliases", False):
        original = current

        def alias_listing_entries(entries, aliases, *args, **kwargs):
            return without_aliased_routers(original(entries, aliases, *args, **kwargs))

        alias_listing_entries.cetirun_router_aliases = True
        alias_listing_entries.cetirun_original = original
        listing.alias_listing_entries = alias_listing_entries
        current = alias_listing_entries
    proxy = sys.modules.get(PROXY_SERVER_MODULE)
    if proxy is not None and getattr(proxy, "alias_listing_entries", current) is not current:
        proxy.alias_listing_entries = current
    return True


def install_savings_provider_lookup():
    """Name the provider of an auto router's savings baseline without signing in to it.

    After each request an auto router answers, LiteLLM 1.105.6 prices the request
    against the most expensive model of the router's hardest tier. Its
    _resolve_model names that model's provider with get_llm_provider, which, for
    github_copilot, asks GitHub for a token: in the Gateway, which has none, that
    started the interactive device sign-in and blocked the worker for minutes.
    The replacement answers a provider that signs in from the model name, as
    LiteLLM's other callers do (declared_authenticating_provider); every other
    name still goes to LiteLLM's own lookup. The savings module calls the
    function through its module global, so replacing that global is enough.
    """
    try:
        savings = importlib.import_module(SAVINGS_MODULE)
        declared_provider = importlib.import_module(PROVIDER_LOGIC_MODULE).declared_authenticating_provider
    except Exception:  # noqa: BLE001
        return False
    current = getattr(savings, "_resolve_model", None)
    identity = getattr(savings, "_ModelIdentity", None)
    if current is None or identity is None:
        return False
    if getattr(current, "cetirun_declared_provider", False):
        return True
    original = current

    def _resolve_model(model, custom_llm_provider):
        provider = declared_provider(model, custom_llm_provider) if isinstance(model, str) and model else None
        if provider is None:
            return original(model, custom_llm_provider)
        return identity(model=model.removeprefix(f"{provider}/"), provider=provider)

    _resolve_model.cetirun_declared_provider = True
    _resolve_model.cetirun_original = original
    savings._resolve_model = _resolve_model
    return True


# LiteLLM's module that asks an OpenAI-compatible upstream for the token limits of its models, the key under
# which it keeps the upstream's last listing in its cache (get_openai_compatible_model_info), and the router
# registry's module and method that ask it for each deployment.
UPSTREAM_INFO_MODULE = "litellm.llms.openai_like.model_info"
UPSTREAM_LISTING_KEY = "upstream_model_info:"
UPSTREAM_REGISTRY_MODULE = "litellm.router_rust.surface.registry"
UPSTREAM_REFRESH = "_arefresh_deployment_model_info"
# LiteLLM's module whose lookup reads the limits of a model in its catalog (catalog_limits).
CATALOG_MODULE = "litellm.utils"
# The function of that module that resolves the credential of a deployment, which the registry's refresh imports by
# name before its lookup (install_kept_upstream_limits), and the header in which the lookup sends the credential.
CREDENTIAL_RESOLVER = "aresolve_api_key_secret_reference"
CREDENTIAL_HEADER = "authorization"
# The key of a deployment's newest observation in the Gateway's Redis: this prefix and a hash of the
# deployment's ID, the upstream's models URL, the model, and the headers of the request for the listing but the
# credential (upstream_limits_key). An observation is an answer of the upstream: the
# limits that it advertised for the model, or none, an ID of the read, two times of Redis's clock between which
# the read happened, the epoch of Redis's clock that dated it, and whether it was dated late. Redis keeps it until
# 30 days after the earlier time. The braces put the guard's keys into one slot of a Redis cluster, so that one
# script can use a deployment's key and UPSTREAM_CLOCK_KEY together.
UPSTREAM_LIMITS_KEY = "cetirun:{upstream-limits}:"
UPSTREAM_LIMITS_TTL = 30 * 24 * 3600
# The epoch of Redis's clock: its ID, and the latest time of Redis's clock that the guard's script saw.
UPSTREAM_CLOCK_KEY = UPSTREAM_LIMITS_KEY + "clock"
# How long the guard waits for Redis before it uses this replica's observation.
UPSTREAM_REDIS_TIMEOUT = 5
# How long the guard remembers when LiteLLM read each upstream listing: longer than LiteLLM keeps one (300 s).
UPSTREAM_LISTING_MEMORY = 900
# How often a replica writes to Redis when other replicas wrote between its read and its write. Redis answers a
# write that it does not take with its value, which the replica takes as its next read.
UPSTREAM_WRITE_ATTEMPTS = 3
# Reads a deployment's observation in Redis, or writes one in place of the value that the replica read, in one
# step: Redis does not take the new value when its value changed since that read. The replicas decide what to
# write (combined); the script only makes the replacement atomic. Each call also keeps the epoch of Redis's
# clock, in which the times of Redis's clock can order reads: a new epoch begins when Redis has none, for example
# after it lost its data, and when Redis's clock went back behind the latest time that a call saw. The epoch's ID
# is the time of Redis's clock when it began. The script returns the value that Redis has afterwards, Redis's time
# in milliseconds, what Redis did ('read'; 'stored'; 'changed', its value changed since the replica read it; or
# 'expired', the read of the new observation is older than Redis keeps one), and the epoch. KEYS are the key and
# UPSTREAM_CLOCK_KEY; ARGV holds the new value ('' to read), the value that the replica read ('' for none), the
# earlier time of the new observation's read in milliseconds, and the time to keep an observation and the epoch,
# in seconds.
UPSTREAM_LIMITS_SCRIPT = """
if redis.replicate_commands then pcall(redis.replicate_commands) end
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local keep = tonumber(ARGV[4])
local epoch, latest = string.match(redis.call('GET', KEYS[2]) or '', '^(%d+):(%d+)$')
if not epoch or now < tonumber(latest) then
  epoch, latest = tostring(now), now
end
redis.call('SET', KEYS[2], epoch .. ':' .. tostring(math.max(tonumber(latest), now)), 'EX', keep)
local current = redis.call('GET', KEYS[1])
local function answer(value, verdict)
  return {value or false, tostring(now), verdict, epoch}
end
if ARGV[1] == '' then
  return answer(current, 'read')
end
if (current or '') ~= ARGV[2] then
  return answer(current, 'changed')
end
local ttl = math.min(keep, keep - math.floor((now - tonumber(ARGV[3])) / 1000))
if ttl < 1 then
  return answer(current, 'expired')
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ttl)
return answer(ARGV[1], 'stored')
"""
# How far ahead of Redis's time an observation of the current epoch of Redis's clock can be dated: by a call that
# ran after the one that a replica waited for. An observation of another epoch can be dated further ahead, after
# Redis's clock went back; its times do not order it against a read of the current epoch (follows).
UPSTREAM_AHEAD_MS = 60000
# How soon after a read the round trip that dates it must start, in seconds of this replica's clock. A read that
# Redis did not date in time, because Redis did not answer, is not ordered by its times: a step of Redis's clock in
# between could make it look newer or older than it is (date_read).
UPSTREAM_PROMPT_DATING = 5
# How fast Redis's clock and this replica's clock can run apart, as a share of the time: a thousand parts per
# million. Two clocks that ntpd slews, each by at most 500, run apart no faster. Between two round trips to Redis, a
# larger change of the difference of the two clocks is a step of Redis's clock, or a faster slew, across which
# Redis's times do not order reads (steady_offsets). UPSTREAM_CLOCK_SLACK_MS adds the rounding of Redis's time to
# whole milliseconds.
UPSTREAM_CLOCK_RATE = 0.001
UPSTREAM_CLOCK_SLACK_MS = 1
# The deployment whose limits the router refreshes, in the task that refreshes them: its ID, its entry of the
# router's model list, whether the newest observation of it has no limits, and the error with which LiteLLM could not
# resolve its credential, if it could not.
REFRESHING_DEPLOYMENT = contextvars.ContextVar("cetirun_refreshing_deployment", default=None)
# The kinds of token limits that LiteLLM reads from an upstream's listing.
UPSTREAM_LIMIT_KINDS = ("max_tokens", "max_input_tokens", "max_output_tokens")
# This replica's newest observation of each deployment, LiteLLM's last read of each upstream listing
# (UpstreamRead), the ID of the read whose answer each deployment took last, and the deployments whose last
# request failed. A lookup that LiteLLM answers again from a listing whose read a deployment took is no new
# observation of it: the upstream was not asked, and the observation of that read is already in what the replica
# knows, also when a merge in Redis gave it another ID.
KEPT_UPSTREAM_LIMITS = {}
UPSTREAM_LISTINGS = {}
TAKEN_READS = {}
FAILED_UPSTREAMS = set()
# The lock of each listing that lookups of this replica hold or wait for, with its event loop and the number of
# those lookups (listing_lock).
UPSTREAM_LISTING_LOCKS = {}
# This replica's clock. It measures time only in this replica: when LiteLLM sent the request for a listing and
# when it received the listing, and the round trips to Redis, with which Redis's clock dates the reads.
clock = time.monotonic
LAST_READ = [float("-inf")]
# This replica's latest round trip to Redis that answered: the times of this replica's clock before and after it,
# Redis's time, and the epoch of Redis's clock. A read keeps the one before its request as its reference.
LAST_CALL = [None]


def upstream_limits_key(module, deployment, api_base, model, headers):
    """The key of a deployment's kept limits. The deployment's ID scopes them: two deployments with one upstream URL
    and model can have other credentials, and so other limits. The headers of the request for the listing scope them
    too, but the credential (CREDENTIAL_HEADER): an entry that replaced another of the same ID, URL, and model with
    other routing headers asks the upstream another question. So an answer to the old headers never reaches its
    limits: neither one that reaches Redis after the router replaced the old entry, nor one of a replica that still
    runs the old entry during a rollout. Without the credential, a rotated key keeps the limits while the ID stays:
    an ID that model_info sets, or that the chart sets with operatorIntegration from the model's entry in the values,
    which names the key's variable, not its value. An ID that LiteLLM derives hashes the resolved key, so on a
    standalone Gateway only a model_info.id keeps the limits through a rotation. Neither the key nor the value holds a
    credential."""
    url = module.add_path_to_api_base(api_base, "/v1/models")
    asked = sorted([name.lower(), value] for name, value in headers.items() if name.lower() != CREDENTIAL_HEADER)
    return UPSTREAM_LIMITS_KEY + hashlib.sha256(json.dumps([deployment, url, model, asked]).encode("utf-8")).hexdigest()


def upstream_listing_key(module, api_base, headers):
    """The key under which LiteLLM keeps an upstream's listing: the models URL and the request's headers."""
    url = module.add_path_to_api_base(api_base, "/v1/models")
    return UPSTREAM_LISTING_KEY + hashlib.sha256(json.dumps((url, sorted(headers.items()))).encode()).hexdigest()


@contextlib.asynccontextmanager
async def listing_lock(listing):
    """Hold the lock of a listing in the running event loop. LiteLLM's refresh looks up the deployments of a replica
    at once, and a lookup asks the upstream when LiteLLM keeps no listing for its URL and headers: so each deployment
    of one listing sent its own request and took the answer of its own read. A later answer from LiteLLM's cache,
    which keeps the listing of the read that ended last, was then a new observation for the other deployments, of a
    read that overlaps their own. A lookup of a listing that another lookup reads waits for that read now, and gets
    the answer that LiteLLM keeps from it: the deployments of one listing take one read. The table keeps the lock of
    a listing while lookups hold it or wait for it, and lets it go with the last of them: a rotated credential or
    another routing header gives a deployment another listing, and the lock of the old listing does not stay, nor
    does its event loop."""
    loop = asyncio.get_running_loop()
    held = UPSTREAM_LISTING_LOCKS.get(listing)
    if held is None or held[0] is not loop:
        held = UPSTREAM_LISTING_LOCKS[listing] = [loop, asyncio.Lock(), 0]
    held[2] += 1
    try:
        async with held[1]:
            yield
    finally:
        held[2] -= 1
        if not held[2] and UPSTREAM_LISTING_LOCKS.get(listing) is held:
            del UPSTREAM_LISTING_LOCKS[listing]


def read_time():
    """A time of this replica's clock for an event of a read of an upstream's listing, its request or its answer,
    after each earlier such event."""
    now = clock()
    if now <= LAST_READ[0]:
        now = LAST_READ[0] + 1e-6
    LAST_READ[0] = now
    return now


class ObservedClient:
    """The HTTP client of one lookup of an upstream's models. It records whether LiteLLM asked the upstream,
    or answered from the listing it keeps, when it sent the request, this replica's last round trip to Redis before
    it, and whether the upstream answered with a listing: a successful status and a body that LiteLLM reads as a
    listing and that has the list of models, data, also an empty one. LiteLLM also reads a body without that list,
    such as {}, as an empty listing, but such a body does not say that the upstream has no models: it is no answer,
    and the limits that the upstream advertised last stay."""

    def __init__(self, client, module):
        self.client, self.module = client, module
        self.asked = self.answered = False
        self.sent = self.reference = None

    async def get(self, *args, **kwargs):
        self.asked, self.sent, self.reference = True, read_time(), LAST_CALL[0]
        response = await self.client.get(*args, **kwargs)
        try:
            response.raise_for_status()
            self.module._ModelList.model_validate_json(response.content)
            self.answered = isinstance(json.loads(response.content).get("data"), list)
        except Exception:  # noqa: BLE001  # LiteLLM keeps an empty listing for this answer
            pass
        return response

    def __getattr__(self, name):
        return getattr(self.client, name)


class UpstreamRead:
    """One read of an upstream's listing by LiteLLM. A listing that LiteLLM keeps can answer the lookups of several
    deployments: their observations are of this read, and each keeps it. The read has the times of this replica's
    clock when LiteLLM sent its request and received the answer (seen), whether the upstream answered with a
    listing, an ID, and this replica's last round trip to Redis before the request (reference). The first round trip
    that dates one of its observations dates the read (date_read): the read keeps the times of Redis's clock,
    whether the dating was late, and its epoch (dating), so that every observation of the read has the same."""

    __slots__ = ("seen", "answered", "id", "reference", "dating")

    def __init__(self, seen, answered, reference):
        self.seen, self.answered, self.reference = seen, answered, reference
        self.id, self.dating = secrets.token_hex(8), None


def remember_listing(listing, answered, sent, reference):
    """Record that LiteLLM read an upstream's listing between sending its request, at the time sent, and now, with
    the round trip to Redis before the request (reference). The upstream answered at an unknown time in between, so
    two reads whose times overlap cannot be ordered. A later lookup that LiteLLM answers from the listing it keeps
    is the same read: an observation of these times, not a newer one. The read replaces the listing's earlier read.
    A listing that this replica has not read before also makes it forget the listings that LiteLLM no longer
    reads, for example after a change of their requests' headers."""
    received = read_time()
    if listing not in UPSTREAM_LISTINGS:
        for key in [key for key, read in UPSTREAM_LISTINGS.items()
                    if read.seen[1] < received - UPSTREAM_LISTING_MEMORY]:
            del UPSTREAM_LISTINGS[key]
    UPSTREAM_LISTINGS[listing] = UpstreamRead((min(sent, received), received), answered, reference)


def token_limits(value):
    """The token limits in a stored value, or None for anything else."""
    if not isinstance(value, dict) or not value:
        return None
    if not all(isinstance(name, str) and isinstance(limit, int) and not isinstance(limit, bool) and limit > 0
               for name, limit in value.items()):
        return None
    return dict(value)


def live_observation(observation):
    """This replica's observation, or None when it has none or the observation is older than Redis keeps one."""
    if observation is None or clock() - observation["seen"][0] >= UPSTREAM_LIMITS_TTL:
        return None
    return observation


def current_read(read, now_ms, current):
    """Whether two times of Redis's clock date a read that Redis keeps now: within the 30 days that it keeps an
    observation; and, when the current epoch of Redis's clock dated it, not later than Redis's time now_ms, give
    or take UPSTREAM_AHEAD_MS. The same bounds hold for an observation in Redis and for this replica's copy."""
    return (now_ms - UPSTREAM_LIMITS_TTL * 1000 < read[0] <= read[1]
            and (not current or read[1] <= now_ms + UPSTREAM_AHEAD_MS))


def stored_observation(value, now_ms, epoch, sent, received):
    """The observation in a value of Redis, or None when it is none. Its read happened between two times of
    Redis's clock, which it keeps as observed_ms, with the epoch of the clock that dated it and whether the dating
    was late. Redis's time now_ms, of the epoch epoch, fell between the times sent and received of this replica's
    clock: so the read happened between two times of this replica's clock, which it keeps as seen."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    try:
        stored = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(stored, dict):
        return None
    etag, read, limits = stored.get("etag"), stored.get("observed_ms"), stored.get("limits")
    dated, late = stored.get("epoch"), stored.get("late")
    if (not isinstance(etag, str) or not etag or not isinstance(read, list) or len(read) != 2
            or not all(isinstance(time_, (int, float)) and not isinstance(time_, bool) and math.isfinite(time_)
                       for time_ in read)
            or not isinstance(dated, str) or not (dated.isascii() and dated.isdigit()) or not isinstance(late, bool)
            or not current_read(read, now_ms, dated == epoch)):
        return None
    if limits is not None:
        limits = token_limits(limits)
        if limits is None:
            return None
    return {"limits": limits, "etag": etag, "observed_ms": (read[0], read[1]), "epoch": dated, "late": late,
            "seen": (sent - (now_ms - read[0]) / 1000, received - (now_ms - read[1]) / 1000)}


def stored_value(observation):
    """An observation as Redis keeps it."""
    return json.dumps({"limits": observation["limits"], "etag": observation["etag"],
                       "observed_ms": list(observation["observed_ms"]), "epoch": observation["epoch"],
                       "late": observation["late"]})


def same_observation(one, other):
    """Whether two observations are the same, with the same times."""
    return all(one[field] == other[field] for field in ("etag", "limits", "observed_ms", "epoch", "late"))


def smaller_limits(one, other, fallback=None):
    """The smaller limit of each kind of two observations' limits, or None when the result has none. An observation
    that does not have a kind of limit has the one that LiteLLM falls back to for the deployment (fallback: of its
    catalog, table_limits), or no limit when LiteLLM has none either. When that fallback is the smaller limit
    of a kind, the result does not have the kind either, so LiteLLM falls back to it as it does for the read that
    left the kind out."""
    one, other, fallback = one or {}, other or {}, fallback or {}
    limits = {}
    for name in set(one) | set(other):
        default = fallback.get(name)
        smallest = min(limit for limit in (one.get(name, default), other.get(name, default)) if limit is not None)
        if (name in one and name in other) or default is None or smallest < default:
            limits[name] = smallest
    return limits or None


def merged_etag(one, other, limits):
    """The read ID of an observation with the smaller limits of two: the ID of the one whose limits they are, or
    else an ID of both."""
    if limits == one["limits"]:
        return one["etag"]
    if limits == other["limits"]:
        return other["etag"]
    return hashlib.sha256("\n".join(sorted((one["etag"], other["etag"]))).encode("utf-8")).hexdigest()[:16]


def follows(earlier, later):
    """Whether the read of an observation certainly happened after the read of another, by Redis's clock: one epoch
    of the clock dated both, the later read began after the earlier one ended, and the later one was dated in time,
    so that no step of the clock between its read and its dating can have made it look later. The times of two
    epochs do not order two reads: a new epoch begins after Redis's clock went back, or with a clock that Redis
    lost."""
    return (not later["late"] and earlier["epoch"] == later["epoch"]
            and earlier["observed_ms"][1] < later["observed_ms"][0])


def in_epoch(observation, now_ms, epoch, received):
    """An observation as one of the current epoch epoch of Redis's clock. The read of an observation of another
    epoch happened before Redis's time now_ms of this exchange, which it got at the time received of this replica's
    clock: the observation ends at now_ms, and it is late, so that a read that began after this exchange follows
    it, and no read before. It keeps its age: it begins as long before now_ms as its read began before received by
    this replica's clock, so Redis keeps it no longer than 30 days from its read; or None when that is longer
    ago."""
    if observation is None or observation["epoch"] == epoch:
        return observation
    began = min(observation["seen"][0], received)
    first = now_ms - math.ceil((received - began) * 1000)
    if first <= now_ms - UPSTREAM_LIMITS_TTL * 1000:
        return None
    return dict(observation, observed_ms=(first, now_ms), seen=(began, received), epoch=epoch, late=True)


def combined(shared, local, now_ms, epoch, received, fallback=None):
    """The newest that this replica knows of a deployment's limits, from the observation in Redis and its own,
    both dated by Redis's clock, as an observation of the current epoch epoch (in_epoch): the observation of the
    read that certainly happened later (follows). Otherwise an observation with the smaller limit of each kind
    (smaller_limits, with LiteLLM's fallback), which only a read that certainly happened after it replaces. It
    runs from the later of their starts to the later of their ends: no limit of it is larger than the read that
    began later advertised, and a read that ended before that start is older than that read, so the observation
    can replace it; Redis keeps it 30 days from that start. It is late when either was. Observations of two epochs
    are first taken into the current one, so the smaller limit of each kind counts until a read after this
    exchange."""
    if shared is not None and local is not None and shared["epoch"] != local["epoch"]:
        shared, local = (in_epoch(observation, now_ms, epoch, received) for observation in (shared, local))
    if shared is None or local is None:
        newest = local if shared is None else shared
    elif follows(local, shared):
        newest = shared
    elif follows(shared, local):
        newest = local
    else:
        limits, both = smaller_limits(shared["limits"], local["limits"], fallback), (shared, local)
        newest = {"limits": limits, "etag": merged_etag(shared, local, limits),
                  "observed_ms": (max(o["observed_ms"][0] for o in both), max(o["observed_ms"][1] for o in both)),
                  "seen": (max(o["seen"][0] for o in both), max(o["seen"][1] for o in both)),
                  "epoch": shared["epoch"], "late": shared["late"] or local["late"]}
    return in_epoch(newest, now_ms, epoch, received)


def earlier_reference(one, other):
    """Of the round trips to Redis before two reads, the earlier one, which was before both; or None when one of
    the reads has none."""
    if one is None or other is None:
        return None
    return one if one[1] <= other[1] else other


def newer_read(local, fresh, fallback=None):
    """This replica's newest observation of a deployment from its observation and a read of the upstream, by this
    replica's clock: the later read. When the times of the two reads overlap, so that this replica does not know
    which answer the upstream gave later, an observation with the smaller limit of each kind (smaller_limits, with
    LiteLLM's fallback), from the later of their starts to the later of their ends (as combined does), which
    Redis's clock dates at the next round trip, with the round trip before both reads."""
    if local is None or local["etag"] == fresh["etag"]:
        return fresh if local is None else local
    if local["seen"][1] < fresh["seen"][0]:
        return fresh
    if fresh["seen"][1] < local["seen"][0]:
        return local
    limits = smaller_limits(local["limits"], fresh["limits"], fallback)
    return {"limits": limits, "etag": secrets.token_hex(8),
            "seen": (max(local["seen"][0], fresh["seen"][0]), max(local["seen"][1], fresh["seen"][1])),
            "observed_ms": None, "epoch": None, "late": False,
            "reference": earlier_reference(local.get("reference"), fresh.get("reference"))}


def shared_redis():
    """The proxy's Redis, which the Gateway's replicas share (its shared health checks use it), or None."""
    return getattr(sys.modules.get(PROXY_SERVER_MODULE), "redis_usage_cache", None)


def clock_offsets(now_ms, sent, received):
    """How far, in milliseconds, Redis's clock was ahead of this replica's during a round trip: Redis's time now_ms
    fell between the times sent and received of this replica's clock, so the difference was between the two."""
    return now_ms - received * 1000, now_ms - sent * 1000


def read_times(offsets, seen):
    """The two times of Redis's clock, in whole milliseconds, between which a read happened: the read happened
    between the two times seen of this replica's clock, while Redis's clock was ahead of it by a difference between
    the two offsets."""
    return math.floor(offsets[0] + seen[0] * 1000), math.ceil(offsets[1] + seen[1] * 1000)


def steady_offsets(reference, now_ms, sent, received, epoch):
    """How far Redis's clock can have been ahead of this replica's, in milliseconds, at any time between the round
    trip reference and a later one, in which Redis's time now_ms, of the epoch epoch, fell between the times sent and
    received of this replica's clock. Each round trip bounds the difference of the two clocks (clock_offsets), and in
    between it changes by no more than UPSTREAM_CLOCK_RATE allows, unless Redis's clock stepped: so it stayed between
    the smallest and the largest bound of the two round trips, widened by that rate. That holds for a step small
    enough to fit both round trips too, before and after it. None when no change within the rate fits both round
    trips, because Redis's clock stepped, forward or back; when the epoch of Redis's clock changed; or when there is
    no round trip to compare with."""
    if reference is None:
        return None
    before, after, then_ms, then_epoch = reference
    if then_epoch != epoch:
        return None
    low, high = clock_offsets(now_ms, sent, received)
    then_low, then_high = clock_offsets(then_ms, before, after)
    drift = UPSTREAM_CLOCK_RATE * (received - before) * 1000 + UPSTREAM_CLOCK_SLACK_MS
    if low > then_high + drift or high < then_low - drift:
        return None
    return min(low, then_low) - drift, max(high, then_high) + drift


def date_read(observation, now_ms, sent, received, epoch):
    """Date the read of this replica's observation by Redis's clock, once for each read: an observation of a read of
    a listing keeps the read (UpstreamRead), which keeps the dating, so the observations of other deployments of the
    same read get the same times. Redis's time now_ms, of the epoch epoch, fell between the times sent and received
    of this replica's clock.

    The read keeps this replica's last round trip to Redis before its request (reference). When Redis's clock ran
    as this replica's from that round trip to this one (steady_offsets), the read happened between the times that
    the two clocks' difference then gives. The read ended before this round trip began, so it ends no later than
    Redis's time now_ms, give or take its rounding (UPSTREAM_CLOCK_SLACK_MS), however wide the allowance for the
    clocks since a round trip long ago makes its times. Otherwise the dating is late: Redis's clock stepped
    meanwhile, also while the request was in flight, or the read has no round trip before it, as the first read of
    a replica has none. It is late too when this round trip started more than UPSTREAM_PROMPT_DATING seconds after
    the read. A late read follows no other read (follows), and it ends at Redis's time now_ms, so that only a read
    that began after its dating follows it. It begins as long before now_ms as the read began before received by
    this replica's clock, so that Redis keeps it 30 days from the read."""
    read = observation.get("read")
    dating = None if read is None else read.dating
    if dating is None:
        seen = observation["seen"]
        offsets = steady_offsets(observation.get("reference"), now_ms, sent, received, epoch)
        if offsets is None or sent - seen[1] > UPSTREAM_PROMPT_DATING:
            dating = ((read_times(clock_offsets(now_ms, sent, received), seen)[0], now_ms), True, epoch)
        else:
            first, last = read_times(offsets, seen)
            dating = ((first, min(last, now_ms + UPSTREAM_CLOCK_SLACK_MS)), False, epoch)
        if read is not None:
            read.dating = dating
    observation["observed_ms"], observation["late"], observation["epoch"] = dating


async def upstream_limits_script(client, name, clock_name, *args):
    """Run the script in Redis: the value that Redis has afterwards, Redis's time in milliseconds, what Redis did,
    the epoch of Redis's clock, and the times of this replica's clock before and after (also LAST_CALL)."""
    sent = clock()
    value, now_ms, verdict, epoch = await client.eval(UPSTREAM_LIMITS_SCRIPT, 2, name, clock_name, *args,
                                                      UPSTREAM_LIMITS_TTL)
    received = clock()
    now_ms, verdict, epoch = (item.decode("ascii") if isinstance(item, bytes) else item
                              for item in (now_ms, verdict, epoch))
    now_ms, epoch = int(now_ms), str(epoch)
    LAST_CALL[0] = (sent, received, now_ms, epoch)
    return value, now_ms, verdict, epoch, sent, received


async def newest_observation(key, local, fallback=None, current=None):
    """The newest observation of a deployment that this replica can know.

    The replica dates the read of its own observation once, by Redis's clock, with a round trip: Redis's time
    during the round trip, less the time since the read by this replica's clock, gives two times of Redis between
    which the read happened, when Redis's clock ran as this replica's since the round trip before the request
    (date_read). The observation keeps those times and the epoch of Redis's clock, so a later change of Redis's
    clock does not move them, and the clocks of the replicas are never compared. At each lookup the replica reads
    Redis, combines the observation there with its own (combined, with the limits that LiteLLM falls back to for
    the deployment), and writes the result in place of the value that it read when they differ. When another
    replica wrote meanwhile, Redis answers with that value instead, or with none when it lost the value; the replica
    combines it at once with the result that it offered, and writes again. So what the replica knows has each value
    that Redis returned, also when it cannot write. Its own observation counts only with times that Redis keeps now
    (current_read), and the replica only uses it otherwise while Redis has none. When Redis does not answer, the
    replica uses what it knows: the result of its last exchange with Redis, or else its own observation, which goes
    to Redis at the next lookup. With current, the replica writes only while current() is true: while the router
    still has the deployment that the refresh looked up."""
    redis = shared_redis()
    if redis is None:
        return local
    known = [local]

    async def exchange():
        client = redis.init_async_client()
        name, clock_name = redis.check_and_fix_namespace(key), redis.check_and_fix_namespace(UPSTREAM_CLOCK_KEY)
        value, now_ms, _, epoch, sent, received = await upstream_limits_script(client, name, clock_name, "", "", "")
        if local is not None and local["observed_ms"] is None:
            date_read(local, now_ms, sent, received, epoch)
        mine = local
        for attempt in range(UPSTREAM_WRITE_ATTEMPTS + 1):
            own = (mine if mine is not None and current_read(mine["observed_ms"], now_ms, mine["epoch"] == epoch)
                   else None)
            shared = stored_observation(value, now_ms, epoch, sent, received)
            newest = combined(shared, own, now_ms, epoch, received, fallback)
            known[0] = local if newest is None else newest
            if (newest is None or (shared is not None and same_observation(newest, shared))
                    or attempt == UPSTREAM_WRITE_ATTEMPTS or (current is not None and not current())):
                return
            value, now_ms, verdict, epoch, sent, received = await upstream_limits_script(
                client, name, clock_name, stored_value(newest), value or "", newest["observed_ms"][0])
            if verdict != "changed":
                return
            # Redis did not take the write, and answered with its value: none, when it lost the value meanwhile.
            # This replica combines that value with the result that it offered, which has what it read in Redis.
            mine = newest

    try:
        await asyncio.wait_for(exchange(), UPSTREAM_REDIS_TIMEOUT)
    except Exception:  # noqa: BLE001  # Redis does not answer: what this replica knows, written again later
        pass
    return known[0]


async def kept_upstream_limits(module, state, model, api_base, headers, listing, fresh, limits):
    """The limits that the router gets for a deployment at a refresh, after LiteLLM's lookup returned limits.

    An answer of the upstream is an observation of the times between which LiteLLM read the listing, also when
    LiteLLM answers from the listing that it keeps: the model's limits, or none. A deployment takes the answer of a
    read once (TAKEN_READS). The router gets the newest observation, so the replicas agree: after a successful
    request, its answer, unless another replica read a later one; when the upstream did not answer, the limits that
    it advertised last. An observation without limits withdraws them. LiteLLM looks up the limits only of a
    deployment whose upstream can advertise them, and only then the guard reads the limits that LiteLLM falls back
    to for it (table_limits). When LiteLLM could not resolve the deployment's credential, no upstream was asked and
    there is no listing: the router gets the newest observation, as when the upstream does not answer. A refresh of
    an entry that the router replaced meanwhile, also by one with the same ID, URL, and model, records nothing, as
    LiteLLM keeps nothing of it: not the read, not its observation in the replica or in Redis (state["current"])."""
    key = upstream_limits_key(module, state["deployment"], api_base, model, headers)
    record = UPSTREAM_LISTINGS.get(listing)
    answered = record is not None and record.answered
    if not answered and limits:
        return limits  # a listing that LiteLLM read before the guard replaced its lookup
    current = state["current"]
    if not current():
        return limits
    fallback = table_limits(state["entry"])
    local, read = live_observation(KEPT_UPSTREAM_LIMITS.get(key)), record.id if answered else None
    taken = answered and TAKEN_READS.get(key) != read
    if taken:
        local = newer_read(local, {"limits": token_limits(dict(limits)) if limits else None, "etag": read,
                                   "seen": record.seen, "observed_ms": None, "epoch": None, "late": False,
                                   "reference": record.reference, "read": record}, fallback)
    newest = await newest_observation(key, local, fallback, current)
    if not current():
        return limits  # the router replaced the entry while Redis answered
    if answered:
        FAILED_UPSTREAMS.discard(key)
    if taken:
        TAKEN_READS[key] = read
    if newest is None:
        KEPT_UPSTREAM_LIMITS.pop(key, None)
    else:
        KEPT_UPSTREAM_LIMITS[key] = newest
    if newest is None or (fresh and newest["etag"] == read):
        state["withdrawn"] = fresh and not limits
        return limits
    if newest["limits"] is None:
        state["withdrawn"] = True
        return MappingProxyType({})
    if not answered and key not in FAILED_UPSTREAMS:
        FAILED_UPSTREAMS.add(key)
        url = module.add_path_to_api_base(api_base, "/v1/models")
        if state.get("unresolved"):
            verbose_proxy_logger.warning(
                "CetiRun guard: LiteLLM could not resolve the credential of the deployment %s (%s), so it did not "
                "ask the upstream %s for the token limits of the model %s; kept the limits it advertised last: %s",
                state["deployment"], state["unresolved"], url, model, newest["limits"])
        else:
            verbose_proxy_logger.warning(
                "CetiRun guard: the upstream %s did not answer the request for the token limits of the model %s "
                "of the deployment %s; kept the limits it advertised last: %s",
                url, model, state["deployment"], newest["limits"])
    return MappingProxyType(dict(newest["limits"]))


def catalog_limits(model, provider=None):
    """The token limits of a model, of a provider when one is given, in LiteLLM's catalog, as LiteLLM's lookup of
    the model reads them: the positive whole limits of each kind; or None when the catalog does not have the model.
    The lookup reads the catalog only (catalog_only): LiteLLM's own lookup asks Hugging Face about a Hugging Face
    model, and an Ollama server about its models, and a refresh that waited for them would hold up the requests of
    this replica."""
    utils = sys.modules.get(CATALOG_MODULE)
    if utils is None or not isinstance(model, str):
        return None
    try:
        row = utils.get_model_info_helper(model=model, custom_llm_provider=provider, catalog_only=True)
    except Exception:  # noqa: BLE001  # a model that the catalog does not have
        return None
    return {name: row[name] for name in UPSTREAM_LIMIT_KINDS
            if isinstance(row.get(name), int) and not isinstance(row.get(name), bool) and row[name] > 0}


def table_limits(raw_deployment):
    """The token limits that LiteLLM falls back to for a deployment, of each kind that its upstream does not
    advertise, as the proxy's /model/info reads them from LiteLLM's catalog (catalog_limits): those of the base
    model that the deployment names; when it names none, or the catalog does not have it, those of the deployment's
    model, as it is or without its provider prefix. None of a kind that the catalog does not have, or that the
    deployment's own model_info names, also as null: /model/info does not fall back to the catalog for it."""
    try:
        params, info = field_of(raw_deployment, "litellm_params"), field_of(raw_deployment, "model_info")
        model, base = field_of(params, "model"), field_of(info, "base_model")
        lookups = [(base, None)] if base else []
        if isinstance(model, str):
            lookups += [(model, None), (model.rsplit("/", 1)[-1], model.partition("/")[0])]
        for name, provider in lookups:
            limits = catalog_limits(name, provider)
            if limits is not None:
                return {kind: limit for kind, limit in limits.items() if not (isinstance(info, dict) and kind in info)}
    except Exception:  # noqa: BLE001  # a deployment without the fields of one
        pass
    return {}


def deployment_current(registry, model_id, raw_deployment):
    """Whether the router still has the entry of its model list that a refresh looks up, as LiteLLM's registry
    checks before it keeps the limits of the refresh: not one that replaced it meanwhile, also with the same ID,
    URL, and model. A registry that cannot tell raises, and its callers then record nothing."""
    return registry._core_get_model_info(model_id) is raw_deployment


def withdraw_served_limits(registry, model_id, raw_deployment):
    """Stop the router from serving the limits of a deployment whose newest observation has none. LiteLLM's
    registry keeps the limits that it discovered last for ten minutes after a lookup without limits; this removes
    them as the registry does before it stores new ones, for the deployment that it still has."""
    try:
        if deployment_current(registry, model_id, raw_deployment):
            registry._discovered_model_info_cache.delete_cache(model_id)
            registry._invalidate_model_group_info_cache()
    except Exception:  # noqa: BLE001  # the image build fails for a registry that keeps them otherwise
        pass


def install_kept_upstream_limits():
    """Keep the token limits an OpenAI-compatible upstream advertised last while it does not answer.

    LiteLLM 1.110.1 asks the upstream of each such deployment for the limits of its models every five
    minutes, and forgets them ten minutes after the last answer; meanwhile, and in a replica that starts
    meanwhile, the deployment has the limits of LiteLLM's own table. The CetiRun operator writes the limits
    into the configuration of each Agent with the model, so a refused key restarted every such Agent twice:
    when the upstream stopped answering, and when it answered again. Each answer of the upstream is an
    observation: the limits that the upstream advertised for the model, or none, between the times when LiteLLM
    sent its request and received the listing. The client that the replacement passes on shows whether LiteLLM
    asked the upstream, or answered from the listing that it keeps, and whether the upstream answered. The
    replacement lets one lookup of a listing ask the upstream at a time (listing_lock). The guard
    keeps the newest observation in the replica and in the Gateway's Redis. Each replica dates its reads once by
    Redis's clock, with a round trip, and combines its observation with the one in Redis at each refresh
    (newest_observation): a read replaces another only when it certainly happened later; otherwise the smaller
    limits count. When the upstream does not answer, the replacement returns the limits of the newest observation,
    and the router keeps them as it keeps an answer. When the newest observation has no limits, the registry's
    refresh stops serving the limits at once. The router imports the function by name at each refresh, so
    replacing the module's function is enough; the registry's refresh of one deployment names the deployment for
    it, and whether the router still has it: a refresh that ends after the router replaced the deployment records
    nothing.

    The refresh resolves the deployment's credential before the lookup. When LiteLLM cannot resolve it, for example
    an OIDC token, its refresh ended there, and a replica that started meanwhile had only the table's limits, also
    while Redis kept the upstream's. Within a refresh, the replacement of that resolution, which the refresh imports
    by name too, answers without a credential then, and the guard's lookup asks no upstream: it answers with the
    newest observation, as when the upstream does not answer, which is no new observation.
    """
    try:
        module = importlib.import_module(UPSTREAM_INFO_MODULE)
        registry = importlib.import_module(UPSTREAM_REGISTRY_MODULE)
        utils = importlib.import_module(CATALOG_MODULE)
    except Exception:  # noqa: BLE001
        return False
    current = getattr(module, "get_openai_compatible_model_info", None)
    resolve = getattr(utils, CREDENTIAL_RESOLVER, None)
    if (current is None or resolve is None or not hasattr(module, "_ModelList")
            or not hasattr(module, "add_path_to_api_base")):
        return False
    owners = [value for value in vars(registry).values() if isinstance(value, type) and UPSTREAM_REFRESH in vars(value)]
    if len(owners) != 1:
        return False
    owner = owners[0]
    refresh = vars(owner)[UPSTREAM_REFRESH]
    if not getattr(refresh, "cetirun_kept_limits", False):
        async def refresh_deployment(self, raw_deployment, *args, **kwargs):
            model_id = deployment_id(raw_deployment)
            state = None if model_id is None else {
                "deployment": model_id, "entry": raw_deployment, "withdrawn": False, "unresolved": None,
                "current": lambda: deployment_current(self, model_id, raw_deployment)}
            token = REFRESHING_DEPLOYMENT.set(state)
            try:
                result = await refresh(self, raw_deployment, *args, **kwargs)
            finally:
                REFRESHING_DEPLOYMENT.reset(token)
            if state is not None and state["withdrawn"]:
                withdraw_served_limits(self, model_id, raw_deployment)
            return result

        refresh_deployment.cetirun_kept_limits = True
        refresh_deployment.cetirun_original = refresh
        setattr(owner, UPSTREAM_REFRESH, refresh_deployment)
    if not getattr(resolve, "cetirun_kept_limits", False):
        async def aresolve_api_key_secret_reference(api_key, *args, **kwargs):
            state = REFRESHING_DEPLOYMENT.get()
            try:
                return await resolve(api_key, *args, **kwargs)
            except Exception as error:  # noqa: BLE001  # raised again outside a refresh that the guard's lookup answers
                if state is None or not getattr(module.get_openai_compatible_model_info, "cetirun_kept_limits", False):
                    raise
                state["unresolved"] = type(error).__name__
                return None

        aresolve_api_key_secret_reference.cetirun_kept_limits = True
        aresolve_api_key_secret_reference.cetirun_original = resolve
        setattr(utils, CREDENTIAL_RESOLVER, aresolve_api_key_secret_reference)
    if getattr(current, "cetirun_kept_limits", False):
        return True
    original = current

    async def get_openai_compatible_model_info(*, model, api_base, headers, client, cache):
        state = REFRESHING_DEPLOYMENT.get()
        if state is not None and state["unresolved"]:
            try:  # LiteLLM could not resolve the deployment's credential: no upstream is asked
                return await kept_upstream_limits(module, state, model, api_base, headers, None, False, None)
            except Exception:  # noqa: BLE001  # a refresh never fails on this lookup
                return None
        observed = ObservedClient(client, module)
        try:
            listing = upstream_listing_key(module, api_base, headers)
        except Exception:  # noqa: BLE001  # the lookup goes on as LiteLLM's own
            return await original(model=model, api_base=api_base, headers=headers, client=client, cache=cache)
        async with listing_lock(listing):
            limits = await original(model=model, api_base=api_base, headers=headers, client=observed, cache=cache)
            try:
                if observed.asked:
                    remember_listing(listing, observed.answered, observed.sent, observed.reference)
            except Exception:  # noqa: BLE001  # a refresh never fails on this lookup
                return limits
        try:
            if state is None:
                return limits
            return await kept_upstream_limits(module, state, model, api_base, headers, listing,
                                              observed.asked and observed.answered, limits)
        except Exception:  # noqa: BLE001  # a refresh never fails on this lookup
            return limits

    get_openai_compatible_model_info.cetirun_kept_limits = True
    get_openai_compatible_model_info.cetirun_original = original
    module.get_openai_compatible_model_info = get_openai_compatible_model_info
    return True


# The settings of a LiteLLM call that LiteLLM does not apply to a turn of a native Responses WebSocket: it sends the
# turn's frame to the provider without its mapper.
LITELLM_CALL_SETTINGS = ("drop_params", ADDITIONAL_DROPS, ALLOWED_PARAMETERS)
# The connection to a provider's native Responses WebSocket that LiteLLM opens in the task: the deployment, the model
# name for the guard's log, and what the deployment allows (allowed_openai_params). The deployment hook sets it when
# the connection opens; LiteLLM then builds the connection's defaults in the same task, from arguments without the
# deployment's model and api_base (install_websocket_turns).
OPENING_WEBSOCKET = contextvars.ContextVar("cetirun_opening_websocket", default=None)


class JudgedTurns:
    """LiteLLM's defaults of a connection to a provider's native Responses WebSocket (ResponsesWebSocketRequestDefaults),
    with the guard's judgement of each turn that LiteLLM fills them into (judged_turn)."""

    def __init__(self, defaults, deployment, model, allowed):
        self.defaults, self.deployment, self.model, self.allowed = defaults, deployment, model, allowed

    def __getattr__(self, name):
        if name == "defaults":
            raise AttributeError(name)
        return getattr(self.defaults, name)

    def merged_into(self, request):
        turn = self.defaults.merged_into(request)
        try:
            return judged_turn(turn, self.deployment, self.model, self.allowed)
        except Exception:  # noqa: BLE001  # a turn is never refused for the guard's own failure
            verbose_proxy_logger.exception(
                "CetiRun guard: could not judge a turn of a Responses WebSocket for %s; it goes as it is.", self.model)
            return turn


def judged_turn(turn, deployment, model, allowed):
    """A turn of a provider's native Responses WebSocket, with the deployment's defaults that LiteLLM filled in,
    judged in a copy as the deployment hook judges a Responses API call. First, which field wins: a reasoning_effort
    beside the reasoning object, such as one that a deployment's extra_body lays over each turn, goes into the object,
    under the fields of the turn's own, also an effort of default that the turn selects, as the Responses API refuses a
    reasoning_effort of its own (fold_turn_effort); then an effort of default goes where the deployment declares its
    levels, as LiteLLM sends no effort for it there over HTTP (strip_default_effort); a reasoning effort that the
    deployment does not take becomes one that it takes, and the object keeps its other fields (send_taken_effort); the
    reasoning of a model that does not reason goes; and so do the sampling parameters that the model refuses beside the
    reasoning that the turn sends, by LiteLLM's mapper of the Responses API (taking_turn_effort). LiteLLM sends the turn
    as it is, without its mapper, so the drop settings of a call do not apply to it, and the provider gets what the
    mapper would refuse; and a deployment that declares levels that take the turn's effort, or any levels where the
    turn's reasoning has no effort, or declares none and says that its model reasons, keeps its reasoning, whatever the
    mapper says of the model's name. Reasoning that the
    deployment allows (allowed_openai_params) and that the rule for a model that does not reason removed comes back as
    the effort left it, as LiteLLM's Responses API sends it with drop_params, before the sampling parameters are judged;
    an effort that the deployment does not take stays out, as on a call over HTTP, and an allowance does not keep a
    sampling parameter that the model refuses beside that reasoning, as the provider refuses it. The turn keeps its
    model: the connection's deployment decides."""
    judged = {name: value for name, value in turn.items() if name not in LITELLM_CALL_SETTINGS}
    folded = fold_turn_effort(judged)
    defaulted = strip_default_effort(judged, deployment)
    changes, efforts = send_taken_effort(judged, deployment, True)
    taken = dict(judged)
    dropped = [name for name in strip_refused_reasoning(judged, deployment, True, mapped=False) if name not in allowed]
    judged.update({name: taken[name] for name in allowed
                   if name in REASONING_PARAMETERS and name in taken and name not in judged})
    removed = strip_sampling(judged, taking_turn_effort(deployment, judged), True)
    judged.update({name: turn[name] for name in LITELLM_CALL_SETTINGS if name in turn})
    place = f"a turn of a Responses WebSocket for {model}"
    if folded:
        verbose_proxy_logger.warning(
            "CetiRun guard: moved reasoning_effort into the reasoning object of %s, as the Responses API refuses a "
            "reasoning_effort of its own.", place)
    for name in defaulted:
        verbose_proxy_logger.warning(
            "CetiRun guard: removed %s default from %s, which declares its reasoning levels: LiteLLM sends a call no "
            "effort for default there, and the model reasons at its own default.", name, place)
    log_effort_changes(changes, efforts, place)
    if dropped:
        verbose_proxy_logger.warning("CetiRun guard: removed %s from %s, which does not reason.", ", ".join(dropped),
                                     place)
    if removed:
        verbose_proxy_logger.warning(
            "CetiRun guard: removed %s from %s, which LiteLLM's mapper of the Responses API refuses while the model "
            "reasons.", ", ".join(removed), place)
    return judged


def install_websocket_turns():
    """Have the guard judge each turn of a connection to a provider's native Responses WebSocket.

    LiteLLM 1.110.1 calls the deployment hook once, when the connection opens, with the deployment's defaults. It
    fills those into each turn's response.create frame where the frame sets none, with the deployment's extra_body over
    the frame, and sends the frame to the provider without its mapper (ResponsesWebSocketRequestDefaults.merged_into).
    The guard wraps the defaults that LiteLLM builds for the connection (_build_responses_websocket_request_defaults),
    for the deployment that the hook recorded (OPENING_WEBSOCKET), so that each turn, its own parameters and the
    deployment's, loses what the deployment refuses for it (judged_turn). The deployment hook leaves the connection's
    defaults as they are.
    """
    try:
        module = importlib.import_module(RESPONSES_MAIN_MODULE)
        build = getattr(module, WEBSOCKET_DEFAULTS)
    except Exception:  # noqa: BLE001
        return False
    if getattr(build, "cetirun_websocket_turns", False):
        return True

    def build_judged_turns(*args, **kwargs):
        defaults = build(*args, **kwargs)
        opening = OPENING_WEBSOCKET.get()
        if opening is None:
            return defaults
        OPENING_WEBSOCKET.set(None)
        return JudgedTurns(defaults, *opening)

    build_judged_turns.cetirun_websocket_turns = True
    setattr(module, WEBSOCKET_DEFAULTS, build_judged_turns)
    return True


# The functions of LiteLLM's proxy module that look up the catalog's entry of a deployment's model for /model/info: by
# the deployment's base model or model, and, when that finds nothing, by its model as it is or without its provider's
# prefix, which the module imports from litellm.proxy.auth.model_checks.
MODEL_INFO_LOOKUPS = ("get_litellm_model_info", "model_info_cost_map_entry")


def install_unshared_effort_levels():
    """Have the proxy's /model/info show a deployment the reasoning levels of its model's entry in LiteLLM's catalog as
    LiteLLM loaded the catalog, under the deployment's own.

    LiteLLM's router copies each deployment's model information, its declared levels and its marks of levels
    included, onto the catalog's entry of the deployment's backend model (register_deployment_in_model_cost), and the
    proxy's /model/info fills the fields that a deployment does not set from that entry. A deployment that declared no
    level showed the levels that another deployment of its model declared, and the CetiRun operator offered its Agents
    those. The proxy's lookups of the entry (MODEL_INFO_LOOKUPS) are replaced by ones whose answer has the levels of the
    catalog as loaded (with_loaded_levels); the proxy looks both up by name in its module. The proxy module defines the
    first one, and it loads after the guard, when LiteLLM's command starts the proxy: loading it here would run its code
    before the command sets the environment that the code reads. So they are replaced once Python has loaded the module
    (AfterLoading), or here when it is already loaded.
    """
    proxy = sys.modules.get(PROXY_SERVER_MODULE)
    if proxy is not None:
        return replace_model_info_lookups(proxy)
    sys.meta_path[:] = [finder for finder in sys.meta_path
                        if getattr(finder, "cetirun_after_loading", None) != PROXY_SERVER_MODULE]
    sys.meta_path.insert(0, AfterLoading(PROXY_SERVER_MODULE, replace_model_info_lookups))
    return True


class AfterLoading:
    """A finder of Python's imports (sys.meta_path) that finds no module itself: once, for the module named, it has the
    module's loader run the function with the module after the module's code. An error of the function leaves the
    module as it loaded."""

    def __init__(self, name, then):
        self.cetirun_after_loading = name
        self.then = then

    def find_spec(self, fullname, path=None, target=None):
        if fullname != self.cetirun_after_loading:
            return None
        with contextlib.suppress(ValueError):
            sys.meta_path.remove(self)
        try:
            spec = importlib.util.find_spec(fullname)
        except Exception:  # noqa: BLE001  # Python's own finders find the module, or fail as they would
            return None
        loader = getattr(spec, "loader", None)
        load = getattr(loader, "exec_module", None)
        if load is None:
            return spec
        then = self.then

        def exec_module(module):
            load(module)
            with contextlib.suppress(Exception):
                then(module)

        loader.exec_module = exec_module
        return spec


def replace_model_info_lookups(proxy):
    """Replace each of the proxy module's lookups of the catalog for /model/info (MODEL_INFO_LOOKUPS) by one whose answer
    has the reasoning levels of the catalog as loaded (with_loaded_levels); True when the module has each lookup."""
    found = True
    for name in MODEL_INFO_LOOKUPS:
        current = getattr(proxy, name, None)
        if not callable(current):
            found = False
        elif not getattr(current, "cetirun_unshared_levels", False):
            setattr(proxy, name, loaded_levels_lookup(current))
    return found


def loaded_levels_lookup(current):
    """The lookup of the catalog, whose answer has the reasoning levels of the catalog as loaded (with_loaded_levels)."""

    def lookup(*args, **kwargs):
        return with_loaded_levels(current(*args, **kwargs))

    lookup.cetirun_unshared_levels = True
    lookup.cetirun_original = current
    return lookup


def with_loaded_levels(found):
    """What a lookup found in LiteLLM's catalog for an entry (by its key), with the levels that the entry declares and
    its marks of levels (LEVEL_FIELDS) as LiteLLM loaded the catalog (loaded_catalog): none for an entry that only the
    router added. An answer without a key, and any answer of a LiteLLM without the catalog as loaded, stays as it is."""
    catalog = loaded_catalog()
    key = found.get("key") if found and hasattr(found, "get") else None
    if catalog is None or not isinstance(key, str):
        return found
    entry = catalog.get(key)
    entry = entry if hasattr(entry, "get") else {}
    return {**dict(found.items()), **{name: entry.get(name) for name in LEVEL_FIELDS}}


# A deployment ID and provider content to call the replaced functions with.
EXERCISE_MODEL = "cetirun-exercise"
EXERCISE_CONTENT = "gAAAAexercise"
# An Azure OpenAI endpoint and an Azure AI Foundry model inference endpoint, by the form of their names, and an
# OpenAI-compatible endpoint; the exercises never call them.
EXERCISE_AZURE_OPENAI = "https://cetirun-exercise.openai.azure.com"
EXERCISE_FOUNDRY = "https://cetirun-exercise.services.ai.azure.com/models"
EXERCISE_OPENAI = "https://cetirun-exercise.example.com/v1"


def exercise_mark_form():
    """Whether LiteLLM's own functions that mark the items of a response and unmark the items of a request
    write the Gateway's form of the mark and read both forms."""
    from litellm.responses.utils import ResponsesAPIRequestUtils

    response = {"output": [{"type": "reasoning", "encrypted_content": EXERCISE_CONTENT}]}
    ResponsesAPIRequestUtils._update_encrypted_content_item_ids_in_response(response, EXERCISE_MODEL)
    marked = response["output"][0]["encrypted_content"]
    metadata = base64.b64encode(f"model_id:{EXERCISE_MODEL}".encode("utf-8")).decode("ascii")
    request = [{"type": "reasoning", "encrypted_content": content}
               for content in (marked, f"{MARKED_CONTENT}{metadata};{EXERCISE_CONTENT}")]
    ResponsesAPIRequestUtils._restore_encrypted_content_item_ids_in_input(request)
    return (marked == mark_encrypted_content(EXERCISE_CONTENT, EXERCISE_MODEL)
            and [item["encrypted_content"] for item in request] == [EXERCISE_CONTENT, EXERCISE_CONTENT])


def exercise_failover_past_affinity():
    """Whether LiteLLM's deployment-affinity filter takes the parameters of its replacement, which the
    router calls by name and the replacement passes on."""
    from litellm.router_utils.pre_call_checks.deployment_affinity_check import DeploymentAffinityCheck

    replacement = DeploymentAffinityCheck.__dict__.get("async_filter_deployments")
    original = getattr(replacement, "cetirun_original", None)
    return original is not None and (
        list(inspect.signature(original).parameters) == list(inspect.signature(replacement).parameters))


def exercise_router_alias_listing():
    """Whether LiteLLM's listing, called as GET /v1/models calls it in LiteLLM 1.108.3
    (proxy_server.model_list), lists a Team's router under the key's alias only."""
    listing = importlib.import_module(LISTING_MODULE)
    proxy = sys.modules.get(PROXY_SERVER_MODULE)
    if proxy is not None and getattr(proxy, "alias_listing_entries", None) is not listing.alias_listing_entries:
        return False
    internal = f"{TEAM_ROUTER_PREFIX}{'0' * 16}"
    entries = ((internal, internal), (EXERCISE_MODEL, EXERCISE_MODEL))
    aliases = listing.caller_alias_maps({"router": internal}, None, None, None)
    listed = listing.alias_listing_entries(entries, aliases, frozenset((internal, EXERCISE_MODEL)))
    return set(listed) == {(EXERCISE_MODEL, EXERCISE_MODEL), ("router", internal)}


def exercise_savings_provider_lookup():
    """Whether the savings module's lookup names a provider that signs in from the model name, and
    LiteLLM's own lookup takes the arguments the replacement passes on."""
    savings = importlib.import_module(SAVINGS_MODULE)
    original = getattr(savings._resolve_model, "cetirun_original", None)
    if original is None:
        return False
    inspect.signature(original).bind(EXERCISE_MODEL, None)
    identity = savings._resolve_model(f"github_copilot/{EXERCISE_MODEL}", None)
    return (identity.model, identity.provider) == (EXERCISE_MODEL, "github_copilot")


ROUTER_MODULE = "litellm.router"
ROUTER_TYPES_MODULE = "litellm.types.router"


def exercise_credentials_cooldown():
    """Whether LiteLLM's router records its cooldowns, and its error for a model in cooldown names the
    deployments, the way the failure hook reads them (credentials_cooldown)."""
    router = importlib.import_module(ROUTER_MODULE).Router(model_list=[{
        "model_name": EXERCISE_MODEL, "model_info": {"id": EXERCISE_MODEL},
        "litellm_params": {"model": f"litellm_proxy/{EXERCISE_MODEL}", "api_base": "http://127.0.0.1:9",
                           "api_key": EXERCISE_MODEL}}])
    error = importlib.import_module(ROUTER_TYPES_MODULE).RouterRateLimitError(
        model=EXERCISE_MODEL, cooldown_time=5, enable_pre_call_checks=False, cooldown_list=[EXERCISE_MODEL],
        model_ids=[EXERCISE_MODEL], cooldown_deployments=[{"model_id": EXERCISE_MODEL, "api_base": None}])
    found = []
    for status in (429, 401):
        router.health().cooldowns.add_deployment_to_cooldown(EXERCISE_MODEL, Exception(EXERCISE_MODEL), status, 60)
        found.append(asyncio.run(credentials_cooldown(error, router)))
    return found == [None, ("litellm_proxy",)]


ROUTER_API_MODULE = "litellm.router_api"
REQUEST_PROCESSING_MODULE = "litellm.proxy.common_request_processing"


class ExerciseUpstream:
    """The models endpoint of an OpenAI-compatible upstream for the build check: one listing, or a failed
    request for None. It counts the requests, and answers each after a pause in which the event loop runs other
    tasks, as a network does."""

    class Response:
        def __init__(self, listing):
            self.content = json.dumps(listing).encode("utf-8")

        def raise_for_status(self):
            return None

    def __init__(self, listing):
        self.listing, self.requests = listing, 0

    async def get(self, *args, **kwargs):
        self.requests += 1
        await asyncio.sleep(0)
        if self.listing is None:
            raise ConnectionError(EXERCISE_MODEL)
        return self.Response(self.listing)


def exercise_kept_upstream_limits():
    """Whether LiteLLM's router takes an upstream's token limits through the replacements, for each deployment on
    its own: a router keeps the limits that the upstream advertised while it does not answer, also when it answers
    with a body without the list of models, which LiteLLM reads as an empty listing; a router that starts
    meanwhile has them for the deployment, and none for another deployment of the same upstream and model; and
    the first router stops serving them as soon as the upstream answers with an empty listing, and keeps none
    when the upstream then does not answer. Each refresh asks the upstream again, once also for two deployments of
    its listing: the exercise removes the listing that LiteLLM keeps for minutes. And whether a router that starts
    while LiteLLM cannot resolve the credential of a deployment, which it reads from the environment (oidc/env), asks
    no upstream and has the limits that the upstream advertised last."""
    router_class = importlib.import_module(ROUTER_MODULE).Router
    change_set = importlib.import_module(ROUTER_API_MODULE).ChangeSet
    module = importlib.import_module(UPSTREAM_INFO_MODULE)
    advertised = {"max_input_tokens": 1000, "max_output_tokens": 100}
    api_base = "http://127.0.0.1:9/v1"
    listing = upstream_listing_key(module, api_base, {"authorization": f"Bearer {EXERCISE_MODEL}"})
    variable = "CETIRUN_EXERCISE_UPSTREAM_KEY"

    def router(*ids, api_key=EXERCISE_MODEL):
        return router_class(model_list=[{
            "model_name": EXERCISE_MODEL, "model_info": {"id": model_id},
            "litellm_params": {"model": f"openai/{EXERCISE_MODEL}", "api_base": api_base, "api_key": api_key}}
            for model_id in ids])

    async def refresh(target, answer, *ids):
        """The limits that the router serves for each deployment after a refresh, and the requests it sent."""
        target.registry()._router._core_cache.in_memory_cache.delete_cache(listing)
        upstream = ExerciseUpstream(answer)
        await target.aapply(change_set(refresh_model_info=True, refresh_client=upstream))
        return [dict(target.registry().discovered_model_info(model_id)) for model_id in ids], upstream.requests

    async def run():
        serving, other = router(EXERCISE_MODEL), f"{EXERCISE_MODEL}-other"
        answer = {"data": [{"id": EXERCISE_MODEL, **advertised}]}
        found = [await refresh(serving, answer, EXERCISE_MODEL),
                 await refresh(serving, None, EXERCISE_MODEL),
                 await refresh(serving, {}, EXERCISE_MODEL),
                 await refresh(router(EXERCISE_MODEL, other), None, EXERCISE_MODEL, other),
                 await refresh(serving, {"data": []}, EXERCISE_MODEL),
                 await refresh(serving, None, EXERCISE_MODEL)]
        read, reference = f"{EXERCISE_MODEL}-oidc", f"oidc/env/{variable}"
        os.environ[variable] = EXERCISE_MODEL
        try:
            found.append(await refresh(router(read, api_key=reference), answer, read))
        finally:
            os.environ.pop(variable, None)
        found.append(await refresh(router(read, api_key=reference), {"data": []}, read))
        return found

    return asyncio.run(run()) == [([advertised], 1), ([advertised], 1), ([advertised], 1), ([advertised, {}], 1),
                                  ([{}], 1), ([{}], 1), ([advertised], 1), ([advertised], 0)]


def exercise_table_limits():
    """Whether the guard reads the limits that LiteLLM falls back to for a deployment from LiteLLM's catalog as the
    proxy's /model/info serves them: those of a base model in the catalog; those of the deployment's model when the
    catalog does not have the base model, and for an Azure deployment without one; and none when the catalog has
    neither. And whether it reads them without asking a provider: LiteLLM's own lookup of a Hugging Face base model
    asks Hugging Face."""
    utils = importlib.import_module(CATALOG_MODULE)
    proxy = importlib.import_module(PROXY_SERVER_MODULE)
    known = next(name for name, row in importlib.import_module("litellm").model_cost.items()
                 if "/" not in name and row.get("litellm_provider") == "openai" and row.get("mode") == "chat"
                 and all(isinstance(row.get(kind), int) and row[kind] > 0 for kind in UPSTREAM_LIMIT_KINDS[1:]))
    # A model that the catalog does not have: the routers of the other exercises add their models to it.
    missing = f"{EXERCISE_MODEL}-not-in-catalog"

    def entry(model, base=None):
        info = {"id": missing} if base is None else {"id": missing, "base_model": base}
        return {"model_name": missing, "litellm_params": {"model": model}, "model_info": info}

    def served(model, base=None):
        info = proxy._enrich_model_info_with_litellm_data(entry(model, base))["model_info"]
        return {kind: info[kind] for kind in UPSTREAM_LIMIT_KINDS
                if isinstance(info.get(kind), int) and not isinstance(info.get(kind), bool) and info[kind] > 0}

    deployments = [(f"openai/{missing}", known), (f"openai/{known}", missing), (f"azure/{known}", None),
                   (f"openai/{missing}", None)]
    expected = [served(model, base) for model, base in deployments]
    asked, original = [], utils._get_max_position_embeddings
    utils._get_max_position_embeddings = lambda model_name: asked.append(model_name)
    try:
        read = [table_limits(entry(model, base)) for model, base in deployments]
        hugging_face = table_limits(entry(f"openai/{known}", f"huggingface/{missing}"))
    finally:
        utils._get_max_position_embeddings = original
    return read == expected and all(expected[:2]) and not expected[3] and hugging_face == expected[1] and not asked


def exercise_credentials_answer():
    """Whether the proxy answers a refusal of the Gateway's credentials as the failure hook means it: it
    raises the hook's answer as it is, and the handler Starlette finds for the answer writes its status, the
    Gateway's error code, the message and x-should-retry: false."""
    processing = importlib.import_module(REQUEST_PROCESSING_MODULE)
    proxy = importlib.import_module(PROXY_SERVER_MODULE)
    lookup = importlib.import_module("starlette._exception_handler")._lookup_exception_handler
    request_class = importlib.import_module("starlette.requests").Request
    answer = credentials_refusal_answer(("openai",), EXERCISE_MODEL, None)

    class Logging:
        async def post_call_failure_hook(self, **kwargs):
            return answer

        async def post_call_response_headers_hook(self, **kwargs):
            return {}

    processor = processing.ProxyBaseLLMRequestProcessing(data={"model": EXERCISE_MODEL})
    try:
        asyncio.run(processor.handle_llm_api_exception(e=RuntimeError(EXERCISE_MODEL), user_api_key_dict=UserAPIKeyAuth(),
                                                       proxy_logging_obj=Logging()))
        raised = None
    except Exception as error:  # noqa: BLE001
        raised = error
    if raised is not answer:
        return False
    handler = lookup(proxy.app.exception_handlers, answer)
    request = request_class({"type": "http", "method": "POST", "path": "/v1/chat/completions", "headers": [],
                             "query_string": b""})
    response = asyncio.run(handler(request, answer))
    error = json.loads(response.body).get("error") or {}
    return (response.status_code == PROVIDER_CREDENTIALS_STATUS and error.get("code") == PROVIDER_CREDENTIALS_CODE
            and error.get("message") == answer.detail and response.headers.get("x-should-retry") == "false")


def exercise_reasoning_rules():
    """Whether the guard finds LiteLLM's rules for the GPT-5 and GPT-6 series, for OpenAI, Azure and Azure AI Foundry,
    LiteLLM's resolution of the provider of a call and of its reasoning effort, its answer to which reasoning efforts a
    deployment takes, its choice between the Responses API and Chat Completions for a Responses API call, its mapper of
    the Responses API and its final parameters there, its removal of what a call names in additional_drop_params, and
    its choice of API for a Messages API call, and they answer as LiteLLM's own checks do. On Chat Completions, gpt-5
    reasons, so it takes no sampling parameters, also on Foundry's model inference endpoint; LiteLLM calls Foundry's
    deployment of gpt-4o on an Azure OpenAI endpoint through Azure, whose rules judge the call's base_model. On Azure,
    LiteLLM's answer for gpt-5 leaves the effort none out, its check refuses none and takes medium, and the guard sends
    the weakest level of gpt-5 for none. A deployment of gpt-4o that declares low and high gets high for medium, which
    LiteLLM sends although the model does not reason, and a call that allows reasoning_effort keeps it. A Copilot route
    of gpt-5.1 takes what GitHub lists, without minimal, which LiteLLM in the Copilot proxy refuses for the model. With
    drop_params, LiteLLM drops xhigh for gpt-5.1, whose default effort is none, so temperature 0 goes on; when
    additional_drop_params remove gpt-5.5's effort of none, the model reasons at its default effort, and temperature 0
    goes. On the Responses API, LiteLLM refuses top_p for gpt-5 while it reasons, and reasoning for gpt-4o, also when the
    call allows them, unless the call's drop_params have LiteLLM drop them and put back those that the call allows; the
    provider refuses such a top_p all the same, so the guard removes it; it
    sends a reasoning_effort in place of a removed reasoning object, and reasoning to Azure's gpt-4.1; it judges an Azure
    deployment by its name, not its base_model, and makes the call through Chat Completions when the deployment asks for
    that. Its mapper there judges a model name with a path by its last part: it refuses reasoning for
    openai/team/gpt-4o, which Chat Completions take reasoning_effort for, also when the deployment declares levels
    that take it or says that its model reasons; a turn of a native Responses WebSocket, which LiteLLM sends without
    the mapper, keeps it, unless the deployment that says so declares levels, also none, that do not take it. It
    refuses an effort of none for gpt-5, which
    the price table marks as refused, and takes medium, the level at which the guard asks it whether a model reasons, so
    gpt-5 keeps its reasoning object. LiteLLM sends a Messages API call to OpenAI's gpt-5 through another API, unless the
    deployment serves the Messages API itself, and to Anthropic as it is. Its rules leave max to the route: Azure's
    gpt-6-sol takes it on the Responses API, and on a Chat Completions call that LiteLLM sends through that API, as one
    with a function tool, and xhigh as its strongest level on another. LiteLLM sends a call with a function tool to
    gpt-5.4 on an OpenAI-compatible endpoint of its own through its Responses API with low, not with none or without
    an effort. On OpenAI's endpoint, a call without an effort stays on Chat Completions for gpt-5.4 and goes through
    the Responses API for gpt-5.6. Where gpt-5.4 declares low and high, a default of default at
    the top is no effort for that answer, as LiteLLM resolves it first, so the effort of extra_body decides; and one
    with an effort and a reasoning summary in extra_body,
    or at its top, which LiteLLM packs into extra_body, unless the call's additional_drop_params remove extra_body or
    the summary. LiteLLM resolves the provider of a call
    with the call's own api_base over a process-wide one: gpt-5.4 with a function tool stays on Chat Completions on
    Azure AI Foundry's own endpoint and goes through the Responses API on Azure OpenAI's, whatever litellm.api_base
    names. A deployment that declares no level
    takes none, and so does one that says that its model does not reason; one that rounds down gets low for medium as
    LiteLLM rounds it, and the catalog as loaded declares levels for a model of its own."""
    azure_gpt5 = {"litellm_params": {"model": "azure/gpt-5"}, "model_info": {}}
    answer = catalog_efforts(azure_gpt5)
    azure = deployment_efforts(azure_gpt5)
    copilot = deployment_efforts({"litellm_params": {"model": "litellm_proxy/gpt-5.1"},
                                  "model_info": {COPILOT_REASONING_EFFORTS: list(REASONING_EFFORTS)}})
    declared = {"litellm_params": {"model": "openai/gpt-4o"}, "model_info": {"reasoning_effort_levels": ["low", "high"]}}
    named = {"litellm_params": {"model": f"azure/gpt-5-{EXERCISE_MODEL}", "base_model": "azure/gpt-4o"}}
    gpt5, gpt4o = {"litellm_params": {"model": "openai/gpt-5"}}, {"litellm_params": {"model": "openai/gpt-4o"}}
    team = {"litellm_params": {"model": "openai/team/gpt-4o"}}
    declared_team = {**team, "model_info": declared["model_info"]}
    reasoning_team = {**team, "model_info": {"supports_reasoning": True}}
    unlisted_team = {**team, "model_info": {"supports_reasoning": True, "reasoning_effort_levels": []}}
    gpt51, gpt55 = {"litellm_params": {"model": "openai/gpt-5.1"}}, {"litellm_params": {"model": "openai/gpt-5.5"}}
    azure41 = {"litellm_params": {"model": "azure/gpt-4.1", "api_base": EXERCISE_AZURE_OPENAI}}
    sampled = {"temperature": 0, "top_p": 0.5, ALLOWED_PARAMETERS: ["top_p"], "reasoning": {"effort": "high"}}
    sol = {"litellm_params": {"model": "azure/gpt-6-sol", "api_base": EXERCISE_AZURE_OPENAI}}
    tool = [{"type": "function", "function": {"name": EXERCISE_MODEL, "parameters": {"type": "object"}}}]
    rounded = {"litellm_params": {"model": "openai/gpt-5"},
               "model_info": {DECLARED_EFFORTS: ["low", "high"], "reasoning_effort_rounding": "down"}}
    compatible = {"litellm_params": {"model": "openai/gpt-5.4", "api_base": EXERCISE_OPENAI}, "model_info": {}}
    try:
        nearest = importlib.import_module(EFFORT_STRENGTH_MODULE).nearest_declared_reasoning_effort
        loaded = importlib.import_module(COST_MAP_MODULE).GetModelCostMap.loaded_model_cost_map()
        build = importlib.import_module(OPTIONAL_PARAMS_MODULE).add_provider_specific_params_to_optional_params
        chat_params = list(importlib.import_module(CHAT_PARAMS_MODULE).DEFAULT_CHAT_COMPLETION_PARAM_VALUES)
        # LiteLLM leaves out of a Chat Completions call's extra_body each name that additional_drop_params list.
        built = build(optional_params={}, passed_params={"extra_body": {"reasoningSummary": "auto", "store": True}},
                      custom_llm_provider="azure", openai_params=chat_params, additional_drop_params=["reasoningSummary"])
        # It packs a call's own summary into extra_body, unless additional_drop_params remove extra_body.
        packed = [build(optional_params={}, passed_params={"reasoningSummary": "auto"}, custom_llm_provider="azure",
                        openai_params=chat_params, additional_drop_params=drops) for drops in (None, ["extra_body"])]
    except Exception:  # noqa: BLE001
        return False
    listed = next((key for key, row in loaded.items()
                   if isinstance(row.get(DECLARED_EFFORTS), list) and row.get("supports_reasoning") is True), None)

    def foundry(model, api_base, base_model=None):
        params = {"model": f"azure_ai/{model}", "api_base": api_base}
        return {"litellm_params": {**params, "base_model": base_model} if base_model else params}

    # LiteLLM resolves the provider of a call with the call's own api_base over a process-wide one (litellm.api_base):
    # gpt-5.4 on Azure AI Foundry's own endpoint keeps a call with a function tool on Chat Completions, which take the
    # tool while the model reasons there, and on an Azure OpenAI endpoint sends it through the Responses API.
    routes, previous = {}, getattr(litellm, "api_base", None)
    call = {"tools": tool, "reasoning_effort": "max"}
    try:
        for default in (EXERCISE_AZURE_OPENAI, EXERCISE_FOUNDRY):
            litellm.api_base = default
            routes[default] = [chat_ends_in_responses(call, foundry("gpt-5.4", base))
                               for base in (EXERCISE_FOUNDRY, EXERCISE_AZURE_OPENAI)]
    finally:
        litellm.api_base = previous

    return (reasoning_rules("openai", "OpenAIGPT5Config") is not None
            and reasoning_rules("azure", "AzureOpenAIGPT5Config") is not None
            and foundry_rules() is not None
            and refused_sampling({"temperature": 0}, gpt5) == ["temperature"]
            and refused_sampling({"temperature": 0}, foundry("gpt-5", EXERCISE_FOUNDRY)) == ["temperature"]
            and refused_sampling({"temperature": 0}, foundry("gpt-4o", EXERCISE_FOUNDRY, "azure/gpt-5")) == []
            and [refused_sampling({"temperature": 0}, foundry(model, EXERCISE_AZURE_OPENAI, base))
                 for model, base in (("gpt-4o", "azure/gpt-5"), ("gpt-5", "azure/gpt-4o"))] == [["temperature"], []]
            and answer is not None and "none" not in answer and "medium" in answer
            and refuses_effort(azure_gpt5, "none") and not refuses_effort(azure_gpt5, "medium")
            and azure is not None
            and taken_effort("none", azure) == [effort for effort in EFFORT_STRENGTHS if effort in azure][0]
            and copilot is not None and "minimal" not in copilot and "low" in copilot
            and chat_reasoning({"reasoning_effort": "medium"}, declared) == ("high", True)
            and strip_refused_reasoning({"reasoning_effort": "medium"}, declared) == []
            and strip_refused_reasoning({"reasoning_effort": "medium"}, gpt4o) == ["reasoning_effort"]
            and strip_refused_reasoning({"reasoning_effort": "low", ALLOWED_PARAMETERS: ["reasoning_effort"]}, gpt4o) == []
            and [refused_sampling({"reasoning_effort": "xhigh", "temperature": 0, **drop}, gpt51)
                 for drop in ({}, {"drop_params": True})] == [["temperature"], []]
            and [refused_sampling({"reasoning_effort": "none", "temperature": 0, **drop}, gpt55)
                 for drop in ({}, {ADDITIONAL_DROPS: ["reasoning_effort"]})] == [[], ["temperature"]]
            and strip_refused_reasoning({"reasoning": {"effort": "low"}, ALLOWED_PARAMETERS: ["reasoning"]}, gpt4o,
                                        responses=True) == ["reasoning"]
            and strip_refused_reasoning({"reasoning": {"effort": "low"}, ALLOWED_PARAMETERS: ["reasoning"],
                                         "drop_params": True}, gpt4o, responses=True) == []
            and strip_refused_reasoning({"reasoning": {"summary": "auto"}, "reasoning_effort": "low",
                                         ALLOWED_PARAMETERS: ["reasoning_effort"]}, gpt4o, responses=True)
            == ["reasoning_effort", "reasoning"]
            and strip_refused_reasoning({"reasoning_effort": "low", ALLOWED_PARAMETERS: ["reasoning"]}, azure41,
                                        responses=True) == []
            and refused_sampling(sampled, gpt5, responses=True) == ["temperature", "top_p"]
            and refused_sampling({**sampled, "drop_params": True}, gpt5, responses=True) == ["temperature", "top_p"]
            and "top_p" in (responses_mapped({**sampled, "drop_params": True}, gpt5) or {})
            and [refused_sampling({"reasoning": {"effort": "none"}, "temperature": 0, **drop}, gpt55, responses=True)
                 for drop in ({}, {ADDITIONAL_DROPS: ["reasoning.effort"]})] == [[], ["temperature"]]
            and refused_sampling({"temperature": 0}, named) == []
            and refused_sampling({"temperature": 0}, named, responses=True) == ["temperature"]
            and responses_refuses_effort(gpt5, "none") and not responses_refuses_effort(gpt5, "medium")
            and isinstance(responses_route({}, gpt5), tuple)
            and responses_route({"use_chat_completions_api": True}, gpt5) == CHAT_COMPLETIONS
            and responses_route({}, {"litellm_params": {"model": "openai/chat_completions/gpt-5"}}) == CHAT_COMPLETIONS
            and responses_dispatch(foundry("gpt-5", EXERCISE_AZURE_OPENAI)) == ("azure_ai/gpt-5", "azure")
            and responses_dispatch({"litellm_params": {**foundry("gpt-5", EXERCISE_AZURE_OPENAI)["litellm_params"],
                                                       "custom_llm_provider": "azure_ai"}}) == ("gpt-5", "azure")
            and messages_translated(gpt5)
            and not messages_translated({"litellm_params": {"model": f"anthropic/{EXERCISE_MODEL}"}})
            and not messages_translated({"litellm_params": {"model": "openai/gpt-5"},
                                         "model_info": {"supported_endpoints": ["/v1/messages"]}})
            and not refuses_reasoning(team) and strip_refused_reasoning({"reasoning": {"effort": "low"}}, team, True)
            == ["reasoning"]
            and [strip_refused_reasoning({"reasoning": {"effort": "low"}}, target, True, mapped)
                 for target in (declared_team, reasoning_team, unlisted_team) for mapped in (True, False)]
            == [["reasoning"], [], ["reasoning"], [], ["reasoning"], ["reasoning"]]
            and strip_refused_reasoning({"reasoning": {"effort": "none"}}, gpt5, True) == []
            and "max" in (deployment_efforts(sol, True, {}) or ())
            and "max" not in (deployment_efforts(sol) or ("max",)) and "xhigh" in (deployment_efforts(sol) or ())
            and "max" in (deployment_efforts(sol, False, {"reasoning_effort": "max", "tools": tool}) or ())
            and [chat_ends_in_responses({"tools": tool, **effort}, compatible)
                 for effort in ({}, {"reasoning_effort": "none"}, {"reasoning_effort": "low"})] == [False, False, True]
            and [chat_ends_in_responses({"tools": tool, "reasoning_effort": DEFAULT_EFFORT,
                                         "extra_body": {"reasoning_effort": effort}},
                                        {**compatible, "model_info": {DECLARED_EFFORTS: ["low", "high"]}})
                 for effort in ("none", "low")] == [False, True]
            and [chat_ends_in_responses({"tools": tool}, {"litellm_params": {"model": model}})
                 for model in ("openai/gpt-5.4", "openai/gpt-5.6")] == [False, True]
            and [chat_ends_in_responses({"reasoning_effort": "low", "extra_body": {"reasoningSummary": "auto"}, **drops},
                                        compatible)
                 for drops in ({}, {ADDITIONAL_DROPS: ["extra_body"]}, {ADDITIONAL_DROPS: ["extra_body.reasoningSummary"]},
                               {ADDITIONAL_DROPS: ["reasoningSummary"]})]
            == [True, False, False, False]
            and [chat_ends_in_responses({"reasoning_effort": "low", "reasoningSummary": "auto", **drops}, compatible)
                 for drops in ({}, {ADDITIONAL_DROPS: ["extra_body"]}, {ADDITIONAL_DROPS: ["extra_body.reasoningSummary"]},
                               {ADDITIONAL_DROPS: ["reasoningSummary"]})]
            == [True, False, False, False]
            and built == {"extra_body": {"store": True}}
            and packed == [{"extra_body": {"reasoningSummary": "auto"}}, {}]
            and catalog_efforts({"litellm_params": {"model": "openai/gpt-5"}, "model_info": {DECLARED_EFFORTS: []}}) == ()
            and catalog_efforts({"litellm_params": {"model": "openai/gpt-5.1", "api_base": EXERCISE_OPENAI},
                                 "model_info": {"supports_reasoning": False}}) == ()
            and effort_rounding(rounded) == "down"
            and taken_effort("medium", ("low", "high"), effort_rounding(rounded)) == nearest("medium", ("low", "high"),
                                                                                             "down") == "low"
            and listed is not None and catalog_efforts({"litellm_params": {"model": listed}, "model_info": {}})
            == tuple(effort for effort in REASONING_EFFORTS if effort in loaded[listed][DECLARED_EFFORTS])
            and routes == {EXERCISE_AZURE_OPENAI: [False, True], EXERCISE_FOUNDRY: [False, True]})


def exercise_call_changes():
    """Whether what the guard removes from a call to a deployment stays out of the call, which LiteLLM's router
    makes as it does for the proxy, and what LiteLLM sends on stays in it. LiteLLM's own check refuses each of the first
    Chat Completions calls (UnsupportedParamsError) before it answers with the deployment's mock response, so such a
    call answers only when LiteLLM called the guard's deployment hook with the deployment and called the deployment
    with what the hook returned. With LiteLLM 1.110.1, async_filter_deployments gets a copy of the request, and what the
    guard removed there reached the call. A later deployment hook records what the guard left of each call, with the
    call's type, by which the guard tells a Responses API call: such a call answers with the mock response before
    LiteLLM checks it, or makes the call through Chat Completions. So does a Messages API call, which LiteLLM sends to
    OpenAI's gpt-5 through another API, and the guard leaves it to the call through that API, or to the deployment's
    own Messages API, which takes its sampling parameters. A Chat Completions call goes to its base_url over its
    api_base, by which LiteLLM resolves an Azure AI Foundry deployment, to the model that LiteLLM's model_alias_map
    names for its model, and to its deployment_id over that, on Azure, as a call with the azure flag goes to Azure; a
    Responses API call goes to its api_base. A deployment without an api_base of its own gets the api_base of the
    stored credential that it names, which LiteLLM fills in after the deployment hook. On
    the Responses API, gpt-5, which takes no effort of none, gets its weakest level in the reasoning object, with the
    rest of the object. On Chat Completions, a deployment that declares low and high gets low for none, before its
    drop_params have LiteLLM drop none, and Azure's gpt-6-sol gets xhigh for max, which LiteLLM passes on for its
    Responses API only. A call with a function tool to gpt-5.4 on an OpenAI-compatible endpoint of its own loses none,
    as a level would have LiteLLM send it through its Responses API. A field that additional_drop_params name by a
    path, which LiteLLM removes only after its check of a Chat Completions call, goes before. A Responses API call that
    LiteLLM makes through Chat Completions reaches the deployment hook again for that call, which LiteLLM keeps on Chat
    Completions (_skip_responses_api_bridge): a model of the GPT-6 series whose levels the guard does not know loses
    max there, which Chat Completions refuse, also with a function tool, and a deployment that declares low and high
    gets low for none, before its drop_params have LiteLLM drop none as it builds that call. Without a mock response,
    which would answer the first call, LiteLLM's call of the endpoint fails. A default effort of max in the extra_body
    of gpt-6-sol becomes xhigh, as LiteLLM sends it as it is to a Chat Completions call without an effort of its
    own, and goes for a model of the GPT-6 series whose levels the guard does not know. A default reasoning object
    with none in the extra_body of a Responses API call to gpt-5.1 that declares low and high gets low, and the call
    loses temperature 0, which the model refuses beside low, although LiteLLM's mapper keeps it for the call's own
    reasoning; so does that extra_body, which LiteLLM lays over the request without its check, as a Chat Completions
    call's. A Chat Completions call to gpt-5.5 with a default of none in extra_body loses temperature 0, which LiteLLM's
    check refuses by the call's own effort, none of it, while the model would take it beside none. A default effort at
    the top beside one in extra_body leaves gpt-5.1 the logprobs of that extra_body, as the provider gets its none; a
    call's temperature that the deployment allows goes beside the low that gpt-5.1 declaring low and high gets for a
    default of none in extra_body, as the provider refuses it, although LiteLLM's drop_params put it back. top_logprobs
    of extra_body goes with the call's logprobs, which LiteLLM's check refuses beside a default effort at the top, as
    the provider refuses it alone; and a default of default at the top, which LiteLLM resolves to no effort before its
    bridge to the Responses API, leaves none in extra_body to decide that a call with a function tool to gpt-5.4 on an
    endpoint of its own stays on Chat Completions, so none goes there rather than become low. A default effort in the
    extra_body of a Responses API call, which LiteLLM would lay over the request at its top, where the Responses API
    refuses it, goes into the call's reasoning object beside the call's summary, where gpt-5.1 that declares low and
    high gets low for none; a Responses API call that LiteLLM makes through Chat Completions keeps it there. A reasoning
    object of extra_body reaches the provider past LiteLLM's mapper: an effort of default goes from it for gpt-5.1 that
    declares low and high, and the object with its summary still replaces the call's own reasoning; gpt-4o, which does
    not reason, loses it, also under a name with a path and where the call's additional_drop_params remove reasoning,
    which LiteLLM removes from what its mapper gets only. A default effort that the call's own reasoning would lose, to
    the call's additional_drop_params or to LiteLLM's mapper, which takes no reasoning for gpt-4o that declares low and
    high, goes into a new reasoning object of extra_body instead, with the call's own fields as LiteLLM sends them: an
    effort of default that LiteLLM resolves to none keeps the default out, a summary without an effort stays, the
    default's summary goes past a drop of reasoning.summary, a summary alone past a drop of reasoning, and LiteLLM's
    automatic summary stays where the drops remove the call's effort alone. The guard judges the effort first: a
    default of none goes as low to gpt-5.1 that declares low and high, past a drop of reasoning or of reasoning.effort,
    although LiteLLM's resolution drops none with drop_params, and so does the call's own none, beside the default's
    summary past a drop of reasoning.summary. A reasoning object of extra_body with a summary alone stays for
    azure/gpt-4.1-mini that declares low and high, over the call's own effort; where gpt-4o under a name with a path
    loses such an object, the call's own summary goes with it. Such an object whose effort the guard removes stays
    without it, for gpt-5.1 that declares no level and for another LiteLLM proxy whose mapper refuses xhigh, but not
    on a call that LiteLLM makes through Chat Completions, which gets it as a field of its own; and declared levels
    keep the call's own reasoning without an effort for azure/gpt-4.1-mini. The guard judges whether a model reasons
    without the call's additional_drop_params: gpt-4o under a name with a path loses a default summary that a drop of
    reasoning.effort leaves, and keeps it where the deployment declares levels or says that its model reasons."""

    def deployment(name, model, info=None, **params):
        params = {"model": model, "api_key": EXERCISE_MODEL, "api_base": "http://127.0.0.1:9",
                  "mock_response": EXERCISE_CONTENT, **params}
        return {"model_name": name, "model_info": {"id": name, **(info or {})},
                "litellm_params": {key: value for key, value in params.items() if value is not None}}

    from litellm.types.utils import CredentialItem

    azure = {"api_version": "2025-04-01-preview"}
    # A stored credential with an Azure OpenAI endpoint (credential), which a deployment names (stored).
    credential = CredentialItem(credential_name=f"{EXERCISE_MODEL}-credential", credential_info={},
                                credential_values={"api_base": EXERCISE_AZURE_OPENAI})
    stored = {CREDENTIAL_NAME: credential.credential_name}
    refused = ((deployment(f"{EXERCISE_MODEL}-no-reasoning", "openai/gpt-4o"), {"reasoning_effort": "low"}),
               (deployment(f"{EXERCISE_MODEL}-reasoning", "openai/gpt-5"), {"temperature": 0, "top_p": 0.5}),
               (deployment(f"{EXERCISE_MODEL}-azure", "azure/gpt-5", **azure), {"reasoning_effort": "none",
                                                                                 "temperature": 0}),
               # A name of its own: LiteLLM judges Azure's rules by the call's base_model.
               (deployment(f"{EXERCISE_MODEL}-azure-named", f"azure/{EXERCISE_MODEL}", base_model="azure/gpt-5",
                           **azure), {"temperature": 0}),
               # Azure AI Foundry's model inference endpoint: LiteLLM applies OpenAI's rules for the series there too.
               (deployment(f"{EXERCISE_MODEL}-foundry", "azure_ai/gpt-5", api_base=EXERCISE_FOUNDRY), {"temperature": 0}),
               # On an Azure OpenAI endpoint, LiteLLM calls a Foundry deployment of a model that OpenAI's catalogue lists
               # through Azure, whose rules judge the call's base_model.
               (deployment(f"{EXERCISE_MODEL}-foundry-azure", "azure_ai/gpt-4o", api_base=EXERCISE_AZURE_OPENAI,
                           base_model="azure/gpt-5", **azure), {"temperature": 0}),
               # Also when its base_url names that endpoint, which a Chat Completions call goes to over its api_base.
               (deployment(f"{EXERCISE_MODEL}-foundry-base-url", "azure_ai/gpt-4o", api_base=EXERCISE_FOUNDRY,
                           base_url=EXERCISE_AZURE_OPENAI, base_model="azure/gpt-5", **azure), {"temperature": 0}),
               # A model of the series that the price table does not have: the guard does not know its levels.
               (deployment(f"{EXERCISE_MODEL}-azure-unknown", f"azure/gpt-5-{EXERCISE_MODEL}", **azure),
                {"reasoning_effort": "none"}),
               # A field that additional_drop_params name by a path, which LiteLLM removes only after its check.
               (deployment(f"{EXERCISE_MODEL}-azure-nested", "azure/gpt-5", reasoning_effort={"effort": "none"},
                           additional_drop_params=["reasoning_effort.effort"], **azure), {}),
               # Chat Completions call a deployment_id over the model, on Azure.
               (deployment(f"{EXERCISE_MODEL}-azure-deployment-id", "azure/gpt-4o", deployment_id="gpt-5", **azure),
                {"temperature": 0}),
               # And a deployment with the azure flag through Azure, whose rules judge the call's base_model.
               (deployment(f"{EXERCISE_MODEL}-azure-flag", "gpt-4o", azure=True, base_model="azure/gpt-5", **azure),
                {"temperature": 0}),
               # Chat Completions rename a model by LiteLLM's model_alias_map (aliases below), here to openai/gpt-5.
               (deployment(f"{EXERCISE_MODEL}-alias", f"openai/{EXERCISE_MODEL}-alias"), {"temperature": 0}),
               # The Azure OpenAI endpoint of a stored credential, which LiteLLM fills in after the deployment hook for a
               # deployment without an api_base of its own, as LiteLLM then calls the Foundry deployment through Azure.
               (deployment(f"{EXERCISE_MODEL}-foundry-credential", "azure_ai/gpt-4o", api_base=None,
                           base_model="azure/gpt-5", **stored, **azure), {"temperature": 0}),
               # But not over the deployment's own api_base, Foundry's model inference endpoint here.
               (deployment(f"{EXERCISE_MODEL}-foundry-credential-own", "azure_ai/gpt-5", api_base=EXERCISE_FOUNDRY,
                           base_model="azure/gpt-4o", **stored, **azure), {"temperature": 0}))
    kept = ((deployment(f"{EXERCISE_MODEL}-foundry-azure-kept", "azure_ai/gpt-5", api_base=EXERCISE_AZURE_OPENAI,
                        base_model="azure/gpt-4o", **azure), {"temperature": 0}),
            (deployment(f"{EXERCISE_MODEL}-foundry-base-url-kept", "azure_ai/gpt-5", api_base=EXERCISE_FOUNDRY,
                        base_url=EXERCISE_AZURE_OPENAI, base_model="azure/gpt-4o", **azure), {"temperature": 0}),
            (deployment(f"{EXERCISE_MODEL}-azure-deployment-id-kept", "azure/gpt-5", deployment_id="gpt-4o", **azure),
             {"temperature": 0}),
            (deployment(f"{EXERCISE_MODEL}-azure-flag-kept", "gpt-5", azure=True, base_model="azure/gpt-4o", **azure),
             {"temperature": 0}),
            (deployment(f"{EXERCISE_MODEL}-alias-kept", f"openai/gpt-5-{EXERCISE_MODEL}-alias"), {"temperature": 0}),
            (deployment(f"{EXERCISE_MODEL}-foundry-credential-kept", "azure_ai/gpt-5", api_base=None,
                        base_model="azure/gpt-4o", **stored, **azure), {"temperature": 0}))
    aliases = {f"openai/{EXERCISE_MODEL}-alias": "openai/gpt-5", f"openai/gpt-5-{EXERCISE_MODEL}-alias": "openai/gpt-4o",
               "gpt-6-astra": "gpt-5.1"}
    # The Responses API calls, and what the guard changes in each: a value, or None for a parameter that goes.
    responses = (
        # LiteLLM's mapper judges Azure by the name of the deployment, not by its base_model.
        (deployment(f"{EXERCISE_MODEL}-responses", f"azure/gpt-5-{EXERCISE_MODEL}", base_model="azure/gpt-4o", **azure),
         {"temperature": 0}, {"temperature": None}),
        # OpenAI's own API refuses reasoning for gpt-4o, also when the call allows it.
        (deployment(f"{EXERCISE_MODEL}-responses-no-reasoning", "openai/gpt-4o"),
         {"reasoning": {"effort": "low"}, ALLOWED_PARAMETERS: ["reasoning"]}, {"reasoning": None}),
        # And by the last part of a model name with a path, which Chat Completions does not know.
        (deployment(f"{EXERCISE_MODEL}-responses-path", "openai/team/gpt-4o"), {"reasoning": {"effort": "low"}},
         {"reasoning": None}),
        # The Responses API calls the api_base, Foundry's model inference endpoint here, not the base_url: gpt-5 there
        # takes the reasoning, which Azure refuses for the base_model.
        (deployment(f"{EXERCISE_MODEL}-responses-base-url", "azure_ai/gpt-5", api_base=EXERCISE_FOUNDRY,
                    base_url=EXERCISE_AZURE_OPENAI, base_model="azure/gpt-4o", **azure),
         {"reasoning": {"effort": "low"}}, {}),
        # LiteLLM makes this call through Chat Completions, which sends top_p that the call allows.
        (deployment(f"{EXERCISE_MODEL}-responses-chat", "openai/gpt-5", use_chat_completions_api=True),
         {"temperature": 0, "top_p": 0.5, ALLOWED_PARAMETERS: ["top_p"]}, {}),
        # An effort of none in the Responses API's form, for a model that takes no none: its weakest level.
        (deployment(f"{EXERCISE_MODEL}-responses-effort", "openai/gpt-5"),
         {"reasoning": {"effort": "none", "summary": "auto"}}, {"reasoning": {"effort": "minimal", "summary": "auto"}}))
    # Messages API calls, which LiteLLM sends to gpt-5 through another API, or to the deployment's own Messages API:
    # the guard leaves the first to the call through that API, for which LiteLLM calls the deployment hook again, and
    # the sampling of the second to that API. With the mock response, LiteLLM answers before.
    relayed = (deployment(f"{EXERCISE_MODEL}-messages", "openai/gpt-5"),
               deployment(f"{EXERCISE_MODEL}-messages-native", "openai/gpt-5", {"supported_endpoints": ["/v1/messages"]}))
    # Chat Completions calls that LiteLLM answers also without the guard, and the effort that the guard sends in each.
    declared = deployment(f"{EXERCISE_MODEL}-declared", "openai/gpt-4o", drop_params=True)
    declared["model_info"][DECLARED_EFFORTS] = ["low", "high"]
    tool = [{"type": "function", "function": {"name": EXERCISE_MODEL, "parameters": {"type": "object"}}}]
    compatible = deployment(f"{EXERCISE_MODEL}-compatible", "openai/gpt-5.4", {DECLARED_EFFORTS: ["low", "high"]},
                            api_base=EXERCISE_OPENAI, drop_params=True)
    listed = deployment(f"{EXERCISE_MODEL}-compatible-listed", "openai/gpt-5.4",
                        {DECLARED_EFFORTS: ["low", "high"], "supported_endpoints": ["/v1/chat/completions",
                                                                                     "/v1/responses"]},
                        api_base=EXERCISE_OPENAI, drop_params=True)
    levels = (
        # A deployment that declares low and high: low for none, before drop_params have LiteLLM drop none.
        (declared, {"reasoning_effort": "none"}, "low"),
        # LiteLLM passes max on for its Responses API, and Chat Completions refuses it: Azure's gpt-6-sol gets xhigh.
        (deployment(f"{EXERCISE_MODEL}-sol", "azure/gpt-6-sol", **azure), {"reasoning_effort": "max"}, "xhigh"),
        # With a function tool, low would have LiteLLM send the call to gpt-5.4 through its Responses API, which an
        # OpenAI-compatible endpoint of its own may not serve: none goes. One that lists /v1/responses gets low.
        (compatible, {"reasoning_effort": "none", "tools": tool}, None),
        (listed, {"reasoning_effort": "none", "tools": tool}, "low"),
        # The call's additional_drop_params name the reasoning summary of its extra_body by its bare name, which LiteLLM
        # leaves out of that extra_body: the call stays on plain Chat Completions, and gets xhigh for max.
        (deployment(f"{EXERCISE_MODEL}-sol-summary", "azure/gpt-6-sol", additional_drop_params=["reasoningSummary"],
                    **azure), {"reasoning_effort": "max", "extra_body": {"reasoningSummary": "auto"}}, "xhigh"))

    def unanswered(name, model, info=None, **params):
        found = deployment(name, model, info, use_chat_completions_api=True, **params)
        found["litellm_params"].pop("mock_response")
        return found

    function = [{"type": "function", "name": EXERCISE_MODEL, "parameters": {"type": "object"}}]
    inner = ((unanswered(f"{EXERCISE_MODEL}-inner-unknown", f"azure/gpt-6-{EXERCISE_MODEL}", **azure),
              {"reasoning": {"effort": "max"}, "tools": function}, None),
             (unanswered(f"{EXERCISE_MODEL}-inner-declared", "openai/gpt-5", {DECLARED_EFFORTS: ["low", "high"]},
                         drop_params=True), {"reasoning": {"effort": "none"}}, "low"),
             # Without a declaration, the Chat Completions call judges the effort for the model that LiteLLM's
             # model_alias_map names there (aliases below): that call names gpt-6-astra, which takes no none, without
             # its provider, and the map renames it to gpt-5.1, which takes none.
             (unanswered(f"{EXERCISE_MODEL}-inner-alias", "openai/gpt-6-astra"), {"reasoning": {"effort": "none"}},
              "none"))
    # A deployment's default effort in extra_body, which LiteLLM sends as it is to a Chat Completions call without an
    # effort of its own: Azure's gpt-6-sol gets xhigh for max there too, and a model of the GPT-6 series whose levels
    # the guard does not know loses max, from a new extra_body.
    defaulted = deployment(f"{EXERCISE_MODEL}-sol-default", "azure/gpt-6-sol", extra_body={"reasoning_effort": "max"},
                           **azure)
    undeclared = deployment(f"{EXERCISE_MODEL}-unknown-default", f"azure/gpt-6-{EXERCISE_MODEL}",
                            extra_body={"reasoning_effort": "max"}, **azure)
    # A default of none in the extra_body of gpt-5.1, which declares low and high: low there, from a new extra_body,
    # and temperature 0 goes, which the model refuses while it reasons, from the call and from that extra_body. A
    # default of none in the extra_body of gpt-5.5, which defaults to another level: temperature 0 goes, which LiteLLM's
    # own check refuses for the call's own effort, none of it. And a reasoning object in the extra_body of gpt-5 on the
    # Responses API, which LiteLLM lays over the request that it built: gpt-5's weakest level for none, with the rest of
    # the object; and such an object with none for gpt-5.1 that declares low and high: low there, and temperature 0
    # goes, from the call, which LiteLLM's mapper keeps for the call's own reasoning, and from that extra_body, as the
    # model refuses it beside low.
    lowered = deployment(f"{EXERCISE_MODEL}-low-default", "openai/gpt-5.1", {DECLARED_EFFORTS: ["low", "high"]},
                         extra_body={"reasoning_effort": "none", "temperature": 0})
    strict = deployment(f"{EXERCISE_MODEL}-strict-default", "openai/gpt-5.5", extra_body={"reasoning_effort": "none"})
    overlaid = deployment(f"{EXERCISE_MODEL}-responses-default", "openai/gpt-5",
                          extra_body={"reasoning": {"effort": "none", "summary": "auto"}})
    overlaid_low = deployment(f"{EXERCISE_MODEL}-responses-low-default", "openai/gpt-5.1",
                              {DECLARED_EFFORTS: ["low", "high"]},
                              extra_body={"reasoning": {"effort": "none"}, "temperature": 0})
    # A default effort at the top and another in extra_body, which the OpenAI SDK merges over it: gpt-5.1 gets none,
    # beside which it takes logprobs; and a call's temperature that the deployment allows, with drop_params, beside the
    # low that gpt-5.1 declaring low and high gets for a default of none in extra_body: the provider refuses it.
    both = deployment(f"{EXERCISE_MODEL}-both-defaults", "openai/gpt-5.1", reasoning_effort="high",
                      extra_body={"reasoning_effort": "none", "logprobs": True})
    allowed_low = deployment(f"{EXERCISE_MODEL}-responses-allowed", "openai/gpt-5.1", {DECLARED_EFFORTS: ["low", "high"]},
                             drop_params=True, allowed_openai_params=["temperature"],
                             extra_body={"reasoning": {"effort": "none"}})
    # gpt-5.1 with drop_params, xhigh at the top, which it gets as high, and a default of none with top_logprobs in
    # extra_body: LiteLLM's check refuses the call's logprobs beside high, and the provider refuses top_logprobs
    # without them. And gpt-5.4 on an OpenAI-compatible endpoint of its own, declaring low and high, with a default of
    # default at the top, which LiteLLM resolves to no effort before its bridge, and of none in extra_body: low there
    # would send a call with a function tool through the Responses API, so none goes.
    split = deployment(f"{EXERCISE_MODEL}-split-logprobs", "openai/gpt-5.1", drop_params=True, reasoning_effort="xhigh",
                       extra_body={"reasoning_effort": "none", "top_logprobs": 2})
    chat_only = deployment(f"{EXERCISE_MODEL}-chat-only-default", "openai/gpt-5.4", {DECLARED_EFFORTS: ["low", "high"]},
                           api_base=EXERCISE_OPENAI, reasoning_effort=DEFAULT_EFFORT,
                           extra_body={"reasoning_effort": "none"})
    # A default effort in the extra_body of a Responses API call, which LiteLLM lays over the request at its top, where
    # the Responses API refuses it: it goes into the call's reasoning object, beside the call's summary, and gpt-5.1
    # that declares low and high gets low there for none; the rest of that extra_body stays. A call that LiteLLM makes
    # through Chat Completions, which takes the effort at the top, keeps it.
    folded = deployment(f"{EXERCISE_MODEL}-responses-effort-default", "openai/gpt-5.1",
                        {DECLARED_EFFORTS: ["low", "high"]}, extra_body={"reasoning_effort": "none", "store": False})
    folded_chat = deployment(f"{EXERCISE_MODEL}-responses-effort-chat", "openai/gpt-5.1", use_chat_completions_api=True,
                             extra_body={"reasoning_effort": "high"})
    # A reasoning object of extra_body reaches the provider past LiteLLM's mapper. An effort of default that goes there
    # goes from it for gpt-5.1 that declares low and high, as LiteLLM sends no effort for default to such a deployment,
    # and the object with its summary still replaces the call's own reasoning; gpt-4o, which does not reason, loses it.
    overlaid_default = deployment(f"{EXERCISE_MODEL}-responses-overlay-default", "openai/gpt-5.1",
                                  {DECLARED_EFFORTS: ["low", "high"]},
                                  extra_body={"reasoning_effort": DEFAULT_EFFORT, "reasoning": {"summary": "auto"}})
    overlaid_refused = deployment(f"{EXERCISE_MODEL}-responses-overlay-refused", "openai/gpt-4o",
                                  extra_body={"reasoning": {}, "reasoning_effort": "high"})
    # So does gpt-4o under a name with a path, which Chat Completions take an effort for, also where the call's
    # additional_drop_params remove reasoning: LiteLLM removes it from what its mapper gets, not from extra_body.
    overlaid_dropped = deployment(f"{EXERCISE_MODEL}-responses-overlay-dropped", "openai/team/gpt-4o",
                                  additional_drop_params=["reasoning"],
                                  extra_body={"reasoning": {}, "reasoning_effort": "high"})
    # A default effort in extra_body that the call's own reasoning would lose, to the call's additional_drop_params or
    # to LiteLLM's mapper, which takes no reasoning for gpt-4o that declares low and high, goes into a new reasoning
    # object of extra_body, which passes both.
    folded_dropped = deployment(f"{EXERCISE_MODEL}-responses-effort-dropped", "openai/gpt-5.1",
                                additional_drop_params=["reasoning"], extra_body={"reasoning_effort": "high"})
    folded_declared = deployment(f"{EXERCISE_MODEL}-responses-effort-declared", "openai/gpt-4o",
                                 {DECLARED_EFFORTS: ["low", "high"]}, extra_body={"reasoning_effort": "high"})
    # The call's own fields win as LiteLLM sends them, also an effort of default that it resolves to none for gpt-4o
    # that declares low and high and allows reasoning, and a summary that LiteLLM's mapper sends without an effort; the
    # default's other fields go past the drops, without the call's fields that the drops remove; and LiteLLM's
    # automatic summary stays where the drops remove the effort alone.
    folded_declared_default = deployment(f"{EXERCISE_MODEL}-responses-effort-declared-default", "openai/gpt-4o",
                                         {DECLARED_EFFORTS: ["low", "high"]}, allowed_openai_params=["reasoning"],
                                         extra_body={"reasoning_effort": "high"})
    folded_declared_summary = deployment(f"{EXERCISE_MODEL}-responses-effort-declared-summary", "openai/gpt-4o",
                                         {DECLARED_EFFORTS: ["low", "high"]}, extra_body={"reasoning_effort": "high"})
    folded_default_summary = deployment(f"{EXERCISE_MODEL}-responses-effort-default-summary", "openai/gpt-5.1",
                                        additional_drop_params=["reasoning.summary"],
                                        extra_body={"reasoning_effort": {"effort": "high", "summary": "detailed"}})
    folded_summary_only = deployment(f"{EXERCISE_MODEL}-responses-effort-summary-only", "openai/gpt-5.1",
                                     additional_drop_params=["reasoning"],
                                     extra_body={"reasoning_effort": {"summary": "auto"}})
    folded_auto_summary = deployment(f"{EXERCISE_MODEL}-responses-effort-auto-summary", "openai/gpt-5.1",
                                     additional_drop_params=["reasoning.effort"],
                                     extra_body={"reasoning_effort": "high"})
    # A default of default goes into the call's own reasoning, where LiteLLM sends no effort for it to gpt-5.1 that
    # declares low and high: no new object.
    folded_plain_default = deployment(f"{EXERCISE_MODEL}-responses-effort-plain-default", "openai/gpt-5.1",
                                      {DECLARED_EFFORTS: ["low", "high"]},
                                      extra_body={"reasoning_effort": DEFAULT_EFFORT})
    # The guard judges the effort before it decides what the call's own reasoning would lose: a default of none goes as
    # low to gpt-5.1 that declares low and high, past a drop of reasoning or of reasoning.effort, although LiteLLM's
    # resolution drops none with drop_params; and the call's own none as low, beside the default's summary past a drop
    # of reasoning.summary.
    folded_none_dropped = deployment(f"{EXERCISE_MODEL}-responses-effort-none-dropped", "openai/gpt-5.1",
                                     {DECLARED_EFFORTS: ["low", "high"]}, drop_params=True,
                                     additional_drop_params=["reasoning"], extra_body={"reasoning_effort": "none"})
    folded_none_effort = deployment(f"{EXERCISE_MODEL}-responses-effort-none-effort", "openai/gpt-5.1",
                                    {DECLARED_EFFORTS: ["low", "high"]}, drop_params=True,
                                    additional_drop_params=["reasoning.effort"],
                                    extra_body={"reasoning_effort": "none"})
    folded_own_none = deployment(f"{EXERCISE_MODEL}-responses-effort-own-none", "openai/gpt-5.1",
                                 {DECLARED_EFFORTS: ["low", "high"]}, drop_params=True,
                                 additional_drop_params=["reasoning.summary"],
                                 extra_body={"reasoning_effort": {"effort": "high", "summary": "detailed"}})
    # A reasoning object of extra_body with a summary alone stays for azure/gpt-4.1-mini that declares low and high,
    # over the call's own effort; where gpt-4o under a name with a path loses such an object, the call's own summary,
    # which the rule for the call's own reasoning keeps past a drop of reasoning.effort, goes with it.
    overlaid_summary = deployment(f"{EXERCISE_MODEL}-responses-overlay-summary", "azure/gpt-4.1-mini",
                                  {DECLARED_EFFORTS: ["low", "high"]}, extra_body={"reasoning": {"summary": "auto"}},
                                  **azure)
    overlaid_shadowed = deployment(f"{EXERCISE_MODEL}-responses-overlay-shadowed", "openai/team/gpt-4o",
                                   additional_drop_params=["reasoning.effort"],
                                   extra_body={"reasoning": {"summary": "auto"}})
    # A reasoning object of extra_body whose effort the guard removes stays without it, as it replaces the call's own
    # reasoning: for gpt-5.1 that declares no level, and for another LiteLLM proxy, whose levels the guard does not
    # know, where LiteLLM's mapper refuses xhigh for gpt-5.1. And declared levels keep the call's own reasoning without
    # an effort, here a summary alone, for azure/gpt-4.1-mini.
    overlaid_unleveled = deployment(f"{EXERCISE_MODEL}-responses-overlay-unleveled", "openai/gpt-5.1",
                                    {DECLARED_EFFORTS: []}, extra_body={"reasoning": {"effort": "high"}})
    overlaid_proxied = deployment(f"{EXERCISE_MODEL}-responses-overlay-proxied", "litellm_proxy/gpt-5.1",
                                  extra_body={"reasoning": {"effort": "xhigh"}})
    declared_summary = deployment(f"{EXERCISE_MODEL}-responses-declared-summary", "azure/gpt-4.1-mini",
                                  {DECLARED_EFFORTS: ["low", "high"]}, **azure)
    # A call that LiteLLM makes through Chat Completions gets that object as a field of its own: an emptied one goes
    # there, and the rest of the extra_body stays.
    overlaid_bridged = deployment(f"{EXERCISE_MODEL}-responses-overlay-bridged", "openai/gpt-5.1",
                                  {DECLARED_EFFORTS: []}, use_chat_completions_api=True,
                                  extra_body={"reasoning": {"effort": "high"}, "store": False})
    # The guard judges whether the model reasons without the call's additional_drop_params: gpt-4o under a name with
    # a path, which does not reason, loses a default summary that a drop of reasoning.effort leaves, and keeps it where
    # the deployment declares levels or says that its model reasons.
    summary_default = {ADDITIONAL_DROPS: ["reasoning.effort"],
                       "extra_body": {"reasoning_effort": {"summary": "auto"}}}
    folded_team_summary = deployment(f"{EXERCISE_MODEL}-responses-effort-team-summary", "openai/team/gpt-4o",
                                     **summary_default)
    folded_team_declared = deployment(f"{EXERCISE_MODEL}-responses-effort-team-declared", "openai/team/gpt-4o",
                                      {DECLARED_EFFORTS: ["low", "high"]}, **summary_default)
    folded_team_reasons = deployment(f"{EXERCISE_MODEL}-responses-effort-team-reasons", "openai/team/gpt-4o",
                                     {"supports_reasoning": True}, **summary_default)
    router = importlib.import_module(ROUTER_MODULE).Router(
        model_list=[*(target for target, _ in (*refused, *kept)),
                    *(target for target, _, _ in (*responses, *levels, *inner)), *relayed, defaulted, undeclared,
                    lowered, strict, overlaid, overlaid_low, both, allowed_low, split, chat_only, folded, folded_chat,
                    overlaid_default, overlaid_refused, overlaid_dropped, folded_dropped, folded_declared,
                    folded_declared_default, folded_declared_summary, folded_default_summary, folded_summary_only,
                    folded_auto_summary, folded_plain_default, folded_none_dropped, folded_none_effort,
                    folded_own_none, overlaid_summary, overlaid_shadowed, overlaid_unleveled, overlaid_proxied,
                    declared_summary, overlaid_bridged, folded_team_summary, folded_team_declared,
                    folded_team_reasons])

    class Recorder(CustomLogger):
        """A deployment hook after the guard's, which records the type and the arguments of each call."""

        def __init__(self):
            super().__init__()
            self.calls = []

        async def async_pre_call_deployment_hook(self, kwargs, call_type):
            self.calls.append((getattr(call_type, "value", call_type), dict(kwargs)))

    recorder = Recorder()

    async def answers():
        found = []
        for target, params in (*refused, *kept):
            response = await router.acompletion(
                model=target["model_name"], messages=[{"role": "user", "content": EXERCISE_MODEL}], **params)
            found.append(response.choices[0].message.content)
        for target, params, _ in responses:
            await router.aresponses(model=target["model_name"], input=EXERCISE_MODEL, **params)
        for target in relayed:
            await router.aanthropic_messages(model=target["model_name"], max_tokens=16, temperature=0,
                                             messages=[{"role": "user", "content": EXERCISE_MODEL}])
        for target, params, _ in levels:
            await router.acompletion(model=target["model_name"], messages=[{"role": "user", "content": EXERCISE_MODEL}],
                                     **params)
        await router.acompletion(model=defaulted["model_name"], messages=[{"role": "user", "content": EXERCISE_MODEL}])
        await router.acompletion(model=undeclared["model_name"], messages=[{"role": "user", "content": EXERCISE_MODEL}])
        await router.acompletion(model=lowered["model_name"], messages=[{"role": "user", "content": EXERCISE_MODEL}],
                                 temperature=0)
        await router.acompletion(model=strict["model_name"], messages=[{"role": "user", "content": EXERCISE_MODEL}],
                                 temperature=0)
        await router.aresponses(model=overlaid["model_name"], input=EXERCISE_MODEL)
        await router.aresponses(model=overlaid_low["model_name"], input=EXERCISE_MODEL, temperature=0)
        await router.acompletion(model=both["model_name"], messages=[{"role": "user", "content": EXERCISE_MODEL}])
        await router.aresponses(model=allowed_low["model_name"], input=EXERCISE_MODEL, temperature=0)
        await router.acompletion(model=split["model_name"], messages=[{"role": "user", "content": EXERCISE_MODEL}],
                                 logprobs=True)
        await router.acompletion(model=chat_only["model_name"], messages=[{"role": "user", "content": EXERCISE_MODEL}],
                                 tools=tool)
        await router.aresponses(model=folded["model_name"], input=EXERCISE_MODEL, reasoning={"summary": "auto"})
        await router.aresponses(model=folded_chat["model_name"], input=EXERCISE_MODEL)
        await router.aresponses(model=overlaid_default["model_name"], input=EXERCISE_MODEL, reasoning={"effort": "low"})
        await router.aresponses(model=overlaid_refused["model_name"], input=EXERCISE_MODEL)
        await router.aresponses(model=overlaid_dropped["model_name"], input=EXERCISE_MODEL)
        await router.aresponses(model=folded_dropped["model_name"], input=EXERCISE_MODEL)
        await router.aresponses(model=folded_declared["model_name"], input=EXERCISE_MODEL)
        await router.aresponses(model=folded_declared_default["model_name"], input=EXERCISE_MODEL,
                                reasoning={"effort": DEFAULT_EFFORT, "summary": "auto"})
        await router.aresponses(model=folded_declared_summary["model_name"], input=EXERCISE_MODEL,
                                reasoning={"summary": "auto"})
        await router.aresponses(model=folded_default_summary["model_name"], input=EXERCISE_MODEL)
        await router.aresponses(model=folded_summary_only["model_name"], input=EXERCISE_MODEL)
        automatic = getattr(litellm, "reasoning_auto_summary", False)
        litellm.reasoning_auto_summary = True
        try:
            await router.aresponses(model=folded_auto_summary["model_name"], input=EXERCISE_MODEL,
                                    reasoning_effort="low")
        finally:
            litellm.reasoning_auto_summary = automatic
        await router.aresponses(model=folded_plain_default["model_name"], input=EXERCISE_MODEL)
        await router.aresponses(model=folded_none_dropped["model_name"], input=EXERCISE_MODEL)
        await router.aresponses(model=folded_none_effort["model_name"], input=EXERCISE_MODEL)
        await router.aresponses(model=folded_own_none["model_name"], input=EXERCISE_MODEL, reasoning={"effort": "none"})
        await router.aresponses(model=overlaid_summary["model_name"], input=EXERCISE_MODEL,
                                reasoning={"effort": "high"})
        await router.aresponses(model=overlaid_shadowed["model_name"], input=EXERCISE_MODEL,
                                reasoning={"summary": "auto"})
        await router.aresponses(model=overlaid_unleveled["model_name"], input=EXERCISE_MODEL,
                                reasoning={"effort": "low", "summary": "auto"})
        await router.aresponses(model=overlaid_proxied["model_name"], input=EXERCISE_MODEL, reasoning={"effort": "low"})
        await router.aresponses(model=declared_summary["model_name"], input=EXERCISE_MODEL,
                                reasoning={"summary": "auto"})
        await router.aresponses(model=overlaid_bridged["model_name"], input=EXERCISE_MODEL)
        for target in (folded_team_summary, folded_team_declared, folded_team_reasons):
            await router.aresponses(model=target["model_name"], input=EXERCISE_MODEL)
        for target, params, _ in inner:
            with contextlib.suppress(Exception):
                await router.aresponses(model=target["model_name"], input=EXERCISE_MODEL, num_retries=0, **params)
        return found

    def changed_as_expected(call, params, changed):
        for name, value in params.items():
            if name == ALLOWED_PARAMETERS:
                continue
            expected = changed.get(name, value)
            if (name in call) if expected is None else (call.get(name) != expected):
                return False
        return True

    def endpoint(call_type):
        return "responses" if responses_call(call_type) else "messages" if messages_call(call_type) else "chat"

    callbacks, renames = litellm.callbacks, getattr(litellm, "model_alias_map", None)
    credentials = getattr(litellm, "credential_list", None)
    litellm.callbacks = [*(callbacks if handler in callbacks else [*callbacks, handler]), recorder]
    litellm.model_alias_map = {**(renames if isinstance(renames, dict) else {}), **aliases}
    litellm.credential_list = [*(credentials if isinstance(credentials, list) else ()), credential]
    try:
        answered = asyncio.run(answers()) == [EXERCISE_CONTENT] * (len(refused) + len(kept))
    finally:
        litellm.callbacks, litellm.model_alias_map, litellm.credential_list = callbacks, renames, credentials
    seen = {}
    for call_type, kwargs in recorder.calls:
        info = kwargs.get("model_info")
        seen.setdefault((info.get("id") if isinstance(info, dict) else None, endpoint(call_type)), kwargs)
    left = [seen.get((target["model_name"], "chat")) for target, _ in kept]
    sent = [seen.get((target["model_name"], "messages")) for target in relayed]
    judged = [(seen.get((target["model_name"], "responses")), params, changed) for target, params, changed in responses]
    efforts = [(seen.get((target["model_name"], "chat")) or {}).get("reasoning_effort")
               for target, _, _ in (*levels, *inner)]
    default = (seen.get((defaulted["model_name"], "chat")) or {}).get("extra_body")
    unknown_default = (seen.get((undeclared["model_name"], "chat")) or {}).get("extra_body")
    low_default = seen.get((lowered["model_name"], "chat")) or {}
    strict_default = seen.get((strict["model_name"], "chat")) or {}
    overlay = (seen.get((overlaid["model_name"], "responses")) or {}).get("extra_body")
    low_overlay = seen.get((overlaid_low["model_name"], "responses")) or {}
    both_defaults = (seen.get((both["model_name"], "chat")) or {}).get("extra_body")
    allowed_overlay = seen.get((allowed_low["model_name"], "responses")) or {}
    split_call = seen.get((split["model_name"], "chat")) or {}
    chat_only_call = seen.get((chat_only["model_name"], "chat")) or {}
    folded_call = seen.get((folded["model_name"], "responses")) or {}
    folded_chat_call = seen.get((folded_chat["model_name"], "responses")) or {}
    overlaid_default_call = seen.get((overlaid_default["model_name"], "responses")) or {}
    overlaid_refused_call = seen.get((overlaid_refused["model_name"], "responses")) or {}
    overlaid_dropped_call = seen.get((overlaid_dropped["model_name"], "responses")) or {}
    folded_dropped_call = seen.get((folded_dropped["model_name"], "responses")) or {}
    folded_declared_call = seen.get((folded_declared["model_name"], "responses")) or {}
    declared_default_call = seen.get((folded_declared_default["model_name"], "responses")) or {}
    declared_summary_call = seen.get((folded_declared_summary["model_name"], "responses")) or {}
    default_summary_call = seen.get((folded_default_summary["model_name"], "responses")) or {}
    summary_only_call = seen.get((folded_summary_only["model_name"], "responses")) or {}
    auto_summary = ((seen.get((folded_auto_summary["model_name"], "responses")) or {}).get("extra_body") or {}).get(
        "reasoning") or {}
    plain_default_call = seen.get((folded_plain_default["model_name"], "responses")) or {}
    none_dropped_call = seen.get((folded_none_dropped["model_name"], "responses")) or {}
    none_effort_call = seen.get((folded_none_effort["model_name"], "responses")) or {}
    own_none_call = seen.get((folded_own_none["model_name"], "responses")) or {}
    overlaid_summary_call = seen.get((overlaid_summary["model_name"], "responses")) or {}
    overlaid_shadowed_call = seen.get((overlaid_shadowed["model_name"], "responses")) or {}
    overlaid_unleveled_call = seen.get((overlaid_unleveled["model_name"], "responses")) or {}
    overlaid_proxied_call = seen.get((overlaid_proxied["model_name"], "responses")) or {}
    declared_summary_own = seen.get((declared_summary["model_name"], "responses")) or {}
    overlaid_bridged_call = seen.get((overlaid_bridged["model_name"], "responses")) or {}
    team_summaries = [(seen.get((target["model_name"], "responses")) or {}).get("reasoning")
                      for target in (folded_team_summary, folded_team_declared, folded_team_reasons)]
    return (answered and all(call is not None and call.get("temperature") == 0 for call in (*left, *sent))
            and all(call is not None and changed_as_expected(call, params, changed) for call, params, changed in judged)
            and efforts == [effort for _, _, effort in (*levels, *inner)] and default == {"reasoning_effort": "xhigh"}
            and unknown_default == {}
            and low_default.get("extra_body") == {"reasoning_effort": "low"} and "temperature" not in low_default
            and strict_default.get("extra_body") == {"reasoning_effort": "none"} and "temperature" not in strict_default
            and overlay == {"reasoning": {"summary": "auto", "effort": "minimal"}}
            and low_overlay.get("extra_body") == {"reasoning": {"effort": "low"}} and "temperature" not in low_overlay
            and both_defaults == {"reasoning_effort": "none", "logprobs": True}
            and "temperature" not in allowed_overlay
            and split_call.get("extra_body") == {"reasoning_effort": "none"} and "logprobs" not in split_call
            and chat_only_call.get("extra_body") == {}
            and folded_call.get("reasoning") == {"effort": "low", "summary": "auto"}
            and folded_call.get("extra_body") == {"store": False}
            and folded_chat_call.get("extra_body") == {"reasoning_effort": "high"}
            and "reasoning" not in folded_chat_call
            and overlaid_default_call.get("extra_body") == {"reasoning": {"summary": "auto"}}
            and overlaid_refused_call.get("extra_body") == {} and "reasoning" not in overlaid_refused_call
            and overlaid_dropped_call.get("extra_body") == {} and "reasoning" not in overlaid_dropped_call
            and overlaid_dropped_call.get(ADDITIONAL_DROPS) == ["reasoning"]
            and folded_dropped_call.get("extra_body") == {"reasoning": {"effort": "high"}}
            and folded_dropped_call.get(ADDITIONAL_DROPS) == ["reasoning"]
            and folded_declared_call.get("extra_body") == {"reasoning": {"effort": "high"}}
            and "reasoning" not in folded_declared_call
            and declared_default_call.get("extra_body") == {}
            and declared_default_call.get("reasoning") == {"effort": DEFAULT_EFFORT, "summary": "auto"}
            and declared_summary_call.get("extra_body") == {"reasoning": {"effort": "high", "summary": "auto"}}
            and default_summary_call.get("extra_body") == {"reasoning": {"effort": "high", "summary": "detailed"}}
            and summary_only_call.get("extra_body") == {"reasoning": {"summary": "auto"}}
            and auto_summary.get("effort") == "high" and bool(auto_summary.get("summary"))
            and plain_default_call.get("extra_body") == {}
            and plain_default_call.get("reasoning") == {"effort": DEFAULT_EFFORT}
            and none_dropped_call.get("extra_body") == {"reasoning": {"effort": "low"}}
            and none_effort_call.get("extra_body") == {"reasoning": {"effort": "low"}}
            and own_none_call.get("extra_body") == {"reasoning": {"effort": "low", "summary": "detailed"}}
            and overlaid_summary_call.get("extra_body") == {"reasoning": {"summary": "auto"}}
            and overlaid_summary_call.get("reasoning") == {"effort": "high"}
            and overlaid_shadowed_call.get("extra_body") == {} and "reasoning" not in overlaid_shadowed_call
            and overlaid_unleveled_call.get("extra_body") == {"reasoning": {}}
            and overlaid_unleveled_call.get("reasoning") == {"summary": "auto"}
            and overlaid_proxied_call.get("extra_body") == {"reasoning": {}}
            and overlaid_proxied_call.get("reasoning") == {"effort": "low"}
            and declared_summary_own.get("reasoning") == {"summary": "auto"}
            and overlaid_bridged_call.get("extra_body") == {"store": False}
            and team_summaries == [None, {"summary": "auto"}, {"summary": "auto"}])


def exercise_websocket_turns():
    """A connection to a provider's native Responses WebSocket, opened the way LiteLLM opens it (_aresponses_websocket,
    without its decorator and without the provider), and its turns filled in the way LiteLLM fills them
    (ResponsesWebSocketStreaming._with_request_defaults): the deployment hook keeps the deployment's defaults of the
    connection, a turn gets those where it sets none, and each turn loses what the deployment refuses for it."""
    from types import SimpleNamespace

    from litellm.types.utils import CallTypes

    module = importlib.import_module(RESPONSES_MAIN_MODULE)
    streaming = importlib.import_module(RESPONSES_STREAMING_MODULE).ResponsesWebSocketStreaming
    opened = {}

    async def open_connection(**kwargs):
        opened.update(kwargs)

    async def opening(model, params, info):
        # As LiteLLM's client decorator: the deployment hook, then the call, in one task.
        kept = await handler.async_pre_call_deployment_hook(
            {"model": model, "model_info": {"id": EXERCISE_MODEL, **info}, **params}, CallTypes.aresponses_websocket)
        await module._aresponses_websocket.__wrapped__(
            websocket=None, api_base=EXERCISE_OPENAI, api_key=EXERCISE_MODEL,
            litellm_logging_obj=SimpleNamespace(update_from_kwargs=lambda **kwargs: None), **kept)

    def connection(model, info=None, **params):
        opened.clear()
        original = module.base_llm_http_handler.async_responses_websocket
        module.base_llm_http_handler.async_responses_websocket = open_connection
        try:
            asyncio.run(opening(model, params, info or {}))
        finally:
            module.base_llm_http_handler.async_responses_websocket = original
        return opened.get("request_defaults")

    def turn(defaults, frame):
        return streaming._with_request_defaults(SimpleNamespace(request_defaults=defaults), frame)

    def dropping(defaults, frame):
        # With drop_params for the process, which a turn of its own cannot set: LiteLLM drops the effort of a
        # deployment that declares no level over HTTP, not on a turn.
        previous = getattr(litellm, "drop_params", None)
        litellm.drop_params = True
        try:
            return turn(defaults, frame)
        finally:
            litellm.drop_params = previous

    gpt55 = connection("openai/gpt-5.5", reasoning={"effort": "none"}, temperature=0)
    sampled = connection("openai/gpt-5.5", temperature=0)
    gpt4o = connection("openai/gpt-4o")
    gpt5 = connection("openai/gpt-5")
    team = connection("openai/team/gpt-4o", {"reasoning_effort_levels": ["low", "high"]})
    undeclared = connection("openai/gpt-5", {"reasoning_effort_levels": []}, allowed_openai_params=["reasoning"])
    reasons = connection("openai/team/gpt-4o", {"supports_reasoning": True})
    unlisted = connection("openai/team/gpt-4o", {"supports_reasoning": True, "reasoning_effort_levels": []})
    empty = connection("openai/gpt-5", {"reasoning_effort_levels": []})
    defaulted = connection("openai/gpt-5", {"reasoning_effort_levels": []}, extra_body={"reasoning_effort": "high"})
    allowed = connection("openai/gpt-5.1", {"reasoning_effort_levels": []}, allowed_openai_params=["reasoning"],
                         temperature=0)
    allows_sampling = connection("openai/gpt-5.5", allowed_openai_params=["temperature"], temperature=0)
    beyond = connection("openai/gpt-5.1", {"reasoning_effort_levels": ["low", "xhigh"]}, temperature=0)
    sentinel = connection("openai/gpt-5", {"reasoning_effort_levels": []}, reasoning_effort=DEFAULT_EFFORT)
    declared = connection("openai/gpt-5.1", {"reasoning_effort_levels": ["low", "high"]})
    folded = connection("openai/gpt-5", {"reasoning_effort_levels": []},
                        extra_body={"reasoning_effort": {"effort": "high", "summary": "detailed"}})
    scalar = connection("openai/gpt-5.1", {"reasoning_effort_levels": ["low", "high"]},
                        extra_body={"reasoning_effort": "xhigh"})
    create = {"type": "response.create", "input": EXERCISE_MODEL}
    none, high = {"reasoning": {"effort": "none"}}, {"reasoning": {"effort": "high"}}
    nested = {"type": "response.create", "response": {"input": EXERCISE_MODEL}}
    # A turn that sets neither gets the deployment's reasoning and temperature, which the model takes then; a turn's own
    # temperature stays; a turn that reasons loses the deployment's temperature, which the model refuses then; a model
    # that does not reason loses the reasoning of a turn, here in the nested form; gpt-5, which takes no effort of
    # none, gets its weakest level, with the rest of the reasoning object; a deployment that declares the level, or
    # says that its model reasons, keeps it, although LiteLLM's mapper of the Responses API, which a turn does not go
    # through, judges its name as that of a model that does not reason; and one that declares no level loses the
    # effort, also when it allows the reasoning object or says that its model reasons, in either form, and keeps the
    # summary, and gpt-5.1 that does so keeps the deployment's temperature beside its default effort of none; also the
    # reasoning_effort that the deployment's extra_body lays over a turn, which goes into the turn's reasoning object.
    # gpt-5.5 loses the deployment's temperature beside high also where the deployment allows the temperature,
    # and gpt-5.1 beside xhigh, which it declares and the price table does not mark, in either form. reasoning_effort
    # goes into the reasoning object first, without overriding the turn's own fields, also an effort of default that the
    # turn selects, flat or nested, and then gets the level that the deployment takes. An effort of default goes where
    # the deployment declares its levels, also a scalar default that LiteLLM fills into the reasoning object, and stays
    # where it declares none, as over HTTP. Declared levels keep a turn's reasoning without an effort, such as a summary
    # alone, which a model that does not reason loses. Without the guard's defaults, LiteLLM would send each turn as it
    # fills it in.
    return (turn(gpt55, {**create}) == {**create, **none, "temperature": 0}
            and turn(gpt55, {**create, **none, "temperature": 0.5}) == {**create, **none, "temperature": 0.5}
            and turn(sampled, {**create, **high}) == {**create, **high}
            and turn(gpt4o, {**nested, "response": {**nested["response"], "reasoning": {"effort": "low"}}}) == nested
            and turn(gpt5, {**create, "reasoning": {"effort": "none", "summary": "auto"}})
            == {**create, "reasoning": {"effort": "minimal", "summary": "auto"}}
            and turn(team, {**create, "reasoning": {"effort": "low"}}) == {**create, "reasoning": {"effort": "low"}}
            and turn(reasons, {**create, "reasoning": {"effort": "low"}}) == {**create, "reasoning": {"effort": "low"}}
            and turn(undeclared, {**create, **high}) == create
            and turn(unlisted, {**create, "reasoning": {"effort": "low"}}) == create
            and turn(unlisted, {**nested, "response": {**nested["response"], **high}}) == nested
            and turn(empty, {**create, "reasoning": {"effort": "low", "summary": "auto"}})
            == {**create, "reasoning": {"summary": "auto"}}
            and turn(empty, {**nested, "response": {**nested["response"], **high}}) == nested
            and turn(defaulted, {**create, "reasoning": {"summary": "auto"}})
            == {**create, "reasoning": {"summary": "auto"}}
            and dropping(allowed, {**create, **high}) == {**create, "temperature": 0}
            and turn(allowed, {**nested, "response": {**nested["response"], **high}})
            == {**nested, "response": {**nested["response"], "temperature": 0}}
            and turn(allows_sampling, {**create, **high}) == {**create, **high}
            and turn(beyond, {**create, "reasoning": {"effort": "xhigh"}})
            == {**create, "reasoning": {"effort": "xhigh"}}
            and turn(beyond, {**nested, "response": {**nested["response"], "reasoning": {"effort": "xhigh"}}})
            == {**nested, "response": {**nested["response"], "reasoning": {"effort": "xhigh"}}}
            and turn(sentinel, {**create}) == create
            and turn(declared, {**create, "reasoning": {"effort": DEFAULT_EFFORT, "summary": "auto"}})
            == {**create, "reasoning": {"summary": "auto"}}
            and turn(gpt5, {**create, "reasoning": {"effort": DEFAULT_EFFORT}})
            == {**create, "reasoning": {"effort": DEFAULT_EFFORT}}
            and turn(folded, {**create}) == {**create, "reasoning": {"summary": "detailed"}}
            and turn(folded, {**create, "reasoning": {"summary": "auto"}}) == {**create, "reasoning": {"summary": "auto"}}
            and turn(scalar, {**create}) == {**create, "reasoning": {"effort": "high"}}
            and turn(scalar, {**create, "reasoning": {"effort": DEFAULT_EFFORT, "summary": "auto"}})
            == {**create, "reasoning": {"summary": "auto"}}
            and turn(scalar, {**nested, "response": {**nested["response"], "reasoning": {"effort": DEFAULT_EFFORT}}})
            == nested
            and turn(team, {**create, "reasoning": {"summary": "auto"}}) == {**create, "reasoning": {"summary": "auto"}}
            and turn(gpt4o, {**create, "reasoning": {"summary": "auto"}}) == create)


def exercise_unshared_effort_levels():
    """Whether other deployments of a model leave the reasoning levels of an undeclared deployment of the model as the
    catalog as loaded has them, both those that the proxy's /model/info shows and those that the guard sends. LiteLLM's
    router registers a deployment of azure/gpt-5-mini and one of openai/gpt-5-mini, which declare high only and mark
    low as refused: LiteLLM's lookups for /model/info (MODEL_INFO_LOOKUPS) then find those for an undeclared deployment
    of either, the lookup of the base model or model for openai/gpt-5-mini and, as it finds nothing for an Azure
    deployment without a base model, the other for azure/gpt-5-mini. The guard's replacements show what they showed
    before the registrations, also through the proxy's /model/info, a deployment's own declaration still shows, and the
    guard reads the same levels for each deployment. The registrations stay in LiteLLM's model table in the process:
    no other exercise reads gpt-5-mini."""
    proxy = importlib.import_module(PROXY_SERVER_MODULE)
    models = ("azure/gpt-5-mini", "openai/gpt-5-mini")

    def deployment(name, model, **info):
        params = {"model": model, "api_key": EXERCISE_MODEL}
        if model.startswith("azure/"):
            params.update(api_base=EXERCISE_AZURE_OPENAI, api_version="2025-04-01-preview")
        return {"model_name": name, "litellm_params": params, "model_info": {"id": name, **info}}

    def shown(model, **info):
        found = proxy._enrich_model_info_with_litellm_data(deployment(EXERCISE_MODEL, model, **info))["model_info"]
        return {name: found.get(name) for name in LEVEL_FIELDS}

    def read():
        return [(shown(model), catalog_efforts(deployment(EXERCISE_MODEL, model))) for model in models]

    lookups = [getattr(getattr(proxy, name, None), "cetirun_original", None) for name in MODEL_INFO_LOOKUPS]
    before = read()
    sibling = {DECLARED_EFFORTS: ["high"], "supports_low_reasoning_effort": False}
    siblings = [deployment(f"{EXERCISE_MODEL}-sibling-{index}", model, **sibling) for index, model in enumerate(models)]
    importlib.import_module(ROUTER_MODULE).Router(model_list=siblings)
    return (all(lookups)
            and all((lookups[0](model=deployment(EXERCISE_MODEL, model)) or lookups[1](model)).get(DECLARED_EFFORTS)
                    == ["high"] for model in models)
            and read() == before and all(levels is not None and "low" in levels for _, levels in before)
            and shown(models[1], **{DECLARED_EFFORTS: ["low"]})[DECLARED_EFFORTS] == ["low"])


def exercise_patches():
    """Each replaced LiteLLM function, called the way LiteLLM calls it, the router's records that the failure hook
    reads, and LiteLLM's rules and hook that the guard's changes to a call depend on: True for what works, False or
    the error otherwise. The image build requires True for each, so a LiteLLM upgrade that calls such a function by
    another name or with other arguments, keeps those records otherwise, or no longer takes the guard's changes to
    a call, fails the build. Without this check, LiteLLM 1.108.3 failed every GET /v1/models with 500 and wrote
    LiteLLM's form of the mark again, and with LiteLLM 1.110.1 the parameters that the guard removed reached the
    provider.
    """
    exercises = {
        "mark_form": exercise_mark_form,
        "failover_past_affinity": exercise_failover_past_affinity,
        "router_alias_listing": exercise_router_alias_listing,
        "savings_provider_lookup": exercise_savings_provider_lookup,
        "credentials_cooldown": exercise_credentials_cooldown,
        "credentials_answer": exercise_credentials_answer,
        "kept_upstream_limits": exercise_kept_upstream_limits,
        "table_limits": exercise_table_limits,
        "reasoning_rules": exercise_reasoning_rules,
        "call_changes": exercise_call_changes,
        "websocket_turns": exercise_websocket_turns,
        "unshared_effort_levels": exercise_unshared_effort_levels,
    }
    results = {}
    # The exercises fail requests and a credential on purpose; their log lines, and LiteLLM's, would read as failures
    # of the build. LiteLLM's router also logs an error for an Azure deployment of the exercises whose model the price
    # table does not have.
    loggers = (verbose_proxy_logger, verbose_logger, verbose_router_logger)
    disabled = [logger.disabled for logger in loggers]
    for logger in loggers:
        logger.disabled = True
    try:
        for name, exercise in exercises.items():
            try:
                results[name] = bool(exercise())
            except Exception as error:  # noqa: BLE001
                results[name] = f"{type(error).__name__}: {error}"
    finally:
        for logger, was in zip(loggers, disabled):
            logger.disabled = was
    return results


def azure_openai(deployment):
    """Whether a deployment is on Azure OpenAI, by LiteLLM's provider prefix of its model."""
    params = deployment.get("litellm_params") if isinstance(deployment, dict) else None
    model = params.get("model") if isinstance(params, dict) else None
    return isinstance(model, str) and model.startswith("azure/")


def strip_azure_refused_fields(request_input):
    """Remove from a Responses API request's input, in place, what Azure OpenAI refuses in items that another
    provider returned; (reasoning statuses removed, item IDs removed).

    The status of a reasoning item goes: Azure OpenAI takes the status of a
    message. The ID of any other item goes when it is longer than Azure OpenAI
    takes; an ID LiteLLM marked (encitem_) stays, as LiteLLM reads and restores
    it itself. A reasoning item's ID is left to encrypted content affinity,
    which removes it with the encrypted content that another deployment
    produced. The list is changed in place, as LiteLLM forwards it and its
    fallback hops share it.
    """
    if not isinstance(request_input, list):
        return 0, 0
    statuses = ids = 0
    for index, item in enumerate(request_input):
        if not isinstance(item, dict):
            continue
        drop = set()
        if item.get("type") == "reasoning":
            if REASONING_STATUS in item:
                drop.add(REASONING_STATUS)
                statuses += 1
        else:
            item_id = item.get("id")
            if isinstance(item_id, str) and len(item_id) > AZURE_MAX_ITEM_ID and not item_id.startswith(MARKED_ITEM_ID):
                drop.add("id")
                ids += 1
        if drop:
            request_input[index] = {key: value for key, value in item.items() if key not in drop}
    return statuses, ids

def marked_content(content):
    """Whether encrypted_content carries the producing deployment in either form of the mark."""
    if content.startswith(MARKED_CONTENT):
        return True
    return read_marked_content(content)[0] is not None


def unmarked_encrypted_reasoning(item):
    """Whether an input item is encrypted reasoning that carries no mark of the deployment that produced it."""
    if not isinstance(item, dict) or item.get("type") != "reasoning":
        return False
    content = item.get("encrypted_content")
    if not isinstance(content, str) or not content or marked_content(content):
        return False
    item_id = item.get("id")
    return not (isinstance(item_id, str) and item_id.startswith(MARKED_ITEM_ID))


def shortened_encrypted_reasoning(item):
    """Whether an input item is encrypted reasoning a client shortened, which no deployment can read."""
    if not isinstance(item, dict) or item.get("type") != "reasoning":
        return False
    content = item.get("encrypted_content")
    return isinstance(content, str) and SHORTENED in content


def readable(value):
    """Whether a reasoning item's summary or content carries text a model can read."""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(isinstance(block, dict) and bool(block.get("text")) for block in value)
    return False


def affinity_enabled(model):
    """Whether LiteLLM's encrypted content affinity applies to requests for the model."""
    for callback in getattr(litellm, "callbacks", None) or ():
        if type(callback).__name__ != AFFINITY_CHECK:
            continue
        enabled = getattr(callback, "_is_enabled_for_model_group", None)
        try:
            return bool(enabled(model)) if callable(enabled) else True
        except Exception:  # noqa: BLE001
            return True
    return False


def strip_unmarked_reasoning(request_input):
    """Remove unmarked or shortened encrypted reasoning, in place; the number of items changed.

    Like LiteLLM's own stripping, an item keeps its readable summary without
    encrypted_content and id, and an item with nothing readable is dropped.
    The list is changed in place: LiteLLM forwards this list, and its fallback
    hops share it.
    """
    if not isinstance(request_input, list):
        return 0
    kept, changed = [], 0
    for item in request_input:
        if not (unmarked_encrypted_reasoning(item) or shortened_encrypted_reasoning(item)):
            kept.append(item)
            continue
        changed += 1
        if readable(item.get("summary")) or readable(item.get("content")):
            kept.append({key: value for key, value in item.items() if key not in ("encrypted_content", "id")})
    if changed:
        request_input[:] = kept
    return changed


class UnreadableReasoningFallback(Exception):
    """Ends a fallback that follows a deployment's refusal of encrypted reasoning."""


def unreadable_reasoning_refusal(request_kwargs):
    """The refusal of a request's encrypted reasoning when the request is a fallback after it, else None."""
    if not isinstance(request_kwargs, dict):
        return None
    for name in METADATA_BUCKETS:
        bucket = request_kwargs.get(name)
        if not isinstance(bucket, dict) or not bucket.get("attempted_fallbacks"):
            continue
        for attempt in bucket.get("previous_models") or ():
            text = attempt.get("exception_string") if isinstance(attempt, dict) else None
            if isinstance(text, str) and any(marker in text for marker in UNREADABLE_REASONING):
                return text
    return None


def refusal_error(model, text):
    """The error that ends the fallback: the deployment's refusal again, as a 400 the client recognizes."""
    error_class = getattr(litellm, "BadRequestError", None)
    if error_class is not None:
        try:
            return error_class(message=text, model=model, llm_provider="")
        except Exception:  # noqa: BLE001
            pass
    return UnreadableReasoningFallback(text)


def routing_router(model, request_kwargs):
    """The auto router that chose model for the request, or None when no router did."""
    if not isinstance(request_kwargs, dict):
        return None
    for name in METADATA_BUCKETS:
        bucket = request_kwargs.get(name)
        decision = bucket.get(ROUTING_DECISION) if isinstance(bucket, dict) else None
        router = decision.get(ROUTER_NAME) if isinstance(decision, dict) else None
        if isinstance(router, str) and router and router != model:
            return router
    return None


def responses_call(call_type):
    """Whether LiteLLM makes the call through its Responses API, by the call type of the deployment hook."""
    value = getattr(call_type, "value", call_type)
    return isinstance(value, str) and value in RESPONSES_CALL_TYPES


def messages_call(call_type):
    """Whether the call is one of LiteLLM's Messages API, by the call type of the deployment hook."""
    value = getattr(call_type, "value", call_type)
    return isinstance(value, str) and value in MESSAGES_CALL_TYPES


def websocket_call(call_type):
    """Whether the call opens a connection to a provider's native Responses WebSocket, by the call type of the
    deployment hook."""
    value = getattr(call_type, "value", call_type)
    return isinstance(value, str) and value in RESPONSES_WEBSOCKET_CALL_TYPES


def messages_translated(deployment):
    """Whether LiteLLM sends a Messages API call to the deployment through another API, or False when it sends it
    through the Messages API itself, or the guard cannot tell.

    LiteLLM's own choice (messages_target): a deployment without a configuration of the Messages API, such as one of
    OpenAI or Azure OpenAI, gets the call through the Responses API, or else through Chat Completions. LiteLLM then
    makes that call, and calls the deployment hook again for it, with that call's parameters. A provider that signs in
    on the lookup of a call's provider (github_copilot, chatgpt) is not asked, as for resolved_provider.
    """
    params = deployment["litellm_params"]
    provider = params.get("custom_llm_provider")
    provider = provider if isinstance(provider, str) and provider else None
    api_base = params.get("api_base") if isinstance(params.get("api_base"), str) else None
    try:
        if importlib.import_module(PROVIDER_LOGIC_MODULE).declared_authenticating_provider(params["model"],
                                                                                           provider) is not None:
            return False
        target = importlib.import_module(MESSAGES_DISPATCH_MODULE).messages_target(
            params["model"], provider, deployment.get("model_info"), api_base)
    except Exception:  # noqa: BLE001
        return False
    target = getattr(target, "value", target)
    return isinstance(target, str) and target in TRANSLATED_MESSAGES


def effort_level(value):
    """The level of a reasoning effort, given as a level or as an object with one, as the Responses API's reasoning
    gives it, or None."""
    if isinstance(value, dict):
        value = value.get("effort")
    return value if isinstance(value, str) else None


def drops_params(request_kwargs):
    """Whether LiteLLM drops the parameters that it refuses for the call: by litellm.drop_params, or by the call's own
    drop_params, which a deployment can give as text."""
    value = request_kwargs.get("drop_params")
    if isinstance(value, str):
        value = value.strip().lower() == "true"
    return getattr(litellm, "drop_params", None) is True or value is True


def configured_drops(request_kwargs):
    """The parameters that the call has LiteLLM remove before it maps them (additional_drop_params), which a request or
    a deployment sets: names, and paths into a parameter such as reasoning.effort. LiteLLM reads them from a list."""
    drops = request_kwargs.get(ADDITIONAL_DROPS) if isinstance(request_kwargs, dict) else None
    return tuple(path for path in drops if isinstance(path, str)) if isinstance(drops, list) else ()


def without_configured_drops(params, drops):
    """A copy of the parameters without what the call's additional_drop_params remove: a parameter by its name, and a
    field inside one by its path (LiteLLM's delete_nested_value), as LiteLLM's Responses API removes them before its
    mapper."""
    kept = {name: value for name, value in params.items() if name not in drops}
    paths = [path for path in drops if "." in path or "[" in path]
    if not paths:
        return kept
    try:
        delete = importlib.import_module(NESTED_PATHS_MODULE).delete_nested_value
        for path in paths:
            kept = dict(delete(kept, path))
    except Exception:  # noqa: BLE001
        pass
    return kept


def chat_extra_body(request_kwargs, packed=()):
    """The extra_body that LiteLLM sends on a Chat Completions call, or None: the call's own, with the call's
    parameters of those named in packed, such as a reasoning summary (SUMMARY_ALIASES), which LiteLLM packs into it for
    a deployment of OpenAI, Azure or Azure AI Foundry (add_provider_specific_params_to_optional_params), without a
    field that the call's additional_drop_params name by its bare name, as LiteLLM then leaves out of the extra_body
    each name that they list, and without what they name by a path (without_configured_drops). None when they name
    extra_body itself, as LiteLLM then neither packs nor sends one, or the call has none."""
    if not isinstance(request_kwargs, dict):
        return None
    extra = request_kwargs.get("extra_body")
    own = {name: request_kwargs[name] for name in packed if request_kwargs.get(name) is not None}
    if not isinstance(extra, dict) and not own:
        return None
    extra = {**(extra if isinstance(extra, dict) else {}), **own}
    drops = configured_drops(request_kwargs)
    kept = without_configured_drops({"extra_body": {name: value for name, value in extra.items() if name not in drops}},
                                    drops).get("extra_body")
    return kept if isinstance(kept, dict) else None


def effort_capability(name):
    """A function of LiteLLM's module that resolves the reasoning effort of a call to a deployment, or None."""
    try:
        return getattr(importlib.import_module(EFFORT_CAPABILITY_MODULE), name)
    except Exception:  # noqa: BLE001
        return None


def chat_reasoning(request_kwargs, deployment):
    """The reasoning effort that LiteLLM sends on a Chat Completions call to the deployment, and whether the levels that
    the deployment declares take it.

    LiteLLM's own resolution (resolved_chat_reasoning). A call whose additional_drop_params name reasoning_effort gets
    no effort: LiteLLM removes it before it checks the call's parameters.
    """
    if "reasoning_effort" in configured_drops(request_kwargs):
        return None, False
    return resolved_chat_reasoning(request_kwargs, deployment)


def resolved_chat_reasoning(request_kwargs, deployment):
    """LiteLLM's resolution of a Chat Completions call's own reasoning_effort (resolve_chat_reasoning), which
    litellm.completion makes before the call's additional_drop_params apply, and before it asks its bridge to the
    Responses API: it rounds the effort to the levels that the deployment declares (reasoning_effort_levels), sends no
    effort for default, and drops, with the call's drop_params, a level that its rules refuse; and whether the
    declaration takes the effort, which LiteLLM then sends also to a model whose parameters lack it
    (deployment_accepts_effort). Without LiteLLM's answer, the call's reasoning_effort.
    """
    effort = request_kwargs.get("reasoning_effort")
    found = deployment_provider(deployment)
    resolve = effort_capability("resolve_chat_reasoning")
    if found is None or resolve is None:
        return effort, False
    name, provider, _ = found
    output = request_kwargs.get("output_config")
    try:
        resolved = resolve(effort, request_kwargs.get("thinking"), output if isinstance(output, dict) else None,
                           model=name, custom_llm_provider=provider, deployment_model_info=deployment.get("model_info"),
                           model_group=None, drop_params=drops_params(request_kwargs)).effort
        return resolved.value, bool(resolved.deployment_accepts_effort)
    except Exception:  # noqa: BLE001  # LiteLLM fails the call on the same error
        return effort, False


def responses_reasoning(request_kwargs, deployment):
    """The reasoning that LiteLLM sends on a Responses API call to the deployment, and whether the levels that the
    deployment declares take its effort.

    LiteLLM takes the call's reasoning object, and only without one reasoning_effort, which a deployment can also set
    in its litellm_params, in its place. It rounds the effort to the levels that the deployment declares
    (resolve_deployment_reasoning_effort). Without LiteLLM's answer, the reasoning as the call gives it.
    """
    reasoning = request_kwargs.get("reasoning")
    if reasoning is None:
        effort = request_kwargs.get("reasoning_effort")
        reasoning = {"effort": effort} if isinstance(effort, str) else effort
    found = deployment_provider(deployment)
    resolve = effort_capability("resolve_deployment_reasoning_effort")
    if reasoning is None or found is None or resolve is None:
        return reasoning, False
    name, provider, _ = found
    try:
        resolved = resolve(reasoning, model=name, custom_llm_provider=provider,
                           deployment_model_info=deployment.get("model_info"), model_group=None,
                           drop_params=drops_params(request_kwargs))
        return resolved.value, bool(resolved.deployment_accepts_effort)
    except Exception:  # noqa: BLE001
        return reasoning, False


def reasoning_rules(provider, name):
    """LiteLLM's class with its rules for the GPT-5 and GPT-6 series, for the provider (openai or azure), or None.

    LiteLLM 1.110.1 renamed the module that holds these classes. The guard imported the earlier name only, the
    import failed, and the rules that read the classes no longer applied. The image build check requires both
    classes.
    """
    for module in REASONING_RULE_MODULES:
        try:
            return getattr(importlib.import_module(f"litellm.llms.{provider}.chat.{module}"), name)
        except Exception:  # noqa: BLE001
            continue
    return None


def foundry_rules():
    """LiteLLM's class with its rules for the GPT-5 and GPT-6 series on Azure AI Foundry (AzureAIGPT5Config), or None."""
    try:
        return importlib.import_module(FOUNDRY_RULES_MODULE).AzureAIGPT5Config
    except Exception:  # noqa: BLE001
        return None


def call_reasoning_rules(deployment):
    """LiteLLM's rules for the GPT-5 and GPT-6 series that apply to a Chat Completions call to the deployment, the
    model name that they judge, and the deployment's provider; None when none of these rules apply.

    LiteLLM picks them for each call by the provider that it resolves for the call (deployment_provider), as follows.
    For the azure provider, also when LiteLLM calls an azure_ai deployment through it, it applies Azure's rules, which
    read the price table's azure/ rows. They judge the call's base_model (from litellm_params, else from model_info),
    else the model. For the openai provider, it applies OpenAI's rules to the model, whatever its base_model. For the
    azure_ai provider (Azure AI Foundry), it applies OpenAI's rules as Foundry's class states them, to the model. An
    Agent's GitHub Copilot route reaches the Agent's Copilot proxy, whose LiteLLM applies OpenAI's rules to the model by
    its own name. Other providers, and another LiteLLM proxy, which knows its own models, apply rules of their own. A
    Responses API call goes by LiteLLM's mapper of that API (responses_mapped).
    """
    found = deployment_provider(deployment)
    if found is None:
        return None
    name, provider, _ = found
    if provider == "azure":
        params = deployment.get("litellm_params") or {}
        info = deployment.get("model_info") if isinstance(deployment.get("model_info"), dict) else {}
        base = params.get("base_model") or info.get("base_model")
        judged = base if isinstance(base, str) and base else name
        rules = reasoning_rules("azure", "AzureOpenAIGPT5Config")
    elif provider == "openai" or (provider == "litellm_proxy" and copilot_groups(deployment)):
        judged, rules = name, reasoning_rules("openai", "OpenAIGPT5Config")
    elif provider == "azure_ai":
        judged, rules = name, foundry_rules()
    else:
        return None
    if rules is None:
        return None
    try:
        series = bool(rules.is_model_gpt_5_model(judged))
    except Exception:  # noqa: BLE001  # LiteLLM fails the call on the same error
        series = True
    return (rules, judged, provider) if series else None


def chat_sent_effort(request_kwargs, deployment, found, checked=False):
    """The level of the reasoning effort that the model gets on a Chat Completions call, by LiteLLM's rules for the
    call (found, from call_reasoning_rules): the effort that LiteLLM sends (chat_reasoning); or None, for the model's
    default effort, when LiteLLM drops a level that these rules refuse, which it does with the call's drop_params unless
    the deployment declares the level. Without drop_params, LiteLLM refuses such a call with 400. An Agent's Copilot
    proxy is another LiteLLM, which judges the effort by its own settings. The reasoning_effort of the call's extra_body
    (chat_extra_body), which LiteLLM neither checks nor drops, reaches the model over one at the top, as the OpenAI SDK
    merges extra_body into the request last: the model gets that, as the guard may have changed it
    (send_taken_effort). At the deployment hook, LiteLLM has taken a deployment's default in extra_body out where the
    request sets its own effort, so the one at the top beside it is the deployment's default too. With checked, the
    effort that LiteLLM's own check of the call judges, before the extra_body goes over the request: the one at the
    top, as LiteLLM resolves it, else the model's default (None).
    """
    rules, judged, provider = found
    if not checked:
        level = effort_level((chat_extra_body(request_kwargs) or {}).get("reasoning_effort"))
        if level is not None:
            return level
    effort = effort_level(chat_reasoning(request_kwargs, deployment)[0])
    if (effort is None or provider not in LISTED_PROVIDERS or not drops_params(request_kwargs)
            or effort in declared_efforts(deployment)):
        return effort
    refuses = getattr(rules, "refuses_reasoning_effort_level", None)
    try:
        return None if refuses is not None and refuses(judged, effort) else effort
    except Exception:  # noqa: BLE001  # LiteLLM fails the call on the same error
        return effort


def refused_sampling(request_kwargs, deployment, responses=False):
    """The sampling parameters of a call that LiteLLM refuses for the deployment's model of the GPT-5 or GPT-6 series.

    A Responses API call goes by LiteLLM's mapper of that API (responses_refused_sampling). A Chat Completions call goes
    by the rules that LiteLLM applies to the call (call_reasoning_rules), in LiteLLM's order (chat_refused_sampling). A
    parameter that the call's additional_drop_params name is LiteLLM's to remove.
    """
    if responses:
        return responses_refused_sampling(request_kwargs, deployment)
    drops = configured_drops(request_kwargs)
    present = [name for name in SAMPLING_PARAMETERS
               if request_kwargs.get(name) is not None and not (name == "temperature" and request_kwargs[name] == 1)
               and name not in drops]
    return chat_refused_sampling(request_kwargs, deployment, present)


def chat_refused_sampling(request_kwargs, deployment, present, own=True):
    """The sampling parameters of a Chat Completions call, of those present, that LiteLLM or the provider refuses for
    the deployment's model of the GPT-5 or GPT-6 series, by the rules that LiteLLM applies to the call
    (call_reasoning_rules).

    First LiteLLM's check of the parameters that it takes for the model (supported_parameters; when the guard does not
    know them, LiteLLM's list for the series), with those that the call allows (allowed_openai_params): a model of the
    series takes top_p, logprobs and top_logprobs only when it takes an effort of none. Then the series' rule: a
    temperature other than 1, and for a model that takes none these parameters too, only while the effort resolves to
    none; the call's allowance does not change this rule. An Agent's Copilot proxy applies OpenAI's rules to its model,
    without the call's allowance. The call's own parameters (own) pass two judges: LiteLLM's check, which reads the
    call's own effort, else the model's default (chat_sent_effort with checked), and the provider, which gets the
    effort of the call's extra_body where it has one, over one at the top (chat_sent_effort). A parameter of the call's
    extra_body (not own) reaches the provider without LiteLLM's check and the call's allowance, so the provider alone
    judges it.
    """
    if not present:
        return []
    found = call_reasoning_rules(deployment)
    if found is None:
        return []
    rules, judged, provider = found
    try:
        takes_none = bool(rules._supports_reasoning_effort_level(judged, "none"))
        stages = (False, True) if own else (False,)
        efforts = [chat_sent_effort(request_kwargs, deployment, found, checked) for checked in stages]
        effort_none = takes_none and all(bool(rules.effort_resolves_to_none(judged, effort)) for effort in efforts)
    except Exception:  # noqa: BLE001
        return list(present)
    if provider in LISTED_PROVIDERS:
        supported = supported_parameters(deployment)
        allowed = allowed_parameters(request_kwargs) if own else frozenset()
    else:
        supported, allowed = None, frozenset()
    if supported is None:
        # LiteLLM's list for a model of the series: it has them when the model takes an effort of none.
        supported = SAMPLING_PARAMETERS if takes_none else ()
    refused = []
    for name in present:
        if name == "temperature":
            if not effort_none:
                refused.append(name)
        elif (name not in supported and name not in allowed) or (takes_none and not effort_none):
            refused.append(name)
    return refused


def responses_dispatch(deployment):
    """The model name and the provider of a Responses API call to the deployment, as LiteLLM's Responses API resolves
    them, or None.

    LiteLLM resolves the provider of the call (deployment_provider), and then the model for that provider
    (resolved_provider): when the call names no provider (custom_llm_provider), an azure_ai deployment that LiteLLM calls
    through the azure provider keeps its prefix, and the mapper reads the price table's azure_ai/ row of the model, where
    the table has one. A responses/ prefix of the model goes.
    """
    found = deployment_provider(deployment)
    if found is None:
        return None
    name, provider, _ = found
    params = deployment["litellm_params"]
    if not (isinstance(params.get("custom_llm_provider"), str) and params["custom_llm_provider"]):
        resolved = resolved_provider(params["model"], provider, params.get("api_base"))
        name, provider = resolved if resolved is not None else (name, provider)
    return name.removeprefix("responses/"), provider


def responses_route(request_kwargs, deployment):
    """How LiteLLM makes a Responses API call to the deployment: its configuration of that API for the provider and
    the model name that the configuration's mapper judges; CHAT_COMPLETIONS when LiteLLM makes the call through Chat
    Completions; None when the guard cannot tell.

    LiteLLM's own choice, for the provider and the model that it resolves for the call (responses_dispatch): it makes
    the call through Chat Completions when it has no configuration of the Responses API for the provider, or when the
    deployment asks for that (use_chat_completions_api, or a model under openai/chat_completions/)
    (will_bridge_to_chat_completions). For such a call, it calls the deployment hook again with the call's type of
    Chat Completions. Otherwise its configuration's mapper judges the model by that name
    (_resolve_responses_api_provider_config).
    """
    dispatch = responses_dispatch(deployment)
    if dispatch is None:
        return None
    name, provider = dispatch
    params, info = deployment["litellm_params"], deployment.get("model_info")
    api_base = params.get("api_base") if isinstance(params.get("api_base"), str) else None
    chat = bool(request_kwargs.get(USE_CHAT_COMPLETIONS)) if isinstance(request_kwargs, dict) else False
    try:
        responses_api = importlib.import_module(RESPONSES_MAIN_MODULE)
        if responses_api.will_bridge_to_chat_completions(params["model"], provider, chat, info, api_base):
            return CHAT_COMPLETIONS
        config = responses_api._resolve_responses_api_provider_config(name, provider, info, api_base)
    except Exception:  # noqa: BLE001  # LiteLLM fails the call on the same error
        return None
    return (config, name) if config is not None else CHAT_COMPLETIONS


def responses_sent(request_kwargs, deployment, overlaid=False):
    """The sampling parameters and the reasoning that LiteLLM's Responses API gives its mapper for a call to the
    deployment: the reasoning that it sends (responses_reasoning), without what the call's additional_drop_params
    remove, a whole parameter or a field such as reasoning.effort (without_configured_drops). With overlaid, the
    reasoning that the provider gets in its place: a reasoning object of the call's extra_body (overlaid_reasoning)."""
    params = {key: request_kwargs[key] for key in RESPONSES_SAMPLING_PARAMETERS if request_kwargs.get(key) is not None}
    reasoning = responses_reasoning(request_kwargs, deployment)[0]
    if reasoning is not None:
        params["reasoning"] = reasoning
    sent = without_configured_drops(params, configured_drops(request_kwargs))
    overlay = overlaid_reasoning(request_kwargs) if overlaid else None
    return sent if overlay is None else {**sent, "reasoning": overlay}


def overlaid_reasoning(request_kwargs):
    """The reasoning object of a Responses API call's extra_body (EXTRA_BODY_REASONING), or None. LiteLLM lays the
    call's extra_body over the request that its mapper built, as it is, without the call's drop settings, so the
    provider gets that object in place of the reasoning that the mapper judged."""
    extra = request_kwargs.get("extra_body")
    reasoning = extra.get("reasoning") if isinstance(extra, dict) else None
    return reasoning if isinstance(reasoning, dict) else None


def responses_mapped(request_kwargs, deployment, overlaid=False, sampling=None, allowance=True):
    """What LiteLLM's Responses API sends of a call's sampling parameters and its reasoning (responses_sent) to the
    deployment, or None when LiteLLM makes the call through Chat Completions or the guard cannot run its mapper.

    The mapper of the configuration that LiteLLM picks for the call (responses_route) judges the model by its name,
    whatever its base_model. Without the call's drop_params, LiteLLM refuses with 400 what the mapper does not keep,
    also when the call allows it (allowed_openai_params): the guard runs the mapper on a copy with drop_params, so that
    it removes what LiteLLM would refuse. With the call's drop_params, LiteLLM drops it, and then puts back a parameter
    that the call allows as the call gives it: the guard asks LiteLLM for these final parameters
    (get_optional_params_responses_api). With overlaid, the mapper judges the reasoning that the provider gets
    (responses_sent), as the provider judges the sampling parameters beside it. With sampling, it judges those sampling
    parameters in place of the call's own: the provider gets them from the call's extra_body, without LiteLLM's drop
    settings and the call's allowance. Without allowance, the call's allowance of a sampling parameter does not put it
    back: the provider refuses it beside the reasoning that it gets, whatever LiteLLM's mapper let through.
    """
    route = responses_route(request_kwargs, deployment)
    if not isinstance(route, tuple):
        return None
    config, name = route
    params, declared = responses_sent(request_kwargs, deployment, overlaid), tuple(declared_efforts(deployment))
    if sampling is not None:
        params = {**{key: value for key, value in params.items() if key not in RESPONSES_SAMPLING_PARAMETERS},
                  **sampling}
    allowed = allowed_parameters(request_kwargs)
    if not allowance:
        allowed -= frozenset(RESPONSES_SAMPLING_PARAMETERS)
    try:
        utils = importlib.import_module(RESPONSES_UTILS_MODULE)
        if drops_params(request_kwargs) and sampling is None:
            return dict(utils.ResponsesAPIRequestUtils.get_optional_params_responses_api(
                model=name, responses_api_provider_config=config, response_api_optional_params=dict(params),
                allowed_openai_params=sorted(allowed), drop_params=True, declared_reasoning_efforts=declared))
        return dict(utils._provider_mapped_params(config, params, name, True, declared, allowed))
    except Exception:  # noqa: BLE001
        return None


def mapper_refuses_reasoning(request_kwargs, deployment):
    """Whether LiteLLM's Responses API does not send the reasoning that it gives its mapper on the call
    (responses_mapped). OpenAI's mapper refuses it for a model that LiteLLM's price table does not mark as one that
    reasons, with 400 before LiteLLM calls the provider, also when the call allows the reasoning
    (allowed_openai_params); with the call's drop_params, LiteLLM drops it, and sends it when the call allows it."""
    if responses_sent(request_kwargs, deployment).get("reasoning") is None:
        return False
    mapped = responses_mapped(request_kwargs, deployment)
    return mapped is not None and "reasoning" not in mapped


def mapper_refuses_any_reasoning(request_kwargs, deployment):
    """Whether LiteLLM's mapper of the Responses API refuses the reasoning of the call at any level: the model, by the
    name that LiteLLM dispatches, does not reason by LiteLLM's price table (mapper_refuses_reasoning). It is asked with
    the call's reasoning at medium, a level that each model that reasons takes, so that a level that a model of the
    series does not take, such as gpt-5's none, is not taken for that: that level is left to LiteLLM. A deployment that
    declares that it takes no level (reasoning_effort_levels: []) is asked without that declaration: with drop_params,
    LiteLLM drops every level for it, the probe's too, and the mapper would judge no reasoning. So it is asked without
    the call's additional_drop_params, which LiteLLM applies to what the call sends, not to what the model takes: a drop
    of reasoning.effort removed the probe's effort and left a summary of the call's own reasoning, which a model that
    does not reason refuses."""
    probe = {name: value for name, value in request_kwargs.items()
             if name not in REASONING_PARAMETERS and name != ADDITIONAL_DROPS}
    probe["reasoning"] = {"effort": "medium"}
    if declares_levels(deployment) and not declared_efforts(deployment):
        info = {name: value for name, value in deployment["model_info"].items() if name != "reasoning_effort_levels"}
        deployment = {**deployment, "model_info": info}
    return mapper_refuses_reasoning(probe, deployment)


def drops_remove_reasoning(request_kwargs, deployment):
    """Whether the call's additional_drop_params remove the whole of the reasoning that LiteLLM's Responses API would
    send on the call (responses_reasoning): LiteLLM then sends none, and the guard leaves that reasoning to it."""
    drops = configured_drops(request_kwargs)
    sent = responses_reasoning(request_kwargs, deployment)[0] if drops else None
    return sent is not None and without_configured_drops({"reasoning": sent}, drops).get("reasoning") is None


def responses_refused_sampling(request_kwargs, deployment):
    """The sampling parameters of a Responses API call that LiteLLM's Responses API does not send (responses_mapped).

    For a model of the GPT-5 or GPT-6 series, by its name, LiteLLM's mapper refuses a temperature other than 1, and
    top_p, unless the effort that the mapper gets resolves to none; it refuses them with 400 before it calls the
    provider, also when the call allows them, unless the call's drop_params have LiteLLM drop them and put back those
    that the call allows. A parameter that the call's additional_drop_params name is LiteLLM's to remove.

    LiteLLM then lays the call's extra_body over the request that its mapper built, so a reasoning object there reaches
    the provider in place of the call's own (overlaid_reasoning), and the provider refuses the sampling parameters
    that the mapper refuses beside the reasoning that it gets, also where the call allows them: an allowance
    (allowed_openai_params) is for LiteLLM's mapper only. A parameter goes when the mapper refuses it with the call's
    own reasoning and the call's allowance, as LiteLLM's mapper judges it first, or with the reasoning that the provider
    gets and without the allowance of the sampling parameters.
    """
    sent = responses_sent(request_kwargs, deployment)
    present = [name for name in RESPONSES_SAMPLING_PARAMETERS
               if sent.get(name) is not None and not (name == "temperature" and sent[name] == 1)]
    if not present:
        return []
    mapped = responses_mapped(request_kwargs, deployment)
    if mapped is None:
        return []
    # The provider's check differs from the mapper's only with another reasoning, or where drop_params put back a
    # sampling parameter that the call allows.
    overlaid = overlaid_reasoning(request_kwargs) is not None
    restored = drops_params(request_kwargs) and bool(
        allowed_parameters(request_kwargs) & set(RESPONSES_SAMPLING_PARAMETERS))
    provided = responses_mapped(request_kwargs, deployment, overlaid, allowance=False) if overlaid or restored else None
    return [name for name in present if name not in mapped or (provided is not None and name not in provided)]


def strip_sampling(request_kwargs, deployment, responses=False):
    """Remove the sampling parameters that LiteLLM refuses for the call (refused_sampling), in place; the names
    removed."""
    refused = refused_sampling(request_kwargs, deployment, responses)
    for name in refused:
        request_kwargs.pop(name, None)
    return refused


def strip_extra_body_sampling(request_kwargs, deployment, responses=False):
    """Remove the sampling parameters of the call's extra_body that the model refuses beside the reasoning that it gets,
    from a new extra_body: the deployment's own, or the request's, may serve other calls; the names removed, as paths
    (extra_body.temperature).

    LiteLLM lays a Responses API call's extra_body over the request that it built, and the OpenAI SDK merges a Chat
    Completions call's extra_body into the request, so these parameters reach the provider without LiteLLM's check,
    over the call's own, which the guard may have removed. A parameter that the model takes beside that reasoning,
    such as temperature 0 with an effort of none, stays. On Chat Completions, a parameter that LiteLLM leaves out of
    extra_body for the call's additional_drop_params (chat_extra_body) does not reach the provider.
    """
    extra = request_kwargs.get("extra_body")
    sent = (extra if responses else chat_extra_body(request_kwargs)) if isinstance(extra, dict) else None
    if not isinstance(sent, dict):
        return []
    names = RESPONSES_SAMPLING_PARAMETERS if responses else SAMPLING_PARAMETERS
    present = [name for name in names if sent.get(name) is not None and not (name == "temperature" and sent[name] == 1)]
    if not present:
        return []
    if responses:
        mapped = responses_mapped(request_kwargs, deployment, True, {name: sent[name] for name in present})
        refused = [] if mapped is None else [name for name in present if name not in mapped]
    else:
        refused = chat_refused_sampling(request_kwargs, deployment, present, own=False)
    if refused:
        request_kwargs["extra_body"] = {name: value for name, value in extra.items() if name not in refused}
    return [f"extra_body.{name}" for name in refused]


def chat_parameter(request_kwargs, name):
    """The value of a parameter in the Chat Completions request that the provider gets, or None: the one of the call's
    extra_body as LiteLLM sends it (chat_extra_body), which the OpenAI SDK merges over the call's own, else the call's
    own, unless the call's additional_drop_params name it."""
    extra = chat_extra_body(request_kwargs) or {}
    if name in extra:
        return extra[name]
    if name in configured_drops(request_kwargs):
        return None
    return request_kwargs.get(name)


def strip_unpaired_top_logprobs(request_kwargs, asked):
    """Remove, in place, the top_logprobs of a Chat Completions call, its own and that of its extra_body, in a new
    extra_body, where the call asked for logprobs (asked: the request's logprobs before the guard removed sampling
    parameters, chat_parameter) and no longer has them: the provider refuses top_logprobs without logprobs: true. Each
    of the two can come from the call or its extra_body, which are judged by different efforts (chat_refused_sampling),
    so the guard can remove logprobs and leave top_logprobs. The names removed."""
    if asked is not True or chat_parameter(request_kwargs, "logprobs") is True:
        return []
    if chat_parameter(request_kwargs, "top_logprobs") is None:
        return []
    removed = []
    if request_kwargs.get("top_logprobs") is not None:
        request_kwargs.pop("top_logprobs")
        removed.append("top_logprobs")
    extra = request_kwargs.get("extra_body")
    if isinstance(extra, dict) and extra.get("top_logprobs") is not None:
        request_kwargs["extra_body"] = {name: value for name, value in extra.items() if name != "top_logprobs"}
        removed.append("extra_body.top_logprobs")
    return removed


def allowed_parameters(request_kwargs):
    """The parameters that a call allows LiteLLM to send as they are (allowed_openai_params).

    LiteLLM adds them to the parameters that it takes for the model, so its check of the parameters lets them
    through. The router makes a call with the request's list, else with the deployment's list.
    """
    allowed = request_kwargs.get(ALLOWED_PARAMETERS)
    if not isinstance(allowed, (list, tuple)):
        return frozenset()
    return frozenset(name for name in allowed if isinstance(name, str))


def declared_efforts(deployment):
    """The reasoning efforts that the deployment declares in its model_info (reasoning_effort_levels), as LiteLLM reads
    them (deployment_reasoning_effort_levels); empty without a declaration, or for a LiteLLM that reads none."""
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    if not isinstance(info, dict):
        return frozenset()
    try:
        declared = importlib.import_module(EFFORT_CAPABILITY_MODULE).deployment_reasoning_effort_levels(info)
    except Exception:  # noqa: BLE001
        return frozenset()
    return frozenset(level for level in declared or () if isinstance(level, str))


def requested_levels(request_kwargs, responses=False):
    """The reasoning efforts that LiteLLM sends on a call, by the field of the call that holds each: reasoning_effort,
    the Chat Completions form, as a level or an object with one, and reasoning.effort, the Responses API form; only
    LiteLLM's levels.

    Not an effort that the call's additional_drop_params remove, by the name of its field or a path into it
    (without_configured_drops). On the Responses API, LiteLLM sends the call's reasoning object, and only without one
    the reasoning_effort, as the effort of a reasoning object in its place (responses_reasoning); it removes what these
    settings name from that object, so reasoning_effort there is not one of their names. It lays the call's extra_body
    over the request that it built, so a reasoning object there replaces the call's own (EXTRA_BODY_REASONING); a
    reasoning_effort there goes into one of these objects first, where LiteLLM makes the call through that API
    (fold_extra_body_effort). On Chat
    Completions, the reasoning_effort of the call's extra_body, which a deployment can set as a default, goes as it is,
    without what the drops name (chat_extra_body; EXTRA_BODY_EFFORT), over one at the top, as the OpenAI SDK merges
    extra_body last; LiteLLM's own check reads the one at the top, so each is judged. A turn of a native Responses
    WebSocket has its reasoning_effort in its reasoning object by then (fold_turn_effort).
    """
    drops = configured_drops(request_kwargs)
    found = {}
    for field in REASONING_PARAMETERS:
        value = request_kwargs.get(field)
        if value is None or (responses and field == "reasoning_effort" and request_kwargs.get("reasoning") is not None):
            continue
        sent = "reasoning" if responses else field
        if sent != field and not isinstance(value, dict):
            value = {"effort": value}
        value = without_configured_drops({sent: value}, drops).get(sent)
        if isinstance(value, dict):
            level = value.get("effort")
        else:
            level = value if field == "reasoning_effort" else None
        if isinstance(level, str) and level in REASONING_EFFORTS:
            found[field] = level
    extra = request_kwargs.get("extra_body")
    if responses and isinstance(extra, dict):
        level = effort_level(extra.get("reasoning")) if isinstance(extra.get("reasoning"), dict) else None
        if isinstance(level, str) and level in REASONING_EFFORTS:
            found[EXTRA_BODY_REASONING] = level
    if not responses:
        level = effort_level((chat_extra_body(request_kwargs) or {}).get("reasoning_effort"))
        if isinstance(level, str) and level in REASONING_EFFORTS:
            found[EXTRA_BODY_EFFORT] = level
    return found


def catalog_row(deployment):
    """The row of LiteLLM's catalog that describes the deployment's model, as the proxy's /model/info reads it: that of
    the base model the deployment names, else that of its model, as it is or without its provider prefix; None when
    the catalog has none. Read from the catalog only (catalog_only), as for the token limits (catalog_limits)."""
    utils = sys.modules.get(CATALOG_MODULE)
    params = deployment.get("litellm_params") if isinstance(deployment, dict) else None
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    model = params.get("model") if isinstance(params, dict) else None
    base = (params.get("base_model") if isinstance(params, dict) else None) or (
        info.get("base_model") if isinstance(info, dict) else None)
    if utils is None or not isinstance(model, str):
        return None
    lookups = [(base, None)] if isinstance(base, str) and base else []
    lookups += [(model, None), (model.rsplit("/", 1)[-1], model.partition("/")[0])]
    for name, provider in lookups:
        try:
            row = utils.get_model_info_helper(model=name, custom_llm_provider=provider, catalog_only=True)
        except Exception:  # noqa: BLE001  # a model that the catalog does not have
            continue
        if isinstance(row, dict):
            return row
    return None


def deployment_declaration(deployment):
    """The reasoning efforts that the deployment's own model_info declares (reasoning_effort_levels), in LiteLLM's
    order, as LiteLLM reads them (deployment_reasoning_effort_levels): () for an empty list; None without a
    declaration, or for a LiteLLM that reads none. LiteLLM rounds a call's effort by this declaration alone."""
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    if not isinstance(info, dict):
        return None
    try:
        declared = importlib.import_module(EFFORT_CAPABILITY_MODULE).deployment_reasoning_effort_levels(info)
    except Exception:  # noqa: BLE001
        return None
    if declared is None:
        return None
    return tuple(effort for effort in REASONING_EFFORTS if effort in declared)


def loaded_catalog():
    """LiteLLM's catalog as LiteLLM loaded it (GetModelCostMap.loaded_model_cost_map), without what its router copied
    onto it from the deployments; None for a LiteLLM without it."""
    try:
        catalog = importlib.import_module(COST_MAP_MODULE).GetModelCostMap.loaded_model_cost_map()
    except Exception:  # noqa: BLE001
        return None
    return catalog if hasattr(catalog, "get") else None


def loaded_catalog_entry(key):
    """The entry of the catalog as loaded (loaded_catalog) under the key; None without one."""
    catalog = loaded_catalog()
    entry = catalog.get(key) if catalog is not None and isinstance(key, str) else None
    return entry if hasattr(entry, "get") else None


def unshared_catalog_row(row):
    """The catalog's entry that LiteLLM's model information found for a deployment (row, by its key), as LiteLLM loaded
    the catalog (loaded_catalog_entry); None when the catalog as loaded has no such entry, as for a model that only
    LiteLLM's router added.

    LiteLLM's router copies each deployment's model information onto the entry of its backend model, and LiteLLM's
    answer of a deployment's levels takes the marks and the declared levels that a provider's entry leaves out from its
    unprefixed twin (_declared_effort_flags), both from the catalog as the router changed it: a deployment of the bare
    gpt-5.1 that declared high had an undeclared azure/gpt-5.1 send high for low. Here the fields of the levels that
    the entry leaves out come from the twin as loaded, and the key is the twin's, so that LiteLLM's answer does not
    read the twin again.
    """
    key, provider = row.get("key"), row.get("litellm_provider")
    entry = loaded_catalog_entry(key)
    if entry is None:
        return None
    unshared = dict(entry)
    if isinstance(provider, str) and key.startswith(f"{provider}/"):
        key = key.removeprefix(f"{provider}/")
        twin = loaded_catalog_entry(key) or {}
        for name in LEVEL_FIELDS:
            if unshared.get(name) is None and twin.get(name) is not None:
                unshared[name] = twin.get(name)
    unshared["key"] = key
    unshared.setdefault("litellm_provider", provider)
    return unshared


def catalog_efforts(deployment):
    """The reasoning efforts LiteLLM says the deployment takes, in LiteLLM's order, or None when it does not know.

    The deployment's own declaration (deployment_declaration), by which LiteLLM rounds a call's effort, also an empty
    one, and also for a model that the catalog says does not reason. Else LiteLLM's own answer
    (resolve_supported_reasoning_efforts), for the deployment's model info over the catalog's entry of its model as
    LiteLLM loaded the catalog (unshared_catalog_row), not as LiteLLM's router changed it for the other deployments of
    the model: the levels that the entry declares, or else the levels that it marks. A deployment whose model takes no
    effort at all is the other rule's, which goes by the parameters LiteLLM takes for the model
    (strip_refused_reasoning): the answer is None for it too, unless the deployment's own model_info says that its
    model does not reason (supports_reasoning: false), which LiteLLM answers with no level: then it takes no level, (),
    whatever the rules for the model's name take.
    """
    declared = deployment_declaration(deployment)
    if declared is not None:
        return declared
    try:
        capability = importlib.import_module(EFFORT_CAPABILITY_MODULE)
    except Exception:  # noqa: BLE001
        return None
    row = catalog_row(deployment)
    copied = unshared_catalog_row(row) if row is not None else None
    own = deployment.get("model_info") if isinstance(deployment.get("model_info"), dict) else {}
    merged = {**(copied or {}), **{name: value for name, value in own.items() if value is not None}}
    mapped = copied is not None and copied.get("mode") is not None and own.get("mode") is None
    try:
        efforts = capability.resolve_supported_reasoning_efforts(merged, deployment_is_mapped=mapped)
    except Exception:  # noqa: BLE001
        return None
    if not efforts:
        return () if efforts is not None and own.get("supports_reasoning") is False else None
    return tuple(effort for effort in REASONING_EFFORTS if effort in efforts)


def refuses_effort(deployment, level, request_kwargs=None):
    """Whether LiteLLM's own check refuses the reasoning effort for a call to the deployment, before it calls it, or
    lets the provider refuse it.

    By the rules for the GPT-5 and GPT-6 series that LiteLLM applies to a Chat Completions call to an azure, openai or
    azure_ai deployment (call_reasoning_rules): a level that they refuse for the model they judge, unless the
    deployment declares it (reasoning_effort_levels in its model_info). Azure OpenAI's rules refuse none and xhigh for
    a model that the price table does not mark as taking them. A level that these rules leave to the route
    (ROUTE_SPECIFIC_REASONING_EFFORTS: max) goes on, for the Responses API, which takes it; Chat Completions itself
    refuses it, so it counts as refused unless LiteLLM sends the call through its Responses API (chat_ends_in_responses).
    An Agent's Copilot route is the Copilot proxy's to judge (copilot_proxy_refuses).
    """
    found = call_reasoning_rules(deployment)
    if found is None or found[2] == "litellm_proxy" or level in declared_efforts(deployment):
        return False
    rules, judged, _ = found
    if level in getattr(rules, "ROUTE_SPECIFIC_REASONING_EFFORTS", ()):
        return not chat_ends_in_responses(request_kwargs, deployment)
    try:
        return bool(rules.refuses_reasoning_effort_level(judged, level))
    except Exception:  # noqa: BLE001
        return False


def chat_ends_in_responses(request_kwargs, deployment):
    """Whether LiteLLM sends a Chat Completions call to the deployment through its Responses API: its own bridge check
    (responses_api_bridge_check) for the model, the provider and the api_base that it resolves for the call
    (resolved_call), as litellm.completion asks it, the deployment's model_info, and the call's tools, reasoning effort
    (also one in extra_body) and reasoning summary. LiteLLM's own predicate (chat_completion_ends_in_responses_api)
    resolves the provider without the call's api_base, so a process-wide endpoint, such as AZURE_AI_API_BASE, decides
    there whether an Azure AI Foundry deployment goes through Azure: the guard takes the endpoint of the call, as
    LiteLLM does when it calls it. LiteLLM does so for a model of the GPT-5 or GPT-6 series that reasons with function
    tools on OpenAI or Azure, for example, and for a deployment that asks for it. Not for the Chat Completions call that
    LiteLLM makes for a Responses API call (_skip_responses_api_bridge), which it keeps on Chat Completions whatever it
    answers, also with route_all_chat_openai_to_responses. LiteLLM reads the summary from the parameters that it built,
    in which the call's own summary is packed into extra_body (SUMMARY_ALIASES), after the call's
    additional_drop_params, by name or by path, a name also in extra_body, and extra_body itself (chat_extra_body); the
    tools from the call itself; and the call's reasoning_effort as it resolves it, before those drops
    (resolved_chat_reasoning): a deployment's default of default is no effort there, and the effort of extra_body
    counts. False when the guard cannot tell. The guard asks for a
    deployment of OpenAI, Azure or Azure AI Foundry only (refuses_effort), none of which signs in on the lookup of a
    call's provider."""
    params = deployment["litellm_params"]
    kwargs = request_kwargs if isinstance(request_kwargs, dict) else {}
    if kwargs.get(SKIP_RESPONSES_BRIDGE):
        return False
    kept = {name: value for name, value in without_configured_drops(kwargs, configured_drops(kwargs)).items()
            if name != "extra_body" and name not in SUMMARY_ALIASES}
    extra = chat_extra_body(kwargs, SUMMARY_ALIASES)
    if extra is not None:
        kept["extra_body"] = extra
    provider = params.get("custom_llm_provider")
    provider = provider if isinstance(provider, str) and provider else None
    found = resolved_call(params["model"], provider, params.get("api_base"))
    if found is None:
        return False
    model, provider, api_base = found
    model_info = deployment.get("model_info")
    base_model = params.get("base_model") or (model_info.get("base_model") if isinstance(model_info, dict) else None)
    try:
        bridge = importlib.import_module(BRIDGE_CHECK_MODULE)
        summary = importlib.import_module(PARAM_HELPER_MODULE).peek_reasoning_summary_aliases(kept)
        effort = bridge.bridge_reasoning_effort(resolved_chat_reasoning(kwargs, deployment)[0], kept.get("extra_body"),
                                                 custom_llm_provider=provider, api_base=api_base)
        info, _ = bridge.responses_api_bridge_check(
            model=model, custom_llm_provider=provider, tools=kwargs.get("tools"),
            reasoning_effort=effort, reasoning_summary=summary, api_base=api_base,
            deployment_model_info=model_info, base_model=base_model if isinstance(base_model, str) else None)
        return isinstance(info, dict) and info.get("mode") == "responses"
    except Exception:  # noqa: BLE001
        return False


def copilot_proxy_refuses(model, level):
    """Whether LiteLLM in an Agent's GitHub Copilot proxy refuses the reasoning effort for the Copilot model.

    The proxy's provider (github_copilot) applies LiteLLM's rule for the GPT-5 and GPT-6 series to a model of the
    series, by the price table's row of the model's own name, whatever GitHub takes for it; it passes every level on
    for the other models.
    """
    rules = reasoning_rules("openai", "OpenAIGPT5Config")
    if rules is None:
        return False
    try:
        return bool(rules.is_model_gpt_5_model(model)) and bool(rules.refuses_reasoning_effort_level(model, level))
    except Exception:  # noqa: BLE001
        return False


def responses_refuses_effort(deployment, level, request_kwargs=None):
    """Whether LiteLLM's mapper of the Responses API refuses the reasoning effort for a call to the deployment.

    The mapper of the configuration that LiteLLM picks for the call (responses_route) judges a model of the GPT-5 or
    GPT-6 series by the name that the Responses API dispatches: it refuses a level that the price table's row of the
    model marks as refused (_effort_level_is_disabled), unless the deployment declares it. Its check of Chat Completions
    refuses more (refuses_effort). A call that LiteLLM makes through Chat Completions is judged there, when LiteLLM
    calls the deployment hook again for it.
    """
    if level in declared_efforts(deployment):
        return False
    route = responses_route(request_kwargs, deployment)
    if not isinstance(route, tuple):
        return False
    config, name = route
    try:
        judged = config._model_map_lookup_name(name)
        return bool(config._is_gpt_5_model(judged)) and bool(config._effort_level_is_disabled(judged, level))
    except Exception:  # noqa: BLE001
        return False


def deployment_efforts(deployment, responses=False, request_kwargs=None):
    """The reasoning efforts that the deployment takes, in LiteLLM's order, or None when the guard does not know them.

    For an Agent's GitHub Copilot route: the efforts GitHub takes for its model (cetirun_reasoning_efforts) that the
    Copilot proxy passes on; () when GitHub takes none. Another LiteLLM proxy, and a Copilot route without the list,
    as before the owner signed in with a version that reads it, are not known. Else: what LiteLLM says
    (catalog_efforts), without a level that LiteLLM's own check refuses for the call: on Chat Completions by its rules
    for the call (refuses_effort), on the Responses API by its mapper of that API (responses_refuses_effort).
    """
    found = deployment_provider(deployment)
    if found is None:
        return None
    name, provider, _ = found
    info = deployment.get("model_info") if isinstance(deployment.get("model_info"), dict) else {}
    listed = info.get(COPILOT_REASONING_EFFORTS)
    if isinstance(listed, (list, tuple)):
        return tuple(effort for effort in REASONING_EFFORTS
                     if effort in listed and not copilot_proxy_refuses(name, effort))
    if provider in UNCHECKED_REASONING_PROVIDERS:
        return None
    efforts = catalog_efforts(deployment)
    if efforts is None:
        return None
    if responses:
        return tuple(effort for effort in efforts if not responses_refuses_effort(deployment, effort, request_kwargs))
    return tuple(effort for effort in efforts if not refuses_effort(deployment, effort, request_kwargs))


def effort_rounding(deployment):
    """How LiteLLM rounds a level onto the levels that the deployment declares: its own reasoning_effort_rounding, else
    LiteLLM's (litellm.reasoning_effort_rounding), else up. Up for a deployment without a declaration, and for a
    LiteLLM without the setting."""
    if deployment_declaration(deployment) is None:
        return "up"
    rounding = effort_capability("deployment_reasoning_effort_rounding")
    try:
        found = rounding(deployment.get("model_info")) if rounding is not None else "up"
    except Exception:  # noqa: BLE001
        return "up"
    return found if found in ("up", "down") else "up"


def taken_effort(level, efforts, rounding="up"):
    """The effort to send for the level to a deployment that takes the efforts, or None to send none.

    The level itself when the deployment takes it. For none, the weakest level, as close to no reasoning as the model
    goes. For another level, rounded as LiteLLM rounds a level onto the levels that a deployment declares
    (nearest_declared_reasoning_effort): up, the weakest of those at least as strong, else the strongest; down, the
    strongest of those at most as strong, else the weakest. None when the deployment takes no level.
    """
    if level in efforts:
        return level
    strengths = [effort for effort in EFFORT_STRENGTHS if effort in efforts]
    if not strengths:
        return None
    if level == "none":
        return strengths[0]
    rank = EFFORT_STRENGTHS.index(level)
    if rounding == "down":
        return next((effort for effort in reversed(strengths) if EFFORT_STRENGTHS.index(effort) <= rank), strengths[0])
    return next((effort for effort in strengths if EFFORT_STRENGTHS.index(effort) >= rank), strengths[-1])


def send_taken_effort(request_kwargs, deployment, responses=False):
    """Change, in the call's arguments, a reasoning effort that LiteLLM sends (requested_levels) and the deployment does
    not take to one it takes, or remove it when the deployment takes none; the changes as (field, asked, sent or None)
    with the efforts taken, or ([], None).

    A field that holds the effort with other settings, such as the summary of the reasoning object, keeps them in a
    new object: the request's own may serve the calls to other deployments. A level is rounded as LiteLLM rounds it
    for the deployment (effort_rounding). A call to an Agent's GitHub Copilot route with GitHub's list asks the Copilot
    proxy to pass the effort on (pass_effort_on). For a deployment whose efforts the guard does not know, only a level
    that LiteLLM's own check refuses for the call goes (remove_refused_effort), with None for the efforts. On the
    Responses API, LiteLLM sends reasoning_effort, which a deployment can set as a default, in place of a reasoning
    object that goes. The reasoning object overrode it, so it goes too, recorded as sent IN_PLACE_OF_REASONING: the
    model then reasons at its default effort, as LiteLLM's drop_params leaves it. A field that keeps its other settings
    when its effort goes (keeps_other_fields) stays with them, and the reasoning object of the call's extra_body stays
    also without them where it replaces the call's own reasoning on the wire, on LiteLLM's Responses API
    (without_effort).

    On Chat Completions, a level in place of none can make LiteLLM send the call through its Responses API, as one
    with function tools to a model of the GPT-5.4 series or later, which then reasons. When LiteLLM would send the call
    through Chat Completions with none and without an effort, the endpoint may serve Chat Completions only, so none
    goes instead, recorded as sent KEPT_ON_CHAT, unless the deployment lists /v1/responses in its
    model_info.supported_endpoints (keeps_chat_transport).
    """
    asked = requested_levels(request_kwargs, responses)
    if not asked:
        return [], None
    efforts = deployment_efforts(deployment, responses, request_kwargs)
    if efforts is None:
        changes = remove_refused_effort(request_kwargs, deployment, asked, responses)
    else:
        changes, rounding = [], effort_rounding(deployment)
        for field, level in asked.items():
            if level in efforts:
                continue
            sent = taken_effort(level, efforts, rounding)
            if not responses and sent is not None and level == "none" and keeps_chat_transport(
                    request_kwargs, deployment, field, sent):
                set_effort_value(request_kwargs, field, None)
                changes.append((field, level, KEPT_ON_CHAT))
                continue
            value = effort_value(request_kwargs, field)
            if isinstance(value, dict):
                rest = {name: item for name, item in value.items() if name != "effort"}
                set_effort_value(request_kwargs, field, {**rest, "effort": sent} if sent is not None
                                 else without_effort(field, rest, responses, request_kwargs, deployment))
            else:
                set_effort_value(request_kwargs, field, sent)
            changes.append((field, level, sent))
    shadowed = request_kwargs.get("reasoning_effort")
    if responses and "reasoning" in asked and request_kwargs.get("reasoning") is None and shadowed is not None:
        request_kwargs.pop("reasoning_effort", None)
        changes = [*changes, ("reasoning_effort", effort_level(shadowed) or shadowed, IN_PLACE_OF_REASONING)]
    if efforts is not None:
        pass_effort_on(request_kwargs, deployment, responses)
    return changes, efforts


def effort_value(request_kwargs, field):
    """The value of the call's field that holds a reasoning effort (requested_levels), also EXTRA_BODY_EFFORT and
    EXTRA_BODY_REASONING."""
    if field == EXTRA_BODY_EFFORT:
        return request_kwargs["extra_body"].get("reasoning_effort")
    if field == EXTRA_BODY_REASONING:
        return request_kwargs["extra_body"].get("reasoning")
    return request_kwargs[field]


def set_effort_value(request_kwargs, field, value):
    """Set the call's field that holds a reasoning effort to the value, or remove it for None. A field of the call's
    extra_body goes into a new extra_body: the request's own, or the deployment's, may serve other calls."""
    if field in (EXTRA_BODY_EFFORT, EXTRA_BODY_REASONING):
        name = field.removeprefix("extra_body.")
        extra = {key: item for key, item in request_kwargs["extra_body"].items() if key != name}
        request_kwargs["extra_body"] = extra if value is None else {**extra, name: value}
    elif value is None:
        request_kwargs.pop(field, None)
    else:
        request_kwargs[field] = value


def keeps_chat_transport(request_kwargs, deployment, field, sent):
    """Whether a Chat Completions call should lose its effort of none rather than get the level sent in its place:
    LiteLLM would send the call through its Responses API with that level (chat_ends_in_responses), and through Chat
    Completions with none and without an effort, and the deployment does not list /v1/responses in its
    model_info.supported_endpoints.

    LiteLLM sends a call with function tools to a model of the GPT-5.4 series or later through the Responses API when
    the call asks for an effort that makes the model reason. Without an effort, it does so only for an endpoint that
    it knows to refuse function tools on Chat Completions while the model reasons, such as OpenAI's or Azure OpenAI's,
    which serve the Responses API. An OpenAI-compatible endpoint of its own may serve Chat Completions only.
    """
    info = deployment.get("model_info") if isinstance(deployment.get("model_info"), dict) else {}
    endpoints = info.get("supported_endpoints")
    if isinstance(endpoints, (list, tuple)) and "/v1/responses" in endpoints:
        return False
    value = effort_value(request_kwargs, field)
    leveled, without = dict(request_kwargs), dict(request_kwargs)
    set_effort_value(leveled, field, {**value, "effort": sent} if isinstance(value, dict) else sent)
    set_effort_value(without, field, None)
    return (chat_ends_in_responses(leveled, deployment)
            and not chat_ends_in_responses(request_kwargs, deployment)
            and not chat_ends_in_responses(without, deployment))


def log_effort_changes(changes, efforts, place):
    """Log the changes of a call's reasoning effort that the guard made (send_taken_effort), each as a warning; place
    names the call, as in "a request for gpt-5" or "a turn of a Responses WebSocket for gpt-5"."""
    for field, asked, sent in changes:
        name = f"{field}.effort" if field in REASONING_OBJECTS else field
        if sent == IN_PLACE_OF_REASONING:
            verbose_proxy_logger.warning(
                "CetiRun guard: removed %s %s from %s, which LiteLLM would send in place of the reasoning object that "
                "the guard removed; the model reasons at its default effort.", name, asked, place)
        elif sent == KEPT_ON_CHAT:
            verbose_proxy_logger.warning(
                "CetiRun guard: removed %s %s from %s, which takes %s: with one of these, LiteLLM would send the call "
                "through its Responses API, which the deployment does not list in model_info.supported_endpoints; the "
                "model reasons at its default effort.", name, asked, place, ", ".join(efforts))
        elif efforts is None:
            verbose_proxy_logger.warning(
                "CetiRun guard: removed %s %s from %s, which does not take it; the model reasons at its default "
                "effort.", name, asked, place)
        elif sent is None:
            verbose_proxy_logger.warning(
                "CetiRun guard: removed %s %s from %s, which takes no reasoning effort.", name, asked, place)
        else:
            verbose_proxy_logger.warning(
                "CetiRun guard: sent %s %s as %s in %s, which takes %s.", name, asked, sent, place, ", ".join(efforts))


def drop_nested_reasoning_fields(request_kwargs):
    """Remove from a Chat Completions call, in place, the fields of a reasoning parameter that the call's
    additional_drop_params name by a path, such as reasoning_effort.effort; the paths removed.

    LiteLLM removes such a field only after its check of the call's parameters (get_optional_params), which refuses
    the field's value first: Azure's rules for gpt-5 refused a deployment's reasoning_effort {effort: none} with 400
    although the call drops reasoning_effort.effort. A parameter is replaced by a new object, as the request's own may
    serve the calls to other deployments, and goes when nothing is left of it. A name of a whole parameter is LiteLLM's
    to remove, before its check.
    """
    paths = [path for path in configured_drops(request_kwargs)
             if ("." in path or "[" in path) and re.split(r"[.\[]", path, maxsplit=1)[0] in REASONING_PARAMETERS]
    if not paths:
        return []
    try:
        delete = importlib.import_module(NESTED_PATHS_MODULE).delete_nested_value
    except Exception:  # noqa: BLE001
        return []
    removed = []
    for path in paths:
        field = re.split(r"[.\[]", path, maxsplit=1)[0]
        value = request_kwargs.get(field)
        if not isinstance(value, dict):
            continue
        try:
            left = delete({field: value}, path).get(field)
        except Exception:  # noqa: BLE001
            continue
        if left == value:
            continue
        if left:
            request_kwargs[field] = left
        else:
            request_kwargs.pop(field, None)
        removed.append(path)
    return removed


def remove_refused_effort(request_kwargs, deployment, asked, responses=False):
    """Remove the reasoning effort that LiteLLM's own check refuses for the call, of the levels asked
    (requested_levels), in place; the changes as for send_taken_effort.

    For a deployment whose efforts the guard does not know, such as an Azure deployment named like a model of the
    GPT-5 series that the price table does not have: the guard cannot choose another level. LiteLLM's drop_params
    removes the effort in the same way, and the model reasons at its default effort. On Chat Completions, LiteLLM
    checks reasoning_effort (refuses_effort), and sends the reasoning_effort of the call's extra_body as it is, over it,
    to the endpoint that refuses what the check refuses, such as max on plain Chat Completions, so that effort is
    judged the same way, and goes from a new extra_body: the deployment's default serves other attempts. On the
    Responses API, its mapper of that API checks the effort of the reasoning object, or without one reasoning_effort
    (responses_refuses_effort), and keeps the rest of the object; a reasoning object of the call's extra_body, which
    replaces the call's own on the wire without that mapper, is judged by the same rule, in a new extra_body. A field
    keeps its other settings where it can, and that object stays also without them where it replaces the call's own
    reasoning (without_effort).
    """
    if not responses:
        changes = []
        for field in ("reasoning_effort", EXTRA_BODY_EFFORT):
            level = asked.get(field)
            if level is None or not refuses_effort(deployment, level, request_kwargs):
                continue
            set_effort_value(request_kwargs, field, None)
            changes.append((field, level, None))
        return changes
    changes = []
    own = ("reasoning" if request_kwargs.get("reasoning") is not None else "reasoning_effort",)
    for field in (EXTRA_BODY_REASONING, *own):
        level = asked.get(field)
        if level is None or not responses_refuses_effort(deployment, level, request_kwargs):
            continue
        value = effort_value(request_kwargs, field)
        rest = {name: item for name, item in value.items() if name != "effort"} if isinstance(value, dict) else {}
        set_effort_value(request_kwargs, field, without_effort(field, rest, True, request_kwargs, deployment))
        changes.append((field, level, None))
    return changes


def without_effort(field, rest, responses, request_kwargs=None, deployment=None):
    """What a field that holds a reasoning effort keeps when the guard removes its effort: its other settings (rest),
    where it keeps them (keeps_other_fields), else nothing (None). The reasoning object of a Responses API call's
    extra_body (EXTRA_BODY_REASONING) stays, also without fields, where LiteLLM makes the call through that API
    (responses_route): it lays the extra_body over the request that its mapper built, so the object replaces the call's
    own reasoning on the wire, and without it the call's own effort would reach the model in place of the model's
    default, as for an effort of default there (strip_overlaid_default). Through Chat Completions, LiteLLM sends the
    object as a field of its own beside the effort of the call, which a Chat Completions endpoint can refuse, so an
    emptied one goes, as where the guard cannot tell the route; the other fields of the extra_body stay."""
    if field == EXTRA_BODY_REASONING and isinstance(responses_route(request_kwargs, deployment), tuple):
        return rest
    return rest if rest and keeps_other_fields(field, responses) else None


def keeps_other_fields(field, responses):
    """Whether a field that holds a reasoning effort with other settings, such as a summary, keeps them when its effort
    goes: a reasoning object (REASONING_OBJECTS), and on the Responses API an object of reasoning_effort, which LiteLLM
    sends as the reasoning object where the call has none of its own (responses_reasoning). On Chat Completions,
    reasoning_effort goes as a whole."""
    return field in REASONING_OBJECTS or (responses and field == "reasoning_effort")


def pass_effort_on(request_kwargs, deployment, responses=False):
    """Ask an Agent's GitHub Copilot proxy to pass the call's reasoning effort on to GitHub as it is; whether the
    call asks it now.

    LiteLLM in the proxy (its github_copilot provider) takes reasoning_effort as a parameter of the Claude and GPT
    models only: it refuses the request for another model, such as a Gemini model, with 400, and leaves the effort out
    of a Claude model's request. A request's allowed_openai_params makes it pass a parameter on as it is, which the
    Gateway's LiteLLM sends the proxy as a field of the request (extra_body). Only for a route with GitHub's list
    (cetirun_reasoning_efforts), and a call on which LiteLLM sends an effort (requested_levels): the guard has made
    the effort one that GitHub takes for the model.
    """
    info = deployment.get("model_info") if isinstance(deployment.get("model_info"), dict) else {}
    if (not isinstance(info.get(COPILOT_REASONING_EFFORTS), (list, tuple))
            or not requested_levels(request_kwargs, responses)):
        return False
    extra = request_kwargs.get("extra_body")
    extra = dict(extra) if isinstance(extra, dict) else {}
    allowed = extra.get("allowed_openai_params")
    allowed = list(allowed) if isinstance(allowed, (list, tuple)) else []
    if "reasoning_effort" in allowed:
        return False
    extra["allowed_openai_params"] = [*allowed, "reasoning_effort"]
    request_kwargs["extra_body"] = extra
    return True


def deployment_provider(deployment):
    """The model that LiteLLM calls for the deployment, the provider through which it calls it, and the deployment's
    base_model, or None.

    LiteLLM resolves the model and the provider of each call from litellm_params.model, custom_llm_provider and
    api_base (resolved_provider), and judges the call by what it resolves. It calls an Azure AI Foundry (azure_ai)
    deployment of a model that OpenAI's catalogue lists through the azure provider, for example, unless its api_base
    is Foundry's model inference endpoint. Without LiteLLM's answer, the provider is custom_llm_provider, else the
    prefix of the model. base_model comes from litellm_params or model_info, without its provider prefix.
    """
    params = deployment.get("litellm_params") if isinstance(deployment, dict) else None
    model = params.get("model") if isinstance(params, dict) else None
    if not isinstance(model, str) or not model:
        return None
    provider = params.get("custom_llm_provider")
    provider = provider if isinstance(provider, str) and provider else None
    resolved = resolved_provider(model, provider, params.get("api_base"))
    if resolved is not None:
        name, provider = resolved
    elif "/" in model:
        prefix, name = model.split("/", 1)
        provider = provider or prefix
    else:
        name = model
    if provider is None:
        return None
    info = deployment.get("model_info")
    base = params.get("base_model") or (info.get("base_model") if isinstance(info, dict) else None)
    base = base.split("/", 1)[1] if isinstance(base, str) and "/" in base else base
    return name, provider, base if isinstance(base, str) and base else None


def resolved_call(model, provider, api_base):
    """The model, the provider and the api_base that LiteLLM resolves for a call (get_llm_provider), from the call's
    model, custom_llm_provider and api_base, as LiteLLM does before it calls the deployment; None when LiteLLM cannot
    tell. Without an api_base of the call's own, LiteLLM takes a process-wide one, such as AZURE_AI_API_BASE for Azure
    AI Foundry, and that endpoint can decide the provider.

    A provider that signs in on that lookup (github_copilot, chatgpt) is taken from the deployment, as LiteLLM's other
    callers take it (declared_authenticating_provider): the lookup would start a sign-in in the Gateway.
    """
    try:
        if importlib.import_module(PROVIDER_LOGIC_MODULE).declared_authenticating_provider(model, provider) is not None:
            return None
        name, found, _, base = litellm.get_llm_provider(model=model, custom_llm_provider=provider,
                                                        api_base=api_base if isinstance(api_base, str) else None)
    except Exception:  # noqa: BLE001  # LiteLLM fails the call on the same error
        return None
    if not (isinstance(name, str) and name and isinstance(found, str) and found):
        return None
    return name, found, base if isinstance(base, str) and base else None


def resolved_provider(model, provider, api_base):
    """The model and the provider that LiteLLM resolves for a call (resolved_call), as LiteLLM's deployment hook does;
    None when LiteLLM cannot tell."""
    found = resolved_call(model, provider, api_base)
    return found[:2] if found is not None else None


def supported_parameters(deployment):
    """The OpenAI parameters that LiteLLM takes for a call to the deployment, or None when the guard does not know them.

    LiteLLM's own list (get_supported_openai_params), for the deployment's model, provider and base_model. None when
    LiteLLM does not know the model, cannot tell, or the provider signs in on a lookup or is another LiteLLM proxy (an
    Agent's GitHub Copilot routes).
    """
    found = deployment_provider(deployment)
    if found is None:
        return None
    name, provider, base = found
    if provider in UNCHECKED_REASONING_PROVIDERS:
        return None
    try:
        from litellm.litellm_core_utils.get_supported_openai_params import get_supported_openai_params
    except Exception:  # noqa: BLE001
        return None
    try:
        supported = get_supported_openai_params(model=name, custom_llm_provider=provider, base_model=base)
    except Exception:  # noqa: BLE001
        return None
    return supported if isinstance(supported, (list, tuple)) else None


def refuses_reasoning(deployment):
    """Whether LiteLLM knows that the deployment takes no reasoning parameters.

    LiteLLM's own rule: the OpenAI parameters it supports for the model, by
    get_supported_openai_params, do not include reasoning_effort. A model that
    does not reason, such as gpt-4.1-mini on Azure, then gets LiteLLM's 400
    UnsupportedParamsError. When LiteLLM does not know the model (None), cannot
    tell, or the provider signs in on lookup or is another LiteLLM proxy (an
    Agent's GitHub Copilot routes), the deployment does not refuse: the request
    stays as the client sent it.
    """
    supported = supported_parameters(deployment)
    return supported is not None and "reasoning_effort" not in supported


def declaration_takes_effort(request_kwargs, deployment, responses=False, mapped=True):
    """Whether the levels that the deployment declares (reasoning_effort_levels) make LiteLLM send the call's reasoning
    effort, although LiteLLM's parameters for the model lack it.

    On Chat Completions, LiteLLM then allows reasoning_effort for the call itself, at the level that it rounded to the
    declaration (chat_reasoning). On the Responses API, it sends the reasoning object unless its mapper of that API
    refuses the reasoning (mapper_refuses_reasoning); a turn of a native Responses WebSocket goes to the provider
    without that mapper (mapped off), so the declaration alone counts there. A deployment that declares no levels can
    say there that its model reasons (supports_reasoning); declared levels, also none, decide over that word, as a
    model that reasons can take no effort that a call selects.
    """
    if not responses:
        return chat_reasoning(request_kwargs, deployment)[1]
    if not mapped and declares_reasoning(deployment) and not declares_levels(deployment):
        return True
    return responses_reasoning(request_kwargs, deployment)[1] and not (
        mapped and mapper_refuses_reasoning(request_kwargs, deployment))


def declaration_keeps_reasoning(request_kwargs, deployment):
    """Whether the deployment's word that its model reasons keeps the reasoning that LiteLLM sends on a Responses API
    call without an effort (responses_reasoning), such as a summary alone, or an effort of default that LiteLLM resolves
    to none for such a deployment: the levels that it declares (reasoning_effort_levels), or without them its
    model_info's supports_reasoning, also where the price table says that the model does not reason, as for an Azure
    deployment of such a model under another model's name. LiteLLM's mapper of that API refuses the reasoning of a model
    that does not reason only where it asks for an effort, and a turn of a native Responses WebSocket and the reasoning
    object of extra_body go past it. A declaration of no level says nothing of the kind: its model takes no effort that
    a call selects, and the declaration decides over supports_reasoning."""
    sent = responses_reasoning(request_kwargs, deployment)[0]
    return isinstance(sent, dict) and effort_level(sent) is None and (
        bool(deployment_declaration(deployment))
        or (declares_reasoning(deployment) and not declares_levels(deployment)))


def declares_reasoning(deployment):
    """Whether the deployment's model_info says that its model reasons (supports_reasoning: true), as a deployment of a
    model under a name of its own can."""
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    return isinstance(info, dict) and info.get("supports_reasoning") is True


def declares_levels(deployment):
    """Whether the deployment declares the reasoning efforts that it takes (reasoning_effort_levels), also as an empty
    list, as LiteLLM reads its declaration (deployment_reasoning_effort_levels)."""
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    try:
        return importlib.import_module(EFFORT_CAPABILITY_MODULE).deployment_reasoning_effort_levels(info) is not None
    except Exception:  # noqa: BLE001
        return False


def taking_turn_effort(deployment, request_kwargs):
    """The deployment for LiteLLM's rules of a turn of a native Responses WebSocket: one whose declared levels
    (reasoning_effort_levels) also take the efforts that the turn sends, in a copy. LiteLLM rounds a call's effort to
    the declaration over HTTP (resolve_deployment_reasoning_effort), and drops it there with drop_params, but sends a
    turn as it is; its mapper then judges the turn's sampling parameters beside the effort that the provider gets,
    which a declaration has it take also where the price table does not mark it. Without a declaration, LiteLLM leaves
    an effort as it is; LiteLLM reads a declaration without a value that is not one of its levels."""
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    declared = info.get("reasoning_effort_levels") if isinstance(info, dict) else None
    if not isinstance(declared, list) or not declares_levels(deployment):
        return deployment
    sent = [effort_level(request_kwargs.get(name)) for name in REASONING_PARAMETERS]
    added = [level for level in sent if level is not None and level not in declared]
    if not added:
        return deployment
    return {**deployment, "model_info": {**info, "reasoning_effort_levels": [*declared, *added]}}



def strip_default_effort(request_kwargs, deployment):
    """Remove, in place, an effort of default from the reasoning object of a turn of a native Responses WebSocket to a
    deployment that declares its levels (reasoning_effort_levels, also an empty list), whose other fields stay, in a
    new object; the names removed. The turn's reasoning_effort is in that object by then (fold_turn_effort). LiteLLM
    fills a deployment's scalar default into a turn's reasoning object (_deployment_reasoning_default), and sends no
    effort for default to such a deployment over HTTP (resolve_deployment_reasoning_effort), so the model reasons at
    its own default; a turn goes as it is, and the provider refuses default as a level. Without a declaration, LiteLLM
    sends default over HTTP too, and the turn keeps it."""
    if deployment_declaration(deployment) is None:
        return []
    value = request_kwargs.get("reasoning")
    if effort_level(value) != DEFAULT_EFFORT:
        return []
    rest = {name: item for name, item in value.items() if name != "effort"} if isinstance(value, dict) else {}
    if rest:
        request_kwargs["reasoning"] = rest
    else:
        request_kwargs.pop("reasoning")
    return ["reasoning.effort" if isinstance(value, dict) else "reasoning"]


def strip_overlaid_default(request_kwargs, deployment):
    """Remove, in place, an effort of default from the reasoning object of a Responses API call's extra_body
    (EXTRA_BODY_REASONING) to a deployment that declares its levels (reasoning_effort_levels, also an empty list), in a
    new object with the other fields; the names removed. LiteLLM sends no effort for default to such a deployment over
    HTTP (resolve_deployment_reasoning_effort), so the model reasons at its own default, but it lays the extra_body
    over the request after it resolved the call's own reasoning, so the provider would get default as a level, and
    refuses it. The object stays, also without fields: it replaces the call's own on the wire, so the call's own effort
    does not take the place of default. Without a declaration, LiteLLM sends default over HTTP too, and the object
    keeps it."""
    overlay = overlaid_reasoning(request_kwargs)
    if overlay is None or effort_level(overlay) != DEFAULT_EFFORT or deployment_declaration(deployment) is None:
        return []
    set_effort_value(request_kwargs, EXTRA_BODY_REASONING,
                     {name: item for name, item in overlay.items() if name != "effort"})
    return [f"{EXTRA_BODY_REASONING}.effort"]


def fold_turn_effort(request_kwargs):
    """Move, in place, the reasoning_effort of a turn of a native Responses WebSocket into its reasoning object, without
    overriding that object's own fields, in a new object; whether the turn had one. LiteLLM lays a deployment's
    extra_body over each turn at its top, so a reasoning_effort there goes on the wire as a field of its own, which
    the Responses API refuses also without an effort. Over HTTP, LiteLLM maps only a call's own reasoning_effort into
    the reasoning object, where the call has none (map_reasoning_effort); one in extra_body reaches the provider at
    the top of the request there too, and the deployment hook moves it (fold_extra_body_effort). The turn's own effort
    wins, also one of default, which then means no effort where the deployment declares its levels
    (strip_default_effort): the guard folds before it judges default and the levels, so a default that the turn
    selects is not filled with the effort of reasoning_effort."""
    value = request_kwargs.pop("reasoning_effort", None)
    if value is None:
        return False
    own = request_kwargs.get("reasoning")
    fields = {**(dict(value) if isinstance(value, dict) else {"effort": value}),
              **(own if isinstance(own, dict) else {})}
    if fields:
        request_kwargs["reasoning"] = fields
    return True


def fold_extra_body_effort(request_kwargs, deployment=None):
    """Move, in place, the reasoning_effort of a Responses API call's extra_body into the reasoning that the provider
    gets, without overriding that reasoning's own fields, in new objects; (the effort, the field that took it, or None
    where nothing of it stays: that reasoning has an effort of its own, or the effort is empty, and why the effort went
    into a new reasoning object of the extra_body, or None), or None without such an effort.

    A deployment can set a default effort there. LiteLLM lays the call's extra_body over the request that its mapper
    built, as it is, so the effort reached the provider as a field of its own at the top of the request, which the
    Responses API refuses, also beside a reasoning object, and beside the levels that the deployment declares. The
    effort goes into the reasoning object of the extra_body where it has one, also one without a value, as that
    replaces the call's own on the wire (overlaid_reasoning): the object's own fields win, and the call's own effort
    does not reach the provider beside it. Else it goes into the reasoning that LiteLLM sends: the call's reasoning
    object, else its reasoning_effort, which LiteLLM sends in place of that object (responses_reasoning), else a new
    reasoning object; the call's own fields win there, an effort of its own too, as for a turn of a native Responses
    WebSocket, over which LiteLLM lays the extra_body as well (fold_turn_effort). The extra_body passes the call's
    additional_drop_params and LiteLLM's mapper, as such a turn does, and the call's own reasoning does not: where the
    call's own reasoning would not bring the provider each field that it should get, the call's own as the guard judges
    and LiteLLM sends them and the default's other fields (default_reasoning_lost), those go into a new reasoning object
    of the extra_body instead, which that object replaces on the wire. The guard then judges the effort as the call's
    own (send_taken_effort). A call that LiteLLM makes
    through Chat Completions keeps it: Chat Completions takes reasoning_effort at the top, and the hook of that call
    judges it there. A call whose route the guard cannot tell (responses_route) keeps it too, as the guard's other
    judgments of the route leave such a call. In the reasoning object of the extra_body, an effort of default goes
    where the deployment declares its levels (strip_overlaid_default), and a model that does not reason loses the
    object (strip_refused_overlay). Without the deployment, the call's own reasoning is taken to reach the
    provider."""
    extra = request_kwargs.get("extra_body")
    if not isinstance(extra, dict) or "reasoning_effort" not in extra:
        return None
    value = extra["reasoning_effort"]
    rest = {name: item for name, item in extra.items() if name != "reasoning_effort"}
    request_kwargs["extra_body"] = rest
    default = dict(value) if isinstance(value, dict) else {} if value is None else {"effort": value}
    if "reasoning" in rest:
        own = rest["reasoning"] if isinstance(rest["reasoning"], dict) else {}
        fields = {**default, **own}
        if fields == own:
            return value, None, None
        set_effort_value(request_kwargs, EXTRA_BODY_REASONING, fields)
        return value, EXTRA_BODY_REASONING, None
    field = next((name for name in ("reasoning", "reasoning_effort") if request_kwargs.get(name) is not None),
                 "reasoning")
    own = request_kwargs.get(field)
    if field == "reasoning_effort" and isinstance(own, str) and deployment is not None:
        own = requested_reasoning(request_kwargs, deployment)
    kept = dict(own) if isinstance(own, dict) else {} if own is None else {"effort": own}
    fields = {**default, **kept}
    lost = None if deployment is None else default_reasoning_lost(request_kwargs, deployment, field, fields, default)
    if lost is None:
        if fields == kept:
            return value, None, None
        set_effort_value(request_kwargs, field, fields)
        return value, field, None
    why, provided = lost
    set_effort_value(request_kwargs, EXTRA_BODY_REASONING, provided)
    return value, EXTRA_BODY_REASONING, why


def requested_reasoning(request_kwargs, deployment):
    """The reasoning object that LiteLLM's Responses API builds from a call before it resolves its effort: the call's
    reasoning object, else its reasoning_effort, an object as it is, and a level with the summary that LiteLLM adds
    where its automatic summary is on (map_reasoning_effort); None without either."""
    reasoning = request_kwargs.get("reasoning")
    if reasoning is not None:
        return reasoning
    effort = request_kwargs.get("reasoning_effort")
    if effort is None or isinstance(effort, dict):
        return effort
    summary = automatic_reasoning_summary(deployment)
    return {"effort": effort} if summary is None else {"effort": effort, "summary": summary}


def automatic_reasoning_summary(deployment):
    """The summary that LiteLLM's Responses API adds to the reasoning object that it builds from a level of a call's
    reasoning_effort, where its automatic summary is on (reasoning_auto_summary, or LITELLM_REASONING_AUTO_SUMMARY), for
    the deployment's model (opt_in_auto_reasoning_summary); None where it is off or the guard cannot tell."""
    found = deployment_provider(deployment)
    if found is None:
        return None
    name, provider, _ = found
    try:
        summary = importlib.import_module(RESPONSES_UTILS_MODULE).opt_in_auto_reasoning_summary(name, provider)
    except Exception:  # noqa: BLE001
        return None
    return summary if isinstance(summary, str) and summary else None


def default_reasoning_lost(request_kwargs, deployment, field, fields, default):
    """Where the call's own reasoning, with the default of its extra_body under its fields, would not bring the provider
    the reasoning that it should get: (why, that reasoning), or None, also where the guard cannot tell.

    The hook judges the effort after the move, before LiteLLM resolves it (judged_effort): an effort that the deployment
    does not take becomes one that it takes, such as low for none to a deployment that declares low and high, which
    LiteLLM's resolution drops with drop_params. LiteLLM then sends the call's own reasoning (requested_reasoning) after
    it resolves the effort, removes what the call's additional_drop_params name, and runs its mapper, which refuses or
    drops the whole object where that asks for an effort and the model, by the price table, does not reason
    (responses_mapped); the extra_body passes all three. The provider should get each field of the call's own that the
    drops leave, as the guard judges and LiteLLM resolves it, so also no effort for an effort of default that LiteLLM
    resolves to none, and each other field of the default, as the extra_body brings it, with its effort as the guard
    judges it, past the drops, and LiteLLM would resolve it for the call, so that a default of none is low and a default
    of default is no effort for a deployment that declares low and high; a field of the call's that the drops remove is
    not restored. Where the call's own reasoning would not bring each of these fields (delivered), they go into a new
    reasoning object of the extra_body, which replaces the call's own on the wire: why is the call's
    additional_drop_params where they remove such a field, else LiteLLM's mapper."""
    candidate = dict(request_kwargs)
    set_effort_value(candidate, field, fields)
    mapped = responses_mapped(judged_effort(candidate, deployment), deployment)
    if mapped is None:
        return None
    drops = configured_drops(request_kwargs)
    own = requested_reasoning(request_kwargs, deployment)
    own = own if isinstance(own, dict) else None
    asked = without_configured_drops({"reasoning": own}, drops).get("reasoning") if own is not None else None
    view = {name: item for name, item in request_kwargs.items() if name not in REASONING_PARAMETERS}
    sent = (responses_sent(judged_effort({**view, "reasoning": own}, deployment), deployment).get("reasoning")
            if own is not None else None)
    added = {name: item for name, item in default.items() if not (isinstance(asked, dict) and name in asked)}
    undropped = {name: item for name, item in view.items() if name != ADDITIONAL_DROPS}
    resolved = (responses_reasoning(judged_effort({**undropped, "reasoning": added}, deployment), deployment)[0]
                if added else None)
    provided = {**(dict(resolved) if isinstance(resolved, dict) else {}),
                **(dict(sent) if isinstance(sent, dict) else {})}
    delivered = mapped.get("reasoning")
    if set(provided) <= set(delivered if isinstance(delivered, dict) else ()):
        return None
    dropped = without_configured_drops({"reasoning": fields}, drops).get("reasoning")
    return (DROPS_LOSE_REASONING if not set(provided) <= set(dropped if isinstance(dropped, dict) else ())
            else MAPPER_LOSES_REASONING), provided


def judged_effort(request_kwargs, deployment):
    """A Responses API call with the effort that the guard sends for it to the deployment (send_taken_effort), changed
    in place: the call. The hook judges the effort after it moved a default of the extra_body (fold_extra_body_effort),
    so the move is judged with that effort; an effort that the call's additional_drop_params remove is not judged."""
    send_taken_effort(request_kwargs, deployment, True)
    return request_kwargs


def strip_refused_reasoning(request_kwargs, deployment, responses=False, mapped=True):
    """Remove the reasoning parameters that the deployment refuses, in place; the names removed.

    reasoning_effort in the Chat Completions form, and the reasoning object in
    the Responses API form. This is what LiteLLM's drop_params does for these
    parameters, without the other parameters drop_params drops. On Chat
    Completions, the effort that the deployment's declared levels take stays
    (declaration_takes_effort), and so does a parameter that the call allows
    (allowed_openai_params): LiteLLM sends it as it is.

    LiteLLM's Responses API sends one reasoning: the call's object, else its
    reasoning_effort, which a deployment can set as a default. So the guard
    keeps both or removes both: removing the object alone would have LiteLLM
    send the effort in its place. Both stay when the declared levels take the
    effort, or when the reasoning has no effort, such as a summary alone, and
    the deployment says that its model reasons, by its declared levels or
    without them by supports_reasoning (declaration_keeps_reasoning), or when
    the call allows reasoning, the parameter that LiteLLM sends, and LiteLLM
    sends it: its mapper of the Responses API refuses it also when the call
    allows it, unless the call's drop_params have LiteLLM put it back
    (mapper_refuses_reasoning). The mapper judges the model by the name that
    LiteLLM dispatches, so it can refuse the reasoning of a model that Chat
    Completions takes it for: openai/team/gpt-4o is a model that Chat
    Completions does not know and sends reasoning_effort to, and the mapper
    judges gpt-4o, which does not reason (mapper_refuses_any_reasoning),
    whatever the call's additional_drop_params leave of the call's reasoning.
    Reasoning that these drops remove whole is LiteLLM's to remove
    (drops_remove_reasoning); what they leave of it, such as a summary past a
    drop of reasoning.effort, is judged as the call's reasoning is.
    A turn of a native Responses WebSocket goes
    to the provider without that mapper (mapped off): the deployment's
    declared levels, or without them its model_info's supports_reasoning, keep
    its reasoning there.
    """
    present = [name for name in REASONING_PARAMETERS if request_kwargs.get(name) is not None]
    if not present:
        return []
    if responses:
        if drops_remove_reasoning(request_kwargs, deployment):
            return []
        if not refuses_reasoning(deployment) and not mapper_refuses_any_reasoning(request_kwargs, deployment):
            return []
        if (declaration_takes_effort(request_kwargs, deployment, True, mapped)
                or declaration_keeps_reasoning(request_kwargs, deployment)
                or ("reasoning" in allowed_parameters(request_kwargs)
                    and not mapper_refuses_reasoning(request_kwargs, deployment))):
            return []
    else:
        if not refuses_reasoning(deployment):
            return []
        if declaration_takes_effort(request_kwargs, deployment):
            present = [name for name in present if name != "reasoning_effort"]
        allowed = allowed_parameters(request_kwargs)
        present = [name for name in present if name not in allowed]
    for name in present:
        request_kwargs.pop(name, None)
    return present


def strip_refused_overlay(request_kwargs, deployment):
    """Remove, in place, the reasoning object of a Responses API call's extra_body (EXTRA_BODY_REASONING) for a
    deployment that does not reason, in a new extra_body, with the call's own reasoning that it replaces; the names
    removed. LiteLLM lays the extra_body over the request after its mapper judged the call's own reasoning, so the
    provider gets that object as it is, also an effort that the guard moved there (fold_extra_body_effort), and a model
    that does not reason refuses it. The object goes to the provider without the mapper, as a turn of a native
    Responses WebSocket does, so it is judged as such a turn's reasoning is (strip_refused_reasoning, mapped off): the
    deployment's declared levels that take its effort, or without them its model_info's supports_reasoning, keep it,
    and so does reasoning that the call allows (allowed_openai_params). Declared levels say that the model reasons, so
    they keep an object without an effort too, such as one with a summary alone (declaration_keeps_reasoning).
    LiteLLM removes what the call's additional_drop_params name from what its mapper gets, not from the extra_body, so
    the object is judged without them, in a copy: the request keeps them for LiteLLM. The object replaces the call's
    own reasoning on the wire, so where it goes, the call's own reasoning and reasoning_effort go too, also where the
    guard's rule for the call's own kept them: else the call's own effort would reach the model in place of the
    model's default."""
    overlay = overlaid_reasoning(request_kwargs)
    if overlay is None or "reasoning" in allowed_parameters(request_kwargs):
        return []
    judged = {name: value for name, value in request_kwargs.items()
              if name not in (*REASONING_PARAMETERS, ADDITIONAL_DROPS)}
    judged["reasoning"] = overlay
    if not strip_refused_reasoning(judged, deployment, True, mapped=False):
        return []
    set_effort_value(request_kwargs, EXTRA_BODY_REASONING, None)
    shadowed = [name for name in REASONING_PARAMETERS if request_kwargs.get(name) is not None]
    for name in shadowed:
        request_kwargs.pop(name)
    return [EXTRA_BODY_REASONING, *shadowed]


def called_deployment(kwargs, chat=False):
    """The deployment that LiteLLM is about to call, from the arguments of the call, or None without a model.

    The router calls a deployment with its litellm_params as arguments, and its model_info. After this hook, LiteLLM
    fills in, on every API, the values of the stored credential that the call names where the call sets none
    (with_stored_credential): such a credential can give the deployment its api_base. On a Chat Completions call,
    LiteLLM renames the model by its model_alias_map (litellm_settings), takes the call's base_url over its api_base as
    the endpoint, and takes the azure provider for a call with the azure flag, and for a call with a deployment_id,
    which it calls in place of the model (litellm.completion). So for such a call, the deployment's api_base, provider
    and model are those; the call goes on to the deployment that the router picked. LiteLLM's Responses API reads none
    of these Chat Completions settings.
    """
    model = kwargs.get("model") if isinstance(kwargs, dict) else None
    if not isinstance(model, str) or not model:
        return None
    kwargs = with_stored_credential(kwargs)
    params = {"model": model}
    for name in ("custom_llm_provider", "base_model", "api_base"):
        value = kwargs.get(name)
        if isinstance(value, str) and value:
            params[name] = value
    if chat:
        aliases = getattr(litellm, "model_alias_map", None)
        alias = aliases.get(model) if isinstance(aliases, dict) else None
        if isinstance(alias, str) and alias:
            params["model"] = alias
    base_url = kwargs.get("base_url")
    if chat and isinstance(base_url, str) and base_url:
        params["api_base"] = base_url
    if chat and kwargs.get("azure") is True:
        params["custom_llm_provider"] = "azure"
    named = kwargs.get("deployment_id")
    if chat and isinstance(named, str):
        params.update(model=named, custom_llm_provider="azure")
    info = kwargs.get("model_info")
    return {"litellm_params": params, "model_info": info if isinstance(info, dict) else {}}


def with_stored_credential(kwargs):
    """The arguments of a call with the values of the stored credential that it names (litellm_credential_name), where
    it sets none of its own, as LiteLLM fills them in after the deployment hook (with_named_credential): the request's
    and the deployment's own settings come first. A credential that LiteLLM does not have gives none; LiteLLM logs
    it."""
    try:
        if importlib.import_module(CREDENTIAL_ACCESSOR_MODULE).CredentialAccessor.find_credential(
                kwargs.get(CREDENTIAL_NAME)) is None:
            return kwargs
        return dict(importlib.import_module(NAMED_CREDENTIAL_MODULE).with_named_credential(kwargs))
    except Exception:  # noqa: BLE001
        return kwargs


def called_model(kwargs):
    """The model name of the call, for the guard's log.

    The tier that an auto router chose, by its routing decision; else the model name that the router records for
    the call; else the deployment's model. A router's classifier call to a decision model carries the metadata of
    the router's request too, with the router's name, after the bucket in which the router records the call.
    """
    buckets = [bucket for name in METADATA_BUCKETS if isinstance(bucket := kwargs.get(name), dict)]
    for bucket in buckets:
        decision = bucket.get(ROUTING_DECISION)
        routed = decision.get(ROUTED_MODEL) if isinstance(decision, dict) else None
        if isinstance(routed, str) and routed:
            return routed
    for bucket in buckets:
        group = bucket.get(MODEL_GROUP)
        if isinstance(group, str) and group:
            return group
    return kwargs.get("model")


def access_groups(deployment):
    """The access groups a deployment belongs to."""
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    groups = info.get("access_groups") if isinstance(info, dict) else None
    if not isinstance(groups, (list, tuple)):
        return ()
    return tuple(group for group in groups if isinstance(group, str))


def copilot_groups(deployment):
    """The per-Agent GitHub Copilot access groups a deployment belongs to."""
    return tuple(group for group in access_groups(deployment) if group.startswith(COPILOT_GROUP_PREFIX))


def caller_key(request_kwargs):
    """The calling key the proxy put on the request, or None when there is none."""
    if not isinstance(request_kwargs, dict):
        return None
    for name in METADATA_BUCKETS:
        bucket = request_kwargs.get(name)
        if isinstance(bucket, dict) and bucket.get(CALLER_KEY) is not None:
            return bucket[CALLER_KEY]
    return None


def caller_models(request_kwargs):
    """The models the calling key was granted, or None when the caller is unknown.

    An empty list, as the master key has, means every model to LiteLLM; it
    holds no access group, so it reaches no Copilot route.
    """
    caller = caller_key(request_kwargs)
    if caller is None:
        return None
    models = caller.get("models") if isinstance(caller, dict) else getattr(caller, "models", None)
    return [model for model in models if isinstance(model, str)] if isinstance(models, (list, tuple)) else []


def operator_groups(caller):
    """The access groups of a key the CetiRun operator issued, or None for any other caller.

    Only the key the proxy authenticated counts, as LiteLLM's UserAPIKeyAuth,
    never a dict. The master key, which has no models, keys granted "*",
    every model or models by name, are other callers.
    """
    if not isinstance(caller, UserAPIKeyAuth):
        return None
    models = caller.models
    if not models or not isinstance(models, (list, tuple)):
        return None
    if not all(isinstance(name, str) and (name.startswith(OPERATOR_GROUP_PREFIX) or name == NO_MODELS)
               for name in models):
        return None
    return frozenset(models)


def classifier_call(request_kwargs):
    """Whether the request is the call an auto router makes to classify a request."""
    return isinstance(request_kwargs, dict) and any(
        isinstance(bucket := request_kwargs.get(name), dict) and bucket.get(CALL_ORIGIN) == CLASSIFIER_ORIGIN
        for name in METADATA_BUCKETS
    )


def request_call_type(request_kwargs):
    """The API the request came through, as the proxy recorded it, or None when it recorded none.

    The proxy sets the request's logging object for every request it serves,
    before routing, from the route that received the request rather than from
    its body. Calls LiteLLM makes itself, such as an auto router's classifier
    call, have none.
    """
    if not isinstance(request_kwargs, dict):
        return None
    call_type = getattr(request_kwargs.get(LOGGING_OBJECT), "call_type", None)
    call_type = getattr(call_type, "value", call_type)
    return call_type if isinstance(call_type, str) and call_type else None


def model_groups(model, deployments, team_id):
    """The access groups of every deployment of the model, available or not.

    The callback is given only the deployments still available; the live
    router knows the rest. Without it, the deployments given are all there is
    to go on.
    """
    router = live_router()
    if router is not None:
        try:
            return set(router.get_model_access_groups(model_name=model, team_id=team_id))
        except Exception:  # the answer only chooses between two refusals; fall back to the deployments given
            pass
    return {group for deployment in deployments for group in access_groups(deployment)}


def conversation_model(name, router):
    """Whether a model the listing offers answers conversations: one of its deployments has a chat mode
    or none, as the CetiRun operator decides which models to give Agents. Without the router, or for a
    name with no deployment of its own, the name is kept."""
    if router is None:
        return True
    try:
        deployments = router.get_model_list(model_name=name) or []
    except Exception:  # a listing never fails on this filter
        return True
    if not deployments:
        return True
    return any(((deployment.get("model_info") or {}).get("mode") if isinstance(deployment, dict) else None) in CHAT_MODES
               for deployment in deployments)


def evaluation_only(deployment):
    """Whether the deployment is a decision model, which LiteLLM lists with the evaluation mode."""
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    return isinstance(info, dict) and info.get("mode") == "evaluation"


def decision_context(deployment):
    """The decision model's context in tokens: the deployment's model_info.max_input_tokens, or
    Microsoft-Decision-1's when it states none."""
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    size = info.get("max_input_tokens") if isinstance(info, dict) else None
    if isinstance(size, int) and not isinstance(size, bool) and size > 0:
        return size
    return DECISION_CONTEXT_TOKENS


def utf8_size(text):
    """The bytes text takes as UTF-8. A lone surrogate, which JSON can carry, counts as three."""
    return len(text.encode("utf-8", "surrogatepass"))


def utf8_head(text, size):
    """The longest beginning of text that takes at most size bytes of UTF-8, cut between characters."""
    return text.encode("utf-8", "surrogatepass")[:max(size, 0)].decode("utf-8", "ignore")


def utf8_tail(text, size):
    """The longest end of text that takes at most size bytes of UTF-8, cut between characters."""
    if size <= 0:
        return ""
    data = text.encode("utf-8", "surrogatepass")
    if size >= len(data):
        return text
    return data[len(data) - size:].decode("utf-8", "ignore")


def beginning_and_end(text, size):
    """text in at most size bytes of UTF-8: whole when it fits, else its beginning and its end with an
    elision line between."""
    if utf8_size(text) <= size:
        return text
    room = size - len(ELISION)
    if room <= 0:
        return utf8_tail(text, size)
    head = int(room * HEAD_SHARE)
    return utf8_head(text, head) + ELISION + utf8_tail(text, room - head)


def question_size(questions):
    """The bytes the questions take as compact JSON, which the decision model reads with the request."""
    try:
        text = json.dumps(questions, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError, RecursionError):
        text = repr(questions)
    return utf8_size(text)


def bounded_classifier_state(state, budget):
    """(the request a router sends a decision model in at most budget bytes of UTF-8, what it keeps);
    (state, None) when it fits already, so a second pass changes nothing.

    The newest message, after the last "Classify this message:" line, which LiteLLM writes last, is kept
    whole when it fits in the budget less what the rest needs, a quarter of the budget at most; otherwise
    the line and the message's beginning and end. The rest, the caller's system prompt and earlier
    messages, keeps its beginning and its end in the room left. Without that line, the request keeps its
    beginning and its end.
    """
    if utf8_size(state) <= budget:
        return state, None
    split = state.rfind(CLASSIFY_MARKER)
    if split < 0:
        return beginning_and_end(state, budget), KEPT_REQUEST_ENDS
    rest, newest = state[:split], state[split:]
    reserved = min(utf8_size(rest), budget // 4)
    if budget - reserved < len(CLASSIFY_MARKER):
        return beginning_and_end(state, budget), KEPT_REQUEST_ENDS
    kept = KEPT_NEWEST
    if utf8_size(newest) > budget - reserved:
        message = newest[len(CLASSIFY_MARKER):]
        newest = CLASSIFY_MARKER + beginning_and_end(message, budget - reserved - len(CLASSIFY_MARKER))
        kept = KEPT_BOTH_ENDS
    return beginning_and_end(rest, budget - utf8_size(newest)) + newest, kept


def bound_classifier_request(request_kwargs, deployment):
    """Shorten, in place, the request a router sends a decision model to classify, to fit the context of the
    model's deployment: (bytes before, bytes after, the context in tokens, what it keeps), or None when it fits
    or is not such a request.

    LiteLLM's complexity router sends a jev classifier the caller's whole system prompt, up to three
    earlier user messages and the newest one, however long they are. Microsoft-Decision-1 refuses a
    request over its context, and the router then classified the request with its fallback instead. The
    decision model takes as many tokens as its context, less the questions, the service's own template
    and the decision token. A token of the byte-level tokenizers decision models use is at least one
    byte of UTF-8 (Microsoft-Decision-1 is post-trained from Qwen3.5-9B), so a request of at most that
    many bytes fits in any language: Chinese text takes about three bytes a token, English about four.
    That leaves several times what the router needs; LiteLLM quotes at most 8,000 characters of earlier
    messages.

    Only a router's own call is changed: marked as the classifier's, with the Decisions API's state and
    questions. A client's own call to the Decisions API, and a classifier call that asks a chat model,
    are left as they are.
    """
    if not classifier_call(request_kwargs):
        return None
    state, questions = request_kwargs.get("state"), request_kwargs.get("questions")
    if not isinstance(state, str) or not isinstance(questions, dict):
        return None
    context = decision_context(deployment)
    budget = max(context - question_size(questions) - DECISION_RESERVE_BYTES, DECISION_MINIMUM_BYTES)
    shortened, kept = bounded_classifier_state(state, budget)
    if kept is None:
        return None
    request_kwargs["state"] = shortened
    return utf8_size(state), utf8_size(shortened), context, kept


def live_router():
    """The proxy's router, or None before it has one."""
    return getattr(sys.modules.get(PROXY_SERVER_MODULE), "llm_router", None)


def router_params(name, router, prefix=AUTO_ROUTER_PREFIX):
    """The litellm_params of the auto router the model name stands for, one whose model starts with prefix,
    or None when the name is not one or the router cannot tell."""
    if router is None or not isinstance(name, str) or not name:
        return None
    try:
        deployments = router.get_model_list(model_name=name) or []
    except Exception:  # noqa: BLE001  # a request never fails on this lookup
        return None
    for deployment in deployments:
        params = deployment.get("litellm_params") if isinstance(deployment, dict) else None
        model = params.get("model") if isinstance(params, dict) else None
        if isinstance(model, str) and model.startswith(prefix):
            return params
    return None


def tier_models(value):
    """The model names a tier of a complexity router names: one name, or a list of names or of entries with a
    model_name."""
    names = []
    for entry in value if isinstance(value, list) else [value]:
        name = entry.get("model_name") if isinstance(entry, dict) else entry
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return names


def router_tiers(params):
    """[(tier, its model names)] of a complexity router, LiteLLM's tiers lowest first, then any other tiers in
    the order the configuration lists them."""
    config = params.get("complexity_router_config")
    tiers = config.get("tiers") if isinstance(config, dict) else None
    if not isinstance(tiers, dict):
        return []
    rank = {tier: index for index, tier in enumerate(TIER_ORDER)}
    ordered = sorted(tiers, key=lambda tier: rank.get(tier, len(TIER_ORDER)))
    return [(tier, models) for tier in ordered if (models := tier_models(tiers[tier]))]


def router_default_model(params, tiers):
    """The model a complexity router sends a request it cannot classify, as LiteLLM chooses it: the router's
    complexity_router_default_model, else the first model of its fallback_tier, of MEDIUM, then of SIMPLE."""
    default = params.get("complexity_router_default_model")
    if isinstance(default, str) and default:
        return default
    config = params.get("complexity_router_config")
    fallback_tier = config.get("fallback_tier") if isinstance(config, dict) else None
    by_tier = dict(tiers)
    for tier in (fallback_tier, *DEFAULT_MODEL_TIERS):
        if isinstance(tier, str) and by_tier.get(tier):
            return by_tier[tier][0]
    return None


def tier_fallbacks(params, is_router):
    """{model: the models to try after it} for each model a complexity router sends requests to answer.

    After a tier's model: the other models of its tier, the models of the tiers above it, lowest first, then
    the router's default model, then the models of the tiers below it, highest first. A model of several
    tiers follows its highest. The default model, when it is no tier's model, is placed like the medium
    tier, or the lowest. A model that is itself a router is left out.
    """
    tiers = router_tiers(params)
    default = router_default_model(params, tiers)

    def chain(model, position, in_tier):
        peers = tiers[position][1] if in_tier else []
        above = [name for _, names in tiers[position + 1 if in_tier else position:] for name in names]
        below = [name for _, names in reversed(tiers[:position]) for name in names]
        ordered = []
        for name in (*peers, *above, *([default] if default else []), *below):
            if name != model and name not in ordered and not is_router(name):
                ordered.append(name)
        return ordered

    chains = {}
    for position, (_, names) in enumerate(tiers):
        for name in names:
            chains[name] = chain(name, position, True)
    if default and default not in chains and not is_router(default):
        tier_names = [tier for tier, _ in tiers]
        position = tier_names.index("MEDIUM") if "MEDIUM" in tier_names else 0
        chains[default] = chain(default, position, False)
    return {name: ordered for name, ordered in chains.items() if ordered and not is_router(name)}


def add_tier_fallbacks(data, router):
    """Give a request for a complexity router fallbacks to the router's other models, in place; the router's
    name when it does, else None.

    Left as they are: a request that names its own fallbacks or turns them off, one whose key or team router
    settings name fallbacks, and the models the router setting fallbacks already names, or the router itself.
    Fallbacks for every model ("*") follow a model's own.
    """
    if not isinstance(data, dict) or FALLBACKS in data or data.get(DISABLE_FALLBACKS):
        return None
    override = data.get(ROUTER_SETTINGS_OVERRIDE)
    if isinstance(override, dict) and override.get(FALLBACKS):
        return None
    name = data.get("model")
    params = router_params(name, router, COMPLEXITY_ROUTER)
    if params is None:
        return None
    configured = [entry for entry in getattr(router, "fallbacks", None) or [] if isinstance(entry, dict) and entry]
    keys = {next(iter(entry)) for entry in configured}
    if name in keys:
        return None
    generic = next((entry[GENERIC_FALLBACK] for entry in configured
                    if isinstance(entry.get(GENERIC_FALLBACK), list)), [])
    added = []
    for model, ordered in tier_fallbacks(params, lambda other: router_params(other, router) is not None).items():
        if model in keys:
            continue
        ordered = ordered + [target for target in generic
                             if isinstance(target, str) and target != model and target not in ordered]
        added.append({model: ordered})
    if not added:
        return None
    data[FALLBACKS] = [*configured, *added]
    return name


def strip_retry_override(data):
    """Remove the retry settings from the router settings LiteLLM merges into the request, in place; whether
    there were any."""
    override = data.get(ROUTER_SETTINGS_OVERRIDE) if isinstance(data, dict) else None
    if not isinstance(override, dict) or not any(name in override for name in RETRY_PARAMETERS):
        return False
    data[ROUTER_SETTINGS_OVERRIDE] = {key: value for key, value in override.items() if key not in RETRY_PARAMETERS}
    return True


def hide_router_details():
    """Keep LiteLLM from appending its internal model groups, fallbacks and timeouts to the errors it returns."""
    if hasattr(litellm, "expose_router_debug_in_errors"):
        litellm.expose_router_debug_in_errors = False


def has_deployment(name, router):
    """Whether the name is a model with a deployment of its own. A Team's router is registered under the
    same name as its access group, so being one of the key's groups does not make a name a placeholder.
    Without the router, or when it cannot answer, it is not known to be a model."""
    if router is None:
        return False
    try:
        return bool(router.get_model_list(model_name=name))
    except Exception:  # a listing never fails on this filter
        return False


def without_cooldown_list(text):
    """The text without LiteLLM's list of deployments in cooldown, or None when it has none."""
    if not isinstance(text, str) or NO_DEPLOYMENTS not in text or "cooldown_list=" not in text:
        return None
    return COOLDOWN_LIST.sub("", text)


def remove_cooldown_list(error):
    """Remove the list from the error's message in place. True when there was one."""
    changed = False
    arguments = getattr(error, "args", ())
    if isinstance(arguments, tuple):
        cleaned = tuple(without_cooldown_list(argument) or argument for argument in arguments)
        if cleaned != arguments:
            error.args = cleaned
            changed = True
    message = getattr(error, "message", None)
    cleaned = without_cooldown_list(message)
    if cleaned is not None:
        try:
            error.message = cleaned
            changed = True
        except (AttributeError, TypeError):
            pass
    return changed


def finite(amount):
    """Whether the amount is a finite number."""
    return isinstance(amount, (int, float)) and not isinstance(amount, bool) and math.isfinite(amount)


def usd(amount):
    """A finite amount of US dollars as the Gateway's message states it: in cents from one dollar
    up, with up to six places below, so that a small budget does not read as zero."""
    if abs(amount) >= 1:
        return f"{amount:.2f}"
    whole, _, places = f"{amount:.6f}".rstrip("0").partition(".")
    return f"{whole}.{places.ljust(2, '0')}"


def budget_reset(error, caller, now):
    """When the spent budget resets, or None when that is not known or the reset is already due.

    Only the calling key's own budget carries its reset time on the key LiteLLM hands the hook. A
    window of the key's budget_limits or another entity's budget resets on its own schedule. LiteLLM
    applies resets in a job that runs about every ten minutes, so a reset can be due and not yet
    applied."""
    if getattr(error, "entity_type", None) != KEY_BUDGET:
        return None
    refused, own = getattr(error, "max_budget", None), getattr(caller, "max_budget", None)
    if not (finite(refused) and finite(own) and math.isclose(refused, own)):
        return None
    reset = getattr(caller, "budget_reset_at", None)
    if not isinstance(reset, datetime.datetime):
        return None
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=datetime.timezone.utc)
    reset = reset.astimezone(datetime.timezone.utc)
    return reset if reset > now else None


def budget_refusal(error, caller, now=None):
    """The Gateway's message for LiteLLM's refusal of a request whose budget is spent, or None for
    any other error."""
    refusal = getattr(litellm, "BudgetExceededError", None)
    if not (isinstance(refusal, type) and isinstance(error, refusal)):
        return None
    agent = operator_groups(caller) is not None
    who = "this Agent" if agent else "this key"
    spent, budget = getattr(error, "current_cost", None), getattr(error, "max_budget", None)
    amounts = finite(spent) and finite(budget)
    entity = getattr(error, "entity_type", None)
    refused = "its model requests"
    if entity == TEAM_BUDGET:
        team = "Team" if agent else "team"
        spender = f"the {team} of {who}"
        refused = f"the model requests of the {team}'s {'Agents' if agent else 'keys'}"
    else:
        spender = who if entity == KEY_BUDGET else None
    if spender is None:
        state = f"a budget that applies to {who} is used up"
        if amounts:
            state += f": {usd(spent)} USD spent of {usd(budget)} USD"
    elif amounts:
        state = f"{spender} has spent {usd(spent)} USD of its {usd(budget)} USD budget"
    else:
        state = f"{spender} has used up its budget"
    reset = budget_reset(error, caller, now or datetime.datetime.now(datetime.timezone.utc))
    until = f" until the budget resets on {reset:%Y-%m-%d %H:%M} UTC" if reset else ""
    return (f"CetiRun AI Gateway: {state}. The Gateway refuses {refused}{until}. "
            f"A CetiRun administrator can raise the budget{' sooner' if reset else ''}.")


def replace_message(error, message):
    """Give the error this message where LiteLLM reads it: its message and its arguments."""
    error.args = (message,)
    try:
        error.message = message
    except (AttributeError, TypeError):
        pass


# The status of the Gateway's answer when a provider refused the Gateway's own credentials: the
# upstream failed, not the client's request or key.
PROVIDER_CREDENTIALS_STATUS = 502
# Its OpenAI error codes, by which a client tells it from other upstream failures: a provider of a shared
# model, or an Agent's GitHub Copilot route, refused. The type is the one LiteLLM gives a 502. OpenAI's
# SDKs do not retry an answer with x-should-retry: false.
PROVIDER_CREDENTIALS_CODE = "cetirun_provider_credentials"
COPILOT_CREDENTIALS_CODE = "cetirun_copilot_credentials"
PROVIDER_CREDENTIALS_TYPE = "internal_server_error"
NO_RETRY = {"x-should-retry": "false"}
# The providers through which an Agent's GitHub Copilot route reaches GitHub: its Copilot proxy,
# or GitHub Copilot itself.
COPILOT_ROUTE_PROVIDERS = frozenset(("litellm_proxy", "github_copilot"))
# The status that LiteLLM's router records for a deployment that it cooled down after a provider's 401.
CREDENTIALS_REFUSED_STATUS = "401"


class ProviderCredentialsRefused(ProxyException, HTTPException):
    """The Gateway's answer when a provider refused the Gateway's credentials: 502, one of the Gateway's
    OpenAI error codes, and x-should-retry: false.

    LiteLLM takes a failure hook's answer only when it is an HTTPException, and it writes the status as the
    error code of an HTTPException. An answer that is a ProxyException it raises as it is, with its headers,
    and Starlette finds the proxy's handler for ProxyException first for this class: that handler writes
    to_dict() as the error. So the answer is both. ProxyException.__init__ would hand its message to
    HTTPException.__init__ here, so the fields of both are set directly.
    """

    def __init__(self, detail, code=PROVIDER_CREDENTIALS_CODE):
        Exception.__init__(self, detail)
        self.status_code, self.detail, self.headers = PROVIDER_CREDENTIALS_STATUS, detail, dict(NO_RETRY)
        self.message, self.type, self.param = detail, PROVIDER_CREDENTIALS_TYPE, None
        self.code, self.openai_code = str(PROVIDER_CREDENTIALS_STATUS), code
        self.provider_specific_fields = None

    def to_dict(self):
        return {"message": self.message, "type": self.type, "param": self.param, "code": self.openai_code}


def credentials_refusal_answer(providers, model, caller):
    """The Gateway's answer when the providers of a model's deployments refused the Gateway's credentials."""
    named = f"the model {model}" if isinstance(model, str) and model else "the requested model"
    agent = operator_groups(caller) is not None
    key = "The key of this Agent" if agent else "Your key"
    if agent and all(provider in COPILOT_ROUTE_PROVIDERS for provider in providers):
        return ProviderCredentialsRefused(
            f"CetiRun AI Gateway: the GitHub Copilot route of {named} refused its credentials. {key} is not the "
            "cause. The owner of this Agent can sign in to GitHub Copilot again in the Portal. If that does not "
            "help, a CetiRun administrator must examine the route.", COPILOT_CREDENTIALS_CODE)
    return ProviderCredentialsRefused(
        f"CetiRun AI Gateway: the provider of {named} refused the credentials of the AI Gateway. {key} is not the "
        "cause. A CetiRun administrator must fix the provider configuration of the model.")


def provider_credentials_refusal(error, request_data, caller):
    """The Gateway's answer for a provider that refused the Gateway's credentials for a deployment, or
    None for any other error.

    LiteLLM raises AuthenticationError, with the provider it called, only for a provider's 401: a key
    the Gateway does not accept is refused before any model is called, with another error. So the
    calling key is not the cause, and the answer must not read as a refused key. Its subclass
    CallerCredentialAuthenticationError is about the caller: the calling user's own provider connection,
    such as LiteLLM's per-user GitHub Copilot sign-in, is missing or was refused, and LiteLLM's 401 tells
    the caller to connect again. It keeps that answer."""
    refusal = getattr(litellm, "AuthenticationError", None)
    if not (isinstance(refusal, type) and isinstance(error, refusal)):
        return None
    caller_scoped = getattr(litellm, "CallerCredentialAuthenticationError", None)
    if isinstance(caller_scoped, type) and isinstance(error, caller_scoped):
        return None
    provider = getattr(error, "llm_provider", None)
    if not isinstance(provider, str) or not provider:
        return None
    model = request_data.get("model") if isinstance(request_data, dict) else None
    return credentials_refusal_answer((provider,), model, caller)


def field_of(value, name):
    """A field of a dict or an attribute of an object, for LiteLLM records that are either."""
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


async def credentials_cooldown(error, router):
    """The providers of the deployments that a cooldown error names, when the router cooled down each of
    them after its provider refused the Gateway's credentials; None for any other error or cooldown.

    After a provider's 401, LiteLLM cools the deployment down for some seconds, and it refuses requests
    for the model in this time with RouterRateLimitError (429). The error names the deployments, not why
    they cool down; the router's record of each cooldown has the status of the failure that started it."""
    if router is None or getattr(error, "all_deployments_in_cooldown", None) is not True:
        return None
    ids = [field_of(info, "model_id") for info in getattr(error, "cooldown_deployments", None) or ()]
    if not ids or not all(isinstance(model_id, str) and model_id for model_id in ids):
        return None
    try:
        cooldowns = router.health().cooldowns
        active = dict(await cooldowns.async_get_active_cooldowns(model_ids=ids, parent_otel_span=None))
        registry = router.registry()
        found = [deployment_provider(registry.deployment_dict(model_id)) for model_id in ids]
    except Exception:  # noqa: BLE001  # a request never fails on this lookup
        return None
    statuses = {str(field_of(active.get(model_id), "status_code")) for model_id in ids}
    if statuses != {CREDENTIALS_REFUSED_STATUS} or not all(found):
        return None
    return tuple(provider for _, provider, _ in found)


class ModelRefused(HTTPException):
    """The refusal of a model the calling key may not use.

    LiteLLM treats a 403 HTTPException from a callback as a guardrail's
    decision: it does not retry it, fall back or cool the model down, and the
    caller gets a 403 permission_error with the detail as its message. Without
    deployments LiteLLM would answer "No deployments available" with 429, which
    agents retry; the message must not contain that text, which the proxy maps
    to 429 too.
    """

    def __init__(self, model):
        super().__init__(status_code=403, detail=f"This key may not use the model {model}.")
        self.refused_model = model


class DecisionModelRefused(HTTPException):
    """The refusal of a decision model asked for through an API other than LiteLLM's Decisions API.

    Raised before any deployment is called, so the provider never sees the
    request and LiteLLM does not cool the deployment down; as for ModelRefused,
    LiteLLM treats a 400 HTTPException from a callback as a guardrail's
    decision and neither retries nor falls back.
    """

    def __init__(self, model, call_type):
        super().__init__(status_code=400,
                         detail=f"The model {model} is a decision model: call it through /v1/systemone or /v1/decisions.")
        self.refused_model = model
        self.refused_call_type = call_type


class Guard(CustomLogger):
    """Request sanitization, the deployments a key reaches, and caller-facing errors."""

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if isinstance(data, dict):
            for name in REQUEST_PARAMETERS:
                data.pop(name, None)
            strip_retry_override(data)
            add_tier_fallbacks(data, live_router())
        return None

    async def async_filter_deployments(
        self,
        model,
        healthy_deployments,
        messages,
        request_kwargs=None,
        parent_otel_span=None,
    ):
        """Leave out the deployments the calling key may not use.

        For every caller, the Copilot routes whose access group the key does
        not hold. For a key the operator issued, then also every deployment
        outside its access groups, except on a router's classifier call. An
        auto router's tier selection goes through this again with the same
        request, so a tier is held to the same rules. A request for a decision
        model through any API but the Decisions API is refused, for every
        caller. While encrypted content affinity applies to the model, unmarked
        or shortened encrypted reasoning is removed from a Responses API request
        first. A fallback after a deployment refused the request's encrypted
        reasoning is ended here, so the client gets that first error. A request
        to Azure OpenAI loses the fields it refuses in items that another
        provider returned.

        LiteLLM gives this hook a shallow copy of the request: an item of the
        request's input changed in place reaches the deployment, a field of the
        request removed here does not. The parameters that a deployment refuses
        are removed in async_pre_call_deployment_hook instead.
        """
        refusal = unreadable_reasoning_refusal(request_kwargs)
        if refusal is not None:
            verbose_proxy_logger.warning(
                "CetiRun guard: no fallback to %s: a deployment could not read the request's encrypted reasoning, "
                "and no other deployment can.", model)
            raise refusal_error(model, refusal)
        if isinstance(request_kwargs, dict) and isinstance(request_kwargs.get("input"), list) and affinity_enabled(model):
            removed = strip_unmarked_reasoning(request_kwargs["input"])
            if removed:
                verbose_proxy_logger.warning(
                    "CetiRun guard: removed the encrypted content of %d reasoning item%s without the Gateway's mark, "
                    "or shortened by the client, from a request for %s; no deployment may be able to read it.",
                    removed, "" if removed == 1 else "s", model)
        granted = set(caller_models(request_kwargs) or ())
        kept = [
            deployment
            for deployment in healthy_deployments
            if not (groups := copilot_groups(deployment)) or granted.intersection(groups)
        ]
        caller = caller_key(request_kwargs)
        held = operator_groups(caller)
        decision_model = bool(kept) and not classifier_call(request_kwargs) and all(map(evaluation_only, kept))
        if held is not None and decision_model:
            # A decision model answers only a router's classifier calls. Called directly, the provider
            # refused the request and LiteLLM cooled the deployment down, so every router classifying
            # with it fell back to its default classifier for everyone.
            raise ModelRefused(model)
        if decision_model:
            # Every other caller may use the Decisions API itself. A request through any other API is
            # refused here, where no deployment has been called yet; one the proxy recorded no API for,
            # such as a call LiteLLM makes itself, is left to LiteLLM.
            call_type = request_call_type(request_kwargs)
            if call_type is not None and call_type not in DECISIONS_CALL_TYPES:
                raise DecisionModelRefused(model, call_type)
        if held is not None and kept and not classifier_call(request_kwargs):
            allowed = [deployment for deployment in kept if held.intersection(access_groups(deployment))]
            if not allowed:
                # Nothing left, though the key may use the model: its deployments are
                # unavailable (cooldown, health checks), which LiteLLM reports itself.
                if held.intersection(model_groups(model, healthy_deployments, getattr(caller, "team_id", None))):
                    return allowed
                raise ModelRefused(model)
            kept = allowed
        if isinstance(request_kwargs, dict) and any(map(azure_openai, kept)):
            statuses, ids = strip_azure_refused_fields(request_kwargs.get("input"))
            if statuses or ids:
                router = routing_router(model, request_kwargs)
                verbose_proxy_logger.warning(
                    "CetiRun guard: removed the status of %d reasoning item%s and the ID of %d item%s longer than "
                    "%d characters from a request %s %s; Azure OpenAI refuses both.",
                    statuses, "" if statuses == 1 else "s", ids, "" if ids == 1 else "s", AZURE_MAX_ITEM_ID,
                    f"the router {router} sent to" if router else "for", model)
        return kept

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        """Remove what the deployment that LiteLLM is about to call refuses; the call's arguments.

        LiteLLM calls this hook before each call to a deployment, also before a
        retry or a fallback, with the arguments of that call, and continues with
        the arguments that the hook returns. Since LiteLLM 1.110.1,
        async_filter_deployments gets a copy of the request, so a parameter that
        it removed still reached the call, and the provider or LiteLLM's own
        check refused the request.

        A call to a deployment that does not reason loses its reasoning
        parameters, unless the levels that the deployment declares take its
        effort or, for reasoning without an effort, say that its model
        reasons. On a Responses API call that LiteLLM makes through that API, a
        reasoning_effort of the call's extra_body, which a deployment can set as
        a default, first goes into the reasoning that the provider gets, under
        that reasoning's own fields (fold_extra_body_effort): LiteLLM lays the
        extra_body over the request at its top, where the Responses API refuses
        the field. Where the call's own reasoning would lose it to the call's
        additional_drop_params or to LiteLLM's mapper, which the extra_body
        passes, it goes into a new reasoning object of the extra_body. A
        reasoning object of extra_body reaches the provider past
        LiteLLM's mapper, so an effort of default goes from it where the
        deployment declares its levels (strip_overlaid_default), and a
        deployment that does not reason loses it, with the call's own
        reasoning that it replaces (strip_refused_overlay).
        A reasoning effort that LiteLLM sends on the call and the
        deployment does not take becomes one it takes, or goes when LiteLLM
        refuses it for the call and the deployment's levels are not known
        (send_taken_effort). A call to a model that reasons loses the sampling
        parameters that the model refuses, by LiteLLM's rules for the call's
        endpoint: Chat Completions, or its mapper of the Responses API for a
        Responses API call, with the effort and the parameters that are left
        after the call's drop_params and additional_drop_params. On Chat
        Completions, top_logprobs goes with the logprobs that the guard
        removed, as the provider refuses it alone. A Responses
        API call that LiteLLM makes through Chat Completions is left to the call
        through Chat Completions, but for an effort that the deployment's
        declared levels do not take, which LiteLLM can drop as it builds that
        call; a Messages API call that LiteLLM sends through the Responses API
        or Chat Completions is left to the call through that API: LiteLLM calls
        this hook again for it. A Messages API call that
        LiteLLM sends to the deployment's own Messages API keeps its sampling
        parameters: LiteLLM's formatter of that API sends them as they are, and
        Chat Completions' rules do not apply. The connection to a provider's
        native Responses WebSocket keeps the deployment's defaults: LiteLLM
        fills them into each turn, where the guard judges the turn
        (install_websocket_turns). A router's call to a decision model to
        classify a request is shortened to fit the context of the deployment.
        Each attempt is judged by its own deployment: a model name with
        deployments that differ keeps a parameter for the deployments that take
        it.
        """
        if websocket_call(call_type):
            deployment = called_deployment(kwargs)
            OPENING_WEBSOCKET.set(None if deployment is None else (deployment, called_model(kwargs),
                                                                   allowed_parameters(kwargs)))
            return kwargs
        responses, messages = responses_call(call_type), messages_call(call_type)
        deployment = called_deployment(kwargs, chat=not (responses or messages))
        if deployment is None:
            return None
        model = called_model(kwargs)
        shortened = bound_classifier_request(kwargs, deployment)
        if shortened is not None:
            before, after, context, what = shortened
            verbose_proxy_logger.warning(
                "CetiRun guard: shortened a router's request to the decision model %s from %d to %d bytes, to fit "
                "its %d-token context; kept %s.", model, before, after, context, what)
        router = routing_router(model, kwargs)
        target = f"the router {router} sent to" if router else "for"
        route = responses_route(kwargs, deployment) if responses else None
        if responses and route == CHAT_COMPLETIONS:
            # LiteLLM can drop an effort that the levels that the deployment
            # declares do not take, with drop_params, as it builds the Chat
            # Completions call, whose hook then sees none: the effort asked for
            # becomes one that the declaration takes here. Without a
            # declaration, the hook of that call judges the effort, for the
            # model that it calls after LiteLLM's model_alias_map.
            if deployment_declaration(deployment) is not None:
                changes, efforts = send_taken_effort(kwargs, deployment, True)
                log_effort_changes(changes, efforts, f"a request {target} {model}")
            return kwargs
        if messages and messages_translated(deployment):
            return kwargs
        # LiteLLM lays the extra_body of a call that it makes through its Responses API over the request as it is, so
        # an effort there would reach the provider at the top of the request, where the Responses API refuses it.
        folded = fold_extra_body_effort(kwargs, deployment) if isinstance(route, tuple) else None
        if folded is not None:
            effort, field, lost = folded
            if field is None:
                verbose_proxy_logger.warning(
                    "CetiRun guard: removed extra_body.reasoning_effort %s from a request %s %s, as the Responses API "
                    "refuses a reasoning_effort of its own%s.", effort, target, model,
                    "; the reasoning object that it gets keeps its own effort" if effort_level(effort) else "")
            elif lost is not None:
                verbose_proxy_logger.warning(
                    "CetiRun guard: moved extra_body.reasoning_effort %s, under the request's own fields, into a new "
                    "extra_body.reasoning %s of a request %s %s, as the Responses API refuses a reasoning_effort of "
                    "its own, and the request's own reasoning would lose them to %s. That object replaces the "
                    "request's own reasoning.", effort, kwargs["extra_body"].get("reasoning"), target, model, lost)
            else:
                verbose_proxy_logger.warning(
                    "CetiRun guard: moved extra_body.reasoning_effort %s into %s of a request %s %s, as the Responses "
                    "API refuses a reasoning_effort of its own.", effort,
                    "reasoning_effort, which LiteLLM sends as the reasoning object," if field == "reasoning_effort"
                    else field, target, model)
        # LiteLLM lays a reasoning object of extra_body over the request after it resolved the call's own reasoning, so
        # an effort of default there would reach the provider as a level.
        for name in strip_overlaid_default(kwargs, deployment) if isinstance(route, tuple) else ():
            verbose_proxy_logger.warning(
                "CetiRun guard: removed %s default from a request %s %s, which declares its reasoning levels: LiteLLM "
                "sends a call no effort for default there, and the model reasons at its own default.", name, target,
                model)
        # LiteLLM removes a field that additional_drop_params name by a path
        # only after its check of a Chat Completions call, which refuses the
        # field's value first.
        if not (responses or messages):
            nested = drop_nested_reasoning_fields(kwargs)
            if nested:
                verbose_proxy_logger.warning(
                    "CetiRun guard: removed %s from a request %s %s before LiteLLM's check of the call, as its "
                    "additional_drop_params ask: LiteLLM removes them only after that check.", ", ".join(nested),
                    target, model)
        # First the effort: one that the deployment does not take becomes one
        # that it takes, also before the rule below judges a deployment that
        # declares its levels by what it declares. An effort of none that
        # becomes a level makes the model reason, and the sampling parameters
        # it then refuses go too.
        changes, efforts = send_taken_effort(kwargs, deployment, responses)
        log_effort_changes(changes, efforts, f"a request {target} {model}")
        # A model that does not reason refuses every reasoning parameter, so a
        # router's tier without reasoning answers too. On the Responses API,
        # that is also the reasoning object that extra_body lays over the
        # request, past LiteLLM's mapper.
        dropped = strip_refused_reasoning(kwargs, deployment, responses)
        if isinstance(route, tuple):
            dropped = [*dropped, *strip_refused_overlay(kwargs, deployment)]
        if dropped:
            verbose_proxy_logger.warning(
                "CetiRun guard: removed %s from a request %s %s, which does not reason.",
                ", ".join(dropped), target, model)
        if messages:
            return kwargs
        asked_logprobs = None if responses else chat_parameter(kwargs, "logprobs")
        removed = strip_sampling(kwargs, deployment, responses)
        if removed:
            verbose_proxy_logger.warning(
                "CetiRun guard: removed %s from a request %s %s, which LiteLLM refuses while the model reasons.",
                ", ".join(removed), target, model)
        overlaid = strip_extra_body_sampling(kwargs, deployment, responses)
        if overlaid:
            verbose_proxy_logger.warning(
                "CetiRun guard: removed %s from a request %s %s, which the model refuses beside the reasoning that it "
                "gets: LiteLLM sends extra_body over the request without its check.", ", ".join(overlaid), target,
                model)
        unpaired = [] if responses else strip_unpaired_top_logprobs(kwargs, asked_logprobs)
        if unpaired:
            verbose_proxy_logger.warning(
                "CetiRun guard: removed %s from a request %s %s, as the provider refuses top_logprobs without the "
                "logprobs that the guard removed.", ", ".join(unpaired), target, model)
        return kwargs

    async def async_filter_listed_models(self, user_api_key_dict, model_names):
        """Keep a key the operator issued from listing what is not a model it can talk to.

        LiteLLM lists an access group of the key that has no deployment, such as an Agent's GitHub
        Copilot group before its owner signs in, as if it were a model (a Team's router, registered under
        its group's name, is a model and stays), and lists a decision or
        embedding model the key may reach because a router classifies with it. The CetiRun operator
        leaves both out of the Agent's configuration; the listing does the same, and a lookup of
        either by name answers 404. Every other caller sees LiteLLM's listing.
        """
        held = operator_groups(user_api_key_dict)
        if held is None:
            return model_names
        router = live_router()
        return [name for name in model_names
                if not (isinstance(name, str)
                        and ((name in held and not has_deployment(name, router)) or not conversation_model(name, router)))]

    async def async_post_call_failure_hook(self, request_data, original_exception, user_api_key_dict,
                                           traceback_str=None):
        # Logged here rather than where it is raised: a router also asks the
        # filter whether its choice can be served, so a refused request passes
        # through the filter more than once, and through this hook once.
        if isinstance(original_exception, ModelRefused):
            verbose_proxy_logger.warning(
                "CetiRun guard: refused the model %s to the key %s, which holds none of the model's access groups",
                original_exception.refused_model, getattr(user_api_key_dict, "key_alias", None))
        if isinstance(original_exception, DecisionModelRefused):
            verbose_proxy_logger.warning(
                "CetiRun guard: refused a %s request for the decision model %s from the key %s; a decision model "
                "answers only the Decisions API",
                original_exception.refused_call_type, original_exception.refused_model,
                getattr(user_api_key_dict, "key_alias", None))
        message = budget_refusal(original_exception, user_api_key_dict)
        if message is not None:
            replace_message(original_exception, message)
        remove_cooldown_list(original_exception)
        model = request_data.get("model") if isinstance(request_data, dict) else None
        answered = getattr(original_exception, "status_code", None)
        refusal = provider_credentials_refusal(original_exception, request_data, user_api_key_dict)
        if refusal is not None:
            verbose_proxy_logger.warning(
                "CetiRun guard: the provider %s refused the Gateway's credentials for the model %s (%s); answered %d "
                "instead of %s to the key %s", getattr(original_exception, "llm_provider", None), model,
                str(getattr(original_exception, "message", None) or original_exception)[:500], refusal.status_code,
                answered, getattr(user_api_key_dict, "key_alias", None))
        else:
            providers = await credentials_cooldown(original_exception, live_router())
            if providers is None:
                return None
            model = model or getattr(original_exception, "model", None)
            refusal = credentials_refusal_answer(providers, model, user_api_key_dict)
            verbose_proxy_logger.warning(
                "CetiRun guard: the model %s is in cooldown after its providers (%s) refused the Gateway's "
                "credentials; answered %d instead of %s to the key %s", model, ", ".join(sorted(set(providers))),
                refusal.status_code, answered, getattr(user_api_key_dict, "key_alias", None))
        # LiteLLM answers with an HTTPException that a failure hook returns, in place of the error. Its
        # Anthropic Messages route answers from the error itself, so the error carries the answer too,
        # without a type of its own: the type would be the one of the provider's 401 or of the cooldown.
        replace_message(original_exception, refusal.detail)
        for name, value in (("status_code", refusal.status_code), ("type", None)):
            try:
                setattr(original_exception, name, value)
            except (AttributeError, TypeError):
                pass
        return refusal


handler = Guard()
# The entrypoint imports this module before the proxy loads its configuration,
# so LiteLLM writes the Gateway's form of the mark from the first request, the
# proxy imports the replaced listing function, and litellm_settings in the
# configuration can still turn the router's details in errors on again. The
# image build checks that each replacement took, and calls each one the way
# LiteLLM calls the function it replaces (exercise_patches).
PATCHED = {
    "mark_form": install_mark_form(),
    "failover_past_affinity": install_failover_past_affinity(),
    "router_alias_listing": install_router_alias_listing(),
    "savings_provider_lookup": install_savings_provider_lookup(),
    "kept_upstream_limits": install_kept_upstream_limits(),
    "websocket_turns": install_websocket_turns(),
    "unshared_effort_levels": install_unshared_effort_levels(),
}
hide_router_details()
