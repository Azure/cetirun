// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package usage

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"
)

// GroupBy names the groups of a usage request.
type GroupBy string

// The groups of a usage request.
const (
	GroupByAgent GroupBy = "agent"
	GroupByModel GroupBy = "model"
	GroupByDay   GroupBy = "day"
	GroupByTeam  GroupBy = "team"
	GroupByUser  GroupBy = "user"
)

const (
	// PageSize is the number of groups of a page. A request by day has one
	// page with every day of its period.
	PageSize = 100
	// MaxGroups is the number of groups after which a request has no more
	// pages. The totals still count every row.
	MaxGroups = 1000
	// MaxGaps is the number of coverage gaps that a coverage lists.
	MaxGaps = 100
	// maxValueLength bounds a filter value and the user of a scope.
	maxValueLength = 256
)

var agentUIDPattern = regexp.MustCompile(`^[A-Za-z0-9-]{1,64}$`)

// usageQuery returns the totals of the rows of a scope that match the
// filters, with the number of their groups, and one page of the groups,
// ordered by spend; a request by day orders its groups by day. The scope
// and the filters are query parameters: the Portal computes the scope from
// the verified sign-in. LiteLLM's own probes are left out.
const usageQuery = `declare query_parameters(cluster: string, fromDay: datetime, toDay: datetime, groupBy: string,
    scopeAll: bool = false, scopeUser: string = "", scopeAgents: string = "",
    teamFilter: string = "", userFilter: string = "", agentFilter: string = "", modelFilter: string = "",
    copilotFilter: string = "", pageOffset: long = 0, pageSize: long = 100, maxGroups: long = 1000);
let scopeAgentUids = iff(isempty(scopeAgents), dynamic([]), split(scopeAgents, ","));
let matching = GatewayDailyUsageV2
    | where Cluster == cluster and Day >= fromDay and Day < toDay and CallOrigin != "health_check"
    | where scopeAll or (isnotempty(scopeUser) and UserId =~ scopeUser) or AgentUid in (scopeAgentUids)
    | where isempty(teamFilter) or Team == teamFilter
    | where isempty(userFilter) or UserId == userFilter
    | where isempty(agentFilter) or AgentUid == agentFilter
    | where isempty(modelFilter) or Model == modelFilter
    | where isempty(copilotFilter) or CopilotRoute == tobool(copilotFilter);
let groups = materialize(matching
    | extend Key = case(
        groupBy == "agent", AgentUid,
        groupBy == "model", strcat(Model, iff(CopilotRoute, "\ncopilot", "")),
        groupBy == "day", format_datetime(Day, "yyyy-MM-dd"),
        groupBy == "team", Team,
        UserId)
    | summarize Attempts = sum(Calls), FailedAttempts = sum(FailedCalls), InputTokens = sum(PromptTokens),
        OutputTokens = sum(CompletionTokens), CachedTokens = sum(CachedTokens), Spend = sum(Spend),
        CopilotSpend = sumif(Spend, CopilotRoute), Agent = take_anyif(Agent, isnotempty(Agent)),
        Model = take_any(Model), CopilotRoute = take_any(CopilotRoute),
        Aliases = make_set_if(Owner, isnotempty(Owner), 3)
        by Key);
matching
| summarize Attempts = sum(Calls), FailedAttempts = sum(FailedCalls), InputTokens = sum(PromptTokens),
    OutputTokens = sum(CompletionTokens), CachedTokens = sum(CachedTokens), Spend = sum(Spend),
    CopilotSpend = sumif(Spend, CopilotRoute)
| extend Groups = toscalar(groups | count);
groups
| extend SortSpend = iff(groupBy == "day", 0.0, Spend), SortAttempts = iff(groupBy == "day", long(0), Attempts)
| order by SortSpend desc, SortAttempts desc, Key asc
| serialize Rank = row_number()
| where Rank > pageOffset and Rank <= min_of(pageOffset + pageSize, maxGroups)
| project-away SortSpend, SortAttempts`

