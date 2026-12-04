// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller_test

import (
	"context"
	"fmt"
	"reflect"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/controller"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestReconcileWaitsForInstanceInitialization(t *testing.T) {
	ctx := context.Background()
	agent := newCR("example", api.PhasePending, nil, 1, 0, "")
	agent.Status = api.AgentStatus{}
	agent.Annotations = map[string]string{api.AnnotationInitializationPending: "true"}
	scheme := testScheme()
	storage := fake.NewClientBuilder().WithScheme(scheme).WithStatusSubresource(&api.Agent{}).WithObjects(agent).Build()
	hc := &fakeHelmClient{useHarness: true}
	r := &controller.AgentReconciler{
		Client: storage, APIReader: storage, Scheme: scheme, HelmClient: hc, DefaultModel: "test-model",
		EventRecorder: record.NewFakeRecorder(100), DomainSuffix: "example.com", IstioRevision: "test",
	}
	controller.ConfigureTestGateway(t, r)
	request := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
	result, err := r.Reconcile(ctx, request)
	if err != nil || result.RequeueAfter == 0 || hc.installCalled || hc.prepareCalls != 0 {
		t.Fatalf("initialization should wait without preparing a workload: %+v %v", result, err)
	}
	namespace := &corev1.Namespace{}
	if err := storage.Get(ctx, client.ObjectKey{Name: "cetirun-example"}, namespace); !apierrors.IsNotFound(err) {
		t.Fatalf("Operator created a namespace before initialization completed: %v", err)
	}
	secret := &corev1.Secret{}
	if err := storage.Get(ctx, client.ObjectKey{Namespace: "cetirun-example", Name: "gateway-token"}, secret); !apierrors.IsNotFound(err) {
		t.Fatalf("Operator generated credentials before initialization completed: %v", err)
	}
	if err := storage.Get(ctx, request.NamespacedName, agent); err != nil {
		t.Fatal(err)
	}
	delete(agent.Annotations, api.AnnotationInitializationPending)
	agent.Annotations[api.AnnotationInitializationWritesDrained] = "true"
	if err := storage.Update(ctx, agent); err != nil {
		t.Fatal(err)
	}
	for range 5 {
		if _, err := r.Reconcile(ctx, request); err != nil {
			t.Fatal(err)
		}
		if hc.installCalled {
			break
		}
	}
	if !hc.installCalled {
		current := &api.Agent{}
		if err := storage.Get(ctx, request.NamespacedName, current); err != nil {
			t.Fatal(err)
		}
		t.Fatalf("clearing initialization did not resume provisioning: status=%+v prepareCalls=%d", current.Status, hc.prepareCalls)
	}
}

func TestDeletingInitializingInstanceOnlyCleansOwnedNamespace(t *testing.T) {
	for _, ownership := range []string{"absent", "owned", "unowned", "different-uid", "different-kind"} {
		t.Run(ownership, func(t *testing.T) {
			ctx := context.Background()
			agent := newCR("example", api.PhasePending, nil, 1, 0, "")
			agent.Status = api.AgentStatus{}
			now := metav1.Now()
			agent.DeletionTimestamp = &now
			agent.Annotations = map[string]string{api.AnnotationInitializationPending: "true", api.AnnotationInitializationWritesDrained: "true"}
			namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
				Name: "cetirun-example", UID: "namespace-uid", OwnerReferences: []metav1.OwnerReference{registryauth.Owner(agent)},
			}}
			switch ownership {
			case "unowned":
				namespace.OwnerReferences = nil
			case "different-uid":
				namespace.OwnerReferences[0].UID = "other-agent-uid"
			case "different-kind":
				namespace.OwnerReferences[0].Kind = "Other"
			}
			objects := []client.Object{agent}
			if ownership != "absent" {
				objects = append(objects, namespace)
			}
			deletes := 0
			storage := fake.NewClientBuilder().WithScheme(testScheme()).WithObjects(objects...).
				WithInterceptorFuncs(interceptor.Funcs{
					Delete: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
						deletes++
						options := &client.DeleteOptions{}
						options.ApplyOptions(opts)
						if options.Preconditions == nil || options.Preconditions.UID == nil ||
							*options.Preconditions.UID != namespace.UID || options.Preconditions.ResourceVersion == nil {
							t.Fatal("initialization cleanup must pin namespace UID and resource version")
						}
						return c.Delete(ctx, obj, opts...)
					},
				}).Build()
			hc := &fakeHelmClient{}
			r := &controller.AgentReconciler{Client: storage, APIReader: storage, HelmClient: hc}
			request := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
			result, err := r.Reconcile(ctx, request)
			if err != nil {
				t.Fatal(err)
			}
			if ownership == "owned" {
				if result.RequeueAfter == 0 || deletes != 1 {
					t.Fatalf("owned namespace cleanup must wait before removing the finalizer: %+v deletes=%d", result, deletes)
				}
				if _, err := r.Reconcile(ctx, request); err != nil {
					t.Fatal(err)
				}
			} else if deletes != 0 {
				t.Fatal("cleanup deleted a namespace not owned by the initializing Agent")
			}
			if err := storage.Get(ctx, request.NamespacedName, &api.Agent{}); !apierrors.IsNotFound(err) {
				t.Fatalf("initializing Agent did not finish deletion: %v", err)
			}
			if ownership != "absent" && ownership != "owned" {
				current := &corev1.Namespace{}
				if err := storage.Get(ctx, client.ObjectKeyFromObject(namespace), current); err != nil ||
					current.UID != namespace.UID || !reflect.DeepEqual(current.OwnerReferences, namespace.OwnerReferences) {
					t.Fatalf("cleanup changed another namespace: %v", err)
				}
			}
			if hc.installCalled || hc.uninstallCalls != 0 || hc.prepareCalls != 0 {
				t.Fatal("initialization cleanup must not touch Helm releases")
			}
		})
	}
}

