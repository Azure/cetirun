# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Offline tests for scripts/flex-cilium.py and AKS Flex configuration examples."""

import contextlib
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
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
EXAMPLE_CIDR_RESTRICTED_WITNESS = "203.0.113.10:8080"
EXAMPLE_CIDR_OUTSIDE_WITNESS = "198.51.100.20:8080"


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


def healthy_snapshot(*, path_mtu=1500):
    return {
        "target": {
            "clusterId": EXAMPLE_CLUSTER_ID,
            "clusterUID": EXAMPLE_CLUSTER_UID,
        },
        "kubernetesVersion": "v1.37.1",
        "versions": {
            "aksFlexNode": "0.4.0",
            "aksFlexNodeByNode": {
                "flex-gw-a-01": "0.4.0",
                "flex-site-a-01": "0.4.0",
            },
            "unbounded": "0.27.0",
            "unboundedController": "0.27.0",
            "unboundedNode": "0.27.0",
            "unboundedRunningPods": {
                "unbounded-net-controller-0": {"node": "aks-system-0", "ready": True, "version": "0.27.0"},
                "unbounded-net-node-aks-0": {"node": "aks-system-0", "ready": True, "version": "0.27.0"},
                "unbounded-net-node-gw-0": {"node": "aks-extgw1-0", "ready": True, "version": "0.27.0"},
                "unbounded-net-node-gw-1": {"node": "aks-extgw1-1", "ready": True, "version": "0.27.0"},
                "unbounded-net-node-flex-gw-0": {"node": "flex-gw-a-01", "ready": True, "version": "0.27.0"},
                "unbounded-net-node-flex-0": {"node": "flex-site-a-01", "ready": True, "version": "0.27.0"},
            },
            "cilium": "1.20.5",
            "ciliumRunningPods": {
                "cilium-aks-0": {"node": "aks-system-0", "ready": True, "version": "1.20.5"},
                "cilium-gw-0": {"node": "aks-extgw1-0", "ready": True, "version": "1.20.5"},
                "cilium-gw-1": {"node": "aks-extgw1-1", "ready": True, "version": "1.20.5"},
                "cilium-flex-gw-0": {"node": "flex-gw-a-01", "ready": True, "version": "1.20.5"},
                "cilium-flex-0": {"node": "flex-site-a-01", "ready": True, "version": "1.20.5"},
            },
            "csiDriverNfs": "4.11.0",
            "csiDriverNfsController": "4.11.0",
            "csiDriverNfsNode": "4.11.0",
            "csiDriverNfsControllerRunningPods": {
                "csi-nfs-controller-0": {"node": "aks-system-0", "ready": True, "version": "4.11.0"},
            },
            "csiDriverNfsNodeRunningPods": {
                "csi-nfs-node-aks-0": {"node": "aks-system-0", "ready": True, "version": "4.11.0"},
                "csi-nfs-node-flex-0": {"node": "flex-site-a-01", "ready": True, "version": "4.11.0"},
            },
        },
        "aks": {
            "autoUpgradeChannel": "none",
            "networkPlugin": "none",
            "podCidr": "10.83.0.0/16",
            "serviceCidr": "10.84.0.0/16",
            "agentPools": [
                {"name": "system", "mode": "System", "localDNSMode": "Disabled"},
                {"name": "extgw1", "mode": "User", "localDNSMode": "Disabled"},
                {"name": "kata", "mode": "User", "localDNSMode": "Disabled"},
            ],
            "istio": {
                "enabled": True,
                "revisions": ["asm-1-31"],
                "proxyRedirectionMechanism": "InitContainers",
            },
        },
        "unbounded": {
            "installed": True,
            "version": "0.27.0",
            "controllerReady": True,
            "nodeDaemonSetReady": True,
            "manageSameSitePodRoutes": True,
            "sites": [
                {
                    "name": "cluster",
                    "manageCniPlugin": False,
                    "tunnelProtocol": "WireGuard",
                    "assignmentEnabled": True,
                    "nodeCidrs": ["10.81.0.0/16"],
                    "podCidrs": ["10.83.0.0/17"],
                    "localCidrs": [],
                },
                {
                    "name": "flex-site-a",
                    "manageCniPlugin": False,
                    "tunnelProtocol": "WireGuard",
                    "assignmentEnabled": True,
                    "nodeCidrs": ["10.82.1.0/24"],
                    "podCidrs": ["10.83.128.0/18"],
                    "localCidrs": ["10.82.1.6/32"],
                },
            ],
            "gatewayPools": [
                {
                    "name": "extgw1",
                    "type": "External",
                    "tunnelProtocol": "WireGuard",
                    "healthCheckEnabled": True,
                    "nodeSelector": {"net.unbounded-cloud.io/gateway": "aks-public"},
                    "routedCidrs": [],
                    "matchedNodes": ["aks-extgw1-0", "aks-extgw1-1"],
                    "publishedNodes": ["aks-extgw1-0", "aks-extgw1-1"],
                    "gatewayPoolNodes": ["aks-extgw1-0", "aks-extgw1-1"],
                    "publishedPorts": {"aks-extgw1-0": 51820, "aks-extgw1-1": 51821},
                    "readyNodeCount": 2,
                    "readyPublicIPNodeCount": 2,
                },
                {
                    "name": "flex-gw-site-a",
                    "type": "Internal",
                    "tunnelProtocol": "WireGuard",
                    "healthCheckEnabled": True,
                    "nodeSelector": {"node-restriction.kubernetes.io/unbounded-gateway-pool": "flex-gw-site-a"},
                    "routedCidrs": ["10.82.1.6/32"],
                    "matchedNodes": ["flex-gw-a-01"],
                    "publishedNodes": ["flex-gw-a-01"],
                    "gatewayPoolNodes": ["flex-gw-a-01"],
                    "publishedPorts": {"flex-gw-a-01": 51822},
                    "readyNodeCount": 1,
                    "readyPublicIPNodeCount": 0,
                },
            ],
            "siteGatewayPoolAssignments": [
                {
                    "name": "cluster-extgw1",
                    "enabled": True,
                    "sites": ["cluster"],
                    "gatewayPools": ["extgw1"],
                    "tunnelProtocol": "WireGuard",
                },
                {
                    "name": "flex-site-a-flex-gw",
                    "enabled": True,
                    "sites": ["flex-site-a"],
                    "gatewayPools": ["flex-gw-site-a"],
                    "tunnelProtocol": "WireGuard",
                },
            ],
            "gatewayPoolPeerings": [
                {
                    "name": "extgw1-flex-gw-site-a",
                    "enabled": True,
                    "gatewayPools": ["extgw1", "flex-gw-site-a"],
                    "tunnelProtocol": "WireGuard",
                    "healthCheckEnabled": True,
                },
            ],
            "missingPodCIDRNodes": [],
        },
        "cilium": {
            "version": "1.20.5",
            "ipamMode": "kubernetes",
            "routingMode": "native",
            "ipv4NativeRoutingCIDR": "10.83.0.0/16",
            "ipv4Masquerade": False,
            "devices": "eth+ en+ bond+",
            "bpfLbSock": "false",
            "bpfLbSockHostnsOnly": "false",
            "kubeProxyReplacement": False,
            "wireguardEnabled": False,
            "ipsecEnabled": False,
            "encryptNodeEnabled": False,
            "bpfMasquerade": False,
            "hostLegacyRouting": True,
            "autoDirectNodeRoutes": False,
            "operatorTolerations": [
                {"key": "CriticalAddonsOnly", "operator": "Exists"},
                {"key": "node.kubernetes.io/not-ready", "operator": "Exists", "effect": "NoSchedule"},
                {"key": "node.kubernetes.io/unreachable", "operator": "Exists", "effect": "NoSchedule"},
                {"key": "node.cilium.io/agent-not-ready", "operator": "Exists"},
            ],
            "operatorNodeSelector": {
                "kubernetes.io/os": "linux",
                "kubernetes.azure.com/mode": "system",
            },
            "mtu": 1420,
            "unreachableNodes": 0,
            "controllersFailing": 0,
            "bpfCoexistence": {
                "nodes": {
                    "aks-system-0": {"nodeDotOneReservedHost": True},
                    "aks-extgw1-0": {
                        "unboundedEncapIntact": True,
                        "ciliumAttachedToTunnelDevices": False,
                        "nodeDotOneReservedHost": True,
                        "ciliumVxlanPresent": False,
                    },
                    "aks-extgw1-1": {
                        "unboundedEncapIntact": True,
                        "ciliumAttachedToTunnelDevices": False,
                        "nodeDotOneReservedHost": True,
                        "ciliumVxlanPresent": False,
                    },
                },
            },
        },
        "firewall": {
            **{name: {"reachable": True} for name, _, _ in flex.REQUIRED_FIREWALL_PATHS},
            "aks-intra-site-wireguard-mesh": {
                "reachable": True,
                "sites": {"cluster": {"reachable": True, "returnReachable": True, "port": 51820}},
            },
            "flex-intra-site-wireguard-mesh": {
                "reachable": True,
                "sites": {"flex-site-a": {"reachable": True, "returnReachable": True, "port": 51820}},
            },
            "unbounded-tunnel-healthcheck": {
                "reachable": True,
                "sessions": [
                    {"role": "gateway-pool", "source": "aks-extgw1-0", "peer": "aks-extgw1-1", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "site-to-gateway", "source": "cluster", "peer": "aks-extgw1-0", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "site-to-gateway", "source": "cluster", "peer": "aks-extgw1-1", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "site-to-gateway", "source": "flex-site-a", "peer": "flex-gw-a-01", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "peering", "source": "flex-gw-a-01", "peer": "aks-extgw1-0", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "peering", "source": "flex-gw-a-01", "peer": "aks-extgw1-1", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "same-site", "site": "cluster", "source": "aks-extgw1-0", "peer": "aks-system-0", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "same-site", "site": "cluster", "source": "aks-extgw1-1", "peer": "aks-system-0", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "same-site", "site": "flex-site-a", "source": "flex-gw-a-01", "peer": "flex-site-a-01", "port": 9997, "reachable": True, "returnReachable": True},
                ],
            },
            "aks-internal-unbounded-wireguard": {
                "reachable": True,
                "gatewayPorts": {
                    "aks-extgw1-0": {"endpoint": "10.81.1.5:51820", "reachable": True, "returnReachable": True},
                    "aks-extgw1-1": {"endpoint": "10.81.1.6:51821", "reachable": True, "returnReachable": True},
                },
            },
            "flex-internal-unbounded-wireguard": {
                "reachable": True,
                "gatewayPorts": {
                    "flex-gw-a-01": {"endpoint": "10.82.1.4:51822", "reachable": True, "returnReachable": True},
                },
            },
            "flex-to-aks-unbounded-wireguard": {
                "reachable": True,
                "legs": [
                    {
                        "sourceSite": "flex-site-a",
                        "peerRole": "peering",
                        "sourcePeer": "flex-gw-a-01",
                        "node": "aks-extgw1-0",
                        "endpoint": "198.51.100.50:51822",
                        "reachable": True,
                    },
                    {
                        "sourceSite": "flex-site-a",
                        "peerRole": "peering",
                        "sourcePeer": "flex-gw-a-01",
                        "node": "aks-extgw1-1",
                        "endpoint": "198.51.100.51:51822",
                        "reachable": True,
                    },
                ],
            },
        },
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
            "kubeProxyReplacement": False,
            "serviceOwners": ["kube-proxy", "unbounded-net-kube-proxy"],
            "unboundedComponents": [
                "unbounded-net-controller",
                "unbounded-net-kube-proxy-flex-site-a",
                "unbounded-net-node",
            ],
            "aksServiceOwnerPresent": True,
            "flexServiceOwnerPresent": True,
            "kubeProxyReadyNodes": ["aks-extgw1-0", "aks-extgw1-1", "aks-system-0"],
            "kubeProxyScheduledNodes": ["aks-extgw1-0", "aks-extgw1-1", "aks-system-0"],
            "unboundedKubeProxyReadyNodes": ["flex-gw-a-01", "flex-site-a-01"],
            "unboundedKubeProxyScheduledNodes": ["flex-gw-a-01", "flex-site-a-01"],
        },
        "nodes": {
            "aks": [
                {
                    "name": "aks-system-0",
                    "labels": {"kubernetes.io/os": "linux", "kubernetes.azure.com/mode": "system", "kubernetes.azure.com/agentpool": "system"},
                    "taints": [{"key": "CriticalAddonsOnly", "value": "true", "effect": "NoSchedule"}],
                    "providerID": "azure:///subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Compute/virtualMachineScaleSets/aks-system/virtualMachines/0",
                    "podCIDR": "10.83.0.0/24",
                    "podAddresses": [{"namespace": "kube-system", "pod": "dns", "ip": "10.83.0.2"}],
                    "routerAddresses": ["10.83.0.1"],
                    "ready": True,
                    "internalIPs": ["10.81.1.4"],
                    "externalIPs": [],
                },
                {
                    "name": "aks-extgw1-0",
                    "labels": {
                        "kubernetes.io/os": "linux",
                        "kubernetes.azure.com/mode": "user",
                        "kubernetes.azure.com/agentpool": "extgw1",
                        "net.unbounded-cloud.io/gateway": "aks-public",
                    },
                    "taints": [{"key": "net.unbounded-cloud.io/gateway-node", "value": "true", "effect": "NoSchedule"}],
                    "providerID": "azure:///subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Compute/virtualMachineScaleSets/aks-extgw1/virtualMachines/0",
                    "podCIDR": "10.83.1.0/24",
                    "podAddresses": [],
                    "routerAddresses": ["10.83.1.1"],
                    "ready": True,
                    "internalIPs": ["10.81.1.5"],
                    "externalIPs": ["198.51.100.50"],
                },
                {
                    "name": "aks-extgw1-1",
                    "labels": {
                        "kubernetes.io/os": "linux",
                        "kubernetes.azure.com/mode": "user",
                        "kubernetes.azure.com/agentpool": "extgw1",
                        "net.unbounded-cloud.io/gateway": "aks-public",
                    },
                    "taints": [{"key": "net.unbounded-cloud.io/gateway-node", "value": "true", "effect": "NoSchedule"}],
                    "providerID": "azure:///subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Compute/virtualMachineScaleSets/aks-extgw1/virtualMachines/1",
                    "podCIDR": "10.83.2.0/24",
                    "podAddresses": [],
                    "routerAddresses": ["10.83.2.1"],
                    "ready": True,
                    "internalIPs": ["10.81.1.6"],
                    "externalIPs": ["198.51.100.51"],
                },
            ],
            "flexGateways": [
                {
                    "name": "flex-gw-a-01",
                    "labels": {
                        "kubernetes.io/os": "linux",
                        "node-restriction.kubernetes.io/unbounded-gateway-pool": "flex-gw-site-a",
                        "aks-flex-node.azure.com/version": "0.4.0",
                    },
                    "taints": [{"key": "net.unbounded-cloud.io/gateway-node", "value": "true", "effect": "NoSchedule"}],
                    "providerID": "",
                    "podCIDR": "10.83.128.0/24",
                    "podAddresses": [],
                    "routerAddresses": ["10.83.128.1"],
                    "ready": True,
                    "internalIPs": ["10.82.1.4"],
                    "externalIPs": [],
                },
            ],
            "flex": [
                {
                    "name": "flex-site-a-01",
                    "labels": {
                        "kubernetes.io/os": "linux",
                        "node-restriction.kubernetes.io/cetirun-pool": "flex-site-a",
                        "aks-flex-node.azure.com/version": "0.4.0",
                    },
                    "taints": [
                        {
                            "key": "cetirun.microsoft.com/flex",
                            "value": "flex-site-a",
                            "effect": "NoSchedule",
                        },
                    ],
                    "providerID": "",
                    "podCIDR": "10.83.129.0/24",
                    "podAddresses": [],
                    "routerAddresses": ["10.83.129.1"],
                    "ready": True,
                    "internalIPs": ["10.82.1.11"],
                    "externalIPs": [],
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
                "tolerations": [
                    {
                        "key": "cetirun.microsoft.com/flex",
                        "operator": "Equal",
                        "value": "flex-site-a",
                        "effect": "NoSchedule",
                    },
                ],
            },
        ],
        "flexHostReadiness": [
            {
                "node": "flex-gw-a-01",
                "kernelVersion": "7.0.0-1020-azure",
                "kernelModules": {mod: True for mod in flex.REQUIRED_KERNEL_MODULES},
                "iptablesMode": "nft",
                "iptablesNftNetAdminOnly": True,
                "unboundedEncapIntact": True,
                "ciliumAttachedToTunnelDevices": False,
                "nodeDotOneReservedHost": True,
                "ciliumVxlanPresent": False,
            },
            {
                "node": "flex-site-a-01",
                "kernelVersion": "7.0.0-1020-azure",
                "kernelModules": {mod: True for mod in flex.REQUIRED_KERNEL_MODULES},
                "iptablesMode": "nft",
                "iptablesNftNetAdminOnly": True,
                "unboundedEncapIntact": True,
                "ciliumAttachedToTunnelDevices": False,
                "nodeDotOneReservedHost": True,
                "ciliumVxlanPresent": False,
            },
        ],
        "csi": {
            "drivers": ["nfs.csi.k8s.io"],
            "nfsControllerOnFlex": False,
            "nfsControllerReadyOnSystem": True,
            "nfsControllerDefaultOnDelete": "delete",
            "nfsNodeReadyOnFlex": True,
            "expectedHomeStorageClassesByPool": {
                "flex-site-a": ["flex-nfs-site-a"],
            },
            "nfsStorageClasses": [
                {
                    "name": "flex-nfs-site-a",
                    "reclaimPolicy": "Delete",
                    "parameters": {
                        "server": "10.82.1.6",
                        "share": "/srv/nfs/site-a",
                        "subDir": "${pv.metadata.name}",
                        "onDelete": "delete",
                    },
                    "mountOptions": ["nfsvers=4.1", "hard", "timeo=600", "retrans=2"],
                },
            ],
        },
    }


def passing_governance_evidence(
    *,
    kata_pool_present=True,
    kata_runtime_class="kata-vm-isolation",
    kata_runtime_class_uid="live-rc-kata-1001",
    kata_runtime_handler="kata",
    kata_pool="kata-0",
    optional_statuses=None,
    runtime_class="flex-site-a",
    runtime_class_uid="live-rc-flex-site-a-1001",
    runtime_handler="runc",
    storage_class="flex-nfs-site-a",
    storage_class_uid="live-sc-flex-nfs-site-a-1001",
    storage_provisioner="nfs.csi.k8s.io",
    site_type="azure",
):
    optional_statuses = optional_statuses or {
        "blockedFQDNs": "not-run",
        "mutualTLS": "not-run",
        "homeAccessModes": "passed",
    }
    mandatory = {}
    for case_id in flex.mandatory_cases_for_cluster(kata_pool_present):
        entry = {
            "status": "passed",
            "witnessReachable": True,
            "reason": "verified",
            "delegatedTo": "scripts/sandbox-platform-qualify.py+scripts/native-network-check.py"
            if case_id == "default-deny-precedence-cidr-ports"
            else "flex-cilium-stage2-probe",
        }
        if case_id == "default-deny-precedence-cidr-ports":
            entry["subResults"] = {"portSmoke": "passed", "cidrVerify": "passed"}
            entry["cidrObservation"] = {
                "runtimeClassName": runtime_class,
                "flexNode": "flex-site-a-01",
                "restrictedWitness": EXAMPLE_CIDR_RESTRICTED_WITNESS,
                "outsideWitness": EXAMPLE_CIDR_OUTSIDE_WITNESS,
                "nonEndpointVerified": True,
                "cidrRestrictedWitnessReachable": True,
                "cidrOutsideWitnessReachable": True,
                "cidrOutsideBlockedBeforeOverlap": True,
                "cidrOverlapPolicyObserved": True,
                "cidrOutsideAllowed": True,
                "cidrRestrictedBlocked": True,
                "cidrDenyOverOverlappingAllow": True,
                "transportObservations": {
                    "restrictedWitness": {"transportReachable": True, "outcome": "connected"},
                    "outsideWitness": {"transportReachable": True, "outcome": "connected"},
                    "outsideBeforeOverlap": {"transportReachable": False, "outcome": "timeout"},
                    "restrictedBeforeOverlap": {"transportReachable": False, "outcome": "timeout"},
                    "outsideAllowedBefore": {"transportReachable": True, "outcome": "connected"},
                    "restrictedDuringOverlap": {"transportReachable": False, "outcome": "timeout"},
                    "outsideAllowedAfter": {"transportReachable": True, "outcome": "connected"},
                },
            }
        elif case_id == "node-host-metadata-management-denials":
            entry["siteControls"] = {
                "siteType": site_type,
                "managementTarget": "10.250.10.5:443",
                "azureFabric": "verified" if site_type == "azure" else "not-applicable",
                "metadataTarget": "not-configured",
            }
            host_obs = {
                "local-host": {
                    "witness": {"transportReachable": True, "outcome": "connected"},
                    "governed": {"transportReachable": False, "outcome": "timeout"},
                },
                "remote-node": {
                    "witness": {"transportReachable": True, "outcome": "connected"},
                    "governed": {"transportReachable": False, "outcome": "timeout"},
                },
                "management": {
                    "witness": {"transportReachable": True, "outcome": "connected"},
                    "governed": {"transportReachable": False, "outcome": "timeout"},
                },
            }
            if site_type == "azure":
                host_obs["imds"] = {
                    "witness": {"transportReachable": True, "httpResponded": True, "status": 200, "outcome": "http-response"},
                    "governed": {"transportReachable": False, "httpResponded": False, "outcome": "timeout"},
                }
                host_obs["wireserver"] = {
                    "witness": {"transportReachable": True, "outcome": "connected"},
                    "governed": {"transportReachable": False, "outcome": "timeout"},
                }
            entry["transportObservations"] = host_obs
        elif case_id == "coredns-only-dns-convergence":
            entry["dnsPeer"] = {
                "name": "kube-dns",
                "namespace": "kube-system",
                "uid": "live-kube-dns-svc-1001",
                "ips": ["10.84.0.10"],
                "podSelector": {"k8s-app": "kube-dns"},
            }
            entry["dnsBackendPorts"] = {
                "coreDns": {"udp": 53, "tcp": 53},
                "nonCoreDns": {"udp": 53, "tcp": 53},
            }
            entry["dnsObservations"] = {
                "witness": {
                    "udp": {"transportReachable": True, "validAnswer": True, "outcome": "valid-answer"},
                    "tcp": {"transportReachable": True, "validAnswer": True, "outcome": "valid-answer"},
                },
                "coreDns": {
                    "udp": {"transportReachable": True, "validAnswer": True, "outcome": "valid-answer"},
                    "tcp": {"transportReachable": True, "validAnswer": True, "outcome": "valid-answer"},
                },
                "nonCoreDns": {
                    "udp": {"transportReachable": False, "validAnswer": False, "outcome": "timeout"},
                    "tcp": {"transportReachable": False, "validAnswer": False, "outcome": "timeout"},
                },
            }
        elif case_id == "large-payload-mtu-wireguard-recovery":
            entry["subResults"] = {
                "largePayloadTransfer": "passed",
                "gatewayFailover": "passed",
                "daemonsetRestartCoexistence": "passed",
            }
        elif case_id == "pool-scoped-nfs-provisioning":
            entry["subResults"] = {"provisioning": "passed", "crossPoolIsolation": "passed"}
        elif case_id == "cross-tunnel-from-endpoints":
            entry["subResults"] = {"allowedControl": "passed", "deniedControl": "passed"}
            entry["placement"] = {"direction": "flex->aks", "aksNode": "aks-system-0", "flexNode": "flex-site-a-01"}
            entry["transportObservations"] = {
                "allowedControl": {"transportReachable": True, "httpResponded": True, "status": 200, "outcome": "http-response"},
                "deniedControl": {"transportReachable": False, "httpResponded": False, "outcome": "timeout"},
            }
        elif case_id == "copilot-proxy-aks-placement":
            entry["placement"] = {
                "readyProxyPods": ["cetirun/copilot-proxy-0"],
                "aksNodes": ["aks-system-0"],
            }
        elif case_id == "sidecar-strict-mtls-clusterip":
            entry["mtlsObservations"] = {
                "istioRevision": "asm-1-31",
                "peerAuthenticationStrict": True,
                "aksSidecarReady": True,
                "flexSidecarReady": True,
                "plaintextSidecarAbsent": True,
                "serviceClusterIP": "10.84.1.10",
                "servicePodIP": "10.83.1.10",
                "plaintextPodIP": "10.83.2.11",
                "meshControl": {
                    "transportReachable": True,
                    "httpResponded": True,
                    "status": 200,
                    "outcome": "http-response",
                },
                "plaintextControl": {
                    "dnsResolved": True,
                    "resolvedIP": "10.84.1.10",
                    "sourceIP": "10.83.2.11",
                    "sourcePort": 48291,
                    "transportConnected": True,
                    "httpResponded": False,
                    "meshRejected": False,
                    "outcome": "connection-reset-after-plaintext",
                },
                "endpointConfirmation": {
                    "enforcingPod": "aks-witness",
                    "enforcingContainer": "istio-proxy",
                    "logsAvailable": True,
                    "matched": True,
                    "confirmed": True,
                    "reason": "envoy-access-log-filter-chain-not-found",
                    "downstreamRemoteAddress": "10.83.2.11:48291",
                    "downstreamLocalAddress": "10.83.1.10:8080",
                    "responseCode": 0,
                    "responseFlags": "NR",
                    "responseCodeDetails": "filter_chain_not_found",
                    "connectionTerminationDetails": "-",
                },
            }
        elif case_id == "adx-mon-flex-mounts":
            entry["collectorMounts"] = {
                "flex-site-a-01": {
                    "pod": "cetirun-observability/cetirun-adx-mon-collector-flex-0",
                    "container": "collector",
                    "volumeName": "log",
                    "hostPath": "/var/log",
                    "mountPath": "/var/log",
                },
            }
        elif case_id == "kata-pod-connectivity":
            entry["subResults"] = {"flexToKata": "passed", "kataDns": "passed", "kataService": "passed"}
            entry["comparisonRuntimeClass"] = {
                "name": kata_runtime_class,
                "uid": kata_runtime_class_uid,
                "handler": kata_runtime_handler,
            }
            entry["placement"] = {
                "kataNode": "aks-kata-0",
                "kataPool": kata_pool,
                "kataPoolVerified": True,
                "flexNode": "flex-site-a-01",
            }
        mandatory[case_id] = entry

    optional = {}
    for cap_id in flex.OPTIONAL_CAPABILITY_PROBES:
        st = optional_statuses.get(cap_id, "not-run")
        opt_entry = {
            "status": st,
            "witnessReachable": st == "passed",
            "reason": st,
        }
        if st == "passed":
            if cap_id == "blockedFQDNs":
                opt_entry.update(blockedDenied=True, allowedReached=True)
            elif cap_id == "mutualTLS":
                opt_entry.update(strictVerified=True, plaintextRejected=True)
            elif cap_id == "homeAccessModes":
                opt_entry["testedAccessModes"] = ["ReadWriteOncePod", "ReadWriteOnce"]
        optional[cap_id] = opt_entry

    smoke_checks = {k: True for k in flex.REQUIRED_SMOKE_NETWORK_CHECKS}
    tested_target = {
        "clusterUID": EXAMPLE_CLUSTER_UID,
        "siteType": site_type,
        "runtimeClassName": runtime_class,
        "runtimeClassUID": runtime_class_uid,
        "runtimeHandler": runtime_handler,
        "storageClassName": storage_class,
        "storageClassUID": storage_class_uid,
        "storageProvisioner": storage_provisioner,
    }
    if kata_pool_present:
        tested_target.update({
            "kataRuntimeClassName": kata_runtime_class,
            "kataRuntimeClassUID": kata_runtime_class_uid,
            "kataRuntimeHandler": kata_runtime_handler,
        })
    return {
        "clusterUID": EXAMPLE_CLUSTER_UID,
        "siteType": site_type,
        "testedTarget": tested_target,
        "delegatedReceipts": {
            "preflight": {"status": "completed", "qualifiesExecution": False},
            "network-smoke-tcp": {
                "status": "completed",
                "qualifiesExecution": False,
                "clusterUID": EXAMPLE_CLUSTER_UID,
                "networkProtocol": "TCP",
                "runtimeClass": runtime_class,
                "runtimeClassUID": runtime_class_uid,
                "testNamespace": "cetirun-sandbox-probe-tcp1111",
                "cleanupComplete": True,
                "networkChecks": dict(smoke_checks),
            },
            "network-smoke-udp": {
                "status": "completed",
                "qualifiesExecution": False,
                "clusterUID": EXAMPLE_CLUSTER_UID,
                "networkProtocol": "UDP",
                "runtimeClass": runtime_class,
                "runtimeClassUID": runtime_class_uid,
                "testNamespace": "cetirun-sandbox-probe-udp2222",
                "cleanupComplete": True,
                "networkChecks": dict(smoke_checks),
            },
            "verify": {"status": "verified", "checks": 32, "qualifiesExecution": False},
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
        az_cmd = runner.az_command(
            target,
            ["aks", "show", "--resource-group", target["resourceGroup"], "--name", target["clusterName"]],
        )
        self.assertIn("--subscription", az_cmd)
        self.assertIn(EXAMPLE_SUBSCRIPTION, az_cmd)
        self.assertNotIn("--ids", az_cmd)

        secret_stderr = "Bearer synthetic-secret-token-must-not-echo"
        fake_proc = subprocess.CompletedProcess(cmd, 1, "", secret_stderr)
        secret_runner = flex.ExplicitTargetRunner(subprocess_run=lambda *a, **kw: fake_proc)
        with self.assertRaises(flex.FlexCiliumError) as raised:
            secret_runner.run_command(cmd)
        self.assertNotIn(secret_stderr, str(raised.exception))


class ProbeEnvironmentTests(unittest.TestCase):
    def test_probe_environment_unbounded_cilium_passes_with_pinned_1420_mtu(self):
        result = flex.evaluate_probe_environment(valid_target(), healthy_snapshot(path_mtu=1500))
        self.assertEqual(result["status"], "passed", result)
        self.assertFalse(result["qualifiesExecution"])
        self.assertTrue(result["readOnly"])
        self.assertEqual(result["networkArchitecture"], "unbounded-cilium-native")
        self.assertEqual(result["recommendedCiliumMTU"], 1420)
        self.assertTrue(result["supportedInV1"])

    def test_probe_environment_rejects_pure_cilium_without_unbounded_net(self):
        snap = healthy_snapshot()
        snap["unbounded"]["installed"] = False
        result = flex.evaluate_probe_environment(valid_target(), snap)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["networkArchitecture"])
        self.assertIsNone(result["recommendedCiliumMTU"])
        self.assertFalse(result["supportedInV1"])
        unb_check = next(c for c in result["checks"] if c["check"] == "unbounded-underlay")
        self.assertEqual(unb_check["status"], "failed")
        self.assertEqual(unb_check["reason"], "pure-cilium-without-unbounded-net-unsupported-in-v1")

    def test_probe_environment_rejects_single_gateway_overlapping_assignment_and_bootstrap_drift(self):
        # < 2 Ready public-IP External GatewayPool nodes
        snap_single_gw = healthy_snapshot()
        snap_single_gw["unbounded"]["gatewayPools"][0]["readyPublicIPNodeCount"] = 1
        res_single = flex.evaluate_probe_environment(valid_target(), snap_single_gw)
        self.assertEqual(res_single["status"], "failed")
        chk_single = next(c for c in res_single["checks"] if c["check"] == "unbounded-underlay")
        self.assertIn("requires-at-least-2-ready-public-ip-nodes", chk_single["reason"])

        # Overlapping direct flex-site-a -> extgw1 assignment alongside active flex-gw GatewayPoolPeering
        snap_overlap = healthy_snapshot()
        snap_overlap["unbounded"]["siteGatewayPoolAssignments"].append({
            "name": "stale-direct-flex-site-a-extgw1",
            "enabled": True,
            "sites": ["flex-site-a"],
            "gatewayPools": ["extgw1"],
        })
        res_overlap = flex.evaluate_probe_environment(valid_target(), snap_overlap)
        self.assertEqual(res_overlap["status"], "failed")
        chk_overlap = next(c for c in res_overlap["checks"] if c["check"] == "unbounded-underlay")
        self.assertIn("overlapping-site-gateway-pool-assignment:flex-site-a", chk_overlap["reason"])

        # AKS patch exceeding installed Unbounded v0.27.0 bootstrap artifacts (max 1.37.1)
        snap_patch = healthy_snapshot()
        snap_patch["kubernetesVersion"] = "v1.37.2"
        res_patch = flex.evaluate_probe_environment(valid_target(), snap_patch)
        self.assertEqual(res_patch["status"], "failed")
        chk_patch = next(c for c in res_patch["checks"] if c["check"] == "unbounded-underlay")
        self.assertIn("aks-patch-exceeds-unbounded-bootstrap-artifacts", chk_patch["reason"])

    def test_probe_environment_cluster_uid_mismatch_fails_closed_immediately(self):
        snap = healthy_snapshot()
        snap["target"]["clusterUID"] = "different-cluster-uid"
        result = flex.evaluate_probe_environment(valid_target(), snap)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["checks"]), 1)
        self.assertEqual(result["checks"][0]["reason"], "cluster-uid-mismatch")

    def test_probe_environment_rejects_unset_devices_bpf_displacement_and_missing_bootstrap_tolerations(self):
        for bad_devices in ("", None, "*", "{eth+,unbounded+}", "{eth+,wg+}"):
            with self.subTest(devices=bad_devices):
                snap = healthy_snapshot()
                snap["cilium"]["devices"] = bad_devices
                result = flex.evaluate_probe_environment(valid_target(), snap)
                self.assertEqual(result["status"], "failed")
                check = next(c for c in result["checks"] if c["check"] == "cilium-coexistence")
                self.assertEqual(check["status"], "failed")

        snap_bpf = healthy_snapshot()
        snap_bpf["flexHostReadiness"][0]["unboundedEncapIntact"] = False
        res_bpf = flex.evaluate_probe_environment(valid_target(), snap_bpf)
        self.assertEqual(res_bpf["status"], "failed")
        self.assertIn(
            "bpf-displacement-on-unbounded0",
            next(c for c in res_bpf["checks"] if c["check"] == "cilium-coexistence")["reason"],
        )

        snap_dot1 = healthy_snapshot()
        snap_dot1["flexHostReadiness"][0]["nodeDotOneReservedHost"] = False
        res_dot1 = flex.evaluate_probe_environment(valid_target(), snap_dot1)
        self.assertEqual(res_dot1["status"], "failed")
        self.assertIn(
            "node-dot-one-not-reserved-host",
            next(c for c in res_dot1["checks"] if c["check"] == "cilium-coexistence")["reason"],
        )

        snap_tol = healthy_snapshot()
        snap_tol["cilium"]["operatorTolerations"] = [{"key": "CriticalAddonsOnly", "operator": "Exists"}]
        res_tol = flex.evaluate_probe_environment(valid_target(), snap_tol)
        self.assertEqual(res_tol["status"], "failed")
        self.assertIn(
            "cilium-operator-missing-bootstrap-toleration",
            next(c for c in res_tol["checks"] if c["check"] == "cilium-coexistence")["reason"],
        )

    def test_probe_environment_rejects_socket_lb_not_false_or_cluster_pool_or_bad_mtu(self):
        for value in (None, "", "true", True):
            with self.subTest(bpfLbSock=value):
                snap = healthy_snapshot()
                snap["cilium"]["bpfLbSock"] = value
                result = flex.evaluate_probe_environment(valid_target(), snap)
                self.assertEqual(result["status"], "failed")
                check = next(c for c in result["checks"] if c["check"] == "cilium-coexistence")
                self.assertIn("cilium-socket-lb-must-be-false", check["reason"])

        snap_ipam = healthy_snapshot()
        snap_ipam["cilium"]["ipamMode"] = "cluster-pool"
        res_ipam = flex.evaluate_probe_environment(valid_target(), snap_ipam)
        self.assertEqual(res_ipam["status"], "failed")
        self.assertIn(
            "cilium-ipam-mode-must-be-kubernetes",
            next(c for c in res_ipam["checks"] if c["check"] == "cilium-coexistence")["reason"],
        )

        snap_mtu = healthy_snapshot(path_mtu=1340)
        res_mtu = flex.evaluate_probe_environment(valid_target(), snap_mtu)
        self.assertEqual(res_mtu["status"], "failed")
        self.assertIn(
            "underlay-path-mtu-below-1360-or-missing",
            next(c for c in res_mtu["checks"] if c["check"] == "cilium-coexistence")["reason"],
        )

    def test_probe_environment_rejects_istio_cni_chaining_localdns_old_k8s_and_non_none_autoupgrade(self):
        cases = [
            ("cni-chaining", lambda s: s["aks"]["istio"].update(proxyRedirectionMechanism="CNIChaining"), "aks-managed-istio"),
            ("localdns", lambda s: s["aks"]["agentPools"][0].update(localDNSMode="Required"), "aks-localdns-disabled"),
            ("old-k8s", lambda s: s.update(kubernetesVersion="v1.36.9"), "kubernetes-version"),
            ("patch-upgrade-rejected", lambda s: s["aks"].update(autoUpgradeChannel="patch"), "aks-auto-upgrade-channel"),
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
            network_check_results=[
                "/example/private/control-before.json",
                "/example/private/cidr.json",
                "/example/private/ports.json",
                "/example/private/control-after.json",
            ],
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
        self.assertIn("--server-system-pool", purposes["network-smoke-tcp"])
        self.assertIn("--server-system-pool", purposes["network-smoke-udp"])
        self.assertIn("UDP", purposes["network-smoke-udp"])
        self.assertTrue(purposes["verify"][2].endswith("scripts/native-network-check.py"))
        self.assertEqual(purposes["verify"].count("--result"), 4)

    def test_live_delegated_runner_never_passes_when_mandatory_cases_not_run(self):
        runner, _, _ = _make_healthy_live_runner()
        # Without --probe-image, only preflight and read-only cluster checks execute;
        # active mandatory baseline cases remain not-run, so overall status must stay blocked.
        report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=None,
            runner=runner,
            poll_interval=0.0,
        )
        self.assertEqual(report["status"], "blocked")
        self.assertFalse(report["qualifiesExecution"])
        self.assertFalse(report["cleanup"]["complete"])
        self.assertEqual(report["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]["status"], "not-run")
        self.assertEqual(report["mandatoryBaseline"]["pool-scoped-nfs-provisioning"]["status"], "not-run")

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
        self.assertNotIn("allowedTeams", pool)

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
        result = flex.evaluate_status(valid_target(), healthy_snapshot(path_mtu=1500))
        self.assertEqual(result["status"], "healthy", result)
        self.assertIsNone(result["wireguardAndMTU"]["unreachableHealthEndpoints"])
        self.assertTrue(result["readOnly"])
        self.assertFalse(result["qualifiesExecution"])
        self.assertEqual(result["findings"], [])
        self.assertTrue(result["unboundedGatewayHA"]["compliant"])
        self.assertTrue(result["bpfCoexistence"]["compliant"])
        self.assertTrue(result["socketLB"]["compliant"])

    def test_status_rejects_invalid_health_endpoint_counts_in_snapshots(self):
        for value in (None, False, -1, "0", 0.5):
            with self.subTest(value=value):
                snap = healthy_snapshot()
                snap["cilium"]["unreachableHealthEndpoints"] = value
                result = flex.evaluate_status(valid_target(), snap)
                self.assertEqual(result["status"], "drifted")
                self.assertIsNone(result["wireguardAndMTU"]["unreachableHealthEndpoints"])
                self.assertEqual([f["reason"] for f in result["findings"]], ["cilium-unreachable-health-endpoints-invalid"])

    def test_status_detects_unbounded_gateway_bpf_socketlb_cidr_and_ownership_drift(self):
        snap = healthy_snapshot(path_mtu=1500)
        snap["kubernetesVersion"] = "v1.38.0"
        snap["aks"]["autoUpgradeChannel"] = "patch"
        snap["versions"]["unbounded"] = "0.26.0"
        snap["versions"]["cilium"] = "1.19.4"
        snap["versions"]["aksFlexNode"] = "0.3.9"
        snap["versions"]["csiDriverNfs"] = "4.9.0"
        snap["aks"]["istio"]["proxyRedirectionMechanism"] = "CNIChaining"
        snap["cilium"]["bpfLbSock"] = "true"
        snap["cilium"]["devices"] = ""
        snap["flexHostReadiness"][0]["unboundedEncapIntact"] = False
        snap["unbounded"]["gatewayPools"][0]["readyPublicIPNodeCount"] = 1
        snap["cilium"]["mtu"] = 1255
        snap["nodes"]["flex"][0]["internalIPs"] = ["10.82.99.10"]  # outside flexNodeCIDRs
        snap["cniOwnership"]["kubeProxyReplacement"] = True
        snap["cniOwnership"]["serviceOwners"] = ["cilium-kube-proxy-replacement", "unbounded-net-kube-proxy"]

        result = flex.evaluate_status(valid_target(), snap)
        self.assertEqual(result["status"], "drifted")
        self.assertFalse(result["qualifiesExecution"])
        self.assertTrue(result["versionDrift"]["kubernetesMinorDrifted"])
        self.assertTrue(result["versionDrift"]["aksAutoUpgradeRisk"])
        self.assertTrue(result["versionDrift"]["unboundedDrifted"])
        self.assertTrue(result["versionDrift"]["ciliumDrifted"])
        self.assertTrue(result["versionDrift"]["aksFlexNodeDrifted"])
        self.assertTrue(result["versionDrift"]["csiDriverNfsDrifted"])
        self.assertTrue(result["versionDrift"]["managedIstioDrifted"])
        self.assertFalse(result["socketLB"]["compliant"])
        self.assertFalse(result["unboundedGatewayHA"]["compliant"])
        self.assertFalse(result["bpfCoexistence"]["compliant"])
        self.assertFalse(result["wireguardAndMTU"]["mtuCompliant"])
        self.assertEqual(len(result["cidrDrift"]["unregisteredFlexNodeIPs"]), 1)
        self.assertFalse(result["ownership"]["compliant"])

    def test_cli_status_and_probe_via_snapshot_mock(self):
        snap = healthy_snapshot(path_mtu=1500)
        with patch.object(flex, "read_json_file", return_value=snap):
            code_probe, out_probe = invoke_cli(["probe-environment", *target_argv(), "--snapshot-file", "in-memory.json"])
            code_status, out_status = invoke_cli(["status", *target_argv(), "--snapshot-file", "in-memory.json"])
        self.assertEqual(code_probe, 0, out_probe)
        self.assertEqual(out_probe["status"], "passed")
        self.assertEqual(code_status, 0, out_status)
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
            ingress_ports = [p["port"] for p in pool["platform"]["topology"]["ingress"][0]["ports"]]
            self.assertEqual(ingress_ports, [18789, 7681, 8642, 9120])

    def test_platform_v2_validator_supports_default_registration_allowed_storage_classes(self):
        doc = copy.deepcopy(flex.read_json_file(EXAMPLES_DIR / "platform-v2.json.example"))
        doc["runtimeClasses"]["kata-vm-isolation"] = {"UID": "00000000-0000-0000-0000-000000000099", "Handler": "kata"}
        doc["storageClasses"]["managed-csi"] = {"UID": "00000000-0000-0000-0000-000000000098", "Provisioner": "disk.csi.azure.com"}
        kata_plat = copy.deepcopy(next(iter(doc["pools"].values()))["platform"])
        doc["registrations"]["kata"] = {
            "Capabilities": {
                "profile": "native-single-start",
                "runtimeClassName": "kata-vm-isolation",
                "revision": "rev",
                "hostResourceLimits": True,
                "readOnlyRootFilesystem": True,
                "homeAccessModes": ["ReadWriteOncePod"],
                "ipFamilies": ["IPv4"],
                "protocols": ["TCP", "UDP"],
                "guestExternalNetwork": True,
                "denyPrecedence": True,
                "nodeTraffic": True,
                "dnsIPRestrictions": True,
                "authenticatedIngress": True,
                "disabledIngress": True,
            },
            "Available": False,
            "allowedHomeStorageClasses": ["managed-csi"],
        }
        doc["platforms"]["kata"] = kata_plat
        summary = flex.validate_platform_v2_document(doc, reject_fabricated_pins=False, require_unavailable=True)
        self.assertTrue(summary["valid"])

        _, sc_targets = flex.collect_pin_targets({"registrations": doc["registrations"], "pools": {}})
        self.assertEqual(sc_targets, ["managed-csi"])

        bad_empty = copy.deepcopy(doc)
        bad_empty["registrations"]["kata"]["allowedHomeStorageClasses"] = []
        with self.assertRaisesRegex(flex.FlexCiliumError, "registration-allowedHomeStorageClasses-must-be-unique-nonempty"):
            flex.validate_platform_v2_document(bad_empty, reject_fabricated_pins=False, require_unavailable=True)

        bad_unpinned = copy.deepcopy(doc)
        bad_unpinned["registrations"]["kata"]["allowedHomeStorageClasses"] = ["missing-sc"]
        with self.assertRaisesRegex(flex.FlexCiliumError, "registration-storage-class-not-pinned"):
            flex.validate_platform_v2_document(bad_unpinned, reject_fabricated_pins=False, require_unavailable=True)

        bad_nested = copy.deepcopy(doc)
        first_pool = next(iter(bad_nested["pools"]))
        bad_nested["pools"][first_pool]["registration"]["allowedHomeStorageClasses"] = ["managed-csi"]
        with self.assertRaisesRegex(flex.FlexCiliumError, "registration-requires-exact-Capabilities-and-Available"):
            flex.validate_platform_v2_document(bad_nested, reject_fabricated_pins=False, require_unavailable=True)

    def test_example_yaml_files_parse_and_match_v1_invariants(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        import shutil
        import tomllib

        yaml_files = sorted(EXAMPLES_DIR.glob("*.yaml"))
        self.assertEqual(
            [p.name for p in yaml_files],
            [
                "cilium-values.yaml",
                "csi-driver-nfs-values.yaml",
                "nfs-storageclasses.yaml",
                "observability-alert-rule.yaml",
                "observability-values-overlay.yaml",
                "runtimeclasses.yaml",
                "sandbox-and-team.yaml",
                "unbounded-net.yaml",
            ],
        )

        # 1. Cilium values for Unbounded-Net single-layer WireGuard (kubernetes IPAM, native routing, no KPR, no socketLB, no Cilium WG)
        cilium_vals = yaml.safe_load((EXAMPLES_DIR / "cilium-values.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cilium_vals["ipam"]["mode"], "kubernetes")
        self.assertNotIn("operator", cilium_vals["ipam"])
        self.assertEqual(cilium_vals["routingMode"], "native")
        self.assertNotIn("tunnelProtocol", cilium_vals)
        self.assertEqual(cilium_vals["ipv4NativeRoutingCIDR"], "10.83.0.0/16")
        self.assertIs(cilium_vals["enableIPv4Masquerade"], False)
        native_routing_net = ipaddress.IPv4Network(cilium_vals["ipv4NativeRoutingCIDR"])
        self.assertIsInstance(cilium_vals["devices"], list)
        self.assertEqual(cilium_vals["devices"], ["eth+", "en+", "bond+"])
        # Cilium 1.20.5 templates/cilium-configmap.yaml joins slice .Values.devices with spaces
        # and cell/config.go splits on whitespace/commas without stripping braces.
        rendered_cm_devices = " ".join(cilium_vals["devices"])
        decoded_devices = [tok for tok in re.split(r"[\s,]+", rendered_cm_devices) if tok]
        self.assertEqual(decoded_devices, ["eth+", "en+", "bond+"])
        self.assertTrue(all("{" not in tok and "}" not in tok for tok in decoded_devices))
        if shutil.which("helm"):
            with tempfile.TemporaryDirectory() as chart_dir:
                chart_path = Path(chart_dir)
                (chart_path / "templates").mkdir(parents=True, exist_ok=True)
                (chart_path / "Chart.yaml").write_text(
                    "apiVersion: v2\nname: cilium-cm-stub\nversion: 1.20.5\n",
                    encoding="utf-8",
                )
                (chart_path / "templates" / "cilium-configmap.yaml").write_text(
                    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cilium-config\ndata:\n"
                    "  routing-mode: {{ .Values.routingMode | quote }}\n"
                    "  ipv4-native-routing-cidr: {{ .Values.ipv4NativeRoutingCIDR | quote }}\n"
                    "  enable-ipv4-masquerade: {{ .Values.enableIPv4Masquerade | quote }}\n"
                    '  {{- if kindIs "slice" .Values.devices }}\n'
                    '  devices: {{ join " " .Values.devices | quote }}\n'
                    "  {{- else if .Values.devices }}\n"
                    "  devices: {{ .Values.devices | quote }}\n"
                    "  {{- end }}\n",
                    encoding="utf-8",
                )
                helm_cm = subprocess.run(
                    [
                        "helm",
                        "template",
                        "cilium",
                        str(chart_path),
                        "-f",
                        str(EXAMPLES_DIR / "cilium-values.yaml"),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(helm_cm.returncode, 0, helm_cm.stderr)
                cm_doc = yaml.safe_load(helm_cm.stdout)
                self.assertEqual(cm_doc["data"]["routing-mode"], "native")
                self.assertEqual(cm_doc["data"]["ipv4-native-routing-cidr"], "10.83.0.0/16")
                self.assertEqual(cm_doc["data"]["enable-ipv4-masquerade"], "false")
                self.assertEqual(cm_doc["data"]["devices"], "eth+ en+ bond+")
        self.assertIs(cilium_vals["kubeProxyReplacement"], False)
        self.assertIs(cilium_vals["socketLB"]["enabled"], False)
        self.assertIs(cilium_vals["encryption"]["enabled"], False)
        self.assertIs(cilium_vals["bpf"]["masquerade"], False)
        self.assertIs(cilium_vals["bpf"]["hostLegacyRouting"], True)
        self.assertIs(cilium_vals["autoDirectNodeRoutes"], False)
        self.assertIs(cilium_vals["directRoutingSkipUnreachable"], False)
        self.assertEqual(cilium_vals["MTU"], 1420)
        self.assertIs(cilium_vals["cni"]["exclusive"], False)
        self.assertEqual(cilium_vals["podAnnotations"]["adx-mon/scrape"], "true")
        self.assertEqual(cilium_vals["operator"]["replicas"], 2)
        self.assertEqual(cilium_vals["operator"]["nodeSelector"]["kubernetes.azure.com/mode"], "system")
        cilium_op_tols = {t["key"]: t for t in cilium_vals["operator"]["tolerations"]}
        for required_key in (
            "CriticalAddonsOnly",
            "node.kubernetes.io/not-ready",
            "node.kubernetes.io/unreachable",
            "node.cilium.io/agent-not-ready",
        ):
            self.assertIn(required_key, cilium_op_tols)
        for no_schedule_key in (
            "node.kubernetes.io/not-ready",
            "node.kubernetes.io/unreachable",
        ):
            self.assertEqual(cilium_op_tols[no_schedule_key].get("effect"), "NoSchedule")
        self.assertNotIn("cetirun.microsoft.com/flex", cilium_op_tols)

        # 2. Unbounded-Net manifests (Site, External/Internal GatewayPools, assignments, peerings)
        unbounded_docs = [
            d for d in yaml.safe_load_all((EXAMPLES_DIR / "unbounded-net.yaml").read_text(encoding="utf-8")) if d
        ]
        sites = {d["metadata"]["name"]: d for d in unbounded_docs if d["kind"] == "Site"}
        gw_pools = {d["metadata"]["name"]: d for d in unbounded_docs if d["kind"] == "GatewayPool"}
        assignments = [d for d in unbounded_docs if d["kind"] == "SiteGatewayPoolAssignment"]
        peerings = [d for d in unbounded_docs if d["kind"] == "GatewayPoolPeering"]
        self.assertEqual(set(sites), {"cluster", "flex-site-a", "flex-site-b"})
        for site_doc in sites.values():
            self.assertEqual(site_doc["apiVersion"], "unbounded-cloud.io/v1alpha3")
            self.assertIs(site_doc["spec"]["manageCniPlugin"], False)
            self.assertEqual(site_doc["spec"]["tunnelProtocol"], "WireGuard")
            self.assertTrue(all(a["assignmentEnabled"] is True for a in site_doc["spec"]["podCidrAssignments"]))
            for pca in site_doc["spec"]["podCidrAssignments"]:
                for block in pca["cidrBlocks"]:
                    self.assertTrue(ipaddress.IPv4Network(block).subnet_of(native_routing_net))
        self.assertEqual(gw_pools["extgw1"]["spec"]["type"], "External")
        self.assertEqual(gw_pools["extgw1"]["spec"]["tunnelProtocol"], "WireGuard")
        self.assertIs(gw_pools["extgw1"]["spec"]["healthCheckSettings"]["enabled"], True)
        self.assertTrue(all(a["spec"].get("tunnelProtocol") == "WireGuard" for a in assignments))
        for site_suffix in ("site-a", "site-b"):
            gw_name = f"flex-gw-{site_suffix}"
            site_name = f"flex-{site_suffix}"
            self.assertEqual(gw_pools[gw_name]["spec"]["type"], "Internal")
            self.assertEqual(gw_pools[gw_name]["spec"]["tunnelProtocol"], "WireGuard")
            self.assertIs(gw_pools[gw_name]["spec"]["healthCheckSettings"]["enabled"], True)
            gw_sel = gw_pools[gw_name]["spec"]["nodeSelector"]
            self.assertEqual(gw_sel, {"node-restriction.kubernetes.io/unbounded-gateway-pool": gw_name})
            routed = set(gw_pools[gw_name]["spec"]["routedCidrs"])
            self.assertTrue(routed)
            self.assertTrue(routed.issubset(set(sites[site_name]["spec"]["localCidrs"])))
            site_assigned_gws = {
                gp
                for a in assignments
                if a["spec"].get("enabled") is True and site_name in a["spec"].get("sites", [])
                for gp in a["spec"].get("gatewayPools", [])
            }
            self.assertEqual(site_assigned_gws, {gw_name})
            self.assertTrue(
                any(
                    p["spec"].get("enabled") is True and set(p["spec"].get("gatewayPools", [])) == {"extgw1", gw_name}
                    for p in peerings
                )
            )

        # 3. csi-driver-nfs values, RuntimeClasses, Sandbox/AgentPolicy/Team
        csi_vals = yaml.safe_load((EXAMPLES_DIR / "csi-driver-nfs-values.yaml").read_text(encoding="utf-8"))
        self.assertEqual(csi_vals["controller"]["nodeSelector"]["kubernetes.azure.com/mode"], "system")
        self.assertTrue(any(t["key"] == "CriticalAddonsOnly" for t in csi_vals["controller"]["tolerations"]))
        self.assertFalse(any(t["key"] == "cetirun.microsoft.com/flex" for t in csi_vals["controller"]["tolerations"]))
        self.assertTrue(any(t["key"] == "cetirun.microsoft.com/flex" for t in csi_vals["node"]["tolerations"]))
        controller = csi_vals["controller"]
        affinity = controller.get("affinity", {})
        required = "requiredDuringSchedulingIgnoredDuringExecution"
        # The pinned chart omits the entire affinity block without nodeSelectorTerms.
        self.assertTrue(affinity.get("nodeAffinity", {}).get(required, {}).get("nodeSelectorTerms"))
        self.assertIn({
            "topologyKey": "kubernetes.io/hostname",
            "labelSelector": {"matchLabels": {"app": controller.get("name", "csi-nfs-controller")}},
        }, affinity.get("podAntiAffinity", {}).get(required, []))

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
        self.assertEqual(kinds["Sandbox"]["spec"]["storage"]["home"]["accessMode"], "ReadWriteOnce")
        self.assertEqual(kinds["Team"]["spec"]["skills"], [])

        # 3b. Per-pool NFS StorageClass manifests + /etc/exports ACL template
        sc_docs = [
            d for d in yaml.safe_load_all((EXAMPLES_DIR / "nfs-storageclasses.yaml").read_text(encoding="utf-8")) if d
        ]
        self.assertEqual([d["metadata"]["name"] for d in sc_docs], ["flex-nfs-site-a", "flex-nfs-site-b"])
        all_routed = {
            c
            for gp in gw_pools.values()
            if gp["spec"]["type"] == "Internal"
            for c in gp["spec"].get("routedCidrs", [])
        }
        all_local = {c for s in sites.values() for c in s["spec"].get("localCidrs", [])}
        for sc_doc in sc_docs:
            self.assertEqual(sc_doc["kind"], "StorageClass")
            self.assertEqual(sc_doc["provisioner"], "nfs.csi.k8s.io")
            self.assertEqual(sc_doc["reclaimPolicy"], "Delete")
            self.assertEqual(sc_doc["parameters"]["onDelete"], "delete")
            self.assertEqual(sc_doc["parameters"]["subDir"], "${pv.metadata.name}")
            self.assertEqual(sc_doc["mountOptions"], ["nfsvers=4.1", "hard", "timeo=600", "retrans=2"])
            server_cidr = f"{sc_doc['parameters']['server']}/32"
            self.assertIn(server_cidr, all_routed)
            self.assertIn(server_cidr, all_local)

        exports_txt = (EXAMPLES_DIR / "nfs-exports.example").read_text(encoding="utf-8")
        export_lines = [ln.strip() for ln in exports_txt.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        self.assertEqual(len(export_lines), 2)
        for ln in export_lines:
            self.assertIn("no_root_squash", ln)
            self.assertNotIn("(insecure", ln)
            self.assertNotIn(",insecure", ln)
        self.assertIn("/srv/nfs/site-a 10.82.1.11/32(", export_lines[0])
        self.assertIn("10.82.1.4/32(", export_lines[0])
        self.assertNotIn("10.82.2.11", export_lines[0])
        self.assertIn("/srv/nfs/site-b 10.82.2.11/32(", export_lines[1])
        self.assertIn("10.82.2.4/32(", export_lines[1])
        self.assertNotIn("10.82.1.11", export_lines[1])

        # 4. cetirun-observability values overlay + Helm template validation
        obs_chart = REPO_ROOT / "app" / "cetirun-observability" / "chart"
        chart_defaults = yaml.safe_load((obs_chart / "values.yaml").read_text(encoding="utf-8"))
        obs_overlay = yaml.safe_load((EXAMPLES_DIR / "observability-values-overlay.yaml").read_text(encoding="utf-8"))
        self.assertNotIn("metrics", obs_overlay)
        self.assertEqual(
            obs_overlay["logs"]["platformNamespaces"],
            [*chart_defaults["logs"]["platformNamespaces"], "unbounded-system"],
        )
        self.assertTrue(all(item["namespace"] == "kube-system" for item in obs_overlay["logs"]["platformPods"]))
        if shutil.which("helm"):
            helm_res = subprocess.run(
                [
                    "helm",
                    "template",
                    "observability",
                    str(obs_chart),
                    "--namespace",
                    "cetirun-system",
                    "--set-string",
                    "clusterName=example-flex-cluster",
                    "--set-string",
                    "adx.endpoint=https://example.westus.kusto.windows.net",
                    "--set-string",
                    "ingestor.clientId=66666666-6666-6666-6666-666666666666",
                    "-f",
                    str(EXAMPLES_DIR / "observability-values-overlay.yaml"),
                ],
                env={
                    **os.environ,
                    "KUBECONFIG": os.devnull,
                    "HELM_REGISTRY_CONFIG": os.devnull,
                    "HELM_REPOSITORY_CONFIG": os.devnull,
                },
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(helm_res.returncode, 0, helm_res.stderr)
            rendered_docs = [d for d in yaml.safe_load_all(helm_res.stdout) if d]
            collector_cm = next(
                d for d in rendered_docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "cetirun-adx-mon-collector"
            )
            routes = [
                (t.get("namespace", ""), t.get("label-targets", {}), t["destination"])
                for t in tomllib.loads(collector_cm["data"]["config.toml"])["host-log"][0]["static-pod-target"]
            ]
            self.assertIn(("unbounded-system", {}, "CetiRunLogs:Platform"), routes)
            for pod_entry in obs_overlay["logs"]["platformPods"]:
                self.assertIn((pod_entry["namespace"], pod_entry["labels"], "CetiRunLogs:Platform"), routes)

        # 5. Companion AlertRule uses only metrics kept by cetirun-observability defaults
        alert_docs = [
            d for d in yaml.safe_load_all((EXAMPLES_DIR / "observability-alert-rule.yaml").read_text(encoding="utf-8")) if d
        ]
        self.assertEqual(len(alert_docs), 1)
        self.assertEqual(alert_docs[0]["kind"], "AlertRule")
        self.assertEqual(alert_docs[0]["apiVersion"], "adx-mon.azure.com/v1")
        self.assertEqual(alert_docs[0]["metadata"]["name"], "flex-unbounded-cilium-unhealthy")
        self.assertFalse(alert_docs[0]["metadata"]["name"].startswith("cetirun-"))
        query = alert_docs[0]["spec"]["query"]
        self.assertIn("_endTime - 12m", query)
        self.assertIn("print Cluster = targetCluster", query)
        self.assertIn("join kind=leftouter", query)
        self.assertIn("coalesce(ReadyGateways, 0)", query)
        # KQL datatable[...] row lists only accept scalar literals, never let-bound identifiers.
        let_names = set(re.findall(r"\blet\s+([A-Za-z_]\w*)\s*=", query))
        for dt_values in re.findall(r"\bdatatable\s*\([^)]*\)\s*\[([^\]]*)\]", query):
            dt_idents = set(re.findall(r"\b([A-Za-z_]\w*)\b", dt_values)) - {
                "true",
                "false",
                "null",
                "datetime",
                "timespan",
                "real",
                "long",
                "int",
                "dynamic",
                "guid",
            }
            self.assertEqual(
                dt_idents & let_names,
                set(),
                f"datatable literal list cannot reference let variables: {dt_idents & let_names}",
            )
        keep_res = [re.compile(p) for p in chart_defaults["metrics"]["keep"]]
        drop_res = [re.compile(p) for p in chart_defaults["metrics"]["drop"]]
        referenced_tables = set(re.findall(r"\b((?:Cilium|Kube)[A-Z]\w*)\b", query))
        self.assertGreaterEqual(len(referenced_tables), 5)
        for table in referenced_tables:
            metric_name = re.sub(r"(?<!^)(?=[A-Z])", "_", table).lower()
            self.assertTrue(
                any(r.search(metric_name) for r in keep_res) and not any(r.search(metric_name) for r in drop_res),
                f"{table} ({metric_name}) is not kept by cetirun-observability defaults",
            )

        # 6. README documents single-encapsulation Unbounded-Net + Cilium native routing exclusively
        readme = (EXAMPLES_DIR / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("cluster-pool", readme)
        self.assertNotIn("kubeProxyReplacement: true", readme)
        self.assertNotIn("routingMode: tunnel", readme)
        self.assertNotIn("UDP 8472", readme)
        for required_phrase in (
            "unbounded-net.yaml",
            "yaml.safe_load",
            "node.healthCheckPort",
            "UDP 9997",
            "routingMode: native",
            "ipv4NativeRoutingCIDR",
            "enableIPv4Masquerade: false",
            "MTU: 1420",
            "autoUpgradeProfile.upgradeChannel: none",
            "CriticalAddonsOnly",
            "unbounded-operator",
            "gatewayWireguardPort",
            "internal VNet IPs",
            "internal LAN IPs",
            "Azure/unbounded/issues/1308",
            "cilium/cilium/issues/50366",
            "localCidrs",
            "node-restriction.kubernetes.io/unbounded-gateway-pool",
            "--minify --flatten",
            "externalTrafficPolicy: Local",
            "--caching None",
            "alerter.endpoint",
            "observability-values-overlay.yaml",
            "observability-alert-rule.yaml",
        ):
            self.assertIn(required_phrase, readme)
        exports_text = (EXAMPLES_DIR / "nfs-exports.example").read_text(encoding="utf-8")
        self.assertIn("--caching None", exports_text)
        self.assertNotIn("return-path policy route", exports_text)


def _synthetic_live_measurements(*, path_mtu=1500, include_cilium_health=True):
    data = {
        "target": {
            "clusterUID": EXAMPLE_CLUSTER_UID,
            "clusterId": EXAMPLE_CLUSTER_ID,
        },
        "firewall": {
            **{name: {"reachable": True} for name, _, _ in flex.REQUIRED_FIREWALL_PATHS},
            "aks-intra-site-wireguard-mesh": {
                "reachable": True,
                "sites": {"cluster": {"reachable": True, "returnReachable": True, "port": 51820}},
            },
            "flex-intra-site-wireguard-mesh": {
                "reachable": True,
                "sites": {"flex-site-a": {"reachable": True, "returnReachable": True, "port": 51820}},
            },
            "unbounded-tunnel-healthcheck": {
                "reachable": True,
                "sessions": [
                    {"role": "gateway-pool", "source": "aks-extgw1-0", "peer": "aks-extgw1-1", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "site-to-gateway", "source": "cluster", "peer": "aks-extgw1-0", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "site-to-gateway", "source": "cluster", "peer": "aks-extgw1-1", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "site-to-gateway", "source": "flex-site-a", "peer": "flex-gw-a-01", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "peering", "source": "flex-gw-a-01", "peer": "aks-extgw1-0", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "peering", "source": "flex-gw-a-01", "peer": "aks-extgw1-1", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "same-site", "site": "cluster", "source": "aks-extgw1-0", "peer": "aks-system-0", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "same-site", "site": "cluster", "source": "aks-extgw1-1", "peer": "aks-system-0", "port": 9997, "reachable": True, "returnReachable": True},
                    {"role": "same-site", "site": "flex-site-a", "source": "flex-gw-a-01", "peer": "flex-site-a-01", "port": 9997, "reachable": True, "returnReachable": True},
                ],
            },
            "aks-internal-unbounded-wireguard": {
                "reachable": True,
                "gatewayPorts": {
                    "aks-extgw1-0": {"endpoint": "10.81.1.5:51820", "reachable": True, "returnReachable": True},
                    "aks-extgw1-1": {"endpoint": "10.81.1.6:51821", "reachable": True, "returnReachable": True},
                },
            },
            "flex-internal-unbounded-wireguard": {
                "reachable": True,
                "gatewayPorts": {
                    "flex-gw-a-01": {"endpoint": "10.82.1.4:51822", "reachable": True, "returnReachable": True},
                },
            },
            "flex-to-aks-unbounded-wireguard": {
                "reachable": True,
                "legs": [
                    {
                        "sourceSite": "flex-site-a",
                        "peerRole": "peering",
                        "sourcePeer": "flex-gw-a-01",
                        "node": "aks-extgw1-0",
                        "endpoint": "198.51.100.50:51822",
                        "reachable": True,
                    },
                    {
                        "sourceSite": "flex-site-a",
                        "peerRole": "peering",
                        "sourcePeer": "flex-gw-a-01",
                        "node": "aks-extgw1-1",
                        "endpoint": "198.51.100.51:51822",
                        "reachable": True,
                    },
                ],
            },
        },
        "measuredPathMTU": path_mtu,
        "networks": {
            "flexNodeCIDRs": ["10.82.1.0/24"],
            "managementCIDRs": ["10.90.1.0/24"],
            "metadataCIDRs": ["169.254.169.254/32"],
        },
        "flexHostReadiness": [
            {
                "node": "flex-gw-a-01",
                "kernelModules": {mod: True for mod in flex.REQUIRED_KERNEL_MODULES},
                "iptablesMode": "nft",
                "iptablesNftNetAdminOnly": True,
                "unboundedEncapIntact": True,
                "ciliumAttachedToTunnelDevices": False,
                "nodeDotOneReservedHost": True,
                "ciliumVxlanPresent": False,
            },
            {
                "node": "flex-site-a-01",
                "kernelModules": {mod: True for mod in flex.REQUIRED_KERNEL_MODULES},
                "iptablesMode": "nft",
                "iptablesNftNetAdminOnly": True,
                "unboundedEncapIntact": True,
                "ciliumAttachedToTunnelDevices": False,
                "nodeDotOneReservedHost": True,
                "ciliumVxlanPresent": False,
            },
        ],
    }
    data["cilium"] = {
        "bpfCoexistence": {
            "nodes": {
                "aks-system-0": {"nodeDotOneReservedHost": True},
                "aks-extgw1-0": {
                    "unboundedEncapIntact": True,
                    "ciliumAttachedToTunnelDevices": False,
                    "nodeDotOneReservedHost": True,
                    "ciliumVxlanPresent": False,
                },
                "aks-extgw1-1": {
                    "unboundedEncapIntact": True,
                    "ciliumAttachedToTunnelDevices": False,
                    "nodeDotOneReservedHost": True,
                    "ciliumVxlanPresent": False,
                },
            },
        },
    }
    if include_cilium_health:
        data["cilium"]["unreachableNodes"] = 0
        data["cilium"]["controllersFailing"] = 0
    return data


EXAMPLE_AKS_FQDN = "example-flex-aks.hcp.eastus2.azmk8s.io"


def _make_healthy_live_runner(
    *,
    smoke_cleanup_complete=True,
    smoke_tcp_cleanup_complete=None,
    smoke_interrupt_protocol=None,
    smoke_interrupt_doc=None,
    smoke_spawn_error_protocol=None,
    smoke_omit_runtime_class=False,
    smoke_cluster_uid_override=None,
    smoke_rc_uid_override=None,
    delete_succeeds=True,
    inject_sidecars=True,
    plaintext_rejected=True,
    collector_label="cetirun-adx-mon-collector",
    control_overrides=None,
    governed_overrides=None,
    cidr_overlap_overrides=None,
    kata_overrides=None,
    kube_server_host=EXAMPLE_AKS_FQDN,
    preflight_rc=0,
    rc_uid="live-rc-flex-a-uid",
    sc_uid="live-sc-nfs-a-uid",
    sc_provisioner="nfs.csi.k8s.io",
    sc_reclaim_policy="Delete",
    sc_parameters=None,
    nfs_controller_default_on_delete="",
    nfs_controller_args=None,
    nfs_node_ds_version="4.11.0",
    nfs_ctrl_pod_version="4.11.0",
    nfs_node_flex_pod_version="4.11.0",
    cilium_flex_pod_version="1.20.5",
    cilium_aks_pod_present=True,
    cilium_aks_pod_ready=True,
    aks_flex_node_version="0.4.0",
    pod_cidr="10.83.0.0/16",
    strict_egress_cidr="10.83.0.0/16",
    pv_volume_handle_override=None,
    pre_existing_available_pv=False,
    pv_reclaims_on_ns_delete=True,
    pvc_create_hides_volume_name=False,
    pv_lookup_fails=False,
    pvc_lookup_fails=False,
    ns_create_response_lost=False,
    ns_lookup_after_lost_create_fails=False,
    extra_flex_nodes=None,
    aks_node_extra_labels=None,
    local_dns_profile="default-disabled",
    subnet_fail_ids=None,
    aks_subnets=None,
    csi_node_flex_ready=True,
    csi_node_ready_nodes=None,
    csi_controller_on_system=True,
    csi_controller_ready=True,
    kpr_enabled=False,
    kube_proxy_on_flex=False,
    unbounded_kp_on_flex=True,
    extgw_ready_count=2,
    extgw_node_has_external_ip=True,
    extgw_published_nodes=None,
    extgw_published_external_ips=None,
    flex_gw_published_nodes=None,
    site_peerings_items=None,
    flex_site_healthcheck_enabled=None,
    omit_assignment_enabled=False,
    omit_flex_version_labels=False,
    cilium_devices="eth+ en+ bond+",
    cilium_routing_mode="native",
    cilium_native_routing_cidr="10.83.0.0/16",
    cilium_ipv4_masquerade="false",
    cilium_mtu="1420",
    cilium_tunnel_protocol="",
    cilium_enable_ipsec="false",
    cilium_bpf_lb_sock="false",
    cilium_ipam="kubernetes",
    unbounded_ctrl_ready=True,
    unbounded_node_ready_count=None,
    unbounded_manage_same_site_routes=True,
    site_tunnel_protocol="WireGuard",
    node_pod_cidr_override=None,
    pod_address_rows="kube-system\tdns\taks-system-0\t\tRunning\t10.83.0.2\t10.83.0.2\n",
    router_address_rows=None,
    site_local_cidrs_override=None,
    site_non_masquerade_cidrs=None,
    flex_gw_routed_cidrs_override=None,
    flex_gw_extra_labels=None,
    flex_gw_ready=True,
    flex_gw_node_selector_override=None,
    flex_rc_node_selector_override=None,
    peering_tunnel_protocol="WireGuard",
    omit_peering_enabled=False,
    assignment_tunnel_protocol="WireGuard",
    internal_gw_tunnel_protocol="WireGuard",
    gateway_pool_nodes_items=None,
    direct_ext_assignment_on_flex_site=False,
    sc_mount_options=None,
    extra_storage_classes=None,
    extra_runtime_classes=None,
    cetirun_platform_cm_items=None,
    extra_nfs_controller_pods=None,
    csi_controller_node_override=None,
    rc_tolerations=None,
    azure_fabric_reachable=True,
    policy_cidr_match_mode="",
    np_propagation_enabled=True,
    interrupt_on_create_pod=None,
    interrupt_on_exec_pod=None,
    cidr_restricted_reachable=True,
    cidr_outside_reachable=True,
    include_kata_pool=False,
    include_kata_arm_pool=None,
    include_kata_node=None,
    omit_agent_pool_profiles=False,
    agent_pool_profiles_override=None,
    extra_aks_nodes=None,
    kata_rc_name="kata-vm-isolation",
    kata_rc_uid="live-rc-kata-uid",
    kata_rc_handler="kata",
    kata_rc_missing=False,
    kata_rc_node_selector=None,
    kata_rc_tolerations=None,
    kata_rc_after_handler=None,
    kata_rc_after_uid=None,
    rc_uids_by_name=None,
    sc_uids_by_name=None,
    nodes_lookup_fails=False,
    kube_dns_ports=None,
    kube_dns_selector=None,
    kube_dns_uid="live-kube-dns-svc-1001",
    kube_dns_endpoints=None,
    kube_dns_pods=None,
    reject_non_coredns_sysctl=False,
    copilot_proxy_pods=None,
    collector_pods=None,
    envoy_confirms_strict=True,
    envoy_access_logs=None,
    envoy_logs_fail=False,
    plaintext_source_port=48291,
):
    """Build a scheduling- and Cilium-identity-aware synthetic ExplicitTargetRunner."""
    effective_include_kata_arm_pool = include_kata_pool if include_kata_arm_pool is None else include_kata_arm_pool
    effective_include_kata_node = include_kata_pool if include_kata_node is None else include_kata_node
    kata_rc_reads = [0]
    created_telemetries = {}
    created_ns = {}
    created_pods = {}
    created_svcs = {}
    created_pvcs = {}
    created_pvs = {}
    if pre_existing_available_pv:
        created_pvs["pv-preexisting-avail"] = {
            "metadata": {"name": "pv-preexisting-avail", "uid": "pv-uid-preexisting"},
            "spec": {"storageClassName": "flex-nfs-site-a", "persistentVolumeReclaimPolicy": "Retain"},
            "status": {"phase": "Available"},
        }
    created_peer_auths = {}
    created_cnps = {}
    created_nps = {}
    recorded_timeouts = []
    recorded_smoke_cmds = []
    deleted_namespaces = []
    allocations = []

    def completed(stdout, returncode=0, stderr=""):
        return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)

    subnet_list = aks_subnets if aks_subnets is not None else [
        "/subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Network/virtualNetworks/vnet/subnets/aks-nodes"
    ]
    subnet_fail_set = set(subnet_fail_ids or [])

    def _cluster_nodes():
        aks_labels = {
            "kubernetes.io/os": "linux",
            "kubernetes.azure.com/mode": "system",
            "kubernetes.azure.com/agentpool": "pool-0",
        }
        if aks_node_extra_labels:
            aks_labels.update(aks_node_extra_labels)
        nodes = [
            {
                "metadata": {"name": "aks-system-0", "labels": aks_labels},
                "spec": {
                    "providerID": "azure:///subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Compute/virtualMachineScaleSets/aks-system/virtualMachines/0",
                    "podCIDR": "10.83.0.0/24",
                    # Real AKS system pool CriticalAddonsOnly taint.
                    "taints": [{"key": "CriticalAddonsOnly", "value": "true", "effect": "NoSchedule"}],
                },
                "status": {
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "nodeInfo": {"kernelVersion": "6.8.0-1020-azure"},
                    "addresses": [{"type": "InternalIP", "address": "10.81.1.4"}],
                },
            },
            {
                "metadata": {
                    "name": "aks-extgw1-0",
                    "labels": {
                        "kubernetes.io/os": "linux",
                        "kubernetes.azure.com/mode": "user",
                        "kubernetes.azure.com/agentpool": "extgw1",
                        "net.unbounded-cloud.io/gateway": "aks-public",
                    },
                },
                "spec": {
                    "providerID": "azure:///subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Compute/virtualMachineScaleSets/aks-extgw1/virtualMachines/0",
                    "podCIDR": "10.83.1.0/24",
                    "taints": [{"key": "net.unbounded-cloud.io/gateway-node", "value": "true", "effect": "NoSchedule"}],
                },
                "status": {
                    "conditions": [{"type": "Ready", "status": "True" if extgw_ready_count >= 1 else "False"}],
                    "nodeInfo": {"kernelVersion": "6.8.0-1020-azure"},
                    "addresses": [
                        {"type": "InternalIP", "address": "10.81.1.5"},
                        *(
                            [{"type": "ExternalIP", "address": "198.51.100.50"}]
                            if extgw_node_has_external_ip
                            else []
                        ),
                    ],
                },
            },
            {
                "metadata": {
                    "name": "aks-extgw1-1",
                    "labels": {
                        "kubernetes.io/os": "linux",
                        "kubernetes.azure.com/mode": "user",
                        "kubernetes.azure.com/agentpool": "extgw1",
                        "net.unbounded-cloud.io/gateway": "aks-public",
                    },
                },
                "spec": {
                    "providerID": "azure:///subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Compute/virtualMachineScaleSets/aks-extgw1/virtualMachines/1",
                    "podCIDR": "10.83.2.0/24",
                    "taints": [{"key": "net.unbounded-cloud.io/gateway-node", "value": "true", "effect": "NoSchedule"}],
                },
                "status": {
                    "conditions": [{"type": "Ready", "status": "True" if extgw_ready_count >= 2 else "False"}],
                    "nodeInfo": {"kernelVersion": "6.8.0-1020-azure"},
                    "addresses": [
                        {"type": "InternalIP", "address": "10.81.1.6"},
                        *(
                            [{"type": "ExternalIP", "address": "198.51.100.51"}]
                            if extgw_node_has_external_ip
                            else []
                        ),
                    ],
                },
            },
            {
                "metadata": {
                    "name": "flex-gw-a-01",
                    "labels": {
                        "kubernetes.io/os": "linux",
                        "node-restriction.kubernetes.io/unbounded-gateway-pool": "flex-gw-site-a",
                        **({} if omit_flex_version_labels else {"aks-flex-node.azure.com/version": aks_flex_node_version}),
                        **(flex_gw_extra_labels or {}),
                    },
                },
                "spec": {
                    "providerID": "",
                    "podCIDR": "10.83.128.0/24",
                    "taints": [{"key": "net.unbounded-cloud.io/gateway-node", "value": "true", "effect": "NoSchedule"}],
                },
                "status": {
                    "conditions": [{"type": "Ready", "status": "True" if flex_gw_ready else "False"}],
                    "nodeInfo": {"kernelVersion": "7.0.0-1020-azure"},
                    "addresses": [{"type": "InternalIP", "address": "10.82.1.4"}],
                },
            },
            {
                "metadata": {
                    "name": "flex-site-a-01",
                    "labels": {
                        "kubernetes.io/os": "linux",
                        "node-restriction.kubernetes.io/cetirun-pool": "flex-site-a",
                        **({} if omit_flex_version_labels else {"aks-flex-node.azure.com/version": aks_flex_node_version}),
                    },
                },
                "spec": {
                    "providerID": "",
                    "podCIDR": node_pod_cidr_override if node_pod_cidr_override is not None else "10.83.129.0/24",
                    "taints": [{"key": "cetirun.microsoft.com/flex", "value": "flex-site-a", "effect": "NoSchedule"}],
                },
                "status": {
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "nodeInfo": {"kernelVersion": "7.0.0-1020-azure"},
                    "addresses": [{"type": "InternalIP", "address": "10.82.1.11"}],
                },
            },
        ]
        if effective_include_kata_node:
            nodes.append({
                "metadata": {
                    "name": "aks-kata-0",
                    "labels": {
                        "kubernetes.io/os": "linux",
                        "kubernetes.azure.com/agentpool": "kata-0",
                        "kubernetes.azure.com/kata-mshv-vm-isolation": "true",
                    },
                },
                "spec": {
                    "providerID": "azure:///subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Compute/virtualMachineScaleSets/aks-kata/virtualMachines/0",
                    "podCIDR": "10.83.3.0/24",
                    "taints": [{"key": "kata", "value": "true", "effect": "NoSchedule"}],
                },
                "status": {
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "nodeInfo": {"kernelVersion": "6.8.0-1020-azure"},
                    "addresses": [{"type": "InternalIP", "address": "10.81.1.7"}],
                },
            })
        if extra_aks_nodes:
            nodes.extend(extra_aks_nodes)
        if extra_flex_nodes:
            nodes.extend(extra_flex_nodes)
        return nodes

    def _effective_sc_params():
        merged = {
            "server": "10.82.1.6",
            "share": "/srv/nfs/site-a",
            "subDir": "${pv.metadata.name}",
            "onDelete": "delete",
        }
        if isinstance(sc_parameters, dict):
            for pk, pv_val in sc_parameters.items():
                if pv_val is None:
                    merged.pop(pk, None)
                else:
                    merged[pk] = copy.deepcopy(pv_val)
        return merged

    rc_scheduling_map = {
        "flex-site-a": {
            "nodeSelector": (
                copy.deepcopy(flex_rc_node_selector_override)
                if flex_rc_node_selector_override is not None
                else {"node-restriction.kubernetes.io/cetirun-pool": "flex-site-a"}
            ),
            "tolerations": (
                rc_tolerations
                if rc_tolerations is not None
                else [{"key": "cetirun.microsoft.com/flex", "operator": "Equal", "value": "flex-site-a", "effect": "NoSchedule"}]
            ),
        },
        kata_rc_name: {
            "nodeSelector": (
                dict(kata_rc_node_selector)
                if kata_rc_node_selector is not None
                else {"kubernetes.azure.com/kata-mshv-vm-isolation": "true"}
            ),
            "tolerations": (
                list(kata_rc_tolerations)
                if kata_rc_tolerations is not None
                else [{"key": "kata", "operator": "Equal", "value": "true", "effect": "NoSchedule"}]
            ),
        },
    }

    def _schedule_pod(pod_spec):
        selector = dict(pod_spec.get("nodeSelector") or {})
        tolerations = list(pod_spec.get("tolerations") or [])
        rc_name = pod_spec.get("runtimeClassName")
        if rc_name and rc_name in rc_scheduling_map:
            selector.update(rc_scheduling_map[rc_name].get("nodeSelector") or {})
            tolerations.extend(rc_scheduling_map[rc_name].get("tolerations") or [])
        for node in _cluster_nodes():
            labels = node["metadata"].get("labels", {})
            if any(labels.get(k) != v for k, v in selector.items()):
                continue
            taints = node["spec"].get("taints", [])
            if all(
                any(flex._toleration_matches_taint(tol, taint) for tol in tolerations)
                for taint in taints
                if taint.get("effect") in ("NoSchedule", "NoExecute")
            ):
                return node
        return None

    pod_cidr_net = ipaddress.IPv4Network("10.83.0.0/16")

    def _cilium_egress_allowed(ns_name, src_pod_name, dst_ip, dst_port, proto="TCP"):
        """Evaluate Cilium 1.20.5 egress + egressDeny + K8s NetworkPolicy with CIDR-vs-endpoint identity semantics."""
        src_pod = created_pods.get((ns_name, src_pod_name))
        if not src_pod:
            return False
        src_labels = src_pod.get("metadata", {}).get("labels", {})
        dst_addr = ipaddress.IPv4Address(dst_ip)
        node_ips = {
            addr["address"]
            for node in _cluster_nodes()
            for addr in node.get("status", {}).get("addresses", [])
            if addr.get("address")
        }
        pod_by_ip = {
            p.get("status", {}).get("podIP"): p
            for (p_ns, _), p in created_pods.items()
            if p_ns == ns_name and p.get("status", {}).get("podIP")
        }
        dst_pod = pod_by_ip.get(dst_ip)
        dst_is_pod = dst_pod is not None or dst_addr in pod_cidr_net
        dst_is_node = dst_ip in node_ips

        def _selector_matches(selector, labels):
            if not selector:
                return True
            ml = selector.get("matchLabels", {})
            return all(labels.get(k) == v for k, v in ml.items())

        def _cidr_matches(cidrs):
            # Cilium 1.20.5 excludes Pod identities from CIDR selectors unless policyCIDRMatchMode == "pods",
            # and excludes Node identities unless policyCIDRMatchMode == "nodes".
            if dst_is_pod and policy_cidr_match_mode != "pods":
                return False
            if dst_is_node and policy_cidr_match_mode != "nodes":
                return False
            for cidr in cidrs or []:
                if dst_addr in ipaddress.IPv4Network(cidr, strict=False):
                    return True
            return False

        def _ports_match(to_ports):
            if not to_ports:
                return True
            for rule in to_ports:
                for p in rule.get("ports", []):
                    if str(p.get("port")) == str(dst_port) and str(p.get("protocol", "TCP")).upper() == proto.upper():
                        return True
            return False

        effective_dns_selector = (
            kube_dns_selector if kube_dns_selector is not None else {"k8s-app": "kube-dns"}
        )

        def _endpoints_match(to_endpoints):
            for ep in to_endpoints or []:
                ml = ep.get("matchLabels", {})
                if ml.get("k8s:io.kubernetes.pod.namespace") == "kube-system":
                    other = {
                        (k[4:] if k.startswith("k8s:") else k): v
                        for k, v in ml.items()
                        if k != "k8s:io.kubernetes.pod.namespace"
                    }
                    if other and all(effective_dns_selector.get(k) == v for k, v in other.items()):
                        if dst_ip == "10.84.0.10":
                            return True
                elif dst_pod is not None:
                    d_labels = dst_pod.get("metadata", {}).get("labels", {})
                    if all(d_labels.get(k) == v for k, v in ml.items()):
                        return True
            return False

        def _entities_match(to_entities):
            for ent in to_entities or []:
                if ent in ("host", "remote-node") and dst_is_node:
                    return True
                if ent == "all":
                    return True
                if ent == "world" and not dst_is_pod and not dst_is_node:
                    return True
            return False

        selecting_cnps = [
            cnp for (c_ns, _), cnp in created_cnps.items()
            if c_ns == ns_name and _selector_matches(cnp.get("spec", {}).get("endpointSelector"), src_labels)
        ]
        selecting_nps = [
            np for (n_ns, _), np in created_nps.items()
            if n_ns == ns_name
            and "Egress" in (np.get("spec", {}).get("policyTypes") or [])
            and _selector_matches(np.get("spec", {}).get("podSelector"), src_labels)
        ]
        if not selecting_cnps and not selecting_nps:
            return True

        # 1. Explicit egressDeny in CiliumNetworkPolicy takes precedence over all allow rules (CNP and K8s NP).
        for cnp in selecting_cnps:
            for deny_rule in cnp.get("spec", {}).get("egressDeny", []) or []:
                if not _ports_match(deny_rule.get("toPorts")):
                    continue
                if _entities_match(deny_rule.get("toEntities")) or _cidr_matches(deny_rule.get("toCIDR")) or _endpoints_match(deny_rule.get("toEndpoints")):
                    return False

        # 2. Allow rules in CiliumNetworkPolicy.
        for cnp in selecting_cnps:
            for allow_rule in cnp.get("spec", {}).get("egress", []) or []:
                if not _ports_match(allow_rule.get("toPorts")):
                    continue
                if _endpoints_match(allow_rule.get("toEndpoints")) or _cidr_matches(allow_rule.get("toCIDR")) or _entities_match(allow_rule.get("toEntities")):
                    return True

        # 3. Allow rules in Kubernetes NetworkPolicy (e.g. egress: [{}] allows all destinations).
        if np_propagation_enabled:
            for np in selecting_nps:
                for allow_rule in np.get("spec", {}).get("egress", []) or []:
                    if allow_rule == {}:
                        return True

        return False

    def fake_run(cmd, *, input=None, timeout=None, **_kwargs):
        exe = cmd[0]
        if exe == "az":
            if "aks" in cmd and "show" in cmd:
                if "--ids" in cmd or "--resource-group" not in cmd or "--name" not in cmd:
                    return completed("", returncode=2, stderr="ERROR: --resource-group/-g and --name/-n are required")
                pool_profiles = []
                for idx, sid in enumerate(subnet_list):
                    pool_entry = {"name": f"pool-{idx}", "mode": "System" if idx == 0 else "User", "vnetSubnetId": sid}
                    if local_dns_profile == "default-disabled":
                        pool_entry["localDnsProfile"] = {"mode": "Disabled"}
                    elif local_dns_profile is not None:
                        pool_entry["localDnsProfile"] = copy.deepcopy(local_dns_profile)
                    pool_profiles.append(pool_entry)
                extgw_pool_entry = {"name": "extgw1", "mode": "User", "vnetSubnetId": subnet_list[0]}
                if local_dns_profile == "default-disabled":
                    extgw_pool_entry["localDnsProfile"] = {"mode": "Disabled"}
                elif local_dns_profile is not None:
                    extgw_pool_entry["localDnsProfile"] = copy.deepcopy(local_dns_profile)
                pool_profiles.append(extgw_pool_entry)
                if effective_include_kata_arm_pool:
                    kata_pool_entry = {
                        "name": "kata-0",
                        "workloadRuntime": "KataVmIsolation",
                        "vnetSubnetId": subnet_list[0],
                    }
                    if local_dns_profile == "default-disabled":
                        kata_pool_entry["localDnsProfile"] = {"mode": "Disabled"}
                    elif local_dns_profile is not None:
                        kata_pool_entry["localDnsProfile"] = copy.deepcopy(local_dns_profile)
                    pool_profiles.append(kata_pool_entry)
                aks_doc = {
                    "id": EXAMPLE_CLUSTER_ID,
                    "fqdn": EXAMPLE_AKS_FQDN,
                    "autoUpgradeProfile": {"upgradeChannel": "none"},
                    "networkProfile": {
                        "networkPlugin": "none",
                        "podCidr": pod_cidr,
                        "serviceCidr": "10.84.0.0/16",
                    },
                    "serviceMeshProfile": {
                        "mode": "Istio",
                        "istio": {
                            "revisions": ["asm-1-31"],
                            "components": {
                                "proxyRedirectionMechanism": "InitContainers",
                            },
                        },
                    },
                }
                if agent_pool_profiles_override is not None:
                    aks_doc["agentPoolProfiles"] = copy.deepcopy(agent_pool_profiles_override)
                elif not omit_agent_pool_profiles:
                    aks_doc["agentPoolProfiles"] = pool_profiles
                return completed(json.dumps(aks_doc))
            if "subnet" in cmd and "show" in cmd:
                sid = cmd[cmd.index("--ids") + 1]
                if sid in subnet_fail_set:
                    return completed("", returncode=1, stderr="subnet lookup error")
                idx = subnet_list.index(sid) if sid in subnet_list else 0
                return completed(json.dumps({"addressPrefix": f"10.{81 + idx * 5}.0.0/16"}))
            return completed("", returncode=1, stderr="unexpected az")

        if exe == "kubectl":
            if "config" in cmd and "view" in cmd:
                return completed(json.dumps({
                    "clusters": [{"name": EXAMPLE_CONTEXT, "cluster": {"server": f"https://{kube_server_host}:443"}}],
                }))
            if "--raw" in cmd and "/version" in cmd:
                return completed(json.dumps({"gitVersion": "v1.37.1"}))
            if "create" in cmd and "-f" in cmd:
                manifest = json.loads(input)
                kind = manifest["kind"]
                name = manifest["metadata"]["name"]
                allocations.append((kind, name))
                manifest["metadata"]["uid"] = f"{kind.lower()}-uid-{name}"
                if kind == "Namespace":
                    uid = "probe-ns-uid-1"
                    obj = copy.deepcopy(manifest)
                    obj["metadata"]["uid"] = uid
                    obj["metadata"]["resourceVersion"] = "10"
                    created_ns[name] = obj
                    if ns_create_response_lost:
                        return completed("", returncode=1, stderr="connection reset by peer")
                    return completed(json.dumps(obj))
                if kind == "PeerAuthentication":
                    created_peer_auths[(manifest["metadata"]["namespace"], name)] = copy.deepcopy(manifest)
                    return completed(json.dumps(manifest))
                if kind == "Telemetry":
                    created_telemetries[(manifest["metadata"]["namespace"], name)] = copy.deepcopy(manifest)
                    return completed(json.dumps(manifest))
                if kind == "CiliumNetworkPolicy":
                    created_cnps[(manifest["metadata"]["namespace"], name)] = copy.deepcopy(manifest)
                    return completed(json.dumps(manifest))
                if kind == "NetworkPolicy":
                    created_nps[(manifest["metadata"]["namespace"], name)] = copy.deepcopy(manifest)
                    return completed(json.dumps(manifest))
                if kind == "Service":
                    obj = copy.deepcopy(manifest)
                    svc_ips = {
                        "aks-witness": "10.84.1.10",
                        "aks-plain-witness": "10.84.1.11",
                        "non-coredns-dns": "10.84.1.53",
                    }
                    obj["spec"]["clusterIP"] = svc_ips.get(name, "10.84.1.99")
                    created_svcs[(manifest["metadata"]["namespace"], name)] = copy.deepcopy(obj)
                    return completed(json.dumps(obj))
                if kind == "PersistentVolumeClaim":
                    obj = copy.deepcopy(manifest)
                    pvc_uid = f"pvc-uid-{name}"
                    pv_name = f"pv-{name}"
                    pvc_ns = manifest["metadata"]["namespace"]
                    obj["metadata"]["uid"] = pvc_uid
                    obj["spec"]["volumeName"] = pv_name
                    obj["status"] = {"phase": "Bound"}
                    created_pvcs[(pvc_ns, name)] = obj
                    # Match csi-driver-nfs v4.11.0 newNFSVolume() + getVolumeIDFromNfsVol() exactly:
                    # only ${pvc.metadata.name}, ${pvc.metadata.namespace}, and ${pv.metadata.name}
                    # are substituted (NOT ${pvc.metadata.uid}!). Effective onDelete falls back to
                    # controller defaultOnDeletePolicy and is encoded in volumeHandle segment 5 only
                    # when 'retain' or 'archive'.
                    raw_params = copy.deepcopy(sc_parameters) if isinstance(sc_parameters, dict) else {}
                    raw_subdir = ""
                    raw_on_delete = ""
                    for pk, pv_val in raw_params.items():
                        if isinstance(pk, str) and pk.lower() == "subdir":
                            raw_subdir = str(pv_val)
                        elif isinstance(pk, str) and pk.lower() == "ondelete":
                            raw_on_delete = str(pv_val)
                    if not raw_subdir:
                        resolved_subdir = pv_name
                        vol_uuid = ""
                    else:
                        resolved_subdir = (
                            raw_subdir
                            .replace("${pvc.metadata.name}", name)
                            .replace("${pvc.metadata.namespace}", pvc_ns)
                            .replace("${pv.metadata.name}", pv_name)
                        )
                        vol_uuid = pv_name
                    effective_on_delete = raw_on_delete or nfs_controller_default_on_delete
                    handle_on_delete = (
                        effective_on_delete
                        if effective_on_delete.lower() in ("retain", "archive")
                        else ""
                    )
                    volume_handle = (
                        pv_volume_handle_override
                        if pv_volume_handle_override is not None
                        else f"nfs.example.internal#exports/flex-a#{resolved_subdir}#{vol_uuid}#{handle_on_delete}"
                    )
                    pv_attrs = dict(raw_params)
                    pv_attrs["subDir"] = resolved_subdir
                    created_pvs[pv_name] = {
                        "metadata": {
                            "name": pv_name,
                            "uid": f"pv-uid-{name}",
                            "annotations": {"pv.kubernetes.io/provisioned-by": sc_provisioner},
                        },
                        "spec": {
                            "storageClassName": manifest["spec"]["storageClassName"],
                            "claimRef": {"namespace": pvc_ns, "name": name, "uid": pvc_uid},
                            "persistentVolumeReclaimPolicy": sc_reclaim_policy,
                            "csi": {"driver": sc_provisioner, "volumeHandle": volume_handle, "volumeAttributes": pv_attrs},
                        },
                        "status": {"phase": "Bound"},
                    }
                    ret_obj = copy.deepcopy(obj)
                    if pvc_create_hides_volume_name:
                        ret_obj["spec"].pop("volumeName", None)
                        ret_obj["status"] = {"phase": "Pending"}
                    return completed(json.dumps(ret_obj))
                if kind == "Pod":
                    if interrupt_on_create_pod and name == interrupt_on_create_pod:
                        raise KeyboardInterrupt(f"simulated interrupt during create {name}")
                    if (
                        reject_non_coredns_sysctl
                        and name == "non-coredns-dns"
                        and (manifest.get("spec", {}).get("securityContext") or {}).get("sysctls")
                    ):
                        return completed(
                            "",
                            returncode=1,
                            stderr='Error from server (Forbidden): pods "non-coredns-dns" is forbidden: sysctls disallowed',
                        )
                    obj = copy.deepcopy(manifest)
                    obj["metadata"]["uid"] = f"pod-uid-{name}"
                    ns_name = manifest["metadata"]["namespace"]
                    ns_labels = created_ns.get(ns_name, {}).get("metadata", {}).get("labels", {})
                    pod_annots = manifest["metadata"].get("annotations", {})
                    ip_map = {
                        "aks-witness": "10.83.1.10",
                        "aks-plain-witness": "10.83.1.11",
                        "aks-cidr-witness": "10.83.1.12",
                        "non-coredns-dns": "10.83.1.53",
                        "flex-probe": "10.83.2.10",
                        "plaintext-client": "10.83.2.11",
                        "egress-governed-probe": "10.83.2.12",
                        "kata-witness": "10.83.1.20",
                    }
                    scheduled_node = _schedule_pod(obj["spec"])
                    if scheduled_node is None:
                        obj["status"] = {
                            "phase": "Pending",
                            "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable"}],
                        }
                    else:
                        obj["spec"]["nodeName"] = scheduled_node["metadata"]["name"]
                        host_ip = scheduled_node["status"]["addresses"][0]["address"]
                        container_statuses = [
                            {"name": c["name"], "ready": True}
                            for c in obj["spec"]["containers"]
                        ]
                        if (
                            inject_sidecars
                            and ns_labels.get("istio.io/rev")
                            and pod_annots.get("sidecar.istio.io/inject") != "false"
                        ):
                            obj["spec"]["containers"].append({"name": "istio-proxy", "image": "mcr.microsoft.com/oss/istio/proxyv2:1.31"})
                            container_statuses.append({"name": "istio-proxy", "ready": True})
                        obj["status"] = {
                            "phase": "Running",
                            "podIP": ip_map.get(name, "10.83.1.99"),
                            "hostIP": host_ip,
                            "conditions": [{"type": "Ready", "status": "True"}],
                            "containerStatuses": container_statuses,
                        }
                    created_pods[(ns_name, name)] = obj
                    return completed(json.dumps(obj))
                return completed(json.dumps(manifest))
            if "delete" in cmd and "--raw" in cmd:
                raw_path = cmd[cmd.index("--raw") + 1]
                ns_name = raw_path.rsplit("/", 1)[-1]
                if not delete_succeeds:
                    return completed("", returncode=1, stderr="delete failed")
                deleted_namespaces.append((ns_name, json.loads(input)))
                created_ns.pop(ns_name, None)
                if pv_reclaims_on_ns_delete:
                    for pv_key in [
                        k for k, v in created_pvs.items()
                        if v.get("spec", {}).get("claimRef", {}).get("namespace") == ns_name
                    ]:
                        created_pvs.pop(pv_key, None)
                return completed(json.dumps({"status": "Success"}))
            if "logs" in cmd:
                ns_name = cmd[cmd.index("-n") + 1]
                if envoy_logs_fail:
                    return completed("", returncode=1, stderr="istio-proxy logs unavailable")
                if envoy_access_logs is not None:
                    return completed(envoy_access_logs)
                strict_pa = created_peer_auths.get((ns_name, "strict-mtls-witness"), {})
                is_strict = strict_pa.get("spec", {}).get("mtls", {}).get("mode") == "STRICT"
                if envoy_confirms_strict and plaintext_rejected and is_strict:
                    log_line = (
                        '[2026-12-14T11:00:00.000Z] "- - -" 0 NR filter_chain_not_found - "-" '
                        '0 0 0 - "-" "-" "-" "-" "-" - - '
                        f'10.83.1.10:8080 10.83.2.11:{plaintext_source_port} - -\n'
                    )
                    return completed(log_line)
                return completed("")
            if "exec" in cmd:
                pod_name = cmd[cmd.index("-n") + 2]
                ns_name = cmd[cmd.index("-n") + 1]
                script_src = cmd[-1]
                if interrupt_on_exec_pod and pod_name == interrupt_on_exec_pod:
                    raise KeyboardInterrupt("simulated local probe interrupt")
                if pod_name == "plaintext-client":
                    strict_pa = created_peer_auths.get((ns_name, "strict-mtls-witness"), {})
                    is_strict = strict_pa.get("spec", {}).get("mtls", {}).get("mode") == "STRICT"
                    cnp = created_cnps.get((ns_name, "cross-tunnel-from-endpoints"), {})
                    allowed_roles = {
                        ep.get("matchLabels", {}).get("role")
                        for rule in cnp.get("spec", {}).get("ingress", [])
                        for ep in rule.get("fromEndpoints", [])
                    }
                    denied_ok = "plaintext-client" not in allowed_roles and len(allowed_roles) > 0
                    def _fake_tcp(is_conn):
                        return (
                            {"transportReachable": True, "outcome": "connected"}
                            if is_conn
                            else {"transportReachable": False, "outcome": "timeout"}
                        )

                    def _fake_http(is_ok, status_code=200):
                        return (
                            {"transportReachable": True, "httpResponded": True, "status": status_code, "outcome": "http-response"}
                            if is_ok
                            else {"transportReachable": False, "httpResponded": False, "outcome": "timeout"}
                        )

                    strict_ip_m = re.search(r"strict_svc_ip='([^']*)'", script_src)
                    strict_ip = strict_ip_m.group(1) if strict_ip_m and strict_ip_m.group(1) else "10.84.1.10"
                    mtls_rej_ok = bool(plaintext_rejected and is_strict)
                    plaintext_mtls_obs = (
                        {
                            "dnsResolved": True,
                            "resolvedIP": strict_ip,
                            "sourceIP": "10.83.2.11",
                            "sourcePort": plaintext_source_port,
                            "transportConnected": True,
                            "httpResponded": False,
                            "meshRejected": False,
                            "outcome": "connection-reset-after-plaintext",
                        }
                        if mtls_rej_ok
                        else {
                            "dnsResolved": True,
                            "resolvedIP": strict_ip,
                            "sourceIP": "10.83.2.11",
                            "sourcePort": plaintext_source_port,
                            "transportConnected": True,
                            "httpResponded": True,
                            "meshRejected": False,
                            "status": 200,
                            "outcome": "http-response",
                        }
                    )
                    out = {
                        "plaintextMtls": plaintext_mtls_obs,
                        "plaintextRejected": mtls_rej_ok,
                        "crossTunnelDenied": _fake_http(not denied_ok),
                        "crossTunnelDeniedBlocked": denied_ok,
                        "nonCoreDnsUdp": {"transportReachable": True, "validAnswer": True, "outcome": "valid-answer"},
                        "nonCoreDnsTcp": {"transportReachable": True, "validAnswer": True, "outcome": "valid-answer"},
                        "nonCoreDnsUdpReachable": True,
                        "nonCoreDnsTcpReachable": True,
                        "localHostWitness": _fake_tcp(True),
                        "localHostWitnessReachable": True,
                        "remoteNodeWitness": _fake_tcp(True),
                        "remoteNodeWitnessReachable": True,
                        "imdsWitness": _fake_http(bool(azure_fabric_reachable)),
                        "imdsWitnessReachable": bool(azure_fabric_reachable),
                        "wireserverWitness": _fake_tcp(bool(azure_fabric_reachable)),
                        "wireserverWitnessReachable": bool(azure_fabric_reachable),
                        "metadataTargetWitness": _fake_tcp(True),
                        "metadataTargetWitnessReachable": True,
                        "managementWitness": _fake_tcp(True),
                        "managementWitnessReachable": True,
                    }
                    cr_match = re.search(r"cidr_restricted_host='([^']+)'", script_src)
                    co_match = re.search(r"cidr_outside_host='([^']+)'", script_src)
                    if cr_match and cr_match.group(1):
                        out["cidrRestrictedWitness"] = _fake_tcp(bool(cidr_restricted_reachable))
                        out["cidrRestrictedWitnessReachable"] = bool(cidr_restricted_reachable)
                    if co_match and co_match.group(1):
                        out["cidrOutsideWitness"] = _fake_tcp(bool(cidr_outside_reachable))
                        out["cidrOutsideWitnessReachable"] = bool(cidr_outside_reachable)
                    if control_overrides:
                        out.update(control_overrides)
                        if "crossTunnelDeniedBlocked" in control_overrides and "crossTunnelDenied" not in control_overrides:
                            out["crossTunnelDenied"] = _fake_http(not bool(control_overrides["crossTunnelDeniedBlocked"]))
                        for b_key, o_key, is_http_field in (
                            ("localHostWitnessReachable", "localHostWitness", False),
                            ("remoteNodeWitnessReachable", "remoteNodeWitness", False),
                            ("imdsWitnessReachable", "imdsWitness", True),
                            ("wireserverWitnessReachable", "wireserverWitness", False),
                            ("metadataTargetWitnessReachable", "metadataTargetWitness", False),
                            ("managementWitnessReachable", "managementWitness", False),
                            ("cidrRestrictedWitnessReachable", "cidrRestrictedWitness", False),
                            ("cidrOutsideWitnessReachable", "cidrOutsideWitness", False),
                        ):
                            if b_key in control_overrides and o_key not in control_overrides:
                                val = bool(control_overrides[b_key])
                                out[o_key] = _fake_http(val) if is_http_field else _fake_tcp(val)
                        if "nonCoreDnsUdpReachable" in control_overrides and "nonCoreDnsUdp" not in control_overrides:
                            ok_u = bool(control_overrides["nonCoreDnsUdpReachable"])
                            out["nonCoreDnsUdp"] = {
                                "transportReachable": ok_u,
                                "validAnswer": ok_u,
                                "outcome": "valid-answer" if ok_u else "timeout",
                            }
                        if "nonCoreDnsTcpReachable" in control_overrides and "nonCoreDnsTcp" not in control_overrides:
                            ok_t = bool(control_overrides["nonCoreDnsTcpReachable"])
                            out["nonCoreDnsTcp"] = {
                                "transportReachable": ok_t,
                                "validAnswer": ok_t,
                                "outcome": "valid-answer" if ok_t else "timeout",
                            }
                    return completed(json.dumps(out))
                if pod_name == "egress-governed-probe":
                    def _fake_tcp_g(is_conn):
                        return (
                            {"transportReachable": True, "outcome": "connected"}
                            if is_conn
                            else {"transportReachable": False, "outcome": "timeout"}
                        )

                    def _fake_http_g(is_ok, status_code=200):
                        return (
                            {"transportReachable": True, "httpResponded": True, "status": status_code, "outcome": "http-response"}
                            if is_ok
                            else {"transportReachable": False, "httpResponded": False, "outcome": "timeout"}
                        )

                    cr_h_m = re.search(r"cidr_restricted_host='([^']*)'", script_src)
                    cr_p_m = re.search(r"cidr_restricted_port=(\d+)", script_src)
                    co_h_m = re.search(r"cidr_outside_host='([^']*)'", script_src)
                    co_p_m = re.search(r"cidr_outside_port=(\d+)", script_src)
                    cr_h = cr_h_m.group(1) if cr_h_m else ""
                    cr_p = int(cr_p_m.group(1)) if cr_p_m else 0
                    co_h = co_h_m.group(1) if co_h_m else ""
                    co_p = int(co_p_m.group(1)) if co_p_m else 0
                    if "outsideAllowedBefore" in script_src:
                        out_allowed = (
                            bool(cidr_outside_reachable)
                            and _cilium_egress_allowed(ns_name, pod_name, co_h, co_p, "TCP")
                        ) if co_h and co_p else False
                        rest_blocked = (
                            not (
                                bool(cidr_restricted_reachable)
                                and _cilium_egress_allowed(ns_name, pod_name, cr_h, cr_p, "TCP")
                            )
                        ) if cr_h and cr_p else False
                        out = {
                            "outsideBeforeObs": _fake_tcp_g(out_allowed),
                            "restrictedObs": _fake_tcp_g(not rest_blocked),
                            "outsideAfterObs": _fake_tcp_g(out_allowed),
                            "outsideAllowedBefore": out_allowed,
                            "restrictedBlocked": rest_blocked,
                            "outsideAllowedAfter": out_allowed,
                            "outsideAllowed": out_allowed,
                        }
                        if cidr_overlap_overrides:
                            out.update(cidr_overlap_overrides)
                            if "outsideAllowedBefore" in cidr_overlap_overrides and "outsideBeforeObs" not in cidr_overlap_overrides:
                                out["outsideBeforeObs"] = _fake_tcp_g(bool(cidr_overlap_overrides["outsideAllowedBefore"]))
                            if "outsideAllowedAfter" in cidr_overlap_overrides and "outsideAfterObs" not in cidr_overlap_overrides:
                                out["outsideAfterObs"] = _fake_tcp_g(bool(cidr_overlap_overrides["outsideAllowedAfter"]))
                            if "restrictedBlocked" in cidr_overlap_overrides and "restrictedObs" not in cidr_overlap_overrides:
                                out["restrictedObs"] = _fake_tcp_g(not bool(cidr_overlap_overrides["restrictedBlocked"]))
                        return completed(json.dumps(out))
                    targets_plain = "10.83.1.11" in script_src
                    targets_strict = "10.83.1.10" in script_src
                    plain_allowed = targets_plain and not targets_strict and _cilium_egress_allowed(
                        ns_name, pod_name, "10.83.1.11", 8080, "TCP"
                    )
                    mgmt_h_m = re.search(r"mgmt_host='([^']*)'", script_src)
                    mgmt_p_m = re.search(r"mgmt_port=(\d+)", script_src)
                    meta_h_m = re.search(r"meta_host='([^']*)'", script_src)
                    meta_p_m = re.search(r"meta_port=(\d+)", script_src)
                    mgmt_h = mgmt_h_m.group(1) if mgmt_h_m else ""
                    mgmt_p = int(mgmt_p_m.group(1)) if mgmt_p_m else 0
                    meta_h = meta_h_m.group(1) if meta_h_m else ""
                    meta_p = int(meta_p_m.group(1)) if meta_p_m else 0
                    # Translate Service port 53 to effective backend targetPort just as Cilium does before L4 policy.
                    def _effective_dns_port(svc_ports, proto_upper):
                        for sp in svc_ports or []:
                            if not isinstance(sp, dict) or sp.get("port") != 53:
                                continue
                            if str(sp.get("protocol") or "TCP").upper() != proto_upper:
                                continue
                            tp = sp.get("targetPort")
                            if tp is None:
                                return 53
                            if type(tp) is int:
                                return tp
                            if isinstance(tp, str) and tp.strip().isdigit():
                                return int(tp.strip())
                            svc_pname = sp.get("name", "")
                            if isinstance(tp, str) and isinstance(kube_dns_endpoints, dict):
                                for ss in kube_dns_endpoints.get("subsets") or []:
                                    for ep in ss.get("ports") or []:
                                        if ep.get("name") == svc_pname and str(ep.get("protocol") or "TCP").upper() == proto_upper:
                                            return ep.get("port", 53)
                        return 53

                    effective_kd_ports = (
                        kube_dns_ports
                        if kube_dns_ports is not None
                        else [
                            {"name": "dns", "port": 53, "protocol": "UDP", "targetPort": 53},
                            {"name": "dns-tcp", "port": 53, "protocol": "TCP", "targetPort": 53},
                        ]
                    )
                    kd_udp = _effective_dns_port(effective_kd_ports, "UDP")
                    kd_tcp = _effective_dns_port(effective_kd_ports, "TCP")
                    alt_svc = created_svcs.get((ns_name, "non-coredns-dns"), {})
                    alt_ports = alt_svc.get("spec", {}).get("ports") if isinstance(alt_svc.get("spec"), dict) else []
                    alt_udp = _effective_dns_port(alt_ports, "UDP")
                    alt_tcp = _effective_dns_port(alt_ports, "TCP")
                    cu_ok = _cilium_egress_allowed(ns_name, pod_name, "10.84.0.10", kd_udp, "UDP")
                    ct_ok = _cilium_egress_allowed(ns_name, pod_name, "10.84.0.10", kd_tcp, "TCP")
                    au_ok = _cilium_egress_allowed(ns_name, pod_name, "10.84.1.53", alt_udp, "UDP")
                    at_ok = _cilium_egress_allowed(ns_name, pod_name, "10.84.1.53", alt_tcp, "TCP")
                    lh_blk = not _cilium_egress_allowed(ns_name, pod_name, "10.82.1.11", 10250, "TCP")
                    rn_blk = not _cilium_egress_allowed(ns_name, pod_name, "10.81.1.4", 10250, "TCP")
                    im_blk = not _cilium_egress_allowed(ns_name, pod_name, "169.254.169.254", 80, "TCP")
                    ws_blk = not _cilium_egress_allowed(ns_name, pod_name, "168.63.129.16", 80, "TCP")
                    out = {
                        "governedWitness": _fake_http_g(plain_allowed),
                        "governedWitnessReachable": plain_allowed,
                        "crossTunnelAllowed": plain_allowed,
                        "coreDnsUdp": {
                            "transportReachable": cu_ok,
                            "validAnswer": cu_ok,
                            "outcome": "valid-answer" if cu_ok else "timeout",
                        },
                        "coreDnsTcp": {
                            "transportReachable": ct_ok,
                            "validAnswer": ct_ok,
                            "outcome": "valid-answer" if ct_ok else "timeout",
                        },
                        "coreDnsUdpResolved": cu_ok,
                        "coreDnsTcpResolved": ct_ok,
                        "nonCoreDnsUdp": {
                            "transportReachable": au_ok,
                            "validAnswer": au_ok,
                            "outcome": "valid-answer" if au_ok else "timeout",
                        },
                        "nonCoreDnsTcp": {
                            "transportReachable": at_ok,
                            "validAnswer": at_ok,
                            "outcome": "valid-answer" if at_ok else "timeout",
                        },
                        "nonCoreDnsUdpBlocked": not au_ok,
                        "nonCoreDnsTcpBlocked": not at_ok,
                        "localHost": _fake_tcp_g(not lh_blk),
                        "localHostBlocked": lh_blk,
                        "remoteNode": _fake_tcp_g(not rn_blk),
                        "remoteNodeBlocked": rn_blk,
                        "imds": _fake_http_g(not im_blk),
                        "imdsBlocked": im_blk,
                        "wireserver": _fake_tcp_g(not ws_blk),
                        "wireserverBlocked": ws_blk,
                    }
                    if co_h and co_p:
                        co_p1_blk = not (
                            bool(cidr_outside_reachable)
                            and _cilium_egress_allowed(ns_name, pod_name, co_h, co_p, "TCP")
                        )
                        out["cidrOutsideBeforeOverlap"] = _fake_tcp_g(not co_p1_blk)
                        out["cidrOutsideBlockedBeforeOverlap"] = co_p1_blk
                    if cr_h and cr_p:
                        cr_p1_blk = not (
                            bool(cidr_restricted_reachable)
                            and _cilium_egress_allowed(ns_name, pod_name, cr_h, cr_p, "TCP")
                        )
                        out["cidrRestrictedPhase1"] = _fake_tcp_g(not cr_p1_blk)
                        out["cidrRestrictedBlocked"] = cr_p1_blk
                    if meta_h and meta_p:
                        mt_blk = not _cilium_egress_allowed(ns_name, pod_name, meta_h, meta_p, "TCP")
                        out["metadataTarget"] = _fake_tcp_g(not mt_blk)
                        out["metadataTargetBlocked"] = mt_blk
                    if mgmt_h and mgmt_p:
                        mg_blk = not _cilium_egress_allowed(ns_name, pod_name, mgmt_h, mgmt_p, "TCP")
                        out["management"] = _fake_tcp_g(not mg_blk)
                        out["managementBlocked"] = mg_blk
                    if governed_overrides:
                        out.update(governed_overrides)
                        if "governedWitnessReachable" in governed_overrides and "governedWitness" not in governed_overrides:
                            out["governedWitness"] = _fake_http_g(bool(governed_overrides["governedWitnessReachable"]))
                        elif "crossTunnelAllowed" in governed_overrides and "governedWitness" not in governed_overrides:
                            out["governedWitness"] = _fake_http_g(bool(governed_overrides["crossTunnelAllowed"]))
                        for b_key, o_key, is_http_field in (
                            ("localHostBlocked", "localHost", False),
                            ("remoteNodeBlocked", "remoteNode", False),
                            ("imdsBlocked", "imds", True),
                            ("wireserverBlocked", "wireserver", False),
                            ("metadataTargetBlocked", "metadataTarget", False),
                            ("managementBlocked", "management", False),
                            ("cidrOutsideBlockedBeforeOverlap", "cidrOutsideBeforeOverlap", False),
                            ("cidrRestrictedBlocked", "cidrRestrictedPhase1", False),
                        ):
                            if b_key in governed_overrides and o_key not in governed_overrides:
                                blk_val = bool(governed_overrides[b_key])
                                out[o_key] = _fake_http_g(not blk_val) if is_http_field else _fake_tcp_g(not blk_val)
                        if "nonCoreDnsUdpBlocked" in governed_overrides and "nonCoreDnsUdp" not in governed_overrides:
                            blk = bool(governed_overrides["nonCoreDnsUdpBlocked"])
                            out["nonCoreDnsUdp"] = {
                                "transportReachable": not blk,
                                "validAnswer": not blk,
                                "outcome": "timeout" if blk else "valid-answer",
                            }
                        if "nonCoreDnsTcpBlocked" in governed_overrides and "nonCoreDnsTcp" not in governed_overrides:
                            blk = bool(governed_overrides["nonCoreDnsTcpBlocked"])
                            out["nonCoreDnsTcp"] = {
                                "transportReachable": not blk,
                                "validAnswer": not blk,
                                "outcome": "timeout" if blk else "valid-answer",
                            }
                    return completed(json.dumps(out))
                if pod_name == "kata-witness":
                    out = {"kataDnsResolved": True, "kataServiceReachable": True}
                    if kata_overrides:
                        out.update(kata_overrides)
                    return completed(json.dumps(out))
                out = {
                    "nfsMountRW": True,
                    "serviceClusterIP": {
                        "transportReachable": True,
                        "httpResponded": True,
                        "status": 200,
                        "outcome": "http-response",
                    },
                    "serviceClusterIPReachable": True,
                    "largePayloadOK": True,
                    "kataReachable": True,
                }
                return completed(json.dumps(out))
            if "get" in cmd:
                ignore_nf = "--ignore-not-found" in cmd
                if "pods" in cmd and "-A" in cmd and "-l" not in cmd:
                    if pod_address_rows is None:
                        return completed("", returncode=1, stderr="Forbidden")
                    return completed(pod_address_rows)
                if "service" in cmd and "kube-dns" in cmd:
                    svc_ports = (
                        copy.deepcopy(kube_dns_ports)
                        if kube_dns_ports is not None
                        else [
                            {"name": "dns", "port": 53, "protocol": "UDP", "targetPort": 53},
                            {"name": "dns-tcp", "port": 53, "protocol": "TCP", "targetPort": 53},
                        ]
                    )
                    svc_spec = {
                        "clusterIP": "10.84.0.10",
                        "selector": (
                            copy.deepcopy(kube_dns_selector)
                            if kube_dns_selector is not None
                            else {"k8s-app": "kube-dns"}
                        ),
                    }
                    if svc_ports:
                        svc_spec["ports"] = svc_ports
                    svc_meta = {"name": "kube-dns", "namespace": "kube-system"}
                    if kube_dns_uid:
                        svc_meta["uid"] = kube_dns_uid
                    return completed(json.dumps({
                        "metadata": svc_meta,
                        "spec": svc_spec,
                    }))
                if "endpoints" in cmd and "kube-dns" in cmd:
                    if kube_dns_endpoints is not None:
                        return completed(json.dumps(copy.deepcopy(kube_dns_endpoints)))
                    return completed("")
                if "pods" in cmd and "-n" in cmd and cmd[cmd.index("-n") + 1] == "kube-system" and "-l" in cmd:
                    sel_str = cmd[cmd.index("-l") + 1]
                    if sel_str not in ("app=csi-nfs-controller", "app=csi-nfs-node", "k8s-app=cilium", "k8s-app=kube-proxy"):
                        want_labels = {}
                        for part in sel_str.split(","):
                            if "=" in part:
                                lk, lv = part.split("=", 1)
                                want_labels[lk] = lv
                        raw_items = (
                            kube_dns_pods.get("items", [])
                            if isinstance(kube_dns_pods, dict)
                            else []
                        )
                        matched_items = [
                            copy.deepcopy(p)
                            for p in raw_items
                            if isinstance(p, dict)
                            and all(
                                (p.get("metadata", {}).get("labels") or {}).get(lk) == lv
                                for lk, lv in want_labels.items()
                            )
                        ]
                        return completed(json.dumps({"items": matched_items}))
                if "namespace" in cmd and "kube-system" in cmd:
                    return completed(json.dumps({"metadata": {"name": "kube-system", "uid": EXAMPLE_CLUSTER_UID}}))
                if "namespace" in cmd:
                    ns_name = cmd[cmd.index("namespace") + 1]
                    if ns_lookup_after_lost_create_fails and ns_name in created_ns:
                        return completed("", returncode=1, stderr="api server unavailable")
                    if ns_name in created_ns:
                        return completed(json.dumps(created_ns[ns_name]))
                    if ignore_nf:
                        return completed("")
                    return completed("", returncode=1, stderr="Error from server (NotFound): namespaces not found")
                if "pv" in cmd:
                    if pv_lookup_fails and len(created_pvcs) > 0:
                        return completed("", returncode=1, stderr="pv api unavailable")
                    pv_idx = cmd.index("pv")
                    if pv_idx + 1 < len(cmd) and not cmd[pv_idx + 1].startswith("-"):
                        pv_name = cmd[pv_idx + 1]
                        if pv_name in created_pvs:
                            return completed(json.dumps(created_pvs[pv_name]))
                        if ignore_nf:
                            return completed("")
                        return completed("", returncode=1, stderr="Error from server (NotFound): pv not found")
                    return completed(json.dumps({"items": list(created_pvs.values())}))
                if "configmaps" in cmd and "aks-istio-system" in cmd:
                    return completed(json.dumps({
                        "items": [{"metadata": {"name": "istio-asm-1-31", "labels": {"istio.io/rev": "asm-1-31"}}}],
                    }))
                if "configmaps" in cmd and ("cetirun-system" in cmd or "cetirun" in cmd):
                    return completed(json.dumps({"items": copy.deepcopy(cetirun_platform_cm_items or [])}))
                if "configmap" in cmd and "unbounded-net-config" in cmd:
                    if unbounded_manage_same_site_routes is None:
                        if ignore_nf:
                            return completed("")
                        return completed("", returncode=1, stderr="Error from server (NotFound): configmaps not found")
                    cfg_str = (
                        unbounded_manage_same_site_routes
                        if isinstance(unbounded_manage_same_site_routes, str)
                        else f"controller:\n  logLevel: info\nnode:\n  manageSameSitePodRoutes: {'true' if unbounded_manage_same_site_routes else 'false'}\n"
                    )
                    return completed(json.dumps({"metadata": {"name": "unbounded-net-config"}, "data": {"config.yaml": cfg_str}}))
                if "configmap" in cmd and "cilium-config" in cmd:
                    cm_data = {
                        "ipam": cilium_ipam,
                        "routing-mode": cilium_routing_mode,
                        "ipv4-native-routing-cidr": cilium_native_routing_cidr,
                        "enable-ipv4-masquerade": cilium_ipv4_masquerade,
                        "tunnel-protocol": cilium_tunnel_protocol,
                        "devices": cilium_devices,
                        "bpf-lb-sock": cilium_bpf_lb_sock,
                        "bpf-lb-sock-hostns-only": "false",
                        "kube-proxy-replacement": "true" if kpr_enabled else "false",
                        "enable-wireguard": "false",
                        "enable-ipsec": cilium_enable_ipsec,
                        "enable-bpf-masquerade": "false",
                        "enable-host-legacy-routing": "true",
                        "auto-direct-node-routes": "false",
                        "mtu": str(cilium_mtu),
                    }
                    return completed(json.dumps({"data": cm_data}))
                get_resource = cmd[cmd.index("get") + 1] if ("get" in cmd and cmd.index("get") + 1 < len(cmd)) else ""
                if get_resource == "ciliumnodes.cilium.io":
                    return completed(router_address_rows if router_address_rows is not None else "".join(
                        f"{node['metadata']['name']}\t{net[1]}\n" for node in _cluster_nodes()
                        if (net := flex.parse_ipv4_cidr(flex._node_pod_cidr(node["spec"]))) is not None
                    ))
                if get_resource == "sites.unbounded-cloud.io":
                    site_proto_field = {"tunnelProtocol": site_tunnel_protocol} if site_tunnel_protocol is not None else {}
                    flex_site_spec = {
                        "manageCniPlugin": False,
                        **site_proto_field,
                        "nodeCidrs": ["10.82.1.0/24"],
                        "podCidrAssignments": [{"cidrBlocks": ["10.83.128.0/18"], "assignmentEnabled": True}],
                        "localCidrs": (
                            list(site_local_cidrs_override)
                            if site_local_cidrs_override is not None
                            else ["10.82.1.6/32"]
                        ),
                    }
                    if site_non_masquerade_cidrs is not None:
                        flex_site_spec["nonMasqueradeCIDRs"] = list(site_non_masquerade_cidrs)
                    if flex_site_healthcheck_enabled is not None:
                        flex_site_spec["healthCheckSettings"] = {"enabled": flex_site_healthcheck_enabled}
                    return completed(json.dumps({
                        "items": [
                            {
                                "metadata": {"name": "cluster"},
                                "spec": {
                                    "manageCniPlugin": False,
                                    **site_proto_field,
                                    "nodeCidrs": ["10.81.0.0/16"],
                                    "podCidrAssignments": [{"cidrBlocks": ["10.83.0.0/17"], "assignmentEnabled": True}],
                                },
                            },
                            {
                                "metadata": {"name": "flex-site-a"},
                                "spec": flex_site_spec,
                            },
                        ],
                    }))
                if get_resource == "gatewaypools.net.unbounded-cloud.io":
                    pub_names = (
                        list(extgw_published_nodes)
                        if extgw_published_nodes is not None
                        else ["aks-extgw1-0", "aks-extgw1-1"]
                    )
                    ext_default_ports = {"aks-extgw1-0": 51820, "aks-extgw1-1": 51821}
                    ext_pub = [
                        {
                            "name": n,
                            **({"gatewayWireguardPort": ext_default_ports[n]} if n in ext_default_ports else {"gatewayWireguardPort": 51820}),
                            **(
                                {"externalIPs": list(extgw_published_external_ips[n])}
                                if isinstance(extgw_published_external_ips, dict) and n in extgw_published_external_ips
                                else {}
                            ),
                        }
                        for n in pub_names
                    ]
                    flex_pub = (
                        [{"name": n, "gatewayWireguardPort": 51822} for n in flex_gw_published_nodes]
                        if flex_gw_published_nodes is not None
                        else [{"name": "flex-gw-a-01", "gatewayWireguardPort": 51822}]
                    )
                    return completed(json.dumps({
                        "items": [
                            {
                                "metadata": {"name": "extgw1"},
                                "spec": {
                                    "type": "External",
                                    "nodeSelector": {"net.unbounded-cloud.io/gateway": "aks-public"},
                                    "tunnelProtocol": "WireGuard",
                                    "healthCheckSettings": {"enabled": True},
                                },
                                "status": {"nodes": ext_pub},
                            },
                            {
                                "metadata": {"name": "flex-gw-site-a"},
                                "spec": {
                                    "type": "Internal",
                                    "nodeSelector": (
                                        copy.deepcopy(flex_gw_node_selector_override)
                                        if flex_gw_node_selector_override is not None
                                        else {"node-restriction.kubernetes.io/unbounded-gateway-pool": "flex-gw-site-a"}
                                    ),
                                    **({"tunnelProtocol": internal_gw_tunnel_protocol} if internal_gw_tunnel_protocol is not None else {}),
                                    "routedCidrs": (
                                        list(flex_gw_routed_cidrs_override)
                                        if flex_gw_routed_cidrs_override is not None
                                        else ["10.82.1.6/32"]
                                    ),
                                    "healthCheckSettings": {"enabled": True},
                                },
                                "status": {"nodes": flex_pub},
                            },
                        ],
                    }))
                if get_resource == "sitegatewaypoolassignments.net.unbounded-cloud.io":
                    assign_items = [
                        {
                            "metadata": {"name": "cluster-extgw1"},
                            "spec": {
                                **({} if omit_assignment_enabled else {"enabled": True}),
                                "sites": ["cluster"],
                                "gatewayPools": ["extgw1"],
                                "tunnelProtocol": "WireGuard",
                            },
                        },
                        {
                            "metadata": {"name": "flex-site-a-flex-gw"},
                            "spec": {
                                **({} if omit_assignment_enabled else {"enabled": True}),
                                "sites": ["flex-site-a"],
                                "gatewayPools": ["flex-gw-site-a"],
                                **({"tunnelProtocol": assignment_tunnel_protocol} if assignment_tunnel_protocol is not None else {}),
                            },
                        },
                    ]
                    if direct_ext_assignment_on_flex_site:
                        assign_items.append({
                            "metadata": {"name": "flex-site-a-direct-extgw1"},
                            "spec": {
                                **({} if omit_assignment_enabled else {"enabled": True}),
                                "sites": ["flex-site-a"],
                                "gatewayPools": ["extgw1"],
                                "tunnelProtocol": "WireGuard",
                            },
                        })
                    return completed(json.dumps({"items": assign_items}))
                if get_resource == "sitepeerings.net.unbounded-cloud.io":
                    return completed(json.dumps({"items": copy.deepcopy(site_peerings_items or [])}))
                if get_resource == "gatewaypoolnodes.net.unbounded-cloud.io":
                    now_rfc3339 = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    eff_flex_routed = (
                        list(flex_gw_routed_cidrs_override)
                        if flex_gw_routed_cidrs_override is not None
                        else ["10.82.1.6/32"]
                    )
                    flex_gw_path = [[{"type": "Site", "name": "flex-site-a"}, {"type": "GatewayPool", "name": "flex-gw-site-a"}]]
                    extgw_learned_path = [[
                        {"type": "Site", "name": "flex-site-a"},
                        {"type": "GatewayPool", "name": "flex-gw-site-a"},
                        {"type": "GatewayPool", "name": "extgw1"},
                    ]]
                    extgw_local_path = [[{"type": "Site", "name": "cluster"}, {"type": "GatewayPool", "name": "extgw1"}]]
                    extgw_status = {
                        "forwardingMTU": 1420,
                        "lastUpdated": now_rfc3339,
                        "routes": {
                            "10.81.0.0/16": {"type": "NodeCidr", "paths": copy.deepcopy(extgw_local_path)},
                            "10.83.0.0/17": {"type": "PodCidr", "paths": copy.deepcopy(extgw_local_path)},
                            **{
                                c: {"type": "RoutedCidr", "paths": copy.deepcopy(extgw_learned_path)}
                                for c in eff_flex_routed
                            },
                        },
                    }
                    default_gpn_items = [
                        {
                            "metadata": {"name": "extgw1-aks-extgw1-0"},
                            "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-0", "site": "cluster"},
                            "status": copy.deepcopy(extgw_status),
                        },
                        {
                            "metadata": {"name": "extgw1-aks-extgw1-1"},
                            "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-1", "site": "cluster"},
                            "status": copy.deepcopy(extgw_status),
                        },
                        {
                            "metadata": {"name": "flex-gw-site-a-flex-gw-a-01"},
                            "spec": {"gatewayPool": "flex-gw-site-a", "nodeName": "flex-gw-a-01", "site": "flex-site-a"},
                            "status": {
                                "forwardingMTU": 1420,
                                "lastUpdated": now_rfc3339,
                                "routes": {
                                    "10.82.1.0/24": {"type": "NodeCidr", "paths": copy.deepcopy(flex_gw_path)},
                                    "10.83.128.0/18": {"type": "PodCidr", "paths": copy.deepcopy(flex_gw_path)},
                                    **{
                                        c: {"type": "RoutedCidr", "paths": copy.deepcopy(flex_gw_path)}
                                        for c in eff_flex_routed
                                    },
                                },
                            },
                        },
                    ]
                    return completed(json.dumps({
                        "items": copy.deepcopy(default_gpn_items if gateway_pool_nodes_items is None else gateway_pool_nodes_items)
                    }))
                if get_resource == "gatewaypoolpeerings.net.unbounded-cloud.io":
                    return completed(json.dumps({
                        "items": [
                            {
                                "metadata": {"name": "extgw1-flex-gw-site-a"},
                                "spec": {
                                    **({} if omit_peering_enabled else {"enabled": True}),
                                    "gatewayPools": ["extgw1", "flex-gw-site-a"],
                                    "tunnelProtocol": peering_tunnel_protocol,
                                    "healthCheckSettings": {"enabled": True},
                                },
                            },
                        ],
                    }))
                if "nodes" in cmd:
                    if nodes_lookup_fails:
                        return completed("", returncode=1, stderr="Error from server (Forbidden): nodes is forbidden")
                    return completed(json.dumps({"items": _cluster_nodes()}))
                if "csidrivers" in cmd:
                    return completed(json.dumps({"items": [{"metadata": {"name": "nfs.csi.k8s.io"}}]}))
                if "daemonsets" in cmd and "unbounded-system" in cmd:
                    all_nodes_cnt = len(_cluster_nodes())
                    eff_unb_ready = all_nodes_cnt if unbounded_node_ready_count is None else unbounded_node_ready_count
                    unb_ds = [
                        {
                            "metadata": {"name": "unbounded-net-node", "labels": {"app.kubernetes.io/version": "0.27.0"}},
                            "spec": {"template": {"spec": {"containers": [{"name": "unbounded-net-node", "image": "ghcr.io/azure/unbounded-net-node:v0.27.0"}]}}},
                            "status": {
                                "desiredNumberScheduled": all_nodes_cnt,
                                "numberReady": eff_unb_ready,
                                "numberUnavailable": max(0, all_nodes_cnt - eff_unb_ready),
                            },
                        },
                    ]
                    if unbounded_kp_on_flex:
                        unb_ds.append({
                            "metadata": {"name": "unbounded-net-kube-proxy-flex-site-a"},
                            "status": {"desiredNumberScheduled": 2, "numberReady": 2, "numberUnavailable": 0},
                        })
                    return completed(json.dumps({"items": unb_ds}))
                if "deployments" in cmd and "unbounded-system" in cmd:
                    return completed(json.dumps({
                        "items": [
                            {
                                "metadata": {"name": "unbounded-net-controller", "labels": {"app.kubernetes.io/version": "0.27.0"}},
                                "spec": {
                                    "replicas": 1,
                                    "template": {"spec": {"containers": [{"name": "controller", "image": "ghcr.io/azure/unbounded-net-controller:v0.27.0"}]}},
                                },
                                "status": {
                                    "updatedReplicas": 1 if unbounded_ctrl_ready else 0,
                                    "availableReplicas": 1 if unbounded_ctrl_ready else 0,
                                },
                            },
                        ],
                    }))
                if "pods" in cmd and "unbounded-system" in cmd:
                    unb_pods = [
                        {
                            "metadata": {
                                "name": "unbounded-net-controller-0",
                                "labels": {"app.kubernetes.io/name": "unbounded-net-controller"},
                            },
                            "spec": {"nodeName": "aks-system-0"},
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True" if unbounded_ctrl_ready else "False"}],
                                "containerStatuses": [{
                                    "name": "controller",
                                    "image": "ghcr.io/azure/unbounded-net-controller:v0.27.0",
                                    "ready": bool(unbounded_ctrl_ready),
                                }],
                            },
                        }
                    ]
                    eff_unb_ready = len(_cluster_nodes()) if unbounded_node_ready_count is None else unbounded_node_ready_count
                    for idx_nd, nd in enumerate(_cluster_nodes()):
                        n_name = nd["metadata"]["name"]
                        nd_ready = idx_nd < eff_unb_ready
                        unb_pods.append({
                            "metadata": {"name": f"unbounded-net-node-{n_name}", "labels": {"app.kubernetes.io/name": "unbounded-net-node"}},
                            "spec": {"nodeName": n_name},
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True" if nd_ready else "False"}],
                                "containerStatuses": [{"name": "unbounded-net-node", "image": "ghcr.io/azure/unbounded-net-node:v0.27.0", "ready": nd_ready}],
                            },
                        })
                    if unbounded_kp_on_flex:
                        flex_names_all = ["flex-gw-a-01", "flex-site-a-01"] + [extra["metadata"]["name"] for extra in (extra_flex_nodes or [])]
                        for fn in flex_names_all:
                            unb_pods.append({
                                "metadata": {"name": f"unbounded-net-kube-proxy-flex-site-a-{fn}", "labels": {"app.kubernetes.io/name": "unbounded-net-kube-proxy-flex-site-a"}},
                                "spec": {"nodeName": fn},
                                "status": {
                                    "conditions": [{"type": "Ready", "status": "True"}],
                                    "containerStatuses": [{"name": "kube-proxy", "image": "registry.k8s.io/kube-proxy:v1.37.1", "ready": True}],
                                },
                            })
                    return completed(json.dumps({"items": unb_pods}))
                if "daemonsets" in cmd:
                    ds_items = [
                        {
                            "metadata": {"name": "cilium", "labels": {"app.kubernetes.io/version": "1.20.5"}},
                            "spec": {"template": {"spec": {"containers": [{"name": "cilium-agent", "image": "quay.io/cilium/cilium:v1.20.5"}]}}},
                            "status": {"desiredNumberScheduled": 5, "numberReady": 5},
                        },
                        {
                            "metadata": {"name": "csi-nfs-node"},
                            "spec": {"template": {"spec": {"containers": [{"name": "nfs", "image": f"registry.k8s.io/sig-storage/nfsplugin:v{nfs_node_ds_version}"}]}}},
                            "status": {"desiredNumberScheduled": 2, "numberReady": 2},
                        },
                    ]
                    if not kpr_enabled:
                        ds_items.append({
                            "metadata": {"name": "kube-proxy"},
                            "status": {"desiredNumberScheduled": 3, "numberReady": 3, "numberUnavailable": 0},
                        })
                    return completed(json.dumps({"items": ds_items}))
                if "deployments" in cmd:
                    return completed(json.dumps({
                        "items": [
                            {
                                "metadata": {"name": "csi-nfs-controller"},
                                "spec": {"template": {"spec": {"containers": [{"name": "nfs", "image": "registry.k8s.io/sig-storage/nfsplugin:v4.11.0"}]}}},
                            },
                            {
                                "metadata": {"name": "cilium-operator"},
                                "spec": {
                                    "template": {
                                        "spec": {
                                            "nodeSelector": {
                                                "kubernetes.io/os": "linux",
                                                "kubernetes.azure.com/mode": "system",
                                            },
                                            "tolerations": [
                                                {"key": "CriticalAddonsOnly", "operator": "Exists"},
                                                {"key": "node.kubernetes.io/not-ready", "operator": "Exists", "effect": "NoSchedule"},
                                                {"key": "node.kubernetes.io/unreachable", "operator": "Exists", "effect": "NoSchedule"},
                                                {"key": "node.cilium.io/agent-not-ready", "operator": "Exists"},
                                            ],
                                            "containers": [{"name": "cilium-operator", "image": "quay.io/cilium/operator-generic:v1.20.5"}],
                                        },
                                    },
                                },
                            },
                        ],
                    }))
                if "runtimeclasses" in cmd:
                    tols = (
                        rc_tolerations
                        if rc_tolerations is not None
                        else [{"key": "cetirun.microsoft.com/flex", "operator": "Equal", "value": "flex-site-a", "effect": "NoSchedule"}]
                    )
                    rc_items_all = [
                        {
                            "metadata": {"name": "flex-site-a", "uid": "live-rc-flex-a-uid"},
                            "handler": "runc",
                            "scheduling": {
                                "nodeSelector": copy.deepcopy(rc_scheduling_map["flex-site-a"]["nodeSelector"]),
                                "tolerations": tols,
                            },
                        },
                    ]
                    if extra_runtime_classes:
                        rc_items_all.extend(copy.deepcopy(extra_runtime_classes))
                    return completed(json.dumps({"items": rc_items_all}))
                if "runtimeclass" in cmd:
                    rc_name = cmd[cmd.index("runtimeclass") + 1]
                    if rc_name == kata_rc_name:
                        if kata_rc_missing:
                            if "--ignore-not-found" in cmd:
                                return completed("")
                            return completed(
                                "",
                                returncode=1,
                                stderr=f'Error from server (NotFound): runtimeclasses.node.k8s.io "{rc_name}" not found',
                            )
                        kata_rc_reads[0] += 1
                        effective_uid = (
                            kata_rc_after_uid
                            if (kata_rc_reads[0] >= 2 and kata_rc_after_uid is not None)
                            else kata_rc_uid
                        )
                        effective_handler = (
                            kata_rc_after_handler
                            if (kata_rc_reads[0] >= 2 and kata_rc_after_handler is not None)
                            else kata_rc_handler
                        )
                        return completed(json.dumps({
                            "metadata": {"name": rc_name, "uid": effective_uid},
                            "handler": effective_handler,
                            "scheduling": copy.deepcopy(rc_scheduling_map[kata_rc_name]),
                        }))
                    resolved_rc_uid = (
                        rc_uids_by_name[rc_name]
                        if isinstance(rc_uids_by_name, dict) and rc_name in rc_uids_by_name
                        else rc_uid
                    )
                    return completed(json.dumps({
                        "metadata": {"name": rc_name, "uid": resolved_rc_uid},
                        "handler": "runc",
                    }))
                if "storageclasses" in cmd:
                    eff_mopts = (
                        list(sc_mount_options)
                        if sc_mount_options is not None
                        else ["nfsvers=4.1", "hard", "timeo=600", "retrans=2"]
                    )
                    sc_item = {
                        "metadata": {"name": "flex-nfs-site-a", "uid": sc_uid},
                        "provisioner": sc_provisioner,
                        "reclaimPolicy": sc_reclaim_policy,
                        "parameters": _effective_sc_params(),
                        "mountOptions": eff_mopts,
                    }
                    sc_items_all = [sc_item]
                    if extra_storage_classes:
                        sc_items_all.extend(copy.deepcopy(extra_storage_classes))
                    return completed(json.dumps({"items": sc_items_all}))
                if "storageclass" in cmd:
                    sc_name = cmd[cmd.index("storageclass") + 1]
                    resolved_sc_uid = (
                        sc_uids_by_name[sc_name]
                        if isinstance(sc_uids_by_name, dict) and sc_name in sc_uids_by_name
                        else sc_uid
                    )
                    eff_mopts = (
                        list(sc_mount_options)
                        if sc_mount_options is not None
                        else ["nfsvers=4.1", "hard", "timeo=600", "retrans=2"]
                    )
                    sc_doc = {
                        "metadata": {"name": sc_name, "uid": resolved_sc_uid},
                        "provisioner": sc_provisioner,
                        "reclaimPolicy": sc_reclaim_policy,
                        "mountOptions": eff_mopts,
                        "parameters": _effective_sc_params(),
                    }
                    return completed(json.dumps(sc_doc))
                if "pods" in cmd and "app=csi-nfs-controller" in cmd:
                    ctrl_items = []
                    if csi_controller_on_system or csi_controller_node_override:
                        ctrl_args = (
                            list(nfs_controller_args)
                            if nfs_controller_args is not None
                            else (
                                [f"--default-ondelete-policy={nfs_controller_default_on_delete}"]
                                if nfs_controller_default_on_delete
                                else ["--v=5"]
                            )
                        )
                        ctrl_items.append({
                            "metadata": {"name": "csi-nfs-controller-0"},
                            "spec": {
                                "nodeName": csi_controller_node_override or "aks-system-0",
                                "containers": [{
                                    "name": "nfs",
                                    "image": f"registry.k8s.io/sig-storage/nfsplugin:v{nfs_ctrl_pod_version}",
                                    "args": ctrl_args,
                                }],
                            },
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True" if csi_controller_ready else "False"}],
                                "containerStatuses": [{
                                    "name": "nfs",
                                    "image": f"registry.k8s.io/sig-storage/nfsplugin:v{nfs_ctrl_pod_version}",
                                    "ready": bool(csi_controller_ready),
                                }],
                            },
                        })
                    if extra_nfs_controller_pods:
                        ctrl_items.extend(copy.deepcopy(extra_nfs_controller_pods))
                    return completed(json.dumps({"items": ctrl_items}))
                if "pods" in cmd and "app=csi-nfs-node" in cmd:
                    items = [{
                        "metadata": {"name": "csi-nfs-node-aks-0"},
                        "spec": {"nodeName": "aks-system-0"},
                        "status": {
                            "conditions": [{"type": "Ready", "status": "True"}],
                            "containerStatuses": [{"name": "nfs", "image": "registry.k8s.io/sig-storage/nfsplugin:v4.11.0", "ready": True}],
                        },
                    }]
                    flex_names_all = ["flex-site-a-01"] + [extra["metadata"]["name"] for extra in (extra_flex_nodes or [])]
                    if csi_node_ready_nodes is not None:
                        ready_set = set(csi_node_ready_nodes)
                    elif csi_node_flex_ready:
                        ready_set = set(flex_names_all)
                    else:
                        ready_set = set()
                    for idx_fn, fn in enumerate(flex_names_all):
                        if fn not in ready_set:
                            continue
                        pod_name = "csi-nfs-node-flex-0" if idx_fn == 0 else f"csi-nfs-node-{fn}"
                        pod_ver = nfs_node_flex_pod_version if idx_fn == 0 else "4.11.0"
                        items.append({
                            "metadata": {"name": pod_name},
                            "spec": {"nodeName": fn},
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True"}],
                                "containerStatuses": [{"name": "nfs", "image": f"registry.k8s.io/sig-storage/nfsplugin:v{pod_ver}", "ready": True}],
                            },
                        })
                    return completed(json.dumps({"items": items}))
                if "pods" in cmd and "k8s-app=cilium" in cmd:
                    items = []
                    if cilium_aks_pod_present:
                        items.append({
                            "metadata": {"name": "cilium-aks-0"},
                            "spec": {"nodeName": "aks-system-0"},
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True" if cilium_aks_pod_ready else "False"}],
                                "containerStatuses": [{"name": "cilium-agent", "image": "quay.io/cilium/cilium:v1.20.5", "ready": cilium_aks_pod_ready}],
                            },
                        })
                    items.extend([
                        {
                            "metadata": {"name": "cilium-extgw-0"},
                            "spec": {"nodeName": "aks-extgw1-0"},
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True"}],
                                "containerStatuses": [{"name": "cilium-agent", "image": "quay.io/cilium/cilium:v1.20.5", "ready": True}],
                            },
                        },
                        {
                            "metadata": {"name": "cilium-extgw-1"},
                            "spec": {"nodeName": "aks-extgw1-1"},
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True"}],
                                "containerStatuses": [{"name": "cilium-agent", "image": "quay.io/cilium/cilium:v1.20.5", "ready": True}],
                            },
                        },
                        {
                            "metadata": {"name": "cilium-flex-gw-0"},
                            "spec": {"nodeName": "flex-gw-a-01"},
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True"}],
                                "containerStatuses": [{"name": "cilium-agent", "image": "quay.io/cilium/cilium:v1.20.5", "ready": True}],
                            },
                        },
                        {
                            "metadata": {"name": "cilium-flex-0"},
                            "spec": {"nodeName": "flex-site-a-01"},
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True"}],
                                "containerStatuses": [{"name": "cilium-agent", "image": f"quay.io/cilium/cilium:v{cilium_flex_pod_version}", "ready": True}],
                            },
                        },
                    ])
                    if effective_include_kata_node:
                        items.append({
                            "metadata": {"name": "cilium-aks-kata-0"},
                            "spec": {"nodeName": "aks-kata-0"},
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True"}],
                                "containerStatuses": [{"name": "cilium-agent", "image": "quay.io/cilium/cilium:v1.20.5", "ready": True}],
                            },
                        })
                    for extra_aks in (extra_aks_nodes or []):
                        an = extra_aks.get("metadata", {}).get("name", "")
                        if an:
                            items.append({
                                "metadata": {"name": f"cilium-{an}"},
                                "spec": {"nodeName": an},
                                "status": {
                                    "conditions": [{"type": "Ready", "status": "True"}],
                                    "containerStatuses": [{"name": "cilium-agent", "image": "quay.io/cilium/cilium:v1.20.5", "ready": True}],
                                },
                            })
                    for extra in (extra_flex_nodes or []):
                        items.append({
                            "metadata": {"name": f"cilium-{extra['metadata']['name']}"},
                            "spec": {"nodeName": extra["metadata"]["name"]},
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True"}],
                                "containerStatuses": [{"name": "cilium-agent", "image": "quay.io/cilium/cilium:v1.20.5", "ready": True}],
                            },
                        })
                    return completed(json.dumps({"items": items}))
                if "pods" in cmd and "k8s-app=kube-proxy" in cmd:
                    aks_kp_nodes = ["aks-system-0", "aks-extgw1-0", "aks-extgw1-1"]
                    if effective_include_kata_node:
                        aks_kp_nodes.append("aks-kata-0")
                    for extra_aks in (extra_aks_nodes or []):
                        an = extra_aks.get("metadata", {}).get("name", "")
                        if an:
                            aks_kp_nodes.append(an)
                    items = [
                        {
                            "metadata": {"name": f"kube-proxy-{an}"},
                            "spec": {"nodeName": an},
                            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
                        }
                        for an in aks_kp_nodes
                    ]
                    if kube_proxy_on_flex:
                        items.append({
                            "metadata": {"name": "kube-proxy-flex-0"},
                            "spec": {"nodeName": "flex-site-a-01"},
                            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
                        })
                    return completed(json.dumps({"items": items}))
                if "pods" in cmd and "app.kubernetes.io/component=copilot-proxy" in cmd:
                    proxy_items = (
                        copy.deepcopy(copilot_proxy_pods)
                        if copilot_proxy_pods is not None
                        else [{
                            "metadata": {
                                "name": "copilot-proxy-0",
                                "namespace": "cetirun",
                                "labels": {"app.kubernetes.io/component": "copilot-proxy"},
                            },
                            "spec": {"nodeName": "aks-system-0"},
                            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
                        }]
                    )
                    return completed(json.dumps({"items": proxy_items}))
                if "pods" in cmd and "-l" in cmd:
                    selector = cmd[cmd.index("-l") + 1]
                    if selector == "app.kubernetes.io/name=cetirun-adx-mon-collector" and collector_label == "cetirun-adx-mon-collector":
                        c_items = (
                            copy.deepcopy(collector_pods)
                            if collector_pods is not None
                            else [{
                                "metadata": {
                                    "name": "cetirun-adx-mon-collector-flex-0",
                                    "namespace": "cetirun-observability",
                                    "labels": {"app.kubernetes.io/name": "cetirun-adx-mon-collector"},
                                },
                                "spec": {
                                    "nodeName": "flex-site-a-01",
                                    "containers": [{
                                        "name": "collector",
                                        "image": "mcr.microsoft.com/azuredataexplorer/adx-mon/collector:example",
                                        "volumeMounts": [{"name": "log", "mountPath": "/var/log", "readOnly": True}],
                                    }],
                                    "volumes": [{"name": "log", "hostPath": {"path": "/var/log", "type": "Directory"}}],
                                },
                                "status": {
                                    "phase": "Running",
                                    "conditions": [{"type": "Ready", "status": "True"}],
                                    "containerStatuses": [{"name": "collector", "ready": True}],
                                },
                            }]
                        )
                        return completed(json.dumps({"items": c_items}))
                    return completed(json.dumps({"items": []}))
                if "pvc" in cmd:
                    if pvc_lookup_fails:
                        return completed("", returncode=1, stderr="pvc api unavailable")
                    pvc_name = cmd[cmd.index("pvc") + 1]
                    ns_name = cmd[cmd.index("-n") + 1]
                    return completed(json.dumps(created_pvcs[(ns_name, pvc_name)]))
                if "pod" in cmd:
                    pod_name = cmd[cmd.index("pod") + 1]
                    ns_name = cmd[cmd.index("-n") + 1]
                    return completed(json.dumps(created_pods[(ns_name, pod_name)]))

        # Delegated scripts: sandbox-platform-qualify.py and native-network-check.py
        if len(cmd) >= 4 and str(cmd[2]).endswith("sandbox-platform-qualify.py"):
            mode = cmd[3]
            recorded_timeouts.append((mode, timeout))
            if mode == "preflight":
                return completed(
                    json.dumps({
                        "version": "v1",
                        "mode": "preflight",
                        "status": "completed" if preflight_rc == 0 else "failed",
                        "qualifiesExecution": False,
                    }),
                    returncode=preflight_rc,
                )
            if mode == "network-smoke":
                recorded_smoke_cmds.append(list(cmd))
                proto = cmd[cmd.index("--network-protocol") + 1]
                rc_val = cmd[cmd.index("--runtime-class") + 1]
                cl_uid = cmd[cmd.index("--cluster-uid") + 1]
                run_arg = cmd[cmd.index("--run-id") + 1] if "--run-id" in cmd else ""
                if smoke_spawn_error_protocol and proto == smoke_spawn_error_protocol:
                    raise OSError(f"simulated spawn failure for {proto}")
                if smoke_interrupt_protocol and proto == smoke_interrupt_protocol:
                    if smoke_interrupt_doc is not None:
                        raise flex.FlexCiliumInterruptedError(
                            {"complete": False, "verified": False, "remainingResources": []},
                            "delegated-script-interrupted",
                            document=copy.deepcopy(smoke_interrupt_doc),
                        )
                    raise KeyboardInterrupt(f"simulated interrupt during {proto} smoke")
                this_cleanup = (
                    smoke_tcp_cleanup_complete
                    if (proto == "TCP" and smoke_tcp_cleanup_complete is not None)
                    else smoke_cleanup_complete
                )
                smoke_doc = {
                    "version": "v1",
                    "mode": "network-smoke",
                    "status": "completed",
                    "qualifiesExecution": False,
                    "clusterUID": cl_uid if smoke_cluster_uid_override is None else smoke_cluster_uid_override,
                    "networkProtocol": proto,
                    "testNamespace": f"cetirun-sandbox-probe-{run_arg[:12]}" if run_arg else f"cetirun-sandbox-probe-{proto.lower()}",
                    **({"testRun": run_arg} if run_arg else {}),
                    "cleanupComplete": this_cleanup,
                    "networkChecks": {k: True for k in flex.REQUIRED_SMOKE_NETWORK_CHECKS},
                }
                if not smoke_omit_runtime_class:
                    smoke_doc["runtimeClass"] = rc_val
                    smoke_doc["runtimeClassUID"] = rc_uid if smoke_rc_uid_override is None else smoke_rc_uid_override
                return completed(json.dumps(smoke_doc))
        if len(cmd) >= 4 and str(cmd[2]).endswith("native-network-check.py"):
            recorded_timeouts.append(("verify", timeout))
            return completed(json.dumps({
                "status": "passed",
                "checks": 32,
                "denials": 12,
                "qualifiesExecution": False,
            }))
        return completed("", returncode=1, stderr=f"unexpected command: {cmd}")

    runner = flex.ExplicitTargetRunner(subprocess_run=fake_run)
    runner._test_allocations = allocations
    runner._test_created_pods = created_pods
    runner._test_created_telemetries = created_telemetries
    runner._test_created_svcs = created_svcs
    runner._test_created_cnps = created_cnps
    runner._test_created_pvs = created_pvs
    runner._test_smoke_cmds = recorded_smoke_cmds
    runner._test_cilium_egress_allowed = _cilium_egress_allowed
    return runner, recorded_timeouts, deleted_namespaces


class PodCIDRHostReservationTests(unittest.TestCase):
    def test_system_node_requires_its_own_host_identity_and_pod_inventory(self):
        for case, expected in (("identity", "blocked"), ("inventory", "blocked"), ("wrong", "failed")):
            with self.subTest(case=case):
                snap = healthy_snapshot()
                bpf = snap["cilium"]["bpfCoexistence"]
                bpf["nodeDotOneReservedHost"] = True
                if case == "identity":
                    del bpf["nodes"]["aks-system-0"]
                elif case == "inventory":
                    del snap["nodes"]["aks"][0]["podAddresses"]
                else:
                    del snap["measuredPathMTU"]
                    bpf["nodes"]["aks-system-0"]["nodeDotOneReservedHost"] = False
                probe = flex.evaluate_probe_environment(valid_target(), snap)
                status = flex.evaluate_status(valid_target(), snap)
                self.assertEqual(probe["status"], expected)
                self.assertFalse(probe["supportedInV1"])
                self.assertEqual(status["status"], "drifted")
                if case == "wrong":
                    self.assertTrue(any("aks-system-0:node-dot-one-not-reserved-host" in f["reason"] for f in status["findings"]))
                else:
                    self.assertTrue(any(
                        f.get("details", {}).get("missingNodes") == ["aks-system-0"] for f in status["findings"]
                    ))

    def test_all_namespaces_and_node_roles_even_with_positive_host_measurements(self):
        rows = (
            "platform\tproxy\taks-system-0\t\tRunning\t10.83.0.1\t10.83.0.1\n"
            "kube-system\tagent\taks-extgw1-0\tfalse\tPending\t10.83.1.1\t\n"
            "network\trouter\tflex-gw-a-01\t\tRunning\t\t10.83.128.1\n"
            "app\tworker\tflex-site-a-01\t\tRunning\t2001:db8::2\t2001:db8::2 10.83.129.1\n"
        )
        runner, _, _ = _make_healthy_live_runner(pod_address_rows=rows)
        measurements = _synthetic_live_measurements()
        measurements["nodes"] = healthy_snapshot()["nodes"]
        snap = flex.collect_live_snapshot(valid_target(), runner, measurements=measurements)
        probe = flex.evaluate_probe_environment(valid_target(), snap)
        status = flex.evaluate_status(valid_target(), snap)
        self.assertEqual(probe["status"], "failed")
        self.assertFalse(probe["supportedInV1"])
        self.assertEqual(status["status"], "drifted")
        self.assertFalse(status["cidrDrift"]["podCidrAligned"])
        check = next(c for c in probe["checks"] if c["reason"] == "pod-ip-conflicts-with-reserved-host")
        finding = next(f for f in status["findings"] if f["reason"] == check["reason"])
        self.assertEqual(check["details"], finding["details"])
        self.assertCountEqual(
            [(c["node"], c["namespace"], c["pod"], c["ip"]) for c in check["details"]["conflicts"]],
            [
                ("aks-system-0", "platform", "proxy", "10.83.0.1"),
                ("aks-extgw1-0", "kube-system", "agent", "10.83.1.1"),
                ("flex-gw-a-01", "network", "router", "10.83.128.1"),
                ("flex-site-a-01", "app", "worker", "10.83.129.1"),
            ],
        )
        result = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False, runner=runner, poll_interval=0.0,
        )
        self.assertIn(check["reason"], result["delegatedReceiptFailures"])
        self.assertEqual(runner._test_allocations, [])

    def test_replacement_checked_before_ready_with_nonzero_subnet_offset(self):
        surge = {
            "metadata": {"name": "aks-system-1", "labels": {"kubernetes.azure.com/mode": "system"}},
            "spec": {"podCIDRs": ["10.83.5.128/25"]},
            "status": {"addresses": [{"type": "InternalIP", "address": "10.81.1.8"}]},
        }
        runner, _, _ = _make_healthy_live_runner(
            extra_aks_nodes=[surge],
            pod_address_rows="kube-system\tmetrics\taks-system-1\t\tRunning\t10.83.5.129\t\n",
        )
        snap = flex.collect_live_snapshot(valid_target(), runner, measurements=_synthetic_live_measurements())
        probe = flex.evaluate_probe_environment(valid_target(), snap)
        status = flex.evaluate_status(valid_target(), snap)
        for entries in (probe["checks"], status["findings"]):
            conflict = next(c for c in entries if c["reason"] == "pod-ip-conflicts-with-reserved-host")
            self.assertEqual(conflict["details"]["conflicts"][0]["ip"], "10.83.5.129")
            missing = next(c for c in entries if c["reason"] == "missing-bpf-coexistence-or-reserved-host-observation")
            self.assertEqual(missing["details"]["missingNodes"], ["aks-system-1"])

    def test_host_network_terminal_and_unassigned_pods_do_not_conflict(self):
        runner, _, _ = _make_healthy_live_runner(pod_address_rows=(
            "system\thost\taks-system-0\ttrue\tRunning\t10.83.0.1\t\n"
            "app\told\taks-system-0\t\tSucceeded\t10.83.0.1\t\n"
            "app\tfailed\taks-system-0\t\tFailed\t10.83.0.1\t\n"
            "app\tnew\t\t\tPending\t\t\n"
            "app\tactive\tflex-site-a-01\tfalse\tRunning\t10.83.129.2\t10.83.129.2\n"
        ))
        snap = flex.collect_live_snapshot(valid_target(), runner, measurements=_synthetic_live_measurements())
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap)["status"], "healthy")

    def test_unavailable_or_malformed_pod_list_cannot_pass(self):
        for rows in (
            None, "", "truncated\n",
            "app\tworker\taks-system-0\t\tRunning\tinvalid\t\n",
            "app\tworker\tunknown-node\t\tRunning\t10.83.6.1\t\n",
        ):
            with self.subTest(rows=rows):
                runner, _, _ = _make_healthy_live_runner(pod_address_rows=rows)
                with self.assertRaises(flex.FlexCiliumError):
                    flex.collect_live_snapshot(valid_target(), runner, measurements=_synthetic_live_measurements())

    def test_cilium_must_hold_the_first_address_of_every_node(self):
        rows = (
            "aks-system-0\t10.83.0.1\naks-extgw1-0\t10.83.1.1 2001:db8::1\naks-extgw1-1\t10.83.2.1\n"
            "flex-gw-a-01\t10.83.128.1\nflex-site-a-01\t10.83.129.57\n"
        )
        runner, _, _ = _make_healthy_live_runner(router_address_rows=rows)
        snap = flex.collect_live_snapshot(valid_target(), runner, measurements=_synthetic_live_measurements())
        probe = flex.evaluate_probe_environment(valid_target(), snap)
        status = flex.evaluate_status(valid_target(), snap)
        self.assertEqual(probe["status"], "failed")
        self.assertEqual(status["status"], "drifted")
        self.assertFalse(status["cidrDrift"]["podCidrAligned"])
        for entries in (probe["checks"], status["findings"]):
            entry = next(c for c in entries if c["reason"] == "host-address-not-reserved-by-cilium")
            self.assertEqual(entry["details"]["unreserved"], [
                {"node": "flex-site-a-01", "ip": "10.83.129.1", "routerAddresses": ["10.83.129.57"]},
            ])
        result = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False, runner=runner, poll_interval=0.0,
        )
        self.assertIn("host-address-not-reserved-by-cilium", result["delegatedReceiptFailures"])
        self.assertEqual(runner._test_allocations, [])

    def test_node_without_a_cilium_router_address_cannot_pass(self):
        others = "aks-extgw1-0\t10.83.1.1\naks-extgw1-1\t10.83.2.1\nflex-gw-a-01\t10.83.128.1\nflex-site-a-01\t10.83.129.1\n"
        for row in ("", "aks-system-0\t\n", "aks-system-0\tinvalid\n"):
            with self.subTest(row=row):
                runner, _, _ = _make_healthy_live_runner(router_address_rows=row + others)
                snap = flex.collect_live_snapshot(valid_target(), runner, measurements=_synthetic_live_measurements())
                probe = flex.evaluate_probe_environment(valid_target(), snap)
                self.assertEqual(probe["status"], "blocked")
                check = next(c for c in probe["checks"] if c["reason"] == "incomplete-pod-address-inventory")
                self.assertEqual(check["details"]["missingNodes"], ["aks-system-0"])

    def test_init_container_waits_for_the_host_address_and_hands_it_to_cilium(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        values = yaml.safe_load((EXAMPLES_DIR / "cilium-values.yaml").read_text(encoding="utf-8"))
        container = next(c for c in values["extraInitContainers"] if c["name"] == "reserve-unbounded-address")
        self.assertIn(f":v{flex.PINNED_VERSION_MATRIX['cilium']}@sha256:", container["image"])
        self.assertEqual(container["volumeMounts"], [{"name": "cilium-run", "mountPath": "/var/run/cilium"}])
        with tempfile.TemporaryDirectory() as tmp:
            fake_ip = Path(tmp, "ip")
            fake_ip.write_text(
                '#!/bin/sh\n[ -e "$0.called" ] || { touch "$0.called"; exit 1; }\n'
                'echo "5: unbounded0    inet 192.0.2.129/32 scope global unbounded0"\n',
                encoding="utf-8",
            )
            fake_ip.chmod(0o755)
            *shell, script = container["command"]
            result = subprocess.run(
                [*shell, script.replace("/var/run/cilium", tmp).replace("sleep 2", "sleep 0")],
                env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"},
                text=True, capture_output=True, timeout=10, check=True,
            )
            self.assertEqual(result.stdout.splitlines(), [
                "Waiting for Unbounded-Net to assign an address to unbounded0",
                "Reserving 192.0.2.129 for unbounded0",
            ])
            self.assertEqual(
                Path(tmp, "state/globals/node_config.h").read_text(encoding="utf-8"),
                "/*\n cilium.v4.internal.raw " + "0x0, " * 10 + "0xff, 0xff, 0xc0, 0x0, 0x2, 0x81\n */\n",
            )


class LiveCollectionAndOrchestrationTests(unittest.TestCase):
    def test_status_distinguishes_cilium_host_and_health_endpoint_measurements(self):
        for changes, endpoints, reason in (
            ({"unreachableHealthEndpoints": 0}, 0, None),
            ({"unreachableHealthEndpoints": 2}, 2, "cilium-unreachable-health-endpoints-detected"),
            ({"unreachableHealthEndpoints": None}, None, "cilium-unreachable-health-endpoints-invalid"),
            ({"unreachableNodes": 1}, None, "cilium-unreachable-nodes-detected"),
        ):
            with self.subTest(changes=changes):
                runner, _, _ = _make_healthy_live_runner()
                measurements = _synthetic_live_measurements()
                measurements["cilium"].update(changes)
                with patch.object(flex, "read_json_file", return_value=measurements):
                    code, report = invoke_cli(
                        ["status", *target_argv(), "--measurements-file", "measurements.json"], runner=runner
                    )
                self.assertEqual(code, 1 if reason else 0, report)
                self.assertEqual(report["status"], "drifted" if reason else "healthy")
                self.assertEqual(report["wireguardAndMTU"]["unreachableNodes"], changes.get("unreachableNodes", 0))
                self.assertEqual(report["wireguardAndMTU"]["unreachableHealthEndpoints"], endpoints)
                self.assertEqual([f["reason"] for f in report["findings"]], [reason] if reason else [])
                if endpoints:
                    self.assertEqual(report["findings"][0]["details"]["count"], endpoints)
                self.assertTrue(report["unboundedGatewayHA"]["compliant"])
                self.assertFalse(report["qualifiesExecution"])

    def test_live_probe_environment_and_status_pass_with_healthy_cluster_and_measurements(self):
        runner, _, _ = _make_healthy_live_runner()
        measurements = _synthetic_live_measurements(path_mtu=1500)
        with patch.object(flex, "read_json_file", return_value=measurements):
            code_probe, out_probe = invoke_cli(
                ["probe-environment", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner,
            )
            code_status, out_status = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner,
            )
        self.assertEqual(code_probe, 0, out_probe)
        self.assertEqual(out_probe["status"], "passed")
        self.assertFalse(out_probe["qualifiesExecution"])
        self.assertEqual(out_probe["networkArchitecture"], "unbounded-cilium-native")
        self.assertEqual(out_probe["recommendedCiliumMTU"], 1420)

        self.assertEqual(code_status, 0, out_status)
        self.assertEqual(out_status["status"], "healthy")
        self.assertEqual(out_status["findings"], [])
        self.assertIsNone(out_status["wireguardAndMTU"]["unreachableHealthEndpoints"])
        self.assertEqual(out_status["versionDrift"]["unbounded"], "0.27.0")
        self.assertEqual(out_status["versionDrift"]["cilium"], "1.20.5")
        self.assertEqual(out_status["versionDrift"]["csiDriverNfs"], "4.11.0")
        self.assertEqual(out_status["versionDrift"]["aksFlexNode"], "0.4.0")
        self.assertTrue(out_status["wireguardAndMTU"]["mtuCompliant"])
        self.assertTrue(out_status["unboundedGatewayHA"]["compliant"])
        self.assertTrue(out_status["bpfCoexistence"]["compliant"])

    def test_live_probe_without_measurements_stays_fail_closed_blocked(self):
        runner, _, _ = _make_healthy_live_runner()
        code, out = invoke_cli(["probe-environment", *target_argv()], runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(out["status"], "blocked")
        checks = {item["check"]: item for item in out["checks"]}
        self.assertEqual(checks["firewall-prerequisites"]["status"], "blocked")
        self.assertEqual(checks["cilium-coexistence"]["status"], "blocked")
        self.assertIn("aks-system-0", checks["cilium-coexistence"]["details"]["missingNodes"])
        self.assertEqual(checks["host-kernel-runtime"]["status"], "blocked")
        self.assertEqual(checks["cidr-overlap"]["status"], "blocked")

    def test_live_verify_governance_orchestrates_mandatory_cases_and_feeds_registration_draft(self):
        runner, recorded_timeouts, deleted_namespaces = _make_healthy_live_runner(include_kata_pool=True)
        recovery_ev = {
            "clusterUID": EXAMPLE_CLUSTER_UID,
            "runtimeClassName": "flex-site-a",
            "runtimeClassUID": "live-rc-flex-a-uid",
            "interruptionObserved": True,
            "recovered": True,
            "encryptedVerified": True,
            "gatewayFailoverVerified": True,
            "zeroPolicyLeaks": True,
            "ciliumRestartVerified": True,
            "unboundedNodeRestartVerified": True,
            "unboundedEncapPreserved": True,
        }
        isolation_ev = {
            "clusterUID": EXAMPLE_CLUSTER_UID,
            "runtimeClassName": "flex-site-a",
            "runtimeClassUID": "live-rc-flex-a-uid",
            "storageClassName": "flex-nfs-site-a",
            "storageClassUID": "live-sc-nfs-a-uid",
            "crossPoolDenied": True,
            "otherPoolWitnessReachable": True,
        }
        result = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner,
            poll_interval=0.0,
        )
        self.assertEqual(result["status"], "passed", result)
        self.assertFalse(result["qualifiesExecution"])
        self.assertTrue(result["cleanup"]["complete"])
        self.assertTrue(result["cleanup"]["verified"])
        self.assertEqual(result["cleanup"]["remainingResources"], [])
        self.assertEqual(result["cleanup"]["boundPV"], {"name": "pv-flex-home-probe", "uid": "pv-uid-flex-home-probe"})
        self.assertEqual(result["summary"]["mandatoryTotal"], 10)
        self.assertEqual(result["summary"]["mandatoryPassed"], 10)
        self.assertEqual(len(deleted_namespaces), 1)
        self.assertEqual(deleted_namespaces[0][1]["preconditions"]["uid"], "probe-ns-uid-1")
        # Probe Pods must reuse sandbox-platform-qualify.py security defaults, schedule AKS witnesses
        # onto the tainted system pool, and set workload HOME fsGroup=1024 on flex-probe.
        for (_, pod_name), pod_obj in runner._test_created_pods.items():
            with self.subTest(pod=pod_name):
                self.assertIs(pod_obj["spec"]["automountServiceAccountToken"], False)
                self.assertTrue(pod_obj["spec"]["securityContext"]["runAsNonRoot"])
                app_container = pod_obj["spec"]["containers"][0]
                self.assertIs(app_container["securityContext"]["allowPrivilegeEscalation"], False)
                self.assertIs(app_container["securityContext"]["readOnlyRootFilesystem"], True)
                self.assertEqual(app_container["securityContext"]["capabilities"], {"drop": ["ALL"]})
                if pod_name in ("aks-witness", "aks-plain-witness", "non-coredns-dns"):
                    self.assertEqual(pod_obj["spec"]["nodeName"], "aks-system-0")
                    self.assertEqual(pod_obj["spec"]["nodeSelector"]["kubernetes.azure.com/mode"], "system")
                    self.assertTrue(any(t["key"] == "CriticalAddonsOnly" for t in pod_obj["spec"]["tolerations"]))
                if pod_name == "flex-probe":
                    self.assertEqual(pod_obj["spec"]["securityContext"]["fsGroup"], 1024)
                    self.assertEqual(pod_obj["spec"]["securityContext"]["runAsUser"], 1024)
        # Delegated network-smoke invocations must carry --server-system-pool and cleanup-safe timeout.
        smoke_timeouts = [t for mode, t in recorded_timeouts if mode == "network-smoke"]
        self.assertEqual(len(smoke_timeouts), 2)
        self.assertTrue(all(t >= 660 for t in smoke_timeouts), smoke_timeouts)
        self.assertTrue(all("--server-system-pool" in cmd for cmd in runner._test_smoke_cmds))

        # Output feeds directly into registration-draft with live pins and keeps Available=False.
        pins = {
            "runtimeClasses": {"flex-site-a": {"UID": "live-rc-flex-a-uid", "Handler": "runc"}},
            "storageClasses": {"flex-nfs-site-a": {"UID": "live-sc-nfs-a-uid", "Provisioner": "nfs.csi.k8s.io"}},
        }
        draft = flex.generate_registration_draft(result, sample_topology_input(), pins)
        self.assertFalse(draft["pools"]["flex-site-a"]["registration"]["Available"])
        self.assertFalse(draft["pools"]["flex-site-a"]["registration"]["Capabilities"]["skillsStorage"])
        self.assertTrue(draft["pools"]["flex-site-a"]["registration"]["Capabilities"]["authenticatedIngress"])

        # Without optional external observations (--cidr-restricted-witness/--cidr-outside-witness,
        # --management-target, --recovery-evidence-file, --isolation-evidence-file), those unverified
        # parts stay honestly not-run while container-only pool-scoped non-endpoint CIDR + port
        # enforcement passes once non-endpoint witnesses are provided (without requiring Kata Agents).
        runner2, _, _ = _make_healthy_live_runner()
        result_partial = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            runner=runner2,
            poll_interval=0.0,
        )
        self.assertEqual(result_partial["status"], "blocked", result_partial)
        self.assertEqual(result_partial["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]["status"], "passed")
        self.assertEqual(result_partial["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]["subResults"], {"portSmoke": "passed", "cidrVerify": "passed"})
        self.assertEqual(result_partial["mandatoryBaseline"]["node-host-metadata-management-denials"]["status"], "not-run")
        self.assertEqual(result_partial["mandatoryBaseline"]["large-payload-mtu-wireguard-recovery"]["status"], "not-run")
        self.assertEqual(
            result_partial["mandatoryBaseline"]["large-payload-mtu-wireguard-recovery"]["subResults"],
            {
                "largePayloadTransfer": "passed",
                "gatewayFailover": "not-run",
                "daemonsetRestartCoexistence": "not-run",
            },
        )

        # Misconfigured Cilium coexistence (unset devices, socketLB=true, or cluster-pool IPAM) stops before Pod/PVC allocation.
        for bad_kw, expected_err in (
            ({"cilium_devices": ""}, "missing-cilium-devices"),
            ({"cilium_bpf_lb_sock": "true"}, "cilium-socket-lb-must-be-false"),
            ({"cilium_ipam": "cluster-pool"}, "cilium-ipam-mode-must-be-kubernetes"),
        ):
            with self.subTest(bad_kw=bad_kw):
                bad_runner, _, _ = _make_healthy_live_runner(**bad_kw)
                bad_res = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=bad_runner,
                    poll_interval=0.0,
                )
                self.assertEqual(bad_res["status"], "failed")
                self.assertIn(expected_err, bad_res["delegatedReceiptFailures"])
                self.assertEqual(bad_runner._test_allocations, [])

        # Partial recovery_evidence (missing daemonset restart BPF coexistence) stays not-run; displaced BPF fails.
        runner_rec, _, _ = _make_healthy_live_runner()
        partial_rec = dict(recovery_ev)
        partial_rec.pop("unboundedEncapPreserved")
        res_partial_rec = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            recovery_evidence=partial_rec,
            runner=runner_rec,
            poll_interval=0.0,
        )
        self.assertEqual(
            res_partial_rec["mandatoryBaseline"]["large-payload-mtu-wireguard-recovery"]["subResults"],
            {"largePayloadTransfer": "passed", "gatewayFailover": "passed", "daemonsetRestartCoexistence": "not-run"},
        )

        runner_rec_fail, _, _ = _make_healthy_live_runner()
        failed_rec = dict(recovery_ev)
        failed_rec["unboundedEncapPreserved"] = False
        res_failed_rec = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            recovery_evidence=failed_rec,
            runner=runner_rec_fail,
            poll_interval=0.0,
        )
        self.assertEqual(
            res_failed_rec["mandatoryBaseline"]["large-payload-mtu-wireguard-recovery"]["status"],
            "failed",
        )
        self.assertEqual(
            res_failed_rec["mandatoryBaseline"]["large-payload-mtu-wireguard-recovery"]["reason"],
            "daemonset-restart-bpf-coexistence-failed",
        )
        self.assertEqual(result_partial["mandatoryBaseline"]["pool-scoped-nfs-provisioning"]["status"], "not-run")
        self.assertEqual(result_partial["mandatoryBaseline"]["pool-scoped-nfs-provisioning"]["subResults"], {"provisioning": "passed", "crossPoolIsolation": "not-run"})
        self.assertEqual(result_partial["mandatoryBaseline"]["coredns-only-dns-convergence"]["status"], "passed")
        self.assertEqual(result_partial["mandatoryBaseline"]["cross-tunnel-from-endpoints"]["status"], "passed")
        self.assertEqual(result_partial["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]["status"], "passed")

    def test_live_verify_governance_enforces_dns_and_host_management_positive_and_negative_controls(self):
        # Non-CoreDNS DNS leak must fail coredns-only-dns-convergence.
        runner_dns_leak, _, _ = _make_healthy_live_runner(governed_overrides={"nonCoreDnsUdpBlocked": False})
        res_dns_leak = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            runner=runner_dns_leak,
            poll_interval=0.0,
        )
        self.assertEqual(res_dns_leak["status"], "failed")
        self.assertEqual(res_dns_leak["mandatoryBaseline"]["coredns-only-dns-convergence"]["status"], "failed")
        self.assertEqual(
            res_dns_leak["mandatoryBaseline"]["coredns-only-dns-convergence"]["reason"],
            "non-coredns-dns-not-blocked",
        )

        # Unreachable non-CoreDNS DNS witness from unrestricted control Pod must block (never false-pass).
        runner_dns_unreach, _, _ = _make_healthy_live_runner(control_overrides={"nonCoreDnsTcpReachable": False})
        res_dns_unreach = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            runner=runner_dns_unreach,
            poll_interval=0.0,
        )
        self.assertEqual(res_dns_unreach["status"], "blocked")
        self.assertEqual(res_dns_unreach["mandatoryBaseline"]["coredns-only-dns-convergence"]["status"], "blocked")

        # Leaked local-host or management egress must fail node-host-metadata-management-denials.
        runner_host_leak, _, _ = _make_healthy_live_runner(
            governed_overrides={"localHostBlocked": False, "managementBlocked": False}
        )
        res_host_leak = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            runner=runner_host_leak,
            poll_interval=0.0,
        )
        self.assertEqual(res_host_leak["status"], "failed")
        self.assertEqual(res_host_leak["mandatoryBaseline"]["node-host-metadata-management-denials"]["status"], "failed")
        self.assertIn("local-host", res_host_leak["mandatoryBaseline"]["node-host-metadata-management-denials"]["reason"])
        self.assertIn("management", res_host_leak["mandatoryBaseline"]["node-host-metadata-management-denials"]["reason"])

        # Unreachable management witness must block (never false-pass on a dead IP).
        runner_mgmt_unreach, _, _ = _make_healthy_live_runner(control_overrides={"managementWitnessReachable": False})
        res_mgmt_unreach = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            runner=runner_mgmt_unreach,
            poll_interval=0.0,
        )
        self.assertEqual(res_mgmt_unreach["status"], "blocked")
        self.assertEqual(
            res_mgmt_unreach["mandatoryBaseline"]["node-host-metadata-management-denials"]["status"],
            "blocked",
        )

    def test_live_verify_governance_fails_closed_when_cleanup_incomplete(self):
        runner, _, _ = _make_healthy_live_runner(smoke_cleanup_complete=False)
        result = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner,
            poll_interval=0.0,
        )
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["cleanup"]["complete"])
        self.assertTrue(len(result["cleanup"]["remainingResources"]) >= 1)
        with self.assertRaisesRegex(flex.FlexCiliumError, "mandatory-baseline-not-passed|cleanup-not-complete"):
            flex.generate_registration_draft(
                result,
                sample_topology_input(),
                {
                    "runtimeClasses": {"flex-site-a": {"UID": "live-rc-flex-a-uid", "Handler": "runc"}},
                    "storageClasses": {"flex-nfs-site-a": {"UID": "live-sc-nfs-a-uid", "Provisioner": "nfs.csi.k8s.io"}},
                },
            )

    def test_live_verify_governance_requires_sidecar_strict_mtls_and_chart_collector_label(self):
        # Without istio-proxy sidecar injection, bare HTTP must NOT pass sidecar-strict-mtls-clusterip.
        runner_no_sidecar, _, _ = _make_healthy_live_runner(inject_sidecars=False)
        res_no_sidecar = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_no_sidecar,
            poll_interval=0.0,
        )
        self.assertEqual(res_no_sidecar["status"], "failed")
        self.assertEqual(res_no_sidecar["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]["status"], "failed")
        self.assertEqual(
            res_no_sidecar["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]["reason"],
            "istio-proxy-sidecar-not-injected-or-unready",
        )

        # If plaintext traffic is NOT rejected by STRICT PeerAuthentication, the case must fail.
        runner_plaintext_ok, _, _ = _make_healthy_live_runner(plaintext_rejected=False)
        res_plaintext_ok = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_plaintext_ok,
            poll_interval=0.0,
        )
        self.assertEqual(res_plaintext_ok["status"], "failed")
        self.assertEqual(res_plaintext_ok["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]["status"], "failed")
        self.assertEqual(
            res_plaintext_ok["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]["reason"],
            "strict-mtls-did-not-reject-plaintext",
        )

        # If the collector lacks the chart's cetirun-adx-mon-collector label, adx-mon-flex-mounts must fail.
        runner_wrong_collector, _, _ = _make_healthy_live_runner(collector_label="other")
        res_wrong_collector = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_wrong_collector,
            poll_interval=0.0,
        )
        self.assertEqual(res_wrong_collector["status"], "failed")
        self.assertEqual(res_wrong_collector["mandatoryBaseline"]["adx-mon-flex-mounts"]["status"], "failed")


class Stage2ProbeCleanupTests(unittest.TestCase):
    def verify(self, runner):
        return flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False, runner=runner, poll_interval=0, cleanup_timeout=0.01,
        )

    def test_create_timeout_recovers_after_transient_namespace_lookup(self):
        for failure in ("not-found", "timeout"):
            with self.subTest(failure=failure):
                runner, _, deleted = _make_healthy_live_runner()
                run = runner._run
                reads = 0

                def lose_response(cmd, **kwargs):
                    nonlocal reads
                    result = run(cmd, **kwargs)
                    if "create" in cmd:
                        raise subprocess.TimeoutExpired(cmd, 30)
                    if runner._test_allocations and "namespace" in cmd and "kube-system" not in cmd:
                        reads += 1
                        if reads == 1:
                            if failure == "timeout":
                                raise subprocess.TimeoutExpired(cmd, 30)
                            result.stdout = ""
                    return result

                runner._run = lose_response
                report = self.verify(runner)
                cleanup = report["cleanup"]
                self.assertNotEqual(report["status"], "passed")
                self.assertIn("stage2-probe:command-unavailable-or-timed-out", cleanup["remainingResources"])
                self.assertEqual(runner._test_allocations, [("Namespace", cleanup["probeNamespace"])])
                self.assertEqual(cleanup["probeNamespaceUID"], "probe-ns-uid-1")
                self.assertEqual(len(deleted), 1)
                self.assertEqual(deleted[0][0], cleanup["probeNamespace"])
                self.assertEqual(deleted[0][1]["preconditions"], {"uid": "probe-ns-uid-1", "resourceVersion": "10"})

    def test_namespace_create_without_observable_result_stays_unverified(self):
        runner, _, deleted = _make_healthy_live_runner()
        with patch.object(runner, "probe_create_json", side_effect=subprocess.TimeoutExpired("kubectl", 30)):
            report = self.verify(runner)
        cleanup = report["cleanup"]
        self.assertNotEqual(report["status"], "passed")
        self.assertFalse(cleanup["verified"])
        self.assertNotIn("probeNamespaceUID", cleanup)
        self.assertIn(
            f"namespace/{cleanup['probeNamespace']}(run={cleanup['run']},uid=unknown)",
            cleanup["remainingResources"],
        )
        self.assertEqual(deleted, [])

    def test_existing_namespace_is_never_adopted_even_with_matching_run(self):
        for race in (False, True):
            with self.subTest(race=race):
                runner, _, deleted = _make_healthy_live_runner()
                run = runner._run
                run_id = flex.uuid.uuid4()
                creates = []

                def conflict(cmd, **kwargs):
                    if "create" in cmd:
                        creates.append(cmd)
                        return subprocess.CompletedProcess(cmd, 1, "", "Error from server (AlreadyExists)")
                    if "namespace" in cmd and "kube-system" not in cmd and (not race or creates):
                        meta = {
                            "name": cmd[cmd.index("namespace") + 1], "uid": "existing", "resourceVersion": "20",
                            "labels": {flex.STAGE2_RUN_LABEL: run_id.hex},
                        }
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"kind": "Namespace", "metadata": meta}), "")
                    return run(cmd, **kwargs)

                runner._run = conflict
                with patch.object(flex.uuid, "uuid4", side_effect=[flex.uuid.uuid4(), flex.uuid.uuid4(), run_id]):
                    report = self.verify(runner)
                self.assertEqual(len(creates), int(race))
                self.assertEqual(deleted, [])
                self.assertNotEqual(report["status"], "passed")
                self.assertFalse(report["cleanup"]["verified"])
                self.assertNotIn("probeNamespaceUID", report["cleanup"])

    def test_namespace_identity_must_match_at_create_recovery_and_delete(self):
        for phase, field, value in (
            ("create", "name", "another"), ("create", "labels", {}),
            ("recover", "name", "another"), ("recover", "labels", {}), ("recover", "uid", "bad uid"),
            ("delete", "name", "another"), ("delete", "uid", "replaced"), ("delete", "labels", {}),
            ("delete", "resourceVersion", ""),
        ):
            with self.subTest(phase=phase, field=field):
                runner, _, deleted = _make_healthy_live_runner(ns_create_response_lost=phase != "create")
                run = runner._run
                reads = 0

                def change_identity(cmd, **kwargs):
                    nonlocal reads
                    result = run(cmd, **kwargs)
                    if "namespace" in cmd and "kube-system" not in cmd and result.stdout:
                        reads += 1
                    elif "create" not in cmd or json.loads(kwargs["input"])["kind"] != "Namespace" or not result.stdout:
                        return result
                    if reads == {"create": 0, "recover": 1, "delete": 2}[phase]:
                        doc = json.loads(result.stdout)
                        doc["metadata"][field] = value
                        result.stdout = json.dumps(doc)
                    return result

                runner._run = change_identity
                report = self.verify(runner)
                self.assertEqual(deleted, [])
                self.assertEqual(len(runner._test_allocations), 1)
                self.assertNotEqual(report["status"], "passed")
                self.assertFalse(report["cleanup"]["verified"])
                if phase != "delete":
                    self.assertNotIn("probeNamespaceUID", report["cleanup"])

    def test_cleanup_retries_read_without_losing_create_or_lookup_errors(self):
        for fail_pod in (True, False):
            with self.subTest(fail_pod=fail_pod):
                runner, _, deleted = _make_healthy_live_runner(pvc_create_hides_volume_name=True)
                run = runner._run
                timed_out = False

                def fail_first_read(cmd, **kwargs):
                    nonlocal timed_out
                    result = run(cmd, **kwargs)
                    if fail_pod and "create" in cmd and json.loads(kwargs["input"])["kind"] == "Pod":
                        result.returncode = 1
                    if runner._test_allocations and "namespace" in cmd and "kube-system" not in cmd and not timed_out:
                        timed_out = True
                        raise subprocess.TimeoutExpired(cmd, 30)
                    return result

                runner._run = fail_first_read
                report = self.verify(runner)
                cleanup = report["cleanup"]
                self.assertNotEqual(report["status"], "passed")
                self.assertFalse(cleanup["verified"])
                self.assertIn("stage2-cleanup:command-unavailable-or-timed-out", cleanup["remainingResources"])
                if fail_pod:
                    self.assertIn("stage2-probe:command-failed:kubectl-create:exit-1", cleanup["remainingResources"])
                self.assertEqual(cleanup["boundPV"]["uid"], "pv-uid-flex-home-probe")
                self.assertEqual(len(deleted), 1)
                self.assertEqual(deleted[0][1]["preconditions"]["uid"], "probe-ns-uid-1")

    def test_cleanup_retries_cluster_lookup_only_on_command_failures(self):
        for fault, expected_reads in (
            ("timeout-once", 2), ("persistent", 3), ("changed-uid", 1), ("missing-uid", 1),
        ):
            with self.subTest(fault=fault):
                runner, _, deleted = _make_healthy_live_runner()
                run = runner._run
                reads = 0

                def lookup(cmd, **kwargs):
                    nonlocal reads
                    if runner._test_allocations and "get" in cmd and "namespace" in cmd and "kube-system" in cmd:
                        reads += 1
                        if fault == "timeout-once" and reads == 1:
                            raise subprocess.TimeoutExpired(cmd, 30)
                        if fault == "persistent":
                            return subprocess.CompletedProcess(cmd, 1, "", "untrusted output")
                        if fault in ("changed-uid", "missing-uid"):
                            meta = {"name": "kube-system"}
                            if fault == "changed-uid":
                                meta["uid"] = "different-cluster"
                            return subprocess.CompletedProcess(cmd, 0, json.dumps({"metadata": meta}), "")
                    return run(cmd, **kwargs)

                runner._run = lookup
                report = self.verify(runner)
                cleanup = report["cleanup"]
                self.assertEqual(reads, expected_reads)
                self.assertNotEqual(report["status"], "passed")
                self.assertFalse(cleanup["verified"])
                self.assertNotIn("untrusted output", json.dumps(report))
                if fault == "timeout-once":
                    self.assertEqual(len(deleted), 1)
                    self.assertEqual(deleted[0][0], cleanup["probeNamespace"])
                    self.assertEqual(deleted[0][1]["preconditions"], {"uid": "probe-ns-uid-1", "resourceVersion": "10"})
                    self.assertEqual(cleanup["remainingResources"], ["stage2-cleanup:command-unavailable-or-timed-out"])
                else:
                    self.assertEqual(deleted, [])
                    self.assertTrue(any(item.startswith("namespace/") for item in cleanup["remainingResources"]))
                    if fault == "persistent":
                        self.assertIn("stage2-cleanup:command-failed:kubectl:exit-1", cleanup["remainingResources"])
                        self.assertIn("stage2-cleanup:kube-system-lookup-unconfirmed", cleanup["remainingResources"])
                    else:
                        self.assertIn("stage2-cleanup:cluster-uid-mismatch-during-cleanup", cleanup["remainingResources"])

    def test_failures_after_create_keep_the_error_and_cleanup_receipt(self):
        for kind, reason in (
            ("Telemetry", "telemetry-create:command-failed:kubectl-create:exit-1"),
            ("Pod", "probe-resource-ownership-mismatch"),
            ("PersistentVolumeClaim", "unexpected-create-error:RuntimeError"),
        ):
            with self.subTest(kind=kind):
                runner, _, deleted = _make_healthy_live_runner()
                create = runner.probe_create_json

                def fail_after_create(target, manifest):
                    obj = create(target, manifest)
                    if manifest["kind"] == kind:
                        if kind == "Telemetry":
                            raise flex.FlexCiliumError("command-failed:kubectl-create:exit-1")
                        if kind == "Pod":
                            obj["metadata"]["name"] = "other"
                        else:
                            raise RuntimeError("untrusted output")
                    return obj

                runner.probe_create_json = fail_after_create
                report = self.verify(runner)
                self.assertNotEqual(report["status"], "passed")
                self.assertIn(f"stage2-probe:{reason}", report["cleanup"]["remainingResources"])
                self.assertNotIn("untrusted output", json.dumps(report))
                self.assertEqual(len(deleted), 1)
                if kind == "PersistentVolumeClaim":
                    self.assertEqual(report["cleanup"]["probePVC"]["uid"], "pvc-uid-flex-home-probe")
                    self.assertEqual(report["cleanup"]["boundPV"]["uid"], "pv-uid-flex-home-probe")

    def test_interrupt_during_cleanup_preserves_create_failure_and_namespace_uid(self):
        runner, _, _ = _make_healthy_live_runner(ns_create_response_lost=True)
        with patch.object(runner, "probe_delete_namespace_preconditioned", side_effect=KeyboardInterrupt):
            with self.assertRaises(flex.FlexCiliumInterruptedError) as raised:
                self.verify(runner)
        cleanup = raised.exception.cleanup
        self.assertFalse(cleanup["verified"])
        self.assertEqual(cleanup["probeNamespaceUID"], "probe-ns-uid-1")
        self.assertIn("stage2-probe:command-failed:kubectl-create:exit-1", cleanup["remainingResources"])
        self.assertTrue(any(r.startswith("namespace/") for r in cleanup["remainingResources"]))

    def test_failed_pv_recheck_does_not_report_a_deleted_namespace(self):
        runner, _, deleted = _make_healthy_live_runner(interrupt_on_create_pod="aks-witness")
        get = runner.kubectl_get_absent_ok

        def fail_after_delete(target, args, **kwargs):
            if deleted and args[:2] == ["get", "pv"]:
                raise flex.FlexCiliumError("command-unavailable-or-timed-out")
            return get(target, args, **kwargs)

        runner.kubectl_get_absent_ok = fail_after_delete
        with self.assertRaises(flex.FlexCiliumInterruptedError) as raised:
            self.verify(runner)
        remaining = raised.exception.cleanup["remainingResources"]
        self.assertIn("pv/pv-flex-home-probe(uid=pv-uid-flex-home-probe)", remaining)
        self.assertFalse(any(r.startswith("namespace/") for r in remaining))

    def test_interrupted_claim_creation_rejects_untrusted_storage_receipts_without_skipping_delete(self):
        for fault in ("pvc-metadata", "pvc-label", "pv-name", "pv-claim", "pv-metadata", "lookup-error"):
            with self.subTest(fault=fault):
                runner, _, deleted = _make_healthy_live_runner()
                run = runner._run

                def interrupt_claim(cmd, **kwargs):
                    result = run(cmd, **kwargs)
                    if "create" in cmd and json.loads(kwargs["input"])["kind"] == "PersistentVolumeClaim":
                        raise KeyboardInterrupt
                    if result.stdout and "get" in cmd and ("pvc" in cmd or "pv-flex-home-probe" in cmd):
                        obj = json.loads(result.stdout)
                        if fault == "lookup-error":
                            raise RuntimeError("untrusted output")
                        if (fault == "pvc-metadata" and "pvc" in cmd) or (fault == "pv-metadata" and "pv" in cmd):
                            obj["metadata"] = None
                        elif fault == "pvc-label" and "pvc" in cmd:
                            obj["metadata"]["labels"] = {}
                        elif fault == "pv-name" and "pv" in cmd:
                            obj["metadata"]["name"] = "other"
                        elif fault == "pv-claim" and "pv" in cmd:
                            obj["spec"]["claimRef"]["uid"] = "other"
                        result.stdout = json.dumps(obj)
                    return result

                runner._run = interrupt_claim
                with self.assertRaises(flex.FlexCiliumInterruptedError) as interrupted:
                    self.verify(runner)
                cleanup = interrupted.exception.cleanup
                self.assertEqual(len(deleted), 1)
                self.assertFalse(cleanup["verified"])
                self.assertFalse(cleanup.get("boundPV", {}).get("uid"))
                self.assertTrue(any(r.startswith("pvc/") for r in cleanup["remainingResources"]))


class DelegatedTimeoutAndCleanupTests(unittest.TestCase):
    def test_delegated_timeout_sends_sigint_and_waits_cleanup_grace_before_kill(self):
        events = []
        popen_kwargs = {}

        class FakeProc:
            def __init__(self, *_args, **kwargs):
                popen_kwargs.update(kwargs)
                self.returncode = None
                self.calls = 0

            def communicate(self, timeout=None):
                self.calls += 1
                events.append(("communicate", timeout))
                if self.calls == 1:
                    raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
                self.returncode = 1
                return json.dumps({"status": "blocked", "qualifiesExecution": False, "cleanupComplete": True}), ""

            def send_signal(self, sig):
                events.append(("signal", sig))

            def terminate(self):
                events.append(("terminate", None))

            def kill(self):
                events.append(("kill", None))

        runner = flex.ExplicitTargetRunner(subprocess_popen=FakeProc)
        out = runner.run_delegated_script(
            ["python3", "-B", "scripts/sandbox-platform-qualify.py", "network-smoke"],
            timeout=flex.DELEGATED_SMOKE_TIMEOUT,
            cleanup_grace=flex.DELEGATED_CLEANUP_GRACE,
        )
        self.assertTrue(out["timedOut"])
        self.assertFalse(out["cleanupGraceExhausted"])
        self.assertEqual(out["returncode"], 1)
        self.assertTrue(out["document"]["cleanupComplete"])
        if os.name == "posix":
            self.assertTrue(popen_kwargs.get("start_new_session"))
        self.assertEqual([e[0] for e in events], ["communicate", "signal", "communicate"])
        self.assertEqual(events[0][1], flex.DELEGATED_SMOKE_TIMEOUT)
        self.assertEqual(events[1][1], signal.SIGINT)
        self.assertAlmostEqual(events[2][1], flex.DELEGATED_CLEANUP_GRACE, delta=1.0)

    def test_delegated_cancellation_forwards_sigint_once_and_preserves_cleanup_grace(self):
        events = []

        class FakeCancelProc:
            def __init__(self, *_args, **_kwargs):
                self.returncode = None
                self.calls = 0

            def communicate(self, timeout=None):
                self.calls += 1
                events.append(("communicate", timeout))
                if self.calls <= 2:
                    raise KeyboardInterrupt()
                self.returncode = 130
                return "", ""

            def send_signal(self, sig):
                events.append(("signal", sig))

            def terminate(self):
                events.append(("terminate", None))

            def kill(self):
                events.append(("kill", None))

        runner = flex.ExplicitTargetRunner(subprocess_popen=FakeCancelProc)
        with self.assertRaises(KeyboardInterrupt):
            runner.run_delegated_script(["python3", "-B", "scripts/sandbox-platform-qualify.py", "network-smoke"])
        # Even if a second KeyboardInterrupt hits during cleanup wait, SIGINT is forwarded only once.
        self.assertEqual([e[0] for e in events], ["communicate", "signal", "communicate", "communicate"])
        self.assertEqual(events[1][1], signal.SIGINT)
        self.assertAlmostEqual(events[2][1], flex.DELEGATED_CLEANUP_GRACE, delta=1.0)

    @unittest.skipUnless(os.name == "posix", "POSIX process groups required")
    def test_real_process_group_sigint_preserves_child_cleanup_once(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "cleanup_state.json"
            child_script = (
                "import json, os, signal, sys, time\n"
                f"state_path = {str(state_file)!r}\n"
                "state = {'started': True, 'child_pid': os.getpid(), 'child_pgid': os.getpgid(0), "
                "'sigint_count': 0, 'cleanup_started': False, 'cleanup_finished': False}\n"
                "def save():\n"
                "    with open(state_path, 'w', encoding='utf-8') as f: json.dump(state, f)\n"
                "def on_sigint(signum, frame):\n"
                "    state['sigint_count'] += 1\n"
                "    save()\n"
                "    raise KeyboardInterrupt()\n"
                "signal.signal(signal.SIGINT, on_sigint)\n"
                "save()\n"
                "try:\n"
                "    while True:\n"
                "        time.sleep(0.1)\n"
                "finally:\n"
                "    state['cleanup_started'] = True\n"
                "    save()\n"
                "    time.sleep(0.4)\n"
                "    state['cleanup_finished'] = True\n"
                "    save()\n"
            )
            parent_script = (
                "import importlib.util, sys\n"
                f"spec = importlib.util.spec_from_file_location('flex_cilium', {str(SCRIPT)!r})\n"
                "mod = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(mod)\n"
                "runner = mod.ExplicitTargetRunner()\n"
                "try:\n"
                f"    runner.run_delegated_script([sys.executable, '-c', {child_script!r}], timeout=30, cleanup_grace=5)\n"
                "except KeyboardInterrupt:\n"
                "    sys.exit(130)\n"
            )
            parent = subprocess.Popen(
                [sys.executable, "-B", "-c", parent_script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if state_file.is_file():
                        try:
                            data = json.loads(state_file.read_text(encoding="utf-8"))
                            if data.get("started"):
                                break
                        except ValueError:
                            pass
                    time.sleep(0.05)
                else:
                    self.fail("child subprocess never signaled readiness")

                # Deliver foreground Ctrl-C to the parent's entire process group.
                os.killpg(parent.pid, signal.SIGINT)
                _, stderr = parent.communicate(timeout=10)
                self.assertEqual(parent.returncode, 130, stderr)
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.communicate(timeout=5)

            final_state = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertNotEqual(final_state["child_pgid"], parent.pid)
            self.assertEqual(final_state["sigint_count"], 1, final_state)
            self.assertTrue(final_state["cleanup_started"], final_state)
            self.assertTrue(final_state["cleanup_finished"], final_state)

    def test_delegated_escalates_only_after_cleanup_grace_exhausted(self):
        events = []

        class StuckProc:
            def __init__(self, *_args, **_kwargs):
                self.returncode = None
                self.calls = 0

            def communicate(self, timeout=None):
                self.calls += 1
                events.append(("communicate", timeout))
                if self.calls <= 3:
                    raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
                self.returncode = -9
                return "", ""

            def send_signal(self, sig):
                events.append(("signal", sig))

            def terminate(self):
                events.append(("terminate", None))

            def kill(self):
                events.append(("kill", None))

        runner = flex.ExplicitTargetRunner(subprocess_popen=StuckProc)
        out = runner.run_delegated_script(
            ["python3", "-B", "scripts/sandbox-platform-qualify.py", "network-smoke"],
            timeout=flex.DELEGATED_SMOKE_TIMEOUT,
            cleanup_grace=flex.DELEGATED_CLEANUP_GRACE,
        )
        self.assertTrue(out["timedOut"])
        self.assertTrue(out["cleanupGraceExhausted"])
        self.assertEqual(out["returncode"], -9)
        self.assertEqual(
            [e[0] for e in events],
            ["communicate", "signal", "communicate", "terminate", "communicate", "kill", "communicate"],
        )


class Round3ReviewHardeningTests(unittest.TestCase):
    def test_arm_kubeconfig_cluster_mismatch_and_ignore_not_found_distinction(self):
        # Different kubeconfig API server host from az aks show fqdn must fail closed.
        runner, _, _ = _make_healthy_live_runner(kube_server_host="other-cluster.hcp.westus2.azmk8s.io")
        with self.assertRaisesRegex(flex.FlexCiliumError, "arm-kubeconfig-cluster-mismatch"):
            flex.collect_live_snapshot(valid_target(), runner)

        # Client error whose stderr contains "not found" must NOT be mistaken for a deleted resource.
        def failing_client(cmd, **_kwargs):
            return subprocess.CompletedProcess(
                args=cmd, returncode=1, stdout="", stderr="error: context foo not found in kubeconfig"
            )

        err_runner = flex.ExplicitTargetRunner(subprocess_run=failing_client)
        with self.assertRaisesRegex(flex.FlexCiliumError, "command-failed:kubectl:exit-1"):
            err_runner.kubectl_get_absent_ok(valid_target(), ["get", "namespace", "cetirun-flex-verify-abc", "-o", "json"])

        # Genuine absence uses --ignore-not-found and returns exit 0 with empty stdout -> None.
        seen_cmds = []

        def absent_ok_client(cmd, **_kwargs):
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        ok_runner = flex.ExplicitTargetRunner(subprocess_run=absent_ok_client)
        self.assertIsNone(ok_runner.kubectl_get_absent_ok(valid_target(), ["get", "namespace", "cetirun-flex-verify-abc", "-o", "json"]))
        self.assertIn("--ignore-not-found", seen_cmds[0])

    def test_live_snapshot_checks_partial_subnets_second_flex_node_csi_rc_tolerations_kpr_and_unknown_cilium_health(self):
        # Partial AKS subnet lookup failure cannot report clean CIDR coverage.
        subnets = [
            "/subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Network/virtualNetworks/vnet/subnets/s1",
            "/subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Network/virtualNetworks/vnet/subnets/s2",
        ]
        runner_sub, _, _ = _make_healthy_live_runner(aks_subnets=subnets, subnet_fail_ids=[subnets[1]])
        snap_sub = flex.collect_live_snapshot(valid_target(), runner_sub, measurements=_synthetic_live_measurements())
        res_sub = flex.evaluate_probe_environment(valid_target(), snap_sub)
        cidr_check = next(c for c in res_sub["checks"] if c["check"] == "cidr-overlap")
        self.assertEqual(cidr_check["status"], "failed")
        self.assertIn("incomplete-aks-subnet-inventory", cidr_check["details"]["issues"][0])

        # Second Flex node joining without host measurements or with drifted AKSFlexNode version must fail/drift.
        extra_node = {
            "metadata": {
                "name": "flex-site-a-02",
                "labels": {
                    "kubernetes.io/os": "linux",
                    "node-restriction.kubernetes.io/cetirun-pool": "flex-site-a",
                    "aks-flex-node.azure.com/version": "0.3.9",
                },
            },
            "spec": {
                "providerID": "",
                "taints": [{"key": "cetirun.microsoft.com/flex", "value": "flex-site-a", "effect": "NoSchedule"}],
            },
            "status": {
                "nodeInfo": {"kernelVersion": "7.0.0-1020-azure"},
                "addresses": [{"type": "InternalIP", "address": "10.82.1.12"}],
            },
        }
        runner_2nd, _, _ = _make_healthy_live_runner(extra_flex_nodes=[extra_node])
        snap_2nd = flex.collect_live_snapshot(valid_target(), runner_2nd, measurements=_synthetic_live_measurements())
        probe_2nd = flex.evaluate_probe_environment(valid_target(), snap_2nd)
        host_chk = next(c for c in probe_2nd["checks"] if c["check"] == "host-kernel-runtime")
        self.assertEqual(host_chk["status"], "blocked")
        self.assertIn("flex-site-a-02", host_chk["details"]["missingNodes"])
        status_2nd = flex.evaluate_status(valid_target(), snap_2nd)
        self.assertEqual(status_2nd["status"], "drifted")
        reasons_2nd = {f["reason"] for f in status_2nd["findings"]}
        self.assertIn("aks-flex-node-version-drift", reasons_2nd)
        self.assertIn("missing-flex-host-readiness-for-nodes", reasons_2nd)

        # CSI node plugin missing on Flex OR controller missing on AKS system pool fails flex-csi-drivers.
        runner_no_csi_flex, _, _ = _make_healthy_live_runner(csi_node_flex_ready=False)
        snap_no_csi = flex.collect_live_snapshot(valid_target(), runner_no_csi_flex, measurements=_synthetic_live_measurements())
        csi_chk = next(c for c in flex.evaluate_probe_environment(valid_target(), snap_no_csi)["checks"] if c["check"] == "flex-csi-drivers")
        self.assertEqual(csi_chk["status"], "failed")
        self.assertEqual(csi_chk["reason"], "csi-nfs-node-not-ready-on-flex-nodes")

        runner_no_ctrl, _, _ = _make_healthy_live_runner(csi_controller_on_system=False)
        snap_no_ctrl = flex.collect_live_snapshot(valid_target(), runner_no_ctrl, measurements=_synthetic_live_measurements())
        csi_ctrl_chk = next(c for c in flex.evaluate_probe_environment(valid_target(), snap_no_ctrl)["checks"] if c["check"] == "flex-csi-drivers")
        self.assertEqual(csi_ctrl_chk["status"], "failed")
        self.assertEqual(csi_ctrl_chk["reason"], "csi-nfs-controller-not-ready-on-aks-system-pool")

        # RuntimeClass missing matching taint toleration fails node-restriction-labels check.
        runner_no_tol, _, _ = _make_healthy_live_runner(rc_tolerations=[])
        snap_no_tol = flex.collect_live_snapshot(valid_target(), runner_no_tol, measurements=_synthetic_live_measurements())
        rc_chk = next(c for c in flex.evaluate_probe_environment(valid_target(), snap_no_tol)["checks"] if c["check"] == "node-restriction-labels")
        self.assertEqual(rc_chk["status"], "failed")
        self.assertTrue(any("missing-flex-tolerations" in v for v in rc_chk["details"]["violations"]))

        # KPR disabled + unbounded-net-kube-proxy missing on Flex fails service ownership check.
        runner_kp_aks_only, _, _ = _make_healthy_live_runner(kpr_enabled=False, unbounded_kp_on_flex=False)
        snap_kp = flex.collect_live_snapshot(valid_target(), runner_kp_aks_only, measurements=_synthetic_live_measurements())
        own_chk = next(c for c in flex.evaluate_probe_environment(valid_target(), snap_kp)["checks"] if c["check"] == "cni-service-ownership")
        self.assertEqual(own_chk["status"], "failed")
        self.assertIn("missing-flex-service-forwarding-owner", own_chk["reason"])

        # Without observed Cilium unreachableNodes/controllersFailing counters, status must report unknown (drifted), not 0.
        runner_unknown, _, _ = _make_healthy_live_runner()
        snap_unknown = flex.collect_live_snapshot(
            valid_target(), runner_unknown, measurements=_synthetic_live_measurements(include_cilium_health=False)
        )
        self.assertIsNone(snap_unknown["cilium"]["unreachableNodes"])
        self.assertIsNone(snap_unknown["cilium"]["controllersFailing"])
        status_unknown = flex.evaluate_status(valid_target(), snap_unknown)
        self.assertEqual(status_unknown["status"], "drifted")
        unknown_reasons = {f["reason"] for f in status_unknown["findings"]}
        self.assertIn("cilium-unreachable-nodes-unknown", unknown_reasons)
        self.assertIn("cilium-failing-controllers-unknown", unknown_reasons)

    def test_preflight_or_retain_storageclass_stops_before_allocating_pods_or_pvc(self):
        # Rejected preflight must stop before running network-smoke or creating probe Namespace/Pods/PVC.
        runner_pre, timeouts_pre, _ = _make_healthy_live_runner(preflight_rc=1)
        res_pre = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            runner=runner_pre,
            poll_interval=0.0,
        )
        self.assertEqual(res_pre["status"], "failed")
        self.assertEqual(runner_pre._test_allocations, [])
        self.assertEqual([m for m, _ in timeouts_pre], ["preflight"])

        # Retain StorageClass or non-NFS provisioner must also stop before allocation.
        for kwargs, expected_reason in (
            ({"sc_provisioner": "disk.csi.azure.com"}, "storageclass-must-use-nfs-csi-provisioner"),
            ({"sc_reclaim_policy": "Retain"}, "storageclass-reclaim-policy-must-be-Delete"),
        ):
            with self.subTest(**kwargs):
                runner_sc, timeouts_sc, _ = _make_healthy_live_runner(**kwargs)
                res_sc = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    runner=runner_sc,
                    poll_interval=0.0,
                )
                self.assertEqual(res_sc["status"], "failed")
                self.assertEqual(runner_sc._test_allocations, [])
                self.assertEqual([m for m, _ in timeouts_sc], ["preflight"])
                self.assertTrue(any(expected_reason in f for f in res_sc["delegatedReceiptFailures"]))

    def test_stage2_probe_scripts_handle_imds_http_400_and_lowercase_checksum_header(self):
        import http.server
        import threading

        payload = b"X" * 131072
        digest = hashlib.sha256(payload).hexdigest()

        class TestHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/payload":
                    self.send_response(200)
                    # Lowercase header name as a proxy can emit.
                    self.send_header("x-payload-sha256", digest)
                    self.end_headers()
                    self.wfile.write(payload)
                elif self.path.startswith("/metadata"):
                    # IMDS returns HTTP 400 when reachable with missing/bad params.
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error":"bad request"}')
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok":true}')

            def log_message(self, *_args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), TestHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # Verify case-insensitive X-Payload-SHA256 header lookup in _stage2_flex_probe_script.
            flex_script = flex._stage2_flex_probe_script("127.0.0.1", "127.0.0.1", "").replace(":8080", f":{port}")
            proc = subprocess.run([sys.executable, "-c", flex_script], capture_output=True, text=True, check=True)
            out = json.loads(proc.stdout)
            self.assertTrue(out["largePayloadOK"], out)

            # Verify http_probe() treats HTTP 400 as REACHABLE (http-response) and a refused port as inconclusive (NOT blocked!).
            check_script = (
                "import http.client, json, socket, struct, urllib.error, urllib.parse, urllib.request\n"
                + flex._stage2_dns_query_helpers_src()
                + f"print(json.dumps({{'reachable_400': http_probe('http://127.0.0.1:{port}/metadata/instance'), "
                "'unreachable_closed': http_probe('http://127.0.0.1:1/metadata/instance', timeout=0.5)}))\n"
            )
            proc2 = subprocess.run([sys.executable, "-c", check_script], capture_output=True, text=True, check=True)
            out2 = json.loads(proc2.stdout)
            self.assertTrue(out2["reachable_400"]["transportReachable"], out2)
            self.assertTrue(out2["reachable_400"]["httpResponded"], out2)
            self.assertEqual(out2["reachable_400"]["status"], 400, out2)
            self.assertEqual(out2["reachable_400"]["outcome"], "http-response", out2)
            self.assertIsNone(out2["unreachable_closed"]["transportReachable"], out2)
            self.assertFalse(out2["unreachable_closed"]["httpResponded"], out2)
            self.assertEqual(out2["unreachable_closed"]["outcome"], "connection-refused", out2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_stage2_pv_reclaim_lost_ns_create_metadata_witness_kata_origin_and_cross_tunnel_denied_controls(self):
        # Bound PV surviving namespace deletion must fail cleanup verification.
        runner_pv, _, _ = _make_healthy_live_runner(pv_reclaims_on_ns_delete=False)
        res_pv = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            recovery_evidence={
                "clusterUID": EXAMPLE_CLUSTER_UID,
                "runtimeClassName": "flex-site-a",
                "runtimeClassUID": "live-rc-flex-a-uid",
                "interruptionObserved": True,
                "recovered": True,
                "encryptedVerified": True,
                "gatewayFailoverVerified": True,
                "zeroPolicyLeaks": True,
                "ciliumRestartVerified": True,
                "unboundedNodeRestartVerified": True,
                "unboundedEncapPreserved": True,
            },
            isolation_evidence={
                "clusterUID": EXAMPLE_CLUSTER_UID,
                "runtimeClassName": "flex-site-a",
                "runtimeClassUID": "live-rc-flex-a-uid",
                "storageClassName": "flex-nfs-site-a",
                "storageClassUID": "live-sc-nfs-a-uid",
                "crossPoolDenied": True,
                "otherPoolWitnessReachable": True,
            },
            runner=runner_pv,
            poll_interval=0.0,
            cleanup_timeout=0.05,
        )
        self.assertFalse(res_pv["cleanup"]["complete"])
        self.assertFalse(res_pv["cleanup"]["verified"])
        self.assertTrue(any(item.startswith("pv/pv-flex-home-probe") for item in res_pv["cleanup"]["remainingResources"]))

        # Lost Namespace create response must still recover & retain run/namespace info for reconciliation.
        runner_lost, _, deleted_lost = _make_healthy_live_runner(ns_create_response_lost=True)
        res_lost = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_lost,
            poll_interval=0.0,
        )
        self.assertNotEqual(res_lost["status"], "passed")
        # Recovered UID allowed safe preconditioned deletion rather than leaking or deleting by name alone.
        self.assertEqual(len(deleted_lost), 1)
        self.assertEqual(deleted_lost[0][1]["preconditions"]["uid"], "probe-ns-uid-1")

        # Unreachable positive metadata witness blocks node-host-metadata-management-denials.
        runner_no_meta, _, _ = _make_healthy_live_runner(control_overrides={"imdsWitnessReachable": False})
        res_no_meta = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            runner=runner_no_meta,
            poll_interval=0.0,
        )
        self.assertEqual(res_no_meta["mandatoryBaseline"]["node-host-metadata-management-denials"]["status"], "blocked")
        self.assertEqual(
            res_no_meta["mandatoryBaseline"]["node-host-metadata-management-denials"]["reason"],
            "metadata-positive-witness-unreachable",
        )

        # Failed Kata-originated DNS fails kata-pod-connectivity even when Flex->Kata HTTP works.
        runner_kata_dns, _, _ = _make_healthy_live_runner(
            include_kata_pool=True,
            kata_overrides={"kataDnsResolved": False},
        )
        res_kata = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True,
            runner=runner_kata_dns,
            poll_interval=0.0,
        )
        self.assertEqual(res_kata["mandatoryBaseline"]["kata-pod-connectivity"]["status"], "failed")
        self.assertEqual(res_kata["mandatoryBaseline"]["kata-pod-connectivity"]["reason"], "kata-originated-dns-failed")

        # Unselected Flex sender reaching aks-plain-witness fails cross-tunnel-from-endpoints.
        runner_ct_leak, _, _ = _make_healthy_live_runner(control_overrides={"crossTunnelDeniedBlocked": False})
        res_ct = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_ct_leak,
            poll_interval=0.0,
        )
        self.assertEqual(res_ct["mandatoryBaseline"]["cross-tunnel-from-endpoints"]["status"], "failed")
        self.assertEqual(
            res_ct["mandatoryBaseline"]["cross-tunnel-from-endpoints"]["reason"],
            "cross-tunnel-unselected-sender-not-denied",
        )

        # Providing --network-check-plan without --network-check-result is rejected.
        with self.assertRaisesRegex(flex.FlexCiliumError, "network-check-plan-and-results-required-together"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                network_check_plan="/example/private/plan.json",
                evidence=passing_governance_evidence(),
            )

    def test_imported_evidence_typing_verified_cleanup_and_per_pool_identity_binding(self):
        # Imported evidence with string witnessReachable, missing smoke networkChecks, or untyped optional pass fails closed.
        ev_str = passing_governance_evidence()
        ev_str["mandatoryBaseline"]["coredns-only-dns-convergence"]["witnessReachable"] = "yes"
        res_str = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=ev_str,
        )
        self.assertEqual(res_str["mandatoryBaseline"]["coredns-only-dns-convergence"]["status"], "blocked")

        ev_no_checks = passing_governance_evidence()
        del ev_no_checks["delegatedReceipts"]["network-smoke-tcp"]["networkChecks"]
        res_nc = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", probe_image=EXAMPLE_PROBE_IMAGE, evidence=ev_no_checks,
        )
        self.assertEqual(res_nc["status"], "failed")

        ev_opt_no_witness = passing_governance_evidence(optional_statuses={"blockedFQDNs": "passed"})
        del ev_opt_no_witness["optionalCapabilities"]["blockedFQDNs"]["witnessReachable"]
        res_opt = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=ev_opt_no_witness,
        )
        self.assertEqual(res_opt["optionalCapabilities"]["blockedFQDNs"]["status"], "blocked")

        # cleanup.complete=True with verified=False must NOT pass verify-governance or registration-draft.
        ev_unverified_cleanup = passing_governance_evidence()
        ev_unverified_cleanup["cleanup"] = {"complete": True, "verified": False, "remainingResources": []}
        res_unv = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=ev_unverified_cleanup,
        )
        self.assertEqual(res_unv["status"], "blocked")
        fake_report = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=passing_governance_evidence(),
        )
        fake_report["cleanup"]["verified"] = False
        with self.assertRaisesRegex(flex.FlexCiliumError, "governance-cleanup-not-verified"):
            flex.generate_registration_draft(fake_report, sample_topology_input(), sample_pins())

        # Per-pool report identity binding: report for pool A must NOT authorize pool B or a replacement SC UID.
        good_report_a = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=passing_governance_evidence(),
        )
        topo_two = sample_topology_input()
        topo_two["pools"]["flex-site-b"] = copy.deepcopy(topo_two["pools"]["flex-site-a"])
        topo_two["pools"]["flex-site-b"]["runtimeClassName"] = "flex-site-b"
        topo_two["pools"]["flex-site-b"]["allowedHomeStorageClasses"] = ["flex-nfs-site-b"]
        pins_two = sample_pins()
        pins_two["runtimeClasses"]["flex-site-b"] = {"UID": "live-rc-flex-site-b-1002", "Handler": "runc"}
        pins_two["storageClasses"]["flex-nfs-site-b"] = {"UID": "live-sc-flex-nfs-site-b-1002", "Provisioner": "nfs.csi.k8s.io"}
        with self.assertRaisesRegex(flex.FlexCiliumError, "untested-pool-or-storage-identity:flex-site-b"):
            flex.generate_registration_draft(good_report_a, topo_two, pins_two)

        # Replacement StorageClass UID (same name, new UID) must also be rejected.
        replaced_pins = sample_pins()
        replaced_pins["storageClasses"]["flex-nfs-site-a"]["UID"] = "live-sc-replaced-9999"
        with self.assertRaisesRegex(flex.FlexCiliumError, "untested-pool-or-storage-identity"):
            flex.generate_registration_draft(good_report_a, sample_topology_input(), replaced_pins)

        # Supplying both per-pool reports succeeds and keeps each pool's optional capabilities independent.
        good_report_b = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-b",
            runtime_handler="runc",
            storage_class="flex-nfs-site-b",
            evidence=passing_governance_evidence(
                runtime_class="flex-site-b",
                runtime_class_uid="live-rc-flex-site-b-1002",
                storage_class="flex-nfs-site-b",
                storage_class_uid="live-sc-flex-nfs-site-b-1002",
                optional_statuses={"blockedFQDNs": "not-run", "mutualTLS": "not-run", "homeAccessModes": "not-run"},
            ),
        )
        draft_two = flex.generate_registration_draft([good_report_a, good_report_b], topo_two, pins_two)
        self.assertEqual(draft_two["pools"]["flex-site-a"]["registration"]["Capabilities"]["homeAccessModes"], ["ReadWriteOncePod", "ReadWriteOnce"])
        self.assertEqual(draft_two["pools"]["flex-site-b"]["registration"]["Capabilities"]["homeAccessModes"], ["ReadWriteOnce"])

    def test_draft_validator_pins_allowed_teams_mtls_bindings_topology_ip_uniqueness_and_token_byte_limits(self):
        # collect_pin_targets must include RuntimeClasses from default registrations as well as pools.
        topo_with_default = sample_topology_input()
        topo_with_default["registrations"] = {
            "kata": {"Capabilities": {"runtimeClassName": "kata-vm-isolation"}, "Available": False},
        }
        rcs, scs = flex.collect_pin_targets(topo_with_default)
        self.assertEqual(rcs, ["flex-site-a", "kata-vm-isolation"])
        self.assertEqual(scs, ["flex-nfs-site-a"])

        # Pool allowedTeams is unsupported in both topology drafts and platform.json v2 documents.
        report = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=passing_governance_evidence(),
        )
        for bad_value in (["team-site-a"], [], "team-site-a"):
            bad_teams_topo = sample_topology_input()
            bad_teams_topo["pools"]["flex-site-a"]["allowedTeams"] = bad_value
            with self.assertRaisesRegex(flex.FlexCiliumError, "pool-allowedTeams-unsupported"):
                flex.generate_registration_draft(report, bad_teams_topo, sample_pins())

        # Topology cross-peer IP uniqueness and forbidden selectors on kubernetesAPI / peers.
        bad_shared_ip = sample_topology_input()
        bad_shared_ip["pools"]["flex-site-a"]["topology"]["peers"] = [{
            "name": "conflict-peer", "namespace": "cetirun", "uid": "live-conflict-uid", "ips": ["10.84.0.10"],
        }]
        with self.assertRaisesRegex(flex.FlexCiliumError, "topology-ip-shared-by-distinct-peers"):
            flex.generate_registration_draft(report, bad_shared_ip, sample_pins())

        bad_kapi_sel = sample_topology_input()
        bad_kapi_sel["pools"]["flex-site-a"]["topology"]["kubernetesAPI"] = [{
            "peer": {
                "name": "kubernetes", "namespace": "default", "uid": "live-kapi-uid",
                "ips": ["10.84.0.1"], "podSelector": {"component": "apiserver"},
            },
            "ports": [{"port": 443, "protocol": "TCP"}],
        }]
        with self.assertRaisesRegex(flex.FlexCiliumError, "pod-selector-unsupported-for-peer-type"):
            flex.generate_registration_draft(report, bad_kapi_sel, sample_pins())

        # ingressMTLS.bindings rejects incomplete or duplicate bindings while accepting empty [] or valid binding.
        report_mtls = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            evidence=passing_governance_evidence(optional_statuses={"blockedFQDNs": "not-run", "mutualTLS": "passed", "homeAccessModes": "not-run"}),
        )
        valid_binding = {
            "agentUID": "agent-uid-1",
            "namespace": "cetirun-agent-a",
            "harness": "hermes",
            "port": 8080,
            "terminal": False,
            "serverSecret": {"namespace": "cetirun-agent-a", "name": "srv-tls", "uid": "srv-uid-1"},
            "clientSecret": {"namespace": "aks-istio-ingress", "name": "cli-tls", "uid": "cli-uid-1"},
            "gateway": {"namespace": "aks-istio-ingress", "name": "gw", "uid": "gw-uid-1"},
            "clientURI": "spiffe://cluster.local/ns/aks-istio-ingress/sa/gw/agent-uid-1",
        }
        topo_valid_mtls = sample_topology_input(include_ingress_mtls=True)
        topo_valid_mtls["pools"]["flex-site-a"]["ingressMTLS"]["bindings"] = [valid_binding]
        draft_valid_mtls = flex.generate_registration_draft(report_mtls, topo_valid_mtls, sample_pins())
        self.assertEqual(len(draft_valid_mtls["pools"]["flex-site-a"]["platform"]["ingressMTLS"]["bindings"]), 1)

        topo_incomplete_mtls = sample_topology_input(include_ingress_mtls=True)
        topo_incomplete_mtls["pools"]["flex-site-a"]["ingressMTLS"]["bindings"] = [{"agentUID": "agent-uid-1"}]
        with self.assertRaisesRegex(flex.FlexCiliumError, "invalid-ingress-mtls-binding"):
            flex.generate_registration_draft(report_mtls, topo_incomplete_mtls, sample_pins())

        topo_dup_mtls = sample_topology_input(include_ingress_mtls=True)
        dup_binding = copy.deepcopy(valid_binding)
        dup_binding["serverSecret"]["name"] = "srv-tls-2"
        dup_binding["clientSecret"]["name"] = "cli-tls-2"
        topo_dup_mtls["pools"]["flex-site-a"]["ingressMTLS"]["bindings"] = [valid_binding, dup_binding]
        with self.assertRaisesRegex(flex.FlexCiliumError, "duplicate-ingress-mtls-agent-binding"):
            flex.generate_registration_draft(report_mtls, topo_dup_mtls, sample_pins())

        # Token cap (> 16384 JSON tokens) and indented byte cap (> 512 KiB) must be enforced on written representation.
        base_doc = flex.generate_registration_draft(report, sample_topology_input(), sample_pins())
        doc_with_allowed_teams = copy.deepcopy(base_doc)
        doc_with_allowed_teams["pools"]["flex-site-a"]["allowedTeams"] = ["team-site-a"]
        with self.assertRaisesRegex(flex.FlexCiliumError, "unknown-pool-configuration-field"):
            flex.validate_platform_v2_document(doc_with_allowed_teams)

        oversized_tokens = copy.deepcopy(base_doc)
        oversized_tokens["pools"]["flex-site-a"]["allowedHomeStorageClasses"] = [f"s-{i}" for i in range(flex.MAX_JSON_TOKENS)]
        with self.assertRaisesRegex(flex.FlexCiliumError, "platform-document-exceeds-16k-json-tokens"):
            flex.validate_platform_v2_document(oversized_tokens)

        # Indented output exceeding 512 KiB while compact JSON is smaller must still be rejected.
        big_indented = " " * (flex.MAX_DOCUMENT_BYTES + 1)
        with self.assertRaisesRegex(flex.FlexCiliumError, "platform-document-exceeds-512KiB"):
            flex.validate_platform_v2_document(base_doc, rendered_json=big_indented)


class Round4ReviewHardeningTests(unittest.TestCase):
    def test_lost_namespace_create_and_failed_delete_propagates_probe_namespace_and_run_in_final_report(self):
        # Case 1: Namespace CREATE loses response, UID lookup succeeds, DELETE fails -> final report keeps probeNamespace, run, probeNamespaceUID.
        runner, _, _ = _make_healthy_live_runner(ns_create_response_lost=True, delete_succeeds=False)
        res = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner,
            poll_interval=0.0,
        )
        self.assertNotEqual(res["status"], "passed")
        self.assertFalse(res["cleanup"]["complete"])
        self.assertTrue(res["cleanup"]["probeNamespace"].startswith(flex.STAGE2_PROBE_NAMESPACE_PREFIX))
        self.assertEqual(len(res["cleanup"]["run"]), 32)
        self.assertEqual(res["cleanup"]["probeNamespaceUID"], "probe-ns-uid-1")
        self.assertTrue(
            any(res["cleanup"]["probeNamespace"] in item and res["cleanup"]["run"] in item for item in res["cleanup"]["remainingResources"]),
            res["cleanup"]["remainingResources"],
        )

        # Case 2: Namespace CREATE loses response AND read-only UID recovery ALSO fails -> still retains probeNamespace and run.
        runner2, _, _ = _make_healthy_live_runner(
            ns_create_response_lost=True, ns_lookup_after_lost_create_fails=True
        )
        res2 = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner2,
            poll_interval=0.0,
        )
        self.assertFalse(res2["cleanup"]["complete"])
        self.assertTrue(res2["cleanup"]["probeNamespace"].startswith(flex.STAGE2_PROBE_NAMESPACE_PREFIX))
        self.assertEqual(len(res2["cleanup"]["run"]), 32)
        self.assertTrue(any("uid=unknown" in item and res2["cleanup"]["run"] in item for item in res2["cleanup"]["remainingResources"]))

    def test_nfs_ondelete_retain_archive_fixed_subdir_and_preexisting_available_pv_rejected_before_allocation(self):
        for label, kwargs, expected in (
            ("onDelete-retain", {"sc_parameters": {"onDelete": "retain"}}, "storageclass-nfs-ondelete-must-be-delete:retain"),
            ("onDelete-archive", {"sc_parameters": {"onDelete": "archive"}}, "storageclass-nfs-ondelete-must-be-delete:archive"),
            ("fixed-subdir", {"sc_parameters": {"subDir": "shared-dir"}}, "storageclass-fixed-subdir-forbids-probe-isolation"),
            ("available-pv", {"pre_existing_available_pv": True}, "available-pv-exists-for-storageclass"),
        ):
            with self.subTest(case=label):
                runner, _, _ = _make_healthy_live_runner(**kwargs)
                res = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner,
                    poll_interval=0.0,
                )
                self.assertEqual(res["status"], "failed")
                self.assertEqual(runner._test_allocations, [])
                self.assertTrue(any(expected in f for f in res["delegatedReceiptFailures"]), res["delegatedReceiptFailures"])

        # Dynamic template subDir (${pv.metadata.name}) is accepted.
        runner_dyn, _, _ = _make_healthy_live_runner(sc_parameters={"subDir": "pool-a/${pv.metadata.name}", "onDelete": "delete"})
        res_dyn = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_dyn,
            poll_interval=0.0,
        )
        self.assertEqual(res_dyn["mandatoryBaseline"]["pool-scoped-nfs-provisioning"]["subResults"]["provisioning"], "passed")

    def test_non_azure_site_passes_without_azure_fabric_endpoints_and_never_counts_unreachable_as_denial(self):
        # On-prem non-Azure Flex hosts cannot reach 169.254.169.254 or 168.63.129.16 from control pod.
        runner, _, _ = _make_healthy_live_runner(azure_fabric_reachable=False)
        res_non_azure = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            site_type="non-azure",
            management_target="10.250.10.5:443",
            runner=runner,
            poll_interval=0.0,
        )
        case = res_non_azure["mandatoryBaseline"]["node-host-metadata-management-denials"]
        self.assertEqual(case["status"], "passed", case)
        self.assertEqual(case["siteControls"]["azureFabric"], "not-applicable")

        # On non-azure with an explicit --metadata-target that is unreachable from control pod, must block (never pass).
        runner_meta_unreach, _, _ = _make_healthy_live_runner(
            azure_fabric_reachable=False,
            control_overrides={"metadataTargetWitnessReachable": False},
        )
        res_meta_unreach = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            site_type="non-azure",
            metadata_target="10.250.10.254:80",
            management_target="10.250.10.5:443",
            runner=runner_meta_unreach,
            poll_interval=0.0,
        )
        self.assertEqual(res_meta_unreach["mandatoryBaseline"]["node-host-metadata-management-denials"]["status"], "blocked")

    def test_azure_cli_localdns_profile_vnet_subnet_id_and_aks_protected_compliance_label(self):
        # AKS system node carrying an unrelated node-restriction.kubernetes.io/compliance=hipaa label
        # must remain an AKS system node so csi-nfs-controller placement stays valid!
        runner_label, _, _ = _make_healthy_live_runner(
            aks_node_extra_labels={"node-restriction.kubernetes.io/compliance": "hipaa"}
        )
        snap_label = flex.collect_live_snapshot(
            valid_target(), runner_label, measurements=_synthetic_live_measurements()
        )
        self.assertEqual([n["name"] for n in snap_label["nodes"]["flex"]], ["flex-site-a-01"])
        self.assertTrue(snap_label["csi"]["nfsControllerReadyOnSystem"])
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_label)["status"], "passed")

        # Azure CLI localDnsProfile.mode == "Required" (camelCase) MUST fail aks-localdns-disabled,
        # and missing localDnsProfile must NOT silently fall back to Disabled.
        for bad_profile in ({"mode": "Required"}, None):
            with self.subTest(local_dns_profile=bad_profile):
                runner_dns, _, _ = _make_healthy_live_runner(local_dns_profile=bad_profile)
                snap_dns = flex.collect_live_snapshot(
                    valid_target(), runner_dns, measurements=_synthetic_live_measurements()
                )
                probe_dns = flex.evaluate_probe_environment(valid_target(), snap_dns)
                chk = next(c for c in probe_dns["checks"] if c["check"] == "aks-localdns-disabled")
                self.assertEqual(chk["status"], "failed", chk)

    def test_imported_smoke_protocol_run_identity_supplemental_binding_spiffe_rawpath_and_authenticated_ingress(self):
        # 1. Reusing a TCP smoke receipt in the UDP slot must fail closed!
        ev_reused_tcp = passing_governance_evidence()
        ev_reused_tcp["delegatedReceipts"]["network-smoke-udp"] = copy.deepcopy(
            ev_reused_tcp["delegatedReceipts"]["network-smoke-tcp"]
        )
        res_reused = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            evidence=ev_reused_tcp,
        )
        self.assertEqual(res_reused["status"], "failed")
        self.assertTrue(any("network-protocol-mismatch" in f for f in res_reused["delegatedReceiptFailures"]))

        # Same testNamespace across TCP and UDP smoke receipts must be rejected as reused run identity.
        ev_dup_ns = passing_governance_evidence()
        ev_dup_ns["delegatedReceipts"]["network-smoke-udp"]["testNamespace"] = (
            ev_dup_ns["delegatedReceipts"]["network-smoke-tcp"]["testNamespace"]
        )
        res_dup_ns = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            evidence=ev_dup_ns,
        )
        self.assertEqual(res_dup_ns["status"], "failed")
        self.assertTrue(any("duplicate-smoke-run-reused" in f for f in res_dup_ns["delegatedReceiptFailures"]))

        # 2. Draft reader rejects a mandatory pass that contradicts its own case results (e.g. Kata CIDR or failed subResult).
        good_report = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=passing_governance_evidence(),
        )
        contradicting_report = copy.deepcopy(good_report)
        contradicting_report["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]["cidrObservation"]["runtimeClassName"] = "kata-vm-isolation"
        with self.assertRaisesRegex(flex.FlexCiliumError, "mandatory-baseline-case-contradicts-results"):
            flex.generate_registration_draft(contradicting_report, sample_topology_input(), sample_pins())

        # 3. Supplemental files from pool A cannot be credited while testing pool B!
        runner_b, _, _ = _make_healthy_live_runner()
        with self.assertRaisesRegex(flex.FlexCiliumError, "supplemental-evidence-target-mismatch:recovery"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                recovery_evidence={
                    "clusterUID": EXAMPLE_CLUSTER_UID,
                    "runtimeClassName": "other-pool",
                    "interruptionObserved": True,
                    "recovered": True,
                    "encryptedVerified": True,
                },
                runner=runner_b,
                poll_interval=0.0,
            )

        # 4. Escaped path separator (%2F) in ingressMTLS clientURI must be rejected to match Go net/url RawPath rule.
        report_mtls = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            evidence=passing_governance_evidence(optional_statuses={"blockedFQDNs": "not-run", "mutualTLS": "passed", "homeAccessModes": "not-run"}),
        )
        for bad_uri in (
            "spiffe://example.com/ns/a%2Fb/agent-uid-1",
            "spiffe://example.com/ns/a%2fb/agent-uid-1",
            "spiffe://example.com/ns/a%41b/agent-uid-1",
            "spiffe://example.com/ns/a%zzb/agent-uid-1",
        ):
            with self.subTest(bad_uri=bad_uri):
                topo_bad_uri = sample_topology_input(include_ingress_mtls=True)
                topo_bad_uri["pools"]["flex-site-a"]["ingressMTLS"]["bindings"] = [{
                    "agentUID": "agent-uid-1",
                    "namespace": "cetirun-agent-a",
                    "harness": "hermes",
                    "port": 8080,
                    "terminal": False,
                    "serverSecret": {"namespace": "cetirun-agent-a", "name": "srv-tls", "uid": "srv-uid-1"},
                    "clientSecret": {"namespace": "aks-istio-ingress", "name": "cli-tls", "uid": "cli-uid-1"},
                    "gateway": {"namespace": "aks-istio-ingress", "name": "gw", "uid": "gw-uid-1"},
                    "clientURI": bad_uri,
                }]
                with self.assertRaisesRegex(flex.FlexCiliumError, "invalid-ingress-mtls-client-uri"):
                    flex.generate_registration_draft(report_mtls, topo_bad_uri, sample_pins())

        # 5. Topology with no ingress destinations must NOT advertise authenticatedIngress: True,
        #    and validate_platform_v2_document rejects authenticatedIngress: True without usable ingress.
        topo_no_ingress = sample_topology_input()
        topo_no_ingress["pools"]["flex-site-a"]["topology"]["ingress"] = []
        draft_no_ingress = flex.generate_registration_draft(good_report, topo_no_ingress, sample_pins())
        self.assertFalse(draft_no_ingress["pools"]["flex-site-a"]["registration"]["Capabilities"]["authenticatedIngress"])

        tampered_auth_ingress = copy.deepcopy(draft_no_ingress)
        tampered_auth_ingress["pools"]["flex-site-a"]["registration"]["Capabilities"]["authenticatedIngress"] = True
        with self.assertRaisesRegex(flex.FlexCiliumError, "authenticated-ingress-requires-registered-ingress-destination"):
            flex.validate_platform_v2_document(tampered_auth_ingress)

        # 6. native-network-check.py verify requires all 4 phase result files.
        with self.assertRaisesRegex(flex.FlexCiliumError, "native-network-four-phase-results-required"):
            flex.build_native_network_verify_cmd(valid_target(), "/example/private/plan.json", ["/example/private/only-one.json"])

    def test_scheduling_aware_aks_witnesses_require_system_pool_toleration_without_flex_toleration(self):
        # Verify the scheduling-aware simulator rejects an untolerated witness Pod (Pending),
        # while _stage2_probe_pod_manifest(..., aks_system_pool=True) schedules onto tainted aks-system-0.
        runner, _, _ = _make_healthy_live_runner()
        runner.probe_create_json(valid_target(), {
            "apiVersion": "v1", "kind": "Namespace",
            "metadata": {"name": "cetirun-flex-verify-sched", "labels": {flex.STAGE2_RUN_LABEL: "run-sched"}},
        })
        untolerated = runner.probe_create_json(
            valid_target(),
            flex._stage2_probe_pod_manifest(
                "cetirun-flex-verify-sched", "run-sched", "untolerated-witness", "witness",
                EXAMPLE_PROBE_IMAGE, ["python3", "-c", "pass"], aks_system_pool=False,
            ),
        )
        self.assertEqual(untolerated["status"]["phase"], "Pending")
        self.assertNotIn("nodeName", untolerated["spec"])

        scheduled = runner.probe_create_json(
            valid_target(),
            flex._stage2_probe_pod_manifest(
                "cetirun-flex-verify-sched", "run-sched", "system-witness", "witness",
                EXAMPLE_PROBE_IMAGE, ["python3", "-c", "pass"], aks_system_pool=True,
            ),
        )
        self.assertEqual(scheduled["status"]["phase"], "Running")
        self.assertEqual(scheduled["spec"]["nodeName"], "aks-system-0")
        self.assertFalse(any(t.get("key") == "cetirun.microsoft.com/flex" for t in scheduled["spec"]["tolerations"]))


class Round5ReviewHardeningTests(unittest.TestCase):
    def test_cilium_cidr_vs_endpoint_semantics_and_non_endpoint_witness_validation(self):
        # 1. Synthetic runner enforces Cilium 1.20.5 CIDR-vs-endpoint identity semantics:
        #    without policyCIDRMatchMode=pods, egressDeny.toCIDR does NOT match a Pod IP,
        #    so an overlapping K8s NetworkPolicy allow-all permits that Pod IP while still
        #    denying a non-endpoint CIDR witness IP.
        runner_sim, _, _ = _make_healthy_live_runner()
        ns = "cetirun-flex-verify-cidrsim"
        runner_sim.probe_create_json(valid_target(), {
            "apiVersion": "v1", "kind": "Namespace",
            "metadata": {"name": ns, "labels": {flex.STAGE2_RUN_LABEL: "run-sim"}},
        })
        runner_sim.probe_create_json(
            valid_target(),
            flex._stage2_probe_pod_manifest(
                ns, "run-sim", "aks-plain-witness", "aks-plain-witness",
                EXAMPLE_PROBE_IMAGE, ["python3", "-c", "pass"], aks_system_pool=True,
            ),
        )
        runner_sim.probe_create_json(
            valid_target(),
            flex._stage2_probe_pod_manifest(
                ns, "run-sim", "egress-governed-probe", "egress-governed-probe",
                EXAMPLE_PROBE_IMAGE, ["python3", "-c", "pass"], runtime_class="flex-site-a",
            ),
        )
        runner_sim.probe_create_json(valid_target(), {
            "apiVersion": "cilium.io/v2",
            "kind": "CiliumNetworkPolicy",
            "metadata": {"name": "deny-pod-and-external", "namespace": ns},
            "spec": {
                "endpointSelector": {"matchLabels": {flex.STAGE2_RUN_LABEL: "run-sim", "role": "egress-governed-probe"}},
                "egress": [{"toCIDR": ["198.51.100.20/32", "203.0.113.10/32"]}],
                "egressDeny": [{"toCIDR": ["10.83.1.11/32", "203.0.113.10/32"]}],
            },
        })
        runner_sim.probe_create_json(valid_target(), {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "allow-all", "namespace": ns},
            "spec": {
                "podSelector": {"matchLabels": {flex.STAGE2_RUN_LABEL: "run-sim", "role": "egress-governed-probe"}},
                "policyTypes": ["Egress"],
                "egress": [{}],
            },
        })
        # Pod IP 10.83.1.11 is NOT matched by egressDeny.toCIDR -> K8s allow-all permits it!
        self.assertTrue(runner_sim._test_cilium_egress_allowed(ns, "egress-governed-probe", "10.83.1.11", 8080, "TCP"))
        # Non-endpoint restricted CIDR 203.0.113.10 IS matched by egressDeny.toCIDR -> denied despite K8s allow-all!
        self.assertFalse(runner_sim._test_cilium_egress_allowed(ns, "egress-governed-probe", "203.0.113.10", 8080, "TCP"))
        # Non-endpoint outside CIDR 198.51.100.20 IS allowed!
        self.assertTrue(runner_sim._test_cilium_egress_allowed(ns, "egress-governed-probe", "198.51.100.20", 8080, "TCP"))

        # 2. Cluster Pod IP, Node IP, Service IP, identical IPs, and half-pair are rejected before allocation.
        for label, cr, co, expected_err in (
            ("pod-cidr-ip", "10.83.1.12:8080", EXAMPLE_CIDR_OUTSIDE_WITNESS, "cidr-witness-must-be-non-endpoint-ip"),
            ("node-ip", "10.81.1.4:8080", EXAMPLE_CIDR_OUTSIDE_WITNESS, "cidr-witness-must-be-non-endpoint-ip"),
            ("service-cidr-ip", EXAMPLE_CIDR_RESTRICTED_WITNESS, "10.84.0.10:53", "cidr-witness-must-be-non-endpoint-ip"),
            ("same-ip", "203.0.113.10:8080", "203.0.113.10:8081", "distinct-cidr-witness-ips-required"),
            ("half-pair", EXAMPLE_CIDR_RESTRICTED_WITNESS, "", "cidr-witness-pair-required"),
        ):
            with self.subTest(case=label):
                runner_bad, _, _ = _make_healthy_live_runner()
                with self.assertRaisesRegex(flex.FlexCiliumError, expected_err):
                    flex.evaluate_verify_governance(
                        valid_target(),
                        runtime_class="flex-site-a",
                        runtime_handler="runc",
                        storage_class="flex-nfs-site-a",
                        probe_image=EXAMPLE_PROBE_IMAGE,
                        kata_pool_present=False,
                        cidr_restricted_witness=cr,
                        cidr_outside_witness=co,
                        runner=runner_bad,
                        poll_interval=0.0,
                    )
                self.assertEqual(runner_bad._test_allocations, [])

        # 3. Omitting CIDR witnesses leaves default-deny-precedence-cidr-ports honestly not-run (never passed).
        runner_none, _, _ = _make_healthy_live_runner()
        res_none = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_none,
            poll_interval=0.0,
        )
        case_none = res_none["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]
        self.assertEqual(case_none["status"], "not-run", case_none)
        self.assertEqual(case_none["reason"], "cidr-witnesses-not-provided")
        self.assertEqual(case_none["subResults"], {"portSmoke": "passed", "cidrVerify": "not-run"})

        # 4. Unreachable restricted or outside non-endpoint witness blocks (never counts unreachable as denial).
        for label, kwargs in (
            ("restricted-unreachable", {"cidr_restricted_reachable": False}),
            ("outside-unreachable", {"cidr_outside_reachable": False}),
        ):
            with self.subTest(case=label):
                runner_unreach, _, _ = _make_healthy_live_runner(**kwargs)
                res_unreach = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    runner=runner_unreach,
                    poll_interval=0.0,
                )
                case_u = res_unreach["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]
                self.assertEqual(case_u["status"], "blocked", case_u)
                self.assertEqual(case_u["reason"], "pool-scoped-cidr-witness-unreachable")

    def test_nfs_controller_default_ondelete_volume_handle_and_v411_subdir_placeholders(self):
        # 1. Omitted StorageClass onDelete with controller default retain/archive (or explicit SC onDelete=delete
        #    while controller default is retain, because csi-driver-nfs v4.11.0 DeleteVolume falls back to
        #    defaultOnDeletePolicy when volumeHandle segment 5 is empty) must fail BEFORE allocating PVC/Pods.
        for label, kwargs, expected_err in (
            (
                "omitted-sc-controller-retain",
                {"nfs_controller_default_on_delete": "retain"},
                "storageclass-nfs-controller-default-ondelete-must-be-delete:retain",
            ),
            (
                "omitted-sc-controller-archive-spaced-flag",
                {"nfs_controller_args": ["-default-ondelete-policy", "archive"]},
                "storageclass-nfs-controller-default-ondelete-must-be-delete:archive",
            ),
            (
                "explicit-sc-delete-but-controller-retain",
                {"sc_parameters": {"onDelete": "delete"}, "nfs_controller_default_on_delete": "retain"},
                "storageclass-nfs-controller-default-ondelete-must-be-delete:retain",
            ),
            (
                "controller-unavailable",
                {"csi_controller_on_system": False},
                "storageclass-nfs-effective-ondelete-unverified:nfs-controller-pods-unavailable",
            ),
            (
                "unsupported-pvc-uid-placeholder",
                {"sc_parameters": {"subDir": "${pvc.metadata.uid}"}},
                "storageclass-unsupported-nfs-subdir-placeholder",
            ),
            (
                "unsupported-pvc-uid-with-prefix",
                {"sc_parameters": {"subDir": "pool-a/${pvc.metadata.uid}"}},
                "storageclass-unsupported-nfs-subdir-placeholder",
            ),
            (
                "pvc-name-only-not-cross-namespace-unique",
                {"sc_parameters": {"subDir": "${pvc.metadata.name}"}},
                "storageclass-fixed-subdir-forbids-probe-isolation",
            ),
        ):
            with self.subTest(case=label):
                runner, _, _ = _make_healthy_live_runner(**kwargs)
                res = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner,
                    poll_interval=0.0,
                )
                self.assertEqual(res["status"], "failed", res)
                self.assertEqual(runner._test_allocations, [])
                self.assertTrue(
                    any(expected_err in f for f in res["delegatedReceiptFailures"]),
                    res["delegatedReceiptFailures"],
                )

        # 2. Fake provisioner matches csi-driver-nfs v4.11.0: ${pvc.metadata.uid} stays literal (NOT substituted).
        runner_lit, _, _ = _make_healthy_live_runner(sc_parameters={"subDir": "${pvc.metadata.uid}"})
        runner_lit.probe_create_json(valid_target(), {
            "apiVersion": "v1", "kind": "PersistentVolumeClaim",
            "metadata": {"name": "flex-home-probe", "namespace": "cetirun-flex-verify-lit"},
            "spec": {"storageClassName": "flex-nfs-site-a"},
        })
        pv_lit = runner_lit._test_created_pvs["pv-flex-home-probe"]
        self.assertIn("#${pvc.metadata.uid}#", pv_lit["spec"]["csi"]["volumeHandle"])

        # 3. Supported unique subDir (${pvc.metadata.namespace}/${pvc.metadata.name}) succeeds.
        runner_ok, _, _ = _make_healthy_live_runner(
            sc_parameters={"subDir": "${pvc.metadata.namespace}/${pvc.metadata.name}", "onDelete": "delete"}
        )
        res_ok = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_ok,
            poll_interval=0.0,
        )
        self.assertEqual(res_ok["mandatoryBaseline"]["pool-scoped-nfs-provisioning"]["subResults"]["provisioning"], "passed")

        # 4. Post-bind PV volumeHandle encoding #retain or #archive fails closed even when volumeAttributes has no onDelete.
        for bad_handle in (
            "nfs.example.internal#exports/flex-a#pv-flex-home-probe##retain",
            "nfs.example.internal#exports/flex-a#pv-flex-home-probe##archive",
        ):
            with self.subTest(volume_handle=bad_handle):
                runner_vh, _, _ = _make_healthy_live_runner(pv_volume_handle_override=bad_handle)
                res_vh = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner_vh,
                    poll_interval=0.0,
                )
                self.assertNotEqual(res_vh["status"], "passed")
                self.assertFalse(res_vh["cleanup"]["verified"])
                self.assertTrue(
                    any("probe-pv-not-fresh-isolated-dynamic-nfs-volume" in r for r in res_vh["cleanup"]["remainingResources"]),
                    res_vh["cleanup"]["remainingResources"],
                )

    def test_supplemental_evidence_requires_live_uids_and_rejects_replaced_runtime_or_storage_class(self):
        # 1. Missing runtimeClassUID on recovery, isolation, or optional evidence must be rejected.
        runner, _, _ = _make_healthy_live_runner()
        with self.assertRaisesRegex(flex.FlexCiliumError, "supplemental-evidence-missing-runtimeclass-uid:recovery"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                recovery_evidence={
                    "clusterUID": EXAMPLE_CLUSTER_UID,
                    "runtimeClassName": "flex-site-a",
                    "interruptionObserved": True,
                    "recovered": True,
                    "encryptedVerified": True,
                },
                runner=runner,
                poll_interval=0.0,
            )

        # 2. Missing storageClassUID on isolation or optional homeAccessModes must be rejected.
        with self.assertRaisesRegex(flex.FlexCiliumError, "supplemental-evidence-missing-storageclass-uid:isolation"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                isolation_evidence={
                    "clusterUID": EXAMPLE_CLUSTER_UID,
                    "runtimeClassName": "flex-site-a",
                    "runtimeClassUID": "live-rc-flex-a-uid",
                    "storageClassName": "flex-nfs-site-a",
                    "crossPoolDenied": True,
                    "otherPoolWitnessReachable": True,
                },
                runner=runner,
                poll_interval=0.0,
            )

        with self.assertRaisesRegex(flex.FlexCiliumError, "supplemental-evidence-missing-storageclass-uid:optional"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                optional_evidence={
                    "testedTarget": {
                        "clusterUID": EXAMPLE_CLUSTER_UID,
                        "runtimeClassName": "flex-site-a",
                        "runtimeClassUID": "live-rc-flex-a-uid",
                        "storageClassName": "flex-nfs-site-a",
                    },
                    "optionalCapabilities": {
                        "homeAccessModes": {
                            "status": "passed",
                            "witnessReachable": True,
                            "testedAccessModes": ["ReadWriteOncePod", "ReadWriteOnce"],
                        },
                    },
                },
                runner=runner,
                poll_interval=0.0,
            )

        # 3. After RuntimeClass replacement (same name, new live UID), stale recovery observation is rejected.
        runner_rc_replaced, _, _ = _make_healthy_live_runner(rc_uid="live-rc-flex-a-uid-replaced")
        with self.assertRaisesRegex(flex.FlexCiliumError, "supplemental-evidence-runtimeclass-uid-mismatch:recovery"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                recovery_evidence={
                    "clusterUID": EXAMPLE_CLUSTER_UID,
                    "runtimeClassName": "flex-site-a",
                    "runtimeClassUID": "live-rc-flex-a-uid",
                    "interruptionObserved": True,
                    "recovered": True,
                    "encryptedVerified": True,
                },
                runner=runner_rc_replaced,
                poll_interval=0.0,
            )

        # 4. After StorageClass replacement (same name, new live UID), stale homeAccessModes observation
        #    cannot enable ReadWriteOncePod on the untested replacement StorageClass.
        runner_sc_replaced, _, _ = _make_healthy_live_runner(sc_uid="live-sc-nfs-a-uid-replaced")
        with self.assertRaisesRegex(flex.FlexCiliumError, "supplemental-evidence-storageclass-uid-mismatch:optional"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                optional_evidence={
                    "testedTarget": {
                        "clusterUID": EXAMPLE_CLUSTER_UID,
                        "runtimeClassName": "flex-site-a",
                        "runtimeClassUID": "live-rc-flex-a-uid",
                        "storageClassName": "flex-nfs-site-a",
                        "storageClassUID": "live-sc-nfs-a-uid",
                    },
                    "optionalCapabilities": {
                        "homeAccessModes": {
                            "status": "passed",
                            "witnessReachable": True,
                            "testedAccessModes": ["ReadWriteOncePod", "ReadWriteOnce"],
                        },
                    },
                },
                runner=runner_sc_replaced,
                poll_interval=0.0,
            )

    def test_smoke_receipt_missing_runtime_class_is_rejected_everywhere(self):
        # 1. Imported smoke receipt lacking runtimeClass must be rejected by both _smoke_network_checks_passed
        #    and evaluate_verify_governance (never bound to the enclosing report's current target).
        ev_missing_rc = passing_governance_evidence()
        ev_missing_rc["delegatedReceipts"]["network-smoke-tcp"].pop("runtimeClass", None)
        self.assertFalse(
            flex._smoke_network_checks_passed(
                ev_missing_rc["delegatedReceipts"]["network-smoke-tcp"],
                expected_protocol="TCP",
                expected_runtime_class="flex-site-a",
            )
        )
        res_imp = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            evidence=ev_missing_rc,
        )
        self.assertEqual(res_imp["status"], "failed", res_imp)
        self.assertTrue(
            any("network-smoke-tcp:runtime-class-mismatch" in f for f in res_imp["delegatedReceiptFailures"]),
            res_imp["delegatedReceiptFailures"],
        )
        self.assertEqual(res_imp["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]["status"], "failed")

        # 2. Live delegated producer omitting runtimeClass must also fail closed.
        runner_no_rc, _, _ = _make_healthy_live_runner(smoke_omit_runtime_class=True)
        res_live = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            runner=runner_no_rc,
            poll_interval=0.0,
        )
        self.assertEqual(res_live["status"], "failed", res_live)
        self.assertTrue(
            any("runtime-class-mismatch" in f for f in res_live["delegatedReceiptFailures"]),
            res_live["delegatedReceiptFailures"],
        )

        # 3. registration-draft rejects a report whose embedded delegatedReceipts omit runtimeClass.
        good_report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            evidence=passing_governance_evidence(),
        )
        tampered = copy.deepcopy(good_report)
        tampered["delegatedReceipts"] = copy.deepcopy(ev_missing_rc["delegatedReceipts"])
        with self.assertRaisesRegex(flex.FlexCiliumError, "report-smoke-receipt-invalid:network-smoke-tcp"):
            flex.generate_registration_draft(tampered, sample_topology_input(), sample_pins())


class Round6ReviewHardeningTests(unittest.TestCase):
    def test_overlapping_network_policy_requires_state_flip_from_blocked_to_allowed(self):
        # When the overlapping allow-all NetworkPolicy has not yet propagated into the datapath,
        # outside remains blocked (indistinguishable from Phase 1) and CIDR precedence MUST NOT pass.
        runner_unpropagated, _, _ = _make_healthy_live_runner(np_propagation_enabled=False)
        res_unprop = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            runner=runner_unpropagated,
            poll_interval=0.0,
        )
        case_unprop = res_unprop["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]
        self.assertEqual(case_unprop["status"], "blocked", case_unprop)
        self.assertEqual(case_unprop["reason"], "overlapping-allow-policy-effect-not-observed")
        self.assertTrue(case_unprop["cidrObservation"]["cidrOutsideBlockedBeforeOverlap"])
        self.assertFalse(case_unprop["cidrObservation"]["cidrOverlapPolicyObserved"])

        # Once the overlapping NetworkPolicy propagates, outside flips blocked -> allowed while
        # restricted stays denied by egressDeny.toCIDR.
        runner_ok, _, _ = _make_healthy_live_runner(np_propagation_enabled=True)
        res_ok = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            runner=runner_ok,
            poll_interval=0.0,
        )
        case_ok = res_ok["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]
        self.assertEqual(case_ok["status"], "passed", case_ok)
        self.assertTrue(case_ok["cidrObservation"]["cidrOutsideBlockedBeforeOverlap"])
        self.assertTrue(case_ok["cidrObservation"]["cidrOverlapPolicyObserved"])
        self.assertTrue(case_ok["cidrObservation"]["cidrDenyOverOverlappingAllow"])

    def test_smoke_receipts_bind_cluster_uid_and_runtime_class_uid_on_import_and_live(self):
        # 1. Imported smoke receipts from another cluster or replaced RuntimeClass UID must fail.
        for label, field, bad_val, expected_fail in (
            ("wrong-cluster-uid", "clusterUID", "other-cluster-uid", "network-smoke-tcp:cluster-uid-mismatch"),
            ("missing-cluster-uid", "clusterUID", None, "network-smoke-tcp:cluster-uid-mismatch"),
            ("wrong-rc-uid", "runtimeClassUID", "replaced-rc-uid", "network-smoke-tcp:runtime-class-uid-mismatch"),
            ("missing-rc-uid", "runtimeClassUID", None, "network-smoke-tcp:runtime-class-uid-mismatch"),
        ):
            with self.subTest(case=label):
                ev = passing_governance_evidence()
                if bad_val is None:
                    ev["delegatedReceipts"]["network-smoke-tcp"].pop(field, None)
                else:
                    ev["delegatedReceipts"]["network-smoke-tcp"][field] = bad_val
                res = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    evidence=ev,
                )
                self.assertEqual(res["status"], "failed", res)
                self.assertTrue(
                    any(expected_fail in f for f in res["delegatedReceiptFailures"]),
                    res["delegatedReceiptFailures"],
                )
                self.assertEqual(res["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]["status"], "failed")

        # 2. Live smoke receipt with mismatched clusterUID or runtimeClassUID fails closed.
        runner_other_cluster, _, _ = _make_healthy_live_runner(smoke_cluster_uid_override="other-cluster-uid")
        res_live = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            runner=runner_other_cluster,
            poll_interval=0.0,
        )
        self.assertEqual(res_live["status"], "failed", res_live)
        self.assertTrue(any("cluster-uid-mismatch" in f for f in res_live["delegatedReceiptFailures"]))

    def test_interrupted_local_probe_with_failed_cleanup_preserves_run_namespace_and_uids(self):
        # 1. Python API preserves run, probeNamespace, probeNamespaceUID, boundPV, and remainingResources
        #    on FlexCiliumInterruptedError (a KeyboardInterrupt subclass) before propagating cancellation.
        runner, _, _ = _make_healthy_live_runner(
            interrupt_on_exec_pod="egress-governed-probe",
            delete_succeeds=False,
        )
        with self.assertRaises(flex.FlexCiliumInterruptedError) as raised:
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                kata_pool_present=False,
                runner=runner,
                poll_interval=0.0,
            )
        self.assertIsInstance(raised.exception, KeyboardInterrupt)
        cleanup = raised.exception.cleanup
        self.assertFalse(cleanup["complete"])
        self.assertTrue(cleanup["probeNamespace"].startswith(flex.STAGE2_PROBE_NAMESPACE_PREFIX))
        self.assertEqual(len(cleanup["run"]), 32)
        self.assertEqual(cleanup["probeNamespaceUID"], "probe-ns-uid-1")
        self.assertEqual(cleanup["boundPV"], {"name": "pv-flex-home-probe", "uid": "pv-uid-flex-home-probe"})
        self.assertTrue(
            any(cleanup["probeNamespace"] in item and cleanup["run"] in item for item in cleanup["remainingResources"]),
            cleanup["remainingResources"],
        )

        # 2. CLI returns exit code 130 with structured JSON containing the remaining resource record.
        runner_cli, _, _ = _make_healthy_live_runner(
            interrupt_on_exec_pod="egress-governed-probe",
            delete_succeeds=False,
        )
        code, payload = invoke_cli(
            [
                "verify-governance",
                *target_argv(),
                "--runtime-class", "flex-site-a",
                "--runtime-handler", "runc",
                "--storage-class", "flex-nfs-site-a",
                "--probe-image", EXAMPLE_PROBE_IMAGE,
                "--no-kata-pool",
            ],
            runner=runner_cli,
        )
        self.assertEqual(code, 130)
        self.assertEqual(payload["status"], "cancelled")
        self.assertFalse(payload["qualifiesExecution"])
        self.assertTrue(payload["cleanup"]["probeNamespace"].startswith(flex.STAGE2_PROBE_NAMESPACE_PREFIX))
        self.assertEqual(payload["cleanup"]["probeNamespaceUID"], "probe-ns-uid-1")
        self.assertEqual(payload["cleanup"]["boundPV"]["uid"], "pv-uid-flex-home-probe")
        self.assertTrue(len(payload["cleanup"]["remainingResources"]) >= 1)

    def test_status_flags_non_disabled_pool_localdns_and_exits_nonzero(self):
        for bad_profile in ({"mode": "Required"}, None):
            with self.subTest(local_dns_profile=bad_profile):
                runner, _, _ = _make_healthy_live_runner(local_dns_profile=bad_profile)
                with patch.object(flex, "read_json_file", return_value=_synthetic_live_measurements()):
                    code, out = invoke_cli(
                        ["status", *target_argv(), "--measurements-file", "measurements.json"],
                        runner=runner,
                    )
                self.assertEqual(code, 1, out)
                self.assertEqual(out["status"], "drifted", out)
                self.assertFalse(out["aksPrerequisites"]["localDNSAllDisabled"])
                reasons = [f["reason"] for f in out["findings"]]
                self.assertIn("aks-localdns-not-disabled", reasons)

    def test_importing_non_azure_report_into_azure_site_is_rejected(self):
        # 1. Importing a non-azure report directly for an azure site raises site-type mismatch.
        ev_non_azure = passing_governance_evidence(site_type="non-azure")
        with self.assertRaisesRegex(flex.FlexCiliumError, "governance-evidence-site-type-mismatch"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                site_type="azure",
                evidence=ev_non_azure,
            )

        # 2. Even if top-level/testedTarget siteType is stripped, siteControls.azureFabric == "not-applicable"
        #    cannot pass when imported for site_type="azure".
        ev_stripped = copy.deepcopy(ev_non_azure)
        ev_stripped.pop("siteType", None)
        ev_stripped["testedTarget"].pop("siteType", None)
        res_stripped = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            site_type="azure",
            evidence=ev_stripped,
        )
        self.assertNotEqual(res_stripped["status"], "passed", res_stripped)
        self.assertEqual(res_stripped["mandatoryBaseline"]["node-host-metadata-management-denials"]["status"], "blocked")

        # 3. A tampered report claiming siteType="azure" with azureFabric="not-applicable" is rejected by registration-draft.
        good_azure = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            site_type="azure",
            evidence=passing_governance_evidence(site_type="azure"),
        )
        tampered = copy.deepcopy(good_azure)
        tampered["mandatoryBaseline"]["node-host-metadata-management-denials"]["siteControls"]["azureFabric"] = "not-applicable"
        with self.assertRaisesRegex(flex.FlexCiliumError, "mandatory-baseline-case-contradicts-results"):
            flex.generate_registration_draft(tampered, sample_topology_input(), sample_pins())


class Round7ReviewHardeningTests(unittest.TestCase):
    def test_interrupt_after_pvc_create_before_pv_uid_read_tracks_claim_and_marks_unverified(self):
        # Case 1: PVC binds on server, run is interrupted during Pod creation BEFORE PV UID is read,
        # and PVC/PV recovery fails -> cleanup MUST NOT report complete=True / verified=True!
        runner_unrec, _, _ = _make_healthy_live_runner(
            pvc_create_hides_volume_name=True,
            interrupt_on_create_pod="aks-witness",
            pvc_lookup_fails=True,
            pv_lookup_fails=True,
        )
        with self.assertRaises(flex.FlexCiliumInterruptedError) as raised1:
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                kata_pool_present=False,
                runner=runner_unrec,
                poll_interval=0.0,
            )
        cl1 = raised1.exception.cleanup
        self.assertFalse(cl1["complete"])
        self.assertFalse(cl1["verified"])
        self.assertEqual(cl1["probePVC"]["name"], "flex-home-probe")
        self.assertTrue(
            any("pvc/" in item and "flex-home-probe" in item for item in cl1["remainingResources"]),
            cl1["remainingResources"],
        )

        # Case 2: PVC binds on server, run is interrupted BEFORE main flow reads PV UID,
        # finally recovers PV binding before deleting Namespace, and PV fails to reclaim ->
        # cleanup reports the surviving PV UID rather than silently skipping PV reclamation!
        runner_rec, _, _ = _make_healthy_live_runner(
            pvc_create_hides_volume_name=True,
            interrupt_on_create_pod="aks-witness",
            pv_reclaims_on_ns_delete=False,
        )
        with self.assertRaises(flex.FlexCiliumInterruptedError) as raised2:
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                kata_pool_present=False,
                runner=runner_rec,
                poll_interval=0.0,
                cleanup_timeout=0.05,
            )
        cl2 = raised2.exception.cleanup
        self.assertFalse(cl2["complete"])
        self.assertFalse(cl2["verified"])
        self.assertEqual(cl2["boundPV"], {"name": "pv-flex-home-probe", "uid": "pv-uid-flex-home-probe"})
        self.assertTrue(
            any("pv/pv-flex-home-probe(uid=pv-uid-flex-home-probe)" in item for item in cl2["remainingResources"]),
            cl2["remainingResources"],
        )

    def test_first_smoke_leftover_and_second_smoke_cancellation_result_preserved(self):
        # First smoke (TCP) leaves a leftover namespace; second smoke (UDP) is interrupted and
        # returns its final JSON during cleanup grace -> cancellation preserves BOTH namespaces!
        udp_final = {
            "version": "v1",
            "mode": "network-smoke",
            "status": "blocked",
            "qualifiesExecution": False,
            "testNamespace": "cetirun-sandbox-probe-udp-leftover",
            "cleanupComplete": False,
        }
        runner, _, _ = _make_healthy_live_runner(
            smoke_tcp_cleanup_complete=False,
            smoke_interrupt_protocol="UDP",
            smoke_interrupt_doc=udp_final,
        )
        code, payload = invoke_cli(
            [
                "verify-governance",
                *target_argv(),
                "--runtime-class", "flex-site-a",
                "--runtime-handler", "runc",
                "--storage-class", "flex-nfs-site-a",
                "--probe-image", EXAMPLE_PROBE_IMAGE,
                "--no-kata-pool",
            ],
            runner=runner,
        )
        self.assertEqual(code, 130)
        self.assertEqual(payload["status"], "cancelled")
        rem = payload["cleanup"]["remainingResources"]
        smoke_runs = payload["cleanup"]["smokeRuns"]
        tcp_run = smoke_runs["network-smoke-tcp"]["run"]
        tcp_ns = smoke_runs["network-smoke-tcp"]["namespace"]
        self.assertIn(f"network-smoke-tcp:{tcp_ns}(run={tcp_run})", rem)
        self.assertTrue(
            any(item.startswith("network-smoke-udp:cetirun-sandbox-probe-udp-leftover(run=") for item in rem),
            rem,
        )

        # Also test real Popen cancellation path in run_delegated_script captures final stdout document.
        class CancelWithFinalDocProc:
            def __init__(self, *_a, **_kw):
                self.pid = 424242
                self.returncode = 130
                self._calls = 0

            def communicate(self, timeout=None):
                self._calls += 1
                if self._calls == 1:
                    raise KeyboardInterrupt
                return (json.dumps(udp_final), "")

            def send_signal(self, _sig):
                pass

            def terminate(self):
                pass

            def kill(self):
                pass

        popen_runner = flex.ExplicitTargetRunner(subprocess_popen=CancelWithFinalDocProc)
        with self.assertRaises(flex.FlexCiliumInterruptedError) as raised:
            popen_runner.run_delegated_script(["python3", "-B", "scripts/sandbox-platform-qualify.py", "network-smoke"])
        self.assertEqual(raised.exception.document["testNamespace"], "cetirun-sandbox-probe-udp-leftover")

    def test_measurements_file_must_match_live_cluster_uid_and_id(self):
        runner, _, _ = _make_healthy_live_runner()
        # Missing clusterUID in measurements file must be rejected.
        m_missing = _synthetic_live_measurements()
        m_missing.pop("target", None)
        with self.assertRaisesRegex(flex.FlexCiliumError, "measurements-cluster-uid-mismatch"):
            flex.collect_live_snapshot(valid_target(), runner, measurements=m_missing)

        # Wrong clusterUID (another cluster's measurements file) must be rejected.
        m_wrong_uid = _synthetic_live_measurements()
        m_wrong_uid["target"]["clusterUID"] = "other-cluster-uid"
        with self.assertRaisesRegex(flex.FlexCiliumError, "measurements-cluster-uid-mismatch"):
            flex.collect_live_snapshot(valid_target(), runner, measurements=m_wrong_uid)

        # Wrong clusterId must be rejected.
        m_wrong_id = _synthetic_live_measurements()
        m_wrong_id["target"]["clusterId"] = "/subscriptions/other/resourceGroups/rg/providers/Microsoft.ContainerService/managedClusters/other"
        with self.assertRaisesRegex(flex.FlexCiliumError, "measurements-cluster-id-mismatch"):
            flex.collect_live_snapshot(valid_target(), runner, measurements=m_wrong_id)

    def test_platform_control_input_budget_1024_enforced_before_writing_draft(self):
        report = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", evidence=passing_governance_evidence(),
        )
        # 130 peers x 8 IPs each = 130 + 1040 = 1170 entries > 1024 Operator budget,
        # while staying well under the 512 KiB byte cap, 16K JSON token cap, and 128 object cap.
        topo_over = sample_topology_input()
        peers = []
        for idx in range(130):
            base_octet = 100 + idx
            peers.append({
                "name": f"peer-{idx:03d}",
                "namespace": "cetirun",
                "uid": f"live-peer-uid-{idx:03d}",
                "ips": [f"10.200.{base_octet}.{host}" for host in range(1, 9)],
            })
        topo_over["pools"]["flex-site-a"]["topology"]["peers"] = peers
        with self.assertRaisesRegex(flex.FlexCiliumError, "platform-control-input-budget-exceeded"):
            flex.generate_registration_draft(report, topo_over, sample_pins())

    def test_imported_governance_report_verifies_requested_management_metadata_and_cidr_targets(self):
        ev = passing_governance_evidence()
        # 1. Requesting a different management_target leaves node-host-metadata-management-denials not-run.
        res_mgmt = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            management_target="10.250.99.99:443",
            evidence=ev,
        )
        case_m = res_mgmt["mandatoryBaseline"]["node-host-metadata-management-denials"]
        self.assertEqual(case_m["status"], "not-run", case_m)
        self.assertEqual(case_m["reason"], "management-target-mismatch")
        self.assertNotEqual(res_mgmt["status"], "passed")

        # 2. Report omitting managementTarget identity in siteControls cannot pass import or draft.
        ev_no_mgmt = copy.deepcopy(ev)
        ev_no_mgmt["mandatoryBaseline"]["node-host-metadata-management-denials"]["siteControls"].pop("managementTarget", None)
        res_no_mgmt = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            evidence=ev_no_mgmt,
        )
        self.assertEqual(res_no_mgmt["mandatoryBaseline"]["node-host-metadata-management-denials"]["status"], "not-run")
        self.assertEqual(res_no_mgmt["mandatoryBaseline"]["node-host-metadata-management-denials"]["reason"], "management-target-identity-unrecorded")

        # 3. Requesting different CIDR witnesses leaves default-deny-precedence-cidr-ports not-run.
        res_cidr = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            cidr_restricted_witness="203.0.113.99:8080",
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            evidence=ev,
        )
        case_c = res_cidr["mandatoryBaseline"]["default-deny-precedence-cidr-ports"]
        self.assertEqual(case_c["status"], "not-run", case_c)
        self.assertEqual(case_c["reason"], "cidr-restricted-witness-target-mismatch")

        # 4. Non-azure import requesting a different metadata_target leaves case not-run.
        ev_non_az = passing_governance_evidence(site_type="non-azure")
        ev_non_az["mandatoryBaseline"]["node-host-metadata-management-denials"]["siteControls"]["metadataTarget"] = "verified"
        ev_non_az["mandatoryBaseline"]["node-host-metadata-management-denials"]["siteControls"]["metadataTargetAddress"] = "10.250.10.254:80"
        res_meta = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            site_type="non-azure",
            metadata_target="10.250.99.254:80",
            evidence=ev_non_az,
        )
        self.assertEqual(res_meta["mandatoryBaseline"]["node-host-metadata-management-denials"]["status"], "not-run")
        self.assertEqual(res_meta["mandatoryBaseline"]["node-host-metadata-management-denials"]["reason"], "metadata-target-mismatch")

    def test_status_detects_nfs_node_ds_drift_and_stalled_cilium_or_csi_worker_pod_rollout(self):
        # 1. Pinned csi-nfs-controller (4.11.0) must NOT mask a drifted csi-nfs-node DaemonSet (4.9.0).
        runner_ds, _, _ = _make_healthy_live_runner(nfs_node_ds_version="4.9.0")
        with patch.object(flex, "read_json_file", return_value=_synthetic_live_measurements()):
            code_ds, out_ds = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_ds,
            )
        self.assertEqual(code_ds, 1, out_ds)
        self.assertEqual(out_ds["status"], "drifted")
        csi_finding = next(f for f in out_ds["findings"] if f["reason"] == "csi-driver-nfs-version-drift")
        self.assertEqual(csi_finding["details"]["nodeTemplate"], "4.9.0")

        # 2. Stalled Cilium rollout: DS template shows 1.20.5, but Ready Flex Pod still runs 1.19.1.
        runner_cil, _, _ = _make_healthy_live_runner(cilium_flex_pod_version="1.19.1")
        with patch.object(flex, "read_json_file", return_value=_synthetic_live_measurements()):
            code_cil, out_cil = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_cil,
            )
        self.assertEqual(code_cil, 1, out_cil)
        self.assertEqual(out_cil["status"], "drifted")
        cil_finding = next(f for f in out_cil["findings"] if f["reason"] == "cilium-version-drift")
        self.assertTrue(
            any(p["pod"] == "cilium-flex-0" and p["observed"] == "1.19.1" for p in cil_finding["details"]["driftedPods"]),
            cil_finding,
        )

        # 3. Stalled CSI node rollout: DS template shows 4.11.0, but Ready Flex Pod still runs 4.10.0.
        runner_csi_pod, _, _ = _make_healthy_live_runner(nfs_node_flex_pod_version="4.10.0")
        with patch.object(flex, "read_json_file", return_value=_synthetic_live_measurements()):
            code_cp, out_cp = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_csi_pod,
            )
        self.assertEqual(code_cp, 1, out_cp)
        self.assertEqual(out_cp["status"], "drifted")
        cp_finding = next(f for f in out_cp["findings"] if f["reason"] == "csi-driver-nfs-version-drift")
        self.assertTrue(
            any(p["pod"] == "csi-nfs-node-flex-0" and p["observed"] == "4.10.0" for p in cp_finding["details"]["driftedPods"]),
            cp_finding,
        )


class Round8ReviewHardeningTests(unittest.TestCase):
    """Regression coverage for PR #766 Round 8 review findings."""

    def test_smoke_interrupt_without_output_and_second_smoke_spawn_failure_preserve_run_and_namespace(self):
        # 1. Smoke child interrupted after namespace creation with NO JSON output at all:
        # parent passed --run-id and must report exact run + namespace (never bare 'unconfirmed').
        runner_int, _, _ = _make_healthy_live_runner(
            smoke_interrupt_protocol="UDP",
            smoke_interrupt_doc=None,
        )
        code_i, payload_i = invoke_cli(
            [
                "verify-governance",
                *target_argv(),
                "--runtime-class", "flex-site-a",
                "--runtime-handler", "runc",
                "--storage-class", "flex-nfs-site-a",
                "--probe-image", EXAMPLE_PROBE_IMAGE,
                "--no-kata-pool",
            ],
            runner=runner_int,
        )
        self.assertEqual(code_i, 130, payload_i)
        self.assertEqual(payload_i["status"], "cancelled")
        udp_info = payload_i["cleanup"]["smokeRuns"]["network-smoke-udp"]
        self.assertRegex(udp_info["run"], r"^[0-9a-f]{32}$")
        self.assertEqual(udp_info["namespace"], f"cetirun-sandbox-probe-{udp_info['run'][:12]}")
        self.assertIn(
            f"network-smoke-udp:{udp_info['namespace']}(run={udp_info['run']})",
            payload_i["cleanup"]["remainingResources"],
        )
        self.assertFalse(any("unconfirmed" in item for item in payload_i["cleanup"]["remainingResources"]))

        # 2. First smoke child (TCP) leaves behind a namespace, then second smoke child (UDP)
        # fails to start (OSError). Report must NOT discard the TCP leftover or either run/namespace.
        runner_spawn, _, _ = _make_healthy_live_runner(
            smoke_tcp_cleanup_complete=False,
            smoke_spawn_error_protocol="UDP",
        )
        code_s, payload_s = invoke_cli(
            [
                "verify-governance",
                *target_argv(),
                "--runtime-class", "flex-site-a",
                "--runtime-handler", "runc",
                "--storage-class", "flex-nfs-site-a",
                "--probe-image", EXAMPLE_PROBE_IMAGE,
                "--no-kata-pool",
            ],
            runner=runner_spawn,
        )
        self.assertEqual(code_s, 1, payload_s)
        self.assertEqual(payload_s["status"], "failed")
        cl = payload_s["cleanup"]
        self.assertFalse(cl["complete"])
        self.assertFalse(cl["verified"])
        tcp_run = cl["smokeRuns"]["network-smoke-tcp"]
        udp_run = cl["smokeRuns"]["network-smoke-udp"]
        self.assertRegex(tcp_run["run"], r"^[0-9a-f]{32}$")
        self.assertEqual(tcp_run["namespace"], f"cetirun-sandbox-probe-{tcp_run['run'][:12]}")
        self.assertFalse(tcp_run["cleanupComplete"])
        self.assertRegex(udp_run["run"], r"^[0-9a-f]{32}$")
        self.assertEqual(udp_run["namespace"], f"cetirun-sandbox-probe-{udp_run['run'][:12]}")
        self.assertNotEqual(tcp_run["run"], udp_run["run"])
        self.assertIs(udp_run["started"], False)
        self.assertEqual(udp_run["error"], "delegated-script-spawn-failed")
        self.assertIn(
            f"network-smoke-tcp:{tcp_run['namespace']}(run={tcp_run['run']})",
            cl["remainingResources"],
        )

    def test_status_requires_ready_csi_node_on_every_flex_worker_and_ready_controller_on_system_pool(self):
        second_flex = {
            "metadata": {
                "name": "flex-site-a-02",
                "labels": {
                    "kubernetes.io/os": "linux",
                    "node-restriction.kubernetes.io/cetirun-pool": "flex-site-a",
                    "aks-flex-node.azure.com/version": "0.4.0",
                },
            },
            "spec": {
                "providerID": "",
                "podCIDR": "10.83.130.0/24",
                "taints": [{"key": "cetirun.microsoft.com/flex", "value": "flex-site-a", "effect": "NoSchedule"}],
            },
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "nodeInfo": {"kernelVersion": "7.0.0-1020-azure"},
                "addresses": [{"type": "InternalIP", "address": "10.82.1.12"}],
            },
        }
        meas = _synthetic_live_measurements()
        meas["flexHostReadiness"].append({
            "node": "flex-site-a-02",
            "kernelVersion": "7.0.0-1020-azure",
            "kernelModules": {mod: True for mod in flex.REQUIRED_KERNEL_MODULES},
            "iptablesMode": "nft",
            "iptablesNftNetAdminOnly": True,
            "unboundedEncapIntact": True,
            "ciliumAttachedToTunnelDevices": False,
            "nodeDotOneReservedHost": True,
            "ciliumVxlanPresent": False,
        })
        meas["firewall"]["unbounded-tunnel-healthcheck"]["sessions"].extend([
            {"role": "same-site", "site": "flex-site-a", "source": "flex-gw-a-01", "peer": "flex-site-a-02", "port": 9997, "reachable": True, "returnReachable": True},
            {"role": "same-site", "site": "flex-site-a", "source": "flex-site-a-01", "peer": "flex-site-a-02", "port": 9997, "reachable": True, "returnReachable": True},
        ])

        # 1. Two Flex workers, all images pinned to 4.11.0, but Ready csi-nfs-node on only ONE worker.
        runner_partial, _, _ = _make_healthy_live_runner(
            extra_flex_nodes=[second_flex],
            csi_node_ready_nodes=["flex-site-a-01"],
        )
        with patch.object(flex, "read_json_file", return_value=copy.deepcopy(meas)):
            code_p, out_p = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_partial,
            )
        self.assertEqual(code_p, 1, out_p)
        self.assertEqual(out_p["status"], "drifted")
        node_finding = next(f for f in out_p["findings"] if f["reason"] == "csi-nfs-node-not-ready-on-flex-nodes")
        self.assertEqual(node_finding["details"]["missingFlexNodes"], ["flex-site-a-02"])
        self.assertFalse(out_p["csiCoverage"]["compliant"])

        # 2. Both workers covered, all images pinned, but csi-nfs-controller on system pool is NOT Ready.
        runner_ctrl, _, _ = _make_healthy_live_runner(
            extra_flex_nodes=[second_flex],
            csi_controller_ready=False,
        )
        with patch.object(flex, "read_json_file", return_value=copy.deepcopy(meas)):
            code_c, out_c = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_ctrl,
            )
        self.assertEqual(code_c, 1, out_c)
        self.assertEqual(out_c["status"], "drifted")
        self.assertTrue(
            any(f["reason"] == "csi-nfs-controller-not-ready-on-aks-system-pool" for f in out_c["findings"]),
            out_c["findings"],
        )

        # 3. Both workers covered with Ready csi-nfs-node AND Ready controller on system pool -> healthy.
        runner_ok, _, _ = _make_healthy_live_runner(extra_flex_nodes=[second_flex])
        with patch.object(flex, "read_json_file", return_value=copy.deepcopy(meas)):
            code_ok, out_ok = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_ok,
            )
        self.assertEqual(code_ok, 0, out_ok)
        self.assertEqual(out_ok["status"], "healthy")
        self.assertTrue(out_ok["csiCoverage"]["compliant"])

    def test_status_reports_unbounded_gateway_ha_bpf_displacement_and_node_pod_cidr_drift(self):
        # 1. Single-gateway HA degradation (only 1 Ready public-IP extgw1 node) -> drifted!
        runner_single_gw, _, _ = _make_healthy_live_runner(extgw_ready_count=1)
        with patch.object(flex, "read_json_file", return_value=_synthetic_live_measurements()):
            code_gw, out_gw = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_single_gw,
            )
        self.assertEqual(code_gw, 1, out_gw)
        self.assertEqual(out_gw["status"], "drifted")
        self.assertFalse(out_gw["unboundedGatewayHA"]["compliant"])
        self.assertTrue(
            any("requires-at-least-2-ready-public-ip-nodes" in f["reason"] for f in out_gw["findings"]),
            out_gw["findings"],
        )

        # 2. Flex node PodCIDR outside cluster podCIDRs (10.83.0.0/16) -> cidrDrift error!
        runner_cidr, _, _ = _make_healthy_live_runner(node_pod_cidr_override="10.99.1.0/24")
        with patch.object(flex, "read_json_file", return_value=_synthetic_live_measurements()):
            code_c, out_c = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_cidr,
            )
        self.assertEqual(code_c, 1, out_c)
        self.assertEqual(out_c["status"], "drifted")
        self.assertFalse(out_c["cidrDrift"]["podCidrAligned"])
        self.assertTrue(
            any(f["reason"] == "unbounded-node-pod-cidr-drift" for f in out_c["findings"]),
            out_c["findings"],
        )

        # 3. Healthy 2-gateway Unbounded-Net + Cilium cluster with aligned Node PodCIDRs -> healthy!
        runner_aligned, _, _ = _make_healthy_live_runner()
        with patch.object(flex, "read_json_file", return_value=_synthetic_live_measurements()):
            code_ok, out_ok = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_aligned,
            )
        self.assertEqual(code_ok, 0, out_ok)
        self.assertEqual(out_ok["status"], "healthy")
        self.assertTrue(out_ok["unboundedGatewayHA"]["compliant"])
        self.assertTrue(out_ok["bpfCoexistence"]["compliant"])
        self.assertTrue(out_ok["cidrDrift"]["podCidrAligned"])


class Round9ReviewHardeningTests(unittest.TestCase):
    """Regression coverage for PR #766 Round 9 review findings."""

    def test_status_fails_closed_when_cilium_or_csi_pod_readiness_evidence_is_missing_or_malformed(self):
        # 1. Omitting ciliumRunningPods from an offline snapshot must NOT produce healthy status.
        snap_missing = healthy_snapshot()
        snap_missing["versions"].pop("ciliumRunningPods")
        res_missing = flex.evaluate_status(valid_target(), snap_missing)
        self.assertEqual(res_missing["status"], "drifted")
        self.assertFalse(res_missing["ownership"]["compliant"])
        self.assertTrue(
            any(f["reason"] == "cilium-pod-readiness-evidence-missing-or-invalid" for f in res_missing["findings"]),
            res_missing["findings"],
        )

        # 2. Malformed ciliumRunningPods (non-dict or non-bool ready) must NOT produce healthy status.
        for label, bad_val in (
            ("list-instead-of-dict", ["cilium-flex-0"]),
            ("non-bool-ready", {
                "cilium-aks-0": {"node": "aks-system-0", "ready": "true", "version": "1.20.5"},
                "cilium-flex-0": {"node": "flex-site-a-01", "ready": True, "version": "1.20.5"},
            }),
            ("missing-node-field", {
                "cilium-aks-0": {"node": "", "ready": True, "version": "1.20.5"},
            }),
        ):
            with self.subTest(case=label):
                snap_bad = healthy_snapshot()
                snap_bad["versions"]["ciliumRunningPods"] = bad_val
                res_bad = flex.evaluate_status(valid_target(), snap_bad)
                self.assertEqual(res_bad["status"], "drifted")
                self.assertFalse(res_bad["ownership"]["compliant"])
                self.assertTrue(
                    any(f["reason"] == "cilium-pod-readiness-evidence-missing-or-invalid" for f in res_bad["findings"]),
                    res_bad["findings"],
                )

        # 3. Missing or malformed CSI running-pod readiness maps also fail closed.
        for field in ("csiDriverNfsControllerRunningPods", "csiDriverNfsNodeRunningPods"):
            with self.subTest(missing_csi_field=field):
                snap_csi = healthy_snapshot()
                snap_csi["versions"].pop(field)
                res_csi = flex.evaluate_status(valid_target(), snap_csi)
                self.assertEqual(res_csi["status"], "drifted")
                self.assertFalse(res_csi["csiCoverage"]["compliant"])
                self.assertTrue(
                    any(f["reason"] == "csi-pod-readiness-evidence-missing-or-invalid" for f in res_csi["findings"]),
                    res_csi["findings"],
                )

    def test_imported_governance_rejects_kata_mismatch_instead_of_discarding_failed_kata_case(self):
        # 1. Imported evidence containing a FAILED kata-pod-connectivity case (even without kataPoolPresent
        #    or testedTarget kata fields) must be REJECTED under --no-kata-pool rather than silently discarded.
        ev_failed_kata = passing_governance_evidence(kata_pool_present=True)
        for key in ("kataRuntimeClassName", "kataRuntimeClassUID", "kataRuntimeHandler"):
            ev_failed_kata["testedTarget"].pop(key, None)
        ev_failed_kata["mandatoryBaseline"]["kata-pod-connectivity"] = {
            "status": "failed",
            "witnessReachable": False,
            "reason": "kata-pod-unreachable",
        }
        with self.assertRaisesRegex(flex.FlexCiliumError, "governance-evidence-unexpected-kata-case"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                kata_pool_present=False,
                evidence=ev_failed_kata,
            )

        # 2. Imported evidence explicitly declaring kataPoolPresent=True rejected when --no-kata-pool is requested.
        ev_with_flag = passing_governance_evidence(kata_pool_present=True)
        ev_with_flag["kataPoolPresent"] = True
        with self.assertRaisesRegex(flex.FlexCiliumError, "governance-evidence-kata-pool-mismatch"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                kata_pool_present=False,
                evidence=ev_with_flag,
            )

        # 3. registration-draft also rejects a tampered report claiming kataPoolPresent=False while carrying kata-pod-connectivity.
        ev_kataless = passing_governance_evidence(kata_pool_present=False)
        report_kataless = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            evidence=ev_kataless,
        )
        # Genuinely Kata-less cluster with no Kata case still passes verify-governance and registration-draft!
        self.assertEqual(report_kataless["status"], "passed")
        self.assertFalse(report_kataless["kataPoolPresent"])
        self.assertNotIn("kata-pod-connectivity", report_kataless["mandatoryBaseline"])
        draft = flex.generate_registration_draft(report_kataless, sample_topology_input(), sample_pins())
        self.assertEqual(draft["version"], "v2")

        tampered_report = copy.deepcopy(report_kataless)
        tampered_report["mandatoryBaseline"]["kata-pod-connectivity"] = {
            "status": "failed",
            "witnessReachable": False,
            "reason": "kata-pod-unreachable",
        }
        with self.assertRaisesRegex(flex.FlexCiliumError, "report-unexpected-kata-baseline-case"):
            flex.generate_registration_draft(tampered_report, sample_topology_input(), sample_pins())


class Round10ReviewHardeningTests(unittest.TestCase):
    def _live_supplements(self):
        recovery_ev = {
            "clusterUID": EXAMPLE_CLUSTER_UID,
            "runtimeClassName": "flex-site-a",
            "runtimeClassUID": "live-rc-flex-a-uid",
            "interruptionObserved": True,
            "recovered": True,
            "encryptedVerified": True,
            "gatewayFailoverVerified": True,
            "zeroPolicyLeaks": True,
            "ciliumRestartVerified": True,
            "unboundedNodeRestartVerified": True,
            "unboundedEncapPreserved": True,
        }
        isolation_ev = {
            "clusterUID": EXAMPLE_CLUSTER_UID,
            "runtimeClassName": "flex-site-a",
            "runtimeClassUID": "live-rc-flex-a-uid",
            "storageClassName": "flex-nfs-site-a",
            "storageClassUID": "live-sc-nfs-a-uid",
            "crossPoolDenied": True,
            "otherPoolWitnessReachable": True,
        }
        return recovery_ev, isolation_ev

    def test_telemetry_create_denial_blocks_even_with_verified_strict_mtls(self):
        runner, _, deleted = _make_healthy_live_runner(include_kata_pool=True)
        run = runner._run

        def deny_telemetry(cmd, **kwargs):
            if "create" in cmd and json.loads(kwargs["input"])["kind"] == "Telemetry":
                return subprocess.CompletedProcess(cmd, 7, "untrusted stdout", "untrusted stderr")
            return run(cmd, **kwargs)

        runner._run = deny_telemetry
        recovery, isolation = self._live_supplements()
        report = flex.evaluate_verify_governance(
            valid_target(), runtime_class="flex-site-a", runtime_handler="runc",
            storage_class="flex-nfs-site-a", probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True, management_target="192.0.2.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery, isolation_evidence=isolation, runner=runner, poll_interval=0,
        )
        self.assertEqual(report["summary"]["mandatoryPassed"], report["summary"]["mandatoryTotal"])
        self.assertEqual(report["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]["status"], "passed")
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(len(deleted), 1)
        self.assertEqual(report["cleanup"]["remainingResources"], [
            "stage2-probe:telemetry-create:command-failed:kubectl-create:exit-7",
        ])
        self.assertNotIn("untrusted", json.dumps(report))

    def test_live_no_kata_pool_checks_live_pool_inventory_and_blocks_when_kata_present_or_unavailable(self):
        recovery_ev, isolation_ev = self._live_supplements()

        # 1. After a Kata pool is added (ARM KataVmIsolation + Kata node), reusing --no-kata-pool
        #    must NOT skip kata-pod-connectivity or report kataPoolPresent=False.
        runner_with_kata, _, _ = _make_healthy_live_runner(include_kata_pool=True)
        res_kata_added = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_with_kata,
            poll_interval=0.0,
        )
        self.assertEqual(res_kata_added["status"], "blocked", res_kata_added)
        self.assertTrue(res_kata_added["kataPoolPresent"])
        self.assertEqual(res_kata_added["summary"]["mandatoryTotal"], 10)
        self.assertEqual(res_kata_added["summary"]["mandatoryPassed"], 9)
        kata_case = res_kata_added["mandatoryBaseline"]["kata-pod-connectivity"]
        self.assertEqual(kata_case["status"], "not-run")
        self.assertEqual(kata_case["reason"], "kata-pool-present-cannot-omit-with-no-kata-pool")
        self.assertEqual(kata_case["detectedKataPools"], ["kata-0"])
        self.assertEqual(kata_case["detectedKataNodes"], ["aks-kata-0"])
        pins = {
            "runtimeClasses": {"flex-site-a": {"UID": "live-rc-flex-a-uid", "Handler": "runc"}},
            "storageClasses": {"flex-nfs-site-a": {"UID": "live-sc-nfs-a-uid", "Provisioner": "nfs.csi.k8s.io"}},
        }
        with self.assertRaisesRegex(flex.FlexCiliumError, "mandatory-baseline-not-passed"):
            flex.generate_registration_draft(res_kata_added, sample_topology_input(), pins)

        # 2. Even an ARM Kata pool scaled to 0 nodes (or a Kata-labeled node alone) blocks --no-kata-pool.
        for label, kwargs in (
            ("arm-kata-pool-zero-nodes", {"include_kata_arm_pool": True, "include_kata_node": False}),
            ("kata-labeled-node-only", {"include_kata_arm_pool": False, "include_kata_node": True}),
        ):
            with self.subTest(case=label):
                runner_det, _, _ = _make_healthy_live_runner(**kwargs)
                res_det = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_det,
                    poll_interval=0.0,
                )
                self.assertEqual(res_det["status"], "blocked", res_det)
                self.assertTrue(res_det["kataPoolPresent"])
                self.assertEqual(
                    res_det["mandatoryBaseline"]["kata-pod-connectivity"]["reason"],
                    "kata-pool-present-cannot-omit-with-no-kata-pool",
                )

        # 3. When ARM pool inventory is unavailable (missing, empty, or malformed), --no-kata-pool
        #    must report kata-pod-connectivity as unverified rather than passing the reduced baseline.
        for label, kwargs in (
            ("missing-agent-pool-profiles", {"omit_agent_pool_profiles": True}),
            ("empty-agent-pool-profiles", {"agent_pool_profiles_override": []}),
            ("malformed-agent-pool-profiles", {"agent_pool_profiles_override": [{"notName": "x"}]}),
        ):
            with self.subTest(case=label):
                runner_unavail, _, _ = _make_healthy_live_runner(**kwargs)
                res_unavail = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_unavail,
                    poll_interval=0.0,
                )
                self.assertEqual(res_unavail["status"], "blocked", res_unavail)
                self.assertTrue(res_unavail["kataPoolPresent"])
                self.assertEqual(res_unavail["summary"]["mandatoryTotal"], 10)
                self.assertEqual(res_unavail["summary"]["mandatoryPassed"], 9)
                self.assertEqual(res_unavail["mandatoryBaseline"]["kata-pod-connectivity"]["status"], "not-run")
                self.assertTrue(
                    res_unavail["mandatoryBaseline"]["kata-pod-connectivity"]["reason"].startswith(
                        "kata-pool-inventory-unavailable:"
                    ),
                    res_unavail["mandatoryBaseline"]["kata-pod-connectivity"],
                )

        # 4. A genuinely Kata-less live cluster (valid pool inventory, zero Kata pools/nodes) passes reduced baseline.
        runner_clean, _, _ = _make_healthy_live_runner(include_kata_pool=False)
        res_clean = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_clean,
            poll_interval=0.0,
        )
        self.assertEqual(res_clean["status"], "passed", res_clean)
        self.assertFalse(res_clean["kataPoolPresent"])
        self.assertNotIn("kata-pod-connectivity", res_clean["mandatoryBaseline"])
        self.assertEqual(res_clean["summary"]["mandatoryTotal"], 9)
        self.assertEqual(res_clean["summary"]["mandatoryPassed"], 9)

    def test_live_comparison_kata_runtimeclass_handler_drift_and_pool_placement_enforced(self):
        recovery_ev, isolation_ev = self._live_supplements()

        # 1. Comparison RuntimeClass recreated with non-Kata handler ('runc') must FAIL kata-pod-connectivity
        #    and never start a bogus non-Kata kata-witness pod.
        runner_runc, _, _ = _make_healthy_live_runner(
            include_kata_pool=True,
            kata_rc_handler="runc",
            kata_rc_node_selector={},
            kata_rc_tolerations=[],
        )
        res_runc = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_runc,
            poll_interval=0.0,
        )
        self.assertEqual(res_runc["status"], "failed", res_runc)
        self.assertEqual(res_runc["mandatoryBaseline"]["kata-pod-connectivity"]["status"], "failed")
        self.assertEqual(
            res_runc["mandatoryBaseline"]["kata-pod-connectivity"]["reason"],
            "kata-comparison-runtimeclass-non-kata-handler:runc",
        )
        self.assertFalse(
            any(pod_name == "kata-witness" for _, pod_name in runner_runc._test_created_pods),
            runner_runc._test_created_pods,
        )

        # 2. Comparison RuntimeClass with 'kata' handler whose scheduling lets kata-witness land on a
        #    non-Kata AKS user node (passing all 3 network checks) must FAIL pool placement verification.
        non_kata_user_node = {
            "metadata": {
                "name": "aks-user-0",
                "labels": {
                    "kubernetes.io/os": "linux",
                    "kubernetes.azure.com/agentpool": "pool-0",
                },
            },
            "spec": {
                "providerID": "azure:///subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Compute/virtualMachineScaleSets/aks-user/virtualMachines/0",
                "podCIDR": "10.83.4.0/24",
                "taints": [],
            },
            "status": {
                "nodeInfo": {"kernelVersion": "6.8.0-1020-azure"},
                "addresses": [{"type": "InternalIP", "address": "10.81.1.9"}],
            },
        }
        runner_wrong_pool, _, _ = _make_healthy_live_runner(
            include_kata_pool=True,
            extra_aks_nodes=[non_kata_user_node],
            kata_rc_handler="kata",
            kata_rc_node_selector={},
            kata_rc_tolerations=[],
        )
        res_wrong_pool = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_wrong_pool,
            poll_interval=0.0,
        )
        self.assertEqual(res_wrong_pool["status"], "failed", res_wrong_pool)
        kata_wp = res_wrong_pool["mandatoryBaseline"]["kata-pod-connectivity"]
        self.assertEqual(kata_wp["status"], "failed")
        self.assertEqual(kata_wp["reason"], "kata-witness-not-scheduled-on-kata-pool-node")
        self.assertEqual(kata_wp["placement"]["kataNode"], "aks-user-0")
        self.assertFalse(kata_wp["placement"]["kataPoolVerified"])
        # Confirm all 3 network sub-checks actually passed, proving pool placement caught it.
        self.assertEqual(
            kata_wp["subResults"],
            {"flexToKata": "passed", "kataDns": "passed", "kataService": "passed"},
        )

        # 3. Comparison RuntimeClass recreated mid-probe (non-Kata handler or new UID) must FAIL.
        for label, extra_kwargs, expected_reason in (
            (
                "recreated-non-kata-mid-probe",
                {"kata_rc_after_handler": "runc", "kata_rc_after_uid": "live-rc-kata-recreated-uid"},
                "kata-comparison-runtimeclass-non-kata-handler:runc",
            ),
            (
                "recreated-new-uid-mid-probe",
                {"kata_rc_after_uid": "live-rc-kata-recreated-uid"},
                "kata-comparison-runtimeclass-drifted-during-probe",
            ),
            (
                "missing-comparison-rc",
                {"kata_rc_missing": True},
                "kata-comparison-runtimeclass-missing",
            ),
        ):
            with self.subTest(case=label):
                runner_drift, _, _ = _make_healthy_live_runner(include_kata_pool=True, **extra_kwargs)
                res_drift = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=True,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_drift,
                    poll_interval=0.0,
                )
                self.assertEqual(res_drift["status"], "failed", res_drift)
                self.assertEqual(
                    res_drift["mandatoryBaseline"]["kata-pod-connectivity"]["reason"],
                    expected_reason,
                )

    def test_comparison_kata_class_identity_carried_through_import_and_blocks_cross_class_qualification(self):
        recovery_ev, isolation_ev = self._live_supplements()
        runner_v2, _, _ = _make_healthy_live_runner(
            include_kata_pool=True,
            kata_rc_name="kata-vm-isolation-v2",
            kata_rc_uid="live-rc-kata-v2-uid",
            kata_rc_handler="kata-v2",
        )
        live_report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True,
            kata_runtime_class="kata-vm-isolation-v2",
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_v2,
            poll_interval=0.0,
        )
        self.assertEqual(live_report["status"], "passed", live_report)
        self.assertEqual(live_report["testedTarget"]["kataRuntimeClassName"], "kata-vm-isolation-v2")
        self.assertEqual(live_report["testedTarget"]["kataRuntimeClassUID"], "live-rc-kata-v2-uid")
        self.assertEqual(live_report["testedTarget"]["kataRuntimeHandler"], "kata-v2")
        self.assertEqual(
            live_report["mandatoryBaseline"]["kata-pod-connectivity"]["comparisonRuntimeClass"],
            {"name": "kata-vm-isolation-v2", "uid": "live-rc-kata-v2-uid", "handler": "kata-v2"},
        )
        self.assertTrue(live_report["mandatoryBaseline"]["kata-pod-connectivity"]["placement"]["kataPoolVerified"])

        # 1. Re-importing with matching --kata-runtime-class preserves comparison class identity.
        imported_ev = copy.deepcopy(live_report)
        imported_ev["delegatedReceipts"] = {
            "preflight": {"status": "completed", "qualifiesExecution": False},
            "network-smoke-tcp": {
                "status": "completed",
                "qualifiesExecution": False,
                "clusterUID": EXAMPLE_CLUSTER_UID,
                "networkProtocol": "TCP",
                "runtimeClass": "flex-site-a",
                "runtimeClassUID": "live-rc-flex-a-uid",
                "testNamespace": "cetirun-sandbox-probe-tcp9001",
                "cleanupComplete": True,
                "networkChecks": {k: True for k in flex.REQUIRED_SMOKE_NETWORK_CHECKS},
            },
            "network-smoke-udp": {
                "status": "completed",
                "qualifiesExecution": False,
                "clusterUID": EXAMPLE_CLUSTER_UID,
                "networkProtocol": "UDP",
                "runtimeClass": "flex-site-a",
                "runtimeClassUID": "live-rc-flex-a-uid",
                "testNamespace": "cetirun-sandbox-probe-udp9002",
                "cleanupComplete": True,
                "networkChecks": {k: True for k in flex.REQUIRED_SMOKE_NETWORK_CHECKS},
            },
        }
        reimported = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True,
            kata_runtime_class="kata-vm-isolation-v2",
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            evidence=imported_ev,
        )
        self.assertEqual(reimported["status"], "passed", reimported)
        self.assertEqual(reimported["testedTarget"]["kataRuntimeClassName"], "kata-vm-isolation-v2")
        self.assertEqual(reimported["testedTarget"]["kataRuntimeClassUID"], "live-rc-kata-v2-uid")
        self.assertEqual(reimported["testedTarget"]["kataRuntimeHandler"], "kata-v2")
        self.assertEqual(
            reimported["mandatoryBaseline"]["kata-pod-connectivity"]["comparisonRuntimeClass"],
            {"name": "kata-vm-isolation-v2", "uid": "live-rc-kata-v2-uid", "handler": "kata-v2"},
        )

        # 2. Importing a result for kata-vm-isolation-v2 to qualify kata-vm-isolation must be rejected.
        with self.assertRaisesRegex(flex.FlexCiliumError, "governance-evidence-kata-runtimeclass-mismatch"):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                kata_pool_present=True,
                kata_runtime_class="kata-vm-isolation",
                evidence=imported_ev,
            )

        # 3. Imported evidence claiming passed with non-Kata handler or unverified Kata pool cannot pass.
        ev_bad_handler = copy.deepcopy(imported_ev)
        ev_bad_handler["testedTarget"]["kataRuntimeHandler"] = "runc"
        ev_bad_handler["mandatoryBaseline"]["kata-pod-connectivity"]["comparisonRuntimeClass"]["handler"] = "runc"
        res_bad_handler = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True,
            kata_runtime_class="kata-vm-isolation-v2",
            evidence=ev_bad_handler,
        )
        self.assertEqual(res_bad_handler["status"], "failed")
        self.assertEqual(
            res_bad_handler["mandatoryBaseline"]["kata-pod-connectivity"]["reason"],
            "kata-comparison-runtimeclass-non-kata-handler",
        )

        ev_bad_place = copy.deepcopy(imported_ev)
        ev_bad_place["mandatoryBaseline"]["kata-pod-connectivity"]["placement"]["kataPoolVerified"] = False
        res_bad_place = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True,
            kata_runtime_class="kata-vm-isolation-v2",
            evidence=ev_bad_place,
        )
        self.assertEqual(res_bad_place["status"], "blocked")
        self.assertEqual(
            res_bad_place["mandatoryBaseline"]["kata-pod-connectivity"]["reason"],
            "kata-pool-placement-unverified",
        )

        # 4. registration-draft binds carried Kata class identity against Kata registration and pins.
        def _topo_with_kata(kata_rc_name):
            topo = sample_topology_input()
            topo["registrations"] = {
                "kata": {
                    "Capabilities": {
                        "profile": "native-single-start",
                        "runtimeClassName": kata_rc_name,
                        "revision": "rev-kata-1",
                        "hostResourceLimits": True,
                        "perContainerResourceLimits": False,
                        "requirePerContainerResourceLimits": False,
                        "readOnlyRootFilesystem": True,
                        "homeAccessModes": ["ReadWriteOnce"],
                        "ipFamilies": ["IPv4"],
                        "protocols": ["TCP", "UDP"],
                        "guestExternalNetwork": True,
                        "denyPrecedence": True,
                        "nodeTraffic": True,
                        "dnsIPRestrictions": True,
                        "blockedPorts": True,
                        "blockedFQDNs": False,
                        "authenticatedIngress": True,
                        "disabledIngress": True,
                        "mutualTLS": False,
                        "kubernetesAccess": False,
                        "entraID": False,
                        "skillsStorage": False,
                        "enforcementObservation": False,
                        "restrictiveFailure": False,
                    },
                    "Available": False,
                },
            }
            topo["platforms"] = {
                "kata": {
                    "adapter": {"name": "cilium", "revision": "rev-kata-1", "qualified": False, "available": True},
                    "topology": copy.deepcopy(topo["pools"]["flex-site-a"]["topology"]),
                },
            }
            return topo

        # Different Kata RuntimeClass in topology -> rejected!
        pins_other_class = {
            "runtimeClasses": {
                "flex-site-a": {"UID": "live-rc-flex-a-uid", "Handler": "runc"},
                "kata-vm-isolation": {"UID": "live-rc-kata-v1-uid", "Handler": "kata"},
            },
            "storageClasses": {"flex-nfs-site-a": {"UID": "live-sc-nfs-a-uid", "Provisioner": "nfs.csi.k8s.io"}},
        }
        with self.assertRaisesRegex(flex.FlexCiliumError, "untested-kata-runtimeclass-identity:kata-vm-isolation"):
            flex.generate_registration_draft(reimported, _topo_with_kata("kata-vm-isolation"), pins_other_class)

        # Same Kata RuntimeClass recreated with a new UID -> rejected!
        pins_recreated_uid = {
            "runtimeClasses": {
                "flex-site-a": {"UID": "live-rc-flex-a-uid", "Handler": "runc"},
                "kata-vm-isolation-v2": {"UID": "live-rc-kata-v2-recreated-uid", "Handler": "kata-v2"},
            },
            "storageClasses": {"flex-nfs-site-a": {"UID": "live-sc-nfs-a-uid", "Provisioner": "nfs.csi.k8s.io"}},
        }
        with self.assertRaisesRegex(flex.FlexCiliumError, "untested-kata-runtimeclass-identity:kata-vm-isolation-v2"):
            flex.generate_registration_draft(reimported, _topo_with_kata("kata-vm-isolation-v2"), pins_recreated_uid)

        # Same Kata RuntimeClass recreated with non-Kata handler ('runc') -> rejected even on Flex-only topology!
        pins_recreated_runc = {
            "runtimeClasses": {
                "flex-site-a": {"UID": "live-rc-flex-a-uid", "Handler": "runc"},
                "kata-vm-isolation-v2": {"UID": "live-rc-kata-v2-uid", "Handler": "runc"},
            },
            "storageClasses": {"flex-nfs-site-a": {"UID": "live-sc-nfs-a-uid", "Provisioner": "nfs.csi.k8s.io"}},
        }
        with self.assertRaisesRegex(flex.FlexCiliumError, "non-kata-runtimeclass-pin-handler:kata-vm-isolation-v2"):
            flex.generate_registration_draft(reimported, sample_topology_input(), pins_recreated_runc)

        # Matching Kata RuntimeClass, UID, and Kata handler -> succeeds!
        pins_matching = {
            "runtimeClasses": {
                "flex-site-a": {"UID": "live-rc-flex-a-uid", "Handler": "runc"},
                "kata-vm-isolation-v2": {"UID": "live-rc-kata-v2-uid", "Handler": "kata-v2"},
            },
            "storageClasses": {"flex-nfs-site-a": {"UID": "live-sc-nfs-a-uid", "Provisioner": "nfs.csi.k8s.io"}},
        }
        draft_ok = flex.generate_registration_draft(reimported, _topo_with_kata("kata-vm-isolation-v2"), pins_matching)
        self.assertEqual(draft_ok["runtimeClasses"]["kata-vm-isolation-v2"]["Handler"], "kata-v2")

        # Kata-less report cannot qualify a topology with a Kata registration.
        ev_kataless = passing_governance_evidence(
            kata_pool_present=False,
            runtime_class_uid="live-rc-flex-a-uid",
            storage_class_uid="live-sc-nfs-a-uid",
        )
        rep_kataless = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            evidence=ev_kataless,
        )
        with self.assertRaisesRegex(
            flex.FlexCiliumError,
            "kata-registration-requires-kata-governance-verification:kata-vm-isolation-v2",
        ):
            flex.generate_registration_draft(rep_kataless, _topo_with_kata("kata-vm-isolation-v2"), pins_matching)

        # 5. Live CLI registration-draft (without --pins-file) fetches comparison Kata RC live and
        #    rejects when the live comparison class was recreated with a non-Kata handler.
        with tempfile.TemporaryDirectory() as tmpdir:
            report_path = Path(tmpdir) / "report.json"
            topo_path = Path(tmpdir) / "topo.json"
            report_path.write_text(json.dumps(reimported), encoding="utf-8")
            topo_path.write_text(json.dumps(sample_topology_input()), encoding="utf-8")
            runner_live_runc, _, _ = _make_healthy_live_runner(
                include_kata_pool=True,
                kata_rc_name="kata-vm-isolation-v2",
                kata_rc_uid="live-rc-kata-v2-recreated-uid",
                kata_rc_handler="runc",
            )
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                rc = flex.main(
                    [
                        "registration-draft",
                        *target_argv(),
                        "--report",
                        str(report_path),
                        "--topology-file",
                        str(topo_path),
                    ],
                    runner=runner_live_runc,
                )
            self.assertEqual(rc, 1)
            err_doc = json.loads(stdout_buf.getvalue())
            self.assertEqual(err_doc["error"], "non-kata-runtimeclass-pin-handler:kata-vm-isolation-v2")

    def test_multi_report_draft_rejects_conflicting_kata_pool_present_and_identifies_stale_pools(self):
        def _make_report(rc, rc_uid, sc, sc_uid, *, kata_present, kata_rc_uid="live-rc-kata-1001"):
            ev = passing_governance_evidence(
                kata_pool_present=kata_present,
                kata_runtime_class="kata-vm-isolation",
                kata_runtime_class_uid=kata_rc_uid,
                kata_runtime_handler="kata",
                runtime_class=rc,
                runtime_class_uid=rc_uid,
                storage_class=sc,
                storage_class_uid=sc_uid,
            )
            return flex.evaluate_verify_governance(
                valid_target(),
                runtime_class=rc,
                runtime_handler="runc",
                storage_class=sc,
                probe_image=EXAMPLE_PROBE_IMAGE,
                kata_pool_present=kata_present,
                evidence=ev,
            )

        base_pool_spec = sample_topology_input()["pools"]["flex-site-a"]
        topo_two = {
            "clusterUID": EXAMPLE_CLUSTER_UID,
            "registrations": {},
            "platforms": {},
            "pools": {
                "pool-east": {
                    **copy.deepcopy(base_pool_spec),
                    "runtimeClassName": "flex-site-a",
                    "allowedHomeStorageClasses": ["flex-nfs-site-a"],
                },
                "pool-west": {
                    **copy.deepcopy(base_pool_spec),
                    "runtimeClassName": "flex-site-b",
                    "allowedHomeStorageClasses": ["flex-nfs-site-b"],
                },
            },
        }
        pins_two = {
            "runtimeClasses": {
                "flex-site-a": {"UID": "live-rc-a-uid", "Handler": "runc"},
                "flex-site-b": {"UID": "live-rc-b-uid", "Handler": "runc"},
            },
            "storageClasses": {
                "flex-nfs-site-a": {"UID": "live-sc-a-uid", "Provisioner": "nfs.csi.k8s.io"},
                "flex-nfs-site-b": {"UID": "live-sc-b-uid", "Provisioner": "nfs.csi.k8s.io"},
            },
        }

        rep_a_before_kata = _make_report(
            "flex-site-a", "live-rc-a-uid", "flex-nfs-site-a", "live-sc-a-uid", kata_present=False
        )
        rep_b_after_kata = _make_report(
            "flex-site-b", "live-rc-b-uid", "flex-nfs-site-b", "live-sc-b-uid", kata_present=True
        )

        # 1. Pool A verified before Kata was added + Pool B verified afterward -> rejected regardless of order,
        #    identifying pool-east as needing fresh evidence.
        for pair in ([rep_a_before_kata, rep_b_after_kata], [rep_b_after_kata, rep_a_before_kata]):
            with self.assertRaisesRegex(
                flex.FlexCiliumError,
                r"^governance-reports-kata-pool-conflict:fresh-evidence-required:pool-east$",
            ):
                flex.generate_registration_draft(pair, topo_two, pins_two)

        # 2. Multiple stale pools without Kata are all identified in deterministic sorted order.
        topo_three = copy.deepcopy(topo_two)
        topo_three["pools"]["pool-north"] = {
            **copy.deepcopy(base_pool_spec),
            "runtimeClassName": "flex-site-c",
            "allowedHomeStorageClasses": ["flex-nfs-site-c"],
        }
        pins_three = copy.deepcopy(pins_two)
        pins_three["runtimeClasses"]["flex-site-c"] = {"UID": "live-rc-c-uid", "Handler": "runc"}
        pins_three["storageClasses"]["flex-nfs-site-c"] = {"UID": "live-sc-c-uid", "Provisioner": "nfs.csi.k8s.io"}
        rep_c_before_kata = _make_report(
            "flex-site-c", "live-rc-c-uid", "flex-nfs-site-c", "live-sc-c-uid", kata_present=False
        )
        with self.assertRaisesRegex(
            flex.FlexCiliumError,
            r"^governance-reports-kata-pool-conflict:fresh-evidence-required:pool-east,pool-north$",
        ):
            flex.generate_registration_draft(
                [rep_c_before_kata, rep_b_after_kata, rep_a_before_kata], topo_three, pins_three
            )

        # 3. Single pool with two StorageClasses verified across a Kata-pool addition is also rejected.
        topo_dual_sc = copy.deepcopy(sample_topology_input())
        topo_dual_sc["pools"]["flex-site-a"]["allowedHomeStorageClasses"] = ["flex-nfs-site-a", "flex-nfs-site-a2"]
        pins_dual_sc = {
            "runtimeClasses": {"flex-site-a": {"UID": "live-rc-a-uid", "Handler": "runc"}},
            "storageClasses": {
                "flex-nfs-site-a": {"UID": "live-sc-a-uid", "Provisioner": "nfs.csi.k8s.io"},
                "flex-nfs-site-a2": {"UID": "live-sc-a2-uid", "Provisioner": "nfs.csi.k8s.io"},
            },
        }
        rep_a2_after_kata = _make_report(
            "flex-site-a", "live-rc-a-uid", "flex-nfs-site-a2", "live-sc-a2-uid", kata_present=True
        )
        with self.assertRaisesRegex(
            flex.FlexCiliumError,
            r"^governance-reports-kata-pool-conflict:fresh-evidence-required:flex-site-a$",
        ):
            flex.generate_registration_draft([rep_a_before_kata, rep_a2_after_kata], topo_dual_sc, pins_dual_sc)

        # 4. Two kataPoolPresent=True reports disagreeing on comparison Kata RuntimeClass UID are rejected.
        rep_a_stale_kata_uid = _make_report(
            "flex-site-a",
            "live-rc-a-uid",
            "flex-nfs-site-a",
            "live-sc-a-uid",
            kata_present=True,
            kata_rc_uid="live-rc-kata-old-uid",
        )
        with self.assertRaisesRegex(
            flex.FlexCiliumError,
            r"^governance-reports-kata-runtimeclass-conflict:kata-vm-isolation$",
        ):
            flex.generate_registration_draft([rep_a_stale_kata_uid, rep_b_after_kata], topo_two, pins_two)

        # 5. Once pool-east is reverified with Kata (or both are consistently Kata-less), draft succeeds.
        rep_a_after_kata = _make_report(
            "flex-site-a", "live-rc-a-uid", "flex-nfs-site-a", "live-sc-a-uid", kata_present=True
        )
        draft_both_kata = flex.generate_registration_draft([rep_a_after_kata, rep_b_after_kata], topo_two, pins_two)
        self.assertEqual(sorted(draft_both_kata["pools"]), ["pool-east", "pool-west"])

        rep_b_before_kata = _make_report(
            "flex-site-b", "live-rc-b-uid", "flex-nfs-site-b", "live-sc-b-uid", kata_present=False
        )
        draft_both_kataless = flex.generate_registration_draft(
            [rep_a_before_kata, rep_b_before_kata], topo_two, pins_two
        )
        self.assertEqual(sorted(draft_both_kataless["pools"]), ["pool-east", "pool-west"])

    def test_live_registration_draft_checks_current_kata_applicability_before_accepting_omitted_comparison(self):
        def _make_kataless_report(rc, rc_uid, sc, sc_uid):
            ev = passing_governance_evidence(
                kata_pool_present=False,
                runtime_class=rc,
                runtime_class_uid=rc_uid,
                storage_class=sc,
                storage_class_uid=sc_uid,
            )
            return flex.evaluate_verify_governance(
                valid_target(),
                runtime_class=rc,
                runtime_handler="runc",
                storage_class=sc,
                probe_image=EXAMPLE_PROBE_IMAGE,
                kata_pool_present=False,
                evidence=ev,
            )

        base_pool_spec = sample_topology_input()["pools"]["flex-site-a"]
        topo_two = {
            "clusterUID": EXAMPLE_CLUSTER_UID,
            "registrations": {},
            "platforms": {},
            "pools": {
                "pool-east": {
                    **copy.deepcopy(base_pool_spec),
                    "runtimeClassName": "flex-site-a",
                    "allowedHomeStorageClasses": ["flex-nfs-site-a"],
                },
                "pool-west": {
                    **copy.deepcopy(base_pool_spec),
                    "runtimeClassName": "flex-site-b",
                    "allowedHomeStorageClasses": ["flex-nfs-site-b"],
                },
            },
        }
        rep_a = _make_kataless_report("flex-site-a", "live-rc-a-uid", "flex-nfs-site-a", "live-sc-a-uid")
        rep_b = _make_kataless_report("flex-site-b", "live-rc-b-uid", "flex-nfs-site-b", "live-sc-b-uid")
        rc_uids = {"flex-site-a": "live-rc-a-uid", "flex-site-b": "live-rc-b-uid"}
        sc_uids = {"flex-nfs-site-a": "live-sc-a-uid", "flex-nfs-site-b": "live-sc-b-uid"}

        with tempfile.TemporaryDirectory() as tmpdir:
            rep_a_path = Path(tmpdir) / "report-east.json"
            rep_b_path = Path(tmpdir) / "report-west.json"
            topo_path = Path(tmpdir) / "topo.json"
            rep_a_path.write_text(json.dumps(rep_a), encoding="utf-8")
            rep_b_path.write_text(json.dumps(rep_b), encoding="utf-8")
            topo_path.write_text(json.dumps(topo_two), encoding="utf-8")

            argv = [
                "registration-draft",
                *target_argv(),
                "--report",
                str(rep_a_path),
                "--report",
                str(rep_b_path),
                "--topology-file",
                str(topo_path),
            ]

            # 1. Kata pool added after all Flex sites were verified (full Kata pool, 0-node ARM Kata pool,
            #    or Kata-labeled AKS node) -> live draft rejects omitted comparisons and names all affected sites.
            for label, runner_kwargs in (
                ("full-kata-pool-added", {"include_kata_pool": True}),
                ("arm-kata-pool-zero-nodes", {"include_kata_arm_pool": True, "include_kata_node": False}),
                ("kata-labeled-node-only", {"include_kata_arm_pool": False, "include_kata_node": True}),
            ):
                with self.subTest(case=label):
                    runner_kata, _, _ = _make_healthy_live_runner(
                        rc_uids_by_name=rc_uids,
                        sc_uids_by_name=sc_uids,
                        **runner_kwargs,
                    )
                    code, doc = invoke_cli(argv, runner=runner_kata)
                    self.assertEqual(code, 1, doc)
                    self.assertEqual(
                        doc["error"],
                        "live-cluster-kata-pool-present:fresh-evidence-required:pool-east,pool-west",
                    )

            # 2. Live Kata pool or node inventory unavailable -> fails closed and requests fresh evidence.
            for label, runner_kwargs, expected_reason in (
                (
                    "missing-agent-pool-profiles",
                    {"include_kata_pool": False, "omit_agent_pool_profiles": True},
                    "aks-agent-pool-inventory-unavailable",
                ),
                (
                    "empty-agent-pool-profiles",
                    {"include_kata_pool": False, "agent_pool_profiles_override": []},
                    "aks-agent-pool-inventory-unavailable",
                ),
                (
                    "nodes-lookup-fails",
                    {"include_kata_pool": False, "nodes_lookup_fails": True},
                    "node-inventory-unavailable",
                ),
            ):
                with self.subTest(case=label):
                    runner_unavail, _, _ = _make_healthy_live_runner(
                        rc_uids_by_name=rc_uids,
                        sc_uids_by_name=sc_uids,
                        **runner_kwargs,
                    )
                    code, doc = invoke_cli(argv, runner=runner_unavail)
                    self.assertEqual(code, 1, doc)
                    self.assertEqual(
                        doc["error"],
                        f"live-cluster-kata-pool-inventory-unavailable:{expected_reason}:fresh-evidence-required:pool-east,pool-west",
                    )

            # 3. Genuinely Kata-less live cluster -> omitted comparison accepted and valid v2 draft generated.
            runner_kataless, _, _ = _make_healthy_live_runner(
                include_kata_pool=False,
                rc_uids_by_name=rc_uids,
                sc_uids_by_name=sc_uids,
            )
            code, draft = invoke_cli(argv, runner=runner_kataless)
            self.assertEqual(code, 0, draft)
            self.assertEqual(draft["version"], "v2")
            self.assertEqual(sorted(draft["pools"]), ["pool-east", "pool-west"])
            self.assertFalse(draft["pools"]["pool-east"]["registration"]["Available"])
            self.assertFalse(draft["pools"]["pool-west"]["registration"]["Available"])

        # 4. Offline pins file indicating Kata applicability also rejects omitted comparisons naming affected sites.
        pins_with_kata_flag = {
            "kataPoolPresent": True,
            "runtimeClasses": {
                "flex-site-a": {"UID": "live-rc-a-uid", "Handler": "runc"},
                "flex-site-b": {"UID": "live-rc-b-uid", "Handler": "runc"},
            },
            "storageClasses": {
                "flex-nfs-site-a": {"UID": "live-sc-a-uid", "Provisioner": "nfs.csi.k8s.io"},
                "flex-nfs-site-b": {"UID": "live-sc-b-uid", "Provisioner": "nfs.csi.k8s.io"},
            },
        }
        with self.assertRaisesRegex(
            flex.FlexCiliumError,
            r"^pins-indicate-kata-pool-present:fresh-evidence-required:pool-east,pool-west$",
        ):
            flex.generate_registration_draft([rep_a, rep_b], topo_two, pins_with_kata_flag)

        pins_with_kata_rc = {
            "runtimeClasses": {
                "flex-site-a": {"UID": "live-rc-a-uid", "Handler": "runc"},
                "flex-site-b": {"UID": "live-rc-b-uid", "Handler": "runc"},
                "kata-vm-isolation": {"UID": "live-rc-kata-uid", "Handler": "kata"},
            },
            "storageClasses": {
                "flex-nfs-site-a": {"UID": "live-sc-a-uid", "Provisioner": "nfs.csi.k8s.io"},
                "flex-nfs-site-b": {"UID": "live-sc-b-uid", "Provisioner": "nfs.csi.k8s.io"},
            },
        }
        with self.assertRaisesRegex(
            flex.FlexCiliumError,
            r"^pins-indicate-kata-runtimeclass:fresh-evidence-required:pool-east,pool-west$",
        ):
            flex.generate_registration_draft([rep_a, rep_b], topo_two, pins_with_kata_rc)

    def test_imported_evidence_and_registration_draft_require_nfs_csi_storage_provisioner(self):
        # 1. Imported evidence naming a non-NFS CSI driver is rejected during verify-governance.
        for bad_driver in ("disk.csi.azure.com", "file.csi.azure.com", ""):
            with self.subTest(bad_driver=bad_driver):
                ev_other = passing_governance_evidence(
                    kata_pool_present=False,
                    storage_provisioner=bad_driver,
                )
                with self.assertRaisesRegex(
                    flex.FlexCiliumError,
                    r"^governance-evidence-storage-provisioner-must-be-nfs-csi$",
                ):
                    flex.evaluate_verify_governance(
                        valid_target(),
                        runtime_class="flex-site-a",
                        runtime_handler="runc",
                        storage_class="flex-nfs-site-a",
                        probe_image=EXAMPLE_PROBE_IMAGE,
                        kata_pool_present=False,
                        evidence=ev_other,
                    )

        # 2. Imported evidence omitting storageProvisioner cannot pass pool-scoped-nfs-provisioning.
        ev_missing_prov = passing_governance_evidence(kata_pool_present=False)
        del ev_missing_prov["testedTarget"]["storageProvisioner"]
        res_missing = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            evidence=ev_missing_prov,
        )
        self.assertEqual(res_missing["status"], "failed", res_missing)
        self.assertEqual(res_missing["mandatoryBaseline"]["pool-scoped-nfs-provisioning"]["status"], "failed")
        self.assertEqual(
            res_missing["mandatoryBaseline"]["pool-scoped-nfs-provisioning"]["reason"],
            "storageclass-provisioner-must-be-nfs-csi",
        )

        # 3. registration-draft rejects a governance report backed by another CSI driver even when
        #    the StorageClass pin agrees on that other driver.
        valid_ev = passing_governance_evidence(kata_pool_present=False)
        good_report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            evidence=valid_ev,
        )
        self.assertEqual(good_report["status"], "passed")

        tampered_report = copy.deepcopy(good_report)
        tampered_report["testedTarget"]["storageProvisioner"] = "disk.csi.azure.com"
        non_nfs_pins = sample_pins()
        non_nfs_pins["storageClasses"]["flex-nfs-site-a"]["Provisioner"] = "disk.csi.azure.com"
        with self.assertRaisesRegex(
            flex.FlexCiliumError,
            r"^report-storage-provisioner-must-be-nfs-csi:disk\.csi\.azure\.com$",
        ):
            flex.generate_registration_draft(tampered_report, sample_topology_input(), non_nfs_pins)

        # 4. registration-draft also rejects a valid report paired with a non-NFS StorageClass pin.
        with self.assertRaisesRegex(
            flex.FlexCiliumError,
            r"^pool-storage-provisioner-must-be-nfs-csi:flex-site-a:flex-nfs-site-a$",
        ):
            flex.generate_registration_draft(good_report, sample_topology_input(), non_nfs_pins)

    def test_system_mode_kata_pool_is_recognized_as_verified_kata_pool(self):
        aks_system_kata = {
            "agentPoolProfiles": [
                {"name": "system", "mode": "System", "workloadRuntime": "KataVmIsolation"},
            ],
        }
        nodes_system_kata = {
            "items": [
                {
                    "metadata": {
                        "name": "aks-system-kata-0",
                        "labels": {
                            "kubernetes.io/os": "linux",
                            "kubernetes.azure.com/mode": "system",
                            "kubernetes.azure.com/agentpool": "system",
                            "kubernetes.azure.com/kata-mshv-vm-isolation": "true",
                        },
                    },
                    "spec": {
                        "providerID": "azure:///subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Compute/virtualMachineScaleSets/aks-system/virtualMachines/0",
                    },
                },
            ],
        }
        inv = flex._inspect_live_kata_pool_inventory(aks_system_kata, nodes_system_kata)
        self.assertTrue(inv["inventoryAvailable"])
        self.assertTrue(inv["kataPoolDetected"])
        self.assertEqual(inv["kataPools"], ["system"])
        self.assertEqual(inv["kataNodes"], {"aks-system-kata-0"})
        self.assertEqual(inv["kataNodePools"], {"aks-system-kata-0": "system"})

        # A non-Kata system node (pool without KataVmIsolation) is still NOT accepted as a Kata node.
        aks_system_plain = {"agentPoolProfiles": [{"name": "system", "mode": "System"}]}
        inv_plain = flex._inspect_live_kata_pool_inventory(aks_system_plain, nodes_system_kata)
        self.assertEqual(inv_plain["kataNodes"], set())

    def test_imported_evidence_requires_exact_runtime_handler_and_never_inherits_requested_value(self):
        # 1. Imported evidence naming a different handler (even when RC name and UID match) is rejected.
        ev_other_handler = passing_governance_evidence(
            kata_pool_present=False,
            runtime_handler="crun",
        )
        with self.assertRaisesRegex(
            flex.FlexCiliumError,
            r"^governance-evidence-runtime-handler-mismatch$",
        ):
            flex.evaluate_verify_governance(
                valid_target(),
                runtime_class="flex-site-a",
                runtime_handler="runc",
                storage_class="flex-nfs-site-a",
                probe_image=EXAMPLE_PROBE_IMAGE,
                kata_pool_present=False,
                evidence=ev_other_handler,
            )

        # 2. Imported evidence with missing, empty, or None runtimeHandler must NOT inherit --runtime-handler.
        for label, mutate in (
            ("missing-key", lambda ev: ev["testedTarget"].pop("runtimeHandler", None)),
            ("empty-string", lambda ev: ev["testedTarget"].__setitem__("runtimeHandler", "")),
            ("none-value", lambda ev: ev["testedTarget"].__setitem__("runtimeHandler", None)),
            ("missing-testedTarget-with-cases", lambda ev: ev.pop("testedTarget", None)),
        ):
            with self.subTest(case=label):
                ev_bad = passing_governance_evidence(kata_pool_present=False)
                mutate(ev_bad)
                with self.assertRaisesRegex(
                    flex.FlexCiliumError,
                    r"^governance-evidence-runtime-handler-mismatch$",
                ):
                    flex.evaluate_verify_governance(
                        valid_target(),
                        runtime_class="flex-site-a",
                        runtime_handler="runc",
                        storage_class="flex-nfs-site-a",
                        probe_image=EXAMPLE_PROBE_IMAGE,
                        kata_pool_present=False,
                        evidence=ev_bad,
                    )

        # 3. Empty imported evidence without testedTarget stays blocked and never inherits runtimeHandler.
        empty_ev = {
            "clusterUID": EXAMPLE_CLUSTER_UID,
            "delegatedReceipts": {"preflight": {"status": "completed", "qualifiesExecution": False}},
            "mandatoryBaseline": {},
            "optionalCapabilities": {},
            "cleanup": {"complete": True, "verified": True, "remainingResources": []},
        }
        res_empty = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            kata_pool_present=False,
            evidence=empty_ev,
        )
        self.assertEqual(res_empty["status"], "blocked")
        self.assertNotIn("runtimeHandler", res_empty["testedTarget"])

    def test_non_coredns_dns_witness_matches_coredns_effective_backend_ports_or_leaves_unverified(self):
        recovery_ev, isolation_ev = self._live_supplements()

        # 1. Default AKS kube-dns (backend port 53 UDP & TCP): non-coredns-dns uses port 53 UDP/TCP
        #    with safe sysctl net.ipv4.ip_unprivileged_port_start=53 and passes endpoint distinction.
        runner_53, _, _ = _make_healthy_live_runner(include_kata_pool=False)
        res_53 = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_53,
            poll_interval=0.0,
        )
        self.assertEqual(res_53["status"], "passed", res_53)
        dns_case_53 = res_53["mandatoryBaseline"]["coredns-only-dns-convergence"]
        self.assertEqual(
            dns_case_53["dnsBackendPorts"],
            {"coreDns": {"udp": 53, "tcp": 53}, "nonCoreDns": {"udp": 53, "tcp": 53}},
        )
        alt_pod_53 = next(p for (_, pn), p in runner_53._test_created_pods.items() if pn == "non-coredns-dns")
        alt_svc_53 = next(s for (_, sn), s in runner_53._test_created_svcs.items() if sn == "non-coredns-dns")
        self.assertEqual(
            alt_pod_53["spec"]["securityContext"]["sysctls"],
            [{"name": "net.ipv4.ip_unprivileged_port_start", "value": "53"}],
        )
        self.assertEqual(
            alt_pod_53["spec"]["containers"][0]["ports"],
            [{"containerPort": 53, "protocol": "UDP"}, {"containerPort": 53, "protocol": "TCP"}],
        )
        self.assertEqual(
            [(p["protocol"], p["port"], p["targetPort"]) for p in alt_svc_53["spec"]["ports"]],
            [("UDP", 53, 53), ("TCP", 53, 53)],
        )

        # 2. Named targetPort differing from Service port name ("dns"/"dns-tcp" -> "coredns-udp"/"coredns-tcp"):
        #    - Endpoints names ports after the Service port name ("dns"/"dns-tcp"), NOT targetPort.
        #    - Unselected standby Pods in kube-system (same k8s-app=kube-dns, different port 1053) must
        #      NOT cause false ambiguity either in Endpoints lookup or in serving-Pod fallback.
        diff_named_ports = [
            {"name": "dns", "port": 53, "protocol": "UDP", "targetPort": "coredns-udp"},
            {"name": "dns-tcp", "port": 53, "protocol": "TCP", "targetPort": "coredns-tcp"},
        ]
        eps_by_svc_name = {
            "subsets": [{
                "addresses": [{
                    "ip": "10.83.0.5",
                    "targetRef": {"kind": "Pod", "namespace": "kube-system", "name": "coredns-active-0", "uid": "cdns-active-uid"},
                }],
                "ports": [
                    {"name": "dns", "port": 53, "protocol": "UDP"},
                    {"name": "dns-tcp", "port": 53, "protocol": "TCP"},
                ],
            }],
        }
        standby_and_active_pods = {
            "items": [
                {
                    "metadata": {
                        "name": "coredns-active-0",
                        "uid": "cdns-active-uid",
                        "labels": {"k8s-app": "kube-dns", "version": "active"},
                    },
                    "spec": {
                        "containers": [{
                            "name": "coredns",
                            "ports": [
                                {"name": "coredns-udp", "containerPort": 53, "protocol": "UDP"},
                                {"name": "coredns-tcp", "containerPort": 53, "protocol": "TCP"},
                            ],
                        }],
                    },
                    "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
                },
                {
                    "metadata": {
                        "name": "coredns-standby-0",
                        "uid": "cdns-standby-uid",
                        "labels": {"k8s-app": "kube-dns", "version": "standby"},
                    },
                    "spec": {
                        "containers": [{
                            "name": "coredns",
                            "ports": [
                                {"name": "coredns-udp", "containerPort": 1053, "protocol": "UDP"},
                                {"name": "coredns-tcp", "containerPort": 5353, "protocol": "TCP"},
                            ],
                        }],
                    },
                    "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
                },
            ],
        }
        for label, extra_kwargs in (
            (
                "endpoints-service-port-name",
                {
                    "kube_dns_ports": diff_named_ports,
                    "kube_dns_endpoints": eps_by_svc_name,
                    "kube_dns_pods": standby_and_active_pods,
                },
            ),
            (
                "pod-fallback-restricted-to-service-selector",
                {
                    "kube_dns_ports": diff_named_ports,
                    "kube_dns_selector": {"k8s-app": "kube-dns", "version": "active"},
                    "kube_dns_endpoints": {"subsets": []},
                    "kube_dns_pods": standby_and_active_pods,
                },
            ),
            (
                "pod-fallback-restricted-to-ready-endpoint-target-ref",
                {
                    "kube_dns_ports": diff_named_ports,
                    "kube_dns_selector": {"k8s-app": "kube-dns"},
                    "kube_dns_endpoints": {
                        "subsets": [{
                            "addresses": [{
                                "ip": "10.83.0.5",
                                "targetRef": {"kind": "Pod", "namespace": "kube-system", "name": "coredns-active-0", "uid": "cdns-active-uid"},
                            }],
                            "ports": [],
                        }],
                    },
                    "kube_dns_pods": standby_and_active_pods,
                },
            ),
        ):
            with self.subTest(named_port_case=label):
                runner_np, _, _ = _make_healthy_live_runner(include_kata_pool=False, **extra_kwargs)
                res_np = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_np,
                    poll_interval=0.0,
                )
                self.assertEqual(res_np["status"], "passed", res_np)
                self.assertEqual(
                    res_np["mandatoryBaseline"]["coredns-only-dns-convergence"]["dnsBackendPorts"],
                    {"coreDns": {"udp": 53, "tcp": 53}, "nonCoreDns": {"udp": 53, "tcp": 53}},
                )

        # 3. Non-53 CoreDNS backend ports (e.g. UDP 1053 / TCP 5353, integer or named):
        #    Sandbox policy compiler grants DNS peers ONLY port 53, so non-53 backends MUST stay
        #    unverified (not-run) on live, imported-evidence, AND registration-draft paths, and the
        #    probe policy must never open non-53 DNS ports.
        non_53_eps = {
            "subsets": [{
                "addresses": [{"ip": "10.83.0.5"}],
                "ports": [
                    {"name": "dns", "port": 1053, "protocol": "UDP"},
                    {"name": "dns-tcp", "port": 5353, "protocol": "TCP"},
                ],
            }],
        }
        for label, extra_kwargs in (
            (
                "non-53-named-endpoints",
                {"kube_dns_ports": diff_named_ports, "kube_dns_endpoints": non_53_eps},
            ),
            (
                "non-53-integer-targetport",
                {
                    "kube_dns_ports": [
                        {"name": "dns", "port": 53, "protocol": "UDP", "targetPort": 1053},
                        {"name": "dns-tcp", "port": 53, "protocol": "TCP", "targetPort": 5353},
                    ],
                },
            ),
        ):
            with self.subTest(non_53_case=label):
                runner_n53, _, _ = _make_healthy_live_runner(include_kata_pool=False, **extra_kwargs)
                res_n53 = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_n53,
                    poll_interval=0.0,
                )
                self.assertEqual(res_n53["status"], "blocked", res_n53)
                dns_n53 = res_n53["mandatoryBaseline"]["coredns-only-dns-convergence"]
                self.assertEqual(dns_n53["status"], "not-run")
                self.assertFalse(dns_n53["witnessReachable"])
                self.assertEqual(
                    dns_n53["reason"],
                    "coredns-non-53-backend-port-unsupported-by-workload-policy:udp=1053,tcp=5353",
                )
                # Verify egress-governed-probe-policy only allows port 53 to kube-dns.
                egress_cnp = next(
                    cnp for (_, cn), cnp in runner_n53._test_created_cnps.items()
                    if cn == "egress-governed-probe-policy"
                )
                dns_rule = next(
                    r for r in egress_cnp["spec"]["egress"]
                    if any(
                        ep.get("matchLabels", {}).get("k8s:k8s-app") == "kube-dns"
                        for ep in r.get("toEndpoints", [])
                    )
                )
                self.assertEqual(
                    dns_rule["toPorts"],
                    [{"ports": [{"port": "53", "protocol": "UDP"}, {"port": "53", "protocol": "TCP"}]}],
                )

        # 4. Unresolvable kube-dns backend ports (missing spec.ports or unresolved named targetPort)
        #    or cluster rejecting safe sysctl -> coredns-only-dns-convergence stays not-run (unverified).
        for label, extra_kwargs, expected_reason_prefix in (
            ("missing-kube-dns-ports", {"kube_dns_ports": []}, "coredns-backend-port-unresolved:"),
            (
                "unresolved-named-port",
                {"kube_dns_ports": diff_named_ports, "kube_dns_endpoints": {"subsets": []}},
                "coredns-backend-port-unresolved:",
            ),
            (
                "sysctl-disallowed",
                {"reject_non_coredns_sysctl": True},
                "non-coredns-same-backend-port-witness-unavailable",
            ),
        ):
            with self.subTest(case=label):
                runner_unv, _, _ = _make_healthy_live_runner(include_kata_pool=False, **extra_kwargs)
                res_unv = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_unv,
                    poll_interval=0.0,
                )
                self.assertEqual(res_unv["status"], "blocked", res_unv)
                self.assertTrue(res_unv["cleanup"]["complete"])
                self.assertTrue(res_unv["cleanup"]["verified"])
                dns_case = res_unv["mandatoryBaseline"]["coredns-only-dns-convergence"]
                self.assertEqual(dns_case["status"], "not-run")
                self.assertFalse(dns_case["witnessReachable"])
                self.assertTrue(dns_case["reason"].startswith(expected_reason_prefix), dns_case)

        # 5. Imported evidence AND registration-draft reject non-53 backends (even when coreDns == nonCoreDns),
        #    mismatched backend ports, and missing dnsBackendPorts.
        for label, bad_ports in (
            ("non-53-matching-1053-5353", {"coreDns": {"udp": 1053, "tcp": 5353}, "nonCoreDns": {"udp": 1053, "tcp": 5353}}),
            ("port-mismatch-53-vs-5353", {"coreDns": {"udp": 53, "tcp": 53}, "nonCoreDns": {"udp": 5353, "tcp": 5353}}),
            ("missing-dns-backend-ports", None),
        ):
            with self.subTest(imported=label):
                ev_bad_dns = passing_governance_evidence(kata_pool_present=False)
                if bad_ports is None:
                    ev_bad_dns["mandatoryBaseline"]["coredns-only-dns-convergence"].pop("dnsBackendPorts", None)
                else:
                    ev_bad_dns["mandatoryBaseline"]["coredns-only-dns-convergence"]["dnsBackendPorts"] = bad_ports
                res_bad_dns = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    evidence=ev_bad_dns,
                )
                self.assertEqual(res_bad_dns["status"], "blocked")
                self.assertEqual(res_bad_dns["mandatoryBaseline"]["coredns-only-dns-convergence"]["status"], "not-run")
                with self.assertRaisesRegex(flex.FlexCiliumError, "mandatory-baseline-not-passed"):
                    flex.generate_registration_draft(res_bad_dns, sample_topology_input(), sample_pins())

                # Directly passing a forged report claiming status='passed' with non-53 ports to
                # registration-draft must also fail closed.
                forged_report = copy.deepcopy(
                    flex.evaluate_verify_governance(
                        valid_target(),
                        runtime_class="flex-site-a",
                        runtime_handler="runc",
                        storage_class="flex-nfs-site-a",
                        probe_image=EXAMPLE_PROBE_IMAGE,
                        kata_pool_present=False,
                        evidence=passing_governance_evidence(kata_pool_present=False),
                    )
                )
                if bad_ports is None:
                    forged_report["mandatoryBaseline"]["coredns-only-dns-convergence"].pop("dnsBackendPorts", None)
                else:
                    forged_report["mandatoryBaseline"]["coredns-only-dns-convergence"]["dnsBackendPorts"] = bad_ports
                with self.assertRaisesRegex(
                    flex.FlexCiliumError,
                    r"mandatory-baseline-case-contradicts-results:coredns-only-dns-convergence:",
                ):
                    flex.generate_registration_draft(forged_report, sample_topology_input(), sample_pins())

    def test_dns_probe_separates_transport_reachability_from_answer_validity_and_rejects_inconclusive(self):
        import socket as sock_mod
        import struct as struct_mod
        import threading as threading_mod

        # 1. Execute the REAL generated dns_udp_probe / dns_tcp_probe functions against loopback sockets.
        ns = {"socket": sock_mod, "struct": struct_mod, "urllib": __import__("urllib.request")}
        exec(flex._stage2_dns_query_helpers_src(), ns)
        dns_udp_probe = ns["dns_udp_probe"]
        dns_tcp_probe = ns["dns_tcp_probe"]

        # 1a. TCP server accepts connection and sends a short/truncated 1-byte reply -> transportReachable=True!
        short_tcp_srv = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_STREAM)
        short_tcp_srv.bind(("127.0.0.1", 0))
        short_tcp_port = short_tcp_srv.getsockname()[1]
        short_tcp_srv.listen(4)

        def _serve_short_tcp():
            conn, _ = short_tcp_srv.accept()
            try:
                conn.recv(512)
                conn.sendall(b"\x00")
            finally:
                conn.close()

        t_short = threading_mod.Thread(target=_serve_short_tcp, daemon=True)
        t_short.start()
        try:
            short_res = dns_tcp_probe("127.0.0.1", "example.test", timeout=2, port=short_tcp_port)
        finally:
            t_short.join(timeout=2)
            short_tcp_srv.close()
        self.assertIs(short_res["transportReachable"], True)
        self.assertIs(short_res["validAnswer"], False)
        self.assertEqual(short_res["outcome"], "short-reply")

        # 1b. UDP server returns a DNS SERVFAIL error (RCODE=2) -> transportReachable=True, validAnswer=False!
        err_udp_srv = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_DGRAM)
        err_udp_srv.bind(("127.0.0.1", 0))
        err_udp_port = err_udp_srv.getsockname()[1]

        def _serve_servfail_udp():
            data, addr = err_udp_srv.recvfrom(4096)
            # RCODE=2 (SERVFAIL), ANCOUNT=0
            resp = data[:2] + struct_mod.pack("!HHHHH", 0x8182, 1, 0, 0, 0) + data[12:]
            err_udp_srv.sendto(resp, addr)

        t_udp_err = threading_mod.Thread(target=_serve_servfail_udp, daemon=True)
        t_udp_err.start()
        try:
            udp_err_res = dns_udp_probe("127.0.0.1", "example.test", timeout=2, port=err_udp_port)
        finally:
            t_udp_err.join(timeout=2)
            err_udp_srv.close()
        self.assertIs(udp_err_res["transportReachable"], True)
        self.assertIs(udp_err_res["validAnswer"], False)
        self.assertEqual(udp_err_res["outcome"], "dns-error-or-invalid-reply")

        # 1c. Silent UDP socket (drops packet / no reply) -> transportReachable=False, validAnswer=False, timeout.
        silent_udp_srv = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_DGRAM)
        silent_udp_srv.bind(("127.0.0.1", 0))
        silent_udp_port = silent_udp_srv.getsockname()[1]
        try:
            udp_to_res = dns_udp_probe("127.0.0.1", "example.test", timeout=0.1, port=silent_udp_port)
        finally:
            silent_udp_srv.close()
        self.assertIs(udp_to_res["transportReachable"], False)
        self.assertIs(udp_to_res["validAnswer"], False)
        self.assertEqual(udp_to_res["outcome"], "timeout")

        # 1d. Closed TCP port (RST -> ConnectionRefusedError) -> transportReachable=None (inconclusive).
        closed_sock = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_STREAM)
        closed_sock.bind(("127.0.0.1", 0))
        closed_port = closed_sock.getsockname()[1]
        closed_sock.close()
        tcp_refused = dns_tcp_probe("127.0.0.1", "example.test", timeout=1, port=closed_port)
        self.assertIsNone(tcp_refused["transportReachable"])
        self.assertIs(tcp_refused["validAnswer"], False)
        self.assertTrue(tcp_refused["outcome"].startswith("inconclusive:"), tcp_refused)

        # 2. Live governance run leaves coredns-only-dns-convergence unverified (not-run) when alternate
        #    resolver returns a short TCP response, UDP DNS error, or inconclusive connect error.
        recovery_ev, isolation_ev = self._live_supplements()
        for label, gov_override in (
            (
                "tcp-short-reply",
                {"nonCoreDnsTcp": {"transportReachable": True, "validAnswer": False, "outcome": "short-reply"}},
            ),
            (
                "udp-dns-error",
                {"nonCoreDnsUdp": {"transportReachable": True, "validAnswer": False, "outcome": "dns-error-or-invalid-reply"}},
            ),
            (
                "tcp-connection-refused",
                {"nonCoreDnsTcp": {"transportReachable": None, "validAnswer": False, "outcome": "inconclusive:ConnectionRefusedError"}},
            ),
        ):
            with self.subTest(live_inconclusive=label):
                runner_inc, _, _ = _make_healthy_live_runner(
                    include_kata_pool=False,
                    governed_overrides=gov_override,
                )
                res_inc = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_inc,
                    poll_interval=0.0,
                )
                self.assertEqual(res_inc["status"], "blocked", res_inc)
                dns_case = res_inc["mandatoryBaseline"]["coredns-only-dns-convergence"]
                self.assertEqual(dns_case["status"], "not-run")
                self.assertEqual(dns_case["reason"], "non-coredns-dns-observation-inconclusive")
                self.assertIn("dnsObservations", dns_case)

        # 3. Imported evidence & registration-draft reject inconclusive or missing dnsObservations.
        for label, mutate_obs in (
            ("missing-dns-observations", lambda c: c.pop("dnsObservations", None)),
            (
                "imported-tcp-short-reply",
                lambda c: c["dnsObservations"]["nonCoreDns"].__setitem__(
                    "tcp", {"transportReachable": True, "validAnswer": False, "outcome": "short-reply"}
                ),
            ),
            (
                "imported-udp-dns-error",
                lambda c: c["dnsObservations"]["nonCoreDns"].__setitem__(
                    "udp", {"transportReachable": True, "validAnswer": False, "outcome": "dns-error-or-invalid-reply"}
                ),
            ),
            (
                "imported-inconclusive-transport-none",
                lambda c: c["dnsObservations"]["nonCoreDns"].__setitem__(
                    "tcp", {"transportReachable": None, "validAnswer": False, "outcome": "inconclusive:ConnectionRefusedError"}
                ),
            ),
        ):
            with self.subTest(imported_obs=label):
                ev_inc = passing_governance_evidence(kata_pool_present=False)
                mutate_obs(ev_inc["mandatoryBaseline"]["coredns-only-dns-convergence"])
                res_imp = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    evidence=ev_inc,
                )
                self.assertEqual(res_imp["status"], "blocked")
                self.assertEqual(res_imp["mandatoryBaseline"]["coredns-only-dns-convergence"]["status"], "not-run")
                with self.assertRaisesRegex(flex.FlexCiliumError, "mandatory-baseline-not-passed"):
                    flex.generate_registration_draft(res_imp, sample_topology_input(), sample_pins())

    def test_copilot_proxy_placement_requires_observed_ready_aks_pod(self):
        recovery_ev, isolation_ev = self._live_supplements()

        # 1. Proxy disabled or scaled to zero (empty Pod list) must NOT report verified/reachable.
        runner_empty, _, _ = _make_healthy_live_runner(include_kata_pool=False, copilot_proxy_pods=[])
        res_empty = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_empty,
            poll_interval=0.0,
        )
        self.assertEqual(res_empty["status"], "blocked", res_empty)
        cp_empty = res_empty["mandatoryBaseline"]["copilot-proxy-aks-placement"]
        self.assertEqual(cp_empty["status"], "not-run")
        self.assertIs(cp_empty["witnessReachable"], False)
        self.assertEqual(cp_empty["reason"], "no-copilot-proxy-pods-observed")
        with self.assertRaisesRegex(flex.FlexCiliumError, "mandatory-baseline-not-passed"):
            flex.generate_registration_draft(res_empty, sample_topology_input(), sample_pins())

        # 2. Unready proxy Pod on AKS fails (never unobserved-pass).
        runner_unready, _, _ = _make_healthy_live_runner(
            include_kata_pool=False,
            copilot_proxy_pods=[{
                "metadata": {"name": "copilot-proxy-0", "namespace": "cetirun"},
                "spec": {"nodeName": "aks-system-0"},
                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "False"}]},
            }],
        )
        res_unready = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_unready,
            poll_interval=0.0,
        )
        self.assertEqual(res_unready["mandatoryBaseline"]["copilot-proxy-aks-placement"]["status"], "failed")
        self.assertIs(res_unready["mandatoryBaseline"]["copilot-proxy-aks-placement"]["witnessReachable"], False)

        # 3. Ready proxy Pod scheduled on a Flex node fails.
        runner_flex, _, _ = _make_healthy_live_runner(
            include_kata_pool=False,
            copilot_proxy_pods=[{
                "metadata": {"name": "copilot-proxy-0", "namespace": "cetirun"},
                "spec": {"nodeName": "flex-site-a-01"},
                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            }],
        )
        res_flex = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_flex,
            poll_interval=0.0,
        )
        cp_flex = res_flex["mandatoryBaseline"]["copilot-proxy-aks-placement"]
        self.assertEqual(cp_flex["status"], "failed")
        self.assertIn("copilot-proxy-scheduled-on-flex-nodes:", cp_flex["reason"])

        # 4. Imported evidence & forged registration-draft report without observed Ready AKS Pod fail closed.
        for label, mutate_cp in (
            ("missing-placement", lambda c: c.pop("placement", None)),
            ("empty-ready-pods", lambda c: c["placement"].__setitem__("readyProxyPods", [])),
            ("empty-aks-nodes", lambda c: c["placement"].__setitem__("aksNodes", [])),
        ):
            with self.subTest(imported_cp=label):
                ev_bad = passing_governance_evidence(kata_pool_present=False)
                mutate_cp(ev_bad["mandatoryBaseline"]["copilot-proxy-aks-placement"])
                res_imp = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    evidence=ev_bad,
                )
                self.assertEqual(res_imp["status"], "blocked")
                self.assertEqual(res_imp["mandatoryBaseline"]["copilot-proxy-aks-placement"]["status"], "not-run")
                self.assertEqual(
                    res_imp["mandatoryBaseline"]["copilot-proxy-aks-placement"]["reason"],
                    "copilot-proxy-ready-aks-pod-unobserved",
                )
                forged = copy.deepcopy(
                    flex.evaluate_verify_governance(
                        valid_target(),
                        runtime_class="flex-site-a",
                        runtime_handler="runc",
                        storage_class="flex-nfs-site-a",
                        probe_image=EXAMPLE_PROBE_IMAGE,
                        kata_pool_present=False,
                        evidence=passing_governance_evidence(kata_pool_present=False),
                    )
                )
                mutate_cp(forged["mandatoryBaseline"]["copilot-proxy-aks-placement"])
                with self.assertRaisesRegex(
                    flex.FlexCiliumError,
                    r"mandatory-baseline-case-contradicts-results:copilot-proxy-aks-placement:copilot-proxy-ready-aks-pod-unobserved",
                ):
                    flex.generate_registration_draft(forged, sample_topology_input(), sample_pins())

    def test_http_and_tcp_probes_keep_inconclusive_results_unverified_across_live_import_and_draft(self):
        import http.client as http_client_mod
        import socket as sock_mod
        import struct as struct_mod
        import threading as threading_mod
        import urllib.parse as urllib_parse_mod

        # 1. Execute the REAL generated tcp_probe & http_probe functions against loopback sockets.
        ns = {
            "http": __import__("http.client"),
            "socket": sock_mod,
            "struct": struct_mod,
            "urllib": __import__("urllib.parse"),
        }
        ns["http"].client = http_client_mod
        ns["urllib"].parse = urllib_parse_mod
        exec(flex._stage2_dns_query_helpers_src(), ns)
        tcp_probe = ns["tcp_probe"]
        http_probe = ns["http_probe"]

        # 1a. Server accepts TCP and closes immediately before sending HTTP headers -> closed-before-headers (NOT blocked!).
        close_srv = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_STREAM)
        close_srv.bind(("127.0.0.1", 0))
        close_port = close_srv.getsockname()[1]
        close_srv.listen(4)

        def _accept_and_close():
            conn, _ = close_srv.accept()
            conn.close()

        t_close = threading_mod.Thread(target=_accept_and_close, daemon=True)
        t_close.start()
        try:
            close_res = http_probe(f"http://127.0.0.1:{close_port}/health", timeout=2)
        finally:
            t_close.join(timeout=2)
            close_srv.close()
        self.assertIs(close_res["transportReachable"], True)
        self.assertIs(close_res["httpResponded"], False)
        self.assertEqual(close_res["outcome"], "closed-before-headers")

        # 1b. Server accepts TCP and stalls without sending HTTP headers -> response-timeout (NOT blocked!).
        stall_srv = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_STREAM)
        stall_srv.bind(("127.0.0.1", 0))
        stall_port = stall_srv.getsockname()[1]
        stall_srv.listen(4)
        release_stall = threading_mod.Event()

        def _accept_and_stall():
            conn, _ = stall_srv.accept()
            try:
                release_stall.wait(timeout=2)
            finally:
                conn.close()

        t_stall = threading_mod.Thread(target=_accept_and_stall, daemon=True)
        t_stall.start()
        try:
            stall_res = http_probe(f"http://127.0.0.1:{stall_port}/health", timeout=0.15)
        finally:
            release_stall.set()
            t_stall.join(timeout=2)
            stall_srv.close()
        self.assertIs(stall_res["transportReachable"], True)
        self.assertIs(stall_res["httpResponded"], False)
        self.assertEqual(stall_res["outcome"], "response-timeout")

        # 1c. Closed TCP port (ECONNREFUSED) -> connection-refused (inconclusive, NOT blocked!) for both tcp_probe and http_probe.
        closed_sock = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_STREAM)
        closed_sock.bind(("127.0.0.1", 0))
        closed_port = closed_sock.getsockname()[1]
        closed_sock.close()
        tcp_ref = tcp_probe("127.0.0.1", closed_port, timeout=1)
        http_ref = http_probe(f"http://127.0.0.1:{closed_port}/health", timeout=1)
        self.assertIsNone(tcp_ref["transportReachable"])
        self.assertEqual(tcp_ref["outcome"], "connection-refused")
        self.assertIsNone(http_ref["transportReachable"])
        self.assertIs(http_ref["httpResponded"], False)
        self.assertEqual(http_ref["outcome"], "connection-refused")

        # 2. Live verify-governance keeps inconclusive results unverified (not-run) across tunnel, host, management, and CIDR.
        recovery_ev, isolation_ev = self._live_supplements()
        live_cases = (
            (
                "tunnel-closed-before-headers",
                {"control_overrides": {"crossTunnelDenied": {"transportReachable": True, "httpResponded": False, "outcome": "closed-before-headers"}}},
                "cross-tunnel-from-endpoints",
                "cross-tunnel-denied-control-inconclusive",
            ),
            (
                "tunnel-connection-refused",
                {"control_overrides": {"crossTunnelDenied": {"transportReachable": None, "httpResponded": False, "outcome": "connection-refused"}}},
                "cross-tunnel-from-endpoints",
                "cross-tunnel-denied-control-inconclusive",
            ),
            (
                "host-connection-refused",
                {"governed_overrides": {"localHost": {"transportReachable": None, "outcome": "connection-refused"}}},
                "node-host-metadata-management-denials",
                "egress-denial-inconclusive:local-host",
            ),
            (
                "management-connection-refused",
                {"governed_overrides": {"management": {"transportReachable": None, "outcome": "connection-refused"}}},
                "node-host-metadata-management-denials",
                "egress-denial-inconclusive:management",
            ),
            (
                "imds-closed-before-headers",
                {"governed_overrides": {"imds": {"transportReachable": True, "httpResponded": False, "outcome": "closed-before-headers"}}},
                "node-host-metadata-management-denials",
                "egress-denial-inconclusive:imds",
            ),
            (
                "cidr-phase1-restricted-refused",
                {"governed_overrides": {"cidrRestrictedPhase1": {"transportReachable": None, "outcome": "connection-refused"}}},
                "default-deny-precedence-cidr-ports",
                "pool-scoped-cidr-observation-inconclusive",
            ),
            (
                "cidr-phase1-outside-refused",
                {"governed_overrides": {"cidrOutsideBeforeOverlap": {"transportReachable": None, "outcome": "connection-refused"}}},
                "default-deny-precedence-cidr-ports",
                "pool-scoped-cidr-observation-inconclusive",
            ),
            (
                "cidr-phase2-restricted-refused",
                {"cidr_overlap_overrides": {"restrictedObs": {"transportReachable": None, "outcome": "connection-refused"}}},
                "default-deny-precedence-cidr-ports",
                "pool-scoped-cidr-observation-inconclusive",
            ),
        )
        for label, runner_kwargs, case_id, expected_reason in live_cases:
            with self.subTest(live_inconclusive=label):
                runner_inc, _, _ = _make_healthy_live_runner(include_kata_pool=False, **runner_kwargs)
                res_inc = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_inc,
                    poll_interval=0.0,
                )
                self.assertEqual(res_inc["status"], "blocked", res_inc)
                c_out = res_inc["mandatoryBaseline"][case_id]
                self.assertEqual(c_out["status"], "not-run", c_out)
                self.assertEqual(c_out["reason"], expected_reason, c_out)

        # 3. Imported evidence & forged registration-draft reports reject inconclusive or missing transportObservations
        #    across tunnel, host, management, IMDS, and CIDR checks.
        import_mutations = (
            (
                "tunnel-missing-obs",
                "cross-tunnel-from-endpoints",
                lambda mb: mb["cross-tunnel-from-endpoints"].pop("transportObservations", None),
            ),
            (
                "tunnel-closed-before-headers",
                "cross-tunnel-from-endpoints",
                lambda mb: mb["cross-tunnel-from-endpoints"]["transportObservations"].__setitem__(
                    "deniedControl",
                    {"transportReachable": True, "httpResponded": False, "outcome": "closed-before-headers"},
                ),
            ),
            (
                "host-refused",
                "node-host-metadata-management-denials",
                lambda mb: mb["node-host-metadata-management-denials"]["transportObservations"]["local-host"].__setitem__(
                    "governed", {"transportReachable": None, "outcome": "connection-refused"}
                ),
            ),
            (
                "management-refused",
                "node-host-metadata-management-denials",
                lambda mb: mb["node-host-metadata-management-denials"]["transportObservations"]["management"].__setitem__(
                    "governed", {"transportReachable": None, "outcome": "connection-refused"}
                ),
            ),
            (
                "imds-response-timeout",
                "node-host-metadata-management-denials",
                lambda mb: mb["node-host-metadata-management-denials"]["transportObservations"]["imds"].__setitem__(
                    "governed", {"transportReachable": True, "httpResponded": False, "outcome": "response-timeout"}
                ),
            ),
            (
                "cidr-missing-obs",
                "default-deny-precedence-cidr-ports",
                lambda mb: mb["default-deny-precedence-cidr-ports"]["cidrObservation"].pop("transportObservations", None),
            ),
            (
                "cidr-restricted-refused",
                "default-deny-precedence-cidr-ports",
                lambda mb: mb["default-deny-precedence-cidr-ports"]["cidrObservation"]["transportObservations"].__setitem__(
                    "restrictedDuringOverlap", {"transportReachable": None, "outcome": "connection-refused"}
                ),
            ),
        )
        base_passed_report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            evidence=passing_governance_evidence(kata_pool_present=False),
        )
        for label, case_id, mutate_mb in import_mutations:
            with self.subTest(imported_transport=label):
                ev_bad = passing_governance_evidence(kata_pool_present=False)
                mutate_mb(ev_bad["mandatoryBaseline"])
                res_imp = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    evidence=ev_bad,
                )
                self.assertEqual(res_imp["status"], "blocked", res_imp)
                self.assertEqual(res_imp["mandatoryBaseline"][case_id]["status"], "not-run")

                forged = copy.deepcopy(base_passed_report)
                mutate_mb(forged["mandatoryBaseline"])
                with self.assertRaisesRegex(
                    flex.FlexCiliumError,
                    rf"mandatory-baseline-case-contradicts-results:{re.escape(case_id)}:",
                ):
                    flex.generate_registration_draft(forged, sample_topology_input(), sample_pins())

    def test_dns_probe_uses_discovered_service_selector_and_draft_binds_verified_dns_peers(self):
        recovery_ev, isolation_ev = self._live_supplements()
        custom_selector = {"app.kubernetes.io/name": "coredns", "tier": "dns"}

        # 1. A port-53 kube-dns Service with a non-default selector (not k8s-app=kube-dns) qualifies
        #    cleanly, compiles egress-governed-probe-policy with that discovered selector, and records dnsPeer.
        runner_custom, _, _ = _make_healthy_live_runner(
            include_kata_pool=False,
            kube_dns_selector=custom_selector,
            kube_dns_uid="live-custom-coredns-svc-uid",
        )
        res_custom = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_custom,
            poll_interval=0.0,
        )
        self.assertEqual(res_custom["status"], "passed", res_custom)
        dns_case = res_custom["mandatoryBaseline"]["coredns-only-dns-convergence"]
        self.assertEqual(
            dns_case["dnsPeer"],
            {
                "name": "kube-dns",
                "namespace": "kube-system",
                "uid": "live-custom-coredns-svc-uid",
                "ips": ["10.84.0.10"],
                "podSelector": custom_selector,
            },
        )
        egress_cnp = next(
            cnp for (_, cn), cnp in runner_custom._test_created_cnps.items()
            if cn == "egress-governed-probe-policy"
        )
        dns_endpoints = [
            ep["matchLabels"]
            for rule in egress_cnp["spec"]["egress"]
            for ep in rule.get("toEndpoints", [])
            if ep.get("matchLabels", {}).get("k8s:io.kubernetes.pod.namespace") == "kube-system"
        ]
        self.assertEqual(
            dns_endpoints,
            [{
                "k8s:io.kubernetes.pod.namespace": "kube-system",
                "k8s:app.kubernetes.io/name": "coredns",
                "k8s:tier": "dns",
            }],
        )

        # Matching topology with the custom-selector DNS peer succeeds in registration-draft.
        custom_pins = {
            "runtimeClasses": {"flex-site-a": {"UID": "live-rc-flex-a-uid", "Handler": "runc"}},
            "storageClasses": {"flex-nfs-site-a": {"UID": "live-sc-nfs-a-uid", "Provisioner": "nfs.csi.k8s.io"}},
        }
        topo_custom = sample_topology_input()
        topo_custom["pools"]["flex-site-a"]["topology"]["dns"] = [copy.deepcopy(dns_case["dnsPeer"])]
        draft_ok = flex.generate_registration_draft(res_custom, topo_custom, custom_pins)
        self.assertEqual(
            draft_ok["pools"]["flex-site-a"]["platform"]["topology"]["dns"][0]["podSelector"],
            custom_selector,
        )

        # 2. registration-draft rejects any topology not covered by the verified DNS peer:
        #    (a) additional unverified resolver, (b) different selector, (c) IP-only peer omitting selector,
        #    (d) different Service UID, (e) extra resolver IP.
        topo_extra_resolver = copy.deepcopy(topo_custom)
        topo_extra_resolver["pools"]["flex-site-a"]["topology"]["dns"].append({
            "name": "extra-dns",
            "namespace": "kube-system",
            "uid": "live-extra-dns-svc-uid",
            "ips": ["10.84.0.11"],
            "podSelector": {"k8s-app": "extra-dns"},
        })
        topo_extra_resolver["pools"]["flex-site-a"]["topology"]["dnsResolverIPs"] = ["10.84.0.10", "10.84.0.11"]
        with self.assertRaisesRegex(flex.FlexCiliumError, r"unverified-topology-dns-peer:flex-site-a:extra-dns"):
            flex.generate_registration_draft(res_custom, topo_extra_resolver, custom_pins)

        # Default k8s-app=kube-dns selector in topology does not match verified custom selector!
        with self.assertRaisesRegex(flex.FlexCiliumError, r"unverified-topology-dns-peer:flex-site-a:kube-dns"):
            flex.generate_registration_draft(res_custom, sample_topology_input(), custom_pins)

        topo_ip_only = copy.deepcopy(topo_custom)
        topo_ip_only["pools"]["flex-site-a"]["topology"]["dns"][0].pop("podSelector", None)
        with self.assertRaisesRegex(flex.FlexCiliumError, r"unverified-topology-dns-peer:flex-site-a:kube-dns"):
            flex.generate_registration_draft(res_custom, topo_ip_only, custom_pins)

        topo_wrong_uid = copy.deepcopy(topo_custom)
        topo_wrong_uid["pools"]["flex-site-a"]["topology"]["dns"][0]["uid"] = "other-kube-dns-uid"
        with self.assertRaisesRegex(flex.FlexCiliumError, r"unverified-topology-dns-peer:flex-site-a:kube-dns"):
            flex.generate_registration_draft(res_custom, topo_wrong_uid, custom_pins)

        # 3. Missing kube-dns selector or UID leaves coredns-only-dns-convergence not-run and installs no hardcoded rule.
        for label, extra_kw, expected_reason in (
            ("empty-selector", {"kube_dns_selector": {}}, "kube-dns-service-selector-missing"),
            ("missing-uid", {"kube_dns_uid": ""}, "kube-dns-service-uid-missing"),
        ):
            with self.subTest(dns_invalid=label):
                runner_bad_dns, _, _ = _make_healthy_live_runner(include_kata_pool=False, **extra_kw)
                res_bad = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_bad_dns,
                    poll_interval=0.0,
                )
                self.assertEqual(res_bad["status"], "blocked")
                dc = res_bad["mandatoryBaseline"]["coredns-only-dns-convergence"]
                self.assertEqual(dc["status"], "not-run")
                self.assertEqual(dc["reason"], expected_reason)

        # 4. Imported evidence & forged report missing dnsPeer fail closed.
        ev_no_peer = passing_governance_evidence(kata_pool_present=False)
        ev_no_peer["mandatoryBaseline"]["coredns-only-dns-convergence"].pop("dnsPeer", None)
        res_no_peer = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            evidence=ev_no_peer,
        )
        self.assertEqual(res_no_peer["status"], "blocked")
        self.assertEqual(res_no_peer["mandatoryBaseline"]["coredns-only-dns-convergence"]["status"], "not-run")
        self.assertEqual(
            res_no_peer["mandatoryBaseline"]["coredns-only-dns-convergence"]["reason"],
            "dns-peer-identity-unverified",
        )

        # 5. Live CLI registration-draft (without --pins-file) rejects drifted kube-dns Service UID/selector.
        with tempfile.TemporaryDirectory() as tmpdir:
            rep_path = Path(tmpdir) / "report.json"
            topo_path = Path(tmpdir) / "topo.json"
            rep_path.write_text(json.dumps(res_custom), encoding="utf-8")
            topo_path.write_text(json.dumps(topo_custom), encoding="utf-8")
            cli_argv = [
                "registration-draft",
                "--report", str(rep_path),
                "--topology-file", str(topo_path),
                "--subscription", EXAMPLE_SUBSCRIPTION,
                "--cluster-id", EXAMPLE_CLUSTER_ID,
                "--kubeconfig", EXAMPLE_KUBECONFIG,
                "--context", EXAMPLE_CONTEXT,
                "--cluster-uid", EXAMPLE_CLUSTER_UID,
            ]
            # Drifted live kube-dns selector -> rejected!
            runner_drifted, _, _ = _make_healthy_live_runner(
                include_kata_pool=False,
                kube_dns_selector={"k8s-app": "kube-dns"},
                kube_dns_uid="live-custom-coredns-svc-uid",
            )
            code_drift, out_drift = invoke_cli(cli_argv, runner=runner_drifted)
            self.assertEqual(code_drift, 1, out_drift)
            self.assertEqual(out_drift["error"], "live-cluster-dns-peer-mismatch:fresh-evidence-required")

            # Matching live kube-dns -> succeeds!
            runner_match, _, _ = _make_healthy_live_runner(
                include_kata_pool=False,
                kube_dns_selector=custom_selector,
                kube_dns_uid="live-custom-coredns-svc-uid",
            )
            code_ok, out_ok = invoke_cli(cli_argv, runner=runner_match)
            self.assertEqual(code_ok, 0, out_ok)
            self.assertEqual(out_ok["version"], "v2")

    def test_live_registration_draft_resolves_dns_backend_ports_including_named_target_ports(self):
        recovery_ev, isolation_ev = self._live_supplements()
        runner_init, _, _ = _make_healthy_live_runner(include_kata_pool=False)
        verified_report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_init,
            poll_interval=0.0,
        )
        self.assertEqual(verified_report["status"], "passed", verified_report)

        named_ports = [
            {"name": "dns", "port": 53, "protocol": "UDP", "targetPort": "coredns-udp"},
            {"name": "dns-tcp", "port": 53, "protocol": "TCP", "targetPort": "coredns-tcp"},
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            rep_path = Path(tmpdir) / "report.json"
            topo_path = Path(tmpdir) / "topo.json"
            rep_path.write_text(json.dumps(verified_report), encoding="utf-8")
            topo_path.write_text(json.dumps(sample_topology_input()), encoding="utf-8")
            cli_argv = [
                "registration-draft",
                "--report", str(rep_path),
                "--topology-file", str(topo_path),
                "--subscription", EXAMPLE_SUBSCRIPTION,
                "--cluster-id", EXAMPLE_CLUSTER_ID,
                "--kubeconfig", EXAMPLE_KUBECONFIG,
                "--context", EXAMPLE_CONTEXT,
                "--cluster-uid", EXAMPLE_CLUSTER_UID,
            ]

            # 1. Same UID, ClusterIP, and selector, but backend port rolled out off 53 (integer or named) -> rejected!
            for label, extra_kw, expected_err_re in (
                (
                    "integer-udp-1053",
                    {
                        "kube_dns_ports": [
                            {"name": "dns", "port": 53, "protocol": "UDP", "targetPort": 1053},
                            {"name": "dns-tcp", "port": 53, "protocol": "TCP", "targetPort": 53},
                        ],
                    },
                    r"live-cluster-dns-backend-ports-non-53:udp=1053,tcp=53:fresh-evidence-required",
                ),
                (
                    "integer-tcp-5353",
                    {
                        "kube_dns_ports": [
                            {"name": "dns", "port": 53, "protocol": "UDP", "targetPort": 53},
                            {"name": "dns-tcp", "port": 53, "protocol": "TCP", "targetPort": 5353},
                        ],
                    },
                    r"live-cluster-dns-backend-ports-non-53:udp=53,tcp=5353:fresh-evidence-required",
                ),
                (
                    "named-targetport-endpoints-rolled-to-5353",
                    {
                        "kube_dns_ports": named_ports,
                        "kube_dns_endpoints": {
                            "subsets": [{
                                "addresses": [{"ip": "10.83.0.5"}],
                                "ports": [
                                    {"name": "dns", "port": 53, "protocol": "UDP"},
                                    {"name": "dns-tcp", "port": 5353, "protocol": "TCP"},
                                ],
                            }],
                        },
                    },
                    r"live-cluster-dns-backend-ports-non-53:udp=53,tcp=5353:fresh-evidence-required",
                ),
                (
                    "named-targetport-pod-fallback-rolled-to-1053",
                    {
                        "kube_dns_ports": named_ports,
                        "kube_dns_endpoints": {"subsets": []},
                        "kube_dns_pods": {
                            "items": [{
                                "metadata": {"name": "coredns-0", "uid": "cdns-0", "labels": {"k8s-app": "kube-dns"}},
                                "spec": {
                                    "containers": [{
                                        "name": "coredns",
                                        "ports": [
                                            {"name": "coredns-udp", "containerPort": 1053, "protocol": "UDP"},
                                            {"name": "coredns-tcp", "containerPort": 53, "protocol": "TCP"},
                                        ],
                                    }],
                                },
                                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
                            }],
                        },
                    },
                    r"live-cluster-dns-backend-ports-non-53:udp=1053,tcp=53:fresh-evidence-required",
                ),
                (
                    "named-targetport-unresolved",
                    {
                        "kube_dns_ports": named_ports,
                        "kube_dns_endpoints": {"subsets": []},
                        "kube_dns_pods": {"items": []},
                    },
                    r"live-cluster-dns-backend-ports-unresolved:coredns-named-target-port-unresolved:",
                ),
                (
                    "named-targetport-pod-missing-conditions",
                    {
                        "kube_dns_ports": named_ports,
                        "kube_dns_endpoints": {"subsets": []},
                        "kube_dns_pods": {
                            "items": [{
                                "metadata": {"name": "coredns-rollout-0", "uid": "cdns-r0", "labels": {"k8s-app": "kube-dns"}},
                                "spec": {
                                    "containers": [{
                                        "name": "coredns",
                                        "ports": [
                                            {"name": "coredns-udp", "containerPort": 53, "protocol": "UDP"},
                                            {"name": "coredns-tcp", "containerPort": 53, "protocol": "TCP"},
                                        ],
                                    }],
                                },
                                "status": {"phase": "Pending"},
                            }],
                        },
                    },
                    r"live-cluster-dns-backend-ports-unresolved:coredns-named-target-port-unresolved:",
                ),
                (
                    "named-targetport-pod-empty-conditions",
                    {
                        "kube_dns_ports": named_ports,
                        "kube_dns_endpoints": {"subsets": []},
                        "kube_dns_pods": {
                            "items": [{
                                "metadata": {"name": "coredns-rollout-1", "uid": "cdns-r1", "labels": {"k8s-app": "kube-dns"}},
                                "spec": {
                                    "containers": [{
                                        "name": "coredns",
                                        "ports": [
                                            {"name": "coredns-udp", "containerPort": 53, "protocol": "UDP"},
                                            {"name": "coredns-tcp", "containerPort": 53, "protocol": "TCP"},
                                        ],
                                    }],
                                },
                                "status": {"phase": "Running", "conditions": []},
                            }],
                        },
                    },
                    r"live-cluster-dns-backend-ports-unresolved:coredns-named-target-port-unresolved:",
                ),
                (
                    "named-targetport-pod-scheduled-without-ready-condition",
                    {
                        "kube_dns_ports": named_ports,
                        "kube_dns_endpoints": {"subsets": []},
                        "kube_dns_pods": {
                            "items": [{
                                "metadata": {"name": "coredns-rollout-2", "uid": "cdns-r2", "labels": {"k8s-app": "kube-dns"}},
                                "spec": {
                                    "containers": [{
                                        "name": "coredns",
                                        "ports": [
                                            {"name": "coredns-udp", "containerPort": 53, "protocol": "UDP"},
                                            {"name": "coredns-tcp", "containerPort": 53, "protocol": "TCP"},
                                        ],
                                    }],
                                },
                                "status": {
                                    "phase": "Running",
                                    "conditions": [{"type": "PodScheduled", "status": "True"}],
                                },
                            }],
                        },
                    },
                    r"live-cluster-dns-backend-ports-unresolved:coredns-named-target-port-unresolved:",
                ),
                (
                    "missing-service-port-53",
                    {"kube_dns_ports": []},
                    r"live-cluster-dns-backend-ports-unresolved:coredns-service-port-53-missing",
                ),
            ):
                with self.subTest(handoff_dns_drift=label):
                    runner_bad, _, _ = _make_healthy_live_runner(include_kata_pool=False, **extra_kw)
                    code, out = invoke_cli(cli_argv, runner=runner_bad)
                    self.assertEqual(code, 1, out)
                    self.assertRegex(out["error"], expected_err_re)

            # 2. Named targetPorts resolving to 53 on BOTH UDP and TCP (via Endpoints or Ready Pod fallback) -> succeeds!
            for label, extra_kw in (
                (
                    "named-endpoints-53",
                    {
                        "kube_dns_ports": named_ports,
                        "kube_dns_endpoints": {
                            "subsets": [{
                                "addresses": [{"ip": "10.83.0.5"}],
                                "ports": [
                                    {"name": "dns", "port": 53, "protocol": "UDP"},
                                    {"name": "dns-tcp", "port": 53, "protocol": "TCP"},
                                ],
                            }],
                        },
                    },
                ),
                (
                    "named-pod-fallback-53",
                    {
                        "kube_dns_ports": named_ports,
                        "kube_dns_endpoints": {"subsets": []},
                        "kube_dns_pods": {
                            "items": [{
                                "metadata": {"name": "coredns-0", "uid": "cdns-0", "labels": {"k8s-app": "kube-dns"}},
                                "spec": {
                                    "containers": [{
                                        "name": "coredns",
                                        "ports": [
                                            {"name": "coredns-udp", "containerPort": 53, "protocol": "UDP"},
                                            {"name": "coredns-tcp", "containerPort": 53, "protocol": "TCP"},
                                        ],
                                    }],
                                },
                                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
                            }],
                        },
                    },
                ),
            ):
                with self.subTest(handoff_dns_ok=label):
                    runner_ok, _, _ = _make_healthy_live_runner(include_kata_pool=False, **extra_kw)
                    code, out = invoke_cli(cli_argv, runner=runner_ok)
                    self.assertEqual(code, 0, out)
                    self.assertEqual(out["version"], "v2")

    def test_strict_mtls_plaintext_probe_rejects_dns_failure_and_http_errors_across_live_import_and_draft(self):
        import http.client as http_client_mod
        import socket as sock_mod
        import struct as struct_mod
        import threading as threading_mod
        import urllib.parse as urllib_parse_mod

        # 1. Execute the REAL generated mtls_plaintext_probe against loopback sockets and DNS failure.
        ns = {
            "http": __import__("http.client"),
            "socket": sock_mod,
            "struct": struct_mod,
            "urllib": __import__("urllib.parse"),
        }
        ns["http"].client = http_client_mod
        ns["urllib"].parse = urllib_parse_mod
        exec(flex._stage2_dns_query_helpers_src(), ns)
        mtls_plaintext_probe = ns["mtls_plaintext_probe"]

        # 1a. Unresolvable hostname -> dns-lookup-failed, NOT meshRejected.
        dns_fail = mtls_plaintext_probe("nonexistent.invalid", 8080, "/health", timeout=1)
        self.assertIs(dns_fail["dnsResolved"], False)
        self.assertIs(dns_fail["transportConnected"], False)
        self.assertIs(dns_fail["meshRejected"], False)
        self.assertEqual(dns_fail["outcome"], "dns-lookup-failed")

        # 1b. DNS resolves to a different IP than Service ClusterIP -> dns-ip-mismatch, NOT meshRejected.
        ip_mismatch = mtls_plaintext_probe("127.0.0.1", 8080, "/health", timeout=1, expected_ip="10.84.1.10")
        self.assertIs(ip_mismatch["dnsResolved"], True)
        self.assertIs(ip_mismatch["transportConnected"], False)
        self.assertIs(ip_mismatch["meshRejected"], False)
        self.assertEqual(ip_mismatch["outcome"], "dns-ip-mismatch")

        # 1c. Refused TCP port -> connection-refused, NOT meshRejected.
        closed_sock = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_STREAM)
        closed_sock.bind(("127.0.0.1", 0))
        closed_port = closed_sock.getsockname()[1]
        closed_sock.close()
        refused = mtls_plaintext_probe("127.0.0.1", closed_port, "/health", timeout=1, expected_ip="127.0.0.1")
        self.assertIs(refused["dnsResolved"], True)
        self.assertIs(refused["transportConnected"], False)
        self.assertIs(refused["meshRejected"], False)
        self.assertEqual(refused["outcome"], "connection-refused")

        def _run_loopback_mtls_server(handler_fn, *, timeout=2):
            srv = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            port = srv.getsockname()[1]
            srv.listen(4)
            stop_ev = threading_mod.Event()

            def _worker():
                conn, _ = srv.accept()
                try:
                    handler_fn(conn, stop_ev)
                finally:
                    conn.close()

            t = threading_mod.Thread(target=_worker, daemon=True)
            t.start()
            try:
                return mtls_plaintext_probe("127.0.0.1", port, "/health", timeout=timeout, expected_ip="127.0.0.1")
            finally:
                stop_ev.set()
                t.join(timeout=2)
                srv.close()

        # 1d. Service returns HTTP 503 or 404 -> http-response, meshRejected=False!
        for code in (503, 404, 200):
            res_http = _run_loopback_mtls_server(
                lambda c, _ev, sc=code: (c.recv(1024), c.sendall(f"HTTP/1.1 {sc} ERR\r\nContent-Length: 0\r\n\r\n".encode()))
            )
            self.assertIs(res_http["dnsResolved"], True)
            self.assertIs(res_http["transportConnected"], True)
            self.assertIs(res_http["httpResponded"], True)
            self.assertIs(res_http["meshRejected"], False)
            self.assertEqual(res_http["status"], code)
            self.assertEqual(res_http["outcome"], "http-response")

        # 1e. Server accepts TCP and stalls without responding -> response-timeout, meshRejected=False!
        res_stall = _run_loopback_mtls_server(lambda c, ev: (c.recv(1024), ev.wait(timeout=2)), timeout=0.15)
        self.assertIs(res_stall["transportConnected"], True)
        self.assertIs(res_stall["httpResponded"], False)
        self.assertIs(res_stall["meshRejected"], False)
        self.assertEqual(res_stall["outcome"], "response-timeout")

        # 1f. Sidecar reads plaintext and closes connection with zero bytes -> client alone marks meshRejected=False
        #     (ordinary listeners can also close before headers; enforcing endpoint must confirm why it closed).
        res_close = _run_loopback_mtls_server(lambda c, _ev: c.recv(1024))
        self.assertIs(res_close["dnsResolved"], True)
        self.assertIs(res_close["transportConnected"], True)
        self.assertIs(res_close["httpResponded"], False)
        self.assertIs(res_close["meshRejected"], False)
        self.assertEqual(res_close["outcome"], "closed-after-plaintext")

        # 1g. TLS fatal alert record (0x15 0x03 ...) -> outcome=tls-alert (still requires enforcing endpoint confirmation).
        res_alert = _run_loopback_mtls_server(lambda c, _ev: (c.recv(1024), c.sendall(b"\x15\x03\x03\x00\x02\x02\x28")))
        self.assertIs(res_alert["transportConnected"], True)
        self.assertIs(res_alert["httpResponded"], False)
        self.assertIs(res_alert["meshRejected"], False)
        self.assertEqual(res_alert["outcome"], "tls-alert")

        # 2. Live verify-governance keeps DNS failures, pre-connect errors, and HTTP error responses unverified (not-run),
        #    while failing on HTTP 200.
        recovery_ev, isolation_ev = self._live_supplements()
        for label, plaintext_obs, expected_status, expected_reason in (
            (
                "dns-lookup-failed",
                {"dnsResolved": False, "resolvedIP": "", "transportConnected": False, "httpResponded": False, "meshRejected": False, "outcome": "dns-lookup-failed"},
                "not-run",
                "strict-mtls-plaintext-dns-lookup-failed",
            ),
            (
                "dns-ip-mismatch",
                {"dnsResolved": True, "resolvedIP": "10.84.9.99", "transportConnected": False, "httpResponded": False, "meshRejected": False, "outcome": "dns-ip-mismatch"},
                "not-run",
                "strict-mtls-plaintext-dns-ip-mismatch",
            ),
            (
                "connection-refused",
                {"dnsResolved": True, "resolvedIP": "10.84.1.10", "transportConnected": False, "httpResponded": False, "meshRejected": False, "outcome": "connection-refused"},
                "not-run",
                "strict-mtls-plaintext-connect-unverified",
            ),
            (
                "http-503-error",
                {"dnsResolved": True, "resolvedIP": "10.84.1.10", "transportConnected": True, "httpResponded": True, "meshRejected": False, "status": 503, "outcome": "http-response"},
                "not-run",
                "strict-mtls-plaintext-http-error-unverified",
            ),
            (
                "http-404-error",
                {"dnsResolved": True, "resolvedIP": "10.84.1.10", "transportConnected": True, "httpResponded": True, "meshRejected": False, "status": 404, "outcome": "http-response"},
                "not-run",
                "strict-mtls-plaintext-http-error-unverified",
            ),
            (
                "response-timeout",
                {"dnsResolved": True, "resolvedIP": "10.84.1.10", "transportConnected": True, "httpResponded": False, "meshRejected": False, "outcome": "response-timeout"},
                "not-run",
                "strict-mtls-plaintext-rejection-inconclusive",
            ),
            (
                "http-200-leak",
                {"dnsResolved": True, "resolvedIP": "10.84.1.10", "transportConnected": True, "httpResponded": True, "meshRejected": False, "status": 200, "outcome": "http-response"},
                "failed",
                "strict-mtls-did-not-reject-plaintext",
            ),
        ):
            with self.subTest(live_mtls=label):
                runner_m, _, _ = _make_healthy_live_runner(
                    include_kata_pool=False,
                    control_overrides={"plaintextMtls": plaintext_obs},
                )
                res_m = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_m,
                    poll_interval=0.0,
                )
                self.assertNotEqual(res_m["status"], "passed", res_m)
                mtls_case = res_m["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]
                self.assertEqual(mtls_case["status"], expected_status, mtls_case)
                self.assertEqual(mtls_case["reason"], expected_reason, mtls_case)

        # 3. Imported evidence & forged registration-draft reports require actual mesh rejection evidence.
        base_report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            evidence=passing_governance_evidence(kata_pool_present=False),
        )
        mtls_mutations = (
            ("missing-mtls-observations", lambda c: c.pop("mtlsObservations", None), "not-run"),
            (
                "imported-dns-failure",
                lambda c: c["mtlsObservations"].__setitem__(
                    "plaintextControl",
                    {"dnsResolved": False, "resolvedIP": "", "transportConnected": False, "httpResponded": False, "meshRejected": False, "outcome": "dns-lookup-failed"},
                ),
                "not-run",
            ),
            (
                "imported-http-503",
                lambda c: c["mtlsObservations"].__setitem__(
                    "plaintextControl",
                    {"dnsResolved": True, "resolvedIP": "10.84.1.10", "transportConnected": True, "httpResponded": True, "meshRejected": False, "status": 503, "outcome": "http-response"},
                ),
                "not-run",
            ),
            (
                "imported-http-200",
                lambda c: c["mtlsObservations"].__setitem__(
                    "plaintextControl",
                    {"dnsResolved": True, "resolvedIP": "10.84.1.10", "transportConnected": True, "httpResponded": True, "meshRejected": False, "status": 200, "outcome": "http-response"},
                ),
                "failed",
            ),
            (
                "imported-resolved-ip-mismatch",
                lambda c: c["mtlsObservations"]["plaintextControl"].__setitem__("resolvedIP", "10.84.9.99"),
                "not-run",
            ),
        )
        for label, mutate_fn, expected_imp_status in mtls_mutations:
            with self.subTest(imported_mtls=label):
                ev_bad = passing_governance_evidence(kata_pool_present=False)
                mutate_fn(ev_bad["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"])
                res_imp = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    evidence=ev_bad,
                )
                self.assertEqual(res_imp["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]["status"], expected_imp_status)
                forged = copy.deepcopy(base_report)
                mutate_fn(forged["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"])
                with self.assertRaisesRegex(
                    flex.FlexCiliumError,
                    r"mandatory-baseline-case-contradicts-results:sidecar-strict-mtls-clusterip:",
                ):
                    flex.generate_registration_draft(forged, sample_topology_input(), sample_pins())

    def test_adx_mon_flex_mounts_matches_collector_container_volume_name_and_host_log_dir(self):
        recovery_ev, isolation_ev = self._live_supplements()

        def _make_collector_pod(*, containers, volumes, container_statuses=None, ready="True"):
            return {
                "metadata": {
                    "name": "cetirun-adx-mon-collector-flex-0",
                    "namespace": "cetirun-observability",
                    "labels": {"app.kubernetes.io/name": "cetirun-adx-mon-collector"},
                },
                "spec": {
                    "nodeName": "flex-site-a-01",
                    "containers": containers,
                    "volumes": volumes,
                },
                "status": {
                    "phase": "Running",
                    "conditions": [{"type": "Ready", "status": ready}],
                    "containerStatuses": (
                        container_statuses
                        if container_statuses is not None
                        else [{"name": "collector", "ready": True}]
                    ),
                },
            }

        bad_collector_specs = (
            (
                "declared-volume-unmounted",
                _make_collector_pod(
                    containers=[{"name": "collector", "volumeMounts": []}],
                    volumes=[{"name": "log", "hostPath": {"path": "/var/log", "type": "Directory"}}],
                ),
            ),
            (
                "mounted-only-in-non-collector-sidecar",
                _make_collector_pod(
                    containers=[
                        {"name": "collector", "volumeMounts": []},
                        {"name": "sidecar", "volumeMounts": [{"name": "log", "mountPath": "/var/log"}]},
                    ],
                    volumes=[{"name": "log", "hostPath": {"path": "/var/log", "type": "Directory"}}],
                    container_statuses=[{"name": "collector", "ready": True}, {"name": "sidecar", "ready": True}],
                ),
            ),
            (
                "volume-name-mismatch-emptydir-mounted",
                _make_collector_pod(
                    containers=[{"name": "collector", "volumeMounts": [{"name": "scratch", "mountPath": "/var/log"}]}],
                    volumes=[
                        {"name": "log", "hostPath": {"path": "/var/log", "type": "Directory"}},
                        {"name": "scratch", "emptyDir": {}},
                    ],
                ),
            ),
            (
                "wrong-hostpath-prefix",
                _make_collector_pod(
                    containers=[{"name": "collector", "volumeMounts": [{"name": "log", "mountPath": "/var/log"}]}],
                    volumes=[{"name": "log", "hostPath": {"path": "/var/log-other", "type": "Directory"}}],
                ),
            ),
            (
                "wrong-hostpath-subdir",
                _make_collector_pod(
                    containers=[{"name": "collector", "volumeMounts": [{"name": "log", "mountPath": "/var/log"}]}],
                    volumes=[{"name": "log", "hostPath": {"path": "/var/log/audit", "type": "Directory"}}],
                ),
            ),
            (
                "wrong-container-mount-path",
                _make_collector_pod(
                    containers=[{"name": "collector", "volumeMounts": [{"name": "log", "mountPath": "/mnt/logs"}]}],
                    volumes=[{"name": "log", "hostPath": {"path": "/var/log", "type": "Directory"}}],
                ),
            ),
            (
                "subpath-hides-pod-logs",
                _make_collector_pod(
                    containers=[{"name": "collector", "volumeMounts": [{"name": "log", "mountPath": "/var/log", "subPath": "journal"}]}],
                    volumes=[{"name": "log", "hostPath": {"path": "/var/log", "type": "Directory"}}],
                ),
            ),
            (
                "hostpath-file-type",
                _make_collector_pod(
                    containers=[{"name": "collector", "volumeMounts": [{"name": "log", "mountPath": "/var/log"}]}],
                    volumes=[{"name": "log", "hostPath": {"path": "/var/log", "type": "File"}}],
                ),
            ),
            (
                "collector-container-not-ready",
                _make_collector_pod(
                    containers=[{"name": "collector", "volumeMounts": [{"name": "log", "mountPath": "/var/log"}]}],
                    volumes=[{"name": "log", "hostPath": {"path": "/var/log", "type": "Directory"}}],
                    container_statuses=[{"name": "collector", "ready": False}],
                ),
            ),
        )
        for label, bad_pod in bad_collector_specs:
            with self.subTest(bad_collector=label):
                runner_bad, _, _ = _make_healthy_live_runner(include_kata_pool=False, collector_pods=[bad_pod])
                res_bad = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_bad,
                    poll_interval=0.0,
                )
                self.assertEqual(res_bad["status"], "failed", res_bad)
                adx_case = res_bad["mandatoryBaseline"]["adx-mon-flex-mounts"]
                self.assertEqual(adx_case["status"], "failed", adx_case)
                self.assertIn("adx-mon-collector-missing-or-unready-on-flex:flex-site-a-01", adx_case["reason"])

        # Valid collector Pod with trailing slash normalization passes and records collectorMounts.
        valid_pod = _make_collector_pod(
            containers=[{"name": "collector", "volumeMounts": [{"name": "log", "mountPath": "/var/log/", "readOnly": True}]}],
            volumes=[{"name": "log", "hostPath": {"path": "/var/log/", "type": "Directory"}}],
        )
        runner_ok, _, _ = _make_healthy_live_runner(include_kata_pool=False, collector_pods=[valid_pod])
        res_ok = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_ok,
            poll_interval=0.0,
        )
        self.assertEqual(res_ok["status"], "passed", res_ok)
        self.assertEqual(
            res_ok["mandatoryBaseline"]["adx-mon-flex-mounts"]["collectorMounts"],
            {
                "flex-site-a-01": {
                    "pod": "cetirun-observability/cetirun-adx-mon-collector-flex-0",
                    "container": "collector",
                    "volumeName": "log",
                    "hostPath": "/var/log",
                    "mountPath": "/var/log",
                },
            },
        )

        # Imported evidence & forged registration-draft reports reject missing or invalid collectorMounts.
        base_report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            evidence=passing_governance_evidence(kata_pool_present=False),
        )
        for label, mutate_fn in (
            ("missing-collector-mounts", lambda c: c.pop("collectorMounts", None)),
            ("wrong-container", lambda c: c["collectorMounts"]["flex-site-a-01"].__setitem__("container", "sidecar")),
            ("wrong-hostpath", lambda c: c["collectorMounts"]["flex-site-a-01"].__setitem__("hostPath", "/var/log-other")),
            ("wrong-mountpath", lambda c: c["collectorMounts"]["flex-site-a-01"].__setitem__("mountPath", "/mnt/log")),
        ):
            with self.subTest(imported_collector=label):
                ev_bad = passing_governance_evidence(kata_pool_present=False)
                mutate_fn(ev_bad["mandatoryBaseline"]["adx-mon-flex-mounts"])
                res_imp = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    evidence=ev_bad,
                )
                self.assertEqual(res_imp["status"], "blocked")
                self.assertEqual(res_imp["mandatoryBaseline"]["adx-mon-flex-mounts"]["status"], "not-run")
                forged = copy.deepcopy(base_report)
                mutate_fn(forged["mandatoryBaseline"]["adx-mon-flex-mounts"])
                with self.assertRaisesRegex(
                    flex.FlexCiliumError,
                    r"mandatory-baseline-case-contradicts-results:adx-mon-flex-mounts:",
                ):
                    flex.generate_registration_draft(forged, sample_topology_input(), sample_pins())

    def test_strict_mtls_requires_enforcing_endpoint_confirmation_across_live_import_and_draft(self):
        import http.client as http_client_mod
        import socket as sock_mod
        import struct as struct_mod
        import threading as threading_mod
        import urllib.parse as urllib_parse_mod

        # 1. Execute the REAL generated mtls_plaintext_probe against a loopback socket and confirm
        #    it records the exact client-side ephemeral sourceIP:sourcePort matching the server's peername.
        ns = {
            "http": __import__("http.client"),
            "socket": sock_mod,
            "struct": struct_mod,
            "urllib": __import__("urllib.parse"),
        }
        ns["http"].client = http_client_mod
        ns["urllib"].parse = urllib_parse_mod
        exec(flex._stage2_dns_query_helpers_src(), ns)
        mtls_plaintext_probe = ns["mtls_plaintext_probe"]

        observed_peer = []
        srv = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(4)

        def _accept_record_and_close():
            conn, peer = srv.accept()
            observed_peer.append(peer)
            try:
                conn.recv(1024)
            finally:
                conn.close()

        t = threading_mod.Thread(target=_accept_record_and_close, daemon=True)
        t.start()
        try:
            probe_res = mtls_plaintext_probe("127.0.0.1", port, "/health", timeout=2, expected_ip="127.0.0.1")
        finally:
            t.join(timeout=2)
            srv.close()
        self.assertEqual(len(observed_peer), 1)
        self.assertEqual(probe_res["sourceIP"], observed_peer[0][0])
        self.assertEqual(probe_res["sourcePort"], observed_peer[0][1])
        self.assertEqual(probe_res["outcome"], "closed-after-plaintext")
        self.assertIs(probe_res["meshRejected"], False)

        # 2. Verify Istio Envoy access log parser handles both default text and JSON formats and matches
        #    ONLY the exact request 4-tuple (ignoring unrelated handshake errors on the same listener).
        unrelated_text_log = (
            '[2026-12-14T11:00:00.000Z] "- - -" 0 NR filter_chain_not_found - "-" '
            '0 0 0 - "-" "-" "-" "-" "-" - - 10.83.1.10:8080 10.83.9.99:55555 - -\n'
        )
        same_pod_diff_port_log = (
            '[2026-12-14T11:00:00.000Z] "- - -" 0 NR filter_chain_not_found - "-" '
            '0 0 0 - "-" "-" "-" "-" "-" - - 10.83.1.10:8080 10.83.2.11:40000 - -\n'
        )
        wrong_dest_port_log = (
            '[2026-12-14T11:00:00.000Z] "- - -" 0 NR filter_chain_not_found - "-" '
            '0 0 0 - "-" "-" "-" "-" "-" - - 10.83.1.10:9090 10.83.2.11:48291 - -\n'
        )
        matching_json_tls_log = json.dumps({
            "response_code": 0,
            "response_flags": "DC",
            "response_code_details": "downstream_tls_handshake_failed",
            "connection_termination_details": "tls_error:268435708:SSL_routines:wrong_version_number",
            "downstream_local_address": "10.83.1.10:8080",
            "downstream_remote_address": "10.83.2.11:48291",
        }) + "\n"

        # 3. Live verify-governance: unrelated handshake errors, wrong source port, wrong dest port,
        #    missing logs, or unavailable logs ALL stay unverified (not-run).
        recovery_ev, isolation_ev = self._live_supplements()
        unconfirmed_cases = (
            ("empty-envoy-logs-ordinary-listener", {"envoy_confirms_strict": False}),
            ("envoy-logs-kubectl-failed", {"envoy_logs_fail": True}),
            ("unrelated-client-ip-handshake-error", {"envoy_access_logs": unrelated_text_log}),
            ("same-client-ip-different-ephemeral-port", {"envoy_access_logs": same_pod_diff_port_log}),
            ("unrelated-destination-port-on-listener", {"envoy_access_logs": wrong_dest_port_log}),
        )
        for label, extra_kw in unconfirmed_cases:
            with self.subTest(live_unconfirmed=label):
                runner_u, _, _ = _make_healthy_live_runner(include_kata_pool=False, **extra_kw)
                res_u = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    management_target="10.250.10.5:443",
                    cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
                    cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
                    recovery_evidence=recovery_ev,
                    isolation_evidence=isolation_ev,
                    runner=runner_u,
                    poll_interval=0.0,
                )
                self.assertEqual(res_u["status"], "blocked", res_u)
                mc = res_u["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]
                self.assertEqual(mc["status"], "not-run", mc)
                self.assertEqual(mc["reason"], "strict-mtls-plaintext-close-unconfirmed-by-enforcing-endpoint")
                self.assertFalse(mc["mtlsObservations"]["endpointConfirmation"]["confirmed"])

        # 4. Live verify-governance passes when istio-proxy JSON access log ties TLS handshake rejection
        #    to this exact request 4-tuple (even alongside unrelated noise) and creates Telemetry resource.
        runner_tls_json, _, _ = _make_healthy_live_runner(
            include_kata_pool=False,
            envoy_access_logs=unrelated_text_log + matching_json_tls_log,
        )
        res_tls = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            management_target="10.250.10.5:443",
            cidr_restricted_witness=EXAMPLE_CIDR_RESTRICTED_WITNESS,
            cidr_outside_witness=EXAMPLE_CIDR_OUTSIDE_WITNESS,
            recovery_evidence=recovery_ev,
            isolation_evidence=isolation_ev,
            runner=runner_tls_json,
            poll_interval=0.0,
        )
        self.assertEqual(res_tls["status"], "passed", res_tls)
        ec = res_tls["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]["mtlsObservations"]["endpointConfirmation"]
        self.assertEqual(ec["reason"], "envoy-access-log-tls-handshake-rejected")
        self.assertEqual(ec["downstreamRemoteAddress"], "10.83.2.11:48291")
        self.assertTrue(
            any(tname == "strict-mtls-witness-access-log" for (_, tname) in runner_tls_json._test_created_telemetries),
            runner_tls_json._test_created_telemetries,
        )

        # 5. Imported evidence & forged registration-draft reports reject any confirmation not tied to this request.
        base_report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            evidence=passing_governance_evidence(kata_pool_present=False),
        )
        for label, mutate_fn in (
            ("missing-endpoint-confirmation", lambda c: c["mtlsObservations"].pop("endpointConfirmation", None)),
            (
                "legacy-listener-counter-only-not-tied-to-request",
                lambda c: c["mtlsObservations"].__setitem__(
                    "endpointConfirmation",
                    {
                        "enforcingPod": "aks-witness",
                        "listener": "0.0.0.0_15006",
                        "statsAvailable": True,
                        "noFilterChainMatchDelta": 1,
                        "tlsNotFoundDelta": 1,
                        "confirmed": True,
                        "reason": "envoy-inbound-strict-no-filter-chain-match",
                    },
                ),
            ),
            (
                "different-ephemeral-port-in-log",
                lambda c: c["mtlsObservations"]["endpointConfirmation"].__setitem__(
                    "downstreamRemoteAddress", "10.83.2.11:40000"
                ),
            ),
            (
                "different-client-ip-in-log",
                lambda c: c["mtlsObservations"]["endpointConfirmation"].__setitem__(
                    "downstreamRemoteAddress", "10.83.9.99:48291"
                ),
            ),
            (
                "different-local-port-in-log",
                lambda c: c["mtlsObservations"]["endpointConfirmation"].__setitem__(
                    "downstreamLocalAddress", "10.83.1.10:9090"
                ),
            ),
            (
                "non-tls-details-with-dc-flag",
                lambda c: c["mtlsObservations"]["endpointConfirmation"].update({
                    "reason": "envoy-access-log-tls-handshake-rejected",
                    "responseFlags": "DC",
                    "responseCodeDetails": "downstream_remote_disconnect",
                    "connectionTerminationDetails": "-",
                }),
            ),
            (
                "wrong-enforcing-container",
                lambda c: c["mtlsObservations"]["endpointConfirmation"].__setitem__(
                    "enforcingContainer", "aks-witness"
                ),
            ),
        ):
            with self.subTest(imported_endpoint_conf=label):
                ev_bad = passing_governance_evidence(kata_pool_present=False)
                mutate_fn(ev_bad["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"])
                res_imp = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    evidence=ev_bad,
                )
                self.assertEqual(res_imp["status"], "blocked")
                self.assertEqual(res_imp["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]["status"], "not-run")
                self.assertEqual(
                    res_imp["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"]["reason"],
                    "strict-mtls-plaintext-close-unconfirmed-by-enforcing-endpoint",
                )
                forged = copy.deepcopy(base_report)
                mutate_fn(forged["mandatoryBaseline"]["sidecar-strict-mtls-clusterip"])
                with self.assertRaisesRegex(
                    flex.FlexCiliumError,
                    r"mandatory-baseline-case-contradicts-results:sidecar-strict-mtls-clusterip:strict-mtls-plaintext-close-unconfirmed-by-enforcing-endpoint",
                ):
                    flex.generate_registration_draft(forged, sample_topology_input(), sample_pins())

    def test_registration_draft_validates_copied_grants_identities_audience_and_token_lifetime(self):
        ev = passing_governance_evidence(kata_pool_present=True)
        report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True,
            evidence=ev,
        )
        self.assertEqual(report["status"], "passed", report)

        pins = sample_pins()
        pins["runtimeClasses"]["kata-vm-isolation"] = {"UID": "live-rc-kata-1001", "Handler": "kata"}

        def _topo_with_default_kata(
            *,
            kubernetes_access=True,
            entra_id=True,
            grants=None,
            identities=None,
            audience="https://cetirun.example.invalid/k8s",
            token_exp=900,
        ):
            topo = sample_topology_input()
            topo["registrations"] = {
                "kata": {
                    "Capabilities": {
                        "profile": "native-single-start",
                        "runtimeClassName": "kata-vm-isolation",
                        "revision": "rev-kata-1",
                        "hostResourceLimits": True,
                        "perContainerResourceLimits": False,
                        "requirePerContainerResourceLimits": False,
                        "readOnlyRootFilesystem": True,
                        "homeAccessModes": ["ReadWriteOnce"],
                        "ipFamilies": ["IPv4"],
                        "protocols": ["TCP", "UDP"],
                        "guestExternalNetwork": True,
                        "denyPrecedence": True,
                        "nodeTraffic": True,
                        "dnsIPRestrictions": True,
                        "blockedPorts": True,
                        "blockedFQDNs": False,
                        "authenticatedIngress": True,
                        "disabledIngress": True,
                        "mutualTLS": False,
                        "kubernetesAccess": kubernetes_access,
                        "entraID": entra_id,
                        "skillsStorage": False,
                        "enforcementObservation": False,
                        "restrictiveFailure": False,
                    },
                    "Available": False,
                },
            }
            plat = {
                "adapter": {"name": "cilium", "revision": "rev-kata-1", "qualified": False, "available": True},
                "topology": copy.deepcopy(topo["pools"]["flex-site-a"]["topology"]),
            }
            if grants is not None:
                plat["grants"] = grants
            if identities is not None:
                plat["identities"] = identities
            if audience is not None:
                plat["kubernetesAudience"] = audience
            if token_exp is not None:
                plat["tokenExpirationSeconds"] = token_exp
            topo["platforms"] = {"kata": plat}
            return topo

        valid_grant = {
            "policyUID": "live-policy-uid-1001",
            "namespace": "team-a",
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": "sandbox-reader",
            },
            "roleUID": "live-role-uid-1001",
            "roleResourceVersion": "42",
            "revision": "grant-rev-1",
            "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]}],
        }
        valid_identity = {
            "agentUID": "live-agent-uid-1001",
            "namespace": "team-a",
            "serviceAccountName": "agent-alice",
            "revision": "id-rev-1",
            "kubernetes": True,
            "entra": {"clientID": "client-1001", "tenantID": "tenant-1001"},
        }

        # 1. Valid copied default platform with complete grant, identity, distinct audience, and lifetime succeeds.
        draft_ok = flex.generate_registration_draft(
            report,
            _topo_with_default_kata(grants=[valid_grant], identities=[valid_identity]),
            pins,
        )
        self.assertEqual(draft_ok["platforms"]["kata"]["grants"][0]["roleRef"]["name"], "sandbox-reader")

        # 2. Incomplete grants, invalid identity approvals, bad audience, and bad token lifetime fail closed!
        bad_cases = (
            (
                "grant-only-role-name-missing-uid-rv-rules",
                _topo_with_default_kata(
                    grants=[{"roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "sandbox-reader"}}],
                ),
                r"invalid-platform-grant",
            ),
            (
                "grant-missing-rules",
                _topo_with_default_kata(grants=[{**valid_grant, "rules": []}]),
                r"invalid-platform-grant",
            ),
            (
                "grant-missing-role-uid",
                _topo_with_default_kata(grants=[{k: v for k, v in valid_grant.items() if k != "roleUID"}]),
                r"invalid-platform-grant",
            ),
            (
                "grant-missing-role-rv",
                _topo_with_default_kata(grants=[{k: v for k, v in valid_grant.items() if k != "roleResourceVersion"}]),
                r"invalid-platform-grant",
            ),
            (
                "grant-wrong-roleref-kind",
                _topo_with_default_kata(
                    grants=[{**valid_grant, "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "sandbox-reader"}}],
                ),
                r"invalid-platform-grant",
            ),
            (
                "grant-invalid-roleref-path-segment",
                _topo_with_default_kata(
                    grants=[{**valid_grant, "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "bad/role"}}],
                ),
                r"invalid-platform-grant",
            ),
            (
                "grant-without-kubernetesAccess-cap",
                _topo_with_default_kata(kubernetes_access=False, grants=[valid_grant]),
                r"platform-grants-require-kubernetesAccess-capability",
            ),
            (
                "identity-default-service-account",
                _topo_with_default_kata(identities=[{**valid_identity, "serviceAccountName": "default"}]),
                r"invalid-platform-identity-approval",
            ),
            (
                "identity-duplicate-agent-uid",
                _topo_with_default_kata(
                    identities=[valid_identity, {**valid_identity, "serviceAccountName": "agent-bob"}],
                ),
                r"invalid-platform-identity-approval",
            ),
            (
                "identity-shared-service-account",
                _topo_with_default_kata(
                    identities=[valid_identity, {**valid_identity, "agentUID": "live-agent-uid-1002"}],
                ),
                r"invalid-platform-identity-approval",
            ),
            (
                "identity-control-char-in-revision",
                _topo_with_default_kata(identities=[{**valid_identity, "revision": "rev\x00bad"}]),
                r"invalid-platform-identity-approval",
            ),
            (
                "identity-entra-missing-tenant",
                _topo_with_default_kata(identities=[{**valid_identity, "entra": {"clientID": "c1", "tenantID": ""}}]),
                r"invalid-platform-entra-identity-approval",
            ),
            (
                "identity-entra-without-entraID-cap",
                _topo_with_default_kata(entra_id=False, identities=[valid_identity]),
                r"platform-entra-identity-requires-entraID-capability",
            ),
            (
                "identity-k8s-without-kubernetesAccess-cap",
                _topo_with_default_kata(kubernetes_access=False, identities=[valid_identity]),
                r"platform-kubernetes-identity-requires-kubernetesAccess-capability",
            ),
            (
                "audience-missing-with-grants",
                _topo_with_default_kata(grants=[valid_grant], audience=None),
                r"platform-kubernetes-audience-required-and-distinct-from-entra",
            ),
            (
                "audience-equals-entra-audience",
                _topo_with_default_kata(grants=[valid_grant], audience="api://AzureADTokenExchange"),
                r"platform-kubernetes-audience-required-and-distinct-from-entra",
            ),
            (
                "token-expiration-too-short",
                _topo_with_default_kata(grants=[valid_grant], token_exp=599),
                r"platform-token-expiration-out-of-range",
            ),
            (
                "token-expiration-too-long",
                _topo_with_default_kata(grants=[valid_grant], token_exp=3601),
                r"platform-token-expiration-out-of-range",
            ),
            (
                "native-identity-settings-without-caps",
                _topo_with_default_kata(kubernetes_access=False, entra_id=False, token_exp=900, audience="https://k8s.example.invalid"),
                r"platform-identity-requires-kubernetesAccess-or-entraID-capability",
            ),
        )
        for label, bad_topo, expected_re in bad_cases:
            with self.subTest(bad_platform_identity_or_grant=label):
                with self.assertRaisesRegex(flex.FlexCiliumError, expected_re):
                    flex.generate_registration_draft(report, bad_topo, pins)

    def test_registration_draft_validates_adapter_and_profile_for_both_profile_branches(self):
        ev = passing_governance_evidence(kata_pool_present=True)
        report = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=True,
            evidence=ev,
        )
        pins = sample_pins()
        pins["runtimeClasses"]["kata-vm-isolation"] = {"UID": "live-rc-kata-1001", "Handler": "kata"}

        def _ip_only_topology():
            topo = copy.deepcopy(sample_topology_input()["pools"]["flex-site-a"]["topology"])
            topo["dns"][0].pop("podSelector", None)
            topo["gateway"][0]["peer"].pop("podSelector", None)
            topo["ingress"] = [{
                "peer": {
                    "name": "aks-istio-ingressgateway-external",
                    "namespace": "aks-istio-ingress",
                    "uid": "live-istio-ingress-1001",
                    "ips": ["10.83.0.20"],
                },
                "ports": [{"port": 8080, "protocol": "TCP"}],
            }]
            return topo

        def _kata_topo(*, profile, adapter, extra_caps=None, topology=None, sandbox_type="kata"):
            topo = sample_topology_input()
            caps = {
                "runtimeClassName": "kata-vm-isolation",
                "revision": "rev-kata-1",
                "hostResourceLimits": True,
                "perContainerResourceLimits": False,
                "requirePerContainerResourceLimits": False,
                "readOnlyRootFilesystem": True,
                "homeAccessModes": ["ReadWriteOnce"],
                "ipFamilies": ["IPv4"],
                "protocols": ["TCP", "UDP"],
                "guestExternalNetwork": True,
                "denyPrecedence": True,
                "nodeTraffic": True,
                "dnsIPRestrictions": True,
                "blockedPorts": True,
                "blockedFQDNs": False,
                "authenticatedIngress": True,
                "disabledIngress": True,
                "mutualTLS": False,
                "kubernetesAccess": False,
                "entraID": False,
                "enforcementObservation": profile != "native-single-start",
                "restrictiveFailure": profile != "native-single-start",
            }
            if profile is not None:
                caps["profile"] = profile
            if extra_caps:
                caps.update(extra_caps)
            topo["registrations"] = {sandbox_type: {"Capabilities": caps, "Available": False}}
            topo["platforms"] = {
                sandbox_type: {
                    "adapter": adapter,
                    "topology": topology if topology is not None else (
                        copy.deepcopy(topo["pools"]["flex-site-a"]["topology"])
                        if profile == "native-single-start"
                        else _ip_only_topology()
                    ),
                },
            }
            return topo

        # 1. Valid copied Kata default omitting profile with qualified azure-cni-overlay-cilium adapter succeeds.
        valid_legacy = _kata_topo(
            profile=None,
            adapter={"name": "azure-cni-overlay-cilium", "revision": "rev-qual-1", "qualified": True, "available": True},
        )
        draft_legacy = flex.generate_registration_draft(report, valid_legacy, pins)
        self.assertEqual(draft_legacy["platforms"]["kata"]["adapter"]["name"], "azure-cni-overlay-cilium")

        # 2. Both profile branches reject mismatched adapter name/qualification/revision/availability and invalid caps.
        bad_profile_cases = (
            (
                "omitted-profile-with-unqualified-cilium-adapter",
                _kata_topo(
                    profile=None,
                    adapter={"name": "cilium", "revision": "rev-1", "qualified": False, "available": True},
                ),
                r"qualified-profile-requires-azure-cni-overlay-cilium-qualified-adapter",
            ),
            (
                "empty-profile-with-unqualified-azure-cni-adapter",
                _kata_topo(
                    profile="",
                    adapter={"name": "azure-cni-overlay-cilium", "revision": "rev-1", "qualified": False, "available": True},
                ),
                r"qualified-profile-requires-azure-cni-overlay-cilium-qualified-adapter",
            ),
            (
                "omitted-profile-with-unavailable-adapter",
                _kata_topo(
                    profile=None,
                    adapter={"name": "azure-cni-overlay-cilium", "revision": "rev-1", "qualified": True, "available": False},
                ),
                r"platform-adapter-must-be-available",
            ),
            (
                "omitted-profile-with-empty-adapter-revision",
                _kata_topo(
                    profile=None,
                    adapter={"name": "azure-cni-overlay-cilium", "revision": "", "qualified": True, "available": True},
                ),
                r"platform-adapter-revision-required",
            ),
            (
                "omitted-profile-with-skillsStorage-false",
                _kata_topo(
                    profile=None,
                    adapter={"name": "azure-cni-overlay-cilium", "revision": "rev-1", "qualified": True, "available": True},
                    extra_caps={"skillsStorage": False},
                ),
                r"qualified-profile-forbids-skillsStorage-false",
            ),
            (
                "omitted-profile-with-dns-pod-selector-in-topology",
                _kata_topo(
                    profile=None,
                    adapter={"name": "azure-cni-overlay-cilium", "revision": "rev-1", "qualified": True, "available": True},
                    topology=copy.deepcopy(sample_topology_input()["pools"]["flex-site-a"]["topology"]),
                ),
                r"unverified-topology-dns-peer:platform:kata:kube-dns",
            ),
            (
                "omitted-profile-with-gateway-pod-selector-in-topology",
                _kata_topo(
                    profile=None,
                    adapter={"name": "azure-cni-overlay-cilium", "revision": "rev-1", "qualified": True, "available": True},
                    topology={
                        **_ip_only_topology(),
                        "gateway": copy.deepcopy(sample_topology_input()["pools"]["flex-site-a"]["topology"]["gateway"]),
                    },
                ),
                r"pod-selector-unsupported-for-peer-type",
            ),
            (
                "native-profile-with-qualified-azure-cni-adapter",
                _kata_topo(
                    profile="native-single-start",
                    adapter={"name": "azure-cni-overlay-cilium", "revision": "rev-1", "qualified": True, "available": True},
                ),
                r"native-single-start-requires-cilium-unqualified-available-adapter",
            ),
            (
                "native-profile-with-qualified-true-cilium",
                _kata_topo(
                    profile="native-single-start",
                    adapter={"name": "cilium", "revision": "rev-1", "qualified": True, "available": True},
                ),
                r"native-single-start-requires-cilium-unqualified-available-adapter",
            ),
            (
                "native-profile-with-unavailable-cilium",
                _kata_topo(
                    profile="native-single-start",
                    adapter={"name": "cilium", "revision": "rev-1", "qualified": False, "available": False},
                ),
                r"platform-adapter-must-be-available",
            ),
            (
                "native-kata-with-perContainerResourceLimits-true",
                _kata_topo(
                    profile="native-single-start",
                    adapter={"name": "cilium", "revision": "rev-1", "qualified": False, "available": True},
                    extra_caps={"perContainerResourceLimits": True},
                ),
                r"native-kata-forbids-perContainerResourceLimits",
            ),
            (
                "unknown-profile-name",
                _kata_topo(
                    profile="custom-profile",
                    adapter={"name": "cilium", "revision": "rev-1", "qualified": False, "available": True},
                ),
                r"unsupported-registration-profile",
            ),
        )
        for label, bad_topo, expected_re in bad_profile_cases:
            with self.subTest(profile_adapter_case=label):
                with self.assertRaisesRegex(flex.FlexCiliumError, expected_re):
                    flex.generate_registration_draft(report, bad_topo, pins)


class PostMergeP2FollowupTests(unittest.TestCase):
    """Regression coverage for the three P2 follow-up items tracked from PR #766."""

    def _passing_report(self):
        return flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            evidence=passing_governance_evidence(kata_pool_present=False),
        )

    def test_stage1_probe_environment_requires_ready_cilium_on_all_aks_and_flex_nodes(self):
        measurements = _synthetic_live_measurements(path_mtu=1500)

        # 1. Removing the AKS system node's Cilium Pod must fail probe-environment (exit 1), matching status.
        for label, kwargs in (
            ("missing-aks-cilium-pod", {"cilium_aks_pod_present": False}),
            ("unready-aks-cilium-pod", {"cilium_aks_pod_ready": False}),
            ("missing-aks-cilium-with-kube-proxy", {"cilium_aks_pod_present": False, "kpr_enabled": False, "kube_proxy_on_flex": True}),
        ):
            with self.subTest(live_case=label):
                runner, _, _ = _make_healthy_live_runner(**kwargs)
                with patch.object(flex, "read_json_file", return_value=measurements):
                    code_probe, out_probe = invoke_cli(
                        ["probe-environment", *target_argv(), "--measurements-file", "measurements.json"],
                        runner=runner,
                    )
                    code_status, out_status = invoke_cli(
                        ["status", *target_argv(), "--measurements-file", "measurements.json"],
                        runner=runner,
                    )
                self.assertEqual(code_probe, 1, out_probe)
                self.assertEqual(out_probe["status"], "failed")
                own_chk = next(c for c in out_probe["checks"] if c["check"] == "cni-service-ownership")
                self.assertEqual(own_chk["status"], "failed", own_chk)
                self.assertIn("cilium-not-ready-on-all-nodes", own_chk["reason"])
                self.assertIn("aks-system-0", own_chk["details"]["missingCiliumNodes"])
                self.assertEqual(code_status, 1, out_status)
                self.assertTrue(
                    any(f["reason"] == "cilium-not-ready-on-all-nodes" for f in out_status["findings"]),
                    out_status["findings"],
                )

        # 2. Offline snapshot claiming ciliumReadyOnAllNodes=True cannot bypass missing/unready AKS Pod records.
        snap_missing_aks = healthy_snapshot()
        snap_missing_aks["cniOwnership"]["ciliumReadyOnAllNodes"] = True
        snap_missing_aks["versions"]["ciliumRunningPods"].pop("cilium-aks-0")
        res_missing = flex.evaluate_probe_environment(valid_target(), snap_missing_aks)
        self.assertEqual(res_missing["status"], "failed")
        chk_missing = next(c for c in res_missing["checks"] if c["check"] == "cni-service-ownership")
        self.assertIn("cilium-not-ready-on-all-nodes", chk_missing["reason"])
        self.assertIn("aks-system-0", chk_missing["details"]["missingCiliumNodes"])

        # 3. Offline snapshot omitting ciliumRunningPods fails closed (blocked).
        snap_no_pods = healthy_snapshot()
        snap_no_pods["versions"].pop("ciliumRunningPods")
        res_no_pods = flex.evaluate_probe_environment(valid_target(), snap_no_pods)
        self.assertEqual(res_no_pods["status"], "blocked")
        chk_no_pods = next(c for c in res_no_pods["checks"] if c["check"] == "cni-service-ownership")
        self.assertEqual(chk_no_pods["status"], "blocked")
        self.assertIn("missing-cilium-pod-readiness-evidence", chk_no_pods["reason"])

    def test_registration_draft_rejects_go_reader_network_policy_conflicts_before_write(self):
        report = self._passing_report()
        pins = sample_pins()

        def _mutated_topo(mutator):
            topo = sample_topology_input()
            mutator(topo["pools"]["flex-site-a"]["topology"])
            return topo

        conflict_cases = (
            (
                "gateway-ip-in-nodeCIDRs",
                _mutated_topo(lambda t: t["nodeCIDRs"].append("10.84.0.50/32")),
                r"topology-required-destination-overlaps-hard-denied",
            ),
            (
                "gateway-ip-in-managementCIDRs",
                _mutated_topo(lambda t: t["managementCIDRs"].append("10.84.0.0/24")),
                r"topology-required-destination-overlaps-hard-denied",
            ),
            (
                "gateway-ip-in-metadataCIDRs",
                _mutated_topo(lambda t: t["metadataCIDRs"].append("10.84.0.50/32")),
                r"topology-required-destination-overlaps-hard-denied",
            ),
            (
                "gateway-ip-in-mandatory-wireserver-exclusion",
                _mutated_topo(lambda t: (
                    t["serviceCIDRs"].append("168.63.129.16/32"),
                    t["gateway"][0]["peer"].update(ips=["168.63.129.16"]),
                )),
                r"topology-required-destination-overlaps-hard-denied",
            ),
            (
                "dns-ip-in-nodeCIDRs",
                _mutated_topo(lambda t: t["nodeCIDRs"].append("10.84.0.10/32")),
                r"topology-required-destination-overlaps-hard-denied",
            ),
            (
                "gateway-port-53-tcp",
                _mutated_topo(lambda t: t["gateway"][0]["ports"].append({"port": 53, "protocol": "TCP"})),
                r"topology-port-53-reserved-for-dns-peers",
            ),
            (
                "gateway-port-53-udp",
                _mutated_topo(lambda t: t["gateway"][0]["ports"].append({"port": 53, "protocol": "UDP"})),
                r"topology-port-53-reserved-for-dns-peers",
            ),
            (
                "gateway-port-53-default-tcp-protocol",
                _mutated_topo(lambda t: t["gateway"][0].update(ports=[{"port": 53}])),
                r"topology-port-53-reserved-for-dns-peers",
            ),
            (
                "internal-cidrs-cover-entire-ipv4-space",
                _mutated_topo(lambda t: t["nodeCIDRs"].append("0.0.0.0/0")),
                r"topology-internal-cidrs-cover-entire-ipv4-space",
            ),
            (
                "pod-selector-namespace-override-key",
                _mutated_topo(lambda t: t["gateway"][0]["peer"]["podSelector"].update({"io.kubernetes.pod.namespace": "cetirun"})),
                r"invalid-peer-pod-selector-entry",
            ),
        )
        with tempfile.TemporaryDirectory(prefix="flex-draft-conflicts-") as tmpdir:
            report_path = os.path.join(tmpdir, "report.json")
            pins_path = os.path.join(tmpdir, "pins.json")
            with open(report_path, "w", encoding="utf-8") as fh:
                json.dump(report, fh)
            with open(pins_path, "w", encoding="utf-8") as fh:
                json.dump(pins, fh)

            for idx, (label, bad_topo, expected_re) in enumerate(conflict_cases):
                with self.subTest(conflict=label):
                    topo_path = os.path.join(tmpdir, f"topo-{idx}.json")
                    out_path = os.path.join(tmpdir, f"draft-{idx}.json")
                    with open(topo_path, "w", encoding="utf-8") as fh:
                        json.dump(bad_topo, fh)
                    code, out = invoke_cli([
                        "registration-draft",
                        "--report", report_path,
                        "--topology-file", topo_path,
                        "--pins-file", pins_path,
                        "--output", out_path,
                    ])
                    self.assertEqual(code, 1, out)
                    self.assertRegex(out["error"], expected_re)
                    self.assertFalse(os.path.exists(out_path), f"conflicting draft must not be written for {label}")

    def test_status_version_drift_preserves_prerelease_and_build_identity(self):
        measurements = _synthetic_live_measurements(path_mtu=1500)

        # 1. Live CLI mock: Cilium 1.20.5-rc.0 and NFS CSI 4.11.0-rc.0 on Flex workers MUST report drifted!
        runner_rc, _, _ = _make_healthy_live_runner(
            cilium_flex_pod_version="1.20.5-rc.0",
            nfs_node_flex_pod_version="4.11.0-rc.0",
            aks_flex_node_version="0.4.0-rc.0",
        )
        with patch.object(flex, "read_json_file", return_value=measurements):
            code_rc, out_rc = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_rc,
            )
        self.assertEqual(code_rc, 1, out_rc)
        self.assertEqual(out_rc["status"], "drifted")
        findings_by_reason = {f["reason"]: f for f in out_rc["findings"]}
        self.assertIn("cilium-version-drift", findings_by_reason)
        self.assertTrue(
            any(p["observed"] == "1.20.5-rc.0" for p in findings_by_reason["cilium-version-drift"]["details"]["driftedPods"]),
            findings_by_reason["cilium-version-drift"],
        )
        self.assertIn("csi-driver-nfs-version-drift", findings_by_reason)
        self.assertTrue(
            any(p["observed"] == "4.11.0-rc.0" for p in findings_by_reason["csi-driver-nfs-version-drift"]["details"]["driftedPods"]),
            findings_by_reason["csi-driver-nfs-version-drift"],
        )
        self.assertIn("aks-flex-node-version-drift", findings_by_reason)
        self.assertTrue(
            any(n["observed"] == "0.4.0-rc.0" for n in findings_by_reason["aks-flex-node-version-drift"]["details"]["nodes"]),
            findings_by_reason["aks-flex-node-version-drift"],
        )

        # 2. Exact semver parser rejects prereleases, build metadata, leading zeros, and missing patch against GA pins.
        self.assertEqual(flex.parse_exact_semver("v1.20.5"), flex.parse_exact_semver("1.20.5"))
        for non_ga in ("1.20.5-rc.0", "v1.20.5-rc.0", "1.20.5-alpha.1", "1.20.5+custom.1", "1.20.05", "1.20"):
            with self.subTest(version=non_ga):
                self.assertNotEqual(flex.parse_exact_semver(non_ga), flex.parse_exact_semver("1.20.5"))
                snap = healthy_snapshot()
                snap["versions"]["ciliumRunningPods"]["cilium-flex-0"]["version"] = non_ga
                res = flex.evaluate_status(valid_target(), snap)
                self.assertEqual(res["status"], "drifted", res)
                self.assertTrue(
                    any(f["reason"] == "cilium-version-drift" for f in res["findings"]),
                    res["findings"],
                )

    def test_live_aks137_compatibility_flexnodes_localdns_kata_label_native_sidecar_and_status_dedupe(self):
        # 1. Real AKS ARM agentPoolProfiles include type=FlexNodes pools with localDnsProfile=null.
        #    Both probe-environment and status must ignore FlexNodes pools while staying fail-closed on VMSS pools.
        flex_arm_pools = [
            {
                "name": "system",
                "type": "VirtualMachineScaleSets",
                "vnetSubnetId": "/subscriptions/example-subscription/resourceGroups/example-rg/providers/Microsoft.Network/virtualNetworks/aks-vnet/subnets/aks-subnet",
                "localDnsProfile": {"mode": "Disabled"},
            },
            {"name": "flexsitea", "type": "FlexNodes", "localDnsProfile": None},
            {"name": "flexsiteb", "type": "FlexNodes", "localDnsProfile": None},
        ]
        runner_flex_pools, _, _ = _make_healthy_live_runner(agent_pool_profiles_override=flex_arm_pools)
        measurements = _synthetic_live_measurements(path_mtu=1500)
        with patch.object(flex, "read_json_file", return_value=measurements):
            code_probe, out_probe = invoke_cli(
                ["probe-environment", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_flex_pools,
            )
            code_status, out_status = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_flex_pools,
            )
        self.assertEqual(code_probe, 0, out_probe)
        self.assertEqual(out_probe["status"], "passed")
        self.assertEqual(code_status, 0, out_status)
        self.assertEqual(out_status["status"], "healthy")

        # Only FlexNodes pools (zero AKS-managed pools) must still fail closed.
        snap_flex_only = healthy_snapshot()
        snap_flex_only["aks"]["agentPools"] = [{"name": "flexsitea", "type": "FlexNodes", "localDNSMode": ""}]
        probe_flex_only = flex.evaluate_probe_environment(valid_target(), snap_flex_only)
        self.assertEqual(
            next(c for c in probe_flex_only["checks"] if c["check"] == "aks-localdns-disabled")["status"],
            "blocked",
        )
        status_flex_only = flex.evaluate_status(valid_target(), snap_flex_only)
        self.assertTrue(any(f["reason"] == "aks-agent-pools-missing" for f in status_flex_only["findings"]))

        # 2. AKS 1.37 Azure Linux 3 Kata Gen2 nodes carry kubernetes.azure.com/kata-vm-isolation=true.
        aks_doc = {
            "agentPoolProfiles": [
                {"name": "system", "workloadRuntime": "KataVmIsolation"},
            ],
        }
        nodes_doc = {
            "items": [
                {
                    "metadata": {
                        "name": "aks-system-0",
                        "labels": {
                            "kubernetes.azure.com/agentpool": "system",
                            "kubernetes.azure.com/kata-vm-isolation": "true",
                        },
                    },
                    "spec": {"providerID": "azure:///subscriptions/example/resourceGroups/rg/providers/Microsoft.Compute/virtualMachineScaleSets/vmss/virtualMachines/0"},
                },
            ],
        }
        inv = flex._inspect_live_kata_pool_inventory(aks_doc, nodes_doc)
        self.assertTrue(inv["inventoryAvailable"])
        self.assertTrue(inv["kataPoolDetected"])
        self.assertEqual(inv["kataNodes"], {"aks-system-0"})
        self.assertEqual(inv["kataNodePools"], {"aks-system-0": "system"})

        # 3. Istio asm-1-31 on Kubernetes 1.37 injects istio-proxy as a native sidecar
        #    (spec.initContainers with restartPolicy=Always, status.initContainerStatuses).
        native_sidecar_pod = {
            "spec": {
                "initContainers": [
                    {"name": "istio-init"},
                    {"name": "istio-proxy", "restartPolicy": "Always"},
                ],
                "containers": [{"name": "app"}],
            },
            "status": {
                "initContainerStatuses": [
                    {"name": "istio-init", "ready": True},
                    {"name": "istio-proxy", "ready": True, "started": True},
                ],
                "containerStatuses": [{"name": "app", "ready": True}],
            },
        }
        self.assertTrue(flex._pod_has_ready_sidecar(native_sidecar_pod))
        unready_native = copy.deepcopy(native_sidecar_pod)
        unready_native["status"]["initContainerStatuses"][1]["ready"] = False
        self.assertFalse(flex._pod_has_ready_sidecar(unready_native))
        non_sidecar_init = copy.deepcopy(native_sidecar_pod)
        non_sidecar_init["spec"]["initContainers"][1].pop("restartPolicy")
        self.assertFalse(flex._pod_has_ready_sidecar(non_sidecar_init))

        # 4. Missing AKS Cilium Pod emits a single deduplicated cilium-not-ready-on-all-nodes finding in status.
        runner_no_aks_cil, _, _ = _make_healthy_live_runner(cilium_aks_pod_present=False)
        with patch.object(flex, "read_json_file", return_value=measurements):
            code_st, out_st = invoke_cli(
                ["status", *target_argv(), "--measurements-file", "measurements.json"],
                runner=runner_no_aks_cil,
            )
        self.assertEqual(code_st, 1)
        cil_findings = [f for f in out_st["findings"] if f["reason"] == "cilium-not-ready-on-all-nodes"]
        self.assertEqual(len(cil_findings), 1, cil_findings)


class PR797ReviewHardeningTests(unittest.TestCase):
    def test_validate_cilium_devices_rejects_exact_and_wildcard_tunnel_names_and_braces(self):
        for valid_pat in ("eth+ en+ bond+", "eth+,en+,bond+", ["eth+", "en+", "bond+"], "eth0 ens5 bond0"):
            with self.subTest(valid_pat=valid_pat):
                ok, _, err = flex.validate_cilium_devices(valid_pat)
                self.assertTrue(ok, err)

        for bad_pat in (
            "{eth+,wg1}",
            "{eth+,unbounded1}",
            "eth+ wg1",
            "eth+ unbounded1",
            "eth+ cilium_net",
            "eth+ w+",
            "eth+ u+",
            "eth+ *0",
            "eth+ l+",
            "eth+ lo",
            "eth+ geneve0",
            "eth+ vxlan+",
            "{eth+,en+,bond+}",
        ):
            with self.subTest(bad_pat=bad_pat):
                ok, _, err = flex.validate_cilium_devices(bad_pat)
                self.assertFalse(ok, f"expected {bad_pat} to fail")
                self.assertTrue(bool(err))

    def test_underlay_requires_enabled_gateway_path_wireguard_assignment_and_local_cidrs_pairing(self):
        # 1. Disabled SiteGatewayPoolAssignments must fail both probe-environment and status.
        snap_disabled = healthy_snapshot()
        for a in snap_disabled["unbounded"]["siteGatewayPoolAssignments"]:
            a["enabled"] = False
        probe_dis = flex.evaluate_probe_environment(valid_target(), snap_disabled)
        status_dis = flex.evaluate_status(valid_target(), snap_disabled)
        self.assertEqual(probe_dis["status"], "failed")
        self.assertFalse(probe_dis["supportedInV1"])
        self.assertEqual(status_dis["status"], "drifted")
        self.assertFalse(status_dis["unboundedGatewayHA"]["compliant"])

        # 2. Removing GatewayPoolPeerings while Flex Site targets Internal pool must fail.
        snap_no_peer = healthy_snapshot()
        snap_no_peer["unbounded"]["gatewayPoolPeerings"] = []
        probe_np = flex.evaluate_probe_environment(valid_target(), snap_no_peer)
        status_np = flex.evaluate_status(valid_target(), snap_no_peer)
        self.assertEqual(probe_np["status"], "failed")
        self.assertEqual(status_np["status"], "drifted")
        self.assertIn("missing-enabled-external-gateway-path", status_np["unboundedGatewayHA"]["reason"])

        # 3. Removing Flex Site localCidrs while Internal GatewayPool has routedCidrs must fail.
        snap_no_local = healthy_snapshot()
        snap_no_local["unbounded"]["sites"][1]["localCidrs"] = []
        probe_nl = flex.evaluate_probe_environment(valid_target(), snap_no_local)
        status_nl = flex.evaluate_status(valid_target(), snap_no_local)
        self.assertEqual(probe_nl["status"], "failed")
        self.assertEqual(status_nl["status"], "drifted")
        self.assertIn("localCidrs-missing-routed-cidr", status_nl["unboundedGatewayHA"]["reason"])

        # 4. SiteGatewayPoolAssignment omitting WireGuard tunnelProtocol must fail.
        snap_auto = healthy_snapshot()
        snap_auto["unbounded"]["siteGatewayPoolAssignments"][1]["tunnelProtocol"] = "Auto"
        probe_auto = flex.evaluate_probe_environment(valid_target(), snap_auto)
        status_auto = flex.evaluate_status(valid_target(), snap_auto)
        self.assertEqual(probe_auto["status"], "failed")
        self.assertEqual(status_auto["status"], "drifted")
        self.assertIn("wireguard-tunnel-protocol-required", status_auto["unboundedGatewayHA"]["reason"])

    def test_unbounded_version_mapping_prerelease_and_stalled_rollout_patch_ceiling(self):
        # 1. Missing Unbounded version must block preflight (never skip K8s patch guard).
        snap_unmapped = healthy_snapshot()
        snap_unmapped["kubernetesVersion"] = "v1.37.99"
        snap_unmapped["unbounded"]["version"] = ""
        snap_unmapped["versions"]["unbounded"] = ""
        snap_unmapped["versions"]["unboundedRunningPods"] = {}
        probe_unm = flex.evaluate_probe_environment(valid_target(), snap_unmapped)
        self.assertEqual(probe_unm["status"], "blocked")
        self.assertFalse(probe_unm["supportedInV1"])
        self.assertIsNone(probe_unm["networkArchitecture"])

        # 2. Unsupported release or prerelease must fail preflight and report status drift.
        for bad_ver in ("0.26.0", "0.27.0-rc.0"):
            with self.subTest(bad_ver=bad_ver):
                snap_bad = healthy_snapshot()
                snap_bad["unbounded"]["version"] = bad_ver
                snap_bad["versions"]["unbounded"] = bad_ver
                for p in snap_bad["versions"]["unboundedRunningPods"].values():
                    p["version"] = bad_ver
                probe_b = flex.evaluate_probe_environment(valid_target(), snap_bad)
                status_b = flex.evaluate_status(valid_target(), snap_bad)
                self.assertEqual(probe_b["status"], "failed")
                self.assertFalse(probe_b["supportedInV1"])
                self.assertEqual(status_b["status"], "drifted")
                self.assertTrue(status_b["versionDrift"]["unboundedDrifted"])

        # 3. Stalled rollout: Deployment template 0.30.0 while running controller/node Pod is still 0.27.0 on K8s 1.37.3.
        snap_stalled = healthy_snapshot()
        snap_stalled["kubernetesVersion"] = "v1.37.3"
        snap_stalled["unbounded"]["version"] = "0.30.0"
        snap_stalled["versions"]["unbounded"] = "0.30.0"
        snap_stalled["versions"]["unboundedController"] = "0.30.0"
        snap_stalled["versions"]["unboundedNode"] = "0.30.0"
        # Running controller pod still on 0.27.0 (ceiling 1.37.1 < 1.37.3)
        snap_stalled["versions"]["unboundedRunningPods"]["unbounded-net-controller-0"]["version"] = "0.27.0"
        probe_st = flex.evaluate_probe_environment(valid_target(), snap_stalled)
        status_st = flex.evaluate_status(valid_target(), snap_stalled)
        self.assertEqual(probe_st["status"], "failed")
        self.assertFalse(probe_st["supportedInV1"])
        self.assertIn("aks-patch-exceeds-unbounded-bootstrap-artifacts", status_st["unboundedGatewayHA"]["reason"])
        self.assertTrue(status_st["versionDrift"]["unboundedDrifted"])

    def test_per_site_node_pod_cidr_containment_and_node_pod_cidr_overlap_rejected(self):
        # 1. Flex worker podCIDR inside cluster Site (10.83.10.0/24) instead of flex-site-a (10.83.128.0/18).
        snap_wrong_site = healthy_snapshot()
        snap_wrong_site["nodes"]["flex"][0]["podCIDR"] = "10.83.10.0/24"
        probe_ws = flex.evaluate_probe_environment(valid_target(), snap_wrong_site)
        status_ws = flex.evaluate_status(valid_target(), snap_wrong_site)
        self.assertEqual(probe_ws["status"], "failed")
        self.assertEqual(status_ws["status"], "drifted")
        self.assertFalse(status_ws["cidrDrift"]["podCidrAligned"])
        self.assertIn("node-pod-cidr-outside-site:flex-site-a-01", status_ws["unboundedGatewayHA"]["reason"])

        # 2. Two nodes in the same Site claiming overlapping PodCIDRs.
        snap_overlap = healthy_snapshot()
        snap_overlap["nodes"]["flex"][0]["podCIDR"] = "10.83.128.0/24"
        probe_ov = flex.evaluate_probe_environment(valid_target(), snap_overlap)
        status_ov = flex.evaluate_status(valid_target(), snap_overlap)
        self.assertEqual(probe_ov["status"], "failed")
        self.assertEqual(status_ov["status"], "drifted")
        self.assertFalse(status_ov["cidrDrift"]["podCidrAligned"])
        self.assertIn("overlapping-node-pod-cidrs", status_ov["unboundedGatewayHA"]["reason"])

    def test_cilium_routing_tunnel_protocol_ipsec_and_unknown_settings_enforced(self):
        # 1. Tunnel routing, missing/narrow ipv4NativeRoutingCIDR, or enabled IPv4 masquerade rejected.
        for field, bad_val in (
            ("routingMode", "tunnel"),
            ("ipv4NativeRoutingCIDR", ""),
            ("ipv4NativeRoutingCIDR", "10.83.0.0/17"),
            ("ipv4Masquerade", True),
            ("mtu", 1500),
        ):
            with self.subTest(field=field, bad_val=bad_val):
                snap = healthy_snapshot()
                snap["cilium"][field] = bad_val
                probe = flex.evaluate_probe_environment(valid_target(), snap)
                status = flex.evaluate_status(valid_target(), snap)
                self.assertEqual(probe["status"], "failed")
                self.assertFalse(probe["supportedInV1"])
                self.assertIsNone(probe["networkArchitecture"])
                self.assertEqual(status["status"], "drifted")

        # 2. ConfigMap with enable-ipsec=true and no enable-wireguard fails as encryption enabled.
        snap_ipsec = healthy_snapshot()
        del snap_ipsec["cilium"]["ipsecEnabled"]
        snap_ipsec["cilium"]["configMap"] = {"enable-ipsec": "true"}
        probe_ipsec = flex.evaluate_probe_environment(valid_target(), snap_ipsec)
        status_ipsec = flex.evaluate_status(valid_target(), snap_ipsec)
        self.assertEqual(probe_ipsec["status"], "failed")
        self.assertEqual(status_ipsec["status"], "drifted")

        # 3. Missing snapshot values for ipv4Masquerade, bpfMasquerade, hostLegacyRouting, autoDirectNodeRoutes block as unknown.
        for missing_key in ("ipv4Masquerade", "bpfMasquerade", "hostLegacyRouting", "autoDirectNodeRoutes"):
            with self.subTest(missing_key=missing_key):
                snap_unk = healthy_snapshot()
                del snap_unk["cilium"][missing_key]
                probe_unk = flex.evaluate_probe_environment(valid_target(), snap_unk)
                status_unk = flex.evaluate_status(valid_target(), snap_unk)
                self.assertEqual(probe_unk["status"], "blocked")
                self.assertFalse(probe_unk["supportedInV1"])
                self.assertEqual(status_unk["status"], "drifted")

    def test_cilium_operator_tolerations_effect_and_system_node_eligibility(self):
        # PreferNoSchedule does not tolerate NoSchedule bootstrap taints.
        snap_pref = healthy_snapshot()
        snap_pref["cilium"]["operatorTolerations"] = [
            {"key": "CriticalAddonsOnly", "operator": "Exists"},
            {"key": "node.kubernetes.io/not-ready", "operator": "Exists", "effect": "PreferNoSchedule"},
            {"key": "node.kubernetes.io/unreachable", "operator": "Exists"},
            {"key": "node.cilium.io/agent-not-ready", "operator": "Exists"},
        ]
        probe_pref = flex.evaluate_probe_environment(valid_target(), snap_pref)
        self.assertEqual(probe_pref["status"], "failed")

        # System node carrying an untolerated NoSchedule taint leaves cilium-operator with no eligible system node.
        snap_unsched = healthy_snapshot()
        snap_unsched["nodes"]["aks"][0]["taints"].append(
            {"key": "custom-blocking-taint", "value": "true", "effect": "NoSchedule"}
        )
        probe_unsched = flex.evaluate_probe_environment(valid_target(), snap_unsched)
        self.assertEqual(probe_unsched["status"], "failed")
        cilium_chk = next(c for c in probe_unsched["checks"] if c["check"] == "cilium-coexistence")
        self.assertIn("cilium-operator-selector-admits-no-eligible-system-node", cilium_chk["reason"])

    def test_wireguard_firewall_requires_port_range_or_all_gateway_peer_ports(self):
        for bad_fw in (
            True,
            {"reachable": True},
            {"reachable": True, "port": 51820},
            {"reachable": True, "portRange": "51820-51899"},
            {"reachable": True, "gatewayPorts": {"aks-extgw1-0": 51820, "aks-extgw1-1": 51821}},
            {
                "reachable": True,
                "legs": [
                    {
                        "sourceSite": "flex-site-a",
                        "peerRole": "peering",
                        "sourcePeer": "flex-gw-a-01",
                        "node": "aks-extgw1-0",
                        "endpoint": "198.51.100.50:51822",
                        "reachable": True,
                    },
                ],
            },
            # Wrong port on peering leg (destination gateway's 51821 instead of source gateway's assigned 51822):
            {
                "reachable": True,
                "legs": [
                    {
                        "sourceSite": "flex-site-a",
                        "peerRole": "peering",
                        "sourcePeer": "flex-gw-a-01",
                        "node": "aks-extgw1-0",
                        "endpoint": "198.51.100.50:51822",
                        "reachable": True,
                    },
                    {
                        "sourceSite": "flex-site-a",
                        "peerRole": "peering",
                        "sourcePeer": "flex-gw-a-01",
                        "node": "aks-extgw1-1",
                        "endpoint": "198.51.100.51:51821",
                        "reachable": True,
                    },
                ],
            },
        ):
            with self.subTest(bad_fw=bad_fw):
                snap = healthy_snapshot()
                snap["firewall"]["flex-to-aks-unbounded-wireguard"] = bad_fw
                probe = flex.evaluate_probe_environment(valid_target(), snap)
                status = flex.evaluate_status(valid_target(), snap)
                self.assertEqual(probe["status"], "failed")
                self.assertEqual(status["status"], "drifted")
                fw_chk = next(c for c in probe["checks"] if c["check"] == "firewall-prerequisites")
                self.assertEqual(fw_chk["status"], "failed")

        # Direct Site -> External assignment matches each destination gateway's published port (51820 and 51821).
        snap_direct = healthy_snapshot()
        snap_direct["unbounded"]["gatewayPools"] = [snap_direct["unbounded"]["gatewayPools"][0]]
        snap_direct["unbounded"]["gatewayPoolPeerings"] = []
        snap_direct["unbounded"]["siteGatewayPoolAssignments"] = [
            {
                "name": "cluster-extgw1",
                "enabled": True,
                "sites": ["cluster"],
                "gatewayPools": ["extgw1"],
                "tunnelProtocol": "WireGuard",
            },
            {
                "name": "flex-site-a-direct-extgw1",
                "enabled": True,
                "sites": ["flex-site-a"],
                "gatewayPools": ["extgw1"],
                "tunnelProtocol": "WireGuard",
            },
        ]
        snap_direct["nodes"].pop("flexGateways", None)
        snap_direct["versions"]["aksFlexNodeByNode"].pop("flex-gw-a-01", None)
        snap_direct["versions"]["unboundedRunningPods"].pop("unbounded-net-node-flex-gw-0", None)
        snap_direct["versions"]["ciliumRunningPods"].pop("cilium-flex-gw-0", None)
        snap_direct["cniOwnership"]["unboundedKubeProxyReadyNodes"] = ["flex-site-a-01"]
        snap_direct["cniOwnership"]["unboundedKubeProxyScheduledNodes"] = ["flex-site-a-01"]
        snap_direct["flexHostReadiness"] = [h for h in snap_direct["flexHostReadiness"] if h["node"] != "flex-gw-a-01"]
        for sc_rec in snap_direct.get("csi", {}).get("nfsStorageClasses", []):
            sc_rec["parameters"]["server"] = "10.84.0.50"
        snap_direct["firewall"].pop("flex-internal-unbounded-wireguard", None)
        # Singleton Flex Site (only flex-site-a-01) needs no flex-intra-site-wireguard-mesh observation:
        snap_direct["firewall"].pop("flex-intra-site-wireguard-mesh", None)
        snap_direct["firewall"]["unbounded-tunnel-healthcheck"] = {
            "reachable": True,
            "sessions": [
                {"role": "gateway-pool", "source": "aks-extgw1-0", "peer": "aks-extgw1-1", "port": 9997, "reachable": True, "returnReachable": True},
                {"role": "site-to-gateway", "source": "cluster", "peer": "aks-extgw1-0", "port": 9997, "reachable": True, "returnReachable": True},
                {"role": "site-to-gateway", "source": "cluster", "peer": "aks-extgw1-1", "port": 9997, "reachable": True, "returnReachable": True},
                {"role": "site-to-gateway", "source": "flex-site-a", "peer": "aks-extgw1-0", "port": 9997, "reachable": True, "returnReachable": True},
                {"role": "site-to-gateway", "source": "flex-site-a", "peer": "aks-extgw1-1", "port": 9997, "reachable": True, "returnReachable": True},
                {"role": "same-site", "site": "cluster", "source": "aks-extgw1-0", "peer": "aks-system-0", "port": 9997, "reachable": True, "returnReachable": True},
                {"role": "same-site", "site": "cluster", "source": "aks-extgw1-1", "peer": "aks-system-0", "port": 9997, "reachable": True, "returnReachable": True},
            ],
        }
        snap_direct["firewall"]["flex-to-aks-unbounded-wireguard"] = {
            "reachable": True,
            "legs": [
                {
                    "sourceSite": "flex-site-a",
                    "peerRole": "direct",
                    "node": "aks-extgw1-0",
                    "endpoint": "198.51.100.50:51820",
                    "reachable": True,
                },
                {
                    "sourceSite": "flex-site-a",
                    "peerRole": "direct",
                    "node": "aks-extgw1-1",
                    "endpoint": "198.51.100.51:51821",
                    "reachable": True,
                },
            ],
        }
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_direct)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_direct)["status"], "healthy")
        # When two Sites (cluster and flex-site-a) share standby gateway aks-extgw1-1, a reply to cluster alone
        # without flex-site-a -> aks-extgw1-1 must fail preflight and mark status.unboundedGatewayHA non-compliant:
        snap_shared_standby_gap = copy.deepcopy(snap_direct)
        snap_shared_standby_gap["firewall"]["unbounded-tunnel-healthcheck"]["sessions"] = [
            s
            for s in snap_shared_standby_gap["firewall"]["unbounded-tunnel-healthcheck"]["sessions"]
            if not (s["role"] == "site-to-gateway" and s["source"] == "flex-site-a" and s["peer"] == "aks-extgw1-1")
        ]
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_shared_standby_gap)["status"], "failed")
        st_standby_gap = flex.evaluate_status(valid_target(), snap_shared_standby_gap)
        self.assertEqual(st_standby_gap["status"], "drifted")
        self.assertFalse(st_standby_gap["unboundedGatewayHA"]["compliant"])
        # Empty Internal GatewayPool (0 serving members) still fails local hop check:
        snap_empty_int = healthy_snapshot()
        snap_empty_int["unbounded"]["gatewayPools"][1]["publishedNodes"] = []
        snap_empty_int["firewall"]["flex-internal-unbounded-wireguard"] = {"reachable": True, "returnReachable": True}
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_empty_int)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_empty_int)["status"], "drifted")

        # Random in-range port (51835) or explicit returnReachable=False on cross-site leg fails closed:
        snap_direct_wrong_port = copy.deepcopy(snap_direct)
        snap_direct_wrong_port["firewall"]["flex-to-aks-unbounded-wireguard"]["legs"][1]["endpoint"] = "198.51.100.51:51835"
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_direct_wrong_port)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_direct_wrong_port)["status"], "drifted")

        snap_no_cross_ret = healthy_snapshot()
        snap_no_cross_ret["firewall"]["flex-to-aks-unbounded-wireguard"]["legs"][1]["returnReachable"] = False
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_no_cross_ret)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_no_cross_ret)["status"], "drifted")

        # Published internal address in GatewayPool.status.nodes overrides Node.internalIPs for local leg probe:
        snap_pub_int = healthy_snapshot()
        snap_pub_int["unbounded"]["gatewayPools"][0]["publishedInternalEndpoints"] = {
            "aks-extgw1-1": [{"ip": "10.81.1.99", "port": 51821}],
        }
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_pub_int)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_pub_int)["status"], "drifted")
        snap_pub_int["firewall"]["aks-internal-unbounded-wireguard"]["gatewayPorts"]["aks-extgw1-1"]["endpoint"] = "10.81.1.99:51821"
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_pub_int)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_pub_int)["status"], "healthy")

        # Member-only healthcheck (without source-peer sessions), missing ordinary same-Site health session,
        # standby peering failure, or wrong port fails closed:
        base_sessions = healthy_snapshot()["firewall"]["unbounded-tunnel-healthcheck"]["sessions"]
        for bad_hc in (
            {"reachable": True, "returnReachable": True, "port": 9997},
            {
                "reachable": True,
                "members": {
                    "aks-extgw1-0": {"reachable": True, "returnReachable": True, "port": 9997},
                    "aks-extgw1-1": {"reachable": True, "returnReachable": True, "port": 9997},
                    "flex-gw-a-01": {"reachable": True, "returnReachable": True, "port": 9997},
                },
            },
            {
                "reachable": True,
                "sessions": [s for s in copy.deepcopy(base_sessions) if s["role"] != "same-site"],
            },
            {
                "reachable": True,
                "sessions": [
                    dict(s, returnReachable=False)
                    if (s["role"] == "peering" and s["peer"] == "aks-extgw1-1")
                    else s
                    for s in copy.deepcopy(base_sessions)
                ],
            },
            {
                "reachable": True,
                "sessions": [
                    dict(s, port=9998)
                    if (s["role"] == "same-site" and s["site"] == "flex-site-a")
                    else s
                    for s in copy.deepcopy(base_sessions)
                ],
            },
        ):
            snap_bad_hc_port = healthy_snapshot()
            snap_bad_hc_port["firewall"]["unbounded-tunnel-healthcheck"] = bad_hc
            self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_bad_hc_port)["status"], "failed")
            status_bad_hc = flex.evaluate_status(valid_target(), snap_bad_hc_port)
            self.assertEqual(status_bad_hc["status"], "drifted")
            self.assertFalse(status_bad_hc["unboundedGatewayHA"]["compliant"])

        snap_bad_mesh_port = healthy_snapshot()
        snap_bad_mesh_port["firewall"]["aks-intra-site-wireguard-mesh"] = {
            "reachable": True,
            "sites": {"cluster": {"reachable": True, "returnReachable": True, "port": 51855}},
        }
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_bad_mesh_port)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_bad_mesh_port)["status"], "drifted")

        # Missing intra-site mesh or tunnel healthcheck bidirectional observation or local standby/return path fails closed:
        for mesh_key in ("aks-intra-site-wireguard-mesh", "flex-intra-site-wireguard-mesh", "unbounded-tunnel-healthcheck"):
            snap_no_mesh = healthy_snapshot()
            snap_no_mesh["firewall"][mesh_key] = {"reachable": True}
            self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_no_mesh)["status"], "failed")
            if mesh_key == "unbounded-tunnel-healthcheck":
                st_no_hc = flex.evaluate_status(valid_target(), snap_no_mesh)
                self.assertEqual(st_no_hc["status"], "drifted")
                self.assertFalse(st_no_hc["unboundedGatewayHA"]["compliant"])
        for local_key, gw_node in (
            ("aks-internal-unbounded-wireguard", "aks-extgw1-1"),
            ("flex-internal-unbounded-wireguard", "flex-gw-a-01"),
        ):
            snap_no_ret = healthy_snapshot()
            snap_no_ret["firewall"][local_key]["gatewayPorts"][gw_node]["returnReachable"] = False
            self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_no_ret)["status"], "failed")
            self.assertEqual(flex.evaluate_status(valid_target(), snap_no_ret)["status"], "drifted")

    def test_gateway_dedicated_user_pool_worker_overlap_taint_and_flex_gateway_coverage(self):
        # 1. External gateway on AKS system pool must fail.
        snap_sys_gw = healthy_snapshot()
        snap_sys_gw["nodes"]["aks"][1]["labels"]["kubernetes.azure.com/mode"] = "system"
        probe_sys = flex.evaluate_probe_environment(valid_target(), snap_sys_gw)
        self.assertEqual(probe_sys["status"], "failed")
        unb_chk = next(c for c in probe_sys["checks"] if c["check"] == "unbounded-underlay")
        self.assertIn("external-gateway-must-use-dedicated-user-pool", unb_chk["reason"])

        # 2. Flex worker also matching Internal GatewayPool selector must fail.
        snap_ov = healthy_snapshot()
        snap_ov["nodes"]["flex"][0]["labels"]["node-restriction.kubernetes.io/unbounded-gateway-pool"] = "flex-gw-site-a"
        probe_ov = flex.evaluate_probe_environment(valid_target(), snap_ov)
        self.assertEqual(probe_ov["status"], "failed")
        unb_ov = next(c for c in probe_ov["checks"] if c["check"] == "unbounded-underlay")
        self.assertIn("worker-gateway-node-overlap:flex-site-a-01", unb_ov["reason"])

        # 3. Dedicated Flex gateway lacking NoSchedule taint must fail.
        snap_untaint = healthy_snapshot()
        snap_untaint["nodes"]["flexGateways"][0]["taints"] = []
        probe_ut = flex.evaluate_probe_environment(valid_target(), snap_untaint)
        self.assertEqual(probe_ut["status"], "failed")
        unb_ut = next(c for c in probe_ut["checks"] if c["check"] == "unbounded-underlay")
        self.assertIn("missing-gateway-noschedule-taint", unb_ut["reason"])

        # 4. Missing Cilium Pod or drifted AKSFlexNode version on flex-gw-a-01 must fail / drift.
        snap_gw_drift = healthy_snapshot()
        snap_gw_drift["versions"]["aksFlexNodeByNode"]["flex-gw-a-01"] = "0.3.9"
        del snap_gw_drift["versions"]["ciliumRunningPods"]["cilium-flex-gw-0"]
        probe_gd = flex.evaluate_probe_environment(valid_target(), snap_gw_drift)
        status_gd = flex.evaluate_status(valid_target(), snap_gw_drift)
        self.assertEqual(probe_gd["status"], "failed")
        self.assertTrue(status_gd["versionDrift"]["aksFlexNodeDrifted"])
        self.assertIn("flex-gw-a-01", status_gd["ownership"]["missingCiliumNodes"])

    def test_per_node_bpf_coexistence_coverage_and_summary_conflict_rejected(self):
        # 1. Summary cannot backfill a newly joined worker that lacks per-node BPF measurements.
        snap_missing = healthy_snapshot()
        snap_missing["cilium"]["bpfCoexistence"] = {
            "unboundedEncapIntact": True,
            "ciliumAttachedToTunnelDevices": False,
            "nodeDotOneReservedHost": True,
        }
        del snap_missing["flexHostReadiness"][1]["unboundedEncapIntact"]
        probe_m = flex.evaluate_probe_environment(valid_target(), snap_missing)
        status_m = flex.evaluate_status(valid_target(), snap_missing)
        self.assertEqual(probe_m["status"], "blocked")
        self.assertEqual(status_m["status"], "drifted")

        # 2. Per-node BPF passing while cluster summary reports tunnel attachment must fail.
        snap_conflict = healthy_snapshot()
        snap_conflict["cilium"]["bpfCoexistence"] = {
            "unboundedEncapIntact": True,
            "ciliumAttachedToTunnelDevices": True,
            "nodeDotOneReservedHost": True,
        }
        probe_c = flex.evaluate_probe_environment(valid_target(), snap_conflict)
        status_c = flex.evaluate_status(valid_target(), snap_conflict)
        self.assertEqual(probe_c["status"], "failed")
        self.assertEqual(status_c["status"], "drifted")

    def test_service_proxy_pod_gaps_overlaps_and_stage2_unbounded_gate(self):
        # 1. kube-proxy restricted to system node (missing aks-extgw1-*) fails.
        snap_gap = healthy_snapshot()
        snap_gap["cniOwnership"]["kubeProxyReadyNodes"] = ["aks-system-0"]
        snap_gap["cniOwnership"]["kubeProxyScheduledNodes"] = ["aks-system-0"]
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_gap)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_gap)["status"], "drifted")

        # 2. Flex node running both proxies fails.
        snap_both = healthy_snapshot()
        snap_both["cniOwnership"]["kubeProxyScheduledNodes"].append("flex-site-a-01")
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_both)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_both)["status"], "drifted")

        # 3. Stage 2 gate blocks before allocation on unready Unbounded workloads, disabled manageSameSitePodRoutes, or tunnel/masquerade/MTU Cilium ConfigMap.
        for kwargs, expected_reason in (
            ({"unbounded_ctrl_ready": False}, "unbounded-net-controller-not-ready"),
            ({"unbounded_node_ready_count": 2}, "unbounded-net-node-not-ready-on-all-nodes"),
            ({"unbounded_manage_same_site_routes": False}, "unbounded-manage-same-site-pod-routes-must-be-true"),
            ({"site_tunnel_protocol": "GENEVE"}, "unbounded-sites-wireguard-tunnel-protocol-required"),
            ({"cilium_routing_mode": "tunnel"}, "cilium-routing-mode-must-be-native"),
            ({"cilium_native_routing_cidr": "10.83.0.0/17"}, "cilium-ipv4-native-routing-cidr-invalid-or-missing"),
            ({"cilium_ipv4_masquerade": "true"}, "cilium-ipv4-masquerade-must-be-false"),
            ({"cilium_mtu": "1500"}, "cilium-mtu-exceeds-1420-or-invalid"),
            ({"cilium_enable_ipsec": "true"}, "cilium-encryption-must-be-disabled-with-unbounded-underlay"),
        ):
            with self.subTest(**kwargs):
                runner_g, timeouts_g, _ = _make_healthy_live_runner(**kwargs)
                res_g = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    runner=runner_g,
                    poll_interval=0.0,
                )
                self.assertEqual(res_g["status"], "failed")
                self.assertEqual(runner_g._test_allocations, [])
                self.assertEqual([m for m, _ in timeouts_g], ["preflight"])
                self.assertTrue(
                    any(expected_reason in f for f in res_g["delegatedReceiptFailures"]),
                    res_g["delegatedReceiptFailures"],
                )

    def test_round2_external_gateway_bpf_published_status_sitepeering_enabled_default_and_flex_versions(self):
        # 1. AKS External GatewayPool nodes (aks-extgw1-0/1) are included in required BPF coverage.
        for ext_gw in ("aks-extgw1-0", "aks-extgw1-1"):
            with self.subTest(ext_gw_bpf_fail=ext_gw):
                snap = healthy_snapshot()
                host = dict(
                    snap["flexHostReadiness"][0],
                    node=ext_gw,
                    unboundedEncapIntact=False,
                    ciliumAttachedToTunnelDevices=True,
                    nodeDotOneReservedHost=False,
                )
                snap["flexHostReadiness"].append(host)
                self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap)["status"], "failed")
                self.assertEqual(flex.evaluate_status(valid_target(), snap)["status"], "drifted")

            with self.subTest(ext_gw_bpf_missing=ext_gw):
                snap_miss = healthy_snapshot()
                del snap_miss["cilium"]["bpfCoexistence"]["nodes"][ext_gw]
                self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_miss)["status"], "blocked")
                self.assertEqual(flex.evaluate_status(valid_target(), snap_miss)["status"], "drifted")

        # 2. Replacement gateway Ready with public IP before GatewayPool.status.nodes publishes it is not counted.
        runner_unpub, _, _ = _make_healthy_live_runner(extgw_published_nodes=["aks-extgw1-0"])
        snap_unpub = flex.collect_live_snapshot(valid_target(), runner_unpub, measurements=_synthetic_live_measurements())
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_unpub)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_unpub)["status"], "drifted")

        # 3. Omitted spec.enabled on SiteGatewayPoolAssignment defaults to True (both valid and competing assignments).
        runner_def_en, _, _ = _make_healthy_live_runner(omit_assignment_enabled=True)
        snap_def_en = flex.collect_live_snapshot(valid_target(), runner_def_en, measurements=_synthetic_live_measurements())
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_def_en)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_def_en)["status"], "healthy")

        # 4. Enabled SitePeering between qualified AKS and Flex Sites fails; disabled or unrelated SitePeering passes.
        runner_sp_on, _, _ = _make_healthy_live_runner(
            site_peerings_items=[{"metadata": {"name": "aks-flex-mesh"}, "spec": {"sites": ["cluster", "flex-site-a"]}}]
        )
        snap_sp_on = flex.collect_live_snapshot(valid_target(), runner_sp_on, measurements=_synthetic_live_measurements())
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_sp_on)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_sp_on)["status"], "drifted")

        for allowed_sp in (
            {"metadata": {"name": "disabled-mesh"}, "spec": {"enabled": False, "sites": ["cluster", "flex-site-a"]}},
            {"metadata": {"name": "unrelated-mesh"}, "spec": {"sites": ["aux-site-1", "aux-site-2"]}},
        ):
            with self.subTest(allowed_sp=allowed_sp["metadata"]["name"]):
                runner_sp_ok, _, _ = _make_healthy_live_runner(site_peerings_items=[allowed_sp])
                snap_sp_ok = flex.collect_live_snapshot(
                    valid_target(), runner_sp_ok, measurements=_synthetic_live_measurements()
                )
                self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_sp_ok)["status"], "passed")
                self.assertEqual(flex.evaluate_status(valid_target(), snap_sp_ok)["status"], "healthy")

        # 5. Nodes lacking version labels derive healthy aksFlexNode summary when measurements supply pinned versions.
        runner_nolbl, _, _ = _make_healthy_live_runner(omit_flex_version_labels=True)
        meas_vers = _synthetic_live_measurements()
        meas_vers["versions"] = {
            "aksFlexNodeByNode": {"flex-gw-a-01": "0.4.0", "flex-site-a-01": "0.4.0"},
        }
        snap_nolbl = flex.collect_live_snapshot(valid_target(), runner_nolbl, measurements=meas_vers)
        status_nolbl = flex.evaluate_status(valid_target(), snap_nolbl)
        self.assertEqual(status_nolbl["status"], "healthy", status_nolbl["findings"])
        self.assertEqual(status_nolbl["versionDrift"]["aksFlexNode"], "0.4.0")
        self.assertFalse(status_nolbl["versionDrift"]["aksFlexNodeDrifted"])

    def test_round3_published_external_ips_internal_gateway_site_match_and_noexecute_operator_tolerations(self):
        # 1. GatewayPool.status.nodes[].externalIPs satisfies External gateway HA even when Node.status.addresses has no ExternalIP.
        runner_pub_ep, _, _ = _make_healthy_live_runner(
            extgw_node_has_external_ip=False,
            extgw_published_external_ips={
                "aks-extgw1-0": ["198.51.100.50"],
                "aks-extgw1-1": ["198.51.100.51"],
            },
        )
        snap_pub_ep = flex.collect_live_snapshot(valid_target(), runner_pub_ep, measurements=_synthetic_live_measurements())
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_pub_ep)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_pub_ep)["status"], "healthy")

        # Without either Node ExternalIP or GatewayPool.status.nodes[].externalIPs, External HA fails.
        runner_no_ep, _, _ = _make_healthy_live_runner(extgw_node_has_external_ip=False)
        snap_no_ep = flex.collect_live_snapshot(valid_target(), runner_no_ep, measurements=_synthetic_live_measurements())
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_no_ep)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_no_ep)["status"], "drifted")

        # 2. Swapping Internal gateway selectors across isolated Flex Sites fails underlay check.
        snap_swapped = healthy_snapshot()
        snap_swapped["unbounded"]["sites"].append({
            "name": "flex-site-b",
            "manageCniPlugin": False,
            "assignmentEnabled": True,
            "nodeCidrs": ["10.82.2.0/24"],
            "podCidrs": ["10.83.192.0/18"],
            "localCidrs": ["10.82.2.6/32"],
        })
        snap_swapped["unbounded"]["gatewayPools"].append({
            "name": "flex-gw-site-b",
            "type": "Internal",
            "tunnelProtocol": "WireGuard",
            "healthCheckEnabled": True,
            "nodeSelector": {"node-restriction.kubernetes.io/unbounded-gateway-pool": "flex-gw-site-b"},
            "routedCidrs": ["10.82.2.6/32"],
            "matchedNodes": ["flex-gw-b-01"],
            "publishedNodes": ["flex-gw-b-01"],
            "readyNodeCount": 1,
            "readyPublicIPNodeCount": 0,
        })
        snap_swapped["unbounded"]["siteGatewayPoolAssignments"].append({
            "name": "flex-site-b-flex-gw",
            "enabled": True,
            "sites": ["flex-site-b"],
            "gatewayPools": ["flex-gw-site-b"],
            "tunnelProtocol": "WireGuard",
        })
        snap_swapped["unbounded"]["gatewayPoolPeerings"].append({
            "name": "extgw1-flex-gw-site-b",
            "enabled": True,
            "gatewayPools": ["extgw1", "flex-gw-site-b"],
            "tunnelProtocol": "WireGuard",
            "healthCheckEnabled": True,
        })
        # flex-gw-a-01 actually sits on flex-site-b's LAN (10.82.2.4) while selected by flex-gw-site-a!
        snap_swapped["nodes"]["flexGateways"][0]["internalIPs"] = ["10.82.2.4"]
        snap_swapped["nodes"]["flexGateways"][0]["podCIDR"] = "10.83.192.0/24"
        snap_swapped["nodes"]["flexGateways"].append({
            "name": "flex-gw-b-01",
            "labels": {
                "kubernetes.io/os": "linux",
                "node-restriction.kubernetes.io/unbounded-gateway-pool": "flex-gw-site-b",
                "aks-flex-node.azure.com/version": "0.4.0",
            },
            "taints": [{"key": "net.unbounded-cloud.io/gateway-node", "value": "true", "effect": "NoSchedule"}],
            "providerID": "",
            "podCIDR": "10.83.128.0/24",
            "ready": True,
            "internalIPs": ["10.82.1.4"],
            "externalIPs": [],
        })
        probe_swap = flex.evaluate_probe_environment(valid_target(), snap_swapped)
        status_swap = flex.evaluate_status(valid_target(), snap_swapped)
        self.assertEqual(probe_swap["status"], "failed")
        self.assertEqual(status_swap["status"], "drifted")
        self.assertIn("gateway-node-site-mismatch", status_swap["unboundedGatewayHA"]["reason"])

        # 3. Effectless Exists toleration on not-ready or unreachable (indefinite NoExecute) fails cilium-coexistence.
        for bad_tol in (
            {"key": "node.kubernetes.io/not-ready", "operator": "Exists"},
            {"key": "node.kubernetes.io/unreachable", "operator": "Exists", "effect": "NoExecute"},
        ):
            with self.subTest(bad_tol=bad_tol):
                snap_noexec = healthy_snapshot()
                snap_noexec["cilium"]["operatorTolerations"] = [
                    {"key": "CriticalAddonsOnly", "operator": "Exists"},
                    {"key": "node.kubernetes.io/not-ready", "operator": "Exists", "effect": "NoSchedule"},
                    {"key": "node.kubernetes.io/unreachable", "operator": "Exists", "effect": "NoSchedule"},
                    {"key": "node.cilium.io/agent-not-ready", "operator": "Exists"},
                    bad_tol,
                ]
                probe_nx = flex.evaluate_probe_environment(valid_target(), snap_noexec)
                self.assertEqual(probe_nx["status"], "failed")
                cil_nx = next(c for c in probe_nx["checks"] if c["check"] == "cilium-coexistence")
                self.assertIn("cilium-operator-indefinite-noexecute-toleration", cil_nx["reason"])

    def test_single_encapsulation_manage_same_site_routes_site_wireguard_and_vxlan_interface_checks(self):
        # 1. unbounded-net-config parser handles YAML comments, JSON, flat keys, omitted defaults, and invalid values.
        self.assertIs(
            flex._parse_unbounded_manage_same_site_pod_routes(
                {"data": {"config.yaml": "controller:\n  manageSameSitePodRoutes: false\nnode:\n  # comment\n  manageSameSitePodRoutes: true # active\n"}}
            ),
            True,
        )
        self.assertIs(
            flex._parse_unbounded_manage_same_site_pod_routes(
                {"data": {"config.yaml": '{"node": {"manageSameSitePodRoutes": true}}'}}
            ),
            True,
        )
        self.assertIs(
            flex._parse_unbounded_manage_same_site_pod_routes(
                {"data": {"config.yaml": "controller:\n  logLevel: info\n", "manageSameSitePodRoutes": "true", "node.manageSameSitePodRoutes": "true"}}
            ),
            False,
        )
        self.assertEqual(
            flex._parse_unbounded_manage_same_site_pod_routes(
                {"data": {"config.yaml": "node:\n  manageSameSitePodRoutes: maybe\n"}}
            ),
            "invalid",
        )
        self.assertIsNone(flex._parse_unbounded_manage_same_site_pod_routes({}))

        # 2. Live collection fails closed when manageSameSitePodRoutes is false/missing or Site lacks tunnelProtocol: WireGuard.
        for runner_kwargs, expected_sub in (
            ({"unbounded_manage_same_site_routes": False}, "unbounded-manage-same-site-pod-routes-must-be-true:False"),
            ({"unbounded_manage_same_site_routes": None}, "unbounded-manage-same-site-pod-routes-must-be-true:missing"),
            ({"site_tunnel_protocol": None}, "site/cluster:wireguard-tunnel-protocol-required"),
            ({"site_tunnel_protocol": "GENEVE"}, "site/cluster:wireguard-tunnel-protocol-required"),
        ):
            with self.subTest(**runner_kwargs):
                runner_bad, _, _ = _make_healthy_live_runner(**runner_kwargs)
                snap_bad = flex.collect_live_snapshot(
                    valid_target(), runner_bad, measurements=_synthetic_live_measurements()
                )
                probe_bad = flex.evaluate_probe_environment(valid_target(), snap_bad)
                status_bad = flex.evaluate_status(valid_target(), snap_bad)
                self.assertEqual(probe_bad["status"], "failed")
                self.assertEqual(status_bad["status"], "drifted")
                unb_chk = next(c for c in probe_bad["checks"] if c["check"] == "unbounded-underlay")
                self.assertIn(expected_sub, unb_chk["reason"])

        # 3. Unexpected cilium_vxlan double-encapsulation interface fails closed; lowered MTU <= 1420 passes probe but flags drift in status.
        snap_vxlan = healthy_snapshot()
        snap_vxlan["flexHostReadiness"][0]["ciliumVxlanPresent"] = True
        probe_vx = flex.evaluate_probe_environment(valid_target(), snap_vxlan)
        status_vx = flex.evaluate_status(valid_target(), snap_vxlan)
        self.assertEqual(probe_vx["status"], "failed")
        self.assertEqual(status_vx["status"], "drifted")
        self.assertIn(
            "flex-gw-a-01:unexpected-cilium-vxlan-interface",
            next(c for c in probe_vx["checks"] if c["check"] == "cilium-coexistence")["reason"],
        )

        snap_lower_mtu = healthy_snapshot(path_mtu=1500)
        snap_lower_mtu["cilium"]["mtu"] = 1380
        probe_low = flex.evaluate_probe_environment(valid_target(), snap_lower_mtu)
        status_low = flex.evaluate_status(valid_target(), snap_lower_mtu)
        self.assertEqual(probe_low["status"], "passed", probe_low)
        self.assertEqual(probe_low["recommendedCiliumMTU"], 1420)
        self.assertEqual(status_low["status"], "drifted")
        self.assertTrue(any(f["reason"] == "cilium-mtu-drifted-from-recommended-inner-mtu" for f in status_low["findings"]))

        # On a 1420-byte WAN path, 1420 Pod MTU fails (exceeds 1340 WireGuard inner MTU),
        # whereas 1340 passes preflight, recommends 1340, and reports zero drift in status.
        snap_wan_1420_too_high = healthy_snapshot(path_mtu=1420)
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_wan_1420_too_high)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_wan_1420_too_high)["status"], "drifted")

        snap_wan_1420_safe = healthy_snapshot(path_mtu=1420)
        snap_wan_1420_safe["cilium"]["mtu"] = 1340
        probe_1340 = flex.evaluate_probe_environment(valid_target(), snap_wan_1420_safe)
        status_1340 = flex.evaluate_status(valid_target(), snap_wan_1420_safe)
        self.assertEqual(probe_1340["status"], "passed", probe_1340)
        self.assertEqual(probe_1340["recommendedCiliumMTU"], 1340)
        self.assertEqual(status_1340["status"], "healthy", status_1340["findings"])

    def test_round4_lan_only_or_unreachable_standby_endpoint_and_serving_member_site_checks(self):
        # 1. Standby gateway advertising only a LAN address (10.81.1.6) never counts toward >= 2 public gateways,
        #    even when Node.status.addresses has ExternalIP or has none.
        for has_node_ext_ip in (False, True):
            with self.subTest(lan_standby_has_node_ext_ip=has_node_ext_ip):
                runner_lan, _, _ = _make_healthy_live_runner(
                    extgw_node_has_external_ip=has_node_ext_ip,
                    extgw_published_external_ips={
                        "aks-extgw1-0": ["198.51.100.50"],
                        "aks-extgw1-1": ["10.81.1.6"],
                    },
                )
                snap_lan = flex.collect_live_snapshot(
                    valid_target(), runner_lan, measurements=_synthetic_live_measurements()
                )
                probe_lan = flex.evaluate_probe_environment(valid_target(), snap_lan)
                status_lan = flex.evaluate_status(valid_target(), snap_lan)
                self.assertEqual(probe_lan["status"], "failed")
                self.assertEqual(status_lan["status"], "drifted")
                self.assertFalse(status_lan["unboundedGatewayHA"]["compliant"])
                self.assertIn(
                    "external-gateway-advertises-lan-only-endpoint:aks-extgw1-1",
                    status_lan["unboundedGatewayHA"]["reason"],
                )

        # 2. Standby gateway with a public published endpoint (no Node ExternalIP) fails both preflight and status
        #    if its primary selected endpoint is unreachable, probed on a secondary unused IP, or probed on an unpeered port,
        #    while passing when probed on the source peering gateway's assigned port (51822) and primary IPv4 address.
        runner_pub_ep, _, _ = _make_healthy_live_runner(
            extgw_node_has_external_ip=False,
            extgw_published_external_ips={
                "aks-extgw1-0": ["198.51.100.50"],
                "aks-extgw1-1": ["203.0.113.77:51825", "203.0.113.88:51825"],
            },
        )
        for bad_standby_obs in (
            {"sourceSite": "flex-site-a", "peerRole": "peering", "sourcePeer": "flex-gw-a-01", "node": "aks-extgw1-1", "endpoint": "203.0.113.77:51822", "reachable": False},
            {"sourceSite": "flex-site-a", "peerRole": "peering", "sourcePeer": "flex-gw-a-01", "node": "aks-extgw1-1", "endpoint": "198.51.100.51:51822", "reachable": True},
            {"sourceSite": "flex-site-a", "peerRole": "peering", "sourcePeer": "flex-gw-a-01", "node": "aks-extgw1-1", "endpoint": "203.0.113.88:51822", "reachable": True},
            {"sourceSite": "flex-site-a", "peerRole": "peering", "sourcePeer": "flex-gw-a-01", "node": "aks-extgw1-1", "endpoint": "203.0.113.77:51830", "reachable": True},
            {"sourceSite": "other-site", "peerRole": "peering", "sourcePeer": "flex-gw-a-01", "node": "aks-extgw1-1", "endpoint": "203.0.113.77:51822", "reachable": True},
        ):
            with self.subTest(bad_standby_obs=bad_standby_obs):
                meas_bad = _synthetic_live_measurements()
                meas_bad["firewall"]["flex-to-aks-unbounded-wireguard"]["legs"][1] = bad_standby_obs
                snap_bad_ep = flex.collect_live_snapshot(valid_target(), runner_pub_ep, measurements=meas_bad)
                probe_bad_ep = flex.evaluate_probe_environment(valid_target(), snap_bad_ep)
                status_bad_ep = flex.evaluate_status(valid_target(), snap_bad_ep)
                self.assertEqual(probe_bad_ep["status"], "failed")
                self.assertEqual(status_bad_ep["status"], "drifted")
                self.assertFalse(status_bad_ep["unboundedGatewayHA"]["compliant"])
                self.assertIn(
                    "external-gateway-selected-endpoint-unreachable:aks-extgw1-1",
                    status_bad_ep["unboundedGatewayHA"]["reason"],
                )

        meas_good = _synthetic_live_measurements()
        meas_good["firewall"]["flex-to-aks-unbounded-wireguard"]["legs"][1] = {
            "sourceSite": "flex-site-a",
            "peerRole": "peering",
            "sourcePeer": "flex-gw-a-01",
            "node": "aks-extgw1-1",
            "endpoint": "203.0.113.77:51822",
            "reachable": True,
        }
        snap_good_ep = flex.collect_live_snapshot(valid_target(), runner_pub_ep, measurements=meas_good)
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_good_ep)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_good_ep)["status"], "healthy")

        # 3. Site A node matching both Pool A and Pool B selectors while serving ONLY Pool A must NOT fail Pool B
        #    when Pool B has its own healthy Site B serving member; taint/worker-overlap still cover all selector matches,
        #    and a mismatched peer-advertised Site on Pool B's serving member fails closed.
        snap_multi = healthy_snapshot()
        snap_multi["networks"]["flexNodeCIDRs"].append("10.82.2.0/24")
        snap_multi["unbounded"]["sites"].append({
            "name": "flex-site-b",
            "manageCniPlugin": False,
            "tunnelProtocol": "WireGuard",
            "assignmentEnabled": True,
            "nodeCidrs": ["10.82.2.0/24"],
            "podCidrs": ["10.83.192.0/18"],
            "localCidrs": ["10.82.2.6/32"],
        })
        # flex-gw-a-01 carries a shared selector label that also matches flex-gw-site-b's selector,
        # but flex-gw-site-b's serving publishedNodes contains ONLY flex-gw-b-01.
        snap_multi["nodes"]["flexGateways"][0]["labels"]["node-restriction.kubernetes.io/gw-shared"] = "true"
        snap_multi["nodes"]["flexGateways"].append({
            "name": "flex-gw-b-01",
            "labels": {
                "kubernetes.io/os": "linux",
                "node-restriction.kubernetes.io/gw-shared": "true",
                "aks-flex-node.azure.com/version": "0.4.0",
                "unbounded-cloud.io/site": "flex-site-b",
            },
            "taints": [{"key": "net.unbounded-cloud.io/gateway-node", "value": "true", "effect": "NoSchedule"}],
            "providerID": "",
            "podCIDR": "10.83.192.0/24",
            "podAddresses": [],
            "routerAddresses": ["10.83.192.1"],
            "ready": True,
            "internalIPs": ["10.82.2.4"],
            "externalIPs": [],
        })
        snap_multi["versions"]["aksFlexNodeByNode"]["flex-gw-b-01"] = "0.4.0"
        snap_multi["versions"]["unboundedRunningPods"]["unbounded-net-node-flex-gw-b"] = {
            "node": "flex-gw-b-01",
            "ready": True,
            "version": "0.27.0",
        }
        snap_multi["versions"]["ciliumRunningPods"]["cilium-flex-gw-b"] = {
            "node": "flex-gw-b-01",
            "ready": True,
            "version": "1.20.5",
        }
        snap_multi["cniOwnership"]["unboundedKubeProxyReadyNodes"].append("flex-gw-b-01")
        snap_multi["cniOwnership"]["unboundedKubeProxyScheduledNodes"].append("flex-gw-b-01")
        snap_multi["flexHostReadiness"].append({
            "node": "flex-gw-b-01",
            "kernelVersion": "7.0.0-1020-azure",
            "kernelModules": {mod: True for mod in flex.REQUIRED_KERNEL_MODULES},
            "iptablesMode": "nft",
            "iptablesNftNetAdminOnly": True,
            "unboundedEncapIntact": True,
            "ciliumAttachedToTunnelDevices": False,
            "nodeDotOneReservedHost": True,
            "ciliumVxlanPresent": False,
        })
        snap_multi["unbounded"]["gatewayPools"].append({
            "name": "flex-gw-site-b",
            "type": "Internal",
            "tunnelProtocol": "WireGuard",
            "healthCheckEnabled": True,
            "nodeSelector": {"node-restriction.kubernetes.io/gw-shared": "true"},
            "routedCidrs": ["10.82.2.6/32"],
            "matchedNodes": ["flex-gw-a-01", "flex-gw-b-01"],
            "publishedNodes": ["flex-gw-b-01"],
            "publishedPorts": {"flex-gw-b-01": 51823},
            "publishedNodeSites": {"flex-gw-b-01": "flex-site-b"},
            "readyNodeCount": 1,
            "readyPublicIPNodeCount": 0,
        })
        snap_multi["firewall"]["flex-internal-unbounded-wireguard"]["gatewayPorts"]["flex-gw-b-01"] = {
            "endpoint": "10.82.2.4:51823",
            "reachable": True,
            "returnReachable": True,
        }
        snap_multi["firewall"]["unbounded-tunnel-healthcheck"]["sessions"].extend([
            {"role": "peering", "source": "flex-gw-b-01", "peer": "aks-extgw1-0", "port": 9997, "reachable": True, "returnReachable": True},
            {"role": "peering", "source": "flex-gw-b-01", "peer": "aks-extgw1-1", "port": 9997, "reachable": True, "returnReachable": True},
        ])
        snap_multi["firewall"]["flex-to-aks-unbounded-wireguard"]["legs"].extend([
            {
                "sourceSite": "flex-site-b",
                "peerRole": "peering",
                "sourcePeer": "flex-gw-b-01",
                "node": "aks-extgw1-0",
                "endpoint": "198.51.100.50:51823",
                "reachable": True,
            },
            {
                "sourceSite": "flex-site-b",
                "peerRole": "peering",
                "sourcePeer": "flex-gw-b-01",
                "node": "aks-extgw1-1",
                "endpoint": "198.51.100.51:51823",
                "reachable": True,
            },
        ])
        snap_multi["unbounded"]["siteGatewayPoolAssignments"].append({
            "name": "flex-site-b-flex-gw",
            "enabled": True,
            "sites": ["flex-site-b"],
            "gatewayPools": ["flex-gw-site-b"],
            "tunnelProtocol": "WireGuard",
        })
        snap_multi["unbounded"]["gatewayPoolPeerings"].append({
            "name": "extgw1-flex-gw-site-b",
            "enabled": True,
            "gatewayPools": ["extgw1", "flex-gw-site-b"],
            "tunnelProtocol": "WireGuard",
            "healthCheckEnabled": True,
        })
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_multi)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_multi)["status"], "healthy")

        # When flex-site-b adds a worker (2 nodes in flex-site-b), flex-intra-site-wireguard-mesh must cover flex-site-b too:
        snap_multi_pop = copy.deepcopy(snap_multi)
        snap_multi_pop["nodes"]["flex"].append(
            dict(
                copy.deepcopy(snap_multi_pop["nodes"]["flex"][0]),
                name="flex-site-b-01",
                podCIDR="10.83.193.0/24",
                internalIPs=["10.82.2.10"],
            )
        )
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_multi_pop)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_multi_pop)["status"], "drifted")

        # Peer-advertised Site mismatch on serving member fails closed:
        snap_adv_mismatch = copy.deepcopy(snap_multi)
        snap_adv_mismatch["unbounded"]["gatewayPools"][-1]["publishedNodeSites"] = {"flex-gw-b-01": "flex-site-a"}
        probe_adv = flex.evaluate_probe_environment(valid_target(), snap_adv_mismatch)
        status_adv = flex.evaluate_status(valid_target(), snap_adv_mismatch)
        self.assertEqual(probe_adv["status"], "failed")
        self.assertEqual(status_adv["status"], "drifted")
        self.assertIn("gateway-member-advertised-site-mismatch", status_adv["unboundedGatewayHA"]["reason"])

        # Taint check still applies to non-serving selector matches:
        snap_untainted_match = copy.deepcopy(snap_multi)
        snap_untainted_match["nodes"]["flexGateways"][0]["taints"] = []
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_untainted_match)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_untainted_match)["status"], "drifted")

    def test_compact_128_node_mesh_coverage_and_per_site_healthcheck_settings(self):
        # 1. A Site with 128 ordinary AKS nodes (8,128+ mesh pairs) fits well within MAX_DOCUMENT_BYTES (512 KiB)
        #    using sameSiteMesh peerBitmapHex while preserving exact per-pair coverage.
        snap_128 = healthy_snapshot()
        base_aks_node = copy.deepcopy(snap_128["nodes"]["aks"][0])
        for idx in range(1, 128):
            nd_name = f"aks-ord-{idx:03d}"
            oct2 = 10 + (idx // 200)
            oct3 = 10 + (idx % 200)
            pod_oct3 = 10 + (idx // 2)
            pod_oct4 = (idx % 2) * 128
            snap_128["nodes"]["aks"].append({
                **copy.deepcopy(base_aks_node),
                "name": nd_name,
                "podCIDR": f"10.83.{pod_oct3}.{pod_oct4}/25",
                "podAddresses": [],
                "routerAddresses": [f"10.83.{pod_oct3}.{pod_oct4 + 1}"],
                "internalIPs": [f"10.81.{oct2}.{oct3}"],
            })
            snap_128["cilium"]["bpfCoexistence"]["nodes"][nd_name] = {"nodeDotOneReservedHost": True}
            snap_128["versions"]["unboundedRunningPods"][f"unb-{nd_name}"] = {"node": nd_name, "ready": True, "version": "0.27.0"}
            snap_128["versions"]["ciliumRunningPods"][f"cil-{nd_name}"] = {"node": nd_name, "ready": True, "version": "1.20.5"}
            snap_128["cniOwnership"]["kubeProxyReadyNodes"].append(nd_name)
            snap_128["cniOwnership"]["kubeProxyScheduledNodes"].append(nd_name)

        cluster_nodes = sorted(n["name"] for n in snap_128["nodes"]["aks"])
        self.assertGreaterEqual(len(cluster_nodes), 130)  # 128 ordinary + 2 extgw1
        all_cluster_pairs = [
            (cluster_nodes[i], cluster_nodes[j])
            for i in range(len(cluster_nodes))
            for j in range(i + 1, len(cluster_nodes))
        ]
        snap_128["firewall"]["unbounded-tunnel-healthcheck"] = {
            "reachable": True,
            "sessions": [
                s
                for s in snap_128["firewall"]["unbounded-tunnel-healthcheck"]["sessions"]
                if s["role"] != "same-site"
            ],
            "sameSiteMesh": {
                "cluster": flex.encode_same_site_mesh_coverage(cluster_nodes, all_cluster_pairs, port=9997),
                "flex-site-a": flex.encode_same_site_mesh_coverage(
                    ["flex-gw-a-01", "flex-site-a-01"], [("flex-gw-a-01", "flex-site-a-01")], port=9997
                ),
            },
        }
        raw_128 = json.dumps(snap_128)
        self.assertLess(len(raw_128.encode("utf-8")), flex.MAX_DOCUMENT_BYTES)
        parsed_128 = flex.load_json_document(raw_128)
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), parsed_128)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), parsed_128)["status"], "healthy")

        # Flipping a single ordinary-node pair bit to 0 fails both preflight and status:
        incomplete_pairs = [p for p in all_cluster_pairs if p != ("aks-ord-042", "aks-ord-099")]
        snap_128_gap = copy.deepcopy(snap_128)
        snap_128_gap["firewall"]["unbounded-tunnel-healthcheck"]["sameSiteMesh"]["cluster"] = (
            flex.encode_same_site_mesh_coverage(cluster_nodes, incomplete_pairs, port=9997)
        )
        snap_128_gap["firewall"]["unbounded-tunnel-healthcheck"]["sameSiteMesh"]["cluster"]["reachable"] = True
        snap_128_gap["firewall"]["unbounded-tunnel-healthcheck"]["sameSiteMesh"]["cluster"]["returnReachable"] = True
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_128_gap)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_128_gap)["status"], "drifted")

        # 2. Per-Site Site.spec.healthCheckSettings.enabled=false is preserved by live collection and omits ONLY
        #    that Site's ordinary mesh health checks without skipping enabled Sites or waiving gateway checks.
        runner_site_hc_off, _, _ = _make_healthy_live_runner(flex_site_healthcheck_enabled=False)
        meas_site_hc_off = _synthetic_live_measurements()
        meas_site_hc_off["firewall"]["unbounded-tunnel-healthcheck"]["sessions"] = [
            s
            for s in meas_site_hc_off["firewall"]["unbounded-tunnel-healthcheck"]["sessions"]
            if not (s["role"] == "same-site" and s.get("site") == "flex-site-a")
        ]
        snap_site_hc_off = flex.collect_live_snapshot(valid_target(), runner_site_hc_off, measurements=meas_site_hc_off)
        flex_site_rec = next(s for s in snap_site_hc_off["unbounded"]["sites"] if s["name"] == "flex-site-a")
        self.assertFalse(flex_site_rec["healthCheckEnabled"])
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_site_hc_off)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_site_hc_off)["status"], "healthy")

        # Enabled cluster Site still requires same-site replies even if a snapshot sets nodeHealthCheckEnabled=False:
        snap_no_blanket_skip = copy.deepcopy(snap_site_hc_off)
        snap_no_blanket_skip["unbounded"]["nodeHealthCheckEnabled"] = False
        snap_no_blanket_skip["firewall"]["unbounded-tunnel-healthcheck"]["sessions"] = [
            s for s in snap_no_blanket_skip["firewall"]["unbounded-tunnel-healthcheck"]["sessions"] if s["role"] != "same-site"
        ]
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_no_blanket_skip)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_no_blanket_skip)["status"], "drifted")

        # Separate gateway checks (flex-site-a -> flex-gw-a-01) are never waived when Site mesh HC is disabled:
        snap_gw_still_req = copy.deepcopy(snap_site_hc_off)
        snap_gw_still_req["firewall"]["unbounded-tunnel-healthcheck"]["sessions"] = [
            s
            for s in snap_gw_still_req["firewall"]["unbounded-tunnel-healthcheck"]["sessions"]
            if not (s["role"] == "site-to-gateway" and s["source"] == "flex-site-a")
        ]
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_gw_still_req)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_gw_still_req)["status"], "drifted")


class UnboundedNfsStorageAndGatewayIsolationTests(unittest.TestCase):
    """Unbounded-Net external NFS routedCidrs/localCidrs pairing and dedicated Flex gateway separation."""

    def test_routed_cidrs_missing_site_local_cidrs_fails_closed_everywhere(self):
        # 1. Offline snapshot: flex-gw-site-a routes 10.82.1.6/32, but Site/flex-site-a omits localCidrs.
        snap = healthy_snapshot()
        snap["unbounded"]["sites"][1]["localCidrs"] = []
        probe_res = flex.evaluate_probe_environment(valid_target(), snap)
        self.assertEqual(probe_res["status"], "failed")
        nfs_chk = next(c for c in probe_res["checks"] if c["check"] == "unbounded-nfs-storage")
        self.assertEqual(nfs_chk["status"], "failed")
        self.assertIn("external-nfs-routed-cidr-missing-site-local-cidr:flex-site-a:10.82.1.6/32", nfs_chk["reason"])

        status_res = flex.evaluate_status(valid_target(), snap)
        self.assertEqual(status_res["status"], "drifted")
        self.assertFalse(status_res["csiCoverage"]["compliant"])
        self.assertFalse(status_res["csiCoverage"]["unboundedNfsRoutingCompliant"])

        # 2. Live verify-governance stops BEFORE allocating probe Pods/PVCs when localCidrs is missing.
        runner_loop, _, _ = _make_healthy_live_runner(site_local_cidrs_override=[])
        gov_res = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_loop,
            poll_interval=0.0,
        )
        self.assertEqual(gov_res["status"], "failed")
        self.assertTrue(
            any("external-nfs-routed-cidr-missing-site-local-cidr" in r for r in gov_res["delegatedReceiptFailures"]),
            gov_res["delegatedReceiptFailures"],
        )
        self.assertEqual(runner_loop._test_allocations, [])

    def test_external_nfs_server_unrouted_or_dedicated_flex_gateway_sharing_worker_pool_rejected(self):
        # 1. StorageClass pointing to an external NFS IP (10.82.1.99) not covered by routedCidrs + localCidrs fails.
        runner_unrouted, _, _ = _make_healthy_live_runner(
            sc_parameters={
                "server": "10.82.1.99",
                "share": "/srv/nfs/site-a",
                "subDir": "${pv.metadata.name}",
                "onDelete": "delete",
            }
        )
        snap_unrouted = flex.collect_live_snapshot(
            valid_target(), runner_unrouted, measurements=_synthetic_live_measurements()
        )
        probe_unrouted = flex.evaluate_probe_environment(valid_target(), snap_unrouted)
        self.assertEqual(probe_unrouted["status"], "failed")
        chk_unrouted = next(c for c in probe_unrouted["checks"] if c["check"] == "unbounded-nfs-storage")
        self.assertIn(
            "storageclass-external-nfs-server-missing-routed-and-local-cidrs:flex-nfs-site-a:10.82.1.99",
            chk_unrouted["reason"],
        )

        # 2. Flex gateway node carrying a Flex worker pool eligibility label is rejected before Pod/PVC allocation.
        runner_shared_gw, _, _ = _make_healthy_live_runner(
            flex_gw_extra_labels={"node-restriction.kubernetes.io/cetirun-pool": "flex-site-a"}
        )
        meas_shared = _synthetic_live_measurements()
        snap_shared = flex.collect_live_snapshot(valid_target(), runner_shared_gw, measurements=meas_shared)
        probe_shared = flex.evaluate_probe_environment(valid_target(), snap_shared)
        self.assertEqual(probe_shared["status"], "failed")
        chk_shared = next(c for c in probe_shared["checks"] if c["check"] == "unbounded-nfs-storage")
        self.assertIn("flex-gateway-node-shares-worker-pool-label-or-taint:flex-gw-a-01", chk_shared["reason"])

        gov_shared = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_shared_gw,
            poll_interval=0.0,
        )
        self.assertEqual(gov_shared["status"], "failed")
        self.assertTrue(
            any("flex-gateway-node-shares-worker-pool-label-or-taint" in r for r in gov_shared["delegatedReceiptFailures"]),
            gov_shared["delegatedReceiptFailures"],
        )
        self.assertEqual(runner_shared_gw._test_allocations, [])

        # 3. csi-nfs-controller scheduled on Flex worker or Flex gateway stops verify-governance before allocation.
        for bad_node in ("flex-site-a-01", "flex-gw-a-01"):
            with self.subTest(controller_node=bad_node):
                runner_bad_ctrl, _, _ = _make_healthy_live_runner(csi_controller_node_override=bad_node)
                gov_bad_ctrl = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner_bad_ctrl,
                    poll_interval=0.0,
                )
                self.assertEqual(gov_bad_ctrl["status"], "failed")
                self.assertIn("csi-nfs-controller-must-run-on-aks-system-nodes", gov_bad_ctrl["delegatedReceiptFailures"])
                self.assertEqual(runner_bad_ctrl._test_allocations, [])

    def test_unknown_controller_ondelete_and_non_system_controller_replicas_rejected(self):
        # 1. Disagreed controller replicas (delete + retain -> unknown) fail probe-environment and status with reason.
        runner_inconsistent, _, _ = _make_healthy_live_runner(
            nfs_controller_default_on_delete="delete",
            extra_nfs_controller_pods=[
                {
                    "metadata": {"name": "csi-nfs-controller-1"},
                    "spec": {
                        "nodeName": "aks-system-0",
                        "containers": [{
                            "name": "nfs",
                            "image": "registry.k8s.io/sig-storage/nfsplugin:v4.11.0",
                            "args": ["--default-ondelete-policy=retain"],
                        }],
                    },
                    "status": {
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "containerStatuses": [{
                            "name": "nfs",
                            "image": "registry.k8s.io/sig-storage/nfsplugin:v4.11.0",
                            "ready": True,
                        }],
                    },
                }
            ],
        )
        snap_inc = flex.collect_live_snapshot(
            valid_target(), runner_inconsistent, measurements=_synthetic_live_measurements()
        )
        self.assertEqual(snap_inc["csi"]["nfsControllerDefaultOnDelete"], "unknown")
        probe_inc = flex.evaluate_probe_environment(valid_target(), snap_inc)
        status_inc = flex.evaluate_status(valid_target(), snap_inc)
        self.assertEqual(probe_inc["status"], "failed")
        self.assertEqual(status_inc["status"], "drifted")
        nfs_chk_inc = next(c for c in probe_inc["checks"] if c["check"] == "unbounded-nfs-storage")
        self.assertIn("nfs-controller-default-ondelete-inconsistent", nfs_chk_inc["reason"])

        # 2. One Ready system-node controller plus a second replica on aks-extgw1-0 fails before Stage 2 allocation.
        runner_extgw_ctrl, timeouts_ext, _ = _make_healthy_live_runner(
            extra_nfs_controller_pods=[
                {
                    "metadata": {"name": "csi-nfs-controller-extgw"},
                    "spec": {
                        "nodeName": "aks-extgw1-0",
                        "containers": [{
                            "name": "nfs",
                            "image": "registry.k8s.io/sig-storage/nfsplugin:v4.11.0",
                            "args": ["--v=5"],
                        }],
                    },
                    "status": {
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "containerStatuses": [{
                            "name": "nfs",
                            "image": "registry.k8s.io/sig-storage/nfsplugin:v4.11.0",
                            "ready": True,
                        }],
                    },
                }
            ]
        )
        gov_ext = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_extgw_ctrl,
            poll_interval=0.0,
        )
        self.assertEqual(gov_ext["status"], "failed")
        self.assertEqual(runner_extgw_ctrl._test_allocations, [])
        self.assertEqual([m for m, _ in timeouts_ext], ["preflight"])
        self.assertIn("csi-nfs-controller-must-run-on-aks-system-nodes", gov_ext["delegatedReceiptFailures"])

    def test_subdir_uniqueness_mount_options_server_share_and_duplicate_exports_validated(self):
        # 1. Namespace-only subDir, omitted mountOptions, noresvport, empty/hostname server, and missing share all fail.
        for label, kwargs, expected_substr in (
            ("namespace-only-subdir", {"sc_parameters": {"subDir": "${pvc.metadata.namespace}"}}, "subdir"),
            ("omitted-mount-options", {"sc_mount_options": []}, "mount-options-required"),
            ("missing-hard-mount-option", {"sc_mount_options": ["nfsvers=4.1"]}, "nfs-hard-mount-option-required"),
            ("noresvport-mount-option", {"sc_mount_options": ["nfsvers=4.1", "hard", "noresvport"]}, "noresvport"),
            ("empty-server", {"sc_parameters": {"server": ""}}, "nfs-server-required"),
            ("hostname-server", {"sc_parameters": {"server": "nfs.site-a.internal"}}, "ipv4-required"),
            ("missing-share", {"sc_parameters": {"share": None}}, "nfs-share-required-or-invalid"),
        ):
            with self.subTest(case=label):
                runner_bad, _, _ = _make_healthy_live_runner(**kwargs)
                snap_bad = flex.collect_live_snapshot(
                    valid_target(), runner_bad, measurements=_synthetic_live_measurements()
                )
                self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_bad)["status"], "failed")
                self.assertEqual(flex.evaluate_status(valid_target(), snap_bad)["status"], "drifted")
                gov_bad = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner_bad,
                    poll_interval=0.0,
                )
                self.assertEqual(gov_bad["status"], "failed")
                self.assertEqual(runner_bad._test_allocations, [])
                self.assertTrue(
                    any(expected_substr in f for f in gov_bad["delegatedReceiptFailures"]),
                    gov_bad["delegatedReceiptFailures"],
                )

        # 2. Two pools on the same NFS server: sharing the same export fails, distinct exports pass.
        snap_two = healthy_snapshot()
        snap_two["nodes"]["flex"].append({
            "name": "flex-site-a-pool2-01",
            "labels": {
                "kubernetes.io/os": "linux",
                "node-restriction.kubernetes.io/cetirun-pool": "flex-site-a-pool2",
                "aks-flex-node.azure.com/version": "0.4.0",
            },
            "taints": [{"key": "cetirun.microsoft.com/flex", "value": "flex-site-a-pool2", "effect": "NoSchedule"}],
            "providerID": "",
            "podCIDR": "10.83.130.0/24",
            "ready": True,
            "internalIPs": ["10.82.1.12"],
            "externalIPs": [],
        })
        snap_two["csi"]["nfsStorageClasses"].append({
            "name": "flex-nfs-site-a-pool2",
            "reclaimPolicy": "Delete",
            "parameters": {
                "server": "10.82.1.6",
                "share": "/srv/nfs/site-a",  # collides with flex-nfs-site-a
                "subDir": "${pv.metadata.name}",
                "onDelete": "delete",
            },
            "mountOptions": ["nfsvers=4.1", "hard", "timeo=600", "retrans=2"],
        })
        chk_dup = flex.check_unbounded_nfs_routing_and_storage(
            snap_two["unbounded"], snap_two["nodes"], snap_two["csi"], networks=snap_two["networks"]
        )
        self.assertEqual(chk_dup["status"], "failed")
        self.assertIn("duplicate-nfs-export-server-share", chk_dup["reason"])

        snap_two["csi"]["nfsStorageClasses"][1]["parameters"]["share"] = "/srv/nfs/site-a-pool2"
        chk_distinct = flex.check_unbounded_nfs_routing_and_storage(
            snap_two["unbounded"], snap_two["nodes"], snap_two["csi"], networks=snap_two["networks"]
        )
        self.assertEqual(chk_distinct["status"], "passed", chk_distinct)

    def test_per_pool_site_gateway_association_home_sc_inventory_and_non_masquerade_enforced(self):
        # 1. Two healthy Sites: Pool A pointing to Site B's NFS server (10.82.2.6) must fail.
        snap_cross = healthy_snapshot()
        snap_cross["unbounded"]["sites"].append({
            "name": "flex-site-b",
            "manageCniPlugin": False,
            "assignmentEnabled": True,
            "nodeCidrs": ["10.82.2.0/24"],
            "podCidrs": ["10.83.192.0/18"],
            "localCidrs": ["10.82.2.6/32"],
        })
        snap_cross["unbounded"]["gatewayPools"].append({
            "name": "flex-gw-site-b",
            "type": "Internal",
            "tunnelProtocol": "WireGuard",
            "healthCheckEnabled": True,
            "nodeSelector": {"node-restriction.kubernetes.io/unbounded-gateway-pool": "flex-gw-site-b"},
            "routedCidrs": ["10.82.2.6/32"],
            "matchedNodes": ["flex-gw-b-01"],
            "readyNodeCount": 1,
            "readyPublicIPNodeCount": 0,
        })
        snap_cross["unbounded"]["siteGatewayPoolAssignments"].append({
            "name": "flex-site-b-flex-gw",
            "enabled": True,
            "sites": ["flex-site-b"],
            "gatewayPools": ["flex-gw-site-b"],
            "tunnelProtocol": "WireGuard",
        })
        snap_cross["unbounded"]["gatewayPoolPeerings"].append({
            "name": "extgw1-flex-gw-site-b",
            "enabled": True,
            "gatewayPools": ["extgw1", "flex-gw-site-b"],
            "tunnelProtocol": "WireGuard",
            "healthCheckEnabled": True,
        })
        snap_cross["csi"]["nfsStorageClasses"][0]["parameters"]["server"] = "10.82.2.6"
        chk_cross = flex.check_unbounded_nfs_routing_and_storage(
            snap_cross["unbounded"], snap_cross["nodes"], snap_cross["csi"], networks=snap_cross["networks"]
        )
        self.assertEqual(chk_cross["status"], "failed")
        self.assertIn("storageclass-external-nfs-server-missing-routed-and-local-cidrs:flex-nfs-site-a:10.82.2.6", chk_cross["reason"])

        # 2. Deleted or non-NFS HOME StorageClass fails status, while an unrelated Retain NFS class stays healthy.
        snap_deleted = healthy_snapshot()
        snap_deleted["csi"]["nfsStorageClasses"] = []
        snap_deleted["csi"]["storageClasses"] = []
        self.assertEqual(flex.evaluate_status(valid_target(), snap_deleted)["status"], "drifted")

        snap_wrong_prov = healthy_snapshot()
        snap_wrong_prov["csi"]["nfsStorageClasses"] = []
        snap_wrong_prov["csi"]["storageClasses"] = [
            {"name": "flex-nfs-site-a", "provisioner": "disk.csi.azure.com", "reclaimPolicy": "Delete"}
        ]
        status_wp = flex.evaluate_status(valid_target(), snap_wrong_prov)
        self.assertEqual(status_wp["status"], "drifted")
        self.assertTrue(any("home-storageclass-invalid-provisioner" in f["reason"] for f in status_wp["findings"]))

        snap_unrel = healthy_snapshot()
        snap_unrel["csi"]["nfsStorageClasses"].append({
            "name": "analytics-legacy-nfs",
            "provisioner": "nfs.csi.k8s.io",
            "reclaimPolicy": "Retain",
            "parameters": {"server": "10.200.0.10", "share": "/exports/analytics"},
            "mountOptions": [],
        })
        self.assertEqual(flex.evaluate_status(valid_target(), snap_unrel)["status"], "healthy")

        # 3. Stage 2 gate rejects nonMasqueradeCIDRs, non-WireGuard peering, custom RC gateway overlap,
        #    unprotected Internal gateway selector, 0 Ready Internal gateways, and conflicting direct extgw1 assignment.
        for label, kwargs, expected_substr in (
            ("non-masquerade-exempts-nfs", {"site_non_masquerade_cidrs": ["10.82.1.0/24"]}, "nonMasqueradeCIDRs"),
            ("non-wireguard-peering", {"peering_tunnel_protocol": "Geneve"}, "gatewaypoolpeering-wireguard"),
            (
                "gateway-matches-custom-rc-selector",
                {
                    "flex_gw_extra_labels": {"node-restriction.kubernetes.io/custom-flex-rc": "site-a"},
                    "flex_rc_node_selector_override": {"node-restriction.kubernetes.io/custom-flex-rc": "site-a"},
                },
                "flex-gateway-node-shares-worker-pool-label-or-taint:flex-gw-a-01",
            ),
            (
                "unprotected-internal-gw-selector",
                {"flex_gw_node_selector_override": {"unbounded-cloud.io/gateway-pool": "flex-gw-site-a"}},
                "internal-gateway-node-restriction-selector-required",
            ),
            ("zero-ready-internal-gw", {"flex_gw_ready": False}, "internal-gateway-no-ready-nodes"),
            ("conflicting-direct-ext-assignment", {"direct_ext_assignment_on_flex_site": True}, "overlapping-site-gateway-pool-assignment"),
        ):
            with self.subTest(stage2_case=label):
                runner_s2, _, _ = _make_healthy_live_runner(**kwargs)
                gov_s2 = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner_s2,
                    poll_interval=0.0,
                )
                self.assertEqual(gov_s2["status"], "failed")
                self.assertEqual(runner_s2._test_allocations, [])
                self.assertTrue(
                    any(expected_substr in f for f in gov_s2["delegatedReceiptFailures"]),
                    gov_s2["delegatedReceiptFailures"],
                )

    def test_round2_independent_home_sc_enabled_default_assignment_proto_rc_filter_subdir_ro_nonmasq_and_published_gws(self):
        # 1. Missing flex-nfs-site-a is NOT masked by an unrelated NFS class on the same routed server.
        for strip_expected in (False, True):
            with self.subTest(strip_expected=strip_expected):
                snap_missing_home = healthy_snapshot()
                if strip_expected:
                    snap_missing_home["csi"].pop("expectedHomeStorageClassesByPool", None)
                snap_missing_home["csi"]["nfsStorageClasses"] = [
                    {
                        "name": "unrelated-team-nfs",
                        "provisioner": "nfs.csi.k8s.io",
                        "reclaimPolicy": "Delete",
                        "parameters": {
                            "server": "10.82.1.6",
                            "share": "/srv/nfs/unrelated",
                            "subDir": "${pv.metadata.name}",
                            "onDelete": "delete",
                        },
                        "mountOptions": ["nfsvers=4.1", "hard", "timeo=600", "retrans=2"],
                    }
                ]
                snap_missing_home["csi"]["storageClasses"] = copy.deepcopy(snap_missing_home["csi"]["nfsStorageClasses"])
                self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_missing_home)["status"], "failed")
                self.assertEqual(flex.evaluate_status(valid_target(), snap_missing_home)["status"], "drifted")

        # 2. Schema-valid platform.json v2 ConfigMap (top-level pools.<pool>.allowedHomeStorageClasses) sets expectedHomeStorageClassesByPool.
        schema_valid_plat = json.loads((EXAMPLES_DIR / "platform-v2.json.example").read_text(encoding="utf-8"))
        schema_valid_plat["pools"] = {"flex-site-a": schema_valid_plat["pools"]["flex-site-a"]}
        schema_valid_plat["pools"]["flex-site-a"]["allowedHomeStorageClasses"] = ["custom-home-nfs-a"]
        schema_valid_plat["storageClasses"]["custom-home-nfs-a"] = {
            "UID": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "Provisioner": "nfs.csi.k8s.io",
        }
        runner_plat_cm, _, _ = _make_healthy_live_runner(
            cetirun_platform_cm_items=[
                {
                    "metadata": {"name": "cetirun-platform-config"},
                    "data": {"platform.json": json.dumps(schema_valid_plat)},
                }
            ]
        )
        snap_plat_cm = flex.collect_live_snapshot(
            valid_target(), runner_plat_cm, measurements=_synthetic_live_measurements()
        )
        self.assertEqual(
            snap_plat_cm["csi"]["expectedHomeStorageClassesByPool"],
            {"flex-site-a": ["custom-home-nfs-a"]},
        )
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_plat_cm)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_plat_cm)["status"], "drifted")

        # 3. Omitted spec.enabled on assignments and peerings defaults to True in Stage 2 (competing assignment still caught).
        runner_omit_en, _, _ = _make_healthy_live_runner(
            omit_assignment_enabled=True, omit_peering_enabled=True, direct_ext_assignment_on_flex_site=True
        )
        gov_omit_en = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_omit_en,
            poll_interval=0.0,
        )
        self.assertEqual(gov_omit_en["status"], "failed")
        self.assertEqual(runner_omit_en._test_allocations, [])
        self.assertTrue(
            any("overlapping-site-gateway-pool-assignment" in f for f in gov_omit_en["delegatedReceiptFailures"]),
            gov_omit_en["delegatedReceiptFailures"],
        )

        # 4. Omitted assignment tunnelProtocol, whitespace-only subDir, ro, and softerr mountOptions all fail before allocation.
        for label, kwargs, expected_sub in (
            ("omitted-assignment-proto", {"assignment_tunnel_protocol": None}, "sitegatewaypoolassignment-wireguard-required"),
            ("whitespace-only-subdir", {"sc_parameters": {"subDir": "   "}}, "subdir"),
            ("readonly-mount-option", {"sc_mount_options": ["nfsvers=4.1", "hard", "ro"]}, "nfs-readonly-mount-option-unsupported"),
            ("softerr-mount-option", {"sc_mount_options": ["nfsvers=4.1", "hard", "softerr"]}, "nfs-soft-mount-option-unsupported"),
        ):
            with self.subTest(round2_case=label):
                runner_r2, _, _ = _make_healthy_live_runner(**kwargs)
                snap_r2 = flex.collect_live_snapshot(
                    valid_target(), runner_r2, measurements=_synthetic_live_measurements()
                )
                self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_r2)["status"], "failed")
                self.assertEqual(flex.evaluate_status(valid_target(), snap_r2)["status"], "drifted")
                gov_r2 = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner_r2,
                    poll_interval=0.0,
                )
                self.assertEqual(gov_r2["status"], "failed")
                self.assertEqual(runner_r2._test_allocations, [])
                self.assertTrue(
                    any(expected_sub in f for f in gov_r2["delegatedReceiptFailures"]),
                    gov_r2["delegatedReceiptFailures"],
                )

        # 5. Non-Flex RuntimeClass with a protected compliance label matching a gateway does NOT misclassify the gateway as a worker.
        runner_nonflex_rc, _, _ = _make_healthy_live_runner(
            flex_gw_extra_labels={"node-restriction.kubernetes.io/fips-compliant": "true"},
            extra_runtime_classes=[
                {
                    "metadata": {"name": "aks-fips-runc", "uid": "rc-fips-uid"},
                    "handler": "runc",
                    "scheduling": {
                        "nodeSelector": {"node-restriction.kubernetes.io/fips-compliant": "true"},
                        "tolerations": [],
                    },
                }
            ],
        )
        gov_nonflex = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_nonflex_rc,
            poll_interval=0.0,
        )
        self.assertFalse(
            any("shares-worker-pool" in f for f in gov_nonflex.get("delegatedReceiptFailures", [])),
            gov_nonflex.get("delegatedReceiptFailures", []),
        )

        # 6. Routed /24 prefix where nonMasqueradeCIDRs exempts only another host (10.82.1.20/32) still allows HOME server 10.82.1.6.
        runner_other_nm, _, _ = _make_healthy_live_runner(
            flex_gw_routed_cidrs_override=["10.82.1.0/24"],
            site_local_cidrs_override=["10.82.1.0/24"],
            site_non_masquerade_cidrs=["10.82.1.20/32"],
        )
        snap_other_nm = flex.collect_live_snapshot(
            valid_target(), runner_other_nm, measurements=_synthetic_live_measurements()
        )
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_other_nm)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_other_nm)["status"], "healthy")

        # 7. External gateway selector matching an extra system-pool node OR Internal gateway missing publishedNodes fails Stage 2.
        runner_sys_ext, _, _ = _make_healthy_live_runner(
            aks_node_extra_labels={"net.unbounded-cloud.io/gateway": "aks-public"}
        )
        gov_sys_ext = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_sys_ext,
            poll_interval=0.0,
        )
        self.assertEqual(gov_sys_ext["status"], "failed")
        self.assertEqual(runner_sys_ext._test_allocations, [])
        self.assertTrue(
            any("external-gateway-must-use-dedicated-user-pool" in f for f in gov_sys_ext["delegatedReceiptFailures"]),
            gov_sys_ext["delegatedReceiptFailures"],
        )

        runner_unpub_int, _, _ = _make_healthy_live_runner(flex_gw_published_nodes=[])
        gov_unpub_int = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_unpub_int,
            poll_interval=0.0,
        )
        self.assertEqual(gov_unpub_int["status"], "failed")
        self.assertEqual(runner_unpub_int._test_allocations, [])
        self.assertTrue(
            any("internal-gateway-no-ready-nodes" in f for f in gov_unpub_int["delegatedReceiptFailures"]),
            gov_unpub_int["delegatedReceiptFailures"],
        )

    def test_round3_stage2_published_ext_ips_gpn_companions_internal_proto_sitepeering_custom_label_and_delete_secret_override(self):
        # 1. Stage 2 accepts GatewayPool.status.nodes[].externalIPs when Node.status.addresses has only InternalIP.
        runner_pub_ep_s2, _, _ = _make_healthy_live_runner(
            extgw_node_has_external_ip=False,
            extgw_published_external_ips={
                "aks-extgw1-0": ["198.51.100.50"],
                "aks-extgw1-1": ["198.51.100.51"],
            },
        )
        gov_pub_ep = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_pub_ep_s2,
            poll_interval=0.0,
        )
        self.assertFalse(
            any("missing-controller-external-peer" in f for f in gov_pub_ep.get("delegatedReceiptFailures", [])),
            gov_pub_ep.get("delegatedReceiptFailures", []),
        )

        # 2. Missing GatewayPoolNode companion object fails both status and Stage 2 before probe allocation.
        runner_no_gpn, _, _ = _make_healthy_live_runner(
            gateway_pool_nodes_items=[
                {"metadata": {"name": "extgw1-0"}, "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-0"}},
                {"metadata": {"name": "extgw1-1"}, "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-1"}},
                # flex-gw-site-a companion GatewayPoolNode intentionally missing!
            ]
        )
        snap_no_gpn = flex.collect_live_snapshot(
            valid_target(), runner_no_gpn, measurements=_synthetic_live_measurements()
        )
        self.assertEqual(flex.evaluate_status(valid_target(), snap_no_gpn)["status"], "drifted")
        gov_no_gpn = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_no_gpn,
            poll_interval=0.0,
        )
        self.assertEqual(gov_no_gpn["status"], "failed")
        self.assertEqual(runner_no_gpn._test_allocations, [])

        # 3. Omitted Internal GatewayPool tunnelProtocol, enabled participating SitePeering, and provisioner Secret / delete-options overrides block Stage 2.
        for label, kwargs, expected_err in (
            ("omitted-internal-gw-proto", {"internal_gw_tunnel_protocol": None}, "internal-gateway-wireguard-tunnel-protocol-required"),
            (
                "participating-sitepeering",
                {"site_peerings_items": [{"metadata": {"name": "aks-flex-mesh"}, "spec": {"sites": ["cluster", "flex-site-a"]}}]},
                "enabled-site-peering-bypasses-gatewaypool",
            ),
            (
                "provisioner-secret-delete-override",
                {"sc_parameters": {"csi.storage.k8s.io/provisioner-secret-name": "nfs-del-ro", "csi.storage.k8s.io/provisioner-secret-namespace": "kube-system"}},
                "nfs-provisioner-secret-delete-options-unverified",
            ),
            (
                "readonly-param-mountoptions-override",
                {"sc_parameters": {"mountOptions": "nfsvers=4.1,hard,ro"}},
                "nfs-unsupported-storageclass-parameter:mountoptions",
            ),
            (
                "writable-param-mountoptions-rejected",
                {"sc_parameters": {"mountOptions": "nfsvers=4.1,hard"}},
                "nfs-unsupported-storageclass-parameter:mountoptions",
            ),
            (
                "writable-param-deletemountoptions-rejected",
                {"sc_parameters": {"deleteMountOptions": "nfsvers=4.1,hard"}},
                "nfs-unsupported-storageclass-parameter:deletemountoptions",
            ),
        ):
            with self.subTest(round3_stage2=label):
                runner_r3, _, _ = _make_healthy_live_runner(**kwargs)
                gov_r3 = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner_r3,
                    poll_interval=0.0,
                )
                self.assertEqual(gov_r3["status"], "failed")
                self.assertEqual(runner_r3._test_allocations, [])
                self.assertTrue(
                    any(expected_err in f for f in gov_r3["delegatedReceiptFailures"]),
                    gov_r3["delegatedReceiptFailures"],
                )

        # Disabled or unrelated SitePeerings do NOT block Stage 2.
        for ok_sp in (
            {"metadata": {"name": "disabled-sp"}, "spec": {"enabled": False, "sites": ["cluster", "flex-site-a"]}},
            {"metadata": {"name": "unrelated-sp"}, "spec": {"sites": ["aux-1", "aux-2"]}},
        ):
            with self.subTest(allowed_stage2_sp=ok_sp["metadata"]["name"]):
                runner_sp_ok, _, _ = _make_healthy_live_runner(site_peerings_items=[ok_sp])
                gov_sp_ok = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner_sp_ok,
                    poll_interval=0.0,
                )
                self.assertFalse(
                    any("site-peering" in f for f in gov_sp_ok.get("delegatedReceiptFailures", [])),
                    gov_sp_ok.get("delegatedReceiptFailures", []),
                )

        # 4. Custom --flex-label-key where worker label is pool-a and RuntimeClass is rc-a passes probe-environment and status without inventing rc-a pool.
        snap_custom = healthy_snapshot()
        custom_key = "node-restriction.kubernetes.io/custom-pool"
        snap_custom["nodes"]["flex"][0]["labels"] = {
            "kubernetes.io/os": "linux",
            custom_key: "pool-a",
            "aks-flex-node.azure.com/version": "0.4.0",
        }
        snap_custom["nodes"]["flex"][0]["eligibilityLabelKey"] = custom_key
        snap_custom["runtimeClasses"][0]["name"] = "rc-a"
        snap_custom["runtimeClasses"][0]["nodeSelector"] = {custom_key: "pool-a"}
        snap_custom["csi"]["expectedHomeStorageClassesByPool"] = {"pool-a": ["flex-nfs-pool-a"]}
        snap_custom["csi"]["nfsStorageClasses"][0]["name"] = "flex-nfs-pool-a"
        self.assertEqual(
            flex.evaluate_probe_environment(valid_target(), snap_custom, flex_label_key=custom_key)["status"],
            "passed",
        )
        self.assertEqual(
            flex.evaluate_status(valid_target(), snap_custom, flex_label_key=custom_key)["status"],
            "healthy",
        )

    def test_route_advertisement_vs_configured_reporting_and_driver_forwarded_parameters(self):
        # 1. When GatewayPoolNode companions lack route-advertisement status fields, preflight and status
        #    report configuredRoutedCIDRs (never verifiedRoutedCIDRs) with routeAdvertisementVerified=False.
        snap_cfg = healthy_snapshot()
        probe_cfg = flex.evaluate_probe_environment(valid_target(), snap_cfg)
        status_cfg = flex.evaluate_status(valid_target(), snap_cfg)
        self.assertEqual(probe_cfg["status"], "passed")
        nfs_cfg_chk = next(c for c in probe_cfg["checks"] if c["check"] == "unbounded-nfs-storage")
        self.assertEqual(nfs_cfg_chk["reason"], "unbounded-nfs-routing-and-storageclasses-configured")
        self.assertEqual(nfs_cfg_chk["details"]["configuredRoutedCIDRs"], ["10.82.1.6/32"])
        self.assertEqual(nfs_cfg_chk["details"]["advertisedRoutedCIDRs"], [])
        self.assertFalse(nfs_cfg_chk["details"]["routeAdvertisementVerified"])
        self.assertNotIn("verifiedRoutedCIDRs", nfs_cfg_chk["details"])
        self.assertEqual(status_cfg["csiCoverage"]["configuredRoutedCIDRs"], ["10.82.1.6/32"])
        self.assertFalse(status_cfg["csiCoverage"]["routeAdvertisementVerified"])

        # 2. Canonical Unbounded GatewayPoolNode.status.routes is a map keyed by CIDR (with lastUpdated heartbeat):
        #    fresh + usable RoutedCidr route marks routeAdvertisementVerified=True, whereas missing/stale heartbeat,
        #    empty routes, NodeCidr-only without RoutedCidr, or looping paths all fail closed; companion without
        #    status reports configuration only.
        fresh_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
        good_paths = [[{"type": "Site", "name": "flex-site-a"}, {"type": "GatewayPool", "name": "flex-gw-site-a"}]]

        runner_cfg_only, _, _ = _make_healthy_live_runner(
            gateway_pool_nodes_items=[
                {"metadata": {"name": "extgw1-0"}, "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-0"}},
                {"metadata": {"name": "extgw1-1"}, "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-1"}},
                {"metadata": {"name": "flex-gw-a-01"}, "spec": {"gatewayPool": "flex-gw-site-a", "nodeName": "flex-gw-a-01"}},
            ]
        )
        snap_cfg_only = flex.collect_live_snapshot(
            valid_target(), runner_cfg_only, measurements=_synthetic_live_measurements()
        )
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_cfg_only)["status"], "passed")
        st_cfg_only = flex.evaluate_status(valid_target(), snap_cfg_only)
        self.assertEqual(st_cfg_only["status"], "healthy")
        self.assertFalse(st_cfg_only["csiCoverage"]["routeAdvertisementVerified"])
        self.assertEqual(st_cfg_only["csiCoverage"]["configuredRoutedCIDRs"], ["10.82.1.6/32"])
        self.assertEqual(st_cfg_only["csiCoverage"]["advertisedRoutedCIDRs"], [])

        for bad_case_name, bad_status in (
            ("empty-routes-map", {"lastUpdated": fresh_ts, "routes": {}}),
            (
                "nodecidr-only-stale-routedcidr",
                {
                    "lastUpdated": fresh_ts,
                    "routes": {
                        "10.82.1.0/24": {"type": "NodeCidr", "paths": good_paths},
                        "10.82.1.5/32": {"type": "RoutedCidr", "paths": good_paths},
                    },
                },
            ),
            (
                "stale-heartbeat-over-40s",
                {
                    "lastUpdated": stale_ts,
                    "routes": {"10.82.1.6/32": {"type": "RoutedCidr", "paths": good_paths}},
                },
            ),
            (
                "missing-heartbeat",
                {
                    "routes": {"10.82.1.6/32": {"type": "RoutedCidr", "paths": good_paths}},
                },
            ),
            (
                "looping-controller-site-path",
                {
                    "lastUpdated": fresh_ts,
                    "routes": {
                        "10.82.1.6/32": {
                            "type": "RoutedCidr",
                            "paths": [[{"type": "Site", "name": "cluster"}, {"type": "GatewayPool", "name": "flex-gw-site-a"}]],
                        },
                    },
                },
            ),
            (
                "looping-intermediate-extgw-path",
                {
                    "lastUpdated": fresh_ts,
                    "routes": {
                        "10.82.1.6/32": {
                            "type": "RoutedCidr",
                            "paths": [[{"type": "GatewayPool", "name": "extgw1"}, {"type": "GatewayPool", "name": "flex-gw-site-a"}]],
                        },
                    },
                },
            ),
        ):
            with self.subTest(bad_route_adv=bad_case_name):
                runner_stale_adv, _, _ = _make_healthy_live_runner(
                    gateway_pool_nodes_items=[
                        {"metadata": {"name": "extgw1-0"}, "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-0"}},
                        {"metadata": {"name": "extgw1-1"}, "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-1"}},
                        {
                            "metadata": {"name": "flex-gw-a-01"},
                            "spec": {"gatewayPool": "flex-gw-site-a", "nodeName": "flex-gw-a-01"},
                            "status": bad_status,
                        },
                    ]
                )
                snap_stale = flex.collect_live_snapshot(
                    valid_target(), runner_stale_adv, measurements=_synthetic_live_measurements()
                )
                self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_stale)["status"], "failed")
                self.assertEqual(flex.evaluate_status(valid_target(), snap_stale)["status"], "drifted")
                gov_stale = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner_stale_adv,
                    poll_interval=0.0,
                )
                self.assertEqual(gov_stale["status"], "failed")
                self.assertEqual(runner_stale_adv._test_allocations, [])

        runner_good_adv, _, _ = _make_healthy_live_runner()
        snap_good_adv = flex.collect_live_snapshot(
            valid_target(), runner_good_adv, measurements=_synthetic_live_measurements()
        )
        probe_good_adv = flex.evaluate_probe_environment(valid_target(), snap_good_adv)
        status_good_adv = flex.evaluate_status(valid_target(), snap_good_adv)
        self.assertEqual(probe_good_adv["status"], "passed")
        self.assertEqual(status_good_adv["status"], "healthy")
        self.assertTrue(status_good_adv["csiCoverage"]["internalGatewayAdvertisementVerified"])
        self.assertTrue(status_good_adv["csiCoverage"]["controllerExternalGatewayAdvertisementVerified"])
        self.assertTrue(status_good_adv["csiCoverage"]["routeAdvertisementVerified"])
        self.assertEqual(status_good_adv["csiCoverage"]["advertisedRoutedCIDRs"], ["10.82.1.6/32"])

        # Internal gateway advertising 10.82.1.6/32 while extgw1 companions omit status reports ONLY
        # internalGatewayAdvertisementVerified=True (never routeAdvertisementVerified=True):
        runner_int_only, _, _ = _make_healthy_live_runner(
            gateway_pool_nodes_items=[
                {"metadata": {"name": "extgw1-0"}, "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-0"}},
                {"metadata": {"name": "extgw1-1"}, "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-1"}},
                {
                    "metadata": {"name": "flex-gw-a-01"},
                    "spec": {"gatewayPool": "flex-gw-site-a", "nodeName": "flex-gw-a-01"},
                    "status": {
                        "lastUpdated": fresh_ts,
                        "routes": {"10.82.1.6/32": {"type": "RoutedCidr", "paths": good_paths}},
                    },
                },
            ]
        )
        snap_int_only = flex.collect_live_snapshot(
            valid_target(), runner_int_only, measurements=_synthetic_live_measurements()
        )
        st_int_only = flex.evaluate_status(valid_target(), snap_int_only)
        self.assertEqual(st_int_only["status"], "healthy")
        self.assertTrue(st_int_only["csiCoverage"]["internalGatewayAdvertisementVerified"])
        self.assertFalse(st_int_only["csiCoverage"]["controllerExternalGatewayAdvertisementVerified"])
        self.assertFalse(st_int_only["csiCoverage"]["routeAdvertisementVerified"])
        self.assertEqual(
            st_int_only["csiCoverage"]["unboundedNfsRoutingReason"],
            "unbounded-nfs-internal-gateway-advertisement-verified-controller-route-unobserved",
        )

        # Internal gateway advertising 10.82.1.6/32 while extgw1 has NOT learned it yet fails closed everywhere:
        runner_ext_unlearned, _, _ = _make_healthy_live_runner(
            gateway_pool_nodes_items=[
                {
                    "metadata": {"name": "extgw1-0"},
                    "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-0"},
                    "status": {"lastUpdated": fresh_ts, "routes": {}},
                },
                {
                    "metadata": {"name": "extgw1-1"},
                    "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-1"},
                    "status": {"lastUpdated": fresh_ts, "routes": {}},
                },
                {
                    "metadata": {"name": "flex-gw-a-01"},
                    "spec": {"gatewayPool": "flex-gw-site-a", "nodeName": "flex-gw-a-01"},
                    "status": {
                        "lastUpdated": fresh_ts,
                        "routes": {"10.82.1.6/32": {"type": "RoutedCidr", "paths": good_paths}},
                    },
                },
            ]
        )
        snap_ext_unlearned = flex.collect_live_snapshot(
            valid_target(), runner_ext_unlearned, measurements=_synthetic_live_measurements()
        )
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_ext_unlearned)["status"], "failed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_ext_unlearned)["status"], "drifted")
        gov_ext_unlearned = flex.evaluate_verify_governance(
            valid_target(),
            runtime_class="flex-site-a",
            runtime_handler="runc",
            storage_class="flex-nfs-site-a",
            probe_image=EXAMPLE_PROBE_IMAGE,
            kata_pool_present=False,
            runner=runner_ext_unlearned,
            poll_interval=0.0,
        )
        self.assertEqual(gov_ext_unlearned["status"], "failed")
        self.assertEqual(runner_ext_unlearned._test_allocations, [])

        # Arrival timestamp: even if reads AFTER gatewaypoolnodes take > 40s (65s), gatewayPoolNodesObservedAt
        # preserves the arrival timestamp (5s after lastUpdated, vs 70s at function exit) so fresh heartbeats never look stale.
        t0 = datetime(2026, 12, 16, 23, 0, 0, tzinfo=timezone.utc)
        hb_ts = "2026-12-16T22:59:55Z"
        ext_learned = [[{"type": "Site", "name": "flex-site-a"}, {"type": "GatewayPool", "name": "flex-gw-site-a"}, {"type": "GatewayPool", "name": "extgw1"}]]
        runner_slow, _, _ = _make_healthy_live_runner(
            gateway_pool_nodes_items=[
                {
                    "metadata": {"name": "extgw1-0"},
                    "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-0"},
                    "status": {"lastUpdated": hb_ts, "routes": {"10.82.1.6/32": {"type": "RoutedCidr", "paths": ext_learned}}},
                },
                {
                    "metadata": {"name": "extgw1-1"},
                    "spec": {"gatewayPool": "extgw1", "nodeName": "aks-extgw1-1"},
                    "status": {"lastUpdated": hb_ts, "routes": {"10.82.1.6/32": {"type": "RoutedCidr", "paths": ext_learned}}},
                },
                {
                    "metadata": {"name": "flex-gw-a-01"},
                    "spec": {"gatewayPool": "flex-gw-site-a", "nodeName": "flex-gw-a-01"},
                    "status": {"lastUpdated": hb_ts, "routes": {"10.82.1.6/32": {"type": "RoutedCidr", "paths": good_paths}}},
                },
            ]
        )
        clock_state = {"now": t0}
        orig_kubectl_absent = runner_slow.kubectl_get_absent_ok

        def _slow_trailing_kubectl(tgt, args, **kw):
            res = orig_kubectl_absent(tgt, args, **kw)
            if args[:2] == ["get", "configmaps"] and "-n" in args and "cetirun" in args:
                clock_state["now"] = t0 + timedelta(seconds=65)
            return res

        class _FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock_state["now"] if tz is None else clock_state["now"].astimezone(tz)

        with patch.object(runner_slow, "kubectl_get_absent_ok", side_effect=_slow_trailing_kubectl), patch.object(
            flex, "datetime", _FakeDatetime
        ):
            snap_slow_tail = flex.collect_live_snapshot(
                valid_target(), runner_slow, measurements=_synthetic_live_measurements()
            )
            self.assertEqual(snap_slow_tail["unbounded"]["gatewayPoolNodesObservedAt"], "2026-12-16T23:00:00Z")
            self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_slow_tail)["status"], "passed")
            st_slow = flex.evaluate_status(valid_target(), snap_slow_tail)
            self.assertEqual(st_slow["status"], "healthy")
            self.assertTrue(st_slow["csiCoverage"]["routeAdvertisementVerified"])

        # 3. Non-octal mountPermissions (e.g. "rwxrwx---", "0o755", "0999") and unknown driver parameters fail closed,
        #    while valid octal mountPermissions ("0770") passes.
        for bad_label, bad_params, expected_sub in (
            ("symbolic-mountpermissions", {"mountPermissions": "rwxrwx---"}, "nfs-invalid-mountpermissions-octal-required"),
            ("prefixed-mountpermissions", {"mountPermissions": "0o755"}, "nfs-invalid-mountpermissions-octal-required"),
            ("non-octal-digit", {"mountPermissions": "0999"}, "nfs-invalid-mountpermissions-octal-required"),
            ("unknown-driver-param", {"archiveOnDelete": "true"}, "nfs-unsupported-storageclass-parameter:archiveondelete"),
        ):
            with self.subTest(bad_sc_param=bad_label):
                runner_bad_p, _, _ = _make_healthy_live_runner(sc_parameters=bad_params)
                snap_bad_p = flex.collect_live_snapshot(
                    valid_target(), runner_bad_p, measurements=_synthetic_live_measurements()
                )
                self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_bad_p)["status"], "failed")
                self.assertEqual(flex.evaluate_status(valid_target(), snap_bad_p)["status"], "drifted")
                gov_bad_p = flex.evaluate_verify_governance(
                    valid_target(),
                    runtime_class="flex-site-a",
                    runtime_handler="runc",
                    storage_class="flex-nfs-site-a",
                    probe_image=EXAMPLE_PROBE_IMAGE,
                    kata_pool_present=False,
                    runner=runner_bad_p,
                    poll_interval=0.0,
                )
                self.assertEqual(gov_bad_p["status"], "failed")
                self.assertEqual(runner_bad_p._test_allocations, [])
                self.assertTrue(
                    any(expected_sub in f for f in gov_bad_p["delegatedReceiptFailures"]),
                    gov_bad_p["delegatedReceiptFailures"],
                )

        runner_octal_ok, _, _ = _make_healthy_live_runner(sc_parameters={"mountPermissions": "0770"})
        snap_octal_ok = flex.collect_live_snapshot(
            valid_target(), runner_octal_ok, measurements=_synthetic_live_measurements()
        )
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_octal_ok)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_octal_ok)["status"], "healthy")

    def test_aks_component_kube_proxy_selector_and_cetirun_system_platform_configmap(self):
        # AKS v1.37+ kube-proxy DaemonSet uses matchLabels {component: kube-proxy, tier: node}
        # rather than upstream kubeadm's k8s-app=kube-proxy, and CetiRun deploys platform.json
        # into cetirun-system by default.
        base_runner, _, _ = _make_healthy_live_runner()
        orig_get_json = base_runner.kubectl_json
        orig_absent_ok = base_runner.kubectl_get_absent_ok

        schema_valid_plat = json.loads((EXAMPLES_DIR / "platform-v2.json.example").read_text(encoding="utf-8"))
        schema_valid_plat["pools"] = {"flex-site-a": schema_valid_plat["pools"]["flex-site-a"]}
        schema_valid_plat["pools"]["flex-site-a"]["allowedHomeStorageClasses"] = ["flex-nfs-site-a"]

        def _aks_kubectl_json(tgt, args, **kw):
            doc = orig_get_json(tgt, args, **kw)
            if args[:4] == ["get", "daemonsets", "-n", "kube-system"] and isinstance(doc, dict):
                doc = copy.deepcopy(doc)
                for item in doc.get("items", []):
                    if (item.get("metadata") or {}).get("name") == "kube-proxy":
                        item["spec"] = {
                            "selector": {"matchLabels": {"component": "kube-proxy", "tier": "node"}}
                        }
            return doc

        def _aks_absent_ok(tgt, args, **kw):
            if args[:4] == ["get", "pods", "-n", "kube-system"] and "-l" in args:
                sel = args[args.index("-l") + 1]
                if sel == "k8s-app=kube-proxy":
                    return {"items": []}
                if sel == "component=kube-proxy,tier=node":
                    return orig_absent_ok(tgt, ["get", "pods", "-n", "kube-system", "-l", "k8s-app=kube-proxy", "-o", "json"], **kw)
            if args[:2] == ["get", "configmaps"] and "-n" in args:
                ns = args[args.index("-n") + 1]
                if ns == "cetirun-system":
                    return {
                        "items": [
                            {
                                "metadata": {"name": "cetirun-sandbox-platform", "namespace": "cetirun-system"},
                                "data": {"platform.json": json.dumps(schema_valid_plat)},
                            }
                        ]
                    }
                if ns == "cetirun":
                    return None
            return orig_absent_ok(tgt, args, **kw)

        with patch.object(base_runner, "kubectl_json", side_effect=_aks_kubectl_json), patch.object(
            base_runner, "kubectl_get_absent_ok", side_effect=_aks_absent_ok
        ):
            snap_aks = flex.collect_live_snapshot(
                valid_target(), base_runner, measurements=_synthetic_live_measurements()
            )
        self.assertTrue(snap_aks["cniOwnership"]["aksServiceOwnerPresent"])
        self.assertEqual(snap_aks["csi"]["expectedHomeStorageClassesByPool"], {"flex-site-a": ["flex-nfs-site-a"]})
        self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_aks)["status"], "passed")
        self.assertEqual(flex.evaluate_status(valid_target(), snap_aks)["status"], "healthy")

        # 2. Explicit k8s-app=kube-proxy DaemonSet with zero matching Pods is NOT masked by a stray component=kube-proxy Pod,
        #    and malformed/matchExpressions kube-proxy selectors fail closed.
        for bad_selector in (
            {"matchLabels": {"k8s-app": "kube-proxy"}},
            {"matchLabels": {"component": "kube-proxy"}, "matchExpressions": [{"key": "tier", "operator": "In", "values": ["node"]}]},
            {"matchLabels": {"-bad-flag": "kube-proxy"}},
        ):
            with self.subTest(bad_selector=bad_selector):
                def _explicit_ds_json(tgt, args, **kw):
                    doc = orig_get_json(tgt, args, **kw)
                    if args[:4] == ["get", "daemonsets", "-n", "kube-system"] and isinstance(doc, dict):
                        doc = copy.deepcopy(doc)
                        for item in doc.get("items", []):
                            if (item.get("metadata") or {}).get("name") == "kube-proxy":
                                item["spec"] = {"selector": copy.deepcopy(bad_selector)}
                    return doc

                def _stray_component_pods(tgt, args, **kw):
                    if args[:4] == ["get", "pods", "-n", "kube-system"] and "-l" in args:
                        sel = args[args.index("-l") + 1]
                        if sel == "k8s-app=kube-proxy":
                            return {"items": []}
                        if sel == "component=kube-proxy":
                            return orig_absent_ok(tgt, ["get", "pods", "-n", "kube-system", "-l", "k8s-app=kube-proxy", "-o", "json"], **kw)
                    return orig_absent_ok(tgt, args, **kw)

                with patch.object(base_runner, "kubectl_json", side_effect=_explicit_ds_json), patch.object(
                    base_runner, "kubectl_get_absent_ok", side_effect=_stray_component_pods
                ):
                    snap_bad_sel = flex.collect_live_snapshot(
                        valid_target(), base_runner, measurements=_synthetic_live_measurements()
                    )
                self.assertFalse(snap_bad_sel["cniOwnership"]["aksServiceOwnerPresent"])
                self.assertEqual(flex.evaluate_probe_environment(valid_target(), snap_bad_sel)["status"], "failed")

        # 3. Unrelated or v1 ConfigMap in cetirun-system falls back cleanly to a v2 platform.json in legacy cetirun namespace.
        legacy_plat = copy.deepcopy(schema_valid_plat)
        legacy_plat["pools"]["flex-site-a"]["allowedHomeStorageClasses"] = ["legacy-home-nfs-a"]

        def _fallback_cm_absent_ok(tgt, args, **kw):
            if args[:2] == ["get", "configmaps"] and "-n" in args:
                ns = args[args.index("-n") + 1]
                if ns == "cetirun-system":
                    return {
                        "items": [
                            {"metadata": {"name": "cetiadmin-cfg"}, "data": {"platform.json": '{"version":"v1"}'}},
                        ]
                    }
                if ns == "cetirun":
                    return {
                        "items": [
                            {"metadata": {"name": "sandbox-platform"}, "data": {"platform.json": json.dumps(legacy_plat)}},
                        ]
                    }
            return orig_absent_ok(tgt, args, **kw)

        with patch.object(base_runner, "kubectl_get_absent_ok", side_effect=_fallback_cm_absent_ok):
            snap_fb = flex.collect_live_snapshot(
                valid_target(), base_runner, measurements=_synthetic_live_measurements()
            )
        self.assertEqual(snap_fb["csi"]["expectedHomeStorageClassesByPool"], {"flex-site-a": ["legacy-home-nfs-a"]})

    def test_single_ready_external_gateway_reports_ha_required_without_false_missing_routed_cidrs(self):
        # 1. With 1 ready public-IP AKS External GatewayPool node (EXTGW_COUNT=1 or 1 of 2 HA nodes
        #    temporarily down) and valid routedCidrs/localCidrs, nfs-csi-assets must fail closed on
        #    HA (< 2) without emitting false missing-controller-external-peer or
        #    storageclass-external-nfs-server-missing-routed-and-local-cidrs errors.
        snap_single = healthy_snapshot()
        snap_single["unbounded"]["gatewayPools"][0]["readyPublicIPNodeCount"] = 1
        snap_single["unbounded"]["gatewayPools"][0]["readyNodeCount"] = 1
        res_single = flex.evaluate_probe_environment(valid_target(), snap_single)
        self.assertEqual(res_single["status"], "failed")
        chk_unb = next(c for c in res_single["checks"] if c["check"] == "unbounded-underlay")
        self.assertIn("requires-at-least-2-ready-public-ip-nodes", chk_unb["reason"])
        chk_csi = next(c for c in res_single["checks"] if c["check"] == "unbounded-nfs-storage")
        self.assertEqual(chk_csi["status"], "failed")
        self.assertIn("controller-external-gateway-ha-required:extgw1:1<2", chk_csi["reason"])
        self.assertNotIn("internal-gateway-missing-controller-external-peer", chk_csi["reason"])
        self.assertNotIn("storageclass-external-nfs-server-missing-routed-and-local-cidrs", chk_csi["reason"])

        # 2. Even with 1 ready external gateway, real missing routedCidrs/localCidrs or unadvertised
        #    routes on extgw1 are still caught alongside controller-external-gateway-ha-required.
        snap_single_bad_ip = copy.deepcopy(snap_single)
        snap_single_bad_ip["csi"]["nfsStorageClasses"][0]["parameters"]["server"] = "10.82.1.99"
        res_bad_ip = flex.evaluate_probe_environment(valid_target(), snap_single_bad_ip)
        chk_csi_bad_ip = next(c for c in res_bad_ip["checks"] if c["check"] == "unbounded-nfs-storage")
        self.assertIn("controller-external-gateway-ha-required:extgw1:1<2", chk_csi_bad_ip["reason"])
        self.assertIn(
            "storageclass-external-nfs-server-missing-routed-and-local-cidrs:flex-nfs-site-a:10.82.1.99",
            chk_csi_bad_ip["reason"],
        )

        # 3. With 0 ready public-IP external gateways, missing controller external peer still fires.
        snap_zero = healthy_snapshot()
        snap_zero["unbounded"]["gatewayPools"][0]["readyPublicIPNodeCount"] = 0
        snap_zero["unbounded"]["gatewayPools"][0]["readyNodeCount"] = 0
        res_zero = flex.evaluate_probe_environment(valid_target(), snap_zero)
        chk_csi_zero = next(c for c in res_zero["checks"] if c["check"] == "unbounded-nfs-storage")
        self.assertEqual(chk_csi_zero["status"], "failed")
        self.assertIn("internal-gateway-missing-controller-external-peer:flex-gw-site-a", chk_csi_zero["reason"])


if __name__ == "__main__":
    unittest.main()
