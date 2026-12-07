// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"fmt"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	"github.com/Azure/CetiRun/app/internal/instanceinitialization"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
)

// A retained initialization namespace is not this Agent's execution lifetime.
// Prove that distinction before any name-scoped cleanup (including registry
// copies and Broker RBAC). External allocations can precede namespace creation,
// so absence of workload history does not bypass UID-scoped cleanup.
func (r *AgentReconciler) deleteRetainedNamespaceReplacement(ctx context.Context, agent *api.Agent) (bool, ctrl.Result, error) {
	if agent.Spec.Agent.Type != api.AgentTypeHermes && agent.Spec.Agent.Type != api.AgentTypeOpenClaw {
		return false, ctrl.Result{}, nil
	}
	namespace := &corev1.Namespace{}
	if err := r.customReader().Get(ctx, client.ObjectKey{Name: instanceNamespace(agent.Name)}, namespace); err != nil {
		if apierrors.IsNotFound(err) {
			return false, ctrl.Result{}, nil
		}
		return true, ctrl.Result{}, fmt.Errorf("read namespace before replacement cleanup: %w", err)
	}
	if _, retained := namespace.Annotations[instanceinitialization.RetainedOwnerAnnotation]; !retained {
		return false, ctrl.Result{}, nil
	}
	if err := r.validateRetainedNamespaceReplacement(ctx, agent, namespace); err != nil {
		return true, ctrl.Result{}, err
	}
	namespaceUID, namespaceVersion := namespace.UID, namespace.ResourceVersion
	if !controllerutil.ContainsFinalizer(agent, api.Finalizer) && !controllerutil.ContainsFinalizer(agent, api.SandboxHoldFinalizer) {
		return true, ctrl.Result{}, nil
	}
	if _, err := r.connectionsMCPBrokerStorageEnabled(); err != nil {
		return true, ctrl.Result{}, err
	}
	if err := r.cleanupRegistryCredentialCopies(ctx, agent, []string{r.registryNamespace()}, "", true); err != nil {
		return true, ctrl.Result{}, err
	}
	// With no recorded namespace, the Broker only cleans this UID's central
	// records. Never create its namespace Role/RoleBinding on the old lifetime.
	if agentIdentityRequested(agent) || agent.Status.AgentIdentity != nil {
		if err := r.deleteAgentIdentity(ctx, agent); err != nil {
			return true, ctrl.Result{}, err
		}
	} else if r.ConnectionsMCPBrokerNamespace != "" || r.AgentIdentityBrokerURL != "" {
		if err := r.deleteAgentAuthorization(ctx, string(agent.UID)); err != nil {
			return true, ctrl.Result{}, err
		}
	}
	if r.AIGateway.configured() {
		if err := r.revokeAIGatewayKeyWithoutNamespace(ctx, agent); err != nil {
			return true, ctrl.Result{}, err
		}
	} else if agent.Status.AIGateway != nil {
		return true, ctrl.Result{}, fmt.Errorf("replacement Gateway cleanup requires its configured Gateway")
	}
	// Recheck uncached identity, revision and lifetime evidence after external
	// cleanup. A pre-bootstrap hold is also ours, but cannot be released until
	// every UID-scoped obligation has completed.
	if err := r.APIReader.Get(ctx, client.ObjectKeyFromObject(namespace), namespace); err != nil {
		return true, ctrl.Result{}, err
	}
	if namespace.UID != namespaceUID || namespace.ResourceVersion != namespaceVersion {
		return true, ctrl.Result{}, fmt.Errorf("retained namespace changed during replacement cleanup")
	}
	if err := r.validateRetainedNamespaceReplacement(ctx, agent, namespace); err != nil {
		return true, ctrl.Result{}, err
	}
	before := agent.DeepCopy()
	before.UID = ""
	controllerutil.RemoveFinalizer(agent, api.Finalizer)
	controllerutil.RemoveFinalizer(agent, api.SandboxHoldFinalizer)
	if err := r.Patch(ctx, agent, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
		return true, ctrl.Result{}, fmt.Errorf("complete replacement cleanup: %w", err)
	}
	return true, ctrl.Result{}, nil
}

