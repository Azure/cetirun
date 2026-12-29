#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Install the default CetiRun platform across its existing Helm releases."""

import argparse
import base64
from collections import Counter
import copy
from datetime import datetime, timezone
import hashlib
import importlib.util
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tarfile
import urllib.parse
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


ROOT = Path(__file__).resolve().parents[1]
CLUSTER_KINDS = {"Namespace", "CustomResourceDefinition", "ClusterRole", "ClusterRoleBinding",
                 "ValidatingWebhookConfiguration", "MutatingWebhookConfiguration",
                 "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding", "StorageClass", "PersistentVolume"}
CHARTS = {"istio": "infra/istio", "broker": "app/cetirun-agent-broker/chart",
          "platform": "app/cetirun-platform"}
# Published artifact names are deliberately kept in one place.  Every chart
# lock and Helm operation must address the same package; local aliases are not
# allowed to drift between render, preflight, and upgrade.
CHART_PACKAGES = {"istio": "cetirun-istio", "broker": "cetirun-agent-broker", "platform": "cetirun-platform"}


def chart_package(name):
    if name == "portal":
        return "cetirun-portal"
    try:
        return CHART_PACKAGES[name]
    except KeyError as exc:
        raise ValueError(f"unknown chart release {name}") from exc
AGENT_ACCOUNT_FIELDS = ("metadata.name", "spec.agent.type", "spec.team", "spec.sandboxRef",
                        "spec.helm.values.serviceAccount.name", "spec.helm.values.serviceAccount.role",
                        "spec.helm.values.serviceAccount.automountToken")
AGENT_POLICY_MARKERS = (
    '{{with .spec}}{{if .sandboxRef}}protected{{end}}'
    '{{with .modelAccess}}{{if .monthlyBudgetUSD}}protected{{end}}{{end}}{{end}}'
    '{{with .status}}{{with .aiGateway}}{{if .policyRevision}}protected{{end}}{{end}}'
    '{{range $key,$value := .}}{{if or (eq $key "policy") (eq $key "sandbox")}}protected{{end}}{{end}}'
    '{{range .conditions}}{{if eq .type "SandboxReady"}}protected{{end}}{{end}}{{end}}'
    '{{range .metadata.finalizers}}{{if or (eq . "cetirun.microsoft.com/sandbox-hold") '
    '(eq . "cetirun.microsoft.com/sandbox-preparation") (eq . "cetirun.microsoft.com/sandbox-bootstrap")}}protected{{end}}{{end}}'
    '{{range $key,$value := .metadata.annotations}}{{if or (eq $key "cetirun.microsoft.com/sandbox-authorization") '
    '(eq $key "cetirun.microsoft.com/sandbox-reauthorize")}}protected{{end}}{{end}}'
)
CETIADMIN_SOURCE = "cetirun-cetiadmin-config"
CETIADMIN_SOURCE_UID = "cetirun.microsoft.com/cetiadmin-source-uid"
CETIADMIN_FIELDS = {
    "owner": {"alias", "tenantID", "objectID"},
    "kubernetes": {"apiServer", "apiAudience", "caConfigMapName", "apiEgressCIDRs"},
    "model": {"default", "initialMonthlyBudgetUSD", "githubCopilot"},
    "runtime": {"version", "image", "port"},
    "azureWorkloadIdentity": {"enabled", "clientId"},
    "sharedSkills": {"enabled"},
    "monitor": {"enabled", "schedule", "timezone", "deliver", "slackChannel", "slackSecretName", "model"},
}
CETIADMIN_AGENT_FIELDS = ("spec.suspended", "status.phase", "status.accessUrl", "spec.helm.maintenance", "status.helmMaintenance")
# The offline render uses these for the CetiAdmin API inputs that make deploy reads from the target cluster. The
# deployment replaces them before its first write, and refuses to write them.
CETIADMIN_TARGET_AUDIENCE = "https://cetiadmin-api-audience.invalid/"
CETIADMIN_TARGET_CIDR = "192.0.2.1/32"
# The names of the in-cluster kubernetes Service. The EndpointSlices of default/kubernetes list its addresses.
IN_CLUSTER_API_HOSTS = ("kubernetes.default", "kubernetes.default.svc", "kubernetes.default.svc.cluster.local")
CETIADMIN_WRITER_FIELDS = {
    "pods": ("metadata.uid", "metadata.deletionTimestamp", "status.phase"),
    "statefulsets": ("metadata.uid", "spec.replicas", "status.replicas"),
    "deployments": ("metadata.uid", "spec.replicas", "status.replicas"),
    "replicasets": ("metadata.uid", "spec.replicas", "status.replicas"),
    "daemonsets": ("metadata.uid",),
    "jobs": ("metadata.uid", "status.active", "status.conditions"),
    "cronjobs": ("metadata.uid", "spec.suspend", "status.active[*].uid"),
}
# The Operator reads customRuntime strictly and stops at startup on a field it does not know.
OPERATOR_VALUES = ROOT / "app/cetirun-operator/chart/values.yaml"
OBSERVABILITY_VALUES = ROOT / "app/cetirun-observability/chart/values.yaml"
AI_GATEWAY_VALUES = ROOT / "app/cetirun-ai-gateway/chart/values.yaml"
REMOVED_CUSTOM_FIELDS = {"agentManagedModel", "gatewayImages"}
# An error names a failed command by its tool, its operands and these options. Other option
# values can be templates or local files. Tool output can hold rendered Secrets, so it is not shown.
NAMED_OPTIONS = {"--namespace", "--name", "--timeout", "--version", "--dry-run"}
FLAG_OPTIONS = {"--install", "--ignore-not-found", "--reuse-values", "--skip-refresh", "--minify", "-noout",
                "--deployed", "--failed", "--pending", "--uninstalling", "--uninstalled", "--superseded"}
# A chart's own refusal during the offline render, from its fail or required call. Charts
# word these messages with value names, never with Secret material.
CHART_REFUSAL = re.compile(r"execution error at \(([^)\n]+)\): ([^\n]+)")


class DeploymentCommandError(ValueError):
    """Keep detailed context private while exposing a fixed command category."""

    def __init__(self, message, command):
        super().__init__(message)
        words = list(map(str, command))
        tool, rest = Path(words[0]).name, words[1:]
        if rest[:1] in (["--context"], ["--kube-context"]):
            rest = rest[2:]
        if rest and rest[0].startswith("--request-timeout="):
            rest = rest[1:]
        allowed = {"helm": {"list", "get", "show", "template", "upgrade"},
                   "kubectl": {"get", "rollout", "create", "apply", "patch", "config", "version"}}
        self.public_code = (tool + "_" + rest[0] + "_failed" if rest and rest[0] in allowed.get(tool, set())
                            else "deployment_command_failed")
        if tool == "docker" and rest[:3] == ["buildx", "imagetools", "inspect"]:
            self.public_code = "image_inspection_failed"
        elif tool == "openssl":
            self.public_code = "certificate_inspection_failed"


def step(command):
    """Name a command for an error message, without its output, local files or templates."""
    words = [str(word) for word in command]
    while words[0] == sys.executable or words[0].startswith("-"):
        words = words[1:]
    if words[1:2] in (["--context"], ["--kube-context"]):
        words = words[:1] + words[3:]
    shown, rest = [Path(words[0]).name], iter(words[1:])
    for word in rest:
        if word.split("=", 1)[0] in NAMED_OPTIONS:
            shown.append(word if "=" in word else f"{word} {next(rest, '')}".rstrip())
        elif word.startswith("-"):
            if "=" not in word and word not in FLAG_OPTIONS:
                next(rest, None)
        elif not Path(word).is_absolute():
            shown.append(word)
    return " ".join(shown)
# The optional Skill Marketplace, which the Operator runs. Only the top-level
# skillMarketplace block of the environment file turns its switches on, and it
# turns on both.
SKILL_MARKETPLACE = "cetirun-operator.skillMarketplace"
SKILL_MARKETPLACE_SWITCHES = (f"{SKILL_MARKETPLACE}.enabled", "cetirun-portal.skillMarketplace.enabled")
SKILL_MARKETPLACE_FIELDS = {
    "skillMarketplace": ("repository", "storage"),
    "skillMarketplace.repository": ("url", "ref", "path", "auth", "existingSecret", "syncInterval"),
    "skillMarketplace.storage": ("resourceGroup", "storageAccount", "containerName", "storageClassName"),
}
# Keys that the marketplace reads from the repository credentials Secret.
SKILL_MARKETPLACE_SECRET_KEYS = {"none": (), "token": ("token",), "ssh": ("ssh-privatekey", "known_hosts")}
# The ADX-Mon collection of logs, events and metrics into Azure Data Explorer,
# CetiRun's only observability path. The top-level observability block of the
# environment file is required; its alerter block, its content block, which
# sends the AI Gateway's prompts and responses to a database of their own, and
# its portal block, with which the Portal reads the AI Gateway usage, are
# optional. make deploy does not call Azure: the Kusto cluster, its databases and
# the identities exist before the deployment.
OBSERVABILITY = "cetirun-observability"
OBSERVABILITY_INGESTOR = "cetirun-adx-mon-ingestor"
OBSERVABILITY_FIELDS = {
    "observability": ("clusterName", "adx", "ingestorClientId", "alerter", "content", "portal"),
    "observability.adx": ("endpoint", "databases"),
    "observability.adx.databases": ("logs", "metrics", "agentLogs"),
    "observability.alerter": ("endpoint", "clientId", "destination"),
    "observability.content": ("clientId", "database"),
    "observability.portal": ("clientId",),
}
# The chart that takes the other values of each block.
OBSERVABILITY_CHARTS = {"observability.content": "cetirun-ai-gateway", "observability.portal": "cetirun-portal"}
GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
SCP_URL = re.compile(r"[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^/\s]\S*")
DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DNS_SUBDOMAIN = rf"(?=.{{1,253}}$){DNS_LABEL}(?:\.{DNS_LABEL})*"
DURATION_UNITS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600}


def load_helper(filename):
    spec = importlib.util.spec_from_file_location(filename.replace("-", "_"), ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MESH = load_helper("ensure-oauth2-proxy-id-token-header.py")
RELEASE = load_helper("cetirun-release.py")
PUBLIC_TLS = load_helper("cetirun_public_ingress.py")


def mapping(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a mapping")
    return value


def required(data, path):
    value = get_value(data, path)
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{path} is required and must be a nonempty string")
    return value


def get_value(data, path):
    value = data
    for key in path.split("."):
        value = value.get(key) if isinstance(value, dict) else None
    return value


def merge(base, update):
    result = copy.deepcopy(base)
    for key, value in mapping(update, "values").items():
        result[key] = merge(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else copy.deepcopy(value)
    return result


def set_value(data, path, value):
    keys = path.split(".")
    for key in keys[:-1]:
        data = data.setdefault(key, {})
        mapping(data, path)
    data[keys[-1]] = value


def walk(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk(item)


def yaml_file(path):
    return mapping(yaml.load(path.read_text(), Loader=MESH.UniqueKeyLoader), str(path))


def duration_seconds(value):
    """Seconds of a Go duration such as 5m or 1h30m; None for anything else."""
    if not isinstance(value, str):
        return None
    parts = re.findall(r"(\d+(?:\.\d*)?|\.\d+)(ns|us|ms|s|m|h)", value)
    if not parts or "".join(number + unit for number, unit in parts) != value:
        return None
    return sum(float(number) * DURATION_UNITS[unit] for number, unit in parts)


def check_repository_url(url, auth):
    # The marketplace logs this URL and lists it in the catalog that the Portal
    # shows, so it must not carry credentials. Errors never repeat the URL.
    secret = "; keep credentials in the Secret that skillMarketplace.repository.existingSecret names"
    if re.search(r"\s", url):
        raise ValueError("skillMarketplace.repository.url must not contain whitespace")
    if auth == "ssh" and SCP_URL.fullmatch(url):
        return
    parts = urllib.parse.urlsplit(url)
    if (parts.password is not None or (parts.username is not None and parts.scheme != "ssh")
            or parts.query or parts.fragment):
        raise ValueError("skillMarketplace.repository.url must not contain credentials, a query or a fragment" + secret)
    if auth == "ssh":
        if parts.scheme != "ssh" or not parts.hostname:
            raise ValueError("skillMarketplace.repository.auth ssh needs an ssh:// URL or the user@host:path form")
    elif parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"skillMarketplace.repository.auth {auth} needs an https:// URL")


def skill_marketplace(config, platform, *, operator_defaults=None):
    """Platform values of the optional Skill Marketplace, from its own input block."""
    if "skillMarketplace" not in config:
        for field in SKILL_MARKETPLACE_SWITCHES:
            if get_value(config["platform"].get("values", {}), field):
                raise ValueError(f"platform.values.{field} needs the top-level skillMarketplace block, which configures the Skill Marketplace")
        return dict.fromkeys(SKILL_MARKETPLACE_SWITCHES, False)
    block = mapping(config["skillMarketplace"], "skillMarketplace")
    for name in ("repository", "storage"):
        if block.get(name) is None:
            raise ValueError(f"skillMarketplace.{name} is required")
    repository = mapping(block["repository"], "skillMarketplace.repository")
    storage = mapping(block["storage"], "skillMarketplace.storage")
    for name, section in (("skillMarketplace", block), ("skillMarketplace.repository", repository),
                          ("skillMarketplace.storage", storage)):
        unknown = sorted(map(str, set(section) - set(SKILL_MARKETPLACE_FIELDS[name])))
        if unknown:
            raise ValueError(f"{name}.{unknown[0]} is not supported; set other chart values under platform.values.{SKILL_MARKETPLACE}")

    url = required(config, "skillMarketplace.repository.url")
    auth = repository.get("auth")
    if not isinstance(auth, str) or auth not in SKILL_MARKETPLACE_SECRET_KEYS:
        raise ValueError("skillMarketplace.repository.auth must be none, token or ssh")
    check_repository_url(url, auth)
    secret, keys = repository.get("existingSecret"), SKILL_MARKETPLACE_SECRET_KEYS[auth]
    if not keys and secret not in (None, ""):
        raise ValueError("skillMarketplace.repository.existingSecret is used only with auth token or ssh")
    if keys and not (isinstance(secret, str) and re.fullmatch(DNS_SUBDOMAIN, secret)):
        raise ValueError(f"skillMarketplace.repository.auth {auth} needs existingSecret: the name of a Secret in platform.namespace "
                         f"with the {'key' if len(keys) == 1 else 'keys'} {' and '.join(keys)}")
    defaults = (operator_defaults or yaml_file(OPERATOR_VALUES))["skillMarketplace"]["repository"]
    optional = {}
    for field, default in (("ref", ""), ("path", ""), ("syncInterval", defaults["syncInterval"])):
        optional[field] = default if repository.get(field) is None else repository[field]
        if not isinstance(optional[field], str):
            raise ValueError(f"skillMarketplace.repository.{field} must be a string")
    if re.search(r"[\s~^:?*\[\\]", optional["ref"]) or ".." in optional["ref"]:
        raise ValueError("skillMarketplace.repository.ref must name a branch, a tag or a full ref")
    if optional["path"].startswith("/") or ".." in optional["path"]:
        raise ValueError("skillMarketplace.repository.path must be relative to the repository root, without ..")
    seconds = duration_seconds(optional["syncInterval"])
    if seconds is None or seconds < 30:
        raise ValueError("skillMarketplace.repository.syncInterval must be a duration of at least 30s, for example 5m")

    for field in SKILL_MARKETPLACE_FIELDS["skillMarketplace.storage"]:
        required(config, f"skillMarketplace.storage.{field}")
    if not re.fullmatch(r"[a-z0-9]{3,24}", storage["storageAccount"]):
        raise ValueError("skillMarketplace.storage.storageAccount must be 3-24 lowercase letters and digits")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", storage["containerName"]) or "--" in storage["containerName"]:
        raise ValueError("skillMarketplace.storage.containerName must be a Blob container name")
    if not re.fullmatch(DNS_SUBDOMAIN, storage["storageClassName"]):
        raise ValueError("skillMarketplace.storage.storageClassName must be a StorageClass name")
    shared = config.get("sharedSkills") if isinstance(config.get("sharedSkills"), dict) else {}
    if (storage["storageAccount"], storage["containerName"]) == (shared.get("storageAccount"), shared.get("containerName")):
        raise ValueError("skillMarketplace.storage must name a container other than the sharedSkills container: "
                         "the marketplace writes Team releases into its container")

    # The Operator creates the skills claims only in native Sandbox execution,
    # and its chart refuses the marketplace next to a published skills catalog.
    sources = mapping(platform["cetirun-operator"].get("sandboxSources"), "cetirun-operator.sandboxSources")
    if sources.get("enabled") is not True or sources.get("nativeExecution") is not True:
        raise ValueError("skillMarketplace needs native Sandbox execution: set platform.values.cetirun-operator.sandboxSources "
                         "enabled and nativeExecution to true")
    if sources.get("skillsCatalogConfigMapName"):
        raise ValueError("skillMarketplace replaces the published skills catalog: leave "
                         "platform.values.cetirun-operator.sandboxSources.skillsCatalogConfigMapName empty")
    claim = sources.get("skillsClaimName")
    if not isinstance(claim, str) or not re.fullmatch(DNS_LABEL, claim):
        raise ValueError("skillMarketplace needs cetirun-operator.sandboxSources.skillsClaimName, a DNS label: "
                         "the Operator creates that claim in each Agent namespace")

    namespace = config["platform"]["namespace"]
    values = {"enabled": True, "repository.url": url, "repository.auth": auth, "repository.existingSecret": secret if keys else "",
              **{f"repository.{field}": value for field, value in optional.items()},
              **{f"storage.{field}": storage[field] for field in SKILL_MARKETPLACE_FIELDS["skillMarketplace.storage"]}}
    return {**{f"{SKILL_MARKETPLACE}.{field}": value for field, value in values.items()},
            "cetirun-portal.skillMarketplace.enabled": True, "cetirun-portal.skillMarketplace.catalogNamespace": namespace}


def shared_skills(config):
    """The top-level sharedSkills block, or None when the environment file leaves it out.

    The block names the Blob NFS storage of the shared skills volume, which every standard Agent then mounts. Without
    the block, the cluster needs no Blob NFS storage for that volume, for example when its Sandboxes run only on AKS
    Flex nodes that cannot reach Blob NFS.
    """
    if "sharedSkills" not in config:
        return None
    skills = mapping(config["sharedSkills"], "sharedSkills")
    for field in ("storageClassName", "resourceGroup", "storageAccount", "containerName"):
        required(config, "sharedSkills." + field)
    return skills


def observability(config, *, observability_defaults=None, gateway_defaults=None):
    """Platform values of the ADX-Mon collection, of the AI Gateway's content and of the Portal's usage identity, from
    their input block."""
    switch = f"{OBSERVABILITY}.enabled"
    if "observability" not in config:
        raise ValueError("observability is required: ADX-Mon collects the platform's and the Agents' logs, events and "
                         "metrics into Azure Data Explorer. Name the Kusto cluster, its databases and the ingestor identity")
    block = mapping(config["observability"], "observability")
    adx = mapping(block.get("adx", {}), "observability.adx")
    databases = mapping(adx.get("databases", {}), "observability.adx.databases")
    alerter = mapping(block.get("alerter", {}), "observability.alerter")
    content = mapping(block.get("content", {}), "observability.content")
    portal = mapping(block.get("portal", {}), "observability.portal")
    for name, section in (("observability", block), ("observability.adx", adx), ("observability.adx.databases", databases),
                          ("observability.alerter", alerter), ("observability.content", content),
                          ("observability.portal", portal)):
        unknown = sorted(map(str, set(section) - set(OBSERVABILITY_FIELDS[name])))
        if unknown:
            chart = OBSERVABILITY_CHARTS.get(name, OBSERVABILITY)
            raise ValueError(f"{name}.{unknown[0]} is not supported; set other chart values under platform.values.{chart}")
    cluster = required(config, "observability.clusterName")
    if not re.fullmatch(DNS_LABEL, cluster):
        raise ValueError("observability.clusterName must be a DNS label: every row names this CetiRun cluster with it")
    endpoint = required(config, "observability.adx.endpoint")
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", endpoint):
        raise ValueError("observability.adx.endpoint must be the query URI of the Kusto cluster, "
                         "such as https://<name>.<region>.kusto.windows.net, without a path")
    client = required(config, "observability.ingestorClientId")
    if not re.fullmatch(GUID, client):
        raise ValueError("observability.ingestorClientId must be the client ID of the managed identity that the ingestor uses")
    defaults = (observability_defaults or yaml_file(OBSERVABILITY_VALUES))["adx"]["databases"]
    names = {}
    for field in OBSERVABILITY_FIELDS["observability.adx.databases"]:
        names[field] = databases.get(field, defaults[field])
        if not isinstance(names[field], str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,99}", names[field]):
            raise ValueError(f"observability.adx.databases.{field} must be a database name of letters and digits")
    if len(set(names.values())) != len(names):
        raise ValueError("observability.adx.databases must name three databases: Agent logs need readers of their own")
    values = {switch: True, f"{OBSERVABILITY}.clusterName": cluster, f"{OBSERVABILITY}.adx.endpoint": endpoint,
              f"{OBSERVABILITY}.ingestor.clientId": client,
              **{f"{OBSERVABILITY}.adx.databases.{field}": name for field, name in names.items()}}
    if "alerter" in block:
        receiver = required(config, "observability.alerter.endpoint")
        if not re.fullmatch(r"https?://[^/?#\s]+(?:/[^?#\s]*)?", receiver) or receiver.endswith("/"):
            raise ValueError("observability.alerter.endpoint must be the base URL of the service that receives the alerts, "
                             "such as https://alerts.example.com, without a trailing slash")
        alerter_client = required(config, "observability.alerter.clientId")
        if not re.fullmatch(GUID, alerter_client):
            raise ValueError("observability.alerter.clientId must be the client ID of the managed identity that the alerter uses")
        destination = alerter.get("destination", "")
        if not isinstance(destination, str):
            raise ValueError("observability.alerter.destination must be a string")
        values.update({f"{OBSERVABILITY}.alerter.endpoint": receiver, f"{OBSERVABILITY}.alerter.clientId": alerter_client,
                       f"{OBSERVABILITY}.alerter.destination": destination})
    if "content" in block:
        # The AI Gateway's prompts and responses, in the same Kusto cluster. The
        # spend log in PostgreSQL then keeps none.
        content_client = required(config, "observability.content.clientId")
        if not re.fullmatch(GUID, content_client):
            raise ValueError("observability.content.clientId must be the client ID of the managed identity with which the "
                             "AI Gateway writes its content")
        database = content.get("database", (gateway_defaults or yaml_file(AI_GATEWAY_VALUES))["content"]["adx"]["database"])
        if not isinstance(database, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,99}", database):
            raise ValueError("observability.content.database must be a database name of letters and digits")
        if database in names.values():
            raise ValueError("observability.content.database must be a database of its own: it holds every prompt and "
                             "response, and needs readers of its own")
        values.update({"cetirun-ai-gateway.content.enabled": True, "cetirun-ai-gateway.content.clusterName": cluster,
                       "cetirun-ai-gateway.content.clientId": content_client,
                       "cetirun-ai-gateway.content.adx.endpoint": endpoint,
                       "cetirun-ai-gateway.content.adx.database": database})
    if "portal" in block:
        # The Portal's usage report reads the AI Gateway usage of this cluster
        # from the logs database. Kusto grants a role on a whole database, so
        # the database holds the data of this cluster alone while the identity
        # has the role; the Portal checks for rows of another cluster at start.
        portal_client = required(config, "observability.portal.clientId")
        if not re.fullmatch(GUID, portal_client):
            raise ValueError("observability.portal.clientId must be the client ID of the managed identity with which the "
                             "Portal reads the usage of this cluster")
        values.update({"cetirun-portal.usage.enabled": True, "cetirun-portal.usage.clusterName": cluster,
                       "cetirun-portal.usage.adx.endpoint": endpoint,
                       "cetirun-portal.usage.adx.database": names["logs"],
                       "cetirun-portal.usage.adx.clientId": portal_client})
    return values


def resource_name(value, *, label=False, limit=253):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                    for part in value.split(".")) and (not label or "." not in value))


def object_uid(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value))


def nonzero_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)).lower() == value.lower() and UUID(value).int != 0
    except (ValueError, AttributeError):
        return False


def forbidden_api_address(address):
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified


def in_cluster_api_server(server):
    """Whether server is the HTTPS origin of the in-cluster kubernetes Service."""
    try:
        parsed = urlsplit(server)
        return parsed.scheme == "https" and parsed.hostname in IN_CLUSTER_API_HOSTS and (parsed.port or 443) == 443
    except (TypeError, ValueError, AttributeError):
        return False


def cetiadmin_deployment_defaults(config, operator):
    """Fill the CetiAdmin inputs that the environment file leaves out and that this deployment knows or can read.

    CetiAdmin reads the namespaces that the deployment installs or uses: the platform, Istio and kube-system. An
    explicit list, also [], stays. The API audience and the API addresses come from the target before the first
    write; until then, the offline render uses placeholders. The addresses come from the default/kubernetes Service,
    so they are read only when CetiAdmin uses that Service as its API server. Returns the kubernetes fields to read
    from the target.
    """
    admin = operator.get("cetiadmin")
    if not isinstance(admin, dict) or admin.get("enabled") is not True:
        return []
    if get_value(config, "platform.values.cetirun-operator.cetiadmin.platformReadNamespaces") is None:
        admin["platformReadNamespaces"] = list(dict.fromkeys((
            config["platform"]["namespace"], config["istio"]["namespace"], config["istio"]["controlPlaneNamespace"],
            config["istio"]["ingressNamespace"], "kube-system")))
    access = admin.get("kubernetes")
    if not isinstance(access, dict):
        return []
    fields = []
    if access.get("apiAudience") in (None, ""):
        access["apiAudience"] = CETIADMIN_TARGET_AUDIENCE
        fields.append("apiAudience")
    if access.get("apiEgressCIDRs") in (None, []) and in_cluster_api_server(access.get("apiServer")):
        access["apiEgressCIDRs"] = [CETIADMIN_TARGET_CIDR]
        fields.append("apiEgressCIDRs")
    return fields


NFS_CSI_PROVISIONER = "nfs.csi.k8s.io"
BLOB_CSI_DRIVER = "blob.csi.azure.com"
NON_CSI_PROVISIONERS = frozenset({
    "k8s.io/minikube-hostpath",
    "rancher.io/local-path",
})
PLATFORM_JSON_MAX_BYTES = 512 * 1024
LABEL_VALUE = re.compile(r"^(?:[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)?$")


def parse_strict_json_object(raw, label):
    """Reject duplicate keys and explicit nulls, as the Operator does for platform.json."""
    def reject_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{label} contains duplicate JSON key {key!r}")
            result[key] = value
        return result

    try:
        parsed = json.loads(raw, object_pairs_hook=reject_duplicates)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"{label} is invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} must be a JSON object")
    pending = [parsed]
    while pending:
        item = pending.pop()
        if item is None:
            raise ValueError(f"{label} must not contain null values")
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return parsed


def _registration_available(registration, label):
    if not isinstance(registration, dict):
        raise ValueError(f"{label} must be an object")
    available = registration.get("Available", False)
    if type(available) is not bool:
        raise ValueError(f"{label} Available must be a boolean")
    return available


def _validate_allowed_home_storage_classes(allowed, label):
    if not isinstance(allowed, list) or len(allowed) == 0:
        raise ValueError(f"{label} requires at least one approved HOME StorageClass")
    seen = set()
    names = []
    for name in allowed:
        if not isinstance(name, str) or not re.fullmatch(DNS_SUBDOMAIN, name):
            raise ValueError(f"{label} contains an invalid StorageClass name")
        if name in seen:
            raise ValueError(f"{label} contains duplicate StorageClass {name}")
        seen.add(name)
        names.append(name)
    return names


