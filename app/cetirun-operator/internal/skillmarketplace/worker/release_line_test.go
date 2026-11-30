// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package worker

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"strings"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/skillmarketplace/skills"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/log/zap"
)

// maxLine is the longest line that the log collection takes in one piece,
// with a margin: the container runtime splits a line longer than 16 KiB.
const maxLine = 15 * 1024

// publishLogged runs a full pass with the log format of the worker, and
// returns the release lines that it wrote, decoded and as written.
func publishLogged(t *testing.T, f *fixture) ([]map[string]any, []string) {
	t.Helper()
	var out bytes.Buffer
	f.worker.PublishAll(log.IntoContext(context.Background(), zap.New(zap.WriteTo(&out))))
	var decoded []map[string]any
	var written []string
	for _, line := range strings.Split(strings.TrimSpace(out.String()), "\n") {
		if line == "" {
			continue
		}
		var fields map[string]any
		if err := json.Unmarshal([]byte(line), &fields); err != nil {
			t.Fatalf("not a JSON line: %q", line)
		}
		if fields["msg"] == "published Team skills" {
			decoded, written = append(decoded, fields), append(written, line)
		}
	}
	return decoded, written
}

func assertFields(t *testing.T, line map[string]any, want map[string]any) {
	t.Helper()
	for key, value := range want {
		if !reflect.DeepEqual(line[key], value) {
			t.Errorf("%s = %#v, want %#v", key, line[key], value)
		}
	}
}

// Each new current release of a Team gets one line with the Team, the release
// and its selection, the commit that the worker published it from, and each
// skill version, so the logs keep the history of the releases of each Team. A
// pass that changes no release writes no line.
func TestTheReleaseLineRecordsEachNewReleaseOfATeam(t *testing.T) {
	const uid = "00000000-0000-4000-8000-000000000001"
	team := selection("research", uid, "pdf", "pdf-tools", "never-published")
	f := newFixture(t, team)
	f.store.set("c1", []skills.Skill{repoSkill("pdf", "ba9876543210", "pdf"), repoSkill("pdf-tools", "0123456789ab", "tools")})
	lines, _ := publishLogged(t, f)
	if len(lines) != 1 {
		t.Fatalf("want one release line, got %v", lines)
	}
	first, _, err := f.publisher.ReadCurrent(uid)
	if err != nil || first == "" {
		t.Fatalf("current release %q: %v", first, err)
	}
	assertFields(t, lines[0], map[string]any{
		"log_type": "cetirun.skillmarketplace.release", "team": "research", "teamUID": uid, "release": first,
		"selectionDigest": api.SkillMarketplaceSelectionDigest(team.Skills), "commit": "c1",
		"skills": float64(2), "retained": float64(0), "missing": float64(1),
		// Sorted as text.
		"published":     []any{"pdf-tools@0123456789ab", "pdf@ba9876543210"},
		"missingSkills": []any{"never-published"},
	})

	if lines, _ := publishLogged(t, f); len(lines) != 0 {
		t.Fatalf("a pass without a new release wrote %v", lines)
	}

	// The repository drops pdf: the next release keeps its version.
	f.store.set("c2", []skills.Skill{repoSkill("pdf-tools", "0123456789ac", "tools2")})
	lines, _ = publishLogged(t, f)
	second, _, _ := f.publisher.ReadCurrent(uid)
	if len(lines) != 1 || second == first {
		t.Fatalf("want one line of a new release, got %v (release %s)", lines, second)
	}
	assertFields(t, lines[0], map[string]any{
		"release": second, "commit": "c2", "skills": float64(2), "retained": float64(1), "missing": float64(1),
		"published":     []any{"pdf-tools@0123456789ac", "pdf@ba9876543210"},
		"missingSkills": []any{"never-published"},
	})

	// A revert makes the first release current again: a line of its own, with
	// the commit that the worker published it from this time.
	f.store.set("c3", []skills.Skill{repoSkill("pdf", "ba9876543210", "pdf"), repoSkill("pdf-tools", "0123456789ab", "tools")})
	lines, _ = publishLogged(t, f)
	if len(lines) != 1 {
		t.Fatalf("want one line of the release that is current again, got %v", lines)
	}
	assertFields(t, lines[0], map[string]any{
		"release": first, "commit": "c3", "retained": float64(0),
		"published": []any{"pdf-tools@0123456789ab", "pdf@ba9876543210"},
	})
}

// A Team selects at most 100 skills. With 100 skills of the longest names, a
// long Team name and a SHA-256 commit, the release line stays below 15 KiB. A
// missing name, which can be of any length, is clipped to the length of a skill
// name.
func TestTheReleaseLineOfAHundredSkillsStaysShort(t *testing.T) {
	const uid = "00000000-0000-4000-8000-000000000002"
	var selected []string
	var available []skills.Skill
	for i := range 99 {
		name := fmt.Sprintf("skill-%02d-", i) + strings.Repeat("x", api.MaxSkillMarketplaceNameLength-9)
		selected = append(selected, name)
		available = append(available, repoSkill(name, fmt.Sprintf("%012x", i), "body"))
	}
	selected = append(selected, strings.Repeat("y", 300))
	f := newFixture(t, selection(strings.Repeat("t", 253), uid, selected...))
	f.store.set(strings.Repeat("c", 64), available)
	lines, written := publishLogged(t, f)
	if len(lines) != 1 {
		t.Fatalf("want one release line, got %d", len(lines))
	}
	if size := len(written[0]); size >= maxLine {
		t.Fatalf("the release line has %d bytes, want fewer than %d", size, maxLine)
	} else {
		t.Logf("the release line has %d bytes", size)
	}
	if published, _ := lines[0]["published"].([]any); len(published) != 99 ||
		published[0] != "skill-00-"+strings.Repeat("x", 55)+"@000000000000" {
		t.Fatalf("published %v", lines[0]["published"])
	}
	assertFields(t, lines[0], map[string]any{
		"missing": float64(1), "missingSkills": []any{strings.Repeat("y", api.MaxSkillMarketplaceNameLength)},
	})
}

func TestClipNameKeepsWholeCharacters(t *testing.T) {
	for _, c := range []struct{ name, want string }{
		{"pdf-tools", "pdf-tools"},
		{strings.Repeat("a", 64), strings.Repeat("a", 64)},
		{strings.Repeat("a", 65), strings.Repeat("a", 64)},
		{strings.Repeat("é", 70), strings.Repeat("é", 64)},
	} {
		if got := clipName(c.name); got != c.want {
			t.Errorf("clipName(%q) = %q, want %q", c.name, got, c.want)
		}
	}
}
