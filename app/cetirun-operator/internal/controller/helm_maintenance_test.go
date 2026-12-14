// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/aigateway"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/cetiadmin"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/helm"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/runtimebindings"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	"helm.sh/helm/v3/pkg/chart/loader"
	"helm.sh/helm/v3/pkg/chartutil"
	"helm.sh/helm/v3/pkg/engine"
	"helm.sh/helm/v3/pkg/release"
	"helm.sh/helm/v3/pkg/releaseutil"
	helmtime "helm.sh/helm/v3/pkg/time"
	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/apimachinery/pkg/util/validation/field"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

type maintenanceTestHelm struct {
	suspensionHelmClient
	f             *maintenanceFixture
	current       *release.Release
	prepares      int
	applies       int
	imageResolves int
	beforeApply   func()
	applyErr      error
	lostReply     bool
	readErr       error
	quiescenceErr error
	// quiescent runs when the Operator checks that the prior writer
	// finished, for the last write of a writer that finishes then.
	quiescent     func()
	historyFull   bool
	heldRepairs   int
	preflights    int
	preflightErr  error
	appliedValues map[string]any
	created       []cetiadmin.ManagedResource
	// admit changes an object that the restoration creates, as admission
	// can.
	admit func(*unstructured.Unstructured)
	// settlementReleases counts the claims of a settlement that the Operator
	// gave up.
	settlementReleases int
}

func (h *maintenanceTestHelm) ResolveImageUpgrade(_, _, _, _, image, _ string) (string, error) {
	h.imageResolves++
	return image, nil
}

func (h *maintenanceTestHelm) Prepare(namespace string, values map[string]any, version string) (*helm.PreparedRelease, error) {
	h.prepares++
	// The Custom action preflight of the real client rejects a pending revision.
	if values["agentType"] == "custom" && h.current != nil && h.current.Info != nil && h.current.Info.Status.IsPending() {
		return nil, helm.ErrReleaseOperationPending
	}
	return h.load(values, version)
}

// PrepareHeld reads the held revision as repaired, as the real client does.
func (h *maintenanceTestHelm) PrepareHeld(_ string, values map[string]any, version string, revision int) (*helm.PreparedRelease, error) {
	if h.current == nil || h.current.Version != revision {
		return nil, errors.New("synthetic held revision mismatch")
	}
	return h.load(values, version)
}

// MaintenancePreflight plans the restoration like the real client: it may not
// add or remove release objects or hooks. The held revision is the baseline
// of the update, since this history has no other revision.
func (h *maintenanceTestHelm) MaintenancePreflight(_ context.Context, namespace, name string, prepared *helm.PreparedRelease, revision int) (string, string, error) {
	h.preflights++
	if h.preflightErr != nil {
		return "", "", h.preflightErr
	}
	if h.current == nil || h.current.Version != revision || h.current.Namespace != namespace || h.current.Name != name {
		return "", "", errors.New("synthetic held revision mismatch")
	}
	planned := h.render(prepared, revision+1)
	objects := func(manifest string) []string {
		h.f.t.Helper()
		decoded, err := maintenanceManifest(manifest, namespace)
		if err != nil {
			h.f.t.Fatal(err)
		}
		var keys []string
		for _, object := range decoded {
			keys = append(keys, object.GetAPIVersion()+"/"+object.GetKind()+"/"+object.GetName())
		}
		slices.Sort(keys)
		return keys
	}
	hooks := func(hooks []*release.Hook) []string {
		var keys []string
		for _, hook := range hooks {
			keys = append(keys, hook.Kind+"/"+hook.Name)
		}
		slices.Sort(keys)
		return keys
	}
	if !slices.Equal(objects(h.current.Manifest), objects(planned.Manifest)) || !slices.Equal(hooks(h.current.Hooks), hooks(planned.Hooks)) {
		return "", "", errors.New("synthetic restoration changes the release objects or hooks")
	}
	return planned.Manifest, h.current.Manifest, nil
}

func (h *maintenanceTestHelm) load(values map[string]any, version string) (*helm.PreparedRelease, error) {
	chart, err := loader.Load("../../../cetirun-chart")
	if err != nil {
		return nil, err
	}
	chart.Metadata.Version = version
	return helm.PrepareChart(chart, values)
}

func (h *maintenanceTestHelm) Refresh(prepared *helm.PreparedRelease, values map[string]any) (*helm.PreparedRelease, error) {
	return prepared.Rebuild(values)
}

func (h *maintenanceTestHelm) CurrentRelease(context.Context, string, string) (*release.Release, error) {
	if h.readErr != nil {
		return nil, h.readErr
	}
	return h.current, nil
}

func (h *maintenanceTestHelm) MaintenanceQuiescent(context.Context, string, string) error {
	if h.quiescent != nil {
		h.quiescent()
	}
	return h.quiescenceErr
}

func (h *maintenanceTestHelm) ReleaseMaintenanceSettlement(context.Context, string, string) error {
	h.settlementReleases++
	return nil
}

func (h *maintenanceTestHelm) RepairHeldRevision(_ context.Context, _, _ string, revision int) error {
	h.heldRepairs++
	if h.current == nil || h.current.Version != revision || h.current.Info == nil || !h.current.Info.Status.IsPending() {
		return errors.New("synthetic held revision mismatch")
	}
	h.current.Info.Status = release.StatusFailed
	return nil
}

func (h *maintenanceTestHelm) MaintenanceHistoryRoom(context.Context, string, string) error {
	if h.historyFull {
		return errors.New("synthetic full Helm history")
	}
	return nil
}

func (h *maintenanceTestHelm) render(prepared *helm.PreparedRelease, revision int) *release.Release {
	h.f.t.Helper()
	chart, err := loader.Load("../../../cetirun-chart")
	if err != nil {
		h.f.t.Fatal(err)
	}
	chart.Metadata.Version = prepared.ChartVersion
	caps := chartutil.DefaultCapabilities.Copy()
	caps.APIVersions = append(caps.APIVersions, "networking.istio.io/v1/Sidecar")
	namespace, name := instanceNamespace(h.f.agentName), helmReleaseName(h.f.agentName)
	values, err := chartutil.ToRenderValues(chart, prepared.Values, chartutil.ReleaseOptions{Name: name, Namespace: namespace, Revision: revision, IsUpgrade: revision > 1, IsInstall: revision == 1}, caps)
	if err != nil {
		h.f.t.Fatal(err)
	}
	files, err := engine.Render(chart, values)
	if err != nil {
		h.f.t.Fatal(err)
	}
	for key := range files {
		if strings.HasSuffix(key, "/NOTES.txt") {
			delete(files, key)
		}
	}
	hooks, manifests, err := releaseutil.SortManifests(files, caps.APIVersions, releaseutil.InstallOrder)
	if err != nil {
		h.f.t.Fatal(err)
	}
	var contents []string
	for _, manifest := range manifests {
		contents = append(contents, manifest.Content)
	}
	return &release.Release{Name: name, Namespace: namespace, Version: revision, Chart: chart, Config: prepared.Values,
		Info: &release.Info{Status: release.StatusDeployed}, Manifest: strings.Join(contents, "\n---\n"), Hooks: hooks}
}

func (h *maintenanceTestHelm) InstallOrUpgradeMaintenance(ctx context.Context, namespace, name string, prepared *helm.PreparedRelease, revision int,
	guard func(context.Context) error, bindable func(*unstructured.Unstructured) bool,
) error {
	h.applies++
	if h.beforeApply != nil {
		h.beforeApply()
	}
	if guard == nil || bindable == nil || h.current.Name != name || h.current.Namespace != namespace || h.current.Version != revision {
		return errors.New("unguarded or stale maintenance apply")
	}
	if err := guard(ctx); err != nil {
		return err
	}
	if h.applyErr != nil {
		return h.applyErr
	}
	next := h.render(prepared, revision+1)
	objects, err := maintenanceManifest(next.Manifest, namespace)
	if err != nil {
		return err
	}
	// Like the real client, check each create as admission admits it, with
	// the check of the readback, before anything is written.
	for i := range objects {
		actual := &unstructured.Unstructured{}
		actual.SetGroupVersionKind(objects[i].GroupVersionKind())
		if err := h.f.kube.Get(ctx, client.ObjectKeyFromObject(&objects[i]), actual); apierrors.IsNotFound(err) {
			if admitted := h.admitted(&objects[i], namespace, name); !bindable(admitted) {
				return errors.Join(helm.ErrMaintenanceNotSubmitted, fmt.Errorf("the readback cannot bind the admitted %s %s", admitted.GetKind(), admitted.GetName()))
			}
		} else if err != nil {
			return err
		}
	}
	// Apply the real renderer's stable objects, with API-like UID/RV guards.
	// Hooks remain history only and are never created by this adapter.
	for i := range objects {
		want := &objects[i]
		actual := &unstructured.Unstructured{}
		actual.SetGroupVersionKind(want.GroupVersionKind())
		if err := h.f.kube.Get(ctx, client.ObjectKeyFromObject(want), actual); apierrors.IsNotFound(err) {
			if err := guard(ctx); err != nil {
				return err
			}
			want = h.admitted(want, namespace, name)
			if err := h.f.kube.Create(ctx, want); err != nil {
				return err
			}
			h.created = append(h.created, cetiadmin.ManagedResource{APIVersion: want.GetAPIVersion(), Kind: want.GetKind(), ObjectIdentity: identityOf(want)})
			continue
		} else if err != nil {
			return err
		}
		if err := guard(ctx); err != nil {
			return err
		}
		before := actual.DeepCopy()
		for key, value := range want.Object {
			if key != "metadata" && key != "status" {
				actual.Object[key] = value
			}
		}
		labels, annotations := actual.GetLabels(), actual.GetAnnotations()
		for key, value := range want.GetLabels() {
			labels[key] = value
		}
		for key, value := range want.GetAnnotations() {
			annotations[key] = value
		}
		actual.SetLabels(labels)
		actual.SetAnnotations(annotations)
		if err := h.f.kube.Patch(ctx, actual, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			return err
		}
	}
	h.current, h.appliedValues = next, prepared.Values
	if h.lostReply {
		return errors.New("synthetic lost Helm acknowledgement")
	}
	return nil
}

// admitted returns an object that the restoration creates as admission admits
// it, with the ownership that Helm gives it.
func (h *maintenanceTestHelm) admitted(want *unstructured.Unstructured, namespace, name string) *unstructured.Unstructured {
	object := want.DeepCopy()
	annotations := object.GetAnnotations()
	if annotations == nil {
		annotations = map[string]string{}
	}
	annotations["meta.helm.sh/release-name"], annotations["meta.helm.sh/release-namespace"] = name, namespace
	object.SetAnnotations(annotations)
	labels := object.GetLabels()
	if labels == nil {
		labels = map[string]string{}
	}
	labels["app.kubernetes.io/managed-by"] = "Helm"
	object.SetLabels(labels)
	if h.admit != nil {
		h.admit(object)
	}
	return object
}

func TestHelmMaintenanceRestoresPartialPendingInstall(t *testing.T) {
	for _, missing := range []string{"ConfigMap", "StatefulSet"} {
		t.Run(missing, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.r.Runtime.CetiAdmin = maintenanceRestorationTestAuthority{f.r}
			removed := f.removeRestorationTestObject(missing)
			f.h.current.Info.Status = release.StatusPendingInstall
			f.reach(api.HelmMaintenancePhaseHeld)
			f.h.current.Info.Status = release.StatusFailed // The status-only repair has finished.
			f.updateAgent(func(agent *api.Agent) { agent.Spec.Helm.Maintenance = nil })
			f.reach(api.HelmMaintenancePhaseReapplying)
			if handled, err := f.runMaintenance(); err != nil || !handled {
				t.Fatalf("repaired partial install could not reapply: handled=%v err=%v status=%+v", handled, err, f.agentCurrent().Status.HelmMaintenance)
			}
			if len(f.h.created) != 1 || f.h.created[0].Name != removed.Name || f.h.created[0].UID == "" || f.h.created[0].UID == removed.UID {
				t.Fatal("missing original object was not restored with a new actual UID")
			}
			f.observeStopped()
			f.reach(api.HelmMaintenancePhaseReleased)
			if f.h.applies != 1 || f.h.current.Version != 2 || !f.marked() || !f.agentCurrent().Spec.Suspended {
				t.Fatal("restoration replayed Helm, dropped the namespace hold, or resumed the user")
			}
		})
	}
}

// Admission can give the restored ConfigMap another owner, or make it
// immutable, without changing its data or the labels of Helm. The readback
// could not bind such an object, and the Agent would stay suspended, so the
// dry run of the create applies the check of the readback: the attempt submits
// nothing and is retried, and restores the ConfigMap once admission leaves it
// bindable. The Agent as its owner is bindable.
func TestHelmMaintenanceRestorationChecksTheAdmittedObjectAsItsReadbackBindsIt(t *testing.T) {
	for _, test := range []struct {
		name     string
		admit    func(*unstructured.Unstructured, *api.Agent)
		bindable bool
	}{
		{"another owner", func(object *unstructured.Unstructured, _ *api.Agent) {
			object.SetOwnerReferences([]metav1.OwnerReference{{APIVersion: "example.com/v1", Kind: "Policy", Name: "proxy-policy", UID: "foreign-uid"}})
		}, false},
		{"an immutable ConfigMap", func(object *unstructured.Unstructured, _ *api.Agent) { object.Object["immutable"] = true }, false},
		{"the Agent as owner", func(object *unstructured.Unstructured, agent *api.Agent) {
			object.SetOwnerReferences([]metav1.OwnerReference{*metav1.NewControllerRef(agent, api.GroupVersion.WithKind("Agent"))})
		}, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.r.Runtime.CetiAdmin = maintenanceRestorationTestAuthority{f.r}
			removed := f.removeRestorationTestObject("ConfigMap")
			f.h.current.Info.Status = release.StatusPendingInstall
			f.reach(api.HelmMaintenancePhaseHeld)
			f.h.current.Info.Status = release.StatusFailed // The status-only repair has finished.
			f.updateAgent(func(agent *api.Agent) { agent.Spec.Helm.Maintenance = nil })
			f.reach(api.HelmMaintenancePhaseReapplying)
			agent := f.agentCurrent()
			f.h.admit = func(object *unstructured.Unstructured) { test.admit(object, agent) }
			if !test.bindable {
				if handled, err := f.runMaintenance(); !handled || err == nil || f.h.applies != 1 || f.h.current.Version != 1 || len(f.h.created) != 0 {
					t.Fatalf("a restoration that the readback cannot bind was submitted: handled=%v err=%v created=%v", handled, err, f.h.created)
				}
				_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
				if status := f.agentCurrent().Status.HelmMaintenance; err != nil || record == nil || record.ApplyRevision != 0 ||
					status == nil || status.Phase != api.HelmMaintenancePhaseBlocked || status.Reason != "MaintenanceApplyUnconfirmed" {
					t.Fatalf("the unsubmitted attempt kept its checkpoint or has the status %+v: %v", status, err)
				}
				f.h.admit = nil
				f.reach(api.HelmMaintenancePhaseReapplying)
			}
			if handled, err := f.runMaintenance(); err != nil || !handled {
				t.Fatalf("the restoration that admission leaves bindable did not reapply: handled=%v err=%v status=%+v", handled, err, f.agentCurrent().Status.HelmMaintenance)
			}
			if len(f.h.created) != 1 || f.h.created[0].Name != removed.Name || f.h.created[0].UID == "" || f.h.created[0].UID == removed.UID {
				t.Fatal("the missing ConfigMap was not restored with a new UID")
			}
			f.observeStopped()
			f.reach(api.HelmMaintenancePhaseReleased)
			if f.h.current.Version != 2 || !f.marked() || !f.agentCurrent().Spec.Suspended {
				t.Fatal("the restoration did not release the handoff of the suspended Agent")
			}
		})
	}
}

func (f *maintenanceFixture) removeRestorationTestObject(kind string) cetiadmin.ManagedResource {
	f.t.Helper()
	var removed cetiadmin.ManagedResource
	for _, ref := range f.target.Resources {
		if ref.Kind == kind {
			removed = ref
			break
		}
	}
	if removed.UID == "" {
		f.t.Fatalf("real runtime chart did not contain %s", kind)
	}
	object := &unstructured.Unstructured{}
	object.SetAPIVersion(removed.APIVersion)
	object.SetKind(removed.Kind)
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: removed.Name, Namespace: removed.Namespace}, object); err != nil {
		f.t.Fatal(err)
	}
	if err := f.kube.Delete(f.ctx, object, client.Preconditions{UID: ptr.To(object.GetUID()), ResourceVersion: ptr.To(object.GetResourceVersion())}); err != nil {
		f.t.Fatal(err)
	}
	return removed
}

func TestHelmMaintenanceRestorationRejectsUnrestorableObjects(t *testing.T) {
	for _, kind := range []string{"Service", "ServiceAccount", "NetworkPolicy", "ValidatingAdmissionPolicy", "PersistentVolumeClaim"} {
		t.Run(kind, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.r.Runtime.CetiAdmin = maintenanceRestorationTestAuthority{f.r}
			if kind == "ServiceAccount" {
				// The native fixture uses a controller-created SA rather than a
				// chart-owned one. Model a stored manifest that did declare its SA.
				f.h.current.Manifest += "\n---\napiVersion: v1\nkind: ServiceAccount\nmetadata:\n  name: missing-runtime-account\n  namespace: " + f.target.Namespace.Name + "\n"
			} else {
				if kind == "PersistentVolumeClaim" {
					f.reach(api.HelmMaintenancePhaseHeld)
				}
				f.removeRestorationTestObject(kind)
			}
			f.h.current.Info.Status = release.StatusPendingInstall
			if kind != "PersistentVolumeClaim" {
				// The restoration could not create the missing object, so the
				// handoff stays before Held, where it can still be withdrawn.
				f.requireGrantRefused("MaintenanceManifestUnbound")
				if len(f.h.created) != 0 {
					t.Fatal("unsupported missing object reached a new Helm revision")
				}
				return
			}
			if _, err := f.runMaintenance(); err == nil || f.agentCurrent().Status.HelmMaintenance.Phase != api.HelmMaintenancePhaseBlocked {
				t.Fatalf("missing %s was not explicitly rejected: %v", kind, err)
			}
			if f.h.applies != 0 || len(f.h.created) != 0 || !f.marked() {
				t.Fatal("unsupported missing object reached a new Helm revision or lost its hold")
			}
		})
	}
}

