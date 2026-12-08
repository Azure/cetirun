// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"

	"helm.sh/helm/v3/pkg/action"
	"helm.sh/helm/v3/pkg/chart"
	"helm.sh/helm/v3/pkg/kube"
	"helm.sh/helm/v3/pkg/release"
	"helm.sh/helm/v3/pkg/storage"
	"helm.sh/helm/v3/pkg/storage/driver"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/jsonmergepatch"
	"k8s.io/apimachinery/pkg/util/strategicpatch"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/cli-runtime/pkg/resource"
	typedcore "k8s.io/client-go/kubernetes/typed/core/v1"
)

const completedRevisionLabel = "cetirun.microsoft.com/completed-helm-revision"

// The Operator Pod that creates a revision labels it with its identity and
// the number of that revision. Helm copies the labels of a revision into the
// next one, so a label names the writer of a revision only together with its
// number.
const (
	writerNamespaceLabel = "cetirun.microsoft.com/helm-writer-namespace"
	writerPodLabel       = "cetirun.microsoft.com/helm-writer-pod"
	writerUIDLabel       = "cetirun.microsoft.com/helm-writer-uid"
	writerRevisionLabel  = "cetirun.microsoft.com/helm-writer-revision"
)

// The Operator Pod that settles the release from its latest revision labels
// that revision with its identity and, as the writer does, the number of the
// revision.
const (
	settlerNamespaceLabel = "cetirun.microsoft.com/helm-settler-namespace"
	settlerPodLabel       = "cetirun.microsoft.com/helm-settler-pod"
	settlerUIDLabel       = "cetirun.microsoft.com/helm-settler-uid"
	settlerRevisionLabel  = "cetirun.microsoft.com/helm-settler-revision"
)

// WriterIdentity names the Operator Pod that writes Helm revisions.
type WriterIdentity struct {
	Namespace string
	Name      string
	UID       string
}

func (w WriterIdentity) valid() bool {
	return w.Namespace != "" && w.Name != "" && w.UID != "" && len(validation.IsValidLabelValue(w.Namespace)) == 0 &&
		len(validation.IsValidLabelValue(w.Name)) == 0 && len(validation.IsValidLabelValue(w.UID)) == 0
}

// SetWriter names the Operator Pod of this process and reads other Pods. The
// revisions that this process creates carry its identity, so that another
// Operator Pod can tell when their writer has ended.
func (c *Client) SetWriter(writer WriterIdentity, pods func(context.Context, string, string) (*corev1.Pod, error)) {
	c.writer, c.pods = writer, pods
}

// writerEnded reports a pending revision whose writer has ended. The age of a
// revision is no such evidence. The writer has ended when it recorded its
// completion receipt, when it is this Pod, or when its Pod no longer exists
// or has terminated. The caller holds the writer lock of the release in this
// process, so no other write of this process is running, and an earlier
// container of this Pod has exited.
func (c *Client) writerEnded(ctx context.Context, rel *release.Release) bool {
	if rel == nil || rel.Info == nil || !rel.Info.Status.IsPending() {
		return false
	}
	if rel.Labels[completedRevisionLabel] == strconv.Itoa(rel.Version) {
		return true
	}
	writer := WriterIdentity{Namespace: rel.Labels[writerNamespaceLabel], Name: rel.Labels[writerPodLabel], UID: rel.Labels[writerUIDLabel]}
	if !writer.valid() || rel.Labels[writerRevisionLabel] != strconv.Itoa(rel.Version) {
		return false
	}
	return writer == c.writer || c.podGone(ctx, writer)
}

// podGone reports an Operator Pod that no longer exists, was replaced by
// another Pod of its name, or has terminated.
func (c *Client) podGone(ctx context.Context, pod WriterIdentity) bool {
	if c.pods == nil {
		return false
	}
	current, err := c.pods(ctx, pod.Namespace, pod.Name)
	if apierrors.IsNotFound(err) {
		return true
	}
	if err != nil || current == nil {
		return false
	}
	return string(current.UID) != pod.UID || podEnded(current)
}

