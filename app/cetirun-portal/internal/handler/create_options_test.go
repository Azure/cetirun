// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/config"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	corev1 "k8s.io/api/core/v1"
	storagev1 "k8s.io/api/storage/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestCustomCreateRequiresPublishedImageApproval(t *testing.T) {
	for _, tc := range []struct {
		name   string
		images []string
		image  string
		code   string
	}{
		{"unknown approvals", nil, managementImage, "custom_images_unknown"},
		{"no approved images", []string{}, managementImage, "custom_image_not_approved"},
		{"different digest", []string{replacementImage}, managementImage, "custom_image_not_approved"},
		{"tag reference", []string{managementImage}, "registry.example.com/team/assistant:latest", "custom_image_not_approved"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cm := catalogConfigMap("gpt-6")
			var catalog api.AIGatewayCatalog
			if err := json.Unmarshal([]byte(cm.Data[api.AIGatewayCatalogKey]), &catalog); err != nil {
				t.Fatal(err)
			}
			catalog.CustomImages = tc.images
			raw, err := json.Marshal(catalog)
			if err != nil {
				t.Fatal(err)
			}
			cm.Data[api.AIGatewayCatalogKey] = string(raw)
			w, fc := createAgent(t, gatewayConfig(), `{"instanceName":"research","agent":{"type":"custom","image":"`+tc.image+`"}}`, cm)
			if w.Code < 400 || errorCode(t, w) != tc.code {
				t.Fatalf("unapproved create: %d %s", w.Code, w.Body.String())
			}
			assertNoCreationWrites(t, fc)
			h := &InstanceHandler{Kube: kube.NewClient(fc), Config: gatewayConfig()}
			options := readCreateOptions(t, h, "")
			if !reflect.DeepEqual(options.Gateway.CustomImages, tc.images) {
				t.Fatalf("form approvals = %#v, want %#v", options.Gateway.CustomImages, tc.images)
			}
		})
	}
}

func creationPolicy() (*api.Team, *api.AgentPolicy) {
	team := gatewayTeam("policy-team")
	team.Spec.AgentPolicyRef = "hermes-policy"
	team.Spec.SandboxRefs = []string{"test-sandbox"}
	team.Spec.DefaultSandboxRef = "test-sandbox"
	policy := &api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "hermes-policy"}, Spec: api.AgentPolicySpec{
		Harnesses: api.AgentPolicyHarnesses{Allowed: []api.AgentType{api.AgentTypeHermes}},
		ModelAccess: api.AgentPolicyModelAccess{SharedModels: api.AgentPolicySharedModelsAccess{Allowed: []string{"gpt-6-mini"}},
			GatewayBudget: &api.AgentPolicyGatewayBudget{DefaultMonthlyUSD: "10", MaxMonthlyUSD: "20"}},
	}}
	return team, policy
}

func creationPolicyHandler(team *api.Team, policy *api.AgentPolicy) (*InstanceHandler, client.Client) {
	objs := []client.Object{team, policy, catalogConfigMap("gpt-6", "gpt-6-mini")}
	if team != nil && strings.TrimSpace(team.Spec.DefaultSandboxRef) != "" {
		objs = append(objs, &api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: strings.TrimSpace(team.Spec.DefaultSandboxRef)}})
	}
	fc := newFakeClient(objs...)
	cfg := gatewayConfig()
	cfg.AllowedAgentTypes = []string{"hermes", "openclaw", "custom"}
	cfg.AgentIdentityEnabled = true
	cfg.SandboxRuntimes = map[string]config.SandboxRuntime{
		"hermes":   {ChartVersion: "1.2.3", Image: "registry.example.com/hermes@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", Port: 8642},
		"openclaw": {ChartVersion: "1.2.3", Image: "registry.example.com/openclaw@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", Port: 18789},
	}
	return &InstanceHandler{Kube: kube.NewClient(fc), Config: cfg}, fc
}

func readCreateOptions(t *testing.T, h *InstanceHandler, team string) CreateOptionsResponse {
	t.Helper()
	r := managementRequest(http.MethodGet, "")
	r.URL.Path = "/api/v1/instance/create-options"
	r.URL.RawQuery = "team=" + team
	w := httptest.NewRecorder()
	h.GetCreateOptions(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("options: %d %s", w.Code, w.Body.String())
	}
	if w.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("options must not be cached")
	}
	var options CreateOptionsResponse
	if err := json.Unmarshal(w.Body.Bytes(), &options); err != nil {
		t.Fatal(err)
	}
	return options
}

func TestCreationOptionsProjectPolicyAndRecheckBeforeWrite(t *testing.T) {
	team, policy := creationPolicy()
	h, fc := creationPolicyHandler(team, policy)
	options := readCreateOptions(t, h, team.Name)
	if options.PolicyName != policy.Name || options.Blocked != nil || !slices.Equal(options.AllowedAgentTypes, []api.AgentType{api.AgentTypeHermes}) ||
		len(options.Gateway.SharedModels) != 1 || options.Gateway.SharedModels[0].Name != "gpt-6-mini" || options.Gateway.GitHubCopilot || options.AgentIdentity.Allowed {
		t.Fatalf("unexpected options: %+v", options)
	}
	// The page has already loaded. Revoke Hermes before POST; no write may occur,
	// including the optional native Secrets that would otherwise precede Agent creation.
	current, err := h.Kube.GetAgentPolicy(context.Background(), policy.Name)
	if err != nil {
		t.Fatal(err)
	}
	current.Spec.Harnesses.Allowed = []api.AgentType{api.AgentTypeOpenClaw}
	if err := fc.Update(context.Background(), current); err != nil {
		t.Fatal(err)
	}
	w := httptest.NewRecorder()
	h.CreateInstance(w, managementRequest(http.MethodPost, `{"instanceName":"research","agent":{"type":"hermes"},"team":"policy-team","gatewayToken":"synthetic-token"}`))
	if w.Code != http.StatusForbidden || errorCode(t, w) != "agent_type_not_allowed" {
		t.Fatalf("stale policy: %d %s", w.Code, w.Body.String())
	}
	assertNoCreationWrites(t, fc)
}

