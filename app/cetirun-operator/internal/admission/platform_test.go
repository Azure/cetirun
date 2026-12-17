// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxbinding"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxcoordination"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxplatform"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	w "github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
	admissionv1 "k8s.io/api/admission/v1"
	corev1 "k8s.io/api/core/v1"
	nodev1 "k8s.io/api/node/v1"
	storagev1 "k8s.io/api/storage/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
)

func platformFixtureDocument(f fixture, runtimeUID, storageUID types.UID) sandboxplatform.Configuration {
	registration := f.handler.registrations[api.SandboxKata]
	registration.Capabilities.Protocols = []corev1.Protocol{corev1.ProtocolTCP, corev1.ProtocolUDP}
	return sandboxplatform.Configuration{
		Version: "v1", Registrations: map[api.SandboxType]sandbox.Registration{api.SandboxKata: registration},
		RuntimeClasses: map[string]sandboxplatform.RuntimePrerequisite{
			"test-kata": {UID: runtimeUID, Handler: "kata"},
		},
		StorageClasses: map[string]sandboxplatform.StoragePrerequisite{
			"test-home": {UID: storageUID, Provisioner: "storage.example.com/csi"},
		},
		Platforms: map[api.SandboxType]sandboxpolicy.Platform{
			api.SandboxKata: {
				Adapter: sandboxpolicy.AdapterRegistration{
					Name: sandboxpolicy.AzureCNIOverlayCilium, Revision: "synthetic-only", Qualified: true, Available: true,
				},
				Topology: sandboxpolicy.Topology{
					Revision: "synthetic-topology", ManagedPeersComplete: true,
					PodCIDRs: []string{"10.244.0.0/16"}, ServiceCIDRs: []string{"10.96.0.0/12"},
					NodeCIDRs: []string{"192.168.0.0/16"}, ManagementCIDRs: []string{"10.1.0.0/16"},
					MetadataCIDRs: []string{"169.254.169.254/32"}, DNSResolverIPs: []string{"10.96.0.10"},
					DNS: []sandboxpolicy.Peer{{Name: "dns", Namespace: "kube-system", UID: "synthetic-dns", IPs: []string{"10.96.0.10"}}},
					Gateway: []sandboxpolicy.Destination{{
						Peer:  sandboxpolicy.Peer{Name: "gateway", Namespace: "platform", UID: "synthetic-gateway", IPs: []string{"10.96.1.50"}},
						Ports: []api.AgentPolicyPort{{Port: 8443, Protocol: corev1.ProtocolTCP}},
					}},
					Ingress: []sandboxpolicy.Destination{{
						Peer:  sandboxpolicy.Peer{Name: "ingress", Namespace: "platform", UID: "synthetic-ingress", IPs: []string{"10.96.1.60"}},
						Ports: []api.AgentPolicyPort{{Port: 8080, Protocol: corev1.ProtocolTCP}},
					}},
				},
			},
		},
	}
}

func platformFixtureConfig() Config {
	config := testConfig()
	config.PlatformNamespace, config.PlatformConfigMapName = "operator-test", "sandbox-platform"
	config.TeamAssignments = []TeamAssignment{{Team: "engineering", Users: []string{"member"}}}
	return config
}

func newPlatformFixture(t *testing.T) (fixture, *corev1.ConfigMap) {
	t.Helper()
	f := newFixture(t)
	for _, add := range []func() error{
		func() error { return corev1.AddToScheme(f.client.Scheme()) },
		func() error { return nodev1.AddToScheme(f.client.Scheme()) },
		func() error { return storagev1.AddToScheme(f.client.Scheme()) },
	} {
		if err := add(); err != nil {
			t.Fatal(err)
		}
	}
	raw, err := json.Marshal(platformFixtureDocument(f, "runtime-uid", "storage-uid"))
	if err != nil {
		t.Fatal(err)
	}
	config := platformFixtureConfig()
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: config.PlatformConfigMapName, Namespace: config.PlatformNamespace, UID: "platform-uid"},
		Data:       map[string]string{sandboxplatform.ConfigurationKey: string(raw)},
	}
	for _, object := range []client.Object{
		cm,
		&nodev1.RuntimeClass{ObjectMeta: metav1.ObjectMeta{Name: "test-kata", UID: "runtime-uid"}, Handler: "kata"},
		&storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "test-home", UID: "storage-uid"}, Provisioner: "storage.example.com/csi"},
	} {
		if err := f.client.Create(context.Background(), object); err != nil {
			t.Fatal(err)
		}
	}
	f.handler, err = NewHandler(f.client, config)
	if err != nil {
		t.Fatal(err)
	}
	return f, cm
}

func TestPlatformAdmissionProductionFactory(t *testing.T) {
	f, _ := newPlatformFixture(t)
	for _, object := range []client.Object{f.team, f.box, f.policy} {
		requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, object, nil, "administrator")), true, "")
	}
	f.agent.Spec.SandboxRef, f.agent.Spec.Team = "", ""
	response := f.handler.DefaultAgent(context.Background(), requestFor(t, admissionv1.Create, f.agent, nil, "member"))
	requireResponse(t, response, true, "")
	if len(response.Patches) == 0 || f.handler.platformSnapshot != nil || f.handler.registrations != nil {
		t.Fatal("production source must serve request-local decisions without persisting registration state")
	}
	requireResponse(t, f.handler.DefaultAgent(context.Background(), requestFor(t, admissionv1.Create, f.agent, nil, "outsider")), true, "legacy")
	f.agent.Spec.Team = f.team.Name
	requireResponse(t, f.handler.DefaultAgent(context.Background(), requestFor(t, admissionv1.Create, f.agent, nil, "outsider")), false, "assigned Team")
}

