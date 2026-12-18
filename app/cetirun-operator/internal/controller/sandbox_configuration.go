// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"errors"
	"fmt"
	"math/rand/v2"
	"reflect"
	"slices"
	"time"

	corev1 "k8s.io/api/core/v1"
	nodev1 "k8s.io/api/node/v1"
	storagev1 "k8s.io/api/storage/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxplatform"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
)

type SandboxRuntimePrerequisite = sandboxplatform.RuntimePrerequisite

type SandboxStoragePrerequisite = sandboxplatform.StoragePrerequisite

type SandboxConfigurationSnapshot = sandboxplatform.Snapshot

type SandboxConfigurationSource = sandboxplatform.Source

type SandboxConfigurationSourceFunc func(context.Context) (SandboxConfigurationSnapshot, error)

func (f SandboxConfigurationSourceFunc) Snapshot(ctx context.Context) (SandboxConfigurationSnapshot, error) {
	return f(ctx)
}

type SandboxReconciler struct {
	client.Client
	NativeExecution bool
	APIReader       client.Reader
	Source          SandboxConfigurationSource
	PoolInspector   SandboxPoolInspector
	Now             func() time.Time
	MaxSnapshotAge  time.Duration
	// PlatformRegistration is the ConfigMap of the platform registration that
	// Source reads. A change of this ConfigMap queues every Sandbox. The zero
	// value adds no watch.
	PlatformRegistration types.NamespacedName
}

// PoolStatusReconciler periodically evaluates registered named Sandbox pools
// and publishes ConfigMap/cetirun-sandbox-pool-status for the Portal.
type PoolStatusReconciler struct {
	client.Client
	APIReader            client.Reader
	PoolInspector        SandboxPoolInspector
	PlatformRegistration types.NamespacedName
	Now                  func() time.Time
	RefreshInterval      time.Duration
}

type AgentPolicyReconciler struct {
	client.Client
	NativeExecution bool
	APIReader       client.Reader
	Source          SandboxConfigurationSource
	Now             func() time.Time
	MaxSnapshotAge  time.Duration
	// PlatformRegistration is the ConfigMap of the platform registration that
	// Source reads. A change of this ConfigMap queues every AgentPolicy. The
	// zero value adds no watch.
	PlatformRegistration types.NamespacedName
}

// TeamReconciler records whether the Team's policy and Sandbox bindings are
// structurally complete.
type TeamReconciler struct {
	client.Client
	NativeExecution bool
	APIReader       client.Reader
	Source          SandboxConfigurationSource
	Now             func() time.Time
	MaxSnapshotAge  time.Duration
}

const (
	teamCompatibilityValidity    = 30 * time.Second
	teamCompatibilityRenewalLead = 5 * time.Second
	teamCompatibilityInterval    = 15 * time.Second
)

// configurationUnavailableRequeue is the retry interval of an AgentPolicy or a
// Sandbox whose platform prerequisites are unavailable, for example while the
// platform registration cannot be read or used.
const configurationUnavailableRequeue = 30 * time.Second

func (r *SandboxReconciler) SetupWithManager(mgr ctrl.Manager) error {
	if r.Client == nil {
		r.Client = mgr.GetClient()
	}
	if r.APIReader == nil {
		r.APIReader = mgr.GetAPIReader()
	}
	managed := ctrl.NewControllerManagedBy(mgr).For(&api.Sandbox{})
	if r.PlatformRegistration.Name != "" {
		managed = managed.Watches(&corev1.ConfigMap{}, handler.EnqueueRequestsFromMapFunc(r.enqueueForPlatformRegistration))
	}
	return managed.Complete(r)
}

func (r *PoolStatusReconciler) SetupWithManager(mgr ctrl.Manager) error {
	if r.PlatformRegistration.Name == "" || r.PoolInspector == nil {
		return nil
	}
	if r.Client == nil {
		r.Client = mgr.GetClient()
	}
	if r.APIReader == nil {
		r.APIReader = mgr.GetAPIReader()
	}
	return ctrl.NewControllerManagedBy(mgr).
		Named("sandbox-pool-status").
		Watches(&corev1.ConfigMap{}, handler.EnqueueRequestsFromMapFunc(func(_ context.Context, object client.Object) []reconcile.Request {
			if isPlatformRegistration(r.PlatformRegistration, object) {
				return []reconcile.Request{{NamespacedName: r.PlatformRegistration}}
			}
			return nil
		})).
		Complete(r)
}

func (r *PoolStatusReconciler) Reconcile(ctx context.Context, _ ctrl.Request) (ctrl.Result, error) {
	interval := r.RefreshInterval
	if interval <= 0 {
		interval = configurationUnavailableRequeue
	}
	reader := configurationReader(r.APIReader, r.Client)
	if err := sandboxplatform.SyncPoolStatusConfigMap(
		ctx, r.Client, reader, r.PoolInspector, r.PlatformRegistration.Namespace, r.PlatformRegistration.Name, r.Now,
	); err != nil {
		log.FromContext(ctx).V(1).Info("Pool status refresh failed; retrying", "reason", err.Error())
		return ctrl.Result{RequeueAfter: interval}, nil
	}
	return ctrl.Result{RequeueAfter: interval}, nil
}

func (r *AgentPolicyReconciler) SetupWithManager(mgr ctrl.Manager) error {
	if r.Client == nil {
		r.Client = mgr.GetClient()
	}
	if r.APIReader == nil {
		r.APIReader = mgr.GetAPIReader()
	}
	managed := ctrl.NewControllerManagedBy(mgr).For(&api.AgentPolicy{})
	if r.PlatformRegistration.Name != "" {
		managed = managed.Watches(&corev1.ConfigMap{}, handler.EnqueueRequestsFromMapFunc(r.enqueueForPlatformRegistration))
	}
	return managed.Complete(r)
}

// isPlatformRegistration reports whether object is the platform registration
// ConfigMap. The zero registration matches no object.
func isPlatformRegistration(registration types.NamespacedName, object client.Object) bool {
	return registration.Name != "" && client.ObjectKeyFromObject(object) == registration
}

