// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"fmt"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/log"
)

func (r *AgentReconciler) reconcileInstanceInitialization(ctx context.Context, instance *api.Agent) (ctrl.Result, error) {
	if initializationHasProgress(instance) {
		// A previous Operator may have started provisioning during a rolling
		// upgrade. Restore its full lifecycle rather than using bootstrap-only cleanup.
		log.FromContext(ctx).Info("Restoring reconciliation after initialization already progressed", "name", instance.Name)
		before := instance.DeepCopy()
		delete(instance.Annotations, api.AnnotationInitializationPending)
		if err := r.Patch(ctx, instance, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			return ctrl.Result{}, fmt.Errorf("restore initialized Agent lifecycle: %w", err)
		}
		return ctrl.Result{Requeue: true}, nil
	}
	if instance.DeletionTimestamp.IsZero() {
		log.FromContext(ctx).V(1).Info("Waiting for instance initialization", "name", instance.Name)
		return ctrl.Result{RequeueAfter: 30 * time.Second}, nil
	}
	if !controllerutil.ContainsFinalizer(instance, api.Finalizer) {
		return ctrl.Result{}, nil
	}

	// Provisioning has not started. Only the namespace bound to this Agent UID
	// can contain resources from initialization; never run legacy adoption cleanup.
	namespace := &corev1.Namespace{}
	err := r.customReader().Get(ctx, client.ObjectKey{Name: instanceNamespace(instance.Name)}, namespace)
	if err != nil && !apierrors.IsNotFound(err) {
		return ctrl.Result{}, fmt.Errorf("read initializing namespace: %w", err)
	}
	if err == nil && connectionsMCPBrokerOwned(namespace, instance) {
		if namespace.DeletionTimestamp.IsZero() {
			if err := r.Delete(ctx, namespace, client.Preconditions{UID: &namespace.UID, ResourceVersion: &namespace.ResourceVersion}); client.IgnoreNotFound(err) != nil {
				return ctrl.Result{}, fmt.Errorf("delete initializing namespace: %w", err)
			}
		}
		return ctrl.Result{RequeueAfter: 5 * time.Second}, nil
	}

	before := instance.DeepCopy()
	controllerutil.RemoveFinalizer(instance, api.Finalizer)
	if err := r.Patch(ctx, instance, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
		return ctrl.Result{}, fmt.Errorf("complete initialization cleanup: %w", err)
	}
	return ctrl.Result{}, nil
}

func initializationHasProgress(instance *api.Agent) bool {
	if !equality.Semantic.DeepEqual(instance.Status, api.AgentStatus{}) {
		return true
	}
	for _, finalizer := range instance.Finalizers {
		switch finalizer {
		case api.Finalizer, metav1.FinalizerDeleteDependents, metav1.FinalizerOrphanDependents:
		default:
			return true
		}
	}
	return false
}
