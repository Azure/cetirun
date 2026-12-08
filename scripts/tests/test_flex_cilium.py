# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Offline tests for scripts/flex-cilium.py and AKS Flex configuration examples."""

import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "flex-cilium.py"
EXAMPLES_DIR = REPO_ROOT / "examples" / "native-sandbox" / "aks-flex"

SPEC = importlib.util.spec_from_file_location("flex_cilium", SCRIPT)
flex = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(flex)

EXAMPLE_SUBSCRIPTION = "example-subscription"
EXAMPLE_CLUSTER_ID = (
    "/subscriptions/example-subscription/resourceGroups/example-rg/"
    "providers/Microsoft.ContainerService/managedClusters/example-flex-aks"
)
EXAMPLE_KUBECONFIG = "/example/private/kubeconfig"
EXAMPLE_CONTEXT = "example-flex-context"
EXAMPLE_CLUSTER_UID = "example-kube-system-uid"
EXAMPLE_PROBE_IMAGE = "registry.example.com/cetirun/probe@sha256:" + "a" * 64
EXAMPLE_ENVOY_IMAGE = "registry.example.com/cetirun/envoy@sha256:" + "b" * 64
EXAMPLE_INIT_IMAGE = "registry.example.com/cetirun/iptables-nft-init@sha256:" + "c" * 64
EXAMPLE_OTHER_ENVOY = "registry.example.com/cetirun/envoy@sha256:" + "d" * 64


def target_argv():
    return [
        "--subscription", EXAMPLE_SUBSCRIPTION,
        "--cluster-id", EXAMPLE_CLUSTER_ID,
        "--kubeconfig", EXAMPLE_KUBECONFIG,
        "--context", EXAMPLE_CONTEXT,
        "--cluster-uid", EXAMPLE_CLUSTER_UID,
    ]


def valid_target():
    return flex.validate_target_args(
        EXAMPLE_SUBSCRIPTION,
        EXAMPLE_CLUSTER_ID,
        EXAMPLE_KUBECONFIG,
        EXAMPLE_CONTEXT,
        EXAMPLE_CLUSTER_UID,
    )


def healthy_snapshot(*, profile="A", path_mtu=1500):
    connectivity = {
        "directPrivateL3": profile == "A",
        "boundaryTunnel": profile == "B",
        "natOnlyWithoutVPN": profile == "C",
    }
    return {
        "target": {
            "clusterId": EXAMPLE_CLUSTER_ID,
            "clusterUID": EXAMPLE_CLUSTER_UID,
        },
        "kubernetesVersion": "v1.37.1",
        "versions": {
            "aksFlexNode": "0.4.0",
            "cilium": "1.20.5",
            "csiDriverNfs": "4.11.0",
        },
        "aks": {
            "autoUpgradeChannel": "patch",
            "networkPlugin": "none",
            "podCidr": "10.83.0.0/16",
            "serviceCidr": "10.84.0.0/16",
            "agentPools": [
                {"name": "system", "localDNSMode": "Disabled"},
                {"name": "kata", "localDNSMode": "Disabled"},
            ],
            "istio": {
                "enabled": True,
                "revisions": ["asm-1-31"],
                "proxyRedirectionMechanism": "InitContainers",
            },
        },
        "cilium": {
            "version": "1.20.5",
            "clusterPoolIPv4CIDR": "10.83.0.0/16",
            "bpfLbSockHostnsOnly": "true",
            "kubeProxyReplacement": True,
            "wireguardEnabled": True,
            "strictModeEgress": True,
            "strictModeIngress": True,
            "mtu": path_mtu,
            "unreachableNodes": 0,
            "controllersFailing": 0,
        },
        "firewall": {name: {"reachable": True} for name, _, _ in flex.REQUIRED_FIREWALL_PATHS},
        "connectivity": connectivity,
        "measuredPathMTU": path_mtu,
        "networks": {
            "aksNodeCIDRs": ["10.81.0.0/16"],
            "flexNodeCIDRs": ["10.82.1.0/24"],
            "podCIDRs": ["10.83.0.0/16"],
            "serviceCIDRs": ["10.84.0.0/16"],
            "managementCIDRs": ["10.90.1.0/24"],
            "metadataCIDRs": ["169.254.169.254/32"],
        },
        "cniOwnership": {
            "activeCNIs": ["cilium"],
            "kubeProxyReplacement": True,
            "serviceOwners": ["cilium-kube-proxy-replacement"],
            "unboundedComponents": [],
            "flexServiceOwnerPresent": True,
        },
        "nodes": {
            "aks": [
                {
                    "name": "aks-system-0",
                    "labels": {"kubernetes.io/os": "linux"},
                    "taints": [],
                    "providerID": "azure:///subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Compute/virtualMachineScaleSets/aks-system/virtualMachines/0",
                    "internalIPs": ["10.81.1.4"],
                },
            ],
            "flex": [
                {
                    "name": "flex-site-a-01",
                    "labels": {
                        "kubernetes.io/os": "linux",
                        "node-restriction.kubernetes.io/cetirun-pool": "flex-site-a",
                    },
                    "taints": [
                        {
                            "key": "cetirun.microsoft.com/flex",
                            "value": "flex-site-a",
                            "effect": "NoSchedule",
                        },
                    ],
                    "providerID": "",
                    "internalIPs": ["10.82.1.11"],
                },
            ],
        },
        "runtimeClasses": [
            {
                "name": "flex-site-a",
                "handler": "runc",
                "nodeSelector": {
                    "node-restriction.kubernetes.io/cetirun-pool": "flex-site-a",
                },
            },
        ],
        "flexHostReadiness": [
            {
                "node": "flex-site-a-01",
                "kernelVersion": "7.0.0-1020-azure",
                "kernelModules": {mod: True for mod in flex.REQUIRED_KERNEL_MODULES},
                "iptablesMode": "nft",
                "iptablesNftNetAdminOnly": True,
            },
        ],
        "csi": {
            "drivers": ["nfs.csi.k8s.io"],
            "nfsControllerOnFlex": False,
            "nfsNodeReadyOnFlex": True,
        },
    }


