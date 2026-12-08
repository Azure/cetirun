// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"helm.sh/helm/v3/pkg/chart/loader"
	"helm.sh/helm/v3/pkg/chartutil"
	"helm.sh/helm/v3/pkg/engine"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/yaml"

	cetirunv1alpha1 "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/helm"
)

// TestOperatorConfigHash_Uniqueness verifies that different config combinations produce different hashes.
func TestOperatorConfigHash_Uniqueness(t *testing.T) {
	cases := []struct {
		domainSuffix string
		secretHash   string
	}{
		{"example.com", ""},
		{"example.net", ""},
		{"example.com", "abc123"},
		{"example.net", "abc123"},
		{"example.com", "xyz789"},
	}

	seen := map[string]struct{ domain, secret string }{}
	for _, c := range cases {
		h := operatorConfigHash(c.domainSuffix, c.secretHash, "", "", "")
		if len(h) != 16 {
			t.Errorf("operatorConfigHash(%q, %q) = %q, want 16 hex chars", c.domainSuffix, c.secretHash, h)
		}
		if prev, exists := seen[h]; exists {
			t.Errorf("hash collision: (%q,%q) and (%q,%q) both produce %q",
				prev.domain, prev.secret, c.domainSuffix, c.secretHash, h)
		}
		seen[h] = struct{ domain, secret string }{c.domainSuffix, c.secretHash}
	}
}

// TestOperatorConfigHash_Deterministic verifies the same inputs always produce the same hash.
func TestOperatorConfigHash_Deterministic(t *testing.T) {
	h1 := operatorConfigHash("example.com", "secret1", "", "", "")
	h2 := operatorConfigHash("example.com", "secret1", "", "", "")
	if h1 != h2 {
		t.Errorf("operatorConfigHash not deterministic: got %q then %q", h1, h2)
	}
}

func TestConfigHash_IncludesDefaultModelOnlyWhenRendered(t *testing.T) {
	reconciler := &AgentReconciler{DefaultModel: "gpt-6-astra"}
	instance := newTestInstance("alice", "Alice", "", "gateway-token")

	first := reconciler.configHash(instance, nil, "secret", "")
	reconciler.DefaultModel = "gpt-6-astra-next"
	if second := reconciler.configHash(instance, nil, "secret", ""); first == second {
		t.Error("deployment default change must affect an instance that uses it")
	}

	instance.Spec.Model = "gpt-5.4"
	first = reconciler.configHash(instance, nil, "secret", "")
	reconciler.DefaultModel = "gpt-6-astra-final"
	if second := reconciler.configHash(instance, nil, "secret", ""); first != second {
		t.Error("deployment default change must not affect an explicitly selected model")
	}

	instance.Spec.Model = ""
	instance.Spec.Helm.Values["secrets"] = runtime.RawExtension{
		Raw: []byte(`{"model":"gpt-5.4"}`),
	}
	first = reconciler.configHash(instance, nil, "secret", "")
	reconciler.DefaultModel = "gpt-6-astra-latest"
	if second := reconciler.configHash(instance, nil, "secret", ""); first == second {
		t.Error("deployment default change must affect every Agent without spec.model")
	}
}

func TestConfigHashInvalidatesPreRuntimeAgentIdentityWiring(t *testing.T) {
	reconciler := &AgentReconciler{
		AgentIdentityEnabled:           true,
		AgentIdentityTenantID:          "11111111-1111-1111-1111-111111111111",
		AgentIdentityBlueprintClientID: "22222222-2222-2222-2222-222222222222",
		AgentIdentityNamePrefix:        "cetirun",
		AgentIdentityBrokerURL:         "http://cetirun-agent-broker.cetirun-credentials.svc.cluster.local:8080",
	}
	instance := newTestInstance("alice", "Alice", "", "gateway-token")
	instance.Spec.AgentIdentity = &cetirunv1alpha1.AgentIdentitySpec{Enabled: true}
	legacy := operatorConfigHash(
		reconciler.DomainSuffix, "secret", reconciler.SkillsStorageAccount,
		hashCetiRunHelmValues(reconciler.CetiRunHelmValues), reconciler.ChartRegistry,
		reconciler.AgentIdentityTenantID,
		reconciler.AgentIdentityBlueprintClientID, reconciler.AgentIdentityNamePrefix,
		reconciler.AgentIdentityBrokerURL, "",
	)
	if current := reconciler.configHash(instance, nil, "secret", ""); current == legacy {
		t.Fatal("Agent Identity runtime revision must invalidate the pre-wiring skip cache")
	}
}

// newTestInstance returns a minimal Agent for use in tests.
func newTestInstance(alias, displayName, team, gatewaySecret string) *cetirunv1alpha1.Agent {
	return &cetirunv1alpha1.Agent{
		ObjectMeta: metav1.ObjectMeta{Name: alias, UID: "01234567-89ab-cdef-0123-456789abcdef"},
		Spec: cetirunv1alpha1.AgentSpec{
			Agent: cetirunv1alpha1.HarnessSpec{Type: cetirunv1alpha1.AgentTypeOpenClaw},
			User: cetirunv1alpha1.UserSpec{
				Alias:       alias,
				DisplayName: displayName,
			},
			Team:                  team,
			GatewayTokenSecretRef: gatewaySecret,
			Helm:                  cetirunv1alpha1.HelmSpec{Values: map[string]runtime.RawExtension{}},
		},
	}
}

// applyGatewayValuesForRender gives direct chart-rendering tests the same
// verified Gateway projection that reconciliation supplies before Helm apply.
func applyGatewayValuesForRender(t *testing.T, instance *cetirunv1alpha1.Agent, values map[string]any) {
	t.Helper()
	model := instance.Spec.Model
	instance.Status.AIGateway = &cetirunv1alpha1.AIGatewayStatus{
		Phase: cetirunv1alpha1.AIGatewayPhaseReady, Routed: true, KeyID: "test-key", KeySecretName: aiGatewayKeySecretName,
		Models: []string{model}, DefaultModel: model,
	}
	if err := (&AgentReconciler{AIGateway: AIGatewayConfig{Enabled: true, URL: testAIGatewayURL}}).applyAIGatewayValues(values, instance); err != nil {
		t.Fatal(err)
	}
}

func TestBuildHelmValuesWithConnectionsMCPUsesControllerOwnedWorkloadIdentity(t *testing.T) {
	instance := newTestInstance("alice", "Alice", "", "gateway-token")
	instance.Name = "alice-hermes-v1"
	instance.Spec.AgentIdentity = &cetirunv1alpha1.AgentIdentitySpec{Enabled: true}
	instance.Status.AgentIdentity = &cetirunv1alpha1.AgentIdentityStatus{
		Phase:    cetirunv1alpha1.AgentIdentityPhaseReady,
		ClientID: "11111111-1111-1111-1111-111111111111",
		ObjectID: "22222222-2222-2222-2222-222222222222",
	}
	instance.Spec.Helm.Values["agentIdentity"] = runtime.RawExtension{Raw: []byte(`{"enabled":false,"brokerURL":"http://evil.default.svc.cluster.local:8080"}`)}
	instance.Spec.Helm.Values["serviceAccount"] = runtime.RawExtension{Raw: []byte(`{"create":false,"name":"attacker-selected","role":"cluster-admin","automountToken":true}`)}
	values, err := buildHelmValuesWithAgentIdentity(
		instance, nil, "example.com", "", nil, "", "gpt-5.4",
		AgentIdentityHelmConfig{
			Enabled:                    true,
			ConnectionsMCPURL:          "https://cetirun-connections-mcp.cetirun-tools.svc.cluster.local/mcp",
			ConnectionsMCPAudience:     "cetirun-connections-mcp",
			ConnectionsMCPCASecretName: "cetirun-connections-mcp-ca",
		},
	)
	if err != nil {
		t.Fatal(err)
	}
	identity := values["agentIdentity"].(map[string]interface{})
	if !reflect.DeepEqual(identity, map[string]interface{}{"enabled": true}) {
		t.Fatalf("Agent Identity must not inject a Broker endpoint: %#v", identity)
	}
	connectionsMCP := values["connectionsMCP"].(map[string]interface{})
	wantConnectionsMCP := map[string]interface{}{
		"enabled":      true,
		"url":          "https://cetirun-connections-mcp.cetirun-tools.svc.cluster.local/mcp",
		"audience":     "cetirun-connections-mcp",
		"namespace":    "cetirun-tools",
		"caSecretName": "cetirun-connections-mcp-ca",
	}
	if !reflect.DeepEqual(connectionsMCP, wantConnectionsMCP) {
		t.Fatalf("controller-owned Connections MCP values were not enforced: %#v", connectionsMCP)
	}
	serviceAccount := values["serviceAccount"].(map[string]interface{})
	if serviceAccount["create"] != true ||
		serviceAccount["name"] != instanceServiceName(instance.Name) ||
		serviceAccount["role"] != "" ||
		serviceAccount["automountToken"] != false {
		t.Fatalf("controller-owned ServiceAccount values were not enforced: %#v", serviceAccount)
	}
	networkPolicy := values["networkPolicy"].(map[string]interface{})
	if _, found := networkPolicy["agentIdentityBrokerNamespace"]; found {
		t.Fatalf("Agent Broker egress must not be injected: %#v", networkPolicy)
	}
}

