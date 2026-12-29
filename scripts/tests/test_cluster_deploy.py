# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Tests for cluster version preflight, Container Insights agent settings, and the monitoring of the template.

deploy.sh runs against stand-ins for az and kubectl that log their arguments.
The settings are created on a cluster that has none; settings a cluster
already has are checked and never replaced, since replacing them would drop
the cluster's own collection settings. The compiled template turns Container
Insights and managed Prometheus off, and creates Azure Data Explorer for the
ADX-Mon collection by default. Its Kusto scripts create every table that a
query reads, and the audit events, the alerter identity and the Portal's usage
identity are optional.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
CLUSTER_TEMPLATE = ROOT / "infra/cluster/main.bicep"
DEPLOY = ROOT / "infra" / "cluster" / "deploy.sh"
SETTINGS_FILE = ROOT / "infra" / "cluster" / "container-azm-ms-agentconfig.yaml"
VALIDATOR = ROOT / "scripts" / "validate-cluster-kubernetes.py"

FAKE_BICEP = """#!/usr/bin/env sh
echo "bicep $*" >> "$CALLS_LOG"
[ "$FAKE_BICEP_FAIL" = "1" ] && exit 1
if [ "$1" = "build" ]; then
  cat "$FAKE_TEMPLATE"
else
  cat "$FAKE_BUNDLE"
fi
"""

FAKE_AZ = """#!/usr/bin/env sh
echo "az $*" >> "$CALLS_LOG"
case "$1 $2" in
  "aks update")
    if [ "$3" = "--help" ]; then
      [ "$FAKE_GATEWAY_UNSUPPORTED" = "1" ] && exit 1
      echo --enable-gateway-api
    fi
    if [ "$REPLACE_PARAMETERS" = "1" ]; then
      echo '{"parameters":{"kubernetesVersion":{"value":"1.34"}}}' > "$PARAM_FILE"
    fi ;;
  "account show")
    if [ "$FAKE_WRONG_TENANT" = "1" ]; then
      echo '{"id":"11111111-1111-1111-1111-111111111111","tenantId":"wrong"}'
    else
      echo '{"id":"11111111-1111-1111-1111-111111111111","tenantId":"22222222-2222-2222-2222-222222222222"}'
    fi ;;
  "aks get-credentials")
    touch "$KUBECONFIG"
    python3 -c 'import os, stat; assert stat.S_IMODE(os.stat(os.environ["KUBECONFIG"]).st_mode) == 0o600'
    [ "$FAKE_CREDENTIAL_FAILURE" = "1" ] && exit 1 ;;
  "feature show")
    if [ "$FAKE_FEATURE_PENDING" = "1" ]; then echo Registering; exit 0; fi
    if [ "$FAKE_REGISTER_FEATURE" = "1" ] && [ ! -f "$FEATURE_REGISTERED" ]; then echo NotRegistered; else echo Registered; fi ;;
  "feature register") touch "$FEATURE_REGISTERED" ;;
  "provider show")
    if [ "$FAKE_PROVIDER_PENDING" = "1" ]; then echo Registering; else echo Registered; fi ;;
  "group show") echo westus3 ;;
  "deployment group")
    if [ "$3" = "show" ]; then
      echo example-cluster
    else
      python3 -c '
import json, os, pathlib, stat, sys
args = sys.argv
template_path = pathlib.Path(args[args.index("--template-file") + 1])
params_arg = args[args.index("--parameters") + 1]
assert params_arg.startswith("@"), "Azure CLI JSON parameter files must use @path"
params_path = pathlib.Path(params_arg[1:])
template = json.loads(template_path.read_text())
params = json.loads(params_path.read_text())
version = params["parameters"].get("kubernetesVersion", {}).get("value", template["parameters"]["kubernetesVersion"]["defaultValue"])
assert stat.S_IMODE(template_path.parent.stat().st_mode) == 0o700
assert stat.S_IMODE(template_path.stat().st_mode) == 0o600
assert stat.S_IMODE(params_path.stat().st_mode) == 0o600
with open(os.environ["CALLS_LOG"], "a") as log:
    print("snapshot-version", version, file=log)
' "$@" || exit 1
      echo '{}'
    fi ;;
  "aks show")
    case "$*" in
      *oidcIssuerProfile*) echo https://issuer.example.invalid/ ;;
      *) echo '{"id":"/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/example-rg/providers/Microsoft.ContainerService/managedClusters/example-cluster","fqdn":"cluster.example.invalid"}' ;;
    esac ;;
esac
exit 0
"""

FAKE_KUBECTL = """#!/usr/bin/env sh
echo "kubectl $*" >> "$CALLS_LOG"
if [ "$1 $2" = "config view" ]; then
  if [ "$FAKE_WRONG_CLUSTER" = "1" ]; then
    echo '{"clusters":[{"cluster":{"server":"https://wrong.example.invalid"}}]}'
  else
    echo '{"clusters":[{"cluster":{"server":"https://cluster.example.invalid"}}]}'
  fi
fi
if [ "$1 $2" = "get configmap" ]; then
  [ -n "$FAKE_KUBECTL_FAIL" ] && exit 1
  case "$*" in
    *--ignore-not-found*)
      [ -f "$FAKE_SETTINGS" ] && echo configmap/container-azm-ms-agentconfig
      exit 0 ;;
    *jsonpath*)
      cat "$FAKE_SETTINGS"
      exit 0 ;;
  esac
fi
exit 0
"""


def shipped_log_settings():
    """The log-data-collection-settings text of the shipped settings file."""
    lines = SETTINGS_FILE.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("  log-data-collection-settings:"))
    block = []
    for line in lines[start + 1:]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line[4:])
    return "\n".join(block) + "\n"


