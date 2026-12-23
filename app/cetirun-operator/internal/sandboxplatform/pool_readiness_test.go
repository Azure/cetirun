// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxplatform_test

import (
	"context"
	"encoding/json"
	"flag"
	"io"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	nodev1 "k8s.io/api/node/v1"
	storagev1 "k8s.io/api/storage/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxplatform"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
)

type flexPoolFixture struct {
	poolConfig   sandboxplatform.PoolConfiguration
	runtimeClass *nodev1.RuntimeClass
	storageClass *storagev1.StorageClass
	csiDriver    *storagev1.CSIDriver
	nfsCtrlPod   *corev1.Pod
	node         *corev1.Node
	csiNode      *storagev1.CSINode
	ciliumCM     *corev1.ConfigMap
	ciliumPod    *corev1.Pod
	unboundedCM  *corev1.ConfigMap
	unbNodePod   *corev1.Pod
	unbProxyPod  *corev1.Pod
}

func newHealthyFlexPoolFixture() *flexPoolFixture {
	skillsOff := false
	reclaimDelete := corev1.PersistentVolumeReclaimDelete
	return &flexPoolFixture{
		poolConfig: sandboxplatform.PoolConfiguration{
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
					BlockedPorts:                      true,
					AuthenticatedIngress:              true,
					DisabledIngress:                   true,
					SkillsStorage:                     &skillsOff,
				},
			},
			Platform: sandboxpolicy.Platform{
				Adapter: sandboxpolicy.AdapterRegistration{
					Name:      sandboxpolicy.Cilium,
					Revision:  "cilium-1.20.5",
					Available: true,
				},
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
		runtimeClass: &nodev1.RuntimeClass{
			ObjectMeta: metav1.ObjectMeta{Name: "flex-pool-a", UID: "rc-flex-a-uid", ResourceVersion: "1"},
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
		},
		storageClass: &storagev1.StorageClass{
			ObjectMeta:    metav1.ObjectMeta{Name: "flex-nfs-pool-a", UID: "sc-flex-a-uid", ResourceVersion: "1"},
			Provisioner:   "nfs.csi.k8s.io",
			ReclaimPolicy: &reclaimDelete,
			Parameters: map[string]string{
				"server":   "10.82.1.6",
				"share":    "/srv/nfs/pool-a",
				"subDir":   "${pv.metadata.name}",
				"onDelete": "delete",
			},
			MountOptions: []string{"nfsvers=4.1", "hard", "timeo=600", "retrans=2"},
		},
		csiDriver: &storagev1.CSIDriver{
			ObjectMeta: metav1.ObjectMeta{Name: "nfs.csi.k8s.io", UID: "csi-nfs-uid"},
		},
		nfsCtrlPod: &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Namespace: "kube-system",
				Name:      "csi-nfs-controller-1",
				Labels:    map[string]string{"app": "csi-nfs-controller"},
			},
			Spec: corev1.PodSpec{
				NodeName:   "aks-system-1",
				Containers: []corev1.Container{{Name: "nfs", Image: "registry.k8s.io/sig-storage/nfsplugin:v4.11.0"}},
			},
			Status: corev1.PodStatus{
				Phase:      corev1.PodRunning,
				Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}},
			},
		},
		node: &corev1.Node{
			ObjectMeta: metav1.ObjectMeta{
				Name:   "flex-pool-a-1",
				Labels: map[string]string{"node-restriction.kubernetes.io/cetirun-pool": "flex-pool-a"},
			},
			Spec: corev1.NodeSpec{
				Taints: []corev1.Taint{{
					Key:    "cetirun.microsoft.com/flex",
					Value:  "flex-pool-a",
					Effect: corev1.TaintEffectNoSchedule,
				}},
			},
			Status: corev1.NodeStatus{
				Conditions: []corev1.NodeCondition{{Type: corev1.NodeReady, Status: corev1.ConditionTrue}},
			},
		},
		csiNode: &storagev1.CSINode{
			ObjectMeta: metav1.ObjectMeta{Name: "flex-pool-a-1"},
			Spec: storagev1.CSINodeSpec{
				Drivers: []storagev1.CSINodeDriver{{Name: "nfs.csi.k8s.io", NodeID: "flex-pool-a-1"}},
			},
		},
		ciliumCM: &corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Namespace: "kube-system", Name: "cilium-config"},
			Data: map[string]string{
				"routing-mode":           "native",
				"enable-ipv4-masquerade": "false",
				"kube-proxy-replacement": "false",
				"bpf-lb-sock":            "false",
				"mtu":                    "1420",
				"devices":                "eth+ en+ bond+",
			},
		},
		ciliumPod: &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Namespace: "kube-system",
				Name:      "cilium-flex-a-1",
				Labels:    map[string]string{"k8s-app": "cilium"},
			},
			Spec: corev1.PodSpec{NodeName: "flex-pool-a-1"},
			Status: corev1.PodStatus{
				Phase:      corev1.PodRunning,
				Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}},
			},
		},
		unboundedCM: &corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Namespace: "unbounded-system", Name: "unbounded-net-config"},
			Data: map[string]string{
				"config.yaml": "node:\n  manageSameSitePodRoutes: true\n",
			},
		},
		unbNodePod: &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Namespace: "unbounded-system",
				Name:      "unbounded-net-node-flex-a-1",
				Labels:    map[string]string{"app.kubernetes.io/name": "unbounded-net-node"},
			},
			Spec: corev1.PodSpec{NodeName: "flex-pool-a-1"},
			Status: corev1.PodStatus{
				Phase:      corev1.PodRunning,
				Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}},
			},
		},
		unbProxyPod: &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Namespace: "unbounded-system",
				Name:      "unbounded-net-kube-proxy-flex-site-a-1",
				Labels:    map[string]string{"app.kubernetes.io/name": "unbounded-net-kube-proxy-flex-site"},
			},
			Spec: corev1.PodSpec{NodeName: "flex-pool-a-1"},
			Status: corev1.PodStatus{
				Phase:      corev1.PodRunning,
				Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}},
			},
		},
	}
}

