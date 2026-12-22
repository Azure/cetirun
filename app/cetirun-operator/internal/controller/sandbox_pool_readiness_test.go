// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller_test

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	nodev1 "k8s.io/api/node/v1"
	storagev1 "k8s.io/api/storage/v1"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/controller"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	"github.com/Azure/CetiRun/app/cetirun-operator/sandboxcatalog"
)

func TestSandboxReconcilerAndCatalogReflectLiveFlexPoolReadiness(t *testing.T) {
	ctx := context.Background()
	scheme := runtime.NewScheme()
	for _, add := range []func(*runtime.Scheme) error{
		api.AddToScheme, corev1.AddToScheme, nodev1.AddToScheme, storagev1.AddToScheme,
	} {
		if err := add(scheme); err != nil {
			t.Fatal(err)
		}
	}

	skillsOff := false
	reclaimDelete := corev1.PersistentVolumeReclaimDelete
	rc := &nodev1.RuntimeClass{
		ObjectMeta: metav1.ObjectMeta{Name: "flex-pool-a", UID: "rc-uid-1", ResourceVersion: "1"},
		Handler:    "runc",
		Scheduling: &nodev1.Scheduling{
			NodeSelector: map[string]string{"node-restriction.kubernetes.io/cetirun-pool": "flex-pool-a"},
			Tolerations: []corev1.Toleration{{
				Key:      "cetirun.microsoft.com/flex",
				Operator: corev1.TolerationOpEqual,
				Value:    "flex-pool-a",
				Effect:   corev1.TaintEffectNoSchedule,
			}},
		},
	}
	sc := &storagev1.StorageClass{
		ObjectMeta:    metav1.ObjectMeta{Name: "flex-nfs-pool-a", UID: "sc-uid-1", ResourceVersion: "1"},
		Provisioner:   "nfs.csi.k8s.io",
		ReclaimPolicy: &reclaimDelete,
		Parameters: map[string]string{
			"server":   "10.82.1.6",
			"share":    "/srv/nfs/pool-a",
			"subDir":   "${pv.metadata.name}",
			"onDelete": "delete",
		},
		MountOptions: []string{"nfsvers=4.1", "hard"},
	}
	csiDriver := &storagev1.CSIDriver{ObjectMeta: metav1.ObjectMeta{Name: "nfs.csi.k8s.io"}}
	nfsCtrlPod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Namespace: "kube-system", Name: "csi-nfs-controller-1", Labels: map[string]string{"app": "csi-nfs-controller"}},
		Spec: corev1.PodSpec{
			NodeName:   "aks-system-1",
			Containers: []corev1.Container{{Name: "nfs", Image: "registry.k8s.io/sig-storage/nfsplugin:v4.11.0"}},
		},
		Status: corev1.PodStatus{
			Phase:      corev1.PodRunning,
			Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}},
		},
	}
	ciliumCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "kube-system", Name: "cilium-config"},
		Data: map[string]string{
			"routing-mode":           "native",
			"enable-ipv4-masquerade": "false",
			"kube-proxy-replacement": "false",
			"bpf-lb-sock":            "false",
			"mtu":                    "1420",
			"devices":                "eth+ en+ bond+",
		},
	}

	platDoc := controller.SandboxPlatformConfiguration{
		Version:       "v2",
		Registrations: map[api.SandboxType]sandbox.Registration{},
		Platforms:     map[api.SandboxType]sandboxpolicy.Platform{},
		Pools: map[string]controller.SandboxPoolConfiguration{
			"flex-pool-a": {
				Type: api.SandboxContainer,
				Registration: sandbox.Registration{
					Available: true,
					Capabilities: sandbox.Capabilities{
						Profile:                           sandbox.ProfileNativeSingleStart,
						RuntimeClassName:                  "flex-pool-a",
						Revision:                          "rev-1",
						HostResourceLimits:                true,
						PerContainerResourceLimits:        true,
						RequirePerContainerResourceLimits: true,
						ReadOnlyRootFilesystem:            true,
						HomeAccessModes:                   []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
						IPFamilies:                        []corev1.IPFamily{corev1.IPv4Protocol},
						Protocols:                         []corev1.Protocol{corev1.ProtocolTCP, corev1.ProtocolUDP},
						GuestExternalNetwork:              true,
						DenyPrecedence:                    true,
						NodeTraffic:                       true,
						DNSIPRestrictions:                 true,
						AuthenticatedIngress:              true,
						DisabledIngress:                   true,
						SkillsStorage:                     &skillsOff,
					},
				},
				Platform: sandboxpolicy.Platform{
					Adapter: sandboxpolicy.AdapterRegistration{Name: sandboxpolicy.Cilium, Revision: "cilium-1.20.5", Available: true},
					Topology: sandboxpolicy.Topology{
						Revision:             "topo-1",
						ManagedPeersComplete: true,
						PodCIDRs:             []string{"10.83.0.0/16"},
						ServiceCIDRs:         []string{"10.84.0.0/16"},
						NodeCIDRs:            []string{"10.81.0.0/16", "10.82.1.0/24"},
						ManagementCIDRs:      []string{"20.193.60.234/32"},
						MetadataCIDRs:        []string{"169.254.169.254/32"},
						DNSResolverIPs:       []string{"10.84.0.10"},
						DNS: []sandboxpolicy.Peer{{
							Name: "kube-dns", Namespace: "kube-system", UID: "dns-uid", IPs: []string{"10.84.0.10"},
						}},
						Gateway: []sandboxpolicy.Destination{{
							Peer:  sandboxpolicy.Peer{Name: "gw", Namespace: "cetirun-system", UID: "gw-uid", IPs: []string{"10.84.9.10"}},
							Ports: []api.AgentPolicyPort{{Port: 4000, Protocol: corev1.ProtocolTCP}},
						}},
						Ingress: []sandboxpolicy.Destination{{
							Peer:  sandboxpolicy.Peer{Name: "ing", Namespace: "aks-istio-ingress", UID: "ing-uid", IPs: []string{"10.84.9.20"}},
							Ports: []api.AgentPolicyPort{{Port: 8642, Protocol: corev1.ProtocolTCP}},
						}},
					},
				},
				AllowedHomeStorageClasses: []string{"flex-nfs-pool-a"},
			},
		},
		RuntimeClasses: map[string]controller.SandboxRuntimePrerequisite{
			"flex-pool-a": {UID: rc.UID, Handler: rc.Handler},
		},
		StorageClasses: map[string]controller.SandboxStoragePrerequisite{
			"flex-nfs-pool-a": {UID: sc.UID, Provisioner: sc.Provisioner},
		},
	}
	rawPlat, err := json.Marshal(platDoc)
	if err != nil {
		t.Fatal(err)
	}
	platCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Namespace:       "cetirun-system",
			Name:            "sandbox-platform",
			UID:             types.UID("plat-uid-1"),
			ResourceVersion: "1",
		},
		Data: map[string]string{controller.SandboxPlatformConfigurationKey: string(rawPlat)},
	}
	qty := func(v string) resource.Quantity { return resource.MustParse(v) }
	box := &api.Sandbox{
		ObjectMeta: metav1.ObjectMeta{Name: "flex-box", Generation: 1},
		Spec: api.SandboxSpec{
			Type: api.SandboxContainer,
			Pool: "flex-pool-a",
			Resources: api.SandboxResources{
				Agent: api.SandboxContainerResources{
					Requests: corev1.ResourceList{corev1.ResourceCPU: qty("1"), corev1.ResourceMemory: qty("1Gi"), corev1.ResourceEphemeralStorage: qty("1Gi")},
					Limits:   corev1.ResourceList{corev1.ResourceCPU: qty("2"), corev1.ResourceMemory: qty("2Gi"), corev1.ResourceEphemeralStorage: qty("2Gi")},
				},
				Helpers: api.SandboxContainerResources{
					Requests: corev1.ResourceList{corev1.ResourceCPU: qty("100m"), corev1.ResourceMemory: qty("128Mi"), corev1.ResourceEphemeralStorage: qty("128Mi")},
					Limits:   corev1.ResourceList{corev1.ResourceCPU: qty("500m"), corev1.ResourceMemory: qty("2Gi"), corev1.ResourceEphemeralStorage: qty("512Mi")},
				},
			},
			Storage: api.SandboxStorage{
				Home: api.SandboxHomeStorage{
					StorageClassName: "flex-nfs-pool-a",
					Size:             qty("10Gi"),
					AccessMode:       corev1.ReadWriteOnce,
				},
				Scratch: api.SandboxScratchStorage{
					SizeLimit: qty("1Gi"),
				},
			},
		},
	}

	kube := fake.NewClientBuilder().
		WithScheme(scheme).
		WithStatusSubresource(&api.Sandbox{}).
		WithObjects(rc, sc, csiDriver, nfsCtrlPod, ciliumCM, platCM, box).
		Build()

	now := func() time.Time { return time.Date(2026, 12, 18, 1, 0, 0, 0, time.UTC) }
	source := &controller.KubernetesSandboxConfigurationSource{
		APIReader: kube,
		Namespace: "cetirun-system",
		Name:      "sandbox-platform",
		Now:       now,
	}
	inspector := &controller.KubernetesSandboxPoolInspector{APIReader: kube}
	reconciler := &controller.SandboxReconciler{
		Client:          kube,
		APIReader:       kube,
		Source:          source,
		PoolInspector:   inspector,
		NativeExecution: true,
		Now:             now,
	}
	statusReconciler := &controller.PoolStatusReconciler{
		Client:               kube,
		APIReader:            kube,
		PoolInspector:        inspector,
		PlatformRegistration: types.NamespacedName{Namespace: "cetirun-system", Name: "sandbox-platform"},
		Now:                  now,
	}

	// 1. Before any Flex node joins, Sandbox reports Ready=False (PoolNodesUnavailable) and catalog exposes ready=false.
	if _, err := reconciler.Reconcile(ctx, ctrl.Request{NamespacedName: types.NamespacedName{Name: "flex-box"}}); err != nil {
		t.Fatalf("Sandbox reconcile failed: %v", err)
	}
	if _, err := statusReconciler.Reconcile(ctx, ctrl.Request{}); err != nil {
		t.Fatalf("PoolStatus reconcile failed: %v", err)
	}
	gotBox := &api.Sandbox{}
	if err := kube.Get(ctx, client.ObjectKey{Name: "flex-box"}, gotBox); err != nil {
		t.Fatal(err)
	}
	cond := apimeta.FindStatusCondition(gotBox.Status.Conditions, api.ConditionReady)
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != "PoolNodesUnavailable" {
		t.Fatalf("Sandbox Ready condition = %+v, want False/PoolNodesUnavailable", cond)
	}
	catOpts, err := (sandboxcatalog.Reader{APIReader: kube, Namespace: "cetirun-system", Name: "sandbox-platform", Now: now}).StorageOptions(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if len(catOpts.Pools) != 1 || catOpts.Pools[0].Status == nil || catOpts.Pools[0].Status.Ready || catOpts.Pools[0].Status.Reason != "PoolNodesUnavailable" {
		t.Fatalf("catalog pools = %+v, want Status.Ready=false Reason=PoolNodesUnavailable", catOpts.Pools)
	}

	// 2. Enroll Ready tainted Flex node + CSINode + Ready Cilium Pod -> Sandbox transitions to Ready=True and catalog exposes ready=true (1 Ready node).
	flexNode := &corev1.Node{
		ObjectMeta: metav1.ObjectMeta{
			Name:   "flex-pool-a-1",
			Labels: map[string]string{"node-restriction.kubernetes.io/cetirun-pool": "flex-pool-a"},
		},
		Spec: corev1.NodeSpec{
			Taints: []corev1.Taint{{Key: "cetirun.microsoft.com/flex", Value: "flex-pool-a", Effect: corev1.TaintEffectNoSchedule}},
		},
		Status: corev1.NodeStatus{
			Conditions: []corev1.NodeCondition{{Type: corev1.NodeReady, Status: corev1.ConditionTrue}},
		},
	}
	csiNode := &storagev1.CSINode{
		ObjectMeta: metav1.ObjectMeta{Name: "flex-pool-a-1"},
		Spec:       storagev1.CSINodeSpec{Drivers: []storagev1.CSINodeDriver{{Name: "nfs.csi.k8s.io", NodeID: "flex-pool-a-1"}}},
	}
	ciliumPod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Namespace: "kube-system", Name: "cilium-flex-1", Labels: map[string]string{"k8s-app": "cilium"}},
		Spec:       corev1.PodSpec{NodeName: "flex-pool-a-1"},
		Status: corev1.PodStatus{
			Phase:      corev1.PodRunning,
			Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}},
		},
	}
	for _, obj := range []client.Object{flexNode, csiNode, ciliumPod} {
		if err := kube.Create(ctx, obj); err != nil {
			t.Fatal(err)
		}
	}

	if _, err := reconciler.Reconcile(ctx, ctrl.Request{NamespacedName: types.NamespacedName{Name: "flex-box"}}); err != nil {
		t.Fatal(err)
	}
	if _, err := statusReconciler.Reconcile(ctx, ctrl.Request{}); err != nil {
		t.Fatal(err)
	}
	if err := kube.Get(ctx, client.ObjectKey{Name: "flex-box"}, gotBox); err != nil {
		t.Fatal(err)
	}
	cond = apimeta.FindStatusCondition(gotBox.Status.Conditions, api.ConditionReady)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != "PrerequisitesReady" {
		t.Fatalf("Sandbox Ready condition after node join = %+v, want True/PrerequisitesReady", cond)
	}
	catOpts, err = (sandboxcatalog.Reader{APIReader: kube, Namespace: "cetirun-system", Name: "sandbox-platform", Now: now}).StorageOptions(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if len(catOpts.Pools) != 1 || catOpts.Pools[0].Status == nil || !catOpts.Pools[0].Status.Ready || catOpts.Pools[0].Status.ReadyNodeCount != 1 {
		t.Fatalf("catalog pools after node join = %+v, want Status.Ready=true ReadyNodeCount=1", catOpts.Pools)
	}

	// 3. A Ready controller with an unsafe default must block the pool even when
	// the StorageClass explicitly sets onDelete=delete.
	if err := kube.Get(ctx, client.ObjectKeyFromObject(nfsCtrlPod), nfsCtrlPod); err != nil {
		t.Fatal(err)
	}
	nfsCtrlPod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=retain"}
	if err := kube.Update(ctx, nfsCtrlPod); err != nil {
		t.Fatal(err)
	}
	if _, err := reconciler.Reconcile(ctx, ctrl.Request{NamespacedName: types.NamespacedName{Name: "flex-box"}}); err != nil {
		t.Fatal(err)
	}
	if _, err := statusReconciler.Reconcile(ctx, ctrl.Request{}); err != nil {
		t.Fatal(err)
	}
	if err := kube.Get(ctx, client.ObjectKey{Name: "flex-box"}, gotBox); err != nil {
		t.Fatal(err)
	}
	cond = apimeta.FindStatusCondition(gotBox.Status.Conditions, api.ConditionReady)
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != "InvalidStorageConfiguration" {
		t.Fatalf("Sandbox Ready condition after NFS policy change = %+v, want False/InvalidStorageConfiguration", cond)
	}
	catOpts, err = (sandboxcatalog.Reader{APIReader: kube, Namespace: "cetirun-system", Name: "sandbox-platform", Now: now}).StorageOptions(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if len(catOpts.Pools) != 1 || catOpts.Pools[0].Status == nil || catOpts.Pools[0].Status.Ready || catOpts.Pools[0].Status.Reason != "InvalidStorageConfiguration" {
		t.Fatalf("catalog pools after NFS policy change = %+v, want Status.Ready=false Reason=InvalidStorageConfiguration", catOpts.Pools)
	}
}
