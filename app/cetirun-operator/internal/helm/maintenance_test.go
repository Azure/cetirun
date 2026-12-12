// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/Azure/CetiRun/app/cetirun-operator/internal/agents"
	"helm.sh/helm/v3/pkg/action"
	"helm.sh/helm/v3/pkg/chart"
	helmkube "helm.sh/helm/v3/pkg/kube"
	"helm.sh/helm/v3/pkg/release"
	"helm.sh/helm/v3/pkg/storage"
	"helm.sh/helm/v3/pkg/storage/driver"
	helmtime "helm.sh/helm/v3/pkg/time"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	kubefake "k8s.io/client-go/kubernetes/fake"
	typedcore "k8s.io/client-go/kubernetes/typed/core/v1"
	ktesting "k8s.io/client-go/testing"
)

const maintenanceNamespace = "cetirun-example"
const maintenanceReleaseName = "cetirun-example"

const maintenanceTemplate = `apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: runtime
  namespace: {{ .Release.Namespace }}
spec:
  replicas: {{ .Values.replicaCount }}
  serviceName: runtime
  selector:
    matchLabels: {app: runtime}
  volumeClaimTemplates:
    - metadata: {name: data}
      spec:
        accessModes: [ReadWriteOnce]
        resources:
          requests:
            storage: {{ .Values.claimSize | default "1Gi" }}
  template:
    metadata:
      labels: {app: runtime}
    spec:
      serviceAccountName: {{ .Values.account | default "agent" }}
      containers:
        - name: main
          image: registry.example.com/runtime:1
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: runtime-config
  namespace: {{ .Release.Namespace }}
data:
  message: {{ .Values.message | quote }}
---
apiVersion: v1
kind: Service
metadata:
  name: runtime
  namespace: {{ .Release.Namespace }}
spec:
  type: ClusterIP
  selector: {app: runtime}
  ports: [{port: 8080}]
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: agent
  namespace: {{ .Release.Namespace }}
automountServiceAccountToken: false
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: readonly
  namespace: {{ .Release.Namespace }}
rules:
  - apiGroups: [""]
    resources: [pods]
    verbs: [{{ .Values.permission | default "get" }}]
`

const maintenanceHookTemplate = `apiVersion: batch/v1
kind: Job
metadata:
  name: maintenance-hook
  namespace: {{ .Release.Namespace }}
  annotations:
    helm.sh/hook: pre-upgrade,post-upgrade
    helm.sh/hook-delete-policy: hook-succeeded
spec:
  template:
    spec:
      restartPolicy: Never
      containers:
        - name: hook
          image: registry.example.com/hook:{{ .Values.hookVersion | default "1" }}
`

func maintenanceFixture(t *testing.T, hooks bool) (*PreparedRelease, *action.Configuration, *sandboxActionKube, *sandboxActionStorage) {
	t.Helper()
	cfg, kube, store := sandboxActionConfig()
	ch := &chart.Chart{Metadata: &chart.Metadata{APIVersion: "v2", Name: "cetirun", Version: "1.0.0"},
		Values: map[string]any{}, Templates: []*chart.File{{Name: "templates/runtime.yaml", Data: []byte(maintenanceTemplate)}}}
	if hooks {
		ch.Templates = append(ch.Templates, &chart.File{Name: "templates/hook.yaml", Data: []byte(maintenanceHookTemplate)})
	}
	install := action.NewInstall(cfg)
	install.Namespace, install.ReleaseName, install.DisableHooks = maintenanceNamespace, maintenanceReleaseName, true
	if _, err := install.Run(ch, map[string]any{"replicaCount": 1, "message": "original"}); err != nil {
		t.Fatal(err)
	}
	p := &PreparedRelease{chart: ch, namespace: maintenanceNamespace, releaseName: maintenanceReleaseName,
		Agent: agents.ResolvedAgent{Type: "hermes"}, Values: map[string]any{"replicaCount": 0, "message": "desired"}}
	kube.writes, kube.hooks, kube.waits, kube.deletes, store.writes = nil, 0, 0, 0, 0
	return p, cfg, kube, store
}

func maintenanceApply(ctx context.Context, p *PreparedRelease, cfg *action.Configuration, revision int, guard func(context.Context) error) error {
	return clientWithQuotas(&quotaList{}).installOrUpgradeMaintenance(ctx, maintenanceNamespace, maintenanceReleaseName, p, revision, guard, bindAnyRestored,
		func(context.Context, string, func(context.Context) error, func(*http.Response, error)) (*action.Configuration, error) {
			return cfg, nil
		})
}

func allowMaintenance(context.Context) error { return nil }

// bindAnyRestored stands for the check of the readback of the Operator, which
// binds any object that the restoration created.
func bindAnyRestored(*unstructured.Unstructured) bool { return true }

// maintenanceFirstRevision is the identity of the first revision of the
// fixture, as a write of this process that created it would remember it.
func maintenanceFirstRevision(t *testing.T, cfg *action.Configuration) revisionIdentity {
	t.Helper()
	first, err := cfg.Releases.Get(maintenanceReleaseName, 1)
	if err != nil {
		t.Fatal(err)
	}
	return revisionIdentityOf(first)
}

func maintenanceSeedHistory(t *testing.T, cfg *action.Configuration, count int) {
	t.Helper()
	first, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil {
		t.Fatal(err)
	}
	first.Info.Status = release.StatusSuperseded
	if err := cfg.Releases.Update(first); err != nil {
		t.Fatal(err)
	}
	for revision := 2; revision <= count; revision++ {
		next := sandboxReleaseCopy(first)
		next.Version = revision
		if revision == count {
			next.Info.Status = release.StatusDeployed
		}
		if err := cfg.Releases.Create(next); err != nil {
			t.Fatal(err)
		}
	}
}

func TestMaintenanceSDKDisablesHooksKeepsHistoryAndOnlyUpdatesStoppedRuntime(t *testing.T) {
	p, cfg, kube, _ := maintenanceFixture(t, true)
	maintenanceSeedHistory(t, cfg, 15)
	checks := 0
	err := maintenanceApply(context.Background(), p, cfg, 15, func(context.Context) error { checks++; return nil })
	if err != nil {
		t.Fatal(err)
	}
	if checks < 4 || kube.hooks != 0 || kube.waits != 0 || kube.deletes != 0 {
		t.Fatal("maintenance skipped guards or ran hooks/waits/deletes")
	}
	if len(kube.writes) != 3 {
		t.Fatalf("expected only workload/config/service updates, got %d", len(kube.writes))
	}
	for _, object := range kube.writes {
		switch object.GetKind() {
		case "StatefulSet":
			replicas, _, _ := unstructured.NestedInt64(object.Object, "spec", "replicas")
			if replicas != 0 {
				t.Fatal("maintenance started a workload")
			}
		case "ConfigMap", "Service":
		default:
			t.Fatalf("protected resource reached update: %s", object.GetKind())
		}
	}
	history, err := readReleaseHistory(context.Background(), cfg, maintenanceNamespace, maintenanceReleaseName, 100)
	if err != nil {
		t.Fatal(err)
	}
	if len(history) != 16 || history[0].Version != 16 || history[0].Info.Status != release.StatusDeployed {
		t.Fatal("maintenance pruned history or lost the new revision")
	}
	if len(history[0].Hooks) != 1 || !history[0].Hooks[0].LastRun.StartedAt.IsZero() {
		t.Fatal("disabled hooks were run or lost from inspection history")
	}
	if p.maintenance != nil || len(p.manifest) != 0 || len(p.chart.Templates) != 2 {
		t.Fatal("maintenance mutated the caller's prepared release")
	}
}

func TestRepairHeldRevisionMarksOnlyThePendingHeldRevisionFailed(t *testing.T) {
	for _, test := range []struct {
		name     string
		pending  bool
		revision int
		repaired bool
	}{
		{"pending held revision", true, 2, true},
		{"another revision", true, 3, false},
		{"deployed latest revision", false, 1, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			_, cfg, _, _ := maintenanceFixture(t, false)
			if test.pending {
				first, err := cfg.Releases.Last(maintenanceReleaseName)
				if err != nil {
					t.Fatal(err)
				}
				pending := sandboxReleaseCopy(first)
				pending.Version, pending.Info.Status = 2, release.StatusPendingUpgrade
				if err := cfg.Releases.Create(pending); err != nil {
					t.Fatal(err)
				}
			}
			err := repairHeldRevision(cfg, maintenanceReleaseName, test.revision)
			last, readErr := cfg.Releases.Last(maintenanceReleaseName)
			if readErr != nil {
				t.Fatal(readErr)
			}
			if (err == nil) != test.repaired || (last.Info.Status == release.StatusFailed) != test.repaired {
				t.Fatalf("repair error %v, latest revision %d %s", err, last.Version, last.Info.Status)
			}
		})
	}
}

func TestOrdinaryUpgradeRecoversAnAbandonedRevision(t *testing.T) {
	for _, test := range []struct {
		name      string
		install   bool
		labels    map[string]string
		pod       *corev1.Pod
		anonymous bool
		recovered bool
	}{
		{"its writer ended", false, writerLabels(otherWriter, 2), nil, false, true},
		{"the writer of an install ended", true, writerLabels(otherWriter, 1), nil, false, true},
		{"its writer still runs", false, writerLabels(otherWriter, 2), runningWriter(), false, false},
		{"an unknown writer", false, nil, nil, false, false},
		// Its writer ended, but a process that cannot claim the revision
		// leaves it to an Operator Pod.
		{"a process without a Pod identity", false, map[string]string{completedRevisionLabel: "2"}, nil, true, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			p, cfg, _, _ := maintenanceFixture(t, false)
			first, err := cfg.Releases.Last(maintenanceReleaseName)
			if err != nil {
				t.Fatal(err)
			}
			pending := first
			if test.install {
				pending.Info.Status = release.StatusPendingInstall
			} else {
				pending = sandboxReleaseCopy(first)
				pending.Version, pending.Info.Status = 2, release.StatusPendingUpgrade
			}
			pending.Labels = test.labels
			pending.Info.LastDeployed = helmtime.Time{Time: time.Now().Add(-24 * time.Hour)}
			store := cfg.Releases.Create
			if test.install {
				store = cfg.Releases.Update
			}
			if err := store(pending); err != nil {
				t.Fatal(err)
			}
			c := &Client{}
			if test.pod != nil {
				c.SetWriter(testWriter, writerPods(test.pod, nil))
			} else if !test.anonymous {
				c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
			}
			claimableRevisions(t, c, cfg)
			err = c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
			history, historyErr := cfg.Releases.History(maintenanceReleaseName)
			if historyErr != nil {
				t.Fatal(historyErr)
			}
			statuses := map[int]release.Status{}
			for _, rel := range history {
				statuses[rel.Version] = rel.Info.Status
			}
			if test.recovered {
				// Helm supersedes the revision that it upgraded from, here the
				// repaired install.
				want := release.StatusFailed
				if test.install {
					want = release.StatusSuperseded
				}
				if err != nil || statuses[pending.Version] != want || statuses[pending.Version+1] != release.StatusDeployed {
					t.Fatalf("an abandoned revision blocked the upgrade: %v %v", err, statuses)
				}
				return
			}
			if err == nil || len(history) != 2 || statuses[2] != release.StatusPendingUpgrade {
				t.Fatalf("a pending revision of a writer that may still run was replaced: %v %v", err, statuses)
			}
		})
	}
}

// An interrupted upgrade that enabled the Copilot proxy created its objects.
// The last deployed revision and a retry that disables the proxy both lack it,
// so Helm itself would leave it in place.
func TestOrdinaryUpgradeRemovesTheObjectsOfAnAbandonedRevision(t *testing.T) {
	const proxyTemplate = `{{- if .Values.proxy }}
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: {{ .Release.Namespace }}
spec:
  replicas: 1
{{- end }}
`
	const added = `
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: cetirun-example
spec:
  replicas: 1
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: kept-config
  namespace: cetirun-example
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: foreign-config
  namespace: cetirun-example
`
	const retired = `
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: retired-config
  namespace: cetirun-example
`
	owner := map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace}
	for _, test := range []struct {
		name    string
		install bool
		pending bool
		proxy   bool
	}{
		{"a retry without the proxy", false, true, false},
		{"a retry with the proxy", false, true, true},
		{"an install without a deployed revision", true, true, false},
		// Helm leaves the objects of a revision that failed by itself too.
		{"a revision that failed by itself", false, false, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			p, cfg, kube, _ := maintenanceFixture(t, false)
			p.chart.Templates = append(p.chart.Templates, &chart.File{Name: "templates/proxy.yaml", Data: []byte(proxyTemplate)})
			if test.proxy {
				p.Values["proxy"] = true
			}
			deployed, err := cfg.Releases.Last(maintenanceReleaseName)
			if err != nil {
				t.Fatal(err)
			}
			interrupted := deployed
			if test.install {
				// Without a deployed revision, the upgrade itself compares the
				// abandoned install with the new revision, and Helm removes the
				// other objects of that install by its own rules.
				interrupted.Info.Status, interrupted.Labels = release.StatusPendingInstall, writerLabels(otherWriter, 1)
				interrupted.Manifest += added[:strings.Index(added, "\n---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: kept-config")]
				if err := cfg.Releases.Update(interrupted); err != nil {
					t.Fatal(err)
				}
			} else {
				// The deployed revision has an object that the retry no longer
				// contains.
				deployed.Manifest += retired
				if err := cfg.Releases.Update(deployed); err != nil {
					t.Fatal(err)
				}
				interrupted = sandboxReleaseCopy(deployed)
				interrupted.Version, interrupted.Info.Status, interrupted.Labels = 2, release.StatusPendingUpgrade, writerLabels(otherWriter, 2)
				interrupted.Manifest += added
				if !test.pending {
					interrupted.Info.Status, interrupted.Labels = release.StatusFailed, nil
				}
				if err := cfg.Releases.Create(interrupted); err != nil {
					t.Fatal(err)
				}
			}
			seed := func(apiVersion, kind, name string, annotations map[string]string) string {
				object := &unstructured.Unstructured{}
				object.SetAPIVersion(apiVersion)
				object.SetKind(kind)
				object.SetName(name)
				object.SetNamespace(maintenanceNamespace)
				object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
				object.SetAnnotations(annotations)
				object.SetUID(types.UID("synthetic-" + name))
				key := sandboxTestPath(object)
				kube.objects[key] = object
				return key
			}
			proxy := seed("apps/v1", "Deployment", "copilot-proxy", owner)
			kept := seed("v1", "ConfigMap", "kept-config", map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName,
				"meta.helm.sh/release-namespace": maintenanceNamespace, "helm.sh/resource-policy": "keep"})
			foreign := seed("v1", "ConfigMap", "foreign-config", map[string]string{"meta.helm.sh/release-name": "another-release",
				"meta.helm.sh/release-namespace": maintenanceNamespace})
			old := ""
			if !test.install {
				old = seed("v1", "ConfigMap", "retired-config", owner)
			}
			c := &Client{}
			c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
			claimableRevisions(t, c, cfg)
			upgrade := func() error {
				return c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
			}
			// The upgrade removes every object of the unsettled revision that
			// the retry lacks, in the order of its manifest.
			var want []string
			if old != "" {
				want = append(want, old)
			}
			if !test.proxy {
				want = append(want, proxy)
			}
			// Removals that keep failing create no revision, which could prune
			// the revision that lists the objects.
			kube.deleteError = errors.New("synthetic delete failure")
			for attempt := 1; attempt <= 12; attempt++ {
				err := upgrade()
				history, historyErr := cfg.Releases.History(maintenanceReleaseName)
				held, getErr := cfg.Releases.Get(maintenanceReleaseName, interrupted.Version)
				if err == nil || historyErr != nil || getErr != nil || len(history) != interrupted.Version || held.Info.Status != interrupted.Info.Status || kube.objects[proxy] == nil {
					t.Fatalf("attempt %d gave up the unsettled revision or added a revision: %v, %d revisions", attempt, err, len(history))
				}
			}
			kube.deleteError = nil
			if err := upgrade(); err != nil {
				t.Fatal(err)
			}
			latest, err := cfg.Releases.Last(maintenanceReleaseName)
			abandoned, getErr := cfg.Releases.Get(maintenanceReleaseName, interrupted.Version)
			if err != nil || getErr != nil || latest.Version != interrupted.Version+1 || latest.Info.Status != release.StatusDeployed || abandoned.Info.Status.IsPending() {
				t.Fatalf("the upgrade did not start again from the abandoned revision: %v %v", err, getErr)
			}
			if !slices.Equal(kube.removed, want) || (kube.objects[proxy] == nil) != slices.Contains(want, proxy) {
				t.Fatalf("removed %v, want %v", kube.removed, want)
			}
			if !test.install && (kube.objects[kept] == nil || kube.objects[foreign] == nil) {
				t.Fatal("an object with a keep policy or of another release was removed")
			}
			if old != "" && kube.objects[old] != nil {
				t.Fatal("the upgrade kept an object of the deployed revision that the new release does not contain")
			}
		})
	}
}

