// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller_test

import (
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"slices"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/controller"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

const initializationWriterOtherPin = "tests.cetirun.microsoft.com/namespace-drain"

func TestInitializationWriterWaitsAcrossRestartsWithoutTTL(t *testing.T) {
	states := []struct {
		name       string
		active     bool
		pending    bool
		receipt    string
		hasReceipt bool
	}{
		{name: "active", active: true, pending: true},
		{name: "active-without-marker", active: true},
		{name: "active-with-receipt", active: true, pending: true, receipt: "true", hasReceipt: true},
		{name: "active-with-receipt-without-marker", active: true, receipt: "true", hasReceipt: true},
		{name: "missing-receipt", pending: true},
		{name: "false-receipt", pending: true, receipt: "false", hasReceipt: true},
		{name: "empty-receipt", pending: true, hasReceipt: true},
		{name: "noncanonical-receipt", pending: true, receipt: "TRUE", hasReceipt: true},
	}
	for _, state := range states {
		for _, deleting := range []bool{false, true} {
			for _, namespaceExists := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/deleting=%t/namespace=%t", state.name, deleting, namespaceExists), func(t *testing.T) {
					agent := initializationWriterAgent(deleting)
					if !state.active {
						agent.Finalizers = slices.DeleteFunc(agent.Finalizers, func(f string) bool { return f == api.FinalizerInitializationWriter })
					}
					if !state.pending {
						delete(agent.Annotations, api.AnnotationInitializationPending)
					}
					if state.hasReceipt {
						agent.Annotations[api.AnnotationInitializationWritesDrained] = state.receipt
					}
					var namespace *corev1.Namespace
					if namespaceExists {
						namespace = initializationWriterNamespace(agent)
					}
					initializationWriterAssertWaitsAcrossRestarts(t, agent, namespace)
				})
			}
		}
	}
}

func TestInitializationWriterProgressCannotBypassAcknowledgement(t *testing.T) {
	for _, progress := range []string{"provisioning", "ready", "observed-generation", "lifecycle-finalizer"} {
		for _, state := range []string{"active", "active-with-receipt", "missing-receipt"} {
			for _, deleting := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/deleting=%t", progress, state, deleting), func(t *testing.T) {
					agent := initializationWriterAgent(deleting)
					switch progress {
					case "provisioning":
						agent.Status.Phase = api.PhaseProvisioning
					case "ready":
						agent.Status.Phase = api.PhaseReady
					case "observed-generation":
						agent.Status.ObservedGeneration = agent.Generation
					case "lifecycle-finalizer":
						agent.Finalizers = append(agent.Finalizers, "example.com/legacy-lifecycle")
					}
					switch state {
					case "active-with-receipt":
						agent.Annotations[api.AnnotationInitializationWritesDrained] = "true"
					case "missing-receipt":
						agent.Finalizers = []string{api.Finalizer}
						if progress == "lifecycle-finalizer" {
							agent.Finalizers = append(agent.Finalizers, "example.com/legacy-lifecycle")
						}
					}
					initializationWriterAssertWaitsAcrossRestarts(t, agent, initializationWriterNamespace(agent))
				})
			}
		}
	}
}

func TestInitializationWriterGarbageCollectionPreservesActiveWrites(t *testing.T) {
	for _, gcFinalizer := range []string{metav1.FinalizerDeleteDependents, metav1.FinalizerOrphanDependents} {
		for _, acknowledged := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/acknowledged=%t", gcFinalizer, acknowledged), func(t *testing.T) {
				agent := initializationWriterAgent(true)
				agent.Finalizers = append(agent.Finalizers, gcFinalizer)
				if acknowledged {
					agent.Annotations[api.AnnotationInitializationWritesDrained] = "true"
				}
				namespace := initializationWriterNamespace(agent)
				if gcFinalizer == metav1.FinalizerDeleteDependents {
					namespace.DeletionTimestamp = agent.DeletionTimestamp.DeepCopy()
				} else {
					// Orphan propagation can remove ownership, but not the writer's pin.
					namespace.OwnerReferences = nil
				}
				initializationWriterAssertWaitsAcrossRestarts(t, agent, namespace)
			})
		}
	}
}

