// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"encoding/json"
	"errors"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	sandboxadmission "github.com/Azure/CetiRun/app/cetirun-operator/internal/admission"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	w "github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	nodev1 "k8s.io/api/node/v1"
	storagev1 "k8s.io/api/storage/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"
)

func containerRuntimeClassForTest() *nodev1.RuntimeClass {
	return &nodev1.RuntimeClass{
		ObjectMeta: metav1.ObjectMeta{Name: "example-container"},
		Handler:    "runc",
	}
}

func updateContainerPlatformForTest(t *testing.T, r *AgentReconciler, kube client.Client, change func(*SandboxPlatformConfiguration)) {
	t.Helper()
	ctx := context.Background()
	object := &corev1.ConfigMap{}
	if err := kube.Get(ctx, client.ObjectKey{Namespace: r.OperatorNamespace, Name: "sandbox-platform"}, object); err != nil {
		t.Fatal(err)
	}
	var document SandboxPlatformConfiguration
	if err := json.Unmarshal([]byte(object.Data[SandboxPlatformConfigurationKey]), &document); err != nil {
		t.Fatal(err)
	}
	change(&document)
	raw, err := json.Marshal(document)
	if err != nil {
		t.Fatal(err)
	}
	object.Data[SandboxPlatformConfigurationKey] = string(raw)
	if err := kube.Update(ctx, object); err != nil {
		t.Fatal(err)
	}
}

func withContainerRuntime(t *testing.T) func(*AgentReconciler, client.Client) {
	t.Helper()
	return func(r *AgentReconciler, kube client.Client) {
		ctx := context.Background()
		var boxes api.SandboxList
		if err := kube.List(ctx, &boxes); err != nil || len(boxes.Items) != 1 {
			t.Fatal("container fixture requires one Sandbox:", err)
		}
		box := &boxes.Items[0]
		box.Spec.Type = api.SandboxContainer
		if err := kube.Update(ctx, box); err != nil {
			t.Fatal(err)
		}
		runtimeClass := containerRuntimeClassForTest()
		if err := kube.Create(ctx, runtimeClass); err != nil {
			t.Fatal(err)
		}
		updateContainerPlatformForTest(t, r, kube, func(document *SandboxPlatformConfiguration) {
			registration := document.Registrations[api.SandboxKata]
			registration.Capabilities.RuntimeClassName = runtimeClass.Name
			registration.Capabilities.PerContainerResourceLimits = true
			registration.Capabilities.RequirePerContainerResourceLimits = true
			document.Registrations = map[api.SandboxType]sandbox.Registration{api.SandboxContainer: registration}
			document.Platforms[api.SandboxContainer] = document.Platforms[api.SandboxKata]
			delete(document.Platforms, api.SandboxKata)
			document.RuntimeClasses = map[string]SandboxRuntimePrerequisite{
				runtimeClass.Name: {UID: runtimeClass.UID, Handler: runtimeClass.Handler},
			}
		})
	}
}

func assertContainerWorkload(t *testing.T, f *nativeSandboxFixture, mode corev1.PersistentVolumeAccessMode) {
	t.Helper()
	expected := reconciledExpectationForTest(t, f)
	box := &api.Sandbox{}
	if err := f.kube.Get(context.Background(), client.ObjectKey{Name: f.current(t).Spec.SandboxRef}, box); err != nil {
		t.Fatal(err)
	}
	if box.Spec.Type != api.SandboxContainer || sandboxMetricRuntime(f.current(t), box) != "container" {
		t.Fatal("container execution or metrics mislabeled the selected backend")
	}
	if _, _, err := f.r.readSandboxPreparationReceipt(context.Background(), f.current(t)); client.IgnoreNotFound(err) != nil {
		t.Fatal(err)
	} else if err == nil {
		t.Fatal("container execution created a held/single-start receipt")
	}
	for _, workload := range expected.Workloads {
		spec := workload.Template.Spec
		if len(workload.Overhead) != 0 || len(spec.Overhead) != 0 || ptr.Deref(spec.AutomountServiceAccountToken, true) {
			t.Fatal("container workload inherited VM overhead or ambient Kubernetes credentials")
		}
		if workload.Kind != "StatefulSet" {
			continue
		}
		if ptr.Deref(spec.RuntimeClassName, "") != "example-container" {
			t.Fatal("Agent Pod did not select the explicitly registered ordinary runtime")
		}
		accounting := w.AccountResources(spec, nil)
		if spec.Resources == nil || !equality.Semantic.DeepEqual(*spec.Resources, accounting.Pod) {
			t.Fatal("container Pod resources do not match ordinary effective Kubernetes accounting")
		}
		agentResources := corev1.ResourceRequirements{Requests: box.Spec.Resources.Agent.Requests, Limits: box.Spec.Resources.Agent.Limits}
		helperResources := corev1.ResourceRequirements{Requests: box.Spec.Resources.Helpers.Requests, Limits: box.Spec.Resources.Helpers.Limits}
		if !equality.Semantic.DeepEqual(spec.Containers[0].Resources, agentResources) {
			t.Fatal("container Agent lost its requests and per-container limits")
		}
		for _, container := range append(spec.Containers[1:], spec.InitContainers...) {
			if !equality.Semantic.DeepEqual(container.Resources, helperResources) {
				t.Fatalf("helper %s lost its independent resource limits", container.Name)
			}
		}
		for _, volume := range spec.Volumes {
			if volume.EmptyDir != nil && volume.EmptyDir.Medium == "" &&
				(volume.EmptyDir.SizeLimit == nil || volume.EmptyDir.SizeLimit.Cmp(box.Spec.Storage.Scratch.SizeLimit) != 0) {
				t.Fatalf("scratch volume %s is not bounded by the Sandbox", volume.Name)
			}
		}
	}
	assertNativeHomeAccessMode(t, f, mode)
	_ = reconciledNetworkPolicyForTest(t, f)
}

