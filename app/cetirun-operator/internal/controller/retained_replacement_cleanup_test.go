// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/aigateway"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/azure"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxcoordination"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	w "github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
	"github.com/Azure/CetiRun/app/internal/instanceinitialization"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

const retainedOriginalUID = "77777777-7777-4777-8777-777777777777"

type retainedReplacementFixture struct {
	r         *AgentReconciler
	storage   client.WithWatch
	agent     *api.Agent
	namespace *corev1.Namespace
	retained  []client.Object
}

func newRetainedReplacementFixture(t *testing.T, runtimeType api.AgentType, extraFinalizers ...string) *retainedReplacementFixture {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := clientgoscheme.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := api.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	agent := &api.Agent{
		ObjectMeta: metav1.ObjectMeta{Name: "replacement", UID: testAgentIdentityInstanceUID,
			Finalizers: append([]string{api.Finalizer}, extraFinalizers...), DeletionTimestamp: &metav1.Time{Time: metav1.Now().Time}},
		Spec: api.AgentSpec{Agent: api.HarnessSpec{Type: runtimeType}},
	}
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
		Name: instanceNamespace(agent.Name), UID: "original-namespace-uid",
		Annotations: map[string]string{instanceinitialization.RetainedOwnerAnnotation: retainedOriginalUID},
	}}
	meta := metav1.ObjectMeta{Name: "preserved", Namespace: namespace.Name, UID: "old-resource",
		Labels: map[string]string{aiGatewayAgentUIDLabel: retainedOriginalUID}}
	retained := []client.Object{
		namespace, &corev1.Secret{ObjectMeta: meta, Data: map[string][]byte{"token": []byte("synthetic-original")}},
		&corev1.Service{ObjectMeta: meta}, &corev1.Pod{ObjectMeta: meta},
		&rbacv1.Role{ObjectMeta: meta}, &rbacv1.RoleBinding{ObjectMeta: meta},
		&appsv1.StatefulSet{ObjectMeta: meta}, &corev1.ConfigMap{ObjectMeta: meta},
	}
	objects := append([]client.Object{agent}, retained...)
	storage := fake.NewClientBuilder().WithScheme(scheme).WithStatusSubresource(agent).WithObjects(objects...).Build()
	for _, object := range objects {
		if err := storage.Get(t.Context(), client.ObjectKeyFromObject(object), object); err != nil {
			t.Fatal(err)
		}
	}
	rejectNamespaceAccess := func(object client.Object) {
		t.Helper()
		if object.GetNamespace() == namespace.Name {
			t.Fatalf("replacement accessed a retained namespace object: %T %s", object, object.GetName())
		}
	}
	guard := interceptor.NewClient(storage, interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
			if key.Namespace == namespace.Name {
				t.Fatalf("replacement read a retained namespace object: %T %s", object, key)
			}
			return c.Get(ctx, key, object, options...)
		},
		List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, options ...client.ListOption) error {
			opts := &client.ListOptions{}
			opts.ApplyOptions(options)
			if opts.Namespace == namespace.Name {
				t.Fatalf("replacement listed retained namespace contents: %T", list)
			}
			return c.List(ctx, list, options...)
		},
		Create: func(ctx context.Context, c client.WithWatch, object client.Object, options ...client.CreateOption) error {
			rejectNamespaceAccess(object)
			t.Fatalf("unexpected replacement cleanup create: %T", object)
			return nil
		},
		Update: func(ctx context.Context, c client.WithWatch, object client.Object, options ...client.UpdateOption) error {
			t.Fatalf("unexpected replacement cleanup update: %T", object)
			return nil
		},
		Delete: func(ctx context.Context, c client.WithWatch, object client.Object, options ...client.DeleteOption) error {
			rejectNamespaceAccess(object)
			if _, ok := object.(*corev1.Secret); !ok || object.GetNamespace() != registryauth.DefaultNamespace {
				t.Fatalf("unexpected replacement cleanup delete: %T", object)
			}
			opts := &client.DeleteOptions{}
			opts.ApplyOptions(options)
			if opts.Preconditions == nil || opts.Preconditions.UID == nil || opts.Preconditions.ResourceVersion == nil ||
				*opts.Preconditions.UID != object.GetUID() || *opts.Preconditions.ResourceVersion != object.GetResourceVersion() {
				t.Fatal("registry cleanup must be UID/RV conditional")
			}
			return c.Delete(ctx, object, options...)
		},
		Patch: func(ctx context.Context, c client.WithWatch, object client.Object, patch client.Patch, options ...client.PatchOption) error {
			current, ok := object.(*api.Agent)
			if !ok || current.UID != agent.UID {
				t.Fatalf("unexpected replacement cleanup patch: %T", object)
			}
			data, err := patch.Data(current)
			if err != nil {
				t.Fatal(err)
			}
			var document struct {
				Metadata struct {
					UID             types.UID `json:"uid"`
					ResourceVersion string    `json:"resourceVersion"`
				} `json:"metadata"`
			}
			if err := json.Unmarshal(data, &document); err != nil {
				t.Fatal(err)
			}
			if patch.Type() != types.MergePatchType || document.Metadata.UID != current.UID ||
				document.Metadata.ResourceVersion != current.ResourceVersion {
				t.Fatal("finalizer patch must carry typed UID/RV preconditions")
			}
			return c.Patch(ctx, object, patch, options...)
		},
	})
	f := &retainedReplacementFixture{storage: storage, agent: agent, namespace: namespace, retained: retained,
		r: &AgentReconciler{Client: guard, APIReader: guard, Scheme: scheme, OperatorNamespace: "cetirun-system",
			EventRecorder: record.NewFakeRecorder(100)}}
	// A nil Helm client makes every accidental Helm call fail this test.
	t.Cleanup(func() {
		for _, before := range f.retained {
			after := before.DeepCopyObject().(client.Object)
			if err := storage.Get(context.Background(), client.ObjectKeyFromObject(before), after); err != nil || !reflect.DeepEqual(before, after) {
				t.Errorf("retained resource changed: %T %s: %v", before, before.GetName(), err)
			}
		}
	})
	return f
}