func TestHelmMaintenanceRestorationConflictAndUnknownOutcomes(t *testing.T) {
	for _, change := range []string{"foreign name", "changed manifest", "changed revision", "missing admission", "unknown SDK result", "lost success", "lost UID checkpoint"} {
		t.Run(change, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.r.Runtime.CetiAdmin = maintenanceRestorationTestAuthority{f.r}
			ref := f.removeRestorationTestObject("ConfigMap")
			f.h.current.Info.Status = release.StatusPendingInstall
			f.reach(api.HelmMaintenancePhaseHeld)
			_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
			if err != nil || record.Restoration == nil || record.Restoration.Objects[0].UID != "" || len(record.Restoration.ManifestHash) != 64 {
				t.Fatal("absence inventory lacks an original manifest/revision anchor", err)
			}
			f.h.current.Info.Status = release.StatusFailed
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			f.reach(api.HelmMaintenancePhaseReapplying)
			var foreign *corev1.ConfigMap
			switch change {
			case "foreign name":
				foreign = &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: ref.Name, Namespace: ref.Namespace,
					Labels: map[string]string{"app.kubernetes.io/managed-by": "Helm"}, Annotations: map[string]string{"meta.helm.sh/release-name": f.target.Release, "meta.helm.sh/release-namespace": ref.Namespace}}, Data: map[string]string{"unrelated": "preserve"}}
				f.seed(foreign) // Even copied Helm labels cannot adopt a preexisting object.
			case "changed manifest":
				f.h.current.Manifest += "\n# changed after the handoff\n"
			case "changed revision":
				f.h.current.Version++
			case "missing admission":
				f.r.Runtime.CetiAdmin = f.r // No real webhook was installed in this unit fixture.
			case "unknown SDK result":
				f.h.applyErr = errors.New("synthetic unknown apply")
			case "lost success":
				f.h.lostReply = true
			case "lost UID checkpoint":
				f.before = func(operation string, object client.Object) error {
					if operation == "patch" && object.GetName() == f.r.Runtime.maintenanceKey(f.agentCurrent()).Name {
						cm := object.(*corev1.ConfigMap)
						var proposed helmMaintenanceRecord
						if json.Unmarshal([]byte(cm.Data[maintenanceRecordKey]), &proposed) == nil && proposed.Restoration != nil && proposed.Restoration.Objects[0].UID != "" {
							return errors.New("synthetic UID checkpoint failure")
						}
					}
					return nil
				}
			}
			_, err = f.runMaintenance()
			if err == nil || f.agentCurrent().Status.HelmMaintenance.Phase != api.HelmMaintenancePhaseBlocked {
				t.Fatalf("unconfirmed restoration was not Blocked: %v", err)
			}
			if change == "lost success" || change == "lost UID checkpoint" {
				f.h.lostReply, f.before = false, nil
				f.observeStopped()
				f.reach(api.HelmMaintenancePhaseReleased)
				if f.h.applies != 1 || f.h.current.Version != 2 {
					t.Fatal("readback recovery created another revision")
				}
			} else {
				f.h.applyErr = nil
				for range 3 {
					_, _ = f.runMaintenance()
				}
				allowedAttempts := 0
				if change == "unknown SDK result" {
					allowedAttempts = 1
				}
				if f.h.applies != allowedAttempts || len(f.h.created) != 0 || f.agentCurrent().Status.HelmMaintenance.Phase != api.HelmMaintenancePhaseBlocked {
					t.Fatal("conflict or unknown result caused a restoration retry")
				}
			}
			if foreign != nil {
				current := &corev1.ConfigMap{}
				if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(foreign), current); err != nil || current.UID != foreign.UID || !reflect.DeepEqual(current.Data, foreign.Data) {
					t.Fatal("foreign ConfigMap was overwritten or replaced", err)
				}
			}
			if !f.marked() || !f.agentCurrent().Spec.Suspended {
				t.Fatal("restoration removed the user or namespace suspension")
			}
		})
	}
}

// Unit tests synthesize admission readiness; the restoration API-server test
// separately exercises the production webhook and exact checkpoint-reader RBAC.
type maintenanceRestorationTestAuthority struct{ *CetiAdminReconciler }

func (maintenanceRestorationTestAuthority) MaintenanceRestorationReady(context.Context, *api.Agent) error {
	return nil
}

type maintenanceFixture struct {
	*cetiAdminFixture
	agentName string
	h         *maintenanceTestHelm
	gateway   *fakeAIGateway
	token     string
	target    cetiadmin.TargetIdentity
}

const (
	maintenanceOwnerTenantID = "11111111-1111-4111-8111-111111111111"
	maintenanceOwnerObjectID = "22222222-2222-4222-8222-222222222222"
)

func newMaintenanceFixture(t *testing.T, kind api.AgentType) *maintenanceFixture {
	t.Helper()
	f := &maintenanceFixture{cetiAdminFixture: newCetiAdminFixture(t), agentName: "maintenance-target", gateway: newFakeAIGateway()}
	f.converge()
	agent, namespace := f.targetAgent(kind)
	r := f.r.Runtime
	r.CetiAdmin, r.CetiRunHelmValues = f.r, nil
	r.AIGateway.CopilotProxyImage = ""
	r.aiGatewayClientFactory = func(context.Context) (aiGatewayKeyClient, error) { return f.gateway, nil }
	f.h = &maintenanceTestHelm{f: f}
	r.HelmClient = f.h
	value := "sk-" + strings.Repeat("b", 43)
	f.token = aigateway.Token(value)
	model := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: aiGatewayKeySecretName, Namespace: namespace.Name}, Type: corev1.SecretTypeOpaque,
		Data: map[string][]byte{aiGatewayKeySecretField: []byte(value)}}
	labelAgentSecret(model, agent)
	f.seed(model)
	f.gateway.keys[f.token] = &aigateway.Key{Alias: aiGatewayKeyAlias(agent), Models: []string{aiGatewaySharedAccessGroup},
		TeamID: aiGatewayTeamID(agent.Spec.Team), UserID: maintenanceOwnerTenantID + "/" + maintenanceOwnerObjectID, AllowedRoutes: slices.Clone(aigateway.KeyRoutes)}
	agent.Status = api.AgentStatus{Phase: api.PhaseReady, Namespace: namespace.Name, HelmReleaseName: helmReleaseName(agent.Name),
		AIGateway: &api.AIGatewayStatus{Phase: api.AIGatewayPhaseReady, Routed: true, KeyID: f.token[:aiGatewayKeyIDLength], KeySecretName: aiGatewayKeySecretName,
			AccessGroups: []string{aiGatewaySharedAccessGroup}, Models: []string{testSharedModelOne}, DefaultModel: testSharedModelOne}}
	if err := f.kube.Status().Update(f.ctx, agent); err != nil {
		t.Fatal(err)
	}
	if agent.Spec.GatewayTokenSecretRef != "" {
		// The Operator creates this Secret without an owner reference.
		native, err := r.newGatewayTokenSecret(agent)
		if err != nil {
			t.Fatal(err)
		}
		native.Namespace = namespace.Name
		f.seed(native)
	}
	team := &api.Team{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: agent.Spec.Team}, team); err != nil {
		t.Fatal(err)
	}
	var prepared *helm.PreparedRelease
	var err error
	if kind == api.AgentTypeCustom {
		prepared = f.prepareInitialCustom(agent, namespace, team, model)
	} else {
		prepared, err = r.prepareAgent(agent, team)
		if err != nil {
			t.Fatal(err)
		}
	}
	f.h.current = f.h.render(prepared, 1)
	objects, err := maintenanceManifest(f.h.current.Manifest, namespace.Name)
	if err != nil {
		t.Fatal(err)
	}
	f.target = cetiadmin.TargetIdentity{Agent: identityOf(agent), Namespace: identityOf(namespace), Team: agent.Spec.Team,
		Runtime: string(kind), Release: helmReleaseName(agent.Name), AuthSecret: agent.Spec.GatewayTokenSecretRef}
	for i := range objects {
		object := &objects[i]
		labels, annotations := object.GetLabels(), object.GetAnnotations()
		if labels == nil {
			labels = map[string]string{}
		}
		if annotations == nil {
			annotations = map[string]string{}
		}
		labels["app.kubernetes.io/managed-by"] = "Helm"
		annotations["meta.helm.sh/release-name"], annotations["meta.helm.sh/release-namespace"] = f.target.Release, namespace.Name
		object.SetLabels(labels)
		object.SetAnnotations(annotations)
		f.seed(object)
		f.target.Resources = append(f.target.Resources, cetiadmin.ManagedResource{APIVersion: object.GetAPIVersion(), Kind: object.GetKind(), ObjectIdentity: identityOf(object)})
	}
	workload := &appsv1.StatefulSet{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: instanceServiceName(agent.Name), Namespace: namespace.Name}, workload); err != nil || len(workload.Spec.VolumeClaimTemplates) != 1 {
		t.Fatal("runtime fixture has no HOME claim template", err)
	}
	home := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: "data-" + workload.Name + "-0", Namespace: namespace.Name},
		Spec: *workload.Spec.VolumeClaimTemplates[0].Spec.DeepCopy()}
	if kind == api.AgentTypeCustom {
		home.Annotations = map[string]string{customAgentUID: string(agent.UID)}
	}
	f.seed(home)
	f.target.Resources = append(f.target.Resources, cetiadmin.ManagedResource{APIVersion: "v1", Kind: "PersistentVolumeClaim", ObjectIdentity: identityOf(home)})
	f.updateAgent(func(a *api.Agent) {
		a.Spec.Suspended = true
		a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-request-one", ExpectedRevision: 1}
	})
	return f
}

func TestHelmMaintenanceDynamicTargetDoesNotRequireRegistration(t *testing.T) {
	for _, kind := range []api.AgentType{api.AgentTypeHermes, api.AgentTypeOpenClaw, api.AgentTypeCustom} {
		t.Run(string(kind), func(t *testing.T) {
			f := newMaintenanceFixture(t, kind)
			f.h.readErr = errors.New("target lookup must not read Helm")
			target, err := f.r.MaintenanceTargetForAgent(f.ctx, f.agentCurrent())
			if err != nil {
				t.Fatalf("current Agent requires a global target registration: %v", err)
			}
			if target.Agent != f.target.Agent || target.Namespace != f.target.Namespace || target.Release != f.target.Release || len(target.Resources) != 0 {
				t.Fatalf("new request did not resolve ownership independently of Helm: %+v", target)
			}
			f.h.readErr = nil
			f.reach(api.HelmMaintenancePhaseHeld)
			_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
			if err != nil || record == nil || len(record.Target.Resources) == 0 {
				t.Fatalf("new operation did not persist its resource snapshot: %v", err)
			}
		})
	}
}

func TestHelmMaintenanceExistingSnapshotNeverReadsHelm(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if err != nil {
		t.Fatal(err)
	}
	f.h.readErr = errors.New("recursive Helm release read")
	target, err := f.r.MaintenanceTargetForAgent(f.ctx, f.agentCurrent())
	if err != nil || !reflect.DeepEqual(target, record.Target) {
		t.Fatalf("existing operation did not retain its snapshot without Helm: %v", err)
	}
	if err := f.r.Runtime.maintenanceGuard(f.ctx, f.agentCurrent(), record); err != nil {
		t.Fatalf("apply guard requires a recursive Helm read: %v", err)
	}
	f.updateAgent(func(agent *api.Agent) { agent.Spec.Helm.Maintenance.RequestID = "different-operation" })
	if target, err := f.r.MaintenanceTargetForAgent(f.ctx, f.agentCurrent()); err == nil || len(target.Resources) != 0 {
		t.Fatal("an unfinished operation supplied resources to a different request")
	}
}

func TestHelmMaintenanceGuardRequiresPersistedSnapshot(t *testing.T) {
	for _, change := range []string{"missing", "request", "resource UID"} {
		t.Run(change, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.reach(api.HelmMaintenancePhaseHeld)
			object, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
			if err != nil {
				t.Fatal(err)
			}
			saved := *record
			saved.Target.Resources = slices.Clone(record.Target.Resources)
			if change == "missing" {
				if err := f.kube.Delete(f.ctx, object, client.Preconditions{UID: ptr.To(object.UID), ResourceVersion: ptr.To(object.ResourceVersion)}); err != nil {
					t.Fatal(err)
				}
			} else {
				if change == "request" {
					saved.Request.RequestID = "replacement-operation"
				} else {
					saved.Target.Resources[0].UID = "replacement-resource-uid"
				}
				object.Data[maintenanceRecordKey] = string(mustMaintenanceJSON(t, saved))
				if err := f.kube.Update(f.ctx, object); err != nil {
					t.Fatal(err)
				}
			}
			f.h.readErr = errors.New("guard must not rebuild its snapshot from Helm")
			if err := f.r.Runtime.maintenanceGuard(f.ctx, f.agentCurrent(), record); err == nil {
				t.Fatal("cached operation remained writable after its checkpoint changed")
			}
		})
	}
}

func (f *maintenanceFixture) targetAgent(kind api.AgentType) (*api.Agent, *corev1.Namespace) {
	agent, namespace := f.cetiAdminFixture.target(f.agentName, "ordinary-team", kind, kind != api.AgentTypeCustom)
	// A Portal-created Agent carries its owner's IDs, which name the user of its Gateway key.
	if agent.Annotations == nil {
		agent.Annotations = map[string]string{}
	}
	agent.Annotations[api.AnnotationOwnerTenantID], agent.Annotations[api.AnnotationOwnerObjectID] = maintenanceOwnerTenantID, maintenanceOwnerObjectID
	agent.Spec.Helm.Version = f.r.ChartVersion
	chart, err := loader.Load("../../../cetirun-chart")
	if err != nil {
		f.t.Fatal(err)
	}
	agent.Spec.Agent.Image = ptr.To("registry.example.com/" + string(kind) + "-gateway:" + chart.Metadata.AppVersion)
	agent.Spec.Agent.Port = ptr.To[int32](8642)
	agent.Spec.ModelAccess = &api.ModelAccessSpec{GitHubCopilot: ptr.To(false)}
	agent.Spec.Model = testSharedModelOne
	if kind == api.AgentTypeOpenClaw {
		agent.Spec.Agent.Port = ptr.To[int32](18789)
	}
	if kind == api.AgentTypeCustom {
		agent.Spec.GatewayTokenSecretRef = ""
		agent.Spec.Agent.Username = ptr.To("vibe")
	}
	if err := f.kube.Update(f.ctx, agent); err != nil {
		f.t.Fatal(err)
	}
	return agent, namespace
}

func (f *maintenanceFixture) prepareInitialCustom(agent *api.Agent, namespace *corev1.Namespace, team *api.Team, model *corev1.Secret) *helm.PreparedRelease {
	f.t.Helper()
	r := f.r.Runtime
	r.CetiRunHelmValues = map[string]any{"ttyd": map[string]any{"enabled": false}, "desktop": map[string]any{"enabled": false}}
	namespace.Annotations = map[string]string{customAgentUID: string(agent.UID)}
	if err := f.kube.Update(f.ctx, namespace); err != nil {
		f.t.Fatal(err)
	}
	config := CustomRuntimeConfig{Enabled: true, ApprovedImages: []string{*agent.Spec.Agent.Image}, StorageClass: "default", StorageSize: "10Gi",
		AccessMode: "ReadWriteOnce", FSGroup: 1024, Context: map[string]string{"AGENTS.md": "synthetic operator context", "skills/cetirun-memory/SKILL.md": "synthetic memory instructions"}}
	provider := NewKubernetesCustomBindings(r, config)
	r.CustomBindings = provider
	var bindings runtimebindings.Custom
	var err error
	for range 2 {
		bindings, err = provider.Resolve(f.ctx, agent, team)
		if err == nil {
			break
		}
		agent = f.agentCurrent()
	}
	if err != nil {
		f.t.Fatal(err)
	}
	service := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: "gateway", Namespace: f.r.Source.Namespace}, Spec: corev1.ServiceSpec{
		Type: corev1.ServiceTypeClusterIP, ClusterIP: "192.0.2.23", Ports: []corev1.ServicePort{{Port: 4000, Protocol: corev1.ProtocolTCP}},
		Selector: map[string]string{"app.kubernetes.io/name": "cetirun-ai-gateway", "app.kubernetes.io/component": "gateway"}}}
	f.seed(service)
	bindings.Model = runtimebindings.ModelAccess{ObjectReference: objectReference(model), BaseURL: r.AIGateway.URL + "/v1", Key: aiGatewayKeySecretField}
	bindings.Network.Gateway = runtimebindings.Peer{Namespace: service.Namespace, PodLabels: service.Spec.Selector}
	bindings.Network.GatewayPort = 4000
	bindings.Network.Revision += ":gateway:" + string(service.UID)
	values, err := r.customOverrides(agent, team)
	if err != nil {
		f.t.Fatal(err)
	}
	values["agentType"], values["agentRequest"] = "custom", runtimeRequest(agent, "")
	values["agentRequest"].(map[string]any)["releaseName"] = helmReleaseName(agent.Name)
	values["customBindings"], values["memoryOptions"] = bindings, r.memoryOptions()
	values["fullnameOverride"], values["replicaCount"] = instanceServiceName(agent.Name), 1
	values["desktop"] = deepMerge(values["desktop"], map[string]any{"novncPathPrefix": agent.Name + "/desktop/", "image": map[string]any{"repository": r.ChartRegistry + "/cetirun-desktop"}})
	values["ttyd"] = deepMerge(values["ttyd"], map[string]any{"image": map[string]any{"repository": r.ChartRegistry + "/cetirun-terminal"}})
	prepared, err := f.h.Prepare(namespace.Name, values, agent.Spec.Helm.Version)
	if err != nil {
		f.t.Fatal(err)
	}
	return prepared
}

func TestHelmMaintenanceCustomLifecycle(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeCustom)
	f.reach(api.HelmMaintenancePhaseHeld)
	before, err := f.r.Runtime.readCustomOwnership(f.ctx, f.agentCurrent())
	if err != nil {
		t.Fatal(err)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	if f.h.applies != 1 || f.h.installCalled || !f.marked() {
		t.Fatal("Custom maintenance did not use the stopped no-hooks apply")
	}
	namespace := &corev1.Namespace{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: f.target.Namespace.Name}, namespace); err != nil {
		t.Fatal(err)
	}
	if len(namespace.OwnerReferences) != 0 {
		t.Fatal("Custom maintenance adopted namespace ownership")
	}
	after, err := f.r.Runtime.readCustomOwnership(f.ctx, f.agentCurrent())
	if err != nil || !reflect.DeepEqual(before, after) {
		t.Fatal("Custom HOME ownership changed", err)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
	if handled, err := f.runMaintenance(); err != nil || handled || f.marked() {
		t.Fatal("Custom separate resume failed", handled, err)
	}
}

func (f *maintenanceFixture) agentCurrent() *api.Agent {
	f.t.Helper()
	agent := &api.Agent{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: f.agentName}, agent); err != nil {
		f.t.Fatal(err)
	}
	return agent
}

func (f *maintenanceFixture) updateAgent(mutate func(*api.Agent)) {
	f.t.Helper()
	agent := f.agentCurrent()
	mutate(agent)
	agent.Generation++
	if err := f.kube.Update(f.ctx, agent); err != nil {
		f.t.Fatal(err)
	}
}

func (f *maintenanceFixture) runMaintenance() (bool, error) {
	f.t.Helper()
	_, handled, err := f.r.Runtime.reconcileHelmMaintenance(f.ctx, f.agentCurrent())
	return handled, err
}

func (f *maintenanceFixture) observeStopped() {
	f.t.Helper()
	sets := &appsv1.StatefulSetList{}
	deployments := &appsv1.DeploymentList{}
	if err := f.kube.List(f.ctx, sets, client.InNamespace(f.target.Namespace.Name)); err != nil {
		f.t.Fatal(err)
	}
	if err := f.kube.List(f.ctx, deployments, client.InNamespace(f.target.Namespace.Name)); err != nil {
		f.t.Fatal(err)
	}
	for i := range sets.Items {
		set := &sets.Items[i]
		set.Status = appsv1.StatefulSetStatus{ObservedGeneration: set.Generation}
		if err := f.kube.Status().Update(f.ctx, set); err != nil {
			f.t.Fatal(err)
		}
	}
	for i := range deployments.Items {
		deployment := &deployments.Items[i]
		deployment.Status = appsv1.DeploymentStatus{ObservedGeneration: deployment.Generation}
		if err := f.kube.Status().Update(f.ctx, deployment); err != nil {
			f.t.Fatal(err)
		}
	}
}

func (f *maintenanceFixture) reach(phase api.HelmMaintenancePhase) {
	f.t.Helper()
	for range 6 {
		if handled, err := f.runMaintenance(); err != nil || !handled {
			f.t.Fatalf("maintenance: handled=%v error=%v status=%+v", handled, err, f.agentCurrent().Status.HelmMaintenance)
		}
		if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Phase == phase {
			return
		}
		f.observeStopped()
	}
	f.t.Fatalf("did not reach %s: %+v", phase, f.agentCurrent().Status.HelmMaintenance)
}

func (f *maintenanceFixture) marked() bool {
	f.t.Helper()
	namespace := &corev1.Namespace{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: f.target.Namespace.Name}, namespace); err != nil {
		f.t.Fatal(err)
	}
	return namespace.Annotations[cetiadmin.MaintenanceAgentUID] == string(f.target.Agent.UID) && namespace.Annotations[cetiadmin.MaintenanceRequestID] != ""
}