func TestInitializationWriterAcknowledgedCleanupWaitsForNamespace(t *testing.T) {
	for _, terminating := range []bool{false, true} {
		for _, gcFinalizer := range []string{"", metav1.FinalizerDeleteDependents, metav1.FinalizerOrphanDependents} {
			t.Run(fmt.Sprintf("terminating=%t/gc=%s", terminating, gcFinalizer), func(t *testing.T) {
				ctx := context.Background()
				agent := initializationWriterAgent(true)
				initializationWriterAcknowledge(agent)
				if gcFinalizer != "" {
					agent.Finalizers = append(agent.Finalizers, gcFinalizer)
				}
				namespace := initializationWriterNamespace(agent)
				if terminating {
					namespace.DeletionTimestamp = agent.DeletionTimestamp.DeepCopy()
				}
				storage := initializationWriterStorage(agent, namespace)
				beforeAgent := initializationWriterRead(t, storage, agent)
				beforeNamespace := initializationWriterRead(t, storage, namespace).(*corev1.Namespace)
				var operations []string
				hooks := initializationWriterRejectMutations(t)
				hooks.Patch = func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
					current := initializationWriterRead(t, c, obj)
					initializationWriterAssertOptimisticPatch(t, obj, patch, current.GetResourceVersion())
					switch obj.(type) {
					case *corev1.Namespace:
						operations = append(operations, "unpin")
					case *api.Agent:
						if err := c.Get(ctx, client.ObjectKeyFromObject(namespace), &corev1.Namespace{}); !apierrors.IsNotFound(err) {
							t.Fatalf("Agent finalization preceded namespace disappearance: %v", err)
						}
						operations = append(operations, "finalize")
					default:
						t.Fatalf("unexpected patch of %T", obj)
					}
					return c.Patch(ctx, obj, patch, opts...)
				}
				hooks.Delete = func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
					if _, ok := obj.(*corev1.Namespace); !ok {
						t.Fatalf("unexpected deletion of %T", obj)
					}
					current := initializationWriterRead(t, c, namespace).(*corev1.Namespace)
					if slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) {
						t.Fatal("namespace deletion preceded writer unpin")
					}
					initializationWriterAssertDeletePreconditions(t, current, opts)
					operations = append(operations, "delete")
					return c.Delete(ctx, obj, opts...)
				}
				hc := &fakeHelmClient{}
				r := initializationWriterReconciler(interceptor.NewClient(storage, hooks), hc)
				request := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
				result, err := r.Reconcile(ctx, request)
				if err != nil || result.RequeueAfter <= 0 {
					t.Fatalf("namespace cleanup must wait: result=%+v err=%v", result, err)
				}
				initializationWriterAssertUnchanged(t, storage, beforeAgent)
				currentNamespace := initializationWriterRead(t, storage, namespace).(*corev1.Namespace)
				wantNamespace := beforeNamespace.DeepCopy()
				wantNamespace.Finalizers = []string{initializationWriterOtherPin}
				wantNamespace.ResourceVersion = currentNamespace.ResourceVersion
				wantNamespace.DeletionTimestamp = currentNamespace.DeletionTimestamp
				if currentNamespace.DeletionTimestamp.IsZero() || currentNamespace.ResourceVersion == beforeNamespace.ResourceVersion {
					t.Fatal("namespace was not unpinned and left terminating")
				}
				initializationWriterAssertUnchanged(t, storage, wantNamespace)
				wantOperations := []string{"unpin"}
				if !terminating {
					wantOperations = append(wantOperations, "delete")
				}
				if !slices.Equal(operations, wantOperations) {
					t.Fatalf("unexpected cleanup sequence: got %v want %v", operations, wantOperations)
				}

				result, err = r.Reconcile(ctx, request)
				if err != nil || result.RequeueAfter <= 0 {
					t.Fatalf("terminating namespace must still block Agent finalization: %+v %v", result, err)
				}
				initializationWriterAssertUnchanged(t, storage, beforeAgent, currentNamespace)
				if !slices.Equal(operations, wantOperations) {
					t.Fatalf("waiting repeated a mutation: %v", operations)
				}

				// The namespace controller, not the Agent reconciler, completes deletion.
				currentNamespace.Finalizers = nil
				if err := storage.Update(ctx, currentNamespace); err != nil {
					t.Fatal(err)
				}
				if err := storage.Get(ctx, client.ObjectKeyFromObject(namespace), &corev1.Namespace{}); !apierrors.IsNotFound(err) {
					t.Fatalf("namespace did not disappear after its final pin was released: %v", err)
				}
				result, err = r.Reconcile(ctx, request)
				if err != nil || result != (ctrl.Result{}) {
					t.Fatalf("cleanup did not finish: %+v %v", result, err)
				}
				wantOperations = append(wantOperations, "finalize")
				if !slices.Equal(operations, wantOperations) {
					t.Fatalf("unexpected finalization sequence: %v", operations)
				}
				if gcFinalizer == "" {
					if err := storage.Get(ctx, request.NamespacedName, &api.Agent{}); !apierrors.IsNotFound(err) {
						t.Fatalf("Agent survived removal of its final finalizer: %v", err)
					}
				} else {
					current := initializationWriterRead(t, storage, agent).(*api.Agent)
					want := beforeAgent.(*api.Agent).DeepCopy()
					want.Finalizers = []string{gcFinalizer}
					want.ResourceVersion = current.ResourceVersion
					initializationWriterAssertUnchanged(t, storage, want)
				}
				initializationWriterAssertNoHelm(t, hc)
			})
		}
	}
}

