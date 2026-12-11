#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Tell a scheduled CetiAdmin monitor run whether the state that it checks changed since the last completed run.

check reads, with read-only kubectl requests in context cetiadmin, the state that the monitor task checks: each
Agent's phase, suspension, maintenance, and conditions; in each Agent namespace and in each other namespace whose
Pods CetiAdmin may list, the workloads, Pods, PVCs, Services with their ports and endpoints (counted for each port
tuple), routes, and network policies; the nodes; the cluster-wide Cilium policies; and the delivery destination of
the monitor. CetiAdmin's own Agent and namespace are left out, and so are times, messages, addresses, the names of
clean, healthy Pods, and other values that change while the state stays the same; a Pod that is unhealthy or has
restarted keeps its name and UID, so does each PVC, and each container's restart count stays in. check prints
{"result": "unchanged"} only when the digest of that state equals the one that the last completed run committed,
that run checked less than FULL_RUN_INTERVAL ago and confirmed an earlier one, monitor-state.json is still the issue
state that it saved, and no Slack report waits for its delivery check. Otherwise it prints
{"result": "changed", "checkId": ..., ...} and keeps the new digest as pending under that checkId. A check first ends
the pending digest of any earlier check, and a failure is a change without a pending digest, so a run that cannot
check runs the whole task and cannot commit an earlier run's state.

commit --check-id, at the end of a run that completed and saved monitor-state.json, reads the state again. Only when
both the state and the change markers that Kubernetes keeps for the objects behind it (resource versions,
generations, condition transitions, and the writes to a node that its managedFields records) are still the ones that
the run's check read does it commit that digest, with the hashes of the saved issue state and of its knownIssues
keys; a change during the run, also one that a later change reversed, leaves the next run complete. A change can also
leave no trace at either read, so a commit confirms its state only when the commit before it had the same digest and
the same knownIssues keys: after one run on a new state or with new issues, the next run is complete too. It never
takes the pending digest of another check.

Each command prints one JSON object. Nothing reads a Secret or prints command output.
"""

import argparse
import concurrent.futures
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time


VERSION = 1
FULL_RUN_INTERVAL = timedelta(hours=24)
COMMITTED = "monitor-digest.json"
PENDING = "monitor-digest-pending.json"
ISSUE_STATE = "monitor-state.json"
DIGEST_FIELDS = {"version", "instanceUID", "digest", "sections", "checkedAt"}
PENDING_FIELDS = DIGEST_FIELDS | {"checkId", "marks"}
COMMITTED_FIELDS = DIGEST_FIELDS | {"assessment", "issues", "confirmed"}
MAX_FILE_BYTES = 1 << 20
KUBECONFIG = "/var/run/cetirun/kubernetes/config"
REQUEST_TIMEOUT = "15s"
CALL_SECONDS = 30
DEADLINE_SECONDS = 120
WORKERS = 8
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
HEX = re.compile(r"[0-9a-f]{64}")
CHECK_ID = re.compile(r"[0-9a-f]{16}")
NAMESPACED = ("deployments.apps", "statefulsets.apps", "daemonsets.apps", "pods", "persistentvolumeclaims", "services",
              "endpointslices.discovery.k8s.io", "networkpolicies.networking.k8s.io")
# Optional APIs, read only where their CRD exists.
ROUTES = "virtualservices.networking.istio.io"
CILIUM = "ciliumnetworkpolicies.cilium.io"
CILIUM_CLUSTER = "ciliumclusterwidenetworkpolicies.cilium.io"
PRESSURE = ("DiskPressure", "MemoryPressure", "NetworkUnavailable", "PIDPressure")
VERSIONED = {"Pod", "PersistentVolumeClaim", "Service", "EndpointSlice"}
GENERATIONS = {"Deployment", "StatefulSet", "DaemonSet", "NetworkPolicy", "VirtualService", "CiliumNetworkPolicy",
               "CiliumClusterwideNetworkPolicy"}
MAX_SECTIONS_SHOWN = 20


class DigestError(Exception):
    """A fixed, public error code, never command output or an input value."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise DigestError("invalid_arguments")


