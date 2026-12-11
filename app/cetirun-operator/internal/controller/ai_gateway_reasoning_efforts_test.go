// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/aigateway"
)

// effortsDeployment is one deployment of a shared model that reasons and
// takes the levels, nil when LiteLLM does not know them.
func effortsDeployment(name string, entry int, levels []string) aigateway.Deployment {
	deployment := reasoningDeployment(name, entry, true)
	deployment.ReasoningEfforts = levels
	return deployment
}

// entryEfforts reports, by ID, the levels the Agent is configured with for
// each of its models that reason, where they are known.
func entryEfforts(t *testing.T, r *AgentReconciler, agent *api.Agent) map[string][]string {
	t.Helper()
	entries, _, _ := r.aiGatewayModelEntries(agent)
	efforts := map[string][]string{}
	for _, entry := range entries {
		if entry.ReasoningEfforts != nil {
			efforts[entry.ID] = entry.ReasoningEfforts
		}
	}
	return efforts
}

// The operator's levels are LiteLLM's and the API's, in one order.
func TestReasoningEffortLevelsAgree(t *testing.T) {
	if !slices.Equal(aigateway.EffortLevels, api.ReasoningEffortLevels) {
		t.Fatalf("%v != %v", aigateway.EffortLevels, api.ReasoningEffortLevels)
	}
}

// A name takes the levels that every deployment behind it takes, and a router
// those that every model it sends requests to answer takes. Levels that one
// deployment does not tell leave the name's unknown, and a name whose
// deployments take no level in common offers no effort. The published
// catalog carries the levels, and a catalog seeded from it keeps them.
func TestAIGatewayCatalogKeepsTheLevelsEveryDeploymentTakes(t *testing.T) {
	sol := []string{"none", "low", "medium", "high", "xhigh", "max"}
	terra := []string{"none", "low", "medium", "high", "xhigh"}
	astra := []string{"low", "medium", "high", "xhigh", "max"}
	classifier := aigateway.RouterModel{Use: aigateway.RouterClassifier, Name: "plain"}
	listing := []aigateway.Deployment{
		effortsDeployment("sol", 1, sol), effortsDeployment("sol", 2, terra),
		effortsDeployment("astra", 1, astra),
		effortsDeployment("untold", 1, []string{"low"}), effortsDeployment("untold", 2, nil),
		effortsDeployment("apart", 1, []string{"none"}), effortsDeployment("apart", 2, []string{"max"}),
		effortsDeployment("only-none", 1, []string{"none"}),
		effortsDeployment("only-max", 1, []string{"max"}),
		reasoningDeployment("plain", 1, false),
		gatewayRouter("auto", tierModel("SIMPLE", "sol"), tierModel("COMPLEX", "astra"), classifier),
		gatewayRouter("auto-untold", tierModel("SIMPLE", "sol"), tierModel("MEDIUM", "untold")),
		gatewayRouter("auto-apart", tierModel("SIMPLE", "only-none"), tierModel("MEDIUM", "only-max")),
		gatewayRouter("auto-plain", tierModel("SIMPLE", "sol"), tierModel("MEDIUM", "plain")),
	}
	want := map[string]struct {
		reasoning bool
		levels    []string
	}{
		"sol": {true, terra}, "astra": {true, astra}, "untold": {true, nil}, "apart": {false, nil},
		"only-none": {true, []string{"none"}}, "only-max": {true, []string{"max"}}, "plain": {false, nil},
		"auto": {true, []string{"low", "medium", "high", "xhigh"}}, "auto-untold": {true, nil},
		"auto-apart": {false, nil}, "auto-plain": {false, nil},
	}
	for _, order := range []string{"listed", "reversed"} {
		ordered := slices.Clone(listing)
		if order == "reversed" {
			slices.Reverse(ordered)
		}
		var catalog aiGatewayCatalog
		catalog.update(ordered, false, time.Now())
		shared, _ := catalog.shared()
		check := func(source string, models []aiGatewayCatalogModel) {
			t.Helper()
			if len(models) != len(want) {
				t.Fatalf("%s %s: %+v", order, source, models)
			}
			for _, model := range models {
				if w := want[model.Name]; model.Reasoning != w.reasoning || !reflect.DeepEqual(model.ReasoningEfforts, w.levels) {
					t.Errorf("%s %s: %s = %v %#v, want %v %#v", order, source, model.Name, model.Reasoning, model.ReasoningEfforts,
						w.reasoning, w.levels)
				}
			}
		}
		check("listing", shared)
		// Tiers that all reason but share no level do not make a router
		// that mixes models that reason and models that do not.
		if mixed := catalog.reasoningMixedRouters(); !slices.Equal(mixed, []string{"auto-plain"}) {
			t.Errorf("%s: mixed routers = %v", order, mixed)
		}
		var seeded aiGatewayCatalog
		seeded.seed(catalog.sharedRouters().describe(shared), nil)
		seededShared, _ := seeded.shared()
		check("seed", seededShared)
	}
}