func assertNoCreationWrites(t *testing.T, fc client.Client) {
	t.Helper()
	for _, list := range []client.ObjectList{&api.AgentList{}, &corev1.SecretList{}, &corev1.NamespaceList{}} {
		if err := fc.List(context.Background(), list); err != nil {
			t.Fatal(err)
		}
		encoded, err := json.Marshal(list)
		if err != nil {
			t.Fatal(err)
		}
		var data struct {
			Items []json.RawMessage `json:"items"`
		}
		if err := json.Unmarshal(encoded, &data); err != nil {
			t.Fatal(err)
		}
		if len(data.Items) != 0 {
			t.Fatalf("rejected creation wrote %T", list)
		}
	}
}

func TestCreateRejectsPolicyViolationsWithoutWrites(t *testing.T) {
	cases := []struct {
		name, body, code string
		change           func(*InstanceHandler, *api.Team, *api.AgentPolicy)
	}{
		{name: "harness", body: `"agent":{"type":"openclaw"}`, code: "agent_type_not_allowed"},
		{name: "custom", body: `"agent":{"type":"custom","image":"registry.example.com/test:1"}`, code: "agent_type_not_allowed"},
		{name: "copilot", body: `"agent":{"type":"hermes"},"modelAccess":{"githubCopilot":true}`, code: "invalid_model_access"},
		{name: "default model", body: `"agent":{"type":"hermes"},"model":"gpt-6"`, code: "model_not_allowed"},
		{name: "copilot default", body: `"agent":{"type":"hermes"},"model":"github-copilot/gpt-6"`, code: "model_not_allowed"},
		{name: "no model source", body: `"agent":{"type":"hermes"},"modelAccess":{"sharedModels":false,"githubCopilot":false}`, code: "invalid_model_access"},
		{name: "identity", body: `"agent":{"type":"hermes"},"agentIdentityEnabled":true`, code: "policy_identity_not_allowed"},
		{name: "skills", body: `"agent":{"type":"hermes"}`, code: "policy_skills_conflict", change: func(_ *InstanceHandler, t *api.Team, _ *api.AgentPolicy) { t.Spec.Skills = []string{"npm:unapproved"} }},
		{name: "missing budget", body: `"agent":{"type":"hermes"}`, code: "invalid_policy", change: func(_ *InstanceHandler, _ *api.Team, p *api.AgentPolicy) { p.Spec.ModelAccess.GatewayBudget = nil }},
		{name: "disabled gateway", body: `"agent":{"type":"hermes"}`, code: "gateway_required", change: func(h *InstanceHandler, _ *api.Team, _ *api.AgentPolicy) { h.Config.AIGatewayEnabled = false }},
		{name: "empty intersection", body: `"agent":{"type":"openclaw"}`, code: "agent_type_not_allowed", change: func(h *InstanceHandler, _ *api.Team, _ *api.AgentPolicy) {
			h.Config.AllowedAgentTypes = []string{"openclaw"}
		}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			team, policy := creationPolicy()
			h, _ := creationPolicyHandler(team, policy)
			if tc.change != nil {
				tc.change(h, team, policy)
			}
			fc := newFakeClient(team, policy, &api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: "test-sandbox"}}, catalogConfigMap("gpt-6", "gpt-6-mini"))
			h.Kube = kube.NewClient(fc)
			w := httptest.NewRecorder()
			h.CreateInstance(w, managementRequest(http.MethodPost, `{"instanceName":"research","team":"policy-team",`+tc.body+`}`))
			if w.Code < 400 || errorCode(t, w) != tc.code {
				t.Fatalf("status %d %s", w.Code, w.Body.String())
			}
			assertNoCreationWrites(t, fc)
		})
	}
}

func TestCreatePersistsEffectiveModelDefaultsAndPolicyBinding(t *testing.T) {
	for _, body := range []string{``, `,"modelAccess":{}`, `,"modelAccess":{"sharedModels":true}`, `,"model":"gpt-6-mini"`} {
		t.Run(body, func(t *testing.T) {
			team, policy := creationPolicy()
			h, fc := creationPolicyHandler(team, policy)
			w := httptest.NewRecorder()
			h.CreateInstance(w, managementRequest(http.MethodPost, `{"instanceName":"research","agent":{"type":"hermes"},"team":"policy-team"`+body+`}`))
			if w.Code != http.StatusCreated {
				t.Fatalf("create: %d %s", w.Code, w.Body.String())
			}
			agent := &api.Agent{}
			if err := fc.Get(context.Background(), client.ObjectKey{Name: "alice-research"}, agent); err != nil {
				t.Fatal(err)
			}
			if agent.Spec.SandboxRef != "test-sandbox" || agent.Spec.Team != team.Name || agent.Spec.ModelAccess == nil || agent.Spec.ModelAccess.SharedModels == nil || agent.Spec.ModelAccess.GitHubCopilot == nil || !*agent.Spec.ModelAccess.SharedModels || *agent.Spec.ModelAccess.GitHubCopilot || agent.Spec.ModelAccess.MonthlyBudgetUSD != "" {
				t.Fatalf("invalid persisted defaults: %+v", agent.Spec)
			}
		})
	}
}