func TestHelmMaintenanceFencesDefaultImageUpgrade(t *testing.T) {
	for _, kind := range []api.AgentType{api.AgentTypeHermes, api.AgentTypeOpenClaw} {
		for _, phase := range []api.HelmMaintenancePhase{api.HelmMaintenancePhaseHeld, api.HelmMaintenancePhaseReapplying} {
			t.Run(string(kind)+"/"+string(phase), func(t *testing.T) {
				f := newMaintenanceFixture(t, kind)
				f.reach(api.HelmMaintenancePhaseHeld)
				if phase == api.HelmMaintenancePhaseReapplying {
					f.updateAgent(func(agent *api.Agent) { agent.Spec.Helm.Maintenance = nil })
					f.reach(phase)
				}
				before := f.agentCurrent()
				if _, err := f.r.Runtime.Reconcile(f.ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(before)}); err != nil {
					t.Fatal(err)
				}
				after := f.agentCurrent()
				if f.h.imageResolves != 0 || f.h.installCalled || before.UID != after.UID || !reflect.DeepEqual(before.Spec, after.Spec) {
					t.Fatalf("maintenance entered normal image/release reconciliation: resolves=%d installed=%t before=%+v after=%+v",
						f.h.imageResolves, f.h.installCalled, before.Spec, after.Spec)
				}
			})
		}
	}
}

func TestHelmMaintenanceNativeLifecycle(t *testing.T) {
	for _, kind := range []api.AgentType{api.AgentTypeHermes, api.AgentTypeOpenClaw} {
		t.Run(string(kind), func(t *testing.T) {
			f := newMaintenanceFixture(t, kind)
			f.reach(api.HelmMaintenancePhaseHeld)
			if !cetiadmin.MaintenanceHeld(f.agentCurrent()) || !f.marked() || f.h.installCalled || f.h.applies != 0 {
				t.Fatal("Held did not fence the current request without normal Helm writes")
			}
			prepared := f.h.prepares
			for range 3 {
				if handled, err := f.runMaintenance(); err != nil || !handled {
					t.Fatal(handled, err)
				}
			}
			if f.h.prepares != prepared || f.h.applies != 0 {
				t.Fatal("Held entered a configuration or Helm write path")
			}
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			f.reach(api.HelmMaintenancePhaseReleased)
			if f.h.applies != 1 || !f.marked() || !f.agentCurrent().Spec.Suspended || f.h.installCalled {
				t.Fatal("release did not retain suspension/fence or used ordinary Helm")
			}
			gateway := f.h.appliedValues["aiGateway"].(map[string]any)
			if gateway["keySecretName"] != aiGatewayKeySecretName || strings.Contains(fmt.Sprint(gateway), "cetirun-preflight") {
				t.Fatal("applied an inert Gateway preflight")
			}
			for range 2 {
				f.reach(api.HelmMaintenancePhaseReleased)
			}
			if f.h.applies != 1 {
				t.Fatal("Released loop resubmitted Helm")
			}
			f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
			resumed := f.agentCurrent()
			if _, handled, err := f.r.Runtime.reconcileHelmMaintenance(f.ctx, resumed); err != nil || handled || f.marked() {
				t.Fatalf("separate resume failed: handled=%v error=%v status=%+v", handled, err, f.agentCurrent().Status.HelmMaintenance)
			}
			if !reflect.DeepEqual(resumed, f.agentCurrent()) {
				t.Fatal("ordinary reconciliation retained the pre-completion Agent snapshot")
			}
			if resumed.Status.HelmMaintenance != nil || slices.ContainsFunc(resumed.Status.Conditions, func(c metav1.Condition) bool {
				return c.Type == api.ConditionHelmMaintenanceReady
			}) {
				t.Fatal("completed maintenance left a stale resume gate")
			}
			if f.h.applies != 1 || !f.gateway.keys[f.token].Blocked {
				t.Fatal("maintenance took over runtime start or unblocked a key")
			}
			if handled, err := f.runMaintenance(); err != nil || handled {
				t.Fatal("resumed handoff continued to own lifecycle", handled, err)
			}
			for _, suspended := range []bool{true, false} {
				f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = suspended })
				if handled, err := f.runMaintenance(); err != nil || handled || f.marked() {
					t.Fatal("completed handoff blocked a later ordinary suspend/resume", handled, err)
				}
			}
		})
	}
}

func TestHelmMaintenancePodTerminationEvidence(t *testing.T) {
	terminated := func(name string) corev1.ContainerStatus {
		return corev1.ContainerStatus{Name: name, State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 0, FinishedAt: metav1.Now()}}}
	}
	base := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "writer", UID: types.UID("71c63201-63d7-4e4f-b9f2-91679eb91010")},
		Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "agent"}}, InitContainers: []corev1.Container{{Name: "init"}},
			EphemeralContainers: []corev1.EphemeralContainer{{EphemeralContainerCommon: corev1.EphemeralContainerCommon{Name: "debug"}}}},
		Status: corev1.PodStatus{Phase: corev1.PodSucceeded, ContainerStatuses: []corev1.ContainerStatus{terminated("agent")},
			InitContainerStatuses: []corev1.ContainerStatus{terminated("init")}, EphemeralContainerStatuses: []corev1.ContainerStatus{terminated("debug")}}}
	if !maintenancePodStopped(base) {
		t.Fatal("complete terminated observation was rejected")
	}
	for name, change := range map[string]func(*corev1.Pod){
		"NodeLost":                 func(p *corev1.Pod) { p.Status.Reason = "NodeLost" },
		"missing normal":           func(p *corev1.Pod) { p.Status.ContainerStatuses = nil },
		"missing init":             func(p *corev1.Pod) { p.Status.InitContainerStatuses = nil },
		"missing ephemeral":        func(p *corev1.Pod) { p.Status.EphemeralContainerStatuses = nil },
		"unknown container":        func(p *corev1.Pod) { p.Status.ContainerStatuses[0].Name = "someone-else" },
		"unknown termination":      func(p *corev1.Pod) { p.Status.ContainerStatuses[0].State.Terminated.Reason = "ContainerStatusUnknown" },
		"missing termination time": func(p *corev1.Pod) { p.Status.ContainerStatuses[0].State.Terminated.FinishedAt = metav1.Time{} },
		"still running": func(p *corev1.Pod) {
			p.Status.ContainerStatuses[0].State = corev1.ContainerState{Running: &corev1.ContainerStateRunning{}}
		},
		"deleting": func(p *corev1.Pod) { now := metav1.Now(); p.DeletionTimestamp = &now },
		"pending":  func(p *corev1.Pod) { p.Status.Phase = corev1.PodPending },
	} {
		t.Run(name, func(t *testing.T) {
			pod := base.DeepCopy()
			change(pod)
			if maintenancePodStopped(pod) {
				t.Fatal("unconfirmed writer accepted")
			}
		})
	}
}

func TestHelmMaintenanceWaitsForObservedCompute(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "old-home-writer", Namespace: f.target.Namespace.Name},
		Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "agent"}}}, Status: corev1.PodStatus{Phase: corev1.PodFailed, Reason: "NodeLost"}}
	f.seed(pod)
	for range 3 {
		_, _ = f.runMaintenance()
		f.observeStopped()
		if status := f.agentCurrent().Status.HelmMaintenance; status.Phase != api.HelmMaintenancePhaseBlocked || cetiadmin.MaintenanceHeld(f.agentCurrent()) || !f.marked() {
			t.Fatal("unknown writer acquired Held", status)
		}
	}
	pod.Status.Reason = ""
	if err := f.kube.Status().Update(f.ctx, pod); err != nil {
		t.Fatal(err)
	}
	_, _ = f.runMaintenance()
	if cetiadmin.MaintenanceHeld(f.agentCurrent()) {
		t.Fatal("Pod phase alone proved writer shutdown")
	}
	pod.Status.ContainerStatuses = []corev1.ContainerStatus{{Name: "agent", State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 1, FinishedAt: metav1.Now()}}}}
	if err := f.kube.Status().Update(f.ctx, pod); err != nil {
		t.Fatal(err)
	}
	f.reach(api.HelmMaintenancePhaseHeld)
}

func TestHelmMaintenanceHookObservations(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	var hook *release.Hook
	for _, candidate := range f.h.current.Hooks {
		if candidate.Kind == "Job" {
			hook = candidate
		}
	}
	if hook == nil {
		t.Fatal("real chart no longer supplies the hook under test")
	}
	hook.LastRun = release.HookExecution{StartedAt: helmtime.Now(), Phase: release.HookPhaseRunning}
	objects, err := maintenanceManifest(hook.Manifest, f.target.Namespace.Name)
	if err != nil || len(objects) != 1 {
		t.Fatal(err)
	}
	job := &batchv1.Job{}
	if err := json.Unmarshal(mustMaintenanceJSON(t, objects[0].Object), job); err != nil {
		t.Fatal(err)
	}
	job.Status.Active = 1
	f.seed(job)
	_, _ = f.runMaintenance()
	f.observeStopped()
	_, _ = f.runMaintenance()
	if cetiadmin.MaintenanceHeld(f.agentCurrent()) || f.h.applies != 0 || !f.marked() {
		t.Fatal("running old hook did not block the handoff")
	}
	hook.LastRun.CompletedAt, hook.LastRun.Phase = helmtime.Now(), release.HookPhaseSucceeded
	_, _ = f.runMaintenance()
	if cetiadmin.MaintenanceHeld(f.agentCurrent()) {
		t.Fatal("Helm's success flag overrode a live Job")
	}
	job.Status.Active = 0
	job.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobComplete, Status: corev1.ConditionTrue}}
	if err := f.kube.Status().Update(f.ctx, job); err != nil {
		t.Fatal(err)
	}
	f.reach(api.HelmMaintenancePhaseHeld)
	_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if err != nil || record == nil || len(f.target.Resources) != len(record.Target.Resources) {
		t.Fatal("transient hook identity changed the operation snapshot", err)
	}
}

func mustMaintenanceJSON(t *testing.T, value any) []byte {
	t.Helper()
	raw, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func TestHelmMaintenanceUnknownOperationNeverTimesOutToHeld(t *testing.T) {
	for _, phase := range []release.Status{release.StatusPendingInstall, release.StatusPendingUpgrade, release.StatusPendingRollback, release.StatusUnknown, release.StatusUninstalling} {
		t.Run(string(phase), func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeOpenClaw)
			f.h.current.Info.Status = phase
			if phase.IsPending() {
				f.h.quiescenceErr = errors.New("pending operation has no completion proof")
			}
			for range 3 {
				_, _ = f.runMaintenance()
				f.observeStopped()
			}
			if status := f.agentCurrent().Status.HelmMaintenance; status.Phase != api.HelmMaintenancePhaseBlocked || !f.marked() || f.h.applies != 0 {
				t.Fatal("unknown operation was treated as finished", status)
			}
		})
	}
}

func TestHelmMaintenanceKnownPendingRepairHandoff(t *testing.T) {
	for _, phase := range []release.Status{release.StatusPendingInstall, release.StatusPendingUpgrade, release.StatusPendingRollback} {
		t.Run(string(phase), func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.h.current.Info.Status = phase
			f.reach(api.HelmMaintenancePhaseHeld)
			if f.h.applies != 0 || f.h.current.Info.Status != phase || !f.marked() {
				t.Fatal("pending repair handoff modified history or invoked Helm")
			}
		})
	}
}

func TestHelmMaintenanceRestoresAReleaseAfterAPendingRepair(t *testing.T) {
	for _, phase := range []release.Status{release.StatusPendingUpgrade, release.StatusPendingRollback} {
		t.Run(string(phase), func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.h.current.Info.Status = phase
			f.reach(api.HelmMaintenancePhaseHeld)
			// The repair helper of CetiAdmin marks the pending revision failed in Held.
			f.h.current.Info.Status = release.StatusFailed
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			f.reach(api.HelmMaintenancePhaseReleased)
			if f.h.applies != 1 || f.h.current.Info.Status != release.StatusDeployed {
				t.Fatalf("the Operator did not restore the release after the repair: applies %d, status %s", f.h.applies, f.h.current.Info.Status)
			}
		})
	}
}

func TestHelmMaintenanceRestoresAHeldRevisionThatWasNotRepaired(t *testing.T) {
	for _, kind := range []api.AgentType{api.AgentTypeHermes, api.AgentTypeCustom} {
		for _, phase := range []release.Status{release.StatusPendingUpgrade, release.StatusPendingRollback} {
			t.Run(string(kind)+"/"+string(phase), func(t *testing.T) {
				f := newMaintenanceFixture(t, kind)
				f.h.current.Info.Status = phase
				f.reach(api.HelmMaintenancePhaseHeld)
				// The request is cleared before CetiAdmin marked the held revision failed.
				f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
				f.reach(api.HelmMaintenancePhaseReleased)
				if f.h.heldRepairs != 1 || f.h.applies != 1 || f.h.current.Info.Status != release.StatusDeployed {
					t.Fatalf("the Operator did not repair and restore the held revision: repairs %d, applies %d, status %s",
						f.h.heldRepairs, f.h.applies, f.h.current.Info.Status)
				}
			})
		}
	}
}

