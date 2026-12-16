// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"fmt"
	"log/slog"
	"net/http"
	"slices"
	"strings"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/sandboxcatalog"
	"k8s.io/apimachinery/pkg/util/validation"
)

type sandboxStorageOptionsDTO struct {
	sandboxcatalog.Options
	DefaultStorageClassName string `json:"defaultStorageClassName"`
}

func validSandboxType(kind api.SandboxType) bool {
	return kind == api.SandboxKata || kind == api.SandboxGVisor || kind == api.SandboxContainer
}

// GetStorageOptions supplies administrator-only form choices. When optional
// type and pool query parameters are provided, StorageClasses and
// homeAccessModes are filtered to that exact (type, pool) registration.
func (h *AdminSandboxHandler) GetStorageOptions(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	query := r.URL.Query()
	_, hasType := query["type"]
	_, hasPool := query["pool"]
	rawType := strings.TrimSpace(query.Get("type"))
	rawPool := strings.TrimSpace(query.Get("pool"))
	if hasPool && rawPool != "" && len(validation.IsDNS1123Label(rawPool)) != 0 {
		writeError(w, http.StatusBadRequest, "invalid_sandbox", "pool must be a DNS-1123 label")
		return
	}
	if rawPool != "" && rawType == "" {
		writeError(w, http.StatusBadRequest, "invalid_sandbox", "type is required when filtering by pool")
		return
	}
	if hasType && !validSandboxType(api.SandboxType(rawType)) {
		writeError(w, http.StatusBadRequest, "invalid_sandbox", "type must be kata, gvisor or container")
		return
	}
	if h.Config.SandboxStoragePlatformNamespace == "" || h.Config.SandboxStoragePlatformConfigMapName == "" {
		writeError(w, http.StatusServiceUnavailable, "sandbox_storage_not_configured", "Sandbox storage options are not configured. Configure the Portal to read the Operator's approved platform configuration.")
		return
	}
	var (
		options sandboxcatalog.Options
		err     error
	)
	if rawType != "" {
		options, _, err = h.Kube.GetSandboxTargetStorageOptions(r.Context(), h.Config.SandboxStoragePlatformNamespace, h.Config.SandboxStoragePlatformConfigMapName, api.SandboxType(rawType), rawPool)
	} else {
		options, err = h.Kube.GetSandboxStorageOptions(r.Context(), h.Config.SandboxStoragePlatformNamespace, h.Config.SandboxStoragePlatformConfigMapName)
	}
	if err != nil {
		slog.Error("admin: read Sandbox storage options", "error", err)
		writeError(w, http.StatusServiceUnavailable, "sandbox_storage_unavailable", "Unable to load approved Sandbox storage options. Retry or ask the platform administrator to check the configuration and Portal read permissions.")
		return
	}
	defaultName := h.Config.SandboxStorageDefaultClassName
	if !slices.ContainsFunc(options.StorageClasses, func(option sandboxcatalog.StorageClass) bool { return option.Name == defaultName }) {
		defaultName = ""
	}
	writeJSON(w, http.StatusOK, sandboxStorageOptionsDTO{Options: options, DefaultStorageClassName: defaultName})
}

func (h *AdminSandboxHandler) sandboxStorageConfigured() bool {
	return h.Config.SandboxStoragePlatformNamespace != "" || h.Config.SandboxStoragePlatformConfigMapName != ""
}

func (h *AdminSandboxHandler) validateTargetStorage(w http.ResponseWriter, r *http.Request, spec api.SandboxSpec) bool {
	if !h.sandboxStorageConfigured() {
		return true
	}
	if h.Config.SandboxStoragePlatformNamespace == "" || h.Config.SandboxStoragePlatformConfigMapName == "" {
		writeError(w, http.StatusServiceUnavailable, "sandbox_storage_not_configured", "Sandbox storage options are not configured. Configure the Portal to read the Operator's approved platform configuration.")
		return false
	}
	filtered, target, err := h.Kube.GetSandboxTargetStorageOptions(r.Context(), h.Config.SandboxStoragePlatformNamespace, h.Config.SandboxStoragePlatformConfigMapName, spec.Type, spec.Pool)
	if err != nil {
		slog.Error("admin: read Sandbox storage options", "error", err)
		writeError(w, http.StatusServiceUnavailable, "sandbox_storage_unavailable", "Unable to load approved Sandbox storage options. Retry or ask the platform administrator to check the configuration and Portal read permissions.")
		return false
	}
	if !target.Registered {
		switch {
		case spec.Pool != "" && target.PoolTypeMismatch:
			writeError(w, http.StatusUnprocessableEntity, "invalid_sandbox", fmt.Sprintf("spec.type: %s does not match registered pool %q", spec.Type, spec.Pool))
		case spec.Pool != "":
			writeError(w, http.StatusUnprocessableEntity, "invalid_sandbox", fmt.Sprintf("spec.pool: pool %q is not registered", spec.Pool))
		default:
			writeError(w, http.StatusUnprocessableEntity, "invalid_sandbox", fmt.Sprintf("spec.type: runtime %q is not registered", spec.Type))
		}
		return false
	}
	if !slices.ContainsFunc(target.StorageClasses, func(option sandboxcatalog.StorageClass) bool {
		return option.Name == spec.Storage.Home.StorageClassName
	}) {
		if spec.Pool != "" {
			writeError(w, http.StatusUnprocessableEntity, "invalid_sandbox", fmt.Sprintf("spec.storage.home.storageClassName: StorageClass %q is not approved for pool %q", spec.Storage.Home.StorageClassName, spec.Pool))
		} else if _, restricted := filtered.AllowedHomeStorageClasses[spec.Type]; restricted {
			writeError(w, http.StatusUnprocessableEntity, "invalid_sandbox", fmt.Sprintf("spec.storage.home.storageClassName: StorageClass %q is not approved for the %s runtime", spec.Storage.Home.StorageClassName, spec.Type))
		} else {
			writeError(w, http.StatusUnprocessableEntity, "invalid_sandbox", fmt.Sprintf("spec.storage.home.storageClassName: StorageClass %q is not approved", spec.Storage.Home.StorageClassName))
		}
		return false
	}
	if !slices.Contains(target.HomeAccessModes, spec.Storage.Home.AccessMode) {
		if spec.Pool != "" {
			writeError(w, http.StatusUnprocessableEntity, "invalid_sandbox", fmt.Sprintf("spec.storage.home.accessMode: access mode %q is not supported by pool %q", spec.Storage.Home.AccessMode, spec.Pool))
		} else {
			writeError(w, http.StatusUnprocessableEntity, "invalid_sandbox", fmt.Sprintf("spec.storage.home.accessMode: access mode %q is not supported by the %s runtime", spec.Storage.Home.AccessMode, spec.Type))
		}
		return false
	}
	return true
}