func TestNativePlatformAdmissionRequiresIndependentOptIn(t *testing.T) {
	for _, native := range []bool{false, true} {
		t.Run(fmt.Sprintf("native-%t", native), func(t *testing.T) {
			f, cm := newPlatformFixture(t)
			var document sandboxplatform.Configuration
			if err := json.Unmarshal([]byte(cm.Data[sandboxplatform.ConfigurationKey]), &document); err != nil {
				t.Fatal(err)
			}
			registration := document.Registrations[api.SandboxKata]
			registration.Capabilities.Profile = sandbox.ProfileNativeSingleStart
			registration.Capabilities.EnforcementObservation, registration.Capabilities.RestrictiveFailure = false, false
			registration.Capabilities.BlockedPorts = false
			document.Registrations[api.SandboxKata] = registration
			platform := document.Platforms[api.SandboxKata]
			platform.Adapter.Name, platform.Adapter.Qualified = sandboxpolicy.Cilium, false
			document.Platforms[api.SandboxKata] = platform
			raw, err := json.Marshal(document)
			if err != nil {
				t.Fatal(err)
			}
			cm.Data[sandboxplatform.ConfigurationKey] = string(raw)
			ctx := context.Background()
			if err := f.client.Update(ctx, cm); err != nil {
				t.Fatal(err)
			}
			f.policy.Spec.Harnesses.Allowed = []api.AgentType{api.AgentTypeOpenClaw}
			if err := f.client.Update(ctx, f.policy); err != nil {
				t.Fatal(err)
			}
			config := platformFixtureConfig()
			config.NativeExecution = native
			f.handler, err = NewHandler(f.client, config)
			if err != nil {
				t.Fatal(err)
			}
			request := requestFor(t, admissionv1.Create, f.team, nil, "administrator")
			requireResponse(t, f.handler.Validate(ctx, request), native, "")
			f.agent.Spec.Agent.Type = api.AgentTypeOpenClaw
			f.agent.Spec.Team, f.agent.Spec.SandboxRef = "", ""
			request = requestFor(t, admissionv1.Create, f.agent, nil, "member")
			requireResponse(t, f.handler.DefaultAgent(ctx, request), native, "")
			if native {
				candidate := f.policy.DeepCopy()
				candidate.Spec.Network.BlockedCIDRs = []string{"203.0.113.0/24"}
				request = requestFor(t, admissionv1.Update, candidate, f.policy, "administrator")
				requireResponse(t, f.handler.Validate(ctx, request), true, "")
				candidate.Spec.Network.BlockedPorts = []api.AgentPolicyPort{{Port: 18080, Protocol: corev1.ProtocolTCP}}
				request = requestFor(t, admissionv1.Update, candidate, f.policy, "administrator")
				requireResponse(t, f.handler.Validate(ctx, request), false, "blockedPorts")
				registration.Capabilities.BlockedPorts = true
				document.Registrations[api.SandboxKata] = registration
				raw, err = json.Marshal(document)
				if err != nil {
					t.Fatal(err)
				}
				cm.Data[sandboxplatform.ConfigurationKey] = string(raw)
				if err := f.client.Update(ctx, cm); err != nil {
					t.Fatal(err)
				}
				requireResponse(t, f.handler.Validate(ctx, request), true, "")
				candidate.Spec.Network.BlockedPorts[0].Protocol = corev1.ProtocolUDP
				request = requestFor(t, admissionv1.Update, candidate, f.policy, "administrator")
				requireResponse(t, f.handler.Validate(ctx, request), true, "")
				candidate = f.policy.DeepCopy()
				candidate.Spec.Network.AllowedInternalCIDRs = []api.AgentPolicyCIDRRule{
					{CIDR: "10.20.0.0/16", Ports: []api.AgentPolicyPort{{Port: 443}}},
				}
				request = requestFor(t, admissionv1.Update, candidate, f.policy, "administrator")
				requireResponse(t, f.handler.Validate(ctx, request), true, "")
				injected := *f.handler
				injected.platformSource, injected.registrations = nil, document.Registrations
				requireResponse(t, injected.Validate(ctx, request), false, "current platform topology")
				candidate.Spec.Network.AllowedInternalCIDRs[0].CIDR = "192.168.0.0/16"
				request = requestFor(t, admissionv1.Update, candidate, f.policy, "administrator")
				requireResponse(t, f.handler.Validate(ctx, request), false, "internal exceptions")
				candidate = f.policy.DeepCopy()
				candidate.Spec.KubernetesAccess = &api.AgentPolicyAdminKubernetesAccess{
					ServiceAccountName: "operations",
					RoleBindings:       []api.AgentPolicyRoleBinding{{Namespace: "operations", ClusterRoleName: "view"}},
				}
				request = requestFor(t, admissionv1.Update, candidate, f.policy, "administrator")
				requireResponse(t, f.handler.Validate(ctx, request), false, "kubernetesAccess")
				if err := f.client.Update(ctx, candidate); err != nil {
					t.Fatal(err)
				}
				request = requestFor(t, admissionv1.Create, f.agent, nil, "member")
				requireResponse(t, f.handler.DefaultAgent(ctx, request), false, "kubernetesAccess")
			}
			// Deleting a recorded Agent must not require fresh native authorization.
			f.handler.config.NativeExecution = false
			request = requestFor(t, admissionv1.Delete, f.agent, nil, "administrator")
			requireResponse(t, f.handler.Validate(ctx, request), true, "")
		})
	}
}

func TestNativeTopologyFailureReturnsSafeCompatibilityCause(t *testing.T) {
	f, cm := newPlatformFixture(t)
	var document sandboxplatform.Configuration
	if err := json.Unmarshal([]byte(cm.Data[sandboxplatform.ConfigurationKey]), &document); err != nil {
		t.Fatal(err)
	}
	registration := document.Registrations[api.SandboxKata]
	registration.Capabilities.Profile = sandbox.ProfileNativeSingleStart
	registration.Capabilities.EnforcementObservation, registration.Capabilities.RestrictiveFailure = false, false
	document.Registrations[api.SandboxKata] = registration
	platform := document.Platforms[api.SandboxKata]
	platform.Adapter.Name, platform.Adapter.Qualified = sandboxpolicy.Cilium, false
	document.Platforms[api.SandboxKata] = platform
	raw, err := json.Marshal(document)
	if err != nil {
		t.Fatal(err)
	}
	cm.Data[sandboxplatform.ConfigurationKey] = string(raw)
	if err := f.client.Update(context.Background(), cm); err != nil {
		t.Fatal(err)
	}
	config := platformFixtureConfig()
	config.NativeExecution = true
	f.handler, err = NewHandler(f.client, config)
	if err != nil {
		t.Fatal(err)
	}
	f.policy.Spec.Network.AllowedInternalCIDRs = []api.AgentPolicyCIDRRule{{CIDR: "192.168.0.0/16", Ports: []api.AgentPolicyPort{{Port: 443, Protocol: corev1.ProtocolTCP}}}}
	if err := f.client.Update(context.Background(), f.policy); err != nil {
		t.Fatal(err)
	}
	if _, err := f.handler.platformSource.Snapshot(context.Background()); err != nil {
		t.Fatalf("platform snapshot: %v", err)
	}
	response := f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, f.team, nil, "administrator"))
	if response.Allowed || response.Result == nil || response.Result.Details == nil {
		t.Fatalf("native grant response = %+v", response)
	}
	for _, cause := range response.Result.Details.Causes {
		if cause.Type != metav1.CauseType("CetiRunCompatibility") {
			continue
		}
		var issue api.CompatibilityIssue
		if err := json.Unmarshal([]byte(cause.Message), &issue); err != nil {
			t.Fatal(err)
		}
		if issue.Valid() && issue.Code == "network_control_unsupported" {
			return
		}
	}
	t.Fatalf("native grant compatibility causes = %+v", response.Result.Details.Causes)
}

