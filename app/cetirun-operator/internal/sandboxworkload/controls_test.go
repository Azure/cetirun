// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxworkload_test

import (
	"slices"
	"strings"
	"testing"

	"github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/egresscapture"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/ingressmtls"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	w "github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload/testfixture"
)

func TestControlsPreserveCompilerDNSAndDistinctRevisions(t *testing.T) {
	fixture := testfixture.New("hermes")
	foundation := fixture.Input.Resolution.Revision
	plan := sandboxpolicy.Plan{
		Binding: fixture.Input.Resolution.Binding, ResolutionRevision: foundation,
		Revision: "effective-topology-and-grants-revision",
		Network: sandboxpolicy.NetworkPlan{
			DNSIPs: []string{"10.96.0.11", "10.96.0.10"}, IngressMode: fixture.Input.Resolution.AgentPolicy.Network.Ingress.Mode,
		},
		Identity:  sandboxpolicy.IdentityPlan{ServiceAccountName: "default"},
		Resources: fixture.Input.Controls.Objects,
	}

	for i := range plan.Resources {
		annotations := plan.Resources[i].GetAnnotations()
		annotations[sandboxpolicy.RevisionAnnotation] = plan.Revision
		plan.Resources[i].SetAnnotations(annotations)
	}
	controls, err := w.ControlsFromPlan(plan)
	if err != nil {
		t.Fatal(err)
	}
	if controls.Binding != plan.Binding || controls.ResolutionRevision != foundation ||
		controls.Revision != plan.Revision || controls.IngressMode != plan.Network.IngressMode ||
		!slices.Equal(controls.DNSIPs, plan.Network.DNSIPs) {
		t.Fatal("compiler DNS, ingress or distinct revision bindings were lost")
	}
	plan.Network.DNSIPs[0] = "192.0.2.53"
	if controls.DNSIPs[0] != "10.96.0.11" {
		t.Fatal("carrier aliases compiler DNS output")
	}
	fixture.Input.Controls = controls
	bundle, err := w.Build(fixture.Input)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(bundle.DNSConfig().Nameservers, []string{"10.96.0.11", "10.96.0.10"}) ||
		fixture.Input.Resolution.Revision != foundation || bundle.Identity().Resolution.Revision != foundation ||
		bundle.Identity().Controls.Revision != controls.Revision {
		t.Fatal("bundle rewrote compiler DNS order or the foundation revision")
	}
	plan.Identity.AutomountServiceAccountToken = true
	if _, err := w.ControlsFromPlan(plan); err == nil {
		t.Fatal("compiler automount override was accepted")
	}
}

func TestControlsPreserveNativeProxyIPsWithoutAliasing(t *testing.T) {
	plan := sandboxpolicy.Plan{Network: sandboxpolicy.NetworkPlan{TrustedProxyIPs: []string{"192.0.2.10", "2001:db8::10"}}}
	controls, err := w.ControlsFromPlan(plan)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(controls.TrustedProxyIPs, plan.Network.TrustedProxyIPs) {
		t.Fatal("native proxy IPs were not carried from the compiler")
	}
	plan.Network.TrustedProxyIPs[0] = "192.0.2.11"
	if controls.TrustedProxyIPs[0] != "192.0.2.10" {
		t.Fatal("proxy carrier aliases compiler output")
	}
}