def passing_governance_evidence(*, kata_pool_present=True, optional_statuses=None):
    optional_statuses = optional_statuses or {
        "blockedFQDNs": "not-run",
        "mutualTLS": "not-run",
        "homeAccessModes": "passed",
    }
    mandatory = {
        case_id: {
            "status": "passed",
            "witnessReachable": True,
            "reason": "verified",
            "delegatedTo": "scripts/sandbox-platform-qualify.py"
            if case_id == "default-deny-precedence-cidr-ports"
            else "stage2-orchestration",
        }
        for case_id in flex.mandatory_cases_for_cluster(kata_pool_present)
    }
    optional = {
        cap_id: {
            "status": optional_statuses.get(cap_id, "not-run"),
            "witnessReachable": optional_statuses.get(cap_id) == "passed",
            "reason": optional_statuses.get(cap_id, "not-run"),
        }
        for cap_id in flex.OPTIONAL_CAPABILITY_PROBES
    }
    return {
        "clusterUID": EXAMPLE_CLUSTER_UID,
        "delegatedReceipts": {
            "preflight": {"status": "completed", "qualifiesExecution": False},
            "network-smoke-tcp": {"status": "completed", "qualifiesExecution": False, "cleanupComplete": True},
            "network-smoke-udp": {"status": "completed", "qualifiesExecution": False, "cleanupComplete": True},
            "verify": {"status": "verified", "qualifiesExecution": False},
        },
        "mandatoryBaseline": mandatory,
        "optionalCapabilities": optional,
        "cleanup": {"complete": True, "verified": True, "remainingResources": []},
    }


def sample_topology_input(*, include_egress_sni=False, include_ingress_mtls=False, mtls_image=EXAMPLE_ENVOY_IMAGE):
    pool = {
        "type": "container",
        "runtimeClassName": "flex-site-a",
        "revision": "flex-site-a-rev-1",
        "adapterRevision": "cilium-1.20.5-site-a",
        "allowedHomeStorageClasses": ["flex-nfs-site-a"],
        "allowedTeams": ["team-site-a"],
        "topology": {
            "revision": "topology-site-a-rev-1",
            "managedPeersComplete": True,
            "dnsResolverIPs": ["10.84.0.10"],
            "dns": [
                {
                    "name": "kube-dns",
                    "namespace": "kube-system",
                    "uid": "live-kube-dns-svc-1001",
                    "ips": ["10.84.0.10"],
                    "podSelector": {"k8s-app": "kube-dns"},
                },
            ],
            "gateway": [
                {
                    "peer": {
                        "name": "cetirun-ai-gateway",
                        "namespace": "cetirun",
                        "uid": "live-ai-gateway-svc-1001",
                        "ips": ["10.84.0.50"],
                        "podSelector": {"sandbox.cetirun.microsoft.com/peer": "ai-gateway"},
                    },
                    "ports": [{"port": 4000, "protocol": "TCP"}],
                },
            ],
            "ingress": [
                {
                    "peer": {
                        "name": "aks-istio-ingressgateway-external",
                        "namespace": "aks-istio-ingress",
                        "uid": "live-istio-ingress-1001",
                        "podSelector": {"istio": "aks-istio-ingressgateway-external"},
                    },
                    "ports": [{"port": 8080, "protocol": "TCP"}],
                    "trustedProxyCIDRs": ["10.83.0.0/24"],
                },
            ],
            "podCIDRs": ["10.83.0.0/16"],
            "serviceCIDRs": ["10.84.0.0/16"],
            "nodeCIDRs": ["10.81.0.0/16", "10.82.1.0/24"],
            "managementCIDRs": ["10.90.1.0/24"],
            "metadataCIDRs": ["169.254.169.254/32"],
        },
    }
    if include_egress_sni:
        pool["egressSNI"] = {
            "envoyImage": EXAMPLE_ENVOY_IMAGE,
            "initImage": EXAMPLE_INIT_IMAGE,
        }
    if include_ingress_mtls:
        pool["ingressMTLS"] = {
            "image": mtls_image,
            "bindings": [],
        }
    return {"pools": {"flex-site-a": pool}}


def sample_pins():
    return {
        "runtimeClasses": {
            "flex-site-a": {"UID": "live-rc-flex-site-a-1001", "Handler": "runc"},
        },
        "storageClasses": {
            "flex-nfs-site-a": {"UID": "live-sc-flex-nfs-site-a-1001", "Provisioner": "nfs.csi.k8s.io"},
        },
    }