// agentUsageQuery returns the totals of one Agent, its usage of each model,
// apart for its owner's GitHub Copilot routes, and its usage of each day.
const agentUsageQuery = `declare query_parameters(cluster: string, fromDay: datetime, toDay: datetime, agentUid: string);
let matching = GatewayDailyUsageV2
    | where Cluster == cluster and Day >= fromDay and Day < toDay and CallOrigin != "health_check"
    | where AgentUid == agentUid;
matching
| summarize Attempts = sum(Calls), FailedAttempts = sum(FailedCalls), InputTokens = sum(PromptTokens),
    OutputTokens = sum(CompletionTokens), CachedTokens = sum(CachedTokens), Spend = sum(Spend),
    CopilotSpend = sumif(Spend, CopilotRoute);
matching
| summarize Attempts = sum(Calls), FailedAttempts = sum(FailedCalls), InputTokens = sum(PromptTokens),
    OutputTokens = sum(CompletionTokens), CachedTokens = sum(CachedTokens), Spend = sum(Spend),
    CopilotSpend = sumif(Spend, CopilotRoute)
    by Model, CopilotRoute
| order by Spend desc, Attempts desc, Model asc, CopilotRoute asc;
matching
| summarize Attempts = sum(Calls), FailedAttempts = sum(FailedCalls), InputTokens = sum(PromptTokens),
    OutputTokens = sum(CompletionTokens), CachedTokens = sum(CachedTokens), Spend = sum(Spend),
    CopilotSpend = sumif(Spend, CopilotRoute)
    by Day
| order by Day asc`

// coverageQuery returns the end of the covered time of a period, the gaps
// before it as runs of 5-minute intervals, and the days with such a gap.
// The daily usage view keeps its totals after the request lines expire, so
// only the reasons of GatewayCoverageGaps() that concern the collection
// count: lines that the logs database removed later are still in the view.
const coverageQuery = `declare query_parameters(cluster: string, fromTime: datetime, toTime: datetime, maxGaps: long = 100);
let step = 5m;
let gaps = materialize(GatewayCoverageGaps(cluster, fromTime, toTime)
    | where Reason in ("collection not observed", "missed heartbeat")
    | summarize Reasons = make_set(Reason) by Interval);
let coveredUntil = toscalar(range Interval from bin(fromTime, step) to toTime - 1tick step step
    | join kind=leftanti gaps on Interval
    | summarize Last = max(Interval)
    | project CoveredUntil = Last + step);
let before = gaps | where isnull(coveredUntil) or Interval < coveredUntil;
let runs = materialize(before
    | order by Interval asc
    | extend Run = row_cumsum(iff(isnull(prev(Interval)) or Interval - prev(Interval) != step, 1, 0))
    | mv-expand Reason = Reasons to typeof(string)
    | summarize From = min(Interval), To = max(Interval) + step, Reasons = make_set(Reason) by Run);
print CoveredUntil = coveredUntil, Gaps = toscalar(runs | count);
runs | order by From asc | take maxGaps | project From, To, Reasons;
before | summarize by Day = startofday(Interval) | order by Day asc`

// Scope is whose rows a request reads. The Portal computes it from the
// verified sign-in: a request never names it.
type Scope struct {
	// All reads every row of the cluster, for Portal administrators.
	All bool
	// UserID reads the rows of this AI Gateway user: the caller's verified
	// <tenant>/<object>.
	UserID string
	// AgentUIDs reads the rows of these Agents: the caller's current Agents.
	AgentUIDs []string
}

func (s Scope) empty() bool {
	return !s.All && s.UserID == "" && len(s.AgentUIDs) == 0
}

// Filter keeps the rows of one Team, AI Gateway user, Agent UID and model.
// An empty value keeps every row.
type Filter struct {
	Team  string `json:"team,omitempty"`
	User  string `json:"user,omitempty"`
	Agent string `json:"agent,omitempty"`
	Model string `json:"model,omitempty"`
	// Copilot keeps the rows of the owners' GitHub Copilot routes when true,
	// and the other rows when false. Nil keeps both.
	Copilot *bool `json:"copilot,omitempty"`
}

// Request asks for the totals of the rows in a scope and a period that
// match the filter, and for a page of their groups.
type Request struct {
	Scope   Scope
	Period  Period
	GroupBy GroupBy
	Filter  Filter
	// Page is the number of the page, from 1. Zero is the first page.
	Page int
}

