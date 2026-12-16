// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/cetiadmin"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	admissionv1 "k8s.io/api/admission/v1"
	appsv1 "k8s.io/api/apps/v1"
	authenticationv1 "k8s.io/api/authentication/v1"
	corev1 "k8s.io/api/core/v1"
	storagev1 "k8s.io/api/storage/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
)

type cetiAdminFixture struct {
	guard          *CetiAdminHandler
	kube           client.Client
	source         *corev1.ConfigMap
	state          cetiadmin.Installation
	target         *api.Agent
	targetIdentity cetiadmin.TargetIdentity
	actor          authenticationv1.UserInfo
}

func newCetiAdminFixture(t *testing.T) cetiAdminFixture {
	t.Helper()
	scheme := runtime.NewScheme()
	for _, add := range []func(*runtime.Scheme) error{api.AddToScheme, corev1.AddToScheme, appsv1.AddToScheme, storagev1.AddToScheme} {
		if err := add(scheme); err != nil {
			t.Fatal(err)
		}
	}
	config := cetiadmin.DefaultConfig()
	config.Owner = cetiadmin.Owner{Alias: "owner", TenantID: "11111111-1111-1111-1111-111111111111", ObjectID: "22222222-2222-2222-2222-222222222222"}
	config.Model.InitialMonthlyBudgetUSD = "100"
	config.Kubernetes.APIAudience = "kubernetes-api"
	config.Kubernetes.APIEgressCIDRs = []string{"192.0.2.10/32"}
	config.PlatformReadNamespaces = []string{"operator-test"}
	if err := config.Validate(); err != nil {
		t.Fatal(err)
	}
	source := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "cetiadmin-config", Namespace: "operator-test", UID: "source-uid", ResourceVersion: "1"}, Data: map[string]string{cetiadmin.ConfigKey: string(adminJSON(t, config))}}
	mark := map[string]string{cetiadmin.AnnotationSourceUID: string(source.UID)}
	admin := &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: "cetiadmin", UID: "admin-uid", ResourceVersion: "1", Generation: 1,
		Annotations: map[string]string{cetiadmin.AnnotationSourceUID: string(source.UID), api.AnnotationOwnerTenantID: config.Owner.TenantID, api.AnnotationOwnerObjectID: config.Owner.ObjectID}},
		Spec: api.AgentSpec{Agent: api.HarnessSpec{Type: api.AgentTypeHermes}, User: api.UserSpec{Alias: "owner", Email: "owner@example.com"}, Team: "cetiadmin", GatewayTokenSecretRef: "admin-auth"}}
	owner := metav1.OwnerReference{APIVersion: api.GroupVersion.String(), Kind: "Agent", Name: admin.Name, UID: admin.UID, Controller: ptr.To(true)}
	team := &api.Team{ObjectMeta: metav1.ObjectMeta{Name: "cetiadmin", UID: "admin-team-uid", Annotations: mark}}
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-cetiadmin", UID: "admin-ns-uid", OwnerReferences: []metav1.OwnerReference{owner}}}
	account := &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-cetiadmin", Namespace: namespace.Name, UID: "admin-sa-uid", OwnerReferences: []metav1.OwnerReference{owner}, Annotations: mark}, AutomountServiceAccountToken: ptr.To(false)}
	identity := func(object metav1.Object) cetiadmin.ObjectIdentity {
		return cetiadmin.ObjectIdentity{Name: object.GetName(), Namespace: object.GetNamespace(), UID: object.GetUID()}
	}
	hash, _ := cetiadmin.ConfigHash(config)
	state := cetiadmin.Installation{Record: cetiadmin.Record{SchemaVersion: 1, Source: identity(source), ConfigHash: hash,
		Agent: identity(admin), Team: identity(team), Namespace: identity(namespace), ServiceAccount: identity(account)},
		Configuration: config, Phase: cetiadmin.PhaseReady, RecordUID: "binding-uid", Bootstrapped: true}
	target := &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: "example", UID: "target-uid", ResourceVersion: "1", Generation: 4},
		Spec:   api.AgentSpec{Agent: api.HarnessSpec{Type: api.AgentTypeHermes, Image: ptr.To("registry.example.com/hermes:old"), Username: ptr.To("vibe")}, User: api.UserSpec{Alias: "owner", Email: "owner@example.com"}, Team: "engineering", GatewayTokenSecretRef: "native-auth"},
		Status: api.AgentStatus{Namespace: "cetirun-example", HelmReleaseName: "cetirun-example", Phase: api.PhaseReady, ObservedGeneration: 4}}
	targetNS := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: target.Status.Namespace, UID: "target-ns-uid", OwnerReferences: []metav1.OwnerReference{{APIVersion: api.GroupVersion.String(), Kind: "Agent", Name: target.Name, UID: target.UID}}}}
	targetIdentity := cetiadmin.TargetIdentity{Agent: identity(target), Namespace: identity(targetNS), Runtime: "hermes", Release: target.Status.HelmReleaseName, Team: "engineering", AuthSecret: target.Spec.GatewayTokenSecretRef}
	checkpoint := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: cetiadmin.InstallationName(source.Namespace, source.Name), Namespace: source.Namespace, UID: state.RecordUID, Annotations: mark}, Data: map[string]string{cetiadmin.BindingKey: string(adminJSON(t, state))}}
	kube := fake.NewClientBuilder().WithScheme(scheme).WithObjects(source, checkpoint, admin, team, namespace, account, target, targetNS, &api.Team{ObjectMeta: metav1.ObjectMeta{Name: "engineering", UID: "target-team-uid"}}).Build()
	admissionConfig := testConfig()
	admissionConfig.CetiAdmin = &CetiAdminConfig{Namespace: source.Namespace, ConfigMapName: source.Name, RuntimeUsername: serviceAccountUsername(state.ServiceAccount), StopUsername: "system:serviceaccount:operator-test:cetiadmin-stop", AdminUsers: []string{"administrator"}}
	guard, err := NewCetiAdminHandler(kube, admissionConfig)
	if err != nil {
		t.Fatal(err)
	}
	return cetiAdminFixture{guard: guard, kube: kube, source: source, state: state, target: target, targetIdentity: targetIdentity,
		actor: authenticationv1.UserInfo{Username: serviceAccountUsername(state.ServiceAccount), UID: string(account.UID), Groups: []string{"system:authenticated"}}}
}