// Levels that change change the catalog, which reconfigures the Agents; the
// same levels do not.
func TestAIGatewayCatalogSeesTheLevelsChange(t *testing.T) {
	var catalog aiGatewayCatalog
	listing := func(levels []string) []aigateway.Deployment {
		return []aigateway.Deployment{effortsDeployment("thinks", 1, levels)}
	}
	catalog.update(listing([]string{"low", "medium", "high"}), false, time.Now())
	for _, levels := range [][]string{{"low", "medium", "high"}} {
		if catalog.changedBy(listing(levels), false) {
			t.Fatalf("%v: the same levels change nothing", levels)
		}
	}
	for _, levels := range [][]string{{"low", "medium", "high", "xhigh"}, nil} {
		if !catalog.changedBy(listing(levels), false) {
			t.Fatalf("%#v: other levels must change the catalog", levels)
		}
	}
}

// The levels an Agent can set for its Copilot route are those GitHub takes for
// the model, as the sign-in read them, without those that LiteLLM in the
// Agent's Copilot proxy refuses: its gate of the GPT-5 and GPT-6 series. A
// model GitHub takes no level for does not reason; without the levels, the
// earlier rule decides, with no levels.
func TestCopilotRouteReasoningFollowsTheLevelsGitHubTakes(t *testing.T) {
	levels := func(values ...string) *[]string { return &values }
	table := aigateway.PriceTable{
		Reasoning: map[string]bool{"claude-sonnet-4-5": true, "gpt-5.5": true, "gemini-3.8-flash": true},
		Efforts: map[string]map[string]bool{
			"gpt-5.5":   {"none": true, "minimal": false, "xhigh": true},
			"gpt-5.4":   {"none": true, "minimal": false},
			"gpt-6-sol": {"none": true, "minimal": false, "xhigh": true, "max": true},
		},
	}
	for _, test := range []struct {
		model     api.CopilotModel
		base      string
		reasoning bool
		levels    []string
	}{
		{api.CopilotModel{ID: "claude-sonnet-4.5", ReasoningEfforts: levels("low", "medium", "high", "xhigh", "max")},
			"claude-sonnet-4-5", true, []string{"low", "medium", "high", "xhigh", "max"}},
		// The proxy refused Gemini's effort before, which it now passes on.
		{api.CopilotModel{ID: "gemini-3.8-flash", ReasoningEfforts: levels("low", "medium", "high")},
			"gemini-3.8-flash", true, []string{"low", "medium", "high"}},
		{api.CopilotModel{ID: "grok-4.7", ReasoningEfforts: levels("low", "medium", "high", "xhigh")},
			"github_copilot/grok-4.7", true, []string{"low", "medium", "high", "xhigh"}},
		{api.CopilotModel{ID: "claude-haiku-4.5", ReasoningEfforts: levels()}, "claude-haiku-4-5", false, nil},
		{api.CopilotModel{ID: "gpt-5.5", ReasoningEfforts: levels("none", "minimal", "low", "medium", "high", "xhigh")},
			"gpt-5.5", true, []string{"none", "low", "medium", "high", "xhigh"}},
		// The table does not mark xhigh true for GPT-5.4.
		{api.CopilotModel{ID: "gpt-5.4", ReasoningEfforts: levels("low", "medium", "high", "xhigh")},
			"gpt-5.4", true, []string{"low", "medium", "high"}},
		// Every level GitHub takes is one the proxy refuses.
		{api.CopilotModel{ID: "gpt-5.4", ReasoningEfforts: levels("minimal", "xhigh")}, "gpt-5.4", false, nil},
		// A sign-in that did not read the levels.
		{api.CopilotModel{ID: "claude-sonnet-4.5"}, "claude-sonnet-4-5", true, nil},
		{api.CopilotModel{ID: "gemini-3.8-flash"}, "gemini-3.8-flash", false, nil},
	} {
		reasoning, got := copilotRouteReasoning(test.model, test.base, table)
		if reasoning != test.reasoning || !reflect.DeepEqual(got, test.levels) {
			t.Errorf("%s %v: %v %#v, want %v %#v", test.model.ID, test.model.ReasoningEfforts, reasoning, got,
				test.reasoning, test.levels)
		}
	}
}

