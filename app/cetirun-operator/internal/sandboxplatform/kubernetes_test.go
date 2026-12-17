// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxplatform_test

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	nodev1 "k8s.io/api/node/v1"
	storagev1 "k8s.io/api/storage/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxplatform"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
)

const emptyConfigurationJSON = `{"version":"v1","registrations":{},"platforms":{},"runtimeClasses":{},"storageClasses":{}}`

type configurationReader struct {
	client.Reader
	reads int
	lists int
	after func(*corev1.ConfigMap, int)
}

func (r *configurationReader) Get(ctx context.Context, key client.ObjectKey, object client.Object, opts ...client.GetOption) error {
	r.reads++
	cm, ok := object.(*corev1.ConfigMap)
	if !ok {
		return fmt.Errorf("unexpected platform dependency %T", object)
	}
	if err := r.Reader.Get(ctx, key, cm, opts...); err != nil {
		return err
	}
	if r.after != nil {
		r.after(cm, r.reads)
	}
	return nil
}

func (r *configurationReader) List(context.Context, client.ObjectList, ...client.ListOption) error {
	r.lists++
	return errors.New("unexpected platform discovery")
}

func newKubernetesSource(t *testing.T) (*sandboxplatform.KubernetesSource, *configurationReader) {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Namespace: "platform-system", Name: "sandbox-platform",
			UID: "example-configuration-uid", ResourceVersion: "1",
		},
		Data: map[string]string{sandboxplatform.ConfigurationKey: emptyConfigurationJSON},
	}
	reader := &configurationReader{Reader: fake.NewClientBuilder().WithScheme(scheme).WithObjects(cm).Build()}
	source := &sandboxplatform.KubernetesSource{
		APIReader: reader, Namespace: cm.Namespace, Name: cm.Name,
		Now: func() time.Time { return time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC) },
	}
	return source, reader
}

func TestKubernetesSourceSnapshot(t *testing.T) {
	source, reader := newKubernetesSource(t)
	started := source.Now()
	clock := started
	source.Now = func() time.Time { return clock }
	reader.after = func(*corev1.ConfigMap, int) { clock = clock.Add(time.Second) }
	var inventory sandboxplatform.Source = source
	snapshot, err := inventory.Snapshot(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if snapshot.ObservedAt != started {
		t.Fatal("observation must start before authoritative reads")
	}
	if snapshot.Registrations == nil || len(snapshot.Registrations) != 0 ||
		snapshot.Platforms == nil || len(snapshot.Platforms) != 0 ||
		snapshot.RuntimeClasses == nil || len(snapshot.RuntimeClasses) != 0 ||
		snapshot.StorageClasses == nil || len(snapshot.StorageClasses) != 0 {
		t.Fatalf("empty inventory invented support or lost required maps: %+v", snapshot)
	}
	if reader.reads != 2 || reader.lists != 0 {
		t.Fatalf("snapshot must reread its selected ConfigMap without discovery: reads=%d lists=%d", reader.reads, reader.lists)
	}
}

func TestKubernetesSourceChanged(t *testing.T) {
	for _, tc := range []struct {
		name   string
		mutate func(*corev1.ConfigMap)
	}{
		{"UID", func(cm *corev1.ConfigMap) { cm.UID = "example-replacement-uid" }},
		{"resourceVersion", func(cm *corev1.ConfigMap) { cm.ResourceVersion = "2" }},
		{"document", func(cm *corev1.ConfigMap) { cm.Data[sandboxplatform.ConfigurationKey] += " " }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			source, reader := newKubernetesSource(t)
			reader.after = func(cm *corev1.ConfigMap, reads int) {
				if reads == 2 {
					tc.mutate(cm)
				}
			}
			snapshot, err := source.Snapshot(context.Background())
			if !errors.Is(err, sandboxplatform.ErrSourceChanged) {
				t.Fatalf("concurrent change lost its shared error category: %v", err)
			}
			if detail := sandboxpolicy.PublicDetail(err, sandboxplatform.ErrSourceChanged); detail != "platform configuration changed during capture" {
				t.Fatalf("concurrent change has no fixed public reason: %q", detail)
			}
			if !reflect.DeepEqual(snapshot, sandboxplatform.Snapshot{}) {
				t.Fatalf("concurrent change returned partial inventory: %+v", snapshot)
			}
			if reader.reads != 2 || reader.lists != 0 {
				t.Fatalf("unexpected reads=%d lists=%d", reader.reads, reader.lists)
			}
		})
	}
}