// enqueueForPlatformRegistration queues every Sandbox when the platform
// registration changes, so that a corrected registration is assessed at once
// and not only at the next periodic retry.
func (r *SandboxReconciler) enqueueForPlatformRegistration(ctx context.Context, object client.Object) []reconcile.Request {
	if !isPlatformRegistration(r.PlatformRegistration, object) {
		return nil
	}
	boxes := &api.SandboxList{}
	if err := r.List(ctx, boxes); err != nil {
		log.FromContext(ctx).Error(err, "Cannot queue the Sandboxes for a changed platform registration")
		return nil
	}
	requests := make([]reconcile.Request, 0, len(boxes.Items))
	for i := range boxes.Items {
		requests = append(requests, reconcile.Request{NamespacedName: types.NamespacedName{Name: boxes.Items[i].Name}})
	}
	return requests
}

// enqueueForPlatformRegistration queues every AgentPolicy when the platform
// registration changes, so that a corrected registration is assessed at once
// and not only at the next periodic retry.
func (r *AgentPolicyReconciler) enqueueForPlatformRegistration(ctx context.Context, object client.Object) []reconcile.Request {
	if !isPlatformRegistration(r.PlatformRegistration, object) {
		return nil
	}
	policies := &api.AgentPolicyList{}
	if err := r.List(ctx, policies); err != nil {
		log.FromContext(ctx).Error(err, "Cannot queue the AgentPolicies for a changed platform registration")
		return nil
	}
	requests := make([]reconcile.Request, 0, len(policies.Items))
	for i := range policies.Items {
		requests = append(requests, reconcile.Request{NamespacedName: types.NamespacedName{Name: policies.Items[i].Name}})
	}
	return requests
}

func (r *TeamReconciler) SetupWithManager(mgr ctrl.Manager) error {
	if r.Client == nil {
		r.Client = mgr.GetClient()
	}
	if r.APIReader == nil {
		r.APIReader = mgr.GetAPIReader()
	}
	return ctrl.NewControllerManagedBy(mgr).
		For(&api.Team{}, builder.WithPredicates(ConfigurationChangePredicate())).
		Watches(&api.AgentPolicy{}, handler.EnqueueRequestsFromMapFunc(r.enqueueTeamsForAgentPolicy), builder.WithPredicates(ConfigurationChangePredicate())).
		Watches(&api.Sandbox{}, handler.EnqueueRequestsFromMapFunc(r.enqueueTeamsForSandbox), builder.WithPredicates(ConfigurationChangePredicate())).
		Complete(r)
}

// ConfigurationChangePredicate prevents status writes from immediately
// requeueing configuration reconcilers. Creates and deletes remain observable;
// updates are meaningful only when the persisted configuration identity,
// generation, or deletion state changes.
func ConfigurationChangePredicate() predicate.Predicate {
	return predicate.Funcs{
		CreateFunc: func(event.CreateEvent) bool { return true },
		DeleteFunc: func(event.DeleteEvent) bool { return true },
		UpdateFunc: func(update event.UpdateEvent) bool {
			if update.ObjectOld == nil || update.ObjectNew == nil {
				return true
			}
			return update.ObjectOld.GetGeneration() != update.ObjectNew.GetGeneration() ||
				update.ObjectOld.GetUID() != update.ObjectNew.GetUID() ||
				!reflect.DeepEqual(update.ObjectOld.GetDeletionTimestamp(), update.ObjectNew.GetDeletionTimestamp())
		},
		GenericFunc: func(event.GenericEvent) bool { return false },
	}
}

func (r *TeamReconciler) enqueueTeams(ctx context.Context, matches func(*api.Team) bool) []reconcile.Request {
	teams := &api.TeamList{}
	if err := r.List(ctx, teams); err != nil {
		return nil
	}
	requests := make([]reconcile.Request, 0, len(teams.Items))
	for i := range teams.Items {
		if matches(&teams.Items[i]) {
			requests = append(requests, reconcile.Request{NamespacedName: types.NamespacedName{Name: teams.Items[i].Name}})
		}
	}
	return requests
}

func (r *TeamReconciler) enqueueTeamsForAgentPolicy(ctx context.Context, object client.Object) []reconcile.Request {
	return r.enqueueTeams(ctx, func(team *api.Team) bool {
		return team.Spec.AgentPolicyRef == object.GetName()
	})
}

func (r *TeamReconciler) enqueueTeamsForSandbox(ctx context.Context, object client.Object) []reconcile.Request {
	return r.enqueueTeams(ctx, func(team *api.Team) bool {
		return slices.Contains(team.Spec.SandboxRefs, object.GetName())
	})
}

type invalidTeamConfigurationError struct{ err error }

func (e *invalidTeamConfigurationError) Error() string { return e.err.Error() }
func (e *invalidTeamConfigurationError) Unwrap() error { return e.err }

func invalidTeamConfiguration(format string, args ...any) error {
	return &invalidTeamConfigurationError{err: fmt.Errorf(format, args...)}
}

func isInvalidTeamConfiguration(err error) bool {
	var invalid *invalidTeamConfigurationError
	return errors.As(err, &invalid)
}

