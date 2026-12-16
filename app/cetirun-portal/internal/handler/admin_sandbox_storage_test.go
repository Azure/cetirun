// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/Azure/CetiRun/app/cetirun-portal/internal/config"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	corev1 "k8s.io/api/core/v1"
	storagev1 "k8s.io/api/storage/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func storageOptionsFixture() (*corev1.ConfigMap, *storagev1.StorageClass, config.Config) {
	cm := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "sandbox-platform", Namespace: "operator-system", UID: "platform-uid"},
		Data: map[string]string{"platform.json": `{"version":"v1","registrations":{},"platforms":{},"runtimeClasses":{},"storageClasses":{"example-csi":{"UID":"storage-uid","Provisioner":"csi.example.com"}}}`}}
	sc := &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "example-csi", UID: "storage-uid"}, Provisioner: "csi.example.com", AllowVolumeExpansion: ptr.To(true)}
	cfg := config.Config{SandboxStoragePlatformNamespace: cm.Namespace, SandboxStoragePlatformConfigMapName: cm.Name, SandboxStorageDefaultClassName: sc.Name}
	return cm, sc, cfg
}

func TestAdminSandboxStorageOptions(t *testing.T) {
	for _, tc := range []struct {
		name, defaultName, wantDefault string
		missing                        bool
	}{
		{name: "approved default", defaultName: "example-csi", wantDefault: "example-csi"},
		{name: "no default"},
		{name: "unapproved default", defaultName: "unapproved"},
		{name: "missing default", defaultName: "example-csi", missing: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cm, sc, cfg := storageOptionsFixture()
			cfg.SandboxStorageDefaultClassName = tc.defaultName
			objects := []client.Object{cm}
			if !tc.missing {
				objects = append(objects, sc)
			}
			h := &AdminSandboxHandler{Kube: kube.NewClient(newFakeClient(objects...)), Config: cfg}
			w := httptest.NewRecorder()
			h.GetStorageOptions(w, httptest.NewRequest(http.MethodGet, "/api/v1/admin/sandbox-storage-options", nil))
			if w.Code != http.StatusOK || w.Header().Get("Cache-Control") != "no-store" {
				t.Fatalf("status=%d headers=%v body=%s", w.Code, w.Header(), w.Body.String())
			}
			var dto sandboxStorageOptionsDTO
			if err := json.Unmarshal(w.Body.Bytes(), &dto); err != nil {
				t.Fatal(err)
			}
			if dto.DefaultStorageClassName != tc.wantDefault || dto.StorageClasses == nil || dto.HomeAccessModes == nil {
				t.Fatalf("unexpected options: %s", w.Body.String())
			}
			if tc.missing {
				if len(dto.StorageClasses) != 0 {
					t.Fatal("missing class remains selectable")
				}
			} else if len(dto.StorageClasses) != 1 || dto.StorageClasses[0].Name != sc.Name || dto.StorageClasses[0].Provisioner != sc.Provisioner || !dto.StorageClasses[0].AllowVolumeExpansion {
				t.Fatalf("storage details not projected: %s", w.Body.String())
			}
			if strings.Contains(w.Body.String(), "storage-uid") || strings.Contains(w.Body.String(), "platform.json") {
				t.Fatalf("internal configuration leaked: %s", w.Body.String())
			}
		})
	}
}

func TestAdminSandboxStorageOptionsUnavailable(t *testing.T) {
	for _, problem := range []string{"unconfigured", "missing config", "malformed config", "read failure"} {
		t.Run(problem, func(t *testing.T) {
			cm, sc, cfg := storageOptionsFixture()
			if problem == "malformed config" {
				cm.Data["platform.json"] = `{"unexpected":"diagnostic-example"}`
			}
			objects := []client.Object{sc}
			if problem != "missing config" {
				objects = append(objects, cm)
			}
			if problem == "unconfigured" {
				cfg = config.Config{}
			}
			kc := newFakeClient(objects...)
			if problem == "read failure" {
				kc = interceptor.NewClient(kc.(client.WithWatch), interceptor.Funcs{Get: func(context.Context, client.WithWatch, client.ObjectKey, client.Object, ...client.GetOption) error {
					return fmt.Errorf("diagnostic-example: backend read failed")
				}})
			}
			h := &AdminSandboxHandler{Kube: kube.NewClient(kc), Config: cfg}
			w := httptest.NewRecorder()
			h.GetStorageOptions(w, httptest.NewRequest(http.MethodGet, "/api/v1/admin/sandbox-storage-options", nil))
			if w.Code != http.StatusServiceUnavailable || w.Header().Get("Cache-Control") != "no-store" || strings.Contains(w.Body.String(), "diagnostic-example") {
				t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
			}
		})
	}
}

