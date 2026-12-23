// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"slices"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/ingressmtls"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload/testfixture"
	"google.golang.org/protobuf/proto"
	networking "istio.io/api/networking/v1beta1"
	istiotype "istio.io/api/type/v1beta1"
	istio "istio.io/client-go/pkg/apis/networking/v1beta1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/util/workqueue"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
)

func webappDestinationRules(t *testing.T, kube client.Reader, namespace string) []*istio.DestinationRule {
	t.Helper()
	rules := &istio.DestinationRuleList{}
	if err := kube.List(context.Background(), rules, client.InNamespace(namespace)); err != nil {
		t.Fatal(err)
	}
	return rules.Items
}

func TestHermesWebappIngressPool(t *testing.T) {
	ctx := context.Background()
	f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, "hermes", true, true,
		configureRolloutStableIngress(t, "hermes"), withContainerRuntime(t))
	agent := f.current(t)
	ns := instanceNamespace(agent.Name)
	rules := webappDestinationRules(t, f.kube, ns)
	if len(rules) != 1 {
		t.Fatalf("expected a dedicated Hermes Webapp pool, got %d rules", len(rules))
	}
	rule := rules[0]
	if !sandboxBuiltinOwned(rule, agent) || rule.Spec.Host != instanceServiceName(agent.Name)+"."+ns+".svc.cluster.local" ||
		len(rule.Spec.ExportTo) != 1 || rule.Spec.ExportTo[0] != "aks-istio-ingress" {
		t.Fatalf("pool for %s exported to %v instead of the gateway workload namespace", rule.Spec.Host, rule.Spec.ExportTo)
	}
	policy := rule.Spec.TrafficPolicy
	ports := policy.GetPortLevelSettings()
	if policy.GetConnectionPool() != nil || policy.GetTls() != nil || len(ports) != 1 ||
		ports[0].GetPort().GetNumber() != hermesWebappPort {
		t.Fatal("Webapp idle timeout must not change the API, terminal or desktop")
	}
	idle := ports[0].GetConnectionPool().GetHttp().GetIdleTimeout().AsDuration()
	if idle <= 0 || idle >= 5*time.Second {
		t.Fatalf("pool idle timeout %s must expire before the native Webapp closes idle connections", idle)
	}

	before := &api.AgentPolicy{}
	if err := f.kube.Get(ctx, client.ObjectKey{Name: testfixture.New("hermes").Policy.Name}, before); err != nil {
		t.Fatal(err)
	}
	disabled := before.DeepCopy()
	disabled.Spec.Network.Ingress.Mode = api.AgentPolicyIngressDisabled
	updateObservedSNIPolicy(t, f.r, f.kube, before, disabled)
	f.reconcileOK(t)
	if len(webappDestinationRules(t, f.kube, ns)) != 0 {
		t.Fatal("disabled ingress retained the Webapp pool")
	}
}

func TestHermesWebappPoolLeavesOtherIngressAlone(t *testing.T) {
	t.Run("OpenClaw", func(t *testing.T) {
		f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, "openclaw", true, false, configureRolloutStableIngress(t, "openclaw"))
		if len(webappDestinationRules(t, f.kube, f.workload(t).Namespace)) != 0 {
			t.Fatal("OpenClaw acquired a Webapp pool")
		}
	})
	t.Run("managed mTLS", func(t *testing.T) {
		f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, "hermes", true, false, withIngressMTLS(t, "hermes"))
		rules := webappDestinationRules(t, f.kube, f.workload(t).Namespace)
		if len(rules) != 1 || rules[0].Name != ingressmtls.ConfigName {
			t.Fatal("managed mTLS policy was replaced or shadowed")
		}
		policy := rules[0].Spec.TrafficPolicy
		if policy.GetTls().GetMode() != networking.ClientTLSSettings_MUTUAL || len(policy.GetPortLevelSettings()) != 0 {
			t.Fatal("managed mTLS traffic policy changed")
		}
	})
}

