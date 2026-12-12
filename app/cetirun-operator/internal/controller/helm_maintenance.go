// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"reflect"
	"slices"
	"sort"
	"strings"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/agents"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/aigateway"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/cetiadmin"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/helm"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/runtimebindings"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	"helm.sh/helm/v3/pkg/release"
	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	appsv1 "k8s.io/api/apps/v1"
	authorizationv1 "k8s.io/api/authorization/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/strategicpatch"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/apimachinery/pkg/util/yaml"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// Storage observations and no-hooks application are separate from the owning
// manager's confirmation that its prior release writer has finished.
type helmMaintenanceClient interface {
	CurrentRelease(context.Context, string, string) (*release.Release, error)
	MaintenanceHistoryRoom(context.Context, string, string) error
	InstallOrUpgradeMaintenance(context.Context, string, string, *helm.PreparedRelease, int, func(context.Context) error, func(*unstructured.Unstructured) bool) error
}

type helmMaintenanceQuiescence interface {
	MaintenanceQuiescent(context.Context, string, string) error
}

// helmMaintenanceSettlement gives up the claim of the settlement of the current
// revision that MaintenanceQuiescent takes for this Pod.
type helmMaintenanceSettlement interface {
	ReleaseMaintenanceSettlement(context.Context, string, string) error
}

// releaseMaintenanceSettlement gives up the claim of the settlement of the
// release that the quiescence of its Helm writer took for this Pod. Only a
// handoff that reaches Held holds that claim on; a withdrawal, and a pass that
// stops before Held, give it up, so that the Operator Pod that leads next need
// not wait until this one ends.
func (r *AgentReconciler) releaseMaintenanceSettlement(ctx context.Context, namespace, release string) error {
	settlement, ok := r.HelmClient.(helmMaintenanceSettlement)
	if !ok || settlement == nil {
		return nil
	}
	return settlement.ReleaseMaintenanceSettlement(ctx, namespace, release)
}

// helmMaintenanceRepair marks a held revision failed that is still pending
// when its handoff is released.
type helmMaintenanceRepair interface {
	RepairHeldRevision(context.Context, string, string, int) error
}

func (r *AgentReconciler) maintenanceQuiescent(ctx context.Context, target cetiadmin.TargetIdentity) error {
	agent := &api.Agent{}
	if err := r.customReader().Get(ctx, client.ObjectKey{Name: target.Agent.Name}, agent); err != nil {
		return err
	}
	if !identityMatches(target.Agent, agent) {
		return cetiadmin.ErrConflict
	}
	_, checkpoint, err := r.readMaintenance(ctx, agent)
	if err != nil {
		return err
	}
	if checkpoint != nil && checkpoint.Target.Agent == target.Agent && checkpoint.Target.Namespace == target.Namespace &&
		(checkpoint.Phase == api.HelmMaintenancePhaseHeld || checkpoint.Phase == api.HelmMaintenancePhaseReapplying || checkpoint.Phase == api.HelmMaintenancePhaseReleased) {
		return r.maintenanceGuard(ctx, agent, checkpoint)
	}
	coordinator, ok := r.HelmClient.(helmMaintenanceQuiescence)
	if !ok || coordinator == nil {
		return fmt.Errorf("Helm maintenance requires positive confirmation that the previous Operator writer has finished")
	}
	return coordinator.MaintenanceQuiescent(ctx, target.Namespace.Name, target.Release)
}

type helmMaintenanceTargets interface {
	MaintenanceTargetForAgent(context.Context, *api.Agent) (cetiadmin.TargetIdentity, error)
}

type helmMaintenanceRestorationAuthority interface {
	MaintenanceRestorationReady(context.Context, *api.Agent) error
}

const (
	maintenanceRecordKey     = "maintenance.json"
	maintenanceCoverageLabel = "app.kubernetes.io/managed-by"
	maintenanceCoverageValue = "cetirun-operator"
)

// One retained handoff checkpoint per Agent, never a command or credential log.
type helmMaintenanceRecord struct {
	Version            int                         `json:"version"`
	Target             cetiadmin.TargetIdentity    `json:"target"`
	Request            api.HelmMaintenanceRequest  `json:"request"`
	RequestGeneration  int64                       `json:"requestGeneration"`
	IntentHash         string                      `json:"intentHash"`
	Phase              api.HelmMaintenancePhase    `json:"phase"`
	ApplyRevision      int                         `json:"applyRevision,omitempty"`
	AppliedRevision    int                         `json:"appliedRevision,omitempty"`
	PreparedHash       string                      `json:"preparedHash,omitempty"`
	ValuesHash         string                      `json:"valuesHash,omitempty"`
	PreviousRequestID  string                      `json:"previousRequestID,omitempty"`
	ReleasedGeneration int64                       `json:"releasedGeneration,omitempty"`
	Resumed            bool                        `json:"resumed,omitempty"`
	Restoration        *helmMaintenanceRestoration `json:"restoration,omitempty"`
	// ResumeGeneration is the generation of the resume that the Operator
	// acknowledged with the Released status of this handoff, until it records
	// the resume.
	ResumeGeneration int64 `json:"resumeGeneration,omitempty"`
}

// This inventory records observed absence in one pending-install manifest. UID
// stays empty until the fenced Operator creation is read back from the API.
type helmMaintenanceRestoration struct {
	Revision     int                            `json:"revision"`
	ManifestHash string                         `json:"manifestHash"`
	Objects      []helmMaintenanceRestoreObject `json:"objects"`
}

type helmMaintenanceRestoreObject struct {
	cetiadmin.ManagedResource
	PreviousUID types.UID `json:"previousUID,omitempty"`
}

func (r *CetiAdminReconciler) MaintenanceRestorationReady(ctx context.Context, agent *api.Agent) error {
	if r.Runtime == nil || agent == nil || agent.UID == "" || r.AdmissionReady == nil {
		return cetiadmin.ErrUnbound
	}
	if err := r.AdmissionReady(ctx); err != nil {
		return err
	}
	hooks := &admissionregistrationv1.ValidatingWebhookConfiguration{}
	if err := r.reader().Get(ctx, client.ObjectKey{Name: cetiAdminAdmissionName}, hooks); err != nil {
		return err
	}
	covered := false
	for _, hook := range hooks.Webhooks {
		if hook.Name == "cetiadmin-workloads.cetirun.microsoft.com" {
			covered = ruleCovers(hook.Rules, "", "v1", "configmaps", admissionregistrationv1.Create) &&
				ruleCovers(hook.Rules, "", "v1", "configmaps", admissionregistrationv1.Update)
		}
	}
	if !covered {
		return fmt.Errorf("maintenance restoration requires managed-namespace ConfigMap admission coverage")
	}
	key := r.Runtime.maintenanceKey(agent)
	access := &authorizationv1.SubjectAccessReview{Spec: authorizationv1.SubjectAccessReviewSpec{
		User:               "system:serviceaccount:" + r.Source.Namespace + ":cetirun-sandbox-admission",
		Groups:             []string{"system:serviceaccounts", "system:serviceaccounts:" + r.Source.Namespace, "system:authenticated"},
		ResourceAttributes: &authorizationv1.ResourceAttributes{Namespace: key.Namespace, Verb: "get", Group: "", Version: "v1", Resource: "configmaps", Name: key.Name},
	}}
	if err := r.Create(ctx, access); err != nil {
		return err
	}
	if !access.Status.Allowed || access.Status.Denied || access.Status.EvaluationError != "" {
		return fmt.Errorf("maintenance admission cannot read this Agent's exact checkpoint")
	}
	return nil
}

// MaintenanceTargetForAgent never reads Helm: apply guards run inside release
// coordination. Only the matching operation may supply recorded resource UIDs.
func (r *CetiAdminReconciler) MaintenanceTargetForAgent(ctx context.Context, expected *api.Agent) (cetiadmin.TargetIdentity, error) {
	var none cetiadmin.TargetIdentity
	if r.Runtime == nil || r.AdmissionReady == nil {
		return none, cetiadmin.ErrUnbound
	}
	if err := r.AdmissionReady(ctx); err != nil {
		return none, err
	}
	_, state, err := r.readState(ctx)
	if err != nil {
		return none, err
	}
	source := &corev1.ConfigMap{}
	if err := r.reader().Get(ctx, r.Source, source); err != nil {
		return none, err
	}
	if !identityMatches(state.Source, source) || expected == nil || expected.UID == "" || expected.UID == state.Agent.UID {
		return none, cetiadmin.ErrConflict
	}
	config, err := cetiadmin.ParseConfig(source.Data[cetiadmin.ConfigKey])
	if err != nil {
		return none, err
	}
	current, target, err := cetiadmin.ResolveRuntimeTarget(ctx, r.reader(), config, state.Record, expected.Name, instanceNamespace(expected.Name))
	if err != nil {
		return none, err
	}
	if current.UID != expected.UID || current.Spec.PlannedMigration != nil || current.Status.PlannedMigration != nil || target.Protected {
		return none, cetiadmin.ErrConflict
	}
	if slices.Contains([]string{r.Runtime.OperatorNamespace, r.Runtime.registryNamespace(), r.Runtime.ConnectionsMCPBrokerNamespace}, target.Namespace.Name) {
		return none, cetiadmin.ErrUnbound
	}
	_, record, err := r.Runtime.readMaintenance(ctx, current)
	if err != nil {
		return none, err
	}
	if record == nil {
		return target, nil
	}
	if request := current.Spec.Helm.Maintenance; request != nil {
		// A request after a Released handoff starts a new one; after a resumed
		// handoff, also one with its ID.
		if record.Phase == api.HelmMaintenancePhaseReleased && (request.RequestID != record.Request.RequestID || record.Resumed) {
			return target, nil
		}
		if *request != record.Request {
			return none, cetiadmin.ErrConflict
		}
	} else if current.Status.HelmMaintenance == nil || current.Status.HelmMaintenance.RequestID != record.Request.RequestID {
		return none, cetiadmin.ErrConflict
	}
	saved := record.Target
	saved.Resources = nil
	if !reflect.DeepEqual(saved, target) {
		return none, cetiadmin.ErrConflict
	}
	target.Resources = slices.Clone(record.Target.Resources)
	return target, nil
}

func (r *AgentReconciler) maintenanceKey(agent *api.Agent) client.ObjectKey {
	hash := sha256.Sum256([]byte(agent.UID))
	return client.ObjectKey{Namespace: r.OperatorNamespace, Name: "cetiadmin-maintenance-" + hex.EncodeToString(hash[:16])}
}

// retireHelmMaintenance deletes the Helm maintenance record of a deleting
// Agent. A deleting Agent cannot reach Held, so the record authorizes no Helm
// write. An Agent that is deleted with orphan propagation would otherwise
// leave the record without its owner, and only the Operator may delete it.
func (r *AgentReconciler) retireHelmMaintenance(ctx context.Context, agent *api.Agent) error {
	if r.OperatorNamespace == "" {
		return nil
	}
	object := &corev1.ConfigMap{}
	if err := r.customReader().Get(ctx, r.maintenanceKey(agent), object); apierrors.IsNotFound(err) {
		return nil
	} else if err != nil {
		return fmt.Errorf("read the Helm maintenance record of a deleting Agent: %w", err)
	}
	if object.DeletionTimestamp != nil {
		return nil
	}
	if err := r.Delete(ctx, object, client.Preconditions{UID: &object.UID}); err != nil && !apierrors.IsNotFound(err) {
		return fmt.Errorf("delete the Helm maintenance record of a deleting Agent: %w", err)
	}
	return nil
}

func (r *AgentReconciler) readMaintenance(ctx context.Context, agent *api.Agent) (*corev1.ConfigMap, *helmMaintenanceRecord, error) {
	if r.OperatorNamespace == "" {
		return nil, nil, fmt.Errorf("Helm maintenance requires the configured Operator namespace")
	}
	object := &corev1.ConfigMap{}
	if err := r.customReader().Get(ctx, r.maintenanceKey(agent), object); apierrors.IsNotFound(err) {
		return nil, nil, nil
	} else if err != nil {
		return nil, nil, err
	}
	var record helmMaintenanceRecord
	decoder := json.NewDecoder(strings.NewReader(object.Data[maintenanceRecordKey]))
	decoder.DisallowUnknownFields()
	if object.UID == "" || object.DeletionTimestamp != nil || !hasAgentOwner(object, agent) || len(object.Data) != 1 || len(object.BinaryData) != 0 ||
		decoder.Decode(&record) != nil || decoder.Decode(new(any)) != io.EOF || record.Version != 1 ||
		record.Target.Agent != identityOf(agent) || record.Target.Namespace.UID == "" || record.Target.Release != helmReleaseName(agent.Name) ||
		record.Request.RequestID == "" || record.Request.ExpectedRevision < 1 || record.RequestGeneration < 1 || record.IntentHash == "" {
		return nil, nil, fmt.Errorf("Helm maintenance checkpoint is unbound or invalid")
	}
	if err := validMaintenanceRestoration(&record); err != nil {
		return nil, nil, err
	}
	return object, &record, nil
}

func (r *AgentReconciler) saveMaintenance(ctx context.Context, agent *api.Agent, object *corev1.ConfigMap, record *helmMaintenanceRecord) error {
	data, err := json.Marshal(record)
	if err != nil {
		return err
	}
	key := r.maintenanceKey(agent)
	if object == nil {
		object = &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: key.Name, Namespace: key.Namespace,
			OwnerReferences: []metav1.OwnerReference{*metav1.NewControllerRef(agent, api.GroupVersion.WithKind("Agent"))}},
			Data: map[string]string{maintenanceRecordKey: string(data)}}
		err = r.Create(ctx, object)
	} else if object.Data[maintenanceRecordKey] != string(data) {
		before := object.DeepCopy()
		object.Data[maintenanceRecordKey] = string(data)
		err = r.Patch(ctx, object, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{}))
	}
	if err != nil {
		return fmt.Errorf("persist Helm maintenance checkpoint: %w", err)
	}
	actual, saved, err := r.readMaintenance(ctx, agent)
	if err != nil {
		return err
	}
	if actual == nil || (object.UID != "" && actual.UID != object.UID) || !reflect.DeepEqual(saved, record) {
		return fmt.Errorf("Helm maintenance checkpoint readback changed")
	}
	*object = *actual
	return nil
}

// maintenanceAgentIntent prefixes a hash of only the Agent's own intent: its
// spec, annotations, labels, and Team. The platform settings of the Operator
// are applied when the handoff is released, as an upgrade applies them, so an
// Operator update leaves a handoff in progress usable. Records of earlier
// Operator versions hashed those settings too, and keep that check.
const maintenanceAgentIntent = "agent:"

func (r *AgentReconciler) maintenanceIntentHash(ctx context.Context, agent *api.Agent, recorded string) (string, error) {
	copy := agent.DeepCopy()
	copy.Spec.Suspended, copy.Spec.Helm.Maintenance = true, nil
	var team *api.Team
	if copy.Spec.Team != "" {
		team = &api.Team{}
		if err := r.customReader().Get(ctx, client.ObjectKey{Name: copy.Spec.Team}, team); err != nil {
			return "", err
		}
		if team.UID == "" || team.DeletionTimestamp != nil || team.Spec.PolicyConfigured() {
			return "", fmt.Errorf("Helm maintenance requires a current ordinary Team")
		}
		team.ResourceVersion, team.Generation, team.Status = "", 0, api.TeamStatus{}
		team.ManagedFields, team.CreationTimestamp = nil, metav1.Time{}
	}
	intent, prefix := []any{copy.Spec, copy.Annotations, copy.Labels, team}, maintenanceAgentIntent
	if recorded != "" && !strings.HasPrefix(recorded, maintenanceAgentIntent) {
		customRevision := ""
		if provider, ok := r.CustomBindings.(*KubernetesCustomBindings); ok && copy.Spec.Agent.Type == api.AgentTypeCustom {
			customRevision = provider.revision
		}
		intent, prefix = append(intent,
			r.CetiRunHelmValues, r.ChartRegistry, r.ChartVersion, r.DomainSuffix, r.SkillsStorageAccount, r.DefaultModel,
			r.AIGateway, r.MemoryEnabled, r.MemoryImage, r.MemoryRegistry, r.ChatAccess, customRevision,
			r.AgentIdentityEnabled, r.AgentIdentityTenantID, r.AgentIdentityBrokerURL, r.ConnectionsMCPURL,
			r.ConnectionsMCPAudience, r.ConnectionsMCPCASecretName, r.ConnectionsMCPRuntimeTypes), ""
	}
	data, err := json.Marshal(intent)
	if err != nil {
		return "", fmt.Errorf("Helm maintenance intent cannot be hashed")
	}
	sum := sha256.Sum256(data)
	return prefix + hex.EncodeToString(sum[:]), nil
}