func TestAdminSandboxStorageOptionsRefreshesApproval(t *testing.T) {
	cm, sc, cfg := storageOptionsFixture()
	kc := newFakeClient(cm, sc)
	h := &AdminSandboxHandler{Kube: kube.NewClient(kc), Config: cfg}
	for _, wantCount := range []int{1, 0} {
		w := httptest.NewRecorder()
		h.GetStorageOptions(w, httptest.NewRequest(http.MethodGet, "/api/v1/admin/sandbox-storage-options", nil))
		var dto sandboxStorageOptionsDTO
		if err := json.Unmarshal(w.Body.Bytes(), &dto); err != nil || w.Code != http.StatusOK || len(dto.StorageClasses) != wantCount {
			t.Fatalf("stale options: status=%d body=%s error=%v", w.Code, w.Body.String(), err)
		}
		if wantCount == 1 {
			current := &corev1.ConfigMap{}
			if err := kc.Get(context.Background(), client.ObjectKeyFromObject(cm), current); err != nil {
				t.Fatal(err)
			}
			current.Data["platform.json"] = `{"version":"v1","registrations":{},"platforms":{},"runtimeClasses":{},"storageClasses":{}}`
			if err := kc.Update(context.Background(), current); err != nil {
				t.Fatal(err)
			}
		}
	}
}

