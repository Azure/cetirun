// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"testing"

	"helm.sh/helm/v3/pkg/chart/loader"
	appsv1 "k8s.io/api/apps/v1"
	"sigs.k8s.io/yaml"
)

// The Helm revisions that an Operator Pod writes name that Pod, so that
// another Operator Pod can recover them after it ended.
func TestOperatorPodNamesItsHelmWriter(t *testing.T) {
	chart, err := loader.Load("../../chart")
	if err != nil {
		t.Fatal(err)
	}
	rendered, err := renderChartValues(t, chart, map[string]any{"cetiadmin": map[string]any{"enabled": false}})
	if err != nil {
		t.Fatal(err)
	}
	var deployment appsv1.Deployment
	if err := yaml.Unmarshal([]byte(rendered["cetirun-operator/templates/deployment.yaml"]), &deployment); err != nil {
		t.Fatal(err)
	}
	fields := map[string]string{}
	for _, container := range deployment.Spec.Template.Spec.Containers {
		for _, env := range container.Env {
			if env.ValueFrom != nil && env.ValueFrom.FieldRef != nil {
				fields[env.Name] = env.ValueFrom.FieldRef.FieldPath
			}
		}
	}
	if fields["OPERATOR_NAMESPACE"] != "metadata.namespace" || fields["OPERATOR_POD_NAME"] != "metadata.name" || fields["OPERATOR_POD_UID"] != "metadata.uid" {
		t.Fatalf("the Operator Pod does not know its identity: %v", fields)
	}
}