// podEnded reports a Pod whose containers have all terminated for good. A lost
// node or an unknown container state is no such evidence.
func podEnded(pod *corev1.Pod) bool {
	if (pod.Status.Phase != corev1.PodSucceeded && pod.Status.Phase != corev1.PodFailed) || pod.Status.Reason == "NodeLost" ||
		len(pod.Spec.Containers) == 0 || len(pod.Status.ContainerStatuses) != len(pod.Spec.Containers) {
		return false
	}
	for _, status := range pod.Status.ContainerStatuses {
		if terminated := status.State.Terminated; terminated == nil || terminated.FinishedAt.IsZero() || terminated.Reason == "ContainerStatusUnknown" {
			return false
		}
	}
	return true
}

// abandonedRevision returns the latest revision when it is pending and its
// writer has ended, so that the next upgrade can start from it. Only a Pod that
// can claim the settlement recovers it. The caller holds the writer lock of the
// release in this process.
func (c *Client) abandonedRevision(ctx context.Context, cfg *action.Configuration, name string) *release.Release {
	if !c.writer.valid() {
		return nil
	}
	last, err := cfg.Releases.Last(name)
	if err != nil || !c.writerEnded(ctx, last) {
		return nil
	}
	return last
}

// unsettledRevisions returns the revisions after the last deployed one, oldest
// first, when the latest of them, as view reads it, failed. Helm compares only
// the last deployed revision, or without one the latest, with the next
// revision, so objects and fields that these revisions changed can stay live
// although no revision that Helm compares contains them. It also returns the
// latest revision, on which the decision rests.
func unsettledRevisions(view *action.Configuration, name string) ([]*release.Release, *release.Release, error) {
	history, err := view.Releases.History(name)
	if err != nil || len(history) == 0 {
		return nil, nil, err
	}
	slices.SortFunc(history, func(a, b *release.Release) int { return a.Version - b.Version })
	latest := history[len(history)-1]
	deployed := 0
	for _, rel := range history {
		if rel.Info != nil && rel.Info.Status == release.StatusDeployed {
			deployed = rel.Version
		}
	}
	var unsettled []*release.Release
	for _, rel := range history {
		if rel.Version > deployed {
			unsettled = append(unsettled, rel)
		}
	}
	if len(unsettled) == 0 || latest.Info == nil || latest.Info.Status != release.StatusFailed {
		return nil, latest, nil
	}
	return unsettled, latest, nil
}

// revisionBoundDriver lets the upgrade of Helm start only from the latest
// revision on which the Operator decided whether to settle the release. Helm
// reads the history before it creates its revision, also to prune it. If
// another writer changed the latest revision since, for example because its
// pending upgrade failed meanwhile, the upgrade fails before it writes, and the
// next write decides again.
type revisionBoundDriver struct {
	driver.Driver
	name    string
	version int
	status  release.Status
	created bool
}

func revisionBound(cfg *action.Configuration, name string, latest *release.Release) *action.Configuration {
	bound := *cfg
	bound.Releases = storage.Init(&revisionBoundDriver{Driver: cfg.Releases.Driver, name: name, version: latest.Version, status: latest.Info.Status})
	return &bound
}

func (d *revisionBoundDriver) Query(labels map[string]string) ([]*release.Release, error) {
	found, err := d.Driver.Query(labels)
	// Only the full history of the release shows its latest revision.
	if err != nil || d.created || len(labels) != 2 || labels["name"] != d.name || labels["owner"] != "helm" {
		return found, err
	}
	var latest *release.Release
	for _, rel := range found {
		if latest == nil || rel.Version > latest.Version {
			latest = rel
		}
	}
	if latest == nil || latest.Version != d.version || latest.Info == nil || latest.Info.Status != d.status {
		return nil, fmt.Errorf("the latest Helm revision changed after the Operator decided on its settlement")
	}
	return found, nil
}

func (d *revisionBoundDriver) Create(key string, rel *release.Release) error {
	if err := d.Driver.Create(key, rel); err != nil {
		return err
	}
	d.created = true
	return nil
}

func settlerOf(rel *release.Release) (WriterIdentity, bool) {
	settler := WriterIdentity{Namespace: rel.Labels[settlerNamespaceLabel], Name: rel.Labels[settlerPodLabel], UID: rel.Labels[settlerUIDLabel]}
	return settler, settler.valid() && rel.Labels[settlerRevisionLabel] == strconv.Itoa(rel.Version)
}