func multiPoolStorageFixture() (*corev1.ConfigMap, []client.Object, config.Config) {
	platformJSON := `{
		"version": "v2",
		"registrations": {
			"kata": {
				"Capabilities": {
					"runtimeClassName": "kata-vm-isolation",
					"revision": "kata-rev",
					"hostResourceLimits": true,
					"readOnlyRootFilesystem": true,
					"homeAccessModes": ["ReadWriteOncePod"],
					"ipFamilies": ["IPv4"],
					"protocols": ["TCP", "UDP"],
					"guestExternalNetwork": true,
					"denyPrecedence": true,
					"nodeTraffic": true,
					"dnsIPRestrictions": true,
					"authenticatedIngress": true,
					"disabledIngress": true,
					"enforcementObservation": true,
					"restrictiveFailure": true
				},
				"Available": true
			}
		},
		"platforms": {
			"kata": {
				"adapter": {"name": "azure-cni-overlay-cilium", "revision": "kata-net", "qualified": true, "available": true},
				"topology": {
					"revision": "top-kata", "managedPeersComplete": true,
					"podCIDRs": ["10.244.0.0/16"], "serviceCIDRs": ["10.96.0.0/16"], "nodeCIDRs": ["10.240.0.0/16"],
					"managementCIDRs": ["10.1.0.0/24"], "metadataCIDRs": ["169.254.169.254/32"],
					"dnsResolverIPs": ["10.96.0.10"],
					"dns": [{"name": "kube-dns", "namespace": "kube-system", "uid": "dns-uid", "ips": ["10.96.0.10"]}],
					"gateway": [{"peer": {"name": "gw", "namespace": "cetirun-system", "uid": "gw-uid", "ips": ["10.96.1.10"]}, "ports": [{"port": 4000, "protocol": "TCP"}]}],
					"ingress": [{"peer": {"name": "ing", "namespace": "aks-istio-ingress", "uid": "ing-uid", "ips": ["10.96.1.20"]}, "ports": [{"port": 8080, "protocol": "TCP"}]}]
				}
			}
		},
		"pools": {
			"flex-site-a": {
				"type": "container",
				"registration": {
					"Capabilities": {
						"profile": "native-single-start",
						"runtimeClassName": "flex-site-a",
						"revision": "rev-a",
						"hostResourceLimits": true,
						"perContainerResourceLimits": true,
						"requirePerContainerResourceLimits": true,
						"readOnlyRootFilesystem": true,
						"homeAccessModes": ["ReadWriteOncePod"],
						"ipFamilies": ["IPv4"],
						"protocols": ["TCP", "UDP"],
						"guestExternalNetwork": true,
						"denyPrecedence": true,
						"nodeTraffic": true,
						"dnsIPRestrictions": true,
						"authenticatedIngress": true,
						"disabledIngress": true,
						"skillsStorage": false
					},
					"Available": true
				},
				"platform": {
					"adapter": {"name": "cilium", "revision": "1.20.5", "available": true},
					"topology": {
						"revision": "top-a", "managedPeersComplete": true,
						"podCIDRs": ["10.83.0.0/16"], "serviceCIDRs": ["10.84.0.0/16"], "nodeCIDRs": ["10.81.0.0/16"],
						"managementCIDRs": ["10.90.1.0/24"], "metadataCIDRs": ["169.254.169.254/32"],
						"dnsResolverIPs": ["10.84.0.10"],
						"dns": [{"name": "kube-dns", "namespace": "kube-system", "uid": "dns-uid", "ips": ["10.84.0.10"]}],
						"gateway": [{"peer": {"name": "gw", "namespace": "cetirun-system", "uid": "gw-uid", "ips": ["10.84.1.10"]}, "ports": [{"port": 4000, "protocol": "TCP"}]}],
						"ingress": [{"peer": {"name": "ing", "namespace": "aks-istio-ingress", "uid": "ing-uid", "ips": ["10.84.1.20"]}, "ports": [{"port": 8080, "protocol": "TCP"}]}]
					}
				},
				"allowedHomeStorageClasses": ["nfs-site-a"],
				"allowedTeams": ["team-a"]
			},
			"flex-site-b": {
				"type": "container",
				"registration": {
					"Capabilities": {
						"profile": "native-single-start",
						"runtimeClassName": "flex-site-b",
						"revision": "rev-b",
						"hostResourceLimits": true,
						"perContainerResourceLimits": true,
						"requirePerContainerResourceLimits": true,
						"readOnlyRootFilesystem": true,
						"homeAccessModes": ["ReadWriteOnce"],
						"ipFamilies": ["IPv4"],
						"protocols": ["TCP", "UDP"],
						"guestExternalNetwork": true,
						"denyPrecedence": true,
						"nodeTraffic": true,
						"dnsIPRestrictions": true,
						"authenticatedIngress": true,
						"disabledIngress": true,
						"skillsStorage": false
					},
					"Available": true
				},
				"platform": {
					"adapter": {"name": "cilium", "revision": "1.20.5", "available": true},
					"topology": {
						"revision": "top-b", "managedPeersComplete": true,
						"podCIDRs": ["10.83.0.0/16"], "serviceCIDRs": ["10.84.0.0/16"], "nodeCIDRs": ["10.81.0.0/16"],
						"managementCIDRs": ["10.90.2.0/24"], "metadataCIDRs": ["169.254.169.254/32"],
						"dnsResolverIPs": ["10.84.0.10"],
						"dns": [{"name": "kube-dns", "namespace": "kube-system", "uid": "dns-uid", "ips": ["10.84.0.10"]}],
						"gateway": [{"peer": {"name": "gw", "namespace": "cetirun-system", "uid": "gw-uid", "ips": ["10.84.1.10"]}, "ports": [{"port": 4000, "protocol": "TCP"}]}],
						"ingress": [{"peer": {"name": "ing", "namespace": "aks-istio-ingress", "uid": "ing-uid", "ips": ["10.84.1.20"]}, "ports": [{"port": 8080, "protocol": "TCP"}]}]
					}
				},
				"allowedHomeStorageClasses": ["nfs-site-b"]
			}
		},
		"runtimeClasses": {
			"kata-vm-isolation": {"UID": "rc-kata-uid", "Handler": "kata"},
			"flex-site-a": {"UID": "rc-a-uid", "Handler": "runc"},
			"flex-site-b": {"UID": "rc-b-uid", "Handler": "runc"}
		},
		"storageClasses": {
			"aks-premium": {"UID": "sc-aks-uid", "Provisioner": "disk.csi.azure.com"},
			"nfs-site-a": {"UID": "sc-a-uid", "Provisioner": "nfs.csi.k8s.io"},
			"nfs-site-b": {"UID": "sc-b-uid", "Provisioner": "nfs.csi.k8s.io"}
		}
	}`
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "sandbox-platform", Namespace: "operator-system", UID: "platform-v2-uid", ResourceVersion: "1"},
		Data:       map[string]string{"platform.json": platformJSON},
	}
	classes := []client.Object{
		cm,
		&storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "aks-premium", UID: "sc-aks-uid", ResourceVersion: "1"}, Provisioner: "disk.csi.azure.com", AllowVolumeExpansion: ptr.To(true)},
		&storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-a", UID: "sc-a-uid", ResourceVersion: "1"}, Provisioner: "nfs.csi.k8s.io", AllowVolumeExpansion: ptr.To(false)},
		&storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-b", UID: "sc-b-uid", ResourceVersion: "1"}, Provisioner: "nfs.csi.k8s.io", AllowVolumeExpansion: ptr.To(false)},
	}
	cfg := config.Config{
		SandboxStoragePlatformNamespace:     cm.Namespace,
		SandboxStoragePlatformConfigMapName: cm.Name,
		SandboxStorageDefaultClassName:      "aks-premium",
	}
	return cm, classes, cfg
}