// An interrupted upgrade changed the gateway namespace in the Istio Sidecar and
// a key of a ConfigMap, and added another key; the retry has the values of the
// deployed revision again. Helm compares the deployed revision with the new
// one, so it would leave these changes.
func TestOrdinaryUpgradeRestoresTheFieldsThatAnAbandonedRevisionChanged(t *testing.T) {
	const sidecar = `
---
apiVersion: networking.istio.io/v1
kind: Sidecar
metadata:
  name: runtime
  namespace: cetirun-example
spec:
  egress:
    - hosts:
        - "gateway-a/*"
`
	p, cfg, kube, _ := maintenanceFixture(t, false)
	p.chart.Templates = append(p.chart.Templates, &chart.File{Name: "templates/sidecar.yaml", Data: []byte(strings.TrimPrefix(sidecar, "\n---\n"))},
		// A Sidecar that the abandoned revision created, which Helm adopts with
		// its planned version as the baseline.
		&chart.File{Name: "templates/egress.yaml", Data: []byte(strings.Replace(strings.TrimPrefix(sidecar, "\n---\n"), "name: runtime", "name: egress", 1))})
	// The retry also changes a Role that the abandoned revision left as it was
	// deployed: that change is the upgrade's own.
	p.Values["permission"] = "list"
	deployed, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil {
		t.Fatal(err)
	}
	deployed.Manifest += sidecar
	if err := cfg.Releases.Update(deployed); err != nil {
		t.Fatal(err)
	}
	interrupted := sandboxReleaseCopy(deployed)
	interrupted.Version, interrupted.Info.Status, interrupted.Labels = 2, release.StatusPendingUpgrade, writerLabels(otherWriter, 2)
	for _, change := range [][2]string{
		{"gateway-a/*", "gateway-b/*"},
		{`  message: "original"`, "  message: \"abandoned\"\n  extra: \"from-the-abandoned-revision\""},
		{"storage: 1Gi", "storage: 2Gi"},
	} {
		if !strings.Contains(interrupted.Manifest, change[0]) {
			t.Fatalf("the deployed manifest has no %q", change[0])
		}
		interrupted.Manifest = strings.Replace(interrupted.Manifest, change[0], change[1], 1)
	}
	interrupted.Manifest += strings.Replace(strings.Replace(sidecar, "name: runtime", "name: egress", 1), "gateway-a/*", "gateway-b/*", 1)
	if err := cfg.Releases.Create(interrupted); err != nil {
		t.Fatal(err)
	}
	path := func(apiVersion, kind, name string) string {
		object := &unstructured.Unstructured{}
		object.SetAPIVersion(apiVersion)
		object.SetKind(kind)
		object.SetName(name)
		object.SetNamespace(maintenanceNamespace)
		return sandboxTestPath(object)
	}
	// What the interrupted write left live.
	live := &unstructured.Unstructured{Object: map[string]any{"apiVersion": "networking.istio.io/v1", "kind": "Sidecar",
		"spec": map[string]any{"egress": []any{map[string]any{"hosts": []any{"gateway-b/*"}}}}}}
	live.SetName("runtime")
	live.SetNamespace(maintenanceNamespace)
	live.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
	live.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
	live.SetUID("synthetic-sidecar")
	egress := live.DeepCopy()
	egress.SetName("egress")
	egress.SetUID("synthetic-egress")
	sidecarPath, configPath := path("networking.istio.io/v1", "Sidecar", "runtime"), path("v1", "ConfigMap", "runtime-config")
	egressPath := path("networking.istio.io/v1", "Sidecar", "egress")
	kube.objects[egressPath] = egress
	setPath, rolePath := path("apps/v1", "StatefulSet", "runtime"), path("rbac.authorization.k8s.io/v1", "Role", "readonly")
	kube.objects[sidecarPath] = live
	config := kube.objects[configPath]
	if config == nil || kube.objects[setPath] == nil || kube.objects[rolePath] == nil {
		t.Fatal("the fixture did not install the runtime objects")
	}
	config.Object["data"] = map[string]any{"message": "abandoned", "extra": "from-the-abandoned-revision"}
	// A change of the claim template is invalid in place; the pre-upgrade
	// hook replaces the StatefulSet for it.
	kube.patchInvalid = map[string]bool{setPath: true}
	// The upgrade patches objects as Helm does instead of replacing them.
	kube.helmPatches = true
	c := &Client{}
	c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
	claimableRevisions(t, c, cfg)
	if err := c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil }); err != nil {
		t.Fatal(err)
	}
	for _, sidecar := range []string{sidecarPath, egressPath} {
		if kube.patched[sidecar] == nil {
			t.Fatalf("the Sidecar %s kept the gateway of the abandoned revision", sidecar)
		}
		hosts, _, _ := unstructured.NestedSlice(kube.objects[sidecar].Object, "spec", "egress")
		if len(hosts) != 1 || fmt.Sprint(hosts[0]) != "map[hosts:[gateway-a/*]]" {
			t.Fatalf("the Sidecar %s kept the gateway of the abandoned revision: %v", sidecar, hosts)
		}
	}
	data, _, _ := unstructured.NestedStringMap(kube.objects[configPath].Object, "data")
	if kube.patched[configPath] == nil || len(data) != 1 || data["message"] != "desired" {
		t.Fatalf("the ConfigMap kept the data of the abandoned revision: %v", data)
	}
	if kube.patched[setPath] != nil || kube.patched[rolePath] != nil {
		t.Fatal("the recovery patched an object that the abandoned revision did not change, or an invalid change")
	}
	latest, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil || latest.Version != 3 || latest.Info.Status != release.StatusDeployed {
		t.Fatal("the upgrade did not start again from the abandoned revision", err)
	}
}

// releaseSecretView presents the revisions of cfg as the release Secrets of
// the Secrets driver, with resource versions, for the claim of a settlement and
// the completion receipt of a write. The release and its Secret are one object
// there, so an update of its labels changes the labels of the release, and a
// write of either changes the resource version that both readers see.
type releaseSecretView struct {
	typedcore.SecretInterface
	cfg      *action.Configuration
	releases driver.Driver
	versions map[string]int
	// read changes a Secret as it is read, for a claim that lands after the
	// release was read; conflict fails an update.
	read     func(*corev1.Secret)
	conflict error
	// afterGet runs after each read of a revision, from Helm storage or as
	// its Secret, for a write of another Pod that lands after that read.
	afterGet func(key string)
}

func claimableRevisions(t *testing.T, c *Client, cfg *action.Configuration) *releaseSecretView {
	t.Helper()
	view := &releaseSecretView{cfg: cfg, releases: cfg.Releases.Driver, versions: map[string]int{}}
	cfg.Releases = storage.Init(&versionedReleases{Driver: cfg.Releases.Driver, view: view})
	c.secrets = func(*action.Configuration, string) (typedcore.SecretInterface, error) { return view, nil }
	return view
}

// versionedReleases advances the resource version of the release Secret of a
// revision with each write of Helm storage, as Kubernetes does.
type versionedReleases struct {
	driver.Driver
	view *releaseSecretView
}

func (d *versionedReleases) Get(key string) (*release.Release, error) {
	rel, err := d.Driver.Get(key)
	if d.view.afterGet != nil {
		d.view.afterGet(key)
	}
	return rel, err
}

func (d *versionedReleases) Create(key string, rel *release.Release) error {
	if err := d.Driver.Create(key, rel); err != nil {
		return err
	}
	d.view.versions[key]++
	return nil
}

func (d *versionedReleases) Update(key string, rel *release.Release) error {
	if err := d.Driver.Update(key, rel); err != nil {
		return err
	}
	d.view.versions[key]++
	return nil
}

func (d *versionedReleases) Delete(key string) (*release.Release, error) {
	rel, err := d.Driver.Delete(key)
	if err == nil {
		d.view.versions[key]++
	}
	return rel, err
}

func (v *releaseSecretView) revision(key string) (*release.Release, error) {
	rel, err := v.releases.Get(key)
	if err != nil {
		return nil, apierrors.NewNotFound(corev1.Resource("secrets"), key)
	}
	return rel, nil
}

func (v *releaseSecretView) Get(_ context.Context, name string, _ metav1.GetOptions) (*corev1.Secret, error) {
	secret, err := v.secret(name)
	if err != nil {
		return nil, err
	}
	if v.read != nil {
		v.read(secret)
	}
	if v.afterGet != nil {
		v.afterGet(name)
	}
	return secret, nil
}

func (v *releaseSecretView) secret(name string) (*corev1.Secret, error) {
	version := v.versions[name]
	rel, err := v.revision(name)
	if err != nil {
		return nil, err
	}
	labels := map[string]string{"owner": "helm", "name": rel.Name, "version": fmt.Sprint(rel.Version), "status": string(rel.Info.Status)}
	for key, value := range rel.Labels {
		labels[key] = value
	}
	return &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: rel.Namespace, Labels: labels,
		ResourceVersion: fmt.Sprint(version)}, Data: map[string][]byte{"release": encodedRelease(rel)}}, nil
}

// List lists the release Secrets that the label selector of the Secrets
// driver selects, by the name and the owner of a release.
func (v *releaseSecretView) List(_ context.Context, options metav1.ListOptions) (*corev1.SecretList, error) {
	selector, err := labels.ConvertSelectorToLabelsMap(options.LabelSelector)
	if err != nil {
		return nil, err
	}
	found, err := v.releases.Query(selector)
	if err != nil && !errors.Is(err, driver.ErrReleaseNotFound) {
		return nil, err
	}
	list := &corev1.SecretList{}
	for _, rel := range found {
		secret, err := v.secret(fmt.Sprintf("%s.%s.v%d", storage.HelmStorageType, rel.Name, rel.Version))
		if err != nil {
			return nil, err
		}
		list.Items = append(list.Items, *secret)
	}
	return list, nil
}

// Update is conditional on the resource version of the Secret, unless the
// Secret has none, as Kubernetes allows for Secrets.
func (v *releaseSecretView) Update(_ context.Context, secret *corev1.Secret, _ metav1.UpdateOptions) (*corev1.Secret, error) {
	if v.conflict != nil {
		return nil, v.conflict
	}
	if secret.ResourceVersion != "" && secret.ResourceVersion != fmt.Sprint(v.versions[secret.Name]) {
		return nil, apierrors.NewConflict(corev1.Resource("secrets"), secret.Name, errors.New("stale resource version"))
	}
	rel, err := v.revision(secret.Name)
	if err != nil {
		return nil, err
	}
	updated := *rel
	updated.Labels = map[string]string{}
	for key, value := range secret.Labels {
		if key != "owner" && key != "name" && key != "version" && key != "status" {
			updated.Labels[key] = value
		}
	}
	if err := v.cfg.Releases.Update(&updated); err != nil {
		return nil, err
	}
	return secret, nil
}