func adminJSON(t *testing.T, value any) []byte {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func adminRequest(t *testing.T, operation admissionv1.Operation, group, kind, resourceName string, object, old client.Object, user authenticationv1.UserInfo) admission.Request {
	t.Helper()
	version := "v1"
	if group == api.GroupVersion.Group {
		version = "v1alpha1"
	}
	request := admission.Request{AdmissionRequest: admissionv1.AdmissionRequest{UID: "request-uid", Operation: operation,
		Resource: metav1.GroupVersionResource{Group: group, Version: version, Resource: resourceName}, Kind: metav1.GroupVersionKind{Group: group, Version: version, Kind: kind}, UserInfo: user}}
	if object != nil {
		request.Name, request.Namespace = object.GetName(), object.GetNamespace()
		copy := object.DeepCopyObject().(client.Object)
		copy.GetObjectKind().SetGroupVersionKind(schema.GroupVersionKind{Group: group, Version: version, Kind: kind})
		if operation == admissionv1.Create && copy.GetUID() == "" {
			// The API server sets these before validating admission sees a create.
			copy.SetUID("api-server-assigned-uid")
			copy.SetCreationTimestamp(metav1.Now())
		}
		request.Object.Raw = adminJSON(t, copy)
	}
	if old != nil {
		copy := old.DeepCopyObject()
		copy.GetObjectKind().SetGroupVersionKind(schema.GroupVersionKind{Group: group, Version: version, Kind: kind})
		request.OldObject.Raw = adminJSON(t, copy)
		if object == nil {
			request.Name, request.Namespace = old.GetName(), old.GetNamespace()
		}
	}
	return request
}

func TestCetiAdminNamespaceBootstrapKeepsSelectorOperatorOwned(t *testing.T) {
	f := newCetiAdminFixture(t)
	portal := authenticationv1.UserInfo{Username: "system:serviceaccount:test:portal", Groups: []string{"system:authenticated"}}
	operator := authenticationv1.UserInfo{Username: testController, Groups: []string{"system:authenticated"}}
	bootstrap := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-new-agent", UID: "namespace-uid"}}
	managed := bootstrap.DeepCopy()
	managed.Labels = map[string]string{"app.kubernetes.io/managed-by": "cetirun-operator"}
	bound := managed.DeepCopy()
	bound.OwnerReferences = []metav1.OwnerReference{{APIVersion: api.GroupVersion.String(), Kind: "Agent", Name: "new-agent", UID: "agent-uid"}}
	for _, tc := range []struct {
		name      string
		operation admissionv1.Operation
		next, old client.Object
		actor     authenticationv1.UserInfo
		allowed   bool
	}{
		{"Portal precreates namespace", admissionv1.Create, bootstrap, nil, portal, true},
		{"Portal cannot create managed namespace", admissionv1.Create, managed, nil, portal, false},
		{"Operator takes over namespace", admissionv1.Update, managed, bootstrap, operator, true},
		{"Portal cannot add selector", admissionv1.Update, managed, bootstrap, portal, false},
		{"Portal cannot remove selector", admissionv1.Update, bootstrap, managed, portal, false},
		{"Portal binds owner after Operator labeling", admissionv1.Update, bound, managed, portal, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			request := adminRequest(t, tc.operation, "", "Namespace", "namespaces", tc.next, tc.old, tc.actor)
			response := f.guard.Validate(context.Background(), request)
			if response.Allowed != tc.allowed {
				t.Fatalf("allowed = %v, want %v: %v", response.Allowed, tc.allowed, response.Result)
			}
			if !tc.allowed && (response.Result == nil || !strings.Contains(response.Result.Message, "managed namespace admission selector")) {
				t.Fatalf("request was denied for the wrong reason: %v", response.Result)
			}
		})
	}
}

func TestCetiAdminHeldLeavesWorkloadsToTheOperator(t *testing.T) {
	f := newCetiAdminFixture(t)
	f.updateTarget(t, func(a *api.Agent) {
		a.Spec.Suspended = true
		a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-123456", ExpectedRevision: 10}
		a.Status.HelmMaintenance = &api.HelmMaintenanceStatus{RequestID: "maintenance-123456", Revision: 10, ObservedGeneration: a.Generation, Phase: api.HelmMaintenancePhaseHeld}
	})
	old := &appsv1.StatefulSet{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-example", Namespace: f.target.Status.Namespace, UID: "workload-uid",
		Annotations: map[string]string{"meta.helm.sh/release-name": f.target.Status.HelmReleaseName, "meta.helm.sh/release-namespace": f.target.Status.Namespace}},
		Spec: appsv1.StatefulSetSpec{Replicas: ptr.To(int32(0)), Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{ServiceAccountName: "runtime-sa", Containers: []corev1.Container{{Name: "cetirun", Image: "registry.example.com/hermes:new"}}}}}}
	if err := f.kube.Create(context.Background(), old); err != nil {
		t.Fatal(err)
	}
	f.heldMaintenance(t, []cetiadmin.ManagedResource{{APIVersion: "apps/v1", Kind: "StatefulSet", ObjectIdentity: cetiadmin.ObjectIdentity{Name: old.Name, Namespace: old.Namespace, UID: old.UID}}})
	next := old.DeepCopy()
	next.Spec.Replicas = ptr.To(int32(1))
	next.Spec.Template.Spec.Containers[0].Image = "registry.example.com/hermes:old"
	request := adminRequest(t, admissionv1.Update, "apps", "StatefulSet", "statefulsets", next, old, f.actor)
	if response := f.guard.Validate(context.Background(), request); response.Allowed || !strings.Contains(response.Result.Message, "the Operator writes the release") {
		t.Fatalf("CetiAdmin restored workload intent in Held: %v", response.Result)
	}
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: old.Name + "-0", Namespace: old.Namespace}}
	request = adminRequest(t, admissionv1.Create, "", "Pod", "pods", pod, nil, authenticationv1.UserInfo{Username: "system:serviceaccount:kube-system:statefulset-controller"})
	if f.guard.Validate(context.Background(), request).Allowed {
		t.Fatal("rollback replica intent started a Pod")
	}
}

func (f cetiAdminFixture) updateTarget(t *testing.T, mutate func(*api.Agent)) {
	t.Helper()
	if err := f.kube.Get(context.Background(), client.ObjectKey{Name: f.target.Name}, f.target); err != nil {
		t.Fatal(err)
	}
	mutate(f.target)
	if err := f.kube.Update(context.Background(), f.target); err != nil {
		t.Fatal(err)
	}
}

func (f cetiAdminFixture) heldMaintenance(t *testing.T, resources []cetiadmin.ManagedResource) *corev1.ConfigMap {
	t.Helper()
	if !cetiadmin.MaintenanceHeld(f.target) {
		t.Fatal("fixture requires a Held Agent")
	}
	target := f.targetIdentity
	target.Resources = resources
	record := cetiAdminMaintenanceRecord{Version: 1, Target: target, Request: *f.target.Spec.Helm.Maintenance,
		RequestGeneration: f.target.Generation, Phase: api.HelmMaintenancePhaseHeld, IntentHash: "synthetic-intent-hash"}
	hash := sha256.Sum256([]byte(f.target.UID))
	checkpoint := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "cetiadmin-maintenance-" + hex.EncodeToString(hash[:16]), Namespace: f.source.Namespace, UID: "maintenance-record-uid",
		OwnerReferences: []metav1.OwnerReference{*metav1.NewControllerRef(f.target, api.GroupVersion.WithKind("Agent"))}}, Data: map[string]string{"maintenance.json": string(adminJSON(t, record))}}
	if err := f.kube.Create(context.Background(), checkpoint); err != nil {
		t.Fatal(err)
	}
	namespace := &corev1.Namespace{}
	if err := f.kube.Get(context.Background(), client.ObjectKey{Name: target.Namespace.Name}, namespace); err != nil {
		t.Fatal(err)
	}
	namespace.Labels = map[string]string{"app.kubernetes.io/managed-by": "cetirun-operator"}
	namespace.Annotations = map[string]string{cetiadmin.MaintenanceAgentName: f.target.Name, cetiadmin.MaintenanceAgentUID: string(f.target.UID), cetiadmin.MaintenanceRequestID: record.Request.RequestID}
	if err := f.kube.Update(context.Background(), namespace); err != nil {
		t.Fatal(err)
	}
	return checkpoint
}