func maintenanceMarkersMatch(namespace *corev1.Namespace, record *helmMaintenanceRecord) bool {
	return namespace.Labels[maintenanceCoverageLabel] == maintenanceCoverageValue && maintenanceMarkerIdentityMatches(namespace, record)
}

func maintenanceMarkerIdentityMatches(namespace *corev1.Namespace, record *helmMaintenanceRecord) bool {
	return identityMatches(record.Target.Namespace, namespace) &&
		namespace.Annotations[cetiadmin.MaintenanceAgentName] == record.Target.Agent.Name &&
		namespace.Annotations[cetiadmin.MaintenanceAgentUID] == string(record.Target.Agent.UID) &&
		namespace.Annotations[cetiadmin.MaintenanceRequestID] == record.Request.RequestID
}

func (r *AgentReconciler) ensureMaintenanceMarkers(ctx context.Context, record *helmMaintenanceRecord) error {
	namespace := &corev1.Namespace{}
	key := client.ObjectKey{Name: record.Target.Namespace.Name}
	if err := r.customReader().Get(ctx, key, namespace); err != nil {
		return err
	}
	if !identityMatches(record.Target.Namespace, namespace) {
		return fmt.Errorf("Helm maintenance namespace identity changed")
	}
	if maintenanceMarkersMatch(namespace, record) {
		return nil
	}
	if label := namespace.Labels[maintenanceCoverageLabel]; label != "" && label != maintenanceCoverageValue {
		return fmt.Errorf("Helm maintenance namespace admission selector has foreign ownership")
	}
	sameIdentity := maintenanceMarkerIdentityMatches(namespace, record)
	if sameIdentity && record.Phase != api.HelmMaintenancePhaseRequested {
		return fmt.Errorf("Helm maintenance namespace admission coverage was lost")
	}
	previous := record.PreviousRequestID != "" && record.Phase == api.HelmMaintenancePhaseRequested &&
		namespace.Annotations[cetiadmin.MaintenanceAgentName] == record.Target.Agent.Name &&
		namespace.Annotations[cetiadmin.MaintenanceAgentUID] == string(record.Target.Agent.UID) &&
		namespace.Annotations[cetiadmin.MaintenanceRequestID] == record.PreviousRequestID
	if !previous && !sameIdentity {
		for _, marker := range []string{cetiadmin.MaintenanceAgentName, cetiadmin.MaintenanceAgentUID, cetiadmin.MaintenanceRequestID} {
			if namespace.Annotations[marker] != "" {
				return fmt.Errorf("Helm maintenance startup markers conflict")
			}
		}
	}
	if record.Phase != api.HelmMaintenancePhaseRequested {
		return fmt.Errorf("Helm maintenance startup markers were lost")
	}
	before := namespace.DeepCopy()
	if namespace.Annotations == nil {
		namespace.Annotations = map[string]string{}
	}
	if namespace.Labels == nil {
		namespace.Labels = map[string]string{}
	}
	namespace.Labels[maintenanceCoverageLabel] = maintenanceCoverageValue
	namespace.Annotations[cetiadmin.MaintenanceAgentName] = record.Target.Agent.Name
	namespace.Annotations[cetiadmin.MaintenanceAgentUID] = string(record.Target.Agent.UID)
	namespace.Annotations[cetiadmin.MaintenanceRequestID] = record.Request.RequestID
	if err := r.Patch(ctx, namespace, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
		return err
	}
	if err := r.customReader().Get(ctx, key, namespace); err != nil {
		return err
	}
	if !maintenanceMarkersMatch(namespace, record) {
		return fmt.Errorf("Helm maintenance startup markers were not observed")
	}
	return nil
}

func (r *AgentReconciler) maintenanceGuard(ctx context.Context, expected *api.Agent, record *helmMaintenanceRecord) error {
	current := &api.Agent{}
	if err := r.customReader().Get(ctx, client.ObjectKeyFromObject(expected), current); err != nil {
		return err
	}
	if current.UID != expected.UID || current.Generation != expected.Generation || !reflect.DeepEqual(current.Spec, expected.Spec) ||
		current.DeletionTimestamp != nil || current.Spec.PlannedMigration != nil || current.Status.PlannedMigration != nil || sandboxRequested(current, nil) || current.Status.Sandbox != nil {
		return fmt.Errorf("Helm maintenance Agent intent changed")
	}
	_, saved, err := r.readMaintenance(ctx, current)
	if err != nil {
		return err
	}
	// A failed first checkpoint must still stop the current suspended request.
	// Held and later phases always require the persisted operation snapshot.
	unrecordedStop := saved == nil && record.Phase == api.HelmMaintenancePhaseRequested && record.ApplyRevision == 0 &&
		current.Spec.Helm.Maintenance != nil && *current.Spec.Helm.Maintenance == record.Request &&
		current.Spec.Suspended && current.Generation == record.RequestGeneration
	if !unrecordedStop && (saved == nil || saved.Request != record.Request || saved.RequestGeneration != record.RequestGeneration ||
		saved.IntentHash != record.IntentHash || !reflect.DeepEqual(saved.Target, record.Target)) {
		return fmt.Errorf("Helm maintenance operation snapshot changed")
	}
	provider, ok := r.CetiAdmin.(helmMaintenanceTargets)
	if !ok || provider == nil {
		return fmt.Errorf("Helm maintenance target authority is unavailable")
	}
	target, err := provider.MaintenanceTargetForAgent(ctx, current)
	if err != nil {
		return err
	}
	if target.Agent != record.Target.Agent || target.Namespace != record.Target.Namespace || target.Release != record.Target.Release ||
		target.Runtime != record.Target.Runtime || target.Team != record.Target.Team || target.Protected {
		return fmt.Errorf("Helm maintenance target identity or scope changed")
	}
	intent, err := r.maintenanceIntentHash(ctx, current, record.IntentHash)
	if err != nil {
		return err
	}
	if intent != record.IntentHash {
		return fmt.Errorf("Helm maintenance configuration changed during the handoff")
	}
	namespace := &corev1.Namespace{}
	if err := r.customReader().Get(ctx, client.ObjectKey{Name: record.Target.Namespace.Name}, namespace); err != nil {
		return err
	}
	if !maintenanceMarkersMatch(namespace, record) {
		return fmt.Errorf("Helm maintenance startup marker identity changed")
	}
	if record.Restoration != nil && record.ApplyRevision != 0 {
		return r.maintenanceRestorationReady(ctx, current)
	}
	return nil
}

func (r *AgentReconciler) maintenanceRestorationReady(ctx context.Context, agent *api.Agent) error {
	authority, ok := r.CetiAdmin.(helmMaintenanceRestorationAuthority)
	if !ok || authority == nil {
		return fmt.Errorf("maintenance restoration admission authority is unavailable")
	}
	return authority.MaintenanceRestorationReady(ctx, agent)
}

func (r *AgentReconciler) maintenanceStatus(ctx context.Context, agent *api.Agent, request api.HelmMaintenanceRequest, phase api.HelmMaintenancePhase, revision int64, reason string) (ctrl.Result, bool, error) {
	agent.Status.HelmMaintenance = &api.HelmMaintenanceStatus{RequestID: request.RequestID, ObservedGeneration: agent.Generation,
		Revision: revision, Phase: phase, Reason: reason, Message: reason}
	ready := metav1.ConditionFalse
	if cetiadmin.MaintenanceHeld(agent) {
		ready = metav1.ConditionTrue
	}
	setCondition(&agent.Status.Conditions, api.ConditionHelmMaintenanceReady, ready, reason, reason)
	err := r.updateStatus(ctx, agent)
	return ctrl.Result{RequeueAfter: 5 * time.Second}, true, err
}

func (r *AgentReconciler) maintenanceBlocked(ctx context.Context, agent *api.Agent, request api.HelmMaintenanceRequest, reason string, cause error) (ctrl.Result, bool, error) {
	if request.RequestID == "" {
		setCondition(&agent.Status.Conditions, api.ConditionHelmMaintenanceReady, metav1.ConditionFalse, reason, reason)
		return ctrl.Result{RequeueAfter: 5 * time.Second}, true, errors.Join(cause, r.updateStatus(ctx, agent))
	}
	// A request keeps the revision of its Held, Reapplying, or Released status
	// while it is blocked: that revision shows that its release must restore it.
	revision := int64(0)
	if status := agent.Status.HelmMaintenance; status != nil && status.RequestID == request.RequestID {
		revision = status.Revision
	}
	result, handled, err := r.maintenanceStatus(ctx, agent, request, api.HelmMaintenancePhaseBlocked, revision, reason)
	return result, handled, errors.Join(cause, err)
}

