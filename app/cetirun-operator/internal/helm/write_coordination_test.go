// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"strconv"
	"testing"
	"time"

	"helm.sh/helm/v3/pkg/action"
	"helm.sh/helm/v3/pkg/release"
	"helm.sh/helm/v3/pkg/storage"
	"helm.sh/helm/v3/pkg/storage/driver"
	helmtime "helm.sh/helm/v3/pkg/time"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	typedcore "k8s.io/client-go/kubernetes/typed/core/v1"
)

// revisionSecret presents one revision as its release Secret, with a resource
// version, for the claim of a settlement. An update of the Secret updates the
// labels of the revision.
type revisionSecret struct {
	typedcore.SecretInterface
	rel     *release.Release
	version int
}

func heldRevisionSecret(c *Client, rel *release.Release) *revisionSecret {
	secret := &revisionSecret{rel: rel}
	c.secrets = func(*action.Configuration, string) (typedcore.SecretInterface, error) { return secret, nil }
	return secret
}

// encodedRelease encodes a release as the Secrets driver of Helm stores it in
// its Secret: the base64 of its gzipped JSON.
func encodedRelease(rel *release.Release) []byte {
	raw, err := json.Marshal(rel)
	if err != nil {
		panic(err)
	}
	var packed bytes.Buffer
	writer, err := gzip.NewWriterLevel(&packed, gzip.BestCompression)
	if err != nil {
		panic(err)
	}
	if _, err := writer.Write(raw); err != nil {
		panic(err)
	}
	if err := writer.Close(); err != nil {
		panic(err)
	}
	return []byte(base64.StdEncoding.EncodeToString(packed.Bytes()))
}

func (s *revisionSecret) Get(_ context.Context, name string, _ metav1.GetOptions) (*corev1.Secret, error) {
	labels := map[string]string{"owner": "helm", "name": s.rel.Name, "version": strconv.Itoa(s.rel.Version), "status": string(s.rel.Info.Status)}
	maps.Copy(labels, s.rel.Labels)
	return &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: name, Labels: labels, ResourceVersion: strconv.Itoa(s.version)},
		Data: map[string][]byte{"release": encodedRelease(s.rel)}}, nil
}

// List presents the one revision as the whole history of its release.
func (s *revisionSecret) List(ctx context.Context, _ metav1.ListOptions) (*corev1.SecretList, error) {
	secret, err := s.Get(ctx, fmt.Sprintf("%s.%s.v%d", storage.HelmStorageType, s.rel.Name, s.rel.Version), metav1.GetOptions{})
	if err != nil {
		return nil, err
	}
	return &corev1.SecretList{Items: []corev1.Secret{*secret}}, nil
}

func (s *revisionSecret) Update(_ context.Context, secret *corev1.Secret, _ metav1.UpdateOptions) (*corev1.Secret, error) {
	if secret.ResourceVersion != strconv.Itoa(s.version) {
		return nil, apierrors.NewConflict(corev1.Resource("secrets"), secret.Name, errors.New("stale resource version"))
	}
	labels := maps.Clone(secret.Labels)
	for _, system := range []string{"owner", "name", "version", "status"} {
		delete(labels, system)
	}
	s.rel.Labels, s.version = labels, s.version+1
	return secret, nil
}