// Once a handoff reaches Held, its request can no longer be withdrawn. The
// Operator therefore checks before Held that its restoration can apply the
// stopped release.
func TestHelmMaintenancePlansItsRestorationBeforeHeld(t *testing.T) {
	for _, kind := range []api.AgentType{api.AgentTypeHermes, api.AgentTypeCustom} {
		t.Run(string(kind)+"/pending upgrade", func(t *testing.T) {
			f := newMaintenanceFixture(t, kind)
			f.h.current.Info.Status = release.StatusPendingUpgrade
			f.reach(api.HelmMaintenancePhaseHeld)
			if f.h.preflights == 0 {
				t.Fatal("Held was granted without a plan of the restoration")
			}
		})
	}
	t.Run("incompatible plan", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		// For example, a platform setting removed the Copilot proxy from the
		// stopped release while both stored revisions still contain it.
		f.h.preflightErr = errors.New("synthetic restoration removes the Copilot proxy")
		f.requireGrantRefused("MaintenanceRestorationIncompatible")
		f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
		for range 4 {
			_, _ = f.runMaintenance()
			f.observeStopped()
		}
		if status := f.agentCurrent().Status.HelmMaintenance; status != nil || f.marked() || f.h.applies != 0 || f.h.heldRepairs != 0 {
			t.Fatalf("the refused request was not withdrawn: %+v", status)
		}
	})
	t.Run("live change of an object that the restoration does not write", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		policies := &networkingv1.NetworkPolicyList{}
		if err := f.kube.List(f.ctx, policies, client.InNamespace(f.target.Namespace.Name)); err != nil {
			t.Fatal(err)
		}
		changed := false
		for i := range policies.Items {
			for j := range policies.Items[i].Spec.Ingress {
				for k := range policies.Items[i].Spec.Ingress[j].Ports {
					if port := policies.Items[i].Spec.Ingress[j].Ports[k].Port; port != nil && !changed {
						policies.Items[i].Spec.Ingress[j].Ports[k].Port = ptr.To(intstr.FromInt32(port.IntVal + 1))
						if err := f.kube.Update(f.ctx, &policies.Items[i]); err != nil {
							t.Fatal(err)
						}
						changed = true
					}
				}
			}
		}
		if !changed {
			t.Fatal("the runtime fixture has no NetworkPolicy with an ingress port")
		}
		f.requireGrantRefused("MaintenanceRestorationIncompatible")
	})
	// The restoration writes ConfigMaps with the update of Helm, a three-way
	// strategic merge patch from the baseline, the held revision here, that
	// keeps a key that only the live ConfigMap has.
	boundConfigMap := func(f *maintenanceFixture) *corev1.ConfigMap {
		f.t.Helper()
		config := &corev1.ConfigMap{}
		for _, ref := range f.target.Resources {
			if ref.APIVersion == "v1" && ref.Kind == "ConfigMap" {
				if err := f.kube.Get(f.ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, config); err != nil {
					f.t.Fatal(err)
				}
				break
			}
		}
		if config.Name == "" || len(config.Data) == 0 {
			f.t.Fatal("the runtime fixture has no bound ConfigMap with data")
		}
		return config
	}
	t.Run("a live key of an immutable ConfigMap, which the update keeps", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		config := boundConfigMap(f)
		config.Immutable = ptr.To(true)
		config.Data["synthetic-drift"] = "a key that the release does not have"
		if err := f.kube.Update(f.ctx, config); err != nil {
			t.Fatal(err)
		}
		f.reach(api.HelmMaintenancePhaseHeld)
	})
	// Kubernetes refuses these writes.
	t.Run("changed live data of an immutable ConfigMap", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		config := boundConfigMap(f)
		config.Immutable = ptr.To(true)
		for key := range config.Data {
			config.Data[key] += "-drift"
		}
		if err := f.kube.Update(f.ctx, config); err != nil {
			t.Fatal(err)
		}
		f.requireGrantRefused("MaintenanceRestorationIncompatible")
	})
	t.Run("a key of an immutable ConfigMap that the restoration drops", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		config := boundConfigMap(f)
		objects, err := maintenanceManifest(f.h.current.Manifest, f.target.Namespace.Name)
		if err != nil {
			t.Fatal(err)
		}
		var documents []string
		for i := range objects {
			if objects[i].GetKind() == "ConfigMap" && objects[i].GetName() == config.Name {
				if err := unstructured.SetNestedField(objects[i].Object, "from-the-held-revision", "data", "retired"); err != nil {
					t.Fatal(err)
				}
			}
			document, err := json.Marshal(objects[i].Object)
			if err != nil {
				t.Fatal(err)
			}
			documents = append(documents, string(document))
		}
		f.h.current.Manifest = strings.Join(documents, "\n---\n")
		config.Immutable = ptr.To(true)
		config.Data["retired"] = "from-the-held-revision"
		if err := f.kube.Update(f.ctx, config); err != nil {
			t.Fatal(err)
		}
		f.requireGrantRefused("MaintenanceRestorationIncompatible")
	})
	t.Run("a live binary key that the restoration writes as text", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		config := boundConfigMap(f)
		for key, value := range config.Data {
			delete(config.Data, key)
			config.BinaryData = map[string][]byte{key: []byte(value)}
			break
		}
		if err := f.kube.Update(f.ctx, config); err != nil {
			t.Fatal(err)
		}
		f.requireGrantRefused("MaintenanceRestorationIncompatible")
	})
	// The restoration sends the update of Helm of each object that it writes
	// as a dry run first. This test double of the API server refuses what
	// Kubernetes refuses in the objects that the update leaves here: one name
	// for two ports of a Service, and two handlers of a probe.
	validation := func(f *maintenanceFixture) func(client.Object) error {
		return func(object client.Object) error {
			admitted, ok := object.(*unstructured.Unstructured)
			if !ok {
				return nil
			}
			merged, err := admitted.MarshalJSON()
			if err != nil {
				return err
			}
			var problems field.ErrorList
			switch admitted.GetKind() {
			case "Service":
				service := &corev1.Service{}
				if err := json.Unmarshal(merged, service); err != nil {
					return err
				}
				names := map[string]bool{}
				for _, port := range service.Spec.Ports {
					if names[port.Name] {
						problems = append(problems, field.Duplicate(field.NewPath("spec", "ports").Child("name"), port.Name))
					}
					names[port.Name] = true
				}
			case "StatefulSet":
				set := &appsv1.StatefulSet{}
				if err := json.Unmarshal(merged, set); err != nil {
					return err
				}
				for _, container := range set.Spec.Template.Spec.Containers {
					for _, probe := range []*corev1.Probe{container.LivenessProbe, container.ReadinessProbe, container.StartupProbe} {
						if probe == nil {
							continue
						}
						if handlers := slices.DeleteFunc([]bool{probe.Exec != nil, probe.HTTPGet != nil, probe.TCPSocket != nil, probe.GRPC != nil},
							func(set bool) bool { return !set }); len(handlers) > 1 {
							problems = append(problems, field.Forbidden(field.NewPath("spec", "template", "spec", "containers"), "may not specify more than 1 handler type"))
						}
					}
				}
			}
			if len(problems) > 0 {
				return apierrors.NewInvalid(admitted.GroupVersionKind().GroupKind(), admitted.GetName(), problems)
			}
			return nil
		}
	}
	boundObject := func(f *maintenanceFixture, kind string) *unstructured.Unstructured {
		f.t.Helper()
		for _, ref := range f.target.Resources {
			if ref.Kind == kind {
				object := &unstructured.Unstructured{}
				object.SetAPIVersion(ref.APIVersion)
				object.SetKind(ref.Kind)
				if err := f.kube.Get(f.ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, object); err != nil {
					f.t.Fatal(err)
				}
				return object
			}
		}
		f.t.Fatalf("the runtime fixture has no bound %s", kind)
		return nil
	}
	// A live port of the Service with the name of a planned port, and another
	// number: the update merges ports by number and keeps the live one.
	portDrift := func(f *maintenanceFixture) {
		f.t.Helper()
		service := boundObject(f, "Service")
		ports, _, _ := unstructured.NestedSlice(service.Object, "spec", "ports")
		if len(ports) == 0 {
			f.t.Fatal("the runtime fixture has a Service without ports")
		}
		port := ports[0].(map[string]any)
		port["port"] = port["port"].(int64) + 1
		if err := unstructured.SetNestedSlice(service.Object, ports, "spec", "ports"); err != nil {
			f.t.Fatal(err)
		}
		if err := f.kube.Update(f.ctx, service); err != nil {
			f.t.Fatal(err)
		}
	}
	// swapProbe gives the first probe of the containers of a workload another
	// handler, the same one for the same probe.
	swapProbe := func(t *testing.T, workload map[string]any) {
		t.Helper()
		containers, _, _ := unstructured.NestedSlice(workload, "spec", "template", "spec", "containers")
		for i := range containers {
			container := containers[i].(map[string]any)
			for _, name := range []string{"livenessProbe", "readinessProbe", "startupProbe"} {
				probe, ok := container[name].(map[string]any)
				if !ok {
					continue
				}
				swapped := map[string]any{"exec": map[string]any{"command": []any{"true"}}}
				if probe["exec"] != nil {
					swapped = map[string]any{"tcpSocket": map[string]any{"port": int64(8080)}}
				}
				for _, handler := range []string{"exec", "httpGet", "tcpSocket", "grpc"} {
					delete(probe, handler)
				}
				maps.Copy(probe, swapped)
				if err := unstructured.SetNestedSlice(workload, containers, "spec", "template", "spec", "containers"); err != nil {
					t.Fatal(err)
				}
				return
			}
		}
		t.Fatal("the runtime fixture has no probe")
	}
	t.Run("a live port of a Service with the name of a planned port", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		f.dryRun = validation(f)
		portDrift(f)
		f.requireGrantRefused("MaintenanceRestorationIncompatible")
	})
	t.Run("a live handler of a probe beside the planned one", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		f.dryRun = validation(f)
		set := boundObject(f, "StatefulSet")
		swapProbe(t, set.Object)
		if err := f.kube.Update(f.ctx, set); err != nil {
			t.Fatal(err)
		}
		f.requireGrantRefused("MaintenanceRestorationIncompatible")
	})
	// The held revision, the baseline of the update, has the live handler, so
	// the update deletes it.
	t.Run("a handler of a probe that the held revision changed", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		f.dryRun = validation(f)
		set := boundObject(f, "StatefulSet")
		swapProbe(t, set.Object)
		if err := f.kube.Update(f.ctx, set); err != nil {
			t.Fatal(err)
		}
		objects, err := maintenanceManifest(f.h.current.Manifest, f.target.Namespace.Name)
		if err != nil {
			t.Fatal(err)
		}
		var documents []string
		for i := range objects {
			if objects[i].GetKind() == "StatefulSet" && objects[i].GetName() == set.GetName() {
				swapProbe(t, objects[i].Object)
			}
			document, err := json.Marshal(objects[i].Object)
			if err != nil {
				t.Fatal(err)
			}
			documents = append(documents, string(document))
		}
		f.h.current.Manifest = strings.Join(documents, "\n---\n")
		f.reach(api.HelmMaintenancePhaseHeld)
	})
	// Admission that cannot run a dry run leaves a write of the restoration
	// unvalidated, here a merge that leaves two ports of a Service with one
	// name: the request stays before Held, where it can be withdrawn.
	t.Run("admission that cannot run a dry run", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		dryRuns := 0
		f.dryRun = func(client.Object) error {
			dryRuns++
			return apierrors.NewBadRequest(`admission webhook "policy.example.com" does not support dry run`)
		}
		portDrift(f)
		f.requireGrantRefused("MaintenanceRestorationUnvalidated")
		if dryRuns == 0 {
			t.Fatal("the restoration sent no dry run")
		}
		f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
		for range 6 {
			_, _ = f.runMaintenance()
			f.observeStopped()
			if f.agentCurrent().Status.HelmMaintenance == nil {
				break
			}
		}
		if status := f.agentCurrent().Status.HelmMaintenance; status != nil || f.marked() {
			t.Fatalf("the unvalidated request was not withdrawn: %+v", status)
		}
	})
	// The live pull policy of the runtime differs, so the restoration sets the
	// planned one. Admission can change that write again, here a policy that
	// sets the pull policy of every image: the readback of the restoration
	// would then wait for the planned policy.
	pullPolicy := func(t *testing.T, workload map[string]any, policy string) {
		t.Helper()
		containers, _, _ := unstructured.NestedSlice(workload, "spec", "template", "spec", "containers")
		if len(containers) == 0 {
			t.Fatal("the runtime fixture has no container")
		}
		for i := range containers {
			containers[i].(map[string]any)["imagePullPolicy"] = policy
		}
		if err := unstructured.SetNestedSlice(workload, containers, "spec", "template", "spec", "containers"); err != nil {
			t.Fatal(err)
		}
	}
	for _, test := range []struct {
		name    string
		changes bool
	}{
		{"a write that admission keeps", false},
		{"a write that admission changes", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.h.current.Info.Status = release.StatusPendingUpgrade
			set := boundObject(f, "StatefulSet")
			pullPolicy(t, set.Object, string(corev1.PullNever))
			if err := f.kube.Update(f.ctx, set); err != nil {
				t.Fatal(err)
			}
			dryRuns := 0
			f.dryRun = func(object client.Object) error {
				if admitted, ok := object.(*unstructured.Unstructured); ok && admitted.GetKind() == "StatefulSet" {
					dryRuns++
					if test.changes {
						pullPolicy(t, admitted.Object, string(corev1.PullNever))
					}
				}
				return nil
			}
			if test.changes {
				f.requireGrantRefused("MaintenanceRestorationIncompatible")
			} else {
				f.reach(api.HelmMaintenancePhaseHeld)
			}
			if dryRuns == 0 {
				t.Fatal("the restoration sent no dry run of the StatefulSet")
			}
		})
	}
	// The restoration, and the repair of the held revision, require every Job
	// of the namespace to have ended, also one that is suspended.
	t.Run("a suspended Job that never started", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		job := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: "suspended", Namespace: f.target.Namespace.Name},
			Spec: batchv1.JobSpec{Suspend: ptr.To(true), Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{RestartPolicy: corev1.RestartPolicyNever,
				Containers: []corev1.Container{{Name: "job", Image: "example.com/job:1"}}}}}}
		f.seed(job)
		f.requireGrantRefused("MaintenanceWriterUnconfirmed")
		if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(job), job); err != nil {
			t.Fatal(err)
		}
		job.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobComplete, Status: corev1.ConditionTrue}}
		if err := f.kube.Status().Update(f.ctx, job); err != nil {
			t.Fatal(err)
		}
		f.reach(api.HelmMaintenancePhaseHeld)
	})
	t.Run("live Service name of the StatefulSet", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		set := &appsv1.StatefulSet{}
		for _, ref := range f.target.Resources {
			if ref.APIVersion == "apps/v1" && ref.Kind == "StatefulSet" {
				if err := f.kube.Get(f.ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, set); err != nil {
					t.Fatal(err)
				}
				break
			}
		}
		if set.Name == "" {
			t.Fatal("the runtime fixture has no bound StatefulSet")
		}
		set.Spec.ServiceName += "-drift"
		if err := f.kube.Update(f.ctx, set); err != nil {
			t.Fatal(err)
		}
		f.requireGrantRefused("MaintenanceRestorationIncompatible")
	})
	t.Run("missing object of the held revision", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		// The interrupted upgrade did not create a ConfigMap that it added.
		f.h.current.Manifest += "\n---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: added-config\n  namespace: " + f.target.Namespace.Name + "\n"
		f.requireGrantRefused("MaintenanceManifestUnbound")
	})
}

// The restoration writes a ConfigMap with the update of Helm: a three-way
// strategic merge patch from the version that Helm patches from to the planned
// one, on the live ConfigMap. Kubernetes then validates the result.
func TestMaintenanceConfigMapWritable(t *testing.T) {
	configMap := func(immutable bool, data, binary map[string]any) *unstructured.Unstructured {
		object := &unstructured.Unstructured{Object: map[string]any{"apiVersion": "v1", "kind": "ConfigMap",
			"metadata": map[string]any{"name": "runtime-config", "namespace": "cetirun-example"}}}
		if immutable {
			object.Object["immutable"] = true
		}
		if data != nil {
			object.Object["data"] = data
		}
		if binary != nil {
			object.Object["binaryData"] = binary
		}
		return object
	}
	text := func(pairs ...string) map[string]any {
		data := map[string]any{}
		for i := 0; i+1 < len(pairs); i += 2 {
			data[pairs[i]] = pairs[i+1]
		}
		return data
	}
	binary := map[string]any{"blob": "YmluYXJ5"}
	for _, test := range []struct {
		name                    string
		original, planned, live *unstructured.Unstructured
		refused                 string
	}{
		{"a live key of an immutable ConfigMap, which the update keeps", configMap(false, text("message", "one"), nil),
			configMap(false, text("message", "one"), nil), configMap(true, text("message", "one", "live", "kept"), nil), ""},
		{"no change of an immutable ConfigMap", configMap(true, text("message", "one"), nil),
			configMap(true, text("message", "one"), nil), configMap(true, text("message", "one"), nil), ""},
		{"changed data of an immutable ConfigMap", configMap(false, text("message", "one"), nil),
			configMap(false, text("message", "two"), nil), configMap(true, text("message", "one"), nil), "change data"},
		{"a key of an immutable ConfigMap that the plan drops", configMap(false, text("message", "one", "retired", "x"), nil),
			configMap(false, text("message", "one"), nil), configMap(true, text("message", "one", "retired", "x"), nil), "change data"},
		{"binary data added to an immutable ConfigMap", configMap(false, nil, nil),
			configMap(false, nil, binary), configMap(true, nil, nil), "change binaryData"},
		{"an immutable ConfigMap that the plan makes mutable", configMap(true, text("message", "one"), nil),
			configMap(false, text("message", "one"), nil), configMap(true, text("message", "one"), nil), "change immutable"},
		{"a text key over a live binary key", configMap(false, text("message", "one"), nil),
			configMap(false, text("message", "one", "blob", "text"), nil), configMap(false, text("message", "one"), binary), "in both data and binaryData"},
		{"a key that the plan moves from binary to text", configMap(false, nil, binary),
			configMap(false, text("blob", "text"), nil), configMap(false, nil, binary), ""},
		{"an invalid key", configMap(false, text("message", "one"), nil),
			configMap(false, text("message", "one", "not/valid", "x"), nil), configMap(false, text("message", "one"), nil), "invalid key"},
		{"an invalid binary key", configMap(false, text("message", "one"), nil),
			configMap(false, text("message", "one"), map[string]any{"not/valid": "YmluYXJ5"}), configMap(false, text("message", "one"), nil), "invalid key"},
		{"more than the size of a ConfigMap", configMap(false, text("message", "one"), nil),
			configMap(false, text("message", "two"), nil), configMap(false, text("message", "one", "live", strings.Repeat("x", corev1.MaxSecretSize)), nil),
			"larger than"},
	} {
		t.Run(test.name, func(t *testing.T) {
			err := maintenanceConfigMapWritable(test.original, test.planned, test.live)
			if (test.refused == "" && err != nil) || (test.refused != "" && (err == nil || !strings.Contains(err.Error(), test.refused))) {
				t.Fatalf("got %v, want refused %q", err, test.refused)
			}
		})
	}
}

// The quiescence of the Helm writer claims the settlement of a failed or
// pending revision for this Pod. A handoff holds the claim once it reaches
// Held; a pass that stops before, and a withdrawal, give it up, so that the
// Operator Pod that leads next need not wait until this one ends.
func TestHelmMaintenanceGivesUpTheSettlementClaimBeforeHeld(t *testing.T) {
	t.Run("a pass that stops before Held, and the withdrawal", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		f.h.historyFull = true
		f.requireGrantRefused("MaintenanceHistoryFull")
		if f.h.settlementReleases == 0 {
			t.Fatal("a pass that stopped before Held kept the claim")
		}
		f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
		// A withdrawal that waits for the Helm writer gives the claim up too.
		f.h.quiescenceErr = errors.New("synthetic Helm writer that has not finished")
		before := f.h.settlementReleases
		_, _ = f.runMaintenance()
		f.observeStopped()
		if status := f.agentCurrent().Status.HelmMaintenance; status == nil || f.h.settlementReleases != before+1 {
			t.Fatalf("a blocked withdrawal kept the claim: %+v", status)
		}
		f.h.quiescenceErr = nil
		for range 4 {
			before := f.h.settlementReleases
			_, _ = f.runMaintenance()
			if f.agentCurrent().Status.HelmMaintenance == nil {
				if f.h.settlementReleases != before+1 {
					t.Fatalf("the withdrawal kept the claim: %d releases in its last pass", f.h.settlementReleases-before)
				}
				return
			}
			f.observeStopped()
		}
		t.Fatalf("the request was not withdrawn: %+v", f.agentCurrent().Status.HelmMaintenance)
	})
	t.Run("a handoff that reaches Held", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		held := false
		for range 6 {
			before := f.h.settlementReleases
			if handled, err := f.runMaintenance(); err != nil || !handled {
				t.Fatalf("maintenance: handled=%v error=%v", handled, err)
			}
			if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Phase == api.HelmMaintenancePhaseHeld {
				if f.h.settlementReleases != before {
					t.Fatal("the pass that reached Held gave up the claim")
				}
				held = true
				break
			}
			f.observeStopped()
		}
		if !held {
			t.Fatalf("did not reach Held: %+v", f.agentCurrent().Status.HelmMaintenance)
		}
		before := f.h.settlementReleases
		if handled, err := f.runMaintenance(); err != nil || !handled {
			t.Fatalf("maintenance: handled=%v error=%v", handled, err)
		}
		f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
		f.reach(api.HelmMaintenancePhaseReleased)
		if f.h.settlementReleases != before {
			t.Fatal("a granted handoff gave up its claim before its reapply")
		}
	})
}

func TestHelmMaintenanceRepairsAHeldRevisionOnlyAfterTheOwnershipAndWriterChecks(t *testing.T) {
	clearRequest := func(f *maintenanceFixture) {
		f.t.Helper()
		f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
		for range 4 {
			_, _ = f.runMaintenance()
			f.observeStopped()
		}
	}
	t.Run("writer", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		f.reach(api.HelmMaintenancePhaseHeld)
		pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "late-writer", Namespace: f.target.Namespace.Name},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "agent"}}}, Status: corev1.PodStatus{Phase: corev1.PodFailed, Reason: "NodeLost"}}
		f.seed(pod)
		clearRequest(f)
		if status := f.agentCurrent().Status.HelmMaintenance; f.h.heldRepairs != 0 || f.h.applies != 0 || status.Reason != "MaintenanceWriterUnconfirmed" {
			t.Fatalf("the held revision was repaired before its writers were confirmed stopped: repairs %d, status %+v", f.h.heldRepairs, status)
		}
		pod.Status.Reason = ""
		pod.Status.ContainerStatuses = []corev1.ContainerStatus{{Name: "agent", State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 1, FinishedAt: metav1.Now()}}}}
		if err := f.kube.Status().Update(f.ctx, pod); err != nil {
			t.Fatal(err)
		}
		f.reach(api.HelmMaintenancePhaseReleased)
		if f.h.heldRepairs != 1 || f.h.applies != 1 {
			t.Fatalf("the Operator did not repair and restore the held revision: repairs %d, applies %d", f.h.heldRepairs, f.h.applies)
		}
	})
	t.Run("ownership", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.current.Info.Status = release.StatusPendingUpgrade
		f.reach(api.HelmMaintenancePhaseHeld)
		var replaced *corev1.ConfigMap
		for _, ref := range f.target.Resources {
			if ref.APIVersion == "v1" && ref.Kind == "ConfigMap" {
				replaced = &corev1.ConfigMap{}
				if err := f.kube.Get(f.ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, replaced); err != nil {
					t.Fatal(err)
				}
				break
			}
		}
		if replaced == nil {
			t.Fatal("the runtime fixture has no bound ConfigMap")
		}
		if err := f.kube.Delete(f.ctx, replaced, client.Preconditions{UID: ptr.To(replaced.UID), ResourceVersion: ptr.To(replaced.ResourceVersion)}); err != nil {
			t.Fatal(err)
		}
		replaced.UID, replaced.ResourceVersion = "", ""
		f.seed(replaced)
		clearRequest(f)
		if status := f.agentCurrent().Status.HelmMaintenance; f.h.heldRepairs != 0 || f.h.applies != 0 || status.Reason != "MaintenanceManifestUnbound" {
			t.Fatalf("the held revision was repaired with a replaced bound object: repairs %d, status %+v", f.h.heldRepairs, status)
		}
	})
}

func TestHelmMaintenanceFirstPendingInstallUsesOnlyActualObjects(t *testing.T) {
	for _, missing := range []bool{false, true} {
		t.Run(fmt.Sprint(missing), func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.h.current.Info.Status = release.StatusPendingInstall
			// The interrupted install did not create the objects that the
			// restoration can create.
			removed := map[string]bool{}
			if missing {
				for _, ref := range f.target.Resources {
					if !maintenanceRestorableKind(ref.APIVersion, ref.Kind) {
						continue
					}
					object := &unstructured.Unstructured{}
					object.SetAPIVersion(ref.APIVersion)
					object.SetKind(ref.Kind)
					if err := f.kube.Get(f.ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, object); err != nil {
						t.Fatal(err)
					}
					if err := f.kube.Delete(f.ctx, object, client.Preconditions{UID: ptr.To(object.GetUID()), ResourceVersion: ptr.To(object.GetResourceVersion())}); err != nil {
						t.Fatal(err)
					}
					removed[ref.APIVersion+"/"+ref.Kind+"/"+ref.Name] = true
				}
				if len(removed) == 0 {
					t.Fatal("the runtime fixture has no restorable object")
				}
			}
			agent := f.agentCurrent()
			agent.Status.Namespace, agent.Status.HelmReleaseName = "", ""
			if err := f.kube.Status().Update(f.ctx, agent); err != nil {
				t.Fatal(err)
			}
			f.reach(api.HelmMaintenancePhaseHeld)
			agent = f.agentCurrent()
			if agent.Status.Namespace != f.target.Namespace.Name || agent.Status.HelmReleaseName != f.target.Release || f.h.applies != 0 {
				t.Fatal("first-install status was not bound from current namespace ownership")
			}
			_, record, err := f.r.Runtime.readMaintenance(f.ctx, agent)
			if err != nil || record == nil || len(record.Target.Resources) == 0 || (record.Restoration == nil) != !missing {
				t.Fatal("first operation did not snapshot exactly the currently existing runtime objects", err)
			}
			for _, ref := range record.Target.Resources {
				if removed[ref.APIVersion+"/"+ref.Kind+"/"+ref.Name] {
					t.Fatal("first operation snapshot a missing object", ref)
				}
			}
			if missing {
				for _, ref := range record.Restoration.Objects {
					if !removed[ref.APIVersion+"/"+ref.Kind+"/"+ref.Name] {
						t.Fatal("the restoration lists an object that exists", ref)
					}
				}
				if len(record.Restoration.Objects) != len(removed) {
					t.Fatal("the restoration does not list every missing object")
				}
			}
		})
	}
}