// handled prevents the caller from entering any ordinary Helm/config/route
// path. The caller must invoke this before those paths, including suspension.
func (r *AgentReconciler) reconcileHelmMaintenance(ctx context.Context, agent *api.Agent) (ctrl.Result, bool, error) {
	if agent == nil || agent.UID == "" {
		return ctrl.Result{}, true, fmt.Errorf("Helm maintenance requires a current Agent UID")
	}
	current := &api.Agent{}
	if err := r.customReader().Get(ctx, client.ObjectKeyFromObject(agent), current); err != nil {
		return ctrl.Result{}, true, err
	}
	if current.UID != agent.UID || current.ResourceVersion != agent.ResourceVersion {
		return ctrl.Result{Requeue: true}, true, nil
	}
	var request api.HelmMaintenanceRequest
	if current.Spec.Helm.Maintenance != nil {
		request = *current.Spec.Helm.Maintenance
	} else if status := current.Status.HelmMaintenance; status != nil {
		request = api.HelmMaintenanceRequest{RequestID: status.RequestID, ExpectedRevision: status.Revision}
	}
	if current.Spec.Helm.Maintenance == nil && current.Status.HelmMaintenance == nil {
		// A lost status is not permission to bypass a retained namespace fence.
		namespace := &corev1.Namespace{}
		err := r.customReader().Get(ctx, client.ObjectKey{Name: instanceNamespace(current.Name)}, namespace)
		if apierrors.IsNotFound(err) {
			return ctrl.Result{}, false, nil
		}
		if err != nil {
			return ctrl.Result{}, true, err
		}
		if namespace.Annotations[cetiadmin.MaintenanceAgentName] == "" && namespace.Annotations[cetiadmin.MaintenanceAgentUID] == "" &&
			namespace.Annotations[cetiadmin.MaintenanceRequestID] == "" {
			return ctrl.Result{}, false, nil
		}
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceStatusLost", nil)
	}
	backend, maintenanceAvailable := r.HelmClient.(helmMaintenanceClient)
	object, record, err := r.readMaintenance(ctx, current)
	if err != nil {
		// Without a request, the status shows the handoff that the record
		// continues, for example a resume that the Operator has not
		// acknowledged, or a resumed handoff whose status it has not cleared,
		// also after a later change of the spec. It stays as it is, so that the
		// retry still finds the request and the generation of that handoff.
		if current.Spec.Helm.Maintenance == nil {
			return ctrl.Result{}, true, err
		}
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceCheckpointUnavailable", err)
	}
	// The Operator acknowledges a resume when it first sees it with the
	// Released status of this handoff. A check of the resume that fails then
	// blocks the status, and the same resume still retries its checks.
	if status := current.Status.HelmMaintenance; record != nil && record.Phase == api.HelmMaintenancePhaseReleased && !record.Resumed &&
		!current.Spec.Suspended && current.Spec.Helm.Maintenance == nil && record.ReleasedGeneration > 0 &&
		current.Generation == record.ReleasedGeneration+1 && record.ResumeGeneration != current.Generation && status != nil &&
		status.RequestID == record.Request.RequestID && status.Phase == api.HelmMaintenancePhaseReleased && status.ObservedGeneration == record.ReleasedGeneration {
		record.ResumeGeneration = current.Generation
		if err := r.saveMaintenance(ctx, current, object, record); err != nil {
			// The Released status stays, so that the next pass acknowledges it.
			return ctrl.Result{}, true, err
		}
	}
	// A resumed handoff completes once its markers are gone while the status
	// is still its own, at any later generation: the Agent can be paused, or
	// its spec changed, after the resume removed the markers and before the
	// Operator cleared the status. A later request, also one that reuses the
	// ID, writes its own status first and is withdrawn below instead, with the
	// checks of the writers. The resume records itself before it removes its
	// markers, so markers of this handoff that are left go first. A failed
	// write or read keeps the status as it is, for the retry.
	if record != nil && record.Resumed && current.Spec.Helm.Maintenance == nil && maintenanceResumedStatus(current.Status.HelmMaintenance, record) {
		namespace := &corev1.Namespace{}
		if err := r.customReader().Get(ctx, client.ObjectKey{Name: record.Target.Namespace.Name}, namespace); err != nil {
			return ctrl.Result{}, true, err
		}
		if maintenanceMarkersMatch(namespace, record) {
			before := namespace.DeepCopy()
			for _, key := range []string{cetiadmin.MaintenanceAgentName, cetiadmin.MaintenanceAgentUID, cetiadmin.MaintenanceRequestID} {
				delete(namespace.Annotations, key)
			}
			if err := r.Patch(ctx, namespace, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
				return ctrl.Result{}, true, err
			}
		}
		if identityMatches(record.Target.Namespace, namespace) && namespace.Annotations[cetiadmin.MaintenanceAgentName] == "" &&
			namespace.Annotations[cetiadmin.MaintenanceAgentUID] == "" && namespace.Annotations[cetiadmin.MaintenanceRequestID] == "" {
			return r.completeHelmMaintenance(ctx, agent, current)
		}
	}
	// A protected target, for example one that a policy holds or that requests
	// a Sandbox, takes no maintenance. The steps above only record a resume and
	// end a resumed handoff, which a protection that came meanwhile must not
	// strand: its Blocked status would carry a later generation, or replace
	// the Released status that the resume needs.
	if current.DeletionTimestamp != nil || current.Spec.PlannedMigration != nil || current.Status.PlannedMigration != nil || sandboxRequested(current, nil) || current.Status.Sandbox != nil || current.Status.Policy != nil {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceTargetProtected", nil)
	}
	if current.Spec.Helm.Maintenance == nil && current.Spec.Suspended {
		status := current.Status.HelmMaintenance
		switch {
		case record == nil && maintenanceGranted(status):
			// The status shows a granted handoff whose record is gone. Only the
			// record can restore its release, so the startup block stays.
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceCheckpointLost", nil)
		case record == nil || record.Phase == api.HelmMaintenancePhaseRequested || maintenanceLaterRequest(current, record) ||
			(record.Phase == api.HelmMaintenancePhaseHeld && status != nil && status.RequestID == record.Request.RequestID && !maintenanceGranted(status)):
			// The Operator saves the record before it grants Held, and only it
			// deletes a record, so a request without one was never granted. A
			// Held record whose grant the status never showed, because the
			// Operator stopped before it published Held, gave CetiAdmin no write
			// either: admission requires the published Held status.
			return r.withdrawHelmMaintenance(ctx, agent, current, object, record, request)
		}
	}
	provider, ok := r.CetiAdmin.(helmMaintenanceTargets)
	if !ok || provider == nil {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceScopeUnavailable", nil)
	}
	target, err := provider.MaintenanceTargetForAgent(ctx, current)
	if err != nil {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceTargetUnbound", err)
	}
	if target.Agent != identityOf(current) || target.Namespace.Name != instanceNamespace(current.Name) || target.Namespace.UID == "" ||
		target.Release != helmReleaseName(current.Name) || target.Protected {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceTargetUnbound", nil)
	}
	if current.Status.Namespace == "" || current.Status.HelmReleaseName == "" {
		// First-install failures can precede normal status publication. The
		// namespace/receipt above, not the proposed status, establishes ownership.
		current.Status.Namespace, current.Status.HelmReleaseName = target.Namespace.Name, target.Release
		if err := r.updateStatus(ctx, current); err != nil {
			return ctrl.Result{}, true, err
		}
	}
	// A request after a Released handoff starts a new one. After a resumed
	// handoff, that is also so for its ID: its record, which a completed
	// resume keeps and a withdrawal that stopped before it deleted the record
	// leaves, cannot hold up a later request of the same ID.
	fresh := record != nil && current.Spec.Helm.Maintenance != nil && record.Phase == api.HelmMaintenancePhaseReleased &&
		(request.RequestID != record.Request.RequestID || record.Resumed)
	if record == nil || fresh {
		if current.Spec.Helm.Maintenance == nil || !current.Spec.Suspended || !api.ValidRestartRequestID(request.RequestID) || request.ExpectedRevision < 1 {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceRequestInvalid", nil)
		}
		// A status that shows a granted handoff, also one that was blocked after
		// the grant and kept its revision, needs its record to restore the
		// release, whether the request is cleared before or after this retry.
		if status := current.Status.HelmMaintenance; record == nil && status != nil && (maintenanceGranted(status) ||
			(status.Phase != api.HelmMaintenancePhaseRequested && status.Phase != api.HelmMaintenancePhaseBlocked)) {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceCheckpointLost", nil)
		}
		intent, err := r.maintenanceIntentHash(ctx, current, "")
		if err != nil {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceIntentUnavailable", err)
		}
		previousID := ""
		if fresh && !record.Resumed {
			if current.Generation != record.ReleasedGeneration+1 {
				return r.maintenanceBlocked(ctx, current, request, "MaintenancePreviousReleaseUnconfirmed", nil)
			}
			if err := r.maintenanceReleaseVerified(ctx, record); err != nil {
				return r.maintenanceBlocked(ctx, current, request, "MaintenancePreviousReleaseUnconfirmed", err)
			}
			previousID = record.Request.RequestID
		}
		target.Resources, err = r.CetiAdminRuntimeResources(ctx, current, target)
		if err != nil {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceManifestUnavailable", err)
		}
		// The reapply that releases a handoff adds one revision and prunes none.
		// Without room for it, a Released record that has not resumed stays as
		// it is, so that the Agent can still resume; its workload is already
		// stopped and its startup is still blocked. A first request, and a
		// request after a resume, stop the running Agent first, and the grant
		// below checks the room.
		if fresh && !record.Resumed && maintenanceAvailable && backend != nil {
			if err := backend.MaintenanceHistoryRoom(ctx, target.Namespace.Name, target.Release); err != nil {
				return r.maintenanceBlocked(ctx, current, request, "MaintenanceHistoryFull", err)
			}
		}
		record = &helmMaintenanceRecord{Version: 1, Target: target, Request: request, RequestGeneration: current.Generation,
			IntentHash: intent, Phase: api.HelmMaintenancePhaseRequested, PreviousRequestID: previousID}
		if err := r.ensureMaintenanceMarkers(ctx, record); err != nil {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceStartupFenceUnconfirmed", err)
		}
		if err := r.saveMaintenance(ctx, current, object, record); err != nil {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceCheckpointUnconfirmed", errors.Join(err, r.stopMaintenanceTarget(ctx, current, record)))
		}
		object, _, err = r.readMaintenance(ctx, current)
		if err != nil {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceCheckpointUnavailable", err)
		}
	}
	request = record.Request
	if err := r.ensureMaintenanceMarkers(ctx, record); err != nil {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceStartupFenceUnconfirmed", err)
	}
	if err := r.maintenanceGuard(ctx, current, record); err != nil {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceIntentChanged", err)
	}
	if !maintenanceAvailable || backend == nil {
		var stopErr error
		if current.Spec.Suspended {
			stopErr = r.stopMaintenanceTarget(ctx, current, record)
		}
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceHelmUnavailable", stopErr)
	}
	if current.Spec.Helm.Maintenance != nil {
		if *current.Spec.Helm.Maintenance != record.Request || current.Generation != record.RequestGeneration || !current.Spec.Suspended || record.Resumed {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceRequestChanged", nil)
		}
		if record.Phase == api.HelmMaintenancePhaseHeld {
			// Native Helm may advance history and restore desired replicas here.
			// Keep the original handoff anchor; admission still denies every start.
			if err := r.maintenanceRestorationIdentities(ctx, current, record, false); err != nil {
				return r.maintenanceBlocked(ctx, current, request, "MaintenanceManifestUnbound", err)
			}
			stopped, err := maintenanceComputeStopped(ctx, r.customReader(), record.Target.Namespace.Name)
			if err != nil || !stopped {
				return r.maintenanceBlocked(ctx, current, request, "MaintenanceWriterUnconfirmed", err)
			}
			return r.maintenanceStatus(ctx, current, request, api.HelmMaintenancePhaseHeld, request.ExpectedRevision, "MaintenanceHeld")
		}
		if record.Phase != api.HelmMaintenancePhaseRequested {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceRequestChanged", nil)
		}
		if err := r.stopMaintenanceTarget(ctx, current, record); err != nil {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceStopUnconfirmed", err)
		}
		// The quiescence of the Helm writer claims the settlement of a failed
		// or pending revision for this Pod, and the handoff holds the claim
		// once it reaches Held. A pass that stops before gives it up, and the
		// next pass claims it again.
		notHeld := func(reason string, cause error) (ctrl.Result, bool, error) {
			return r.maintenanceBlocked(ctx, current, request, reason,
				errors.Join(cause, r.releaseMaintenanceSettlement(ctx, record.Target.Namespace.Name, record.Target.Release)))
		}
		if err := r.maintenanceQuiescent(ctx, record.Target); err != nil {
			return notHeld("MaintenanceWriterUnconfirmed", err)
		}
		rel, err := backend.CurrentRelease(ctx, target.Namespace.Name, target.Release)
		if err != nil || !maintenanceReleaseCanBeHeld(rel, target) {
			return notHeld("MaintenanceOperationUnknown", err)
		}
		if int64(rel.Version) != request.ExpectedRevision {
			return notHeld("MaintenanceRevisionChanged", nil)
		}
		if err := backend.MaintenanceHistoryRoom(ctx, target.Namespace.Name, target.Release); err != nil {
			return notHeld("MaintenanceHistoryFull", err)
		}
		restoration, err := r.maintenanceHandoffManifest(ctx, rel, record.Target)
		if err != nil {
			return notHeld("MaintenanceManifestUnbound", err)
		}
		record.Restoration = restoration
		// The restoration reads the held revision back as this handoff binds
		// it. Check that now, while the request can still be withdrawn.
		if err := r.maintenanceRestorationManifest(ctx, current, rel, record); err != nil {
			return notHeld("MaintenanceManifestUnbound", err)
		}
		if err := maintenanceHooksStopped(ctx, r.customReader(), rel, record.Target); err != nil {
			return notHeld("MaintenanceHookUnconfirmed", err)
		}
		stopped, err := maintenanceWritersStopped(ctx, r.customReader(), target.Namespace.Name)
		if err != nil || !stopped {
			return notHeld("MaintenanceWriterUnconfirmed", err)
		}
		// The restoration, and the repair of the held revision, require every
		// Job of the namespace to have ended, also a suspended one that never
		// started, which the check above lets pass.
		if stopped, err = maintenanceComputeStopped(ctx, r.customReader(), target.Namespace.Name); err != nil || !stopped {
			return notHeld("MaintenanceWriterUnconfirmed", err)
		}
		if reason, err := r.maintenanceRestorationPlan(ctx, current, record, rel); err != nil {
			return notHeld(reason, err)
		}
		if err := r.maintenanceGuard(ctx, current, record); err != nil {
			return notHeld("MaintenanceIntentChanged", err)
		}
		record.Phase = api.HelmMaintenancePhaseHeld
		// A save that fails may still have recorded Held, so the claim stays.
		if err := r.saveMaintenance(ctx, current, object, record); err != nil {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceCheckpointUnconfirmed", err)
		}
		return r.maintenanceStatus(ctx, current, request, api.HelmMaintenancePhaseHeld, request.ExpectedRevision, "MaintenanceHeld")
	}
	if !current.Spec.Suspended {
		result, handled, err := r.resumeHelmMaintenance(ctx, current, object, record, backend)
		if handled || err != nil {
			return result, handled, err
		}
		return r.completeHelmMaintenance(ctx, agent, current)
	}
	if record.Phase == api.HelmMaintenancePhaseHeld {
		// The record shows that the handoff reached Held. A check that failed
		// after that, for example of the stopped workloads, may have rewritten
		// the status to Blocked; the release still starts from the record.
		if status := current.Status.HelmMaintenance; current.Generation != record.RequestGeneration+1 || status == nil || status.RequestID != request.RequestID {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceReleaseIntentInvalid", nil)
		}
		record.Phase = api.HelmMaintenancePhaseReapplying
		if err := r.saveMaintenance(ctx, current, object, record); err != nil {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceCheckpointUnconfirmed", err)
		}
		r.customPlans.Delete(current.Name)
		current.Status.ObservedGeneration, current.Status.ObservedOperatorHash = 0, ""
		setCondition(&current.Status.Conditions, api.ConditionHelmDeployed, metav1.ConditionFalse, "MaintenanceReapplying", "Authoritative stopped configuration must be applied without hooks")
		return r.maintenanceStatus(ctx, current, request, api.HelmMaintenancePhaseReapplying, request.ExpectedRevision, "MaintenanceReapplying")
	}
	if (record.Phase != api.HelmMaintenancePhaseReapplying && record.Phase != api.HelmMaintenancePhaseReleased) || current.Generation != record.RequestGeneration+1 {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceReleaseIntentInvalid", nil)
	}
	return r.reapplyHelmMaintenance(ctx, current, object, record, backend)
}

// maintenanceGranted reports a status that shows a granted handoff: one in
// Held, Reapplying, or Released, or a blocked one that kept the revision of
// such a status.
func maintenanceGranted(status *api.HelmMaintenanceStatus) bool {
	return status != nil && (status.Phase == api.HelmMaintenancePhaseHeld || status.Phase == api.HelmMaintenancePhaseReapplying ||
		status.Phase == api.HelmMaintenancePhaseReleased || status.Revision > 0)
}

// maintenanceLaterRequest reports a status of a request that came after the
// Released handoff of the record: one of another ID, or, after the resume of
// that handoff, one that is not its own, which may reuse the ID once the
// completed resume cleared the status.
func maintenanceLaterRequest(agent *api.Agent, record *helmMaintenanceRecord) bool {
	status := agent.Status.HelmMaintenance
	return record != nil && record.Phase == api.HelmMaintenancePhaseReleased && status != nil &&
		(status.RequestID != record.Request.RequestID || (record.Resumed && !maintenanceResumedStatus(status, record)))
}

// maintenanceResumedStatus reports a status that a resumed handoff can still
// clear as its own: none, or the status of its request from its Released
// generation or from its resume, one generation later. A later request comes
// with another change of the spec, so the Operator writes its status at a
// later generation, also when it reuses the ID.
func maintenanceResumedStatus(status *api.HelmMaintenanceStatus, record *helmMaintenanceRecord) bool {
	return status == nil || (status.RequestID == record.Request.RequestID && status.ObservedGeneration <= record.ReleasedGeneration+1)
}

// maintenanceReleaseVerified checks a Released handoff that has not resumed:
// its release is still the deployed revision that it applied, with the values
// that it submitted, and the live objects still match that release.
func (r *AgentReconciler) maintenanceReleaseVerified(ctx context.Context, record *helmMaintenanceRecord) error {
	backend, ok := r.HelmClient.(helmMaintenanceClient)
	if !ok || backend == nil {
		return fmt.Errorf("Helm maintenance cannot read the release of the handoff")
	}
	rel, err := backend.CurrentRelease(ctx, record.Target.Namespace.Name, record.Target.Release)
	if err != nil {
		return err
	}
	if rel.Version != record.AppliedRevision || !maintenanceSubmittedRelease(rel, record) {
		return fmt.Errorf("the release of the handoff changed")
	}
	if applied, err := r.maintenanceApplied(ctx, rel, record.Target); err != nil {
		return err
	} else if !applied {
		return fmt.Errorf("the live objects no longer match the release of the handoff")
	}
	return nil
}

func (r *AgentReconciler) completeHelmMaintenance(ctx context.Context, agent, current *api.Agent) (ctrl.Result, bool, error) {
	current.Status.HelmMaintenance = nil
	meta.RemoveStatusCondition(&current.Status.Conditions, api.ConditionHelmMaintenanceReady)
	if err := r.updateStatus(ctx, current); err != nil {
		return ctrl.Result{}, true, err
	}
	// Ordinary reconciliation continues with the status and resource version
	// just persisted, not the Released checkpoint it originally read.
	*agent = *current
	return ctrl.Result{}, false, nil
}

// withdrawHelmMaintenance ends a request that never reached Held: the Operator
// has no record of it, its record is still Requested or Held without a grant
// that its status showed, or the record is that of an earlier Released
// handoff. CetiAdmin never had Helm write access for it, so
// there is nothing to restore. Once the prior Helm writer of the release has
// finished and the Agent's workloads are stopped, the Operator removes its
// startup markers and its record, and the Agent stays suspended until a normal
// resume.
func (r *AgentReconciler) withdrawHelmMaintenance(ctx context.Context, agent, current *api.Agent, object *corev1.ConfigMap, record *helmMaintenanceRecord, request api.HelmMaintenanceRequest) (ctrl.Result, bool, error) {
	namespace := &corev1.Namespace{}
	key := client.ObjectKey{Name: instanceNamespace(current.Name)}
	requests := []string{request.RequestID}
	if record != nil {
		key.Name = record.Target.Namespace.Name
		requests = append(requests, record.Request.RequestID, record.PreviousRequestID)
	}
	if err := r.customReader().Get(ctx, key, namespace); err != nil {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceNamespaceUnavailable", err)
	}
	if record != nil && !identityMatches(record.Target.Namespace, namespace) {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceNamespaceUnavailable", nil)
	}
	// Without a record, the namespace must still belong to this Agent before
	// the withdrawal changes anything, as the ordinary reconciliation requires
	// of it: a namespace that was created again under the same name may hold
	// the workloads of another owner.
	if record == nil {
		if err := r.validateConnectionsMCPBrokerNamespaceOwner(ctx, namespace, current); err != nil {
			return r.maintenanceBlocked(ctx, current, request, "MaintenanceNamespaceUnavailable", err)
		}
	}
	markers := []string{cetiadmin.MaintenanceAgentName, cetiadmin.MaintenanceAgentUID, cetiadmin.MaintenanceRequestID}
	marked := slices.ContainsFunc(markers, func(marker string) bool { return namespace.Annotations[marker] != "" })
	// Only this Agent's markers of these requests are removed.
	if marked && (namespace.Annotations[cetiadmin.MaintenanceAgentName] != current.Name || namespace.Annotations[cetiadmin.MaintenanceAgentUID] != string(current.UID) ||
		namespace.Annotations[cetiadmin.MaintenanceRequestID] == "" || !slices.Contains(requests, namespace.Annotations[cetiadmin.MaintenanceRequestID])) {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceStartupFenceUnconfirmed", nil)
	}
	// The record and markers of an earlier Released handoff that has not
	// resumed keep its fence until its release and the live objects verify:
	// stopped workloads do not show that either still matches.
	if record != nil && record.Phase == api.HelmMaintenancePhaseReleased && !record.Resumed && record.Request.RequestID != request.RequestID {
		if err := r.maintenanceReleaseVerified(ctx, record); err != nil {
			return r.maintenanceBlocked(ctx, current, request, "MaintenancePreviousReleaseUnconfirmed", err)
		}
	}
	// An Operator write of the release that has not finished could restore
	// replicas or create a hook once the startup block is gone. The Operator
	// confirms that the prior writer finished before it reads the stop below,
	// so that this read shows every write of that writer.
	writerErr := r.withdrawalQuiescent(ctx, current, namespace.Name, record)
	// That confirmation claims the settlement of a failed or pending revision
	// for this Pod, which a handoff holds through Held. A withdrawal grants
	// nothing, so it gives the claim up again wherever it ends, and the next
	// pass claims it again.
	release := helmReleaseName(current.Name)
	if record != nil {
		release = record.Target.Release
	}
	blocked := func(reason string, cause error) (ctrl.Result, bool, error) {
		return r.maintenanceBlocked(ctx, current, request, reason, errors.Join(cause, r.releaseMaintenanceSettlement(ctx, namespace.Name, release)))
	}
	// The startup markers, and the status that keeps the ordinary
	// reconciliation away, stay until the suspension holds: the Agent's
	// Gateway key is blocked, also if no maintenance stop ran before, and no
	// writer of the namespace may still request or run compute. A Gateway
	// error does not hold up the stop of the workloads.
	keyErr := r.suspendGatewayKey(ctx, current)
	if keyErr == nil && aiGatewayKeyWasIssued(current) {
		_, _, keyErr = r.maintenanceGateway(ctx, current, false)
	}
	if stopped, err := r.stopWithdrawnWorkloads(ctx, current, namespace.Name); keyErr != nil || err != nil || !stopped {
		return blocked("MaintenanceStopUnconfirmed", errors.Join(keyErr, err))
	}
	if writerErr != nil {
		return blocked("MaintenanceWriterUnconfirmed", writerErr)
	}
	if marked {
		before := namespace.DeepCopy()
		for _, marker := range markers {
			delete(namespace.Annotations, marker)
		}
		if err := r.Patch(ctx, namespace, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			return blocked("MaintenanceWithdrawalUnconfirmed", err)
		}
	}
	// The record of a resumed handoff proves that its release completed. A
	// later request that reuses its ID keeps the revision of its status, which
	// without the record would block the Agent for good, so that record goes
	// only once the status is clear. An Operator that stops between the two
	// finds a resumed record without a status, which it completes again.
	resumed := record != nil && record.Resumed
	if object != nil && !resumed {
		if err := r.Delete(ctx, object, client.Preconditions{UID: &object.UID, ResourceVersion: &object.ResourceVersion}); err != nil && !apierrors.IsNotFound(err) {
			return blocked("MaintenanceWithdrawalUnconfirmed", err)
		}
	}
	if err := r.releaseMaintenanceSettlement(ctx, namespace.Name, release); err != nil {
		return r.maintenanceBlocked(ctx, current, request, "MaintenanceWithdrawalUnconfirmed", err)
	}
	result, handled, err := r.completeHelmMaintenance(ctx, agent, current)
	if err != nil || handled || object == nil || !resumed {
		return result, handled, err
	}
	if err := r.Delete(ctx, object, client.Preconditions{UID: &object.UID, ResourceVersion: &object.ResourceVersion}); err != nil && !apierrors.IsNotFound(err) {
		return ctrl.Result{}, true, err
	}
	return result, handled, nil
}