def now_utc():
    return datetime.now(timezone.utc).replace(microsecond=0)


def read_config(path):
    if path is None:
        raise DigestError("invalid_config")
    value = read_json_file(path, "invalid_config", private=False)
    if value is None:
        raise DigestError("invalid_config")
    instance, monitor = value.get("instance"), value.get("monitor")
    if not isinstance(instance, dict) or not isinstance(monitor, dict):
        raise DigestError("invalid_config")
    for key, pattern in (("name", DNS_LABEL), ("namespace", DNS_LABEL), ("uid", UID)):
        if not isinstance(instance.get(key), str) or not pattern.fullmatch(instance[key]):
            raise DigestError("invalid_config")
    if monitor.get("deliver") not in {"local", "slack"}:
        raise DigestError("invalid_config")
    destination = "local" if monitor["deliver"] == "local" else "slack:" + str(monitor.get("slackChannel") or "")
    return {"name": instance["name"], "namespace": instance["namespace"], "uid": instance["uid"],
            "deliver": monitor["deliver"], "destination": destination}


def state_directory(path):
    """The monitor's private state directory: no symlink on its path, this user's, and no group or other access."""
    if path is None or not path.is_absolute() or ".." in path.parts:
        raise DigestError("unsafe_state")
    if any(directory.is_symlink() for directory in (*path.parents, path)):
        raise DigestError("unsafe_state")
    try:
        info = path.stat()
    except OSError:
        raise DigestError("unsafe_state") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise DigestError("unsafe_state")
    return path


@contextmanager
def state_lock(directory):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DigestError("busy") from None
        yield descriptor
    finally:
        os.close(descriptor)


def read_json_file(path, code, private=True):
    """A JSON object from a regular file of at most MAX_FILE_BYTES, or None when the file does not exist. A
    private file is no symlink, this user's, with one link and no group or other access. The runtime config, a
    mounted ConfigMap key, is not private."""
    try:
        descriptor = os.open(path, os.O_RDONLY | (os.O_NOFOLLOW if private else 0))
    except FileNotFoundError:
        return None
    except OSError:
        raise DigestError(code) from None
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            raise DigestError(code)
        if private and (info.st_nlink != 1 or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077):
            raise DigestError(code)
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise DigestError(code)
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise DigestError(code) from None
    if not isinstance(value, dict):
        raise DigestError(code)
    return value


def write_private_json(directory, directory_fd, name, value):
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".monitor-digest-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, directory / name)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    os.fsync(directory_fd)


def remove_private(directory, directory_fd, name):
    path = directory / name
    if path.is_symlink() or path.exists():
        path.unlink()
        os.fsync(directory_fd)