func (r *TeamReconciler) Reconcile(ctx context.Context, request ctrl.Request) (ctrl.Result, error) {
	team := &api.Team{}
	if err := r.Get(ctx, request.NamespacedName, team); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	before := team.DeepCopy()
	now := configurationNow(r.Now)
	var observeErr error
	condition := configurationCondition(metav1.ConditionTrue, "Valid", "Team Policy and Sandbox bindings are valid.")
	if team.DeletionTimestamp != nil {
		condition = configurationCondition(metav1.ConditionFalse, "Terminating", "Team configuration is terminating.")
	} else if err := r.validate(ctx, team); err != nil {
		if isInvalidTeamConfiguration(err) {
			condition = configurationCondition(metav1.ConditionFalse, "InvalidConfiguration", err.Error())
		} else {
			condition = configurationCondition(metav1.ConditionUnknown, "DependenciesUnavailable", "Team Policy or Sandbox bindings cannot currently be verified.")
			observeErr = err
		}
	}
	condition.Type, condition.ObservedGeneration, condition.LastTransitionTime = api.ConditionTeamAccepted, team.Generation, metav1.NewTime(now)
	apimeta.SetStatusCondition(&team.Status.Conditions, condition)
	team.Status.ObservedGeneration = team.Generation
	if team.DeletionTimestamp != nil {
		team.Status.Compatibility = nil
	} else {
		compatibility, compatibilityErr := r.assessCompatibility(ctx, team, now)
		now = configurationNow(r.Now)
		if compatibilityErr != nil {
			compatibility = r.unknownCompatibility(team, now, compatibilityErr)
			observeErr = errors.Join(observeErr, compatibilityErr)
		}
		team.Status.Compatibility = retainTeamCompatibility(before.Status.Compatibility, compatibility, now)
	}
	if !reflect.DeepEqual(before.Status, team.Status) {
		if err := r.Status().Patch(ctx, team, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			return ctrl.Result{}, errors.Join(observeErr, err)
		}
	}
	// A status write can itself take long enough to cross the renewal boundary.
	// Queue from a fresh clock read so the next assessment cannot run after an
	// otherwise-current report has expired.
	now = configurationNow(r.Now)
	if observeErr != nil {
		return ctrl.Result{}, observeErr
	}
	if team.Spec.PolicyConfigured() && team.DeletionTimestamp == nil {
		return ctrl.Result{RequeueAfter: teamCompatibilityRequeueAfter(team.Status.Compatibility, now)}, nil
	}
	return ctrl.Result{}, nil
}

// retainTeamCompatibility keeps a current observation when a repeat assessment
// has the same result. Status subresource writes also change resourceVersion,
// so refreshing timestamps on every 15-second check would make an unchanged
// Team configuration appear concurrently edited to Portal clients.
func retainTeamCompatibility(existing, assessed *api.TeamCompatibilityStatus, now time.Time) *api.TeamCompatibilityStatus {
	if existing != nil && assessed != nil && teamCompatibilityCurrent(existing, now) &&
		teamCompatibilityEqual(existing, assessed) {
		return existing.DeepCopy()
	}
	if assessed == nil {
		return nil
	}
	// An assessment may take longer than the previous report's remaining lease.
	// Start every newly published report after all source and input verification
	// completes, so its 30-second validity period describes the published result.
	assessed = assessed.DeepCopy()
	assessed.CheckedAt = metav1.NewTime(now)
	assessed.ValidUntil = metav1.NewTime(now.Add(teamCompatibilityValidity))
	return assessed
}

func teamCompatibilityEqual(left, right *api.TeamCompatibilityStatus) bool {
	if left == nil || right == nil {
		return left == right
	}
	left, right = left.DeepCopy(), right.DeepCopy()
	left.CheckedAt, left.ValidUntil = metav1.Time{}, metav1.Time{}
	right.CheckedAt, right.ValidUntil = metav1.Time{}, metav1.Time{}
	return reflect.DeepEqual(left, right)
}

func teamCompatibilityCurrent(report *api.TeamCompatibilityStatus, now time.Time) bool {
	if report == nil || report.CheckedAt.IsZero() || report.ValidUntil.IsZero() || report.CheckedAt.After(now) ||
		!report.ValidUntil.After(report.CheckedAt.Time) || report.ValidUntil.Sub(report.CheckedAt.Time) > teamCompatibilityValidity {
		return false
	}
	return report.ValidUntil.Sub(now) > teamCompatibilityRenewalLead
}

func teamCompatibilityRequeueAfter(report *api.TeamCompatibilityStatus, now time.Time) time.Duration {
	if report == nil || report.ValidUntil.IsZero() {
		return teamCompatibilityInterval
	}
	untilRenewal := report.ValidUntil.Sub(now) - teamCompatibilityRenewalLead
	if untilRenewal <= 0 {
		return time.Nanosecond
	}
	return min(teamCompatibilityInterval, untilRenewal)
}

// assessCompatibility reports the saved Team configuration only. It never
// releases an execution hold or replaces the Agent controller's authorization
// and enforcement checks.
func (r *TeamReconciler) assessCompatibility(ctx context.Context, team *api.Team, now time.Time) (*api.TeamCompatibilityStatus, error) {
	if !team.Spec.PolicyConfigured() {
		return nil, nil
	}
	reader := configurationReader(r.APIReader, r.Client)
	resources := sandbox.Resources{Sandboxes: map[string]*api.Sandbox{}, AgentPolicies: map[string]*api.AgentPolicy{}}
	if team.Spec.AgentPolicyRef != "" {
		policy := &api.AgentPolicy{}
		if err := reader.Get(ctx, types.NamespacedName{Name: team.Spec.AgentPolicyRef}, policy); err != nil {
			if !apierrors.IsNotFound(err) {
				return nil, fmt.Errorf("read Team AgentPolicy compatibility input: %w", err)
			}
		} else {
			resources.AgentPolicies[policy.Name] = policy
		}
	}
	for _, name := range team.Spec.SandboxRefs {
		box := &api.Sandbox{}
		if err := reader.Get(ctx, types.NamespacedName{Name: name}, box); err != nil {
			if !apierrors.IsNotFound(err) {
				return nil, fmt.Errorf("read Team Sandbox compatibility input: %w", err)
			}
			continue
		}
		resources.Sandboxes[box.Name] = box
	}
	if r.Source == nil {
		return r.unknownCompatibility(team, now, nil), nil
	}
	snapshot, err := r.Source.Snapshot(ctx)
	if err != nil {
		return r.unknownCompatibility(team, now, err), nil
	}
	// Capture the assessment time after Snapshot: a synchronous source may have
	// observed its inventory between the caller's previous clock read and now.
	now = configurationNow(r.Now)
	if err := configurationSnapshotTime(snapshot.ObservedAt, now, r.MaxSnapshotAge); err != nil {
		return r.unknownCompatibility(team, now, err), nil
	}
	report := sandbox.TeamCompatibilityReportRegistry(team, resources, snapshot.Registry(), r.NativeExecution)
	if err := r.assessNativeCompatibility(ctx, &report, resources, snapshot); err != nil {
		if errors.Is(err, sandboxpolicy.ErrUnavailable) {
			return r.unknownCompatibility(team, now, err), nil
		}
		return nil, err
	}
	report.CheckedAt, report.ValidUntil = metav1.NewTime(now), metav1.NewTime(now.Add(teamCompatibilityValidity))
	if err := r.verifyCompatibilityInputs(ctx, team, resources, snapshot, report); err != nil {
		return r.unknownCompatibility(team, now, err), nil
	}
	return &report, nil
}