func TestCreateCustomSandboxModelSelection(t *testing.T) {
	tests := []struct {
		name, fields, code       string
		status                   int
		shared, copilot, unknown bool
		change                   func(*api.AgentPolicy)
	}{
		{name: "policy defaults", status: http.StatusCreated, shared: true},
		{name: "explicit shared", fields: `,"modelAccess":{"sharedModels":true,"githubCopilot":false}`, status: http.StatusCreated, shared: true},
		{name: "allowed default model", fields: `,"model":"gpt-6-mini"`, status: http.StatusCreated, shared: true},
		{name: "copilot only", status: http.StatusCreated, copilot: true, change: func(p *api.AgentPolicy) {
			p.Spec.ModelAccess.SharedModels.Allowed = nil
			p.Spec.ModelAccess.Copilot.Allowed = true
		}},
		{name: "owner disables shared", fields: `,"modelAccess":{"sharedModels":false,"githubCopilot":true}`, status: http.StatusCreated, copilot: true, change: func(p *api.AgentPolicy) {
			p.Spec.ModelAccess.Copilot.Allowed = true
		}},
		{name: "forbidden copilot", fields: `,"modelAccess":{"githubCopilot":true}`, status: http.StatusBadRequest, code: "invalid_model_access"},
		{name: "forbidden default model", fields: `,"model":"gpt-6"`, status: http.StatusForbidden, code: "model_not_allowed"},
		{name: "no requested source", fields: `,"modelAccess":{"sharedModels":false,"githubCopilot":false}`, status: http.StatusBadRequest, code: "invalid_model_access"},
		{name: "no permitted source", status: http.StatusConflict, code: "no_model_source", change: func(p *api.AgentPolicy) {
			p.Spec.ModelAccess.SharedModels.Allowed = []string{"unavailable-model"}
		}},
		{name: "unknown catalog", status: http.StatusServiceUnavailable, code: "model_sources_unknown", unknown: true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			team, policy := creationPolicy()
			policy.Spec.Harnesses.Allowed = []api.AgentType{api.AgentTypeCustom}
			if tt.change != nil {
				tt.change(policy)
			}
			h, fc := creationPolicyHandler(team, policy)
			if tt.unknown {
				if err := fc.Delete(context.Background(), catalogConfigMap("gpt-6", "gpt-6-mini")); err != nil {
					t.Fatal(err)
				}
			}
			w := httptest.NewRecorder()
			body := `{"instanceName":"research","agent":{"type":"custom","image":"` + managementImage + `","username":"assistant"},"team":"policy-team"` + tt.fields + `}`
			h.CreateInstance(w, managementRequest(http.MethodPost, body))
			if w.Code != tt.status {
				t.Fatalf("create: %d %s, want %d", w.Code, w.Body.String(), tt.status)
			}
			if tt.status != http.StatusCreated {
				if code := errorCode(t, w); code != tt.code {
					t.Fatalf("error %q, want %q", code, tt.code)
				}
				assertNoCreationWrites(t, fc)
				return
			}
			agent := &api.Agent{}
			if err := fc.Get(context.Background(), client.ObjectKey{Name: "alice-research"}, agent); err != nil {
				t.Fatal(err)
			}
			selection := agent.Spec.ModelAccess
			if agent.Spec.SandboxRef != "test-sandbox" || selection == nil || selection.SharedModels == nil ||
				selection.GitHubCopilot == nil || *selection.SharedModels != tt.shared ||
				*selection.GitHubCopilot != tt.copilot || selection.MonthlyBudgetUSD != "" {
				t.Fatalf("model selection was not recorded explicitly: %+v", agent.Spec)
			}
		})
	}
}

func TestCreationIdentityRequiredAndAvailable(t *testing.T) {
	team, policy := creationPolicy()
	policy.Spec.AgentIdentity = api.AgentPolicyAgentIdentity{Allowed: true, Required: true, CredentialServices: []string{"azure-resource-manager"}}
	h, fc := creationPolicyHandler(team, policy)
	options := readCreateOptions(t, h, team.Name)
	if !options.AgentIdentity.Required || !options.AgentIdentity.Allowed || options.Blocked != nil {
		t.Fatalf("identity options: %+v", options)
	}
	w := httptest.NewRecorder()
	h.CreateInstance(w, managementRequest(http.MethodPost, `{"instanceName":"research","agent":{"type":"hermes"},"team":"policy-team"}`))
	if w.Code != http.StatusForbidden || errorCode(t, w) != "policy_identity_required" {
		t.Fatalf("required: %d %s", w.Code, w.Body.String())
	}
	assertNoCreationWrites(t, fc)
	w = httptest.NewRecorder()
	h.CreateInstance(w, managementRequest(http.MethodPost, `{"instanceName":"research","agent":{"type":"hermes"},"team":"policy-team","agentIdentityEnabled":true}`))
	if w.Code != http.StatusCreated {
		t.Fatalf("identity: %d %s", w.Code, w.Body.String())
	}
	// A required identity cannot be offered when the capability or owner is absent.
	h.Config.AgentIdentityEnabled = false
	if o := readCreateOptions(t, h, team.Name); o.Blocked == nil || o.AgentIdentity.Allowed {
		t.Fatalf("disabled identity: %+v", o)
	}
	h.Config.AgentIdentityEnabled = true
	r := withClaims(httptest.NewRequest(http.MethodGet, "/api/v1/instance/create-options?team=policy-team", nil), "alice", "Alice", "alice@example.com")
	w = httptest.NewRecorder()
	h.GetCreateOptions(w, r)
	var o CreateOptionsResponse
	_ = json.Unmarshal(w.Body.Bytes(), &o)
	if o.Blocked == nil || o.AgentIdentity.Allowed {
		t.Fatalf("unverified owner: %s", w.Body.String())
	}
}

func TestCreationOptionsDependenciesFailClosed(t *testing.T) {
	for _, kind := range []string{"missing policy", "read failure", "deleting policy", "partial binding", "no deployment harness"} {
		t.Run(kind, func(t *testing.T) {
			team, policy := creationPolicy()
			h, _ := creationPolicyHandler(team, policy)
			switch kind {
			case "missing policy":
				team.Spec.AgentPolicyRef = "missing"
			case "deleting policy":
				now := metav1.Now()
				policy.DeletionTimestamp = &now
				policy.Finalizers = []string{"example.com/test"}
			case "partial binding":
				team.Spec.DefaultSandboxRef = ""
			case "no deployment harness":
				h.Config.AllowedAgentTypes = []string{}
			}
			fc := newFakeClient(team, policy, catalogConfigMap("gpt-6-mini"))
			if kind == "read failure" {
				fc = interceptor.NewClient(fc.(client.WithWatch), interceptor.Funcs{Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
					if _, ok := obj.(*api.AgentPolicy); ok {
						return errors.New("synthetic dependency outage")
					}
					return c.Get(ctx, key, obj, opts...)
				}})
			}
			h.Kube = kube.NewClient(fc)
			w := httptest.NewRecorder()
			h.GetCreateOptions(w, managementOptionsRequest())
			if w.Code == http.StatusOK {
				var o CreateOptionsResponse
				_ = json.Unmarshal(w.Body.Bytes(), &o)
				if o.Blocked == nil {
					t.Fatalf("failure fell back: %s", w.Body.String())
				}
			}
			w = httptest.NewRecorder()
			h.CreateInstance(w, managementRequest(http.MethodPost, `{"instanceName":"research","agent":{"type":"hermes"},"team":"policy-team"}`))
			if w.Code < 400 {
				t.Fatalf("failure allowed creation: %d", w.Code)
			}
			assertNoCreationWrites(t, fc)
		})
	}
	h, _ := creationPolicyHandler(creationPolicy())
	w := httptest.NewRecorder()
	h.GetCreateOptions(w, httptest.NewRequest(http.MethodGet, "/api/v1/instance/create-options?team=policy-team", nil))
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("anonymous: %d", w.Code)
	}
}

