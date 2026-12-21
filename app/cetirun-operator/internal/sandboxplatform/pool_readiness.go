// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxplatform

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"maps"
	"net/netip"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	corev1 "k8s.io/api/core/v1"
	nodev1 "k8s.io/api/node/v1"
	storagev1 "k8s.io/api/storage/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	"sigs.k8s.io/controller-runtime/pkg/client"
	strictjson "sigs.k8s.io/json"
	"sigs.k8s.io/yaml"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
)

const (
	// PoolStatusConfigMapName is the Operator-published ConfigMap exposing live
	// named-pool readiness to the Portal without granting cluster-wide Node or
	// kube-system RBAC to the Portal ServiceAccount.
	PoolStatusConfigMapName     = "cetirun-sandbox-pool-status"
	PoolStatusKey               = "pool-status.json"
	PoolStatusVersion           = "v1"
	MaxPoolStatusBytes          = 256 * 1024
	PoolStatusHeartbeatInterval = time.Minute
	MaxPoolStatusStaleness      = 3 * time.Minute

	nodeRestrictionLabelPrefix   = "node-restriction.kubernetes.io/"
	flexTaintKey                 = "cetirun.microsoft.com/flex"
	unboundedGatewayTaintKey     = "net.unbounded-cloud.io/gateway-node"
	unboundedGatewayLabelKey     = "net.unbounded-cloud.io/gateway"
	unboundedGatewayPoolLabelKey = "node-restriction.kubernetes.io/unbounded-gateway-pool"
	nfsCSIProvisioner            = "nfs.csi.k8s.io"
	ciliumConfigNamespace        = "kube-system"
	ciliumConfigName             = "cilium-config"
	unboundedConfigNamespace     = "unbounded-system"
	unboundedConfigName          = "unbounded-net-config"
)

var forbiddenCiliumDevicePrefixes = []string{
	"unbounded",
	"wg",
	"cilium",
	"vxlan",
	"geneve",
}

// PoolReadiness describes the observed in-cluster readiness of a named Sandbox pool.
type PoolReadiness struct {
	Ready          bool   `json:"ready"`
	ReadyNodeCount int    `json:"readyNodeCount"`
	Reason         string `json:"reason,omitempty"`
	Message        string `json:"message,omitempty"`
}

// PoolStatusDocument is the serialized payload of ConfigMap/cetirun-sandbox-pool-status.
// Readers verify that PlatformConfigMapName, PlatformConfigMapUID, and
// PlatformContentSHA256 match the active platform.json ConfigMap before consuming Pools.
type PoolStatusDocument struct {
	Version               string                   `json:"version"`
	PlatformConfigMapName string                   `json:"platformConfigMapName"`
	PlatformConfigMapUID  types.UID                `json:"platformConfigMapUID"`
	PlatformContentSHA256 string                   `json:"platformContentSHA256"`
	ObservedAt            metav1.Time              `json:"observedAt"`
	Pools                 map[string]PoolReadiness `json:"pools"`
}

// PoolInspector evaluates live cluster readiness for one named Sandbox pool.
type PoolInspector interface {
	InspectPool(ctx context.Context, poolName string, pool PoolConfiguration, storageClassNames []string) (PoolReadiness, error)
}

// PoolInspectorFunc adapts a function to PoolInspector.
type PoolInspectorFunc func(ctx context.Context, poolName string, pool PoolConfiguration, storageClassNames []string) (PoolReadiness, error)

func (f PoolInspectorFunc) InspectPool(ctx context.Context, poolName string, pool PoolConfiguration, storageClassNames []string) (PoolReadiness, error) {
	return f(ctx, poolName, pool, storageClassNames)
}

// KubernetesPoolInspector performs read-only Kubernetes checks for named Sandbox pools.
type KubernetesPoolInspector struct {
	APIReader client.Reader
}

var _ PoolInspector = (*KubernetesPoolInspector)(nil)