func TestContainerSandboxCommonRenderingAndAdmission(t *testing.T) {
	for _, kind := range []string{"openclaw", "hermes"} {
		for _, mode := range []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce, corev1.ReadWriteOncePod} {
			t.Run(kind+"/"+string(mode), func(t *testing.T) {
				f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, kind, true, true,
					withContainerRuntime(t), withNativeHomeAccessMode(t, mode), withReconciledCoordination(t))
				assertContainerWorkload(t, f, mode)
				handler, err := sandboxadmission.NewPodHandler(f.kube, sandboxadmission.PodConfig{
					StateNamespace:            f.r.OperatorNamespace,
					CoordinationConfigMapName: f.r.SandboxNativeCoordination.Identity.Name,
					CoordinationConfigMapUID:  string(f.r.SandboxNativeCoordination.Identity.UID),
				})
				if err != nil {
					t.Fatal(err)
				}
				for _, workload := range reconciledExpectationForTest(t, f).Workloads {
					pod := reconciledPodForTest(t, f, workload)
					if response := handler.Validate(context.Background(), reconciledPodRequest(t, pod)); !response.Allowed {
						t.Fatal("current container Pod was denied:", response.Result)
					}
					for name, mutate := range map[string]func(*corev1.Pod){
						"default runtime":   func(p *corev1.Pod) { p.Spec.RuntimeClassName = nil },
						"Kata substitution": func(p *corev1.Pod) { p.Spec.RuntimeClassName = ptr.To("example-kata") },
						"resources":         func(p *corev1.Pod) { p.Spec.Containers[0].Resources.Limits = nil },
						"privileged":        func(p *corev1.Pod) { p.Spec.Containers[0].SecurityContext.Privileged = ptr.To(true) },
					} {
						if name == "default runtime" && workload.Kind != "StatefulSet" {
							continue
						}
						t.Run(workload.Kind+"/"+name, func(t *testing.T) {
							changed := pod.DeepCopy()
							mutate(changed)
							if response := handler.Validate(context.Background(), reconciledPodRequest(t, changed)); response.Allowed {
								t.Fatal("container Pod bypassed common final admission")
							}
						})
					}
				}
			})
		}
	}
}

func TestContainerSandboxUnavailableNeverStarts(t *testing.T) {
	for _, fault := range []string{"registration", "unavailable", "class pin", "handler pin", "UID pin", "container limits", "qualified profile", "missing class"} {
		t.Run(fault, func(t *testing.T) {
			f, _ := newUnreconciledSandboxRuntimeFixture(t, true, nil, true, "openclaw", true, false,
				withContainerRuntime(t), func(r *AgentReconciler, kube client.Client) {
					updateContainerPlatformForTest(t, r, kube, func(document *SandboxPlatformConfiguration) {
						registration := document.Registrations[api.SandboxContainer]
						pin := document.RuntimeClasses["example-container"]
						switch fault {
						case "registration":
							delete(document.Registrations, api.SandboxContainer)
							delete(document.Platforms, api.SandboxContainer)
							return
						case "unavailable":
							registration.Available = false
						case "class pin":
							delete(document.RuntimeClasses, "example-container")
						case "handler pin":
							pin.Handler = "unverified-handler"
							document.RuntimeClasses["example-container"] = pin
						case "UID pin":
							pin.UID = "unverified-runtime"
							document.RuntimeClasses["example-container"] = pin
						case "container limits":
							registration.Capabilities.PerContainerResourceLimits = false
						case "qualified profile":
							registration.Capabilities.Profile = ""
						case "missing class":
							if err := kube.Delete(context.Background(), containerRuntimeClassForTest()); err != nil {
								t.Fatal(err)
							}
						}
						document.Registrations[api.SandboxContainer] = registration
					})
				})
			_, _ = f.reconcile()
			if f.installer.stages != 0 || f.current(t).Status.Phase == api.PhaseReady {
				t.Fatal("an unverified container registration started a workload")
			}
			var workloads appsv1.StatefulSetList
			if err := f.kube.List(context.Background(), &workloads); err != nil || len(workloads.Items) != 0 {
				t.Fatal("unavailable runtime produced a StatefulSet:", err)
			}
		})
	}
}

