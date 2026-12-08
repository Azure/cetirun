// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"bytes"
	"context"
	"fmt"
	"maps"
	"strconv"
	"sync"
	"sync/atomic"

	"helm.sh/helm/v3/pkg/action"
	"helm.sh/helm/v3/pkg/release"
	"helm.sh/helm/v3/pkg/storage"
	"helm.sh/helm/v3/pkg/storage/driver"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/cli-runtime/pkg/resource"
)

const completedRevisionLabel = "cetirun.microsoft.com/completed-helm-revision"

// The Operator Pod that creates a revision labels it with its identity.
const (
	writerNamespaceLabel = "cetirun.microsoft.com/helm-writer-namespace"
	writerPodLabel       = "cetirun.microsoft.com/helm-writer-pod"
	writerUIDLabel       = "cetirun.microsoft.com/helm-writer-uid"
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
	if !writer.valid() {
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

// recoverAbandonedRevision marks the latest revision failed when it is pending
// and its writer has ended, so that the next upgrade starts from it. The
// revision keeps a label until removeAbandonedObjects has removed what only it
// created. The caller holds the writer lock of the release in this process.
func (c *Client) recoverAbandonedRevision(ctx context.Context, cfg *action.Configuration, name string) error {
	last, err := cfg.Releases.Last(name)
	if err != nil || !c.writerEnded(ctx, last) {
		return nil
	}
	return markRevisionFailed(cfg, last, "The writer of this revision ended; the CetiRun Operator marked it failed", abandonedObjectsLabel)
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
	return markRevisionFailed(cfg, last, "The CetiRun Operator marked the held revision failed when it released the maintenance handoff", "")
}

// markRevisionFailed changes only the status of a revision, and adds the given
// label with the revision number.
func markRevisionFailed(cfg *action.Configuration, rel *release.Release, description, label string) error {
	failed, info := *rel, *rel.Info
	info.Status, info.Description = release.StatusFailed, description
	failed.Info = &info
	if label != "" {
		failed.Labels = maps.Clone(rel.Labels)
		if failed.Labels == nil {
			failed.Labels = make(map[string]string)
		}
		failed.Labels[label] = strconv.Itoa(rel.Version)
	}
	if err := cfg.Releases.Update(&failed); err != nil {
		return fmt.Errorf("mark the Helm revision %d failed: %w", rel.Version, err)
	}
	return nil
}

// A revision that the Operator recovered keeps this label until the objects
// that only it created are removed.
const abandonedObjectsLabel = "cetirun.microsoft.com/abandoned-objects"

// removeAbandonedObjects removes the objects of recovered revisions that the
// deployed release does not contain. The upgrade after a recovery compares the
// last deployed revision with the new one, so it does not remove an object
// that only the abandoned revision created, for example the Copilot proxy of
// an interrupted upgrade that enabled it. Only an object that still carries
// the ownership of this release and no keep policy is removed, by its UID.
// The label stays until every such object is gone, so a later write retries.
func removeAbandonedObjects(cfg *action.Configuration, namespace, name string) error {
	history, err := cfg.Releases.History(name)
	if err != nil {
		return err
	}
	var recovered []*release.Release
	for _, rel := range history {
		if rel.Info != nil && rel.Info.Status == release.StatusFailed && rel.Labels[abandonedObjectsLabel] == strconv.Itoa(rel.Version) {
			recovered = append(recovered, rel)
		}
	}
	if len(recovered) == 0 {
		return nil
	}
	deployed, err := cfg.Releases.Deployed(name)
	if err != nil {
		return err
	}
	current, err := cfg.KubeClient.Build(bytes.NewBufferString(deployed.Manifest), false)
	if err != nil {
		return err
	}
	for _, rel := range recovered {
		if rel.Version > deployed.Version {
			continue
		}
		abandoned, err := cfg.KubeClient.Build(bytes.NewBufferString(rel.Manifest), false)
		if err != nil {
			return err
		}
		for _, info := range abandoned.Difference(current) {
			if err := removeAbandonedObject(info, namespace, name); err != nil {
				return fmt.Errorf("remove %s %s of the abandoned Helm revision %d: %w", info.Mapping.GroupVersionKind.Kind, info.Name, rel.Version, err)
			}
		}
		removed := *rel
		removed.Labels = maps.Clone(rel.Labels)
		delete(removed.Labels, abandonedObjectsLabel)
		if err := cfg.Releases.Update(&removed); err != nil {
			return err
		}
	}
	return nil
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
	}
	if err := d.Driver.Create(key, rel); err != nil {
		return err
	}
	d.state.seen.Store(int64(rel.Version))
	return nil
}
