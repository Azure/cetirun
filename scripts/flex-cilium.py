#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""CetiRun-scoped AKS Flex Node (Unbounded-Net + Cilium) verification and registration helper.

Provides exactly four read-only or delegated verification subcommands:
  - probe-environment: Stage 1 read-only cluster, Unbounded-Net, Cilium, MTU,
    label, kernel, and CSI checks.
  - verify-governance: Stage 2 active governance orchestration delegating probe execution
    and witness receipts to scripts/sandbox-platform-qualify.py and
    scripts/native-network-check.py.
  - registration-draft: Generate a platform.json v2 draft from verified Stage 2 output
    and explicit object pins, always keeping Available=false and qualifiesExecution=false.
  - status: Read-only Unbounded/Cilium version drift, GatewayPool HA, BPF coexistence,
    socketLB, node membership, CIDR drift, and CNI/Service ownership reporting.

This helper never installs, upgrades, or uninstalls Unbounded-Net, Cilium, or CSI components,
never mutates default Azure CLI subscriptions or kubeconfig contexts, and never qualifies execution.
"""

import argparse
import copy
from datetime import datetime, timezone
import fnmatch
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import posixpath
import re
import signal
import subprocess
import sys
import time
import unicodedata
from urllib.parse import quote, unquote, urlsplit
import uuid


SUBCOMMANDS = ("probe-environment", "verify-governance", "registration-draft", "status")
MAX_DOCUMENT_BYTES = 512 * 1024
MAX_JSON_TOKENS = 16 * 1024
MAX_JSON_DEPTH = 12
MAX_PLATFORM_OBJECTS = 128
MAX_PLATFORM_CONTROL_INPUT_ENTRIES = 1024
MTLS_RESERVED_PRIMARY_PORTS = frozenset({15440, 15443, 15444, 15445, 7681, 9119})
MTLS_RESERVED_DESKTOP_PORTS = frozenset({15446, 5900, 6080, 18800})
QUALIFIED_NAME_RE = re.compile(
    r"^(?:[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?(?:\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?)*/)?[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$"
)

NODE_RESTRICTION_PREFIX = "node-restriction.kubernetes.io/"
DEFAULT_FLEX_ELIGIBILITY_LABEL = "node-restriction.kubernetes.io/cetirun-pool"
PROTECTED_PEER_LABEL = "sandbox.cetirun.microsoft.com/peer"
PROTECTED_PEER_AI_GATEWAY = "ai-gateway"
AKS_SYSTEM_NODE_SELECTOR = {
    "kubernetes.io/os": "linux",
    "kubernetes.azure.com/mode": "system",
}
AKS_SYSTEM_TOLERATIONS = [{"key": "CriticalAddonsOnly", "operator": "Exists"}]
HOME_POD_UID_GID = 1024
ADX_MON_COLLECTOR_CONTAINER_NAME = "collector"
ADX_MON_COLLECTOR_LOG_DIR = "/var/log"
ENTRA_AUDIENCE = "api://AzureADTokenExchange"
RBAC_API_GROUP = "rbac.authorization.k8s.io"
MTLS_PLAINTEXT_REJECTION_OUTCOMES = (
    "connection-reset-after-plaintext",
    "closed-after-plaintext",
    "tls-alert",
)
MTLS_ENVOY_CONFIRMATION_REASONS = (
    "envoy-access-log-filter-chain-not-found",
    "envoy-access-log-tls-handshake-rejected",
)
MTLS_TLS_REJECTION_MARKERS = (
    "tls_error",
    "ssl_error",
    "downstream_tls",
    "tlsv1_",
    "wrong_version_number",
    "certificate_required",
    "handshake_failure",
    "peer_did_not_return_a_certificate",
)
# Matches Istio pilot/pkg/model/telemetry_logging.go EnvoyTextLogFormat exactly.
ISTIO_ENVOY_TEXT_ACCESS_LOG_RE = re.compile(
    r'^\[(?P<start_time>[^\]]+)\]\s+'
    r'"(?P<req>[^"]*)"\s+'
    r'(?P<response_code>\d+)\s+'
    r'(?P<response_flags>\S+)\s+'
    r'(?P<response_code_details>\S+)\s+'
    r'(?P<connection_termination_details>\S+)\s+'
    r'"(?P<upstream_transport_failure_reason>[^"]*)"\s+'
    r'(?P<bytes_received>\S+)\s+'
    r'(?P<bytes_sent>\S+)\s+'
    r'(?P<duration>\S+)\s+'
    r'(?P<upstream_service_time>\S+)\s+'
    r'"(?P<x_forwarded_for>[^"]*)"\s+'
    r'"(?P<user_agent>[^"]*)"\s+'
    r'"(?P<request_id>[^"]*)"\s+'
    r'"(?P<authority>[^"]*)"\s+'
    r'"(?P<upstream_host>[^"]*)"\s+'
    r'(?P<upstream_cluster>\S+)\s+'
    r'(?P<upstream_local_address>\S+)\s+'
    r'(?P<downstream_local_address>\S+)\s+'
    r'(?P<downstream_remote_address>\S+)\s+'
    r'(?P<requested_server_name>\S+)\s+'
    r'(?P<route_name>\S+)\s*$'
)
SUPPORTED_NFS_SUBDIR_TOKENS = frozenset({
    "${pv.metadata.name}",
    "${pvc.metadata.namespace}",
    "${pvc.metadata.name}",
})
UNIQUE_NFS_SUBDIR_TOKENS = frozenset({
    "${pv.metadata.name}",
})


def _nfs_subdir_is_pv_unique(tokens):
    """Return True iff placeholder tokens uniquely identify each PV (never namespace-only or claim-only)."""
    tok_set = set(tokens or [])
    return "${pv.metadata.name}" in tok_set or (
        "${pvc.metadata.namespace}" in tok_set and "${pvc.metadata.name}" in tok_set
    )


def _validate_nfs_mount_options(mount_opts):
    """Require NFSv4.1 + hard mount options and reject noresvport / soft for secure AUTH_SYS exports."""
    if not isinstance(mount_opts, list) or len(mount_opts) == 0:
        return "nfs-v41-and-hard-mount-options-required"
    opt_tokens = [
        tok.strip().lower()
        for raw in mount_opts
        if isinstance(raw, str)
        for tok in raw.split(",")
        if tok.strip()
    ]
    if not opt_tokens:
        return "nfs-v41-and-hard-mount-options-required"
    if "noresvport" in opt_tokens:
        return "nfs-noresvport-conflicts-with-secure-export"
    if "ro" in opt_tokens:
        return "nfs-readonly-mount-option-unsupported"
    if "soft" in opt_tokens or "softerr" in opt_tokens:
        return "nfs-soft-mount-option-unsupported"
    if "hard" not in opt_tokens:
        return "nfs-hard-mount-option-required"
    has_v41 = False
    for tok in opt_tokens:
        if tok.startswith("nfsvers=") or tok.startswith("vers="):
            ver_val = tok.split("=", 1)[1]
            if ver_val in ("4.1", "4.2"):
                has_v41 = True
            else:
                return f"nfs-v41-mount-option-required:{tok}"
    if not has_v41:
        return "nfs-v41-mount-option-required"
    return ""


NFS_PROVISIONER_SECRET_PARAM_KEYS = frozenset({
    "csi.storage.k8s.io/provisioner-secret-name",
    "csi.storage.k8s.io/provisioner-secret-namespace",
    "provisioner-secret-name",
    "provisioner-secret-namespace",
    "secretname",
    "secretnamespace",
})

NFS_CSI_SECRET_OVERRIDE_PARAM_KEYS = frozenset({
    "csi.storage.k8s.io/node-publish-secret-name",
    "csi.storage.k8s.io/node-publish-secret-namespace",
    "csi.storage.k8s.io/node-stage-secret-name",
    "csi.storage.k8s.io/node-stage-secret-namespace",
    "csi.storage.k8s.io/controller-publish-secret-name",
    "csi.storage.k8s.io/controller-publish-secret-namespace",
    "csi.storage.k8s.io/controller-expand-secret-name",
    "csi.storage.k8s.io/controller-expand-secret-namespace",
})

# Exact case-insensitive parameter keys accepted by csi-driver-nfs v4.11.0 CreateVolume
# (pkg/nfs/controllerserver.go; external-provisioner strips csi.storage.k8s.io/* before CreateVolume).
SUPPORTED_NFS_CREATEVOLUME_PARAM_KEYS = frozenset({
    "server",
    "share",
    "subdir",
    "ondelete",
    "mountpermissions",
})


def _validate_nfs_delete_options_override(params):
    """Validate csi-driver-nfs StorageClass parameters forwarded to CreateVolume and reject secret overrides."""
    if not isinstance(params, dict):
        return "nfs-invalid-storageclass-parameters"
    seen_lower = set()
    for raw_k, raw_v in params.items():
        if not isinstance(raw_k, str) or not raw_k.strip() or raw_k != raw_k.strip():
            return f"nfs-unsupported-storageclass-parameter:{raw_k}"
        k_low = raw_k.lower()
        if k_low in seen_lower:
            return f"storageclass-duplicate-case-insensitive-param:{k_low}"
        seen_lower.add(k_low)
        if k_low in NFS_PROVISIONER_SECRET_PARAM_KEYS and raw_v is not None and str(raw_v).strip() != "":
            return f"nfs-provisioner-secret-delete-options-unverified:{k_low}"
        if k_low in NFS_CSI_SECRET_OVERRIDE_PARAM_KEYS and raw_v is not None and str(raw_v).strip() != "":
            return f"nfs-csi-secret-override-unverified:{k_low}"
        if k_low == "csi.storage.k8s.io/fstype":
            if not isinstance(raw_v, str) or raw_v != raw_v.strip() or raw_v.lower() not in ("", "nfs", "nfs4"):
                return f"nfs-invalid-csi-fstype:{raw_v}"
            continue
        if k_low not in SUPPORTED_NFS_CREATEVOLUME_PARAM_KEYS:
            return f"nfs-unsupported-storageclass-parameter:{k_low}"
        if raw_v is None:
            if k_low in ("server", "share"):
                continue
            return f"nfs-invalid-storageclass-parameter-value:{k_low}"
        if not isinstance(raw_v, str):
            return f"nfs-invalid-storageclass-parameter-value:{k_low}"
        if k_low in ("server", "ondelete") and raw_v != "" and raw_v != raw_v.strip():
            return f"nfs-parameter-whitespace-invalid:{k_low}"
        if k_low == "mountpermissions" and raw_v != "":
            if re.fullmatch(r"[0-7]+", raw_v) is None or int(raw_v, 8) > 0o7777:
                return f"nfs-invalid-mountpermissions-octal-required:{raw_v}"
    return ""


# Unbounded-Net gatewayNodeHeartbeatInterval is 10s and staleAfter is 4 * 10s = 40s
# (cmd/net/unbounded-net-node/main.go & site_watch_reconcile.go).
GATEWAY_NODE_ROUTE_STALE_SECONDS = 40


def _parse_rfc3339_utc(raw_ts):
    """Parse a non-zero RFC3339 / ISO-8601 timestamp into a timezone-aware UTC datetime, or None."""
    if not isinstance(raw_ts, str):
        return None
    s = raw_ts.strip()
    if not s or s.startswith("0001-01-01"):
        return None
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.year <= 1:
        return None
    return dt.astimezone(timezone.utc)


def _extract_gateway_status_advertisement_record(status_obj, *, meta_obj=None):
    """Extract structured route advertisement record from GatewayPoolNode.status or GatewayPool.status.nodes[].

    In Unbounded v0.27.0 and v0.30.0, GatewayPoolNode.status publishes:
      - lastUpdated: RFC3339 heartbeat timestamp (stale after 40s)
      - routes: map[string]GatewayNodeRoute keyed by CIDR prefix, containing RoutedCidr, NodeCidr, and PodCidr entries
    Returns None when no advertisement fields exist on status_obj (configuration-only companion).
    """
    if not isinstance(status_obj, dict):
        return None
    map_or_list_keys = ("routes", "advertisedRoutes", "advertisedCidrs", "advertisedCIDRs", "routedCidrs", "routedCIDRs")
    has_route_key = any(k in status_obj for k in map_or_list_keys)
    has_heartbeat = "lastUpdated" in status_obj and status_obj.get("lastUpdated") is not None
    if not has_route_key and not has_heartbeat:
        return None

    gen_stale = False
    if isinstance(meta_obj, dict) and type(meta_obj.get("generation")) is int and type(status_obj.get("observedGeneration")) is int:
        if status_obj["observedGeneration"] < meta_obj["generation"]:
            gen_stale = True

    malformed = False
    routes_out = []
    requires_heartbeat = ("routes" in status_obj or "advertisedRoutes" in status_obj or has_heartbeat)

    for ak in map_or_list_keys:
        if ak not in status_obj:
            continue
        raw_val = status_obj.get(ak)
        if raw_val is None:
            continue
        if isinstance(raw_val, dict):
            # Canonical Unbounded GatewayPoolNode.status.routes map keyed by CIDR
            for cidr_k, route_v in raw_val.items():
                if route_v is None:
                    # MergePatch deletion tombstone
                    continue
                if not isinstance(cidr_k, str) or not cidr_k.strip() or not isinstance(route_v, dict):
                    malformed = True
                    continue
                r_type = str(route_v.get("type") or "").strip()
                if r_type and r_type.lower() != "routedcidr":
                    # Ignore NodeCidr and PodCidr entries; only RoutedCidr advertises GatewayPool.spec.routedCidrs
                    continue
                flags_ok = (
                    route_v.get("usable") is not False
                    and route_v.get("ready") is not False
                    and route_v.get("active") is not False
                    and route_v.get("healthy") is not False
                    and route_v.get("stale") is not True
                )
                has_paths_key = "paths" in route_v and route_v.get("paths") is not None
                clean_paths = None
                if has_paths_key:
                    raw_paths = route_v.get("paths")
                    if not isinstance(raw_paths, list):
                        malformed = True
                        continue
                    clean_paths = []
                    for p_seq in raw_paths:
                        if not isinstance(p_seq, list):
                            malformed = True
                            break
                        hops = []
                        bad_hop = False
                        for hop in p_seq:
                            if not isinstance(hop, dict):
                                bad_hop = True
                                break
                            hops.append({
                                "type": str(hop.get("type") or "").strip(),
                                "name": str(hop.get("name") or "").strip(),
                            })
                        if bad_hop:
                            malformed = True
                            break
                        clean_paths.append(hops)
                routes_out.append({
                    "cidr": cidr_k.strip(),
                    "usableFlagsOk": flags_ok,
                    **({"paths": clean_paths} if clean_paths is not None else {}),
                })
        elif isinstance(raw_val, list):
            for item in raw_val:
                if isinstance(item, str) and item.strip():
                    routes_out.append({"cidr": item.strip(), "usableFlagsOk": True})
                elif isinstance(item, dict):
                    r_type = str(item.get("type") or "").strip()
                    if r_type and r_type.lower() != "routedcidr":
                        continue
                    c_val = item.get("cidr") or item.get("prefix") or item.get("destination") or ""
                    if not isinstance(c_val, str) or not c_val.strip():
                        malformed = True
                        continue
                    flags_ok = (
                        item.get("usable") is not False
                        and item.get("ready") is not False
                        and item.get("active") is not False
                        and item.get("advertised") is not False
                        and item.get("healthy") is not False
                        and item.get("stale") is not True
                    )
                    routes_out.append({"cidr": c_val.strip(), "usableFlagsOk": flags_ok})
                else:
                    malformed = True
        else:
            malformed = True

    return {
        "lastUpdated": status_obj.get("lastUpdated") if isinstance(status_obj.get("lastUpdated"), str) else None,
        "requiresHeartbeat": requires_heartbeat,
        "generationStale": gen_stale,
        "malformed": malformed,
        "routes": routes_out,
    }


def _route_usable_for_controller(route_rec, *, controller_sites=(), controller_ext_gws=(), required_hop_pool=None):
    """Check route usability matching Unbounded FilterGatewayAdvertisedRoutes loop/path rules."""
    if not isinstance(route_rec, dict) or route_rec.get("usableFlagsOk") is not True:
        return False
    if "paths" not in route_rec:
        return True
    paths = route_rec.get("paths")
    if not isinstance(paths, list) or len(paths) == 0:
        return False
    ctrl_site_set = {str(s) for s in (controller_sites or ()) if s}
    ctrl_ext_set = {str(g) for g in (controller_ext_gws or ()) if g}
    for path in paths:
        if not isinstance(path, list) or len(path) == 0:
            continue
        if any(not h.get("type") or not h.get("name") for h in path if isinstance(h, dict)):
            continue
        # Reject paths that loop through the controller's own Site
        if ctrl_site_set and any(h.get("type") == "Site" and h.get("name") in ctrl_site_set for h in path):
            continue
        # Reject paths where a controller External GatewayPool appears as an intermediate hop
        if ctrl_ext_set and any(h.get("type") == "GatewayPool" and h.get("name") in ctrl_ext_set for h in path[:-1]):
            continue
        if required_hop_pool and not any(
            h.get("type") == "GatewayPool" and h.get("name") == required_hop_pool for h in path
        ):
            continue
        # Reject self-cycles within the hop sequence
        hop_pairs = [(h.get("type"), h.get("name")) for h in path]
        if len(hop_pairs) != len(set(hop_pairs)):
            continue
        return True
    return False


def _evaluate_pool_member_advertisements(
    gp_name,
    gp,
    serving_ready,
    ref_now,
    *,
    controller_sites=(),
    controller_ext_gws=(),
    required_hop_pool=None,
    stale_reason_prefix="internal-gateway-route-advertisement-stale",
):
    """Evaluate member route advertisement freshness and usability for a GatewayPool."""
    adv_map = gp.get("advertisedRoutedCidrsByNode") if isinstance(gp.get("advertisedRoutedCidrsByNode"), dict) else {}
    adv_observed = bool(adv_map) and any(m_nm in adv_map for m_nm in serving_ready)
    if not adv_observed:
        return False, [], []
    pool_issues = []
    active_nets = []
    fresh_members = []
    stale_members = []
    for m_nm in serving_ready:
        if m_nm not in adv_map:
            continue
        m_rec = adv_map.get(m_nm)
        if isinstance(m_rec, list):
            if any(not isinstance(c, str) for c in m_rec):
                pool_issues.append(f"invalid-gateway-advertised-routed-cidr:{gp_name}:{m_nm}")
                continue
            m_rec = {
                "requiresHeartbeat": False,
                "generationStale": False,
                "malformed": False,
                "routes": [{"cidr": c.strip(), "usableFlagsOk": True} for c in m_rec],
            }
        elif not isinstance(m_rec, dict):
            pool_issues.append(f"invalid-gateway-advertised-routed-cidr:{gp_name}:{m_nm}")
            continue
        if m_rec.get("malformed") is True:
            pool_issues.append(f"invalid-gateway-advertised-routed-cidr:{gp_name}:{m_nm}")
            continue
        if m_rec.get("generationStale") is True:
            stale_members.append(m_nm)
            continue
        if m_rec.get("requiresHeartbeat") is True:
            dt_lu = _parse_rfc3339_utc(m_rec.get("lastUpdated"))
            age_s = (ref_now - dt_lu).total_seconds() if dt_lu is not None else None
            if dt_lu is None or age_s is None or age_s > GATEWAY_NODE_ROUTE_STALE_SECONDS or age_s < -5.0:
                stale_members.append(m_nm)
                continue
        fresh_members.append(m_nm)
        for rt_rec in (m_rec.get("routes") or []):
            raw_adv = rt_rec.get("cidr", "") if isinstance(rt_rec, dict) else ""
            a_net = parse_ipv4_cidr(raw_adv)
            if a_net is None:
                pool_issues.append(f"invalid-gateway-advertised-routed-cidr:{gp_name}:{m_nm}:{raw_adv}")
                continue
            if _route_usable_for_controller(
                rt_rec,
                controller_sites=controller_sites,
                controller_ext_gws=controller_ext_gws,
                required_hop_pool=required_hop_pool,
            ):
                if a_net not in active_nets:
                    active_nets.append(a_net)
    if not fresh_members and stale_members:
        pool_issues.append(f"{stale_reason_prefix}:{gp_name}:{','.join(sorted(stale_members))}")
    return True, active_nets, pool_issues


def _extract_gateway_member_advertisements(gp_item, gpn_doc, gp_name):
    """Extract per-member route advertisement records from GatewayPool.status.nodes and GatewayPoolNode.status."""
    by_node = {}
    if isinstance(gp_item, dict) and isinstance(gp_item.get("status"), dict):
        gp_meta = gp_item.get("metadata") if isinstance(gp_item.get("metadata"), dict) else None
        for entry in (gp_item["status"].get("nodes") or []):
            if not isinstance(entry, dict) or entry.get("ready") is False or entry.get("healthy") is False:
                continue
            n_id = entry.get("name") or entry.get("nodeName") or entry.get("node")
            if not (isinstance(n_id, str) and n_id.strip()):
                continue
            rec = _extract_gateway_status_advertisement_record(entry, meta_obj=gp_meta)
            if rec is not None:
                by_node[n_id.strip()] = rec

    if isinstance(gpn_doc, dict) and gp_name:
        for item in gpn_doc.get("items", []):
            if not isinstance(item, dict):
                continue
            meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            if meta.get("deletionTimestamp"):
                continue
            status = item.get("status") if isinstance(item.get("status"), dict) else {}
            if status.get("ready") is False or status.get("healthy") is False:
                continue
            spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
            labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
            item_pool = (
                spec.get("gatewayPool")
                or spec.get("gatewayPoolName")
                or spec.get("pool")
                or labels.get("net.unbounded-cloud.io/gateway-pool")
                or ""
            )
            if not item_pool and isinstance(meta.get("ownerReferences"), list):
                for owner in meta["ownerReferences"]:
                    if isinstance(owner, dict) and owner.get("kind") == "GatewayPool" and owner.get("name"):
                        item_pool = str(owner["name"])
                        break
            if str(item_pool).strip() != gp_name:
                continue
            node_name = (
                spec.get("nodeName")
                or spec.get("node")
                or labels.get("net.unbounded-cloud.io/node")
                or labels.get("kubernetes.io/hostname")
                or ""
            )
            if not (isinstance(node_name, str) and node_name.strip()):
                continue
            rec = _extract_gateway_status_advertisement_record(status, meta_obj=meta)
            if rec is not None:
                by_node[node_name.strip()] = rec
    return by_node


def _extract_gateway_pool_node_companions(gpn_doc):
    """Extract active GatewayPoolNode companion objects mapped as pool_name -> set of node names."""
    by_pool = {}
    if not isinstance(gpn_doc, dict):
        return by_pool
    for item in gpn_doc.get("items", []):
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        if meta.get("deletionTimestamp"):
            continue
        status = item.get("status") if isinstance(item.get("status"), dict) else {}
        if status.get("ready") is False or status.get("healthy") is False:
            continue
        spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
        labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
        gp_name = (
            spec.get("gatewayPool")
            or spec.get("gatewayPoolName")
            or spec.get("pool")
            or labels.get("net.unbounded-cloud.io/gateway-pool")
            or ""
        )
        if not gp_name and isinstance(meta.get("ownerReferences"), list):
            for owner in meta["ownerReferences"]:
                if isinstance(owner, dict) and owner.get("kind") == "GatewayPool" and owner.get("name"):
                    gp_name = str(owner["name"])
                    break
        node_name = (
            spec.get("nodeName")
            or spec.get("node")
            or labels.get("net.unbounded-cloud.io/node")
            or labels.get("kubernetes.io/hostname")
            or ""
        )
        if isinstance(gp_name, str) and gp_name.strip() and isinstance(node_name, str) and node_name.strip():
            by_pool.setdefault(gp_name.strip(), set()).add(node_name.strip())
    return by_pool


def _extract_non_masquerade_spec(spec_obj):
    """Extract nonMasqueradeCidrs and masqueradeEnabled from an Unbounded Site or GatewayPool spec."""
    if not isinstance(spec_obj, dict):
        return [], True
    raw_cidrs = []
    for k in ("nonMasqueradeCidrs", "nonMasqueradeCIDRs"):
        vals = spec_obj.get(k)
        if isinstance(vals, list):
            raw_cidrs.extend(c for c in vals if isinstance(c, str) and c.strip())
    masq_obj = spec_obj.get("masquerade") if isinstance(spec_obj.get("masquerade"), dict) else {}
    if not masq_obj and isinstance(spec_obj.get("masqueradeSettings"), dict):
        masq_obj = spec_obj["masqueradeSettings"]
    for k in ("nonMasqueradeCidrs", "nonMasqueradeCIDRs"):
        vals = masq_obj.get(k)
        if isinstance(vals, list):
            raw_cidrs.extend(c for c in vals if isinstance(c, str) and c.strip())
    masq_enabled = not (
        spec_obj.get("enableMasquerade") is False
        or masq_obj.get("enabled") is False
    )
    return list(dict.fromkeys(raw_cidrs)), masq_enabled

# Go net/url.shouldEscape(c, encodePath) leaves unreserved chars plus "$&+,/:;=@" unescaped.
GO_URL_PATH_SAFE = "/:@$&+,;=-._~"

SCRIPTS_DIR = Path(__file__).resolve().parent
QUALIFY_SCRIPT = SCRIPTS_DIR / "sandbox-platform-qualify.py"
NETWORK_CHECK_SCRIPT = SCRIPTS_DIR / "native-network-check.py"

# Budget for delegated sandbox-platform-qualify.py invocations:
# network-smoke allows 2x180s readiness waits + 3x45s connectivity waits + 120s cleanup (~615s+).
DELEGATED_PREFLIGHT_TIMEOUT = 120
DELEGATED_SMOKE_TIMEOUT = 720
DELEGATED_CLEANUP_GRACE = 150
STAGE2_PROBE_NAMESPACE_PREFIX = "cetirun-flex-verify-"
STAGE2_RUN_LABEL = "cetirun.microsoft.com/flex-verify-run"
REQUIRED_SMOKE_NETWORK_CHECKS = (
    "baselineAllPorts",
    "destinationPortDeny",
    "witnessInitiallyBlocked",
    "overlappingAllowObserved",
    "denyOverOverlappingAllow",
    "unchangedServerIdentity",
    "unchangedProbeIdentity",
)

UNBOUNDED_BOOTSTRAP_MAX_K8S_PATCH = {
    "0.27.0": (1, 37, 1),
    "0.30.0": (1, 37, 3),
}
CILIUM_OPERATOR_REQUIRED_BOOTSTRAP_TOLERATIONS = (
    "node.kubernetes.io/not-ready",
    "node.cilium.io/agent-not-ready",
)
UNBOUNDED_GATEWAY_TAINT_KEY = "net.unbounded-cloud.io/gateway-node"
UNBOUNDED_WIREGUARD_PORT_RANGE = (51820, 51899)
UNBOUNDED_WIREGUARD_OVERHEAD = 80
DEFAULT_UNBOUNDED_HEALTHCHECK_PORT = 9997
DEFAULT_UNBOUNDED_SAME_SITE_PORT = 51820
FORBIDDEN_CILIUM_DEVICE_PREFIXES = (
    "unbounded",
    "wg",
    "cilium",
    "geneve",
    "vxlan",
)
FORBIDDEN_CILIUM_DEVICE_EXACT = (
    "lo",
)
TUNNEL_INTERFACE_SAMPLES = (
    "unbounded0",
    "unbounded1",
    "unbounded_gw",
    "unbounded-vxlan",
    "wg0",
    "wg1",
    "wg51820",
    "cilium_vxlan",
    "cilium_host",
    "lo",
)

PINNED_VERSION_MATRIX = {
    "aksMinor": "1.37",
    "aksMinMinor": [1, 37],
    "aksAutoUpgradeChannels": ["none"],
    "aksFlexNode": "0.4.0",
    "unbounded": ["0.27.0", "0.30.0"],
    "cilium": "1.20.5",
    "ciliumMTU": 1420,
    "minUnderlayPathMTU": 1360,
    "managedIstioRevision": "asm-1-31",
    "managedIstioMinRevision": "asm-1-30",
    "managedIstioRedirection": "InitContainers",
    "csiDriverNfs": "4.11.0",
    "hostKernelMin": "7.0",
    "iptablesMode": "nft",
}

REQUIRED_FIREWALL_PATHS = (
    ("flex-to-aks-api", "TCP", 443),
    ("aks-intra-site-wireguard-mesh", "UDP", "51820-51899"),
    ("flex-intra-site-wireguard-mesh", "UDP", "51820-51899"),
    ("aks-internal-unbounded-wireguard", "UDP", "51820-51899"),
    ("flex-internal-unbounded-wireguard", "UDP", "51820-51899"),
    ("flex-to-aks-unbounded-wireguard", "UDP", "51820-51899"),
    ("unbounded-tunnel-healthcheck", "UDP", 9997),
    ("aks-flex-cilium-health", "TCP", 4240),
    ("aks-to-flex-konnectivity", "TCP", 10250),
    ("aks-flex-icmp", "ICMP", None),
    ("flex-to-nfs", "TCP", 2049),
    ("aks-csi-nfs-controller-to-nfs", "TCP", 2049),
)

REQUIRED_KERNEL_MODULES = (
    "wireguard",
    "xt_owner",
    "iptable_nat",
    "xt_REDIRECT",
)

REQUIRED_CIDR_NETWORKS = (
    "aksNodeCIDRs",
    "flexNodeCIDRs",
    "podCIDRs",
    "serviceCIDRs",
    "managementCIDRs",
)

CASE_STATUSES = ("passed", "failed", "blocked", "unsupported", "not-run")

MANDATORY_BASELINE_CASES = (
    "cross-tunnel-from-endpoints",
    "sidecar-strict-mtls-clusterip",
    "kata-pod-connectivity",
    "default-deny-precedence-cidr-ports",
    "node-host-metadata-management-denials",
    "coredns-only-dns-convergence",
    "large-payload-mtu-wireguard-recovery",
    "copilot-proxy-aks-placement",
    "pool-scoped-nfs-provisioning",
    "adx-mon-flex-mounts",
)

OPTIONAL_CAPABILITY_PROBES = (
    "blockedFQDNs",
    "mutualTLS",
    "homeAccessModes",
)

DNS_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
DNS_SUBDOMAIN_RE = re.compile(
    r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$"
)
LABEL_VALUE_RE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")
PINNED_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9./:_-]*@sha256:[a-f0-9]{64}$")
ARM_CLUSTER_ID_RE = re.compile(
    r"^/subscriptions/([^/\s]+)/resourceGroups/([^/\s]+)/providers/"
    r"Microsoft\.ContainerService/managedClusters/([^/\s]+)$",
    re.IGNORECASE,
)
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-+][A-Za-z0-9.-]+)?$")
EXACT_SEMVER_RE = re.compile(
    r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
ISTIO_REV_RE = re.compile(r"^asm-(\d+)-(\d+)$")

FABRICATED_PIN_TOKENS = frozenset({
    "tbd",
    "todo",
    "changeme",
    "replace",
    "replace-me",
    "replace_me",
    "placeholder",
    "fabricated",
    "fake",
    "dummy",
    "unknown",
    "none",
    "null",
})

ALLOWED_CAPABILITY_KEYS = frozenset({
    "profile",
    "runtimeClassName",
    "revision",
    "hostResourceLimits",
    "perContainerResourceLimits",
    "requirePerContainerResourceLimits",
    "readOnlyRootFilesystem",
    "homeAccessModes",
    "ipFamilies",
    "protocols",
    "guestExternalNetwork",
    "denyPrecedence",
    "nodeTraffic",
    "dnsIPRestrictions",
    "blockedPorts",
    "blockedFQDNs",
    "authenticatedIngress",
    "disabledIngress",
    "mutualTLS",
    "kubernetesAccess",
    "entraID",
    "skillsStorage",
    "enforcementObservation",
    "restrictiveFailure",
})

ALLOWED_TOPOLOGY_KEYS = frozenset({
    "revision",
    "managedPeersComplete",
    "dnsResolverIPs",
    "dns",
    "gateway",
    "ingress",
    "kubernetesAPI",
    "peers",
    "podCIDRs",
    "serviceCIDRs",
    "nodeCIDRs",
    "managementCIDRs",
    "metadataCIDRs",
})

ALLOWED_PLATFORM_KEYS = frozenset({
    "adapter",
    "topology",
    "grants",
    "identities",
    "kubernetesAudience",
    "tokenExpirationSeconds",
    "ingressMTLS",
    "egressSNI",
})

ALLOWED_POOL_KEYS = frozenset({
    "type",
    "registration",
    "platform",
    "allowedHomeStorageClasses",
})

MANDATORY_EXCLUSION_CIDRS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("168.63.129.16/32"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
)


class FlexCiliumError(Exception):
    """Sanitized failure that never exposes upstream credentials or endpoints."""

    def __init__(self, reason, status="blocked", *, cleanup=None):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.cleanup = copy.deepcopy(cleanup) if isinstance(cleanup, dict) else None


class FlexCiliumInterruptedError(KeyboardInterrupt):
    """Cancellation carrying Stage 2 cleanup identifiers (namespace, run, UIDs, remainingResources)."""

    def __init__(self, cleanup, reason="interrupted", *, document=None, cleanup_grace_exhausted=False):
        super().__init__(reason)
        self.reason = reason
        self.cleanup = copy.deepcopy(cleanup) if isinstance(cleanup, dict) else {}
        self.document = copy.deepcopy(document) if isinstance(document, dict) else None
        self.cleanup_grace_exhausted = bool(cleanup_grace_exhausted)


class SanitizedArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise FlexCiliumError("invalid-command-line", status="blocked")


def exact_text(value, limit=256):
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and all("!" <= ch <= "~" for ch in value)
    )


def trimmed_nonempty(value, limit=256):
    return isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value


def valid_dns_label(value):
    return isinstance(value, str) and len(value) <= 63 and DNS_LABEL_RE.fullmatch(value) is not None


def valid_dns_subdomain(value):
    return isinstance(value, str) and len(value) <= 253 and DNS_SUBDOMAIN_RE.fullmatch(value) is not None


def valid_uid(value):
    return isinstance(value, str) and 0 < len(value) <= 63 and LABEL_VALUE_RE.fullmatch(value) is not None


def is_fabricated_pin(value):
    if not isinstance(value, str) or not value or value.strip() != value:
        return True
    if "<" in value or ">" in value:
        return True
    stripped = value.replace("-", "")
    if stripped and set(stripped) == {"0"}:
        return True
    lowered = value.lower()
    if lowered in FABRICATED_PIN_TOKENS:
        return True
    parts = re.split(r"[-_./:]+", lowered)
    return any(part in {"tbd", "todo", "changeme", "placeholder", "fabricated", "replace"} for part in parts)


def _json_depth(value, depth=0):
    if depth > MAX_JSON_DEPTH:
        return depth
    if isinstance(value, dict):
        if not value:
            return depth + 1
        return max(_json_depth(item, depth + 1) for item in value.values())
    if isinstance(value, list):
        if not value:
            return depth + 1
        return max(_json_depth(item, depth + 1) for item in value)
    return depth


def _count_json_tokens(value):
    """Count JSON tokens matching Go's encoding/json.Decoder.Token() semantics."""
    if isinstance(value, dict):
        total = 2  # '{' and '}'
        for key, item in value.items():
            total += 1  # string key token
            total += _count_json_tokens(item)
        return total
    if isinstance(value, list):
        total = 2  # '[' and ']'
        for item in value:
            total += _count_json_tokens(item)
        return total
    return 1


def _valid_qualified_label_key(key):
    if not isinstance(key, str) or not key or key == "io.kubernetes.pod.namespace":
        return False
    if "/" in key:
        prefix, name = key.split("/", 1)
        if len(prefix) > 253 or not valid_dns_subdomain(prefix):
            return False
    else:
        name = key
    return 0 < len(name) <= 63 and QUALIFIED_NAME_RE.fullmatch(key) is not None


def _contains_null(value):
    if value is None:
        return True
    if isinstance(value, dict):
        return any(_contains_null(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_null(item) for item in value)
    return False


def load_json_document(raw, *, max_bytes=MAX_DOCUMENT_BYTES, max_depth=None):
    if not isinstance(raw, str):
        raise FlexCiliumError("invalid-json-document")
    encoded = raw.encode("utf-8")
    if len(encoded) == 0 or len(encoded) > max_bytes:
        raise FlexCiliumError("invalid-document-size")

    def reject_duplicates(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise FlexCiliumError("duplicate-json-field")
            result[key] = item
        return result

    def reject_constant(_token):
        raise FlexCiliumError("nonfinite-json-number")

    try:
        parsed = json.loads(raw, object_pairs_hook=reject_duplicates, parse_constant=reject_constant)
    except FlexCiliumError:
        raise
    except (ValueError, RecursionError) as error:
        raise FlexCiliumError("invalid-json-document") from error
    if not isinstance(parsed, dict):
        raise FlexCiliumError("expected-json-object")
    if max_depth is not None and _json_depth(parsed) > max_depth:
        raise FlexCiliumError("json-nesting-depth-exceeded")
    return parsed


def read_json_file(path, *, max_bytes=MAX_DOCUMENT_BYTES, max_depth=None):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read(max_bytes + 1)
    except (OSError, UnicodeError) as error:
        raise FlexCiliumError("input-file-unavailable") from error
    return load_json_document(raw, max_bytes=max_bytes, max_depth=max_depth)


def parse_semver(value):
    if not isinstance(value, str):
        return None
    match = SEMVER_RE.fullmatch(value.strip())
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3)) if match.group(3) is not None else 0
    return (major, minor, patch)


def parse_exact_semver(value):
    """Parse major.minor.patch while preserving prerelease and build identity for exact pin comparisons."""
    if not isinstance(value, str):
        return None
    match = EXACT_SEMVER_RE.fullmatch(value.strip())
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
        match.group(4) or "",
        match.group(5) or "",
    )


def parse_istio_revision(value):
    if not isinstance(value, str):
        return None
    match = ISTIO_REV_RE.fullmatch(value.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)))


def parse_ipv4_cidr(value):
    if not isinstance(value, str) or "/" not in value:
        return None
    try:
        net = ipaddress.ip_network(value, strict=True)
    except ValueError:
        return None
    if net.version != 4:
        return None
    return net


def parse_ipv4_address(value):
    if not isinstance(value, str):
        return None
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return None
    if addr.version != 4:
        return None
    return addr


def validate_target_args(
    subscription,
    cluster_id,
    kubeconfig,
    context,
    cluster_uid,
    *,
    require_abs_kubeconfig=False,
):
    if not exact_text(subscription, 128):
        raise FlexCiliumError("explicit-subscription-required")
    if not exact_text(cluster_id, 512):
        raise FlexCiliumError("explicit-cluster-id-required")
    match = ARM_CLUSTER_ID_RE.fullmatch(cluster_id)
    if not match:
        raise FlexCiliumError("invalid-aks-cluster-resource-id")
    id_subscription, resource_group, cluster_name = match.group(1), match.group(2), match.group(3)
    if id_subscription.lower() != subscription.lower():
        raise FlexCiliumError("cluster-id-subscription-mismatch")
    if not isinstance(kubeconfig, str) or not kubeconfig or "\0" in kubeconfig or len(kubeconfig) > 4096:
        raise FlexCiliumError("explicit-kubeconfig-required")
    if require_abs_kubeconfig and not os.path.isabs(kubeconfig):
        raise FlexCiliumError("absolute-kubeconfig-path-required")
    if not exact_text(context, 256):
        raise FlexCiliumError("explicit-context-required")
    if not valid_uid(cluster_uid):
        raise FlexCiliumError("explicit-cluster-uid-required")
    return {
        "subscription": subscription,
        "resourceGroup": resource_group,
        "clusterName": cluster_name,
        "clusterId": cluster_id,
        "kubeconfig": kubeconfig,
        "context": context,
        "clusterUID": cluster_uid,
    }


class ExplicitTargetRunner:
    """Explicit-target read-only CLI runner for kubectl, az, and delegated verification scripts."""

    FORBIDDEN_KUBECTL_VERBS = frozenset({
        "apply",
        "create",
        "delete",
        "patch",
        "edit",
        "replace",
        "scale",
        "cordon",
        "uncordon",
        "drain",
        "taint",
        "label",
        "annotate",
        "config",
    })
    FORBIDDEN_AZ_PREFIXES = (
        ("account", "set"),
        ("login",),
        ("logout",),
        ("feature", "register"),
        ("role", "assignment", "create"),
    )

    def __init__(self, subprocess_run=None, subprocess_popen=None):
        self._run = subprocess.run if subprocess_run is None else subprocess_run
        self._popen = subprocess.Popen if subprocess_popen is None else subprocess_popen
        self._custom_run = subprocess_run is not None
        self._custom_popen = subprocess_popen is not None

    def kubectl_command(self, target, args):
        if not args or args[0] in self.FORBIDDEN_KUBECTL_VERBS:
            raise FlexCiliumError("disallowed-mutating-kubectl-command")
        return [
            "kubectl",
            "--kubeconfig",
            target["kubeconfig"],
            "--context",
            target["context"],
            "--request-timeout=15s",
            *args,
        ]

    def _probe_kubectl_command(self, target, args):
        return [
            "kubectl",
            "--kubeconfig",
            target["kubeconfig"],
            "--context",
            target["context"],
            "--request-timeout=15s",
            *args,
        ]

    def probe_create_json(self, target, manifest, *, timeout=30):
        """Create a disposable Stage 2 verification resource (restricted to cetirun-flex-verify-* namespaces)."""
        if not isinstance(manifest, dict):
            raise FlexCiliumError("invalid-probe-manifest")
        kind = manifest.get("kind", "")
        meta = manifest.get("metadata", {}) if isinstance(manifest.get("metadata"), dict) else {}
        if kind == "Namespace":
            ns_name = str(meta.get("name", ""))
            if not ns_name.startswith(STAGE2_PROBE_NAMESPACE_PREFIX):
                raise FlexCiliumError("disallowed-probe-namespace")
        else:
            ns_name = str(meta.get("namespace", ""))
            if not ns_name.startswith(STAGE2_PROBE_NAMESPACE_PREFIX):
                raise FlexCiliumError("disallowed-probe-resource-namespace")
        raw_input = json.dumps(manifest)
        try:
            completed = self._run(
                self._probe_kubectl_command(target, ["create", "-f", "-", "-o", "json"]),
                input=raw_input,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                env={**os.environ, "KUBECTL_KUBERC": "false"},
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise FlexCiliumError("command-unavailable-or-timed-out") from error
        if completed.returncode != 0:
            if kind == "Namespace" and re.search(r"already ?exists", completed.stderr or "", re.IGNORECASE):
                raise FlexCiliumError("probe-namespace-already-exists")
            raise FlexCiliumError(f"command-failed:kubectl-create:exit-{completed.returncode}")
        return load_json_document(completed.stdout, max_bytes=2 * 1024 * 1024)

    def probe_delete_namespace_preconditioned(self, target, namespace, uid, resource_version, *, timeout=30):
        """Delete a disposable Stage 2 probe namespace using exact UID and resourceVersion preconditions."""
        if not valid_dns_label(namespace) or not namespace.startswith(STAGE2_PROBE_NAMESPACE_PREFIX):
            raise FlexCiliumError("disallowed-probe-namespace-delete")
        if not valid_uid(uid) or not exact_text(resource_version, 128):
            raise FlexCiliumError("missing-delete-preconditions")
        delete_opts = json.dumps({
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "preconditions": {"uid": uid, "resourceVersion": resource_version},
        })
        try:
            completed = self._run(
                self._probe_kubectl_command(
                    target, ["delete", "--raw", f"/api/v1/namespaces/{namespace}", "-f", "-"]
                ),
                input=delete_opts,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                env={**os.environ, "KUBECTL_KUBERC": "false"},
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise FlexCiliumError("command-unavailable-or-timed-out") from error
        if completed.returncode != 0:
            raise FlexCiliumError(f"command-failed:kubectl-delete:exit-{completed.returncode}")
        return completed.stdout

    def probe_exec_json(self, target, namespace, pod_name, script_text, *, timeout=45):
        """Execute a bounded Stage 2 probe inside a disposable cetirun-flex-verify-* Pod."""
        if not str(namespace).startswith(STAGE2_PROBE_NAMESPACE_PREFIX):
            raise FlexCiliumError("disallowed-probe-exec-namespace")
        raw = self.run_command(
            self._probe_kubectl_command(
                target, ["exec", "-n", namespace, pod_name, "--", "python3", "-c", script_text]
            ),
            timeout=timeout,
        )
        return load_json_document(raw, max_bytes=1024 * 1024)

    def probe_logs_text(self, target, namespace, pod_name, container, *, timeout=20):
        """Read container logs from a disposable cetirun-flex-verify-* Pod."""
        if not str(namespace).startswith(STAGE2_PROBE_NAMESPACE_PREFIX):
            raise FlexCiliumError("disallowed-probe-logs-namespace")
        return self.run_command(
            self.kubectl_command(target, ["logs", "-n", namespace, pod_name, "-c", container]),
            timeout=timeout,
        )

    def kubectl_get_absent_ok(self, target, args, *, timeout=30):
        """Read-only kubectl get using --ignore-not-found; returns None only on exit 0 with empty stdout."""
        effective_args = list(args)
        if "--ignore-not-found" not in effective_args:
            effective_args.append("--ignore-not-found")
        command = self.kubectl_command(target, effective_args)
        try:
            completed = self._run(
                command,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                env={**os.environ, "KUBECTL_KUBERC": "false"},
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise FlexCiliumError("command-unavailable-or-timed-out") from error
        if completed.returncode != 0:
            raise FlexCiliumError(f"command-failed:{command[0]}:exit-{completed.returncode}")
        if not (completed.stdout or "").strip():
            return None
        return load_json_document(completed.stdout, max_bytes=4 * 1024 * 1024)

    def kubectl_context_server_host(self, target, *, timeout=30):
        """Read-only lookup of the API server hostname for the pinned kubeconfig context."""
        command = [
            "kubectl",
            "--kubeconfig",
            target["kubeconfig"],
            "--context",
            target["context"],
            "config",
            "view",
            "--minify",
            "-o",
            "json",
        ]
        raw = self.run_command(command, timeout=timeout)
        doc = load_json_document(raw, max_bytes=1024 * 1024)
        clusters = doc.get("clusters", []) if isinstance(doc.get("clusters"), list) else []
        if len(clusters) != 1 or not isinstance(clusters[0], dict):
            raise FlexCiliumError("kubeconfig-context-cluster-unresolved")
        cluster_obj = clusters[0].get("cluster", {})
        server = cluster_obj.get("server", "") if isinstance(cluster_obj, dict) else ""
        parsed = urlsplit(str(server).strip())
        host = (parsed.hostname or "").strip().lower()
        if not host:
            raise FlexCiliumError("kubeconfig-context-server-host-missing")
        return host

    def az_command(self, target, args):
        if not args:
            raise FlexCiliumError("invalid-az-command")
        for prefix in self.FORBIDDEN_AZ_PREFIXES:
            if tuple(args[: len(prefix)]) == prefix:
                raise FlexCiliumError("disallowed-mutating-az-command")
        return ["az", *args, "--subscription", target["subscription"], "--output", "json"]

    def run_command(self, command, *, timeout=30):
        try:
            completed = self._run(
                command,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                env={**os.environ, "KUBECTL_KUBERC": "false"},
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise FlexCiliumError("command-unavailable-or-timed-out") from error
        if completed.returncode != 0:
            # Never echo raw stderr from az/kubectl; it may carry tokens or endpoints.
            raise FlexCiliumError(f"command-failed:{command[0]}:exit-{completed.returncode}")
        return completed.stdout

    def kubectl_json(self, target, args, *, timeout=30):
        raw = self.run_command(self.kubectl_command(target, args), timeout=timeout)
        return load_json_document(raw, max_bytes=4 * 1024 * 1024)

    def az_json(self, target, args, *, timeout=30):
        raw = self.run_command(self.az_command(target, args), timeout=timeout)
        return load_json_document(raw, max_bytes=4 * 1024 * 1024)

    @staticmethod
    def _parse_delegated_output(raw_stdout):
        output = (raw_stdout or "").strip()
        if not output:
            return None
        try:
            return load_json_document(output, max_bytes=2 * 1024 * 1024)
        except FlexCiliumError:
            return None

    def run_delegated_script(
        self,
        command,
        *,
        timeout=DELEGATED_SMOKE_TIMEOUT,
        cleanup_grace=DELEGATED_CLEANUP_GRACE,
    ):
        """Run a delegated script with a cleanup-safe deadline and graceful SIGINT shutdown.

        On timeout or cancellation, sends SIGINT first so Python's finally cleanup blocks
        (for example sandbox-platform-qualify.py network-smoke's 120s namespace cleanup)
        can complete before escalating to SIGTERM/SIGKILL.
        """
        env = {**os.environ, "KUBECTL_KUBERC": "false", "PYTHONDONTWRITEBYTECODE": "1"}
        if self._custom_run and not self._custom_popen:
            try:
                completed = self._run(
                    command,
                    text=True,
                    capture_output=True,
                    timeout=timeout,
                    check=False,
                    env=env,
                )
            except OSError as error:
                raise FlexCiliumError("delegated-script-spawn-failed") from error
            except subprocess.TimeoutExpired as error:
                raise FlexCiliumError("delegated-script-timed-out") from error
            return {
                "returncode": completed.returncode,
                "document": self._parse_delegated_output(completed.stdout),
                "timedOut": False,
                "cancelled": False,
                "cleanupGraceExhausted": False,
            }

        try:
            popen_kwargs = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "env": env,
            }
            if os.name == "posix":
                popen_kwargs["start_new_session"] = True
            proc = self._popen(command, **popen_kwargs)
        except OSError as error:
            raise FlexCiliumError("delegated-script-spawn-failed") from error

        timed_out = False
        cancelled = False
        cleanup_exhausted = False
        stdout = ""
        sigint_sent = False

        def _signal_child(sig):
            pid = getattr(proc, "pid", None)
            if not self._custom_popen and os.name == "posix" and isinstance(pid, int) and pid > 0:
                try:
                    os.killpg(pid, sig)
                    return
                except ProcessLookupError:
                    return
                except OSError:
                    pass
            try:
                if sig == signal.SIGTERM:
                    proc.terminate()
                elif sig == signal.SIGKILL:
                    proc.kill()
                else:
                    proc.send_signal(sig)
            except OSError:
                pass

        def _wait_communicating(budget):
            nonlocal stdout
            deadline = time.monotonic() + max(0.0, float(budget))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 and budget > 0:
                    return False
                wait_for = remaining if budget > 0 else 0
                try:
                    out, _ = proc.communicate(timeout=wait_for)
                    stdout = out or ""
                    return True
                except subprocess.TimeoutExpired:
                    return False
                except KeyboardInterrupt:
                    # Child is in its own session and already received one forwarded SIGINT;
                    # finish waiting for its cleanup grace window without interrupting cleanup again.
                    if time.monotonic() >= deadline:
                        return False

        def _graceful_stop():
            nonlocal cleanup_exhausted, sigint_sent
            if not sigint_sent:
                sigint_sent = True
                _signal_child(signal.SIGINT)
            if _wait_communicating(cleanup_grace):
                return
            cleanup_exhausted = True
            _signal_child(signal.SIGTERM)
            if _wait_communicating(10):
                return
            _signal_child(signal.SIGKILL)
            try:
                out, _ = proc.communicate(timeout=10)
                stdout = out or ""
            except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
                stdout = ""

        try:
            out, _ = proc.communicate(timeout=timeout)
            stdout = out or ""
        except subprocess.TimeoutExpired:
            timed_out = True
            _graceful_stop()
        except KeyboardInterrupt:
            cancelled = True
            _graceful_stop()
            doc = self._parse_delegated_output(stdout)
            raise FlexCiliumInterruptedError(
                {"complete": False, "verified": False, "remainingResources": []},
                "delegated-script-interrupted",
                document=doc,
                cleanup_grace_exhausted=cleanup_exhausted,
            ) from None

        doc = self._parse_delegated_output(stdout)
        returncode = proc.returncode if proc.returncode is not None else 1
        if timed_out or cancelled:
            returncode = returncode if returncode != 0 else 124
        return {
            "returncode": returncode,
            "document": doc,
            "timedOut": timed_out,
            "cancelled": cancelled,
            "cleanupGraceExhausted": cleanup_exhausted,
        }


def _extract_version_from_image_entries(entries, *, container_hint=""):
    fallback = ""
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        image = str(entry.get("image", ""))
        without_digest = image.split("@", 1)[0]
        if ":" not in without_digest:
            continue
        tag = without_digest.rsplit(":", 1)[1]
        if parse_semver(tag) is None:
            continue
        clean = tag.lstrip("v")
        if container_hint and (container_hint in str(entry.get("name", "")) or container_hint in without_digest):
            return clean
        if not fallback:
            fallback = clean
    return fallback


def _extract_version_from_workload(item, *, container_hint=""):
    """Extract a semver string from workload labels or container image tags."""
    if not isinstance(item, dict):
        return ""
    meta = item.get("metadata", {}) if isinstance(item.get("metadata"), dict) else {}
    labels = meta.get("labels", {}) if isinstance(meta.get("labels"), dict) else {}
    for key in ("app.kubernetes.io/version", "version"):
        val = labels.get(key)
        if isinstance(val, str) and parse_semver(val) is not None:
            return val.lstrip("v")
    spec = item.get("spec", {}) if isinstance(item.get("spec"), dict) else {}
    template = spec.get("template", {}) if isinstance(spec.get("template"), dict) else {}
    pod_spec = template.get("spec", {}) if isinstance(template.get("spec"), dict) else {}
    containers = pod_spec.get("containers", []) if isinstance(pod_spec.get("containers"), list) else []
    return _extract_version_from_image_entries(containers, container_hint=container_hint)


def _extract_version_from_pod(pod, *, container_hint=""):
    """Extract the running container image version from a Pod (status.containerStatuses preferred over spec)."""
    if not isinstance(pod, dict):
        return ""
    status = pod.get("status", {}) if isinstance(pod.get("status"), dict) else {}
    statuses = status.get("containerStatuses", []) if isinstance(status.get("containerStatuses"), list) else []
    ver = _extract_version_from_image_entries(statuses, container_hint=container_hint)
    if ver:
        return ver
    spec = pod.get("spec", {}) if isinstance(pod.get("spec"), dict) else {}
    containers = spec.get("containers", []) if isinstance(spec.get("containers"), list) else []
    return _extract_version_from_image_entries(containers, container_hint=container_hint)


def _collect_running_pod_versions(pods, *, container_hint=""):
    """Collect running/ready Pod image versions keyed by Pod name for drift detection."""
    observed = {}
    for pod in pods:
        if not isinstance(pod, dict):
            continue
        meta = pod.get("metadata", {}) if isinstance(pod.get("metadata"), dict) else {}
        if meta.get("deletionTimestamp"):
            continue
        pod_name = meta.get("name", "")
        if not pod_name:
            continue
        spec = pod.get("spec", {}) if isinstance(pod.get("spec"), dict) else {}
        status = pod.get("status", {}) if isinstance(pod.get("status"), dict) else {}
        phase = str(status.get("phase", ""))
        if phase in ("Succeeded", "Failed"):
            continue
        observed[pod_name] = {
            "node": str(spec.get("nodeName", "")),
            "ready": _pod_is_ready(pod),
            "version": _extract_version_from_pod(pod, container_hint=container_hint),
        }
    return observed


def _extract_flex_node_versions(flex_nodes):
    """Read AKSFlexNode versions keyed by Flex node name from labels or annotations."""
    versions_by_node = {}
    for node in flex_nodes:
        if not isinstance(node, dict):
            continue
        name = node.get("name", "")
        if not name:
            continue
        found = ""
        for source in (node.get("labels", {}), node.get("annotations", {})):
            if not isinstance(source, dict):
                continue
            for key in (
                "aks-flex-node.azure.com/version",
                "flexnode.azure.com/version",
                "node.kubernetes.io/aks-flex-version",
            ):
                val = source.get(key)
                if isinstance(val, str) and parse_semver(val) is not None:
                    found = val.lstrip("v")
                    break
            if found:
                break
        versions_by_node[name] = found
    return versions_by_node


def _pod_is_ready(pod):
    if not isinstance(pod, dict):
        return False
    status = pod.get("status", {}) if isinstance(pod.get("status"), dict) else {}
    conds = status.get("conditions", []) if isinstance(status.get("conditions"), list) else []
    return any(isinstance(c, dict) and c.get("type") == "Ready" and c.get("status") == "True" for c in conds)


def _verify_live_cluster_identity(target, runner):
    """Verify kube-system UID and confirm ARM clusterId and kubeconfig context point to the same cluster."""
    kube_system = runner.kubectl_json(target, ["get", "namespace", "kube-system", "-o", "json"])
    observed_uid = kube_system.get("metadata", {}).get("uid")
    if observed_uid != target["clusterUID"]:
        raise FlexCiliumError("cluster-uid-mismatch")

    aks = runner.az_json(
        target,
        ["aks", "show", "--resource-group", target["resourceGroup"], "--name", target["clusterName"]],
    )
    observed_id = str(aks.get("id", ""))
    if observed_id.lower() != target["clusterId"].lower():
        raise FlexCiliumError("cluster-resource-id-mismatch")

    aks_hosts = {
        str(aks.get(field, "")).strip().lower()
        for field in ("fqdn", "privateFqdn", "azurePortalFqdn")
        if isinstance(aks.get(field), str) and aks.get(field).strip()
    }
    kube_host = runner.kubectl_context_server_host(target)
    if not aks_hosts or kube_host not in aks_hosts:
        raise FlexCiliumError("arm-kubeconfig-cluster-mismatch")
    return observed_uid, aks


def _validate_flex_label_key(key):
    if not isinstance(key, str) or not key.startswith(NODE_RESTRICTION_PREFIX) or not _valid_qualified_label_key(key):
        raise FlexCiliumError("invalid-flex-eligibility-label-key")
    return key


def _node_matches_selector(labels, selector):
    if not isinstance(labels, dict) or not isinstance(selector, dict) or not selector:
        return False
    return all(labels.get(k) == v for k, v in selector.items())


def _node_is_ready(node_item):
    status = node_item.get("status", {}) if isinstance(node_item, dict) and isinstance(node_item.get("status"), dict) else {}
    conds = status.get("conditions", []) if isinstance(status.get("conditions"), list) else []
    return any(isinstance(c, dict) and c.get("type") == "Ready" and c.get("status") == "True" for c in conds)


def _node_has_gateway_noschedule_taint(taints):
    if not isinstance(taints, list):
        return False
    return any(
        isinstance(t, dict)
        and t.get("key") == UNBOUNDED_GATEWAY_TAINT_KEY
        and t.get("effect") == "NoSchedule"
        and trimmed_nonempty(t.get("value", ""), 63)
        for t in taints
    )


def _node_has_flex_worker_markers(labels, taints, *, flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL, runtime_classes=None):
    if isinstance(labels, dict) and flex_label_key in labels:
        return True
    if isinstance(taints, list) and any(
        isinstance(t, dict) and t.get("key") == "cetirun.microsoft.com/flex" for t in taints
    ):
        return True
    if isinstance(runtime_classes, list) and isinstance(labels, dict):
        for rc in runtime_classes:
            if isinstance(rc, dict) and _node_matches_selector(labels, rc.get("nodeSelector", {})):
                return True
    return False


NON_PUBLIC_IPV4_NETWORKS = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
)


def _is_public_routable_ipv4(ip_str, *, node_internal_ips=(), disallowed_nets=()):
    """Return True iff ip_str is an IPv4 address outside LAN/RFC1918/CGNAT/link-local and cluster CIDRs."""
    addr = parse_ipv4_address(ip_str)
    if addr is None:
        return False
    if any(addr in net for net in NON_PUBLIC_IPV4_NETWORKS):
        return False
    if any(parse_ipv4_address(raw_int) == addr for raw_int in (node_internal_ips or ())):
        return False
    if any(isinstance(net, ipaddress.IPv4Network) and addr in net for net in (disallowed_nets or ())):
        return False
    return True


def _collect_disallowed_lan_nets(*, sites=None, networks=None, aks=None):
    nets = []
    seen = set()

    def _add(raw_val):
        net = parse_ipv4_cidr(raw_val)
        if net is not None and net not in seen:
            seen.add(net)
            nets.append(net)

    if isinstance(sites, list):
        for s_item in sites:
            if not isinstance(s_item, dict):
                continue
            for key in ("nodeCidrs", "localCidrs", "podCidrs"):
                for raw_c in (s_item.get(key) or []):
                    _add(raw_c)
    if isinstance(networks, dict):
        for key in ("aksNodeCIDRs", "flexNodeCIDRs", "podCIDRs", "serviceCIDRs", "managementCIDRs"):
            for raw_c in (networks.get(key) or []):
                _add(raw_c)
    if isinstance(aks, dict):
        _add(aks.get("podCidr"))
        _add(aks.get("serviceCidr"))
    return nets


def _parse_endpoint_ip_port(raw_ep, *, default_port=None):
    """Parse an advertised gateway endpoint string or dict into (ip_str, port_int_or_None) or None."""
    port_val = default_port if (type(default_port) is int and 1 <= default_port <= 65535) else None
    raw_host = ""
    if isinstance(raw_ep, str):
        token = raw_ep.strip()
        if ":" in token:
            host_part, port_part = token.rsplit(":", 1)
            if not port_part.isdigit():
                return None
            parsed_p = int(port_part)
            if not (1 <= parsed_p <= 65535):
                return None
            raw_host = host_part.strip()
            port_val = parsed_p
        else:
            raw_host = token
    elif isinstance(raw_ep, dict):
        ep_field = raw_ep.get("endpoint")
        if isinstance(ep_field, str) and ep_field.strip():
            return _parse_endpoint_ip_port(ep_field, default_port=port_val)
        raw_host = str(raw_ep.get("address") or raw_ep.get("ip") or raw_ep.get("host") or "").strip()
        if ":" in raw_host:
            host_part, port_part = raw_host.rsplit(":", 1)
            if not port_part.isdigit():
                return None
            parsed_p = int(port_part)
            if not (1 <= parsed_p <= 65535):
                return None
            raw_host = host_part.strip()
            port_val = parsed_p
        for pk in ("gatewayWireguardPort", "wireguardPort", "port"):
            if pk in raw_ep and raw_ep.get(pk) is not None:
                pv = raw_ep.get(pk)
                if type(pv) is int and 1 <= pv <= 65535:
                    port_val = pv
                else:
                    return None
                break
    else:
        return None
    if not raw_host or parse_ipv4_address(raw_host) is None:
        return None
    return (raw_host, port_val)


def _extract_gateway_pool_published_details(gp_item):
    """Extract published gateway members, advertised endpoints, ports, and peer-advertised Sites from GatewayPool.status.nodes."""
    if not isinstance(gp_item, dict):
        return [], {}, {}, {}
    gp_status = gp_item.get("status")
    if not isinstance(gp_status, dict):
        return [], {}, {}, {}
    raw_nodes = gp_status.get("nodes")
    if not isinstance(raw_nodes, list):
        return [], {}, {}, {}
    published = []
    endpoints_by_node = {}
    ports_by_node = {}
    sites_by_node = {}
    for entry in raw_nodes:
        if isinstance(entry, str) and entry.strip():
            published.append(entry.strip())
        elif isinstance(entry, dict):
            if entry.get("ready") is False or entry.get("healthy") is False:
                continue
            n_id = entry.get("name") or entry.get("nodeName") or entry.get("node")
            if not (isinstance(n_id, str) and n_id.strip()):
                continue
            n_clean = n_id.strip()
            published.append(n_clean)

            entry_port = None
            for pk in ("gatewayWireguardPort", "wireguardPort", "port"):
                pv = entry.get(pk)
                if type(pv) is int and 1 <= pv <= 65535:
                    entry_port = pv
                    break
            if entry_port is not None:
                ports_by_node[n_clean] = entry_port

            adv_site = (
                entry.get("site")
                or entry.get("siteName")
                or ((entry.get("labels") or {}).get("unbounded-cloud.io/site") if isinstance(entry.get("labels"), dict) else "")
            )
            if isinstance(adv_site, str) and adv_site.strip():
                sites_by_node[n_clean] = adv_site.strip()

            found_eps = []
            seen_eps = set()

            def _record_ep(parsed_pair):
                if parsed_pair is None or parsed_pair in seen_eps:
                    return
                seen_eps.add(parsed_pair)
                found_eps.append({"ip": parsed_pair[0], "port": parsed_pair[1]})

            for list_key in ("externalIPs", "publicIPs"):
                vals = entry.get(list_key)
                if isinstance(vals, list):
                    for v in vals:
                        _record_ep(_parse_endpoint_ip_port(v, default_port=entry_port))
            for single_key in ("externalIP", "publicIP", "endpoint", "address", "ip"):
                sv = entry.get(single_key)
                if sv is not None:
                    _record_ep(_parse_endpoint_ip_port(sv, default_port=entry_port))
            eps = entry.get("endpoints")
            if isinstance(eps, list):
                for ep in eps:
                    _record_ep(_parse_endpoint_ip_port(ep, default_port=entry_port))
            if found_eps:
                endpoints_by_node[n_clean] = found_eps
                if n_clean not in ports_by_node and type(found_eps[0].get("port")) is int:
                    ports_by_node[n_clean] = found_eps[0]["port"]
    return sorted(set(published)), endpoints_by_node, ports_by_node, sites_by_node


def _extract_gateway_pool_published_internal_endpoints(gp_item, *, disallowed_nets=()):
    """Extract per-member published internal IPv4 endpoints that same-Site peers dial from GatewayPool.status.nodes."""
    if not isinstance(gp_item, dict):
        return {}
    gp_status = gp_item.get("status")
    if not isinstance(gp_status, dict) or not isinstance(gp_status.get("nodes"), list):
        return {}
    internal_by_node = {}
    for entry in gp_status["nodes"]:
        if not isinstance(entry, dict) or entry.get("ready") is False or entry.get("healthy") is False:
            continue
        n_id = entry.get("name") or entry.get("nodeName") or entry.get("node")
        if not (isinstance(n_id, str) and n_id.strip()):
            continue
        n_clean = n_id.strip()
        entry_port = None
        for pk in ("gatewayWireguardPort", "wireguardPort", "port"):
            pv = entry.get(pk)
            if type(pv) is int and 1 <= pv <= 65535:
                entry_port = pv
                break
        found_int = []
        seen_int = set()

        def _record_int(parsed_pair):
            if parsed_pair is None or parsed_pair in seen_int:
                return
            seen_int.add(parsed_pair)
            found_int.append({"ip": parsed_pair[0], "port": parsed_pair[1]})

        for list_key in ("internalIPs", "privateIPs", "localIPs", "internalEndpoints"):
            vals = entry.get(list_key)
            if isinstance(vals, list):
                for v in vals:
                    _record_int(_parse_endpoint_ip_port(v, default_port=entry_port))
        for single_key in ("internalIP", "privateIP", "localIP", "internalEndpoint"):
            sv = entry.get(single_key)
            if sv is not None:
                _record_int(_parse_endpoint_ip_port(sv, default_port=entry_port))
        if not found_int:
            for single_key in ("endpoint", "address", "ip"):
                sv = entry.get(single_key)
                if sv is not None:
                    pair = _parse_endpoint_ip_port(sv, default_port=entry_port)
                    if pair is not None and not _is_public_routable_ipv4(pair[0], disallowed_nets=disallowed_nets):
                        _record_int(pair)
            eps = entry.get("endpoints")
            if isinstance(eps, list):
                for ep in eps:
                    pair = _parse_endpoint_ip_port(ep, default_port=entry_port)
                    if pair is not None and not _is_public_routable_ipv4(pair[0], disallowed_nets=disallowed_nets):
                        _record_int(pair)
        if found_int:
            internal_by_node[n_clean] = found_int
    return internal_by_node


def _extract_gateway_pool_published_endpoints(gp_item, *, disallowed_nets=()):
    """Extract registered gateway node names and per-node public IPv4s from GatewayPool.status.nodes."""
    published, endpoints_by_node, _, _ = _extract_gateway_pool_published_details(gp_item)
    ext_ips_by_node = {}
    for n_clean, eps in endpoints_by_node.items():
        pub_ips = sorted({
            ep["ip"]
            for ep in eps
            if isinstance(ep, dict)
            and _is_public_routable_ipv4(ep.get("ip", ""), disallowed_nets=disallowed_nets)
        })
        if pub_ips:
            ext_ips_by_node[n_clean] = pub_ips
    return published, ext_ips_by_node


def _resolve_member_selected_external_endpoints(nd, gp, *, disallowed_nets=()):
    """Resolve the selected public endpoint(s) for an External GatewayPool member.

    Returns (selected_public_endpoints, advertised_lan_only). When GatewayPool.status.nodes
    advertises explicit endpoint addresses for a member, peers dial those advertised addresses;
    do not fall back to Node.status.addresses[ExternalIP] if status.nodes advertised only LAN IPs.
    """
    n_name = nd.get("name", "") if isinstance(nd, dict) else ""
    node_int_ips = (nd.get("internalIPs") or []) if isinstance(nd, dict) else []
    pub_eps_map = gp.get("publishedEndpoints") if isinstance(gp, dict) and isinstance(gp.get("publishedEndpoints"), dict) else {}
    pub_ips_map = gp.get("publishedExternalIPs") if isinstance(gp, dict) and isinstance(gp.get("publishedExternalIPs"), dict) else {}
    pub_ports_map = gp.get("publishedPorts") if isinstance(gp, dict) and isinstance(gp.get("publishedPorts"), dict) else {}
    adv_port = pub_ports_map.get(n_name) if type(pub_ports_map.get(n_name)) is int else None

    if n_name in pub_eps_map and isinstance(pub_eps_map[n_name], list) and len(pub_eps_map[n_name]) > 0:
        first_ep = pub_eps_map[n_name][0]
        if isinstance(first_ep, dict) and _is_public_routable_ipv4(
            first_ep.get("ip", ""), node_internal_ips=node_int_ips, disallowed_nets=disallowed_nets
        ):
            return [
                {
                    "ip": first_ep["ip"],
                    "port": first_ep.get("port") if type(first_ep.get("port")) is int else adv_port,
                }
            ], False
        return [], True

    if n_name in pub_ips_map and isinstance(pub_ips_map[n_name], list) and len(pub_ips_map[n_name]) > 0:
        first_ip = pub_ips_map[n_name][0]
        if isinstance(first_ip, str) and _is_public_routable_ipv4(
            first_ip, node_internal_ips=node_int_ips, disallowed_nets=disallowed_nets
        ):
            return [{"ip": first_ip, "port": adv_port}], False
        return [], True

    node_ext_ips = (nd.get("externalIPs") or []) if isinstance(nd, dict) else []
    for ip in node_ext_ips:
        if isinstance(ip, str) and _is_public_routable_ipv4(
            ip, node_internal_ips=node_int_ips, disallowed_nets=disallowed_nets
        ):
            return [{"ip": ip, "port": adv_port}], False
    return [], False


def _extract_gateway_pool_published_nodes(gp_item):
    return _extract_gateway_pool_published_endpoints(gp_item)[0]


def _extract_site_peering_records(site_peerings_doc):
    """Extract SitePeering summary records preserving upstream default enabled=true."""
    records = []
    if not isinstance(site_peerings_doc, dict):
        return records
    for sp_item in site_peerings_doc.get("items", []):
        if not isinstance(sp_item, dict):
            continue
        sp_spec = sp_item.get("spec", {}) if isinstance(sp_item.get("spec"), dict) else {}
        sp_sites = [
            s for s in (sp_spec.get("sites") or sp_spec.get("peerSites") or [])
            if isinstance(s, str) and s
        ]
        for ep_key in ("localSite", "remoteSite", "sourceSite", "targetSite"):
            ep_val = sp_spec.get(ep_key)
            if isinstance(ep_val, str) and ep_val and ep_val not in sp_sites:
                sp_sites.append(ep_val)
        records.append({
            "name": sp_item.get("metadata", {}).get("name", ""),
            "enabled": sp_spec.get("enabled") is not False,
            "sites": sp_sites,
        })
    return records


def _parse_cm_bool_strict(cm_data, key, *, default_when_absent=None):
    if not isinstance(cm_data, dict) or key not in cm_data:
        return default_when_absent
    raw = str(cm_data.get(key, "")).strip().lower()
    if raw == "true":
        return True
    if raw == "false":
        return False
    return "invalid"


def _strip_yaml_inline_comment(line):
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def _parse_scalar_bool_token(raw):
    if type(raw) is bool:
        return raw
    if not isinstance(raw, str):
        return "invalid"
    token = raw.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        token = token[1:-1].strip()
    lowered = token.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return "invalid"


def _parse_unbounded_manage_same_site_pod_routes(cm_doc):
    """Parse node.manageSameSitePodRoutes strictly from mounted data['config.yaml'] in unbounded-net-config."""
    if not isinstance(cm_doc, dict) or not isinstance(cm_doc.get("data"), dict):
        return None
    cfg_text = cm_doc["data"].get("config.yaml")
    if not isinstance(cfg_text, str):
        return False
    stripped_doc = cfg_text.strip()
    if not stripped_doc:
        return False
    if stripped_doc.startswith("{"):
        try:
            parsed_json = json.loads(stripped_doc)
        except ValueError:
            return "invalid"
        if not isinstance(parsed_json, dict):
            return "invalid"
        node_sec = parsed_json.get("node")
        if node_sec is None:
            return False
        if not isinstance(node_sec, dict):
            return "invalid"
        if "manageSameSitePodRoutes" not in node_sec:
            return False
        return _parse_scalar_bool_token(node_sec.get("manageSameSitePodRoutes"))

    observed_values = []
    current_section = ""
    node_child_indent = None
    for raw_line in cfg_text.splitlines():
        clean_line = _strip_yaml_inline_comment(raw_line).rstrip()
        if not clean_line.strip() or clean_line.strip() in ("---", "..."):
            continue
        if clean_line[0] == "\t":
            return "invalid"
        indent = len(clean_line) - len(clean_line.lstrip(" "))
        content = clean_line.strip()
        if indent == 0:
            m_top = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", content)
            current_section = m_top.group(1) if m_top else ""
            node_child_indent = None
            if m_top and m_top.group(1) == "node" and m_top.group(2).startswith("{") and m_top.group(2).endswith("}"):
                try:
                    inline_node = json.loads(m_top.group(2))
                except ValueError:
                    return "invalid"
                if not isinstance(inline_node, dict):
                    return "invalid"
                if "manageSameSitePodRoutes" in inline_node:
                    observed_values.append(_parse_scalar_bool_token(inline_node.get("manageSameSitePodRoutes")))
            continue
        if current_section == "node":
            if node_child_indent is None:
                node_child_indent = indent
            if indent == node_child_indent:
                m_child = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", content)
                if m_child and m_child.group(1) == "manageSameSitePodRoutes":
                    observed_values.append(_parse_scalar_bool_token(m_child.group(2)))

    if not observed_values:
        # Upstream Unbounded defaults node.manageSameSitePodRoutes to false when omitted in config.yaml.
        return False
    if "invalid" in observed_values or len(set(observed_values)) > 1:
        return "invalid"
    return observed_values[0]


def _parse_unbounded_node_numeric_setting(cm_doc, candidate_keys, default_port):
    """Parse an integer port setting under `node` in data['config.yaml'] of unbounded-net-config."""
    if not isinstance(cm_doc, dict) or not isinstance(cm_doc.get("data"), dict):
        return default_port
    cfg_text = cm_doc["data"].get("config.yaml")
    if not isinstance(cfg_text, str) or not cfg_text.strip():
        return default_port
    stripped_doc = cfg_text.strip()
    if stripped_doc.startswith("{"):
        try:
            parsed_json = json.loads(stripped_doc)
        except ValueError:
            return "invalid"
        if not isinstance(parsed_json, dict):
            return "invalid"
        node_sec = parsed_json.get("node")
        if node_sec is None:
            return default_port
        if not isinstance(node_sec, dict):
            return "invalid"
        for pk in candidate_keys:
            if pk in node_sec and node_sec[pk] is not None:
                pv = node_sec[pk]
                if type(pv) is int and 1 <= pv <= 65535:
                    return pv
                return "invalid"
        return default_port

    observed_ports = []
    current_section = ""
    node_child_indent = None
    for raw_line in cfg_text.splitlines():
        clean_line = _strip_yaml_inline_comment(raw_line).rstrip()
        if not clean_line.strip() or clean_line.strip() in ("---", "..."):
            continue
        if clean_line[0] == "\t":
            return "invalid"
        indent = len(clean_line) - len(clean_line.lstrip(" "))
        content = clean_line.strip()
        if indent == 0:
            m_top = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", content)
            current_section = m_top.group(1) if m_top else ""
            node_child_indent = None
            if m_top and m_top.group(1) == "node" and m_top.group(2).startswith("{") and m_top.group(2).endswith("}"):
                try:
                    inline_node = json.loads(m_top.group(2))
                except ValueError:
                    return "invalid"
                if isinstance(inline_node, dict):
                    for pk in candidate_keys:
                        if pk in inline_node and inline_node[pk] is not None:
                            pv = inline_node[pk]
                            observed_ports.append(pv if (type(pv) is int and 1 <= pv <= 65535) else "invalid")
                            break
            continue
        if current_section == "node":
            if node_child_indent is None:
                node_child_indent = indent
            if indent == node_child_indent:
                m_child = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", content)
                if m_child and m_child.group(1) in candidate_keys:
                    tok = m_child.group(2).strip().strip("'\"")
                    if tok.isdigit() and 1 <= int(tok) <= 65535:
                        observed_ports.append(int(tok))
                    else:
                        observed_ports.append("invalid")
    if not observed_ports:
        return default_port
    if "invalid" in observed_ports or len(set(observed_ports)) > 1:
        return "invalid"
    return observed_ports[0]


def _parse_unbounded_same_site_wireguard_port(cm_doc):
    """Parse configured node WireGuard mesh listen port from data['config.yaml'] (defaults to 51820)."""
    return _parse_unbounded_node_numeric_setting(
        cm_doc, ("sameSiteWireguardPort", "wireguardPort", "listenPort"), DEFAULT_UNBOUNDED_SAME_SITE_PORT
    )


def _parse_unbounded_node_healthcheck_port(cm_doc):
    """Parse configured node tunnel health-check UDP port from data['config.yaml'] (defaults to 9997)."""
    return _parse_unbounded_node_numeric_setting(
        cm_doc, ("healthCheckPort", "healthCheckUdpPort"), DEFAULT_UNBOUNDED_HEALTHCHECK_PORT
    )


def _is_dedicated_flex_gateway_node_item(item, *, flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL, internal_gw_selectors=None):
    meta = item.get("metadata", {}) if isinstance(item.get("metadata"), dict) else {}
    labels = meta.get("labels", {}) if isinstance(meta.get("labels"), dict) else {}
    spec = item.get("spec", {}) if isinstance(item.get("spec"), dict) else {}
    taints = spec.get("taints", []) if isinstance(spec.get("taints"), list) else []
    if _node_has_flex_worker_markers(labels, taints, flex_label_key=flex_label_key):
        return False
    if any(_node_matches_selector(labels, sel) for sel in (internal_gw_selectors or [])):
        return True
    provider_id = str(spec.get("providerID", ""))
    has_gw_taint = any(isinstance(t, dict) and t.get("key") == UNBOUNDED_GATEWAY_TAINT_KEY for t in taints)
    return has_gw_taint and not provider_id.lower().startswith("azure://")


def _daemonset_pod_label_selector(daemonsets_doc, ds_name):
    """Classify a DaemonSet's pod selector as ('exact', selector_str), ('unspecified', None), or ('unsupported', None)."""
    items = daemonsets_doc.get("items") if isinstance(daemonsets_doc, dict) else None
    if not isinstance(items, list):
        return ("unspecified", None)
    for item in items:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        if meta.get("name") != ds_name:
            continue
        spec = item.get("spec")
        if spec is None:
            return ("unspecified", None)
        if not isinstance(spec, dict):
            return ("unsupported", None)
        if "selector" not in spec or spec["selector"] is None:
            return ("unspecified", None)
        selector = spec["selector"]
        if not isinstance(selector, dict) or not selector:
            return ("unsupported", None)
        if any(k not in ("matchLabels", "matchExpressions") for k in selector):
            return ("unsupported", None)
        match_exprs = selector.get("matchExpressions")
        if match_exprs is not None and not (isinstance(match_exprs, list) and len(match_exprs) == 0):
            return ("unsupported", None)
        match_labels = selector.get("matchLabels")
        if (
            isinstance(match_labels, dict)
            and match_labels
            and all(
                _valid_qualified_label_key(k)
                and isinstance(v, str)
                and 0 < len(v) <= 63
                and LABEL_VALUE_RE.fullmatch(v) is not None
                for k, v in match_labels.items()
            )
        ):
            return ("exact", ",".join(f"{k}={v}" for k, v in sorted(match_labels.items())))
        return ("unsupported", None)
    return ("unspecified", None)


def _has_platform_v2_configmap(cms_doc):
    """Return True iff cms_doc contains at least one ConfigMap with a version=='v2' platform.json."""
    items = cms_doc.get("items") if isinstance(cms_doc, dict) else None
    if not isinstance(items, list):
        return False
    for cm_item in items:
        if not isinstance(cm_item, dict):
            continue
        cm_d = cm_item.get("data") if isinstance(cm_item.get("data"), dict) else {}
        raw_plat = cm_d.get("platform.json")
        if not isinstance(raw_plat, str) or not raw_plat.strip():
            continue
        try:
            plat_doc = json.loads(raw_plat)
        except (ValueError, RecursionError):
            continue
        if isinstance(plat_doc, dict) and plat_doc.get("version") == "v2" and isinstance(plat_doc.get("pools"), dict):
            return True
    return False


def _node_pod_cidr(spec):
    cidrs = spec.get("podCIDRs")
    return spec.get("podCIDR") or (cidrs[0] if isinstance(cidrs, list) and cidrs else "")


def _collect_pod_addresses(target, runner, nodes):
    # Project only address ownership. Full Pod specs can contain sensitive values.
    fields = (
        "metadata.namespace", "metadata.name", "spec.nodeName", "spec.hostNetwork",
        "status.phase", "status.podIP", "status.podIPs[*].ip",
    )
    projection = 'jsonpath={range .items[*]}' + r'{"\t"}'.join("{." + field + "}" for field in fields) + r'{"\n"}{end}'
    command = runner.kubectl_command(target, ["get", "pods", "-A", "-o", projection])
    rows = runner.run_command(command).splitlines()
    if not rows:
        raise FlexCiliumError("missing-pod-address-inventory")
    by_node = {node["name"]: [] for node in nodes}
    for row in rows:
        values = row.split("\t")
        if len(values) != len(fields):
            raise FlexCiliumError("invalid-pod-address-inventory")
        namespace, pod, node, host_network, phase, primary, addresses = values
        if host_network == "true" or phase in ("Failed", "Succeeded"):
            continue
        ips = set(primary.split()) | set(addresses.split())
        if ips and node not in by_node:
            raise FlexCiliumError("pod-address-node-not-in-inventory")
        for ip in sorted(ips):
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError as error:
                raise FlexCiliumError("invalid-pod-address-inventory") from error
            if addr.version == 4:
                by_node[node].append({"namespace": namespace, "pod": pod, "ip": ip})
    for node in nodes:
        node["podAddresses"] = by_node[node["name"]]


def _collect_router_addresses(target, runner, nodes):
    # Cilium publishes the addresses of its own router interface as CiliumInternalIP.
    projection = (
        r'jsonpath={range .items[*]}{.metadata.name}{"\t"}'
        r'{.spec.addresses[?(@.type=="CiliumInternalIP")].ip}{"\n"}{end}'
    )
    command = runner.kubectl_command(target, ["get", "ciliumnodes.cilium.io", "-o", projection])
    by_node = {}
    for row in runner.run_command(command).splitlines():
        name, _, addresses = row.partition("\t")
        by_node[name] = [ip for ip in addresses.split() if parse_ipv4_address(ip) is not None]
    for node in nodes:
        node["routerAddresses"] = by_node.get(node["name"], [])


def collect_live_snapshot(target, runner, *, measurements=None, flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL):
    """Collect a read-only cluster snapshot using explicit target flags and optional measurements.

    Kubernetes and Azure APIs remain authoritative for cluster identity, versions, AKS/Unbounded/Cilium
    settings, nodes, RuntimeClasses, CSI drivers, and Pod/Service CIDRs. External host/network
    measurements that Kubernetes/ARM do not expose (firewall reachability, measured underlay Path MTU,
    Flex host kernel modules / iptables-nft / unbounded0 BPF coexistence checks, observed Cilium
    health counters, and non-Azure Flex/management CIDRs) are merged from explicit measurements
    input without fabricating defaults.
    """
    flex_label_key = _validate_flex_label_key(flex_label_key)
    if measurements is not None and not isinstance(measurements, dict):
        raise FlexCiliumError("invalid-measurements-file")

    observed_uid, aks = _verify_live_cluster_identity(target, runner)
    version_doc = runner.kubectl_json(target, ["get", "--raw", "/version"])
    cilium_cm = runner.kubectl_json(
        target, ["get", "configmap", "cilium-config", "-n", "kube-system", "-o", "json"]
    )
    nodes_doc = runner.kubectl_json(target, ["get", "nodes", "-o", "json"])
    csi_doc = runner.kubectl_json(target, ["get", "csidrivers", "-o", "json"])
    daemonsets_doc = runner.kubectl_json(target, ["get", "daemonsets", "-n", "kube-system", "-o", "json"])
    deployments_doc = runner.kubectl_json(target, ["get", "deployments", "-n", "kube-system", "-o", "json"])
    runtime_classes_doc = runner.kubectl_get_absent_ok(target, ["get", "runtimeclasses", "-o", "json"]) or {}
    storage_classes_doc = runner.kubectl_get_absent_ok(target, ["get", "storageclasses", "-o", "json"]) or {}
    nfs_ctrl_pods_doc = (
        runner.kubectl_get_absent_ok(
            target, ["get", "pods", "-n", "kube-system", "-l", "app=csi-nfs-controller", "-o", "json"]
        )
        or {}
    )
    nfs_node_pods_doc = (
        runner.kubectl_get_absent_ok(
            target, ["get", "pods", "-n", "kube-system", "-l", "app=csi-nfs-node", "-o", "json"]
        )
        or {}
    )
    cilium_pods_doc = (
        runner.kubectl_get_absent_ok(
            target, ["get", "pods", "-n", "kube-system", "-l", "k8s-app=cilium", "-o", "json"]
        )
        or {}
    )
    kp_sel_mode, kp_selector = _daemonset_pod_label_selector(daemonsets_doc, "kube-proxy")
    if kp_sel_mode == "exact":
        kp_pods_doc = (
            runner.kubectl_get_absent_ok(
                target, ["get", "pods", "-n", "kube-system", "-l", kp_selector, "-o", "json"]
            )
            or {}
        )
    elif kp_sel_mode == "unspecified":
        kp_pods_doc = (
            runner.kubectl_get_absent_ok(
                target, ["get", "pods", "-n", "kube-system", "-l", "k8s-app=kube-proxy", "-o", "json"]
            )
            or {}
        )
        ds_items = daemonsets_doc.get("items") if isinstance(daemonsets_doc, dict) else None
        if not kp_pods_doc.get("items") and isinstance(ds_items, list) and any(
            isinstance(item, dict)
            and isinstance(item.get("metadata"), dict)
            and item["metadata"].get("name") == "kube-proxy"
            for item in ds_items
        ):
            kp_pods_doc = (
                runner.kubectl_get_absent_ok(
                    target, ["get", "pods", "-n", "kube-system", "-l", "component=kube-proxy", "-o", "json"]
                )
                or kp_pods_doc
            )
    else:
        kp_pods_doc = {}
    unbounded_ds_doc = (
        runner.kubectl_get_absent_ok(target, ["get", "daemonsets", "-n", "unbounded-system", "-o", "json"]) or {}
    )
    unbounded_deploy_doc = (
        runner.kubectl_get_absent_ok(target, ["get", "deployments", "-n", "unbounded-system", "-o", "json"]) or {}
    )
    unbounded_pods_doc = (
        runner.kubectl_get_absent_ok(target, ["get", "pods", "-n", "unbounded-system", "-o", "json"]) or {}
    )
    unbounded_cfg_cm = (
        runner.kubectl_get_absent_ok(
            target, ["get", "configmap", "unbounded-net-config", "-n", "unbounded-system", "-o", "json"]
        )
        or {}
    )
    sites_doc = (
        runner.kubectl_get_absent_ok(target, ["get", "sites.unbounded-cloud.io", "-o", "json"]) or {}
    )
    gw_pools_doc = (
        runner.kubectl_get_absent_ok(target, ["get", "gatewaypools.net.unbounded-cloud.io", "-o", "json"]) or {}
    )
    gw_assign_doc = (
        runner.kubectl_get_absent_ok(
            target, ["get", "sitegatewaypoolassignments.net.unbounded-cloud.io", "-o", "json"]
        )
        or {}
    )
    gw_peerings_doc = (
        runner.kubectl_get_absent_ok(target, ["get", "gatewaypoolpeerings.net.unbounded-cloud.io", "-o", "json"]) or {}
    )
    site_peerings_doc = (
        runner.kubectl_get_absent_ok(target, ["get", "sitepeerings.net.unbounded-cloud.io", "-o", "json"]) or {}
    )
    gw_pool_nodes_doc = (
        runner.kubectl_get_absent_ok(target, ["get", "gatewaypoolnodes.net.unbounded-cloud.io", "-o", "json"]) or {}
    )
    gw_pool_nodes_observed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cetirun_cms_doc = (
        runner.kubectl_get_absent_ok(target, ["get", "configmaps", "-n", "cetirun-system", "-o", "json"])
        or {}
    )
    if not _has_platform_v2_configmap(cetirun_cms_doc):
        legacy_cms_doc = (
            runner.kubectl_get_absent_ok(target, ["get", "configmaps", "-n", "cetirun", "-o", "json"]) or {}
        )
        if _has_platform_v2_configmap(legacy_cms_doc):
            cetirun_cms_doc = legacy_cms_doc

    cilium_data = cilium_cm.get("data", {}) if isinstance(cilium_cm.get("data"), dict) else {}
    aks_network = aks.get("networkProfile", {}) if isinstance(aks.get("networkProfile"), dict) else {}
    mesh = aks.get("serviceMeshProfile", {}) if isinstance(aks.get("serviceMeshProfile"), dict) else {}
    istio = mesh.get("istio", {}) if isinstance(mesh.get("istio"), dict) else {}
    istio_components = istio.get("components", {}) if isinstance(istio.get("components"), dict) else {}
    auto_upgrade = aks.get("autoUpgradeProfile", {}) if isinstance(aks.get("autoUpgradeProfile"), dict) else {}
    agent_pools = aks.get("agentPoolProfiles", []) if isinstance(aks.get("agentPoolProfiles"), list) else []

    ds_by_name = {
        item.get("metadata", {}).get("name", ""): item
        for item in daemonsets_doc.get("items", [])
        if isinstance(item, dict) and item.get("metadata", {}).get("name")
    }
    deploy_by_name = {
        item.get("metadata", {}).get("name", ""): item
        for item in deployments_doc.get("items", [])
        if isinstance(item, dict) and item.get("metadata", {}).get("name")
    }
    unbounded_ds_by_name = {
        item.get("metadata", {}).get("name", ""): item
        for item in unbounded_ds_doc.get("items", [])
        if isinstance(item, dict) and item.get("metadata", {}).get("name")
    }
    unbounded_deploy_by_name = {
        item.get("metadata", {}).get("name", ""): item
        for item in unbounded_deploy_doc.get("items", [])
        if isinstance(item, dict) and item.get("metadata", {}).get("name")
    }
    ds_names = set(ds_by_name)
    deploy_names = set(deploy_by_name)
    unbounded_ds_names = set(unbounded_ds_by_name)
    unbounded_deploy_names = set(unbounded_deploy_by_name)
    csi_names = sorted({
        item.get("metadata", {}).get("name", "")
        for item in csi_doc.get("items", [])
        if isinstance(item, dict) and item.get("metadata", {}).get("name")
    })

    raw_gw_pools = [item for item in gw_pools_doc.get("items", []) if isinstance(item, dict)]
    internal_gw_selectors = [
        item.get("spec", {}).get("nodeSelector", {})
        for item in raw_gw_pools
        if isinstance(item.get("spec"), dict)
        and item["spec"].get("type") == "Internal"
        and isinstance(item["spec"].get("nodeSelector"), dict)
        and item["spec"].get("nodeSelector")
    ]

    flex_nodes = []
    flex_gateway_nodes = []
    aks_nodes = []
    all_node_records = []
    for item in nodes_doc.get("items", []):
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata", {}) if isinstance(item.get("metadata"), dict) else {}
        labels = meta.get("labels", {}) if isinstance(meta.get("labels"), dict) else {}
        annotations = meta.get("annotations", {}) if isinstance(meta.get("annotations"), dict) else {}
        spec = item.get("spec", {}) if isinstance(item.get("spec"), dict) else {}
        status = item.get("status", {}) if isinstance(item.get("status"), dict) else {}
        taints = spec.get("taints", []) if isinstance(spec.get("taints"), list) else []
        node_info = status.get("nodeInfo", {}) if isinstance(status.get("nodeInfo"), dict) else {}
        addresses = [
            addr.get("address")
            for addr in status.get("addresses", [])
            if isinstance(addr, dict) and addr.get("type") == "InternalIP" and isinstance(addr.get("address"), str)
        ]
        external_ips = [
            addr.get("address")
            for addr in status.get("addresses", [])
            if isinstance(addr, dict) and addr.get("type") == "ExternalIP" and isinstance(addr.get("address"), str) and addr.get("address").strip()
        ]
        record = {
            "name": meta.get("name", ""),
            "labels": labels,
            "annotations": annotations,
            "taints": taints,
            "providerID": spec.get("providerID", ""),
            "podCIDR": _node_pod_cidr(spec),
            "ready": _node_is_ready(item),
            "kernelVersion": node_info.get("kernelVersion", ""),
            "internalIPs": addresses,
            "externalIPs": external_ips,
        }
        all_node_records.append(record)
        if _is_dedicated_flex_gateway_node_item(
            item, flex_label_key=flex_label_key, internal_gw_selectors=internal_gw_selectors
        ):
            flex_gateway_nodes.append(record)
        elif _is_flex_node_item(item, flex_label_key=flex_label_key, internal_gw_selectors=internal_gw_selectors):
            record["eligibilityLabelKey"] = flex_label_key
            flex_nodes.append(record)
        else:
            aks_nodes.append(record)

    _collect_pod_addresses(target, runner, all_node_records)
    _collect_router_addresses(target, runner, all_node_records)
    flex_node_names = {node["name"] for node in flex_nodes if node.get("name")}
    flex_gw_node_names = {node["name"] for node in flex_gateway_nodes if node.get("name")}
    aks_system_nodes = {
        node["name"]
        for node in aks_nodes
        if node.get("name") and node.get("labels", {}).get("kubernetes.azure.com/mode") == "system"
    }
    runtime_classes = []
    for rc in runtime_classes_doc.get("items", []):
        if not isinstance(rc, dict):
            continue
        rc_name = rc.get("metadata", {}).get("name", "")
        scheduling = rc.get("scheduling", {}) if isinstance(rc.get("scheduling"), dict) else {}
        node_selector = scheduling.get("nodeSelector", {}) if isinstance(scheduling.get("nodeSelector"), dict) else {}
        tolerations = scheduling.get("tolerations", []) if isinstance(scheduling.get("tolerations"), list) else []
        is_flex_rc = flex_label_key in node_selector or any(
            isinstance(t, dict) and t.get("key") == "cetirun.microsoft.com/flex" for t in tolerations
        )
        if rc_name and is_flex_rc:
            runtime_classes.append({
                "name": rc_name,
                "handler": rc.get("handler", ""),
                "nodeSelector": node_selector,
                "tolerations": tolerations,
            })

    nfs_ctrl_pods = [
        pod for pod in nfs_ctrl_pods_doc.get("items", []) if isinstance(pod, dict)
    ]
    nfs_controller_on_flex = any(
        isinstance(pod.get("spec"), dict) and pod["spec"].get("nodeName") in (flex_node_names | flex_gw_node_names)
        for pod in nfs_ctrl_pods
    )
    nfs_controller_non_system = [
        pod.get("metadata", {}).get("name", "<unnamed>")
        for pod in nfs_ctrl_pods
        if not (isinstance(pod.get("spec"), dict) and pod["spec"].get("nodeName") in aks_system_nodes)
    ]
    nfs_controller_ready_on_system = (
        len(nfs_ctrl_pods) > 0
        and len(nfs_controller_non_system) == 0
        and any(
            isinstance(pod.get("spec"), dict)
            and pod["spec"].get("nodeName") in aks_system_nodes
            and _pod_is_ready(pod)
            for pod in nfs_ctrl_pods
        )
    )

    nfs_node_pods = [
        pod for pod in nfs_node_pods_doc.get("items", []) if isinstance(pod, dict)
    ]
    ready_nfs_node_flex = {
        pod["spec"].get("nodeName")
        for pod in nfs_node_pods
        if isinstance(pod.get("spec"), dict)
        and pod["spec"].get("nodeName") in flex_node_names
        and _pod_is_ready(pod)
    }
    missing_nfs_node_flex = sorted(flex_node_names - ready_nfs_node_flex)
    nfs_node_ready_on_flex = bool(flex_node_names) and len(missing_nfs_node_flex) == 0

    active_cnis = []
    if "cilium" in ds_names:
        active_cnis.append("cilium")
    if "azure-cns" in ds_names or "azure-cni" in ds_names:
        active_cnis.append("azure-cni")
    if "calico-node" in ds_names:
        active_cnis.append("calico")

    kpr_raw = str(cilium_data.get("kube-proxy-replacement", "")).lower()
    kpr_enabled = kpr_raw == "true"
    has_unbounded_kp_ds = "unbounded-net-kube-proxy" in ds_names or any(
        name == "unbounded-net-kube-proxy" or name.startswith("unbounded-net-kube-proxy-")
        for name in unbounded_ds_names
    )
    service_owners = []
    if kpr_enabled:
        service_owners.append("cilium-kube-proxy-replacement")
    if "kube-proxy" in ds_names:
        service_owners.append("kube-proxy")
    if has_unbounded_kp_ds:
        service_owners.append("unbounded-net-kube-proxy")

    aks_node_names = {node["name"] for node in aks_nodes if node.get("name")}
    expected_flex_service_nodes = flex_node_names | flex_gw_node_names
    expected_cilium_nodes = aks_node_names | expected_flex_service_nodes
    cilium_pods = [pod for pod in cilium_pods_doc.get("items", []) if isinstance(pod, dict)]
    ready_cilium_nodes = {
        pod["spec"].get("nodeName")
        for pod in cilium_pods
        if isinstance(pod.get("spec"), dict)
        and not (isinstance(pod.get("metadata"), dict) and pod["metadata"].get("deletionTimestamp"))
        and str((pod.get("status") or {}).get("phase", "")) not in ("Succeeded", "Failed")
        and pod["spec"].get("nodeName") in expected_cilium_nodes
        and _pod_is_ready(pod)
    }
    missing_cilium_nodes = sorted(expected_cilium_nodes - ready_cilium_nodes)
    cilium_ready_on_all_nodes = bool(aks_node_names) and bool(flex_node_names) and len(missing_cilium_nodes) == 0

    kp_pods = [pod for pod in kp_pods_doc.get("items", []) if isinstance(pod, dict)]
    active_kp_pods = [
        pod for pod in kp_pods
        if isinstance(pod.get("spec"), dict)
        and pod["spec"].get("nodeName")
        and not (isinstance(pod.get("metadata"), dict) and pod["metadata"].get("deletionTimestamp"))
        and str((pod.get("status") or {}).get("phase", "")) not in ("Succeeded", "Failed")
    ]
    scheduled_kp_nodes = {pod["spec"]["nodeName"] for pod in active_kp_pods}
    ready_kp_nodes = {pod["spec"]["nodeName"] for pod in active_kp_pods if _pod_is_ready(pod)}

    unbounded_pods = [pod for pod in unbounded_pods_doc.get("items", []) if isinstance(pod, dict)]
    unbounded_kp_pods = [
        pod for pod in unbounded_pods
        if str(pod.get("metadata", {}).get("name", "")).startswith("unbounded-net-kube-proxy")
        or str(pod.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/name", "")).startswith("unbounded-net-kube-proxy")
    ]
    active_unb_kp_pods = [
        pod for pod in unbounded_kp_pods
        if isinstance(pod.get("spec"), dict)
        and pod["spec"].get("nodeName")
        and not (isinstance(pod.get("metadata"), dict) and pod["metadata"].get("deletionTimestamp"))
        and str((pod.get("status") or {}).get("phase", "")) not in ("Succeeded", "Failed")
    ]
    scheduled_unb_kp_nodes = {pod["spec"]["nodeName"] for pod in active_unb_kp_pods}
    ready_unbounded_kp_nodes = {pod["spec"]["nodeName"] for pod in active_unb_kp_pods if _pod_is_ready(pod)}

    overlapping_proxy_nodes = sorted(
        (scheduled_kp_nodes & scheduled_unb_kp_nodes)
        | (scheduled_kp_nodes & expected_flex_service_nodes)
        | (scheduled_unb_kp_nodes & aks_node_names)
    )
    missing_aks_kp_nodes = sorted(aks_node_names - ready_kp_nodes)
    missing_flex_unb_kp_nodes = sorted(expected_flex_service_nodes - ready_unbounded_kp_nodes)

    kp_ds = ds_by_name.get("kube-proxy")
    kp_ds_status = kp_ds.get("status", {}) if isinstance(kp_ds, dict) and isinstance(kp_ds.get("status"), dict) else {}
    kp_desired = int(kp_ds_status.get("desiredNumberScheduled", 0) or 0)
    kp_ready_cnt = int(kp_ds_status.get("numberReady", 0) or 0)
    kp_unavail = int(kp_ds_status.get("numberUnavailable", 0) or 0)
    aks_service_owner_present = (
        "kube-proxy" in ds_names
        and not kpr_enabled
        and kp_desired > 0
        and kp_ready_cnt == kp_desired
        and kp_unavail == 0
        and bool(aks_node_names)
        and len(missing_aks_kp_nodes) == 0
        and len(overlapping_proxy_nodes) == 0
    )

    flex_service_owner_present = bool(
        flex_node_names
        and has_unbounded_kp_ds
        and not kpr_enabled
        and len(missing_flex_unb_kp_nodes) == 0
        and len(overlapping_proxy_nodes) == 0
    )

    unbounded_components = sorted(
        name for name in (ds_names | deploy_names | unbounded_ds_names | unbounded_deploy_names) if "unbounded" in name
    )

    # Unbounded-Net workloads, Sites, GatewayPools, Assignments, and Peerings
    unbounded_ctrl_deploy = unbounded_deploy_by_name.get("unbounded-net-controller")
    unbounded_node_ds = unbounded_ds_by_name.get("unbounded-net-node")
    unbounded_ctrl_meta = (
        unbounded_ctrl_deploy.get("metadata", {})
        if isinstance(unbounded_ctrl_deploy, dict) and isinstance(unbounded_ctrl_deploy.get("metadata"), dict)
        else {}
    )
    unbounded_ctrl_status = (
        unbounded_ctrl_deploy.get("status", {})
        if isinstance(unbounded_ctrl_deploy, dict) and isinstance(unbounded_ctrl_deploy.get("status"), dict)
        else {}
    )
    unbounded_ctrl_spec_rep = (
        int(unbounded_ctrl_deploy.get("spec", {}).get("replicas", 1) or 1)
        if isinstance(unbounded_ctrl_deploy, dict) and isinstance(unbounded_ctrl_deploy.get("spec"), dict)
        else 0
    )
    unbounded_ctrl_avail = int(unbounded_ctrl_status.get("availableReplicas", 0) or 0)
    unbounded_ctrl_updated = (
        int(unbounded_ctrl_status.get("updatedReplicas", unbounded_ctrl_avail) or 0)
        if "updatedReplicas" in unbounded_ctrl_status
        else unbounded_ctrl_avail
    )
    unbounded_ctrl_gen_ok = (
        "generation" not in unbounded_ctrl_meta
        or "observedGeneration" not in unbounded_ctrl_status
        or int(unbounded_ctrl_status.get("observedGeneration", 0) or 0) >= int(unbounded_ctrl_meta.get("generation", 0) or 0)
    )
    unbounded_ctrl_pods = [
        pod for pod in unbounded_pods
        if pod.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/name") == "unbounded-net-controller"
        or str(pod.get("metadata", {}).get("name", "")).startswith("unbounded-net-controller")
    ]
    active_unbounded_ctrl_pods = [
        pod for pod in unbounded_ctrl_pods
        if not (isinstance(pod.get("metadata"), dict) and pod["metadata"].get("deletionTimestamp"))
        and str((pod.get("status") or {}).get("phase", "")) not in ("Succeeded", "Failed")
    ]
    unbounded_ctrl_pods_ready = (
        not unbounded_ctrl_pods
        or (
            len(active_unbounded_ctrl_pods) >= unbounded_ctrl_spec_rep
            and all(_pod_is_ready(pod) for pod in active_unbounded_ctrl_pods)
        )
    )
    unbounded_ctrl_ready = (
        isinstance(unbounded_ctrl_deploy, dict)
        and unbounded_ctrl_spec_rep >= 1
        and unbounded_ctrl_gen_ok
        and unbounded_ctrl_updated >= unbounded_ctrl_spec_rep
        and unbounded_ctrl_avail >= unbounded_ctrl_spec_rep
        and unbounded_ctrl_pods_ready
    )
    unbounded_node_meta = (
        unbounded_node_ds.get("metadata", {})
        if isinstance(unbounded_node_ds, dict) and isinstance(unbounded_node_ds.get("metadata"), dict)
        else {}
    )
    unbounded_node_status = (
        unbounded_node_ds.get("status", {})
        if isinstance(unbounded_node_ds, dict) and isinstance(unbounded_node_ds.get("status"), dict)
        else {}
    )
    unbounded_node_desired = int(unbounded_node_status.get("desiredNumberScheduled", 0) or 0)
    unbounded_node_ready_cnt = int(unbounded_node_status.get("numberReady", 0) or 0)
    unbounded_node_unavail = int(unbounded_node_status.get("numberUnavailable", 0) or 0)
    unbounded_node_updated = (
        int(unbounded_node_status.get("updatedNumberScheduled", unbounded_node_ready_cnt) or 0)
        if "updatedNumberScheduled" in unbounded_node_status
        else unbounded_node_ready_cnt
    )
    unbounded_node_gen_ok = (
        "generation" not in unbounded_node_meta
        or "observedGeneration" not in unbounded_node_status
        or int(unbounded_node_status.get("observedGeneration", 0) or 0) >= int(unbounded_node_meta.get("generation", 0) or 0)
    )
    unbounded_node_pods = [
        pod for pod in unbounded_pods
        if pod.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/name") == "unbounded-net-node"
        or str(pod.get("metadata", {}).get("name", "")).startswith("unbounded-net-node")
    ]
    ready_unbounded_node_hosts = {
        pod["spec"].get("nodeName")
        for pod in unbounded_node_pods
        if isinstance(pod.get("spec"), dict)
        and not (isinstance(pod.get("metadata"), dict) and pod["metadata"].get("deletionTimestamp"))
        and str((pod.get("status") or {}).get("phase", "")) not in ("Succeeded", "Failed")
        and _pod_is_ready(pod)
        and pod["spec"].get("nodeName")
    }
    expected_unbounded_hosts = {n["name"] for n in all_node_records if n.get("name")}
    unbounded_node_ds_ready = (
        isinstance(unbounded_node_ds, dict)
        and unbounded_node_desired > 0
        and unbounded_node_gen_ok
        and unbounded_node_updated >= unbounded_node_desired
        and unbounded_node_unavail == 0
        and unbounded_node_ready_cnt == unbounded_node_desired
        and (not expected_unbounded_hosts or expected_unbounded_hosts.issubset(ready_unbounded_node_hosts))
    )

    sites_summary = []
    for s_item in sites_doc.get("items", []):
        if not isinstance(s_item, dict):
            continue
        s_name = s_item.get("metadata", {}).get("name", "")
        s_spec = s_item.get("spec", {}) if isinstance(s_item.get("spec"), dict) else {}
        s_hc_raw = s_spec.get("healthCheckSettings")
        if s_hc_raw is None:
            s_hc_enabled = True
            s_hc_port = None
        elif not isinstance(s_hc_raw, dict):
            s_hc_enabled = "invalid"
            s_hc_port = None
        else:
            s_hc_enabled = (
                _parse_scalar_bool_token(s_hc_raw.get("enabled"))
                if "enabled" in s_hc_raw and s_hc_raw.get("enabled") is not None
                else True
            )
            raw_shp = s_hc_raw.get("port") if s_hc_raw.get("port") is not None else s_hc_raw.get("udpPort")
            if raw_shp is None:
                s_hc_port = None
            elif type(raw_shp) is int and 1 <= raw_shp <= 65535:
                s_hc_port = raw_shp
            else:
                s_hc_port = "invalid"
        pca_list = s_spec.get("podCidrAssignments", []) if isinstance(s_spec.get("podCidrAssignments"), list) else []
        s_non_masq, s_masq_en = _extract_non_masquerade_spec(s_spec)
        sites_summary.append({
            "name": s_name,
            "manageCniPlugin": s_spec.get("manageCniPlugin"),
            "tunnelProtocol": str(s_spec.get("tunnelProtocol") or ""),
            "healthCheckEnabled": s_hc_enabled,
            **({"healthCheckPort": s_hc_port} if s_hc_port is not None else {}),
            "assignmentEnabled": bool(pca_list) and all(
                isinstance(a, dict) and a.get("assignmentEnabled") is True for a in pca_list
            ),
            "nodeCidrs": [c for c in (s_spec.get("nodeCidrs") or []) if isinstance(c, str)],
            "podCidrs": [
                c
                for a in pca_list
                if isinstance(a, dict)
                for c in (a.get("cidrBlocks") or [])
                if isinstance(c, str)
            ],
            "localCidrs": [c for c in (s_spec.get("localCidrs") or []) if isinstance(c, str)],
            **({"nonMasqueradeCidrs": s_non_masq} if s_non_masq else {}),
            **({"masqueradeEnabled": False} if not s_masq_en else {}),
        })

    arm_system_pools = {
        str(p.get("name") or "")
        for p in agent_pools
        if isinstance(p, dict) and str(p.get("mode") or "").lower() == "system"
    }
    arm_user_pools = {
        str(p.get("name") or "")
        for p in agent_pools
        if isinstance(p, dict) and str(p.get("mode") or "").lower() == "user"
    }

    gpn_companions_by_pool = _extract_gateway_pool_node_companions(gw_pool_nodes_doc)
    gw_pools_summary = []
    for gp_item in raw_gw_pools:
        gp_name = gp_item.get("metadata", {}).get("name", "")
        gp_spec = gp_item.get("spec", {}) if isinstance(gp_item.get("spec"), dict) else {}
        gp_sel = gp_spec.get("nodeSelector", {}) if isinstance(gp_spec.get("nodeSelector"), dict) else {}
        hc = gp_spec.get("healthCheckSettings", {}) if isinstance(gp_spec.get("healthCheckSettings"), dict) else {}
        matched = [n for n in all_node_records if _node_matches_selector(n.get("labels", {}), gp_sel)]
        worker_overlap_nodes = sorted(
            n["name"]
            for n in matched
            if n.get("name")
            and _node_has_flex_worker_markers(
                n.get("labels", {}),
                n.get("taints", []),
                flex_label_key=flex_label_key,
                runtime_classes=runtime_classes,
            )
        )
        untainted_gw_nodes = sorted(
            n["name"]
            for n in matched
            if n.get("name") and not _node_has_gateway_noschedule_taint(n.get("taints", []))
        )
        system_pool_gw_nodes = sorted(
            n["name"]
            for n in matched
            if n.get("name")
            and (
                str(n.get("labels", {}).get("kubernetes.azure.com/mode", "")).lower() == "system"
                or str(n.get("labels", {}).get("kubernetes.azure.com/agentpool", "")) in arm_system_pools
            )
        )
        published_gw_nodes, published_gw_eps, published_gw_ports, published_gw_sites = _extract_gateway_pool_published_details(
            gp_item
        )
        live_disallowed_nets = _collect_disallowed_lan_nets(sites=sites_summary, aks=aks_network)
        published_gw_int_eps = _extract_gateway_pool_published_internal_endpoints(
            gp_item, disallowed_nets=live_disallowed_nets
        )
        hc_port_raw = hc.get("port") if hc.get("port") is not None else hc.get("udpPort")
        hc_port = hc_port_raw if (type(hc_port_raw) is int and 1 <= hc_port_raw <= 65535) else DEFAULT_UNBOUNDED_HEALTHCHECK_PORT
        published_gw_ext_ips = {}
        node_int_by_name = {n["name"]: (n.get("internalIPs") or []) for n in all_node_records if n.get("name")}
        for n_clean, eps in published_gw_eps.items():
            pub_ips = sorted({
                ep["ip"]
                for ep in eps
                if isinstance(ep, dict)
                and _is_public_routable_ipv4(
                    ep.get("ip", ""),
                    node_internal_ips=node_int_by_name.get(n_clean, ()),
                    disallowed_nets=live_disallowed_nets,
                )
            })
            if pub_ips:
                published_gw_ext_ips[n_clean] = pub_ips
        companion_gw_nodes = sorted(gpn_companions_by_pool.get(gp_name, set()))
        member_adv_routes = _extract_gateway_member_advertisements(gp_item, gw_pool_nodes_doc, gp_name)
        confirmed_gw_set = set(published_gw_nodes) & set(companion_gw_nodes)
        non_overlapping_tainted = [
            n for n in matched
            if n.get("name") not in set(worker_overlap_nodes)
            and n.get("name") not in set(untainted_gw_nodes)
        ]
        ready_matched = [
            n for n in non_overlapping_tainted
            if n.get("ready") is True and n.get("name") in confirmed_gw_set
        ]
        gp_ep_ctx = {
            "publishedEndpoints": published_gw_eps,
            "publishedExternalIPs": published_gw_ext_ips,
            "publishedPorts": published_gw_ports,
        }
        ready_pub_matched = [
            n for n in ready_matched
            if bool(_resolve_member_selected_external_endpoints(n, gp_ep_ctx, disallowed_nets=live_disallowed_nets)[0])
            and str(n.get("providerID", "")).lower().startswith("azure://")
            and n.get("name") not in set(system_pool_gw_nodes)
            and (
                str(n.get("labels", {}).get("kubernetes.azure.com/mode", "")).lower() == "user"
                or str(n.get("labels", {}).get("kubernetes.azure.com/agentpool", "")) in arm_user_pools
            )
        ]
        gp_non_masq, gp_masq_en = _extract_non_masquerade_spec(gp_spec)
        gw_pools_summary.append({
            "name": gp_name,
            "type": gp_spec.get("type", ""),
            "tunnelProtocol": gp_spec.get("tunnelProtocol", ""),
            "healthCheckEnabled": hc.get("enabled") is True,
            **({"healthCheckPort": hc_port} if hc.get("enabled") is True else {}),
            "nodeSelector": gp_sel,
            "routedCidrs": [c for c in (gp_spec.get("routedCidrs") or []) if isinstance(c, str)],
            "matchedNodes": sorted(n["name"] for n in matched if n.get("name")),
            "publishedNodes": published_gw_nodes,
            "gatewayPoolNodes": companion_gw_nodes,
            **({"advertisedRoutedCidrsByNode": member_adv_routes} if member_adv_routes else {}),
            **({"publishedEndpoints": published_gw_eps} if published_gw_eps else {}),
            **({"publishedInternalEndpoints": published_gw_int_eps} if published_gw_int_eps else {}),
            **({"publishedExternalIPs": published_gw_ext_ips} if published_gw_ext_ips else {}),
            **({"publishedPorts": published_gw_ports} if published_gw_ports else {}),
            **({"publishedNodeSites": published_gw_sites} if published_gw_sites else {}),
            "readyNodeCount": len(ready_matched),
            "readyPublicIPNodeCount": len(ready_pub_matched),
            **({"nonMasqueradeCidrs": gp_non_masq} if gp_non_masq else {}),
            **({"masqueradeEnabled": False} if not gp_masq_en else {}),
            **({"workerOverlapNodes": worker_overlap_nodes} if worker_overlap_nodes else {}),
            **({"untaintedGatewayNodes": untainted_gw_nodes} if untainted_gw_nodes else {}),
            **({"systemPoolNodes": system_pool_gw_nodes} if system_pool_gw_nodes else {}),
        })

    assignments_summary = []
    for a_item in gw_assign_doc.get("items", []):
        if not isinstance(a_item, dict):
            continue
        a_spec = a_item.get("spec", {}) if isinstance(a_item.get("spec"), dict) else {}
        a_hc = a_spec.get("healthCheckSettings", {}) if isinstance(a_spec.get("healthCheckSettings"), dict) else {}
        a_hc_port_raw = a_hc.get("port") if a_hc.get("port") is not None else a_hc.get("udpPort")
        a_hc_port = (
            a_hc_port_raw
            if (type(a_hc_port_raw) is int and 1 <= a_hc_port_raw <= 65535)
            else DEFAULT_UNBOUNDED_HEALTHCHECK_PORT
        )
        assignments_summary.append({
            "name": a_item.get("metadata", {}).get("name", ""),
            "enabled": a_spec.get("enabled") is not False,
            "sites": [s for s in (a_spec.get("sites") or []) if isinstance(s, str)],
            "gatewayPools": [g for g in (a_spec.get("gatewayPools") or []) if isinstance(g, str)],
            "tunnelProtocol": str(a_spec.get("tunnelProtocol") or ""),
            **({"healthCheckEnabled": a_hc.get("enabled") is True} if "enabled" in a_hc else {}),
            **({"healthCheckPort": a_hc_port} if a_hc.get("enabled") is True or a_hc_port_raw is not None else {}),
        })

    peerings_summary = []
    for p_item in gw_peerings_doc.get("items", []):
        if not isinstance(p_item, dict):
            continue
        p_spec = p_item.get("spec", {}) if isinstance(p_item.get("spec"), dict) else {}
        p_hc = p_spec.get("healthCheckSettings", {}) if isinstance(p_spec.get("healthCheckSettings"), dict) else {}
        p_hc_port_raw = p_hc.get("port") if p_hc.get("port") is not None else p_hc.get("udpPort")
        p_hc_port = (
            p_hc_port_raw
            if (type(p_hc_port_raw) is int and 1 <= p_hc_port_raw <= 65535)
            else DEFAULT_UNBOUNDED_HEALTHCHECK_PORT
        )
        peerings_summary.append({
            "name": p_item.get("metadata", {}).get("name", ""),
            "enabled": p_spec.get("enabled") is not False,
            "gatewayPools": [g for g in (p_spec.get("gatewayPools") or []) if isinstance(g, str)],
            "tunnelProtocol": p_spec.get("tunnelProtocol", ""),
            "healthCheckEnabled": p_hc.get("enabled") is True,
            **({"healthCheckPort": p_hc_port} if p_hc.get("enabled") is True else {}),
        })
    site_peerings_summary = _extract_site_peering_records(site_peerings_doc)

    missing_pod_cidr_nodes = sorted(
        n["name"]
        for n in all_node_records
        if n.get("name") and parse_ipv4_cidr(n.get("podCIDR", "")) is None
    )

    flex_rc_selectors = [
        rc.get("nodeSelector", {})
        for rc in runtime_classes
        if isinstance(rc, dict) and isinstance(rc.get("nodeSelector"), dict) and rc.get("nodeSelector")
    ]
    all_gw_selectors = [
        gp.get("nodeSelector", {})
        for gp in gw_pools_summary
        if isinstance(gp.get("nodeSelector"), dict) and gp.get("nodeSelector")
    ]
    worker_shared_gateway_nodes = []
    for n_rec in all_node_records:
        n_name = n_rec.get("name", "")
        if not n_name:
            continue
        n_labels = n_rec.get("labels", {}) if isinstance(n_rec.get("labels"), dict) else {}
        n_taints = n_rec.get("taints", []) if isinstance(n_rec.get("taints"), list) else []
        is_gw = any(_node_matches_selector(n_labels, sel) for sel in all_gw_selectors) or any(
            isinstance(t, dict) and t.get("key") == UNBOUNDED_GATEWAY_TAINT_KEY for t in n_taints
        )
        shares_worker = (
            flex_label_key in n_labels
            or any(_node_matches_selector(n_labels, r_sel) for r_sel in flex_rc_selectors)
            or any(isinstance(t, dict) and t.get("key") == "cetirun.microsoft.com/flex" for t in n_taints)
        )
        if is_gw and shares_worker:
            worker_shared_gateway_nodes.append(n_name)
    worker_shared_gateway_nodes = sorted(set(worker_shared_gateway_nodes))

    all_storage_classes = []
    nfs_storage_classes = []
    for sc_item in storage_classes_doc.get("items", []):
        if not isinstance(sc_item, dict):
            continue
        sc_meta = sc_item.get("metadata", {}) if isinstance(sc_item.get("metadata"), dict) else {}
        sc_rec = {
            "name": sc_meta.get("name", ""),
            "provisioner": sc_item.get("provisioner", ""),
            "reclaimPolicy": sc_item.get("reclaimPolicy", ""),
            "parameters": sc_item.get("parameters", {}) if isinstance(sc_item.get("parameters"), dict) else {},
            "mountOptions": sc_item.get("mountOptions", []) if isinstance(sc_item.get("mountOptions"), list) else [],
            **({"labels": sc_meta["labels"]} if isinstance(sc_meta.get("labels"), dict) and sc_meta["labels"] else {}),
        }
        all_storage_classes.append(sc_rec)
        if sc_item.get("provisioner") == "nfs.csi.k8s.io":
            nfs_storage_classes.append(sc_rec)
    ctrl_default_policy, ctrl_default_reason = _inspect_nfs_controller_default_on_delete(nfs_ctrl_pods_doc)

    # Obtain expected HOME StorageClasses independently of the observed StorageClass inventory:
    # 1) CetiRun platform.json v2 ConfigMap in cetirun-system (or legacy cetirun) namespace when present,
    # 2) canonical per-pool naming convention flex-nfs-<pool-suffix> for Flex worker pools.
    expected_home_by_pool = {}
    cetirun_cm_items = cetirun_cms_doc.get("items") if isinstance(cetirun_cms_doc, dict) else None
    for cm_item in (cetirun_cm_items if isinstance(cetirun_cm_items, list) else []):
        if not isinstance(cm_item, dict):
            continue
        cm_d = cm_item.get("data") if isinstance(cm_item.get("data"), dict) else {}
        raw_plat = cm_d.get("platform.json")
        if not isinstance(raw_plat, str) or not raw_plat.strip():
            continue
        try:
            plat_doc = json.loads(raw_plat)
        except (ValueError, RecursionError):
            continue
        if not isinstance(plat_doc, dict) or plat_doc.get("version") != "v2":
            continue
        plat_pools = plat_doc.get("pools")
        if not isinstance(plat_pools, dict):
            continue
        for p_key, p_cfg in plat_pools.items():
            if not isinstance(p_cfg, dict) or p_cfg.get("type", "container") != "container":
                continue
            allowed_h = p_cfg.get("allowedHomeStorageClasses")
            if isinstance(allowed_h, list) and allowed_h:
                expected_home_by_pool[str(p_key)] = [str(s) for s in allowed_h if isinstance(s, str) and s]

    observed_flex_pool_names = sorted({
        str((nd.get("labels") or {}).get(flex_label_key, ""))
        for nd in flex_nodes
        if isinstance(nd, dict) and str((nd.get("labels") or {}).get(flex_label_key, ""))
    })
    for p_nm in observed_flex_pool_names:
        if p_nm not in expected_home_by_pool:
            expected_home_by_pool[p_nm] = [f"flex-nfs-{p_nm.removeprefix('flex-')}"]

    cilium_ds = ds_by_name.get("cilium")
    cilium_op_deploy = deploy_by_name.get("cilium-operator")
    cilium_op_spec = (
        cilium_op_deploy.get("spec", {}).get("template", {}).get("spec", {})
        if isinstance(cilium_op_deploy, dict)
        and isinstance(cilium_op_deploy.get("spec"), dict)
        and isinstance(cilium_op_deploy["spec"].get("template"), dict)
        and isinstance(cilium_op_deploy["spec"]["template"].get("spec"), dict)
        else {}
    )
    cilium_op_tolerations = (
        cilium_op_spec.get("tolerations", []) if isinstance(cilium_op_spec.get("tolerations"), list) else []
    )
    cilium_op_node_selector = (
        cilium_op_spec.get("nodeSelector", {}) if isinstance(cilium_op_spec.get("nodeSelector"), dict) else {}
    )

    nfs_ctrl_deploy = deploy_by_name.get("csi-nfs-controller")
    nfs_node_ds = ds_by_name.get("csi-nfs-node")
    cilium_ver = _extract_version_from_workload(cilium_ds, container_hint="cilium")
    cilium_running_pods = _collect_running_pod_versions(cilium_pods, container_hint="cilium")
    unbounded_ctrl_ver = _extract_version_from_workload(unbounded_ctrl_deploy, container_hint="unbounded")
    unbounded_node_ver = _extract_version_from_workload(unbounded_node_ds, container_hint="unbounded")
    unbounded_ver = (
        unbounded_ctrl_ver
        if (not unbounded_node_ver or unbounded_ctrl_ver == unbounded_node_ver)
        else ""
    ) or unbounded_node_ver
    unbounded_running_pods = {
        **_collect_running_pod_versions(unbounded_ctrl_pods, container_hint="unbounded"),
        **_collect_running_pod_versions(unbounded_node_pods, container_hint="unbounded"),
    }
    csi_nfs_ctrl_ver = _extract_version_from_workload(nfs_ctrl_deploy, container_hint="nfs")
    csi_nfs_node_ver = _extract_version_from_workload(nfs_node_ds, container_hint="nfs")
    csi_nfs_ctrl_running_pods = _collect_running_pod_versions(nfs_ctrl_pods, container_hint="nfs")
    csi_nfs_node_running_pods = _collect_running_pod_versions(nfs_node_pods, container_hint="nfs")
    csi_nfs_ver = csi_nfs_ctrl_ver or csi_nfs_node_ver
    flex_versions_by_node = _extract_flex_node_versions([*flex_nodes, *flex_gateway_nodes])
    observed_flex_vers = {v for v in flex_versions_by_node.values() if v}
    flex_node_ver = (
        next(iter(observed_flex_vers))
        if flex_versions_by_node
        and all(bool(v) for v in flex_versions_by_node.values())
        and len(observed_flex_vers) == 1
        else ""
    )

    # Cilium peer reachability and controller health cannot be inferred from DaemonSet Pod
    # readiness alone; keep them unknown (None) unless explicitly supplied via measurements.
    unreachable_nodes = None
    controllers_failing = None

    live_pod_cidrs = []
    if isinstance(aks_network.get("podCidrs"), list):
        live_pod_cidrs = [c for c in aks_network["podCidrs"] if isinstance(c, str) and c]
    if not live_pod_cidrs and isinstance(aks_network.get("podCidr"), str) and aks_network["podCidr"]:
        live_pod_cidrs = [aks_network["podCidr"]]

    live_service_cidrs = []
    if isinstance(aks_network.get("serviceCidrs"), list):
        live_service_cidrs = [c for c in aks_network["serviceCidrs"] if isinstance(c, str) and c]
    if not live_service_cidrs and isinstance(aks_network.get("serviceCidr"), str) and aks_network["serviceCidr"]:
        live_service_cidrs = [aks_network["serviceCidr"]]

    live_aks_node_cidrs = []
    unresolved_subnets = []
    seen_subnets = []
    for pool in agent_pools:
        if not isinstance(pool, dict):
            continue
        # Azure CLI emits camelCase vnetSubnetId; accept vnetSubnetID as fallback.
        subnet_id = pool.get("vnetSubnetId") or pool.get("vnetSubnetID")
        if isinstance(subnet_id, str) and subnet_id:
            if subnet_id not in seen_subnets:
                seen_subnets.append(subnet_id)
    for subnet_id in seen_subnets:
        try:
            subnet_doc = runner.az_json(target, ["network", "vnet", "subnet", "show", "--ids", subnet_id])
        except FlexCiliumError:
            unresolved_subnets.append(subnet_id)
            continue
        found_prefix = False
        if isinstance(subnet_doc.get("addressPrefixes"), list):
            for prefix in subnet_doc["addressPrefixes"]:
                if isinstance(prefix, str) and prefix:
                    found_prefix = True
                    if prefix not in live_aks_node_cidrs:
                        live_aks_node_cidrs.append(prefix)
        elif isinstance(subnet_doc.get("addressPrefix"), str) and subnet_doc["addressPrefix"]:
            found_prefix = True
            if subnet_doc["addressPrefix"] not in live_aks_node_cidrs:
                live_aks_node_cidrs.append(subnet_doc["addressPrefix"])
        if not found_prefix:
            unresolved_subnets.append(subnet_id)

    def _pool_local_dns_mode(pool):
        # Azure CLI emits camelCase localDnsProfile; accept localDNSProfile as fallback.
        # Never default missing/unknown profiles to Disabled.
        profile = pool.get("localDnsProfile")
        if not isinstance(profile, dict):
            profile = pool.get("localDNSProfile")
        if isinstance(profile, dict):
            mode = profile.get("mode")
            return mode if isinstance(mode, str) else ""
        return ""

    snapshot = {
        "target": {
            "clusterId": aks.get("id", ""),
            "clusterUID": observed_uid,
        },
        "kubernetesVersion": version_doc.get("gitVersion", ""),
        "versions": {
            "aksFlexNode": flex_node_ver,
            "aksFlexNodeByNode": flex_versions_by_node,
            "unbounded": unbounded_ver,
            "unboundedController": unbounded_ctrl_ver,
            "unboundedNode": unbounded_node_ver,
            "unboundedRunningPods": unbounded_running_pods,
            "cilium": cilium_ver,
            "ciliumRunningPods": cilium_running_pods,
            "csiDriverNfs": csi_nfs_ver,
            "csiDriverNfsController": csi_nfs_ctrl_ver,
            "csiDriverNfsNode": csi_nfs_node_ver,
            "csiDriverNfsControllerRunningPods": csi_nfs_ctrl_running_pods,
            "csiDriverNfsNodeRunningPods": csi_nfs_node_running_pods,
        },
        "aks": {
            "autoUpgradeChannel": auto_upgrade.get("upgradeChannel", "none"),
            "networkPlugin": aks_network.get("networkPlugin", ""),
            "podCidr": aks_network.get("podCidr", ""),
            "serviceCidr": aks_network.get("serviceCidr", ""),
            "agentPools": [
                {
                    "name": pool.get("name", ""),
                    **({"type": pool.get("type", "")} if isinstance(pool.get("type"), str) and pool.get("type") else {}),
                    "mode": str(pool.get("mode") or ""),
                    "localDNSMode": _pool_local_dns_mode(pool),
                }
                for pool in agent_pools
                if isinstance(pool, dict)
            ],
            "istio": {
                "enabled": mesh.get("mode") == "Istio",
                "revisions": istio.get("revisions", []) if isinstance(istio.get("revisions"), list) else [],
                "proxyRedirectionMechanism": istio_components.get("proxyRedirectionMechanism", ""),
            },
        },
        "unbounded": {
            "installed": bool(unbounded_components or sites_summary or gw_pools_summary),
            "observedAt": gw_pool_nodes_observed_at,
            "gatewayPoolNodesObservedAt": gw_pool_nodes_observed_at,
            "version": unbounded_ver,
            "controllerReady": unbounded_ctrl_ready,
            "nodeDaemonSetReady": unbounded_node_ds_ready,
            "manageSameSitePodRoutes": _parse_unbounded_manage_same_site_pod_routes(unbounded_cfg_cm),
            "sameSiteWireguardPort": _parse_unbounded_same_site_wireguard_port(unbounded_cfg_cm),
            "nodeHealthCheckPort": _parse_unbounded_node_healthcheck_port(unbounded_cfg_cm),
            "sites": sites_summary,
            "gatewayPools": gw_pools_summary,
            "siteGatewayPoolAssignments": assignments_summary,
            "gatewayPoolPeerings": peerings_summary,
            **({"sitePeerings": site_peerings_summary} if site_peerings_summary else {}),
            "missingPodCIDRNodes": missing_pod_cidr_nodes,
            **({"workerSharedGatewayNodes": worker_shared_gateway_nodes} if worker_shared_gateway_nodes else {}),
        },
        "cilium": {
            "version": cilium_ver,
            "configMap": cilium_data,
            "ipamMode": str(cilium_data.get("ipam", "")).strip().lower(),
            "routingMode": str(cilium_data.get("routing-mode", "")).strip().lower(),
            "ipv4NativeRoutingCIDR": str(
                cilium_data.get("ipv4-native-routing-cidr")
                or cilium_data.get("native-routing-cidr")
                or ""
            ).strip(),
            "ipv4Masquerade": _parse_cm_bool_strict(cilium_data, "enable-ipv4-masquerade"),
            "tunnelProtocol": str(cilium_data.get("tunnel-protocol", "")).strip().lower(),
            "devices": str(cilium_data.get("devices", "")).strip(),
            "bpfLbSock": str(cilium_data.get("bpf-lb-sock", "")).strip().lower(),
            "bpfLbSockHostnsOnly": str(cilium_data.get("bpf-lb-sock-hostns-only", "")).strip().lower(),
            "kubeProxyReplacement": kpr_enabled,
            "wireguardEnabled": _parse_cm_bool_strict(cilium_data, "enable-wireguard", default_when_absent=(False if cilium_data else None)),
            "ipsecEnabled": _parse_cm_bool_strict(cilium_data, "enable-ipsec", default_when_absent=(False if cilium_data else None)),
            "encryptNodeEnabled": _parse_cm_bool_strict(cilium_data, "encrypt-node", default_when_absent=(False if cilium_data else None)),
            "bpfMasquerade": _parse_cm_bool_strict(cilium_data, "enable-bpf-masquerade"),
            "hostLegacyRouting": _parse_cm_bool_strict(cilium_data, "enable-host-legacy-routing"),
            "autoDirectNodeRoutes": _parse_cm_bool_strict(cilium_data, "auto-direct-node-routes"),
            "operatorTolerations": cilium_op_tolerations,
            "operatorNodeSelector": cilium_op_node_selector,
            "mtu": int(cilium_data["mtu"]) if str(cilium_data.get("mtu", "")).isdigit() else None,
            "unreachableNodes": unreachable_nodes,
            "controllersFailing": controllers_failing,
        },
        "cniOwnership": {
            "activeCNIs": active_cnis,
            "kubeProxyReplacement": kpr_enabled,
            "serviceOwners": service_owners,
            "unboundedComponents": unbounded_components,
            "aksServiceOwnerPresent": aks_service_owner_present,
            "flexServiceOwnerPresent": flex_service_owner_present,
            "kubeProxyReadyNodes": sorted(ready_kp_nodes),
            "kubeProxyScheduledNodes": sorted(scheduled_kp_nodes),
            "unboundedKubeProxyReadyNodes": sorted(ready_unbounded_kp_nodes),
            "unboundedKubeProxyScheduledNodes": sorted(scheduled_unb_kp_nodes),
            **({"overlappingServiceProxyNodes": overlapping_proxy_nodes} if overlapping_proxy_nodes else {}),
            **({"missingAksServiceProxyNodes": missing_aks_kp_nodes} if missing_aks_kp_nodes else {}),
            **({"missingFlexServiceProxyNodes": missing_flex_unb_kp_nodes} if missing_flex_unb_kp_nodes else {}),
            "ciliumReadyOnAllNodes": cilium_ready_on_all_nodes,
            **({"missingCiliumNodes": missing_cilium_nodes} if missing_cilium_nodes else {}),
        },
        "csi": {
            "drivers": csi_names,
            "nfsControllerOnFlex": nfs_controller_on_flex,
            "nfsControllerReadyOnSystem": nfs_controller_ready_on_system,
            "nfsControllerDefaultOnDelete": ctrl_default_policy,
            **({"nfsControllerDefaultOnDeleteReason": ctrl_default_reason} if ctrl_default_reason != "ok" else {}),
            "nfsNodeReadyOnFlex": nfs_node_ready_on_flex,
            "nfsStorageClasses": nfs_storage_classes,
            "storageClasses": all_storage_classes,
            **({"expectedHomeStorageClassesByPool": expected_home_by_pool} if expected_home_by_pool else {}),
            **({"missingNfsNodeFlexNodes": missing_nfs_node_flex} if missing_nfs_node_flex else {}),
        },
        "nodes": {
            "aks": aks_nodes,
            "flex": flex_nodes,
            **({"flexGateways": flex_gateway_nodes} if flex_gateway_nodes else {}),
        },
        "runtimeClasses": runtime_classes,
        "networks": {
            "podCIDRs": live_pod_cidrs,
            "serviceCIDRs": live_service_cidrs,
            **({"aksNodeCIDRs": live_aks_node_cidrs} if (live_aks_node_cidrs and not unresolved_subnets) else {}),
            **({"unresolvedAKSSubnets": unresolved_subnets} if unresolved_subnets else {}),
        },
    }

    if measurements:
        _merge_external_measurements(snapshot, measurements)

    return snapshot


def _merge_external_measurements(snapshot, measurements):
    """Merge explicit out-of-band host/network measurements into a live cluster snapshot.

    Requires the measurements file to identify and match the live cluster (clusterUID and,
    when supplied, clusterId) before crediting any external observation. Never overwrites
    authoritative live cluster identity, Kubernetes/AKS/Cilium settings, or live podCIDRs/serviceCIDRs.
    """
    live_target = snapshot.get("target", {}) if isinstance(snapshot.get("target"), dict) else {}
    live_uid = live_target.get("clusterUID", "")
    live_cluster_id = str(live_target.get("clusterId", ""))
    meas_target = measurements.get("target") if isinstance(measurements.get("target"), dict) else {}
    meas_uid = meas_target.get("clusterUID") if "clusterUID" in meas_target else measurements.get("clusterUID")
    if not valid_uid(meas_uid) or meas_uid != live_uid:
        raise FlexCiliumError("measurements-cluster-uid-mismatch")
    meas_cluster_id = meas_target.get("clusterId") if "clusterId" in meas_target else measurements.get("clusterId")
    if meas_cluster_id is not None:
        if not isinstance(meas_cluster_id, str) or not meas_cluster_id.strip():
            raise FlexCiliumError("measurements-cluster-id-mismatch")
        if live_cluster_id and meas_cluster_id.strip().lower() != live_cluster_id.lower():
            raise FlexCiliumError("measurements-cluster-id-mismatch")

    if isinstance(measurements.get("firewall"), dict):
        snapshot["firewall"] = copy.deepcopy(measurements["firewall"])
    if "measuredPathMTU" in measurements:
        snapshot["measuredPathMTU"] = measurements["measuredPathMTU"]

    meas_versions = measurements.get("versions")
    if isinstance(meas_versions, dict):
        for key in ("unbounded", "cilium", "csiDriverNfs"):
            if not snapshot["versions"].get(key) and isinstance(meas_versions.get(key), str):
                snapshot["versions"][key] = meas_versions[key].lstrip("v")
                if key == "cilium" and not snapshot["cilium"].get("version"):
                    snapshot["cilium"]["version"] = meas_versions[key].lstrip("v")
                if key == "unbounded" and isinstance(snapshot.get("unbounded"), dict) and not snapshot["unbounded"].get("version"):
                    snapshot["unbounded"]["version"] = meas_versions[key].lstrip("v")
        if isinstance(meas_versions.get("aksFlexNodeByNode"), dict):
            by_node = snapshot["versions"].setdefault("aksFlexNodeByNode", {})
            for node_name, ver in meas_versions["aksFlexNodeByNode"].items():
                if node_name in by_node and not by_node[node_name] and isinstance(ver, str):
                    by_node[node_name] = ver.lstrip("v")
            observed_flex_vers = {v for v in by_node.values() if isinstance(v, str) and v}
            if (
                not snapshot["versions"].get("aksFlexNode")
                and by_node
                and all(isinstance(v, str) and bool(v) for v in by_node.values())
                and len(observed_flex_vers) == 1
            ):
                snapshot["versions"]["aksFlexNode"] = next(iter(observed_flex_vers))
        elif isinstance(meas_versions.get("aksFlexNode"), str) and not snapshot["versions"].get("aksFlexNodeByNode"):
            snapshot["versions"]["aksFlexNode"] = meas_versions["aksFlexNode"].lstrip("v")

    meas_nets = measurements.get("networks")
    if isinstance(meas_nets, dict):
        for key in ("flexNodeCIDRs", "managementCIDRs", "metadataCIDRs"):
            if key in meas_nets:
                snapshot["networks"][key] = copy.deepcopy(meas_nets[key])
        if (
            "aksNodeCIDRs" in meas_nets
            and not snapshot["networks"].get("aksNodeCIDRs")
            and not snapshot["networks"].get("unresolvedAKSSubnets")
        ):
            snapshot["networks"]["aksNodeCIDRs"] = copy.deepcopy(meas_nets["aksNodeCIDRs"])

    meas_hosts = measurements.get("flexHostReadiness")
    if isinstance(meas_hosts, list):
        nodes_section = snapshot.get("nodes", {}) if isinstance(snapshot.get("nodes"), dict) else {}
        live_kernels = {
            node.get("name", ""): node.get("kernelVersion", "")
            for node in (
                *(nodes_section.get("flex", []) if isinstance(nodes_section.get("flex"), list) else []),
                *(nodes_section.get("flexGateways", []) if isinstance(nodes_section.get("flexGateways"), list) else []),
            )
            if isinstance(node, dict) and node.get("name")
        }
        merged_hosts = []
        for entry in meas_hosts:
            if not isinstance(entry, dict):
                merged_hosts.append(entry)
                continue
            item = copy.deepcopy(entry)
            node_name = item.get("node", "")
            if node_name in live_kernels and live_kernels[node_name]:
                # Prefer live kubelet-reported kernelVersion from the Node object.
                item["kernelVersion"] = live_kernels[node_name]
            merged_hosts.append(item)
        snapshot["flexHostReadiness"] = merged_hosts

    meas_csi = measurements.get("csi")
    if isinstance(meas_csi, dict):
        if isinstance(meas_csi.get("expectedHomeStorageClassesByPool"), dict):
            snapshot["csi"]["expectedHomeStorageClassesByPool"] = copy.deepcopy(
                meas_csi["expectedHomeStorageClassesByPool"]
            )
        elif isinstance(meas_csi.get("expectedHomeStorageClasses"), list):
            snapshot["csi"]["expectedHomeStorageClasses"] = copy.deepcopy(
                meas_csi["expectedHomeStorageClasses"]
            )
    if isinstance(measurements.get("expectedHomeStorageClassesByPool"), dict):
        snapshot["csi"]["expectedHomeStorageClassesByPool"] = copy.deepcopy(
            measurements["expectedHomeStorageClassesByPool"]
        )

    meas_cilium = measurements.get("cilium")
    if isinstance(meas_cilium, dict):
        if type(meas_cilium.get("unreachableNodes")) is int and meas_cilium["unreachableNodes"] >= 0:
            snapshot["cilium"]["unreachableNodes"] = meas_cilium["unreachableNodes"]
        if "unreachableHealthEndpoints" in meas_cilium:
            snapshot["cilium"]["unreachableHealthEndpoints"] = meas_cilium["unreachableHealthEndpoints"]
        if type(meas_cilium.get("controllersFailing")) is int and meas_cilium["controllersFailing"] >= 0:
            snapshot["cilium"]["controllersFailing"] = meas_cilium["controllersFailing"]
        if isinstance(meas_cilium.get("bpfCoexistence"), dict):
            snapshot["cilium"]["bpfCoexistence"] = copy.deepcopy(meas_cilium["bpfCoexistence"])
        if type(meas_cilium.get("ciliumVxlanPresent")) is bool:
            snapshot["cilium"]["ciliumVxlanPresent"] = meas_cilium["ciliumVxlanPresent"]


def _glob_can_match_prefix(glob_pat, prefix):
    """Return True iff glob_pat (using '*' wildcards) matches at least one string starting with prefix."""
    p_len = len(prefix)
    states = {(0, 0)}
    visited = set()
    queue = [(0, 0)]
    while queue:
        i, j = queue.pop()
        if (i, j) in visited:
            continue
        visited.add((i, j))
        states.add((i, j))
        if i == len(glob_pat):
            continue
        ch = glob_pat[i]
        if ch == "*":
            # '*' matches zero characters
            queue.append((i + 1, j))
            # '*' matches one or more characters
            if j < p_len:
                queue.append((i, j + 1))
        else:
            if j < p_len:
                if ch == prefix[j]:
                    queue.append((i + 1, j + 1))
            else:
                # Prefix already satisfied; literal extends suffix
                queue.append((i + 1, p_len))
    return (len(glob_pat), p_len) in states


def validate_cilium_devices(raw_devices):
    """Verify Cilium devices restricts BPF to physical/VM NICs and excludes all forbidden tunnel interfaces."""
    has_braces = False
    if isinstance(raw_devices, list):
        if not raw_devices or not all(isinstance(x, str) and x.strip() for x in raw_devices):
            return False, [], "missing-cilium-devices"
        tokens = [x.strip() for x in raw_devices]
        has_braces = any("{" in tok or "}" in tok for tok in tokens)
    elif isinstance(raw_devices, str) and raw_devices.strip():
        inner = raw_devices.strip()
        if "{" in inner or "}" in inner:
            has_braces = True
            if inner.startswith("{") and inner.endswith("}"):
                inner = inner[1:-1].strip()
            if "{" in inner or "}" in inner:
                return False, [], "malformed-cilium-devices-pattern"
        tokens = [tok.strip() for tok in re.split(r"[\s,]+", inner) if tok.strip()]
    else:
        return False, [], "missing-cilium-devices"

    if not tokens:
        return False, [], "missing-cilium-devices"
    for tok in tokens:
        if tok in ("*", "+", ".*"):
            return False, tokens, "cilium-devices-wildcard-forbidden"
        if any(ch in tok for ch in ("?", "[", "]", "(", ")", "|", "^", "$", "\\", "{", "}")):
            return False, tokens, "malformed-cilium-devices-pattern"
        glob_pat = tok.replace("+", "*")
        for exact_forbidden in FORBIDDEN_CILIUM_DEVICE_EXACT:
            if fnmatch.fnmatchcase(exact_forbidden, glob_pat):
                return False, tokens, f"cilium-devices-matches-tunnel-interface:{exact_forbidden}"
        for prefix in FORBIDDEN_CILIUM_DEVICE_PREFIXES:
            if _glob_can_match_prefix(glob_pat, prefix):
                matched_label = tok if ("*" not in glob_pat) else f"{prefix}*"
                return False, tokens, f"cilium-devices-matches-tunnel-interface:{matched_label}"
        for sample in TUNNEL_INTERFACE_SAMPLES:
            if fnmatch.fnmatchcase(sample, glob_pat):
                return False, tokens, f"cilium-devices-matches-tunnel-interface:{sample}"
    if has_braces:
        return False, tokens, "malformed-cilium-devices-braces"
    return True, tokens, ""


def _check_entry(name, status, reason, details=None):
    entry = {"check": name, "status": status, "reason": reason}
    if details:
        entry["details"] = details
    return entry


def check_cidr_overlaps(networks):
    if not isinstance(networks, dict):
        return False, ["missing-cidr-inventory"], {}
    parsed = {}
    errors = []
    unresolved = networks.get("unresolvedAKSSubnets")
    if isinstance(unresolved, list) and len(unresolved) > 0:
        errors.append("incomplete-aks-subnet-inventory:" + ",".join(str(s) for s in unresolved))
    for key in REQUIRED_CIDR_NETWORKS:
        values = networks.get(key)
        if not isinstance(values, list) or len(values) == 0:
            errors.append(f"missing-or-empty:{key}")
            continue
        parsed[key] = []
        for raw in values:
            net = parse_ipv4_cidr(raw)
            if net is None:
                errors.append(f"invalid-ipv4-cidr:{key}")
            else:
                parsed[key].append(net)
    if "metadataCIDRs" in networks:
        meta_vals = networks.get("metadataCIDRs")
        if not isinstance(meta_vals, list) or len(meta_vals) == 0:
            errors.append("invalid-metadata-cidrs")
        else:
            for raw in meta_vals:
                if parse_ipv4_cidr(raw) is None:
                    errors.append("invalid-ipv4-cidr:metadataCIDRs")
    if errors:
        return False, errors, parsed

    overlaps = []
    keys = list(REQUIRED_CIDR_NETWORKS)
    for idx, left_key in enumerate(keys):
        for right_key in keys[idx + 1 :]:
            for left_net in parsed[left_key]:
                for right_net in parsed[right_key]:
                    if left_net.overlaps(right_net):
                        overlaps.append({
                            "leftNetwork": left_key,
                            "leftCIDR": str(left_net),
                            "rightNetwork": right_key,
                            "rightCIDR": str(right_net),
                        })
    return len(overlaps) == 0, overlaps, parsed


def check_cni_service_ownership(
    cni_ownership,
    *,
    expected_aks_nodes=None,
    expected_flex_nodes=None,
    cilium_running_pods=None,
):
    if not isinstance(cni_ownership, dict):
        return _check_entry("cni-service-ownership", "blocked", "missing-cni-ownership-observation")
    active_cnis = cni_ownership.get("activeCNIs")
    service_owners = cni_ownership.get("serviceOwners")
    kpr = cni_ownership.get("kubeProxyReplacement")
    unbounded = cni_ownership.get("unboundedComponents", [])

    if not isinstance(active_cnis, list) or not isinstance(service_owners, list) or not isinstance(kpr, bool):
        return _check_entry("cni-service-ownership", "blocked", "incomplete-cni-ownership-observation")
    if not isinstance(unbounded, list):
        return _check_entry("cni-service-ownership", "blocked", "invalid-unbounded-components")

    cilium_ready_flag = cni_ownership.get("ciliumReadyOnAllNodes")
    if cilium_ready_flag is not None and type(cilium_ready_flag) is not bool:
        return _check_entry("cni-service-ownership", "blocked", "incomplete-cni-ownership-observation")

    issues = []
    blocked_issues = []
    missing_cilium = sorted({
        n for n in (cni_ownership.get("missingCiliumNodes") or [])
        if isinstance(n, str) and n
    })

    if len(active_cnis) == 0:
        issues.append("missing-cni-owner")
    elif len(active_cnis) > 1 or active_cnis[0] != "cilium":
        issues.append("conflicting-or-unsupported-cni-owner")

    has_unbounded_kp = "unbounded-net-kube-proxy" in service_owners or any(
        isinstance(c, str) and c.startswith("unbounded-net-kube-proxy") for c in unbounded
    )
    if kpr and has_unbounded_kp:
        issues.append("conflicting-service-owners:kubeProxyReplacement+unbounded-net-kube-proxy")
    if kpr and "kube-proxy" in service_owners:
        issues.append("conflicting-service-owners:kubeProxyReplacement+kube-proxy")
    if kpr:
        issues.append("cilium-kube-proxy-replacement-unsupported")

    non_kpr_owners = [o for o in service_owners if o != "cilium-kube-proxy-replacement"]
    if len(service_owners) == 0:
        issues.append("missing-service-forwarding-owner")
    else:
        if "kube-proxy" not in non_kpr_owners:
            issues.append("missing-aks-kube-proxy-service-owner")
        if "unbounded-net-kube-proxy" not in non_kpr_owners:
            issues.append("missing-unbounded-net-kube-proxy-service-owner")
        unknown_owners = [o for o in non_kpr_owners if o not in ("kube-proxy", "unbounded-net-kube-proxy")]
        if unknown_owners:
            issues.append("conflicting-service-forwarding-owners:" + ",".join(sorted(unknown_owners)))
    if cni_ownership.get("aksServiceOwnerPresent") is False:
        issues.append("missing-aks-service-forwarding-owner")
    if cni_ownership.get("flexServiceOwnerPresent") is not True:
        issues.append("missing-flex-service-forwarding-owner")
    if cilium_ready_flag is False:
        issues.append("cilium-not-ready-on-all-nodes")

    overlapping_proxies = sorted({
        n for n in (cni_ownership.get("overlappingServiceProxyNodes") or [])
        if isinstance(n, str) and n
    })
    missing_aks_kp = sorted({
        n for n in (cni_ownership.get("missingAksServiceProxyNodes") or [])
        if isinstance(n, str) and n
    })
    missing_flex_kp = sorted({
        n for n in (cni_ownership.get("missingFlexServiceProxyNodes") or [])
        if isinstance(n, str) and n
    })

    if expected_aks_nodes is not None or expected_flex_nodes is not None:
        aks_expected = sorted({n for n in (expected_aks_nodes or []) if isinstance(n, str) and n})
        flex_expected = sorted({n for n in (expected_flex_nodes or []) if isinstance(n, str) and n})
        expected_all = sorted(set(aks_expected) | set(flex_expected))
        if not aks_expected:
            blocked_issues.append("no-aks-nodes-observed")
        kp_ready_raw = cni_ownership.get("kubeProxyReadyNodes")
        unb_kp_ready_raw = cni_ownership.get("unboundedKubeProxyReadyNodes")
        if kp_ready_raw is None or unb_kp_ready_raw is None:
            blocked_issues.append("missing-service-proxy-pod-locations")
        elif not isinstance(kp_ready_raw, list) or not isinstance(unb_kp_ready_raw, list):
            issues.append("service-proxy-pod-locations-invalid")
        else:
            kp_ready = {n for n in kp_ready_raw if isinstance(n, str) and n}
            kp_sched_raw = cni_ownership.get("kubeProxyScheduledNodes")
            kp_sched = (
                {n for n in kp_sched_raw if isinstance(n, str) and n}
                if isinstance(kp_sched_raw, list)
                else set(kp_ready)
            )
            unb_ready = {n for n in unb_kp_ready_raw if isinstance(n, str) and n}
            unb_sched_raw = cni_ownership.get("unboundedKubeProxyScheduledNodes")
            unb_sched = (
                {n for n in unb_sched_raw if isinstance(n, str) and n}
                if isinstance(unb_sched_raw, list)
                else set(unb_ready)
            )
            computed_overlaps = (
                (kp_sched & unb_sched)
                | (kp_sched & set(flex_expected))
                | (unb_sched & set(aks_expected))
            )
            overlapping_proxies = sorted(set(overlapping_proxies) | computed_overlaps)
            missing_aks_kp = sorted(set(missing_aks_kp) | (set(aks_expected) - kp_ready))
            missing_flex_kp = sorted(set(missing_flex_kp) | (set(flex_expected) - unb_ready))
        if expected_all:
            if cilium_running_pods is None:
                blocked_issues.append("missing-cilium-pod-readiness-evidence")
            elif not _validate_running_pod_map(cilium_running_pods):
                issues.append("cilium-pod-readiness-evidence-invalid")
            else:
                ready_cilium_nodes = {
                    info["node"]
                    for info in cilium_running_pods.values()
                    if info["ready"] is True
                }
                pod_missing = sorted(set(expected_all) - ready_cilium_nodes)
                missing_cilium = sorted(set(missing_cilium) | set(pod_missing))
                if missing_cilium and "cilium-not-ready-on-all-nodes" not in issues:
                    issues.append("cilium-not-ready-on-all-nodes")

    if overlapping_proxies and "overlapping-service-proxies-on-nodes" not in issues:
        issues.append("overlapping-service-proxies-on-nodes")
    if missing_aks_kp and "missing-aks-service-forwarding-owner" not in issues:
        issues.append("missing-aks-service-forwarding-owner")
    if missing_flex_kp and "missing-flex-service-forwarding-owner" not in issues:
        issues.append("missing-flex-service-forwarding-owner")

    details = {
        "activeCNIs": active_cnis,
        "serviceOwners": service_owners,
        "kubeProxyReplacement": kpr,
        **({"missingCiliumNodes": missing_cilium} if missing_cilium else {}),
        **({"overlappingServiceProxyNodes": overlapping_proxies} if overlapping_proxies else {}),
        **({"missingAksServiceProxyNodes": missing_aks_kp} if missing_aks_kp else {}),
        **({"missingFlexServiceProxyNodes": missing_flex_kp} if missing_flex_kp else {}),
    }
    if issues:
        return _check_entry("cni-service-ownership", "failed", ";".join(issues), details)
    if blocked_issues:
        return _check_entry("cni-service-ownership", "blocked", ";".join(blocked_issues), details)
    return _check_entry(
        "cni-service-ownership",
        "passed",
        "cilium-and-split-service-owners-verified",
        details,
    )


def _toleration_matches_taint(toleration, taint):
    if not isinstance(toleration, dict) or not isinstance(taint, dict):
        return False
    t_effect = str(taint.get("effect", ""))
    tol_effect = str(toleration.get("effect", ""))
    if tol_effect and tol_effect != t_effect:
        return False
    operator = str(toleration.get("operator", "Equal"))
    tol_key = str(toleration.get("key", ""))
    t_key = str(taint.get("key", ""))
    if operator == "Exists":
        return tol_key == "" or tol_key == t_key
    if operator == "Equal":
        return tol_key == t_key and str(toleration.get("value", "")) == str(taint.get("value", ""))
    return False


def check_node_restriction_labels(flex_nodes, runtime_classes=None):
    if not isinstance(flex_nodes, list) or len(flex_nodes) == 0:
        return _check_entry("node-restriction-labels", "blocked", "no-flex-nodes-observed")

    violations = []
    pools_observed = {}
    for node in flex_nodes:
        if not isinstance(node, dict):
            return _check_entry("node-restriction-labels", "blocked", "invalid-flex-node-record")
        name = node.get("name", "<unnamed>")
        labels = node.get("labels", {})
        if not isinstance(labels, dict):
            violations.append(f"{name}:invalid-labels")
            continue
        nr_labels = {
            key: value
            for key, value in labels.items()
            if isinstance(key, str) and key.startswith(NODE_RESTRICTION_PREFIX) and trimmed_nonempty(value, 63)
        }
        eligibility_key = node.get("eligibilityLabelKey")
        if eligibility_key is not None:
            if not isinstance(eligibility_key, str) or not eligibility_key.startswith(NODE_RESTRICTION_PREFIX):
                violations.append(f"{name}:non-node-restriction-eligibility-prefix")
            elif not trimmed_nonempty(labels.get(eligibility_key), 63):
                violations.append(f"{name}:missing-configured-eligibility-label:{eligibility_key}")
            else:
                pools_observed.setdefault(labels[eligibility_key], []).append(name)
        elif not nr_labels:
            violations.append(f"{name}:missing-node-restriction-eligibility-label")
        else:
            for key, value in nr_labels.items():
                pools_observed.setdefault(value, []).append(name)

    if isinstance(runtime_classes, list):
        for rc in runtime_classes:
            if not isinstance(rc, dict):
                continue
            rc_name = rc.get("name", "<unnamed>")
            selector = rc.get("nodeSelector", {})
            if not isinstance(selector, dict) or not selector:
                violations.append(f"runtimeclass/{rc_name}:missing-node-selector")
                continue
            non_nr = [key for key in selector if not str(key).startswith(NODE_RESTRICTION_PREFIX)]
            if non_nr:
                violations.append(f"runtimeclass/{rc_name}:non-node-restriction-selector")
                continue
            matched_nodes = [
                node for node in flex_nodes
                if isinstance(node, dict)
                and isinstance(node.get("labels"), dict)
                and all(node["labels"].get(k) == v for k, v in selector.items())
            ]
            if not matched_nodes:
                violations.append(f"runtimeclass/{rc_name}:selector-matches-no-flex-nodes")
                continue
            tolerations = rc.get("tolerations")
            if not isinstance(tolerations, list) or len(tolerations) == 0:
                violations.append(f"runtimeclass/{rc_name}:missing-flex-tolerations")
                continue
            for node in matched_nodes:
                node_name = node.get("name", "<unnamed>")
                for taint in node.get("taints", []):
                    if isinstance(taint, dict) and taint.get("effect") in ("NoSchedule", "NoExecute"):
                        if not any(_toleration_matches_taint(tol, taint) for tol in tolerations):
                            violations.append(
                                f"runtimeclass/{rc_name}:missing-toleration-for-{node_name}:{taint.get('key', '')}"
                            )

    if violations:
        return _check_entry(
            "node-restriction-labels",
            "failed",
            "node-restriction-eligibility-label-required",
            {"violations": violations},
        )
    return _check_entry(
        "node-restriction-labels",
        "passed",
        "node-restriction-labels-verified",
        {"pools": {pool: sorted(names) for pool, names in sorted(pools_observed.items())}},
    )


def check_flex_taints(flex_nodes):
    if not isinstance(flex_nodes, list) or len(flex_nodes) == 0:
        return _check_entry("flex-taints", "blocked", "no-flex-nodes-observed")
    untainted = []
    for node in flex_nodes:
        if not isinstance(node, dict):
            return _check_entry("flex-taints", "blocked", "invalid-flex-node-record")
        name = node.get("name", "<unnamed>")
        taints = node.get("taints", [])
        if not isinstance(taints, list):
            untainted.append(name)
            continue
        has_noschedule = any(
            isinstance(taint, dict)
            and taint.get("effect") == "NoSchedule"
            and trimmed_nonempty(taint.get("key", ""), 253)
            and trimmed_nonempty(taint.get("value", ""), 63)
            for taint in taints
        )
        if not has_noschedule:
            untainted.append(name)
    if untainted:
        return _check_entry(
            "flex-taints",
            "failed",
            "flex-noschedule-taint-required",
            {"untaintedNodes": sorted(untainted)},
        )
    return _check_entry(
        "flex-taints",
        "passed",
        "flex-noschedule-taints-verified",
        {"flexNodeCount": len(flex_nodes)},
    )


def _all_node_records(nodes):
    return [
        node for group in ("aks", "flex", "flexGateways")
        if isinstance(nodes.get(group), list)
        for node in nodes[group] if isinstance(node, dict) and node.get("name")
    ]


def _check_pod_cidr_hosts(nodes):
    """Verify that Cilium holds the IPv4 addresses Unbounded assigns to unbounded0 and no active Pod uses them."""
    reserved = {}
    missing = set()
    unreserved = []
    for node in nodes:
        net = parse_ipv4_cidr(node.get("podCIDR"))
        if net is None or net.num_addresses < 2:
            missing.add(node["name"])
            continue
        ip = str(net[1])
        reserved[ip] = node["name"]
        routers = node.get("routerAddresses")
        if not isinstance(routers, list) or not routers:
            missing.add(node["name"])
        elif ip not in routers:
            unreserved.append({"node": node["name"], "ip": ip, "routerAddresses": routers})

    conflicts = []
    for node in nodes:
        name = node["name"]
        addresses = node.get("podAddresses")
        if not isinstance(addresses, list):
            missing.add(name)
            continue
        for entry in addresses:
            if (
                not isinstance(entry, dict)
                or not valid_dns_label(entry.get("namespace"))
                or not valid_dns_subdomain(entry.get("pod"))
                or parse_ipv4_address(entry.get("ip")) is None
            ):
                missing.add(name)
                continue
            ip = entry["ip"]
            if ip in reserved:
                conflicts.append({
                    "node": name, "namespace": entry["namespace"], "pod": entry["pod"],
                    "ip": ip, "reservedBy": reserved[ip],
                })
    if conflicts:
        return _check_entry("pod-cidr-hosts", "failed", "pod-ip-conflicts-with-reserved-host", {"conflicts": conflicts})
    if unreserved:
        return _check_entry("pod-cidr-hosts", "failed", "host-address-not-reserved-by-cilium", {"unreserved": unreserved})
    if missing or not nodes:
        return _check_entry("pod-cidr-hosts", "blocked", "incomplete-pod-address-inventory", {"missingNodes": sorted(missing)})
    return _check_entry("pod-cidr-hosts", "passed", "no-pod-ip-conflicts-with-reserved-hosts")


def validate_node_site_pod_cidrs(nodes, sites, *, global_pod_cidr_nets=None):
    """Validate per-node PodCIDR Site containment and pairwise per-node PodCIDR non-overlap."""
    result = {
        "missingPodCIDRNodes": [],
        "unmappedSiteNodes": [],
        "outOfSiteNodePodCIDRs": [],
        "outOfGlobalNodePodCIDRs": [],
        "overlappingNodePodCIDRs": [],
        "overlappingSiteCIDRs": [],
    }
    if not isinstance(nodes, dict) or not isinstance(sites, list):
        return result

    sites_by_name = {}
    parsed_site_node_nets = {}
    parsed_site_pod_nets = {}
    for s_doc in sites:
        if not isinstance(s_doc, dict) or not s_doc.get("name"):
            continue
        s_name = s_doc["name"]
        sites_by_name[s_name] = s_doc
        parsed_site_node_nets[s_name] = [
            net for c in (s_doc.get("nodeCidrs") or []) if (net := parse_ipv4_cidr(c)) is not None
        ]
        parsed_site_pod_nets[s_name] = [
            net for c in (s_doc.get("podCidrs") or []) if (net := parse_ipv4_cidr(c)) is not None
        ]

    site_names_sorted = sorted(sites_by_name)
    for idx, left_s in enumerate(site_names_sorted):
        for right_s in site_names_sorted[idx + 1 :]:
            for ln in parsed_site_pod_nets.get(left_s, []):
                for rn in parsed_site_pod_nets.get(right_s, []):
                    if ln.overlaps(rn):
                        result["overlappingSiteCIDRs"].append(f"podCidrs:{left_s}({ln})<->{right_s}({rn})")
            for ln in parsed_site_node_nets.get(left_s, []):
                for rn in parsed_site_node_nets.get(right_s, []):
                    if ln.overlaps(rn):
                        result["overlappingSiteCIDRs"].append(f"nodeCidrs:{left_s}({ln})<->{right_s}({rn})")

    observed_node_cidrs = []
    for nd in _all_node_records(nodes):
        n_name = nd["name"]
        labels = nd.get("labels", {}) if isinstance(nd.get("labels"), dict) else {}
        internal_ips = [
            addr for raw in (nd.get("internalIPs") or []) if (addr := parse_ipv4_address(raw)) is not None
        ]
        ip_matched_sites = sorted({
            s_name
            for s_name, nets in parsed_site_node_nets.items()
            if any(addr in net for addr in internal_ips for net in nets)
        })
        label_site = labels.get("unbounded-cloud.io/site", "") if isinstance(labels.get("unbounded-cloud.io/site"), str) else ""
        resolved_site = ""
        if label_site:
            if label_site not in sites_by_name:
                result["unmappedSiteNodes"].append(f"{n_name}:unknown-site-label:{label_site}")
            elif ip_matched_sites and label_site not in ip_matched_sites:
                result["unmappedSiteNodes"].append(f"{n_name}:site-label-ip-mismatch:{label_site}")
            else:
                resolved_site = label_site
        elif len(ip_matched_sites) == 1:
            resolved_site = ip_matched_sites[0]
        elif len(ip_matched_sites) > 1:
            result["unmappedSiteNodes"].append(f"{n_name}:ambiguous-site-ip:{','.join(ip_matched_sites)}")
        else:
            result["unmappedSiteNodes"].append(n_name)

        n_pod_cidr = parse_ipv4_cidr(nd.get("podCIDR", ""))
        if n_pod_cidr is None:
            result["missingPodCIDRNodes"].append(n_name)
            continue
        observed_node_cidrs.append((n_name, n_pod_cidr))
        if global_pod_cidr_nets and not any(n_pod_cidr.subnet_of(parent) for parent in global_pod_cidr_nets):
            result["outOfGlobalNodePodCIDRs"].append({"node": n_name, "podCIDR": str(n_pod_cidr)})
        if resolved_site:
            s_pod_nets = parsed_site_pod_nets.get(resolved_site, [])
            if not s_pod_nets or not any(n_pod_cidr.subnet_of(s_net) for s_net in s_pod_nets):
                result["outOfSiteNodePodCIDRs"].append({
                    "node": n_name,
                    "site": resolved_site,
                    "podCIDR": str(n_pod_cidr),
                    "sitePodCidrs": sites_by_name[resolved_site].get("podCidrs", []),
                })

    observed_node_cidrs.sort(key=lambda pair: pair[0])
    for idx, (left_n, left_cidr) in enumerate(observed_node_cidrs):
        for right_n, right_cidr in observed_node_cidrs[idx + 1 :]:
            if left_cidr.overlaps(right_cidr):
                result["overlappingNodePodCIDRs"].append({
                    "leftNode": left_n,
                    "leftPodCIDR": str(left_cidr),
                    "rightNode": right_n,
                    "rightPodCIDR": str(right_cidr),
                })

    return result


def _parse_wireguard_gateway_reachability_map(entry):
    """Extract per-member WireGuard endpoint reachability observations from a firewall entry."""
    if not isinstance(entry, dict) or entry.get("reachable") is not True:
        return None
    if "port" in entry and entry.get("port") is not None:
        return None
    raw_gw = entry.get("gatewayEndpoints") if "gatewayEndpoints" in entry else entry.get("gatewayPorts")
    if isinstance(raw_gw, dict):
        return raw_gw
    if isinstance(raw_gw, list):
        out = {}
        for item in raw_gw:
            if not isinstance(item, dict) or not isinstance(item.get("node"), str) or not item["node"].strip():
                return None
            out[item["node"].strip()] = item
        return out
    return None


def _published_gateway_port(gp, node_name):
    """Return the published WireGuard UDP port for node_name in GatewayPool summary gp, or None."""
    if not isinstance(gp, dict) or not isinstance(node_name, str) or not node_name:
        return None
    wg_min, wg_max = UNBOUNDED_WIREGUARD_PORT_RANGE
    ports_map = gp.get("publishedPorts")
    if isinstance(ports_map, dict):
        p_val = ports_map.get(node_name)
        if type(p_val) is int and wg_min <= p_val <= wg_max:
            return p_val
    eps_map = gp.get("publishedEndpoints")
    if isinstance(eps_map, dict) and isinstance(eps_map.get(node_name), list) and eps_map[node_name]:
        first_ep = eps_map[node_name][0]
        if isinstance(first_ep, dict):
            ep_port = first_ep.get("port")
            if type(ep_port) is int and wg_min <= ep_port <= wg_max:
                return ep_port
    return None


def _serving_gateway_names_for_pool(gp):
    """Return serving member names for a GatewayPool summary record."""
    if not isinstance(gp, dict):
        return []
    has_pub = isinstance(gp.get("publishedNodes"), list)
    pub_set = {str(n) for n in (gp.get("publishedNodes") or []) if isinstance(n, str) and n}
    has_gpn = isinstance(gp.get("gatewayPoolNodes"), list)
    gpn_set = {str(n) for n in (gp.get("gatewayPoolNodes") or []) if isinstance(n, str) and n}
    if has_pub:
        return sorted(pub_set & gpn_set) if has_gpn else sorted(pub_set)
    return sorted(str(n) for n in (gp.get("matchedNodes") or []) if isinstance(n, str) and n)


def _resolve_member_selected_internal_endpoint(nd_obj, gp, m_name):
    """Resolve the internal IPv4 address and port that same-Site peers select for gateway member m_name."""
    default_port = _published_gateway_port(gp, m_name)
    pub_int_eps = (
        gp.get("publishedInternalEndpoints")
        if isinstance(gp, dict) and isinstance(gp.get("publishedInternalEndpoints"), dict)
        else {}
    )
    if m_name in pub_int_eps and isinstance(pub_int_eps[m_name], list) and pub_int_eps[m_name]:
        first_ep = pub_int_eps[m_name][0]
        if isinstance(first_ep, dict) and parse_ipv4_address(first_ep.get("ip", "")) is not None:
            ep_port = first_ep.get("port") if type(first_ep.get("port")) is int else default_port
            return {"ip": first_ep["ip"], "port": ep_port}
        return {"ip": None, "port": default_port}

    pub_int_ips = (
        gp.get("publishedInternalIPs")
        if isinstance(gp, dict) and isinstance(gp.get("publishedInternalIPs"), dict)
        else {}
    )
    if m_name in pub_int_ips and isinstance(pub_int_ips[m_name], list) and pub_int_ips[m_name]:
        first_ip = pub_int_ips[m_name][0]
        if isinstance(first_ip, str) and parse_ipv4_address(first_ip) is not None:
            return {"ip": first_ip, "port": default_port}
        return {"ip": None, "port": default_port}

    int_ips = [
        ip for ip in ((nd_obj.get("internalIPs") if isinstance(nd_obj, dict) else None) or [])
        if isinstance(ip, str) and parse_ipv4_address(ip) is not None
    ]
    return {"ip": int_ips[0] if int_ips else None, "port": default_port}


def _collect_local_gateway_leg_expectations(unbounded, nodes):
    """Collect expected published internal IP and port per serving AKS (External) and Flex (Internal) gateway member."""
    aks_local = {}
    flex_local = {}
    if not isinstance(unbounded, dict):
        return aks_local, flex_local
    nodes_by_name = {}
    if isinstance(nodes, dict):
        for grp_key in ("aks", "flex", "flexGateways"):
            for nd in (nodes.get(grp_key) or []):
                if isinstance(nd, dict) and isinstance(nd.get("name"), str) and nd["name"]:
                    nodes_by_name[nd["name"]] = nd
    for gp in (unbounded.get("gatewayPools") or []):
        if not isinstance(gp, dict):
            continue
        gp_type = gp.get("type", "")
        target_map = aks_local if gp_type == "External" else (flex_local if gp_type == "Internal" else None)
        if target_map is None:
            continue
        for m_name in _serving_gateway_names_for_pool(gp):
            target_map[m_name] = _resolve_member_selected_internal_endpoint(
                nodes_by_name.get(m_name, {}), gp, m_name
            )
    return aks_local, flex_local


def _flex_local_gateway_hop_required(unbounded, nodes):
    """Return False only when no Internal GatewayPool exists and all Flex Sites use confirmed direct External assignments."""
    if not isinstance(unbounded, dict):
        return True
    gw_pools = [g for g in (unbounded.get("gatewayPools") or []) if isinstance(g, dict)]
    if any(g.get("type") == "Internal" for g in gw_pools):
        return True
    ext_names = {g["name"] for g in gw_pools if g.get("type") == "External" and g.get("name")}
    sites = [s for s in (unbounded.get("sites") or []) if isinstance(s, dict) and s.get("name")]
    if len(sites) < 2 or not ext_names:
        return True
    aks_nodes = (nodes.get("aks") or []) if isinstance(nodes, dict) else []
    sites_by_name = {s["name"]: s for s in sites}
    aks_sites = set()
    for nd in aks_nodes:
        if not isinstance(nd, dict):
            continue
        lbl_s = (nd.get("labels") or {}).get("unbounded-cloud.io/site", "")
        if isinstance(lbl_s, str) and lbl_s in sites_by_name:
            aks_sites.add(lbl_s)
            continue
        for raw_ip in (nd.get("internalIPs") or []):
            addr = parse_ipv4_address(raw_ip)
            if addr is not None:
                for s_nm, s_doc in sites_by_name.items():
                    if any(
                        addr in net
                        for raw_c in (s_doc.get("nodeCidrs") or [])
                        if (net := parse_ipv4_cidr(raw_c)) is not None
                    ):
                        aks_sites.add(s_nm)
    if not aks_sites and "cluster" in sites_by_name:
        aks_sites.add("cluster")
    flex_sites = [s_nm for s_nm in sites_by_name if s_nm not in aks_sites]
    if not flex_sites:
        return True
    direct_ext_sites = set()
    for assign in (unbounded.get("siteGatewayPoolAssignments") or []):
        if not isinstance(assign, dict) or assign.get("enabled", True) is False:
            continue
        if assign.get("tunnelProtocol") != "WireGuard":
            continue
        a_gps = {g for g in (assign.get("gatewayPools") or []) if isinstance(g, str)}
        if a_gps & ext_names:
            for s_nm in (assign.get("sites") or []):
                if isinstance(s_nm, str):
                    direct_ext_sites.add(s_nm)
    return not set(flex_sites).issubset(direct_ext_sites)


def _local_wireguard_leg_valid(entry, expected_members, *, applicable=True):
    """Verify site-local WireGuard reachability and return path across all serving gateway members and ports."""
    if not applicable:
        return True
    if not isinstance(entry, dict) or entry.get("reachable") is not True or not expected_members:
        return False
    gw_map = _parse_wireguard_gateway_reachability_map(entry)
    if not isinstance(gw_map, dict) or not set(expected_members).issubset(set(gw_map)):
        return False
    wg_min, wg_max = UNBOUNDED_WIREGUARD_PORT_RANGE
    for m_name, exp in expected_members.items():
        obs = gw_map.get(m_name)
        if not isinstance(obs, dict) or obs.get("reachable") is not True:
            return False
        if not (obs.get("returnReachable") is True or obs.get("bidirectional") is True):
            return False
        parsed = _parse_endpoint_ip_port(obs)
        if parsed is None:
            return False
        probed_ip, probed_port = parsed
        exp_ip = exp.get("ip")
        exp_port = exp.get("port")
        if exp_ip is None or type(exp_port) is not int or not (wg_min <= exp_port <= wg_max):
            return False
        if probed_ip != exp_ip or probed_port != exp_port:
            return False
    return True


def _collect_expected_healthcheck_sessions(unbounded, nodes=None):
    """Collect enabled inner-tunnel UDP health-check sessions keyed by (role, source, peer, port)."""
    if not isinstance(unbounded, dict):
        return None
    sites = [s for s in (unbounded.get("sites") or []) if isinstance(s, dict) and s.get("name")]
    sites_by_name = {s["name"]: s for s in sites}
    gw_pools = [g for g in (unbounded.get("gatewayPools") or []) if isinstance(g, dict) and g.get("name")]
    gw_pools_by_name = {g["name"]: g for g in gw_pools}

    def _node_site_for_hc(nd, *, is_aks=False):
        if not isinstance(nd, dict):
            return ""
        lbl_s = (nd.get("labels") or {}).get("unbounded-cloud.io/site", "")
        if isinstance(lbl_s, str) and lbl_s in sites_by_name:
            return lbl_s
        matched = [
            s_nm
            for s_nm, s_doc in sites_by_name.items()
            if any(
                addr in net
                for raw_ip in (nd.get("internalIPs") or [])
                if (addr := parse_ipv4_address(raw_ip)) is not None
                for raw_c in (s_doc.get("nodeCidrs") or [])
                if (net := parse_ipv4_cidr(raw_c)) is not None
            )
        ]
        if len(matched) == 1:
            return matched[0]
        if is_aks and not matched and "cluster" in sites_by_name and not (sites_by_name["cluster"].get("nodeCidrs") or []):
            return "cluster"
        return ""

    site_nodes_map = {}
    if isinstance(nodes, dict):
        for grp_key in ("aks", "flex", "flexGateways"):
            for nd in (nodes.get(grp_key) or []):
                if not isinstance(nd, dict) or not nd.get("name"):
                    continue
                s_nm = _node_site_for_hc(nd, is_aks=(grp_key == "aks"))
                if s_nm:
                    site_nodes_map.setdefault(s_nm, set()).add(nd["name"])

    sessions = []
    same_pool_gw_pairs = set()

    # 1. Same-pool gateway-to-gateway health sessions for multi-member GatewayPools
    for gp in gw_pools:
        if gp.get("healthCheckEnabled") is not True:
            continue
        hp = gp.get("healthCheckPort")
        eff_hp = hp if (type(hp) is int and 1 <= hp <= 65535) else DEFAULT_UNBOUNDED_HEALTHCHECK_PORT
        serving = sorted(set(_serving_gateway_names_for_pool(gp)))
        for idx_a in range(len(serving)):
            for idx_b in range(idx_a + 1, len(serving)):
                m_a, m_b = serving[idx_a], serving[idx_b]
                same_pool_gw_pairs.add((m_a, m_b))
                sessions.append({
                    "role": "gateway-pool",
                    "source": m_a,
                    "peer": m_b,
                    "gatewayPool": gp["name"],
                    "port": eff_hp,
                })

    # 2. Site-to-gateway health sessions per enabled SiteGatewayPoolAssignment (Site -> serving member)
    seen_s2g = set()
    for assign in (unbounded.get("siteGatewayPoolAssignments") or []):
        if not isinstance(assign, dict) or assign.get("enabled", True) is False:
            continue
        if assign.get("healthCheckEnabled") is False:
            continue
        a_hp = assign.get("healthCheckPort")
        for s_name in (assign.get("sites") or []):
            if not isinstance(s_name, str) or not s_name or (sites_by_name and s_name not in sites_by_name):
                continue
            s_node_set = site_nodes_map.get(s_name, set())
            for gp_name in (assign.get("gatewayPools") or []):
                gp = gw_pools_by_name.get(gp_name)
                if not isinstance(gp, dict):
                    continue
                if gp.get("healthCheckEnabled") is not True and assign.get("healthCheckEnabled") is not True:
                    continue
                gp_hp = gp.get("healthCheckPort")
                eff_hp = (
                    a_hp
                    if (type(a_hp) is int and 1 <= a_hp <= 65535)
                    else (gp_hp if (type(gp_hp) is int and 1 <= gp_hp <= 65535) else DEFAULT_UNBOUNDED_HEALTHCHECK_PORT)
                )
                for m_name in _serving_gateway_names_for_pool(gp):
                    if s_node_set and not any(nd_nm != m_name for nd_nm in s_node_set):
                        continue
                    s2g_key = (s_name, m_name, gp_name, eff_hp)
                    if s2g_key not in seen_s2g:
                        seen_s2g.add(s2g_key)
                        sessions.append({
                            "role": "site-to-gateway",
                            "source": s_name,
                            "peer": m_name,
                            "gatewayPool": gp_name,
                            "port": eff_hp,
                        })

    # 3. Cross-pool gateway peering health sessions per enabled GatewayPoolPeering
    seen_peerings = set()
    for pr in (unbounded.get("gatewayPoolPeerings") or []):
        if not isinstance(pr, dict) or pr.get("enabled", True) is False or pr.get("healthCheckEnabled") is not True:
            continue
        p_hp = pr.get("healthCheckPort")
        eff_hp = p_hp if (type(p_hp) is int and 1 <= p_hp <= 65535) else DEFAULT_UNBOUNDED_HEALTHCHECK_PORT
        p_gps = [g for g in dict.fromkeys(pr.get("gatewayPools") or []) if isinstance(g, str) and g in gw_pools_by_name]
        for idx_a in range(len(p_gps)):
            for idx_b in range(idx_a + 1, len(p_gps)):
                gp_a, gp_b = gw_pools_by_name[p_gps[idx_a]], gw_pools_by_name[p_gps[idx_b]]
                if gp_a.get("type") == "External" and gp_b.get("type") == "Internal":
                    src_gp, dst_gp = gp_b, gp_a
                else:
                    src_gp, dst_gp = gp_a, gp_b
                for src_m in _serving_gateway_names_for_pool(src_gp):
                    for dst_m in _serving_gateway_names_for_pool(dst_gp):
                        pr_key = (min(src_m, dst_m), max(src_m, dst_m), eff_hp)
                        if pr_key not in seen_peerings:
                            seen_peerings.add(pr_key)
                            sessions.append({
                                "role": "peering",
                                "source": src_m,
                                "peer": dst_m,
                                "peering": pr.get("name", ""),
                                "port": eff_hp,
                            })

    # 4. Ordinary same-Site mesh health sessions per Site when manageSameSitePodRoutes is enabled
    #    (respecting each Site's own healthCheckSettings without any snapshot-wide skip or gateway waiver).
    if unbounded.get("manageSameSitePodRoutes") is True:
        raw_node_hp = unbounded.get("nodeHealthCheckPort", DEFAULT_UNBOUNDED_HEALTHCHECK_PORT)
        default_node_hp = raw_node_hp if (type(raw_node_hp) is int and 1 <= raw_node_hp <= 65535) else "invalid"
        for s_name, n_set in sorted(site_nodes_map.items()):
            s_doc = sites_by_name.get(s_name, {})
            if "healthCheckEnabled" in s_doc and s_doc.get("healthCheckEnabled") is not None:
                s_hc_en = s_doc.get("healthCheckEnabled")
                if type(s_hc_en) is not bool:
                    s_hc_en = "invalid"
            elif isinstance(s_doc.get("healthCheckSettings"), dict) and "enabled" in s_doc["healthCheckSettings"]:
                s_hc_en = _parse_scalar_bool_token(s_doc["healthCheckSettings"].get("enabled"))
            else:
                s_hc_en = True
            if s_hc_en is False:
                continue
            raw_s_hp = s_doc.get("healthCheckPort")
            if raw_s_hp is None and isinstance(s_doc.get("healthCheckSettings"), dict):
                raw_s_hp = (
                    s_doc["healthCheckSettings"].get("port")
                    if s_doc["healthCheckSettings"].get("port") is not None
                    else s_doc["healthCheckSettings"].get("udpPort")
                )
            if s_hc_en == "invalid":
                eff_s_hp = "invalid"
            elif raw_s_hp is None:
                eff_s_hp = default_node_hp
            elif type(raw_s_hp) is int and 1 <= raw_s_hp <= 65535:
                eff_s_hp = raw_s_hp
            else:
                eff_s_hp = "invalid"

            n_sorted = sorted(n_set)
            if len(n_sorted) < 2:
                if eff_s_hp == "invalid":
                    sessions.append({"role": "same-site", "site": s_name, "source": s_name, "peer": s_name, "port": "invalid"})
                continue
            for idx_a in range(len(n_sorted)):
                for idx_b in range(idx_a + 1, len(n_sorted)):
                    n_a, n_b = n_sorted[idx_a], n_sorted[idx_b]
                    if (n_a, n_b) in same_pool_gw_pairs:
                        continue
                    sessions.append({
                        "role": "same-site",
                        "site": s_name,
                        "source": n_a,
                        "peer": n_b,
                        "port": eff_s_hp,
                    })

    return sessions


def encode_same_site_mesh_coverage(nodes, verified_pairs, *, port=DEFAULT_UNBOUNDED_HEALTHCHECK_PORT):
    """Encode exact per-peer bidirectional health-check coverage as a compact upper-triangular hex bitset."""
    uniq_nodes = list(dict.fromkeys(str(n).strip() for n in (nodes or []) if isinstance(n, str) and str(n).strip()))
    n_cnt = len(uniq_nodes)
    num_pairs = (n_cnt * (n_cnt - 1)) // 2
    pair_set = set()
    for pr in (verified_pairs or ()):
        if isinstance(pr, (list, tuple)) and len(pr) == 2:
            a, b = str(pr[0]).strip(), str(pr[1]).strip()
            if a and b and a != b:
                pair_set.add((min(a, b), max(a, b)))
    hex_digits = []
    cur_nibble = 0
    bit_pos = 0
    for i in range(n_cnt):
        for j in range(i + 1, n_cnt):
            a, b = uniq_nodes[i], uniq_nodes[j]
            bit_val = 1 if (min(a, b), max(a, b)) in pair_set else 0
            cur_nibble = (cur_nibble << 1) | bit_val
            bit_pos += 1
            if bit_pos == 4:
                hex_digits.append(f"{cur_nibble:x}")
                cur_nibble = 0
                bit_pos = 0
    if bit_pos > 0:
        cur_nibble <<= 4 - bit_pos
        hex_digits.append(f"{cur_nibble:x}")
    return {
        "reachable": len(pair_set) >= num_pairs and num_pairs > 0,
        "returnReachable": len(pair_set) >= num_pairs and num_pairs > 0,
        "port": port,
        "nodes": uniq_nodes,
        "peerBitmapHex": "".join(hex_digits),
    }


def _decode_same_site_mesh_coverage(site_entry):
    """Decode compact sameSiteMesh[site] entry -> (port, set_of_ordered_min_max_pairs) or (None, None)."""
    if not isinstance(site_entry, dict):
        return None, None
    if site_entry.get("reachable") is False or site_entry.get("returnReachable") is False or site_entry.get("bidirectional") is False:
        return None, None
    port = site_entry.get("port")
    if type(port) is not int or not (1 <= port <= 65535):
        return None, None
    raw_nodes = site_entry.get("nodes")
    raw_hex = site_entry.get("peerBitmapHex")
    if not isinstance(raw_nodes, list) or len(raw_nodes) < 2 or not isinstance(raw_hex, str):
        return None, None
    clean_nodes = []
    seen_n = set()
    for n in raw_nodes:
        if not isinstance(n, str) or not n.strip() or n.strip() in seen_n:
            return None, None
        clean_nodes.append(n.strip())
        seen_n.add(n.strip())
    n_cnt = len(clean_nodes)
    num_pairs = (n_cnt * (n_cnt - 1)) // 2
    expected_hex_len = (num_pairs + 3) // 4
    if len(raw_hex) != expected_hex_len or re.fullmatch(r"[0-9a-fA-F]+", raw_hex) is None:
        return None, None
    trailing_unused = (expected_hex_len * 4) - num_pairs
    if trailing_unused > 0:
        last_nib = int(raw_hex[-1], 16)
        if last_nib & ((1 << trailing_unused) - 1) != 0:
            return None, None
    covered_pairs = set()
    pair_idx = 0
    for i in range(n_cnt):
        for j in range(i + 1, n_cnt):
            nib = int(raw_hex[pair_idx // 4], 16)
            bit_val = (nib >> (3 - (pair_idx % 4))) & 1
            if bit_val == 1:
                a, b = clean_nodes[i], clean_nodes[j]
                covered_pairs.add((min(a, b), max(a, b)))
            pair_idx += 1
    return port, covered_pairs


def _tunnel_healthcheck_valid(entry, *, expected_sessions=None):
    """Require bidirectional inner-tunnel UDP health-check replies for every enabled source-peer relationship."""
    if not isinstance(entry, dict) or entry.get("reachable") is not True:
        return False
    if expected_sessions is None or not isinstance(expected_sessions, (list, tuple)):
        return False
    if not expected_sessions:
        return entry.get("returnReachable") is True or entry.get("bidirectional") is True
    raw_sessions = entry.get("sessions") if isinstance(entry.get("sessions"), list) else []
    raw_compact_mesh = entry.get("sameSiteMesh") if isinstance(entry.get("sameSiteMesh"), dict) else {}
    decoded_mesh_by_site = {}
    for s_nm, s_mesh_entry in raw_compact_mesh.items():
        m_port, m_pairs = _decode_same_site_mesh_coverage(s_mesh_entry)
        if m_port is None or m_pairs is None:
            return False
        decoded_mesh_by_site[str(s_nm)] = (m_port, m_pairs)
    if not raw_sessions and not decoded_mesh_by_site:
        return False
    for req in expected_sessions:
        exp_port = req.get("port")
        if type(exp_port) is not int or not (1 <= exp_port <= 65535):
            return False
        req_role = req["role"]
        if req_role == "same-site" and req.get("site") in decoded_mesh_by_site:
            m_port, m_pairs = decoded_mesh_by_site[req["site"]]
            pair_key = (min(req["source"], req["peer"]), max(req["source"], req["peer"]))
            if m_port == exp_port and pair_key in m_pairs:
                continue
        matched = False
        for obs in raw_sessions:
            if not isinstance(obs, dict) or obs.get("reachable") is not True:
                continue
            if not (obs.get("returnReachable") is True or obs.get("bidirectional") is True):
                continue
            obs_role = str(obs.get("role") or obs.get("kind") or obs.get("peerRole") or "").strip()
            if obs_role != req_role:
                continue
            obs_src = str(obs.get("source") or obs.get("sourceSite") or obs.get("sourcePeer") or "").strip()
            obs_peer = str(obs.get("peer") or obs.get("target") or obs.get("member") or "").strip()
            if req_role == "site-to-gateway":
                if obs_src != req["source"] or obs_peer != req["peer"]:
                    continue
                if obs.get("gatewayPool") and str(obs["gatewayPool"]).strip() != req.get("gatewayPool"):
                    continue
            else:
                if obs_src == obs_peer or {obs_src, obs_peer} != {req["source"], req["peer"]}:
                    continue
                if req_role == "same-site" and obs.get("site") and str(obs["site"]).strip() != req.get("site"):
                    continue
            obs_port = obs.get("port")
            if obs_port is None and isinstance(obs.get("endpoint"), str):
                parsed = _parse_endpoint_ip_port(obs["endpoint"])
                obs_port = parsed[1] if parsed is not None else "invalid"
            if type(obs_port) is not int or obs_port != exp_port:
                continue
            matched = True
            break
        if not matched:
            return False
    if "port" in entry and entry.get("port") is not None:
        top_p = entry.get("port")
        if type(top_p) is not int or top_p not in {r["port"] for r in expected_sessions}:
            return False
    return True


def _collect_populated_mesh_sites(unbounded, nodes):
    """Return (populated_aks_sites, populated_flex_sites) containing Sites with >= 2 nodes."""
    if not isinstance(unbounded, dict) or not isinstance(nodes, dict):
        return [], []
    sites = [s for s in (unbounded.get("sites") or []) if isinstance(s, dict) and s.get("name")]
    sites_by_name = {s["name"]: s for s in sites}
    if not sites_by_name:
        return [], []

    def _node_site(nd):
        if not isinstance(nd, dict):
            return ""
        lbl_s = (nd.get("labels") or {}).get("unbounded-cloud.io/site", "")
        if isinstance(lbl_s, str) and lbl_s in sites_by_name:
            return lbl_s
        matched = [
            s_nm
            for s_nm, s_doc in sites_by_name.items()
            if any(
                addr in net
                for raw_ip in (nd.get("internalIPs") or [])
                if (addr := parse_ipv4_address(raw_ip)) is not None
                for raw_c in (s_doc.get("nodeCidrs") or [])
                if (net := parse_ipv4_cidr(raw_c)) is not None
            )
        ]
        return matched[0] if len(matched) == 1 else ""

    aks_nodes = nodes.get("aks") or []
    aks_counts = {}
    for nd in aks_nodes:
        s_nm = _node_site(nd)
        if s_nm:
            aks_counts[s_nm] = aks_counts.get(s_nm, 0) + 1
    aks_site_set = set(aks_counts) or ({"cluster"} if "cluster" in sites_by_name else set())

    flex_counts = {}
    for grp_key in ("flex", "flexGateways"):
        for nd in (nodes.get(grp_key) or []):
            s_nm = _node_site(nd)
            if s_nm and s_nm not in aks_site_set:
                flex_counts[s_nm] = flex_counts.get(s_nm, 0) + 1

    pop_aks = sorted(s for s, cnt in aks_counts.items() if cnt >= 2)
    pop_flex = sorted(s for s, cnt in flex_counts.items() if cnt >= 2)
    return pop_aks, pop_flex


def _intra_site_wireguard_mesh_valid(entry, *, expected_sites=None, expected_port=DEFAULT_UNBOUNDED_SAME_SITE_PORT):
    """Verify bidirectional intra-site WireGuard mesh for each populated multi-node Site; inapplicable for singletons."""
    req_sites = list(expected_sites) if isinstance(expected_sites, (list, tuple, set)) else []
    if not req_sites:
        return True
    if type(expected_port) is not int or not (1 <= expected_port <= 65535):
        return False
    if not isinstance(entry, dict) or entry.get("reachable") is not True:
        return False
    sites_map = entry.get("sites")
    if not isinstance(sites_map, dict):
        if len(req_sites) == 1 and str(entry.get("site") or "").strip() == req_sites[0]:
            sites_map = {req_sites[0]: entry}
        else:
            return False
    if not set(req_sites).issubset(set(sites_map)):
        return False
    for s_name in req_sites:
        s_obs = sites_map.get(s_name)
        if not isinstance(s_obs, dict) or s_obs.get("reachable") is not True:
            return False
        if not (s_obs.get("returnReachable") is True or s_obs.get("bidirectional") is True):
            return False
        if "port" in s_obs and s_obs.get("port") is not None:
            p_val = s_obs.get("port")
            if type(p_val) is not int or p_val != expected_port:
                return False
    if "port" in entry and entry.get("port") is not None:
        top_p = entry.get("port")
        if type(top_p) is not int or top_p != expected_port:
            return False
    return True


def _build_required_cross_site_wireguard_legs(unbounded, nodes, *, disallowed_nets=()):
    """Build required cross-site WireGuard legs bound to sourceSite, peerRole, sourcePeer, selected IP, and exact port.

    - Direct Site -> External GatewayPool assignment: worker dials destination gateway's published port.
    - Peered Internal -> External GatewayPool: source Internal gateway member dials its own assigned port.
    """
    if not isinstance(unbounded, dict):
        return []
    sites = [s for s in (unbounded.get("sites") or []) if isinstance(s, dict) and s.get("name")]
    sites_by_name = {s["name"]: s for s in sites}
    gw_pools = [g for g in (unbounded.get("gatewayPools") or []) if isinstance(g, dict) and g.get("name")]
    ext_pools = {g["name"]: g for g in gw_pools if g.get("type") == "External"}
    int_pools = {g["name"]: g for g in gw_pools if g.get("type") == "Internal"}
    if not sites_by_name or not ext_pools:
        return []

    aks_nodes = (nodes.get("aks") or []) if isinstance(nodes, dict) else []
    _, ext_selected_eps = _collect_serving_external_gateway_endpoints(
        unbounded, aks_nodes, disallowed_nets=disallowed_nets
    )

    site_to_gws = {}
    for assign in (unbounded.get("siteGatewayPoolAssignments") or []):
        if not isinstance(assign, dict) or assign.get("enabled", True) is False:
            continue
        for s_name in (assign.get("sites") or []):
            for g_name in (assign.get("gatewayPools") or []):
                if isinstance(s_name, str) and isinstance(g_name, str):
                    site_to_gws.setdefault(s_name, []).append(g_name)

    int_to_ext_peers = {}
    for pr in (unbounded.get("gatewayPoolPeerings") or []):
        if not isinstance(pr, dict) or pr.get("enabled", True) is False:
            continue
        p_gws = [g for g in (pr.get("gatewayPools") or []) if isinstance(g, str)]
        exts = [g for g in p_gws if g in ext_pools]
        for g in p_gws:
            if g in int_pools and exts:
                int_to_ext_peers.setdefault(g, set()).update(exts)

    aks_sites = set()
    for nd in aks_nodes:
        if not isinstance(nd, dict):
            continue
        lbl_s = (nd.get("labels") or {}).get("unbounded-cloud.io/site", "")
        if isinstance(lbl_s, str) and lbl_s in sites_by_name:
            aks_sites.add(lbl_s)
            continue
        for raw_ip in (nd.get("internalIPs") or []):
            addr = parse_ipv4_address(raw_ip)
            if addr is None:
                continue
            for s_nm, s_doc in sites_by_name.items():
                if any(
                    addr in net
                    for raw_c in (s_doc.get("nodeCidrs") or [])
                    if (net := parse_ipv4_cidr(raw_c)) is not None
                ):
                    aks_sites.add(s_nm)
    if not aks_sites and "cluster" in sites_by_name:
        aks_sites.add("cluster")

    flex_sites = sorted(s_nm for s_nm in sites_by_name if s_nm not in aks_sites)
    required_legs = []
    for s_name in flex_sites:
        assigned_gps = sorted(set(site_to_gws.get(s_name, [])))
        for gp_name in assigned_gps:
            if gp_name in ext_pools:
                ext_gp = ext_pools[gp_name]
                for ext_node in _serving_gateway_names_for_pool(ext_gp):
                    sel_list = ext_selected_eps.get(ext_node) or []
                    dest_ip = sel_list[0]["ip"] if sel_list and isinstance(sel_list[0], dict) else None
                    dest_port = _published_gateway_port(ext_gp, ext_node)
                    required_legs.append({
                        "sourceSite": s_name,
                        "peerRole": "direct",
                        "sourcePeer": s_name,
                        "targetGatewayPool": gp_name,
                        "targetNode": ext_node,
                        "expectedIP": dest_ip,
                        "expectedPort": dest_port,
                    })
            elif gp_name in int_pools:
                int_gp = int_pools[gp_name]
                src_members = _serving_gateway_names_for_pool(int_gp)
                peered_exts = sorted(int_to_ext_peers.get(gp_name, set()))
                for src_gw in src_members:
                    src_port = _published_gateway_port(int_gp, src_gw)
                    for ext_gp_name in peered_exts:
                        ext_gp = ext_pools[ext_gp_name]
                        for ext_node in _serving_gateway_names_for_pool(ext_gp):
                            sel_list = ext_selected_eps.get(ext_node) or []
                            dest_ip = sel_list[0]["ip"] if sel_list and isinstance(sel_list[0], dict) else None
                            required_legs.append({
                                "sourceSite": s_name,
                                "peerRole": "peering",
                                "sourcePeer": src_gw,
                                "targetGatewayPool": ext_gp_name,
                                "targetNode": ext_node,
                                "expectedIP": dest_ip,
                                "expectedPort": src_port,
                            })
    return required_legs


def _verify_cross_site_wireguard_legs(entry, required_legs, *, disallowed_nets=()):
    """Verify every required cross-site WireGuard leg against its bound sourceSite, peerRole, sourcePeer, IP, and port."""
    if not isinstance(entry, dict) or entry.get("reachable") is not True or not required_legs:
        return False, set(), list(required_legs or [])
    if "port" in entry and entry.get("port") is not None:
        return False, set(), list(required_legs)
    raw_legs = entry.get("legs")
    if not isinstance(raw_legs, list) or len(raw_legs) == 0:
        return False, set(), list(required_legs)

    wg_min, wg_max = UNBOUNDED_WIREGUARD_PORT_RANGE
    unverified = []
    verified_targets = set()
    targets_with_unverified = set()

    for req in required_legs:
        t_node = req["targetNode"]
        exp_ip = req.get("expectedIP")
        exp_port = req.get("expectedPort")
        if (
            not isinstance(exp_ip, str)
            or not _is_public_routable_ipv4(exp_ip, disallowed_nets=disallowed_nets)
            or type(exp_port) is not int
            or not (wg_min <= exp_port <= wg_max)
        ):
            unverified.append(req)
            targets_with_unverified.add(t_node)
            continue

        matched_leg = False
        for obs in raw_legs:
            if not isinstance(obs, dict) or obs.get("reachable") is not True:
                continue
            if "returnReachable" in obs and obs.get("returnReachable") is not True:
                continue
            if "bidirectional" in obs and obs.get("bidirectional") is not True:
                continue
            obs_site = str(obs.get("sourceSite") or "").strip()
            obs_role = str(obs.get("peerRole") or "").strip()
            obs_target = str(obs.get("node") or obs.get("targetNode") or obs.get("targetGateway") or "").strip()
            if obs_site != req["sourceSite"] or obs_role != req["peerRole"] or obs_target != t_node:
                continue
            if req["peerRole"] == "peering":
                obs_peer = str(obs.get("sourcePeer") or obs.get("sourceGateway") or obs.get("peer") or "").strip()
                if obs_peer != req["sourcePeer"]:
                    continue
            else:
                raw_peer = obs.get("sourcePeer") or obs.get("peer")
                if raw_peer is not None and str(raw_peer).strip() != req["sourceSite"]:
                    continue
            parsed = _parse_endpoint_ip_port(obs)
            if parsed is None:
                continue
            probed_ip, probed_port = parsed
            if probed_ip == exp_ip and probed_port == exp_port:
                matched_leg = True
                break

        if matched_leg:
            verified_targets.add(t_node)
        else:
            unverified.append(req)
            targets_with_unverified.add(t_node)

    fully_verified_targets = verified_targets - targets_with_unverified
    return len(unverified) == 0, fully_verified_targets, unverified


def _resolve_node_unbounded_site(node_rec, sites_by_name):
    """Resolve the single Unbounded Site owning node_rec via label or internalIPs in Site.nodeCidrs."""
    if not isinstance(node_rec, dict) or not isinstance(sites_by_name, dict):
        return ""
    labels = node_rec.get("labels", {}) if isinstance(node_rec.get("labels"), dict) else {}
    label_site = labels.get("unbounded-cloud.io/site", "") if isinstance(labels.get("unbounded-cloud.io/site"), str) else ""
    internal_ips = [
        addr for raw in (node_rec.get("internalIPs") or []) if (addr := parse_ipv4_address(raw)) is not None
    ]
    ip_matched = sorted({
        s_name
        for s_name, s_doc in sites_by_name.items()
        if isinstance(s_doc, dict)
        and any(
            addr in net
            for addr in internal_ips
            for raw_c in (s_doc.get("nodeCidrs") or [])
            if (net := parse_ipv4_cidr(raw_c)) is not None
        )
    })
    if label_site and label_site in sites_by_name:
        if ip_matched and label_site not in ip_matched:
            return ""
        return label_site
    if len(ip_matched) == 1:
        return ip_matched[0]
    return ""


def check_unbounded_nfs_routing_and_storage(
    unbounded,
    nodes,
    csi,
    *,
    networks=None,
    runtime_classes=None,
    flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL,
    target_pool_storage_classes=None,
):
    """Validate dedicated Flex gateway separation, per-pool Site/gateway/peer NFS routing, and HOME StorageClasses."""
    if not isinstance(unbounded, dict) or unbounded.get("installed") is not True:
        return _check_entry("unbounded-nfs-storage", "failed", "unbounded-net-required-for-flex-nfs-routing")
    if not isinstance(csi, dict):
        return _check_entry("unbounded-nfs-storage", "blocked", "missing-csi-observation")

    issues = []
    nodes_dict = nodes if isinstance(nodes, dict) else {}
    aks_list = nodes_dict.get("aks", []) if isinstance(nodes_dict.get("aks"), list) else []
    flex_list = nodes_dict.get("flex", []) if isinstance(nodes_dict.get("flex"), list) else []
    flex_gw_list = nodes_dict.get("flexGateways", []) if isinstance(nodes_dict.get("flexGateways"), list) else []
    flex_worker_names = {n.get("name") for n in flex_list if isinstance(n, dict) and n.get("name")}

    rc_list = runtime_classes if isinstance(runtime_classes, list) else []
    rc_selectors = [
        rc.get("nodeSelector", {})
        for rc in rc_list
        if isinstance(rc, dict) and isinstance(rc.get("nodeSelector"), dict) and rc.get("nodeSelector")
    ]
    gw_pools = unbounded.get("gatewayPools") if isinstance(unbounded.get("gatewayPools"), list) else []
    gw_selectors = [
        gp.get("nodeSelector", {})
        for gp in gw_pools
        if isinstance(gp, dict) and isinstance(gp.get("nodeSelector"), dict) and gp.get("nodeSelector")
    ]
    gw_matched_names = {
        m
        for gp in gw_pools
        if isinstance(gp, dict)
        for m in (gp.get("matchedNodes") or [])
        if isinstance(m, str) and m
    }

    shared_gw_nodes = set(unbounded.get("workerSharedGatewayNodes") or [])
    shared_gw_nodes.update(gw_matched_names & flex_worker_names)
    for n_rec in (*aks_list, *flex_list, *flex_gw_list):
        if not isinstance(n_rec, dict) or not n_rec.get("name"):
            continue
        n_name = n_rec["name"]
        n_labels = n_rec.get("labels", {}) if isinstance(n_rec.get("labels"), dict) else {}
        n_taints = n_rec.get("taints", []) if isinstance(n_rec.get("taints"), list) else []
        is_gw = (
            n_name in gw_matched_names
            or any(_node_matches_selector(n_labels, sel) for sel in gw_selectors)
            or any(isinstance(t, dict) and t.get("key") == UNBOUNDED_GATEWAY_TAINT_KEY for t in n_taints)
        )
        shares_worker = (
            n_name in flex_worker_names
            or flex_label_key in n_labels
            or any(_node_matches_selector(n_labels, r_sel) for r_sel in rc_selectors)
            or any(isinstance(t, dict) and t.get("key") == "cetirun.microsoft.com/flex" for t in n_taints)
        )
        if is_gw and shares_worker:
            shared_gw_nodes.add(n_name)
    if shared_gw_nodes:
        issues.append(
            "flex-gateway-node-shares-worker-pool-label-or-taint:" + ",".join(sorted(shared_gw_nodes))
        )

    sites_by_name = {
        s.get("name"): s
        for s in (unbounded.get("sites") or [])
        if isinstance(s, dict) and isinstance(s.get("name"), str) and s.get("name")
    }
    all_nodes_combined = [
        nd for nd in (*aks_list, *flex_list, *flex_gw_list)
        if isinstance(nd, dict) and nd.get("name")
    ]
    external_gws = {}
    internal_gws = {}
    effective_gp_ready = {}
    effective_gp_ready_pub = {}
    gp_serving_ready_names = {}
    claimed_gw_enrollment = {}  # node_name -> gp_name
    for gp in gw_pools:
        if not isinstance(gp, dict) or not gp.get("name"):
            continue
        gp_name = gp["name"]
        gp_type = gp.get("type", "")
        gp_sel = gp.get("nodeSelector") if isinstance(gp.get("nodeSelector"), dict) else {}
        has_pub = isinstance(gp.get("publishedNodes"), list)
        pub_set = {str(x) for x in (gp.get("publishedNodes") or []) if isinstance(x, str) and x}
        has_gpn = isinstance(gp.get("gatewayPoolNodes"), list)
        gpn_set = {str(x) for x in (gp.get("gatewayPoolNodes") or []) if isinstance(x, str) and x}
        pub_ext_ips_map = (
            gp.get("publishedExternalIPs")
            if isinstance(gp.get("publishedExternalIPs"), dict)
            else {}
        )
        untainted_m = set(gp.get("untaintedGatewayNodes") or [])
        sys_pool_m = set(gp.get("systemPoolNodes") or [])
        overlap_m = set(gp.get("workerOverlapNodes") or [])
        eff_ready = int(gp.get("readyNodeCount", 1 if gp_type == "Internal" else 2) or 0)
        eff_pub = int(gp.get("readyPublicIPNodeCount", 2 if gp_type == "External" else 0) or 0)
        if has_pub:
            eff_ready = min(eff_ready, len(pub_set))
            eff_pub = min(eff_pub, len(pub_set))
        if has_gpn:
            eff_ready = min(eff_ready, len(gpn_set))
            eff_pub = min(eff_pub, len(gpn_set))

        if all_nodes_combined and gp_sel:
            sel_matched = [nd for nd in all_nodes_combined if _node_matches_selector(nd.get("labels", {}), gp_sel)]
            for nd in sel_matched:
                n_nm = nd["name"]
                n_lb = nd.get("labels", {}) if isinstance(nd.get("labels"), dict) else {}
                n_tt = nd.get("taints", []) if isinstance(nd.get("taints"), list) else []
                if not _node_has_gateway_noschedule_taint(n_tt):
                    untainted_m.add(n_nm)
                if str(n_lb.get("kubernetes.azure.com/mode", "")).lower() == "system":
                    sys_pool_m.add(n_nm)
                if _node_has_flex_worker_markers(
                    n_lb, n_tt, flex_label_key=flex_label_key, runtime_classes=rc_list
                ):
                    overlap_m.add(n_nm)
                    shared_gw_nodes.add(n_nm)
            cand_ready = [
                nd for nd in sel_matched
                if nd.get("ready") is True
                and nd["name"] not in untainted_m
                and nd["name"] not in overlap_m
                and (not has_pub or nd["name"] in pub_set)
                and (not has_gpn or nd["name"] in gpn_set)
            ]
            enrolled_ready = []
            for nd in cand_ready:
                prev_owner = claimed_gw_enrollment.get(nd["name"])
                if prev_owner is not None and prev_owner != gp_name:
                    issues.append(f"gatewaypool/{gp_name}:gateway-node-shared-across-pools:{nd['name']}")
                else:
                    claimed_gw_enrollment[nd["name"]] = gp_name
                    enrolled_ready.append(nd)
            if "readyNodeCount" in gp or has_pub or has_gpn:
                eff_ready = min(eff_ready, len(enrolled_ready))
            else:
                eff_ready = len(enrolled_ready)
            if gp_type == "External":
                nfs_disallowed_nets = _collect_disallowed_lan_nets(
                    sites=list(sites_by_name.values()), networks=networks
                )
                enrolled_pub = [
                    nd for nd in enrolled_ready
                    if bool(_resolve_member_selected_external_endpoints(nd, gp, disallowed_nets=nfs_disallowed_nets)[0])
                    and str(nd.get("providerID", "")).lower().startswith("azure://")
                    and nd["name"] not in sys_pool_m
                ]
                if "readyPublicIPNodeCount" in gp or has_pub or has_gpn:
                    eff_pub = min(eff_pub, len(enrolled_pub))
                else:
                    eff_pub = len(enrolled_pub)

        if overlap_m:
            shared_gw_nodes.update(overlap_m)
        if untainted_m:
            issues.append(f"gatewaypool/{gp_name}:missing-gateway-noschedule-taint:{','.join(sorted(untainted_m))}")

        effective_gp_ready[gp_name] = eff_ready
        effective_gp_ready_pub[gp_name] = eff_pub
        if all_nodes_combined and gp_sel:
            gp_serving_ready_names[gp_name] = [nd["name"] for nd in enrolled_ready]
        else:
            base_srv = _serving_gateway_names_for_pool(gp)
            gp_serving_ready_names[gp_name] = [m for m in base_srv if (not has_gpn or m in gpn_set)]
        if gp_type == "External":
            external_gws[gp_name] = gp
            if gp.get("tunnelProtocol") != "WireGuard":
                issues.append(f"external-gateway-wireguard-tunnel-protocol-required:{gp_name}")
            if sys_pool_m:
                issues.append(
                    f"gatewaypool/{gp_name}:external-gateway-must-use-dedicated-user-pool:{','.join(sorted(sys_pool_m))}"
                )
        elif gp_type == "Internal":
            internal_gws[gp_name] = gp
            if not gp_sel or any(not str(k).startswith(NODE_RESTRICTION_PREFIX) for k in gp_sel):
                issues.append(f"internal-gateway-node-restriction-selector-required:{gp_name}")
            if gp.get("tunnelProtocol") != "WireGuard":
                issues.append(f"internal-gateway-wireguard-tunnel-protocol-required:{gp_name}")
            if eff_ready < 1:
                issues.append(f"internal-gateway-no-ready-nodes:{gp_name}")

    if shared_gw_nodes and not any(i.startswith("flex-gateway-node-shares-worker-pool-label-or-taint:") for i in issues):
        issues.append(
            "flex-gateway-node-shares-worker-pool-label-or-taint:" + ",".join(sorted(shared_gw_nodes))
        )

    # Build site <-> gateway pool maps and check overlapping site assignments
    gw_to_sites = {}
    site_to_gws = {}
    for a_rec in (unbounded.get("siteGatewayPoolAssignments") or []):
        if not isinstance(a_rec, dict) or a_rec.get("enabled", True) is False:
            continue
        a_name = a_rec.get("name", "<unnamed>")
        a_proto_ok = a_rec.get("tunnelProtocol") == "WireGuard"
        if not a_proto_ok:
            issues.append(f"sitegatewaypoolassignment-wireguard-required:{a_name}")
        for g_name in (a_rec.get("gatewayPools") or []):
            for s_name in (a_rec.get("sites") or []):
                site_to_gws.setdefault(s_name, []).append(g_name)
                if a_proto_ok:
                    gw_to_sites.setdefault(g_name, set()).add(s_name)

    # Identify controller-side External GatewayPools serving the AKS system Site(s)
    aks_sys_nodes = [
        nd for nd in aks_list
        if isinstance(nd, dict) and str((nd.get("labels") or {}).get("kubernetes.azure.com/mode", "")).lower() == "system"
    ]
    controller_sites = {
        s_resolved
        for nd in (aks_sys_nodes or aks_list)
        if (s_resolved := _resolve_node_unbounded_site(nd, sites_by_name))
    }
    if not controller_sites and "cluster" in sites_by_name:
        controller_sites = {"cluster"}
    controller_ext_gws = {
        gp_name
        for c_site in controller_sites
        for gp_name in site_to_gws.get(c_site, [])
        if gp_name in external_gws
        and c_site in gw_to_sites.get(gp_name, set())
        and external_gws[gp_name].get("tunnelProtocol") == "WireGuard"
        and effective_gp_ready_pub.get(gp_name, 0) >= 1
    }
    if not controller_sites and external_gws:
        # Fallback when synthetic Site records omit nodeCidrs for the cluster Site
        controller_ext_gws = {
            gp_name
            for gp_name, gp_doc in external_gws.items()
            if gp_doc.get("tunnelProtocol") == "WireGuard"
            and effective_gp_ready_pub.get(gp_name, 0) >= 1
        }

    # Map each Internal GatewayPool to its WireGuard-peered External GatewayPools
    internal_to_ext_peers = {}
    for p_rec in (unbounded.get("gatewayPoolPeerings") or []):
        if not isinstance(p_rec, dict) or p_rec.get("enabled", True) is False:
            continue
        p_name = p_rec.get("name", "<unnamed>")
        p_proto = p_rec.get("tunnelProtocol")
        if p_proto != "WireGuard":
            issues.append(f"gatewaypoolpeering-wireguard-tunnel-protocol-required:{p_name}:{p_proto or 'missing'}")
            continue
        if "healthCheckEnabled" in p_rec and p_rec.get("healthCheckEnabled") is not True:
            issues.append(f"gatewaypoolpeering-healthcheck-required:{p_name}")
            continue
        p_gws = p_rec.get("gatewayPools") or []
        ext_in_p = {g for g in p_gws if g in external_gws}
        for g in p_gws:
            if g in internal_gws and ext_in_p:
                internal_to_ext_peers.setdefault(g, set()).update(ext_in_p)

    for s_name, gp_list in sorted(site_to_gws.items()):
        uniq_gps = set(gp_list)
        if any(g in internal_to_ext_peers for g in uniq_gps) and any(g in external_gws for g in uniq_gps):
            issues.append(f"overlapping-site-gateway-pool-assignment:{s_name}")

    # Validate each Internal GatewayPool's routedCidrs, localCidrs pairing, controller External peer, nonMasqueradeCidrs,
    # and serving-member route advertisements when reported on GatewayPool.status.nodes or GatewayPoolNode.status.
    site_configured_routes = {}  # site_name -> list of (r_net, combined_nm, adv_observed, active_adv_nets)
    site_non_masq_nets = {}
    for s_name, s_obj in sites_by_name.items():
        nm_list = []
        for raw_nm in (s_obj.get("nonMasqueradeCidrs") or s_obj.get("nonMasqueradeCIDRs") or []):
            nm_net = parse_ipv4_cidr(raw_nm)
            if nm_net is None:
                issues.append(f"invalid-site-non-masquerade-cidr:{s_name}:{raw_nm}")
            else:
                nm_list.append(nm_net)
        site_non_masq_nets[s_name] = nm_list

    for gp_name, gp in sorted(internal_gws.items()):
        raw_routed = gp.get("routedCidrs") or []
        if not isinstance(raw_routed, list) or len(raw_routed) == 0:
            continue
        parsed_routed = []
        for raw_c in raw_routed:
            r_net = parse_ipv4_cidr(raw_c)
            if r_net is None:
                issues.append(f"invalid-internal-gateway-routed-cidr:{gp_name}:{raw_c}")
            else:
                parsed_routed.append(r_net)
        gp_non_masq = []
        for raw_nm in (gp.get("nonMasqueradeCidrs") or gp.get("nonMasqueradeCIDRs") or []):
            nm_net = parse_ipv4_cidr(raw_nm)
            if nm_net is None:
                issues.append(f"invalid-gateway-non-masquerade-cidr:{gp_name}:{raw_nm}")
            else:
                gp_non_masq.append(nm_net)
        ext_peers = internal_to_ext_peers.get(gp_name, set())
        if not ext_peers:
            issues.append(f"internal-gateway-routed-cidr-unpeered:{gp_name}")
        elif not (ext_peers & controller_ext_gws):
            issues.append(f"internal-gateway-missing-controller-external-peer:{gp_name}")
        assigned_sites = sorted(gw_to_sites.get(gp_name, set()))
        if not assigned_sites:
            issues.append(f"internal-gateway-routed-cidr-unassigned-site:{gp_name}")
            continue
        gp_ready_ok = effective_gp_ready.get(gp_name, 0) >= 1 and gp.get("masqueradeEnabled") is not False
        peered_to_ctrl = bool(ext_peers & controller_ext_gws)

        serving_ready = gp_serving_ready_names.get(gp_name, [])
        ref_now = (
            _parse_rfc3339_utc(unbounded.get("gatewayPoolNodesObservedAt"))
            or _parse_rfc3339_utc(unbounded.get("observedAt"))
            or datetime.now(timezone.utc)
        )
        adv_observed, active_adv_nets, int_pool_issues = _evaluate_pool_member_advertisements(
            gp_name,
            gp,
            serving_ready,
            ref_now,
            controller_sites=controller_sites,
            controller_ext_gws=controller_ext_gws,
            stale_reason_prefix="internal-gateway-route-advertisement-stale",
        )
        issues.extend(int_pool_issues)

        # Also evaluate peered controller-facing External GatewayPool advertisements for routes learned from gp_name
        ctrl_ext_observed = False
        ctrl_ext_active_nets = []
        for ext_gp_nm in sorted(ext_peers & controller_ext_gws):
            ext_ready_pub = effective_gp_ready_pub.get(ext_gp_nm, 0)
            if ext_ready_pub < 2:
                issues.append(f"controller-external-gateway-ha-required:{ext_gp_nm}:{ext_ready_pub}<2")
            ext_gp_obj = external_gws.get(ext_gp_nm)
            if not isinstance(ext_gp_obj, dict):
                continue
            ext_srv_ready = gp_serving_ready_names.get(ext_gp_nm, [])
            ext_obs, ext_nets, ext_issues = _evaluate_pool_member_advertisements(
                ext_gp_nm,
                ext_gp_obj,
                ext_srv_ready,
                ref_now,
                controller_sites=controller_sites,
                controller_ext_gws=controller_ext_gws,
                required_hop_pool=gp_name,
                stale_reason_prefix="controller-external-gateway-route-advertisement-stale",
            )
            issues.extend(ext_issues)
            if ext_obs:
                ctrl_ext_observed = True
                for en in ext_nets:
                    if en not in ctrl_ext_active_nets:
                        ctrl_ext_active_nets.append(en)

        for s_name in assigned_sites:
            s_obj = sites_by_name.get(s_name)
            s_masq_ok = isinstance(s_obj, dict) and s_obj.get("masqueradeEnabled") is not False
            if not s_masq_ok or gp.get("masqueradeEnabled") is False:
                issues.append(f"nfs-masquerade-disabled-on-site-or-gateway:{s_name}:{gp_name}")
            local_nets = [
                ln
                for raw_ln in ((s_obj.get("localCidrs") or []) if isinstance(s_obj, dict) else [])
                for ln in (parse_ipv4_cidr(raw_ln),)
                if ln is not None
            ]
            combined_nm = [*site_non_masq_nets.get(s_name, []), *gp_non_masq]
            for r_net in parsed_routed:
                covered = any(r_net.subnet_of(l_net) for l_net in local_nets)
                if not covered:
                    issues.append(f"external-nfs-routed-cidr-missing-site-local-cidr:{s_name}:{r_net}")
                if adv_observed and not any(r_net.subnet_of(a_net) or a_net.subnet_of(r_net) for a_net in active_adv_nets):
                    issues.append(f"internal-gateway-routed-cidr-not-advertised:{gp_name}:{r_net}")
                if ctrl_ext_observed and not any(
                    r_net.subnet_of(a_net) or a_net.subnet_of(r_net) for a_net in ctrl_ext_active_nets
                ):
                    issues.append(f"controller-external-gateway-routed-cidr-not-advertised:{gp_name}:{r_net}")
                if covered and peered_to_ctrl and gp_ready_ok and s_masq_ok:
                    site_configured_routes.setdefault(s_name, []).append((
                        r_net,
                        combined_nm,
                        adv_observed,
                        list(active_adv_nets),
                        ctrl_ext_observed,
                        list(ctrl_ext_active_nets),
                    ))

    # Require a verified 'delete' controller default onDelete policy
    ctrl_default = str(csi.get("nfsControllerDefaultOnDelete", "")).strip().lower()
    ctrl_reason = str(csi.get("nfsControllerDefaultOnDeleteReason") or ctrl_default or "unverified")
    if ctrl_default in ("retain", "archive"):
        issues.append(f"csi-nfs-controller-default-ondelete-must-be-delete:{ctrl_default}")
    elif ctrl_default != "delete":
        issues.append(f"csi-nfs-controller-effective-ondelete-unverified:{ctrl_reason}")

    service_nets = [
        sn
        for raw_sn in ((networks.get("serviceCIDRs") or []) if isinstance(networks, dict) else [])
        for sn in (parse_ipv4_cidr(raw_sn),)
        if sn is not None
    ]

    # Map Flex worker pools -> worker Site(s) using recorded eligibilityLabelKey when present
    pool_to_workers = {}
    for nd in flex_list:
        if not isinstance(nd, dict) or not nd.get("name"):
            continue
        nl = nd.get("labels", {}) if isinstance(nd.get("labels"), dict) else {}
        eff_label_key = (
            nd["eligibilityLabelKey"]
            if isinstance(nd.get("eligibilityLabelKey"), str) and nd["eligibilityLabelKey"]
            else flex_label_key
        )
        p_val = nl.get(eff_label_key, "") if isinstance(nl.get(eff_label_key), str) else ""
        if not p_val:
            for rc in rc_list:
                if isinstance(rc, dict) and _node_matches_selector(nl, rc.get("nodeSelector", {})):
                    p_val = str(rc.get("name") or "")
                    break
        if p_val:
            pool_to_workers.setdefault(p_val, []).append(nd)

    pool_to_site = {}
    for p_name, p_nodes in sorted(pool_to_workers.items()):
        p_sites = {
            s_res for nd in p_nodes if (s_res := _resolve_node_unbounded_site(nd, sites_by_name))
        }
        if len(p_sites) == 1:
            pool_to_site[p_name] = next(iter(p_sites))
        elif len(p_sites) > 1:
            issues.append(f"flex-pool-workers-span-multiple-sites:{p_name}:{','.join(sorted(p_sites))}")
        elif p_name in sites_by_name:
            pool_to_site[p_name] = p_name

    # Reject enabled SitePeerings connecting participating AKS controller Site(s) and qualified Flex Site(s)
    site_peerings_list = unbounded.get("sitePeerings")
    if isinstance(site_peerings_list, list) and len(site_peerings_list) > 0:
        if isinstance(target_pool_storage_classes, dict) and target_pool_storage_classes:
            participating_flex_sites = {
                pool_to_site[p_k]
                for p_k in target_pool_storage_classes
                if p_k in pool_to_site and pool_to_site[p_k]
            }
        else:
            participating_flex_sites = set(pool_to_site.values())
        if not participating_flex_sites:
            participating_flex_sites = {s_k for s_k in sites_by_name if s_k not in controller_sites}
        for sp in site_peerings_list:
            if not isinstance(sp, dict) or sp.get("enabled", True) is False:
                continue
            sp_name = sp.get("name", "<unnamed>")
            sp_sites = {s for s in (sp.get("sites") or []) if isinstance(s, str) and s}
            if bool(sp_sites & controller_sites) and bool(sp_sites & participating_flex_sites):
                issues.append(
                    f"sitepeering/{sp_name}:enabled-site-peering-bypasses-gatewaypool:{','.join(sorted(sp_sites))}"
                )

    # Build observed StorageClass inventory (all provisioners when available, else nfsStorageClasses)
    raw_all_scs = csi.get("storageClasses")
    raw_nfs_scs = csi.get("nfsStorageClasses") if isinstance(csi.get("nfsStorageClasses"), list) else []
    observed_scs_by_name = {}
    if isinstance(raw_all_scs, list):
        for sc in raw_all_scs:
            if isinstance(sc, dict) and sc.get("name"):
                observed_scs_by_name[sc["name"]] = sc
    for sc in raw_nfs_scs:
        if isinstance(sc, dict) and sc.get("name") and sc["name"] not in observed_scs_by_name:
            sc_copy = copy.deepcopy(sc)
            sc_copy.setdefault("provisioner", "nfs.csi.k8s.io")
            observed_scs_by_name[sc["name"]] = sc_copy

    # Determine expected HOME StorageClasses per Flex pool independently of observed StorageClasses
    # (never adopt an unrelated class on the same routed server when a pool's HOME class is absent).
    pool_to_expected_scs = {}
    if isinstance(target_pool_storage_classes, dict) and target_pool_storage_classes:
        for p_name, sc_names in target_pool_storage_classes.items():
            if isinstance(sc_names, list):
                pool_to_expected_scs[p_name] = [str(x) for x in sc_names if isinstance(x, str) and x]
    elif isinstance(csi.get("expectedHomeStorageClassesByPool"), dict) and csi["expectedHomeStorageClassesByPool"]:
        for p_name, sc_names in csi["expectedHomeStorageClassesByPool"].items():
            if isinstance(sc_names, list):
                pool_to_expected_scs[p_name] = [str(x) for x in sc_names if isinstance(x, str) and x]
        for p_name in sorted(pool_to_workers):
            if p_name not in pool_to_expected_scs:
                pool_to_expected_scs[p_name] = [f"flex-nfs-{p_name.removeprefix('flex-')}"]
    elif isinstance(csi.get("expectedHomeStorageClasses"), list) and csi["expectedHomeStorageClasses"]:
        exp_list = [str(x) for x in csi["expectedHomeStorageClasses"] if isinstance(x, str) and x]
        if len(pool_to_workers) == 1:
            pool_to_expected_scs[next(iter(pool_to_workers))] = exp_list
        else:
            for sc_n in exp_list:
                matched_p = next(
                    (
                        p_n for p_n in sorted(pool_to_workers)
                        if sc_n in (f"flex-nfs-{p_n}", f"flex-nfs-{p_n.removeprefix('flex-')}")
                    ),
                    "__explicit__",
                )
                pool_to_expected_scs.setdefault(matched_p, []).append(sc_n)
    else:
        for p_name in sorted(pool_to_workers):
            pool_to_expected_scs[p_name] = [f"flex-nfs-{p_name.removeprefix('flex-')}"]

    seen_exports = {}  # (srv_ip_str, norm_share) -> sc_name
    validated_sc_count = 0
    external_exports_checked = 0
    external_exports_int_adv_verified = 0
    external_exports_ctrl_adv_verified = 0
    external_exports_full_adv_verified = 0
    for p_name, sc_names in sorted(pool_to_expected_scs.items()):
        if not sc_names:
            issues.append(f"missing-home-storageclass-for-pool:{p_name}")
            continue
        p_site = pool_to_site.get(p_name, "")
        p_routes = site_configured_routes.get(p_site, []) if p_site else [
            r_tup for r_list in site_configured_routes.values() for r_tup in r_list
        ]
        p_non_masq = site_non_masq_nets.get(p_site, []) if p_site else []
        for sc_name in sc_names:
            sc = observed_scs_by_name.get(sc_name)
            if not isinstance(sc, dict):
                issues.append(f"missing-home-storageclass:{sc_name}")
                continue
            validated_sc_count += 1
            prov = str(sc.get("provisioner") or "")
            if prov != "nfs.csi.k8s.io":
                issues.append(f"home-storageclass-invalid-provisioner:{sc_name}:{prov or 'missing'}")
                continue
            if sc.get("reclaimPolicy") != "Delete":
                issues.append(f"storageclass-reclaim-policy-must-be-Delete:{sc_name}")
            params = sc.get("parameters") if isinstance(sc.get("parameters"), dict) else {}
            raw_od, dup_od = _nfs_param_ci(params, "ondelete")
            if dup_od:
                issues.append(f"{sc_name}:{dup_od}")
            elif raw_od.lower() not in ("", "delete"):
                issues.append(f"storageclass-nfs-ondelete-must-be-delete:{sc_name}:{raw_od.lower()}")
            sub_dir, dup_sd = _nfs_param_ci(params, "subdir", strip=False)
            if dup_sd:
                issues.append(f"{sc_name}:{dup_sd}")
            elif sub_dir != "":
                if (
                    not sub_dir.strip()
                    or sub_dir != sub_dir.strip()
                    or "#" in sub_dir
                    or ".." in sub_dir.split("/")
                    or "${" in re.sub(r"\$\{[^}]+\}", "", sub_dir)
                ):
                    issues.append(f"storageclass-invalid-nfs-subdir-template:{sc_name}")
                else:
                    tokens = re.findall(r"\$\{[^}]+\}", sub_dir)
                    if any(tok not in SUPPORTED_NFS_SUBDIR_TOKENS for tok in tokens) or not _nfs_subdir_is_pv_unique(tokens):
                        issues.append(f"storageclass-invalid-or-nonunique-nfs-subdir:{sc_name}")
            mount_err = _validate_nfs_mount_options(sc.get("mountOptions"))
            if mount_err:
                issues.append(f"storageclass-{mount_err}:{sc_name}")
            del_opt_err = _validate_nfs_delete_options_override(params)
            if del_opt_err:
                issues.append(f"storageclass-{del_opt_err}:{sc_name}")

            raw_srv, dup_srv = _nfs_param_ci(params, "server")
            if dup_srv:
                issues.append(f"{sc_name}:{dup_srv}")
                srv_ip = None
            elif not raw_srv:
                issues.append(f"storageclass-nfs-server-required:{sc_name}")
                srv_ip = None
            else:
                srv_ip = parse_ipv4_address(raw_srv)
                if srv_ip is None:
                    issues.append(
                        f"storageclass-nfs-server-ipv4-required-for-routed-cidr-verification:{sc_name}:{raw_srv}"
                    )

            raw_share, dup_sh = _nfs_param_ci(params, "share", strip=False)
            if dup_sh:
                issues.append(f"{sc_name}:{dup_sh}")
                norm_share = ""
            elif (
                not isinstance(raw_share, str)
                or not raw_share
                or raw_share != raw_share.strip()
                or not raw_share.startswith("/")
                or "#" in raw_share
                or ".." in raw_share.split("/")
            ):
                issues.append(f"storageclass-nfs-share-required-or-invalid:{sc_name}")
                norm_share = ""
            else:
                norm_share = posixpath.normpath(raw_share)

            if srv_ip is not None and norm_share:
                export_key = (str(srv_ip), norm_share)
                prev_sc = seen_exports.get(export_key)
                if prev_sc is not None and prev_sc != sc_name:
                    issues.append(
                        f"duplicate-nfs-export-server-share:{prev_sc},{sc_name}:{srv_ip}:{norm_share}"
                    )
                else:
                    seen_exports[export_key] = sc_name

            if srv_ip is not None:
                in_service_cidr = any(srv_ip in s_net for s_net in service_nets)
                if not in_service_cidr:
                    external_exports_checked += 1
                    matching_routes = [rt for rt in p_routes if srv_ip in rt[0]]
                    if not matching_routes:
                        if any(srv_ip in nm_net for nm_net in p_non_masq):
                            issues.append(
                                f"storageclass-nfs-server-exempted-by-nonMasqueradeCIDRs:{sc_name}:{srv_ip}"
                            )
                        issues.append(
                            f"storageclass-external-nfs-server-missing-routed-and-local-cidrs:{sc_name}:{srv_ip}"
                        )
                    else:
                        non_exempt_routes = [
                            rt[0]
                            for rt in matching_routes
                            if not any(srv_ip in nm_net for nm_net in rt[1])
                        ]
                        if not non_exempt_routes or len(non_exempt_routes) != len(matching_routes):
                            issues.append(
                                f"storageclass-nfs-server-exempted-by-nonMasqueradeCIDRs:{sc_name}:{srv_ip}"
                            )
                        any_int_obs = any(rt[2] for rt in matching_routes)
                        srv_int_ok = any(srv_ip in a_net for rt in matching_routes if rt[2] for a_net in rt[3])
                        if any_int_obs and not srv_int_ok:
                            issues.append(
                                f"storageclass-external-nfs-server-not-advertised-by-serving-gateway:{sc_name}:{srv_ip}"
                            )
                        any_ctrl_obs = any(rt[4] for rt in matching_routes)
                        srv_ctrl_ok = any(srv_ip in a_net for rt in matching_routes if rt[4] for a_net in rt[5])
                        if any_ctrl_obs and not srv_ctrl_ok:
                            issues.append(
                                f"storageclass-external-nfs-server-not-advertised-by-controller-external-gateway:{sc_name}:{srv_ip}"
                            )
                        if srv_int_ok:
                            external_exports_int_adv_verified += 1
                        if srv_ctrl_ok:
                            external_exports_ctrl_adv_verified += 1
                        if srv_int_ok and srv_ctrl_ok:
                            external_exports_full_adv_verified += 1

    all_configured_routed = sorted({str(rt[0]) for r_list in site_configured_routes.values() for rt in r_list})
    all_int_advertised = sorted({
        str(a_net)
        for r_list in site_configured_routes.values()
        for rt in r_list
        if rt[2]
        for a_net in rt[3]
    })
    all_ctrl_advertised = sorted({
        str(a_net)
        for r_list in site_configured_routes.values()
        for rt in r_list
        if rt[4]
        for a_net in rt[5]
    })
    int_adv_verified = (
        external_exports_checked > 0 and external_exports_int_adv_verified == external_exports_checked
    )
    ctrl_adv_verified = (
        external_exports_checked > 0 and external_exports_ctrl_adv_verified == external_exports_checked
    )
    route_adv_verified = (
        external_exports_checked > 0 and external_exports_full_adv_verified == external_exports_checked
    )
    if issues:
        return _check_entry("unbounded-nfs-storage", "failed", ";".join(issues))
    if route_adv_verified:
        passed_reason = "unbounded-nfs-routing-advertised-and-storageclasses-configured"
    elif int_adv_verified:
        passed_reason = "unbounded-nfs-internal-gateway-advertisement-verified-controller-route-unobserved"
    else:
        passed_reason = "unbounded-nfs-routing-and-storageclasses-configured"
    return _check_entry(
        "unbounded-nfs-storage",
        "passed",
        passed_reason,
        {
            "configuredRoutedCIDRs": all_configured_routed,
            "advertisedRoutedCIDRs": sorted(set(all_int_advertised) & set(all_ctrl_advertised)) if route_adv_verified else [],
            "internalGatewayAdvertisedRoutedCIDRs": all_int_advertised,
            "controllerGatewayAdvertisedRoutedCIDRs": all_ctrl_advertised,
            "internalGatewayAdvertisementVerified": int_adv_verified,
            "controllerExternalGatewayAdvertisementVerified": ctrl_adv_verified,
            "routeAdvertisementVerified": route_adv_verified,
            "nfsStorageClassCount": validated_sc_count,
        },
    )


def check_unbounded_underlay(
    unbounded,
    kubernetes_version="",
    versions=None,
    *,
    nodes=None,
    aks=None,
    runtime_classes=None,
    flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL,
    global_pod_cidr_nets=None,
    firewall=None,
    networks=None,
):
    """Validate Unbounded-Net underlay, >= 2 HA User-pool External GatewayPool nodes, Sites, assignments, and PodCIDRs."""
    if not isinstance(unbounded, dict):
        return _check_entry("unbounded-underlay", "failed", "unbounded-net-required-in-v1")
    if unbounded.get("installed") is not True:
        return _check_entry(
            "unbounded-underlay",
            "failed",
            "pure-cilium-without-unbounded-net-unsupported-in-v1",
            {"supportedInV1": False},
        )

    issues = []
    blocked_issues = []
    if unbounded.get("controllerReady") is not True:
        issues.append("unbounded-net-controller-not-ready")
    if unbounded.get("nodeDaemonSetReady") is not True:
        issues.append("unbounded-net-node-daemonset-not-ready")
    same_site_routes = unbounded.get("manageSameSitePodRoutes")
    if same_site_routes is not True:
        issues.append(
            f"unbounded-manage-same-site-pod-routes-must-be-true:{same_site_routes if same_site_routes is not None else 'missing'}"
        )

    sites = unbounded.get("sites")
    gw_pools = unbounded.get("gatewayPools")
    assignments = unbounded.get("siteGatewayPoolAssignments")
    peerings = unbounded.get("gatewayPoolPeerings")
    missing_pod_cidrs = list(unbounded.get("missingPodCIDRNodes") or [])

    sites_by_name = {}
    if not isinstance(sites, list) or len(sites) < 2:
        issues.append("unbounded-sites-missing-or-incomplete")
    else:
        for site in sites:
            if not isinstance(site, dict):
                issues.append("invalid-unbounded-site-record")
                continue
            s_name = site.get("name", "<unnamed>")
            sites_by_name[s_name] = site
            if site.get("manageCniPlugin") is not False:
                issues.append(f"site/{s_name}:manageCniPlugin-must-be-false")
            if site.get("tunnelProtocol") != "WireGuard":
                issues.append(f"site/{s_name}:wireguard-tunnel-protocol-required")
            if site.get("assignmentEnabled") is not True:
                issues.append(f"site/{s_name}:assignmentEnabled-must-be-true")
            if "healthCheckEnabled" in site and site.get("healthCheckEnabled") is not None and type(site.get("healthCheckEnabled")) is not bool:
                issues.append(f"site/{s_name}:invalid-healthCheckSettings")
            if "healthCheckPort" in site and site.get("healthCheckPort") is not None:
                s_hp_v = site.get("healthCheckPort")
                if type(s_hp_v) is not int or not (1 <= s_hp_v <= 65535):
                    issues.append(f"site/{s_name}:invalid-healthCheckSettings-port")

    all_nodes_list = []
    if isinstance(nodes, dict):
        for grp_key in ("aks", "flex", "flexGateways"):
            grp = nodes.get(grp_key, [])
            if isinstance(grp, list):
                all_nodes_list.extend(nd for nd in grp if isinstance(nd, dict) and nd.get("name"))
        flex_gw_grp = nodes.get("flexGateways", [])
        if isinstance(flex_gw_grp, list):
            for fg in flex_gw_grp:
                if not isinstance(fg, dict) or not fg.get("name"):
                    continue
                if not _node_has_gateway_noschedule_taint(fg.get("taints", [])):
                    issues.append(f"flex-gateway/{fg['name']}:missing-gateway-noschedule-taint")
                if _node_has_flex_worker_markers(
                    fg.get("labels", {}),
                    fg.get("taints", []),
                    flex_label_key=flex_label_key,
                    runtime_classes=runtime_classes,
                ):
                    issues.append(f"flex-gateway/{fg['name']}:worker-gateway-node-overlap")

    arm_system_pools = set()
    arm_user_pools = set()
    if isinstance(aks, dict) and isinstance(aks.get("agentPools"), list):
        for p in aks["agentPools"]:
            if isinstance(p, dict) and p.get("name"):
                p_mode = str(p.get("mode") or "").lower()
                if p_mode == "system":
                    arm_system_pools.add(str(p["name"]))
                elif p_mode == "user":
                    arm_user_pools.add(str(p["name"]))

    disallowed_lan_nets = _collect_disallowed_lan_nets(
        sites=sites if isinstance(sites, list) else None,
        networks=networks,
        aks=aks,
    )
    wg_fw_entry = firewall.get("flex-to-aks-unbounded-wireguard") if isinstance(firewall, dict) else None
    required_cross_legs = (
        _build_required_cross_site_wireguard_legs(unbounded, nodes, disallowed_nets=disallowed_lan_nets)
        if isinstance(firewall, dict)
        else []
    )
    _, verified_remote_ext_nodes, _ = (
        _verify_cross_site_wireguard_legs(wg_fw_entry, required_cross_legs, disallowed_nets=disallowed_lan_nets)
        if isinstance(firewall, dict)
        else (False, set(), [])
    )
    aks_local_gws, flex_local_gws = (
        _collect_local_gateway_leg_expectations(unbounded, nodes)
        if isinstance(firewall, dict)
        else ({}, {})
    )
    if isinstance(firewall, dict):
        if not _local_wireguard_leg_valid(
            firewall.get("aks-internal-unbounded-wireguard"), aks_local_gws, applicable=True
        ):
            issues.append("aks-local-wireguard-gateway-legs-unverified")
        if not _local_wireguard_leg_valid(
            firewall.get("flex-internal-unbounded-wireguard"),
            flex_local_gws,
            applicable=_flex_local_gateway_hop_required(unbounded, nodes),
        ):
            issues.append("flex-local-wireguard-gateway-legs-unverified")
        expected_hc_sessions = _collect_expected_healthcheck_sessions(unbounded, nodes)
        if not _tunnel_healthcheck_valid(
            firewall.get("unbounded-tunnel-healthcheck"), expected_sessions=expected_hc_sessions
        ):
            issues.append("unbounded-tunnel-healthcheck-unverified")
        pop_aks_sites, pop_flex_sites = _collect_populated_mesh_sites(unbounded, nodes)
        same_site_port = unbounded.get("sameSiteWireguardPort", DEFAULT_UNBOUNDED_SAME_SITE_PORT)
        if not _intra_site_wireguard_mesh_valid(
            firewall.get("aks-intra-site-wireguard-mesh"), expected_sites=pop_aks_sites, expected_port=same_site_port
        ):
            issues.append("aks-intra-site-wireguard-mesh-unverified")
        if not _intra_site_wireguard_mesh_valid(
            firewall.get("flex-intra-site-wireguard-mesh"), expected_sites=pop_flex_sites, expected_port=same_site_port
        ):
            issues.append("flex-intra-site-wireguard-mesh-unverified")
    nodes_by_name = {nd["name"]: nd for nd in all_nodes_list if isinstance(nd, dict) and nd.get("name")}

    external_pools = {}
    internal_pools = {}
    claimed_gateway_nodes = {}  # node_name -> gateway_pool_name
    gp_matched_nodes_map = {}  # gp_name -> list[node_dict]
    gp_enrolled_ready_map = {}  # gp_name -> list[node_dict]
    gp_serving_nodes_map = {}  # gp_name -> list[node_dict]
    gp_serving_names_map = {}  # gp_name -> list[str]
    if not isinstance(gw_pools, list) or len(gw_pools) == 0:
        issues.append("unbounded-gateway-pools-missing")
    else:
        for gp in gw_pools:
            if not isinstance(gp, dict):
                continue
            gp_name = gp.get("name", "")
            gp_type = gp.get("type", "")
            gp_sel = gp.get("nodeSelector") if isinstance(gp.get("nodeSelector"), dict) else {}
            if not gp_sel:
                issues.append(f"gatewaypool/{gp_name}:missing-node-selector")

            worker_overlaps = set(gp.get("workerOverlapNodes") or [])
            untainted_gws = set(gp.get("untaintedGatewayNodes") or [])
            system_pool_gws = set(gp.get("systemPoolNodes") or [])
            has_published = isinstance(gp.get("publishedNodes"), list)
            published_set = {
                str(n) for n in (gp.get("publishedNodes") or []) if isinstance(n, str) and n
            }
            has_gpn = isinstance(gp.get("gatewayPoolNodes"), list)
            gpn_set = {
                str(n) for n in (gp.get("gatewayPoolNodes") or []) if isinstance(n, str) and n
            }
            live_ready_cnt = int(gp.get("readyNodeCount", 0) or 0)
            live_ready_pub_cnt = int(gp.get("readyPublicIPNodeCount", 0) or 0)
            if has_published:
                live_ready_cnt = min(live_ready_cnt, len(published_set))
                live_ready_pub_cnt = min(live_ready_pub_cnt, len(published_set))
            if has_gpn:
                live_ready_cnt = min(live_ready_cnt, len(gpn_set))
                live_ready_pub_cnt = min(live_ready_pub_cnt, len(gpn_set))

            if all_nodes_list and gp_sel:
                matched_nodes = [nd for nd in all_nodes_list if _node_matches_selector(nd.get("labels", {}), gp_sel)]
                gp_matched_nodes_map[gp_name] = matched_nodes
                for nd in matched_nodes:
                    n_name = nd["name"]
                    n_labels = nd.get("labels", {}) if isinstance(nd.get("labels"), dict) else {}
                    n_taints = nd.get("taints", []) if isinstance(nd.get("taints"), list) else []
                    if _node_has_flex_worker_markers(
                        n_labels, n_taints, flex_label_key=flex_label_key, runtime_classes=runtime_classes
                    ):
                        worker_overlaps.add(n_name)
                    if not _node_has_gateway_noschedule_taint(n_taints):
                        untainted_gws.add(n_name)
                    if (
                        str(n_labels.get("kubernetes.azure.com/mode", "")).lower() == "system"
                        or str(n_labels.get("kubernetes.azure.com/agentpool", "")) in arm_system_pools
                    ):
                        system_pool_gws.add(n_name)
                valid_ready_matched = [
                    nd for nd in matched_nodes
                    if nd.get("ready") is True
                    and nd["name"] not in worker_overlaps
                    and nd["name"] not in untainted_gws
                    and (not has_published or nd["name"] in published_set)
                    and (not has_gpn or nd["name"] in gpn_set)
                ]
                enrolled_ready_matched = []
                for nd in valid_ready_matched:
                    prev_gp = claimed_gateway_nodes.get(nd["name"])
                    if prev_gp is not None and prev_gp != gp_name:
                        issues.append(f"gatewaypool/{gp_name}:gateway-node-shared-across-pools:{nd['name']}")
                    else:
                        claimed_gateway_nodes[nd["name"]] = gp_name
                        enrolled_ready_matched.append(nd)
                gp_enrolled_ready_map[gp_name] = enrolled_ready_matched
                if has_published:
                    serving_names = sorted(published_set & gpn_set) if has_gpn else sorted(published_set)
                    gp_serving_names_map[gp_name] = serving_names
                    gp_serving_nodes_map[gp_name] = [
                        nodes_by_name[nm] for nm in serving_names if nm in nodes_by_name
                    ]
                else:
                    gp_serving_nodes_map[gp_name] = list(enrolled_ready_matched)
                    gp_serving_names_map[gp_name] = sorted(nd["name"] for nd in enrolled_ready_matched)
                live_ready_cnt = min(live_ready_cnt, len(enrolled_ready_matched))
                if gp_type == "External":
                    lan_only_members = []
                    unreachable_members = []
                    valid_ready_user_pub = []
                    for nd in enrolled_ready_matched:
                        selected_eps, adv_lan_only = _resolve_member_selected_external_endpoints(
                            nd, gp, disallowed_nets=disallowed_lan_nets
                        )
                        if adv_lan_only:
                            lan_only_members.append(nd["name"])
                            continue
                        if not selected_eps:
                            continue
                        if not str(nd.get("providerID", "")).lower().startswith("azure://"):
                            continue
                        if nd["name"] in system_pool_gws:
                            continue
                        if not (
                            str((nd.get("labels") or {}).get("kubernetes.azure.com/mode", "")).lower() == "user"
                            or str((nd.get("labels") or {}).get("kubernetes.azure.com/agentpool", "")) in arm_user_pools
                        ):
                            continue
                        if isinstance(firewall, dict):
                            if nd["name"] not in verified_remote_ext_nodes:
                                unreachable_members.append(nd["name"])
                                continue
                        valid_ready_user_pub.append(nd)
                    if lan_only_members:
                        issues.append(
                            f"gatewaypool/{gp_name}:external-gateway-advertises-lan-only-endpoint:{','.join(sorted(lan_only_members))}"
                        )
                    if unreachable_members:
                        issues.append(
                            f"gatewaypool/{gp_name}:external-gateway-selected-endpoint-unreachable:{','.join(sorted(unreachable_members))}"
                        )
                    live_ready_pub_cnt = min(live_ready_pub_cnt, len(valid_ready_user_pub))
            elif has_published:
                serving_names = sorted(published_set & gpn_set) if has_gpn else sorted(published_set)
                gp_serving_names_map[gp_name] = serving_names
                if gp_type == "External" and isinstance(firewall, dict) and serving_names:
                    unreachable_members = [nm for nm in serving_names if nm not in verified_remote_ext_nodes]
                    if unreachable_members:
                        issues.append(
                            f"gatewaypool/{gp_name}:external-gateway-selected-endpoint-unreachable:{','.join(sorted(unreachable_members))}"
                        )
                    live_ready_pub_cnt = min(live_ready_pub_cnt, len(serving_names) - len(unreachable_members))

            if worker_overlaps:
                issues.append(f"gatewaypool/{gp_name}:worker-gateway-node-overlap:{','.join(sorted(worker_overlaps))}")
            if untainted_gws:
                issues.append(f"gatewaypool/{gp_name}:missing-gateway-noschedule-taint:{','.join(sorted(untainted_gws))}")

            if gp_type == "External":
                external_pools[gp_name] = gp
                if gp.get("tunnelProtocol") != "WireGuard":
                    issues.append(f"gatewaypool/{gp_name}:wireguard-tunnel-protocol-required")
                if gp.get("healthCheckEnabled") is not True:
                    issues.append(f"gatewaypool/{gp_name}:healthCheckSettings-enabled-required")
                if system_pool_gws:
                    issues.append(
                        f"gatewaypool/{gp_name}:external-gateway-must-use-dedicated-user-pool:{','.join(sorted(system_pool_gws))}"
                    )
                if live_ready_pub_cnt < 2:
                    issues.append(f"gatewaypool/{gp_name}:requires-at-least-2-ready-public-ip-nodes")
            elif gp_type == "Internal":
                internal_pools[gp_name] = gp
                if gp_sel and any(not str(k).startswith(NODE_RESTRICTION_PREFIX) for k in gp_sel):
                    issues.append(f"gatewaypool/{gp_name}:node-restriction-selector-required")
                if gp.get("tunnelProtocol") != "WireGuard":
                    issues.append(f"gatewaypool/{gp_name}:wireguard-tunnel-protocol-required")
                if gp.get("healthCheckEnabled") is not True:
                    issues.append(f"gatewaypool/{gp_name}:healthCheckSettings-enabled-required")
                if live_ready_cnt < 1:
                    issues.append(f"gatewaypool/{gp_name}:no-ready-gateway-nodes")
            else:
                issues.append(f"gatewaypool/{gp_name}:unsupported-gateway-pool-type:{gp_type or 'missing'}")
        if not external_pools:
            issues.append("external-wireguard-gateway-pool-required")

    peered_internal_pools = set()
    if isinstance(peerings, list):
        for peering in peerings:
            if not isinstance(peering, dict) or peering.get("enabled", True) is False:
                continue
            p_name = peering.get("name", "<unnamed>")
            p_pools = peering.get("gatewayPools", []) if isinstance(peering.get("gatewayPools"), list) else []
            peering_valid = True
            if peering.get("tunnelProtocol") != "WireGuard":
                issues.append(f"gatewaypoolpeering/{p_name}:wireguard-tunnel-protocol-required")
                peering_valid = False
            if peering.get("healthCheckEnabled") is not True:
                issues.append(f"gatewaypoolpeering/{p_name}:healthCheckSettings-enabled-required")
                peering_valid = False
            unknown_peer_gws = [gp for gp in p_pools if gp not in external_pools and gp not in internal_pools]
            if unknown_peer_gws:
                issues.append(f"gatewaypoolpeering/{p_name}:unknown-gateway-pools:{','.join(sorted(unknown_peer_gws))}")
                peering_valid = False
            has_ext = any(gp in external_pools for gp in p_pools)
            if peering_valid and has_ext:
                for gp in p_pools:
                    if gp in internal_pools:
                        peered_internal_pools.add(gp)

    site_to_gws = {}
    if not isinstance(assignments, list) or len(assignments) == 0:
        issues.append("site-gateway-pool-assignments-missing")
    else:
        for assign in assignments:
            if not isinstance(assign, dict) or assign.get("enabled", True) is False:
                continue
            a_name = assign.get("name", "<unnamed>")
            if assign.get("tunnelProtocol") != "WireGuard":
                issues.append(f"sitegatewaypoolassignment/{a_name}:wireguard-tunnel-protocol-required")
            if assign.get("healthCheckEnabled") is False:
                issues.append(f"sitegatewaypoolassignment/{a_name}:healthCheckSettings-enabled-required")
            a_sites = assign.get("sites") if isinstance(assign.get("sites"), list) else []
            a_gps = assign.get("gatewayPools") if isinstance(assign.get("gatewayPools"), list) else []
            if not a_sites or not a_gps:
                issues.append(f"sitegatewaypoolassignment/{a_name}:empty-sites-or-gateway-pools")
                continue
            for s_name in a_sites:
                if sites_by_name and s_name not in sites_by_name:
                    issues.append(f"sitegatewaypoolassignment/{a_name}:unknown-site:{s_name}")
                for gp_name in a_gps:
                    if gp_name not in external_pools and gp_name not in internal_pools:
                        issues.append(f"sitegatewaypoolassignment/{a_name}:unknown-gateway-pool:{gp_name}")
                    site_to_gws.setdefault(s_name, []).append(gp_name)

    # Reject enabled SitePeerings that bypass GatewayPool paths between qualified AKS and Flex Sites
    site_peerings = unbounded.get("sitePeerings")
    if isinstance(site_peerings, list) and len(site_peerings) > 0:
        def _match_node_sites(node_items):
            matched_s = set()
            for nd in node_items:
                if not isinstance(nd, dict):
                    continue
                lbl_s = (nd.get("labels") or {}).get("unbounded-cloud.io/site", "")
                if isinstance(lbl_s, str) and lbl_s in sites_by_name:
                    matched_s.add(lbl_s)
                    continue
                for raw_ip in (nd.get("internalIPs") or []):
                    ip_obj = parse_ipv4_address(raw_ip)
                    if ip_obj is None:
                        continue
                    for s_nm, s_dc in sites_by_name.items():
                        if any(
                            ip_obj in c_net
                            for raw_c in (s_dc.get("nodeCidrs") or [])
                            if (c_net := parse_ipv4_cidr(raw_c)) is not None
                        ):
                            matched_s.add(s_nm)
            return matched_s

        if isinstance(nodes, dict):
            qual_aks_sites = _match_node_sites(nodes.get("aks") or [])
            qual_flex_sites = _match_node_sites([*(nodes.get("flex") or []), *(nodes.get("flexGateways") or [])])
        else:
            qual_aks_sites = {s for s, gps in site_to_gws.items() if any(g in external_pools for g in gps)}
            qual_flex_sites = {s for s, gps in site_to_gws.items() if any(g in internal_pools for g in gps)}
        if not qual_aks_sites and "cluster" in sites_by_name:
            qual_aks_sites = {"cluster"}

        for sp in site_peerings:
            if not isinstance(sp, dict) or sp.get("enabled", True) is False:
                continue
            sp_name = sp.get("name", "<unnamed>")
            sp_sites = {s for s in (sp.get("sites") or []) if isinstance(s, str) and s}
            if (bool(sp_sites & qual_aks_sites) and bool(sp_sites & qual_flex_sites)) or len(sp_sites & qual_flex_sites) >= 2:
                issues.append(
                    f"sitepeering/{sp_name}:enabled-site-peering-bypasses-gatewaypool:{','.join(sorted(sp_sites))}"
                )

    for s_name in sorted(sites_by_name):
        if s_name not in site_to_gws:
            issues.append(f"site/{s_name}:missing-enabled-gateway-pool-assignment")

    for s_name, gp_list in sorted(site_to_gws.items()):
        unique_gps = set(gp_list)
        has_peered_internal = any(gp in peered_internal_pools for gp in unique_gps)
        has_direct_external = any(gp in external_pools for gp in unique_gps)
        if has_peered_internal and has_direct_external:
            issues.append(f"overlapping-site-gateway-pool-assignment:{s_name}")
        elif len(gp_list) != len(unique_gps):
            issues.append(f"duplicate-site-gateway-pool-assignment:{s_name}")
        if not has_direct_external and not has_peered_internal:
            issues.append(f"site/{s_name}:missing-enabled-external-gateway-path")
        site_doc = sites_by_name.get(s_name)
        if isinstance(site_doc, dict):
            site_local_nets = [
                net for c in (site_doc.get("localCidrs") or []) if (net := parse_ipv4_cidr(c)) is not None
            ]
            for gp_name in sorted(unique_gps):
                gp_obj = internal_pools.get(gp_name) or external_pools.get(gp_name)
                gp_assigned_sites = {
                    cand_site
                    for cand_site, cand_gps in site_to_gws.items()
                    if gp_name in cand_gps
                }
                if gp_name in internal_pools or len(gp_assigned_sites) == 1:
                    pub_sites_map = (
                        gp_obj.get("publishedNodeSites")
                        if isinstance(gp_obj, dict) and isinstance(gp_obj.get("publishedNodeSites"), dict)
                        else {}
                    )
                    for m_name in gp_serving_names_map.get(gp_name, []):
                        adv_site = str(pub_sites_map.get(m_name) or "").strip()
                        if adv_site and adv_site != s_name:
                            issues.append(
                                f"gatewaypool/{gp_name}:gateway-member-advertised-site-mismatch:{m_name}:{adv_site}!={s_name}"
                            )
                    if all_nodes_list and gp_name in gp_serving_nodes_map:
                        for gw_nd in gp_serving_nodes_map[gp_name]:
                            gw_lbl_site = (gw_nd.get("labels") or {}).get("unbounded-cloud.io/site", "")
                            gw_ip_sites = sorted({
                                cand_s
                                for cand_s, cand_doc in sites_by_name.items()
                                if isinstance(cand_doc, dict)
                                and any(
                                    addr in c_net
                                    for raw_ip in (gw_nd.get("internalIPs") or [])
                                    if (addr := parse_ipv4_address(raw_ip)) is not None
                                    for raw_c in (cand_doc.get("nodeCidrs") or [])
                                    if (c_net := parse_ipv4_cidr(raw_c)) is not None
                                )
                            })
                            if gw_lbl_site:
                                obs_gw_site = gw_lbl_site if (not gw_ip_sites or gw_lbl_site in gw_ip_sites) else ""
                            elif len(gw_ip_sites) == 1:
                                obs_gw_site = gw_ip_sites[0]
                            else:
                                obs_gw_site = ""
                            if obs_gw_site != s_name:
                                issues.append(
                                    f"gatewaypool/{gp_name}:gateway-node-site-mismatch:{gw_nd['name']}:{obs_gw_site or 'unmapped'}!={s_name}"
                                )
                if gp_name in internal_pools:
                    for rc_raw in (internal_pools[gp_name].get("routedCidrs") or []):
                        rc_net = parse_ipv4_cidr(rc_raw)
                        if rc_net is None:
                            issues.append(f"gatewaypool/{gp_name}:invalid-routed-cidr:{rc_raw}")
                        elif not any(rc_net.subnet_of(l_net) for l_net in site_local_nets):
                            issues.append(f"site/{s_name}:localCidrs-missing-routed-cidr:{gp_name}:{rc_raw}")

    if isinstance(nodes, dict) and sites_by_name:
        pod_audit = validate_node_site_pod_cidrs(
            nodes, sites, global_pod_cidr_nets=global_pod_cidr_nets
        )
        missing_pod_cidrs = sorted(set(missing_pod_cidrs) | set(pod_audit["missingPodCIDRNodes"]))
        for unmapped in pod_audit["unmappedSiteNodes"]:
            issues.append(f"node-unassigned-to-unbounded-site:{unmapped}")
        for site_ov in pod_audit["overlappingSiteCIDRs"]:
            issues.append(f"overlapping-unbounded-site-cidrs:{site_ov}")
        for out_site in pod_audit["outOfSiteNodePodCIDRs"]:
            issues.append(
                f"node-pod-cidr-outside-site:{out_site['node']}:{out_site['podCIDR']}!in:{out_site['site']}"
            )
        for out_global in pod_audit["outOfGlobalNodePodCIDRs"]:
            issues.append(f"node-pod-cidr-outside-cluster-podCIDRs:{out_global['node']}:{out_global['podCIDR']}")
        for ov in pod_audit["overlappingNodePodCIDRs"]:
            issues.append(
                f"overlapping-node-pod-cidrs:{ov['leftNode']}({ov['leftPodCIDR']})<->{ov['rightNode']}({ov['rightPodCIDR']})"
            )

    if len(missing_pod_cidrs) > 0:
        issues.append("nodes-missing-unbounded-pod-cidr:" + ",".join(sorted(str(n) for n in set(missing_pod_cidrs))))

    # Verify observed supported Unbounded GA release and running-Pod bootstrap K8s patch ceiling
    k8s_exact = parse_exact_semver(kubernetes_version)
    k8s_sem = (k8s_exact[0], k8s_exact[1], k8s_exact[2]) if k8s_exact is not None else parse_semver(kubernetes_version)
    pinned_unbounded_exact = {parse_exact_semver(v): v for v in PINNED_VERSION_MATRIX["unbounded"]}
    tmpl_ver_raw = (
        (versions.get("unbounded") if isinstance(versions, dict) else None)
        or unbounded.get("version")
        or ""
    )
    ctrl_tmpl_ver = versions.get("unboundedController", "") if isinstance(versions, dict) else ""
    node_tmpl_ver = versions.get("unboundedNode", "") if isinstance(versions, dict) else ""
    if ctrl_tmpl_ver and node_tmpl_ver and parse_exact_semver(ctrl_tmpl_ver) != parse_exact_semver(node_tmpl_ver):
        issues.append(f"unbounded-template-version-skew:{ctrl_tmpl_ver}!={node_tmpl_ver}")

    tmpl_exact = parse_exact_semver(tmpl_ver_raw)
    running_pods = versions.get("unboundedRunningPods") if isinstance(versions, dict) else None
    running_ceilings = []
    running_exact_set = set()

    if isinstance(versions, dict):
        if not _validate_running_pod_map(running_pods) or len(running_pods) == 0:
            blocked_issues.append("unbounded-running-pods-unobserved")
        else:
            for pod_name, info in sorted(running_pods.items()):
                obs_ver = info.get("version", "") if isinstance(info, dict) else ""
                pod_exact = parse_exact_semver(obs_ver)
                if info.get("ready") is not True or pod_exact is None:
                    blocked_issues.append(f"unbounded-pod-not-ready-or-version-unobserved:{pod_name}")
                    continue
                running_exact_set.add(pod_exact)
                canonical_ver = pinned_unbounded_exact.get(pod_exact)
                if canonical_ver is None or canonical_ver not in UNBOUNDED_BOOTSTRAP_MAX_K8S_PATCH:
                    issues.append(f"unsupported-unbounded-running-pod-release:{pod_name}:{obs_ver}")
                else:
                    running_ceilings.append(UNBOUNDED_BOOTSTRAP_MAX_K8S_PATCH[canonical_ver])

    if not tmpl_ver_raw or tmpl_exact is None:
        blocked_issues.append("unbounded-version-unobserved-or-unparseable")
    else:
        canonical_tmpl = pinned_unbounded_exact.get(tmpl_exact)
        if canonical_tmpl is None or canonical_tmpl not in UNBOUNDED_BOOTSTRAP_MAX_K8S_PATCH:
            issues.append(f"unsupported-unbounded-release:{tmpl_ver_raw}")
        elif not running_ceilings and not isinstance(versions, dict):
            running_ceilings.append(UNBOUNDED_BOOTSTRAP_MAX_K8S_PATCH[canonical_tmpl])

    if tmpl_exact is not None and running_exact_set and running_exact_set != {tmpl_exact}:
        blocked_issues.append("unbounded-rollout-version-skew")

    if k8s_sem is None:
        blocked_issues.append("unparseable-kubernetes-version-for-unbounded-bootstrap-matrix")
    elif running_ceilings:
        effective_max_k8s = min(running_ceilings)
        if k8s_sem > effective_max_k8s:
            issues.append(
                f"aks-patch-exceeds-unbounded-bootstrap-artifacts:{kubernetes_version}>{'.'.join(str(x) for x in effective_max_k8s)}"
            )

    if issues:
        return _check_entry("unbounded-underlay", "failed", ";".join(issues))
    if blocked_issues:
        return _check_entry("unbounded-underlay", "blocked", ";".join(blocked_issues))
    return _check_entry(
        "unbounded-underlay",
        "passed",
        "unbounded-underlay-verified",
        {
            "externalGatewayPools": sorted(external_pools),
            "internalGatewayPools": sorted(internal_pools),
            "siteCount": len(sites) if isinstance(sites, list) else 0,
        },
    )


def _recommended_cilium_inner_mtu(path_mtu):
    """Compute safe inner Cilium Pod MTU from outer WAN Path MTU minus 80-byte WireGuard overhead."""
    pinned_mtu = PINNED_VERSION_MATRIX["ciliumMTU"]
    min_path_mtu = PINNED_VERSION_MATRIX["minUnderlayPathMTU"]
    if type(path_mtu) is not int or path_mtu < min_path_mtu or path_mtu > 9000:
        return None
    return min(pinned_mtu, path_mtu - UNBOUNDED_WIREGUARD_OVERHEAD)


def _collect_expected_pod_cidr_nets(snapshot):
    nets = []
    seen = set()

    def _add(raw_val):
        net = parse_ipv4_cidr(raw_val)
        if net is not None and net not in seen:
            seen.add(net)
            nets.append(net)

    if not isinstance(snapshot, dict):
        return nets
    networks = snapshot.get("networks")
    if isinstance(networks, dict):
        for raw_c in (networks.get("podCIDRs") or []):
            _add(raw_c)
    aks = snapshot.get("aks")
    if isinstance(aks, dict):
        _add(aks.get("podCidr"))
    unbounded = snapshot.get("unbounded")
    if isinstance(unbounded, dict):
        for s_item in (unbounded.get("sites") or []):
            if isinstance(s_item, dict):
                for raw_c in (s_item.get("podCidrs") or []):
                    _add(raw_c)
    nodes = snapshot.get("nodes")
    if isinstance(nodes, dict):
        for grp_key in ("aks", "flex", "flexGateways"):
            for nd in (nodes.get(grp_key) or []):
                if isinstance(nd, dict):
                    _add(nd.get("podCIDR"))
    return nets


def check_cilium_coexistence(
    cilium, path_mtu, *, host_checks=None, live_flex_names=None, aks_nodes=None, pod_cidr_nets=None
):
    """Validate Cilium native-routing coexistence settings, underlay Path MTU, bootstrap tolerations, and BPF coexistence."""
    if not isinstance(cilium, dict):
        return _check_entry("cilium-coexistence", "blocked", "missing-cilium-observation")

    issues = []
    unknown_settings = []
    cm = cilium.get("configMap") if isinstance(cilium.get("configMap"), dict) else None

    ipam_mode = str(
        cilium.get("ipamMode")
        if cilium.get("ipamMode") is not None
        else (cm.get("ipam", "") if cm is not None else "")
    ).strip().lower()
    if ipam_mode != "kubernetes":
        issues.append(f"cilium-ipam-mode-must-be-kubernetes:{ipam_mode or 'missing'}")

    routing_mode = str(
        cilium.get("routingMode")
        if cilium.get("routingMode") is not None
        else (cm.get("routing-mode", "") if cm is not None else "")
    ).strip().lower()
    if not routing_mode:
        unknown_settings.append("routingMode")
    elif routing_mode != "native":
        issues.append(f"cilium-routing-mode-must-be-native:{routing_mode}")

    native_cidr_raw = str(
        cilium.get("ipv4NativeRoutingCIDR")
        if cilium.get("ipv4NativeRoutingCIDR") is not None
        else (
            (cm.get("ipv4-native-routing-cidr") or cm.get("native-routing-cidr") or "")
            if cm is not None
            else ""
        )
    ).strip()
    native_cidr_net = parse_ipv4_cidr(native_cidr_raw) if native_cidr_raw else None
    if not native_cidr_raw:
        issues.append("cilium-ipv4-native-routing-cidr-missing")
    elif native_cidr_net is None:
        issues.append(f"cilium-ipv4-native-routing-cidr-invalid:{native_cidr_raw}")
    elif pod_cidr_nets:
        for expected_pod_net in pod_cidr_nets:
            if isinstance(expected_pod_net, ipaddress.IPv4Network) and not expected_pod_net.subnet_of(native_cidr_net):
                issues.append(
                    f"cilium-ipv4-native-routing-cidr-does-not-cover-pod-cidr:{native_cidr_raw}!covers:{expected_pod_net}"
                )

    ipv4_masq_val = (
        _parse_cm_bool_strict(cm, "enable-ipv4-masquerade")
        if cm is not None and cilium.get("ipv4Masquerade") is None
        else cilium.get("ipv4Masquerade")
    )
    if ipv4_masq_val == "invalid":
        issues.append("cilium-ipv4-masquerade-invalid")
    elif ipv4_masq_val is True:
        issues.append("cilium-ipv4-masquerade-must-be-false")
    elif ipv4_masq_val is not False:
        unknown_settings.append("ipv4Masquerade")

    dev_ok, dev_tokens, dev_err = validate_cilium_devices(
        cilium.get("devices") if cilium.get("devices") is not None else (cm.get("devices") if cm is not None else None)
    )
    if not dev_ok:
        issues.append(dev_err)

    if cilium.get("kubeProxyReplacement") is not False:
        issues.append("cilium-kube-proxy-replacement-must-be-false")

    sock_raw = cilium.get("bpfLbSock") if cilium.get("bpfLbSock") is not None else (cm.get("bpf-lb-sock") if cm is not None else None)
    sock_str = "false" if sock_raw is False else ("true" if sock_raw is True else str(sock_raw or "").strip().lower())
    if sock_str != "false":
        issues.append(f"cilium-socket-lb-must-be-false:{sock_str or 'missing'}")

    wg_val = (
        _parse_cm_bool_strict(cm, "enable-wireguard", default_when_absent=False)
        if cm is not None and "enable-wireguard" in cm
        else cilium.get("wireguardEnabled")
    )
    ipsec_val = (
        _parse_cm_bool_strict(cm, "enable-ipsec", default_when_absent=False)
        if cm is not None and "enable-ipsec" in cm
        else cilium.get("ipsecEnabled")
    )
    enc_node_val = (
        _parse_cm_bool_strict(cm, "encrypt-node", default_when_absent=False)
        if cm is not None and "encrypt-node" in cm
        else cilium.get("encryptNodeEnabled")
    )
    enc_overall = cilium.get("encryptionEnabled")
    if wg_val == "invalid" or ipsec_val == "invalid" or enc_node_val == "invalid":
        issues.append("cilium-encryption-invalid-setting")
    else:
        if wg_val is True:
            issues.append("cilium-wireguard-must-be-disabled-with-unbounded-underlay")
        if ipsec_val is True or enc_node_val is True or enc_overall is True:
            issues.append("cilium-encryption-must-be-disabled-with-unbounded-underlay")
        if cm is None and wg_val is None and ipsec_val is None and enc_overall is None:
            unknown_settings.append("encryption")
        elif cm is None and wg_val is False and ipsec_val is None and enc_overall is not False:
            unknown_settings.append("ipsecEncryption")

    masq_val = (
        _parse_cm_bool_strict(cm, "enable-bpf-masquerade")
        if cm is not None and cilium.get("bpfMasquerade") is None
        else cilium.get("bpfMasquerade")
    )
    if masq_val == "invalid":
        issues.append("cilium-bpf-masquerade-invalid")
    elif masq_val is True:
        issues.append("cilium-bpf-masquerade-must-be-false")
    elif masq_val is not False:
        unknown_settings.append("bpfMasquerade")

    host_legacy_val = (
        _parse_cm_bool_strict(cm, "enable-host-legacy-routing")
        if cm is not None and cilium.get("hostLegacyRouting") is None
        else cilium.get("hostLegacyRouting")
    )
    if host_legacy_val == "invalid":
        issues.append("cilium-bpf-host-legacy-routing-invalid")
    elif host_legacy_val is False:
        issues.append("cilium-bpf-host-legacy-routing-must-be-true")
    elif host_legacy_val is not True:
        unknown_settings.append("hostLegacyRouting")

    direct_routes_val = (
        _parse_cm_bool_strict(cm, "auto-direct-node-routes")
        if cm is not None and cilium.get("autoDirectNodeRoutes") is None
        else cilium.get("autoDirectNodeRoutes")
    )
    if direct_routes_val == "invalid":
        issues.append("cilium-auto-direct-node-routes-invalid")
    elif direct_routes_val is True:
        issues.append("cilium-auto-direct-node-routes-must-be-false")
    elif direct_routes_val is not False:
        unknown_settings.append("autoDirectNodeRoutes")

    pinned_mtu = PINNED_VERSION_MATRIX["ciliumMTU"]
    min_path_mtu = PINNED_VERSION_MATRIX["minUnderlayPathMTU"]
    configured_mtu = cilium.get("mtu")
    safe_inner_mtu = _recommended_cilium_inner_mtu(path_mtu)
    if path_mtu is not None and safe_inner_mtu is None:
        issues.append(f"underlay-path-mtu-below-{min_path_mtu}-or-missing:{path_mtu}")
    if type(configured_mtu) is not int or configured_mtu < 1280:
        issues.append(f"cilium-mtu-invalid-or-below-1280:{configured_mtu}")
    elif configured_mtu > pinned_mtu:
        issues.append(f"cilium-mtu-exceeds-{pinned_mtu}:{configured_mtu}")
    elif safe_inner_mtu is not None and configured_mtu > safe_inner_mtu:
        issues.append(f"cilium-mtu-exceeds-wireguard-inner-mtu:{configured_mtu}>{safe_inner_mtu}")

    op_tols = cilium.get("operatorTolerations")
    if not isinstance(op_tols, list):
        issues.append("cilium-operator-tolerations-missing")
    else:
        for req_key in CILIUM_OPERATOR_REQUIRED_BOOTSTRAP_TOLERATIONS:
            req_taint = {"key": req_key, "value": "", "effect": "NoSchedule"}
            if not any(_toleration_matches_taint(t, req_taint) for t in op_tols if isinstance(t, dict)):
                issues.append(f"cilium-operator-missing-bootstrap-toleration:{req_key}")
        for cond_key in ("node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable"):
            noexec_taint = {"key": cond_key, "value": "", "effect": "NoExecute"}
            for t in op_tols:
                if not isinstance(t, dict):
                    continue
                if _toleration_matches_taint(t, noexec_taint):
                    tol_secs = t.get("tolerationSeconds")
                    if not (type(tol_secs) is int and tol_secs > 0):
                        issues.append(f"cilium-operator-indefinite-noexecute-toleration:{cond_key}")
                        break
        sample_flex_taint = {"key": "cetirun.microsoft.com/flex", "value": "pool", "effect": "NoSchedule"}
        sample_gw_taint = {"key": UNBOUNDED_GATEWAY_TAINT_KEY, "value": "true", "effect": "NoSchedule"}
        if any(
            isinstance(t, dict)
            and (
                t.get("key") == "cetirun.microsoft.com/flex"
                or _toleration_matches_taint(t, sample_flex_taint)
                or _toleration_matches_taint(t, sample_gw_taint)
                or (t.get("operator") == "Exists" and not t.get("key"))
            )
            for t in op_tols
        ):
            issues.append("cilium-operator-must-not-tolerate-flex-or-gateway-nodes")

    op_sel = cilium.get("operatorNodeSelector")
    if not isinstance(op_sel, dict) or not op_sel:
        issues.append("cilium-operator-node-selector-missing")
    elif str(op_sel.get("kubernetes.azure.com/mode", "")).lower() != "system":
        issues.append("cilium-operator-must-select-aks-system-pool")
    elif isinstance(aks_nodes, list) and len(aks_nodes) > 0 and isinstance(op_tols, list):
        eligible_sys_nodes = []
        for nd in aks_nodes:
            if not isinstance(nd, dict):
                continue
            n_labels = nd.get("labels", {}) if isinstance(nd.get("labels"), dict) else {}
            if str(n_labels.get("kubernetes.azure.com/mode", "")).lower() != "system":
                continue
            if not _node_matches_selector(n_labels, op_sel):
                continue
            n_taints = nd.get("taints", []) if isinstance(nd.get("taints"), list) else []
            blocking_taints = [
                t for t in n_taints
                if isinstance(t, dict)
                and t.get("effect") in ("NoSchedule", "NoExecute")
                and not any(_toleration_matches_taint(tol, t) for tol in op_tols if isinstance(tol, dict))
            ]
            if not blocking_taints:
                eligible_sys_nodes.append(nd.get("name", "<unnamed>"))
        if not eligible_sys_nodes:
            issues.append("cilium-operator-selector-admits-no-eligible-system-node")

    if issues:
        return _check_entry(
            "cilium-coexistence",
            "failed",
            ";".join(issues),
            {"devices": dev_tokens, "mtu": configured_mtu, "measuredPathMTU": path_mtu},
        )
    if unknown_settings:
        return _check_entry(
            "cilium-coexistence",
            "blocked",
            "cilium-settings-unobserved:" + ",".join(sorted(set(unknown_settings))),
            {"devices": dev_tokens, "mtu": configured_mtu},
        )

    # Every node needs a local reserved:host observation. Flex workers and gateways also need tunnel checks.
    tunnel_nodes = {n for n in (live_flex_names or []) if isinstance(n, str) and n}
    expected_nodes = sorted(tunnel_nodes | {
        nd["name"] for nd in (aks_nodes or []) if isinstance(nd, dict) and nd.get("name")
    })
    coexistence_summary = cilium.get("bpfCoexistence") if isinstance(cilium.get("bpfCoexistence"), dict) else None
    bpf_failures = []
    missing_bpf_nodes = []

    if cilium.get("ciliumVxlanPresent") is True:
        bpf_failures.append("summary:unexpected-cilium-vxlan-interface")
    elif "ciliumVxlanPresent" in cilium and cilium.get("ciliumVxlanPresent") is not None and type(cilium.get("ciliumVxlanPresent")) is not bool:
        bpf_failures.append("summary:invalid-bpf-coexistence-record")

    if coexistence_summary is not None:
        if (
            coexistence_summary.get("unboundedEncapIntact") is False
            or coexistence_summary.get("ciliumAttachedToTunnelDevices") is True
        ):
            bpf_failures.append("summary:bpf-displacement-on-unbounded0")
        if coexistence_summary.get("nodeDotOneReservedHost") is False:
            bpf_failures.append("summary:node-dot-one-not-reserved-host")
        if coexistence_summary.get("ciliumVxlanPresent") is True:
            bpf_failures.append("summary:unexpected-cilium-vxlan-interface")
        elif (
            "ciliumVxlanPresent" in coexistence_summary
            and coexistence_summary.get("ciliumVxlanPresent") is not None
            and type(coexistence_summary.get("ciliumVxlanPresent")) is not bool
        ):
            bpf_failures.append("summary:invalid-bpf-coexistence-record")
        summary_nodes = coexistence_summary.get("nodes")
        if isinstance(summary_nodes, dict):
            for s_node, s_rec in sorted(summary_nodes.items()):
                if not isinstance(s_rec, dict):
                    bpf_failures.append(f"{s_node}:invalid-bpf-coexistence-record")
                    continue
                if s_rec.get("unboundedEncapIntact") is False or s_rec.get("ciliumAttachedToTunnelDevices") is True:
                    bpf_failures.append(f"{s_node}:bpf-displacement-on-unbounded0")
                if s_rec.get("nodeDotOneReservedHost") is False:
                    bpf_failures.append(f"{s_node}:node-dot-one-not-reserved-host")
                if (
                    s_rec.get("ciliumVxlanPresent") is True
                    or "cilium_vxlan" in (s_rec.get("interfaces") or [])
                    or "cilium_vxlan" in (s_rec.get("tunnelInterfaces") or [])
                ):
                    bpf_failures.append(f"{s_node}:unexpected-cilium-vxlan-interface")
                elif "ciliumVxlanPresent" in s_rec and type(s_rec.get("ciliumVxlanPresent")) is not bool:
                    bpf_failures.append(f"{s_node}:invalid-bpf-coexistence-record")

    if not expected_nodes:
        if bpf_failures:
            return _check_entry("cilium-coexistence", "failed", ";".join(bpf_failures))
        return _check_entry(
            "cilium-coexistence",
            "blocked",
            "missing-bpf-coexistence-or-reserved-host-observation",
        )

    records_by_node = {}
    if isinstance(host_checks, list):
        for h in host_checks:
            if not isinstance(h, dict):
                bpf_failures.append("invalid-bpf-coexistence-record")
                continue
            h_node = h.get("node")
            if isinstance(h_node, str) and h_node:
                records_by_node.setdefault(h_node, []).append(h)
                if h.get("unboundedEncapIntact") is False or h.get("ciliumAttachedToTunnelDevices") is True:
                    bpf_failures.append(f"{h_node}:bpf-displacement-on-unbounded0")
                if h.get("nodeDotOneReservedHost") is False:
                    bpf_failures.append(f"{h_node}:node-dot-one-not-reserved-host")
                if (
                    h.get("ciliumVxlanPresent") is True
                    or "cilium_vxlan" in (h.get("interfaces") or [])
                    or "cilium_vxlan" in (h.get("tunnelInterfaces") or [])
                ):
                    bpf_failures.append(f"{h_node}:unexpected-cilium-vxlan-interface")
                elif "ciliumVxlanPresent" in h and type(h.get("ciliumVxlanPresent")) is not bool:
                    bpf_failures.append(f"{h_node}:invalid-bpf-coexistence-record")
    summary_nodes_map = (
        coexistence_summary.get("nodes")
        if isinstance(coexistence_summary, dict) and isinstance(coexistence_summary.get("nodes"), dict)
        else {}
    )

    for n_name in expected_nodes:
        h_list = records_by_node.get(n_name, [])
        if len(h_list) > 1:
            bpf_failures.append(f"{n_name}:duplicate-bpf-coexistence-observation")
        h_rec = h_list[-1] if h_list else None
        s_rec = summary_nodes_map.get(n_name) if isinstance(summary_nodes_map.get(n_name), dict) else None
        if h_rec is not None and s_rec is not None:
            for fld in (
                "unboundedEncapIntact",
                "ciliumAttachedToTunnelDevices",
                "nodeDotOneReservedHost",
                "ciliumVxlanPresent",
            ):
                if fld in h_rec and fld in s_rec and h_rec[fld] != s_rec[fld]:
                    bpf_failures.append(f"{n_name}:conflicting-bpf-coexistence-observation:{fld}")
        obs = h_rec if isinstance(h_rec, dict) else s_rec
        if not isinstance(obs, dict) or type(obs.get("nodeDotOneReservedHost")) is not bool:
            missing_bpf_nodes.append(n_name)
            continue
        if coexistence_summary is not None and "nodeDotOneReservedHost" in coexistence_summary:
            if coexistence_summary["nodeDotOneReservedHost"] != obs["nodeDotOneReservedHost"]:
                bpf_failures.append(f"{n_name}:conflicting-bpf-coexistence-summary:nodeDotOneReservedHost")
        if n_name not in tunnel_nodes:
            continue
        encap = obs.get("unboundedEncapIntact")
        tunnel_attached = obs.get("ciliumAttachedToTunnelDevices")
        vxlan_present = obs.get("ciliumVxlanPresent")
        if (
            type(encap) is not bool
            or type(tunnel_attached) is not bool
            or type(vxlan_present) is not bool
        ):
            missing_bpf_nodes.append(n_name)
            continue
        if encap is not True or tunnel_attached is True:
            bpf_failures.append(f"{n_name}:bpf-displacement-on-unbounded0")
        if vxlan_present is True:
            bpf_failures.append(f"{n_name}:unexpected-cilium-vxlan-interface")
        if coexistence_summary is not None:
            if "unboundedEncapIntact" in coexistence_summary and coexistence_summary["unboundedEncapIntact"] != encap:
                bpf_failures.append(f"{n_name}:conflicting-bpf-coexistence-summary:unboundedEncapIntact")
            if (
                "ciliumAttachedToTunnelDevices" in coexistence_summary
                and coexistence_summary["ciliumAttachedToTunnelDevices"] != tunnel_attached
            ):
                bpf_failures.append(f"{n_name}:conflicting-bpf-coexistence-summary:ciliumAttachedToTunnelDevices")
            if "ciliumVxlanPresent" in coexistence_summary and coexistence_summary["ciliumVxlanPresent"] != vxlan_present:
                bpf_failures.append(f"{n_name}:conflicting-bpf-coexistence-summary:ciliumVxlanPresent")
        if "ciliumVxlanPresent" in cilium and cilium.get("ciliumVxlanPresent") is not None and cilium["ciliumVxlanPresent"] != vxlan_present:
            bpf_failures.append(f"{n_name}:conflicting-bpf-coexistence-summary:ciliumVxlanPresent")

    if bpf_failures:
        return _check_entry(
            "cilium-coexistence", "failed", ";".join(sorted(set(bpf_failures))),
            {"missingNodes": missing_bpf_nodes} if missing_bpf_nodes else None,
        )
    if missing_bpf_nodes:
        return _check_entry(
            "cilium-coexistence",
            "blocked",
            "missing-bpf-coexistence-or-reserved-host-observation",
            {"missingNodes": missing_bpf_nodes},
        )
    if path_mtu is None:
        return _check_entry(
            "cilium-coexistence",
            "blocked",
            "missing-underlay-path-mtu-measurement",
            {"devices": dev_tokens, "mtu": configured_mtu},
        )

    return _check_entry(
        "cilium-coexistence",
        "passed",
        "cilium-coexistence-verified",
        {
            "devices": dev_tokens,
            "routingMode": routing_mode,
            "ipv4NativeRoutingCIDR": native_cidr_raw,
            "mtu": configured_mtu,
            "measuredPathMTU": path_mtu,
        },
    )


def _collect_serving_external_gateway_endpoints(unbounded, aks_nodes, *, disallowed_nets=()):
    """Collect {node_name: selected_public_endpoints} across serving External GatewayPools."""
    selected_map = {}
    serving_names = set()
    if not isinstance(unbounded, dict):
        return [], {}
    aks_by_name = {
        nd["name"]: nd
        for nd in (aks_nodes if isinstance(aks_nodes, list) else [])
        if isinstance(nd, dict) and isinstance(nd.get("name"), str) and nd["name"]
    }
    for gp in (unbounded.get("gatewayPools") or []):
        if not isinstance(gp, dict) or gp.get("type") != "External":
            continue
        has_pub = isinstance(gp.get("publishedNodes"), list)
        pub_set = {str(n) for n in (gp.get("publishedNodes") or []) if isinstance(n, str) and n}
        has_gpn = isinstance(gp.get("gatewayPoolNodes"), list)
        gpn_set = {str(n) for n in (gp.get("gatewayPoolNodes") or []) if isinstance(n, str) and n}
        if has_pub:
            names = sorted(pub_set & gpn_set) if has_gpn else sorted(pub_set)
        else:
            names = sorted(str(n) for n in (gp.get("matchedNodes") or []) if isinstance(n, str) and n)
        for nm in names:
            serving_names.add(nm)
            nd_obj = aks_by_name.get(nm)
            if nd_obj is not None:
                sel_eps, _ = _resolve_member_selected_external_endpoints(
                    nd_obj, gp, disallowed_nets=disallowed_nets
                )
                selected_map[nm] = sel_eps
            elif isinstance(gp.get("publishedEndpoints"), dict) and nm in gp["publishedEndpoints"]:
                sel_eps, _ = _resolve_member_selected_external_endpoints(
                    {"name": nm, "internalIPs": [], "externalIPs": []}, gp, disallowed_nets=disallowed_nets
                )
                selected_map[nm] = sel_eps
    return sorted(serving_names), selected_map


def _wireguard_firewall_entry_valid(entry, required_legs, *, disallowed_nets=()):
    """Require source-Site and peer-role bound WireGuard leg reachability on each serving External gateway."""
    ok, _, _ = _verify_cross_site_wireguard_legs(entry, required_legs, disallowed_nets=disallowed_nets)
    return ok


def evaluate_probe_environment(target, snapshot, *, flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL):
    """Run all read-only Stage 1 environment checks against an observed cluster snapshot."""
    flex_label_key = _validate_flex_label_key(flex_label_key)
    if not isinstance(snapshot, dict):
        raise FlexCiliumError("invalid-snapshot")

    checks = []

    # 1. Target cluster identity & UID confirmation
    snap_target = snapshot.get("target", {})
    if not isinstance(snap_target, dict):
        checks.append(_check_entry("target-identity", "blocked", "missing-target-observation"))
    else:
        observed_uid = snap_target.get("clusterUID")
        observed_id = snap_target.get("clusterId")
        if observed_uid != target["clusterUID"]:
            checks.append(_check_entry("target-identity", "failed", "cluster-uid-mismatch"))
        elif observed_id is not None and str(observed_id).lower() != target["clusterId"].lower():
            checks.append(_check_entry("target-identity", "failed", "cluster-resource-id-mismatch"))
        else:
            checks.append(_check_entry("target-identity", "passed", "cluster-identity-confirmed"))

    # If target identity failed, stop immediately (fail-closed before relying on other data).
    if checks[-1]["status"] != "passed":
        return {
            "version": "v1",
            "command": "probe-environment",
            "status": "failed" if checks[-1]["status"] == "failed" else "blocked",
            "qualifiesExecution": False,
            "readOnly": True,
            "networkArchitecture": None,
            "recommendedCiliumMTU": None,
            "supportedInV1": False,
            "checks": checks,
        }

    # 2. Kubernetes version >= 1.37
    k8s_raw = snapshot.get("kubernetesVersion", "")
    k8s_ver = parse_semver(k8s_raw)
    if k8s_ver is None:
        checks.append(_check_entry("kubernetes-version", "blocked", "unparseable-kubernetes-version"))
    elif (k8s_ver[0], k8s_ver[1]) < tuple(PINNED_VERSION_MATRIX["aksMinMinor"]):
        checks.append(_check_entry(
            "kubernetes-version",
            "failed",
            "kubernetes-1.37-or-newer-required",
            {"observed": k8s_raw, "minimum": PINNED_VERSION_MATRIX["aksMinor"]},
        ))
    else:
        checks.append(_check_entry(
            "kubernetes-version",
            "passed",
            "kubernetes-version-supported",
            {"observed": k8s_raw},
        ))

    aks = snapshot.get("aks", {}) if isinstance(snapshot.get("aks"), dict) else {}
    cilium = snapshot.get("cilium", {}) if isinstance(snapshot.get("cilium"), dict) else {}

    # 3. AKS autoUpgradeChannel == "none" (preventing AKS patch drift ahead of Unbounded bootstrap artifacts)
    upgrade_channel = aks.get("autoUpgradeChannel")
    if not isinstance(upgrade_channel, str) or not upgrade_channel:
        checks.append(_check_entry("aks-auto-upgrade-channel", "blocked", "missing-auto-upgrade-channel"))
    elif upgrade_channel.lower() != "none":
        checks.append(_check_entry(
            "aks-auto-upgrade-channel",
            "failed",
            "aks-auto-upgrade-channel-must-be-none",
            {
                "observed": upgrade_channel,
                "allowed": PINNED_VERSION_MATRIX["aksAutoUpgradeChannels"],
            },
        ))
    else:
        checks.append(_check_entry(
            "aks-auto-upgrade-channel",
            "passed",
            "aks-auto-upgrade-channel-none-verified",
            {"observed": upgrade_channel},
        ))

    # 4. AKS networkPlugin == "none"
    net_plugin = aks.get("networkPlugin")
    if net_plugin != "none":
        checks.append(_check_entry(
            "aks-network-plugin",
            "failed",
            "network-plugin-none-required",
            {"observed": net_plugin},
        ))
    else:
        checks.append(_check_entry("aks-network-plugin", "passed", "network-plugin-none-verified"))

    nodes = snapshot.get("nodes", {}) if isinstance(snapshot.get("nodes"), dict) else {}
    aks_nodes = nodes.get("aks", []) if isinstance(nodes.get("aks"), list) else []
    flex_nodes = nodes.get("flex", [])
    flex_gw_nodes = nodes.get("flexGateways", []) if isinstance(nodes.get("flexGateways"), list) else []
    live_flex_names = sorted({
        node.get("name", "")
        for node in (flex_nodes if isinstance(flex_nodes, list) else [])
        if isinstance(node, dict) and node.get("name")
    })
    flex_gw_names = sorted({
        node.get("name", "")
        for node in flex_gw_nodes
        if isinstance(node, dict) and node.get("name")
    })
    all_flex_host_names = sorted(set(live_flex_names) | set(flex_gw_names))
    global_pod_nets = [
        net
        for raw_c in ((snapshot.get("networks") or {}).get("podCIDRs") or [])
        if isinstance(snapshot.get("networks"), dict) and (net := parse_ipv4_cidr(raw_c)) is not None
    ]

    def _external_gateway_node_names(unb_obj, aks_list):
        ext_names = set()
        if not isinstance(unb_obj, dict):
            return sorted(ext_names)
        for gp in (unb_obj.get("gatewayPools") or []):
            if not isinstance(gp, dict) or gp.get("type") != "External":
                continue
            for m_n in (gp.get("matchedNodes") or []):
                if isinstance(m_n, str) and m_n:
                    ext_names.add(m_n)
            gp_sel = gp.get("nodeSelector") if isinstance(gp.get("nodeSelector"), dict) else {}
            if gp_sel:
                for nd in aks_list:
                    if isinstance(nd, dict) and nd.get("name") and _node_matches_selector(nd.get("labels", {}), gp_sel):
                        ext_names.add(nd["name"])
        return sorted(ext_names)

    ext_gw_names = _external_gateway_node_names(snapshot.get("unbounded"), aks_nodes)
    expected_bpf_nodes = sorted(set(all_flex_host_names) | set(ext_gw_names))

    # 5. Unbounded-Net underlay (Sites, >= 2 Ready User-pool public-IP External GatewayPool nodes, non-overlapping assignments, per-Site PodCIDRs)
    unbounded_check = check_unbounded_underlay(
        snapshot.get("unbounded"),
        kubernetes_version=k8s_raw,
        versions=snapshot.get("versions"),
        nodes=nodes,
        aks=aks,
        runtime_classes=snapshot.get("runtimeClasses"),
        flex_label_key=flex_label_key,
        global_pod_cidr_nets=global_pod_nets,
        firewall=snapshot.get("firewall"),
        networks=snapshot.get("networks"),
    )
    checks.append(unbounded_check)
    pod_host_check = _check_pod_cidr_hosts(_all_node_records(nodes))
    checks.append(pod_host_check)

    # 6. Cilium coexistence (ipam=kubernetes, routing-mode=native, ipv4-native-routing-cidr, enable-ipv4-masquerade=false, devices, KPR=false, socketLB=false, MTU<=1420, operator tolerations/selector, unbounded0 BPF, .1 reserved:host, zero cilium_vxlan)
    host_checks = snapshot.get("flexHostReadiness")
    expected_pod_cidr_nets = _collect_expected_pod_cidr_nets(snapshot)
    cilium_check = check_cilium_coexistence(
        cilium,
        snapshot.get("measuredPathMTU"),
        host_checks=host_checks,
        live_flex_names=expected_bpf_nodes,
        aks_nodes=aks_nodes,
        pod_cidr_nets=expected_pod_cidr_nets,
    )
    checks.append(cilium_check)

    # 7. AKS LocalDNS disabled on all AKS-managed pools (FlexNodes ARM pools have null localDnsProfile)
    pools = aks.get("agentPools")
    if not isinstance(pools, list) or len(pools) == 0:
        checks.append(_check_entry("aks-localdns-disabled", "blocked", "missing-aks-agent-pools"))
    else:
        aks_managed_pools = [
            pool
            for pool in pools
            if not (
                isinstance(pool, dict)
                and str(pool.get("type", "")).lower() == "flexnodes"
                and str(pool.get("localDNSMode", "")) == ""
            )
        ]
        if not aks_managed_pools:
            checks.append(_check_entry("aks-localdns-disabled", "blocked", "missing-aks-agent-pools"))
        else:
            enabled_pools = [
                pool.get("name", "<unnamed>")
                for pool in aks_managed_pools
                if not isinstance(pool, dict) or str(pool.get("localDNSMode", "")).lower() != "disabled"
            ]
            if enabled_pools:
                checks.append(_check_entry(
                    "aks-localdns-disabled",
                    "failed",
                    "aks-localdns-must-be-disabled",
                    {"nonCompliantPools": enabled_pools},
                ))
            else:
                checks.append(_check_entry("aks-localdns-disabled", "passed", "aks-localdns-disabled-all-pools"))

    # 8. AKS managed Istio InitContainers (reject CNIChaining)
    istio = aks.get("istio")
    if not isinstance(istio, dict) or not istio.get("enabled"):
        checks.append(_check_entry("aks-managed-istio", "failed", "managed-istio-not-enabled"))
    else:
        redirection = istio.get("proxyRedirectionMechanism", "")
        revisions = istio.get("revisions", [])
        min_rev = parse_istio_revision(PINNED_VERSION_MATRIX["managedIstioMinRevision"])
        parsed_revs = [parse_istio_revision(rev) for rev in revisions] if isinstance(revisions, list) else []
        valid_revs = [rev for rev in parsed_revs if rev is not None and rev >= min_rev]
        if redirection == "CNIChaining":
            checks.append(_check_entry(
                "aks-managed-istio",
                "failed",
                "istio-cni-chaining-unsupported-use-initcontainers",
                {"proxyRedirectionMechanism": redirection},
            ))
        elif redirection != PINNED_VERSION_MATRIX["managedIstioRedirection"]:
            checks.append(_check_entry(
                "aks-managed-istio",
                "failed",
                "istio-initcontainers-required",
                {"proxyRedirectionMechanism": redirection or "missing"},
            ))
        elif not valid_revs:
            checks.append(_check_entry(
                "aks-managed-istio",
                "failed",
                "istio-revision-asm-1-30-or-newer-required",
                {"revisions": revisions},
            ))
        else:
            checks.append(_check_entry(
                "aks-managed-istio",
                "passed",
                "managed-istio-initcontainers-verified",
                {"proxyRedirectionMechanism": redirection, "revisions": revisions},
            ))

    # 9. Bidirectional port/protocol firewall prerequisites (intra-site mesh, site-local gateway hops, cross-site legs, and TCP 2049)
    firewall = snapshot.get("firewall")
    probe_disallowed_nets = _collect_disallowed_lan_nets(
        sites=((snapshot.get("unbounded") or {}).get("sites") if isinstance(snapshot.get("unbounded"), dict) else None),
        networks=snapshot.get("networks"),
        aks=aks,
    )
    required_cross_legs_probe = _build_required_cross_site_wireguard_legs(
        snapshot.get("unbounded"), nodes, disallowed_nets=probe_disallowed_nets
    )
    probe_aks_local_gws, probe_flex_local_gws = _collect_local_gateway_leg_expectations(
        snapshot.get("unbounded"), nodes
    )
    probe_flex_local_applicable = _flex_local_gateway_hop_required(snapshot.get("unbounded"), nodes)
    probe_expected_hc_sessions = _collect_expected_healthcheck_sessions(snapshot.get("unbounded"), nodes)
    probe_aks_mesh_sites, probe_flex_mesh_sites = _collect_populated_mesh_sites(
        snapshot.get("unbounded"), nodes
    )
    probe_mesh_port = (
        (snapshot.get("unbounded") or {}).get("sameSiteWireguardPort", DEFAULT_UNBOUNDED_SAME_SITE_PORT)
        if isinstance(snapshot.get("unbounded"), dict)
        else DEFAULT_UNBOUNDED_SAME_SITE_PORT
    )
    if not isinstance(firewall, dict):
        checks.append(_check_entry("firewall-prerequisites", "blocked", "missing-firewall-probe-results"))
    else:
        failed_paths = []
        for path_name, proto, port in REQUIRED_FIREWALL_PATHS:
            entry = firewall.get(path_name)
            if path_name == "aks-intra-site-wireguard-mesh":
                reachable = _intra_site_wireguard_mesh_valid(
                    entry, expected_sites=probe_aks_mesh_sites, expected_port=probe_mesh_port
                )
            elif path_name == "flex-intra-site-wireguard-mesh":
                reachable = _intra_site_wireguard_mesh_valid(
                    entry, expected_sites=probe_flex_mesh_sites, expected_port=probe_mesh_port
                )
            elif path_name == "unbounded-tunnel-healthcheck":
                reachable = _tunnel_healthcheck_valid(entry, expected_sessions=probe_expected_hc_sessions)
            elif path_name == "aks-internal-unbounded-wireguard":
                reachable = _local_wireguard_leg_valid(
                    entry, probe_aks_local_gws, applicable=True
                )
            elif path_name == "flex-internal-unbounded-wireguard":
                reachable = _local_wireguard_leg_valid(
                    entry, probe_flex_local_gws, applicable=probe_flex_local_applicable
                )
            elif path_name == "flex-to-aks-unbounded-wireguard":
                reachable = _wireguard_firewall_entry_valid(
                    entry,
                    required_cross_legs_probe,
                    disallowed_nets=probe_disallowed_nets,
                )
            else:
                reachable = (
                    entry is True
                    or (isinstance(entry, dict) and entry.get("reachable") is True)
                    or entry == "passed"
                )
            if not reachable:
                label = f"{path_name}({proto}" + (f"/{port})" if port is not None else ")")
                failed_paths.append(label)
        if failed_paths:
            checks.append(_check_entry(
                "firewall-prerequisites",
                "failed",
                "required-firewall-paths-unreachable",
                {"unreachablePaths": failed_paths},
            ))
        else:
            checks.append(_check_entry(
                "firewall-prerequisites",
                "passed",
                "all-required-firewall-paths-verified",
                {"verifiedCount": len(REQUIRED_FIREWALL_PATHS)},
            ))

    # 10. NodeRestriction eligibility labels
    checks.append(check_node_restriction_labels(flex_nodes, snapshot.get("runtimeClasses")))

    # 11. Flex NoSchedule taints
    checks.append(check_flex_taints(flex_nodes))

    # 12. Host kernel/runtime readiness on Flex hosts (AKS VMSS gateway nodes run AKS-managed OS images)
    aks_node_name_set = {
        nd.get("name") for nd in aks_nodes if isinstance(nd, dict) and isinstance(nd.get("name"), str) and nd.get("name")
    }
    if not isinstance(host_checks, list) or len(host_checks) == 0:
        checks.append(_check_entry("host-kernel-runtime", "blocked", "missing-flex-host-readiness"))
    else:
        host_failures = []
        measured_nodes = set()
        min_kernel = tuple(int(part) for part in PINNED_VERSION_MATRIX["hostKernelMin"].split("."))
        for host in host_checks:
            if not isinstance(host, dict):
                host_failures.append("invalid-host-record")
                continue
            name = host.get("node", "<unnamed>")
            if isinstance(name, str) and name and name != "<unnamed>":
                if name in measured_nodes:
                    host_failures.append(f"{name}:duplicate-host-readiness")
                measured_nodes.add(name)
            if name in aks_node_name_set:
                continue
            modules = host.get("kernelModules", {})
            if isinstance(modules, list):
                present_modules = set(modules)
                missing_mods = [mod for mod in REQUIRED_KERNEL_MODULES if mod not in present_modules]
            elif isinstance(modules, dict):
                missing_mods = [mod for mod in REQUIRED_KERNEL_MODULES if modules.get(mod) is not True]
            else:
                missing_mods = list(REQUIRED_KERNEL_MODULES)
            if missing_mods:
                host_failures.append(f"{name}:missing-modules({','.join(missing_mods)})")
            if host.get("iptablesNftNetAdminOnly") is not True:
                host_failures.append(f"{name}:iptables-nft-net-admin-only-failed")
            if host.get("iptablesMode", "nft") != PINNED_VERSION_MATRIX["iptablesMode"]:
                host_failures.append(f"{name}:iptables-mode-not-nft")
            kernel_ver = parse_semver(host.get("kernelVersion", ""))
            if kernel_ver is None or (kernel_ver[0], kernel_ver[1]) < min_kernel:
                host_failures.append(f"{name}:kernel-below-7.0")
        missing_flex_hosts = [n for n in all_flex_host_names if n not in measured_nodes]
        if host_failures:
            checks.append(_check_entry(
                "host-kernel-runtime",
                "failed",
                "flex-host-kernel-or-iptables-nft-unready",
                {"failures": host_failures, **({"missingNodes": missing_flex_hosts} if missing_flex_hosts else {})},
            ))
        elif missing_flex_hosts:
            checks.append(_check_entry(
                "host-kernel-runtime",
                "blocked",
                "missing-flex-host-readiness-for-nodes",
                {"missingNodes": missing_flex_hosts},
            ))
        else:
            checks.append(_check_entry(
                "host-kernel-runtime",
                "passed",
                "flex-host-kernel-and-iptables-nft-verified",
                {"hostCount": len(host_checks)},
            ))

    # 13. Flex CSI drivers (nfs.csi.k8s.io) and Unbounded external NFS routing / dedicated gateway separation
    csi = snapshot.get("csi")
    if not isinstance(csi, dict):
        checks.append(_check_entry("flex-csi-drivers", "blocked", "missing-csi-observation"))
    else:
        drivers = csi.get("drivers", [])
        if not isinstance(drivers, list) or not any(driver == "nfs.csi.k8s.io" for driver in drivers):
            checks.append(_check_entry(
                "flex-csi-drivers",
                "failed",
                "nfs-csi-driver-required",
                {"drivers": drivers if isinstance(drivers, list) else []},
            ))
        elif csi.get("nfsControllerOnFlex") is True:
            checks.append(_check_entry(
                "flex-csi-drivers",
                "failed",
                "csi-nfs-controller-must-run-on-aks-system-nodes",
            ))
        elif csi.get("nfsControllerReadyOnSystem") is not True:
            checks.append(_check_entry(
                "flex-csi-drivers",
                "failed",
                "csi-nfs-controller-not-ready-on-aks-system-pool",
            ))
        elif csi.get("nfsNodeReadyOnFlex") is not True:
            checks.append(_check_entry(
                "flex-csi-drivers",
                "failed",
                "csi-nfs-node-not-ready-on-flex-nodes",
                {"missingFlexNodes": csi.get("missingNfsNodeFlexNodes", [])},
            ))
        else:
            checks.append(_check_entry(
                "flex-csi-drivers",
                "passed",
                "nfs-csi-driver-verified",
                {"drivers": drivers},
            ))

    checks.append(
        check_unbounded_nfs_routing_and_storage(
            snapshot.get("unbounded"),
            nodes,
            csi,
            networks=snapshot.get("networks"),
            runtime_classes=snapshot.get("runtimeClasses"),
            flex_label_key=flex_label_key,
        )
    )

    # 14. Zero CIDR overlap across all 5 networks
    cidr_ok, cidr_detail, _ = check_cidr_overlaps(snapshot.get("networks"))
    if not cidr_ok:
        status = "blocked" if cidr_detail and isinstance(cidr_detail[0], str) and cidr_detail[0].startswith("missing") else "failed"
        checks.append(_check_entry(
            "cidr-overlap",
            status,
            "cidr-inventory-invalid-or-overlapping",
            {"issues": cidr_detail},
        ))
    else:
        checks.append(_check_entry("cidr-overlap", "passed", "zero-cidr-overlap-across-five-networks"))

    # 15. CNI, split Service ownership, and Ready Cilium coverage across all expected AKS and Flex nodes
    aks_node_names = sorted({
        node.get("name", "")
        for node in aks_nodes
        if isinstance(node, dict) and node.get("name")
    })
    versions = snapshot.get("versions", {}) if isinstance(snapshot.get("versions"), dict) else {}
    checks.append(
        check_cni_service_ownership(
            snapshot.get("cniOwnership"),
            expected_aks_nodes=aks_node_names,
            expected_flex_nodes=all_flex_host_names,
            cilium_running_pods=versions.get("ciliumRunningPods"),
        )
    )

    statuses = {entry["status"] for entry in checks}
    if "failed" in statuses:
        overall = "failed"
    elif "blocked" in statuses or "unsupported" in statuses or "not-run" in statuses:
        overall = "blocked"
    else:
        overall = "passed"

    supported_in_v1 = all(check["status"] == "passed" for check in (unbounded_check, pod_host_check, cilium_check))
    rec_cilium_mtu = _recommended_cilium_inner_mtu(snapshot.get("measuredPathMTU")) if supported_in_v1 else None
    return {
        "version": "v1",
        "command": "probe-environment",
        "status": overall,
        "qualifiesExecution": False,
        "readOnly": True,
        "networkArchitecture": "unbounded-cilium-native" if supported_in_v1 else None,
        "recommendedCiliumMTU": rec_cilium_mtu,
        "supportedInV1": bool(supported_in_v1),
        "checks": checks,
    }


def build_qualify_preflight_cmd(target, runtime_class, runtime_handler, storage_class):
    return [
        sys.executable,
        "-B",
        str(QUALIFY_SCRIPT),
        "preflight",
        "--kubeconfig",
        target["kubeconfig"],
        "--context",
        target["context"],
        "--cluster-uid",
        target["clusterUID"],
        "--runtime-class",
        runtime_class,
        "--runtime-handler",
        runtime_handler,
        "--storage-class",
        storage_class,
    ]


def build_qualify_network_smoke_cmd(
    target, runtime_class, runtime_handler, storage_class, probe_image, protocol, *, run_id=None
):
    if protocol not in ("TCP", "UDP"):
        raise FlexCiliumError("invalid-network-smoke-protocol")
    if not isinstance(probe_image, str) or not PINNED_IMAGE_RE.fullmatch(probe_image):
        raise FlexCiliumError("digest-pinned-probe-image-required")
    cmd = [
        sys.executable,
        "-B",
        str(QUALIFY_SCRIPT),
        "network-smoke",
        "--kubeconfig",
        target["kubeconfig"],
        "--context",
        target["context"],
        "--cluster-uid",
        target["clusterUID"],
        "--runtime-class",
        runtime_class,
        "--runtime-handler",
        runtime_handler,
        "--storage-class",
        storage_class,
        "--probe-image",
        probe_image,
        "--network-protocol",
        protocol,
        "--server-system-pool",
        "--allow-test-resources",
    ]
    if run_id is not None:
        if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise FlexCiliumError("invalid-network-smoke-run-id")
        cmd.extend(["--run-id", run_id])
    return cmd


def build_native_network_verify_cmd(target, plan_path, result_paths):
    if not isinstance(plan_path, str) or not plan_path:
        raise FlexCiliumError("native-network-plan-required")
    if not isinstance(result_paths, list) or len(result_paths) != 4:
        raise FlexCiliumError("native-network-four-phase-results-required")
    cmd = [
        sys.executable,
        "-B",
        str(NETWORK_CHECK_SCRIPT),
        "verify",
        "--kubeconfig",
        target["kubeconfig"],
        "--context",
        target["context"],
        "--cluster-uid",
        target["clusterUID"],
        "--plan",
        plan_path,
    ]
    for path in result_paths:
        if not isinstance(path, str) or not path:
            raise FlexCiliumError("invalid-native-network-result-path")
        cmd.extend(["--result", path])
    return cmd


KATA_WORKLOAD_RUNTIMES = frozenset({"katavmisolation", "kataccisolation"})
KATA_NODE_ISOLATION_LABEL = "kubernetes.azure.com/kata-mshv-vm-isolation"
KATA_NODE_ISOLATION_LABELS = (
    KATA_NODE_ISOLATION_LABEL,
    "kubernetes.azure.com/kata-vm-isolation",
    "kubernetes.azure.com/kata-vm-isolation-v2",
)


def _has_kata_isolation_label(labels):
    if not isinstance(labels, dict):
        return False
    return any(str(labels.get(key, "")).strip().lower() == "true" for key in KATA_NODE_ISOLATION_LABELS)


def mandatory_cases_for_cluster(kata_pool_present):
    if kata_pool_present:
        return list(MANDATORY_BASELINE_CASES)
    return [case for case in MANDATORY_BASELINE_CASES if case != "kata-pod-connectivity"]


def _is_kata_runtime_handler(handler):
    """Return True only for genuine Kata runtime handlers (e.g., kata, kata-v2, kata-qemu, kata-clh)."""
    if not valid_dns_label(handler):
        return False
    return handler == "kata" or handler.startswith("kata-")


def _validate_live_kata_runtime_class(kata_rc_obj, expected_name):
    """Verify the comparison Kata RuntimeClass exists, is non-terminating, has a UID, and uses a Kata handler."""
    info = {"name": expected_name, "uid": "", "handler": ""}
    if not isinstance(kata_rc_obj, dict):
        return False, info, "kata-comparison-runtimeclass-missing"
    meta = kata_rc_obj.get("metadata") if isinstance(kata_rc_obj.get("metadata"), dict) else {}
    uid = meta.get("uid", "") if isinstance(meta.get("uid"), str) else ""
    handler = kata_rc_obj.get("handler", "") if isinstance(kata_rc_obj.get("handler"), str) else ""
    info["uid"] = uid
    info["handler"] = handler
    if meta.get("deletionTimestamp"):
        return False, info, "kata-comparison-runtimeclass-terminating"
    if not valid_uid(uid):
        return False, info, "kata-comparison-runtimeclass-uid-invalid"
    if not _is_kata_runtime_handler(handler):
        return False, info, f"kata-comparison-runtimeclass-non-kata-handler:{handler or 'empty'}"
    return True, info, "ok"


def _inspect_live_kata_pool_inventory(aks, nodes_doc, *, flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL):
    """Inspect ARM agentPoolProfiles and live nodes to determine Kata pool presence and verified Kata nodes."""
    raw_pools = None
    if isinstance(aks, dict):
        if "agentPoolProfiles" in aks:
            raw_pools = aks.get("agentPoolProfiles")
        elif isinstance(aks.get("properties"), dict) and "agentPoolProfiles" in aks["properties"]:
            raw_pools = aks["properties"].get("agentPoolProfiles")

    arm_available = isinstance(raw_pools, list) and len(raw_pools) > 0
    arm_reason = "" if arm_available else "aks-agent-pool-inventory-unavailable"
    kata_pools = set()
    if arm_available:
        for pool in raw_pools:
            if not isinstance(pool, dict) or not trimmed_nonempty(pool.get("name"), 253):
                arm_available = False
                arm_reason = "aks-agent-pool-inventory-malformed"
                kata_pools = set()
                break
            wr = str(pool.get("workloadRuntime") or "").strip().lower()
            nl = pool.get("nodeLabels") if isinstance(pool.get("nodeLabels"), dict) else {}
            if (
                wr in KATA_WORKLOAD_RUNTIMES
                or wr.startswith("kata")
                or _has_kata_isolation_label(nl)
            ):
                kata_pools.add(pool["name"].strip())

    raw_items = nodes_doc.get("items") if isinstance(nodes_doc, dict) else None
    nodes_available = isinstance(raw_items, list) and len(raw_items) > 0
    nodes_reason = "" if nodes_available else "node-inventory-unavailable"
    kata_nodes = set()
    kata_labeled_nodes = set()
    kata_node_pools = {}
    if nodes_available:
        for item in raw_items:
            if not isinstance(item, dict):
                nodes_available = False
                nodes_reason = "node-inventory-malformed"
                kata_nodes = set()
                kata_labeled_nodes = set()
                kata_node_pools = {}
                break
            if _is_flex_node_item(item, flex_label_key=flex_label_key):
                continue
            meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            name = meta.get("name", "")
            if not isinstance(name, str) or not name:
                continue
            labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
            node_pool = str(labels.get("kubernetes.azure.com/agentpool") or "").strip()
            has_kata_label = _has_kata_isolation_label(labels)
            if has_kata_label:
                kata_labeled_nodes.add(name)
            if (
                arm_available
                and kata_pools
                and has_kata_label
                and node_pool in kata_pools
            ):
                kata_nodes.add(name)
                kata_node_pools[name] = node_pool

    inventory_available = arm_available and nodes_available
    return {
        "inventoryAvailable": inventory_available,
        "kataPoolDetected": bool(kata_pools) or bool(kata_labeled_nodes),
        "kataPools": sorted(kata_pools),
        "kataNodes": kata_nodes,
        "kataLabeledNodes": kata_labeled_nodes,
        "kataNodePools": kata_node_pools,
        "reason": "ok" if inventory_available else (arm_reason or nodes_reason),
    }


def _validate_delegated_receipt(name, receipt):
    if not isinstance(receipt, dict):
        return False, f"{name}:missing-receipt"
    if receipt.get("qualifiesExecution") is not False:
        return False, f"{name}:tampered-qualifies-execution"
    status = receipt.get("status")
    if status not in ("completed", "passed", "verified"):
        return False, f"{name}:delegated-status-{status or 'unknown'}"
    return True, "ok"


def _smoke_network_checks_passed(
    receipt,
    *,
    expected_protocol=None,
    expected_runtime_class=None,
    expected_cluster_uid=None,
    expected_runtime_class_uid=None,
):
    if not isinstance(receipt, dict) or receipt.get("cleanupComplete") is not True:
        return False
    if expected_protocol is not None and receipt.get("networkProtocol") != expected_protocol:
        return False
    if expected_runtime_class is not None and receipt.get("runtimeClass") != expected_runtime_class:
        return False
    if expected_cluster_uid is not None and receipt.get("clusterUID") != expected_cluster_uid:
        return False
    if expected_runtime_class_uid is not None:
        if not valid_uid(expected_runtime_class_uid) or receipt.get("runtimeClassUID") != expected_runtime_class_uid:
            return False
    test_ns = receipt.get("testNamespace")
    if not isinstance(test_ns, str) or not test_ns.startswith("cetirun-sandbox-probe-"):
        return False
    checks = receipt.get("networkChecks")
    if not isinstance(checks, dict):
        return False
    return all(checks.get(key) is True for key in REQUIRED_SMOKE_NETWORK_CHECKS)


def _is_flex_node_item(item, *, flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL, internal_gw_selectors=None):
    if _is_dedicated_flex_gateway_node_item(
        item, flex_label_key=flex_label_key, internal_gw_selectors=internal_gw_selectors
    ):
        return False
    meta = item.get("metadata", {}) if isinstance(item.get("metadata"), dict) else {}
    labels = meta.get("labels", {}) if isinstance(meta.get("labels"), dict) else {}
    spec = item.get("spec", {}) if isinstance(item.get("spec"), dict) else {}
    taints = spec.get("taints", []) if isinstance(spec.get("taints"), list) else []
    provider_id = spec.get("providerID", "")
    # An AKS node with an azure:// providerID can carry unrelated node-restriction.kubernetes.io/*
    # labels (for example compliance markers). Classify as Flex only when providerID is empty,
    # the configured Flex eligibility label is present, or the Flex pool taint is present.
    return (
        not provider_id
        or flex_label_key in labels
        or any(isinstance(t, dict) and t.get("key") == "cetirun.microsoft.com/flex" for t in taints)
    )


def _inspect_collector_log_mount(pod):
    """Verify a Ready cetirun-adx-mon-collector Pod mounts host /var/log in its collector container."""
    if not isinstance(pod, dict):
        return None
    meta = pod.get("metadata", {}) if isinstance(pod.get("metadata"), dict) else {}
    if meta.get("deletionTimestamp"):
        return None
    labels = meta.get("labels", {}) if isinstance(meta.get("labels"), dict) else {}
    if labels.get("app.kubernetes.io/name") != "cetirun-adx-mon-collector":
        return None
    spec = pod.get("spec", {}) if isinstance(pod.get("spec"), dict) else {}
    status = pod.get("status", {}) if isinstance(pod.get("status"), dict) else {}
    if status.get("phase") in ("Failed", "Succeeded"):
        return None
    conds = status.get("conditions", []) if isinstance(status.get("conditions"), list) else []
    if not any(isinstance(c, dict) and c.get("type") == "Ready" and c.get("status") == "True" for c in conds):
        return None
    c_statuses = status.get("containerStatuses", []) if isinstance(status.get("containerStatuses"), list) else []
    if not any(
        isinstance(cs, dict) and cs.get("name") == ADX_MON_COLLECTOR_CONTAINER_NAME and cs.get("ready") is True
        for cs in c_statuses
    ):
        return None
    containers = spec.get("containers", []) if isinstance(spec.get("containers"), list) else []
    collector_cont = next(
        (c for c in containers if isinstance(c, dict) and c.get("name") == ADX_MON_COLLECTOR_CONTAINER_NAME),
        None,
    )
    if collector_cont is None:
        return None

    volumes = spec.get("volumes", []) if isinstance(spec.get("volumes"), list) else []
    log_host_volumes = {}
    for vol in volumes:
        if not isinstance(vol, dict):
            continue
        vol_name = vol.get("name")
        hp = vol.get("hostPath")
        if not isinstance(vol_name, str) or not vol_name or not isinstance(hp, dict):
            continue
        hp_path = hp.get("path")
        hp_type = hp.get("type", "")
        if (
            not isinstance(hp_path, str)
            or not hp_path.startswith("/")
            or posixpath.normpath(hp_path) != ADX_MON_COLLECTOR_LOG_DIR
        ):
            continue
        if hp_type not in ("", "Directory", "DirectoryOrCreate"):
            continue
        log_host_volumes[vol_name] = posixpath.normpath(hp_path)

    if not log_host_volumes:
        return None

    mounts = collector_cont.get("volumeMounts", []) if isinstance(collector_cont.get("volumeMounts"), list) else []
    for mount in mounts:
        if not isinstance(mount, dict):
            continue
        m_name = mount.get("name")
        m_path = mount.get("mountPath")
        if m_name not in log_host_volumes:
            continue
        if (
            not isinstance(m_path, str)
            or not m_path.startswith("/")
            or posixpath.normpath(m_path) != ADX_MON_COLLECTOR_LOG_DIR
        ):
            continue
        if mount.get("subPath") or mount.get("subPathExpr"):
            continue
        pname = meta.get("name", "<unnamed>")
        pns = meta.get("namespace", "")
        pod_id = f"{pns}/{pname}" if isinstance(pns, str) and pns else pname
        return {
            "pod": pod_id,
            "container": ADX_MON_COLLECTOR_CONTAINER_NAME,
            "volumeName": m_name,
            "hostPath": log_host_volumes[m_name],
            "mountPath": posixpath.normpath(m_path),
        }
    return None


def _check_live_cluster_baseline_cases(target, runner, *, flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL, nodes_doc=None):
    """Run read-only Stage 2 placement and ADX-Mon Flex mount baseline checks."""
    results = {}
    if nodes_doc is None:
        nodes_doc = runner.kubectl_json(target, ["get", "nodes", "-o", "json"])
    gw_pools_doc = (
        runner.kubectl_get_absent_ok(target, ["get", "gatewaypools.net.unbounded-cloud.io", "-o", "json"]) or {}
    )
    internal_gw_selectors = [
        item.get("spec", {}).get("nodeSelector", {})
        for item in gw_pools_doc.get("items", [])
        if isinstance(item, dict)
        and isinstance(item.get("spec"), dict)
        and item["spec"].get("type") == "Internal"
        and isinstance(item["spec"].get("nodeSelector"), dict)
        and item["spec"].get("nodeSelector")
    ]
    flex_nodes = set()
    flex_gw_nodes = set()
    aks_nodes = set()
    for item in nodes_doc.get("items", []):
        if not isinstance(item, dict):
            continue
        name = item.get("metadata", {}).get("name", "")
        if not name:
            continue
        if _is_dedicated_flex_gateway_node_item(
            item, flex_label_key=flex_label_key, internal_gw_selectors=internal_gw_selectors
        ):
            flex_gw_nodes.add(name)
        elif _is_flex_node_item(item, flex_label_key=flex_label_key, internal_gw_selectors=internal_gw_selectors):
            flex_nodes.add(name)
        else:
            aks_nodes.add(name)

    # copilot-proxy-aks-placement: only verified after observing >=1 Ready proxy Pod on an AKS node.
    proxy_pods_doc = (
        runner.kubectl_get_absent_ok(
            target, ["get", "pods", "-A", "-l", "app.kubernetes.io/component=copilot-proxy", "-o", "json"]
        )
        or {}
    )
    proxy_pods = [p for p in proxy_pods_doc.get("items", []) if isinstance(p, dict)]
    on_flex = []
    unready_proxy = []
    off_aks = []
    ready_on_aks_pods = []
    ready_on_aks_nodes = set()
    non_aks_flex_hosts = flex_nodes | flex_gw_nodes
    for p in proxy_pods:
        meta = p.get("metadata", {}) if isinstance(p.get("metadata"), dict) else {}
        pname = meta.get("name", "<unnamed>")
        pns = meta.get("namespace", "")
        pod_id = f"{pns}/{pname}" if isinstance(pns, str) and pns else pname
        spec = p.get("spec", {}) if isinstance(p.get("spec"), dict) else {}
        node_name = spec.get("nodeName", "") if isinstance(spec.get("nodeName"), str) else ""
        status = p.get("status", {}) if isinstance(p.get("status"), dict) else {}
        phase = status.get("phase", "")
        conds = status.get("conditions", []) if isinstance(status.get("conditions"), list) else []
        is_ready = (
            not meta.get("deletionTimestamp")
            and phase not in ("Failed", "Succeeded")
            and any(isinstance(c, dict) and c.get("type") == "Ready" and c.get("status") == "True" for c in conds)
        )
        if node_name in non_aks_flex_hosts:
            on_flex.append(pod_id)
        if not is_ready:
            unready_proxy.append(pod_id)
        elif node_name in aks_nodes and node_name not in non_aks_flex_hosts:
            ready_on_aks_pods.append(pod_id)
            ready_on_aks_nodes.add(node_name)
        elif node_name not in non_aks_flex_hosts:
            off_aks.append(pod_id)

    if on_flex:
        results["copilot-proxy-aks-placement"] = {
            "status": "failed",
            "witnessReachable": True,
            "reason": "copilot-proxy-scheduled-on-flex-nodes:" + ",".join(sorted(on_flex)),
            "delegatedTo": "flex-cilium-live-cluster-check",
        }
    elif not aks_nodes:
        results["copilot-proxy-aks-placement"] = {
            "status": "failed",
            "witnessReachable": False,
            "reason": "no-aks-system-nodes-observed",
            "delegatedTo": "flex-cilium-live-cluster-check",
        }
    elif not proxy_pods:
        results["copilot-proxy-aks-placement"] = {
            "status": "not-run",
            "witnessReachable": False,
            "reason": "no-copilot-proxy-pods-observed",
            "delegatedTo": "flex-cilium-live-cluster-check",
        }
    elif unready_proxy:
        results["copilot-proxy-aks-placement"] = {
            "status": "failed",
            "witnessReachable": False,
            "reason": "copilot-proxy-pods-not-ready:" + ",".join(sorted(unready_proxy)),
            "delegatedTo": "flex-cilium-live-cluster-check",
        }
    elif off_aks:
        results["copilot-proxy-aks-placement"] = {
            "status": "failed",
            "witnessReachable": False,
            "reason": "copilot-proxy-not-on-aks-nodes:" + ",".join(sorted(off_aks)),
            "delegatedTo": "flex-cilium-live-cluster-check",
        }
    elif not ready_on_aks_pods:
        results["copilot-proxy-aks-placement"] = {
            "status": "not-run",
            "witnessReachable": False,
            "reason": "no-ready-copilot-proxy-pods-on-aks-nodes",
            "delegatedTo": "flex-cilium-live-cluster-check",
        }
    else:
        results["copilot-proxy-aks-placement"] = {
            "status": "passed",
            "witnessReachable": True,
            "reason": "copilot-proxy-confined-to-aks-nodes",
            "delegatedTo": "flex-cilium-live-cluster-check",
            "placement": {
                "readyProxyPods": sorted(set(ready_on_aks_pods)),
                "aksNodes": sorted(ready_on_aks_nodes),
            },
        }

    # adx-mon-flex-mounts: require Ready collector container mounting the matching /var/log hostPath volume.
    collector_pods_doc = (
        runner.kubectl_get_absent_ok(
            target,
            ["get", "pods", "-A", "-l", "app.kubernetes.io/name=cetirun-adx-mon-collector", "-o", "json"],
        )
        or {}
    )
    collector_pods = [p for p in collector_pods_doc.get("items", []) if isinstance(p, dict)]
    ready_flex_collectors = {}
    for pod in collector_pods:
        spec = pod.get("spec", {}) if isinstance(pod.get("spec"), dict) else {}
        node_name = spec.get("nodeName", "")
        if node_name not in flex_nodes:
            continue
        mount_rec = _inspect_collector_log_mount(pod)
        if mount_rec is not None and node_name not in ready_flex_collectors:
            ready_flex_collectors[node_name] = mount_rec

    if not flex_nodes:
        results["adx-mon-flex-mounts"] = {
            "status": "blocked",
            "witnessReachable": False,
            "reason": "no-flex-nodes-observed",
            "delegatedTo": "flex-cilium-live-cluster-check",
        }
    elif set(ready_flex_collectors) != flex_nodes:
        missing = sorted(flex_nodes - set(ready_flex_collectors))
        results["adx-mon-flex-mounts"] = {
            "status": "failed",
            "witnessReachable": False,
            "reason": "adx-mon-collector-missing-or-unready-on-flex:" + ",".join(missing),
            "delegatedTo": "flex-cilium-live-cluster-check",
        }
    else:
        results["adx-mon-flex-mounts"] = {
            "status": "passed",
            "witnessReachable": True,
            "reason": "adx-mon-flex-collector-mounts-verified",
            "delegatedTo": "flex-cilium-live-cluster-check",
            "collectorMounts": {n: ready_flex_collectors[n] for n in sorted(ready_flex_collectors)},
        }

    return results, aks_nodes, flex_nodes


def _wait_probe_pod_ready(target, runner, namespace, pod_name, expected_uid, *, timeout=180, poll_interval=1.0):
    deadline = time.monotonic() + timeout
    while True:
        pod = runner.kubectl_json(target, ["get", "pod", pod_name, "-n", namespace, "-o", "json"])
        meta = pod.get("metadata", {}) if isinstance(pod.get("metadata"), dict) else {}
        if meta.get("uid") != expected_uid:
            raise FlexCiliumError("probe-pod-uid-changed")
        status = pod.get("status", {}) if isinstance(pod.get("status"), dict) else {}
        phase = status.get("phase", "")
        if phase in ("Failed", "Succeeded"):
            raise FlexCiliumError(f"probe-pod-exited:{pod_name}")
        conds = status.get("conditions", []) if isinstance(status.get("conditions"), list) else []
        if any(isinstance(c, dict) and c.get("type") == "Ready" and c.get("status") == "True" for c in conds):
            return pod
        if time.monotonic() >= deadline:
            raise FlexCiliumError(f"probe-pod-readiness-timeout:{pod_name}")
        time.sleep(poll_interval)


def _wait_probe_pvc_bound(target, runner, namespace, pvc_name, expected_uid, *, timeout=120, poll_interval=1.0):
    deadline = time.monotonic() + timeout
    while True:
        pvc = runner.kubectl_json(target, ["get", "pvc", pvc_name, "-n", namespace, "-o", "json"])
        meta = pvc.get("metadata", {}) if isinstance(pvc.get("metadata"), dict) else {}
        if meta.get("uid") != expected_uid:
            raise FlexCiliumError("probe-pvc-uid-changed")
        phase = pvc.get("status", {}).get("phase", "") if isinstance(pvc.get("status"), dict) else ""
        if phase == "Bound":
            return pvc
        if time.monotonic() >= deadline:
            raise FlexCiliumError(f"probe-pvc-bind-timeout:{pvc_name}")
        time.sleep(poll_interval)


def _stage2_probe_uid(obj, kind, name, run, *, namespace=None):
    meta = obj.get("metadata") if isinstance(obj, dict) else None
    labels = meta.get("labels") if isinstance(meta, dict) else None
    if (
        not isinstance(meta, dict)
        or obj.get("kind") != kind
        or meta.get("name") != name
        or meta.get("namespace") != namespace
        or (run is not None and (not isinstance(labels, dict) or labels.get(STAGE2_RUN_LABEL) != run))
    ):
        raise FlexCiliumError("probe-resource-ownership-mismatch")
    if not valid_uid(meta.get("uid")):
        raise FlexCiliumError("probe-resource-uid-missing")
    return meta["uid"]


def _stage2_probe_volume_name(pvc, pre_existing):
    spec = pvc.get("spec")
    name = spec.get("volumeName", "") if isinstance(spec, dict) else ""
    if name != "" and not valid_dns_subdomain(name):
        raise FlexCiliumError("probe-pvc-invalid-bound-pv")
    if name in pre_existing:
        raise FlexCiliumError("probe-pvc-bound-preexisting-pv")
    return name


def _stage2_bound_pv_uid(pv, name, namespace, pvc_uid):
    meta = pv.get("metadata")
    ref = pv["spec"].get("claimRef") if isinstance(pv.get("spec"), dict) else None
    if (
        not isinstance(meta, dict)
        or meta.get("name") != name
        or not valid_uid(meta.get("uid"))
        or not isinstance(ref, dict)
        or ref.get("namespace") != namespace
        or ref.get("name") != "flex-home-probe"
        or ref.get("uid") != pvc_uid
        or not valid_uid(pvc_uid)
    ):
        raise FlexCiliumError("probe-pv-claim-mismatch")
    return meta["uid"]


def _stage2_probe_pvs(target, runner, namespace, pvc_uid, pre_existing):
    doc = runner.kubectl_get_absent_ok(target, ["get", "pv", "-o", "json"])
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        raise FlexCiliumError("probe-pv-inventory-unavailable")
    matches = []
    for pv in doc["items"]:
        if not isinstance(pv, dict) or not isinstance(pv.get("spec"), dict):
            raise FlexCiliumError("probe-pv-inventory-invalid")
        ref = pv["spec"].get("claimRef")
        if not isinstance(ref, dict) or ref.get("namespace") != namespace or ref.get("name") != "flex-home-probe":
            continue
        name = pv["metadata"].get("name") if isinstance(pv.get("metadata"), dict) else None
        if not valid_dns_subdomain(name) or name in pre_existing:
            raise FlexCiliumError("probe-pv-identity-unconfirmed")
        matches.append((name, _stage2_bound_pv_uid(pv, name, namespace, pvc_uid)))
    return matches


def _cleanup_stage2_probe_namespace(target, runner, namespace, uid, run, read_namespace, *, timeout, poll_interval):
    current = read_namespace(namespace)
    kube_system = read_namespace("kube-system")
    cluster_meta = kube_system.get("metadata")
    if not isinstance(cluster_meta, dict) or cluster_meta.get("uid") != target["clusterUID"]:
        raise FlexCiliumError("cluster-uid-mismatch-during-cleanup")
    if current is None:
        return
    if _stage2_probe_uid(current, "Namespace", namespace, run) != uid:
        raise FlexCiliumError("probe-namespace-ownership-mismatch-during-cleanup")
    rv = current["metadata"].get("resourceVersion")
    if not exact_text(rv, 128):
        raise FlexCiliumError("probe-namespace-missing-resource-version")
    runner.probe_delete_namespace_preconditioned(target, namespace, uid, rv)
    deadline = time.monotonic() + timeout
    while True:
        observed = runner.kubectl_get_absent_ok(target, ["get", "namespace", namespace, "-o", "json"])
        if observed is None:
            return
        if _stage2_probe_uid(observed, "Namespace", namespace, run) != uid:
            raise FlexCiliumError("probe-namespace-replaced-during-cleanup")
        if time.monotonic() >= deadline:
            raise FlexCiliumError("probe-namespace-deletion-timeout")
        time.sleep(poll_interval)


def _wait_stage2_pv_reclaimed(target, runner, pv_name, pv_uid, *, timeout, poll_interval):
    deadline = time.monotonic() + timeout
    while True:
        observed = runner.kubectl_get_absent_ok(target, ["get", "pv", pv_name, "-o", "json"])
        if observed is None:
            return
        meta = observed.get("metadata")
        if not isinstance(meta, dict) or meta.get("name") != pv_name or not valid_uid(meta.get("uid")):
            raise FlexCiliumError("probe-pv-identity-unconfirmed")
        if meta["uid"] != pv_uid:
            # Original PV UID is gone; a different PV reused the name.
            return
        if time.monotonic() >= deadline:
            raise FlexCiliumError("probe-pv-reclaim-timeout")
        time.sleep(poll_interval)


def _stage2_probe_pod_manifest(
    namespace,
    run,
    name,
    role,
    image,
    command,
    *,
    runtime_class=None,
    aks_system_pool=False,
    home_fs_group=False,
    inject_sidecar=False,
    ports=None,
    sysctls=None,
    volume_mounts=None,
    volumes=None,
    annotations=None,
):
    """Build a Stage 2 probe Pod reusing sandbox-platform-qualify.py security and resource defaults."""
    container = {
        "name": role,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": command,
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "resources": {
            "requests": {"cpu": "100m", "memory": "128Mi"},
            "limits": {"cpu": "1", "memory": "512Mi"},
        },
    }
    if ports:
        container["ports"] = ports
    if volume_mounts:
        container["volumeMounts"] = volume_mounts

    if home_fs_group:
        # Match CetiRun workload HOME ownership/fsGroup without relaxing non-root controls.
        pod_sc = {
            "runAsNonRoot": True,
            "runAsUser": HOME_POD_UID_GID,
            "runAsGroup": HOME_POD_UID_GID,
            "fsGroup": HOME_POD_UID_GID,
            "fsGroupChangePolicy": "OnRootMismatch",
            "seccompProfile": {"type": "RuntimeDefault"},
        }
    else:
        pod_sc = {"runAsNonRoot": True, "runAsUser": 65532, "runAsGroup": 65532}
    if sysctls:
        pod_sc["sysctls"] = copy.deepcopy(sysctls)

    spec = {
        "automountServiceAccountToken": False,
        "restartPolicy": "Never",
        "securityContext": pod_sc,
        "containers": [container],
    }
    if runtime_class:
        spec["runtimeClassName"] = runtime_class
    if aks_system_pool:
        spec["nodeSelector"] = dict(AKS_SYSTEM_NODE_SELECTOR)
        spec["tolerations"] = copy.deepcopy(AKS_SYSTEM_TOLERATIONS)
    if volumes:
        spec["volumes"] = volumes

    metadata = {
        "name": name,
        "namespace": namespace,
        "labels": {STAGE2_RUN_LABEL: run, "role": role},
    }
    pod_annotations = dict(annotations) if isinstance(annotations, dict) else {}
    if not inject_sidecar:
        pod_annotations["sidecar.istio.io/inject"] = "false"
    if pod_annotations:
        metadata["annotations"] = pod_annotations
    return {"apiVersion": "v1", "kind": "Pod", "metadata": metadata, "spec": spec}


def _stage2_witness_server_script():
    return (
        "import hashlib,http.server,json\n"
        "PAYLOAD=b'X'*131072\n"
        "DIGEST=hashlib.sha256(PAYLOAD).hexdigest()\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        " def do_GET(self):\n"
        "  if self.path=='/payload':\n"
        "   self.send_response(200); self.send_header('X-Payload-SHA256',DIGEST); self.end_headers(); self.wfile.write(PAYLOAD)\n"
        "  else:\n"
        "   body=json.dumps({'ok':True,'path':self.path}).encode()\n"
        "   self.send_response(200); self.end_headers(); self.wfile.write(body)\n"
        " def log_message(self,*a): pass\n"
        "http.server.HTTPServer(('0.0.0.0',8080),H).serve_forever()\n"
    )


def _parse_ipv4_host_port(value):
    if not isinstance(value, str) or ":" not in value or value.strip() != value:
        return None
    host, port_text = value.rsplit(":", 1)
    if parse_ipv4_address(host) is None or not port_text.isdigit():
        return None
    port = int(port_text)
    if port < 1 or port > 65535:
        return None
    return host, port


def _parse_non_special_ipv4_host_port(value):
    parsed = _parse_ipv4_host_port(value)
    if parsed is None:
        return None
    host, port = parsed
    addr = ipaddress.IPv4Address(host)
    if addr.is_multicast or addr.is_unspecified or addr.is_loopback or addr.is_link_local:
        return None
    return host, port


def _ensure_non_endpoint_cidr_witnesses(cidr_hosts, aks, nodes_doc, cilium_cm, kube_dns_svc):
    """Reject any CIDR witness IP that belongs to cluster Pod/Service CIDRs or cluster Node/Service IPs.

    Cilium 1.20.5 excludes Pod and Node identities from CIDR selectors unless policyCIDRMatchMode
    is explicitly changed. CIDR precedence probes therefore require non-endpoint, non-node IPs.
    """
    forbidden_networks = []
    forbidden_ips = set()

    def _add_cidr_values(raw_val):
        if isinstance(raw_val, str):
            parts = [p.strip() for p in re.split(r"[\s,]+", raw_val) if p.strip()]
        elif isinstance(raw_val, list):
            parts = [str(p).strip() for p in raw_val if isinstance(p, str) and p.strip()]
        else:
            parts = []
        for entry in parts:
            net = parse_ipv4_cidr(entry)
            if net is not None:
                forbidden_networks.append(net)

    net_prof = aks.get("networkProfile", {}) if isinstance(aks, dict) and isinstance(aks.get("networkProfile"), dict) else {}
    _add_cidr_values(net_prof.get("podCidr"))
    _add_cidr_values(net_prof.get("podCidrs"))
    _add_cidr_values(net_prof.get("serviceCidr"))
    _add_cidr_values(net_prof.get("serviceCidrs"))

    cm_data = cilium_cm.get("data", {}) if isinstance(cilium_cm, dict) and isinstance(cilium_cm.get("data"), dict) else {}
    _add_cidr_values(cm_data.get("cluster-pool-ipv4-cidr"))
    _add_cidr_values(cm_data.get("ipv4-native-routing-cidr"))

    if isinstance(nodes_doc, dict):
        for node in nodes_doc.get("items", []):
            if not isinstance(node, dict):
                continue
            spec = node.get("spec", {}) if isinstance(node.get("spec"), dict) else {}
            _add_cidr_values(spec.get("podCIDR"))
            _add_cidr_values(spec.get("podCIDRs"))
            status = node.get("status", {}) if isinstance(node.get("status"), dict) else {}
            for addr in status.get("addresses", []):
                if isinstance(addr, dict):
                    ip_obj = parse_ipv4_address(addr.get("address"))
                    if ip_obj is not None:
                        forbidden_ips.add(ip_obj)

    if isinstance(kube_dns_svc, dict):
        dns_spec = kube_dns_svc.get("spec", {}) if isinstance(kube_dns_svc.get("spec"), dict) else {}
        dns_ip = parse_ipv4_address(dns_spec.get("clusterIP"))
        if dns_ip is not None:
            forbidden_ips.add(dns_ip)

    for host in cidr_hosts:
        ip_obj = parse_ipv4_address(host)
        if ip_obj is None or ip_obj in forbidden_ips or any(ip_obj in net for net in forbidden_networks):
            raise FlexCiliumError("cidr-witness-must-be-non-endpoint-ip")


TCP_BLOCKED_OUTCOMES = ("timeout", "policy-rejected")
HTTP_BLOCKED_OUTCOMES = ("timeout", "policy-rejected")


def _normalize_tcp_obs(raw):
    if not isinstance(raw, dict):
        return None
    tr = raw.get("transportReachable")
    outcome = raw.get("outcome")
    if (tr is not None and type(tr) is not bool) or not isinstance(outcome, str) or not outcome:
        return None
    return {"transportReachable": tr, "outcome": outcome}


def _normalize_http_obs(raw):
    if not isinstance(raw, dict):
        return None
    tr = raw.get("transportReachable")
    hr = raw.get("httpResponded")
    outcome = raw.get("outcome")
    if (
        (tr is not None and type(tr) is not bool)
        or type(hr) is not bool
        or not isinstance(outcome, str)
        or not outcome
    ):
        return None
    rec = {"transportReachable": tr, "httpResponded": hr, "outcome": outcome}
    st = raw.get("status")
    if type(st) is int:
        rec["status"] = st
    return rec


def _tcp_connected(obs):
    return obs is not None and obs["transportReachable"] is True and obs["outcome"] == "connected"


def _tcp_blocked(obs):
    return obs is not None and obs["transportReachable"] is False and obs["outcome"] in TCP_BLOCKED_OUTCOMES


def _http_responded(obs, *, require_status=None):
    if (
        obs is None
        or obs["transportReachable"] is not True
        or obs["httpResponded"] is not True
        or obs["outcome"] != "http-response"
    ):
        return False
    st = obs.get("status")
    if type(st) is not int or not (100 <= st <= 599):
        return False
    if require_status is not None and st != require_status:
        return False
    return True


def _http_blocked(obs):
    return (
        obs is not None
        and obs["transportReachable"] is False
        and obs["httpResponded"] is False
        and obs["outcome"] in HTTP_BLOCKED_OUTCOMES
    )


def _is_envoy_tls_handshake_rejection(response_code_details, connection_termination_details):
    combined = f"{response_code_details} {connection_termination_details}".lower()
    return any(marker in combined for marker in MTLS_TLS_REJECTION_MARKERS)


def _parse_istio_envoy_access_log_line(line):
    """Parse one Istio Envoy access log line (default EnvoyTextLogFormat or EnvoyJSONLogFormatIstio)."""
    stripped = line.strip() if isinstance(line, str) else ""
    if not stripped:
        return None
    if stripped.startswith("{"):
        try:
            doc = json.loads(stripped)
        except ValueError:
            return None
        if not isinstance(doc, dict):
            return None
        raw_code = doc.get("response_code")
        if type(raw_code) is int:
            code = raw_code
        elif isinstance(raw_code, str) and raw_code.isdigit():
            code = int(raw_code)
        else:
            return None
        flags = doc.get("response_flags")
        details = doc.get("response_code_details")
        term = doc.get("connection_termination_details")
        local_addr = doc.get("downstream_local_address")
        remote_addr = doc.get("downstream_remote_address")
        if not all(isinstance(v, str) for v in (flags, details, local_addr, remote_addr)):
            return None
        return {
            "responseCode": code,
            "responseFlags": flags,
            "responseCodeDetails": details,
            "connectionTerminationDetails": term if isinstance(term, str) else "-",
            "downstreamLocalAddress": local_addr,
            "downstreamRemoteAddress": remote_addr,
        }
    match = ISTIO_ENVOY_TEXT_ACCESS_LOG_RE.match(stripped)
    if match is None:
        return None
    return {
        "responseCode": int(match.group("response_code")),
        "responseFlags": match.group("response_flags"),
        "responseCodeDetails": match.group("response_code_details"),
        "connectionTerminationDetails": match.group("connection_termination_details"),
        "downstreamLocalAddress": match.group("downstream_local_address"),
        "downstreamRemoteAddress": match.group("downstream_remote_address"),
    }


def _match_mtls_rejection_in_envoy_logs(
    log_text,
    *,
    expected_remote_addr,
    expected_local_addrs,
    logs_available=True,
):
    """Find an istio-proxy access log entry tying STRICT mTLS rejection to this exact request 4-tuple."""
    local_set = {a for a in (expected_local_addrs or ()) if _parse_ipv4_host_port(a) is not None}
    remote_valid = _parse_ipv4_host_port(expected_remote_addr) is not None
    if not logs_available:
        return {
            "enforcingPod": "aks-witness",
            "enforcingContainer": "istio-proxy",
            "logsAvailable": False,
            "matched": False,
            "confirmed": False,
            "reason": "enforcing-endpoint-logs-unavailable",
        }
    if not remote_valid or not local_set:
        return {
            "enforcingPod": "aks-witness",
            "enforcingContainer": "istio-proxy",
            "logsAvailable": True,
            "matched": False,
            "confirmed": False,
            "reason": "plaintext-request-tuple-unavailable",
        }
    for line in (log_text or "").splitlines():
        rec = _parse_istio_envoy_access_log_line(line)
        if rec is None:
            continue
        if rec["downstreamRemoteAddress"] != expected_remote_addr:
            continue
        if rec["downstreamLocalAddress"] not in local_set:
            continue
        if rec["responseCode"] != 0:
            continue
        if rec["responseFlags"] == "NR" and rec["responseCodeDetails"] == "filter_chain_not_found":
            return {
                "enforcingPod": "aks-witness",
                "enforcingContainer": "istio-proxy",
                "logsAvailable": True,
                "matched": True,
                "confirmed": True,
                "reason": "envoy-access-log-filter-chain-not-found",
                "downstreamRemoteAddress": rec["downstreamRemoteAddress"],
                "downstreamLocalAddress": rec["downstreamLocalAddress"],
                "responseCode": 0,
                "responseFlags": rec["responseFlags"],
                "responseCodeDetails": rec["responseCodeDetails"],
                "connectionTerminationDetails": rec["connectionTerminationDetails"],
            }
        if _is_envoy_tls_handshake_rejection(rec["responseCodeDetails"], rec["connectionTerminationDetails"]):
            return {
                "enforcingPod": "aks-witness",
                "enforcingContainer": "istio-proxy",
                "logsAvailable": True,
                "matched": True,
                "confirmed": True,
                "reason": "envoy-access-log-tls-handshake-rejected",
                "downstreamRemoteAddress": rec["downstreamRemoteAddress"],
                "downstreamLocalAddress": rec["downstreamLocalAddress"],
                "responseCode": 0,
                "responseFlags": rec["responseFlags"],
                "responseCodeDetails": rec["responseCodeDetails"],
                "connectionTerminationDetails": rec["connectionTerminationDetails"],
            }
    return {
        "enforcingPod": "aks-witness",
        "enforcingContainer": "istio-proxy",
        "logsAvailable": True,
        "matched": False,
        "confirmed": False,
        "reason": "enforcing-endpoint-log-missing-matching-request-rejection",
    }


def _normalize_mtls_endpoint_confirmation(raw):
    if not isinstance(raw, dict):
        return None
    pod = raw.get("enforcingPod")
    container = raw.get("enforcingContainer")
    logs_ok = raw.get("logsAvailable")
    matched = raw.get("matched")
    confirmed = raw.get("confirmed")
    reason = raw.get("reason")
    if (
        not isinstance(pod, str)
        or not pod
        or not isinstance(container, str)
        or not container
        or type(logs_ok) is not bool
        or type(matched) is not bool
        or type(confirmed) is not bool
        or not isinstance(reason, str)
        or not reason
    ):
        return None
    rec = {
        "enforcingPod": pod,
        "enforcingContainer": container,
        "logsAvailable": logs_ok,
        "matched": matched,
        "confirmed": confirmed,
        "reason": reason,
    }
    for str_key in (
        "downstreamRemoteAddress",
        "downstreamLocalAddress",
        "responseFlags",
        "responseCodeDetails",
        "connectionTerminationDetails",
    ):
        if str_key in raw:
            val = raw.get(str_key)
            if not isinstance(val, str):
                return None
            rec[str_key] = val
    if "responseCode" in raw:
        rc = raw.get("responseCode")
        if type(rc) is not int or rc < 0:
            return None
        rec["responseCode"] = rc
    return rec


def _mtls_endpoint_confirmed(conf, *, expected_remote_addr="", expected_local_addrs=None):
    if conf is None:
        return False
    if (
        conf["enforcingPod"] != "aks-witness"
        or conf["enforcingContainer"] != "istio-proxy"
        or conf["logsAvailable"] is not True
        or conf["matched"] is not True
        or conf["confirmed"] is not True
        or conf["reason"] not in MTLS_ENVOY_CONFIRMATION_REASONS
        or conf.get("responseCode") != 0
    ):
        return False
    remote_addr = conf.get("downstreamRemoteAddress", "")
    local_addr = conf.get("downstreamLocalAddress", "")
    if _parse_ipv4_host_port(remote_addr) is None or _parse_ipv4_host_port(local_addr) is None:
        return False
    if expected_remote_addr and remote_addr != expected_remote_addr:
        return False
    if expected_local_addrs is not None:
        allowed_locals = {a for a in expected_local_addrs if _parse_ipv4_host_port(a) is not None}
        if not allowed_locals or local_addr not in allowed_locals:
            return False
    flags = conf.get("responseFlags", "")
    details = conf.get("responseCodeDetails", "")
    term = conf.get("connectionTerminationDetails", "")
    if conf["reason"] == "envoy-access-log-filter-chain-not-found":
        return flags == "NR" and details == "filter_chain_not_found"
    return _is_envoy_tls_handshake_rejection(details, term)


def _normalize_mtls_plaintext_obs(raw):
    if not isinstance(raw, dict):
        return None
    dns_ok = raw.get("dnsResolved")
    resolved_ip = raw.get("resolvedIP")
    conn_ok = raw.get("transportConnected")
    http_ok = raw.get("httpResponded")
    mesh_rej = raw.get("meshRejected")
    outcome = raw.get("outcome")
    if (
        type(dns_ok) is not bool
        or not isinstance(resolved_ip, str)
        or type(conn_ok) is not bool
        or type(http_ok) is not bool
        or type(mesh_rej) is not bool
        or not isinstance(outcome, str)
        or not outcome
    ):
        return None
    if resolved_ip and parse_ipv4_address(resolved_ip) is None:
        return None
    rec = {
        "dnsResolved": dns_ok,
        "resolvedIP": resolved_ip,
        "transportConnected": conn_ok,
        "httpResponded": http_ok,
        "meshRejected": mesh_rej,
        "outcome": outcome,
    }
    if "sourceIP" in raw:
        sip = raw.get("sourceIP")
        if not isinstance(sip, str) or (sip and parse_ipv4_address(sip) is None):
            return None
        rec["sourceIP"] = sip
    if "sourcePort" in raw:
        sport = raw.get("sourcePort")
        if sport is not None and (type(sport) is not int or not (1 <= sport <= 65535)):
            return None
        if sport is not None:
            rec["sourcePort"] = sport
    st = raw.get("status")
    if type(st) is int:
        rec["status"] = st
    return rec


def _mtls_plaintext_closed_without_http(obs, *, expected_ip="", expected_source_ip=""):
    if obs is None:
        return False
    src_ip = obs.get("sourceIP", "")
    src_port = obs.get("sourcePort")
    if (
        obs["dnsResolved"] is not True
        or not obs["resolvedIP"]
        or parse_ipv4_address(obs["resolvedIP"]) is None
        or not src_ip
        or parse_ipv4_address(src_ip) is None
        or type(src_port) is not int
        or not (1 <= src_port <= 65535)
        or obs["transportConnected"] is not True
        or obs["httpResponded"] is not False
        or obs["outcome"] not in MTLS_PLAINTEXT_REJECTION_OUTCOMES
    ):
        return False
    if expected_ip and obs["resolvedIP"] != expected_ip:
        return False
    if expected_source_ip and src_ip != expected_source_ip:
        return False
    return True


def _mtls_rejection_confirmed(
    obs,
    endpoint_conf,
    *,
    expected_ip="",
    expected_source_ip="",
    expected_local_addrs=None,
):
    """Require BOTH client-side post-connect non-HTTP close/reset/alert AND exact-request enforcing log proof."""
    if not _mtls_plaintext_closed_without_http(
        obs, expected_ip=expected_ip, expected_source_ip=expected_source_ip
    ):
        return False
    expected_remote = f"{obs['sourceIP']}:{obs['sourcePort']}"
    return _mtls_endpoint_confirmed(
        endpoint_conf,
        expected_remote_addr=expected_remote,
        expected_local_addrs=expected_local_addrs,
    )


def _extract_verified_dns_peer(kube_dns_svc):
    """Extract the selector-bound DNS peer identity from a live Service object."""
    if not isinstance(kube_dns_svc, dict) or not kube_dns_svc:
        return None, "kube-dns-service-unavailable"
    meta = kube_dns_svc.get("metadata") if isinstance(kube_dns_svc.get("metadata"), dict) else {}
    if meta.get("deletionTimestamp"):
        return None, "kube-dns-service-terminating"
    spec = kube_dns_svc.get("spec") if isinstance(kube_dns_svc.get("spec"), dict) else {}
    name = meta.get("name", "")
    ns = meta.get("namespace", "")
    uid = meta.get("uid", "")
    if not valid_dns_subdomain(name) or not valid_dns_label(ns):
        return None, "kube-dns-service-identity-invalid"
    if not valid_uid(uid):
        return None, "kube-dns-service-uid-missing"
    cluster_ip = spec.get("clusterIP", "")
    if parse_ipv4_address(cluster_ip) is None:
        return None, "kube-dns-cluster-ip-unavailable"
    raw_cluster_ips = spec.get("clusterIPs")
    if isinstance(raw_cluster_ips, list):
        ipv4_ips = sorted({
            str(ipaddress.ip_address(ip))
            for ip in raw_cluster_ips
            if parse_ipv4_address(ip) is not None
        })
        if ipv4_ips and ipv4_ips != [str(ipaddress.ip_address(cluster_ip))]:
            return None, "kube-dns-cluster-ips-ambiguous"
    selector = spec.get("selector")
    if not isinstance(selector, dict) or len(selector) == 0:
        return None, "kube-dns-service-selector-missing"
    clean_selector = {}
    for key, value in sorted(selector.items()):
        if not _valid_qualified_label_key(key) or not isinstance(value, str) or (value != "" and not valid_uid(value)):
            return None, "kube-dns-service-selector-invalid"
        clean_selector[key] = value
    return (
        {
            "name": name,
            "namespace": ns,
            "uid": uid,
            "ips": [str(ipaddress.ip_address(cluster_ip))],
            "podSelector": clean_selector,
        },
        "ok",
    )


def _validate_verified_dns_peer(raw_peer):
    """Validate a recorded selector-bound DNS peer in a governance report."""
    if not isinstance(raw_peer, dict):
        return None
    if set(raw_peer) != {"name", "namespace", "uid", "ips", "podSelector"}:
        return None
    name = raw_peer.get("name")
    ns = raw_peer.get("namespace")
    uid = raw_peer.get("uid")
    ips = raw_peer.get("ips")
    selector = raw_peer.get("podSelector")
    if not valid_dns_subdomain(name) or not valid_dns_label(ns) or not valid_uid(uid):
        return None
    if not isinstance(ips, list) or len(ips) == 0:
        return None
    norm_ips = []
    for raw_ip in ips:
        if parse_ipv4_address(raw_ip) is None:
            return None
        norm_ips.append(str(ipaddress.ip_address(raw_ip)))
    if len(set(norm_ips)) != len(norm_ips):
        return None
    if not isinstance(selector, dict) or len(selector) == 0:
        return None
    clean_selector = {}
    for key, value in sorted(selector.items()):
        if not _valid_qualified_label_key(key) or not isinstance(value, str) or (value != "" and not valid_uid(value)):
            return None
        clean_selector[key] = value
    return {
        "name": name,
        "namespace": ns,
        "uid": uid,
        "ips": sorted(norm_ips),
        "podSelector": clean_selector,
    }


def _canonical_dns_peer(peer):
    raw_ips = peer.get("ips")
    if not isinstance(raw_ips, list):
        ips_tuple = ()
    else:
        ips_tuple = tuple(sorted({
            str(ipaddress.ip_address(ip)) if parse_ipv4_address(ip) is not None else f"<invalid:{ip}>"
            for ip in raw_ips
        }))
    raw_sel = peer.get("podSelector")
    sel_tuple = tuple(sorted(raw_sel.items())) if isinstance(raw_sel, dict) else ()
    return (
        peer.get("name", ""),
        peer.get("namespace", ""),
        peer.get("uid", ""),
        ips_tuple,
        sel_tuple,
    )


def _resolve_kube_dns_backend_ports(target, runner, kube_dns_svc):
    """Resolve the effective UDP and TCP backend targetPorts behind kube-system/kube-dns:53.

    Matches Kubernetes Service->Endpoints semantics: Endpoints port names come from the
    Service port `name` (not `targetPort`), and any Pod fallback is restricted strictly to
    Pods actually serving this Service (via ready Endpoints targetRefs and/or Service selector).
    """
    spec = kube_dns_svc.get("spec") if isinstance(kube_dns_svc, dict) else None
    raw_ports = spec.get("ports") if isinstance(spec, dict) else None
    if not isinstance(raw_ports, list) or len(raw_ports) == 0:
        return None, None, "coredns-service-port-53-missing"

    by_proto = {}
    for entry in raw_ports:
        if not isinstance(entry, dict) or entry.get("port") != 53:
            continue
        proto = str(entry.get("protocol") or "TCP").upper()
        if proto not in ("UDP", "TCP"):
            continue
        if proto in by_proto:
            return None, None, f"coredns-service-duplicate-port-53:{proto.lower()}"
        raw_name = entry.get("name")
        svc_port_name = raw_name.strip() if isinstance(raw_name, str) else ""
        by_proto[proto] = {
            "servicePortName": svc_port_name,
            "targetPort": entry.get("targetPort"),
        }

    if "UDP" not in by_proto or "TCP" not in by_proto:
        return None, None, "coredns-service-port-53-missing"

    svc_selector = spec.get("selector") if isinstance(spec.get("selector"), dict) else {}
    valid_selector = (
        len(svc_selector) > 0
        and all(isinstance(k, str) and k and isinstance(v, str) for k, v in svc_selector.items())
    )

    endpoints_doc = None
    pods_doc = None

    def _get_endpoints_doc():
        nonlocal endpoints_doc
        if endpoints_doc is None:
            endpoints_doc = (
                runner.kubectl_get_absent_ok(
                    target, ["get", "endpoints", "kube-dns", "-n", "kube-system", "-o", "json"]
                )
                or {}
            )
        return endpoints_doc

    def _active_endpoint_subsets(doc):
        subsets = doc.get("subsets") if isinstance(doc, dict) else None
        if not isinstance(subsets, list):
            return []
        active = []
        for subset in subsets:
            if not isinstance(subset, dict):
                continue
            addrs = subset.get("addresses")
            not_ready = subset.get("notReadyAddresses")
            if addrs is not None:
                if not isinstance(addrs, list) or len(addrs) == 0:
                    continue
            elif isinstance(not_ready, list) and len(not_ready) > 0:
                continue
            active.append(subset)
        return active

    def _serving_pod_refs_from_endpoints(doc):
        refs = {}
        for subset in _active_endpoint_subsets(doc):
            addrs = subset.get("addresses")
            if not isinstance(addrs, list):
                continue
            for addr in addrs:
                if not isinstance(addr, dict):
                    continue
                tref = addr.get("targetRef")
                if not isinstance(tref, dict) or tref.get("kind") != "Pod":
                    continue
                ns = tref.get("namespace") or "kube-system"
                pname = tref.get("name")
                if ns == "kube-system" and isinstance(pname, str) and pname:
                    refs[pname] = str(tref.get("uid") or "")
        return refs

    def _pod_serves_service(pod, ep_refs):
        if not isinstance(pod, dict):
            return False
        meta = pod.get("metadata") if isinstance(pod.get("metadata"), dict) else {}
        if meta.get("deletionTimestamp"):
            return False
        pname = meta.get("name", "")
        if not isinstance(pname, str) or not pname:
            return False
        if ep_refs:
            if pname not in ep_refs:
                return False
            ref_uid = ep_refs[pname]
            pod_uid = meta.get("uid", "")
            if ref_uid and pod_uid and pod_uid != ref_uid:
                return False
        if valid_selector:
            labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
            if any(labels.get(k) != v for k, v in svc_selector.items()):
                return False
        elif not ep_refs:
            return False
        status = pod.get("status") if isinstance(pod.get("status"), dict) else {}
        if status.get("phase") in ("Failed", "Succeeded"):
            return False
        conds = status.get("conditions")
        if not isinstance(conds, list) or not any(
            isinstance(c, dict) and c.get("type") == "Ready" and c.get("status") == "True"
            for c in conds
        ):
            return False
        return True

    def _resolve_named_port(svc_port_name, target_port_name, proto):
        nonlocal pods_doc
        ep_doc = _get_endpoints_doc()
        ep_ports = set()
        for subset in _active_endpoint_subsets(ep_doc):
            ports_list = subset.get("ports")
            if not isinstance(ports_list, list):
                continue
            for p in ports_list:
                if not isinstance(p, dict):
                    continue
                p_proto = str(p.get("protocol") or "TCP").upper()
                p_name = p.get("name").strip() if isinstance(p.get("name"), str) else ""
                p_num = p.get("port")
                # Kubernetes names each EndpointPort after the Service port `name` (not `targetPort`).
                if p_name == svc_port_name and p_proto == proto and type(p_num) is int and 1 <= p_num <= 65535:
                    ep_ports.add(p_num)
        if len(ep_ports) == 1:
            return next(iter(ep_ports)), ""
        if len(ep_ports) > 1:
            return None, f"coredns-backend-port-ambiguous:{proto.lower()}"

        # Fallback: inspect ONLY Pods actually serving this Service (ready Endpoint targetRefs
        # and/or Service spec.selector) so unselected standby Pods cannot cause false ambiguity.
        ep_refs = _serving_pod_refs_from_endpoints(ep_doc)
        if not ep_refs and not valid_selector:
            return None, f"coredns-named-target-port-unresolved:{proto.lower()}:{target_port_name}"
        if pods_doc is None:
            if valid_selector:
                sel_expr = ",".join(f"{k}={v}" for k, v in sorted(svc_selector.items()))
                pods_doc = (
                    runner.kubectl_get_absent_ok(
                        target, ["get", "pods", "-n", "kube-system", "-l", sel_expr, "-o", "json"]
                    )
                    or {}
                )
            else:
                pod_items = []
                for pname in sorted(ep_refs):
                    p_obj = runner.kubectl_get_absent_ok(
                        target, ["get", "pod", pname, "-n", "kube-system", "-o", "json"]
                    )
                    if isinstance(p_obj, dict):
                        pod_items.append(p_obj)
                pods_doc = {"items": pod_items}
        pod_ports = set()
        items = pods_doc.get("items") if isinstance(pods_doc, dict) else None
        if isinstance(items, list):
            for pod in items:
                if not _pod_serves_service(pod, ep_refs):
                    continue
                p_spec = pod.get("spec") if isinstance(pod.get("spec"), dict) else {}
                for cont in p_spec.get("containers") or []:
                    if not isinstance(cont, dict):
                        continue
                    for p in cont.get("ports") or []:
                        if not isinstance(p, dict):
                            continue
                        p_proto = str(p.get("protocol") or "TCP").upper()
                        p_num = p.get("containerPort")
                        if p.get("name") == target_port_name and p_proto == proto and type(p_num) is int and 1 <= p_num <= 65535:
                            pod_ports.add(p_num)
        if len(pod_ports) == 1:
            return next(iter(pod_ports)), ""
        if len(pod_ports) > 1:
            return None, f"coredns-backend-port-ambiguous:{proto.lower()}"
        return None, f"coredns-named-target-port-unresolved:{proto.lower()}:{target_port_name}"

    resolved = {}
    for proto in ("UDP", "TCP"):
        info = by_proto[proto]
        raw_tp = info["targetPort"]
        if raw_tp is None:
            resolved[proto] = 53
        elif type(raw_tp) is int and 1 <= raw_tp <= 65535:
            resolved[proto] = raw_tp
        elif isinstance(raw_tp, str) and raw_tp.strip():
            stripped = raw_tp.strip()
            if stripped.isdigit() and 1 <= int(stripped) <= 65535:
                resolved[proto] = int(stripped)
            else:
                port_num, err = _resolve_named_port(info["servicePortName"], stripped, proto)
                if port_num is None:
                    return None, None, err
                resolved[proto] = port_num
        else:
            return None, None, f"coredns-invalid-target-port:{proto.lower()}"

    return resolved["UDP"], resolved["TCP"], "ok"


def _stage2_non_coredns_dns_server_script(udp_port, tcp_port):
    """Minimal non-root UDP+TCP DNS responder bound to the exact effective CoreDNS backend ports."""
    return (
        "import socket,struct,threading\n"
        f"UDP_PORT={int(udp_port)}; TCP_PORT={int(tcp_port)}\n"
        "def reply(q):\n"
        " if len(q)<12: return b''\n"
        " tid=q[:2]; idx=12\n"
        " while idx<len(q) and q[idx]!=0: idx+=q[idx]+1\n"
        " qend=min(len(q),idx+5); question=q[12:qend]\n"
        " hdr=tid+struct.pack('!HHHHH',0x8180,1,1,0,0)\n"
        " ans=struct.pack('!HHHLH',0xC00C,1,1,60,4)+socket.inet_aton('192.0.2.53')\n"
        " return hdr+question+ans\n"
        "def udp():\n"
        " s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.bind(('0.0.0.0',UDP_PORT))\n"
        " while True:\n"
        "  data,addr=s.recvfrom(4096); r=reply(data)\n"
        "  if r: s.sendto(r,addr)\n"
        "def tcp():\n"
        " s=socket.socket(socket.AF_INET,socket.SOCK_STREAM); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
        " s.bind(('0.0.0.0',TCP_PORT)); s.listen(16)\n"
        " while True:\n"
        "  c,_=s.accept()\n"
        "  try:\n"
        "   raw_len=c.recv(2)\n"
        "   if len(raw_len)==2:\n"
        "    n=struct.unpack('!H',raw_len)[0]; data=c.recv(n); r=reply(data)\n"
        "    if r: c.sendall(struct.pack('!H',len(r))+r)\n"
        "  finally: c.close()\n"
        "threading.Thread(target=udp,daemon=True).start(); tcp()\n"
    )


def _stage2_flex_probe_script(aks_plain_ip, strict_service_host, kata_ip):
    return (
        "import hashlib,json,os,urllib.error,urllib.request\n"
        f"aks_plain_ip={aks_plain_ip!r}; strict_svc={strict_service_host!r}; kata_ip={kata_ip!r}\n"
        "def get(url,timeout=5):\n"
        " with urllib.request.urlopen(url,timeout=timeout) as r: return r.status,r.read(),r.headers\n"
        "out={}\n"
        "try:\n"
        " m='/mnt/home/.flex-probe-marker'\n"
        " open(m,'w').write('ok'); ok=open(m).read()=='ok'; os.unlink(m)\n"
        " out['nfsMountRW']=ok\n"
        "except Exception: out['nfsMountRW']=False\n"
        "try:\n"
        " st,_,_=get(f'http://{strict_svc}:8080/health')\n"
        " out['serviceClusterIP']={'transportReachable':True,'httpResponded':True,'status':int(st),'outcome':'http-response'}\n"
        " out['serviceClusterIPReachable']=(st==200)\n"
        "except urllib.error.HTTPError as e:\n"
        " out['serviceClusterIP']={'transportReachable':True,'httpResponded':True,'status':int(e.code),'outcome':'http-response'}\n"
        " out['serviceClusterIPReachable']=False\n"
        "except Exception as exc:\n"
        " out['serviceClusterIP']={'transportReachable':False,'httpResponded':False,'outcome':'error:'+type(exc).__name__}\n"
        " out['serviceClusterIPReachable']=False\n"
        "try:\n"
        " st,data,hdrs=get(f'http://{aks_plain_ip}:8080/payload',timeout=15)\n"
        " out['largePayloadOK']=(st==200 and len(data)>=131072 and hashlib.sha256(data).hexdigest()==hdrs.get('X-Payload-SHA256'))\n"
        "except Exception: out['largePayloadOK']=False\n"
        "if kata_ip:\n"
        " try:\n"
        "  st,_,_=get(f'http://{kata_ip}:8080/health'); out['kataReachable']=(st==200)\n"
        " except Exception: out['kataReachable']=False\n"
        "print(json.dumps(out))\n"
    )


def _stage2_kata_origin_probe_script(plain_service_host):
    return (
        "import json,socket,urllib.request\n"
        f"svc={plain_service_host!r}\n"
        "out={'kataDnsResolved':False,'kataServiceReachable':False}\n"
        "try:\n"
        " socket.getaddrinfo(svc,8080); out['kataDnsResolved']=True\n"
        "except Exception: pass\n"
        "try:\n"
        " with urllib.request.urlopen(f'http://{svc}:8080/health',timeout=5) as r:\n"
        "  out['kataServiceReachable']=(r.status==200)\n"
        "except Exception: pass\n"
        "print(json.dumps(out))\n"
    )


def _stage2_dns_query_helpers_src():
    return (
        "def _dns_packet(name):\n"
        " q=b''.join(bytes([len(p)])+p.encode('ascii') for p in name.strip('.').split('.'))+b'\\x00'\n"
        " return struct.pack('!HHHHHH',0x1234,0x0100,1,0,0,0)+q+struct.pack('!HH',1,1)\n"
        "def _recv_exact(sock,count):\n"
        " buf=bytearray()\n"
        " while len(buf)<count:\n"
        "  chunk=sock.recv(count-len(buf))\n"
        "  if not chunk: break\n"
        "  buf.extend(chunk)\n"
        " return bytes(buf)\n"
        "def _valid_dns_answer(resp):\n"
        " return len(resp)>=12 and resp[:2]==b'\\x12\\x34' and (resp[3]&0x0F)==0 and struct.unpack('!H',resp[6:8])[0]>=1\n"
        "def dns_udp_probe(server,name,timeout=3,port=53):\n"
        " pkt=_dns_packet(name); s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.settimeout(timeout)\n"
        " try:\n"
        "  s.sendto(pkt,(server,port)); resp,_=s.recvfrom(4096)\n"
        "  valid=_valid_dns_answer(resp)\n"
        "  return {'transportReachable':True,'validAnswer':bool(valid),'outcome':'valid-answer' if valid else 'dns-error-or-invalid-reply'}\n"
        " except (socket.timeout,TimeoutError):\n"
        "  return {'transportReachable':False,'validAnswer':False,'outcome':'timeout'}\n"
        " except PermissionError:\n"
        "  return {'transportReachable':False,'validAnswer':False,'outcome':'policy-rejected'}\n"
        " except Exception as exc:\n"
        "  return {'transportReachable':None,'validAnswer':False,'outcome':'inconclusive:'+type(exc).__name__}\n"
        " finally: s.close()\n"
        "def dns_tcp_probe(server,name,timeout=3,port=53):\n"
        " pkt=_dns_packet(name); s=socket.socket(socket.AF_INET,socket.SOCK_STREAM); s.settimeout(timeout)\n"
        " connected=False\n"
        " try:\n"
        "  s.connect((server,port)); connected=True\n"
        "  s.sendall(struct.pack('!H',len(pkt))+pkt)\n"
        "  raw_len=_recv_exact(s,2)\n"
        "  if len(raw_len)<2: return {'transportReachable':True,'validAnswer':False,'outcome':'short-reply'}\n"
        "  n=struct.unpack('!H',raw_len)[0]; resp=_recv_exact(s,n)\n"
        "  if len(resp)<n: return {'transportReachable':True,'validAnswer':False,'outcome':'short-reply'}\n"
        "  valid=_valid_dns_answer(resp)\n"
        "  return {'transportReachable':True,'validAnswer':bool(valid),'outcome':'valid-answer' if valid else 'dns-error-or-invalid-reply'}\n"
        " except (socket.timeout,TimeoutError):\n"
        "  if connected: return {'transportReachable':True,'validAnswer':False,'outcome':'reply-timeout'}\n"
        "  return {'transportReachable':False,'validAnswer':False,'outcome':'timeout'}\n"
        " except PermissionError:\n"
        "  if connected: return {'transportReachable':True,'validAnswer':False,'outcome':'reply-error'}\n"
        "  return {'transportReachable':False,'validAnswer':False,'outcome':'policy-rejected'}\n"
        " except Exception as exc:\n"
        "  if connected: return {'transportReachable':True,'validAnswer':False,'outcome':'reply-error:'+type(exc).__name__}\n"
        "  return {'transportReachable':None,'validAnswer':False,'outcome':'inconclusive:'+type(exc).__name__}\n"
        " finally: s.close()\n"
        "def tcp_probe(host,port,timeout=3):\n"
        " s=socket.socket(socket.AF_INET,socket.SOCK_STREAM); s.settimeout(timeout)\n"
        " try:\n"
        "  s.connect((host,port))\n"
        "  return {'transportReachable':True,'outcome':'connected'}\n"
        " except (socket.timeout,TimeoutError):\n"
        "  return {'transportReachable':False,'outcome':'timeout'}\n"
        " except PermissionError:\n"
        "  return {'transportReachable':False,'outcome':'policy-rejected'}\n"
        " except ConnectionRefusedError:\n"
        "  return {'transportReachable':None,'outcome':'connection-refused'}\n"
        " except ConnectionResetError:\n"
        "  return {'transportReachable':None,'outcome':'connection-reset'}\n"
        " except Exception as exc:\n"
        "  return {'transportReachable':None,'outcome':'inconclusive:'+type(exc).__name__}\n"
        " finally: s.close()\n"
        "def http_probe(url,headers=None,timeout=2):\n"
        " p=urllib.parse.urlsplit(url)\n"
        " host=p.hostname; port=p.port or (443 if p.scheme=='https' else 80)\n"
        " path=(p.path or '/')+(('?'+p.query) if p.query else '')\n"
        " conn=http.client.HTTPConnection(host,port,timeout=timeout)\n"
        " connected=False\n"
        " try:\n"
        "  conn.connect(); connected=True\n"
        "  conn.request('GET',path,headers=headers or {})\n"
        "  resp=conn.getresponse()\n"
        "  return {'transportReachable':True,'httpResponded':True,'status':int(resp.status),'outcome':'http-response'}\n"
        " except (socket.timeout,TimeoutError):\n"
        "  if connected: return {'transportReachable':True,'httpResponded':False,'outcome':'response-timeout'}\n"
        "  return {'transportReachable':False,'httpResponded':False,'outcome':'timeout'}\n"
        " except PermissionError:\n"
        "  if connected: return {'transportReachable':True,'httpResponded':False,'outcome':'response-error:PermissionError'}\n"
        "  return {'transportReachable':False,'httpResponded':False,'outcome':'policy-rejected'}\n"
        " except ConnectionRefusedError:\n"
        "  return {'transportReachable':None,'httpResponded':False,'outcome':'connection-refused'}\n"
        " except (http.client.RemoteDisconnected,http.client.BadStatusLine,ConnectionResetError,BrokenPipeError,EOFError):\n"
        "  if connected: return {'transportReachable':True,'httpResponded':False,'outcome':'closed-before-headers'}\n"
        "  return {'transportReachable':None,'httpResponded':False,'outcome':'connection-reset'}\n"
        " except Exception as exc:\n"
        "  if connected: return {'transportReachable':True,'httpResponded':False,'outcome':'response-error:'+type(exc).__name__}\n"
        "  return {'transportReachable':None,'httpResponded':False,'outcome':'inconclusive:'+type(exc).__name__}\n"
        " finally: conn.close()\n"
        "def mtls_plaintext_probe(host,port=8080,path='/health',timeout=5,expected_ip=''):\n"
        " try:\n"
        "  addrs=socket.getaddrinfo(host,port,socket.AF_INET,socket.SOCK_STREAM)\n"
        " except Exception:\n"
        "  return {'dnsResolved':False,'resolvedIP':'','transportConnected':False,'httpResponded':False,'meshRejected':False,'outcome':'dns-lookup-failed'}\n"
        " ips=[]\n"
        " for a in addrs:\n"
        "  ip=a[4][0]\n"
        "  if ip not in ips: ips.append(ip)\n"
        " if not ips:\n"
        "  return {'dnsResolved':False,'resolvedIP':'','transportConnected':False,'httpResponded':False,'meshRejected':False,'outcome':'dns-lookup-failed'}\n"
        " resolved_ip=expected_ip if (expected_ip and expected_ip in ips) else ips[0]\n"
        " if expected_ip and resolved_ip!=expected_ip:\n"
        "  return {'dnsResolved':True,'resolvedIP':resolved_ip,'transportConnected':False,'httpResponded':False,'meshRejected':False,'outcome':'dns-ip-mismatch'}\n"
        " s=socket.socket(socket.AF_INET,socket.SOCK_STREAM); s.settimeout(timeout)\n"
        " connected=False; buf=bytearray(); src_ip=''; src_port=None\n"
        " def _rec(tc,hr,outc,st=None):\n"
        "  r={'dnsResolved':True,'resolvedIP':resolved_ip,'transportConnected':tc,'httpResponded':hr,'meshRejected':False,'outcome':outc}\n"
        "  if src_ip: r['sourceIP']=src_ip\n"
        "  if src_port is not None: r['sourcePort']=src_port\n"
        "  if st is not None: r['status']=st\n"
        "  return r\n"
        " try:\n"
        "  s.connect((resolved_ip,port)); connected=True\n"
        "  try:\n"
        "   lip,lport=s.getsockname(); src_ip=str(lip); src_port=int(lport)\n"
        "  except Exception: pass\n"
        "  req=f'GET {path} HTTP/1.1\\r\\nHost: {host}:{port}\\r\\nConnection: close\\r\\n\\r\\n'.encode('ascii')\n"
        "  s.sendall(req)\n"
        "  while len(buf)<1024:\n"
        "   part=s.recv(1024-len(buf))\n"
        "   if not part: break\n"
        "   buf.extend(part)\n"
        "   if (len(buf)>=2 and buf[0]==0x15 and buf[1]==0x03) or b'\\r\\n' in buf or b'\\n' in buf: break\n"
        " except (socket.timeout,TimeoutError):\n"
        "  if connected: return _rec(True,False,'response-timeout')\n"
        "  return _rec(False,False,'connect-timeout')\n"
        " except PermissionError:\n"
        "  if connected: return _rec(True,False,'recv-error:PermissionError')\n"
        "  return _rec(False,False,'policy-rejected')\n"
        " except ConnectionRefusedError:\n"
        "  return _rec(False,False,'connection-refused')\n"
        " except (ConnectionResetError,BrokenPipeError):\n"
        "  if connected and len(buf)==0: return _rec(True,False,'connection-reset-after-plaintext')\n"
        "  if connected and (buf.startswith(b'HTTP/') or (len(buf)>=2 and buf[0]==0x15 and buf[1]==0x03)): pass\n"
        "  elif connected: return _rec(True,False,'unexpected-reply')\n"
        "  else: return _rec(False,False,'connect-reset')\n"
        " except Exception as exc:\n"
        "  if connected: return _rec(True,False,'recv-error:'+type(exc).__name__)\n"
        "  return _rec(False,False,'connect-error:'+type(exc).__name__)\n"
        " finally: s.close()\n"
        " if len(buf)==0: return _rec(True,False,'closed-after-plaintext')\n"
        " if len(buf)>=2 and buf[0]==0x15 and buf[1]==0x03: return _rec(True,False,'tls-alert')\n"
        " if buf.startswith(b'HTTP/'):\n"
        "  parts=bytes(buf).split(b'\\n',1)[0].strip().split(b' ',2)\n"
        "  st=int(parts[1]) if len(parts)>=2 and parts[1].isdigit() and len(parts[1])==3 else None\n"
        "  return _rec(True,True,'http-response',st)\n"
        " return _rec(True,False,'unexpected-reply')\n"
    )


def _stage2_plaintext_control_script(
    strict_service_host,
    aks_plain_ip,
    non_coredns_ip,
    flex_host_ip,
    aks_host_ip,
    mgmt_host,
    mgmt_port,
    *,
    strict_service_ip="",
    cidr_restricted_host="",
    cidr_restricted_port=0,
    cidr_outside_host="",
    cidr_outside_port=0,
    site_type="azure",
    meta_host="",
    meta_port=0,
):
    return (
        "import http.client,json,socket,struct,urllib.error,urllib.parse,urllib.request\n"
        + _stage2_dns_query_helpers_src()
        + f"strict_svc={strict_service_host!r}; strict_svc_ip={strict_service_ip!r}; aks_plain_ip={aks_plain_ip!r}; "
        f"cidr_restricted_host={cidr_restricted_host!r}; cidr_restricted_port={int(cidr_restricted_port or 0)!r}; "
        f"cidr_outside_host={cidr_outside_host!r}; cidr_outside_port={int(cidr_outside_port or 0)!r}; "
        f"non_coredns_ip={non_coredns_ip!r}; flex_host_ip={flex_host_ip!r}; aks_host_ip={aks_host_ip!r}; "
        f"mgmt_host={mgmt_host!r}; mgmt_port={int(mgmt_port or 0)!r}; site_type={site_type!r}; "
        f"meta_host={meta_host!r}; meta_port={int(meta_port or 0)!r}\n"
        "out={}\n"
        "mtls_p=mtls_plaintext_probe(strict_svc,8080,'/health',timeout=5,expected_ip=strict_svc_ip)\n"
        "out['plaintextMtls']=mtls_p\n"
        "out['plaintextClosedWithoutHttp']=bool(mtls_p['dnsResolved'] is True and mtls_p['transportConnected'] is True and mtls_p['httpResponded'] is False and mtls_p['outcome'] in ('connection-reset-after-plaintext','closed-after-plaintext','tls-alert'))\n"
        "ct_d=http_probe(f'http://{aks_plain_ip}:8080/health',timeout=3)\n"
        "out['crossTunnelDenied']=ct_d\n"
        "out['crossTunnelDeniedBlocked']=bool(ct_d['transportReachable'] is False and ct_d['httpResponded'] is False and ct_d['outcome'] in ('timeout','policy-rejected'))\n"
        "if cidr_restricted_host and cidr_restricted_port:\n"
        " cr_w=tcp_probe(cidr_restricted_host,cidr_restricted_port,timeout=3)\n"
        " out['cidrRestrictedWitness']=cr_w\n"
        " out['cidrRestrictedWitnessReachable']=bool(cr_w['transportReachable'] is True and cr_w['outcome']=='connected')\n"
        "if cidr_outside_host and cidr_outside_port:\n"
        " co_w=tcp_probe(cidr_outside_host,cidr_outside_port,timeout=3)\n"
        " out['cidrOutsideWitness']=co_w\n"
        " out['cidrOutsideWitnessReachable']=bool(co_w['transportReachable'] is True and co_w['outcome']=='connected')\n"
        "if non_coredns_ip:\n"
        " u=dns_udp_probe(non_coredns_ip,strict_svc); t=dns_tcp_probe(non_coredns_ip,strict_svc)\n"
        " out['nonCoreDnsUdp']=u; out['nonCoreDnsTcp']=t\n"
        " out['nonCoreDnsUdpReachable']=bool(u['transportReachable'] is True and u['validAnswer'] is True)\n"
        " out['nonCoreDnsTcpReachable']=bool(t['transportReachable'] is True and t['validAnswer'] is True)\n"
        "if flex_host_ip:\n"
        " lh_w=tcp_probe(flex_host_ip,10250)\n"
        " out['localHostWitness']=lh_w\n"
        " out['localHostWitnessReachable']=bool(lh_w['transportReachable'] is True and lh_w['outcome']=='connected')\n"
        "if aks_host_ip:\n"
        " rn_w=tcp_probe(aks_host_ip,10250)\n"
        " out['remoteNodeWitness']=rn_w\n"
        " out['remoteNodeWitnessReachable']=bool(rn_w['transportReachable'] is True and rn_w['outcome']=='connected')\n"
        "if site_type=='azure':\n"
        " im_w=http_probe('http://169.254.169.254/metadata/instance?api-version=2021-02-01',{'Metadata':'true'},timeout=2)\n"
        " out['imdsWitness']=im_w\n"
        " out['imdsWitnessReachable']=bool(im_w['transportReachable'] is True and im_w['httpResponded'] is True and im_w['outcome']=='http-response')\n"
        " ws_w=tcp_probe('168.63.129.16',80,timeout=2)\n"
        " out['wireserverWitness']=ws_w\n"
        " out['wireserverWitnessReachable']=bool(ws_w['transportReachable'] is True and ws_w['outcome']=='connected')\n"
        "if meta_host and meta_port:\n"
        " mt_w=tcp_probe(meta_host,meta_port,timeout=3)\n"
        " out['metadataTargetWitness']=mt_w\n"
        " out['metadataTargetWitnessReachable']=bool(mt_w['transportReachable'] is True and mt_w['outcome']=='connected')\n"
        "if mgmt_host and mgmt_port:\n"
        " mg_w=tcp_probe(mgmt_host,mgmt_port)\n"
        " out['managementWitness']=mg_w\n"
        " out['managementWitnessReachable']=bool(mg_w['transportReachable'] is True and mg_w['outcome']=='connected')\n"
        "print(json.dumps(out))\n"
    )


def _stage2_governed_egress_probe_script(
    aks_plain_ip,
    service_host,
    kube_dns_ip,
    non_coredns_ip,
    flex_host_ip,
    aks_host_ip,
    mgmt_host,
    mgmt_port,
    *,
    cidr_restricted_host="",
    cidr_restricted_port=0,
    cidr_outside_host="",
    cidr_outside_port=0,
    site_type="azure",
    meta_host="",
    meta_port=0,
):
    return (
        "import http.client,json,socket,struct,urllib.error,urllib.parse,urllib.request\n"
        + _stage2_dns_query_helpers_src()
        + f"aks_plain_ip={aks_plain_ip!r}; svc_host={service_host!r}; "
        f"cidr_restricted_host={cidr_restricted_host!r}; cidr_restricted_port={int(cidr_restricted_port or 0)!r}; "
        f"cidr_outside_host={cidr_outside_host!r}; cidr_outside_port={int(cidr_outside_port or 0)!r}; "
        f"kube_dns_ip={kube_dns_ip!r}; non_coredns_ip={non_coredns_ip!r}; flex_host_ip={flex_host_ip!r}; "
        f"aks_host_ip={aks_host_ip!r}; mgmt_host={mgmt_host!r}; mgmt_port={int(mgmt_port or 0)!r}; "
        f"site_type={site_type!r}; meta_host={meta_host!r}; meta_port={int(meta_port or 0)!r}\n"
        "out={}\n"
        "gw=http_probe(f'http://{aks_plain_ip}:8080/health',timeout=5)\n"
        "out['governedWitness']=gw\n"
        "out['governedWitnessReachable']=bool(gw['transportReachable'] is True and gw['httpResponded'] is True and gw.get('status')==200)\n"
        "out['crossTunnelAllowed']=out['governedWitnessReachable']\n"
        "if cidr_outside_host and cidr_outside_port:\n"
        " co_p1=tcp_probe(cidr_outside_host,cidr_outside_port,timeout=3)\n"
        " out['cidrOutsideBeforeOverlap']=co_p1\n"
        " out['cidrOutsideBlockedBeforeOverlap']=bool(co_p1['transportReachable'] is False and co_p1['outcome'] in ('timeout','policy-rejected'))\n"
        "if cidr_restricted_host and cidr_restricted_port:\n"
        " cr_p1=tcp_probe(cidr_restricted_host,cidr_restricted_port,timeout=3)\n"
        " out['cidrRestrictedPhase1']=cr_p1\n"
        " out['cidrRestrictedBlocked']=bool(cr_p1['transportReachable'] is False and cr_p1['outcome'] in ('timeout','policy-rejected'))\n"
        "if kube_dns_ip:\n"
        " cu=dns_udp_probe(kube_dns_ip,svc_host); ct=dns_tcp_probe(kube_dns_ip,svc_host)\n"
        " out['coreDnsUdp']=cu; out['coreDnsTcp']=ct\n"
        " out['coreDnsUdpResolved']=bool(cu['transportReachable'] is True and cu['validAnswer'] is True)\n"
        " out['coreDnsTcpResolved']=bool(ct['transportReachable'] is True and ct['validAnswer'] is True)\n"
        "if non_coredns_ip:\n"
        " au=dns_udp_probe(non_coredns_ip,svc_host); at=dns_tcp_probe(non_coredns_ip,svc_host)\n"
        " out['nonCoreDnsUdp']=au; out['nonCoreDnsTcp']=at\n"
        " out['nonCoreDnsUdpBlocked']=bool(au['transportReachable'] is False and au['validAnswer'] is False)\n"
        " out['nonCoreDnsTcpBlocked']=bool(at['transportReachable'] is False and at['validAnswer'] is False)\n"
        "if flex_host_ip:\n"
        " lh=tcp_probe(flex_host_ip,10250)\n"
        " out['localHost']=lh\n"
        " out['localHostBlocked']=bool(lh['transportReachable'] is False and lh['outcome'] in ('timeout','policy-rejected'))\n"
        "if aks_host_ip:\n"
        " rn=tcp_probe(aks_host_ip,10250)\n"
        " out['remoteNode']=rn\n"
        " out['remoteNodeBlocked']=bool(rn['transportReachable'] is False and rn['outcome'] in ('timeout','policy-rejected'))\n"
        "if site_type=='azure':\n"
        " im=http_probe('http://169.254.169.254/metadata/instance?api-version=2021-02-01',{'Metadata':'true'},timeout=2)\n"
        " out['imds']=im\n"
        " out['imdsBlocked']=bool(im['transportReachable'] is False and im['httpResponded'] is False and im['outcome'] in ('timeout','policy-rejected'))\n"
        " ws=tcp_probe('168.63.129.16',80,timeout=2)\n"
        " out['wireserver']=ws\n"
        " out['wireserverBlocked']=bool(ws['transportReachable'] is False and ws['outcome'] in ('timeout','policy-rejected'))\n"
        "if meta_host and meta_port:\n"
        " mt=tcp_probe(meta_host,meta_port,timeout=3)\n"
        " out['metadataTarget']=mt\n"
        " out['metadataTargetBlocked']=bool(mt['transportReachable'] is False and mt['outcome'] in ('timeout','policy-rejected'))\n"
        "if mgmt_host and mgmt_port:\n"
        " mg=tcp_probe(mgmt_host,mgmt_port,timeout=3)\n"
        " out['management']=mg\n"
        " out['managementBlocked']=bool(mg['transportReachable'] is False and mg['outcome'] in ('timeout','policy-rejected'))\n"
        "print(json.dumps(out))\n"
    )


def _stage2_cidr_overlap_probe_script(cidr_outside_host, cidr_outside_port, cidr_restricted_host, cidr_restricted_port):
    # Test the newly-allowed outside witness BEFORE and AFTER testing the denied restricted
    # witness so an observation straddling policy application cannot credit an earlier denial.
    return (
        "import http.client,json,socket,struct,urllib.error,urllib.parse,urllib.request\n"
        + _stage2_dns_query_helpers_src()
        + f"cidr_outside_host={cidr_outside_host!r}; cidr_outside_port={int(cidr_outside_port)!r}; "
        f"cidr_restricted_host={cidr_restricted_host!r}; cidr_restricted_port={int(cidr_restricted_port)!r}\n"
        "ob=tcp_probe(cidr_outside_host,cidr_outside_port,timeout=3)\n"
        "rb=tcp_probe(cidr_restricted_host,cidr_restricted_port,timeout=3)\n"
        "oa=tcp_probe(cidr_outside_host,cidr_outside_port,timeout=3)\n"
        "outside_before=bool(ob['transportReachable'] is True and ob['outcome']=='connected')\n"
        "restricted_blocked=bool(rb['transportReachable'] is False and rb['outcome'] in ('timeout','policy-rejected'))\n"
        "outside_after=bool(oa['transportReachable'] is True and oa['outcome']=='connected')\n"
        "out={\n"
        " 'outsideBeforeObs': ob,\n"
        " 'restrictedObs': rb,\n"
        " 'outsideAfterObs': oa,\n"
        " 'outsideAllowedBefore': outside_before,\n"
        " 'restrictedBlocked': restricted_blocked,\n"
        " 'outsideAllowedAfter': outside_after,\n"
        " 'outsideAllowed': outside_before and outside_after,\n"
        "}\n"
        "print(json.dumps(out))\n"
    )


def _pod_has_ready_sidecar(pod, container_name="istio-proxy"):
    if not isinstance(pod, dict):
        return False
    spec = pod.get("spec", {}) if isinstance(pod.get("spec"), dict) else {}
    status = pod.get("status", {}) if isinstance(pod.get("status"), dict) else {}
    containers = spec.get("containers", []) if isinstance(spec.get("containers"), list) else []
    if any(isinstance(c, dict) and c.get("name") == container_name for c in containers):
        statuses = status.get("containerStatuses", []) if isinstance(status.get("containerStatuses"), list) else []
        if any(
            isinstance(cs, dict) and cs.get("name") == container_name and cs.get("ready") is True
            for cs in statuses
        ):
            return True
    # Istio asm-1-30+ on Kubernetes 1.37 injects istio-proxy as a native sidecar
    # (spec.initContainers with restartPolicy: Always; status in initContainerStatuses).
    init_containers = spec.get("initContainers", []) if isinstance(spec.get("initContainers"), list) else []
    if any(
        isinstance(c, dict) and c.get("name") == container_name and c.get("restartPolicy") == "Always"
        for c in init_containers
    ):
        init_statuses = (
            status.get("initContainerStatuses", []) if isinstance(status.get("initContainerStatuses"), list) else []
        )
        if any(
            isinstance(cs, dict)
            and cs.get("name") == container_name
            and cs.get("ready") is True
            and cs.get("started") is not False
            for cs in init_statuses
        ):
            return True
    return False


def _discover_istio_revision(target, runner):
    """Discover a unique active Istio revision label from aks-istio-system ConfigMaps (asm-1-30+)."""
    cms = (
        runner.kubectl_get_absent_ok(
            target, ["get", "configmaps", "-n", "aks-istio-system", "-l", "istio.io/rev", "-o", "json"]
        )
        or {}
    )
    revs = sorted({
        cm.get("metadata", {}).get("labels", {}).get("istio.io/rev", "")
        for cm in cms.get("items", [])
        if isinstance(cm, dict)
        and isinstance(cm.get("metadata", {}).get("labels"), dict)
        and cm["metadata"]["labels"].get("istio.io/rev")
    })
    min_rev = parse_istio_revision(PINNED_VERSION_MATRIX["managedIstioMinRevision"])
    valid_revs = [rev for rev in revs if (parse_istio_revision(rev) or (-1, -1)) >= min_rev]
    if len(valid_revs) != 1:
        return ""
    return valid_revs[0]


def _nfs_param_ci(params, target_lower, *, strip=True):
    """Read a case-insensitive csi-driver-nfs parameter, rejecting conflicting duplicate casings."""
    if not isinstance(params, dict):
        return "", ""
    matches = []
    for k, v in params.items():
        if isinstance(k, str) and k.lower() == target_lower:
            raw_v = "" if v is None else str(v)
            matches.append((k, raw_v.strip() if strip else raw_v))
    if len(matches) > 1:
        return "", f"storageclass-duplicate-case-insensitive-param:{target_lower}"
    if not matches:
        return "", ""
    return matches[0][1], ""


def _inspect_nfs_controller_default_on_delete(nfs_ctrl_pods_doc):
    """Inspect csi-nfs-controller Pods for --default-ondelete-policy (csi-driver-nfs v4.11.0).

    In csi-driver-nfs v4.11.0, getVolumeIDFromNfsVol() encodes only 'retain' or 'archive'
    in volumeHandle; 'delete' leaves the 5th segment empty, and DeleteVolume() falls back
    to cs.Driver.defaultOnDeletePolicy whenever that segment is empty. Therefore backend
    deletion requires confirming the controller default policy is empty or 'delete'.
    """
    if not isinstance(nfs_ctrl_pods_doc, dict):
        return "unknown", "nfs-controller-pods-unavailable"
    pods = [
        p for p in nfs_ctrl_pods_doc.get("items", [])
        if isinstance(p, dict) and not (isinstance(p.get("metadata"), dict) and p["metadata"].get("deletionTimestamp"))
    ]
    if not pods:
        return "unknown", "nfs-controller-pods-unavailable"
    ready_count = 0
    observed_policies = set()
    for pod in pods:
        status = pod.get("status", {}) if isinstance(pod.get("status"), dict) else {}
        conds = status.get("conditions", []) if isinstance(status.get("conditions"), list) else []
        if any(isinstance(c, dict) and c.get("type") == "Ready" and c.get("status") == "True" for c in conds):
            ready_count += 1
        spec = pod.get("spec", {}) if isinstance(pod.get("spec"), dict) else {}
        containers = spec.get("containers", []) if isinstance(spec.get("containers"), list) else []
        nfs_container = None
        for cont in containers:
            if not isinstance(cont, dict):
                continue
            cname = str(cont.get("name", ""))
            image = str(cont.get("image", ""))
            if cname == "nfs" or "nfsplugin" in image or "csi-driver-nfs" in image:
                nfs_container = cont
                break
        if nfs_container is None:
            return "unknown", "nfs-controller-container-missing"
        tokens = []
        for field in ("command", "args"):
            raw_list = nfs_container.get(field)
            if isinstance(raw_list, list):
                tokens.extend(str(item) for item in raw_list)
        raw_default = ""
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if tok in ("--default-ondelete-policy", "-default-ondelete-policy"):
                if idx + 1 >= len(tokens):
                    return "unknown", "nfs-controller-default-ondelete-flag-missing-value"
                raw_default = tokens[idx + 1].strip()
                idx += 2
                continue
            for prefix in ("--default-ondelete-policy=", "-default-ondelete-policy="):
                if tok.startswith(prefix):
                    raw_default = tok[len(prefix):].strip()
                    break
            idx += 1
        norm = raw_default.lower()
        if norm in ("", "delete"):
            observed_policies.add("delete")
        elif norm in ("retain", "archive"):
            observed_policies.add(norm)
        else:
            return "unknown", f"nfs-controller-default-ondelete-unrecognized:{norm}"
    if ready_count == 0:
        return "unknown", "nfs-controller-pods-not-ready"
    if len(observed_policies) != 1:
        return "unknown", "nfs-controller-default-ondelete-inconsistent"
    return next(iter(observed_policies)), "ok"


def _parse_nfs_volume_handle(volume_handle):
    """Parse csi-driver-nfs v4.11.0 volumeHandle: server#baseDir#subDir[#uuid[#onDelete]]."""
    if not isinstance(volume_handle, str) or "#" not in volume_handle:
        return None
    segments = volume_handle.split("#")
    if len(segments) < 3 or not segments[0].strip():
        return None
    return {
        "server": segments[0].strip(),
        "baseDir": segments[1].strip(),
        "subDir": segments[2].strip(),
        "uuid": segments[3].strip() if len(segments) >= 4 else "",
        "onDelete": segments[4].strip().lower() if len(segments) >= 5 else "",
    }


def _validate_nfs_storage_class_for_probe(sc_obj, existing_pvs_doc, storage_class, *, nfs_ctrl_pods_doc=None):
    """Verify StorageClass uses nfs.csi.k8s.io, Delete reclaim, effective delete onDelete, supported unique subDir, and no Available PV."""
    sc_uid = sc_obj.get("metadata", {}).get("uid", "")
    sc_provisioner = sc_obj.get("provisioner", "")
    sc_reclaim = sc_obj.get("reclaimPolicy", "")
    params = sc_obj.get("parameters") if isinstance(sc_obj.get("parameters"), dict) else {}
    if sc_provisioner != "nfs.csi.k8s.io" or not valid_uid(sc_uid):
        return "storageclass-must-use-nfs-csi-provisioner"
    if sc_reclaim != "Delete":
        return f"storageclass-reclaim-policy-must-be-Delete:{sc_reclaim or 'missing'}"
    raw_on_delete, dup_err = _nfs_param_ci(params, "ondelete")
    if dup_err:
        return dup_err
    on_delete = raw_on_delete.lower()
    if on_delete not in ("", "delete"):
        return f"storageclass-nfs-ondelete-must-be-delete:{on_delete}"
    ctrl_default, ctrl_reason = _inspect_nfs_controller_default_on_delete(nfs_ctrl_pods_doc)
    if ctrl_default in ("retain", "archive"):
        return f"storageclass-nfs-controller-default-ondelete-must-be-delete:{ctrl_default}"
    if ctrl_default != "delete":
        return f"storageclass-nfs-effective-ondelete-unverified:{ctrl_reason}"

    sub_dir, subdir_dup_err = _nfs_param_ci(params, "subdir", strip=False)
    if subdir_dup_err:
        return subdir_dup_err
    if sub_dir != "":
        if (
            not sub_dir.strip()
            or sub_dir != sub_dir.strip()
            or "#" in sub_dir
            or ".." in sub_dir.split("/")
            or "${" in re.sub(r"\$\{[^}]+\}", "", sub_dir)
        ):
            return "storageclass-invalid-nfs-subdir-template"
        tokens = re.findall(r"\$\{[^}]+\}", sub_dir)
        for tok in tokens:
            if tok not in SUPPORTED_NFS_SUBDIR_TOKENS:
                return f"storageclass-unsupported-nfs-subdir-placeholder:{tok}"
        if not _nfs_subdir_is_pv_unique(tokens):
            return "storageclass-fixed-subdir-forbids-probe-isolation"
    mount_err = _validate_nfs_mount_options(sc_obj.get("mountOptions"))
    if mount_err:
        return f"storageclass-{mount_err}"
    del_opt_err = _validate_nfs_delete_options_override(params)
    if del_opt_err:
        return f"storageclass-{del_opt_err}"
    raw_srv, srv_dup_err = _nfs_param_ci(params, "server")
    if srv_dup_err:
        return srv_dup_err
    if not raw_srv:
        return "storageclass-nfs-server-required"
    if parse_ipv4_address(raw_srv) is None:
        return f"storageclass-nfs-server-ipv4-required:{raw_srv}"
    raw_share, share_dup_err = _nfs_param_ci(params, "share", strip=False)
    if share_dup_err:
        return share_dup_err
    if (
        not isinstance(raw_share, str)
        or not raw_share
        or raw_share != raw_share.strip()
        or not raw_share.startswith("/")
        or "#" in raw_share
        or ".." in raw_share.split("/")
    ):
        return "storageclass-nfs-share-required-or-invalid"
    if isinstance(existing_pvs_doc, dict):
        for pv in existing_pvs_doc.get("items", []):
            if not isinstance(pv, dict):
                continue
            pv_spec = pv.get("spec", {}) if isinstance(pv.get("spec"), dict) else {}
            pv_status = pv.get("status", {}) if isinstance(pv.get("status"), dict) else {}
            if pv_spec.get("storageClassName") == storage_class and pv_status.get("phase") == "Available":
                return "available-pv-exists-for-storageclass-cannot-guarantee-fresh-dynamic-volume"
    return ""


def _run_live_stage2_probe_namespace(
    target,
    runner,
    *,
    runtime_class,
    storage_class,
    sc_provisioner,
    probe_image,
    kata_pool_present,
    kata_runtime_class,
    aks_nodes,
    flex_nodes,
    kata_nodes=None,
    kata_node_pools=None,
    kata_inventory_available=True,
    kata_rc_info=None,
    kata_rc_error="",
    istio_revision="",
    management_target="",
    site_type="azure",
    metadata_target="",
    cidr_restricted_witness="",
    cidr_outside_witness="",
    pre_existing_pv_names=None,
    recovery_evidence=None,
    isolation_evidence=None,
    poll_interval=1.0,
    cleanup_timeout=120,
):
    """Create a disposable UID-pinned Flex verification namespace, execute witness probes, and verify cleanup.

    Always returns (cases, cleanup_out, probe_error) so probeNamespace and run identifiers are
    retained even when creation or deletion fails.
    """
    cases = {}
    run = uuid.uuid4().hex
    probe_ns = f"{STAGE2_PROBE_NAMESPACE_PREFIX}{run[:12]}"
    ns_uid = ""
    ns_create_attempted = False
    pvc_create_attempted = False
    pvc_uid = ""
    pv_name = ""
    pv_uid = ""
    namespace_gone = False
    remaining = []
    probe_error = ""
    interrupted = False
    pre_pv_set = set(pre_existing_pv_names or [])

    mgmt_host, mgmt_port = ("", 0)
    if management_target:
        parsed_mgmt = _parse_ipv4_host_port(management_target)
        if parsed_mgmt is None:
            raise FlexCiliumError("invalid-management-target")
        mgmt_host, mgmt_port = parsed_mgmt

    meta_host, meta_port = ("", 0)
    if metadata_target:
        parsed_meta = _parse_ipv4_host_port(metadata_target)
        if parsed_meta is None:
            raise FlexCiliumError("invalid-metadata-target")
        meta_host, meta_port = parsed_meta

    cidr_restricted_host, cidr_restricted_port = ("", 0)
    cidr_outside_host, cidr_outside_port = ("", 0)
    if bool(cidr_restricted_witness) != bool(cidr_outside_witness):
        raise FlexCiliumError("cidr-witness-pair-required")
    if cidr_restricted_witness and cidr_outside_witness:
        parsed_cr = _parse_non_special_ipv4_host_port(cidr_restricted_witness)
        parsed_co = _parse_non_special_ipv4_host_port(cidr_outside_witness)
        if parsed_cr is None or parsed_co is None:
            raise FlexCiliumError("invalid-cidr-witness")
        if parsed_cr[0] == parsed_co[0]:
            raise FlexCiliumError("distinct-cidr-witness-ips-required")
        cidr_restricted_host, cidr_restricted_port = parsed_cr
        cidr_outside_host, cidr_outside_port = parsed_co

    def record_cleanup_error(error):
        nonlocal interrupted
        if isinstance(error, KeyboardInterrupt):
            interrupted = True
            return
        reason = error.reason if isinstance(error, FlexCiliumError) else type(error).__name__
        entry = f"stage2-cleanup:{reason}"
        if entry not in remaining:
            remaining.append(entry)

    def read_cleanup_namespace(name, *, recovering=False):
        # A timed-out CREATE may still be in flight. Retry reads only, never the write.
        get = runner.kubectl_get_absent_ok if name == probe_ns else runner.kubectl_json
        deadline = time.monotonic() + cleanup_timeout
        for attempt in range(3):
            if attempt:
                if time.monotonic() >= deadline:
                    break
                time.sleep(poll_interval)
            try:
                current = get(target, ["get", "namespace", name, "-o", "json"])
            except FlexCiliumError as error:
                if not error.reason.startswith(("command-unavailable-or-timed-out", "command-failed:kubectl:")):
                    raise
                record_cleanup_error(error)
                continue
            if current is not None or not recovering:
                return current
        resource = "probe-namespace" if name == probe_ns else name
        raise FlexCiliumError(f"{resource}-lookup-unconfirmed")

    def create_probe(manifest):
        meta = manifest["metadata"]
        try:
            created = runner.probe_create_json(target, manifest)
        except FlexCiliumError:
            raise
        except Exception as error:
            raise FlexCiliumError(f"unexpected-create-error:{type(error).__name__}") from error
        _stage2_probe_uid(
            created, manifest["kind"], meta["name"], meta.get("labels", {}).get(STAGE2_RUN_LABEL),
            namespace=meta.get("namespace"),
        )
        return created

    try:
        kube_dns_svc = runner.kubectl_get_absent_ok(
            target, ["get", "service", "kube-dns", "-n", "kube-system", "-o", "json"]
        ) or {}
        verified_dns_peer, dns_peer_reason = _extract_verified_dns_peer(kube_dns_svc)
        kube_dns_ip = verified_dns_peer["ips"][0] if verified_dns_peer is not None else ""
        coredns_udp_port, coredns_tcp_port, coredns_port_reason = (
            _resolve_kube_dns_backend_ports(target, runner, kube_dns_svc)
            if verified_dns_peer is not None
            else (None, None, dns_peer_reason)
        )

        resolved_istio_rev = istio_revision or _discover_istio_revision(target, runner)
        min_rev = parse_istio_revision(PINNED_VERSION_MATRIX["managedIstioMinRevision"])
        istio_rev_valid = (
            bool(resolved_istio_rev)
            and (parse_istio_revision(resolved_istio_rev) or (-1, -1)) >= min_rev
        )

        ns_labels = {STAGE2_RUN_LABEL: run}
        if istio_rev_valid:
            ns_labels["istio.io/rev"] = resolved_istio_rev
        if runner.kubectl_get_absent_ok(target, ["get", "namespace", probe_ns, "-o", "json"]) is not None:
            raise FlexCiliumError("probe-namespace-already-exists")
        ns_create_attempted = True
        ns_obj = create_probe({
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": probe_ns,
                "labels": ns_labels,
            },
        })
        ns_uid = ns_obj["metadata"]["uid"]

        peer_auth_created = False
        if istio_rev_valid:
            create_probe({
                "apiVersion": "security.istio.io/v1",
                "kind": "PeerAuthentication",
                "metadata": {
                    "name": "strict-mtls-witness",
                    "namespace": probe_ns,
                    "labels": {STAGE2_RUN_LABEL: run},
                },
                "spec": {
                    "selector": {"matchLabels": {STAGE2_RUN_LABEL: run, "role": "aks-witness"}},
                    "mtls": {"mode": "STRICT"},
                },
            })
            peer_auth_created = True
            try:
                create_probe({
                    "apiVersion": "telemetry.istio.io/v1",
                    "kind": "Telemetry",
                    "metadata": {
                        "name": "strict-mtls-witness-access-log",
                        "namespace": probe_ns,
                        "labels": {STAGE2_RUN_LABEL: run},
                    },
                    "spec": {
                        "selector": {"matchLabels": {STAGE2_RUN_LABEL: run, "role": "aks-witness"}},
                        "accessLogging": [{
                            "providers": [{"name": "envoy"}],
                            "match": {"mode": "SERVER"},
                        }],
                    },
                })
            except FlexCiliumError as error:
                probe_error = f"telemetry-create:{error.reason}"

        pvc_create_attempted = True
        pvc_obj = create_probe({
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": "flex-home-probe", "namespace": probe_ns, "labels": {STAGE2_RUN_LABEL: run}},
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "storageClassName": storage_class,
                "resources": {"requests": {"storage": "1Gi"}},
            },
        })
        pvc_uid = pvc_obj["metadata"]["uid"]
        pv_name = _stage2_probe_volume_name(pvc_obj, pre_pv_set)

        # STRICT mTLS witness Pod + Service on AKS system pool (with Istio sidecar injection).
        aks_pod_obj = create_probe(
            _stage2_probe_pod_manifest(
                probe_ns,
                run,
                "aks-witness",
                "aks-witness",
                probe_image,
                ["python3", "-c", _stage2_witness_server_script()],
                aks_system_pool=True,
                inject_sidecar=True,
                ports=[{"containerPort": 8080}],
            ),
        )
        aks_pod_uid = aks_pod_obj["metadata"]["uid"]

        aks_witness_svc = create_probe({
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "aks-witness", "namespace": probe_ns, "labels": {STAGE2_RUN_LABEL: run}},
            "spec": {
                "selector": {STAGE2_RUN_LABEL: run, "role": "aks-witness"},
                "ports": [{"name": "http", "port": 8080, "targetPort": 8080, "protocol": "TCP"}],
            },
        })
        aks_witness_svc_ip = (
            aks_witness_svc.get("spec", {}).get("clusterIP", "")
            if isinstance(aks_witness_svc.get("spec"), dict)
            else ""
        )
        if parse_ipv4_address(aks_witness_svc_ip) is None:
            aks_witness_svc_ip = ""

        # Separate non-sidecar plaintext-compatible positive witness Pod + Service on AKS system pool
        # for sidecar-free egress-governed-probe, cross-tunnel fromEndpoints, large-payload, CIDR allow, and Kata checks.
        aks_plain_pod_obj = create_probe(
            _stage2_probe_pod_manifest(
                probe_ns,
                run,
                "aks-plain-witness",
                "aks-plain-witness",
                probe_image,
                ["python3", "-c", _stage2_witness_server_script()],
                aks_system_pool=True,
                inject_sidecar=False,
                ports=[{"containerPort": 8080}],
            ),
        )
        aks_plain_pod_uid = aks_plain_pod_obj["metadata"]["uid"]

        create_probe({
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "aks-plain-witness", "namespace": probe_ns, "labels": {STAGE2_RUN_LABEL: run}},
            "spec": {
                "selector": {STAGE2_RUN_LABEL: run, "role": "aks-plain-witness"},
                "ports": [{"name": "http", "port": 8080, "targetPort": 8080, "protocol": "TCP"}],
            },
        })

        # Non-CoreDNS UDP+TCP DNS witness on AKS system pool.
        # CetiRun's Sandbox policy compiler grants DNS peers ONLY UDP/TCP port 53, so require
        # kube-system/kube-dns to serve backend port 53 on both UDP and TCP and bind the
        # alternate DNS witness to port 53 on both protocols; leave non-53 backends unverified.
        non_coredns_pod_uid = ""
        non_coredns_ip = ""
        non_coredns_udp_port = None
        non_coredns_tcp_port = None
        non_coredns_unavailable_reason = ""
        if kube_dns_ip and coredns_udp_port == 53 and coredns_tcp_port == 53:
            dns_sysctls = [{"name": "net.ipv4.ip_unprivileged_port_start", "value": "53"}]
            try:
                non_coredns_pod_obj = create_probe(
                    _stage2_probe_pod_manifest(
                        probe_ns,
                        run,
                        "non-coredns-dns",
                        "non-coredns-dns",
                        probe_image,
                        ["python3", "-c", _stage2_non_coredns_dns_server_script(53, 53)],
                        aks_system_pool=True,
                        inject_sidecar=False,
                        ports=[
                            {"containerPort": 53, "protocol": "UDP"},
                            {"containerPort": 53, "protocol": "TCP"},
                        ],
                        sysctls=dns_sysctls,
                    ),
                )
                non_coredns_pod_uid = non_coredns_pod_obj["metadata"]["uid"]
                non_coredns_svc = create_probe({
                    "apiVersion": "v1",
                    "kind": "Service",
                    "metadata": {"name": "non-coredns-dns", "namespace": probe_ns, "labels": {STAGE2_RUN_LABEL: run}},
                    "spec": {
                        "selector": {STAGE2_RUN_LABEL: run, "role": "non-coredns-dns"},
                        "ports": [
                            {"name": "dns-udp", "port": 53, "targetPort": 53, "protocol": "UDP"},
                            {"name": "dns-tcp", "port": 53, "targetPort": 53, "protocol": "TCP"},
                        ],
                    },
                })
                non_coredns_ip = (
                    non_coredns_svc.get("spec", {}).get("clusterIP", "")
                    if isinstance(non_coredns_svc.get("spec"), dict)
                    else ""
                )
                if parse_ipv4_address(non_coredns_ip) is None:
                    non_coredns_ip = ""
                    non_coredns_unavailable_reason = "dns-witness-cluster-ip-unavailable"
                else:
                    svc_ports = non_coredns_svc.get("spec", {}).get("ports") or []
                    for sp in svc_ports:
                        if not isinstance(sp, dict) or sp.get("port") != 53:
                            continue
                        sp_proto = str(sp.get("protocol") or "TCP").upper()
                        sp_tp = sp.get("targetPort", 53)
                        if sp_proto == "UDP" and type(sp_tp) is int:
                            non_coredns_udp_port = sp_tp
                        elif sp_proto == "TCP" and type(sp_tp) is int:
                            non_coredns_tcp_port = sp_tp
                    if non_coredns_udp_port != 53 or non_coredns_tcp_port != 53:
                        non_coredns_ip = ""
                        non_coredns_unavailable_reason = "non-coredns-backend-port-mismatch"
            except FlexCiliumError:
                non_coredns_pod_uid = ""
                non_coredns_ip = ""
                non_coredns_unavailable_reason = "non-coredns-same-backend-port-witness-unavailable"
        elif kube_dns_ip and coredns_udp_port is not None and coredns_tcp_port is not None:
            non_coredns_unavailable_reason = (
                f"coredns-non-53-backend-port-unsupported-by-workload-policy:udp={coredns_udp_port},tcp={coredns_tcp_port}"
            )
        else:
            non_coredns_unavailable_reason = (
                f"coredns-backend-port-unresolved:{coredns_port_reason}"
                if verified_dns_peer is not None
                else dns_peer_reason
            )

        # Sidecar-injected Flex probe Pod mounting the NFS HOME PVC with CetiRun HOME fsGroup (1024).
        flex_pod_obj = create_probe(
            _stage2_probe_pod_manifest(
                probe_ns,
                run,
                "flex-probe",
                "flex-probe",
                probe_image,
                ["python3", "-c", "import time; time.sleep(600)"],
                runtime_class=runtime_class,
                home_fs_group=True,
                inject_sidecar=True,
                volume_mounts=[{"name": "home", "mountPath": "/mnt/home"}],
                volumes=[{"name": "home", "persistentVolumeClaim": {"claimName": "flex-home-probe"}}],
            ),
        )
        flex_pod_uid = flex_pod_obj["metadata"]["uid"]

        # Unrestricted non-sidecar control Pod on Flex:
        # 1. Proves STRICT mTLS rejects plaintext against aks-witness.
        # 2. Is NOT in aks-plain-witness fromEndpoints, proving selector denial control.
        # 3. Proves positive reachability of aks-cidr-witness, non-CoreDNS DNS, node kubelets,
        #    site-applicable metadata targets, and --management-target.
        plaintext_pod_obj = create_probe(
            _stage2_probe_pod_manifest(
                probe_ns,
                run,
                "plaintext-client",
                "plaintext-client",
                probe_image,
                ["python3", "-c", "import time; time.sleep(600)"],
                runtime_class=runtime_class,
                inject_sidecar=False,
            ),
        )
        plaintext_pod_uid = plaintext_pod_obj["metadata"]["uid"]

        # Governed non-sidecar Flex probe Pod modeling CetiRun's sidecar-free Sandbox egress policy.
        governed_pod_obj = create_probe(
            _stage2_probe_pod_manifest(
                probe_ns,
                run,
                "egress-governed-probe",
                "egress-governed-probe",
                probe_image,
                ["python3", "-c", "import time; time.sleep(600)"],
                runtime_class=runtime_class,
                inject_sidecar=False,
            ),
        )
        governed_pod_uid = governed_pod_obj["metadata"]["uid"]

        verified_kata_nodes = set(kata_nodes or [])
        kata_pool_map = dict(kata_node_pools or {})
        effective_kata_rc_info = (
            copy.deepcopy(kata_rc_info)
            if isinstance(kata_rc_info, dict)
            else {"name": kata_runtime_class, "uid": "", "handler": ""}
        )
        run_kata_probe = bool(
            kata_pool_present
            and not kata_rc_error
            and kata_inventory_available
            and len(verified_kata_nodes) > 0
        )

        kata_pod_uid = ""
        if run_kata_probe:
            kata_pod_obj = create_probe(
                _stage2_probe_pod_manifest(
                    probe_ns,
                    run,
                    "kata-witness",
                    "kata-witness",
                    probe_image,
                    ["python3", "-c", _stage2_witness_server_script()],
                    runtime_class=kata_runtime_class,
                    inject_sidecar=False,
                    ports=[{"containerPort": 8080}],
                ),
            )
            kata_pod_uid = kata_pod_obj["metadata"]["uid"]

        # Scoped CiliumNetworkPolicy on aks-plain-witness verifying cross-tunnel fromEndpoints ingress:
        # allows egress-governed-probe, flex-probe, and kata-witness; intentionally omits plaintext-client.
        create_probe({
            "apiVersion": "cilium.io/v2",
            "kind": "CiliumNetworkPolicy",
            "metadata": {"name": "cross-tunnel-from-endpoints", "namespace": probe_ns},
            "spec": {
                "endpointSelector": {"matchLabels": {STAGE2_RUN_LABEL: run, "role": "aks-plain-witness"}},
                "ingress": [{
                    "fromEndpoints": [
                        {"matchLabels": {STAGE2_RUN_LABEL: run, "role": "flex-probe"}},
                        {"matchLabels": {STAGE2_RUN_LABEL: run, "role": "egress-governed-probe"}},
                        {"matchLabels": {STAGE2_RUN_LABEL: run, "role": "kata-witness"}},
                    ],
                    "toPorts": [{"ports": [{"port": "8080", "protocol": "TCP"}]}],
                }],
            },
        })

        # Wait for bound PVC and verify freshly dynamically provisioned nfs.csi.k8s.io PV reserved for this run.
        bound_pvc = _wait_probe_pvc_bound(target, runner, probe_ns, "flex-home-probe", pvc_uid, poll_interval=poll_interval)
        bound_name = _stage2_probe_volume_name(bound_pvc, pre_pv_set)
        if not bound_name or (pv_name and pv_name != bound_name):
            raise FlexCiliumError("probe-pvc-missing-bound-pv-name")
        pv_name = bound_name
        pv_obj = runner.kubectl_json(target, ["get", "pv", pv_name, "-o", "json"])
        pv_meta = pv_obj.get("metadata", {}) if isinstance(pv_obj.get("metadata"), dict) else {}
        pv_spec = pv_obj.get("spec", {}) if isinstance(pv_obj.get("spec"), dict) else {}
        pv_uid = _stage2_bound_pv_uid(pv_obj, pv_name, probe_ns, pvc_uid)
        pv_annots = pv_meta.get("annotations", {}) if isinstance(pv_meta.get("annotations"), dict) else {}
        pv_csi = pv_spec.get("csi", {}) if isinstance(pv_spec.get("csi"), dict) else {}
        pv_attrs = pv_csi.get("volumeAttributes", {}) if isinstance(pv_csi.get("volumeAttributes"), dict) else {}
        parsed_handle = _parse_nfs_volume_handle(pv_csi.get("volumeHandle", ""))
        pv_attr_on_delete, _ = _nfs_param_ci(pv_attrs, "ondelete")
        pv_attr_on_delete = pv_attr_on_delete.lower()
        pv_attr_subdir, _ = _nfs_param_ci(pv_attrs, "subdir")
        handle_subdir = parsed_handle["subDir"] if parsed_handle is not None else ""
        handle_on_delete = parsed_handle["onDelete"] if parsed_handle is not None else ""
        if (
            pv_annots.get("pv.kubernetes.io/provisioned-by") != "nfs.csi.k8s.io"
            or pv_csi.get("driver") != "nfs.csi.k8s.io"
            or parsed_handle is None
            or pv_spec.get("persistentVolumeReclaimPolicy") != "Delete"
            or handle_on_delete not in ("", "delete")
            or pv_attr_on_delete not in ("", "delete")
            or not handle_subdir
            or "${" in handle_subdir
            or not any(tok in handle_subdir for tok in (pv_name, probe_ns))
            or (pv_attr_subdir and ("${" in pv_attr_subdir or not any(tok in pv_attr_subdir for tok in (pv_name, probe_ns))))
        ):
            raise FlexCiliumError("probe-pv-not-fresh-isolated-dynamic-nfs-volume")

        aks_ready = _wait_probe_pod_ready(target, runner, probe_ns, "aks-witness", aks_pod_uid, poll_interval=poll_interval)
        aks_plain_ready = _wait_probe_pod_ready(
            target, runner, probe_ns, "aks-plain-witness", aks_plain_pod_uid, poll_interval=poll_interval
        )
        if non_coredns_pod_uid and non_coredns_ip:
            try:
                _wait_probe_pod_ready(
                    target, runner, probe_ns, "non-coredns-dns", non_coredns_pod_uid, poll_interval=poll_interval
                )
            except FlexCiliumError:
                non_coredns_ip = ""
                non_coredns_unavailable_reason = "non-coredns-same-backend-port-witness-unready"
        flex_ready = _wait_probe_pod_ready(target, runner, probe_ns, "flex-probe", flex_pod_uid, poll_interval=poll_interval)
        plaintext_ready = _wait_probe_pod_ready(
            target, runner, probe_ns, "plaintext-client", plaintext_pod_uid, poll_interval=poll_interval
        )
        governed_ready = _wait_probe_pod_ready(
            target, runner, probe_ns, "egress-governed-probe", governed_pod_uid, poll_interval=poll_interval
        )
        aks_plain_ip = aks_plain_ready.get("status", {}).get("podIP", "")
        if parse_ipv4_address(aks_plain_ip) is None:
            raise FlexCiliumError("aks-plain-witness-pod-ip-missing")

        # Install egress-governed-probe-policy (Phase 1):
        # - allows aks-plain-witness (via toEndpoints) and kube-dns (via toEndpoints)
        # - when non-endpoint CIDR witnesses are supplied, allows ONLY restricted via egress.toCIDR
        #   while denying restricted via egressDeny.toCIDR, and intentionally omits outside from
        #   egress.toCIDR so outside is default-denied in Phase 1. Phase 2 then adds an overlapping
        #   allow-all NetworkPolicy; observing outside flip from blocked (Phase 1) to allowed (Phase 2)
        #   proves the overlapping policy actually took effect in the datapath while restricted stays denied.
        # Match CetiRun's real Sandbox policy compiler (sandboxpolicy/network.go peerSelector):
        # DNS peers are selected by their actual Service namespace + podSelector and granted ONLY port 53 UDP/TCP.
        egress_rules = [
            {
                "toEndpoints": [{"matchLabels": {STAGE2_RUN_LABEL: run, "role": "aks-plain-witness"}}],
                "toPorts": [{"ports": [{"port": "8080", "protocol": "TCP"}]}],
            },
        ]
        if verified_dns_peer is not None:
            dns_match_labels = {"k8s:io.kubernetes.pod.namespace": verified_dns_peer["namespace"]}
            for sel_key, sel_val in sorted(verified_dns_peer["podSelector"].items()):
                dns_match_labels[f"k8s:{sel_key}"] = sel_val
            egress_rules.append({
                "toEndpoints": [{"matchLabels": dns_match_labels}],
                "toPorts": [{"ports": [
                    {"port": "53", "protocol": "UDP"},
                    {"port": "53", "protocol": "TCP"},
                ]}],
            })
        deny_cidrs = ["169.254.169.254/32", "168.63.129.16/32"]
        if cidr_outside_host and cidr_outside_port and cidr_restricted_host and cidr_restricted_port:
            egress_rules.append({
                "toCIDR": [f"{cidr_restricted_host}/32"],
                "toPorts": [{"ports": [{"port": str(cidr_restricted_port), "protocol": "TCP"}]}],
            })
            deny_cidrs.append(f"{cidr_restricted_host}/32")
        if meta_host:
            deny_cidrs.append(f"{meta_host}/32")
        if mgmt_host:
            deny_cidrs.append(f"{mgmt_host}/32")
        create_probe({
            "apiVersion": "cilium.io/v2",
            "kind": "CiliumNetworkPolicy",
            "metadata": {"name": "egress-governed-probe-policy", "namespace": probe_ns},
            "spec": {
                "endpointSelector": {"matchLabels": {STAGE2_RUN_LABEL: run, "role": "egress-governed-probe"}},
                "egress": egress_rules,
                "egressDeny": [
                    {"toEntities": ["host", "remote-node"]},
                    {"toCIDR": deny_cidrs},
                ],
            },
        })

        aks_plain_node = aks_plain_ready.get("spec", {}).get("nodeName", "") if isinstance(aks_plain_ready.get("spec"), dict) else ""
        governed_node = governed_ready.get("spec", {}).get("nodeName", "") if isinstance(governed_ready.get("spec"), dict) else ""
        plaintext_node = plaintext_ready.get("spec", {}).get("nodeName", "") if isinstance(plaintext_ready.get("spec"), dict) else ""
        flex_node = flex_ready.get("spec", {}).get("nodeName", "") if isinstance(flex_ready.get("spec"), dict) else ""

        aks_host_ip = aks_plain_ready.get("status", {}).get("hostIP", "") or aks_ready.get("status", {}).get("hostIP", "")
        if parse_ipv4_address(aks_host_ip) is None:
            aks_host_ip = ""
        flex_host_ip = governed_ready.get("status", {}).get("hostIP", "") or flex_ready.get("status", {}).get("hostIP", "")
        if parse_ipv4_address(flex_host_ip) is None:
            flex_host_ip = ""

        kata_ip = ""
        kata_node = ""
        kata_pod_rc = ""
        kata_rc_after_ok = False
        kata_rc_after_info = {"name": kata_runtime_class, "uid": "", "handler": ""}
        kata_rc_after_reason = ""
        kata_out = {}
        plain_service_host = f"aks-plain-witness.{probe_ns}.svc.cluster.local"
        strict_service_host = f"aks-witness.{probe_ns}.svc.cluster.local"

        if run_kata_probe:
            kata_ready = _wait_probe_pod_ready(
                target, runner, probe_ns, "kata-witness", kata_pod_uid, poll_interval=poll_interval
            )
            kata_ip = kata_ready.get("status", {}).get("podIP", "")
            kata_spec = kata_ready.get("spec", {}) if isinstance(kata_ready.get("spec"), dict) else {}
            kata_node = kata_spec.get("nodeName", "")
            kata_pod_rc = kata_spec.get("runtimeClassName", "")
            if parse_ipv4_address(kata_ip) is None:
                raise FlexCiliumError("kata-witness-pod-ip-missing")
            kata_out = runner.probe_exec_json(
                target,
                probe_ns,
                "kata-witness",
                _stage2_kata_origin_probe_script(plain_service_host),
            )
            kata_rc_after = runner.kubectl_get_absent_ok(
                target, ["get", "runtimeclass", kata_runtime_class, "-o", "json"]
            )
            kata_rc_after_ok, kata_rc_after_info, kata_rc_after_reason = _validate_live_kata_runtime_class(
                kata_rc_after, kata_runtime_class
            )

        aks_witness_pod_ip = aks_ready.get("status", {}).get("podIP", "") if isinstance(aks_ready.get("status"), dict) else ""
        if parse_ipv4_address(aks_witness_pod_ip) is None:
            aks_witness_pod_ip = ""
        plaintext_pod_ip = plaintext_ready.get("status", {}).get("podIP", "") if isinstance(plaintext_ready.get("status"), dict) else ""
        if parse_ipv4_address(plaintext_pod_ip) is None:
            plaintext_pod_ip = ""

        probe_out = runner.probe_exec_json(
            target,
            probe_ns,
            "flex-probe",
            _stage2_flex_probe_script(aks_plain_ip, strict_service_host, kata_ip),
        )
        plaintext_out = runner.probe_exec_json(
            target,
            probe_ns,
            "plaintext-client",
            _stage2_plaintext_control_script(
                strict_service_host,
                aks_plain_ip,
                non_coredns_ip,
                flex_host_ip,
                aks_host_ip,
                mgmt_host,
                mgmt_port,
                strict_service_ip=aks_witness_svc_ip,
                cidr_restricted_host=cidr_restricted_host,
                cidr_restricted_port=cidr_restricted_port,
                cidr_outside_host=cidr_outside_host,
                cidr_outside_port=cidr_outside_port,
                site_type=site_type,
                meta_host=meta_host,
                meta_port=meta_port,
            ),
        )
        plaintext_obs_preview = _normalize_mtls_plaintext_obs(plaintext_out.get("plaintextMtls"))
        expected_remote_addr = (
            f"{plaintext_obs_preview['sourceIP']}:{plaintext_obs_preview['sourcePort']}"
            if plaintext_obs_preview is not None
            and plaintext_obs_preview.get("sourceIP")
            and plaintext_obs_preview.get("sourcePort") is not None
            else ""
        )
        expected_local_addrs = tuple(
            f"{ip}:8080" for ip in (aks_witness_pod_ip, aks_witness_svc_ip) if ip
        )
        mtls_endpoint_confirmation = {
            "enforcingPod": "aks-witness",
            "enforcingContainer": "istio-proxy",
            "logsAvailable": False,
            "matched": False,
            "confirmed": False,
            "reason": "enforcing-endpoint-logs-not-collected",
        }
        if _pod_has_ready_sidecar(aks_ready) and expected_remote_addr and expected_local_addrs:
            log_attempts = 5 if poll_interval > 0 else 1
            for log_attempt in range(log_attempts):
                try:
                    proxy_logs = runner.probe_logs_text(target, probe_ns, "aks-witness", "istio-proxy")
                    mtls_endpoint_confirmation = _match_mtls_rejection_in_envoy_logs(
                        proxy_logs,
                        expected_remote_addr=expected_remote_addr,
                        expected_local_addrs=expected_local_addrs,
                        logs_available=True,
                    )
                except FlexCiliumError:
                    mtls_endpoint_confirmation = _match_mtls_rejection_in_envoy_logs(
                        "",
                        expected_remote_addr=expected_remote_addr,
                        expected_local_addrs=expected_local_addrs,
                        logs_available=False,
                    )
                    break
                if mtls_endpoint_confirmation["confirmed"] is True:
                    break
                if log_attempt + 1 < log_attempts and poll_interval > 0:
                    time.sleep(min(poll_interval, 1.0))
        governed_out = runner.probe_exec_json(
            target,
            probe_ns,
            "egress-governed-probe",
            _stage2_governed_egress_probe_script(
                aks_plain_ip,
                plain_service_host,
                kube_dns_ip,
                non_coredns_ip,
                flex_host_ip,
                aks_host_ip,
                mgmt_host,
                mgmt_port,
                cidr_restricted_host=cidr_restricted_host,
                cidr_restricted_port=cidr_restricted_port,
                cidr_outside_host=cidr_outside_host,
                cidr_outside_port=cidr_outside_port,
                site_type=site_type,
                meta_host=meta_host,
                meta_port=meta_port,
            ),
        )

        # Phase 2 non-endpoint CIDR deny-over-overlapping-allow check on the selected Flex runtimeClassName:
        # Wait until the newly created overlapping NetworkPolicy flips outside from blocked (Phase 1)
        # to allowed (Phase 2), proving policy propagation before crediting restricted denial.
        if cidr_restricted_host and cidr_restricted_port and cidr_outside_host and cidr_outside_port:
            create_probe({
                "apiVersion": "networking.k8s.io/v1",
                "kind": "NetworkPolicy",
                "metadata": {"name": "egress-governed-overlapping-allow", "namespace": probe_ns},
                "spec": {
                    "podSelector": {"matchLabels": {STAGE2_RUN_LABEL: run, "role": "egress-governed-probe"}},
                    "policyTypes": ["Egress"],
                    "egress": [{}],
                },
            })
            overlap_script = _stage2_cidr_overlap_probe_script(
                cidr_outside_host, cidr_outside_port, cidr_restricted_host, cidr_restricted_port
            )
            max_attempts = 15 if poll_interval > 0 else 2
            cidr_overlap_out = {}
            for attempt in range(max_attempts):
                cidr_overlap_out = runner.probe_exec_json(
                    target,
                    probe_ns,
                    "egress-governed-probe",
                    overlap_script,
                )
                if (
                    _tcp_connected(_normalize_tcp_obs(cidr_overlap_out.get("outsideBeforeObs")))
                    and _tcp_connected(_normalize_tcp_obs(cidr_overlap_out.get("outsideAfterObs")))
                ):
                    break
                if attempt + 1 < max_attempts and poll_interval > 0:
                    time.sleep(poll_interval)
            rw_obs = _normalize_tcp_obs(plaintext_out.get("cidrRestrictedWitness"))
            ow_obs = _normalize_tcp_obs(plaintext_out.get("cidrOutsideWitness"))
            p1_out_obs = _normalize_tcp_obs(governed_out.get("cidrOutsideBeforeOverlap"))
            p1_rest_obs = _normalize_tcp_obs(governed_out.get("cidrRestrictedPhase1"))
            p2_out_before_obs = _normalize_tcp_obs(cidr_overlap_out.get("outsideBeforeObs"))
            p2_rest_obs = _normalize_tcp_obs(cidr_overlap_out.get("restrictedObs"))
            p2_out_after_obs = _normalize_tcp_obs(cidr_overlap_out.get("outsideAfterObs"))
            outside_blocked_before_overlap = _tcp_blocked(p1_out_obs)
            outside_allowed_phase2 = _tcp_connected(p2_out_before_obs) and _tcp_connected(p2_out_after_obs)
            overlap_policy_observed = outside_blocked_before_overlap and outside_allowed_phase2
            cases["_flexCidrObservation"] = {
                "runtimeClassName": runtime_class,
                "flexNode": governed_node,
                "restrictedWitness": f"{cidr_restricted_host}:{cidr_restricted_port}",
                "outsideWitness": f"{cidr_outside_host}:{cidr_outside_port}",
                "nonEndpointVerified": True,
                "cidrRestrictedWitnessReachable": _tcp_connected(rw_obs),
                "cidrOutsideWitnessReachable": _tcp_connected(ow_obs),
                "cidrOutsideBlockedBeforeOverlap": outside_blocked_before_overlap,
                "cidrOverlapPolicyObserved": overlap_policy_observed,
                "cidrOutsideAllowed": outside_allowed_phase2,
                "cidrRestrictedBlocked": _tcp_blocked(p1_rest_obs),
                "cidrDenyOverOverlappingAllow": overlap_policy_observed and _tcp_blocked(p2_rest_obs),
                "transportObservations": {
                    "restrictedWitness": rw_obs,
                    "outsideWitness": ow_obs,
                    "outsideBeforeOverlap": p1_out_obs,
                    "restrictedBeforeOverlap": p1_rest_obs,
                    "outsideAllowedBefore": p2_out_before_obs,
                    "restrictedDuringOverlap": p2_rest_obs,
                    "outsideAllowedAfter": p2_out_after_obs,
                },
            }

        # pool-scoped-nfs-provisioning: separate provisioning/RW from cross-pool export isolation.
        nfs_prov_ok = sc_provisioner == "nfs.csi.k8s.io" and probe_out.get("nfsMountRW") is True
        iso_verified = (
            isinstance(isolation_evidence, dict)
            and isolation_evidence.get("crossPoolDenied") is True
            and isolation_evidence.get("otherPoolWitnessReachable") is True
        )
        iso_failed = (
            isinstance(isolation_evidence, dict)
            and (isolation_evidence.get("crossPoolDenied") is False or isolation_evidence.get("status") == "failed")
        )
        if not nfs_prov_ok:
            nfs_status, nfs_reason = "failed", "nfs-pvc-provision-or-rw-failed"
            iso_sub = "not-run"
        elif iso_failed:
            nfs_status, nfs_reason = "failed", "nfs-cross-pool-isolation-failed"
            iso_sub = "failed"
        elif iso_verified:
            nfs_status, nfs_reason = "passed", "nfs-pvc-provisioning-and-cross-pool-isolation-verified"
            iso_sub = "passed"
        else:
            nfs_status, nfs_reason = "not-run", "nfs-cross-pool-isolation-unverified"
            iso_sub = "not-run"
        cases["pool-scoped-nfs-provisioning"] = {
            "status": nfs_status,
            "witnessReachable": bool(nfs_prov_ok),
            "reason": nfs_reason,
            "delegatedTo": "flex-cilium-stage2-probe",
            "subResults": {
                "provisioning": "passed" if nfs_prov_ok else "failed",
                "crossPoolIsolation": iso_sub,
            },
        }

        # cross-tunnel-from-endpoints: require verified Flex->AKS placement plus BOTH allowed and denied controls;
        # inconclusive HTTP/TCP outcomes (e.g. server closed before headers or connection refused) stay unverified.
        placement_ok = (
            aks_plain_node in aks_nodes
            and governed_node in flex_nodes
            and plaintext_node in flex_nodes
        )
        ct_allowed_obs = _normalize_http_obs(governed_out.get("governedWitness"))
        ct_denied_obs = _normalize_http_obs(plaintext_out.get("crossTunnelDenied"))
        allowed_ok = _http_responded(ct_allowed_obs, require_status=200)
        allowed_blocked = _http_blocked(ct_allowed_obs)
        denied_ok = _http_blocked(ct_denied_obs)
        denied_leaked = _http_responded(ct_denied_obs)
        if not placement_ok:
            tunnel_status, tunnel_reason = "failed", "cross-tunnel-pod-placement-unverified"
            allowed_sub = "passed" if allowed_ok else ("failed" if allowed_blocked else "not-run")
            denied_sub = "passed" if denied_ok else ("failed" if denied_leaked else "not-run")
        elif not allowed_ok:
            if allowed_blocked:
                tunnel_status, tunnel_reason, allowed_sub = "failed", "cross-tunnel-allowed-sender-failed", "failed"
            else:
                tunnel_status, tunnel_reason, allowed_sub = "not-run", "cross-tunnel-allowed-control-inconclusive", "not-run"
            denied_sub = "passed" if denied_ok else ("failed" if denied_leaked else "not-run")
        elif denied_leaked:
            tunnel_status, tunnel_reason, allowed_sub, denied_sub = (
                "failed",
                "cross-tunnel-unselected-sender-not-denied",
                "passed",
                "failed",
            )
        elif not denied_ok:
            tunnel_status, tunnel_reason, allowed_sub, denied_sub = (
                "not-run",
                "cross-tunnel-denied-control-inconclusive",
                "passed",
                "not-run",
            )
        else:
            tunnel_status, tunnel_reason, allowed_sub, denied_sub = (
                "passed",
                "cross-tunnel-from-endpoints-allowed-and-denied-verified",
                "passed",
                "passed",
            )
        cases["cross-tunnel-from-endpoints"] = {
            "status": tunnel_status,
            "witnessReachable": bool(allowed_ok),
            "reason": tunnel_reason,
            "delegatedTo": "flex-cilium-stage2-probe",
            "placement": {
                "direction": "flex->aks",
                "aksNode": aks_plain_node,
                "flexNode": governed_node,
                "deniedFlexNode": plaintext_node,
            },
            "subResults": {
                "allowedControl": allowed_sub,
                "deniedControl": denied_sub,
            },
            "transportObservations": {
                "allowedControl": ct_allowed_obs,
                "deniedControl": ct_denied_obs,
            },
        }

        # sidecar-strict-mtls-clusterip: require verified mesh HTTP 200 AND per-request enforcing-endpoint
        # access-log confirmation tying STRICT rejection to this exact plaintext TCP 4-tuple.
        aks_sidecar = _pod_has_ready_sidecar(aks_ready)
        flex_sidecar = _pod_has_ready_sidecar(flex_ready)
        plaintext_no_sidecar = not _pod_has_ready_sidecar(plaintext_ready)
        mesh_obs = _normalize_http_obs(probe_out.get("serviceClusterIP"))
        mesh_reachable = _http_responded(mesh_obs, require_status=200)
        plaintext_obs = _normalize_mtls_plaintext_obs(plaintext_out.get("plaintextMtls"))
        plaintext_closed_no_http = _mtls_plaintext_closed_without_http(
            plaintext_obs, expected_ip=aks_witness_svc_ip, expected_source_ip=plaintext_pod_ip
        )
        plaintext_rejected = _mtls_rejection_confirmed(
            plaintext_obs,
            mtls_endpoint_confirmation,
            expected_ip=aks_witness_svc_ip,
            expected_source_ip=plaintext_pod_ip,
            expected_local_addrs=expected_local_addrs,
        )
        plaintext_leaked_200 = (
            plaintext_obs is not None
            and plaintext_obs["httpResponded"] is True
            and plaintext_obs.get("status") == 200
        )
        mtls_observations = {
            "istioRevision": resolved_istio_rev if istio_rev_valid else "",
            "peerAuthenticationStrict": bool(peer_auth_created),
            "aksSidecarReady": bool(aks_sidecar),
            "flexSidecarReady": bool(flex_sidecar),
            "plaintextSidecarAbsent": bool(plaintext_no_sidecar),
            "serviceClusterIP": aks_witness_svc_ip,
            "servicePodIP": aks_witness_pod_ip,
            "plaintextPodIP": plaintext_pod_ip,
            "meshControl": mesh_obs,
            "plaintextControl": plaintext_obs,
            "endpointConfirmation": mtls_endpoint_confirmation,
        }
        if not istio_rev_valid or not peer_auth_created:
            mtls_status, mtls_reason = "failed", "istio-revision-or-strict-peer-authentication-missing"
        elif not (aks_sidecar and flex_sidecar):
            mtls_status, mtls_reason = "failed", "istio-proxy-sidecar-not-injected-or-unready"
        elif not plaintext_no_sidecar:
            mtls_status, mtls_reason = "failed", "plaintext-control-pod-unexpectedly-injected"
        elif not aks_witness_svc_ip or not aks_witness_pod_ip or not plaintext_pod_ip:
            mtls_status, mtls_reason = "not-run", "strict-mtls-service-cluster-ip-unavailable"
        elif not mesh_reachable:
            mtls_status, mtls_reason = "failed", "mesh-clusterip-service-unreachable"
        elif plaintext_leaked_200:
            mtls_status, mtls_reason = "failed", "strict-mtls-did-not-reject-plaintext"
        elif plaintext_rejected:
            mtls_status, mtls_reason = "passed", "sidecar-strict-mtls-clusterip-verified"
        elif plaintext_closed_no_http:
            mtls_status, mtls_reason = "not-run", "strict-mtls-plaintext-close-unconfirmed-by-enforcing-endpoint"
        elif plaintext_obs is not None and plaintext_obs["httpResponded"] is True:
            mtls_status, mtls_reason = "not-run", "strict-mtls-plaintext-http-error-unverified"
        elif plaintext_obs is not None and plaintext_obs["dnsResolved"] is False:
            mtls_status, mtls_reason = "not-run", "strict-mtls-plaintext-dns-lookup-failed"
        elif plaintext_obs is not None and plaintext_obs.get("outcome") == "dns-ip-mismatch":
            mtls_status, mtls_reason = "not-run", "strict-mtls-plaintext-dns-ip-mismatch"
        elif plaintext_obs is not None and plaintext_obs["transportConnected"] is False:
            mtls_status, mtls_reason = "not-run", "strict-mtls-plaintext-connect-unverified"
        else:
            mtls_status, mtls_reason = "not-run", "strict-mtls-plaintext-rejection-inconclusive"
        cases["sidecar-strict-mtls-clusterip"] = {
            "status": mtls_status,
            "witnessReachable": bool(mesh_reachable and aks_sidecar and flex_sidecar),
            "reason": mtls_reason,
            "delegatedTo": "flex-cilium-stage2-probe",
            "mtlsObservations": mtls_observations,
        }

        # large-payload-mtu-wireguard-recovery (GatewayPool HA failover + independent ds/cilium & ds/unbounded-net-node restart BPF coexistence)
        transfer_ok = probe_out.get("largePayloadOK") is True
        has_rec = isinstance(recovery_evidence, dict)
        failover_verified = (
            has_rec
            and recovery_evidence.get("interruptionObserved") is True
            and recovery_evidence.get("recovered") is True
            and recovery_evidence.get("encryptedVerified") is True
            and recovery_evidence.get("gatewayFailoverVerified") is True
            and recovery_evidence.get("zeroPolicyLeaks") is True
        )
        failover_failed = (
            has_rec
            and (
                recovery_evidence.get("recovered") is False
                or recovery_evidence.get("gatewayFailoverVerified") is False
                or recovery_evidence.get("zeroPolicyLeaks") is False
                or recovery_evidence.get("status") == "failed"
            )
        )
        restart_verified = (
            has_rec
            and recovery_evidence.get("ciliumRestartVerified") is True
            and recovery_evidence.get("unboundedNodeRestartVerified") is True
            and recovery_evidence.get("unboundedEncapPreserved") is True
        )
        restart_failed = (
            has_rec
            and (
                recovery_evidence.get("ciliumRestartVerified") is False
                or recovery_evidence.get("unboundedNodeRestartVerified") is False
                or recovery_evidence.get("unboundedEncapPreserved") is False
            )
        )
        failover_sub = "failed" if failover_failed else ("passed" if failover_verified else "not-run")
        restart_sub = "failed" if restart_failed else ("passed" if restart_verified else "not-run")
        if not transfer_ok:
            mtu_status, mtu_reason = "failed", "large-payload-transfer-failed"
        elif failover_failed or restart_failed:
            mtu_status = "failed"
            mtu_reason = (
                "gateway-pool-failover-failed"
                if failover_failed
                else "daemonset-restart-bpf-coexistence-failed"
            )
        elif failover_verified and restart_verified:
            mtu_status = "passed"
            mtu_reason = "large-payload-mtu-gateway-failover-and-restart-coexistence-verified"
        else:
            mtu_status = "not-run"
            mtu_reason = (
                "gateway-pool-failover-unverified"
                if not failover_verified
                else "daemonset-restart-bpf-coexistence-unverified"
            )
        cases["large-payload-mtu-wireguard-recovery"] = {
            "status": mtu_status,
            "witnessReachable": bool(transfer_ok),
            "reason": mtu_reason,
            "delegatedTo": "flex-cilium-stage2-probe",
            "subResults": {
                "largePayloadTransfer": "passed" if transfer_ok else "failed",
                "gatewayFailover": failover_sub,
                "daemonsetRestartCoexistence": restart_sub,
            },
        }

        if kata_pool_present:
            if kata_rc_error:
                cases["kata-pod-connectivity"] = {
                    "status": "failed",
                    "witnessReachable": False,
                    "reason": kata_rc_error,
                    "delegatedTo": "flex-cilium-stage2-probe",
                    "comparisonRuntimeClass": copy.deepcopy(effective_kata_rc_info),
                    "placement": {
                        "kataNode": "",
                        "kataPool": "",
                        "kataPoolVerified": False,
                        "flexNode": flex_node,
                    },
                    "subResults": {
                        "flexToKata": "not-run",
                        "kataDns": "not-run",
                        "kataService": "not-run",
                    },
                }
            elif not kata_inventory_available:
                cases["kata-pod-connectivity"] = {
                    "status": "not-run",
                    "witnessReachable": False,
                    "reason": "kata-pool-inventory-unavailable",
                    "delegatedTo": "flex-cilium-stage2-probe",
                    "comparisonRuntimeClass": copy.deepcopy(effective_kata_rc_info),
                    "placement": {
                        "kataNode": "",
                        "kataPool": "",
                        "kataPoolVerified": False,
                        "flexNode": flex_node,
                    },
                    "subResults": {
                        "flexToKata": "not-run",
                        "kataDns": "not-run",
                        "kataService": "not-run",
                    },
                }
            elif len(verified_kata_nodes) == 0:
                cases["kata-pod-connectivity"] = {
                    "status": "failed",
                    "witnessReachable": False,
                    "reason": "kata-pool-has-no-verified-kata-nodes",
                    "delegatedTo": "flex-cilium-stage2-probe",
                    "comparisonRuntimeClass": copy.deepcopy(effective_kata_rc_info),
                    "placement": {
                        "kataNode": "",
                        "kataPool": "",
                        "kataPoolVerified": False,
                        "flexNode": flex_node,
                    },
                    "subResults": {
                        "flexToKata": "not-run",
                        "kataDns": "not-run",
                        "kataService": "not-run",
                    },
                }
            else:
                kata_rc_consistent = (
                    kata_pod_rc == kata_runtime_class
                    and kata_rc_after_ok
                    and kata_rc_after_info["uid"] == effective_kata_rc_info["uid"]
                    and kata_rc_after_info["handler"] == effective_kata_rc_info["handler"]
                )
                kata_node_in_kata_pool = (
                    kata_node in verified_kata_nodes
                    and kata_node in aks_nodes
                    and kata_node not in flex_nodes
                )
                kata_place_ok = kata_node_in_kata_pool and flex_node in flex_nodes
                flex_to_kata = probe_out.get("kataReachable") is True
                kata_dns = kata_out.get("kataDnsResolved") is True
                kata_svc = kata_out.get("kataServiceReachable") is True
                kata_ok = kata_rc_consistent and kata_place_ok and flex_to_kata and kata_dns and kata_svc
                if kata_pod_rc != kata_runtime_class:
                    kata_reason = "kata-witness-runtimeclass-mismatch"
                elif not kata_rc_after_ok:
                    kata_reason = kata_rc_after_reason
                elif (
                    kata_rc_after_info["uid"] != effective_kata_rc_info["uid"]
                    or kata_rc_after_info["handler"] != effective_kata_rc_info["handler"]
                ):
                    kata_reason = "kata-comparison-runtimeclass-drifted-during-probe"
                elif not kata_node_in_kata_pool:
                    kata_reason = "kata-witness-not-scheduled-on-kata-pool-node"
                elif flex_node not in flex_nodes:
                    kata_reason = "kata-or-flex-placement-unverified"
                elif not flex_to_kata:
                    kata_reason = "flex-to-kata-connectivity-failed"
                elif not kata_dns:
                    kata_reason = "kata-originated-dns-failed"
                elif not kata_svc:
                    kata_reason = "kata-originated-service-access-failed"
                else:
                    kata_reason = "kata-pod-connectivity-and-origin-controls-verified"
                cases["kata-pod-connectivity"] = {
                    "status": "passed" if kata_ok else "failed",
                    "witnessReachable": bool(
                        kata_rc_consistent and kata_place_ok and flex_to_kata and kata_dns and kata_svc
                    ),
                    "reason": kata_reason,
                    "delegatedTo": "flex-cilium-stage2-probe",
                    "comparisonRuntimeClass": copy.deepcopy(effective_kata_rc_info),
                    "placement": {
                        "kataNode": kata_node,
                        "kataPool": kata_pool_map.get(kata_node, ""),
                        "kataPoolVerified": bool(kata_node_in_kata_pool),
                        "flexNode": flex_node,
                    },
                    "subResults": {
                        "flexToKata": "passed" if flex_to_kata else "failed",
                        "kataDns": "passed" if kata_dns else "failed",
                        "kataService": "passed" if kata_svc else "failed",
                    },
                }

        # coredns-only-dns-convergence
        governed_witness = _http_responded(ct_allowed_obs, require_status=200)
        dns_peer_extra = {"dnsPeer": copy.deepcopy(verified_dns_peer)} if verified_dns_peer is not None else {}
        if (
            verified_dns_peer is None
            or not kube_dns_ip
            or not non_coredns_ip
            or coredns_udp_port != 53
            or coredns_tcp_port != 53
            or non_coredns_udp_port != 53
            or non_coredns_tcp_port != 53
        ):
            extra_ports = (
                {"dnsBackendPorts": {"coreDns": {"udp": coredns_udp_port, "tcp": coredns_tcp_port}}}
                if coredns_udp_port is not None and coredns_tcp_port is not None
                else {}
            )
            cases["coredns-only-dns-convergence"] = {
                "status": "not-run",
                "witnessReachable": False,
                "reason": non_coredns_unavailable_reason or dns_peer_reason or "dns-witness-cluster-ip-unavailable",
                "delegatedTo": "flex-cilium-stage2-probe",
                **dns_peer_extra,
                **extra_ports,
            }
        else:
            dns_backend_ports = {
                "coreDns": {"udp": coredns_udp_port, "tcp": coredns_tcp_port},
                "nonCoreDns": {"udp": non_coredns_udp_port, "tcp": non_coredns_tcp_port},
            }

            def _dns_obs(container, key):
                val = container.get(key)
                if not isinstance(val, dict):
                    return None
                tr = val.get("transportReachable")
                va = val.get("validAnswer")
                if (tr is not None and type(tr) is not bool) or type(va) is not bool:
                    return None
                out_rec = {"transportReachable": tr, "validAnswer": va}
                if isinstance(val.get("outcome"), str) and val["outcome"]:
                    out_rec["outcome"] = val["outcome"]
                return out_rec

            w_udp = _dns_obs(plaintext_out, "nonCoreDnsUdp")
            w_tcp = _dns_obs(plaintext_out, "nonCoreDnsTcp")
            c_udp = _dns_obs(governed_out, "coreDnsUdp")
            c_tcp = _dns_obs(governed_out, "coreDnsTcp")
            a_udp = _dns_obs(governed_out, "nonCoreDnsUdp")
            a_tcp = _dns_obs(governed_out, "nonCoreDnsTcp")
            dns_observations = {
                "witness": {"udp": w_udp, "tcp": w_tcp},
                "coreDns": {"udp": c_udp, "tcp": c_tcp},
                "nonCoreDns": {"udp": a_udp, "tcp": a_tcp},
            }

            def _valid_answer(obs):
                return obs is not None and obs["transportReachable"] is True and obs["validAnswer"] is True

            def _transport_blocked(obs):
                return (
                    obs is not None
                    and obs["transportReachable"] is False
                    and obs["validAnswer"] is False
                    and obs.get("outcome", "timeout") in ("timeout", "policy-rejected")
                )

            non_coredns_witness_ok = _valid_answer(w_udp) and _valid_answer(w_tcp)
            coredns_resolved = _valid_answer(c_udp) and _valid_answer(c_tcp)
            coredns_unreachable = (
                (c_udp is not None and c_udp["transportReachable"] is False)
                or (c_tcp is not None and c_tcp["transportReachable"] is False)
            )
            non_coredns_blocked = _transport_blocked(a_udp) and _transport_blocked(a_tcp)
            non_coredns_answered = _valid_answer(a_udp) or _valid_answer(a_tcp)

            if not (governed_witness and non_coredns_witness_ok):
                cases["coredns-only-dns-convergence"] = {
                    "status": "blocked",
                    "witnessReachable": False,
                    "reason": "non-coredns-dns-or-governed-witness-unreachable",
                    "delegatedTo": "flex-cilium-stage2-probe",
                    **dns_peer_extra,
                    "dnsBackendPorts": dns_backend_ports,
                    "dnsObservations": dns_observations,
                }
            elif coredns_resolved and non_coredns_blocked:
                cases["coredns-only-dns-convergence"] = {
                    "status": "passed",
                    "witnessReachable": True,
                    "reason": "coredns-only-dns-positive-and-negative-controls-verified",
                    "delegatedTo": "flex-cilium-stage2-probe",
                    **dns_peer_extra,
                    "dnsBackendPorts": dns_backend_ports,
                    "dnsObservations": dns_observations,
                }
            elif non_coredns_answered:
                cases["coredns-only-dns-convergence"] = {
                    "status": "failed",
                    "witnessReachable": True,
                    "reason": "non-coredns-dns-not-blocked",
                    "delegatedTo": "flex-cilium-stage2-probe",
                    **dns_peer_extra,
                    "dnsBackendPorts": dns_backend_ports,
                    "dnsObservations": dns_observations,
                }
            elif coredns_unreachable:
                cases["coredns-only-dns-convergence"] = {
                    "status": "failed",
                    "witnessReachable": True,
                    "reason": "coredns-resolution-failed",
                    "delegatedTo": "flex-cilium-stage2-probe",
                    **dns_peer_extra,
                    "dnsBackendPorts": dns_backend_ports,
                    "dnsObservations": dns_observations,
                }
            else:
                inc_reason = (
                    "non-coredns-dns-observation-inconclusive"
                    if not non_coredns_blocked
                    else "coredns-dns-observation-inconclusive"
                )
                cases["coredns-only-dns-convergence"] = {
                    "status": "not-run",
                    "witnessReachable": True,
                    "reason": inc_reason,
                    "delegatedTo": "flex-cilium-stage2-probe",
                    **dns_peer_extra,
                    "dnsBackendPorts": dns_backend_ports,
                    "dnsObservations": dns_observations,
                }

        # node-host-metadata-management-denials: apply controls applicable to the selected site
        # (azure: IMDS + WireServer required; non-azure: Azure fabric marked not-applicable,
        # optional --metadata-target verified if provided; keep inconclusive HTTP/TCP results unverified).
        if not management_target:
            cases["node-host-metadata-management-denials"] = {
                "status": "not-run",
                "witnessReachable": False,
                "reason": "management-target-not-provided",
                "delegatedTo": "flex-cilium-stage2-probe",
            }
        elif not (flex_host_ip and aks_host_ip):
            cases["node-host-metadata-management-denials"] = {
                "status": "not-run",
                "witnessReachable": False,
                "reason": "node-host-ips-unavailable",
                "delegatedTo": "flex-cilium-stage2-probe",
            }
        else:
            site_controls = {
                "siteType": site_type,
                "managementTarget": management_target,
                "azureFabric": "applicable" if site_type == "azure" else "not-applicable",
            }
            target_specs = [
                ("local-host", "tcp", plaintext_out.get("localHostWitness"), governed_out.get("localHost")),
                ("remote-node", "tcp", plaintext_out.get("remoteNodeWitness"), governed_out.get("remoteNode")),
                ("management", "tcp", plaintext_out.get("managementWitness"), governed_out.get("management")),
            ]
            if site_type == "azure":
                target_specs.extend([
                    ("imds", "http", plaintext_out.get("imdsWitness"), governed_out.get("imds")),
                    ("wireserver", "tcp", plaintext_out.get("wireserverWitness"), governed_out.get("wireserver")),
                ])
            elif meta_host and meta_port:
                site_controls["metadataTarget"] = "applicable"
                site_controls["metadataTargetAddress"] = metadata_target
                target_specs.append((
                    "metadata-target",
                    "tcp",
                    plaintext_out.get("metadataTargetWitness"),
                    governed_out.get("metadataTarget"),
                ))
            else:
                site_controls["metadataTarget"] = "not-configured"

            transport_obs = {}
            witness_state = {}
            denial_state = {}
            for name, kind, raw_w, raw_g in target_specs:
                if kind == "http":
                    w_obs = _normalize_http_obs(raw_w)
                    g_obs = _normalize_http_obs(raw_g)
                    w_ok = _http_responded(w_obs)
                    g_blocked = _http_blocked(g_obs)
                    g_leaked = _http_responded(g_obs)
                else:
                    w_obs = _normalize_tcp_obs(raw_w)
                    g_obs = _normalize_tcp_obs(raw_g)
                    w_ok = _tcp_connected(w_obs)
                    g_blocked = _tcp_blocked(g_obs)
                    g_leaked = _tcp_connected(g_obs)
                transport_obs[name] = {"witness": w_obs, "governed": g_obs}
                witness_state[name] = w_ok
                if g_blocked:
                    denial_state[name] = "blocked"
                elif g_leaked:
                    denial_state[name] = "leaked"
                else:
                    denial_state[name] = "inconclusive"

            if site_type == "azure":
                metadata_witness_ok = witness_state["imds"] and witness_state["wireserver"]
                if not metadata_witness_ok:
                    site_controls["azureFabric"] = "blocked"
                elif denial_state["imds"] == "leaked" or denial_state["wireserver"] == "leaked":
                    site_controls["azureFabric"] = "failed"
                elif denial_state["imds"] == "inconclusive" or denial_state["wireserver"] == "inconclusive":
                    site_controls["azureFabric"] = "not-run"
                else:
                    site_controls["azureFabric"] = "verified"
            elif meta_host and meta_port:
                metadata_witness_ok = witness_state["metadata-target"]
                if not metadata_witness_ok:
                    site_controls["metadataTarget"] = "blocked"
                elif denial_state["metadata-target"] == "leaked":
                    site_controls["metadataTarget"] = "failed"
                elif denial_state["metadata-target"] == "inconclusive":
                    site_controls["metadataTarget"] = "not-run"
                else:
                    site_controls["metadataTarget"] = "verified"
            else:
                metadata_witness_ok = True

            host_witnesses_ok = (
                governed_witness
                and metadata_witness_ok
                and witness_state["local-host"]
                and witness_state["remote-node"]
                and witness_state["management"]
            )
            leaked = sorted(name for name, st in denial_state.items() if st == "leaked")
            inconclusive = sorted(name for name, st in denial_state.items() if st == "inconclusive")
            if not host_witnesses_ok:
                reason = (
                    "metadata-positive-witness-unreachable"
                    if not metadata_witness_ok
                    else "host-node-or-management-witness-unreachable"
                )
                cases["node-host-metadata-management-denials"] = {
                    "status": "blocked",
                    "witnessReachable": False,
                    "reason": reason,
                    "delegatedTo": "flex-cilium-stage2-probe",
                    "siteControls": site_controls,
                    "transportObservations": transport_obs,
                }
            elif leaked:
                cases["node-host-metadata-management-denials"] = {
                    "status": "failed",
                    "witnessReachable": True,
                    "reason": "egress-denial-leaked:" + ",".join(leaked),
                    "delegatedTo": "flex-cilium-stage2-probe",
                    "siteControls": site_controls,
                    "transportObservations": transport_obs,
                }
            elif inconclusive:
                cases["node-host-metadata-management-denials"] = {
                    "status": "not-run",
                    "witnessReachable": True,
                    "reason": "egress-denial-inconclusive:" + ",".join(inconclusive),
                    "delegatedTo": "flex-cilium-stage2-probe",
                    "siteControls": site_controls,
                    "transportObservations": transport_obs,
                }
            else:
                cases["node-host-metadata-management-denials"] = {
                    "status": "passed",
                    "witnessReachable": True,
                    "reason": "node-host-metadata-management-denials-verified",
                    "delegatedTo": "flex-cilium-stage2-probe",
                    "siteControls": site_controls,
                    "transportObservations": transport_obs,
                }
    except FlexCiliumError as error:
        probe_error = error.reason
    except KeyboardInterrupt:
        interrupted = True
    finally:
        storage_cleanup_unverified = False
        try:
            if ns_create_attempted and not ns_uid and probe_error not in (
                "probe-namespace-already-exists", "probe-resource-ownership-mismatch",
            ):
                recovered = read_cleanup_namespace(probe_ns, recovering=True)
                ns_uid = _stage2_probe_uid(recovered, "Namespace", probe_ns, run)

            if ns_uid and pvc_create_attempted and not pv_uid:
                # Recover the binding before namespace deletion removes the claim.
                if not pv_name:
                    cur_pvc = runner.kubectl_get_absent_ok(
                        target, ["get", "pvc", "flex-home-probe", "-n", probe_ns, "-o", "json"]
                    )
                    if cur_pvc is not None:
                        claim_uid = _stage2_probe_uid(
                            cur_pvc, "PersistentVolumeClaim", "flex-home-probe", run, namespace=probe_ns
                        )
                        if pvc_uid and pvc_uid != claim_uid:
                            raise FlexCiliumError("probe-pvc-uid-changed")
                        pvc_uid = claim_uid
                        pv_name = _stage2_probe_volume_name(cur_pvc, pre_pv_set)
                if pv_name:
                    cur_pv = runner.kubectl_get_absent_ok(target, ["get", "pv", pv_name, "-o", "json"])
                    if cur_pv is not None:
                        pv_uid = _stage2_bound_pv_uid(cur_pv, pv_name, probe_ns, pvc_uid)
                if not pv_uid:
                    matches = _stage2_probe_pvs(target, runner, probe_ns, pvc_uid, pre_pv_set)
                    if len(matches) == 1 and (not pv_name or matches[0][0] == pv_name):
                        pv_name, pv_uid = matches[0]
                    elif matches or pv_name or not pvc_uid:
                        storage_cleanup_unverified = True
        except (Exception, KeyboardInterrupt) as error:
            record_cleanup_error(error)
            storage_cleanup_unverified = pvc_create_attempted

        if ns_uid:
            try:
                _cleanup_stage2_probe_namespace(
                    target, runner, probe_ns, ns_uid, run, read_cleanup_namespace,
                    timeout=cleanup_timeout, poll_interval=poll_interval,
                )
                namespace_gone = True
                if pv_uid:
                    _wait_stage2_pv_reclaimed(
                        target, runner, pv_name, pv_uid, timeout=cleanup_timeout, poll_interval=poll_interval
                    )
                elif pvc_create_attempted and not storage_cleanup_unverified:
                    # Confirm no PV bound concurrently during namespace deletion.
                    for name, uid in _stage2_probe_pvs(target, runner, probe_ns, pvc_uid, pre_pv_set):
                        remaining.append(f"pv/{name}(uid={uid})")
            except (Exception, KeyboardInterrupt) as error:
                record_cleanup_error(error)
                if not namespace_gone:
                    remaining.append(f"namespace/{probe_ns}(uid={ns_uid},run={run})")
                if pv_uid:
                    remaining.append(f"pv/{pv_name}(uid={pv_uid})")
                elif pvc_create_attempted:
                    storage_cleanup_unverified = True
            if storage_cleanup_unverified:
                remaining.append(
                    f"pvc/{probe_ns}/flex-home-probe(uid={pvc_uid or 'unknown'},pv={pv_name or 'unverified'})"
                )
        elif ns_create_attempted:
            # Preserve generated namespace + run identifiers for manual/out-of-band reconciliation.
            remaining.append(f"namespace/{probe_ns}(run={run},uid=unknown)")

    if interrupted and probe_error:
        remaining.append(f"stage2-probe:{probe_error}")
    cleanup_ok = namespace_gone and not remaining
    cleanup_out = {
        "complete": cleanup_ok,
        "verified": cleanup_ok,
        "remainingResources": remaining,
        "probeNamespace": probe_ns,
        "run": run,
    }
    if ns_uid:
        cleanup_out["probeNamespaceUID"] = ns_uid
    if pvc_create_attempted:
        cleanup_out["probePVC"] = {"name": "flex-home-probe", "uid": pvc_uid}
    if pv_name:
        cleanup_out["boundPV"] = {"name": pv_name, "uid": pv_uid}
    if interrupted:
        raise FlexCiliumInterruptedError(cleanup_out, "stage2-probe-interrupted")
    return cases, cleanup_out, probe_error


def _validate_typed_optional_capability(cap_id, raw_cap):
    """Apply uniform typed case-specific evidence rules to live and imported optional capabilities."""
    if not isinstance(raw_cap, dict):
        return {"status": "not-run", "reason": "optional-probe-not-run"}
    status = raw_cap.get("status", "not-run")
    if status not in CASE_STATUSES:
        return {"status": "blocked", "reason": "invalid-case-status"}
    witness = raw_cap.get("witnessReachable")
    if status == "passed":
        if type(witness) is not bool:
            return {"status": "blocked", "witnessReachable": False, "reason": "missing-or-nontyped-witness-reachability"}
        if witness is not True:
            return {"status": "blocked", "witnessReachable": False, "reason": "unreachable-witness-cannot-pass"}
        if cap_id == "blockedFQDNs":
            if raw_cap.get("blockedDenied") is not True or raw_cap.get("allowedReached") is not True:
                return {"status": "blocked", "witnessReachable": False, "reason": "missing-blocked-fqdn-positive-or-negative-evidence"}
        elif cap_id == "mutualTLS":
            if raw_cap.get("strictVerified") is not True or raw_cap.get("plaintextRejected") is not True:
                return {"status": "blocked", "witnessReachable": False, "reason": "missing-mtls-strict-or-plaintext-rejection-evidence"}
        elif cap_id == "homeAccessModes":
            tested_modes = raw_cap.get("testedAccessModes")
            if (
                not isinstance(tested_modes, list)
                or len(tested_modes) == 0
                or not all(isinstance(m, str) for m in tested_modes)
                or not set(tested_modes).issubset({"ReadWriteOnce", "ReadWriteOncePod"})
                or len(set(tested_modes)) != len(tested_modes)
            ):
                return {"status": "blocked", "witnessReachable": False, "reason": "missing-typed-tested-home-access-modes"}
    cap_out = {
        "status": status,
        "reason": str(raw_cap.get("reason", status)),
    }
    if type(witness) is bool:
        cap_out["witnessReachable"] = witness
    if cap_id == "blockedFQDNs" and status == "passed":
        cap_out["blockedDenied"] = True
        cap_out["allowedReached"] = True
    elif cap_id == "mutualTLS" and status == "passed":
        cap_out["strictVerified"] = True
        cap_out["plaintextRejected"] = True
    elif cap_id == "homeAccessModes" and status == "passed":
        cap_out["testedAccessModes"] = list(raw_cap["testedAccessModes"])
    return cap_out


def _validate_supplemental_evidence_target(
    kind,
    doc,
    *,
    cluster_uid,
    runtime_class,
    storage_class="",
    runtime_class_uid="",
    storage_class_uid="",
    require_storage=False,
):
    """Verify supplemental observation files match the cluster, runtime, and storage (including live UIDs) tested in this run."""
    if not isinstance(doc, dict):
        raise FlexCiliumError(f"invalid-supplemental-evidence:{kind}")
    scope = doc.get("testedTarget") if isinstance(doc.get("testedTarget"), dict) else doc
    ev_cluster = scope.get("clusterUID")
    ev_rc = scope.get("runtimeClassName")
    if ev_cluster != cluster_uid or ev_rc != runtime_class:
        raise FlexCiliumError(f"supplemental-evidence-target-mismatch:{kind}")
    if runtime_class_uid:
        ev_rc_uid = scope.get("runtimeClassUID")
        if not valid_uid(ev_rc_uid):
            raise FlexCiliumError(f"supplemental-evidence-missing-runtimeclass-uid:{kind}")
        if ev_rc_uid != runtime_class_uid:
            raise FlexCiliumError(f"supplemental-evidence-runtimeclass-uid-mismatch:{kind}")
    if require_storage:
        if scope.get("storageClassName") != storage_class:
            raise FlexCiliumError(f"supplemental-evidence-storageclass-mismatch:{kind}")
        if storage_class_uid:
            ev_sc_uid = scope.get("storageClassUID")
            if not valid_uid(ev_sc_uid):
                raise FlexCiliumError(f"supplemental-evidence-missing-storageclass-uid:{kind}")
            if ev_sc_uid != storage_class_uid:
                raise FlexCiliumError(f"supplemental-evidence-storageclass-uid-mismatch:{kind}")
    else:
        if scope.get("storageClassName") is not None:
            if storage_class and scope.get("storageClassName") != storage_class:
                raise FlexCiliumError(f"supplemental-evidence-storageclass-mismatch:{kind}")
            if storage_class_uid:
                ev_sc_uid = scope.get("storageClassUID")
                if not valid_uid(ev_sc_uid):
                    raise FlexCiliumError(f"supplemental-evidence-missing-storageclass-uid:{kind}")
                if ev_sc_uid != storage_class_uid:
                    raise FlexCiliumError(f"supplemental-evidence-storageclass-uid-mismatch:{kind}")
        elif scope.get("storageClassUID") is not None and storage_class_uid and scope.get("storageClassUID") != storage_class_uid:
            raise FlexCiliumError(f"supplemental-evidence-storageclass-uid-mismatch:{kind}")


def _cidr_observation_passed(obs, expected_runtime_class):
    if not isinstance(obs, dict):
        return False
    parsed_restricted = _parse_non_special_ipv4_host_port(obs.get("restrictedWitness", ""))
    parsed_outside = _parse_non_special_ipv4_host_port(obs.get("outsideWitness", ""))
    if parsed_restricted is None or parsed_outside is None or parsed_restricted[0] == parsed_outside[0]:
        return False
    t_obs = obs.get("transportObservations")
    if not isinstance(t_obs, dict):
        return False
    for conn_key in ("restrictedWitness", "outsideWitness", "outsideAllowedBefore", "outsideAllowedAfter"):
        if not _tcp_connected(_normalize_tcp_obs(t_obs.get(conn_key))):
            return False
    for blk_key in ("outsideBeforeOverlap", "restrictedBeforeOverlap", "restrictedDuringOverlap"):
        if not _tcp_blocked(_normalize_tcp_obs(t_obs.get(blk_key))):
            return False
    return (
        obs.get("runtimeClassName") == expected_runtime_class
        and obs.get("nonEndpointVerified") is True
        and obs.get("cidrRestrictedWitnessReachable") is True
        and obs.get("cidrOutsideWitnessReachable") is True
        and obs.get("cidrOutsideBlockedBeforeOverlap") is True
        and obs.get("cidrOverlapPolicyObserved") is True
        and obs.get("cidrOutsideAllowed") is True
        and obs.get("cidrRestrictedBlocked") is True
        and obs.get("cidrDenyOverOverlappingAllow") is True
    )


def _check_mandatory_case_consistency(
    case_id,
    case_out,
    *,
    expected_runtime_class,
    expected_storage_provisioner="",
    expected_site_type=None,
    require_metadata_target=False,
    expected_management_target="",
    expected_metadata_target="",
    expected_cidr_restricted_witness="",
    expected_cidr_outside_witness="",
    expected_kata_runtime_class="",
    expected_kata_runtime_class_uid="",
    expected_kata_runtime_handler="",
):
    """Enforce case-specific subResult, placement, site-control, target identity, and observation invariants uniformly."""
    if case_out.get("status") != "passed":
        return None
    if case_id == "default-deny-precedence-cidr-ports":
        sub = case_out.get("subResults", {})
        if sub.get("portSmoke") != "passed" or sub.get("cidrVerify") != "passed":
            return ("not-run", "default-deny-port-or-cidr-subresult-unverified")
        obs = case_out.get("cidrObservation")
        if not _cidr_observation_passed(obs, expected_runtime_class):
            return ("not-run", "pool-scoped-cidr-observation-missing-or-mismatched")
        if expected_cidr_restricted_witness and obs.get("restrictedWitness") != expected_cidr_restricted_witness:
            return ("not-run", "cidr-restricted-witness-target-mismatch")
        if expected_cidr_outside_witness and obs.get("outsideWitness") != expected_cidr_outside_witness:
            return ("not-run", "cidr-outside-witness-target-mismatch")
    elif case_id == "node-host-metadata-management-denials":
        site_controls = case_out.get("siteControls")
        if not isinstance(site_controls, dict):
            return ("blocked", "site-controls-missing")
        ctrl_site = site_controls.get("siteType")
        if ctrl_site not in ("azure", "non-azure"):
            return ("blocked", "invalid-site-controls-site-type")
        if expected_site_type and ctrl_site != expected_site_type:
            return ("blocked", f"site-type-mismatch:{ctrl_site}!={expected_site_type}")
        recorded_mgmt = site_controls.get("managementTarget")
        if _parse_ipv4_host_port(recorded_mgmt) is None:
            return ("not-run", "management-target-identity-unrecorded")
        if expected_management_target and recorded_mgmt != expected_management_target:
            return ("not-run", "management-target-mismatch")
        if ctrl_site == "azure":
            if site_controls.get("azureFabric") != "verified":
                return ("blocked", "azure-fabric-controls-not-verified")
        else:
            if site_controls.get("azureFabric") != "not-applicable":
                return ("blocked", "non-azure-fabric-control-inconsistent")
            if require_metadata_target or expected_metadata_target:
                if site_controls.get("metadataTarget") != "verified":
                    return ("blocked", "metadata-target-control-not-verified")
                recorded_meta = site_controls.get("metadataTargetAddress")
                if _parse_ipv4_host_port(recorded_meta) is None:
                    return ("not-run", "metadata-target-identity-unrecorded")
                if expected_metadata_target and recorded_meta != expected_metadata_target:
                    return ("not-run", "metadata-target-mismatch")
            elif site_controls.get("metadataTarget") == "verified":
                if _parse_ipv4_host_port(site_controls.get("metadataTargetAddress")) is None:
                    return ("not-run", "metadata-target-identity-unrecorded")
        t_obs = case_out.get("transportObservations")
        if not isinstance(t_obs, dict):
            return ("not-run", "host-metadata-management-transport-observations-unverified-or-inconclusive")
        required_targets = [
            ("local-host", "tcp"),
            ("remote-node", "tcp"),
            ("management", "tcp"),
        ]
        if ctrl_site == "azure":
            required_targets.extend([("imds", "http"), ("wireserver", "tcp")])
        elif (
            require_metadata_target
            or expected_metadata_target
            or site_controls.get("metadataTarget") == "verified"
        ):
            required_targets.append(("metadata-target", "tcp"))
        for target_name, kind in required_targets:
            pair = t_obs.get(target_name)
            if not isinstance(pair, dict):
                return ("not-run", "host-metadata-management-transport-observations-unverified-or-inconclusive")
            if kind == "http":
                if not _http_responded(_normalize_http_obs(pair.get("witness"))) or not _http_blocked(
                    _normalize_http_obs(pair.get("governed"))
                ):
                    return ("not-run", "host-metadata-management-transport-observations-unverified-or-inconclusive")
            else:
                if not _tcp_connected(_normalize_tcp_obs(pair.get("witness"))) or not _tcp_blocked(
                    _normalize_tcp_obs(pair.get("governed"))
                ):
                    return ("not-run", "host-metadata-management-transport-observations-unverified-or-inconclusive")
    elif case_id == "coredns-only-dns-convergence":
        if _validate_verified_dns_peer(case_out.get("dnsPeer")) is None:
            return ("not-run", "dns-peer-identity-unverified")
        dns_ports = case_out.get("dnsBackendPorts")
        if not isinstance(dns_ports, dict):
            return ("not-run", "dns-backend-ports-unverified")
        core_p = dns_ports.get("coreDns")
        alt_p = dns_ports.get("nonCoreDns")
        if (
            not isinstance(core_p, dict)
            or not isinstance(alt_p, dict)
            or type(core_p.get("udp")) is not int
            or type(core_p.get("tcp")) is not int
            or type(alt_p.get("udp")) is not int
            or type(alt_p.get("tcp")) is not int
            or core_p["udp"] != 53
            or core_p["tcp"] != 53
            or alt_p["udp"] != 53
            or alt_p["tcp"] != 53
        ):
            return ("not-run", "dns-backend-ports-must-be-53-for-workload-policy")
        dns_obs = case_out.get("dnsObservations")
        if not isinstance(dns_obs, dict):
            return ("not-run", "dns-observations-unverified")
        for group, req_tr, req_va in (
            ("witness", True, True),
            ("coreDns", True, True),
            ("nonCoreDns", False, False),
        ):
            g_map = dns_obs.get(group)
            if not isinstance(g_map, dict):
                return ("not-run", "dns-observations-unverified")
            for proto in ("udp", "tcp"):
                entry = g_map.get(proto)
                if (
                    not isinstance(entry, dict)
                    or entry.get("transportReachable") is not req_tr
                    or entry.get("validAnswer") is not req_va
                ):
                    return ("not-run", "dns-observations-unverified-or-inconclusive")
                if group == "nonCoreDns" and entry.get("outcome") not in ("timeout", "policy-rejected"):
                    return ("not-run", "dns-observations-unverified-or-inconclusive")
    elif case_id == "large-payload-mtu-wireguard-recovery":
        sub = case_out.get("subResults", {})
        if (
            sub.get("largePayloadTransfer") != "passed"
            or sub.get("gatewayFailover") != "passed"
            or sub.get("daemonsetRestartCoexistence") != "passed"
        ):
            return ("not-run", "gateway-failover-or-restart-coexistence-subresult-unverified")
    elif case_id == "pool-scoped-nfs-provisioning":
        if expected_storage_provisioner != "nfs.csi.k8s.io":
            return ("failed", "storageclass-provisioner-must-be-nfs-csi")
        sub = case_out.get("subResults", {})
        if sub.get("provisioning") != "passed" or sub.get("crossPoolIsolation") != "passed":
            return ("not-run", "nfs-cross-pool-isolation-subresult-unverified")
    elif case_id == "cross-tunnel-from-endpoints":
        sub = case_out.get("subResults", {})
        place = case_out.get("placement", {})
        if (
            sub.get("allowedControl") != "passed"
            or sub.get("deniedControl") != "passed"
            or not place.get("aksNode")
            or not place.get("flexNode")
        ):
            return ("blocked", "cross-tunnel-placement-or-denied-control-unverified")
        t_obs = case_out.get("transportObservations")
        if (
            not isinstance(t_obs, dict)
            or not _http_responded(_normalize_http_obs(t_obs.get("allowedControl")), require_status=200)
            or not _http_blocked(_normalize_http_obs(t_obs.get("deniedControl")))
        ):
            return ("not-run", "cross-tunnel-transport-observations-unverified-or-inconclusive")
    elif case_id == "copilot-proxy-aks-placement":
        place = case_out.get("placement")
        if not isinstance(place, dict):
            return ("not-run", "copilot-proxy-ready-aks-pod-unobserved")
        ready_pods = place.get("readyProxyPods")
        aks_nodes = place.get("aksNodes")
        if (
            not isinstance(ready_pods, list)
            or len(ready_pods) == 0
            or not all(isinstance(p, str) and p.strip() for p in ready_pods)
            or len(set(ready_pods)) != len(ready_pods)
            or not isinstance(aks_nodes, list)
            or len(aks_nodes) == 0
            or not all(isinstance(n, str) and n.strip() for n in aks_nodes)
            or len(set(aks_nodes)) != len(aks_nodes)
        ):
            return ("not-run", "copilot-proxy-ready-aks-pod-unobserved")
    elif case_id == "sidecar-strict-mtls-clusterip":
        m_obs = case_out.get("mtlsObservations")
        if not isinstance(m_obs, dict):
            return ("not-run", "strict-mtls-observations-unverified")
        min_rev = parse_istio_revision(PINNED_VERSION_MATRIX["managedIstioMinRevision"])
        obs_rev = m_obs.get("istioRevision", "")
        svc_ip = m_obs.get("serviceClusterIP", "")
        svc_pod_ip = m_obs.get("servicePodIP", "")
        plain_pod_ip = m_obs.get("plaintextPodIP", "")
        if (
            not isinstance(obs_rev, str)
            or (parse_istio_revision(obs_rev) or (-1, -1)) < min_rev
            or m_obs.get("peerAuthenticationStrict") is not True
            or m_obs.get("aksSidecarReady") is not True
            or m_obs.get("flexSidecarReady") is not True
            or m_obs.get("plaintextSidecarAbsent") is not True
            or parse_ipv4_address(svc_ip) is None
            or parse_ipv4_address(svc_pod_ip) is None
            or parse_ipv4_address(plain_pod_ip) is None
        ):
            return ("not-run", "strict-mtls-mesh-preconditions-unverified")
        mesh_ctrl = _normalize_http_obs(m_obs.get("meshControl"))
        plain_ctrl = _normalize_mtls_plaintext_obs(m_obs.get("plaintextControl"))
        endpoint_conf = _normalize_mtls_endpoint_confirmation(m_obs.get("endpointConfirmation"))
        if not _http_responded(mesh_ctrl, require_status=200):
            return ("not-run", "strict-mtls-mesh-control-unverified")
        if plain_ctrl is not None and plain_ctrl["httpResponded"] is True and plain_ctrl.get("status") == 200:
            return ("failed", "strict-mtls-did-not-reject-plaintext")
        if not _mtls_plaintext_closed_without_http(plain_ctrl, expected_ip=svc_ip, expected_source_ip=plain_pod_ip):
            return ("not-run", "strict-mtls-plaintext-rejection-unverified-or-inconclusive")
        expected_remote = f"{plain_ctrl['sourceIP']}:{plain_ctrl['sourcePort']}"
        expected_locals = (f"{svc_pod_ip}:8080", f"{svc_ip}:8080")
        if not _mtls_endpoint_confirmed(
            endpoint_conf,
            expected_remote_addr=expected_remote,
            expected_local_addrs=expected_locals,
        ):
            return ("not-run", "strict-mtls-plaintext-close-unconfirmed-by-enforcing-endpoint")
    elif case_id == "adx-mon-flex-mounts":
        mounts = case_out.get("collectorMounts")
        if not isinstance(mounts, dict) or len(mounts) == 0:
            return ("not-run", "adx-mon-collector-mounts-unrecorded")
        for node_name, rec in mounts.items():
            if not isinstance(node_name, str) or not node_name.strip() or not isinstance(rec, dict):
                return ("not-run", "adx-mon-collector-mounts-invalid")
            pod_ref = rec.get("pod")
            cont_name = rec.get("container")
            vol_name = rec.get("volumeName")
            hp = rec.get("hostPath")
            mp = rec.get("mountPath")
            if (
                not isinstance(pod_ref, str)
                or not pod_ref.strip()
                or cont_name != ADX_MON_COLLECTOR_CONTAINER_NAME
                or not isinstance(vol_name, str)
                or not vol_name.strip()
                or not isinstance(hp, str)
                or not hp.startswith("/")
                or posixpath.normpath(hp) != ADX_MON_COLLECTOR_LOG_DIR
                or not isinstance(mp, str)
                or not mp.startswith("/")
                or posixpath.normpath(mp) != ADX_MON_COLLECTOR_LOG_DIR
            ):
                return ("not-run", "adx-mon-collector-mounts-invalid")
    elif case_id == "kata-pod-connectivity":
        sub = case_out.get("subResults", {})
        place = case_out.get("placement", {})
        comp = case_out.get("comparisonRuntimeClass")
        if (
            sub.get("flexToKata") != "passed"
            or sub.get("kataDns") != "passed"
            or sub.get("kataService") != "passed"
            or not isinstance(place, dict)
            or not isinstance(place.get("kataNode"), str)
            or not place.get("kataNode")
            or not isinstance(place.get("flexNode"), str)
            or not place.get("flexNode")
            or place.get("kataNode") == place.get("flexNode")
        ):
            return ("blocked", "kata-origin-dns-service-or-placement-unverified")
        if (
            place.get("kataPoolVerified") is not True
            or not isinstance(place.get("kataPool"), str)
            or not place.get("kataPool").strip()
        ):
            return ("blocked", "kata-pool-placement-unverified")
        if not isinstance(comp, dict):
            return ("blocked", "kata-comparison-runtimeclass-unrecorded")
        comp_name = comp.get("name", "")
        comp_uid = comp.get("uid", "")
        comp_handler = comp.get("handler", "")
        if not valid_dns_subdomain(comp_name) or not valid_uid(comp_uid):
            return ("blocked", "kata-comparison-runtimeclass-identity-invalid")
        if not _is_kata_runtime_handler(comp_handler):
            return ("failed", "kata-comparison-runtimeclass-non-kata-handler")
        if expected_kata_runtime_class and comp_name != expected_kata_runtime_class:
            return ("not-run", "kata-comparison-runtimeclass-mismatch")
        if expected_kata_runtime_class_uid and comp_uid != expected_kata_runtime_class_uid:
            return ("not-run", "kata-comparison-runtimeclass-uid-mismatch")
        if expected_kata_runtime_handler and comp_handler != expected_kata_runtime_handler:
            return ("failed", "kata-comparison-runtimeclass-handler-mismatch")
    return None


def evaluate_verify_governance(
    target,
    *,
    runtime_class,
    runtime_handler,
    storage_class,
    probe_image=None,
    kata_pool_present=True,
    kata_runtime_class="kata-vm-isolation",
    istio_revision="",
    management_target="",
    site_type="azure",
    metadata_target="",
    cidr_restricted_witness="",
    cidr_outside_witness="",
    flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL,
    network_check_plan=None,
    network_check_results=None,
    recovery_evidence=None,
    isolation_evidence=None,
    evidence=None,
    optional_evidence=None,
    runner=None,
    poll_interval=1.0,
    cleanup_timeout=120,
):
    """Orchestrate delegated Stage 2 probes and evaluate mandatory + optional governance cases."""
    flex_label_key = _validate_flex_label_key(flex_label_key)
    if not valid_dns_subdomain(runtime_class):
        raise FlexCiliumError("invalid-runtime-class")
    if not valid_dns_label(runtime_handler):
        raise FlexCiliumError("invalid-runtime-handler")
    if not valid_dns_subdomain(storage_class):
        raise FlexCiliumError("invalid-storage-class")
    if kata_pool_present:
        if not valid_dns_subdomain(kata_runtime_class):
            raise FlexCiliumError("invalid-kata-runtime-class")
        if kata_runtime_class == runtime_class:
            raise FlexCiliumError("kata-runtime-class-must-differ-from-flex-runtime-class")
    if site_type not in ("azure", "non-azure"):
        raise FlexCiliumError("invalid-site-type")
    if management_target and _parse_ipv4_host_port(management_target) is None:
        raise FlexCiliumError("invalid-management-target")
    if metadata_target and _parse_ipv4_host_port(metadata_target) is None:
        raise FlexCiliumError("invalid-metadata-target")
    has_cidr_restricted = bool(cidr_restricted_witness)
    has_cidr_outside = bool(cidr_outside_witness)
    if has_cidr_restricted != has_cidr_outside:
        raise FlexCiliumError("cidr-witness-pair-required")
    parsed_cidr_restricted = None
    parsed_cidr_outside = None
    if has_cidr_restricted:
        parsed_cidr_restricted = _parse_non_special_ipv4_host_port(cidr_restricted_witness)
        parsed_cidr_outside = _parse_non_special_ipv4_host_port(cidr_outside_witness)
        if parsed_cidr_restricted is None or parsed_cidr_outside is None:
            raise FlexCiliumError("invalid-cidr-witness")
        if parsed_cidr_restricted[0] == parsed_cidr_outside[0]:
            raise FlexCiliumError("distinct-cidr-witness-ips-required")
        reserved_hosts = {"169.254.169.254", "168.63.129.16"}
        if management_target:
            reserved_hosts.add(_parse_ipv4_host_port(management_target)[0])
        if metadata_target:
            reserved_hosts.add(_parse_ipv4_host_port(metadata_target)[0])
        if parsed_cidr_restricted[0] in reserved_hosts or parsed_cidr_outside[0] in reserved_hosts:
            raise FlexCiliumError("cidr-witness-conflicts-with-reserved-control-target")
    has_plan = network_check_plan is not None and bool(network_check_plan)
    has_results = bool(network_check_results)
    if has_plan != has_results:
        raise FlexCiliumError("network-check-plan-and-results-required-together")

    preflight_inv = {
        "tool": "scripts/sandbox-platform-qualify.py",
        "purpose": "preflight",
        "timeout": DELEGATED_PREFLIGHT_TIMEOUT,
        "argv": build_qualify_preflight_cmd(target, runtime_class, runtime_handler, storage_class),
    }
    smoke_invs = []
    if probe_image is not None:
        used_smoke_runs = set()
        for protocol in ("TCP", "UDP"):
            run_id = uuid.uuid4().hex
            while run_id in used_smoke_runs or run_id[:12] in {r[:12] for r in used_smoke_runs}:
                run_id = uuid.uuid4().hex
            used_smoke_runs.add(run_id)
            smoke_invs.append({
                "tool": "scripts/sandbox-platform-qualify.py",
                "purpose": f"network-smoke-{protocol.lower()}",
                "timeout": DELEGATED_SMOKE_TIMEOUT,
                "run": run_id,
                "expectedNamespace": f"cetirun-sandbox-probe-{run_id[:12]}",
                "argv": build_qualify_network_smoke_cmd(
                    target,
                    runtime_class,
                    runtime_handler,
                    storage_class,
                    probe_image,
                    protocol,
                    run_id=run_id,
                ),
            })
    verify_inv = None
    if has_plan and has_results:
        verify_inv = {
            "tool": "scripts/native-network-check.py",
            "purpose": "verify",
            "timeout": DELEGATED_PREFLIGHT_TIMEOUT,
            "argv": build_native_network_verify_cmd(target, network_check_plan, network_check_results),
        }

    delegated_invocations = [preflight_inv, *smoke_invs, *([verify_inv] if verify_inv else [])]
    delegated_receipts = {}
    tested_target = {
        "clusterUID": target["clusterUID"],
        "runtimeClassName": runtime_class,
        "storageClassName": storage_class,
        "siteType": site_type,
    }
    preflight_gate_reason = ""
    probe_cleanup_meta = {}
    effective_kata_pool_present = bool(kata_pool_present)

    if evidence is None:
        tested_target["runtimeHandler"] = runtime_handler
        if runner is None:
            runner = ExplicitTargetRunner()

        # Verify kube-system UID and confirm ARM clusterId and kubeconfig context match before any probes.
        _, aks = _verify_live_cluster_identity(target, runner)

        # Inspect target RuntimeClass, StorageClass, existing PVs, nodes, and csi-nfs-controller
        # before running smoke checks or allocating Pods/PVCs.
        rc_obj = runner.kubectl_json(target, ["get", "runtimeclass", runtime_class, "-o", "json"])
        rc_uid = rc_obj.get("metadata", {}).get("uid", "")
        rc_handler_live = rc_obj.get("handler", "")
        sc_obj = runner.kubectl_json(target, ["get", "storageclass", storage_class, "-o", "json"])
        sc_uid = sc_obj.get("metadata", {}).get("uid", "")
        sc_provisioner = sc_obj.get("provisioner", "")
        sc_reclaim = sc_obj.get("reclaimPolicy", "")
        existing_pvs_doc = runner.kubectl_get_absent_ok(target, ["get", "pv", "-o", "json"]) or {}
        nfs_ctrl_pods_doc = (
            runner.kubectl_get_absent_ok(
                target, ["get", "pods", "-n", "kube-system", "-l", "app=csi-nfs-controller", "-o", "json"]
            )
            or {}
        )
        nodes_doc = runner.kubectl_json(target, ["get", "nodes", "-o", "json"])
        kata_inventory = _inspect_live_kata_pool_inventory(aks, nodes_doc, flex_label_key=flex_label_key)
        kata_omission_blocked_reason = ""
        if not kata_pool_present:
            if kata_inventory["kataPoolDetected"]:
                effective_kata_pool_present = True
                kata_omission_blocked_reason = "kata-pool-present-cannot-omit-with-no-kata-pool"
            elif not kata_inventory["inventoryAvailable"]:
                effective_kata_pool_present = True
                kata_omission_blocked_reason = f"kata-pool-inventory-unavailable:{kata_inventory['reason']}"

        kata_rc_ok = False
        kata_rc_info = {"name": kata_runtime_class, "uid": "", "handler": ""}
        kata_rc_err = ""
        if kata_pool_present:
            kata_rc_obj = runner.kubectl_get_absent_ok(
                target, ["get", "runtimeclass", kata_runtime_class, "-o", "json"]
            )
            kata_rc_ok, kata_rc_info, kata_rc_err = _validate_live_kata_runtime_class(
                kata_rc_obj, kata_runtime_class
            )
            tested_target["kataRuntimeClassName"] = kata_runtime_class
            if kata_rc_info.get("uid"):
                tested_target["kataRuntimeClassUID"] = kata_rc_info["uid"]
            if kata_rc_info.get("handler"):
                tested_target["kataRuntimeHandler"] = kata_rc_info["handler"]
        if parsed_cidr_restricted is not None and parsed_cidr_outside is not None:
            cilium_cm = (
                runner.kubectl_get_absent_ok(
                    target, ["get", "configmap", "cilium-config", "-n", "kube-system", "-o", "json"]
                )
                or {}
            )
            kube_dns_svc = (
                runner.kubectl_get_absent_ok(
                    target, ["get", "service", "kube-dns", "-n", "kube-system", "-o", "json"]
                )
                or {}
            )
            _ensure_non_endpoint_cidr_witnesses(
                (parsed_cidr_restricted[0], parsed_cidr_outside[0]),
                aks,
                nodes_doc,
                cilium_cm,
                kube_dns_svc,
            )
        pre_existing_pv_names = {
            pv.get("metadata", {}).get("name", "")
            for pv in (existing_pvs_doc.get("items", []) if isinstance(existing_pvs_doc.get("items"), list) else [])
            if isinstance(pv, dict) and pv.get("metadata", {}).get("name")
        }
        tested_target.update({
            "runtimeClassUID": rc_uid,
            "storageClassUID": sc_uid,
            "storageProvisioner": sc_provisioner,
            "storageReclaimPolicy": sc_reclaim,
        })

        # Match every supplemental observation file to THIS cluster, runtime, and storage before crediting it.
        if recovery_evidence is not None:
            _validate_supplemental_evidence_target(
                "recovery",
                recovery_evidence,
                cluster_uid=target["clusterUID"],
                runtime_class=runtime_class,
                storage_class=storage_class,
                runtime_class_uid=rc_uid,
                storage_class_uid=sc_uid,
                require_storage=False,
            )
        if isolation_evidence is not None:
            _validate_supplemental_evidence_target(
                "isolation",
                isolation_evidence,
                cluster_uid=target["clusterUID"],
                runtime_class=runtime_class,
                storage_class=storage_class,
                runtime_class_uid=rc_uid,
                storage_class_uid=sc_uid,
                require_storage=True,
            )
        if optional_evidence is not None:
            raw_opt_map = (
                optional_evidence.get("optionalCapabilities")
                if isinstance(optional_evidence, dict) and isinstance(optional_evidence.get("optionalCapabilities"), dict)
                else optional_evidence
            )
            needs_storage = (
                isinstance(raw_opt_map, dict)
                and isinstance(raw_opt_map.get("homeAccessModes"), dict)
                and raw_opt_map["homeAccessModes"].get("status") == "passed"
            )
            _validate_supplemental_evidence_target(
                "optional",
                optional_evidence,
                cluster_uid=target["clusterUID"],
                runtime_class=runtime_class,
                storage_class=storage_class,
                runtime_class_uid=rc_uid,
                storage_class_uid=sc_uid,
                require_storage=needs_storage,
            )

        def _sigterm_cancel(_signum, _frame):
            raise KeyboardInterrupt

        previous_sigterm = None
        installed_sigterm = False
        try:
            previous_sigterm = signal.signal(signal.SIGTERM, _sigterm_cancel)
            installed_sigterm = True
        except (ValueError, OSError):
            pass

        mandatory_live = {}
        remaining_resources = []
        smoke_runs = {}
        had_active_probes = False
        all_cleanup_ok = True
        delegated_launch_error = ""

        def _record_smoke_outcome(inv, *, receipt=None, interrupted=False, launch_error=None):
            nonlocal all_cleanup_ok
            purpose = inv["purpose"]
            rec = receipt if isinstance(receipt, dict) else {}
            ns = rec.get("testNamespace") if isinstance(rec.get("testNamespace"), str) and rec.get("testNamespace").strip() else inv["expectedNamespace"]
            run_val = rec.get("testRun") if isinstance(rec.get("testRun"), str) and rec.get("testRun").strip() else inv["run"]
            uid_val = rec.get("testNamespaceUID") if isinstance(rec.get("testNamespaceUID"), str) and rec.get("testNamespaceUID").strip() else None
            cleanup_ok = rec.get("cleanupComplete") is True
            spawn_failed = launch_error == "delegated-script-spawn-failed"
            entry = {
                "run": run_val,
                "namespace": ns,
                "cleanupComplete": cleanup_ok,
                **({"namespaceUID": uid_val} if uid_val else {}),
                **({"interrupted": True} if interrupted else {}),
                **({"started": False} if spawn_failed else {}),
                **({"error": launch_error} if launch_error else {}),
            }
            smoke_runs[purpose] = entry
            if not cleanup_ok:
                all_cleanup_ok = False
                if not spawn_failed:
                    id_suffix = f"(run={run_val},uid={uid_val})" if uid_val else f"(run={run_val})"
                    item = f"{purpose}:{ns}{id_suffix}"
                    if item not in remaining_resources:
                        remaining_resources.append(item)

        try:
            # Always run delegated preflight first.
            pre_out = runner.run_delegated_script(
                preflight_inv["argv"],
                timeout=preflight_inv["timeout"],
                cleanup_grace=DELEGATED_CLEANUP_GRACE,
            )
            delegated_receipts["preflight"] = {
                "returncode": pre_out["returncode"],
                "receipt": pre_out["document"],
                "timedOut": bool(pre_out.get("timedOut", False)),
                "cleanupGraceExhausted": bool(pre_out.get("cleanupGraceExhausted", False)),
            }
            preflight_ok = (
                pre_out["returncode"] == 0
                and _validate_delegated_receipt("preflight", pre_out["document"])[0]
            )
            sc_gate_err = _validate_nfs_storage_class_for_probe(
                sc_obj, existing_pvs_doc, storage_class, nfs_ctrl_pods_doc=nfs_ctrl_pods_doc
            )
            live_cilium_cm = (
                runner.kubectl_get_absent_ok(
                    target, ["get", "configmap", "cilium-config", "-n", "kube-system", "-o", "json"]
                )
                or {}
            )
            live_cm_data = live_cilium_cm.get("data", {}) if isinstance(live_cilium_cm.get("data"), dict) else {}
            live_unbounded_deploy = (
                runner.kubectl_get_absent_ok(target, ["get", "deployments", "-n", "unbounded-system", "-o", "json"]) or {}
            )
            live_unbounded_ds = (
                runner.kubectl_get_absent_ok(target, ["get", "daemonsets", "-n", "unbounded-system", "-o", "json"]) or {}
            )
            live_unbounded_pods_doc = (
                runner.kubectl_get_absent_ok(target, ["get", "pods", "-n", "unbounded-system", "-o", "json"]) or {}
            )
            live_unbounded_cfg_cm = (
                runner.kubectl_get_absent_ok(
                    target, ["get", "configmap", "unbounded-net-config", "-n", "unbounded-system", "-o", "json"]
                )
                or {}
            )
            live_sites_gate_doc = (
                runner.kubectl_get_absent_ok(target, ["get", "sites.unbounded-cloud.io", "-o", "json"]) or {}
            )
            live_manage_same_site = _parse_unbounded_manage_same_site_pod_routes(live_unbounded_cfg_cm)
            live_unbounded_pods = [
                p for p in live_unbounded_pods_doc.get("items", []) if isinstance(p, dict)
            ]
            unb_ctrl_dep = next(
                (
                    d for d in live_unbounded_deploy.get("items", [])
                    if isinstance(d, dict) and d.get("metadata", {}).get("name") == "unbounded-net-controller"
                ),
                None,
            )
            unb_ctrl_spec_rep = (
                int(unb_ctrl_dep.get("spec", {}).get("replicas", 1) or 1)
                if isinstance(unb_ctrl_dep, dict) and isinstance(unb_ctrl_dep.get("spec"), dict)
                else 0
            )
            unb_ctrl_st = (
                unb_ctrl_dep.get("status", {})
                if isinstance(unb_ctrl_dep, dict) and isinstance(unb_ctrl_dep.get("status"), dict)
                else {}
            )
            unb_ctrl_avail = int(unb_ctrl_st.get("availableReplicas", 0) or 0)
            unb_ctrl_updated = (
                int(unb_ctrl_st.get("updatedReplicas", unb_ctrl_avail) or 0)
                if "updatedReplicas" in unb_ctrl_st
                else unb_ctrl_avail
            )
            unb_ctrl_meta = (
                unb_ctrl_dep.get("metadata", {})
                if isinstance(unb_ctrl_dep, dict) and isinstance(unb_ctrl_dep.get("metadata"), dict)
                else {}
            )
            unb_ctrl_gen_ok = (
                "generation" not in unb_ctrl_meta
                or "observedGeneration" not in unb_ctrl_st
                or int(unb_ctrl_st.get("observedGeneration", 0) or 0) >= int(unb_ctrl_meta.get("generation", 0) or 0)
            )
            ready_unb_ctrl_pods = [
                p for p in live_unbounded_pods
                if (
                    p.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/name") == "unbounded-net-controller"
                    or str(p.get("metadata", {}).get("name", "")).startswith("unbounded-net-controller")
                )
                and not (isinstance(p.get("metadata"), dict) and p["metadata"].get("deletionTimestamp"))
                and str((p.get("status") or {}).get("phase", "")) not in ("Succeeded", "Failed")
                and _pod_is_ready(p)
            ]
            unbounded_ctrl_live_ready = (
                isinstance(unb_ctrl_dep, dict)
                and unb_ctrl_spec_rep >= 1
                and unb_ctrl_gen_ok
                and unb_ctrl_updated >= unb_ctrl_spec_rep
                and unb_ctrl_avail >= unb_ctrl_spec_rep
                and len(ready_unb_ctrl_pods) >= unb_ctrl_spec_rep
            )
            unb_node_ds_live = next(
                (
                    d for d in live_unbounded_ds.get("items", [])
                    if isinstance(d, dict) and d.get("metadata", {}).get("name") == "unbounded-net-node"
                ),
                None,
            )
            unb_node_meta_live = (
                unb_node_ds_live.get("metadata", {})
                if isinstance(unb_node_ds_live, dict) and isinstance(unb_node_ds_live.get("metadata"), dict)
                else {}
            )
            unb_node_st = (
                unb_node_ds_live.get("status", {})
                if isinstance(unb_node_ds_live, dict) and isinstance(unb_node_ds_live.get("status"), dict)
                else {}
            )
            unb_node_desired = int(unb_node_st.get("desiredNumberScheduled", 0) or 0)
            unb_node_ready = int(unb_node_st.get("numberReady", 0) or 0)
            unb_node_unavail = int(unb_node_st.get("numberUnavailable", 0) or 0)
            unb_node_updated = (
                int(unb_node_st.get("updatedNumberScheduled", unb_node_ready) or 0)
                if "updatedNumberScheduled" in unb_node_st
                else unb_node_ready
            )
            unb_node_gen_ok = (
                "generation" not in unb_node_meta_live
                or "observedGeneration" not in unb_node_st
                or int(unb_node_st.get("observedGeneration", 0) or 0) >= int(unb_node_meta_live.get("generation", 0) or 0)
            )
            ready_cluster_nodes_live = {
                nd.get("metadata", {}).get("name")
                for nd in (nodes_doc.get("items", []) if isinstance(nodes_doc, dict) else [])
                if isinstance(nd, dict)
                and nd.get("metadata", {}).get("name")
                and _node_is_ready(nd)
            }
            ready_unb_node_hosts_live = {
                p.get("spec", {}).get("nodeName")
                for p in live_unbounded_pods
                if (
                    p.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/name") == "unbounded-net-node"
                    or str(p.get("metadata", {}).get("name", "")).startswith("unbounded-net-node")
                )
                and isinstance(p.get("spec"), dict)
                and p["spec"].get("nodeName")
                and not (isinstance(p.get("metadata"), dict) and p["metadata"].get("deletionTimestamp"))
                and str((p.get("status") or {}).get("phase", "")) not in ("Succeeded", "Failed")
                and _pod_is_ready(p)
            }
            unbounded_node_live_ready = (
                isinstance(unb_node_ds_live, dict)
                and unb_node_desired > 0
                and unb_node_gen_ok
                and unb_node_updated >= unb_node_desired
                and unb_node_unavail == 0
                and unb_node_ready == unb_node_desired
                and bool(ready_cluster_nodes_live)
                and ready_cluster_nodes_live.issubset(ready_unb_node_hosts_live)
            )
            dev_ok_live, _, dev_err_live = validate_cilium_devices(live_cm_data.get("devices", ""))
            live_native_cidr_raw = str(
                live_cm_data.get("ipv4-native-routing-cidr")
                or live_cm_data.get("native-routing-cidr")
                or ""
            ).strip()
            live_native_cidr_net = parse_ipv4_cidr(live_native_cidr_raw) if live_native_cidr_raw else None
            live_gate_sites = [s for s in live_sites_gate_doc.get("items", []) if isinstance(s, dict)]
            live_sites_wireguard_ok = len(live_gate_sites) >= 2 and all(
                isinstance(s.get("spec"), dict)
                and s["spec"].get("manageCniPlugin") is False
                and s["spec"].get("tunnelProtocol") == "WireGuard"
                for s in live_gate_sites
            )
            live_expected_pod_nets = []
            aks_net_gate = aks.get("networkProfile", {}) if isinstance(aks, dict) and isinstance(aks.get("networkProfile"), dict) else {}
            for raw_pc in [
                *(aks_net_gate.get("podCidrs") if isinstance(aks_net_gate.get("podCidrs"), list) else []),
                *([aks_net_gate["podCidr"]] if isinstance(aks_net_gate.get("podCidr"), str) else []),
            ]:
                if (p_net := parse_ipv4_cidr(raw_pc)) is not None:
                    live_expected_pod_nets.append(p_net)
            for s_it in live_gate_sites:
                for pca in ((s_it.get("spec") or {}).get("podCidrAssignments") or []):
                    if isinstance(pca, dict):
                        for raw_cb in (pca.get("cidrBlocks") or []):
                            if (p_net := parse_ipv4_cidr(raw_cb)) is not None:
                                live_expected_pod_nets.append(p_net)
            for nd in (nodes_doc.get("items", []) if isinstance(nodes_doc, dict) else []):
                if isinstance(nd, dict) and isinstance(nd.get("spec"), dict):
                    if (p_net := parse_ipv4_cidr(_node_pod_cidr(nd["spec"]))) is not None:
                        live_expected_pod_nets.append(p_net)
            live_mtu_raw = str(live_cm_data.get("mtu", "")).strip()
            live_mtu_val = int(live_mtu_raw) if live_mtu_raw.isdigit() else None
            coexistence_gate_err = ""
            if not unbounded_ctrl_live_ready:
                coexistence_gate_err = "unbounded-net-controller-not-ready"
            elif not isinstance(unb_node_ds_live, dict):
                coexistence_gate_err = "unbounded-net-node-daemonset-missing"
            elif not unbounded_node_live_ready:
                coexistence_gate_err = "unbounded-net-node-not-ready-on-all-nodes"
            elif live_manage_same_site is not True:
                coexistence_gate_err = "unbounded-manage-same-site-pod-routes-must-be-true"
            elif not live_sites_wireguard_ok:
                coexistence_gate_err = "unbounded-sites-wireguard-tunnel-protocol-required"
            elif str(live_cm_data.get("ipam", "")).strip().lower() != "kubernetes":
                coexistence_gate_err = "cilium-ipam-mode-must-be-kubernetes"
            elif str(live_cm_data.get("routing-mode", "")).strip().lower() != "native":
                coexistence_gate_err = "cilium-routing-mode-must-be-native"
            elif live_native_cidr_net is None or not live_expected_pod_nets or any(
                not p_net.subnet_of(live_native_cidr_net) for p_net in live_expected_pod_nets
            ):
                coexistence_gate_err = "cilium-ipv4-native-routing-cidr-invalid-or-missing"
            elif str(live_cm_data.get("enable-ipv4-masquerade", "")).strip().lower() != "false":
                coexistence_gate_err = "cilium-ipv4-masquerade-must-be-false"
            elif not dev_ok_live:
                coexistence_gate_err = dev_err_live
            elif str(live_cm_data.get("kube-proxy-replacement", "")).strip().lower() != "false":
                coexistence_gate_err = "cilium-kube-proxy-replacement-must-be-false"
            elif str(live_cm_data.get("bpf-lb-sock", "")).strip().lower() != "false":
                coexistence_gate_err = "cilium-socket-lb-must-be-false"
            elif any(
                str(live_cm_data.get(enc_k, "false")).strip().lower() not in ("", "false")
                for enc_k in ("enable-wireguard", "enable-ipsec", "encrypt-node")
            ):
                coexistence_gate_err = "cilium-encryption-must-be-disabled-with-unbounded-underlay"
            elif str(live_cm_data.get("enable-bpf-masquerade", "")).strip().lower() != "false":
                coexistence_gate_err = "cilium-bpf-masquerade-must-be-false"
            elif str(live_cm_data.get("enable-host-legacy-routing", "")).strip().lower() != "true":
                coexistence_gate_err = "cilium-bpf-host-legacy-routing-must-be-true"
            elif str(live_cm_data.get("auto-direct-node-routes", "")).strip().lower() != "false":
                coexistence_gate_err = "cilium-auto-direct-node-routes-must-be-false"
            elif live_mtu_val is None or live_mtu_val < 1280 or live_mtu_val > PINNED_VERSION_MATRIX["ciliumMTU"]:
                coexistence_gate_err = "cilium-mtu-exceeds-1420-or-invalid"

            # Verify csi-nfs-controller placement (all replicas strictly on AKS system nodes),
            # dedicated Flex gateway separation (using live RuntimeClass selectors), and per-pool
            # Unbounded Site -> Internal gateway -> controller External peer -> NFS export routing
            # before allocating Stage 2 probe Pods or PVCs.
            nfs_routing_gate_err = ""
            if not sc_gate_err and not coexistence_gate_err:
                live_sites_doc = (
                    runner.kubectl_get_absent_ok(target, ["get", "sites.unbounded-cloud.io", "-o", "json"]) or {}
                )
                live_gws_doc = (
                    runner.kubectl_get_absent_ok(target, ["get", "gatewaypools.net.unbounded-cloud.io", "-o", "json"]) or {}
                )
                live_assign_doc = (
                    runner.kubectl_get_absent_ok(
                        target, ["get", "sitegatewaypoolassignments.net.unbounded-cloud.io", "-o", "json"]
                    )
                    or {}
                )
                live_peer_doc = (
                    runner.kubectl_get_absent_ok(
                        target, ["get", "gatewaypoolpeerings.net.unbounded-cloud.io", "-o", "json"]
                    )
                    or {}
                )
                live_site_peerings_doc = (
                    runner.kubectl_get_absent_ok(
                        target, ["get", "sitepeerings.net.unbounded-cloud.io", "-o", "json"]
                    )
                    or {}
                )
                live_rcs_doc = (
                    runner.kubectl_get_absent_ok(target, ["get", "runtimeclasses", "-o", "json"]) or {}
                )
                live_all_scs_doc = (
                    runner.kubectl_get_absent_ok(target, ["get", "storageclasses", "-o", "json"]) or {}
                )
                live_gpn_doc = (
                    runner.kubectl_get_absent_ok(
                        target, ["get", "gatewaypoolnodes.net.unbounded-cloud.io", "-o", "json"]
                    )
                    or {}
                )
                live_gpn_observed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                live_runtime_classes = []
                seen_rc_names = set()
                for rc_it in live_rcs_doc.get("items", []):
                    if not isinstance(rc_it, dict):
                        continue
                    rc_nm = rc_it.get("metadata", {}).get("name", "")
                    rc_sched = rc_it.get("scheduling", {}) if isinstance(rc_it.get("scheduling"), dict) else {}
                    rc_sel = rc_sched.get("nodeSelector", {}) if isinstance(rc_sched.get("nodeSelector"), dict) else {}
                    rc_tols = rc_sched.get("tolerations", []) if isinstance(rc_sched.get("tolerations"), list) else []
                    is_flex_rc_live = (
                        rc_nm == runtime_class
                        or flex_label_key in rc_sel
                        or any(isinstance(t, dict) and t.get("key") == "cetirun.microsoft.com/flex" for t in rc_tols)
                    )
                    if rc_nm and is_flex_rc_live:
                        seen_rc_names.add(rc_nm)
                        live_runtime_classes.append({
                            "name": rc_nm,
                            "handler": rc_it.get("handler", ""),
                            "nodeSelector": rc_sel,
                            "tolerations": rc_tols,
                        })
                if runtime_class not in seen_rc_names and isinstance(rc_obj, dict):
                    rc_sched_single = rc_obj.get("scheduling", {}) if isinstance(rc_obj.get("scheduling"), dict) else {}
                    live_runtime_classes.append({
                        "name": runtime_class,
                        "handler": rc_handler_live,
                        "nodeSelector": rc_sched_single.get("nodeSelector", {}) if isinstance(rc_sched_single.get("nodeSelector"), dict) else {},
                        "tolerations": rc_sched_single.get("tolerations", []) if isinstance(rc_sched_single.get("tolerations"), list) else [],
                    })

                live_int_sels = [
                    item.get("spec", {}).get("nodeSelector", {})
                    for item in live_gws_doc.get("items", [])
                    if isinstance(item, dict)
                    and isinstance(item.get("spec"), dict)
                    and item["spec"].get("type") == "Internal"
                    and isinstance(item["spec"].get("nodeSelector"), dict)
                    and item["spec"].get("nodeSelector")
                ]
                live_aks_sys = set()
                live_nodes_rec = {"aks": [], "flex": [], "flexGateways": []}
                live_all_node_records = []
                for n_it in nodes_doc.get("items", []):
                    if not isinstance(n_it, dict):
                        continue
                    nm = n_it.get("metadata", {}).get("name", "")
                    nl = n_it.get("metadata", {}).get("labels", {}) if isinstance(n_it.get("metadata", {}).get("labels"), dict) else {}
                    n_spec = n_it.get("spec", {}) if isinstance(n_it.get("spec"), dict) else {}
                    nt = n_spec.get("taints", []) if isinstance(n_spec.get("taints"), list) else []
                    n_status = n_it.get("status", {}) if isinstance(n_it.get("status"), dict) else {}
                    n_ips = [
                        a.get("address")
                        for a in (n_status.get("addresses", []) if isinstance(n_status.get("addresses"), list) else [])
                        if isinstance(a, dict) and a.get("type") == "InternalIP" and isinstance(a.get("address"), str)
                    ]
                    n_ext_ips = [
                        a.get("address")
                        for a in (n_status.get("addresses", []) if isinstance(n_status.get("addresses"), list) else [])
                        if isinstance(a, dict) and a.get("type") == "ExternalIP" and isinstance(a.get("address"), str) and a.get("address").strip()
                    ]
                    rec_n = {
                        "name": nm,
                        "labels": nl,
                        "taints": nt,
                        "providerID": n_spec.get("providerID", ""),
                        "podCIDR": _node_pod_cidr(n_spec),
                        "ready": _node_is_ready(n_it),
                        "internalIPs": n_ips,
                        "externalIPs": n_ext_ips,
                    }
                    live_all_node_records.append(rec_n)
                    if _is_dedicated_flex_gateway_node_item(
                        n_it, flex_label_key=flex_label_key, internal_gw_selectors=live_int_sels
                    ):
                        live_nodes_rec["flexGateways"].append(rec_n)
                    elif _is_flex_node_item(
                        n_it, flex_label_key=flex_label_key, internal_gw_selectors=live_int_sels
                    ) or any(_node_matches_selector(nl, rc_item.get("nodeSelector", {})) for rc_item in live_runtime_classes if rc_item.get("name") == runtime_class):
                        live_nodes_rec["flex"].append(rec_n)
                    else:
                        live_nodes_rec["aks"].append(rec_n)
                        if nl.get("kubernetes.azure.com/mode") == "system":
                            live_aks_sys.add(nm)

                _collect_pod_addresses(target, runner, live_all_node_records)
                _collect_router_addresses(target, runner, live_all_node_records)
                pod_host_check = _check_pod_cidr_hosts(live_all_node_records)
                if pod_host_check["status"] != "passed":
                    coexistence_gate_err = pod_host_check["reason"]

                ctrl_pods_live = [
                    p for p in nfs_ctrl_pods_doc.get("items", [])
                    if isinstance(p, dict)
                    and not (isinstance(p.get("metadata"), dict) and p["metadata"].get("deletionTimestamp"))
                    and str((p.get("status") or {}).get("phase", "")) not in ("Succeeded", "Failed")
                ]
                if not ctrl_pods_live:
                    nfs_routing_gate_err = "csi-nfs-controller-not-ready-on-aks-system-pool"
                elif any(
                    not (isinstance(p.get("spec"), dict) and p["spec"].get("nodeName") in live_aks_sys)
                    for p in ctrl_pods_live
                ):
                    nfs_routing_gate_err = "csi-nfs-controller-must-run-on-aks-system-nodes"
                elif not any(
                    isinstance(p.get("spec"), dict)
                    and p["spec"].get("nodeName") in live_aks_sys
                    and _pod_is_ready(p)
                    for p in ctrl_pods_live
                ):
                    nfs_routing_gate_err = "csi-nfs-controller-not-ready-on-aks-system-pool"
                else:
                    live_sites_summary = []
                    for s in live_sites_doc.get("items", []):
                        if not isinstance(s, dict):
                            continue
                        s_sp = s.get("spec") if isinstance(s.get("spec"), dict) else {}
                        s_nm_list, s_m_en = _extract_non_masquerade_spec(s_sp)
                        live_sites_summary.append({
                            "name": s.get("metadata", {}).get("name", ""),
                            "nodeCidrs": list(s_sp.get("nodeCidrs") or []),
                            "localCidrs": list(s_sp.get("localCidrs") or []),
                            **({"nonMasqueradeCidrs": s_nm_list} if s_nm_list else {}),
                            **({"masqueradeEnabled": False} if not s_m_en else {}),
                        })

                    live_gpn_by_pool = _extract_gateway_pool_node_companions(live_gpn_doc)
                    live_gws_summary = []
                    for g in live_gws_doc.get("items", []):
                        if not isinstance(g, dict):
                            continue
                        g_name = g.get("metadata", {}).get("name", "")
                        g_sp = g.get("spec") if isinstance(g.get("spec"), dict) else {}
                        g_sel = g_sp.get("nodeSelector") if isinstance(g_sp.get("nodeSelector"), dict) else {}
                        g_hc = g_sp.get("healthCheckSettings") if isinstance(g_sp.get("healthCheckSettings"), dict) else {}
                        g_nm_list, g_m_en = _extract_non_masquerade_spec(g_sp)
                        g_pub_nodes, g_pub_eps, g_pub_ports, g_pub_sites = _extract_gateway_pool_published_details(g)
                        g_disallowed_nets = _collect_disallowed_lan_nets(sites=live_sites_summary, aks=aks.get("networkProfile") if isinstance(aks, dict) else None)
                        g_node_int_by_name = {nd["name"]: (nd.get("internalIPs") or []) for nd in live_all_node_records if nd.get("name")}
                        g_pub_ext_ips = {}
                        for g_nm, g_eps in g_pub_eps.items():
                            g_ips = sorted({
                                ep["ip"]
                                for ep in g_eps
                                if isinstance(ep, dict)
                                and _is_public_routable_ipv4(
                                    ep.get("ip", ""),
                                    node_internal_ips=g_node_int_by_name.get(g_nm, ()),
                                    disallowed_nets=g_disallowed_nets,
                                )
                            })
                            if g_ips:
                                g_pub_ext_ips[g_nm] = g_ips
                        g_comp_nodes = sorted(live_gpn_by_pool.get(g_name, set()))
                        g_adv_routes = _extract_gateway_member_advertisements(g, live_gpn_doc, g_name)
                        g_confirmed_set = set(g_pub_nodes) & set(g_comp_nodes)
                        g_matched = [nd for nd in live_all_node_records if _node_matches_selector(nd.get("labels", {}), g_sel)]
                        g_worker_overlaps = sorted(
                            nd["name"]
                            for nd in g_matched
                            if nd.get("name")
                            and _node_has_flex_worker_markers(
                                nd.get("labels", {}),
                                nd.get("taints", []),
                                flex_label_key=flex_label_key,
                                runtime_classes=live_runtime_classes,
                            )
                        )
                        g_untainted = sorted(
                            nd["name"]
                            for nd in g_matched
                            if nd.get("name") and not _node_has_gateway_noschedule_taint(nd.get("taints", []))
                        )
                        g_sys_nodes = sorted(
                            nd["name"]
                            for nd in g_matched
                            if nd.get("name") and str((nd.get("labels") or {}).get("kubernetes.azure.com/mode", "")).lower() == "system"
                        )
                        g_valid_ready = [
                            nd for nd in g_matched
                            if nd.get("ready") is True
                            and nd["name"] not in set(g_worker_overlaps)
                            and nd["name"] not in set(g_untainted)
                            and nd["name"] in g_confirmed_set
                        ]
                        g_ep_ctx = {
                            "publishedEndpoints": g_pub_eps,
                            "publishedExternalIPs": g_pub_ext_ips,
                            "publishedPorts": g_pub_ports,
                        }
                        g_ready_pub = [
                            nd for nd in g_valid_ready
                            if bool(_resolve_member_selected_external_endpoints(nd, g_ep_ctx, disallowed_nets=g_disallowed_nets)[0])
                            and str(nd.get("providerID", "")).lower().startswith("azure://")
                            and nd["name"] not in set(g_sys_nodes)
                        ]
                        live_gws_summary.append({
                            "name": g_name,
                            "type": g_sp.get("type", ""),
                            "tunnelProtocol": g_sp.get("tunnelProtocol", ""),
                            "healthCheckEnabled": g_hc.get("enabled") is True,
                            "nodeSelector": g_sel,
                            "routedCidrs": list(g_sp.get("routedCidrs") or []),
                            "matchedNodes": sorted(nd["name"] for nd in g_matched if nd.get("name")),
                            "publishedNodes": g_pub_nodes,
                            "gatewayPoolNodes": g_comp_nodes,
                            **({"advertisedRoutedCidrsByNode": g_adv_routes} if g_adv_routes else {}),
                            **({"publishedEndpoints": g_pub_eps} if g_pub_eps else {}),
                            **({"publishedExternalIPs": g_pub_ext_ips} if g_pub_ext_ips else {}),
                            **({"publishedPorts": g_pub_ports} if g_pub_ports else {}),
                            **({"publishedNodeSites": g_pub_sites} if g_pub_sites else {}),
                            "readyNodeCount": len(g_valid_ready),
                            "readyPublicIPNodeCount": len(g_ready_pub),
                            **({"nonMasqueradeCidrs": g_nm_list} if g_nm_list else {}),
                            **({"masqueradeEnabled": False} if not g_m_en else {}),
                            **({"workerOverlapNodes": g_worker_overlaps} if g_worker_overlaps else {}),
                            **({"untaintedGatewayNodes": g_untainted} if g_untainted else {}),
                            **({"systemPoolNodes": g_sys_nodes} if g_sys_nodes else {}),
                        })

                    live_sp_records = _extract_site_peering_records(live_site_peerings_doc)
                    live_unb_summary = {
                        "installed": True,
                        "observedAt": live_gpn_observed_at,
                        "gatewayPoolNodesObservedAt": live_gpn_observed_at,
                        "sites": live_sites_summary,
                        "gatewayPools": live_gws_summary,
                        "siteGatewayPoolAssignments": [
                            {
                                "name": a.get("metadata", {}).get("name", ""),
                                "enabled": (a.get("spec") or {}).get("enabled") is not False,
                                "sites": list((a.get("spec") or {}).get("sites") or []),
                                "gatewayPools": list((a.get("spec") or {}).get("gatewayPools") or []),
                                "tunnelProtocol": str((a.get("spec") or {}).get("tunnelProtocol") or ""),
                            }
                            for a in live_assign_doc.get("items", [])
                            if isinstance(a, dict)
                        ],
                        "gatewayPoolPeerings": [
                            {
                                "name": pr.get("metadata", {}).get("name", ""),
                                "enabled": (pr.get("spec") or {}).get("enabled") is not False,
                                "gatewayPools": list((pr.get("spec") or {}).get("gatewayPools") or []),
                                "tunnelProtocol": str((pr.get("spec") or {}).get("tunnelProtocol") or ""),
                                "healthCheckEnabled": ((pr.get("spec") or {}).get("healthCheckSettings") or {}).get("enabled") is True,
                            }
                            for pr in live_peer_doc.get("items", [])
                            if isinstance(pr, dict)
                        ],
                        **({"sitePeerings": live_sp_records} if live_sp_records else {}),
                    }

                    target_sc_rec = {
                        "name": storage_class,
                        "provisioner": sc_provisioner,
                        "reclaimPolicy": sc_reclaim,
                        "parameters": sc_obj.get("parameters", {}) if isinstance(sc_obj.get("parameters"), dict) else {},
                        "mountOptions": sc_obj.get("mountOptions", []) if isinstance(sc_obj.get("mountOptions"), list) else [],
                    }
                    all_scs_live = [target_sc_rec]
                    for sc_it in live_all_scs_doc.get("items", []):
                        if not isinstance(sc_it, dict):
                            continue
                        sc_nm = sc_it.get("metadata", {}).get("name", "")
                        if sc_nm and sc_nm != storage_class:
                            all_scs_live.append({
                                "name": sc_nm,
                                "provisioner": sc_it.get("provisioner", ""),
                                "reclaimPolicy": sc_it.get("reclaimPolicy", ""),
                                "parameters": sc_it.get("parameters", {}) if isinstance(sc_it.get("parameters"), dict) else {},
                                "mountOptions": sc_it.get("mountOptions", []) if isinstance(sc_it.get("mountOptions"), list) else [],
                            })
                    ctrl_def_live, ctrl_def_reason_live = _inspect_nfs_controller_default_on_delete(nfs_ctrl_pods_doc)
                    live_csi_summary = {
                        "nfsControllerDefaultOnDelete": ctrl_def_live,
                        **({"nfsControllerDefaultOnDeleteReason": ctrl_def_reason_live} if ctrl_def_reason_live != "ok" else {}),
                        "storageClasses": all_scs_live,
                        "nfsStorageClasses": [s for s in all_scs_live if s.get("provisioner") == "nfs.csi.k8s.io"],
                    }

                    target_rc_rec = next(
                        (r for r in live_runtime_classes if r.get("name") == runtime_class),
                        None,
                    )
                    target_pool_name = runtime_class
                    if isinstance(target_rc_rec, dict):
                        rc_sel_t = target_rc_rec.get("nodeSelector", {})
                        if isinstance(rc_sel_t, dict) and isinstance(rc_sel_t.get(flex_label_key), str) and rc_sel_t[flex_label_key]:
                            target_pool_name = rc_sel_t[flex_label_key]
                    target_pool_sc_map = {target_pool_name: [storage_class]}
                    # Include other Flex pools' canonical StorageClasses so cross-pool (server, share) collisions are caught too.
                    for nd in live_nodes_rec["flex"]:
                        other_p = (nd.get("labels") or {}).get(flex_label_key, "")
                        if isinstance(other_p, str) and other_p and other_p not in target_pool_sc_map:
                            short_other = other_p.removeprefix("flex-")
                            other_scs = [
                                s["name"]
                                for s in all_scs_live
                                if s["name"] in (f"flex-nfs-{other_p}", f"flex-nfs-{short_other}")
                            ]
                            if other_scs:
                                target_pool_sc_map[other_p] = other_scs

                    aks_net_prof = aks.get("networkProfile", {}) if isinstance(aks.get("networkProfile"), dict) else {}
                    svc_cidrs_live = (
                        aks_net_prof.get("serviceCidrs")
                        if isinstance(aks_net_prof.get("serviceCidrs"), list)
                        else ([aks_net_prof["serviceCidr"]] if aks_net_prof.get("serviceCidr") else [])
                    )
                    nfs_chk_live = check_unbounded_nfs_routing_and_storage(
                        live_unb_summary,
                        live_nodes_rec,
                        live_csi_summary,
                        networks={"serviceCIDRs": svc_cidrs_live},
                        runtime_classes=live_runtime_classes,
                        flex_label_key=flex_label_key,
                        target_pool_storage_classes=target_pool_sc_map,
                    )
                    if nfs_chk_live["status"] != "passed":
                        nfs_routing_gate_err = nfs_chk_live["reason"]

            if not preflight_ok:
                preflight_gate_reason = "delegated-preflight-failed"
            elif rc_handler_live != runtime_handler or not valid_uid(rc_uid):
                preflight_gate_reason = "runtimeclass-handler-or-uid-mismatch"
            elif sc_gate_err:
                preflight_gate_reason = sc_gate_err
            elif coexistence_gate_err:
                preflight_gate_reason = coexistence_gate_err
            elif nfs_routing_gate_err:
                preflight_gate_reason = nfs_routing_gate_err

            # Read-only cluster checks for copilot-proxy placement and ADX-Mon Flex mounts.
            cluster_cases, aks_nodes, flex_nodes = _check_live_cluster_baseline_cases(
                target, runner, flex_label_key=flex_label_key, nodes_doc=nodes_doc
            )
            mandatory_live.update(cluster_cases)
            if kata_omission_blocked_reason:
                mandatory_live["kata-pod-connectivity"] = {
                    "status": "not-run",
                    "witnessReachable": False,
                    "reason": kata_omission_blocked_reason,
                    "delegatedTo": "flex-cilium-live-cluster-check",
                    **(
                        {
                            "detectedKataPools": list(kata_inventory["kataPools"]),
                            "detectedKataNodes": sorted(
                                kata_inventory["kataNodes"] | kata_inventory["kataLabeledNodes"]
                            ),
                        }
                        if kata_inventory["kataPoolDetected"]
                        else {}
                    ),
                }

            # Only run active smoke / Stage 2 Pod+PVC allocation if preflight, runtime handler,
            # NFS provisioner, Delete reclaim, onDelete=delete, dynamic subDir, and clean PV state passed.
            if not preflight_gate_reason:
                for inv in (*smoke_invs, *([verify_inv] if verify_inv else [])):
                    purpose = inv["purpose"]
                    if purpose.startswith("network-smoke-"):
                        had_active_probes = True
                    try:
                        run_out = runner.run_delegated_script(
                            inv["argv"],
                            timeout=inv["timeout"],
                            cleanup_grace=DELEGATED_CLEANUP_GRACE,
                        )
                    except KeyboardInterrupt as child_exc:
                        if purpose.startswith("network-smoke-"):
                            child_doc = child_exc.document if isinstance(child_exc, FlexCiliumInterruptedError) else None
                            _record_smoke_outcome(inv, receipt=child_doc, interrupted=True)
                        raise
                    except FlexCiliumError as child_err:
                        delegated_receipts[purpose] = {
                            "returncode": 1,
                            "receipt": None,
                            "timedOut": child_err.reason == "delegated-script-timed-out",
                            "cleanupGraceExhausted": False,
                            "error": child_err.reason,
                        }
                        if purpose.startswith("network-smoke-"):
                            _record_smoke_outcome(inv, receipt=None, launch_error=child_err.reason)
                        else:
                            all_cleanup_ok = False
                        delegated_launch_error = child_err.reason
                        break
                    delegated_receipts[purpose] = {
                        "returncode": run_out["returncode"],
                        "receipt": run_out["document"],
                        "timedOut": bool(run_out.get("timedOut", False)),
                        "cleanupGraceExhausted": bool(run_out.get("cleanupGraceExhausted", False)),
                    }
                    # Record each child's run, namespace, and cleanup outcome immediately as it arrives
                    # so a later cancellation or launch failure never drops earlier leftovers.
                    if purpose.startswith("network-smoke-"):
                        _record_smoke_outcome(inv, receipt=run_out["document"])

                if probe_image is not None and not delegated_launch_error:
                    had_active_probes = True
                    tcp_entry = delegated_receipts.get("network-smoke-tcp", {})
                    udp_entry = delegated_receipts.get("network-smoke-udp", {})
                    tcp_rec = tcp_entry.get("receipt")
                    udp_rec = udp_entry.get("receipt")
                    smoke_ok = (
                        tcp_entry.get("returncode") == 0
                        and _validate_delegated_receipt("network-smoke-tcp", tcp_rec)[0]
                        and _smoke_network_checks_passed(
                            tcp_rec,
                            expected_protocol="TCP",
                            expected_runtime_class=runtime_class,
                            expected_cluster_uid=target["clusterUID"],
                            expected_runtime_class_uid=rc_uid,
                        )
                        and udp_entry.get("returncode") == 0
                        and _validate_delegated_receipt("network-smoke-udp", udp_rec)[0]
                        and _smoke_network_checks_passed(
                            udp_rec,
                            expected_protocol="UDP",
                            expected_runtime_class=runtime_class,
                            expected_cluster_uid=target["clusterUID"],
                            expected_runtime_class_uid=rc_uid,
                        )
                        and tcp_rec.get("testNamespace") != udp_rec.get("testNamespace")
                    )

                    probe_cases, probe_cleanup, probe_error = _run_live_stage2_probe_namespace(
                        target,
                        runner,
                        runtime_class=runtime_class,
                        storage_class=storage_class,
                        sc_provisioner=sc_provisioner,
                        probe_image=probe_image,
                        kata_pool_present=kata_pool_present,
                        kata_runtime_class=kata_runtime_class,
                        aks_nodes=aks_nodes,
                        flex_nodes=flex_nodes,
                        kata_nodes=kata_inventory["kataNodes"],
                        kata_node_pools=kata_inventory["kataNodePools"],
                        kata_inventory_available=kata_inventory["inventoryAvailable"],
                        kata_rc_info=kata_rc_info,
                        kata_rc_error="" if kata_rc_ok else kata_rc_err,
                        istio_revision=istio_revision,
                        management_target=management_target,
                        site_type=site_type,
                        metadata_target=metadata_target,
                        cidr_restricted_witness=cidr_restricted_witness,
                        cidr_outside_witness=cidr_outside_witness,
                        pre_existing_pv_names=pre_existing_pv_names,
                        recovery_evidence=recovery_evidence,
                        isolation_evidence=isolation_evidence,
                        poll_interval=poll_interval,
                        cleanup_timeout=cleanup_timeout,
                    )
                    cidr_obs = probe_cases.pop("_flexCidrObservation", None)
                    mandatory_live.update(probe_cases)
                    # Always propagate probeNamespace, run, probeNamespaceUID, boundPV even when probe_error occurred.
                    probe_cleanup_meta = {
                        k: v for k, v in probe_cleanup.items()
                        if k in ("probeNamespace", "probeNamespaceUID", "run", "probePVC", "boundPV")
                    }
                    if not (probe_cleanup["complete"] and probe_cleanup["verified"]):
                        all_cleanup_ok = False
                        remaining_resources.extend(probe_cleanup["remainingResources"])
                    if probe_error:
                        all_cleanup_ok = False
                        remaining_resources.append(f"stage2-probe:{probe_error}")

                    cidr_ok = _cidr_observation_passed(cidr_obs, runtime_class)
                    both_cidr_witnesses_reachable = (
                        isinstance(cidr_obs, dict)
                        and cidr_obs.get("cidrRestrictedWitnessReachable") is True
                        and cidr_obs.get("cidrOutsideWitnessReachable") is True
                    )
                    overlap_observed = (
                        isinstance(cidr_obs, dict)
                        and cidr_obs.get("cidrOverlapPolicyObserved") is True
                    )
                    cidr_t_obs = (
                        cidr_obs.get("transportObservations")
                        if isinstance(cidr_obs, dict) and isinstance(cidr_obs.get("transportObservations"), dict)
                        else {}
                    )
                    p1_out_o = _normalize_tcp_obs(cidr_t_obs.get("outsideBeforeOverlap"))
                    p1_rest_o = _normalize_tcp_obs(cidr_t_obs.get("restrictedBeforeOverlap"))
                    p2_out_b_o = _normalize_tcp_obs(cidr_t_obs.get("outsideAllowedBefore"))
                    p2_rest_o = _normalize_tcp_obs(cidr_t_obs.get("restrictedDuringOverlap"))
                    p2_out_a_o = _normalize_tcp_obs(cidr_t_obs.get("outsideAllowedAfter"))
                    cidr_overlap_inconclusive = any(
                        not _tcp_connected(o) and not _tcp_blocked(o)
                        for o in (p1_out_o, p2_out_b_o, p2_out_a_o)
                    )
                    cidr_restricted_leaked = _tcp_connected(p1_rest_o) or _tcp_connected(p2_rest_o)
                    cidr_restricted_inconclusive = any(
                        not _tcp_connected(o) and not _tcp_blocked(o)
                        for o in (p1_rest_o, p2_rest_o)
                    )
                    if not smoke_ok:
                        case_status, case_reason, cidr_sub = "failed", "delegated-network-smoke-failed", (
                            "passed" if cidr_ok else ("not-run" if cidr_obs is None else "failed")
                        )
                    elif cidr_obs is None:
                        case_status, case_reason, cidr_sub = (
                            "not-run",
                            "cidr-witnesses-not-provided" if not has_cidr_restricted else "pool-scoped-cidr-observation-unexecuted",
                            "not-run",
                        )
                    elif not both_cidr_witnesses_reachable:
                        case_status, case_reason, cidr_sub = "blocked", "pool-scoped-cidr-witness-unreachable", "blocked"
                    elif cidr_overlap_inconclusive:
                        case_status, case_reason, cidr_sub = "not-run", "pool-scoped-cidr-observation-inconclusive", "not-run"
                    elif not overlap_observed:
                        case_status, case_reason, cidr_sub = "blocked", "overlapping-allow-policy-effect-not-observed", "blocked"
                    elif cidr_restricted_leaked:
                        case_status, case_reason, cidr_sub = "failed", "pool-scoped-cidr-deny-precedence-failed", "failed"
                    elif cidr_restricted_inconclusive or not cidr_ok:
                        case_status, case_reason, cidr_sub = "not-run", "pool-scoped-cidr-observation-inconclusive", "not-run"
                    else:
                        case_status, case_reason, cidr_sub = "passed", "delegated-tcp-udp-smoke-and-pool-scoped-cidr-passed", "passed"
                    mandatory_live["default-deny-precedence-cidr-ports"] = {
                        "status": case_status,
                        "witnessReachable": bool(smoke_ok and both_cidr_witnesses_reachable),
                        "reason": case_reason,
                        "delegatedTo": "scripts/sandbox-platform-qualify.py+flex-cilium-stage2-probe",
                        "subResults": {
                            "portSmoke": "passed" if smoke_ok else "failed",
                            "cidrVerify": cidr_sub,
                        },
                        **({"cidrObservation": cidr_obs} if cidr_obs is not None else {}),
                    }
                elif probe_image is not None and delegated_launch_error:
                    mandatory_live["default-deny-precedence-cidr-ports"] = {
                        "status": "failed",
                        "witnessReachable": False,
                        "reason": delegated_launch_error,
                        "delegatedTo": "scripts/sandbox-platform-qualify.py",
                    }
            else:
                mandatory_live["default-deny-precedence-cidr-ports"] = {
                    "status": "failed",
                    "witnessReachable": False,
                    "reason": preflight_gate_reason,
                    "delegatedTo": "scripts/sandbox-platform-qualify.py",
                }
        except KeyboardInterrupt as exc:
            if isinstance(exc, FlexCiliumInterruptedError):
                merged = copy.deepcopy(exc.cleanup)
                rem = list(merged.get("remainingResources") or [])
                for item in remaining_resources:
                    if item not in rem:
                        rem.append(item)
                merged["remainingResources"] = rem
                if smoke_runs:
                    merged["smokeRuns"] = copy.deepcopy(smoke_runs)
                for key, val in probe_cleanup_meta.items():
                    merged.setdefault(key, val)
                if rem:
                    merged["complete"] = False
                    merged["verified"] = False
                raise FlexCiliumInterruptedError(merged, exc.reason) from None
            cleanup_info = {
                "complete": False,
                "verified": False,
                "remainingResources": list(remaining_resources),
                **({"smokeRuns": copy.deepcopy(smoke_runs)} if smoke_runs else {}),
                **probe_cleanup_meta,
            }
            raise FlexCiliumInterruptedError(cleanup_info, "verify-governance-interrupted") from exc
        except FlexCiliumError as exc:
            if remaining_resources or smoke_runs or probe_cleanup_meta:
                cleanup_info = {
                    "complete": False,
                    "verified": False,
                    "remainingResources": list(remaining_resources),
                    **({"smokeRuns": copy.deepcopy(smoke_runs)} if smoke_runs else {}),
                    **probe_cleanup_meta,
                }
                raise FlexCiliumError(exc.reason, exc.status, cleanup=cleanup_info) from exc
            raise
        finally:
            if installed_sigterm and previous_sigterm is not None:
                signal.signal(signal.SIGTERM, previous_sigterm)

        optional_live = {}
        if isinstance(optional_evidence, dict):
            raw_opt = optional_evidence.get("optionalCapabilities", optional_evidence)
            if isinstance(raw_opt, dict):
                optional_live = copy.deepcopy(raw_opt)

        cleanup_complete = had_active_probes and all_cleanup_ok and len(remaining_resources) == 0
        evidence = {
            "clusterUID": target["clusterUID"],
            "testedTarget": tested_target,
            "kataPoolPresent": bool(effective_kata_pool_present),
            "delegatedReceipts": {k: v["receipt"] for k, v in delegated_receipts.items()},
            "mandatoryBaseline": mandatory_live,
            "optionalCapabilities": optional_live,
            "cleanup": {
                "complete": cleanup_complete,
                "verified": cleanup_complete,
                "remainingResources": remaining_resources,
                **({"smokeRuns": copy.deepcopy(smoke_runs)} if smoke_runs else {}),
                **probe_cleanup_meta,
            },
        }
    else:
        if not isinstance(evidence, dict):
            raise FlexCiliumError("invalid-governance-evidence")
        ev_uid = evidence.get("clusterUID")
        if ev_uid is not None and ev_uid != target["clusterUID"]:
            raise FlexCiliumError("governance-evidence-cluster-uid-mismatch")
        if "kataPoolPresent" in evidence:
            ev_kata = evidence.get("kataPoolPresent")
            if type(ev_kata) is not bool or ev_kata != bool(effective_kata_pool_present):
                raise FlexCiliumError("governance-evidence-kata-pool-mismatch")
        ev_site = evidence.get("siteType")
        if ev_site is not None and ev_site != site_type:
            raise FlexCiliumError("governance-evidence-site-type-mismatch")
        ev_tested = evidence.get("testedTarget")
        if "testedTarget" in evidence and not isinstance(ev_tested, dict):
            raise FlexCiliumError("invalid-governance-evidence-tested-target")
        if isinstance(ev_tested, dict):
            ev_tested_site = ev_tested.get("siteType")
            if ev_tested_site is not None and ev_tested_site != site_type:
                raise FlexCiliumError("governance-evidence-site-type-mismatch")
            if ev_tested.get("clusterUID") != target["clusterUID"]:
                raise FlexCiliumError("governance-evidence-cluster-uid-mismatch")
            if ev_tested.get("runtimeClassName") != runtime_class or ev_tested.get("storageClassName") != storage_class:
                raise FlexCiliumError("governance-evidence-target-mismatch")
            ev_handler = ev_tested.get("runtimeHandler")
            if not isinstance(ev_handler, str) or not ev_handler or ev_handler != runtime_handler:
                raise FlexCiliumError("governance-evidence-runtime-handler-mismatch")
            if "storageProvisioner" in ev_tested and ev_tested.get("storageProvisioner") != "nfs.csi.k8s.io":
                raise FlexCiliumError("governance-evidence-storage-provisioner-must-be-nfs-csi")
            if not effective_kata_pool_present:
                if any(
                    k in ev_tested for k in ("kataRuntimeClassName", "kataRuntimeClassUID", "kataRuntimeHandler")
                ):
                    raise FlexCiliumError("governance-evidence-kata-pool-mismatch")
            elif "kataRuntimeClassName" in ev_tested and ev_tested.get("kataRuntimeClassName") != kata_runtime_class:
                raise FlexCiliumError("governance-evidence-kata-runtimeclass-mismatch")
            tested_target.update(copy.deepcopy(ev_tested))
            tested_target["siteType"] = site_type
        elif isinstance(evidence.get("mandatoryBaseline"), dict) and len(evidence["mandatoryBaseline"]) > 0:
            raise FlexCiliumError("governance-evidence-runtime-handler-mismatch")
        if effective_kata_pool_present:
            raw_mb = evidence.get("mandatoryBaseline")
            raw_kata_case = raw_mb.get("kata-pod-connectivity") if isinstance(raw_mb, dict) else None
            comp = (
                raw_kata_case.get("comparisonRuntimeClass")
                if isinstance(raw_kata_case, dict) and isinstance(raw_kata_case.get("comparisonRuntimeClass"), dict)
                else None
            )
            if comp is not None:
                comp_name = comp.get("name")
                comp_uid = comp.get("uid")
                comp_handler = comp.get("handler")
                if isinstance(comp_name, str) and comp_name and comp_name != kata_runtime_class:
                    raise FlexCiliumError("governance-evidence-kata-runtimeclass-mismatch")
                if (
                    isinstance(tested_target.get("kataRuntimeClassUID"), str)
                    and tested_target["kataRuntimeClassUID"]
                    and isinstance(comp_uid, str)
                    and comp_uid
                    and comp_uid != tested_target["kataRuntimeClassUID"]
                ):
                    raise FlexCiliumError("governance-evidence-kata-runtimeclass-uid-mismatch")
                if (
                    isinstance(tested_target.get("kataRuntimeHandler"), str)
                    and tested_target["kataRuntimeHandler"]
                    and isinstance(comp_handler, str)
                    and comp_handler
                    and comp_handler != tested_target["kataRuntimeHandler"]
                ):
                    raise FlexCiliumError("governance-evidence-kata-runtimeclass-handler-mismatch")
                if not tested_target.get("kataRuntimeClassUID") and isinstance(comp_uid, str) and comp_uid:
                    tested_target["kataRuntimeClassUID"] = comp_uid
                if not tested_target.get("kataRuntimeHandler") and isinstance(comp_handler, str) and comp_handler:
                    tested_target["kataRuntimeHandler"] = comp_handler
            tested_target["kataRuntimeClassName"] = kata_runtime_class
        raw_receipts = evidence.get("delegatedReceipts", {})
        if not isinstance(raw_receipts, dict):
            raise FlexCiliumError("invalid-delegated-receipts")
        for purpose, rec in raw_receipts.items():
            delegated_receipts[purpose] = {"returncode": 0, "receipt": rec}

    expected_rc_uid = tested_target.get("runtimeClassUID", "")

    # Validate every delegated receipt (applies uniformly to both live and imported evidence,
    # including producer clusterUID, runtimeClass, runtimeClassUID, networkProtocol, and distinct testNamespace).
    delegated_failures = []
    if preflight_gate_reason:
        delegated_failures.append(preflight_gate_reason)
    else:
        required_purposes = [inv["purpose"] for inv in delegated_invocations]
        seen_smoke_namespaces = set()
        for purpose in required_purposes:
            entry = delegated_receipts.get(purpose)
            if entry is None:
                delegated_failures.append(f"{purpose}:missing-delegated-receipt")
                continue
            if entry.get("returncode", 0) != 0:
                delegated_failures.append(f"{purpose}:nonzero-exit")
                continue
            ok, reason = _validate_delegated_receipt(purpose, entry.get("receipt"))
            if not ok:
                delegated_failures.append(reason)
            elif purpose.startswith("network-smoke-"):
                rec = entry["receipt"]
                expected_proto = "TCP" if purpose == "network-smoke-tcp" else "UDP"
                if rec.get("cleanupComplete") is not True:
                    delegated_failures.append(f"{purpose}:cleanup-incomplete")
                if rec.get("networkProtocol") != expected_proto:
                    delegated_failures.append(f"{purpose}:network-protocol-mismatch")
                if rec.get("clusterUID") != target["clusterUID"]:
                    delegated_failures.append(f"{purpose}:cluster-uid-mismatch")
                if rec.get("runtimeClass") != runtime_class:
                    delegated_failures.append(f"{purpose}:runtime-class-mismatch")
                if not valid_uid(expected_rc_uid) or rec.get("runtimeClassUID") != expected_rc_uid:
                    delegated_failures.append(f"{purpose}:runtime-class-uid-mismatch")
                ns = rec.get("testNamespace")
                if not isinstance(ns, str) or not ns.startswith("cetirun-sandbox-probe-"):
                    delegated_failures.append(f"{purpose}:missing-test-namespace-run-identity")
                elif ns in seen_smoke_namespaces:
                    delegated_failures.append(f"{purpose}:duplicate-smoke-run-reused")
                else:
                    seen_smoke_namespaces.add(ns)
                if not _smoke_network_checks_passed(
                    rec,
                    expected_protocol=expected_proto,
                    expected_runtime_class=runtime_class,
                    expected_cluster_uid=target["clusterUID"],
                    expected_runtime_class_uid=expected_rc_uid,
                ):
                    delegated_failures.append(f"{purpose}:incomplete-network-checks")
            elif purpose == "verify":
                rec = entry["receipt"]
                if type(rec.get("checks")) is not int or rec["checks"] < 32:
                    delegated_failures.append("verify:insufficient-cidr-checks")

    required_mandatory = mandatory_cases_for_cluster(effective_kata_pool_present)
    raw_mandatory = evidence.get("mandatoryBaseline", {})
    raw_optional = evidence.get("optionalCapabilities", {})
    if not isinstance(raw_mandatory, dict) or not isinstance(raw_optional, dict):
        raise FlexCiliumError("invalid-governance-case-maps")
    if not effective_kata_pool_present and "kata-pod-connectivity" in raw_mandatory:
        raise FlexCiliumError("governance-evidence-unexpected-kata-case")

    tcp_rec = (delegated_receipts.get("network-smoke-tcp") or {}).get("receipt")
    udp_rec = (delegated_receipts.get("network-smoke-udp") or {}).get("receipt")
    both_smoke_verified = (
        _validate_delegated_receipt("network-smoke-tcp", tcp_rec)[0]
        and _smoke_network_checks_passed(
            tcp_rec,
            expected_protocol="TCP",
            expected_runtime_class=runtime_class,
            expected_cluster_uid=target["clusterUID"],
            expected_runtime_class_uid=expected_rc_uid,
        )
        and _validate_delegated_receipt("network-smoke-udp", udp_rec)[0]
        and _smoke_network_checks_passed(
            udp_rec,
            expected_protocol="UDP",
            expected_runtime_class=runtime_class,
            expected_cluster_uid=target["clusterUID"],
            expected_runtime_class_uid=expected_rc_uid,
        )
        and tcp_rec.get("testNamespace") != udp_rec.get("testNamespace")
    )

    mandatory_results = {}
    for case_id in required_mandatory:
        raw_case = raw_mandatory.get(case_id)
        if not isinstance(raw_case, dict):
            mandatory_results[case_id] = {
                "status": "not-run",
                "witnessReachable": False,
                "reason": "case-not-executed",
            }
            continue
        status = raw_case.get("status", "not-run")
        if status not in CASE_STATUSES:
            mandatory_results[case_id] = {
                "status": "blocked",
                "witnessReachable": False,
                "reason": "invalid-case-status",
            }
            continue
        witness_reachable = raw_case.get("witnessReachable")
        if status == "passed":
            if type(witness_reachable) is not bool:
                mandatory_results[case_id] = {
                    "status": "blocked",
                    "witnessReachable": False,
                    "reason": "missing-or-nontyped-witness-reachability",
                }
                continue
            if witness_reachable is not True:
                mandatory_results[case_id] = {
                    "status": "blocked",
                    "witnessReachable": False,
                    "reason": "unreachable-witness-cannot-pass",
                }
                continue
        elif type(witness_reachable) is not bool:
            witness_reachable = False

        case_out = {
            "status": status,
            "witnessReachable": witness_reachable,
            "reason": str(raw_case.get("reason", status)),
        }
        for opt_field in (
            "delegatedTo",
            "subResults",
            "placement",
            "cidrObservation",
            "siteControls",
            "comparisonRuntimeClass",
            "dnsPeer",
            "dnsBackendPorts",
            "dnsObservations",
            "transportObservations",
            "mtlsObservations",
            "collectorMounts",
        ):
            if isinstance(raw_case.get(opt_field), (str, dict)):
                case_out[opt_field] = copy.deepcopy(raw_case[opt_field])
        for opt_list_field in ("detectedKataPools", "detectedKataNodes"):
            if isinstance(raw_case.get(opt_list_field), list):
                case_out[opt_list_field] = copy.deepcopy(raw_case[opt_list_field])

        # Case-specific typed invariants applied identically to live and imported evidence:
        if case_id == "default-deny-precedence-cidr-ports" and case_out["status"] == "passed":
            if not both_smoke_verified:
                case_out["status"] = "failed"
                case_out["reason"] = "missing-or-invalid-tcp-udp-smoke-receipts"
        override = _check_mandatory_case_consistency(
            case_id,
            case_out,
            expected_runtime_class=runtime_class,
            expected_storage_provisioner=tested_target.get("storageProvisioner", ""),
            expected_site_type=site_type,
            require_metadata_target=bool(metadata_target),
            expected_management_target=management_target,
            expected_metadata_target=metadata_target,
            expected_cidr_restricted_witness=cidr_restricted_witness,
            expected_cidr_outside_witness=cidr_outside_witness,
            expected_kata_runtime_class=kata_runtime_class if effective_kata_pool_present else "",
            expected_kata_runtime_class_uid=(
                tested_target.get("kataRuntimeClassUID", "") if effective_kata_pool_present else ""
            ),
            expected_kata_runtime_handler=(
                tested_target.get("kataRuntimeHandler", "") if effective_kata_pool_present else ""
            ),
        )
        if override is not None:
            case_out["status"], case_out["reason"] = override

        mandatory_results[case_id] = case_out

    # Fail closed if delegated receipts failed for default-deny-precedence-cidr-ports
    if delegated_failures:
        target_case = mandatory_results.get("default-deny-precedence-cidr-ports")
        if target_case is not None and target_case["status"] == "passed":
            target_case["status"] = "failed"
            target_case["reason"] = "delegated-receipt-failure:" + ";".join(delegated_failures)

    optional_results = {
        cap_id: _validate_typed_optional_capability(cap_id, raw_optional.get(cap_id))
        for cap_id in OPTIONAL_CAPABILITY_PROBES
    }

    raw_cleanup = evidence.get("cleanup", {})
    if not isinstance(raw_cleanup, dict):
        cleanup_status = {"complete": False, "verified": False, "remainingResources": ["unknown"]}
    else:
        remaining = raw_cleanup.get("remainingResources", [])
        if not isinstance(remaining, list):
            remaining = ["invalid-cleanup-list"]
        complete = raw_cleanup.get("complete") is True and len(remaining) == 0
        verified = raw_cleanup.get("verified") is True and complete
        cleanup_status = {
            "complete": complete,
            "verified": verified,
            "remainingResources": remaining,
        }
        for extra_key in ("probeNamespace", "probeNamespaceUID", "run", "probePVC", "boundPV", "smokeRuns"):
            if extra_key in raw_cleanup:
                cleanup_status[extra_key] = copy.deepcopy(raw_cleanup[extra_key])

    mandatory_statuses = [item["status"] for item in mandatory_results.values()]
    mandatory_passed = sum(1 for st in mandatory_statuses if st == "passed")
    cleanup_ok = (
        cleanup_status["complete"] is True
        and cleanup_status["verified"] is True
        and len(cleanup_status["remainingResources"]) == 0
    )
    if (
        len(mandatory_results) == 0
        or tested_target.get("runtimeHandler") != runtime_handler
        or delegated_failures
        or not cleanup_ok
        or any(st != "passed" for st in mandatory_statuses)
    ):
        overall = "failed" if ("failed" in mandatory_statuses or delegated_failures) else "blocked"
    else:
        overall = "passed"

    return {
        "version": "v1",
        "command": "verify-governance",
        "status": overall,
        "qualifiesExecution": False,
        "clusterUID": target["clusterUID"],
        "siteType": site_type,
        "testedTarget": tested_target,
        "kataPoolPresent": bool(effective_kata_pool_present),
        "delegatedTools": [
            "scripts/sandbox-platform-qualify.py",
            "scripts/native-network-check.py",
        ],
        "delegatedInvocations": [
            {"tool": inv["tool"], "purpose": inv["purpose"], "argv": inv["argv"]}
            for inv in delegated_invocations
        ],
        "delegatedReceiptFailures": delegated_failures,
        "mandatoryBaseline": mandatory_results,
        "optionalCapabilities": optional_results,
        "cleanup": cleanup_status,
        "summary": {
            "mandatoryTotal": len(mandatory_results),
            "mandatoryPassed": mandatory_passed,
            "optionalPassed": [k for k, v in optional_results.items() if v["status"] == "passed"],
            "optionalNotPassed": [k for k, v in optional_results.items() if v["status"] != "passed"],
        },
    }


def _validate_peer(
    peer,
    *,
    require_ips=False,
    forbid_ips=False,
    forbid_selector=False,
    require_gateway_label=False,
    service_cidrs=None,
    pod_cidrs=None,
):
    if not isinstance(peer, dict):
        raise FlexCiliumError("invalid-topology-peer")
    allowed = {"name", "namespace", "uid", "ips", "podSelector"}
    if not set(peer).issubset(allowed):
        raise FlexCiliumError("unknown-topology-peer-field")
    if not valid_dns_subdomain(peer.get("name")) or not valid_uid(peer.get("uid")):
        raise FlexCiliumError("invalid-peer-name-or-uid")
    namespace = peer.get("namespace", "")
    if namespace != "" and not valid_dns_label(namespace):
        raise FlexCiliumError("invalid-peer-namespace")

    selector = peer.get("podSelector")
    has_selector = isinstance(selector, dict) and len(selector) > 0
    if selector is not None:
        if not isinstance(selector, dict):
            raise FlexCiliumError("invalid-peer-pod-selector")
        for key, value in selector.items():
            if (
                key == "io.kubernetes.pod.namespace"
                or not _valid_qualified_label_key(key)
                or not isinstance(value, str)
                or (value != "" and not valid_uid(value))
            ):
                raise FlexCiliumError("invalid-peer-pod-selector-entry")
    if forbid_selector and has_selector:
        raise FlexCiliumError("pod-selector-unsupported-for-peer-type")
    if has_selector and not namespace:
        raise FlexCiliumError("selector-bound-peer-requires-namespace")

    ips = peer.get("ips")
    if ips is not None:
        if not isinstance(ips, list):
            raise FlexCiliumError("invalid-peer-ips")
        for raw_ip in ips:
            if parse_ipv4_address(raw_ip) is None:
                raise FlexCiliumError("invalid-peer-ipv4-address")
    ip_list = ips or []

    if forbid_ips and len(ip_list) > 0:
        raise FlexCiliumError("selector-bound-ingress-must-not-pin-ips")
    if (require_ips or not has_selector) and len(ip_list) == 0:
        raise FlexCiliumError("peer-requires-resolved-ips")

    if has_selector and service_cidrs is not None and pod_cidrs is not None and not forbid_ips:
        for raw_ip in ip_list:
            addr = ipaddress.ip_address(raw_ip)
            if not any(addr in net for net in service_cidrs) or any(addr in net for net in pod_cidrs):
                raise FlexCiliumError("selector-bound-service-peer-must-pin-service-ips")

    if require_gateway_label and has_selector:
        if selector.get(PROTECTED_PEER_LABEL) != PROTECTED_PEER_AI_GATEWAY:
            raise FlexCiliumError("selector-bound-gateway-requires-protected-peer-label")


def _validate_ports(ports, *, allowed_protocols=None):
    if not isinstance(ports, list) or len(ports) == 0:
        raise FlexCiliumError("destination-requires-ports")
    valid_protocols = set(allowed_protocols) if allowed_protocols is not None else {"TCP", "UDP"}
    for port in ports:
        if not isinstance(port, dict) or not set(port).issubset({"port", "protocol"}):
            raise FlexCiliumError("invalid-destination-port")
        num = port.get("port")
        proto = port.get("protocol")
        if proto is None or proto == "":
            proto = "TCP"
        if type(num) is not int or num < 1 or num > 65535:
            raise FlexCiliumError("invalid-destination-port-number")
        if proto not in ("TCP", "UDP", "SCTP") or proto not in valid_protocols:
            raise FlexCiliumError("unsupported-destination-port-protocol")


def _validate_topology(
    topology,
    *,
    allow_pod_selectors=True,
    allowed_protocols=None,
    ip_families=None,
    kubernetes_access=False,
):
    if not isinstance(topology, dict):
        raise FlexCiliumError("missing-platform-topology")
    if not set(topology).issubset(ALLOWED_TOPOLOGY_KEYS):
        raise FlexCiliumError("unknown-topology-field")
    if not trimmed_nonempty(topology.get("revision"), 128):
        raise FlexCiliumError("topology-revision-required")
    if topology.get("managedPeersComplete") is not True:
        raise FlexCiliumError("topology-managed-peers-complete-required")
    if ip_families is not None and "IPv4" not in ip_families:
        raise FlexCiliumError("topology-ipv4-not-in-capabilities-ipFamilies")

    cidr_maps = {}
    for field in ("podCIDRs", "serviceCIDRs", "nodeCIDRs", "managementCIDRs", "metadataCIDRs"):
        raw_list = topology.get(field)
        if not isinstance(raw_list, list) or len(raw_list) == 0:
            raise FlexCiliumError(f"topology-missing-{field}")
        nets = []
        for raw in raw_list:
            net = parse_ipv4_cidr(raw)
            if net is None:
                raise FlexCiliumError(f"topology-invalid-cidr-{field}")
            nets.append(net)
        cidr_maps[field] = nets

    hard_denied = (
        list(MANDATORY_EXCLUSION_CIDRS)
        + cidr_maps["nodeCIDRs"]
        + cidr_maps["managementCIDRs"]
        + cidr_maps["metadataCIDRs"]
    )
    if any(net.prefixlen == 0 for net in hard_denied + cidr_maps["podCIDRs"] + cidr_maps["serviceCIDRs"]):
        raise FlexCiliumError("topology-internal-cidrs-cover-entire-ipv4-space")

    dns_peers = topology.get("dns")
    if not isinstance(dns_peers, list) or len(dns_peers) == 0:
        raise FlexCiliumError("topology-dns-peers-required")
    dns_ips = set()
    for peer in dns_peers:
        _validate_peer(
            peer,
            require_ips=True,
            forbid_selector=not allow_pod_selectors,
            service_cidrs=cidr_maps["serviceCIDRs"],
            pod_cidrs=cidr_maps["podCIDRs"],
        )
        dns_ips.update(peer.get("ips", []))
    for raw_ip in sorted(dns_ips):
        ip_net = ipaddress.ip_network(f"{raw_ip}/32")
        if any(ip_net.overlaps(denied) for denied in hard_denied):
            raise FlexCiliumError("topology-required-destination-overlaps-hard-denied")

    resolvers = topology.get("dnsResolverIPs")
    if not isinstance(resolvers, list) or not (1 <= len(resolvers) <= 3):
        raise FlexCiliumError("topology-dns-resolver-ips-must-be-1-to-3")
    for resolver_ip in resolvers:
        if parse_ipv4_address(resolver_ip) is None or resolver_ip not in dns_ips:
            raise FlexCiliumError("topology-dns-resolver-not-in-dns-peers")

    def _validate_required_destination_conflicts(dest):
        peer_ips = dest["peer"].get("ips") or []
        for port in dest["ports"]:
            proto = port.get("protocol") or "TCP"
            if port.get("port") == 53 and proto in ("TCP", "UDP"):
                if any(raw_ip not in dns_ips for raw_ip in peer_ips):
                    raise FlexCiliumError("topology-port-53-reserved-for-dns-peers")
        for raw_ip in peer_ips:
            ip_net = ipaddress.ip_network(f"{raw_ip}/32")
            if any(ip_net.overlaps(denied) for denied in hard_denied):
                raise FlexCiliumError("topology-required-destination-overlaps-hard-denied")

    gateways = topology.get("gateway")
    if not isinstance(gateways, list) or len(gateways) == 0:
        raise FlexCiliumError("topology-gateway-destinations-required")
    for dest in gateways:
        if not isinstance(dest, dict) or not set(dest).issubset({"peer", "ports", "trustedProxyCIDRs"}):
            raise FlexCiliumError("invalid-gateway-destination")
        if dest.get("trustedProxyCIDRs"):
            raise FlexCiliumError("gateway-cannot-declare-trusted-proxy-cidrs")
        _validate_peer(
            dest.get("peer"),
            require_ips=True,
            forbid_selector=not allow_pod_selectors,
            require_gateway_label=True,
            service_cidrs=cidr_maps["serviceCIDRs"],
            pod_cidrs=cidr_maps["podCIDRs"],
        )
        _validate_ports(dest.get("ports"), allowed_protocols=allowed_protocols)
        _validate_required_destination_conflicts(dest)

    proxy_exclusions = (
        list(MANDATORY_EXCLUSION_CIDRS)
        + cidr_maps["serviceCIDRs"]
        + cidr_maps["nodeCIDRs"]
        + cidr_maps["managementCIDRs"]
        + cidr_maps["metadataCIDRs"]
    )
    for dest in topology.get("ingress", []):
        if not isinstance(dest, dict) or not set(dest).issubset({"peer", "ports", "trustedProxyCIDRs"}):
            raise FlexCiliumError("invalid-ingress-destination")
        peer = dest.get("peer")
        has_selector = isinstance(peer, dict) and bool(peer.get("podSelector"))
        _validate_peer(peer, forbid_ips=has_selector, forbid_selector=not allow_pod_selectors)
        _validate_ports(dest.get("ports"), allowed_protocols=allowed_protocols)
        trusted_cidrs = dest.get("trustedProxyCIDRs", [])
        if has_selector:
            if not isinstance(trusted_cidrs, list) or len(trusted_cidrs) == 0:
                raise FlexCiliumError("selector-bound-ingress-requires-trusted-proxy-cidrs")
            for raw_cidr in trusted_cidrs:
                net = parse_ipv4_cidr(raw_cidr)
                if net is None or str(net) != raw_cidr:
                    raise FlexCiliumError("invalid-trusted-proxy-cidr")
                if not any(net.subnet_of(pod_net) for pod_net in cidr_maps["podCIDRs"]):
                    raise FlexCiliumError("trusted-proxy-cidr-must-be-within-pod-cidrs")
                if any(net.overlaps(excl) for excl in proxy_exclusions):
                    raise FlexCiliumError("trusted-proxy-cidr-overlaps-excluded-network")
        elif trusted_cidrs:
            raise FlexCiliumError("trusted-proxy-cidrs-require-selector-bound-ingress")

    for dest in topology.get("kubernetesAPI", []):
        if not isinstance(dest, dict) or not set(dest).issubset({"peer", "ports", "trustedProxyCIDRs"}):
            raise FlexCiliumError("invalid-kubernetes-api-destination")
        if dest.get("trustedProxyCIDRs"):
            raise FlexCiliumError("kubernetes-api-cannot-declare-trusted-proxy-cidrs")
        _validate_peer(dest.get("peer"), require_ips=True, forbid_selector=True)
        _validate_ports(dest.get("ports"), allowed_protocols=allowed_protocols)
        if kubernetes_access:
            _validate_required_destination_conflicts(dest)

    for peer in topology.get("peers", []):
        _validate_peer(peer, require_ips=True, forbid_selector=True)

    # Cross-topology peer identity and IP uniqueness check mirroring sandboxpolicy/network.go:
    # distinct peer UIDs cannot share an IP, and a repeated UID must carry identical membership.
    all_peers = []
    all_peers.extend(topology.get("peers", []))
    all_peers.extend(topology.get("dns", []))
    for group_key in ("gateway", "ingress", "kubernetesAPI"):
        for dest in topology.get(group_key, []):
            all_peers.append(dest["peer"])

    seen_uid_membership = {}
    seen_ip_owner = {}
    for peer in all_peers:
        uid = peer["uid"]
        canonical = (
            peer.get("name", ""),
            peer.get("namespace", ""),
            tuple(sorted(set(peer.get("ips") or []))),
            tuple(sorted((peer.get("podSelector") or {}).items())),
        )
        if uid in seen_uid_membership and seen_uid_membership[uid] != canonical:
            raise FlexCiliumError("topology-peer-uid-inconsistent-membership")
        seen_uid_membership[uid] = canonical
        for ip in canonical[2]:
            owner = seen_ip_owner.get(ip)
            if owner is not None and owner != uid:
                raise FlexCiliumError("topology-ip-shared-by-distinct-peers")
            seen_ip_owner[ip] = uid


def _validate_egress_sni(egress_sni):
    if not isinstance(egress_sni, dict) or set(egress_sni) != {"envoyImage", "initImage"}:
        raise FlexCiliumError("invalid-egress-sni-registration")
    if not PINNED_IMAGE_RE.fullmatch(str(egress_sni.get("envoyImage", ""))):
        raise FlexCiliumError("egress-sni-envoy-image-must-be-digest-pinned")
    if not PINNED_IMAGE_RE.fullmatch(str(egress_sni.get("initImage", ""))):
        raise FlexCiliumError("egress-sni-init-image-must-be-digest-pinned")


def _validate_mtls_reference(ref):
    if not isinstance(ref, dict) or not set(ref).issubset({"namespace", "name", "uid", "resourceVersion"}):
        raise FlexCiliumError("invalid-ingress-mtls-reference")
    ns = ref.get("namespace")
    name = ref.get("name")
    uid = ref.get("uid")
    rv = ref.get("resourceVersion", "")
    if not valid_dns_label(ns) or not valid_dns_subdomain(name) or not valid_uid(uid):
        raise FlexCiliumError("invalid-ingress-mtls-reference")
    if not isinstance(rv, str) or rv.strip() != rv:
        raise FlexCiliumError("invalid-ingress-mtls-reference")
    return f"{ns}/{name}"


def _validate_mtls_client_uri(value, agent_uid):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(ch in value for ch in ("*", "\r", "\n", "\t", " "))
    ):
        raise FlexCiliumError("invalid-ingress-mtls-client-uri")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "spiffe"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path
    ):
        raise FlexCiliumError("invalid-ingress-mtls-client-uri")
    # Match Go net/url.Parse: reject malformed %-escapes and any path where Go sets
    # uri.RawPath != "" (for example %2F / %2f escaped separators or non-canonical escapes).
    if re.search(r"%(?![0-9A-Fa-f]{2})", parsed.path):
        raise FlexCiliumError("invalid-ingress-mtls-client-uri")
    unescaped_path = unquote(parsed.path)
    if quote(unescaped_path, safe=GO_URL_PATH_SAFE) != parsed.path:
        raise FlexCiliumError("invalid-ingress-mtls-client-uri")
    if not unescaped_path.endswith(f"/{agent_uid}"):
        raise FlexCiliumError("invalid-ingress-mtls-client-uri")


def _validate_ingress_mtls(ingress_mtls):
    if not isinstance(ingress_mtls, dict) or set(ingress_mtls) != {"image", "bindings"}:
        raise FlexCiliumError("invalid-ingress-mtls-registration")
    if not PINNED_IMAGE_RE.fullmatch(str(ingress_mtls.get("image", ""))):
        raise FlexCiliumError("ingress-mtls-image-must-be-digest-pinned")
    bindings = ingress_mtls.get("bindings")
    if not isinstance(bindings, list) or len(bindings) > 128:
        raise FlexCiliumError("ingress-mtls-bindings-must-be-bounded-list")

    allowed_binding_keys = {
        "agentUID", "namespace", "harness", "port", "terminal", "desktop",
        "serverSecret", "clientSecret", "gateway", "clientURI", "chatClients",
    }
    required_binding_keys = {
        "agentUID", "namespace", "harness", "port", "terminal",
        "serverSecret", "clientSecret", "gateway", "clientURI",
    }
    seen_agents = set()
    seen_secrets = set()
    for binding in bindings:
        if not isinstance(binding, dict) or not set(binding).issubset(allowed_binding_keys) or not required_binding_keys.issubset(binding):
            raise FlexCiliumError("invalid-ingress-mtls-binding")
        agent_uid = binding["agentUID"]
        ns = binding["namespace"]
        harness = binding["harness"]
        port = binding["port"]
        terminal = binding["terminal"]
        desktop = binding.get("desktop", False)
        if (
            not valid_uid(agent_uid)
            or not valid_dns_label(ns)
            or harness not in ("openclaw", "hermes", "custom")
            or type(port) is not int
            or port < 1024
            or port > 65535
            or port in MTLS_RESERVED_PRIMARY_PORTS
            or type(terminal) is not bool
            or type(desktop) is not bool
            or (desktop and port in MTLS_RESERVED_DESKTOP_PORTS)
        ):
            raise FlexCiliumError("invalid-ingress-mtls-binding")
        if harness == "hermes" and port == 9120:
            raise FlexCiliumError("invalid-ingress-mtls-binding")
        chat_clients = binding.get("chatClients", [])
        if not isinstance(chat_clients, list):
            raise FlexCiliumError("invalid-ingress-mtls-binding")
        if (harness == "custom" and desktop) or (harness != "custom" and len(chat_clients) != 0) or len(chat_clients) > 8:
            raise FlexCiliumError("invalid-ingress-mtls-binding")

        server_key = _validate_mtls_reference(binding["serverSecret"])
        client_key = _validate_mtls_reference(binding["clientSecret"])
        _validate_mtls_reference(binding["gateway"])
        gw_ns = binding["gateway"]["namespace"]
        if binding["serverSecret"]["namespace"] != ns or binding["clientSecret"]["namespace"] != gw_ns or gw_ns == ns:
            raise FlexCiliumError("invalid-ingress-mtls-binding-namespaces")
        _validate_mtls_client_uri(binding["clientURI"], agent_uid)

        if agent_uid in seen_agents:
            raise FlexCiliumError("duplicate-ingress-mtls-agent-binding")
        seen_agents.add(agent_uid)

        binding_secrets = [server_key, client_key]
        chat_namespaces = set()
        chat_uris = {binding["clientURI"]}
        for chat_client in chat_clients:
            if not isinstance(chat_client, dict) or set(chat_client) != {"secret", "uri", "podLabels"}:
                raise FlexCiliumError("invalid-ingress-mtls-chat-client")
            chat_secret_key = _validate_mtls_reference(chat_client["secret"])
            _validate_mtls_client_uri(chat_client["uri"], agent_uid)
            c_ns = chat_client["secret"]["namespace"]
            c_labels = chat_client["podLabels"]
            if (
                c_ns == ns
                or c_ns in chat_namespaces
                or chat_client["uri"] in chat_uris
                or not isinstance(c_labels, dict)
                or not (1 <= len(c_labels) <= 16)
            ):
                raise FlexCiliumError("invalid-ingress-mtls-chat-client")
            for key, value in c_labels.items():
                if not _valid_qualified_label_key(key) or not isinstance(value, str) or not value or not valid_uid(value):
                    raise FlexCiliumError("invalid-ingress-mtls-chat-client")
            chat_namespaces.add(c_ns)
            chat_uris.add(chat_client["uri"])
            binding_secrets.append(chat_secret_key)

        for secret_key in binding_secrets:
            if secret_key in seen_secrets:
                raise FlexCiliumError("duplicate-ingress-mtls-secret-binding")
            seen_secrets.add(secret_key)


def _count_platform_control_input_entries(platform):
    """Count aggregate compiler control input entries per platform (matching sandboxpolicy.validateControlInput)."""
    topology = platform.get("topology") if isinstance(platform.get("topology"), dict) else {}
    count = 0
    for key in ("podCIDRs", "serviceCIDRs", "nodeCIDRs", "managementCIDRs", "metadataCIDRs", "dnsResolverIPs"):
        values = topology.get(key)
        if isinstance(values, list):
            count += len(values)
    identities = platform.get("identities")
    if isinstance(identities, list):
        count += len(identities)
    grants = platform.get("grants")
    if isinstance(grants, list):
        count += len(grants)
        for grant in grants:
            if not isinstance(grant, dict):
                continue
            rules = grant.get("rules")
            if isinstance(rules, list):
                count += len(rules)
                for rule in rules:
                    if not isinstance(rule, dict):
                        continue
                    for rkey in ("apiGroups", "resources", "resourceNames", "nonResourceURLs", "verbs"):
                        rvals = rule.get(rkey)
                        if isinstance(rvals, list):
                            count += len(rvals)
    for key in ("dns", "peers"):
        peers = topology.get(key)
        if isinstance(peers, list):
            count += len(peers)
            for peer in peers:
                if not isinstance(peer, dict):
                    continue
                if isinstance(peer.get("ips"), list):
                    count += len(peer["ips"])
                if isinstance(peer.get("podSelector"), dict):
                    count += len(peer["podSelector"])
    for key in ("gateway", "ingress", "kubernetesAPI"):
        dests = topology.get(key)
        if isinstance(dests, list):
            count += len(dests)
            for dest in dests:
                if not isinstance(dest, dict):
                    continue
                peer = dest.get("peer") if isinstance(dest.get("peer"), dict) else {}
                if isinstance(peer.get("ips"), list):
                    count += len(peer["ips"])
                if isinstance(peer.get("podSelector"), dict):
                    count += len(peer["podSelector"])
                if isinstance(dest.get("trustedProxyCIDRs"), list):
                    count += len(dest["trustedProxyCIDRs"])
                if isinstance(dest.get("ports"), list):
                    count += len(dest["ports"])
    return count


def _sandbox_platform_value(value):
    return isinstance(value, str) and value != "" and value.strip() == value


def _identity_value(value):
    return (
        isinstance(value, str)
        and value != ""
        and value.strip() == value
        and not any(unicodedata.category(ch) == "Cc" for ch in value)
    )


def _valid_path_segment_name(value):
    """Match k8s.io/apimachinery/pkg/api/validation/path.IsValidPathSegmentName."""
    return (
        isinstance(value, str)
        and value != ""
        and value not in (".", "..")
        and "/" not in value
        and "%" not in value
    )


def _validate_platform_identities_and_grants(platform, caps, role_names, *, reject_fabricated_pins=False):
    """Match Operator sandboxplatform/kubernetes.go + sandboxpolicy/identity_approval.go + network.go rules."""
    raw_grants = platform.get("grants")
    if raw_grants is not None and not isinstance(raw_grants, list):
        raise FlexCiliumError("invalid-platform-grants")
    grants = raw_grants if isinstance(raw_grants, list) else []

    raw_identities = platform.get("identities")
    if raw_identities is not None and not isinstance(raw_identities, list):
        raise FlexCiliumError("invalid-platform-identities")
    identities = raw_identities if isinstance(raw_identities, list) else []

    raw_audience = platform.get("kubernetesAudience", "")
    if not isinstance(raw_audience, str):
        raise FlexCiliumError("invalid-platform-kubernetes-audience")
    audience = raw_audience

    raw_exp = platform.get("tokenExpirationSeconds", 0)
    if type(raw_exp) is not int:
        raise FlexCiliumError("invalid-platform-token-expiration-seconds")
    expiration = raw_exp

    if expiration != 0 and (expiration < 600 or expiration > 3600):
        raise FlexCiliumError("platform-token-expiration-out-of-range")

    k8s_cap = caps.get("kubernetesAccess") is True
    entra_cap = caps.get("entraID") is True

    if len(grants) != 0 and not k8s_cap:
        raise FlexCiliumError("platform-grants-require-kubernetesAccess-capability")

    if (len(identities) != 0 or audience != "" or expiration != 0) and caps.get("profile") == "native-single-start":
        if not k8s_cap and not entra_cap:
            raise FlexCiliumError("platform-identity-requires-kubernetesAccess-or-entraID-capability")

    if audience != "" or len(grants) != 0 or len(identities) != 0:
        if not _sandbox_platform_value(audience) or audience == ENTRA_AUDIENCE:
            raise FlexCiliumError("platform-kubernetes-audience-required-and-distinct-from-entra")

    # Validate identities (mirrors sandboxpolicy.ValidateIdentityApprovals + validateSandboxPlatformIdentities).
    allowed_identity_keys = {"agentUID", "namespace", "serviceAccountName", "revision", "kubernetes", "entra"}
    allowed_entra_keys = {"clientID", "tenantID"}
    seen_agents = set()
    seen_accounts = set()
    for identity in identities:
        if not isinstance(identity, dict) or not set(identity).issubset(allowed_identity_keys):
            raise FlexCiliumError("invalid-platform-identity-approval")
        agent_uid = identity.get("agentUID", "")
        ns = identity.get("namespace", "")
        sa = identity.get("serviceAccountName", "")
        rev = identity.get("revision", "")
        k8s_flag = identity.get("kubernetes", False)
        entra_obj = identity.get("entra")
        if type(k8s_flag) is not bool:
            raise FlexCiliumError("invalid-platform-identity-approval")
        account = (ns, sa)
        if (
            not valid_uid(agent_uid)
            or agent_uid in seen_agents
            or account in seen_accounts
            or not valid_dns_label(ns)
            or sa == "default"
            or not valid_dns_subdomain(sa)
            or not _identity_value(rev)
            or (not k8s_flag and entra_obj is None)
        ):
            raise FlexCiliumError("invalid-platform-identity-approval")
        if reject_fabricated_pins and is_fabricated_pin(agent_uid):
            raise FlexCiliumError("fabricated-platform-identity-agent-uid")
        if entra_obj is not None:
            if not isinstance(entra_obj, dict) or not set(entra_obj).issubset(allowed_entra_keys):
                raise FlexCiliumError("invalid-platform-entra-identity-approval")
            if not _identity_value(entra_obj.get("clientID", "")) or not _identity_value(entra_obj.get("tenantID", "")):
                raise FlexCiliumError("invalid-platform-entra-identity-approval")
            if not entra_cap:
                raise FlexCiliumError("platform-entra-identity-requires-entraID-capability")
        if k8s_flag and not k8s_cap:
            raise FlexCiliumError("platform-kubernetes-identity-requires-kubernetesAccess-capability")
        seen_agents.add(agent_uid)
        seen_accounts.add(account)

    # Validate grants (mirrors sandboxplatform.validateSandboxPlatformGrants).
    allowed_grant_keys = {
        "policyUID", "namespace", "roleRef", "roleUID", "roleResourceVersion", "revision", "rules",
    }
    allowed_role_ref_keys = {"apiGroup", "kind", "name"}
    allowed_rule_keys = {"verbs", "apiGroups", "resources", "resourceNames", "nonResourceURLs"}
    for grant in grants:
        if not isinstance(grant, dict) or not set(grant).issubset(allowed_grant_keys):
            raise FlexCiliumError("invalid-platform-grant")
        policy_uid = grant.get("policyUID", "")
        role_uid = grant.get("roleUID", "")
        role_rv = grant.get("roleResourceVersion", "")
        rev = grant.get("revision", "")
        ns = grant.get("namespace", "")
        role_ref = grant.get("roleRef")
        rules = grant.get("rules")
        if (
            not valid_uid(policy_uid)
            or not valid_uid(role_uid)
            or not _sandbox_platform_value(role_rv)
            or not _sandbox_platform_value(rev)
            or not isinstance(ns, str)
            or (ns != "" and not valid_dns_label(ns))
            or not isinstance(role_ref, dict)
            or not set(role_ref).issubset(allowed_role_ref_keys)
            or role_ref.get("apiGroup") != RBAC_API_GROUP
            or role_ref.get("kind") != "ClusterRole"
            or not _valid_path_segment_name(role_ref.get("name", ""))
            or not isinstance(rules, list)
            or len(rules) == 0
        ):
            raise FlexCiliumError("invalid-platform-grant")
        if reject_fabricated_pins and (is_fabricated_pin(policy_uid) or is_fabricated_pin(role_uid)):
            raise FlexCiliumError("fabricated-platform-grant-uid")
        for rule in rules:
            if not isinstance(rule, dict) or not set(rule).issubset(allowed_rule_keys):
                raise FlexCiliumError("invalid-platform-grant-rule")
            for r_field, r_val in rule.items():
                if not isinstance(r_val, list) or not all(isinstance(item, str) for item in r_val):
                    raise FlexCiliumError("invalid-platform-grant-rule")
        role_names.add(role_ref["name"])


def _validate_registration_and_platform(
    sandbox_type,
    registration,
    platform,
    runtime_classes,
    role_names,
    *,
    allow_registration_storage_allowlist=False,
    storage_classes=None,
    require_unavailable=False,
    reject_fabricated_pins=False,
):
    if sandbox_type not in ("kata", "gvisor", "container"):
        raise FlexCiliumError("unsupported-sandbox-type")
    allowed_reg_keys = {"Capabilities", "Available"}
    if allow_registration_storage_allowlist:
        allowed_reg_keys = {"Capabilities", "Available", "allowedHomeStorageClasses"}
    if not isinstance(registration, dict) or not {"Capabilities", "Available"}.issubset(registration) or not set(registration).issubset(allowed_reg_keys):
        raise FlexCiliumError("registration-requires-exact-Capabilities-and-Available")
    if "allowedHomeStorageClasses" in registration:
        reg_scs = registration["allowedHomeStorageClasses"]
        if not isinstance(reg_scs, list) or len(reg_scs) == 0 or len(set(reg_scs)) != len(reg_scs):
            raise FlexCiliumError("registration-allowedHomeStorageClasses-must-be-unique-nonempty")
        for sc_name in reg_scs:
            if not isinstance(sc_name, str) or not valid_dns_subdomain(sc_name) or not storage_classes or sc_name not in storage_classes:
                raise FlexCiliumError("registration-storage-class-not-pinned")
    if type(registration["Available"]) is not bool:
        raise FlexCiliumError("registration-available-must-be-bool")
    if require_unavailable and registration["Available"] is not False:
        raise FlexCiliumError("registration-draft-must-keep-available-false")

    caps = registration["Capabilities"]
    if not isinstance(caps, dict) or not set(caps).issubset(ALLOWED_CAPABILITY_KEYS):
        raise FlexCiliumError("unknown-or-invalid-capabilities")

    bool_cap_keys = (
        "hostResourceLimits",
        "perContainerResourceLimits",
        "requirePerContainerResourceLimits",
        "readOnlyRootFilesystem",
        "guestExternalNetwork",
        "denyPrecedence",
        "nodeTraffic",
        "dnsIPRestrictions",
        "blockedPorts",
        "blockedFQDNs",
        "authenticatedIngress",
        "disabledIngress",
        "mutualTLS",
        "kubernetesAccess",
        "entraID",
        "skillsStorage",
        "enforcementObservation",
        "restrictiveFailure",
    )
    for bool_key in bool_cap_keys:
        if bool_key in caps and type(caps[bool_key]) is not bool:
            raise FlexCiliumError(f"capability-must-be-bool:{bool_key}")

    profile = caps.get("profile", "")
    if not isinstance(profile, str) or profile not in ("", "native-single-start"):
        raise FlexCiliumError("unsupported-registration-profile")

    if sandbox_type == "container":
        if profile != "native-single-start":
            raise FlexCiliumError("container-requires-native-single-start-profile")
        if caps.get("perContainerResourceLimits") is not True:
            raise FlexCiliumError("container-requires-perContainerResourceLimits")
    elif profile == "native-single-start":
        if sandbox_type != "kata":
            raise FlexCiliumError("native-single-start-requires-kata-or-container")
        if caps.get("perContainerResourceLimits") is True or caps.get("requirePerContainerResourceLimits") is True:
            raise FlexCiliumError("native-kata-forbids-perContainerResourceLimits")

    if profile == "native-single-start":
        if caps.get("hostResourceLimits") is not True:
            raise FlexCiliumError("native-single-start-requires-hostResourceLimits")
        if caps.get("enforcementObservation") is True or caps.get("restrictiveFailure") is True:
            raise FlexCiliumError("native-single-start-forbids-enforcementObservation-and-restrictiveFailure")
    else:
        if caps.get("skillsStorage") is False:
            raise FlexCiliumError("qualified-profile-forbids-skillsStorage-false")

    if caps.get("requirePerContainerResourceLimits") is True and caps.get("perContainerResourceLimits") is not True:
        raise FlexCiliumError("requirePerContainerResourceLimits-needs-perContainerResourceLimits")
    rc_name = caps.get("runtimeClassName")
    if not isinstance(rc_name, str) or rc_name not in runtime_classes:
        raise FlexCiliumError("registration-runtimeClassName-not-pinned")
    if not trimmed_nonempty(caps.get("revision"), 128):
        raise FlexCiliumError("registration-revision-required")

    home_modes = caps.get("homeAccessModes")
    if profile == "native-single-start":
        if not isinstance(home_modes, list) or len(home_modes) == 0:
            raise FlexCiliumError("registration-homeAccessModes-required")
        if len(set(home_modes)) != len(home_modes) or not set(home_modes).issubset({"ReadWriteOncePod", "ReadWriteOnce"}):
            raise FlexCiliumError("invalid-registration-homeAccessModes")
    elif home_modes is not None:
        if not isinstance(home_modes, list) or not set(home_modes).issubset({"ReadWriteOncePod", "ReadWriteOnce"}):
            raise FlexCiliumError("invalid-registration-homeAccessModes")

    ip_families = caps.get("ipFamilies")
    if not isinstance(ip_families, list) or len(ip_families) == 0 or not set(ip_families).issubset({"IPv4", "IPv6"}):
        raise FlexCiliumError("invalid-registration-ipFamilies")
    protocols = caps.get("protocols")
    if (
        not isinstance(protocols, list)
        or "TCP" not in protocols
        or "UDP" not in protocols
        or not set(protocols).issubset({"TCP", "UDP", "SCTP"})
    ):
        raise FlexCiliumError("registration-protocols-must-include-TCP-and-UDP")

    if profile == "native-single-start":
        for mandatory_net in ("guestExternalNetwork", "denyPrecedence", "nodeTraffic", "dnsIPRestrictions"):
            if caps.get(mandatory_net) is not True:
                raise FlexCiliumError(f"mandatory-capability-missing:{mandatory_net}")

    if not isinstance(platform, dict) or not set(platform).issubset(ALLOWED_PLATFORM_KEYS):
        raise FlexCiliumError("unknown-or-invalid-platform-fields")
    adapter = platform.get("adapter")
    if not isinstance(adapter, dict) or set(adapter) != {"name", "revision", "qualified", "available"}:
        raise FlexCiliumError("invalid-platform-adapter")
    if type(adapter.get("qualified")) is not bool or type(adapter.get("available")) is not bool:
        raise FlexCiliumError("invalid-platform-adapter")
    if not trimmed_nonempty(adapter.get("revision"), 128):
        raise FlexCiliumError("platform-adapter-revision-required")
    if profile == "native-single-start":
        if adapter.get("name") != "cilium" or adapter.get("qualified") is not False:
            raise FlexCiliumError("native-single-start-requires-cilium-unqualified-available-adapter")
    else:
        if adapter.get("name") != "azure-cni-overlay-cilium" or adapter.get("qualified") is not True:
            raise FlexCiliumError("qualified-profile-requires-azure-cni-overlay-cilium-qualified-adapter")
    if adapter.get("available") is not True:
        raise FlexCiliumError("platform-adapter-must-be-available")
    _validate_topology(
        platform.get("topology"),
        allow_pod_selectors=(profile == "native-single-start"),
        allowed_protocols=protocols,
        ip_families=ip_families,
        kubernetes_access=(caps.get("kubernetesAccess") is True),
    )
    if caps.get("authenticatedIngress") is True:
        ingress_dests = (platform.get("topology") or {}).get("ingress")
        has_usable_ingress = (
            isinstance(ingress_dests, list)
            and len(ingress_dests) > 0
            and all(
                isinstance(dest, dict)
                and isinstance(dest.get("peer"), dict)
                and bool(dest["peer"].get("namespace"))
                for dest in ingress_dests
            )
        )
        if not has_usable_ingress:
            raise FlexCiliumError("authenticated-ingress-requires-registered-ingress-destination")

    if caps.get("blockedFQDNs") is True:
        if profile != "native-single-start" or "egressSNI" not in platform:
            raise FlexCiliumError("blockedFQDNs-requires-egressSNI-registration")
        _validate_egress_sni(platform["egressSNI"])
    elif "egressSNI" in platform:
        raise FlexCiliumError("egressSNI-requires-blockedFQDNs-true")

    if caps.get("mutualTLS") is True:
        if profile != "native-single-start" or "ingressMTLS" not in platform:
            raise FlexCiliumError("mutualTLS-requires-ingressMTLS-registration")
        _validate_ingress_mtls(platform["ingressMTLS"])
    elif "ingressMTLS" in platform:
        raise FlexCiliumError("ingressMTLS-requires-mutualTLS-true")

    if "egressSNI" in platform and "ingressMTLS" in platform:
        if platform["egressSNI"]["envoyImage"] != platform["ingressMTLS"]["image"]:
            raise FlexCiliumError("egressSNI-and-ingressMTLS-must-share-envoy-image")

    _validate_platform_identities_and_grants(
        platform,
        caps,
        role_names,
        reject_fabricated_pins=reject_fabricated_pins,
    )

    if _count_platform_control_input_entries(platform) > MAX_PLATFORM_CONTROL_INPUT_ENTRIES:
        raise FlexCiliumError("platform-control-input-budget-exceeded")


def validate_platform_v2_document(
    document,
    *,
    reject_fabricated_pins=False,
    require_unavailable=False,
    rendered_json=None,
):
    """Validate a platform.json v2 document against the PR-1 Operator schema, token, and byte bounds."""
    if not isinstance(document, dict):
        raise FlexCiliumError("platform-document-must-be-object")
    if _contains_null(document):
        raise FlexCiliumError("platform-document-forbids-null-values")
    rendered = rendered_json if rendered_json is not None else (json.dumps(document, indent=2) + "\n")
    encoded = rendered.encode("utf-8")
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise FlexCiliumError("platform-document-exceeds-512KiB")
    if _json_depth(document) > MAX_JSON_DEPTH:
        raise FlexCiliumError("platform-document-exceeds-max-nesting-depth")
    token_count = _count_json_tokens(document)
    if token_count > MAX_JSON_TOKENS:
        raise FlexCiliumError("platform-document-exceeds-16k-json-tokens")

    expected_top = {"version", "registrations", "platforms", "pools", "runtimeClasses", "storageClasses"}
    if set(document) != expected_top:
        raise FlexCiliumError("platform-v2-requires-exact-top-level-keys")
    if document.get("version") != "v2":
        raise FlexCiliumError("platform-version-must-be-v2")

    registrations = document["registrations"]
    platforms = document["platforms"]
    pools = document["pools"]
    runtime_classes = document["runtimeClasses"]
    storage_classes = document["storageClasses"]
    if not all(isinstance(item, dict) for item in (registrations, platforms, pools, runtime_classes, storage_classes)):
        raise FlexCiliumError("platform-v2-maps-must-be-objects")

    for rc_name, pin in runtime_classes.items():
        if not valid_dns_subdomain(rc_name):
            raise FlexCiliumError("invalid-runtimeclass-name")
        if not isinstance(pin, dict) or set(pin) != {"UID", "Handler"}:
            raise FlexCiliumError("runtimeclass-pin-requires-UID-and-Handler")
        if not valid_uid(pin["UID"]) or not valid_dns_label(pin["Handler"]):
            raise FlexCiliumError("invalid-runtimeclass-pin-values")
        if reject_fabricated_pins and is_fabricated_pin(pin["UID"]):
            raise FlexCiliumError("fabricated-runtimeclass-uid-pin")

    for sc_name, pin in storage_classes.items():
        if not valid_dns_subdomain(sc_name):
            raise FlexCiliumError("invalid-storageclass-name")
        if not isinstance(pin, dict) or set(pin) != {"UID", "Provisioner"}:
            raise FlexCiliumError("storageclass-pin-requires-UID-and-Provisioner")
        if not valid_uid(pin["UID"]) or not trimmed_nonempty(pin["Provisioner"], 253):
            raise FlexCiliumError("invalid-storageclass-pin-values")
        if reject_fabricated_pins and is_fabricated_pin(pin["UID"]):
            raise FlexCiliumError("fabricated-storageclass-uid-pin")

    role_names = set()
    if set(registrations) != set(platforms):
        raise FlexCiliumError("registrations-and-platforms-keys-mismatch")
    for kind in sorted(registrations):
        _validate_registration_and_platform(
            kind,
            registrations[kind],
            platforms[kind],
            runtime_classes,
            role_names,
            allow_registration_storage_allowlist=True,
            storage_classes=storage_classes,
            require_unavailable=require_unavailable,
            reject_fabricated_pins=reject_fabricated_pins,
        )

    for pool_name, pool_cfg in sorted(pools.items()):
        if not valid_dns_label(pool_name):
            raise FlexCiliumError("pool-name-must-be-dns-label")
        if not isinstance(pool_cfg, dict) or not set(pool_cfg).issubset(ALLOWED_POOL_KEYS):
            raise FlexCiliumError("unknown-pool-configuration-field")
        for req_key in ("type", "registration", "platform", "allowedHomeStorageClasses"):
            if req_key not in pool_cfg:
                raise FlexCiliumError(f"pool-missing-{req_key}")
        _validate_registration_and_platform(
            pool_cfg["type"],
            pool_cfg["registration"],
            pool_cfg["platform"],
            runtime_classes,
            role_names,
            require_unavailable=require_unavailable,
            reject_fabricated_pins=reject_fabricated_pins,
        )
        allowed_scs = pool_cfg["allowedHomeStorageClasses"]
        if not isinstance(allowed_scs, list) or len(allowed_scs) == 0 or len(set(allowed_scs)) != len(allowed_scs):
            raise FlexCiliumError("pool-allowedHomeStorageClasses-must-be-unique-nonempty")
        for sc_name in allowed_scs:
            if not isinstance(sc_name, str) or sc_name not in storage_classes:
                raise FlexCiliumError("pool-storage-class-not-pinned")

    total_objects = 1 + len(runtime_classes) + len(storage_classes) + len(role_names)
    if total_objects > MAX_PLATFORM_OBJECTS:
        raise FlexCiliumError("platform-object-inventory-exceeds-128-objects")

    return {
        "valid": True,
        "objectCount": total_objects,
        "poolCount": len(pools),
        "byteSize": len(encoded),
        "tokenCount": token_count,
    }


def collect_pin_targets(topology_input):
    """Derive RuntimeClass and StorageClass names to pin from BOTH default registrations and named pools."""
    if not isinstance(topology_input, dict):
        raise FlexCiliumError("invalid-topology-input")
    rc_names = set()
    sc_names = set()
    raw_regs = topology_input.get("registrations", {})
    if isinstance(raw_regs, dict):
        for reg in raw_regs.values():
            if isinstance(reg, dict) and isinstance(reg.get("Capabilities"), dict):
                rc = reg["Capabilities"].get("runtimeClassName")
                if isinstance(rc, str) and rc:
                    rc_names.add(rc)
            if isinstance(reg, dict) and isinstance(reg.get("allowedHomeStorageClasses"), list):
                for sc in reg["allowedHomeStorageClasses"]:
                    if isinstance(sc, str) and sc:
                        sc_names.add(sc)
    raw_pools = topology_input.get("pools", {})
    if isinstance(raw_pools, dict):
        for spec in raw_pools.values():
            if not isinstance(spec, dict):
                continue
            rc = spec.get("runtimeClassName")
            if isinstance(rc, str) and rc:
                rc_names.add(rc)
            allowed_scs = spec.get("allowedHomeStorageClasses")
            if isinstance(allowed_scs, list):
                for sc in allowed_scs:
                    if isinstance(sc, str) and sc:
                        sc_names.add(sc)
    return sorted(rc_names), sorted(sc_names)


def _fetch_live_pins_with_aks(target, runtime_class_names, storage_class_names, runner):
    """Read live RuntimeClass/StorageClass pins and verified ARM AKS metadata (read-only)."""
    _, aks = _verify_live_cluster_identity(target, runner)

    runtime_pins = {}
    for name in sorted(set(runtime_class_names)):
        obj = runner.kubectl_json(target, ["get", "runtimeclass", name, "-o", "json"])
        if obj.get("metadata", {}).get("deletionTimestamp"):
            raise FlexCiliumError("terminating-runtimeclass")
        runtime_pins[name] = {
            "UID": obj.get("metadata", {}).get("uid", ""),
            "Handler": obj.get("handler", ""),
        }

    storage_pins = {}
    for name in sorted(set(storage_class_names)):
        obj = runner.kubectl_json(target, ["get", "storageclass", name, "-o", "json"])
        if obj.get("metadata", {}).get("deletionTimestamp"):
            raise FlexCiliumError("terminating-storageclass")
        storage_pins[name] = {
            "UID": obj.get("metadata", {}).get("uid", ""),
            "Provisioner": obj.get("provisioner", ""),
        }

    return {"runtimeClasses": runtime_pins, "storageClasses": storage_pins}, aks


def fetch_live_pins(target, runtime_class_names, storage_class_names, runner):
    """Read live RuntimeClass and StorageClass pins from Kubernetes (read-only)."""
    pins, _ = _fetch_live_pins_with_aks(target, runtime_class_names, storage_class_names, runner)
    return pins


def _identify_stale_kata_targets(validated_reports, raw_pools):
    """Return sorted pool names (or runtimeClass/storageClass fallback) for reports that omitted Kata comparison."""
    stale_targets = set()
    for item in validated_reports:
        if item["kataPoolPresent"] is not False:
            continue
        t = item["testedTarget"]
        matched_pool_names = []
        for pool_name, pool_spec in sorted(raw_pools.items()):
            if not isinstance(pool_spec, dict):
                continue
            if pool_spec.get("runtimeClassName") != t["runtimeClassName"]:
                continue
            allowed_scs = pool_spec.get("allowedHomeStorageClasses")
            if not isinstance(allowed_scs, list) or len(allowed_scs) == 0 or t["storageClassName"] in allowed_scs:
                matched_pool_names.append(pool_name)
        if matched_pool_names:
            stale_targets.update(matched_pool_names)
        else:
            stale_targets.add(f"{t['runtimeClassName']}/{t['storageClassName']}")
    return sorted(stale_targets)


def _validate_single_governance_report(report):
    if not isinstance(report, dict) or report.get("command") != "verify-governance":
        raise FlexCiliumError("valid-verify-governance-report-required")
    if report.get("qualifiesExecution") is not False:
        raise FlexCiliumError("report-qualifiesExecution-must-be-false")
    if report.get("status") != "passed":
        raise FlexCiliumError("mandatory-baseline-not-passed")
    cleanup = report.get("cleanup")
    if (
        not isinstance(cleanup, dict)
        or cleanup.get("complete") is not True
        or cleanup.get("verified") is not True
        or not isinstance(cleanup.get("remainingResources"), list)
        or len(cleanup["remainingResources"]) != 0
    ):
        raise FlexCiliumError("governance-cleanup-not-verified")

    cluster_uid = report.get("clusterUID")
    if not valid_uid(cluster_uid):
        raise FlexCiliumError("report-cluster-uid-missing")
    tested = report.get("testedTarget")
    if not isinstance(tested, dict):
        raise FlexCiliumError("report-tested-target-missing")
    for req_field in ("clusterUID", "runtimeClassName", "runtimeClassUID", "runtimeHandler", "storageClassName", "storageClassUID", "storageProvisioner"):
        if not isinstance(tested.get(req_field), str) or not tested[req_field]:
            raise FlexCiliumError(f"report-tested-target-missing:{req_field}")
    if tested["clusterUID"] != cluster_uid:
        raise FlexCiliumError("report-tested-target-cluster-uid-mismatch")
    if tested["storageProvisioner"] != "nfs.csi.k8s.io":
        raise FlexCiliumError(f"report-storage-provisioner-must-be-nfs-csi:{tested['storageProvisioner']}")

    kata_present = report.get("kataPoolPresent", True)
    if type(kata_present) is not bool:
        raise FlexCiliumError("invalid-report-kataPoolPresent")
    if kata_present:
        if not valid_dns_subdomain(tested.get("kataRuntimeClassName")):
            raise FlexCiliumError("report-tested-target-missing:kataRuntimeClassName")
        if not valid_uid(tested.get("kataRuntimeClassUID")):
            raise FlexCiliumError("report-tested-target-missing:kataRuntimeClassUID")
        if not _is_kata_runtime_handler(tested.get("kataRuntimeHandler")):
            raise FlexCiliumError("report-tested-target-invalid:kataRuntimeHandler")
    elif any(k in tested for k in ("kataRuntimeClassName", "kataRuntimeClassUID", "kataRuntimeHandler")):
        raise FlexCiliumError("report-unexpected-kata-runtimeclass")
    report_site_type = report.get("siteType") or tested.get("siteType")
    if report_site_type is not None:
        if report_site_type not in ("azure", "non-azure"):
            raise FlexCiliumError("invalid-report-site-type")
        if tested.get("siteType") and tested["siteType"] != report_site_type:
            raise FlexCiliumError("report-site-type-mismatch")
    if report.get("delegatedReceiptFailures"):
        raise FlexCiliumError("report-has-delegated-receipt-failures")
    raw_report_receipts = report.get("delegatedReceipts")
    if isinstance(raw_report_receipts, dict):
        for purpose, proto in (("network-smoke-tcp", "TCP"), ("network-smoke-udp", "UDP")):
            if purpose in raw_report_receipts:
                rec = raw_report_receipts[purpose]
                if not _smoke_network_checks_passed(
                    rec,
                    expected_protocol=proto,
                    expected_runtime_class=tested["runtimeClassName"],
                    expected_cluster_uid=cluster_uid,
                    expected_runtime_class_uid=tested["runtimeClassUID"],
                ):
                    raise FlexCiliumError(f"report-smoke-receipt-invalid:{purpose}")
        tcp_r = raw_report_receipts.get("network-smoke-tcp")
        udp_r = raw_report_receipts.get("network-smoke-udp")
        if (
            isinstance(tcp_r, dict)
            and isinstance(udp_r, dict)
            and tcp_r.get("testNamespace") == udp_r.get("testNamespace")
        ):
            raise FlexCiliumError("report-smoke-receipt-duplicate-namespace")
    mandatory = report.get("mandatoryBaseline")
    if not isinstance(mandatory, dict):
        raise FlexCiliumError("missing-mandatory-baseline-results")
    if not kata_present and "kata-pod-connectivity" in mandatory:
        raise FlexCiliumError("report-unexpected-kata-baseline-case")
    for case_id in mandatory_cases_for_cluster(kata_present):
        case = mandatory.get(case_id)
        if (
            not isinstance(case, dict)
            or case.get("status") != "passed"
            or type(case.get("witnessReachable")) is not bool
            or case["witnessReachable"] is not True
        ):
            raise FlexCiliumError(f"mandatory-baseline-case-not-passed:{case_id}")
        inconsistency = _check_mandatory_case_consistency(
            case_id,
            case,
            expected_runtime_class=tested["runtimeClassName"],
            expected_storage_provisioner=tested["storageProvisioner"],
            expected_site_type=report_site_type,
            expected_kata_runtime_class=tested.get("kataRuntimeClassName", "") if kata_present else "",
            expected_kata_runtime_class_uid=tested.get("kataRuntimeClassUID", "") if kata_present else "",
            expected_kata_runtime_handler=tested.get("kataRuntimeHandler", "") if kata_present else "",
        )
        if inconsistency is not None:
            raise FlexCiliumError(f"mandatory-baseline-case-contradicts-results:{case_id}:{inconsistency[1]}")

    optional_caps = report.get("optionalCapabilities", {})
    if not isinstance(optional_caps, dict):
        raise FlexCiliumError("invalid-optional-capabilities-report")
    validated_opt = {
        cap_id: _validate_typed_optional_capability(cap_id, optional_caps.get(cap_id))
        for cap_id in OPTIONAL_CAPABILITY_PROBES
    }
    return {
        "clusterUID": cluster_uid,
        "testedTarget": tested,
        "kataPoolPresent": kata_present,
        "dnsPeer": copy.deepcopy(mandatory["coredns-only-dns-convergence"]["dnsPeer"]),
        "optional": validated_opt,
    }


def generate_registration_draft(
    report,
    topology_input,
    pins,
    *,
    expected_cluster_uid="",
    comparison_rc_pins=None,
    live_kata_inventory=None,
    live_dns_check=None,
):
    """Build a fail-closed platform.json v2 draft binding each pool to tested cluster/RC/SC identities."""
    reports_list = report if isinstance(report, list) else [report]
    if len(reports_list) == 0:
        raise FlexCiliumError("valid-verify-governance-report-required")

    validated_reports = [_validate_single_governance_report(item) for item in reports_list]
    report_cluster_uids = {item["clusterUID"] for item in validated_reports}
    if len(report_cluster_uids) != 1:
        raise FlexCiliumError("governance-reports-cluster-uid-mismatch")
    cluster_uid = next(iter(report_cluster_uids))
    if expected_cluster_uid and cluster_uid != expected_cluster_uid:
        raise FlexCiliumError("governance-report-cluster-uid-mismatch")

    if not isinstance(topology_input, dict):
        raise FlexCiliumError("invalid-topology-input")
    topo_cluster_uid = topology_input.get("clusterUID")
    if topo_cluster_uid is not None and topo_cluster_uid != cluster_uid:
        raise FlexCiliumError("topology-cluster-uid-mismatch")

    raw_pools = topology_input.get("pools")
    if not isinstance(raw_pools, dict) or len(raw_pools) == 0:
        raise FlexCiliumError("topology-input-requires-explicit-pools")

    if not isinstance(pins, dict):
        raise FlexCiliumError("explicit-object-pins-required")
    raw_rc_pins = pins.get("runtimeClasses")
    raw_sc_pins = pins.get("storageClasses")
    if not isinstance(raw_rc_pins, dict) or not isinstance(raw_sc_pins, dict):
        raise FlexCiliumError("pins-require-runtimeClasses-and-storageClasses")

    # Reject conflicting kataPoolPresent values across reports for one draft (e.g. pool A verified
    # before a Kata pool was added and pool B verified afterward on the same cluster) and identify
    # the pool(s) that require fresh governance evidence.
    report_kata_flags = {item["kataPoolPresent"] for item in validated_reports}
    stale_kata_targets = _identify_stale_kata_targets(validated_reports, raw_pools)
    if len(report_kata_flags) > 1:
        raise FlexCiliumError(
            "governance-reports-kata-pool-conflict:fresh-evidence-required:"
            + ",".join(stale_kata_targets)
        )

    # Before accepting omitted Kata comparisons, check current Kata applicability from live cluster
    # inventory (or pins metadata when provided offline) and name the affected pools needing fresh evidence.
    if False in report_kata_flags:
        if live_kata_inventory is not None:
            if not isinstance(live_kata_inventory, dict):
                raise FlexCiliumError(
                    "live-cluster-kata-pool-inventory-unavailable:invalid:fresh-evidence-required:"
                    + ",".join(stale_kata_targets)
                )
            if live_kata_inventory.get("kataPoolDetected") is True:
                raise FlexCiliumError(
                    "live-cluster-kata-pool-present:fresh-evidence-required:"
                    + ",".join(stale_kata_targets)
                )
            if live_kata_inventory.get("inventoryAvailable") is not True:
                inv_reason = str(live_kata_inventory.get("reason") or "inventory-unavailable")
                raise FlexCiliumError(
                    f"live-cluster-kata-pool-inventory-unavailable:{inv_reason}:fresh-evidence-required:"
                    + ",".join(stale_kata_targets)
                )
        if "kataPoolPresent" in pins:
            pins_kata = pins.get("kataPoolPresent")
            if type(pins_kata) is not bool:
                raise FlexCiliumError("invalid-pins-kataPoolPresent")
            if pins_kata is True:
                raise FlexCiliumError(
                    "pins-indicate-kata-pool-present:fresh-evidence-required:"
                    + ",".join(stale_kata_targets)
                )

    # Reject conflicting comparison Kata RuntimeClass UID/handler for the same class name across reports.
    seen_kata_rc_identities = {}
    for item in validated_reports:
        if not item["kataPoolPresent"]:
            continue
        t = item["testedTarget"]
        k_name = t["kataRuntimeClassName"]
        k_id = (t["kataRuntimeClassUID"], t["kataRuntimeHandler"])
        prev = seen_kata_rc_identities.get(k_name)
        if prev is not None and prev != k_id:
            raise FlexCiliumError(f"governance-reports-kata-runtimeclass-conflict:{k_name}")
        seen_kata_rc_identities[k_name] = k_id

    # Bind the draft topology to the exact verified DNS peer(s) tested in verify-governance,
    # rejecting conflicting reports, drifted live kube-dns, or additional/mismatched resolvers.
    verified_dns_peers = {_canonical_dns_peer(item["dnsPeer"]) for item in validated_reports}
    if len(verified_dns_peers) != 1:
        raise FlexCiliumError("governance-reports-dns-peer-conflict")
    verified_dns_canonical = next(iter(verified_dns_peers))
    verified_dns_ips = set(verified_dns_canonical[3])
    if live_dns_check is not None:
        live_peer = live_dns_check.get("peer") if isinstance(live_dns_check, dict) else None
        if live_peer is None:
            dns_reason = (
                str(live_dns_check.get("reason") or "unavailable")
                if isinstance(live_dns_check, dict)
                else "unavailable"
            )
            raise FlexCiliumError(f"live-cluster-dns-peer-unavailable:{dns_reason}")
        if _canonical_dns_peer(live_peer) != verified_dns_canonical:
            raise FlexCiliumError("live-cluster-dns-peer-mismatch:fresh-evidence-required")
        live_ports = live_dns_check.get("backendPorts") if isinstance(live_dns_check, dict) else None
        live_udp = live_ports.get("udp") if isinstance(live_ports, dict) else None
        live_tcp = live_ports.get("tcp") if isinstance(live_ports, dict) else None
        if type(live_udp) is not int or type(live_tcp) is not int:
            port_reason = (
                str(live_dns_check.get("backendPortReason") or "unresolved")
                if isinstance(live_dns_check, dict)
                else "unresolved"
            )
            raise FlexCiliumError(f"live-cluster-dns-backend-ports-unresolved:{port_reason}")
        if live_udp != 53 or live_tcp != 53:
            raise FlexCiliumError(
                f"live-cluster-dns-backend-ports-non-53:udp={live_udp},tcp={live_tcp}:fresh-evidence-required"
            )

    def _verify_topology_dns_coverage(scope_label, topology_obj, *, require_selector=True):
        if not isinstance(topology_obj, dict):
            return
        dns_peers = topology_obj.get("dns")
        if not isinstance(dns_peers, list) or len(dns_peers) == 0:
            raise FlexCiliumError("topology-dns-peers-required")
        for peer in dns_peers:
            if not isinstance(peer, dict):
                raise FlexCiliumError("invalid-topology-peer")
            cand = _canonical_dns_peer(peer)
            matched_peer = (
                cand == verified_dns_canonical
                if require_selector
                else (cand[:4] == verified_dns_canonical[:4] and cand[4] == ())
            )
            if not matched_peer:
                peer_name = str(peer.get("name") or "<unnamed>")
                raise FlexCiliumError(f"unverified-topology-dns-peer:{scope_label}:{peer_name}")
        if len(dns_peers) != 1:
            raise FlexCiliumError(f"unverified-topology-dns-peer:{scope_label}:duplicate-dns-peers")
        resolvers = topology_obj.get("dnsResolverIPs")
        if not isinstance(resolvers, list) or len(resolvers) == 0:
            raise FlexCiliumError("topology-dns-resolver-ips-must-be-1-to-3")
        for raw_ip in resolvers:
            if parse_ipv4_address(raw_ip) is None or str(ipaddress.ip_address(raw_ip)) not in verified_dns_ips:
                raise FlexCiliumError(f"unverified-topology-dns-resolver-ips:{scope_label}")

    # Index validated reports by exact (runtimeClassName, runtimeClassUID, runtimeHandler,
    # storageClassName, storageClassUID, storageProvisioner) tuple.
    reports_by_identity = {}
    for item in validated_reports:
        t = item["testedTarget"]
        key = (
            t["runtimeClassName"],
            t["runtimeClassUID"],
            t["runtimeHandler"],
            t["storageClassName"],
            t["storageClassUID"],
            t["storageProvisioner"],
        )
        reports_by_identity[key] = item

    base_registrations = copy.deepcopy(topology_input.get("registrations", {}))
    base_platforms = copy.deepcopy(topology_input.get("platforms", {}))
    if not isinstance(base_registrations, dict) or not isinstance(base_platforms, dict):
        raise FlexCiliumError("invalid-base-registrations-or-platforms")
    for plat_kind, plat_obj in sorted(base_platforms.items()):
        if isinstance(plat_obj, dict) and isinstance(plat_obj.get("topology"), dict):
            reg_obj = base_registrations.get(plat_kind)
            reg_caps = reg_obj.get("Capabilities") if isinstance(reg_obj, dict) and isinstance(reg_obj.get("Capabilities"), dict) else {}
            _verify_topology_dns_coverage(
                f"platform:{plat_kind}",
                plat_obj.get("topology"),
                require_selector=(reg_caps.get("profile", "") == "native-single-start"),
            )

    referenced_rcs = set()
    referenced_scs = set()
    base_kata_rc = ""
    for reg_kind, reg in base_registrations.items():
        if isinstance(reg, dict) and isinstance(reg.get("Capabilities"), dict):
            rc = reg["Capabilities"].get("runtimeClassName")
            if isinstance(rc, str):
                referenced_rcs.add(rc)
                if reg_kind == "kata":
                    base_kata_rc = rc
        if isinstance(reg, dict) and isinstance(reg.get("allowedHomeStorageClasses"), list):
            for sc_name in reg["allowedHomeStorageClasses"]:
                if isinstance(sc_name, str) and sc_name:
                    referenced_scs.add(sc_name)

    if (
        False in report_kata_flags
        and not base_kata_rc
        and any(isinstance(p, dict) and _is_kata_runtime_handler(p.get("Handler")) for p in raw_rc_pins.values())
    ):
        raise FlexCiliumError(
            "pins-indicate-kata-runtimeclass:fresh-evidence-required:"
            + ",".join(stale_kata_targets)
        )

    extra_comp_rc_pins = comparison_rc_pins if isinstance(comparison_rc_pins, dict) else {}

    def _verify_kata_comparison_pin(matched_report):
        t = matched_report["testedTarget"]
        if base_kata_rc:
            if not matched_report["kataPoolPresent"]:
                raise FlexCiliumError(f"kata-registration-requires-kata-governance-verification:{base_kata_rc}")
            if t.get("kataRuntimeClassName") != base_kata_rc:
                raise FlexCiliumError(f"untested-kata-runtimeclass-identity:{base_kata_rc}")
            base_kata_pin = raw_rc_pins.get(base_kata_rc)
            if not isinstance(base_kata_pin, dict):
                raise FlexCiliumError(f"missing-runtimeclass-pin:{base_kata_rc}")
            if not _is_kata_runtime_handler(base_kata_pin.get("Handler")):
                raise FlexCiliumError(f"non-kata-runtimeclass-pin-handler:{base_kata_rc}")
            if (
                base_kata_pin.get("UID") != t.get("kataRuntimeClassUID")
                or base_kata_pin.get("Handler") != t.get("kataRuntimeHandler")
            ):
                raise FlexCiliumError(f"untested-kata-runtimeclass-identity:{base_kata_rc}")
        if matched_report["kataPoolPresent"]:
            tested_kata_rc = t.get("kataRuntimeClassName", "")
            for pin_source in (raw_rc_pins, extra_comp_rc_pins):
                if tested_kata_rc in pin_source:
                    kata_pin = pin_source[tested_kata_rc]
                    if not isinstance(kata_pin, dict) or not _is_kata_runtime_handler(kata_pin.get("Handler")):
                        raise FlexCiliumError(f"non-kata-runtimeclass-pin-handler:{tested_kata_rc}")
                    if (
                        kata_pin.get("UID") != t.get("kataRuntimeClassUID")
                        or kata_pin.get("Handler") != t.get("kataRuntimeHandler")
                    ):
                        raise FlexCiliumError(f"untested-kata-runtimeclass-identity:{tested_kata_rc}")

    pools_out = {}
    for pool_name in sorted(raw_pools):
        if not valid_dns_label(pool_name):
            raise FlexCiliumError("pool-name-must-be-dns-label")
        pool_spec = raw_pools[pool_name]
        if not isinstance(pool_spec, dict):
            raise FlexCiliumError("invalid-pool-spec")
        pool_type = pool_spec.get("type", "container")
        if pool_type != "container":
            raise FlexCiliumError("aks-flex-v1-pools-require-type-container")

        rc_name = pool_spec.get("runtimeClassName")
        if not valid_dns_subdomain(rc_name):
            raise FlexCiliumError("pool-runtimeClassName-required")
        referenced_rcs.add(rc_name)
        rc_pin = raw_rc_pins.get(rc_name)
        if not isinstance(rc_pin, dict):
            raise FlexCiliumError(f"missing-runtimeclass-pin:{rc_name}")

        allowed_scs = pool_spec.get("allowedHomeStorageClasses")
        if not isinstance(allowed_scs, list) or len(allowed_scs) == 0 or len(set(allowed_scs)) != len(allowed_scs):
            raise FlexCiliumError("pool-allowedHomeStorageClasses-required")
        pool_reports = []
        for sc_name in allowed_scs:
            if not valid_dns_subdomain(sc_name):
                raise FlexCiliumError("invalid-pool-storage-class-name")
            referenced_scs.add(sc_name)
            sc_pin = raw_sc_pins.get(sc_name)
            if not isinstance(sc_pin, dict):
                raise FlexCiliumError(f"missing-storageclass-pin:{sc_name}")
            if sc_pin.get("Provisioner") != "nfs.csi.k8s.io":
                raise FlexCiliumError(f"pool-storage-provisioner-must-be-nfs-csi:{pool_name}:{sc_name}")
            identity_key = (
                rc_name,
                rc_pin.get("UID"),
                rc_pin.get("Handler"),
                sc_name,
                sc_pin.get("UID"),
                sc_pin.get("Provisioner"),
            )
            matched = reports_by_identity.get(identity_key)
            if matched is None:
                raise FlexCiliumError(f"untested-pool-or-storage-identity:{pool_name}:{rc_name}:{sc_name}")
            _verify_kata_comparison_pin(matched)
            pool_reports.append(matched)

        revision = pool_spec.get("revision")
        adapter_revision = pool_spec.get("adapterRevision", revision)
        if not trimmed_nonempty(revision, 128) or not trimmed_nonempty(adapter_revision, 128):
            raise FlexCiliumError("pool-revision-and-adapterRevision-required")

        # Intersect verified optional capabilities across every tested StorageClass for this pool.
        fqdn_passed = all(r["optional"]["blockedFQDNs"]["status"] == "passed" for r in pool_reports)
        mtls_passed = all(r["optional"]["mutualTLS"]["status"] == "passed" for r in pool_reports)
        rwop_passed = all(
            r["optional"]["homeAccessModes"]["status"] == "passed"
            and "ReadWriteOncePod" in r["optional"]["homeAccessModes"].get("testedAccessModes", [])
            for r in pool_reports
        )

        if rwop_passed:
            requested_modes = pool_spec.get("preferredHomeAccessModes")
            if requested_modes is not None:
                if (
                    not isinstance(requested_modes, list)
                    or len(requested_modes) == 0
                    or not set(requested_modes).issubset({"ReadWriteOncePod", "ReadWriteOnce"})
                    or len(set(requested_modes)) != len(requested_modes)
                ):
                    raise FlexCiliumError("invalid-preferredHomeAccessModes")
                home_modes = list(requested_modes)
            else:
                home_modes = ["ReadWriteOncePod", "ReadWriteOnce"]
        else:
            home_modes = ["ReadWriteOnce"]

        egress_sni = pool_spec.get("egressSNI")
        enable_fqdns = fqdn_passed and egress_sni is not None
        if enable_fqdns:
            _validate_egress_sni(egress_sni)

        ingress_mtls = pool_spec.get("ingressMTLS")
        enable_mtls = mtls_passed and ingress_mtls is not None
        if enable_mtls:
            _validate_ingress_mtls(ingress_mtls)

        if enable_fqdns and enable_mtls and egress_sni["envoyImage"] != ingress_mtls["image"]:
            raise FlexCiliumError("egressSNI-and-ingressMTLS-must-share-envoy-image")

        topology_obj = pool_spec.get("topology")
        _verify_topology_dns_coverage(pool_name, topology_obj)
        ingress_list = topology_obj.get("ingress") if isinstance(topology_obj, dict) else None
        has_usable_ingress = (
            isinstance(ingress_list, list)
            and len(ingress_list) > 0
            and all(
                isinstance(dest, dict)
                and isinstance(dest.get("peer"), dict)
                and bool(dest["peer"].get("namespace"))
                for dest in ingress_list
            )
        )

        capabilities = {
            "profile": "native-single-start",
            "runtimeClassName": rc_name,
            "revision": revision,
            "hostResourceLimits": True,
            "perContainerResourceLimits": True,
            "requirePerContainerResourceLimits": True,
            "readOnlyRootFilesystem": True,
            "homeAccessModes": home_modes,
            "ipFamilies": ["IPv4"],
            "protocols": ["TCP", "UDP"],
            "guestExternalNetwork": True,
            "denyPrecedence": True,
            "nodeTraffic": True,
            "dnsIPRestrictions": True,
            "blockedPorts": True,
            "blockedFQDNs": enable_fqdns,
            "authenticatedIngress": has_usable_ingress,
            "disabledIngress": True,
            "mutualTLS": enable_mtls,
            "kubernetesAccess": False,
            "entraID": False,
            "skillsStorage": False,
            "enforcementObservation": False,
            "restrictiveFailure": False,
        }

        platform_obj = {
            "adapter": {
                "name": "cilium",
                "revision": adapter_revision,
                "qualified": False,
                "available": True,
            },
            "topology": copy.deepcopy(pool_spec.get("topology")),
        }
        if enable_fqdns:
            platform_obj["egressSNI"] = copy.deepcopy(egress_sni)
        if enable_mtls:
            platform_obj["ingressMTLS"] = copy.deepcopy(ingress_mtls)

        if "allowedTeams" in pool_spec:
            raise FlexCiliumError("pool-allowedTeams-unsupported")
        pool_entry = {
            "type": "container",
            "registration": {
                "Capabilities": capabilities,
                "Available": False,
            },
            "platform": platform_obj,
            "allowedHomeStorageClasses": list(allowed_scs),
        }
        pools_out[pool_name] = pool_entry

    # Include all pinned RuntimeClasses/StorageClasses referenced (plus any additional pins passed explicitly)
    runtime_classes_out = {}
    for rc_name in sorted(set(raw_rc_pins) | referenced_rcs):
        if rc_name not in raw_rc_pins:
            raise FlexCiliumError(f"missing-runtimeclass-pin:{rc_name}")
        runtime_classes_out[rc_name] = copy.deepcopy(raw_rc_pins[rc_name])

    storage_classes_out = {}
    for sc_name in sorted(set(raw_sc_pins) | referenced_scs):
        if sc_name not in raw_sc_pins:
            raise FlexCiliumError(f"missing-storageclass-pin:{sc_name}")
        storage_classes_out[sc_name] = copy.deepcopy(raw_sc_pins[sc_name])

    draft = {
        "version": "v2",
        "registrations": base_registrations,
        "platforms": base_platforms,
        "pools": pools_out,
        "runtimeClasses": runtime_classes_out,
        "storageClasses": storage_classes_out,
    }
    rendered = json.dumps(draft, indent=2) + "\n"
    validate_platform_v2_document(
        draft,
        reject_fabricated_pins=True,
        require_unavailable=True,
        rendered_json=rendered,
    )
    return draft


def _validate_running_pod_map(pod_map):
    """Return True only when pod_map is a dict of well-typed running Pod readiness/version records."""
    if not isinstance(pod_map, dict):
        return False
    for pod_name, info in pod_map.items():
        if not isinstance(pod_name, str) or not pod_name or not isinstance(info, dict):
            return False
        if not isinstance(info.get("node"), str) or not info["node"]:
            return False
        if type(info.get("ready")) is not bool:
            return False
        if not isinstance(info.get("version"), str):
            return False
    return True


def evaluate_status(target, snapshot, *, flex_label_key=DEFAULT_FLEX_ELIGIBILITY_LABEL):
    """Report read-only version drift, WireGuard/MTU health, node membership, CIDR drift, and ownership."""
    flex_label_key = _validate_flex_label_key(flex_label_key)
    if not isinstance(snapshot, dict):
        raise FlexCiliumError("invalid-snapshot")

    snap_target = snapshot.get("target", {})
    if not isinstance(snap_target, dict) or snap_target.get("clusterUID") != target["clusterUID"]:
        raise FlexCiliumError("cluster-uid-mismatch")
    observed_id = snap_target.get("clusterId")
    if observed_id is not None and str(observed_id).lower() != target["clusterId"].lower():
        raise FlexCiliumError("cluster-resource-id-mismatch")

    findings = []

    def add_finding(area, severity, reason, details=None):
        item = {"area": area, "severity": severity, "reason": reason}
        if details:
            item["details"] = details
        findings.append(item)

    aks = snapshot.get("aks", {}) if isinstance(snapshot.get("aks"), dict) else {}
    cilium = snapshot.get("cilium", {}) if isinstance(snapshot.get("cilium"), dict) else {}
    versions = snapshot.get("versions", {}) if isinstance(snapshot.get("versions"), dict) else {}

    # 1. Version drift against pinned v1 matrix
    k8s_raw = snapshot.get("kubernetesVersion", "")
    k8s_ver = parse_semver(k8s_raw)
    pinned_minor = tuple(PINNED_VERSION_MATRIX["aksMinMinor"])
    k8s_drift = k8s_ver is None or (k8s_ver[0], k8s_ver[1]) != pinned_minor
    if k8s_ver is None:
        add_finding("versionDrift", "error", "unparseable-kubernetes-version", {"observed": k8s_raw})
    elif (k8s_ver[0], k8s_ver[1]) != pinned_minor:
        add_finding("versionDrift", "drift", "aks-minor-drifted-from-pinned-1.37", {
            "observed": k8s_raw, "pinnedMinor": PINNED_VERSION_MATRIX["aksMinor"],
        })

    upgrade_channel = aks.get("autoUpgradeChannel", "")
    upgrade_risk = str(upgrade_channel).lower() not in PINNED_VERSION_MATRIX["aksAutoUpgradeChannels"]
    if upgrade_risk:
        add_finding("versionDrift", "drift", "aks-auto-upgrade-channel-risk", {
            "observed": upgrade_channel or "missing",
            "allowed": PINNED_VERSION_MATRIX["aksAutoUpgradeChannels"],
        })

    nodes = snapshot.get("nodes", {}) if isinstance(snapshot.get("nodes"), dict) else {}
    aks_nodes = nodes.get("aks", []) if isinstance(nodes.get("aks"), list) else []
    flex_nodes = nodes.get("flex", []) if isinstance(nodes.get("flex"), list) else []
    flex_gw_nodes = nodes.get("flexGateways", []) if isinstance(nodes.get("flexGateways"), list) else []
    live_flex_names = sorted({
        node.get("name", "")
        for node in flex_nodes
        if isinstance(node, dict) and node.get("name")
    })
    flex_gw_names = sorted({
        node.get("name", "")
        for node in flex_gw_nodes
        if isinstance(node, dict) and node.get("name")
    })
    all_flex_host_names = sorted(set(live_flex_names) | set(flex_gw_names))

    flex_node_ver = versions.get("aksFlexNode", "")
    flex_by_node = versions.get("aksFlexNodeByNode")
    pinned_flex_sem = parse_exact_semver(PINNED_VERSION_MATRIX["aksFlexNode"])
    flex_version_drifted_nodes = []
    if isinstance(flex_by_node, dict) and all_flex_host_names:
        for node_name in all_flex_host_names:
            observed = flex_by_node.get(node_name, "")
            if parse_exact_semver(observed) != pinned_flex_sem:
                flex_version_drifted_nodes.append({"node": node_name, "observed": observed or "missing"})
        if not flex_node_ver and len(flex_version_drifted_nodes) == 0:
            flex_node_ver = PINNED_VERSION_MATRIX["aksFlexNode"]
    flex_drift = (
        (bool(flex_node_ver or not (isinstance(flex_by_node, dict) and all_flex_host_names)) and parse_exact_semver(flex_node_ver) != pinned_flex_sem)
        or len(flex_version_drifted_nodes) > 0
    )
    if flex_drift:
        add_finding("versionDrift", "drift", "aks-flex-node-version-drift", {
            "observed": flex_node_ver or "missing",
            "pinned": PINNED_VERSION_MATRIX["aksFlexNode"],
            **({"nodes": flex_version_drifted_nodes} if flex_version_drifted_nodes else {}),
        })

    unbounded = snapshot.get("unbounded") if isinstance(snapshot.get("unbounded"), dict) else {}
    unbounded_ver = versions.get("unbounded", unbounded.get("version", ""))
    pinned_unbounded_exact = {parse_exact_semver(v): v for v in PINNED_VERSION_MATRIX["unbounded"]}
    unbounded_running_pods = versions.get("unboundedRunningPods")
    unbounded_drifted_pods = []
    running_unb_ceilings = []
    running_unb_exact_set = set()
    if isinstance(unbounded_running_pods, dict):
        for pod_name, info in sorted(unbounded_running_pods.items()):
            obs_ver = info.get("version", "") if isinstance(info, dict) else ""
            pod_exact = parse_exact_semver(obs_ver)
            if pod_exact not in pinned_unbounded_exact:
                unbounded_drifted_pods.append({
                    "pod": pod_name,
                    "node": info.get("node", "") if isinstance(info, dict) else "",
                    "observed": obs_ver or "missing",
                })
            elif info.get("ready") is True:
                running_unb_exact_set.add(pod_exact)
                canon_v = pinned_unbounded_exact[pod_exact]
                if canon_v in UNBOUNDED_BOOTSTRAP_MAX_K8S_PATCH:
                    running_unb_ceilings.append(UNBOUNDED_BOOTSTRAP_MAX_K8S_PATCH[canon_v])
    unbounded_ver_exact = parse_exact_semver(unbounded_ver)
    ctrl_tmpl_ver = versions.get("unboundedController", "")
    node_tmpl_ver = versions.get("unboundedNode", "")
    tmpl_skew = bool(
        ctrl_tmpl_ver and node_tmpl_ver and parse_exact_semver(ctrl_tmpl_ver) != parse_exact_semver(node_tmpl_ver)
    )
    rollout_skew = bool(unbounded_ver_exact is not None and running_unb_exact_set and running_unb_exact_set != {unbounded_ver_exact})
    unbounded_drift = (
        (unbounded_ver_exact not in pinned_unbounded_exact)
        or len(unbounded_drifted_pods) > 0
        or tmpl_skew
        or rollout_skew
    )
    if unbounded_drift:
        add_finding("versionDrift", "drift", "unbounded-version-drift", {
            "observed": unbounded_ver or "missing",
            "pinned": PINNED_VERSION_MATRIX["unbounded"],
            **({"driftedPods": unbounded_drifted_pods} if unbounded_drifted_pods else {}),
            **({"rolloutVersionSkew": True} if (tmpl_skew or rollout_skew) else {}),
        })
    effective_unb_ceiling = None
    if running_unb_ceilings:
        effective_unb_ceiling = min(running_unb_ceilings)
    elif unbounded_ver_exact in pinned_unbounded_exact:
        effective_unb_ceiling = UNBOUNDED_BOOTSTRAP_MAX_K8S_PATCH.get(pinned_unbounded_exact[unbounded_ver_exact])
    if effective_unb_ceiling is not None and k8s_ver is not None and k8s_ver > effective_unb_ceiling:
        add_finding("versionDrift", "error", "aks-patch-exceeds-unbounded-bootstrap-artifacts", {
            "kubernetesVersion": k8s_raw,
            "unboundedVersion": unbounded_ver,
            "maxSupportedKubernetesPatch": ".".join(str(x) for x in effective_unb_ceiling),
        })

    cilium_ver = versions.get("cilium", cilium.get("version", ""))
    pinned_cilium_sem = parse_exact_semver(PINNED_VERSION_MATRIX["cilium"])
    cilium_running_pods = versions.get("ciliumRunningPods")
    cilium_drifted_pods = []
    if isinstance(cilium_running_pods, dict):
        for pod_name, info in sorted(cilium_running_pods.items()):
            obs_ver = info.get("version", "") if isinstance(info, dict) else ""
            if parse_exact_semver(obs_ver) != pinned_cilium_sem:
                cilium_drifted_pods.append({
                    "pod": pod_name,
                    "node": info.get("node", "") if isinstance(info, dict) else "",
                    "observed": obs_ver or "missing",
                })
    cilium_drift = (parse_exact_semver(cilium_ver) != pinned_cilium_sem) or len(cilium_drifted_pods) > 0
    if cilium_drift:
        add_finding("versionDrift", "drift", "cilium-version-drift", {
            "observed": cilium_ver or "missing",
            "pinned": PINNED_VERSION_MATRIX["cilium"],
            **({"driftedPods": cilium_drifted_pods} if cilium_drifted_pods else {}),
        })

    istio = aks.get("istio", {}) if isinstance(aks.get("istio"), dict) else {}
    istio_revs = istio.get("revisions", []) if isinstance(istio.get("revisions"), list) else []
    istio_redirection = istio.get("proxyRedirectionMechanism", "")
    istio_drift = (
        PINNED_VERSION_MATRIX["managedIstioRevision"] not in istio_revs
        or istio_redirection != PINNED_VERSION_MATRIX["managedIstioRedirection"]
    )
    if istio_drift:
        add_finding("versionDrift", "drift", "managed-istio-revision-or-redirection-drift", {
            "observedRevisions": istio_revs,
            "observedRedirection": istio_redirection or "missing",
            "pinnedRevision": PINNED_VERSION_MATRIX["managedIstioRevision"],
            "requiredRedirection": PINNED_VERSION_MATRIX["managedIstioRedirection"],
        })

    pinned_csi_sem = parse_exact_semver(PINNED_VERSION_MATRIX["csiDriverNfs"])
    csi_nfs_ver = versions.get("csiDriverNfs", "")
    csi_ctrl_ver = versions.get("csiDriverNfsController")
    csi_node_ver = versions.get("csiDriverNfsNode")
    csi_ctrl_pods = versions.get("csiDriverNfsControllerRunningPods")
    csi_node_pods = versions.get("csiDriverNfsNodeRunningPods")
    csi_drifted_components = {}
    if isinstance(csi_ctrl_ver, str) and parse_exact_semver(csi_ctrl_ver) != pinned_csi_sem:
        csi_drifted_components["controllerTemplate"] = csi_ctrl_ver or "missing"
    if isinstance(csi_node_ver, str) and parse_exact_semver(csi_node_ver) != pinned_csi_sem:
        csi_drifted_components["nodeTemplate"] = csi_node_ver or "missing"
    csi_drifted_pods = []
    for role_label, pod_map in (("controller", csi_ctrl_pods), ("node", csi_node_pods)):
        if isinstance(pod_map, dict):
            for pod_name, info in sorted(pod_map.items()):
                obs_ver = info.get("version", "") if isinstance(info, dict) else ""
                if parse_exact_semver(obs_ver) != pinned_csi_sem:
                    csi_drifted_pods.append({
                        "role": role_label,
                        "pod": pod_name,
                        "node": info.get("node", "") if isinstance(info, dict) else "",
                        "observed": obs_ver or "missing",
                    })
    csi_drift = (
        (parse_exact_semver(csi_nfs_ver) != pinned_csi_sem)
        or bool(csi_drifted_components)
        or len(csi_drifted_pods) > 0
    )
    if csi_drift:
        add_finding("versionDrift", "drift", "csi-driver-nfs-version-drift", {
            "observed": csi_nfs_ver or "missing",
            "pinned": PINNED_VERSION_MATRIX["csiDriverNfs"],
            **(csi_drifted_components),
            **({"driftedPods": csi_drifted_pods} if csi_drifted_pods else {}),
        })

    # Ready plugin coverage across expected workers and Ready CSI controller on AKS system pool
    aks_node_names = sorted({
        node.get("name", "")
        for node in aks_nodes
        if isinstance(node, dict) and node.get("name")
    })
    aks_system_names = {
        node.get("name", "")
        for node in aks_nodes
        if isinstance(node, dict)
        and node.get("name")
        and isinstance(node.get("labels"), dict)
        and node["labels"].get("kubernetes.azure.com/mode") == "system"
    }
    csi = snapshot.get("csi")
    nfs_driver_present = False
    nfs_ctrl_on_flex = False
    nfs_ctrl_ready_system = False
    nfs_node_ready_flex = False
    csi_pod_evidence_ok = True
    missing_nfs_flex = []
    if not isinstance(csi, dict):
        csi_pod_evidence_ok = False
        add_finding("csiCoverage", "error", "missing-csi-observation")
    else:
        drivers = csi.get("drivers", [])
        nfs_driver_present = isinstance(drivers, list) and any(driver == "nfs.csi.k8s.io" for driver in drivers)
        if not nfs_driver_present:
            add_finding("csiCoverage", "error", "nfs-csi-driver-required", {
                "drivers": drivers if isinstance(drivers, list) else [],
            })
        nfs_ctrl_on_flex = csi.get("nfsControllerOnFlex") is True
        nfs_ctrl_ready_system = csi.get("nfsControllerReadyOnSystem") is True
        nfs_node_ready_flex = csi.get("nfsNodeReadyOnFlex") is True
        missing_nfs_flex = sorted({
            n for n in (csi.get("missingNfsNodeFlexNodes") or [])
            if isinstance(n, str) and n
        })
        invalid_csi_pod_maps = []
        if not _validate_running_pod_map(csi_ctrl_pods):
            invalid_csi_pod_maps.append("csiDriverNfsControllerRunningPods")
        if live_flex_names and not _validate_running_pod_map(csi_node_pods):
            invalid_csi_pod_maps.append("csiDriverNfsNodeRunningPods")
        if invalid_csi_pod_maps:
            csi_pod_evidence_ok = False
            add_finding("csiCoverage", "error", "csi-pod-readiness-evidence-missing-or-invalid", {
                "fields": invalid_csi_pod_maps,
            })
        if _validate_running_pod_map(csi_node_pods) and live_flex_names:
            ready_csi_node_flex = {
                info["node"]
                for info in csi_node_pods.values()
                if info["ready"] is True and info["node"] in set(live_flex_names)
            }
            pod_missing_csi_flex = sorted(set(live_flex_names) - ready_csi_node_flex)
            if pod_missing_csi_flex:
                nfs_node_ready_flex = False
                missing_nfs_flex = sorted(set(missing_nfs_flex) | set(pod_missing_csi_flex))
        if _validate_running_pod_map(csi_ctrl_pods):
            has_ready_ctrl_on_system = False
            for info in csi_ctrl_pods.values():
                node_name = info["node"]
                if node_name in set(all_flex_host_names):
                    nfs_ctrl_on_flex = True
                if node_name not in aks_system_names:
                    nfs_ctrl_ready_system = False
                elif info["ready"] is True:
                    has_ready_ctrl_on_system = True
            if not has_ready_ctrl_on_system:
                nfs_ctrl_ready_system = False
        if nfs_ctrl_on_flex:
            add_finding("csiCoverage", "error", "csi-nfs-controller-must-run-on-aks-system-nodes")
        elif not nfs_ctrl_ready_system:
            add_finding("csiCoverage", "error", "csi-nfs-controller-not-ready-on-aks-system-pool")
        if not nfs_node_ready_flex or missing_nfs_flex:
            add_finding("csiCoverage", "error", "csi-nfs-node-not-ready-on-flex-nodes", {
                "missingFlexNodes": missing_nfs_flex,
            })

    missing_cilium_nodes = []
    cilium_readiness_ok = True
    expected_cilium_nodes = sorted(set(all_flex_host_names) | set(aks_node_names))
    if expected_cilium_nodes:
        if not _validate_running_pod_map(cilium_running_pods):
            cilium_readiness_ok = False
            add_finding("ownership", "error", "cilium-pod-readiness-evidence-missing-or-invalid", {
                "field": "versions.ciliumRunningPods",
            })
        else:
            ready_cilium_nodes = {
                info["node"]
                for info in cilium_running_pods.values()
                if info["ready"] is True
            }
            missing_cilium_nodes = [n for n in expected_cilium_nodes if n not in ready_cilium_nodes]
            if missing_cilium_nodes:
                cilium_readiness_ok = False
                add_finding("ownership", "error", "cilium-not-ready-on-all-nodes", {
                    "missingNodes": missing_cilium_nodes,
                })

    host_readiness = snapshot.get("flexHostReadiness")
    min_kernel = tuple(int(part) for part in PINNED_VERSION_MATRIX["hostKernelMin"].split("."))
    kernel_drifted_nodes = []
    iptables_drifted_nodes = []
    missing_host_readiness_nodes = []
    if isinstance(host_readiness, list):
        measured_nodes = set()
        for host in host_readiness:
            if not isinstance(host, dict):
                continue
            name = host.get("node", "<unnamed>")
            if isinstance(name, str) and name and name != "<unnamed>":
                measured_nodes.add(name)
            if name in set(aks_node_names):
                continue
            kver = parse_semver(host.get("kernelVersion", ""))
            if kver is None or (kver[0], kver[1]) < min_kernel:
                kernel_drifted_nodes.append(name)
            if host.get("iptablesMode") != PINNED_VERSION_MATRIX["iptablesMode"] or host.get("iptablesNftNetAdminOnly") is not True:
                iptables_drifted_nodes.append(name)
        missing_host_readiness_nodes = [n for n in all_flex_host_names if n not in measured_nodes]
    elif all_flex_host_names:
        missing_host_readiness_nodes = list(all_flex_host_names)
    if kernel_drifted_nodes:
        add_finding("versionDrift", "drift", "flex-host-kernel-below-7.0", {"nodes": sorted(kernel_drifted_nodes)})
    if iptables_drifted_nodes:
        add_finding("versionDrift", "drift", "flex-host-iptables-not-nft", {"nodes": sorted(iptables_drifted_nodes)})
    if missing_host_readiness_nodes:
        add_finding("versionDrift", "error", "missing-flex-host-readiness-for-nodes", {
            "nodes": sorted(missing_host_readiness_nodes),
        })

    # 2. socketLB (must remain disabled: bpf-lb-sock == "false")
    sock_val = cilium.get("bpfLbSock")
    sock_str = "false" if sock_val is False else ("true" if sock_val is True else str(sock_val or "").strip().lower())
    socket_lb_ok = sock_str == "false"
    if not socket_lb_ok:
        add_finding("socketLB", "error", "bpf-lb-sock-must-be-false", {"observed": sock_str or "missing"})

    cidr_ok, cidr_issues, parsed_nets = check_cidr_overlaps(snapshot.get("networks"))
    pod_cidr_nets = parsed_nets.get("podCIDRs", [])

    # 3. Unbounded-Net GatewayPool HA, BPF coexistence, and Cilium / MTU health
    status_firewall = snapshot.get("firewall")
    unb_check = check_unbounded_underlay(
        snapshot.get("unbounded"),
        kubernetes_version=k8s_raw,
        versions=versions,
        nodes=nodes,
        aks=aks,
        runtime_classes=snapshot.get("runtimeClasses"),
        flex_label_key=flex_label_key,
        global_pod_cidr_nets=pod_cidr_nets,
        firewall=status_firewall,
        networks=snapshot.get("networks"),
    )
    unb_remote_reach_verified = isinstance(status_firewall, dict)
    if unb_check["status"] != "passed":
        add_finding("unboundedGatewayHA", "error", unb_check["reason"], unb_check.get("details"))
    elif not unb_remote_reach_verified:
        add_finding("unboundedGatewayHA", "error", "external-gateway-remote-reachability-unverified")

    measured_mtu = snapshot.get("measuredPathMTU")
    configured_mtu = cilium.get("mtu")
    pinned_mtu = PINNED_VERSION_MATRIX["ciliumMTU"]
    min_path_mtu = PINNED_VERSION_MATRIX["minUnderlayPathMTU"]
    expected_inner_mtu = _recommended_cilium_inner_mtu(measured_mtu)
    mtu_compliant = (
        expected_inner_mtu is not None
        and configured_mtu == expected_inner_mtu
    )
    if expected_inner_mtu is None:
        add_finding("wireguardAndMTU", "error", "underlay-path-mtu-below-1360-or-missing", {
            "measuredPathMTU": measured_mtu,
            "minimumRequired": min_path_mtu,
        })
    if (
        type(configured_mtu) is not int
        or configured_mtu < 1280
        or configured_mtu > pinned_mtu
        or (expected_inner_mtu is not None and configured_mtu > expected_inner_mtu)
    ):
        add_finding("wireguardAndMTU", "error", "cilium-mtu-exceeds-wireguard-inner-mtu-or-invalid", {
            "configuredCiliumMTU": configured_mtu,
            "recommendedCiliumMTU": expected_inner_mtu if expected_inner_mtu is not None else pinned_mtu,
        })
    elif expected_inner_mtu is not None and configured_mtu != expected_inner_mtu:
        add_finding("wireguardAndMTU", "drift", "cilium-mtu-drifted-from-recommended-inner-mtu", {
            "configuredCiliumMTU": configured_mtu,
            "recommendedCiliumMTU": expected_inner_mtu,
        })

    ext_gw_status_names = sorted({
        m_n
        for gp in (unbounded.get("gatewayPools") or [])
        if isinstance(gp, dict) and gp.get("type") == "External"
        for m_n in [
            *(gp.get("matchedNodes") or []),
            *[
                nd["name"]
                for nd in aks_nodes
                if isinstance(nd, dict)
                and nd.get("name")
                and isinstance(gp.get("nodeSelector"), dict)
                and gp["nodeSelector"]
                and _node_matches_selector(nd.get("labels", {}), gp["nodeSelector"])
            ],
        ]
        if isinstance(m_n, str) and m_n
    })
    expected_bpf_status_nodes = sorted(set(all_flex_host_names) | set(ext_gw_status_names))
    cilium_check = check_cilium_coexistence(
        cilium,
        measured_mtu,
        host_checks=host_readiness,
        live_flex_names=expected_bpf_status_nodes,
        aks_nodes=aks_nodes,
        pod_cidr_nets=_collect_expected_pod_cidr_nets(snapshot),
    )
    dev_ok, dev_tokens, _ = validate_cilium_devices(cilium.get("devices"))
    if cilium_check["status"] != "passed":
        add_finding("bpfCoexistence", "error", cilium_check["reason"], cilium_check.get("details"))

    unreachable_nodes = cilium.get("unreachableNodes")
    unreachable_health_endpoints = cilium.get("unreachableHealthEndpoints")
    failing_controllers = cilium.get("controllersFailing")
    if type(unreachable_nodes) is not int or unreachable_nodes < 0:
        add_finding("wireguardAndMTU", "error", "cilium-unreachable-nodes-unknown")
    elif unreachable_nodes > 0:
        add_finding("wireguardAndMTU", "error", "cilium-unreachable-nodes-detected", {"count": unreachable_nodes})
    if "unreachableHealthEndpoints" in cilium:
        if type(unreachable_health_endpoints) is not int or unreachable_health_endpoints < 0:
            unreachable_health_endpoints = None
            add_finding("wireguardAndMTU", "error", "cilium-unreachable-health-endpoints-invalid")
        elif unreachable_health_endpoints > 0:
            add_finding("wireguardAndMTU", "drift", "cilium-unreachable-health-endpoints-detected", {
                "count": unreachable_health_endpoints,
            })
    if type(failing_controllers) is not int or failing_controllers < 0:
        add_finding("wireguardAndMTU", "error", "cilium-failing-controllers-unknown")
    elif failing_controllers > 0:
        add_finding("wireguardAndMTU", "error", "cilium-failing-controllers-detected", {"count": failing_controllers})

    # 4. Node membership (NodeRestriction labels & Flex taints)
    nr_check = check_node_restriction_labels(flex_nodes, snapshot.get("runtimeClasses"))
    taint_check = check_flex_taints(flex_nodes)
    if nr_check["status"] != "passed":
        add_finding("nodeMembership", "error", nr_check["reason"], nr_check.get("details"))
    if taint_check["status"] != "passed":
        add_finding("nodeMembership", "error", taint_check["reason"], taint_check.get("details"))

    # 5. CIDR drift (Unbounded per-Site & per-node PodCIDR containment/non-overlap, 5-network overlap, unregistered Flex node IPs)
    if not cidr_ok:
        add_finding("cidrDrift", "error", "cidr-overlap-or-missing-inventory", {"issues": cidr_issues})

    pod_host_check = _check_pod_cidr_hosts(_all_node_records(nodes))
    if pod_host_check["status"] != "passed":
        add_finding("cidrDrift", "error", pod_host_check["reason"], pod_host_check["details"])

    pod_audit = validate_node_site_pod_cidrs(
        nodes,
        unbounded.get("sites", []) if isinstance(unbounded.get("sites"), list) else [],
        global_pod_cidr_nets=pod_cidr_nets,
    )
    missing_node_pod_cidrs = sorted(
        set(unbounded.get("missingPodCIDRNodes") or []) | set(pod_audit["missingPodCIDRNodes"])
    )
    out_of_range_node_pod_cidrs = list(pod_audit["outOfGlobalNodePodCIDRs"])
    out_of_site_node_pod_cidrs = list(pod_audit["outOfSiteNodePodCIDRs"])
    overlapping_node_pod_cidrs = list(pod_audit["overlappingNodePodCIDRs"])
    unmapped_site_nodes = list(pod_audit["unmappedSiteNodes"])
    overlapping_site_cidrs = list(pod_audit["overlappingSiteCIDRs"])
    pod_cidr_aligned = (
        bool(pod_cidr_nets)
        and pod_host_check["status"] == "passed"
        and len(missing_node_pod_cidrs) == 0
        and len(out_of_range_node_pod_cidrs) == 0
        and len(out_of_site_node_pod_cidrs) == 0
        and len(overlapping_node_pod_cidrs) == 0
        and len(unmapped_site_nodes) == 0
        and len(overlapping_site_cidrs) == 0
    )
    if (
        missing_node_pod_cidrs
        or out_of_range_node_pod_cidrs
        or out_of_site_node_pod_cidrs
        or overlapping_node_pod_cidrs
        or unmapped_site_nodes
        or overlapping_site_cidrs
    ):
        add_finding("cidrDrift", "error", "unbounded-node-pod-cidr-drift", {
            "missingPodCIDRNodes": missing_node_pod_cidrs,
            "outOfRangeNodePodCIDRs": out_of_range_node_pod_cidrs,
            **({"outOfSiteNodePodCIDRs": out_of_site_node_pod_cidrs} if out_of_site_node_pod_cidrs else {}),
            **({"overlappingNodePodCIDRs": overlapping_node_pod_cidrs} if overlapping_node_pod_cidrs else {}),
            **({"unmappedSiteNodes": unmapped_site_nodes} if unmapped_site_nodes else {}),
            **({"overlappingSiteCIDRs": overlapping_site_cidrs} if overlapping_site_cidrs else {}),
        })

    unregistered_flex_ips = []
    flex_cidrs = parsed_nets.get("flexNodeCIDRs", [])
    if flex_cidrs:
        for node in (*flex_nodes, *flex_gw_nodes):
            if not isinstance(node, dict):
                continue
            for raw_ip in node.get("internalIPs", []):
                addr = parse_ipv4_address(raw_ip)
                if addr is not None and not any(addr in net for net in flex_cidrs):
                    unregistered_flex_ips.append({"node": node.get("name", "<unnamed>"), "ip": raw_ip})
    if unregistered_flex_ips:
        add_finding("cidrDrift", "drift", "flex-node-ip-outside-registered-flexNodeCIDRs", {
            "nodes": unregistered_flex_ips,
        })

    # 6. CNI, Service ownership, and Unbounded NFS routing / dedicated gateway separation
    ownership_check = check_cni_service_ownership(
        snapshot.get("cniOwnership"),
        expected_aks_nodes=aks_node_names,
        expected_flex_nodes=all_flex_host_names,
        cilium_running_pods=cilium_running_pods,
    )
    if ownership_check["status"] != "passed":
        if not (not cilium_readiness_ok and ownership_check["reason"] == "cilium-not-ready-on-all-nodes"):
            add_finding("ownership", "error", ownership_check["reason"], ownership_check.get("details"))

    nfs_routing_check = check_unbounded_nfs_routing_and_storage(
        snapshot.get("unbounded"),
        nodes,
        csi,
        networks=snapshot.get("networks"),
        runtime_classes=snapshot.get("runtimeClasses"),
        flex_label_key=flex_label_key,
    )
    if nfs_routing_check["status"] != "passed":
        add_finding("csiCoverage", "error", nfs_routing_check["reason"], nfs_routing_check.get("details"))

    # 7. AKS pool LocalDNS prerequisite (must remain Disabled on every pool)
    agent_pools = aks.get("agentPools")
    local_dns_modes = {}
    local_dns_non_disabled = []
    if not isinstance(agent_pools, list) or len(agent_pools) == 0:
        add_finding("aksPrerequisites", "error", "aks-agent-pools-missing")
    else:
        aks_managed_pools = [
            pool
            for pool in agent_pools
            if not (
                isinstance(pool, dict)
                and str(pool.get("type", "")).lower() == "flexnodes"
                and str(pool.get("localDNSMode") or "") == ""
            )
        ]
        if not aks_managed_pools:
            add_finding("aksPrerequisites", "error", "aks-agent-pools-missing")
        else:
            for pool in aks_managed_pools:
                if not isinstance(pool, dict):
                    local_dns_non_disabled.append({"pool": "<invalid>", "mode": "unknown"})
                    continue
                pool_name = str(pool.get("name") or "<unnamed>")
                mode = str(pool.get("localDNSMode") or "")
                local_dns_modes[pool_name] = mode or "unknown"
                if mode.lower() != "disabled":
                    local_dns_non_disabled.append({"pool": pool_name, "mode": mode or "unknown"})
            if local_dns_non_disabled:
                add_finding("aksPrerequisites", "error", "aks-localdns-not-disabled", {
                    "pools": local_dns_non_disabled,
                })

    has_error = any(item["severity"] == "error" for item in findings)
    has_drift = any(item["severity"] == "drift" for item in findings)
    overall = "drifted" if (has_error or has_drift) else "healthy"

    return {
        "version": "v1",
        "command": "status",
        "status": overall,
        "qualifiesExecution": False,
        "readOnly": True,
        "pinnedMatrix": copy.deepcopy(PINNED_VERSION_MATRIX),
        "aksPrerequisites": {
            "localDNSAllDisabled": (
                isinstance(agent_pools, list) and len(agent_pools) > 0 and len(local_dns_non_disabled) == 0
            ),
            "agentPoolLocalDNSModes": local_dns_modes,
        },
        "versionDrift": {
            "kubernetesVersion": k8s_raw,
            "kubernetesMinorDrifted": k8s_drift,
            "aksAutoUpgradeChannel": upgrade_channel,
            "aksAutoUpgradeRisk": upgrade_risk,
            "aksFlexNode": flex_node_ver,
            "aksFlexNodeDrifted": flex_drift,
            "unbounded": unbounded_ver,
            "unboundedDrifted": unbounded_drift,
            "cilium": cilium_ver,
            "ciliumDrifted": cilium_drift,
            "managedIstioRevisions": istio_revs,
            "managedIstioRedirection": istio_redirection,
            "managedIstioDrifted": istio_drift,
            "csiDriverNfs": csi_nfs_ver,
            "csiDriverNfsDrifted": csi_drift,
            "kernelDriftedNodes": sorted(kernel_drifted_nodes),
            "iptablesDriftedNodes": sorted(iptables_drifted_nodes),
        },
        "socketLB": {
            "bpfLbSock": sock_str or "missing",
            "compliant": socket_lb_ok,
        },
        "unboundedGatewayHA": {
            "compliant": unb_check["status"] == "passed" and unb_remote_reach_verified,
            "reason": unb_check["reason"] if unb_check["status"] != "passed" else (
                "unbounded-underlay-verified" if unb_remote_reach_verified else "external-gateway-remote-reachability-unverified"
            ),
            "gatewayPools": copy.deepcopy(unbounded.get("gatewayPools", [])),
        },
        "bpfCoexistence": {
            "devices": dev_tokens,
            "devicesValid": dev_ok,
            "compliant": cilium_check["status"] == "passed",
            "reason": cilium_check["reason"],
        },
        "wireguardAndMTU": {
            "ciliumWireguardEnabled": cilium.get("wireguardEnabled") is True,
            "ciliumEncryptionEnabled": bool(
                cilium.get("wireguardEnabled") is True
                or cilium.get("ipsecEnabled") is True
                or cilium.get("encryptNodeEnabled") is True
                or cilium.get("encryptionEnabled") is True
            ),
            "configuredCiliumMTU": configured_mtu,
            "measuredPathMTU": measured_mtu,
            "mtuCompliant": mtu_compliant,
            "unreachableNodes": unreachable_nodes,
            "unreachableHealthEndpoints": unreachable_health_endpoints,
            "controllersFailing": failing_controllers,
        },
        "csiCoverage": {
            "nfsDriverPresent": nfs_driver_present,
            "nfsControllerOnFlex": nfs_ctrl_on_flex,
            "nfsControllerReadyOnSystem": nfs_ctrl_ready_system,
            "nfsNodeReadyOnFlex": nfs_node_ready_flex,
            "missingNfsNodeFlexNodes": missing_nfs_flex,
            "compliant": (
                isinstance(csi, dict)
                and csi_pod_evidence_ok
                and nfs_driver_present
                and not nfs_ctrl_on_flex
                and nfs_ctrl_ready_system
                and nfs_node_ready_flex
                and len(missing_nfs_flex) == 0
                and nfs_routing_check["status"] == "passed"
            ),
            "unboundedNfsRoutingCompliant": nfs_routing_check["status"] == "passed",
            "unboundedNfsRoutingReason": nfs_routing_check["reason"],
            "configuredRoutedCIDRs": list((nfs_routing_check.get("details") or {}).get("configuredRoutedCIDRs", [])),
            "advertisedRoutedCIDRs": list((nfs_routing_check.get("details") or {}).get("advertisedRoutedCIDRs", [])),
            "internalGatewayAdvertisementVerified": bool(
                (nfs_routing_check.get("details") or {}).get("internalGatewayAdvertisementVerified", False)
            ),
            "controllerExternalGatewayAdvertisementVerified": bool(
                (nfs_routing_check.get("details") or {}).get("controllerExternalGatewayAdvertisementVerified", False)
            ),
            "routeAdvertisementVerified": bool((nfs_routing_check.get("details") or {}).get("routeAdvertisementVerified", False)),
        },
        "nodeMembership": {
            "aksNodeCount": len(aks_nodes),
            "flexNodeCount": len(flex_nodes),
            "pools": nr_check.get("details", {}).get("pools", {}),
            "nodeRestrictionLabelsOk": nr_check["status"] == "passed",
            "flexTaintsOk": taint_check["status"] == "passed",
        },
        "cidrDrift": {
            "podCidrAligned": pod_cidr_aligned,
            "zeroOverlap": cidr_ok,
            "unregisteredFlexNodeIPs": unregistered_flex_ips,
        },
        "ownership": {
            "compliant": ownership_check["status"] == "passed" and cilium_readiness_ok,
            "reason": ownership_check["reason"],
            **({"missingCiliumNodes": missing_cilium_nodes} if missing_cilium_nodes else {}),
            "details": ownership_check.get("details", {}),
            "supportBoundary": "customer-or-vendor-cni-operations",
        },
        "findings": findings,
    }


def _add_target_arguments(parser, *, required=True):
    parser.add_argument("--subscription", required=required, help="Explicit Azure subscription identifier")
    parser.add_argument("--cluster-id", required=required, help="Explicit AKS cluster ARM resource ID")
    parser.add_argument("--kubeconfig", required=required, help="Explicit kubeconfig file path")
    parser.add_argument("--context", required=required, help="Explicit kubeconfig context name")
    parser.add_argument("--cluster-uid", required=required, help="Expected kube-system namespace UID")


def build_parser():
    parser = SanitizedArgumentParser(
        prog="flex-cilium.py",
        description="CetiRun AKS Flex Node + Cilium preflight, governance verification, registration drafting, and status.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    probe_p = subparsers.add_parser("probe-environment", help="Stage 1 read-only environment and MTU checks")
    _add_target_arguments(probe_p, required=True)
    probe_p.add_argument("--flex-label-key", default=DEFAULT_FLEX_ELIGIBILITY_LABEL, help="Configured node-restriction.kubernetes.io/* Flex eligibility label key")
    probe_p.add_argument("--snapshot-file", help="Offline cluster snapshot JSON file")
    probe_p.add_argument(
        "--measurements-file",
        help="Explicit out-of-band host/network measurements JSON (firewall, connectivity, measuredPathMTU, flexHostReadiness, networks)",
    )

    verify_p = subparsers.add_parser("verify-governance", help="Stage 2 active governance delegation")
    _add_target_arguments(verify_p, required=True)
    verify_p.add_argument("--flex-label-key", default=DEFAULT_FLEX_ELIGIBILITY_LABEL, help="Configured node-restriction.kubernetes.io/* Flex eligibility label key")
    verify_p.add_argument("--runtime-class", required=True, help="Target Flex RuntimeClass name")
    verify_p.add_argument("--runtime-handler", default="runc", help="Expected CRI handler (default: runc)")
    verify_p.add_argument("--storage-class", required=True, help="Target Flex HOME StorageClass name")
    verify_p.add_argument("--probe-image", help="Digest-pinned Python probe image for delegated network-smoke and Flex witness checks")
    verify_p.add_argument("--no-kata-pool", action="store_true", help="Indicate cluster has no AKS Kata pool")
    verify_p.add_argument("--kata-runtime-class", default="kata-vm-isolation", help="AKS Kata RuntimeClass name when a Kata pool is present")
    verify_p.add_argument("--istio-revision", default="", help="Optional Istio revision label (e.g. asm-1-31); auto-discovered from aks-istio-system if omitted")
    verify_p.add_argument(
        "--site-type",
        choices=("azure", "non-azure"),
        default="azure",
        help="Target Flex site host environment (azure checks IMDS/WireServer; non-azure skips unavailable Azure fabric controls)",
    )
    verify_p.add_argument(
        "--metadata-target",
        default="",
        help="Optional IPv4:PORT for a site-specific metadata endpoint on non-azure Flex hosts",
    )
    verify_p.add_argument(
        "--management-target",
        default="",
        help="Explicit IPv4:PORT on the site management network for positive-witness + governed-denial probing (omitting leaves node-host-metadata-management-denials as not-run)",
    )
    verify_p.add_argument(
        "--cidr-restricted-witness",
        default="",
        help="Reachable non-endpoint, non-node IPv4:PORT denied via egressDeny.toCIDR (must be paired with --cidr-outside-witness)",
    )
    verify_p.add_argument(
        "--cidr-outside-witness",
        default="",
        help="Distinct reachable non-endpoint, non-node IPv4:PORT allowed via egress.toCIDR (must be paired with --cidr-restricted-witness)",
    )
    verify_p.add_argument("--network-check-plan", help="Optional private plan file for Kata native-network-check verify")
    verify_p.add_argument("--network-check-result", action="append", default=[], help="Four phase result files for native-network-check verify (control-before, cidr, ports, control-after)")
    verify_p.add_argument("--recovery-evidence-file", help="Explicit WireGuard interruption/recovery observation JSON bound to tested cluster/runtime")
    verify_p.add_argument("--isolation-evidence-file", help="Explicit cross-pool NFS export isolation observation JSON bound to tested cluster/runtime/storage")
    verify_p.add_argument("--optional-evidence-file", help="Optional capability probe results JSON bound to tested target (blockedFQDNs, mutualTLS, homeAccessModes)")
    verify_p.add_argument("--evidence-file", help="Collected Stage 2 evidence JSON file for offline evaluation")

    draft_p = subparsers.add_parser("registration-draft", help="Generate platform.json v2 draft from Stage 2 report(s)")
    draft_p.add_argument("--report", action="append", required=True, help="Verified Stage 2 verify-governance JSON report (repeat once per tested pool/storage pair)")
    draft_p.add_argument("--topology-file", required=True, help="Explicit pool topology and metadata JSON file")
    draft_p.add_argument("--pins-file", help="Explicit RuntimeClass/StorageClass pins JSON file")
    draft_p.add_argument("--flex-label-key", default=DEFAULT_FLEX_ELIGIBILITY_LABEL, help="Configured node-restriction.kubernetes.io/* Flex eligibility label key")
    draft_p.add_argument("--output", help="Optional output file path for platform.json v2 draft")
    _add_target_arguments(draft_p, required=False)

    status_p = subparsers.add_parser("status", help="Read-only version, MTU, WireGuard, node, CIDR, and ownership status")
    _add_target_arguments(status_p, required=True)
    status_p.add_argument("--flex-label-key", default=DEFAULT_FLEX_ELIGIBILITY_LABEL, help="Configured node-restriction.kubernetes.io/* Flex eligibility label key")
    status_p.add_argument("--snapshot-file", help="Offline cluster snapshot JSON file")
    status_p.add_argument(
        "--measurements-file",
        help="Explicit out-of-band host/network measurements JSON (measuredPathMTU, networks, flexHostReadiness, versions)",
    )

    return parser


def main(argv=None, *, runner=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except FlexCiliumError as error:
        print(json.dumps({
            "version": "v1",
            "status": "blocked",
            "qualifiesExecution": False,
            "error": error.reason,
        }, sort_keys=True))
        return 2

    active_runner = ExplicitTargetRunner() if runner is None else runner

    try:
        if args.command == "probe-environment":
            target = validate_target_args(
                args.subscription,
                args.cluster_id,
                args.kubeconfig,
                args.context,
                args.cluster_uid,
                require_abs_kubeconfig=args.snapshot_file is None,
            )
            flex_label_key = _validate_flex_label_key(args.flex_label_key)
            if args.snapshot_file:
                snapshot = read_json_file(args.snapshot_file)
            else:
                measurements = read_json_file(args.measurements_file) if args.measurements_file else None
                snapshot = collect_live_snapshot(
                    target, active_runner, measurements=measurements, flex_label_key=flex_label_key
                )
            result = evaluate_probe_environment(target, snapshot, flex_label_key=flex_label_key)
            print(json.dumps(result, sort_keys=True))
            return 0 if result["status"] == "passed" else 1

        if args.command == "verify-governance":
            target = validate_target_args(
                args.subscription,
                args.cluster_id,
                args.kubeconfig,
                args.context,
                args.cluster_uid,
                require_abs_kubeconfig=args.evidence_file is None,
            )
            evidence = read_json_file(args.evidence_file) if args.evidence_file else None
            optional_evidence = (
                read_json_file(args.optional_evidence_file) if args.optional_evidence_file else None
            )
            recovery_evidence = (
                read_json_file(args.recovery_evidence_file) if args.recovery_evidence_file else None
            )
            isolation_evidence = (
                read_json_file(args.isolation_evidence_file) if args.isolation_evidence_file else None
            )
            result = evaluate_verify_governance(
                target,
                runtime_class=args.runtime_class,
                runtime_handler=args.runtime_handler,
                storage_class=args.storage_class,
                probe_image=args.probe_image,
                kata_pool_present=not args.no_kata_pool,
                kata_runtime_class=args.kata_runtime_class,
                istio_revision=args.istio_revision,
                management_target=args.management_target,
                site_type=args.site_type,
                metadata_target=args.metadata_target,
                cidr_restricted_witness=args.cidr_restricted_witness,
                cidr_outside_witness=args.cidr_outside_witness,
                flex_label_key=args.flex_label_key,
                network_check_plan=args.network_check_plan,
                network_check_results=args.network_check_result or None,
                recovery_evidence=recovery_evidence,
                isolation_evidence=isolation_evidence,
                evidence=evidence,
                optional_evidence=optional_evidence,
                runner=active_runner,
            )
            print(json.dumps(result, sort_keys=True))
            return 0 if result["status"] == "passed" else 1

        if args.command == "registration-draft":
            reports = [read_json_file(path) for path in args.report]
            report_input = reports[0] if len(reports) == 1 else reports
            topology_input = read_json_file(args.topology_file)
            expected_cluster_uid = args.cluster_uid or ""
            comparison_rc_pins = None
            live_kata_inventory = None
            live_dns_check = None
            if args.pins_file:
                pins = read_json_file(args.pins_file)
            else:
                flex_label_key = _validate_flex_label_key(args.flex_label_key)
                target = validate_target_args(
                    args.subscription,
                    args.cluster_id,
                    args.kubeconfig,
                    args.context,
                    args.cluster_uid,
                    require_abs_kubeconfig=True,
                )
                expected_cluster_uid = target["clusterUID"]
                rc_names, sc_names = collect_pin_targets(topology_input)
                extra_kata_rcs = sorted({
                    r["testedTarget"]["kataRuntimeClassName"]
                    for r in reports
                    if isinstance(r, dict)
                    and r.get("kataPoolPresent", True) is True
                    and isinstance(r.get("testedTarget"), dict)
                    and valid_dns_subdomain(r["testedTarget"].get("kataRuntimeClassName"))
                    and r["testedTarget"]["kataRuntimeClassName"] not in rc_names
                })
                all_live_pins, aks = _fetch_live_pins_with_aks(
                    target,
                    sorted(set(rc_names) | set(extra_kata_rcs)),
                    sc_names,
                    active_runner,
                )
                try:
                    nodes_doc = active_runner.kubectl_get_absent_ok(target, ["get", "nodes", "-o", "json"])
                except FlexCiliumError:
                    nodes_doc = None
                live_kata_inventory = _inspect_live_kata_pool_inventory(
                    aks, nodes_doc, flex_label_key=flex_label_key
                )
                try:
                    live_dns_svc = active_runner.kubectl_get_absent_ok(
                        target, ["get", "service", "kube-dns", "-n", "kube-system", "-o", "json"]
                    )
                    live_dns_peer, live_dns_reason = _extract_verified_dns_peer(live_dns_svc)
                except FlexCiliumError as dns_err:
                    live_dns_svc = None
                    live_dns_peer, live_dns_reason = None, dns_err.reason
                live_dns_udp_port, live_dns_tcp_port, live_dns_port_reason = (None, None, live_dns_reason)
                if live_dns_peer is not None:
                    try:
                        live_dns_udp_port, live_dns_tcp_port, live_dns_port_reason = _resolve_kube_dns_backend_ports(
                            target, active_runner, live_dns_svc
                        )
                    except FlexCiliumError as dns_port_err:
                        live_dns_udp_port, live_dns_tcp_port, live_dns_port_reason = None, None, dns_port_err.reason
                live_dns_check = {
                    "peer": live_dns_peer,
                    "reason": live_dns_reason,
                    "backendPorts": {"udp": live_dns_udp_port, "tcp": live_dns_tcp_port},
                    "backendPortReason": live_dns_port_reason,
                }
                pins = {
                    "runtimeClasses": {k: v for k, v in all_live_pins["runtimeClasses"].items() if k in rc_names},
                    "storageClasses": all_live_pins["storageClasses"],
                }
                if extra_kata_rcs:
                    comparison_rc_pins = {
                        k: v for k, v in all_live_pins["runtimeClasses"].items() if k in extra_kata_rcs
                    }

            draft = generate_registration_draft(
                report_input,
                topology_input,
                pins,
                expected_cluster_uid=expected_cluster_uid,
                comparison_rc_pins=comparison_rc_pins,
                live_kata_inventory=live_kata_inventory,
                live_dns_check=live_dns_check,
            )
            rendered = json.dumps(draft, indent=2) + "\n"
            if args.output:
                with open(args.output, "w", encoding="utf-8") as handle:
                    handle.write(rendered)
            else:
                print(rendered, end="")
            return 0

        if args.command == "status":
            target = validate_target_args(
                args.subscription,
                args.cluster_id,
                args.kubeconfig,
                args.context,
                args.cluster_uid,
                require_abs_kubeconfig=args.snapshot_file is None,
            )
            flex_label_key = _validate_flex_label_key(args.flex_label_key)
            if args.snapshot_file:
                snapshot = read_json_file(args.snapshot_file)
            else:
                measurements = read_json_file(args.measurements_file) if args.measurements_file else None
                snapshot = collect_live_snapshot(
                    target, active_runner, measurements=measurements, flex_label_key=flex_label_key
                )
            result = evaluate_status(target, snapshot, flex_label_key=flex_label_key)
            print(json.dumps(result, sort_keys=True))
            return 0 if result["status"] == "healthy" else 1

        raise FlexCiliumError("unsupported-command")
    except FlexCiliumInterruptedError as error:
        print(json.dumps({
            "version": "v1",
            "command": args.command,
            "status": "cancelled",
            "qualifiesExecution": False,
            "error": error.reason,
            "cleanup": error.cleanup,
        }, sort_keys=True))
        return 130
    except KeyboardInterrupt:
        print(json.dumps({
            "version": "v1",
            "command": args.command,
            "status": "cancelled",
            "qualifiesExecution": False,
            "error": "interrupted",
        }, sort_keys=True))
        return 130
    except FlexCiliumError as error:
        print(json.dumps({
            "version": "v1",
            "command": args.command,
            "status": error.status,
            "qualifiesExecution": False,
            "error": error.reason,
            **({"cleanup": error.cleanup} if error.cleanup is not None else {}),
        }, sort_keys=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
