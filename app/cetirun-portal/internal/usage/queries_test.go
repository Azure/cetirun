// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package usage

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"
)

// result builds a result table from columns as "Name:type" and rows.
func result(columns string, rows ...[]any) Table {
	table := Table{Rows: [][]any{}}
	for _, column := range strings.Split(columns, ",") {
		name, kind, _ := strings.Cut(column, ":")
		table.Columns = append(table.Columns, Column{Name: name, Type: kind})
	}
	table.Rows = append(table.Rows, rows...)
	return table
}

func answer(tables ...Table) func() ([]Table, error) {
	return func() ([]Table, error) { return tables, nil }
}

const metricColumns = "Attempts:long,FailedAttempts:long,InputTokens:long,OutputTokens:long,CachedTokens:long,Spend:real,CopilotSpend:real"

// metricValues are the metric columns of a row as Kusto returns them: whole
// numbers and reals as JSON numbers.
func metricValues(attempts, failed int, spend, copilot string) []any {
	return []any{json.Number(fmt.Sprint(attempts)), json.Number(fmt.Sprint(failed)), json.Number("1200"),
		json.Number("300"), json.Number("800"), json.Number(spend), json.Number(copilot)}
}

func groupColumns() string {
	return "Key:string," + metricColumns + ",Agent:string,Model:string,CopilotRoute:bool,Aliases:dynamic,Rank:long"
}

func groupRow(key string, attempts int, spend string, agent, model string, copilot bool, aliases []any, rank int) []any {
	row := append([]any{key}, metricValues(attempts, 1, spend, "0")...)
	return append(row, agent, model, copilot, aliases, json.Number(fmt.Sprint(rank)))
}

func totals(attempts, failed int, spend string, groups int) Table {
	return result(metricColumns+",Groups:long", append(metricValues(attempts, failed, spend, "0.25"), json.Number(fmt.Sprint(groups))))
}

var november = Period{From: time.Date(2026, 11, 1, 0, 0, 0, 0, time.UTC), To: time.Date(2026, 11, 30, 0, 0, 0, 0, time.UTC)}