func TestAdminSandboxStorageOptionsFiltersByTypeAndPool(t *testing.T) {
	_, objects, cfg := multiPoolStorageFixture()
	h := &AdminSandboxHandler{Kube: kube.NewClient(newFakeClient(objects...)), Config: cfg}

	for _, tc := range []struct {
		name        string
		query       string
		wantClasses []string
		wantModes   []corev1.PersistentVolumeAccessMode
		wantDefault string
	}{
		{
			name:        "pool A",
			query:       "?type=container&pool=flex-site-a",
			wantClasses: []string{"nfs-site-a"},
			wantModes:   []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOncePod},
			wantDefault: "",
		},
		{
			name:        "pool B",
			query:       "?type=container&pool=flex-site-b",
			wantClasses: []string{"nfs-site-b"},
			wantModes:   []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
			wantDefault: "",
		},
		{
			name:        "default kata",
			query:       "?type=kata",
			wantClasses: []string{"aks-premium", "nfs-site-a", "nfs-site-b"},
			wantModes:   []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOncePod},
			wantDefault: "aks-premium",
		},
		{
			name:        "unregistered default container",
			query:       "?type=container",
			wantClasses: []string{},
			wantModes:   nil,
			wantDefault: "",
		},
		{
			name:        "pool type mismatch",
			query:       "?type=kata&pool=flex-site-a",
			wantClasses: []string{},
			wantModes:   nil,
			wantDefault: "",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := httptest.NewRecorder()
			h.GetStorageOptions(w, httptest.NewRequest(http.MethodGet, "/api/v1/admin/sandbox-storage-options"+tc.query, nil))
			if w.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
			}
			var dto sandboxStorageOptionsDTO
			if err := json.Unmarshal(w.Body.Bytes(), &dto); err != nil {
				t.Fatal(err)
			}
			gotClasses := make([]string, 0, len(dto.StorageClasses))
			for _, sc := range dto.StorageClasses {
				gotClasses = append(gotClasses, sc.Name)
			}
			if fmt.Sprint(gotClasses) != fmt.Sprint(tc.wantClasses) {
				t.Fatalf("classes = %v, want %v", gotClasses, tc.wantClasses)
			}
			var gotModes []corev1.PersistentVolumeAccessMode
			for _, modes := range dto.HomeAccessModes {
				gotModes = modes
			}
			if fmt.Sprint(gotModes) != fmt.Sprint(tc.wantModes) {
				t.Fatalf("modes = %v, want %v", gotModes, tc.wantModes)
			}
			if dto.DefaultStorageClassName != tc.wantDefault || len(dto.Pools) != 2 {
				t.Fatalf("unexpected dto: %+v", dto)
			}
		})
	}

	for _, badQuery := range []string{"?type=unknown", "?type=", "?pool=flex-site-a", "?type=container&pool=Bad_Pool"} {
		w := httptest.NewRecorder()
		h.GetStorageOptions(w, httptest.NewRequest(http.MethodGet, "/api/v1/admin/sandbox-storage-options"+badQuery, nil))
		if w.Code != http.StatusBadRequest {
			t.Fatalf("query %q accepted: %d %s", badQuery, w.Code, w.Body.String())
		}
	}
}

