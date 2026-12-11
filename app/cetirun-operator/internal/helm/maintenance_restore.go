// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"fmt"
	"strings"

	"helm.sh/helm/v3/pkg/action"
	"helm.sh/helm/v3/pkg/kube"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/cli-runtime/pkg/resource"
	"k8s.io/client-go/kubernetes/scheme"
	typedcore "k8s.io/client-go/kubernetes/typed/core/v1"
)

// Helm Update can POST after a NotFound without calling kube.Interface.Create.
// Inspect the unchanged release inventory before recording a pending revision.
// The caller's guard/admission still owns current UID and missing-object grants.
func (m *maintenanceMode) inspectRestoration(client kube.Interface, manifest string) error {
	resources, err := client.Build(strings.NewReader(manifest), false)
	if err != nil {
		return fmt.Errorf("build maintenance inspection inventory: %w", err)
	}
	if len(resources) != len(m.objects) {
		return configurationError(fmt.Errorf("maintenance inspection inventory changed"))
	}
	seen := map[string]bool{}
	var created []schema.GroupVersionResource
	for _, info := range resources {
		if err := m.ctx.Err(); err != nil {
			return err
		}
		obj, ok := info.Object.(*unstructured.Unstructured)
		if !ok || info.Client == nil || info.Mapping == nil || info.Mapping.Scope == nil {
			return configurationError(fmt.Errorf("maintenance requires exact inspectable manifest objects"))
		}
		key := maintenanceObjectKey(obj, m.namespace)
		expected := m.objects[key]
		if expected == nil || seen[key] || info.Name != expected.GetName() || info.Mapping.GroupVersionKind != expected.GroupVersionKind() {
			return configurationError(fmt.Errorf("maintenance inspection identity changed"))
		}
		seen[key] = true
		expected = expected.DeepCopy()
		if info.Mapping.Scope.Name() == meta.RESTScopeNameNamespace {
			if info.Namespace != m.namespace {
				return configurationError(fmt.Errorf("maintenance inspection crosses the release namespace"))
			}
			if expected.GetNamespace() == "" {
				expected.SetNamespace(m.namespace)
			}
		} else if info.Namespace != "" {
			return configurationError(fmt.Errorf("cluster-scoped maintenance object has a namespace"))
		}
		if !sameJSON(obj, expected) {
			return configurationError(fmt.Errorf("maintenance inspection differs from its validated manifest"))
		}
		current, err := resource.NewHelper(info.Client, info.Mapping).Get(info.Namespace, info.Name)
		if apierrors.IsNotFound(err) {
			if !maintenanceRestorable(info) {
				return configurationError(fmt.Errorf("maintenance cannot restore missing %s", obj.GetKind()))
			}
			if err := m.createAdmitted(info, expected); err != nil {
				return err
			}
			created = append(created, info.Mapping.Resource)
			continue
		}
		if err != nil {
			return fmt.Errorf("inspect maintenance %s: %w", obj.GetKind(), err)
		}
		metadata, err := meta.Accessor(current)
		if err != nil || metadata.GetUID() == "" || metadata.GetName() != info.Name || metadata.GetNamespace() != info.Namespace || metadata.GetDeletionTimestamp() != nil {
			return configurationError(fmt.Errorf("maintenance object identity is missing or terminating"))
		}
	}
	if m.preflight {
		return nil
	}
	return m.quotaRoom(created)
}

// quotaRoom checks that the quotas of the namespace have room for all the
// objects that the restoration creates. Each create passed its own dry run,
// which a quota with room for fewer of them lets through, and the update of
// Helm makes them only after it recorded the next revision. Only object counts
// limit these creates: the workloads that the restoration creates have no
// replicas. It compares the limits and the usage in the status of each quota,
// which admission checks and updates with each create. An Operator that may not
// read quotas, for example with an older ClusterRole, keeps the dry runs of the
// single creates.
func (m *maintenanceMode) quotaRoom(created []schema.GroupVersionResource) error {
	if len(created) == 0 {
		return nil
	}
	if m.quotas == nil {
		return fmt.Errorf("the restoration cannot read the quotas of its namespace")
	}
	quotas, err := m.quotas(m.ctx)
	if apierrors.IsForbidden(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("read the quotas of the namespace: %w", err)
	}
	needed := map[corev1.ResourceName]int64{}
	for _, resource := range created {
		name := resource.Resource
		if resource.Group != "" {
			name += "." + resource.Group
		} else {
			// A quota can also count some core objects by their plain name.
			needed[corev1.ResourceName(resource.Resource)]++
		}
		needed[corev1.ResourceName("count/"+name)]++
	}
	for _, quota := range quotas {
		for name, count := range needed {
			hard, limited := quota.Status.Hard[name]
			if !limited {
				continue
			}
			room := hard.DeepCopy()
			room.Sub(quota.Status.Used[name])
			if room.CmpInt64(count) < 0 {
				return fmt.Errorf("the quota %s has room for %s more %s, and the restoration creates %d", quota.Name, room.String(), name, count)
			}
		}
	}
	return nil
}