func TestContainerSandboxRuntimeDriftRevokesAdmissionAndExecution(t *testing.T) {
	f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, "openclaw", true, false, withContainerRuntime(t))
	expected := reconciledExpectationForTest(t, f)
	pod := reconciledPodForTest(t, f, expected.Workloads[0])
	handler, err := sandboxadmission.NewPodHandler(f.kube, sandboxadmission.PodConfig{StateNamespace: f.r.OperatorNamespace})
	if err != nil {
		t.Fatal(err)
	}
	if response := handler.Validate(context.Background(), reconciledPodRequest(t, pod)); !response.Allowed {
		t.Fatal(response.Result)
	}
	runtimeClass := containerRuntimeClassForTest()
	if err := f.kube.Get(context.Background(), client.ObjectKeyFromObject(runtimeClass), runtimeClass); err != nil {
		t.Fatal(err)
	}
	runtimeClass.Handler = "unapproved-handler"
	if err := f.kube.Update(context.Background(), runtimeClass); err != nil {
		t.Fatal(err)
	}
	if response := handler.Validate(context.Background(), reconciledPodRequest(t, pod)); response.Allowed {
		t.Fatal("handler drift retained Pod admission")
	}
	_, _ = f.reconcile()
	if ptr.Deref(f.workload(t).Spec.Replicas, -1) != 0 || !f.current(t).Status.AIGateway.Blocked {
		t.Fatal("handler drift did not stop common execution and Gateway access")
	}
}

func TestContainerSandboxRetainedRestart(t *testing.T) {
	testReconciledSandboxRetainedRestart(t, withContainerRuntime(t))
}

func TestContainerSandboxSuspendResume(t *testing.T) {
	testReconciledSandboxSuspension(t, withContainerRuntime(t))
}

func TestContainerSandboxHealthySourceMigration(t *testing.T) {
	testPlannedMigrationRetainsHOME(t, withContainerRuntime(t))
}

func TestContainerSandboxIngressMTLS(t *testing.T) {
	testReconciledSandboxIngressMTLS(t, api.SandboxContainer)
}

func TestContainerSandboxIngressMTLSRequiresApproval(t *testing.T) {
	for _, fault := range []string{"endpoint registration", "Agent binding", "server UID", "client version", "Gateway UID"} {
		t.Run(fault, func(t *testing.T) {
			f, _ := newUnreconciledSandboxRuntimeFixture(t, true, nil, true, "openclaw", true, false,
				withContainerRuntime(t), withIngressMTLS(t, "openclaw"), func(r *AgentReconciler, kube client.Client) {
					updateContainerPlatformForTest(t, r, kube, func(document *SandboxPlatformConfiguration) {
						platform := document.Platforms[api.SandboxContainer]
						switch fault {
						case "endpoint registration":
							platform.IngressMTLS = nil
						case "Agent binding":
							platform.IngressMTLS.Bindings = platform.IngressMTLS.Bindings[:0]
						case "server UID":
							platform.IngressMTLS.Bindings[0].ServerSecret.UID = "unapproved-server"
						case "client version":
							platform.IngressMTLS.Bindings[0].ClientSecret.ResourceVersion = "unapproved-version"
						case "Gateway UID":
							platform.IngressMTLS.Bindings[0].Gateway.UID = "unapproved-gateway"
						}
						document.Platforms[api.SandboxContainer] = platform
					})
				})
			for range 3 {
				_, _ = f.reconcile()
			}
			if f.installer.stages != 0 {
				t.Fatal("container mTLS bypassed missing or changed endpoint approvals")
			}
			f.assertNotReady(t)
			var workloads appsv1.StatefulSetList
			if err := f.kube.List(context.Background(), &workloads); err != nil || len(workloads.Items) != 0 {
				t.Fatal("unapproved mTLS created container compute:", err)
			}
		})
	}
}

func withStorageProvisionerForTest(t *testing.T, provisioner string) func(*AgentReconciler, client.Client) {
	t.Helper()
	return func(r *AgentReconciler, kube client.Client) {
		ctx := context.Background()
		var classes storagev1.StorageClassList
		if err := kube.List(ctx, &classes); err != nil || len(classes.Items) != 1 {
			t.Fatalf("expected one StorageClass in fixture: len=%d err=%v", len(classes.Items), err)
		}
		sc := &classes.Items[0]
		sc.Provisioner = provisioner
		if err := kube.Update(ctx, sc); err != nil {
			t.Fatal(err)
		}
		updateContainerPlatformForTest(t, r, kube, func(document *SandboxPlatformConfiguration) {
			pin := document.StorageClasses[sc.Name]
			pin.Provisioner = provisioner
			document.StorageClasses[sc.Name] = pin
		})
	}
}