func managementOptionsRequest() *http.Request {
	r := managementRequest(http.MethodGet, "")
	r.URL.Path = "/api/v1/instance/create-options"
	r.URL.RawQuery = "team=policy-team"
	return r
}

func TestRegistryCreationRetryRechecksPolicy(t *testing.T) {
	failing := true
	h, fc := registryHandler(t, &failing)
	original := createdPartialRegistryForPolicy(t, h)
	team, policy := creationPolicy()
	team.Name = "aks"
	policy.Spec.Harnesses.Allowed = []api.AgentType{api.AgentTypeOpenClaw}
	existing, err := h.Kube.GetTeam(context.Background(), "aks")
	if err != nil {
		t.Fatal(err)
	}
	existing.Spec = team.Spec
	if err := fc.Update(context.Background(), existing); err != nil {
		t.Fatal(err)
	}
	if err := fc.Create(context.Background(), policy); err != nil {
		t.Fatal(err)
	}
	if err := fc.Create(context.Background(), &api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: "test-sandbox"}}); err != nil {
		t.Fatal(err)
	}
	replaceTestCatalog(t, fc, catalogConfigMap("gpt-6-mini"))
	h.Config.AIGatewayEnabled = true
	h.Config.AIGatewayCatalogNamespace = "cetirun-system"
	failing = false
	w := httptest.NewRecorder()
	h.CreateInstance(w, registryRequest(http.MethodPost, registryCreateBody, nil))
	if w.Code != http.StatusForbidden || errorCode(t, w) != "agent_type_not_allowed" {
		t.Fatalf("retry: %d %s", w.Code, w.Body.String())
	}
	current, err := h.Kube.GetInstanceByName(context.Background(), original.Name)
	if err != nil {
		t.Fatal(err)
	}
	if h.Kube.RegistryAuthConfigured(context.Background(), current) {
		t.Fatal("retry wrote credentials after policy revoked harness")
	}
}

func createdPartialRegistryForPolicy(t *testing.T, h *InstanceHandler) *api.Agent {
	t.Helper()
	w := httptest.NewRecorder()
	h.CreateInstance(w, registryRequest(http.MethodPost, registryCreateBody, nil))
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("partial create: %d", w.Code)
	}
	a, err := h.Kube.GetInstanceByName(context.Background(), "alice-research")
	if err != nil {
		t.Fatal(err)
	}
	return a
}

func TestRegistryRetryValidatesPersistedSourcesRatherThanNewDefaults(t *testing.T) {
	failing := true
	h, fc := registryHandler(t, &failing)
	team, policy := creationPolicy()
	team.Name = "aks"
	policy.Spec.ModelAccess.Copilot.Allowed = true
	existingTeam, err := h.Kube.GetTeam(context.Background(), "aks")
	if err != nil {
		t.Fatal(err)
	}
	existingTeam.Spec = team.Spec
	if err := fc.Update(context.Background(), existingTeam); err != nil {
		t.Fatal(err)
	}
	if err := fc.Create(context.Background(), policy); err != nil {
		t.Fatal(err)
	}
	if err := fc.Create(context.Background(), &api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: "test-sandbox"}}); err != nil {
		t.Fatal(err)
	}
	replaceTestCatalog(t, fc, catalogConfigMap("gpt-6-mini"))
	h.Config.AIGatewayEnabled = true
	h.Config.AIGatewayCatalogNamespace = "cetirun-system"
	configured, _ := creationPolicyHandler(team, policy)
	h.Config.SandboxRuntimes = configured.Config.SandboxRuntimes
	original := createdPartialRegistryForPolicy(t, h)
	if !original.Spec.GitHubCopilotEnabled() {
		t.Fatal("fixture must persist Copilot on")
	}
	currentPolicy, err := h.Kube.GetAgentPolicy(context.Background(), policy.Name)
	if err != nil {
		t.Fatal(err)
	}
	currentPolicy.Spec.ModelAccess.Copilot.Allowed = false
	if err := fc.Update(context.Background(), currentPolicy); err != nil {
		t.Fatal(err)
	}
	failing = false
	w := httptest.NewRecorder()
	h.CreateInstance(w, registryRequest(http.MethodPost, registryCreateBody, nil))
	if w.Code != http.StatusBadRequest || errorCode(t, w) != "invalid_model_access" {
		t.Fatalf("persisted-source retry: %d %s", w.Code, w.Body.String())
	}
	if h.Kube.RegistryAuthConfigured(context.Background(), original) {
		t.Fatal("retry wrote credentials for a now-forbidden persisted source")
	}
}

