// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller_test

import (
	"context"
	"reflect"
	"slices"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/controller"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestInitializingDeletionIgnoresGarbageCollectionFinalizers(t *testing.T) {
	for _, finalizer := range []string{metav1.FinalizerDeleteDependents, metav1.FinalizerOrphanDependents} {
		t.Run(finalizer, func(t *testing.T) {
			ctx := context.Background()
			agent := newCR("example", api.PhasePending, nil, 1, 0, "")
			agent.Status = api.AgentStatus{}
			agent.Annotations = map[string]string{api.AnnotationInitializationPending: "true", api.AnnotationInitializationWritesDrained: "true"}
			agent.Finalizers = append(agent.Finalizers, finalizer)
			now := metav1.Now()
			agent.DeletionTimestamp = &now
			namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-example", UID: "unrelated-namespace"}}
			secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: namespace.Name, Name: "unrelated"},
				Data: map[string][]byte{"value": []byte("dummy-original")}}
			deletes := 0
			storage := fake.NewClientBuilder().WithScheme(testScheme()).WithObjects(agent, namespace, secret).
				WithInterceptorFuncs(interceptor.Funcs{Delete: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
					deletes++
					return c.Delete(ctx, obj, opts...)
				}}).Build()
			hc := &fakeHelmClient{}
			r := &controller.AgentReconciler{Client: storage, APIReader: storage, HelmClient: hc}
			request := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
			if _, err := r.Reconcile(ctx, request); err != nil {
				t.Fatal(err)
			}
			current := &api.Agent{}
			if err := storage.Get(ctx, request.NamespacedName, current); err != nil {
				t.Fatal(err)
			}
			if current.Annotations[api.AnnotationInitializationPending] != "true" ||
				slices.Contains(current.Finalizers, api.Finalizer) != (finalizer == metav1.FinalizerOrphanDependents) ||
				!slices.Contains(current.Finalizers, finalizer) {
				t.Fatal("garbage collection must not restore ordinary provisioning or cleanup")
			}
			currentNamespace := &corev1.Namespace{}
			if err := storage.Get(ctx, client.ObjectKeyFromObject(namespace), currentNamespace); err != nil ||
				currentNamespace.UID != namespace.UID || len(currentNamespace.OwnerReferences) != 0 {
				t.Fatalf("unrelated namespace changed: %v", err)
			}
			currentSecret := &corev1.Secret{}
			if err := storage.Get(ctx, client.ObjectKeyFromObject(secret), currentSecret); err != nil ||
				!reflect.DeepEqual(currentSecret.Data, secret.Data) {
				t.Fatalf("unrelated namespace contents changed: %v", err)
			}
			if deletes != 0 || hc.uninstallCalls != 0 || hc.installCalled {
				t.Fatal("garbage collection triggered ordinary runtime cleanup")
			}
		})
	}
}
