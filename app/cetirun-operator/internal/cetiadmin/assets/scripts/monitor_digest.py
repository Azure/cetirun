#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Tell a scheduled CetiAdmin monitor run whether the state that it checks changed since the last completed run.

check reads, with read-only kubectl requests in context cetiadmin, the state that the monitor task checks: each
Agent's phase, suspension, maintenance, and conditions; in each Agent namespace and in each other namespace whose
Pods CetiAdmin may list, the workloads, Pods, PVCs, Service endpoints, routes, and network policies; the nodes; and
the cluster-wide Cilium policies. CetiAdmin's own Agent and namespace are left out, and so are times, messages,
addresses, and other values that change while the state stays the same; each container's restart count stays in.
check prints {"result": "unchanged"} only when the digest of that state equals the one that the last completed run
committed, that run checked less than FULL_RUN_INTERVAL ago, and no Slack report waits for its delivery check.
Otherwise it prints {"result": "changed", "checkId": ..., ...} and keeps the new digest as pending under that
checkId. A check first ends the pending digest of any earlier check, and a failure is a change without a pending
digest, so a run that cannot check runs the whole task and cannot commit an earlier run's state.

commit --check-id, at the end of a run that completed, makes the pending digest of that run's check the committed
one; it does not take the pending digest of another check.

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
PENDING_FIELDS = DIGEST_FIELDS | {"checkId"}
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
NAMESPACED = ("deployments.apps", "statefulsets.apps", "daemonsets.apps", "pods", "persistentvolumeclaims",
              "endpointslices.discovery.k8s.io", "networkpolicies.networking.k8s.io")
# Optional APIs, read only where their CRD exists.
ROUTES = "virtualservices.networking.istio.io"
CILIUM = "ciliumnetworkpolicies.cilium.io"
CILIUM_CLUSTER = "ciliumclusterwidenetworkpolicies.cilium.io"
PRESSURE = ("DiskPressure", "MemoryPressure", "NetworkUnavailable", "PIDPressure")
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
    return {"name": instance["name"], "namespace": instance["namespace"], "uid": instance["uid"],
            "deliver": monitor["deliver"]}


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


def read_digest(directory, name, instance_uid, fields=DIGEST_FIELDS):
    """A digest record of this instance, or None when there is none."""
    value = read_json_file(directory / name, "state_conflict")
    if value is None:
        return None
    if (set(value) != fields or value["version"] != VERSION or not isinstance(value["digest"], str)
            or not HEX.fullmatch(value["digest"]) or not isinstance(value["sections"], dict)
            or not all(isinstance(key, str) and isinstance(item, str) for key, item in value["sections"].items())
            or ("checkId" in fields and not (isinstance(value["checkId"], str) and CHECK_ID.fullmatch(value["checkId"])))):
        raise DigestError("state_conflict")
    try:
        checked = datetime.strptime(value["checkedAt"], TIME_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise DigestError("state_conflict") from None
    if value["instanceUID"] != instance_uid:
        return None
    return {**value, "checkedAt": checked}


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

    def items(self, resource, namespace=None, names=()):
        """The objects of a resource, and None; or None and a failure class."""
        args = ["get", resource, *names, "--output=json"]
        if names:
            args.append("--ignore-not-found=true")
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
        return (f"pod {owner} phase={status.get('phase') or '-'} ready={ready} reason={status.get('reason') or '-'} "
                f"terminating={'deletionTimestamp' in meta} {' '.join(sorted(containers))}")
    if kind == "PersistentVolumeClaim":
        requested = ((spec.get("resources") or {}).get("requests") or {}).get("storage", "-")
        return (f"pvc {name} phase={status.get('phase') or '-'} "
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
        ready, total = counts.get(service, (0, 0))
        for endpoint in item.get("endpoints") or []:
            if isinstance(endpoint, dict):
                total += 1
                ready += (endpoint.get("conditions") or {}).get("ready") is True
        counts[service] = (ready, total)
    return [f"endpoints {service} ready={ready} total={total}" for service, (ready, total) in counts.items()]


def namespace_lines(kubectl, namespace, optional):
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
    lines = [line for line in map(object_line, items) if line]
    lines += endpoint_lines([item for item in items if item.get("kind") == "EndpointSlice"])
    return sorted(lines + errors)


def node_line(node):
    meta, spec, status = parts(node)
    conditions = {c.get("type"): c.get("status") for c in status.get("conditions") or [] if isinstance(c, dict)}
    pressure = ",".join(kind for kind in PRESSURE if conditions.get(kind) == "True") or "-"
    return (f"node {meta.get('name')} ready={conditions.get('Ready', '-')} "
            f"unschedulable={bool(spec.get('unschedulable'))} pressure={pressure}")


def collect(kubectl, config):
    """The checked state, by section: sorted lines without values that change while the state stays the same."""
    sections = {}
    agents, failure = kubectl.items("agents.cetirun.microsoft.com")
    agent_namespaces = set()
    if failure is not None:
        sections["agents"] = [f"error agents {failure}"]
    else:
        managed = [agent for agent in agents if (agent.get("metadata") or {}).get("uid") != config["uid"]]
        sections["agents"] = sorted(agent_line(agent) for agent in managed)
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

    nodes, failure = kubectl.items("nodes")
    sections["nodes"] = [f"error nodes {failure}"] if failure is not None else sorted(map(node_line, nodes))
    if CILIUM_CLUSTER in installed:
        policies, failure = kubectl.items(CILIUM_CLUSTER)
        if failure is not None:
            cluster.append(f"error {CILIUM_CLUSTER} {failure}")
        else:
            cluster += [f"ciliumclusterwidenetworkpolicy {(policy.get('metadata') or {}).get('name')} "
                        f"spec={short_hash([policy.get('spec'), policy.get('specs')])}" for policy in policies]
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
        for name, lines in zip(targets, pool.map(lambda name: namespace_lines(kubectl, name, optional), targets)):
            sections[f"namespace/{name}"] = lines
    return sections


def digest_of(sections):
    hashes = {name: hashlib.sha256(json.dumps(lines).encode()).hexdigest() for name, lines in sections.items()}
    digest = hashlib.sha256(json.dumps({"version": VERSION, "sections": hashes}, sort_keys=True).encode()).hexdigest()
    return digest, hashes


def check(config, directory):
    checked = now_utc()
    with state_lock(directory) as directory_fd:
        # A pending digest belongs to the run whose check wrote it. A new check ends it first, also when the new
        # check then fails, so that no later commit can take a state that the current run did not read.
        remove_private(directory, directory_fd, PENDING)
        committed = read_digest(directory, COMMITTED, config["uid"])
        sections = collect(Kubectl(time.monotonic() + DEADLINE_SECONDS), config)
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
        if config["deliver"] == "slack" and pending_delivery(directory):
            reasons.append("pending_delivery")
        if not reasons:
            return {"result": "unchanged"}
        check_id = secrets.token_hex(8)
        write_private_json(directory, directory_fd, PENDING, {
            "version": VERSION, "instanceUID": config["uid"], "checkId": check_id, "digest": digest,
            "sections": hashes, "checkedAt": checked.strftime(TIME_FORMAT)})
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
        record = {key: value for key, value in pending.items() if key != "checkId"}
        write_private_json(directory, directory_fd, COMMITTED,
                           {**record, "checkedAt": record["checkedAt"].strftime(TIME_FORMAT)})
        remove_private(directory, directory_fd, PENDING)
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
