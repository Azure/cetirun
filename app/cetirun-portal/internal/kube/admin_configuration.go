// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"k8s.io/apimachinery/pkg/api/equality"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// ConfigurationVersion identifies the configuration an administrator read.
// Teams may supply Generation to tolerate status-only resource-version changes.
// Other resources continue to require the exact ResourceVersion.
type ConfigurationVersion struct {
	UID             types.UID
	ResourceVersion string
	Generation      int64
}

var ErrConfigurationChanged = errors.New("Configuration changed; reload it before saving or deleting")

func checkConfigurationVersion(object client.Object, version ConfigurationVersion) error {
	if version.UID == "" || version.ResourceVersion == "" || object.GetUID() != version.UID || object.GetResourceVersion() != version.ResourceVersion {
		return ErrConfigurationChanged
	}
	return nil
}

func checkTeamConfigurationVersion(team *api.Team, version ConfigurationVersion) error {
	if version.Generation == 0 {
		return checkConfigurationVersion(team, version)
	}
	if version.Generation < 0 || version.UID == "" || version.ResourceVersion == "" ||
		team.UID != version.UID || team.Generation != version.Generation || !team.DeletionTimestamp.IsZero() {
		return ErrConfigurationChanged
	}
	return nil
}

// recoverConfigurationUpdate recovers an update of before that the
// configuration coordination recorded and did not release. recovered reports
// that the recovery confirmed this request's update, the same before into the
// same after, which another request wrote: there is nothing left to write.
// With an error, it reports such an update whose reservation the recovery
// could not release.
func (c *Client) recoverConfigurationUpdate(ctx context.Context, before, after client.Object) (recovered bool, err error) {
	if c.configurationCoordination == nil {
		return false, nil
	}
	result, err := c.configurationCoordination.RecoverUpdateWithResult(ctx, before, after)
	if err != nil {
		err = fmt.Errorf("observe recorded configuration update: %w", err)
	}
	return result.Applied, err
}

// updateConfiguration updates before into after, the same object with the
// spec of the request; beforeSpec and afterSpec are their specs. It is the one
// place that decides what an update of a Team, a Sandbox or an Agent Policy
// did. It first recovers an update of the object that the configuration
// coordination recorded, then checks the version of the request with
// checkVersion. A save without a change writes nothing. The write goes
// through the coordination when the Portal has one, and the result is read
// back into after.
//
// Observed reports that this request did not write the update: the
// coordination found the same update of another request, whose write was
// submitted already, and only confirmed that it took effect, also when the
// recovery found it. Once the coordination has confirmed the write, or the API
// server has accepted the write of this request, a later failure is an
// AppliedError: the observation of the outcome, the release of the
// reservation, or the read of the result.
func (c *Client) updateConfiguration(ctx context.Context, before, after client.Object, beforeSpec, afterSpec any, checkVersion func() error) (SpecChanges, error) {
	recovered, recoverErr := c.recoverConfigurationUpdate(ctx, before, after)
	if recoverErr != nil && !recovered {
		return SpecChanges{}, recoverErr
	}
	if err := checkVersion(); err != nil {
		return SpecChanges{}, err
	}
	if equality.Semantic.DeepEqual(beforeSpec, afterSpec) {
		return SpecChanges{}, nil
	}
	changes := SpecChanges{Fields: ChangedFields(beforeSpec, afterSpec)}
	if recovered {
		changes.Observed = true
		if recoverErr != nil {
			// The recovery confirmed the update; only the release of its
			// reservation failed.
			return changes, &AppliedError{Err: recoverErr}
		}
		return changes, c.readConfiguration(ctx, after)
	}
	if c.configurationCoordination == nil {
		return changes, c.client.Patch(ctx, after, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{}), client.FieldValidation(metav1.FieldValidationStrict))
	}
	result, err := c.configurationCoordination.UpdateWithResult(ctx, before, after)
	if err != nil {
		err = fmt.Errorf("coordinate configuration update: %w", err)
		if result.TookEffect() {
			// The update took effect; only a later step of the coordination
			// failed.
			changes.Observed = !result.Submitted
			return changes, &AppliedError{Err: err}
		}
		return changes, err
	}
	changes.Observed = !result.Submitted
	return changes, c.readConfiguration(ctx, after)
}