func (r *TeamReconciler) assessNativeCompatibility(ctx context.Context, report *api.TeamCompatibilityStatus, resources sandbox.Resources, snapshot SandboxConfigurationSnapshot) error {
	policy := resources.AgentPolicies[report.Policy.Name]
	if policy == nil {
		return nil
	}
	reader := configurationReader(r.APIReader, r.Client)
	for index := range report.Sandboxes {
		status := &report.Sandboxes[index]
		box := resources.Sandboxes[status.Sandbox.Name]
		if box == nil || status.State == api.CompatibilityIncompatible {
			continue
		}
		normalized, errs := sandbox.NormalizeSandbox(box.Spec)
		if len(errs) != 0 {
			continue
		}
		lookup, platform, hasPlatform := snapshot.Lookup(normalized.Type, normalized.Pool)
		if !lookup.Found || lookup.TypeMismatch {
			continue
		}
		if !hasPlatform {
			return sandboxpolicy.ErrUnavailable
		}
		registration := lookup.Registration
		if refused := policyRefusal(policy); refused != nil {
			// Agents cannot run with a refused policy, so do not report the
			// binding as compatible (#490). The reason is a fixed code.
			message, _ := api.CompatibilityIssueMessage("sandbox_incompatible")
			issue := api.CompatibilityIssue{Code: "sandbox_incompatible", Field: "spec.agentPolicyRef", Message: message,
				Team: &report.Team, Policy: &report.Policy, Sandbox: &status.Sandbox}
			status.State, status.Reason = api.CompatibilityIncompatible, "PolicyNotAccepted"
			status.Issues = append(status.Issues, issue)
			report.Issues = append(report.Issues, issue)
			report.State, report.Reason = api.CompatibilityIncompatible, "ConfigurationIncompatible"
			report.Message = "The Team Policy is not accepted for the current platform registration (" + refused.Reason + ")."
			continue
		}
		if err := sandboxpolicy.ValidateNativeTeamPolicyBinding(ctx, policy, registration.Capabilities, platform, reader, r.NativeExecution); err != nil {
			if errors.Is(err, sandboxpolicy.ErrUnavailable) {
				return err
			}
			code := "sandbox_incompatible"
			if policy.Spec.KubernetesAccess != nil {
				code = "kubernetes_access_unsupported"
			}
			message, _ := api.CompatibilityIssueMessage(code)
			issue := api.CompatibilityIssue{Code: code, Field: "spec.agentPolicyRef", Message: message,
				Team: &report.Team, Policy: &report.Policy, Sandbox: &status.Sandbox}
			status.State, status.Reason = api.CompatibilityIncompatible, "PlatformControlUnsupported"
			status.Issues = append(status.Issues, issue)
			report.Issues = append(report.Issues, issue)
			report.State, report.Reason, report.Message = api.CompatibilityIncompatible, "ConfigurationIncompatible", "The Team Policy and selected Sandboxes are incompatible."
		}
	}
	return nil
}

// policyRefusal returns the current AgentPolicy refusal for the current
// generation, or nil when the policy is accepted or not yet observed.
func policyRefusal(policy *api.AgentPolicy) *metav1.Condition {
	accepted := apimeta.FindStatusCondition(policy.Status.Conditions, api.ConditionAgentPolicyAccepted)
	if accepted == nil || accepted.Status != metav1.ConditionFalse || accepted.ObservedGeneration != policy.Generation ||
		policy.Status.ObservedGeneration != policy.Generation {
		return nil
	}
	return accepted
}

func (r *TeamReconciler) verifyCompatibilityInputs(ctx context.Context, team *api.Team, resources sandbox.Resources, snapshot SandboxConfigurationSnapshot, report api.TeamCompatibilityStatus) error {
	reader := configurationReader(r.APIReader, r.Client)
	if team.Spec.AgentPolicyRef != "" {
		expected := resources.AgentPolicies[team.Spec.AgentPolicyRef]
		current := &api.AgentPolicy{}
		err := reader.Get(ctx, types.NamespacedName{Name: team.Spec.AgentPolicyRef}, current)
		if (expected == nil && !apierrors.IsNotFound(err)) || (expected != nil && (err != nil || current.UID != expected.UID || current.Generation != expected.Generation || !current.DeletionTimestamp.IsZero())) {
			return fmt.Errorf("Team compatibility AgentPolicy changed during assessment")
		}
	}
	for _, name := range team.Spec.SandboxRefs {
		expected := resources.Sandboxes[name]
		current := &api.Sandbox{}
		err := reader.Get(ctx, types.NamespacedName{Name: name}, current)
		if (expected == nil && !apierrors.IsNotFound(err)) || (expected != nil && (err != nil || current.UID != expected.UID || current.Generation != expected.Generation || !current.DeletionTimestamp.IsZero())) {
			return fmt.Errorf("Team compatibility Sandbox changed during assessment")
		}
	}
	if r.Source == nil {
		return fmt.Errorf("Team compatibility platform inventory is unavailable")
	}
	current, err := r.Source.Snapshot(ctx)
	if err != nil {
		return err
	}
	if err := configurationSnapshotTime(current.ObservedAt, configurationNow(r.Now), r.MaxSnapshotAge); err != nil {
		return err
	}
	snapshot.ObservedAt, current.ObservedAt = time.Time{}, time.Time{}
	if !reflect.DeepEqual(snapshot, current) {
		return fmt.Errorf("Team compatibility platform inventory changed during assessment")
	}
	if policy := resources.AgentPolicies[team.Spec.AgentPolicyRef]; policy != nil && policy.Spec.KubernetesAccess != nil {
		// The initial assessment has already classified static platform controls.
		// Re-read grants only for bindings that were compatible then, so a stable
		// unsupported control remains an actionable Incompatible result rather
		// than being downgraded to Unknown by this race check.
		for _, status := range report.Sandboxes {
			if status.State != api.CompatibilityCompatible {
				continue
			}
			box := resources.Sandboxes[status.Sandbox.Name]
			if box == nil {
				continue
			}
			normalized, errs := sandbox.NormalizeSandbox(box.Spec)
			if len(errs) != 0 {
				continue
			}
			lookup, platform, supported := current.Lookup(normalized.Type, normalized.Pool)
			if !lookup.Found || lookup.TypeMismatch || !supported {
				return sandboxpolicy.ErrUnavailable
			}
			if err := sandboxpolicy.ValidateNativeTeamPolicyBinding(ctx, policy, lookup.Registration.Capabilities, platform, reader, r.NativeExecution); err != nil {
				return err
			}
		}
	}
	return nil
}