// claimSettlement makes this Pod the only one that settles the release from
// its latest revision, before it plans the upgrade or changes objects. It
// labels the release Secret of that revision with an update that is
// conditional on the version of the Secret that still shows the revision as it
// was read. Another Operator Pod that also settles the release, for example
// while leader election is off, fails to claim it, or finds this Pod settling
// it while that Pod runs, so only one of them plans the upgrade and changes
// objects.
func (c *Client) claimSettlement(ctx context.Context, cfg *action.Configuration, namespace string, rel *release.Release) error {
	if settler, ok := settlerOf(rel); ok {
		if settler == c.writer {
			return nil
		}
		if !c.podGone(ctx, settler) {
			return fmt.Errorf("the Operator Pod %s/%s settles the Helm revision %d", settler.Namespace, settler.Name, rel.Version)
		}
	}
	secrets, err := c.releaseSecrets(cfg, namespace)
	if err != nil {
		return err
	}
	secret, err := secrets.Get(ctx, fmt.Sprintf("%s.%s.v%d", storage.HelmStorageType, rel.Name, rel.Version), metav1.GetOptions{})
	if err != nil {
		return fmt.Errorf("read the Helm revision %d: %w", rel.Version, err)
	}
	current := secret.Labels
	if current["owner"] != "helm" || current["name"] != rel.Name || current["version"] != strconv.Itoa(rel.Version) || current["status"] != string(rel.Info.Status) {
		return fmt.Errorf("the Helm revision %d changed", rel.Version)
	}
	for _, label := range []string{settlerNamespaceLabel, settlerPodLabel, settlerUIDLabel, settlerRevisionLabel,
		writerNamespaceLabel, writerPodLabel, writerUIDLabel, writerRevisionLabel, completedRevisionLabel} {
		if current[label] != rel.Labels[label] {
			return fmt.Errorf("the Helm revision %d changed", rel.Version)
		}
	}
	claim := map[string]string{settlerNamespaceLabel: c.writer.Namespace, settlerPodLabel: c.writer.Name, settlerUIDLabel: c.writer.UID,
		settlerRevisionLabel: strconv.Itoa(rel.Version)}
	claimed := secret.DeepCopy()
	maps.Copy(claimed.Labels, claim)
	if _, err := secrets.Update(ctx, claimed, metav1.UpdateOptions{}); err != nil {
		return fmt.Errorf("claim the Helm revision %d: %w", rel.Version, err)
	}
	rel.Labels = maps.Clone(rel.Labels)
	if rel.Labels == nil {
		rel.Labels = make(map[string]string)
	}
	maps.Copy(rel.Labels, claim)
	return nil
}

// releaseSettlement gives up the claim of this Pod on a revision, so that a
// handoff or another Pod need not wait until this Pod ends. It keeps a claim
// that changed meanwhile.
func (c *Client) releaseSettlement(ctx context.Context, cfg *action.Configuration, namespace string, rel *release.Release) error {
	secrets, err := c.releaseSecrets(cfg, namespace)
	if err != nil {
		return err
	}
	secret, err := secrets.Get(ctx, fmt.Sprintf("%s.%s.v%d", storage.HelmStorageType, rel.Name, rel.Version), metav1.GetOptions{})
	if err != nil {
		return fmt.Errorf("read the Helm revision %d: %w", rel.Version, err)
	}
	if settler, ok := settlerOf(&release.Release{Version: rel.Version, Labels: secret.Labels}); !ok || settler != c.writer {
		return nil
	}
	released := secret.DeepCopy()
	for _, label := range []string{settlerNamespaceLabel, settlerPodLabel, settlerUIDLabel, settlerRevisionLabel} {
		delete(released.Labels, label)
	}
	if _, err := secrets.Update(ctx, released, metav1.UpdateOptions{}); err != nil {
		return fmt.Errorf("release the claim of the Helm revision %d: %w", rel.Version, err)
	}
	return nil
}

func (c *Client) releaseSecrets(cfg *action.Configuration, namespace string) (typedcore.SecretInterface, error) {
	if c.secrets != nil {
		return c.secrets(cfg, namespace)
	}
	client, err := cfg.KubernetesClientSet()
	if err != nil {
		return nil, err
	}
	return client.CoreV1().Secrets(namespace), nil
}