func (f cetiAdminFixture) runtimePod(t *testing.T) *corev1.Pod {
	t.Helper()
	workload := &appsv1.StatefulSet{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-" + f.target.Name, Namespace: f.target.Status.Namespace, UID: "runtime-workload-uid",
		Labels:      map[string]string{"app.kubernetes.io/managed-by": "Helm"},
		Annotations: map[string]string{"meta.helm.sh/release-name": f.target.Status.HelmReleaseName, "meta.helm.sh/release-namespace": f.target.Status.Namespace}}}
	node := &corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "runtime-node", UID: "runtime-node-uid"}, Status: corev1.NodeStatus{Conditions: []corev1.NodeCondition{{Type: corev1.NodeReady, Status: corev1.ConditionTrue}}}}
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: workload.Name + "-0", Namespace: workload.Namespace, UID: "runtime-pod-uid",
		Labels: map[string]string{"app.kubernetes.io/instance": f.target.Status.HelmReleaseName}, OwnerReferences: []metav1.OwnerReference{*metav1.NewControllerRef(workload, appsv1.SchemeGroupVersion.WithKind("StatefulSet"))}},
		Spec: corev1.PodSpec{NodeName: node.Name}}
	for _, object := range []client.Object{workload, node, pod} {
		if err := f.kube.Create(context.Background(), object); err != nil {
			t.Fatal(err)
		}
	}
	return pod
}

func TestCetiAdminAdmissionAgentScope(t *testing.T) {
	for _, test := range []struct {
		name string
		edit func(*api.Agent)
		want bool
	}{
		{"model", func(a *api.Agent) { a.Spec.Model = "auto" }, true},
		{"suspend", func(a *api.Agent) { a.Spec.Suspended = true }, true},
		{"paired upgrade", func(a *api.Agent) {
			a.Spec.Helm.Version = "0.1.2"
			a.Spec.Agent.Image = ptr.To("registry.example.com/hermes:new")
		}, true},
		{"owner", func(a *api.Agent) { a.Spec.User.Alias = "another-owner" }, false},
		{"team", func(a *api.Agent) { a.Spec.Team = "other" }, false},
		{"username", func(a *api.Agent) { a.Spec.Agent.Username = ptr.To("another") }, false},
		{"source marker", func(a *api.Agent) { a.Annotations = map[string]string{cetiadmin.AnnotationSourceUID: "copied"} }, false},
		{"finalizer", func(a *api.Agent) { a.Finalizers = []string{"example.com/owned"} }, false},
		{"status", func(a *api.Agent) { a.Status.Phase = api.PhaseFailed }, false},
		{"mounts", func(a *api.Agent) {
			a.Spec.Helm.Values = map[string]runtime.RawExtension{"extraVolumes": {Raw: []byte(`[{"name":"escape","hostPath":{"path":"/"}}]`)}}
		}, false},
		{"cpu", func(a *api.Agent) {
			a.Spec.Helm.Values = map[string]runtime.RawExtension{"resources": {Raw: []byte(`{"requests":{"cpu":"2"}}`)}}
		}, true},
		{"unknown resource", func(a *api.Agent) {
			a.Spec.Helm.Values = map[string]runtime.RawExtension{"resources": {Raw: []byte(`{"priorityClassName":"system-node-critical"}`)}}
		}, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			next := f.target.DeepCopy()
			test.edit(next)
			request := adminRequest(t, admissionv1.Update, api.GroupVersion.Group, "Agent", "agents", next, f.target, f.actor)
			response := f.guard.Validate(context.Background(), request)
			if response.Allowed != test.want {
				t.Fatalf("allowed=%v want=%v: %v", response.Allowed, test.want, response.Result)
			}
		})
	}
}

func TestCetiAdminAdmissionCurrentAuthority(t *testing.T) {
	for _, mutation := range []string{"caller UID", "account UID", "namespace UID", "source UID", "disabled", "configuration changed", "target UID", "stale target Team", "installation hold", "self suspended"} {
		t.Run(mutation, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			switch mutation {
			case "caller UID":
				f.actor.UID = "old-account"
			case "account UID", "namespace UID", "source UID":
				var object client.Object
				var key client.ObjectKey
				if mutation == "account UID" {
					object, key = &corev1.ServiceAccount{}, client.ObjectKey{Name: f.state.ServiceAccount.Name, Namespace: f.state.ServiceAccount.Namespace}
				} else if mutation == "namespace UID" {
					object, key = &corev1.Namespace{}, client.ObjectKey{Name: f.state.Namespace.Name}
				} else {
					object, key = &corev1.ConfigMap{}, client.ObjectKeyFromObject(f.source)
				}
				if err := f.kube.Get(context.Background(), key, object); err != nil {
					t.Fatal(err)
				}
				object.SetUID("replaced")
				if err := f.kube.Update(context.Background(), object); err != nil {
					t.Fatal(err)
				}
			case "disabled", "configuration changed":
				config := f.state.Configuration
				if mutation == "disabled" {
					config.Enabled = false
				} else {
					config.PlatformReadNamespaces = []string{"another-platform"}
				}
				f.source.Data[cetiadmin.ConfigKey] = string(adminJSON(t, config))
				if err := f.kube.Update(context.Background(), f.source); err != nil {
					t.Fatal(err)
				}
			case "target UID":
				changed := f.target.DeepCopy()
				changed.UID = "another-agent"
				if err := f.kube.Update(context.Background(), changed); err != nil {
					t.Fatal(err)
				}
			case "stale target Team":
				changed := f.target.DeepCopy()
				changed.Spec.Team = "other"
				if err := f.kube.Update(context.Background(), changed); err != nil {
					t.Fatal(err)
				}
			case "installation hold":
				object := &corev1.ConfigMap{}
				if err := f.kube.Get(context.Background(), client.ObjectKey{Name: cetiadmin.InstallationName(f.source.Namespace, f.source.Name), Namespace: f.source.Namespace}, object); err != nil {
					t.Fatal(err)
				}
				f.state.Hold = true
				object.Data[cetiadmin.BindingKey] = string(adminJSON(t, f.state))
				if err := f.kube.Update(context.Background(), object); err != nil {
					t.Fatal(err)
				}
			case "self suspended":
				object := &api.Agent{}
				if err := f.kube.Get(context.Background(), client.ObjectKey{Name: f.state.Agent.Name}, object); err != nil {
					t.Fatal(err)
				}
				object.Spec.Suspended = true
				if err := f.kube.Update(context.Background(), object); err != nil {
					t.Fatal(err)
				}
			}
			next := f.target.DeepCopy()
			next.Spec.Model = "auto"
			response := f.guard.Validate(context.Background(), adminRequest(t, admissionv1.Update, api.GroupVersion.Group, "Agent", "agents", next, f.target, f.actor))
			if response.Allowed {
				t.Fatal("stale or disabled authority was accepted")
			}
		})
	}
}