// withdrawalQuiescent confirms that the prior Operator writer of the release
// finished. It asks the Helm writer itself, not the record of a handoff: after
// a resume, the ordinary reconciliation writes the release again.
func (r *AgentReconciler) withdrawalQuiescent(ctx context.Context, agent *api.Agent, namespace string, record *helmMaintenanceRecord) error {
	coordinator, ok := r.HelmClient.(helmMaintenanceQuiescence)
	if !ok || coordinator == nil {
		return fmt.Errorf("Helm maintenance requires positive confirmation that the previous Operator writer has finished")
	}
	release := helmReleaseName(agent.Name)
	if record != nil {
		release = record.Target.Release
	}
	return coordinator.MaintenanceQuiescent(ctx, namespace, release)
}

// stopWithdrawnWorkloads sets the replicas of the Agent's StatefulSets and
// Deployments in the namespace to zero, as its suspension does, and reports
// whether the existing stopped-writer checks hold: no workload, ReplicaSet,
// Job, or CronJob there requests or runs compute. It attempts every stop that
// it may make, also after a workload that it may not stop or a failed patch,
// and leaves a workload that the Agent does not own as it is. A pass that
// changes replicas, or finds such a workload, reports false, so that the next
// pass confirms the stop with a fresh read.
func (r *AgentReconciler) stopWithdrawnWorkloads(ctx context.Context, agent *api.Agent, namespace string) (bool, error) {
	sets, deployments := &appsv1.StatefulSetList{}, &appsv1.DeploymentList{}
	for _, list := range []client.ObjectList{sets, deployments} {
		if err := r.customReader().List(ctx, list, client.InNamespace(namespace)); err != nil {
			return false, err
		}
	}
	var workloads []client.Object
	for i := range sets.Items {
		workloads = append(workloads, &sets.Items[i])
	}
	for i := range deployments.Items {
		workloads = append(workloads, &deployments.Items[i])
	}
	changed := false
	var failures []error
	for _, object := range workloads {
		before := object.DeepCopyObject().(client.Object)
		switch workload := object.(type) {
		case *appsv1.StatefulSet:
			if workload.Spec.Replicas != nil && *workload.Spec.Replicas == 0 {
				continue
			}
			workload.Spec.Replicas = ptr.To[int32](0)
			if workload.Spec.PersistentVolumeClaimRetentionPolicy == nil {
				workload.Spec.PersistentVolumeClaimRetentionPolicy = &appsv1.StatefulSetPersistentVolumeClaimRetentionPolicy{WhenDeleted: appsv1.RetainPersistentVolumeClaimRetentionPolicyType}
			}
			workload.Spec.PersistentVolumeClaimRetentionPolicy.WhenScaled = appsv1.RetainPersistentVolumeClaimRetentionPolicyType
		case *appsv1.Deployment:
			if workload.Spec.Replicas != nil && *workload.Spec.Replicas == 0 {
				continue
			}
			workload.Spec.Replicas = ptr.To[int32](0)
		}
		if !attributableRuntimeObject(object, agent, helmReleaseName(agent.Name)) {
			failures = append(failures, fmt.Errorf("the workload %s, which the Agent does not own, requests replicas", object.GetName()))
			continue
		}
		if err := r.Patch(ctx, object, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			failures = append(failures, err)
			continue
		}
		changed = true
	}
	if changed || len(failures) > 0 {
		return false, errors.Join(failures...)
	}
	return maintenanceWritersStopped(ctx, r.customReader(), namespace)
}

func maintenanceReleaseSettled(rel *release.Release, target cetiadmin.TargetIdentity) bool {
	return rel != nil && rel.Name == target.Release && rel.Namespace == target.Namespace.Name && rel.Version > 0 && rel.Info != nil &&
		(rel.Info.Status == release.StatusDeployed || rel.Info.Status == release.StatusFailed)
}

func maintenanceReleaseCanBeHeld(rel *release.Release, target cetiadmin.TargetIdentity) bool {
	if maintenanceReleaseSettled(rel, target) {
		return true
	}
	return rel != nil && rel.Name == target.Release && rel.Namespace == target.Namespace.Name && rel.Version > 0 && rel.Info != nil && rel.Info.Status.IsPending()
}

func (r *AgentReconciler) maintenanceHandoffManifest(ctx context.Context, rel *release.Release, target cetiadmin.TargetIdentity) (*helmMaintenanceRestoration, error) {
	objects, err := maintenanceManifest(rel.Manifest, target.Namespace.Name)
	if err != nil || len(objects) == 0 {
		return nil, fmt.Errorf("Helm release has no supported manifest")
	}
	restoration := &helmMaintenanceRestoration{Revision: rel.Version, ManifestHash: maintenanceManifestHash(rel.Manifest)}
	for i := range objects {
		wanted := &objects[i]
		ref, bound := maintenanceResource(target, wanted)
		actual := &metav1.PartialObjectMetadata{TypeMeta: metav1.TypeMeta{APIVersion: wanted.GetAPIVersion(), Kind: wanted.GetKind()}}
		err := r.customReader().Get(ctx, client.ObjectKeyFromObject(wanted), actual)
		if apierrors.IsNotFound(err) {
			if rel.Info.Status == release.StatusPendingInstall && maintenanceRestorableObject(wanted, false) {
				restoration.Objects = append(restoration.Objects, helmMaintenanceRestoreObject{ManagedResource: cetiadmin.ManagedResource{
					APIVersion: wanted.GetAPIVersion(), Kind: wanted.GetKind(), ObjectIdentity: cetiadmin.ObjectIdentity{Name: wanted.GetName(), Namespace: wanted.GetNamespace()}}, PreviousUID: ref.UID})
			} else if bound {
				return nil, fmt.Errorf("Helm maintenance bound object is missing and cannot be restored")
			}
			continue
		}
		if err != nil {
			return nil, err
		}
		if !bound || !identityMatches(ref.ObjectIdentity, actual) {
			return nil, fmt.Errorf("Helm maintenance manifest contains an existing unbound or replaced object")
		}
	}
	if len(restoration.Objects) == 0 {
		restoration = nil
	}
	probe := &helmMaintenanceRecord{Target: target, Restoration: restoration}
	if err := r.maintenanceRestorationIdentities(ctx, nil, probe, false); err != nil {
		return nil, err
	}
	return restoration, nil
}

func (r *AgentReconciler) maintenanceBoundManifest(ctx context.Context, rel *release.Release, target cetiadmin.TargetIdentity) error {
	if err := r.maintenanceResourceIdentities(ctx, target); err != nil {
		return err
	}
	objects, err := maintenanceManifest(rel.Manifest, target.Namespace.Name)
	if err != nil || len(objects) == 0 {
		return fmt.Errorf("Helm release has no supported bound manifest")
	}
	for i := range objects {
		ref, ok := maintenanceResource(target, &objects[i])
		if !ok {
			return fmt.Errorf("Helm manifest contains an unbound object")
		}
		actual := &metav1.PartialObjectMetadata{TypeMeta: metav1.TypeMeta{APIVersion: ref.APIVersion, Kind: ref.Kind}}
		if err := r.customReader().Get(ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, actual); err != nil {
			return err
		}
		if !identityMatches(ref.ObjectIdentity, actual) {
			return fmt.Errorf("Helm manifest object UID changed")
		}
	}
	return nil
}

func maintenanceManifestHash(manifest string) string {
	hash := sha256.Sum256([]byte(manifest))
	return hex.EncodeToString(hash[:])
}

func maintenanceRestorableKind(version, kind string) bool {
	return version == "v1" && kind == "ConfigMap" || version == "apps/v1" && (kind == "StatefulSet" || kind == "Deployment")
}

func maintenanceRestorableObject(object *unstructured.Unstructured, stopped bool) bool {
	if !maintenanceRestorableKind(object.GetAPIVersion(), object.GetKind()) || object.GetNamespace() == "" ||
		object.GetName() == "" || object.GetGenerateName() != "" || object.GetAnnotations()["helm.sh/hook"] != "" {
		return false
	}
	if object.GetKind() == "ConfigMap" {
		return object.Object["immutable"] == nil || object.Object["immutable"] == false
	}
	if !stopped {
		return true
	}
	replicas, found, err := unstructured.NestedInt64(object.Object, "spec", "replicas")
	return err == nil && found && replicas == 0
}

func validMaintenanceRestoration(record *helmMaintenanceRecord) error {
	restoration := record.Restoration
	if restoration == nil {
		return nil
	}
	digest, err := hex.DecodeString(restoration.ManifestHash)
	if err != nil || len(digest) != sha256.Size || restoration.Revision < 1 || int64(restoration.Revision) != record.Request.ExpectedRevision ||
		(record.ApplyRevision != 0 && record.ApplyRevision != restoration.Revision) || len(restoration.Objects) == 0 || len(restoration.Objects) > 256 {
		return fmt.Errorf("Helm maintenance restoration checkpoint is invalid")
	}
	seen := map[string]bool{}
	for _, ref := range restoration.Objects {
		key := ref.APIVersion + "/" + ref.Kind + "/" + ref.Name
		if !maintenanceRestorableKind(ref.APIVersion, ref.Kind) || ref.Name == "" || ref.Namespace != record.Target.Namespace.Name || ref.CreationID != "" || seen[key] ||
			(ref.UID != "" && ref.UID == ref.PreviousUID) {
			return fmt.Errorf("Helm maintenance restoration identity is invalid")
		}
		seen[key] = true
	}
	return nil
}

func maintenanceRestoreIdentity(record *helmMaintenanceRecord, version, kind, namespace, name string) *helmMaintenanceRestoreObject {
	if record.Restoration != nil {
		for i := range record.Restoration.Objects {
			ref := &record.Restoration.Objects[i]
			if ref.APIVersion == version && ref.Kind == kind && ref.Namespace == namespace && ref.Name == name {
				return ref
			}
		}
	}
	return nil
}

func (r *AgentReconciler) maintenanceRestorationIdentities(ctx context.Context, agent *api.Agent, record *helmMaintenanceRecord, allowCreated bool) error {
	for _, ref := range record.Target.Resources {
		restore := maintenanceRestoreIdentity(record, ref.APIVersion, ref.Kind, ref.Namespace, ref.Name)
		if restore != nil && restore.UID == "" && restore.PreviousUID == ref.UID {
			continue // Its recorded absence is checked below, never a name adoption.
		}
		actual := &metav1.PartialObjectMetadata{TypeMeta: metav1.TypeMeta{APIVersion: ref.APIVersion, Kind: ref.Kind}}
		if err := r.customReader().Get(ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, actual); err != nil {
			return err
		}
		if !identityMatches(ref.ObjectIdentity, actual) {
			return fmt.Errorf("Helm maintenance bound object UID changed")
		}
	}
	if record.Restoration == nil {
		return nil
	}
	for _, ref := range record.Restoration.Objects {
		actual := &unstructured.Unstructured{}
		actual.SetAPIVersion(ref.APIVersion)
		actual.SetKind(ref.Kind)
		err := r.customReader().Get(ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, actual)
		if apierrors.IsNotFound(err) && ref.UID == "" {
			continue
		}
		if err != nil {
			return err
		}
		if ref.UID != "" {
			if !identityMatches(ref.ObjectIdentity, actual) {
				return fmt.Errorf("Helm maintenance restored object UID changed")
			}
			continue
		}
		// Before the durable grant there must still be no object. After it,
		// namespace admission permits only this coordinated Operator creation.
		if !allowCreated || !maintenanceCreatedRestorationMatches(actual, ref, agent, record) {
			return fmt.Errorf("Helm maintenance cannot adopt an existing restoration name")
		}
	}
	return nil
}

func maintenanceCreatedRestorationMatches(actual *unstructured.Unstructured, ref helmMaintenanceRestoreObject, agent *api.Agent, record *helmMaintenanceRecord) bool {
	return record.Restoration != nil && record.Phase == api.HelmMaintenancePhaseReapplying && record.ApplyRevision == record.Restoration.Revision &&
		actual.GetName() == ref.Name && actual.GetNamespace() == ref.Namespace && actual.GetAPIVersion() == ref.APIVersion && actual.GetKind() == ref.Kind &&
		actual.GetUID() != "" && actual.GetUID() != ref.PreviousUID && maintenanceRestoredObjectBindable(actual, agent, record)
}

// maintenanceRestoredObjectBindable checks an object that the restoration
// created before the readback binds its UID: a stopped object of a restorable
// kind, which Helm owns for the release and which has no owner or the Agent
// among its owners. The dry run of each create of the restoration applies the
// same check to the object that Kubernetes admits, so that admission cannot
// give the object, for example, another owner after the revision was recorded.
func maintenanceRestoredObjectBindable(actual *unstructured.Unstructured, agent *api.Agent, record *helmMaintenanceRecord) bool {
	return agent != nil && actual.GetDeletionTimestamp() == nil && maintenanceRestorableObject(actual, true) &&
		actual.GetLabels()["app.kubernetes.io/managed-by"] == "Helm" && actual.GetAnnotations()["meta.helm.sh/release-name"] == record.Target.Release &&
		actual.GetAnnotations()["meta.helm.sh/release-namespace"] == record.Target.Namespace.Name &&
		(len(actual.GetOwnerReferences()) == 0 || hasAgentOwner(actual, agent))
}

func (r *AgentReconciler) maintenanceRestorationManifest(ctx context.Context, agent *api.Agent, rel *release.Release, record *helmMaintenanceRecord) error {
	if record.Restoration == nil {
		return r.maintenanceBoundManifest(ctx, rel, record.Target)
	}
	if record.ApplyRevision != 0 {
		return r.maintenanceRestorationIdentities(ctx, agent, record, true)
	}
	if rel.Version != record.Restoration.Revision || maintenanceManifestHash(rel.Manifest) != record.Restoration.ManifestHash {
		return fmt.Errorf("pending-install restoration requires the original repaired manifest and revision")
	}
	objects, err := maintenanceManifest(rel.Manifest, record.Target.Namespace.Name)
	if err != nil || len(objects) == 0 {
		return fmt.Errorf("Helm restoration manifest cannot be read")
	}
	for i := range objects {
		object := &objects[i]
		if restore := maintenanceRestoreIdentity(record, object.GetAPIVersion(), object.GetKind(), object.GetNamespace(), object.GetName()); restore != nil {
			if !maintenanceRestorableObject(object, false) || object.GetUID() != "" || object.GetResourceVersion() != "" {
				return fmt.Errorf("Helm restoration contains a non-restorable original object")
			}
		} else if _, bound := maintenanceResource(record.Target, object); !bound {
			return fmt.Errorf("Helm manifest contains an unbound non-restorable object")
		}
	}
	return r.maintenanceRestorationIdentities(ctx, agent, record, false)
}