// unknownCompatibility reports that compatibility cannot be verified. It adds
// only a fixed explanation of cause, never values from the registration.
func (r *TeamReconciler) unknownCompatibility(team *api.Team, now time.Time, cause error) *api.TeamCompatibilityStatus {
	if !team.Spec.PolicyConfigured() {
		return nil
	}
	report := &api.TeamCompatibilityStatus{
		State: api.CompatibilityUnknown, Reason: "DependenciesUnavailable",
		Message:   configurationErrorMessage("Current platform compatibility cannot be verified", cause, nil),
		Team:      api.CompatibilityReference{Name: team.Name, UID: string(team.UID), Generation: team.Generation},
		Policy:    api.CompatibilityReference{Name: team.Spec.AgentPolicyRef},
		CheckedAt: metav1.NewTime(now), ValidUntil: metav1.NewTime(now.Add(teamCompatibilityValidity)),
	}
	for _, name := range team.Spec.SandboxRefs {
		report.Sandboxes = append(report.Sandboxes, api.SandboxCompatibilityStatus{
			Sandbox: api.CompatibilityReference{Name: name}, State: api.CompatibilityUnknown, Reason: "DependenciesUnavailable",
		})
	}
	return report
}

func (r *TeamReconciler) validate(ctx context.Context, team *api.Team) error {
	if !team.Spec.PolicyConfigured() {
		return nil
	}
	reader := r.APIReader
	if reader == nil {
		reader = r.Client
	}
	if team.Spec.AgentPolicyRef == "" || team.Spec.DefaultSandboxRef == "" || len(team.Spec.SandboxRefs) == 0 || !slices.Contains(team.Spec.SandboxRefs, team.Spec.DefaultSandboxRef) {
		return invalidTeamConfiguration("Team policy and Sandbox bindings are incomplete")
	}
	policy := &api.AgentPolicy{}
	if err := reader.Get(ctx, types.NamespacedName{Name: team.Spec.AgentPolicyRef}, policy); err != nil {
		if apierrors.IsNotFound(err) {
			return invalidTeamConfiguration("AgentPolicy %q does not exist", team.Spec.AgentPolicyRef)
		}
		return fmt.Errorf("AgentPolicy is unavailable: %w", err)
	}
	for _, name := range team.Spec.SandboxRefs {
		box := &api.Sandbox{}
		if err := reader.Get(ctx, types.NamespacedName{Name: name}, box); err != nil {
			if apierrors.IsNotFound(err) {
				return invalidTeamConfiguration("Sandbox %q does not exist", name)
			}
			return fmt.Errorf("Sandbox %q is unavailable: %w", name, err)
		}
	}
	return nil
}

func (r *SandboxReconciler) Reconcile(ctx context.Context, request ctrl.Request) (ctrl.Result, error) {
	object := &api.Sandbox{}
	reader := configurationReader(r.APIReader, r.Client)
	if err := r.Get(ctx, request.NamespacedName, object); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	before := object.DeepCopy()
	condition, observedAt, observeErr := assessSandboxPrerequisitesWithPool(ctx, reader, object, r.Source, r.PoolInspector, r.MaxSnapshotAge, r.Now, r.NativeExecution)
	now := configurationNow(r.Now)
	if observeErr == nil && !observedAt.IsZero() {
		if err := configurationSnapshotTime(observedAt, now, r.MaxSnapshotAge); err != nil {
			condition, observeErr = configurationErrorCondition(err), err
		}
	}
	condition.Type, condition.ObservedGeneration = api.ConditionReady, object.Generation
	condition.LastTransitionTime = metav1.NewTime(now)
	apimeta.SetStatusCondition(&object.Status.Conditions, condition)
	object.Status.ObservedGeneration = object.Generation
	changed := !reflect.DeepEqual(before.Status, object.Status)
	if changed {
		if err := r.Status().Patch(ctx, object, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			return ctrl.Result{}, errors.Join(observeErr, fmt.Errorf("update Sandbox prerequisite status: %w", err))
		}
	}
	if observeErr != nil {
		return configurationUnavailableResult(ctx, "Sandbox", condition, observeErr, changed)
	}
	return ctrl.Result{RequeueAfter: configurationRefresh(r.MaxSnapshotAge, now, observedAt)}, nil
}

func (r *AgentPolicyReconciler) Reconcile(ctx context.Context, request ctrl.Request) (ctrl.Result, error) {
	object := &api.AgentPolicy{}
	reader := configurationReader(r.APIReader, r.Client)
	if err := r.Get(ctx, request.NamespacedName, object); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	before := object.DeepCopy()
	condition, observedAt, observeErr := r.assess(ctx, reader, object)
	now := configurationNow(r.Now)
	if observeErr == nil && !observedAt.IsZero() {
		if err := configurationSnapshotTime(observedAt, now, r.MaxSnapshotAge); err != nil {
			condition, observeErr = configurationErrorCondition(err), err
		}
	}
	condition.Type, condition.ObservedGeneration = api.ConditionAgentPolicyAccepted, object.Generation
	condition.LastTransitionTime = metav1.NewTime(now)
	apimeta.SetStatusCondition(&object.Status.Conditions, condition)
	object.Status.ObservedGeneration = object.Generation
	if condition.Status == metav1.ConditionTrue || policyAcceptedBefore(before) {
		// Keep the acceptance of this generation when a transient or
		// registration-only failure replaces the condition. This also
		// records an acceptance that only the replaced condition shows, for
		// example one from an operator without this field. The history never
		// permits execution, and it is never cleared or lowered.
		object.Status.AcceptedGeneration = object.Generation
	}
	changed := !reflect.DeepEqual(before.Status, object.Status)
	if changed {
		if err := r.Status().Patch(ctx, object, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			return ctrl.Result{}, errors.Join(observeErr, fmt.Errorf("update AgentPolicy configuration status: %w", err))
		}
		emitSandboxPolicyTransition(ctx, before, object)
	}
	if observeErr != nil {
		return configurationUnavailableResult(ctx, "AgentPolicy", condition, observeErr, changed)
	}
	return ctrl.Result{RequeueAfter: configurationRefresh(r.MaxSnapshotAge, now, observedAt)}, nil
}