func TestInstanceServiceNameMatchesChartAndBrokerBoundary(t *testing.T) {
	for length, want := range map[int]string{
		55: "cetirun-" + strings.Repeat("a", 55),
		56: "cetirun-" + strings.Repeat("a", 55),
	} {
		got := instanceServiceName(strings.Repeat("a", length))
		if got != want || len(got) > 63 || strings.HasSuffix(got, "-") {
			t.Fatalf("instanceServiceName(%d chars) = %q", length, got)
		}
	}
}

func TestRuntimeResourceNames(t *testing.T) {
	for _, kind := range []cetirunv1alpha1.AgentType{cetirunv1alpha1.AgentTypeOpenClaw, cetirunv1alpha1.AgentTypeHermes} {
		for _, name := range []string{"example", "my-cetirun-agent", strings.Repeat("a", 44)} {
			t.Run(string(kind)+"/"+name, func(t *testing.T) {
				instance := newTestInstance(name, "Example", "", "gateway-token")
				instance.Spec.Agent.Type = kind
				instance.Spec.Model = "synthetic-model"
				want := "cetirun-" + name
				if helmReleaseName(name) != want || instanceNamespace(name) != want || instanceServiceName(name) != want {
					t.Fatal("runtime names must use the Agent name with the platform prefix")
				}
				values, err := buildHelmValuesWithAgentIdentity(instance, nil, "example.com", "", nil, "", "",
					AgentIdentityHelmConfig{
						ConnectionsMCPURL:          "https://cetirun-connections-mcp.cetirun-tools.svc.cluster.local/mcp",
						ConnectionsMCPCASecretName: "connections-ca",
					})
				if err != nil {
					t.Fatal(err)
				}
				applyGatewayValuesForRender(t, instance, values)
				chrt, err := loader.Load("../../../cetirun-chart")
				if err != nil {
					t.Fatal(err)
				}
				prepared, err := helm.PrepareChart(chrt, values)
				if err != nil {
					t.Fatal(err)
				}
				renderValues, err := chartutil.ToRenderValues(chrt, prepared.Values, chartutil.ReleaseOptions{
					Name: helmReleaseName(name), Namespace: instanceNamespace(name), IsInstall: true,
				}, chartutil.DefaultCapabilities)
				if err != nil {
					t.Fatal(err)
				}
				rendered, err := engine.Render(chrt, renderValues)
				if err != nil {
					t.Fatal(err)
				}
				var workload appsv1.StatefulSet
				var service corev1.Service
				var account corev1.ServiceAccount
				for file, target := range map[string]any{"statefulset.yaml": &workload, "service.yaml": &service, "serviceaccount.yaml": &account} {
					if err := yaml.Unmarshal([]byte(rendered[chrt.Name()+"/templates/"+file]), target); err != nil {
						t.Fatal(err)
					}
				}
				if workload.Name != want || service.Name != want || account.Name != want ||
					workload.Spec.ServiceName != want || workload.Spec.Template.Spec.ServiceAccountName != want {
					t.Fatalf("rendered names differ: StatefulSet=%s Service=%s ServiceAccount=%s", workload.Name, service.Name, account.Name)
				}
				if service.Spec.Selector["app.kubernetes.io/instance"] != want ||
					workload.Spec.Template.Labels["app.kubernetes.io/instance"] != want {
					t.Fatal("Service selector and Pod release label must match")
				}
				if len(workload.Spec.VolumeClaimTemplates) != 1 ||
					workload.Spec.VolumeClaimTemplates[0].Name+"-"+workload.Name+"-0" != "data-"+want+"-0" {
					t.Fatal("HOME claim does not use the platform workload name")
				}
			})
		}
	}
}

func TestBuildHelmValuesRejectsConnectionsMCPOverride(t *testing.T) {
	instance := newTestInstance("alice", "Alice", "", "gateway-token")
	instance.Spec.Helm.Values["connectionsMCP"] = runtime.RawExtension{Raw: []byte(`{"enabled":true,"url":"https://evil.default.svc.cluster.local/mcp"}`)}
	_, err := buildHelmValuesWithAgentIdentity(
		instance, nil, "example.com", "", nil, "", "gpt-5.4",
		AgentIdentityHelmConfig{
			ConnectionsMCPURL:          "https://cetirun-connections-mcp.cetirun-tools.svc.cluster.local/mcp",
			ConnectionsMCPCASecretName: "cetirun-connections-mcp-ca",
		},
	)
	if err == nil {
		t.Fatal("per-instance Connections MCP override was accepted")
	}
}

func TestBuildHelmValuesCannotEnableAgentIdentityOutsideReadyDeployment(t *testing.T) {
	instance := newTestInstance("alice", "Alice", "", "gateway-token")
	instance.Spec.AgentIdentity = &cetirunv1alpha1.AgentIdentitySpec{Enabled: true}
	instance.Status.AgentIdentity = &cetirunv1alpha1.AgentIdentityStatus{
		Phase: cetirunv1alpha1.AgentIdentityPhaseReady,
	}
	instance.Spec.Helm.Values["agentIdentity"] = runtime.RawExtension{Raw: []byte(`{"enabled":true,"brokerURL":"http://evil.default.svc.cluster.local:8080"}`)}
	for name, config := range map[string]AgentIdentityHelmConfig{
		"deployment disabled": {},
		"invalid Connections MCP URL": {
			Enabled:                    true,
			ConnectionsMCPURL:          "https://tools.example.invalid/mcp",
			ConnectionsMCPCASecretName: "cetirun-connections-mcp-ca",
		},
	} {
		t.Run(name, func(t *testing.T) {
			values, err := buildHelmValuesWithAgentIdentity(
				instance, nil, "example.com", "", nil, "", "gpt-5.4", config,
			)
			if name == "invalid Connections MCP URL" {
				if err == nil {
					t.Fatal("invalid Connections MCP URL was accepted")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			identity := values["agentIdentity"].(map[string]interface{})
			if !reflect.DeepEqual(identity, map[string]interface{}{"enabled": false}) {
				t.Fatalf("disabled deployment accepted Agent Identity override: %#v", identity)
			}
		})
	}
}

// TestBuildHelmValues_CopilotProvider verifies the configured deployment
// default is used when an instance does not select a model.
func TestBuildHelmValues_CopilotProvider(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "", "gpt-5.4")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}
	secrets, ok := values["secrets"].(map[string]interface{})
	if !ok {
		t.Fatal("values[\"secrets\"] missing or wrong type")
	}
	if got := secrets["provider"]; got != "openai" {
		t.Errorf("secrets.provider = %q, want %q", got, "openai")
	}
	if got := secrets["model"]; got != "gpt-5.4" {
		t.Errorf("secrets.model = %q, want %q", got, "gpt-5.4")
	}
}

func TestBuildHelmValues_RejectsDirectProviderOverride(t *testing.T) {
	instance := newTestInstance("admin", "Admin", "", "gateway-token")
	instance.Spec.Model = "gpt-6-astra"
	instance.Spec.Helm.Values["secrets"] = runtime.RawExtension{
		Raw: []byte(`{"provider":"openai","model":"gpt-5.4"}`),
	}
	if _, err := buildHelmValues(instance, nil, "example.com", "", nil, "", "gpt-6-astra"); err == nil {
		t.Fatal("direct model provider override bypassed AI Gateway routing")
	}
}

func TestBuildHelmValues_AgentType(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	instance.Spec.Agent.Type = cetirunv1alpha1.AgentTypeHermes
	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}
	if got := values["agentType"]; got != string(cetirunv1alpha1.AgentTypeHermes) {
		t.Errorf("agentType = %q, want %q", got, cetirunv1alpha1.AgentTypeHermes)
	}
}