// The operator reads the levels from the Portal's model list as known levels
// in their order, and keeps a list that names none apart from a missing one.
func TestParseCopilotModelsReadsTheLevels(t *testing.T) {
	models, err := parseCopilotModels(`[{"id":"a","reasoningEfforts":["max","ultra","low","low"]},{"id":"b","reasoningEfforts":[]},{"id":"c"}]`)
	if err != nil {
		t.Fatal(err)
	}
	if len(models) != 3 || models[0].ReasoningEfforts == nil || !slices.Equal(*models[0].ReasoningEfforts, []string{"low", "max"}) ||
		models[1].ReasoningEfforts == nil || len(*models[1].ReasoningEfforts) != 0 || models[2].ReasoningEfforts != nil {
		t.Fatalf("%+v", models)
	}
}

// A sign-in that read the levels GitHub takes registers each route with them,
// for the Gateway's guard, and records the levels the Agent can set; the
// Agent is configured with them. The same sign-in again changes nothing; one
// without the levels registers the routes as before CetiRun read them.
func TestCopilotRoutesCarryTheLevelsGitHubTakes(t *testing.T) {
	agent := aiGatewayTestAgent(testAIGatewayTeam)
	r, kube, gateway := aiGatewayTestReconciler(t, agent, aiGatewayNamespace(), readyProxy(1))
	gateway.priced["gemini-3.8-flash"], gateway.priced["claude-haiku-4-5"] = true, true
	gateway.reasoning = map[string]bool{"claude-sonnet-4-5": true, "gemini-3.8-flash": true, "claude-haiku-4-5": true}
	gateway.efforts = map[string]map[string]bool{"gpt-5.5": {"none": true, "minimal": false}}
	ctx := context.Background()
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	signIn(t, kube, agent, `[{"id":"claude-sonnet-4.5","reasoningEfforts":["low","medium","high","xhigh","max"]},
		{"id":"gemini-3.8-flash","reasoningEfforts":["low","medium","high"]},{"id":"claude-haiku-4.5","reasoningEfforts":[]},
		{"id":"gpt-5.5","reasoningEfforts":["none","minimal","low","medium","high","xhigh"]}]`)
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	registered := routesByModel(gateway)
	for model, want := range map[string][]string{
		"claude-sonnet-4.5": {"low", "medium", "high", "xhigh", "max"}, "gemini-3.8-flash": {"low", "medium", "high"},
		"claude-haiku-4.5": {}, "gpt-5.5": {"none", "minimal", "low", "medium", "high", "xhigh"},
	} {
		if route, ok := registered[model]; !ok || route.ReasoningEfforts == nil || !slices.Equal(*route.ReasoningEfforts, want) {
			t.Errorf("%s: registered %+v, want the levels %v", model, route, want)
		}
	}
	routes := map[string]api.AIGatewayCopilotRoute{}
	for _, route := range agent.Status.AIGateway.Copilot.Routes {
		routes[route.Model] = route
	}
	want := map[string]api.AIGatewayCopilotRoute{
		"claude-sonnet-4.5": {Model: "claude-sonnet-4.5", Name: "claude-sonnet-4.5", Reasoning: true,
			ReasoningEfforts: []string{"low", "medium", "high", "xhigh", "max"}},
		"gemini-3.8-flash": {Model: "gemini-3.8-flash", Name: "gemini-3.8-flash", Reasoning: true,
			ReasoningEfforts: []string{"low", "medium", "high"}},
		"claude-haiku-4.5": {Model: "claude-haiku-4.5", Name: "claude-haiku-4.5"},
		// The proxy refuses minimal, and xhigh, which the table does not
		// mark true.
		"gpt-5.5": {Model: "gpt-5.5", Name: "gpt-5.5", Reasoning: true, ReasoningEfforts: []string{"none", "low", "medium", "high"}},
	}
	if !reflect.DeepEqual(routes, want) {
		t.Fatalf("routes = %+v", routes)
	}
	wantEntries := map[string][]string{
		"claude-sonnet-4.5": {"low", "medium", "high", "xhigh", "max"}, "gemini-3.8-flash": {"low", "medium", "high"},
		"gpt-5.5": {"none", "low", "medium", "high"},
	}
	if got := entryEfforts(t, r, agent); !reflect.DeepEqual(got, wantEntries) {
		t.Fatalf("entries = %v", got)
	}
	if reasoning := entryReasoning(t, r, agent); reasoning["claude-haiku-4.5"] || !reasoning["gemini-3.8-flash"] {
		t.Fatalf("entries reason: %v", reasoning)
	}
	revision := r.aiGatewayRevision(agent)
	if !strings.Contains(revision, "gemini-3.8-flash=gemini-3.8-flash:reasoning=low+medium+high") {
		t.Fatalf("revision %s", revision)
	}
	added := len(gateway.added)
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	if len(gateway.added) != added || r.aiGatewayRevision(agent) != revision {
		t.Fatal("the same sign-in must change nothing")
	}

	// A sign-in that did not read the levels: the routes are registered
	// again without them, and the earlier rule decides.
	signIn(t, kube, agent, `[{"id":"claude-sonnet-4.5"},{"id":"gemini-3.8-flash"}]`)
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	for model, route := range routesByModel(gateway) {
		if route.ReasoningEfforts != nil {
			t.Errorf("%s: registered with levels %v", model, *route.ReasoningEfforts)
		}
	}
	if got := entryEfforts(t, r, agent); len(got) != 0 {
		t.Fatalf("entries = %v", got)
	}
	if reasoning := entryReasoning(t, r, agent); !reasoning["claude-sonnet-4.5"] || reasoning["gemini-3.8-flash"] {
		t.Fatalf("entries reason: %v", reasoning)
	}
}