def read_digest(directory, name, instance_uid, fields):
    """A digest record of this instance, or None when there is none."""
    value = read_json_file(directory / name, "state_conflict")
    if value is None:
        return None
    if (set(value) != fields or value["version"] != VERSION or not isinstance(value["digest"], str)
            or not HEX.fullmatch(value["digest"]) or not isinstance(value["sections"], dict)
            or not all(isinstance(key, str) and isinstance(item, str) for key, item in value["sections"].items())
            or not all(isinstance(value[key], str) and pattern.fullmatch(value[key])
                       for key, pattern in (("checkId", CHECK_ID), ("assessment", HEX), ("issues", HEX), ("marks", HEX))
                       if key in fields)
            or ("confirmed" in fields and not isinstance(value["confirmed"], bool))):
        raise DigestError("state_conflict")
    try:
        checked = datetime.strptime(value["checkedAt"], TIME_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise DigestError("state_conflict") from None
    if value["instanceUID"] != instance_uid:
        return None
    return {**value, "checkedAt": checked}


def saved_assessment(directory):
    """The issue state that the monitor saved, monitor-state.json, from one read: the SHA-256 of the file, and the
    SHA-256 of the sorted keys of its knownIssues, or None for keys that it does not have. None when the file is
    missing or not a private file of at most MAX_FILE_BYTES."""
    try:
        descriptor = os.open(directory / ISSUE_STATE, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES or info.st_nlink != 1
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077):
            return None
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        return None
    try:
        issues = json.loads(data.decode("utf-8")).get("knownIssues")
    except (UnicodeDecodeError, ValueError, AttributeError):
        issues = None
    keys = hashlib.sha256(json.dumps(sorted(issues)).encode()).hexdigest() if isinstance(issues, dict) else None
    return hashlib.sha256(data).hexdigest(), keys


def pending_delivery(directory):
    """Whether monitor-state.json holds a Slack report whose delivery a run must still check."""
    try:
        value = read_json_file(directory / ISSUE_STATE, "issue_state_unreadable")
    except DigestError:
        return True
    if value is None:
        return False
    pending = value.get("pendingDeliveries", {})
    return not isinstance(pending, dict) or bool(pending)


def failure_class(stderr):
    text = stderr.lower()
    if "forbidden" in text:
        return "forbidden"
    if "unauthorized" in text:
        return "unauthorized"
    if any(part in text for part in ("doesn't have a resource type", "no matches for kind", "notfound", "not found")):
        return "not_found"
    if any(part in text for part in ("unable to connect", "connection refused", "timeout", "deadline exceeded",
                                     "no route to host", "eof", "tls handshake")):
        return "unavailable"
    return "failed"


class Kubectl:
    """Read-only kubectl in context cetiadmin. A failed request returns a fixed failure class, never its output."""

    def __init__(self, deadline):
        self.deadline = deadline
        self.env = {**os.environ, "KUBECONFIG": os.environ.get("KUBECONFIG") or KUBECONFIG}

    def run(self, *args):
        remaining = self.deadline - time.monotonic()
        if remaining <= 1:
            raise DigestError("timeout")
        command = ["kubectl", "--context=cetiadmin", f"--request-timeout={REQUEST_TIMEOUT}", *args]
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, env=self.env, timeout=min(CALL_SECONDS, remaining), check=False)
        except FileNotFoundError:
            raise DigestError("kubectl_unavailable") from None
        except subprocess.TimeoutExpired:
            raise DigestError("timeout") from None
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return 1, "", "failed"
        return result.returncode, result.stdout, failure_class(result.stderr) if result.returncode else None

    def items(self, resource, namespace=None, names=(), managed_fields=False):
        """The objects of a resource, and None; or None and a failure class."""
        args = ["get", resource, *names, "--output=json"]
        if names:
            args.append("--ignore-not-found=true")
        if managed_fields:
            args.append("--show-managed-fields=true")
        if namespace:
            args += ["--namespace", namespace]
        code, out, failure = self.run(*args)
        if code:
            return None, failure
        try:
            items = json.loads(out).get("items") if out.strip() else []
        except (ValueError, AttributeError):
            return None, "invalid_response"
        if not isinstance(items, list):
            return None, "invalid_response"
        return [item for item in items if isinstance(item, dict)], None

    def may_list_pods(self, namespace):
        """True or False, or a failure class."""
        code, out, failure = self.run("auth", "can-i", "list", "pods", "--namespace", namespace)
        answer = out.strip()
        if answer == "yes" and not code:
            return True
        if answer == "no":
            return False
        return failure or "invalid_response"


def parts(item):
    return item.get("metadata") or {}, item.get("spec") or {}, item.get("status") or {}