func TestCetiAdminSourceAndStopAuthority(t *testing.T) {
	for _, identity := range []struct {
		user string
		want bool
	}{{"administrator", true}, {"system:serviceaccount:test:portal", false}, {"system:serviceaccount:operator-test:cetiadmin-stop", true}, {"ordinary", false}} {
		t.Run(identity.user, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			next := f.source.DeepCopy()
			config := f.state.Configuration
			config.Enabled = false
			next.Data[cetiadmin.ConfigKey] = string(adminJSON(t, config))
			request := adminRequest(t, admissionv1.Update, "", "ConfigMap", "configmaps", next, f.source, authenticationv1.UserInfo{Username: identity.user})
			response := f.guard.Validate(context.Background(), request)
			if response.Allowed != identity.want {
				t.Fatalf("allowed=%v: %v", response.Allowed, response.Result)
			}
			if strings.HasSuffix(identity.user, ":cetiadmin-stop") {
				config.Model.Default = "changed"
				next.Data[cetiadmin.ConfigKey] = string(adminJSON(t, config))
				request.Object.Raw = adminJSON(t, next)
				if f.guard.Validate(context.Background(), request).Allowed {
					t.Fatal("stop hook changed model")
				}
			}
		})
	}
}

func TestCetiAdminCopilotMetadataAuthoring(t *testing.T) {
	for _, test := range []struct {
		name string
		want bool
	}{
		{"portal", true},
		{"administrator", true},
		{"self", false},
		{"ordinary", false},
		{"other-portal", false},
		{"unauthenticated", false},
		{"source-marker", false},
		{"owner-binding", false},
		{"exec-binding", false},
		{"model", false},
		{"suspension", false},
		{"unknown-annotation", false},
		{"labels", false},
		{"replacement-uid", false},
		{"other-agent", false},
		{"future-spec", false},
		{"bootstrap-pending", false},
		{"not-bootstrapped", false},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			old := &api.Agent{}
			if err := f.kube.Get(context.Background(), client.ObjectKey{Name: f.state.Agent.Name}, old); err != nil {
				t.Fatal(err)
			}
			next := old.DeepCopy()
			next.Annotations[api.AnnotationCopilotModels] = `[{"id":"gpt-5.5"}]`
			next.Annotations[api.AnnotationCopilotSignInGeneration] = "signin-generation"
			next.Annotations[api.AnnotationCopilotSignedInAt] = "2026-01-01T00:00:00Z"
			user := authenticationv1.UserInfo{Username: "system:serviceaccount:test:portal", UID: "portal-uid", Groups: []string{"system:authenticated"}}
			switch test.name {
			case "administrator":
				user.Username = "administrator"
			case "self":
				user = f.actor
			case "ordinary":
				user.Username = "ordinary-writer"
			case "other-portal":
				user.Username = "system:serviceaccount:other:portal"
			case "unauthenticated":
				user.Groups = []string{"system:unauthenticated"}
			case "source-marker":
				next.Annotations[cetiadmin.AnnotationSourceUID] = "different-source"
			case "owner-binding":
				next.Annotations[api.AnnotationOwnerObjectID] = "different-owner"
			case "exec-binding":
				next.Annotations[registryauth.ExecAdminBindingAnnotation] = "{}"
			case "model":
				next.Spec.Model = "different-model"
			case "suspension":
				next.Spec.Suspended = true
			case "unknown-annotation":
				next.Annotations["example.com/unknown"] = "changed"
			case "labels":
				next.Labels = map[string]string{"example.com/unknown": "changed"}
			case "replacement-uid":
				next.UID = "replacement-agent"
			case "other-agent":
				next.Name, old.Name = "other-marked-agent", "other-marked-agent"
			case "bootstrap-pending", "not-bootstrapped":
				checkpoint := &corev1.ConfigMap{}
				key := client.ObjectKey{Namespace: f.source.Namespace, Name: cetiadmin.InstallationName(f.source.Namespace, f.source.Name)}
				if err := f.kube.Get(context.Background(), key, checkpoint); err != nil {
					t.Fatal(err)
				}
				state := f.state
				if test.name == "bootstrap-pending" {
					state.BootstrapReleasePending = true
				} else {
					state.Bootstrapped = false
				}
				checkpoint.Data[cetiadmin.BindingKey] = string(adminJSON(t, state))
				if err := f.kube.Update(context.Background(), checkpoint); err != nil {
					t.Fatal(err)
				}
			}
			request := adminRequest(t, admissionv1.Update, api.GroupVersion.Group, "Agent", "agents", next, old, user)
			if test.name == "future-spec" {
				var raw map[string]any
				if err := json.Unmarshal(request.Object.Raw, &raw); err != nil {
					t.Fatal(err)
				}
				spec, ok := raw["spec"].(map[string]any)
				if !ok {
					t.Fatal("fixture is missing its spec")
				}
				spec["futureAuthority"] = true
				request.Object.Raw = adminJSON(t, raw)
			}
			response := f.guard.Validate(context.Background(), request)
			if response.Allowed != test.want {
				t.Fatalf("allowed=%v, want %v: %v", response.Allowed, test.want, response.Result)
			}
		})
	}
}

func TestCetiAdminNativeAuthReceiptsCannotBeForgedByOrdinaryWriters(t *testing.T) {
	f := newCetiAdminFixture(t)
	old := f.target.DeepCopy()
	next := old.DeepCopy()
	next.Annotations = map[string]string{nativeAuthRotationAnnotation: "rotation-12345678"}
	request := adminRequest(t, admissionv1.Update, api.GroupVersion.Group, "Agent", "agents", next, old, authenticationv1.UserInfo{Username: "ordinary-writer"})
	if f.guard.Validate(context.Background(), request).Allowed {
		t.Fatal("ordinary writer forged a native auth intent")
	}
	before := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "native-auth", Namespace: f.target.Status.Namespace, UID: "secret-uid", ResourceVersion: "1"}}
	after := before.DeepCopy()
	after.Annotations = next.Annotations
	request = adminRequest(t, admissionv1.Update, "", "Secret", "secrets", after, before, authenticationv1.UserInfo{Username: "ordinary-writer"})
	if f.guard.Validate(context.Background(), request).Allowed {
		t.Fatal("ordinary writer forged a native auth receipt")
	}
}