// InspectPool checks live Node, RuntimeClass, CSI, Cilium, and Unbounded-Net readiness
// for a named pool. Transient API read errors return a non-nil error; observed cluster
// misconfiguration or missing capacity returns a PoolReadiness with Ready=false and nil error.
func (i *KubernetesPoolInspector) InspectPool(ctx context.Context, poolName string, pool PoolConfiguration, storageClassNames []string) (PoolReadiness, error) {
	if i == nil || i.APIReader == nil {
		return PoolReadiness{}, fmt.Errorf("%w: pool readiness requires an authoritative Kubernetes reader", sandboxpolicy.ErrUnavailable)
	}
	rcName := strings.TrimSpace(pool.Registration.Capabilities.RuntimeClassName)
	if rcName == "" {
		return PoolReadiness{
			Ready:   false,
			Reason:  "InvalidRuntimeScheduling",
			Message: fmt.Sprintf("Pool %s has no registered RuntimeClassName.", poolName),
		}, nil
	}
	rc := &nodev1.RuntimeClass{}
	if err := i.APIReader.Get(ctx, client.ObjectKey{Name: rcName}, rc); err != nil {
		if apierrors.IsNotFound(err) {
			return PoolReadiness{
				Ready:   false,
				Reason:  "RuntimeClassMissing",
				Message: fmt.Sprintf("RuntimeClass %s for pool %s does not exist.", rcName, poolName),
			}, nil
		}
		return PoolReadiness{}, fmt.Errorf("read RuntimeClass %s: %w", rcName, err)
	}
	if !rc.DeletionTimestamp.IsZero() {
		return PoolReadiness{
			Ready:   false,
			Reason:  "RuntimeClassTerminating",
			Message: fmt.Sprintf("RuntimeClass %s for pool %s is terminating.", rcName, poolName),
		}, nil
	}

	if pool.Type != api.SandboxContainer {
		if rc.Scheduling == nil || len(rc.Scheduling.NodeSelector) == 0 {
			return PoolReadiness{Ready: true, Reason: "PoolReady"}, nil
		}
		nodes := &corev1.NodeList{}
		if err := i.APIReader.List(ctx, nodes); err != nil {
			return PoolReadiness{}, fmt.Errorf("list Nodes for pool %s: %w", poolName, err)
		}
		readyNodes := 0
		for idx := range nodes.Items {
			node := &nodes.Items[idx]
			if node.DeletionTimestamp.IsZero() && !node.Spec.Unschedulable &&
				labelsMatchSelector(node.Labels, rc.Scheduling.NodeSelector) && nodeIsReady(node) {
				readyNodes++
			}
		}
		if readyNodes == 0 {
			return PoolReadiness{
				Ready:   false,
				Reason:  "PoolNodesUnavailable",
				Message: fmt.Sprintf("Pool %s has no Ready schedulable nodes matching RuntimeClass %s.", poolName, rcName),
			}, nil
		}
		return PoolReadiness{
			Ready:          true,
			ReadyNodeCount: readyNodes,
			Reason:         "PoolReady",
			Message:        fmt.Sprintf("Pool %s has %d Ready node(s).", poolName, readyNodes),
		}, nil
	}

	// Named container (AKS Flex) pool checks:
	if msg := validateFlexRuntimeClassScheduling(rc); msg != "" {
		return PoolReadiness{
			Ready:   false,
			Reason:  "InvalidRuntimeScheduling",
			Message: fmt.Sprintf("RuntimeClass %s for pool %s is invalid: %s", rcName, poolName, msg),
		}, nil
	}

	nodes := &corev1.NodeList{}
	if err := i.APIReader.List(ctx, nodes); err != nil {
		return PoolReadiness{}, fmt.Errorf("list Nodes for pool %s: %w", poolName, err)
	}
	var matchedNodes []*corev1.Node
	for idx := range nodes.Items {
		node := &nodes.Items[idx]
		if !node.DeletionTimestamp.IsZero() {
			continue
		}
		if labelsMatchSelector(node.Labels, rc.Scheduling.NodeSelector) {
			matchedNodes = append(matchedNodes, node)
		}
	}
	if len(matchedNodes) == 0 {
		return PoolReadiness{
			Ready:   false,
			Reason:  "PoolNodesUnavailable",
			Message: fmt.Sprintf("Pool %s has no registered nodes matching RuntimeClass %s.", poolName, rcName),
		}, nil
	}

	var readyNodes []*corev1.Node
	for _, node := range matchedNodes {
		if msg := validateFlexPoolNodeIsolation(node, rc.Scheduling.Tolerations); msg != "" {
			return PoolReadiness{
				Ready:   false,
				Reason:  "PoolIsolationInvalid",
				Message: fmt.Sprintf("Pool %s node %s violates Flex isolation: %s", poolName, node.Name, msg),
			}, nil
		}
		if !node.Spec.Unschedulable && nodeIsReady(node) {
			readyNodes = append(readyNodes, node)
		}
	}
	if len(readyNodes) == 0 {
		return PoolReadiness{
			Ready:   false,
			Reason:  "PoolNodesUnavailable",
			Message: fmt.Sprintf("Pool %s has 0 Ready schedulable nodes (%d matched).", poolName, len(matchedNodes)),
		}, nil
	}

	usableNodeNames := make(map[string]bool, len(readyNodes))
	for _, node := range readyNodes {
		usableNodeNames[node.Name] = true
	}

	classesToCheck := storageClassNames
	if len(classesToCheck) == 0 {
		classesToCheck = pool.AllowedHomeStorageClasses
	}
	requiredDrivers := make(map[string]bool)
	for _, scName := range classesToCheck {
		scName = strings.TrimSpace(scName)
		if scName == "" {
			continue
		}
		sc := &storagev1.StorageClass{}
		if err := i.APIReader.Get(ctx, client.ObjectKey{Name: scName}, sc); err != nil {
			if apierrors.IsNotFound(err) {
				return PoolReadiness{
					Ready:   false,
					Reason:  "StorageUnavailable",
					Message: fmt.Sprintf("StorageClass %s for pool %s does not exist.", scName, poolName),
				}, nil
			}
			return PoolReadiness{}, fmt.Errorf("read StorageClass %s: %w", scName, err)
		}
		if !sc.DeletionTimestamp.IsZero() {
			return PoolReadiness{
				Ready:   false,
				Reason:  "StorageUnavailable",
				Message: fmt.Sprintf("StorageClass %s for pool %s is terminating.", scName, poolName),
			}, nil
		}
		if sc.Provisioner == nfsCSIProvisioner {
			if msg := validateFlexNFSStorageClass(sc); msg != "" {
				return PoolReadiness{
					Ready:   false,
					Reason:  "InvalidStorageConfiguration",
					Message: fmt.Sprintf("StorageClass %s for pool %s is invalid: %s", scName, poolName, msg),
				}, nil
			}
		}
		requiredDrivers[sc.Provisioner] = true
	}

	for driverName := range requiredDrivers {
		driver := &storagev1.CSIDriver{}
		if err := i.APIReader.Get(ctx, client.ObjectKey{Name: driverName}, driver); err != nil {
			if apierrors.IsNotFound(err) {
				return PoolReadiness{
					Ready:   false,
					Reason:  "StorageDriverUnavailable",
					Message: fmt.Sprintf("CSIDriver %s required by pool %s is not installed.", driverName, poolName),
				}, nil
			}
			return PoolReadiness{}, fmt.Errorf("read CSIDriver %s: %w", driverName, err)
		}
		if !driver.DeletionTimestamp.IsZero() {
			return PoolReadiness{
				Ready:   false,
				Reason:  "StorageDriverUnavailable",
				Message: fmt.Sprintf("CSIDriver %s required by pool %s is terminating.", driverName, poolName),
			}, nil
		}
	}

	if len(requiredDrivers) > 0 {
		for nodeName := range usableNodeNames {
			csiNode := &storagev1.CSINode{}
			if err := i.APIReader.Get(ctx, client.ObjectKey{Name: nodeName}, csiNode); err != nil {
				if apierrors.IsNotFound(err) {
					delete(usableNodeNames, nodeName)
					continue
				}
				return PoolReadiness{}, fmt.Errorf("read CSINode %s: %w", nodeName, err)
			}
			registered := make(map[string]bool, len(csiNode.Spec.Drivers))
			for _, drv := range csiNode.Spec.Drivers {
				registered[drv.Name] = true
			}
			for req := range requiredDrivers {
				if !registered[req] {
					delete(usableNodeNames, nodeName)
					break
				}
			}
		}
		if len(usableNodeNames) == 0 {
			return PoolReadiness{
				Ready:   false,
				Reason:  "StorageDriverUnavailable",
				Message: fmt.Sprintf("No Ready node in pool %s has registered required CSI driver(s) (%s).", poolName, strings.Join(slices.Sorted(maps.Keys(requiredDrivers)), ", ")),
			}, nil
		}
	}

	if pool.Platform.Adapter.Name == sandboxpolicy.Cilium {
		ciliumCM := &corev1.ConfigMap{}
		if err := i.APIReader.Get(ctx, client.ObjectKey{Namespace: ciliumConfigNamespace, Name: ciliumConfigName}, ciliumCM); err != nil {
			if apierrors.IsNotFound(err) {
				return PoolReadiness{
					Ready:   false,
					Reason:  "CNIUnavailable",
					Message: fmt.Sprintf("ConfigMap %s/%s is missing.", ciliumConfigNamespace, ciliumConfigName),
				}, nil
			}
			return PoolReadiness{}, fmt.Errorf("read %s/%s: %w", ciliumConfigNamespace, ciliumConfigName, err)
		}
		if msg := validateFlexCiliumConfig(ciliumCM.Data); msg != "" {
			return PoolReadiness{
				Ready:   false,
				Reason:  "CNIConfigurationInvalid",
				Message: fmt.Sprintf("Cilium configuration for pool %s is invalid: %s", poolName, msg),
			}, nil
		}
		ciliumPods := &corev1.PodList{}
		if err := i.APIReader.List(ctx, ciliumPods, client.InNamespace(ciliumConfigNamespace), client.MatchingLabels{"k8s-app": "cilium"}); err != nil {
			return PoolReadiness{}, fmt.Errorf("list Cilium Pods: %w", err)
		}
		readyCiliumNodes := readyPodNodeSet(ciliumPods.Items, nil)
		for nodeName := range usableNodeNames {
			if !readyCiliumNodes[nodeName] {
				delete(usableNodeNames, nodeName)
			}
		}
		if len(usableNodeNames) == 0 {
			return PoolReadiness{
				Ready:   false,
				Reason:  "CNIUnavailable",
				Message: fmt.Sprintf("No Ready node in pool %s has a Ready Cilium agent Pod.", poolName),
			}, nil
		}
	}

	unboundedCM := &corev1.ConfigMap{}
	if err := i.APIReader.Get(ctx, client.ObjectKey{Namespace: unboundedConfigNamespace, Name: unboundedConfigName}, unboundedCM); err != nil {
		if !apierrors.IsNotFound(err) {
			return PoolReadiness{}, fmt.Errorf("read %s/%s: %w", unboundedConfigNamespace, unboundedConfigName, err)
		}
	} else {
		if msg := validateUnboundedConfig(unboundedCM.Data); msg != "" {
			return PoolReadiness{
				Ready:   false,
				Reason:  "UnderlayConfigurationInvalid",
				Message: fmt.Sprintf("Unbounded-Net configuration for pool %s is invalid: %s", poolName, msg),
			}, nil
		}
		unboundedPods := &corev1.PodList{}
		if err := i.APIReader.List(ctx, unboundedPods, client.InNamespace(unboundedConfigNamespace)); err != nil {
			return PoolReadiness{}, fmt.Errorf("list Unbounded-Net Pods: %w", err)
		}
		readyUnbNode := readyPodNodeSet(unboundedPods.Items, func(pod *corev1.Pod) bool {
			return pod.Labels["app.kubernetes.io/name"] == "unbounded-net-node" || strings.HasPrefix(pod.Name, "unbounded-net-node")
		})
		readyUnbProxy := readyPodNodeSet(unboundedPods.Items, func(pod *corev1.Pod) bool {
			return strings.HasPrefix(pod.Labels["app.kubernetes.io/name"], "unbounded-net-kube-proxy") || strings.HasPrefix(pod.Name, "unbounded-net-kube-proxy")
		})
		for nodeName := range usableNodeNames {
			if !readyUnbNode[nodeName] || !readyUnbProxy[nodeName] {
				delete(usableNodeNames, nodeName)
			}
		}
		if len(usableNodeNames) == 0 {
			return PoolReadiness{
				Ready:   false,
				Reason:  "UnderlayUnavailable",
				Message: fmt.Sprintf("No Ready node in pool %s has Ready Unbounded-Net node and service-proxy Pods.", poolName),
			}, nil
		}
	}

	return PoolReadiness{
		Ready:          true,
		ReadyNodeCount: len(usableNodeNames),
		Reason:         "PoolReady",
		Message:        fmt.Sprintf("Pool %s has %d Ready node(s) with verified runtime, CSI, and CNI prerequisites.", poolName, len(usableNodeNames)),
	}, nil
}