def short_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def agent_line(agent):
    meta, spec, status = parts(agent)
    conditions = sorted(f"{c.get('type')}={c.get('status')}/{c.get('reason') or '-'}"
                        for c in status.get("conditions") or [] if isinstance(c, dict))
    maintenance = status.get("helmMaintenance") or {}
    requested = spec.get("restartRequestID")
    return (f"agent {meta.get('name')} uid={meta.get('uid')} namespace={status.get('namespace') or '-'} "
            f"phase={status.get('phase') or '-'} suspended={bool(spec.get('suspended'))} "
            f"generation={'current' if status.get('observedGeneration') == meta.get('generation') else 'stale'} "
            f"restart={'pending' if requested and requested != status.get('observedRestartRequestID') else '-'} "
            f"maintenance={maintenance.get('phase') or '-'}/{maintenance.get('reason') or '-'} "
            f"conditions={','.join(conditions)}")


def container_summary(group, entry):
    state = entry.get("state") or {}
    if "running" in state:
        current = "running"
    elif "waiting" in state:
        current = "waiting:" + ((state.get("waiting") or {}).get("reason") or "-")
    elif "terminated" in state:
        current = "terminated:" + ((state.get("terminated") or {}).get("reason") or "-")
    else:
        current = "unknown"
    last = ((entry.get("lastState") or {}).get("terminated") or {}).get("reason") or "-"
    return f"{group}:{entry.get('name')}:{current}:ready={bool(entry.get('ready'))}:restarts={entry.get('restartCount', 0)}:last={last}"


def pod_owner(meta):
    owners = [owner for owner in meta.get("ownerReferences") or [] if isinstance(owner, dict)]
    owner = next((owner for owner in owners if owner.get("controller")), owners[0] if owners else None)
    if owner is None:
        return f"Pod/{meta.get('name')}"
    kind, name = owner.get("kind"), owner.get("name") or ""
    if kind == "ReplicaSet":
        template = (meta.get("labels") or {}).get("pod-template-hash")
        if template and name.endswith("-" + template):
            return f"Deployment/{name[:-len(template) - 1]}"
    if kind == "StatefulSet":
        return f"StatefulSet/{name}/{meta.get('name')}"
    return f"{kind}/{name}"


