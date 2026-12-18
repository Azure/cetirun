// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"slices"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/sandboxcatalog"
	corev1 "k8s.io/api/core/v1"
)

// SandboxTargetStorageOptions describes the approved HOME StorageClasses,
// access modes, and optional observed pool readiness for a (type, pool) target.
type SandboxTargetStorageOptions struct {
	Registered       bool
	PoolTypeMismatch bool
	StorageClasses   []sandboxcatalog.StorageClass
	HomeAccessModes  []corev1.PersistentVolumeAccessMode
	PoolStatus       *sandboxcatalog.PoolStatus
}

// GetSandboxStorageOptions reads approved choices through the same strict
// platform configuration parser as the Operator. c.client is a direct client.
func (c *Client) GetSandboxStorageOptions(ctx context.Context, namespace, name string) (sandboxcatalog.Options, error) {
	reader := sandboxcatalog.Reader{APIReader: c.client, Namespace: namespace, Name: name}
	return reader.StorageOptions(ctx)
}

// GetSandboxTargetStorageOptions reads the platform catalog and returns options
// filtered to the requested (type, pool) Sandbox target.
func (c *Client) GetSandboxTargetStorageOptions(ctx context.Context, namespace, name string, sandboxType api.SandboxType, pool string) (sandboxcatalog.Options, SandboxTargetStorageOptions, error) {
	options, err := c.GetSandboxStorageOptions(ctx, namespace, name)
	if err != nil {
		return options, SandboxTargetStorageOptions{}, err
	}
	filtered, target := FilterSandboxStorageOptions(options, sandboxType, pool)
	return filtered, target, nil
}

// FilterSandboxStorageOptions projects the approved StorageClasses and HOME
// access modes registered for a specific (type, pool) pair without falling back
// to default type entries when a named pool is requested.
func FilterSandboxStorageOptions(options sandboxcatalog.Options, sandboxType api.SandboxType, pool string) (sandboxcatalog.Options, SandboxTargetStorageOptions) {
	target := SandboxTargetStorageOptions{
		StorageClasses:  []sandboxcatalog.StorageClass{},
		HomeAccessModes: []corev1.PersistentVolumeAccessMode{},
	}
	if pool == "" {
		modes := slices.Clone(options.HomeAccessModes[sandboxType])
		if len(modes) > 0 {
			target.Registered = true
			if allowed, restricted := options.AllowedHomeStorageClasses[sandboxType]; restricted {
				for _, sc := range options.StorageClasses {
					if slices.Contains(allowed, sc.Name) {
						target.StorageClasses = append(target.StorageClasses, sc)
					}
				}
			} else {
				target.StorageClasses = slices.Clone(options.StorageClasses)
			}
			target.HomeAccessModes = modes
		}
	} else {
		for _, entry := range options.Pools {
			if entry.Name != pool {
				continue
			}
			if entry.Type != sandboxType {
				target.PoolTypeMismatch = true
				break
			}
			target.Registered = true
			for _, sc := range options.StorageClasses {
				if slices.Contains(entry.AllowedHomeStorageClasses, sc.Name) {
					target.StorageClasses = append(target.StorageClasses, sc)
				}
			}
			target.HomeAccessModes = slices.Clone(entry.HomeAccessModes)
			if entry.Status != nil {
				copied := *entry.Status
				target.PoolStatus = &copied
			}
			break
		}
	}
	filteredModes := map[api.SandboxType][]corev1.PersistentVolumeAccessMode{}
	var filteredAllowed map[api.SandboxType][]string
	if target.Registered {
		filteredModes[sandboxType] = slices.Clone(target.HomeAccessModes)
		if pool == "" {
			if allowed, restricted := options.AllowedHomeStorageClasses[sandboxType]; restricted {
				copied := make([]string, len(allowed))
				copy(copied, allowed)
				filteredAllowed = map[api.SandboxType][]string{sandboxType: copied}
			}
		}
	}
	filtered := sandboxcatalog.Options{
		StorageClasses:            slices.Clone(target.StorageClasses),
		HomeAccessModes:           filteredModes,
		AllowedHomeStorageClasses: filteredAllowed,
		Pools:                     cloneCatalogPools(options.Pools),
	}
	return filtered, target
}

func cloneCatalogPools(pools []sandboxcatalog.Pool) []sandboxcatalog.Pool {
	if len(pools) == 0 {
		return nil
	}
	out := make([]sandboxcatalog.Pool, len(pools))
	for i, pool := range pools {
		var status *sandboxcatalog.PoolStatus
		if pool.Status != nil {
			copied := *pool.Status
			status = &copied
		}
		out[i] = sandboxcatalog.Pool{
			Name:                      pool.Name,
			Type:                      pool.Type,
			AllowedHomeStorageClasses: slices.Clone(pool.AllowedHomeStorageClasses),
			HomeAccessModes:           slices.Clone(pool.HomeAccessModes),
			SkillsStorage:             pool.SkillsStorage,
			Status:                    status,
		}
	}
	return out
}