func TestCetiAdminCurrentTeamPolicyPreventsStaleExecAuthority(t *testing.T) {
	f := newCetiAdminFixture(t)
	pod := f.runtimePod(t)
	request := adminRequest(t, admissionv1.Connect, "", "Pod", "pods", pod, nil, f.actor)
	request.SubResource = "exec"
	if response := f.guard.Validate(context.Background(), request); !response.Allowed {
		t.Fatalf("ordinary runtime exec denied: %v", response.Result)
	}
	team := &api.Team{}
	if err := f.kube.Get(context.Background(), client.ObjectKey{Name: f.target.Spec.Team}, team); err != nil {
		t.Fatal(err)
	}
	team.Spec.AgentPolicyRef = "new-protected-policy"
	if err := f.kube.Update(context.Background(), team); err != nil {
		t.Fatal(err)
	}
	if f.guard.Validate(context.Background(), request).Allowed {
		t.Fatal("exec ignored a newly protected Team")
	}
}

func TestCetiAdminProtectsMaintenanceCheckpointAndExecBinding(t *testing.T) {
	f := newCetiAdminFixture(t)
	checkpoint := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "cetiadmin-maintenance-record", Namespace: f.source.Namespace}, Data: map[string]string{"maintenance.json": "{}"}}
	for _, user := range []string{testController, "administrator", "ordinary-writer", f.actor.Username} {
		request := adminRequest(t, admissionv1.Create, "", "ConfigMap", "configmaps", checkpoint, nil, authenticationv1.UserInfo{Username: user})
		if got := f.guard.Validate(context.Background(), request).Allowed; got != (user == testController) {
			t.Fatalf("checkpoint protection for %s: %v", user, got)
		}
	}
	next := f.target.DeepCopy()
	next.Annotations = map[string]string{registryauth.ExecAdminBindingAnnotation: "{}"}
	for _, user := range []string{testController, "administrator", "ordinary-writer", f.actor.Username} {
		request := adminRequest(t, admissionv1.Update, api.GroupVersion.Group, "Agent", "agents", next, f.target, authenticationv1.UserInfo{Username: user})
		if got := f.guard.Validate(context.Background(), request).Allowed; got != (user == testController) {
			t.Fatalf("exec binding protection for %s: %v", user, got)
		}
	}
}

func TestCetiAdminMaintenanceRecordGoesWithItsAgent(t *testing.T) {
	collector := authenticationv1.UserInfo{Username: "system:serviceaccount:kube-system:generic-garbage-collector", Groups: []string{"system:serviceaccounts", "system:authenticated"}}
	for _, test := range []struct {
		name    string
		change  func(context.Context, cetiAdminFixture) error
		ownerOf types.UID
		want    bool
	}{
		{"Agent exists", nil, "", false},
		{"record of another Agent UID", func(ctx context.Context, f cetiAdminFixture) error { return f.kube.Delete(ctx, f.target) }, "other-uid", false},
		{"Agent being deleted", func(ctx context.Context, f cetiAdminFixture) error {
			current := &api.Agent{}
			if err := f.kube.Get(ctx, client.ObjectKeyFromObject(f.target), current); err != nil {
				return err
			}
			current.Finalizers = []string{"cetirun.microsoft.com/finalizer"}
			if err := f.kube.Update(ctx, current); err != nil {
				return err
			}
			return f.kube.Delete(ctx, current)
		}, "", true},
		{"Agent gone", func(ctx context.Context, f cetiAdminFixture) error { return f.kube.Delete(ctx, f.target) }, "", true},
		{"Agent replaced", func(ctx context.Context, f cetiAdminFixture) error {
			if err := f.kube.Delete(ctx, f.target); err != nil {
				return err
			}
			return f.kube.Create(ctx, &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: f.target.Name, UID: "replacement-uid"}, Spec: f.target.Spec})
		}, "", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			ctx := context.Background()
			uid := f.target.UID
			if test.ownerOf != "" {
				uid = test.ownerOf
			}
			hash := sha256.Sum256([]byte(uid))
			record := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "cetiadmin-maintenance-" + hex.EncodeToString(hash[:16]), Namespace: f.source.Namespace, UID: "record-uid", ResourceVersion: "1",
				OwnerReferences: []metav1.OwnerReference{{APIVersion: api.GroupVersion.String(), Kind: "Agent", Name: f.target.Name, UID: f.target.UID, Controller: ptr.To(true), BlockOwnerDeletion: ptr.To(true)}}},
				Data: map[string]string{"maintenance.json": "{}"}}
			if test.change != nil {
				if err := test.change(ctx, f); err != nil {
					t.Fatal(err)
				}
			}
			response := f.guard.Validate(ctx, adminRequest(t, admissionv1.Delete, "", "ConfigMap", "configmaps", nil, record, collector))
			if response.Allowed != test.want {
				t.Fatalf("delete allowed=%v: %v", response.Allowed, response.Result)
			}
			if !test.want && !strings.Contains(response.Result.Message, "Helm maintenance records") {
				t.Fatalf("denial does not name the maintenance record: %v", response.Result.Message)
			}
			next := record.DeepCopy()
			next.Data["maintenance.json"] = `{"version":1}`
			if f.guard.Validate(ctx, adminRequest(t, admissionv1.Update, "", "ConfigMap", "configmaps", next, record, collector)).Allowed {
				t.Fatal("a record update by another identity was allowed")
			}
			if !f.guard.Validate(ctx, adminRequest(t, admissionv1.Delete, "", "ConfigMap", "configmaps", nil, record, authenticationv1.UserInfo{Username: testController})).Allowed {
				t.Fatal("the operator could not delete its record")
			}
		})
	}
}