def object_line(item):
    """One line of an object's state in a namespace, or None for an object that the digest leaves out."""
    kind = item.get("kind")
    meta, spec, status = parts(item)
    name = meta.get("name")
    if kind == "Deployment":
        return (f"deployment {name} replicas={spec.get('replicas', 1)} ready={status.get('readyReplicas', 0)} "
                f"updated={status.get('updatedReplicas', 0)} available={status.get('availableReplicas', 0)}")
    if kind == "StatefulSet":
        rolling = status.get("currentRevision") != status.get("updateRevision")
        return (f"statefulset {name} replicas={spec.get('replicas', 1)} ready={status.get('readyReplicas', 0)} "
                f"updated={status.get('updatedReplicas', 0)} rolling={rolling}")
    if kind == "DaemonSet":
        return (f"daemonset {name} desired={status.get('desiredNumberScheduled', 0)} ready={status.get('numberReady', 0)} "
                f"updated={status.get('updatedNumberScheduled', 0)} unavailable={status.get('numberUnavailable', 0)}")
    if kind == "Pod":
        owner = pod_owner(meta)
        # A Job's Pods come and go on their schedule; a Succeeded Pod has finished.
        if owner.startswith("Job/") or status.get("phase") == "Succeeded":
            return None
        ready = next((c.get("status") for c in status.get("conditions") or []
                      if isinstance(c, dict) and c.get("type") == "Ready"), "-")
        containers = [container_summary(group, entry)
                      for group, key in (("init", "initContainerStatuses"), ("container", "containerStatuses"))
                      for entry in status.get(key) or [] if isinstance(entry, dict)]
        healthy = (status.get("phase") == "Running" and ready == "True" and "deletionTimestamp" not in meta
                   and all(entry.get("ready") and "running" in (entry.get("state") or {})
                           for entry in status.get("containerStatuses") or [] if isinstance(entry, dict)))
        clean = healthy and not any(entry.get("restartCount")
                                    for key in ("initContainerStatuses", "containerStatuses")
                                    for entry in status.get(key) or [] if isinstance(entry, dict))
        # The monitor keys an issue by the Pod's name, and a same-name replacement is a new identity, so a Pod that
        # is unhealthy or has restarted keeps its name and UID: its replacement needs a fresh diagnosis, also with
        # the same restart count and reason. The replacement of a clean, healthy Pod is churn, not a change.
        identity = "" if clean else f" pod={meta.get('name')}/{meta.get('uid')}"
        return (f"pod {owner}{identity} phase={status.get('phase') or '-'} ready={ready} "
                f"reason={status.get('reason') or '-'} terminating={'deletionTimestamp' in meta} "
                f"{' '.join(sorted(containers))}")
    if kind == "Service":
        # A Service port that leads to no port of its Pods breaks the route while every Pod stays Ready.
        ports = sorted(f"{port.get('name') or '-'}:{port.get('port')}/{port.get('protocol') or 'TCP'}"
                       f"->{port.get('targetPort', port.get('port'))}"
                       for port in spec.get("ports") or [] if isinstance(port, dict))
        return (f"service {name} type={spec.get('type') or 'ClusterIP'} selector={short_hash(spec.get('selector'))} "
                f"ports={','.join(ports) or '-'}")
    if kind == "PersistentVolumeClaim":
        requested = ((spec.get("resources") or {}).get("requests") or {}).get("storage", "-")
        # A same-name replacement is a new claim: one that cannot be provisioned looks like one that waits for
        # its first consumer.
        return (f"pvc {name} uid={meta.get('uid')} phase={status.get('phase') or '-'} "
                f"capacity={(status.get('capacity') or {}).get('storage', '-')} requested={requested}")
    if kind == "NetworkPolicy":
        return f"networkpolicy {name} spec={short_hash(spec)}"
    if kind == "VirtualService":
        return f"route {name} spec={short_hash(spec)}"
    if kind == "CiliumNetworkPolicy":
        return f"ciliumnetworkpolicy {name} spec={short_hash([item.get('spec'), item.get('specs')])}"
    return None


def endpoint_lines(slices):
    counts = {}
    for item in slices:
        service = ((item.get("metadata") or {}).get("labels") or {}).get("kubernetes.io/service-name")
        if not service:
            continue
        # A named targetPort can resolve to other ports in other Pods, whose endpoints are in other slices: count
        # the endpoints of each port tuple, so that a ready backend moving to another port is a change.
        ports = ",".join(sorted(f"{port.get('name') or '-'}:{port.get('port')}/{port.get('protocol') or 'TCP'}"
                                for port in item.get("ports") or [] if isinstance(port, dict))) or "-"
        ready, total = counts.get((service, ports), (0, 0))
        for endpoint in item.get("endpoints") or []:
            if isinstance(endpoint, dict):
                total += 1
                # A readiness that is omitted or null counts as ready, as Kubernetes reads it; only false is not.
                ready += (endpoint.get("conditions") or {}).get("ready") is not False
        counts[(service, ports)] = (ready, total)
    return [f"endpoints {service} ports={ports} ready={ready} total={total}"
            for (service, ports), (ready, total) in counts.items()]


def object_mark(item):
    """The change marker of an object, which Kubernetes moves on with each change of it, also one that a later change
    reverses: the resourceVersion of an object that nothing writes while its state stays the same, and the generation
    of one whose status other controllers may write."""
    kind, meta = item.get("kind"), item.get("metadata") or {}
    if kind in VERSIONED:
        return f"{kind}/{meta.get('name')} {meta.get('uid')} resourceVersion={meta.get('resourceVersion')}"
    if kind in GENERATIONS:
        return f"{kind}/{meta.get('name')} {meta.get('uid')} generation={meta.get('generation')}"
    return None


def transitions(item):
    return " ".join(sorted(f"{c.get('type')}={c.get('status')}@{c.get('lastTransitionTime')}"
                           for c in (item.get("status") or {}).get("conditions") or [] if isinstance(c, dict)))