func TestMaintenanceQuiescenceNeedsItsCompletedWriter(t *testing.T) {
	c := &Client{}
	reads := 0
	current := &release.Release{Name: "example", Namespace: "test", Version: 7, Info: &release.Info{Status: release.StatusPendingInstall}}
	read := func(context.Context, string, string) (*release.Release, error) { reads++; return current, nil }
	if c.maintenanceQuiescent(context.Background(), "test", "example", read) == nil || reads != 1 {
		t.Fatal("an unobserved writer was accepted")
	}
	state, done, err := c.beginReleaseWrite("test", "example")
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := c.beginReleaseWrite("test", "example"); err == nil {
		t.Fatal("two writers acquired the same release")
	}
	if c.maintenanceQuiescent(context.Background(), "test", "example", read) == nil || reads != 1 {
		t.Fatal("running SDK writer was treated as complete")
	}
	cfg := &action.Configuration{Releases: storage.Init(driver.NewMemory())}
	claimableRevisions(t, c, cfg)
	trackReleaseWrites(cfg, state)
	if err := cfg.Releases.Create(current); err != nil {
		t.Fatal(err)
	}
	if c.maintenanceQuiescent(context.Background(), "test", "example", read) == nil {
		t.Fatal("storage publication alone authorized handoff before SDK return")
	}
	if err := done(); err != nil {
		t.Fatal(err)
	}
	if err := c.maintenanceQuiescent(context.Background(), "test", "example", read); err != nil {
		t.Fatal(err)
	}
	current.Version = 8
	if c.maintenanceQuiescent(context.Background(), "test", "example", read) == nil {
		t.Fatal("a replacement revision inherited the completion proof")
	}
	other := &Client{}
	if other.maintenanceQuiescent(context.Background(), "test", "example", read) == nil {
		t.Fatal("a new process adopted an unknown prior writer")
	}
}

func TestMaintenanceQuiescenceKeepsReleasesIndependent(t *testing.T) {
	c := &Client{}
	_, first, err := c.beginReleaseWrite("one", "example")
	if err != nil {
		t.Fatal(err)
	}
	defer first()
	_, second, err := c.beginReleaseWrite("two", "example")
	if err != nil {
		t.Fatal("unrelated namespace writer was blocked")
	}
	defer second()
	_, third, err := c.beginReleaseWrite("one", "another")
	if err != nil {
		t.Fatal("unrelated release writer was blocked")
	}
	defer third()
}

func TestMaintenanceQuiescenceRecoversTerminalReleaseForFreshClient(t *testing.T) {
	for _, status := range []release.Status{release.StatusDeployed, release.StatusFailed} {
		t.Run(string(status), func(t *testing.T) {
			stored := storage.Init(driver.NewMemory())
			current := &release.Release{Name: "example", Namespace: "test", Version: 7, Info: &release.Info{Status: status}}
			if err := stored.Create(current); err != nil {
				t.Fatal(err)
			}
			read := func(_ context.Context, _, name string) (*release.Release, error) { return stored.Last(name) }
			c := &Client{}
			if err := c.maintenanceQuiescent(context.Background(), "test", "example", read); err != nil {
				t.Fatalf("first maintenance after restart cannot recover a completed release: %v", err)
			}
			_, done, err := c.beginReleaseWrite("test", "example")
			if err != nil {
				t.Fatal(err)
			}
			if err := c.maintenanceQuiescent(context.Background(), "test", "example", read); err == nil {
				t.Fatal("terminal storage status bypassed an active SDK writer")
			}
			if err := done(); err != nil {
				t.Fatal(err)
			}
			// A later revision of another writer that is still pending does not
			// inherit the proof of the earlier one.
			next := &release.Release{Name: "example", Namespace: "test", Version: 8, Info: &release.Info{Status: release.StatusPendingUpgrade}}
			if err := stored.Create(next); err != nil {
				t.Fatal(err)
			}
			if err := c.maintenanceQuiescent(context.Background(), "test", "example", read); err == nil {
				t.Fatal("a replacement revision inherited the recovered completion proof")
			}
			// Its own terminal status proves it, also after this process
			// completed an earlier revision.
			ended := sandboxReleaseCopy(next)
			ended.Info.Status = status
			if err := stored.Update(ended); err != nil {
				t.Fatal(err)
			}
			if err := c.maintenanceQuiescent(context.Background(), "test", "example", read); err != nil {
				t.Fatalf("the terminal status of a later revision did not count: %v", err)
			}
		})
	}
}