func TestInitializationWriterAcknowledgedCleanupPreservesForeignPins(t *testing.T) {
	for _, ownership := range []string{"unowned", "different-uid", "different-name", "different-kind", "different-api-version", "additional-owner"} {
		t.Run(ownership, func(t *testing.T) {
			agent := initializationWriterAgent(true)
			initializationWriterAcknowledge(agent)
			agent.Finalizers = append(agent.Finalizers, metav1.FinalizerDeleteDependents)
			namespace := initializationWriterNamespace(agent)
			initializationWriterChangeOwnership(namespace, ownership)
			secret := initializationWriterSecret(namespace, "foreign-content")
			storage := initializationWriterStorage(agent, namespace, secret)
			beforeAgent := initializationWriterRead(t, storage, agent).(*api.Agent)
			beforeNamespace := initializationWriterRead(t, storage, namespace)
			beforeSecret := initializationWriterRead(t, storage, secret)
			patches := 0
			hooks := initializationWriterRejectMutations(t)
			hooks.Patch = func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
				if _, ok := obj.(*api.Agent); !ok {
					t.Fatalf("foreign namespace cleanup patched %T", obj)
				}
				patches++
				initializationWriterAssertOptimisticPatch(t, obj, patch, beforeAgent.ResourceVersion)
				return c.Patch(ctx, obj, patch, opts...)
			}
			hc := &fakeHelmClient{}
			r := initializationWriterReconciler(interceptor.NewClient(storage, hooks), hc)
			result, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
			if err != nil || result != (ctrl.Result{}) || patches != 1 {
				t.Fatalf("foreign namespace should only allow Agent finalization: %+v %v patches=%d", result, err, patches)
			}
			current := initializationWriterRead(t, storage, agent).(*api.Agent)
			want := beforeAgent.DeepCopy()
			want.Finalizers = []string{metav1.FinalizerDeleteDependents}
			want.ResourceVersion = current.ResourceVersion
			initializationWriterAssertUnchanged(t, storage, want, beforeNamespace, beforeSecret)
			initializationWriterAssertNoHelm(t, hc)
		})
	}
}