func TestUsageSendsTheScopeAndTheFiltersAsParameters(t *testing.T) {
	querier := &fakeQuerier{answers: []func() ([]Table, error){answer(
		totals(12, 2, "0.5", 150),
		result(groupColumns(), groupRow("a-uid", 7, "0.4", "sm-oc", "gpt-5.4-nano", false, nil, 101)),
	)}}
	report := New(settings, querier, nil)
	request := Request{
		Scope:  Scope{UserID: "TENANT/OBJECT", AgentUIDs: []string{"b-uid", "a-uid", "b-uid"}},
		Period: november, GroupBy: GroupByAgent, Filter: Filter{Model: "gpt-5.4-nano"}, Page: 2,
	}
	got, err := report.Usage(context.Background(), request)
	if err != nil {
		t.Fatal(err)
	}
	if querier.queries[0] != usageQuery {
		t.Fatalf("query %q", querier.queries[0])
	}
	want := map[string]string{
		"cluster": "sm", "fromDay": "2026-11-01T00:00:00Z", "toDay": "2026-11-30T00:00:00Z", "groupBy": "agent",
		"scopeAll": "false", "scopeUser": "tenant/object", "scopeAgents": "a-uid,b-uid",
		"teamFilter": "", "userFilter": "", "agentFilter": "", "modelFilter": "gpt-5.4-nano", "copilotFilter": "",
		"pageOffset": "100", "pageSize": "100", "maxGroups": "1000",
	}
	if !reflect.DeepEqual(querier.parameters[0], want) {
		t.Fatalf("parameters %v", querier.parameters[0])
	}
	wantResult := &Result{
		Totals:     Metrics{Answered: 10, FailedAttempts: 2, InputTokens: 1200, OutputTokens: 300, CachedTokens: 800, SpendUSD: 0.5, CopilotSpendUSD: 0.25},
		GroupCount: 150, Page: 2, PageSize: 100,
		Groups: []Group{{Key: "a-uid", Agent: "sm-oc", Metrics: Metrics{
			Answered: 6, FailedAttempts: 1, InputTokens: 1200, OutputTokens: 300, CachedTokens: 800, SpendUSD: 0.4}}},
	}
	if !reflect.DeepEqual(got, wantResult) {
		t.Fatalf("result %+v", got)
	}

	// The same request again comes from the cache, and a change of a
	// returned result does not reach the cache.
	got.Groups[0].Agent = "changed"
	again, err := report.Usage(context.Background(), request)
	if err != nil || len(querier.queries) != 1 || !reflect.DeepEqual(again, wantResult) {
		t.Fatalf("cached result %+v, %v, %d queries", again, err, len(querier.queries))
	}
	again.Groups[0].Agent = "changed again"
	if third, err := report.Usage(context.Background(), request); err != nil || !reflect.DeepEqual(third, wantResult) {
		t.Fatalf("cached result after a change %+v, %v", third, err)
	}
	// Another scope, filter or page is another query.
	copilot, shared := true, false
	for _, other := range []Request{
		{Scope: Scope{UserID: "tenant/other", AgentUIDs: request.Scope.AgentUIDs}, Period: november, GroupBy: GroupByAgent, Filter: request.Filter, Page: 2},
		{Scope: Scope{UserID: "tenant/object"}, Period: november, GroupBy: GroupByAgent, Filter: request.Filter, Page: 2},
		{Scope: request.Scope, Period: november, GroupBy: GroupByAgent, Page: 2},
		{Scope: request.Scope, Period: november, GroupBy: GroupByAgent, Filter: request.Filter, Page: 1},
		{Scope: Scope{All: true}, Period: november, GroupBy: GroupByAgent, Filter: request.Filter, Page: 2},
		{Scope: request.Scope, Period: november, GroupBy: GroupByAgent, Filter: Filter{Model: "gpt-5.4-nano", Copilot: &copilot}, Page: 2},
		{Scope: request.Scope, Period: november, GroupBy: GroupByAgent, Filter: Filter{Model: "gpt-5.4-nano", Copilot: &shared}, Page: 2},
	} {
		before := len(querier.queries)
		if _, err := report.Usage(context.Background(), other); err != nil || len(querier.queries) != before+1 {
			t.Fatalf("request %+v: %v, %d queries", other, err, len(querier.queries))
		}
	}
	// The route filter keeps the rows of the owners' GitHub Copilot routes, or
	// the other rows.
	if got := querier.parameters[len(querier.parameters)-2]["copilotFilter"]; got != "true" {
		t.Fatalf("Copilot routes: copilotFilter %q", got)
	}
	if got := querier.parameters[len(querier.parameters)-1]["copilotFilter"]; got != "false" {
		t.Fatalf("other routes: copilotFilter %q", got)
	}
}