func (r *AgentReconciler) recordMaintenanceRestoredUIDs(ctx context.Context, agent *api.Agent, checkpoint *corev1.ConfigMap, record *helmMaintenanceRecord) error {
	if record.Restoration == nil {
		return nil
	}
	if err := r.maintenanceGuard(ctx, agent, record); err != nil {
		return err
	}
	if err := r.maintenanceRestorationIdentities(ctx, agent, record, true); err != nil {
		return err
	}
	changed := false
	for i := range record.Restoration.Objects {
		ref := &record.Restoration.Objects[i]
		if ref.UID != "" {
			continue
		}
		actual := &unstructured.Unstructured{}
		actual.SetAPIVersion(ref.APIVersion)
		actual.SetKind(ref.Kind)
		if err := r.customReader().Get(ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, actual); err != nil {
			return err
		}
		if !maintenanceCreatedRestorationMatches(actual, *ref, agent, record) {
			return fmt.Errorf("restored object has no current attributable API UID")
		}
		ref.UID = actual.GetUID()
		record.Target.Resources = slices.DeleteFunc(record.Target.Resources, func(old cetiadmin.ManagedResource) bool {
			return old.APIVersion == ref.APIVersion && old.Kind == ref.Kind && old.Name == ref.Name && old.Namespace == ref.Namespace
		})
		record.Target.Resources = append(record.Target.Resources, ref.ManagedResource)
		changed = true
	}
	if !changed {
		return nil
	}
	sort.Slice(record.Target.Resources, func(i, j int) bool {
		a, b := record.Target.Resources[i], record.Target.Resources[j]
		return a.APIVersion+"/"+a.Kind+"/"+a.Name < b.APIVersion+"/"+b.Kind+"/"+b.Name
	})
	return r.saveMaintenance(ctx, agent, checkpoint, record)
}

func (r *AgentReconciler) maintenanceResourceIdentities(ctx context.Context, target cetiadmin.TargetIdentity) error {
	for _, ref := range target.Resources {
		actual := &metav1.PartialObjectMetadata{TypeMeta: metav1.TypeMeta{APIVersion: ref.APIVersion, Kind: ref.Kind}}
		if err := r.customReader().Get(ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, actual); err != nil {
			return err
		}
		if !identityMatches(ref.ObjectIdentity, actual) {
			return fmt.Errorf("Helm maintenance bound object UID changed")
		}
	}
	return nil
}

func (r *AgentReconciler) stopMaintenanceTarget(ctx context.Context, agent *api.Agent, record *helmMaintenanceRecord) error {
	if err := r.maintenanceGuard(ctx, agent, record); err != nil {
		return err
	}
	// Compute stop remains independent of the Gateway's availability.
	keyErr := r.suspendGatewayKey(ctx, agent)
	if keyErr == nil && aiGatewayKeyWasIssued(agent) {
		_, _, keyErr = r.maintenanceGateway(ctx, agent, false)
	}
	var failures []error
	for _, ref := range record.Target.Resources {
		var object client.Object
		switch {
		case ref.APIVersion == "apps/v1" && ref.Kind == "StatefulSet":
			object = &appsv1.StatefulSet{}
		case ref.APIVersion == "apps/v1" && ref.Kind == "Deployment":
			object = &appsv1.Deployment{}
		default:
			continue
		}
		if err := r.customReader().Get(ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, object); apierrors.IsNotFound(err) {
			// Absence is a stop observation, not permission to replace the UID.
			// Only the pending-install manifest inventory below may permit restore.
			continue
		} else if err != nil {
			failures = append(failures, err)
			continue
		}
		if !identityMatches(ref.ObjectIdentity, object) || !attributableRuntimeObject(object, agent, record.Target.Release) {
			failures = append(failures, fmt.Errorf("Helm maintenance writer ownership changed"))
			continue
		}
		before := object.DeepCopyObject().(client.Object)
		switch workload := object.(type) {
		case *appsv1.StatefulSet:
			workload.Spec.Replicas = ptr.To[int32](0)
			if workload.Spec.PersistentVolumeClaimRetentionPolicy == nil {
				workload.Spec.PersistentVolumeClaimRetentionPolicy = &appsv1.StatefulSetPersistentVolumeClaimRetentionPolicy{WhenDeleted: appsv1.RetainPersistentVolumeClaimRetentionPolicyType}
			}
			workload.Spec.PersistentVolumeClaimRetentionPolicy.WhenScaled = appsv1.RetainPersistentVolumeClaimRetentionPolicyType
		case *appsv1.Deployment:
			workload.Spec.Replicas = ptr.To[int32](0)
		}
		if !reflect.DeepEqual(before, object) {
			if err := r.maintenanceGuard(ctx, agent, record); err != nil {
				failures = append(failures, err)
				break
			}
			failures = append(failures, r.Patch(ctx, object, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})))
		}
	}
	if agent.Spec.Agent.Type == api.AgentTypeCustom {
		failures = append(failures, r.removeCustomPlatformRoute(ctx, agent))
		_, completion, err := r.readCustomCompletion(ctx, agent)
		if err == nil && completion != nil && completion.Outcome == CustomApplyUnknown {
			err = fmt.Errorf("Custom apply outcome is unknown")
		} else if err == nil {
			err = r.retryCustomCompletion(ctx, agent)
		}
		failures = append(failures, err)
		if provider, ok := r.CustomBindings.(*KubernetesCustomBindings); ok && provider != nil {
			_, operation, err := provider.readOperation(ctx, agent)
			if apierrors.IsNotFound(err) {
				err = nil
			} else if err == nil && !operation.Finished {
				err = fmt.Errorf("Custom apply still owns storage coordination")
			}
			failures = append(failures, err)
		} else {
			failures = append(failures, fmt.Errorf("Custom maintenance coordination owner is unavailable"))
		}
	} else {
		failures = append(failures, r.removeRegistryBuiltinRoute(ctx, agent))
	}
	failures = append(failures, r.removeRegistryCredentials(ctx, agent))
	agent.Status.AccessURL, agent.Status.Phase, agent.Status.ObservedGeneration = "", api.PhaseSuspended, 0
	for _, condition := range []string{api.ConditionReady, api.ConditionPodReady, api.ConditionIngressReady} {
		setCondition(&agent.Status.Conditions, condition, metav1.ConditionFalse, "HelmMaintenance", "Stopped for the current Helm maintenance request")
	}
	return errors.Join(append(failures, keyErr)...)
}

// A native rollback may restore replica intent while the namespace remains
// fenced. Held observation checks actual compute, not that historical intent.
func maintenanceComputeStopped(ctx context.Context, reader client.Reader, namespace string) (bool, error) {
	pods, sets, deployments, replicas, jobs, daemons := &corev1.PodList{}, &appsv1.StatefulSetList{}, &appsv1.DeploymentList{}, &appsv1.ReplicaSetList{}, &batchv1.JobList{}, &appsv1.DaemonSetList{}
	for _, list := range []client.ObjectList{pods, sets, deployments, replicas, jobs, daemons} {
		if err := reader.List(ctx, list, client.InNamespace(namespace)); err != nil {
			return false, err
		}
	}
	for i := range pods.Items {
		if !maintenancePodStopped(&pods.Items[i]) {
			return false, nil
		}
	}
	for _, set := range sets.Items {
		if set.DeletionTimestamp != nil || set.Status.Replicas != 0 || set.Status.CurrentReplicas != 0 || set.Status.ReadyReplicas != 0 || set.Status.UpdatedReplicas != 0 {
			return false, nil
		}
	}
	for _, deploy := range deployments.Items {
		if deploy.DeletionTimestamp != nil || deploy.Status.Replicas != 0 || deploy.Status.ReadyReplicas != 0 || deploy.Status.AvailableReplicas != 0 || deploy.Status.UpdatedReplicas != 0 {
			return false, nil
		}
	}
	for _, set := range replicas.Items {
		if set.DeletionTimestamp != nil || set.Status.Replicas != 0 || set.Status.ReadyReplicas != 0 || set.Status.AvailableReplicas != 0 {
			return false, nil
		}
	}
	for _, job := range jobs.Items {
		if job.DeletionTimestamp != nil || job.Status.Active != 0 || !maintenanceJobTerminal(&job) {
			return false, nil
		}
	}
	return len(daemons.Items) == 0, nil
}

func (r *AgentReconciler) reapplyHelmMaintenance(ctx context.Context, agent *api.Agent, object *corev1.ConfigMap, record *helmMaintenanceRecord, backend helmMaintenanceClient) (ctrl.Result, bool, error) {
	request := record.Request
	if record.Phase != api.HelmMaintenancePhaseReleased {
		if err := r.stopMaintenanceTarget(ctx, agent, record); err != nil {
			return r.maintenanceBlocked(ctx, agent, request, "MaintenanceStopUnconfirmed", err)
		}
	}
	// Held confirmed that the writer of the held revision had ended. When
	// CetiAdmin did not mark that revision failed, the Operator does, under the
	// writer lock of the release, before the preparation, which rejects a
	// pending revision of a Custom release. It first repeats the ownership and
	// writer checks that precede the reapply.
	if record.ApplyRevision == 0 && record.Phase == api.HelmMaintenancePhaseReapplying {
		rel, err := backend.CurrentRelease(ctx, record.Target.Namespace.Name, record.Target.Release)
		if err == nil && maintenanceReleaseCanBeHeld(rel, record.Target) && rel.Info.Status.IsPending() && int64(rel.Version) == request.ExpectedRevision {
			if err := r.maintenanceRestorationManifest(ctx, agent, rel, record); err != nil {
				return r.maintenanceBlocked(ctx, agent, request, "MaintenanceManifestUnbound", err)
			}
			if err := maintenanceHooksStopped(ctx, r.customReader(), rel, record.Target); err != nil {
				return r.maintenanceBlocked(ctx, agent, request, "MaintenanceHookUnconfirmed", err)
			}
			if stopped, err := maintenanceWritersStopped(ctx, r.customReader(), record.Target.Namespace.Name); err != nil || !stopped {
				return r.maintenanceBlocked(ctx, agent, request, "MaintenanceWriterUnconfirmed", err)
			}
			if err := r.maintenanceGuard(ctx, agent, record); err != nil {
				return r.maintenanceBlocked(ctx, agent, request, "MaintenanceIntentChanged", err)
			}
			repair, ok := backend.(helmMaintenanceRepair)
			if !ok {
				return r.maintenanceBlocked(ctx, agent, request, "MaintenanceOperationUnknown", nil)
			}
			if err := repair.RepairHeldRevision(ctx, record.Target.Namespace.Name, record.Target.Release, rel.Version); err != nil {
				return r.maintenanceBlocked(ctx, agent, request, "MaintenanceOperationUnknown", err)
			}
		}
	}
	rel, err := backend.CurrentRelease(ctx, record.Target.Namespace.Name, record.Target.Release)
	if err != nil || !maintenanceReleaseSettled(rel, record.Target) {
		return r.maintenanceBlocked(ctx, agent, request, "MaintenanceOperationUnknown", err)
	}
	if err := r.maintenanceRestorationManifest(ctx, agent, rel, record); err != nil {
		return r.maintenanceBlocked(ctx, agent, request, "MaintenanceManifestUnbound", err)
	}
	if err := maintenanceHooksStopped(ctx, r.customReader(), rel, record.Target); err != nil {
		return r.maintenanceBlocked(ctx, agent, request, "MaintenanceHookUnconfirmed", err)
	}
	if record.ApplyRevision == 0 {
		prepared, err := r.prepareHelmMaintenance(ctx, agent, record, rel)
		if err != nil {
			return r.maintenanceBlocked(ctx, agent, request, "MaintenanceConfigurationUnavailable", err)
		}
		if record.Restoration != nil {
			if err := r.maintenanceRestorationReady(ctx, agent); err != nil {
				return r.maintenanceBlocked(ctx, agent, request, "MaintenanceRestorationAdmissionUnavailable", err)
			}
		}
		if status := agent.Status.HelmMaintenance; record.Restoration != nil &&
			(status == nil || status.Phase != api.HelmMaintenancePhaseReapplying || status.ObservedGeneration != agent.Generation || status.Revision != int64(rel.Version)) {
			// A prerequisite failure did not submit an SDK attempt. Publish the
			// current Reapplying state before admitting that first restoration.
			return r.maintenanceStatus(ctx, agent, request, api.HelmMaintenancePhaseReapplying, int64(rel.Version), "MaintenanceReapplying")
		}
		stopped, err := maintenanceWritersStopped(ctx, r.customReader(), record.Target.Namespace.Name)
		if err != nil || !stopped {
			return r.maintenanceBlocked(ctx, agent, request, "MaintenanceWriterUnconfirmed", err)
		}
		if err := r.maintenanceGuard(ctx, agent, record); err != nil {
			return r.maintenanceBlocked(ctx, agent, request, "MaintenanceIntentChanged", err)
		}
		if err := r.maintenanceQuiescent(ctx, record.Target); err != nil {
			return r.maintenanceBlocked(ctx, agent, request, "MaintenanceWriterUnconfirmed", err)
		}
		record.ApplyRevision, record.PreparedHash = rel.Version, maintenancePreparedHash(prepared)
		record.ValuesHash = maintenanceValuesHash(prepared.ChartVersion, prepared.Values)
		if err := r.saveMaintenance(ctx, agent, object, record); err != nil {
			return r.maintenanceBlocked(ctx, agent, request, "MaintenanceCheckpointUnconfirmed", err)
		}
		guard := func(ctx context.Context) error {
			if err := r.maintenanceGuard(ctx, agent, record); err != nil {
				return err
			}
			if err := r.maintenanceRestorationIdentities(ctx, agent, record, true); err != nil {
				return err
			}
			stopped, err := maintenanceComputeStopped(ctx, r.customReader(), record.Target.Namespace.Name)
			if err != nil {
				return err
			}
			if !stopped {
				return fmt.Errorf("Helm maintenance writers are not stopped")
			}
			return nil
		}
		bindable := func(object *unstructured.Unstructured) bool {
			return maintenanceRestoredObjectBindable(object, agent, record)
		}
		if err := backend.InstallOrUpgradeMaintenance(ctx, record.Target.Namespace.Name, record.Target.Release, prepared, record.ApplyRevision, guard, bindable); err != nil {
			if errors.Is(err, helm.ErrMaintenanceNotSubmitted) {
				record.ApplyRevision, record.PreparedHash, record.ValuesHash = 0, "", ""
				err = errors.Join(err, r.saveMaintenance(ctx, agent, object, record))
			}
			// The durable attempt prevents an uncertain SDK result from submitting
			// a second revision. A later pass can only recognize its actual result.
			return r.maintenanceBlocked(ctx, agent, request, "MaintenanceApplyUnconfirmed", err)
		}
		rel, err = backend.CurrentRelease(ctx, record.Target.Namespace.Name, record.Target.Release)
		if err != nil {
			return r.maintenanceBlocked(ctx, agent, request, "MaintenanceApplyUnconfirmed", err)
		}
	}
	// Once an attempt was submitted, its release is checked against what the
	// attempt submitted, not against a new rendering: a newer Operator may
	// render other values, which the ordinary reconciliation applies after the
	// resume.
	if !maintenanceSubmittedRelease(rel, record) {
		return r.maintenanceBlocked(ctx, agent, request, "MaintenanceApplyUnconfirmed", nil)
	}
	if err := r.recordMaintenanceRestoredUIDs(ctx, agent, object, record); err != nil {
		return r.maintenanceBlocked(ctx, agent, request, "MaintenanceRestorationReadbackUnconfirmed", err)
	}
	applied, err := r.maintenanceApplied(ctx, rel, record.Target)
	if err != nil {
		return r.maintenanceBlocked(ctx, agent, request, "MaintenanceReadbackUnavailable", err)
	}
	if !applied {
		return r.maintenanceStatus(ctx, agent, request, api.HelmMaintenancePhaseReapplying, int64(rel.Version), "MaintenanceReadbackPending")
	}
	if err := r.maintenanceGuard(ctx, agent, record); err != nil {
		return r.maintenanceBlocked(ctx, agent, request, "MaintenanceIntentChanged", err)
	}
	record.Phase, record.AppliedRevision, record.ReleasedGeneration = api.HelmMaintenancePhaseReleased, rel.Version, agent.Generation
	if err := r.saveMaintenance(ctx, agent, object, record); err != nil {
		return r.maintenanceBlocked(ctx, agent, request, "MaintenanceCheckpointUnconfirmed", err)
	}
	return r.maintenanceStatus(ctx, agent, request, api.HelmMaintenancePhaseReleased, int64(rel.Version), "MaintenanceReleased")
}

