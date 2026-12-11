// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// Package telemetry turns CetiRun custom resources and Kubernetes events into
// JSON records, one per line, for a log collector such as ADX-Mon. The
// records come from the API server through the telemetry program's own
// read-only access, so a query can trust them more than workload output: they
// say which namespace belongs to which Agent, owner and Team, which Pods do
// not carry, and which skills each Team selects.
//
// Records hold only the fields below. An Agent's Helm values, model settings,
// Secrets and other status details stay out. Of the AI Gateway, the records
// name the budgets and the model access of policies and keys, not the spend.
package telemetry

import (
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
)

// Log types of the records. Queries select records by log_type.
const (
	LogTypeEvent       = "cetirun.k8s.event"
	LogTypeAgent       = "cetirun.inventory.agent"
	LogTypeTeam        = "cetirun.inventory.team"
	LogTypeAgentPolicy = "cetirun.inventory.agentpolicy"
	LogTypeSandbox     = "cetirun.inventory.sandbox"
	// LogTypeSnapshot marks the snapshot of one inventory kind as complete.
	LogTypeSnapshot = "cetirun.inventory.snapshot"

	// SchemaVersion changes when a field changes meaning or goes away.
	SchemaVersion = 1
)

// Actions of inventory records.
const (
	// ActionUpsert records an object that was created or changed.
	ActionUpsert = "upsert"
	// ActionDelete records an object that was deleted.
	ActionDelete = "delete"
	// ActionSnapshot repeats the record of every object periodically, so the
	// latest state stays within the retention of the logs. Each snapshot entry
	// carries the snapshot's ID, and a LogTypeSnapshot record with that ID
	// follows once every object of the kind is written.
	ActionSnapshot = "snapshot"
)

// MaxTextLength bounds free text, such as an event message, in characters.
const MaxTextLength = 2048

// Record is one line of output.
type Record struct {
	LogType       string             `json:"log_type"`
	SchemaVersion int                `json:"schema_version"`
	Time          string             `json:"time"`
	Action        string             `json:"action,omitempty"`
	SnapshotID    string             `json:"snapshot_id,omitempty"`
	Event         *EventRecord       `json:"event,omitempty"`
	Agent         *AgentRecord       `json:"agent,omitempty"`
	Team          *TeamRecord        `json:"team,omitempty"`
	AgentPolicy   *AgentPolicyRecord `json:"agent_policy,omitempty"`
	Sandbox       *SandboxRecord     `json:"sandbox,omitempty"`
	Snapshot      *SnapshotRecord    `json:"snapshot,omitempty"`
}

// SnapshotRecord says that the snapshot of one inventory kind is complete:
// every object of the kind that existed when it started is written with its
// ID. An object of that kind that is in no complete snapshot and changed no
// later than the latest one started no longer exists.
type SnapshotRecord struct {
	ID string `json:"id"`
	// Kind is the log type of the kind's records.
	Kind string `json:"kind"`
	// Started is the time before the objects were listed.
	Started string `json:"started"`
	Objects int    `json:"objects"`
}

// ObjectReference names the object an event is about.
type ObjectReference struct {
	APIVersion string `json:"api_version,omitempty"`
	Kind       string `json:"kind,omitempty"`
	Namespace  string `json:"namespace,omitempty"`
	Name       string `json:"name,omitempty"`
	UID        string `json:"uid,omitempty"`
}

// EventRecord is a Kubernetes event. A recurring event is written again with
// its new count; uid and resource_version identify a copy.
type EventRecord struct {
	UID             string          `json:"uid"`
	Namespace       string          `json:"namespace,omitempty"`
	Name            string          `json:"name"`
	ResourceVersion string          `json:"resource_version,omitempty"`
	Type            string          `json:"type,omitempty"`
	Reason          string          `json:"reason,omitempty"`
	Message         string          `json:"message,omitempty"`
	Action          string          `json:"action,omitempty"`
	Count           int32           `json:"count,omitempty"`
	FirstTime       string          `json:"first_time,omitempty"`
	LastTime        string          `json:"last_time,omitempty"`
	Source          string          `json:"source,omitempty"`
	Object          ObjectReference `json:"object"`
}

