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
	if writer == c.writer {
		return true
	}
	if c.pods == nil {
		return false
	}
	pod, err := c.pods(ctx, writer.Namespace, writer.Name)
	if apierrors.IsNotFound(err) {
		return true
	}
	if err != nil || pod == nil {
		return false
	}
	return string(pod.UID) != writer.UID || podEnded(pod)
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
// can claim the revision recovers it. The caller holds the writer lock of the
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

// claimAbandonedRevision makes this Pod the writer of an abandoned revision
// before the recovery changes anything. It relabels the release Secret of the
// revision with an update that is conditional on the version of the Secret that
// still shows the revision as it was read. Another Operator Pod that also found
// the revision abandoned, for example while leader election is off, fails to
// claim it and then finds this Pod as its running writer, so only one of them
// plans the upgrade and removes objects.
func (c *Client) claimAbandonedRevision(ctx context.Context, cfg *action.Configuration, namespace string, rel *release.Release) error {
	writerLabels := []string{writerNamespaceLabel, writerPodLabel, writerUIDLabel, writerRevisionLabel}
	claim := map[string]string{writerNamespaceLabel: c.writer.Namespace, writerPodLabel: c.writer.Name, writerUIDLabel: c.writer.UID,
		writerRevisionLabel: strconv.Itoa(rel.Version)}
	if claimedBy(rel.Labels, claim, writerLabels) {
		// This Pod already is the writer of the revision.
		return nil
	}
	secrets, err := c.releaseSecrets(cfg, namespace)
	if err != nil {
		return err
	}
	secret, err := secrets.Get(ctx, fmt.Sprintf("%s.%s.v%d", storage.HelmStorageType, rel.Name, rel.Version), metav1.GetOptions{})
	if err != nil {
		return fmt.Errorf("read the abandoned Helm revision %d: %w", rel.Version, err)
	}
	current := secret.Labels
	if current["owner"] != "helm" || current["name"] != rel.Name || current["version"] != strconv.Itoa(rel.Version) || current["status"] != string(rel.Info.Status) {
		return fmt.Errorf("the abandoned Helm revision %d changed", rel.Version)
	}
	for _, label := range append(writerLabels, completedRevisionLabel) {
		if current[label] != rel.Labels[label] {
			return fmt.Errorf("the abandoned Helm revision %d changed", rel.Version)
		}
	}
	claimed := secret.DeepCopy()
	maps.Copy(claimed.Labels, claim)
	if _, err := secrets.Update(ctx, claimed, metav1.UpdateOptions{}); err != nil {
		return fmt.Errorf("claim the abandoned Helm revision %d: %w", rel.Version, err)
	}
	rel.Labels = maps.Clone(rel.Labels)
	if rel.Labels == nil {
		rel.Labels = make(map[string]string)
	}
	maps.Copy(rel.Labels, claim)
	return nil
}

func claimedBy(labels, claim map[string]string, keys []string) bool {
	for _, key := range keys {
		if labels[key] != claim[key] {
			return false
		}
	}
	return true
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

// settleAbandonedRevision brings the objects of an abandoned revision to the
// planned revision. Helm compares the last deployed revision with the new
// one, so it would leave an object that only the abandoned revision created,
// for example the Copilot proxy of an interrupted upgrade that enabled it, and
// a field that the abandoned revision changed or added where the deployed and
// the planned revision agree: for a custom resource such as the Istio Sidecar
// Helm does not read the live object at all. Helm also only logs a deletion
// that fails, also when it compares the abandoned revision itself because none
// was deployed. So the recovery removes every object of the abandoned revision
// that the plan lacks, and patches every object that both contain where the
// abandoned revision differs from the baseline of the upgrade, as an upgrade
// from the abandoned revision would. The caller plans in view, which reads the
// abandoned revision as failed, and marks the revision failed only afterwards:
// until then the pending revision keeps the inventory, Helm creates no other
// revision that could prune it, and the next write retries. Only an object
// that carries the ownership of this release is changed, conditional on its
// version, and only one without a keep policy is removed.
func settleAbandonedRevision(ctx context.Context, view *action.Configuration, namespace, name string, abandoned *release.Release,
	chrt *chart.Chart, values map[string]any,
) error {
	plan := action.NewUpgrade(view)
	plan.Namespace, plan.ReuseValues, plan.DisableHooks = namespace, false, true
	plan.DryRun, plan.DryRunOption = true, "client"
	planned, err := plan.RunWithContext(ctx, name, chrt, values)
	if err != nil {
		return fmt.Errorf("plan the upgrade after the abandoned Helm revision %d: %w", abandoned.Version, err)
	}
	created, err := view.KubeClient.Build(bytes.NewBufferString(abandoned.Manifest), false)
	if err != nil {
		return err
	}
	next, err := view.KubeClient.Build(bytes.NewBufferString(planned.Manifest), false)
	if err != nil {
		return err
	}
	for _, info := range created.Difference(next) {
		if err := removeAbandonedObject(info, namespace, name); err != nil {
			return fmt.Errorf("remove %s %s of the abandoned Helm revision %d: %w", info.Mapping.GroupVersionKind.Kind, info.Name, abandoned.Version, err)
		}
	}
	deployed, err := view.Releases.Deployed(name)
	if errors.Is(err, driver.ErrNoDeployedReleases) {
		// Without a deployed revision, the upgrade compares the abandoned
		// revision itself with the new one.
		return nil
	}
	if err != nil {
		return err
	}
	baseline, err := view.KubeClient.Build(bytes.NewBufferString(deployed.Manifest), false)
	if err != nil {
		return err
	}
	for _, target := range next {
		old := created.Get(target)
		if old == nil {
			continue
		}
		// Helm compares an object that the deployed revision lacks with its
		// planned version.
		base := baseline.Get(target)
		if base == nil {
			base = target
		}
		if sameJSON(old.Object, base.Object) {
			continue
		}
		if err := patchAbandonedObject(target, old, namespace, name); err != nil {
			return fmt.Errorf("patch %s %s of the abandoned Helm revision %d: %w", target.Mapping.GroupVersionKind.Kind, target.Name, abandoned.Version, err)
		}
	}
	return nil
}

// patchAbandonedObject applies the patch of an upgrade from the abandoned
// version of an object to its planned version, as a three-way merge with the
// live object: a JSON merge patch for a custom resource, as kubectl apply
// computes it, and the strategic merge patch of Helm for other kinds.
func patchAbandonedObject(target, abandoned *resource.Info, namespace, name string) error {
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
	original, err := json.Marshal(abandoned.Object)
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

func removeAbandonedObject(info *resource.Info, namespace, name string) error {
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
