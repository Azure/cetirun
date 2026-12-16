// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"context"
	"fmt"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/cetiadmin"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	storagev1 "k8s.io/api/storage/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
)

// nfsProvisioner is the CSI driver of NFS StorageClasses. The export's file system bounds the space of such a claim,
// so its size is nominal and a larger request adds no space.
const nfsProvisioner = "nfs.csi.k8s.io"

func (h *CetiAdminHandler) cetiAdminPVCGrowth(ctx context.Context, request admission.Request, agent *api.Agent, target cetiadmin.TargetIdentity) admission.Response {
	response := cetiAdminPVCGrowth(request)
	if !response.Allowed {
		return response
	}
	var previous corev1.PersistentVolumeClaim
	if decodeJSON(request.OldObject.Raw, &previous, false) != nil || previous.Name != request.Name || previous.Namespace != target.Namespace.Name {
		return admission.Denied("PVC expansion requires the target runtime claim")
	}
	current := &corev1.PersistentVolumeClaim{}
	if h.reader.Get(ctx, client.ObjectKeyFromObject(&previous), current) != nil || !matchingObjectIdentity(&previous, current) {
		return admission.Denied("PVC expansion requires the current claim UID and resourceVersion")
	}
	if cetiAdminAgentOwner(current, agent) {
		return h.cetiAdminHomeGrowth(ctx, current, agent, response)
	}
	workload := &appsv1.StatefulSet{}
	key := client.ObjectKey{Namespace: target.Namespace.Name, Name: "cetirun-" + agent.Name}
	if h.reader.Get(ctx, key, workload) != nil || workload.UID == "" || workload.DeletionTimestamp != nil {
		return admission.Denied("PVC expansion cannot confirm the current runtime workload")
	}
	owned := cetiAdminAgentOwner(workload, agent) || (len(workload.OwnerReferences) == 0 &&
		workload.Annotations["meta.helm.sh/release-name"] == target.Release &&
		workload.Annotations["meta.helm.sh/release-namespace"] == target.Namespace.Name &&
		workload.Labels["app.kubernetes.io/managed-by"] == "Helm")
	if !owned {
		return admission.Denied("PVC expansion requires a runtime owned by the current Agent")
	}
	for _, claim := range workload.Spec.VolumeClaimTemplates {
		if claim.Name+"-"+workload.Name+"-0" == current.Name {
			return h.cetiAdminHomeGrowth(ctx, current, agent, response)
		}
	}
	for _, volume := range workload.Spec.Template.Spec.Volumes {
		if volume.PersistentVolumeClaim != nil && volume.PersistentVolumeClaim.ClaimName == current.Name {
			return h.cetiAdminHomeGrowth(ctx, current, agent, response)
		}
	}
	return admission.Denied("PVC expansion requires a claim owned or referenced by the target runtime")
}

// cetiAdminHomeGrowth refuses growth that adds no usable space. The administrator of a named pool manages the
// storage of its Agents, and the size of an NFS claim is nominal. CetiAdmin escalates these requests instead.
func (h *CetiAdminHandler) cetiAdminHomeGrowth(ctx context.Context, claim *corev1.PersistentVolumeClaim, agent *api.Agent, allowed admission.Response) admission.Response {
	if agent.Spec.SandboxRef != "" || agent.Status.Sandbox != nil {
		box := &api.Sandbox{}
		if agent.Spec.SandboxRef == "" || h.reader.Get(ctx, client.ObjectKey{Name: agent.Spec.SandboxRef}, box) != nil || box.UID == "" ||
			(agent.Status.Sandbox != nil && agent.Status.Sandbox.SandboxUID != box.UID) {
			return admission.Denied("PVC expansion cannot confirm the Sandbox of the Agent")
		}
		if box.Spec.Pool != "" {
			return admission.Denied(fmt.Sprintf("PVC expansion is not available for an Agent in named pool %q; escalate to the administrator of the pool", box.Spec.Pool))
		}
	}
	if claim.Spec.StorageClassName == nil || *claim.Spec.StorageClassName == "" {
		return allowed
	}
	class := &storagev1.StorageClass{}
	if h.reader.Get(ctx, client.ObjectKey{Name: *claim.Spec.StorageClassName}, class) != nil || class.UID == "" {
		return admission.Denied("PVC expansion cannot confirm the StorageClass of the claim")
	}
	if class.Provisioner == nfsProvisioner {
		return admission.Denied(fmt.Sprintf("PVC expansion is not available for NFS StorageClass %q, where a larger request adds no space; escalate to the administrator of the storage", class.Name))
	}
	return allowed
}