func (f *retainedReplacementFixture) reconcile(t *testing.T) error {
	t.Helper()
	_, err := f.r.Reconcile(t.Context(), ctrl.Request{NamespacedName: client.ObjectKeyFromObject(f.agent)})
	return err
}

func (f *retainedReplacementFixture) assertFinalizer(t *testing.T) {
	t.Helper()
	current := &api.Agent{}
	if err := f.storage.Get(t.Context(), client.ObjectKeyFromObject(f.agent), current); err != nil || !slices.Contains(current.Finalizers, api.Finalizer) {
		t.Fatalf("unconfirmed cleanup lost its finalizer: %v", err)
	}
	if slices.Contains(f.agent.Finalizers, api.SandboxHoldFinalizer) && !slices.Contains(current.Finalizers, api.SandboxHoldFinalizer) {
		t.Fatal("unconfirmed cleanup released the Sandbox hold")
	}
}

func (f *retainedReplacementFixture) assertDeleted(t *testing.T) {
	t.Helper()
	if err := f.storage.Get(t.Context(), client.ObjectKeyFromObject(f.agent), &api.Agent{}); !apierrors.IsNotFound(err) {
		t.Fatalf("replacement was not deleted: %v", err)
	}
}

func (f *retainedReplacementFixture) saveStatus(t *testing.T) {
	t.Helper()
	if err := f.storage.Status().Update(t.Context(), f.agent); err != nil {
		t.Fatal(err)
	}
}