func (r *AgentReconciler) validateRetainedNamespaceReplacement(ctx context.Context, agent *api.Agent, namespace *corev1.Namespace) error {
	fail := func() error {
		return fmt.Errorf("%w: replacement has unconfirmed execution ownership", instanceinitialization.ErrNamespaceRetained)
	}
	owner := namespace.Annotations[instanceinitialization.RetainedOwnerAnnotation]
	if r.APIReader == nil || r.OperatorNamespace == "" ||
		!canonicalUUID.MatchString(string(agent.UID)) || !canonicalUUID.MatchString(owner) || owner == string(agent.UID) ||
		agent.DeletionTimestamp.IsZero() || agent.ResourceVersion == "" || namespace.UID == "" ||
		!namespace.DeletionTimestamp.IsZero() || len(namespace.OwnerReferences) != 0 ||
		namespace.Annotations[customAgentUID] == string(agent.UID) ||
		controllerutil.ContainsFinalizer(namespace, api.FinalizerInitializationWriter) ||
		namespace.Name == r.OperatorNamespace || namespace.Name == r.registryNamespace() || namespace.Name == registryauth.DefaultNamespace {
		return fail()
	}
	current, err := r.readAgentForStatusPatch(ctx, agent)
	if err != nil {
		return err
	}
	// Cleanup helpers may change their local status. Only the persisted,
	// uncached revision can prove the absence of an execution lifetime.
	agent = current
	// Policy-denied suspension can acknowledge a generation before bootstrap.
	// Recognize that acknowledgement without treating it as proof of execution;
	// all independent runtime history and receipt checks still apply below.
	if agent.Status.Namespace != "" || agent.Status.HelmReleaseName != "" || agent.Status.AccessURL != "" ||
		agent.Status.ObservedGeneration != 0 && !replacementSuspensionAcknowledged(agent) ||
		agent.Status.ObservedOperatorHash != "" || agent.Status.LastReconcileTime != nil ||
		agent.Status.HelmMaintenance != nil || agent.Status.Sandbox != nil || agent.Status.RegistryCredentials != nil ||
		agent.Status.PlannedMigration != nil || agent.Status.ObservedRestartRequestID != "" ||
		agent.Status.Phase == api.PhaseReady ||
		agent.Spec.PlannedMigration != nil {
		return fail()
	}
	for _, condition := range []string{api.ConditionReady, api.ConditionPodReady, api.ConditionSandboxReady,
		api.ConditionIngressReady, api.ConditionHelmDeployed, builtInPrerequisitesReady} {
		if isConditionTrue(agent.Status.Conditions, condition) {
			return fail()
		}
	}
	for _, finalizer := range []string{api.FinalizerInitializationWriter, api.SandboxPreparationFinalizer,
		api.SandboxBootstrapFinalizer, customOwnershipFinalizer} {
		if controllerutil.ContainsFinalizer(agent, finalizer) {
			return fail()
		}
	}
	for _, annotation := range []string{api.AnnotationInitializationPending, api.AnnotationInitializationNamespaceUID, api.AnnotationInitializationWritesDrained,
		sandboxBootstrapAnnotation} {
		if _, present := agent.Annotations[annotation]; present {
			return fail()
		}
	}
	if gateway := agent.Status.AIGateway; gateway != nil {
		if gateway.KeySecretName != "" || gateway.Copilot != nil ||
			(gateway.KeyAlias != "" && gateway.KeyAlias != aiGatewayKeyAlias(agent)) {
			return fail()
		}
	}
	// Receipts are persisted before their Agent finalizers. A missing finalizer
	// or empty status alone therefore cannot establish a never-started lifetime.
	for _, key := range []client.ObjectKey{
		r.sandboxBootstrapKey(agent), r.sandboxPreparationKey(agent), r.ownershipKey(agent),
		{Namespace: r.sandboxGrantJournal().Namespace, Name: sandboxpolicy.GrantJournalName(agent.UID)},
	} {
		if err := r.APIReader.Get(ctx, key, &corev1.ConfigMap{}); !apierrors.IsNotFound(err) {
			if err != nil {
				return fmt.Errorf("read replacement execution receipt: %w", err)
			}
			return fail()
		}
	}
	if r.SandboxNativeCoordination != nil {
		store := *r.SandboxNativeCoordination
		if store.Namespace != r.OperatorNamespace {
			return fail()
		}
		store.APIReader = r.APIReader
		if _, found, err := store.ReadNative(ctx, agent.UID); err != nil {
			return fmt.Errorf("read replacement execution reservation: %w", err)
		} else if found {
			return fail()
		}
	}
	return nil
}

// This only identifies what observedGeneration acknowledges. Absence of an
// execution lifetime must still be established by the surrounding cleanup proof.
func replacementSuspensionAcknowledged(agent *api.Agent) bool {
	generation := agent.Status.ObservedGeneration
	if generation <= 0 || generation > agent.Generation {
		return false
	}
	reason := "Suspended"
	switch agent.Status.Phase {
	case api.PhaseSuspended:
	case api.PhasePending:
		reason = "SuspensionPending"
	default:
		return false
	}
	for _, kind := range []string{api.ConditionReady, api.ConditionPodReady, api.ConditionSandboxReady, api.ConditionIngressReady} {
		condition := meta.FindStatusCondition(agent.Status.Conditions, kind)
		if condition == nil || condition.Status != metav1.ConditionFalse || condition.Reason != reason ||
			condition.ObservedGeneration != generation {
			return false
		}
	}
	return true
}
