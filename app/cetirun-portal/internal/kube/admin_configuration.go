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

func (c *Client) recoverConfigurationUpdate(ctx context.Context, before, after client.Object) error {
	if c.configurationCoordination != nil {
		if err := c.configurationCoordination.RecoverUpdate(ctx, before, after); err != nil {
			return fmt.Errorf("observe recorded configuration update: %w", err)
		}
	}
	return nil
}

func (c *Client) updateConfiguration(ctx context.Context, before, after client.Object) error {
	if c.configurationCoordination != nil {
		if err := c.configurationCoordination.Update(ctx, before, after); err != nil {
			return fmt.Errorf("coordinate configuration update: %w", err)
		}
		if err := c.client.Get(ctx, client.ObjectKeyFromObject(after), after); err != nil {
			// The coordinator confirmed the update; only the read failed.
			return &AppliedError{Err: fmt.Errorf("read coordinated configuration update: %w", err)}
		}
		return nil
	}
	return c.client.Patch(ctx, after, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{}), client.FieldValidation(metav1.FieldValidationStrict))
}

func (c *Client) deleteConfiguration(ctx context.Context, object client.Object) error {
	if c.configurationCoordination != nil {
		return c.configurationCoordination.Delete(ctx, object)
	}
	uid, version := object.GetUID(), object.GetResourceVersion()
	return c.client.Delete(ctx, object, client.Preconditions{UID: &uid, ResourceVersion: &version}, client.PropagationPolicy(metav1.DeletePropagationBackground))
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

// UpdateTeamSpec replaces the complete editable Team configuration using the
// caller's version. A conflict is returned to the administrator, never retried.
func (c *Client) UpdateTeamSpec(ctx context.Context, name string, spec api.TeamSpec, version ConfigurationVersion) (*api.Team, error) {
	team, _, err := c.UpdateTeamSpecChanges(ctx, name, spec, version)
	return team, err
}

// UpdateTeamSpecChanges is UpdateTeamSpec, and also returns the names of the
// spec fields that the update changes. A save without changes has none. Once
// the version check passed, a failed write returns them with its error.
func (c *Client) UpdateTeamSpecChanges(ctx context.Context, name string, spec api.TeamSpec, version ConfigurationVersion) (*api.Team, []string, error) {
	team, err := c.GetTeam(ctx, name)
	if err != nil {
		return nil, nil, err
	}
	before := team.DeepCopy()
	team.Spec = *spec.DeepCopy()
	if err := c.recoverConfigurationUpdate(ctx, before, team); err != nil {
		return nil, nil, err
	}
	if err := checkTeamConfigurationVersion(team, version); err != nil {
		return nil, nil, err
	}
	if equality.Semantic.DeepEqual(before.Spec, team.Spec) {
		return team, nil, nil
	}
	changed := ChangedFields(before.Spec, team.Spec)
	if err := c.updateConfiguration(ctx, before, team); err != nil {
		return nil, changed, err
	}
	return team, changed, nil
}

func (c *Client) DeleteTeam(ctx context.Context, name string, version ConfigurationVersion) error {
	team, err := c.GetTeam(ctx, name)
	if err != nil {
		return err
	}
	if err := checkTeamConfigurationVersion(team, version); err != nil {
		return err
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

// UpdateSandboxSpecChanges is UpdateSandboxSpec, and also returns the names of
// the spec fields that the update changes, as UpdateTeamSpecChanges does.
func (c *Client) UpdateSandboxSpecChanges(ctx context.Context, name string, spec api.SandboxSpec, version ConfigurationVersion) (*api.Sandbox, []string, error) {
	box, err := c.GetSandbox(ctx, name)
	if err != nil {
		return nil, nil, err
	}
	before := box.DeepCopy()
	box.Spec = *spec.DeepCopy()
	if err := c.recoverConfigurationUpdate(ctx, before, box); err != nil {
		return nil, nil, err
	}
	if err := checkConfigurationVersion(box, version); err != nil {
		return nil, nil, err
	}
	if equality.Semantic.DeepEqual(before.Spec, box.Spec) {
		return box, nil, nil
	}
	changed := ChangedFields(before.Spec, box.Spec)
	if err := c.updateConfiguration(ctx, before, box); err != nil {
		return nil, changed, err
	}
	return box, changed, nil
}

func (c *Client) DeleteSandbox(ctx context.Context, name string, version ConfigurationVersion) error {
	box, err := c.GetSandbox(ctx, name)
	if err != nil {
		return err
	}
	if err := checkConfigurationVersion(box, version); err != nil {
		return err
	}
	return c.deleteConfiguration(ctx, box)
}