func TestRetainedReplacementDeletion(t *testing.T) {
	for _, typ := range []api.AgentType{api.AgentTypeHermes, api.AgentTypeOpenClaw} {
		t.Run(string(typ), func(t *testing.T) {
			f := newRetainedReplacementFixture(t, typ)
			if err := f.reconcile(t); err != nil {
				t.Fatal(err)
			}
			f.assertDeleted(t)
		})
	}
	t.Run("unrelated-finalizer", func(t *testing.T) {
		f := newRetainedReplacementFixture(t, api.AgentTypeHermes, "example.com/cleanup")
		if err := f.reconcile(t); err != nil {
			t.Fatal(err)
		}
		current := &api.Agent{}
		if err := f.storage.Get(t.Context(), client.ObjectKeyFromObject(f.agent), current); err != nil ||
			!slices.Equal(current.Finalizers, []string{"example.com/cleanup"}) {
			t.Fatalf("replacement changed foreign finalizers: %v %+v", err, current.Finalizers)
		}
	})
	t.Run("selected-sandbox-without-execution", func(t *testing.T) {
		f := newRetainedReplacementFixture(t, api.AgentTypeHermes)
		f.agent.Spec.SandboxRef = "standard"
		if err := f.storage.Update(t.Context(), f.agent); err != nil {
			t.Fatal(err)
		}
		if err := f.reconcile(t); err != nil {
			t.Fatal(err)
		}
		f.assertDeleted(t)
	})
}

func TestRetainedReplacementPreExecutionMarkers(t *testing.T) {
	for _, phase := range []string{"", api.PhasePending, api.PhaseFailed, api.PhaseSuspended} {
		for _, hold := range []bool{false, true} {
			t.Run(phase+fmt.Sprint("/hold=", hold), func(t *testing.T) {
				finalizers := []string{"example.com/cleanup"}
				if hold {
					finalizers = append(finalizers, api.SandboxHoldFinalizer)
				}
				f := newRetainedReplacementFixture(t, api.AgentTypeHermes, finalizers...)
				f.agent.Status.Phase = phase
				f.saveStatus(t)
				if err := f.reconcile(t); err != nil {
					t.Fatal(err)
				}
				current := &api.Agent{}
				if err := f.storage.Get(t.Context(), client.ObjectKeyFromObject(f.agent), current); err != nil ||
					!slices.Equal(current.Finalizers, []string{"example.com/cleanup"}) {
					t.Fatalf("cleanup did not release only its own markers: %v %+v", err, current.Finalizers)
				}
				// Retry after restart with only the foreign finalizer remaining.
				f.r = &AgentReconciler{Client: f.r.Client, APIReader: f.r.APIReader, OperatorNamespace: f.r.OperatorNamespace}
				if err := f.reconcile(t); err != nil {
					t.Fatal(err)
				}
			})
		}
	}
	t.Run("hold-without-ordinary-finalizer", func(t *testing.T) {
		f := newRetainedReplacementFixture(t, api.AgentTypeOpenClaw, api.SandboxHoldFinalizer)
		f.agent.Finalizers = []string{api.SandboxHoldFinalizer}
		if err := f.storage.Update(t.Context(), f.agent); err != nil {
			t.Fatal(err)
		}
		if err := f.reconcile(t); err != nil {
			t.Fatal(err)
		}
		f.assertDeleted(t)
	})
}