// configurationUnavailableResult ends a pass whose assessment failed, after the
// status shows the failure. A failure only of unavailable platform
// prerequisites, with the condition Unknown and the reason
// PrerequisitesUnavailable, is not a reconcile error. It retries after
// configurationUnavailableRequeue: the error rate limiter can delay the next
// assessment by about 17 minutes, also after the registration is corrected.
// The pass logs the cause at Info level when it changed the status, and at
// V(1) when it did not. Every other error is returned as it is.
func configurationUnavailableResult(ctx context.Context, kind string, condition metav1.Condition, cause error, statusChanged bool) (ctrl.Result, error) {
	if condition.Status != metav1.ConditionUnknown || condition.Reason != "PrerequisitesUnavailable" {
		return ctrl.Result{}, cause
	}
	logger := log.FromContext(ctx)
	if !statusChanged {
		logger = logger.V(1)
	}
	logger.Info(kind+" waits for platform prerequisites; retrying periodically",
		"reason", cause.Error(), "requeueAfter", configurationUnavailableRequeue)
	return ctrl.Result{RequeueAfter: configurationUnavailableRequeue}, nil
}

func assessSandboxPrerequisites(ctx context.Context, reader client.Reader, object *api.Sandbox,
	source SandboxConfigurationSource, maxAge time.Duration, clock func() time.Time, nativeExecution bool,
) (metav1.Condition, time.Time, error) {
	return assessSandboxPrerequisitesWithPool(ctx, reader, object, source, nil, maxAge, clock, nativeExecution)
}

func assessSandboxPrerequisitesWithPool(ctx context.Context, reader client.Reader, object *api.Sandbox,
	source SandboxConfigurationSource, poolInspector SandboxPoolInspector, maxAge time.Duration, clock func() time.Time, nativeExecution bool,
) (metav1.Condition, time.Time, error) {
	if !object.DeletionTimestamp.IsZero() {
		return configurationCondition(metav1.ConditionFalse, "Terminating", "Sandbox configuration is terminating."), time.Time{}, nil
	}
	spec, errs := sandbox.NormalizeSandbox(object.Spec)
	if len(errs) != 0 {
		return configurationCondition(metav1.ConditionFalse, "InvalidConfiguration", "Sandbox configuration is invalid."), time.Time{}, nil
	}
	snapshot, err := configurationSnapshot(ctx, source, clock, maxAge)
	if err != nil {
		return configurationCondition(metav1.ConditionUnknown, "PrerequisitesUnavailable",
			configurationErrorMessage("Current platform prerequisite state is unavailable", err, nil)), time.Time{}, err
	}
	lookup, platform, hasPlatform := snapshot.Lookup(spec.Type, spec.Pool)
	if !lookup.Found || lookup.TypeMismatch || sandbox.CheckExecutionProfile(lookup.Registration.Capabilities, nativeExecution) != nil ||
		!runtimePrerequisitesSupported(spec, lookup.Registration.Capabilities) {
		return configurationCondition(metav1.ConditionFalse, "UnsupportedControl", "Sandbox runtime and mandatory controls are not supported by the configured execution profile."), snapshot.ObservedAt, nil
	}
	registration := lookup.Registration
	if !registration.Available {
		return configurationCondition(metav1.ConditionFalse, "RuntimeUnavailable", "The registered Sandbox runtime is unavailable."), snapshot.ObservedAt, nil
	}
	if !hasPlatform {
		return configurationCondition(metav1.ConditionUnknown, "PrerequisitesUnavailable", "Trusted network topology and grants are unavailable."), snapshot.ObservedAt, nil
	}
	if err := sandboxpolicy.ValidatePlatform(platform, registration.Capabilities); err != nil {
		return configurationErrorCondition(err), snapshot.ObservedAt, nil
	}
	runtimeName := registration.Capabilities.RuntimeClassName
	expectedRuntime, exists := snapshot.RuntimeClasses[runtimeName]
	if !exists || expectedRuntime.UID == "" || expectedRuntime.Handler == "" {
		return configurationCondition(metav1.ConditionUnknown, "PrerequisitesUnavailable", "RuntimeClass identity approval is unavailable."), snapshot.ObservedAt, nil
	}
	runtimeClass := &nodev1.RuntimeClass{}
	if err := reader.Get(ctx, types.NamespacedName{Name: runtimeName}, runtimeClass); err != nil {
		condition, readErr := prerequisiteReadError(err)
		return condition, snapshot.ObservedAt, readErr
	}
	if runtimeClass.UID != expectedRuntime.UID || runtimeClass.Handler != expectedRuntime.Handler ||
		!runtimeClass.DeletionTimestamp.IsZero() {
		return configurationCondition(metav1.ConditionFalse, "ReferenceChanged", "RuntimeClass no longer matches the approved prerequisite."), snapshot.ObservedAt, nil
	}
	if !lookup.AllowsHomeStorageClass(spec.Storage.Home.StorageClassName) {
		if spec.Pool != "" {
			return configurationCondition(metav1.ConditionFalse, "UnapprovedStorage", "The home StorageClass is not allowed for the selected Sandbox pool."), snapshot.ObservedAt, nil
		}
		return configurationCondition(metav1.ConditionFalse, "UnapprovedStorage", "The home StorageClass is not allowed for the selected Sandbox runtime."), snapshot.ObservedAt, nil
	}
	expectedStorage, exists := snapshot.StorageClasses[spec.Storage.Home.StorageClassName]
	if !exists || expectedStorage.UID == "" || expectedStorage.Provisioner == "" {
		return configurationCondition(metav1.ConditionFalse, "UnapprovedStorage", "The home StorageClass is not approved."), snapshot.ObservedAt, nil
	}
	storageClass := &storagev1.StorageClass{}
	if err := reader.Get(ctx, types.NamespacedName{Name: spec.Storage.Home.StorageClassName}, storageClass); err != nil {
		condition, readErr := prerequisiteReadError(err)
		return condition, snapshot.ObservedAt, readErr
	}
	if storageClass.UID != expectedStorage.UID || storageClass.Provisioner != expectedStorage.Provisioner ||
		!storageClass.DeletionTimestamp.IsZero() {
		return configurationCondition(metav1.ConditionFalse, "ReferenceChanged", "StorageClass no longer matches the approved prerequisite."), snapshot.ObservedAt, nil
	}
	if poolInspector != nil && spec.Pool != "" {
		if poolConfig, hasPool := snapshot.Pools[spec.Pool]; hasPool {
			poolReadiness, inspectErr := poolInspector.InspectPool(ctx, spec.Pool, poolConfig, []string{spec.Storage.Home.StorageClassName})
			if inspectErr != nil {
				return configurationCondition(metav1.ConditionUnknown, "PrerequisitesUnavailable",
					configurationErrorMessage("Current Sandbox pool readiness is unavailable", inspectErr, nil)), snapshot.ObservedAt, inspectErr
			}
			if !poolReadiness.Ready {
				reason := poolReadiness.Reason
				if reason == "" {
					reason = "PoolUnavailable"
				}
				msg := poolReadiness.Message
				if msg == "" {
					msg = "Selected Sandbox pool is not ready."
				}
				return configurationCondition(metav1.ConditionFalse, reason, msg), snapshot.ObservedAt, nil
			}
		}
	}
	message := "Registered runtime, storage and control prerequisites are available; Agent enforcement is checked separately."
	if registration.Capabilities.Profile == sandbox.ProfileNativeSingleStart {
		message = "Native single-start runtime, storage and baseline network prerequisites are available; application and Node readiness are checked separately, without external observation or physical fencing."
	}
	return configurationCondition(metav1.ConditionTrue, "PrerequisitesReady", message), snapshot.ObservedAt, nil
}