// Two Operator Pods can both settle a release, for example while leader
// election is off. Only the one that claims the latest revision plans the
// upgrade and changes objects.
func TestOrdinaryUpgradeClaimsTheSettlement(t *testing.T) {
	const added = `
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: cetirun-example
spec:
  replicas: 1
`
	third := WriterIdentity{Namespace: "cetirun-system", Name: "cetirun-operator-6d8f9c7b5-klmno", UID: "2f8d4c11-6b3e-4a7f-9d21-5c0e8b7a3f44"}
	settledBy := func(pod WriterIdentity, revision int) map[string]string {
		return map[string]string{settlerNamespaceLabel: pod.Namespace, settlerPodLabel: pod.Name, settlerUIDLabel: pod.UID,
			settlerRevisionLabel: fmt.Sprint(revision)}
	}
	for _, test := range []struct {
		name    string
		pending bool
		settler map[string]string
		// runs keeps the third Pod running.
		runs    bool
		claimed bool
	}{
		{"an abandoned revision", true, nil, false, true},
		{"a failed revision", false, nil, false, true},
		{"a revision that this Pod settles", false, settledBy(testWriter, 2), false, true},
		{"a revision whose settler ended", false, settledBy(third, 2), false, true},
		{"the settler labels of an earlier revision", false, settledBy(third, 1), true, true},
		{"an abandoned revision that another running Pod settles", true, settledBy(third, 2), true, false},
		{"a failed revision that another running Pod settles", false, settledBy(third, 2), true, false},
		{"a claim that lands after the read", true, nil, true, false},
		{"a concurrent claim", false, nil, false, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			p, cfg, kube, _ := maintenanceFixture(t, false)
			first, err := cfg.Releases.Last(maintenanceReleaseName)
			if err != nil {
				t.Fatal(err)
			}
			unsettled := sandboxReleaseCopy(first)
			unsettled.Version, unsettled.Info.Status, unsettled.Labels = 2, release.StatusFailed, map[string]string{}
			if test.pending {
				unsettled.Info.Status, unsettled.Labels = release.StatusPendingUpgrade, writerLabels(otherWriter, 2)
			}
			for key, value := range test.settler {
				unsettled.Labels[key] = value
			}
			unsettled.Manifest += added
			if err := cfg.Releases.Create(unsettled); err != nil {
				t.Fatal(err)
			}
			object := &unstructured.Unstructured{}
			object.SetAPIVersion("apps/v1")
			object.SetKind("Deployment")
			object.SetName("copilot-proxy")
			object.SetNamespace(maintenanceNamespace)
			object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
			object.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
			object.SetUID("synthetic-copilot-proxy")
			proxy := sandboxTestPath(object)
			kube.objects[proxy] = object
			c := &Client{}
			c.SetWriter(testWriter, func(_ context.Context, namespace, name string) (*corev1.Pod, error) {
				switch {
				case namespace == otherWriter.Namespace && name == otherWriter.Name, namespace == third.Namespace && name == third.Name && !test.runs:
					return nil, apierrors.NewNotFound(corev1.Resource("pods"), name)
				case namespace == third.Namespace && name == third.Name:
					return &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, UID: types.UID(third.UID)},
						Status: corev1.PodStatus{Phase: corev1.PodRunning}}, nil
				}
				return nil, fmt.Errorf("unexpected Pod read %s/%s", namespace, name)
			})
			secrets := claimableRevisions(t, c, cfg)
			switch test.name {
			case "a claim that lands after the read":
				secrets.read = func(secret *corev1.Secret) {
					for key, value := range settledBy(third, 2) {
						secret.Labels[key] = value
					}
				}
			case "a concurrent claim":
				secrets.conflict = apierrors.NewConflict(corev1.Resource("secrets"), "release", errors.New("synthetic concurrent claim"))
			}
			err = c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
			settled, getErr := cfg.Releases.Get(maintenanceReleaseName, 2)
			if getErr != nil {
				t.Fatal(getErr)
			}
			if test.claimed {
				if err != nil || settled.Labels[settlerUIDLabel] != testWriter.UID || settled.Labels[settlerRevisionLabel] != "2" ||
					kube.objects[proxy] != nil || settled.Info.Status.IsPending() {
					t.Fatalf("the claimed revision was not settled: %v %v", err, settled.Labels)
				}
				return
			}
			if err == nil || len(kube.removed) != 0 || kube.objects[proxy] == nil || settled.Info.Status.IsPending() != test.pending ||
				settled.Labels[settlerUIDLabel] == testWriter.UID {
				t.Fatalf("a revision that this Pod did not claim was settled: %v, removed %v", err, kube.removed)
			}
		})
	}
}

// The Operator Pod that settled a failed revision wrote a newer revision, for
// example with a newer image of the Copilot proxy, and ended after this Pod
// had read the history. The newer revision leaves the Secret of the failed one
// as it was, so this Pod can take the claim of the ended Pod over. A claim
// holds only while its revision is the latest of the release: this Pod gives
// it up and stops, in an ordinary upgrade before the settlement changes the
// proxy, and in a handoff before its quiescence passes; so does its own claim
// of an earlier pass.
func TestASettlementClaimHoldsOnlyOnTheLatestRevision(t *testing.T) {
	const proxy = `
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: cetirun-example
spec:
  replicas: 1
`
	ended := WriterIdentity{Namespace: "cetirun-system", Name: "cetirun-operator-6d8f9c7b5-klmno", UID: "2f8d4c11-6b3e-4a7f-9d21-5c0e8b7a3f44"}
	claimOf := func(pod WriterIdentity) map[string]string {
		return map[string]string{settlerNamespaceLabel: pod.Namespace, settlerPodLabel: pod.Name, settlerUIDLabel: pod.UID, settlerRevisionLabel: "2"}
	}
	for _, path := range []string{"an ordinary upgrade", "a handoff", "its own claim of an earlier pass"} {
		t.Run(path, func(t *testing.T) {
			p, cfg, kube, _ := maintenanceFixture(t, false)
			first, err := cfg.Releases.Last(maintenanceReleaseName)
			if err != nil {
				t.Fatal(err)
			}
			failed := sandboxReleaseCopy(first)
			failed.Version, failed.Info.Status, failed.Labels = 2, release.StatusFailed, claimOf(ended)
			if path == "its own claim of an earlier pass" {
				failed.Labels = claimOf(testWriter)
			}
			failed.Manifest += proxy
			if err := cfg.Releases.Create(failed); err != nil {
				t.Fatal(err)
			}
			stale := sandboxReleaseCopy(failed)
			object := &unstructured.Unstructured{}
			object.SetAPIVersion("apps/v1")
			object.SetKind("Deployment")
			object.SetName("copilot-proxy")
			object.SetNamespace(maintenanceNamespace)
			object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
			object.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
			object.SetUID("synthetic-copilot-proxy")
			kube.objects[sandboxTestPath(object)] = object
			newer := sandboxReleaseCopy(first)
			newer.Version, newer.Info.Status, newer.Labels = 3, release.StatusDeployed, map[string]string{}
			newer.Manifest += proxy
			wrote := false
			write := func() {
				if !wrote {
					wrote = true
					if err := cfg.Releases.Create(newer); err != nil {
						t.Fatal(err)
					}
				}
			}
			c := &Client{}
			c.SetWriter(testWriter, func(_ context.Context, namespace, name string) (*corev1.Pod, error) {
				if namespace == ended.Namespace && name == ended.Name {
					// The settler wrote the newer revision before it ended.
					write()
					return nil, apierrors.NewNotFound(corev1.Resource("pods"), name)
				}
				return nil, fmt.Errorf("unexpected Pod read %s/%s", namespace, name)
			})
			claimableRevisions(t, c, cfg)
			switch path {
			case "an ordinary upgrade":
				err = c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
			case "a handoff":
				err = c.maintenanceQuiescent(context.Background(), maintenanceNamespace, maintenanceReleaseName,
					func(context.Context, string, string) (*release.Release, error) { return stale, nil })
			default:
				write()
				err = c.claimSettlement(context.Background(), cfg, maintenanceNamespace, stale)
			}
			settled, getErr := cfg.Releases.Get(maintenanceReleaseName, 2)
			latest, lastErr := cfg.Releases.Last(maintenanceReleaseName)
			if getErr != nil || lastErr != nil {
				t.Fatal(getErr, lastErr)
			}
			if !wrote || err == nil || !strings.Contains(err.Error(), "no longer the latest revision") {
				t.Fatalf("a claim of a revision that is no longer the latest held: %v", err)
			}
			if _, claimed := settlerOf(settled); claimed || latest.Version != 3 {
				t.Fatalf("the claim stayed on the earlier revision, or this Pod wrote a revision: %v, latest %d", settled.Labels, latest.Version)
			}
			if kube.objects[sandboxTestPath(object)] == nil || len(kube.removed) != 0 {
				t.Fatalf("the settlement of the earlier revision changed objects: removed %v", kube.removed)
			}
		})
	}
}

// An interrupted upgrade enabled the Copilot proxy. A retry that keeps the
// proxy fails at its pre-upgrade hook, and the next retry disables the proxy:
// neither the last deployed revision nor the new one contains it.
func TestOrdinaryUpgradeSettlesARetryThatFailed(t *testing.T) {
	const proxyTemplate = `{{- if .Values.proxy }}
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: {{ .Release.Namespace }}
spec:
  replicas: 1
{{- end }}
`
	const added = `
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: cetirun-example
spec:
  replicas: 1
`
	// The pre-upgrade hook of this chart fails.
	p, cfg, kube, _ := maintenanceFixture(t, true)
	p.chart.Templates = append(p.chart.Templates, &chart.File{Name: "templates/proxy.yaml", Data: []byte(proxyTemplate)})
	first, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil {
		t.Fatal(err)
	}
	abandoned := sandboxReleaseCopy(first)
	abandoned.Version, abandoned.Info.Status, abandoned.Labels = 2, release.StatusPendingUpgrade, writerLabels(otherWriter, 2)
	abandoned.Manifest += added
	if err := cfg.Releases.Create(abandoned); err != nil {
		t.Fatal(err)
	}
	object := &unstructured.Unstructured{}
	object.SetAPIVersion("apps/v1")
	object.SetKind("Deployment")
	object.SetName("copilot-proxy")
	object.SetNamespace(maintenanceNamespace)
	object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
	object.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
	object.SetUID("synthetic-copilot-proxy")
	proxy := sandboxTestPath(object)
	kube.objects[proxy] = object
	c := &Client{}
	c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
	claimableRevisions(t, c, cfg)
	upgrade := func() error {
		return c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
	}
	statuses := func() map[int]release.Status {
		t.Helper()
		history, err := cfg.Releases.History(maintenanceReleaseName)
		if err != nil {
			t.Fatal(err)
		}
		result := map[int]release.Status{}
		for _, rel := range history {
			result[rel.Version] = rel.Info.Status
		}
		return result
	}
	p.Values["proxy"] = true
	if err := upgrade(); err == nil || kube.objects[proxy] == nil || len(kube.removed) != 0 {
		t.Fatalf("the retry that keeps the proxy did not fail at its hook, or removed the proxy: %v, removed %v", err, kube.removed)
	}
	if got := statuses(); got[2] != release.StatusFailed || got[3] != release.StatusFailed {
		t.Fatalf("revisions %v, want the abandoned and the retry failed", got)
	}
	delete(p.Values, "proxy")
	if err := upgrade(); err == nil {
		t.Fatal("the hooks of the next retry did not fail")
	}
	if kube.objects[proxy] != nil || !slices.Equal(kube.removed, []string{proxy}) {
		t.Fatalf("the proxy of the abandoned revision outlived a failed retry: removed %v", kube.removed)
	}
}

// Failure history that an earlier Operator left without settling it. One
// revision enabled the Copilot proxy, changed the gateway of the Istio Sidecar
// and the message of the runtime ConfigMap, added a key to it, and then failed
// at its post-upgrade hook; the other one recorded the deployed values, but its
// pre-upgrade hook failed before it changed any object. Helm compares the
// deployed revision with the new one, which agree, and patches a custom
// resource without reading the live object.
func TestOrdinaryUpgradeSettlesEveryRevisionAfterTheDeployedOne(t *testing.T) {
	for _, test := range []struct {
		name    string
		changed int
	}{
		{"an earlier change behind a revision with the deployed values", 2},
		{"a later change after a revision with the deployed values", 3},
		// No revision was deployed: the install made the changes and failed,
		// and Helm compares the latest revision with the new one.
		{"a failed install before revisions with the planned values", 1},
	} {
		t.Run(test.name, func(t *testing.T) { settleFailureHistory(t, test.changed) })
	}
}

func settleFailureHistory(t *testing.T, changed int) {
	const sidecar = `
---
apiVersion: networking.istio.io/v1
kind: Sidecar
metadata:
  name: runtime
  namespace: cetirun-example
spec:
  egress:
    - hosts:
        - "gateway-a/*"
`
	const proxy = `
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: cetirun-example
spec:
  replicas: 1
`
	p, cfg, kube, _ := maintenanceFixture(t, false)
	p.chart.Templates = append(p.chart.Templates, &chart.File{Name: "templates/sidecar.yaml", Data: []byte(strings.TrimPrefix(sidecar, "\n---\n"))})
	deployed, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil {
		t.Fatal(err)
	}
	deployed.Manifest += sidecar
	original := sandboxReleaseCopy(deployed)
	for version := 1; version <= 3; version++ {
		revision := sandboxReleaseCopy(original)
		revision.Version, revision.Info.Status = version, release.StatusFailed
		if version == 1 && changed != 1 {
			revision.Info.Status = release.StatusDeployed
		}
		if version == changed {
			for _, change := range [][2]string{
				{"gateway-a/*", "gateway-b/*"},
				{`  message: "original"`, "  message: \"changed\"\n  extra: \"from-the-failed-revision\""},
			} {
				if !strings.Contains(revision.Manifest, change[0]) {
					t.Fatalf("the deployed manifest has no %q", change[0])
				}
				revision.Manifest = strings.Replace(revision.Manifest, change[0], change[1], 1)
			}
			revision.Manifest += proxy
		}
		store := cfg.Releases.Create
		if version == 1 {
			store = cfg.Releases.Update
		}
		if err := store(revision); err != nil {
			t.Fatal(err)
		}
	}
	// What the revision with the changes left live.
	owned := func(apiVersion, kind, name string) *unstructured.Unstructured {
		object := &unstructured.Unstructured{Object: map[string]any{}}
		object.SetAPIVersion(apiVersion)
		object.SetKind(kind)
		object.SetName(name)
		object.SetNamespace(maintenanceNamespace)
		object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
		object.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
		object.SetUID(types.UID("synthetic-" + name))
		return object
	}
	proxyObject := owned("apps/v1", "Deployment", "copilot-proxy")
	proxyPath := sandboxTestPath(proxyObject)
	kube.objects[proxyPath] = proxyObject
	live := owned("networking.istio.io/v1", "Sidecar", "runtime")
	live.Object["spec"] = map[string]any{"egress": []any{map[string]any{"hosts": []any{"gateway-b/*"}}}}
	sidecarPath := sandboxTestPath(live)
	kube.objects[sidecarPath] = live
	configPath := sandboxTestPath(owned("v1", "ConfigMap", "runtime-config"))
	if kube.objects[configPath] == nil {
		t.Fatal("the fixture did not install the runtime ConfigMap")
	}
	kube.objects[configPath].Object["data"] = map[string]any{"message": "changed", "extra": "from-the-failed-revision"}
	// The upgrade patches objects as Helm does instead of replacing them.
	kube.helmPatches = true
	c := &Client{}
	c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
	claimableRevisions(t, c, cfg)
	if err := c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil }); err != nil {
		t.Fatal(err)
	}
	if kube.objects[proxyPath] != nil || !slices.Equal(kube.removed, []string{proxyPath}) {
		t.Fatalf("the proxy of a failed revision outlived the upgrade: removed %v", kube.removed)
	}
	if hosts, _, _ := unstructured.NestedSlice(kube.objects[sidecarPath].Object, "spec", "egress"); len(hosts) != 1 || fmt.Sprint(hosts[0]) != "map[hosts:[gateway-a/*]]" {
		t.Fatalf("the Sidecar kept the gateway of a failed revision: %v", hosts)
	}
	if data, _, _ := unstructured.NestedStringMap(kube.objects[configPath].Object, "data"); len(data) != 1 || data["message"] != "desired" {
		t.Fatalf("the ConfigMap kept the data of a failed revision: %v", data)
	}
	latest, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil || latest.Version != 4 || latest.Info.Status != release.StatusDeployed {
		t.Fatal("the upgrade did not deploy after the failed revisions", err)
	}
}