func TestHermesWebappPoolPreservesExistingRules(t *testing.T) {
	ctx := context.Background()
	agent := testfixture.New("hermes").Agent
	ns := instanceNamespace(agent.Name)
	service := instanceServiceName(agent.Name)
	for _, tt := range []struct{ name, host string }{
		{"cetirun-hermes-webapp", "other.example.com"},
		{"custom", service + "." + ns + ".svc.cluster.local"},
		{"short", service},
		{"qualified", service + "." + ns},
		{"wildcard", "*." + ns + ".svc.cluster.local"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			rule := &istio.DestinationRule{
				ObjectMeta: metav1.ObjectMeta{Name: tt.name, Namespace: ns, UID: "user-rule"},
				Spec:       networking.DestinationRule{Host: tt.host},
			}
			r, kube, _ := aiGatewayTestReconciler(t, rule)
			for _, consumers := range [][]string{{"ingress"}, nil} {
				if err := r.reconcileHermesWebappPool(ctx, agent, consumers); err != nil {
					t.Fatal(err)
				}
				rules := webappDestinationRules(t, kube, ns)
				if len(rules) != 1 || rules[0].UID != rule.UID || rules[0].Spec.Host != tt.host ||
					rules[0].Spec.TrafficPolicy != nil || len(rules[0].OwnerReferences) != 0 {
					t.Fatal("existing DestinationRule was changed or shadowed")
				}
			}
		})
	}
}

func TestHermesWebappPoolYieldsToExportedMeshPolicy(t *testing.T) {
	ctx := context.Background()
	f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, "hermes", true, false, configureRolloutStableIngress(t, "hermes"))
	agent := f.current(t)
	ns := instanceNamespace(agent.Name)
	host := instanceServiceName(agent.Name) + "." + ns + ".svc.cluster.local"
	root := &istio.DestinationRule{
		ObjectMeta: metav1.ObjectMeta{Namespace: "custom-mesh-root", Name: "connection-limits"},
		Spec: networking.DestinationRule{
			Host: host, ExportTo: []string{"aks-istio-ingress"},
			TrafficPolicy: &networking.TrafficPolicy{
				ConnectionPool: &networking.ConnectionPoolSettings{
					Tcp: &networking.ConnectionPoolSettings_TCPSettings{MaxConnections: 100},
				},
			},
		},
	}
	if len(webappDestinationRules(t, f.kube, ns)) != 1 {
		t.Fatal("expected the Webapp pool before the mesh policy appeared")
	}
	if err := fake.AddIndex(f.kube, &istio.DestinationRule{}, destinationRuleHostIndex, indexDestinationRuleHost); err != nil {
		t.Fatal(err)
	}
	if err := fake.AddIndex(f.kube, &api.Agent{}, hermesWebappHostIndex, indexHermesWebappHosts); err != nil {
		t.Fatal(err)
	}
	f.r.istioRuleCache = f.kube
	if err := f.kube.Create(ctx, root); err != nil {
		t.Fatal(err)
	}
	if requests := f.r.enqueueHermesWebappAgents(ctx, root); len(requests) != 1 || requests[0].Name != agent.Name {
		t.Fatalf("exported policy did not enqueue the affected Agent: %v", requests)
	}
	for range 2 {
		f.reconcileOK(t)
		if len(webappDestinationRules(t, f.kube, ns)) != 0 {
			t.Fatal("the service rule shadows the exported maxConnections limit on all Agent ports")
		}
		got := &istio.DestinationRule{}
		if err := f.kube.Get(ctx, client.ObjectKeyFromObject(root), got); err != nil {
			t.Fatal(err)
		}
		if got.ResourceVersion != root.ResourceVersion || !proto.Equal(&got.Spec, &root.Spec) {
			t.Fatal("the operator changed the mesh policy")
		}
	}
	if err := f.kube.Delete(ctx, root); err != nil {
		t.Fatal(err)
	}
	f.reconcileOK(t)
	restored := webappDestinationRules(t, f.kube, ns)
	if len(restored) != 1 {
		t.Fatal("the Webapp pool did not return after removal of the mesh policy")
	}
	f.reconcileOK(t)
	current := webappDestinationRules(t, f.kube, ns)
	if len(current) != 1 || current[0].ResourceVersion != restored[0].ResourceVersion {
		t.Fatal("a stable Webapp pool was rewritten")
	}
}