func platformConfigObjects(poolType, poolRuntimeClass string) []client.Object {
	platformJSON := `{
		"version": "v2",
		"registrations": {},
		"platforms": {},
		"pools": {
			"named-pool-a": {
				"type": "` + poolType + `",
				"registration": {
					"Capabilities": {
						"profile": "native-single-start",
						"runtimeClassName": "` + poolRuntimeClass + `",
						"revision": "rev-a",
						"hostResourceLimits": true,
						"perContainerResourceLimits": true,
						"requirePerContainerResourceLimits": true,
						"readOnlyRootFilesystem": true,
						"homeAccessModes": ["ReadWriteOncePod"],
						"ipFamilies": ["IPv4"],
						"protocols": ["TCP", "UDP"],
						"guestExternalNetwork": true,
						"denyPrecedence": true,
						"nodeTraffic": true,
						"dnsIPRestrictions": true,
						"authenticatedIngress": true,
						"disabledIngress": true,
						"skillsStorage": false
					},
					"Available": true
				},
				"platform": {
					"adapter": {"name": "cilium", "revision": "1.20.5", "available": true},
					"topology": {
						"revision": "top-a", "managedPeersComplete": true,
						"podCIDRs": ["10.83.0.0/16"], "serviceCIDRs": ["10.84.0.0/16"], "nodeCIDRs": ["10.81.0.0/16"],
						"managementCIDRs": ["10.90.1.0/24"], "metadataCIDRs": ["169.254.169.254/32"],
						"dnsResolverIPs": ["10.84.0.10"],
						"dns": [{"name": "kube-dns", "namespace": "kube-system", "uid": "dns-uid", "ips": ["10.84.0.10"]}],
						"gateway": [{"peer": {"name": "gw", "namespace": "cetirun-system", "uid": "gw-uid", "ips": ["10.84.1.10"]}, "ports": [{"port": 4000, "protocol": "TCP"}]}],
						"ingress": [{"peer": {"name": "ing", "namespace": "aks-istio-ingress", "uid": "ing-uid", "ips": ["10.84.1.20"]}, "ports": [{"port": 8080, "protocol": "TCP"}]}]
					}
				},
				"allowedHomeStorageClasses": ["nfs-site-a"]
			}
		},
		"runtimeClasses": {
			"` + poolRuntimeClass + `": {"UID": "rc-a-uid", "Handler": "runc"}
		},
		"storageClasses": {
			"nfs-site-a": {"UID": "sc-a-uid", "Provisioner": "nfs.csi.k8s.io"}
		}
	}`
	return []client.Object{
		&corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Name: "sandbox-platform", Namespace: "cetirun-system", UID: "platform-v2-uid", ResourceVersion: "1"},
			Data:       map[string]string{"platform.json": platformJSON},
		},
		&storagev1.StorageClass{
			ObjectMeta:  metav1.ObjectMeta{Name: "nfs-site-a", UID: "sc-a-uid", ResourceVersion: "1"},
			Provisioner: "nfs.csi.k8s.io", AllowVolumeExpansion: ptr.To(false),
		},
	}
}