def platform_storage_class_requirements(document):
    """Return (required_storage_classes, required_pins) for Available=true registrations/pools in platform.json.

    Aligns with Go sandboxplatform/sandbox LookupResult.AllowsHomeStorageClass:
    - Validates the platform.json v1/v2 inventory envelope (allowing valid empty inventories).
    - An Available=true default registration omitting allowedHomeStorageClasses can use any
      approved class in storageClasses, so all approved classes are included.
    - Available=true default registrations with explicit allowedHomeStorageClasses and
      Available=true named pools stay scoped to their own listed classes.
    - Omitted or false availability never requires a live class lookup for that target.
    - Every required Sandbox StorageClass must carry a complete (UID, Provisioner) pin in
      storageClasses.
    """
    if not isinstance(document, dict):
        raise ValueError("platform.json must be a JSON object")
    version = document.get("version")
    if version not in ("v1", "v2"):
        raise ValueError("platform.json requires version v1 or v2")
    maps = ("registrations", "platforms", "runtimeClasses", "storageClasses")
    if set(document) - {"version", "pools", *maps}:
        raise ValueError("platform.json contains unsupported fields")
    for field in maps:
        if not isinstance(document.get(field), dict):
            raise ValueError(f"platform.json requires {field} object")
    if version == "v1" and "pools" in document:
        raise ValueError("platform.json named pools require platform version v2")
    pools = document.get("pools", {})
    if not isinstance(pools, dict):
        raise ValueError("platform.json pools must be an object")

    raw_pins = document["storageClasses"]
    for sc_name in raw_pins:
        if not isinstance(sc_name, str) or not re.fullmatch(DNS_SUBDOMAIN, sc_name):
            raise ValueError(f"platform.json storageClasses contains invalid StorageClass name {sc_name!r}")

    required = set()
    unrestricted_default_available = False
    for kind, registration in document["registrations"].items():
        label = f"platform.json registration {kind!r}"
        available = _registration_available(registration, label)
        if "allowedHomeStorageClasses" not in registration:
            unrestricted_default_available |= available
            continue
        if version == "v1":
            raise ValueError("platform.json default registration allowedHomeStorageClasses requires platform version v2")
        allowed = _validate_allowed_home_storage_classes(
            registration["allowedHomeStorageClasses"], f"{label} allowedHomeStorageClasses")
        if available:
            required.update(allowed)

    for pool_name, pool in pools.items():
        label = f"platform.json pool {pool_name!r}"
        if not isinstance(pool, dict):
            raise ValueError(f"{label} must be an object")
        registration = pool.get("registration")
        available = _registration_available(registration, f"{label} registration")
        if "allowedHomeStorageClasses" in registration:
            raise ValueError(f"{label} registration must use pool allowedHomeStorageClasses")
        allowed = _validate_allowed_home_storage_classes(
            pool.get("allowedHomeStorageClasses"), f"{label} allowedHomeStorageClasses")
        if available:
            required.update(allowed)

    if unrestricted_default_available:
        required.update(raw_pins.keys())

    required_pins = {}
    for sc_name in sorted(required):
        pin = raw_pins.get(sc_name)
        if not isinstance(pin, dict):
            raise ValueError(f"Required Sandbox StorageClass {sc_name} is missing its pin in platform.json storageClasses")
        unknown = set(pin) - {"UID", "Provisioner"}
        if unknown:
            raise ValueError(f"platform.json storageClasses.{sc_name} contains unsupported fields: {', '.join(sorted(unknown))}")
        uid = pin.get("UID")
        provisioner = pin.get("Provisioner")
        if (not isinstance(uid, str) or not uid or uid != uid.strip() or not LABEL_VALUE.fullmatch(uid)
                or not isinstance(provisioner, str) or not provisioner or provisioner != provisioner.strip()):
            raise ValueError(
                f"Required Sandbox StorageClass {sc_name} in platform.json requires non-empty UID and Provisioner pins"
            )
        required_pins[sc_name] = (uid, provisioner)
    return sorted(required), required_pins


def validate_cetiadmin(config, operator):
    """Validate deployment inputs without querying identities, credentials or APIs."""
    admin = mapping(operator.get("cetiadmin"), "cetiadmin")
    allowed = set(CETIADMIN_FIELDS) | {"enabled", "legacyDisabledSource", "instanceName", "platformReadNamespaces", "retainedAgentUID", "migrationSource", "hookTimeoutSeconds"}
    if set(admin) - allowed:
        raise ValueError("cetiadmin contains unsupported fields")
    for field, fields in CETIADMIN_FIELDS.items():
        section = mapping(admin.get(field), "cetiadmin." + field)
        if set(section) - fields:
            raise ValueError("cetiadmin." + field + " contains unsupported fields")
    if type(admin.get("enabled")) is not bool:
        raise ValueError("cetiadmin.enabled must be an explicit boolean")
    legacy = admin.get("legacyDisabledSource", False)
    if type(legacy) is not bool or (legacy and admin["enabled"]):
        raise ValueError("cetiadmin.legacyDisabledSource requires a boolean and cetiadmin.enabled=false")
    if not resource_name(admin.get("instanceName"), label=True, limit=44):
        raise ValueError("cetiadmin.instanceName must be a DNS label of at most 44 characters for the cetirun- workload name")
    timeout = admin.get("hookTimeoutSeconds")
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError("cetiadmin.hookTimeoutSeconds must be an integer from 1 to 3600")
    if admin.get("retainedAgentUID") and not object_uid(admin["retainedAgentUID"]):
        raise ValueError("cetiadmin.retainedAgentUID must be an exact existing Agent UID")
    if not admin["enabled"]:
        return
    owner = admin["owner"]
    if (not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", str(owner.get("alias", "")))
            or owner["alias"] != config["ownerAlias"]):
        raise ValueError(
            "CetiAdmin is enabled by default: cetiadmin.owner.alias must match the explicit platform ownerAlias; "
            "configure its owner, budget and API access, or set cetiadmin.enabled=false"
        )
    if not nonzero_uuid(owner.get("tenantID")) or owner["tenantID"].lower() != config["identity"]["tenantId"].lower():
        raise ValueError("cetiadmin.owner.tenantID must match the explicit platform identity.tenantId")
    if not nonzero_uuid(owner.get("objectID")):
        raise ValueError("cetiadmin.owner.objectID requires the real owner's nonzero Entra object UUID")
    model = admin["model"]
    budget = model.get("initialMonthlyBudgetUSD")
    if (not isinstance(budget, str) or not re.fullmatch(r"(0|[1-9][0-9]*)(\.[0-9]{1,6})?", budget)
            or not math.isfinite(float(budget))):
        raise ValueError("cetiadmin.model.initialMonthlyBudgetUSD must be an explicit nonnegative decimal string")
    if len(required({"cetiadmin": admin}, "cetiadmin.model.default")) > 256:
        raise ValueError("cetiadmin.model.default is too long")
    for field in ("model.githubCopilot", "azureWorkloadIdentity.enabled", "sharedSkills.enabled", "monitor.enabled"):
        if type(get_value(admin, field)) is not bool:
            raise ValueError("cetiadmin." + field + " must be a boolean")
    if admin["sharedSkills"]["enabled"] and shared_skills(config) is None:
        raise ValueError("cetiadmin.sharedSkills.enabled needs the top-level sharedSkills block, which names the shared skills storage")
    namespaces = admin.get("platformReadNamespaces", [])
    if not isinstance(namespaces, list) or any(not resource_name(name, label=True, limit=63) for name in namespaces):
        raise ValueError("cetiadmin.platformReadNamespaces must contain valid namespace names")
    access = admin["kubernetes"]
    server = access.get("apiServer")
    try:
        parsed = urlsplit(server)
        if (not isinstance(server, str) or parsed.scheme != "https" or not parsed.hostname
                or parsed.username is not None or parsed.password is not None or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment or parsed.hostname.lower() == "localhost"
                or (parsed.port is not None and parsed.port < 1) or any(char.isspace() for char in server)):
            raise ValueError()
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            address = None
        if address is not None and forbidden_api_address(address):
            raise ValueError()
        origin = (parsed.hostname.lower(), parsed.port or 443)
        target = urlsplit(config["target"]["server"])
        allowed_origins = {(target.hostname.lower(), target.port or 443)} | {(host, 443) for host in IN_CLUSTER_API_HOSTS}
        if origin not in allowed_origins:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValueError("cetiadmin.kubernetes.apiServer must select this target's HTTPS API origin or its in-cluster Service") from None
    audience = access.get("apiAudience")
    if (not isinstance(audience, str) or not audience or any(char.isspace() for char in audience)
            or audience == operator["connectionsMCP"]["audience"]):
        raise ValueError("cetiadmin.kubernetes.apiAudience must be explicit and distinct from the MCP audience")
    if not resource_name(access.get("caConfigMapName")):
        raise ValueError("cetiadmin.kubernetes.caConfigMapName must name the cluster CA ConfigMap")
    cidrs = access.get("apiEgressCIDRs")
    if not isinstance(cidrs, list) or not cidrs:
        if not in_cluster_api_server(server):
            # The addresses behind default/kubernetes need not include another origin, such as a private frontend.
            raise ValueError("cetiadmin.kubernetes.apiEgressCIDRs must list the addresses of cetiadmin.kubernetes.apiServer. "
                             "make deploy reads API addresses only for the in-cluster kubernetes Service")
        raise ValueError("cetiadmin.kubernetes.apiEgressCIDRs requires verified single-host API CIDRs")
    for value in cidrs:
        try:
            prefix = ipaddress.ip_network(value, strict=True) if isinstance(value, str) and "/" in value else None
            if prefix is None or prefix.prefixlen != prefix.max_prefixlen or forbidden_api_address(prefix.network_address):
                raise ValueError()
        except (ValueError, TypeError):
            raise ValueError("cetiadmin.kubernetes.apiEgressCIDRs must be /32 or /128 and exclude loopback, link-local, multicast and unspecified addresses") from None
    runtime = admin["runtime"]
    for field in ("version", "image"):
        if not isinstance(runtime.get(field), str):
            raise ValueError("cetiadmin.runtime." + field + " must be a string")
    version = runtime.get("version") or config["release"]["version"]
    if version != config["release"]["version"]:
        raise ValueError("cetiadmin.runtime.version must match the Operator/runtime release")
    if runtime.get("port") is not None and (type(runtime["port"]) is not int or runtime["port"] != 8642):
        raise ValueError("cetiadmin.runtime.port must match the Hermes profile port 8642")
    image = runtime.get("image", "")
    if image and (image.startswith("-") or any(char.isspace() for char in image)
                  or not (image.endswith(":" + version) or re.search(r"@sha256:[0-9a-f]{64}$", image))):
        raise ValueError("cetiadmin.runtime.image must select the matching version or a qualified digest")
    identity = admin["azureWorkloadIdentity"]
    if identity["enabled"] and not nonzero_uuid(identity.get("clientId")):
        raise ValueError("cetiadmin.azureWorkloadIdentity.clientId must name an existing managed identity")
    monitor = admin["monitor"]
    if monitor.get("deliver") not in ("local", "slack"):
        raise ValueError("cetiadmin.monitor.deliver must be local or slack")
    try:
        if not monitor.get("timezone") or monitor["timezone"] == "Local":
            raise ValueError()
        ZoneInfo(monitor["timezone"])
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise ValueError("cetiadmin.monitor.timezone must be an IANA timezone") from None
    model = monitor.get("model", "")
    if not isinstance(model, str) or len(model) > 256 or any(char.isspace() or ord(char) < 32 for char in model):
        raise ValueError("cetiadmin.monitor.model must name a model, or be empty for model.default")
    if monitor["enabled"]:
        if not isinstance(monitor.get("schedule"), str) or not monitor["schedule"].strip():
            raise ValueError("cetiadmin.monitor.schedule is required")
        if monitor["deliver"] == "slack" and (not isinstance(monitor.get("slackChannel"), str)
                or not re.fullmatch(r"[CG][A-Z0-9]{8,31}", monitor["slackChannel"])
                or not resource_name(monitor.get("slackSecretName"))):
            raise ValueError("cetiadmin.monitor requires an exact Slack channel and existing Secret name")
    if admin.get("migrationSource") is not None:
        source = mapping(admin["migrationSource"], "cetiadmin.migrationSource")
        if set(source) != {"agent", "namespace"}:
            raise ValueError("cetiadmin.migrationSource requires Agent and namespace identities")
        for field in ("agent", "namespace"):
            item = mapping(source[field], "cetiadmin.migrationSource." + field)
            if (set(item) - {"name", "namespace", "uid"} or item.get("namespace")
                    or not resource_name(item.get("name"), label=field == "namespace") or not object_uid(item.get("uid"))):
                raise ValueError("cetiadmin.migrationSource requires exact names and UIDs, not an inferred source")
        if source["agent"]["name"] == admin["instanceName"]:
            raise ValueError("cetiadmin.migrationSource requires a distinct new instanceName and HOME")