// This Operator Pod completed revision 7; another one completed revision 8
// and left its completion receipt. The evidence of the current revision counts
// before the revision that this process remembers.
func TestMaintenanceQuiescenceAcceptsTheReceiptOfALaterRevision(t *testing.T) {
	for _, status := range []release.Status{release.StatusDeployed, release.StatusFailed, release.StatusPendingUpgrade} {
		t.Run(string(status), func(t *testing.T) {
			labels := writerLabels(otherWriter, 8)
			labels[completedRevisionLabel] = "8"
			current := &release.Release{Name: "example", Namespace: "test", Version: 8, Labels: labels, Info: &release.Info{Status: status}}
			read := func(context.Context, string, string) (*release.Release, error) { return current, nil }
			c := &Client{}
			c.SetWriter(testWriter, writerPods(runningWriter(), nil))
			heldRevisionSecret(c, current)
			c.releaseWrite("test", "example").completed = rememberedRevision(7)
			if err := c.maintenanceQuiescent(context.Background(), "test", "example", read); err != nil {
				t.Fatalf("the receipt of a later revision did not count: %v", err)
			}
		})
	}
}

func TestMaintenanceQuiescenceRejectsUnconfirmedPersistedRelease(t *testing.T) {
	for _, status := range []release.Status{release.StatusPendingInstall, release.StatusPendingUpgrade,
		release.StatusPendingRollback, release.StatusUnknown, release.StatusUninstalling} {
		t.Run(string(status), func(t *testing.T) {
			c := &Client{}
			current := &release.Release{Name: "example", Namespace: "test", Version: 7, Info: &release.Info{Status: status}}
			read := func(context.Context, string, string) (*release.Release, error) { return current, nil }
			if err := c.maintenanceQuiescent(context.Background(), "test", "example", read); err == nil {
				t.Fatal("a fresh client accepted an unfinished or unknown release")
			}
		})
	}
}

func TestMaintenanceQuiescenceRecoversCompletedPendingWriter(t *testing.T) {
	c := &Client{}
	state, done, err := c.beginReleaseWrite("test", "example")
	if err != nil {
		t.Fatal(err)
	}
	stored := storage.Init(driver.NewMemory())
	cfg := &action.Configuration{Releases: stored}
	claimableRevisions(t, c, cfg)
	trackReleaseWrites(cfg, state)
	current := &release.Release{Name: "example", Namespace: "test", Version: 7, Info: &release.Info{Status: release.StatusPendingInstall}}
	if err := cfg.Releases.Create(current); err != nil {
		t.Fatal(err)
	}
	read := func(_ context.Context, _, name string) (*release.Release, error) { return stored.Last(name) }
	fresh := &Client{}
	if err := fresh.maintenanceQuiescent(context.Background(), "test", "example", read); err == nil {
		t.Fatal("storage publication authorized handoff before SDK completion")
	}
	if err := done(); err != nil {
		t.Fatal(err)
	}
	if err := fresh.maintenanceQuiescent(context.Background(), "test", "example", read); err != nil {
		t.Fatalf("restart lost the completed pending-install writer: %v", err)
	}
	current, err = stored.Last("example")
	if err != nil {
		t.Fatal(err)
	}
	next := *current
	next.Version = 8
	if err := stored.Create(&next); err != nil {
		t.Fatal(err)
	}
	other := &Client{}
	if err := other.maintenanceQuiescent(context.Background(), "test", "example", read); err == nil {
		t.Fatal("a pending revision inherited an older revision's completion receipt")
	}
}

var (
	testWriter  = WriterIdentity{Namespace: "cetirun-system", Name: "cetirun-operator-6d8f9c7b5-abcde", UID: "4b1a6d1e-2f0c-4c55-9a52-3f6f0d0b7a11"}
	otherWriter = WriterIdentity{Namespace: "cetirun-system", Name: "cetirun-operator-6d8f9c7b5-fghij", UID: "9c2e1f33-8d47-4b8e-a0c4-62f5d1e0b922"}
)

func writerLabels(writer WriterIdentity, revision int) map[string]string {
	return map[string]string{writerNamespaceLabel: writer.Namespace, writerPodLabel: writer.Name, writerUIDLabel: writer.UID,
		writerRevisionLabel: strconv.Itoa(revision)}
}