func TestCreateOptionsKataLessVsMixedCluster(t *testing.T) {
	sandboxTeam, policy := creationPolicy()
	legacyTeam := gatewayTeam("legacy-team")

	t.Run("kata-less cluster requires Sandbox Team even when a named Kata pool uses another RuntimeClass", func(t *testing.T) {
		for _, poolSpec := range []struct {
			name, kind, rc string
		}{
			{"flex container pool only", "container", "flex-site-a"},
			{"named kata pool with custom RuntimeClass", "kata", "custom-kata-pool"},
		} {
			t.Run(poolSpec.name, func(t *testing.T) {
				h, _ := creationPolicyHandler(sandboxTeam, policy)
				h.Config.StandardRuntimeDisabled = true
				h.Config.SandboxStoragePlatformNamespace = "cetirun-system"
				h.Config.SandboxStoragePlatformConfigMapName = "sandbox-platform"
				objects := append(
					[]client.Object{
						sandboxTeam.DeepCopy(), legacyTeam.DeepCopy(), policy.DeepCopy(),
						&api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: "test-sandbox"}},
						catalogConfigMap("gpt-6", "gpt-6-mini"),
					},
					platformConfigObjects(poolSpec.kind, poolSpec.rc)...,
				)
				fc := newFakeClient(objects...)
				h.Kube = kube.NewClient(fc)

				// Without a Team: blocked with sandbox_team_required and sandboxRequired=true.
				noTeamOpts := readCreateOptions(t, h, "")
				if !noTeamOpts.SandboxRequired || noTeamOpts.Blocked == nil || noTeamOpts.Blocked.Code != "sandbox_team_required" {
					t.Fatalf("expected sandbox_team_required without Team, got %+v", noTeamOpts)
				}

				// Legacy Team without Sandbox: also blocked with sandbox_team_required.
				legacyOpts := readCreateOptions(t, h, legacyTeam.Name)
				if !legacyOpts.SandboxRequired || legacyOpts.Blocked == nil || legacyOpts.Blocked.Code != "sandbox_team_required" {
					t.Fatalf("expected sandbox_team_required for legacy Team, got %+v", legacyOpts)
				}

				// Direct POST without Team or with legacy Team is rejected with 0 writes.
				for _, payload := range []string{
					`{"instanceName":"research","agent":{"type":"hermes"}}`,
					`{"instanceName":"research","team":"legacy-team","agent":{"type":"hermes"}}`,
				} {
					w := httptest.NewRecorder()
					h.CreateInstance(w, managementRequest(http.MethodPost, payload))
					if w.Code != http.StatusConflict || errorCode(t, w) != "sandbox_team_required" {
						t.Fatalf("expected 409 sandbox_team_required for %s, got %d %s", payload, w.Code, w.Body.String())
					}
				}
				assertNoCreationWrites(t, fc)

				// Sandbox Team: unblocked, keeps sandboxRequired=true, and creates Sandbox Agent cleanly.
				sandboxOpts := readCreateOptions(t, h, sandboxTeam.Name)
				if !sandboxOpts.SandboxRequired || sandboxOpts.Blocked != nil {
					t.Fatalf("expected Sandbox Team options to be unblocked with sandboxRequired=true, got %+v", sandboxOpts)
				}
				w := httptest.NewRecorder()
				h.CreateInstance(w, managementRequest(http.MethodPost, `{"instanceName":"research","team":"policy-team","agent":{"type":"hermes"}}`))
				if w.Code != http.StatusCreated {
					t.Fatalf("Sandbox Team create failed: %d %s", w.Code, w.Body.String())
				}
			})
		}
	})

	t.Run("AKS cluster with standard runtime enabled and Flex-only Sandbox catalog preserves standard Agent creation", func(t *testing.T) {
		for _, flexCatalogRegistered := range []bool{false, true} {
			t.Run("flexCatalog="+map[bool]string{false: "absent", true: "container-only"}[flexCatalogRegistered], func(t *testing.T) {
				h, _ := creationPolicyHandler(sandboxTeam, policy)
				objects := []client.Object{sandboxTeam.DeepCopy(), legacyTeam.DeepCopy(), policy.DeepCopy(), catalogConfigMap("gpt-6", "gpt-6-mini")}
				if flexCatalogRegistered {
					h.Config.SandboxStoragePlatformNamespace = "cetirun-system"
					h.Config.SandboxStoragePlatformConfigMapName = "sandbox-platform"
					objects = append(objects, platformConfigObjects("container", "flex-site-a")...)
				}
				fc := newFakeClient(objects...)
				h.Kube = kube.NewClient(fc)

				noTeamOpts := readCreateOptions(t, h, "")
				if noTeamOpts.SandboxRequired || noTeamOpts.Blocked != nil {
					t.Fatalf("expected unblocked standard Kata options, got %+v", noTeamOpts)
				}
				legacyOpts := readCreateOptions(t, h, legacyTeam.Name)
				if legacyOpts.SandboxRequired || legacyOpts.Blocked != nil {
					t.Fatalf("expected unblocked legacy Team options, got %+v", legacyOpts)
				}

				// Standard non-Team Agent creation succeeds even when platform.json registers only Flex container Sandboxes.
				w := httptest.NewRecorder()
				h.CreateInstance(w, managementRequest(http.MethodPost, `{"instanceName":"standard","agent":{"type":"hermes"}}`))
				if w.Code != http.StatusCreated {
					t.Fatalf("standard Agent create failed: %d %s", w.Code, w.Body.String())
				}

				// ListTeams projects sandboxConfigured accurately and excludes incomplete or deleting Teams.
				incompleteTeam := gatewayTeam("incomplete-team")
				incompleteTeam.Spec.SandboxRefs = []string{"test-sandbox"}
				incompleteTeam.Spec.DefaultSandboxRef = "test-sandbox"
				deletingTeam := gatewayTeam("deleting-team")
				deletingTeam.Spec = *sandboxTeam.Spec.DeepCopy()
				deletingTeam.Finalizers = []string{"cetirun.microsoft.com/test-hold"}
				if err := fc.Create(context.Background(), incompleteTeam); err != nil {
					t.Fatal(err)
				}
				if err := fc.Create(context.Background(), deletingTeam); err != nil {
					t.Fatal(err)
				}
				if err := fc.Delete(context.Background(), deletingTeam); err != nil {
					t.Fatal(err)
				}
				w = httptest.NewRecorder()
				h.ListTeams(w, httptest.NewRequest(http.MethodGet, "/api/v1/teams", nil))
				if w.Code != http.StatusOK {
					t.Fatalf("ListTeams: %d %s", w.Code, w.Body.String())
				}
				var summaries []TeamSummary
				if err := json.Unmarshal(w.Body.Bytes(), &summaries); err != nil {
					t.Fatal(err)
				}
				byName := map[string]bool{}
				for _, s := range summaries {
					byName[s.Name] = s.SandboxConfigured
				}
				if !byName[sandboxTeam.Name] || byName[legacyTeam.Name] || byName[incompleteTeam.Name] || byName[deletingTeam.Name] {
					t.Fatalf("unexpected sandboxConfigured summaries: %+v", summaries)
				}
			})
		}
	})

	t.Run("UpdateInstance preserves auth precedence and allows unchanged non-Sandbox Team edits", func(t *testing.T) {
		h, _ := creationPolicyHandler(sandboxTeam, policy)
		h.Config.StandardRuntimeDisabled = true
		existing := customManagementInstance()
		existing.Name = "alice-legacy"
		existing.Spec.Team = ""
		existing.Spec.SandboxRef = ""
		fc := newFakeClient(sandboxTeam.DeepCopy(), legacyTeam.DeepCopy(), policy.DeepCopy(), catalogConfigMap("gpt-6", "gpt-6-mini"), existing)
		h.Kube = kube.NewClient(fc)

		patchReq := func(body string, isAdmin bool) *http.Request {
			r := managementRequest(http.MethodPatch, body)
			r.URL.Path = "/api/v1/instances/" + existing.Name
			r.SetPathValue("name", existing.Name)
			if isAdmin {
				claims, _ := auth.ClaimsFromContext(r.Context())
				claims.IsAdmin = true
				r = r.WithContext(auth.NewContext(r.Context(), claims))
			}
			return r
		}

		// 1. Echoing unchanged team="" while updating displayName succeeds.
		current := &api.Agent{}
		if err := fc.Get(context.Background(), client.ObjectKey{Name: existing.Name}, current); err != nil {
			t.Fatal(err)
		}
		w := httptest.NewRecorder()
		h.UpdateInstanceByName(w, patchReq(`{"uid":"`+string(current.UID)+`","resourceVersion":"`+current.ResourceVersion+`","team":"","displayName":"Renamed"}`, false))
		if w.Code != http.StatusOK {
			t.Fatalf("unchanged team edit failed: %d %s", w.Code, w.Body.String())
		}

		// 2. Non-admin or running Agent Team change returns 403 team_change_not_allowed, not 409.
		if err := fc.Get(context.Background(), client.ObjectKey{Name: existing.Name}, current); err != nil {
			t.Fatal(err)
		}
		w = httptest.NewRecorder()
		h.UpdateInstanceByName(w, patchReq(`{"uid":"`+string(current.UID)+`","resourceVersion":"`+current.ResourceVersion+`","team":"legacy-team"}`, false))
		if w.Code != http.StatusForbidden || errorCode(t, w) != "team_change_not_allowed" {
			t.Fatalf("expected 403 team_change_not_allowed, got %d %s", w.Code, w.Body.String())
		}

		// 3. Admin on a suspended Agent changing Team to a non-Sandbox Team returns 409 sandbox_team_required.
		current.Spec.Suspended = true
		if err := fc.Update(context.Background(), current); err != nil {
			t.Fatal(err)
		}
		w = httptest.NewRecorder()
		h.UpdateInstanceByName(w, patchReq(`{"uid":"`+string(current.UID)+`","resourceVersion":"`+current.ResourceVersion+`","team":"legacy-team"}`, true))
		if w.Code != http.StatusConflict || errorCode(t, w) != "sandbox_team_required" {
			t.Fatalf("expected 409 sandbox_team_required for suspended admin Team change, got %d %s", w.Code, w.Body.String())
		}
	})
}