// A shared model that an Agent's Copilot route joins takes, for that Agent,
// the levels that both take, and a router configured in the Gateway with the
// model as a tier those its other models take too.
func TestJoinedModelOffersTheLevelsBothTake(t *testing.T) {
	agent := aiGatewayTestAgent(testAIGatewayTeam)
	r, kube, gateway := aiGatewayTestReconciler(t, agent, aiGatewayNamespace(), readyProxy(1))
	gateway.shared = append(gateway.shared, sharedDeployment("team-gpt-a", "team-gpt", func(d *aigateway.Deployment) {
		d.BaseModel, d.Reasoning = "openai/gpt-5.5", true
		d.ReasoningEfforts = []string{"none", "low", "medium", "high", "xhigh"}
	}), sharedDeployment("deep-a", "deep", func(d *aigateway.Deployment) {
		d.Reasoning, d.ReasoningEfforts = true, []string{"low", "medium", "high", "max"}
	}), gatewayRouter("auto-gpt", tierModel("SIMPLE", "team-gpt"), tierModel("COMPLEX", "deep")))
	gateway.efforts = map[string]map[string]bool{"gpt-5.5": {"xhigh": true}}
	allowTestPolicyModels(t, kube, "team-gpt", "deep", "auto-gpt")
	ctx := context.Background()
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	before := map[string][]string{
		"team-gpt": {"none", "low", "medium", "high", "xhigh"}, "deep": {"low", "medium", "high", "max"},
		"auto-gpt": {"low", "medium", "high"},
	}
	if got := entryEfforts(t, r, agent); !reflect.DeepEqual(got, before) {
		t.Fatalf("before sign-in: %v", got)
	}
	signIn(t, kube, agent, `[{"id":"gpt-5.5","reasoningEfforts":["low","medium","high","xhigh"]}]`)
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	after := map[string][]string{
		"team-gpt": {"low", "medium", "high", "xhigh"}, "deep": {"low", "medium", "high", "max"},
		"auto-gpt": {"low", "medium", "high"},
	}
	if got := entryEfforts(t, r, agent); !reflect.DeepEqual(got, after) {
		t.Fatalf("after sign-in: %v", got)
	}
	// The route takes no level the shared model takes: the joined name
	// offers no effort, nor the router.
	signIn(t, kube, agent, `[{"id":"gpt-5.5","reasoningEfforts":["max"]}]`)
	gateway.efforts["gpt-5.5"]["max"] = true
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	if reasoning := entryReasoning(t, r, agent); reasoning["team-gpt"] || reasoning["auto-gpt"] || !reasoning["deep"] {
		t.Fatalf("entries reason: %v", reasoning)
	}
	if got := entryEfforts(t, r, agent); !reflect.DeepEqual(got, map[string][]string{"deep": {"low", "medium", "high", "max"}}) {
		t.Fatalf("entries: %v", got)
	}
}

