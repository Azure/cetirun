// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"strings"
	"testing"

	w "github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
	"helm.sh/helm/v3/pkg/chartutil"
	"helm.sh/helm/v3/pkg/engine"
	corev1 "k8s.io/api/core/v1"
	"sigs.k8s.io/yaml"
)

func TestHermesWebappRequiresCoordinatedRuntimeProfile(t *testing.T) {
	for _, replacements := range [][2]string{
		{"0.22.7", "0.21.5"},
		{"b200f5bc60e31588ba2cb60e288029c4a54ba5fa", strings.Repeat("0", 40)},
		{"webappPort: 9120", "webappPort: 9119"},
	} {
		chrt := testChart(t)
		for _, file := range chrt.Files {
			if file.Name == "agents/hermes/profile.yaml" {
				file.Data = []byte(strings.ReplaceAll(string(file.Data), replacements[0], replacements[1]))
			}
		}
		if _, err := PrepareChart(chrt, sampleInput("hermes", "openai", false)); err == nil {
			t.Fatal("incompatible Hermes profile was accepted")
		}
	}
}

func TestHermesReconciledAPIPortMatchesResolvedBinding(t *testing.T) {
	fixture := gatewayHeldFixture("hermes")
	fixture.Input.Reconciled = true
	bundle, err := w.Build(fixture.Input)
	if err != nil {
		t.Fatal(err)
	}
	input := sampleInput("hermes", "openai", false)
	input["secrets"].(map[string]any)["existingSecret"] = "runtime-secret"
	input["agentRequest"].(map[string]any)["port"] = 8080
	prepared, err := PrepareSandboxChart(testChart(t), input, nil, bundle)
	if err != nil {
		t.Fatal(err)
	}
	template, err := prepared.SandboxTemplate()
	if err != nil {
		t.Fatal(err)
	}
	for index := range template.Spec.Containers[0].Env {
		entry := &template.Spec.Containers[0].Env[index]
		if entry.Name == "API_SERVER_PORT" {
			entry.Value = "8081"
		}
	}
	for index := range template.Spec.Containers[0].Ports {
		port := &template.Spec.Containers[0].Ports[index]
		if port.Name == "api" {
			port.ContainerPort = 8081
		}
	}
	if err := bundle.ValidateReconciledTemplate(template, prepared.Agent.Image, false, prepared.Agent.Port); err == nil {
		t.Fatal("matching Pod environment and listener ports replaced the resolved API binding")
	}
}