func TestCetiAdminMaintenanceRecordReleasedFromADeletion(t *testing.T) {
	collector := authenticationv1.UserInfo{Username: "system:serviceaccount:kube-system:generic-garbage-collector", Groups: []string{"system:serviceaccounts", "system:authenticated"}}
	deleting := func(ctx context.Context, f cetiAdminFixture) error {
		current := &api.Agent{}
		if err := f.kube.Get(ctx, client.ObjectKeyFromObject(f.target), current); err != nil {
			return err
		}
		current.Finalizers = []string{metav1.FinalizerOrphanDependents}
		if err := f.kube.Update(ctx, current); err != nil {
			return err
		}
		return f.kube.Delete(ctx, current)
	}
	gone := func(ctx context.Context, f cetiAdminFixture) error { return f.kube.Delete(ctx, f.target) }
	states := []struct {
		name  string
		setup func(context.Context, cetiAdminFixture) error
	}{{"Agent live", nil}, {"Agent being deleted", deleting}, {"Agent gone", gone}}
	inDeletion := func(old, next *corev1.ConfigMap, finalizer string) {
		now := metav1.Now()
		old.DeletionTimestamp, next.DeletionTimestamp = &now, &now
		old.Finalizers, next.Finalizers = []string{finalizer}, nil
	}
	for _, test := range []struct {
		name   string
		change func(old, next *corev1.ConfigMap)
		want   [3]bool
	}{
		{"remove the Agent reference", func(_, next *corev1.ConfigMap) { next.OwnerReferences = nil }, [3]bool{false, true, true}},
		{"remove the reference and change the record", func(_, next *corev1.ConfigMap) {
			next.OwnerReferences, next.Data["maintenance.json"] = nil, `{"version":1}`
		}, [3]bool{}},
		{"remove the reference and change a label", func(_, next *corev1.ConfigMap) {
			next.OwnerReferences, next.Labels = nil, map[string]string{"example.com/changed": "true"}
		}, [3]bool{}},
		{"add a reference", func(_, next *corev1.ConfigMap) {
			next.OwnerReferences = append(next.OwnerReferences, metav1.OwnerReference{APIVersion: "v1", Kind: "ConfigMap", Name: "other", UID: "other-uid"})
		}, [3]bool{}},
		{"replace the Agent reference", func(_, next *corev1.ConfigMap) {
			next.OwnerReferences = []metav1.OwnerReference{{APIVersion: "v1", Kind: "ConfigMap", Name: "other", UID: "other-uid"}}
		}, [3]bool{}},
		{"remove the finalizer of a record in foreground deletion", func(old, next *corev1.ConfigMap) {
			inDeletion(old, next, metav1.FinalizerDeleteDependents)
		}, [3]bool{true, true, true}},
		{"remove the finalizer of a record in orphan deletion", func(old, next *corev1.ConfigMap) {
			inDeletion(old, next, metav1.FinalizerOrphanDependents)
		}, [3]bool{true, true, true}},
		{"remove another finalizer", func(old, next *corev1.ConfigMap) { inDeletion(old, next, "example.com/keep") }, [3]bool{}},
		{"remove a finalizer of a record that is not being deleted", func(old, next *corev1.ConfigMap) {
			old.Finalizers, next.Finalizers = []string{metav1.FinalizerDeleteDependents}, nil
		}, [3]bool{}},
		{"change nothing", func(*corev1.ConfigMap, *corev1.ConfigMap) {}, [3]bool{}},
	} {
		for i, state := range states {
			t.Run(test.name+"/"+state.name, func(t *testing.T) {
				f := newCetiAdminFixture(t)
				ctx := context.Background()
				hash := sha256.Sum256([]byte(f.target.UID))
				old := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "cetiadmin-maintenance-" + hex.EncodeToString(hash[:16]), Namespace: f.source.Namespace, UID: "record-uid", ResourceVersion: "1",
					OwnerReferences: []metav1.OwnerReference{{APIVersion: api.GroupVersion.String(), Kind: "Agent", Name: f.target.Name, UID: f.target.UID, Controller: ptr.To(true), BlockOwnerDeletion: ptr.To(true)}}},
					Data: map[string]string{"maintenance.json": "{}"}}
				next := old.DeepCopy()
				test.change(old, next)
				if state.setup != nil {
					if err := state.setup(ctx, f); err != nil {
						t.Fatal(err)
					}
				}
				response := f.guard.Validate(ctx, adminRequest(t, admissionv1.Update, "", "ConfigMap", "configmaps", next, old, collector))
				if response.Allowed != test.want[i] {
					t.Fatalf("update allowed=%v: %v", response.Allowed, response.Result)
				}
			})
		}
	}
}

func TestCetiAdminMaintenanceLetsADeletingAgentFinish(t *testing.T) {
	f := newCetiAdminFixture(t)
	old := f.target.DeepCopy()
	old.Finalizers = []string{"cetirun.microsoft.com/finalizer"}
	old.Annotations = map[string]string{registryauth.ExecAdminBindingAnnotation: "{}"}
	old.Spec.Suspended = true
	old.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-123456", ExpectedRevision: 6}
	old.Status.HelmMaintenance = &api.HelmMaintenanceStatus{RequestID: old.Spec.Helm.Maintenance.RequestID, ObservedGeneration: old.Generation,
		Phase: api.HelmMaintenancePhaseBlocked, Reason: "MaintenanceWriterUnconfirmed"}
	for _, deleting := range []bool{false, true} {
		if deleting {
			old.DeletionTimestamp = ptr.To(metav1.Now())
		}
		for _, test := range []struct {
			name   string
			change func(*api.Agent)
			want   bool
		}{
			{"remove finalizer", func(a *api.Agent) { a.Finalizers = nil }, true},
			{"revoke exec binding", func(a *api.Agent) { a.Annotations = nil }, true},
			{"change intent", func(a *api.Agent) { a.Spec.Model = "other" }, false},
			{"end maintenance and resume", func(a *api.Agent) { a.Spec.Helm.Maintenance, a.Spec.Suspended = nil, false }, false},
		} {
			t.Run(fmt.Sprintf("deleting=%t/%s", deleting, test.name), func(t *testing.T) {
				next := old.DeepCopy()
				test.change(next)
				response := cetiAdminMaintenanceIntent(adminRequest(t, admissionv1.Update, api.GroupVersion.Group, "Agent", "agents", next, old, authenticationv1.UserInfo{Username: testController}))
				if response.Allowed != test.want {
					t.Fatalf("allowed=%v: %v", response.Allowed, response.Result)
				}
			})
		}
	}
}

func TestCetiAdminNativeAuthFields(t *testing.T) {
	for _, runtimeType := range []api.AgentType{api.AgentTypeHermes, api.AgentTypeOpenClaw} {
		for _, corruption := range []string{"", "model key", "identity", "wrong marker", "Hermes env", "unchanged key"} {
			t.Run(string(runtimeType)+"/"+corruption, func(t *testing.T) {
				f := newCetiAdminFixture(t)
				agent := f.target.DeepCopy()
				agent.Spec.Agent.Type = runtimeType
				agent.Annotations = map[string]string{nativeAuthRotationAnnotation: "rotation-12345678"}
				key := "OPENCLAW_GATEWAY_TOKEN"
				if runtimeType == api.AgentTypeHermes {
					key = "API_SERVER_KEY"
				}
				old := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: agent.Spec.GatewayTokenSecretRef, Namespace: agent.Status.Namespace, UID: "secret-uid", ResourceVersion: "4", Labels: map[string]string{"app.kubernetes.io/managed-by": "cetirun-operator", "app.kubernetes.io/instance": agent.Spec.User.Alias}}, Type: corev1.SecretTypeOpaque,
					Data: map[string][]byte{key: []byte("old-native-key"), "CETIRUN_AUTH_KEY": []byte("old-ui-key"), "CETIRUN_GATEWAY_API_KEY": []byte("model-key-kept"), "hermes.env": []byte("API_SERVER_KEY=old-native-key\nOTHER=preserved\n")}}
				next := old.DeepCopy()
				next.Data[key] = bytes.Repeat([]byte("a"), 43)
				next.Data["CETIRUN_AUTH_KEY"] = bytes.Repeat([]byte("b"), 43)
				next.Annotations = map[string]string{nativeAuthRotationAnnotation: "rotation-12345678"}
				if runtimeType == api.AgentTypeHermes {
					next.Data["hermes.env"] = []byte("API_SERVER_KEY=" + strings.Repeat("a", 43) + "\nOTHER=preserved\n")
				}
				switch corruption {
				case "model key":
					next.Data["CETIRUN_GATEWAY_API_KEY"] = []byte("replaced")
				case "identity":
					next.UID = "another-secret"
				case "wrong marker":
					next.Annotations[nativeAuthRotationAnnotation] = "different-1234567"
				case "Hermes env":
					next.Data["hermes.env"] = []byte("OTHER=replaced")
				case "unchanged key":
					next.Data[key] = old.Data[key]
				}
				response := cetiAdminNativeAuth(adminRequest(t, admissionv1.Update, "", "Secret", "secrets", next, old, f.actor), agent)
				if response.Allowed != (corruption == "") {
					t.Fatalf("allowed=%v: %v", response.Allowed, response.Result)
				}
			})
		}
	}
}