// TestKubernetesSourceReadFailureHasFixedReason checks that a platform
// dependency that cannot be read gives a fixed reason that status can show.
// The API error, which names the object, stays in the error for the log, and
// the error keeps its class.
func TestKubernetesSourceReadFailureHasFixedReason(t *testing.T) {
	const canary = "value-canary-5d1f"
	source, reader := newKubernetesSource(t)
	source.Name = canary
	_, err := source.Snapshot(context.Background())
	if !apierrors.IsNotFound(err) || errors.Is(err, sandboxpolicy.ErrUnavailable) || reader.reads != 1 {
		t.Fatalf("the read failure changed its class: %v", err)
	}
	if detail := sandboxpolicy.PublicDetail(err, nil); detail != "a platform dependency could not be read" {
		t.Fatalf("the read failure has no fixed public reason: %q", detail)
	}
	if !strings.Contains(err.Error(), canary) {
		t.Fatalf("the read failure lost the API error for the log: %v", err)
	}
}

// TestKubernetesSourceFailuresHaveFixedReasons checks that a configuration
// that cannot be used reports a fixed reason that status can show, and never
// the values of the configuration.
func TestKubernetesSourceFailuresHaveFixedReasons(t *testing.T) {
	const canary = "value-canary-5d1f"
	document := func(version, registrations, platforms string) string {
		return `{"version":"` + version + `","registrations":{` + registrations + `},"platforms":{` + platforms +
			`},"runtimeClasses":{},"storageClasses":{}}`
	}
	for _, tc := range []struct {
		name   string
		mutate func(*corev1.ConfigMap)
		class  error
		reason string
	}{
		{"Agent-owned configuration", func(cm *corev1.ConfigMap) {
			cm.OwnerReferences = []metav1.OwnerReference{{APIVersion: "cetirun.microsoft.com/v1alpha1", Kind: "Agent", Name: canary, UID: canary}}
		}, sandboxpolicy.ErrOwnership, "Agent-owned platform configuration is not trusted"},
		{"unsupported version", func(cm *corev1.ConfigMap) {
			cm.Data[sandboxplatform.ConfigurationKey] = document(canary, "", "")
		}, sandboxpolicy.ErrUnavailable, "platform version v1 or v2 and all four inventory maps are required"},
		{"unsupported registration key", func(cm *corev1.ConfigMap) {
			cm.Data[sandboxplatform.ConfigurationKey] = document("v1", `"`+canary+`":{"Capabilities":{},"Available":false}`, "")
		}, sandboxpolicy.ErrUnsupportedControl, "unsupported Sandbox registration key"},
		{"platform without registration", func(cm *corev1.ConfigMap) {
			cm.Data[sandboxplatform.ConfigurationKey] = document("v1", "", `"kata":{"adapter":{"name":"`+canary+`"}}`)
		}, sandboxpolicy.ErrUnavailable, "platform has no matching Sandbox registration"},
		// Both registrations fail. The first one in a fixed order is reported,
		// so the status does not change between attempts.
		{"two registrations that cannot be used", func(cm *corev1.ConfigMap) {
			cm.Data[sandboxplatform.ConfigurationKey] = document("v1",
				`"kata":{"Capabilities":{},"Available":false},"container":{"Capabilities":{},"Available":false}`, "")
		}, sandboxpolicy.ErrUnsupportedControl, "unsupported Sandbox capability profile"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			source, reader := newKubernetesSource(t)
			reader.after = func(cm *corev1.ConfigMap, _ int) { tc.mutate(cm) }
			for range 20 {
				_, err := source.Snapshot(context.Background())
				if !errors.Is(err, tc.class) || err.Error() != tc.class.Error()+": "+tc.reason {
					t.Fatalf("unexpected failure: %v", err)
				}
				if sandboxpolicy.PublicDetail(err, tc.class) != tc.reason || sandboxpolicy.PublicDetail(err, nil) != tc.reason {
					t.Fatalf("the failure has no fixed public reason: %v", err)
				}
				if strings.Contains(err.Error(), "canary") {
					t.Fatalf("the failure quoted the configuration: %v", err)
				}
			}
		})
	}
}