func TestCreateOptionsBlocksWhenSelectedTeamSandboxPoolNotReady(t *testing.T) {
	team, policy := creationPolicy()
	unreadyBox := &api.Sandbox{
		ObjectMeta: metav1.ObjectMeta{Name: "test-sandbox", Generation: 2},
		Spec:       api.SandboxSpec{Type: api.SandboxContainer, Pool: "flex-pool-a"},
		Status: api.SandboxConfigurationStatus{
			ObservedGeneration: 2,
			Conditions: []metav1.Condition{{
				Type:               api.ConditionReady,
				Status:             metav1.ConditionFalse,
				ObservedGeneration: 2,
				Reason:             "PoolNodesUnavailable",
				Message:            "Pool flex-pool-a has no Ready nodes matching RuntimeClass flex-pool-a.",
			}},
		},
	}
	fc := newFakeClient(team, policy, unreadyBox, catalogConfigMap("gpt-6-mini"))
	h := &InstanceHandler{Kube: kube.NewClient(fc), Config: gatewayConfig()}

	blocked := readCreateOptions(t, h, team.Name)
	if blocked.Blocked == nil || blocked.Blocked.Code != "sandbox_not_ready" {
		t.Fatalf("expected sandbox_not_ready block, got %+v", blocked.Blocked)
	}
	wCreate := httptest.NewRecorder()
	h.CreateInstance(wCreate, managementRequest(http.MethodPost, `{"instanceName":"flex-agent","team":"`+team.Name+`","agent":{"type":"hermes"}}`))
	if wCreate.Code != http.StatusConflict || errorCode(t, wCreate) != "sandbox_not_ready" {
		t.Fatalf("expected 409 sandbox_not_ready on CreateInstance, got %d %s", wCreate.Code, wCreate.Body.String())
	}

	if err := fc.Get(context.Background(), client.ObjectKey{Name: unreadyBox.Name}, unreadyBox); err != nil {
		t.Fatal(err)
	}
	unreadyBox.Status.Conditions[0].Status = metav1.ConditionTrue
	unreadyBox.Status.Conditions[0].Reason = "PrerequisitesReady"
	unreadyBox.Status.Conditions[0].Message = "Ready"
	if err := fc.Update(context.Background(), unreadyBox); err != nil {
		t.Fatal(err)
	}
	ready := readCreateOptions(t, h, team.Name)
	if ready.Blocked != nil {
		t.Fatalf("expected unblocked options when Sandbox is Ready=True, got %+v", ready.Blocked)
	}

	// Ready=Unknown also blocks new creates while keeping policy-filtered options intact
	// (including CustomAllowed for permitted Custom Agent Identity retries).
	if err := fc.Get(context.Background(), client.ObjectKey{Name: policy.Name}, policy); err != nil {
		t.Fatal(err)
	}
	policy.Spec.Harnesses.Allowed = []api.AgentType{api.AgentTypeHermes, api.AgentTypeCustom}
	policy.Spec.AgentIdentity = api.AgentPolicyAgentIdentity{
		Allowed:            true,
		CredentialServices: []string{"azure-resource-manager"},
	}
	if err := fc.Update(context.Background(), policy); err != nil {
		t.Fatal(err)
	}
	h.Config.AgentIdentityEnabled = true
	h.Config.AgentToolsEnabled = true
	h.Config.AgentToolsRuntimeTypes = []string{"custom"}

	if err := fc.Get(context.Background(), client.ObjectKey{Name: unreadyBox.Name}, unreadyBox); err != nil {
		t.Fatal(err)
	}
	unreadyBox.Status.Conditions[0].Status = metav1.ConditionUnknown
	unreadyBox.Status.Conditions[0].Reason = "PrerequisitesUnavailable"
	if err := fc.Update(context.Background(), unreadyBox); err != nil {
		t.Fatal(err)
	}
	unknownOpts := readCreateOptions(t, h, team.Name)
	if unknownOpts.Blocked == nil || unknownOpts.Blocked.Code != "sandbox_not_ready" {
		t.Fatalf("expected sandbox_not_ready on Ready=Unknown, got %+v", unknownOpts.Blocked)
	}
	if !unknownOpts.AgentIdentity.CustomAllowed {
		t.Fatalf("expected CustomAllowed=true to be computed before sandbox_not_ready block, got %+v", unknownOpts.AgentIdentity)
	}

	// Deleting the referenced Sandbox fails closed with sandbox_not_found.
	if err := fc.Delete(context.Background(), unreadyBox); err != nil {
		t.Fatal(err)
	}
	missingOpts := readCreateOptions(t, h, team.Name)
	if missingOpts.Blocked == nil || missingOpts.Blocked.Code != "sandbox_not_found" {
		t.Fatalf("expected sandbox_not_found when Sandbox CR does not exist, got %+v", missingOpts.Blocked)
	}
	wMissing := httptest.NewRecorder()
	h.CreateInstance(wMissing, managementRequest(http.MethodPost, `{"instanceName":"flex-missing","team":"`+team.Name+`","agent":{"type":"hermes"}}`))
	if wMissing.Code != http.StatusConflict || errorCode(t, wMissing) != "sandbox_not_found" {
		t.Fatalf("expected 409 sandbox_not_found on CreateInstance, got %d %s", wMissing.Code, wMissing.Body.String())
	}
}