func TestRetainedReplacementRegistryCleanup(t *testing.T) {
	for _, mode := range []string{"success", "failure", "unconfirmed", "list-failure"} {
		t.Run(mode, func(t *testing.T) {
			f := newRetainedReplacementFixture(t, api.AgentTypeHermes, api.SandboxHoldFinalizer)
			own := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{
				Name: "registry-source-replacement", Namespace: registryauth.DefaultNamespace, UID: "replacement-source",
				OwnerReferences: []metav1.OwnerReference{registryauth.Owner(f.agent)}, Labels: registryauth.Labels(f.agent.UID),
			}}
			old := own.DeepCopy()
			old.Name, old.UID = "registry-source-original", "original-source"
			old.OwnerReferences[0].UID = retainedOriginalUID
			old.Labels = registryauth.Labels(retainedOriginalUID)
			for _, secret := range []*corev1.Secret{own, old} {
				if err := f.storage.Create(t.Context(), secret); err != nil {
					t.Fatal(err)
				}
			}
			f.retained = append(f.retained, old.DeepCopy())
			guard := f.r.Client.(client.WithWatch)
			switch mode {
			case "failure", "unconfirmed":
				f.r.Client = interceptor.NewClient(guard, interceptor.Funcs{
					Delete: func(ctx context.Context, c client.WithWatch, object client.Object, options ...client.DeleteOption) error {
						if mode == "failure" {
							return errors.New("synthetic registry deletion failure")
						}
						return nil
					},
				})
			case "list-failure":
				f.r.APIReader = interceptor.NewClient(guard, interceptor.Funcs{
					List: func(context.Context, client.WithWatch, client.ObjectList, ...client.ListOption) error {
						return errors.New("synthetic registry list failure")
					},
				})
			}
			err := f.reconcile(t)
			if mode != "success" {
				if err == nil {
					t.Fatal("registry cleanup failure was ignored")
				}
				f.assertFinalizer(t)
				f.r.Client, f.r.APIReader = guard, guard
				err = f.reconcile(t)
			}
			if err != nil {
				t.Fatal(err)
			}
			f.assertDeleted(t)
			if err := f.storage.Get(t.Context(), client.ObjectKeyFromObject(own), &corev1.Secret{}); !apierrors.IsNotFound(err) {
				t.Fatal("replacement registry source survived", err)
			}
		})
	}
}

func (f *retainedReplacementFixture) broker(t *testing.T, status *int) *int {
	t.Helper()
	calls := new(int)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		(*calls)++
		if req.Method != http.MethodDelete || req.URL.Path != "/operator/v1/instances/"+string(f.agent.UID)+"/authorization" {
			t.Errorf("cleanup targeted another Agent: %s %s", req.Method, req.URL.Path)
		}
		w.WriteHeader(*status)
	}))
	t.Cleanup(server.Close)
	f.r.ConnectionsMCPBrokerNamespace, f.r.ConnectionsMCPBrokerServiceAccount = "broker-system", "broker"
	f.r.AgentIdentityBrokerURL, f.r.AgentIdentityHTTPClient = server.URL, server.Client()
	return calls
}

func TestRetainedReplacementBrokerCleanup(t *testing.T) {
	f := newRetainedReplacementFixture(t, api.AgentTypeOpenClaw, api.SandboxHoldFinalizer)
	status := http.StatusServiceUnavailable
	calls := f.broker(t, &status)
	if err := f.reconcile(t); err == nil {
		t.Fatal("Broker failure was ignored")
	}
	f.assertFinalizer(t)
	status = http.StatusNoContent
	if err := f.reconcile(t); err != nil {
		t.Fatal(err)
	}
	if *calls != 2 {
		t.Fatal("replacement did not retry its Broker cleanup")
	}
	f.assertDeleted(t)
}