func TestHermesWebappPoolProxyNamespaces(t *testing.T) {
	ctx := context.Background()
	f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, "hermes", true, false)
	agent := f.current(t)
	ns := instanceNamespace(agent.Name)
	if len(webappDestinationRules(t, f.kube, ns)) != 0 {
		t.Fatal("ingress without a Webapp consumer acquired a pool")
	}
	peer := func(namespace string, port int32, protocol corev1.Protocol) sandboxpolicy.Destination {
		return sandboxpolicy.Destination{
			Peer:  sandboxpolicy.Peer{Namespace: namespace},
			Ports: []api.AgentPolicyPort{{Port: port, Protocol: protocol}},
		}
	}
	ingress := []sandboxpolicy.Destination{
		peer("api-only", hermesAPIPort, corev1.ProtocolTCP),
		peer("udp-only", hermesWebappPort, corev1.ProtocolUDP),
		peer("west", hermesWebappPort, corev1.ProtocolTCP),
		peer("east", hermesWebappPort, ""),
		peer("west", hermesWebappPort, corev1.ProtocolTCP),
	}
	apply := func(destinations []sandboxpolicy.Destination, want ...string) {
		t.Helper()
		if err := f.r.reconcileHermesWebappPool(ctx, agent, hermesWebappConsumers(destinations)); err != nil {
			t.Fatal(err)
		}
		rules := webappDestinationRules(t, f.kube, ns)
		if len(want) == 0 {
			if len(rules) != 0 {
				t.Fatal("an empty set of proxy namespaces left a rule in place")
			}
			return
		}
		if len(rules) != 1 || !slices.Equal(rules[0].Spec.ExportTo, want) {
			t.Fatalf("expected one Webapp pool exported to %v, got %v", want, rules)
		}
	}
	root := &istio.DestinationRule{
		ObjectMeta: metav1.ObjectMeta{Namespace: "custom-root", Name: "limits"},
		Spec:       networking.DestinationRule{Host: "*.svc.cluster.local", ExportTo: []string{"platform"}},
	}
	if err := f.kube.Create(ctx, root); err != nil {
		t.Fatal(err)
	}
	apply(ingress, "east", "west")
	root.Spec.ExportTo = []string{"west"}
	if err := f.kube.Update(ctx, root); err != nil {
		t.Fatal(err)
	}
	apply(ingress, "east")
	apply(ingress[:2])
}

func TestHermesWebappPoolDestinationRuleEvents(t *testing.T) {
	ctx := context.Background()
	agent := testfixture.New("hermes").Agent
	ns := instanceNamespace(agent.Name)
	service := instanceServiceName(agent.Name)
	qualified := service + "." + ns
	r, kube, _ := aiGatewayTestReconciler(t, agent)
	if err := fake.AddIndex(kube, &api.Agent{}, hermesWebappHostIndex, indexHermesWebappHosts); err != nil {
		t.Fatal(err)
	}
	r.istioRuleCache = kube
	events := handler.EnqueueRequestsFromMapFunc(r.enqueueHermesWebappAgents)
	for _, tt := range []struct {
		name, namespace, host string
		wantRequests          int
	}{
		{"short", ns, service, 1},
		{"foreign short", "other", service, 0},
		{"qualified", ns, qualified, 1},
		{"service domain", ns, qualified + ".svc", 1},
		{"full", "custom-root", qualified + ".svc.cluster.local", 1},
		{"wildcard", "custom-root", "*." + ns + ".svc.cluster.local", 1},
		{"unrelated wildcard", "custom-root", "*.other.svc.cluster.local", 0},
	} {
		t.Run(tt.name, func(t *testing.T) {
			rule := &istio.DestinationRule{
				ObjectMeta: metav1.ObjectMeta{Namespace: tt.namespace, Name: "user-rule"},
				Spec:       networking.DestinationRule{Host: tt.host},
			}
			q := workqueue.NewTypedRateLimitingQueue(workqueue.DefaultTypedControllerRateLimiter[reconcile.Request]())
			defer q.ShutDown()
			check := func(action string) {
				t.Helper()
				if q.Len() != tt.wantRequests {
					t.Fatalf("%s enqueued %d requests, want %d", action, q.Len(), tt.wantRequests)
				}
				if tt.wantRequests == 0 {
					return
				}
				got, _ := q.Get()
				q.Done(got)
				if got.NamespacedName != client.ObjectKeyFromObject(agent) {
					t.Errorf("%s enqueued %v", action, got)
				}
			}
			events.Create(ctx, event.CreateEvent{Object: rule}, q)
			check("create")
			events.Delete(ctx, event.DeleteEvent{Object: rule}, q)
			check("delete")
		})
	}
}