// readConfiguration reads back an object whose update the configuration
// coordination confirmed. A failed read is an AppliedError: the update took
// effect.
func (c *Client) readConfiguration(ctx context.Context, object client.Object) error {
	if err := c.client.Get(ctx, client.ObjectKeyFromObject(object), object); err != nil {
		return &AppliedError{Err: fmt.Errorf("read coordinated configuration update: %w", err)}
	}
	return nil
}

// deleteConfiguration deletes object, through the configuration coordination
// when the Portal has one. It is the one place that decides what a deletion of
// a Team, a Sandbox or an Agent Policy did, as updateConfiguration is for
// their updates. observed reports that the coordination found the same
// deletion of another request, which had submitted it, and only confirmed its
// outcome. Once the coordination has confirmed the deletion, or the API server
// has accepted the Delete of this request, a later failure is an AppliedError:
// the observation of the outcome or the release of the reservation.
func (c *Client) deleteConfiguration(ctx context.Context, object client.Object) (observed bool, err error) {
	if c.configurationCoordination != nil {
		result, err := c.configurationCoordination.DeleteWithResult(ctx, object)
		if err != nil && result.TookEffect() {
			// The deletion took effect; only a later step of the coordination
			// failed.
			return !result.Submitted, &AppliedError{Err: err}
		}
		if err != nil {
			return false, err
		}
		return !result.Submitted, nil
	}
	uid, version := object.GetUID(), object.GetResourceVersion()
	return false, c.client.Delete(ctx, object, client.Preconditions{UID: &uid, ResourceVersion: &version}, client.PropagationPolicy(metav1.DeletePropagationBackground))
}

// ChangedFields returns the sorted names of the top-level JSON fields whose
// values differ between before and after, for example the spec fields that an
// update changes. A field that only one of them has counts as changed.
func ChangedFields(before, after any) []string {
	old, oldErr := jsonFields(before)
	updated, updatedErr := jsonFields(after)
	if oldErr != nil || updatedErr != nil {
		return nil
	}
	changed := []string{}
	for name, value := range updated {
		if !bytes.Equal(old[name], value) {
			changed = append(changed, name)
		}
	}
	for name := range old {
		if _, ok := updated[name]; !ok {
			changed = append(changed, name)
		}
	}
	slices.Sort(changed)
	return changed
}

func jsonFields(value any) (map[string]json.RawMessage, error) {
	data, err := json.Marshal(value)
	if err != nil {
		return nil, err
	}
	var fields map[string]json.RawMessage
	return fields, json.Unmarshal(data, &fields)
}

// SpecChanges is what an update of a Team, a Sandbox or an Agent Policy
// changes.
type SpecChanges struct {
	// Fields are the top-level spec fields whose values the update changes.
	// A save without a change has none.
	Fields []string
	// Observed reports that the configuration coordination found the same
	// update of another request, whose write was submitted already: this
	// request only confirmed that the write took effect.
	Observed bool
}

// UpdateTeamSpec replaces the complete editable Team configuration using the
// caller's version. A conflict is returned to the administrator, never retried.
func (c *Client) UpdateTeamSpec(ctx context.Context, name string, spec api.TeamSpec, version ConfigurationVersion) (*api.Team, error) {
	team, _, err := c.UpdateTeamSpecChanges(ctx, name, spec, version)
	return team, err
}

// UpdateTeamSpecChanges is UpdateTeamSpec, and also returns what the update
// changes. A save without changes has no fields. Once the version check
// passed, a failed write returns the fields with its error.
func (c *Client) UpdateTeamSpecChanges(ctx context.Context, name string, spec api.TeamSpec, version ConfigurationVersion) (*api.Team, SpecChanges, error) {
	team, err := c.GetTeam(ctx, name)
	if err != nil {
		return nil, SpecChanges{}, err
	}
	before := team.DeepCopy()
	team.Spec = *spec.DeepCopy()
	changes, err := c.updateConfiguration(ctx, before, team, before.Spec, team.Spec, func() error {
		return checkTeamConfigurationVersion(team, version)
	})
	if err != nil {
		return nil, changes, err
	}
	return team, changes, nil
}