func writerPods(pod *corev1.Pod, err error) func(context.Context, string, string) (*corev1.Pod, error) {
	return func(_ context.Context, namespace, name string) (*corev1.Pod, error) {
		if namespace != otherWriter.Namespace || name != otherWriter.Name {
			return nil, fmt.Errorf("unexpected Pod read %s/%s", namespace, name)
		}
		return pod, err
	}
}

// A write created revision 3 of a release. Before its completion receipt is
// recorded, or between the read of the receipt and its retry after a
// conflict, the release is deleted and installed again under its name, and
// another Operator Pod writes revision 3 of the new release, in a Secret of
// the same name. The receipt labels no revision but the one that the write
// created.
func TestCompletionReceiptLabelsOnlyTheRevisionThatItsWriteCreated(t *testing.T) {
	for _, test := range []struct {
		name     string
		conflict bool
	}{
		{"a delayed receipt", false},
		{"a receipt that reads again after a conflict", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			c := &Client{}
			c.SetWriter(testWriter, writerPods(runningWriter(), nil))
			cfg := &action.Configuration{Releases: storage.Init(driver.NewMemory())}
			view := claimableRevisions(t, c, cfg)
			state, done, err := c.beginReleaseWrite("test", "example")
			if err != nil {
				t.Fatal(err)
			}
			trackReleaseWrites(cfg, state)
			installed := time.Now().Add(-time.Hour)
			if err := cfg.Releases.Create(&release.Release{Name: "example", Namespace: "test", Version: 3, Info: &release.Info{Status: release.StatusDeployed,
				FirstDeployed: helmtime.Time{Time: installed}, LastDeployed: helmtime.Time{Time: installed.Add(time.Minute)}}}); err != nil {
				t.Fatal(err)
			}
			key := "sh.helm.release.v1.example.v3"
			replace := func() {
				recreated := &release.Release{Name: "example", Namespace: "test", Version: 3, Labels: writerLabels(otherWriter, 3),
					Info: &release.Info{Status: release.StatusPendingUpgrade, FirstDeployed: helmtime.Time{Time: installed.Add(30 * time.Minute)},
						LastDeployed: helmtime.Time{Time: installed.Add(40 * time.Minute)}}}
				if err := cfg.Releases.Update(recreated); err != nil {
					t.Fatal(err)
				}
			}
			if test.conflict {
				reads := 0
				view.afterGet = func(name string) {
					if name == key {
						if reads++; reads == 1 {
							replace()
						}
					}
				}
			} else {
				replace()
			}
			if err := done(); err == nil {
				t.Fatal("the receipt accepted a revision of another release")
			}
			stored, err := view.releases.Get(key)
			if err != nil {
				t.Fatal(err)
			}
			if stored.Labels[completedRevisionLabel] != "" || stored.Labels[writerPodLabel] != otherWriter.Name {
				t.Fatalf("the receipt labelled the revision of another writer as complete: %v", stored.Labels)
			}
		})
	}
}

// rememberedRevision is the identity of a revision that this process completed
// earlier.
func rememberedRevision(version int) revisionIdentity {
	installed := time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC)
	return revisionIdentity{version: version, first: installed, created: installed.Add(time.Duration(version) * time.Minute)}
}

