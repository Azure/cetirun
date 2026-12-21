// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// Package sandboxcatalog exposes the Portal's read-only Sandbox selection
// inventory without exposing the Operator's internal platform implementation.
package sandboxcatalog

import (
	"context"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxplatform"
	corev1 "k8s.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// StorageClass is an approved current StorageClass that may be selected for
// Sandbox HOME. It is not a readiness guarantee for a subsequent write.
type StorageClass struct {
	Name                 string `json:"name"`
	Provisioner          string `json:"provisioner"`
	AllowVolumeExpansion bool   `json:"allowVolumeExpansion"`
}

// PoolStatus describes the observed cluster readiness of a named Sandbox pool.
type PoolStatus struct {
	Ready          bool   `json:"ready"`
	ReadyNodeCount int    `json:"readyNodeCount"`
	Reason         string `json:"reason,omitempty"`
	Message        string `json:"message,omitempty"`
}

// Pool describes one available named Sandbox pool's allowed HOME storage,
// access modes, skills support, and optional observed cluster readiness.
type Pool struct {
	Name                      string                              `json:"name"`
	Type                      api.SandboxType                     `json:"type"`
	AllowedHomeStorageClasses []string                            `json:"allowedHomeStorageClasses"`
	HomeAccessModes           []corev1.PersistentVolumeAccessMode `json:"homeAccessModes"`
	SkillsStorage             bool                                `json:"skillsStorage"`
	Status                    *PoolStatus                         `json:"status,omitempty"`
}

// Options contains approved HOME storage choices, runtime-declared HOME access
// modes, optional per-runtime default StorageClass allowlists, and optional
// named pool options. Empty core collections are always represented as empty
// collections.
type Options struct {
	StorageClasses            []StorageClass                                          `json:"storageClasses"`
	HomeAccessModes           map[api.SandboxType][]corev1.PersistentVolumeAccessMode `json:"homeAccessModes"`
	AllowedHomeStorageClasses map[api.SandboxType][]string                            `json:"allowedHomeStorageClasses,omitempty"`
	Pools                     []Pool                                                  `json:"pools,omitempty"`
}

// Reader reads one explicit platform configuration ConfigMap.
type Reader struct {
	APIReader client.Reader
	Namespace string
	Name      string
	Now       func() time.Time
}

// StorageOptions returns the currently usable approved StorageClasses.
func (r Reader) StorageOptions(ctx context.Context) (Options, error) {
	options, err := (&sandboxplatform.KubernetesSource{APIReader: r.APIReader, Namespace: r.Namespace, Name: r.Name, Now: r.Now}).StorageOptions(ctx)
	if err != nil {
		return Options{StorageClasses: []StorageClass{}, HomeAccessModes: map[api.SandboxType][]corev1.PersistentVolumeAccessMode{}}, err
	}
	result := Options{
		StorageClasses:  make([]StorageClass, 0, len(options.StorageClasses)),
		HomeAccessModes: make(map[api.SandboxType][]corev1.PersistentVolumeAccessMode, len(options.HomeAccessModes)),
	}
	for _, option := range options.StorageClasses {
		result.StorageClasses = append(result.StorageClasses, StorageClass{Name: option.Name, Provisioner: option.Provisioner, AllowVolumeExpansion: option.AllowVolumeExpansion})
	}
	for kind, modes := range options.HomeAccessModes {
		result.HomeAccessModes[kind] = make([]corev1.PersistentVolumeAccessMode, len(modes))
		copy(result.HomeAccessModes[kind], modes)
	}
	if len(options.AllowedHomeStorageClasses) != 0 {
		result.AllowedHomeStorageClasses = make(map[api.SandboxType][]string, len(options.AllowedHomeStorageClasses))
		for kind, classes := range options.AllowedHomeStorageClasses {
			allowed := make([]string, len(classes))
			copy(allowed, classes)
			result.AllowedHomeStorageClasses[kind] = allowed
		}
	}
	if len(options.Pools) != 0 {
		result.Pools = make([]Pool, 0, len(options.Pools))
		for _, pool := range options.Pools {
			allowed := make([]string, len(pool.AllowedHomeStorageClasses))
			copy(allowed, pool.AllowedHomeStorageClasses)
			modes := make([]corev1.PersistentVolumeAccessMode, len(pool.HomeAccessModes))
			copy(modes, pool.HomeAccessModes)
			var status *PoolStatus
			if pool.Status != nil {
				status = &PoolStatus{
					Ready:          pool.Status.Ready,
					ReadyNodeCount: pool.Status.ReadyNodeCount,
					Reason:         pool.Status.Reason,
					Message:        pool.Status.Message,
				}
			}
			result.Pools = append(result.Pools, Pool{
				Name:                      pool.Name,
				Type:                      pool.Type,
				AllowedHomeStorageClasses: allowed,
				HomeAccessModes:           modes,
				SkillsStorage:             pool.SkillsStorage,
				Status:                    status,
			})
		}
	}
	return result, nil
}