// A retry switches HOME from the claim of the chart to an existing claim of the
// same name, so the plan lacks the claim. Helm deletes a claim only after the
// pre-upgrade hook of the chart has checked that HOME is retained, which here
// stops the upgrade, so the claim must stay.
func TestOrdinaryUpgradeLeavesStorageToHelm(t *testing.T) {
	const claim = `apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: runtime-data
  namespace: cetirun-example
spec:
  accessModes: [ReadWriteOnce]
  resources:
    requests:
      storage: 1Gi
`
	// The pre-upgrade hook of this chart fails.
	p, cfg, kube, _ := maintenanceFixture(t, true)
	p.chart.Templates = append(p.chart.Templates, &chart.File{Name: "templates/claim.yaml",
		Data: []byte("{{- if not .Values.existingClaim }}\n" + claim + "{{- end }}\n")})
	deployed, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil {
		t.Fatal(err)
	}
	deployed.Manifest += "\n---\n" + claim
	if err := cfg.Releases.Update(deployed); err != nil {
		t.Fatal(err)
	}
	failed := sandboxReleaseCopy(deployed)
	failed.Version, failed.Info.Status = 2, release.StatusFailed
	if err := cfg.Releases.Create(failed); err != nil {
		t.Fatal(err)
	}
	object := &unstructured.Unstructured{}
	object.SetAPIVersion("v1")
	object.SetKind("PersistentVolumeClaim")
	object.SetName("runtime-data")
	object.SetNamespace(maintenanceNamespace)
	object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
	object.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
	object.SetUID("synthetic-runtime-data")
	path := sandboxTestPath(object)
	kube.objects[path] = object
	p.Values["existingClaim"] = "runtime-data"
	c := &Client{}
	c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
	claimableRevisions(t, c, cfg)
	err = c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
	if err == nil || kube.objects[path] == nil || slices.Contains(kube.removed, path) {
		t.Fatalf("the settlement deleted a claim before the pre-upgrade hook: %v, removed %v", err, kube.removed)
	}
}

// Another Operator Pod still applies v2 when this Pod decides that the release
// needs no settlement, and the upgrade of v2 fails before Helm reads the
// history for the upgrade of this Pod.
func TestOrdinaryUpgradeStartsFromTheRevisionThatItDecidedOn(t *testing.T) {
	const proxy = `
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: cetirun-example
spec:
  replicas: 1
`
	p, cfg, kube, _ := maintenanceFixture(t, false)
	deployed, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil {
		t.Fatal(err)
	}
	pending := sandboxReleaseCopy(deployed)
	pending.Version, pending.Info.Status, pending.Labels = 2, release.StatusPendingUpgrade, writerLabels(otherWriter, 2)
	pending.Manifest += proxy
	if err := cfg.Releases.Create(pending); err != nil {
		t.Fatal(err)
	}
	object := &unstructured.Unstructured{}
	object.SetAPIVersion("apps/v1")
	object.SetKind("Deployment")
	object.SetName("copilot-proxy")
	object.SetNamespace(maintenanceNamespace)
	object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
	object.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
	object.SetUID("synthetic-copilot-proxy")
	path := sandboxTestPath(object)
	kube.objects[path] = object
	// The first check reads whether the release exists; the second one starts
	// the upgrade of Helm.
	checks := 0
	kube.reachable = func() {
		if checks++; checks != 2 {
			return
		}
		failed, err := cfg.Releases.Get(maintenanceReleaseName, 2)
		if err != nil {
			t.Fatal(err)
		}
		failed.Info.Status = release.StatusFailed
		if err := cfg.Releases.Update(failed); err != nil {
			t.Fatal(err)
		}
	}
	c := &Client{}
	c.SetWriter(testWriter, writerPods(runningWriter(), nil))
	claimableRevisions(t, c, cfg)
	upgrade := func() error {
		return c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
	}
	err = upgrade()
	history, historyErr := cfg.Releases.History(maintenanceReleaseName)
	if err == nil || historyErr != nil || len(history) != 2 || kube.objects[path] == nil {
		t.Fatalf("Helm upgraded from a revision that changed after the decision: %v, %d revisions", err, len(history))
	}
	// The next write settles the failed revision first.
	if err := upgrade(); err != nil {
		t.Fatal(err)
	}
	latest, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil || latest.Version != 3 || latest.Info.Status != release.StatusDeployed || kube.objects[path] != nil {
		t.Fatalf("the next write did not settle the failed revision: %v", err)
	}
}

// historyHook runs a write of another Operator Pod once, right after the given
// read of the full history of the release.
type historyHook struct {
	driver.Driver
	reads, after int
	run          func()
}

func (d *historyHook) Query(labels map[string]string) ([]*release.Release, error) {
	found, err := d.Driver.Query(labels)
	if len(labels) == 2 && labels["name"] != "" && labels["owner"] == "helm" {
		if d.reads++; d.reads == d.after && d.run != nil {
			d.run()
		}
	}
	return found, err
}

// The ordinary upgrade reads the history to find an abandoned revision, and
// again to decide on its settlement. Another Operator Pod writes between these
// reads: it recovers the abandoned revision and deploys the next one with the
// same intent, or it deploys a newer intent of the Agent. This Pod writes
// nothing from a decision on an older revision or from its older intent, and
// the next pass decides again.
func TestOrdinaryUpgradeDecidesOnOneRevision(t *testing.T) {
	for _, test := range []struct {
		name      string
		abandoned bool
	}{
		{"an abandoned revision that another Pod recovered", true},
		{"a newer intent that another Pod deployed", false},
	} {
		t.Run(test.name, func(t *testing.T) {
			p, cfg, kube, _ := maintenanceFixture(t, false)
			deployed, err := cfg.Releases.Last(maintenanceReleaseName)
			if err != nil {
				t.Fatal(err)
			}
			latest := deployed.Version
			if test.abandoned {
				pending := sandboxReleaseCopy(deployed)
				pending.Version, pending.Info.Status, pending.Labels = 2, release.StatusPendingUpgrade, writerLabels(otherWriter, 2)
				if err := cfg.Releases.Create(pending); err != nil {
					t.Fatal(err)
				}
				latest = 2
			}
			c := &Client{}
			c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
			claimableRevisions(t, c, cfg)
			other := storage.Init(cfg.Releases.Driver)
			changed := false
			p.GuardSettlement(func(context.Context) error {
				if changed {
					return errors.New("synthetic newer intent of the Agent")
				}
				return nil
			})
			const recovered = "recovered by another Operator Pod"
			// The reads: whether the release exists, the search for an
			// abandoned revision, and the decision.
			cfg.Releases = storage.Init(&historyHook{Driver: cfg.Releases.Driver, after: 2, run: func() {
				if test.abandoned {
					abandoned, err := other.Get(maintenanceReleaseName, 2)
					if err != nil {
						t.Fatal(err)
					}
					failed := sandboxReleaseCopy(abandoned)
					failed.Info.Status, failed.Info.Description = release.StatusFailed, recovered
					if err := other.Update(failed); err != nil {
						t.Fatal(err)
					}
				}
				superseded := sandboxReleaseCopy(deployed)
				superseded.Info.Status = release.StatusSuperseded
				if err := other.Update(superseded); err != nil {
					t.Fatal(err)
				}
				next := sandboxReleaseCopy(deployed)
				next.Version, next.Info.Status, next.Labels = latest+1, release.StatusDeployed, writerLabels(otherWriter, latest+1)
				if err := other.Create(next); err != nil {
					t.Fatal(err)
				}
				// The recovery redeploys the same intent; a newer one comes
				// from a change of the Agent.
				changed = !test.abandoned
			}})
			err = c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
			history, historyErr := other.History(maintenanceReleaseName)
			if historyErr != nil {
				t.Fatal(historyErr)
			}
			if err == nil || len(history) != latest+1 || len(kube.writes) != 0 {
				t.Fatalf("the upgrade wrote from a decision on an older revision: %v, %d revisions, %d object writes", err, len(history), len(kube.writes))
			}
			if test.abandoned {
				abandoned, err := other.Get(maintenanceReleaseName, 2)
				if err != nil || abandoned.Info.Description != recovered {
					t.Fatalf("the upgrade marked a revision failed that another Pod had recovered: %v", err)
				}
			}
		})
	}
}

// A failed first install listed the Copilot proxy, which another release has
// replaced since. Without a deployed revision, Helm compares that install with
// the new revision and would delete the replacement by its name.
func TestOrdinaryUpgradeStopsBeforeHelmDeletesAnObjectOfAnotherOwner(t *testing.T) {
	const proxy = `
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: cetirun-example
spec:
  replicas: 1
`
	p, cfg, kube, _ := maintenanceFixture(t, false)
	install, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil {
		t.Fatal(err)
	}
	install.Info.Status = release.StatusFailed
	install.Manifest += proxy
	if err := cfg.Releases.Update(install); err != nil {
		t.Fatal(err)
	}
	replacement := &unstructured.Unstructured{}
	replacement.SetAPIVersion("apps/v1")
	replacement.SetKind("Deployment")
	replacement.SetName("copilot-proxy")
	replacement.SetNamespace(maintenanceNamespace)
	replacement.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
	replacement.SetAnnotations(map[string]string{"meta.helm.sh/release-name": "another-release", "meta.helm.sh/release-namespace": maintenanceNamespace})
	replacement.SetUID("synthetic-replacement")
	path := sandboxTestPath(replacement)
	kube.objects[path] = replacement
	c := &Client{}
	c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
	claimableRevisions(t, c, cfg)
	err = c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
	history, historyErr := cfg.Releases.History(maintenanceReleaseName)
	if err == nil || historyErr != nil || len(history) != 1 || kube.objects[path] == nil || len(kube.removed) != 0 {
		t.Fatalf("the upgrade went on although Helm would delete an object of another release: %v, %d revisions", err, len(history))
	}
}

// The last deployed revision enabled the Copilot proxy, and a retry that
// disabled it failed before Helm deleted the proxy; the next retry lacks it
// too. Helm deletes the proxy with that upgrade, but it only logs a deletion
// that fails, and records the upgrade all the same, after which no revision
// lists the proxy.
func TestOrdinaryUpgradeRemovesTheObjectsOfItsBaseline(t *testing.T) {
	const proxy = `
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: cetirun-example
spec:
  replicas: 1
`
	p, cfg, kube, _ := maintenanceFixture(t, false)
	deployed, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil {
		t.Fatal(err)
	}
	failed := sandboxReleaseCopy(deployed)
	failed.Version, failed.Info.Status = 2, release.StatusFailed
	deployed.Manifest += proxy
	if err := cfg.Releases.Update(deployed); err != nil {
		t.Fatal(err)
	}
	if err := cfg.Releases.Create(failed); err != nil {
		t.Fatal(err)
	}
	object := &unstructured.Unstructured{}
	object.SetAPIVersion("apps/v1")
	object.SetKind("Deployment")
	object.SetName("copilot-proxy")
	object.SetNamespace(maintenanceNamespace)
	object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
	object.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
	object.SetUID("synthetic-copilot-proxy")
	path := sandboxTestPath(object)
	kube.objects[path] = object
	c := &Client{}
	c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
	claimableRevisions(t, c, cfg)
	upgrade := func() error {
		return c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
	}
	kube.helmDeleteFails = true
	// A removal that fails creates no revision, which would no longer list
	// the proxy.
	kube.deleteError = errors.New("synthetic delete failure")
	err = upgrade()
	history, historyErr := cfg.Releases.History(maintenanceReleaseName)
	if err == nil || historyErr != nil || len(history) != 2 || kube.objects[path] == nil {
		t.Fatalf("the upgrade went on without the removal of the proxy: %v, %d revisions", err, len(history))
	}
	kube.deleteError = nil
	if err := upgrade(); err != nil {
		t.Fatal(err)
	}
	latest, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil || latest.Version != 3 || latest.Info.Status != release.StatusDeployed {
		t.Fatal("the upgrade did not deploy after the failed revision", err)
	}
	if kube.objects[path] != nil || !slices.Equal(kube.removed, []string{path}) {
		t.Fatalf("the proxy of the deployed revision outlived the upgrade: removed %v", kube.removed)
	}
}

