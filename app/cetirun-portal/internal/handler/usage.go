// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"context"
	"log/slog"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	cetirunv1alpha1 "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/usage"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
)

// UsageReport reads the AI Gateway usage of this cluster from the logs
// database in Azure Data Explorer.
type UsageReport interface {
	Status() usage.Status
	Usage(ctx context.Context, request usage.Request) (*usage.Result, error)
	AgentUsage(ctx context.Context, agentUID string, period usage.Period) (*usage.AgentResult, error)
	Coverage(ctx context.Context, period usage.Period, now time.Time) (*usage.Coverage, error)
}

// UsageStateDisabled is the state of a Portal without the usage report.
// The other states without usage are those of usage.State.
const UsageStateDisabled = "disabled"

// defaultUsageDays is the period of an Agent's usage without days.
const defaultUsageDays = 30

// UsageHandler serves the AI Gateway usage from Azure Data Explorer: an
// Agent's usage to its owner and to Portal administrators, a user's usage to
// the user, and the usage of the cluster to Portal administrators. The
// Portal computes the scope from the verified sign-in.
type UsageHandler struct {
	instances *InstanceHandler
}

// NewUsageHandler returns a handler that reads the usage report and the
// Agents of the instance handler.
func NewUsageHandler(instances *InstanceHandler) *UsageHandler {
	return &UsageHandler{instances: instances}
}

// UsagePeriodResponse is the period of a usage response: days in UTC, both
// included.
type UsagePeriodResponse struct {
	FromDay string `json:"fromDay"`
	ToDay   string `json:"toDay"`
}

// UsageResponse is the usage of the rows of a user or of the cluster: the
// totals, a page of groups and the coverage of the period. Without usage,
// available is false and state names why; only Portal administrators get
// the reason.
type UsageResponse struct {
	Available bool                 `json:"available"`
	State     string               `json:"state,omitempty"`
	Reason    string               `json:"reason,omitempty"`
	Period    *UsagePeriodResponse `json:"period,omitempty"`
	GroupBy   string               `json:"groupBy,omitempty"`
	*usage.Result
	Coverage *usage.Coverage `json:"coverage,omitempty"`
}

// AgentUsageResponse is the usage of one Agent: its totals, its usage of
// each model and of each day, and the coverage of the period.
type AgentUsageResponse struct {
	Available bool                 `json:"available"`
	State     string               `json:"state,omitempty"`
	Reason    string               `json:"reason,omitempty"`
	Period    *UsagePeriodResponse `json:"period,omitempty"`
	*usage.AgentResult
	Coverage *usage.Coverage `json:"coverage,omitempty"`
}

// GetInstanceUsage handles GET /api/v1/instances/{name}/usage for the owner
// of the Agent.
func (h *UsageHandler) GetInstanceUsage(w http.ResponseWriter, r *http.Request) {
	h.instanceUsage(w, r, false)
}

// GetAdminInstanceUsage handles GET /api/v1/admin/instances/{name}/usage.
func (h *UsageHandler) GetAdminInstanceUsage(w http.ResponseWriter, r *http.Request) {
	h.instanceUsage(w, r, true)
}

func (h *UsageHandler) instanceUsage(w http.ResponseWriter, r *http.Request, admin bool) {
	w.Header().Set("Cache-Control", "no-store")
	claims, ok := auth.ClaimsFromContext(r.Context())
	if !ok {
		writeError(w, http.StatusUnauthorized, "not_authenticated", "Authentication is required")
		return
	}
	values, ok := usageParameters(w, r, "days")
	if !ok {
		return
	}
	days := defaultUsageDays
	if text, ok := values["days"]; ok {
		number, err := strconv.Atoi(text)
		if err != nil {
			writeError(w, http.StatusBadRequest, "invalid_parameter", "days must be a number of days")
			return
		}
		days = number
	}
	now := h.now()
	period, err := usage.LastDays(days, now)
	if err != nil {
		writeError(w, http.StatusBadRequest, "invalid_parameter", err.Error())
		return
	}
	instance, err := h.instances.Kube.GetInstanceByName(r.Context(), r.PathValue("name"))
	if err != nil {
		if apierrors.IsNotFound(err) {
			writeError(w, http.StatusNotFound, "not_found", "Agent not found")
			return
		}
		slog.Error("Usage report: cannot read the Agent", "error", err)
		writeError(w, http.StatusInternalServerError, "internal_error", "Failed to read the Agent")
		return
	}
	if !admin && !ownsInstance(instance, claims) {
		writeError(w, http.StatusForbidden, "forbidden", "Only the owner of the Agent and Portal administrators may read its usage")
		return
	}
	report, state, reason := h.report(claims)
	if report == nil {
		writeJSON(w, http.StatusOK, AgentUsageResponse{State: state, Reason: reason})
		return
	}
	var coverage *usage.Coverage
	var coverageErr error
	var wait sync.WaitGroup
	wait.Add(1)
	go func() {
		defer wait.Done()
		coverage, coverageErr = report.Coverage(r.Context(), period, now)
	}()
	result, err := report.AgentUsage(r.Context(), string(instance.UID), period)
	wait.Wait()
	if err != nil {
		writeUsageError(w, r, claims, err)
		return
	}
	coverage = usableCoverage(r, coverage, coverageErr)
	writeJSON(w, http.StatusOK, AgentUsageResponse{
		Available: true, Period: usagePeriod(period), AgentResult: result, Coverage: coverage,
	})
}