def node_mark(node):
    """The change marker of a node. Its heartbeats rewrite its status, so its resourceVersion moves on while its state
    stays the same: the transitions of its conditions mark a change of them, and managedFields marks a change of its
    spec, such as a cordon. It records each writer of the node itself, not of its status, with the time of its last
    change; a change that a later change reverses sets or modifies a field, which moves that time on. A node without
    that record has its resourceVersion instead."""
    meta = node.get("metadata") or {}
    writes = sorted(f"{entry.get('manager')}/{entry.get('operation')}@{entry.get('time')}"
                    for entry in meta.get("managedFields") or []
                    if isinstance(entry, dict) and not entry.get("subresource"))
    spec = " ".join(writes) or f"resourceVersion={meta.get('resourceVersion')}"
    return f"node {meta.get('name')} {meta.get('uid')} {transitions(node)} {spec}"


def namespace_lines(kubectl, namespace, optional):
    """The state lines of a namespace, and the change markers of the objects behind them."""
    resources = [*NAMESPACED, *optional]
    items, failure = kubectl.items(",".join(resources), namespace)
    errors = []
    if failure is not None:
        # One resource that fails fails the combined request: read each one to tell which.
        items = []
        for resource in resources:
            found, failure = kubectl.items(resource, namespace)
            if failure is not None:
                errors.append(f"error {resource} {failure}")
            else:
                items.extend(found)
    lines, marks = [], []
    for item in items:
        line = object_line(item)
        if line:
            lines.append(line)
        if line or item.get("kind") == "EndpointSlice":
            marks.append(object_mark(item))
    lines += endpoint_lines([item for item in items if item.get("kind") == "EndpointSlice"])
    return sorted(lines + errors), sorted(mark for mark in marks if mark)


def node_line(node):
    meta, spec, status = parts(node)
    conditions = {c.get("type"): c.get("status") for c in status.get("conditions") or [] if isinstance(c, dict)}
    pressure = ",".join(kind for kind in PRESSURE if conditions.get(kind) == "True") or "-"
    return (f"node {meta.get('name')} ready={conditions.get('Ready', '-')} "
            f"unschedulable={bool(spec.get('unschedulable'))} pressure={pressure}")


