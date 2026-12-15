// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxplatform_test

import (
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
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

	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxplatform"
)

func snapshotFromPlatformJSON(t *testing.T, raw string) (sandboxplatform.Snapshot, error) {
	t.Helper()
	var parsed struct {
		RuntimeClasses map[string]struct {
			UID     string `json:"UID"`
			Handler string `json:"Handler"`
		} `json:"runtimeClasses"`
		StorageClasses map[string]struct {
			UID         string `json:"UID"`
			Provisioner string `json:"Provisioner"`
		} `json:"storageClasses"`
	}
	if err := json.Unmarshal([]byte(raw), &parsed); err != nil {
		t.Fatalf("unmarshal platform.json pins: %v", err)
	}

	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := nodev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := storagev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}

	objects := []client.Object{
		&corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{
				Namespace: "platform-system", Name: "sandbox-platform",
				UID: "example-configuration-uid", ResourceVersion: "1",
			},
			Data: map[string]string{sandboxplatform.ConfigurationKey: raw},
		},
	}
	for name, pin := range parsed.RuntimeClasses {
		objects = append(objects, &nodev1.RuntimeClass{
			ObjectMeta: metav1.ObjectMeta{Name: name, UID: types.UID(pin.UID), ResourceVersion: "1"},
			Handler:    pin.Handler,
		})
	}
	for name, pin := range parsed.StorageClasses {
		objects = append(objects, &storagev1.StorageClass{
			ObjectMeta:  metav1.ObjectMeta{Name: name, UID: types.UID(pin.UID), ResourceVersion: "1"},
			Provisioner: pin.Provisioner,
		})
	}

	source := &sandboxplatform.KubernetesSource{
		APIReader: fake.NewClientBuilder().WithScheme(scheme).WithObjects(objects...).Build(),
		Namespace: "platform-system",
		Name:      "sandbox-platform",
		Now:       func() time.Time { return time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC) },
	}
	return source.Snapshot(context.Background())
}

func TestFlexPlatformV2ExampleAcceptedByReader(t *testing.T) {
	raw, err := os.ReadFile("../../../../examples/native-sandbox/aks-flex/platform-v2.json.example")
	if err != nil {
		t.Fatal(err)
	}
	snapshot, err := snapshotFromPlatformJSON(t, string(raw))
	if err != nil {
		t.Fatalf("checked-in platform-v2.json.example rejected by Operator reader: %v", err)
	}
	if len(snapshot.Pools) == 0 {
		t.Fatal("expected named Flex pools in platform-v2.json.example")
	}
	for name, pool := range snapshot.Pools {
		if pool.Registration.Available {
			t.Fatalf("example pool %q must remain Available=false", name)
		}
	}
}