// GetUsage handles GET /api/v1/usage: the usage of the caller's AI Gateway
// user and of the caller's current Agents.
func (h *UsageHandler) GetUsage(w http.ResponseWriter, r *http.Request) {
	h.listUsage(w, r, false)
}

// GetAdminUsage handles GET /api/v1/admin/usage: the usage of the cluster.
func (h *UsageHandler) GetAdminUsage(w http.ResponseWriter, r *http.Request) {
	h.listUsage(w, r, true)
}

func (h *UsageHandler) listUsage(w http.ResponseWriter, r *http.Request, admin bool) {
	w.Header().Set("Cache-Control", "no-store")
	claims, ok := auth.ClaimsFromContext(r.Context())
	if !ok {
		writeError(w, http.StatusUnauthorized, "not_authenticated", "Authentication is required")
		return
	}
	groupings := []usage.GroupBy{usage.GroupByAgent, usage.GroupByModel, usage.GroupByDay}
	parameters := []string{"fromDay", "toDay", "groupBy", "agent", "model", "copilot", "page"}
	if admin {
		groupings = append(groupings, usage.GroupByTeam, usage.GroupByUser)
		parameters = append(parameters, "team", "user")
	}
	values, ok := usageParameters(w, r, parameters...)
	if !ok {
		return
	}
	groupBy := usage.GroupByAgent
	if text, ok := values["groupBy"]; ok {
		groupBy = usage.GroupBy(text)
		if !slices.Contains(groupings, groupBy) {
			names := make([]string, len(groupings))
			for i, grouping := range groupings {
				names[i] = string(grouping)
			}
			writeError(w, http.StatusBadRequest, "invalid_parameter", "groupBy must be one of "+strings.Join(names, ", "))
			return
		}
	}
	var copilot *bool
	if text, ok := values["copilot"]; ok {
		if text != "true" && text != "false" {
			writeError(w, http.StatusBadRequest, "invalid_parameter", "copilot must be true or false")
			return
		}
		value := text == "true"
		copilot = &value
	}
	page := 1
	if text, ok := values["page"]; ok {
		number, err := strconv.Atoi(text)
		if err != nil || number < 1 {
			writeError(w, http.StatusBadRequest, "invalid_parameter", "page must be a number from 1")
			return
		}
		page = number
	}
	now := h.now()
	period, err := usage.ParsePeriod(values["fromDay"], values["toDay"], now)
	if err != nil {
		writeError(w, http.StatusBadRequest, "invalid_parameter", err.Error())
		return
	}
	report, state, reason := h.report(claims)
	if report == nil {
		writeJSON(w, http.StatusOK, UsageResponse{State: state, Reason: reason})
		return
	}
	// The Agents give the scope of a user, and the names of the Agent and
	// user groups. An administrator's report by day, model or Team needs
	// neither, so it does not depend on the Kubernetes API.
	var instances []cetirunv1alpha1.Agent
	if !admin || groupBy == usage.GroupByAgent || groupBy == usage.GroupByUser {
		if instances, err = h.instances.Kube.ListAllInstances(r.Context()); err != nil {
			slog.Error("Usage report: cannot list the Agents", "error", err)
			writeError(w, http.StatusInternalServerError, "internal_error", "Failed to list the Agents")
			return
		}
	}
	scope := usage.Scope{All: admin}
	if !admin {
		scope = callerScope(claims, instances)
	}
	request := usage.Request{
		Scope: scope, Period: period, GroupBy: groupBy, Page: page,
		Filter: usage.Filter{Team: values["team"], User: values["user"], Agent: values["agent"], Model: values["model"], Copilot: copilot},
	}
	var coverage *usage.Coverage
	var coverageErr error
	var wait sync.WaitGroup
	wait.Add(1)
	go func() {
		defer wait.Done()
		coverage, coverageErr = report.Coverage(r.Context(), period, now)
	}()
	result, err := report.Usage(r.Context(), request)
	wait.Wait()
	if err != nil {
		writeUsageError(w, r, claims, err)
		return
	}
	coverage = usableCoverage(r, coverage, coverageErr)
	describeGroups(result.Groups, groupBy, instances)
	writeJSON(w, http.StatusOK, UsageResponse{
		Available: true, Period: usagePeriod(period), GroupBy: string(groupBy), Result: result, Coverage: coverage,
	})
}