// Owner is the user an Agent belongs to, as the Agent records it.
type Owner struct {
	Alias       string `json:"alias,omitempty"`
	DisplayName string `json:"display_name,omitempty"`
	Email       string `json:"email,omitempty"`
	TenantID    string `json:"tenant_id,omitempty"`
	ObjectID    string `json:"object_id,omitempty"`
}

// AgentRecord maps an Agent to its namespace, owner, Team and policy, and
// names the chart version and the image of its spec. The operator pins both
// when it first reconciles the Agent, so they change when the Agent is
// upgraded. BudgetUSD is the monthly budget of the Agent's AI Gateway key, as
// the operator read it back. KeyBlocked reports whether the AI Gateway blocks
// the key, as the operator last confirmed it, keeps that value while the
// status confirms nothing, and is absent while the operator knows of no key.
// The spend is left out: it changes with every call, and the AI Gateway's
// request log has it.
type AgentRecord struct {
	Name         string `json:"name"`
	UID          string `json:"uid"`
	Namespace    string `json:"namespace"`
	Type         string `json:"type,omitempty"`
	ChartVersion string `json:"chart_version,omitempty"`
	Image        string `json:"image,omitempty"`
	Team         string `json:"team,omitempty"`
	Sandbox      string `json:"sandbox,omitempty"`
	Policy       string `json:"policy,omitempty"`
	Phase        string `json:"phase,omitempty"`
	Suspended    bool   `json:"suspended,omitempty"`
	BudgetUSD    string `json:"budget_usd,omitempty"`
	KeyBlocked   *bool  `json:"key_blocked,omitempty"`
	Owner        Owner  `json:"owner"`
	Created      string `json:"created,omitempty"`
	Deleting     bool   `json:"deleting,omitempty"`
}

// TeamRecord maps a Team to its AgentPolicy, and names the skills that the
// Team selects: its skill entries, npm packages included, and the digest of
// its Skill Marketplace selection, which each release of the Team's skills
// carries. A Team without skills has neither, and a Team with npm packages
// only has no digest.
type TeamRecord struct {
	Name        string `json:"name"`
	UID         string `json:"uid"`
	AgentPolicy string `json:"agent_policy,omitempty"`
	Role        string `json:"role,omitempty"`
	// Skills are sorted, without repeats, and each has at most 128
	// characters.
	Skills               []string `json:"skills,omitempty"`
	SkillSelectionDigest string   `json:"skill_selection_digest,omitempty"`
	Created              string   `json:"created,omitempty"`
}

// AgentPolicyRecord identifies an AgentPolicy revision, with the AI Gateway
// access that it gives its Agents: their default and maximum monthly budget,
// GitHub Copilot, the shared models, and the request limits of each key.
// Accepted is the status of the Accepted condition of this generation, and is
// empty until the operator has assessed the generation. Copilot is false when
// the policy does not allow GitHub Copilot. Earlier telemetry programs left the
// access out.
type AgentPolicyRecord struct {
	Name                    string            `json:"name"`
	UID                     string            `json:"uid"`
	Generation              int64             `json:"generation,omitempty"`
	Accepted                string            `json:"accepted,omitempty"`
	DefaultMonthlyBudgetUSD string            `json:"default_monthly_budget_usd,omitempty"`
	MaxMonthlyBudgetUSD     string            `json:"max_monthly_budget_usd,omitempty"`
	Copilot                 bool              `json:"copilot"`
	SharedModels            []string          `json:"shared_models,omitempty"`
	RateLimits              *RateLimitsRecord `json:"rate_limits,omitempty"`
	Created                 string            `json:"created,omitempty"`
}