// SyncPoolStatusConfigMap evaluates all available named pools in platform.json and
// writes ConfigMap/cetirun-sandbox-pool-status when the bound source or pool readiness changes.
func SyncPoolStatusConfigMap(ctx context.Context, writer client.Client, apiReader client.Reader, inspector PoolInspector, namespace, platformConfigMapName string, now func() time.Time) error {
	if writer == nil || apiReader == nil || inspector == nil {
		return nil
	}
	if len(validation.IsDNS1123Label(namespace)) != 0 || len(validation.IsDNS1123Subdomain(platformConfigMapName)) != 0 ||
		platformConfigMapName == PoolStatusConfigMapName {
		return nil
	}
	cm := &corev1.ConfigMap{}
	if err := apiReader.Get(ctx, client.ObjectKey{Namespace: namespace, Name: platformConfigMapName}, cm); err != nil {
		if apierrors.IsNotFound(err) {
			return nil
		}
		return fmt.Errorf("read platform configuration %s/%s: %w", namespace, platformConfigMapName, err)
	}
	if !cm.DeletionTimestamp.IsZero() {
		return nil
	}
	rawPlatform := cm.Data[ConfigurationKey]
	document, err := decodeSandboxPlatformConfiguration(rawPlatform)
	if err != nil {
		return nil
	}
	poolsStatus := make(map[string]PoolReadiness, len(document.Pools))
	for _, name := range slices.Sorted(maps.Keys(document.Pools)) {
		entry := document.Pools[name]
		if !entry.Registration.Available {
			continue
		}
		readiness, err := inspector.InspectPool(ctx, name, entry, entry.AllowedHomeStorageClasses)
		if err != nil {
			return err
		}
		poolsStatus[name] = readiness
	}

	observedNow := configurationNow(now)
	desired := PoolStatusDocument{
		Version:               PoolStatusVersion,
		PlatformConfigMapName: platformConfigMapName,
		PlatformConfigMapUID:  cm.UID,
		PlatformContentSHA256: sha256Hex(rawPlatform),
		ObservedAt:            metav1.NewTime(observedNow),
		Pools:                 poolsStatus,
	}

	existing := &corev1.ConfigMap{}
	err = apiReader.Get(ctx, client.ObjectKey{Namespace: namespace, Name: PoolStatusConfigMapName}, existing)
	if err != nil && !apierrors.IsNotFound(err) {
		return fmt.Errorf("read %s/%s: %w", namespace, PoolStatusConfigMapName, err)
	}
	if err == nil {
		if current, decErr := decodePoolStatusDocument(existing.Data[PoolStatusKey]); decErr == nil {
			age := observedNow.Sub(current.ObservedAt.Time)
			if current.Version == desired.Version &&
				current.PlatformConfigMapName == desired.PlatformConfigMapName &&
				current.PlatformConfigMapUID == desired.PlatformConfigMapUID &&
				current.PlatformContentSHA256 == desired.PlatformContentSHA256 &&
				!current.ObservedAt.IsZero() &&
				age >= 0 && age < PoolStatusHeartbeatInterval &&
				reflect.DeepEqual(current.Pools, desired.Pools) {
				return nil
			}
		}
		encoded, marshalErr := json.Marshal(desired)
		if marshalErr != nil {
			return marshalErr
		}
		updated := existing.DeepCopy()
		if updated.Data == nil {
			updated.Data = map[string]string{}
		}
		updated.Data[PoolStatusKey] = string(encoded)
		return writer.Update(ctx, updated)
	}

	encoded, marshalErr := json.Marshal(desired)
	if marshalErr != nil {
		return marshalErr
	}
	created := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Namespace: namespace,
			Name:      PoolStatusConfigMapName,
			Labels: map[string]string{
				"app.kubernetes.io/managed-by": "cetirun-operator",
			},
		},
		Data: map[string]string{
			PoolStatusKey: string(encoded),
		},
	}
	if createErr := writer.Create(ctx, created); createErr != nil && !apierrors.IsAlreadyExists(createErr) {
		return createErr
	}
	return nil
}