def invoke_cli(argv, *, runner=None):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = flex.main(argv, runner=runner)
    raw = buffer.getvalue().strip()
    return code, json.loads(raw) if raw else None


class FlexCiliumCLITests(unittest.TestCase):
    def test_exact_four_subcommands_and_rejects_plan_install_uninstall(self):
        self.assertEqual(
            flex.SUBCOMMANDS,
            ("probe-environment", "verify-governance", "registration-draft", "status"),
        )
        for forbidden in ("plan", "install", "uninstall"):
            with self.subTest(forbidden=forbidden):
                code, output = invoke_cli([forbidden])
                self.assertEqual(code, 2)
                self.assertEqual(output["status"], "blocked")
                self.assertFalse(output["qualifiesExecution"])

    def test_target_validation_rejects_missing_or_mismatched_target(self):
        with self.assertRaisesRegex(flex.FlexCiliumError, "cluster-id-subscription-mismatch"):
            flex.validate_target_args(
                "other-subscription",
                EXAMPLE_CLUSTER_ID,
                EXAMPLE_KUBECONFIG,
                EXAMPLE_CONTEXT,
                EXAMPLE_CLUSTER_UID,
            )
        with self.assertRaisesRegex(flex.FlexCiliumError, "invalid-aks-cluster-resource-id"):
            flex.validate_target_args(
                EXAMPLE_SUBSCRIPTION,
                "not-an-arm-id",
                EXAMPLE_KUBECONFIG,
                EXAMPLE_CONTEXT,
                EXAMPLE_CLUSTER_UID,
            )
        with self.assertRaisesRegex(flex.FlexCiliumError, "absolute-kubeconfig-path-required"):
            flex.validate_target_args(
                EXAMPLE_SUBSCRIPTION,
                EXAMPLE_CLUSTER_ID,
                "relative/kubeconfig",
                EXAMPLE_CONTEXT,
                EXAMPLE_CLUSTER_UID,
                require_abs_kubeconfig=True,
            )

    def test_explicit_target_runner_never_mutates_and_sanitizes_stderr(self):
        target = valid_target()
        runner = flex.ExplicitTargetRunner()
        for verb in ("apply", "create", "delete", "patch", "config"):
            with self.subTest(kubectl_verb=verb):
                with self.assertRaisesRegex(flex.FlexCiliumError, "disallowed-mutating-kubectl-command"):
                    runner.kubectl_command(target, [verb, "node", "x"])
        for az_args in (["account", "set"], ["login"], ["feature", "register"]):
            with self.subTest(az_args=az_args):
                with self.assertRaisesRegex(flex.FlexCiliumError, "disallowed-mutating-az-command"):
                    runner.az_command(target, az_args)

        cmd = runner.kubectl_command(target, ["get", "namespace", "kube-system", "-o", "json"])
        self.assertEqual(
            cmd[:7],
            ["kubectl", "--kubeconfig", EXAMPLE_KUBECONFIG, "--context", EXAMPLE_CONTEXT, "--request-timeout=15s", "get"],
        )
        az_cmd = runner.az_command(target, ["aks", "show", "--ids", EXAMPLE_CLUSTER_ID])
        self.assertIn("--subscription", az_cmd)
        self.assertIn(EXAMPLE_SUBSCRIPTION, az_cmd)

        secret_stderr = "Bearer synthetic-secret-token-must-not-echo"
        fake_proc = subprocess.CompletedProcess(cmd, 1, "", secret_stderr)
        secret_runner = flex.ExplicitTargetRunner(subprocess_run=lambda *a, **kw: fake_proc)
        with self.assertRaises(flex.FlexCiliumError) as raised:
            secret_runner.run_command(cmd)
        self.assertNotIn(secret_stderr, str(raised.exception))