func TestUsageReadsEachKindOfGroup(t *testing.T) {
	copilot, shared := true, false
	for _, tc := range []struct {
		groupBy GroupBy
		row     []any
		want    Group
	}{
		{GroupByModel, groupRow("claude\ncopilot", 3, "0.1", "", "claude", true, nil, 1),
			Group{Key: "claude", Copilot: &copilot}},
		{GroupByModel, groupRow("claude", 3, "0.1", "", "claude", false, nil, 1),
			Group{Key: "claude", Copilot: &shared}},
		{GroupByUser, groupRow("tenant/object", 3, "0.1", "sm-oc", "m", false, []any{"zoe", "al"}, 1),
			Group{Key: "tenant/object", Aliases: []string{"al", "zoe"}}},
		{GroupByDay, groupRow("2026-11-03", 3, "0.1", "sm-oc", "m", false, nil, 1), Group{Key: "2026-11-03"}},
		{GroupByTeam, groupRow("", 3, "0.1", "sm-oc", "m", false, nil, 1), Group{Key: ""}},
		{GroupByAgent, groupRow("", 3, "0.1", "", "m", false, nil, 1), Group{Key: ""}},
	} {
		querier := &fakeQuerier{answers: []func() ([]Table, error){answer(totals(3, 1, "0.1", 1), result(groupColumns(), tc.row))}}
		got, err := New(settings, querier, nil).Usage(context.Background(), Request{Scope: Scope{All: true}, Period: november, GroupBy: tc.groupBy})
		if err != nil {
			t.Fatal(err)
		}
		tc.want.Metrics = Metrics{Answered: 2, FailedAttempts: 1, InputTokens: 1200, OutputTokens: 300, CachedTokens: 800, SpendUSD: 0.1}
		if !reflect.DeepEqual(got.Groups, []Group{tc.want}) {
			t.Fatalf("%s: groups %+v", tc.groupBy, got.Groups)
		}
		if got := querier.parameters[0]; got["groupBy"] != string(tc.groupBy) || got["scopeAll"] != "true" {
			t.Fatalf("%s: parameters %v", tc.groupBy, got)
		}
	}
}

func TestUsageBoundsThePages(t *testing.T) {
	querier := &fakeQuerier{answers: []func() ([]Table, error){answer(totals(2000, 0, "9", 1001), result(groupColumns()))}}
	report := New(settings, querier, nil)
	got, err := report.Usage(context.Background(), Request{Scope: Scope{All: true}, Period: november, GroupBy: GroupByUser, Page: 10})
	if err != nil {
		t.Fatal(err)
	}
	if !got.Truncated || got.GroupCount != 1001 || querier.parameters[0]["pageOffset"] != "900" {
		t.Fatalf("result %+v, parameters %v", got, querier.parameters[0])
	}
	for _, request := range []Request{
		{Scope: Scope{All: true}, Period: november, GroupBy: GroupByUser, Page: 11},
		{Scope: Scope{All: true}, Period: november, GroupBy: GroupByDay, Page: 2},
	} {
		if _, err := report.Usage(context.Background(), request); !IsRequestError(err) {
			t.Fatalf("page %d of %s: %v", request.Page, request.GroupBy, err)
		}
	}
	// A request by day has every day of its period on one page.
	if _, err := report.Usage(context.Background(), Request{Scope: Scope{All: true}, Period: november, GroupBy: GroupByDay}); err != nil {
		t.Fatal(err)
	}
	if got := querier.parameters[len(querier.parameters)-1]; got["pageSize"] != "400" || got["maxGroups"] != "400" || got["pageOffset"] != "0" {
		t.Fatalf("parameters by day %v", got)
	}
}

func TestUsageOfAnEmptyScopeReadsNothing(t *testing.T) {
	querier := &fakeQuerier{}
	got, err := New(settings, querier, nil).Usage(context.Background(), Request{Period: november, GroupBy: GroupByAgent})
	want := &Result{Page: 1, PageSize: PageSize, Groups: []Group{}}
	if err != nil || !reflect.DeepEqual(got, want) || len(querier.queries) != 0 {
		t.Fatalf("result %+v, %v, %d queries", got, err, len(querier.queries))
	}
}