func TestRegistryRetryRevalidatesPersistedPolicyEvenWhenSandboxBecomesUnready(t *testing.T) {
	failing := true
	h, fc := registryHandler(t, &failing)
	team, policy := creationPolicy()
	team.Name = "aks"
	policy.Spec.ModelAccess.Copilot.Allowed = true
	existingTeam, err := h.Kube.GetTeam(context.Background(), "aks")
	if err != nil {
		t.Fatal(err)
	}
	existingTeam.Spec = team.Spec
	if err := fc.Update(context.Background(), existingTeam); err != nil {
		t.Fatal(err)
	}
	if err := fc.Create(context.Background(), policy); err != nil {
		t.Fatal(err)
	}
	box := &api.Sandbox{
		ObjectMeta: metav1.ObjectMeta{Name: "test-sandbox", Generation: 1},
		Spec:       api.SandboxSpec{Type: api.SandboxContainer, Pool: "flex-pool-a"},
	}
	if err := fc.Create(context.Background(), box); err != nil {
		t.Fatal(err)
	}
	replaceTestCatalog(t, fc, catalogConfigMap("gpt-6-mini"))
	h.Config.AIGatewayEnabled = true
	h.Config.AIGatewayCatalogNamespace = "cetirun-system"
	configured, _ := creationPolicyHandler(team, policy)
	h.Config.SandboxRuntimes = configured.Config.SandboxRuntimes
	original := createdPartialRegistryForPolicy(t, h)
	if !original.Spec.GitHubCopilotEnabled() {
		t.Fatal("fixture must persist Copilot on")
	}

	// Revoke Copilot AND mark the bound Sandbox Ready=False before the matched retry.
	currentPolicy, err := h.Kube.GetAgentPolicy(context.Background(), policy.Name)
	if err != nil {
		t.Fatal(err)
	}
	currentPolicy.Spec.ModelAccess.Copilot.Allowed = false
	if err := fc.Update(context.Background(), currentPolicy); err != nil {
		t.Fatal(err)
	}
	if err := fc.Get(context.Background(), client.ObjectKey{Name: box.Name}, box); err != nil {
		t.Fatal(err)
	}
	box.Status = api.SandboxConfigurationStatus{
		ObservedGeneration: 1,
		Conditions: []metav1.Condition{{
			Type:               api.ConditionReady,
			Status:             metav1.ConditionFalse,
			ObservedGeneration: 1,
			Reason:             "PoolNodesUnavailable",
			Message:            "Pool has 0 Ready nodes.",
		}},
	}
	if err := fc.Update(context.Background(), box); err != nil {
		t.Fatal(err)
	}

	failing = false
	w := httptest.NewRecorder()
	h.CreateInstance(w, registryRequest(http.MethodPost, registryCreateBody, nil))
	if w.Code != http.StatusBadRequest || errorCode(t, w) != "invalid_model_access" {
		t.Fatalf("persisted-source retry with Ready=False Sandbox: %d %s", w.Code, w.Body.String())
	}
	if h.Kube.RegistryAuthConfigured(context.Background(), original) {
		t.Fatal("retry wrote credentials for a now-forbidden persisted source when Sandbox was Ready=False")
	}
}

func TestCustomIdentityRegistryRetrySucceedsWhenSandboxBecomesUnready(t *testing.T) {
	failing := true
	h, fc := registryHandler(t, &failing)
	team, policy := creationPolicy()
	team.Name = "aks"
	policy.Spec.Harnesses.Allowed = []api.AgentType{api.AgentTypeCustom}
	policy.Spec.AgentIdentity = api.AgentPolicyAgentIdentity{
		Allowed:            true,
		CredentialServices: []string{"azure-resource-manager"},
	}
	existingTeam, err := h.Kube.GetTeam(context.Background(), "aks")
	if err != nil {
		t.Fatal(err)
	}
	existingTeam.Spec = team.Spec
	if err := fc.Update(context.Background(), existingTeam); err != nil {
		t.Fatal(err)
	}
	if err := fc.Create(context.Background(), policy); err != nil {
		t.Fatal(err)
	}
	box := &api.Sandbox{
		ObjectMeta: metav1.ObjectMeta{Name: "test-sandbox", Generation: 1},
		Spec:       api.SandboxSpec{Type: api.SandboxContainer, Pool: "flex-pool-a"},
	}
	if err := fc.Create(context.Background(), box); err != nil {
		t.Fatal(err)
	}
	replaceTestCatalog(t, fc, catalogConfigMap("gpt-6-mini"))
	h.Config.AIGatewayEnabled = true
	h.Config.AIGatewayCatalogNamespace = "cetirun-system"
	h.Config.AgentIdentityEnabled = true
	h.Config.AgentToolsEnabled = true
	h.Config.AgentToolsRuntimeTypes = []string{"custom"}

	customBody := `{"instanceName":"research","agent":{"type":"custom","image":"` + managementImage + `"},"team":"aks","agentIdentityEnabled":true,"registryAuth":{"username":"registry-user","password":"synthetic-write-only-token"}}`
	firstReq := withAgentIdentityClaims(
		registryRequest(http.MethodPost, customBody, nil),
		"alice", "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222",
	)
	w1 := httptest.NewRecorder()
	h.CreateInstance(w1, firstReq)
	if w1.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected initial partial registry create 503, got %d %s", w1.Code, w1.Body.String())
	}

	if err := fc.Get(context.Background(), client.ObjectKey{Name: box.Name}, box); err != nil {
		t.Fatal(err)
	}
	box.Status = api.SandboxConfigurationStatus{
		ObservedGeneration: 1,
		Conditions: []metav1.Condition{{
			Type:               api.ConditionReady,
			Status:             metav1.ConditionFalse,
			ObservedGeneration: 1,
			Reason:             "PoolNodesUnavailable",
			Message:            "Pool has 0 Ready nodes.",
		}},
	}
	if err := fc.Update(context.Background(), box); err != nil {
		t.Fatal(err)
	}

	// Matched retry on Custom + AgentIdentity succeeds despite Ready=False Sandbox.
	failing = false
	retryReq := withAgentIdentityClaims(
		registryRequest(http.MethodPost, customBody, nil),
		"alice", "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222",
	)
	w2 := httptest.NewRecorder()
	h.CreateInstance(w2, retryReq)
	if w2.Code != http.StatusOK && w2.Code != http.StatusCreated {
		t.Fatalf("permitted Custom identity retry failed when Sandbox was Ready=False: %d %s", w2.Code, w2.Body.String())
	}

	// A brand-new create with Custom + AgentIdentity is blocked by sandbox_not_ready (409), not unsupported_custom_feature (400).
	h.Config.MaxInstancesPerUser = 5
	newBody := strings.Replace(customBody, `"instanceName":"research"`, `"instanceName":"second"`, 1)
	newReq := withAgentIdentityClaims(
		registryRequest(http.MethodPost, newBody, nil),
		"alice", "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222",
	)
	newReq.Header.Set("Idempotency-Key", "synthetic-create-request-0002")
	w3 := httptest.NewRecorder()
	h.CreateInstance(w3, newReq)
	if w3.Code != http.StatusConflict || errorCode(t, w3) != "sandbox_not_ready" {
		t.Fatalf("expected 409 sandbox_not_ready for new Custom identity create, got %d %s", w3.Code, w3.Body.String())
	}
}
