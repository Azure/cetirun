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
	"path"
	"reflect"
	"regexp"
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

	nodeRestrictionLabelPrefix = "node-restriction.kubernetes.io/"
	flexTaintKey               = "cetirun.microsoft.com/flex"
	nfsCSIProvisioner          = "nfs.csi.k8s.io"
	nfsCSIControllerAppLabel   = "csi-nfs-controller"
	ciliumConfigNamespace      = "kube-system"
	ciliumConfigName           = "cilium-config"
	unboundedConfigNamespace   = "unbounded-system"
	unboundedConfigName        = "unbounded-net-config"
)

var (
	forbiddenUnboundedGatewayLabelKeys = []string{
		"net.unbounded-cloud.io/gateway",
		"unbounded-cloud.io/gateway",
		"net.unbounded-cloud.io/gateway-pool",
		"unbounded-cloud.io/gateway-pool",
		"node-restriction.kubernetes.io/unbounded-gateway-pool",
	}
	forbiddenUnboundedGatewayTaintKeys = []string{
		"net.unbounded-cloud.io/gateway-node",
		"unbounded-cloud.io/gateway-node",
	}
	forbiddenCiliumDevicePrefixes = []string{
		"unbounded",
		"wg",
		"cilium",
		"vxlan",
		"geneve",
	}
	octalDigitsRe    = regexp.MustCompile(`^[0-7]+$`)
	nfsPlaceholderRe = regexp.MustCompile(`\$\{[^}]+\}`)
)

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
		effectiveTols := effectiveSandboxPodTolerations(rc.Scheduling.Tolerations)
		readyNodes := 0
		for idx := range nodes.Items {
			node := &nodes.Items[idx]
			if labelsMatchSelector(node.Labels, rc.Scheduling.NodeSelector) &&
				nodeSchedulableWithTolerations(node, effectiveTols) {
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

	effectiveTols := effectiveSandboxPodTolerations(rc.Scheduling.Tolerations)
	var eligibleNodeNames []string
	for _, node := range matchedNodes {
		if msg := validateFlexPoolNodeIsolation(node, rc.Scheduling.Tolerations); msg != "" {
			return PoolReadiness{
				Ready:   false,
				Reason:  "PoolIsolationInvalid",
				Message: fmt.Sprintf("Pool %s node %s violates Flex isolation: %s", poolName, node.Name, msg),
			}, nil
		}
		if nodeSchedulableWithTolerations(node, effectiveTols) {
			eligibleNodeNames = append(eligibleNodeNames, node.Name)
		}
	}
	slices.Sort(eligibleNodeNames)
	if len(eligibleNodeNames) == 0 {
		return PoolReadiness{
			Ready:   false,
			Reason:  "PoolNodesUnavailable",
			Message: fmt.Sprintf("Pool %s has 0 Ready schedulable nodes (%d matched).", poolName, len(matchedNodes)),
		}, nil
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

	sortedDrivers := slices.Sorted(maps.Keys(requiredDrivers))
	for _, driverName := range sortedDrivers {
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

	if requiredDrivers[nfsCSIProvisioner] {
		nfsCtrlPods := &corev1.PodList{}
		if err := i.APIReader.List(ctx, nfsCtrlPods, client.InNamespace(ciliumConfigNamespace), client.MatchingLabels{"app": nfsCSIControllerAppLabel}); err != nil {
			return PoolReadiness{}, fmt.Errorf("list %s Pods: %w", nfsCSIControllerAppLabel, err)
		}
		if len(readyPodNodeSet(nfsCtrlPods.Items, nil)) == 0 {
			return PoolReadiness{
				Ready:   false,
				Reason:  "StorageDriverUnavailable",
				Message: fmt.Sprintf("No Ready %s Pod in %s for pool %s.", nfsCSIControllerAppLabel, ciliumConfigNamespace, poolName),
			}, nil
		}
		for idx := range nfsCtrlPods.Items {
			pod := &nfsCtrlPods.Items[idx]
			if !pod.DeletionTimestamp.IsZero() || pod.Status.Phase == corev1.PodFailed || pod.Status.Phase == corev1.PodSucceeded {
				continue
			}
			if msg := validateNFSControllerDefaultOnDelete(pod); msg != "" {
				return PoolReadiness{
					Ready:   false,
					Reason:  "InvalidStorageConfiguration",
					Message: fmt.Sprintf("NFS controller Pod %s/%s for pool %s: %s", pod.Namespace, pod.Name, poolName, msg),
				}, nil
			}
		}
	}

	if len(sortedDrivers) > 0 {
		for _, nodeName := range eligibleNodeNames {
			csiNode := &storagev1.CSINode{}
			if err := i.APIReader.Get(ctx, client.ObjectKey{Name: nodeName}, csiNode); err != nil {
				if apierrors.IsNotFound(err) {
					return PoolReadiness{
						Ready:   false,
						Reason:  "StorageDriverUnavailable",
						Message: fmt.Sprintf("Eligible node %s in pool %s has no CSINode registration for %s.", nodeName, poolName, strings.Join(sortedDrivers, ", ")),
					}, nil
				}
				return PoolReadiness{}, fmt.Errorf("read CSINode %s: %w", nodeName, err)
			}
			if !csiNode.DeletionTimestamp.IsZero() {
				return PoolReadiness{
					Ready:   false,
					Reason:  "StorageDriverUnavailable",
					Message: fmt.Sprintf("CSINode %s in pool %s is terminating.", nodeName, poolName),
				}, nil
			}
			registered := make(map[string]bool, len(csiNode.Spec.Drivers))
			for _, drv := range csiNode.Spec.Drivers {
				registered[drv.Name] = true
			}
			for _, req := range sortedDrivers {
				if !registered[req] {
					return PoolReadiness{
						Ready:   false,
						Reason:  "StorageDriverUnavailable",
						Message: fmt.Sprintf("Eligible node %s in pool %s has not registered CSI driver %s.", nodeName, poolName, req),
					}, nil
				}
			}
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
		if !ciliumCM.DeletionTimestamp.IsZero() {
			return PoolReadiness{
				Ready:   false,
				Reason:  "CNIUnavailable",
				Message: fmt.Sprintf("ConfigMap %s/%s is terminating.", ciliumConfigNamespace, ciliumConfigName),
			}, nil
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
		for _, nodeName := range eligibleNodeNames {
			if !readyCiliumNodes[nodeName] {
				return PoolReadiness{
					Ready:   false,
					Reason:  "CNIUnavailable",
					Message: fmt.Sprintf("Eligible node %s in pool %s does not have a Ready Cilium agent Pod.", nodeName, poolName),
				}, nil
			}
		}
	}

	unboundedCM := &corev1.ConfigMap{}
	unboundedCMFound := true
	if err := i.APIReader.Get(ctx, client.ObjectKey{Namespace: unboundedConfigNamespace, Name: unboundedConfigName}, unboundedCM); err != nil {
		if !apierrors.IsNotFound(err) {
			return PoolReadiness{}, fmt.Errorf("read %s/%s: %w", unboundedConfigNamespace, unboundedConfigName, err)
		}
		unboundedCMFound = false
	}
	unboundedPods := &corev1.PodList{}
	if err := i.APIReader.List(ctx, unboundedPods, client.InNamespace(unboundedConfigNamespace)); err != nil {
		return PoolReadiness{}, fmt.Errorf("list Unbounded-Net Pods: %w", err)
	}
	if unboundedCMFound || len(unboundedPods.Items) > 0 || clusterNodesHaveUnboundedFootprint(nodes.Items) {
		if !unboundedCMFound {
			return PoolReadiness{
				Ready:   false,
				Reason:  "UnderlayConfigurationInvalid",
				Message: fmt.Sprintf("ConfigMap %s/%s is missing for an observed Unbounded-Net installation.", unboundedConfigNamespace, unboundedConfigName),
			}, nil
		}
		if !unboundedCM.DeletionTimestamp.IsZero() {
			return PoolReadiness{
				Ready:   false,
				Reason:  "UnderlayConfigurationInvalid",
				Message: fmt.Sprintf("ConfigMap %s/%s is terminating.", unboundedConfigNamespace, unboundedConfigName),
			}, nil
		}
		if msg := validateUnboundedConfig(unboundedCM.Data); msg != "" {
			return PoolReadiness{
				Ready:   false,
				Reason:  "UnderlayConfigurationInvalid",
				Message: fmt.Sprintf("Unbounded-Net configuration for pool %s is invalid: %s", poolName, msg),
			}, nil
		}
		readyUnbNode := readyPodNodeSet(unboundedPods.Items, func(pod *corev1.Pod) bool {
			return pod.Labels["app.kubernetes.io/name"] == "unbounded-net-node" || strings.HasPrefix(pod.Name, "unbounded-net-node")
		})
		readyUnbProxy := readyPodNodeSet(unboundedPods.Items, func(pod *corev1.Pod) bool {
			return strings.HasPrefix(pod.Labels["app.kubernetes.io/name"], "unbounded-net-kube-proxy") || strings.HasPrefix(pod.Name, "unbounded-net-kube-proxy")
		})
		for _, nodeName := range eligibleNodeNames {
			if !readyUnbNode[nodeName] || !readyUnbProxy[nodeName] {
				return PoolReadiness{
					Ready:   false,
					Reason:  "UnderlayUnavailable",
					Message: fmt.Sprintf("Eligible node %s in pool %s does not have Ready Unbounded-Net node and service-proxy Pods.", nodeName, poolName),
				}, nil
			}
		}
	}

	return PoolReadiness{
		Ready:          true,
		ReadyNodeCount: len(eligibleNodeNames),
		Reason:         "PoolReady",
		Message:        fmt.Sprintf("Pool %s has %d Ready node(s) with verified runtime, CSI, and CNI prerequisites.", poolName, len(eligibleNodeNames)),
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
	for _, k := range forbiddenUnboundedGatewayLabelKeys {
		if strings.TrimSpace(node.Labels[k]) != "" {
			return "node carries an Unbounded-Net gateway selector label"
		}
	}
	hasMatchingFlexTaint := false
	for _, taint := range node.Spec.Taints {
		if slices.Contains(forbiddenUnboundedGatewayTaintKeys, taint.Key) {
			return fmt.Sprintf("node carries the dedicated gateway taint %s", taint.Key)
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
		if tol.Key == "" && op != corev1.TolerationOpExists {
			continue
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

// effectiveSandboxPodTolerations combines RuntimeClass scheduling tolerations with
// the Kubernetes admission defaults applied to non-BestEffort Sandbox Pods
// (DefaultTolerationSeconds NoExecute defaults and TaintToleration memory-pressure NoSchedule).
func effectiveSandboxPodTolerations(rcTolerations []corev1.Toleration) []corev1.Toleration {
	out := slices.Clone(rcTolerations)
	addDefault := func(expected corev1.Toleration) {
		for _, tol := range out {
			op := tol.Operator
			if op == "" {
				op = corev1.TolerationOpEqual
			}
			if op == corev1.TolerationOpExists && tol.Key == "" && (tol.Effect == "" || tol.Effect == expected.Effect) {
				return
			}
			if tol.Key == expected.Key && (tol.Effect == expected.Effect || tol.Effect == "") {
				return
			}
		}
		out = append(out, expected)
	}
	addDefault(corev1.Toleration{
		Key: "node.kubernetes.io/not-ready", Operator: corev1.TolerationOpExists, Effect: corev1.TaintEffectNoExecute,
	})
	addDefault(corev1.Toleration{
		Key: "node.kubernetes.io/unreachable", Operator: corev1.TolerationOpExists, Effect: corev1.TaintEffectNoExecute,
	})
	addDefault(corev1.Toleration{
		Key: "node.kubernetes.io/memory-pressure", Operator: corev1.TolerationOpExists, Effect: corev1.TaintEffectNoSchedule,
	})
	return out
}

func nodeSchedulableWithTolerations(node *corev1.Node, effectiveTolerations []corev1.Toleration) bool {
	if node == nil || !node.DeletionTimestamp.IsZero() || node.Spec.Unschedulable || !nodeIsReady(node) {
		return false
	}
	for _, taint := range node.Spec.Taints {
		if taint.Effect == corev1.TaintEffectNoSchedule || taint.Effect == corev1.TaintEffectNoExecute {
			if !tolerationsMatchTaint(effectiveTolerations, taint) {
				return false
			}
		}
	}
	return true
}

func hasUnboundedKeyPrefix(key string) bool {
	return slices.Contains(forbiddenUnboundedGatewayLabelKeys, key) ||
		strings.HasPrefix(key, "unbounded-cloud.io/") ||
		strings.HasPrefix(key, "net.unbounded-cloud.io/")
}

func clusterNodesHaveUnboundedFootprint(nodes []corev1.Node) bool {
	for idx := range nodes {
		node := &nodes[idx]
		if !node.DeletionTimestamp.IsZero() {
			continue
		}
		for k := range node.Labels {
			if hasUnboundedKeyPrefix(k) {
				return true
			}
		}
		for k := range node.Annotations {
			if hasUnboundedKeyPrefix(k) {
				return true
			}
		}
		for _, taint := range node.Spec.Taints {
			if hasUnboundedKeyPrefix(taint.Key) {
				return true
			}
		}
	}
	return false
}

// validateNFSControllerDefaultOnDelete checks the controller's default even
// when the StorageClass explicitly says delete: csi-driver-nfs v4.11.0 leaves
// delete out of the volume ID and falls back to this default on deletion.
func validateNFSControllerDefaultOnDelete(pod *corev1.Pod) string {
	var nfs *corev1.Container
	for idx := range pod.Spec.Containers {
		container := &pod.Spec.Containers[idx]
		if isNFSDriverContainer(container) {
			if nfs != nil {
				return "multiple possible NFS driver containers; default onDelete policy is unverified"
			}
			nfs = container
		}
	}
	if nfs == nil {
		return "NFS driver container not found; default onDelete policy is unverified"
	}

	var tokens []string
	if len(nfs.Command) > 0 {
		// A shell or other wrapper can change the flags in ways not observable
		// from the Pod spec. Only inspect a directly invoked driver.
		if path.Base(nfs.Command[0]) != "nfsplugin" {
			return "NFS driver command is not a direct nfsplugin invocation; default onDelete policy is unverified"
		}
		tokens = append(tokens, nfs.Command[1:]...)
	}
	tokens = append(tokens, nfs.Args...)
	return validateNFSDriverFlags(tokens)
}

func isNFSDriverContainer(container *corev1.Container) bool {
	if container.Name == "nfs" || (len(container.Command) > 0 && path.Base(container.Command[0]) == "nfsplugin") {
		return true
	}
	image, _, _ := strings.Cut(container.Image, "@")
	name, _, _ := strings.Cut(path.Base(image), ":")
	return name == "nfsplugin" || name == "csi-driver-nfs"
}

// validateNFSDriverFlags follows Go's flag boundaries for csi-driver-nfs
// v4.11.0 and its klog flags. Unknown flags are unverified: whether they take
// a separate value affects which later arguments are interpreted as flags.
func validateNFSDriverFlags(tokens []string) string {
	const flagName = "default-ondelete-policy"
	seen := false
	for idx := 0; idx < len(tokens); idx++ {
		token := tokens[idx]
		if token == "--" {
			break
		}
		// A dynamic flag name or positional argument can expand into a policy
		// flag. References in the value of a known non-policy flag are safe:
		// Kubernetes expands each command or argument as one argv element.
		if strings.Contains(strings.SplitN(token, "=", 2)[0], "$(") {
			return "dynamic NFS driver argument; default onDelete policy is unverified"
		}
		if len(token) < 2 || token[0] != '-' {
			break // Go stops at the first positional argument, including "-".
		}
		name := token[1:]
		if name[0] == '-' {
			name = name[1:]
		}
		if name == "" || name[0] == '-' || name[0] == '=' {
			return "invalid NFS driver flag; default onDelete policy is unverified"
		}
		name, value, hasValue := strings.Cut(name, "=")
		var boolFlag bool
		switch name {
		case "remove-archived-volume-path", "use-tar-command-in-snapshot",
			"logtostderr", "alsologtostderr", "add_dir_header", "skip_headers", "one_output", "skip_log_headers":
			boolFlag = true
		case flagName, "endpoint", "nodeid", "drivername", "mount-permissions", "working-mount-dir",
			"vol-stats-cache-expire-in-minutes", "v", "vmodule", "stderrthreshold", "log_dir", "log_file",
			"log_file_max_size", "log_backtrace_at":
		default:
			return fmt.Sprintf("unrecognized NFS driver flag %q; default onDelete policy is unverified", name)
		}
		if boolFlag {
			if hasValue && !strings.Contains(value, "$(") {
				if _, err := strconv.ParseBool(value); err != nil {
					return fmt.Sprintf("invalid boolean NFS driver flag %q; default onDelete policy is unverified", name)
				}
			}
			continue
		}
		if !hasValue {
			if idx+1 >= len(tokens) {
				return fmt.Sprintf("NFS driver flag %q has no value; default onDelete policy is unverified", name)
			}
			idx++
			value = tokens[idx] // A value may itself start with '-' or equal "--".
		}
		if name != flagName {
			continue
		}
		if seen {
			return "repeated default-ondelete-policy flags; effective policy is unverified"
		}
		seen = true
		if value != "" && !strings.EqualFold(value, "delete") {
			return fmt.Sprintf("default-ondelete-policy must be delete or empty, got %q", value)
		}
	}
	return ""
}

func validateFlexNFSStorageClass(sc *storagev1.StorageClass) string {
	if sc.ReclaimPolicy == nil || *sc.ReclaimPolicy != corev1.PersistentVolumeReclaimDelete {
		return "reclaimPolicy must be Delete"
	}
	paramsByLower := make(map[string]string, len(sc.Parameters))
	for rawK, rawV := range sc.Parameters {
		if strings.TrimSpace(rawK) == "" || rawK != strings.TrimSpace(rawK) {
			return fmt.Sprintf("unsupported StorageClass parameter %q", rawK)
		}
		kLow := strings.ToLower(rawK)
		if _, dup := paramsByLower[kLow]; dup {
			return fmt.Sprintf("duplicate case-insensitive parameter %q", kLow)
		}
		if kLow == "csi.storage.k8s.io/fstype" {
			if rawV != strings.TrimSpace(rawV) {
				return "invalid csi.storage.k8s.io/fstype whitespace"
			}
			switch strings.ToLower(rawV) {
			case "", "nfs", "nfs4":
				paramsByLower[kLow] = rawV
				continue
			default:
				return fmt.Sprintf("invalid csi.storage.k8s.io/fstype %q", rawV)
			}
		}
		switch kLow {
		case "server", "share", "subdir", "ondelete", "mountpermissions":
		default:
			return fmt.Sprintf("unsupported StorageClass parameter %q", rawK)
		}
		if (kLow == "server" || kLow == "ondelete") && rawV != "" && rawV != strings.TrimSpace(rawV) {
			return fmt.Sprintf("parameter %q must not contain leading or trailing whitespace", rawK)
		}
		if kLow == "mountpermissions" && rawV != "" {
			val, err := strconv.ParseUint(rawV, 8, 32)
			if !octalDigitsRe.MatchString(rawV) || err != nil || val > 0o7777 {
				return fmt.Sprintf("parameters.mountPermissions %q must be an octal mode <= 07777", rawV)
			}
		}
		paramsByLower[kLow] = rawV
	}

	onDelete := strings.TrimSpace(paramsByLower["ondelete"])
	if onDelete != "" && !strings.EqualFold(onDelete, "delete") {
		return "parameters.onDelete must be delete (or omitted to inherit delete)"
	}

	server := strings.TrimSpace(paramsByLower["server"])
	addr, err := netip.ParseAddr(server)
	if err != nil || !addr.Is4() {
		return "parameters.server must be a literal IPv4 address"
	}

	share := paramsByLower["share"]
	if share == "" || share != strings.TrimSpace(share) || !strings.HasPrefix(share, "/") ||
		strings.Contains(share, "#") || slices.Contains(strings.Split(share, "/"), "..") {
		return "parameters.share must be an absolute path without '#' or '..'"
	}

	if subDir := paramsByLower["subdir"]; subDir != "" {
		if strings.TrimSpace(subDir) == "" || subDir != strings.TrimSpace(subDir) ||
			strings.Contains(subDir, "#") || slices.Contains(strings.Split(subDir, "/"), "..") ||
			strings.Contains(nfsPlaceholderRe.ReplaceAllString(subDir, ""), "${") {
			return "parameters.subDir template is malformed"
		}
		tokens := nfsPlaceholderRe.FindAllString(subDir, -1)
		for _, tok := range tokens {
			switch tok {
			case "${pv.metadata.name}", "${pvc.metadata.namespace}", "${pvc.metadata.name}":
			default:
				return fmt.Sprintf("unsupported parameters.subDir placeholder %q", tok)
			}
		}
		hasPVName := slices.Contains(tokens, "${pv.metadata.name}")
		hasNSAndClaim := slices.Contains(tokens, "${pvc.metadata.namespace}") && slices.Contains(tokens, "${pvc.metadata.name}")
		if !hasPVName && !hasNSAndClaim {
			return "parameters.subDir must uniquely isolate each volume using ${pv.metadata.name} or ${pvc.metadata.namespace}/${pvc.metadata.name}"
		}
	}

	var optTokens []string
	for _, rawOpt := range sc.MountOptions {
		for _, tok := range strings.Split(rawOpt, ",") {
			if trimmed := strings.TrimSpace(strings.ToLower(tok)); trimmed != "" {
				optTokens = append(optTokens, trimmed)
			}
		}
	}
	if len(optTokens) == 0 {
		return "mountOptions must include nfsvers=4.1 and hard"
	}
	hasNFSv41 := false
	hasHard := false
	for _, opt := range optTokens {
		switch {
		case opt == "noresvport":
			return "mountOptions must not enable noresvport"
		case opt == "ro":
			return "mountOptions must not set ro"
		case opt == "soft" || opt == "softerr":
			return "mountOptions must not use soft mounts"
		case opt == "hard":
			hasHard = true
		case strings.HasPrefix(opt, "nfsvers=") || strings.HasPrefix(opt, "vers="):
			ver := strings.SplitN(opt, "=", 2)[1]
			if ver == "4.1" || ver == "4.2" {
				hasNFSv41 = true
			} else {
				return fmt.Sprintf("mountOptions requires NFSv4.1+, got %q", opt)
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
	if !strings.EqualFold(strings.TrimSpace(data["bpf-lb-sock"]), "false") {
		return "bpf-lb-sock must be false"
	}
	for _, encKey := range []string{"enable-wireguard", "enable-ipsec", "encrypt-node"} {
		if raw, exists := data[encKey]; exists {
			trimmed := strings.TrimSpace(raw)
			if trimmed != "" && !strings.EqualFold(trimmed, "false") {
				return fmt.Sprintf("Cilium encryption setting %s must be disabled when using Unbounded-Net tunnels", encKey)
			}
		}
	}
	rawMTU := strings.TrimSpace(data["mtu"])
	if rawMTU == "" {
		return "mtu must be explicitly set between 1280 and 1420"
	}
	mtu, err := strconv.Atoi(rawMTU)
	if err != nil || mtu < 1280 || mtu > 1420 {
		return "mtu must be between 1280 and 1420"
	}
	rawDevices := strings.TrimSpace(data["devices"])
	if rawDevices == "" {
		return "devices must explicitly list physical NIC patterns"
	}
	if strings.ContainsAny(rawDevices, "{}") {
		return "devices must not contain braces"
	}
	tokens := strings.FieldsFunc(rawDevices, func(r rune) bool {
		return r == ',' || r == ' ' || r == '\t' || r == '\n' || r == '\r'
	})
	if len(tokens) == 0 {
		return "devices must explicitly list physical NIC patterns"
	}
	for _, tok := range tokens {
		trimmed := strings.ToLower(strings.TrimSpace(tok))
		if trimmed == "" || trimmed == "*" || trimmed == "+" || trimmed == ".*" {
			return fmt.Sprintf("devices pattern %q is not permitted", tok)
		}
		if strings.ContainsAny(trimmed, "?[]()|^$\\{}") {
			return fmt.Sprintf("devices pattern %q contains unsupported metacharacters", tok)
		}
		globPat := strings.ReplaceAll(trimmed, "+", "*")
		if matchedLo, matchErr := path.Match(globPat, "lo"); matchErr != nil || matchedLo {
			return fmt.Sprintf("devices pattern %q is not permitted", tok)
		}
		for _, forbidden := range forbiddenCiliumDevicePrefixes {
			if globCanMatchPrefix(globPat, forbidden) {
				return fmt.Sprintf("devices pattern %q must not match tunnel interface prefix %q", tok, forbidden)
			}
		}
	}
	return ""
}

// globCanMatchPrefix reports whether globPat (using '*' wildcards) can match
// at least one interface name starting with prefix.
func globCanMatchPrefix(globPat, prefix string) bool {
	pLen := len(prefix)
	type state struct{ i, j int }
	visited := make(map[state]bool)
	queue := []state{{0, 0}}
	for len(queue) > 0 {
		cur := queue[len(queue)-1]
		queue = queue[:len(queue)-1]
		if visited[cur] {
			continue
		}
		visited[cur] = true
		if cur.i == len(globPat) {
			continue
		}
		ch := globPat[cur.i]
		if ch == '*' {
			queue = append(queue, state{cur.i + 1, cur.j})
			if cur.j < pLen {
				queue = append(queue, state{cur.i, cur.j + 1})
			}
		} else if cur.j < pLen {
			if ch == prefix[cur.j] {
				queue = append(queue, state{cur.i + 1, cur.j + 1})
			}
		} else {
			queue = append(queue, state{cur.i + 1, pLen})
		}
	}
	return visited[state{len(globPat), pLen}]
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
		val, exists := labels[k]
		if !exists || val != v {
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