func TestPlatformAdmissionScopesExecutionProfiles(t *testing.T) {
	for _, source := range []string{"platform", "injected"} {
		t.Run(source, func(t *testing.T) {
			f, cm := newPlatformFixture(t)
			var document sandboxplatform.Configuration
			if err := json.Unmarshal([]byte(cm.Data[sandboxplatform.ConfigurationKey]), &document); err != nil {
				t.Fatal(err)
			}
			qualified := document.Registrations[api.SandboxKata]
			qualified.Capabilities.RuntimeClassName = "test-gvisor"
			document.Registrations[api.SandboxGVisor] = qualified
			document.RuntimeClasses["test-gvisor"] = sandboxplatform.RuntimePrerequisite{UID: "gvisor-runtime-uid", Handler: "gvisor"}
			document.Platforms[api.SandboxGVisor] = document.Platforms[api.SandboxKata]
			native := document.Registrations[api.SandboxKata]
			native.Capabilities.Profile = sandbox.ProfileNativeSingleStart
			native.Capabilities.EnforcementObservation, native.Capabilities.RestrictiveFailure = false, false
			native.Capabilities.BlockedPorts = false
			document.Registrations[api.SandboxKata] = native
			platform := document.Platforms[api.SandboxKata]
			platform.Adapter.Name, platform.Adapter.Qualified = sandboxpolicy.Cilium, false
			document.Platforms[api.SandboxKata] = platform
			raw, err := json.Marshal(document)
			if err != nil {
				t.Fatal(err)
			}
			cm.Data[sandboxplatform.ConfigurationKey] = string(raw)
			f.box.Spec.Type = api.SandboxGVisor
			f.policy.Spec.Harnesses.Allowed = []api.AgentType{api.AgentTypeOpenClaw}
			ctx := context.Background()
			for _, object := range []client.Object{cm, f.box, f.policy} {
				if err := f.client.Update(ctx, object); err != nil {
					t.Fatal(err)
				}
			}
			runtimeClass := &nodev1.RuntimeClass{
				ObjectMeta: metav1.ObjectMeta{Name: "test-gvisor", UID: "gvisor-runtime-uid"}, Handler: "gvisor",
			}
			if err := f.client.Create(ctx, runtimeClass); err != nil {
				t.Fatal(err)
			}
			if source == "injected" {
				f.handler.platformSource = nil
				f.handler.registrations = document.Registrations
			}
			for _, object := range []client.Object{f.team, f.box, f.policy} {
				requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, object, nil, "administrator")), true, "")
			}
			alternate := f.policy.DeepCopy()
			alternate.Name, alternate.UID, alternate.ResourceVersion = "alternate-policy", "alternate-policy-uid", ""
			if err := f.client.Create(ctx, alternate); err != nil {
				t.Fatal(err)
			}
			team := f.team.DeepCopy()
			team.Spec.AgentPolicyRef = alternate.Name
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, team, f.team, "administrator")), true, "")

			f.agent.Spec.Agent.Type = api.AgentTypeOpenClaw
			old := admitAgent(t, f.handler, requestFor(t, admissionv1.Create, f.agent, nil, "member"))
			updated := old.DeepCopy()
			requestReauthorization(t, f.handler, updated, "qualified-reauthorization")
			admitAgent(t, f.handler, requestFor(t, admissionv1.Update, updated, old, "administrator"))

			box := f.box.DeepCopy()
			box.Name, box.UID, box.ResourceVersion, box.Spec.Type = "native", "native-sandbox-uid", "", api.SandboxKata
			if err := f.client.Create(ctx, box); err != nil {
				t.Fatal(err)
			}
			f.policy.Spec.SandboxSelection.AllowMultiple = true
			if err := f.client.Update(ctx, f.policy); err != nil {
				t.Fatal(err)
			}
			team = f.team.DeepCopy()
			team.Spec.SandboxRefs = append(team.Spec.SandboxRefs, box.Name)
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, team, f.team, "administrator")), false, "nativeExecution")
			if err := f.client.Update(ctx, team); err != nil {
				t.Fatal(err)
			}
			admitAgent(t, f.handler, requestFor(t, admissionv1.Create, f.agent, nil, "member"))
			requestReauthorization(t, f.handler, updated, "qualified-mixed-team")
			admitAgent(t, f.handler, requestFor(t, admissionv1.Update, updated, old, "administrator"))
			for _, object := range []client.Object{box, f.policy} {
				requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, object, nil, "administrator")), false, "nativeExecution")
			}
			previous := team.DeepCopy()
			team.Spec.SandboxRefs, team.Spec.DefaultSandboxRef = []string{box.Name}, box.Name
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, team, previous, "administrator")), false, "nativeExecution")
			if err := f.client.Update(ctx, team); err != nil {
				t.Fatal(err)
			}
			f.agent.Spec.SandboxRef = box.Name
			request := requestFor(t, admissionv1.Create, f.agent, nil, "member")
			requireResponse(t, f.handler.DefaultAgent(ctx, request), false, "nativeExecution")
			updated = old.DeepCopy()
			updated.Spec.SandboxRef = box.Name
			requestReauthorization(t, f.handler, updated, "native-reauthorization")
			request = requestFor(t, admissionv1.Update, updated, old, "administrator")
			requireResponse(t, f.handler.DefaultAgent(ctx, request), false, "nativeExecution")
			requireResponse(t, f.handler.Validate(ctx, request), false, "nativeExecution")

			f.handler.config.NativeExecution = true
			admitAgent(t, f.handler, request)
		})
	}
}

func TestPlatformAdmissionNoLastKnownGoodFallback(t *testing.T) {
	for _, failure := range []string{"missing", "malformed", "unqualified", "runtime replaced", "storage replaced"} {
		t.Run(failure, func(t *testing.T) {
			f, cm := newPlatformFixture(t)
			request := requestFor(t, admissionv1.Create, f.team, nil, "administrator")
			requireResponse(t, f.handler.Validate(context.Background(), request), true, "")
			switch failure {
			case "missing":
				if err := f.client.Delete(context.Background(), cm); err != nil {
					t.Fatal(err)
				}
			case "malformed", "unqualified":
				if failure == "malformed" {
					cm.Data[sandboxplatform.ConfigurationKey] = `{"invalid":"do-not-log-this-platform-value"}`
				} else {
					cm.Data[sandboxplatform.ConfigurationKey] = strings.ReplaceAll(cm.Data[sandboxplatform.ConfigurationKey], `"qualified":true`, `"qualified":false`)
				}
				if err := f.client.Update(context.Background(), cm); err != nil {
					t.Fatal(err)
				}
			case "runtime replaced":
				current := &nodev1.RuntimeClass{}
				key := client.ObjectKey{Name: "test-kata"}
				if err := f.client.Get(context.Background(), key, current); err != nil {
					t.Fatal(err)
				}
				current.UID = "replacement-runtime"
				if err := f.client.Update(context.Background(), current); err != nil {
					t.Fatal(err)
				}
			case "storage replaced":
				current := &storagev1.StorageClass{}
				if err := f.client.Get(context.Background(), client.ObjectKey{Name: "test-home"}, current); err != nil {
					t.Fatal(err)
				}
				current.UID = "replacement-storage"
				if err := f.client.Update(context.Background(), current); err != nil {
					t.Fatal(err)
				}
			}
			response := f.handler.Validate(context.Background(), request)
			requireResponse(t, response, false, "dependencies are unavailable")
			if response.Result.Code != 503 || strings.Contains(response.Result.Message, "do-not-log") {
				t.Fatal("dependency failure must be explicit and payload-free")
			}
		})
	}
}

type platformInterceptReader struct {
	client.Reader
	before func(context.Context, client.Object) error
}

func (r platformInterceptReader) Get(ctx context.Context, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
	if r.before != nil {
		if err := r.before(ctx, object); err != nil {
			return err
		}
	}
	return r.Reader.Get(ctx, key, object, options...)
}

type phaseDriftPlatformSource struct {
	inner         *sandboxplatform.KubernetesSource
	mutate        func(context.Context) error
	snapshotCalls int
	targetCalls   int
	mutatedPhase  string
	mutatedMethod string
}

func (s *phaseDriftPlatformSource) Snapshot(ctx context.Context) (sandboxplatform.Snapshot, error) {
	s.snapshotCalls++
	if s.snapshotCalls == 2 && s.mutatedPhase == "" {
		s.mutatedPhase = "recheck"
		s.mutatedMethod = "Snapshot"
		if err := s.mutate(ctx); err != nil {
			return sandboxplatform.Snapshot{}, err
		}
	}
	return s.inner.Snapshot(ctx)
}

func (s *phaseDriftPlatformSource) SandboxTarget(ctx context.Context, spec api.SandboxSpec) (sandboxplatform.SandboxTarget, error) {
	s.targetCalls++
	if s.targetCalls == 2 && s.mutatedPhase == "" {
		s.mutatedPhase = "recheck"
		s.mutatedMethod = "SandboxTarget"
		if err := s.mutate(ctx); err != nil {
			return sandboxplatform.SandboxTarget{}, err
		}
	}
	return s.inner.SandboxTarget(ctx, spec)
}