func TestInitializationWriterNamespaceConflictPreventsUnpinAndLifecycleChange(t *testing.T) {
	for _, progressed := range []bool{false, true} {
		for _, race := range []string{"metadata-conflict", "replacement"} {
			t.Run(fmt.Sprintf("progressed=%t/%s", progressed, race), func(t *testing.T) {
				agent := initializationWriterAgent(true)
				initializationWriterAcknowledge(agent)
				if progressed {
					agent.Status.Phase = api.PhaseProvisioning
				}
				namespace := initializationWriterNamespace(agent)
				storage := initializationWriterStorage(agent, namespace)
				beforeAgent := initializationWriterRead(t, storage, agent)
				var concurrentNamespace *corev1.Namespace
				patches := 0
				hooks := initializationWriterRejectMutations(t)
				hooks.Patch = func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
					if _, ok := obj.(*corev1.Namespace); !ok {
						t.Fatalf("failed unpin advanced to patching %T", obj)
					}
					patches++
					current := initializationWriterRead(t, c, namespace).(*corev1.Namespace)
					initializationWriterAssertOptimisticPatch(t, obj, patch, current.ResourceVersion)
					concurrentNamespace = initializationWriterRaceNamespace(t, c, current, race)
					return c.Patch(ctx, obj, patch, opts...)
				}
				hc := &fakeHelmClient{}
				r := initializationWriterReconciler(interceptor.NewClient(storage, hooks), hc)
				_, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
				if !apierrors.IsConflict(err) || patches != 1 || concurrentNamespace == nil {
					t.Fatalf("stale unpin must fail with a conflict: err=%v patches=%d", err, patches)
				}
				if !slices.Contains(concurrentNamespace.Finalizers, api.FinalizerInitializationWriter) {
					t.Fatal("concurrent fixture lost its writer pin")
				}
				initializationWriterAssertUnchanged(t, storage, beforeAgent, concurrentNamespace)
				initializationWriterAssertNoHelm(t, hc)
			})
		}
	}
}

func TestInitializationWriterNamespaceConflictPreventsDeletion(t *testing.T) {
	for _, race := range []string{"metadata-conflict", "replacement"} {
		t.Run(race, func(t *testing.T) {
			agent := initializationWriterAgent(true)
			initializationWriterAcknowledge(agent)
			namespace := initializationWriterNamespace(agent)
			storage := initializationWriterStorage(agent, namespace)
			beforeAgent := initializationWriterRead(t, storage, agent)
			var concurrentNamespace *corev1.Namespace
			var operations []string
			hooks := initializationWriterRejectMutations(t)
			hooks.Patch = func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
				if _, ok := obj.(*corev1.Namespace); !ok {
					t.Fatalf("failed namespace deletion advanced to patching %T", obj)
				}
				current := initializationWriterRead(t, c, namespace)
				initializationWriterAssertOptimisticPatch(t, obj, patch, current.GetResourceVersion())
				operations = append(operations, "unpin")
				return c.Patch(ctx, obj, patch, opts...)
			}
			hooks.Delete = func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
				current := initializationWriterRead(t, c, namespace).(*corev1.Namespace)
				if _, ok := obj.(*corev1.Namespace); !ok || slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) {
					t.Fatalf("unexpected deletion before namespace unpin: %T %+v", obj, current.Finalizers)
				}
				initializationWriterAssertDeletePreconditions(t, current, opts)
				operations = append(operations, "delete")
				concurrentNamespace = initializationWriterRaceNamespace(t, c, current, race)
				return c.Delete(ctx, obj, opts...)
			}
			hc := &fakeHelmClient{}
			r := initializationWriterReconciler(interceptor.NewClient(storage, hooks), hc)
			_, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
			if !apierrors.IsConflict(err) || !slices.Equal(operations, []string{"unpin", "delete"}) || concurrentNamespace == nil {
				t.Fatalf("stale deletion must fail after unpin: err=%v operations=%v", err, operations)
			}
			initializationWriterAssertUnchanged(t, storage, beforeAgent, concurrentNamespace)
			initializationWriterAssertNoHelm(t, hc)
		})
	}
}