// A failed revision changed the Pod template of the StatefulSet, and its
// upgrade rolled the Pod onto that template; the retry has the values of the
// deployed revision again. The settlement patches the StatefulSet before the
// pre-upgrade hook of the chart checks that HOME stays, so it checks first
// that the Pod it would stop or replace keeps its claims.
func TestOrdinaryUpgradeKeepsHomeBeforeItPatchesAStatefulSet(t *testing.T) {
	const (
		env    = "          env:\n            - name: EXAMPLE\n              value: from-the-failed-revision\n"
		volume = "      volumes:\n        - name: extra\n          persistentVolumeClaim:\n            claimName: extra-home\n"
	)
	for _, test := range []struct {
		name string
		// change is what the failed revision added to the Pod template: an
		// environment variable, or the volume of another claim.
		change string
		// deleting is a claim of the Pod that is being deleted.
		deleting string
		stopped  bool
		// invalid also changes the claim template, which Kubernetes refuses.
		invalid bool
		node    string
		refused string
	}{
		{"a claim that the replacement mounts", env, "", false, false, "node-a", ""},
		{"a claim that is being deleted", env, "data-runtime-0", false, false, "node-a", "data-runtime-0"},
		{"a claim that the replacement does not mount", volume, "", false, false, "node-a", "extra-home"},
		{"a stop", volume, "", true, false, "node-a", ""},
		{"a stop with a claim that is being deleted", env, "data-runtime-0", true, false, "node-a", "data-runtime-0"},
		{"a patch that Kubernetes refuses", volume, "", false, true, "node-a", ""},
		{"a Pod on no node", volume, "data-runtime-0", false, false, "", ""},
		{"no Pod", volume, "data-runtime-0", false, false, "none", ""},
	} {
		t.Run(test.name, func(t *testing.T) {
			p, cfg, kube, _ := maintenanceFixture(t, false)
			p.Values["replicaCount"] = 1
			if test.stopped {
				p.Values["replicaCount"] = 0
			}
			deployed, err := cfg.Releases.Last(maintenanceReleaseName)
			if err != nil {
				t.Fatal(err)
			}
			failed := sandboxReleaseCopy(deployed)
			failed.Version, failed.Info.Status = 2, release.StatusFailed
			anchor := "          image: registry.example.com/runtime:1\n"
			if test.change == volume {
				anchor = "      serviceAccountName: agent\n"
			}
			if !strings.Contains(failed.Manifest, anchor) || !strings.Contains(failed.Manifest, "storage: 1Gi") {
				t.Fatal("the deployed manifest has no Pod template or claim template to change")
			}
			failed.Manifest = strings.Replace(failed.Manifest, anchor, anchor+test.change, 1)
			if test.invalid {
				failed.Manifest = strings.Replace(failed.Manifest, "storage: 1Gi", "storage: 2Gi", 1)
			}
			if err := cfg.Releases.Create(failed); err != nil {
				t.Fatal(err)
			}
			// What the failed upgrade left live.
			objects, err := kube.Build(strings.NewReader(failed.Manifest), false)
			if err != nil {
				t.Fatal(err)
			}
			var set *unstructured.Unstructured
			for _, info := range objects {
				if object := info.Object.(*unstructured.Unstructured); object.GetKind() == "StatefulSet" {
					set = object
				}
			}
			if set == nil {
				t.Fatal("the failed revision has no StatefulSet")
			}
			setPath := sandboxTestPath(set)
			live := kube.objects[setPath]
			if live == nil {
				t.Fatal("the fixture did not install the StatefulSet")
			}
			live.Object["spec"] = set.Object["spec"]
			seed := func(object *unstructured.Unstructured) {
				object.SetNamespace(maintenanceNamespace)
				kube.objects[sandboxTestPath(object)] = object
			}
			volumes := []any{map[string]any{"name": "data", "persistentVolumeClaim": map[string]any{"claimName": "data-runtime-0"}}}
			if test.change == volume {
				volumes = append(volumes, map[string]any{"name": "extra", "persistentVolumeClaim": map[string]any{"claimName": "extra-home"}})
			}
			if test.node != "none" {
				pod := &unstructured.Unstructured{Object: map[string]any{"apiVersion": "v1", "kind": "Pod",
					"spec": map[string]any{"nodeName": test.node, "volumes": volumes}, "status": map[string]any{"phase": "Running"}}}
				pod.SetName("runtime-0")
				seed(pod)
			}
			for _, name := range []string{"data-runtime-0", "extra-home"} {
				claim := &unstructured.Unstructured{Object: map[string]any{"apiVersion": "v1", "kind": "PersistentVolumeClaim"}}
				claim.SetName(name)
				if name == test.deleting {
					claim.SetDeletionTimestamp(&metav1.Time{Time: time.Now()})
				}
				seed(claim)
			}
			if test.invalid {
				kube.patchInvalid = map[string]bool{setPath: true}
			}
			c := &Client{}
			c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
			claimableRevisions(t, c, cfg)
			err = c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
			history, historyErr := cfg.Releases.History(maintenanceReleaseName)
			if historyErr != nil {
				t.Fatal(historyErr)
			}
			if test.refused != "" {
				if err == nil || !strings.Contains(err.Error(), test.refused) || kube.patched[setPath] != nil || len(history) != 2 {
					t.Fatalf("the settlement changed the Pod of the StatefulSet although its claim %s would not stay: %v, %d revisions",
						test.refused, err, len(history))
				}
				return
			}
			if err != nil || len(history) != 3 || (kube.patched[setPath] == nil) != test.invalid {
				t.Fatalf("the settlement did not patch the StatefulSet whose claims stay: %v, %d revisions", err, len(history))
			}
		})
	}
}

// An ordinary upgrade claimed the settlement of a failed revision and stopped
// before Helm could write its next revision. It gives the claim up, so that
// another Operator Pod need not wait for work that ended; once Helm may have
// written, it keeps the claim.
func TestOrdinaryUpgradeGivesUpItsClaimBeforeItWrites(t *testing.T) {
	const proxy = `
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: cetirun-example
spec:
  replicas: 1
`
	for _, test := range []struct {
		name     string
		stop     func(*testing.T, *PreparedRelease, *action.Configuration, *sandboxActionKube)
		released bool
	}{
		{"a planning error", func(_ *testing.T, p *PreparedRelease, _ *action.Configuration, _ *sandboxActionKube) {
			p.chart.Templates = append(p.chart.Templates, &chart.File{Name: "templates/fail.yaml", Data: []byte(`{{ fail "synthetic planning failure" }}`)})
		}, true},
		{"a read error", func(_ *testing.T, _ *PreparedRelease, _ *action.Configuration, kube *sandboxActionKube) {
			kube.readError = errors.New("synthetic read failure")
		}, true},
		{"a revision that changed before Helm read the history", func(t *testing.T, _ *PreparedRelease, cfg *action.Configuration, kube *sandboxActionKube) {
			changed := false
			kube.reachable = func() {
				// Helm starts its upgrade once the settlement removed the proxy.
				if changed || len(kube.removed) == 0 {
					return
				}
				changed = true
				failed, err := cfg.Releases.Get(maintenanceReleaseName, 2)
				if err != nil {
					t.Fatal(err)
				}
				superseded := sandboxReleaseCopy(failed)
				superseded.Info.Status = release.StatusSuperseded
				if err := cfg.Releases.Update(superseded); err != nil {
					t.Fatal(err)
				}
			}
		}, true},
		{"a failure after Helm created its revision", func(_ *testing.T, _ *PreparedRelease, _ *action.Configuration, kube *sandboxActionKube) {
			kube.failAt = 1
		}, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			p, cfg, kube, _ := maintenanceFixture(t, false)
			deployed, err := cfg.Releases.Last(maintenanceReleaseName)
			if err != nil {
				t.Fatal(err)
			}
			failed := sandboxReleaseCopy(deployed)
			failed.Version, failed.Info.Status = 2, release.StatusFailed
			failed.Manifest += proxy
			if err := cfg.Releases.Create(failed); err != nil {
				t.Fatal(err)
			}
			object := &unstructured.Unstructured{}
			object.SetAPIVersion("apps/v1")
			object.SetKind("Deployment")
			object.SetName("copilot-proxy")
			object.SetNamespace(maintenanceNamespace)
			object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
			object.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
			object.SetUID("synthetic-copilot-proxy")
			kube.objects[sandboxTestPath(object)] = object
			c := &Client{}
			c.SetWriter(testWriter, writerPods(nil, apierrors.NewNotFound(corev1.Resource("pods"), otherWriter.Name)))
			claimableRevisions(t, c, cfg)
			test.stop(t, p, cfg, kube)
			err = c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
			claim, getErr := cfg.Releases.Get(maintenanceReleaseName, 2)
			if err == nil || getErr != nil {
				t.Fatalf("the upgrade did not stop: %v %v", err, getErr)
			}
			if settler, ok := settlerOf(claim); test.released == (ok && settler == testWriter) {
				t.Fatalf("the claim after the stop: %v, want it given up: %t", claim.Labels, test.released)
			}
		})
	}
}

// A handoff and an ordinary upgrade of another Operator Pod both find revision
// v2, whose writer ended. The claim of its settlement excludes them from each
// other over the whole transition of the handoff to Held.
func TestHandoffAndSettlementExcludeEachOther(t *testing.T) {
	const proxy = `
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: copilot-proxy
  namespace: cetirun-example
spec:
  replicas: 1
`
	third := WriterIdentity{Namespace: "cetirun-system", Name: "cetirun-operator-6d8f9c7b5-klmno", UID: "2f8d4c11-6b3e-4a7f-9d21-5c0e8b7a3f44"}
	// Both Operator Pods run; the writer of v2 ended.
	pods := func(_ context.Context, namespace, name string) (*corev1.Pod, error) {
		for _, pod := range []WriterIdentity{testWriter, third} {
			if name == pod.Name {
				return &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, UID: types.UID(pod.UID)},
					Status: corev1.PodStatus{Phase: corev1.PodRunning}}, nil
			}
		}
		return nil, apierrors.NewNotFound(corev1.Resource("pods"), name)
	}
	type fixture struct {
		p                 *PreparedRelease
		cfg               *action.Configuration
		kube              *sandboxActionKube
		handoff, ordinary *Client
		secrets           *releaseSecretView
		proxy             string
	}
	setup := func(t *testing.T, status release.Status) fixture {
		t.Helper()
		var f fixture
		f.p, f.cfg, f.kube, _ = maintenanceFixture(t, false)
		deployed, err := f.cfg.Releases.Last(maintenanceReleaseName)
		if err != nil {
			t.Fatal(err)
		}
		revision := sandboxReleaseCopy(deployed)
		revision.Version, revision.Info.Status, revision.Labels = 2, status, writerLabels(otherWriter, 2)
		revision.Manifest += proxy
		if err := f.cfg.Releases.Create(revision); err != nil {
			t.Fatal(err)
		}
		object := &unstructured.Unstructured{}
		object.SetAPIVersion("apps/v1")
		object.SetKind("Deployment")
		object.SetName("copilot-proxy")
		object.SetNamespace(maintenanceNamespace)
		object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
		object.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
		object.SetUID("synthetic-copilot-proxy")
		f.proxy = sandboxTestPath(object)
		f.kube.objects[f.proxy] = object
		f.handoff, f.ordinary = &Client{}, &Client{}
		f.handoff.SetWriter(testWriter, pods)
		f.ordinary.SetWriter(third, pods)
		f.secrets = claimableRevisions(t, f.handoff, f.cfg)
		f.ordinary.secrets = f.handoff.secrets
		return f
	}
	quiescent := func(f fixture) error {
		return f.handoff.maintenanceQuiescent(context.Background(), maintenanceNamespace, maintenanceReleaseName,
			func(_ context.Context, _, name string) (*release.Release, error) { return f.cfg.Releases.Last(name) })
	}
	upgrade := func(f fixture) error {
		return f.ordinary.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, f.p, func(string) (*action.Configuration, error) { return f.cfg, nil })
	}
	t.Run("a claim after the read of the handoff", func(t *testing.T) {
		f := setup(t, release.StatusPendingUpgrade)
		// The ordinary upgrade claims v2 between the read of the handoff and
		// its claim.
		f.secrets.read = func(secret *corev1.Secret) {
			secret.Labels[settlerNamespaceLabel], secret.Labels[settlerPodLabel], secret.Labels[settlerUIDLabel] = third.Namespace, third.Name, third.UID
			secret.Labels[settlerRevisionLabel] = "2"
		}
		if err := quiescent(f); err == nil {
			t.Fatal("the handoff passed although another Pod claimed the settlement after its read")
		}
	})
	for _, status := range []release.Status{release.StatusPendingUpgrade, release.StatusFailed} {
		t.Run("the handoff holds the claim of a "+string(status)+" revision", func(t *testing.T) {
			f := setup(t, status)
			if err := quiescent(f); err != nil {
				t.Fatal(err)
			}
			err := upgrade(f)
			held, getErr := f.cfg.Releases.Get(maintenanceReleaseName, 2)
			if err == nil || getErr != nil || held.Info.Status != status || len(f.kube.removed) != 0 || f.kube.objects[f.proxy] == nil {
				t.Fatalf("another Pod settled the revision that a handoff holds: %v, removed %v", err, f.kube.removed)
			}
		})
	}
	t.Run("a maintenance request before the claim of the settlement", func(t *testing.T) {
		f := setup(t, release.StatusPendingUpgrade)
		// The ordinary upgrade read the Agent before the request.
		f.p.GuardSettlement(func(context.Context) error { return errors.New("synthetic maintenance request") })
		err := upgrade(f)
		held, getErr := f.cfg.Releases.Get(maintenanceReleaseName, 2)
		if getErr != nil {
			t.Fatal(getErr)
		}
		if _, claimed := settlerOf(held); err == nil || claimed || len(f.kube.removed) != 0 || f.kube.objects[f.proxy] == nil {
			t.Fatalf("an upgrade whose intent changed settled or kept the claim: %v, removed %v", err, f.kube.removed)
		}
		if err := quiescent(f); err != nil {
			t.Fatalf("the handoff waited for a claim that the upgrade gave up: %v", err)
		}
	})
}

// A revision that a running writer is still applying is not settled: Helm
// refuses the upgrade until it ends.
func TestOrdinaryUpgradeDoesNotSettleUnderAPendingRevision(t *testing.T) {
	p, cfg, kube, _ := maintenanceFixture(t, false)
	first, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil {
		t.Fatal(err)
	}
	failed := sandboxReleaseCopy(first)
	failed.Version, failed.Info.Status = 2, release.StatusFailed
	failed.Manifest += "\n---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: failed-config\n  namespace: cetirun-example\n"
	pending := sandboxReleaseCopy(failed)
	pending.Version, pending.Info.Status, pending.Labels = 3, release.StatusPendingUpgrade, writerLabels(otherWriter, 3)
	for _, rel := range []*release.Release{failed, pending} {
		if err := cfg.Releases.Create(rel); err != nil {
			t.Fatal(err)
		}
	}
	object := &unstructured.Unstructured{}
	object.SetAPIVersion("v1")
	object.SetKind("ConfigMap")
	object.SetName("failed-config")
	object.SetNamespace(maintenanceNamespace)
	object.SetLabels(map[string]string{"app.kubernetes.io/managed-by": "Helm"})
	object.SetAnnotations(map[string]string{"meta.helm.sh/release-name": maintenanceReleaseName, "meta.helm.sh/release-namespace": maintenanceNamespace})
	object.SetUID("synthetic-failed-config")
	kube.objects[sandboxTestPath(object)] = object
	c := &Client{}
	c.SetWriter(testWriter, writerPods(runningWriter(), nil))
	claimableRevisions(t, c, cfg)
	err = c.installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
	latest, getErr := cfg.Releases.Last(maintenanceReleaseName)
	if err == nil || getErr != nil || latest.Version != 3 || !latest.Info.Status.IsPending() || len(kube.removed) != 0 || latest.Labels[settlerUIDLabel] != "" {
		t.Fatalf("the Operator settled a release whose writer still runs: %v, removed %v", err, kube.removed)
	}
}

func TestMaintenanceDoesNotChangeNormalHookOrHistoryPolicy(t *testing.T) {
	t.Run("normal hooks still execute with Wait false", func(t *testing.T) {
		p, cfg, kube, _ := maintenanceFixture(t, true)
		p.Values["maintenance"], p.Values["disableHooks"], p.Values["historyMax"] = true, true, 0
		err := (&Client{}).installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil })
		if err == nil || kube.hooks == 0 {
			t.Fatalf("ordinary hook behavior changed: hooks=%d, error=%v", kube.hooks, err)
		}
	})
	t.Run("normal history still retains ten", func(t *testing.T) {
		p, cfg, _, _ := maintenanceFixture(t, false)
		maintenanceSeedHistory(t, cfg, 15)
		if err := (&Client{}).installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p, func(string) (*action.Configuration, error) { return cfg, nil }); err != nil {
			t.Fatal(err)
		}
		history, err := cfg.Releases.History(maintenanceReleaseName)
		if err != nil || len(history) != 10 {
			t.Fatalf("ordinary history policy changed: count=%d error=%v", len(history), err)
		}
	})
}