// repairHeldRevision marks the latest revision failed when it is still the
// pending revision of the given version. The caller holds the writer lock of
// the release in this process.
func repairHeldRevision(cfg *action.Configuration, name string, revision int) error {
	last, err := cfg.Releases.Last(name)
	if err != nil {
		return err
	}
	if last == nil || last.Version != revision || last.Info == nil || !last.Info.Status.IsPending() {
		return fmt.Errorf("the held Helm revision %d is no longer the pending latest revision", revision)
	}
	return markRevisionFailed(cfg, last, "The CetiRun Operator marked the held revision failed when it released the maintenance handoff")
}

func markRevisionFailed(cfg *action.Configuration, rel *release.Release, description string) error {
	failed, info := *rel, *rel.Info
	info.Status, info.Description = release.StatusFailed, description
	failed.Info = &info
	if err := cfg.Releases.Update(&failed); err != nil {
		return fmt.Errorf("mark the Helm revision %d failed: %w", rel.Version, err)
	}
	return nil
}

// settleRevisions brings the objects of the unsettled revisions to the planned
// revision, as an upgrade from the latest of them would. Helm compares the last
// deployed revision with the new one, so it would leave an object that only an
// unsettled revision created, for example the Copilot proxy of an interrupted
// upgrade that enabled it, and a field that such a revision changed or added
// where the deployed and the planned revision agree: for a custom resource
// such as the Istio Sidecar, Helm does not read the live object at all. Helm
// also only logs a deletion that fails, also when it compares the latest
// revision because none was deployed. So the Operator removes every object of
// these revisions that the plan lacks. On every object that the plan keeps, it
// undoes each version of these revisions that differs from the baseline of the
// upgrade, oldest first: a later revision can record the baseline again while
// the change of an earlier one stays live, for example after its pre-upgrade
// hook failed, or because Helm patched the custom resource from the baseline.
// It settles before Helm creates the next revision. An object that the plan
// keeps is therefore in that revision too, if the upgrade fails, and the next
// write settles it again; the unsettled revisions keep that obligation until a
// revision is deployed, and history pruning cannot drop it. Until the removal
// succeeds, an abandoned revision stays pending. Only an object that carries
// the ownership of this release is changed, conditional on its version, and
// only one without a keep policy is removed. Storage stays for Helm, and the
// upgrade stops before Helm would delete an object of another owner.
func settleRevisions(ctx context.Context, view *action.Configuration, namespace, name string, unsettled []*release.Release,
	chrt *chart.Chart, values map[string]any,
) error {
	latest := unsettled[len(unsettled)-1]
	plan := action.NewUpgrade(view)
	plan.Namespace, plan.ReuseValues, plan.DisableHooks = namespace, false, true
	plan.DryRun, plan.DryRunOption = true, "client"
	planned, err := plan.RunWithContext(ctx, name, chrt, values)
	if err != nil {
		return fmt.Errorf("plan the upgrade after the Helm revision %d: %w", latest.Version, err)
	}
	// The objects of each unsettled revision, oldest first.
	versions := make([]kube.ResourceList, 0, len(unsettled))
	var created kube.ResourceList
	for _, rel := range unsettled {
		objects, err := view.KubeClient.Build(bytes.NewBufferString(rel.Manifest), false)
		if err != nil {
			return err
		}
		versions = append(versions, objects)
		for _, info := range objects {
			if created.Get(info) == nil {
				created.Append(info)
			}
		}
	}
	next, err := view.KubeClient.Build(bytes.NewBufferString(planned.Manifest), false)
	if err != nil {
		return err
	}
	// The baseline of the upgrade: the last deployed revision, or without one
	// the latest revision.
	compared, err := view.Releases.Deployed(name)
	if errors.Is(err, driver.ErrNoDeployedReleases) {
		compared, err = latest, nil
	}
	if err != nil {
		return err
	}
	baseline, err := view.KubeClient.Build(bytes.NewBufferString(compared.Manifest), false)
	if err != nil {
		return err
	}
	// Helm deletes the objects of its baseline that the plan lacks by name,
	// whoever owns them now, for example an object of another release that
	// replaced one of a failed install. The upgrade stops before.
	for _, info := range baseline.Difference(next) {
		if err := helmMayDelete(info, namespace, name); err != nil {
			return fmt.Errorf("the upgrade after the Helm revision %d would delete %s %s: %w", latest.Version, info.Mapping.GroupVersionKind.Kind, info.Name, err)
		}
	}
	for _, info := range created.Difference(next) {
		// Helm deletes a claim of its baseline only after the pre-upgrade hook
		// of the chart has checked that HOME is retained, and only once the
		// new revision applied. A claim or volume that only an unsettled
		// revision lists stays with its data.
		if gvk := info.Mapping.GroupVersionKind; gvk.Group == "" && (gvk.Kind == "PersistentVolumeClaim" || gvk.Kind == "PersistentVolume") {
			continue
		}
		if err := removeUnsettledObject(info, namespace, name); err != nil {
			return fmt.Errorf("remove %s %s after the Helm revision %d: %w", info.Mapping.GroupVersionKind.Kind, info.Name, latest.Version, err)
		}
	}
	for _, target := range next {
		// Helm compares an object that the baseline lacks with its planned
		// version. It applies the change from the baseline itself, so only a
		// version that differs from it is undone, each version once.
		base := baseline.Get(target)
		if base == nil {
			base = target
		}
		var undone []runtime.Object
		for _, objects := range versions {
			old := objects.Get(target)
			if old == nil || sameJSON(old.Object, base.Object) || slices.ContainsFunc(undone, func(done runtime.Object) bool { return sameJSON(done, old.Object) }) {
				continue
			}
			if err := patchUnsettledObject(target, old, namespace, name); err != nil {
				return fmt.Errorf("patch %s %s after the Helm revision %d: %w", target.Mapping.GroupVersionKind.Kind, target.Name, latest.Version, err)
			}
			undone = append(undone, old.Object)
		}
	}
	return nil
}