// This Operator Pod completed revision 3 of a release. The Agent was deleted
// and created again under its name, and another running Operator Pod still
// writes revision 3 of the new release. The completion that this Pod
// remembers counts only for its own revision 3.
func TestMaintenanceQuiescenceBindsItsCompletionToTheRevision(t *testing.T) {
	stored := storage.Init(driver.NewMemory())
	c := &Client{}
	state, done, err := c.beginReleaseWrite("test", "example")
	if err != nil {
		t.Fatal(err)
	}
	cfg := &action.Configuration{Releases: stored}
	trackCreatedRevision(cfg, state)
	installed := time.Now().Add(-time.Hour)
	if err := cfg.Releases.Create(&release.Release{Name: "example", Namespace: "test", Version: 3, Info: &release.Info{Status: release.StatusPendingUpgrade,
		FirstDeployed: helmtime.Time{Time: installed}, LastDeployed: helmtime.Time{Time: installed.Add(time.Minute)}}}); err != nil {
		t.Fatal(err)
	}
	if err := done(); err != nil {
		t.Fatal(err)
	}
	completed := func(context.Context, string, string) (*release.Release, error) { return stored.Get("example", 3) }
	if err := c.maintenanceQuiescent(context.Background(), "test", "example", completed); err != nil {
		t.Fatalf("the revision that this process completed did not count: %v", err)
	}
	recreated := &release.Release{Name: "example", Namespace: "test", Version: 3, Labels: writerLabels(otherWriter, 3),
		Info: &release.Info{Status: release.StatusPendingUpgrade, FirstDeployed: helmtime.Time{Time: installed.Add(30 * time.Minute)},
			LastDeployed: helmtime.Time{Time: installed.Add(40 * time.Minute)}}}
	read := func(context.Context, string, string) (*release.Release, error) { return recreated, nil }
	if c.maintenanceQuiescent(context.Background(), "test", "example", read) == nil {
		t.Fatal("a revision of another release with the number that this process completed was accepted")
	}
}

func runningWriter() *corev1.Pod {
	return &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: otherWriter.Name, Namespace: otherWriter.Namespace, UID: types.UID(otherWriter.UID)},
		Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "manager"}}}, Status: corev1.PodStatus{Phase: corev1.PodRunning}}
}

func TestWriterEnded(t *testing.T) {
	revision := func(status release.Status, labels map[string]string) *release.Release {
		return &release.Release{Name: "example", Namespace: "test", Version: 7, Labels: labels,
			Info: &release.Info{Status: status, LastDeployed: helmtime.Time{Time: time.Now().Add(-24 * time.Hour)}}}
	}
	gone := apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)
	terminated := runningWriter()
	terminated.Status = corev1.PodStatus{Phase: corev1.PodFailed, Reason: "Evicted", ContainerStatuses: []corev1.ContainerStatus{{Name: "manager",
		State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 137, FinishedAt: metav1.Now()}}}}}
	lost := terminated.DeepCopy()
	lost.Status.Reason = "NodeLost"
	unknown := terminated.DeepCopy()
	unknown.Status.ContainerStatuses[0].State.Terminated.Reason = "ContainerStatusUnknown"
	replaced := runningWriter()
	replaced.UID = "0e6d5b8a-3c1f-4f7e-b2a9-7d4c3e2f1a00"
	for _, test := range []struct {
		name string
		rel  *release.Release
		pod  *corev1.Pod
		err  error
		want bool
	}{
		{"an old pending revision of an unknown writer", revision(release.StatusPendingUpgrade, nil), nil, gone, false},
		{"its completion receipt", revision(release.StatusPendingUpgrade, map[string]string{completedRevisionLabel: "7"}), nil, nil, true},
		{"the receipt of another revision", revision(release.StatusPendingUpgrade, map[string]string{completedRevisionLabel: "6"}), nil, gone, false},
		{"this Pod", revision(release.StatusPendingInstall, writerLabels(testWriter, 7)), nil, nil, true},
		{"a running Operator Pod", revision(release.StatusPendingUpgrade, writerLabels(otherWriter, 7)), runningWriter(), nil, false},
		{"a deleted Operator Pod", revision(release.StatusPendingRollback, writerLabels(otherWriter, 7)), nil, gone, true},
		{"a replaced Operator Pod", revision(release.StatusPendingUpgrade, writerLabels(otherWriter, 7)), replaced, nil, true},
		{"a terminated Operator Pod", revision(release.StatusPendingUpgrade, writerLabels(otherWriter, 7)), terminated, nil, true},
		{"a Pod on a lost node", revision(release.StatusPendingUpgrade, writerLabels(otherWriter, 7)), lost, nil, false},
		{"a container in an unknown state", revision(release.StatusPendingUpgrade, writerLabels(otherWriter, 7)), unknown, nil, false},
		{"an unreadable Pod", revision(release.StatusPendingUpgrade, writerLabels(otherWriter, 7)), nil, errors.New("synthetic read failure"), false},
		{"a deployed revision", revision(release.StatusDeployed, writerLabels(otherWriter, 7)), nil, gone, false},
		{"the writer labels of an earlier revision", revision(release.StatusPendingUpgrade, writerLabels(otherWriter, 6)), nil, gone, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			c := &Client{}
			c.SetWriter(testWriter, writerPods(test.pod, test.err))
			if got := c.writerEnded(context.Background(), test.rel); got != test.want {
				t.Fatalf("writer ended=%v, want %v", got, test.want)
			}
		})
	}
	if (&Client{}).writerEnded(context.Background(), revision(release.StatusPendingUpgrade, writerLabels(otherWriter, 7))) {
		t.Fatal("a client that reads no Pods accepted the revision of another writer")
	}
}