func TestKubernetesSourceV2NamedPools(t *testing.T) {
	skillsOff := false
	validPoolDoc := func() sandboxplatform.Configuration {
		return sandboxplatform.Configuration{
			Version:       "v2",
			Registrations: map[api.SandboxType]sandbox.Registration{},
			Platforms:     map[api.SandboxType]sandboxpolicy.Platform{},
			RuntimeClasses: map[string]sandboxplatform.RuntimePrerequisite{
				"flex-site-a": {UID: "rc-a-uid", Handler: "runc"},
			},
			StorageClasses: map[string]sandboxplatform.StoragePrerequisite{
				"nfs-site-a": {UID: "sc-a-uid", Provisioner: "nfs.csi.k8s.io"},
			},
			Pools: map[string]sandboxplatform.PoolConfiguration{
				"flex-site-a": {
					Type: api.SandboxContainer,
					Registration: sandbox.Registration{
						Available: true,
						Capabilities: sandbox.Capabilities{
							Profile: sandbox.ProfileNativeSingleStart, RuntimeClassName: "flex-site-a", Revision: "initial-rev",
							HostResourceLimits: true, PerContainerResourceLimits: true, RequirePerContainerResourceLimits: true,
							ReadOnlyRootFilesystem: true,
							HomeAccessModes:        []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOncePod, corev1.ReadWriteOnce},
							IPFamilies:             []corev1.IPFamily{corev1.IPv4Protocol},
							Protocols:              []corev1.Protocol{corev1.ProtocolTCP, corev1.ProtocolUDP},
							GuestExternalNetwork:   true, DenyPrecedence: true, NodeTraffic: true, DNSIPRestrictions: true,
							AuthenticatedIngress: true, DisabledIngress: true, SkillsStorage: &skillsOff,
						},
					},
					Platform: sandboxpolicy.Platform{
						Adapter: sandboxpolicy.AdapterRegistration{Name: sandboxpolicy.Cilium, Revision: "cilium-1.20.5", Available: true},
						Topology: sandboxpolicy.Topology{
							Revision: "flex-a-topo", ManagedPeersComplete: true,
							PodCIDRs: []string{"10.83.0.0/16"}, ServiceCIDRs: []string{"10.84.0.0/16"},
							NodeCIDRs: []string{"10.81.0.0/16", "10.82.0.0/16"}, ManagementCIDRs: []string{"10.90.0.0/24"},
							MetadataCIDRs: []string{"169.254.169.254/32"}, DNSResolverIPs: []string{"10.84.0.10"},
							DNS: []sandboxpolicy.Peer{{Name: "coredns", Namespace: "kube-system", UID: "dns-uid", IPs: []string{"10.84.0.10"}}},
							Gateway: []sandboxpolicy.Destination{{
								Peer:  sandboxpolicy.Peer{Name: "gateway", Namespace: "cetirun-system", UID: "gw-uid", IPs: []string{"10.84.1.10"}},
								Ports: []api.AgentPolicyPort{{Port: 4000, Protocol: corev1.ProtocolTCP}},
							}},
							Ingress: []sandboxpolicy.Destination{{
								Peer:  sandboxpolicy.Peer{Name: "ingress", Namespace: "aks-istio-ingress", UID: "ing-uid", IPs: []string{"10.84.1.20"}},
								Ports: []api.AgentPolicyPort{{Port: 8080, Protocol: corev1.ProtocolTCP}},
							}},
						},
					},
					AllowedHomeStorageClasses: []string{"nfs-site-a"},
				},
			},
		}
	}

	buildRawSource := func(raw string) *sandboxplatform.KubernetesSource {
		scheme := runtime.NewScheme()
		for _, add := range []func(*runtime.Scheme) error{corev1.AddToScheme, nodev1.AddToScheme, storagev1.AddToScheme} {
			if err := add(scheme); err != nil {
				t.Fatal(err)
			}
		}
		cm := &corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Namespace: "platform-system", Name: "sandbox-platform", UID: "cm-uid", ResourceVersion: "1"},
			Data:       map[string]string{sandboxplatform.ConfigurationKey: raw},
		}
		rc := &nodev1.RuntimeClass{ObjectMeta: metav1.ObjectMeta{Name: "flex-site-a", UID: "rc-a-uid", ResourceVersion: "1"}, Handler: "runc"}
		sc := &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-a", UID: "sc-a-uid", ResourceVersion: "1"}, Provisioner: "nfs.csi.k8s.io"}
		return &sandboxplatform.KubernetesSource{
			APIReader: fake.NewClientBuilder().WithScheme(scheme).WithObjects(cm, rc, sc).Build(),
			Namespace: cm.Namespace, Name: cm.Name,
			Now: func() time.Time { return time.Date(2026, 12, 8, 0, 0, 0, 0, time.UTC) },
		}
	}
	buildSource := func(doc sandboxplatform.Configuration) *sandboxplatform.KubernetesSource {
		raw, err := json.Marshal(doc)
		if err != nil {
			t.Fatal(err)
		}
		return buildRawSource(string(raw))
	}

	snapshot, err := buildSource(validPoolDoc()).Snapshot(context.Background())
	if err != nil {
		t.Fatalf("valid v2 document failed: %v", err)
	}
	lookup, platform, ok := snapshot.Lookup(api.SandboxContainer, "flex-site-a")
	if !ok || !lookup.Found || lookup.TypeMismatch || platform.Topology.Revision != "flex-a-topo" {
		t.Fatalf("unexpected v2 Lookup: lookup=%+v ok=%v", lookup, ok)
	}
	if lookup.Registration.Capabilities.Revision == "initial-rev" || lookup.Registration.Capabilities.Revision == "" {
		t.Fatalf("v2 pool revision was not stamped with snapshot digest: %q", lookup.Registration.Capabilities.Revision)
	}
	if lookup.Registration.Capabilities.SkillsStorageSupported() {
		t.Fatal("skillsStorage: false was not preserved on pool capabilities")
	}
	if _, _, ok := snapshot.Lookup(api.SandboxKata, "flex-site-a"); ok {
		t.Fatal("pool lookup accepted mismatched SandboxType")
	}
	if len(snapshot.Targets()) != 1 || snapshot.Targets()[0].Pool != "flex-site-a" {
		t.Fatalf("unexpected targets: %+v", snapshot.Targets())
	}

	for _, tc := range []struct {
		name   string
		mutate func(*sandboxplatform.Configuration)
	}{
		{"v1 rejects pools", func(d *sandboxplatform.Configuration) { d.Version = "v1" }},
		{"v3 rejected fail-closed", func(d *sandboxplatform.Configuration) { d.Version = "v3" }},
		{"invalid pool name", func(d *sandboxplatform.Configuration) {
			d.Pools["Bad_Pool"] = d.Pools["flex-site-a"]
			delete(d.Pools, "flex-site-a")
		}},
		{"empty allowedHomeStorageClasses", func(d *sandboxplatform.Configuration) {
			p := d.Pools["flex-site-a"]
			p.AllowedHomeStorageClasses = nil
			d.Pools["flex-site-a"] = p
		}},
		{"unpinned pool StorageClass", func(d *sandboxplatform.Configuration) {
			p := d.Pools["flex-site-a"]
			p.AllowedHomeStorageClasses = []string{"nfs-unpinned"}
			d.Pools["flex-site-a"] = p
		}},
		{"duplicate pool StorageClass", func(d *sandboxplatform.Configuration) {
			p := d.Pools["flex-site-a"]
			p.AllowedHomeStorageClasses = []string{"nfs-site-a", "nfs-site-a"}
			d.Pools["flex-site-a"] = p
		}},
		{"unpinned pool RuntimeClass", func(d *sandboxplatform.Configuration) {
			p := d.Pools["flex-site-a"]
			p.Registration.Capabilities.RuntimeClassName = "missing-rc"
			d.Pools["flex-site-a"] = p
		}},
		{"exceeds 128 objects across pools", func(d *sandboxplatform.Configuration) {
			for i := range 128 {
				name := fmt.Sprintf("sc-%d", i)
				d.StorageClasses[name] = sandboxplatform.StoragePrerequisite{UID: types.UID(name + "-uid"), Provisioner: "nfs.csi.k8s.io"}
			}
		}},
		{"non-native kata pool rejects skillsStorage false", func(d *sandboxplatform.Configuration) {
			p := d.Pools["flex-site-a"]
			p.Type = api.SandboxKata
			p.Registration.Capabilities.Profile = ""
			p.Registration.Capabilities.PerContainerResourceLimits = false
			p.Registration.Capabilities.RequirePerContainerResourceLimits = false
			p.Registration.Capabilities.EnforcementObservation = true
			p.Registration.Capabilities.RestrictiveFailure = true
			p.Platform.Adapter.Qualified = true
			d.Pools["flex-site-a"] = p
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			doc := validPoolDoc()
			tc.mutate(&doc)
			if _, err := buildSource(doc).Snapshot(context.Background()); err == nil {
				t.Fatalf("expected invalid v2 config %q to be rejected", tc.name)
			}
		})
	}

	// Native Kata pool with skillsStorage: false is accepted by platform configuration parsing.
	nativeKataDoc := validPoolDoc()
	kataPool := nativeKataDoc.Pools["flex-site-a"]
	kataPool.Type = api.SandboxKata
	kataPool.Registration.Capabilities.PerContainerResourceLimits = false
	kataPool.Registration.Capabilities.RequirePerContainerResourceLimits = false
	nativeKataDoc.Pools["flex-site-a"] = kataPool
	if _, err := buildSource(nativeKataDoc).Snapshot(context.Background()); err != nil {
		t.Fatalf("native Kata pool with skillsStorage: false was rejected: %v", err)
	}

	// Legacy pool allowedTeams field must fail closed as an unknown field.
	validRaw, err := json.Marshal(validPoolDoc())
	if err != nil {
		t.Fatal(err)
	}
	var rawDoc map[string]any
	if err := json.Unmarshal(validRaw, &rawDoc); err != nil {
		t.Fatal(err)
	}
	rawDoc["pools"].(map[string]any)["flex-site-a"].(map[string]any)["allowedTeams"] = []string{"team-a"}
	rawWithAllowedTeams, err := json.Marshal(rawDoc)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := buildRawSource(string(rawWithAllowedTeams)).Snapshot(context.Background()); err == nil || !strings.Contains(err.Error(), "malformed, unknown or duplicate platform JSON fields") {
		t.Fatalf("expected unknown pool field allowedTeams to fail decoding, got: %v", err)
	}

	// Default registrations in v2 accept optional allowedHomeStorageClasses (including shared classes).
	defaultScopedDoc := validPoolDoc()
	kataReg := sandbox.Registration{
		Available: true,
		Capabilities: sandbox.Capabilities{
			RuntimeClassName: "flex-site-a", Revision: "kata-rev",
			HostResourceLimits: true, ReadOnlyRootFilesystem: true,
			HomeAccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOncePod},
			IPFamilies:      []corev1.IPFamily{corev1.IPv4Protocol},
			Protocols:       []corev1.Protocol{corev1.ProtocolTCP, corev1.ProtocolUDP},
			GuestExternalNetwork: true, DenyPrecedence: true, NodeTraffic: true, DNSIPRestrictions: true,
			AuthenticatedIngress: true, DisabledIngress: true, EnforcementObservation: true, RestrictiveFailure: true,
		},
		AllowedHomeStorageClasses: []string{"nfs-site-a"},
	}
	kataPlat := defaultScopedDoc.Pools["flex-site-a"].Platform
	kataPlat.Adapter = sandboxpolicy.AdapterRegistration{Name: sandboxpolicy.AzureCNIOverlayCilium, Revision: "v1", Qualified: true, Available: true}
	defaultScopedDoc.Registrations[api.SandboxKata] = kataReg
	defaultScopedDoc.Platforms[api.SandboxKata] = kataPlat
	scopedSnap, err := buildSource(defaultScopedDoc).Snapshot(context.Background())
	if err != nil {
		t.Fatalf("valid default registration allowedHomeStorageClasses failed: %v", err)
	}
	kataLookup, _, ok := scopedSnap.Lookup(api.SandboxKata, "")
	if !ok || !kataLookup.AllowsHomeStorageClass("nfs-site-a") || kataLookup.AllowsHomeStorageClass("other-sc") {
		t.Fatalf("unexpected default registration StorageClass lookup: %+v ok=%v", kataLookup, ok)
	}

	for _, tc := range []struct {
		name   string
		mutate func(*sandboxplatform.Configuration)
	}{
		{"v1 rejects default registration allowedHomeStorageClasses", func(d *sandboxplatform.Configuration) {
			d.Version = "v1"
			d.Pools = nil
		}},
		{"default registration rejects unpinned StorageClass", func(d *sandboxplatform.Configuration) {
			r := d.Registrations[api.SandboxKata]
			r.AllowedHomeStorageClasses = []string{"unpinned-sc"}
			d.Registrations[api.SandboxKata] = r
		}},
		{"default registration rejects duplicate StorageClass", func(d *sandboxplatform.Configuration) {
			r := d.Registrations[api.SandboxKata]
			r.AllowedHomeStorageClasses = []string{"nfs-site-a", "nfs-site-a"}
			d.Registrations[api.SandboxKata] = r
		}},
		{"pool registration rejects nested allowedHomeStorageClasses", func(d *sandboxplatform.Configuration) {
			p := d.Pools["flex-site-a"]
			p.Registration.AllowedHomeStorageClasses = []string{"nfs-site-a"}
			d.Pools["flex-site-a"] = p
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			doc := validPoolDoc()
			doc.Registrations[api.SandboxKata] = kataReg
			doc.Platforms[api.SandboxKata] = kataPlat
			tc.mutate(&doc)
			if _, err := buildSource(doc).Snapshot(context.Background()); err == nil {
				t.Fatalf("expected invalid config %q to be rejected", tc.name)
			}
		})
	}
	// Raw JSON explicit empty array on default registration must also be rejected fail-closed.
	t.Run("default registration rejects raw JSON empty allowedHomeStorageClasses", func(t *testing.T) {
		raw, err := json.Marshal(defaultScopedDoc)
		if err != nil {
			t.Fatal(err)
		}
		emptyRaw := strings.Replace(string(raw), `"allowedHomeStorageClasses":["nfs-site-a"]`, `"allowedHomeStorageClasses":[]`, 1)
		if emptyRaw == string(raw) {
			t.Fatal("failed to construct raw empty allowedHomeStorageClasses fixture")
		}
		scheme := runtime.NewScheme()
		_ = corev1.AddToScheme(scheme)
		_ = nodev1.AddToScheme(scheme)
		_ = storagev1.AddToScheme(scheme)
		cm := &corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Namespace: "operator-system", Name: "sandbox-platform", UID: "cm-uid", ResourceVersion: "1"},
			Data:       map[string]string{sandboxplatform.ConfigurationKey: emptyRaw},
		}
		rc := &nodev1.RuntimeClass{ObjectMeta: metav1.ObjectMeta{Name: "flex-site-a", UID: "rc-a-uid", ResourceVersion: "1"}, Handler: "runc"}
		sc := &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-a", UID: "sc-a-uid", ResourceVersion: "1"}, Provisioner: "nfs.csi.k8s.io"}
		src := &sandboxplatform.KubernetesSource{
			APIReader: fake.NewClientBuilder().WithScheme(scheme).WithObjects(cm, rc, sc).Build(),
			Namespace: cm.Namespace, Name: cm.Name,
			Now: func() time.Time { return time.Date(2026, 12, 8, 0, 0, 0, 0, time.UTC) },
		}
		if _, err := src.Snapshot(context.Background()); err == nil {
			t.Fatal("expected raw JSON empty allowedHomeStorageClasses to be rejected")
		}
	})
}

