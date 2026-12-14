#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Regression tests for platformConfigMapName and Istio/Kubernetes preflight preservation."""

import copy
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import scripts.tests.test_full_deployment as _full
import scripts.tests.test_infrastructure_configuration as _infra
import scripts.tests.test_published_deployment as _published


@unittest.skipUnless(shutil.which("helm"), "Helm is required for complete platform chart rendering")
class PlatformConfigMapPreservationTests(_full.DeploymentFixture, unittest.TestCase):
    guarded_config = _full.DeploymentRevisionTests.guarded_config
    upgrade_fixture = _full.DeploymentRevisionTests.upgrade_fixture

    def test_normal_deploy_aligns_and_preserves_platform_configmap_across_all_components(self):
        config = self.guarded_config(native=True)
        config["platform"]["values"]["cetirun-operator"]["sandboxSources"]["platformConfigMapName"] = "sandbox-platform-v2"
        deployment = self.deployment(config, "platform-cm-v2")
        deployment.execute()

        op_ctrl = deployment.rendered_control("cetirun-operator", "manager")
        adm_ctrl = deployment.rendered_control("cetirun-sandbox-admission", "admission")
        portal_ctrl = deployment.rendered_control("cetirun-portal", "portal")
        self.assertEqual(json.loads(op_ctrl["env"]["CETIRUN_SANDBOX_SOURCES"])["platformConfigMapName"], "sandbox-platform-v2")
        self.assertEqual(json.loads(adm_ctrl["env"]["CETIRUN_SANDBOX_ADMISSION"])["platformConfigMapName"], "sandbox-platform-v2")
        self.assertEqual(json.loads(adm_ctrl["env"]["CETIRUN_SANDBOX_ADMISSION"])["platformNamespace"], "cetirun-system")
        self.assertEqual(portal_ctrl["env"]["SANDBOX_STORAGE_PLATFORM_NAMESPACE"], "cetirun-system")
        self.assertEqual(portal_ctrl["env"]["SANDBOX_STORAGE_PLATFORM_CONFIG_MAP_NAME"], "sandbox-platform-v2")

        # Attempting to drop or switch platformConfigMapName on upgrade is refused before writes.
        changed = copy.deepcopy(config)
        changed["platform"]["values"]["cetirun-operator"]["sandboxSources"]["platformConfigMapName"] = "other-platform"
        upgrade = self.upgrade_fixture(config, changed, "platform-cm-drift")
        with self.assertRaisesRegex(ValueError, "Preserve existing.*platformConfigMapName"):
            upgrade.execute()
        self.assertEqual(upgrade.writes, [])

        # If existing Portal has SANDBOX_STORAGE_PLATFORM_CONFIG_MAP_NAME and candidate drops it, upgrade fails closed.
        portal_drift = self.upgrade_fixture(config, config, "portal-storage-drift")
        portal_doc = portal_drift.live[("deployment", "cetirun-system", "cetirun-portal")]
        for entry in portal_doc["spec"]["template"]["spec"]["containers"][0]["env"]:
            if entry["name"] == "SANDBOX_STORAGE_PLATFORM_CONFIG_MAP_NAME":
                entry["value"] = "legacy-platform-v2"
        with self.assertRaisesRegex(ValueError, "Preserve existing Portal Sandbox storage protection field SANDBOX_STORAGE_PLATFORM_CONFIG_MAP_NAME"):
            portal_drift.execute()
        self.assertEqual(portal_drift.writes, [])

        # If Operator, admission Deployment, and webhooks are gone while bundled Portal survives
        # with SANDBOX_STORAGE_PLATFORM_CONFIG_MAP_NAME, bootstrap recovery is refused before any write.
        partial_loss = self.upgrade_fixture(config, config, "surviving-portal-bootstrap")
        for key in list(partial_loss.objects):
            kind, ns, obj_name = key
            if kind in ("validatingwebhookconfiguration", "mutatingwebhookconfiguration"):
                del partial_loss.objects[key]
                partial_loss.live.pop(key, None)
            elif kind == "deployment" and obj_name in ("cetirun-operator", "cetirun-sandbox-admission"):
                del partial_loss.objects[key]
                partial_loss.live.pop(key, None)
        with self.assertRaisesRegex(ValueError, "bootstrap recovery when Operator or admission is missing"):
            partial_loss.execute()
        self.assertEqual(partial_loss.writes, [])

    def test_preflight_preserves_k8s_137_and_istio_initcontainers_checks(self):
        config = self.guarded_config(native=True)

        # 1. Kubernetes < 1.37 is rejected.
        old_k8s = self.deployment(config, "k8s-136")
        original_run = old_k8s.run

        def k8s_136_run(command, **kwargs):
            if command[0] == "kubectl" and command[4:] == ["version", "-o", "json"]:
                return json.dumps({key: {"major": "1", "minor": "36"} for key in ("clientVersion", "serverVersion")})
            return original_run(command, **kwargs)

        old_k8s.run = k8s_136_run
        with self.assertRaisesRegex(ValueError, "Kubernetes 1.37 or newer"):
            old_k8s.preflight()
        self.assertEqual(old_k8s.writes, [])

        # 2. Managed Istio CNIChaining DaemonSet (including AKS addon name) is rejected.
        for ns in (config["istio"]["controlPlaneNamespace"], "kube-system"):
            for ds_name in ("azure-service-mesh-istio-cni-addon-node", "istio-cni-node"):
                with self.subTest(cni_daemonset_namespace=ns, ds_name=ds_name):
                    cni_ds = self.deployment(config, f"istio-cni-ds-{ns}-{ds_name}")
                    cni_ds.objects[("daemonset", ns, ds_name)] = {"name": ds_name, "uid": "cni-ds-uid"}
                    with self.assertRaisesRegex(ValueError, "proxyRedirectionMechanism: InitContainers"):
                        cni_ds.preflight()
                    self.assertEqual(cni_ds.writes, [])

        # 3. Target revision injector ConfigMap: pilot.cni.enabled=true is rejected; missing or omitted mode fails closed;
        # stale unrevisioned istio-sidecar-injector does not veto a valid InitContainers revision.
        control_ns = config["istio"]["controlPlaneNamespace"]
        cm_name = f"istio-sidecar-injector-{config['istio']['revision']}"
        cni_cm = self.deployment(config, "istio-cni-cm")
        cni_cm.objects[("configmap", control_ns, cm_name)] = {
            "metadata": {"name": cm_name},
            "data": {"values": json.dumps({"pilot": {"cni": {"enabled": True}}})},
        }
        with self.assertRaisesRegex(ValueError, "proxyRedirectionMechanism: InitContainers"):
            cni_cm.preflight()
        self.assertEqual(cni_cm.writes, [])

        missing_cm = self.deployment(config, "istio-missing-injector-cm")
        missing_cm.sidecar_injector = None
        with self.assertRaisesRegex(ValueError, "sidecar injector ConfigMap .* is missing"):
            missing_cm.preflight()
        self.assertEqual(missing_cm.writes, [])

        omitted_flag_cm = self.deployment(config, "istio-omitted-flag-cm")
        omitted_flag_cm.objects[("configmap", control_ns, cm_name)] = {
            "metadata": {"name": cm_name},
            "data": {"values": json.dumps({"pilot": {}})},
        }
        with self.assertRaisesRegex(ValueError, "does not declare CNI redirection disabled"):
            omitted_flag_cm.preflight()
        self.assertEqual(omitted_flag_cm.writes, [])

        stale_unrevisioned = self.deployment(config, "istio-stale-unrevisioned-cm")
        stale_unrevisioned.objects[("configmap", control_ns, "istio-sidecar-injector")] = {
            "metadata": {"name": "istio-sidecar-injector"},
            "data": {"values": json.dumps({"pilot": {"cni": {"enabled": True}}})},
        }
        stale_unrevisioned.preflight()


