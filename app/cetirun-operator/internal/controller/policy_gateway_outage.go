// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"errors"
	"net"
	"net/http"
	"slices"
	"strconv"
	"syscall"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/aigateway"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxcoordination"
	w "github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

const (
	sandboxGatewayInputsAnnotation = "sandbox.cetirun.microsoft.com/gateway-inputs"
	gatewayVerificationUnavailable = "VerificationUnavailable"
)

// Owner setup can create a team, user or membership without changing the
// existing key. An unconfirmed key write or its readback never qualifies.
type gatewayReadError struct {
	err           error
	keyRead       bool
	listedGroups  map[string]bool // a successful listing before a pricing lookup failed
	desiredModels []string        // the current grant computed before owner setup failed
}

func (e *gatewayReadError) Error() string { return e.err.Error() }
func (e *gatewayReadError) Unwrap() error { return e.err }

// The execution digests deliberately exclude Team routers and key rate limits.
// Bind the verified key and these inputs to the protected workload expectation
// without making a Gateway-only edit restart the workload.
func (r *AgentReconciler) sandboxGatewayInputs(agent *api.Agent, team *api.Team) (string, error) {
	return policyHash([]any{
		team.Generation, agent.Status.Policy.EffectivePolicyRef, agent.Status.Policy.Enforcement,
		agent.Status.AIGateway.KeyID, agent.Status.AIGateway.AccessGroups, r.AIGateway, r.DefaultModel,
		agent.Annotations[api.AnnotationOwnerTenantID], agent.Annotations[api.AnnotationOwnerObjectID],
		agent.Annotations[api.AnnotationCopilotModels], agent.Annotations[api.AnnotationCopilotSignInGeneration],
	})
}

func temporaryGatewayOutage(err error) bool {
	var response *aigateway.APIError
	if errors.As(err, &response) {
		switch response.StatusCode {
		case http.StatusInternalServerError, http.StatusBadGateway, http.StatusServiceUnavailable, http.StatusGatewayTimeout:
			return true
		}
		return false
	}
	var network net.Error
	return errors.As(err, &network) && network.Timeout() ||
		errors.Is(err, syscall.ECONNREFUSED) || errors.Is(err, syscall.ECONNRESET)
}

func (r *AgentReconciler) gatewayReadOutage(agent *api.Agent, cause error) *gatewayReadError {
	var read *gatewayReadError
	if !errors.As(cause, &read) || !temporaryGatewayOutage(read.err) ||
		r.SandboxPreparation == nil || !r.SandboxPreparation.NativeExecution ||
		!agent.Spec.SharedModelsEnabled() || agent.Spec.Suspended || !agent.DeletionTimestamp.IsZero() ||
		agent.Status.ObservedGeneration != agent.Generation || !meta.IsStatusConditionTrue(agent.Status.Conditions, api.ConditionHelmDeployed) ||
		slices.Contains(agent.Finalizers, sandbox.HoldFinalizer) || !slices.Contains(agent.Finalizers, sandbox.BootstrapFinalizer) {
		return nil
	}
	return read
}

// A wait ends this pass. It never supplies a catalog, authorizes a grant,
// releases a hold or applies a workload. Only a successful key verification
// restores AIGatewayReady and ends the recorded outage.
func (r *AgentReconciler) retryGatewayOutage(ctx context.Context, agent *api.Agent, read *gatewayReadError) (time.Duration, error) {
	// A failed grant calculation can already have changed in-memory status.
	current, err := r.readAgentForStatusPatch(ctx, agent)
	if err != nil {
		return 0, err
	}
	status := current.Status
	ready := meta.FindStatusCondition(status.Conditions, api.ConditionReady)
	if ready == nil || !(status.Phase == api.PhaseReady && ready.Status == metav1.ConditionTrue ||
		status.Phase == api.PhaseProvisioning && ready.Status == metav1.ConditionFalse && ready.Reason == "PodNotReady") {
		return 0, nil
	}
	if status.ObservedGeneration != current.Generation ||
		!meta.IsStatusConditionTrue(status.Conditions, api.ConditionPolicyResolved) || !sandboxGatewayProjectionReady(current) ||
		status.AIGateway.ObservedGeneration != current.Generation || status.AIGateway.Reason != "" ||
		status.AIGateway.LastVerifiedTime == nil || !credentialPolicyVerified(current, status.Policy.Enforcement.Credential.DesiredRevision) {
		return 0, nil
	}
	gateway := meta.FindStatusCondition(status.Conditions, api.ConditionAIGatewayReady)
	if gateway == nil {
		return 0, nil
	}
	now := time.Now()
	since := now
	if gateway.Status == metav1.ConditionUnknown && gateway.Reason == gatewayVerificationUnavailable {
		since = gateway.LastTransitionTime.Time
	} else if gateway.Status != metav1.ConditionTrue {
		return 0, nil
	}
	// A Ready Agent may first notice the outage at its ten-minute check.
	// Bound both the wait and the age of the last confirmed key across restarts.
	verified := status.AIGateway.LastVerifiedTime.Time
	deadline := since.Add(aiGatewayRolloutHoldLimit)
	if limit := verified.Add(aiGatewayVerificationInterval + aiGatewayRolloutHoldLimit); limit.Before(deadline) {
		deadline = limit
	}
	if verified.After(now) || since.After(now) || !now.Before(deadline) || !r.gatewayWorkloadCurrent(ctx, current) {
		return 0, nil
	}
	// Partial success can still show a removed model or an administrator block.
	if read.listedGroups != nil {
		for _, group := range managedModelGroups(status.AIGateway.AccessGroups) {
			if !read.listedGroups[group] {
				return 0, nil
			}
		}
	}
	if read.desiredModels != nil && !slices.Equal(read.desiredModels, aiGatewayKeyModels(status.AIGateway.AccessGroups)) {
		return 0, nil
	}
	if !read.keyRead && !r.gatewayKeyUnchangedOrUnavailable(ctx, current) {
		return 0, nil
	}
	remaining := time.Until(deadline)
	if remaining <= 0 {
		return 0, nil
	}
	meta.SetStatusCondition(&current.Status.Conditions, metav1.Condition{
		Type: api.ConditionAIGatewayReady, Status: metav1.ConditionUnknown, Reason: gatewayVerificationUnavailable,
		ObservedGeneration: current.Generation, LastTransitionTime: metav1.NewTime(since),
		Message: "The AI Gateway is unavailable. Retaining the existing workload while retrying verification.",
	})
	if err := r.updateStatus(ctx, current); err != nil {
		return 0, err
	}
	*agent = *current
	return min(aiGatewayRolloutRecheck, remaining), nil
}