func TestCetiAdminMaintenanceAllCreators(t *testing.T) {
	for _, actor := range []string{testController, "system:serviceaccount:kube-system:statefulset-controller", "system:serviceaccount:kube-system:job-controller", "administrator"} {
		t.Run(actor, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			f.updateTarget(t, func(a *api.Agent) {
				a.Spec.Suspended = true
				a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-123456", ExpectedRevision: 10}
				a.Status.HelmMaintenance = &api.HelmMaintenanceStatus{RequestID: "maintenance-123456", Revision: 10, ObservedGeneration: a.Generation, Phase: api.HelmMaintenancePhaseHeld}
			})
			pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "new-writer", Namespace: f.target.Status.Namespace}}
			request := adminRequest(t, admissionv1.Create, "", "Pod", "pods", pod, nil, authenticationv1.UserInfo{Username: actor})
			if f.guard.Validate(context.Background(), request).Allowed {
				t.Fatal("maintenance allowed a new writer")
			}
		})
	}
}

func TestCetiAdminMaintenanceEndsARequestBeforeHeld(t *testing.T) {
	f := newCetiAdminFixture(t)
	end := func(a *api.Agent) { a.Spec.Helm.Maintenance = nil }
	for _, test := range []struct {
		name   string
		status *api.HelmMaintenanceStatus
		change func(*api.Agent)
		want   bool
	}{
		{"not observed yet", nil, end, false},
		{"requested", &api.HelmMaintenanceStatus{RequestID: "maintenance-123456", Phase: api.HelmMaintenancePhaseRequested}, end, true},
		{"blocked", &api.HelmMaintenanceStatus{RequestID: "maintenance-123456", Phase: api.HelmMaintenancePhaseBlocked, Reason: "MaintenanceWriterUnconfirmed"}, end, true},
		{"blocked, cleared and resumed", &api.HelmMaintenanceStatus{RequestID: "maintenance-123456", Phase: api.HelmMaintenancePhaseBlocked},
			func(a *api.Agent) { end(a); a.Spec.Suspended = false }, false},
		{"blocked, cleared and changed", &api.HelmMaintenanceStatus{RequestID: "maintenance-123456", Phase: api.HelmMaintenancePhaseBlocked},
			func(a *api.Agent) { end(a); a.Spec.Model = "other" }, false},
		{"status of an earlier request", &api.HelmMaintenanceStatus{RequestID: "maintenance-earlier-one", Phase: api.HelmMaintenancePhaseReleased}, end, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			old := f.target.DeepCopy()
			old.Spec.Suspended = true
			old.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-123456", ExpectedRevision: 10}
			if old.Status.HelmMaintenance = test.status; test.status != nil {
				old.Status.HelmMaintenance.ObservedGeneration = old.Generation
			}
			next := old.DeepCopy()
			test.change(next)
			response := cetiAdminMaintenanceIntent(adminRequest(t, admissionv1.Update, api.GroupVersion.Group, "Agent", "agents", next, old, f.actor))
			if response.Allowed != test.want {
				t.Fatalf("allowed=%v: %v", response.Allowed, response.Result)
			}
		})
	}
}

func TestCetiAdminMaintenanceTransitions(t *testing.T) {
	f := newCetiAdminFixture(t)
	old := f.target.DeepCopy()
	old.Spec.Suspended = true
	old.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-123456", ExpectedRevision: 10}
	old.Status.HelmMaintenance = &api.HelmMaintenanceStatus{RequestID: old.Spec.Helm.Maintenance.RequestID, Revision: 10, ObservedGeneration: old.Generation, Phase: api.HelmMaintenancePhaseHeld}
	for _, test := range []struct {
		name   string
		change func(*api.Agent)
		want   bool
	}{
		{"clear", func(a *api.Agent) { a.Spec.Helm.Maintenance = nil }, true},
		{"clear and resume", func(a *api.Agent) { a.Spec.Helm.Maintenance = nil; a.Spec.Suspended = false }, false},
		{"revision change", func(a *api.Agent) { a.Spec.Helm.Maintenance.ExpectedRevision++ }, false},
		{"intent change", func(a *api.Agent) { a.Spec.Model = "other" }, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			next := old.DeepCopy()
			test.change(next)
			response := cetiAdminMaintenanceIntent(adminRequest(t, admissionv1.Update, api.GroupVersion.Group, "Agent", "agents", next, old, f.actor))
			if response.Allowed != test.want {
				t.Fatalf("allowed=%v: %v", response.Allowed, response.Result)
			}
		})
	}
	old.Spec.Helm.Maintenance = nil
	old.Status.HelmMaintenance.Phase = api.HelmMaintenancePhaseReleased
	next := old.DeepCopy()
	next.Spec.Suspended = false
	request := adminRequest(t, admissionv1.Update, api.GroupVersion.Group, "Agent", "agents", next, old, f.actor)
	if !cetiAdminMaintenanceIntent(request).Allowed {
		t.Fatal("current Released cannot resume")
	}
	for _, freshRequest := range []bool{false, true} {
		edited := old.DeepCopy()
		edited.Spec.Model = "another-model"
		if freshRequest {
			edited.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-next-request", ExpectedRevision: old.Status.HelmMaintenance.Revision}
		}
		request := adminRequest(t, admissionv1.Update, api.GroupVersion.Group, "Agent", "agents", edited, old, f.actor)
		if response := cetiAdminMaintenanceIntent(request); response.Allowed != freshRequest {
			t.Fatalf("configuration edit without a fresh handoff=%t: %v", !freshRequest, response.Result)
		}
	}
	old.Status.HelmMaintenance.ObservedGeneration--
	request.OldObject.Raw = adminJSON(t, old)
	next.Status = old.Status
	request.Object.Raw = adminJSON(t, next)
	if cetiAdminMaintenanceIntent(request).Allowed {
		t.Fatal("stale Released resumed")
	}
}

func TestCetiAdminPVCOnlyGrows(t *testing.T) {
	f := newCetiAdminFixture(t)
	old := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: "home", Namespace: f.target.Status.Namespace, UID: "home-uid", ResourceVersion: "1"}, Spec: corev1.PersistentVolumeClaimSpec{VolumeName: "same-pv", Resources: corev1.VolumeResourceRequirements{Requests: corev1.ResourceList{corev1.ResourceStorage: resource.MustParse("10Gi")}}}}
	for _, size := range []string{"20Gi", "10Gi", "5Gi"} {
		next := old.DeepCopy()
		next.Spec.Resources.Requests[corev1.ResourceStorage] = resource.MustParse(size)
		response := cetiAdminPVCGrowth(adminRequest(t, admissionv1.Update, "", "PersistentVolumeClaim", "persistentvolumeclaims", next, old, f.actor))
		if response.Allowed != (size == "20Gi") {
			t.Fatalf("%s: %v", size, response.Result)
		}
	}
}