func TestAdminSandboxRejectsCrossPoolStorageClassAndAccessMode(t *testing.T) {
	_, objects, cfg := multiPoolStorageFixture()
	kc := newFakeClient(objects...)
	h := &AdminSandboxHandler{Kube: kube.NewClient(kc), Config: cfg}

	validPoolA := adminSandboxFixture()
	validPoolA.Type = "container"
	validPoolA.Pool = "flex-site-a"
	validPoolA.Storage.Home.StorageClassName = "nfs-site-a"
	validPoolA.Storage.Home.AccessMode = corev1.ReadWriteOncePod

	for _, tc := range []struct {
		name   string
		mutate func(*SandboxUpsertRequest)
		substr string
	}{
		{
			name:   "pool B StorageClass on pool A",
			mutate: func(r *SandboxUpsertRequest) { r.Storage.Home.StorageClassName = "nfs-site-b" },
			substr: `StorageClass "nfs-site-b" is not approved for pool "flex-site-a"`,
		},
		{
			name:   "AKS StorageClass on pool A",
			mutate: func(r *SandboxUpsertRequest) { r.Storage.Home.StorageClassName = "aks-premium" },
			substr: `StorageClass "aks-premium" is not approved for pool "flex-site-a"`,
		},
		{
			name:   "unsupported access mode on pool A",
			mutate: func(r *SandboxUpsertRequest) { r.Storage.Home.AccessMode = corev1.ReadWriteOnce },
			substr: `access mode "ReadWriteOnce" is not supported by pool "flex-site-a"`,
		},
		{
			name: "unsupported access mode on pool B",
			mutate: func(r *SandboxUpsertRequest) {
				r.Pool = "flex-site-b"
				r.Storage.Home.StorageClassName = "nfs-site-b"
				r.Storage.Home.AccessMode = corev1.ReadWriteOncePod
			},
			substr: `access mode "ReadWriteOncePod" is not supported by pool "flex-site-b"`,
		},
		{
			name:   "unregistered pool",
			mutate: func(r *SandboxUpsertRequest) { r.Pool = "flex-site-c" },
			substr: `pool "flex-site-c" is not registered`,
		},
		{
			name:   "pool runtime mismatch",
			mutate: func(r *SandboxUpsertRequest) { r.Type = "kata" },
			substr: `kata does not match registered pool "flex-site-a"`,
		},
		{
			name:   "unpooled container when only named pools are registered",
			mutate: func(r *SandboxUpsertRequest) { r.Pool = "" },
			substr: `runtime "container" is not registered`,
		},
	} {
		t.Run("create/"+tc.name, func(t *testing.T) {
			req := SandboxUpsertRequest{Name: "rejected-box", SandboxSpec: *validPoolA.DeepCopy()}
			tc.mutate(&req)
			w := httptest.NewRecorder()
			h.CreateSandbox(w, sandboxRequest(t, http.MethodPost, "", req))
			var resp ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
				t.Fatalf("decode error response: %v (%s)", err, w.Body.String())
			}
			if w.Code != http.StatusUnprocessableEntity || resp.Error.Code != "invalid_sandbox" || !strings.Contains(resp.Error.Message, tc.substr) {
				t.Fatalf("status=%d resp=%+v, want 422 invalid_sandbox containing %q", w.Code, resp, tc.substr)
			}
			boxes, err := h.Kube.ListSandboxes(context.Background())
			if err != nil || len(boxes) != 0 {
				t.Fatalf("rejected Sandbox was persisted: %v %+v", err, boxes)
			}
		})
	}

	// Valid create on pool A succeeds.
	createReq := SandboxUpsertRequest{Name: "flex-a-box", SandboxSpec: *validPoolA.DeepCopy()}
	w := httptest.NewRecorder()
	h.CreateSandbox(w, sandboxRequest(t, http.MethodPost, "", createReq))
	if w.Code != http.StatusCreated {
		t.Fatalf("valid pool A create failed: %d %s", w.Code, w.Body.String())
	}
	var created SandboxDTO
	if err := json.Unmarshal(w.Body.Bytes(), &created); err != nil {
		t.Fatal(err)
	}

	// Updating with omitted "pool" while swapping StorageClass to pool B's class is rejected against preserved pool A.
	omitUpdate := SandboxUpsertRequest{
		Name: created.Name, UID: created.UID, ResourceVersion: created.ResourceVersion,
		SandboxSpec: *created.SandboxSpec.DeepCopy(),
	}
	omitUpdate.Storage.Home.StorageClassName = "nfs-site-b"
	raw, err := json.Marshal(omitUpdate)
	if err != nil {
		t.Fatal(err)
	}
	var omitBody map[string]any
	if err := json.Unmarshal(raw, &omitBody); err != nil {
		t.Fatal(err)
	}
	delete(omitBody, "pool")
	w = httptest.NewRecorder()
	h.UpdateSandbox(w, sandboxRequest(t, http.MethodPut, created.Name, omitBody))
	var omitResp ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &omitResp); err != nil {
		t.Fatalf("decode error response: %v (%s)", err, w.Body.String())
	}
	if w.Code != http.StatusUnprocessableEntity || omitResp.Error.Code != "invalid_sandbox" || !strings.Contains(omitResp.Error.Message, `StorageClass "nfs-site-b" is not approved for pool "flex-site-a"`) {
		t.Fatalf("omitted-pool cross-pool StorageClass accepted: %d %+v", w.Code, omitResp)
	}

	// If another administrator moved the Sandbox to pool B, a stale client omitting
	// "pool" while sending pool A's StorageClass must receive 409 Conflict rather than 422.
	moveToPoolB := SandboxUpsertRequest{
		Name: created.Name, UID: created.UID, ResourceVersion: created.ResourceVersion,
		SandboxSpec: *created.SandboxSpec.DeepCopy(),
	}
	moveToPoolB.Pool = "flex-site-b"
	moveToPoolB.Storage.Home.StorageClassName = "nfs-site-b"
	moveToPoolB.Storage.Home.AccessMode = corev1.ReadWriteOnce
	w = httptest.NewRecorder()
	h.UpdateSandbox(w, sandboxRequest(t, http.MethodPut, created.Name, moveToPoolB))
	if w.Code != http.StatusOK {
		t.Fatalf("move to pool B failed: %d %s", w.Code, w.Body.String())
	}
	staleOmitBody := map[string]any{}
	for k, v := range omitBody {
		staleOmitBody[k] = v
	}
	staleOmitBody["storage"] = map[string]any{
		"home":    map[string]any{"storageClassName": "nfs-site-a", "size": "10Gi", "accessMode": "ReadWriteOncePod"},
		"scratch": map[string]any{"sizeLimit": "1Gi"},
	}
	w = httptest.NewRecorder()
	h.UpdateSandbox(w, sandboxRequest(t, http.MethodPut, created.Name, staleOmitBody))
	var staleResp ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &staleResp); err != nil {
		t.Fatalf("decode stale error response: %v (%s)", err, w.Body.String())
	}
	if w.Code != http.StatusConflict || staleResp.Error.Code != "configuration_changed" {
		t.Fatalf("stale omitted-pool update returned %d %+v, want 409 configuration_changed", w.Code, staleResp)
	}
}