func TestInitializationWriterProgressedAcknowledgementRestoresAfterUnpin(t *testing.T) {
	for _, progress := range []string{"status", "lifecycle-finalizer"} {
		for _, deleting := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/deleting=%t", progress, deleting), func(t *testing.T) {
				agent := initializationWriterAgent(deleting)
				initializationWriterAcknowledge(agent)
				if progress == "status" {
					agent.Status.Phase = api.PhaseProvisioning
				} else {
					agent.Finalizers = append(agent.Finalizers, "example.com/legacy-lifecycle")
				}
				namespace := initializationWriterNamespace(agent)
				storage := initializationWriterStorage(agent, namespace)
				beforeAgent := initializationWriterRead(t, storage, agent).(*api.Agent)
				beforeNamespace := initializationWriterRead(t, storage, namespace).(*corev1.Namespace)
				var operations []string
				hooks := initializationWriterRejectMutations(t)
				hooks.Patch = func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
					current := initializationWriterRead(t, c, obj)
					initializationWriterAssertOptimisticPatch(t, obj, patch, current.GetResourceVersion())
					switch obj.(type) {
					case *corev1.Namespace:
						initializationWriterAssertUnchanged(t, c, beforeAgent)
						operations = append(operations, "unpin")
					case *api.Agent:
						ns := initializationWriterRead(t, c, namespace).(*corev1.Namespace)
						if slices.Contains(ns.Finalizers, api.FinalizerInitializationWriter) {
							t.Fatal("ordinary lifecycle restored before releasing the namespace writer pin")
						}
						operations = append(operations, "restore")
					default:
						t.Fatalf("unexpected patch of %T", obj)
					}
					return c.Patch(ctx, obj, patch, opts...)
				}
				hc := &fakeHelmClient{}
				r := initializationWriterReconciler(interceptor.NewClient(storage, hooks), hc)
				result, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
				if err != nil || !result.Requeue || result.RequeueAfter != 0 || !slices.Equal(operations, []string{"unpin", "restore"}) {
					t.Fatalf("lifecycle restoration must follow unpin: %+v %v operations=%v", result, err, operations)
				}
				current := initializationWriterRead(t, storage, agent).(*api.Agent)
				wantAgent := beforeAgent.DeepCopy()
				delete(wantAgent.Annotations, api.AnnotationInitializationPending)
				wantAgent.ResourceVersion = current.ResourceVersion
				currentNamespace := initializationWriterRead(t, storage, namespace).(*corev1.Namespace)
				wantNamespace := beforeNamespace.DeepCopy()
				wantNamespace.Finalizers = []string{initializationWriterOtherPin}
				wantNamespace.ResourceVersion = currentNamespace.ResourceVersion
				initializationWriterAssertUnchanged(t, storage, wantAgent, wantNamespace)
				initializationWriterAssertNoHelm(t, hc)
			})
		}
	}
}

func TestInitializationWriterProgressedAcknowledgementRejectsUnownedNamespace(t *testing.T) {
	for _, ownership := range []string{"unowned", "different-uid", "additional-owner"} {
		for _, deleting := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/deleting=%t", ownership, deleting), func(t *testing.T) {
				agent := initializationWriterAgent(deleting)
				initializationWriterAcknowledge(agent)
				agent.Status.Phase = api.PhaseReady
				agent.Finalizers = append(agent.Finalizers, "example.com/legacy-lifecycle")
				namespace := initializationWriterNamespace(agent)
				initializationWriterChangeOwnership(namespace, ownership)
				secret := initializationWriterSecret(namespace, "foreign-content")
				storage := initializationWriterStorage(agent, namespace, secret)
				beforeAgent := initializationWriterRead(t, storage, agent)
				beforeNamespace := initializationWriterRead(t, storage, namespace)
				beforeSecret := initializationWriterRead(t, storage, secret)
				hc := &fakeHelmClient{}
				r := initializationWriterReconciler(interceptor.NewClient(storage, initializationWriterRejectMutations(t)), hc)
				result, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
				if err == nil || result != (ctrl.Result{}) {
					t.Fatalf("unowned namespace must reject lifecycle restoration: %+v %v", result, err)
				}
				initializationWriterAssertUnchanged(t, storage, beforeAgent, beforeNamespace, beforeSecret)
				initializationWriterAssertNoHelm(t, hc)
			})
		}
	}
}