func TestPlatformAdmissionRechecksBeforeAuthorizing(t *testing.T) {
	f, cm := newPlatformFixture(t)
	drift := &phaseDriftPlatformSource{
		inner: f.handler.platformSource.(*sandboxplatform.KubernetesSource),
		mutate: func(ctx context.Context) error {
			cm.Annotations = map[string]string{"example.com/revision": "changed"}
			return f.client.Update(ctx, cm)
		},
	}
	f.handler.platformSource = drift
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, f.team, nil, "administrator")), false, "dependencies")
	if drift.snapshotCalls != 2 || drift.targetCalls != 0 || drift.mutatedPhase != "recheck" || drift.mutatedMethod != "Snapshot" {
		t.Fatalf("unexpected Snapshot drift phase: calls=(snapshot:%d target:%d) mutated=(%s,%s)",
			drift.snapshotCalls, drift.targetCalls, drift.mutatedPhase, drift.mutatedMethod)
	}
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, f.team, nil, "administrator")), true, "")
	if drift.snapshotCalls != 4 {
		t.Fatalf("expected second Validate to run capture+recheck (4 total Snapshot calls), got %d", drift.snapshotCalls)
	}
}

func TestPlatformAdmissionOutageDoesNotBlockIndependentRequests(t *testing.T) {
	f, cm := newPlatformFixture(t)
	if err := f.client.Delete(context.Background(), cm); err != nil {
		t.Fatal(err)
	}
	legacy := f.agent.DeepCopy()
	legacy.Spec.Team, legacy.Spec.SandboxRef = "", ""
	plain := f.policy.DeepCopy()
	plain.Name = "unreferenced"
	requests := []admission.Request{
		requestFor(t, admissionv1.Create, legacy, nil, "unassigned-member"),
		requestFor(t, admissionv1.Delete, f.agent, nil, "member"),
		requestFor(t, admissionv1.Create, plain, nil, "administrator"),
		requestFor(t, admissionv1.Delete, plain, nil, "administrator"),
		requestFor(t, admissionv1.Update, f.team, f.team.DeepCopy(), "member"),
	}
	status := requestFor(t, admissionv1.Update, f.agent, f.agent.DeepCopy(), testController)
	status.SubResource = "status"
	requests = append(requests, status)
	held := f.agent.DeepCopy()
	now := metav1.Now()
	held.DeletionTimestamp = &now
	held.Finalizers = append(held.Finalizers, sandbox.HoldFinalizer)
	deleting := f.agent.DeepCopy()
	deleting.DeletionTimestamp = &now
	cleanup := requestFor(t, admissionv1.Update, deleting, held, testController)
	requests = append(requests, cleanup)
	for i, request := range requests {
		t.Run(fmt.Sprint(i), func(t *testing.T) {
			requireResponse(t, f.handler.Validate(context.Background(), request), true, "")
		})
	}
	requireResponse(t, f.handler.DefaultAgent(context.Background(), requests[0]), true, "legacy")
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Delete, f.policy, nil, "administrator")), false, "referenced")
}

func TestPlatformAdmissionSuspensionOnly(t *testing.T) {
	for _, mode := range []string{ValidationStrict, ValidationCompatible} {
		for _, failure := range []string{"missing", "malformed"} {
			t.Run(mode+"/"+failure, func(t *testing.T) {
				f, cm := newPlatformFixture(t)
				f.handler.config.ValidationMode = mode
				stampFixtureAuthorization(t, f)
				f.agent.Finalizers = append(f.agent.Finalizers, sandbox.HoldFinalizer, sandbox.PreparationFinalizer)
				suspended := f.agent.DeepCopy()
				suspended.Spec.Suspended = true
				suspended.Generation++
				suspended.ManagedFields = []metav1.ManagedFieldsEntry{{
					Manager: "synthetic-client", Operation: metav1.ManagedFieldsOperationUpdate, APIVersion: api.GroupVersion.String(),
				}}
				reauthorized := suspended.DeepCopy()
				requestReauthorization(t, f.handler, reauthorized, "synthetic-suspension-request")
				if failure == "missing" {
					if err := f.client.Delete(context.Background(), cm); err != nil {
						t.Fatal(err)
					}
				} else {
					cm.Data[sandboxplatform.ConfigurationKey] = `{"invalid":"synthetic-invalid-platform"}`
					if err := f.client.Update(context.Background(), cm); err != nil {
						t.Fatal(err)
					}
				}
				source, reads := f.handler.platformSource, 0
				f.handler.platformSource = platformSnapshotFunc(func(ctx context.Context) (sandboxplatform.Snapshot, error) {
					reads++
					return source.Snapshot(ctx)
				})
				for _, user := range []string{"administrator", "member", "outsider", testController, "system:anonymous"} {
					for _, explicitFalse := range []bool{false, true} {
						t.Run(fmt.Sprintf("%s/explicit-false=%v", user, explicitFalse), func(t *testing.T) {
							request := requestFor(t, admissionv1.Update, suspended, f.agent, user)
							if explicitFalse {
								addUnknownField(t, &request.OldObject, "spec", "suspended", false)
							}
							if mode == ValidationCompatible {
								for _, raw := range []*runtime.RawExtension{&request.Object, &request.OldObject} {
									for _, section := range []string{"spec", "status"} {
										addUnknownField(t, raw, section, "futureCounter", json.Number("9007199254740992"))
									}
								}
							}
							allowed := user == "administrator" || user == "member"
							message := "authenticated assigned Team member"
							if allowed {
								message = "suspension-only"
								mutation := f.handler.DefaultAgent(context.Background(), request)
								requireResponse(t, mutation, true, "")
								if len(mutation.Patches) != 0 {
									t.Fatal("suspension must not change defaults or authorization")
								}
							}
							before := reads
							requireResponse(t, f.handler.Validate(context.Background(), request), allowed, message)
							if reads != before {
								t.Fatal("suspension or caller-authority checks consulted platform inventory")
							}
						})
					}
				}
				for _, test := range []struct {
					name string
					edit func(*admission.Request)
				}{
					{"creation", func(r *admission.Request) {
						r.Operation, r.OldObject = admissionv1.Create, runtime.RawExtension{}
					}},
					{"resume", func(r *admission.Request) {
						addUnknownField(t, &r.OldObject, "spec", "suspended", true)
						addUnknownField(t, &r.Object, "spec", "suspended", false)
					}},
					{"already suspended", func(r *admission.Request) {
						addUnknownField(t, &r.OldObject, "spec", "suspended", true)
					}},
					{"no transition", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "spec", "suspended", false)
					}},
					{"Team binding", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "spec", "team", "another-team")
					}},
					{"Sandbox binding", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "spec", "sandboxRef", "another-sandbox")
					}},
					{"model", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "spec", "model", "another-model")
					}},
					{"Secret reference", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "spec", "gatewayTokenSecretRef", "another-secret")
					}},
					{"labels", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "metadata", "labels", map[string]string{"example.com/note": "changed"})
					}},
					{"annotations", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "metadata", "annotations", map[string]string{
							sandboxbinding.AuthorizationAnnotation: f.agent.Annotations[sandboxbinding.AuthorizationAnnotation],
							"example.com/note":                     "changed",
						})
					}},
					{"finalizers", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "metadata", "finalizers", append(suspended.GetFinalizers(), "example.com/other"))
					}},
					{"owner references", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "metadata", "ownerReferences", []metav1.OwnerReference{{
							APIVersion: api.GroupVersion.String(), Kind: "Team", Name: f.team.Name, UID: f.team.UID,
						}})
					}},
					{"authorization record", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "metadata", "annotations", map[string]string{
							sandboxbinding.AuthorizationAnnotation: "synthetic-invalid-authorization",
						})
					}},
					{"reauthorization", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "metadata", "annotations", reauthorized.Annotations)
					}},
					{"UID", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "metadata", "uid", "replacement-agent")
					}},
					{"resourceVersion", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "metadata", "resourceVersion", "2")
					}},
					{"status", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "status", "phase", api.PhaseReady)
					}},
					{"future nested spec", func(r *admission.Request) {
						addUnknownField(t, &r.Object, "spec", "agent", map[string]any{
							"type": api.AgentTypeHermes, "futureCapability": true,
						})
					}},
				} {
					t.Run(test.name, func(t *testing.T) {
						request := requestFor(t, admissionv1.Update, suspended, f.agent, "administrator")
						test.edit(&request)
						requireResponse(t, f.handler.Validate(context.Background(), request), false, "")
					})
				}
				for _, section := range []string{"spec", "metadata", "status", "futureSection"} {
					t.Run("changed future field/"+section, func(t *testing.T) {
						request := requestFor(t, admissionv1.Update, suspended, f.agent, "administrator")
						addUnknownField(t, &request.OldObject, section, "futureCounter", json.Number("9007199254740992"))
						addUnknownField(t, &request.Object, section, "futureCounter", json.Number("9007199254740993"))
						requireResponse(t, f.handler.Validate(context.Background(), request), false, "")
					})
				}
			})
		}
	}
}