func TestAdminSandboxStorageOptionsDefaultRegistrationAllowlist(t *testing.T) {
	cm, objects, cfg := multiPoolStorageFixture()
	cm.Data["platform.json"] = strings.Replace(
		cm.Data["platform.json"],
		`"Available": true`,
		`"Available": true, "allowedHomeStorageClasses": ["aks-premium"]`,
		1,
	)
	h := &AdminSandboxHandler{Kube: kube.NewClient(newFakeClient(objects...)), Config: cfg}

	// ?type=kata returns only aks-premium, excluding pool-scoped Flex NFS classes.
	w := httptest.NewRecorder()
	h.GetStorageOptions(w, httptest.NewRequest(http.MethodGet, "/api/v1/admin/sandbox-storage-options?type=kata", nil))
	if w.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
	}
	var dto sandboxStorageOptionsDTO
	if err := json.Unmarshal(w.Body.Bytes(), &dto); err != nil {
		t.Fatal(err)
	}
	if len(dto.StorageClasses) != 1 || dto.StorageClasses[0].Name != "aks-premium" || dto.DefaultStorageClassName != "aks-premium" {
		t.Fatalf("kata options = %+v, want only aks-premium", dto)
	}

	// Unfiltered response exposes allowedHomeStorageClasses so the UI filters client-side too.
	wAll := httptest.NewRecorder()
	h.GetStorageOptions(wAll, httptest.NewRequest(http.MethodGet, "/api/v1/admin/sandbox-storage-options", nil))
	var allDTO sandboxStorageOptionsDTO
	if err := json.Unmarshal(wAll.Body.Bytes(), &allDTO); err != nil || wAll.Code != http.StatusOK {
		t.Fatalf("unfiltered status=%d err=%v body=%s", wAll.Code, err, wAll.Body.String())
	}
	if fmt.Sprint(allDTO.AllowedHomeStorageClasses["kata"]) != "[aks-premium]" {
		t.Fatalf("unfiltered allowedHomeStorageClasses = %+v", allDTO.AllowedHomeStorageClasses)
	}

	// Creating an unpooled Kata Sandbox with a Flex NFS StorageClass is rejected with 422.
	badKata := SandboxUpsertRequest{Name: "kata-flex-sc", SandboxSpec: adminSandboxFixture()}
	badKata.Type = "kata"
	badKata.Storage.Home.StorageClassName = "nfs-site-a"
	wCreate := httptest.NewRecorder()
	h.CreateSandbox(wCreate, sandboxRequest(t, http.MethodPost, "", badKata))
	var errResp ErrorResponse
	if err := json.Unmarshal(wCreate.Body.Bytes(), &errResp); err != nil {
		t.Fatalf("decode error: %v (%s)", err, wCreate.Body.String())
	}
	if wCreate.Code != http.StatusUnprocessableEntity || errResp.Error.Code != "invalid_sandbox" ||
		!strings.Contains(errResp.Error.Message, `StorageClass "nfs-site-a" is not approved for the kata runtime`) {
		t.Fatalf("status=%d resp=%+v", wCreate.Code, errResp)
	}

	// Creating an unpooled Kata Sandbox with aks-premium succeeds.
	goodKata := badKata
	goodKata.Name = "kata-aks-sc"
	goodKata.Storage.Home.StorageClassName = "aks-premium"
	wGood := httptest.NewRecorder()
	h.CreateSandbox(wGood, sandboxRequest(t, http.MethodPost, "", goodKata))
	if wGood.Code != http.StatusCreated {
		t.Fatalf("valid kata create failed: %d %s", wGood.Code, wGood.Body.String())
	}

	// When aks-premium disappears from the cluster, ?type=kata fails closed with [] instead of falling back to Flex NFS classes.
	missingDisk := make([]client.Object, 0, len(objects)-1)
	for _, obj := range objects {
		if sc, ok := obj.(*storagev1.StorageClass); ok && sc.Name == "aks-premium" {
			continue
		}
		missingDisk = append(missingDisk, obj)
	}
	hDrifted := &AdminSandboxHandler{Kube: kube.NewClient(newFakeClient(missingDisk...)), Config: cfg}
	wDrifted := httptest.NewRecorder()
	hDrifted.GetStorageOptions(wDrifted, httptest.NewRequest(http.MethodGet, "/api/v1/admin/sandbox-storage-options?type=kata", nil))
	var driftedDTO sandboxStorageOptionsDTO
	if err := json.Unmarshal(wDrifted.Body.Bytes(), &driftedDTO); err != nil || wDrifted.Code != http.StatusOK {
		t.Fatalf("drifted status=%d err=%v body=%s", wDrifted.Code, err, wDrifted.Body.String())
	}
	if len(driftedDTO.StorageClasses) != 0 || driftedDTO.DefaultStorageClassName != "" {
		t.Fatalf("drifted kata options did not fail closed: %+v", driftedDTO)
	}
}