// DeleteTeam deletes the Team that the caller read. observed reports that
// another request had submitted the same deletion, and this one only confirmed
// it.
func (c *Client) DeleteTeam(ctx context.Context, name string, version ConfigurationVersion) (observed bool, err error) {
	team, err := c.GetTeam(ctx, name)
	if err != nil {
		return false, err
	}
	if err := checkTeamConfigurationVersion(team, version); err != nil {
		return false, err
	}
	return c.deleteConfiguration(ctx, team)
}

func (c *Client) ListSandboxes(ctx context.Context) ([]api.Sandbox, error) {
	list := &api.SandboxList{}
	if err := c.client.List(ctx, list); err != nil {
		return nil, err
	}
	return list.Items, nil
}

func (c *Client) GetSandbox(ctx context.Context, name string) (*api.Sandbox, error) {
	box := &api.Sandbox{}
	if err := c.client.Get(ctx, client.ObjectKey{Name: name}, box); err != nil {
		return nil, err
	}
	return box, nil
}

func (c *Client) CreateSandbox(ctx context.Context, box *api.Sandbox) (*api.Sandbox, error) {
	if err := c.client.Create(ctx, box, client.FieldValidation(metav1.FieldValidationStrict)); err != nil {
		return nil, err
	}
	return box, nil
}

func (c *Client) UpdateSandboxSpec(ctx context.Context, name string, spec api.SandboxSpec, version ConfigurationVersion) (*api.Sandbox, error) {
	box, _, err := c.UpdateSandboxSpecChanges(ctx, name, spec, version)
	return box, err
}

// UpdateSandboxSpecChanges is UpdateSandboxSpec, and also returns what the
// update changes, as UpdateTeamSpecChanges does.
func (c *Client) UpdateSandboxSpecChanges(ctx context.Context, name string, spec api.SandboxSpec, version ConfigurationVersion) (*api.Sandbox, SpecChanges, error) {
	return c.updateSandboxSpecChanges(ctx, name, spec, version, false)
}

// UpdateSandboxSpecPreservingPool updates a Sandbox while keeping its existing
// spec.pool when the caller omitted pool from the update payload.
func (c *Client) UpdateSandboxSpecPreservingPool(ctx context.Context, name string, spec api.SandboxSpec, version ConfigurationVersion) (*api.Sandbox, SpecChanges, error) {
	return c.updateSandboxSpecChanges(ctx, name, spec, version, true)
}

func (c *Client) updateSandboxSpecChanges(ctx context.Context, name string, spec api.SandboxSpec, version ConfigurationVersion, preservePool bool) (*api.Sandbox, SpecChanges, error) {
	box, err := c.GetSandbox(ctx, name)
	if err != nil {
		return nil, SpecChanges{}, err
	}
	before := box.DeepCopy()
	desired := *spec.DeepCopy()
	if preservePool {
		desired.Pool = before.Spec.Pool
	}
	box.Spec = desired
	changes, err := c.updateConfiguration(ctx, before, box, before.Spec, box.Spec, func() error {
		return checkConfigurationVersion(box, version)
	})
	if err != nil {
		return nil, changes, err
	}
	return box, changes, nil
}

// DeleteSandbox deletes the Sandbox that the caller read, and reports an
// observed deletion as DeleteTeam does.
func (c *Client) DeleteSandbox(ctx context.Context, name string, version ConfigurationVersion) (observed bool, err error) {
	box, err := c.GetSandbox(ctx, name)
	if err != nil {
		return false, err
	}
	if err := checkConfigurationVersion(box, version); err != nil {
		return false, err
	}
	return c.deleteConfiguration(ctx, box)
}