// patchUnsettledObject applies the patch of an upgrade from the unsettled
// version of an object to its planned version, as a three-way merge with the
// live object: a JSON merge patch for a custom resource, as kubectl apply
// computes it, and the strategic merge patch of Helm for other kinds.
func patchUnsettledObject(target, unsettled *resource.Info, namespace, name string) error {
	helper := resource.NewHelper(target.Client, target.Mapping)
	live, err := helper.Get(target.Namespace, target.Name)
	if apierrors.IsNotFound(err) {
		// The upgrade creates it.
		return nil
	}
	if err != nil {
		return err
	}
	object, err := meta.Accessor(live)
	if err != nil {
		return err
	}
	annotations := object.GetAnnotations()
	if annotations["meta.helm.sh/release-name"] != name || annotations["meta.helm.sh/release-namespace"] != namespace || object.GetDeletionTimestamp() != nil {
		return nil
	}
	original, err := json.Marshal(unsettled.Object)
	if err != nil {
		return err
	}
	modified, err := json.Marshal(target.Object)
	if err != nil {
		return err
	}
	current, err := json.Marshal(live)
	if err != nil {
		return err
	}
	var patch []byte
	patchType := types.MergePatchType
	versioned := kube.AsVersioned(target)
	if _, custom := versioned.(runtime.Unstructured); custom {
		patch, err = jsonmergepatch.CreateThreeWayJSONMergePatch(original, modified, current)
	} else {
		var schema strategicpatch.LookupPatchMeta
		if schema, err = strategicpatch.NewPatchMetaFromStruct(versioned); err == nil {
			patchType = types.StrategicMergePatchType
			patch, err = strategicpatch.CreateThreeWayMergePatch(original, modified, current, schema, true)
		}
	}
	if err != nil {
		return err
	}
	var fields map[string]any
	if err := json.Unmarshal(patch, &fields); err != nil {
		return err
	}
	if len(fields) == 0 {
		return nil
	}
	metadata, _ := fields["metadata"].(map[string]any)
	if metadata == nil {
		metadata = map[string]any{}
	}
	metadata["resourceVersion"] = object.GetResourceVersion()
	fields["metadata"] = metadata
	if patch, err = json.Marshal(fields); err != nil {
		return err
	}
	_, err = helper.Patch(target.Namespace, target.Name, patchType, patch, nil)
	if apierrors.IsInvalid(err) && target.Mapping.GroupVersionKind.Kind == "StatefulSet" {
		// An immutable field: the pre-upgrade hook of the chart replaces the
		// StatefulSet for such a change.
		return nil
	}
	return err
}