class ClusterDeployTests(unittest.TestCase):
    def run_deploy(self, existing_settings=None, kubectl_fails=False, *,
                   parameters=None, default_version="1.37", bicep_fails=False,
                   json_parameters=False, replace_parameters=False, extra_env=None):
        with tempfile.TemporaryDirectory() as directory:
            temp = pathlib.Path(directory)
            for name, body in (("az", FAKE_AZ), ("kubectl", FAKE_KUBECTL), ("bicep", FAKE_BICEP),
                               ("sleep", "#!/usr/bin/env sh\nexec /usr/bin/sleep 1\n")):
                stub = temp / name
                stub.write_text(body, encoding="utf-8")
                stub.chmod(0o755)
            calls = temp / "calls.log"
            calls.write_text("", encoding="utf-8")
            template = json.dumps({"parameters": {"kubernetesVersion": {"defaultValue": default_version}}})
            parameter_text = json.dumps({"parameters": parameters or {}})
            (temp / "template.json").write_text(template, encoding="utf-8")
            (temp / "bundle.json").write_text(json.dumps({
                "templateJson": template, "parametersJson": parameter_text,
            }), encoding="utf-8")
            parameter_file = temp / ("example.json" if json_parameters else "example.bicepparam")
            parameter_file.write_text(parameter_text, encoding="utf-8")
            environment = {
                **os.environ,
                "PATH": f"{temp}{os.pathsep}{os.environ['PATH']}",
                "CALLS_LOG": str(calls),
                "FAKE_SETTINGS": str(temp / "settings.toml"),
                "RESOURCE_GROUP": "example-rg",
                "AZURE_SUBSCRIPTION_ID": "11111111-1111-1111-1111-111111111111",
                "AZURE_TENANT_ID": "22222222-2222-2222-2222-222222222222",
                "KUBECONFIG": str(temp / "kubeconfig"),
                "FEATURE_REGISTERED": str(temp / "feature-registered"),
                "LOCATION": "westus3",
                "PARAM_FILE": str(parameter_file),
                "FAKE_TEMPLATE": str(temp / "template.json"),
                "FAKE_BUNDLE": str(temp / "bundle.json"),
                "FAKE_BICEP_FAIL": "1" if bicep_fails else "0",
                "FAKE_KUBECTL_FAIL": "1" if kubectl_fails else "",
                "REPLACE_PARAMETERS": "1" if replace_parameters else "0",
                "TMPDIR": str(temp),
            }
            environment.update(extra_env or {})
            if existing_settings is not None:
                (temp / "settings.toml").write_text(existing_settings, encoding="utf-8")
            result = subprocess.run(["bash", str(DEPLOY)], capture_output=True, text=True, env=environment,
                                    check=False)
            self.assertFalse(list(temp.glob("tmp.*")), "Deployment snapshots must be removed on exit")
            if replace_parameters:
                self.assertEqual(json.loads(parameter_file.read_text())["parameters"]["kubernetesVersion"]["value"], "1.34")
            return result, calls.read_text(encoding="utf-8").splitlines()

    def assert_preflight_blocked(self, result, calls):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("stable Kubernetes 1.37 or newer", result.stderr)
        self.assertFalse([c for c in calls if c.startswith(("az ", "kubectl "))], calls)

    def test_default_is_checked_before_any_azure_call(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("preflight passed: 1.37", result.stdout)
        self.assertTrue(calls[0].startswith("bicep build-params "), calls)
        self.assertIn(f"--bicep-file {CLUSTER_TEMPLATE}", calls[0])
        self.assertIn("--no-restore", calls[0])
        self.assertIn("--stdout", calls[0])

    def test_every_resource_call_has_explicit_subscription(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        for call in calls:
            if call.startswith("az ") and "--help" not in call:
                self.assertIn("--subscription 11111111-1111-1111-1111-111111111111", call)
        credentials = next(c for c in calls if c.startswith("az aks get-credentials"))
        self.assertIn("--file ", credentials)
        self.assertNotIn("az account set", "\n".join(calls))
        self.assertNotIn("az extension add", "\n".join(calls))

    def test_wrong_tenant_stops_before_cloud_writes(self):
        result, calls = self.run_deploy(extra_env={"FAKE_WRONG_TENANT": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("subscription/tenant", result.stderr)
        self.assertEqual([c for c in calls if c.startswith("az ")],
                         ["az account show --subscription 11111111-1111-1111-1111-111111111111 -o json"])

    def test_wrong_cluster_stops_before_kubernetes_writes(self):
        result, calls = self.run_deploy(extra_env={"FAKE_WRONG_CLUSTER": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("explicit AKS target", result.stderr)
        self.assert_no_settings_written(calls)

    def test_unsupported_cli_stops_without_installing_extensions(self):
        result, calls = self.run_deploy(extra_env={"FAKE_GATEWAY_UNSUPPORTED": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pinned Azure CLI", result.stderr)
        self.assertFalse(any(c.startswith("az group create") for c in calls))
        self.assertFalse(any(c.startswith("az extension add") for c in calls))

    def test_unsafe_kubeconfig_paths_stop_before_azure_calls(self):
        for path in ("relative", "/tmp/one:/tmp/two", str(pathlib.Path.home() / ".kube/config")):
            with self.subTest(path=path):
                result, calls = self.run_deploy(extra_env={"KUBECONFIG": path})
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(c.startswith(("az ", "kubectl ")) for c in calls))

    def test_feature_and_provider_registration_precede_deployment(self):
        result, calls = self.run_deploy(extra_env={"FAKE_REGISTER_FEATURE": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        feature = next(i for i, c in enumerate(calls) if c.startswith("az feature register"))
        provider = next(i for i, c in enumerate(calls) if c.startswith("az provider register"))
        ready = next(i for i, c in enumerate(calls) if c.startswith("az provider show"))
        create = next(i for i, c in enumerate(calls) if c.startswith("az group create"))
        self.assertLess(feature, provider)
        self.assertLess(provider, ready)
        self.assertLess(ready, create)

    def test_previously_registered_feature_still_propagates_provider(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith("az feature register") for c in calls))
        self.assertTrue(any(c.startswith("az provider register") for c in calls))
        self.assertTrue(any(c.startswith("az provider show") for c in calls))

    def test_failed_credential_command_leaves_private_permissions(self):
        result, calls = self.run_deploy(extra_env={"FAKE_CREDENTIAL_FAILURE": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("AssertionError", result.stderr)
        self.assert_no_settings_written(calls)

    def test_registration_timeouts_stop_before_resource_group_writes(self):
        for variable in ("FAKE_FEATURE_PENDING", "FAKE_PROVIDER_PENDING"):
            with self.subTest(variable=variable):
                result, calls = self.run_deploy(extra_env={variable: "1", "GATEWAY_REGISTRATION_TIMEOUT": "1"})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("registration is still pending", result.stderr)
                self.assertFalse(any(c.startswith("az group create") for c in calls))

    def test_hardlink_to_default_kubeconfig_is_rejected_without_modifying_it(self):
        # Exercise the actual local guard with synthetic files. Do not inspect
        # or link the developer's real kubeconfig or change their HOME.
        guard = DEPLOY.read_text().split("<<'PYCONFIG'\n", 1)[1].split("\nPYCONFIG", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            default = root / ".kube/config"
            default.parent.mkdir()
            default.write_text("synthetic-default")
            alias = root / "private-config"
            os.link(default, alias)
            script = "from pathlib import Path\nPath.home = classmethod(lambda cls: Path(" + repr(directory) + "))\n" + guard
            result = subprocess.run([sys.executable, "-c", script],
                                    env={**os.environ, "KUBECONFIG": str(alias)}, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("outside the default kubeconfig", result.stderr)
            self.assertEqual(default.read_text(), "synthetic-default")

    def test_an_outdated_template_default_also_stops_before_writes(self):
        self.assert_preflight_blocked(*self.run_deploy(default_version="1.34"))

    def test_old_prerelease_and_unresolved_overrides_stop_before_writes(self):
        versions = ("1.34", "1.34.12", "1.36.99", "1.9.9", "1.37.0-alpha.1",
                    "1.38.0-rc.1", "", "latest", "v1.37.0", "1.37.0+build", "1.037",
                    "[parameters('version')]", "private-version-sentinel", None, 137, {})
        for use_json in (False, True):
            for version in versions:
                with self.subTest(version=version, json_parameters=use_json):
                    result, calls = self.run_deploy(parameters={"kubernetesVersion": {"value": version}},
                                                   json_parameters=use_json)
                    self.assert_preflight_blocked(result, calls)
                    self.assertNotIn("private-version-sentinel", result.stdout + result.stderr)

    def test_stable_minimum_patch_and_newer_overrides_are_accepted(self):
        for use_json in (False, True):
            for version in ("1.37", "1.37.0", "1.37.12", "1.38", "1.100.0", "2.0.0"):
                with self.subTest(version=version, json_parameters=use_json):
                    result, calls = self.run_deploy(parameters={"kubernetesVersion": {"value": version}},
                                                   json_parameters=use_json)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"preflight passed: {version}", result.stdout)
                    self.assertTrue(any(c.startswith("az deployment group create") for c in calls), calls)

    def test_compiler_failure_stops_before_writes(self):
        self.assert_preflight_blocked(*self.run_deploy(bicep_fails=True))

    def test_flex_requires_a_patch_and_defers_mesh_setup_until_the_cni_is_ready(self):
        params = {"aksFlex": {"value": True}}
        result, calls = self.run_deploy(parameters=params)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exact Kubernetes patch", result.stderr)
        self.assertFalse(any(c.startswith(("az ", "kubectl ")) for c in calls))

        params["kubernetesVersion"] = {"value": "1.37.3"}
        result, calls = self.run_deploy(parameters=params, replace_parameters=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("snapshot-version 1.37.3", calls)
        self.assertTrue(any(c.startswith("kubectl create -f") for c in calls))
        self.assertFalse(any("--enable-gateway-api" in c or "aks-istio" in c for c in calls))

    def test_reference_cannot_silently_select_the_default(self):
        self.assert_preflight_blocked(*self.run_deploy(parameters={"kubernetesVersion": {"reference": {}}}))

    def test_malformed_json_parameters_stop_before_writes(self):
        self.assert_preflight_blocked(*self.run_deploy(parameters=["unexpected"], json_parameters=True))

    def test_deployment_uses_validated_snapshot_after_source_is_replaced(self):
        for use_json in (False, True):
            with self.subTest(json_parameters=use_json):
                result, calls = self.run_deploy(parameters={"kubernetesVersion": {"value": "1.38.1"}},
                                               json_parameters=use_json, replace_parameters=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([c for c in calls if c.startswith("snapshot-version")],
                                 ["snapshot-version 1.38.1", "snapshot-version 1.38.1"])

    def assert_no_settings_written(self, calls):
        self.assertFalse([c for c in calls if c.startswith(("kubectl create", "kubectl apply", "kubectl patch",
                                                           "kubectl replace", "kubectl edit"))], calls)

    def test_a_cluster_without_settings_gets_them_before_anything_else(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        created = [i for i, c in enumerate(calls) if c == f"kubectl create -f {SETTINGS_FILE}"]
        self.assertEqual(len(created), 1, calls)
        gateway_api = [i for i, c in enumerate(calls) if c.startswith("az aks update") and "--help" not in c]
        self.assertTrue(gateway_api and created[0] < gateway_api[0], calls)

    def test_the_shipped_settings_pass_the_check(self):
        result, calls = self.run_deploy(existing_settings=shipped_log_settings())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_settings_written(calls)
        self.assertIn("left unchanged", result.stdout)
        self.assertNotIn("multiline", result.stderr)

    def test_existing_settings_that_turn_collection_off_are_left_unchanged(self):
        settings = textwrap.dedent("""\
            [log_collection_settings]
               [log_collection_settings.stdout]
                  enabled = true
                  exclude_namespaces = ["kube-system", "team-a"]
               [log_collection_settings.env_var]
                  enabled=false # set by the cluster's owner
            """)
        result, calls = self.run_deploy(existing_settings=settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_settings_written(calls)
        self.assertIn("multiline", result.stderr)
        self.assertTrue([c for c in calls if c.startswith("az aks update") and "--help" not in c], calls)

    def test_existing_settings_that_keep_collection_on_stop_the_script(self):
        cases = {
            "collection on": "[log_collection_settings.env_var]\n   enabled = true\n",
            "no env_var section": "[log_collection_settings.stdout]\n   exclude_namespaces = [\"team-a\"]\n",
            "off in another section": "[log_collection_settings.stdout]\n   enabled = false\n",
            "no log settings": "",
        }
        for name, settings in cases.items():
            with self.subTest(name):
                result, calls = self.run_deploy(existing_settings=settings)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("left unchanged", result.stderr)
                self.assert_no_settings_written(calls)
                self.assertFalse([c for c in calls if c.startswith("az aks update") and "--help" not in c], calls)

    def test_settings_that_cannot_be_read_stop_the_script(self):
        result, calls = self.run_deploy(kubectl_fails=True)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assert_no_settings_written(calls)
        self.assertFalse([c for c in calls if c.startswith("az aks update") and "--help" not in c], calls)


def cluster_parameters(directory):
    return textwrap.dedent(f"""\
        using '{os.path.relpath(CLUSTER_TEMPLATE, directory)}'
        param resourceGroupName = 'example-rg'
        param location = 'westus3'
        param clusterName = 'example-cluster'
        param dnsPrefix = 'example-cluster'
        param nodeResourceGroup = 'example-rg-nodes'
        """)


@unittest.skipUnless(shutil.which("bicep"), "Bicep CLI is required for compilation regression tests")
class CompiledVersionTests(unittest.TestCase):
    def test_real_template_default_and_computed_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = pathlib.Path(directory)
            params = temp / "example.bicepparam"
            required = cluster_parameters(temp)
            for extra, expected in (
                ("", "1.37"),
                ("var selected = '1.34.12'\nparam kubernetesVersion = selected\n", None),
                ("param kubernetesVersion = '1.38.1'\n", "1.38.1"),
            ):
                with self.subTest(extra=extra):
                    params.write_text(required + extra, encoding="utf-8")
                    result = subprocess.run(
                        [sys.executable, "-B", str(VALIDATOR), "--template", str(CLUSTER_TEMPLATE),
                         "--parameters", str(params)], capture_output=True, text=True, check=False,
                    )
                    if expected is None:
                        self.assertEqual(result.returncode, 1, result.stdout)
                        self.assertIn("stable Kubernetes 1.37 or newer", result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn(f"preflight passed: {expected}", result.stdout)
            self.assertEqual(list(temp.iterdir()), [params], "Compilation must not leave generated files")


def template_resources(node):
    """The resources of a compiled template, which lists them or maps them by symbolic name."""
    items = node.get("resources", [])
    return list(items.values() if isinstance(items, dict) else items)


@unittest.skipUnless(shutil.which("bicep"), "Bicep CLI is required for compilation regression tests")
class CompiledMonitoringTests(unittest.TestCase):
    def cluster_properties(self, extra=""):
        with tempfile.TemporaryDirectory() as directory:
            params = pathlib.Path(directory) / "cluster.bicepparam"
            params.write_text(cluster_parameters(directory) + "param adxMode = 'none'\n" + extra, encoding="utf-8")
            subprocess.run(["bicep", "snapshot", str(params), "--mode", "overwrite", "--resource-group", "example-rg"],
                           check=True, text=True)
            snapshot = json.loads(params.with_suffix(".snapshot.json").read_text())
        self.assertFalse(snapshot["diagnostics"])
        return next(item["properties"] for item in snapshot["predictedResources"]
                    if item["type"] == "Microsoft.ContainerService/managedClusters")

    def test_default_cluster_separates_system_nodes_from_two_kata_nodes(self):
        cluster = self.cluster_properties()
        self.assertEqual(cluster["networkProfile"]["networkPluginMode"], "overlay")
        self.assertEqual(cluster["networkProfile"]["networkDataplane"], "cilium")
        self.assertEqual(cluster["serviceMeshProfile"]["mode"], "Istio")
        self.assertEqual(cluster["autoUpgradeProfile"]["upgradeChannel"], "patch")
        pools = {pool["name"]: pool for pool in cluster["agentPoolProfiles"]}
        self.assertEqual(set(pools), {"system", "agent"})
        for pool in pools.values():
            self.assertEqual(pool["localDNSProfile"], {"mode": "Disabled"})
            self.assertEqual(pool["count"], 2)
            self.assertEqual(pool["minCount"], 2)
        system, agent = pools["system"], pools["agent"]
        self.assertEqual(system["mode"], "System")
        self.assertEqual(system["vmSize"], "Standard_D4as_v5")
        self.assertEqual(system["nodeTaints"], ["CriticalAddonsOnly=true:NoSchedule"])
        self.assertNotIn("workloadRuntime", system)
        self.assertEqual(agent["mode"], "User")
        self.assertEqual(agent["vmSize"], "Standard_D8as_v5")
        self.assertEqual(agent["nodeTaints"], [])
        self.assertEqual(agent["workloadRuntime"], "KataVmIsolation")

    def test_optional_kata_pool_can_start_empty_or_with_nodes(self):
        for settings, minimum, maximum in (
            ("param agent2NodePoolMaxCount = 2\n", 0, 2),
            ("param agent2NodePoolMinCount = 3\n", 3, 10),
        ):
            with self.subTest(settings=settings):
                cluster = self.cluster_properties(settings)
                pools = {pool["name"]: pool for pool in cluster["agentPoolProfiles"]}
                self.assertEqual(set(pools), {"system", "agent", "agent2"})
                extra = pools["agent2"]
                self.assertEqual(extra["localDNSProfile"], {"mode": "Disabled"})
                self.assertEqual(extra["workloadRuntime"], "KataVmIsolation")
                self.assertEqual(extra["count"], minimum)
                self.assertEqual(extra["minCount"], minimum)
                self.assertEqual(extra["maxCount"], maximum)

    def test_flex_cluster_reserves_public_gateways_and_defers_the_cni_and_mesh(self):
        cluster = self.cluster_properties("param aksFlex = true\nparam kubernetesVersion = '1.37.3'\n")
        network = cluster["networkProfile"]
        self.assertEqual(network["networkPlugin"], "none")
        self.assertFalse({"networkPluginMode", "networkDataplane", "networkPolicy"} & network.keys())
        self.assertEqual(cluster["serviceMeshProfile"]["mode"], "Disabled")
        self.assertEqual(cluster["autoUpgradeProfile"], {"upgradeChannel": "none", "nodeOSUpgradeChannel": "None"})
        pools = {pool["name"]: pool for pool in cluster["agentPoolProfiles"]}
        self.assertEqual(set(pools), {"system", "extgw1"})
        for pool in pools.values():
            self.assertEqual(pool["localDNSProfile"]["mode"], "Disabled")
            self.assertNotIn("workloadRuntime", pool)
        self.assertEqual(pools["system"]["nodeTaints"], [])
        gateway = pools["extgw1"]
        self.assertEqual(pools["system"]["vmSize"], "Standard_D8s_v6")
        self.assertEqual(gateway["vmSize"], "Standard_D4ds_v6")
        self.assertTrue(gateway["enableNodePublicIP"])
        self.assertGreaterEqual(gateway["count"], 2)
        self.assertEqual(gateway["nodeLabels"]["net.unbounded-cloud.io/gateway"], "aks-public")
        self.assertIn({"protocol": "UDP", "portStart": 51820, "portEnd": 51899},
                      gateway["networkProfile"]["allowedHostPorts"])

    def test_azure_monitor_is_off_and_azure_data_explorer_is_the_default(self):
        compiled = subprocess.run(["bicep", "build", str(CLUSTER_TEMPLATE), "--stdout", "--no-restore"],
                                  capture_output=True, text=True, check=True)
        template = json.loads(compiled.stdout)
        self.assertEqual(template["parameters"]["adxMode"]["defaultValue"], "create")
        for name in ("enableContainerInsights", "enablePrometheusMetrics", "logAnalyticsWorkspaceId"):
            self.assertNotIn(name, template["parameters"])

        def resources(node):
            items = node.get("resources", [])
            for resource in items.values() if isinstance(items, dict) else items:
                yield resource
                yield from resources(resource.get("properties", {}).get("template", {}))

        everything = list(resources(template))
        monitoring = [resource["type"] for resource in everything if resource["type"].split("/")[0].lower()
                      in ("microsoft.operationalinsights", "microsoft.monitor", "microsoft.insights")]
        # The only one is the diagnostic setting of the audit events, in a module that runs only with adxAuditLogs.
        self.assertEqual(monitoring, ["Microsoft.Insights/diagnosticSettings"], "No workspace or data collection rule")
        audit = next(resource for resource in template_resources(template)
                     if resource["type"] == "Microsoft.Resources/deployments" and resource["name"] == "deploy-aks-audit")
        self.assertIn("parameters('adxAuditLogs')", audit["condition"])
        self.assertEqual([item["type"] for item in resources(audit["properties"]["template"])
                          if item["type"].startswith("Microsoft.Insights/")], ["Microsoft.Insights/diagnosticSettings"])
        self.assertIs(template["parameters"]["adxAuditLogs"]["defaultValue"], False)
        clusters = [resource for resource in everything if resource["type"] == "Microsoft.ContainerService/managedClusters"
                    and not resource.get("existing")]
        self.assertEqual(len(clusters), 1)
        # Off explicitly, so that a deployment over a cluster from an earlier template turns them off.
        self.assertIs(clusters[0]["properties"]["addonProfiles"]["omsagent"]["enabled"], False)
        self.assertIs(clusters[0]["properties"]["azureMonitorProfile"]["metrics"]["enabled"], False)


ADX_SCRIPTS = ROOT / "infra" / "cluster" / "modules" / "adx"
LOG_COLUMNS = ("Timestamp:datetime, ObservedTimestamp:datetime, TraceId:string, SpanId:string, SeverityText:string, "
               "SeverityNumber:int, Body:dynamic, Resource:dynamic, Attributes:dynamic, Cluster:string, Container:string, "
               "Namespace:string, Pod:string")
METRIC_COLUMNS = ("Timestamp:datetime, SeriesId:long, Labels:dynamic, Value:real, Container:string, Namespace:string, "
                  "Pod:string, Cluster:string, Host:string")
# A metric table: its metric name in PascalCase, from a component that CetiRun collects.
METRIC_TABLE = r"\b((?:Adxmon|Kube|Litellm|Cetirun|Container)[A-Z]\w*)\b"
LOG_TABLE = r"\b(Platform|Gateway|Ingress|Telemetry|Kubelet|Containerd)\b"


def kusto_commands(name):
    """The management commands of a script as the ADX module runs it: without its comment lines."""
    text = "\n".join(line for line in (ADX_SCRIPTS / name).read_text().splitlines() if not line.startswith("//"))
    return [block.strip() for block in re.split(r"\n\s*\n", text) if block.strip()]


def created_tables(name):
    tables = {}
    for command in kusto_commands(name):
        if command.startswith(".create-merge tables"):
            tables.update(re.findall(r"^\s+(\w+) \((.*)\),?$", command, re.M))
    return tables


def record_fields(struct):
    """The JSON fields of a record type of the telemetry program."""
    records = (ROOT / "app/cetirun-operator/internal/telemetry/records.go").read_text()
    body = re.search(rf"^type {struct} struct {{\n(.*?)^}}", records, re.M | re.S)[1]
    return re.findall(r'json:"(\w+)', body)


class AdxScriptTests(unittest.TestCase):
    def test_each_command_is_one_block(self):
        # A blank line ends a command: the module joins the scripts with one.
        for path in ADX_SCRIPTS.glob("*.kql"):
            for command in kusto_commands(path.name):
                self.assertTrue(command.startswith("."), f"{path.name}: {command[:60]}")

    def test_team_history_and_skill_releases_read_each_field_of_their_lines(self):
        # TeamInventoryHistory() names each field of the Team record of the telemetry program.
        records = (ROOT / "app/cetirun-operator/internal/telemetry/records.go").read_text()
        fields = re.findall(r'json:"(\w+)', re.search(r"^type TeamRecord struct \{\n(.*?)^\}", records, re.M | re.S)[1])
        self.assertLessEqual({"name", "uid", "agent_policy", "role", "skills", "skill_selection_digest", "created"},
                             set(fields))
        team_type = re.search(r'^\s+LogTypeTeam\s+= "([^"]+)"$', records, re.M)[1]
        commands = kusto_commands("cetirun-logs.kql")
        history = next(command for command in commands if ") TeamInventoryHistory() {" in command)
        self.assertIn(f"Container == \"telemetry\" and tostring(Body['log_type']) == \"{team_type}\"", history)
        self.assertIn("| extend Team = Body['team']", history)
        for field in fields:
            self.assertIn(f"Team['{field}']", history)
        self.assertIn("Skills = Team['skills'],", history)
        # SkillReleases() reads the release lines of the Skill Marketplace worker: its container in the chart, its
        # log type, and each key that it writes.
        chart = (ROOT / "app/cetirun-operator/chart/templates/skill-marketplace.yaml").read_text()
        container = re.search(r"^ {6}containers:\n {8}- name: (\S+)$", chart, re.M)[1]
        worker = (ROOT / "app/cetirun-operator/internal/skillmarketplace/worker/teams.go").read_text()
        release_type = re.search(r'^const releaseLogType = "([^"]+)"$', worker, re.M)[1]
        keys = re.findall(r'"(\w+)", ', re.search(r"^\treturn \[\]any\{(.*?)\}$", worker, re.M | re.S)[1])
        self.assertLessEqual({"log_type", "team", "teamUID", "release", "selectionDigest", "commit", "published",
                              "missingSkills", "skills", "retained", "missing"}, set(keys))
        releases = next(command for command in commands if ") SkillReleases() {" in command)
        self.assertIn(f"Container == \"{container}\" and tostring(Body['log_type']) == \"{release_type}\"", releases)
        for key in set(keys) - {"log_type"}:
            self.assertIn(f"Body['{key}']", releases)
        # A line that was delivered twice has the same time; a release that becomes current again keeps its row.
        self.assertIn("by Cluster, TeamUid, Release, Timestamp\n", releases.replace("\r\n", "\n"))

    def test_every_table_that_a_query_reads_exists_before_its_rows(self):
        logs, metrics = created_tables("cetirun-logs.kql"), created_tables("cetirun-metrics.kql")
        agents = created_tables("cetirun-agents.kql")
        self.assertEqual(set(logs), {"Platform", "Gateway", "Ingress", "Telemetry", "Kubelet", "Containerd"})
        self.assertEqual(set(agents), {"AgentLogs", "CopilotProxy"})
        # The columns that the ADX-Mon ingestor gives a log table and a metric table.
        self.assertEqual(set([*logs.values(), *agents.values()]), {LOG_COLUMNS})
        self.assertEqual(set(metrics.values()), {METRIC_COLUMNS})
        health = (ADX_SCRIPTS / "cetirun-health.kql").read_text()
        dashboard = json.loads((ROOT / "app/cetirun-observability/dashboards/cetirun.json").read_text())
        databases = {source["id"]: source["database"] for source in dashboard["dataSources"]}
        texts = {"CetiRunLogs": [], "CetiRunMetrics": [health]}
        for query in dashboard["queries"]:
            texts[databases[query["dataSource"]["dataSourceId"]]].append(query["text"])
        # A metric table that does not exist yet fails the whole query, CollectionHealth() included.
        read = {table for text in texts["CetiRunMetrics"] for table in re.findall(METRIC_TABLE, text)}
        self.assertIn("AdxmonCollectorLogsDropped", read)
        self.assertIn("ContainerFsUsageBytes", read)
        self.assertLessEqual(read, set(metrics))
        # The log tables that the functions, the health check and the dashboard read.
        log_reads = set(re.findall(r'database\("__LOGS_DATABASE__"\)\.(\w+)', health))
        log_reads |= set(re.findall(r"^ {4}(\w+)$", (ADX_SCRIPTS / "cetirun-logs.kql").read_text(), re.M))
        log_reads |= {table for text in texts["CetiRunLogs"] for table in re.findall(LOG_TABLE, text)}
        self.assertEqual(log_reads - set(logs), set())
        self.assertIn("AgentLogs", re.findall(r"^ {4}(\w+)$", (ADX_SCRIPTS / "cetirun-agents.kql").read_text(), re.M))

    def test_lifted_columns_follow_the_chart(self):
        # The collector lifts labels and resources into columns in the order of their names.
        helpers = (ROOT / "app/cetirun-observability/chart/templates/_helpers.tpl").read_text()

        def lifted(key):
            block = re.search(rf"^{key} = \[\n(.*?)^\]", helpers, re.M | re.S)[1]
            pairs = re.findall(r'\{ name = "(\w+)", column = "(\w+)" \}', block)
            return ", ".join(f"{column}:string" for _, column in sorted(pairs, key=lambda pair: pair[0].lower()))

        self.assertTrue(METRIC_COLUMNS.endswith("Value:real, " + lifted("lift-labels")))
        self.assertTrue(LOG_COLUMNS.endswith("Attributes:dynamic, " + lifted("lift-resources")))

    def test_agent_inventory_reads_each_field_of_the_agent_record(self):
        # The function names each field that the telemetry program writes for an Agent, so a field that the program
        # adds also reaches the queries, the dashboard included.
        history = next(command for command in kusto_commands("cetirun-logs.kql") if ") AgentInventoryHistory() {" in command)
        names = record_fields("AgentRecord")
        self.assertLessEqual({"name", "uid", "owner", "chart_version", "image", "budget_usd", "key_blocked"}, set(names))
        for name in names:
            if name == "owner":
                for owner in record_fields("Owner"):
                    self.assertIn(f"Agent['owner']['{owner}']", history)
            else:
                self.assertIn(f"Agent['{name}']", history)
        self.assertIn("ChartVersion = tostring(Agent['chart_version']),", history)
        self.assertIn("Image = tostring(Agent['image']),", history)
        self.assertIn("BudgetUSD = todecimal(Agent['budget_usd']),", history)
        self.assertIn("KeyBlocked = tobool(Agent['key_blocked']),", history)
        dashboard = json.loads((ROOT / "app/cetirun-observability/dashboards/cetirun.json").read_text())
        agents = next(query["text"] for query in dashboard["queries"] if query["text"].startswith("AgentInventory()"))
        self.assertRegex(agents, r"\| project .*\bChartVersion, Image\b")

    def test_agent_policy_inventory_reads_each_field_of_the_policy_record(self):
        # Like the Agents: each field of an Agent Policy's record, and each of its request limits, has a column.
        commands = kusto_commands("cetirun-logs.kql")
        history = next(command for command in commands if ") AgentPolicyInventoryHistory() {" in command)
        self.assertIn('tostring(Body[\'log_type\']) == "cetirun.inventory.agentpolicy"', history)
        self.assertIn("| extend Policy = Body['agent_policy']", history)
        names = record_fields("AgentPolicyRecord")
        self.assertLessEqual({"name", "uid", "default_monthly_budget_usd", "max_monthly_budget_usd", "copilot",
                              "shared_models", "rate_limits"}, set(names))
        for name in names:
            if name == "rate_limits":
                for limit in record_fields("RateLimitsRecord"):
                    self.assertIn(f"Policy['rate_limits']['{limit}']", history)
            else:
                self.assertIn(f"Policy['{name}']", history)
        self.assertIn("MaxMonthlyBudgetUSD = todecimal(Policy['max_monthly_budget_usd']),", history)

    def test_sandbox_inventory_reads_each_field_of_the_sandbox_record(self):
        # Like the Agents: each field of a Sandbox's record has a column, so a query can group Agents by the type and
        # the named pool of their Sandbox.
        records = (ROOT / "app/cetirun-operator/internal/telemetry/records.go").read_text()
        sandbox_type = re.search(r'^\s+LogTypeSandbox\s+= "([^"]+)"$', records, re.M)[1]
        commands = kusto_commands("cetirun-logs.kql")
        history = next(command for command in commands if ") SandboxInventoryHistory() {" in command)
        self.assertIn(f"Container == \"telemetry\" and tostring(Body['log_type']) == \"{sandbox_type}\"", history)
        self.assertIn("| extend Sandbox = Body['sandbox']", history)
        names = record_fields("SandboxRecord")
        self.assertLessEqual({"name", "uid", "type", "pool", "generation", "ready", "created"}, set(names))
        for name in names:
            self.assertIn(f"Sandbox['{name}']", history)
        self.assertIn("SandboxName = tostring(Sandbox['name']),", history)
        self.assertIn("Pool = tostring(Sandbox['pool']),", history)
        # The documented query joins the Agents to their Sandbox by its name.
        agents = next(command for command in commands if ") AgentInventoryHistory() {" in command)
        self.assertIn("Sandbox = tostring(Agent['sandbox']),", agents)

    def test_gateway_daily_usage_reads_only_its_table_and_follows_it(self):
        create, retention, caching = kusto_commands("cetirun-gateway-usage.kql")
        self.assertTrue(create.startswith(".create ifnotexists materialized-view with (folder = "))
        # No backfill: Kusto refuses it while earlier rows of the table are outside
        # the hot cache, which would fail the script on every existing database.
        self.assertNotIn("backfill", create)
        self.assertIn(" GatewayDailyUsageV2 on table Gateway {", create)
        # A materialized view reads its source table only.
        self.assertEqual(re.findall(r"^ {4}(\w+)$", create, re.M), ["Gateway"])
        self.assertTrue(retention.startswith(".alter materialized-view GatewayDailyUsageV2 policy retention"))
        self.assertIn("__RETENTION_DAYS__.00:00:00", retention)
        self.assertTrue(caching.startswith(".alter materialized-view GatewayDailyUsageV2 policy caching"))
        # The view of earlier templates keeps its rows: the script leaves it alone.
        commands = "\n".join(kusto_commands("cetirun-gateway-usage.kql"))
        self.assertNotRegex(commands, r"\bGatewayDailyUsage\b(?!V2)")
        module = (ROOT / "infra/cluster/modules/adx.bicep").read_text()
        line = next(text for text in module.splitlines() if text.startswith("var logsFunctions"))
        # After the script that creates the Gateway table, with the retention of the template.
        self.assertLess(line.index("adx/cetirun-logs.kql"), line.index("adx/cetirun-gateway-usage.kql"))
        self.assertIn("'__RETENTION_DAYS__', string(gatewayUsageRetentionDays)", line)

    def test_portal_changes_reads_each_audit_line_of_the_portal_once(self):
        commands = kusto_commands("cetirun-logs.kql")
        query = next(command for command in commands if ") PortalChanges() {" in command).replace("\r\n", "\n")
        # The audit lines that the Portal's own container writes to the Platform table.
        deployment = (ROOT / "app/cetirun-portal/chart/templates/deployment.yaml").read_text()
        self.assertIn("      containers:\n        - name: portal\n", deployment)
        audit = (ROOT / "app/cetirun-portal/internal/handler/audit.go").read_text()
        log_type = re.search(r'^\tauditLogType = "([^"]+)"$', audit, re.M)[1]
        self.assertIn(f"    Platform\n    | where Container == \"portal\" and tostring(Body['log_type']) == \"{log_type}\"\n",
                      query)
        # The Entra tenant and object IDs of the user, under the keys that the Portal writes.
        for key, field in (("tenant_id", "TenantID"), ("object_id", "ObjectID")):
            self.assertIn(f'"{key}", claims.{field},', audit)
        self.assertIn("ActorTenantId = tostring(Actor['tenant_id'])", query)
        self.assertIn("ActorObjectId = tostring(Actor['object_id'])", query)
        # Delivery is at least once, and more than one request can record the same
        # GitHub Copilot completion: each line once, by the ID that the Portal gives
        # it, random unless the line is one of a completion, whose ID names it.
        self.assertIn('\tid := line.id\n\tif id == "" {\n\t\tid = rand.Text()\n\t}\n', audit)
        self.assertIn('"audit_id", id,', audit)
        self.assertIn("\t\tid = copilotCompletionAuditID(string(instance.UID), generation, outcome)\n", audit)
        self.assertIn("AuditId = tostring(Body['audit_id'])", query)
        self.assertIn("| summarize arg_min(Timestamp, *) by Cluster, AuditId\n", query)
        # The fields whose writes took effect before a request failed, under the key
        # that the Portal writes.
        self.assertIn('"applied_fields", auditNames(line.appliedFields),', audit)
        self.assertIn("AppliedFields = Body['applied_fields']", query)
        self.assertRegex(query, r"\| project Timestamp, [^|]*\bFields, AppliedFields, Status, Outcome, ErrorCode\s*\}")
        # In the script that creates the Platform table, which the function reads.
        self.assertIn("Platform", created_tables("cetirun-logs.kql"))

    def test_gateway_daily_usage_groups_by_identities_and_copilot_routes(self):
        create = kusto_commands("cetirun-gateway-usage.kql")[0]
        aggregations, keys = create.split("\n        by ", 1)
        # Agents by their UID and users by the user ID of the key: names and
        # aliases can repeat.
        for key in ("AgentUid = tostring(Metadata['cetirun_agent_uid'])", "Agent = tostring(Metadata['cetirun_agent'])",
                    "UserId = tostring(Body['user_id'])", "Owner = tostring(Metadata['cetirun_user'])",
                    "Model = tostring(Body['model'])", "ProviderModel = tostring(Body['provider_model'])",
                    "Provider = tostring(Body['provider'])",
                    "CopilotRoute = tostring(Body['deployment_id']) startswith \"cetirun-copilot-\""):
            self.assertIn(key, keys)
        for aggregation in ("Calls = count()", "Spend = sum(toreal(Body['spend']))",
                            "CacheCreationTokens = sum(tolong(Body['cache_creation_tokens']))"):
            self.assertIn(aggregation, aggregations)

    def test_copilot_routes_are_told_apart_by_the_operators_prefix(self):
        operator = (ROOT / "app/cetirun-operator/internal/controller/ai_gateway_copilot.go").read_text()
        prefix = re.search(r'aiGatewayCopilotGroupPrefix = "([^"]+)"', operator)[1]
        # A Copilot route's ID is the prefix, the Agent UID, the model and a revision.
        self.assertIn('fmt.Sprintf("%s%s-%s-%s", aiGatewayCopilotGroupPrefix, instance.UID, model, revision)', operator)
        # The request log names the deployment by LiteLLM's model ID, which is the route's ID.
        request_log = (ROOT / "app/cetirun-ai-gateway/cetirun_ai_gateway/request_log.py").read_text()
        self.assertIn('"deployment_id": clip(payload.get("model_id"))', request_log)
        for name in ("cetirun-gateway-usage.kql", "cetirun-logs.kql"):
            self.assertIn(f"CopilotRoute = tostring(Body['deployment_id']) startswith \"{prefix}\"",
                          (ADX_SCRIPTS / name).read_text())

    def test_gateway_requests_carry_the_gateways_id_of_the_request(self):
        # The request log writes the AI Gateway's ID of the request of each call, which the calls for one request
        # share and a client cannot choose, and GatewayRequests() reads it: the rule on failed calls tells the
        # calls apart by it.
        request_log = (ROOT / "app/cetirun-ai-gateway/cetirun_ai_gateway/request_log.py").read_text()
        self.assertIn('"gateway_request_id": clip(request),', request_log)
        self.assertIn("GatewayRequestId = tostring(Body['gateway_request_id']),",
                      (ADX_SCRIPTS / "cetirun-logs.kql").read_text())

    def test_gateway_coverage_counts_the_heartbeats_and_follows_the_usage_view(self):
        create, retention, caching, gaps = kusto_commands("cetirun-gateway-coverage.kql")
        self.assertTrue(create.startswith(".create ifnotexists materialized-view with (folder = "))
        # No backfill, for the reason of the usage view.
        self.assertNotIn("backfill", create)
        self.assertIn(" GatewayCoverage on table Gateway {", create)
        self.assertEqual(re.findall(r"^ {4}(\w+)$", create, re.M), ["Gateway"])
        # The heartbeats that the AI Gateway image writes, per 5 minutes, cluster and Pod, and its request lines at
        # the completion time of the call, the time key of GatewayRequests(), with the earliest ingestion time.
        request_log = (ROOT / "app/cetirun-ai-gateway/cetirun_ai_gateway/request_log.py").read_text()
        log_type = re.search(r'^HEARTBEAT_LOG_TYPE = "([^"]+)"$', request_log, re.M)[1]
        request_type = re.search(r'^LOG_TYPE = "([^"]+)"$', request_log, re.M)[1]
        self.assertIn('"time": iso_time(end),', request_log)
        view = create.replace("\r\n", "\n")
        self.assertIn('| where Container == "gateway"\n', view)
        self.assertIn(f'| where LogType in ("{log_type}", "{request_type}")\n', view)
        self.assertIn(f"| extend At = iff(LogType == \"{request_type}\", todatetime(Body['time']), Timestamp)\n", view)
        self.assertIn(f'Heartbeats = countif(LogType == "{log_type}"),\n', view)
        self.assertIn(f'Requests = countif(LogType == "{request_type}"),\n', view)
        self.assertIn("Arrived = min(ingestion_time())\n", view)
        self.assertIn("by Interval = bin(At, 5m), Cluster, Pod", view)
        logs = (ROOT / "infra/cluster/modules/adx/cetirun-logs.kql").read_text()
        self.assertIn("Timestamp = todatetime(Body['time']),", logs)
        # A running Pod writes one heartbeat in each interval, so a Pod without one missed it.
        interval = int(re.search(r"^HEARTBEAT_INTERVAL_SECONDS = (\d+)$", request_log, re.M)[1])
        self.assertEqual(interval, 300)
        self.assertIn("let step = 5m;", gaps)
        # Kept as long as the usage view.
        self.assertTrue(retention.startswith(".alter materialized-view GatewayCoverage policy retention"))
        self.assertIn("__RETENTION_DAYS__.00:00:00", retention)
        self.assertTrue(caching.startswith(".alter materialized-view GatewayCoverage policy caching"))
        self.assertIn("GatewayCoverageGaps(cluster:string, fromTime:datetime, toTime:datetime)", gaps)
        # An interval counts as observed when a Pod's heartbeats surround it, and as a gap when a Pod that ran then
        # lacks one around it, apart from its first and last interval. The interval in which the view started, and
        # the ones before, can have lines that arrived before the view: they stay unobserved, and the first
        # interval after them needs no heartbeat before it.
        self.assertIn("let firstCounted = toscalar(GatewayCoverage | summarize Start = bin(min(Arrived), step) + step);",
                      gaps)
        self.assertIn("let observed = pods | where Here and Before and After and Interval >= firstCounted | distinct Interval;",
                      gaps)
        self.assertIn("| where Interval >= firstCounted\n", gaps.replace("\r\n", "\n"))
        self.assertIn("where not(Here) or (not(Before) and Interval != First and Interval != firstCounted) "
                      "or (not(After) and Interval != Last)", gaps)
        self.assertIn("project Pod, Interval = Interval + step, Before = true", gaps)
        self.assertIn("project Pod, Interval = Interval - step, After = true", gaps)
        # A Pod ran from its first heartbeat to its last in the whole view, whatever the period: a Pod without
        # heartbeats for days still missed them in a short period in between. A Pod that writes lines without
        # heartbeats, from an older image, does not count.
        spans = re.search(r"let spans = GatewayCoverage\r?\n((?: {8}\|.*\r?\n)+)", gaps)[1].splitlines()
        self.assertEqual(spans[0].strip(), "| where Cluster == cluster and Heartbeats > 0")
        self.assertEqual(spans[1].strip(), "| summarize First = min(Interval), Last = max(Interval) by Pod")
        self.assertIn("let pods = spans", gaps)
        self.assertIn("| where Cluster == cluster and Heartbeats > 0 and Interval >= firstInterval - step", gaps)
        # GatewayRequests() reads the request lines of the Gateway table at the completion time of each call: an
        # interval of which the table holds fewer of them than the view counted lost some, also when the retention
        # was raised later. Both count by that time over the whole intervals of the period, and only after the
        # start of the view.
        self.assertNotIn("__LOGS_RETENTION_DAYS__", gaps)
        self.assertNotIn("now()", gaps)
        self.assertIn("let lastEnd = bin(toTime - 1tick, step) + step;", gaps)
        present = re.search(r"let present = Gateway\r?\n((?: {8}\|.*\r?\n)+)", gaps)[1]
        self.assertIn(f"| where tostring(Body['log_type']) == \"{request_type}\"", present)
        self.assertIn("| extend At = todatetime(Body['time'])", present)
        self.assertIn("| where At >= firstInterval and At < lastEnd", present)
        self.assertIn("| summarize Present = count() by Interval = bin(At, step)", present)
        self.assertIn("Interval >= firstCounted and Interval < toTime", gaps)
        self.assertIn("| summarize Counted = sum(Requests) by Interval", gaps)
        self.assertIn("| where coalesce(Present, 0) < Counted", gaps)
        self.assertEqual(set(re.findall(r'Reason = "([^"]+)"', gaps)),
                         {"collection not observed", "missed heartbeat", "request lines removed"})
        self.assertIn("no calls were recorded and no heartbeat gap was detected", gaps)
        module = (ROOT / "infra/cluster/modules/adx.bicep").read_text()
        line = next(text for text in module.splitlines() if text.startswith("var logsFunctions"))
        # After the usage view, and with the same retention.
        self.assertLess(line.index("adx/cetirun-gateway-usage.kql"), line.index("adx/cetirun-gateway-coverage.kql"))
        self.assertEqual(line.count("'__RETENTION_DAYS__', string(gatewayUsageRetentionDays)"), 2)
        self.assertNotIn("__LOGS_RETENTION_DAYS__", line)

    def test_audit_messages_land_whole_and_expand_into_events(self):
        table, mapping, function = kusto_commands("cetirun-audit.kql")
        self.assertEqual(table, ".create-merge table KubeAuditLogs (Records:dynamic)")
        self.assertIn('KubeAuditLogs ingestion json mapping "KubeAuditLogsMapping"', mapping)
        self.assertEqual(json.loads(re.search(r"'(\[.*\])'", mapping)[1]),
                         [{"column": "Records", "path": "$.records", "datatype": "dynamic"}])
        self.assertIn("AuditEvents()", function)
        self.assertIn("mv-expand Record = Records", function)
        connection = (ROOT / "infra/cluster/modules/adx-audit-connection.bicep").read_text()
        # A message is {"records": [...]}: MULTIJSON takes the whole message as one row.
        for setting in ("dataFormat: 'MULTIJSON'", "tableName: 'KubeAuditLogs'", "mappingRuleName: 'KubeAuditLogsMapping'",
                        "managedIdentityResourceId: cluster.id"):
            self.assertIn(setting, connection)

    def test_sandbox_egress_refusals_read_the_lines_of_the_egress_proxy(self):
        function = next(command for command in kusto_commands("cetirun-agents.kql")
                        if " SandboxEgressRefusals() {" in command).replace("\r\n", "\n")
        operator = ROOT / "app/cetirun-operator/internal"
        config = (operator / "egresscapture/config.go").read_text()
        container = re.search(r'^\tContainerName += "([^"]+)"$', (operator / "ingressmtls/contract.go").read_text(), re.M)[1]
        log_type = re.search(r'^\tRefusalLogType += "([^"]+)"$', config, re.M)[1]
        # The lines of the managed Envoy's container, with the log type that the proxy writes for a refused
        # connection: an Agent's own containers can print lines of the same form.
        self.assertIn(f"| where Container == \"{container}\" and tostring(Body['log_type']) == \"{log_type}\"\n",
                      function)
        # The function reads only fields of the proxy's JSON format, among them the name and the address.
        json_format = re.search(r'"json_format": object\{\n(.*?)\n\t+\}', config, re.S)[1]
        written = set(re.findall(r'^\t+"(\w+)": +', json_format, re.M))
        self.assertEqual(written, {"log_type", "time", "server_name", "destination", "details"})
        read = set(re.findall(r"Body\['(\w+)'\]", function))
        self.assertEqual(read - written, set())
        self.assertIn("ServerName = tostring(Body['server_name'])", function)
        self.assertIn("Destination = tostring(Body['destination'])", function)
        # With the Agent that had the namespace when the proxy wrote the line, within its lifetime only, and its owner
        # and Team as the inventory recorded them then: AgentLogsWithOwner() gives every line of an Agent its newest
        # owner and Team, and the first Agent of a namespace also the lines from before its creation.
        self.assertIn('database("__LOGS_DATABASE__").AgentInventoryHistory()', function)
        self.assertNotIn("AgentLogsWithOwner()", function)
        self.assertIn("Timestamp >= todatetime(Lifetime['from'])", function)
        self.assertIn("iff(Time <= Timestamp, ", function)
        self.assertTrue(function.endswith(
            "\n    | project Timestamp, Cluster, Agent, AgentUid, Owner, Team, Namespace, Pod, ServerName, Destination\n}"),
            function[-200:])


@unittest.skipUnless(shutil.which("bicep"), "Bicep CLI is required for compilation regression tests")
class CompiledObservabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiled = subprocess.run(["bicep", "build", str(CLUSTER_TEMPLATE), "--stdout", "--no-restore"],
                                  capture_output=True, text=True, check=True)
        cls.template = json.loads(compiled.stdout)

    def module(self, name):
        return next(resource for resource in template_resources(self.template)
                    if resource["type"] == "Microsoft.Resources/deployments" and resource["name"] == name)

    def test_audit_logs_and_the_alerter_are_off_by_default(self):
        parameters = self.template["parameters"]
        self.assertIs(parameters["adxAuditLogs"]["defaultValue"], False)
        self.assertIs(parameters["adxAlerter"]["defaultValue"], False)
        self.assertEqual(parameters["adxGatewayUsageRetentionDays"]["defaultValue"], 400)
        for name in ("deploy-aks-audit", "deploy-adx-audit-connection"):
            self.assertIn("parameters('adxAuditLogs')", self.module(name)["condition"])
        self.assertIn("parameters('adxAlerter')", self.module("deploy-adx-alerter-identity")["condition"])

    def test_the_alerter_identity_belongs_to_the_alerter_service_account(self):
        parameters = self.module("deploy-adx-alerter-identity")["properties"]["parameters"]
        self.assertEqual(parameters["serviceAccountName"]["value"], "cetirun-adx-mon-alerter")
        self.assertEqual(parameters["namespace"]["value"], "[parameters('observabilityNamespace')]")

    def test_the_portal_usage_identity_is_optional_and_only_with_a_kusto_cluster_of_this_cluster(self):
        self.assertIs(self.template["parameters"]["adxPortalUsage"]["defaultValue"], False)
        identity = self.module("deploy-portal-usage-identity")
        # Kusto grants a role on a whole database: only a logs database that the template creates for this
        # cluster holds this cluster's rows alone.
        self.assertIn("equals(parameters('adxMode'), 'create')", identity["condition"])
        self.assertIn("parameters('adxPortalUsage')", identity["condition"])
        parameters = identity["properties"]["parameters"]
        self.assertEqual(parameters["serviceAccountName"]["value"], "cetirun-portal")
        self.assertEqual(parameters["namespace"]["value"], "[parameters('platformNamespace')]")
        self.assertEqual(parameters["name"]["value"], "[format('{0}-portal-usage', parameters('clusterName'))]")
        output = self.template["outputs"]["adxPortalUsageClientId"]
        self.assertIn("observability.portal.clientId", output["metadata"]["description"])

    def test_the_portal_usage_identity_reads_only_the_logs_database(self):
        adx = self.module("deploy-adx")
        self.assertIn("portalUsageClientId", adx["properties"]["parameters"])
        assignments = [resource for resource in template_resources(adx["properties"]["template"])
                       if resource["type"] == "Microsoft.Kusto/clusters/databases/principalAssignments"
                       and "portalUsageClientId" in resource["properties"]["principalId"]]
        self.assertEqual(len(assignments), 1)
        assignment = assignments[0]
        self.assertEqual(assignment["properties"]["role"], "Viewer")
        self.assertEqual(assignment["properties"]["principalType"], "App")
        self.assertIn("not(empty(parameters('portalUsageClientId')))", assignment["condition"])
        # The first database of the module is the logs database.
        self.assertIn("variables('databases')[0].name", assignment["name"])
        self.assertEqual(adx["properties"]["template"]["variables"]["databases"][0]["name"], "[parameters('logsDatabaseName')]")
        self.assertIn("parameters('logsDatabaseName')", assignment["name"])
        self.assertNotIn("copy", assignment)

    def test_audit_events_go_to_one_hub_that_only_the_kusto_cluster_reads(self):
        resources = {resource["type"]: resource for resource in
                     template_resources(self.module("deploy-aks-audit")["properties"]["template"])
                     if not resource.get("existing")}
        setting = resources["Microsoft.Insights/diagnosticSettings"]["properties"]
        # kube-audit-admin: every request except get and list.
        self.assertEqual(setting["logs"], [{"category": "kube-audit-admin", "enabled": True}])
        self.assertIn("RootManageSharedAccessKey", setting["eventHubAuthorizationRuleId"])
        self.assertEqual(resources["Microsoft.EventHub/namespaces"]["sku"]["name"], "Standard")
        role = resources["Microsoft.Authorization/roleAssignments"]
        audit = self.module("deploy-aks-audit")["properties"]["template"]
        # Azure Event Hubs Data Receiver, on the namespace.
        self.assertEqual(audit["variables"]["receiverRoleId"], "a638d3c7-ab3a-418d-83e6-5f17a39d4fde")
        self.assertIn("variables('receiverRoleId')", role["properties"]["roleDefinitionId"])
        self.assertIn("Microsoft.EventHub/namespaces", role["scope"])

    def test_each_event_hub_gets_a_data_connection_of_its_own(self):
        # CetiRun clusters that share the Kusto cluster share the audit database too. With one fixed
        # name, the last deployment would point the connection of every cluster at its own hub.
        template = self.module("deploy-adx-audit-connection")["properties"]["template"]
        connection = next(resource for resource in template_resources(template)
                          if resource["type"] == "Microsoft.Kusto/clusters/databases/dataConnections")
        self.assertIn("uniqueString(parameters('eventHubId'))", connection["name"])
        self.assertEqual(connection["properties"]["eventHubResourceId"], "[parameters('eventHubId')]")


class ManagedPrometheusStandInTests(unittest.TestCase):
    def test_stand_in_serves_the_podmonitor_api_of_earlier_platform_releases(self):
        import yaml

        definition = yaml.safe_load((ROOT / "infra/cluster/managed-prometheus-podmonitor-crd.yaml").read_text())
        spec = definition["spec"]
        self.assertEqual((definition["apiVersion"], definition["kind"]), ("apiextensions.k8s.io/v1", "CustomResourceDefinition"))
        # Earlier Gateway charts rendered a PodMonitor of azmonitoring.coreos.com/v1 in the release namespace.
        self.assertEqual((spec["group"], spec["names"]["kind"], spec["scope"]), ("azmonitoring.coreos.com", "PodMonitor", "Namespaced"))
        self.assertEqual(definition["metadata"]["name"], f"{spec['names']['plural']}.{spec['group']}")
        self.assertEqual([(version["name"], version["served"], version["storage"]) for version in spec["versions"]], [("v1", True, True)])
        # Helm only maps the earlier object and deletes it, so the stand-in validates nothing.
        self.assertIs(spec["versions"][0]["schema"]["openAPIV3Schema"]["x-kubernetes-preserve-unknown-fields"], True)


class CollectionHealthTests(unittest.TestCase):
    def test_log_arrival_and_event_age_are_independent(self):
        health, = kusto_commands("cetirun-health.kql")
        health = " ".join(health.split())
        logs = health.split("let logs = ", 1)[1].split(";", 1)[0]
        # A late arrival can contain an older event.
        self.assertIn("where ingestion_time() > now_ - 1d", logs)
        self.assertIn("Last = max(ingestion_time())", logs)
        self.assertIn("LastEvent = max(Timestamp)", logs)
        self.assertIn("EventAge = now_ - LastEvent", logs)
        self.assertIn("isnull(EventAge)", logs)
        self.assertIn("EventAge > window", logs)
        detail = logs.rsplit("Detail = ", 1)[1]
        self.assertRegex(detail, r"now_ - Last\b")
        self.assertIn("EventDetail", detail)
        freshness = health.split("let freshness = ", 1)[1].split(";", 1)[0]
        self.assertNotRegex(freshness, r"(?i)\bmissing\s*:")  # Reserved in KQL.
        self.assertRegex(freshness, r"Status = iff\(isnull\(Last\) or now_ - Last > window,")

    def test_a_ready_node_that_sends_nothing_fails(self):
        # The collector of a node without a connection cannot report its backlog, so the node inventory of
        # kube-state-metrics, which runs on another node, decides.
        health, = kusto_commands("cetirun-health.kql")
        health = " ".join(health.split())
        ready = health.split("let readyNodes = ", 1)[1].split(";", 1)[0]
        self.assertIn('tostring(Labels.condition) == "Ready" and tostring(Labels.status) == "true"', ready)
        self.assertIn("Value > 0 and Timestamp > Newest - 2m", ready)  # Not a node that was removed in the window.
        silent = health.split("let silentNodes = ", 1)[1].split(";", 1)[0]
        self.assertIn("AdxmonCollectorHealthCheck | where Timestamp > now_ - 1d", silent)  # Not a node without a collector.
        self.assertIn("where Last <= now_ - window | join kind=inner readyNodes on Cluster, Node", silent)
        check = health.split('Check = "Every node sends metrics"', 1)[1]
        self.assertIn('Status = iff(isnull(Value), "OK", "Failed")', check)

    def test_a_metric_table_that_does_not_exist_reads_as_empty(self):
        # ADX-Mon creates the table of a metric with its first value. A counter with labels, such as the refused
        # records, has no table until it first counts, and some metrics exist only in some versions: v0.3.0 has no
        # ingestor health status. A missing table must not fail the whole function, so each one is read in a fuzzy
        # union with an empty table.
        text = (ROOT / "infra/cluster/modules/adx/cetirun-health.kql").read_text()
        tables = set(re.findall(r"\b((?:Adxmon|Kube)[A-Z]\w*)\b", text))
        self.assertLessEqual({"AdxmonIngestorHealthStatus", "AdxmonIngestorHealthCheck", "AdxmonCollectorLogsDropped",
                              "AdxmonTableQuotaRejectedRecordsTotal", "AdxmonIngestorUploadFailuresTotal"}, tables)
        for table in tables:
            self.assertEqual(len(re.findall(rf"\b{table}\b", text)),
                             len(re.findall(rf"union isfuzzy=true none, {table}\b", text)), table)


if __name__ == "__main__":
    unittest.main()