func TestInitializationWriterLateCredentialsRequireUncachedAbsence(t *testing.T) {
	for _, progressed := range []bool{false, true} {
		for _, reader := range []string{"missing", "uncached"} {
			t.Run(fmt.Sprintf("progressed=%t/reader=%s", progressed, reader), func(t *testing.T) {
				ctx := context.Background()
				agent := initializationWriterAgent(true)
				initializationWriterAcknowledge(agent)
				if progressed {
					agent.Status.Phase = api.PhaseProvisioning
				}
				namespace := initializationWriterNamespace(agent)
				namespace.DeletionTimestamp = agent.DeletionTimestamp.DeepCopy()
				secret := initializationWriterSecret(namespace, "gateway-token")
				secret.Finalizers = []string{"example.com/credential-cleanup"}
				storage := initializationWriterStorage(agent, namespace, secret)
				beforeAgent := initializationWriterRead(t, storage, agent)
				beforeNamespace := initializationWriterRead(t, storage, namespace)
				cached := interceptor.NewClient(storage, interceptor.Funcs{
					Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
						if _, ok := object.(*corev1.Secret); ok {
							return apierrors.NewNotFound(corev1.Resource("secrets"), key.Name)
						}
						return c.Get(ctx, key, object, options...)
					},
					Patch: func(context.Context, client.WithWatch, client.Object, client.Patch, ...client.PatchOption) error {
						t.Fatal("cached absence or successful DELETE incorrectly released a lifetime")
						return nil
					},
				})
				r := initializationWriterReconciler(cached, &fakeHelmClient{})
				r.APIReader = nil
				if reader == "uncached" {
					r.APIReader = storage
				}
				for range 2 {
					result, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
					if reader == "missing" {
						if err == nil {
							t.Fatal("cleanup silently fell back to cached reader")
						}
					} else if err != nil || result.RequeueAfter <= 0 {
						t.Fatalf("late Secret finalizer must hold both lifetimes: %+v %v", result, err)
					}
					initializationWriterAssertUnchanged(t, storage, beforeAgent, beforeNamespace)
				}
				current := initializationWriterRead(t, storage, secret).(*corev1.Secret)
				if current.DeletionTimestamp.IsZero() != (reader == "missing") {
					t.Fatal("uncached late credential was not deleted, or missing reader allowed mutation")
				}
			})
		}
	}
}

func initializationWriterAgent(deleting bool) *api.Agent {
	agent := &api.Agent{
		ObjectMeta: metav1.ObjectMeta{Name: "initialization-writer", UID: "agent-initialization-writer", Generation: 1},
		Spec:       api.AgentSpec{Agent: api.HarnessSpec{Type: api.AgentTypeHermes}, User: api.UserSpec{Alias: "example"}},
	}
	agent.ResourceVersion = "100"
	agent.CreationTimestamp = metav1.NewTime(time.Date(2000, time.January, 1, 0, 0, 0, 0, time.UTC))
	agent.Annotations = map[string]string{
		api.AnnotationInitializationPending: "true",
		"example.com/retained":              "agent-metadata",
	}
	agent.Finalizers = []string{api.Finalizer, api.FinalizerInitializationWriter}
	if deleting {
		when := metav1.NewTime(time.Date(2000, time.January, 2, 0, 0, 0, 0, time.UTC))
		agent.DeletionTimestamp = &when
	}
	return agent
}

func initializationWriterAcknowledge(agent *api.Agent) {
	agent.Finalizers = slices.DeleteFunc(agent.Finalizers, func(f string) bool { return f == api.FinalizerInitializationWriter })
	agent.Annotations[api.AnnotationInitializationWritesDrained] = "true"
}

func initializationWriterNamespace(agent *api.Agent) *corev1.Namespace {
	return &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
		Name: "cetirun-" + agent.Name, UID: "initialization-runtime-uid", ResourceVersion: "200",
		OwnerReferences: []metav1.OwnerReference{registryauth.Owner(agent)},
		Finalizers:      []string{api.FinalizerInitializationWriter, initializationWriterOtherPin},
		Annotations:     map[string]string{"example.com/retained": "namespace-metadata"},
		Labels:          map[string]string{"example.com/retained": "namespace-label"},
	}}
}

func initializationWriterSecret(namespace *corev1.Namespace, name string) *corev1.Secret {
	return &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Namespace: namespace.Name, Name: name, UID: types.UID(name + "-uid")},
		Data:       map[string][]byte{"fixture": []byte("retained-test-value")},
	}
}