func TestKubernetesSourceSandboxTarget(t *testing.T) {
	ctx := context.Background()
	now := func() time.Time { return time.Date(2026, 12, 16, 0, 0, 0, 0, time.UTC) }
	skillsOff := false
	kataPlat := sandboxpolicy.Platform{
		Adapter: sandboxpolicy.AdapterRegistration{Name: sandboxpolicy.Cilium, Revision: "1.20.5", Available: true},
		Topology: sandboxpolicy.Topology{
			Revision: "topo-1", ManagedPeersComplete: true,
			PodCIDRs: []string{"10.244.0.0/16"}, ServiceCIDRs: []string{"10.96.0.0/12"},
			NodeCIDRs: []string{"192.168.0.0/16"}, ManagementCIDRs: []string{"10.1.0.0/16"},
			MetadataCIDRs: []string{"169.254.169.254/32"}, DNSResolverIPs: []string{"10.96.0.10"},
			DNS:     []sandboxpolicy.Peer{{Name: "dns", Namespace: "kube-system", UID: "dns-uid", IPs: []string{"10.96.0.10"}}},
			Gateway: []sandboxpolicy.Destination{{Peer: sandboxpolicy.Peer{Name: "gw", Namespace: "platform", UID: "gw-uid", IPs: []string{"10.96.1.50"}}, Ports: []api.AgentPolicyPort{{Port: 8443, Protocol: corev1.ProtocolTCP}}}},
			Ingress: []sandboxpolicy.Destination{{Peer: sandboxpolicy.Peer{Name: "in", Namespace: "platform", UID: "in-uid", IPs: []string{"10.96.1.60"}}, Ports: []api.AgentPolicyPort{{Port: 8080, Protocol: corev1.ProtocolTCP}}}},
		},
	}
	makeDoc := func(kataAllowed []string) sandboxplatform.Configuration {
		return sandboxplatform.Configuration{
			Version: "v2",
			Registrations: map[api.SandboxType]sandbox.Registration{
				api.SandboxKata: {
					Available:                 true,
					AllowedHomeStorageClasses: kataAllowed,
					Capabilities: sandbox.Capabilities{
						Profile: sandbox.ProfileNativeSingleStart, RuntimeClassName: "test-kata", Revision: "kata-rev",
						HostResourceLimits: true, ReadOnlyRootFilesystem: true,
						HomeAccessModes:      []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOncePod},
						IPFamilies:           []corev1.IPFamily{corev1.IPv4Protocol},
						Protocols:            []corev1.Protocol{corev1.ProtocolTCP, corev1.ProtocolUDP},
						GuestExternalNetwork: true, DenyPrecedence: true, NodeTraffic: true, DNSIPRestrictions: true,
						AuthenticatedIngress: true, DisabledIngress: true,
					},
				},
			},
			Platforms: map[api.SandboxType]sandboxpolicy.Platform{api.SandboxKata: kataPlat},
			Pools: map[string]sandboxplatform.PoolConfiguration{
				"flex-site-a": {
					Type: api.SandboxContainer,
					Registration: sandbox.Registration{
						Available: true,
						Capabilities: sandbox.Capabilities{
							Profile: sandbox.ProfileNativeSingleStart, RuntimeClassName: "flex-site-a", Revision: "flex-rev",
							HostResourceLimits: true, PerContainerResourceLimits: true, RequirePerContainerResourceLimits: true,
							ReadOnlyRootFilesystem: true,
							HomeAccessModes:        []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOncePod},
							IPFamilies:             []corev1.IPFamily{corev1.IPv4Protocol},
							Protocols:              []corev1.Protocol{corev1.ProtocolTCP, corev1.ProtocolUDP},
							GuestExternalNetwork:   true, DenyPrecedence: true, NodeTraffic: true, DNSIPRestrictions: true,
							AuthenticatedIngress: true, DisabledIngress: true, SkillsStorage: &skillsOff,
						},
					},
					Platform:                  kataPlat,
					AllowedHomeStorageClasses: []string{"nfs-site-a"},
				},
			},
			RuntimeClasses: map[string]sandboxplatform.RuntimePrerequisite{
				"test-kata":   {UID: "rc-kata-uid", Handler: "kata"},
				"flex-site-a": {UID: "rc-flex-uid", Handler: "runc"},
			},
			StorageClasses: map[string]sandboxplatform.StoragePrerequisite{
				"test-home":  {UID: "sc-home-uid", Provisioner: "disk.csi.azure.com"},
				"nfs-site-a": {UID: "sc-nfs-a-uid", Provisioner: "nfs.csi.k8s.io"},
				"nfs-site-b": {UID: "sc-nfs-b-uid", Provisioner: "nfs.csi.k8s.io"},
			},
		}
	}
	buildSource := func(doc sandboxplatform.Configuration, objects ...client.Object) *sandboxplatform.KubernetesSource {
		raw, err := json.Marshal(doc)
		if err != nil {
			t.Fatal(err)
		}
		scheme := runtime.NewScheme()
		_ = corev1.AddToScheme(scheme)
		_ = nodev1.AddToScheme(scheme)
		_ = storagev1.AddToScheme(scheme)
		cm := &corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Namespace: "operator-system", Name: "sandbox-platform", UID: "cm-uid", ResourceVersion: "1"},
			Data:       map[string]string{sandboxplatform.ConfigurationKey: string(raw)},
		}
		all := append([]client.Object{cm}, objects...)
		return &sandboxplatform.KubernetesSource{
			APIReader: fake.NewClientBuilder().WithScheme(scheme).WithObjects(all...).Build(),
			Namespace: cm.Namespace, Name: cm.Name, Now: now,
		}
	}
	rcKata := &nodev1.RuntimeClass{ObjectMeta: metav1.ObjectMeta{Name: "test-kata", UID: "rc-kata-uid", ResourceVersion: "1"}, Handler: "kata"}
	rcFlex := &nodev1.RuntimeClass{ObjectMeta: metav1.ObjectMeta{Name: "flex-site-a", UID: "rc-flex-uid", ResourceVersion: "1"}, Handler: "runc"}
	scHome := &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "test-home", UID: "sc-home-uid", ResourceVersion: "1"}, Provisioner: "disk.csi.azure.com"}
	scNfsA := &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-a", UID: "sc-nfs-a-uid", ResourceVersion: "1"}, Provisioner: "nfs.csi.k8s.io"}
	scNfsBRecreated := &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-b", UID: "sc-nfs-b-NEW-uid", ResourceVersion: "2"}, Provisioner: "nfs.csi.k8s.io"}

	kataSpec := func(sc string) api.SandboxSpec {
		return api.SandboxSpec{
			Type:    api.SandboxKata,
			Storage: api.SandboxStorage{Home: api.SandboxHomeStorage{StorageClassName: sc, AccessMode: corev1.ReadWriteOncePod}},
		}
	}

	// Unrelated broken StorageClass (deleted or recreated) and unrelated broken RuntimeClass
	// must NOT fail SandboxTarget for healthy default registrations (with or without allowlist)
	// or healthy named pools, while full Snapshot still rejects the broken pin.
	for _, tc := range []struct {
		name        string
		kataAllowed []string
		objects     []client.Object
		spec        api.SandboxSpec
	}{
		{
			name:        "unpooled without allowlist ignores deleted unrelated StorageClass and RuntimeClass",
			kataAllowed: nil,
			objects:     []client.Object{rcKata, scHome},
			spec:        kataSpec("test-home"),
		},
		{
			name:        "unpooled with allowlist ignores recreated unrelated StorageClass",
			kataAllowed: []string{"test-home"},
			objects:     []client.Object{rcKata, rcFlex, scHome, scNfsA, scNfsBRecreated},
			spec:        kataSpec("test-home"),
		},
		{
			name:        "pooled Sandbox ignores deleted unrelated kata RuntimeClass and nfs-site-b StorageClass",
			kataAllowed: []string{"test-home"},
			objects:     []client.Object{rcFlex, scNfsA},
			spec: api.SandboxSpec{
				Type:    api.SandboxContainer,
				Pool:    "flex-site-a",
				Storage: api.SandboxStorage{Home: api.SandboxHomeStorage{StorageClassName: "nfs-site-a", AccessMode: corev1.ReadWriteOncePod}},
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			src := buildSource(makeDoc(tc.kataAllowed), tc.objects...)
			if _, err := src.Snapshot(ctx); err == nil {
				t.Fatal("expected full Snapshot to fail on missing/drifted unrelated pin")
			}
			target, err := src.SandboxTarget(ctx, tc.spec)
			if err != nil {
				t.Fatalf("SandboxTarget failed on unrelated broken pin: %v", err)
			}
			if !target.HomeApproved {
				t.Fatal("expected healthy pinned StorageClass to be marked HomeApproved")
			}
		})
	}

	// Selected StorageClass or selected RuntimeClass deleted/recreated must fail closed.
	t.Run("selected broken StorageClass fails closed", func(t *testing.T) {
		src := buildSource(makeDoc(nil), rcKata, rcFlex, scHome, scNfsA, scNfsBRecreated)
		if _, err := src.SandboxTarget(ctx, kataSpec("nfs-site-b")); !errors.Is(err, sandboxpolicy.ErrUnavailable) {
			t.Fatalf("expected ErrUnavailable for recreated selected StorageClass, got %v", err)
		}
	})
	t.Run("selected broken RuntimeClass fails closed", func(t *testing.T) {
		src := buildSource(makeDoc(nil), rcFlex, scHome, scNfsA)
		if _, err := src.SandboxTarget(ctx, kataSpec("test-home")); err == nil {
			t.Fatal("expected error for missing selected RuntimeClass")
		}
	})
	t.Run("unapproved StorageClass reports HomeApproved=false", func(t *testing.T) {
		src := buildSource(makeDoc(nil), rcKata, scHome)
		target, err := src.SandboxTarget(ctx, kataSpec("unpinned-sc"))
		if err != nil {
			t.Fatalf("unexpected error for unapproved StorageClass: %v", err)
		}
		if target.HomeApproved {
			t.Fatal("expected unpinned StorageClass to report HomeApproved=false")
		}
	})
}