func readBoundPoolStatusMap(ctx context.Context, reader client.Reader, namespace, platformName string, platformUID types.UID, rawPlatform string, now func() time.Time) map[string]PoolReadiness {
	if reader == nil || platformName == PoolStatusConfigMapName {
		return nil
	}
	statusCM := &corev1.ConfigMap{}
	if err := reader.Get(ctx, client.ObjectKey{Namespace: namespace, Name: PoolStatusConfigMapName}, statusCM); err != nil {
		return nil
	}
	if !statusCM.DeletionTimestamp.IsZero() {
		return nil
	}
	doc, err := decodePoolStatusDocument(statusCM.Data[PoolStatusKey])
	if err != nil {
		return nil
	}
	if doc.Version != PoolStatusVersion ||
		doc.PlatformConfigMapName != platformName ||
		doc.PlatformConfigMapUID != platformUID ||
		doc.PlatformContentSHA256 != sha256Hex(rawPlatform) ||
		doc.ObservedAt.IsZero() {
		return nil
	}
	observedNow := configurationNow(now)
	if !observedNow.IsZero() {
		age := observedNow.Sub(doc.ObservedAt.Time)
		if age > MaxPoolStatusStaleness || age < -time.Minute {
			return nil
		}
	}
	return doc.Pools
}