func TestRetainedReplacementIdentityCleanup(t *testing.T) {
	for _, mode := range []string{"canonical", "recovered", "unknown-create", "lookup-failure", "delete-failure", "foreign-binding", "incomplete-binding", "ambiguous"} {
		t.Run(mode, func(t *testing.T) {
			f := newRetainedReplacementFixture(t, api.AgentTypeHermes, api.SandboxHoldFinalizer)
			status := http.StatusNoContent
			f.broker(t, &status)
			displayName := f.r.agentIdentityDisplayName(f.agent)
			identity := azure.ServicePrincipal{ID: testAgentIdentityObjectID, AppID: testAgentIdentityClientID,
				DisplayName: displayName, AgentIdentityBlueprintID: testAgentIdentityBlueprintID}
			directory := &fakeAgentIdentityDirectory{byObject: &identity, matches: []azure.ServicePrincipal{identity}}
			f.r.AgentIdentityBlueprintClientID = testAgentIdentityBlueprintID
			f.r.agentIdentityGraphClientFactory = func() (agentIdentityDirectoryClient, error) { return directory, nil }
			f.agent.Status.AgentIdentity = &api.AgentIdentityStatus{
				Phase: api.AgentIdentityPhaseProvisioning, ClientID: identity.AppID, ObjectID: identity.ID, DisplayName: displayName,
			}
			switch mode {
			case "recovered", "unknown-create", "ambiguous":
				f.agent.Status.AgentIdentity = &api.AgentIdentityStatus{CreationAttempted: true, DisplayName: displayName}
				if mode == "unknown-create" {
					directory.matches = nil
				} else if mode == "ambiguous" {
					directory.matches = append(directory.matches, identity)
				}
			case "lookup-failure":
				directory.getObjectErr = errors.New("synthetic lookup failure")
			case "delete-failure":
				directory.deleteErr = errors.New("synthetic deletion failure")
			case "foreign-binding":
				f.agent.Status.AgentIdentity.DisplayName = "cetirun-agent-" + retainedOriginalUID
				identity.DisplayName = f.agent.Status.AgentIdentity.DisplayName
			case "incomplete-binding":
				f.agent.Status.AgentIdentity.ObjectID = ""
			}
			f.saveStatus(t)
			directory.onDelete = func(objectID string) {
				if objectID != testAgentIdentityObjectID {
					t.Fatal("deleted an identity outside the replacement binding")
				}
			}
			err := f.reconcile(t)
			if mode == "canonical" || mode == "recovered" {
				if err != nil || directory.deleteCalls != 1 {
					t.Fatalf("replacement identity cleanup failed: %v calls=%d", err, directory.deleteCalls)
				}
				if mode == "recovered" && directory.lastLookupDisplayName != displayName {
					t.Fatal("recovery lookup was not scoped to replacement UID")
				}
				f.assertDeleted(t)
			} else {
				if err == nil {
					t.Fatal("unconfirmed identity cleanup was accepted")
				}
				f.assertFinalizer(t)
				if mode != "delete-failure" && directory.deleteCalls != 0 {
					t.Fatal("invalid binding reached directory deletion")
				}
			}
		})
	}
}

func TestRetainedReplacementGatewayCleanup(t *testing.T) {
	for _, mode := range []string{"unrecorded", "recorded", "key-failure", "list-failure", "model-failure", "unconfigured"} {
		t.Run(mode, func(t *testing.T) {
			f := newRetainedReplacementFixture(t, api.AgentTypeOpenClaw, api.SandboxHoldFinalizer)
			gateway := newFakeAIGateway()
			f.r.AIGateway = AIGatewayConfig{URL: testAIGatewayURL, MasterKeySecretName: "gateway-key"}
			f.r.aiGatewayClientFactory = func(context.Context) (aiGatewayKeyClient, error) { return gateway, nil }
			original := f.agent.DeepCopy()
			original.UID = retainedOriginalUID
			gateway.keys["replacement"] = &aigateway.Key{Alias: aiGatewayKeyAlias(f.agent)}
			gateway.keys["original"] = &aigateway.Key{Alias: aiGatewayKeyAlias(original)}
			gateway.shared = append(gateway.shared,
				aigateway.Deployment{ID: "replacement-route", AccessGroups: []string{copilotAccessGroup(f.agent)}},
				aigateway.Deployment{ID: "original-route", AccessGroups: []string{copilotAccessGroup(original)}})
			switch mode {
			case "recorded", "unconfigured":
				f.agent.Status.AIGateway = &api.AIGatewayStatus{KeyAlias: aiGatewayKeyAlias(f.agent)}
				f.saveStatus(t)
				if mode == "unconfigured" {
					f.r.AIGateway = AIGatewayConfig{}
				}
			case "key-failure":
				gateway.deleteErr = errors.New("synthetic key deletion failure")
			case "list-failure":
				gateway.listErr = errors.New("synthetic model listing failure")
			case "model-failure":
				gateway.deleteModelErr = errors.New("synthetic model deletion failure")
			}
			err := f.reconcile(t)
			if mode == "unrecorded" || mode == "recorded" {
				if err != nil || gateway.keys["replacement"] != nil || gateway.keys["original"] == nil ||
					!slices.Equal(gateway.deletedAliases, []string{aiGatewayKeyAlias(f.agent)}) ||
					!slices.Equal(gateway.deletedModels, []string{"replacement-route"}) || len(gateway.deletedTokens) != 0 {
					t.Fatalf("Gateway cleanup was not UID-scoped: %v aliases=%v models=%v", err, gateway.deletedAliases, gateway.deletedModels)
				}
				f.assertDeleted(t)
			} else {
				if err == nil {
					t.Fatal("unconfirmed Gateway cleanup was accepted")
				}
				f.assertFinalizer(t)
			}
		})
	}
}

