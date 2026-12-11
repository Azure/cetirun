# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Offline checks of the monitor's change check; kubectl is an exact-command synthetic double."""

import copy
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "assets/scripts/monitor_digest.py"
SENSITIVE = "synthetic-secret-never-print-this"
ROUTES = "virtualservices.networking.istio.io"
CILIUM = "ciliumnetworkpolicies.cilium.io"
CILIUM_CLUSTER = "ciliumclusterwidenetworkpolicies.cilium.io"
KINDS = {
    "deployments.apps": "Deployment", "statefulsets.apps": "StatefulSet", "daemonsets.apps": "DaemonSet",
    "pods": "Pod", "persistentvolumeclaims": "PersistentVolumeClaim", "services": "Service",
    "endpointslices.discovery.k8s.io": "EndpointSlice", "networkpolicies.networking.k8s.io": "NetworkPolicy",
    ROUTES: "VirtualService", CILIUM: "CiliumNetworkPolicy",
}
CONFIG = {
    "instance": {"name": "cetiadmin", "namespace": "cetirun-cetiadmin", "uid": "cetiadmin-uid"},
    "monitor": {"enabled": True, "schedule": "every 6h", "timezone": "UTC", "deliver": "local"},
}
WHEN = "2030-01-01T00:00:00Z"


def condition(kind, status, reason, message="ok"):
    return {"type": kind, "status": status, "reason": reason, "message": message, "lastTransitionTime": WHEN}


def agent(name, namespace, phase="Ready", suspended=False):
    return {
        "apiVersion": "cetirun.microsoft.com/v1alpha1", "kind": "Agent",
        "metadata": {"name": name, "uid": f"{name}-uid", "generation": 2, "resourceVersion": "100"},
        "spec": {"suspended": suspended},
        "status": {
            "phase": phase, "namespace": namespace, "observedGeneration": 2, "lastReconcileTime": WHEN,
            "aiGateway": {"spendUSD": "0.10", "lastVerifiedTime": WHEN},
            "conditions": [condition("Ready", "True", "InstanceReady"),
                           condition("AIGatewayBudgetAvailable", "True", "WithinBudget")],
        },
    }


def meta(namespace, name, **extra):
    return {"name": name, "namespace": namespace, "uid": f"{namespace}-{name}", "resourceVersion": "1", "generation": 1,
            "managedFields": [{"manager": "operator", "time": WHEN}], **extra}


def pod(namespace, name, owner_kind, owner_name, *, labels=None, restarts=0, waiting=None, phase="Running"):
    state = {"waiting": {"reason": waiting, "message": "synthetic"}} if waiting else {"running": {"startedAt": WHEN}}
    ready = waiting is None
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": meta(namespace, name, labels=labels or {},
                         ownerReferences=[{"kind": owner_kind, "name": owner_name, "controller": True}]),
        "spec": {"nodeName": "node-a"},
        "status": {
            "phase": phase, "podIP": "10.0.0.10", "startTime": WHEN,
            "conditions": [{"type": "Ready", "status": str(ready), "lastTransitionTime": WHEN}],
            "containerStatuses": [{"name": "main", "ready": ready, "restartCount": restarts, "state": state,
                                   "lastState": {}, "containerID": "containerd://synthetic", "imageID": "sha256:0"}],
        },
    }


def endpoint_slice(namespace, service, *ready, port=9120, name=None, pods=()):
    return {"kind": "EndpointSlice",
            "metadata": meta(namespace, name or f"{service}-x1", labels={"kubernetes.io/service-name": service}),
            "ports": [{"name": "http", "port": port, "protocol": "TCP"}],
            "endpoints": [{"addresses": ["10.0.0.10"], "conditions": {"ready": item},
                           "targetRef": {"kind": "Pod", "namespace": namespace, "name": pods[index]} if pods
                           else {"name": "p"}}
                          for index, item in enumerate(ready)]}