func TestInitializingInstanceCleanupRetainsFinalizerOnFailure(t *testing.T) {
	ctx := context.Background()
	agent := newCR("example", api.PhasePending, nil, 1, 0, "")
	agent.Status = api.AgentStatus{}
	now := metav1.Now()
	agent.DeletionTimestamp = &now
	agent.Annotations = map[string]string{api.AnnotationInitializationPending: "true", api.AnnotationInitializationWritesDrained: "true"}
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
		Name: "cetirun-example", UID: "namespace-uid", OwnerReferences: []metav1.OwnerReference{registryauth.Owner(agent)},
	}}
	storage := fake.NewClientBuilder().WithScheme(testScheme()).WithObjects(agent, namespace).
		WithInterceptorFuncs(interceptor.Funcs{
			Delete: func(context.Context, client.WithWatch, client.Object, ...client.DeleteOption) error {
				return fmt.Errorf("synthetic cleanup failure")
			},
		}).Build()
	r := &controller.AgentReconciler{Client: storage, APIReader: storage}
	if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}); err == nil {
		t.Fatal("cleanup failure was hidden")
	}

	current := &api.Agent{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(agent), current); err != nil || len(current.Finalizers) == 0 {
		t.Fatalf("failed cleanup must retain the Agent finalizer: %v", err)
	}
}

func TestInitializingInstanceRestoresProgressedLifecycle(t *testing.T) {
	for _, deleting := range []bool{false, true} {
		t.Run(fmt.Sprintf("deleting=%v", deleting), func(t *testing.T) {
			ctx := context.Background()
			agent := newCR("example", api.PhaseProvisioning, nil, 1, 0, "")
			agent.Annotations = map[string]string{api.AnnotationInitializationPending: "true", api.AnnotationInitializationWritesDrained: "true"}
			agent.Finalizers = append(agent.Finalizers, "example.com/bootstrap")
			if deleting {
				now := metav1.Now()
				agent.DeletionTimestamp = &now
			}
			storage := fake.NewClientBuilder().WithScheme(testScheme()).WithObjects(agent).Build()
			r := &controller.AgentReconciler{Client: storage, APIReader: storage}
			result, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
			if err != nil || !result.Requeue {
				t.Fatalf("progressed initialization must requeue ordinary lifecycle: %+v %v", result, err)
			}
			current := &api.Agent{}
			if err := storage.Get(ctx, client.ObjectKeyFromObject(agent), current); err != nil {
				t.Fatal(err)
			}
			if _, pending := current.Annotations[api.AnnotationInitializationPending]; pending ||
				!reflect.DeepEqual(current.Finalizers, agent.Finalizers) {
				t.Fatal("lifecycle recovery must clear only the marker and preserve all cleanup finalizers")
			}
		})
	}
}