func TestHelmMaintenanceHeldKeepsAnchorDuringNativeRollback(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	set := &appsv1.StatefulSet{}
	key := client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}
	if err := f.kube.Get(f.ctx, key, set); err != nil {
		t.Fatal(err)
	}
	set.Spec.Replicas = ptr.To[int32](1)
	if err := f.kube.Update(f.ctx, set); err != nil {
		t.Fatal(err)
	}
	f.h.current.Version, f.h.current.Info.Status = 2, release.StatusPendingRollback
	prepares, writes := f.h.prepares, len(f.writes)
	if handled, err := f.runMaintenance(); !handled || err != nil {
		t.Fatal(handled, err)
	}
	status := f.agentCurrent().Status.HelmMaintenance
	if !cetiadmin.MaintenanceHeld(f.agentCurrent()) || status.Revision != 1 || f.h.prepares != prepares || len(f.writes) != writes || f.h.applies != 0 {
		t.Fatal("native rollback lost its anchor or resumed Operator writes", status)
	}
	f.h.current.Info.Status = release.StatusDeployed
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	if f.agentCurrent().Status.HelmMaintenance.Revision != 3 || !f.marked() {
		t.Fatal("reapplication did not follow the native revision")
	}
}

func TestHelmMaintenanceCheckpointAndPatchFailures(t *testing.T) {
	for _, failure := range []string{"failed checkpoint create", "lost checkpoint create", "namespace conflict"} {
		t.Run(failure, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.before = func(operation string, object client.Object) error {
				if failure == "failed checkpoint create" && operation == "create" && strings.HasPrefix(object.GetName(), "cetiadmin-maintenance-") {
					return errors.New("synthetic checkpoint failure")
				}
				if failure == "namespace conflict" && operation == "patch" && object.GetName() == f.target.Namespace.Name {
					return apierrors.NewConflict(corev1.Resource("namespaces"), object.GetName(), errors.New("synthetic conflict"))
				}
				return nil
			}
			f.after = func(operation string, object client.Object) error {
				if failure == "lost checkpoint create" && operation == "create" && strings.HasPrefix(object.GetName(), "cetiadmin-maintenance-") {
					return errors.New("synthetic lost create reply")
				}
				return nil
			}
			if handled, err := f.runMaintenance(); !handled || err == nil || cetiadmin.MaintenanceHeld(f.agentCurrent()) || f.h.applies != 0 {
				t.Fatal("failed persistence was treated as a handoff", handled, err)
			}
			if failure != "namespace conflict" {
				set := &appsv1.StatefulSet{}
				if err := f.kube.Get(f.ctx, client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}, set); err != nil || ptr.Deref(set.Spec.Replicas, 1) != 0 || !f.marked() {
					t.Fatal("failed checkpoint left compute without a stop request", err)
				}
			}
			f.before, f.after = nil, nil
			f.observeStopped()
			f.reach(api.HelmMaintenancePhaseHeld)
		})
	}
}

func TestHelmMaintenanceLostApplyReplyUsesReadbackNotRetry(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReapplying)
	f.h.lostReply = true
	if handled, err := f.runMaintenance(); !handled || err == nil || f.h.applies != 1 || f.h.current.Version != 2 || !f.marked() {
		t.Fatal("did not exercise a lost successful apply reply", handled, err)
	}
	f.observeStopped()
	f.h.lostReply = false
	f.reach(api.HelmMaintenancePhaseReleased)
	if f.h.applies != 1 {
		t.Fatal("unknown response caused a second Helm operation")
	}
}

func TestHelmMaintenanceUnknownApplyDoesNotRetry(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReapplying)
	f.h.applyErr = errors.New("unknown SDK failure")
	_, _ = f.runMaintenance()
	f.h.applyErr = nil
	for range 3 {
		_, _ = f.runMaintenance()
	}
	if f.h.applies != 1 || f.agentCurrent().Status.HelmMaintenance.Phase != api.HelmMaintenancePhaseBlocked || !f.marked() {
		t.Fatal("unknown apply was resubmitted or released")
	}
}

func TestHelmMaintenanceUnsubmittedApplyCanRetry(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReapplying)
	f.h.applyErr = errors.Join(helm.ErrMaintenanceNotSubmitted, errors.New("synthetic preflight read failure"))
	if handled, err := f.runMaintenance(); !handled || err == nil || f.h.applies != 1 || f.h.current.Version != 1 || !f.marked() {
		t.Fatal("preflight failure did not retain the stopped target", handled, err)
	}
	f.h.applyErr = nil
	f.reach(api.HelmMaintenancePhaseReleased)
	if f.h.applies != 2 || f.h.current.Version != 2 || !f.agentCurrent().Spec.Suspended || !f.marked() {
		t.Fatal("known unsubmitted failure did not retry exactly one stopped revision")
	}
}

func TestHelmMaintenanceExternalKeyBlockSurvivesRelease(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	key := f.gateway.keys[f.token]
	key.Blocked, key.MaxBudget, key.Spend = true, ptr.To(19.0), ptr.To(3.0)
	reset := time.Now().Add(time.Hour).UTC()
	key.BudgetResetAt = &reset
	agent := f.agentCurrent()
	agent.Status.AIGateway.Reason = "EmergencyAdministratorBlock"
	if err := f.kube.Status().Update(f.ctx, agent); err != nil {
		t.Fatal(err)
	}
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	if f.agentCurrent().Status.AIGateway.Reason != "EmergencyAdministratorBlock" || !key.Blocked || *key.MaxBudget != 19 || *key.Spend != 3 || !key.BudgetResetAt.Equal(reset) {
		t.Fatal("maintenance took ownership of the external key block or reset spend")
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
	if handled, err := f.runMaintenance(); !handled || err == nil || !f.marked() || !key.Blocked {
		t.Fatal("external block was bypassed during resume", handled, err)
	}
}

func TestHelmMaintenanceReleaseMatchesTheGatewayUserOfTheKey(t *testing.T) {
	for _, test := range []struct {
		name     string
		unbound  bool
		user     func(*api.Agent) string
		released bool
	}{
		{"owner IDs", false, func(*api.Agent) string { return maintenanceOwnerTenantID + "/" + maintenanceOwnerObjectID }, true},
		{"unbound Agent", true, func(a *api.Agent) string { return "agent:" + string(a.UID) }, true},
		{"owner alias", false, func(a *api.Agent) string { return a.Spec.User.Alias }, false},
		{"another owner", false, func(*api.Agent) string { return maintenanceOwnerTenantID + "/33333333-3333-4333-8333-333333333333" }, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			setup := func(f *maintenanceFixture) {
				if test.unbound {
					f.updateAgent(func(a *api.Agent) {
						delete(a.Annotations, api.AnnotationOwnerTenantID)
						delete(a.Annotations, api.AnnotationOwnerObjectID)
					})
				}
			}
			if test.released {
				f := newMaintenanceFixture(t, api.AgentTypeHermes)
				setup(f)
				f.gateway.keys[f.token].UserID = test.user(f.agentCurrent())
				f.reach(api.HelmMaintenancePhaseHeld)
				f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
				f.reach(api.HelmMaintenancePhaseReleased)
				return
			}
			t.Run("before Held", func(t *testing.T) {
				f := newMaintenanceFixture(t, api.AgentTypeHermes)
				setup(f)
				f.gateway.keys[f.token].UserID = test.user(f.agentCurrent())
				f.requireGrantRefused("MaintenanceConfigurationUnavailable")
			})
			t.Run("after Held", func(t *testing.T) {
				f := newMaintenanceFixture(t, api.AgentTypeHermes)
				setup(f)
				f.reach(api.HelmMaintenancePhaseHeld)
				f.gateway.keys[f.token].UserID = test.user(f.agentCurrent())
				f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
				f.requireReleaseRefused("a key of another user")
			})
		})
	}
}

func TestHelmMaintenanceReleaseAcceptsTheNativeAuthSecretOfTheOperator(t *testing.T) {
	for _, test := range []struct {
		name     string
		mutate   func(*corev1.Secret, *api.Agent)
		released bool
	}{
		{"created by the Operator", func(*corev1.Secret, *api.Agent) {}, true},
		{"owned by the Agent", func(s *corev1.Secret, a *api.Agent) {
			s.OwnerReferences = []metav1.OwnerReference{registryauth.Owner(a)}
		}, true},
		{"labels of another owner", func(s *corev1.Secret, _ *api.Agent) { s.Labels["app.kubernetes.io/instance"] = "another-owner" }, false},
		{"owned by another object", func(s *corev1.Secret, _ *api.Agent) {
			s.OwnerReferences = []metav1.OwnerReference{{APIVersion: "v1", Kind: "ConfigMap", Name: "another-owner", UID: "another-owner-uid"}}
		}, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			mutate := func(f *maintenanceFixture) {
				agent, native := f.agentCurrent(), &corev1.Secret{}
				if err := f.kube.Get(f.ctx, client.ObjectKey{Namespace: f.target.Namespace.Name, Name: agent.Spec.GatewayTokenSecretRef}, native); err != nil {
					t.Fatal(err)
				}
				test.mutate(native, agent)
				if err := f.kube.Update(f.ctx, native); err != nil {
					t.Fatal(err)
				}
			}
			if test.released {
				f := newMaintenanceFixture(t, api.AgentTypeHermes)
				mutate(f)
				f.reach(api.HelmMaintenancePhaseHeld)
				f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
				f.reach(api.HelmMaintenancePhaseReleased)
				return
			}
			t.Run("before Held", func(t *testing.T) {
				f := newMaintenanceFixture(t, api.AgentTypeHermes)
				mutate(f)
				f.requireGrantRefused("MaintenanceConfigurationUnavailable")
			})
			t.Run("after Held", func(t *testing.T) {
				f := newMaintenanceFixture(t, api.AgentTypeHermes)
				f.reach(api.HelmMaintenancePhaseHeld)
				mutate(f)
				f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
				f.requireReleaseRefused("a native authentication Secret of another owner")
			})
		})
	}
}

func (f *maintenanceFixture) requireReleaseRefused(cause string) {
	f.t.Helper()
	var refused error
	for range 3 {
		handled, err := f.runMaintenance()
		if !handled {
			f.t.Fatal("maintenance released its target")
		}
		if err != nil {
			refused = err
		}
	}
	if status := f.agentCurrent().Status.HelmMaintenance; refused == nil || status == nil || status.Phase != api.HelmMaintenancePhaseBlocked ||
		status.Reason != "MaintenanceConfigurationUnavailable" || f.h.applies != 0 {
		f.t.Fatalf("%s did not block the release: %v %+v, applies %d", cause, refused, status, f.h.applies)
	}
}

// requireGrantRefused checks that a handoff stays before Held, where its
// request can still be withdrawn.
func (f *maintenanceFixture) requireGrantRefused(reason string) {
	f.t.Helper()
	for range 4 {
		_, _ = f.runMaintenance()
		f.observeStopped()
	}
	_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if status := f.agentCurrent().Status.HelmMaintenance; err != nil || record == nil || record.Phase != api.HelmMaintenancePhaseRequested ||
		status == nil || status.Phase != api.HelmMaintenancePhaseBlocked || status.Reason != reason || f.h.applies != 0 || !f.marked() {
		f.t.Fatalf("the handoff was not refused before Held with %s: %+v %v", reason, status, err)
	}
}

func TestHelmMaintenanceRejectsReplacedNamespaceAndWorkload(t *testing.T) {
	for _, resource := range []string{"namespace", "workload"} {
		t.Run(resource, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.reach(api.HelmMaintenancePhaseHeld)
			var object client.Object = &corev1.Namespace{}
			key := client.ObjectKey{Name: f.target.Namespace.Name}
			if resource == "workload" {
				object = &appsv1.StatefulSet{}
				key = client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}
			}
			if err := f.kube.Get(f.ctx, key, object); err != nil {
				t.Fatal(err)
			}
			if err := f.kube.Delete(f.ctx, object, client.Preconditions{UID: ptr.To(object.GetUID()), ResourceVersion: ptr.To(object.GetResourceVersion())}); err != nil {
				t.Fatal(err)
			}
			object.SetUID("")
			object.SetResourceVersion("")
			object.SetAnnotations(map[string]string{"unrelated": "preserve"})
			if set, ok := object.(*appsv1.StatefulSet); ok {
				set.Spec.Replicas = ptr.To[int32](1)
			}
			f.seed(object)
			writes := len(f.writes)
			_, _ = f.runMaintenance()
			if cetiadmin.MaintenanceHeld(f.agentCurrent()) || f.h.applies != 0 || len(f.writes) != writes {
				t.Fatal("replaced object was adopted or mutated")
			}
		})
	}
}

func TestHelmMaintenanceCurrentOwnershipAndDependencies(t *testing.T) {
	for _, change := range []string{"nil admission", "nil provider", "nil Helm adapter", "platform", "registry", "broker", "policy Team", "migration", "foreign namespace", "self"} {
		t.Run(change, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			switch change {
			case "nil admission":
				f.r.AdmissionReady = nil
			case "nil provider":
				f.r.Runtime.CetiAdmin = nil
			case "nil Helm adapter":
				f.r.Runtime.HelmClient = &suspensionHelmClient{}
			case "platform":
				f.r.Runtime.OperatorNamespace = f.target.Namespace.Name
			case "registry":
				f.r.Runtime.RegistryCredentialNamespace = f.target.Namespace.Name
			case "broker":
				f.r.Runtime.ConnectionsMCPBrokerNamespace = f.target.Namespace.Name
			case "policy Team":
				team := &api.Team{}
				if err := f.kube.Get(f.ctx, client.ObjectKey{Name: f.target.Team}, team); err != nil {
					t.Fatal(err)
				}
				team.Spec.AgentPolicyRef = "restricted"
				if err := f.kube.Update(f.ctx, team); err != nil {
					t.Fatal(err)
				}
			case "migration":
				f.config.MigrationSource = &cetiadmin.MigrationSource{Agent: f.target.Agent, Namespace: f.target.Namespace}
				f.updateConfig()
			case "foreign namespace":
				namespace := &corev1.Namespace{}
				if err := f.kube.Get(f.ctx, client.ObjectKey{Name: f.target.Namespace.Name}, namespace); err != nil {
					t.Fatal(err)
				}
				namespace.OwnerReferences = nil
				if err := f.kube.Update(f.ctx, namespace); err != nil {
					t.Fatal(err)
				}
			case "self":
				f.agentName = f.config.InstanceName
				f.updateAgent(func(a *api.Agent) {
					a.Spec.Suspended = true
					a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-self-reject", ExpectedRevision: 1}
				})
			}
			_, _ = f.runMaintenance()
			if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Phase != api.HelmMaintenancePhaseBlocked || f.h.applies != 0 || (change != "nil Helm adapter" && f.marked()) {
				t.Fatal("out-of-scope or unavailable authority became a handoff", status)
			}
		})
	}
}

func TestHelmMaintenanceNewRequestCapturesCurrentResourceUIDs(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(agent *api.Agent) { agent.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	f.updateAgent(func(agent *api.Agent) { agent.Spec.Suspended = false })
	if handled, err := f.runMaintenance(); err != nil || handled {
		t.Fatal("previous operation did not resume", handled, err)
	}
	var previous cetiadmin.ManagedResource
	for _, ref := range f.target.Resources {
		if ref.Kind == "ConfigMap" {
			previous = ref
			break
		}
	}
	if previous.UID == "" {
		t.Fatal("fixture has no runtime ConfigMap")
	}
	object := &corev1.ConfigMap{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: previous.Name, Namespace: previous.Namespace}, object); err != nil {
		t.Fatal(err)
	}
	if err := f.kube.Delete(f.ctx, object, client.Preconditions{UID: ptr.To(object.UID), ResourceVersion: ptr.To(object.ResourceVersion)}); err != nil {
		t.Fatal(err)
	}
	object.UID, object.ResourceVersion = "", ""
	f.seed(object)
	f.updateAgent(func(agent *api.Agent) {
		agent.Spec.Suspended = true
		agent.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "fresh-snapshot-operation", ExpectedRevision: 2}
	})
	target, err := f.r.MaintenanceTargetForAgent(f.ctx, f.agentCurrent())
	if err != nil || len(target.Resources) != 0 {
		t.Fatal("new request inherited the previous operation's resources", err)
	}
	f.reach(api.HelmMaintenancePhaseHeld)
	_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if err != nil || record == nil || record.Request.RequestID != "fresh-snapshot-operation" {
		t.Fatal("new operation snapshot was not persisted", err)
	}
	ref, found := maintenanceResource(record.Target, &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "v1", "kind": "ConfigMap", "metadata": map[string]any{"name": object.Name, "namespace": object.Namespace}}})
	if !found || ref.UID != object.UID || ref.UID == previous.UID {
		t.Fatal("new operation reused an old resource UID")
	}
}

func TestHelmMaintenanceDisabledSourceCanFinishExistingHandoff(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.config.Enabled = false
	f.updateConfig()
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	if !f.marked() || f.h.applies != 1 {
		t.Fatal("component disable deadlocked target recovery")
	}
}

type maintenanceStorageOnly struct {
	HelmInstaller
	backend helmMaintenanceClient
}

func (h maintenanceStorageOnly) CurrentRelease(ctx context.Context, namespace, name string) (*release.Release, error) {
	return h.backend.CurrentRelease(ctx, namespace, name)
}

func (h maintenanceStorageOnly) MaintenanceHistoryRoom(ctx context.Context, namespace, name string) error {
	return h.backend.MaintenanceHistoryRoom(ctx, namespace, name)
}

func (h maintenanceStorageOnly) InstallOrUpgradeMaintenance(ctx context.Context, namespace, name string, prepared *helm.PreparedRelease, revision int,
	guard func(context.Context) error, bindable func(*unstructured.Unstructured) bool,
) error {
	return h.backend.InstallOrUpgradeMaintenance(ctx, namespace, name, prepared, revision, guard, bindable)
}

func TestHelmMaintenanceRequiresPositiveQuiescence(t *testing.T) {
	for _, absent := range []bool{false, true} {
		t.Run(fmt.Sprint(absent), func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.h.quiescenceErr = errors.New("previous leader write completion is unknown")
			if absent {
				f.r.Runtime.HelmClient = maintenanceStorageOnly{HelmInstaller: f.h, backend: f.h}
			}
			for range 3 {
				_, _ = f.runMaintenance()
				f.observeStopped()
			}
			if cetiadmin.MaintenanceHeld(f.agentCurrent()) || !f.marked() || f.h.applies != 0 {
				t.Fatal("stored deployed status substituted for old-writer completion")
			}
			// A withdrawal keeps the startup block too: an unfinished write
			// could restore replicas or create a hook once it is gone.
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			for pass := range 3 {
				handled, _ := f.runMaintenance()
				_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
				if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceWriterUnconfirmed" ||
					!f.marked() || err != nil || record == nil {
					t.Fatalf("pass %d withdrew the request before the prior writer finished: handled %v, status %+v, record %+v %v",
						pass, handled, status, record, err)
				}
				f.observeStopped()
			}
			f.r.Runtime.HelmClient, f.h.quiescenceErr = f.h, nil
			withdrawn := false
			for range 3 {
				if handled, err := f.runMaintenance(); err == nil && !handled {
					withdrawn = true
					break
				}
				f.observeStopped()
			}
			if !withdrawn || f.marked() || f.agentCurrent().Status.HelmMaintenance != nil {
				t.Fatalf("the withdrawal did not end once the prior writer finished: %+v", f.agentCurrent().Status.HelmMaintenance)
			}
			f.updateAgent(func(a *api.Agent) {
				a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-request-two", ExpectedRevision: int64(f.h.current.Version)}
			})
			f.reach(api.HelmMaintenancePhaseHeld)
		})
	}
	// The last write of the prior writer restores a replica just before the
	// writer finishes. The withdrawal reads the stop only after it confirmed
	// that the writer finished, so it sees that replica.
	t.Run("a last write of the prior writer", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance.ExpectedRevision = 2 })
		for range 6 {
			_, _ = f.runMaintenance()
			if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Reason == "MaintenanceRevisionChanged" {
				break
			}
			f.observeStopped()
		}
		f.observeStopped()
		key := client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}
		f.h.quiescent = func() {
			f.h.quiescent = nil
			workload := &appsv1.StatefulSet{}
			if err := f.kube.Get(f.ctx, key, workload); err != nil {
				t.Fatal(err)
			}
			workload.Spec.Replicas = ptr.To[int32](1)
			if err := f.kube.Update(f.ctx, workload); err != nil {
				t.Fatal(err)
			}
		}
		f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
		handled, _ := f.runMaintenance()
		if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceStopUnconfirmed" || !f.marked() {
			t.Fatalf("the withdrawal ended before it saw the last write of the prior writer: handled %v, status %+v", handled, status)
		}
		workload := &appsv1.StatefulSet{}
		if err := f.kube.Get(f.ctx, key, workload); err != nil || workload.Spec.Replicas == nil || *workload.Spec.Replicas != 0 {
			t.Fatal("the withdrawal did not stop the replica of the last write", err)
		}
		f.observeStopped()
		if handled, err := f.runMaintenance(); handled || err != nil || f.marked() {
			t.Fatalf("the withdrawal did not end after the stop: handled %v, error %v", handled, err)
		}
	})
}