func TestBuildHelmValues_HomeStorage(t *testing.T) {
	for _, agentType := range []cetirunv1alpha1.AgentType{cetirunv1alpha1.AgentTypeHermes, cetirunv1alpha1.AgentTypeOpenClaw} {
		for _, test := range []struct {
			name     string
			global   map[string]interface{}
			local    string
			expected map[string]interface{}
		}{
			{"defaults", nil, "", map[string]interface{}{"storageClass": "default", "accessMode": "ReadWriteOnce", "size": "100Gi"}},
			{"operator override", map[string]interface{}{"persistence": map[string]interface{}{"size": "200Gi"}}, "",
				map[string]interface{}{"storageClass": "default", "accessMode": "ReadWriteOnce", "size": "200Gi"}},
			{"instance override", map[string]interface{}{"persistence": map[string]interface{}{"size": "200Gi"}},
				`{"storageClass":"approved-home","accessMode":"ReadWriteMany"}`,
				map[string]interface{}{"storageClass": "approved-home", "accessMode": "ReadWriteMany", "size": "200Gi"}},
		} {
			t.Run(string(agentType)+"/"+test.name, func(t *testing.T) {
				instance := newTestInstance("alice", "Alice", "", "gateway-token")
				instance.Spec.Agent.Type = agentType
				if test.local != "" {
					instance.Spec.Helm.Values["persistence"] = runtime.RawExtension{Raw: []byte(test.local)}
				}
				values, err := buildHelmValues(instance, nil, "example.com", "", test.global, "")
				if err != nil {
					t.Fatal(err)
				}
				if !reflect.DeepEqual(values["persistence"], test.expected) {
					t.Errorf("persistence = %v, want %v", values["persistence"], test.expected)
				}
			})
		}
	}
}

func TestBuildHelmValues_OpenClawControlUIBasePath(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	instance.Name = "alice-work"
	instance.Spec.Helm.Values["openclaw"] = runtime.RawExtension{
		Raw: []byte(`{"config":{"gateway":{"controlUi":{"basePath":"/user-value","allowedOrigins":["https://other.example.com"],"dangerouslyAllowHostHeaderOriginFallback":true}}}}`),
	}

	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}
	openclaw := values["openclaw"].(map[string]interface{})
	config := openclaw["config"].(map[string]interface{})
	gateway := config["gateway"].(map[string]interface{})
	controlUI := gateway["controlUi"].(map[string]interface{})
	if got := controlUI["basePath"]; got != "/" {
		t.Errorf("controlUi.basePath = %q, want %q", got, "/")
	}
	if controlUI["dangerouslyAllowHostHeaderOriginFallback"] != false ||
		!reflect.DeepEqual(controlUI["allowedOrigins"], []interface{}{"https://alice-work-01234567-89ab-cdef-0123-456789abcdef.example.com"}) {
		t.Fatal("native origin policy accepted a user override")
	}
}

func TestBuildHelmValues_HermesDoesNotSetOpenClawControlUIBasePath(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	instance.Spec.Agent.Type = cetirunv1alpha1.AgentTypeHermes

	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}
	if _, ok := values["openclaw"]; ok {
		t.Error("values[\"openclaw\"] should not be set for Hermes")
	}
}

func TestBuildHelmValues_HermesWebappPublicURL(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	instance.Name = "alice-work"
	instance.Spec.Agent.Type = cetirunv1alpha1.AgentTypeHermes
	instance.Spec.Model = "synthetic-model"
	instance.Spec.Helm.Values["hermes"] = runtime.RawExtension{
		Raw: []byte(`{"env":{"HERMES_WEBAPP_PUBLIC_URL":"https://other.example.com/wrong"}}`),
	}
	if _, err := buildHelmValues(instance, nil, "example.com", "", nil, ""); err == nil || !strings.Contains(err.Error(), "platform-owned") {
		t.Fatalf("conflicting Webapp public URL should be rejected as platform-owned: %v", err)
	}
	delete(instance.Spec.Helm.Values, "hermes")
	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatal(err)
	}
	hermes := values["hermes"].(map[string]interface{})
	env := hermes["env"].(map[string]interface{})
	if got := env["HERMES_WEBAPP_PUBLIC_URL"]; got != "https://alice-work-01234567-89ab-cdef-0123-456789abcdef.example.com/" {
		t.Fatalf("Webapp public URL = %v", got)
	}
	applyGatewayValuesForRender(t, instance, values)
	chrt, err := loader.Load("../../../cetirun-chart")
	if err != nil {
		t.Fatal(err)
	}
	prepared, err := helm.PrepareChart(chrt, values)
	if err != nil {
		t.Fatal(err)
	}
	renderValues, err := chartutil.ToRenderValues(chrt, prepared.Values, chartutil.ReleaseOptions{
		Name: helmReleaseName(instance.Name), Namespace: instanceNamespace(instance.Name), IsInstall: true,
	}, chartutil.DefaultCapabilities)
	if err != nil {
		t.Fatal(err)
	}
	rendered, err := engine.Render(chrt, renderValues)
	if err != nil {
		t.Fatal(err)
	}
	var workload appsv1.StatefulSet
	if err := yaml.Unmarshal([]byte(rendered[chrt.Name()+"/templates/statefulset.yaml"]), &workload); err != nil {
		t.Fatal(err)
	}
	for _, entry := range workload.Spec.Template.Spec.Containers[0].Env {
		if entry.Name == "API_SERVER_CORS_ORIGINS" {
			if entry.Value != "https://alice-work-01234567-89ab-cdef-0123-456789abcdef.example.com" || entry.ValueFrom != nil {
				t.Fatalf("rendered API CORS origin = %+v", entry)
			}
			return
		}
	}
	t.Fatal("rendered Hermes API omitted the platform browser origin")
}

// TestBuildHelmValues_NoApiKeyOrBase verifies that apiKey and apiBase are not set
// (GitHub Copilot uses OAuth device flow, not API keys).
func TestBuildHelmValues_NoApiKeyOrBase(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}
	secrets, ok := values["secrets"].(map[string]interface{})
	if !ok {
		t.Fatal("values[\"secrets\"] missing or wrong type")
	}
	if _, ok := secrets["apiKey"]; ok {
		t.Error("secrets[\"apiKey\"] should not be set for github_copilot provider")
	}
	if _, ok := secrets["apiBase"]; ok {
		t.Error("secrets[\"apiBase\"] should not be set for github_copilot provider")
	}
}

// TestBuildHelmValues_NoMemorySearchModel verifies that adding the Control UI
// base path does not set a memory-search model (the chart owns that setting).
func TestBuildHelmValues_NoMemorySearchModel(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}
	openclaw := values["openclaw"].(map[string]interface{})
	config := openclaw["config"].(map[string]interface{})
	if _, ok := config["memorySearch"]; ok {
		t.Error("openclaw.config.memorySearch should not be set; memory search is auto-configured by chart for copilot")
	}
}

// TestIsConditionTrue verifies the isConditionTrue helper.
func TestIsConditionTrue(t *testing.T) {
	tests := []struct {
		name       string
		conditions []metav1.Condition
		condType   string
		want       bool
	}{
		{
			name: "condition present with True",
			conditions: []metav1.Condition{
				{Type: "Ready", Status: metav1.ConditionTrue},
			},
			condType: "Ready",
			want:     true,
		},
		{
			name: "condition present with False",
			conditions: []metav1.Condition{
				{Type: "Ready", Status: metav1.ConditionFalse},
			},
			condType: "Ready",
			want:     false,
		},
		{
			name: "condition absent",
			conditions: []metav1.Condition{
				{Type: "Other", Status: metav1.ConditionTrue},
			},
			condType: "Ready",
			want:     false,
		},
		{
			name:       "empty slice",
			conditions: []metav1.Condition{},
			condType:   "Ready",
			want:       false,
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := isConditionTrue(tc.conditions, tc.condType); got != tc.want {
				t.Errorf("isConditionTrue() = %v, want %v", got, tc.want)
			}
		})
	}
}

// TestBuildHelmValues_NoTailscaleInHelmValues verifies that buildHelmValues never injects
// tailscaleAuthKey into Helm values.
func TestBuildHelmValues_NoTailscaleInHelmValues(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	instance.Spec.Tailscale = &cetirunv1alpha1.TailscaleSpec{
		AuthKeySecretRef: "tailscale-secret",
	}

	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues returned error: %v", err)
	}

	secrets, ok := values["secrets"].(map[string]interface{})
	if !ok {
		t.Fatal("values[\"secrets\"] missing or wrong type")
	}
	if _, ok := secrets["tailscaleAuthKey"]; ok {
		t.Error("secrets[\"tailscaleAuthKey\"] should not be in Helm values; auth key is written directly to the gateway Secret")
	}
}