def cetiadmin_config_hash(value):
    """Match cetiadmin.Config JSON field order, defaults and omitempty rules."""
    mapping(value, "cetiadmin configuration")
    for section, fields in CETIADMIN_FIELDS.items():
        if section in value and (not isinstance(value[section], dict) or set(value[section]) - fields):
            raise ValueError("cetiadmin configuration has unsupported fields or types")
    defaults = {
        "enabled": True, "instanceName": "cetiadmin", "owner": {"alias": "", "tenantID": "", "objectID": ""},
        "platformReadNamespaces": [],
        "kubernetes": {"apiServer": "https://kubernetes.default.svc", "apiAudience": "", "caConfigMapName": "kube-root-ca.crt", "apiEgressCIDRs": None},
        "model": {"default": "auto", "initialMonthlyBudgetUSD": "", "githubCopilot": False},
        "runtime": {"version": "", "image": "", "port": None},
        "azureWorkloadIdentity": {"enabled": False, "clientId": ""}, "sharedSkills": {"enabled": False},
        "monitor": {"enabled": False, "schedule": "", "timezone": "UTC", "deliver": "local", "slackChannel": "", "slackSecretName": "",
                    "model": ""},
        "retainedAgentUID": "", "migrationSource": None,
    }
    if set(value) - (set(defaults) | {"hookTimeoutSeconds", "legacyDisabledSource"}):
        raise ValueError("cetiadmin configuration has unsupported fields")
    canonical = merge(defaults, {key: item for key, item in value.items() if key not in ("hookTimeoutSeconds", "legacyDisabledSource")})
    namespaces = canonical["platformReadNamespaces"]
    if namespaces is not None and (not isinstance(namespaces, list) or any(not isinstance(name, str) for name in namespaces)):
        raise ValueError("cetiadmin.platformReadNamespaces must be a list of namespace names")
    for section, fields in {"runtime": ("version", "image", "port"),
                            "azureWorkloadIdentity": ("clientId",), "monitor": ("schedule", "slackChannel", "slackSecretName", "model")}.items():
        for field in fields:
            if canonical[section].get(field) in (None, "", []):
                canonical[section].pop(field, None)
    for field in ("platformReadNamespaces", "retainedAgentUID", "migrationSource"):
        if not canonical[field]:
            canonical.pop(field)
    if canonical.get("migrationSource"):
        canonical["migrationSource"] = {
            key: {field: canonical["migrationSource"][key][field] for field in ("name", "namespace", "uid")
                  if canonical["migrationSource"][key].get(field)} for key in ("agent", "namespace")}
    encoded = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    for char in ("<", ">", "&", "\u2028", "\u2029"):
        encoded = encoded.replace(char, "\\u" + format(ord(char), "04x"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def cetiadmin_identity(metadata, expected):
    if (not isinstance(metadata, dict) or not isinstance(expected, dict) or not object_uid(expected.get("uid"))
            or not resource_name(expected.get("name")) or not metadata.get("resourceVersion")
            or metadata.get("deletionTimestamp") or any(metadata.get(key, "") != expected.get(key, "") for key in ("name", "namespace", "uid"))):
        raise ValueError("CetiAdmin identity is missing, replaced or terminating")


def cetiadmin_owned(metadata, agent):
    if not any(owner.get("apiVersion") == "cetirun.microsoft.com/v1alpha1" and owner.get("kind") == "Agent"
               and owner.get("name") == agent["name"] and owner.get("uid") == agent["uid"]
               for owner in metadata.get("ownerReferences", [])):
        raise ValueError("CetiAdmin namespace or ServiceAccount ownership changed")


def validate_cetiadmin_writers(kind, rows):
    for row in rows:
        if not row[0]:
            raise ValueError("CetiAdmin writer identity is unavailable")
        stopped = False
        if kind == "pods":
            stopped = not row[1] and row[2] in ("Succeeded", "Failed")
        elif kind in ("statefulsets", "deployments", "replicasets"):
            stopped = row[1] == "0" and row[2] in ("", "0")
        elif kind == "jobs":
            conditions = json.loads(row[2] or "[]")
            stopped = row[1] in ("", "0") and any(item.get("status") == "True" and item.get("type") in ("Complete", "Failed") for item in conditions)
        elif kind == "cronjobs":
            stopped = row[1] == "true" and not row[2]
        if not stopped:
            raise ValueError("CetiAdmin writers have not stopped: " + kind)


def public_tls_config(config):
    tls = mapping(config.get("publicTLS", {}), "publicTLS")
    PUBLIC_TLS.keys(tls, {"enabled", "dns", "azure", "certManager", "acme", "stateDirectory",
                          "timeoutSeconds", "ingressService", "gatewayName"}, "publicTLS")
    if type(tls.get("enabled", False)) is not bool:
        raise ValueError("publicTLS.enabled must be a boolean")
    if "publicTLS" in config.get("platform", {}).get("values", {}):
        raise ValueError("Use the top-level publicTLS configuration; platform.values.publicTLS is reserved")
    if not tls.get("enabled", False):
        return None
    if os.environ.get("HELM_DRIVER", "secret") not in ("", "secret"):
        raise ValueError("publicTLS requires Helm's Secret storage driver")
    if config.get("istio", {}).get("tlsMode", "external") != "external":
        raise ValueError("Managed publicTLS requires istio.tlsMode=external")
    wildcard = get_value(config, "istio.values.gateway.includeWildcardHost")
    if wildcard is not None and wildcard is not False:
        raise ValueError("Managed publicTLS supports one exact hostname; includeWildcardHost must be false")
    result = {key: tls[key] for key in ("dns", "azure", "certManager", "acme", "stateDirectory", "timeoutSeconds") if key in tls}
    result["target"] = config.get("target", {})
    result["ingress"] = {"namespace": required(config, "istio.ingressNamespace"),
                         "release": required(config, "platform.release"),
                         "releaseNamespace": required(config, "platform.namespace"),
                         "service": tls.get("ingressService", "aks-istio-ingressgateway-external"),
                         "gatewayName": tls.get("gatewayName", "cetirun-acme-http")}
    return PUBLIC_TLS.normalize(result)


def prepare_published_charts(artifacts, scratch):
    """Extract verified chart archives and return chart-name -> chart directory.

    The artifact resolver owns archive/download and digest verification. This
    function deliberately accepts only its lock-shaped result and performs a
    second safe extraction before Helm sees a chart. No chart is rebuilt or
    repackaged by the deployment driver.
    """
    charts = artifacts.get("charts") if isinstance(artifacts, dict) else None
    if not isinstance(charts, dict) or not charts:
        raise ValueError("published artifact lock has no charts")
    roots = {}
    destination = Path(scratch) / "published-charts"
    destination.mkdir(parents=True, exist_ok=True)
    for name, entry in charts.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError(f"published chart {name} has no downloaded archive")
        archive = Path(entry["path"]).resolve()
        if not archive.is_file() or archive.is_symlink():
            raise ValueError(f"published chart {name} archive is unavailable")
        expected_sha = entry.get("sha256")
        if not isinstance(expected_sha, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", expected_sha):
            raise ValueError(f"published chart {name} has no valid archive digest")
        actual_sha = "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(f"published chart {name} archive digest changed")
        artifact_helpers = load_helper("deployment_artifacts.py")
        artifact_helpers._safe_chart_members(archive)
        target = destination / name
        target.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive, "r:gz") as stream:
            base = target.resolve()
            for member in stream.getmembers():
                member_path = (target / member.name).resolve()
                if member_path != base and base not in member_path.parents:
                    raise ValueError(f"published chart {name} contains an unsafe archive path")
                if member.issym() or member.islnk() or member.isdev():
                    raise ValueError(f"published chart {name} contains an unsafe archive entry")
            stream.extractall(target, filter="data")
        candidates = [child for child in target.iterdir() if child.is_dir()]
        if len(candidates) != 1 or not (candidates[0] / "Chart.yaml").is_file():
            raise ValueError(f"published chart {name} archive has an invalid root")
        roots[name] = candidates[0]
    return roots


def published_configuration(path, artifacts, scratch, *, domain=None, registry=None,
                            version=None, coordinate_origins=None):
    """Prepare immutable chart packages and build values from their defaults.

    Returns ``(config, values, chart_roots)`` for :class:`Deployment`. The
    caller must retain the private scratch directory until rendering and Helm
    installation finish.
    """
    roots = prepare_published_charts(artifacts, scratch)
    required_roots = {"cetirun", "cetirun-platform", "cetirun-istio", "cetirun-agent-broker", "cetirun-operator",
                      "cetirun-portal", "cetirun-ai-gateway", "cetirun-connections-mcp", "cetirun-observability"}
    if not required_roots <= roots.keys():
        raise ValueError("published release is missing required chart defaults; no source fallback is permitted")
    lock_registry = artifacts.get("registry")
    lock_version = artifacts.get("version")
    lock_sha = artifacts.get("sourceSHA")
    if not isinstance(lock_registry, str) or not isinstance(lock_version, str) or not re.fullmatch(r"[0-9a-f]{40}", str(lock_sha)):
        raise ValueError("published artifact lock has incomplete release coordinates")
    if registry is not None and registry.rstrip("/") != lock_registry:
        raise ValueError("published registry override conflicts with artifact lock")
    if version is not None and version.lstrip("v") != lock_version:
        raise ValueError("published version override conflicts with artifact lock")
    if isinstance(path, dict):
        source = copy.deepcopy(path)
    else:
        source = yaml_file(path)
    release = source.setdefault("release", {})
    for key, expected in (("registry", lock_registry), ("version", lock_version), ("gitSHA", lock_sha)):
        if release.get(key) not in (None, "", expected):
            raise ValueError(f"environment release.{key} conflicts with artifact lock")
        release[key] = expected
    # Retain optionality from the release inventory.  Published deployments
    # still validate exclusions even though they do not consult the checkout's
    # mutable inventory.
    if any(type(entry.get("optional", False)) is not bool for entry in (artifacts.get("images") or {}).values()):
        raise ValueError("published image optional must be boolean")
    source["_publishedInventory"] = {
        "images": [
            {"name": name, "optional": entry.get("optional", False)}
            for name, entry in sorted((artifacts.get("images") or {}).items())
        ],
        "charts": [{"name": name} for name in sorted((artifacts.get("charts") or {}))],
    }
    # Artifact inventory uses package names; the deployment driver uses logical
    # release names. Keep aliases explicit so no local chart can be selected.
    chart_aliases = {package: logical for logical, package in CHART_PACKAGES.items()}
    logical_roots = {chart_aliases.get(name, name): root for name, root in roots.items()}
    config, values = configuration(source, domain=domain, registry=lock_registry,
                                   version=version, coordinate_origins=coordinate_origins,
                                   chart_roots=logical_roots, published_artifacts=artifacts)
    return config, values, logical_roots


def deployment_charts(config):
    """Infrastructure may own the original standalone Portal release."""
    return {**CHARTS, **({"portal": "app/cetirun-portal/chart"} if "portal" in config else {})}


def bundled_postgresql_enabled(gateway):
    return gateway.get("enabled", True) and gateway["postgresql"]["bundled"]["enabled"]


def active_sandbox_sources(operator):
    sources = mapping(operator.get("sandboxSources", {}), "cetirun-operator.sandboxSources")
    return sources if operator.get("enabled", True) and sources.get("enabled") is True else {}


def configure_portal_sandbox_storage(config, values):
    """Align Portal sandboxStorage with the Operator's selected platform source."""
    pns = config["platform"]["namespace"]
    platform = values["platform"]
    sources = active_sandbox_sources(platform["cetirun-operator"])
    standalone = "portal" in values

    def validate_target(block, requested, prefix, *, active):
        storage_values = mapping(block.get("sandboxStorage", {}), f"{prefix}.sandboxStorage")
        requested_storage = mapping(requested.get("sandboxStorage", {}), f"{prefix}.sandboxStorage")
        if active and sources:
            source_name = sources.get("platformConfigMapName")
            if not isinstance(source_name, str) or not source_name:
                raise ValueError("enabled cetirun-operator.sandboxSources requires platformConfigMapName")
            for field, expected in (("platformNamespace", pns), ("platformConfigMapName", source_name)):
                supplied = requested_storage.get(field, "")
                if supplied not in ("", expected):
                    raise ValueError(f"{prefix}.sandboxStorage.{field} conflicts with the selected Operator platform source")
            block["sandboxStorage"] = {
                "platformNamespace": pns,
                "platformConfigMapName": source_name,
                "defaultStorageClassName": storage_values.get("defaultStorageClassName", ""),
            }
        elif requested_storage.get("platformNamespace") or requested_storage.get("platformConfigMapName"):
            if standalone and prefix == "platform.values.cetirun-portal":
                raise ValueError("platform.values.cetirun-portal.sandboxStorage cannot be set when standalone portal is active")
            raise ValueError("cetirun-portal.sandboxStorage requires enabled cetirun-operator.sandboxSources")

    requested_platform_portal = mapping(config["platform"].get("values", {}).get("cetirun-portal", {}),
                                        "platform.values.cetirun-portal")
    umbrella_active = not standalone and platform["cetirun-portal"].get("enabled", True) is not False
    validate_target(platform["cetirun-portal"], requested_platform_portal,
                    "platform.values.cetirun-portal", active=umbrella_active)
    if standalone:
        requested_standalone = mapping(config["portal"].get("values", {}), "portal.values")
        validate_target(values["portal"], requested_standalone, "portal.values", active=True)


def infrastructure_configuration(path, artifacts, scratch):
    """Compile existing-installation values without selecting Agent runtimes.

    Unlike bootstrap configuration, this consumes the installation's explicit
    topology and runtime settings. Only control-plane image fields are replaced
    by published artifacts. Live guards must still compare the effective
    runtime contract, resource ownership, storage and admission authority.
    """
    config = copy.deepcopy(path) if isinstance(path, dict) else yaml_file(path)
    roots = prepare_published_charts(artifacts, scratch)
    components = ("cetirun-operator", "cetirun-portal", "cetirun-ai-gateway",
                  "cetirun-connections-mcp", "cetirun-observability")
    if not {"cetirun", *CHART_PACKAGES.values(), *components} <= roots.keys():
        raise ValueError("published release is missing required chart defaults; no source fallback is permitted")
    release = config.setdefault("release", {})
    for field, lock_field in (("registry", "registry"), ("version", "version"), ("gitSHA", "sourceSHA")):
        expected = required(artifacts, lock_field)
        if release.get(field) not in (None, "", expected):
            raise ValueError(f"environment release.{field} conflicts with artifact lock")
        release[field] = expected
    RELEASE.coordinates(argparse.Namespace(registry=release["registry"], version=release["version"],
                                           git_sha=release["gitSHA"], chart_namespace="helm"))
    if type(release.get("clientOpenAPIValidation", True)) is not bool:
        raise ValueError("release.clientOpenAPIValidation must be a boolean")
    config["_releaseOrigins"] = {key: "verified artifact lock" for key in ("registry", "version")}
    config["_infrastructureOnly"] = True
    config["_publishedInventory"] = {
        "images": [{"name": name, "optional": entry.get("optional", False)}
                   for name, entry in artifacts.get("images", {}).items()],
        "charts": [{"name": name} for name in artifacts["charts"]],
    }
    validate_excluded_images(config)
    for field in ("target.context", "target.cluster", "target.server", "target.clusterUID", "domain",
                  "istio.revision", "istio.controlPlaneNamespace", "istio.controlPlaneDeployment",
                  "istio.ingressNamespace", "istio.ingressDeployment", "istio.ingressServiceAccount", "istio.meshConfigMap"):
        required(config, field)
    if not re.fullmatch(r"https://[^\s/?#@]+", config["target"]["server"]):
        raise ValueError("target.server must be an HTTPS Kubernetes API origin without embedded credentials")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z0-9-]+", config["domain"]):
        raise ValueError("domain must be a hostname, without a scheme or path")
    if config.get("instances") or config.get("publicTLS", {}).get("enabled"):
        raise ValueError("Instance operations and public TLS bootstrap are outside infrastructure deployment")
    if config["istio"].get("mode", "manage") not in ("manage", "external"):
        raise ValueError("istio.mode must be manage or external")
    if config["istio"].get("tlsMode", "external") not in ("external", "retain"):
        raise ValueError("istio.tlsMode must be external or retain")
    specs = deployment_charts(config)
    for name in specs:
        for field in ("release", "namespace"):
            if not resource_name(required(config, f"{name}.{field}")):
                raise ValueError(f"{name}.{field} must be a DNS label")
    if len({config[name]["namespace"] for name in specs}) != len(specs):
        raise ValueError("Infrastructure releases require separate namespaces")
    logical_roots = {name: roots[chart_package(name)] for name in specs}
    logical_roots.update({name: root for name, root in roots.items() if name not in CHART_PACKAGES.values()})
    values = {name: merge(yaml_file(logical_roots[name] / "values.yaml"), config[name].get("values", {}))
              for name in specs}
    platform = values["platform"]
    for component in components:
        platform[component] = merge(yaml_file(roots[component] / "values.yaml"), platform.get(component, {}))
    operator = platform["cetirun-operator"]
    # Global coordinates override explicit runtime chart settings in the
    # Operator helpers. Require explicit runtime selection and clear only the
    # shared release coordinates, including nested subchart globals.
    for field in ("repoURL", "version"):
        required(config, f"platform.values.cetirun-operator.cetirun.chart.{field}")
    runtime_digest = get_value(config, "platform.values.cetirun-operator.cetirun.chart.digest")
    if not isinstance(runtime_digest, str) or (runtime_digest and not re.fullmatch(r"sha256:[0-9a-f]{64}", runtime_digest)):
        raise ValueError("Retained runtime chart requires an explicit digest setting (empty retains version-only selection)")
    for block in (platform, *(platform[name] for name in components), values["broker"],
                  *([values["portal"]] if "portal" in values else [])):
        block.setdefault("global", {}).update(registry="", version="")
    control_images = [("broker", "cetirun-agent-broker")]
    control_images.extend(("platform", name) for name in components if name != OBSERVABILITY)
    if "portal" in values:
        control_images.append(("portal", "cetirun-portal"))
    for logical, component in control_images:
        block = platform[component] if logical == "platform" else values[logical]
        reference = required(artifacts, f"images.{component}.reference")
        identity = _repository_digest(reference)
        if identity is None or identity[0] != release["registry"] + "/" + component:
            raise ValueError(f"published control-plane image {component} does not match the artifact lock")
        block["image"].update(repository=identity[0], tag=release["version"], digest=identity[1])
    if "portal" in values and platform["cetirun-portal"]["enabled"] is not False:
        raise ValueError("Standalone Portal requires cetirun-portal.enabled=false in the umbrella release")
    if not operator["enabled"]:
        raise ValueError("Infrastructure deployment requires the existing Operator; removal is a separate operation")
    if config.get("modelRouting", {"mode": "preserve"}) != {"mode": "preserve"}:
        raise ValueError("Infrastructure deployment requires modelRouting.mode=preserve")
    config["modelRouting"] = {"mode": "preserve"}
    observation = config.get("observability")
    if observation is not None:
        if observation == {"enabled": False}:
            if platform[OBSERVABILITY]["enabled"]:
                raise ValueError("observability.enabled conflicts with platform values")
        else:
            if "portal" in values and isinstance(observation, dict) and "portal" in observation:
                raise ValueError("observability.portal sets the usage values of the platform release's Portal, which the "
                                 "standalone Portal release replaces. Set usage under portal.values, with an identity "
                                 "whose federated credential names that release's namespace and service account")
            for field, value in observability(config, observability_defaults=yaml_file(roots[OBSERVABILITY] / "values.yaml"),
                                              gateway_defaults=yaml_file(roots["cetirun-ai-gateway"] / "values.yaml")).items():
                # As in a complete deployment, a usage value that the
                # environment also sets under platform.values must agree.
                supplied = get_value(config["platform"].get("values", {}), field)
                if field.startswith("cetirun-portal.usage.") and supplied is not None and supplied != value:
                    raise ValueError(f"platform.values.{field} conflicts with observability.portal")
                set_value(platform, field, value)
    # Optional topology/features are retained, not turned on by publishing a
    # new release. Their required references and TLS are checked after render.
    raw_custom = operator["customRuntime"]
    defaults = yaml_file(roots["cetirun-operator"] / "values.yaml")
    if set(raw_custom) - set(defaults["customRuntime"]):
        raise ValueError("customRuntime contains fields unsupported by the published Operator")
    for field in ("storageClass", "storageSize", "accessMode"):
        required(raw_custom, field)
    if shared_skills(config) is None and get_value(operator, "cetirun.helmValues.skills.shared"):
        raise ValueError("platform.values.cetirun-operator.cetirun.helmValues.skills.shared needs the top-level sharedSkills "
                         "block, which names the StorageClass of the shared skills volume")
    ai = platform["cetirun-ai-gateway"]
    audiences = {
        operator.get("connectionsMCP", {}).get("audience"),
        platform.get("cetirun-connections-mcp", {}).get("workloadTokenAudience"),
        values["broker"].get("workloadTokenAudience"),
    }
    if len(audiences) != 1 or None in audiences:
        raise ValueError("Operator, MCP and Broker workload token audiences must match")
    retained = config["platform"].get("postgresqlStorage")
    if bundled_postgresql_enabled(ai):
        persistence = ai["postgresql"]["bundled"]["persistence"]
        required(persistence, "size")
        if retained is not None:
            if (set(retained) != {"mode", "storageClassName"} or retained.get("mode") != "retain-default"
                    or not resource_name(retained.get("storageClassName")) or persistence.get("storageClass") != ""):
                raise ValueError("retain-default requires the retained PVC class and an explicit empty claim-template storageClass")
        else:
            required(persistence, "storageClass")
    elif retained is not None:
        raise ValueError("postgresqlStorage requires an enabled bundled Gateway database")
    if ai["providerCredentials"].get("inline"):
        raise ValueError("Provider credentials must use an existing Secret")
    for entry in ai["models"]:
        key = entry.get("litellm_params", {}).get("api_key")
        if key is not None and not re.fullmatch(r"os\.environ/[A-Za-z_][A-Za-z0-9_]*", str(key)):
            raise ValueError("Model api_key must reference a provider Secret environment variable")
    tls = platform.get("publicTLS", {})
    if tls.get("bootstrapOnly"):
        raise ValueError("Infrastructure deployment cannot enter certificate bootstrap mode")
    configure_portal_sandbox_storage(config, values)
    config["_source"] = copy.deepcopy(config)
    return config, values, logical_roots


def _pin_published_images(value, images):
    """Replace first-party tag references with the resolver's immutable pins."""
    def reference_for(name):
        entry = images.get(name)
        reference = entry.get("reference") if isinstance(entry, dict) else None
        if not isinstance(reference, str) or not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", reference):
            raise ValueError(f"published image {name} is not immutable")
        return reference

    def image_name(repository):
        if not isinstance(repository, str):
            return None
        base = repository.rsplit("/", 1)[-1]
        return base.split("@", 1)[0].split(":", 1)[0] if base else None

    def scalar_image(item):
        name = image_name(item)
        return reference_for(name) if name in images else item

    if isinstance(value, dict):
        repository = value.get("repository")
        name = image_name(repository)
        if name in images:
            reference = reference_for(name)
            image, digest = reference.split("@", 1)
            image_repository, image_tag = image.rsplit(":", 1)
            result = {key: _pin_published_images(item, images) for key, item in value.items()
                      if key not in ("repository", "tag", "digest")}
            result.update(repository=image_repository, tag=image_tag, digest=digest)
            return result
        return {key: (scalar_image(item) if key == "image" and isinstance(item, str)
                      else _pin_published_images(item, images)) for key, item in value.items()}
    if isinstance(value, list):
        return [_pin_published_images(item, images) for item in value]
    if not isinstance(value, str):
        return value
    return value


def _repository_digest(reference):
    """Return an image's full repository and digest, ignoring an optional tag."""
    if not isinstance(reference, str) or "@" not in reference:
        return None
    repository, digest = reference.rsplit("@", 1)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        return None
    last = repository.rsplit("/", 1)[-1]
    if ":" in last:
        repository = repository.rsplit(":", 1)[0]
    return repository, digest


def _image_repository(reference):
    """Return an image repository after removing an optional tag or digest."""
    if not isinstance(reference, str) or not reference.strip() or any(char.isspace() for char in reference):
        return None
    repository = reference.split("@", 1)[0]
    last = repository.rsplit("/", 1)[-1]
    if ":" in last:
        repository = repository.rsplit(":", 1)[0]
    return repository


def validate_mesh_configmap(document, service, *, published=False):
    """Validate the existing mesh contract without changing the cluster."""
    try:
        patch, changed = MESH.configmap_patch(document, service)
    except RuntimeError as error:
        if published:
            raise ValueError("Istio mesh ConfigMap does not already contain the required OAuth2 provider and headers") from error
        raise
    if published and changed:
        raise ValueError("Istio mesh ConfigMap does not already contain the required OAuth2 provider and headers")
    return patch, changed


def configuration(path, *, domain=None, registry=None, version=None, coordinate_origins=None,
                  chart_roots=None, published_artifacts=None, internal_only=False):
    config = copy.deepcopy(path) if isinstance(path, dict) else yaml_file(path)
    if type(internal_only) is not bool:
        raise ValueError("internal_only must be a boolean")
    if internal_only and mapping(config.get("publicTLS", {}), "publicTLS").get("enabled", False):
        raise ValueError("--internal-only cannot be combined with publicTLS.enabled=true")
    config["_internalOnly"] = internal_only
    chart_roots = chart_roots or {}
    release = config.setdefault("release", {})
    if not isinstance(release, dict):
        raise ValueError("release must be an object")
    origins = config.setdefault("_releaseOrigins", {})
    for key, override in (("registry", registry), ("version", version)):
        if override is not None:
            origins[key] = (coordinate_origins or {}).get(key, "explicit override")
        else:
            origins.setdefault(key, "environment file" if key in release else "source default")
    if registry is not None:
        release["registry"] = registry.rstrip("/")
    if version is not None:
        release["version"] = version
    release.setdefault("registry", RELEASE.VERSIONS.DEFAULT_REGISTRY)
    release.setdefault("version", RELEASE.VERSIONS.top_level_yaml(ROOT / "app/cetirun-chart/Chart.yaml", "version"))
    source = copy.deepcopy(config)
    tls_config = public_tls_config(config)
    if tls_config:
        resolved = domain or tls_config["dns"].get("domain")
        if resolved and config.get("domain") and config["domain"] != resolved:
            raise ValueError("domain does not match the publicTLS hostname")
        config["domain"] = resolved or config.get("domain") or "pending-public-tls.example.invalid"
    for field in ("target.context", "target.cluster", "target.server", "target.clusterUID",
                  "release.registry", "release.version", "release.gitSHA", "domain", "identityRealm", "ownerAlias",
                  "istio.namespace", "istio.release", "istio.revision", "istio.controlPlaneNamespace",
                  "istio.controlPlaneDeployment", "istio.ingressNamespace", "istio.ingressDeployment",
                  "istio.ingressServiceAccount", "istio.meshConfigMap", "broker.namespace", "broker.release",
                  "platform.namespace", "platform.release"):
        required(config, field)
    RELEASE.coordinates(argparse.Namespace(registry=config["release"]["registry"], version=config["release"]["version"],
                                           git_sha=config["release"]["gitSHA"], chart_namespace="helm"))
    if type(config["release"].get("clientOpenAPIValidation", True)) is not bool:
        raise ValueError("release.clientOpenAPIValidation must be a boolean")
    release_inventory(config)
    if not re.fullmatch(r"https://[^\s/?#@]+", config["target"]["server"]):
        raise ValueError("target.server must be an HTTPS Kubernetes API origin without embedded credentials")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z0-9-]+", config["domain"]):
        raise ValueError("domain must be a hostname, without a scheme or path")
    for name in CHARTS:
        for field in ("namespace", "release"):
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", config[name][field]):
                raise ValueError(f"{name}.{field} must be a DNS label")
    if len({config[name]["namespace"] for name in CHARTS}) != 3:
        raise ValueError("Istio, Broker credentials, and platform/MCP require separate namespaces")
    if config["istio"].get("mode", "manage") not in ("manage", "external"):
        raise ValueError("istio.mode must be manage or external")
    if config["istio"].get("tlsMode", "external") not in ("external", "retain"):
        raise ValueError("istio.tlsMode must be external or retain for an existing chart-owned certificate")
    if config.get("instances"):
        raise ValueError("Arbitrary Instance creation is not part of this deployment; configure CetiAdmin through cetirun-operator.cetiadmin")
    agent_identity_enabled = config.get("identity", {}).get("agentIdentityEnabled", True)
    if type(agent_identity_enabled) is not bool:
        raise ValueError("identity.agentIdentityEnabled must be an explicit boolean")
    for field in ("tenantId", "portalClientId", "encryptionClientId", "keyVaultKeyUrl"):
        required(config, f"identity.{field}")
    for field in ("blueprintClientId", "authorizationClientId"):
        if agent_identity_enabled:
            required(config, f"identity.{field}")
    for field in ("customRuntime.storageClass", "customRuntime.storageSize", "customRuntime.accessMode"):
        required(config, f"platform.values.cetirun-operator.{field}")
    persistence_path = "platform.values.cetirun-ai-gateway.postgresql.bundled.persistence"
    required(config, persistence_path + ".size")
    retained_storage = config["platform"].get("postgresqlStorage")
    if retained_storage is not None:
        retained_storage = mapping(retained_storage, "platform.postgresqlStorage")
        if (set(retained_storage) != {"mode", "storageClassName"}
                or retained_storage.get("mode") != "retain-default"
                or not resource_name(retained_storage.get("storageClassName"))):
            raise ValueError("platform.postgresqlStorage requires mode=retain-default and the retained PVC's storageClassName")
        if get_value(config, persistence_path + ".storageClass") != "":
            raise ValueError("retain-default requires an explicit empty PostgreSQL persistence.storageClass to preserve the existing claim template")
    else:
        required(config, persistence_path + ".storageClass")
    raw_custom = get_value(config, "platform.values.cetirun-operator.customRuntime")
    if type(raw_custom.get("fsGroup")) is not int or not 1 <= raw_custom["fsGroup"] <= 2147483647:
        raise ValueError("customRuntime.fsGroup must explicitly name the qualified non-root storage group")
    operator_defaults = yaml_file(Path(chart_roots.get("cetirun-operator", OPERATOR_VALUES.parent)) / "values.yaml")
    unknown = sorted(set(raw_custom) - set(operator_defaults["customRuntime"]))
    if unknown:
        note = " Every approved Custom image uses the AI Gateway binding." if REMOVED_CUSTOM_FIELDS & set(unknown) else ""
        raise ValueError("Remove " + ", ".join(f"customRuntime.{field}" for field in unknown) + " from the environment file: "
                         "the Operator stops at startup on a customRuntime field that it does not know." + note)

    values = {name: merge(yaml_file(Path(chart_roots.get(name, ROOT / chart)) / "values.yaml"), config[name].get("values", {}))
              for name, chart in CHARTS.items()}
    platform = values["platform"]
    for component in ("operator", "portal", "ai-gateway", "connections-mcp", "observability"):
        key = f"cetirun-{component}"
        component_root = chart_roots.get(key)
        if component_root is None:
            component_root = ROOT / f"app/{key}/chart"
        platform[key] = merge(yaml_file(Path(component_root) / "values.yaml"), platform.get(key, {}))
    pns, bns, ins = (config[name]["namespace"] for name in ("platform", "broker", "istio"))
    identity, registry, version = config["identity"], config["release"]["registry"], config["release"]["version"]
    domain, revision = config["domain"], config["istio"]["revision"]
    operator_enabled = platform["cetirun-operator"]["enabled"]
    if type(operator_enabled) is not bool:
        raise ValueError("cetirun-operator.enabled must be a boolean")
    if not operator_enabled and (get_value(config, "platform.values.cetirun-operator.cetiadmin.enabled") is not False
            or get_value(config, "platform.values.global.portalChat.enabled") is not False):
        raise ValueError("Operator removal requires explicit cetiadmin.enabled=false and global.portalChat.enabled=false after retained shutdown")
    # The Portal can offer only StorageClasses pinned by the same selected
    # platform source as the Operator. Deployment input may choose a UI
    # preference, but must not redirect that source or invent an approval.
    configure_portal_sandbox_storage(config, values)
    gateway = f"{config['istio']['ingressNamespace']}/cetirun-gateway"
    broker_http = f"http://cetirun-agent-broker.{bns}.svc.cluster.local:8080"
    assignments = {
        "istio": {"domain": domain, "clientId": identity["portalClientId"], "tenantId": identity["tenantId"],
                  "gateway.namespace": config["istio"]["ingressNamespace"],
                  "egress.namespace": config["istio"]["controlPlaneNamespace"],
                  "portalAuth.clusterHost": f"cetirun-portal.{pns}.svc.cluster.local",
                  "portalAuth.mtls.enabled": True,
                  "portalAuth.mtls.serverIdentity": f"spiffe://cluster.local/ns/{pns}/sa/{platform['cetirun-portal']['serviceAccount']['name']}"},
        "broker": {"image.repository": f"{registry}/cetirun-agent-broker", "image.tag": version,
                   "tls.enabled": True, "istio.sidecarInjection": True, "istio.revision": revision,
                   "portal.namespace": pns, "operator.namespace": pns, "toolService.namespace": pns,
                   "agentIdentity.portalOrigin": f"https://{domain}", "agentIdentity.portalBaseUrl": f"https://{domain}",
                   "agentIdentity.redirectUri": f"https://{domain}/api/v1/connections/callback"},
        "platform": {"global.registry": registry, "global.version": version,
                     "global.portalChat.enabled": operator_enabled, "global.portalChat.identityRealm": config["identityRealm"],
                     **({} if published_artifacts else {
                         "global.memoryContext.image": f"{registry}/cetirun-memory-context:{version}"
                     }),
                     "istio.enabled": True, "istio.oauth2Proxy.namespace": ins,
                     "cetirun-operator.namespace": pns, "cetirun-operator.domainSuffix": domain,
                     "cetirun-operator.istioRevision": revision, "cetirun-operator.istioGateway": gateway,
                     "cetirun-operator.cetirun.helmValues.networkPolicy.istioIngressNamespace": config["istio"]["ingressNamespace"],
                     "cetirun-operator.customRuntime.enabled": True, "cetirun-operator.memoryContext.enabled": True,
                     "cetirun-operator.sandboxAdmission.enabled": True, "cetirun-operator.sandboxAdmission.enforce": True,
                     "cetirun-operator.connectionsMCP.url": f"https://cetirun-connections-mcp.{pns}.svc.cluster.local/mcp",
                     "cetirun-operator.connectionsMCP.brokerNamespace": bns,
                     "cetirun-operator.connectionsMCP.brokerServiceAccount": values["broker"]["serviceAccount"]["name"] or "cetirun-agent-broker",
                     "cetirun-operator.agentIdentity.enabled": agent_identity_enabled,
                     "cetirun-operator.agentIdentity.brokerURL": broker_http,
                     "cetirun-operator.agentIdentity.tenantId": identity["tenantId"],
                     "cetirun-portal.istio.host": domain, "cetirun-portal.istio.gateway": gateway,
                     "cetirun-portal.istio.gatewayNamespace": config["istio"]["ingressNamespace"],
                     "cetirun-portal.istio.gatewayServiceAccount": config["istio"]["ingressServiceAccount"],
                     "cetirun-portal.istio.internalAuthMTLS": True,
                     "cetirun-portal.aiGateway.catalogNamespace": pns,
                     "cetirun-portal.features.agentToolsEnabled": True, "cetirun-portal.features.agentIdentityEnabled": agent_identity_enabled,
                     "cetirun-portal.features.allowedAgentTypes": ["hermes", "openclaw", "custom"],
                     "cetirun-portal.agentIdentity.tenantId": identity["tenantId"],
                     "cetirun-portal.agentIdentity.portalClientId": identity["portalClientId"],
                     "cetirun-portal.agentIdentity.brokerURL": broker_http, "cetirun-portal.agentTools.brokerURL": broker_http,
                     "cetirun-connections-mcp.enabled": True,
                     "cetirun-connections-mcp.image.repository": f"{registry}/cetirun-connections-mcp",
                     "cetirun-connections-mcp.image.tag": version,
                     "cetirun-connections-mcp.broker.baseURL": f"https://cetirun-agent-broker.{bns}.svc.cluster.local",
                     "cetirun-connections-mcp.istio.brokerNamespace": bns,
                     "cetirun-connections-mcp.istio.controlPlaneNamespace": config["istio"]["controlPlaneNamespace"],
                     "cetirun-connections-mcp.istio.sidecarInjection": True, "cetirun-connections-mcp.istio.revision": revision,
                     "cetirun-connections-mcp.portal.baseURL": f"https://{domain}"},
    }
    for field in ("tenantId", "encryptionClientId", "keyVaultKeyUrl"):
        assignments["broker"][f"agentIdentity.{field}"] = identity[field]
    if agent_identity_enabled:
        assignments["platform"]["cetirun-operator.agentIdentity.blueprintClientId"] = identity["blueprintClientId"]
        for field in ("blueprintClientId", "authorizationClientId"):
            assignments["broker"][f"agentIdentity.{field}"] = identity[field]
    assignments["broker"]["identityModes.azureAgent.enabled"] = agent_identity_enabled
    assignments["broker"]["identityModes.microsoftDelegated.enabled"] = agent_identity_enabled
    if not agent_identity_enabled:
        assignments["platform"]["cetirun-operator.agentIdentity.cleanupEnabled"] = False
    operator_defaults = yaml_file(Path(chart_roots.get("cetirun-operator", OPERATOR_VALUES.parent)) / "values.yaml")
    observability_defaults = yaml_file(Path(chart_roots.get("cetirun-observability", OBSERVABILITY_VALUES.parent)) / "values.yaml")
    gateway_defaults = yaml_file(Path(chart_roots.get("cetirun-ai-gateway", AI_GATEWAY_VALUES.parent)) / "values.yaml")
    assignments["platform"].update(skill_marketplace(config, platform, operator_defaults=operator_defaults))
    assignments["platform"].update(observability(config, observability_defaults=observability_defaults,
                                                  gateway_defaults=gateway_defaults))
    for name, fields in assignments.items():
        for field, value in fields.items():
            supplied = get_value(config[name].get("values", {}), field)
            if field == "global.memoryContext.image" and supplied:
                value = supplied
            elif supplied is not None and supplied != value:
                raise ValueError(f"{name}.values.{field} conflicts with the complete deployment inputs")
            set_value(values[name], field, value)

    operator, portal, ai, mcp = (platform[f"cetirun-{name}"] for name in ("operator", "portal", "ai-gateway", "connections-mcp"))
    runtime_values = mapping(operator["cetirun"]["helmValues"], "cetirun.helmValues")
    for section in (runtime_values, runtime_values.get("hermes", {}), runtime_values.get("openclaw", {})):
        if isinstance(section, dict) and "image" in section:
            raise ValueError("Remove primary image overrides from cetirun.helmValues; publish trusted runtime chart image pins and use spec.agent.image or cetiadmin.runtime.image")
    for valueset, standard in ((values["broker"], "cetirun-agent-broker"), (ai, "cetirun-ai-gateway"), (mcp, "cetirun-connections-mcp")):
        if valueset.get("fullnameOverride") not in (None, "", standard):
            raise ValueError(f"The complete deployment requires the {standard} Service name")
    values["broker"]["portal"]["serviceAccount"] = portal["serviceAccount"]["name"]
    values["broker"]["operator"]["serviceAccount"] = operator["serviceAccount"]["name"]
    values["broker"]["toolService"]["serviceAccount"] = mcp["serviceAccount"]["name"]
    operator["sandboxAdmission"]["portalServiceAccount"] = portal["serviceAccount"]["name"]
    if len({operator["connectionsMCP"]["audience"], mcp["workloadTokenAudience"], values["broker"]["workloadTokenAudience"]}) != 1:
        raise ValueError("Operator, MCP and Broker workload token audiences must match")
    runtime_lists = (operator["connectionsMCP"]["runtimeTypes"], portal["agentTools"]["runtimeTypes"], values["broker"]["toolService"]["runtimeTypes"])
    for runtimes in runtime_lists:
        if not isinstance(runtimes, list) or not runtimes or any(runtime not in ("hermes", "openclaw", "custom") for runtime in runtimes) or len(runtimes) != len(set(runtimes)):
            raise ValueError("MCP runtimeTypes must be nonempty lists of distinct supported runtimes")
    if any(set(runtimes) != set(runtime_lists[0]) for runtimes in runtime_lists[1:]):
        raise ValueError("Operator connectionsMCP.runtimeTypes, Portal agentTools.runtimeTypes and Broker toolService.runtimeTypes must match")
    if values["istio"]["oauth2Proxy"]["mode"] != "entra-id":
        raise ValueError("The complete Agent Identity deployment requires Entra ID; local-oidc cannot supply Broker identity")
    required(values["istio"], "allowedGroups")
    if values["istio"].get("cookieSecret") or values["istio"]["tls"].get("enabled") or values["istio"]["tls"].get("key"):
        raise ValueError("Use existing Gateway TLS and cookie Secrets, not inline cookieSecret or tls material")
    if bns == platform["global"]["registryCredentialNamespace"]:
        raise ValueError("Registry credentials must not share the Broker credential namespace")
    for component in ("operator", "portal", "ai-gateway", "connections-mcp"):
        if component != "operator" and platform[f"cetirun-{component}"].get("enabled", True) is not True:
            raise ValueError(f"The default deployment requires cetirun-{component}.enabled=true")
    if agent_identity_enabled and not values["broker"]["identityModes"]["microsoftDelegated"]["enabled"]:
        raise ValueError("Agent Identity mode requires the Broker Auth SDK")
    required(values["broker"], "tls.secretName")
    for field in ("tls.secretName", "broker.clientTLSSecretName"):
        required(mcp, field)
    for field in ("sandboxAdmission.tlsSecretName", "sandboxAdmission.caBundle", "connectionsMCP.caSecretName", "azure.clientId"):
        required(operator, field)
    if not operator["sandboxAdmission"]["adminUsers"] and not operator["sandboxAdmission"]["adminGroups"]:
        raise ValueError("Explicit Kubernetes admission administrators are required")
    custom = operator["customRuntime"]
    if not custom["approvedImages"] or any(not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", image) for image in custom["approvedImages"]):
        raise ValueError("Custom runtime requires explicitly qualified approvedImages pinned by digest")
    if len(custom["approvedImages"]) > 64:
        raise ValueError("Custom runtime approvedImages cannot contain more than 64 images")
    skills = shared_skills(config)
    operator["cetirun"]["helmValues"]["skills"] = {**skills, "shared": True} if skills is not None else {"shared": False}
    provider_identity = mapping(ai.get("providerIdentity", {}), "providerIdentity")
    if type(provider_identity.get("enabled", False)) is not bool:
        raise ValueError("providerIdentity.enabled must be an explicit boolean")
    if provider_identity.get("enabled") and not nonzero_uuid(provider_identity.get("clientId")):
        raise ValueError("providerIdentity.clientId must name an existing managed identity")
    provider_fields = ("auth.masterKey.existingSecret", "auth.saltKey.existingSecret",
                       "auth.adminUI.passwordSecret.existingSecret", "redis.passwordSecret.existingSecret")
    for field in provider_fields:
        required(ai, field)
    if not provider_identity.get("enabled"):
        required(ai, "providerCredentials.existingSecret")
    if ai["providerCredentials"].get("inline"):
        raise ValueError("Provider credentials must use an existing Secret")
    operator["aiGateway"]["masterKeySecret"] = {"name": ai["auth"]["masterKey"]["existingSecret"], "key": ai["auth"]["masterKey"]["key"]}
    if not ai["postgresql"]["bundled"]["enabled"] or not ai["redis"]["bundled"]["enabled"]:
        raise ValueError("This deployment manages bundled PostgreSQL and Valkey; external database migration needs a separate plan")
    models = {entry.get("model_name"): entry for entry in ai["models"]}
    routing = mapping(config.get("modelRouting", {}), "modelRouting")
    mode = routing.get("mode", "auto")
    if set(routing) - {"mode"} or mode not in ("auto", "direct"):
        raise ValueError("modelRouting.mode must be auto or direct")
    if mode == "direct":
        if not models or any(name in ("auto", "decision-1") for name in models):
            raise ValueError("Direct model routing requires configured models without auto or decision-1")
        if any(not isinstance(entry.get("litellm_params", {}).get("model"), str)
               or not entry["litellm_params"]["model"]
               or entry["litellm_params"]["model"].startswith("auto_router/")
               or entry.get("model_info", {}).get("mode") not in (None, "", "chat", "completion", "responses")
               for entry in ai["models"]):
            raise ValueError("Direct model routing requires callable models without classifiers or auto routers")
        admin = operator["cetiadmin"]
        if admin["enabled"] and admin["model"]["default"] not in models:
            raise ValueError("Direct model routing requires cetiadmin.model.default to name a configured model")
    else:
        auto = models.get("auto", {}).get("litellm_params", {})
        router = auto.get("complexity_router_config", {})
        decision_name = router.get("jev_classifier_config", {}).get("deployment_name")
        if (auto.get("model") != "auto_router/complexity_router" or router.get("classifier_type") != "jev"
                or decision_name != "decision-1" or decision_name not in models):
            raise ValueError("models must configure auto with the existing jev classifier and logical decision-1 deployment")
        # LiteLLM load-balances every backing deployment with this logical name.
        for decision in (entry for entry in ai["models"] if entry.get("model_name") == decision_name):
            decision_model = decision.get("litellm_params", {}).get("model", "")
            if (not isinstance(decision_model, str) or not decision_model.startswith(("azure_ai/", "openai/"))
                    or decision.get("model_info", {}).get("base_model") not in ("azure_ai/Microsoft-Decision-1", "azure_ai/Microsoft-Decision-1.1")
                    or decision.get("model_info", {}).get("mode") != "evaluation"):
                raise ValueError("the classifier needs an explicit azure_ai/<deployment> or openai/<proxy-model>, a supported Microsoft-Decision base_model and evaluation mode. "
                                 "LiteLLM prices the model only by that name, and the Operator does not offer an unpriced classifier to auto")
            decision_params = decision["litellm_params"]
            if decision["model_info"]["base_model"] == "azure_ai/Microsoft-Decision-1.1":
                limit = decision["model_info"].get("max_input_tokens")
                if type(limit) is not int or limit <= 0:
                    raise ValueError("Microsoft-Decision-1.1 requires a positive integer model_info.max_input_tokens")
                for key in ("input_cost_per_token", "output_cost_per_token"):
                    value = decision_params.get(key)
                    if type(value) not in (int, float) or not 0 <= value <= sys.float_info.max:
                        raise ValueError(f"Microsoft-Decision-1.1 requires a finite nonnegative litellm_params.{key}")
            if not decision_model.split("/", 1)[1].strip("/ \t\r\n") or any(c.isspace() for c in decision_model):
                raise ValueError("decision-1 requires a real deployment or proxy model name")
            required(decision_params, "api_base")
            if not (provider_identity.get("enabled") and decision_model.startswith("azure_ai/")):
                required(decision_params, "api_key")
            if "api_version" in decision_params:
                required(decision_params, "api_version")
        if set(router.get("tiers", {})) != {"SIMPLE", "MEDIUM", "COMPLEX", "REASONING"}:
            raise ValueError("auto requires explicit SIMPLE, MEDIUM, COMPLEX and REASONING tiers")
    for entry in ai["models"]:
        params = entry.get("litellm_params", {})
        if provider_identity.get("enabled") and not ai["providerCredentials"].get("existingSecret"):
            if any(isinstance(value, str) and value.startswith("os.environ/") for value in params.values()):
                raise ValueError("provider inputs using os.environ require providerCredentials.existingSecret")
        if "api_key" not in params and provider_identity.get("enabled"):
            if str(params.get("model", "")).startswith("auto_router/"):
                continue
            if str(params.get("model", "")).startswith(("azure_ai/", "azure/")):
                continue
            raise ValueError("providerIdentity requires an api_key for non-Azure models")
        if "api_key" in params and not re.fullmatch(r"os\.environ/[A-Za-z_][A-Za-z0-9_]*", str(params["api_key"])):
            raise ValueError("Model api_key must reference a provider Secret environment variable")
    config["_cetiadminTargetInputs"] = cetiadmin_deployment_defaults(config, operator)
    validate_cetiadmin(config, operator)
    if operator["cetiadmin"]["enabled"]:
        owner_id = operator["cetiadmin"]["owner"]["objectID"].lower()
        portal["admins"]["objectIDs"] = sorted(set([*portal["admins"]["objectIDs"], owner_id]))
    validate_excluded_images(config)
    if tls_config:
        values["platform"].update(PUBLIC_TLS.chart_values(tls_config, config["domain"], production=True, bootstrap=False))
        values["istio"]["tls"]["enabled"] = False
        values["istio"]["gateway"]["includeWildcardHost"] = False
    config["_source"] = source
    if published_artifacts:
        runtime_digest = published_artifacts.get("charts", {}).get("cetirun", {}).get("digest")
        if not isinstance(runtime_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", runtime_digest):
            raise ValueError("published runtime chart has no immutable manifest digest")
        supplied_digest = get_value(config["platform"].get("values", {}), "cetirun-operator.cetirun.chart.digest")
        if supplied_digest not in (None, "", runtime_digest):
            raise ValueError("runtime chart digest override conflicts with the artifact lock")
        set_value(values["platform"], "cetirun-operator.cetirun.chart.digest", runtime_digest)
        images = published_artifacts.get("images", {})
        if not isinstance(images, dict) or not images:
            raise ValueError("published artifact lock has no images")
        # CetiAdmin is a separately retained workload. Preserve its explicit
        # qualified pin; basename matching must not silently replace it with
        # the platform release image.
        cetiadmin_image = get_value(config.get("platform", {}).get("values", {}),
                                    "cetirun-operator.cetiadmin.runtime.image")
        if cetiadmin_image:
            basename = cetiadmin_image.rsplit("/", 1)[-1].split("@", 1)[0].split(":", 1)[0]
            locked = images.get(basename)
            if locked and _repository_digest(cetiadmin_image) != _repository_digest(locked.get("reference")):
                raise ValueError("cetirun-operator.cetiadmin.runtime.image conflicts with the published artifact lock")
        # Published runtime charts own their Memory pin. A platform-wide
        # override would affect Agents on other chart versions too. Reject it
        # before image rewriting, regardless of repository, digest or spelling.
        for path in ("global.memoryContext.image", "cetirun-operator.memoryContext.image"):
            if get_value(values["platform"], path):
                raise ValueError(f"{path} is unsupported in published deployments; use the runtime chart's Memory pin")
        approved = get_value(values["platform"], "cetirun-operator.customRuntime.approvedImages")
        original_approved = copy.deepcopy(approved) if isinstance(approved, list) else None
        # Runtime chart helmValues are explicit operator-owned overrides.  Do
        # not rewrite their initContainers/helpers by matching image
        # basenames: those images may intentionally belong to an older or
        # separately approved runtime.  The published chart itself is already
        # pinned by its immutable archive and remains covered by the rendered
        # image audit.
        runtime_helm_values = get_value(
            values, "platform.cetirun-operator.cetirun.helmValues"
        )
        original_runtime_helm_values = (
            copy.deepcopy(runtime_helm_values)
            if isinstance(runtime_helm_values, dict) else None
        )
        if isinstance(approved, list):
            for supplied in approved:
                if not isinstance(supplied, str) or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", supplied):
                    raise ValueError("published custom runtime images must be qualified by digest")
        values = _pin_published_images(values, images)
        # Approvals authorize Agent images independently from rollout artifacts.
        # The Operator uses exact membership, so keep every supplied spelling.
        if original_approved is not None:
            set_value(values, "platform.cetirun-operator.customRuntime.approvedImages", original_approved)
        if original_runtime_helm_values is not None:
            set_value(values, "platform.cetirun-operator.cetirun.helmValues", original_runtime_helm_values)
        if cetiadmin_image:
            set_value(values, "platform.cetirun-operator.cetiadmin.runtime.image", cetiadmin_image)
    return config, values


def release_inventory(config):
    published = config.get("_publishedInventory")
    if isinstance(published, dict):
        excluded = set(config.get("release", {}).get("excludeImages", []))
        result = {}
        for kind in ("images", "charts"):
            entries = published.get(kind, [])
            normalized = [copy.deepcopy(entry) for entry in entries]
            result[kind] = [
                entry for entry in normalized
                if kind != "images" or entry.get("name") not in excluded
            ]
            for entry in result[kind]:
                entry.setdefault("path", "")
        return result
    return RELEASE.selected_inventory(RELEASE.inventory(), config["release"].get("excludeImages", []))


def image_references(value, name):
    if isinstance(value, dict):
        return any(image_references(item, name) for item in value.values())
    if isinstance(value, list):
        return any(image_references(item, name) for item in value)
    return isinstance(value, str) and re.search(r"(?:^|/)" + re.escape(name) + r"(?:[:@]|$)", value) is not None


def validate_excluded_images(config):
    excluded = set(config["release"].get("excludeImages", []))
    published = config.get("_publishedInventory")
    if isinstance(published, dict):
        entries = {entry["name"]: entry for entry in published.get("images", [])}
        for name in excluded:
            entry = entries.get(name)
            if entry is None:
                raise ValueError(f"excludeImages names an unknown image: {name}")
            if entry.get("optional", False) is not True:
                raise ValueError(f"excludeImages can only exclude optional images: {name}")
    references = copy.deepcopy(config)
    references["release"].pop("excludeImages", None)
    # This is availability metadata, not a configured image consumer.
    references.pop("_publishedInventory", None)
    for name in excluded:
        if image_references(references, name):
            raise ValueError(f"release.excludeImages excludes image still referenced by the deployment: {name}")


class Deployment:
    def __init__(self, config, values, scratch, *, published_artifacts=None, chart_roots=None):
        self.config, self.values, self.scratch = config, values, scratch
        self.chart_specs = deployment_charts(config)
        self.published_artifacts = published_artifacts
        self.chart_roots = chart_roots or {}
        self.documents, self.files, self.charts = {}, {}, {}
        self.bootstrap_documents = []
        self.existing_releases, self.namespaces = set(), {}
        self.mesh_uid = None
        self.cetiadmin_stop_pin = None
        self.cetiadmin_migration_receipt = None
        # The CetiAdmin API inputs that this deployment read from the target, kept across repeated preflights.
        self.cetiadmin_target_inputs = {}
        self.ingress = None
        self.defer_public_tls = False
        self.retained_database_pin = None
        # Only immutable references can reuse a successful registry inspection.
        # Tags and chart versions are mutable and are checked on every preflight.
        self.verified_image_digests = set()

    def run(self, command, *, env=None, input_text=None, allowed_exits=()):
        if env is None and self.config["target"].get("kubeconfig"):
            env = {**os.environ, "KUBECONFIG": self.config["target"]["kubeconfig"]}
            if self.config.get("publicTLS", {}).get("enabled"):
                env["HELM_DRIVER"] = "secret"
        result = subprocess.run(command, cwd=ROOT, env=env, input=input_text, text=True, capture_output=True)
        if result.returncode and result.returncode not in allowed_exits:
            # Name the step, but do not echo Helm-rendered Secrets or external tool response bodies.
            # Only the offline render reports the chart's own refusal.
            refusals = CHART_REFUSAL.findall(result.stderr or "") if list(map(str, command[:2])) == ["helm", "template"] else []
            reason = "".join(f"; {template}: {message.strip()}" for template, message in refusals)
            raise DeploymentCommandError(
                f"{step(command)} failed with exit {result.returncode}{reason}; deployment did not complete", command)
        return result.stdout

    def kubectl(self, *args, input_text=None):
        return self.run(["kubectl", "--context", self.config["target"]["context"], "--request-timeout=15s", *args], input_text=input_text)

    def helm(self, *args):
        return self.run(["helm", "--kube-context", self.config["target"]["context"], *args])

    def resource(self, kind, name, namespace=""):
        args = ["get", kind, name, "--ignore-not-found", "-o", "jsonpath={.metadata}"]
        if namespace:
            args += ["--namespace", namespace]
        raw = self.kubectl(*args)
        return json.loads(raw) if raw.strip() else None

    def selected_fields(self, kind, name, fields, namespace=""):
        projection = "jsonpath=" + "".join("{." + field + '}{"\\n"}' for field in fields)
        args = ["get", kind, name, "-o", projection]
        if namespace:
            args += ["--namespace", namespace]
        rows = self.kubectl(*args).removesuffix("\n").split("\n")
        if len(rows) != len(fields):
            raise ValueError("CetiAdmin selected fields could not be read safely")
        return rows

    def selected_rows(self, kind, fields, namespace="", all_namespaces=False):
        projection = 'jsonpath={range .items[*]}' + '{"\\t"}'.join("{." + field + "}" for field in fields) + '{"\\n"}{end}'
        args = ["get", kind, "-o", projection]
        if all_namespaces:
            args += ["--all-namespaces"]
        elif namespace:
            args += ["--namespace", namespace]
        rows = [row.split("\t") for row in self.kubectl(*args).splitlines()]
        if any(len(row) != len(fields) for row in rows):
            raise ValueError("CetiAdmin selected list fields could not be read safely")
        return rows

    def cetiadmin_binding(self):
        namespace = self.config["platform"]["namespace"]
        binding_name = "cetiadmin-binding-" + hashlib.sha256((namespace + "/" + CETIADMIN_SOURCE).encode()).hexdigest()[:24]
        source, checkpoint = self.resource("configmap", CETIADMIN_SOURCE, namespace), self.resource("configmap", binding_name, namespace)
        if not source or not checkpoint:
            raise ValueError("CetiAdmin requires its retained source and installation checkpoint; absence is not stopped")
        for metadata, name in ((source, CETIADMIN_SOURCE), (checkpoint, binding_name)):
            cetiadmin_identity(metadata, {"name": name, "namespace": namespace, "uid": metadata.get("uid")})
        annotations = source.get("annotations", {})
        if (annotations.get("meta.helm.sh/release-name"), annotations.get("meta.helm.sh/release-namespace")) != (self.config["platform"]["release"], namespace):
            raise ValueError("CetiAdmin source belongs to another release")
        raw = self.selected_fields("configmap", CETIADMIN_SOURCE, (r"data.config\.json",), namespace)[0]
        saved = self.selected_fields("configmap", binding_name, (r"data.binding\.json",), namespace)[0]
        try:
            current, state = json.loads(raw), json.loads(saved)
            cetiadmin_identity(source, state["source"])
            digest = cetiadmin_config_hash(current)
            if (type(state.get("schemaVersion")) is not int or state["schemaVersion"] != 1 or "hookTimeoutSeconds" in current
                    or any(field in state for field in ("targets", "readNamespaces", "accessHash"))
                    or state.get("configHash") != digest
                    or cetiadmin_config_hash(state["configuration"]) != digest
                    or checkpoint.get("annotations", {}).get(CETIADMIN_SOURCE_UID) != source["uid"]
                    or (state.get("recordUID") and state["recordUID"] != checkpoint["uid"])):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise ValueError("CetiAdmin source/configuration/checkpoint binding is not current") from None
        return source, checkpoint, current, state

    def cetiadmin_agent(self, identity):
        if not resource_name(identity.get("name")) or not object_uid(identity.get("uid")) or identity.get("namespace"):
            raise ValueError("CetiAdmin Agent identity is not an exact cluster-scoped name and UID")
        metadata = self.resource("agent", identity.get("name", ""))
        cetiadmin_identity(metadata, identity)
        fields = self.selected_fields("agent", identity["name"], CETIADMIN_AGENT_FIELDS)
        return metadata, {"suspended": fields[0] == "true", "phase": fields[1], "accessUrl": fields[2],
                          "request": json.loads(fields[3] or "null"), "maintenance": json.loads(fields[4] or "null")}

    def check_cetiadmin_writers(self, namespace):
        for kind, fields in CETIADMIN_WRITER_FIELDS.items():
            validate_cetiadmin_writers(kind, self.selected_rows(kind, fields, namespace))

    def check_cetiadmin_grants(self, account):
        username = "system:serviceaccount:" + account["namespace"] + ":" + account["name"]
        for kind in ("rolebindings", "clusterrolebindings"):
            for namespace, encoded in self.selected_rows(kind, ("metadata.namespace", "subjects"), all_namespaces=kind == "rolebindings"):
                for subject in json.loads(encoded or "[]"):
                    if ((subject.get("kind") == "ServiceAccount" and subject.get("name") == account["name"]
                         and (subject.get("namespace") or namespace) == account["namespace"])
                            or (subject.get("kind") == "User" and subject.get("name") == username)):
                        raise ValueError("CetiAdmin management access has not been revoked")

    def check_cetiadmin_maintenance(self):
        fields = ("metadata.generation", "spec.suspended", "spec.helm.maintenance", "status.helmMaintenance")
        for generation, suspended, raw_request, raw_maintenance in self.selected_rows("agents.cetirun.microsoft.com", fields):
            request, maintenance = json.loads(raw_request or "null"), json.loads(raw_maintenance or "null")
            if request is not None or (maintenance is not None and (maintenance.get("phase") != "Released"
                    or (suspended == "true" and str(maintenance.get("observedGeneration")) != generation))):
                raise ValueError("CetiAdmin target Helm maintenance is unresolved")
        markers = tuple(r"metadata.annotations.cetirun\.microsoft\.com/helm-maintenance-" + key
                        for key in ("agent", "agent-uid", "request-id"))
        if any(any(row) for row in self.selected_rows("namespaces", markers)):
            raise ValueError("CetiAdmin target still has a maintenance startup block")

    def check_cetiadmin_migration(self):
        self.cetiadmin_migration_receipt = None
        admin = self.values["platform"]["cetirun-operator"]["cetiadmin"]
        source = admin.get("migrationSource") if admin["enabled"] else None
        if not source:
            return
        metadata, observation = self.cetiadmin_agent(source["agent"])
        namespace = self.resource("namespace", source["namespace"]["name"])
        cetiadmin_identity(namespace, source["namespace"])
        cetiadmin_owned(namespace, source["agent"])
        runtime, account, gateway = self.selected_fields("agent", source["agent"]["name"],
            ("spec.agent.type", "spec.helm.values.serviceAccount.name", "status.aiGateway"))
        model = json.loads(gateway or "null")
        if (runtime not in ("hermes", "openclaw") or not observation["suspended"] or observation["phase"] != "Suspended"
                or observation["accessUrl"] or observation["request"] is not None
                or (observation["maintenance"] is not None and observation["maintenance"].get("phase") != "Released")
                or (model is not None and (model.get("blocked") is not True or model.get("routed", False)))):
            raise ValueError("CetiAdmin migration source must have confirmed retained suspension, blocked model access and resolved maintenance")
        self.check_cetiadmin_writers(namespace["name"])
        if account:
            if not resource_name(account, label=True):
                raise ValueError("CetiAdmin migration source ServiceAccount is invalid")
            sa = self.resource("serviceaccount", account, namespace["name"])
            cetiadmin_identity(sa, {"name": account, "namespace": namespace["name"], "uid": (sa or {}).get("uid")})
            self.check_cetiadmin_grants({"name": account, "namespace": namespace["name"]})
            self.cetiadmin_migration_receipt = metadata

    def check_cetiadmin_stopped(self, *, configuration=None):
        source, checkpoint, current, state = self.cetiadmin_binding()
        desired = copy.deepcopy(configuration if configuration is not None else
                                self.values["platform"]["cetirun-operator"]["cetiadmin"])
        desired["runtime"]["version"] = desired["runtime"].get("version") or self.config["release"]["version"]
        if (current.get("enabled") is not False or state.get("phase") != "Disabled" or state.get("hold") is not True
                or state.get("pendingCreate") or state.get("creation") or state.get("bootstrapReleasePending")
                or cetiadmin_config_hash(desired) != state["configHash"]):
            raise ValueError("CetiAdmin disable must already be confirmed for this unchanged configuration")
        operator = self.resource("deployment", "cetirun-operator", source["namespace"])
        if not operator or operator.get("deletionTimestamp") or not operator.get("uid"):
            raise ValueError("CetiAdmin stop requires the current Operator to remain available")
        replicas, raw_status, image, source_name = self.selected_fields("deployment", "cetirun-operator",
            ("spec.replicas", "status", 'spec.template.spec.containers[?(@.name=="manager")].image',
             'spec.template.spec.containers[?(@.name=="manager")].env[?(@.name=="CETIRUN_CETIADMIN_CONFIG_MAP")].value'), source["namespace"])
        status = json.loads(raw_status or "{}")
        if (not replicas.isdecimal() or int(replicas) < 1 or operator.get("generation", 0) < 1
                or status.get("observedGeneration") != operator["generation"]
                or any(status.get(field) != int(replicas) for field in ("updatedReplicas", "readyReplicas", "availableReplicas"))
                or not image or image != state.get("operatorImage") or source_name != CETIADMIN_SOURCE):
            raise ValueError("CetiAdmin stop requires the current Operator image and rollout to be Ready")
        self.check_cetiadmin_maintenance()
        agent, namespace, account = (state.get(field) or {} for field in ("agent", "namespace", "serviceAccount"))
        if agent.get("uid"):
            _, observation = self.cetiadmin_agent(agent)
            if observation["accessUrl"]:
                raise ValueError("CetiAdmin retained suspension and route shutdown are not confirmed")
            if namespace.get("uid"):
                if observation["phase"] != "Suspended":
                    raise ValueError("CetiAdmin retained suspension is not confirmed")
                if not resource_name(namespace.get("name"), label=True):
                    raise ValueError("CetiAdmin namespace identity is invalid")
                ns = self.resource("namespace", namespace["name"])
                cetiadmin_identity(ns, namespace)
                cetiadmin_owned(ns, agent)
                if account.get("namespace") != namespace["name"] or not resource_name(account.get("name"), label=True):
                    raise ValueError("CetiAdmin ServiceAccount namespace is not bound")
                sa = self.resource("serviceaccount", account.get("name", ""), namespace["name"])
                cetiadmin_identity(sa, account)
                cetiadmin_owned(sa, agent)
                self.check_cetiadmin_grants(account)
                self.check_cetiadmin_writers(namespace["name"])
            elif not observation["suspended"] or state.get("bootstrapped") or account.get("uid") or state.get("resources"):
                raise ValueError("CetiAdmin partial installation has unconfirmed resources")
        elif state.get("bootstrapped") or state.get("resources") or account.get("uid") or namespace.get("uid"):
            raise ValueError("CetiAdmin has unconfirmed retained identities")
        pin = (source["uid"], source["resourceVersion"], checkpoint["uid"], state["configHash"])
        if self.cetiadmin_stop_pin is not None and self.cetiadmin_stop_pin != pin:
            raise ValueError("CetiAdmin source or installation changed since preflight")
        for metadata in (source, checkpoint):
            latest = self.resource("configmap", metadata["name"], metadata["namespace"])
            if not latest or any(latest.get(field) != metadata.get(field) for field in ("uid", "resourceVersion")):
                raise ValueError("CetiAdmin stop observation changed during readback")
        self.cetiadmin_stop_pin = pin

    def check_cetiadmin_api_access(self):
        """Read the CetiAdmin API inputs that the environment file leaves out, and verify the audience, before any write."""
        if self.config.get("_infrastructureOnly"):
            return
        admin = get_value(self.values, "platform.cetirun-operator.cetiadmin")
        if not isinstance(admin, dict) or admin.get("enabled") is not True:
            return
        access, fields = admin["kubernetes"], self.config.get("_cetiadminTargetInputs") or []
        read = False
        if "apiEgressCIDRs" in fields and access["apiEgressCIDRs"] == [CETIADMIN_TARGET_CIDR]:
            access["apiEgressCIDRs"] = self.cetiadmin_target_inputs.get("apiEgressCIDRs") or self.api_server_addresses()
            read = True
        if "apiAudience" in fields and access["apiAudience"] == CETIADMIN_TARGET_AUDIENCE:
            access["apiAudience"] = self.cetiadmin_target_inputs.get("apiAudience") or self.api_server_issuer()
            read = True
        self.verify_api_audience(access["apiAudience"], from_issuer="apiAudience" in fields)
        self.cetiadmin_target_inputs.update(apiAudience=access["apiAudience"], apiEgressCIDRs=list(access["apiEgressCIDRs"]))
        if read:
            validate_cetiadmin(self.config, self.values["platform"]["cetirun-operator"])
            print(f"CetiAdmin API access from the target: audience {access['apiAudience']}, "
                  f"API addresses {', '.join(access['apiEgressCIDRs'])}", flush=True)
            # The upgrades use the values files of the render.
            self.render()

    def api_server_addresses(self):
        """The addresses of the API servers in the EndpointSlices of default/kubernetes, as single-host CIDRs."""
        raw = self.kubectl("get", "endpointslices", "--namespace", "default", "--selector",
                           "kubernetes.io/service-name=kubernetes", "-o", "json")
        cidrs = set()
        try:
            for item in json.loads(raw)["items"]:
                if item.get("addressType") not in ("IPv4", "IPv6"):
                    continue
                for endpoint in item.get("endpoints") or []:
                    if (endpoint.get("conditions") or {}).get("ready") is False:
                        continue
                    for value in endpoint.get("addresses") or []:
                        address = ipaddress.ip_address(value)
                        if forbidden_api_address(address):
                            raise ValueError()
                        cidrs.add(ipaddress.ip_network(f"{address}/{address.max_prefixlen}"))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError("The EndpointSlices of the default/kubernetes Service hold no usable API server address; "
                             "set cetiadmin.kubernetes.apiEgressCIDRs") from None
        if not cidrs:
            raise ValueError("The EndpointSlices of the default/kubernetes Service hold no ready API server address; "
                             "set cetiadmin.kubernetes.apiEgressCIDRs")
        return [str(cidr) for cidr in sorted(cidrs, key=lambda cidr: (cidr.version, cidr.network_address))]

    def api_server_issuer(self):
        """The service account issuer that the API server publishes, the candidate audience of CetiAdmin's token."""
        raw = self.kubectl("get", "--raw", "/.well-known/openid-configuration")
        try:
            issuer = json.loads(raw)["issuer"]
            parsed = urlsplit(issuer)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None
                    or parsed.query or parsed.fragment or any(char.isspace() for char in issuer)):
                raise ValueError()
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError("The API server publishes no usable service account issuer; "
                             "set cetiadmin.kubernetes.apiAudience") from None
        return issuer

    def verify_api_audience(self, audience, *, from_issuer):
        """Ask the API server to review a ten-minute token of the default ServiceAccount for audience.

        Without its own audiences, a TokenReview checks the token against the audiences of the API server, as a
        request with the token does. The token is neither stored nor shown.
        """
        token = self.kubectl("create", "token", "default", "--namespace", "default", "--audience", audience,
                             "--duration", "10m").strip()
        review = json.dumps({"apiVersion": "authentication.k8s.io/v1", "kind": "TokenReview", "spec": {"token": token}})
        if self.config["release"].get("clientOpenAPIValidation", True):
            answer = self.kubectl("create", "-f", "-", "-o", "json", input_text=review)
        else:
            # As the Team probe does: the fixed collection with strict server validation, and no client schema.
            answer = self.kubectl("create", "--raw", "/apis/authentication.k8s.io/v1/tokenreviews?fieldValidation=Strict",
                                  "-f", "-", input_text=review)
        try:
            status = json.loads(answer)["status"]
        except (ValueError, KeyError, TypeError):
            status = {}
        if (isinstance(status, dict) and status.get("authenticated") is True
                and (status.get("user") or {}).get("username") == "system:serviceaccount:default:default"):
            return
        error = status.get("error") if isinstance(status, dict) else None
        reason = ""
        if isinstance(error, str) and error.strip() and token not in error:
            reason = ": " + " ".join(error.split())[:300]
        if from_issuer:
            raise ValueError(f"The API server does not accept a ServiceAccount token for the issuer of the cluster, {audience}"
                             f"{reason}. Set cetiadmin.kubernetes.apiAudience to an audience that it accepts")
        raise ValueError(f"The API server does not accept a ServiceAccount token for cetiadmin.kubernetes.apiAudience{reason}")

    def check_operator_removal_controls(self):
        # CetiAdmin shutdown cannot authorize removal of independent governance.
        for kind, name in (("ValidatingWebhookConfiguration", "cetirun-sandbox-admission"),
                           ("ValidatingWebhookConfiguration", "cetirun-sandbox-pods"),
                           ("ValidatingWebhookConfiguration", "cetirun-sandbox-placement"),
                           ("MutatingWebhookConfiguration", "cetirun-sandbox-admission")):
            if self.resource(kind, name):
                raise ValueError("Preserve existing admission protection; Operator removal needs a separate approved governance handover")
        operator = self.current_control("cetirun-operator", "manager", ("CETIRUN_SANDBOX_SOURCES", "CONNECTIONS_MCP_NATIVE_ENABLED"))
        if operator is None:
            raise ValueError("Operator removal requires the existing Operator controls")
        sources = self.control_json(operator, "CETIRUN_SANDBOX_SOURCES")
        if (any(sources.get(field) for field in ("enabled", "nativeExecution", "plannedMigration", "coordinationConfigMapName", "coordinationConfigMapUID"))
                or operator["env"]["CONNECTIONS_MCP_NATIVE_ENABLED"].lower() == "true"):
            raise ValueError("Preserve existing native execution protection before Operator removal")
        coordination = ("CONFIGURATION_COORDINATION_NAMESPACE", "CONFIGURATION_COORDINATION_NAME", "CONFIGURATION_COORDINATION_UID")
        sandbox_storage = ("SANDBOX_STORAGE_PLATFORM_NAMESPACE", "SANDBOX_STORAGE_PLATFORM_CONFIG_MAP_NAME")
        portal = self.current_control("cetirun-portal", "portal", (*coordination, *sandbox_storage))
        mcp = self.current_control("cetirun-connections-mcp", "cetirun-connections-mcp", ("OPERATOR_NAMESPACE",))
        if (portal and any(portal["env"].values())) or (mcp and mcp["env"]["OPERATOR_NAMESPACE"]):
            raise ValueError("Preserve existing Portal coordination, Sandbox storage and native MCP identity before Operator removal")

    def render(self):
        offline = {**os.environ, "KUBECONFIG": os.devnull, "HELM_REGISTRY_CONFIG": os.devnull}
        if not self.charts:
            chart_roots = self.chart_roots or (prepare_published_charts(self.published_artifacts, self.scratch)
                                               if self.published_artifacts else {})
            chart_archives = {}
            if self.published_artifacts:
                for package_name, entry in self.published_artifacts.get("charts", {}).items():
                    logical = next((name for name in self.chart_specs if chart_package(name) == package_name), package_name)
                    archive = Path(entry.get("path", "")).resolve()
                    expected = entry.get("sha256")
                    if archive.is_file() and isinstance(expected, str) and "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest() == expected:
                        chart_archives[logical] = archive
                    else:
                        raise ValueError(f"published chart {package_name} changed before render")
            if self.published_artifacts:
                # Preserve the exact downloaded archive for template and
                # upgrade. The extracted roots are only used for defaults.
                for name in self.chart_specs:
                    if name not in chart_archives:
                        raise ValueError(f"published artifact lock is missing {name} chart")
                    self.charts[name] = chart_archives[name]
            else:
                for entry in release_inventory(self.config)["charts"]:
                    source = Path(chart_roots.get(entry["name"], ROOT / entry["path"]))
                    shutil.copytree(source, self.scratch / entry["path"], ignore=shutil.ignore_patterns("charts", "__pycache__"))
            if not self.published_artifacts:
                updates = RELEASE.VERSIONS.chart_updates(self.scratch,
                    [entry["path"] for entry in release_inventory(self.config)["charts"]], self.config["release"]["version"])
                for path, content in updates.items():
                    path.write_text(content)
                self.run(["helm", "dependency", "update", "--skip-refresh", str(self.scratch / CHARTS["platform"])], env=offline)
        for name, relative in self.chart_specs.items():
            self.charts.setdefault(name, self.scratch / relative)
            self.files[name] = self.scratch / f"{name}-values.json"
            actual_values = copy.deepcopy(self.values[name])
            if name == "istio" and self.config["istio"].get("tlsMode") == "retain":
                del actual_values["tls"]
            self.files[name].write_text(json.dumps(actual_values))
            render_values = self.files[name]
            if name == "istio":
                synthetic = {**self.values[name], "cookieSecret": "offline-render-only-not-a-real-key"}
                if self.config["istio"].get("tlsMode") == "retain":
                    synthetic["tls"] = {"enabled": True, "cert": "offline-render-only", "key": "offline-render-only"}
                render_values = self.scratch / "istio-render-only.json"
                render_values.write_text(json.dumps(synthetic))
            section = self.config[name]
            raw = self.run(["helm", "template", section["release"], str(self.charts[name]), "--namespace", section["namespace"],
                            "--kube-version", "1.37.0", "--values", str(render_values)], env=offline)
            self.documents[name] = [doc for doc in yaml.safe_load_all(raw) if doc]
        self.check_infrastructure_wiring()
        tls_config = None if self.config.get("_infrastructureOnly") else public_tls_config(self.config)
        if tls_config:
            if self.ingress is None:
                self.ingress = PUBLIC_TLS.Ingress(tls_config, self.scratch)
            self.ingress.render(self.config["domain"])
        if self.config.get("_infrastructureOnly") or not self.values["platform"]["cetirun-operator"]["enabled"]:
            return
        # Render the bootstrap too, before any cluster writes.
        bootstrap = copy.deepcopy(self.values["platform"])
        admission = bootstrap["cetirun-operator"]["sandboxAdmission"]
        admission.update(enforce=False, coordinationConfigMapName="", coordinationConfigMapUID="")
        bootstrap["cetirun-portal"]["configurationCoordination"] = {"namespace": "", "name": "", "uid": ""}
        bootstrap["cetirun-portal"]["sandboxStorage"] = {"platformNamespace": "", "platformConfigMapName": "",
                                                             "defaultStorageClassName": ""}
        bootstrap["cetirun-operator"]["sandboxSources"].update(enabled=False, nativeExecution=False, plannedMigration=False,
            bootstrapOwnedPrerequisites=False, skillsCatalogConfigMapName="", placementConfigMapName="")
        bootstrap["cetirun-operator"]["connectionsMCP"]["nativeEnabled"] = False
        bootstrap["cetirun-portal"]["sandboxRuntimeDefaultsFromController"] = False
        # The Skill Marketplace needs the native sources that the bootstrap turns
        # off; the Operator chart refuses its setting without them.
        bootstrap["cetirun-operator"]["skillMarketplace"]["enabled"] = False
        bootstrap["cetirun-portal"]["skillMarketplace"]["enabled"] = False
        self.files["bootstrap"] = self.scratch / "bootstrap-values.json"
        self.files["bootstrap"].write_text(json.dumps(bootstrap))
        raw = self.run(["helm", "template", self.config["platform"]["release"], str(self.charts["platform"]),
                        "--namespace", self.config["platform"]["namespace"], "--kube-version", "1.37.0",
                        "--values", str(self.files["bootstrap"])], env=offline)
        self.bootstrap_documents = [doc for doc in yaml.safe_load_all(raw) if doc]

    def rendered_component(self, release, container):
        matches = [(doc, item) for doc in self.documents[release] if doc.get("kind") == "Deployment"
                   for item in doc.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
                   if item.get("name") == container]
        if len(matches) != 1:
            raise ValueError(f"Rendered {container} Deployment is unavailable or ambiguous")
        return matches[0]

    @staticmethod
    def literal_environment(container):
        values = {}
        for item in container.get("env", []):
            name = item.get("name")
            if not name or name in values:
                raise ValueError("Rendered container environment is ambiguous")
            # References remain distinct from absent/empty literal controls.
            values[name] = None if "valueFrom" in item else item.get("value", "")
        return values

    @staticmethod
    def secret_environment_binding(container, name):
        entries = [entry for entry in container.get("env", []) if entry.get("name") == name]
        if len(entries) != 1:
            raise ValueError(f"{name} Secret binding is unavailable or ambiguous")
        entry = entries[0]
        reference = entry.get("valueFrom", {}).get("secretKeyRef", {})
        if ("value" in entry or not reference.get("name") or not reference.get("key")
                or reference.get("optional", False)):
            raise ValueError(f"{name} must use a required Secret name/key binding")
        return reference["name"], reference["key"]

    def check_infrastructure_wiring(self):
        """Validate effective cross-component controls from the exact render."""
        if not self.config.get("_infrastructureOnly"):
            return
        operator_doc, operator = self.rendered_component("platform", "manager")
        operator_env = self.literal_environment(operator)
        gateway_enabled = self.values["platform"].get("cetirun-ai-gateway", {}).get("enabled", True)
        if gateway_enabled and (operator_env.get("AI_GATEWAY_ENABLED") == "true" or operator_env.get("AI_GATEWAY_URL")):
            gateway_doc, gateway = self.rendered_component("platform", "gateway")
            expected = self.secret_environment_binding(gateway, "LITELLM_MASTER_KEY")
            actual = (operator_env.get("AI_GATEWAY_MASTER_KEY_SECRET"),
                      operator_env.get("AI_GATEWAY_MASTER_KEY_SECRET_KEY"))
            namespace = self.config["platform"]["namespace"]
            if actual != expected or operator_doc["metadata"].get("namespace", namespace) != gateway_doc["metadata"].get("namespace", namespace):
                raise ValueError("Operator and Gateway management-key Secret references must match")
        _, broker = self.rendered_component("broker", "broker")
        broker_env = self.literal_environment(broker)
        operator_namespace = operator_doc["metadata"].get("namespace", self.config["platform"]["namespace"])
        operator_sources = self.control_json({"env": {k: v or "" for k, v in operator_env.items()}}, "CETIRUN_SANDBOX_SOURCES")
        expected_platform_source = ("", "")
        if operator_sources.get("enabled") is True:
            source_name = operator_sources.get("platformConfigMapName", "")
            if not source_name:
                raise ValueError("Active Operator Sandbox sources must render platformConfigMapName")
            expected_platform_source = (operator_namespace, source_name)
        admission_rendered = any(item.get("name") == "admission"
                                 for doc in self.documents["platform"] if doc.get("kind") == "Deployment"
                                 for item in doc.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []))
        if admission_rendered or get_value(self.values, "platform.cetirun-operator.sandboxAdmission.enabled") is True:
            _, admission = self.rendered_component("platform", "admission")
            admission_env = self.literal_environment(admission)
            admission_cfg = self.control_json({"env": {k: v or "" for k, v in admission_env.items()}}, "CETIRUN_SANDBOX_ADMISSION", required=True)
            if (admission_cfg.get("platformNamespace", ""), admission_cfg.get("platformConfigMapName", "")) != expected_platform_source:
                raise ValueError("Operator and Sandbox admission platformConfigMapName settings must match")
        operator_account = operator_doc["spec"]["template"]["spec"].get("serviceAccountName") or "default"
        if (broker_env.get("OPERATOR_NAMESPACE"), broker_env.get("OPERATOR_SERVICE_ACCOUNT")) != (operator_namespace, operator_account):
            raise ValueError("Broker caller policy must reference the Operator namespace and ServiceAccount")
        portal_release = "portal" if "portal" in self.config else "platform"
        portal_values = self.values["portal"] if portal_release == "portal" else self.values["platform"]["cetirun-portal"]
        if portal_release == "platform" and not portal_values.get("enabled", True):
            return
        portal_doc, portal = self.rendered_component(portal_release, "portal")
        portal_env = self.literal_environment(portal)
        if (portal_env.get("SANDBOX_STORAGE_PLATFORM_NAMESPACE", ""),
                portal_env.get("SANDBOX_STORAGE_PLATFORM_CONFIG_MAP_NAME", "")) != expected_platform_source:
            raise ValueError("Operator, Sandbox admission and active Portal platformConfigMapName settings must match")
        namespace = portal_doc["metadata"].get("namespace", self.config[portal_release]["namespace"])
        account = portal_doc["spec"]["template"]["spec"].get("serviceAccountName") or "default"
        if (broker_env.get("PORTAL_NAMESPACE"), broker_env.get("PORTAL_SERVICE_ACCOUNT")) != (namespace, account):
            raise ValueError("Broker caller policy must reference the active Portal namespace and ServiceAccount")
        marketplace_enabled = any(item.get("name") == "skill-marketplace"
                                  for doc in self.documents["platform"] if doc.get("kind") == "Deployment"
                                  for item in doc.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []))
        if marketplace_enabled or portal_env.get("SKILL_MARKETPLACE_ENABLED") == "true":
            _, worker = self.rendered_component("platform", "skill-marketplace")
            namespaces = [arg.removeprefix("--namespace=") for arg in worker.get("args", [])
                          if arg.startswith("--namespace=")]
            if (portal_env.get("SKILL_MARKETPLACE_ENABLED") != "true" or namespaces != [operator_namespace]
                    or portal_env.get("SKILL_MARKETPLACE_CATALOG_NAMESPACE") != operator_namespace):
                raise ValueError("Active Portal Skill Marketplace must read the worker's catalog namespace")
        if portal_env.get("FEATURE_AGENT_TOOLS_ENABLED") == "true":
            runtime_sets = []
            for env in (operator_env, portal_env, broker_env):
                raw = env.get("CONNECTIONS_MCP_RUNTIME_TYPES")
                runtimes = raw.split(",") if isinstance(raw, str) else []
                if (not runtimes or any(runtime not in ("hermes", "openclaw", "custom") for runtime in runtimes)
                        or len(runtimes) != len(set(runtimes))):
                    raise ValueError("Agent Tools runtime sets must contain distinct supported runtimes")
                runtime_sets.append(set(runtimes))
            if any(runtimes != runtime_sets[0] for runtimes in runtime_sets[1:]):
                raise ValueError("Operator, active Portal and Broker Agent Tools runtime sets must match")

    def references(self):
        refs = set()
        for name, documents in self.documents.items():
            if name == "istio" and self.config.get("_internalOnly"):
                continue
            generated = {(doc["kind"], doc.get("metadata", {}).get("namespace", self.config[name]["namespace"]), doc["metadata"]["name"]) for doc in documents}
            for doc in documents:
                if self.is_public_tls(doc):
                    continue
                namespace = doc.get("metadata", {}).get("namespace", self.config[name]["namespace"])
                for item in walk(doc):
                    for field in ("secretKeyRef", "secretRef", "configMapKeyRef", "configMapRef"):
                        if field in item:
                            kind = "Secret" if field.startswith("secret") else "ConfigMap"
                            reference = item[field]
                            if (kind, namespace, reference["name"]) not in generated:
                                refs.add((kind, namespace, reference["name"], reference.get("key", "")))
                    if "secretName" in item:
                        if ("Secret", namespace, item["secretName"]) not in generated:
                            refs.add(("Secret", namespace, item["secretName"], ""))
                    for secret in item.get("imagePullSecrets", []):
                        refs.add(("Secret", namespace, secret["name"], ""))
        c, p = self.config, self.values["platform"]
        operator, mcp, broker = p["cetirun-operator"], p["cetirun-connections-mcp"], self.values["broker"]
        admin = operator["cetiadmin"]
        if admin["enabled"] and admin["monitor"]["enabled"] and admin["monitor"]["deliver"] == "slack":
            for key in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"):
                refs.add(("Secret", "cetirun-" + admin["instanceName"], admin["monitor"]["slackSecretName"], key))
        tls_references = (
            (c["broker"]["namespace"], broker["tls"]["secretName"], (broker["tls"]["certKey"], broker["tls"]["keyKey"], broker["tls"]["clientCAKey"])),
            (c["platform"]["namespace"], operator["sandboxAdmission"]["tlsSecretName"], ("tls.crt", "tls.key")),
            (c["platform"]["namespace"], operator["connectionsMCP"]["caSecretName"], ("ca.crt",)),
            (c["platform"]["namespace"], mcp["tls"]["secretName"], ("tls.crt", "tls.key")),
            (c["platform"]["namespace"], mcp["broker"]["clientTLSSecretName"], ("tls.crt", "tls.key", "ca.crt")),
        )
        if not c.get("_internalOnly"):
            tls_references = ((c["istio"]["ingressNamespace"], "cetirun-tls", ("tls.crt", "tls.key")), *tls_references)
        for namespace, name, keys in tls_references:
            for key in keys:
                refs.add(("Secret", namespace, name, key))
        sources = active_sandbox_sources(operator)
        for field in ("platformConfigMapName", "skillsCatalogConfigMapName", "placementConfigMapName"):
            if sources.get(field):
                refs.add(("ConfigMap", c["platform"]["namespace"], sources[field], ""))
        for field in ("coordinationConfigMapName", "placementConfigMapName"):
            if operator["sandboxAdmission"].get(field):
                refs.add(("ConfigMap", c["platform"]["namespace"], operator["sandboxAdmission"][field], ""))
        ai = p["cetirun-ai-gateway"]
        for entry in ai["models"] if ai.get("enabled", True) else []:
            for value in entry.get("litellm_params", {}).values():
                if isinstance(value, str) and value.startswith("os.environ/"):
                    refs.add(("Secret", c["platform"]["namespace"], ai["providerCredentials"]["existingSecret"], value.removeprefix("os.environ/")))
        storage_classes = [operator["customRuntime"]["storageClass"]]
        if shared_skills(c) is not None:
            storage_classes.append(c["sharedSkills"]["storageClassName"])
        if bundled_postgresql_enabled(ai):
            storage_classes.append(c["platform"].get("postgresqlStorage", {}).get("storageClassName")
                                   or ai["postgresql"]["bundled"]["persistence"]["storageClass"])
        marketplace = operator["skillMarketplace"]
        if marketplace.get("enabled"):
            # The repository credentials stay in an existing Secret of the platform namespace.
            repository = marketplace["repository"]
            for key in SKILL_MARKETPLACE_SECRET_KEYS[repository["auth"]]:
                refs.add(("Secret", c["platform"]["namespace"], repository["existingSecret"], key))
            storage_classes.append(marketplace["storage"]["storageClassName"])
        for storage in storage_classes:
            refs.add(("StorageClass", "", storage, ""))
        return sorted(refs)

    def secret_keys(self, namespace, name):
        output = self.kubectl("get", "secret", name, "--namespace", namespace, "-o",
                              'go-template={{range $key,$value := .data}}{{$key}}{{"\\n"}}{{end}}')
        return set(output.splitlines())

    def public_certificate(self, namespace, name, key):
        # JSONPath limits extraction, not the Kubernetes Secret GET or its RBAC.
        field = key.replace(".", "\\.")
        encoded = self.kubectl("get", "secret", name, "--namespace", namespace, "-o", f"jsonpath={{.data.{field}}}")
        try:
            return base64.b64decode(encoded, validate=True).decode("ascii")
        except (ValueError, UnicodeError) as error:
            raise ValueError(f"Invalid public certificate field {namespace}/{name}:{key}") from error

    def verify_certificate(self, label, certificate, ca, *, hostname=None, client_uri=None):
        leaf_file, ca_file = self.scratch / f"{label}-public.pem", self.scratch / f"{label}-ca.pem"
        leaf_file.write_text(certificate)
        ca_file.write_text(ca)
        command = ["openssl", "verify", "-x509_strict", "-CAfile", str(ca_file), "-untrusted", str(leaf_file),
                   "-purpose", "sslclient" if client_uri else "sslserver"]
        if hostname:
            command += ["-verify_hostname", hostname]
        self.run([*command, str(leaf_file)])
        if client_uri:
            extensions = self.run(["openssl", "x509", "-in", str(leaf_file), "-noout", "-ext", "subjectAltName"])
            if re.findall(r"\bURI:([^,\s]+)", extensions) != [client_uri]:
                raise ValueError("The Broker client certificate must carry exactly the configured MCP service URI")

    def check_tls(self):
        if shutil.which("openssl") is None:
            raise ValueError("openssl is required for certificate preflight; install it separately")
        c, p, b = self.config, self.values["platform"], self.values["broker"]
        ns, bns = c["platform"]["namespace"], c["broker"]["namespace"]
        operator, mcp = p["cetirun-operator"], p["cetirun-connections-mcp"]
        admission = operator["sandboxAdmission"]
        admission_ca = base64.b64decode(admission["caBundle"], validate=True).decode("ascii")
        self.verify_certificate("admission", self.public_certificate(ns, admission["tlsSecretName"], "tls.crt"), admission_ca,
                                hostname=f"cetirun-sandbox-admission.{ns}.svc")
        self.verify_certificate("mcp", self.public_certificate(ns, mcp["tls"]["secretName"], "tls.crt"),
                                self.public_certificate(ns, operator["connectionsMCP"]["caSecretName"], "ca.crt"),
                                hostname=f"cetirun-connections-mcp.{ns}.svc.cluster.local")
        self.verify_certificate("broker", self.public_certificate(bns, b["tls"]["secretName"], b["tls"]["certKey"]),
                                self.public_certificate(ns, mcp["broker"]["clientTLSSecretName"], "ca.crt"),
                                hostname=f"cetirun-agent-broker.{bns}.svc.cluster.local")
        self.verify_certificate("broker-client", self.public_certificate(ns, mcp["broker"]["clientTLSSecretName"], "tls.crt"),
                                self.public_certificate(bns, b["tls"]["secretName"], b["tls"]["clientCAKey"]),
                                client_uri=f"spiffe://cluster.local/ns/{b['toolService']['namespace']}/sa/{b['toolService']['serviceAccount']}")
        if self.defer_public_tls or self.config.get("_internalOnly"):
            return
        ingress = self.scratch / "ingress-public.pem"
        ingress.write_text(self.public_certificate(c["istio"]["ingressNamespace"], "cetirun-tls", "tls.crt"))
        self.run(["openssl", "x509", "-in", str(ingress), "-noout", "-checkend", "0"])
        # When the host does not match, OpenSSL 3.0 exits 0 and OpenSSL 3.5 exits 1. Both print the result line.
        checked = self.run(["openssl", "x509", "-in", str(ingress), "-noout", "-checkhost", c["domain"]], allowed_exits=(1,))
        if f"Hostname {c['domain']} does match certificate" not in checked.splitlines():
            raise ValueError("The ingress certificate does not cover the configured domain")
        starts = self.run(["openssl", "x509", "-in", str(ingress), "-noout", "-startdate"])
        not_before = datetime.strptime(starts.strip().removeprefix("notBefore="), "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        if not_before > datetime.now(timezone.utc):
            raise ValueError("The ingress certificate is not yet valid")

    def check_internal_surface(self):
        """Keep the internal bootstrap from adopting an existing public path."""
        if not self.config.get("_internalOnly"):
            return
        for release, documents in self.documents.items():
            if release == "istio":
                continue
            for document in documents:
                kind = document.get("kind")
                if kind == "Gateway":
                    raise ValueError("--internal-only refuses to render a Gateway resource")
                if kind != "Service":
                    continue
                spec = document.get("spec", {})
                name = document.get("metadata", {}).get("name", "unknown")
                forbidden = ("externalIPs", "externalName", "loadBalancerIP", "loadBalancerClass")
                if spec.get("type", "ClusterIP") != "ClusterIP" or any(spec.get(field) for field in forbidden):
                    raise ValueError(f"--internal-only requires rendered Service {release}/{name} to be ClusterIP-only")
                if any(port.get("nodePort") is not None for port in spec.get("ports", [])):
                    raise ValueError(f"--internal-only refuses rendered nodePort Service {release}/{name}")
        ingress = self.config["istio"]["ingressNamespace"]
        raw = self.kubectl("get", "gateways.networking.istio.io", "--namespace", ingress, "-o", "json")
        try:
            gateways = json.loads(raw).get("items", [])
        except (TypeError, ValueError) as error:
            raise ValueError("Cannot inspect existing Istio Gateways for internal-only exposure") from error
        if gateways:
            names = [item.get("metadata", {}).get("name", "unknown") for item in gateways]
            raise ValueError(f"--internal-only refuses existing Istio Gateway resources: {', '.join(names[:3])}")
        namespaces = {self.config[name]["namespace"] for name in self.chart_specs if name != "istio"}
        for namespace in sorted(namespaces):
            if not self.resource("namespace", namespace):
                continue
            raw = self.kubectl("get", "services", "--namespace", namespace, "-o", "json")
            try:
                services = json.loads(raw).get("items", [])
            except (TypeError, ValueError) as error:
                raise ValueError("Cannot inspect existing Services for internal-only exposure") from error
            for service in services:
                spec = service.get("spec", {})
                if spec.get("type", "ClusterIP") != "ClusterIP" or spec.get("externalIPs"):
                    name = service.get("metadata", {}).get("name", "unknown")
                    raise ValueError(f"--internal-only refuses non-ClusterIP Service {namespace}/{name}")

    def internal_stage_receipt_valid(self):
        """Authorize retrying only a previously recorded internal stage."""
        path = self.config.get("_internalStageReceipt")
        if not path:
            return False
        try:
            mode = os.stat(path).st_mode & 0o777
            if mode & 0o077:
                return False
            receipt = json.loads(Path(path).read_text())
        except (OSError, TypeError, ValueError):
            return False
        target = receipt.get("target", {}) if isinstance(receipt, dict) else {}
        release = receipt.get("release", {}) if isinstance(receipt, dict) else {}
        charts = receipt.get("charts", {}) if isinstance(receipt, dict) else {}
        expected_charts = {name: {"release": self.config[name]["release"],
                                  "namespace": self.config[name]["namespace"]}
                          for name in self.chart_specs}
        config_path = self.config.get("_internalConfigPath")
        profile_hash = None
        if config_path:
            try:
                profile_hash = hashlib.sha256(Path(config_path).read_bytes()).hexdigest()
            except OSError:
                return False
        return (isinstance(receipt, dict) and receipt.get("schemaVersion") == 1
                and receipt.get("mode") == "internal-only"
                and target == {"cluster": self.config["target"]["cluster"],
                               "server": self.config["target"]["server"],
                               "clusterUID": self.config["target"]["clusterUID"]}
                and release == {key: self.config["release"][key] for key in ("registry", "version", "gitSHA")}
                and charts == expected_charts
                and (profile_hash is None or receipt.get("profileSha256") == profile_hash))

    def check_agent_mcp_conflicts(self):
        if not self.resource("CustomResourceDefinition", "agents.cetirun.microsoft.com"):
            return
        fields = '{"\\t"}'.join("{." + field + "}" for field in AGENT_ACCOUNT_FIELDS)
        output = self.kubectl("get", "agents.cetirun.microsoft.com", "-o", 'jsonpath={range .items[*]}' + fields + '{"\\n"}{end}')
        operator = self.values["platform"]["cetirun-operator"]
        defaults = operator["cetirun"]["helmValues"].get("serviceAccount", {})
        team_policy = {}
        for row in output.splitlines():
            columns = row.split("\t")
            if len(columns) != len(AGENT_ACCOUNT_FIELDS):
                raise ValueError("Cannot inspect existing Agent ServiceAccount settings safely")
            name, runtime, team, sandbox, account, role, token = columns
            if runtime == "custom" or (runtime or "openclaw") not in operator["connectionsMCP"]["runtimeTypes"] or sandbox:
                continue
            account, role = account or defaults.get("name", ""), role or defaults.get("role", "")
            token_required = token.lower() == "true" if token else defaults.get("automountToken") is True
            if not (account or role or token_required):
                continue
            receipt = self.cetiadmin_migration_receipt
            if receipt and receipt["name"] == name:
                current = self.resource("agent", name)
                cetiadmin_identity(current, {key: receipt[key] for key in ("name", "uid")})
                if current["resourceVersion"] != receipt["resourceVersion"]:
                    raise ValueError("CetiAdmin migration source changed after preflight")
                continue
            if self.kubectl("get", "agent", name, "-o", "go-template=" + AGENT_POLICY_MARKERS).strip():
                continue
            if team:
                if team not in team_policy:
                    team_policy[team] = self.kubectl("get", "team", team, "-o",
                        'go-template={{with .spec}}{{if or .agentPolicyRef .sandboxRefs .defaultSandboxRef}}protected{{end}}{{end}}').strip()
                if team_policy[team]:
                    continue
            raise ValueError(f"Agent {name}: MCP would replace its ServiceAccount/API token settings; only an exact stopped CetiAdmin migration source can be exempted")

    def check_excluded_agent_images(self):
        excluded = self.config["release"].get("excludeImages", [])
        if not excluded or not self.resource("CustomResourceDefinition", "agents.cetirun.microsoft.com"):
            return
        fields = ("metadata.name", "spec.agent.type", "spec.agent.image")
        output = self.kubectl("get", "agents.cetirun.microsoft.com", "-o",
                              'jsonpath={range .items[*]}' + '{"\\t"}'.join("{." + field + "}" for field in fields) + '{"\\n"}{end}')
        for row in output.splitlines():
            columns = row.split("\t")
            if len(columns) != len(fields):
                raise ValueError("Cannot inspect existing Agent image settings safely")
            name, runtime, image = columns
            if runtime == "custom" and any(image_references(image, excluded_name) for excluded_name in excluded):
                raise ValueError(f"Existing Custom Agent {name} still references an excluded image; migrate or remove it before deployment")

    def current_control(self, name, container, environment):
        namespace = self.config["platform"]["namespace"]
        if name == "cetirun-portal":
            portal_name = self.portal_deployment_name()
            if portal_name:
                release = "portal" if "portal" in self.config else "platform"
                document, _ = self.rendered_component(release, "portal")
                namespace = document["metadata"].get("namespace", self.config[release]["namespace"])
                name = portal_name
            elif self.config.get("_infrastructureOnly"):
                return None
        if self.resource("Deployment", name, namespace) is None:
            return None
        prefix = '.spec.template.spec.containers[?(@.name=="' + container + '")]'
        args = self.kubectl("get", "deployment", name, "--namespace", namespace, "-o", "jsonpath={" + prefix + ".args}") if container == "admission" else "[]"
        values = {}
        for field in environment:
            encoded = self.kubectl("get", "deployment", name, "--namespace", namespace, "-o",
                                  "jsonpath-as-json={" + prefix + '.env[?(@.name=="' + field + '")]}')
            entries = json.loads(encoded or "[]")
            if not isinstance(entries, list) or len(entries) > 1 or any(
                    not isinstance(item, dict) or "valueFrom" in item or not isinstance(item.get("value", ""), str)
                    for item in entries):
                raise ValueError(f"Cannot inspect existing {field} control value; external references need a separate approved procedure")
            values[field] = entries[0].get("value", "") if entries else ""
        try:
            arguments = json.loads(args or "[]")
        except ValueError as error:
            raise ValueError(f"Cannot inspect existing {name} control arguments") from error
        if not isinstance(arguments, list) or not all(isinstance(arg, str) for arg in arguments):
            raise ValueError(f"Cannot inspect existing {name} control arguments")
        return {"args": arguments, "env": values}

    def portal_deployment_name(self):
        if "portal" not in self.config and not self.values["platform"]["cetirun-portal"].get("enabled", True):
            return None
        document, _ = self.rendered_component("portal" if "portal" in self.config else "platform", "portal")
        return document["metadata"]["name"]

    def rendered_control(self, name, container):
        release = "platform"
        if name == "cetirun-portal":
            release, name = "portal" if "portal" in self.config else "platform", self.portal_deployment_name()
            if name is None:
                return None
        deployment = next(doc for doc in self.documents[release] if doc["kind"] == "Deployment" and doc["metadata"]["name"] == name)
        spec = next(item for item in deployment["spec"]["template"]["spec"]["containers"] if item["name"] == container)
        return {"args": spec.get("args", []), "env": {item["name"]: item.get("value", "") for item in spec.get("env", [])}}

    @staticmethod
    def control_json(control, field, *, required=False):
        encoded = (control or {}).get("env", {}).get(field, "")
        if not encoded:
            if required:
                raise ValueError("Cannot inspect existing admission configuration; preserve its effective protection before upgrading")
            return {}
        try:
            return mapping(json.loads(encoded), field)
        except (ValueError, TypeError) as error:
            raise ValueError(f"Cannot inspect existing {field} protection configuration") from error

    def check_existing_controls(self):
        platform, operator = self.values["platform"], self.values["platform"]["cetirun-operator"]
        if not operator["enabled"]:
            self.check_operator_removal_controls()
            self.enforced = True
            return
        admission = operator["sandboxAdmission"]
        has_webhook, has_pod_rules = False, False
        registrations = {}
        for kind, name in (("ValidatingWebhookConfiguration", "cetirun-sandbox-admission"),
                           ("ValidatingWebhookConfiguration", "cetirun-sandbox-pods"),
                           ("ValidatingWebhookConfiguration", "cetirun-sandbox-placement"),
                           ("MutatingWebhookConfiguration", "cetirun-sandbox-admission")):
            metadata = self.resource(kind, name)
            if metadata is None:
                continue
            owner = metadata.get("annotations", {})
            if (owner.get("meta.helm.sh/release-name"), owner.get("meta.helm.sh/release-namespace")) != (self.config["platform"]["release"], self.config["platform"]["namespace"]):
                raise ValueError(f"Refusing to modify admission protection owned by another release: {name}")
            has_webhook = True
            webhooks = json.loads(self.kubectl("get", kind, name, "-o", "jsonpath={.webhooks}"))
            if not isinstance(webhooks, list) or not webhooks:
                raise ValueError(f"Cannot inspect existing admission protection: {name}")
            registrations[(kind, name)] = webhooks
            for webhook in webhooks:
                for rule in webhook.get("rules", []):
                    if any(group in ("", "*") for group in rule.get("apiGroups", [])):
                        has_pod_rules |= any(resource in ("pods", "bindings", "*") or resource.startswith("pods/") for resource in rule.get("resources", []))
        if has_pod_rules and not admission["podsEnabled"]:
            raise ValueError("Preserve existing Pod admission protection with sandboxAdmission.podsEnabled=true")
        old_admission = self.current_control("cetirun-sandbox-admission", "admission", ("CETIRUN_SANDBOX_ADMISSION",))
        if has_webhook and old_admission is None:
            raise ValueError("Cannot inspect existing admission configuration behind the installed webhooks")
        if self.config.get("_infrastructureOnly"):
            self.enforced = False
            self.check_infrastructure_admission(registrations)
            self.enforced = True
        else:
            self.enforced = has_webhook or old_admission is not None
        new_admission = self.rendered_control("cetirun-sandbox-admission", "admission")
        if old_admission is not None:
            old = self.control_json(old_admission, "CETIRUN_SANDBOX_ADMISSION", required=True)
            new = self.control_json(new_admission, "CETIRUN_SANDBOX_ADMISSION", required=True)
            for field in ("adminUsers", "adminGroups"):
                if set(old.get(field) or []) != set(new.get(field) or []):
                    raise ValueError(f"Preserve existing admission authority field {field}; changes need a separate approved procedure")
            if old.get("controllerUsername") != new.get("controllerUsername"):
                raise ValueError("Preserve existing admission authority field controllerUsername")

            def assignments(config):
                return {(item["team"], field, identity) for item in config.get("teamAssignments") or []
                        for field in ("users", "groups") for identity in item.get(field) or []}

            if assignments(old) != assignments(new):
                raise ValueError("Preserve existing admission authority field teamAssignments; changes need a separate approved procedure")
            if any(arg.startswith("--admission-pod-state-namespace") for arg in old_admission["args"]) and not admission["podsEnabled"]:
                raise ValueError("Preserve existing Pod admission protection with sandboxAdmission.podsEnabled=true")
            if old.get("validationMode") == "strict" and new.get("validationMode") != "strict":
                raise ValueError("Preserve existing strict admission protection with sandboxAdmission.validationMode=strict")
            for field in ("coordinationConfigMapName", "coordinationConfigMapUID", "placementConfigMapName",
                          "platformNamespace", "platformConfigMapName", "nativeExecution"):
                if old.get(field) and (type(old[field]) is not type(new.get(field)) or old[field] != new.get(field)):
                    raise ValueError(f"Preserve existing admission protection field {field}; changes need a separate approved procedure")

        native_fields = ("CETIRUN_SANDBOX_SOURCES", "CONNECTIONS_MCP_NATIVE_ENABLED", "CONNECTIONS_MCP_URL",
                         "WORKLOAD_TOKEN_AUDIENCE", "CONNECTIONS_MCP_CA_SECRET_NAME",
                         "CONNECTIONS_MCP_BROKER_NAMESPACE", "CONNECTIONS_MCP_BROKER_SERVICE_ACCOUNT")
        old_operator = self.current_control("cetirun-operator", "manager", native_fields)
        new_operator = self.rendered_control("cetirun-operator", "manager")
        old_sources = self.control_json(old_operator, "CETIRUN_SANDBOX_SOURCES")
        new_sources = self.control_json(new_operator, "CETIRUN_SANDBOX_SOURCES")
        for field in ("enabled", "nativeExecution", "plannedMigration", "bootstrapOwnedPrerequisites", "platformConfigMapName",
                      "homeClaimName", "skillsClaimName", "skillsCatalogConfigMapName", "placementConfigMapName",
                      "coordinationConfigMapName", "coordinationConfigMapUID", "admissionServiceAccount", "helpers"):
            if old_sources.get(field) and (type(old_sources[field]) is not type(new_sources.get(field)) or old_sources[field] != new_sources.get(field)):
                raise ValueError(f"Preserve existing native Sandbox protection field {field}; do not reset it through defaults")
        if old_sources.get("enabled") and old_admission is None:
            raise ValueError("Cannot inspect existing admission configuration for active native Sandbox sources")
        if old_operator and old_operator["env"]["CONNECTIONS_MCP_NATIVE_ENABLED"].lower() == "true":
            for field in native_fields[1:]:
                if old_operator["env"][field] != new_operator["env"].get(field, ""):
                    raise ValueError(f"Preserve existing native MCP protection field {field}")
        if old_operator:
            for field in ("CONNECTIONS_MCP_BROKER_NAMESPACE", "CONNECTIONS_MCP_BROKER_SERVICE_ACCOUNT"):
                if old_operator["env"][field] and old_operator["env"][field] != new_operator["env"].get(field, ""):
                    raise ValueError(f"Preserve existing Broker storage identity field {field}, including when native MCP is disabled")

        coordination = ("CONFIGURATION_COORDINATION_NAMESPACE", "CONFIGURATION_COORDINATION_NAME", "CONFIGURATION_COORDINATION_UID")
        sandbox_storage = ("SANDBOX_STORAGE_PLATFORM_NAMESPACE", "SANDBOX_STORAGE_PLATFORM_CONFIG_MAP_NAME")
        new_portal = self.rendered_control("cetirun-portal", "portal")
        old_portal = self.current_control("cetirun-portal", "portal", (*coordination, *sandbox_storage)) if new_portal is not None else None
        if old_portal:
            if not self.enforced and any(old_portal["env"][field] for field in (*coordination, *sandbox_storage)):
                raise ValueError("Preserve existing Portal coordination and Sandbox storage protection; "
                                 "bootstrap recovery when Operator or admission is missing needs a separate approved procedure")
            for field in coordination:
                if old_portal["env"][field] and old_portal["env"][field] != new_portal["env"].get(field, ""):
                    raise ValueError(f"Preserve existing Portal coordination protection field {field}")
            for field in sandbox_storage:
                if old_portal["env"][field] and old_portal["env"][field] != new_portal["env"].get(field, ""):
                    raise ValueError(f"Preserve existing Portal Sandbox storage protection field {field}; do not reset it through defaults")
        old_mcp = self.current_control("cetirun-connections-mcp", "cetirun-connections-mcp", ("OPERATOR_NAMESPACE",))
        if old_mcp and old_mcp["env"]["OPERATOR_NAMESPACE"]:
            current_peer = self.kubectl("get", "deployment", "cetirun-connections-mcp", "--namespace", self.config["platform"]["namespace"],
                "-o", "jsonpath={.spec.template.metadata.labels.sandbox\\.cetirun\\.microsoft\\.com/peer-uid}")
            native = platform["cetirun-connections-mcp"]["nativeSandbox"]
            if not native["enabled"] or native["operatorNamespace"] != old_mcp["env"]["OPERATOR_NAMESPACE"] or not current_peer or native["peerUID"] != current_peer:
                raise ValueError("Preserve existing native MCP peer identity and operator namespace")

    def check_infrastructure_admission(self, registrations):
        """Require installed enforcing registrations, not merely a ready server."""
        admission = self.values["platform"]["cetirun-operator"]["sandboxAdmission"]
        if admission.get("enabled") is not True or admission.get("enforce") is not True:
            raise ValueError("Infrastructure deployment requires rendered admission enforcement")
        pairs = (("ValidatingWebhookConfiguration", "sandbox-configuration.cetirun.microsoft.com",
                  "/validate-sandbox-configuration", ("agents", "teams", "sandboxes", "agentpolicies")),
                 ("MutatingWebhookConfiguration", "sandbox-agent.cetirun.microsoft.com", "/mutate-sandbox-agent", ("agents",)))
        for kind, hook_name, path, resources in pairs:
            name = "cetirun-sandbox-admission"
            documents = [doc for doc in self.documents["platform"]
                         if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name]
            if len(documents) != 1:
                raise ValueError("Infrastructure deployment requires both rendered admission registrations")
            rendered = [hook for hook in documents[0].get("webhooks", []) if hook.get("name") == hook_name]
            installed = [hook for hook in registrations.get((kind, name), []) if hook.get("name") == hook_name]
            if len(rendered) != 1 or len(installed) != 1:
                raise ValueError("Infrastructure deployment requires both installed admission registrations")
            # Required governance resources are cluster-scoped CRDs, not
            # Namespaces. Kubernetes ignores namespaceSelector for them;
            # managed clusters may inject one without narrowing these rules.
            for field, default in (("objectSelector", {}), ("matchConditions", []),
                                   ("matchPolicy", "Equivalent")):
                candidate = rendered[0].get(field) or default
                current = installed[0].get(field) or default
                if field == "matchConditions":
                    candidate = sorted(candidate, key=lambda value: json.dumps(value, sort_keys=True))
                    current = sorted(current, key=lambda value: json.dumps(value, sort_keys=True))
                if current != candidate:
                    raise ValueError("Infrastructure admission registration must retain its request matching")
            expected_service = {"name": name, "namespace": self.config["platform"]["namespace"], "path": path, "port": 443}
            for hook in (rendered[0], installed[0]):
                client = hook.get("clientConfig", {})
                service = {**client.get("service", {})}
                service.setdefault("port", 443)
                if (hook.get("failurePolicy") != "Fail" or client.get("url") or service != expected_service
                        or not client.get("caBundle") or client.get("caBundle") != rendered[0].get("clientConfig", {}).get("caBundle")):
                    raise ValueError("Infrastructure admission registration must retain its enforcing service and CA")
                required = [(operation, resource) for resource in resources for operation in ("CREATE", "UPDATE")]
                if kind == "ValidatingWebhookConfiguration":
                    required += [("DELETE", resource) for resource in resources if resource != "agents"]
                for operation, resource in required:
                    if not any(rule.get("scope", "*") in ("Cluster", "*")
                               and any(value in rule.get("operations", []) for value in (operation, "*"))
                               and any(value in rule.get("apiGroups", []) for value in ("cetirun.microsoft.com", "*"))
                               and any(value in rule.get("apiVersions", []) for value in ("v1alpha1", "*"))
                               and any(value in rule.get("resources", []) for value in (resource, "*", "*/*"))
                               for rule in hook.get("rules", [])):
                        raise ValueError("Infrastructure admission registration is missing required enforcement rules")

    @staticmethod
    def _model_routing(document):
        """Return chart-managed models and effective fallback mappings."""
        try:
            config = yaml.safe_load(document.get("data", {}).get("config.yaml", ""))
            models = config.get("model_list") if isinstance(config, dict) else None
            router = config.get("router_settings", {}) if isinstance(config, dict) else None
            general = config.get("general_settings", {}) if isinstance(config, dict) else None
        except yaml.YAMLError as error:
            raise ValueError("Existing AI Gateway model configuration is not valid YAML") from error
        if not isinstance(models, list) or not all(isinstance(item, dict) for item in models):
            raise ValueError("Existing AI Gateway model configuration has no usable model list")
        if not isinstance(router, dict):
            raise ValueError("Existing AI Gateway router settings are not usable")
        if not isinstance(general, dict):
            raise ValueError("Existing AI Gateway general settings are not usable")
        health_routing = general.get("enable_health_check_routing")
        if health_routing is None:
            health_routing = False
        if type(health_routing) is not bool:
            raise ValueError("Existing AI Gateway health-based routing setting is not usable")
        failover = router.get("enable_weighted_failover")
        if failover is None:
            failover = False
        strategy = router.get("routing_strategy", "simple-shuffle")
        if type(failover) is not bool or not isinstance(strategy, str) or not strategy:
            raise ValueError("Existing AI Gateway same-model failover settings are not usable")
        settings = config.get("litellm_settings", {})
        if not isinstance(settings, dict):
            raise ValueError("Existing AI Gateway provider authentication settings are not usable")
        refresh = settings.get("enable_azure_ad_token_refresh", False)
        if type(refresh) is not bool:
            raise ValueError("Existing AI Gateway provider token refresh setting is not usable")
        routes = {"model_list": models, "enable_weighted_failover": failover, "routing_strategy": strategy,
                  "enable_health_check_routing": health_routing, "enable_azure_ad_token_refresh": refresh}
        def affinity_checks(value):
            checks = [] if value is None else value
            if not isinstance(checks, list) or not all(isinstance(item, str) and item for item in checks):
                raise ValueError("Existing AI Gateway affinity checks are not usable")
            return checks

        routes["optional_pre_call_checks"] = affinity_checks(router.get("optional_pre_call_checks"))
        groups = router.get("model_group_affinity_config")
        groups = {} if groups is None else groups
        if not isinstance(groups, dict) or not all(isinstance(key, str) and key for key in groups):
            raise ValueError("Existing AI Gateway model affinity overrides are not usable")
        routes["model_group_affinity_config"] = {key: affinity_checks(value) for key, value in groups.items()}
        for field in ("fallbacks", "context_window_fallbacks"):
            entries = router.get(field)
            if entries is None:
                entries = []
            if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
                raise ValueError("Existing AI Gateway fallback mappings are not usable")
            routes[field] = entries
        return routes

    def check_model_routing(self):
        """Preserve chart-managed routes when modelRouting.mode=preserve."""
        if not self.config.get("_infrastructureOnly") or self.config.get("modelRouting", {}).get("mode") != "preserve":
            return
        gateway = self.values["platform"]["cetirun-ai-gateway"]
        if gateway.get("enabled", True) is False:
            return  # A separate release's routing is outside these manifests.
        chart_name = (gateway.get("nameOverride") or "cetirun-ai-gateway")[:63].rstrip("-")
        matches = [doc for doc in self.documents["platform"] if doc.get("kind") == "ConfigMap"
                   and doc.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/name") == chart_name
                   and "config.yaml" in doc.get("data", {})]
        if len(matches) != 1:
            raise ValueError("Rendered AI Gateway model configuration is unavailable")
        rendered = matches[0]
        namespace = self.config["platform"]["namespace"]
        name = rendered["metadata"]["name"]
        raw = self.kubectl("get", "configmap", name, "--namespace", namespace, "-o", "json")
        if not raw.strip():
            raise ValueError("Existing AI Gateway model configuration is unavailable")
        try:
            live = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError("Existing AI Gateway model configuration is not valid JSON") from error
        routes = self._model_routing(rendered)
        if self._model_routing(live) != routes:
            raise ValueError("Infrastructure deployment would change chart-managed AI Gateway model routes")
        variables = {value.removeprefix("os.environ/") for model in routes["model_list"]
                     for item in walk(model.get("litellm_params", {})) for value in item.values()
                     if isinstance(value, str) and value.startswith("os.environ/")}
        provider_identity = routes["enable_azure_ad_token_refresh"]
        if not (variables or provider_identity):
            return
        gateway_doc, gateway_container = self.rendered_component("platform", "gateway")
        current = json.loads(self.kubectl("get", "deployment", gateway_doc["metadata"]["name"],
                                         "--namespace", namespace, "-o", "json"))
        if variables:
            containers = [item for item in current.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
                          if item.get("name") == "gateway"]
            if len(containers) != 1 or self.provider_secret_binding(containers[0], variables) != self.provider_secret_binding(gateway_container, variables):
                raise ValueError("Infrastructure deployment would change the Gateway provider Secret binding")
        if provider_identity:
            self.check_provider_identity_binding(current, gateway_doc, namespace)

    def check_provider_identity_credentials(self):
        """Reject ambient credentials that override a route using Workload Identity."""
        gateway = self.values["platform"]["cetirun-ai-gateway"]
        if not gateway.get("enabled", True) or not gateway.get("providerIdentity", {}).get("enabled"):
            return
        secret = gateway["providerCredentials"].get("existingSecret")
        if not secret:
            return
        ambient_keys = set()
        for model in gateway["models"]:
            params = model.get("litellm_params", {})
            # Complete per-model authentication does not depend on Workload
            # Identity. Keep these references unchanged, including DB models.
            # A YAML azure_ad_token_provider string is not a callable and does
            # not disable LiteLLM's ambient credential fallback.
            credential_groups = (("api_key",), ("azure_ad_token",),
                                 ("tenant_id", "client_id", "client_secret"),
                                 ("client_id", "azure_username", "azure_password"))
            if any(all(isinstance(params.get(key), str) and params[key] for key in group)
                   for group in credential_groups):
                continue
            provider = str(params.get("model", "")).partition("/")[0]
            if provider not in ("azure_ai", "azure"):
                continue
            # LiteLLM and DefaultAzureCredential consult these before the
            # webhook's federated token. Scope and credential selectors can
            # also redirect authentication without supplying a key themselves.
            ambient_keys.update(("AZURE_CLIENT_SECRET", "AZURE_AD_TOKEN", "AZURE_USERNAME", "AZURE_PASSWORD",
                                 "AZURE_CLIENT_CERTIFICATE_PATH", "AZURE_CLIENT_CERTIFICATE_PASSWORD",
                                 "AZURE_CLIENT_SEND_CERTIFICATE_CHAIN", "AZURE_CERTIFICATE_PATH",
                                 "AZURE_CERTIFICATE_PASSWORD", "AZURE_CREDENTIAL", "AZURE_TOKEN_CREDENTIALS",
                                 "AZURE_SCOPE"))
            if provider == "azure_ai":
                ambient_keys.add("AZURE_AI_API_KEY")
            elif provider == "azure":
                ambient_keys.update(("AZURE_API_KEY", "AZURE_OPENAI_API_KEY"))
        if not ambient_keys:
            return
        namespace = self.config["platform"]["namespace"]
        # envFrom imports every key, including ones no route explicitly uses.
        # Request only key names from kubectl; never log credential values.
        conflicts = ambient_keys & self.secret_keys(namespace, secret)
        if conflicts:
            raise ValueError("Keyless Azure routes using providerIdentity conflict with provider Secret keys: "
                             + ", ".join(sorted(conflicts))
                             + "; use distinct Secret keys and explicit per-model os.environ references for other credentials")

    def check_provider_identity_binding(self, current, rendered, namespace):
        def service_account(deployment):
            template = deployment.get("spec", {}).get("template", {})
            name = template.get("spec", {}).get("serviceAccountName")
            if (not resource_name(name) or
                    template.get("metadata", {}).get("labels", {}).get("azure.workload.identity/use") != "true"):
                raise ValueError("Gateway provider Workload Identity requires a labeled Pod and named ServiceAccount")
            return name

        def binding(metadata):
            annotations = (metadata or {}).get("annotations", {})
            client = annotations.get("azure.workload.identity/client-id")
            tenant = annotations.get("azure.workload.identity/tenant-id")
            if not nonzero_uuid(client) or (tenant is not None and not nonzero_uuid(tenant)):
                raise ValueError("Gateway provider Workload Identity ServiceAccount binding is unavailable")
            return client.lower(), tenant.lower() if tenant else None

        name = service_account(rendered)
        if service_account(current) != name:
            raise ValueError("Infrastructure deployment would change the Gateway provider Workload Identity ServiceAccount")
        accounts = [doc["metadata"] for doc in self.documents["platform"] if doc.get("kind") == "ServiceAccount"
                    and doc["metadata"].get("name") == name and doc["metadata"].get("namespace", namespace) == namespace]
        if len(accounts) != 1 or binding(accounts[0]) != binding(self.resource("ServiceAccount", name, namespace)):
            raise ValueError("Infrastructure deployment would change the Gateway provider Workload Identity binding")

    @staticmethod
    def provider_secret_binding(container, variables):
        """The chart imports one required provider Secret without key remapping."""
        sources = container.get("envFrom", [])
        if len(sources) != 1 or any(entry.get("name") in variables for entry in container.get("env", [])):
            raise ValueError("Gateway provider Secret binding is unavailable or ambiguous")
        source = sources[0]
        reference = source.get("secretRef", {})
        if (source.get("prefix") or "configMapRef" in source or not resource_name(reference.get("name"))
                or reference.get("optional", False) is not False):
            raise ValueError("Gateway provider Secret binding must be required and unprefixed")
        return reference["name"]

    def check_external_istio(self, document):
        kind, metadata = document["kind"], document["metadata"]
        namespace, name = metadata.get("namespace", self.config["istio"]["namespace"]), metadata["name"]

        def read(field):
            # A bare Gateway resolves to the Gateway API when its CRDs are installed.
            qualified = "gateways.networking.istio.io" if kind == "Gateway" else kind
            return self.kubectl("get", qualified, name, "--namespace", namespace, "-o", "jsonpath={" + field + "}")

        def match(field, actual, expected):
            if actual != expected:
                raise ValueError(f"External Istio {kind} {namespace}/{name} {field} differs from the configured wiring")

        if kind in ("Gateway", "AuthorizationPolicy", "EnvoyFilter", "VirtualService", "ServiceEntry", "NetworkPolicy"):
            match("spec", json.loads(read(".spec") or "null"), document["spec"])
        elif kind == "Service" and name in ("oauth2-proxy", "oauth2-proxy-sessions"):
            current = json.loads(read(".spec") or "{}")
            match("selector", current.get("selector"), document["spec"]["selector"])
            match("type", current.get("type", "ClusterIP"), "ClusterIP")
            ports = [{**port, "protocol": port.get("protocol", "TCP")} for port in document["spec"]["ports"]]
            current_ports = [{**port, "protocol": port.get("protocol", "TCP")} for port in current.get("ports", [])]
            match("ports", current_ports, ports)
        elif kind == "Deployment" and name in ("oauth2-proxy", "oauth2-proxy-sessions"):
            template = document["spec"]["template"]
            match("selector", json.loads(read(".spec.selector") or "{}"), document["spec"]["selector"])
            if name == "oauth2-proxy":
                match("serviceAccountName", read(".spec.template.spec.serviceAccountName"), template["spec"]["serviceAccountName"])
            else:
                match("volumes", json.loads(read(".spec.template.spec.volumes") or "[]"), template["spec"]["volumes"])
            labels = json.loads(read(".spec.template.metadata.labels") or "{}")
            match("workload labels", {key: labels.get(key) for key in template["metadata"]["labels"]}, template["metadata"]["labels"])
            container_name = "oauth2-proxy" if name == "oauth2-proxy" else "valkey"
            container = next(item for item in template["spec"]["containers"] if item["name"] == container_name)
            prefix = f'.spec.template.spec.containers[?(@.name=="{container_name}")]'
            match("image", read(prefix + ".image"), container["image"])
            for field in ("command", "args", "ports", "envFrom"):
                match(field, json.loads(read(prefix + "." + field) or "[]"), container.get(field, []))
            match("environment names", sorted(read(prefix + ".env[*].name").split()), sorted(item["name"] for item in container["env"]))
            for entry in container["env"]:
                field = prefix + '.env[?(@.name=="' + entry["name"] + '")]'
                if "valueFrom" in entry:
                    match("environment reference " + entry["name"], json.loads(read(field + ".valueFrom") or "null"), entry["valueFrom"])
                else:
                    match("environment " + entry["name"], read(field + ".value"), entry["value"])
        elif kind == "ServiceAccount" and name == "oauth2-proxy":
            match("Workload Identity client", read(r".metadata.annotations.azure\.workload\.identity/client-id"),
                  metadata.get("annotations", {}).get("azure.workload.identity/client-id", ""))
        elif kind == "PersistentVolumeClaim" and name == "oauth2-proxy-sessions":
            match("accessModes", json.loads(read(".spec.accessModes") or "[]"), document["spec"]["accessModes"])
            if document["spec"].get("storageClassName"):
                match("storageClassName", read(".spec.storageClassName"), document["spec"]["storageClassName"])

    def is_public_tls(self, doc):
        def identity(value):
            metadata = value.get("metadata", {})
            return value.get("apiVersion"), value.get("kind"), metadata.get("namespace"), metadata.get("name")
        return self.ingress is not None and identity(doc) in {identity(value) for value in self.ingress.documents}

    def observability_tls_secret(self):
        """Name of the ADX-Mon ingestor's TLS Secret, as the observability chart names it."""
        chart = self.values["platform"].get(OBSERVABILITY, {})
        name = ((chart.get("ingestor") or {}).get("tls") or {}).get("secretName")
        return name or f"{OBSERVABILITY_INGESTOR}-tls"

    def json_resource(self, kind, name, namespace=""):
        args = ["get", kind, name, "--ignore-not-found", "-o", "json"]
        if namespace:
            args += ["--namespace", namespace]
        raw = self.kubectl(*args)
        return json.loads(raw) if raw.strip() else None

    def check_storage_classes(self):
        """Read-only L1 preflight verifying required StorageClasses, CSIDrivers, NFS CSI readiness,
        and Available=true platform.json (UID, provisioner) pins before Helm installation."""
        c, p = self.config, self.values["platform"]
        operator = p["cetirun-operator"]
        required = {name for kind, _, name, _ in self.references() if kind == "StorageClass" and name}
        portal = self.values.get("portal", p.get("cetirun-portal", {}))
        if "portal" in self.values or portal.get("enabled", True) is not False:
            portal_default = get_value(portal, "sandboxStorage.defaultStorageClassName")
            if isinstance(portal_default, str) and portal_default.strip():
                required.add(portal_default.strip())

        sandbox_pins = {}
        sources = active_sandbox_sources(operator)
        if sources:
            cm_ns = c["platform"]["namespace"]
            cm_name = str(sources.get("platformConfigMapName") or "").strip()
            if not cm_name:
                raise ValueError("enabled cetirun-operator.sandboxSources requires platformConfigMapName")
            cm = self.json_resource("configmap", cm_name, cm_ns)
            if not isinstance(cm, dict) or cm.get("kind") != "ConfigMap":
                raise ValueError(f"Required Sandbox platform ConfigMap is missing: {cm_ns}/{cm_name}")
            cm_meta = cm.get("metadata") or {}
            if cm_meta.get("deletionTimestamp"):
                raise ValueError(f"Required Sandbox platform ConfigMap is terminating: {cm_ns}/{cm_name}")
            if not str(cm_meta.get("uid") or "").strip():
                raise ValueError(f"Required Sandbox platform ConfigMap has no UID: {cm_ns}/{cm_name}")
            binary_data = cm.get("binaryData") or {}
            data = cm.get("data")
            if (isinstance(binary_data, dict) and "platform.json" in binary_data) or not isinstance(data, dict) or "platform.json" not in data:
                raise ValueError(f"ConfigMap {cm_ns}/{cm_name} must supply platform.json as text data")
            raw_platform = data["platform.json"]
            if (not isinstance(raw_platform, str) or not raw_platform.strip()
                    or len(raw_platform.encode("utf-8")) > PLATFORM_JSON_MAX_BYTES):
                raise ValueError(
                    f"platform.json in ConfigMap {cm_ns}/{cm_name} must be nonempty UTF-8 JSON of at most 512 KiB"
                )
            platform_doc = parse_strict_json_object(raw_platform, f"platform.json in ConfigMap {cm_ns}/{cm_name}")
            platform_required, sandbox_pins = platform_storage_class_requirements(platform_doc)
            required.update(platform_required)

        # Static skills PVs select Blob CSI independently of the StorageClass provisioner.
        provisioners = set()
        skills = get_value(operator, "cetirun.helmValues.skills") or {}
        if operator.get("enabled", True) and (operator["skillMarketplace"].get("enabled")
                or (skills.get("shared") and not skills.get("existingClaim"))):
            provisioners.add(BLOB_CSI_DRIVER)
        for sc_name in sorted(required):
            sc_doc = self.json_resource("storageclass", sc_name)
            if not isinstance(sc_doc, dict) or sc_doc.get("kind") != "StorageClass":
                raise ValueError(f"Required StorageClass is missing: {sc_name}")
            metadata = sc_doc.get("metadata") or {}
            if metadata.get("deletionTimestamp"):
                raise ValueError(f"Required StorageClass is terminating: {sc_name}")
            provisioner = str(sc_doc.get("provisioner") or "").strip()
            if not provisioner:
                raise ValueError(f"Required StorageClass {sc_name} has no provisioner")
            sc_uid = str(metadata.get("uid") or "").strip()
            if sc_name in sandbox_pins:
                pinned_uid, pinned_prov = sandbox_pins[sc_name]
                if sc_uid != pinned_uid:
                    raise ValueError(
                        f"StorageClass {sc_name} UID {sc_uid or '<empty>'} does not match platform.json pin {pinned_uid}"
                    )
                if provisioner != pinned_prov:
                    raise ValueError(
                        f"StorageClass {sc_name} provisioner {provisioner} does not match platform.json pin {pinned_prov}"
                    )
            provisioners.add(provisioner)

        for provisioner in sorted(provisioners):
            if provisioner.partition("/")[0] == "kubernetes.io" or provisioner in NON_CSI_PROVISIONERS:
                continue
            driver_doc = self.json_resource("csidriver", provisioner)
            if not isinstance(driver_doc, dict) or driver_doc.get("kind") != "CSIDriver":
                raise ValueError(f"Required CSIDriver is not registered: {provisioner}")
            if (driver_doc.get("metadata") or {}).get("deletionTimestamp"):
                raise ValueError(f"Required CSIDriver is terminating: {provisioner}")

        if any(p == NFS_CSI_PROVISIONER for p in provisioners):
            ctrl = self.json_resource("deployment", "csi-nfs-controller", "kube-system")
            ctrl_meta = (ctrl or {}).get("metadata") or {}
            ctrl_ready = int(((ctrl or {}).get("status") or {}).get("readyReplicas") or 0)
            if not isinstance(ctrl, dict) or ctrl.get("kind") != "Deployment" or ctrl_meta.get("deletionTimestamp") or ctrl_ready < 1:
                raise ValueError("Required NFS CSI controller Deployment kube-system/csi-nfs-controller is not Ready")
            node_ds = self.json_resource("daemonset", "csi-nfs-node", "kube-system")
            node_meta = (node_ds or {}).get("metadata") or {}
            node_ready = int(((node_ds or {}).get("status") or {}).get("numberReady") or 0)
            if not isinstance(node_ds, dict) or node_ds.get("kind") != "DaemonSet" or node_meta.get("deletionTimestamp") or node_ready < 1:
                raise ValueError("Required NFS CSI node DaemonSet kube-system/csi-nfs-node has no Ready replicas")

    def check_retained_postgresql(self):
        storage = self.config["platform"].get("postgresqlStorage")
        if not storage:
            return
        if "platform" not in self.existing_releases:
            raise ValueError("Retained PostgreSQL requires the existing platform Helm release; this mode cannot install a new release")
        namespace, release = (self.config["platform"][key] for key in ("namespace", "release"))
        name, claim = "cetirun-ai-gateway-postgresql", "data-cetirun-ai-gateway-postgresql-0"
        identities = {}

        def identity(kind, resource, ns=namespace):
            metadata = self.resource(kind, resource, ns)
            if not metadata or not metadata.get("uid") or metadata.get("deletionTimestamp"):
                raise ValueError(f"Retained PostgreSQL requires an existing, non-terminating {kind}")
            identities[(kind, ns, resource)] = metadata["uid"]
            return metadata

        metadata = identity("StatefulSet", name)
        annotations = metadata.get("annotations", {})
        if (annotations.get("meta.helm.sh/release-name"), annotations.get("meta.helm.sh/release-namespace")) != (release, namespace):
            raise ValueError("Retained PostgreSQL StatefulSet belongs to another release")
        identity("PersistentVolumeClaim", claim)
        identity("Secret", name)
        identity("StorageClass", storage["storageClassName"], "")
        desired = next(doc for doc in self.documents["platform"]
                       if doc["kind"] == "StatefulSet" and doc["metadata"]["name"] == name)["spec"]["volumeClaimTemplates"]
        templates = json.loads(self.selected_fields("StatefulSet", name, ("spec.volumeClaimTemplates",), namespace)[0])

        def normalized(templates):
            result = copy.deepcopy(templates)
            for template in result:
                # Kubernetes adds these defaults to embedded PVC templates. Do
                # not discard arbitrary fields, explicit storageClassName, or
                # a nonempty status/metadata field when comparing templates.
                if template.get("apiVersion") == "v1":
                    del template["apiVersion"]
                if template.get("kind") == "PersistentVolumeClaim":
                    del template["kind"]
                if template.get("metadata", {}).get("creationTimestamp", "missing") is None:
                    del template["metadata"]["creationTimestamp"]
                if template.get("spec", {}).get("volumeMode") == "Filesystem":
                    del template["spec"]["volumeMode"]
                if template.get("status") in ({}, {"phase": "Pending"}):
                    del template["status"]
            return result

        if normalized(templates) != normalized(desired):
            raise ValueError("Retained PostgreSQL volumeClaimTemplates differ from the rendered chart; refusing an immutable storage change")
        raw_spec, phase = self.selected_fields("PersistentVolumeClaim", claim, ("spec", "status.phase"), namespace)
        spec = json.loads(raw_spec)
        expected = desired[0]["spec"]
        if (phase != "Bound" or not resource_name(spec.get("volumeName"))
                or spec.get("storageClassName") != storage["storageClassName"]
                or spec.get("accessModes") != expected["accessModes"]
                or spec.get("volumeMode", "Filesystem") != "Filesystem"
                or spec.get("resources", {}).get("requests") != expected["resources"]["requests"]):
            raise ValueError("Retained PostgreSQL PVC must be Bound with the expected class, access mode, and storage request")
        volume = spec["volumeName"]
        identity("PersistentVolume", volume, "")
        binding, volume_class = self.selected_fields("PersistentVolume", volume, ("spec.claimRef", "spec.storageClassName"))
        binding = json.loads(binding)
        if (binding.get("uid"), binding.get("namespace"), binding.get("name"), volume_class) != (
                identities[("PersistentVolumeClaim", namespace, claim)], namespace, claim, storage["storageClassName"]):
            raise ValueError("Retained PostgreSQL PV does not bind the exact retained PVC")
        for (kind, ns, resource), uid in identities.items():
            current = self.resource(kind, resource, ns) or {}
            if current.get("uid") != uid or current.get("deletionTimestamp"):
                raise ValueError("Retained PostgreSQL identity changed while checking storage")
        snapshot = (identities, templates, spec)
        if self.retained_database_pin is not None and snapshot != self.retained_database_pin:
            raise ValueError("Retained PostgreSQL identity or storage changed during deployment")
        self.retained_database_pin = copy.deepcopy(snapshot)

    def database_binding(self, document):
        """Require all Gateway consumers to use the same database binding."""
        pod = document.get("spec", {}).get("template", {}).get("spec", {})
        gateways = [item for item in pod.get("containers", []) if item.get("name") == "gateway"]
        if len(gateways) != 1:
            raise ValueError("Gateway database consumer is unavailable or ambiguous")
        expected = self.secret_environment_binding(gateways[0], "DATABASE_URL")
        for container in [*pod.get("initContainers", []), *pod.get("containers", [])]:
            if container.get("name") == "migrate" or any(entry.get("name") == "DATABASE_URL" for entry in container.get("env", [])):
                if self.secret_environment_binding(container, "DATABASE_URL") != expected:
                    raise ValueError("Gateway and migration DATABASE_URL Secret bindings must match")
        return {"DATABASE_URL": expected,
                "LITELLM_SALT_KEY": self.secret_environment_binding(gateways[0], "LITELLM_SALT_KEY")}

    def check_gateway_database_binding(self):
        """Preserve database bindings and required chart-owned Gateway keys."""
        if not self.config.get("_infrastructureOnly"):
            return
        if self.values["platform"].get("cetirun-ai-gateway", {}).get("enabled", True) is False:
            if any(item.get("name") == "gateway" for doc in self.documents["platform"]
                   if doc.get("kind") == "Deployment"
                   for item in doc.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])):
                raise ValueError("Disabled Gateway unexpectedly rendered a database consumer")
            return
        rendered, gateway = self.rendered_component("platform", "gateway")
        namespace = rendered["metadata"].get("namespace", self.config["platform"]["namespace"])
        raw = self.kubectl("get", "deployment", rendered["metadata"]["name"], "--namespace", namespace, "-o", "json")
        try:
            live = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError("Existing Gateway Deployment is not valid JSON") from error
        bindings = self.database_binding(rendered)
        if self.database_binding(live) != bindings:
            raise ValueError("Infrastructure deployment would change the Gateway DATABASE_URL or LITELLM_SALT_KEY Secret binding")
        bindings["LITELLM_MASTER_KEY"] = self.secret_environment_binding(gateway, "LITELLM_MASTER_KEY")
        for secret_name, key in bindings.values():
            proposed = [doc for doc in self.documents["platform"] if doc.get("kind") == "Secret"
                        and doc.get("metadata", {}).get("name") == secret_name
                        and doc["metadata"].get("namespace", self.config["platform"]["namespace"]) == namespace]
            if proposed and (len(proposed) != 1 or not (proposed[0].get("data", {}).get(key) or proposed[0].get("stringData", {}).get(key))):
                raise ValueError("Rendered Gateway Secret would remove a required database, salt, or master key")

    def installed_objects(self, name):
        """API version, kind and name of each object of the installed release that helm upgrade builds first: the
        deployed revision, or the latest one when none is deployed. The manifest holds rendered Secrets, so only
        these three fields leave this function."""
        section = self.config[name]
        history = json.loads(self.helm("history", section["release"], "--namespace", section["namespace"],
                                       "--max", "20", "-o", "json") or "[]")
        if not history:
            return []
        deployed = [entry for entry in history if entry.get("status") == "deployed"]
        revision = (deployed or history)[-1]["revision"]
        manifest = self.helm("get", "manifest", section["release"], "--namespace", section["namespace"],
                             "--revision", str(revision))
        return [(doc["apiVersion"], doc["kind"], (doc.get("metadata") or {}).get("name", ""))
                for doc in yaml.safe_load_all(manifest) if isinstance(doc, dict) and doc.get("apiVersion") and doc.get("kind")]

    def check_release_apis(self):
        """Before an upgrade, Helm builds the objects of the installed release. If the cluster no longer serves the
        API of one of them, every upgrade of that release fails before Helm writes a revision, and its error is
        withheld here. Turning Azure Monitor managed Prometheus off, for example, removes the API of the AI
        Gateway's PodMonitor that earlier platform releases hold."""
        c = self.config
        names = [name for name in self.chart_specs if name in self.existing_releases
                 and (name != "istio" or c["istio"].get("mode", "manage") == "manage")]
        if not names:
            return
        served = set(self.kubectl("api-versions").split())
        kinds = {}
        for name in names:
            missing = []
            for api, kind, object_name in self.installed_objects(name):
                if api in served and api not in kinds:
                    path = f"/apis/{api}" if "/" in api else f"/api/{api}"
                    kinds[api] = {entry.get("kind") for entry in json.loads(self.kubectl("get", "--raw", path)).get("resources", [])
                                  if "/" not in entry.get("name", "")}
                if api not in served or kind not in kinds[api]:
                    missing.append((api, kind, object_name))
            if missing:
                section = c[name]
                listed = ", ".join(f"{kind} {object_name} ({api})" for api, kind, object_name in missing[:5])
                hint = ("; turning Azure Monitor managed Prometheus off removes azmonitoring.coreos.com, and the "
                        "infrastructure documentation shows how to continue"
                        if any(api.partition("/")[0] == "azmonitoring.coreos.com" for api, _, _ in missing) else "")
                raise ValueError(f"Helm cannot upgrade {section['namespace']}/{section['release']}: the installed release holds "
                                 f"{listed}, which this cluster no longer serves{hint}")

    def check_kubectl_version(self):
        versions = json.loads(self.kubectl("version", "-o", "json"))
        parsed = {}
        for component in ("clientVersion", "serverVersion"):
            version = versions.get(component, {})
            major = re.fullmatch(r"[0-9]+", str(version.get("major", "")))
            minor = re.fullmatch(r"([0-9]+)\+?", str(version.get("minor", "")))
            if not major or not minor:
                raise ValueError("kubectl version must report parseable clientVersion and serverVersion")
            parsed[component] = (int(major[0]), int(minor[1]))
        client, server = parsed["clientVersion"], parsed["serverVersion"]
        if server < (1, 37):
            raise ValueError("Enforced admission requires Kubernetes 1.37 or newer")
        if client[0] != server[0] or abs(client[1] - server[1]) > 1:
            raise ValueError(f"kubectl {client[0]}.{client[1]} is outside the supported one-minor skew of Kubernetes "
                             f"{server[0]}.{server[1]}; select a compatible kubectl on PATH before retrying")

    def inspect_image(self, reference):
        immutable = re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", reference) is not None
        if immutable and reference in self.verified_image_digests:
            return
        self.run(["docker", "buildx", "imagetools", "inspect", reference])
        if immutable:
            self.verified_image_digests.add(reference)

    def preflight(self):
        c = self.config
        self.existing_releases.clear()
        if self.ingress:
            self.ingress.ingress_ownership_check()
        target = self.kubectl("config", "view", "--minify", "-o", 'jsonpath={.contexts[0].context.cluster}{"\\n"}{.clusters[0].cluster.server}')
        if target.splitlines() != [c["target"]["cluster"], c["target"]["server"]]:
            raise ValueError("The selected context does not match target.cluster and target.server")
        if (self.resource("namespace", "kube-system") or {}).get("uid") != c["target"]["clusterUID"]:
            raise ValueError("target.clusterUID does not match this cluster's kube-system UID")
        self.check_kubectl_version()
        self.check_cetiadmin_api_access()
        for kind in ("gateways.networking.istio.io", "virtualservices.networking.istio.io", "authorizationpolicies.security.istio.io"):
            if not self.resource("customresourcedefinition", kind):
                raise ValueError(f"Managed Istio prerequisite is missing: {kind}")
        self.check_internal_surface()
        for field in ("controlPlane", "ingress"):
            namespace, deployment = c["istio"][f"{field}Namespace"], c["istio"][f"{field}Deployment"]
            # A missing Deployment would only fail rollout status, whose output is
            # withheld. AKS managed Istio adds the revision to these names.
            if not self.resource("deployment", deployment, namespace):
                revisioned = f"{deployment}-{c['istio']['revision']}"
                hint = f"; AKS managed Istio adds the revision to the name, and {revisioned} exists" \
                    if self.resource("deployment", revisioned, namespace) else ""
                raise ValueError(f"The configured istio.{field}Deployment {namespace}/{deployment} does not exist{hint}")
            self.kubectl("rollout", "status", f"deployment/{deployment}", "--namespace", namespace, "--timeout=180s")
        if not self.resource("serviceaccount", c["istio"]["ingressServiceAccount"], c["istio"]["ingressNamespace"]):
            raise ValueError("The configured Istio ingress ServiceAccount is missing")
        for name in self.chart_specs:
            section = c[name]
            metadata = self.resource("namespace", section["namespace"])
            self.namespaces[section["namespace"]] = metadata
            label = (metadata or {}).get("labels", {}).get("istio.io/rev")
            if self.published_artifacts and metadata is None:
                raise ValueError(f"{section['namespace']} must already exist for a published deployment")
            if name != "istio" and metadata is not None:
                if label and label != c["istio"]["revision"]:
                    raise ValueError(f"{section['namespace']} uses another Istio revision; refusing to replace it")
                if self.published_artifacts and label != c["istio"]["revision"]:
                    raise ValueError(f"{section['namespace']} must already be labeled with Istio revision "
                                     f"{c['istio']['revision']}; refusing an implicit namespace mutation")
            # Helm's --filter is client-side. Limit Secret reads at the API;
            # infrastructure preflight uses the same active-revision query as
            # its preservation guard, retaining pending/failed operations.
            releases = json.loads(self.helm("list", "--deployed", "--failed", "--pending", "--uninstalling", "--uninstalled", "--superseded",
                                            "--namespace", section["namespace"], "--filter", f"^{section['release']}$",
                                            "--selector", "owner=helm,name=" + section["release"] +
                                            (",status!=superseded" if c.get("_infrastructureOnly") else ""), "-o", "json"))
            if releases:
                if c.get("_internalOnly") and not self.internal_stage_receipt_valid():
                    raise ValueError("--internal-only is only for a new CetiRun installation; an existing release requires the full public deployment path")
                if releases[0]["status"].startswith("pending-"):
                    raise ValueError(f"Release {section['release']} has an unfinished operation")
                if (name == "platform" and c["platform"].get("postgresqlStorage")
                        and releases[0]["status"] not in ("deployed", "failed")):
                    raise ValueError("Retained PostgreSQL requires a deployed or failed platform Helm release")
                if name == "platform":
                    if self.ingress:
                        if self.ingress.platform_state == "full":
                            self.existing_releases.add(name)
                    else:
                        previous = json.loads(self.helm("get", "values", section["release"], "--namespace", section["namespace"], "-o", "json")) or {}
                        if c.get("_infrastructureOnly"):
                            old_tls = previous.get("publicTLS", {})
                            new_tls = self.values["platform"].get("publicTLS", {})
                            if old_tls.get("enabled") or new_tls.get("enabled"):
                                defaults = yaml_file(self.chart_roots["platform"] / "values.yaml")["publicTLS"]
                                if merge(defaults, old_tls) != new_tls:
                                    raise ValueError("Infrastructure deployment must retain existing publicTLS configuration")
                        elif previous.get("publicTLS", {}).get("enabled"):
                            raise ValueError("Cannot disable managed publicTLS during a platform upgrade; migrate it separately")
                        self.existing_releases.add(name)
                else:
                    self.existing_releases.add(name)
            # Keep the existing-release guard above, but the internal stage does
            # not install or consume this release's public objects.
            if name == "istio" and c.get("_internalOnly"):
                continue
            # A resource of a kind that this release defines cannot exist before
            # its definition does, and its API cannot be read until then.
            defined = {(doc["spec"]["group"], doc["spec"]["names"]["kind"]): doc["metadata"]["name"]
                       for doc in self.documents[name] if doc["kind"] == "CustomResourceDefinition"}
            for doc in self.documents[name]:
                if self.is_public_tls(doc):
                    continue  # Fully qualified API reads and owner/spec checks belong to the TLS phase.
                kind, metadata = doc["kind"], doc["metadata"]
                definition = defined.get((doc["apiVersion"].rpartition("/")[0], kind))
                if definition and not self.resource("CustomResourceDefinition", definition):
                    continue
                namespace = "" if kind in CLUSTER_KINDS else metadata.get("namespace", section["namespace"])
                qualified = "gateways.networking.istio.io" if kind == "Gateway" else kind
                current = self.resource(qualified, metadata["name"], namespace)
                if current:
                    annotations = current.get("annotations", {})
                    if (annotations.get("meta.helm.sh/release-name"), annotations.get("meta.helm.sh/release-namespace")) != (section["release"], section["namespace"]):
                        raise ValueError(f"Refusing to adopt {kind} {namespace}/{metadata['name']} from another owner")
                    if name == "platform" and self.ingress and self.ingress.platform_state != "full":
                        raise ValueError("Certificate bootstrap has surviving platform resources; refusing regeneration or downgrade")
                    if kind == "Secret" and not set(doc.get("data", {})).issubset(self.secret_keys(namespace, metadata["name"])):
                        raise ValueError(f"Retained Secret {namespace}/{metadata['name']} is missing required keys; refusing regeneration")
                    if name == "istio" and c["istio"].get("mode", "manage") == "external" and kind != "Secret":
                        self.check_external_istio(doc)
                elif name == "istio" and c["istio"].get("mode", "manage") == "external" and kind != "Secret":
                    raise ValueError(f"External Istio is missing required {kind} {namespace}/{metadata['name']}")
                elif name in self.existing_releases and kind == "Secret":
                    adding_sessions = (name == "istio" and c["istio"].get("mode", "manage") == "manage"
                        and metadata["name"] == "oauth2-proxy-sessions"
                        and not self.resource("Deployment", "oauth2-proxy-sessions", namespace)
                        and not self.resource("PersistentVolumeClaim", "oauth2-proxy-sessions", namespace))
                    # Turning the ADX-Mon collection on for an installed platform adds the
                    # ingestor's TLS Secret; once the ingestor exists, the Secret is kept.
                    adding_observability = (name == "platform" and metadata["name"] == self.observability_tls_secret()
                        and not self.resource("StatefulSet", OBSERVABILITY_INGESTOR, namespace))
                    if not adding_sessions and not adding_observability:
                        raise ValueError(f"Retained Secret {namespace}/{metadata['name']} is missing; refusing regeneration")
        self.check_release_apis()
        if not self.values["platform"]["cetirun-operator"]["enabled"]:
            if "platform" not in self.existing_releases:
                raise ValueError("Operator removal requires the existing platform release")
            self.check_cetiadmin_stopped()
        self.check_existing_controls()
        self.check_model_routing()
        if c.get("_infrastructureOnly") and not self.enforced:
            raise ValueError("Infrastructure deployment requires existing admission enforcement")
        self.check_cetiadmin_migration()
        self.check_agent_mcp_conflicts()
        self.check_excluded_agent_images()
        for kind, namespace, name, key in self.references():
            if self.defer_public_tls and (kind, namespace, name) == ("Secret", c["istio"]["ingressNamespace"], "cetirun-tls"):
                continue
            metadata = self.resource(kind, name, namespace)
            if not metadata:
                raise ValueError(f"Required {kind} reference is missing: {namespace}/{name}")
            admission = self.values["platform"]["cetirun-operator"]["sandboxAdmission"]
            if kind == "ConfigMap" and name == admission["coordinationConfigMapName"] and metadata.get("uid") != admission["coordinationConfigMapUID"]:
                raise ValueError("The admission coordination ConfigMap UID does not match the configured authority")
            if kind == "Secret" and key and key not in self.secret_keys(namespace, name):
                raise ValueError(f"Required Secret key is missing: {namespace}/{name}:{key}")
        self.check_provider_identity_credentials()
        self.check_storage_classes()
        self.check_istio_redirection()
        if not c.get("_internalOnly"):
            self.check_mesh_configuration()
            if c["istio"].get("mode", "manage") == "external" and "istio" not in self.existing_releases:
                raise ValueError("istio.mode=external requires the named existing CetiRun Istio release")
            tls = self.resource("Secret", "cetirun-tls", c["istio"]["ingressNamespace"])
            owner = (tls or {}).get("annotations", {})
            owns_tls = (owner.get("meta.helm.sh/release-name"), owner.get("meta.helm.sh/release-namespace")) == (c["istio"]["release"], c["istio"]["namespace"])
            if c["istio"].get("tlsMode", "external") == "retain":
                if not owns_tls or "istio" not in self.existing_releases:
                    raise ValueError("tlsMode=retain requires the existing release's chart-owned cetirun-tls Secret")
            elif owns_tls and c["istio"].get("mode", "manage") == "manage":
                raise ValueError("The Istio release owns cetirun-tls; use tlsMode=retain or a separately approved ownership migration")
        database = "cetirun-ai-gateway-postgresql"
        if (bundled_postgresql_enabled(self.values["platform"]["cetirun-ai-gateway"])
                and self.resource("PersistentVolumeClaim", f"data-{database}-0", c["platform"]["namespace"])
                and not self.resource("Secret", database, c["platform"]["namespace"])):
            raise ValueError("Retained PostgreSQL data has no password Secret; refusing to generate a replacement")
        self.check_retained_postgresql()
        self.check_gateway_database_binding()
        self.check_tls()
        if self.published_artifacts:
            locked_images = self.published_artifacts.get("images", {})
            for entry in release_inventory(c)["images"]:
                lock = locked_images.get(entry["name"])
                reference = lock.get("reference") if isinstance(lock, dict) else None
                if not isinstance(reference, str) or not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", reference):
                    raise ValueError(f"published artifact lock is missing immutable image {entry['name']}")
                self.inspect_image(reference)
        else:
            for entry in release_inventory(c)["images"]:
                self.inspect_image(f"{c['release']['registry']}/{entry['name']}:{c['release']['version']}")
        # Retained instance approvals are not infrastructure artifacts. Their
        # exact configuration and existing Agent membership are guarded by the
        # infrastructure entry point; registry access belongs to creation/upgrade.
        if not c.get("_infrastructureOnly"):
            for image in self.values["platform"]["cetirun-operator"]["customRuntime"]["approvedImages"]:
                self.inspect_image(image)
        admin = self.values["platform"]["cetirun-operator"]["cetiadmin"]
        if admin["enabled"] and admin["runtime"].get("image"):
            self.inspect_image(admin["runtime"]["image"])
        if self.published_artifacts:
            locked_charts = self.published_artifacts.get("charts", {})
            for logical, chart_path in self.chart_specs.items():
                package_name = chart_package(logical)
                lock = locked_charts.get(package_name)
                archive = Path(lock.get("path", "")).resolve() if isinstance(lock, dict) else None
                expected = lock.get("sha256") if isinstance(lock, dict) else None
                if archive is None or not archive.is_file() or not isinstance(expected, str):
                    raise ValueError(f"published artifact lock is missing chart {package_name}")
                actual = "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()
                if actual != expected or self.charts.get(logical) != archive:
                    raise ValueError(f"published chart {package_name} changed after render")
                self.run(["helm", "show", "chart", str(archive)])
        else:
            for entry in release_inventory(c)["charts"]:
                self.run(["helm", "show", "chart", f"oci://{c['release']['registry']}/helm/{entry['name']}", "--version", c["release"]["version"]])

    def oauth_service(self):
        return f"oauth2-proxy.{self.config['istio']['namespace']}.svc.cluster.local"

    def check_mesh_configuration(self):
        c = self.config
        mesh = self.kubectl("get", "configmap", c["istio"]["meshConfigMap"], "--namespace", c["istio"]["controlPlaneNamespace"], "--ignore-not-found", "-o", "json")
        if mesh.strip():
            document = json.loads(mesh)
            self.mesh_uid = document["metadata"]["uid"]
            _, changed = validate_mesh_configmap(document, self.oauth_service(), published=bool(self.published_artifacts))
            if changed and c["istio"].get("mode", "manage") == "external":
                raise ValueError("External Istio has no matching OAuth2 provider/header configuration")
        else:
            if self.published_artifacts:
                raise ValueError("Published deployment requires the existing OAuth2 mesh ConfigMap")
            # The helper creates a missing ConfigMap. AKS managed Istio reads only
            # istio-shared-configmap-<revision>, so another name leaves the OAuth2
            # provider out of the mesh.
            shared = f"istio-shared-configmap-{c['istio']['revision']}"
            if shared != c["istio"]["meshConfigMap"] and self.resource("configmap", shared, c["istio"]["controlPlaneNamespace"]):
                raise ValueError(f"The configured istio.meshConfigMap {c['istio']['controlPlaneNamespace']}/{c['istio']['meshConfigMap']} "
                                 f"does not exist, and AKS managed Istio reads {shared}, which exists")
            if c["istio"].get("mode", "manage") == "external":
                raise ValueError("External Istio requires the existing OAuth2 mesh provider")

    def check_istio_redirection(self):
        """Require managed Istio InitContainers traffic redirection; reject CNIChaining or unknown mode."""
        c = self.config
        control_ns = c["istio"]["controlPlaneNamespace"]
        revision = c["istio"]["revision"]
        cni_daemonsets = (
            "azure-service-mesh-istio-cni-addon-node",
            f"azure-service-mesh-istio-cni-addon-node-{revision}",
            f"istio-cni-node-{revision}",
            "istio-cni-node",
        )
        for ns in dict.fromkeys((control_ns, "kube-system")):
            for ds_name in dict.fromkeys(cni_daemonsets):
                if self.resource("daemonset", ds_name, ns):
                    raise ValueError("Managed Istio must use proxyRedirectionMechanism: InitContainers; "
                                     f"CNIChaining DaemonSet {ns}/{ds_name} is not supported")
        cm_name = f"istio-sidecar-injector-{revision}" if revision else "istio-sidecar-injector"
        raw = self.kubectl("get", "configmap", cm_name, "--namespace", control_ns, "--ignore-not-found", "-o", "json")
        if not raw.strip():
            raise ValueError("Cannot verify managed Istio proxyRedirectionMechanism: InitContainers; "
                             f"sidecar injector ConfigMap {control_ns}/{cm_name} is missing")
        try:
            document = json.loads(raw)
            values_raw = (document.get("data") or {}).get("values", "")
            injector_values = json.loads(values_raw) if isinstance(values_raw, str) and values_raw.strip() else None
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("Cannot verify managed Istio proxyRedirectionMechanism: InitContainers; "
                             f"sidecar injector ConfigMap {control_ns}/{cm_name} has invalid values JSON") from error
        if not isinstance(injector_values, dict):
            raise ValueError("Cannot verify managed Istio proxyRedirectionMechanism: InitContainers; "
                             f"sidecar injector ConfigMap {control_ns}/{cm_name} omits values")
        pilot_cni = get_value(injector_values, "pilot.cni.enabled")
        istio_cni = get_value(injector_values, "istio_cni.enabled")
        if pilot_cni is True or istio_cni is True:
            raise ValueError("Managed Istio must use proxyRedirectionMechanism: InitContainers; "
                             f"CNIChaining is enabled in {control_ns}/{cm_name}")
        if (not (pilot_cni is None or pilot_cni is False)
                or not (istio_cni is None or istio_cni is False)
                or (pilot_cni is None and istio_cni is None)):
            raise ValueError("Cannot verify managed Istio proxyRedirectionMechanism: InitContainers; "
                             f"{control_ns}/{cm_name} does not declare CNI redirection disabled")

    def retained_tls_values(self):
        """Carry only the chart-owned TLS material into a reset-values upgrade."""
        section = self.config["istio"]
        namespace = section["ingressNamespace"]
        before = self.resource("secret", "cetirun-tls", namespace)
        owner = (before or {}).get("annotations", {})
        if (not before or not before.get("uid") or before.get("deletionTimestamp") or
                (owner.get("meta.helm.sh/release-name"), owner.get("meta.helm.sh/release-namespace")) !=
                (section["release"], section["namespace"])):
            raise ValueError("retained TLS Secret ownership is unavailable")
        tls = {"enabled": True}
        for key, field in (("cert", r"tls\.crt"), ("key", r"tls\.key")):
            encoded = self.kubectl("get", "secret", "cetirun-tls", "--namespace", namespace, "-o",
                                   "jsonpath={.data." + field + "}")
            try:
                tls[key] = base64.b64decode(encoded, validate=True).decode("ascii")
                if not tls[key]:
                    raise ValueError()
            except (ValueError, UnicodeError):
                raise ValueError("retained TLS Secret material is unavailable") from None
        after = self.resource("secret", "cetirun-tls", namespace)
        if not after or any(before.get(key) != after.get(key) for key in ("uid", "resourceVersion")):
            raise ValueError("retained TLS Secret changed during read")
        return {"tls": tls}, before

    def upgrade(self, name, values=None, *, expected_revision=None):
        if self.published_artifacts and (type(expected_revision) is not int or expected_revision < 1):
            raise ValueError("published upgrade requires an explicit expected release revision")
        section = self.config[name]
        if self.published_artifacts:
            package_name = chart_package(name)
            entry = self.published_artifacts.get("charts", {}).get(package_name, {})
            archive = Path(entry.get("path", "")).resolve()
            expected = entry.get("sha256")
            if not archive.is_file() or "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest() != expected:
                raise ValueError(f"published chart {package_name} changed before upgrade")
            if self.charts.get(name) != archive:
                raise ValueError(f"published chart {package_name} is not the rendered archive")
        if name == "platform":
            self.check_retained_postgresql()
            access = get_value(self.values, "platform.cetirun-operator.cetiadmin.kubernetes") or {}
            path = self.files.get(values or name)
            rendered = path.read_text() if path is not None and path.is_file() else ""
            if (access.get("apiAudience") == CETIADMIN_TARGET_AUDIENCE or CETIADMIN_TARGET_CIDR in (access.get("apiEgressCIDRs") or [])
                    or CETIADMIN_TARGET_AUDIENCE in rendered or CETIADMIN_TARGET_CIDR in rendered):
                raise ValueError("The CetiAdmin API inputs were not read from the target; deployment did not write them")
        if name == "platform" and not self.values["platform"]["cetirun-operator"]["enabled"]:
            self.check_cetiadmin_stopped()
        elif name == "platform":
            self.check_cetiadmin_migration()
        print(f"==> Upgrade {section['namespace']}/{section['release']}", flush=True)
        timeout = "10m"
        if name == "platform":
            timeout = str(max(600, self.values["platform"]["cetirun-operator"]["cetiadmin"]["hookTimeoutSeconds"] + 60)) + "s"
        args = ["upgrade"]
        # Published deployments only target the three pre-existing releases.
        # Omitting --install prevents a missing release from becoming an
        # unexpected bootstrap during an upgrade. Source-based make deploy
        # retains its existing bootstrap behavior.
        if not self.published_artifacts:
            args.append("--install")
        args += [section["release"], str(self.charts[name]), "--namespace", section["namespace"],
                "--values", str(self.files[values or name]), "--timeout", timeout]
        retained, tls_pin = None, None
        if name == "istio" and section.get("tlsMode") == "retain":
            retained, tls_pin = self.retained_tls_values()
            if not tls_pin.get("resourceVersion"):
                raise ValueError("retained TLS Secret version is unavailable")
            if not self.published_artifacts:
                history = json.loads(self.helm("history", section["release"], "--namespace", section["namespace"],
                                               "--max", "1", "-o", "json"))
                if (not isinstance(history, list) or len(history) != 1 or history[0].get("status") != "deployed" or
                        not str(history[0].get("revision", "")).isdigit() or int(history[0]["revision"]) < 1):
                    raise ValueError("retained TLS requires a deployed release revision")
                expected_revision = int(history[0]["revision"])
        if self.published_artifacts or retained:
            guard = ROOT / "scripts" / "helm_revision_guard.py"
            args += ["--post-renderer", str(guard)]
            guard_args = ["--expected-revision", str(expected_revision), "--release", section["release"],
                          "--namespace", section["namespace"], "--context", self.config["target"]["context"]]
            if tls_pin:
                guard_args += ["--tls-secret-namespace", section["ingressNamespace"], "--tls-secret-name", "cetirun-tls",
                               "--tls-secret-uid", tls_pin["uid"], "--tls-secret-resource-version", tls_pin["resourceVersion"]]
            for argument in guard_args:
                args.append("--post-renderer-args=" + argument)
        # Reusing live values silently merges removed selectors and other
        # settings into the upgrade. Only chart-owned TLS is retained; every
        # non-TLS value comes from exactly the candidate that was previewed.
        args.append("--reset-values")
        if not self.config["release"].get("clientOpenAPIValidation", True):
            args.append("--disable-openapi-validation")
        if retained:
            # TemporaryFile is mode 0600 and removed on both success and error.
            # Never put TLS material in argv, previews or the public report.
            with tempfile.NamedTemporaryFile(mode="w", dir=self.scratch, suffix="-retained-tls.json") as tls_file:
                json.dump(retained, tls_file)
                tls_file.flush()
                self.helm(*args, "--values", tls_file.name)
        else:
            self.helm(*args)
        if name == "platform":
            self.check_retained_postgresql()

    def ready(self, name, documents=None):
        section = self.config[name]
        workloads = [doc for doc in (self.documents[name] if documents is None else documents)
                     if doc["kind"] in ("Deployment", "StatefulSet")]
        workloads.sort(key=lambda doc: (doc["kind"] != "StatefulSet", "valkey" not in doc["metadata"]["name"]))
        for doc in workloads:
            namespace, workload = doc["metadata"].get("namespace", section["namespace"]), doc["metadata"]["name"]
            self.kubectl("rollout", "status", f"{doc['kind'].lower()}/{workload}", "--namespace", namespace, "--timeout=600s")
            if name in ("portal", "broker") or workload in ("cetirun-operator", "cetirun-portal", "cetirun-agent-broker", "cetirun-connections-mcp"):
                selector = ",".join(f"{key}={value}" for key, value in doc["spec"]["selector"]["matchLabels"].items())
                output = self.kubectl("get", "pods", "--namespace", namespace, "--selector", selector, "-o",
                                      'jsonpath={range .items[*]}{.spec.containers[*].name}{" "}{.spec.initContainers[*].name}{"\\n"}{end}')
                if not output.strip() or any("istio-proxy" not in line.split() for line in output.splitlines()):
                    raise ValueError(f"{workload} is missing the required Istio sidecar")
                requires_auth_sdk = any(container.get("name") == "auth-sdk"
                                        for container in doc["spec"]["template"]["spec"].get("containers", []))
                if name == "broker" and requires_auth_sdk and any("auth-sdk" not in line.split() for line in output.splitlines()):
                    raise ValueError("Broker pods are missing the Auth SDK")

    def resolve_public_domain(self, domain):
        self.config, self.values = configuration(self.config["_source"], domain=domain)
        self.render()
        self.preflight()

    def execute(self, *, before_upgrade=None, after_upgrade=None):
        for key in ("registry", "version"):
            print(f"Deployment {key}: {self.config['release'][key]} "
                  f"(from {self.config['_releaseOrigins'][key]})", flush=True)
        if self.ingress:
            self.ingress.load_state()
            self.ingress.preflight()
            self.defer_public_tls = True
            if self.ingress.domain:
                self.resolve_public_domain(self.ingress.domain)
            else:
                self.preflight()
            complete = lambda: self.execute_platform(before_upgrade=before_upgrade, after_upgrade=after_upgrade)
            result = self.ingress.prepare(resolved=self.resolve_public_domain, complete=complete)
            print(json.dumps(result, indent=2))
        else:
            self.execute_platform(before_upgrade=before_upgrade, after_upgrade=after_upgrade)

    def execute_platform(self, *, before_upgrade=None, after_upgrade=None):
        def upgrade(name, values=None):
            revision = before_upgrade(name, values) if before_upgrade is not None else None
            arguments = (name,) if values is None else (name, values)
            # The caller supplies observations, never the actual writer. Every
            # published write passes through the required revision guard.
            if self.published_artifacts:
                self.upgrade(*arguments, expected_revision=revision)
            else:
                self.upgrade(*arguments)
            if after_upgrade is not None:
                after_upgrade(name, values)
        self.defer_public_tls = False
        self.preflight()
        c = self.config
        for name in self.chart_specs:
            namespace = c[name]["namespace"]
            if self.namespaces[namespace] is None:
                self.kubectl("create", "namespace", namespace)
            if name != "istio" and (self.namespaces[namespace] or {}).get("labels", {}).get("istio.io/rev") != c["istio"]["revision"]:
                self.kubectl("label", "namespace", namespace, f"istio.io/rev={c['istio']['revision']}", "--overwrite=false")
        if c["istio"].get("mode", "manage") == "manage" and not c.get("_internalOnly"):
            upgrade("istio")
        if not c.get("_internalOnly"):
            self.ready("istio")
        command = [sys.executable, "-B", str(ROOT / "scripts/ensure-oauth2-proxy-id-token-header.py"),
                   "--context", c["target"]["context"], "--namespace", c["istio"]["controlPlaneNamespace"],
                   "--name", c["istio"]["meshConfigMap"], "--service", self.oauth_service()]
        if self.mesh_uid:
            command += ["--uid", self.mesh_uid]
        if c["istio"].get("mode", "manage") == "manage" and not self.published_artifacts and not c.get("_internalOnly"):
            self.run(command)
        upgrade("broker")
        self.ready("broker")
        if not self.values["platform"]["cetirun-operator"]["enabled"]:
            upgrade("platform")
            self.ready("platform")
            print("Operator subchart removed after current CetiAdmin stop checks. Retained Agent and HOME data were not deleted.")
            return
        # Never withdraw existing admission protection during an upgrade.
        if not self.enforced:
            if c.get("_infrastructureOnly"):
                raise ValueError("Infrastructure deployment requires existing admission enforcement")
            upgrade("platform", "bootstrap")
            # Wait for what the bootstrap installs: it has no Skill Marketplace.
            self.ready("platform", self.bootstrap_documents)
        else:
            self.kubectl("rollout", "status", "deployment/cetirun-sandbox-admission", "--namespace", c["platform"]["namespace"], "--timeout=180s")
        upgrade("platform")
        self.ready("platform")
        if "portal" in self.chart_specs:
            upgrade("portal")
            self.ready("portal")
        probe = {"apiVersion": "cetirun.microsoft.com/v1alpha1", "kind": "Team",
                 "metadata": {"name": "cetirun-admission-deployment-check"}, "spec": {}}
        if c["release"].get("clientOpenAPIValidation", True):
            self.kubectl("create", "--dry-run=server", "-f", "-", input_text=json.dumps(probe))
        else:
            self.kubectl("create", "--raw", "/apis/cetirun.microsoft.com/v1alpha1/teams?dryRun=All&fieldValidation=Strict",
                         "-f", "-", input_text=json.dumps(probe))
        print("Platform releases and their Helm checks are ready, and the admission dry-run succeeded. CetiAdmin lifecycle is owned by the Operator.")
        print("Not qualified by this check: live model/OAuth calls, native Sandbox execution/physical fencing, or end-to-end CetiAdmin operations.")

    def plan(self):
        references = {(kind, namespace, name) for kind, namespace, name, _ in self.references()}
        not_qualified = ["native Sandbox execution and physical fencing", "end-to-end CetiAdmin operations", "live model/OAuth calls"]
        if self.values["platform"]["cetirun-operator"]["skillMarketplace"].get("enabled"):
            # Its readiness does not wait for a repository sync.
            not_qualified.append("Skill Marketplace repository access and Team publication")
        if self.values["platform"][OBSERVABILITY].get("enabled"):
            # The deployment does not reach the Kusto cluster or check the
            # ingestor identity's roles; the ingestor does at its start.
            not_qualified.append("ADX ingestion with the ingestor identity")
        return {"target": {key: self.config["target"][key] for key in ("context", "cluster", "server", "clusterUID")},
                "release": {key: self.config["release"][key] for key in ("registry", "version", "gitSHA")},
                "releaseOrigins": self.config["_releaseOrigins"],
                "publicTLS": self.ingress.render() if self.ingress else {"enabled": False},
                "internalOnly": bool(self.config.get("_internalOnly")),
                "domain": self.config["domain"],
                "domainIsPlaceholder": bool(self.ingress and not self.ingress.domain and not self.config["_source"].get("domain")),
                "stages": (["internal mTLS/admission/storage/model platform without public Gateway or OAuth2"] if self.config.get("_internalOnly") else []) + (["full prerequisites except the managed public certificate", "DNS, upstream cert-manager, umbrella certificate bootstrap",
                            "wait for staging and production certificates; full releases never enter certificate-only mode"] if self.ingress else []) + ["verify target, managed Istio, references, ownership and all artifacts",
                           "confirm retained CetiAdmin shutdown before any Operator removal; recheck immediately before its upgrade",
                           *([] if self.config.get("_internalOnly") else ["CetiRun Istio/OAuth2 release and mesh provider"]), "isolated Broker/Auth SDK release",
                           "platform data services, Operator, Portal Chat, MCP, Custom/terminal and Memory bindings",
                           "dedicated CetiAdmin protection; global Sandbox enforcement after admission readiness",
                           "all workloads and CetiAdmin installation checks ready; admission server dry-run"],
                "releases": {name: {"namespace": self.config[name]["namespace"], "release": self.config[name]["release"],
                                     "workloads": [doc["metadata"]["name"] for doc in docs if doc["kind"] in ("Deployment", "StatefulSet")]}
                             for name, docs in self.documents.items()},
                "artifacts": {kind: [entry["name"] for entry in entries] for kind, entries in release_inventory(self.config).items() if kind in ("images", "charts")},
                "referenceCounts": dict(Counter(kind for kind, _, _ in references)),
                "modelRouting": {"mode": self.config.get("modelRouting", {}).get("mode", "auto")},
                "clientOpenAPIValidation": self.config["release"].get("clientOpenAPIValidation", True),
                "cetiadmin": {"enabled": self.values["platform"]["cetirun-operator"]["cetiadmin"]["enabled"],
                              "operatorRemovalRequested": not self.values["platform"]["cetirun-operator"]["enabled"],
                              "stopConfirmed": False,
                              "platformReadNamespaces": self.values["platform"]["cetirun-operator"]["cetiadmin"].get("platformReadNamespaces") or [],
                              "readFromTarget": ["kubernetes." + field for field in self.config.get("_cetiadminTargetInputs") or []]},
                "preserves": ["existing Agents and HOME/PVCs except the explicit CetiAdmin retained lifecycle", "OAuth cookie and database keys", "other Helm releases"],
                "notQualified": not_qualified}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="explicit environment YAML; never sourced as shell code")
    parser.add_argument("--registry", help="override release.registry (or REGISTRY) without editing the environment file")
    parser.add_argument("--version", help="override release.version (or VERSION) without editing the environment file")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true", help="read-only public DNS, TLS and Portal verification")
    mode.add_argument("--plan", action="store_true", help="validate inputs and render locally without cluster/registry calls")
    parser.add_argument("--internal-only", action="store_true",
                        help="bootstrap internal mTLS/admission services without creating the public Istio Gateway or OAuth2 release")
    parser.add_argument("--internal-stage-receipt", type=Path,
                        help="private 0600 receipt authorizing retry of a previously recorded internal-only stage")
    args = parser.parse_args(argv)
    try:
        overrides = {key: getattr(args, key) if getattr(args, key) is not None else os.environ.get(key.upper())
                     for key in ("registry", "version")}
        origins = {key: f"--{key}" if getattr(args, key) is not None else f"environment {key.upper()}"
                   for key in overrides}
        config, values = configuration(args.config, **overrides, coordinate_origins=origins,
                                       internal_only=args.internal_only)
        if args.internal_only:
            config["_internalConfigPath"] = str(args.config)
        if args.internal_stage_receipt and not args.internal_only:
            raise ValueError("--internal-stage-receipt requires --internal-only")
        if args.internal_stage_receipt:
            config["_internalStageReceipt"] = str(args.internal_stage_receipt)
        with tempfile.TemporaryDirectory(prefix="cetirun-platform-") as temporary:
            deployment = Deployment(config, values, Path(temporary))
            deployment.render()
            if args.verify:
                if not deployment.ingress:
                    raise ValueError("--verify requires publicTLS.enabled=true")
                result = deployment.ingress.verify()
                expected = config["_source"].get("domain")
                if expected and expected != result["domain"]:
                    raise ValueError("domain does not match the publicTLS hostname")
                print(json.dumps(result, indent=2))
            elif args.plan:
                print(json.dumps(deployment.plan(), indent=2))
            else:
                deployment.execute()
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        print(f"ERROR: Invalid YAML{location}; input contents withheld", file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