// RateLimitsRecord holds the request limits that an AgentPolicy sets on the
// AI Gateway key of each of its Agents. An absent limit is unlimited.
type RateLimitsRecord struct {
	MaxParallelRequests *int64                     `json:"max_parallel_requests,omitempty"`
	RPM                 *int64                     `json:"rpm,omitempty"`
	TPM                 *int64                     `json:"tpm,omitempty"`
	PerModel            map[string]ModelRateLimits `json:"per_model,omitempty"`
}

// ModelRateLimits holds the limits of one model of a key.
type ModelRateLimits struct {
	RPM *int64 `json:"rpm,omitempty"`
	TPM *int64 `json:"tpm,omitempty"`
}

// SandboxRecord identifies a Sandbox and its runtime.
type SandboxRecord struct {
	Name       string `json:"name"`
	UID        string `json:"uid"`
	Type       string `json:"type,omitempty"`
	Pool       string `json:"pool,omitempty"`
	Generation int64  `json:"generation,omitempty"`
	Ready      string `json:"ready,omitempty"`
	Created    string `json:"created,omitempty"`
}

// AgentNamespace is the namespace of an Agent's workload: the one its status
// names, or the operator's naming rule while it has none.
func AgentNamespace(agent *api.Agent) string {
	if agent.Status.Namespace != "" {
		return agent.Status.Namespace
	}
	return "cetirun-" + agent.Name
}

// AgentRecordOf returns the inventory record of an Agent that has no record
// before it.
func AgentRecordOf(agent *api.Agent) *AgentRecord {
	return agentRecordAfter(agent, nil)
}

// agentRecordAfter returns the inventory record of an Agent. previous is the
// record written last for the Agent, or nil.
func agentRecordAfter(agent *api.Agent, previous *AgentRecord) *AgentRecord {
	record := &AgentRecord{
		Name:         agent.Name,
		UID:          string(agent.UID),
		Namespace:    AgentNamespace(agent),
		Type:         string(agent.Spec.Agent.Type),
		ChartVersion: agent.Spec.Helm.Version,
		Team:         agent.Spec.Team,
		Sandbox:      agent.Spec.SandboxRef,
		Phase:        agent.Status.Phase,
		Suspended:    agent.Spec.Suspended,
		Owner: Owner{
			Alias:       agent.Spec.User.Alias,
			DisplayName: Clip(agent.Spec.User.DisplayName, 256),
			Email:       agent.Spec.User.Email,
			TenantID:    agent.Annotations[api.AnnotationOwnerTenantID],
			ObjectID:    agent.Annotations[api.AnnotationOwnerObjectID],
		},
		Created:  timestamp(agent.CreationTimestamp),
		Deleting: agent.DeletionTimestamp != nil,
	}
	if image := agent.Spec.Agent.Image; image != nil {
		record.Image = *image
	}
	if gateway := agent.Status.AIGateway; gateway != nil {
		record.BudgetUSD = gateway.BudgetUSD
		record.KeyBlocked = keyBlocked(gateway, previous)
	}
	if record.Team == "" {
		record.Team = agent.Spec.User.Team
	}
	if policy := agent.Status.Policy; policy != nil && policy.EffectivePolicyRef != nil {
		record.Policy = policy.EffectivePolicyRef.Name
	}
	return record
}

// keyBlockedReason is the operator's AI Gateway reason for a key that it read
// back blocked outside a CetiRun suspension or policy transition, for example
// by an administrator. The operator sets it before it sets status.blocked.
const keyBlockedReason = "KeyBlocked"

// modelUnavailableReason is the operator's AI Gateway reason for a CetiAdmin
// key that it read back, and whose configured model the key does not reach.
// The operator sets it after it records what it read in the status, in the
// same pass, so status.blocked is the block of that read.
const modelUnavailableReason = "ModelUnavailable"