// Metrics are the usage of a group of rows. The request log writes a line
// for each attempt of a call, so the metrics count answered requests and
// failed attempts, not calls.
type Metrics struct {
	// Answered is the number of answered requests: attempts minus failed
	// attempts. Each answered request has one successful attempt.
	Answered       int64 `json:"answered"`
	FailedAttempts int64 `json:"failedAttempts"`
	InputTokens    int64 `json:"inputTokens"`
	OutputTokens   int64 `json:"outputTokens"`
	CachedTokens   int64 `json:"cachedTokens"`
	// SpendUSD is the spend that the AI Gateway counted for the budgets.
	SpendUSD float64 `json:"spendUSD"`
	// CopilotSpendUSD is the part of SpendUSD on the owners' GitHub Copilot
	// routes: the budget counts the list price of the model, and the
	// owner's Copilot subscription pays for the call.
	CopilotSpendUSD float64 `json:"copilotSpendUSD"`
}

// Group is the usage of one group of rows.
type Group struct {
	// Key is the value of the group: an Agent UID, a model, a day as
	// YYYY-MM-DD, a Team, or an AI Gateway user ID. It is empty for rows
	// without one, such as the calls of keys that belong to no Agent. The
	// two groups of a model, with and without GitHub Copilot routes, have
	// the same key.
	Key string `json:"key"`
	// Copilot marks the group of a model's GitHub Copilot routes.
	Copilot *bool `json:"copilot,omitempty"`
	// Agent is the name of the Agent in the rows of an Agent group.
	Agent string `json:"agent,omitempty"`
	// DisplayName is the display name of a current Agent of an Agent group,
	// or of the owner of a user group. The Portal sets it.
	DisplayName string `json:"displayName,omitempty"`
	// Current tells whether the Agent of an Agent group exists. The Portal
	// sets it.
	Current *bool `json:"current,omitempty"`
	// Aliases are owner aliases in the rows of a user group, at most three.
	Aliases []string `json:"aliases,omitempty"`
	Metrics
}

// Result is the totals of the rows that match a request, and a page of
// their groups.
type Result struct {
	Totals Metrics `json:"totals"`
	// GroupCount is the number of groups of all rows.
	GroupCount int64 `json:"groupCount"`
	Page       int   `json:"page"`
	PageSize   int   `json:"pageSize"`
	// Truncated tells that the groups after MaxGroups have no page. The
	// totals count them.
	Truncated bool    `json:"truncated"`
	Groups    []Group `json:"groups"`
}

// ModelUsage is the usage of one model.
type ModelUsage struct {
	Model string `json:"model"`
	// Copilot marks the usage of the model through the owner's GitHub
	// Copilot routes.
	Copilot bool `json:"copilot"`
	Metrics
}

// DayUsage is the usage of one day.
type DayUsage struct {
	// Day is the day in UTC, as YYYY-MM-DD.
	Day string `json:"day"`
	Metrics
}

// AgentResult is the usage of one Agent: its totals, its usage of each
// model and of each day with rows.
type AgentResult struct {
	Totals Metrics      `json:"totals"`
	Models []ModelUsage `json:"models"`
	Days   []DayUsage   `json:"days"`
}

// Gap is a time without coverage: the AI Gateway heartbeats did not observe
// the collection, or a Pod missed a heartbeat.
type Gap struct {
	From    time.Time `json:"from"`
	To      time.Time `json:"to"`
	Reasons []string  `json:"reasons"`
}

// Coverage tells which times of a period the collection covered. In a
// covered time, zero usage means that no calls were recorded and no
// heartbeat gap was detected: a line lost between two heartbeats that
// arrived leaves no gap.
type Coverage struct {
	// CoveredUntil ends the covered time of the period. It is null when no
	// time of the period is covered.
	CoveredUntil *time.Time `json:"coveredUntil"`
	// Gaps are the times without coverage before CoveredUntil, at most
	// MaxGaps, the earliest; GapCount counts all of them.
	Gaps     []Gap `json:"gaps"`
	GapCount int64 `json:"gapCount"`
	// IncompleteDays are the days whose usage may be incomplete: a gap, or a
	// time after CoveredUntil that has passed. Today is in it with a gap,
	// without covered time, or when its covered time ends more than
	// TailGrace before now.
	IncompleteDays []string `json:"incompleteDays"`
}