func TestHermesNFSJournalModeRenderedInChartConfigMap(t *testing.T) {
	for _, tc := range []struct {
		name            string
		provisioner     string
		userConfigMode  string
		wantConfigMode  string
		wantManagedMode string
		wantNFSEnv      bool
	}{
		{"nfs-csi", w.NFSStorageProvisioner, "", w.HermesNFSJournalMode, w.HermesNFSJournalMode, true},
		{"azure-disk", "disk.csi.azure.com", "", "", "", false},
		{"azure-disk-user-delete-does-not-enable-nfs-gate", "disk.csi.azure.com", "delete", "delete", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fixture := gatewayHeldFixture("hermes")
			fixture.Input.Reconciled = true
			fixture.Input.HomeStorageProvisioner = tc.provisioner
			bundle, err := w.Build(fixture.Input)
			if err != nil {
				t.Fatal(err)
			}
			input := sampleInput("hermes", "openai", false)
			input["secrets"].(map[string]any)["existingSecret"] = "runtime-secret"
			if tc.userConfigMode != "" {
				input["hermes"].(map[string]any)["config"] = map[string]any{
					"database": map[string]any{"journal_mode": tc.userConfigMode},
				}
			}
			prepared, err := PrepareSandboxChart(testChart(t), input, nil, bundle)
			if err != nil {
				t.Fatal(err)
			}
			template, err := prepared.SandboxTemplate()
			if err != nil {
				t.Fatal(err)
			}
			if err := bundle.ValidateReconciledTemplate(template, prepared.Agent.Image, false, prepared.Agent.Port); err != nil {
				t.Fatalf("ValidateReconciledTemplate failed: %v", err)
			}
			hasEnv := func(env []corev1.EnvVar) bool {
				for _, entry := range env {
					if entry.Name == "CETIRUN_HERMES_NFS_HOME" && entry.Value == "true" && entry.ValueFrom == nil {
						return true
					}
				}
				return false
			}
			if got := hasEnv(template.Spec.Containers[0].Env); got != tc.wantNFSEnv {
				t.Fatalf("gateway CETIRUN_HERMES_NFS_HOME present = %v, want %v", got, tc.wantNFSEnv)
			}
			var initHasEnv bool
			for _, initContainer := range template.Spec.InitContainers {
				if initContainer.Name == "init-home-data" {
					initHasEnv = hasEnv(initContainer.Env)
				}
			}
			if initHasEnv != tc.wantNFSEnv {
				t.Fatalf("init-home-data CETIRUN_HERMES_NFS_HOME present = %v, want %v", initHasEnv, tc.wantNFSEnv)
			}
			if tc.wantNFSEnv {
				// Stripping CETIRUN_HERMES_NFS_HOME from the gateway container must fail reconciled template validation.
				tampered := template.DeepCopy()
				filtered := tampered.Spec.Containers[0].Env[:0]
				for _, entry := range tampered.Spec.Containers[0].Env {
					if entry.Name != "CETIRUN_HERMES_NFS_HOME" {
						filtered = append(filtered, entry)
					}
				}
				tampered.Spec.Containers[0].Env = filtered
				if err := bundle.ValidateReconciledTemplate(tampered, prepared.Agent.Image, false, prepared.Agent.Port); err == nil {
					t.Fatal("NFS Hermes template missing CETIRUN_HERMES_NFS_HOME was accepted")
				}
			}
			rendered := renderSnapshot(t, testChart(t), prepared.Values)
			raw, ok := rendered.Native["hermes-config.yaml"]
			if !ok {
				t.Fatal("rendered ConfigMap missing hermes-config.yaml")
			}
			configMap, ok := raw.(map[string]any)
			if !ok {
				encoded, err := yaml.Marshal(raw)
				if err != nil {
					t.Fatal(err)
				}
				if err := yaml.Unmarshal(encoded, &configMap); err != nil {
					t.Fatal(err)
				}
			}
			database, _ := configMap["database"].(map[string]any)
			gotMode, _ := database["journal_mode"].(string)
			if gotMode != tc.wantConfigMode {
				t.Fatalf("hermes-config.yaml database.journal_mode = %q, want %q (config=%#v)", gotMode, tc.wantConfigMode, configMap)
			}
			// Verify hermes-managed.yaml pins database.journal_mode=delete only for Operator-verified NFS HOME.
			chrt := testChart(t)
			options := chartutil.ReleaseOptions{Name: "openclaw-example", Namespace: "cetirun-example", Revision: 1, IsInstall: true}
			renderValues, err := chartutil.ToRenderValues(chrt, prepared.Values, options, chartutil.DefaultCapabilities)
			if err != nil {
				t.Fatal(err)
			}
			files, err := engine.Render(chrt, renderValues)
			if err != nil {
				t.Fatal(err)
			}
			var managedYAML string
			for _, content := range files {
				for _, doc := range strings.Split(content, "\n---") {
					var obj map[string]any
					if err := yaml.Unmarshal([]byte(doc), &obj); err != nil || obj["kind"] != "ConfigMap" {
						continue
					}
					if data, ok := obj["data"].(map[string]any); ok {
						if val, ok := data["hermes-managed.yaml"].(string); ok {
							managedYAML = val
						}
					}
				}
			}
			if managedYAML == "" {
				t.Fatal("rendered ConfigMap missing hermes-managed.yaml")
			}
			var managedMap map[string]any
			if err := yaml.Unmarshal([]byte(managedYAML), &managedMap); err != nil {
				t.Fatal(err)
			}
			managedDB, _ := managedMap["database"].(map[string]any)
			gotManagedMode, _ := managedDB["journal_mode"].(string)
			if gotManagedMode != tc.wantManagedMode {
				t.Fatalf("hermes-managed.yaml database.journal_mode = %q, want %q (managed=%#v)", gotManagedMode, tc.wantManagedMode, managedMap)
			}
		})
	}
}