class ProbeEnvironmentTests(unittest.TestCase):
    def test_probe_environment_profile_a_passes_with_exact_underlay_mtu(self):
        result = flex.evaluate_probe_environment(valid_target(), healthy_snapshot(profile="A", path_mtu=1500))
        self.assertEqual(result["status"], "passed")
        self.assertFalse(result["qualifiesExecution"])
        self.assertTrue(result["readOnly"])
        self.assertEqual(result["recommendedProfile"], "Profile A")
        self.assertEqual(result["recommendedCiliumMTU"], 1500)
        self.assertTrue(result["supportedInV1"])

    def test_probe_environment_profile_b_does_not_double_subtract_mtu(self):
        result = flex.evaluate_probe_environment(valid_target(), healthy_snapshot(profile="B", path_mtu=1400))
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["recommendedProfile"], "Profile B")
        self.assertEqual(result["recommendedCiliumMTU"], 1400)
        mtu_check = next(c for c in result["checks"] if c["check"] == "path-mtu")
        self.assertFalse(mtu_check["details"]["manualSubtractionApplied"])

    def test_probe_environment_profile_c_is_flagged_v1_1_unsupported(self):
        result = flex.evaluate_probe_environment(valid_target(), healthy_snapshot(profile="C", path_mtu=1400))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["recommendedProfile"], "Profile C")
        self.assertEqual(result["recommendedCiliumMTU"], 1350)
        self.assertFalse(result["supportedInV1"])

    def test_probe_environment_cluster_uid_mismatch_fails_closed_immediately(self):
        snap = healthy_snapshot()
        snap["target"]["clusterUID"] = "different-cluster-uid"
        result = flex.evaluate_probe_environment(valid_target(), snap)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["checks"]), 1)
        self.assertEqual(result["checks"][0]["reason"], "cluster-uid-mismatch")

    def test_probe_environment_rejects_pod_cidr_mismatch(self):
        snap = healthy_snapshot()
        snap["cilium"]["clusterPoolIPv4CIDR"] = "10.244.0.0/16"
        result = flex.evaluate_probe_environment(valid_target(), snap)
        self.assertEqual(result["status"], "failed")
        check = next(c for c in result["checks"] if c["check"] == "pod-cidr-alignment")
        self.assertEqual(check["status"], "failed")
        self.assertEqual(check["reason"], "aks-pod-cidr-cilium-cluster-pool-mismatch")

    def test_probe_environment_rejects_bpf_lb_sock_hostns_only_missing_or_false(self):
        for value in (None, "", "false", False):
            with self.subTest(value=value):
                snap = healthy_snapshot()
                snap["cilium"]["bpfLbSockHostnsOnly"] = value
                result = flex.evaluate_probe_environment(valid_target(), snap)
                self.assertEqual(result["status"], "failed")
                check = next(c for c in result["checks"] if c["check"] == "cilium-socket-lb")
                self.assertEqual(check["status"], "failed")

    def test_probe_environment_rejects_istio_cni_chaining_and_localdns_and_old_k8s(self):
        cases = [
            ("cni-chaining", lambda s: s["aks"]["istio"].update(proxyRedirectionMechanism="CNIChaining"), "aks-managed-istio"),
            ("localdns", lambda s: s["aks"]["agentPools"][0].update(localDNSMode="Required"), "aks-localdns-disabled"),
            ("old-k8s", lambda s: s.update(kubernetesVersion="v1.36.9"), "kubernetes-version"),
            ("rapid-upgrade", lambda s: s["aks"].update(autoUpgradeChannel="rapid"), "aks-auto-upgrade-channel"),
            ("azure-cni-plugin", lambda s: s["aks"].update(networkPlugin="azure"), "aks-network-plugin"),
        ]
        for label, mutate, check_name in cases:
            with self.subTest(case=label):
                snap = healthy_snapshot()
                mutate(snap)
                result = flex.evaluate_probe_environment(valid_target(), snap)
                self.assertEqual(result["status"], "failed")
                check = next(c for c in result["checks"] if c["check"] == check_name)
                self.assertEqual(check["status"], "failed")

    def test_probe_environment_rejects_cidr_overlap_across_five_networks(self):
        snap = healthy_snapshot()
        snap["networks"]["managementCIDRs"] = ["10.82.1.128/25"]  # overlaps flexNodeCIDRs 10.82.1.0/24
        result = flex.evaluate_probe_environment(valid_target(), snap)
        self.assertEqual(result["status"], "failed")
        check = next(c for c in result["checks"] if c["check"] == "cidr-overlap")
        self.assertEqual(check["status"], "failed")
        self.assertTrue(any(
            item["leftNetwork"] == "flexNodeCIDRs" and item["rightNetwork"] == "managementCIDRs"
            for item in check["details"]["issues"]
        ))

    def test_probe_environment_refuses_missing_networks_without_filling_defaults(self):
        snap = healthy_snapshot()
        del snap["networks"]["managementCIDRs"]
        result = flex.evaluate_probe_environment(valid_target(), snap)
        self.assertEqual(result["status"], "blocked")
        check = next(c for c in result["checks"] if c["check"] == "cidr-overlap")
        self.assertEqual(check["status"], "blocked")

    def test_probe_environment_rejects_conflicting_or_missing_cni_service_owners(self):
        cases = [
            ("kpr-plus-unbounded-kp", {
                "activeCNIs": ["cilium"],
                "kubeProxyReplacement": True,
                "serviceOwners": ["cilium-kube-proxy-replacement", "unbounded-net-kube-proxy"],
                "unboundedComponents": ["unbounded-net-kube-proxy"],
            }),
            ("missing-service-owner", {
                "activeCNIs": ["cilium"],
                "kubeProxyReplacement": False,
                "serviceOwners": [],
                "unboundedComponents": [],
            }),
            ("multiple-cnis", {
                "activeCNIs": ["cilium", "azure-cni"],
                "kubeProxyReplacement": True,
                "serviceOwners": ["cilium-kube-proxy-replacement"],
                "unboundedComponents": [],
            }),
        ]
        for label, ownership in cases:
            with self.subTest(case=label):
                snap = healthy_snapshot()
                snap["cniOwnership"] = ownership
                result = flex.evaluate_probe_environment(valid_target(), snap)
                self.assertEqual(result["status"], "failed")
                check = next(c for c in result["checks"] if c["check"] == "cni-service-ownership")
                self.assertEqual(check["status"], "failed")

    def test_probe_environment_rejects_non_node_restriction_label_and_missing_taint(self):
        snap = healthy_snapshot()
        snap["nodes"]["flex"][0]["labels"] = {"cetirun.microsoft.com/flex": "flex-site-a"}
        snap["runtimeClasses"][0]["nodeSelector"] = {"cetirun.microsoft.com/flex": "flex-site-a"}
        result = flex.evaluate_probe_environment(valid_target(), snap)
        self.assertEqual(result["status"], "failed")
        check = next(c for c in result["checks"] if c["check"] == "node-restriction-labels")
        self.assertEqual(check["status"], "failed")

        snap_untainted = healthy_snapshot()
        snap_untainted["nodes"]["flex"][0]["taints"] = []
        result_untainted = flex.evaluate_probe_environment(valid_target(), snap_untainted)
        self.assertEqual(result_untainted["status"], "failed")
        taint_check = next(c for c in result_untainted["checks"] if c["check"] == "flex-taints")
        self.assertEqual(taint_check["status"], "failed")

    def test_probe_environment_rejects_missing_nfs_controller_firewall_and_iptables_legacy(self):
        snap_fw = healthy_snapshot()
        snap_fw["firewall"]["aks-csi-nfs-controller-to-nfs"] = {"reachable": False}
        res_fw = flex.evaluate_probe_environment(valid_target(), snap_fw)
        self.assertEqual(res_fw["status"], "failed")
        fw_check = next(c for c in res_fw["checks"] if c["check"] == "firewall-prerequisites")
        self.assertEqual(fw_check["status"], "failed")

        snap_host = healthy_snapshot()
        snap_host["flexHostReadiness"][0]["iptablesNftNetAdminOnly"] = False
        res_host = flex.evaluate_probe_environment(valid_target(), snap_host)
        self.assertEqual(res_host["status"], "failed")
        host_check = next(c for c in res_host["checks"] if c["check"] == "host-kernel-runtime")
        self.assertEqual(host_check["status"], "failed")

        snap_csi = healthy_snapshot()
        snap_csi["csi"]["nfsControllerOnFlex"] = True
        res_csi = flex.evaluate_probe_environment(valid_target(), snap_csi)
        self.assertEqual(res_csi["status"], "failed")
        csi_check = next(c for c in res_csi["checks"] if c["check"] == "flex-csi-drivers")
        self.assertEqual(csi_check["status"], "failed")