func decodePoolStatusDocument(raw string) (PoolStatusDocument, error) {
	var doc PoolStatusDocument
	if raw == "" || len(raw) > MaxPoolStatusBytes || !utf8.ValidString(raw) {
		return doc, fmt.Errorf("invalid pool status document bounds")
	}
	strictErrs, err := strictjson.UnmarshalStrict([]byte(raw), &doc)
	if err != nil || len(strictErrs) != 0 {
		return PoolStatusDocument{}, fmt.Errorf("malformed pool status JSON")
	}
	return doc, nil
}

func sha256Hex(raw string) string {
	sum := sha256.Sum256([]byte(raw))
	return hex.EncodeToString(sum[:])
}

func validateFlexRuntimeClassScheduling(rc *nodev1.RuntimeClass) string {
	if rc.Scheduling == nil || len(rc.Scheduling.NodeSelector) == 0 {
		return "scheduling.nodeSelector is required"
	}
	hasNodeRestrictionKey := false
	for k, v := range rc.Scheduling.NodeSelector {
		if strings.HasPrefix(k, nodeRestrictionLabelPrefix) && strings.TrimSpace(v) != "" {
			hasNodeRestrictionKey = true
			break
		}
	}
	if !hasNodeRestrictionKey {
		return "scheduling.nodeSelector must bind a node-restriction.kubernetes.io/* pool label"
	}
	hasFlexToleration := false
	for _, tol := range rc.Scheduling.Tolerations {
		op := tol.Operator
		if op == "" {
			op = corev1.TolerationOpEqual
		}
		if tol.Key == flexTaintKey && op == corev1.TolerationOpEqual &&
			strings.TrimSpace(tol.Value) != "" && tol.Effect == corev1.TaintEffectNoSchedule {
			hasFlexToleration = true
			break
		}
	}
	if !hasFlexToleration {
		return "scheduling.tolerations must include an Equal NoSchedule toleration for cetirun.microsoft.com/flex"
	}
	return ""
}