func TestHermesWebappPoolGatewayVisibility(t *testing.T) {
	ctx := context.Background()
	agent := testfixture.New("hermes").Agent
	ns := instanceNamespace(agent.Name)
	service := instanceServiceName(agent.Name)
	host := service + "." + ns + ".svc.cluster.local"
	for _, tt := range []struct {
		name, namespace, host string
		exports               []string
		selector              bool
		conflict              bool
	}{
		{"explicit gateway", "custom-root", host, []string{"other", "ingress"}, false, true},
		{"default export", "istio-system", host, nil, false, true},
		{"namespace wildcard", "custom-root", "*." + ns + ".svc.cluster.local", []string{"*"}, false, true},
		{"mesh wildcard", "custom-root", "*.svc.cluster.local", []string{"ingress"}, false, true},
		{"all hosts", "custom-root", "*", nil, false, true},
		{"private to gateway", "ingress", host, []string{"."}, false, true},
		{"private to root", "custom-root", host, []string{"."}, false, false},
		{"different consumer", "custom-root", host, []string{ns}, false, false},
		{"root workload selector", "custom-root", host, []string{"*"}, true, false},
		{"foreign short name", "custom-root", service, nil, false, false},
		{"unrelated service", "custom-root", "other." + ns + ".svc.cluster.local", nil, false, false},
		{"unrelated wildcard", "custom-root", "*.other.svc.cluster.local", nil, false, false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			rule := &istio.DestinationRule{
				ObjectMeta: metav1.ObjectMeta{Namespace: tt.namespace, Name: "mesh-policy"},
				Spec:       networking.DestinationRule{Host: tt.host, ExportTo: tt.exports},
			}
			if tt.selector {
				rule.Spec.WorkloadSelector = &istiotype.WorkloadSelector{MatchLabels: map[string]string{"app": "local"}}
			}
			r, kube, _ := aiGatewayTestReconciler(t, rule)
			if err := fake.AddIndex(kube, &istio.DestinationRule{}, destinationRuleHostIndex, indexDestinationRuleHost); err != nil {
				t.Fatal(err)
			}
			for _, reader := range []client.Reader{nil, kube} {
				r.istioRuleCache = reader
				exports, err := r.webappPoolExports(ctx, ns, webappPolicyHosts(host), []string{"ingress"})
				if err != nil {
					t.Fatal(err)
				}
				if (len(exports) == 0) != tt.conflict {
					t.Fatalf("indexed=%t: got exports %v, want conflict=%t", reader != nil, exports, tt.conflict)
				}
			}
		})
	}
}