// resourceQuotas reads the quotas of a namespace with the configuration of an
// action.
func (c *Client) resourceQuotas(cfg *action.Configuration, namespace string) (typedcore.ResourceQuotaInterface, error) {
	if c.quotas != nil {
		return c.quotas(cfg, namespace)
	}
	if cfg == nil || cfg.RESTClientGetter == nil {
		return nil, fmt.Errorf("the Helm configuration cannot read quotas")
	}
	client, err := cfg.KubernetesClientSet()
	if err != nil {
		return nil, err
	}
	return client.CoreV1().ResourceQuotas(namespace), nil
}

// createAdmitted sends the create of a missing object, which the update of
// Helm makes only after it recorded the next revision, as a dry run first,
// with the ownership that Helm gives the object, and compares the object that
// Kubernetes admits with the planned one, as the readback of the restoration
// will, and checks it as the readback does before it binds the object, for
// example that admission gave it no other owner. A refusal, for example of a
// quota without room, a change of admission, for example of the pull policy of
// an image or of the owners, and admission that cannot run a dry run then come
// before the attempt writes anything, so the handoff can try it again. The
// preflight before Held skips it: the startup block admits the creates of a
// restoration only once the handoff records it.
func (m *maintenanceMode) createAdmitted(info *resource.Info, expected *unstructured.Unstructured) error {
	if m.preflight {
		return nil
	}
	object := expected.DeepCopy()
	labels, annotations := object.GetLabels(), object.GetAnnotations()
	if labels == nil {
		labels = map[string]string{}
	}
	if annotations == nil {
		annotations = map[string]string{}
	}
	labels["app.kubernetes.io/managed-by"] = "Helm"
	annotations["meta.helm.sh/release-name"], annotations["meta.helm.sh/release-namespace"] = m.name, m.namespace
	object.SetLabels(labels)
	object.SetAnnotations(annotations)
	answer, err := resource.NewHelper(info.Client, info.Mapping).DryRun(true).Create(info.Namespace, true, object)
	if err != nil {
		if apierrors.IsBadRequest(err) && strings.Contains(err.Error(), "does not support dry run") {
			return fmt.Errorf("admission cannot run a dry run of the create of the missing %s %s, so it stays unvalidated: %w", object.GetKind(), object.GetName(), err)
		}
		return fmt.Errorf("Kubernetes refuses the create of the missing %s %s: %w", object.GetKind(), object.GetName(), err)
	}
	admitted, ok := answer.(*unstructured.Unstructured)
	if !ok {
		content, err := runtime.DefaultUnstructuredConverter.ToUnstructured(answer)
		if err != nil {
			return err
		}
		admitted = &unstructured.Unstructured{Object: content}
	}
	planned, err := normalizedReleaseObject(object)
	if err != nil {
		return err
	}
	if !ReleaseObjectMatches(planned, admitted) {
		return fmt.Errorf("the cluster changes the create of the missing %s %s, so the readback of the restoration could not finish", object.GetKind(), object.GetName())
	}
	if m.bindable == nil || !m.bindable(admitted) {
		return fmt.Errorf("the cluster admits the missing %s %s as an object that the readback of the restoration cannot bind, for example with another owner", object.GetKind(), object.GetName())
	}
	return nil
}

// normalizedReleaseObject returns an object of a release in its typed form,
// which normalizes quantities and omitted zero values as the API does, if its
// kind is known.
func normalizedReleaseObject(object *unstructured.Unstructured) (*unstructured.Unstructured, error) {
	typed, err := scheme.Scheme.New(object.GroupVersionKind())
	if err != nil {
		return object.DeepCopy(), nil
	}
	if err := runtime.DefaultUnstructuredConverter.FromUnstructured(object.Object, typed); err != nil {
		return nil, fmt.Errorf("the planned %s %s cannot be decoded", object.GetKind(), object.GetName())
	}
	content, err := runtime.DefaultUnstructuredConverter.ToUnstructured(typed)
	if err != nil {
		return nil, err
	}
	return &unstructured.Unstructured{Object: content}, nil
}

// ReleaseObjectMatches compares the declarative fields of a normalized object
// of a release with a live or admitted object, allowing API defaults: the
// readback of a restoration and the checks of its writes before it use it.
// Server status and unrelated metadata remain owned by their existing writers.
func ReleaseObjectMatches(want, actual *unstructured.Unstructured) bool {
	for key, value := range want.Object {
		if key == "metadata" || key == "status" || key == "apiVersion" || key == "kind" {
			continue
		}
		if !equality.Semantic.DeepDerivative(value, actual.Object[key]) {
			return false
		}
	}
	for key, value := range want.GetLabels() {
		if actual.GetLabels()[key] != value {
			return false
		}
	}
	for key, value := range want.GetAnnotations() {
		if actual.GetAnnotations()[key] != value {
			return false
		}
	}
	return true
}

func maintenanceRestorable(info *resource.Info) bool {
	obj := info.Object.(*unstructured.Unstructured)
	if info.Mapping.Scope.Name() != meta.RESTScopeNameNamespace || obj.GetUID() != "" || obj.GetResourceVersion() != "" || obj.GetAnnotations()["helm.sh/hook"] != "" {
		return false
	}
	switch obj.GetAPIVersion() + "/" + obj.GetKind() {
	case "v1/ConfigMap":
		return obj.Object["immutable"] == nil || obj.Object["immutable"] == false
	case "apps/v1/StatefulSet", "apps/v1/Deployment":
		replicas, found, err := unstructured.NestedInt64(obj.Object, "spec", "replicas")
		return err == nil && found && replicas == 0
	default:
		return false
	}
}