// The hooks of an ordinary upgrade run again after a revision that failed, and
// when no revision was ever deployed, also for values that restore the deployed
// revision: the live StatefulSet may differ from what the baseline describes.
// Whether the running Pod is kept is decided apart: a change of only the pull
// binding keeps it in each case.
func TestOrdinaryUpgradeRunsHooksAfterAFailedRevision(t *testing.T) {
	values := func(pull ...any) map[string]any {
		return map[string]any{"replicaCount": 1, "message": "original", "runtime": map[string]any{"imagePullSecrets": pull}}
	}
	pull := map[string]any{"name": "registry-pull-exampleuid"}
	for _, c := range []struct {
		name        string
		baseline    release.Status
		failedAfter bool
		values      map[string]any
		hooks, keep bool
	}{
		{"identical retry of the deployed latest revision", release.StatusDeployed, false, values(), false, false},
		{"pull binding after the deployed latest revision", release.StatusDeployed, false, values(pull), false, true},
		{"deployed values after a failed revision", release.StatusDeployed, true, values(), true, false},
		{"pull binding after a failed revision", release.StatusDeployed, true, values(pull), true, true},
		{"pull binding without a deployed revision", release.StatusFailed, false, values(pull), true, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			p, cfg, kube, _ := maintenanceFixture(t, true)
			baseline, err := cfg.Releases.Last(maintenanceReleaseName)
			if err != nil {
				t.Fatal(err)
			}
			baseline.Config, baseline.Info.Status = values(), c.baseline
			if err := cfg.Releases.Update(baseline); err != nil {
				t.Fatal(err)
			}
			if c.failedAfter {
				failed := sandboxReleaseCopy(baseline)
				failed.Version, failed.Info.Status = baseline.Version+1, release.StatusFailed
				failed.Config = map[string]any{"replicaCount": 1, "message": "resized"}
				if err := cfg.Releases.Create(failed); err != nil {
					t.Fatal(err)
				}
			}
			p.Values = c.values
			// The fake client refuses every hook, so an upgrade that runs them fails.
			err = (&Client{}).installOrUpgrade(maintenanceNamespace, maintenanceReleaseName, p,
				func(string) (*action.Configuration, error) { return cfg, nil })
			applied, readErr := cfg.Releases.Last(maintenanceReleaseName)
			if readErr != nil {
				t.Fatal(readErr)
			}
			kept := object(applied.Config["runtime"])["preserveRunningPod"] == true
			if (kube.hooks != 0) != c.hooks || (err != nil) != c.hooks || kept != c.keep {
				t.Fatalf("hooks=%d, error=%v, keeps the Pod %t; want hooks %t, keeps the Pod %t", kube.hooks, err, kept, c.hooks, c.keep)
			}
		})
	}
}

func TestMaintenanceRejectsArgumentsBeforeConfiguration(t *testing.T) {
	for _, scenario := range []string{"nil context", "nil guard", "no check of restored objects", "revision zero", "namespace", "release", "unbound release", "running", "missing replicas", "string replicas", "sandbox"} {
		t.Run(scenario, func(t *testing.T) {
			p, _, _, _ := maintenanceFixture(t, false)
			ctx, guard, bindable, revision := context.Background(), allowMaintenance, bindAnyRestored, 1
			switch scenario {
			case "nil context":
				ctx = nil
			case "nil guard":
				guard = nil
			case "no check of restored objects":
				bindable = nil
			case "revision zero":
				revision = 0
			case "namespace":
				p.namespace = "another-namespace"
			case "release":
				p.releaseName = "another-release"
			case "unbound release":
				p.releaseName = ""
			case "running":
				p.Values["replicaCount"] = 1
			case "missing replicas":
				delete(p.Values, "replicaCount")
			case "string replicas":
				p.Values["replicaCount"] = "0"
			case "sandbox":
				p.Values["sandboxWorkload"] = map[string]any{}
			}
			configured := false
			err := (&Client{}).installOrUpgradeMaintenance(ctx, maintenanceNamespace, maintenanceReleaseName, p, revision, guard, bindable,
				func(context.Context, string, func(context.Context) error, func(*http.Response, error)) (*action.Configuration, error) {
					configured = true
					return nil, nil
				})
			if err == nil || configured {
				t.Fatal("invalid maintenance input reached cluster configuration")
			}
		})
	}
}

func TestMaintenanceRejectsMissingPendingAndChangedRevisionsWithoutWrites(t *testing.T) {
	for _, scenario := range []string{"missing", "revision", "pending-install", "pending-upgrade", "pending-rollback", "uninstalled", "read failure"} {
		t.Run(scenario, func(t *testing.T) {
			p, cfg, kube, store := maintenanceFixture(t, true)
			last, _ := cfg.Releases.Last(maintenanceReleaseName)
			revision := 1
			switch scenario {
			case "missing":
				_, _ = cfg.Releases.Delete(maintenanceReleaseName, 1)
			case "revision":
				revision = 2
			case "read failure":
				store.queryError = errors.New("synthetic read failure")
			default:
				last.Info.Status = release.Status(scenario)
				if err := cfg.Releases.Update(last); err != nil {
					t.Fatal(err)
				}
			}
			before := store.writes
			if err := maintenanceApply(context.Background(), p, cfg, revision, allowMaintenance); err == nil {
				t.Fatal("release conflict became success")
			}
			if store.writes != before || len(kube.writes) != 0 || kube.hooks != 0 {
				t.Fatal("rejected maintenance reached writes")
			}
		})
	}
}

func TestMaintenanceGuardFailureAtPreflightAndWriteBoundaries(t *testing.T) {
	for _, failAt := range []int{1, 2, 3, 4, 5} {
		t.Run(fmt.Sprint(failAt), func(t *testing.T) {
			p, cfg, kube, store := maintenanceFixture(t, true)
			failure := errors.New("synthetic withdrawn maintenance authority")
			calls := 0
			err := maintenanceApply(context.Background(), p, cfg, 1, func(context.Context) error {
				calls++
				if calls == failAt {
					return failure
				}
				return nil
			})
			if !errors.Is(err, failure) {
				t.Fatalf("guard failure was lost: %v", err)
			}
			if errors.Is(err, ErrMaintenanceNotSubmitted) != (failAt <= 3) {
				t.Fatalf("write submission outcome was not preserved: %v", err)
			}
			if failAt <= 3 && (store.writes != 0 || len(kube.writes) != 0) {
				t.Fatal("pre-submission rejection wrote resources")
			}
			if failAt == 4 && (store.writes != 1 || len(kube.writes) != 0) {
				t.Fatal("workload write was not fenced after the pending revision")
			}
			if kube.hooks != 0 || kube.deletes != 0 {
				t.Fatal("guard failure ran recovery hooks or deletion")
			}
		})
	}
}

func TestMaintenanceHistoryRoomMatchesTheReapply(t *testing.T) {
	for _, count := range []int{maintenanceHistoryLimit - 1, maintenanceHistoryLimit} {
		t.Run(fmt.Sprint(count), func(t *testing.T) {
			p, cfg, _, _ := maintenanceFixture(t, false)
			maintenanceSeedHistory(t, cfg, count)
			history, err := readReleaseHistory(context.Background(), cfg, maintenanceNamespace, maintenanceReleaseName, maintenanceHistoryLimit)
			if err != nil {
				t.Fatal(err)
			}
			room := maintenanceHistoryRoom(history) == nil
			applied := maintenanceApply(context.Background(), p, cfg, count, allowMaintenance) == nil
			if room != (count < maintenanceHistoryLimit) || applied != room {
				t.Fatalf("%d revisions: room %v, reapply %v", count, room, applied)
			}
		})
	}
}

// After Held, Kubernetes refuses a write of the restoration, for example
// because a quota of the namespace has no room or a token expired. A refusal
// of the revision, the first write of the attempt, with an answer in the 4xx
// range, or of the dry run of a create that the restoration makes after it,
// leaves the attempt unsubmitted, so the handoff tries it again once the quota
// has room or the token is valid. A failure without an answer of the API
// server may have stored the revision and keeps the attempt.
func TestMaintenanceRetriesAWriteThatKubernetesRefused(t *testing.T) {
	quota := apierrors.NewForbidden(corev1.Resource("secrets"), "sh.helm.release.v1.cetirun-example.v2", errors.New("exceeded quota"))
	expired := apierrors.NewUnauthorized("synthetic expired token")
	// The transport stops a write whose grant ended before it sends it; the
	// client and the Secrets driver of Helm wrap that error.
	notSent := fmt.Errorf("create: failed to create: %w", &url.Error{Op: "Post", URL: "https://example.com/api/v1/namespaces/test/secrets",
		Err: maintenanceNotSent{errors.New("synthetic withdrawn grant")}})
	for _, test := range []struct {
		name string
		err  error
	}{
		{"the revision, refused by a quota", quota},
		{"the revision, throttled", apierrors.NewTooManyRequests("synthetic priority and fairness", 1)},
		{"the revision, refused for an expired token", fmt.Errorf("create: failed to create: %w", expired)},
		// The Secrets driver of Helm reports the name of an object that
		// exists already as ErrReleaseExists.
		{"the revision, whose name another writer took", driver.ErrReleaseExists},
		{"the revision, stopped before it was sent", notSent},
	} {
		t.Run(test.name, func(t *testing.T) {
			p, cfg, kube, store := maintenanceFixture(t, false)
			store.createError = test.err
			if err := maintenanceApply(context.Background(), p, cfg, 1, allowMaintenance); !errors.Is(err, ErrMaintenanceNotSubmitted) || len(kube.writes) != 0 {
				t.Fatalf("a revision that was not stored counted as submitted: %v, %d object writes", err, len(kube.writes))
			}
			store.createError = nil
			if err := maintenanceApply(context.Background(), p, cfg, 1, allowMaintenance); err != nil {
				t.Fatal(err)
			}
			if latest, err := cfg.Releases.Last(maintenanceReleaseName); err != nil || latest.Version != 2 || latest.Info.Status != release.StatusDeployed {
				t.Fatal("the attempt after the refusal did not restore the release", err)
			}
		})
	}
	// The client sends the revision again after an answer that asks it to
	// retry. An earlier send without a definite answer may have stored it.
	for _, test := range []struct {
		name    string
		earlier func(sent func(*http.Response, error))
		err     error
	}{
		{"the revision, throttled after a send without an answer", func(sent func(*http.Response, error)) {
			sent(nil, errors.New("synthetic lost reply"))
		}, apierrors.NewTooManyRequests("synthetic priority and fairness", 1)},
		{"the revision, refused for an expired token after a server error", func(sent func(*http.Response, error)) {
			sent(&http.Response{StatusCode: http.StatusServiceUnavailable, Body: http.NoBody}, nil)
		}, expired},
	} {
		t.Run(test.name, func(t *testing.T) {
			p, cfg, _, store := maintenanceFixture(t, false)
			var sent func(*http.Response, error)
			store.beforeCreate = func() { test.earlier(sent) }
			store.createError = test.err
			err := (&Client{}).installOrUpgradeMaintenance(context.Background(), maintenanceNamespace, maintenanceReleaseName, p, 1, allowMaintenance, bindAnyRestored,
				func(_ context.Context, _ string, _ func(context.Context) error, observe func(*http.Response, error)) (*action.Configuration, error) {
					sent = observe
					return cfg, nil
				})
			if err == nil || errors.Is(err, ErrMaintenanceNotSubmitted) {
				t.Fatalf("a revision whose earlier send got no definite answer counted as unsubmitted: %v", err)
			}
		})
	}
	t.Run("the revision, without an answer", func(t *testing.T) {
		p, cfg, _, store := maintenanceFixture(t, false)
		store.createError = errors.New("synthetic lost reply")
		if err := maintenanceApply(context.Background(), p, cfg, 1, allowMaintenance); err == nil || errors.Is(err, ErrMaintenanceNotSubmitted) {
			t.Fatalf("a revision without an answer counted as unsubmitted: %v", err)
		}
	})
	// An interrupted install did not create the runtime ConfigMap.
	missing := func(t *testing.T, kube *sandboxActionKube) string {
		t.Helper()
		config := &unstructured.Unstructured{}
		config.SetAPIVersion("v1")
		config.SetKind("ConfigMap")
		config.SetName("runtime-config")
		config.SetNamespace(maintenanceNamespace)
		path := sandboxTestPath(config)
		if kube.objects[path] == nil {
			t.Fatal("the fixture has no runtime ConfigMap")
		}
		delete(kube.objects, path)
		return path
	}
	t.Run("a missing object, refused by a quota", func(t *testing.T) {
		p, cfg, kube, store := maintenanceFixture(t, false)
		path := missing(t, kube)
		kube.dryRunRefusal = &metav1.Status{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Status"}, Status: metav1.StatusFailure,
			Code: http.StatusForbidden, Reason: metav1.StatusReasonForbidden, Message: `configmaps "runtime-config" is forbidden: exceeded quota`}
		// The preflight before Held sends no create.
		if _, _, err := maintenancePreflight(context.Background(), maintenanceNamespace, maintenanceReleaseName, p, 1,
			func(context.Context, string) (*action.Configuration, error) { return cfg, nil }); err != nil || len(kube.dryRunCreates) != 0 {
			t.Fatalf("the preflight sent a create: %v, %v", err, kube.dryRunCreates)
		}
		err := maintenanceApply(context.Background(), p, cfg, 1, allowMaintenance)
		if !errors.Is(err, ErrMaintenanceNotSubmitted) || store.writes != 0 || len(kube.writes) != 0 || !slices.Equal(kube.dryRunCreates, []string{path}) {
			t.Fatalf("a refused create counted as submitted: %v, %d revision writes, %d object writes, dry runs %v",
				err, store.writes, len(kube.writes), kube.dryRunCreates)
		}
		kube.dryRunRefusal = nil
		if err := maintenanceApply(context.Background(), p, cfg, 1, allowMaintenance); err != nil {
			t.Fatal(err)
		}
		if kube.objects[path] == nil {
			t.Fatal("the attempt after the refusal did not create the missing ConfigMap")
		}
	})
	// Admission that cannot run a dry run leaves the create unvalidated, and
	// admission can change the object that it admits, after which the readback
	// of the restoration would wait for data that the cluster never keeps.
	// Either stops the attempt before it writes anything, and the next
	// attempt goes on once admission validates the create and keeps the
	// release, also with an annotation of its own.
	for _, test := range []struct {
		name    string
		refusal *metav1.Status
		admit   func(*unstructured.Unstructured)
	}{
		{"a missing object, and admission that cannot run a dry run", &metav1.Status{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Status"},
			Status: metav1.StatusFailure, Code: http.StatusBadRequest, Reason: metav1.StatusReasonBadRequest,
			Message: `admission webhook "policy.example.com" does not support dry run`}, nil},
		{"a missing object whose create admission changes", nil, func(admitted *unstructured.Unstructured) {
			if err := unstructured.SetNestedField(admitted.Object, "changed by admission", "data", "message"); err != nil {
				panic(err)
			}
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			p, cfg, kube, store := maintenanceFixture(t, false)
			path := missing(t, kube)
			kube.dryRunRefusal, kube.dryRunAdmit = test.refusal, test.admit
			err := maintenanceApply(context.Background(), p, cfg, 1, allowMaintenance)
			if !errors.Is(err, ErrMaintenanceNotSubmitted) || store.writes != 0 || len(kube.writes) != 0 || kube.objects[path] != nil {
				t.Fatalf("an unvalidated or changed create counted as submitted: %v, %d revision writes, %d object writes", err, store.writes, len(kube.writes))
			}
			kube.dryRunRefusal = nil
			kube.dryRunAdmit = func(admitted *unstructured.Unstructured) {
				annotations := admitted.GetAnnotations()
				annotations["policy.example.com/checked"] = "true"
				admitted.SetAnnotations(annotations)
			}
			if err := maintenanceApply(context.Background(), p, cfg, 1, allowMaintenance); err != nil || kube.objects[path] == nil {
				t.Fatalf("the attempt after admission kept the release did not create the missing ConfigMap: %v", err)
			}
		})
	}
}