func TestReleaseWritesCarryTheirWriter(t *testing.T) {
	stored := storage.Init(driver.NewMemory())
	write := func(c *Client, version int) *release.Release {
		t.Helper()
		state, done, err := c.beginReleaseWrite("test", "example")
		if err != nil {
			t.Fatal(err)
		}
		cfg := &action.Configuration{Releases: stored}
		claimableRevisions(t, c, cfg)
		trackReleaseWrites(cfg, state)
		if err := cfg.Releases.Create(&release.Release{Name: "example", Namespace: "test", Version: version, Info: &release.Info{Status: release.StatusPendingUpgrade}}); err != nil {
			t.Fatal(err)
		}
		if err := done(); err != nil {
			t.Fatal(err)
		}
		rel, err := stored.Get("example", version)
		if err != nil {
			t.Fatal(err)
		}
		return rel
	}
	named := &Client{}
	named.SetWriter(testWriter, nil)
	rel := write(named, 1)
	if rel.Labels[writerNamespaceLabel] != testWriter.Namespace || rel.Labels[writerPodLabel] != testWriter.Name ||
		rel.Labels[writerUIDLabel] != testWriter.UID || rel.Labels[writerRevisionLabel] != "1" || rel.Labels[completedRevisionLabel] != "1" {
		t.Fatalf("the revision does not name its writer: %v", rel.Labels)
	}
	rel = write(&Client{}, 2)
	if rel.Labels[writerUIDLabel] != "" || rel.Labels[writerPodLabel] != "" {
		t.Fatalf("a process without a Pod identity named a writer: %v", rel.Labels)
	}
}

// Another Operator Pod claims the settlement of a revision after its writer
// read the release Secret to record the completion receipt. The receipt keeps
// that claim.
func TestCompletionReceiptKeepsALaterClaim(t *testing.T) {
	c := &Client{}
	c.SetWriter(testWriter, nil)
	state, done, err := c.beginReleaseWrite("test", "example")
	if err != nil {
		t.Fatal(err)
	}
	cfg := &action.Configuration{Releases: storage.Init(driver.NewMemory())}
	secrets := claimableRevisions(t, c, cfg)
	trackReleaseWrites(cfg, state)
	if err := cfg.Releases.Create(&release.Release{Name: "example", Namespace: "test", Version: 7, Info: &release.Info{Status: release.StatusPendingUpgrade}}); err != nil {
		t.Fatal(err)
	}
	claimed := false
	secrets.afterGet = func(string) {
		if claimed {
			return
		}
		claimed = true
		rel, err := cfg.Releases.Get("example", 7)
		if err != nil {
			t.Fatal(err)
		}
		claim := *rel
		claim.Labels = map[string]string{settlerNamespaceLabel: otherWriter.Namespace, settlerPodLabel: otherWriter.Name,
			settlerUIDLabel: otherWriter.UID, settlerRevisionLabel: "7"}
		maps.Copy(claim.Labels, rel.Labels)
		if err := cfg.Releases.Update(&claim); err != nil {
			t.Fatal(err)
		}
	}
	if err := done(); err != nil {
		t.Fatal(err)
	}
	secrets.afterGet = nil
	rel, err := cfg.Releases.Get("example", 7)
	if err != nil {
		t.Fatal(err)
	}
	if settler, ok := settlerOf(rel); !claimed || !ok || settler != otherWriter || rel.Labels[completedRevisionLabel] != "7" {
		t.Fatalf("the completion receipt dropped a claim that came after its read: %v", rel.Labels)
	}
}