func TestRetainedReplacementRejectsExecutionHistory(t *testing.T) {
	for _, observation := range []string{"none", "suspended", "suspension-acknowledged"} {
		for _, mode := range []string{"namespace", "helm", "ready", "generation", "sandbox", "key-secret", "copilot",
			"bootstrap-receipt", "preparation-receipt", "grant-journal", "custom-receipt", "receipt-read-failure", "no-reader",
			"bootstrap-finalizer", "preparation-finalizer", "custom-finalizer",
			"current-owner-marker", "malformed-marker", "namespace-owner", "namespace-uid-annotation", "writer-pin"} {
			t.Run(mode+"/"+observation, func(t *testing.T) {
				suspended := observation != "none"
				var finalizers []string
				if finalizer := map[string]string{
					"bootstrap-finalizer": api.SandboxBootstrapFinalizer, "preparation-finalizer": api.SandboxPreparationFinalizer,
					"custom-finalizer": customOwnershipFinalizer,
				}[mode]; finalizer != "" {
					finalizers = append(finalizers, finalizer)
				}
				if suspended {
					finalizers = append(finalizers, api.SandboxHoldFinalizer)
				}
				f := newRetainedReplacementFixture(t, api.AgentTypeHermes, finalizers...)
				if suspended {
					f.agent.Status.Phase = api.PhaseSuspended
				}
				if observation == "suspension-acknowledged" {
					setRetainedReplacementSuspensionAcknowledgement(t, f, false)
				}
				var key client.ObjectKey
				switch mode {
				case "namespace":
					f.agent.Status.Namespace = f.namespace.Name
				case "helm":
					f.agent.Status.HelmReleaseName = helmReleaseName(f.agent.Name)
				case "ready":
					f.agent.Status.Phase = api.PhaseReady
				case "generation":
					f.agent.Status.ObservedGeneration = 1
				case "sandbox":
					f.agent.Status.Sandbox = &api.SandboxStatus{}
				case "key-secret":
					f.agent.Status.AIGateway = &api.AIGatewayStatus{KeySecretName: aiGatewayKeySecretName}
				case "copilot":
					f.agent.Status.AIGateway = &api.AIGatewayStatus{Copilot: &api.AIGatewayCopilotStatus{Registered: []string{"original-route"}}}
				case "bootstrap-receipt":
					key = f.r.sandboxBootstrapKey(f.agent)
				case "preparation-receipt":
					key = f.r.sandboxPreparationKey(f.agent)
				case "grant-journal":
					key = client.ObjectKey{Namespace: f.r.OperatorNamespace, Name: sandboxpolicy.GrantJournalName(f.agent.UID)}
				case "custom-receipt":
					key = f.r.ownershipKey(f.agent)
				case "receipt-read-failure":
					f.r.APIReader = interceptor.NewClient(f.r.Client.(client.WithWatch), interceptor.Funcs{
						Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
							if _, ok := object.(*corev1.ConfigMap); ok {
								return errors.New("synthetic receipt read failure")
							}
							return c.Get(ctx, key, object, options...)
						},
					})
				case "no-reader":
					f.r.APIReader = nil
				case "current-owner-marker":
					f.namespace.Annotations[instanceinitialization.RetainedOwnerAnnotation] = string(f.agent.UID)
				case "malformed-marker":
					f.namespace.Annotations[instanceinitialization.RetainedOwnerAnnotation] = ""
				case "namespace-owner":
					f.namespace.OwnerReferences = []metav1.OwnerReference{registryauth.Owner(f.agent)}
				case "namespace-uid-annotation":
					f.namespace.Annotations[customAgentUID] = string(f.agent.UID)
				case "writer-pin":
					f.namespace.Finalizers = []string{api.FinalizerInitializationWriter}
				}
				f.saveStatus(t)
				if err := f.storage.Update(t.Context(), f.namespace); err != nil {
					t.Fatal(err)
				}
				if key.Name != "" {
					// Even a malformed receipt is evidence, not proof of absence.
					if err := f.storage.Create(t.Context(), &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: key.Name, Namespace: key.Namespace}}); err != nil {
						t.Fatal(err)
					}
				}
				if err := f.reconcile(t); err == nil {
					t.Fatal("unconfirmed or progressed replacement was finalized")
				}
				f.assertFinalizer(t)
			})
		}
	}
}