func TestPlatformAdmissionReadsRespectTotalDeadline(t *testing.T) {
	f, _ := newPlatformFixture(t)
	reader := platformInterceptReader{Reader: f.client, before: func(ctx context.Context, object client.Object) error {
		if _, ok := object.(*corev1.ConfigMap); ok {
			<-ctx.Done()
			return ctx.Err()
		}
		return nil
	}}
	handler, err := NewHandler(reader, platformFixtureConfig())
	if err != nil {
		t.Fatal(err)
	}
	handler.requestTimeout = 10 * time.Millisecond
	begin := time.Now()
	requireResponse(t, handler.Validate(context.Background(), requestFor(t, admissionv1.Create, f.team, nil, "administrator")), false, "dependencies")
	if time.Since(begin) > time.Second {
		t.Fatal("source reads exceeded the request budget")
	}
}

type platformSnapshotFunc func(context.Context) (sandboxplatform.Snapshot, error)

func (f platformSnapshotFunc) Snapshot(ctx context.Context) (sandboxplatform.Snapshot, error) {
	return f(ctx)
}

func TestPlatformAdmissionRejectsStaleAndFutureSnapshots(t *testing.T) {
	for _, observed := range []time.Time{{}, time.Now().Add(-time.Hour), time.Now().Add(time.Hour)} {
		f, _ := newPlatformFixture(t)
		source := f.handler.platformSource
		f.handler.platformSource = platformSnapshotFunc(func(ctx context.Context) (sandboxplatform.Snapshot, error) {
			snapshot, err := source.Snapshot(ctx)
			snapshot.ObservedAt = observed
			return snapshot, err
		})
		requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, f.team, nil, "administrator")), false, "dependencies")
	}
}

func TestPlatformAdmissionConcurrentRequestsDoNotShareSnapshots(t *testing.T) {
	f, _ := newPlatformFixture(t)
	request := requestFor(t, admissionv1.Create, f.team, nil, "administrator")
	var group sync.WaitGroup
	responses := make(chan admission.Response, 12)
	for range cap(responses) {
		group.Go(func() { responses <- f.handler.Validate(context.Background(), request) })
	}
	group.Wait()
	close(responses)
	for response := range responses {
		requireResponse(t, response, true, "")
	}
	if f.handler.platformSnapshot != nil {
		t.Fatal("request snapshot escaped to the shared handler")
	}
}

func newMixedPoolPlatformFixture(t *testing.T, kataAllowed []string) (fixture, *corev1.ConfigMap, sandboxplatform.Configuration) {
	t.Helper()
	f, cm := newPlatformFixture(t)
	f.handler.config.NativeExecution = true
	skillsOff := false
	var doc sandboxplatform.Configuration
	if err := json.Unmarshal([]byte(cm.Data[sandboxplatform.ConfigurationKey]), &doc); err != nil {
		t.Fatal(err)
	}
	doc.Version = "v2"
	kataReg := doc.Registrations[api.SandboxKata]
	kataReg.AllowedHomeStorageClasses = kataAllowed
	doc.Registrations[api.SandboxKata] = kataReg
	doc.RuntimeClasses["flex-site-a"] = sandboxplatform.RuntimePrerequisite{UID: "rc-flex-a", Handler: "runc"}
	doc.StorageClasses["nfs-site-a"] = sandboxplatform.StoragePrerequisite{UID: "sc-nfs-a", Provisioner: "nfs.csi.k8s.io"}
	doc.StorageClasses["nfs-site-b"] = sandboxplatform.StoragePrerequisite{UID: "sc-nfs-b", Provisioner: "nfs.csi.k8s.io"}
	flexPlatform := doc.Platforms[api.SandboxKata]
	flexPlatform.Adapter = sandboxpolicy.AdapterRegistration{Name: sandboxpolicy.Cilium, Revision: "1.20.5", Available: true}
	flexCaps := sandbox.Capabilities{
		Profile: sandbox.ProfileNativeSingleStart, RuntimeClassName: "flex-site-a", Revision: "flex-rev",
		HostResourceLimits: true, PerContainerResourceLimits: true, RequirePerContainerResourceLimits: true,
		ReadOnlyRootFilesystem: true,
		HomeAccessModes:        []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOncePod},
		IPFamilies:             []corev1.IPFamily{corev1.IPv4Protocol},
		Protocols:              []corev1.Protocol{corev1.ProtocolTCP, corev1.ProtocolUDP},
		GuestExternalNetwork:   true, DenyPrecedence: true, NodeTraffic: true, DNSIPRestrictions: true,
		AuthenticatedIngress: true, DisabledIngress: true, SkillsStorage: &skillsOff,
	}
	doc.Pools = map[string]sandboxplatform.PoolConfiguration{
		"flex-site-a": {
			Type:                      api.SandboxContainer,
			Registration:              sandbox.Registration{Available: true, Capabilities: flexCaps},
			Platform:                  flexPlatform,
			AllowedHomeStorageClasses: []string{"nfs-site-a"},
			AllowedTeams:              []string{"flex-team-a"},
		},
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	cm.Data[sandboxplatform.ConfigurationKey] = string(raw)
	if err := f.client.Update(context.Background(), cm); err != nil {
		t.Fatal(err)
	}
	for _, obj := range []client.Object{
		&nodev1.RuntimeClass{ObjectMeta: metav1.ObjectMeta{Name: "flex-site-a", UID: "rc-flex-a"}, Handler: "runc"},
		&storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-a", UID: "sc-nfs-a"}, Provisioner: "nfs.csi.k8s.io"},
		&storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-b", UID: "sc-nfs-b"}, Provisioner: "nfs.csi.k8s.io"},
	} {
		if err := f.client.Create(context.Background(), obj); err != nil {
			t.Fatal(err)
		}
	}
	return f, cm, doc
}