// coverageRows is the result of the coverage query, before the days.
type coverageRows struct {
	coveredUntil *time.Time
	gaps         []Gap
	gapCount     int64
	gapDays      map[time.Time]bool
}

var errUnexpectedResult = errors.New("the usage query returned an unexpected result")

func (p Period) validate() error {
	if !p.From.Before(p.To) || p.Days() > MaxDays || !p.From.Equal(startOfDay(p.From)) || !p.To.Equal(startOfDay(p.To)) {
		return &RequestError{fmt.Sprintf("the period must be whole days in UTC, at most %d", MaxDays)}
	}
	return nil
}

func validValue(value string) bool {
	return len(value) <= maxValueLength && !strings.ContainsFunc(value, unicode.IsControl)
}

func (request Request) validate() error {
	if err := request.Period.validate(); err != nil {
		return err
	}
	switch request.GroupBy {
	case GroupByAgent, GroupByModel, GroupByDay, GroupByTeam, GroupByUser:
	default:
		return &RequestError{"groupBy must be agent, model, day, team or user"}
	}
	for _, value := range []string{request.Filter.Team, request.Filter.User, request.Filter.Agent, request.Filter.Model, request.Scope.UserID} {
		if !validValue(value) {
			return &RequestError{fmt.Sprintf("a filter must have at most %d characters and no control characters", maxValueLength)}
		}
	}
	for _, uid := range request.Scope.AgentUIDs {
		if !agentUIDPattern.MatchString(uid) {
			return &RequestError{"the scope has an invalid Agent UID"}
		}
	}
	return nil
}

func (request Request) pages() (pageSize, maxGroups int) {
	if request.GroupBy == GroupByDay {
		return MaxDays, MaxDays
	}
	return PageSize, MaxGroups
}

func cacheKey(parts ...any) string {
	data, err := json.Marshal(parts)
	if err != nil {
		panic(err)
	}
	return string(data)
}

func formatTime(t time.Time) string {
	return t.UTC().Format(time.RFC3339Nano)
}

// Usage returns the totals of the rows in the scope and the period that
// match the filter, and a page of their groups. A request whose scope holds
// no user and no Agent reads nothing.
func (r *Report) Usage(ctx context.Context, request Request) (*Result, error) {
	if err := request.validate(); err != nil {
		return nil, err
	}
	pageSize, maxGroups := request.pages()
	page := max(request.Page, 1)
	if (page-1)*pageSize >= maxGroups {
		return nil, &RequestError{fmt.Sprintf("page must be a number from 1 to %d", maxGroups/pageSize)}
	}
	result := &Result{Page: page, PageSize: pageSize, Groups: []Group{}}
	if request.Scope.empty() {
		return result, nil
	}
	agentUIDs := slices.Clone(request.Scope.AgentUIDs)
	slices.Sort(agentUIDs)
	agentUIDs = slices.Compact(agentUIDs)
	userID := strings.ToLower(request.Scope.UserID)
	key := cacheKey("usage", request.Scope.All, userID, agentUIDs, request.Period.From, request.Period.To,
		request.GroupBy, request.Filter, page)
	if cached, ok := r.cache.get(key); ok {
		return cached.(*Result).clone(), nil
	}
	copilotFilter := ""
	if request.Filter.Copilot != nil {
		copilotFilter = strconv.FormatBool(*request.Filter.Copilot)
	}
	tables, err := r.querier.Query(ctx, usageQuery, map[string]string{
		"cluster":       r.settings.Cluster,
		"fromDay":       formatTime(request.Period.From),
		"toDay":         formatTime(request.Period.To),
		"groupBy":       string(request.GroupBy),
		"scopeAll":      strconv.FormatBool(request.Scope.All),
		"scopeUser":     userID,
		"scopeAgents":   strings.Join(agentUIDs, ","),
		"teamFilter":    request.Filter.Team,
		"userFilter":    request.Filter.User,
		"agentFilter":   request.Filter.Agent,
		"modelFilter":   request.Filter.Model,
		"copilotFilter": copilotFilter,
		"pageOffset":    strconv.Itoa((page - 1) * pageSize),
		"pageSize":      strconv.Itoa(pageSize),
		"maxGroups":     strconv.Itoa(maxGroups),
	})
	if err != nil {
		return nil, err
	}
	if len(tables) != 2 || len(tables[0].Rows) != 1 {
		return nil, errUnexpectedResult
	}
	totals := readTable(tables[0])
	if result.Totals, err = totals.metrics(0); err != nil {
		return nil, err
	}
	if result.GroupCount, err = totals.long(0, "Groups"); err != nil {
		return nil, err
	}
	result.Truncated = result.GroupCount > int64(maxGroups)
	groups := readTable(tables[1])
	for i := range tables[1].Rows {
		group, err := groups.group(i, request.GroupBy)
		if err != nil {
			return nil, err
		}
		result.Groups = append(result.Groups, group)
	}
	r.cache.put(key, result.clone())
	return result, nil
}