func validateFlexPoolNodeIsolation(node *corev1.Node, tolerations []corev1.Toleration) string {
	if strings.TrimSpace(node.Labels[unboundedGatewayLabelKey]) != "" ||
		strings.TrimSpace(node.Labels[unboundedGatewayPoolLabelKey]) != "" {
		return "node carries an Unbounded-Net gateway selector label"
	}
	hasMatchingFlexTaint := false
	for _, taint := range node.Spec.Taints {
		if taint.Key == unboundedGatewayTaintKey {
			return "node carries the dedicated gateway taint net.unbounded-cloud.io/gateway-node"
		}
		if taint.Key == flexTaintKey && taint.Effect == corev1.TaintEffectNoSchedule && tolerationsMatchTaint(tolerations, taint) {
			hasMatchingFlexTaint = true
		}
	}
	if !hasMatchingFlexTaint {
		return "node is missing the required cetirun.microsoft.com/flex NoSchedule taint"
	}
	return ""
}

func tolerationsMatchTaint(tolerations []corev1.Toleration, taint corev1.Taint) bool {
	for _, tol := range tolerations {
		op := tol.Operator
		if op == "" {
			op = corev1.TolerationOpEqual
		}
		if tol.Effect != "" && tol.Effect != taint.Effect {
			continue
		}
		if op == corev1.TolerationOpExists && (tol.Key == "" || tol.Key == taint.Key) {
			return true
		}
		if op == corev1.TolerationOpEqual && tol.Key == taint.Key && tol.Value == taint.Value {
			return true
		}
	}
	return false
}