// A withdrawal, or a pass of a handoff that stops before Held, gives up the
// claim of the settlement that its quiescence took, so that another Operator
// Pod need not wait until this one ends. It keeps the claim of another Pod,
// and one on another revision.
func TestMaintenanceGivesUpItsSettlementClaim(t *testing.T) {
	third := WriterIdentity{Namespace: "cetirun-system", Name: "cetirun-operator-6d8f9c7b5-klmno", UID: "2f8d4c11-6b3e-4a7f-9d21-5c0e8b7a3f44"}
	running := func(_ context.Context, namespace, name string) (*corev1.Pod, error) {
		for _, pod := range []WriterIdentity{testWriter, third} {
			if name == pod.Name {
				return &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, UID: types.UID(pod.UID)},
					Status: corev1.PodStatus{Phase: corev1.PodRunning}}, nil
			}
		}
		return nil, apierrors.NewNotFound(corev1.Resource("pods"), name)
	}
	revision := func(labels map[string]string) *release.Release {
		maps.Copy(labels, writerLabels(otherWriter, 8))
		return &release.Release{Name: "example", Namespace: "test", Version: 8, Labels: labels,
			Info: &release.Info{Status: release.StatusFailed, LastDeployed: helmtime.Time{Time: time.Now().Add(-time.Hour)}}}
	}
	claim := func(pod WriterIdentity, revision int) map[string]string {
		return map[string]string{settlerNamespaceLabel: pod.Namespace, settlerPodLabel: pod.Name, settlerUIDLabel: pod.UID,
			settlerRevisionLabel: strconv.Itoa(revision)}
	}
	t.Run("after its quiescence", func(t *testing.T) {
		current := revision(map[string]string{})
		read := func(context.Context, string, string) (*release.Release, error) { return current, nil }
		c, other := &Client{}, &Client{}
		heldRevisionSecret(c, current)
		other.secrets = c.secrets
		c.SetWriter(testWriter, running)
		other.SetWriter(third, running)
		if err := c.maintenanceQuiescent(context.Background(), "test", "example", read); err != nil {
			t.Fatal(err)
		}
		if other.maintenanceQuiescent(context.Background(), "test", "example", read) == nil {
			t.Fatal("another Pod passed while this Pod held the claim")
		}
		if err := c.releaseMaintenanceSettlement(context.Background(), "test", "example", read); err != nil {
			t.Fatal(err)
		}
		if _, ok := settlerOf(current); ok {
			t.Fatalf("the claim stayed: %v", current.Labels)
		}
		if err := other.maintenanceQuiescent(context.Background(), "test", "example", read); err != nil {
			t.Fatalf("another Pod still waited for the claim that this Pod gave up: %v", err)
		}
	})
	for _, test := range []struct {
		name   string
		labels map[string]string
		active bool
	}{
		{"the claim of another Pod", claim(third, 8), false},
		{"its claim of an earlier revision", claim(testWriter, 7), false},
		{"its claim while a writer of this Pod runs", claim(testWriter, 8), true},
	} {
		t.Run(test.name, func(t *testing.T) {
			current := revision(maps.Clone(test.labels))
			kept := maps.Clone(current.Labels)
			read := func(context.Context, string, string) (*release.Release, error) { return current, nil }
			c := &Client{}
			heldRevisionSecret(c, current)
			c.SetWriter(testWriter, running)
			if test.active {
				_, done, err := c.beginReleaseWrite("test", "example")
				if err != nil {
					t.Fatal(err)
				}
				defer func() { _ = done() }()
			}
			if err := c.releaseMaintenanceSettlement(context.Background(), "test", "example", read); (err != nil) != test.active {
				t.Fatalf("release error %v, want one while a writer runs: %t", err, test.active)
			}
			if !maps.Equal(current.Labels, kept) {
				t.Fatalf("a claim that this Pod does not hold for the revision changed: %v", current.Labels)
			}
		})
	}
}