func TestHelmMaintenanceRequiresCurrentAdmissionCoverage(t *testing.T) {
	for _, scenario := range []string{"add missing label", "foreign label", "lost while Held", "lost marker write readback"} {
		t.Run(scenario, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			if scenario == "lost while Held" {
				f.reach(api.HelmMaintenancePhaseHeld)
			}
			namespace := &corev1.Namespace{}
			if err := f.kube.Get(f.ctx, client.ObjectKey{Name: f.target.Namespace.Name}, namespace); err != nil {
				t.Fatal(err)
			}
			namespace.Labels["unrelated.example.com/preserved"] = "yes"
			delete(namespace.Labels, maintenanceCoverageLabel)
			if scenario == "foreign label" {
				namespace.Labels[maintenanceCoverageLabel] = "different-controller"
			}
			if err := f.kube.Update(f.ctx, namespace); err != nil {
				t.Fatal(err)
			}
			if scenario == "lost marker write readback" {
				f.after = func(operation string, object client.Object) error {
					if operation == "patch" && object.GetName() == namespace.Name {
						actual := &corev1.Namespace{}
						if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(object), actual); err != nil {
							return err
						}
						delete(actual.Labels, maintenanceCoverageLabel)
						return f.kube.Update(f.ctx, actual)
					}
					return nil
				}
			}
			if scenario == "add missing label" {
				f.reach(api.HelmMaintenancePhaseHeld)
			} else {
				_, _ = f.runMaintenance()
				if cetiadmin.MaintenanceHeld(f.agentCurrent()) || f.h.applies != 0 {
					t.Fatal("namespace outside the admission selector acquired Held")
				}
			}
			if err := f.kube.Get(f.ctx, client.ObjectKey{Name: namespace.Name}, namespace); err != nil || namespace.Labels["unrelated.example.com/preserved"] != "yes" {
				t.Fatal("unrelated namespace metadata was cleared", err)
			}
		})
	}
}

func TestHelmMaintenanceNewRequestWhileUserRemainsSuspended(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	f.updateAgent(func(a *api.Agent) {
		a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-request-two", ExpectedRevision: 2}
	})
	f.reach(api.HelmMaintenancePhaseHeld)
	if !f.marked() || f.h.applies != 1 || !f.agentCurrent().Spec.Suspended || f.agentCurrent().Status.HelmMaintenance.RequestID != "maintenance-request-two" {
		t.Fatal("a fresh handoff lost the user's pause or resumed between requests")
	}
}

func TestHelmMaintenanceNeedsHistoryRoomForItsRelease(t *testing.T) {
	t.Run("a new request keeps the Released record", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.reach(api.HelmMaintenancePhaseHeld)
		f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
		f.reach(api.HelmMaintenancePhaseReleased)
		_, released, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
		if err != nil || released == nil {
			t.Fatal("no Released record", err)
		}
		f.h.historyFull = true
		f.updateAgent(func(a *api.Agent) {
			a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-request-two", ExpectedRevision: 2}
		})
		for range 3 {
			handled, _ := f.runMaintenance()
			_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
			if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceHistoryFull" ||
				err != nil || record == nil || record.Phase != api.HelmMaintenancePhaseReleased || record.Request != released.Request {
				t.Fatalf("a request without history room replaced the Released record: status %+v, record %+v %v", status, record, err)
			}
			f.observeStopped()
		}
		f.h.historyFull = false
		f.reach(api.HelmMaintenancePhaseHeld)
	})
	t.Run("a first request stops the Agent before the grant checks the room", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.h.historyFull = true
		f.requireStoppedBeforeTheRoomCheck("maintenance-request-one")
	})
	t.Run("a request after a resume stops the Agent before the grant checks the room", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.reach(api.HelmMaintenancePhaseHeld)
		f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
		f.reach(api.HelmMaintenancePhaseReleased)
		f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
		if handled, err := f.runMaintenance(); err != nil || handled {
			t.Fatal("the handoff did not resume", handled, err)
		}
		if _, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent()); err != nil || record == nil || !record.Resumed {
			t.Fatal("the resumed handoff left no resumed record", err)
		}
		// The ordinary reconciliation runs the Agent again.
		workload := &appsv1.StatefulSet{}
		if err := f.kube.Get(f.ctx, client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}, workload); err != nil {
			t.Fatal(err)
		}
		workload.Spec.Replicas = ptr.To[int32](1)
		if err := f.kube.Update(f.ctx, workload); err != nil {
			t.Fatal(err)
		}
		f.gateway.keys[f.token].Blocked = false
		f.h.historyFull = true
		f.updateAgent(func(a *api.Agent) {
			a.Spec.Suspended = true
			a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-request-two", ExpectedRevision: int64(f.h.current.Version)}
		})
		f.requireStoppedBeforeTheRoomCheck("maintenance-request-two")
	})
}

// requireStoppedBeforeTheRoomCheck checks that a request on a running Agent
// stops it and blocks its startup and Gateway key, and that the grant then
// refuses Held without history room.
func (f *maintenanceFixture) requireStoppedBeforeTheRoomCheck(requestID string) {
	f.t.Helper()
	for range 4 {
		_, _ = f.runMaintenance()
		if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Phase == api.HelmMaintenancePhaseHeld {
			f.t.Fatal("a handoff without room for its release reached Held")
		}
		f.observeStopped()
	}
	workload := &appsv1.StatefulSet{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}, workload); err != nil ||
		workload.Spec.Replicas == nil || *workload.Spec.Replicas != 0 || !f.marked() || !f.gateway.keys[f.token].Blocked {
		f.t.Fatal("the request did not stop the Agent and block its startup and Gateway key", err)
	}
	if _, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent()); err != nil || record == nil ||
		record.Phase != api.HelmMaintenancePhaseRequested || record.Request.RequestID != requestID {
		f.t.Fatal("the request did not record itself", err)
	}
	if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Reason != "MaintenanceHistoryFull" {
		f.t.Fatalf("the grant did not report the full history: %+v", status)
	}
}

func TestHelmMaintenanceWithdrawsARequestBeforeHeld(t *testing.T) {
	for _, state := range []string{"no record", "requested record", "after a released handoff"} {
		t.Run(state, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			authority, applies := f.r.Runtime.CetiAdmin, 0
			switch state {
			case "no record":
				// The request stops before the Operator records it.
				f.r.Runtime.CetiAdmin = nil
				_, _ = f.runMaintenance()
			case "requested record":
				// A revision that is not the current one stops the request after its record and markers.
				f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance.ExpectedRevision = 2 })
				for range 6 {
					_, _ = f.runMaintenance()
					if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Reason == "MaintenanceRevisionChanged" {
						break
					}
					f.observeStopped()
				}
				if !f.marked() {
					t.Fatal("the request did not mark its namespace")
				}
			case "after a released handoff":
				f.reach(api.HelmMaintenancePhaseHeld)
				f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
				f.reach(api.HelmMaintenancePhaseReleased)
				applies = 1
				f.updateAgent(func(a *api.Agent) {
					a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-request-two", ExpectedRevision: 2}
				})
				f.r.Runtime.CetiAdmin = nil
				_, _ = f.runMaintenance()
			}
			if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Phase != api.HelmMaintenancePhaseBlocked {
				t.Fatalf("the request did not stop before Held: %+v", status)
			}
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			// The withdrawal first stops the workloads and ends once that holds.
			withdrawn, stopPasses := false, 0
			for range 4 {
				handled, err := f.runMaintenance()
				if err != nil {
					t.Fatal(err)
				}
				if !handled {
					withdrawn = true
					break
				}
				if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Reason != "MaintenanceStopUnconfirmed" {
					t.Fatalf("the withdrawal did not wait for the stop: %+v", status)
				}
				stopPasses++
				f.observeStopped()
			}
			if !withdrawn {
				t.Fatalf("the withdrawal did not end: %+v", f.agentCurrent().Status.HelmMaintenance)
			}
			// Without a record, no maintenance stop ran before, and there are no markers either.
			if state == "no record" && stopPasses == 0 {
				t.Fatal("the withdrawal ended in the pass that stopped the workload")
			}
			workload := &appsv1.StatefulSet{}
			if err := f.kube.Get(f.ctx, client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}, workload); err != nil ||
				workload.Spec.Replicas == nil || *workload.Spec.Replicas != 0 {
				t.Fatal("the withdrawal ended while the workload requested replicas", err)
			}
			_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
			if current := f.agentCurrent(); current.Status.HelmMaintenance != nil || !current.Spec.Suspended || f.marked() || err != nil || record != nil || f.h.applies != applies {
				t.Fatalf("the withdrawn request left state: status %+v, suspended %v, marked %v, record %+v %v, applies %d",
					current.Status.HelmMaintenance, current.Spec.Suspended, f.marked(), record, err, f.h.applies)
			}
			// A new request starts from the current release.
			f.r.Runtime.CetiAdmin = authority
			f.updateAgent(func(a *api.Agent) {
				a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-request-three", ExpectedRevision: int64(f.h.current.Version)}
			})
			f.reach(api.HelmMaintenancePhaseHeld)
		})
	}
}

func TestHelmMaintenanceWithdrawalKeepsForeignMarkers(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance.ExpectedRevision = 2 })
	for range 6 {
		_, _ = f.runMaintenance()
		if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Reason == "MaintenanceRevisionChanged" {
			break
		}
		f.observeStopped()
	}
	namespace := &corev1.Namespace{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: f.target.Namespace.Name}, namespace); err != nil {
		t.Fatal(err)
	}
	namespace.Annotations[cetiadmin.MaintenanceRequestID] = "maintenance-foreign-request"
	if err := f.kube.Update(f.ctx, namespace); err != nil {
		t.Fatal(err)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	handled, _ := f.runMaintenance()
	_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceStartupFenceUnconfirmed" ||
		!f.marked() || err != nil || record == nil {
		t.Fatalf("a withdrawal removed markers of another request: handled %v, status %+v, record %+v %v", handled, status, record, err)
	}
}

func TestHelmMaintenanceWithdrawalStopsTheWorkloadFirst(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance.ExpectedRevision = 2 })
	for range 6 {
		_, _ = f.runMaintenance()
		if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Reason == "MaintenanceRevisionChanged" {
			break
		}
		f.observeStopped()
	}
	// The scale-down of the request did not hold: the workload requests and runs a replica.
	workload := &appsv1.StatefulSet{}
	key := client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}
	if err := f.kube.Get(f.ctx, key, workload); err != nil {
		t.Fatal(err)
	}
	workload.Spec.Replicas = ptr.To[int32](1)
	if err := f.kube.Update(f.ctx, workload); err != nil {
		t.Fatal(err)
	}
	workload.Status = appsv1.StatefulSetStatus{Replicas: 1, ReadyReplicas: 1, CurrentReplicas: 1, UpdatedReplicas: 1}
	if err := f.kube.Status().Update(f.ctx, workload); err != nil {
		t.Fatal(err)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	for pass := range 2 {
		handled, _ := f.runMaintenance()
		if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceStopUnconfirmed" || !f.marked() {
			t.Fatalf("pass %d removed the startup block before the workload stopped: handled %v, status %+v", pass, handled, status)
		}
	}
	if err := f.kube.Get(f.ctx, key, workload); err != nil || workload.Spec.Replicas == nil || *workload.Spec.Replicas != 0 {
		t.Fatal("the withdrawal did not stop the workload", err)
	}
	f.observeStopped()
	if handled, err := f.runMaintenance(); handled || err != nil || f.marked() || f.agentCurrent().Status.HelmMaintenance != nil {
		t.Fatalf("the withdrawal did not end after the workload stopped: handled %v, error %v", handled, err)
	}
}

func TestHelmMaintenanceWithdrawalLeavesAForeignWorkload(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance.ExpectedRevision = 2 })
	for range 6 {
		_, _ = f.runMaintenance()
		if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Reason == "MaintenanceRevisionChanged" {
			break
		}
		f.observeStopped()
	}
	labels := map[string]string{"app": "foreign"}
	foreign := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "foreign", Namespace: f.target.Namespace.Name},
		Spec: appsv1.DeploymentSpec{Replicas: ptr.To[int32](1), Selector: &metav1.LabelSelector{MatchLabels: labels},
			Template: corev1.PodTemplateSpec{ObjectMeta: metav1.ObjectMeta{Labels: labels},
				Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "foreign", Image: "example.com/foreign:1"}}}}}}
	f.seed(foreign)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	handled, _ := f.runMaintenance()
	if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceStopUnconfirmed" || !f.marked() {
		t.Fatalf("a foreign workload that requests replicas did not keep the startup block: handled %v, status %+v", handled, status)
	}
	if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(foreign), foreign); err != nil || foreign.Spec.Replicas == nil || *foreign.Spec.Replicas != 1 {
		t.Fatal("the withdrawal scaled a workload that the Agent does not own", err)
	}
}

func TestHelmMaintenanceReleasesAHeldHandoffWhoseStatusIsBlocked(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	// A replica that appears in Held turns the status to Blocked; the record stays Held.
	workload := &appsv1.StatefulSet{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}, workload); err != nil {
		t.Fatal(err)
	}
	workload.Status = appsv1.StatefulSetStatus{Replicas: 1}
	if err := f.kube.Status().Update(f.ctx, workload); err != nil {
		t.Fatal(err)
	}
	_, _ = f.runMaintenance()
	if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Phase != api.HelmMaintenancePhaseBlocked || status.Reason != "MaintenanceWriterUnconfirmed" {
		t.Fatalf("the replica did not block the handoff: %+v", status)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	if f.h.applies != 1 {
		t.Fatalf("the Operator applied its release %d times", f.h.applies)
	}
}

func TestHelmMaintenanceKeepsTheStartupBlockOfAGrantedHandoffWithoutItsRecord(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	object, _, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if err != nil || object == nil {
		t.Fatal("no record", err)
	}
	if err := f.kube.Delete(f.ctx, object, client.Preconditions{UID: &object.UID, ResourceVersion: &object.ResourceVersion}); err != nil {
		t.Fatal(err)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	// The evidence of the grant stays across retries.
	for pass := range 3 {
		handled, _ := f.runMaintenance()
		if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceCheckpointLost" || status.Revision != 1 ||
			!f.marked() || f.h.applies != 0 {
			t.Fatalf("pass %d withdrew a granted handoff without its record: handled %v, status %+v, applies %d", pass, handled, status, f.h.applies)
		}
		f.observeStopped()
	}
}

func TestHelmMaintenanceWithdrawalWaitsForWriterIntent(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance.ExpectedRevision = 2 })
	for range 6 {
		_, _ = f.runMaintenance()
		if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Reason == "MaintenanceRevisionChanged" {
			break
		}
		f.observeStopped()
	}
	f.observeStopped()
	labels := map[string]string{"app": "writer"}
	template := corev1.PodTemplateSpec{ObjectMeta: metav1.ObjectMeta{Labels: labels},
		Spec: corev1.PodSpec{RestartPolicy: corev1.RestartPolicyNever, Containers: []corev1.Container{{Name: "writer", Image: "example.com/writer:1"}}}}
	// A child ReplicaSet that has not yet observed the scale-down of its Deployment.
	child := &appsv1.ReplicaSet{ObjectMeta: metav1.ObjectMeta{Name: "writer", Namespace: f.target.Namespace.Name},
		Spec: appsv1.ReplicaSetSpec{Replicas: ptr.To[int32](1), Selector: &metav1.LabelSelector{MatchLabels: labels}, Template: template}}
	// A suspended Job that never started does not hold the withdrawal up.
	suspended := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: "suspended", Namespace: f.target.Namespace.Name},
		Spec: batchv1.JobSpec{Suspend: ptr.To(true), Template: template}}
	f.seed(child)
	f.seed(suspended)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	handled, _ := f.runMaintenance()
	if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceStopUnconfirmed" || !f.marked() {
		t.Fatalf("a ReplicaSet that requests a replica did not keep the startup block: handled %v, status %+v", handled, status)
	}
	if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(child), child); err != nil {
		t.Fatal(err)
	}
	child.Spec.Replicas = ptr.To[int32](0)
	if err := f.kube.Update(f.ctx, child); err != nil {
		t.Fatal(err)
	}
	child.Status = appsv1.ReplicaSetStatus{ObservedGeneration: child.Generation}
	if err := f.kube.Status().Update(f.ctx, child); err != nil {
		t.Fatal(err)
	}
	if handled, err := f.runMaintenance(); handled || err != nil || f.marked() || f.agentCurrent().Status.HelmMaintenance != nil {
		t.Fatalf("the withdrawal did not end once the writers stopped: handled %v, error %v", handled, err)
	}
}

// The restoration applied the stopped release, but its reply was lost, and the
// Operator was updated before the next pass: the newer Operator renders other
// values. The handoff checks the release against its attempt, reaches Released
// without a second apply, and resumes.
func TestHelmMaintenanceVerifiesItsAttemptAfterAnOperatorUpdate(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.h.lostReply = true
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	for range 6 {
		_, _ = f.runMaintenance()
		if f.h.applies > 0 {
			break
		}
		f.observeStopped()
	}
	if status := f.agentCurrent().Status.HelmMaintenance; f.h.applies != 1 || status == nil || status.Reason != "MaintenanceApplyUnconfirmed" {
		t.Fatalf("the restoration did not apply with a lost reply: applies %d, status %+v", f.h.applies, status)
	}
	f.h.lostReply = false
	// The newer Operator renders the host of the Agent from another domain.
	f.r.Runtime.DomainSuffix = "updated.example.com"
	f.reach(api.HelmMaintenancePhaseReleased)
	if f.h.applies != 1 {
		t.Fatalf("the Operator applied its release %d times", f.h.applies)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
	if handled, err := f.runMaintenance(); err != nil || handled {
		t.Fatalf("the handoff did not resume after the Operator update: handled %v, error %v, status %+v", handled, err, f.agentCurrent().Status.HelmMaintenance)
	}
}

// A live ConfigMap of a Released handoff no longer matches its release, so a
// second request stops at its check of that handoff. Withdrawing the second
// request keeps the record and the startup block of the first one.
func TestHelmMaintenanceWithdrawalKeepsAnUnverifiedReleasedHandoff(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	config := &corev1.ConfigMap{}
	for _, ref := range f.target.Resources {
		if ref.APIVersion == "v1" && ref.Kind == "ConfigMap" {
			if err := f.kube.Get(f.ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, config); err != nil {
				t.Fatal(err)
			}
			if len(config.Data) > 0 {
				break
			}
		}
	}
	drifted := false
	for key := range config.Data {
		config.Data[key] += "-drift"
		drifted = true
		break
	}
	if !drifted {
		t.Fatal("the runtime fixture has no bound ConfigMap with data")
	}
	if err := f.kube.Update(f.ctx, config); err != nil {
		t.Fatal(err)
	}
	f.updateAgent(func(a *api.Agent) {
		a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-request-two", ExpectedRevision: int64(f.h.current.Version)}
	})
	_, _ = f.runMaintenance()
	if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Reason != "MaintenancePreviousReleaseUnconfirmed" {
		t.Fatalf("the second request did not stop at the check of the first handoff: %+v", status)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	for pass := range 3 {
		handled, _ := f.runMaintenance()
		_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
		if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenancePreviousReleaseUnconfirmed" ||
			err != nil || record == nil || record.Phase != api.HelmMaintenancePhaseReleased || !f.marked() {
			t.Fatalf("pass %d removed the fence of an unverified Released handoff: handled %v, status %+v, record %+v %v", pass, handled, status, record, err)
		}
		f.observeStopped()
	}
}

// A workload that the Agent does not own requests replicas, and the stop meets
// it before an owned workload that runs. The withdrawal stops the owned one in
// the same pass, leaves the foreign one as it is, and keeps the startup block.
func TestHelmMaintenanceWithdrawalStopsEveryOwnedWorkload(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance.ExpectedRevision = 2 })
	for range 6 {
		_, _ = f.runMaintenance()
		if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Reason == "MaintenanceRevisionChanged" {
			break
		}
		f.observeStopped()
	}
	namespace := f.target.Namespace.Name
	template := func(app string) corev1.PodTemplateSpec {
		return corev1.PodTemplateSpec{ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"app": app}},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: app, Image: "example.com/" + app + ":1"}}}}
	}
	// The stop lists StatefulSets before Deployments.
	foreign := &appsv1.StatefulSet{ObjectMeta: metav1.ObjectMeta{Name: "foreign", Namespace: namespace},
		Spec: appsv1.StatefulSetSpec{Replicas: ptr.To[int32](1), Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"app": "foreign"}},
			Template: template("foreign")}}
	owned := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "owned", Namespace: namespace,
		Labels:      map[string]string{"app.kubernetes.io/managed-by": "Helm"},
		Annotations: map[string]string{"meta.helm.sh/release-name": helmReleaseName(f.agentName), "meta.helm.sh/release-namespace": namespace}},
		Spec: appsv1.DeploymentSpec{Replicas: ptr.To[int32](1), Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"app": "owned"}},
			Template: template("owned")}}
	f.seed(foreign)
	f.seed(owned)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	handled, _ := f.runMaintenance()
	if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceStopUnconfirmed" || !f.marked() {
		t.Fatalf("the withdrawal did not keep the startup block: handled %v, status %+v", handled, status)
	}
	if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(owned), owned); err != nil || owned.Spec.Replicas == nil || *owned.Spec.Replicas != 0 {
		t.Fatal("the withdrawal did not stop an owned workload after a foreign one", err)
	}
	if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(foreign), foreign); err != nil || foreign.Spec.Replicas == nil || *foreign.Spec.Replicas != 1 {
		t.Fatal("the withdrawal scaled a workload that the Agent does not own", err)
	}
}