func (f *flexPoolFixture) client(t *testing.T) client.Client {
	t.Helper()
	if len(f.ciliumPod.Status.Conditions) == 0 {
		f.ciliumPod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}
	}
	scheme := runtime.NewScheme()
	for _, add := range []func(*runtime.Scheme) error{corev1.AddToScheme, nodev1.AddToScheme, storagev1.AddToScheme} {
		if err := add(scheme); err != nil {
			t.Fatal(err)
		}
	}
	var objs []client.Object
	if f.runtimeClass != nil {
		objs = append(objs, f.runtimeClass)
	}
	if f.storageClass != nil {
		objs = append(objs, f.storageClass)
	}
	if f.csiDriver != nil {
		objs = append(objs, f.csiDriver)
	}
	if f.nfsCtrlPod != nil {
		objs = append(objs, f.nfsCtrlPod)
	}
	if f.node != nil {
		objs = append(objs, f.node)
	}
	if f.csiNode != nil {
		objs = append(objs, f.csiNode)
	}
	if f.ciliumCM != nil {
		objs = append(objs, f.ciliumCM)
	}
	if f.ciliumPod != nil {
		objs = append(objs, f.ciliumPod)
	}
	if f.unboundedCM != nil {
		objs = append(objs, f.unboundedCM)
	}
	if f.unbNodePod != nil {
		objs = append(objs, f.unbNodePod)
	}
	if f.unbProxyPod != nil {
		objs = append(objs, f.unbProxyPod)
	}
	return fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build()
}