// The writer of the pending revision ended, but another Operator Pod may still
// settle the release from it.
func TestMaintenanceQuiescenceWaitsForASettlement(t *testing.T) {
	third := WriterIdentity{Namespace: "cetirun-system", Name: "cetirun-operator-6d8f9c7b5-klmno", UID: "2f8d4c11-6b3e-4a7f-9d21-5c0e8b7a3f44"}
	for _, test := range []struct {
		name     string
		settler  WriterIdentity
		revision int
		runs     bool
		accepted bool
	}{
		{"a running Pod settles it", third, 8, true, false},
		{"its settler ended", third, 8, false, true},
		{"this Pod settled it", testWriter, 8, false, true},
		{"settler labels of an earlier revision", third, 7, true, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			labels := writerLabels(otherWriter, 8)
			labels[settlerNamespaceLabel], labels[settlerPodLabel], labels[settlerUIDLabel] = test.settler.Namespace, test.settler.Name, test.settler.UID
			labels[settlerRevisionLabel] = strconv.Itoa(test.revision)
			current := &release.Release{Name: "example", Namespace: "test", Version: 8, Labels: labels,
				Info: &release.Info{Status: release.StatusPendingUpgrade, LastDeployed: helmtime.Time{Time: time.Now().Add(-time.Hour)}}}
			read := func(context.Context, string, string) (*release.Release, error) { return current, nil }
			c := &Client{}
			heldRevisionSecret(c, current)
			c.SetWriter(testWriter, func(_ context.Context, namespace, name string) (*corev1.Pod, error) {
				switch {
				case name == testWriter.Name:
					return &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, UID: types.UID(testWriter.UID)},
						Status: corev1.PodStatus{Phase: corev1.PodRunning}}, nil
				case name == third.Name && test.runs:
					return &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, UID: types.UID(third.UID)},
						Status: corev1.PodStatus{Phase: corev1.PodRunning}}, nil
				}
				return nil, apierrors.NewNotFound(corev1.Resource("pods"), name)
			})
			err := c.maintenanceQuiescent(context.Background(), "test", "example", read)
			if (err == nil) != test.accepted {
				t.Fatalf("quiescence %v, want accepted %v", err, test.accepted)
			}
			// An accepted handoff holds the claim of the settlement.
			if settler, ok := settlerOf(current); test.accepted && (!ok || settler != testWriter) {
				t.Fatalf("the handoff does not hold the claim: %v", current.Labels)
			}
		})
	}
}

func TestMaintenanceQuiescenceAcceptsARevisionWhoseWriterEnded(t *testing.T) {
	current := &release.Release{Name: "example", Namespace: "test", Version: 8, Labels: writerLabels(otherWriter, 8),
		Info: &release.Info{Status: release.StatusPendingUpgrade, LastDeployed: helmtime.Time{Time: time.Now().Add(-time.Hour)}}}
	read := func(context.Context, string, string) (*release.Release, error) { return current, nil }
	gone := writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name))
	fresh := &Client{}
	fresh.SetWriter(testWriter, gone)
	heldRevisionSecret(fresh, current)
	if err := fresh.maintenanceQuiescent(context.Background(), "test", "example", read); err != nil {
		t.Fatalf("a fresh client did not accept a revision whose writer ended: %v", err)
	}
	completed := &Client{}
	completed.SetWriter(testWriter, gone)
	completed.releaseWrite("test", "example").completed = rememberedRevision(7)
	if err := completed.maintenanceQuiescent(context.Background(), "test", "example", read); err != nil {
		t.Fatalf("a client whose last write was the previous revision did not accept a revision whose writer ended: %v", err)
	}
	active := &Client{}
	active.SetWriter(testWriter, writerPods(runningWriter(), nil))
	active.releaseWrite("test", "example").completed = rememberedRevision(7)
	if active.maintenanceQuiescent(context.Background(), "test", "example", read) == nil {
		t.Fatal("an hour-old revision of a running Operator Pod was accepted")
	}
}
