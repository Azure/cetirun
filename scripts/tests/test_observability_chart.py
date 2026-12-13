# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Structure of the cetirun-observability chart's rendered objects."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tomllib
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "app/cetirun-observability/chart"
OFFLINE = {**os.environ, "KUBECONFIG": os.devnull, "HELM_REGISTRY_CONFIG": os.devnull, "HELM_REPOSITORY_CONFIG": os.devnull}
BASE = ["--namespace", "cetirun-system", "--set-string", "clusterName=example",
        "--set-string", "adx.endpoint=https://example.westus.kusto.windows.net",
        "--set-string", "ingestor.clientId=66666666-6666-6666-6666-666666666666"]
ALERTER = ["--set-string", "alerter.endpoint=https://alerts.example.com",
           "--set-string", "alerter.clientId=77777777-7777-7777-7777-777777777777",
           "--set-string", "alerter.destination=example-team"]
# A collector that keeps the metrics of the rule on volumes, and not those of the rule on node file systems. The
# chart's collector keeps both.
VOLUME_METRICS = ["--set-json", 'metrics.keep=["^kubelet_volume_stats_(available_bytes|capacity_bytes)$"]']


@unittest.skipUnless(shutil.which("helm"), "requires Helm")
class ObservabilityChartTests(unittest.TestCase):
    def render(self, *extra):
        result = subprocess.run(["helm", "template", "observability", str(CHART), *BASE, *extra],
                                env=OFFLINE, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [doc for doc in yaml.safe_load_all(result.stdout) if doc]

    @staticmethod
    def find(documents, kind, name):
        return next(doc for doc in documents if doc["kind"] == kind and doc["metadata"]["name"] == name)

    def collector_config(self, documents):
        return tomllib.loads(self.find(documents, "ConfigMap", "cetirun-adx-mon-collector")["data"]["config.toml"])

    def test_log_routes_put_agent_pods_first_and_cover_the_platform(self):
        config = self.collector_config(self.render())
        targets = config["host-log"][0]["static-pod-target"]
        routes = [(target.get("namespace", ""), target.get("label-targets", {}), target["destination"]) for target in targets]
        # The first matching route wins: Agent Pods, in any namespace, before any
        # namespace route, so an Agent's logs never reach the platform tables.
        agent = [index for index, (_, _, destination) in enumerate(routes) if destination.startswith("CetiRunAgents:")]
        platform = [index for index, (namespace, labels, _) in enumerate(routes) if namespace and not labels]
        self.assertEqual(agent, [0, 1, 2])
        self.assertTrue(platform and min(platform) > max(agent))
        self.assertEqual({labels.get("app.kubernetes.io/name") for _, labels, _ in routes[:3]},
                         {"cetirun", "cetirun-terminal", "cetirun-copilot-proxy"})
        self.assertIn(("cetirun-system", {}, "CetiRunLogs:Platform"), routes)
        self.assertNotIn("kube-system", {namespace for namespace, _, _ in routes})
        self.assertEqual({tuple(target["parsers"]) for target in targets}, {("json",)})

    def test_kube_system_logs_can_be_added_to_the_platform_routes(self):
        # As the observability page shows: the list replaces the default one, and an Agent's Pods still come first.
        defaults = yaml.safe_load((CHART / "values.yaml").read_text())["logs"]["platformNamespaces"]
        namespaces = [*defaults, "kube-system"]
        config = self.collector_config(self.render("--set", "logs.platformNamespaces={" + ",".join(namespaces) + "}"))
        targets = config["host-log"][0]["static-pod-target"]
        routes = [(target.get("namespace", ""), target.get("label-targets", {}), target["destination"]) for target in targets]
        for namespace in ["cetirun-system", *namespaces]:
            self.assertIn((namespace, {}, "CetiRunLogs:Platform"), routes)
        self.assertEqual([destination for _, _, destination in routes[:3]],
                         ["CetiRunAgents:AgentLogs", "CetiRunAgents:AgentLogs", "CetiRunAgents:CopilotProxy"])
        observability = (ROOT / "site/content/en/docs/operations/observability.md").read_text()
        documented = re.search(r"        platformNamespaces:\n((?:          - [\w-]+\n)+)```", observability)[1]
        self.assertEqual(re.findall(r"- ([\w-]+)", documented), namespaces)

    def test_platform_pods_add_only_the_selected_pods_of_a_namespace(self):
        # As the observability page shows: the Cilium agent and operator, and csi-driver-nfs, without the rest of kube-system.
        observability = (ROOT / "site/content/en/docs/operations/observability.md").read_text()
        example = next(block for block in re.findall(r"```yaml\n(.*?)```", observability, re.S) if "platformPods:" in block)
        pods = yaml.safe_load(example)["platform"]["values"]["cetirun-observability"]["logs"]["platformPods"]
        self.assertEqual(pods, [{"namespace": "kube-system", "labels": {"k8s-app": "cilium"}},
                                {"namespace": "kube-system", "labels": {"io.cilium/app": "operator"}},
                                {"namespace": "kube-system", "labels": {"app": "csi-nfs-controller"}},
                                {"namespace": "kube-system", "labels": {"app": "csi-nfs-node"}}])

        def routes(*extra):
            targets = self.collector_config(self.render(*extra))["host-log"][0]["static-pod-target"]
            return [(target.get("namespace", ""), target.get("label-targets", {}), target["destination"]) for target in targets]

        default = routes()
        selected = routes("--set-json", "logs.platformPods=" + json.dumps(pods))
        # The other routes keep their order and come first: a Pod that one of them selects keeps its route.
        self.assertEqual(selected[:len(default)], default)
        self.assertEqual(selected[len(default):], [(pod["namespace"], pod["labels"], "CetiRunLogs:Platform") for pod in pods])
        self.assertNotIn("kube-system", {namespace for namespace, labels, _ in selected if not labels})

    def test_platform_pods_are_checked(self):
        cases = [
            ('{"namespace": "kube-system", "labels": {"k8s-app": "cilium"}}', "logs.platformPods must be a list"),
            ('["kube-system"]', "logs.platformPods[0] must have a namespace and labels"),
            ('[{"namespace": "kube-system", "selector": {"k8s-app": "cilium"}}]',
             "logs.platformPods[0].selector is not a value of a platform Pod"),
            ('[{"labels": {"k8s-app": "cilium"}}]', "logs.platformPods[0].namespace must be a namespace"),
            ('[{"namespace": "Kube_System", "labels": {"k8s-app": "cilium"}}]', "logs.platformPods[0].namespace must be a namespace"),
            ('[{"namespace": "kube-system"}]', "logs.platformPods[0].labels must have at least one label"),
            ('[{"namespace": "kube-system", "labels": {}}]', "logs.platformPods[0].labels must have at least one label"),
            ('[{"namespace": "kube-system", "labels": {"k8s app": "cilium"}}]', 'logs.platformPods[0].labels has "k8s app"'),
            # The routes keep each value as YAML reads it: a namespace that is false or 0 would leave its route without
            # a namespace, so that the route matches the labels in every namespace.
            ('[{"namespace": false, "labels": {"k8s-app": "cilium"}}]', "logs.platformPods[0].namespace must be a namespace"),
            ('[{"namespace": 0, "labels": {"k8s-app": "cilium"}}]', "logs.platformPods[0].namespace must be a namespace"),
            ('[{"namespace": "kube-system", "labels": {"k8s-app": true}}]',
             "logs.platformPods[0].labels.k8s-app must be a label value"),
            # ADX-Mon compares each value with the Pod's label, which is empty when the Pod does not have the label: an
            # empty value would also select the Pods of the namespace without it.
            ('[{"namespace": "kube-system", "labels": {"k8s-app": ""}}]',
             "logs.platformPods[0].labels.k8s-app must be a label value that is not empty"),
            # An Agent of the agent chart can have any app.kubernetes.io/name, and its Pods have only the labels of the
            # chart, CetiRun, Kubernetes and Istio: an entry needs a label that Agent Pods do not have.
            ('[{"namespace": "kube-system", "labels": {"app.kubernetes.io/name": "csi-driver-nfs"}}]',
             "logs.platformPods[0].labels must include a label that Agent Pods do not have"),
            ('[{"namespace": "kube-system", "labels": {"app.kubernetes.io/instance": "example", '
             '"topology.kubernetes.io/zone": "example-1", "controller-revision-hash": "example-0"}}]',
             "logs.platformPods[0].labels must include a label that Agent Pods do not have"),
            ('[{"namespace": "kube-system", "labels": {"sandbox.cetirun.microsoft.com/agent-uid": "example", '
             '"service.istio.io/canonical-name": "example"}}]',
             "logs.platformPods[0].labels must include a label that Agent Pods do not have"),
            ('[{"namespace": "kube-system", "labels": {"statefulset.kubernetes.io/pod-name": "example-0", '
             '"azure.workload.identity/use": "true", "helm.sh/chart": "example-1.0.0"}}]',
             "logs.platformPods[0].labels must include a label that Agent Pods do not have"),
        ]
        for value, message in cases:
            result = subprocess.run(["helm", "template", "observability", str(CHART), *BASE, "--set-json", f"logs.platformPods={value}"],
                                    env=OFFLINE, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0, value)
            self.assertIn(message, result.stderr, value)
        # A label that Agent Pods do not have is enough, also next to app.kubernetes.io/name.
        self.render("--set-json", 'logs.platformPods=[{"namespace": "kube-system", '
                                  '"labels": {"app.kubernetes.io/name": "csi-driver-nfs", "app": "csi-nfs-node"}}]')

    def test_platform_namespaces_are_checked(self):
        # A namespace that YAML reads as false or 0, or an empty one, would leave its route without a namespace: the
        # route would send the logs of every Pod that no earlier route selects to the Platform table.
        for value in ('[false]', '[0]', '[""]', '["Kube_System"]'):
            result = subprocess.run(["helm", "template", "observability", str(CHART), *BASE,
                                     "--set-json", f"logs.platformNamespaces={value}"],
                                    env=OFFLINE, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0, value)
            self.assertIn("logs.platformNamespaces[0] must be a namespace", result.stderr, value)

    def test_agent_pods_stay_out_of_the_platform_routes_also_without_agent_logs(self):
        # ADX-Mon gives a Pod the destination of the first route that matches it: the namespace of the route, if it
        # names one, and each of its labels must be the Pod's. It collects nothing from a Pod whose destination is empty.
        def destination(targets, namespace, labels):
            for target in targets:
                if target.get("namespace", namespace) == namespace and all(
                        labels.get(key) == value for key, value in target.get("label-targets", {}).items()):
                    return target["destination"]
            return None

        selectors = {
            "platform Pods": ["--set-json", 'logs.platformPods=[{"namespace": "cetirun-example", '
                                            '"labels": {"app.kubernetes.io/instance": "example", "tier": "tools"}}]'],
            "platform namespaces": ["--set-json", 'logs.platformNamespaces=["cetirun-example"]'],
        }
        workloads = ("cetirun", "cetirun-terminal", "cetirun-copilot-proxy")
        labels = lambda name: {"app.kubernetes.io/name": name, "app.kubernetes.io/instance": "example"}
        # A standalone Agent renamed with nameOverride, with the labels that Kubernetes and Istio add to its Pod.
        renamed = {**labels("example-agent"), "controller-revision-hash": "example-agent-0", "apps.kubernetes.io/pod-index": "0",
                   "statefulset.kubernetes.io/pod-name": "example-agent-0", "topology.kubernetes.io/zone": "example-1",
                   "security.istio.io/tlsMode": "istio", "service.istio.io/canonical-name": "example-agent"}
        for selector, extra in selectors.items():
            for enabled, expected in (("true", ["CetiRunAgents:AgentLogs", "CetiRunAgents:AgentLogs", "CetiRunAgents:CopilotProxy"]),
                                      ("false", ["", "", ""])):
                with self.subTest(selector=selector, agents=enabled):
                    config = self.collector_config(self.render("--set", f"logs.agents.enabled={enabled}", *extra))
                    targets = config["host-log"][0]["static-pod-target"]
                    self.assertEqual([destination(targets, "cetirun-example", labels(name)) for name in workloads], expected)
                    # A Pod of the namespace that is not an Agent workload is still collected.
                    tool = {**labels("example-tool"), "tier": "tools"}
                    self.assertEqual(destination(targets, "cetirun-example", tool), "CetiRunLogs:Platform")
                    if selector == "platform Pods":
                        # The entry has a label that Agent Pods do not have, so it never selects the renamed Agent.
                        self.assertIsNone(destination(targets, "cetirun-example", renamed))
                    if enabled == "false":
                        self.assertNotIn("CetiRunAgents", json.dumps(targets))

    def test_collector_has_no_write_endpoint_and_keeps_only_listed_metrics(self):
        config = self.collector_config(self.render())
        for section in ("otel-log", "otel-metric", "prometheus-remote-write", "kubelet-discovery"):
            self.assertNotIn(section, config)
        self.assertEqual(config["listen-addr"], "127.0.0.1:8080")
        self.assertNotIn("insecure-skip-verify", config)
        scrape = config["prometheus-scrape"]
        self.assertIs(scrape["default-drop-metrics"], True)
        self.assertIn("^litellm_", scrape["keep-metrics"])
        self.assertEqual(scrape["scrape-interval"], 60)
        keep = [re.compile(pattern) for pattern in scrape["keep-metrics"]]
        drop = [re.compile(pattern) for pattern in scrape["drop-metrics"]]

        def collected(name):
            return any(p.search(name) for p in keep) and not any(p.search(name) for p in drop)

        # What CollectionHealth() and the dashboard read is collected: each metric
        # table that they name, as its metric name.
        reads = [(ROOT / "infra/cluster/modules/adx/cetirun-health.kql").read_text()]
        dashboard = json.loads((ROOT / "app/cetirun-observability/dashboards/cetirun.json").read_text())
        metrics = {source["id"] for source in dashboard["dataSources"] if source["database"] == "CetiRunMetrics"}
        reads += [query["text"] for query in dashboard["queries"] if query["dataSource"]["dataSourceId"] in metrics]
        tables = {table for text in reads for table in re.findall(r"\b((?:Adxmon|Kube|Litellm|Cetirun|Container)[A-Z]\w*)\b", text)}
        names = {re.sub(r"(?<!^)(?=[A-Z])", "_", table).lower() for table in tables}
        self.assertLessEqual({"adxmon_table_quota_rejected_records_total", "adxmon_ingestor_upload_failures_total",
                              "adxmon_ingestor_health_status", "kube_pod_container_status_restarts_total",
                              "container_fs_usage_bytes", "container_fs_limit_bytes"}, names)
        for name in sorted(names) + ["kube_pod_status_phase", "kube_node_status_condition",
                                     "adxmon_collector_scrape_duration_seconds_sum",
                                     "adxmon_collector_scrape_duration_seconds_count",
                                     "litellm_request_total_latency_metric_bucket",
                                     # The file systems and disks of each node, which the kubelet reports only for
                                     # its root cgroup.
                                     "container_fs_inodes_free", "container_fs_inodes_total",
                                     "container_fs_io_time_seconds_total", "container_fs_sector_reads_total",
                                     "container_fs_sector_writes_total"]:
            self.assertTrue(collected(name), name)
        # Series that repeat each Pod's spec, or each table's backlog, uploads
        # and latency every minute, and ADX-Mon's histogram buckets are not.
        # Neither are the IO and network series that the kubelet also reports
        # for each container and Pod.
        for name in ("adxmon_table_backlog_bytes", "adxmon_table_backlog_limit_bytes",
                     "adxmon_table_backlog_rejected_records", "adxmon_table_backlog_oldest_age_seconds",
                     "adxmon_ingestor_wal_segments_uploaded_total", "adxmon_ingestor_sample_latency",
                     "adxmon_collector_scrape_duration_seconds_bucket", "adxmon_collector_transfer_latency_seconds_bucket",
                     "kube_pod_tolerations", "kube_pod_container_info", "kube_pod_status_qos_class",
                     "container_network_receive_bytes_total", "container_network_receive_errors_total",
                     "container_fs_reads_bytes_total", "container_fs_writes_bytes_total", "container_fs_reads_total",
                     "container_blkio_device_usage_total"):
            self.assertFalse(collected(name), name)
        self.assertFalse([pattern for pattern in scrape["keep-metrics"] if "network" in pattern])
        # ADX-Mon keeps every series of a metric whose name a keep rule matches, and a label rule keeps every metric
        # with that label: the chart keeps by name only.
        self.assertNotIn("keep-metrics-with-label-value", scrape)
        self.assertNotIn("keep-metrics-with-label-value", config)
        # Each metric names its node, which ADX-Mon lifts into the Host column: the
        # kubelet and the collector report the same labels on every node.
        self.assertEqual(config["add-labels"], {"cluster": "example", "host": "$(HOSTNAME)"})
        self.assertIn({"name": "host", "column": "Host"}, config["lift-labels"])
        urls = [target["url"] for target in scrape["static-scrape-target"]]
        # The kubelet is addressed by the node's IP address, which --host-ip sets from status.hostIP: a Pod cannot
        # always resolve the name of its node, for example on an AKS Flex node behind NAT. The name stays the Host.
        for path in ("/metrics/cadvisor", "/metrics/resource", "/metrics"):
            self.assertIn(f"https://$(HOSTIP):10250{path}", urls)
        self.assertFalse([url for url in urls if "$(HOSTNAME)" in url])
        daemonset = self.find(self.render(), "DaemonSet", "cetirun-adx-mon-collector")
        container = daemonset["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("--hostname=$(NODE_NAME)", container["args"])
        self.assertIn("--host-ip=$(HOST_IP)", container["args"])
        fields = {item["name"]: item.get("valueFrom", {}).get("fieldRef", {}).get("fieldPath") for item in container["env"]}
        self.assertEqual((fields["NODE_NAME"], fields["HOST_IP"]), ("spec.nodeName", "status.hostIP"))

    def test_only_the_health_metrics_of_the_cilium_agent_are_kept(self):
        # As the observability page shows: the collector keeps these metrics of a Cilium agent whose Pods have the
        # ADX-Mon annotations of the page, and no other Cilium metric.
        scrape = self.collector_config(self.render())["prometheus-scrape"]
        keep = [re.compile(pattern) for pattern in scrape["keep-metrics"]]
        drop = [re.compile(pattern) for pattern in scrape["drop-metrics"]]

        def collected(name):
            return any(p.search(name) for p in keep) and not any(p.search(name) for p in drop)

        observability = (ROOT / "site/content/en/docs/operations/observability.md").read_text()
        names = re.findall(r"`(cilium_\w+)`", observability)
        self.assertEqual(names, ["cilium_drop_count_total", "cilium_endpoint_state", "cilium_unreachable_nodes",
                                 "cilium_unreachable_health_endpoints", "cilium_controllers_failing"])
        for name in names:
            self.assertTrue(collected(name), name)
        for name in ("cilium_forward_count_total", "cilium_drop_bytes_total", "cilium_bpf_map_ops_total",
                     "cilium_endpoint_regenerations_total", "cilium_policy_l7_total"):
            self.assertFalse(collected(name), name)
        values = next(block for block in re.findall(r"```yaml\n(.*?)```", observability, re.S) if "adx-mon/scrape" in block)
        self.assertEqual(yaml.safe_load(values), {"prometheus": {"enabled": True},
                                                  "podAnnotations": {"adx-mon/scrape": "true", "adx-mon/port": "9962"}})

    def test_roles_read_only_what_collection_needs(self):
        documents = self.render()
        rules = {doc["metadata"]["name"]: doc["rules"] for doc in documents if doc["kind"] in ("ClusterRole", "Role")}
        self.assertEqual(rules["cetirun-adx-mon-collector"], [
            {"apiGroups": [""], "resources": ["pods"], "verbs": ["list", "watch"]},
            {"apiGroups": [""], "resources": ["nodes/metrics"], "verbs": ["get"]},
        ])
        for name, items in rules.items():
            for rule in items:
                self.assertNotIn("secrets", rule["resources"], name)
                self.assertNotIn("configmaps", rule["resources"], name)
                self.assertNotIn("nodes/proxy", rule["resources"], name)
                if name != "cetirun-adx-mon-ingestor":
                    self.assertLessEqual(set(rule["verbs"]), {"get", "list", "watch"}, name)
        self.assertEqual(rules["cetirun-telemetry"][1]["resources"], ["agents", "teams", "agentpolicies", "sandboxes"])

    def test_every_container_drops_privileges(self):
        documents = self.render(*ALERTER)
        self.find(documents, "Deployment", "cetirun-adx-mon-alerter")
        for doc in documents:
            if doc["kind"] not in ("Deployment", "StatefulSet", "DaemonSet"):
                continue
            pod = doc["spec"]["template"]
            self.assertEqual(pod["metadata"]["annotations"]["sidecar.istio.io/inject"], "false", doc["metadata"]["name"])
            for container in pod["spec"]["containers"]:
                security = container["securityContext"]
                self.assertIs(security["allowPrivilegeEscalation"], False)
                self.assertIs(security["readOnlyRootFilesystem"], True)
                self.assertEqual(security["capabilities"], {"drop": ["ALL"]})
                self.assertNotIn("privileged", security)
                for port in container.get("ports", []):
                    self.assertNotIn("hostPort", port)
            self.assertNotIn("hostNetwork", pod["spec"])
            self.assertNotIn("hostPID", pod["spec"])

    def test_collector_mounts_logs_read_only_and_writes_only_its_own_directory(self):
        daemonset = self.find(self.render(), "DaemonSet", "cetirun-adx-mon-collector")
        spec = daemonset["spec"]["template"]["spec"]
        host_paths = {volume["name"]: volume["hostPath"]["path"] for volume in spec["volumes"] if "hostPath" in volume}
        self.assertEqual(host_paths, {"log": "/var/log", "run-log": "/run/log", "machine-id": "/etc/machine-id",
                                      "storage": "/var/lib/cetirun-adx-mon/collector"})
        mounts = {mount["name"]: mount for mount in spec["containers"][0]["volumeMounts"]}
        for name in ("log", "run-log", "machine-id"):
            self.assertIs(mounts[name]["readOnly"], True, name)
        self.assertNotIn("readOnly", mounts["storage"])
        self.assertEqual(spec["tolerations"], [{"operator": "Exists"}])

    def test_the_node_journal_of_the_kubelet_and_containerd_goes_to_the_logs_database(self):
        config = self.collector_config(self.render())
        targets = {target["table"]: target for target in config["host-log"][0]["journal-target"]}
        self.assertEqual(set(targets), {"Kubelet", "Containerd"})
        self.assertEqual(targets["Kubelet"]["matches"], ["_SYSTEMD_UNIT=kubelet.service"])
        self.assertEqual(targets["Containerd"]["matches"], ["_SYSTEMD_UNIT=containerd.service"])
        # Each line stays whole in Body.message. The klog parser would drop a kubelet
        # line's severity; the keyvalue parser would turn a line that is not key=value,
        # such as a stack trace, into empty keys.
        for target in targets.values():
            self.assertNotIn("parsers", target)
            self.assertEqual(target["database"], "CetiRunLogs")
            self.assertEqual(target["journal-fields"], ["_HOSTNAME"])
        documents = self.render("--set", "logs.node.enabled=false")
        self.assertNotIn("journal-target", self.collector_config(documents)["host-log"][0])
        spec = self.find(documents, "DaemonSet", "cetirun-adx-mon-collector")["spec"]["template"]["spec"]
        self.assertEqual({volume["name"] for volume in spec["volumes"]} & {"run-log", "machine-id"}, set())

    def test_images_that_cetirun_does_not_build_stay_pinned(self):
        documents = self.render("--set-string", "global.registry=registry.example.com/team", *ALERTER)
        images = {doc["metadata"]["name"]: doc["spec"]["template"]["spec"]["containers"][0]["image"]
                  for doc in documents if doc["kind"] in ("Deployment", "StatefulSet", "DaemonSet")}
        values = yaml.safe_load((CHART / "values.yaml").read_text())
        for name, component in (("cetirun-adx-mon-collector", "collector"), ("cetirun-adx-mon-ingestor", "ingestor"),
                                ("cetirun-adx-mon-alerter", "alerter"), ("cetirun-kube-state-metrics", "kubeStateMetrics")):
            image = values[component]["image"]
            self.assertRegex(image["digest"], r"^sha256:[0-9a-f]{64}$", component)
            self.assertEqual(images[name], f"{image['repository']}:{image['tag']}@{image['digest']}")
        for component in ("collector", "ingestor", "alerter"):
            self.assertTrue(values[component]["image"]["repository"].startswith("mcr.microsoft.com/aks/ai-runtime/adx-mon/"))
        self.assertTrue(images["cetirun-telemetry"].startswith("registry.example.com/team/cetirun-operator:"))
        self.assertNotIn("image", values)

    def test_alerter_runs_only_with_an_endpoint_and_reads_logs_and_metrics_only(self):
        self.assertFalse([doc for doc in self.render() if "alerter" in doc["metadata"]["name"]])
        documents = self.render(*ALERTER)
        account = self.find(documents, "ServiceAccount", "cetirun-adx-mon-alerter")
        self.assertEqual(account["metadata"]["annotations"]["azure.workload.identity/client-id"],
                         "77777777-7777-7777-7777-777777777777")
        self.assertIs(account["automountServiceAccountToken"], False)
        role = self.find(documents, "ClusterRole", "cetirun-adx-mon-alerter")
        self.assertEqual(role["rules"], [
            {"apiGroups": ["adx-mon.azure.com"], "resources": ["alertrules"], "verbs": ["get", "list"]},
            {"apiGroups": ["adx-mon.azure.com"], "resources": ["alertrules/status"], "verbs": ["update"]},
        ])
        deployment = self.find(documents, "Deployment", "cetirun-adx-mon-alerter")
        self.assertEqual((deployment["spec"]["replicas"], deployment["spec"]["strategy"]["type"]), (1, "Recreate"))
        pod = deployment["spec"]["template"]
        self.assertEqual(pod["metadata"]["labels"]["azure.workload.identity/use"], "true")
        container = pod["spec"]["containers"][0]
        endpoint = "https://example.westus.kusto.windows.net"
        self.assertEqual(container["args"], ["--port=4023", f"--kusto-endpoint=CetiRunLogs={endpoint}",
                                             f"--kusto-endpoint=CetiRunMetrics={endpoint}",
                                             "--alerter-address=https://alerts.example.com", "--region=example"])
        self.assertIn({"name": "AZURE_TOKEN_CREDENTIALS", "value": "WorkloadIdentityCredential"}, container["env"])
        policy = self.find(documents, "NetworkPolicy", "cetirun-adx-mon-alerter")
        self.assertEqual(policy["spec"]["ingress"], [{
            "from": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "cetirun-adx-mon-collector",
                                                      "app.kubernetes.io/instance": "observability"}}}],
            "ports": [{"protocol": "TCP", "port": 4023}],
        }])

    def test_collection_health_rule_is_a_hook_of_this_release(self):
        rule = self.find(self.render(*ALERTER), "AlertRule", "cetirun-collection-health")
        annotations = rule["metadata"]["annotations"]
        self.assertEqual(annotations["helm.sh/hook"], "post-install,post-upgrade")
        self.assertEqual(annotations["helm.sh/hook-delete-policy"], "before-hook-creation")
        self.assertEqual((annotations["meta.helm.sh/release-name"], annotations["meta.helm.sh/release-namespace"]),
                         ("observability", "cetirun-system"))
        spec = rule["spec"]
        self.assertEqual((spec["database"], spec["interval"], spec["destination"]), ("CetiRunMetrics", "5m", "example-team"))
        query = spec["query"]
        self.assertIn('| where Cluster == "example" and Status == "Failed"', query)
        for column in ("Title =", "Severity = 3", "Summary =", "CorrelationId ="):
            self.assertIn(column, query)
        documents = self.render(*ALERTER, "--set", "alerter.rules.collectionHealth.enabled=false")
        names = [doc["metadata"]["name"] for doc in documents if doc["kind"] == "AlertRule"]
        self.assertNotIn("cetirun-collection-health", names)
        self.assertTrue(names)

    def test_rules_are_hooks_of_this_release_that_read_this_cluster(self):
        documents = self.render(*ALERTER, "--set", "alerter.rules.budgetRefusals.enabled=true")
        rules = {doc["metadata"]["name"]: doc for doc in documents if doc["kind"] == "AlertRule"}
        databases = {"cetirun-collection-health": "CetiRunMetrics", "cetirun-gateway-failures": "CetiRunLogs",
                     "cetirun-failed-agents": "CetiRunLogs", "cetirun-full-volumes": "CetiRunMetrics",
                     "cetirun-full-node-file-systems": "CetiRunMetrics", "cetirun-budget-refusals": "CetiRunLogs"}
        self.assertEqual(set(rules), set(databases))
        for name, rule in rules.items():
            metadata = rule["metadata"]
            self.assertEqual(metadata["annotations"]["helm.sh/hook"], "post-install,post-upgrade", name)
            self.assertEqual(metadata["annotations"]["helm.sh/hook-delete-policy"], "before-hook-creation", name)
            # make deploy refuses a retained hook that does not name its release.
            self.assertEqual((metadata["annotations"]["meta.helm.sh/release-name"],
                              metadata["annotations"]["meta.helm.sh/release-namespace"]), ("observability", "cetirun-system"))
            self.assertEqual(metadata["labels"]["app.kubernetes.io/name"], "cetirun-adx-mon-alerter", name)
            spec = rule["spec"]
            self.assertEqual((spec["database"], spec["destination"]), (databases[name], "example-team"), name)
            # Several clusters can share a Kusto cluster: each rule reads its own.
            self.assertIn('Cluster == "example"', spec["query"], name)
            for column in ("| project Title = strcat(", "Severity = ", f'CorrelationId = strcat("{name}/", Cluster'):
                self.assertIn(column, spec["query"], name)

    def test_rules_follow_their_values(self):
        names = lambda documents: {doc["metadata"]["name"] for doc in documents if doc["kind"] == "AlertRule"}
        # The rule on budgets is off by default; the one on failed Agents needs the inventory. The chart's collector
        # keeps the metrics of the rules on volumes and on node file systems.
        stock = {"cetirun-collection-health", "cetirun-gateway-failures", "cetirun-failed-agents", "cetirun-full-volumes",
                 "cetirun-full-node-file-systems"}
        self.assertEqual(names(self.render(*ALERTER)), stock)
        # A metric rule exists only while the collector keeps its metrics: a rule over a dropped metric finds nothing.
        self.assertEqual(names(self.render(*ALERTER, *VOLUME_METRICS)), stock - {"cetirun-full-node-file-systems"})
        self.assertNotIn("cetirun-full-volumes", names(self.render(
            *ALERTER, "--set-json", 'metrics.keep=["^container_fs_(usage_bytes|limit_bytes)$"]')))
        self.assertNotIn("cetirun-full-node-file-systems", names(self.render(
            *ALERTER, "--set-json", 'metrics.drop=["^container_fs_usage_bytes$"]')))
        self.assertNotIn("cetirun-failed-agents", names(self.render(*ALERTER, "--set", "telemetry.enabled=false")))
        for key, name in (("gatewayFailures", "cetirun-gateway-failures"), ("failedAgents", "cetirun-failed-agents"),
                          ("fullVolumes", "cetirun-full-volumes"), ("fullNodeFileSystems", "cetirun-full-node-file-systems")):
            self.assertNotIn(name, names(self.render(*ALERTER, "--set", f"alerter.rules.{key}.enabled=false")))
        # A sample or a record can take alerter.ingestionDelay to arrive: by default, two scrape intervals of 60
        # seconds and 10 minutes.
        defaults = self.render(*ALERTER, "--set", "alerter.rules.budgetRefusals.enabled=true")
        for name in ("cetirun-full-volumes", "cetirun-full-node-file-systems"):
            self.assertIn("Timestamp > _endTime - 720s", self.find(defaults, "AlertRule", name)["spec"]["query"])
        self.assertIn("RecordTime > _endTime - 7800s", self.find(defaults, "AlertRule", "cetirun-failed-agents")["spec"]["query"])
        # The refusals that reached ADX in the two intervals before the run, whatever the time of their call: ADX-Mon
        # gives a run the interval before its start, and a run can start late by less than an interval.
        budget = self.find(defaults, "AlertRule", "cetirun-budget-refusals")["spec"]["query"]
        self.assertIn("let windowStart = _endTime - 2 * (_endTime - _startTime);\n", budget)
        self.assertIn("| where ingestion_time() > windowStart and ingestion_time() <= _endTime\n", budget)
        self.assertNotIn("_endTime - 2m", budget)
        # One alert for each key: an Agent's key by the Agent's UID, another by its hash, as a key can have no alias.
        self.assertIn('by Cluster, AgentUid, KeyHash = iff(isempty(AgentUid), KeyHash, "")\n', budget)
        self.assertIn('CorrelationId = strcat("cetirun-budget-refusals/", Cluster, "/", iff(isempty(AgentUid), KeyHash, AgentUid))',
                      budget)
        # Each attempt of a call that LiteLLM sent on writes a line: a call counts once, with the outcome of its last
        # attempt, in the window of that attempt. Its lines share the Gateway's ID of the request, which a client
        # cannot choose, and LiteLLM's call ID, which tells apart the calls for one request. A line without the
        # Gateway's ID counts on its own. While GatewayRequests() has no such column yet, the rule runs, and tells
        # the calls apart by LiteLLM's call ID.
        failures = self.find(defaults, "AlertRule", "cetirun-gateway-failures")["spec"]["query"]
        self.assertIn('let gatewayIds = toscalar(GatewayRequests() | getschema | where ColumnName == "GatewayRequestId" '
                      "| count) > 0;\n", failures)
        self.assertIn('| extend Code = toint(ErrorCode), Request = column_ifexists("GatewayRequestId", "")\n', failures)
        self.assertIn("| summarize arg_max(Timestamp, Status, ErrorClass, ErrorCode) by Cluster, Call = case(isnotempty(Request),\n"
                      '    strcat(Request, "/", CallId), gatewayIds, tostring(new_guid()), coalesce(CallId, RequestId))\n'
                      "| where Timestamp between ((end - 15m) .. end)\n", failures)
        documents = self.render(*ALERTER, "--set", "alerter.rules.gatewayFailures.failedShare=0.4",
                                "--set", "alerter.rules.gatewayFailures.minimumCalls=50",
                                "--set", "alerter.rules.fullVolumes.usedShare=0.8",
                                "--set", "alerter.rules.fullNodeFileSystems.usedShare=0.75",
                                "--set-string", "alerter.rules.fullNodeFileSystems.interval=1m",
                                "--set-string", "telemetry.snapshotInterval=1h30m",
                                "--set", "metrics.scrapeInterval=1200",
                                "--set-string", "alerter.ingestionDelay=5m")
        query = lambda name: self.find(documents, "AlertRule", name)["spec"]["query"]
        self.assertIn("| where Calls >= 50 and Failed > 0.4 * Calls", query("cetirun-gateway-failures"))
        self.assertIn("Available < (1 - 0.8) * Capacity", query("cetirun-full-volumes"))
        self.assertIn("Used > 0.75 * Size", query("cetirun-full-node-file-systems"))
        self.assertEqual(self.find(documents, "AlertRule", "cetirun-full-node-file-systems")["spec"]["interval"], "1m")
        # Two scrape intervals of 20 minutes and 5 minutes.
        for name in ("cetirun-full-volumes", "cetirun-full-node-file-systems"):
            self.assertIn("Timestamp > _endTime - 2700s", query(name))
        # Two snapshot intervals and the delay: the telemetry program writes each Agent again at every snapshot.
        self.assertIn("RecordTime > _endTime - 11100s", query("cetirun-failed-agents"))
        # Refusals by the AI Gateway itself are not failures of the service: a budget, a request limit, or a status
        # from 400 to 499 without a provider, as LiteLLM tells an expected client error, but not a 429 without a limit.
        # A failure without a status counts only with a key. A 5xx of the AI Gateway itself, such as a database
        # outage, counts.
        self.assertIn('| where not(Status == "failure" and (isnotempty(BudgetEntityType) or isnotempty(RateLimitType)\n'
                      '    or (isempty(ErrorProvider) and iff(isnull(Code), isempty(KeyHash), '
                      'Code between (400 .. 499) and Code != 429))))', query("cetirun-gateway-failures"))

    def test_metric_tables_that_rules_read_may_not_exist_yet(self):
        # The cluster template creates no table for these metrics; a missing table would fail the query on every
        # run, and the alerter would send its query errors instead.
        documents = self.render(*ALERTER)
        for rule in (doc for doc in documents if doc["kind"] == "AlertRule" and doc["spec"]["database"] == "CetiRunMetrics"):
            query = re.sub(r'"[^"]*"', '""', rule["spec"]["query"])
            for table in set(re.findall(r"\b((?:Kubelet|Container|Litellm|Kube)[A-Z]\w*)\b", query)):
                self.assertEqual(query.count(table), query.count(f"union isfuzzy=true none, {table}"), table)

    def test_rule_values_are_checked(self):
        cases = [
            (["--set-string", "alerter.rules.gatewayFailures.interval=10s"],
             "alerter.rules.gatewayFailures.interval must be at least 30s"),
            (["--set-string", "alerter.rules.fullVolumes.interval=5"],
             "alerter.rules.fullVolumes.interval must be a Go duration"),
            (["--set", "alerter.rules.gatewayFailures.failedShare=1"],
             "alerter.rules.gatewayFailures.failedShare must be a share between 0 and 1"),
            (["--set", "alerter.rules.fullVolumes.usedShare=0"], "alerter.rules.fullVolumes.usedShare must be a share"),
            (["--set", "alerter.rules.fullNodeFileSystems.usedShare=1.5"],
             "alerter.rules.fullNodeFileSystems.usedShare must be a share"),
            (["--set-string", "alerter.rules.fullVolumes.usedShare=most"], "alerter.rules.fullVolumes.usedShare must be a share"),
            (["--set", "alerter.rules.gatewayFailures.minimumCalls=0"],
             "alerter.rules.gatewayFailures.minimumCalls must be a whole number"),
            (["--set", "alerter.rules.gatewayFailure.enabled=true"], "alerter.rules.gatewayFailure is not a rule of the chart"),
            (["--set-string", "telemetry.snapshotInterval=1.5h"], "telemetry.snapshotInterval must be a Go duration"),
            (["--set-string", "alerter.ingestionDelay=10"], "alerter.ingestionDelay must be a Go duration"),
        ]
        for extra, message in cases:
            result = subprocess.run(["helm", "template", "observability", str(CHART), *BASE, *ALERTER, *extra],
                                    env=OFFLINE, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0, extra)
            self.assertIn(message, result.stderr, extra)
        # A rule that is off needs no valid interval, and the chart's other values stay as they were without an alerter.
        self.find(self.render(*ALERTER, "--set", "alerter.rules.budgetRefusals.enabled=false",
                              "--set-string", "alerter.rules.budgetRefusals.interval=1s"), "AlertRule", "cetirun-full-volumes")
        self.render("--set-string", "telemetry.snapshotInterval=1.5h")

    def test_collection_health_interval_is_at_least_30_seconds(self):
        # The AlertRule resource of ADX-Mon refuses a shorter interval; as a hook,
        # the rule would fail the release after its other changes.
        for interval in ("30s", "1m", "5m", "1h", "030s", "20s10s"):
            rule = self.find(self.render(*ALERTER, "--set-string", f"alerter.rules.collectionHealth.interval={interval}"),
                             "AlertRule", "cetirun-collection-health")
            self.assertEqual(rule["spec"]["interval"], interval)
        for interval in ("10s", "29s", "0m", "5", "5ms", ""):
            result = subprocess.run(["helm", "template", "observability", str(CHART), *BASE, *ALERTER,
                                     "--set-string", f"alerter.rules.collectionHealth.interval={interval}"],
                                    env=OFFLINE, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0, interval)
            self.assertIn("alerter.rules.collectionHealth.interval must", result.stderr, interval)

    def test_ingestor_writes_three_databases_with_its_workload_identity(self):
        documents = self.render()
        statefulset = self.find(documents, "StatefulSet", "cetirun-adx-mon-ingestor")
        pod = statefulset["spec"]["template"]
        self.assertEqual(pod["metadata"]["labels"]["azure.workload.identity/use"], "true")
        self.assertEqual(pod["metadata"]["labels"]["app"], "ingestor")
        args = pod["spec"]["containers"][0]["args"]
        endpoint = "https://example.westus.kusto.windows.net"
        self.assertIn(f"--metrics-kusto-endpoints=CetiRunMetrics={endpoint}", args)
        self.assertIn(f"--logs-kusto-endpoints=CetiRunLogs={endpoint}", args)
        self.assertIn(f"--logs-kusto-endpoints=CetiRunAgents={endpoint}", args)
        account = self.find(documents, "ServiceAccount", "cetirun-adx-mon-ingestor")
        self.assertEqual(account["metadata"]["annotations"]["azure.workload.identity/client-id"], "66666666-6666-6666-6666-666666666666")
        secret = self.find(documents, "Secret", "cetirun-adx-mon-ingestor-tls")
        self.assertEqual(set(secret["data"]), {"tls.crt", "tls.key", "ca.crt"})

    def test_crds_are_the_upstream_definitions(self):
        documents = self.render()
        names = sorted(doc["metadata"]["name"] for doc in documents if doc["kind"] == "CustomResourceDefinition")
        self.assertEqual(names, ["alertrules.adx-mon.azure.com", "functions.adx-mon.azure.com",
                                 "managementcommands.adx-mon.azure.com", "summaryrules.adx-mon.azure.com"])
        # The chart's check of alerter.rules.collectionHealth.interval follows this rule.
        crd = self.find(documents, "CustomResourceDefinition", "alertrules.adx-mon.azure.com")
        spec = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]
        self.assertIn("interval", spec["required"])
        self.assertEqual([rule["rule"] for rule in spec["properties"]["interval"]["x-kubernetes-validations"]],
                         ["self != '' && duration(self) >= duration('30s')"])


if __name__ == "__main__":
    unittest.main()
