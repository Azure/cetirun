// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package aigateway

import (
	"slices"
	"strings"
)

// EffortLevels are the reasoning efforts LiteLLM knows, in its order
// (REASONING_EFFORT): none, which stops a model from reasoning, then the
// levels by strength, the weakest first.
var EffortLevels = []string{"none", "minimal", "low", "medium", "high", "xhigh", "max"}

// effortFlags are the reasoning efforts the price table marks one by one
// (supports_<level>_reasoning_effort). LiteLLM takes medium and high from every
// model that reasons.
var effortFlags = []string{"none", "minimal", "low", "xhigh", "max"}

// seriesProviders are the providers whose Chat Completions configuration
// applies LiteLLM's rules for the GPT-5 and GPT-6 series to such a model.
var seriesProviders = []string{"openai", "azure", "azure_ai"}

// deploymentEfforts is LiteLLM's answer to which reasoning efforts a
// deployment whose model reasons takes (resolve_supported_reasoning_efforts,
// which its /model_group/info shows), from the fields of the deployment's
// /model/info: the levels its model_info lists (reasoning_effort_levels);
// else minimal and low unless marked false, medium and high, xhigh and max
// only marked true, and none unless marked false, or, on Azure for the GPT-5
// and GPT-6 series, only marked true. Nil for a deployment whose model does
// not reason (supports_reasoning is not true), and when the deployment marks
// no level, as LiteLLM does not know its levels then. LiteLLM also takes a
// mark that a prefixed entry leaves out from the entry's unprefixed twin, such
// as gpt-5-mini for azure/gpt-5-mini. /model/info does not show those marks,
// so for such an entry the levels here can differ from LiteLLM's; the Gateway
// still sends the deployment a level it takes. For a model of the GPT-5 or
// GPT-6 series on OpenAI, Azure or Azure AI Foundry, max is left out unless
// the deployment lists it: LiteLLM's rules for the series leave max to the
// route (ROUTE_SPECIFIC_REASONING_EFFORTS), its Responses API takes it, and
// Chat Completions, which the Agents use, refuses it. The Gateway sends such a
// model xhigh in its place there.
func deploymentEfforts(fields map[string]any) []string {
	if fields["supports_reasoning"] != true {
		return nil
	}
	if declared, ok := fields["reasoning_effort_levels"].([]any); ok {
		levels := []string{}
		for _, level := range EffortLevels {
			if slices.ContainsFunc(declared, func(item any) bool { return item == level }) {
				levels = append(levels, level)
			}
		}
		return levels
	}
	flags := map[string]bool{}
	for _, level := range effortFlags {
		if flag, ok := fields["supports_"+level+"_reasoning_effort"].(bool); ok {
			flags[level] = flag
		}
	}
	if len(flags) == 0 {
		return nil
	}
	taken := map[string]bool{"medium": true, "high": true}
	for _, level := range []string{"minimal", "low"} {
		if flag, set := flags[level]; !set || flag {
			taken[level] = true
		}
	}
	for _, level := range []string{"xhigh", "max"} {
		taken[level] = flags[level]
	}
	key, _ := fields["key"].(string)
	provider, _ := fields["litellm_provider"].(string)
	none, set := flags["none"]
	if provider == "azure" && (GPTReasoningSeries(key) || strings.Contains(key, "gpt5_series")) {
		taken["none"] = set && none
	} else {
		taken["none"] = !set || none
	}
	if slices.Contains(seriesProviders, provider) && GPTReasoningSeries(key) {
		taken["max"] = false
	}
	levels := []string{}
	for _, level := range EffortLevels {
		if taken[level] {
			levels = append(levels, level)
		}
	}
	return levels
}

// GPTReasoningSeries reports whether LiteLLM applies its rules for the GPT-5
// and GPT-6 series to the model name: it names either, and is not a gpt-5-chat
// model.
func GPTReasoningSeries(model string) bool {
	last := model[strings.LastIndex(model, "/")+1:]
	return (strings.Contains(model, "gpt-5") || strings.Contains(model, "gpt-6")) && !strings.Contains(last, "gpt-5-chat")
}

// CopilotProxyRefuses reports whether LiteLLM in an Agent's GitHub Copilot
// proxy refuses the reasoning effort for the Copilot model, whatever GitHub
// takes: its github_copilot provider applies LiteLLM's rule of the GPT-5 and
// GPT-6 series on Chat Completions to a model of the series
// (refuses_reasoning_effort_level), by the price table's entry of the model's
// own name. It refuses xhigh unless the entry marks it true, and none, minimal
// and low when the entry marks them false; it passes max on for the provider to
// judge. It passes every level on for the other models.
func (t PriceTable) CopilotProxyRefuses(model, level string) bool {
	if !GPTReasoningSeries(model) {
		return false
	}
	flag, set := t.Efforts[model][level]
	switch level {
	case "xhigh":
		return !(set && flag)
	case "none", "minimal", "low":
		return set && !flag
	}
	return false
}

// IntersectEfforts are the reasoning efforts that both lists take, in
// LiteLLM's order; nil when either is not known. LiteLLM's intersection for a
// model group leaves out a deployment whose levels it does not know; here such
// a deployment leaves the levels of every name it is behind unknown, and the
// Agent offers its usual levels for the name, as before CetiRun read them.
func IntersectEfforts(a, b []string) []string {
	if a == nil || b == nil {
		return nil
	}
	levels := []string{}
	for _, level := range EffortLevels {
		if slices.Contains(a, level) && slices.Contains(b, level) {
			levels = append(levels, level)
		}
	}
	return levels
}