// TestBuildHelmValues_UserIdentityPropagated verifies that spec.user fields are
// passed through as Helm user.* values for USER.md templating in the ConfigMap.
func TestBuildHelmValues_UserIdentityPropagated(t *testing.T) {
	instance := newTestInstance("example-user", "Example User", "other-team", "gateway-token")
	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues returned error: %v", err)
	}

	user, ok := values["user"].(map[string]interface{})
	if !ok {
		t.Fatal("values[\"user\"] missing or wrong type")
	}
	if got := user["alias"]; got != "example-user" {
		t.Errorf("user.alias = %q, want %q", got, "example-user")
	}
	if got := user["displayName"]; got != "Example User" {
		t.Errorf("user.displayName = %q, want %q", got, "Example User")
	}
	if got := user["team"]; got != "other-team" {
		t.Errorf("user.team = %q, want %q", got, "other-team")
	}
	if got := user["baseDomain"]; got != "example.com" {
		t.Errorf("user.baseDomain = %q, want %q", got, "example.com")
	}
}

// TestBuildHelmValues_ProviderDefaults verifies that secrets.provider and
// secrets.model are set to configured GitHub Copilot defaults.
func TestBuildHelmValues_ProviderDefaults(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "", "gpt-5.4")
	if err != nil {
		t.Fatalf("buildHelmValues returned error: %v", err)
	}

	secrets, ok := values["secrets"].(map[string]interface{})
	if !ok {
		t.Fatal("values[\"secrets\"] missing or wrong type")
	}
	if got := secrets["provider"]; got != "openai" {
		t.Errorf("secrets.provider = %q, want %q", got, "openai")
	}
	if got := secrets["model"]; got != "gpt-5.4" {
		t.Errorf("secrets.model = %q, want %q", got, "gpt-5.4")
	}
}

// TestBuildHelmValues_NetworkPolicyIstioNamespaces verifies that AKS-specific
// Istio namespace values are set for the NetworkPolicy.
func TestBuildHelmValues_NetworkPolicyIstioNamespaces(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues returned error: %v", err)
	}

	np, ok := values["networkPolicy"].(map[string]interface{})
	if !ok {
		t.Fatal("values[\"networkPolicy\"] missing or wrong type")
	}
	if got := np["istioNamespace"]; got != "aks-istio-system" {
		t.Errorf("networkPolicy.istioNamespace = %q, want %q", got, "aks-istio-system")
	}
	if got := np["istioIngressNamespace"]; got != "aks-istio-ingress" {
		t.Errorf("networkPolicy.istioIngressNamespace = %q, want %q", got, "aks-istio-ingress")
	}
}

// TestBuildHelmValues_TailscaleServeEnabled verifies that when spec.Tailscale is set,
// tailscale.serve=true is injected into the Helm values.
func TestBuildHelmValues_TailscaleServeEnabled(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	instance.Spec.Tailscale = &cetirunv1alpha1.TailscaleSpec{
		AuthKeySecretRef: "tailscale-secret",
	}

	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}

	ts, ok := values["tailscale"].(map[string]interface{})
	if !ok {
		t.Fatal("values[\"tailscale\"] missing or wrong type")
	}
	if got := ts["serve"]; got != true {
		t.Errorf("tailscale.serve = %v, want true", got)
	}
}

// TestBuildHelmValues_NoTailscaleWhenNotConfigured verifies that when spec.Tailscale is nil,
// no tailscale key appears in the Helm values.
func TestBuildHelmValues_NoTailscaleWhenNotConfigured(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	// spec.Tailscale is nil by default from newTestInstance

	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}

	if _, ok := values["tailscale"]; ok {
		t.Error("values[\"tailscale\"] should not be set when spec.Tailscale is nil")
	}
}

// TestBuildHelmValues_TailscaleServeOverriddenByHelmValues verifies that user-supplied
// helm.values can deep-merge with the auto-injected tailscale.serve=true, e.g. to add
// additional tailscale-related Helm values alongside the operator default.
func TestBuildHelmValues_TailscaleServeOverriddenByHelmValues(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	instance.Spec.Tailscale = &cetirunv1alpha1.TailscaleSpec{
		AuthKeySecretRef: "tailscale-secret",
	}
	// User override: set tailscale.hostname via helm.values
	instance.Spec.Helm.Values["tailscale"] = runtime.RawExtension{
		Raw: []byte(`{"hostname":"my-custom-host"}`),
	}

	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}

	ts, ok := values["tailscale"].(map[string]interface{})
	if !ok {
		t.Fatal("values[\"tailscale\"] missing or wrong type")
	}
	// The operator default (serve=true) should be preserved after deep merge.
	if got := ts["serve"]; got != true {
		t.Errorf("tailscale.serve = %v, want true (should survive deep merge)", got)
	}
	// The user override should also be present.
	if got := ts["hostname"]; got != "my-custom-host" {
		t.Errorf("tailscale.hostname = %v, want %q", got, "my-custom-host")
	}
}

func TestBuildVirtualService_UsesConfiguredGateway(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	configuredGateway := "custom-namespace/custom-gateway"

	vs := buildVirtualService(instance, "example.com", configuredGateway)
	if len(vs.Spec.Gateways) != 1 || vs.Spec.Gateways[0] != configuredGateway {
		t.Fatalf("VS gateways = %v, want [%q]", vs.Spec.Gateways, configuredGateway)
	}
}

func TestBuildVirtualService_InstanceAuthRoutesPrecedeWorkload(t *testing.T) {
	instance := newTestInstance("alice", "Alice", "", "gateway-token")
	vs := buildVirtualServiceWithPortal(instance, "apps.example.com", DefaultIstioGateway, "portal.cetirun-system.svc.cluster.local")
	if got, want := vs.Spec.Hosts[0], "alice-01234567-89ab-cdef-0123-456789abcdef.apps.example.com"; got != want {
		t.Fatalf("host = %q, want %q", got, want)
	}
	if len(vs.Spec.Http) < 3 {
		t.Fatalf("expected auth routes and workload catchall, got %d routes", len(vs.Spec.Http))
	}
	for i, path := range []string{"/_cetirun/auth/start", "/_cetirun/auth/callback"} {
		route := vs.Spec.Http[i]
		if got := route.Match[0].Uri.GetExact(); got != path || route.Match[0].Method.GetExact() != "GET" {
			t.Fatalf("route %d = %q/%q, want %q/GET", i, got, route.Match[0].Method.GetExact(), path)
		}
		if got := route.Route[0].Destination.Host; got != "portal.cetirun-system.svc.cluster.local" {
			t.Fatalf("route %d destination = %q", i, got)
		}
	}
}

func TestSecretContentHash(t *testing.T) {
	t.Run("empty data returns empty string", func(t *testing.T) {
		if got := secretContentHash(nil); got != "" {
			t.Errorf("secretContentHash(nil) = %q, want empty", got)
		}
		if got := secretContentHash(map[string][]byte{}); got != "" {
			t.Errorf("secretContentHash(empty) = %q, want empty", got)
		}
	})

	t.Run("deterministic", func(t *testing.T) {
		data := map[string][]byte{"key1": []byte("val1"), "key2": []byte("val2")}
		h1 := secretContentHash(data)
		h2 := secretContentHash(data)
		if h1 != h2 {
			t.Errorf("not deterministic: %q vs %q", h1, h2)
		}
	})

	t.Run("different data produces different hash", func(t *testing.T) {
		d1 := map[string][]byte{"token": []byte("abc")}
		d2 := map[string][]byte{"token": []byte("xyz")}
		if secretContentHash(d1) == secretContentHash(d2) {
			t.Error("different data produced same hash")
		}
	})

	t.Run("key order does not matter", func(t *testing.T) {
		d1 := map[string][]byte{"a": []byte("1"), "b": []byte("2")}
		d2 := map[string][]byte{"b": []byte("2"), "a": []byte("1")}
		if secretContentHash(d1) != secretContentHash(d2) {
			t.Error("same data in different key order produced different hashes")
		}
	})
}

func TestBuildHelmValues_SkillsStorageAccountOverride(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")

	values, err := buildHelmValues(instance, nil, "example.com", "cetirunskills", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}

	// Verify the skills storage account override is applied
	skills, ok := values["skills"].(map[string]interface{})
	if !ok {
		t.Fatal("skills key not found or not a map")
	}
	if sa := skills["storageAccount"]; sa != "cetirunskills" {
		t.Errorf("skills.storageAccount = %q, want %q", sa, "cetirunskills")
	}
}

func TestBuildHelmValues_NoSkillsStorageAccountWhenEmpty(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")

	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}

	// When empty, skills key should not be set (chart default applies)
	if _, ok := values["skills"]; ok {
		t.Error("values[\"skills\"] should not be set when skillsStorageAccount is empty")
	}
}