class VerifyGovernanceTests(unittest.TestCase):
    def test_delegation_command_construction_uses_existing_scripts(self):
        target = valid_target()
        evidence = passing_governance_evidence()
        report = flex.evaluate_verify_governance(
            target,
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            network_check_plan="/example/private/plan.json",
            network_check_results=["/example/private/r1.json"],
            evidence=evidence,
        )
        self.assertEqual(report["status"], "passed")
        self.assertFalse(report["qualifiesExecution"])
        purposes = {inv["purpose"]: inv["argv"] for inv in report["delegatedInvocations"]}
        self.assertIn("preflight", purposes)
        self.assertIn("network-smoke-tcp", purposes)
        self.assertIn("network-smoke-udp", purposes)
        self.assertIn("verify", purposes)
        self.assertTrue(purposes["preflight"][2].endswith("scripts/sandbox-platform-qualify.py"))
        self.assertIn("--allow-test-resources", purposes["network-smoke-tcp"])
        self.assertIn("UDP", purposes["network-smoke-udp"])
        self.assertTrue(purposes["verify"][2].endswith("scripts/native-network-check.py"))

    def test_live_delegated_runner_never_passes_when_mandatory_cases_not_run(self):
        executed = []

        def fake_run(cmd, **kwargs):
            executed.append(cmd)
            if "network-smoke" in cmd:
                payload = {"status": "completed", "qualifiesExecution": False, "cleanupComplete": True}
            else:
                payload = {"status": "completed", "qualifiesExecution": False}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

        runner = flex.ExplicitTargetRunner(subprocess_run=fake_run)
        report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            runner=runner,
        )
        self.assertEqual(len(executed), 3)
        self.assertEqual(report["status"], "blocked")
        self.assertFalse(report["qualifiesExecution"])
        self.assertEqual(report["summary"]["mandatoryPassed"], 0)

    def test_refuses_zero_tests_skipped_cases_unreachable_witness_and_tampered_receipt(self):
        target = valid_target()

        # Zero tests
        empty_ev = {
            "clusterUID": EXAMPLE_CLUSTER_UID,
            "delegatedReceipts": {"preflight": {"status": "completed", "qualifiesExecution": False}},
            "mandatoryBaseline": {},
            "optionalCapabilities": {},
            "cleanup": {"complete": True, "verified": True, "remainingResources": []},
        }
        res_empty = flex.evaluate_verify_governance(
            target, runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=empty_ev,
        )
        self.assertEqual(res_empty["status"], "blocked")
        self.assertFalse(res_empty["qualifiesExecution"])

        # Skipped status on a mandatory case
        ev_skipped = passing_governance_evidence()
        ev_skipped["mandatoryBaseline"]["adx-mon-flex-mounts"]["status"] = "skipped"
        res_skipped = flex.evaluate_verify_governance(
            target, runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=ev_skipped,
        )
        self.assertEqual(res_skipped["status"], "blocked")
        self.assertEqual(res_skipped["mandatoryBaseline"]["adx-mon-flex-mounts"]["status"], "blocked")

        # Unreachable witness cannot pass
        ev_witness = passing_governance_evidence()
        ev_witness["mandatoryBaseline"]["coredns-only-dns-convergence"]["witnessReachable"] = False
        res_witness = flex.evaluate_verify_governance(
            target, runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=ev_witness,
        )
        self.assertEqual(res_witness["status"], "blocked")
        self.assertEqual(res_witness["mandatoryBaseline"]["coredns-only-dns-convergence"]["status"], "blocked")

        # Tampered delegated receipt (qualifiesExecution: True) fails closed
        ev_tampered = passing_governance_evidence()
        ev_tampered["delegatedReceipts"]["preflight"]["qualifiesExecution"] = True
        res_tampered = flex.evaluate_verify_governance(
            target, runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=ev_tampered,
        )
        self.assertEqual(res_tampered["status"], "failed")
        self.assertTrue(res_tampered["delegatedReceiptFailures"])

        # Incomplete cleanup prevents overall pass
        ev_cleanup = passing_governance_evidence()
        ev_cleanup["cleanup"] = {"complete": False, "verified": False, "remainingResources": ["ns/probe"]}
        res_cleanup = flex.evaluate_verify_governance(
            target, runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=ev_cleanup,
        )
        self.assertEqual(res_cleanup["status"], "blocked")

    def test_kata_less_cluster_and_optional_capability_separation(self):
        ev = passing_governance_evidence(
            kata_pool_present=False,
            optional_statuses={
                "blockedFQDNs": "failed",
                "mutualTLS": "unsupported",
                "homeAccessModes": "failed",
            },
        )
        report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            kata_pool_present=False,
            evidence=ev,
        )
        self.assertEqual(report["status"], "passed")
        self.assertFalse(report["kataPoolPresent"])
        self.assertNotIn("kata-pod-connectivity", report["mandatoryBaseline"])
        self.assertEqual(report["optionalCapabilities"]["blockedFQDNs"]["status"], "failed")
        self.assertEqual(report["optionalCapabilities"]["mutualTLS"]["status"], "unsupported")