// helmMayDelete fails for a live object that Helm would delete although this
// release does not own it. Helm skips an object with a keep policy.
func helmMayDelete(info *resource.Info, namespace, name string) error {
	live, err := resource.NewHelper(info.Client, info.Mapping).Get(info.Namespace, info.Name)
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		return err
	}
	object, err := meta.Accessor(live)
	if err != nil {
		return err
	}
	annotations := object.GetAnnotations()
	if annotations["helm.sh/resource-policy"] == "keep" || object.GetDeletionTimestamp() != nil ||
		(annotations["meta.helm.sh/release-name"] == name && annotations["meta.helm.sh/release-namespace"] == namespace) {
		return nil
	}
	return errors.New("the live object does not belong to this release")
}

func removeUnsettledObject(info *resource.Info, namespace, name string) error {
	helper := resource.NewHelper(info.Client, info.Mapping)
	live, err := helper.Get(info.Namespace, info.Name)
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		return err
	}
	object, err := meta.Accessor(live)
	if err != nil {
		return err
	}
	annotations := object.GetAnnotations()
	if annotations["meta.helm.sh/release-name"] != name || annotations["meta.helm.sh/release-namespace"] != namespace ||
		annotations["helm.sh/resource-policy"] == "keep" || object.GetDeletionTimestamp() != nil || object.GetUID() == "" {
		return nil
	}
	uid, propagation := object.GetUID(), metav1.DeletePropagationBackground
	_, err = helper.DeleteWithOptions(info.Namespace, info.Name, &metav1.DeleteOptions{
		Preconditions: &metav1.Preconditions{UID: &uid}, PropagationPolicy: &propagation,
	})
	if apierrors.IsNotFound(err) || apierrors.IsConflict(err) {
		// The object is gone, or another object replaced it.
		return nil
	}
	return err
}

type releaseWriteState struct {
	mu                sync.Mutex
	seen              atomic.Int64
	completedRevision int
	store             *storage.Storage
	writer            WriterIdentity
}

func (c *Client) releaseWrite(namespace, name string) *releaseWriteState {
	c.writesMu.Lock()
	defer c.writesMu.Unlock()
	if c.writes == nil {
		c.writes = map[string]*releaseWriteState{}
	}
	key := namespace + "/" + name
	if c.writes[key] == nil {
		c.writes[key] = &releaseWriteState{}
	}
	return c.writes[key]
}

func (c *Client) beginReleaseWrite(namespace, name string) (*releaseWriteState, func() error, error) {
	state := c.releaseWrite(namespace, name)
	if !state.mu.TryLock() {
		return nil, nil, fmt.Errorf("a Helm writer for this release is still active")
	}
	state.seen.Store(0)
	state.store = nil
	state.writer = c.writer
	return state, func() error {
		defer state.mu.Unlock()
		revision := int(state.seen.Load())
		if revision == 0 {
			return nil
		}
		state.completedRevision = revision
		if state.store == nil {
			return nil
		}
		rel, err := state.store.Get(name, revision)
		if err != nil {
			return fmt.Errorf("read completed Helm revision: %w", err)
		}
		if rel == nil || rel.Name != name || rel.Namespace != namespace || rel.Version != revision {
			return fmt.Errorf("completed Helm revision identity changed")
		}
		completed := *rel
		completed.Labels = maps.Clone(rel.Labels)
		if completed.Labels == nil {
			completed.Labels = make(map[string]string)
		}
		completed.Labels[completedRevisionLabel] = strconv.Itoa(revision)
		if err := state.store.Update(&completed); err != nil {
			return fmt.Errorf("record completed Helm revision: %w", err)
		}
		return nil
	}, nil
}

// trackReleaseWrites records the revision that a write creates, and labels it
// with the completion receipt when the write ends.
func trackReleaseWrites(cfg *action.Configuration, state *releaseWriteState) {
	state.store = cfg.Releases
	trackCreatedRevision(cfg, state)
}