func TestKubernetesPoolInspectorChecksAllFlexLayers(t *testing.T) {
	ctx := context.Background()

	fxOk := newHealthyFlexPoolFixture()
	resOk, err := (&sandboxplatform.KubernetesPoolInspector{APIReader: fxOk.client(t)}).InspectPool(ctx, "flex-pool-a", fxOk.poolConfig, nil)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !resOk.Ready || resOk.ReadyNodeCount != 1 || resOk.Reason != "PoolReady" {
		t.Fatalf("healthy pool = %+v, want Ready=true ReadyNodeCount=1", resOk)
	}

	cases := []struct {
		name       string
		mutate     func(*flexPoolFixture)
		wantReason string
	}{
		{
			name:       "no matching nodes",
			mutate:     func(f *flexPoolFixture) { f.node = nil },
			wantReason: "PoolNodesUnavailable",
		},
		{
			name: "node NotReady",
			mutate: func(f *flexPoolFixture) {
				f.node.Status.Conditions = []corev1.NodeCondition{{Type: corev1.NodeReady, Status: corev1.ConditionFalse}}
			},
			wantReason: "PoolNodesUnavailable",
		},
		{
			name:       "node cordoned",
			mutate:     func(f *flexPoolFixture) { f.node.Spec.Unschedulable = true },
			wantReason: "PoolNodesUnavailable",
		},
		{
			name: "node has untolerated maintenance NoSchedule taint",
			mutate: func(f *flexPoolFixture) {
				f.node.Spec.Taints = append(f.node.Spec.Taints, corev1.Taint{
					Key: "maintenance", Value: "true", Effect: corev1.TaintEffectNoSchedule,
				})
			},
			wantReason: "PoolNodesUnavailable",
		},
		{
			name: "node has untolerated NoExecute taint",
			mutate: func(f *flexPoolFixture) {
				f.node.Spec.Taints = append(f.node.Spec.Taints, corev1.Taint{
					Key: "drain", Value: "true", Effect: corev1.TaintEffectNoExecute,
				})
			},
			wantReason: "PoolNodesUnavailable",
		},
		{
			name: "selector key with empty value missing on node",
			mutate: func(f *flexPoolFixture) {
				f.runtimeClass.Scheduling.NodeSelector["extra-flag"] = ""
			},
			wantReason: "PoolNodesUnavailable",
		},
		{
			name:       "node missing Flex NoSchedule taint",
			mutate:     func(f *flexPoolFixture) { f.node.Spec.Taints = nil },
			wantReason: "PoolIsolationInvalid",
		},
		{
			name: "node carries net.unbounded-cloud.io/gateway-pool label",
			mutate: func(f *flexPoolFixture) {
				f.node.Labels["net.unbounded-cloud.io/gateway-pool"] = "ext-gw"
			},
			wantReason: "PoolIsolationInvalid",
		},
		{
			name: "node carries unbounded-cloud.io/gateway-pool label",
			mutate: func(f *flexPoolFixture) {
				f.node.Labels["unbounded-cloud.io/gateway-pool"] = "int-gw"
			},
			wantReason: "PoolIsolationInvalid",
		},
		{
			name: "node shares Unbounded gateway label",
			mutate: func(f *flexPoolFixture) {
				f.node.Labels["node-restriction.kubernetes.io/unbounded-gateway-pool"] = "flex-gw"
			},
			wantReason: "PoolIsolationInvalid",
		},
		{
			name: "RuntimeClass missing node-restriction selector",
			mutate: func(f *flexPoolFixture) {
				f.runtimeClass.Scheduling.NodeSelector = map[string]string{"cetirun-pool": "flex-pool-a"}
			},
			wantReason: "InvalidRuntimeScheduling",
		},
		{
			name:       "CSIDriver missing",
			mutate:     func(f *flexPoolFixture) { f.csiDriver = nil },
			wantReason: "StorageDriverUnavailable",
		},
		{
			name:       "CSINode missing nfs driver",
			mutate:     func(f *flexPoolFixture) { f.csiNode.Spec.Drivers = nil },
			wantReason: "StorageDriverUnavailable",
		},
		{
			name:       "NFS StorageClass missing hard mount option",
			mutate:     func(f *flexPoolFixture) { f.storageClass.MountOptions = []string{"nfsvers=4.1"} },
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name:       "NFS StorageClass uses noresvport",
			mutate:     func(f *flexPoolFixture) { f.storageClass.MountOptions = []string{"nfsvers=4.1", "hard", "noresvport"} },
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name:       "NFS StorageClass uses hostname server",
			mutate:     func(f *flexPoolFixture) { f.storageClass.Parameters["server"] = "nfs.internal" },
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name:       "NFS StorageClass missing unique subDir",
			mutate:     func(f *flexPoolFixture) { f.storageClass.Parameters["subDir"] = "${pvc.metadata.namespace}" },
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name:       "NFS StorageClass unsupported pvc.metadata.uid subDir",
			mutate:     func(f *flexPoolFixture) { f.storageClass.Parameters["subDir"] = "${pvc.metadata.uid}" },
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name:       "NFS StorageClass uppercase PV.METADATA.NAME subDir",
			mutate:     func(f *flexPoolFixture) { f.storageClass.Parameters["subDir"] = "${PV.METADATA.NAME}" },
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name:       "NFS StorageClass non-octal mountPermissions",
			mutate:     func(f *flexPoolFixture) { f.storageClass.Parameters["mountPermissions"] = "0788" },
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name:       "NFS StorageClass extra parameters.mountOptions",
			mutate:     func(f *flexPoolFixture) { f.storageClass.Parameters["mountOptions"] = "nfsvers=4.1,hard" },
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "NFS StorageClass duplicate case-folded onDelete keys",
			mutate: func(f *flexPoolFixture) {
				f.storageClass.Parameters["ondelete"] = "delete"
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name:       "NFS StorageClass soft mountOption",
			mutate:     func(f *flexPoolFixture) { f.storageClass.MountOptions = []string{"nfsvers=4.1", "hard", "soft"} },
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name:       "csi-nfs-controller has no Ready Pod",
			mutate:     func(f *flexPoolFixture) { f.nfsCtrlPod = nil },
			wantReason: "StorageDriverUnavailable",
		},
		{
			name:       "Cilium tunnel routing mode",
			mutate:     func(f *flexPoolFixture) { f.ciliumCM.Data["routing-mode"] = "tunnel" },
			wantReason: "CNIConfigurationInvalid",
		},
		{
			name:       "Cilium WireGuard encryption enabled",
			mutate:     func(f *flexPoolFixture) { f.ciliumCM.Data["enable-wireguard"] = "true" },
			wantReason: "CNIConfigurationInvalid",
		},
		{
			name:       "Cilium encrypt-node enabled",
			mutate:     func(f *flexPoolFixture) { f.ciliumCM.Data["encrypt-node"] = "true" },
			wantReason: "CNIConfigurationInvalid",
		},
		{
			name:       "Cilium socketLB enabled",
			mutate:     func(f *flexPoolFixture) { f.ciliumCM.Data["bpf-lb-sock"] = "true" },
			wantReason: "CNIConfigurationInvalid",
		},
		{
			name:       "Cilium socketLB omitted",
			mutate:     func(f *flexPoolFixture) { delete(f.ciliumCM.Data, "bpf-lb-sock") },
			wantReason: "CNIConfigurationInvalid",
		},
		{
			name:       "Cilium devices matches tunnel prefix",
			mutate:     func(f *flexPoolFixture) { f.ciliumCM.Data["devices"] = "eth+ u+" },
			wantReason: "CNIConfigurationInvalid",
		},
		{
			name:       "Cilium devices internal wildcard matches wg",
			mutate:     func(f *flexPoolFixture) { f.ciliumCM.Data["devices"] = "eth+ w*0" },
			wantReason: "CNIConfigurationInvalid",
		},
		{
			name:       "Cilium brace-wrapped devices rejected",
			mutate:     func(f *flexPoolFixture) { f.ciliumCM.Data["devices"] = "{eth+,en+,bond+}" },
			wantReason: "CNIConfigurationInvalid",
		},
		{
			name:       "Cilium MTU exceeds 1420",
			mutate:     func(f *flexPoolFixture) { f.ciliumCM.Data["mtu"] = "1500" },
			wantReason: "CNIConfigurationInvalid",
		},
		{
			name:       "Cilium MTU omitted",
			mutate:     func(f *flexPoolFixture) { delete(f.ciliumCM.Data, "mtu") },
			wantReason: "CNIConfigurationInvalid",
		},
		{
			name: "Cilium Pod NotReady",
			mutate: func(f *flexPoolFixture) {
				f.ciliumPod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionFalse}}
			},
			wantReason: "CNIUnavailable",
		},
		{
			name: "Unbounded manageSameSitePodRoutes disabled",
			mutate: func(f *flexPoolFixture) {
				f.unboundedCM.Data["config.yaml"] = "node:\n  manageSameSitePodRoutes: false\n"
			},
			wantReason: "UnderlayConfigurationInvalid",
		},
		{
			name:       "Unbounded kube-proxy Pod missing on Flex node",
			mutate:     func(f *flexPoolFixture) { f.unbProxyPod.Spec.NodeName = "other-node" },
			wantReason: "UnderlayUnavailable",
		},
		{
			name: "Unbounded config removed while Unbounded node Pod remains",
			mutate: func(f *flexPoolFixture) {
				f.unboundedCM = nil
				f.unbProxyPod.Spec.NodeName = "other-node"
			},
			wantReason: "UnderlayConfigurationInvalid",
		},
		{
			name: "Unbounded config removed while Flex node retains Unbounded label",
			mutate: func(f *flexPoolFixture) {
				f.unboundedCM = nil
				f.unbNodePod = nil
				f.unbProxyPod = nil
				f.node.Labels["net.unbounded-cloud.io/site"] = "flex-site"
			},
			wantReason: "UnderlayConfigurationInvalid",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fx := newHealthyFlexPoolFixture()
			fx.ciliumPod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}
			tc.mutate(fx)
			got, err := (&sandboxplatform.KubernetesPoolInspector{APIReader: fx.client(t)}).InspectPool(ctx, "flex-pool-a", fx.poolConfig, nil)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if got.Ready || got.Reason != tc.wantReason {
				t.Fatalf("got %+v, want Ready=false Reason=%q", got, tc.wantReason)
			}
		})
	}

	// Positive edge cases: omitted/empty subDir, lowercase ondelete, octal mountPermissions,
	// empty-value selector key present on node, admission-default taints, PreferNoSchedule taint,
	// and genuinely absent Unbounded-Net installation.
	positiveCases := []struct {
		name   string
		mutate func(*flexPoolFixture)
	}{
		{
			name:   "omitted subDir uses csi-driver-nfs PV-name default",
			mutate: func(f *flexPoolFixture) { delete(f.storageClass.Parameters, "subDir") },
		},
		{
			name:   "empty subDir uses csi-driver-nfs PV-name default",
			mutate: func(f *flexPoolFixture) { f.storageClass.Parameters["subDir"] = "" },
		},
		{
			name: "namespace+name subDir, lowercase ondelete, octal mountPermissions, and nfs4 fstype",
			mutate: func(f *flexPoolFixture) {
				delete(f.storageClass.Parameters, "onDelete")
				f.storageClass.Parameters["ondelete"] = "delete"
				f.storageClass.Parameters["subDir"] = "${pvc.metadata.namespace}/${pvc.metadata.name}"
				f.storageClass.Parameters["mountPermissions"] = "0770"
				f.storageClass.Parameters["csi.storage.k8s.io/fstype"] = "nfs4"
			},
		},
		{
			name: "selector key with empty value present on node plus PreferNoSchedule and admission-default taints",
			mutate: func(f *flexPoolFixture) {
				f.runtimeClass.Scheduling.NodeSelector["extra-flag"] = ""
				f.node.Labels["extra-flag"] = ""
				f.node.Spec.Taints = append(f.node.Spec.Taints,
					corev1.Taint{Key: "spot", Value: "true", Effect: corev1.TaintEffectPreferNoSchedule},
					corev1.Taint{Key: "node.kubernetes.io/memory-pressure", Effect: corev1.TaintEffectNoSchedule},
					corev1.Taint{Key: "node.kubernetes.io/unreachable", Effect: corev1.TaintEffectNoExecute},
				)
			},
		},
		{
			name: "genuinely absent Unbounded-Net installation",
			mutate: func(f *flexPoolFixture) {
				f.unboundedCM = nil
				f.unbNodePod = nil
				f.unbProxyPod = nil
			},
		},
	}
	for _, tc := range positiveCases {
		t.Run(tc.name, func(t *testing.T) {
			fx := newHealthyFlexPoolFixture()
			tc.mutate(fx)
			got, err := (&sandboxplatform.KubernetesPoolInspector{APIReader: fx.client(t)}).InspectPool(ctx, "flex-pool-a", fx.poolConfig, nil)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if !got.Ready || got.ReadyNodeCount != 1 {
				t.Fatalf("got %+v, want Ready=true ReadyNodeCount=1", got)
			}
		})
	}
}