// The levels of the shared models are part of the configuration hash.
func TestAIGatewayRevisionFollowsTheLevels(t *testing.T) {
	agent := aiGatewayTestAgent(testAIGatewayTeam)
	r, _, gateway := aiGatewayTestReconciler(t, agent, aiGatewayNamespace())
	gateway.shared[0].Reasoning = true
	ctx := context.Background()
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	before := r.aiGatewayRevision(agent)
	if strings.Contains(before, "reasoning-efforts") {
		t.Fatalf("no level is known yet: %s", before)
	}
	gateway.shared[0].ReasoningEfforts = []string{"low", "medium", "high"}
	r.refreshAIGatewayCatalogWithin(ctx, gateway, 0)
	after := r.aiGatewayRevision(agent)
	if after == before || !strings.Contains(after, "|reasoning-efforts|"+testSharedModelOne+"=low+medium+high") {
		t.Fatalf("revision %s", after)
	}
	r.refreshAIGatewayCatalogWithin(ctx, gateway, 0)
	if r.aiGatewayRevision(agent) != after {
		t.Fatal("the same listing must keep the revision")
	}
}

// A router takes for an Agent only the levels that the Agent's Copilot route
// under the name of one of its models takes too. When only the router's models
// change, its levels for the Agent can change while those of the shared models
// and the routes stay: the configuration hash covers them (first review of
// #752), so OpenClaw gets the router's new levels.
func TestAIGatewayRevisionFollowsTheLevelsOfARouterForTheAgent(t *testing.T) {
	agent := aiGatewayTestAgent(testAIGatewayTeam)
	r, kube, gateway := aiGatewayTestReconciler(t, agent, aiGatewayNamespace(), readyProxy(1))
	gateway.shared = append(gateway.shared, sharedDeployment("team-gpt-a", "team-gpt", func(d *aigateway.Deployment) {
		d.BaseModel, d.Reasoning, d.ReasoningEfforts = "openai/gpt-5.5", true, []string{"low", "medium"}
	}), sharedDeployment("plain-a", "plain", func(d *aigateway.Deployment) {
		d.Reasoning, d.ReasoningEfforts = true, []string{"low", "medium"}
	}), gatewayRouter("auto-ab", tierModel("SIMPLE", "team-gpt")))
	gateway.efforts = map[string]map[string]bool{"gpt-5.5": {"xhigh": true}}
	allowTestPolicyModels(t, kube, "team-gpt", "plain", "auto-ab")
	ctx := context.Background()
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	signIn(t, kube, agent, `[{"id":"gpt-5.5","reasoningEfforts":["high"]}]`)
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	before := r.aiGatewayRevision(agent)
	if got := entryEfforts(t, r, agent); got["auto-ab"] != nil || !slices.Equal(got["plain"], []string{"low", "medium"}) {
		t.Fatalf("before: %v", got)
	}
	if !strings.Contains(before, "|gateway-router-reasoning-efforts|auto-ab=") {
		t.Fatalf("revision %s", before)
	}
	setRouter(t, gateway, "auto-ab", aigateway.Router{Models: []aigateway.RouterModel{tierModel("SIMPLE", "plain")}})
	r.refreshAIGatewayCatalogWithin(ctx, gateway, 0)
	after := r.aiGatewayRevision(agent)
	if after == before || strings.Contains(after, "gateway-router-reasoning-efforts") {
		t.Fatalf("revision %s, before %s", after, before)
	}
	if got := entryEfforts(t, r, agent)["auto-ab"]; !slices.Equal(got, []string{"low", "medium"}) {
		t.Fatalf("after: %v", got)
	}
}