// keyBlocked reports whether the AI Gateway blocks the Agent's key, as the
// operator last confirmed it, or nil while the operator knows of no key. The
// status confirms a block once status.blocked or the reason KeyBlocked says
// so, and an open key once the operator's read finds the key active: the
// phase Ready without a reason, or the reason ModelUnavailable, which follows
// a read. Other states confirm nothing, and the record keeps the value of
// previous: a block that the operator recorded and has not applied yet, a new
// reason for a block, which clears status.blocked until the next read, and a
// failed read, which replaces the reason KeyBlocked.
func keyBlocked(gateway *api.AIGatewayStatus, previous *AgentRecord) *bool {
	var blocked bool
	switch {
	case gateway.Blocked || gateway.Reason == keyBlockedReason:
		blocked = true
	case gateway.KeyID != "" && ((gateway.Phase == api.AIGatewayPhaseReady && gateway.Reason == "") ||
		gateway.Reason == modelUnavailableReason):
		blocked = false
	case gateway.KeyID != "" && previous != nil:
		return previous.KeyBlocked
	default:
		return nil
	}
	return &blocked
}

// TeamRecordOf returns the inventory record of a Team.
func TeamRecordOf(team *api.Team) *TeamRecord {
	record := &TeamRecord{
		Name:        team.Name,
		UID:         string(team.UID),
		AgentPolicy: team.Spec.AgentPolicyRef,
		Role:        Clip(team.Spec.MemberContext.Role, 256),
		Created:     timestamp(team.CreationTimestamp),
	}
	// The list is a set: sorted, an unchanged selection gives the same record.
	for _, skill := range team.Spec.Skills {
		record.Skills = append(record.Skills, Clip(skill, 128))
	}
	slices.Sort(record.Skills)
	record.Skills = slices.Compact(record.Skills)
	if len(api.SkillMarketplaceSelection(team.Spec.Skills)) > 0 {
		record.SkillSelectionDigest = api.SkillMarketplaceSelectionDigest(team.Spec.Skills)
	}
	return record
}

// AgentPolicyRecordOf returns the inventory record of an AgentPolicy.
func AgentPolicyRecordOf(policy *api.AgentPolicy) *AgentPolicyRecord {
	access := policy.Spec.ModelAccess
	record := &AgentPolicyRecord{
		Name:       policy.Name,
		UID:        string(policy.UID),
		Generation: policy.Generation,
		Accepted:   conditionStatusOf(policy.Status.Conditions, "Accepted", policy.Generation),
		Copilot:    access.Copilot.Allowed,
		Created:    timestamp(policy.CreationTimestamp),
	}
	if budget := access.GatewayBudget; budget != nil {
		record.DefaultMonthlyBudgetUSD = budget.DefaultMonthlyUSD
		record.MaxMonthlyBudgetUSD = budget.MaxMonthlyUSD
	}
	// The list is a set: sorted, an unchanged policy gives the same record.
	if models := access.SharedModels.Allowed; len(models) > 0 {
		record.SharedModels = slices.Sorted(slices.Values(models))
	}
	if limits := access.RateLimits; limits != nil {
		record.RateLimits = &RateLimitsRecord{
			MaxParallelRequests: limits.MaxParallelRequests,
			RPM:                 limits.RPM,
			TPM:                 limits.TPM,
		}
		for model, limit := range limits.PerModel {
			if record.RateLimits.PerModel == nil {
				record.RateLimits.PerModel = make(map[string]ModelRateLimits, len(limits.PerModel))
			}
			record.RateLimits.PerModel[model] = ModelRateLimits{RPM: limit.RPM, TPM: limit.TPM}
		}
	}
	return record
}

// SandboxRecordOf returns the inventory record of a Sandbox.
func SandboxRecordOf(sandbox *api.Sandbox) *SandboxRecord {
	return &SandboxRecord{
		Name:       sandbox.Name,
		UID:        string(sandbox.UID),
		Type:       string(sandbox.Spec.Type),
		Pool:       sandbox.Spec.Pool,
		Generation: sandbox.Generation,
		Ready:      conditionStatus(sandbox.Status.Conditions, "Ready"),
		Created:    timestamp(sandbox.CreationTimestamp),
	}
}