func initializationWriterStorage(objects ...client.Object) client.WithWatch {
	return fake.NewClientBuilder().WithScheme(testScheme()).WithStatusSubresource(&api.Agent{}).WithObjects(objects...).Build()
}

func initializationWriterReconciler(c client.Client, hc *fakeHelmClient) *controller.AgentReconciler {
	return &controller.AgentReconciler{
		Client: c, APIReader: c, Scheme: c.Scheme(), HelmClient: hc,
		EventRecorder: record.NewFakeRecorder(100),
	}
}

func initializationWriterRead(t *testing.T, c client.Reader, obj client.Object) client.Object {
	t.Helper()
	current := reflect.New(reflect.TypeOf(obj).Elem()).Interface().(client.Object)
	if err := c.Get(context.Background(), client.ObjectKeyFromObject(obj), current); err != nil {
		t.Fatalf("read %T %s: %v", obj, client.ObjectKeyFromObject(obj), err)
	}
	return current
}

func initializationWriterAssertUnchanged(t *testing.T, c client.Reader, objects ...client.Object) {
	t.Helper()
	for _, want := range objects {
		got := initializationWriterRead(t, c, want)
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("%T %s changed:\ngot:  %#v\nwant: %#v", want, client.ObjectKeyFromObject(want), got, want)
		}
	}
}

func initializationWriterAssertNoHelm(t *testing.T, hc *fakeHelmClient) {
	t.Helper()
	if hc.prepareCalls != 0 || hc.installCalled || hc.installCalls != 0 || hc.uninstallCalls != 0 {
		t.Fatalf("initialization reached Helm: prepare=%d install=%d installed=%t uninstall=%d",
			hc.prepareCalls, hc.installCalls, hc.installCalled, hc.uninstallCalls)
	}
}

func initializationWriterAssertWaitsAcrossRestarts(t *testing.T, agent *api.Agent, namespace *corev1.Namespace) {
	t.Helper()
	objects := []client.Object{agent}
	if namespace != nil {
		objects = append(objects, namespace, initializationWriterSecret(namespace, "existing-writer-content"))
	}
	storage := initializationWriterStorage(objects...)
	before := make([]client.Object, 0, len(objects)+1)
	for _, obj := range objects {
		before = append(before, initializationWriterRead(t, storage, obj))
	}
	guarded := interceptor.NewClient(storage, initializationWriterRejectMutations(t))
	for restart := range 3 {
		// Reconstruct all reconciler state while retaining only persisted objects.
		hc := &fakeHelmClient{}
		r := initializationWriterReconciler(guarded, hc)
		result, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
		if err != nil || result.Requeue || result.RequeueAfter <= 0 {
			t.Fatalf("restart %d did not wait for writer acknowledgement: %+v %v", restart, result, err)
		}
		initializationWriterAssertUnchanged(t, storage, before...)
		initializationWriterAssertNoHelm(t, hc)
		if namespace == nil {
			if err := storage.Get(context.Background(), client.ObjectKey{Name: "cetirun-" + agent.Name}, &corev1.Namespace{}); !apierrors.IsNotFound(err) {
				t.Fatalf("waiting initialized a namespace: %v", err)
			}
		} else if restart == 0 {
			// A paused writer can finish another write after a reconcile or restart.
			late := initializationWriterSecret(namespace, "late-writer-content")
			if err := storage.Create(context.Background(), late); err != nil {
				t.Fatal(err)
			}
			before = append(before, initializationWriterRead(t, storage, late))
		}
	}
}