func TestContainerHermesNFSJournalMode(t *testing.T) {
	for _, tc := range []struct {
		name        string
		provisioner string
		wantMode    string
	}{
		{"nfs-csi", w.NFSStorageProvisioner, w.HermesNFSJournalMode},
		{"azure-disk", "disk.csi.azure.com", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, "hermes", true, true,
				withContainerRuntime(t), withStorageProvisionerForTest(t, tc.provisioner), withReconciledCoordination(t))
			var configs corev1.ConfigMapList
			if err := f.kube.List(context.Background(), &configs, client.InNamespace(instanceNamespace(f.current(t).Name))); err != nil {
				t.Fatal(err)
			}
			var hermesRaw string
			for _, cm := range configs.Items {
				if data, ok := cm.Data["hermes-config.yaml"]; ok {
					hermesRaw = data
					break
				}
			}
			if hermesRaw == "" {
				t.Fatal("reconciled Hermes namespace missing hermes-config.yaml ConfigMap")
			}
			var parsed map[string]any
			if err := yaml.Unmarshal([]byte(hermesRaw), &parsed); err != nil {
				t.Fatal(err)
			}
			database, _ := parsed["database"].(map[string]any)
			gotMode, _ := database["journal_mode"].(string)
			if gotMode != tc.wantMode {
				t.Fatalf("rendered hermes-config.yaml database.journal_mode = %q, want %q", gotMode, tc.wantMode)
			}
		})
	}
}

func flexPoolRuntimeClassForTest(pool string) *nodev1.RuntimeClass {
	return &nodev1.RuntimeClass{
		ObjectMeta: metav1.ObjectMeta{Name: pool},
		Handler:    "runc",
		Scheduling: &nodev1.Scheduling{
			NodeSelector: map[string]string{"node-restriction.kubernetes.io/cetirun-pool": pool},
			Tolerations: []corev1.Toleration{{
				Key:      "cetirun.microsoft.com/flex",
				Operator: corev1.TolerationOpEqual,
				Value:    pool,
				Effect:   corev1.TaintEffectNoSchedule,
			}},
		},
	}
}

func flexNodeForTest(name, pool string) *corev1.Node {
	// Flex nodes have no VMSS labels and leave spec.providerID empty.
	return &corev1.Node{
		ObjectMeta: metav1.ObjectMeta{
			Name:   name,
			Labels: map[string]string{"node-restriction.kubernetes.io/cetirun-pool": pool},
		},
		Spec: corev1.NodeSpec{
			Taints: []corev1.Taint{{
				Key:    "cetirun.microsoft.com/flex",
				Value:  pool,
				Effect: corev1.TaintEffectNoSchedule,
			}},
		},
	}
}