func TestRetainedReplacementRejectsStaleAgent(t *testing.T) {
	for _, mode := range []string{"revision", "uid", "patch-race"} {
		t.Run(mode, func(t *testing.T) {
			f := newRetainedReplacementFixture(t, api.AgentTypeHermes, api.SandboxHoldFinalizer)
			stale := f.agent.DeepCopy()
			if mode == "uid" {
				stale.UID = "88888888-8888-4888-8888-888888888888"
			} else if mode == "revision" {
				f.agent.Annotations = map[string]string{"example.com/revision": "new"}
				if err := f.storage.Update(t.Context(), f.agent); err != nil {
					t.Fatal(err)
				}
			} else {
				f.r.Client = interceptor.NewClient(f.r.Client.(client.WithWatch), interceptor.Funcs{
					Patch: func(ctx context.Context, c client.WithWatch, object client.Object, patch client.Patch, options ...client.PatchOption) error {
						current := &api.Agent{}
						if err := f.storage.Get(ctx, client.ObjectKeyFromObject(object), current); err != nil {
							t.Fatal(err)
						}
						current.Annotations = map[string]string{"example.com/concurrent": "change"}
						if err := f.storage.Update(ctx, current); err != nil {
							t.Fatal(err)
						}
						return c.Patch(ctx, object, patch, options...)
					},
				})
			}
			handled, _, err := f.r.deleteRetainedNamespaceReplacement(t.Context(), stale)
			if !handled || err == nil {
				t.Fatal("stale replacement finalized a newer Agent revision")
			}
			f.assertFinalizer(t)
		})
	}
}

func TestRetainedReplacementRechecksNamespaceAfterCleanup(t *testing.T) {
	for _, field := range []string{"uid", "resourceVersion"} {
		t.Run(field, func(t *testing.T) {
			f := newRetainedReplacementFixture(t, api.AgentTypeHermes, api.SandboxHoldFinalizer)
			reads := 0
			f.r.APIReader = interceptor.NewClient(f.r.Client.(client.WithWatch), interceptor.Funcs{
				Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
					if err := c.Get(ctx, key, object, options...); err != nil {
						return err
					}

					if namespace, ok := object.(*corev1.Namespace); ok {
						reads++
						if reads == 2 {
							if field == "uid" {
								namespace.UID = "changed-namespace"
							} else {
								namespace.ResourceVersion = "changed-version"
							}
						}
					}
					return nil
				},
			})
			if err := f.reconcile(t); err == nil {
				t.Fatal("replacement ignored a namespace identity/revision change during cleanup")
			}
			f.assertFinalizer(t)
		})
	}
}