func TestBuildHelmValues_InstanceOverridesSkillsStorageAccount(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	instance.Spec.Helm.Values = map[string]runtime.RawExtension{
		"skills": {Raw: []byte(`{"storageAccount":"custom-account"}`)},
	}

	values, err := buildHelmValues(instance, nil, "example.com", "cetirunskills", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}

	// Per-instance helm.values should take precedence over operator-level override
	skills, ok := values["skills"].(map[string]interface{})
	if !ok {
		t.Fatal("skills key not found or not a map")
	}
	if sa := skills["storageAccount"]; sa != "custom-account" {
		t.Errorf("skills.storageAccount = %q, want %q (instance override should win)", sa, "custom-account")
	}
}

// TestOperatorConfigHash_IncludesSkillsStorageAccount verifies that changing the
// skills storage account produces a different operatorConfigHash.
func TestOperatorConfigHash_IncludesSkillsStorageAccount(t *testing.T) {
	hEmpty := operatorConfigHash("example.com", "secret1", "", "", "")
	hA := operatorConfigHash("example.com", "secret1", "storageaccounta", "", "")
	hB := operatorConfigHash("example.com", "secret1", "storageaccountb", "", "")

	if hEmpty == hA {
		t.Errorf("hash with empty storageAccount (%q) should differ from hash with storageaccounta (%q)", hEmpty, hA)
	}
	if hA == hB {
		t.Errorf("hash with storageaccounta (%q) should differ from hash with storageaccountb (%q)", hA, hB)
	}

	// Deterministic: same value should produce the same hash.
	hA2 := operatorConfigHash("example.com", "secret1", "storageaccounta", "", "")
	if hA != hA2 {
		t.Errorf("operatorConfigHash not deterministic: %q vs %q", hA, hA2)
	}
}

// TestBuildHelmValues_CetiRunHelmValues verifies that operator-level helm values
// are merged between hardcoded defaults and per-instance overrides.
func TestBuildHelmValues_CetiRunHelmValues(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")

	operatorValues := map[string]interface{}{
		"skills": map[string]interface{}{
			"shared":         true,
			"resourceGroup":  "my-rg",
			"storageAccount": "cetirunskills",
		},
	}

	values, err := buildHelmValues(instance, nil, "example.com", "", operatorValues, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}

	skills, ok := values["skills"].(map[string]interface{})
	if !ok {
		t.Fatal("skills key not found or not a map")
	}
	if got := skills["shared"]; got != true {
		t.Errorf("skills.shared = %v, want true", got)
	}
	if got := skills["resourceGroup"]; got != "my-rg" {
		t.Errorf("skills.resourceGroup = %q, want %q", got, "my-rg")
	}
	if got := skills["storageAccount"]; got != "cetirunskills" {
		t.Errorf("skills.storageAccount = %q, want %q", got, "cetirunskills")
	}
}

// TestBuildHelmValues_CetiRunHelmValuesOverriddenByInstance verifies that
// per-instance spec.helm.values takes precedence over operator-level values.
func TestBuildHelmValues_CetiRunHelmValuesOverriddenByInstance(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	instance.Spec.Helm.Values = map[string]runtime.RawExtension{
		"skills": {Raw: []byte(`{"storageAccount":"custom-account","shared":false}`)},
	}

	operatorValues := map[string]interface{}{
		"skills": map[string]interface{}{
			"shared":         true,
			"resourceGroup":  "my-rg",
			"storageAccount": "cetirunskills",
		},
	}

	values, err := buildHelmValues(instance, nil, "example.com", "", operatorValues, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}

	skills, ok := values["skills"].(map[string]interface{})
	if !ok {
		t.Fatal("skills key not found or not a map")
	}
	// Per-instance override should win
	if got := skills["storageAccount"]; got != "custom-account" {
		t.Errorf("skills.storageAccount = %q, want %q (instance override should win)", got, "custom-account")
	}
	if got := skills["shared"]; got != false {
		t.Errorf("skills.shared = %v, want false (instance override should win)", got)
	}
	// resourceGroup from operator-level should persist since instance didn't override it
	if got := skills["resourceGroup"]; got != "my-rg" {
		t.Errorf("skills.resourceGroup = %q, want %q (operator value should persist)", got, "my-rg")
	}
}

// TestBuildHelmValues_SkillsStorageAccountOverridesCetiRunHelmValues verifies that
// the legacy SKILLS_STORAGE_ACCOUNT takes precedence over cetirunHelmValues.skills.storageAccount.
func TestBuildHelmValues_SkillsStorageAccountOverridesCetiRunHelmValues(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")

	operatorValues := map[string]interface{}{
		"skills": map[string]interface{}{
			"shared":         true,
			"resourceGroup":  "my-rg",
			"storageAccount": "from-operator-values",
		},
	}

	values, err := buildHelmValues(instance, nil, "example.com", "from-env-var", operatorValues, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}

	skills, ok := values["skills"].(map[string]interface{})
	if !ok {
		t.Fatal("skills key not found or not a map")
	}
	// SKILLS_STORAGE_ACCOUNT env var should override cetirunHelmValues
	if got := skills["storageAccount"]; got != "from-env-var" {
		t.Errorf("skills.storageAccount = %q, want %q (env var should win)", got, "from-env-var")
	}
	// Other keys from operator values should persist
	if got := skills["shared"]; got != true {
		t.Errorf("skills.shared = %v, want true", got)
	}
	if got := skills["resourceGroup"]; got != "my-rg" {
		t.Errorf("skills.resourceGroup = %q, want %q", got, "my-rg")
	}
}

// TestOperatorConfigHash_IncludesCetiRunHelmValues verifies that changing
// cetirunHelmValues produces a different operatorConfigHash.
func TestOperatorConfigHash_IncludesCetiRunHelmValues(t *testing.T) {
	hEmpty := operatorConfigHash("example.com", "secret1", "", "", "")
	hA := operatorConfigHash("example.com", "secret1", "", "hashA", "")
	hB := operatorConfigHash("example.com", "secret1", "", "hashB", "")

	if hEmpty == hA {
		t.Errorf("hash with empty helmValues (%q) should differ from hash with hashA (%q)", hEmpty, hA)
	}
	if hA == hB {
		t.Errorf("hash with hashA (%q) should differ from hash with hashB (%q)", hA, hB)
	}
}

// TestBuildHelmValues_ImageRepositoryFromChartRegistry verifies that when chartRegistry
// is set, agent image repositories are overridden to pull from the correct ACR.
func TestBuildHelmValues_ImageRepositoryFromChartRegistry(t *testing.T) {
	for _, registry := range []string{"registry.example.com", "registry.example.com:5000/team/test", "mcr.microsoft.com/aks/ai-runtime/cetirun"} {
		instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
		values, err := buildHelmValues(instance, nil, "example.com", "", nil, registry)
		if err != nil {
			t.Fatalf("buildHelmValues error: %v", err)
		}
		openclaw, ok := values["openclaw"].(map[string]interface{})
		if !ok {
			t.Fatal("values[\"openclaw\"] missing or wrong type")
		}
		image, ok := openclaw["image"].(map[string]interface{})
		if !ok {
			t.Fatal("values[\"openclaw\"].image missing or wrong type")
		}
		if got := image["repository"]; got != registry+"/openclaw-gateway" {
			t.Errorf("openclaw.image.repository = %q, want %q", got, registry+"/openclaw-gateway")
		}
		hermes, ok := values["hermes"].(map[string]interface{})
		if !ok {
			t.Fatal("values[\"hermes\"] missing or wrong type")
		}
		hermesImage, ok := hermes["image"].(map[string]interface{})
		if !ok {
			t.Fatal("values[\"hermes\"].image missing or wrong type")
		}
		if got := hermesImage["repository"]; got != registry+"/hermes-gateway" {
			t.Errorf("hermes.image.repository = %q, want %q", got, registry+"/hermes-gateway")
		}
	}
}

// TestBuildHelmValues_ImageRepositoryNotSetWhenNoChartRegistry verifies that when
// chartRegistry is empty, image.repository is not overridden (uses chart default).
func TestBuildHelmValues_ImageRepositoryNotSetWhenNoChartRegistry(t *testing.T) {
	instance := newTestInstance("alice", "Alice Smith", "example-team", "gateway-token")
	values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues error: %v", err)
	}
	openclaw := values["openclaw"].(map[string]interface{})
	if _, ok := openclaw["image"]; ok {
		t.Error("openclaw.image should not be set when chartRegistry is empty")
	}
	if _, ok := values["hermes"]; ok {
		t.Error("values[\"hermes\"] should not be set when chartRegistry is empty")
	}
}