func (r *AgentReconciler) gatewayKeyUnchangedOrUnavailable(ctx context.Context, agent *api.Agent) bool {
	secret, err := r.aiGatewayKeySecret(ctx, agent)
	if err != nil || secret == nil {
		return false
	}
	token := aigateway.Token(string(secret.Data[aiGatewayKeySecretField]))
	status := agent.Status.AIGateway
	if token[:aiGatewayKeyIDLength] != status.KeyID {
		return false
	}
	gateway, err := r.aiGatewayClient(ctx)
	if err != nil {
		return false
	}
	key, err := gateway.GetKey(ctx, token)
	if err != nil {
		return temporaryGatewayOutage(err)
	}
	user, err := aiGatewayUserID(agent)
	return err == nil && key != nil && !key.Blocked && key.Alias == aiGatewayKeyAlias(agent) &&
		key.UserID == user && key.TeamID == aiGatewayTeamID(agent.Spec.Team) &&
		slices.Equal(sortedCopy(key.Models), aiGatewayKeyModels(status.AccessGroups)) &&
		key.MaxBudget != nil && strconv.FormatFloat(*key.MaxBudget, 'f', -1, 64) == status.BudgetUSD &&
		key.BudgetDuration == status.BudgetDuration
}

func (r *AgentReconciler) gatewayWorkloadCurrent(ctx context.Context, agent *api.Agent) bool {
	state, expected, err := r.readReconciledSandboxExpectation(ctx, agent)
	if err != nil || state.Annotations[sandboxApplyStateAnnotation] != sandboxApplySubmitted ||
		!slices.ContainsFunc(expected.Workloads, func(workload w.RenderedWorkload) bool {
			return workload.Kind == "StatefulSet" && workload.Replicas == 1
		}) {
		return false
	}
	team := &api.Team{}
	if err := r.APIReader.Get(ctx, client.ObjectKey{Name: agent.Spec.Team}, team); err != nil ||
		team.UID != expected.Binding.TeamUID || r.verifyTeamAcceptance(ctx, team) != nil {
		return false
	}
	inputs, err := r.sandboxGatewayInputs(agent, team)
	if err != nil || inputs != state.Annotations[sandboxGatewayInputsAnnotation] {
		return false
	}
	policy := &api.AgentPolicy{}
	ref := agent.Status.Policy.EffectivePolicyRef
	if err := r.APIReader.Get(ctx, client.ObjectKey{Name: team.Spec.AgentPolicyRef}, policy); err != nil ||
		policy.Name != ref.Name || policy.UID != ref.UID || policy.Generation != ref.Generation ||
		policy.UID != expected.Binding.AgentPolicyUID || r.verifyPolicyAcceptance(ctx, policy) != nil {
		return false
	}
	revision, err := r.desiredSandboxPolicyRevision(ctx, agent, team)
	enforcement := agent.Status.Policy.Enforcement
	if err != nil || revision != expected.Revision || revision != enforcement.Sandbox.DesiredRevision {
		return false
	}
	// A submitted workload can still be waiting for its first Pod. Once Ready,
	// it must also retain the applied Sandbox and credential evidence.
	if agent.Status.Phase == api.PhaseReady && !policyEnforcementVerified(agent, &policyResolution{
		team: team, policy: policy, sandboxRevision: revision,
		gatewayRevision: enforcement.Gateway.DesiredRevision, credentialRevision: enforcement.Credential.DesiredRevision,
	}) {
		return false
	}
	if r.SandboxNativeCoordination != nil {
		intent, err := sandboxcoordination.ReconciledIntentFor(expected)
		if err != nil || r.SandboxNativeCoordination.AuthorizeNativeStart(ctx, intent) != nil {
			return false
		}
	}
	sources := &w.Expectation{Sources: expected.Sources, SourceDigests: expected.SourceDigests}
	if err := r.verifyNativeSandboxSources(ctx, sources, agent); err != nil {
		return false
	}
	applied, err := r.reconciledSandboxMatches(ctx, agent, expected)
	return err == nil && applied
}
