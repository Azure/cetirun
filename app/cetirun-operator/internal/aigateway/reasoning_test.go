// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package aigateway

import (
	"context"
	"encoding/json"
	"maps"
	"reflect"
	"slices"
	"testing"
)

// The levels a deployment takes follow LiteLLM's rule
// (resolve_supported_reasoning_efforts), from the fields /model/info shows.
// The rows are LiteLLM 1.110.1's.
func TestDeploymentEffortsFollowLiteLLM(t *testing.T) {
	for _, test := range []struct {
		name   string
		fields string
		want   []string
	}{
		{"does not reason", `{"supports_reasoning":false,"supports_low_reasoning_effort":true}`, nil},
		{"reasoning unknown", `{"supports_reasoning":null,"supports_xhigh_reasoning_effort":true}`, nil},
		{"no field", `{}`, nil},
		// No mark at all: LiteLLM does not know the levels.
		{"no marks", `{"key":"claude-haiku-4-5","litellm_provider":"anthropic","supports_reasoning":true,
			"supports_none_reasoning_effort":null,"supports_low_reasoning_effort":null,"reasoning_effort_levels":null}`, nil},
		// LiteLLM's rules for the GPT-5 and GPT-6 series leave max to the
		// Responses API; the Agents use Chat Completions, which refuses it.
		{"gpt-6-sol", `{"key":"gpt-6-sol","litellm_provider":"openai","supports_reasoning":true,
			"supports_none_reasoning_effort":true,"supports_minimal_reasoning_effort":false,"supports_low_reasoning_effort":null,
			"supports_xhigh_reasoning_effort":true,"supports_max_reasoning_effort":true}`,
			[]string{"none", "low", "medium", "high", "xhigh"}},
		{"azure gpt-6-sol", `{"key":"azure/gpt-6-sol","litellm_provider":"azure","supports_reasoning":true,
			"supports_none_reasoning_effort":true,"supports_minimal_reasoning_effort":false,
			"supports_xhigh_reasoning_effort":true,"supports_max_reasoning_effort":true}`,
			[]string{"none", "low", "medium", "high", "xhigh"}},
		{"foundry gpt-6-sol", `{"key":"azure_ai/gpt-6-sol","litellm_provider":"azure_ai","supports_reasoning":true,
			"supports_xhigh_reasoning_effort":true,"supports_max_reasoning_effort":true}`,
			[]string{"none", "minimal", "low", "medium", "high", "xhigh"}},
		{"another proxy's gpt-6-sol", `{"key":"litellm_proxy/gpt-6-sol","litellm_provider":"litellm_proxy",
			"supports_reasoning":true,"supports_xhigh_reasoning_effort":true,"supports_max_reasoning_effort":true}`,
			[]string{"none", "minimal", "low", "medium", "high", "xhigh", "max"}},
		{"foundry claude", `{"key":"azure_ai/claude-opus-5","litellm_provider":"azure_ai","supports_reasoning":true,
			"supports_xhigh_reasoning_effort":true,"supports_max_reasoning_effort":true}`,
			[]string{"none", "minimal", "low", "medium", "high", "xhigh", "max"}},
		{"declared max", `{"key":"gpt-6-sol","litellm_provider":"openai","supports_reasoning":true,
			"supports_max_reasoning_effort":true,"reasoning_effort_levels":["low","max"]}`, []string{"low", "max"}},
		{"gpt-5.4", `{"key":"gpt-5.4","litellm_provider":"openai","supports_reasoning":true,
			"supports_none_reasoning_effort":true,"supports_minimal_reasoning_effort":false,
			"supports_xhigh_reasoning_effort":true,"supports_max_reasoning_effort":null}`,
			[]string{"none", "low", "medium", "high", "xhigh"}},
		{"gpt-6-astra", `{"key":"gpt-6-astra","litellm_provider":"openai","supports_reasoning":true,
			"supports_none_reasoning_effort":false,"supports_minimal_reasoning_effort":false,
			"supports_xhigh_reasoning_effort":true,"supports_max_reasoning_effort":true}`,
			[]string{"low", "medium", "high", "xhigh"}},
		{"claude", `{"key":"claude-sonnet-5","litellm_provider":"anthropic","supports_reasoning":true,
			"supports_low_reasoning_effort":true,"supports_xhigh_reasoning_effort":true,"supports_max_reasoning_effort":true}`,
			[]string{"none", "minimal", "low", "medium", "high", "xhigh", "max"}},
		// Azure's chat configuration for the GPT-5 and GPT-6 series refuses
		// none without an explicit true.
		{"azure gpt-5.4-nano", `{"key":"azure/gpt-5.4-nano","litellm_provider":"azure","supports_reasoning":true,
			"supports_none_reasoning_effort":true,"supports_xhigh_reasoning_effort":true}`,
			[]string{"none", "minimal", "low", "medium", "high", "xhigh"}},
		{"azure gpt-5 without none", `{"key":"azure/gpt-5.4-mini","litellm_provider":"azure","supports_reasoning":true,
			"supports_minimal_reasoning_effort":true}`, []string{"minimal", "low", "medium", "high"}},
		{"azure gpt5_series", `{"key":"azure/gpt5_series/my-deployment","litellm_provider":"azure","supports_reasoning":true,
			"supports_low_reasoning_effort":true}`, []string{"minimal", "low", "medium", "high"}},
		{"azure gpt-5-chat", `{"key":"azure/gpt-5-chat","litellm_provider":"azure","supports_reasoning":true,
			"supports_low_reasoning_effort":true}`, []string{"none", "minimal", "low", "medium", "high"}},
		{"azure o-series", `{"key":"azure/o3","litellm_provider":"azure","supports_reasoning":true,
			"supports_minimal_reasoning_effort":false}`, []string{"none", "low", "medium", "high"}},
		// A deployment's own list wins whole, in LiteLLM's order, without
		// unknown levels.
		{"declared", `{"key":"kimi-k3","litellm_provider":"openai","supports_reasoning":true,
			"supports_none_reasoning_effort":true,"reasoning_effort_levels":["max","low","ultra",7,"high"]}`,
			[]string{"low", "high", "max"}},
		{"declared empty", `{"supports_reasoning":true,"supports_low_reasoning_effort":true,"reasoning_effort_levels":[]}`,
			[]string{}},
	} {
		var fields map[string]any
		if err := json.Unmarshal([]byte(test.fields), &fields); err != nil {
			t.Fatalf("%s: %v", test.name, err)
		}
		if got := deploymentEfforts(fields); !reflect.DeepEqual(got, test.want) {
			t.Errorf("%s: %#v, want %#v", test.name, got, test.want)
		}
	}
}