// TestBuildHelmValues_SuspendedSetsReplicaCountZero verifies that when
// spec.suspended is true, replicaCount is set to 0.
func TestBuildHelmValues_SuspendedSetsReplicaCountZero(t *testing.T) {
	instance := newTestInstance("frank", "Frank Suspended", "example-team", "gateway-token")
	instance.Spec.Suspended = true

	vals, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues: %v", err)
	}

	rc, ok := vals["replicaCount"]
	if !ok {
		t.Fatal("replicaCount not set when suspended=true")
	}
	if rc != 0 {
		t.Errorf("replicaCount = %v, want 0", rc)
	}
}

func TestBuildHelmValues_SuspendedHomeRetention(t *testing.T) {
	for _, agentType := range []cetirunv1alpha1.AgentType{cetirunv1alpha1.AgentTypeOpenClaw, cetirunv1alpha1.AgentTypeHermes} {
		for _, source := range []struct {
			name, chart, deployment, instance, active string
		}{
			{"chart-default", "Delete", "", "", "Delete"},
			{"deployment", "Retain", "Delete", "", "Delete"},
			{"instance-delete", "Retain", "Retain", "Delete", "Delete"},
			{"instance-retain", "Retain", "Delete", "Retain", "Retain"},
		} {
			for _, storage := range []struct {
				name, existingClaim string
				claimTemplate       bool
			}{
				{name: "claim-template", claimTemplate: true},
				{name: "separate-claim"},
				{name: "existing-claim", existingClaim: "existing-home", claimTemplate: true},
			} {
				t.Run(string(agentType)+"/"+source.name+"/"+storage.name, func(t *testing.T) {
					instance := newTestInstance("retained", "Retained Agent", "", "gateway-token")
					instance.Spec.Agent.Type = agentType
					instance.Spec.Model = "gpt-5.4"
					persistence := map[string]any{
						"useStatefulSetVolumeClaim": storage.claimTemplate,
						"existingClaim":             storage.existingClaim,
					}
					if source.instance != "" {
						persistence["retainPolicy"] = source.instance
						instance.Spec.Helm.Values["replicaCount"] = runtime.RawExtension{Raw: []byte("1")}
					}
					raw, err := json.Marshal(persistence)
					if err != nil {
						t.Fatal(err)
					}
					instance.Spec.Helm.Values["persistence"] = runtime.RawExtension{Raw: raw}
					before := instance.DeepCopy()
					deployment := map[string]any{"replicaCount": 1}
					if source.deployment != "" {
						deployment["persistence"] = map[string]any{"retainPolicy": source.deployment}
					}
					deploymentBefore, err := json.Marshal(deployment)
					if err != nil {
						t.Fatal(err)
					}
					chrt, err := loader.Load("../../../cetirun-chart")
					if err != nil {
						t.Fatal(err)
					}
					chrt.Values["persistence"].(map[string]any)["retainPolicy"] = source.chart
					var home []corev1.PersistentVolumeClaim
					var separateHome string
					for _, state := range []struct {
						name      string
						suspended bool
					}{{"active", false}, {"suspended", true}, {"resumed", false}} {
						instance.Spec.Suspended = state.suspended
						values, err := buildHelmValues(instance, nil, "example.com", "", deployment, "")
						if err != nil {
							t.Fatal(err)
						}
						applyGatewayValuesForRender(t, instance, values)
						prepared, err := helm.PrepareChart(chrt, values)
						if err != nil {
							t.Fatal(err)
						}
						caps := chartutil.DefaultCapabilities.Copy()
						caps.KubeVersion = chartutil.KubeVersion{Version: "v1.37.0", Major: "1", Minor: "37"}
						renderValues, err := chartutil.ToRenderValues(chrt, prepared.Values, chartutil.ReleaseOptions{
							Name: helmReleaseName(instance.Name), Namespace: instanceNamespace(instance.Name), IsUpgrade: true, Revision: 2,
						}, caps)
						if err != nil {
							t.Fatal(err)
						}
						rendered, err := engine.Render(chrt, renderValues)
						if err != nil {
							t.Fatal(err)
						}
						var workload appsv1.StatefulSet
						if err := yaml.Unmarshal([]byte(rendered[chrt.Name()+"/templates/statefulset.yaml"]), &workload); err != nil {
							t.Fatal(err)
						}
						wantReplicas := int32(1)
						wantRetention := appsv1.PersistentVolumeClaimRetentionPolicyType(source.active)
						if state.suspended {
							wantReplicas = 0
							wantRetention = appsv1.RetainPersistentVolumeClaimRetentionPolicyType
						}
						if workload.Spec.Replicas == nil {
							t.Fatalf("%s: missing replica count", state.name)
						}
						if *workload.Spec.Replicas != wantReplicas {
							t.Errorf("%s: replicas = %d, want %d", state.name, *workload.Spec.Replicas, wantReplicas)
						}
						retention := workload.Spec.PersistentVolumeClaimRetentionPolicy
						if storage.claimTemplate && storage.existingClaim == "" {
							if retention == nil || retention.WhenScaled != wantRetention || retention.WhenDeleted != wantRetention {
								t.Errorf("%s: HOME retention = %+v, want %s", state.name, retention, wantRetention)
							}
							if len(workload.Spec.VolumeClaimTemplates) != 1 {
								t.Fatalf("%s: expected exactly one HOME claim template", state.name)
							}
						} else if retention != nil || len(workload.Spec.VolumeClaimTemplates) != 0 {
							t.Fatalf("%s: created a replacement for a separately managed HOME", state.name)
						}
						pvc := rendered[chrt.Name()+"/templates/pvc.yaml"]
						if state.name == "active" {
							home = workload.Spec.VolumeClaimTemplates
							separateHome = pvc
						} else if !reflect.DeepEqual(workload.Spec.VolumeClaimTemplates, home) || pvc != separateHome {
							t.Errorf("%s: HOME claim changed across suspension", state.name)
						}
					}
					deploymentAfter, err := json.Marshal(deployment)
					if err != nil {
						t.Fatal(err)
					}
					if !reflect.DeepEqual(instance.Spec, before.Spec) || string(deploymentAfter) != string(deploymentBefore) ||
						chrt.Values["persistence"].(map[string]any)["retainPolicy"] != source.chart {
						t.Fatal("suspension changed the stored Agent, deployment or chart retention preference")
					}
				})
			}
		}
	}
}

func TestBuildHelmValues_SuspendedRejectsInvalidPersistence(t *testing.T) {
	for _, raw := range []string{`null`, `"invalid"`, `{"retainPolicy":"invalid"}`, `{"retainPolicy":null}`, `{"retainPolicy":false}`,
		`{"enabled":false}`, `{"enabled":false,"existingClaim":""}`} {
		t.Run(raw, func(t *testing.T) {
			instance := newTestInstance("retained", "Retained Agent", "", "gateway-token")
			instance.Spec.Suspended = true
			instance.Spec.Helm.Values["persistence"] = runtime.RawExtension{Raw: []byte(raw)}
			if _, err := buildHelmValues(instance, nil, "example.com", "", nil, ""); err == nil {
				t.Fatal("suspension must not hide invalid persistence values")
			}
		})
	}
}

func TestSuspendedHomeChecksEffectiveChartDefaults(t *testing.T) {
	for _, kind := range []cetirunv1alpha1.AgentType{cetirunv1alpha1.AgentTypeOpenClaw, cetirunv1alpha1.AgentTypeHermes} {
		for _, claim := range []string{"", "existing-home"} {
			t.Run(string(kind)+"/"+claim, func(t *testing.T) {
				instance := newTestInstance("retained", "Retained Agent", "", "gateway-token")
				instance.Spec.Agent.Type, instance.Spec.Suspended, instance.Spec.Model = kind, true, "gpt-5.4"
				chrt, err := loader.Load("../../../cetirun-chart")
				if err != nil {
					t.Fatal(err)
				}
				persistence := chrt.Values["persistence"].(map[string]any)
				persistence["enabled"], persistence["existingClaim"] = false, claim
				values, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
				if err != nil {
					t.Fatal(err)
				}
				applyGatewayValuesForRender(t, instance, values)
				prepared, err := helm.PrepareChart(chrt, values)
				if err != nil {
					t.Fatal(err)
				}
				if err := validateSuspendedHome(prepared.Values); (err != nil) != (claim == "") {
					t.Fatalf("effective persistent HOME check for claim %q: %v", claim, err)
				}
			})
		}
	}
}