func validateFlexNFSStorageClass(sc *storagev1.StorageClass) string {
	if sc.ReclaimPolicy == nil || *sc.ReclaimPolicy != corev1.PersistentVolumeReclaimDelete {
		return "reclaimPolicy must be Delete"
	}
	if !strings.EqualFold(strings.TrimSpace(sc.Parameters["onDelete"]), "delete") {
		return "parameters.onDelete must be delete"
	}
	server := strings.TrimSpace(sc.Parameters["server"])
	addr, err := netip.ParseAddr(server)
	if err != nil || !addr.Is4() {
		return "parameters.server must be a literal IPv4 address"
	}
	if strings.TrimSpace(sc.Parameters["share"]) == "" {
		return "parameters.share is required"
	}
	subDir := strings.ToLower(strings.TrimSpace(sc.Parameters["subDir"]))
	hasUniqueSubDir := strings.Contains(subDir, "${pv.metadata.name}") ||
		strings.Contains(subDir, "${pvc.metadata.uid}") ||
		(strings.Contains(subDir, "${pvc.metadata.namespace}") && strings.Contains(subDir, "${pvc.metadata.name}"))
	if !hasUniqueSubDir {
		return "parameters.subDir must isolate each volume (for example ${pv.metadata.name})"
	}
	hasNFSv41 := false
	hasHard := false
	for _, rawOpt := range sc.MountOptions {
		for _, opt := range strings.Split(rawOpt, ",") {
			opt = strings.TrimSpace(strings.ToLower(opt))
			switch opt {
			case "nfsvers=4.1", "vers=4.1":
				hasNFSv41 = true
			case "hard":
				hasHard = true
			case "noresvport":
				return "mountOptions must not enable noresvport"
			}
		}
	}
	if !hasNFSv41 || !hasHard {
		return "mountOptions must include nfsvers=4.1 and hard"
	}
	return ""
}