func TestRetainedReplacementRechecksExecutionEvidence(t *testing.T) {
	for _, mode := range []string{"persisted-status", "receipt-after-cleanup"} {
		t.Run(mode, func(t *testing.T) {
			f := newRetainedReplacementFixture(t, api.AgentTypeOpenClaw, api.SandboxHoldFinalizer)
			f.agent.Status.Phase = api.PhaseSuspended
			if mode == "persisted-status" {
				f.agent.Status.Namespace = f.namespace.Name
				f.saveStatus(t)
				f.agent.Status.Namespace = ""
			} else {
				f.saveStatus(t)
				reads := 0
				f.r.APIReader = interceptor.NewClient(f.r.Client.(client.WithWatch), interceptor.Funcs{
					Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
						if _, ok := object.(*api.Agent); ok {
							reads++
							if reads == 2 {
								key := f.r.sandboxPreparationKey(f.agent)
								if err := f.storage.Create(ctx, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{
									Name: key.Name, Namespace: key.Namespace,
								}}); err != nil {
									t.Fatal(err)
								}
							}
						}
						return c.Get(ctx, key, object, options...)
					},
				})
			}
			if handled, _, err := f.r.deleteRetainedNamespaceReplacement(t.Context(), f.agent); !handled || err == nil {
				t.Fatal("uncached execution evidence was ignored")
			}
			f.assertFinalizer(t)
			f.r = &AgentReconciler{Client: f.r.Client, APIReader: f.r.Client, OperatorNamespace: f.r.OperatorNamespace}
			if err := f.reconcile(t); err == nil {
				t.Fatal("restart ignored the durable execution evidence")
			}
			f.assertFinalizer(t)
		})
	}
}

func TestRetainedReplacementExecutionReservation(t *testing.T) {
	for _, mode := range []string{"absent", "original", "reserved", "stopping", "unavailable", "wrong-namespace"} {
		t.Run(mode, func(t *testing.T) {
			f := newRetainedReplacementFixture(t, api.AgentTypeHermes, api.SandboxHoldFinalizer)
			setRetainedReplacementSuspensionAcknowledgement(t, f, false)
			state, err := sandboxcoordination.NewState(f.r.OperatorNamespace, "coordination")
			if err != nil {
				t.Fatal(err)
			}
			state.UID = "coordination-uid"
			if mode != "unavailable" {
				if err := f.storage.Create(t.Context(), state); err != nil {
					t.Fatal(err)
				}
			}
			store := &sandboxcoordination.Store{Client: f.storage, APIReader: f.storage, Namespace: state.Namespace,
				Identity: w.ObjectIdentity{Name: state.Name, UID: state.UID}}
			if mode == "original" || mode == "reserved" || mode == "stopping" {
				uid := f.agent.UID
				if mode == "original" {
					uid = retainedOriginalUID
				}
				intent := sandboxcoordination.NativeIntent{
					Agent: w.ObjectIdentity{Name: f.agent.Name, UID: uid}, AgentGeneration: 1,
					Namespace: w.ObjectIdentity{Name: f.namespace.Name, UID: f.namespace.UID},
					Home:      w.ObjectIdentity{Name: "home", UID: "home-uid"}, Workload: w.ObjectIdentity{Name: "workload", UID: "workload-uid"},
					Binding:  sandbox.Binding{AgentUID: uid, TeamUID: "team-uid", SandboxUID: "sandbox-uid", AgentPolicyUID: "policy-uid"},
					Revision: "reserved-revision", SourceDigests: map[string]string{},
				}
				for _, item := range []struct{ kind, name string }{{"Team", "team"}, {"Sandbox", "sandbox"}, {"AgentPolicy", "policy"}} {
					source := w.SourceReference{APIVersion: api.GroupVersion.String(), Kind: item.kind,
						Name: item.name, UID: types.UID(item.name + "-uid"), ResourceVersion: "1"}
					intent.Sources = append(intent.Sources, source)
					intent.SourceDigests[w.SourceKey(source)] = strings.Repeat("a", 64)
				}
				ticket, err := store.AcquireNative(t.Context(), intent)
				if err != nil {
					t.Fatal(err)
				}
				if mode == "stopping" {
					if _, err := store.BeginNativeStop(t.Context(), ticket); err != nil {
						t.Fatal(err)
					}
				}
			}
			f.r.SandboxNativeCoordination = store
			if mode == "wrong-namespace" {
				store.Namespace = f.namespace.Name
			}
			err = f.reconcile(t)
			if mode == "absent" || mode == "original" {
				if err != nil {
					t.Fatal(err)
				}
				f.assertDeleted(t)
			} else {
				if err == nil {
					t.Fatal("unconfirmed or reserved execution was finalized")
				}
				f.assertFinalizer(t)
			}
		})
	}
}