func (r *AgentPolicyReconciler) assess(ctx context.Context, reader client.Reader, object *api.AgentPolicy) (metav1.Condition, time.Time, error) {
	if !object.DeletionTimestamp.IsZero() {
		return configurationCondition(metav1.ConditionFalse, "Terminating", "AgentPolicy configuration is terminating."), time.Time{}, nil
	}
	if _, errs := sandbox.NormalizeAgentPolicy(object.Spec); len(errs) != 0 {
		return configurationCondition(metav1.ConditionFalse, "InvalidConfiguration", "AgentPolicy configuration is invalid."), time.Time{}, nil
	}
	snapshot, err := configurationSnapshot(ctx, r.Source, r.Now, r.MaxSnapshotAge)
	if err != nil {
		return configurationCondition(metav1.ConditionUnknown, "PrerequisitesUnavailable",
			configurationErrorMessage("Current platform support inventory is unavailable", err, nil)), time.Time{}, err
	}
	targets := snapshot.Targets()
	var failures []error
	// registrationOnly stays true while every failure comes from compiling the
	// unchanged policy against the current registration. Static policy errors,
	// grant approvals and missing inventory never qualify.
	registrationOnly := len(targets) != 0
	for _, target := range targets {
		if !target.HasPlatform {
			failures = append(failures, fmt.Errorf("registration %s: %w: platform inventory is missing", target.Key, sandboxpolicy.ErrUnavailable))
			continue
		}
		capabilities := target.Registration.Capabilities
		if errs := sandbox.CheckRuntimeCapabilities(target.Type, capabilities); len(errs) != 0 {
			failures = append(failures, fmt.Errorf("registration %s: %w: %v", target.Key, sandboxpolicy.ErrUnsupportedControl, errs.ToAggregate()))
			registrationOnly = false
			continue
		}
		if err := sandbox.CheckExecutionProfile(capabilities, r.NativeExecution); err != nil {
			failures = append(failures, fmt.Errorf("registration %s: %w: %v", target.Key, sandboxpolicy.ErrUnsupportedControl, err))
			registrationOnly = false
			continue
		}
		err := sandboxpolicy.ValidatePolicyConfiguration(object, capabilities, target.Platform)
		if err != nil && (errors.Is(err, sandboxpolicy.ErrUnavailable) ||
			(!errors.Is(err, sandboxpolicy.ErrUnsupportedControl) && !errors.Is(err, sandboxpolicy.ErrConflict))) {
			registrationOnly = false
		}
		if err == nil {
			err = sandboxpolicy.VerifyPolicyGrants(ctx, reader, object, target.Platform.Grants)
			if err != nil {
				registrationOnly = false
			}
		}
		if err == nil {
			return configurationCondition(metav1.ConditionTrue, "PolicyAccepted", "Standalone policy support and requested role approvals match a registered adapter; Sandbox compatibility, home access and per-Agent enforcement are not assessed."), snapshot.ObservedAt, nil
		}
		failures = append(failures, fmt.Errorf("registration %s: %w", target.Key, err))
	}
	if len(failures) == 0 {
		failures = append(failures, sandboxpolicy.ErrUnsupportedControl)
	}
	unsupported := errors.Join(failures...)
	condition := configurationErrorCondition(unsupported)
	if errors.Is(unsupported, sandboxpolicy.ErrUnavailable) {
		return condition, snapshot.ObservedAt, unsupported
	}
	if registrationOnly && policyAcceptedBefore(object) {
		// The same policy generation was accepted before, so only the platform
		// registration changed. Agents keep their keys and wait (see #490).
		condition.Reason = policyRegistrationIncompatibleReason
		condition.Message = "The current platform registration cannot enforce this previously accepted AgentPolicy; correct the registration or the policy. " + condition.Message
	}
	return condition, snapshot.ObservedAt, nil
}