func validateFlexCiliumConfig(data map[string]string) string {
	if strings.TrimSpace(data["routing-mode"]) != "native" {
		return "routing-mode must be native"
	}
	if !strings.EqualFold(strings.TrimSpace(data["enable-ipv4-masquerade"]), "false") {
		return "enable-ipv4-masquerade must be false"
	}
	if !strings.EqualFold(strings.TrimSpace(data["kube-proxy-replacement"]), "false") {
		return "kube-proxy-replacement must be false"
	}
	if strings.EqualFold(strings.TrimSpace(data["bpf-lb-sock"]), "true") {
		return "bpf-lb-sock must not be true"
	}
	if strings.EqualFold(strings.TrimSpace(data["enable-wireguard"]), "true") ||
		strings.EqualFold(strings.TrimSpace(data["enable-ipsec"]), "true") {
		return "Cilium encryption must be disabled when using Unbounded-Net tunnels"
	}
	if rawMTU := strings.TrimSpace(data["mtu"]); rawMTU != "" {
		mtu, err := strconv.Atoi(rawMTU)
		if err != nil || mtu < 1280 || mtu > 1420 {
			return "mtu must be between 1280 and 1420"
		}
	}
	rawDevices := strings.TrimSpace(data["devices"])
	if rawDevices == "" {
		return "devices must explicitly list physical NIC patterns"
	}
	tokens := strings.FieldsFunc(rawDevices, func(r rune) bool {
		return r == ',' || r == ' ' || r == '\t' || r == '\n' || r == '{' || r == '}'
	})
	if len(tokens) == 0 {
		return "devices must explicitly list physical NIC patterns"
	}
	for _, tok := range tokens {
		trimmed := strings.ToLower(strings.TrimSpace(tok))
		hasWildcard := strings.HasSuffix(trimmed, "+") || strings.HasSuffix(trimmed, "*")
		clean := strings.TrimRight(trimmed, "+*")
		if clean == "" || clean == "lo" {
			return fmt.Sprintf("devices pattern %q is not permitted", tok)
		}
		for _, forbidden := range forbiddenCiliumDevicePrefixes {
			if strings.HasPrefix(clean, forbidden) || (hasWildcard && strings.HasPrefix(forbidden, clean)) {
				return fmt.Sprintf("devices pattern %q must not match tunnel interface prefix %q", tok, forbidden)
			}
		}
	}
	return ""
}

func validateUnboundedConfig(data map[string]string) string {
	raw := strings.TrimSpace(data["config.yaml"])
	if raw == "" {
		return "config.yaml is missing node.manageSameSitePodRoutes: true"
	}
	var parsed struct {
		Node struct {
			ManageSameSitePodRoutes *bool `json:"manageSameSitePodRoutes"`
		} `json:"node"`
	}
	if err := yaml.Unmarshal([]byte(raw), &parsed); err != nil {
		return "config.yaml cannot be parsed"
	}
	if parsed.Node.ManageSameSitePodRoutes == nil || !*parsed.Node.ManageSameSitePodRoutes {
		return "node.manageSameSitePodRoutes must be true"
	}
	return ""
}

func labelsMatchSelector(labels, selector map[string]string) bool {
	if len(selector) == 0 {
		return false
	}
	for k, v := range selector {
		if labels[k] != v {
			return false
		}
	}
	return true
}

func nodeIsReady(node *corev1.Node) bool {
	if node == nil {
		return false
	}
	for _, cond := range node.Status.Conditions {
		if cond.Type == corev1.NodeReady {
			return cond.Status == corev1.ConditionTrue
		}
	}
	return false
}

func readyPodNodeSet(pods []corev1.Pod, filter func(*corev1.Pod) bool) map[string]bool {
	out := make(map[string]bool)
	for idx := range pods {
		pod := &pods[idx]
		if !pod.DeletionTimestamp.IsZero() || pod.Spec.NodeName == "" {
			continue
		}
		if pod.Status.Phase == corev1.PodSucceeded || pod.Status.Phase == corev1.PodFailed {
			continue
		}
		if filter != nil && !filter(pod) {
			continue
		}
		for _, cond := range pod.Status.Conditions {
			if cond.Type == corev1.PodReady && cond.Status == corev1.ConditionTrue {
				out[pod.Spec.NodeName] = true
				break
			}
		}
	}
	return out
}