func TestUsageRefusesInvalidRequests(t *testing.T) {
	// A request that passed would read this answer.
	report := New(settings, &fakeQuerier{answers: []func() ([]Table, error){answer(totals(1, 0, "1", 0), result(groupColumns()))}}, nil)
	valid := Request{Scope: Scope{All: true}, Period: november, GroupBy: GroupByAgent}
	for name, change := range map[string]func(*Request){
		"grouping":          func(r *Request) { r.GroupBy = "owner" },
		"long filter":       func(r *Request) { r.Filter.Model = strings.Repeat("m", 257) },
		"control character": func(r *Request) { r.Filter.Team = "team\nother" },
		"invalid Agent UID": func(r *Request) { r.Scope = Scope{AgentUIDs: []string{"a,b"}} },
		"part of a day":     func(r *Request) { r.Period.From = r.Period.From.Add(time.Hour) },
		"too many days":     func(r *Request) { r.Period.From = r.Period.To.AddDate(0, 0, -401) },
		"empty period":      func(r *Request) { r.Period.To = r.Period.From },
	} {
		request := valid
		change(&request)
		if _, err := report.Usage(context.Background(), request); !IsRequestError(err) {
			t.Errorf("%s: %v", name, err)
		}
	}
	if _, err := report.AgentUsage(context.Background(), "uid,other", november); !IsRequestError(err) {
		t.Errorf("Agent UID: %v", err)
	}
}

func TestUsageReportsQueryErrorsAndUnexpectedResults(t *testing.T) {
	failure := &QueryError{Status: 429, Code: "TooManyRequests"}
	for name, reply := range map[string]func() ([]Table, error){
		"error":        func() ([]Table, error) { return nil, failure },
		"one table":    answer(totals(1, 0, "1", 1)),
		"no totals":    answer(result(metricColumns+",Groups:long"), result(groupColumns())),
		"text number":  answer(result(metricColumns+",Groups:long", append(metricValues(1, 0, "1", "0"), "many")), result(groupColumns())),
		"missing data": answer(result("Attempts:long", []any{json.Number("1")}), result(groupColumns())),
	} {
		_, err := New(settings, &fakeQuerier{answers: []func() ([]Table, error){reply}}, nil).
			Usage(context.Background(), Request{Scope: Scope{All: true}, Period: november, GroupBy: GroupByAgent})
		if err == nil || IsRequestError(err) || (name == "error" && !errors.Is(err, failure)) {
			t.Errorf("%s: %v", name, err)
		}
	}
	// A failed query is not kept.
	querier := &fakeQuerier{answers: []func() ([]Table, error){
		func() ([]Table, error) { return nil, failure },
		answer(totals(1, 0, "1", 0), result(groupColumns())),
	}}
	report := New(settings, querier, nil)
	request := Request{Scope: Scope{All: true}, Period: november, GroupBy: GroupByAgent}
	if _, err := report.Usage(context.Background(), request); err == nil {
		t.Fatal("no error")
	}
	if _, err := report.Usage(context.Background(), request); err != nil || len(querier.queries) != 2 {
		t.Fatalf("%v, %d queries", err, len(querier.queries))
	}
}

func TestAgentUsageReadsItsModelsAndDays(t *testing.T) {
	querier := &fakeQuerier{answers: []func() ([]Table, error){answer(
		result(metricColumns, metricValues(9, 1, "0.6", "0.2")),
		result("Model:string,CopilotRoute:bool,"+metricColumns,
			append([]any{"gpt-6-sol", false}, metricValues(5, 1, "0.4", "0")...),
			append([]any{"claude", true}, metricValues(4, 0, "0.2", "0.2")...)),
		result("Day:datetime,"+metricColumns,
			append([]any{"2026-11-03T00:00:00Z"}, metricValues(9, 1, "0.6", "0.2")...)),
	)}}
	report := New(settings, querier, nil)
	got, err := report.AgentUsage(context.Background(), "a-uid", november)
	if err != nil {
		t.Fatal(err)
	}
	metrics := func(attempts, failed int64, spend, copilot float64) Metrics {
		return Metrics{Answered: attempts - failed, FailedAttempts: failed, InputTokens: 1200, OutputTokens: 300,
			CachedTokens: 800, SpendUSD: spend, CopilotSpendUSD: copilot}
	}
	want := &AgentResult{
		Totals: metrics(9, 1, 0.6, 0.2),
		Models: []ModelUsage{{Model: "gpt-6-sol", Metrics: metrics(5, 1, 0.4, 0)}, {Model: "claude", Copilot: true, Metrics: metrics(4, 0, 0.2, 0.2)}},
		Days:   []DayUsage{{Day: "2026-11-03", Metrics: metrics(9, 1, 0.6, 0.2)}},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("result %+v", got)
	}
	wantParameters := map[string]string{"cluster": "sm", "fromDay": "2026-11-01T00:00:00Z", "toDay": "2026-11-30T00:00:00Z", "agentUid": "a-uid"}
	if querier.queries[0] != agentUsageQuery || !reflect.DeepEqual(querier.parameters[0], wantParameters) {
		t.Fatalf("query %q, parameters %v", querier.queries[0], querier.parameters[0])
	}
	got.Models[0].Model = "changed"
	if again, err := report.AgentUsage(context.Background(), "a-uid", november); err != nil || !reflect.DeepEqual(again, want) || len(querier.queries) != 1 {
		t.Fatalf("cached result %+v, %v, %d queries", again, err, len(querier.queries))
	}
}

