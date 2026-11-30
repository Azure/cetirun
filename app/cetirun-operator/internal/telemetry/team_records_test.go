// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package telemetry

import (
	"bytes"
	"encoding/json"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/go-logr/logr"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
)

func synthTeam() *api.Team {
	created := metav1.NewTime(time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC))
	return &api.Team{
		ObjectMeta: metav1.ObjectMeta{Name: "research", UID: types.UID("team-uid"), CreationTimestamp: created},
		Spec: api.TeamSpec{
			AgentPolicyRef: "policy-a",
			MemberContext:  api.TeamContextSpec{Role: "Research assistant", Description: []string{"kept out"}},
			Skills:         []string{"web", "npm:@openclaw/matrix", "pdf-tools"},
		},
	}
}

func inventoryKind(t *testing.T, logType string) inventory {
	t.Helper()
	for _, kind := range kinds {
		if kind.logType == logType {
			return kind
		}
	}
	t.Fatalf("no inventory kind %s", logType)
	return inventory{}
}

func TestTeamRecordNamesTheSelectedSkills(t *testing.T) {
	team := synthTeam()
	team.Spec.Skills = append(team.Spec.Skills, "web", strings.Repeat("x", 200))
	record := TeamRecordOf(team)
	want := TeamRecord{
		Name: "research", UID: "team-uid", AgentPolicy: "policy-a", Role: "Research assistant", Created: "2026-01-02T03:04:05Z",
		// Sorted, without repeats, npm packages included, and clipped.
		Skills: []string{"npm:@openclaw/matrix", "pdf-tools", "web", strings.Repeat("x", 128)},
		// The digest that the Skill Marketplace writes into each release of the
		// selection: of the whole names, without the npm packages.
		SkillSelectionDigest: api.SkillMarketplaceSelectionDigest([]string{strings.Repeat("x", 200), "pdf-tools", "web"}),
	}
	if !reflect.DeepEqual(*record, want) {
		t.Fatalf("record = %+v, want %+v", *record, want)
	}
	encoded, err := json.Marshal(record)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(encoded), "kept out") {
		t.Fatalf("record contains the context of the Team: %s", encoded)
	}
}

func TestTeamRecordLeavesOutTheSkillsOfATeamWithoutThem(t *testing.T) {
	team := synthTeam()
	team.Spec.Skills = nil
	encoded, err := json.Marshal(TeamRecordOf(team))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(encoded), "skill") {
		t.Fatalf("a Team without skills has skill fields: %s", encoded)
	}
	// npm packages only: no Skill Marketplace selection, so no digest.
	team.Spec.Skills = []string{"npm:@openclaw/matrix"}
	if record := TeamRecordOf(team); !reflect.DeepEqual(record.Skills, []string{"npm:@openclaw/matrix"}) ||
		record.SkillSelectionDigest != "" {
		t.Fatalf("record = %+v", *record)
	}
}

// A Team has at most 100 skill entries, and each is clipped, so its record
// stays below 15 KiB: the container runtime splits a line longer than 16 KiB.
func TestTheRecordOfATeamWithAHundredLongSkillsStaysShort(t *testing.T) {
	team := synthTeam()
	team.Name, team.Spec.AgentPolicyRef = strings.Repeat("t", 253), strings.Repeat("p", 253)
	team.Spec.MemberContext.Role = strings.Repeat("r", 300)
	team.Spec.Skills = nil
	for i := range 100 {
		team.Spec.Skills = append(team.Spec.Skills, fmt.Sprintf("%03d-", i)+strings.Repeat("s", 300))
	}
	var out bytes.Buffer
	record := Record{Action: ActionSnapshot, SnapshotID: "0123456789abcdef", Team: TeamRecordOf(team)}
	if err := NewWriter(&out).Write(LogTypeTeam, record); err != nil {
		t.Fatal(err)
	}
	if size := out.Len(); size >= 15*1024 {
		t.Fatalf("the Team record has %d bytes, want fewer than %d", size, 15*1024)
	} else {
		t.Logf("the Team record has %d bytes", size)
	}
	if skills := record.Team.Skills; len(skills) != 100 || skills[0] != "000-"+strings.Repeat("s", 124) {
		t.Fatalf("skills %d, first %q", len(skills), skills[0])
	}
}

// Like an Agent, a Team gets a new record only when a recorded field changes:
// another order of the same skills is the same record, and a skill more is a
// new one.
func TestRecorderWritesATeamWhenItsSkillsChange(t *testing.T) {
	var out bytes.Buffer
	recorder := &Recorder{Writer: NewWriter(&out), Events: EventsNone, Log: logr.Discard()}
	kind := inventoryKind(t, LogTypeTeam)
	team := synthTeam()
	recorder.inventory(kind, team, ActionUpsert)
	reordered := team.DeepCopy()
	slices.Reverse(reordered.Spec.Skills)
	recorder.inventory(kind, reordered, ActionUpsert)
	selected := team.DeepCopy()
	selected.Spec.Skills = append(selected.Spec.Skills, "summarize")
	recorder.inventory(kind, selected, ActionUpsert)
	// Another npm package changes the entries, not the selection.
	packages := selected.DeepCopy()
	packages.Spec.Skills = append(packages.Spec.Skills, "npm:@example/tool")
	recorder.inventory(kind, packages, ActionUpsert)
	var records []TeamRecord
	for _, line := range strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n") {
		var record Record
		if err := json.Unmarshal([]byte(line), &record); err != nil || record.Team == nil || record.LogType != LogTypeTeam {
			t.Fatalf("not a Team record: %q", line)
		}
		records = append(records, *record.Team)
	}
	if len(records) != 3 {
		t.Fatalf("want 3 Team records, got %d: %s", len(records), out.String())
	}
	first, second, third := records[0], records[1], records[2]
	if !slices.Contains(second.Skills, "summarize") || first.SkillSelectionDigest == second.SkillSelectionDigest {
		t.Fatalf("the new selection is not recorded: %+v, then %+v", first, second)
	}
	if !slices.Contains(third.Skills, "npm:@example/tool") || third.SkillSelectionDigest != second.SkillSelectionDigest {
		t.Fatalf("the npm package is not recorded, or changed the digest: %+v, then %+v", second, third)
	}
}