func TestKubernetesPoolInspectorNFSControllerDefaultOnDelete(t *testing.T) {
	ctx := context.Background()
	cases := []struct {
		name       string
		mutate     func(*flexPoolFixture)
		extraPod   func(*flexPoolFixture) *corev1.Pod
		wantReason string
	}{
		{name: "omitted flag defaults to delete"},
		{
			name: "explicit empty flag defaults to delete",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--default-ondelete-policy="}
			},
		},
		{
			name: "explicit delete with separated single-dash flag",
			mutate: func(f *flexPoolFixture) {
				delete(f.storageClass.Parameters, "onDelete")
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"-default-ondelete-policy", "DELETE"}
			},
		},
		{
			name: "delete flag in command and unrelated sidecar",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Command = []string{"/nfsplugin", "--default-ondelete-policy=delete"}
				f.nfsCtrlPod.Spec.Containers = append([]corev1.Container{{Name: "sidecar", Args: []string{"--default-ondelete-policy=retain"}}}, f.nfsCtrlPod.Spec.Containers...)
			},
		},
		{
			name: "driver container found by image",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Name = "nfs-driver"
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"-default-ondelete-policy=delete"}
			},
		},
		{
			name: "mirrored provisioner path does not identify a second driver",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers = append(f.nfsCtrlPod.Spec.Containers, corev1.Container{
					Name: "csi-provisioner", Image: "mirror.example/csi-driver-nfs/csi-provisioner:release-v5.2.0",
				})
			},
		},
		{
			name: "renamed driver recognized by image basename with registry port and digest",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Name = "renamed-driver"
				f.nfsCtrlPod.Spec.Containers[0].Image = "mirror.example:5000/csi-driver-nfs/nfsplugin:v4.11.0@sha256:1234"
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=retain"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "image tag containing nfsplugin is not a driver",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers = append(f.nfsCtrlPod.Spec.Containers, corev1.Container{
					Name: "csi-provisioner", Image: "mirror.example/csi-provisioner:nfsplugin-v1",
				})
			},
		},
		{
			name: "two actual driver containers are ambiguous",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers = append(f.nfsCtrlPod.Spec.Containers, corev1.Container{
					Name: "nfs-other", Image: "mirror.example/nfsplugin:v4.11.0",
				})
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "retain default with explicit StorageClass delete",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=retain"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "archive default with omitted StorageClass onDelete",
			mutate: func(f *flexPoolFixture) {
				delete(f.storageClass.Parameters, "onDelete")
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--default-ondelete-policy", "archive"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "unknown flag value",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=$(POLICY)"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "entire argument expanded from environment",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"$(NFS_FLAG)"}
				f.nfsCtrlPod.Spec.Containers[0].Env = []corev1.EnvVar{{Name: "NFS_FLAG", Value: "--default-ondelete-policy=retain"}}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "unrelated flag value expanded from environment",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--nodeid=$(NODE_ID)", "--endpoint=$(CSI_ENDPOINT)"}
			},
		},
		{
			name: "separate endpoint value expanded from environment",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--endpoint", "$(CSI_ENDPOINT)"}
			},
		},
		{
			name: "separator consumed as nodeid value does not stop parsing",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--nodeid", "--", "--default-ondelete-policy=retain"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "separate flag value across command and args",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Command = []string{"/nfsplugin", "--nodeid"}
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--", "--default-ondelete-policy=retain"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "bare boolean does not consume following policy",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--logtostderr", "--default-ondelete-policy=archive"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "boolean value with equals does not consume following policy",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--logtostderr=false", "--default-ondelete-policy=retain"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "policy-looking value consumed by nodeid is not a flag",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--nodeid", "--default-ondelete-policy=retain"}
			},
		},
		{
			name: "bare boolean followed by separator stops flag parsing",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--logtostderr", "--", "--default-ondelete-policy=retain"}
			},
		},
		{
			name: "invalid boolean is unverified",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--logtostderr=invalid"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "boolean value expanded from environment",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--logtostderr=$(LOG_TO_STDERR)", "--default-ondelete-policy=delete"}
			},
		},
		{
			name: "real separator stops flag parsing",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--", "--default-ondelete-policy=retain", "$(UNUSED)"}
			},
		},
		{
			name: "positional argument stops flag parsing",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"positional", "--default-ondelete-policy=retain"}
			},
		},
		{
			name: "unknown flag has unverified boundaries",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--future-driver-option", "--", "--default-ondelete-policy=retain"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "whitespace is not stripped by driver",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--default-ondelete-policy= delete "}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "missing flag value",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--default-ondelete-policy"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "missing nfs container",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers = []corev1.Container{{Name: "csi-provisioner"}}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "shell wrapper cannot be inspected",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Command = []string{"/bin/sh", "-c", "/nfsplugin --default-ondelete-policy=retain"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "conflicting repeated flags are unverifiable",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=retain", "--default-ondelete-policy=delete"}
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "unsafe non-ready replica",
			extraPod: func(f *flexPoolFixture) *corev1.Pod {
				pod := f.nfsCtrlPod.DeepCopy()
				pod.Name = "csi-nfs-controller-2"
				pod.Status.Conditions[0].Status = corev1.ConditionFalse
				pod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=retain"}
				return pod
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "unsafe pending replica is checked",
			extraPod: func(f *flexPoolFixture) *corev1.Pod {
				pod := f.nfsCtrlPod.DeepCopy()
				pod.Name = "csi-nfs-controller-2"
				pod.Status.Phase = corev1.PodPending
				pod.Status.Conditions[0].Status = corev1.ConditionFalse
				pod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=retain"}
				return pod
			},
			wantReason: "InvalidStorageConfiguration",
		},
		{
			name: "unsafe failed replica without deletion timestamp is ignored",
			extraPod: func(f *flexPoolFixture) *corev1.Pod {
				pod := f.nfsCtrlPod.DeepCopy()
				pod.Name = "csi-nfs-controller-2"
				pod.Status.Phase = corev1.PodFailed
				pod.Status.Reason = "Evicted"
				pod.Status.Conditions[0].Status = corev1.ConditionFalse
				pod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=retain"}
				return pod
			},
		},
		{
			name: "unsafe succeeded replica without deletion timestamp is ignored",
			extraPod: func(f *flexPoolFixture) *corev1.Pod {
				pod := f.nfsCtrlPod.DeepCopy()
				pod.Name = "csi-nfs-controller-2"
				pod.Status.Phase = corev1.PodSucceeded
				pod.Status.Conditions[0].Status = corev1.ConditionFalse
				pod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=archive"}
				return pod
			},
		},
		{
			name: "failed replica does not count as a ready controller",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Status.Phase = corev1.PodFailed
			},
			wantReason: "StorageDriverUnavailable",
		},
		{
			name: "succeeded replica does not count as a ready controller",
			mutate: func(f *flexPoolFixture) {
				f.nfsCtrlPod.Status.Phase = corev1.PodSucceeded
			},
			wantReason: "StorageDriverUnavailable",
		},
		{
			name: "safe non-ready replica",
			extraPod: func(f *flexPoolFixture) *corev1.Pod {
				pod := f.nfsCtrlPod.DeepCopy()
				pod.Name = "csi-nfs-controller-2"
				pod.Status.Conditions[0].Status = corev1.ConditionFalse
				pod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=delete"}
				return pod
			},
		},
		{
			name: "unsafe terminating replica ignored",
			extraPod: func(f *flexPoolFixture) *corev1.Pod {
				pod := f.nfsCtrlPod.DeepCopy()
				pod.Name = "csi-nfs-controller-2"
				now := metav1.Now()
				pod.DeletionTimestamp = &now
				pod.Finalizers = []string{"example.com/test"}
				pod.Spec.Containers[0].Args = []string{"--default-ondelete-policy=archive"}
				return pod
			},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fx := newHealthyFlexPoolFixture()
			if tc.mutate != nil {
				tc.mutate(fx)
			}
			kube := fx.client(t)
			if tc.extraPod != nil {
				pod := tc.extraPod(fx)
				pod.ResourceVersion = ""
				terminating := pod.DeletionTimestamp != nil
				pod.DeletionTimestamp = nil
				if err := kube.Create(ctx, pod); err != nil {
					t.Fatal(err)
				}
				if terminating {
					if err := kube.Delete(ctx, pod); err != nil {
						t.Fatal(err)
					}
				}
			}
			got, err := (&sandboxplatform.KubernetesPoolInspector{APIReader: kube}).InspectPool(ctx, "flex-pool-a", fx.poolConfig, nil)
			if err != nil {
				t.Fatal(err)
			}
			if tc.wantReason == "" {
				if !got.Ready || got.Reason != "PoolReady" {
					t.Fatalf("got %+v, want PoolReady", got)
				}
			} else if got.Ready || got.Reason != tc.wantReason {
				t.Fatalf("got %+v, want Ready=false Reason=%q", got, tc.wantReason)
			}
		})
	}
}