@unittest.skipUnless(shutil.which("helm"), "Helm is required for complete published-chart rendering")
class InfrastructurePlatformConfigMapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _published.PublishedIntegrationTests.setUpClass.__func__(cls)
        cls.base = _published.PublishedIntegrationTests().configuration()

    @classmethod
    def tearDownClass(cls):
        _published.PublishedIntegrationTests.tearDownClass.__func__(cls)

    source_fixture = _infra.PublishedInfrastructureRenderTests.source_fixture

    def test_published_and_infrastructure_configs_preserve_platform_configmap(self):
        for standalone in (True, False):
            with self.subTest(standalone_portal=standalone), tempfile.TemporaryDirectory() as temporary:
                scratch = Path(temporary)
                raw = self.source_fixture(scratch / "source")
                op = raw["platform"]["values"]["cetirun-operator"]
                op["sandboxAdmission"]["podsEnabled"] = True
                op["sandboxSources"] = {
                    "enabled": True,
                    "nativeExecution": True,
                    "bootstrapOwnedPrerequisites": True,
                    "platformConfigMapName": "sandbox-platform-v2",
                }
                if standalone:
                    # Omit sandboxStorage from standalone portal input to prove compiler wires it.
                    raw["portal"]["values"].pop("sandboxStorage", None)
                    raw["platform"]["values"]["cetirun-portal"].pop("sandboxStorage", None)
                else:
                    portal_values = copy.deepcopy(raw["portal"]["values"])
                    portal_values.pop("fullnameOverride", None)
                    portal_values.pop("sandboxStorage", None)
                    portal_values["enabled"] = True
                    raw.pop("portal")
                    raw["platform"]["values"]["cetirun-portal"] = portal_values
                    op["sandboxAdmission"]["portalServiceAccount"] = portal_values["serviceAccount"]["name"]
                    raw["broker"]["values"]["portal"] = {
                        "namespace": raw["platform"]["namespace"],
                        "serviceAccount": portal_values["serviceAccount"]["name"],
                    }
                    raw["istio"]["values"]["portalAuth"]["clusterHost"] = (
                        f"cetirun-portal.{raw['platform']['namespace']}.svc.cluster.local"
                    )
                    raw["istio"]["values"]["portalAuth"]["mtls"]["serverIdentity"] = (
                        f"spiffe://cluster.local/ns/{raw['platform']['namespace']}/sa/{portal_values['serviceAccount']['name']}"
                    )

                config, values, roots = _published.DEPLOY.infrastructure_configuration(raw, self.lock, scratch / "charts")
                portal_block = values["portal"] if standalone else values["platform"]["cetirun-portal"]
                self.assertEqual(portal_block["sandboxStorage"], {
                    "platformNamespace": config["platform"]["namespace"],
                    "platformConfigMapName": "sandbox-platform-v2",
                    "defaultStorageClassName": "",
                })
                render_root = scratch / "render"
                render_root.mkdir()
                deployment = _published.DEPLOY.Deployment(config, values, render_root,
                                                          published_artifacts=self.lock, chart_roots=roots)
                deployment.render()

                op_ctrl = deployment.rendered_control("cetirun-operator", "manager")
                adm_ctrl = deployment.rendered_control("cetirun-sandbox-admission", "admission")
                portal_ctrl = deployment.rendered_control("cetirun-portal", "portal")
                self.assertEqual(json.loads(op_ctrl["env"]["CETIRUN_SANDBOX_SOURCES"])["platformConfigMapName"], "sandbox-platform-v2")
                self.assertEqual(json.loads(adm_ctrl["env"]["CETIRUN_SANDBOX_ADMISSION"])["platformConfigMapName"], "sandbox-platform-v2")
                self.assertEqual(portal_ctrl["env"]["SANDBOX_STORAGE_PLATFORM_CONFIG_MAP_NAME"], "sandbox-platform-v2")
                self.assertEqual(portal_ctrl["env"]["SANDBOX_STORAGE_PLATFORM_NAMESPACE"], config["platform"]["namespace"])

                # Tampering with rendered Portal env triggers check_infrastructure_wiring rejection.
                portal_release = "portal" if standalone else "platform"
                _, portal_container = deployment.rendered_component(portal_release, "portal")
                for entry in portal_container["env"]:
                    if entry["name"] == "SANDBOX_STORAGE_PLATFORM_CONFIG_MAP_NAME":
                        entry["value"] = ""
                with self.assertRaisesRegex(ValueError, "Operator, Sandbox admission and active Portal platformConfigMapName settings must match"):
                    deployment.check_infrastructure_wiring()

                # Conflicting sandboxStorage in input is rejected before render.
                bad = copy.deepcopy(raw)
                target_bad = bad["portal"]["values"] if standalone else bad["platform"]["values"]["cetirun-portal"]
                target_bad["sandboxStorage"] = {"platformConfigMapName": "wrong-platform"}
                with self.assertRaisesRegex(ValueError, "conflicts with the selected Operator platform source"):
                    _published.DEPLOY.infrastructure_configuration(bad, self.lock, scratch / "bad")

        # Published configuration also aligns platformConfigMapName across Operator, admission, and Portal.
        with tempfile.TemporaryDirectory() as temporary:
            scratch = Path(temporary)
            pub_raw = copy.deepcopy(self.base)
            pub_op = pub_raw["platform"]["values"]["cetirun-operator"]
            pub_op["sandboxAdmission"]["podsEnabled"] = True
            pub_op["sandboxSources"] = {
                "enabled": True,
                "nativeExecution": True,
                "bootstrapOwnedPrerequisites": True,
                "platformConfigMapName": "sandbox-platform-v2",
            }
            _, pub_values, _ = _published.DEPLOY.published_configuration(pub_raw, self.lock, scratch)
            self.assertEqual(pub_values["platform"]["cetirun-portal"]["sandboxStorage"]["platformConfigMapName"], "sandbox-platform-v2")


if __name__ == "__main__":
    unittest.main()