def collect(kubectl, config):
    """The checked state, by section: sorted lines without values that change while the state stays the same; and
    the change markers of the objects behind them, by section."""
    # A new destination has no record of the issues that the old one got: its first run must be complete.
    sections = {"delivery": [f"deliver {config['destination']}"]}
    marks = {}
    agents, failure = kubectl.items("agents.cetirun.microsoft.com")
    agent_namespaces = set()
    if failure is not None:
        sections["agents"] = [f"error agents {failure}"]
    else:
        managed = [agent for agent in agents if (agent.get("metadata") or {}).get("uid") != config["uid"]]
        sections["agents"] = sorted(agent_line(agent) for agent in managed)
        # The operator writes the status of an Agent at each reconcile: its generation and the transitions of its
        # conditions mark a change.
        marks["agents"] = sorted(f"agent {(agent.get('metadata') or {}).get('uid')} "
                                 f"generation={(agent.get('metadata') or {}).get('generation')} {transitions(agent)}"
                                 for agent in managed)
        agent_namespaces = {(agent.get("status") or {}).get("namespace") for agent in managed} - {None, ""}
    agent_namespaces.discard(config["namespace"])

    cluster = []
    crds, failure = kubectl.items("customresourcedefinitions.apiextensions.k8s.io",
                                  names=(ROUTES, CILIUM, CILIUM_CLUSTER))
    if failure is not None:
        cluster.append(f"error customresourcedefinitions {failure}")
        installed = set()
    else:
        installed = {(crd.get("metadata") or {}).get("name") for crd in crds}
    optional = [resource for resource in (ROUTES, CILIUM) if resource in installed]

    nodes, failure = kubectl.items("nodes", managed_fields=True)
    sections["nodes"] = [f"error nodes {failure}"] if failure is not None else sorted(map(node_line, nodes))
    marks["nodes"] = [] if failure is not None else sorted(map(node_mark, nodes))
    if CILIUM_CLUSTER in installed:
        policies, failure = kubectl.items(CILIUM_CLUSTER)
        if failure is not None:
            cluster.append(f"error {CILIUM_CLUSTER} {failure}")
        else:
            cluster += [f"ciliumclusterwidenetworkpolicy {(policy.get('metadata') or {}).get('name')} "
                        f"spec={short_hash([policy.get('spec'), policy.get('specs')])}" for policy in policies]
            marks["cluster"] = sorted(filter(None, map(object_mark, policies)))
    sections["cluster"] = sorted(cluster)

    namespaces, failure = kubectl.items("namespaces")
    readable = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        if failure is not None:
            sections["namespaces"] = [f"error namespaces {failure}"]
        else:
            others = sorted({(item.get("metadata") or {}).get("name") for item in namespaces}
                            - agent_namespaces - {config["namespace"], None, ""})
            answers = dict(zip(others, pool.map(kubectl.may_list_pods, others)))
            readable = {name for name, answer in answers.items() if answer is True}
            sections["namespaces"] = sorted([f"readable {name}" for name in readable]
                                            + [f"error {name} {answer}" for name, answer in answers.items()
                                               if answer not in (True, False)])
        targets = sorted(agent_namespaces | readable)
        for name, (lines, namespace_marks) in zip(
                targets, pool.map(lambda name: namespace_lines(kubectl, name, optional), targets)):
            sections[f"namespace/{name}"] = lines
            marks[f"namespace/{name}"] = namespace_marks
    return sections, marks


def digest_of(sections):
    hashes = {name: hashlib.sha256(json.dumps(lines).encode()).hexdigest() for name, lines in sections.items()}
    digest = hashlib.sha256(json.dumps({"version": VERSION, "sections": hashes}, sort_keys=True).encode()).hexdigest()
    return digest, hashes


def marks_digest(marks):
    return hashlib.sha256(json.dumps(marks, sort_keys=True).encode()).hexdigest()


def check(config, directory):
    checked = now_utc()
    with state_lock(directory) as directory_fd:
        # A pending digest belongs to the run whose check wrote it. A new check ends it first, also when the new
        # check then fails, so that no later commit can take a state that the current run did not read.
        remove_private(directory, directory_fd, PENDING)
        committed = read_digest(directory, COMMITTED, config["uid"], COMMITTED_FIELDS)
        sections, marks = collect(Kubectl(time.monotonic() + DEADLINE_SECONDS), config)
        digest, hashes = digest_of(sections)
        reasons, changed = [], []
        if committed is None:
            reasons.append("first_check")
        else:
            if committed["digest"] != digest:
                reasons.append("state_changed")
                changed = sorted(name for name in set(hashes) | set(committed["sections"])
                                 if hashes.get(name) != committed["sections"].get(name))
            age = checked - committed["checkedAt"]
            if age >= FULL_RUN_INTERVAL or age < timedelta(0):
                reasons.append("full_run_due")
            # A skip relies on the issue state that the committing run saved. A later run that saved its own
            # without a commit, for example after a failed check or before an interruption, makes this run complete.
            saved = saved_assessment(directory)
            if saved is None or saved[0] != committed["assessment"]:
                reasons.append("assessment_changed")
            # One run's diagnosis can miss a change that its two reads did not see: a skip also needs a second
            # complete run that committed the same state and the same issues.
            if not committed["confirmed"]:
                reasons.append("unconfirmed")
        if config["deliver"] == "slack" and pending_delivery(directory):
            reasons.append("pending_delivery")
        if not reasons:
            return {"result": "unchanged"}
        check_id = secrets.token_hex(8)
        write_private_json(directory, directory_fd, PENDING, {
            "version": VERSION, "instanceUID": config["uid"], "checkId": check_id, "digest": digest,
            "sections": hashes, "marks": marks_digest(marks), "checkedAt": checked.strftime(TIME_FORMAT)})
        result = {"result": "changed", "reasons": reasons, "checkId": check_id}
        if changed:
            result["sections"] = changed[:MAX_SECTIONS_SHOWN]
        return result