// policyRegistrationIncompatibleReason marks an AgentPolicy that was accepted
// for its current generation and is now refused only because of the current
// platform registration. Agents treat it as an unavailable dependency.
const policyRegistrationIncompatibleReason = "RegistrationIncompatible"

// policyAcceptedBefore reports whether the current generation was accepted
// before. Status.AcceptedGeneration keeps that acceptance across transient and
// registration-only failures. The Accepted condition still counts for a policy
// that an operator without that field accepted, or already refused only
// because of the registration. This history never permits execution.
func policyAcceptedBefore(policy *api.AgentPolicy) bool {
	if policy.Generation > 0 && policy.Status.AcceptedGeneration == policy.Generation {
		return true
	}
	accepted := apimeta.FindStatusCondition(policy.Status.Conditions, api.ConditionAgentPolicyAccepted)
	if accepted == nil || accepted.ObservedGeneration != policy.Generation || policy.Status.ObservedGeneration != policy.Generation {
		return false
	}
	return accepted.Status == metav1.ConditionTrue ||
		(accepted.Status == metav1.ConditionFalse && accepted.Reason == policyRegistrationIncompatibleReason)
}

func runtimePrerequisitesSupported(spec api.SandboxSpec, capabilities sandbox.Capabilities) bool {
	return len(validation.IsDNS1123Subdomain(capabilities.RuntimeClassName)) == 0 && capabilities.Revision != "" &&
		capabilities.HostResourceLimits && len(sandbox.CheckNetworkCapabilities(capabilities)) == 0 &&
		len(sandbox.CheckRuntimeCapabilities(spec.Type, capabilities)) == 0 &&
		(!capabilities.RequirePerContainerResourceLimits || capabilities.PerContainerResourceLimits) &&
		slices.Contains(capabilities.HomeAccessModes, spec.Storage.Home.AccessMode)
}

func prerequisiteReadError(err error) (metav1.Condition, error) {
	if apierrors.IsNotFound(err) {
		return configurationCondition(metav1.ConditionFalse, "ReferenceMissing", "A registered runtime or storage prerequisite is missing."), nil
	}
	return configurationCondition(metav1.ConditionUnknown, "PrerequisitesUnavailable", "A current runtime or storage prerequisite could not be read."), err
}

func configurationErrorCondition(err error) metav1.Condition {
	switch {
	case errors.Is(err, sandboxpolicy.ErrUnavailable):
		return configurationCondition(metav1.ConditionUnknown, "PrerequisitesUnavailable", configurationErrorMessage("Current trusted prerequisite bindings are unavailable", err, sandboxpolicy.ErrUnavailable))
	case errors.Is(err, sandboxpolicy.ErrUnapprovedGrant):
		return configurationCondition(metav1.ConditionFalse, "UnapprovedGrant", configurationErrorMessage("A requested identity or role grant is not approved", err, sandboxpolicy.ErrUnapprovedGrant))
	case errors.Is(err, sandboxpolicy.ErrConflict):
		return configurationCondition(metav1.ConditionFalse, "PolicyConflict", configurationErrorMessage("Policy rules conflict with required platform controls", err, sandboxpolicy.ErrConflict))
	default:
		return configurationCondition(metav1.ConditionFalse, "UnsupportedControl", configurationErrorMessage("A requested control has no supported, qualified implementation", err, sandboxpolicy.ErrUnsupportedControl))
	}
}

// configurationErrorMessage adds the fixed explanation of a classified
// failure. Only constant text from the policy compiler or the platform
// registration loader is shown; names, CIDRs and other values from the policy
// or the registration never are. A nil sentinel accepts every class, for
// example for a platform snapshot that cannot be used.
func configurationErrorMessage(summary string, err, sentinel error) string {
	if detail := sandboxpolicy.PublicDetail(err, sentinel); detail != "" {
		return summary + ": " + detail + "."
	}
	return summary + "."
}

func configurationCondition(status metav1.ConditionStatus, reason, message string) metav1.Condition {
	return metav1.Condition{Status: status, Reason: reason, Message: message}
}

func configurationReader(reader client.Reader, fallback client.Client) client.Reader {
	if reader != nil {
		return reader
	}
	// Standalone/offline callers may supply a direct client. Manager setup always
	// installs its uncached APIReader for identity checks; primary CRs use Client
	// and optimistic status patches, not the authoritative prerequisite reader.
	return fallback
}

func configurationNow(clock func() time.Time) time.Time {
	if clock != nil {
		return clock()
	}
	return time.Now()
}

// Successful assessments refresh in [1/2, 5/8] of the snapshot's remaining
// lifetime. Unavailable prerequisites retry after
// configurationUnavailableRequeue; other errors use controller-runtime backoff.
func configurationRefresh(maxAge time.Duration, now, observedAt time.Time) time.Duration {
	if maxAge <= 0 {
		maxAge = 30 * time.Second
	}
	remaining := maxAge
	if !observedAt.IsZero() {
		remaining -= now.Sub(observedAt)
	}
	base, jitter := remaining/2, remaining/8
	if jitter > 0 {
		base += time.Duration(rand.Int64N(int64(jitter) + 1))
	}
	return max(time.Nanosecond, base)
}

func configurationSnapshot(ctx context.Context, source SandboxConfigurationSource, clock func() time.Time, maxAge time.Duration) (SandboxConfigurationSnapshot, error) {
	if source == nil {
		return SandboxConfigurationSnapshot{}, sandboxpolicy.ErrUnavailable
	}
	snapshot, err := source.Snapshot(ctx)
	if err != nil {
		return SandboxConfigurationSnapshot{}, err
	}
	// A synchronous source observes after the caller starts the request.
	// Sampling the clock before Snapshot would reject fresh data as future-dated.
	if err := configurationSnapshotTime(snapshot.ObservedAt, configurationNow(clock), maxAge); err != nil {
		return SandboxConfigurationSnapshot{}, err
	}
	return snapshot, nil
}

func configurationSnapshotTime(observedAt, now time.Time, maxAge time.Duration) error {
	return sandboxplatform.CheckFreshness(observedAt, now, maxAge)
}