func TestFlexCiliumRegistrationDraftReaderContract(t *testing.T) {
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Fatal(err)
	}
	helper, err := filepath.Abs("../../../../scripts/flex-cilium.py")
	if err != nil {
		t.Fatal(err)
	}
	testsDir, err := filepath.Abs("../../../../scripts/tests")
	if err != nil {
		t.Fatal(err)
	}

	dir := t.TempDir()
	reportPath := filepath.Join(dir, "report.json")
	topoPath := filepath.Join(dir, "topology.json")
	pinsPath := filepath.Join(dir, "pins.json")
	draftPath := filepath.Join(dir, "platform-v2.json")

	// Emit a verified offline Stage 2 report, topology, and pin set using the
	// helper's own offline verify-governance evaluator, then exercise the real
	// CLI registration-draft path.
	genInputs := exec.Command(python, "-B", "-c", `
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
import test_flex_cilium as tf

report = tf.flex.evaluate_verify_governance(
    tf.valid_target(),
    runtime_class="flex-site-a",
    runtime_handler="runc",
    storage_class="flex-nfs-site-a",
    probe_image=tf.EXAMPLE_PROBE_IMAGE,
    kata_pool_present=False,
    evidence=tf.passing_governance_evidence(kata_pool_present=False),
)
assert report["status"] == "passed", report
pathlib.Path(sys.argv[2]).write_text(json.dumps(report), encoding="utf-8")
pathlib.Path(sys.argv[3]).write_text(json.dumps(tf.sample_topology_input()), encoding="utf-8")
pathlib.Path(sys.argv[4]).write_text(json.dumps(tf.sample_pins()), encoding="utf-8")
`, testsDir, reportPath, topoPath, pinsPath)
	if out, err := genInputs.CombinedOutput(); err != nil {
		t.Fatalf("prepare flex-cilium fixtures: %v\n%s", err, out)
	}

	// 1. Valid registration-draft output must be accepted by the real Go reader
	//    while preserving Available=false.
	cmd := exec.Command(
		python, "-B", helper, "registration-draft",
		"--report", reportPath,
		"--topology-file", topoPath,
		"--pins-file", pinsPath,
		"--output", draftPath,
	)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("flex-cilium.py registration-draft failed on valid inputs: %v\n%s", err, out)
	}
	draftBytes, err := os.ReadFile(draftPath)
	if err != nil {
		t.Fatal(err)
	}
	snapshot, err := snapshotFromPlatformJSON(t, string(draftBytes))
	if err != nil {
		t.Fatalf("Operator reader rejected valid registration-draft output: %v", err)
	}
	pool, ok := snapshot.Pools["flex-site-a"]
	if !ok {
		t.Fatalf("expected flex-site-a pool in reader snapshot: %+v", snapshot.Pools)
	}
	if pool.Registration.Available {
		t.Fatal("generated registration-draft pool must remain Available=false")
	}

	// 2. Network-policy conflicts rejected by the Go reader (even with
	//    Available=false) must also be rejected by registration-draft before
	//    writing any output file.
	var baseTopo map[string]any
	topoRaw, err := os.ReadFile(topoPath)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(topoRaw, &baseTopo); err != nil {
		t.Fatal(err)
	}
	var baseDraft map[string]any
	if err := json.Unmarshal(draftBytes, &baseDraft); err != nil {
		t.Fatal(err)
	}

	cloneMap := func(src map[string]any) map[string]any {
		t.Helper()
		b, err := json.Marshal(src)
		if err != nil {
			t.Fatal(err)
		}
		var dst map[string]any
		if err := json.Unmarshal(b, &dst); err != nil {
			t.Fatal(err)
		}
		return dst
	}

	cases := []struct {
		name   string
		mutate func(topology map[string]any)
	}{
		{
			name: "gateway IP overlaps nodeCIDRs",
			mutate: func(topology map[string]any) {
				nodes := topology["nodeCIDRs"].([]any)
				topology["nodeCIDRs"] = append(nodes, "10.84.0.50/32")
			},
		},
		{
			name: "gateway IP overlaps managementCIDRs",
			mutate: func(topology map[string]any) {
				mgmt := topology["managementCIDRs"].([]any)
				topology["managementCIDRs"] = append(mgmt, "10.84.0.0/24")
			},
		},
		{
			name: "DNS IP overlaps nodeCIDRs",
			mutate: func(topology map[string]any) {
				nodes := topology["nodeCIDRs"].([]any)
				topology["nodeCIDRs"] = append(nodes, "10.84.0.10/32")
			},
		},
		{
			name: "non-DNS gateway declares TCP port 53",
			mutate: func(topology map[string]any) {
				gw := topology["gateway"].([]any)[0].(map[string]any)
				ports := gw["ports"].([]any)
				gw["ports"] = append(ports, map[string]any{"port": 53, "protocol": "TCP"})
			},
		},
		{
			name: "non-DNS gateway declares UDP port 53",
			mutate: func(topology map[string]any) {
				gw := topology["gateway"].([]any)[0].(map[string]any)
				ports := gw["ports"].([]any)
				gw["ports"] = append(ports, map[string]any{"port": 53, "protocol": "UDP"})
			},
		},
		{
			name: "internal CIDRs cover entire IPv4 space",
			mutate: func(topology map[string]any) {
				nodes := topology["nodeCIDRs"].([]any)
				topology["nodeCIDRs"] = append(nodes, "0.0.0.0/0")
			},
		},
		{
			name: "podSelector overrides namespace identity",
			mutate: func(topology map[string]any) {
				gw := topology["gateway"].([]any)[0].(map[string]any)
				peer := gw["peer"].(map[string]any)
				sel := peer["podSelector"].(map[string]any)
				sel["io.kubernetes.pod.namespace"] = "cetirun"
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			// Verify the real Go reader rejects the mutated draft even with Available=false.
			mutatedDraft := cloneMap(baseDraft)
			draftTopo := mutatedDraft["pools"].(map[string]any)["flex-site-a"].(map[string]any)["platform"].(map[string]any)["topology"].(map[string]any)
			tc.mutate(draftTopo)
			mutatedRaw, err := json.Marshal(mutatedDraft)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := snapshotFromPlatformJSON(t, string(mutatedRaw)); err == nil {
				t.Fatalf("expected Go Operator reader to reject %q, but Snapshot succeeded", tc.name)
			}

			// Verify scripts/flex-cilium.py registration-draft also rejects it before writing --output.
			mutatedTopo := cloneMap(baseTopo)
			inputTopo := mutatedTopo["pools"].(map[string]any)["flex-site-a"].(map[string]any)["topology"].(map[string]any)
			tc.mutate(inputTopo)
			badTopoPath := filepath.Join(dir, "bad-topo-"+t.Name()+".json")
			if err := os.MkdirAll(filepath.Dir(badTopoPath), 0o700); err != nil {
				t.Fatal(err)
			}
			badOutPath := filepath.Join(dir, "bad-draft-"+t.Name()+".json")
			if err := os.MkdirAll(filepath.Dir(badOutPath), 0o700); err != nil {
				t.Fatal(err)
			}
			badTopoRaw, err := json.Marshal(mutatedTopo)
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(badTopoPath, badTopoRaw, 0o600); err != nil {
				t.Fatal(err)
			}

			badCmd := exec.Command(
				python, "-B", helper, "registration-draft",
				"--report", reportPath,
				"--topology-file", badTopoPath,
				"--pins-file", pinsPath,
				"--output", badOutPath,
			)
			if out, err := badCmd.CombinedOutput(); err == nil {
				t.Fatalf("expected registration-draft to reject %q, but it succeeded:\n%s", tc.name, out)
			}
			if _, err := os.Stat(badOutPath); !os.IsNotExist(err) {
				t.Fatalf("registration-draft wrote conflicting draft file for %q", tc.name)
			}
		})
	}
}