def commit(config, directory, check_id):
    with state_lock(directory) as directory_fd:
        pending = read_digest(directory, PENDING, config["uid"], PENDING_FIELDS)
        # Only the check of the committing run: a pending digest of another check is a state that this run did not
        # read.
        if pending is None or pending["checkId"] != check_id:
            return {"result": "nothing_to_commit"}
        # A pending digest serves one commit, also one that then declines or fails.
        remove_private(directory, directory_fd, PENDING)
        saved = saved_assessment(directory)
        if saved is None or saved[1] is None:
            return {"result": "not_committed", "reasons": ["no_assessment"]}
        assessment, issues = saved
        # The run assessed the state between its check and this commit. The digest of its check stands for that
        # assessment only when nothing that it covers changed in between: the same state, and the same change markers,
        # so that a change that a later change reversed during the run also leaves the next run complete.
        sections, marks = collect(Kubectl(time.monotonic() + DEADLINE_SECONDS), config)
        digest, _ = digest_of(sections)
        if digest != pending["digest"] or marks_digest(marks) != pending["marks"]:
            return {"result": "not_committed", "reasons": ["state_changed_during_run"]}
        # A change can also leave no trace at either read, such as a cordon that began and ended during the run,
        # which the run reported. Only a second complete run that commits the same state and the same issues
        # confirms the first; until then, no tick is skipped.
        previous = read_digest(directory, COMMITTED, config["uid"], COMMITTED_FIELDS)
        confirmed = previous is not None and previous["digest"] == digest and previous["issues"] == issues
        record = {key: value for key, value in pending.items() if key not in ("checkId", "marks")}
        write_private_json(directory, directory_fd, COMMITTED, {
            **record, "checkedAt": record["checkedAt"].strftime(TIME_FORMAT), "assessment": assessment,
            "issues": issues, "confirmed": confirmed})
        return {"result": "committed"}


def main():
    parser = Parser(description=__doc__)
    parser.add_argument("command", choices=("check", "commit"))
    parser.add_argument("--config", type=Path, help="CetiAdmin runtime config (default: $CETIRUN_CETIADMIN_CONFIG)")
    parser.add_argument("--state-dir", type=Path, help="the monitor's stateDirectory (default: $HERMES_HOME/cetiadmin)")
    parser.add_argument("--check-id", help="commit: the checkId that the check of this run printed")
    command = "commit" if "commit" in sys.argv[1:] else "check"
    try:
        args = parser.parse_args()
        command = args.command
        if command == "commit" and not (args.check_id and CHECK_ID.fullmatch(args.check_id)):
            raise DigestError("invalid_arguments")
        config_path = args.config or (Path(os.environ["CETIRUN_CETIADMIN_CONFIG"])
                                      if os.environ.get("CETIRUN_CETIADMIN_CONFIG") else None)
        home = os.environ.get("HERMES_HOME", "")
        directory = state_directory(args.state_dir or (Path(home) / "cetiadmin" if home else None))
        config = read_config(config_path)
        result = check(config, directory) if command == "check" else commit(config, directory, args.check_id)
    except DigestError as error:
        result = {"result": "changed", "reasons": ["error:" + str(error)]} if command == "check" \
            else {"result": "error", "code": str(error)}
    except (Exception, KeyboardInterrupt):
        result = {"result": "changed", "reasons": ["error:check_failed"]} if command == "check" \
            else {"result": "error", "code": "commit_failed"}
    print(json.dumps(result, sort_keys=True))
    return 1 if result["result"] == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