func TestGPTReasoningSeriesFollowsLiteLLM(t *testing.T) {
	for model, want := range map[string]bool{
		"gpt-5.4": true, "gpt-6-sol": true, "azure/gpt-5.4-nano": true, "gpt-5.3-codex": true, "openai/gpt-6.1-sol": true,
		"gpt-5-chat": false, "azure/gpt-5-chat-latest": false, "gpt-4.1": false, "o3": false, "claude-opus-5.5": false,
		"gpt5_series": false, "": false,
	} {
		if got := GPTReasoningSeries(model); got != want {
			t.Errorf("GPTReasoningSeries(%q) = %v, want %v", model, got, want)
		}
	}
}

// LiteLLM's github_copilot provider in an Agent's Copilot proxy applies the
// chat gate of the GPT-5 and GPT-6 series by the price table's entry of the
// model's own name: xhigh only marked true, none, minimal and low unless
// marked false; max passes, and other models pass every level.
func TestCopilotProxyRefusesByTheGPTGate(t *testing.T) {
	table := PriceTable{Efforts: map[string]map[string]bool{
		"gpt-6-sol":   {"none": true, "minimal": false, "xhigh": true, "max": true},
		"gpt-6-astra": {"none": false, "minimal": false, "xhigh": true},
		"gpt-5.4":     {"none": true, "minimal": false},
		"claude-x":    {"low": false},
	}}
	for _, test := range []struct {
		model   string
		refused []string
	}{
		{"gpt-6-sol", []string{"minimal"}},
		{"gpt-6-astra", []string{"none", "minimal"}},
		// No mark of xhigh: refused.
		{"gpt-5.4", []string{"minimal", "xhigh"}},
		// A model of the series the table does not know.
		{"gpt-5.9-unknown", []string{"xhigh"}},
		{"gpt-5-chat", nil},
		{"claude-x", nil},
		{"gemini-3.8-flash", nil},
	} {
		var refused []string
		for _, level := range EffortLevels {
			if table.CopilotProxyRefuses(test.model, level) {
				refused = append(refused, level)
			}
		}
		if !slices.Equal(refused, test.refused) {
			t.Errorf("%s: refused %v, want %v", test.model, refused, test.refused)
		}
	}
}

func TestIntersectEfforts(t *testing.T) {
	for _, test := range []struct {
		a, b, want []string
	}{
		{[]string{"none", "low", "medium", "high"}, []string{"high", "low", "max"}, []string{"low", "high"}},
		{[]string{"low"}, []string{"max"}, []string{}},
		{[]string{}, []string{"low"}, []string{}},
		{nil, []string{"low"}, nil},
		{[]string{"low"}, nil, nil},
		{nil, nil, nil},
	} {
		if got := IntersectEfforts(test.a, test.b); !reflect.DeepEqual(got, test.want) {
			t.Errorf("IntersectEfforts(%#v, %#v) = %#v, want %#v", test.a, test.b, got, test.want)
		}
	}
}

