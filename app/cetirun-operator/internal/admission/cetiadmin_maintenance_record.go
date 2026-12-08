// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"reflect"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/cetiadmin"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
)

type cetiAdminMaintenanceRecord struct {
	Version           int                        `json:"version"`
	Target            cetiadmin.TargetIdentity   `json:"target"`
	Request           api.HelmMaintenanceRequest `json:"request"`
	RequestGeneration int64                      `json:"requestGeneration"`
	IntentHash        string                     `json:"intentHash"`
	Phase             api.HelmMaintenancePhase   `json:"phase"`
	ApplyRevision     int                        `json:"applyRevision"`
	PreparedHash      string                     `json:"preparedHash"`
	Resumed           bool                       `json:"resumed"`
	Restoration       *struct {
		Revision     int    `json:"revision"`
		ManifestHash string `json:"manifestHash"`
		Objects      []struct {
			cetiadmin.ManagedResource
			PreviousUID types.UID `json:"previousUID,omitempty"`
		} `json:"objects"`
	} `json:"restoration"`
}

func (h *CetiAdminHandler) readCetiAdminMaintenance(ctx context.Context, agent *api.Agent) (cetiAdminMaintenanceRecord, error) {
	var record cetiAdminMaintenanceRecord
	hash := sha256.Sum256([]byte(agent.UID))
	checkpoint := &corev1.ConfigMap{}
	key := client.ObjectKey{Namespace: h.config.CetiAdmin.Namespace, Name: "cetiadmin-maintenance-" + hex.EncodeToString(hash[:16])}
	if err := h.reader.Get(ctx, key, checkpoint); err != nil {
		return record, err
	}
	if checkpoint.UID == "" || checkpoint.DeletionTimestamp != nil || !cetiAdminAgentOwner(checkpoint, agent) ||
		len(checkpoint.Data) != 1 || len(checkpoint.BinaryData) != 0 || len(checkpoint.Data["maintenance.json"]) > 2<<20 ||
		decodeJSON([]byte(checkpoint.Data["maintenance.json"]), &record, false) != nil || record.Version != 1 ||
		record.Target.Agent != (cetiadmin.ObjectIdentity{Name: agent.Name, UID: agent.UID}) || record.Target.Namespace.UID == "" ||
		record.Target.Release != "cetirun-"+agent.Name || record.Request.RequestID == "" || record.Request.ExpectedRevision < 1 ||
		record.RequestGeneration < 1 || record.IntentHash == "" {
		return record, fmt.Errorf("Helm maintenance checkpoint is unbound or invalid")
	}
	return record, nil
}

func sameCetiAdminMaintenanceTarget(saved, current cetiadmin.TargetIdentity) bool {
	saved.Resources, current.Resources = nil, nil
	return reflect.DeepEqual(saved, current)
}

// maintenanceRecordOrphaned reports whether the Agent of a Helm maintenance
// record is gone or being deleted. Such a record no longer authorizes a Helm
// write, so the garbage collector may remove it.
func (h *CetiAdminHandler) maintenanceRecordOrphaned(ctx context.Context, request admission.Request) bool {
	var record corev1.ConfigMap
	if decodeJSON(request.OldObject.Raw, &record, false) != nil {
		return false
	}
	var owner *metav1.OwnerReference
	for i := range record.OwnerReferences {
		if ref := &record.OwnerReferences[i]; ref.APIVersion == api.GroupVersion.String() && ref.Kind == "Agent" {
			if owner != nil {
				return false
			}
			owner = ref
		}
	}
	if owner == nil || owner.Name == "" || owner.UID == "" {
		return false
	}
	hash := sha256.Sum256([]byte(owner.UID))
	if record.Name != "cetiadmin-maintenance-"+hex.EncodeToString(hash[:16]) {
		return false
	}
	agent := &api.Agent{}
	if err := h.reader.Get(ctx, client.ObjectKey{Name: owner.Name}, agent); err != nil {
		return apierrors.IsNotFound(err)
	}
	return agent.UID != owner.UID || agent.DeletionTimestamp != nil
}

func (h *CetiAdminHandler) heldMaintenanceTarget(ctx context.Context, agent *api.Agent, target cetiadmin.TargetIdentity) (cetiadmin.TargetIdentity, error) {
	if target.Protected || !cetiadmin.MaintenanceHeld(agent) {
		return cetiadmin.TargetIdentity{}, fmt.Errorf("Helm writes require a current Held ordinary runtime")
	}
	record, err := h.readCetiAdminMaintenance(ctx, agent)
	if err != nil {
		return cetiadmin.TargetIdentity{}, err
	}
	if record.Phase != api.HelmMaintenancePhaseHeld || record.Resumed || record.Request != *agent.Spec.Helm.Maintenance ||
		record.RequestGeneration != agent.Generation || !sameCetiAdminMaintenanceTarget(record.Target, target) {
		return cetiadmin.TargetIdentity{}, fmt.Errorf("Helm maintenance snapshot does not match the current request and target")
	}
	namespace := &corev1.Namespace{}
	if err := h.reader.Get(ctx, client.ObjectKey{Name: target.Namespace.Name}, namespace); err != nil {
		return cetiadmin.TargetIdentity{}, err
	}
	if namespace.UID != target.Namespace.UID || namespace.DeletionTimestamp != nil ||
		namespace.Labels["app.kubernetes.io/managed-by"] != "cetirun-operator" ||
		namespace.Annotations[cetiadmin.MaintenanceAgentName] != agent.Name ||
		namespace.Annotations[cetiadmin.MaintenanceAgentUID] != string(agent.UID) ||
		namespace.Annotations[cetiadmin.MaintenanceRequestID] != record.Request.RequestID {
		return cetiadmin.TargetIdentity{}, fmt.Errorf("Helm maintenance startup markers do not match the snapshot")
	}
	return record.Target, nil
}