// The levels reach a chart that takes them, and no other, for the models that
// reason whose levels are known.
func TestReasoningEffortsReachOnlyAChartThatTakesThem(t *testing.T) {
	agent := aiGatewayTestAgent(testAIGatewayTeam)
	r, kube, gateway := aiGatewayTestReconciler(t, agent, aiGatewayNamespace())
	gateway.shared[0].Reasoning = true
	addSmallSharedModel(gateway)
	small := len(gateway.shared) - 1
	gateway.shared[small].Reasoning, gateway.shared[small].ReasoningEfforts = true, []string{"none", "low", "medium", "high"}
	allowTestPolicyModels(t, kube, testSmallModel)
	ctx := context.Background()
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	values := map[string]any{aiGatewayChartValue: map[string]any{}}
	r.applyAIGatewayReasoningEfforts(values, agent, declaredValues{{aiGatewayChartValue, aiGatewayChartModelsValue},
		{aiGatewayChartValue, aiGatewayChartReasoningValue}})
	if _, set := values[aiGatewayChartValue].(map[string]any)[aiGatewayChartReasoningEffortsValue]; set {
		t.Fatal("a chart that does not declare the value must not get it")
	}
	takes := declaredValues{{aiGatewayChartValue, aiGatewayChartModelsValue}, {aiGatewayChartValue, aiGatewayChartReasoningEffortsValue}}
	r.applyAIGatewayReasoningEfforts(values, agent, takes)
	want := map[string]any{testSmallModel: []any{"none", "low", "medium", "high"}}
	if got := values[aiGatewayChartValue].(map[string]any)[aiGatewayChartReasoningEffortsValue]; !reflect.DeepEqual(got, want) {
		t.Fatalf("levels = %#v", got)
	}
	// No level is known: the map is empty.
	gateway.shared[small].ReasoningEfforts = nil
	r.refreshAIGatewayCatalogWithin(ctx, gateway, 0)
	r.applyAIGatewayReasoningEfforts(values, agent, takes)
	if got := values[aiGatewayChartValue].(map[string]any)[aiGatewayChartReasoningEffortsValue]; !reflect.DeepEqual(got, map[string]any{}) {
		t.Fatalf("levels = %#v", got)
	}
}

// A full reconcile configures the Agent with the levels, through the chart's
// own renderer: OpenClaw offers those of each model, and Hermes sends its
// default effort only to the models that reason.
func TestReconcileConfiguresTheLevels(t *testing.T) {
	for _, kind := range []api.AgentType{api.AgentTypeOpenClaw, api.AgentTypeHermes} {
		t.Run(string(kind), func(t *testing.T) {
			r, agent, gateway := legacyGatewayFixture(t)
			agent.Spec.Agent.Type = kind
			ctx := context.Background()
			if err := r.Update(ctx, agent); err != nil {
				t.Fatal(err)
			}
			gateway.shared[0].Reasoning = true
			gateway.shared[0].ReasoningEfforts = []string{"low", "medium", "high", "xhigh"}
			chart := &chartHelm{}
			r.HelmClient = chart
			req := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
			for i := 0; i < 4 && chart.installs == 0; i++ {
				if _, err := r.Reconcile(ctx, req); err != nil {
					t.Fatalf("reconcile %d: %v", i, err)
				}
			}
			if chart.installs == 0 {
				t.Fatal("the Agent was never installed")
			}
			gatewayValues := chart.lastValues["aiGateway"].(map[string]any)
			want := map[string]any{testSharedModelOne: []any{"low", "medium", "high", "xhigh"}}
			if got := gatewayValues["reasoningEfforts"]; !reflect.DeepEqual(got, want) {
				t.Fatalf("levels = %#v", got)
			}
			files := chart.lastValues["runtime"].(map[string]any)["configFiles"].(map[string]any)
			switch kind {
			case api.AgentTypeOpenClaw:
				config := files["openclaw.json"].(string)
				for _, part := range []string{`"supportedReasoningEfforts": [`, `"xhigh"`, `"thinkingLevelMap": {`, `"off": null`, `"minimal": null`} {
					if !strings.Contains(config, part) {
						t.Fatalf("OpenClaw configuration without %s:\n%s", part, config)
					}
				}
			case api.AgentTypeHermes:
				config := files["hermes-config.yaml"].(string)
				for _, part := range []string{"model_overrides:", "custom:", "supports_reasoning: true"} {
					if !strings.Contains(config, part) {
						t.Fatalf("Hermes configuration without %s:\n%s", part, config)
					}
				}
			}
		})
	}
}