func TestPlatformAdmissionNamedPools(t *testing.T) {
	f, cm, doc := newMixedPoolPlatformFixture(t, nil)
	flexPlatform := doc.Pools["flex-site-a"].Platform
	flexCaps := doc.Pools["flex-site-a"].Registration.Capabilities
	f.policy.Spec.Skills.Allowed = []string{"pdf-tools"}
	if err := f.client.Update(context.Background(), f.policy); err != nil {
		t.Fatal(err)
	}

	// Sandbox admission validates pool existence, exact type, allowed StorageClass, and access mode.
	flexBox := f.box.DeepCopy()
	flexBox.Name, flexBox.UID, flexBox.ResourceVersion = "flex-box-a", "flex-box-a-uid", ""
	flexBox.Spec.Type = api.SandboxContainer
	flexBox.Spec.Pool = "flex-site-a"
	flexBox.Spec.Storage.Home.StorageClassName = "nfs-site-a"
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, flexBox, nil, "administrator")), true, "")

	badPool := flexBox.DeepCopy()
	badPool.Spec.Pool = "unregistered-pool"
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, badPool, nil, "administrator")), false, "Not found")

	badType := flexBox.DeepCopy()
	badType.Spec.Type = api.SandboxKata
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, badType, nil, "administrator")), false, "does not match registered pool")

	badSC := flexBox.DeepCopy()
	badSC.Spec.Storage.Home.StorageClassName = "nfs-site-b"
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, badSC, nil, "administrator")), false, "not allowed for pool")

	badMode := flexBox.DeepCopy()
	badMode.Spec.Storage.Home.AccessMode = corev1.ReadWriteOnce
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, badMode, nil, "administrator")), false, "not supported by pool")

	// Default runtime allowedHomeStorageClasses restricts unpooled Sandboxes to their configured classes.
	kataReg := doc.Registrations[api.SandboxKata]
	kataReg.AllowedHomeStorageClasses = []string{"test-home"}
	doc.Registrations[api.SandboxKata] = kataReg
	rawScoped, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	cm.Data[sandboxplatform.ConfigurationKey] = string(rawScoped)
	if err := f.client.Update(context.Background(), cm); err != nil {
		t.Fatal(err)
	}
	kataFlexSC := f.box.DeepCopy()
	kataFlexSC.Name, kataFlexSC.UID, kataFlexSC.ResourceVersion = "kata-with-flex-sc", "kata-flex-uid", ""
	kataFlexSC.Spec.Storage.Home.StorageClassName = "nfs-site-a"
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, kataFlexSC, nil, "administrator")), false, `not allowed for runtime "kata"`)
	kataAllowedSC := kataFlexSC.DeepCopy()
	kataAllowedSC.Spec.Storage.Home.StorageClassName = "test-home"
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, kataAllowedSC, nil, "administrator")), true, "")

	if err := f.client.Create(context.Background(), flexBox); err != nil {
		t.Fatal(err)
	}

	// Team admission enforces allowedTeams and Team-level skillsStorage: false on create and post-Agent update.
	wrongTeam := &api.Team{
		ObjectMeta: metav1.ObjectMeta{Name: "flex-team-b", UID: "flex-team-b-uid"},
		Spec:       api.TeamSpec{AgentPolicyRef: f.policy.Name, SandboxRefs: []string{flexBox.Name}, DefaultSandboxRef: flexBox.Name},
	}
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, wrongTeam, nil, "administrator")), false, "not permitted")

	flexTeam := &api.Team{
		ObjectMeta: metav1.ObjectMeta{Name: "flex-team-a", UID: "flex-team-a-uid"},
		Spec:       api.TeamSpec{AgentPolicyRef: f.policy.Name, SandboxRefs: []string{flexBox.Name}, DefaultSandboxRef: flexBox.Name},
	}
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, flexTeam, nil, "administrator")), true, "")

	flexTeamWithSkills := flexTeam.DeepCopy()
	flexTeamWithSkills.Spec.Skills = []string{"pdf-tools"}
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, flexTeamWithSkills, nil, "administrator")), false, "does not support Team skills")

	flexTeamWithStorage := flexTeam.DeepCopy()
	flexTeamWithStorage.Spec.SkillStorage = &api.SkillStorageSpec{ResourceGroup: "rg", StorageAccount: "acct", ContainerName: "skills"}
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, flexTeamWithStorage, nil, "administrator")), false, "does not support Team skillStorage")

	if err := f.client.Create(context.Background(), flexTeam); err != nil {
		t.Fatal(err)
	}

	// Post-Agent Team update that only modifies skills or skillStorage (sameTeamPolicy == true) must be rejected.
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, flexTeamWithSkills, flexTeam, "administrator")), false, "does not support Team skills")
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, flexTeamWithStorage, flexTeam, "administrator")), false, "does not support Team skills")

	// Dedicated AKS Kata Team keeps skills working on the same cluster.
	aksTeamWithSkills := f.team.DeepCopy()
	aksTeamWithSkills.Spec.Skills = []string{"pdf-tools"}
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, aksTeamWithSkills, f.team, "administrator")), true, "")

	// Agent creation on skillsStorage=false pool rejects non-empty skillOverrides.add and permits empty overrides.
	flexAgent := f.agent.DeepCopy()
	flexAgent.Name, flexAgent.UID, flexAgent.ResourceVersion = "flex-agent", "flex-agent-uid", ""
	flexAgent.Spec.Team, flexAgent.Spec.SandboxRef = flexTeam.Name, flexBox.Name
	stampFixtureAuthorization(t, fixture{agent: flexAgent, team: flexTeam, box: flexBox, policy: f.policy})
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, flexAgent, nil, "administrator")), true, "")

	flexAgentOverride := flexAgent.DeepCopy()
	flexAgentOverride.Spec.SkillOverrides.Add = []string{"npm:@example/tool"}
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Create, flexAgentOverride, nil, "administrator")), false, "skillOverrides.add")

	// Switching a Sandbox to an empty-only pool with the same HOME class must be rejected
	// while a suspended Agent selecting that Sandbox still has spec.skillOverrides.add.
	skillsOn := true
	skillsCaps := flexCaps
	skillsCaps.SkillsStorage = &skillsOn
	doc.Pools["flex-skills-a"] = sandboxplatform.PoolConfiguration{
		Type:                      api.SandboxContainer,
		Registration:              sandbox.Registration{Available: true, Capabilities: skillsCaps},
		Platform:                  flexPlatform,
		AllowedHomeStorageClasses: []string{"nfs-site-a"},
		AllowedTeams:              []string{"flex-team-a", "flex-switch-team"},
	}
	doc.Pools["flex-site-a"] = sandboxplatform.PoolConfiguration{
		Type:                      api.SandboxContainer,
		Registration:              sandbox.Registration{Available: true, Capabilities: flexCaps},
		Platform:                  flexPlatform,
		AllowedHomeStorageClasses: []string{"nfs-site-a"},
		AllowedTeams:              []string{"flex-team-a", "flex-switch-team"},
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	cm.Data[sandboxplatform.ConfigurationKey] = string(raw)
	if err := f.client.Update(context.Background(), cm); err != nil {
		t.Fatal(err)
	}

	switchBox := flexBox.DeepCopy()
	switchBox.Name, switchBox.UID, switchBox.ResourceVersion = "flex-switch-box", "flex-switch-box-uid", ""
	switchBox.Spec.Pool = "flex-skills-a"
	if err := f.client.Create(context.Background(), switchBox); err != nil {
		t.Fatal(err)
	}
	switchTeam := &api.Team{
		ObjectMeta: metav1.ObjectMeta{Name: "flex-switch-team", UID: "flex-switch-team-uid"},
		Spec:       api.TeamSpec{AgentPolicyRef: f.policy.Name, SandboxRefs: []string{switchBox.Name}, DefaultSandboxRef: switchBox.Name},
	}
	if err := f.client.Create(context.Background(), switchTeam); err != nil {
		t.Fatal(err)
	}
	suspendedOverrideAgent := f.agent.DeepCopy()
	suspendedOverrideAgent.Name, suspendedOverrideAgent.UID, suspendedOverrideAgent.ResourceVersion = "flex-suspended-override", "flex-suspended-override-uid", ""
	suspendedOverrideAgent.Spec.Team, suspendedOverrideAgent.Spec.SandboxRef = switchTeam.Name, switchBox.Name
	suspendedOverrideAgent.Spec.Suspended = true
	suspendedOverrideAgent.Spec.SkillOverrides.Add = []string{"npm:@example/tool"}
	stampFixtureAuthorization(t, fixture{agent: suspendedOverrideAgent, team: switchTeam, box: switchBox, policy: f.policy})
	if err := f.client.Create(context.Background(), suspendedOverrideAgent); err != nil {
		t.Fatal(err)
	}

	switchedToEmpty := switchBox.DeepCopy()
	switchedToEmpty.Spec.Pool = "flex-site-a"
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, switchedToEmpty, switchBox, "administrator")), false, "skillOverrides.add")

	// Clearing the suspended Agent's override permits switching the Sandbox to the empty-only pool.
	suspendedOverrideAgent.Spec.SkillOverrides.Add = nil
	if err := f.client.Update(context.Background(), suspendedOverrideAgent); err != nil {
		t.Fatal(err)
	}
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, switchedToEmpty, switchBox, "administrator")), true, "")

	// When a referenced pool is temporarily missing or registered under the wrong type,
	// adding Team skills or skillStorage must fail closed, while clearing existing skills remains allowed.
	docMissingPool := doc
	docMissingPool.Pools = map[string]sandboxplatform.PoolConfiguration{"flex-skills-a": doc.Pools["flex-skills-a"]}
	raw, err = json.Marshal(docMissingPool)
	if err != nil {
		t.Fatal(err)
	}
	cm.Data[sandboxplatform.ConfigurationKey] = string(raw)
	if err := f.client.Update(context.Background(), cm); err != nil {
		t.Fatal(err)
	}
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, flexTeamWithSkills, flexTeam, "administrator")), false, "not registered")
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, flexTeamWithStorage, flexTeam, "administrator")), false, "not registered")
	// Clearing existing skills/skillStorage on a Team whose pool is missing must remain possible.
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, flexTeam, flexTeamWithSkills, "administrator")), true, "")
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, flexTeam, flexTeamWithStorage, "administrator")), true, "")

	// Pool registered under the wrong type also rejects adding skills/skillStorage while permitting clear.
	wrongTypePool := doc.Pools["flex-site-a"]
	wrongTypePool.Type = api.SandboxKata
	wrongTypePool.Registration.Capabilities.PerContainerResourceLimits = false
	wrongTypePool.Registration.Capabilities.RequirePerContainerResourceLimits = false
	docWrongType := doc
	docWrongType.Pools = map[string]sandboxplatform.PoolConfiguration{
		"flex-skills-a": doc.Pools["flex-skills-a"],
		"flex-site-a":   wrongTypePool,
	}
	raw, err = json.Marshal(docWrongType)
	if err != nil {
		t.Fatal(err)
	}
	cm.Data[sandboxplatform.ConfigurationKey] = string(raw)
	if err := f.client.Update(context.Background(), cm); err != nil {
		t.Fatal(err)
	}
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, flexTeamWithSkills, flexTeam, "administrator")), false, "does not match registered pool")
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, flexTeamWithStorage, flexTeam, "administrator")), false, "does not match registered pool")
	requireResponse(t, f.handler.Validate(context.Background(), requestFor(t, admissionv1.Update, flexTeam, flexTeamWithSkills, "administrator")), true, "")
}