def agent_objects(namespace, name):
    return [
        {"kind": "StatefulSet", "metadata": meta(namespace, name), "spec": {"replicas": 1},
         "status": {"readyReplicas": 1, "updatedReplicas": 1, "currentRevision": f"{name}-a", "updateRevision": f"{name}-a"}},
        pod(namespace, f"{name}-0", "StatefulSet", name),
        {"kind": "PersistentVolumeClaim", "metadata": meta(namespace, f"home-{name}-0"),
         "spec": {"resources": {"requests": {"storage": "10Gi"}}}, "status": {"phase": "Bound", "capacity": {"storage": "10Gi"}}},
        endpoint_slice(namespace, name, True),
        {"kind": "VirtualService", "metadata": meta(namespace, name),
         "spec": {"hosts": ["portal.example.test"], "http": [
             {"match": [{"uri": {"prefix": f"/ui/{name}/"}}],
              "route": [{"destination": {"host": f"{name}.{namespace}.svc.cluster.local", "port": {"number": 9120}}}]}]}},
        {"kind": "NetworkPolicy", "metadata": meta(namespace, name),
         "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": [
             {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                      "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
              "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]}]}},
        {"kind": "Service", "metadata": meta(namespace, name),
         "spec": {"type": "ClusterIP", "clusterIP": "10.0.1.10", "selector": {"app": name},
                  "ports": [{"name": "http", "port": 9120, "protocol": "TCP", "targetPort": 9120}]}},
    ]


def node(name, ready="True"):
    return {"kind": "Node", "metadata": {"name": name, "uid": f"{name}-uid", "resourceVersion": "1"}, "spec": {},
            "status": {"conditions": [
                {"type": "Ready", "status": ready, "lastHeartbeatTime": WHEN, "lastTransitionTime": WHEN},
                {"type": "MemoryPressure", "status": "False", "lastHeartbeatTime": WHEN, "lastTransitionTime": WHEN}]}}


def cluster():
    return {
        "agents": [agent("cetiadmin", "cetirun-cetiadmin"), agent("alpha", "cetirun-alpha"),
                   agent("beta", "cetirun-beta", phase="Suspended", suspended=True)],
        "namespaces": [{"kind": "Namespace", "metadata": {"name": name, "labels": {"kubernetes.io/metadata.name": name}}}
                       for name in ("cetirun-cetiadmin", "cetirun-alpha", "cetirun-beta", "cetirun-system", "kube-system",
                                    "default")],
        "readable": ["cetirun-system", "kube-system", "cetirun-alpha", "cetirun-beta", "cetirun-cetiadmin"],
        "nodes": [node("node-a"), node("node-b")],
        "crds": [ROUTES, CILIUM, CILIUM_CLUSTER],
        "ccnp": [{"kind": "CiliumClusterwideNetworkPolicy", "metadata": {"name": "platform"},
                  "spec": {"endpointSelector": {}}}],
        "objects": {
            "cetirun-cetiadmin": agent_objects("cetirun-cetiadmin", "cetiadmin"),
            "cetirun-alpha": agent_objects("cetirun-alpha", "alpha"),
            "cetirun-beta": [],
            "cetirun-system": [
                {"kind": "Deployment", "metadata": meta("cetirun-system", "operator"), "spec": {"replicas": 2},
                 "status": {"readyReplicas": 2, "updatedReplicas": 2, "availableReplicas": 2}},
                *(pod("cetirun-system", f"operator-5d4f-{suffix}", "ReplicaSet", "operator-5d4f",
                      labels={"pod-template-hash": "5d4f"}) for suffix in ("a1", "b2")),
                pod("cetirun-system", "report-29000-x", "Job", "report-29000"),
                endpoint_slice("cetirun-system", "operator", True, True),
            ],
            "kube-system": [
                {"kind": "DaemonSet", "metadata": meta("kube-system", "csi-node"),
                 "status": {"desiredNumberScheduled": 2, "numberReady": 2, "updatedNumberScheduled": 2}},
                *(pod("kube-system", f"csi-node-{suffix}", "DaemonSet", "csi-node") for suffix in ("q1", "q2")),
                *(pod("kube-system", f"coredns-6d9f-{suffix}", "ReplicaSet", "coredns-6d9f",
                      labels={"k8s-app": "kube-dns", "pod-template-hash": "6d9f"}) for suffix in ("d1", "d2")),
                endpoint_slice("kube-system", "kube-dns", True, True, port=53),
            ],
        },
        "fail": {},
    }


def kubectl_double():
    with open(os.environ["MONITOR_DIGEST_TEST_STATE"], encoding="utf-8") as handle:
        state = json.load(handle)
    argv = sys.argv[1:]
    with open(os.environ["MONITOR_DIGEST_TEST_CALLS"], "a", encoding="utf-8") as calls:
        calls.write(json.dumps(argv) + "\n")
    failures = state["fail"]

    def fail(kind):
        prefix = {"forbidden": "Error from server (Forbidden): ", "unavailable": "Unable to connect to the server: ",
                  "notfound": "error: the server doesn't have a resource type: "}.get(kind, "error: ")
        print(prefix + SENSITIVE, file=sys.stderr)
        print(SENSITIVE)
        raise SystemExit(1)

    def listing(items):
        sys.stdout.write(json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))

    if argv[:2] != ["--context=cetiadmin", "--request-timeout=15s"]:
        fail("unexpected")
    args = argv[2:]
    if len(args) == 6 and args[:4] == ["auth", "can-i", "list", "pods"] and args[4] == "--namespace":
        if "can-i:" + args[5] in failures:
            fail(failures["can-i:" + args[5]])
        print("yes" if args[5] in state["readable"] else "no" + state.get("denial", ""))
        raise SystemExit(0 if args[5] in state["readable"] else 1)
    cluster_reads = {
        ("get", "agents.cetirun.microsoft.com", "--output=json"): ("agents", lambda: state["agents"]),
        ("get", "nodes", "--output=json"): ("nodes", lambda: state["nodes"]),
        ("get", "namespaces", "--output=json"): ("namespaces", lambda: state["namespaces"]),
        ("get", CILIUM_CLUSTER, "--output=json"): ("ccnp", lambda: state["ccnp"]),
        ("get", "customresourcedefinitions.apiextensions.k8s.io", ROUTES, CILIUM, CILIUM_CLUSTER, "--output=json",
         "--ignore-not-found=true"): ("crds", lambda: [{"kind": "CustomResourceDefinition", "metadata": {"name": name}}
                                                       for name in state["crds"]]),
    }
    if tuple(args) in cluster_reads:
        name, items = cluster_reads[tuple(args)]
        if name in failures:
            fail(failures[name])
        listing(items())
        return
    if len(args) == 5 and args[0] == "get" and args[2:4] == ["--output=json", "--namespace"]:
        resources, namespace = args[1].split(","), args[4]
        if any(resource not in KINDS for resource in resources):
            fail("notfound")
        for resource in resources:
            if f"get:{namespace}:{resource}" in failures:
                fail(failures[f"get:{namespace}:{resource}"])
        kinds = {KINDS[resource] for resource in resources}
        listing([item for item in state["objects"].get(namespace, []) if item["kind"] in kinds])
        return
    fail("unexpected")


class MonitorDigestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="cetiadmin-monitor-digest-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        binary = self.root / "bin"
        binary.mkdir()
        kubectl = binary / "kubectl"
        # The double is a script of its own, so that each kubectl call starts a bare interpreter, not this module
        # with its test imports.
        constants = {"SENSITIVE": SENSITIVE, "ROUTES": ROUTES, "CILIUM": CILIUM, "CILIUM_CLUSTER": CILIUM_CLUSTER,
                     "KINDS": KINDS}
        kubectl.write_text("\n".join([f"#!{sys.executable}", "import json", "import os", "import sys",
                                      *(f"{name} = {value!r}" for name, value in constants.items()),
                                      inspect.getsource(kubectl_double), "kubectl_double()", ""]))
        kubectl.chmod(0o755)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.state_dir = self.home / "cetiadmin"
        self.state_dir.mkdir(mode=0o700)
        self.config_path = self.root / "runtime.json"
        self.write_config(CONFIG)
        self.fixture_path = self.root / "cluster.json"
        self.calls_path = self.root / "calls.jsonl"
        self.env = {"PATH": str(binary), "HERMES_HOME": str(self.home), "CETIRUN_CETIADMIN_CONFIG": str(self.config_path),
                    "MONITOR_DIGEST_TEST_STATE": str(self.fixture_path), "MONITOR_DIGEST_TEST_CALLS": str(self.calls_path)}
        self.write_cluster(cluster())

    def write_config(self, value):
        self.config_path.write_text(json.dumps(value))

    def write_cluster(self, value):
        self.fixture_path.write_text(json.dumps(value))

    def run_cli(self, command, *extra):
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), command, *extra], env=self.env,
                                capture_output=True, text=True, timeout=120, check=False)
        self.assertNotIn(SENSITIVE, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        return result.returncode, json.loads(result.stdout)

    def check(self):
        code, output = self.run_cli("check", "--state-dir", str(self.state_dir))
        self.assertEqual(code, 0)
        check_id = output.pop("checkId", None)
        if output["result"] == "changed" and not output["reasons"][0].startswith("error:"):
            self.assertRegex(check_id or "", r"^[0-9a-f]{16}$")
            self.check_id = check_id
        else:
            self.assertIsNone(check_id)
        return output

    def commit(self, check_id=None):
        code, output = self.run_cli("commit", "--state-dir", str(self.state_dir), "--check-id", check_id or self.check_id)
        self.assertEqual(code, 0)
        return output

    def save_assessment(self, marker, issues=()):
        """Step 6 of a complete run: the monitor saves its issue state, a private file."""
        path = self.state_dir / "monitor-state.json"
        path.write_text(json.dumps({"version": 1, "lastCheck": marker, "pendingDeliveries": {},
                                    "knownIssues": {key: {"firstSeen": WHEN, "lastSeen": marker} for key in issues}}))
        path.chmod(0o600)

    def confirm(self, marker="confirmed", issues=()):
        """The complete run after a first commit, which finds the same state and the same issues."""
        self.assertEqual(self.check(), {"reasons": ["unconfirmed"], "result": "changed"})
        self.save_assessment(marker, issues)
        self.assertEqual(self.commit(), {"result": "committed"})

    def baseline(self, issues=()):
        """A first complete run, with its record as a second run that found the same state and issues confirms it."""
        self.assertEqual(self.check(), {"reasons": ["first_check"], "result": "changed"})
        self.save_assessment("baseline", issues)
        self.assertEqual(self.commit(), {"result": "committed"})
        # The tests of the confirmation run the second run themselves, with confirm().
        path = self.state_dir / "monitor-digest.json"
        record = json.loads(path.read_text())
        self.assertIs(record["confirmed"], False)
        path.write_text(json.dumps({**record, "confirmed": True}, sort_keys=True))
        return path.read_bytes()

    def assert_private(self, path):
        info = path.lstat()
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)

    def test_first_check_runs_the_task_and_a_confirmed_commit_lets_the_next_tick_skip(self):
        self.assertEqual(self.check(), {"reasons": ["first_check"], "result": "changed"})
        self.assert_private(self.state_dir / "monitor-digest-pending.json")
        self.assertFalse((self.state_dir / "monitor-digest.json").exists())
        self.save_assessment("first")
        self.assertEqual(self.commit(), {"result": "committed"})
        self.assert_private(self.state_dir / "monitor-digest.json")
        self.assertFalse((self.state_dir / "monitor-digest-pending.json").exists())
        # A second complete run that finds the same state and the same issues confirms the first.
        self.confirm("second")
        self.assertEqual(self.check(), {"result": "unchanged"})
        self.assertFalse((self.state_dir / "monitor-digest-pending.json").exists())
        self.assertEqual(self.commit(), {"result": "nothing_to_commit"})
        self.assertEqual(sorted(path.name for path in self.state_dir.iterdir()),
                         ["monitor-digest.json", "monitor-state.json"])

    def test_values_that_change_without_a_change_of_state_keep_the_digest(self):
        self.baseline()
        value = cluster()
        for item in value["agents"]:
            item["metadata"]["resourceVersion"] = "200"
            item["status"]["lastReconcileTime"] = "2030-01-02T00:00:00Z"
            item["status"]["aiGateway"] = {"spendUSD": "7.50", "lastVerifiedTime": "2030-01-02T00:00:00Z"}
            for entry in item["status"]["conditions"]:
                entry.update(message="another message", lastTransitionTime="2030-01-02T00:00:00Z")
        for name, items in value["objects"].items():
            for item in items:
                item["metadata"]["resourceVersion"] = "9"
                item["metadata"]["managedFields"] = [{"manager": "kubectl-patch", "time": "2030-01-02T00:00:00Z"}]
                if item["kind"] == "Pod":
                    item["spec"]["nodeName"] = "node-b"
                    item["status"].update(podIP="10.0.0.99", startTime="2030-01-02T00:00:00Z")
                    item["status"]["containerStatuses"][0]["containerID"] = "containerd://other"
                if item["kind"] == "EndpointSlice":
                    for endpoint in item["endpoints"]:
                        endpoint.update(addresses=["10.0.0.99"], targetRef={"name": "q"})
        system = value["objects"]["cetirun-system"]
        system[1:3] = [pod("cetirun-system", f"operator-77aa-{suffix}", "ReplicaSet", "operator-77aa",
                           labels={"pod-template-hash": "77aa"}) for suffix in ("c3", "d4")]
        system.append(pod("cetirun-system", "report-29001-y", "Job", "report-29001", waiting="ContainerCreating"))
        system.append(pod("cetirun-system", "migrate", "StatefulSet", "migrate", phase="Succeeded"))
        value["objects"]["kube-system"][1:3] = [pod("kube-system", f"csi-node-{s}", "DaemonSet", "csi-node")
                                                for s in ("r7", "r8")]
        value["nodes"][0]["status"]["conditions"][0]["lastHeartbeatTime"] = "2030-01-02T00:00:00Z"
        # A healthy same-name replacement and a new Service address are churn.
        value["objects"]["cetirun-alpha"][1]["metadata"]["uid"] = "replaced-uid"
        value["objects"]["cetirun-alpha"][6]["spec"]["clusterIP"] = "10.0.1.99"
        # CetiAdmin's own Agent and namespace are not monitor targets.
        value["agents"][0]["status"]["phase"] = "Provisioning"
        value["objects"]["cetirun-cetiadmin"][1]["status"]["containerStatuses"][0]["restartCount"] = 4
        self.write_cluster(value)
        self.assertEqual(self.check(), {"result": "unchanged"})

    def test_each_change_of_the_checked_state_runs_the_task(self):
        committed = self.baseline()

        def objects(value, namespace):
            return value["objects"][namespace]

        def agent_phase(value):
            value["agents"][1]["status"]["phase"] = "Provisioning"

        def condition_reason(value):
            value["agents"][1]["status"]["conditions"][1].update(status="False", reason="BudgetExceeded")

        def new_agent(value):
            value["agents"].append(agent("gamma", "cetirun-gamma"))

        def resumed(value):
            value["agents"][2]["spec"]["suspended"] = False

        def restart(value):
            objects(value, "cetirun-alpha")[1]["status"]["containerStatuses"][0]["restartCount"] = 1

        def crash(value):
            objects(value, "cetirun-alpha")[1] = pod("cetirun-alpha", "alpha-0", "StatefulSet", "alpha",
                                                     waiting="CrashLoopBackOff")

        def pvc_pending(value):
            objects(value, "cetirun-alpha")[2]["status"]["phase"] = "Pending"

        def endpoint_not_ready(value):
            objects(value, "cetirun-alpha")[3]["endpoints"][0]["conditions"]["ready"] = False

        def route_drift(value):
            objects(value, "cetirun-alpha")[4]["spec"]["http"][0]["route"][0]["destination"]["port"]["number"] = 9999

        def deny_dns(value):
            objects(value, "cetirun-alpha").append({"kind": "CiliumNetworkPolicy", "metadata": meta("cetirun-alpha", "deny-dns"),
                                                    "spec": {"endpointSelector": {}, "egressDeny": [{"toPorts": [{"ports": [{"port": "53"}]}]}]}})

        def platform_rollout_stuck(value):
            objects(value, "cetirun-system")[0]["status"]["readyReplicas"] = 1

        def node_not_ready(value):
            value["nodes"][1]["status"]["conditions"][0]["status"] = "False"

        def new_grant(value):
            value["readable"].append("default")

        def cluster_policy(value):
            value["ccnp"][0]["spec"] = {"endpointSelector": {"matchLabels": {"app": "x"}}}

        def service_target_port(value):
            objects(value, "cetirun-alpha")[6]["spec"]["ports"][0]["targetPort"] = 9999

        def service_port(value):
            objects(value, "cetirun-alpha")[6]["spec"]["ports"][0]["port"] = 80

        def endpoint_port(value):
            objects(value, "cetirun-alpha")[3]["ports"][0]["port"] = 9999

        cases = {
            "agents": (agent_phase, condition_reason, new_agent, resumed),
            "namespace/cetirun-alpha": (restart, crash, pvc_pending, endpoint_not_ready, route_drift, deny_dns,
                                        service_target_port, service_port, endpoint_port),
            "namespace/cetirun-system": (platform_rollout_stuck,),
            "nodes": (node_not_ready,),
            "namespaces": (new_grant,),
            "cluster": (cluster_policy,),
        }
        for section, mutations in cases.items():
            for mutation in mutations:
                with self.subTest(mutation=mutation.__name__):
                    (self.state_dir / "monitor-digest.json").write_bytes(committed)
                    value = cluster()
                    mutation(value)
                    self.write_cluster(value)
                    output = self.check()
                    self.assertEqual(output["result"], "changed")
                    self.assertEqual(output["reasons"], ["state_changed"])
                    self.assertIn(section, output["sections"])

    def rewrite_checked_at(self, when):
        path = self.state_dir / "monitor-digest.json"
        value = json.loads(path.read_text())
        value["checkedAt"] = when.strftime("%Y-%m-%dT%H:%M:%SZ")
        path.write_text(json.dumps(value))

    def test_a_full_run_is_due_a_day_after_the_last_completed_one(self):
        self.baseline()
        now = datetime.now(timezone.utc)
        self.rewrite_checked_at(now - timedelta(hours=23))
        self.assertEqual(self.check(), {"result": "unchanged"})
        for when in (now - timedelta(hours=25), now + timedelta(hours=1)):
            with self.subTest(when=when):
                self.rewrite_checked_at(when)
                self.assertEqual(self.check(), {"reasons": ["full_run_due"], "result": "changed"})

    def test_a_slack_report_that_waits_for_its_delivery_check_runs_the_task(self):
        slack = copy.deepcopy(CONFIG)
        slack["monitor"].update(deliver="slack", slackChannel="C0123456789", slackSecretName="slack")
        self.write_config(slack)
        state = self.state_dir / "monitor-state.json"
        state.write_text(json.dumps({"version": 1, "pendingDeliveries": {"execution-1": {"channel": "C0123456789"}},
                                     "knownIssues": {}}))
        state.chmod(0o600)
        self.assertEqual(self.check(), {"reasons": ["first_check", "pending_delivery"], "result": "changed"})
        self.assertEqual(self.commit(), {"result": "committed"})
        self.assertEqual(self.check(), {"reasons": ["unconfirmed", "pending_delivery"], "result": "changed"})
        # The next complete run confirmed the delivery and saved its issue state.
        self.save_assessment("delivered")
        self.assertEqual(self.check(), {"reasons": ["assessment_changed", "unconfirmed"], "result": "changed"})
        self.assertEqual(self.commit(), {"result": "committed"})
        self.assertEqual(self.check(), {"result": "unchanged"})
        state.chmod(0o644)
        self.assertEqual(self.check(), {"reasons": ["assessment_changed", "pending_delivery"], "result": "changed"})
        # Local delivery has no delivery check to wait for.
        state.write_text(json.dumps({"version": 1, "pendingDeliveries": {"execution-1": {"channel": "C0123456789"}},
                                     "knownIssues": {}}))
        self.write_config(CONFIG)
        self.assertEqual(self.check(), {"reasons": ["state_changed", "assessment_changed"], "result": "changed",
                                        "sections": ["delivery"]})

    def test_a_new_delivery_destination_runs_the_task(self):
        self.baseline()
        for monitor in ({"deliver": "slack", "slackChannel": "C0123456789", "slackSecretName": "slack"},
                        {"deliver": "slack", "slackChannel": "C9876543210", "slackSecretName": "slack"},
                        {"deliver": "local"}):
            with self.subTest(monitor=monitor):
                config = copy.deepcopy(CONFIG)
                config["monitor"].update(monitor)
                self.write_config(config)
                self.assertEqual(self.check(), {"reasons": ["state_changed"], "result": "changed",
                                                "sections": ["delivery"]})
                self.assertEqual(self.commit(), {"result": "committed"})
                self.confirm(f"to {monitor['deliver']}")
                self.assertEqual(self.check(), {"result": "unchanged"})

    def test_an_unhealthy_pod_keeps_its_identity(self):
        def operator(first, second, second_uid=None):
            value = cluster()
            system = value["objects"]["cetirun-system"]
            for index, (suffix, waiting) in enumerate((("a1", first), ("b2", second)), start=1):
                system[index] = pod("cetirun-system", f"operator-5d4f-{suffix}", "ReplicaSet", "operator-5d4f",
                                    labels={"pod-template-hash": "5d4f"}, waiting=waiting)
            if second_uid:
                system[2]["metadata"]["uid"] = second_uid
            return value

        self.write_cluster(operator("CrashLoopBackOff", None))
        self.check()
        self.save_assessment("a unhealthy")
        self.assertEqual(self.commit(), {"result": "committed"})
        # One recovers as the other fails: the same counts, another Pod to diagnose.
        self.write_cluster(operator(None, "CrashLoopBackOff"))
        self.assertEqual(self.check()["sections"], ["namespace/cetirun-system"])
        self.save_assessment("b unhealthy")
        self.assertEqual(self.commit(), {"result": "committed"})
        # A replacement with the same name and the same symptom is a new identity.
        self.write_cluster(operator(None, "CrashLoopBackOff", second_uid="replacement-uid"))
        self.assertEqual(self.check()["sections"], ["namespace/cetirun-system"])

    def test_a_commit_takes_the_state_only_when_the_run_ends_on_it(self):
        committed = self.baseline()
        for start, end in ((lambda value: value["nodes"].pop(), lambda value: None),
                           (lambda value: None, lambda value: value["nodes"].pop())):
            with self.subTest(start=start, end=end):
                (self.state_dir / "monitor-digest.json").write_bytes(committed)
                value = cluster()
                start(value)
                self.write_cluster(value)
                self.check()
                # The state changes while the run assesses it, and the run saves its issue state.
                value = cluster()
                end(value)
                self.write_cluster(value)
                self.save_assessment(f"run {start}")
                self.assertEqual(self.commit(), {"reasons": ["state_changed_during_run"], "result": "not_committed"})
                self.assertEqual((self.state_dir / "monitor-digest.json").read_bytes(), committed)
                self.assertFalse((self.state_dir / "monitor-digest-pending.json").exists())
                self.assertIn("assessment_changed", self.check()["reasons"])

    def test_an_issue_state_saved_without_a_commit_makes_the_next_run_complete(self):
        self.baseline()
        # A complete run without a checkId, or one that stopped between saving and committing.
        self.save_assessment("later run")
        self.assertEqual(self.check(), {"reasons": ["assessment_changed"], "result": "changed"})
        self.assertEqual(self.commit(), {"result": "committed"})
        self.assertEqual(self.check(), {"result": "unchanged"})
        (self.state_dir / "monitor-state.json").unlink()
        self.assertEqual(self.check(), {"reasons": ["assessment_changed"], "result": "changed"})

    def test_a_commit_needs_the_saved_issue_state(self):
        self.check()
        self.assertEqual(self.commit(), {"reasons": ["no_assessment"], "result": "not_committed"})
        self.assertFalse((self.state_dir / "monitor-digest.json").exists())
        self.assertFalse((self.state_dir / "monitor-digest-pending.json").exists())
        # Without its knownIssues, the saved state cannot be compared with the next run's.
        path = self.state_dir / "monitor-state.json"
        path.write_text(json.dumps({"version": 1, "lastCheck": "no issues", "pendingDeliveries": {}}))
        path.chmod(0o600)
        self.check()
        self.assertEqual(self.commit(), {"reasons": ["no_assessment"], "result": "not_committed"})
        self.assertFalse((self.state_dir / "monitor-digest.json").exists())

    def test_a_commit_that_a_second_complete_run_does_not_confirm_lets_no_tick_skip(self):
        node = "platform/node-a-uid/Node/node-a/Unschedulable"
        route = "alpha-uid/cetirun-alpha/VirtualService/alpha/RouteDrift"
        runs = {
            # Schedulable at both reads, and cordoned for a while during the run, which reported it: neither read saw
            # the cordon.
            "a fault that the run saw only between its reads": ((), (node,)),
            # A route that stayed broken, which the run did not see as broken while it diagnosed it.
            "a known fault that the run did not see": ((route,), ()),
        }
        for index, (name, (before, during)) in enumerate(runs.items()):
            with self.subTest(run=name):
                self.state_dir = self.home / f"cetiadmin-{index}"
                self.state_dir.mkdir(mode=0o700)
                self.baseline(before)
                self.rewrite_checked_at(datetime.now(timezone.utc) - timedelta(hours=25))
                self.assertEqual(self.check(), {"reasons": ["full_run_due"], "result": "changed"})
                self.save_assessment("between the reads", during)
                self.assertEqual(self.commit(), {"result": "committed"})
                # The next run is complete, and a tick is skipped only after two runs agree again.
                self.confirm("as it is", before)
                self.confirm("as it still is", before)
                self.assertEqual(self.check(), {"result": "unchanged"})

    def test_a_pod_that_restarted_and_a_pvc_keep_their_identity(self):
        def alpha(pod_uid="pod-uid", claim_uid="claim-uid", restarts=2):
            value = cluster()
            objects = value["objects"]["cetirun-alpha"]
            # A Ready Pod after OOM restarts, and a claim that waits without capacity.
            objects[1]["metadata"]["uid"] = pod_uid
            objects[1]["status"]["containerStatuses"][0].update(
                restartCount=restarts, lastState={"terminated": {"reason": "OOMKilled", "exitCode": 137}})
            objects[2]["metadata"]["uid"] = claim_uid
            objects[2]["status"] = {"phase": "Pending"}
            return value

        self.write_cluster(alpha())
        self.baseline()
        # A replacement with the same restart count and reason restarted in its own life, and a claim that cannot
        # be provisioned can replace one that waited for its first consumer. A further restart is a change too.
        for name, value in (("Pod", alpha(pod_uid="replacement-pod-uid")),
                            ("PVC", alpha(claim_uid="replacement-claim-uid")), ("restart", alpha(restarts=3))):
            with self.subTest(replaced=name):
                self.write_cluster(value)
                self.assertEqual(self.check()["sections"], ["namespace/cetirun-alpha"])

    def test_an_omitted_or_null_endpoint_readiness_counts_as_ready(self):
        def alpha(**conditions):
            value = cluster()
            value["objects"]["cetirun-alpha"][3]["endpoints"][0]["conditions"] = conditions
            return value

        self.write_cluster(alpha())
        self.baseline()
        for conditions in ({"ready": None}, {"ready": True}, {"serving": True}):
            with self.subTest(conditions=conditions):
                self.write_cluster(alpha(**conditions))
                self.assertEqual(self.check(), {"result": "unchanged"})
        # The only backend, for example of a Service without a selector, stops being ready.
        self.write_cluster(alpha(ready=False))
        self.assertEqual(self.check()["sections"], ["namespace/cetirun-alpha"])

    def test_endpoints_count_for_each_port_tuple(self):
        def multi(first, second):
            value = cluster()
            value["objects"]["cetirun-system"] += [
                endpoint_slice("cetirun-system", "multi", first, port=8080, name="multi-a"),
                endpoint_slice("cetirun-system", "multi", second, port=9090, name="multi-b")]
            return value

        self.write_cluster(multi(True, False))
        self.check()
        self.save_assessment("working port")
        self.assertEqual(self.commit(), {"result": "committed"})
        # The only ready backend moves to the unused port: the same port set, and the same counts in total.
        self.write_cluster(multi(False, True))
        self.assertEqual(self.check()["sections"], ["namespace/cetirun-system"])

    def test_writes_that_leave_the_state_as_it_was_do_not_block_the_commit(self):
        self.baseline()
        self.save_assessment("before")
        self.assertEqual(self.check(), {"reasons": ["assessment_changed"], "result": "changed"})
        value = cluster()
        for item in value["agents"]:
            item["metadata"]["resourceVersion"] = "300"
            item["metadata"]["generation"] = item["status"]["observedGeneration"] = 3
            item["status"]["lastReconcileTime"] = "2030-01-02T00:00:00Z"
            item["status"]["aiGateway"]["lastVerifiedTime"] = "2030-01-02T00:00:00Z"
            for entry in item["status"]["conditions"]:
                entry.update(message="reconciled again", lastTransitionTime="2030-01-02T00:00:00Z")
        for item in value["nodes"]:
            item["metadata"]["resourceVersion"] = "300"
            for entry in item["status"]["conditions"]:
                entry["lastHeartbeatTime"] = "2030-01-02T00:00:00Z"
        for items in value["objects"].values():
            for item in items:
                # Controllers rewrite objects without a change of their state, for example AKS's Istio add-on its
                # Deployments every few minutes.
                item["metadata"].update(resourceVersion="300", generation=17600)
        self.write_cluster(value)
        self.save_assessment("after")
        self.assertEqual(self.commit(), {"result": "committed"})

    def test_a_new_state_that_the_run_diagnosed_wrongly_is_checked_again(self):
        self.baseline()
        # The route points at a wrong port at both reads, and works for a while as the run diagnoses it.
        value = cluster()
        value["objects"]["cetirun-alpha"][4]["spec"]["http"][0]["route"][0]["destination"]["port"]["number"] = 9999
        self.write_cluster(value)
        self.assertEqual(self.check(), {"reasons": ["state_changed"], "result": "changed",
                                        "sections": ["namespace/cetirun-alpha"]})
        self.save_assessment("the route worked")
        self.assertEqual(self.commit(), {"result": "committed"})
        # A new state needs a second complete run, which sees the broken route, and a third that agrees with it.
        route = "alpha-uid/cetirun-alpha/VirtualService/alpha/RouteDrift"
        self.confirm("the route is broken", (route,))
        self.confirm("the route is still broken", (route,))
        self.assertEqual(self.check(), {"result": "unchanged"})


    def test_a_failed_or_denied_read_keeps_each_tick_complete_and_prints_no_command_output(self):
        self.baseline()
        value = cluster()
        value["fail"] = {"nodes": "forbidden", "get:cetirun-alpha:" + ROUTES: "unavailable", "can-i:default": "unavailable"}
        self.write_cluster(value)
        output = self.check()
        self.assertEqual(output["reasons"], ["state_changed", "read_failed"])
        self.assertEqual(output["sections"], ["namespace/cetirun-alpha", "namespaces", "nodes"])
        self.assertEqual(self.commit(), {"result": "committed"})
        # A second complete run that meets the same errors confirms the state, but a complete run can still read
        # what the check could not, such as a route by its name: each tick stays complete while a read fails.
        self.assertEqual(self.check(), {"reasons": ["unconfirmed", "read_failed"], "result": "changed"})
        self.save_assessment("the same errors")
        self.assertEqual(self.commit(), {"result": "committed"})
        self.assertEqual(self.check(), {"reasons": ["read_failed"], "result": "changed"})
        # The other objects of the namespace were read one resource at a time.
        calls = [json.loads(line) for line in self.calls_path.read_text().splitlines()]
        self.assertIn(["--context=cetiadmin", "--request-timeout=15s", "get", "pods", "--output=json",
                       "--namespace", "cetirun-alpha"], calls)
        value["fail"] = {}
        self.write_cluster(value)
        self.assertEqual(self.check(), {"reasons": ["state_changed"], "result": "changed",
                                        "sections": ["namespace/cetirun-alpha", "namespaces", "nodes"]})

    def test_a_denial_with_its_reason_is_not_a_failed_read(self):
        # AKS answers a denied access review with its reason.
        value = cluster()
        value["denial"] = " - default: Azure does not have opinion for this user."
        self.write_cluster(value)
        self.baseline()
        self.assertEqual(self.check(), {"result": "unchanged"})
        self.write_cluster(cluster())
        self.assertEqual(self.check(), {"result": "unchanged"})

    def test_an_object_that_a_run_could_not_judge_keeps_each_tick_complete(self):
        unassessed = "alpha-uid/cetirun-alpha/VirtualService/alpha/Unassessed"
        broken = "alpha-uid/cetirun-alpha/VirtualService/alpha/RouteDrift"
        self.baseline((unassessed,))
        # Both runs timed out as they diagnosed the route and saved the same issue keys.
        self.assertEqual(self.check(), {"reasons": ["unassessed"], "result": "changed"})
        self.save_assessment("timed out again", (unassessed,))
        self.assertEqual(self.commit(), {"result": "committed"})
        self.assertEqual(self.check(), {"reasons": ["unassessed"], "result": "changed"})
        # A run that judges the route saves its fault, and a tick is skipped after a second run agrees.
        self.save_assessment("judged", (broken,))
        self.assertEqual(self.commit(), {"result": "committed"})
        self.confirm("judged again", (broken,))
        self.assertEqual(self.check(), {"result": "unchanged"})
        # Only the fault of a key counts, and a permission gap is no Unassessed object.
        for key in ("platform/binding-uid/cluster/RoleBinding/cluster-wide/Forbidden",
                    "alpha-uid/cetirun-alpha/Unassessed/alpha/RouteDrift"):
            with self.subTest(key=key):
                self.save_assessment("other faults", (key,))
                self.assertEqual(self.check(), {"reasons": ["assessment_changed"], "result": "changed"})

    def test_a_pod_that_leaves_or_joins_a_network_policy_selector_is_a_change(self):
        dns_pods = {"matchLabels": {"k8s-app": "kube-dns"}}
        kube_system = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                       "podSelector": dns_pods}

        def network_policy(*peers):
            return "NetworkPolicy", {"podSelector": {}, "policyTypes": ["Egress"], "egress": [{"to": list(peers)}]}

        def cilium_policy(*peers):
            return "CiliumNetworkPolicy", {"endpointSelector": {}, "egress": [{"toEndpoints": list(peers)}]}

        def variant(policy, dns=None, operator=None, namespace=None):
            value = cluster()
            alpha = value["objects"]["cetirun-alpha"]
            alpha[5]["spec"] = {"podSelector": {}, "policyTypes": ["Egress"]}
            kind, spec = policy
            alpha.append({"kind": kind, "metadata": meta("cetirun-alpha", "peers"), "spec": spec})
            for item in value["objects"]["kube-system"]:
                if item["metadata"]["name"].startswith("coredns-"):
                    item["metadata"]["labels"] = {"pod-template-hash": "6d9f", **(dns or {"k8s-app": "kube-dns"})}
            value["objects"]["cetirun-system"][1]["metadata"]["labels"].update(operator or {})
            value["namespaces"][4]["metadata"]["labels"].update(namespace or {})
            return value

        moved = {"dns": {"k8s-app": "coredns"}}
        cases = [
            # The DNS Service can select its Pods by another label: they stay Ready and in its endpoints.
            ("a DNS Pod leaves the DNS peers", network_policy(kube_system), moved, True),
            ("a label that no selector reads", network_policy(kube_system),
             {"dns": {"k8s-app": "kube-dns", "version": "v2"}}, False),
            ("a Pod of another namespace gets the peer labels", network_policy(kube_system),
             {"operator": {"k8s-app": "kube-dns"}}, False),
            ("a namespace gets the labels of a namespace selector",
             network_policy({"namespaceSelector": {"matchLabels": {"dns": "true"}}, "podSelector": dns_pods}),
             {"namespace": {"dns": "true"}}, True),
            ("an expression", network_policy({"namespaceSelector": {}, "podSelector": {"matchExpressions": [
                {"key": "k8s-app", "operator": "In", "values": ["kube-dns"]}]}}), moved, True),
            ("a Cilium peer in another namespace", cilium_policy(
                {"matchLabels": {"k8s:io.kubernetes.pod.namespace": "kube-system", "k8s:k8s-app": "kube-dns"}}),
             moved, True),
            ("a Cilium peer that names no namespace is in its policy's namespace",
             cilium_policy({"matchLabels": {"k8s:k8s-app": "kube-dns"}}), moved, False),
        ]
        for index, (name, policy, change, changed) in enumerate(cases):
            with self.subTest(case=name):
                self.state_dir = self.home / f"cetiadmin-{index}"
                self.state_dir.mkdir(mode=0o700)
                self.write_cluster(variant(policy))
                self.baseline()
                self.write_cluster(variant(policy, **change))
                if changed:
                    self.assertEqual(self.check(), {"reasons": ["state_changed"], "result": "changed",
                                                    "sections": ["namespace/kube-system"]})
                else:
                    self.assertEqual(self.check(), {"result": "unchanged"})

    def test_the_policy_selectors_of_the_ready_backends_of_a_service_count(self):
        def resolvers(allowed, serving="coredns-6d9f-d1"):
            """Two Ready resolver Pods; the DNS Service has one of them, and the policy allows the Pod allowed."""
            value = cluster()
            value["objects"]["cetirun-alpha"][5]["spec"]["egress"][0]["to"][0]["podSelector"] = {
                "matchLabels": {"dns": "allowed"}}
            value["objects"]["kube-system"][3:] = [
                *(pod("kube-system", name, "ReplicaSet", "coredns-6d9f", labels={
                    "k8s-app": "kube-dns", "pod-template-hash": "6d9f", **({"dns": "allowed"} if name == allowed else {})})
                  for name in (serving, "coredns-6d9f-d2")),
                endpoint_slice("kube-system", "kube-dns", True, port=53, pods=[serving])]
            return value

        self.write_cluster(resolvers(allowed="coredns-6d9f-d1"))
        self.baseline()
        # The allowed label moves from the Pod of the Service to the standby: the same Pod lines and the same counts.
        self.write_cluster(resolvers(allowed="coredns-6d9f-d2"))
        self.assertEqual(self.check(), {"reasons": ["state_changed"], "result": "changed",
                                        "sections": ["namespace/kube-system"]})
        # A healthy replacement of the Pod of the Service, with its labels, is no change.
        self.write_cluster(resolvers(allowed="coredns-6d9f-d3", serving="coredns-6d9f-d3"))
        self.assertEqual(self.check(), {"result": "unchanged"})

    def test_the_workload_of_a_ready_backend_counts(self):
        def system(serving, template="5d4f"):
            """The only ready endpoint of a Service web: a Pod of operator, or of helper, which no policy tells apart."""
            value = cluster()
            objects = value["objects"]["cetirun-system"]
            objects[1:3] = [pod("cetirun-system", f"operator-{template}-{suffix}", "ReplicaSet", f"operator-{template}",
                                labels={"pod-template-hash": template}) for suffix in ("a1", "b2")]
            objects += [pod("cetirun-system", "helper-7c7c-h1", "ReplicaSet", "helper-7c7c",
                            labels={"pod-template-hash": "7c7c"}),
                        endpoint_slice("cetirun-system", "web", True, pods=[serving])]
            return value

        self.write_cluster(system("operator-5d4f-a1"))
        self.baseline()
        # The endpoint moves to a Pod of another workload: the same Pods, port, count, and policy selectors.
        self.write_cluster(system("helper-7c7c-h1"))
        self.assertEqual(self.check(), {"reasons": ["state_changed"], "result": "changed",
                                        "sections": ["namespace/cetirun-system"]})
        # A healthy replacement in the same workload, from its next ReplicaSet, is no change.
        self.write_cluster(system("operator-77aa-a1", template="77aa"))
        self.assertEqual(self.check(), {"result": "unchanged"})

    def test_a_check_that_cannot_run_is_a_change_without_a_pending_digest(self):
        self.baseline()
        self.env["PATH"] = str(self.root / "missing")
        self.assertEqual(self.check(), {"reasons": ["error:kubectl_unavailable"], "result": "changed"})
        self.assertFalse((self.state_dir / "monitor-digest-pending.json").exists())
        self.assertEqual(self.commit(), {"result": "nothing_to_commit"})

    def test_unsafe_state_and_invalid_config_are_errors(self):
        self.baseline()
        self.state_dir.chmod(0o750)
        self.assertEqual(self.check(), {"reasons": ["error:unsafe_state"], "result": "changed"})
        self.assertEqual(self.run_cli("commit", "--state-dir", str(self.state_dir), "--check-id", "0" * 16),
                         (1, {"code": "unsafe_state", "result": "error"}))
        self.state_dir.chmod(0o700)
        link = self.root / "link"
        link.symlink_to(self.state_dir)
        self.assertEqual(self.run_cli("check", "--state-dir", str(link)),
                         (0, {"reasons": ["error:unsafe_state"], "result": "changed"}))
        for config in ({"instance": {"name": "cetiadmin", "namespace": "cetirun-cetiadmin", "uid": "bad uid"},
                        "monitor": CONFIG["monitor"]}, {"instance": CONFIG["instance"], "monitor": {"deliver": "teams"}}):
            with self.subTest(config=config):
                self.write_config(config)
                self.assertEqual(self.check(), {"reasons": ["error:invalid_config"], "result": "changed"})
        self.config_path.unlink()
        self.assertEqual(self.check(), {"reasons": ["error:invalid_config"], "result": "changed"})
        self.assertEqual(self.run_cli("check", "--unknown"), (0, {"reasons": ["error:invalid_arguments"], "result": "changed"}))

    def test_a_digest_of_another_instance_or_an_unrecognized_one_is_not_reused(self):
        committed = self.baseline()
        other = json.loads(committed)
        other["instanceUID"] = "other-uid"
        (self.state_dir / "monitor-digest.json").write_text(json.dumps(other))
        self.assertEqual(self.check(), {"reasons": ["first_check"], "result": "changed"})
        broken = json.loads(committed)
        broken["digest"] = "not-a-digest"
        (self.state_dir / "monitor-digest.json").write_text(json.dumps(broken))
        self.assertEqual(self.check(), {"reasons": ["error:state_conflict"], "result": "changed"})

    def test_an_unchanged_check_removes_the_pending_digest_of_an_earlier_change(self):
        self.baseline()
        value = cluster()
        value["nodes"].pop()
        self.write_cluster(value)
        self.assertEqual(self.check()["sections"], ["nodes"])
        self.assertTrue((self.state_dir / "monitor-digest-pending.json").exists())
        self.write_cluster(cluster())
        self.assertEqual(self.check(), {"result": "unchanged"})
        self.assertEqual(self.commit(), {"result": "nothing_to_commit"})

    def test_a_failed_check_ends_the_pending_digest_of_an_interrupted_run(self):
        committed = self.baseline()
        value = cluster()
        value["nodes"].pop()
        self.write_cluster(value)
        self.assertEqual(self.check()["sections"], ["nodes"])
        interrupted = self.check_id
        # That run stops before its commit. The next run's check fails, and its complete run must not commit the
        # state that the interrupted run read.
        self.env["PATH"] = str(self.root / "missing")
        self.assertEqual(self.check(), {"reasons": ["error:kubectl_unavailable"], "result": "changed"})
        self.assertFalse((self.state_dir / "monitor-digest-pending.json").exists())
        self.assertEqual(self.commit(interrupted), {"result": "nothing_to_commit"})
        self.assertEqual((self.state_dir / "monitor-digest.json").read_bytes(), committed)
        self.env["PATH"] = str(self.root / "bin")
        self.assertEqual(self.check()["sections"], ["nodes"])

    def test_a_commit_takes_only_the_check_of_its_own_run(self):
        committed = self.baseline()
        value = cluster()
        value["nodes"].pop()
        self.write_cluster(value)
        self.check()
        self.assertEqual(self.commit("0123456789abcdef"), {"result": "nothing_to_commit"})
        self.assertEqual((self.state_dir / "monitor-digest.json").read_bytes(), committed)
        for extra in ((), ("--check-id", "not-a-check-id")):
            with self.subTest(extra=extra):
                self.assertEqual(self.run_cli("commit", "--state-dir", str(self.state_dir), *extra),
                                 (1, {"code": "invalid_arguments", "result": "error"}))
        self.assertEqual(self.commit(), {"result": "committed"})
        self.confirm()
        self.assertEqual(self.check(), {"result": "unchanged"})

    def test_a_busy_state_directory_is_a_change(self):
        import fcntl

        self.baseline()
        descriptor = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        self.assertEqual(self.check(), {"reasons": ["error:busy"], "result": "changed"})

    def test_only_read_requests_in_context_cetiadmin(self):
        self.baseline()
        calls = [json.loads(line) for line in self.calls_path.read_text().splitlines()]
        self.assertTrue(calls)
        for call in calls:
            with self.subTest(call=call):
                self.assertEqual(call[:2], ["--context=cetiadmin", "--request-timeout=15s"])
                self.assertIn(call[2], {"get", "auth"})
                if call[2] == "auth":
                    self.assertEqual(call[3:6], ["can-i", "list", "pods"])
                self.assertNotIn("secrets", ",".join(call))
        namespaces = {call[-1] for call in calls if call[2] == "get" and "--namespace" in call}
        self.assertEqual(namespaces, {"cetirun-alpha", "cetirun-beta", "cetirun-system", "kube-system"})
        asked = {call[-1] for call in calls if call[2] == "auth"}
        self.assertEqual(asked, {"cetirun-system", "kube-system", "default"})


if __name__ == "__main__":
    unittest.main()