func coverageAnswer(coveredUntil any, gapCount int, gaps [][]any, days ...string) func() ([]Table, error) {
	dayRows := [][]any{}
	for _, day := range days {
		dayRows = append(dayRows, []any{day + "T00:00:00Z"})
	}
	return answer(
		result("CoveredUntil:datetime,Gaps:long", []any{coveredUntil, json.Number(fmt.Sprint(gapCount))}),
		result("From:datetime,To:datetime,Reasons:dynamic", gaps...),
		result("Day:datetime", dayRows...),
	)
}

func TestCoverageListsTheGapsAndTheIncompleteDays(t *testing.T) {
	period := Period{From: time.Date(2026, 11, 26, 0, 0, 0, 0, time.UTC), To: time.Date(2026, 11, 30, 0, 0, 0, 0, time.UTC)}
	now := time.Date(2026, 11, 29, 10, 2, 0, 0, time.UTC)
	at := func(day, clock string) time.Time {
		t, err := time.Parse(time.RFC3339, "2026-11-"+day+"T"+clock+":00Z")
		if err != nil {
			panic(err)
		}
		return t
	}
	gaps := [][]any{
		{"2026-11-26T00:00:00Z", "2026-11-27T09:50:00Z", []any{"collection not observed"}},
		{"2026-11-27T13:15:00Z", "2026-11-27T13:25:00Z", []any{"missed heartbeat", "collection not observed"}},
	}
	querier := &fakeQuerier{answers: []func() ([]Table, error){coverageAnswer("2026-11-29T10:00:00Z", 2, gaps, "2026-11-26", "2026-11-27")}}
	report := New(settings, querier, nil)
	got, err := report.Coverage(context.Background(), period, now)
	if err != nil {
		t.Fatal(err)
	}
	coveredUntil := at("29", "10:00")
	want := &Coverage{
		CoveredUntil: &coveredUntil,
		Gaps: []Gap{
			{From: at("26", "00:00"), To: at("27", "09:50"), Reasons: []string{"collection not observed"}},
			{From: at("27", "13:15"), To: at("27", "13:25"), Reasons: []string{"collection not observed", "missed heartbeat"}},
		},
		GapCount: 2,
		// The 28th is covered to its end; today is covered up to 10:00.
		IncompleteDays: []string{"2026-11-26", "2026-11-27"},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("coverage %+v", got)
	}
	wantParameters := map[string]string{"cluster": "sm", "fromTime": "2026-11-26T00:00:00Z", "toTime": "2026-11-29T10:02:00Z", "maxGaps": "100"}
	if querier.queries[0] != coverageQuery || !reflect.DeepEqual(querier.parameters[0], wantParameters) {
		t.Fatalf("query %q, parameters %v", querier.queries[0], querier.parameters[0])
	}
	// The kept rows give the days again for a later time: a day later, the
	// 29th has passed without coverage after 10:00.
	later, err := report.Coverage(context.Background(), period, now.Add(24*time.Hour))
	if err != nil || len(querier.queries) != 1 || !reflect.DeepEqual(later.IncompleteDays, []string{"2026-11-26", "2026-11-27", "2026-11-29"}) {
		t.Fatalf("later coverage %+v, %v, %d queries", later, err, len(querier.queries))
	}
	// Half an hour later today, the unobserved tail after 10:00 outlasts the
	// grace period: today is incomplete although its morning is covered.
	tail, err := report.Coverage(context.Background(), period, now.Add(30*time.Minute))
	if err != nil || len(querier.queries) != 1 || !reflect.DeepEqual(tail.IncompleteDays, []string{"2026-11-26", "2026-11-27", "2026-11-29"}) {
		t.Fatalf("coverage with a long tail %+v, %v, %d queries", tail, err, len(querier.queries))
	}

	for _, tc := range []struct {
		name         string
		coveredUntil any
		wantUntil    *time.Time
		wantDays     []string
	}{
		// The collection stopped on the 28th at 15:00: the rest of the 28th
		// and today have no coverage.
		{"stopped", "2026-11-28T15:00:00Z", ptr(at("28", "15:00")), []string{"2026-11-28", "2026-11-29"}},
		// No time of the period is covered.
		{"none", nil, nil, []string{"2026-11-26", "2026-11-27", "2026-11-28", "2026-11-29"}},
		// The last covered interval ends after now.
		{"clamped", "2026-11-29T10:05:00Z", ptr(now), []string{}},
		// The collection stopped this morning: the coverage ends 32 minutes
		// before now, longer than the grace period.
		{"stopped today", "2026-11-29T09:30:00Z", ptr(at("29", "09:30")), []string{"2026-11-29"}},
		// The coverage ends 17 minutes before now, within the grace period.
		{"trailing", "2026-11-29T09:45:00Z", ptr(at("29", "09:45")), []string{}},
	} {
		querier := &fakeQuerier{answers: []func() ([]Table, error){coverageAnswer(tc.coveredUntil, 0, nil)}}
		got, err := New(settings, querier, nil).Coverage(context.Background(), period, now)
		if err != nil || !reflect.DeepEqual(got.CoveredUntil, tc.wantUntil) || !reflect.DeepEqual(got.IncompleteDays, tc.wantDays) {
			t.Errorf("%s: coverage %+v, %v", tc.name, got, err)
		}
	}
}