func TestPlatformAdmissionUnreferencedSandboxIgnoresUnrelatedBrokenPins(t *testing.T) {
	ctx := context.Background()
	breakDeleted := func(t *testing.T, cl client.Client) {
		t.Helper()
		if err := cl.Delete(ctx, &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-b"}}); err != nil {
			t.Fatal(err)
		}
	}
	breakRecreated := func(t *testing.T, cl client.Client) {
		t.Helper()
		sc := &storagev1.StorageClass{}
		if err := cl.Get(ctx, client.ObjectKey{Name: "nfs-site-b"}, sc); err != nil {
			t.Fatal(err)
		}
		sc.UID = "sc-nfs-b-recreated"
		if err := cl.Update(ctx, sc); err != nil {
			t.Fatal(err)
		}
	}

	// Default registration cases (with and without allowedHomeStorageClasses).
	for _, scenario := range []struct {
		name        string
		kataAllowed []string
		breakPin    func(t *testing.T, cl client.Client)
	}{
		{name: "default without allowlist and deleted unrelated StorageClass", kataAllowed: nil, breakPin: breakDeleted},
		{name: "default with allowlist and recreated unrelated StorageClass", kataAllowed: []string{"test-home"}, breakPin: breakRecreated},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			f, _, _ := newMixedPoolPlatformFixture(t, scenario.kataAllowed)
			scenario.breakPin(t, f.client)

			healthyKata := f.box.DeepCopy()
			healthyKata.Name, healthyKata.UID, healthyKata.ResourceVersion = "unreferenced-kata-healthy", "unreferenced-kata-uid", ""
			healthyKata.Spec.Storage.Home.StorageClassName = "test-home"
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, healthyKata, nil, "administrator")), true, "")

			if len(scenario.kataAllowed) > 0 {
				disallowedKata := healthyKata.DeepCopy()
				disallowedKata.Name = "unreferenced-kata-disallowed"
				disallowedKata.Spec.Storage.Home.StorageClassName = "nfs-site-a"
				requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, disallowedKata, nil, "administrator")), false, `not allowed for runtime "kata"`)
			} else {
				brokenChoice := healthyKata.DeepCopy()
				brokenChoice.Name = "unreferenced-kata-broken-sc"
				brokenChoice.Spec.Storage.Home.StorageClassName = "nfs-site-b"
				requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, brokenChoice, nil, "administrator")), false, "dependencies are unavailable")

				unapprovedChoice := healthyKata.DeepCopy()
				unapprovedChoice.Name = "unreferenced-kata-unapproved-sc"
				unapprovedChoice.Spec.Storage.Home.StorageClassName = "unpinned-sc"
				requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, unapprovedChoice, nil, "administrator")), false, "is not approved")
			}

			// Full snapshot checks remain enforced for referenced Sandboxes, Teams, and Agent execution.
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, f.box.DeepCopy(), f.box, "administrator")), false, "dependencies are unavailable")
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, f.team.DeepCopy(), nil, "administrator")), false, "dependencies are unavailable")
			f.agent.Spec.Team, f.agent.Spec.SandboxRef = "", ""
			requireResponse(t, f.handler.DefaultAgent(ctx, requestFor(t, admissionv1.Create, f.agent, nil, "member")), false, "dependencies are unavailable")

			if f.handler.sandboxTarget != nil || f.handler.sandboxTargetSpec != nil || f.handler.platformSnapshot != nil {
				t.Fatal("request-local platform target state escaped to shared handler")
			}
		})
	}

	// Distinct named-pool case under a broken unrelated pin.
	t.Run("named pool ignores broken unrelated StorageClass pin", func(t *testing.T) {
		f, _, _ := newMixedPoolPlatformFixture(t, []string{"test-home"})
		breakDeleted(t, f.client)

		healthyFlex := f.box.DeepCopy()
		healthyFlex.Name, healthyFlex.UID, healthyFlex.ResourceVersion = "unreferenced-flex-healthy", "unreferenced-flex-uid", ""
		healthyFlex.Spec.Type = api.SandboxContainer
		healthyFlex.Spec.Pool = "flex-site-a"
		healthyFlex.Spec.Storage.Home.StorageClassName = "nfs-site-a"
		requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, healthyFlex, nil, "administrator")), true, "")

		disallowedFlex := healthyFlex.DeepCopy()
		disallowedFlex.Name = "unreferenced-flex-disallowed"
		disallowedFlex.Spec.Storage.Home.StorageClassName = "nfs-site-b"
		requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, disallowedFlex, nil, "administrator")), false, "not allowed for pool")
	})

	// End-of-request recheck catches concurrent ConfigMap drift strictly in the recheck phase.
	t.Run("rechecks selected target before authorizing", func(t *testing.T) {
		f, cm := newPlatformFixture(t)
		drift := &phaseDriftPlatformSource{
			inner: f.handler.platformSource.(*sandboxplatform.KubernetesSource),
			mutate: func(ctx context.Context) error {
				cm.Annotations = map[string]string{"example.com/revision": "changed"}
				return f.client.Update(ctx, cm)
			},
		}
		f.handler.platformSource = drift
		unreferenced := f.box.DeepCopy()
		unreferenced.Name, unreferenced.UID, unreferenced.ResourceVersion = "unreferenced-drift", "unreferenced-drift-uid", ""
		requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, unreferenced, nil, "administrator")), false, "dependencies")
		if drift.targetCalls != 2 || drift.snapshotCalls != 0 || drift.mutatedPhase != "recheck" || drift.mutatedMethod != "SandboxTarget" {
			t.Fatalf("unexpected SandboxTarget drift phase: calls=(snapshot:%d target:%d) mutated=(%s,%s)",
				drift.snapshotCalls, drift.targetCalls, drift.mutatedPhase, drift.mutatedMethod)
		}
		requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Create, unreferenced, nil, "administrator")), true, "")
		if drift.targetCalls != 4 {
			t.Fatalf("expected second Validate to run capture+recheck (4 total SandboxTarget calls), got %d", drift.targetCalls)
		}
	})
}