func TestHermesWebappRejectsPlatformOverrides(t *testing.T) {
	for _, name := range []string{
		"HERMES_WEBAPP_PUBLIC_URL", "HERMES_WEBAPP_HOST", "HERMES_WEBAPP_PORT", "HERMES_WEBAPP_ENABLED",
		"HERMES_DASHBOARD_PUBLIC_URL", "HERMES_DASHBOARD_HOST", "HERMES_DASHBOARD_PORT", "HERMES_DASHBOARD_ENABLED",
		"HERMES_DASHBOARD_BASIC_AUTH_USERNAME", "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", "HERMES_DASHBOARD_BASIC_AUTH_SECRET",
		"HERMES_DASHBOARD_SESSION_TOKEN", "HERMES_MANAGED_DIR", "HERMES_HOME", "HERMES_CONFIG_PATH", "HERMES_ENV_FILE", "HERMES_PROFILE", "HERMES_CONFIG_BACKEND", "HERMES_IGNORE_USER_CONFIG", "HERMES_GATEWAY_CONFIG", "HERMES_INSTALL_ROOT", "HERMES_RUNTIME_DIR",
		"HERMES_PYTHON", "API_SERVER_ENABLED", "API_SERVER_HOST", "API_SERVER_PORT", "API_SERVER_KEY", "API_SERVER_CORS_ORIGINS", "CETIRUN_AUTH_KEY", "CETIRUN_GATEWAY_KEY_ENV",
	} {
		t.Run(name, func(t *testing.T) {
			for _, values := range []map[string]any{
				{"hermes": map[string]any{"env": map[string]any{name: "synthetic"}}},
				{"extraEnv": []any{map[string]any{"name": name, "value": "synthetic"}}},
			} {
				if err := validateRuntimeOverrides(values, "hermes"); err == nil {
					t.Fatalf("accepted platform override %s", name)
				}
			}
		})
	}
	for _, config := range []map[string]any{
		{"webapp": map[string]any{"host": "0.0.0.0"}},
		{"dashboard": map[string]any{"port": 9119}},
		{"api_server": map[string]any{"host": "0.0.0.0"}},
		{"platforms": map[string]any{"api_server": map[string]any{"enabled": false}}},
		{"gateway": map[string]any{"platforms": map[string]any{"api_server": map[string]any{"key": "synthetic"}}}},
		{"gateway": map[string]any{"webapp": map[string]any{"public_url": "https://other.example.com"}}},
	} {
		if err := validateRuntimeOverrides(map[string]any{"hermes": map[string]any{"config": config}}, "hermes"); err == nil {
			t.Fatal("accepted platform configuration override")
		}
	}
	if err := validateRuntimeOverrides(map[string]any{"hermes": map[string]any{"config": map[string]any{"display": map[string]any{"compact": true}}}}, "hermes"); err != nil {
		t.Fatalf("unrelated preference was rejected: %v", err)
	}
}

func TestHermesWebappRejectsExternalSecretOverrides(t *testing.T) {
	for _, sources := range []map[string]any{
		{"onepassword": map[string]any{"enabled": true, "env": map[string]any{"API_SERVER_KEY": "op://example/item/key"}}},
		{"onepassword": map[string]any{"enabled": true, "env": map[string]any{"HERMES_PROFILE_NAME": "op://example/item/profile"}}},
		{"onepassword": map[string]any{"enabled": true, "service_account_token_env": "CETIRUN_AUTH_KEY"}},
		{"bitwarden": map[string]any{"enabled": true}},
		{"command": map[string]any{"enabled": true}},
	} {
		values := map[string]any{"hermes": map[string]any{"config": map[string]any{"secrets": sources}}}
		if err := validateRuntimeOverrides(values, "hermes"); err == nil {
			t.Fatal("accepted an external source that can override platform environment")
		}
	}
	values := map[string]any{"hermes": map[string]any{"config": map[string]any{"secrets": map[string]any{
		"onepassword": map[string]any{"enabled": true, "env": map[string]any{"EXAMPLE_SERVICE_TOKEN": "op://example/item/token"}},
		"bitwarden":   map[string]any{"enabled": false},
	}}}}
	if err := validateRuntimeOverrides(values, "hermes"); err != nil {
		t.Fatalf("rejected an unrelated mapped credential: %v", err)
	}
}