func TestNFSControllerFlagBoundariesMatchGoFlag(t *testing.T) {
	cases := []struct {
		name string
		args []string
	}{
		{name: "string value is separator", args: []string{"--nodeid", "--", "--default-ondelete-policy=retain"}},
		{name: "string value resembles policy", args: []string{"--nodeid", "--default-ondelete-policy=retain"}},
		{name: "bare boolean", args: []string{"--logtostderr", "--default-ondelete-policy=retain"}},
		{name: "boolean value with equals", args: []string{"--logtostderr=false", "--default-ondelete-policy=archive"}},
		{name: "boolean with positional argument", args: []string{"--logtostderr", "false", "--default-ondelete-policy=retain"}},
		{name: "actual separator", args: []string{"--", "--default-ondelete-policy=retain"}},
		{name: "verbosity has separate value", args: []string{"-v", "5", "--default-ondelete-policy=delete"}},
		{name: "missing string value", args: []string{"--nodeid"}},
		{name: "invalid boolean", args: []string{"--logtostderr=invalid"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			flags := flag.NewFlagSet("nfsplugin", flag.ContinueOnError)
			flags.SetOutput(io.Discard)
			flags.String("nodeid", "", "")
			flags.Bool("logtostderr", true, "")
			flags.Int("v", 0, "")
			policy := flags.String("default-ondelete-policy", "", "")
			err := flags.Parse(tc.args)
			wantReady := err == nil && (*policy == "" || strings.EqualFold(*policy, "delete"))

			fx := newHealthyFlexPoolFixture()
			fx.nfsCtrlPod.Spec.Containers[0].Args = tc.args
			got, err := (&sandboxplatform.KubernetesPoolInspector{APIReader: fx.client(t)}).InspectPool(context.Background(), "flex-pool-a", fx.poolConfig, nil)
			if err != nil {
				t.Fatal(err)
			}
			if got.Ready != wantReady {
				t.Fatalf("got %+v, want Ready=%v from Go flag parsing (policy=%q)", got, wantReady, *policy)
			}
		})
	}
}