func TestPlatformAdmissionTerminatingSandboxFinalizerRemovalAllowsRetiredStorage(t *testing.T) {
	ctx := context.Background()
	for _, retirement := range []struct {
		name   string
		retire func(t *testing.T, f fixture, cm *corev1.ConfigMap, doc sandboxplatform.Configuration)
	}{
		{
			name: "retired StorageClass removed from platform.json",
			retire: func(t *testing.T, f fixture, cm *corev1.ConfigMap, doc sandboxplatform.Configuration) {
				t.Helper()
				delete(doc.StorageClasses, "nfs-site-b")
				raw, err := json.Marshal(doc)
				if err != nil {
					t.Fatal(err)
				}
				cm.Data[sandboxplatform.ConfigurationKey] = string(raw)
				if err := f.client.Update(ctx, cm); err != nil {
					t.Fatal(err)
				}
			},
		},
		{
			name: "retired StorageClass deleted from cluster",
			retire: func(t *testing.T, f fixture, _ *corev1.ConfigMap, _ sandboxplatform.Configuration) {
				t.Helper()
				if err := f.client.Delete(ctx, &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-b"}}); err != nil {
					t.Fatal(err)
				}
			},
		},
	} {
		t.Run(retirement.name, func(t *testing.T) {
			f, cm, doc := newMixedPoolPlatformFixture(t, nil)
			// Enable configuration coordination alongside the platform source.
			state, err := sandboxcoordination.NewState("operator-test", "coordination")
			if err != nil {
				t.Fatal(err)
			}
			state.UID = "coordination-uid"
			if err := f.client.Create(ctx, state); err != nil {
				t.Fatal(err)
			}
			cfg := platformFixtureConfig()
			cfg.NativeExecution = true
			cfg.CoordinationConfigMapName = state.Name
			cfg.CoordinationConfigMapUID = string(state.UID)
			handler, err := NewHandler(f.client, cfg)
			if err != nil {
				t.Fatal(err)
			}
			f.handler = handler
			store := sandboxcoordination.Store{
				Client: f.client, APIReader: f.client, Namespace: state.Namespace,
				Identity: w.ObjectIdentity{Name: state.Name, UID: state.UID},
			}

			terminating := f.box.DeepCopy()
			terminating.Name = "terminating-retired-sc"
			terminating.UID = "terminating-retired-uid"
			terminating.ResourceVersion = ""
			terminating.Finalizers = []string{"example.com/custom-cleanup"}
			terminating.Spec.Storage.Home.StorageClassName = "nfs-site-b"
			if err := f.client.Create(ctx, terminating); err != nil {
				t.Fatal(err)
			}
			// Acquire the deletion reservation before Delete (matching sandbox-config-change).
			ticket, err := store.AcquireConfigurationDeletion(ctx, terminating)
			if err != nil {
				t.Fatal(err)
			}
			ticket, err = store.BeginChange(ctx, ticket)
			if err != nil {
				t.Fatal(err)
			}
			if err := f.client.Delete(ctx, terminating); err != nil {
				t.Fatal(err)
			}
			if err := f.client.Get(ctx, client.ObjectKeyFromObject(terminating), terminating); err != nil {
				t.Fatal(err)
			}
			if terminating.DeletionTimestamp.IsZero() {
				t.Fatal("expected Sandbox with finalizer to remain terminating after Delete")
			}

			// Retire nfs-site-b after the Sandbox is already terminating.
			retirement.retire(t, f, cm, doc)

			cleaned := terminating.DeepCopy()
			cleaned.Finalizers = nil

			// 1. An outstanding coordination reservation on the terminating Sandbox still blocks finalizer removal.
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, cleaned, terminating, "administrator")), false, "CoordinationRequired")
			if err := store.ReleaseChange(ctx, ticket); err != nil {
				t.Fatal(err)
			}

			// 2. Non-admin finalizer removal is still denied.
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, cleaned, terminating, "member")), false, "administrator")

			// 3. Administrator removing ONLY the non-GC finalizer succeeds through AuthorizeConfigurationFinalization.
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, cleaned, terminating, "administrator")), true, "")

			// 4. Adding a finalizer or mutating labels/spec on the terminating Sandbox still runs target validation and fails.
			addedFinalizer := terminating.DeepCopy()
			addedFinalizer.Finalizers = append(addedFinalizer.Finalizers, "example.com/extra")
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, addedFinalizer, terminating, "administrator")), false, "")

			mutatedSpec := cleaned.DeepCopy()
			mutatedSpec.Spec.Storage.Home.StorageClassName = "test-home"
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, mutatedSpec, terminating, "administrator")), false, "CoordinationRequired")

			mutatedLabel := cleaned.DeepCopy()
			mutatedLabel.Labels = map[string]string{"example.com/note": "changed"}
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, mutatedLabel, terminating, "administrator")), false, "")

			// 5. Referencing Teams are still checked during finalizer removal (never bypassed).
			refTeam := &api.Team{
				ObjectMeta: metav1.ObjectMeta{Name: "ref-terminating-team", UID: "ref-terminating-team-uid"},
				Spec: api.TeamSpec{
					AgentPolicyRef:    f.policy.Name,
					SandboxRefs:       []string{terminating.Name},
					DefaultSandboxRef: terminating.Name,
				},
			}
			if err := f.client.Create(ctx, refTeam); err != nil {
				t.Fatal(err)
			}
			requireResponse(t, f.handler.Validate(ctx, requestFor(t, admissionv1.Update, cleaned, terminating, "administrator")), false, "")
		})
	}
}
