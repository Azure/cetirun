// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/base64"
	"fmt"
	"io"
	"reflect"
	"slices"
	"strconv"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/cetiadmin"
	admissionv1 "k8s.io/api/admission/v1"
	corev1 "k8s.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
	strictjson "sigs.k8s.io/json"
)

// pendingRevisionStatuses are the Helm statuses that the repair helper of
// CetiAdmin marks failed.
var pendingRevisionStatuses = []string{"pending-install", "pending-upgrade", "pending-rollback"}

// cetiAdminHelmWrite lets CetiAdmin only mark the held pending revision
// failed. The Operator applies the release when the handoff ends, and a native
// Helm rollback or upgrade would also patch release objects that CetiAdmin
// may not write, so CetiAdmin creates no revision and writes no other object.
func (h *CetiAdminHandler) cetiAdminHelmWrite(ctx context.Context, request admission.Request, agent *api.Agent, target cetiadmin.TargetIdentity) admission.Response {
	if request.Operation != admissionv1.Update || request.Resource.Group != "" || request.Resource.Resource != "secrets" {
		return admission.Denied("in Held, CetiAdmin only marks the held pending Helm revision failed; the Operator writes the release")
	}
	if _, err := h.heldMaintenanceTarget(ctx, agent, target); err != nil {
		return admission.Denied("direct Helm writes require the current protected Held snapshot")
	}
	return cetiAdminRevisionRepair(request, agent)
}

func cetiAdminRevisionRepair(request admission.Request, agent *api.Agent) admission.Response {
	var next, old corev1.Secret
	if decodeJSON(request.Object.Raw, &next, false) != nil {
		return admission.Denied("invalid Helm revision Secret")
	}
	payload, revision, err := decodeMaintenanceRelease(&next, agent)
	if err != nil {
		return admission.Denied(err.Error())
	}
	if decodeJSON(request.OldObject.Raw, &old, false) != nil || !matchingObjectIdentity(&next, &old) {
		return admission.Denied("Helm revision updates require the current Secret UID and version")
	}
	previous, _, err := decodeMaintenanceRelease(&old, agent)
	if err != nil {
		return admission.Denied("existing Helm revision is not recognized")
	}
	if revision != agent.Status.HelmMaintenance.Revision || !slices.Contains(pendingRevisionStatuses, old.Labels["status"]) || next.Labels["status"] != "failed" {
		return admission.Denied("CetiAdmin only marks the held pending Helm revision failed")
	}
	for _, object := range []map[string]any{payload, previous} {
		info, _ := object["info"].(map[string]any)
		delete(info, "status")
		delete(info, "description")
	}
	next.Data["release"] = old.Data["release"]
	next.Labels["status"] = old.Labels["status"]
	next.ManagedFields = old.ManagedFields
	if !reflect.DeepEqual(previous, payload) || !reflect.DeepEqual(next, old) {
		return admission.Denied("the repair of a Helm revision may change only its status and description")
	}
	return admission.Allowed("the held pending Helm revision is marked failed")
}

func decodeMaintenanceRelease(secret *corev1.Secret, agent *api.Agent) (map[string]any, int64, error) {
	failure := fmt.Errorf("Helm revision must use the fixed Secret format and matching release, namespace, revision and status")
	if secret.Type != "helm.sh/release.v1" || secret.Labels["owner"] != "helm" || secret.Labels["name"] != agent.Status.HelmReleaseName ||
		secret.Namespace != agent.Status.Namespace || len(secret.Data["release"]) > 2<<20 {
		return nil, 0, failure
	}
	revision, err := strconv.ParseInt(secret.Labels["version"], 10, 64)
	if err != nil || revision < 1 || secret.Name != fmt.Sprintf("sh.helm.release.v1.%s.v%d", agent.Status.HelmReleaseName, revision) {
		return nil, 0, failure
	}
	compressed, err := base64.StdEncoding.DecodeString(string(secret.Data["release"]))
	if err != nil {
		return nil, 0, failure
	}
	reader, err := gzip.NewReader(bytes.NewReader(compressed))
	if err != nil {
		return nil, 0, failure
	}
	data, readErr := io.ReadAll(io.LimitReader(reader, (8<<20)+1))
	closeErr := reader.Close()
	var payload map[string]any
	if readErr != nil || closeErr != nil || len(data) > 8<<20 {
		return nil, 0, failure
	}
	problems, err := strictjson.UnmarshalStrict(data, &payload, strictjson.DisallowDuplicateFields)
	if err != nil || len(problems) != 0 {
		return nil, 0, failure
	}
	info, _ := payload["info"].(map[string]any)
	version, _ := payload["version"].(int64)
	if version != revision || payload["name"] != agent.Status.HelmReleaseName ||
		payload["namespace"] != secret.Namespace || info["status"] != secret.Labels["status"] {
		return nil, 0, failure
	}
	return payload, revision, nil
}