func TestMultiWorkerPoolRequiresEveryEligibleWorkerHealthyWhileSkippingCordonedOrNotReadyPeers(t *testing.T) {
	ctx := context.Background()
	fx := newHealthyFlexPoolFixture()
	kube := fx.client(t)

	peer := fx.node.DeepCopy()
	peer.Name = "flex-pool-a-2"
	peer.ResourceVersion = ""
	if err := kube.Create(ctx, peer); err != nil {
		t.Fatal(err)
	}

	// Second eligible worker missing CSINode fails the pool (Pods could land on flex-pool-a-2 and fail mount).
	inspector := &sandboxplatform.KubernetesPoolInspector{APIReader: kube}
	gotMissingCSI, err := inspector.InspectPool(ctx, "flex-pool-a", fx.poolConfig, nil)
	if err != nil {
		t.Fatal(err)
	}
	if gotMissingCSI.Ready || gotMissingCSI.Reason != "StorageDriverUnavailable" {
		t.Fatalf("expected StorageDriverUnavailable when 1 of 2 eligible workers lacks CSI, got %+v", gotMissingCSI)
	}

	// Cordoning flex-pool-a-2 excludes it from eligible scheduling targets, leaving flex-pool-a-1 Ready (count=1).
	peer.Spec.Unschedulable = true
	if err := kube.Update(ctx, peer); err != nil {
		t.Fatal(err)
	}
	gotCordonedPeer, err := inspector.InspectPool(ctx, "flex-pool-a", fx.poolConfig, nil)
	if err != nil {
		t.Fatal(err)
	}
	if !gotCordonedPeer.Ready || gotCordonedPeer.ReadyNodeCount != 1 {
		t.Fatalf("expected ReadyNodeCount=1 when broken peer is cordoned, got %+v", gotCordonedPeer)
	}

	// A NotReady uncordoned peer is also excluded from per-worker checks, leaving flex-pool-a-1 Ready (count=1).
	peer.Spec.Unschedulable = false
	if err := kube.Update(ctx, peer); err != nil {
		t.Fatal(err)
	}
	peer.Status.Conditions = []corev1.NodeCondition{{Type: corev1.NodeReady, Status: corev1.ConditionFalse}}
	if err := kube.Status().Update(ctx, peer); err != nil {
		t.Fatal(err)
	}
	gotNotReadyPeer, err := inspector.InspectPool(ctx, "flex-pool-a", fx.poolConfig, nil)
	if err != nil {
		t.Fatal(err)
	}
	if !gotNotReadyPeer.Ready || gotNotReadyPeer.ReadyNodeCount != 1 {
		t.Fatalf("expected ReadyNodeCount=1 when broken peer is NotReady, got %+v", gotNotReadyPeer)
	}

	// Mark flex-pool-a-2 Ready again and add its CSINode, Cilium, and Unbounded Pods -> ReadyNodeCount=2.
	peer.Status.Conditions = []corev1.NodeCondition{{Type: corev1.NodeReady, Status: corev1.ConditionTrue}}
	if err := kube.Status().Update(ctx, peer); err != nil {
		t.Fatal(err)
	}
	peerCSI := fx.csiNode.DeepCopy()
	peerCSI.Name = "flex-pool-a-2"
	peerCSI.ResourceVersion = ""
	peerCilium := fx.ciliumPod.DeepCopy()
	peerCilium.Name = "cilium-flex-a-2"
	peerCilium.ResourceVersion = ""
	peerCilium.Spec.NodeName = "flex-pool-a-2"
	peerUnbNode := fx.unbNodePod.DeepCopy()
	peerUnbNode.Name = "unbounded-net-node-flex-a-2"
	peerUnbNode.ResourceVersion = ""
	peerUnbNode.Spec.NodeName = "flex-pool-a-2"
	peerUnbProxy := fx.unbProxyPod.DeepCopy()
	peerUnbProxy.Name = "unbounded-net-kube-proxy-flex-site-a-2"
	peerUnbProxy.ResourceVersion = ""
	peerUnbProxy.Spec.NodeName = "flex-pool-a-2"
	for _, obj := range []client.Object{peerCSI, peerCilium, peerUnbNode, peerUnbProxy} {
		if err := kube.Create(ctx, obj); err != nil {
			t.Fatal(err)
		}
	}
	gotBothReady, err := inspector.InspectPool(ctx, "flex-pool-a", fx.poolConfig, nil)
	if err != nil {
		t.Fatal(err)
	}
	if !gotBothReady.Ready || gotBothReady.ReadyNodeCount != 2 {
		t.Fatalf("expected ReadyNodeCount=2 when both eligible workers are healthy, got %+v", gotBothReady)
	}
}