// maintenanceSubmittedRelease reports the release that the recorded attempt
// submitted: the deployed revision after the one that it read, with the chart
// version and values of the attempt.
func maintenanceSubmittedRelease(rel *release.Release, record *helmMaintenanceRecord) bool {
	return maintenanceReleaseSettled(rel, record.Target) && rel.Info.Status == release.StatusDeployed && rel.Version == record.ApplyRevision+1 &&
		rel.Chart != nil && rel.Chart.Metadata != nil && record.ValuesHash != "" && record.ValuesHash == maintenanceValuesHash(rel.Chart.Metadata.Version, rel.Config)
}

func maintenancePreparedHash(prepared *helm.PreparedRelease) string {
	raw, err := json.Marshal([]any{prepared.ChartVersion, prepared.CacheKey(), prepared.Values})
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

func maintenanceValuesHash(version string, values map[string]any) string {
	raw, err := json.Marshal([]any{version, values})
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

func (r *AgentReconciler) maintenanceApplied(ctx context.Context, rel *release.Release, target cetiadmin.TargetIdentity) (bool, error) {
	if err := r.maintenanceBoundManifest(ctx, rel, target); err != nil {
		return false, err
	}
	objects, err := maintenanceManifest(rel.Manifest, target.Namespace.Name)
	if err != nil {
		return false, err
	}
	for i := range objects {
		if applied, err := r.maintenanceObjectApplied(ctx, &objects[i], target); err != nil || !applied {
			return false, err
		}
	}
	return maintenanceWritersStopped(ctx, r.customReader(), target.Namespace.Name)
}

// maintenanceObjectApplied compares an object of a release with its live
// object, as the readback of the restoration does.
func (r *AgentReconciler) maintenanceObjectApplied(ctx context.Context, want *unstructured.Unstructured, target cetiadmin.TargetIdentity) (bool, error) {
	// Native credentials are validated by their capability owners. Neither
	// their plaintext nor the Helm Secret payload enters the checkpoint.
	if want.GetKind() == "Secret" {
		return true, nil
	}
	if typed, err := r.Scheme.New(want.GroupVersionKind()); err == nil {
		// Typed serialization normalizes quantities (8000m == 8) and
		// omitted zero values just as the API does, without discarding fields.
		if err := runtime.DefaultUnstructuredConverter.FromUnstructured(want.Object, typed); err != nil {
			return false, fmt.Errorf("maintenance desired object cannot be decoded")
		}
		normalized, err := runtime.DefaultUnstructuredConverter.ToUnstructured(typed)
		if err != nil {
			return false, err
		}
		want.Object = normalized
	}
	actual := &unstructured.Unstructured{}
	actual.SetGroupVersionKind(want.GroupVersionKind())
	if err := r.customReader().Get(ctx, client.ObjectKeyFromObject(want), actual); err != nil {
		return false, err
	}
	ref, _ := maintenanceResource(target, want)
	if !identityMatches(ref.ObjectIdentity, actual) {
		return false, fmt.Errorf("Helm maintenance object identity changed during readback")
	}
	return helm.ReleaseObjectMatches(want, actual), nil
}

// maintenanceLiveObjects checks before Held that the restoration can bring the
// live objects to the planned release. It writes only workloads, ConfigMaps,
// and Services, and its readback compares the other objects too, so these must
// already match; and Kubernetes must accept its writes of the others, which
// the update of Helm patches from their version in the baseline manifest.
func (r *AgentReconciler) maintenanceLiveObjects(ctx context.Context, manifest, baseline string, target cetiadmin.TargetIdentity) error {
	objects, err := maintenanceManifest(manifest, target.Namespace.Name)
	if err != nil {
		return err
	}
	previous, err := maintenanceManifest(baseline, target.Namespace.Name)
	if err != nil {
		return err
	}
	identity := func(object *unstructured.Unstructured) string {
		return object.GetAPIVersion() + "/" + object.GetKind() + "/" + object.GetNamespace() + "/" + object.GetName()
	}
	originals := make(map[string]*unstructured.Unstructured, len(previous))
	for i := range previous {
		originals[identity(&previous[i])] = &previous[i]
	}
	for i := range objects {
		object := &objects[i]
		if helm.MaintenanceWrites(object.GetAPIVersion(), object.GetKind()) {
			// Helm patches an object that its baseline lacks from the planned
			// version.
			original := originals[identity(object)]
			if original == nil {
				original = object
			}
			if err := r.maintenanceObjectWritable(ctx, object, original); err != nil {
				return err
			}
			continue
		}
		if applied, err := r.maintenanceObjectApplied(ctx, object, target); err != nil {
			return err
		} else if !applied {
			return fmt.Errorf("the live %s %s differs from the planned release, which the restoration does not write", object.GetKind(), object.GetName())
		}
	}
	return nil
}

// maintenanceObjectWritable checks that Kubernetes accepts the write of an
// object that the restoration writes, which would otherwise fail after Held.
// It checks the fields that Kubernetes does not let a write change: the data
// of an immutable ConfigMap; the selector, Service name, claim templates, and
// Pod management policy of a StatefulSet; the selector of a Deployment; and
// the cluster IPs of a Service. Then it sends the write as a dry run.
// original is the version that the update of Helm patches from.
func (r *AgentReconciler) maintenanceObjectWritable(ctx context.Context, want, original *unstructured.Unstructured) error {
	gvk := want.GroupVersionKind()
	planned := want.Object
	if typed, err := r.Scheme.New(gvk); err == nil {
		// As the readback, compare the typed form, which normalizes
		// quantities and omitted zero values as the API does.
		if err := runtime.DefaultUnstructuredConverter.FromUnstructured(want.Object, typed); err != nil {
			return fmt.Errorf("maintenance desired object cannot be decoded")
		}
		if planned, err = runtime.DefaultUnstructuredConverter.ToUnstructured(typed); err != nil {
			return err
		}
	}
	live := &unstructured.Unstructured{}
	live.SetGroupVersionKind(gvk)
	if err := r.customReader().Get(ctx, client.ObjectKeyFromObject(want), live); apierrors.IsNotFound(err) {
		return nil
	} else if err != nil {
		return err
	}
	refused := func(field string) error {
		return fmt.Errorf("the restoration would change %s of the live %s %s, which Kubernetes refuses", field, gvk.Kind, want.GetName())
	}
	var fields [][]string
	switch {
	case gvk.Group == "" && gvk.Kind == "ConfigMap":
		if err := maintenanceConfigMapWritable(original, want, live); err != nil {
			return err
		}
	case gvk.Group == "apps" && gvk.Kind == "StatefulSet":
		fields = [][]string{{"spec", "selector"}, {"spec", "serviceName"}, {"spec", "volumeClaimTemplates"}, {"spec", "podManagementPolicy"}}
	case gvk.Group == "apps" && gvk.Kind == "Deployment":
		fields = [][]string{{"spec", "selector"}}
	case gvk.Group == "" && gvk.Kind == "Service":
		fields = [][]string{{"spec", "clusterIP"}, {"spec", "clusterIPs"}}
	}
	for _, path := range fields {
		wanted, found, _ := unstructured.NestedFieldNoCopy(planned, path...)
		if !found {
			continue
		}
		current, _, _ := unstructured.NestedFieldNoCopy(live.Object, path...)
		// A list is replaced as a whole, so a live list of another length
		// changes too.
		wantedList, isList := wanted.([]any)
		currentList, _ := current.([]any)
		if !equality.Semantic.DeepDerivative(wanted, current) || (isList && len(wantedList) != len(currentList)) {
			return refused(strings.Join(path, "."))
		}
	}
	return r.maintenanceDryRun(ctx, original, want, &unstructured.Unstructured{Object: planned}, live)
}

// maintenanceDryRun sends the patch that the update of Helm sends for an
// object, a three-way strategic merge from the version that Helm patches from
// to the planned one, to the live object as a dry run. Kubernetes then checks
// the object that the patch leaves, with the fields that only the live object
// has, as it will check the write of the restoration: for example two ports of
// a Service with one name, after a merge of the ports by number, or two
// handlers of a probe. Admission can also change that object, for example a
// policy that sets the pull policy of every image, and the readback of the
// restoration would then wait for fields that the cluster never keeps, so the
// object of the dry run must match the release as the readback compares it.
// normalized is the planned object in the form that the readback compares.
// The dry run writes nothing. Admission that cannot run a dry run leaves the
// write unvalidated, and the request stays before Held, where it can be
// withdrawn.
func (r *AgentReconciler) maintenanceDryRun(ctx context.Context, original, planned, normalized, live *unstructured.Unstructured) error {
	gvk := planned.GroupVersionKind()
	typed, err := r.Scheme.New(gvk)
	if err != nil {
		return err
	}
	schema, err := strategicpatch.NewPatchMetaFromStruct(typed)
	if err != nil {
		return err
	}
	from, err := json.Marshal(original.Object)
	if err != nil {
		return err
	}
	to, err := json.Marshal(planned.Object)
	if err != nil {
		return err
	}
	current, err := json.Marshal(live.Object)
	if err != nil {
		return err
	}
	patch, err := strategicpatch.CreateThreeWayMergePatch(from, to, current, schema, true)
	if err != nil {
		return err
	}
	var fields map[string]any
	if err := json.Unmarshal(patch, &fields); err != nil {
		return err
	}
	if len(fields) == 0 {
		// Helm sends no patch that changes nothing.
		return nil
	}
	// Bound to the live object that the checks above read.
	metadata, _ := fields["metadata"].(map[string]any)
	if metadata == nil {
		metadata = map[string]any{}
	}
	metadata["resourceVersion"] = live.GetResourceVersion()
	fields["metadata"] = metadata
	if patch, err = json.Marshal(fields); err != nil {
		return err
	}
	admitted := live.DeepCopy()
	err = r.Patch(ctx, admitted, client.RawPatch(types.StrategicMergePatchType, patch), client.DryRunAll)
	switch {
	case err == nil:
	case apierrors.IsBadRequest(err) && strings.Contains(err.Error(), "does not support dry run"):
		return fmt.Errorf("%w: admission cannot run a dry run of the write to the live %s %s", errMaintenanceWriteUnvalidated, gvk.Kind, planned.GetName())
	default:
		return fmt.Errorf("the write of the restoration to the live %s %s failed its dry run: %w", gvk.Kind, planned.GetName(), err)
	}
	if !helm.ReleaseObjectMatches(normalized, admitted) {
		return fmt.Errorf("the cluster changes the write of the restoration to the live %s %s, so its readback could not finish", gvk.Kind, planned.GetName())
	}
	return nil
}

// maintenanceConfigMapWritable checks the ConfigMap that the update of Helm
// writes: the three-way strategic merge patch from the version that Helm
// patches from to the planned one, applied to the live object, which keeps the
// keys that only the live object has. Kubernetes refuses a ConfigMap whose
// data and binary data have a key in both, an invalid key, or more than its
// size; and the update of an immutable ConfigMap that changes its data, its
// binary data, or its immutability.
func maintenanceConfigMapWritable(original, planned, live *unstructured.Unstructured) error {
	from, err := json.Marshal(original.Object)
	if err != nil {
		return err
	}
	to, err := json.Marshal(planned.Object)
	if err != nil {
		return err
	}
	current, err := json.Marshal(live.Object)
	if err != nil {
		return err
	}
	schema, err := strategicpatch.NewPatchMetaFromStruct(&corev1.ConfigMap{})
	if err != nil {
		return err
	}
	patch, err := strategicpatch.CreateThreeWayMergePatch(from, to, current, schema, true)
	if err != nil {
		return err
	}
	merged, err := strategicpatch.StrategicMergePatchUsingLookupPatchMeta(current, patch, schema)
	if err != nil {
		return err
	}
	// Decoded as the API server decodes them, which tells absent data from
	// empty data.
	var before, after corev1.ConfigMap
	if err := json.Unmarshal(current, &before); err != nil {
		return err
	}
	if err := json.Unmarshal(merged, &after); err != nil {
		return err
	}
	name := planned.GetName()
	if ptr.Deref(before.Immutable, false) {
		field := ""
		switch {
		case !ptr.Deref(after.Immutable, false):
			field = "immutable"
		case !reflect.DeepEqual(after.Data, before.Data):
			field = "data"
		case !reflect.DeepEqual(after.BinaryData, before.BinaryData):
			field = "binaryData"
		}
		if field != "" {
			return fmt.Errorf("the restoration would change %s of the immutable live ConfigMap %s, which Kubernetes refuses", field, name)
		}
	}
	size := 0
	for key, value := range after.Data {
		if _, found := after.BinaryData[key]; found {
			return fmt.Errorf("the restoration would put the key %s in both data and binaryData of the live ConfigMap %s, which Kubernetes refuses", key, name)
		}
		if len(validation.IsConfigMapKey(key)) != 0 {
			return fmt.Errorf("the restoration would write the invalid key %q to the live ConfigMap %s, which Kubernetes refuses", key, name)
		}
		size += len(value)
	}
	for key, value := range after.BinaryData {
		if len(validation.IsConfigMapKey(key)) != 0 {
			return fmt.Errorf("the restoration would write the invalid key %q to the live ConfigMap %s, which Kubernetes refuses", key, name)
		}
		size += len(value)
	}
	if size > corev1.MaxSecretSize {
		return fmt.Errorf("the restoration would make the live ConfigMap %s larger than %d bytes, which Kubernetes refuses", name, corev1.MaxSecretSize)
	}
	return nil
}

func (r *AgentReconciler) resumeHelmMaintenance(ctx context.Context, agent *api.Agent, object *corev1.ConfigMap, record *helmMaintenanceRecord, backend helmMaintenanceClient) (ctrl.Result, bool, error) {
	// The resume needs the Released status of the handoff, or its
	// acknowledgement by the Operator: a check below that fails blocks the
	// status, and the same resume then retries.
	status := agent.Status.HelmMaintenance
	acknowledged := record.Resumed || record.ResumeGeneration == agent.Generation
	if record.Phase != api.HelmMaintenancePhaseReleased || record.ReleasedGeneration < 1 || agent.Generation != record.ReleasedGeneration+1 ||
		status == nil || (!acknowledged && (status.Phase != api.HelmMaintenancePhaseReleased || status.ObservedGeneration != record.ReleasedGeneration)) ||
		status.RequestID != record.Request.RequestID || record.AppliedRevision != record.ApplyRevision+1 {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceResumeIntentInvalid", nil)
	}
	if _, _, err := r.maintenanceGateway(ctx, agent, true); err != nil {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceResumeBlocked", err)
	}
	// The release must still be the one that the restoration submitted. A newer
	// Operator may render the stopped release differently; the ordinary
	// reconciliation applies its settings after the resume.
	rel, err := backend.CurrentRelease(ctx, record.Target.Namespace.Name, record.Target.Release)
	if err != nil || rel.Version != record.AppliedRevision || !maintenanceSubmittedRelease(rel, record) {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceResumeReadbackChanged", err)
	}
	if err := maintenanceHooksStopped(ctx, r.customReader(), rel, record.Target); err != nil {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceHookUnconfirmed", err)
	}
	if applied, err := r.maintenanceApplied(ctx, rel, record.Target); err != nil || !applied {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceResumeReadbackChanged", err)
	}
	if err := r.maintenanceGuard(ctx, agent, record); err != nil {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceIntentChanged", err)
	}
	if err := r.maintenanceQuiescent(ctx, record.Target); err != nil {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceWriterUnconfirmed", err)
	}
	// Persist the separately observed resume before removing the fence. A lost
	// patch reply retries current evidence; it never starts work from a timer.
	// The record of a resumed handoff drops the acknowledgement, which Resumed
	// replaces, and keeps the format that earlier Operators read.
	record.Resumed, record.ResumeGeneration = true, 0
	if err := r.saveMaintenance(ctx, agent, object, record); err != nil {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceCheckpointUnconfirmed", err)
	}
	namespace := &corev1.Namespace{}
	key := client.ObjectKey{Name: record.Target.Namespace.Name}
	if err := r.customReader().Get(ctx, key, namespace); err != nil {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceNamespaceUnavailable", err)
	}
	if !maintenanceMarkersMatch(namespace, record) {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceStartupFenceUnconfirmed", nil)
	}
	before := namespace.DeepCopy()
	for _, key := range []string{cetiadmin.MaintenanceAgentName, cetiadmin.MaintenanceAgentUID, cetiadmin.MaintenanceRequestID} {
		delete(namespace.Annotations, key)
	}
	if err := r.maintenanceGuard(ctx, agent, record); err != nil {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceIntentChanged", err)
	}
	if err := r.Patch(ctx, namespace, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceResumeFenceUnconfirmed", err)
	}
	if err := r.customReader().Get(ctx, key, namespace); err != nil {
		return ctrl.Result{}, true, err
	}
	if !identityMatches(record.Target.Namespace, namespace) || namespace.Annotations[cetiadmin.MaintenanceAgentName] != "" ||
		namespace.Annotations[cetiadmin.MaintenanceAgentUID] != "" || namespace.Annotations[cetiadmin.MaintenanceRequestID] != "" {
		return r.maintenanceBlocked(ctx, agent, record.Request, "MaintenanceResumeFenceUnconfirmed", nil)
	}
	r.customPlans.Delete(agent.Name)
	return ctrl.Result{}, false, nil
}

func (r *AgentReconciler) maintenanceGateway(ctx context.Context, agent *api.Agent, resuming bool) (*corev1.Secret, *aigateway.Key, error) {
	status := agent.Status.AIGateway
	if !r.AIGateway.Enabled || status == nil || status.KeyID == "" || status.KeySecretName != aiGatewayKeySecretName {
		return nil, nil, fmt.Errorf("maintenance requires the retained AI Gateway key binding")
	}
	secret := &corev1.Secret{}
	if err := r.customReader().Get(ctx, client.ObjectKey{Namespace: instanceNamespace(agent.Name), Name: aiGatewayKeySecretName}, secret); err != nil {
		return nil, nil, fmt.Errorf("maintenance Gateway key reference is unavailable")
	}
	value := string(secret.Data[aiGatewayKeySecretField])
	if secret.UID == "" || secret.DeletionTimestamp != nil || !hasAgentOwner(secret, agent) ||
		secret.Labels[aiGatewayAgentUIDLabel] != string(agent.UID) || !aigateway.ValidKeyValue(value) {
		return nil, nil, fmt.Errorf("maintenance Gateway key ownership is invalid")
	}
	token := aigateway.Token(value)
	if token[:aiGatewayKeyIDLength] != status.KeyID {
		return nil, nil, fmt.Errorf("maintenance Gateway key identity changed")
	}
	gateway, err := r.aiGatewayClient(ctx)
	if err != nil {
		return nil, nil, err
	}
	key, err := gateway.GetKey(ctx, token)
	if err != nil || key == nil || key.Alias != aiGatewayKeyAlias(agent) || !key.Blocked {
		return nil, nil, fmt.Errorf("maintenance Gateway block is not confirmed")
	}
	if resuming && !aiGatewayOperatorOwnedBlock(status.Reason) {
		return nil, nil, fmt.Errorf("external Gateway block requires its owner's recovery")
	}
	return secret, key, nil
}

// prepareHelmMaintenance prepares the stopped release that a handoff restores
// from the held release.
func (r *AgentReconciler) prepareHelmMaintenance(ctx context.Context, agent *api.Agent, record *helmMaintenanceRecord, held *release.Release) (*helm.PreparedRelease, error) {
	return r.prepareHelmMaintenanceWith(ctx, agent, record, held, r.HelmClient.Prepare)
}

// helmMaintenancePlanner plans the restoration of a handoff before Held.
type helmMaintenancePlanner interface {
	PrepareHeld(string, map[string]any, string, int) (*helm.PreparedRelease, error)
	MaintenancePreflight(context.Context, string, string, *helm.PreparedRelease, int) (string, string, error)
}

// maintenanceRestorationPlan prepares, before Held, the stopped release that
// the restoration applies once the request is cleared, and plans it against
// the held revision with the checks of the restoration. A handoff that the
// restoration could not release stays Blocked while its request can still be
// withdrawn. It returns the reason of such a block.
func (r *AgentReconciler) maintenanceRestorationPlan(ctx context.Context, agent *api.Agent, record *helmMaintenanceRecord, held *release.Release) (string, error) {
	planner, ok := r.HelmClient.(helmMaintenancePlanner)
	if !ok {
		return "MaintenanceRestorationUnplanned", fmt.Errorf("Helm maintenance cannot plan its restoration")
	}
	revision := held.Version
	released := agent.DeepCopy()
	released.Spec.Helm.Maintenance, released.Generation = nil, agent.Generation+1
	prepared, err := r.prepareHelmMaintenanceWith(ctx, released, record, held, func(namespace string, values map[string]any, version string) (*helm.PreparedRelease, error) {
		return planner.PrepareHeld(namespace, values, version, revision)
	})
	if err != nil {
		return "MaintenanceConfigurationUnavailable", err
	}
	manifest, baseline, err := planner.MaintenancePreflight(ctx, record.Target.Namespace.Name, record.Target.Release, prepared, revision)
	if err != nil {
		return "MaintenanceRestorationIncompatible", err
	}
	if err := r.maintenanceLiveObjects(ctx, manifest, baseline, record.Target); errors.Is(err, errMaintenanceWriteUnvalidated) {
		return "MaintenanceRestorationUnvalidated", err
	} else if err != nil {
		return "MaintenanceRestorationIncompatible", err
	}
	return "", nil
}

// errMaintenanceWriteUnvalidated marks a write of the restoration whose dry run
// admission could not run, so that Kubernetes did not check it.
var errMaintenanceWriteUnvalidated = errors.New("a write of the restoration stays unvalidated")

func (r *AgentReconciler) prepareHelmMaintenanceWith(ctx context.Context, agent *api.Agent, record *helmMaintenanceRecord, held *release.Release,
	prepare func(string, map[string]any, string) (*helm.PreparedRelease, error),
) (*helm.PreparedRelease, error) {
	if !agent.Spec.Suspended || agent.Spec.Helm.Maintenance != nil || agent.Spec.Agent.Image == nil || agent.Spec.Helm.Version == "" {
		return nil, fmt.Errorf("maintenance reapplication requires suspended, paired Agent runtime pins")
	}
	current := &api.Agent{}
	if err := r.customReader().Get(ctx, client.ObjectKeyFromObject(agent), current); err != nil {
		return nil, err
	}
	if err := r.maintenanceGuard(ctx, current, record); err != nil {
		return nil, err
	}
	var team *api.Team
	if agent.Spec.Team != "" {
		team = &api.Team{}
		if err := r.customReader().Get(ctx, client.ObjectKey{Name: agent.Spec.Team}, team); err != nil {
			return nil, err
		}
	}
	secret, key, err := r.maintenanceGateway(ctx, agent, false)
	if err != nil {
		return nil, err
	}
	userID, err := aiGatewayUserID(agent)
	if err != nil {
		return nil, err
	}
	if key.TeamID != aiGatewayTeamID(agent.Spec.Team) || key.UserID != userID ||
		!aigateway.KeyRoutesCurrent(key.AllowedRoutes) || !slices.Equal(sortedCopy(key.Models), sortedCopy(aiGatewayKeyModels(agent.Status.AIGateway.AccessGroups))) ||
		len(key.Models) == 0 || slices.Contains(key.Models, aigateway.NoModels) {
		return nil, fmt.Errorf("maintenance Gateway grant must match its current retained owner and models")
	}
	if agent.Spec.Agent.Type == api.AgentTypeCustom {
		return r.prepareCustomHelmMaintenance(ctx, agent, team, secret, record, held, prepare)
	}
	values, err := buildHelmValuesWithAgentIdentity(agent, team, r.DomainSuffix, r.SkillsStorageAccount, r.CetiRunHelmValues, r.ChartRegistry, r.DefaultModel, AgentIdentityHelmConfig{
		Enabled: r.AgentIdentityEnabled, BrokerURL: r.AgentIdentityBrokerURL, ConnectionsMCPURL: r.ConnectionsMCPURL,
		ConnectionsMCPAudience: r.ConnectionsMCPAudience, ConnectionsMCPCASecretName: r.ConnectionsMCPCASecretName,
		ConnectionsMCPRuntimeTypes: r.ConnectionsMCPRuntimeTypes,
	})
	if err != nil {
		return nil, err
	}
	namespace, port, err := aiGatewayEndpoint(r.AIGateway.URL)
	if err != nil {
		return nil, err
	}
	entries, defaultModel, _ := r.aiGatewayModelEntries(agent)
	if len(entries) == 0 || defaultModel == "" {
		return nil, fmt.Errorf("maintenance has no confirmed model configuration")
	}
	models := make([]any, 0, len(entries))
	for _, entry := range entries {
		model := map[string]any{"id": entry.ID, "name": entry.Name}
		if entry.ContextWindow > 0 {
			model["contextWindow"] = entry.ContextWindow
		}
		if entry.MaxTokens > 0 {
			model["maxTokens"] = entry.MaxTokens
		}
		models = append(models, model)
	}
	// The stopped projection is based on the key read above, not Routed status
	// or inert chart preflight values. It neither provisions nor unblocks a key.
	values["secrets"] = deepMerge(values["secrets"], map[string]any{"provider": "openai", "authMode": "api_key",
		"apiBase": r.AIGateway.URL + "/v1", "apiKey": "", "model": defaultModel})
	proxy := map[string]any{"enabled": false}
	if r.aiGatewayCopilotWanted(agent) && agent.Status.AIGateway.Copilot != nil {
		if agent.Status.AIGateway.Copilot.ProxyKeyID == "" {
			return nil, fmt.Errorf("maintenance Copilot credential binding is unavailable")
		}
		proxy = map[string]any{"enabled": true, "image": r.AIGateway.CopilotProxyImage,
			"masterKeySecretName": aiGatewayProxySecretName, "tokenSecretName": api.CopilotTokenSecretName, "replicaCount": 0}
	}
	values["aiGateway"] = map[string]any{"enabled": true, "keySecretName": secret.Name, "keySecretKey": aiGatewayKeySecretField,
		"models": models, "copilotProxy": proxy}
	values["networkPolicy"] = deepMerge(values["networkPolicy"], map[string]any{"gatewayNamespace": namespace, "gatewayPort": port})
	values["memoryOptions"] = r.memoryOptions()
	native := &corev1.Secret{}
	if agent.Spec.GatewayTokenSecretRef == "" || r.customReader().Get(ctx, client.ObjectKey{Namespace: record.Target.Namespace.Name, Name: agent.Spec.GatewayTokenSecretRef}, native) != nil ||
		!maintenanceNativeAuthSecret(native, agent, record.Target.Release) {
		return nil, fmt.Errorf("maintenance native authentication binding is unavailable")
	}
	values["agentRequest"].(map[string]any)["tailscaleEnabled"] = len(native.Data[api.TailscaleAuthKeyField]) > 0
	values["agentRequest"].(map[string]any)["releaseName"] = record.Target.Release
	values["podAnnotations"] = deepMerge(values["podAnnotations"], map[string]any{
		aiGatewayKeyIDPodAnnotation: agent.Status.AIGateway.KeyID, gatewaySecretResourceVersionAnnotation: native.ResourceVersion,
	})
	if enabled, err := r.connectionsMCPEnabledFor(agent); err != nil {
		return nil, err
	} else if enabled {
		hash, err := r.connectionsMCPCAHash(ctx)
		if err != nil {
			return nil, err
		}
		values["podAnnotations"] = deepMerge(values["podAnnotations"], map[string]any{"cetirun.microsoft.com/connections-ca-hash": hash})
	}
	prepared, err := prepare(record.Target.Namespace.Name, values, agent.Spec.Helm.Version)
	if err != nil {
		return nil, err
	}
	r.applyCopilotChartValues(values, agent, prepared)
	return r.HelmClient.Refresh(prepared, values)
}

// maintenanceNativeAuthSecret also accepts the native authentication Secret in
// the form that ensureGatewayToken creates it: Operator labels with the
// owner's alias and no owner reference. Native auth rotation admission
// identifies this Secret the same way.
func maintenanceNativeAuthSecret(secret *corev1.Secret, agent *api.Agent, release string) bool {
	if attributableRuntimeObject(secret, agent, release) {
		return true
	}
	return secret.UID != "" && secret.DeletionTimestamp == nil && len(secret.OwnerReferences) == 0 &&
		secret.Labels["app.kubernetes.io/managed-by"] == "cetirun-operator" && secret.Labels["app.kubernetes.io/instance"] == agent.Spec.User.Alias
}

func (r *AgentReconciler) prepareCustomHelmMaintenance(ctx context.Context, agent *api.Agent, team *api.Team, model *corev1.Secret, record *helmMaintenanceRecord,
	held *release.Release,
	prepare func(string, map[string]any, string) (*helm.PreparedRelease, error),
) (*helm.PreparedRelease, error) {
	provider, ok := r.CustomBindings.(*KubernetesCustomBindings)
	if !ok || provider == nil {
		return nil, fmt.Errorf("maintenance requires the ordinary Custom capability owner")
	}
	if err := provider.authorize(agent); err != nil {
		return nil, err
	}
	values, err := r.customOverrides(agent, team)
	if err != nil {
		return nil, err
	}
	receipt, err := r.readCustomOwnership(ctx, agent)
	if err != nil {
		return nil, err
	}
	namespace := &corev1.Namespace{}
	if err := r.customReader().Get(ctx, client.ObjectKey{Name: receipt.Namespace}, namespace); err != nil {
		return nil, err
	}
	if namespace.UID != receipt.NamespaceUID || !maintenanceMarkersMatch(namespace, record) {
		return nil, fmt.Errorf("maintenance Custom namespace identity changed")
	}
	claim := &runtimebindings.HomeClaim{StorageClass: provider.config.StorageClass, StorageSize: provider.config.StorageSize, AccessMode: provider.config.AccessMode}
	if !claim.Matches(&corev1.PersistentVolumeClaim{Spec: receipt.HomeClaim.PVCSpec()}) {
		return nil, fmt.Errorf("maintenance cannot change the retained Custom HOME claim")
	}
	snapshot, files, err := r.maintenanceCustomContext(ctx, agent, namespace, held)
	if err != nil {
		return nil, err
	}
	gatewayNamespace, gatewayPort, err := aiGatewayEndpoint(r.AIGateway.URL)
	if err != nil {
		return nil, err
	}
	endpoint, _ := url.Parse(r.AIGateway.URL)
	service := &corev1.Service{}
	if err := r.customReader().Get(ctx, client.ObjectKey{Namespace: gatewayNamespace, Name: strings.Split(endpoint.Hostname(), ".")[0]}, service); err != nil {
		return nil, err
	}
	selector := map[string]string{"app.kubernetes.io/name": "cetirun-ai-gateway", "app.kubernetes.io/component": "gateway"}
	if service.UID == "" || service.DeletionTimestamp != nil || service.Spec.Type != corev1.ServiceTypeClusterIP || service.Spec.ClusterIP == "" || service.Spec.ClusterIP == "None" ||
		!slices.ContainsFunc(service.Spec.Ports, func(port corev1.ServicePort) bool {
			return port.Port == int32(gatewayPort) && port.Protocol == corev1.ProtocolTCP
		}) {
		return nil, fmt.Errorf("maintenance Custom Gateway Service is unavailable")
	}
	for key, value := range selector {
		if service.Spec.Selector[key] != value {
			return nil, fmt.Errorf("maintenance Custom Gateway Service ownership changed")
		}
	}
	bindings := runtimebindings.Custom{AgentName: agent.Name, AgentUID: string(agent.UID), Generation: agent.Generation,
		RestartRequestID: agent.Spec.RestartRequestID, Namespace: objectReference(namespace), ApprovedType: "custom", ApprovedImage: *agent.Spec.Agent.Image,
		PolicyRevision: provider.revision, Home: runtimebindings.Home{Name: receipt.Home, FSGroup: provider.config.FSGroup, Claim: receipt.HomeClaim},
		Context: runtimebindings.Context{ObjectReference: objectReference(snapshot), Files: files},
		Model: runtimebindings.ModelAccess{ObjectReference: objectReference(model), Key: aiGatewayKeySecretField, BaseURL: r.AIGateway.URL + "/v1",
			GatewayModels: r.aiGatewayCustomModels(agent)},
		Network: runtimebindings.Network{Revision: provider.revision + ":gateway:" + string(service.UID), Gateway: runtimebindings.Peer{Namespace: gatewayNamespace, PodLabels: selector},
			GatewayPort: int32(gatewayPort), DNS: runtimebindings.Peer{Namespace: "kube-system", PodLabels: map[string]string{"k8s-app": "kube-dns"}}}}
	if agent.Spec.Agent.RegistrySecretRef != nil {
		bindings.PullSecretName, err = registryauth.PullSecretName(agent.UID)
		if err != nil {
			return nil, err
		}
	}
	if r.aiGatewayCopilotWanted(agent) && agent.Status.AIGateway.Copilot != nil {
		copilot := agent.Status.AIGateway.Copilot
		bindings.Copilot = &runtimebindings.CopilotProxy{Image: r.AIGateway.CopilotProxyImage, KeyID: copilot.ProxyKeyID}
		if generation := agent.Annotations[api.AnnotationCopilotSignInGeneration]; copilotSignInGenerationPattern.MatchString(generation) {
			bindings.Copilot.SignInGeneration = generation
		}
		models, _ := parseCopilotModels(agent.Annotations[api.AnnotationCopilotModels])
		for _, model := range models {
			if model.ResponsesOnly && copilotModelName(copilot, model.ID) != "" {
				bindings.Copilot.ResponsesModels = append(bindings.Copilot.ResponsesModels, model.ID)
			}
		}
		slices.Sort(bindings.Copilot.ResponsesModels)
	}
	request := agents.Request{Type: "custom", Image: *agent.Spec.Agent.Image, Port: agent.Spec.Agent.Port, WebUI: agent.Spec.Agent.WebUI}
	if agent.Spec.Agent.Username != nil {
		request.Username = *agent.Spec.Agent.Username
	}
	resolved, err := agents.ResolveCustom(request)
	if err != nil {
		return nil, err
	}
	if r.ChatAccess.Enabled && resolved.Port != nil && !resolved.WebUI {
		for _, caller := range r.ChatAccess.Callers {
			if err := caller.Validate(); err != nil {
				return nil, err
			}
			bindings.Network.Callers = append(bindings.Network.Callers, runtimebindings.Peer{Namespace: caller.Namespace, PodLabels: caller.PodLabels})
		}
	}
	if customTerminalRequested(values) {
		bindings.Network.APIServer, err = r.terminalAPIEndpoints(ctx)
		if err != nil {
			return nil, err
		}
	}
	if err := bindings.Validate(resolved); err != nil {
		return nil, err
	}
	if _, err := r.validateCustomObjects(ctx, agent, bindings); err != nil {
		return nil, err
	}
	desktop := map[string]any{"novncPathPrefix": agent.Name + "/desktop/"}
	if r.ChartRegistry != "" {
		desktop["image"] = map[string]any{"repository": r.ChartRegistry + "/cetirun-desktop"}
		values["ttyd"] = deepMerge(values["ttyd"], map[string]any{"image": map[string]any{"repository": r.ChartRegistry + "/cetirun-terminal"}})
	}
	values["agentType"], values["desktop"] = "custom", deepMerge(values["desktop"], desktop)
	values["agentRequest"] = runtimeRequest(agent, "")
	values["agentRequest"].(map[string]any)["releaseName"] = record.Target.Release
	values["customBindings"], values["memoryOptions"] = bindings, r.memoryOptions()
	values["fullnameOverride"], values["replicaCount"] = instanceServiceName(agent.Name), 0
	prepared, err := prepare(namespace.Name, values, agent.Spec.Helm.Version)
	if err != nil {
		return nil, err
	}
	if err := prepared.ValidateCustom(namespace.Name, record.Target.Release); err != nil {
		return nil, err
	}
	return prepared, nil
}

// maintenanceCustomContext returns the immutable context snapshot that the
// held release of a Custom handoff binds, with its files. The restoration
// keeps that context: only the ordinary reconciliation creates the snapshot of
// a changed Custom context, and it applies that context after the resume.
func (r *AgentReconciler) maintenanceCustomContext(ctx context.Context, agent *api.Agent, namespace *corev1.Namespace, held *release.Release) (*corev1.ConfigMap, map[string]string, error) {
	if held == nil {
		return nil, nil, fmt.Errorf("maintenance Custom context requires the held release")
	}
	// The prepared Custom release keeps its bindings in its runtime plan.
	var bindings runtimebindings.Custom
	plan, _ := held.Config["runtime"].(map[string]any)
	raw, err := json.Marshal(plan["bindings"])
	if err != nil || json.Unmarshal(raw, &bindings) != nil || bindings.Context.Name == "" || bindings.Context.UID == "" ||
		bindings.Namespace.UID != string(namespace.UID) || runtimebindings.ValidateContextFiles(bindings.Context.Files) != nil {
		return nil, nil, fmt.Errorf("the held Custom release binds no context snapshot of its namespace")
	}
	snapshot := &corev1.ConfigMap{}
	if err := r.customReader().Get(ctx, client.ObjectKey{Namespace: namespace.Name, Name: bindings.Context.Name}, snapshot); err != nil {
		// Context preparation normally precedes the handoff. Do not resurrect a
		// deleted snapshot or change HOME ownership during native maintenance.
		return nil, nil, fmt.Errorf("maintenance Custom context snapshot is unavailable")
	}
	if string(snapshot.UID) != bindings.Context.UID || !hasAgentOwner(snapshot, agent) || !ptr.Deref(snapshot.Immutable, false) || snapshot.DeletionTimestamp != nil {
		return nil, nil, fmt.Errorf("maintenance Custom context snapshot changed")
	}
	for key := range bindings.Context.Files {
		if snapshot.Data[key] == "" {
			return nil, nil, fmt.Errorf("maintenance Custom context snapshot changed")
		}
	}
	return snapshot, bindings.Context.Files, nil
}

func namespaceWritersStopped(ctx context.Context, reader client.Reader, namespace string) (bool, error) {
	pods, sets, deployments, replicas, jobs, cronjobs, daemons := &corev1.PodList{}, &appsv1.StatefulSetList{}, &appsv1.DeploymentList{}, &appsv1.ReplicaSetList{}, &batchv1.JobList{}, &batchv1.CronJobList{}, &appsv1.DaemonSetList{}
	for _, list := range []client.ObjectList{pods, sets, deployments, replicas, jobs, cronjobs, daemons} {
		if err := reader.List(ctx, list, client.InNamespace(namespace)); err != nil {
			return false, err
		}
	}
	for _, pod := range pods.Items {
		if pod.DeletionTimestamp != nil || (pod.Status.Phase != corev1.PodSucceeded && pod.Status.Phase != corev1.PodFailed) {
			return false, nil
		}
	}
	for _, set := range sets.Items {
		if set.DeletionTimestamp != nil || ptr.Deref(set.Spec.Replicas, 1) != 0 || set.Status.ObservedGeneration < set.Generation ||
			set.Status.Replicas != 0 || set.Status.CurrentReplicas != 0 || set.Status.ReadyReplicas != 0 || set.Status.UpdatedReplicas != 0 {
			return false, nil
		}
	}
	for _, deploy := range deployments.Items {
		if deploy.DeletionTimestamp != nil || ptr.Deref(deploy.Spec.Replicas, 1) != 0 || deploy.Status.ObservedGeneration < deploy.Generation ||
			deploy.Status.Replicas != 0 || deploy.Status.ReadyReplicas != 0 || deploy.Status.AvailableReplicas != 0 || deploy.Status.UpdatedReplicas != 0 {
			return false, nil
		}
	}
	for _, set := range replicas.Items {
		if ptr.Deref(set.Spec.Replicas, 1) != 0 || set.Status.Replicas != 0 || set.Status.ObservedGeneration < set.Generation {
			return false, nil
		}
	}
	for _, job := range jobs.Items {
		if job.DeletionTimestamp != nil || job.Status.Active != 0 || (!maintenanceJobTerminal(&job) && !ptr.Deref(job.Spec.Suspend, false)) {
			return false, nil
		}
	}
	for _, job := range cronjobs.Items {
		if !ptr.Deref(job.Spec.Suspend, false) || len(job.Status.Active) != 0 {
			return false, nil
		}
	}
	return len(daemons.Items) == 0, nil
}

func maintenanceJobTerminal(job *batchv1.Job) bool {
	for _, condition := range job.Status.Conditions {
		if (condition.Type == batchv1.JobComplete || condition.Type == batchv1.JobFailed) && condition.Status == corev1.ConditionTrue {
			return true
		}
	}
	return false
}

func maintenancePodStopped(pod *corev1.Pod) bool {
	if pod.UID == "" || pod.DeletionTimestamp != nil || pod.Status.Reason == "NodeLost" ||
		(pod.Status.Phase != corev1.PodSucceeded && pod.Status.Phase != corev1.PodFailed) || len(pod.Spec.Containers) == 0 {
		return false
	}
	terminated := func(names []string, statuses []corev1.ContainerStatus) bool {
		if len(names) != len(statuses) {
			return false
		}
		seen := map[string]bool{}
		for _, status := range statuses {
			if seen[status.Name] || status.State.Terminated == nil || status.State.Terminated.FinishedAt.IsZero() ||
				status.State.Terminated.Reason == "ContainerStatusUnknown" || status.State.Terminated.Reason == "NodeLost" ||
				status.State.Running != nil || status.State.Waiting != nil || status.Ready {
				return false
			}
			seen[status.Name] = true
		}
		for _, name := range names {
			if !seen[name] {
				return false
			}
		}
		return true
	}
	var regular, init, ephemeral []string
	for _, container := range pod.Spec.Containers {
		regular = append(regular, container.Name)
	}
	for _, container := range pod.Spec.InitContainers {
		init = append(init, container.Name)
	}
	for _, container := range pod.Spec.EphemeralContainers {
		ephemeral = append(ephemeral, container.Name)
	}
	return terminated(regular, pod.Status.ContainerStatuses) && terminated(init, pod.Status.InitContainerStatuses) &&
		terminated(ephemeral, pod.Status.EphemeralContainerStatuses)
}

func maintenanceWritersStopped(ctx context.Context, reader client.Reader, namespace string) (bool, error) {
	stopped, err := namespaceWritersStopped(ctx, reader, namespace)
	if err != nil || !stopped {
		return false, err
	}
	pods := &corev1.PodList{}
	if err := reader.List(ctx, pods, client.InNamespace(namespace)); err != nil {
		return false, err
	}
	for i := range pods.Items {
		if !maintenancePodStopped(&pods.Items[i]) {
			return false, nil
		}
	}
	return true, nil
}

func maintenanceManifest(raw, namespace string) ([]unstructured.Unstructured, error) {
	if len(raw) > 8<<20 {
		return nil, fmt.Errorf("maintenance manifest exceeds the supported size")
	}
	decoder := yaml.NewYAMLOrJSONDecoder(strings.NewReader(raw), 4096)
	var objects []unstructured.Unstructured
	seen := map[string]bool{}
	for {
		object := unstructured.Unstructured{}
		if err := decoder.Decode(&object); err == io.EOF {
			return objects, nil
		} else if err != nil {
			return nil, fmt.Errorf("maintenance manifest cannot be decoded")
		}
		if len(object.Object) == 0 {
			continue
		}
		if len(objects) >= 256 || object.GetName() == "" || object.GetAPIVersion() == "" ||
			!cetiadmin.SupportedManifestKind(object.GroupVersionKind().Group, object.GetKind()) {
			return nil, fmt.Errorf("maintenance manifest contains an unsupported object")
		}
		switch object.GetKind() {
		case "PersistentVolume", "ClusterRoleBinding", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding":
			if object.GetNamespace() != "" {
				return nil, fmt.Errorf("cluster-scoped manifest object has a namespace")
			}
		default:
			if object.GetNamespace() == "" {
				object.SetNamespace(namespace)
			}
			if object.GetNamespace() != namespace {
				return nil, fmt.Errorf("maintenance manifest crosses the bound namespace")
			}
		}
		key := object.GetAPIVersion() + "/" + object.GetKind() + "/" + object.GetNamespace() + "/" + object.GetName()
		if seen[key] {
			return nil, fmt.Errorf("maintenance manifest contains duplicate identities")
		}
		seen[key] = true
		objects = append(objects, object)
	}
}

func maintenanceResource(target cetiadmin.TargetIdentity, object client.Object) (cetiadmin.ManagedResource, bool) {
	gvk := object.GetObjectKind().GroupVersionKind()
	for _, ref := range target.Resources {
		if ref.APIVersion == gvk.GroupVersion().String() && ref.Kind == gvk.Kind && ref.Name == object.GetName() &&
			ref.Namespace == object.GetNamespace() && ref.UID != "" && ref.CreationID == "" {
			return ref, true
		}
	}
	return cetiadmin.ManagedResource{}, false
}

func maintenanceHooksStopped(ctx context.Context, reader client.Reader, current *release.Release, target cetiadmin.TargetIdentity) error {
	for _, hook := range current.Hooks {
		if hook == nil || hook.Name == "" {
			return fmt.Errorf("Helm hook identity is unknown")
		}
		objects, err := maintenanceManifest(hook.Manifest, target.Namespace.Name)
		if err != nil || len(objects) != 1 || objects[0].GetName() != hook.Name || objects[0].GetKind() != hook.Kind {
			return fmt.Errorf("Helm hook identity is unrecognized")
		}
		object := &objects[0]
		switch object.GetKind() {
		case "Job", "ServiceAccount", "Role", "RoleBinding":
		default:
			return fmt.Errorf("Helm maintenance hook kind is unsupported")
		}
		neverRun := hook.LastRun.StartedAt.IsZero() && hook.LastRun.CompletedAt.IsZero() &&
			(hook.LastRun.Phase == "" || hook.LastRun.Phase == release.HookPhaseUnknown)
		if !neverRun && (hook.LastRun.CompletedAt.IsZero() || hook.LastRun.StartedAt.IsZero() ||
			(hook.LastRun.Phase != release.HookPhaseSucceeded && hook.LastRun.Phase != release.HookPhaseFailed)) {
			return fmt.Errorf("Helm hook completion is unknown")
		}
		actual := &unstructured.Unstructured{}
		actual.SetGroupVersionKind(object.GroupVersionKind())
		err = reader.Get(ctx, client.ObjectKeyFromObject(object), actual)
		if apierrors.IsNotFound(err) {
			deleted := neverRun
			for _, policy := range hook.DeletePolicies {
				deleted = deleted || (hook.LastRun.Phase == release.HookPhaseSucceeded && policy == release.HookSucceeded) ||
					(hook.LastRun.Phase == release.HookPhaseFailed && policy == release.HookFailed)
			}
			if deleted {
				continue
			}
		}
		if err != nil {
			return fmt.Errorf("Helm hook cannot be observed: %w", err)
		}
		if neverRun || actual.GetUID() == "" || actual.GetDeletionTimestamp() != nil ||
			actual.GetAnnotations()["helm.sh/hook"] != object.GetAnnotations()["helm.sh/hook"] {
			return fmt.Errorf("Helm hook has no matching terminal observation")
		}
		for key, value := range object.GetLabels() {
			if actual.GetLabels()[key] != value {
				return fmt.Errorf("Helm hook metadata changed")
			}
		}
		if object.GetKind() == "Job" {
			want := &batchv1.Job{}
			if err := runtime.DefaultUnstructuredConverter.FromUnstructured(object.Object, want); err != nil {
				return fmt.Errorf("Helm hook Job cannot be decoded")
			}
			job := &batchv1.Job{}
			if err := reader.Get(ctx, client.ObjectKeyFromObject(actual), job); err != nil {
				return err
			}
			if job.UID != actual.GetUID() || job.DeletionTimestamp != nil || !maintenanceJobTerminal(job) || job.Status.Active != 0 ||
				!equality.Semantic.DeepDerivative(want.Spec, job.Spec) {
				return fmt.Errorf("Helm hook has no matching terminal observation")
			}
		}
	}
	return nil
}