class RegistrationDraftTests(unittest.TestCase):
    def _passing_report(self, *, optional_statuses=None):
        ev = passing_governance_evidence(optional_statuses=optional_statuses)
        return flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            evidence=ev,
        )

    def test_generates_valid_platform_v2_matching_pr1_schema_and_available_false(self):
        report = self._passing_report(optional_statuses={
            "blockedFQDNs": "not-run",
            "mutualTLS": "not-run",
            "homeAccessModes": "passed",
        })
        draft = flex.generate_registration_draft(report, sample_topology_input(), sample_pins())
        self.assertEqual(draft["version"], "v2")
        self.assertEqual(
            set(draft),
            {"version", "registrations", "platforms", "pools", "runtimeClasses", "storageClasses"},
        )
        pool = draft["pools"]["flex-site-a"]
        self.assertEqual(pool["type"], "container")
        self.assertFalse(pool["registration"]["Available"])
        caps = pool["registration"]["Capabilities"]
        self.assertEqual(caps["profile"], "native-single-start")
        self.assertEqual(caps["homeAccessModes"], ["ReadWriteOncePod", "ReadWriteOnce"])
        self.assertFalse(caps["blockedFQDNs"])
        self.assertFalse(caps["mutualTLS"])
        self.assertFalse(caps["skillsStorage"])
        self.assertFalse(caps["enforcementObservation"])
        self.assertFalse(caps["restrictiveFailure"])
        self.assertFalse(caps["kubernetesAccess"])
        self.assertFalse(caps["entraID"])
        self.assertEqual(pool["platform"]["adapter"]["name"], "cilium")
        self.assertFalse(pool["platform"]["adapter"]["qualified"])
        self.assertTrue(pool["platform"]["adapter"]["available"])
        self.assertEqual(set(draft["runtimeClasses"]["flex-site-a"]), {"UID", "Handler"})
        self.assertEqual(set(draft["storageClasses"]["flex-nfs-site-a"]), {"UID", "Provisioner"})
        self.assertEqual(pool["allowedHomeStorageClasses"], ["flex-nfs-site-a"])
        self.assertEqual(pool["allowedTeams"], ["team-site-a"])

    def test_optional_capability_gating_and_rwo_fallback(self):
        # RWOP failed -> fallback to ["ReadWriteOnce"]; blockedFQDNs/mutualTLS failed -> omitted
        report_failed_opt = self._passing_report(optional_statuses={
            "blockedFQDNs": "failed",
            "mutualTLS": "failed",
            "homeAccessModes": "failed",
        })
        draft_fallback = flex.generate_registration_draft(
            report_failed_opt,
            sample_topology_input(include_egress_sni=True, include_ingress_mtls=True),
            sample_pins(),
        )
        pool_fb = draft_fallback["pools"]["flex-site-a"]
        self.assertEqual(pool_fb["registration"]["Capabilities"]["homeAccessModes"], ["ReadWriteOnce"])
        self.assertFalse(pool_fb["registration"]["Capabilities"]["blockedFQDNs"])
        self.assertFalse(pool_fb["registration"]["Capabilities"]["mutualTLS"])
        self.assertNotIn("egressSNI", pool_fb["platform"])
        self.assertNotIn("ingressMTLS", pool_fb["platform"])

        # All optional passed + matching Envoy images -> enabled
        report_all_opt = self._passing_report(optional_statuses={
            "blockedFQDNs": "passed",
            "mutualTLS": "passed",
            "homeAccessModes": "passed",
        })
        draft_opt = flex.generate_registration_draft(
            report_all_opt,
            sample_topology_input(include_egress_sni=True, include_ingress_mtls=True),
            sample_pins(),
        )
        pool_opt = draft_opt["pools"]["flex-site-a"]
        self.assertTrue(pool_opt["registration"]["Capabilities"]["blockedFQDNs"])
        self.assertTrue(pool_opt["registration"]["Capabilities"]["mutualTLS"])
        self.assertIn("egressSNI", pool_opt["platform"])
        self.assertIn("ingressMTLS", pool_opt["platform"])

        # Mismatched Envoy images between egressSNI and ingressMTLS rejected
        with self.assertRaisesRegex(flex.FlexCiliumError, "must-share-envoy-image"):
            flex.generate_registration_draft(
                report_all_opt,
                sample_topology_input(
                    include_egress_sni=True,
                    include_ingress_mtls=True,
                    mtls_image=EXAMPLE_OTHER_ENVOY,
                ),
                sample_pins(),
            )

    def test_fails_closed_on_unpassed_baseline_altered_flag_or_fabricated_pins(self):
        report = self._passing_report()

        altered = copy.deepcopy(report)
        altered["qualifiesExecution"] = True
        with self.assertRaisesRegex(flex.FlexCiliumError, "qualifiesExecution-must-be-false"):
            flex.generate_registration_draft(altered, sample_topology_input(), sample_pins())

        failed_report = copy.deepcopy(report)
        failed_report["status"] = "failed"
        with self.assertRaisesRegex(flex.FlexCiliumError, "mandatory-baseline-not-passed"):
            flex.generate_registration_draft(failed_report, sample_topology_input(), sample_pins())

        for bad_uid in ("", "TBD", "REPLACE_ME", "<uid>", "placeholder-uid", "fabricated-1"):
            with self.subTest(bad_uid=bad_uid):
                pins = sample_pins()
                pins["runtimeClasses"]["flex-site-a"]["UID"] = bad_uid
                with self.assertRaises(flex.FlexCiliumError):
                    flex.generate_registration_draft(report, sample_topology_input(), pins)

        missing_pins = sample_pins()
        del missing_pins["storageClasses"]["flex-nfs-site-a"]
        with self.assertRaisesRegex(flex.FlexCiliumError, "missing-storageclass-pin"):
            flex.generate_registration_draft(report, sample_topology_input(), missing_pins)

    def test_enforces_128_object_snapshot_bound(self):
        report = self._passing_report()
        # 1 ConfigMap + 1 RuntimeClass + 126 StorageClasses = 128 -> valid
        pins_128 = sample_pins()
        for idx in range(125):
            pins_128["storageClasses"][f"extra-sc-{idx}"] = {
                "UID": f"live-sc-extra-{idx}",
                "Provisioner": "nfs.csi.k8s.io",
            }
        draft_128 = flex.generate_registration_draft(report, sample_topology_input(), pins_128)
        summary = flex.validate_platform_v2_document(draft_128, reject_fabricated_pins=True, require_unavailable=True)
        self.assertEqual(summary["objectCount"], 128)

        # 129 objects -> fails closed
        pins_129 = copy.deepcopy(pins_128)
        pins_129["storageClasses"]["extra-sc-overflow"] = {
            "UID": "live-sc-extra-overflow",
            "Provisioner": "nfs.csi.k8s.io",
        }
        with self.assertRaisesRegex(flex.FlexCiliumError, "exceeds-128-objects"):
            flex.generate_registration_draft(report, sample_topology_input(), pins_129)


