// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller_test

import (
	"context"
	"reflect"
	"slices"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

func TestInitializationOrphanCleanupUsesNamespaceUID(t *testing.T) {
	for _, scenario := range []string{"orphan", "replacement", "foreign-owner", "active-writer", "missing-receipt"} {
		t.Run(scenario, func(t *testing.T) {
			ctx := context.Background()
			agent := initializationWriterAgent(true)
			namespace := initializationWriterNamespace(agent)
			namespace.OwnerReferences = nil
			secret := initializationWriterSecret(namespace, "preserved")
			if scenario != "active-writer" {
				initializationWriterAcknowledge(agent)
			}
			if scenario != "missing-receipt" {
				agent.Annotations[api.AnnotationInitializationNamespaceUID] = string(namespace.UID)
			}
			switch scenario {
			case "replacement":
				namespace.UID = "replacement-uid"
			case "foreign-owner":
				namespace.OwnerReferences = []metav1.OwnerReference{{APIVersion: api.GroupVersion.String(), Kind: "Agent", Name: "other", UID: "other-agent"}}
			}
			storage := initializationWriterStorage(agent, namespace, secret)
			hc := &fakeHelmClient{}
			r := initializationWriterReconciler(storage, hc)
			beforeNamespace := initializationWriterRead(t, storage, namespace).(*corev1.Namespace)
			beforeSecret := initializationWriterRead(t, storage, secret)
			_, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
			if err != nil {
				t.Fatal(err)
			}
			current := initializationWriterRead(t, storage, namespace).(*corev1.Namespace)
			want := beforeNamespace.DeepCopy()
			if scenario == "orphan" {
				want.Finalizers = slices.DeleteFunc(want.Finalizers, func(f string) bool { return f == api.FinalizerInitializationWriter })
				want.ResourceVersion = current.ResourceVersion
			}
			if !reflect.DeepEqual(current, want) {
				t.Fatal("orphan cleanup changed more than its verified writer pin")
			}
			initializationWriterAssertUnchanged(t, storage, beforeSecret)
			agentErr := storage.Get(ctx, client.ObjectKeyFromObject(agent), &api.Agent{})
			if scenario == "active-writer" {
				if agentErr != nil || !slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) {
					t.Fatalf("active writer did not keep both barriers: %v", agentErr)
				}
			} else if !apierrors.IsNotFound(agentErr) {
				t.Fatalf("completed orphan cleanup did not finalize the Agent: %v", agentErr)
			}
			initializationWriterAssertNoHelm(t, hc)
		})
	}
}

func TestInitializationTerminatingOrphanDrainsBeforeUnpin(t *testing.T) {
	ctx := context.Background()
	agent := initializationWriterAgent(true)
	initializationWriterAcknowledge(agent)
	namespace := initializationWriterNamespace(agent)
	namespace.OwnerReferences = nil
	namespace.DeletionTimestamp = agent.DeletionTimestamp.DeepCopy()
	agent.Annotations[api.AnnotationInitializationNamespaceUID] = string(namespace.UID)
	secret := initializationWriterSecret(namespace, "gateway-token")
	storage := initializationWriterStorage(agent, namespace, secret)
	r := initializationWriterReconciler(storage, &fakeHelmClient{})
	request := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
	result, err := r.Reconcile(ctx, request)
	if err != nil || result.RequeueAfter == 0 {
		t.Fatalf("late orphan credential cleanup must wait: %+v %v", result, err)
	}
	current := initializationWriterRead(t, storage, namespace).(*corev1.Namespace)
	if !slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) {
		t.Fatal("terminating orphan was unpinned before late credential absence was observed")
	}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(secret), &corev1.Secret{}); !apierrors.IsNotFound(err) {
		t.Fatalf("late initialization credential was not removed: %v", err)
	}
	if _, err := r.Reconcile(ctx, request); err != nil {
		t.Fatal(err)
	}
	current = initializationWriterRead(t, storage, namespace).(*corev1.Namespace)
	if slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) ||
		!slices.Contains(current.Finalizers, initializationWriterOtherPin) {
		t.Fatal("orphan cleanup did not release only the initialization pin")
	}
}