// The request stopped before the Operator recorded it, so no maintenance stop
// blocked the Agent's Gateway key. The withdrawal blocks the key before it
// ends, and a Gateway error does not hold up the stop of the workloads.
func TestHelmMaintenanceWithdrawalBlocksTheGatewayKey(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.r.Runtime.CetiAdmin = nil
	_, _ = f.runMaintenance()
	if f.gateway.keys[f.token].Blocked {
		t.Fatal("the request blocked the key before the Operator recorded it")
	}
	// The workload still runs.
	key := client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}
	workload := &appsv1.StatefulSet{}
	if err := f.kube.Get(f.ctx, key, workload); err != nil {
		t.Fatal(err)
	}
	workload.Spec.Replicas = ptr.To[int32](1)
	if err := f.kube.Update(f.ctx, workload); err != nil {
		t.Fatal(err)
	}
	f.gateway.getErr = errors.New("synthetic Gateway outage")
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	for pass := range 2 {
		handled, _ := f.runMaintenance()
		if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceStopUnconfirmed" {
			t.Fatalf("pass %d ended the withdrawal without blocking the Gateway key: handled %v, status %+v", pass, handled, status)
		}
		f.observeStopped()
	}
	if err := f.kube.Get(f.ctx, key, workload); err != nil || workload.Spec.Replicas == nil || *workload.Spec.Replicas != 0 {
		t.Fatal("a Gateway error held up the stop of the workload", err)
	}
	f.gateway.getErr = nil
	withdrawn := false
	for range 4 {
		f.observeStopped()
		if handled, err := f.runMaintenance(); err == nil && !handled {
			withdrawn = true
			break
		}
	}
	if !withdrawn || !f.gateway.keys[f.token].Blocked {
		t.Fatalf("the withdrawal did not end with the key blocked: withdrawn %v, status %+v", withdrawn, f.agentCurrent().Status.HelmMaintenance)
	}
}

// A replica that appeared in Held turned the status to Blocked, and the record
// of the handoff is then lost while the request is still present. A retry does
// not record the request again, so that clearing it cannot withdraw the granted
// handoff without its release.
func TestHelmMaintenanceKeepsTheGrantOfABlockedHandoffWithoutItsRecord(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	workload := &appsv1.StatefulSet{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}, workload); err != nil {
		t.Fatal(err)
	}
	workload.Status = appsv1.StatefulSetStatus{Replicas: 1}
	if err := f.kube.Status().Update(f.ctx, workload); err != nil {
		t.Fatal(err)
	}
	_, _ = f.runMaintenance()
	if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Phase != api.HelmMaintenancePhaseBlocked || status.Revision < 1 {
		t.Fatalf("the replica did not block the handoff with its revision: %+v", status)
	}
	object, _, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if err != nil || object == nil {
		t.Fatal("no record", err)
	}
	if err := f.kube.Delete(f.ctx, object, client.Preconditions{UID: &object.UID, ResourceVersion: &object.ResourceVersion}); err != nil {
		t.Fatal(err)
	}
	for _, cleared := range []bool{false, true} {
		if cleared {
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
		}
		for pass := range 2 {
			handled, _ := f.runMaintenance()
			_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
			if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceCheckpointLost" ||
				err != nil || record != nil || !f.marked() || f.h.applies != 0 {
				t.Fatalf("cleared %v, pass %d: the retry replaced the lost grant: status %+v, record %+v %v", cleared, pass, status, record, err)
			}
			f.observeStopped()
		}
	}
}

// An earlier handoff resumed and left its Resumed record. A new request on the
// running Agent stops before it replaces that record. Clearing the new request
// withdraws it with the checks of the writers instead of completing the
// earlier resume. Once the completed resume cleared the status, the new
// request may also reuse the ID of the earlier one, at a later generation.
func TestHelmMaintenanceWithdrawsARequestAfterAResumedHandoff(t *testing.T) {
	for _, test := range []struct{ name, requestID string }{
		{"another ID", "maintenance-request-two"},
		{"the ID of the resumed handoff", "maintenance-request-one"},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.reach(api.HelmMaintenancePhaseHeld)
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			f.reach(api.HelmMaintenancePhaseReleased)
			f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
			if handled, err := f.runMaintenance(); err != nil || handled {
				t.Fatal("the handoff did not resume", handled, err)
			}
			// The ordinary reconciliation runs the Agent again.
			key := client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}
			workload := &appsv1.StatefulSet{}
			if err := f.kube.Get(f.ctx, key, workload); err != nil {
				t.Fatal(err)
			}
			workload.Spec.Replicas = ptr.To[int32](1)
			if err := f.kube.Update(f.ctx, workload); err != nil {
				t.Fatal(err)
			}
			f.r.Runtime.CetiAdmin = nil
			f.updateAgent(func(a *api.Agent) {
				a.Spec.Suspended = true
				a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: test.requestID, ExpectedRevision: int64(f.h.current.Version)}
			})
			_, _ = f.runMaintenance()
			_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
			if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.RequestID != test.requestID || err != nil || record == nil || !record.Resumed {
				t.Fatalf("the new request did not stop before it replaced the Resumed record: status %+v, record %+v %v", status, record, err)
			}
			// The upgrade of the ordinary reconciliation after the resume has not
			// finished. The record of the handoff does not show it.
			f.h.quiescenceErr = errors.New("synthetic unfinished upgrade of the ordinary reconciliation")
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			handled, _ := f.runMaintenance()
			if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceStopUnconfirmed" {
				t.Fatalf("clearing the new request completed the earlier resume while the Agent ran: handled %v, status %+v", handled, status)
			}
			if err := f.kube.Get(f.ctx, key, workload); err != nil || workload.Spec.Replicas == nil || *workload.Spec.Replicas != 0 {
				t.Fatal("the withdrawal did not stop the workload", err)
			}
			f.observeStopped()
			handled, _ = f.runMaintenance()
			if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceWriterUnconfirmed" {
				t.Fatalf("the withdrawal ended before the prior writer finished: handled %v, status %+v", handled, status)
			}
			f.h.quiescenceErr = nil
			withdrawn := false
			for range 4 {
				f.observeStopped()
				if handled, err := f.runMaintenance(); err == nil && !handled {
					withdrawn = true
					break
				}
			}
			if !withdrawn || f.agentCurrent().Status.HelmMaintenance != nil {
				t.Fatalf("the withdrawal did not end once the workload stopped: %+v", f.agentCurrent().Status.HelmMaintenance)
			}
		})
	}
}

// The Operator saved the Held record and stopped before it published Held, so
// the status still shows the request Blocked without a revision. CetiAdmin got
// no grant, and clearing the request withdraws it instead of restoring the
// release.
func TestHelmMaintenanceWithdrawsAHeldRecordWhoseGrantWasNotPublished(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	agent := f.agentCurrent()
	agent.Status.HelmMaintenance = &api.HelmMaintenanceStatus{RequestID: agent.Spec.Helm.Maintenance.RequestID, ObservedGeneration: agent.Generation,
		Phase: api.HelmMaintenancePhaseBlocked, Reason: "MaintenanceWriterUnconfirmed", Message: "MaintenanceWriterUnconfirmed"}
	if err := f.kube.Status().Update(f.ctx, agent); err != nil {
		t.Fatal(err)
	}
	if _, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent()); err != nil || record == nil || record.Phase != api.HelmMaintenancePhaseHeld ||
		cetiadmin.MaintenanceHeld(f.agentCurrent()) {
		t.Fatalf("the fixture has no unpublished Held record: %+v %v", record, err)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	withdrawn := false
	for range 4 {
		if handled, err := f.runMaintenance(); err == nil && !handled {
			withdrawn = true
			break
		}
		f.observeStopped()
	}
	_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if !withdrawn || f.h.applies != 0 || f.marked() || err != nil || record != nil || f.agentCurrent().Status.HelmMaintenance != nil {
		t.Fatalf("a grant that the status never showed was released: withdrawn %v, applies %d, record %+v %v, status %+v",
			withdrawn, f.h.applies, record, err, f.agentCurrent().Status.HelmMaintenance)
	}
}

// The resume of a Released handoff meets an outage of the AI Gateway, which
// blocks the status. The same resume retries its checks once the Gateway is
// back, without another release.
func TestHelmMaintenanceResumeRetriesItsChecks(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	f.gateway.getErr = errors.New("synthetic Gateway outage")
	f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
	handled, _ := f.runMaintenance()
	if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Phase != api.HelmMaintenancePhaseBlocked ||
		status.Reason != "MaintenanceResumeBlocked" || !f.marked() {
		t.Fatalf("the resume did not wait for the Gateway: handled %v, status %+v", handled, status)
	}
	f.gateway.getErr = nil
	if handled, err := f.runMaintenance(); err != nil || handled || f.marked() || f.h.applies != 1 || f.agentCurrent().Status.HelmMaintenance != nil {
		t.Fatalf("the same resume did not retry its checks: handled %v, error %v, status %+v, applies %d",
			handled, err, f.agentCurrent().Status.HelmMaintenance, f.h.applies)
	}
	// The record of the resumed handoff keeps the format of earlier Operators.
	object, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if err != nil || record == nil || !record.Resumed || strings.Contains(object.Data[maintenanceRecordKey], "resumeGeneration") {
		t.Fatalf("the resumed record kept its acknowledgement: %+v %v", record, err)
	}
}

// The Custom context of the platform changes while a Custom handoff is Held.
// Only the ordinary reconciliation creates the snapshot of the new context, so
// the restoration keeps the snapshot that the held release binds.
func TestHelmMaintenanceCustomRestoresTheContextOfItsHeldRelease(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeCustom)
	held := maintenanceCustomContextOf(t, f.h.current.Config)
	f.reach(api.HelmMaintenancePhaseHeld)
	config := f.r.Runtime.CustomBindings.(*KubernetesCustomBindings).config
	config.Context = map[string]string{"AGENTS.md": "changed operator context", "skills/cetirun-memory/SKILL.md": "synthetic memory instructions",
		"skills/example/SKILL.md": "an added context file"}
	f.r.Runtime.CustomBindings = NewKubernetesCustomBindings(f.r.Runtime, config)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	if applied := maintenanceCustomContextOf(t, f.h.appliedValues); f.h.applies != 1 || applied.Name != held.Name || applied.UID != held.UID ||
		!reflect.DeepEqual(applied.Files, held.Files) {
		t.Fatalf("the restoration did not keep the context of its held release: %+v, held %+v", applied, held)
	}
}

func maintenanceCustomContextOf(t *testing.T, values map[string]any) runtimebindings.Context {
	t.Helper()
	plan, _ := values["runtime"].(map[string]any)
	raw, err := json.Marshal(plan["bindings"])
	var bindings runtimebindings.Custom
	if err != nil || json.Unmarshal(raw, &bindings) != nil || bindings.Context.Name == "" {
		t.Fatalf("the release binds no Custom context: %v", err)
	}
	return bindings.Context
}

// A request stopped before the Operator recorded it, and the namespace of the
// Agent no longer shows that it belongs to the Agent, as after it was created
// again under the same name. The withdrawal changes nothing until it does.
func TestHelmMaintenanceWithdrawalNeedsTheNamespaceOfTheAgent(t *testing.T) {
	for _, kind := range []api.AgentType{api.AgentTypeHermes, api.AgentTypeCustom} {
		t.Run(string(kind), func(t *testing.T) {
			f := newMaintenanceFixture(t, kind)
			f.r.Runtime.CetiAdmin = nil
			_, _ = f.runMaintenance()
			key := client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}
			workload := &appsv1.StatefulSet{}
			if err := f.kube.Get(f.ctx, key, workload); err != nil || workload.Spec.Replicas == nil || *workload.Spec.Replicas == 0 {
				t.Fatal("the fixture does not run its workload", err)
			}
			namespace := &corev1.Namespace{}
			if err := f.kube.Get(f.ctx, client.ObjectKey{Name: f.target.Namespace.Name}, namespace); err != nil {
				t.Fatal(err)
			}
			owned := namespace.DeepCopy()
			namespace.OwnerReferences = nil
			delete(namespace.Annotations, customAgentUID)
			if err := f.kube.Update(f.ctx, namespace); err != nil {
				t.Fatal(err)
			}
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			for pass := range 2 {
				handled, _ := f.runMaintenance()
				if status := f.agentCurrent().Status.HelmMaintenance; !handled || status == nil || status.Reason != "MaintenanceNamespaceUnavailable" {
					t.Fatalf("pass %d withdrew in a namespace that the Agent does not own: handled %v, status %+v", pass, handled, status)
				}
			}
			if err := f.kube.Get(f.ctx, key, workload); err != nil || workload.Spec.Replicas == nil || *workload.Spec.Replicas == 0 ||
				f.gateway.keys[f.token].Blocked {
				t.Fatal("the withdrawal changed the workload or the key without the namespace of the Agent", err)
			}
			if err := f.kube.Get(f.ctx, client.ObjectKey{Name: f.target.Namespace.Name}, namespace); err != nil {
				t.Fatal(err)
			}
			namespace.OwnerReferences, namespace.Annotations = owned.OwnerReferences, owned.Annotations
			if err := f.kube.Update(f.ctx, namespace); err != nil {
				t.Fatal(err)
			}
			withdrawn := false
			for range 4 {
				if handled, err := f.runMaintenance(); err == nil && !handled {
					withdrawn = true
					break
				}
				f.observeStopped()
			}
			if err := f.kube.Get(f.ctx, key, workload); !withdrawn || err != nil || workload.Spec.Replicas == nil || *workload.Spec.Replicas != 0 {
				t.Fatalf("the withdrawal did not end once the namespace belonged to the Agent: %+v %v", f.agentCurrent().Status.HelmMaintenance, err)
			}
		})
	}
}

// The first read of the record after a resume fails. The Released status of
// the handoff stays, so that the resume proceeds once reads recover.
func TestHelmMaintenanceResumeSurvivesAFailedReadOfItsRecord(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	object, _, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if err != nil || object == nil {
		t.Fatal("no record", err)
	}
	saved := object.Data[maintenanceRecordKey]
	object.Data[maintenanceRecordKey] = "{"
	if err := f.kube.Update(f.ctx, object); err != nil {
		t.Fatal(err)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
	if handled, err := f.runMaintenance(); !handled || err == nil {
		t.Fatalf("the resume went on without its record: handled %v, error %v", handled, err)
	}
	if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Phase != api.HelmMaintenancePhaseReleased {
		t.Fatalf("a failed read replaced the Released status of the resume: %+v", status)
	}
	if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(object), object); err != nil {
		t.Fatal(err)
	}
	object.Data[maintenanceRecordKey] = saved
	if err := f.kube.Update(f.ctx, object); err != nil {
		t.Fatal(err)
	}
	if handled, err := f.runMaintenance(); err != nil || handled || f.marked() || f.agentCurrent().Status.HelmMaintenance != nil {
		t.Fatalf("the resume did not proceed once the record was readable: handled %v, error %v, status %+v",
			handled, err, f.agentCurrent().Status.HelmMaintenance)
	}
}

// The resume removed its markers, and an ordinary change of the spec came
// before the Operator cleared the status. The running Agent completes the
// resumed handoff all the same.
func TestHelmMaintenanceCompletesAResumeAfterAnOrdinaryChange(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	released := f.agentCurrent().Status.HelmMaintenance.DeepCopy()
	f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
	if handled, err := f.runMaintenance(); err != nil || handled || f.marked() {
		t.Fatal("the handoff did not resume", handled, err)
	}
	// The status that the resume cleared is back, as if its write had failed.
	agent := f.agentCurrent()
	agent.Status.HelmMaintenance = released
	if err := f.kube.Status().Update(f.ctx, agent); err != nil {
		t.Fatal(err)
	}
	f.updateAgent(func(a *api.Agent) {
		if a.Annotations == nil {
			a.Annotations = map[string]string{}
		}
		a.Annotations["example.com/ordinary-change"] = "true"
	})
	if handled, err := f.runMaintenance(); err != nil || handled || f.agentCurrent().Status.HelmMaintenance != nil {
		t.Fatalf("an ordinary change kept a resumed handoff open: handled %v, error %v, status %+v",
			handled, err, f.agentCurrent().Status.HelmMaintenance)
	}
}

// The resume removed its markers, and the Agent was paused before the
// Operator cleared the status. No request came, so the resumed handoff
// completes and keeps its record, the proof that its release completed.
func TestHelmMaintenanceCompletesAResumeAfterAPause(t *testing.T) {
	for _, test := range []struct {
		name    string
		blocked bool
	}{
		{"its Released status", false},
		{"the status of a check of its resume that failed once", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.reach(api.HelmMaintenancePhaseHeld)
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			f.reach(api.HelmMaintenancePhaseReleased)
			left := f.agentCurrent().Status.HelmMaintenance.DeepCopy()
			f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
			if test.blocked {
				left.Phase, left.Reason, left.Message, left.ObservedGeneration =
					api.HelmMaintenancePhaseBlocked, "MaintenanceResumeBlocked", "MaintenanceResumeBlocked", f.agentCurrent().Generation
			}
			if handled, err := f.runMaintenance(); err != nil || handled || f.marked() {
				t.Fatal("the handoff did not resume", handled, err)
			}
			// The status that the resume cleared is back, as if its write had failed.
			agent := f.agentCurrent()
			agent.Status.HelmMaintenance = left
			if err := f.kube.Status().Update(f.ctx, agent); err != nil {
				t.Fatal(err)
			}
			f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = true })
			handled, err := f.runMaintenance()
			_, record, readErr := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
			if err != nil || handled || f.agentCurrent().Status.HelmMaintenance != nil || readErr != nil || record == nil || !record.Resumed {
				t.Fatalf("a pause after the resume did not complete the resumed handoff with its record: handled %v, error %v, status %+v, record %+v %v",
					handled, err, f.agentCurrent().Status.HelmMaintenance, record, readErr)
			}
		})
	}
}