// AgentUsage returns the usage of one Agent in the period: its totals, its
// usage of each model and of each day with rows.
func (r *Report) AgentUsage(ctx context.Context, agentUID string, period Period) (*AgentResult, error) {
	if err := period.validate(); err != nil {
		return nil, err
	}
	if !agentUIDPattern.MatchString(agentUID) {
		return nil, &RequestError{"the Agent UID is invalid"}
	}
	key := cacheKey("agent", agentUID, period.From, period.To)
	if cached, ok := r.cache.get(key); ok {
		return cached.(*AgentResult).clone(), nil
	}
	tables, err := r.querier.Query(ctx, agentUsageQuery, map[string]string{
		"cluster":  r.settings.Cluster,
		"fromDay":  formatTime(period.From),
		"toDay":    formatTime(period.To),
		"agentUid": agentUID,
	})
	if err != nil {
		return nil, err
	}
	if len(tables) != 3 || len(tables[0].Rows) != 1 {
		return nil, errUnexpectedResult
	}
	result := &AgentResult{Models: []ModelUsage{}, Days: []DayUsage{}}
	if result.Totals, err = readTable(tables[0]).metrics(0); err != nil {
		return nil, err
	}
	models := readTable(tables[1])
	for i := range tables[1].Rows {
		usage := ModelUsage{}
		if usage.Model, err = models.text(i, "Model"); err != nil {
			return nil, err
		}
		if usage.Copilot, err = models.boolean(i, "CopilotRoute"); err != nil {
			return nil, err
		}
		if usage.Metrics, err = models.metrics(i); err != nil {
			return nil, err
		}
		result.Models = append(result.Models, usage)
	}
	days := readTable(tables[2])
	for i := range tables[2].Rows {
		day, err := days.time(i, "Day")
		if err != nil || day == nil {
			return nil, errUnexpectedResult
		}
		usage := DayUsage{Day: day.Format(dayLayout)}
		if usage.Metrics, err = days.metrics(i); err != nil {
			return nil, err
		}
		result.Days = append(result.Days, usage)
	}
	r.cache.put(key, result.clone())
	return result, nil
}

// Coverage returns the coverage of the period up to now.
func (r *Report) Coverage(ctx context.Context, period Period, now time.Time) (*Coverage, error) {
	if err := period.validate(); err != nil {
		return nil, err
	}
	now = now.UTC()
	end := period.To
	if now.Before(end) {
		end = now
	}
	if !end.After(period.From) {
		return nil, &RequestError{"the period has not started"}
	}
	key := cacheKey("coverage", period.From, period.To)
	var rows *coverageRows
	if cached, ok := r.cache.get(key); ok {
		rows = cached.(*coverageRows)
	} else {
		tables, err := r.querier.Query(ctx, coverageQuery, map[string]string{
			"cluster":  r.settings.Cluster,
			"fromTime": formatTime(period.From),
			"toTime":   formatTime(end),
			"maxGaps":  strconv.Itoa(MaxGaps),
		})
		if err != nil {
			return nil, err
		}
		if rows, err = readCoverage(tables, end); err != nil {
			return nil, err
		}
		r.cache.put(key, rows)
	}
	coverage := &Coverage{Gaps: slices.Clone(rows.gaps), GapCount: rows.gapCount, IncompleteDays: []string{}}
	if rows.coveredUntil != nil {
		coveredUntil := *rows.coveredUntil
		coverage.CoveredUntil = &coveredUntil
	}
	today := startOfDay(now)
	for day := period.From; day.Before(period.To); day = day.AddDate(0, 0, 1) {
		if rows.gapDays[day] || !coveredDay(day, today, now, coverage.CoveredUntil) {
			coverage.IncompleteDays = append(coverage.IncompleteDays, day.Format(dayLayout))
		}
	}
	return coverage, nil
}