class StatusDriftTests(unittest.TestCase):
    def test_status_healthy_when_aligned_with_pinned_v1_matrix(self):
        result = flex.evaluate_status(valid_target(), healthy_snapshot(profile="B", path_mtu=1400))
        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["readOnly"])
        self.assertFalse(result["qualifiesExecution"])
        self.assertEqual(result["findings"], [])

    def test_status_detects_version_mtu_wireguard_cidr_and_ownership_drift(self):
        snap = healthy_snapshot(profile="B", path_mtu=1400)
        snap["kubernetesVersion"] = "v1.38.0"
        snap["aks"]["autoUpgradeChannel"] = "stable"
        snap["versions"]["cilium"] = "1.19.4"
        snap["versions"]["aksFlexNode"] = "0.3.9"
        snap["versions"]["csiDriverNfs"] = "4.9.0"
        snap["aks"]["istio"]["proxyRedirectionMechanism"] = "CNIChaining"
        snap["cilium"]["bpfLbSockHostnsOnly"] = "false"
        snap["cilium"]["strictModeIngress"] = False
        snap["cilium"]["mtu"] = 1255  # wrong manual double-subtraction
        snap["nodes"]["flex"][0]["internalIPs"] = ["10.82.99.10"]  # outside flexNodeCIDRs
        snap["cniOwnership"]["serviceOwners"] = ["cilium-kube-proxy-replacement", "unbounded-net-kube-proxy"]

        result = flex.evaluate_status(valid_target(), snap)
        self.assertEqual(result["status"], "drifted")
        self.assertFalse(result["qualifiesExecution"])
        self.assertTrue(result["versionDrift"]["kubernetesMinorDrifted"])
        self.assertTrue(result["versionDrift"]["aksAutoUpgradeRisk"])
        self.assertTrue(result["versionDrift"]["ciliumDrifted"])
        self.assertTrue(result["versionDrift"]["aksFlexNodeDrifted"])
        self.assertTrue(result["versionDrift"]["csiDriverNfsDrifted"])
        self.assertTrue(result["versionDrift"]["managedIstioDrifted"])
        self.assertFalse(result["socketLB"]["compliant"])
        self.assertFalse(result["wireguardAndMTU"]["mtuMatchesUnderlay"])
        self.assertEqual(len(result["cidrDrift"]["unregisteredFlexNodeIPs"]), 1)
        self.assertFalse(result["ownership"]["compliant"])

    def test_cli_status_and_probe_via_snapshot_mock(self):
        snap = healthy_snapshot(profile="A", path_mtu=1500)
        with patch.object(flex, "read_json_file", return_value=snap):
            code_probe, out_probe = invoke_cli(["probe-environment", *target_argv(), "--snapshot-file", "in-memory.json"])
            code_status, out_status = invoke_cli(["status", *target_argv(), "--snapshot-file", "in-memory.json"])
        self.assertEqual(code_probe, 0)
        self.assertEqual(out_probe["status"], "passed")
        self.assertEqual(code_status, 0)
        self.assertEqual(out_status["status"], "healthy")