// EventRecordOf returns the record of a Kubernetes event.
func EventRecordOf(event *corev1.Event) *EventRecord {
	record := &EventRecord{
		UID:             string(event.UID),
		Namespace:       event.Namespace,
		Name:            event.Name,
		ResourceVersion: event.ResourceVersion,
		Type:            event.Type,
		Reason:          Clip(event.Reason, 256),
		Message:         Clip(event.Message, MaxTextLength),
		Action:          Clip(event.Action, 256),
		Count:           event.Count,
		FirstTime:       timestamp(event.FirstTimestamp),
		LastTime:        timestamp(event.LastTimestamp),
		Source:          event.ReportingController,
		Object: ObjectReference{
			APIVersion: event.InvolvedObject.APIVersion,
			Kind:       event.InvolvedObject.Kind,
			Namespace:  event.InvolvedObject.Namespace,
			Name:       event.InvolvedObject.Name,
			UID:        string(event.InvolvedObject.UID),
		},
	}
	if record.Source == "" {
		record.Source = event.Source.Component
	}
	if series := event.Series; series != nil && series.Count > record.Count {
		record.Count = series.Count
		if !series.LastObservedTime.IsZero() {
			record.LastTime = series.LastObservedTime.UTC().Format(time.RFC3339Nano)
		}
	}
	if record.FirstTime == "" && !event.EventTime.IsZero() {
		record.FirstTime = event.EventTime.UTC().Format(time.RFC3339Nano)
	}
	if record.LastTime == "" {
		record.LastTime = record.FirstTime
	}
	return record
}

// EventFilter selects the events that are written.
type EventFilter string

const (
	// EventsAll writes every event of the cluster.
	EventsAll EventFilter = "all"
	// EventsWarningsAndCetiRun writes warnings, and every event about a
	// CetiRun resource or in a namespace whose name starts with cetirun-:
	// the platform's and the Agents'.
	EventsWarningsAndCetiRun EventFilter = "warnings-and-cetirun"
	// EventsNone writes no events.
	EventsNone EventFilter = "none"
)

// Valid reports whether the filter is one of the known ones.
func (f EventFilter) Valid() bool {
	return f == EventsAll || f == EventsWarningsAndCetiRun || f == EventsNone
}

// Keep reports whether the event passes the filter.
func (f EventFilter) Keep(event *corev1.Event) bool {
	switch f {
	case EventsAll:
		return true
	case EventsWarningsAndCetiRun:
		if event.Type == corev1.EventTypeWarning || strings.HasPrefix(event.Namespace, "cetirun-") ||
			strings.HasPrefix(event.InvolvedObject.Namespace, "cetirun-") {
			return true
		}
		group, err := schema.ParseGroupVersion(event.InvolvedObject.APIVersion)
		return err == nil && group.Group == api.GroupVersion.Group
	default:
		return false
	}
}

// Clip shortens text to at most limit characters, at a character boundary.
func Clip(text string, limit int) string {
	if utf8.RuneCountInString(text) <= limit {
		return text
	}
	runes := 0
	for index := range text {
		if runes == limit {
			return text[:index]
		}
		runes++
	}
	return text
}

func timestamp(value metav1.Time) string {
	if value.IsZero() {
		return ""
	}
	return value.UTC().Format(time.RFC3339)
}

func conditionStatus(conditions []metav1.Condition, kind string) string {
	if condition := meta.FindStatusCondition(conditions, kind); condition != nil {
		return string(condition.Status)
	}
	return ""
}

// conditionStatusOf returns the status of a condition for one generation of
// its object, or empty while the condition is of another generation.
func conditionStatusOf(conditions []metav1.Condition, kind string, generation int64) string {
	if condition := meta.FindStatusCondition(conditions, kind); condition != nil && condition.ObservedGeneration == generation {
		return string(condition.Status)
	}
	return ""
}