func TestSyncPoolStatusConfigMapAndStorageOptionsBinding(t *testing.T) {
	ctx := context.Background()
	fx := newHealthyFlexPoolFixture()
	fx.ciliumPod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}

	doc := sandboxplatform.Configuration{
		Version:       "v2",
		Registrations: map[api.SandboxType]sandbox.Registration{},
		Platforms:     map[api.SandboxType]sandboxpolicy.Platform{},
		Pools: map[string]sandboxplatform.PoolConfiguration{
			"flex-pool-a": fx.poolConfig,
		},
		RuntimeClasses: map[string]sandboxplatform.RuntimePrerequisite{
			"flex-pool-a": {UID: fx.runtimeClass.UID, Handler: fx.runtimeClass.Handler},
		},
		StorageClasses: map[string]sandboxplatform.StoragePrerequisite{
			"flex-nfs-pool-a": {UID: fx.storageClass.UID, Provisioner: fx.storageClass.Provisioner},
		},
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}

	kube := fx.client(t)
	platCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Namespace: "cetirun-system",
			Name:      "sandbox-platform",
			UID:       types.UID("plat-cm-uid-1"),
		},
		Data: map[string]string{sandboxplatform.ConfigurationKey: string(raw)},
	}
	if err := kube.Create(ctx, platCM); err != nil {
		t.Fatal(err)
	}

	inspector := &sandboxplatform.KubernetesPoolInspector{APIReader: kube}
	t0 := time.Date(2026, 12, 18, 0, 0, 0, 0, time.UTC)
	if err := sandboxplatform.SyncPoolStatusConfigMap(ctx, kube, kube, inspector, "cetirun-system", "sandbox-platform", func() time.Time { return t0 }); err != nil {
		t.Fatalf("SyncPoolStatusConfigMap failed: %v", err)
	}

	statusCM := &corev1.ConfigMap{}
	if err := kube.Get(ctx, client.ObjectKey{Namespace: "cetirun-system", Name: sandboxplatform.PoolStatusConfigMapName}, statusCM); err != nil {
		t.Fatalf("expected pool status ConfigMap: %v", err)
	}
	rvBefore := statusCM.ResourceVersion

	// Idempotent re-sync within the 60s heartbeat window must not rewrite the ConfigMap.
	if err := sandboxplatform.SyncPoolStatusConfigMap(ctx, kube, kube, inspector, "cetirun-system", "sandbox-platform", func() time.Time { return t0.Add(30 * time.Second) }); err != nil {
		t.Fatalf("second SyncPoolStatusConfigMap failed: %v", err)
	}
	if err := kube.Get(ctx, client.ObjectKey{Namespace: "cetirun-system", Name: sandboxplatform.PoolStatusConfigMapName}, statusCM); err != nil {
		t.Fatal(err)
	}
	if statusCM.ResourceVersion != rvBefore {
		t.Fatalf("sub-minute unchanged pool status rewrote ConfigMap: rv %s -> %s", rvBefore, statusCM.ResourceVersion)
	}

	// StorageOptions surfaces bound Pool.Status when fresh, and drops it once stale (> 3m).
	src := &sandboxplatform.KubernetesSource{
		APIReader: kube,
		Namespace: "cetirun-system",
		Name:      "sandbox-platform",
		Now:       func() time.Time { return t0.Add(30 * time.Second) },
	}
	opts, err := src.StorageOptions(ctx)
	if err != nil {
		t.Fatalf("StorageOptions failed: %v", err)
	}
	if len(opts.Pools) != 1 || opts.Pools[0].Status == nil || !opts.Pools[0].Status.Ready || opts.Pools[0].Status.ReadyNodeCount != 1 {
		t.Fatalf("unexpected pool options: %+v", opts.Pools)
	}

	srcExpired := &sandboxplatform.KubernetesSource{
		APIReader: kube,
		Namespace: "cetirun-system",
		Name:      "sandbox-platform",
		Now:       func() time.Time { return t0.Add(4 * time.Minute) },
	}
	optsExpired, err := srcExpired.StorageOptions(ctx)
	if err != nil {
		t.Fatalf("StorageOptions expired check failed: %v", err)
	}
	if len(optsExpired.Pools) != 1 || optsExpired.Pools[0].Status != nil {
		t.Fatalf("expected stale (>3m) pool status to be dropped, got %+v", optsExpired.Pools)
	}

	// Heartbeat re-sync after >= 60s refreshes ObservedAt so active Operators keep status fresh.
	if err := sandboxplatform.SyncPoolStatusConfigMap(ctx, kube, kube, inspector, "cetirun-system", "sandbox-platform", func() time.Time { return t0.Add(2 * time.Minute) }); err != nil {
		t.Fatalf("heartbeat SyncPoolStatusConfigMap failed: %v", err)
	}
	optsRefreshed, err := srcExpired.StorageOptions(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if len(optsRefreshed.Pools) != 1 || optsRefreshed.Pools[0].Status == nil || !optsRefreshed.Pools[0].Status.Ready {
		t.Fatalf("expected refreshed heartbeat status to be valid at t0+4m, got %+v", optsRefreshed.Pools)
	}

	// Editing platform.json invalidates stale pool status until Operator syncs the new revision.
	docEdited := doc
	poolEdited := docEdited.Pools["flex-pool-a"]
	poolEdited.Registration.Capabilities.Revision = "rev-2"
	docEdited.Pools["flex-pool-a"] = poolEdited
	rawEdited, err := json.Marshal(docEdited)
	if err != nil {
		t.Fatal(err)
	}
	platCM.Data[sandboxplatform.ConfigurationKey] = string(rawEdited)
	if err := kube.Update(ctx, platCM); err != nil {
		t.Fatal(err)
	}
	optsStale, err := src.StorageOptions(ctx)
	if err != nil {
		t.Fatalf("StorageOptions after edit failed: %v", err)
	}
	if len(optsStale.Pools) != 1 || optsStale.Pools[0].Status != nil {
		t.Fatalf("expected stale pool status to be ignored before re-sync, got %+v", optsStale.Pools)
	}
}