func withFlexMultiPoolRuntime(t *testing.T, pool string) func(*AgentReconciler, client.Client) {
	t.Helper()
	return func(r *AgentReconciler, kube client.Client) {
		ctx := context.Background()
		var boxes api.SandboxList
		if err := kube.List(ctx, &boxes); err != nil || len(boxes.Items) != 1 {
			t.Fatal("Flex multi-pool fixture requires one Sandbox:", err)
		}
		var teams api.TeamList
		if err := kube.List(ctx, &teams); err != nil || len(teams.Items) != 1 {
			t.Fatal("Flex multi-pool fixture requires one Team:", err)
		}
		// Clear Team skills so empty-only Flex pool starts with SkillsModeEmpty.
		teams.Items[0].Spec.Skills = nil
		teams.Items[0].Spec.SkillStorage = nil
		if err := kube.Update(ctx, &teams.Items[0]); err != nil {
			t.Fatal(err)
		}

		rcA, rcB := flexPoolRuntimeClassForTest("flex-site-a"), flexPoolRuntimeClassForTest("flex-site-b")
		scA := &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-a"}, Provisioner: "nfs.csi.k8s.io"}
		scB := &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-site-b"}, Provisioner: "nfs.csi.k8s.io"}
		for _, obj := range []client.Object{
			rcA, rcB, scA, scB,
			flexNodeForTest("vm-flex-a", "flex-site-a"),
			flexNodeForTest("vm-flex-b", "flex-site-b"),
		} {
			if err := kube.Create(ctx, obj); err != nil {
				t.Fatal(err)
			}
		}

		box := &boxes.Items[0]
		box.Spec.Type = api.SandboxContainer
		box.Spec.Pool = pool
		box.Spec.Storage.Home.StorageClassName = "nfs-site-a"
		if pool == "flex-site-b" {
			box.Spec.Storage.Home.StorageClassName = "nfs-site-b"
		}
		if err := kube.Update(ctx, box); err != nil {
			t.Fatal(err)
		}

		skillsOff := false
		updateContainerPlatformForTest(t, r, kube, func(document *SandboxPlatformConfiguration) {
			baseReg := document.Registrations[api.SandboxKata]
			basePlatform := document.Platforms[api.SandboxKata]
			basePlatform.Adapter = sandboxpolicy.AdapterRegistration{Name: sandboxpolicy.Cilium, Revision: "cilium-1.20.5", Available: true}

			makeReg := func(rcName string) sandbox.Registration {
				reg := baseReg
				reg.Capabilities.RuntimeClassName = rcName
				reg.Capabilities.PerContainerResourceLimits = true
				reg.Capabilities.RequirePerContainerResourceLimits = true
				reg.Capabilities.SkillsStorage = &skillsOff
				return reg
			}
			platA := basePlatform
			platA.Topology.Revision = "flex-site-a-topo"
			platB := basePlatform
			platB.Topology.Revision = "flex-site-b-topo"

			document.Version = "v2"
			// Flex-only cluster: empty top-level registrations and platforms; only named pools exist.
			document.Registrations = map[api.SandboxType]sandbox.Registration{}
			document.Platforms = map[api.SandboxType]sandboxpolicy.Platform{}
			document.RuntimeClasses = map[string]SandboxRuntimePrerequisite{
				rcA.Name: {UID: rcA.UID, Handler: rcA.Handler},
				rcB.Name: {UID: rcB.UID, Handler: rcB.Handler},
			}
			document.StorageClasses = map[string]SandboxStoragePrerequisite{
				scA.Name: {UID: scA.UID, Provisioner: scA.Provisioner},
				scB.Name: {UID: scB.UID, Provisioner: scB.Provisioner},
			}
			document.Pools = map[string]SandboxPoolConfiguration{
				"flex-site-a": {
					Type:                      api.SandboxContainer,
					Registration:              makeReg(rcA.Name),
					Platform:                  platA,
					AllowedHomeStorageClasses: []string{scA.Name},
				},
				"flex-site-b": {
					Type:                      api.SandboxContainer,
					Registration:              makeReg(rcB.Name),
					Platform:                  platB,
					AllowedHomeStorageClasses: []string{scB.Name},
				},
			}
		})
	}
}