// A later request reuses the ID of a resumed handoff while the Released status
// of that handoff is still there, so its Blocked status keeps the revision of
// the handoff. The withdrawal of that request deletes the record of the
// resumed handoff only once the status is clear: an Operator that stops
// before the status is clear finds the record again, not a lost checkpoint.
func TestHelmMaintenanceKeepsAResumedRecordUntilItsStatusIsClear(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	released := f.agentCurrent().Status.HelmMaintenance.DeepCopy()
	f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
	if handled, err := f.runMaintenance(); err != nil || handled || f.marked() {
		t.Fatal("the handoff did not resume", handled, err)
	}
	agent := f.agentCurrent()
	agent.Status.HelmMaintenance = released
	if err := f.kube.Status().Update(f.ctx, agent); err != nil {
		t.Fatal(err)
	}
	f.r.Runtime.CetiAdmin = nil
	f.updateAgent(func(a *api.Agent) {
		a.Spec.Suspended = true
		a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: released.RequestID, ExpectedRevision: int64(f.h.current.Version)}
	})
	_, _ = f.runMaintenance()
	if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Phase != api.HelmMaintenancePhaseBlocked || status.Revision == 0 {
		t.Fatalf("the later request did not keep the revision of the handoff: %+v", status)
	}
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	// The write that clears the status fails once.
	failed := false
	f.r.Runtime.Client = interceptor.NewClient(f.kube.(client.WithWatch), interceptor.Funcs{
		SubResourcePatch: func(ctx context.Context, c client.Client, subResource string, object client.Object, patch client.Patch, options ...client.SubResourcePatchOption) error {
			if agent, ok := object.(*api.Agent); ok && agent.Status.HelmMaintenance == nil && !failed {
				failed = true
				return errors.New("synthetic failure of the write that clears the status")
			}
			return c.SubResource(subResource).Patch(ctx, object, patch, options...)
		},
	})
	for range 6 {
		_, _ = f.runMaintenance()
		f.observeStopped()
		if failed {
			break
		}
	}
	_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if status := f.agentCurrent().Status.HelmMaintenance; !failed || err != nil || record == nil || !record.Resumed || status == nil {
		t.Fatalf("the record of the resumed handoff went before its status: status %+v, record %+v %v", status, record, err)
	}
	for range 4 {
		if status := f.agentCurrent().Status.HelmMaintenance; status != nil && status.Reason == "MaintenanceCheckpointLost" {
			t.Fatalf("the withdrawal lost the record of the resumed handoff: %+v", status)
		}
		_, _ = f.runMaintenance()
		f.observeStopped()
	}
	_, record, err = f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if status := f.agentCurrent().Status.HelmMaintenance; status != nil || err != nil || record != nil {
		t.Fatalf("the withdrawal did not end: status %+v, record %+v %v", status, record, err)
	}
}

// resumeLeavingItsStatus resumes a released handoff and brings back the
// status that the resume cleared, as if that write had failed.
func (f *maintenanceFixture) resumeLeavingItsStatus() *api.HelmMaintenanceStatus {
	f.t.Helper()
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	released := f.agentCurrent().Status.HelmMaintenance.DeepCopy()
	f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
	if handled, err := f.runMaintenance(); err != nil || handled || f.marked() {
		f.t.Fatal("the handoff did not resume", handled, err)
	}
	agent := f.agentCurrent()
	agent.Status.HelmMaintenance = released
	if err := f.kube.Status().Update(f.ctx, agent); err != nil {
		f.t.Fatal(err)
	}
	return released
}

// changeSpec stands for an ordinary change of the spec of the Agent, for
// example of its model: the fixture counts each update of the Agent as a new
// generation.
func (f *maintenanceFixture) changeSpec() {
	f.t.Helper()
	f.updateAgent(func(a *api.Agent) {
		if a.Annotations == nil {
			a.Annotations = map[string]string{}
		}
		a.Annotations["example.com/ordinary-change"] = fmt.Sprint(a.Generation)
	})
}

// After the resume removed its markers and before the Operator cleared the
// status, the spec of the Agent changed, and a read failed once. The status
// keeps the request and the generation of the resumed handoff, so that the
// next pass completes it.
func TestHelmMaintenanceCompletesAResumeAfterAFailedRead(t *testing.T) {
	for _, read := range []string{"record", "namespace"} {
		t.Run(read, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			released := f.resumeLeavingItsStatus()
			f.changeSpec()
			var restore func()
			switch read {
			case "record":
				object, _, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
				if err != nil || object == nil {
					t.Fatal("no record", err)
				}
				saved := object.Data[maintenanceRecordKey]
				object.Data[maintenanceRecordKey] = "{"
				if err := f.kube.Update(f.ctx, object); err != nil {
					t.Fatal(err)
				}
				restore = func() {
					if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(object), object); err != nil {
						t.Fatal(err)
					}
					object.Data[maintenanceRecordKey] = saved
					if err := f.kube.Update(f.ctx, object); err != nil {
						t.Fatal(err)
					}
				}
			case "namespace":
				f.getError = func(key client.ObjectKey, object client.Object) error {
					if _, ok := object.(*corev1.Namespace); ok && key.Name == f.target.Namespace.Name {
						return errors.New("synthetic failure of a read of the namespace")
					}
					return nil
				}
				restore = func() { f.getError = nil }
			}
			if _, err := f.runMaintenance(); err == nil {
				t.Fatal("the pass went on without its read")
			}
			if status := f.agentCurrent().Status.HelmMaintenance; !reflect.DeepEqual(status, released) {
				t.Fatalf("a failed read replaced the status of the resumed handoff: %+v", status)
			}
			restore()
			if handled, err := f.runMaintenance(); err != nil || handled || f.agentCurrent().Status.HelmMaintenance != nil {
				t.Fatalf("the resumed handoff did not complete once the read succeeded: handled %v, error %v, status %+v",
					handled, err, f.agentCurrent().Status.HelmMaintenance)
			}
		})
	}
}

// The resume recorded itself and stopped before it removed its markers, and
// the spec of the Agent changed before the next pass. The markers of the
// handoff go, and the resumed handoff completes.
func TestHelmMaintenanceRemovesTheMarkersThatAResumeLeft(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.resumeLeavingItsStatus()
	_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if err != nil || record == nil || !record.Resumed {
		t.Fatal("no resumed record", err)
	}
	// The markers of the handoff, as the resume left them.
	namespace := &corev1.Namespace{}
	if err := f.kube.Get(f.ctx, client.ObjectKey{Name: f.target.Namespace.Name}, namespace); err != nil {
		t.Fatal(err)
	}
	if namespace.Labels == nil {
		namespace.Labels = map[string]string{}
	}
	if namespace.Annotations == nil {
		namespace.Annotations = map[string]string{}
	}
	namespace.Labels[maintenanceCoverageLabel] = maintenanceCoverageValue
	namespace.Annotations[cetiadmin.MaintenanceAgentName] = record.Target.Agent.Name
	namespace.Annotations[cetiadmin.MaintenanceAgentUID] = string(record.Target.Agent.UID)
	namespace.Annotations[cetiadmin.MaintenanceRequestID] = record.Request.RequestID
	if err := f.kube.Update(f.ctx, namespace); err != nil || !f.marked() {
		t.Fatal("the markers of the handoff are not back", err)
	}
	f.changeSpec()
	if handled, err := f.runMaintenance(); err != nil || handled || f.marked() || f.agentCurrent().Status.HelmMaintenance != nil {
		t.Fatalf("the markers that the resume left kept the handoff open: handled %v, error %v, status %+v",
			handled, err, f.agentCurrent().Status.HelmMaintenance)
	}
}

// A completed resume keeps the record of its handoff, and so does a
// withdrawal that stopped after it cleared the status. A later request with
// the ID of that handoff, which admission allows once the status is clear,
// starts a new handoff, which stops the running Agent.
func TestHelmMaintenanceStartsAnotherHandoffWithTheIDOfAResumedOne(t *testing.T) {
	for _, test := range []struct {
		name     string
		withdraw bool
	}{
		{"after a completed resume", false},
		{"after a withdrawal that stopped before it deleted the record", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.reach(api.HelmMaintenancePhaseHeld)
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			f.reach(api.HelmMaintenancePhaseReleased)
			id := f.agentCurrent().Status.HelmMaintenance.RequestID
			f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
			if handled, err := f.runMaintenance(); err != nil || handled || f.agentCurrent().Status.HelmMaintenance != nil {
				t.Fatal("the handoff did not resume", handled, err)
			}
			if _, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent()); err != nil || record == nil || !record.Resumed {
				t.Fatal("the completed resume did not keep its record", err)
			}
			key := client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}
			workload := &appsv1.StatefulSet{}
			// The ordinary reconciliation runs the Agent again.
			run := func() {
				t.Helper()
				if err := f.kube.Get(f.ctx, key, workload); err != nil {
					t.Fatal(err)
				}
				workload.Spec.Replicas = ptr.To[int32](1)
				if err := f.kube.Update(f.ctx, workload); err != nil {
					t.Fatal(err)
				}
			}
			run()
			if test.withdraw {
				// A request of another ID is blocked before it replaces the
				// record, and its withdrawal stops after it cleared the status.
				cetiAdmin := f.r.Runtime.CetiAdmin
				f.r.Runtime.CetiAdmin = nil
				f.updateAgent(func(a *api.Agent) {
					a.Spec.Suspended = true
					a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-request-two", ExpectedRevision: int64(f.h.current.Version)}
				})
				_, _ = f.runMaintenance()
				f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
				f.before = func(verb string, object client.Object) error {
					if _, record := object.(*corev1.ConfigMap); record && verb == "delete" {
						return errors.New("synthetic stop before the record is deleted")
					}
					return nil
				}
				for range 6 {
					_, _ = f.runMaintenance()
					f.observeStopped()
					if f.agentCurrent().Status.HelmMaintenance == nil {
						break
					}
				}
				f.before, f.r.Runtime.CetiAdmin = nil, cetiAdmin
				_, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
				if status := f.agentCurrent().Status.HelmMaintenance; status != nil || err != nil || record == nil || !record.Resumed {
					t.Fatalf("the withdrawal did not stop between the status and the record: status %+v, record %+v %v", status, record, err)
				}
				// The Agent resumes as an ordinary Agent and runs again.
				f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
				if handled, err := f.runMaintenance(); err != nil || handled {
					t.Fatal("the record held up the ordinary reconciliation", handled, err)
				}
				run()
			}
			f.updateAgent(func(a *api.Agent) {
				a.Spec.Suspended = true
				a.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: id, ExpectedRevision: int64(f.h.current.Version)}
			})
			f.reach(api.HelmMaintenancePhaseHeld)
			if err := f.kube.Get(f.ctx, key, workload); err != nil || workload.Spec.Replicas == nil || *workload.Spec.Replicas != 0 {
				t.Fatal("the new handoff did not stop the workload", err)
			}
		})
	}
}

// A policy holds the Agent, a target that takes no maintenance, while its
// handoff resumes. The resume is recorded, and the resumed handoff ends, all
// the same: the Blocked status of the protection would otherwise carry a
// later generation, or replace the Released status that the resume needs.
func TestHelmMaintenanceEndsTheResumeOfAProtectedTarget(t *testing.T) {
	protect := func(f *maintenanceFixture, policy *api.PolicyStatus) {
		f.t.Helper()
		agent := f.agentCurrent()
		agent.Status.Policy = policy
		if err := f.kube.Status().Update(f.ctx, agent); err != nil {
			f.t.Fatal(err)
		}
	}
	t.Run("after the resume removed its markers", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.resumeLeavingItsStatus()
		f.changeSpec()
		protect(f, &api.PolicyStatus{})
		if handled, err := f.runMaintenance(); err != nil || handled || f.agentCurrent().Status.HelmMaintenance != nil {
			t.Fatalf("a protection kept a resumed handoff open: handled %v, error %v, status %+v",
				handled, err, f.agentCurrent().Status.HelmMaintenance)
		}
	})
	t.Run("when the resume starts", func(t *testing.T) {
		f := newMaintenanceFixture(t, api.AgentTypeHermes)
		f.reach(api.HelmMaintenancePhaseHeld)
		f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
		f.reach(api.HelmMaintenancePhaseReleased)
		f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
		protect(f, &api.PolicyStatus{})
		if handled, _ := f.runMaintenance(); !handled || !f.marked() {
			t.Fatal("the handoff of a protected target resumed")
		}
		if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Reason != "MaintenanceTargetProtected" {
			t.Fatalf("the protection did not block the handoff: %+v", status)
		}
		protect(f, nil)
		if handled, err := f.runMaintenance(); err != nil || handled || f.marked() || f.agentCurrent().Status.HelmMaintenance != nil {
			t.Fatalf("the resume did not go on once the protection ended: handled %v, error %v, status %+v",
				handled, err, f.agentCurrent().Status.HelmMaintenance)
		}
	})
}

func TestHelmMaintenanceKeepsAHandoffAcrossAnOperatorUpdate(t *testing.T) {
	for _, operator := range []string{"current", "earlier"} {
		t.Run(operator, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.reach(api.HelmMaintenancePhaseHeld)
			if operator == "earlier" {
				// An earlier Operator also hashed its platform settings.
				object, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
				if err != nil || record == nil || !strings.HasPrefix(record.IntentHash, maintenanceAgentIntent) {
					t.Fatalf("the handoff did not record the Agent's intent: %+v %v", record, err)
				}
				if record.IntentHash, err = f.r.Runtime.maintenanceIntentHash(f.ctx, f.agentCurrent(), "earlier"); err != nil {
					t.Fatal(err)
				}
				if err := f.r.Runtime.saveMaintenance(f.ctx, f.agentCurrent(), object, record); err != nil {
					t.Fatal(err)
				}
				if _, _ = f.runMaintenance(); !cetiadmin.MaintenanceHeld(f.agentCurrent()) {
					t.Fatalf("the record of an earlier Operator did not keep its check: %+v", f.agentCurrent().Status.HelmMaintenance)
				}
			}
			f.r.Runtime.AgentIdentityBrokerURL, f.r.Runtime.ConnectionsMCPAudience = "https://broker.example.com", "api://connections.example.com"
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			if operator == "current" {
				f.reach(api.HelmMaintenancePhaseReleased)
				return
			}
			_, _ = f.runMaintenance()
			if status := f.agentCurrent().Status.HelmMaintenance; status == nil || status.Phase != api.HelmMaintenancePhaseBlocked ||
				status.Reason != "MaintenanceIntentChanged" || f.h.applies != 0 {
				t.Fatalf("the record of an earlier Operator lost its check: %+v, applies %d", status, f.h.applies)
			}
		})
	}
}

func TestHelmMaintenanceRejectsRequestAndConfigurationChanges(t *testing.T) {
	for _, mutation := range []string{"request id", "revision", "spec", "metadata", "early resume"} {
		t.Run(mutation, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.reach(api.HelmMaintenancePhaseHeld)
			f.updateAgent(func(a *api.Agent) {
				switch mutation {
				case "request id":
					a.Spec.Helm.Maintenance.RequestID = "different-request-identity"
				case "revision":
					a.Spec.Helm.Maintenance.ExpectedRevision++
				case "spec":
					a.Spec.Model = "different-model"
				case "metadata":
					if a.Annotations == nil {
						a.Annotations = map[string]string{}
					}
					a.Annotations[api.AnnotationCopilotModels] = "[]"
				case "early resume":
					a.Spec.Suspended = false
					a.Spec.Helm.Maintenance = nil
				}
			})
			_, _ = f.runMaintenance()
			if cetiadmin.MaintenanceHeld(f.agentCurrent()) || f.agentCurrent().Status.HelmMaintenance.Phase != api.HelmMaintenancePhaseBlocked || !f.marked() || f.h.applies != 0 {
				t.Fatal("changed handoff intent was accepted")
			}
		})
	}
}

func TestHelmMaintenanceFinalApplyGuardAndResumeReadback(t *testing.T) {
	for _, boundary := range []string{"before apply", "before resume"} {
		t.Run(boundary, func(t *testing.T) {
			f := newMaintenanceFixture(t, api.AgentTypeHermes)
			f.reach(api.HelmMaintenancePhaseHeld)
			f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
			if boundary == "before apply" {
				f.reach(api.HelmMaintenancePhaseReapplying)
				f.h.beforeApply = func() { f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Version = "0.1.1-changed" }) }
				_, _ = f.runMaintenance()
				if f.h.current.Version != 1 || !f.marked() {
					t.Fatal("changed final intent reached Helm writes")
				}
			} else {
				f.reach(api.HelmMaintenancePhaseReleased)
				set := &appsv1.StatefulSet{}
				if err := f.kube.Get(f.ctx, client.ObjectKey{Name: instanceServiceName(f.agentName), Namespace: f.target.Namespace.Name}, set); err != nil {
					t.Fatal(err)
				}
				set.Spec.Template.Spec.Containers[0].Image = "registry.example.com/foreign:1"
				if err := f.kube.Update(f.ctx, set); err != nil {
					t.Fatal(err)
				}
				f.updateAgent(func(a *api.Agent) { a.Spec.Suspended = false })
				if handled, _ := f.runMaintenance(); !handled || !f.marked() || f.h.applies != 1 {
					t.Fatal("Released status bypassed current API configuration readback")
				}
			}
		})
	}
}

func TestHelmMaintenanceCustomUnknownCompletionIsBlocked(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeCustom)
	agent := f.agentCurrent()
	completion := customCompletion{Version: "v1", AgentName: agent.Name, AgentUID: agent.UID,
		Operation: CustomApplyOperation{ID: "unknown-custom-operation", PlanKey: "unknown-plan", Generation: agent.Generation}, Outcome: CustomApplyUnknown}
	key := f.r.Runtime.completionKey(agent)
	f.seed(&corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: key.Name, Namespace: key.Namespace, OwnerReferences: []metav1.OwnerReference{registryauth.Owner(agent)}},
		Data: map[string]string{"completion": string(mustMaintenanceJSON(t, completion))}})
	for range 2 {
		_, _ = f.runMaintenance()
		f.observeStopped()
	}
	if cetiadmin.MaintenanceHeld(f.agentCurrent()) || !f.marked() || f.h.applies != 0 {
		t.Fatal("unknown Custom lifecycle completion was treated as released storage ownership")
	}
	if _, pending, err := f.r.Runtime.readCustomCompletion(f.ctx, agent); err != nil || pending == nil || pending.Outcome != CustomApplyUnknown {
		t.Fatal("maintenance discarded the unknown Custom completion", err)
	}
}

func TestHelmMaintenanceCheckpointIsNonSecretAndPreservesHOME(t *testing.T) {
	f := newMaintenanceFixture(t, api.AgentTypeHermes)
	f.reach(api.HelmMaintenancePhaseHeld)
	f.updateAgent(func(a *api.Agent) { a.Spec.Helm.Maintenance = nil })
	f.reach(api.HelmMaintenancePhaseReleased)
	object, record, err := f.r.Runtime.readMaintenance(f.ctx, f.agentCurrent())
	if err != nil {
		t.Fatal(err)
	}
	raw := object.Data[maintenanceRecordKey]
	for _, forbidden := range []string{"sk-" + strings.Repeat("b", 43), f.token, "synthetic-native-auth", "master-key", "manifest", "command", "history"} {
		if strings.Contains(raw, forbidden) {
			t.Fatalf("checkpoint contains %s", forbidden)
		}
	}
	if record.Target.Agent.UID != f.target.Agent.UID || record.Target.Namespace.UID != f.target.Namespace.UID || record.PreparedHash == "" || record.ValuesHash == "" {
		t.Fatal("checkpoint lacks identity and configuration evidence")
	}
	for _, ref := range record.Target.Resources {
		if ref.Kind == "PersistentVolumeClaim" {
			home := &corev1.PersistentVolumeClaim{}
			if err := f.kube.Get(f.ctx, client.ObjectKey{Name: ref.Name, Namespace: ref.Namespace}, home); err != nil || home.UID != ref.UID || home.DeletionTimestamp != nil {
				t.Fatal("maintenance did not retain the HOME identity", err)
			}
		}
	}
}