class ExampleAssetsTests(unittest.TestCase):
    def test_platform_v2_example_passes_validator(self):
        doc = flex.read_json_file(EXAMPLES_DIR / "platform-v2.json.example")
        summary = flex.validate_platform_v2_document(doc, reject_fabricated_pins=False, require_unavailable=True)
        self.assertTrue(summary["valid"])
        self.assertEqual(summary["poolCount"], 2)
        self.assertLessEqual(summary["objectCount"], flex.MAX_PLATFORM_OBJECTS)
        for pool in doc["pools"].values():
            self.assertFalse(pool["registration"]["Available"])
            self.assertFalse(pool["registration"]["Capabilities"]["skillsStorage"])
            self.assertFalse(pool["platform"]["adapter"]["qualified"])

    def test_example_yaml_files_parse_and_match_v1_invariants(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")

        yaml_files = sorted(EXAMPLES_DIR.glob("*.yaml"))
        self.assertEqual(
            [p.name for p in yaml_files],
            [
                "cilium-values.yaml",
                "csi-driver-nfs-values.yaml",
                "observability-values-overlay.yaml",
                "runtimeclasses.yaml",
                "sandbox-and-team.yaml",
            ],
        )

        cilium_vals = yaml.safe_load((EXAMPLES_DIR / "cilium-values.yaml").read_text(encoding="utf-8"))
        self.assertTrue(cilium_vals["socketLB"]["enabled"])
        self.assertTrue(cilium_vals["socketLB"]["hostNamespaceOnly"])
        self.assertTrue(cilium_vals["kubeProxyReplacement"])
        self.assertTrue(cilium_vals["encryption"]["strictMode"]["egress"]["enabled"])
        self.assertTrue(cilium_vals["encryption"]["strictMode"]["ingress"]["enabled"])
        self.assertEqual(cilium_vals["podAnnotations"]["adx-mon/scrape"], "true")
        self.assertEqual(cilium_vals["operator"]["replicas"], 2)

        csi_vals = yaml.safe_load((EXAMPLES_DIR / "csi-driver-nfs-values.yaml").read_text(encoding="utf-8"))
        self.assertEqual(csi_vals["controller"]["tolerations"], [])
        self.assertTrue(any(t["key"] == "cetirun.microsoft.com/flex" for t in csi_vals["node"]["tolerations"]))

        rc_docs = list(yaml.safe_load_all((EXAMPLES_DIR / "runtimeclasses.yaml").read_text(encoding="utf-8")))
        self.assertEqual(len(rc_docs), 2)
        for rc in rc_docs:
            self.assertEqual(rc["kind"], "RuntimeClass")
            self.assertIn("node-restriction.kubernetes.io/cetirun-pool", rc["scheduling"]["nodeSelector"])
            self.assertTrue(all(t["operator"] == "Equal" for t in rc["scheduling"]["tolerations"]))

        st_docs = list(yaml.safe_load_all((EXAMPLES_DIR / "sandbox-and-team.yaml").read_text(encoding="utf-8")))
        kinds = {d["kind"]: d for d in st_docs}
        self.assertEqual(kinds["Sandbox"]["spec"]["type"], "container")
        self.assertEqual(kinds["Sandbox"]["spec"]["pool"], "flex-site-a")
        self.assertEqual(kinds["Team"]["spec"]["skills"], [])

        obs_docs = list(yaml.safe_load_all((EXAMPLES_DIR / "observability-values-overlay.yaml").read_text(encoding="utf-8")))
        self.assertEqual(len(obs_docs), 2)
        self.assertIn("^cilium_unreachable_nodes$", obs_docs[0]["metrics"]["keep"])
        self.assertEqual(obs_docs[1]["kind"], "AlertRule")
        self.assertEqual(obs_docs[1]["apiVersion"], "adx-mon.azure.com/v1")


if __name__ == "__main__":
    unittest.main()