func TestCoverageOfAPastPeriodEndsWithIt(t *testing.T) {
	querier := &fakeQuerier{answers: []func() ([]Table, error){coverageAnswer("2026-11-30T00:00:00Z", 0, nil)}}
	got, err := New(settings, querier, nil).Coverage(context.Background(), november, time.Date(2026, 12, 5, 8, 0, 0, 0, time.UTC))
	if err != nil || querier.parameters[0]["toTime"] != "2026-11-30T00:00:00Z" || len(got.IncompleteDays) != 0 || len(got.Gaps) != 0 {
		t.Fatalf("coverage %+v, %v, parameters %v", got, err, querier.parameters)
	}
}

func ptr[T any](value T) *T { return &value }

func TestParsePeriodReadsDaysInUTC(t *testing.T) {
	now := time.Date(2026, 11, 29, 23, 30, 0, 0, time.FixedZone("UTC-5", -5*3600)) // 30 Nov, 04:30 UTC
	day := func(month time.Month, d int) time.Time { return time.Date(2026, month, d, 0, 0, 0, 0, time.UTC) }
	for _, tc := range []struct {
		from, to string
		want     Period
	}{
		{"", "", Period{From: day(11, 1), To: day(12, 1)}},
		{"", "2026-10-15", Period{From: day(10, 1), To: day(10, 16)}},
		{"2026-11-28", "2026-11-28", Period{From: day(11, 28), To: day(11, 29)}},
		{"2025-10-27", "2026-11-30", Period{From: time.Date(2025, 10, 27, 0, 0, 0, 0, time.UTC), To: day(12, 1)}},
	} {
		got, err := ParsePeriod(tc.from, tc.to, now)
		if err != nil || got != tc.want || got.Days() > MaxDays {
			t.Errorf("%q to %q: %+v, %v", tc.from, tc.to, got, err)
		}
	}
	for _, tc := range [][2]string{
		{"2026-11-31", ""}, {"", "30/11/2026"}, {"", "2026-12-01"}, {"2026-11-29", "2026-11-28"}, {"2025-10-26", ""},
	} {
		if _, err := ParsePeriod(tc[0], tc[1], now); !IsRequestError(err) {
			t.Errorf("%q to %q: %v", tc[0], tc[1], err)
		}
	}
	got, err := LastDays(30, now)
	if err != nil || got.FromDay() != "2026-11-01" || got.ToDay() != "2026-11-30" || got.Days() != 30 {
		t.Fatalf("last 30 days %+v, %v", got, err)
	}
	for _, days := range []int{0, 401} {
		if _, err := LastDays(days, now); !IsRequestError(err) {
			t.Errorf("%d days: %v", days, err)
		}
	}
}