func TestFlexMultiPoolContainerReconciliationAndIsolation(t *testing.T) {
	for _, kind := range []string{"openclaw", "hermes"} {
		t.Run(kind, func(t *testing.T) {
			f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, kind, true, true,
				withFlexMultiPoolRuntime(t, "flex-site-a"), withReconciledCoordination(t))
			ctx := context.Background()

			// Verify Sandbox prerequisite assessment accepts valid pool-A Sandbox and rejects wrong-site StorageClass.
			boxKey := types.NamespacedName{Name: f.current(t).Spec.SandboxRef}
			box := &api.Sandbox{}
			if err := f.kube.Get(ctx, boxKey, box); err != nil {
				t.Fatal(err)
			}
			cond, _, err := assessSandboxPrerequisites(ctx, f.kube, box, f.r.SandboxPreparation.Configuration, 0, nil, true)
			if err != nil || cond.Status != metav1.ConditionTrue {
				t.Fatalf("valid Flex pool-A Sandbox not Ready: cond=%+v err=%v", cond, err)
			}

			wrongSCBox := box.DeepCopy()
			wrongSCBox.Name, wrongSCBox.ResourceVersion, wrongSCBox.UID = "flex-wrong-sc", "", "wrong-sc-uid"
			wrongSCBox.Spec.Storage.Home.StorageClassName = "nfs-site-b"
			cond, _, err = assessSandboxPrerequisites(ctx, f.kube, wrongSCBox, f.r.SandboxPreparation.Configuration, 0, nil, true)
			if err != nil || cond.Status != metav1.ConditionFalse || cond.Reason != "UnapprovedStorage" {
				t.Fatalf("wrong-site StorageClass was not refused: cond=%+v err=%v", cond, err)
			}

			// Verify AgentPolicy assessment accepts policy on a Flex-only cluster with only named pools.
			var teams api.TeamList
			if err := f.kube.List(ctx, &teams); err != nil || len(teams.Items) != 1 {
				t.Fatal(err)
			}
			policyReconciler := &AgentPolicyReconciler{
				Client: f.kube, APIReader: f.kube, NativeExecution: true, Source: f.r.SandboxPreparation.Configuration,
			}
			policy := &api.AgentPolicy{}
			if err := f.kube.Get(ctx, types.NamespacedName{Name: teams.Items[0].Spec.AgentPolicyRef}, policy); err != nil {
				t.Fatal(err)
			}
			cond, _, err = policyReconciler.assess(ctx, f.kube, policy)
			if err != nil || cond.Status != metav1.ConditionTrue {
				t.Fatalf("AgentPolicy not accepted on pool-only cluster: cond=%+v err=%v", cond, err)
			}

			// Verify rendered StatefulSet carries exact pool-A RuntimeClass, NodeRestriction selector, Equal toleration, and empty skills.
			expected := reconciledExpectationForTest(t, f)
			pvcCount := 0
			for _, src := range expected.Sources {
				if src.Kind == "PersistentVolumeClaim" {
					pvcCount++
					if src.Name != expected.Home.Name {
						t.Fatalf("empty-only Flex pool mounted unexpected non-HOME PVC %q", src.Name)
					}
				}
			}
			if pvcCount != 1 {
				t.Fatalf("expected exactly 1 PVC (HOME only), got %d", pvcCount)
			}
			var foundStatefulSet bool
			for _, workload := range expected.Workloads {
				if workload.Kind != "StatefulSet" {
					continue
				}
				foundStatefulSet = true
				spec := workload.Template.Spec
				if ptr.Deref(spec.RuntimeClassName, "") != "flex-site-a" {
					t.Fatalf("RuntimeClassName = %q, want flex-site-a", ptr.Deref(spec.RuntimeClassName, ""))
				}
				if spec.NodeSelector["node-restriction.kubernetes.io/cetirun-pool"] != "flex-site-a" {
					t.Fatalf("NodeSelector = %+v, want node-restriction pool-a label", spec.NodeSelector)
				}
				matchedTol := false
				for _, tol := range spec.Tolerations {
					if tol.Key == "cetirun.microsoft.com/flex" && tol.Operator == corev1.TolerationOpEqual &&
						tol.Value == "flex-site-a" && tol.Effect == corev1.TaintEffectNoSchedule {
						matchedTol = true
					}
				}
				if !matchedTol {
					t.Fatalf("Tolerations missing pool-a Equal toleration: %+v", spec.Tolerations)
				}
				// Verify final Pod admission accepts pool-A Pod and rejects cross-pool substitution.
				podHandler, err := sandboxadmission.NewPodHandler(f.kube, sandboxadmission.PodConfig{
					StateNamespace:            f.r.OperatorNamespace,
					CoordinationConfigMapName: f.r.SandboxNativeCoordination.Identity.Name,
					CoordinationConfigMapUID:  string(f.r.SandboxNativeCoordination.Identity.UID),
				})
				if err != nil {
					t.Fatal(err)
				}
				pod := reconciledPodForTest(t, f, workload)
				if resp := podHandler.Validate(ctx, reconciledPodRequest(t, pod)); !resp.Allowed {
					t.Fatalf("valid pool-A Pod denied: %+v", resp.Result)
				}
				crossPool := pod.DeepCopy()
				crossPool.Spec.RuntimeClassName = ptr.To("flex-site-b")
				if resp := podHandler.Validate(ctx, reconciledPodRequest(t, crossPool)); resp.Allowed {
					t.Fatal("cross-pool RuntimeClass substitution was admitted")
				}
			}
			if !foundStatefulSet {
				t.Fatal("expected StatefulSet workload in Flex pool reconciliation")
			}
			_ = reconciledNetworkPolicyForTest(t, f)
		})
	}
}

func TestFlexPoolPlatformChangeOnlyRollsSelectedWorkloads(t *testing.T) {
	f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, "openclaw", true, false,
		withFlexMultiPoolRuntime(t, "flex-site-a"), withReconciledCoordination(t))
	updatePool := func(name string) *appsv1.StatefulSet {
		t.Helper()
		updateContainerPlatformForTest(t, f.r, f.kube, func(document *SandboxPlatformConfiguration) {
			pool := document.Pools[name]
			pool.Platform.Topology.Revision += "-updated"
			document.Pools[name] = pool
		})
		f.reconcileOK(t)
		return f.workload(t)
	}
	before := f.workload(t)
	unrelated := updatePool("flex-site-b")
	if unrelated.UID != before.UID || ptr.Deref(unrelated.Spec.Replicas, 0) != 1 ||
		!equality.Semantic.DeepEqual(unrelated.Spec.Template, before.Spec.Template) {
		t.Errorf("pool B update affected pool A workload, Pod revision %q -> %q",
			before.Spec.Template.Annotations[w.RevisionAnnotation], unrelated.Spec.Template.Annotations[w.RevisionAnnotation])
	}
	selected := updatePool("flex-site-a")
	if selected.Spec.Template.Annotations[w.RevisionAnnotation] == unrelated.Spec.Template.Annotations[w.RevisionAnnotation] {
		t.Error("changing pool A did not update its own Pod revision")
	}
}