func TestMaintenanceRecordsItsRevisionForTheNextHandoff(t *testing.T) {
	configure := func(cfg *action.Configuration) func(context.Context, string, func(context.Context) error, func(*http.Response, error)) (*action.Configuration, error) {
		return func(context.Context, string, func(context.Context) error, func(*http.Response, error)) (*action.Configuration, error) {
			return cfg, nil
		}
	}
	quiescent := func(c *Client, cfg *action.Configuration) error {
		return c.maintenanceQuiescent(context.Background(), maintenanceNamespace, maintenanceReleaseName,
			func(context.Context, string, string) (*release.Release, error) {
				return cfg.Releases.Last(maintenanceReleaseName)
			})
	}
	t.Run("verified revision", func(t *testing.T) {
		p, cfg, _, _ := maintenanceFixture(t, true)
		c := &Client{}
		// An earlier write of this process completed the first revision.
		c.releaseWrite(maintenanceNamespace, maintenanceReleaseName).completed = maintenanceFirstRevision(t, cfg)
		if err := c.installOrUpgradeMaintenance(context.Background(), maintenanceNamespace, maintenanceReleaseName, p, 1, allowMaintenance, bindAnyRestored, configure(cfg)); err != nil {
			t.Fatal(err)
		}
		if err := quiescent(c, cfg); err != nil {
			t.Fatalf("the next handoff did not accept the maintenance revision: %v", err)
		}
		last, err := cfg.Releases.Last(maintenanceReleaseName)
		if err != nil || last.Version != 2 || last.Info.Status != release.StatusDeployed || last.Labels[completedRevisionLabel] != "" {
			t.Fatalf("unexpected maintenance revision: %v", err)
		}
	})
	t.Run("revision without a recorded result", func(t *testing.T) {
		p, cfg, _, store := maintenanceFixture(t, true)
		c := &Client{}
		c.releaseWrite(maintenanceNamespace, maintenanceReleaseName).completed = maintenanceFirstRevision(t, cfg)
		failure, calls := errors.New("synthetic withdrawn maintenance authority"), 0
		err := c.installOrUpgradeMaintenance(context.Background(), maintenanceNamespace, maintenanceReleaseName, p, 1, func(context.Context) error {
			calls++
			if calls == 4 {
				return failure
			}
			return nil
		}, bindAnyRestored, configure(cfg))
		if !errors.Is(err, failure) || errors.Is(err, ErrMaintenanceNotSubmitted) || store.writes != 1 {
			t.Fatalf("the guard did not stop the write after its pending revision: %v", err)
		}
		if err := quiescent(c, cfg); err != nil {
			t.Fatalf("the pending revision of an ended maintenance write was not accepted: %v", err)
		}
	})
	t.Run("another active writer", func(t *testing.T) {
		p, cfg, kube, store := maintenanceFixture(t, true)
		c := &Client{}
		_, done, err := c.beginReleaseWrite(maintenanceNamespace, maintenanceReleaseName)
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = done() }()
		err = c.installOrUpgradeMaintenance(context.Background(), maintenanceNamespace, maintenanceReleaseName, p, 1, allowMaintenance, bindAnyRestored, configure(cfg))
		if !errors.Is(err, ErrMaintenanceNotSubmitted) || store.writes != 0 || len(kube.writes) != 0 {
			t.Fatalf("maintenance wrote beside an active writer: %v", err)
		}
	})
}

func TestMaintenanceGuardCannotChangePreparedValues(t *testing.T) {
	p, cfg, kube, store := maintenanceFixture(t, false)
	err := maintenanceApply(context.Background(), p, cfg, 1, func(context.Context) error { p.Values["replicaCount"] = 1; return nil })
	if err == nil || store.writes != 0 || len(kube.writes) != 0 {
		t.Fatal("changed prepared input was submitted")
	}
}