// fakeTimers records the timers of a cache, to fire them by hand.
type fakeTimers struct {
	timers []*fakeTimer
}

type fakeTimer struct {
	after   time.Duration
	fire    func()
	stopped bool
}

func (t *fakeTimer) Stop() bool {
	stopped := !t.stopped
	t.stopped = true
	return stopped
}

func (f *fakeTimers) after(d time.Duration, fire func()) cacheTimer {
	timer := &fakeTimer{after: d, fire: fire}
	f.timers = append(f.timers, timer)
	return timer
}

func TestCacheExpiresAndKeepsItsBound(t *testing.T) {
	clock := time.Date(2026, 11, 29, 10, 0, 0, 0, time.UTC)
	c := newCache()
	c.now = func() time.Time { return clock }
	timers := &fakeTimers{}
	c.after = timers.after
	c.put("a", 1)
	clock = clock.Add(cacheTTL - time.Second)
	if value, ok := c.get("a"); !ok || value != 1 {
		t.Fatalf("before the end: %v %v", value, ok)
	}
	clock = clock.Add(time.Second)
	if _, ok := c.get("a"); ok {
		t.Fatal("kept after its time")
	}
	if !timers.timers[0].stopped {
		t.Fatal("the timer of a removed result still runs")
	}
	for i := range cacheEntries + 1 {
		clock = clock.Add(time.Millisecond)
		c.put(fmt.Sprint(i), i)
	}
	if _, ok := c.get("0"); ok || len(c.entries) != cacheEntries {
		t.Fatalf("%d entries, first kept %v", len(c.entries), ok)
	}
	if value, ok := c.get(fmt.Sprint(cacheEntries)); !ok || value != cacheEntries {
		t.Fatalf("last entry %v %v", value, ok)
	}
	// The entry that the bound removed stops its timer.
	if !timers.timers[1].stopped || timers.timers[2].stopped {
		t.Fatalf("timers of the first entries: %v %v", timers.timers[1].stopped, timers.timers[2].stopped)
	}
}

