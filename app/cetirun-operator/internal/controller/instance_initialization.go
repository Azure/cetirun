// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"fmt"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/internal/instanceinitialization"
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
	if controllerutil.ContainsFinalizer(instance, api.FinalizerInitializationWriter) ||
		instance.Annotations[api.AnnotationInitializationWritesDrained] != "true" {
		log.FromContext(ctx).V(1).Info("Waiting for originating initialization writer acknowledgement", "name", instance.Name)
		return ctrl.Result{RequeueAfter: 30 * time.Second}, nil
	}
	if !instance.DeletionTimestamp.IsZero() && controllerutil.ContainsFinalizer(instance, metav1.FinalizerOrphanDependents) {
		log.FromContext(ctx).V(1).Info("Waiting for garbage collection to detach orphaned resources", "name", instance.Name)
		return ctrl.Result{RequeueAfter: 5 * time.Second}, nil
	}
	progressed := initializationHasProgress(instance)
	if !progressed && instance.DeletionTimestamp.IsZero() {
		log.FromContext(ctx).V(1).Info("Waiting for deletion of failed initialization", "name", instance.Name)
		return ctrl.Result{RequeueAfter: 30 * time.Second}, nil
	}
	// Cache absence cannot prove late writes were removed before namespace name reuse.
	if r.APIReader == nil {
		return ctrl.Result{}, fmt.Errorf("initialization cleanup requires an uncached APIReader")
	}
	namespace := &corev1.Namespace{}
	err := r.APIReader.Get(ctx, client.ObjectKey{Name: instanceNamespace(instance.Name)}, namespace)
	if err != nil && !apierrors.IsNotFound(err) {
		return ctrl.Result{}, fmt.Errorf("read initializing namespace: %w", err)
	}
	recordedUID := instance.Annotations[api.AnnotationInitializationNamespaceUID]
	bound := err == nil && recordedUID != "" && string(namespace.UID) == recordedUID
	owned := err == nil && connectionsMCPBrokerOwned(namespace, instance) && (recordedUID == "" || bound)
	orphaned := bound && len(namespace.OwnerReferences) == 0 && !instance.DeletionTimestamp.IsZero()
	if progressed && err == nil && !owned && !orphaned {
		return ctrl.Result{}, fmt.Errorf("cannot restore initialization with an unowned namespace")
	}
	retain := orphaned && namespace.DeletionTimestamp.IsZero()
	if (owned || orphaned) && (controllerutil.ContainsFinalizer(namespace, api.FinalizerInitializationWriter) ||
		retain && namespace.Annotations[instanceinitialization.RetainedOwnerAnnotation] != string(instance.UID)) {
		if !namespace.DeletionTimestamp.IsZero() {
			wait, err := r.removeLateInitializationCredentials(ctx, namespace)
			if err != nil {
				return ctrl.Result{}, err
			}
			if wait {
				return ctrl.Result{RequeueAfter: 5 * time.Second}, nil
			}
		}
		before := namespace.DeepCopy()
		before.UID = ""
		if retain {
			metav1.SetMetaDataAnnotation(&namespace.ObjectMeta, instanceinitialization.RetainedOwnerAnnotation, string(instance.UID))
		}
		controllerutil.RemoveFinalizer(namespace, api.FinalizerInitializationWriter)
		if err := r.Patch(ctx, namespace, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			return ctrl.Result{}, fmt.Errorf("release initialization namespace pin: %w", err)
		}
	}
	if progressed && !orphaned {
		// A previous Operator may have started provisioning during a rolling
		// upgrade. Restore its full lifecycle rather than using bootstrap-only cleanup.
		log.FromContext(ctx).Info("Restoring reconciliation after initialization already progressed", "name", instance.Name)
		before := instance.DeepCopy()
		before.UID = ""
		delete(instance.Annotations, api.AnnotationInitializationPending)
		if err := r.Patch(ctx, instance, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			return ctrl.Result{}, fmt.Errorf("restore initialized Agent lifecycle: %w", err)
		}
		return ctrl.Result{Requeue: true}, nil
	}
	if !controllerutil.ContainsFinalizer(instance, api.Finalizer) {
		return ctrl.Result{}, nil
	}

	// An orphaned namespace is retained, not adopted or deleted. The durable
	// namespace UID permits only releasing the originating writer's pin.
	if owned {
		if namespace.DeletionTimestamp.IsZero() {
			if err := r.Delete(ctx, namespace, client.Preconditions{UID: &namespace.UID, ResourceVersion: &namespace.ResourceVersion}); client.IgnoreNotFound(err) != nil {
				return ctrl.Result{}, fmt.Errorf("delete initializing namespace: %w", err)
			}
		}
		return ctrl.Result{RequeueAfter: 5 * time.Second}, nil
	}

	before := instance.DeepCopy()
	before.UID = ""
	controllerutil.RemoveFinalizer(instance, api.Finalizer)
	if err := r.Patch(ctx, instance, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
		return ctrl.Result{}, fmt.Errorf("complete initialization cleanup: %w", err)
	}
	return ctrl.Result{}, nil
}

func (r *AgentReconciler) removeLateInitializationCredentials(ctx context.Context, namespace *corev1.Namespace) (bool, error) {
	found := false
	// Namespace GC may already have cleared spec.finalizers after an empty
	// scan while these admitted CREATEs were pending. A metadata unpin would
	// then delete the namespace immediately, stranding credentials under its name.
	for _, credential := range instanceinitialization.Credentials("", "") {
		secret := &corev1.Secret{}
		err := r.APIReader.Get(ctx, client.ObjectKey{Namespace: namespace.Name, Name: credential.Name}, secret)
		if apierrors.IsNotFound(err) {
			continue
		}
		if err != nil {
			return false, fmt.Errorf("read late initialization credential: %w", err)
		}
		found = true
		if err := r.Delete(ctx, secret, client.Preconditions{UID: &secret.UID, ResourceVersion: &secret.ResourceVersion}); client.IgnoreNotFound(err) != nil {
			return false, fmt.Errorf("delete late initialization credential: %w", err)
		}
	}
	// Even a successful DELETE may leave a finalizer: observe absence on a
	// later uncached pass, without assuming deletion has finished.
	return found, nil
}

func initializationHasProgress(instance *api.Agent) bool {
	if !equality.Semantic.DeepEqual(instance.Status, api.AgentStatus{}) {
		return true
	}
	for _, finalizer := range instance.Finalizers {
		switch finalizer {
		case api.SandboxPreparationFinalizer, api.SandboxBootstrapFinalizer, api.SandboxHoldFinalizer,
			customOwnershipFinalizer:
			return true
		}
	}
	return false
}