// trackCreatedRevision records only the revision that a write creates, as the
// completed revision of this process when the write ends.
func trackCreatedRevision(cfg *action.Configuration, state *releaseWriteState) {
	cfg.Releases = storage.Init(&releaseWriteDriver{Driver: cfg.Releases.Driver, state: state})
}

// MaintenanceQuiescent checks local writers and recovers completed releases
// from their terminal status or revision-bound completion receipt after restart.
func (c *Client) MaintenanceQuiescent(ctx context.Context, namespace, name string) error {
	return c.maintenanceQuiescent(ctx, namespace, name, c.CurrentRelease)
}

func (c *Client) maintenanceQuiescent(ctx context.Context, namespace, name string, read func(context.Context, string, string) (*release.Release, error)) error {
	state := c.releaseWrite(namespace, name)
	if !state.mu.TryLock() {
		return fmt.Errorf("the previous Helm writer is still active")
	}
	defer state.mu.Unlock()
	current, err := read(ctx, namespace, name)
	if err != nil {
		return err
	}
	if current == nil || current.Version < 1 {
		return fmt.Errorf("the current Helm revision is unavailable")
	}
	// Another Operator Pod that settles the release still writes it.
	if settler, ok := settlerOf(current); ok && settler != c.writer && !c.podGone(ctx, settler) {
		return fmt.Errorf("the Operator Pod %s/%s settles the Helm revision %d", settler.Namespace, settler.Name, current.Version)
	}
	if err := c.writerQuiescent(ctx, state, current); err != nil {
		return err
	}
	return c.holdSettlement(ctx, namespace, current)
}

// writerQuiescent confirms that the writer of the current revision completed
// or ended.
func (c *Client) writerQuiescent(ctx context.Context, state *releaseWriteState, current *release.Release) error {
	if c.writerEnded(ctx, current) {
		state.completedRevision = current.Version
		return nil
	}
	if state.completedRevision < 1 {
		terminal := current.Info != nil && (current.Info.Status == release.StatusDeployed || current.Info.Status == release.StatusFailed)
		if !terminal && current.Labels[completedRevisionLabel] != strconv.Itoa(current.Version) {
			return fmt.Errorf("the current revision has no confirmed completed writer")
		}
		state.completedRevision = current.Version
	}
	if current.Version != state.completedRevision {
		return fmt.Errorf("the Helm revision changed after its writer completed")
	}
	return nil
}

// holdSettlement makes a handoff hold the claim of the settlement of the
// current revision from its quiescence through Held, when an ordinary upgrade
// could settle that revision because it failed or is pending. Another Operator
// Pod that claims the revision after the read above makes this conditional
// update fail, and one that tries later finds this Pod settling it. An ordinary
// upgrade that claims the revision once this Pod has ended finds the
// maintenance request when it checks its intent.
func (c *Client) holdSettlement(ctx context.Context, namespace string, current *release.Release) error {
	if !c.writer.valid() || current.Info == nil || (current.Info.Status != release.StatusFailed && !current.Info.Status.IsPending()) {
		return nil
	}
	if settler, ok := settlerOf(current); ok && settler == c.writer {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, maintenanceTimeout)
	defer cancel()
	var cfg *action.Configuration
	if c.secrets == nil {
		var err error
		if cfg, err = maintenanceActionConfig(ctx, namespace, nil); err != nil {
			return err
		}
	}
	return c.claimSettlement(ctx, cfg, namespace, current)
}

type releaseWriteDriver struct {
	driver.Driver
	state *releaseWriteState
}

func (d *releaseWriteDriver) Create(key string, rel *release.Release) error {
	if rel == nil || rel.Version < 1 {
		return fmt.Errorf("invalid Helm writer revision")
	}
	if writer := d.state.writer; writer.valid() {
		// Helm keeps these labels when it later records the outcome.
		rel.Labels = maps.Clone(rel.Labels)
		if rel.Labels == nil {
			rel.Labels = make(map[string]string)
		}
		rel.Labels[writerNamespaceLabel], rel.Labels[writerPodLabel], rel.Labels[writerUIDLabel] = writer.Namespace, writer.Name, writer.UID
		rel.Labels[writerRevisionLabel] = strconv.Itoa(rel.Version)
	}
	if err := d.Driver.Create(key, rel); err != nil {
		return err
	}
	d.state.seen.Store(int64(rel.Version))
	return nil
}