func TestEmptyOnlyPoolRejectsRetainedSkillsPublicationWithoutDiscarding(t *testing.T) {
	ctx := context.Background()
	// Add a skills-capable pool sharing the same HOME StorageClass, configure a skills catalog,
	// and approve distinct Entra ServiceAccounts on each pool so we also verify that rejecting
	// the empty-only pool happens before bootstrap persists a dedicated ServiceAccount.
	skillsOn := true
	withSkillsPublicationOnPool := func(r *AgentReconciler, kube client.Client) {
		var teams api.TeamList
		if err := kube.List(ctx, &teams); err != nil || len(teams.Items) != 1 {
			t.Fatal(err)
		}
		team := &teams.Items[0]
		var agents api.AgentList
		if err := kube.List(ctx, &agents); err != nil || len(agents.Items) != 1 {
			t.Fatal(err)
		}
		agent := &agents.Items[0]
		identityApproval := func(saName string) sandboxpolicy.ApprovedIdentity {
			return sandboxpolicy.ApprovedIdentity{
				AgentUID:           agent.UID,
				Namespace:          instanceNamespace(agent.Name),
				ServiceAccountName: saName,
				Revision:           "id-rev",
				Entra: &sandboxpolicy.EntraIdentity{
					ClientID: "00000000-0000-0000-0000-000000000001",
					TenantID: "00000000-0000-0000-0000-000000000002",
				},
			}
		}
		updateContainerPlatformForTest(t, r, kube, func(document *SandboxPlatformConfiguration) {
			emptyPool := document.Pools["flex-site-a"]
			emptyPool.Registration.Capabilities.EntraID = true
			emptyPool.Platform.KubernetesAudience = "https://kubernetes.default.svc"
			emptyPool.Platform.Identities = []sandboxpolicy.ApprovedIdentity{identityApproval("flex-empty-sa")}
			document.Pools["flex-site-a"] = emptyPool

			skillsPool := emptyPool
			skillsPool.Registration.Capabilities.SkillsStorage = &skillsOn
			skillsPool.Platform.Identities = []sandboxpolicy.ApprovedIdentity{identityApproval("flex-skills-sa")}
			document.Pools["flex-skills-a"] = skillsPool
		})
		rawCatalog, err := json.Marshal(map[string]any{
			"version": "v1",
			"teams": map[string]any{team.Name: map[string]any{
				"teamUID":  team.UID,
				"revision": "published-v1",
				"source": map[string]any{
					"resourceGroup": "skills-example", "storageAccount": "publishedskills",
					"containerName": "skills-v1", "storageClassName": "azureblob-nfs-premium", "storageSize": "1Gi",
				},
			}},
		})
		if err != nil {
			t.Fatal(err)
		}
		catalog := &corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Name: "skills-catalog", Namespace: r.OperatorNamespace},
			Data:       map[string]string{SandboxSkillsCatalogKey: string(rawCatalog)},
		}
		if err := kube.Create(ctx, catalog); err != nil {
			t.Fatal(err)
		}
		r.SandboxPreparation.bootstrap.SkillsCatalogConfigMapName = catalog.Name
		r.SandboxPreparation.Prerequisites.(*KubernetesSandboxPrerequisites).SkillsCatalogConfigMapName = catalog.Name

		var boxes api.SandboxList
		if err := kube.List(ctx, &boxes); err != nil || len(boxes.Items) != 1 {
			t.Fatal(err)
		}
		boxes.Items[0].Spec.Pool = "flex-skills-a"
		if err := kube.Update(ctx, &boxes.Items[0]); err != nil {
			t.Fatal(err)
		}
		team.Spec.SkillStorage = &api.SkillStorageSpec{
			ResourceGroup: "skills-example", StorageAccount: "publishedskills", ContainerName: "skills-v1",
		}
		if err := kube.Update(ctx, team); err != nil {
			t.Fatal(err)
		}
	}

	f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, "openclaw", true, true,
		withFlexMultiPoolRuntime(t, "flex-site-a"), withSkillsPublicationOnPool, withReconciledCoordination(t))

	_, receiptBefore, err := f.r.readSandboxBootstrap(ctx, f.current(t))
	if err != nil || receiptBefore.Skills == nil {
		t.Fatalf("expected retained skills publication receipt, got receipt=%+v err=%v", receiptBefore, err)
	}
	skillsClaimBefore := &corev1.PersistentVolumeClaim{}
	if err := f.kube.Get(ctx, client.ObjectKey{Namespace: receiptBefore.Namespace, Name: receiptBefore.Objects[5].Name}, skillsClaimBefore); err != nil {
		t.Fatal(err)
	}
	skillsPVBefore := &corev1.PersistentVolume{}
	if err := f.kube.Get(ctx, client.ObjectKey{Name: receiptBefore.Objects[6].Name}, skillsPVBefore); err != nil {
		t.Fatal(err)
	}

	// Clear Team skillStorage, enable EntraID so resume requests a dedicated ServiceAccount for
	// the first time, and move the Sandbox to the empty-only pool with the same HOME StorageClass.
	var teams api.TeamList
	if err := f.kube.List(ctx, &teams); err != nil || len(teams.Items) != 1 {
		t.Fatal(err)
	}
	team := &teams.Items[0]
	policy := &api.AgentPolicy{}
	if err := f.kube.Get(ctx, client.ObjectKey{Name: team.Spec.AgentPolicyRef}, policy); err != nil {
		t.Fatal(err)
	}
	policy.Spec.EntraID.Enabled = true
	if err := f.kube.Update(ctx, policy); err != nil {
		t.Fatal(err)
	}
	team.Spec.SkillStorage = nil
	if err := f.kube.Update(ctx, team); err != nil {
		t.Fatal(err)
	}
	box := &api.Sandbox{}
	if err := f.kube.Get(ctx, client.ObjectKey{Name: f.current(t).Spec.SandboxRef}, box); err != nil {
		t.Fatal(err)
	}
	box.Spec.Pool = "flex-site-a"
	if err := f.kube.Update(ctx, box); err != nil {
		t.Fatal(err)
	}

	// Simulate resume from suspension (workload quiesced at 0 replicas) so ServiceAccount
	// upgrade would succeed if empty-only placement were not rejected first.
	workload := f.workload(t)
	workload.Spec.Replicas = ptr.To(int32(0))
	if err := f.kube.Update(ctx, workload); err != nil {
		t.Fatal(err)
	}
	workload.Status.ObservedGeneration = workload.Generation
	workload.Status.Replicas, workload.Status.ReadyReplicas, workload.Status.CurrentReplicas, workload.Status.UpdatedReplicas = 0, 0, 0, 0
	if err := f.kube.Status().Update(ctx, workload); err != nil {
		t.Fatal(err)
	}

	// Both bootstrap and preparation must reject incompatible empty-only placement without discarding
	// retained storage or persisting the empty-only pool's ServiceAccount name into the receipt.
	if err := f.r.bootstrapReconciledSandbox(ctx, f.current(t)); !errors.Is(err, w.ErrStorageTransitionRequired) {
		t.Fatalf("bootstrapReconciledSandbox err = %v, want ErrStorageTransitionRequired", err)
	}
	if _, err := f.r.prepareReconciledSandbox(ctx, f.current(t), nil, map[string]any{}); !errors.Is(err, w.ErrStorageTransitionRequired) {
		t.Fatalf("prepareReconciledSandbox err = %v, want ErrStorageTransitionRequired", err)
	}

	// Retained receipt (including nil ServiceAccount), skills PVC, and skills PV must remain untouched.
	_, receiptAfter, err := f.r.readSandboxBootstrap(ctx, f.current(t))
	if err != nil || receiptAfter.ServiceAccount != nil || !equality.Semantic.DeepEqual(receiptBefore, receiptAfter) {
		t.Fatalf("retained skills receipt changed or lost: before=%+v after=%+v err=%v", receiptBefore, receiptAfter, err)
	}
	skillsClaimAfter := &corev1.PersistentVolumeClaim{}
	if err := f.kube.Get(ctx, client.ObjectKey{Namespace: receiptBefore.Namespace, Name: receiptBefore.Objects[5].Name}, skillsClaimAfter); err != nil || skillsClaimAfter.UID != skillsClaimBefore.UID {
		t.Fatalf("retained skills PVC changed or lost: err=%v", err)
	}
	skillsPVAfter := &corev1.PersistentVolume{}
	if err := f.kube.Get(ctx, client.ObjectKey{Name: receiptBefore.Objects[6].Name}, skillsPVAfter); err != nil || skillsPVAfter.UID != skillsPVBefore.UID {
		t.Fatalf("retained skills PV changed or lost: err=%v", err)
	}

	// Moving back to the skills-capable pool succeeds and records flex-skills-sa without immutable-name failure.
	if err := f.kube.Get(ctx, client.ObjectKey{Name: box.Name}, box); err != nil {
		t.Fatal(err)
	}
	box.Spec.Pool = "flex-skills-a"
	if err := f.kube.Update(ctx, box); err != nil {
		t.Fatal(err)
	}
	if err := f.r.bootstrapReconciledSandbox(ctx, f.current(t)); err != nil {
		t.Fatalf("moving back to skills-capable pool failed: %v", err)
	}
	_, receiptRecovered, err := f.r.readSandboxBootstrap(ctx, f.current(t))
	if err != nil || receiptRecovered.ServiceAccount == nil || receiptRecovered.ServiceAccount.Name != "flex-skills-sa" {
		t.Fatalf("expected flex-skills-sa after moving back, got receipt=%+v err=%v", receiptRecovered, err)
	}
}
