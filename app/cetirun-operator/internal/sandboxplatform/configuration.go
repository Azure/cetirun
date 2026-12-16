// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxplatform

import (
	"context"
	"errors"
	"maps"
	"slices"
	"time"

	"k8s.io/apimachinery/pkg/types"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
)

// ErrSourceChanged indicates that a captured source identity has changed.
var ErrSourceChanged = errors.New("Sandbox source identity changed")

type RuntimePrerequisite struct {
	UID     types.UID
	Handler string
}

type StoragePrerequisite struct {
	UID         types.UID
	Provisioner string
}

// PoolConfiguration registers one named Sandbox pool in platform.json v2.
// AllowedTeams constrains workload placement only and never authorizes Portal
// user-to-Team selection.
type PoolConfiguration struct {
	Type                      api.SandboxType        `json:"type"`
	Registration              sandbox.Registration   `json:"registration"`
	Platform                  sandboxpolicy.Platform `json:"platform"`
	AllowedHomeStorageClasses []string               `json:"allowedHomeStorageClasses"`
	AllowedTeams              []string               `json:"allowedTeams,omitempty"`
}

// Snapshot is trusted platform support inventory, not CR status. Empty or stale
// snapshots never imply readiness. It provides neither writer fencing,
// enforcement evidence nor start authorization.
type Snapshot struct {
	ObservedAt     time.Time
	Registrations  map[api.SandboxType]sandbox.Registration
	Platforms      map[api.SandboxType]sandboxpolicy.Platform
	Pools          map[string]PoolConfiguration
	RuntimeClasses map[string]RuntimePrerequisite
	StorageClasses map[string]StoragePrerequisite
}

// Target represents one registered default type or named pool entry.
type Target struct {
	Key          string
	Type         api.SandboxType
	Pool         string
	Registration sandbox.Registration
	Platform     sandboxpolicy.Platform
	HasPlatform  bool
}

// Registry returns the shared (type, pool) lookup view of this snapshot.
func (s Snapshot) Registry() sandbox.Registry {
	return registryFromMaps(s.Registrations, s.Pools)
}

// Registry returns the shared (type, pool) lookup view of this configuration.
func (c Configuration) Registry() sandbox.Registry {
	return registryFromMaps(c.Registrations, c.Pools)
}

func registryFromMaps(registrations map[api.SandboxType]sandbox.Registration, poolConfigs map[string]PoolConfiguration) sandbox.Registry {
	var types map[api.SandboxType]sandbox.Registration
	if len(registrations) != 0 {
		types = make(map[api.SandboxType]sandbox.Registration, len(registrations))
		for kind, reg := range registrations {
			reg.AllowedHomeStorageClasses = slices.Clone(reg.AllowedHomeStorageClasses)
			types[kind] = reg
		}
	}
	var pools map[string]sandbox.PoolRegistration
	if len(poolConfigs) != 0 {
		pools = make(map[string]sandbox.PoolRegistration, len(poolConfigs))
		for name, entry := range poolConfigs {
			pools[name] = sandbox.PoolRegistration{
				Type:                      entry.Type,
				Registration:              entry.Registration,
				AllowedHomeStorageClasses: slices.Clone(entry.AllowedHomeStorageClasses),
				AllowedTeams:              slices.Clone(entry.AllowedTeams),
			}
		}
	}
	return sandbox.Registry{Types: types, Pools: pools}
}

// Lookup resolves a (SandboxType, pool) pair to both its registration and its
// platform declaration without falling back between named pools and default types.
func (s Snapshot) Lookup(kind api.SandboxType, pool string) (sandbox.LookupResult, sandboxpolicy.Platform, bool) {
	result := s.Registry().Lookup(kind, pool)
	if !result.Found || result.TypeMismatch {
		return result, sandboxpolicy.Platform{}, false
	}
	if pool == "" {
		platform, ok := s.Platforms[kind]
		return result, platform, ok
	}
	entry, ok := s.Pools[pool]
	if !ok {
		return result, sandboxpolicy.Platform{}, false
	}
	return result, entry.Platform, true
}

// PlatformFor resolves the platform declaration for a (SandboxType, pool) pair
// without falling back between named pools and default per-type entries.
func (s Snapshot) PlatformFor(kind api.SandboxType, pool string) (sandboxpolicy.Platform, bool) {
	if pool == "" {
		platform, ok := s.Platforms[kind]
		return platform, ok
	}
	entry, ok := s.Pools[pool]
	if !ok || entry.Type != kind {
		return sandboxpolicy.Platform{}, false
	}
	return entry.Platform, true
}

// Targets returns all default per-type entries followed by all named pool
// entries in deterministic sorted order.
func (s Snapshot) Targets() []Target {
	targets := make([]Target, 0, len(s.Registrations)+len(s.Pools))
	for _, kind := range slices.Sorted(maps.Keys(s.Registrations)) {
		platform, ok := s.Platforms[kind]
		targets = append(targets, Target{
			Key: string(kind), Type: kind, Registration: s.Registrations[kind],
			Platform: platform, HasPlatform: ok,
		})
	}
	for _, name := range slices.Sorted(maps.Keys(s.Pools)) {
		entry := s.Pools[name]
		targets = append(targets, Target{
			Key: string(entry.Type) + "/" + name, Type: entry.Type, Pool: name,
			Registration: entry.Registration, Platform: entry.Platform, HasPlatform: true,
		})
	}
	return targets
}

type Source interface {
	// Snapshot returns an immutable, atomically captured support inventory.
	// Grant approvals bind role UID, resourceVersion and normalized rules.
	// Policy assessment and workload consumers must authoritatively verify only
	// their requested grants before use; unrelated roles do not gate capture.
	Snapshot(context.Context) (Snapshot, error)
}

// SandboxTarget captures the platform registration view and observed object
// identities for one Sandbox configuration write without requiring unrelated
// live RuntimeClass or StorageClass pins. Consumers and execution paths still
// require a full Source.Snapshot.
type SandboxTarget struct {
	ObservedAt   time.Time
	Registry     sandbox.Registry
	HomeApproved bool
	Sources      []sandboxworkload.SourceReference
}

// TargetSource validates one Sandbox configuration target (its selected
// registration and HOME StorageClass) without capturing unrelated live pins.
type TargetSource interface {
	SandboxTarget(ctx context.Context, spec api.SandboxSpec) (SandboxTarget, error)
}

// CheckFreshness rejects missing, future-dated or expired observations.
// Nonpositive maxAge values use a 30-second lifetime; the expiry bound is strict.
func CheckFreshness(observedAt, now time.Time, maxAge time.Duration) error {
	if maxAge <= 0 {
		maxAge = 30 * time.Second
	}
	if now.IsZero() || observedAt.IsZero() || observedAt.After(now) || now.Sub(observedAt) >= maxAge {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform snapshot is stale or incomplete")
	}
	return nil
}