func initializationWriterRejectMutations(t *testing.T) interceptor.Funcs {
	t.Helper()
	reject := func(operation string, obj client.Object) error {
		t.Helper()
		t.Errorf("unexpected %s of %T %s", operation, obj, client.ObjectKeyFromObject(obj))
		return fmt.Errorf("unexpected initialization mutation: %s", operation)
	}
	return interceptor.Funcs{
		Create: func(_ context.Context, _ client.WithWatch, obj client.Object, _ ...client.CreateOption) error {
			return reject("create", obj)
		},
		Update: func(_ context.Context, _ client.WithWatch, obj client.Object, _ ...client.UpdateOption) error {
			return reject("update", obj)
		},
		Patch: func(_ context.Context, _ client.WithWatch, obj client.Object, _ client.Patch, _ ...client.PatchOption) error {
			return reject("patch", obj)
		},
		Delete: func(_ context.Context, _ client.WithWatch, obj client.Object, _ ...client.DeleteOption) error {
			return reject("delete", obj)
		},
		DeleteAllOf: func(_ context.Context, _ client.WithWatch, obj client.Object, _ ...client.DeleteAllOfOption) error {
			return reject("delete-all", obj)
		},
		SubResourceUpdate: func(_ context.Context, _ client.Client, name string, obj client.Object, _ ...client.SubResourceUpdateOption) error {
			return reject("update-"+name, obj)
		},
		SubResourcePatch: func(_ context.Context, _ client.Client, name string, obj client.Object, _ client.Patch, _ ...client.SubResourcePatchOption) error {
			return reject("patch-"+name, obj)
		},
	}
}

func initializationWriterAssertOptimisticPatch(t *testing.T, obj client.Object, patch client.Patch, resourceVersion string) {
	t.Helper()
	data, err := patch.Data(obj)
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
	if patch.Type() != types.MergePatchType || obj.GetUID() == "" || document.Metadata.UID != obj.GetUID() ||
		resourceVersion == "" || document.Metadata.ResourceVersion != resourceVersion {
		t.Fatalf("patch lacks the exact UID/resource version %s/%s: type=%s data=%s", obj.GetUID(), resourceVersion, patch.Type(), data)
	}
}

func initializationWriterAssertDeletePreconditions(t *testing.T, namespace *corev1.Namespace, opts []client.DeleteOption) {
	t.Helper()
	preconditions := (&client.DeleteOptions{}).ApplyOptions(opts).Preconditions
	if preconditions == nil || preconditions.UID == nil || *preconditions.UID != namespace.UID ||
		preconditions.ResourceVersion == nil || *preconditions.ResourceVersion != namespace.ResourceVersion ||
		namespace.UID == "" || namespace.ResourceVersion == "" {
		t.Fatalf("deletion must pin the latest namespace UID/RV %s/%s: %+v", namespace.UID, namespace.ResourceVersion, preconditions)
	}
}

func initializationWriterChangeOwnership(namespace *corev1.Namespace, ownership string) {
	switch ownership {
	case "unowned":
		namespace.OwnerReferences = nil
	case "different-uid":
		namespace.OwnerReferences[0].UID = "other-agent-uid"
	case "different-name":
		namespace.OwnerReferences[0].Name = "another-agent"
	case "different-kind":
		namespace.OwnerReferences[0].Kind = "Team"
	case "different-api-version":
		namespace.OwnerReferences[0].APIVersion = "example.com/v1"
	case "additional-owner":
		other := namespace.OwnerReferences[0]
		other.UID = "other-agent-uid"
		other.Name = "another-agent"
		other.Controller = nil
		namespace.OwnerReferences = append(namespace.OwnerReferences, other)
	}
}

func initializationWriterRaceNamespace(t *testing.T, c client.Client, current *corev1.Namespace, race string) *corev1.Namespace {
	t.Helper()
	ctx := context.Background()
	if race == "metadata-conflict" {
		current.Annotations["example.com/concurrent"] = "preserve-concurrent-write"
		if err := c.Update(ctx, current); err != nil {
			t.Fatal(err)
		}
	} else {
		// Simulate a different actor completing deletion and recreating the name.
		replacement := current.DeepCopy()
		current.Finalizers = nil
		if err := c.Update(ctx, current); err != nil {
			t.Fatal(err)
		}
		if err := c.Delete(ctx, current); err != nil {
			t.Fatal(err)
		}
		replacement.UID = "replacement-namespace-uid"
		replacement.ResourceVersion = ""
		replacement.Finalizers = []string{api.FinalizerInitializationWriter, initializationWriterOtherPin}
		replacement.OwnerReferences[0].UID = "replacement-agent-uid"
		if err := c.Create(ctx, replacement); err != nil {
			t.Fatal(err)
		}
	}
	return initializationWriterRead(t, c, current).(*corev1.Namespace)
}