func TestCacheRemovesAResultWhenItExpires(t *testing.T) {
	clock := time.Date(2026, 11, 29, 10, 0, 0, 0, time.UTC)
	c := newCache()
	c.now = func() time.Time { return clock }
	timers := &fakeTimers{}
	c.after = timers.after

	// Without a later read, the result goes when it expires.
	c.put("a", 1)
	if len(timers.timers) != 1 || timers.timers[0].after != cacheTTL {
		t.Fatalf("timers %+v", timers.timers)
	}
	clock = clock.Add(cacheTTL)
	timers.timers[0].fire()
	if _, ok := c.entries["a"]; ok {
		t.Fatal("an expired result stays in memory")
	}

	// A new result for the same key stops the timer of the earlier one, and
	// the earlier timer, if it fires anyway, leaves the new result.
	c.put("b", 1)
	clock = clock.Add(time.Minute)
	c.put("b", 2)
	first, second := timers.timers[1], timers.timers[2]
	if !first.stopped || second.stopped {
		t.Fatalf("timers after the new result: %v %v", first.stopped, second.stopped)
	}
	first.fire()
	if value, ok := c.get("b"); !ok || value != 2 {
		t.Fatalf("the new result %v %v", value, ok)
	}
	clock = clock.Add(cacheTTL)
	second.fire()
	if len(c.entries) != 0 {
		t.Fatalf("%d entries after their time", len(c.entries))
	}
}

// declared returns the names of a query's parameters.
func declared(query string) []string {
	declaration := regexp.MustCompile(`(?s)^declare query_parameters\((.*?)\);`).FindStringSubmatch(query)
	names := []string{}
	for _, name := range regexp.MustCompile(`(\w+):\s*\w+`).FindAllStringSubmatch(declaration[1], -1) {
		names = append(names, name[1])
	}
	slices.Sort(names)
	return names
}

func keys(parameters map[string]string) []string {
	names := []string{}
	for name := range parameters {
		names = append(names, name)
	}
	slices.Sort(names)
	return names
}

func TestQueriesDeclareEveryValueAsAParameter(t *testing.T) {
	querier := &fakeQuerier{answers: []func() ([]Table, error){
		answer(totals(1, 0, "1", 0), result(groupColumns())),
		answer(result(metricColumns, metricValues(0, 0, "0", "0")), result("Model:string,CopilotRoute:bool,"+metricColumns), result("Day:datetime,"+metricColumns)),
		coverageAnswer(nil, 0, nil),
	}}
	report := New(settings, querier, nil)
	ctx := context.Background()
	if _, err := report.Usage(ctx, Request{Scope: Scope{All: true}, Period: november, GroupBy: GroupByAgent}); err != nil {
		t.Fatal(err)
	}
	if _, err := report.AgentUsage(ctx, "a-uid", november); err != nil {
		t.Fatal(err)
	}
	if _, err := report.Coverage(ctx, november, time.Date(2026, 11, 29, 10, 0, 0, 0, time.UTC)); err != nil {
		t.Fatal(err)
	}
	for i, query := range querier.queries {
		if got, want := keys(querier.parameters[i]), declared(query); !reflect.DeepEqual(got, want) {
			t.Errorf("query %d sends %v and declares %v", i, got, want)
		}
	}
	// The usage queries read this cluster's rows of the daily usage view,
	// without LiteLLM's probes.
	for _, query := range []string{usageQuery, agentUsageQuery} {
		for _, part := range []string{"GatewayDailyUsageV2", "Cluster == cluster", `CallOrigin != "health_check"`} {
			if !strings.Contains(query, part) {
				t.Errorf("a usage query lacks %q", part)
			}
		}
	}
	// The route filter keeps either kind of row, or both without a value.
	if !strings.Contains(usageQuery, "| where isempty(copilotFilter) or CopilotRoute == tobool(copilotFilter)") {
		t.Error("the usage query lacks the route filter")
	}
	// The daily view keeps its totals after the request lines expire, so the
	// coverage counts only the reasons that concern the collection.
	if !strings.Contains(coverageQuery, `GatewayCoverageGaps(cluster, fromTime, toTime)`) ||
		!strings.Contains(coverageQuery, `where Reason in ("collection not observed", "missed heartbeat")`) ||
		strings.Contains(coverageQuery, "request lines removed") {
		t.Errorf("coverage query %q", coverageQuery)
	}
}