func TestMaintenanceDoesNotRerenderSourceAfterPreflight(t *testing.T) {
	p, cfg, _, _ := maintenanceFixture(t, true)
	calls := 0
	err := maintenanceApply(context.Background(), p, cfg, 1, func(context.Context) error {
		calls++
		if calls == 2 {
			p.chart.Templates = append(p.chart.Templates, &chart.File{Name: "templates/late.yaml", Data: []byte(`{{ fail "late source template was executed" }}`)})
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	last, _ := cfg.Releases.Last(maintenanceReleaseName)
	if strings.Contains(last.Manifest, "late source") {
		t.Fatal("unvalidated source reached the release")
	}
}

func TestMaintenanceRejectsHookPermissionStorageAndObjectChanges(t *testing.T) {
	for _, scenario := range []string{"hook", "permission", "storage", "account", "container privilege", "container mount", "credential reference", "namespace", "new object", "removed object", "running template", "CRD"} {
		t.Run(scenario, func(t *testing.T) {
			p, cfg, kube, store := maintenanceFixture(t, true)
			switch scenario {
			case "hook":
				p.Values["hookVersion"] = "2"
			case "permission":
				p.Values["permission"] = "delete"
			case "storage":
				p.Values["claimSize"] = "2Gi"
			case "account":
				p.Values["account"] = "foreign"
			case "container privilege":
				p.chart.Templates[0].Data = []byte(strings.Replace(maintenanceTemplate, "image: registry.example.com/runtime:1", "image: registry.example.com/runtime:1\n          securityContext: {privileged: true}", 1))
			case "container mount":
				p.chart.Templates[0].Data = []byte(strings.Replace(maintenanceTemplate, "image: registry.example.com/runtime:1", "image: registry.example.com/runtime:1\n          volumeMounts: [{name: data, mountPath: /foreign-home}]", 1))
			case "credential reference":
				p.chart.Templates[0].Data = []byte(strings.Replace(maintenanceTemplate, "image: registry.example.com/runtime:1", "image: registry.example.com/runtime:1\n          env: [{name: PRIVATE, valueFrom: {secretKeyRef: {name: foreign, key: token}}}]", 1))
			case "namespace":
				p.chart.Templates[0].Data = []byte(strings.Replace(maintenanceTemplate, "namespace: {{ .Release.Namespace }}", "namespace: foreign", 1))
			case "new object":
				p.chart.Templates = append(p.chart.Templates, &chart.File{Name: "templates/new.yaml", Data: []byte("apiVersion: v1\nkind: Secret\nmetadata:\n  name: new-secret\n")})
			case "removed object":
				p.chart.Templates[0].Data = []byte(strings.Split(maintenanceTemplate, "---\napiVersion: rbac.")[0])
			case "running template":
				p.chart.Templates[0].Data = []byte(strings.Replace(maintenanceTemplate, "replicas: {{ .Values.replicaCount }}", "replicas: 1", 1))
			case "CRD":
				p.chart.Files = []*chart.File{{Name: "crds/fixture.yaml", Data: []byte("kind: CustomResourceDefinition\n")}}
			}
			err := maintenanceApply(context.Background(), p, cfg, 1, allowMaintenance)
			if err == nil || store.writes != 0 || len(kube.writes) != 0 || kube.hooks != 0 {
				t.Fatalf("unsupported %s reached writes: %v", scenario, err)
			}
		})
	}
}

func TestMaintenanceRevisionChangingAfterPreflightDoesNotOverwrite(t *testing.T) {
	p, cfg, kube, store := maintenanceFixture(t, false)
	calls := 0
	err := maintenanceApply(context.Background(), p, cfg, 1, func(context.Context) error {
		calls++
		if calls == 2 {
			next, _ := cfg.Releases.Last(maintenanceReleaseName)
			next.Version, next.Info.Status = 2, release.StatusPendingUpgrade
			return cfg.Releases.Create(next)
		}
		return nil
	})
	if err == nil || store.writes != 1 || len(kube.writes) != 0 {
		t.Fatal("concurrent revision was overwritten")
	}
}

func TestMaintenanceHistoryReturnsBoundedExactInternalContent(t *testing.T) {
	_, cfg, _, store := maintenanceFixture(t, true)
	maintenanceSeedHistory(t, cfg, 12)
	history, err := readReleaseHistory(context.Background(), cfg, maintenanceNamespace, maintenanceReleaseName, 2)
	if err != nil || len(history) != 2 || history[0].Version != 12 || history[1].Version != 11 ||
		len(history[0].Hooks) != 1 || !strings.Contains(history[0].Manifest, "kind: StatefulSet") {
		t.Fatalf("incorrect release/history read: %v", err)
	}
	store.queryError = errors.New("synthetic storage unavailable, not found is not an absence proof")
	if _, err := readReleaseHistory(context.Background(), cfg, maintenanceNamespace, maintenanceReleaseName, 1); !errors.Is(err, store.queryError) {
		t.Fatal("read failure was hidden")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := readReleaseHistory(ctx, cfg, maintenanceNamespace, maintenanceReleaseName, 1); !errors.Is(err, context.Canceled) {
		t.Fatal("canceled read continued")
	}
}

func TestMaintenanceFailedInstallRevisionCanBeReappliedWithoutDroppingHistory(t *testing.T) {
	p, cfg, kube, _ := maintenanceFixture(t, true)
	last, _ := cfg.Releases.Last(maintenanceReleaseName)
	last.Info.Status = release.StatusFailed
	if err := cfg.Releases.Update(last); err != nil {
		t.Fatal(err)
	}
	if err := maintenanceApply(context.Background(), p, cfg, 1, allowMaintenance); err != nil {
		t.Fatal(err)
	}
	history, err := cfg.Releases.History(maintenanceReleaseName)
	if err != nil || len(history) != 2 || kube.hooks != 0 {
		t.Fatalf("failed revision was not retained: %v", err)
	}
}

func TestMaintenanceRequiresReadbackCapacityBeforeWriting(t *testing.T) {
	p, cfg, kube, store := maintenanceFixture(t, false)
	maintenanceSeedHistory(t, cfg, maintenanceHistoryLimit)
	before := store.writes
	if err := maintenanceApply(context.Background(), p, cfg, maintenanceHistoryLimit, allowMaintenance); err == nil {
		t.Fatal("maintenance committed a revision outside its readable history bound")
	}
	if store.writes != before || len(kube.writes) != 0 {
		t.Fatal("history capacity was checked after writes")
	}
}

func TestMaintenanceCustomUsesItsExistingSealedActionPreparation(t *testing.T) {
	cfg, kube, store := sandboxActionConfig()
	cfg.KubeClient = &maintenanceNamespaceKube{sandboxActionKube: kube}
	input := customInput(8080)
	first, err := prepareChart(testChart(t), input, false)
	if err != nil {
		t.Fatal(err)
	}
	if err := first.prepareCustomAction(cfg, maintenanceNamespace, maintenanceReleaseName); err != nil {
		t.Fatal(err)
	}
	if err := first.installOrUpgradeCustom(cfg, maintenanceNamespace, maintenanceReleaseName); err != nil {
		t.Fatal(err)
	}
	input["replicaCount"] = 0
	next, err := prepareChart(testChart(t), input, false)
	if err != nil {
		t.Fatal(err)
	}
	if err := next.prepareCustomAction(cfg, maintenanceNamespace, maintenanceReleaseName); err != nil {
		t.Fatal(err)
	}
	// Admission/API validation is represented by the mock kube client in this test.
	next.namespace, next.apiValidated = maintenanceNamespace, true
	kube.writes, store.writes = nil, 0
	if err := maintenanceApply(context.Background(), next, cfg, 1, allowMaintenance); err != nil {
		t.Fatal(err)
	}
	if kube.hooks != 0 || kube.waits != 0 {
		t.Fatal("Custom maintenance ran hooks or waited for readiness")
	}
	for _, obj := range kube.writes {
		if obj.GetKind() == "StatefulSet" {
			replicas, _, _ := unstructured.NestedInt64(obj.Object, "spec", "replicas")
			if replicas != 0 {
				t.Fatal("Custom maintenance started a workload")
			}
		}
	}
	current, _ := cfg.Releases.Last(maintenanceReleaseName)
	if current.Version != 2 || current.Info.Status != release.StatusDeployed {
		t.Fatal("Custom maintenance was not recorded")
	}
}

func maintenancePendingHeldRevision(t *testing.T, cfg *action.Configuration) {
	t.Helper()
	first, err := cfg.Releases.Last(maintenanceReleaseName)
	if err != nil {
		t.Fatal(err)
	}
	held := sandboxReleaseCopy(first)
	held.Version, held.Info.Status = first.Version+1, release.StatusPendingUpgrade
	if err := cfg.Releases.Create(held); err != nil {
		t.Fatal(err)
	}
}

func TestMaintenancePreflightPlansTheRepairedHeldRevision(t *testing.T) {
	for _, test := range []struct {
		name       string
		change     func(*PreparedRelease)
		revision   int
		compatible bool
	}{
		{"the stopped release", nil, 2, true},
		{"another hook", func(p *PreparedRelease) { p.Values["hookVersion"] = "2" }, 2, false},
		{"another ServiceAccount", func(p *PreparedRelease) { p.Values["account"] = "another" }, 2, false},
		{"another permission", func(p *PreparedRelease) { p.Values["permission"] = "list" }, 2, false},
		{"a running workload", func(p *PreparedRelease) { p.Values["replicaCount"] = 1 }, 2, false},
		{"another revision", nil, 1, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			p, cfg, kube, store := maintenanceFixture(t, true)
			maintenancePendingHeldRevision(t, cfg)
			kube.writes, store.writes = nil, 0
			if test.change != nil {
				test.change(p)
			}
			manifest, baseline, err := maintenancePreflight(context.Background(), maintenanceNamespace, maintenanceReleaseName, p, test.revision,
				func(context.Context, string) (*action.Configuration, error) { return cfg, nil })
			if (err == nil) != test.compatible {
				t.Fatalf("preflight error %v, want compatible %t", err, test.compatible)
			}
			if test.compatible && (!strings.Contains(manifest, "name: readonly") || !strings.Contains(manifest, "message: \"desired\"")) {
				t.Fatalf("the preflight did not return the planned manifest: %q", manifest)
			}
			// Helm patches from the deployed revision, which the held one follows.
			if test.compatible && (!strings.Contains(baseline, "name: readonly") || !strings.Contains(baseline, "message: \"original\"")) {
				t.Fatalf("the preflight did not return the baseline of the update: %q", baseline)
			}
			held, err := cfg.Releases.Get(maintenanceReleaseName, 2)
			if err != nil || held.Info.Status != release.StatusPendingUpgrade || store.writes != 0 || len(kube.writes) != 0 || kube.deletes != 0 || kube.hooks != 0 {
				t.Fatal("the preflight wrote to the release or its objects", err)
			}
			if p.maintenance != nil || len(p.manifest) != 0 {
				t.Fatal("the preflight changed the caller's prepared release")
			}
		})
	}
}

func TestHeldRevisionViewReadsThePendingRevisionAsFailed(t *testing.T) {
	_, cfg, _, store := maintenanceFixture(t, false)
	maintenancePendingHeldRevision(t, cfg)
	store.writes = 0
	view := heldRevisionView(cfg, 2).Releases
	statuses := func(status string) []int {
		t.Helper()
		selector := map[string]string{"name": maintenanceReleaseName, "owner": "helm"}
		if status != "" {
			selector["status"] = status
		}
		records, err := view.Driver.Query(selector)
		if err != nil && !errors.Is(err, driver.ErrReleaseNotFound) {
			t.Fatal(err)
		}
		var versions []int
		for _, rel := range records {
			versions = append(versions, rel.Version)
		}
		slices.Sort(versions)
		return versions
	}
	if got := statuses("failed"); !slices.Equal(got, []int{2}) {
		t.Fatalf("failed revisions %v", got)
	}
	if got := statuses("pending-upgrade"); len(got) != 0 {
		t.Fatalf("pending revisions %v", got)
	}
	if got := statuses("deployed"); !slices.Equal(got, []int{1}) {
		t.Fatalf("deployed revisions %v", got)
	}
	last, err := view.Last(maintenanceReleaseName)
	if err != nil || last.Version != 2 || last.Info.Status != release.StatusFailed {
		t.Fatal("the view does not read the held revision as failed", err)
	}
	if view.Update(last) == nil || view.Create(last) == nil {
		t.Fatal("the view of the held revision accepted a write")
	}
	stored, err := cfg.Releases.Get(maintenanceReleaseName, 2)
	if err != nil || stored.Info.Status != release.StatusPendingUpgrade || store.writes != 0 {
		t.Fatal("the view changed the stored revision", err)
	}
}

func TestMaintenanceCustomPreparationReadsTheHeldRevisionAsRepaired(t *testing.T) {
	cfg, kube, _ := sandboxActionConfig()
	cfg.KubeClient = &maintenanceNamespaceKube{sandboxActionKube: kube}
	input := customInput(8080)
	first, err := prepareChart(testChart(t), input, false)
	if err != nil {
		t.Fatal(err)
	}
	if err := first.prepareCustomAction(cfg, maintenanceNamespace, maintenanceReleaseName); err != nil {
		t.Fatal(err)
	}
	if err := first.installOrUpgradeCustom(cfg, maintenanceNamespace, maintenanceReleaseName); err != nil {
		t.Fatal(err)
	}
	maintenancePendingHeldRevision(t, cfg)
	input["replicaCount"] = 0
	next, err := prepareChart(testChart(t), input, false)
	if err != nil {
		t.Fatal(err)
	}
	if err := next.prepareCustomAction(cfg, maintenanceNamespace, maintenanceReleaseName); !errors.Is(err, ErrReleaseOperationPending) {
		t.Fatalf("a Custom preparation accepted a pending revision: %v", err)
	}
	if err := next.prepareCustomAction(heldRevisionView(cfg, 2), maintenanceNamespace, maintenanceReleaseName); err != nil || next.actionRevision != 3 {
		t.Fatalf("the Custom preparation did not plan the revision after the held one: %v, revision %d", err, next.actionRevision)
	}
	next.namespace, next.apiValidated = maintenanceNamespace, true
	kube.writes = nil
	if _, _, err := maintenancePreflight(context.Background(), maintenanceNamespace, maintenanceReleaseName, next, 2,
		func(context.Context, string) (*action.Configuration, error) { return cfg, nil }); err != nil {
		t.Fatal(err)
	}
	held, err := cfg.Releases.Get(maintenanceReleaseName, 2)
	if err != nil || held.Info.Status != release.StatusPendingUpgrade || len(kube.writes) != 0 {
		t.Fatal("the preflight wrote to the release or its objects", err)
	}
}

// Real Helm Build supplies the release namespace when chart metadata omits it.
type maintenanceNamespaceKube struct{ *sandboxActionKube }

func (k *maintenanceNamespaceKube) Build(reader io.Reader, validate bool) (helmkube.ResourceList, error) {
	resources, err := k.sandboxActionKube.Build(reader, validate)
	if err != nil {
		return nil, err
	}
	for _, info := range resources {
		if info.Mapping.Scope.Name() == meta.RESTScopeNameNamespace && info.Namespace == "" {
			info.Namespace = maintenanceNamespace
			info.Object.(*unstructured.Unstructured).SetNamespace(maintenanceNamespace)
		}
	}
	return resources, nil
}

func TestMaintenancePreparationRetainsTrustedNamesAcrossRefresh(t *testing.T) {
	input := sampleInput("hermes", "openai", false)
	input["agentRequest"].(map[string]any)["releaseName"] = maintenanceReleaseName
	prepared, err := PrepareChart(testChart(t), input)
	if err != nil {
		t.Fatal(err)
	}
	prepared.namespace = maintenanceNamespace
	input["replicaCount"] = 0
	refreshed, err := prepared.Rebuild(input)
	if err != nil {
		t.Fatal(err)
	}
	if refreshed.namespace != maintenanceNamespace || refreshed.releaseName != maintenanceReleaseName || !sameJSON(refreshed.Values["replicaCount"], 0) {
		t.Fatal("refresh lost its namespace, trusted release name or suspended target")
	}
}

func TestMaintenanceHistoryRejectsExcessAndMalformedRecords(t *testing.T) {
	for _, scenario := range []string{"count", "size", "nil info", "mismatched identity"} {
		t.Run(scenario, func(t *testing.T) {
			_, cfg, _, _ := maintenanceFixture(t, false)
			if scenario == "count" {
				maintenanceSeedHistory(t, cfg, maintenanceHistoryLimit+1)
			} else {
				last, _ := cfg.Releases.Last(maintenanceReleaseName)
				switch scenario {
				case "size":
					last.Manifest = strings.Repeat("x", maintenanceManifestLimit+1)
				case "nil info":
					last.Info = nil
				case "mismatched identity":
					last.Namespace = "wrong-namespace"
				}
				// Get returns the memory driver's stored pointer, allowing a malformed fixture.
				stored, _ := cfg.Releases.Driver.(*sandboxActionStorage).Driver.Get(storage.HelmStorageType + "." + maintenanceReleaseName + ".v1")
				*stored = *last
			}
			if _, err := readReleaseHistory(context.Background(), cfg, maintenanceNamespace, maintenanceReleaseName, 1); err == nil {
				t.Fatal("incomplete inspection succeeded")
			}
		})
	}
}

func TestMaintenanceAPITransportRejectsCancellationAndDeletion(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	transport := maintenanceTransport{ctx: ctx, guard: allowMaintenance, base: maintenanceTestTransport(func(*http.Request) (*http.Response, error) {
		t.Fatal("canceled or deleting maintenance request reached the API")
		return nil, nil
	})}
	request, _ := http.NewRequest(http.MethodDelete, "https://api.example.invalid/fixture", nil)
	if _, err := transport.RoundTrip(request); err == nil {
		t.Fatal("maintenance deletion was allowed")
	}
	cancel()
	request.Method = http.MethodGet
	if _, err := transport.RoundTrip(request); !errors.Is(err, context.Canceled) {
		t.Fatal("read did not retain cancellation")
	}
}

func TestMaintenanceSecretQueriesAreBoundedAndCorruptionIsNotSkipped(t *testing.T) {
	for _, scenario := range []string{"valid", "paginated", "corrupt"} {
		t.Run(scenario, func(t *testing.T) {
			api := kubefake.NewClientset()
			secrets := api.CoreV1().Secrets(maintenanceNamespace)
			sdk := driver.NewSecrets(secrets)
			var logs bytes.Buffer
			sdk.Log = func(format string, args ...any) { fmt.Fprintf(&logs, format, args...) }
			key := storage.HelmStorageType + "." + maintenanceReleaseName + ".v1"
			if err := sdk.Create(key, &release.Release{Name: maintenanceReleaseName, Namespace: maintenanceNamespace,
				Version: 1, Info: &release.Info{Status: release.StatusFailed}, Manifest: "synthetic-private-manifest"}); err != nil {
				t.Fatal(err)
			}
			if scenario == "corrupt" {
				secret, _ := secrets.Get(context.Background(), key, metav1.GetOptions{})
				secret.Data["release"] = []byte("synthetic-private-manifest-invalid-encoding")
				if _, err := secrets.Update(context.Background(), secret, metav1.UpdateOptions{}); err != nil {
					t.Fatal(err)
				}
			}
			api.PrependReactor("list", "secrets", func(action ktesting.Action) (bool, runtime.Object, error) {
				options := action.(ktesting.ListActionImpl).GetListOptions()
				if options.Limit != maintenanceHistoryLimit+1 || action.GetNamespace() != maintenanceNamespace ||
					options.LabelSelector != "name="+maintenanceReleaseName+",owner=helm" {
					t.Error("unbounded or unscoped Secret query")
				}
				if scenario == "paginated" {
					return true, &corev1.SecretList{ListMeta: metav1.ListMeta{Continue: "more"}}, nil
				}
				return false, nil, nil
			})
			bounded := &boundedReleaseSecrets{Driver: sdk, ctx: context.Background(), secrets: secrets}
			records, err := bounded.Query(map[string]string{"owner": "helm", "name": maintenanceReleaseName})
			if (err != nil) != (scenario != "valid") {
				t.Fatalf("incorrect bounded read result: %v", err)
			}
			if scenario == "valid" && (len(records) != 1 || records[0].Manifest != "synthetic-private-manifest") {
				t.Fatal("internal read lost manifest content")
			}
			if strings.Contains(logs.String(), "synthetic-private-manifest") {
				t.Fatal("Secret or manifest was logged")
			}
		})
	}
}

type maintenanceTestTransport func(*http.Request) (*http.Response, error)

func (f maintenanceTestTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

// The transport stops a write whose guard fails, or that comes after its
// context ended, before it sends it, and marks that error, as it marks a write
// for which it could not connect, so that the restoration counts such a
// revision as not submitted. It reports each write that it sends, and the
// restoration counts the ones without a definite answer, after which a write
// may have been stored.
func TestMaintenanceTransportMarksTheWritesThatItDidNotSend(t *testing.T) {
	answer := func(*http.Request) (*http.Response, error) { return nil, errors.New("unexpected send") }
	sends := 0
	base := maintenanceTestTransport(func(request *http.Request) (*http.Response, error) {
		sends++
		return answer(request)
	})
	mode := &maintenanceMode{}
	post := func(ctx context.Context, guard func(context.Context) error) error {
		request, err := http.NewRequest(http.MethodPost, "https://example.com/api/v1/namespaces/test/secrets", http.NoBody)
		if err != nil {
			t.Fatal(err)
		}
		response, err := maintenanceTransport{ctx: ctx, base: base, guard: guard, sent: mode.observe}.RoundTrip(request)
		if response != nil {
			_ = response.Body.Close()
		}
		return err
	}
	var notSent maintenanceNotSent
	denied := errors.New("synthetic withdrawn grant")
	if err := post(context.Background(), func(context.Context) error { return denied }); !errors.As(err, &notSent) || !errors.Is(err, denied) || sends != 0 {
		t.Fatalf("a write whose guard failed was sent or not marked: %v, %d sends", err, sends)
	}
	ended, cancel := context.WithCancel(context.Background())
	cancel()
	if err := post(ended, allowMaintenance); !errors.As(err, &notSent) || sends != 0 {
		t.Fatalf("a write after its context ended was sent or not marked: %v, %d sends", err, sends)
	}
	answer = func(*http.Request) (*http.Response, error) {
		return nil, &net.OpError{Op: "dial", Net: "tcp", Err: errors.New("synthetic connection refused")}
	}
	if err := post(context.Background(), allowMaintenance); !errors.As(err, &notSent) || mode.ambiguousWrites() != 0 {
		t.Fatalf("a write without a connection was not marked, or counted without a definite answer: %v, %d", err, mode.ambiguousWrites())
	}
	for _, test := range []struct {
		name      string
		answer    func(*http.Request) (*http.Response, error)
		ambiguous int
	}{
		{"a throttled write", func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: http.StatusTooManyRequests, Body: http.NoBody}, nil
		}, 0},
		{"a write refused for an expired token", func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: http.StatusUnauthorized, Body: http.NoBody}, nil
		}, 0},
		{"a write without a reply", func(*http.Request) (*http.Response, error) { return nil, errors.New("synthetic lost reply") }, 1},
		{"a write that timed out in the API server", func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: http.StatusGatewayTimeout, Body: http.NoBody}, nil
		}, 2},
	} {
		answer = test.answer
		_ = post(context.Background(), allowMaintenance)
		if got := mode.ambiguousWrites(); got != test.ambiguous {
			t.Fatalf("%s: %d writes without a definite answer, want %d", test.name, got, test.ambiguous)
		}
	}
}

func TestMaintenanceHTTPGuardRunsBeforeEachAPIWrite(t *testing.T) {
	for _, method := range []string{http.MethodGet, http.MethodPost, http.MethodPut, http.MethodPatch, http.MethodDelete} {
		t.Run(method, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			calls, checks := 0, 0
			denied := errors.New("synthetic stale namespace binding")
			transport := maintenanceTransport{ctx: ctx, guard: func(context.Context) error { checks++; return denied },
				base: maintenanceTestTransport(func(request *http.Request) (*http.Response, error) {
					calls++
					if request.Context() != ctx {
						t.Error("SDK background request lost its deadline")
					}
					return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader("{}"))}, nil
				})}
			request, _ := http.NewRequest(method, "https://api.example.invalid/fixture", nil)
			response, err := transport.RoundTrip(request)
			if method == http.MethodGet {
				if err != nil || calls != 1 || checks != 0 {
					t.Fatal("read unexpectedly required a write grant")
				}
				response.Body.Close()
			} else if !errors.Is(err, denied) || calls != 0 || checks != 1 {
				t.Fatal("request reached API before guard")
			}
		})
	}
}