// TailGrace is how far the covered time can end before now while the
// collection works: an interval is judged with the heartbeats of the next
// one, they arrive about a minute later, and the Portal keeps the coverage
// for up to 5 minutes. A longer unobserved tail makes today incomplete.
const TailGrace = 20 * time.Minute

// coveredDay reports whether the coverage reaches the end of a day: a day
// that has passed needs coverage to its end, and today coverage up to
// TailGrace before now.
func coveredDay(day, today, now time.Time, coveredUntil *time.Time) bool {
	switch {
	case coveredUntil == nil || !day.Before(*coveredUntil):
		return false
	case day.Before(today):
		return !day.AddDate(0, 0, 1).After(*coveredUntil)
	default:
		return now.Sub(*coveredUntil) <= TailGrace
	}
}

func readCoverage(tables []Table, end time.Time) (*coverageRows, error) {
	if len(tables) != 3 || len(tables[0].Rows) != 1 {
		return nil, errUnexpectedResult
	}
	summary := readTable(tables[0])
	coveredUntil, err := summary.time(0, "CoveredUntil")
	if err != nil {
		return nil, err
	}
	// The covered intervals end on 5-minute boundaries; the last one can
	// end after the end of the period.
	if coveredUntil != nil && coveredUntil.After(end) {
		coveredUntil = &end
	}
	rows := &coverageRows{coveredUntil: coveredUntil, gaps: []Gap{}, gapDays: map[time.Time]bool{}}
	if rows.gapCount, err = summary.long(0, "Gaps"); err != nil {
		return nil, err
	}
	gaps := readTable(tables[1])
	for i := range tables[1].Rows {
		from, err := gaps.time(i, "From")
		if err != nil || from == nil {
			return nil, errUnexpectedResult
		}
		to, err := gaps.time(i, "To")
		if err != nil || to == nil {
			return nil, errUnexpectedResult
		}
		reasons, err := gaps.texts(i, "Reasons")
		if err != nil {
			return nil, err
		}
		slices.Sort(reasons)
		rows.gaps = append(rows.gaps, Gap{From: *from, To: *to, Reasons: reasons})
	}
	days := readTable(tables[2])
	for i := range tables[2].Rows {
		day, err := days.time(i, "Day")
		if err != nil || day == nil {
			return nil, errUnexpectedResult
		}
		rows.gapDays[startOfDay(*day)] = true
	}
	return rows, nil
}

func (r *Result) clone() *Result {
	copied := *r
	copied.Groups = make([]Group, len(r.Groups))
	for i, group := range r.Groups {
		group.Aliases = slices.Clone(group.Aliases)
		if group.Copilot != nil {
			copilot := *group.Copilot
			group.Copilot = &copilot
		}
		if group.Current != nil {
			current := *group.Current
			group.Current = &current
		}
		copied.Groups[i] = group
	}
	return &copied
}

func (r *AgentResult) clone() *AgentResult {
	copied := *r
	copied.Models = slices.Clone(r.Models)
	copied.Days = slices.Clone(r.Days)
	return &copied
}

// tableReader reads the values of a result table by column name.
type tableReader struct {
	table   Table
	columns map[string]int
}

func readTable(table Table) tableReader {
	columns := map[string]int{}
	for i, column := range table.Columns {
		columns[column.Name] = i
	}
	return tableReader{table: table, columns: columns}
}

func (r tableReader) value(row int, column string) (any, error) {
	index, ok := r.columns[column]
	if !ok || row >= len(r.table.Rows) {
		return nil, fmt.Errorf("the usage query returned no column %s", column)
	}
	return r.table.Rows[row][index], nil
}

func (r tableReader) long(row int, column string) (int64, error) {
	value, err := r.value(row, column)
	if err != nil || value == nil {
		return 0, err
	}
	if number, ok := value.(json.Number); ok {
		if n, err := number.Int64(); err == nil {
			return n, nil
		}
	}
	return 0, fmt.Errorf("the usage query returned a column %s that is not a whole number", column)
}