func TestBundleRegistryIsolationValues(t *testing.T) {
	baseValues := func() map[string]any {
		return map[string]any{
			"secrets": map[string]any{"existingSecret": "runtime-secret"},
		}
	}
	newEgress := func() *egresscapture.Plan {
		return &egresscapture.Plan{
			Registration: egresscapture.Registration{
				EnvoyImage: "registry.example.com/envoy@sha256:" + strings.Repeat("a", 64),
				InitImage:  "registry.example.com/cetirun-base@sha256:" + strings.Repeat("b", 64),
			},
			Hostnames: []string{"blocked.example.com"},
			IPv4:      true,
		}
	}
	newMTLS := func(secretName string) *ingressmtls.Plan {
		return &ingressmtls.Plan{
			Binding: ingressmtls.Binding{
				AgentUID:     "agent-uid",
				Namespace:    "cetirun-example",
				Harness:      "hermes",
				Port:         8642,
				ServerSecret: ingressmtls.Reference{Namespace: "cetirun-example", Name: secretName, UID: "tls-uid", ResourceVersion: "1"},
				ClientSecret: ingressmtls.Reference{Namespace: "cetirun-system", Name: "client-ca", UID: "ca-uid", ResourceVersion: "1"},
				Gateway:      ingressmtls.Reference{Namespace: "aks-istio-ingress", Name: "cetirun-gateway", UID: "gw-uid", ResourceVersion: "1"},
				ClientURI:    "spiffe://cluster.local/ns/aks-istio-ingress/sa/aks-istio-ingressgateway-external",
			},
			Image:       "registry.example.com/envoy@sha256:" + strings.Repeat("a", 64),
			ServerName:  "example.example.com",
			ServiceHost: "cetirun-example.cetirun-example.svc.cluster.local",
		}
	}

	addProxyObjects := func(fx *testfixture.Fixture) {
		proxyObjs, err := sandboxpolicy.ManagedProxyResources(sandboxpolicy.CompileInput{
			AgentName: fx.Input.AgentName, Namespace: fx.Input.Namespace.Name, Resolution: *fx.Input.Resolution,
		}, fx.Input.Controls.IngressMTLS, fx.Input.Controls.EgressSNI, fx.Input.Controls.Revision)
		if err != nil {
			t.Fatal(err)
		}
		fx.Input.Controls.Objects = append(fx.Input.Controls.Objects, proxyObjs...)
	}

	t.Run("strips-exact-egress-sni-and-preserves-extra-user-volume", func(t *testing.T) {
		fx := testfixture.New("hermes")
		fx.Input.Reconciled = true
		fx.Input.Resolution.Capabilities.BlockedFQDNs = true
		fx.Input.Resolution.AgentPolicy.Network.BlockedFQDNs = []string{"blocked.example.com"}
		fx.Input.ImagePullSecret = &w.ObjectIdentity{Name: "registry-pull-1", UID: "pull-uid"}
		fx.Input.Controls.EgressSNI = newEgress()
		digest, err := sandboxpolicy.ManagedProxyDigest(nil, fx.Input.Controls.EgressSNI)
		if err != nil {
			t.Fatal(err)
		}
		fx.Input.Controls.ProxyDigest = digest
		addProxyObjects(&fx)
		bundle, err := w.Build(fx.Input)
		if err != nil {
			t.Fatal(err)
		}
		applied, err := bundle.Apply(baseValues())
		if err != nil {
			t.Fatal(err)
		}
		cleaned, err := bundle.RegistryIsolationValues(applied)
		if err != nil {
			t.Fatal(err)
		}
		if vols, _ := cleaned["extraVolumes"].([]any); len(vols) != 0 {
			t.Fatalf("expected managed egress extraVolumes to be cleared, got %+v", vols)
		}
		// Tampering with extraVolumes must keep the field non-empty so registryServiceAccount fails closed.
		tampered := baseValues()
		tampered["extraVolumes"] = []any{map[string]any{"name": "foreign", "emptyDir": map[string]any{}}}
		appliedTampered, err := bundle.Apply(tampered)
		if err != nil {
			t.Fatal(err)
		}
		cleanedTampered, err := bundle.RegistryIsolationValues(appliedTampered)
		if err != nil {
			t.Fatal(err)
		}
		if vols, _ := cleanedTampered["extraVolumes"].([]any); len(vols) == 0 {
			t.Fatal("user-injected extraVolumes was erroneously cleared")
		}
	})

	t.Run("strips-exact-mtls-and-preserves-tampered-surfaces", func(t *testing.T) {
		fx := testfixture.New("hermes")
		fx.Input.Reconciled = true
		fx.Input.Resolution.Capabilities.AuthenticatedIngress = true
		fx.Input.Resolution.Capabilities.MutualTLS = true
		fx.Input.Resolution.AgentPolicy.Network.Ingress.Mode = v1alpha1.AgentPolicyIngressAuthenticated
		fx.Input.Resolution.AgentPolicy.Network.Ingress.RequireMTLS = true
		fx.Input.Controls.IngressMode = v1alpha1.AgentPolicyIngressAuthenticated
		fx.Input.ImagePullSecret = &w.ObjectIdentity{Name: "registry-pull-1", UID: "pull-uid"}
		fx.Input.Controls.IngressMTLS = newMTLS("ingress-tls-secret")
		fx.Input.Controls.IngressMTLS.AgentUID = fx.Input.Resolution.Binding.AgentUID
		fx.Input.Controls.IngressMTLS.Namespace = fx.Input.Namespace.Name
		fx.Input.Controls.IngressMTLS.ServiceHost = fx.Input.WorkloadName + "." + fx.Input.Namespace.Name + ".svc.cluster.local"
		addProxyObjects(&fx)
		bundle, err := w.Build(fx.Input)
		if err != nil {
			t.Fatal(err)
		}
		applied, err := bundle.Apply(baseValues())
		if err != nil {
			t.Fatal(err)
		}
		cleaned, err := bundle.RegistryIsolationValues(applied)
		if err != nil {
			t.Fatal(err)
		}
		for _, key := range []string{"sidecars", "extraVolumes", "extraVolumeMounts"} {
			if items, _ := cleaned[key].([]any); len(items) != 0 {
				t.Fatalf("expected managed mTLS %s to be cleared, got %+v", key, items)
			}
		}
		// Altering any managed field keeps it present so registryServiceAccount fails closed.
		applied["sidecars"] = append(applied["sidecars"].([]any), map[string]any{"name": "rogue"})
		tampered, err := bundle.RegistryIsolationValues(applied)
		if err != nil {
			t.Fatal(err)
		}
		if items, _ := tampered["sidecars"].([]any); len(items) == 0 {
			t.Fatal("tampered sidecars list was erroneously cleared")
		}
	})
}