// ListModels reads each deployment's levels from its model info, for a model
// that reasons only.
func TestListModelsReadsTheLevelsADeploymentTakes(t *testing.T) {
	client, _ := testServer(t, func(recordedRequest) (int, string) {
		return 200, `{"data":[
			{"model_name":"sol","litellm_params":{"model":"openai/gpt-6-sol"},"model_info":{"id":"a","key":"gpt-6-sol",
				"litellm_provider":"openai","supports_reasoning":true,"supports_none_reasoning_effort":true,
				"supports_minimal_reasoning_effort":false,"supports_xhigh_reasoning_effort":true,"supports_max_reasoning_effort":true}},
			{"model_name":"unmarked","litellm_params":{"model":"anthropic/claude-haiku-4-5"},"model_info":{"id":"b",
				"supports_reasoning":true}},
			{"model_name":"plain","litellm_params":{"model":"openai/gpt-4o"},"model_info":{"id":"c","supports_reasoning":null,
				"supports_low_reasoning_effort":true}},
			{"model_name":"no-info","litellm_params":{"model":"azure/y"}}
		]}`
	})
	deployments, err := client.ListModels(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	want := map[string][]string{"sol": {"none", "low", "medium", "high", "xhigh"}, "unmarked": nil, "plain": nil, "no-info": nil}
	if len(deployments) != len(want) {
		t.Fatalf("got %d deployments", len(deployments))
	}
	for _, deployment := range deployments {
		if !reflect.DeepEqual(deployment.ReasoningEfforts, want[deployment.ModelName]) {
			t.Errorf("%s: ReasoningEfforts = %#v, want %#v", deployment.ModelName, deployment.ReasoningEfforts, want[deployment.ModelName])
		}
	}
}

// The price table reports each entry's marks of single levels, true or
// false; a missing, null or odd mark is left out.
func TestPriceTableReadsTheMarksOfReasoningEfforts(t *testing.T) {
	client, _ := testServer(t, func(recordedRequest) (int, string) {
		return 200, `{
			"sample_spec":{"supports_none_reasoning_effort":"true or false"},
			"gpt-6-sol":{"input_cost_per_token":0.000001,"supports_none_reasoning_effort":true,
				"supports_minimal_reasoning_effort":false,"supports_low_reasoning_effort":null,
				"supports_xhigh_reasoning_effort":true,"supports_max_reasoning_effort":true},
			"gpt-5.4":{"input_cost_per_token":0.000001,"supports_xhigh_reasoning_effort":false},
			"claude-opus-5-5":{"input_cost_per_token":0.000005,"supports_medium_reasoning_effort":true},
			"gpt-4.1":{"input_cost_per_token":0.000002}
		}`
	})
	table, err := client.PriceTable(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]map[string]bool{
		"gpt-6-sol": {"none": true, "minimal": false, "xhigh": true, "max": true},
		"gpt-5.4":   {"xhigh": false},
	}
	if !maps.EqualFunc(table.Efforts, want, func(a, b map[string]bool) bool { return maps.Equal(a, b) }) {
		t.Fatalf("efforts %v", table.Efforts)
	}
}

// A route of an Agent's Copilot model carries the levels GitHub takes for
// it, as the sign-in read them, for the Gateway's guard; without them the
// route carries none.
func TestAddModelCarriesTheLevelsGitHubTakes(t *testing.T) {
	client, requests := testServer(t, func(recordedRequest) (int, string) { return 200, `{}` })
	levels := []string{"low", "medium", "high"}
	empty := []string{}
	for _, efforts := range []*[]string{&levels, &empty, nil} {
		if err := client.AddModel(context.Background(), ModelRequest{ID: "cetirun-copilot-x", ModelName: "m",
			Model: "litellm_proxy/m", APIBase: "http://proxy", ReasoningEfforts: efforts}); err != nil {
			t.Fatal(err)
		}
	}
	for i, want := range []any{[]any{"low", "medium", "high"}, []any{}, nil} {
		info, _ := (*requests)[i].body["model_info"].(map[string]any)
		got, set := info["cetirun_reasoning_efforts"]
		if (want == nil) == set || (want != nil && !reflect.DeepEqual(got, want)) {
			t.Errorf("request %d: cetirun_reasoning_efforts = %#v (set %v), want %#v", i, got, set, want)
		}
	}
}