func TestConfigHashIncludesSuspendedHomeRetention(t *testing.T) {
	for _, tc := range []struct {
		name        string
		agentType   cetirunv1alpha1.AgentType
		sandbox     string
		invalidates bool
	}{
		{name: "openclaw", agentType: cetirunv1alpha1.AgentTypeOpenClaw, invalidates: true},
		{name: "hermes", agentType: cetirunv1alpha1.AgentTypeHermes, invalidates: true},
		{name: "custom", agentType: cetirunv1alpha1.AgentTypeCustom},
		{name: "sandbox", agentType: cetirunv1alpha1.AgentTypeOpenClaw, sandbox: "standard"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			reconciler := &AgentReconciler{}
			instance := newTestInstance("retained", "Retained Agent", "", "gateway-token")
			instance.Spec.Agent.Type = tc.agentType
			instance.Spec.SandboxRef = tc.sandbox
			active := reconciler.configHash(instance, nil, "secret", "")
			instance.Spec.Suspended = true
			suspended := reconciler.configHash(instance, nil, "secret", "")
			if (suspended != active) != tc.invalidates {
				t.Fatalf("suspended retention cache invalidation = %v, want %v", suspended != active, tc.invalidates)
			}
			instance.Status.Phase = cetirunv1alpha1.PhaseSuspended
			instance.Status.ObservedOperatorHash = suspended
			if current := reconciler.configHash(instance, nil, "secret", ""); current != suspended {
				t.Fatal("recording suspension must not invalidate the settled cache again")
			}
			instance.Spec.Suspended = false
			if resumed := reconciler.configHash(instance, nil, "secret", ""); resumed != active {
				t.Fatal("resume must preserve the existing active configuration hash")
			}
		})
	}
}

func TestInstanceKey(t *testing.T) {
	tests := []struct {
		instanceName string
		want         string
	}{
		{"alice-work", "alice-work"},
		{"bob-exp", "bob-exp"},
	}
	for _, tt := range tests {
		t.Run(tt.instanceName, func(t *testing.T) {
			if got := instanceKey(tt.instanceName); got != tt.want {
				t.Errorf("instanceKey(%q) = %q, want %q", tt.instanceName, got, tt.want)
			}
		})
	}
}

func TestInstanceNamespaceByName(t *testing.T) {
	got := instanceNamespace("alice-work")
	want := "cetirun-alice-work"
	if got != want {
		t.Errorf("instanceNamespace(%q) = %q, want %q", "alice-work", got, want)
	}
}

// TestBuildHelmValues_NotSuspendedOmitsReplicaCount verifies that when
// spec.suspended is false (default), replicaCount is not set by the
// operator, allowing the chart default (1) to apply.
func TestBuildHelmValues_NotSuspendedOmitsReplicaCount(t *testing.T) {
	instance := newTestInstance("grace", "Grace Active", "example-team", "gateway-token")
	// Suspended is false by default (zero value).

	vals, err := buildHelmValues(instance, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatalf("buildHelmValues: %v", err)
	}

	if _, ok := vals["replicaCount"]; ok {
		t.Error("replicaCount should not be set when suspended=false (let chart default apply)")
	}
}

func TestComputeEffectiveSkills(t *testing.T) {
	cases := []struct {
		name   string
		team   *cetirunv1alpha1.Team
		add    []string
		remove []string
		want   []string
	}{
		{
			name: "nil team no overrides",
			want: []string{},
		},
		{
			name: "team skills only",
			team: &cetirunv1alpha1.Team{
				Spec: cetirunv1alpha1.TeamSpec{Skills: []string{"npm:fetch", "@anthropic/fetch"}},
			},
			want: []string{"@anthropic/fetch", "npm:fetch"},
		},
		{
			name: "add without team",
			add:  []string{"npm:matrix"},
			want: []string{"npm:matrix"},
		},
		{
			name: "team + add + remove",
			team: &cetirunv1alpha1.Team{
				Spec: cetirunv1alpha1.TeamSpec{Skills: []string{"@anthropic/fetch", "npm:extra"}},
			},
			add:    []string{"npm:matrix"},
			remove: []string{"npm:extra"},
			want:   []string{"@anthropic/fetch", "npm:matrix"},
		},
		{
			name:   "remove nonexistent is no-op",
			add:    []string{"npm:matrix"},
			remove: []string{"npm:ghost"},
			want:   []string{"npm:matrix"},
		},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got := computeEffectiveSkills(c.team, c.add, c.remove)
			if !reflect.DeepEqual(got, c.want) {
				t.Errorf("computeEffectiveSkills() = %v, want %v", got, c.want)
			}
		})
	}
}