func (r tableReader) real(row int, column string) (float64, error) {
	value, err := r.value(row, column)
	if err != nil || value == nil {
		return 0, err
	}
	var text string
	switch v := value.(type) {
	case json.Number:
		text = v.String()
	case string:
		// Kusto returns decimal values as strings.
		text = v
	default:
		return 0, fmt.Errorf("the usage query returned a column %s that is not a number", column)
	}
	n, err := strconv.ParseFloat(text, 64)
	if err != nil {
		return 0, fmt.Errorf("the usage query returned a column %s that is not a number", column)
	}
	return n, nil
}

func (r tableReader) text(row int, column string) (string, error) {
	value, err := r.value(row, column)
	if err != nil || value == nil {
		return "", err
	}
	text, ok := value.(string)
	if !ok {
		return "", fmt.Errorf("the usage query returned a column %s that is not text", column)
	}
	return text, nil
}

func (r tableReader) boolean(row int, column string) (bool, error) {
	value, err := r.value(row, column)
	if err != nil || value == nil {
		return false, err
	}
	b, ok := value.(bool)
	if !ok {
		return false, fmt.Errorf("the usage query returned a column %s that is not true or false", column)
	}
	return b, nil
}

func (r tableReader) texts(row int, column string) ([]string, error) {
	value, err := r.value(row, column)
	if err != nil || value == nil {
		return []string{}, err
	}
	items, ok := value.([]any)
	if !ok {
		return nil, fmt.Errorf("the usage query returned a column %s that is not a list", column)
	}
	texts := make([]string, 0, len(items))
	for _, item := range items {
		text, ok := item.(string)
		if !ok {
			return nil, fmt.Errorf("the usage query returned a column %s that is not a list of text", column)
		}
		texts = append(texts, text)
	}
	return texts, nil
}

func (r tableReader) time(row int, column string) (*time.Time, error) {
	value, err := r.value(row, column)
	if err != nil || value == nil {
		return nil, err
	}
	text, ok := value.(string)
	if !ok {
		return nil, fmt.Errorf("the usage query returned a column %s that is not a time", column)
	}
	t, err := time.Parse(time.RFC3339Nano, text)
	if err != nil {
		return nil, fmt.Errorf("the usage query returned a column %s that is not a time", column)
	}
	t = t.UTC()
	return &t, nil
}

func (r tableReader) metrics(row int) (Metrics, error) {
	var metrics Metrics
	attempts, err := r.long(row, "Attempts")
	if err != nil {
		return metrics, err
	}
	if metrics.FailedAttempts, err = r.long(row, "FailedAttempts"); err != nil {
		return metrics, err
	}
	metrics.Answered = attempts - metrics.FailedAttempts
	if metrics.InputTokens, err = r.long(row, "InputTokens"); err != nil {
		return metrics, err
	}
	if metrics.OutputTokens, err = r.long(row, "OutputTokens"); err != nil {
		return metrics, err
	}
	if metrics.CachedTokens, err = r.long(row, "CachedTokens"); err != nil {
		return metrics, err
	}
	if metrics.SpendUSD, err = r.real(row, "Spend"); err != nil {
		return metrics, err
	}
	if metrics.CopilotSpendUSD, err = r.real(row, "CopilotSpend"); err != nil {
		return metrics, err
	}
	return metrics, nil
}

func (r tableReader) group(row int, groupBy GroupBy) (Group, error) {
	var group Group
	var err error
	if group.Metrics, err = r.metrics(row); err != nil {
		return group, err
	}
	switch groupBy {
	case GroupByAgent:
		if group.Key, err = r.text(row, "Key"); err != nil {
			return group, err
		}
		group.Agent, err = r.text(row, "Agent")
	case GroupByModel:
		if group.Key, err = r.text(row, "Model"); err != nil {
			return group, err
		}
		var copilot bool
		copilot, err = r.boolean(row, "CopilotRoute")
		group.Copilot = &copilot
	case GroupByUser:
		if group.Key, err = r.text(row, "Key"); err != nil {
			return group, err
		}
		group.Aliases, err = r.texts(row, "Aliases")
		slices.Sort(group.Aliases)
	default:
		group.Key, err = r.text(row, "Key")
	}
	return group, err
}