// callerScope is the caller's AI Gateway user, verified, and the caller's
// current Agents. The rows of these Agents include their rows from before
// CetiRun v0.2.0, whose AI Gateway user was the owner's alias.
func callerScope(claims auth.Claims, instances []cetirunv1alpha1.Agent) usage.Scope {
	var scope usage.Scope
	if claims.TenantID != "" && claims.ObjectID != "" {
		scope.UserID = strings.ToLower(claims.TenantID + "/" + claims.ObjectID)
	}
	for i := range instances {
		if instances[i].UID != "" && ownsInstance(&instances[i], claims) {
			scope.AgentUIDs = append(scope.AgentUIDs, string(instances[i].UID))
		}
	}
	return scope
}

// describeGroups names the groups from the current Agents: the display name
// of an Agent and whether it exists, and the display name of a user, from
// an Agent of the user other than CetiAdmin.
func describeGroups(groups []usage.Group, groupBy usage.GroupBy, instances []cetirunv1alpha1.Agent) {
	switch groupBy {
	case usage.GroupByAgent:
		byUID := map[string]*cetirunv1alpha1.Agent{}
		for i := range instances {
			byUID[string(instances[i].UID)] = &instances[i]
		}
		for i := range groups {
			if groups[i].Key == "" {
				continue
			}
			instance, current := byUID[groups[i].Key]
			groups[i].Current = &current
			if current {
				groups[i].DisplayName = instance.Annotations[kube.AnnotationAgentDisplayName]
			}
		}
	case usage.GroupByUser:
		names := map[string]string{}
		for i := range instances {
			instance := &instances[i]
			if kube.IsCetiAdmin(instance) || instance.Spec.User.DisplayName == "" {
				continue
			}
			keys := []string{"agent:" + strings.ToLower(string(instance.UID))}
			tenant := instance.Annotations[cetirunv1alpha1.AnnotationOwnerTenantID]
			object := instance.Annotations[cetirunv1alpha1.AnnotationOwnerObjectID]
			if tenant != "" && object != "" {
				keys = append(keys, strings.ToLower(tenant+"/"+object))
			}
			for _, key := range keys {
				if _, ok := names[key]; !ok {
					names[key] = instance.Spec.User.DisplayName
				}
			}
		}
		for i := range groups {
			if name, ok := names[strings.ToLower(groups[i].Key)]; ok {
				groups[i].DisplayName = name
			}
		}
	}
}

// report returns the usage report when it can read the usage, else the
// state and, for a Portal administrator, the reason.
func (h *UsageHandler) report(claims auth.Claims) (UsageReport, string, string) {
	state, reason := UsageStateDisabled, "the usage report is not configured"
	if h.instances.Usage != nil {
		status := h.instances.Usage.Status()
		if status.State == usage.StateReady {
			return h.instances.Usage, "", ""
		}
		state, reason = string(status.State), status.Reason
	} else if h.instances.UsageOff != "" {
		state, reason = string(usage.StateOff), h.instances.UsageOff
	}
	if !claims.IsAdmin {
		reason = ""
	}
	return nil, state, reason
}

func (h *UsageHandler) now() time.Time {
	if h.instances.Now != nil {
		return h.instances.Now()
	}
	return time.Now()
}

// usageParameters reads the query parameters of a usage request: each one
// at most once, and no other.
func usageParameters(w http.ResponseWriter, r *http.Request, allowed ...string) (map[string]string, bool) {
	values := map[string]string{}
	for name, list := range r.URL.Query() {
		if !slices.Contains(allowed, name) {
			writeError(w, http.StatusBadRequest, "invalid_parameter", "This request takes only the parameters "+strings.Join(allowed, ", "))
			return nil, false
		}
		if len(list) != 1 {
			writeError(w, http.StatusBadRequest, "invalid_parameter", "Each parameter of this request is given at most once")
			return nil, false
		}
		values[name] = list[0]
	}
	return values, true
}

func usagePeriod(period usage.Period) *UsagePeriodResponse {
	return &UsagePeriodResponse{FromDay: period.FromDay(), ToDay: period.ToDay()}
}

// usableCoverage returns the coverage, or nil when the Portal cannot read it,
// for example in a logs database without the coverage view. The usage stays
// useful without it, but no zero is then confirmed.
func usableCoverage(r *http.Request, coverage *usage.Coverage, err error) *usage.Coverage {
	if err != nil {
		slog.Warn("Usage report: cannot read the coverage", "path", r.URL.Path, "error", err)
		return nil
	}
	return coverage
}

// writeUsageError answers a refused request with 400, and a failed query
// with 502; only Portal administrators get the error of the query.
func writeUsageError(w http.ResponseWriter, r *http.Request, claims auth.Claims, err error) {
	if usage.IsRequestError(err) {
		writeError(w, http.StatusBadRequest, "invalid_parameter", err.Error())
		return
	}
	slog.Warn("Usage report: cannot read the usage", "path", r.URL.Path, "error", err)
	message := "The Portal cannot read the usage from Azure Data Explorer"
	if claims.IsAdmin {
		message += ": " + err.Error()
	}
	writeError(w, http.StatusBadGateway, "usage_query_failed", message)
}