func TestClassifySkills(t *testing.T) {
	npm, hub, err := classifySkills([]string{
		"npm:@openclaw/matrix",
		"@anthropic/fetch",
		"bare-tool",
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(npm) != 1 || npm[0] != "@openclaw/matrix" {
		t.Errorf("unexpected npm: %v", npm)
	}
	if len(hub) != 2 {
		t.Errorf("unexpected clawHub: %v", hub)
	}
	// pvc: prefix is no longer supported
	if _, _, err := classifySkills([]string{"pvc:platform"}); err == nil {
		t.Error("expected error for pvc: prefix")
	}
	// empty npm: package should error
	if _, _, err := classifySkills([]string{"npm:"}); err == nil {
		t.Error("expected error for empty npm: name")
	}
}

func TestBuildHelmValues_WithTeam(t *testing.T) {
	inst := newTestInstance("alice", "Alice", "", "gateway-token")
	// A stale Copilot override must not replace the model configured for the
	// team's Anthropic provider.
	inst.Spec.Model = "gpt-5.4"
	inst.Spec.Helm.Values["secrets"] = runtime.RawExtension{
		Raw: []byte(`{"model":"claude-sonnet-4.5"}`),
	}
	team := &cetirunv1alpha1.Team{
		Spec: cetirunv1alpha1.TeamSpec{
			MemberContext: cetirunv1alpha1.TeamContextSpec{
				Role:        "Platform Engineer",
				Description: []string{"Owns infra layer"},
			},
			Skills: []string{"npm:matrix", "@anthropic/fetch"},
			SkillStorage: &cetirunv1alpha1.SkillStorageSpec{
				ResourceGroup:  "rg-platform",
				StorageAccount: "platformskills",
				ContainerName:  "skills",
			},
		},
	}

	vals, err := buildHelmValues(newTestInstance("alice", "Alice", "", "gateway-token"), team, "example.com", "", nil, "")
	if err != nil {
		t.Fatal(err)
	}

	user := vals["user"].(map[string]interface{})
	if user["role"] != "Platform Engineer" {
		t.Errorf("role = %v, want Platform Engineer", user["role"])
	}
	desc := user["description"].([]interface{})
	if len(desc) != 1 || desc[0] != "Owns infra layer" {
		t.Errorf("description = %v", desc)
	}

	skills := vals["skills"].(map[string]interface{})
	if skills["shared"] != true {
		t.Errorf("skills.shared = %v, want true", skills["shared"])
	}
	if skills["resourceGroup"] != "rg-platform" {
		t.Errorf("skills.resourceGroup = %v", skills["resourceGroup"])
	}
	if skills["storageAccount"] != "platformskills" {
		t.Errorf("skills.storageAccount = %v", skills["storageAccount"])
	}
	if skills["containerName"] != "skills" {
		t.Errorf("skills.containerName = %v", skills["containerName"])
	}
	npmPkgs := skills["npm"].([]interface{})
	if len(npmPkgs) != 1 || npmPkgs[0] != "matrix" {
		t.Errorf("npm = %v", npmPkgs)
	}
	hub := skills["clawHub"].([]interface{})
	if len(hub) != 1 || hub[0] != "@anthropic/fetch" {
		t.Errorf("clawHub = %v", hub)
	}
}

func TestBuildHelmValuesKeepsTeamContextAndSkillsIsolated(t *testing.T) {
	for _, test := range []struct {
		name, role, description, storageAccount, npmSkill, hubSkill string
	}{
		{"platform", "Platform Engineer", "Owns the platform", "platformskills", "npm:platform", "@platform/release"},
		{"research", "Research Engineer", "Owns experimentation", "researchskills", "npm:research", "@research/evaluate"},
	} {
		t.Run(test.name, func(t *testing.T) {
			agent := newTestInstance(test.name, test.name, "", "gateway-token")
			agent.Spec.Team = test.name
			team := &cetirunv1alpha1.Team{
				Spec: cetirunv1alpha1.TeamSpec{
					MemberContext: cetirunv1alpha1.TeamContextSpec{
						Role:        test.role,
						Description: []string{test.description},
					},
					Skills: []string{test.npmSkill, test.hubSkill},
					SkillStorage: &cetirunv1alpha1.SkillStorageSpec{
						ResourceGroup: "rg-" + test.name, StorageAccount: test.storageAccount, ContainerName: "skills",
					},
				},
			}

			values, err := buildHelmValues(agent, team, "example.com", "", nil, "")
			if err != nil {
				t.Fatal(err)
			}
			user := values["user"].(map[string]interface{})
			if user["role"] != test.role || !reflect.DeepEqual(user["description"], []interface{}{test.description}) {
				t.Fatalf("Team context crossed into %s Agent values: %#v", test.name, user)
			}
			skills := values["skills"].(map[string]interface{})
			if skills["storageAccount"] != test.storageAccount ||
				!reflect.DeepEqual(skills["npm"], []interface{}{test.npmSkill[4:]}) ||
				!reflect.DeepEqual(skills["clawHub"], []interface{}{test.hubSkill}) {
				t.Fatalf("Team skills crossed into %s Agent values: %#v", test.name, skills)
			}
		})
	}
}

func TestBuildHelmValues_NilTeam_Unchanged(t *testing.T) {
	inst := newTestInstance("alice", "Alice", "aks", "gateway-token")
	vals, err := buildHelmValues(inst, nil, "example.com", "", nil, "")
	if err != nil {
		t.Fatal(err)
	}
	secrets := vals["secrets"].(map[string]interface{})
	if secrets["provider"] != "openai" {
		t.Errorf("provider = %v, want openai", secrets["provider"])
	}
	user := vals["user"].(map[string]interface{})
	if _, ok := user["role"]; ok {
		t.Error("role should not be set when team is nil")
	}
}

func TestBuildHelmValues_SkillOverrides(t *testing.T) {
	inst := newTestInstance("alice", "Alice", "", "gw")
	inst.Spec.Team = "platform"
	inst.Spec.SkillOverrides = cetirunv1alpha1.SkillOverrideSpec{
		Add:    []string{"npm:extra"},
		Remove: []string{"npm:dropped"},
	}
	team := &cetirunv1alpha1.Team{
		Spec: cetirunv1alpha1.TeamSpec{
			Skills: []string{"npm:dropped", "@anthropic/fetch"},
		},
	}

	vals, err := buildHelmValues(inst, team, "", "", nil, "")
	if err != nil {
		t.Fatal(err)
	}
	skills := vals["skills"].(map[string]interface{})
	npmPkgs := skills["npm"].([]interface{})
	if len(npmPkgs) != 1 || npmPkgs[0] != "extra" {
		t.Errorf("unexpected npm after override: %v", npmPkgs)
	}
	hub := skills["clawHub"].([]interface{})
	if len(hub) != 1 || hub[0] != "@anthropic/fetch" {
		t.Errorf("unexpected clawHub after override: %v", hub)
	}
}

// TestBuildHelmValues_WithTeam_Hermes verifies that Team context
// and skills propagate into helm values even when the instance uses agentType=hermes.
// The chart consumes these values agent-agnostically (USER.md / TEAM.md / skills.external_dirs),
// so the operator must not branch on agentType when applying team data.
func TestBuildHelmValues_WithTeam_Hermes(t *testing.T) {
	inst := newTestInstance("bob", "Bob", "", "gateway-token")
	inst.Spec.Agent.Type = cetirunv1alpha1.AgentTypeHermes
	team := &cetirunv1alpha1.Team{
		Spec: cetirunv1alpha1.TeamSpec{
			MemberContext: cetirunv1alpha1.TeamContextSpec{
				Role:        "SRE",
				Description: []string{"On-call rotation B", "Owns ingest pipeline"},
			},
			Skills: []string{"npm:matrix"},
			SkillStorage: &cetirunv1alpha1.SkillStorageSpec{
				ResourceGroup:  "rg-shared",
				StorageAccount: "sharedskills",
				ContainerName:  "skills",
				MountPath:      "/home/vibe/.aks/skills",
			},
		},
	}

	vals, err := buildHelmValues(inst, team, "example.com", "", nil, "")
	if err != nil {
		t.Fatal(err)
	}

	if vals["agentType"] != string(cetirunv1alpha1.AgentTypeHermes) {
		t.Errorf("agentType = %v, want hermes", vals["agentType"])
	}

	user := vals["user"].(map[string]interface{})
	if user["role"] != "SRE" {
		t.Errorf("role = %v, want SRE", user["role"])
	}
	desc := user["description"].([]interface{})
	if len(desc) != 2 || desc[0] != "On-call rotation B" {
		t.Errorf("description = %v", desc)
	}

	skills := vals["skills"].(map[string]interface{})
	if skills["shared"] != true {
		t.Errorf("skills.shared = %v, want true", skills["shared"])
	}
	if skills["storageAccount"] != "sharedskills" {
		t.Errorf("storageAccount = %v", skills["storageAccount"])
	}
	if skills["mountPath"] != "/home/vibe/.aks/skills" {
		t.Errorf("mountPath = %v", skills["mountPath"])
	}
	npmPkgs := skills["npm"].([]interface{})
	if len(npmPkgs) != 1 || npmPkgs[0] != "matrix" {
		t.Errorf("npm = %v", npmPkgs)
	}

	secrets := vals["secrets"].(map[string]interface{})
	if secrets["provider"] != "openai" {
		t.Errorf("provider = %v, want openai", secrets["provider"])
	}
}

func TestBuildVirtualService_NativeOrigins(t *testing.T) {
	for _, typ := range []cetirunv1alpha1.AgentType{cetirunv1alpha1.AgentTypeOpenClaw, cetirunv1alpha1.AgentTypeHermes} {
		t.Run(string(typ), func(t *testing.T) {
			instance := newTestInstance("alice", "Alice", "example-team", "gateway-token")
			instance.Spec.Agent.Type = typ
			instance.Spec.Agent.Port = nil
			vs := buildVirtualService(instance, "apps.example.com", DefaultIstioGateway)
			if vs == nil || !reflect.DeepEqual(vs.Spec.Hosts, []string{"alice-01234567-89ab-cdef-0123-456789abcdef.apps.example.com"}) {
				t.Fatal("native routes lost the UID-bound host")
			}
			ports := map[string]uint32{"cetirun-instance-auth-start": 8080, "cetirun-instance-auth-callback": 8080,
				"cetirun-instance-desktop": novncPort, "cetirun-instance-terminal": ttydPort}
			if typ == cetirunv1alpha1.AgentTypeHermes {
				ports["cetirun-instance-hermes-api"], ports["cetirun-instance-hermes-health"], ports["cetirun-instance-root"] = hermesAPIPort, hermesAPIPort, hermesWebappPort
			} else {
				ports["cetirun-instance-openclaw-ws"], ports["cetirun-instance-root"] = openclawPort, openclawPort
			}
			if len(vs.Spec.Http) != len(ports) {
				t.Fatalf("unexpected routes: %d", len(vs.Spec.Http))
			}
			seen := map[string]bool{}
			for _, route := range vs.Spec.Http {
				port, exists := ports[route.Name]
				if !exists || seen[route.Name] || len(route.Route) != 1 || route.Route[0].Destination.Port.Number != port || route.Redirect != nil {
					t.Fatalf("route lost its stable name, destination or direct forwarding: %s", route.Name)
				}
				seen[route.Name] = true
				if route.Name == "cetirun-instance-openclaw-ws" && (route.Match[0].Uri.GetExact() != "/" || route.Match[0].Headers["upgrade"].GetExact() != "websocket") {
					t.Fatal("WebSocket root changed")
				}
				for _, match := range route.Match {
					if strings.Contains(match.Uri.GetExact()+match.Uri.GetPrefix(), "/ui/") {
						t.Fatal("legacy path route retained")
					}
				}
			}
			if vs.Spec.Http[len(vs.Spec.Http)-1].Match[0].Uri.GetPrefix() != "/" {
				t.Fatal("root catch-all must be last")
			}
		})
	}
}

func TestAccessURLBoundToFullUID(t *testing.T) {
	instance := newTestInstance("alice", "Alice", "", "")
	first := accessURLForAgent(instance.Name, instance.UID, "apps.example.com")
	if first != "https://alice-01234567-89ab-cdef-0123-456789abcdef.apps.example.com/" {
		t.Fatalf("unexpected root: %s", first)
	}
	instance.UID = "00000000-0000-4000-8000-000000000001"
	if first == accessURLForAgent(instance.Name, instance.UID, "apps.example.com") {
		t.Fatal("recreated instance reused browser origin")
	}
	instance.UID = "invalid"
	if accessURLForAgent(instance.Name, instance.UID, "apps.example.com") != "" || buildVirtualService(instance, "apps.example.com", DefaultIstioGateway) != nil {
		t.Fatal("invalid UID received an origin")
	}
}