func maintenanceSecret(t *testing.T, agent *api.Agent, revision int64, status string, changes ...func(map[string]any)) *corev1.Secret {
	t.Helper()
	payload := map[string]any{"name": agent.Status.HelmReleaseName, "namespace": agent.Status.Namespace, "version": revision,
		"info": map[string]any{"status": status, "description": "synthetic"}, "manifest": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: runtime-config\n", "config": map[string]any{"retained": "synthetic-value"}}
	for _, change := range changes {
		change(payload)
	}
	var buf bytes.Buffer
	writer := gzip.NewWriter(&buf)
	if _, err := writer.Write(adminJSON(t, payload)); err != nil {
		t.Fatal(err)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	return &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: fmt.Sprintf("sh.helm.release.v1.%s.v%d", agent.Status.HelmReleaseName, revision), Namespace: agent.Status.Namespace, UID: types.UID(fmt.Sprintf("revision-%d", revision)), ResourceVersion: "1", Labels: map[string]string{"name": agent.Status.HelmReleaseName, "owner": "helm", "version": fmt.Sprint(revision), "status": status}}, Type: "helm.sh/release.v1", Data: map[string][]byte{"release": []byte(base64.StdEncoding.EncodeToString(buf.Bytes()))}}
}

func TestCetiAdminHeldWritesOnlyRepairTheHeldRevision(t *testing.T) {
	f := newCetiAdminFixture(t)
	ctx := context.Background()
	f.updateTarget(t, func(agent *api.Agent) {
		agent.Spec.Suspended = true
		agent.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-repair-only", ExpectedRevision: 2}
		agent.Status.HelmMaintenance = &api.HelmMaintenanceStatus{RequestID: agent.Spec.Helm.Maintenance.RequestID, Revision: 2, ObservedGeneration: agent.Generation, Phase: api.HelmMaintenancePhaseHeld}
	})
	config := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "runtime-config", Namespace: f.target.Status.Namespace, UID: "runtime-config-uid", ResourceVersion: "1"}}
	f.heldMaintenance(t, []cetiadmin.ManagedResource{{APIVersion: "v1", Kind: "ConfigMap", ObjectIdentity: cetiadmin.ObjectIdentity{Name: config.Name, Namespace: config.Namespace, UID: config.UID}}})
	changed := config.DeepCopy()
	changed.Data = map[string]string{"setting": "changed"}
	deployed, pending := maintenanceSecret(t, f.target, 1, "deployed"), maintenanceSecret(t, f.target, 2, "pending-upgrade")
	next := maintenanceSecret(t, f.target, 3, "pending-rollback")
	next.UID, next.ResourceVersion = "", ""
	labeled := maintenanceSecret(t, f.target, 2, "failed")
	labeled.Labels["cetirun.microsoft.com/completed-helm-revision"] = "2"
	for _, test := range []struct {
		name           string
		operation      admissionv1.Operation
		kind, resource string
		next, old      client.Object
		allowed        bool
	}{
		{"mark the held pending revision failed", admissionv1.Update, "Secret", "secrets", maintenanceSecret(t, f.target, 2, "failed"), pending, true},
		{"mark it deployed", admissionv1.Update, "Secret", "secrets", maintenanceSecret(t, f.target, 2, "deployed"), pending, false},
		{"change its values", admissionv1.Update, "Secret", "secrets", maintenanceSecret(t, f.target, 2, "failed", func(payload map[string]any) {
			payload["config"] = map[string]any{"retained": "different"}
		}), pending, false},
		{"change its description", admissionv1.Update, "Secret", "secrets", maintenanceSecret(t, f.target, 2, "failed", func(payload map[string]any) {
			payload["info"].(map[string]any)["description"] = "different"
		}), pending, false},
		{"change its labels", admissionv1.Update, "Secret", "secrets", labeled, pending, false},
		{"mark the held revision failed when it is not pending", admissionv1.Update, "Secret", "secrets",
			maintenanceSecret(t, f.target, 2, "failed"), maintenanceSecret(t, f.target, 2, "deployed"), false},
		{"mark another pending revision failed", admissionv1.Update, "Secret", "secrets",
			maintenanceSecret(t, f.target, 3, "failed"), maintenanceSecret(t, f.target, 3, "pending-upgrade"), false},
		{"supersede an older revision", admissionv1.Update, "Secret", "secrets", maintenanceSecret(t, f.target, 1, "superseded"), deployed, false},
		{"create the next revision", admissionv1.Create, "Secret", "secrets", next, nil, false},
		{"update a bound runtime object", admissionv1.Update, "ConfigMap", "configmaps", changed, config, false},
		{"delete a revision", admissionv1.Delete, "Secret", "secrets", nil, pending, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			request := adminRequest(t, test.operation, "", test.kind, test.resource, test.next, test.old, f.actor)
			if result := f.guard.Validate(ctx, request); result.Allowed != test.allowed {
				t.Fatalf("allowed=%v: %v", result.Allowed, result.Result)
			}
		})
	}
}

func TestCetiAdminHelmRevisionRepair(t *testing.T) {
	for _, status := range pendingRevisionStatuses {
		t.Run(status, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			f.updateTarget(t, func(agent *api.Agent) {
				agent.Spec.Suspended = true
				agent.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-123456", ExpectedRevision: 1}
				agent.Status.HelmMaintenance = &api.HelmMaintenanceStatus{RequestID: "maintenance-123456", ObservedGeneration: agent.Generation, Revision: 1, Phase: api.HelmMaintenancePhaseHeld}
			})
			f.heldMaintenance(t, nil)
			agent := f.target
			old, next := maintenanceSecret(t, agent, 1, status), maintenanceSecret(t, agent, 1, "failed")
			request := adminRequest(t, admissionv1.Update, "", "Secret", "secrets", next, old, f.actor)
			if result := f.guard.cetiAdminHelmWrite(context.Background(), request, agent, f.targetIdentity); !result.Allowed {
				t.Fatal(result.Result)
			}
			next.Labels["status"] = "deployed"
			request.Object.Raw = adminJSON(t, next)
			if f.guard.cetiAdminHelmWrite(context.Background(), request, agent, f.targetIdentity).Allowed {
				t.Fatal("label/payload disagreement accepted")
			}
			agent.Status.HelmMaintenance.ObservedGeneration--
			request.Object.Raw = adminJSON(t, maintenanceSecret(t, agent, 1, "failed"))
			if f.guard.cetiAdminHelmWrite(context.Background(), request, agent, f.targetIdentity).Allowed {
				t.Fatal("stale maintenance accepted")
			}
		})
	}
}
