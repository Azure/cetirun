# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Offline regression coverage for retained storage and repeated preflights."""

import copy
import json
import shutil
import unittest
from unittest.mock import patch

from scripts.tests.test_full_deployment import DEPLOY, DeploymentFixture


class ToolchainTests(unittest.TestCase):
    def test_supported_skew_and_managed_server_suffix(self):
        deployment = DEPLOY.Deployment({}, {}, None)
        for minor in ("36", "37", "38"):
            versions = {"clientVersion": {"major": "1", "minor": minor},
                        "serverVersion": {"major": "1", "minor": "37+"}}
            with self.subTest(minor=minor), patch.object(deployment, "kubectl", return_value=json.dumps(versions)):
                deployment.check_kubectl_version()

    def test_rejects_skew_old_server_and_missing_or_invalid_versions(self):
        cases = (("1", "31", "1", "37", "one-minor skew"),
                 ("1", "39", "1", "37", "one-minor skew"),
                 ("2", "37", "1", "37", "one-minor skew"),
                 ("1", "36", "1", "36", "1.37 or newer"),
                 ("1", "invalid", "1", "37", "parseable"),
                 ("1", "37", "1", "37garbage", "parseable"))
        deployment = DEPLOY.Deployment({}, {}, None)
        for cm, cn, sm, sn, error in cases:
            versions = {"clientVersion": {"major": cm, "minor": cn}, "serverVersion": {"major": sm, "minor": sn}}
            with self.subTest(versions=versions), patch.object(deployment, "kubectl", return_value=json.dumps(versions)):
                with self.assertRaisesRegex(ValueError, error):
                    deployment.check_kubectl_version()
        with patch.object(deployment, "kubectl", return_value='{"serverVersion":{"major":"1","minor":"37"}}'):
            with self.assertRaisesRegex(ValueError, "parseable"):
                deployment.check_kubectl_version()


@unittest.skipUnless(shutil.which("helm"), "requires existing Helm")
class ArtifactPreflightTests(DeploymentFixture, unittest.TestCase):
    def test_infrastructure_retains_private_approvals_without_requiring_registry_access(self):
        deployment = self.deployment()
        deployment.execute()  # Seed only the synthetic cluster's installed state.
        deployment.writes.clear()
        deployment.commands.clear()
        deployment.verified_image_digests.clear()
        approvals = deployment.values["platform"]["cetirun-operator"]["customRuntime"]["approvedImages"]
        original = copy.deepcopy(approvals)
        deployment.fail = approvals[0]
        deployment.config["_infrastructureOnly"] = True
        deployment.preflight()
        inspections = [command[-1] for command in deployment.commands
                       if command[:4] == ["docker", "buildx", "imagetools", "inspect"]]
        self.assertTrue(inspections)
        self.assertFalse(set(approvals) & set(inspections))
        self.assertEqual(approvals, original)
        self.assertFalse(deployment.writes)
        # Full deployment still verifies runtime candidates.
        deployment.config["_infrastructureOnly"] = False
        with self.assertRaisesRegex(ValueError, "Synthetic failure"):
            deployment.preflight()
        # Infrastructure artifacts remain required, including on repeat checks.
        deployment.config["_infrastructureOnly"] = True
        deployment.verified_image_digests.clear()
        deployment.fail = inspections[0]
        with self.assertRaisesRegex(ValueError, "Synthetic failure"):
            deployment.preflight()
        self.assertFalse(deployment.writes)

    def test_incompatible_kubectl_stops_before_artifact_checks_or_writes(self):
        deployment = self.deployment()
        original = deployment.kubectl

        def kubectl(*args, input_text=None):
            if args[0] == "version":
                return json.dumps({"clientVersion": {"major": "1", "minor": "31"},
                                   "serverVersion": {"major": "1", "minor": "37"}})
            return original(*args, input_text=input_text)

        with patch.object(deployment, "kubectl", side_effect=kubectl):
            with self.assertRaisesRegex(ValueError, "one-minor skew"):
                deployment.execute()
        self.assertFalse(deployment.writes)
        self.assertFalse(any(cmd[0] == "docker" for cmd in deployment.commands))

    def test_only_successful_immutable_inspections_are_reused(self):
        deployment = self.deployment()
        deployment.preflight()
        first = list(deployment.commands)
        deployment.commands.clear()
        deployment.preflight()
        immutable = lambda commands: [cmd[-1] for cmd in commands
            if cmd[:4] == ["docker", "buildx", "imagetools", "inspect"] and "@sha256:" in cmd[-1]]
        mutable = lambda commands: [cmd for cmd in commands if
            (cmd[:4] == ["docker", "buildx", "imagetools", "inspect"] and "@sha256:" not in cmd[-1])
            or cmd[:3] == ["helm", "show", "chart"]]
        self.assertTrue(immutable(first))
        self.assertEqual(immutable(deployment.commands), [])
        self.assertEqual(mutable(first), mutable(deployment.commands))
        self.assertTrue(any(cmd[4:6] == ["config", "view"] for cmd in deployment.commands))
        reference = "registry.example.com/changed@sha256:" + "b" * 64
        deployment.fail = reference
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "Synthetic failure"):
                deployment.inspect_image(reference)
        self.assertNotIn(reference, deployment.verified_image_digests)
        deployment.fail = ""
        deployment.inspect_image(reference)
        self.assertIn(reference, deployment.verified_image_digests)
        deployment.fail = "config view"
        with self.assertRaisesRegex(ValueError, "Synthetic failure"):
            deployment.preflight()
        self.assertFalse(deployment.writes)


@unittest.skipUnless(shutil.which("helm"), "requires existing Helm")
class RetainedPostgresqlTests(DeploymentFixture, unittest.TestCase):
    def retained(self):
        self.config["platform"]["postgresqlStorage"] = {"mode": "retain-default", "storageClassName": "default"}
        self.config["platform"]["values"]["cetirun-ai-gateway"]["postgresql"]["bundled"]["persistence"]["storageClass"] = ""
        deployment = self.deployment()
        namespace, release = (deployment.config["platform"][key] for key in ("namespace", "release"))
        deployment.installed.add(release)
        deployment.existing_releases.add("platform")
        for doc in deployment.documents["platform"]:
            if doc["kind"] == "Secret":
                secret_name = doc["metadata"]["name"]
                deployment.objects[("secret", namespace, secret_name)] = {"uid": "uid-" + secret_name, "annotations": {
                    "meta.helm.sh/release-name": release, "meta.helm.sh/release-namespace": namespace}}
                deployment.keys[(namespace, secret_name)] = set(doc.get("data", {}))
        name, claim = "cetirun-ai-gateway-postgresql", "data-cetirun-ai-gateway-postgresql-0"
        templates = copy.deepcopy(next(doc for doc in deployment.documents["platform"]
            if doc["kind"] == "StatefulSet" and doc["metadata"]["name"] == name)["spec"]["volumeClaimTemplates"])
        templates[0]["metadata"]["creationTimestamp"] = None
        templates[0]["spec"]["volumeMode"] = "Filesystem"
        templates[0]["status"] = {"phase": "Pending"}
        self.state = {"templates": templates,
            "spec": {**copy.deepcopy(templates[0]["spec"]), "storageClassName": "default", "volumeName": "retained-volume"},
            "phase": "Bound", "binding": {"name": claim, "namespace": namespace, "uid": "claim-uid"}, "class": "default"}
        objects = {
            ("statefulset", namespace, name): {"uid": "database-uid", "annotations": {
                "meta.helm.sh/release-name": release, "meta.helm.sh/release-namespace": namespace}},
            ("persistentvolumeclaim", namespace, claim): {"uid": "claim-uid"},
            ("secret", namespace, name): {"uid": "password-uid", "annotations": {
                "meta.helm.sh/release-name": release, "meta.helm.sh/release-namespace": namespace}},
            ("persistentvolume", "", "retained-volume"): {"uid": "volume-uid"},
            ("storageclass", "", "default"): {"uid": "class-uid"},
        }
        deployment.objects.update(objects)
        deployment.keys[(namespace, name)] = {"password", "database-url"}
        original = deployment.selected_fields

        def fields(kind, name, selected, namespace=""):
            if kind == "StatefulSet" and selected == ("spec.volumeClaimTemplates",):
                return [json.dumps(self.state["templates"])]
            if kind == "PersistentVolumeClaim" and selected == ("spec", "status.phase"):
                return [json.dumps(self.state["spec"]), self.state["phase"]]
            if kind == "PersistentVolume" and selected == ("spec.claimRef", "spec.storageClassName"):
                return [json.dumps(self.state["binding"]), self.state["class"]]
            return original(kind, name, selected, namespace)

        self.addCleanup(patch.stopall)
        patch.object(deployment, "selected_fields", side_effect=fields).start()
        return deployment

    def test_explicit_mode_preserves_omitted_template_class_and_checks_actual_class(self):
        deployment = self.retained()
        self.assertNotIn("storageClassName", self.state["templates"][0]["spec"])
        self.assertIn(("StorageClass", "", "default", ""), deployment.references())
        self.assertNotIn(("StorageClass", "", "", ""), deployment.references())
        deployment.preflight()
        deployment.check_retained_postgresql()
        self.assertFalse(deployment.writes)

    def test_blank_class_requires_explicit_retention_inputs(self):
        self.retained()
        cases = (None, {}, {"mode": "retain-default"}, {"mode": "auto", "storageClassName": "default"},
                 {"mode": "retain-default", "storageClassName": ""})
        for storage in cases:
            with self.subTest(storage=storage):
                config = copy.deepcopy(self.config)
                config["platform"]["postgresqlStorage"] = storage
                with self.assertRaises(ValueError):
                    self.configure(config)
        self.config["platform"]["values"]["cetirun-ai-gateway"]["postgresql"]["bundled"]["persistence"]["storageClass"] = "default"
        with self.assertRaisesRegex(ValueError, "explicit empty"):
            self.configure(self.config)

    def test_api_populated_pvc_type_metadata_does_not_change_storage(self):
        deployment = self.retained()
        template = self.state["templates"][0]
        template.update(apiVersion="v1", kind="PersistentVolumeClaim")
        original = copy.deepcopy(self.state)
        deployment.check_retained_postgresql()
        self.assertEqual(self.state, original)
        self.assertFalse(deployment.writes)
        for field, value in (("apiVersion", "unexpected/v1"), ("kind", "UnexpectedClaim")):
            old = template[field]
            template[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "immutable storage change"):
                deployment.check_retained_postgresql()
            template[field] = old
        self.assertFalse(deployment.writes)

    def test_claim_template_and_bound_volume_changes_are_rejected(self):
        deployment = self.retained()
        initial = copy.deepcopy(self.state)
        changes = (("templates.0.spec.storageClassName", "default"),
                   ("templates.0.spec.resources.requests.storage", "99Gi"),
                   ("templates.0.metadata.annotations", {"unexpected": "change"}),
                   ("spec.storageClassName", "other"), ("spec.accessModes", ["ReadWriteMany"]),
                   ("spec.resources.requests.storage", "99Gi"), ("phase", "Pending"),
                   ("binding.uid", "replacement"), ("class", "other"))
        for path, value in changes:
            with self.subTest(path=path):
                self.state = copy.deepcopy(initial)
                target = self.state
                parts = path.split(".")
                for part in parts[:-1]:
                    target = target[int(part)] if isinstance(target, list) else target[part]
                target[parts[-1]] = value
                with self.assertRaisesRegex(ValueError, "Retained PostgreSQL"):
                    deployment.check_retained_postgresql()
                self.assertFalse(deployment.writes)

    def test_identities_are_pinned_across_preflight_and_upgrade(self):
        deployment = self.retained()
        deployment.check_retained_postgresql()
        keys = [key for key in deployment.objects if key[0] in
                ("statefulset", "persistentvolumeclaim", "persistentvolume", "secret", "storageclass")
                and deployment.objects[key]["uid"] in ("database-uid", "claim-uid", "volume-uid", "password-uid", "class-uid")]
        self.assertEqual(len(keys), 5)
        for key in keys:
            with self.subTest(kind=key[0]):
                original = deployment.objects[key]["uid"]
                deployment.objects[key]["uid"] = "replacement"
                with self.assertRaisesRegex(ValueError, "Retained PostgreSQL"):
                    deployment.upgrade("platform")
                self.assertFalse(deployment.writes)
                deployment.objects[key]["uid"] = original

    def test_missing_and_foreign_storage_fail_before_any_upgrade(self):
        deployment = self.retained()
        key = next(key for key in deployment.objects if key[0] == "statefulset")
        metadata = deployment.objects.pop(key)
        with self.assertRaisesRegex(ValueError, "existing, non-terminating"):
            deployment.upgrade("platform")
        metadata["annotations"]["meta.helm.sh/release-name"] = "another-release"
        deployment.objects[key] = metadata
        with self.assertRaisesRegex(ValueError, "another release"):
            deployment.upgrade("platform")
        self.assertFalse(deployment.writes)

    def test_retention_cannot_adopt_orphaned_storage_as_a_new_release(self):
        deployment = self.retained()
        deployment.installed.clear()
        with self.assertRaisesRegex(ValueError, "existing platform Helm release"):
            deployment.preflight()
        self.assertFalse(deployment.writes)

    def test_retention_rejects_uninstalled_or_superseded_release_history(self):
        deployment = self.retained()
        original = deployment.helm
        release = deployment.config["platform"]["release"]
        for status in ("uninstalled", "superseded", "uninstalling"):
            with self.subTest(status=status):
                def helm(*args):
                    if args[0] == "list" and args[args.index("--filter") + 1] == "^" + release + "$":
                        return json.dumps([{"name": release, "status": status}])
                    return original(*args)

                with patch.object(deployment, "helm", side_effect=helm):
                    with self.assertRaisesRegex(ValueError, "deployed or failed"):
                        deployment.preflight()
                self.assertFalse(deployment.writes)

    def test_storage_is_rechecked_after_helm_returns(self):
        deployment = self.retained()
        deployment.check_retained_postgresql()
        key = next(key for key in deployment.objects if key[0] == "persistentvolume")

        def replace_volume(*args):
            deployment.objects[key]["uid"] = "replaced-during-upgrade"
            return ""

        with patch.object(deployment, "helm", side_effect=replace_volume) as helm:
            with self.assertRaisesRegex(ValueError, "identity or storage changed"):
                deployment.upgrade("platform")
        helm.assert_called_once()
        self.assertNotIn("--force", helm.call_args.args)

    def test_replacement_during_storage_read_is_rejected(self):
        deployment = self.retained()
        original = deployment.selected_fields
        key = next(key for key in deployment.objects if key[0] == "statefulset")

        def replace_statefulset(*args):
            result = original(*args)
            deployment.objects[key]["uid"] = "replaced-during-read"
            return result

        with patch.object(deployment, "selected_fields", side_effect=replace_statefulset):
            with self.assertRaisesRegex(ValueError, "identity changed while checking"):
                deployment.check_retained_postgresql()
        self.assertIsNone(deployment.retained_database_pin)
        self.assertFalse(deployment.writes)


@unittest.skipUnless(shutil.which("helm"), "requires existing Helm")
class InfrastructureAdmissionTests(DeploymentFixture, unittest.TestCase):
    def installed(self):
        deployment = self.deployment()
        deployment.execute()  # Synthetic API only; creates the real rendered registrations.
        deployment.writes.clear()
        deployment.config["_infrastructureOnly"] = True
        return deployment

    def test_existing_controls_skip_coordination_without_an_owned_portal(self):
        deployment = self.installed()
        deployment.values["platform"]["cetirun-portal"]["enabled"] = False
        deployment.documents["platform"] = [doc for doc in deployment.documents["platform"]
                                             if doc.get("metadata", {}).get("name") != "cetirun-portal"]
        with patch.object(deployment, "current_control", wraps=deployment.current_control) as current:
            deployment.check_existing_controls()
        self.assertFalse(any(call.args[0] == "cetirun-portal" for call in current.call_args_list))
        self.assertFalse(deployment.writes)

    def test_server_only_and_partial_registration_sets_fail_before_writes(self):
        deployment = self.installed()
        objects = copy.deepcopy(deployment.objects)
        bases = {("validatingwebhookconfiguration", "", "cetirun-sandbox-admission"),
                 ("mutatingwebhookconfiguration", "", "cetirun-sandbox-admission")}
        webhooks = {key for key in objects if key[0] in ("validatingwebhookconfiguration", "mutatingwebhookconfiguration")}
        retained_sets = [set()]
        retained_sets += [{key} for key in bases]
        retained_sets.append(webhooks - bases)
        for retained in retained_sets:
            with self.subTest(retained=retained):
                deployment.objects = {key: copy.deepcopy(value) for key, value in objects.items()
                                      if key not in webhooks or key in retained}
                with self.assertRaisesRegex(ValueError, "installed admission registrations"):
                    deployment.preflight()
                self.assertFalse(deployment.enforced)
                self.assertFalse(deployment.writes)
        deployment.objects = objects
        deployment.preflight()
        self.assertTrue(deployment.enforced)
        self.assertFalse(deployment.writes)

    def test_candidate_must_keep_enforcement_and_both_rendered_registrations(self):
        deployment = self.installed()
        admission = deployment.values["platform"]["cetirun-operator"]["sandboxAdmission"]
        admission["enforce"] = False
        with self.assertRaisesRegex(ValueError, "rendered admission enforcement"):
            deployment.preflight()
        admission["enforce"] = True
        documents = deployment.documents["platform"]
        for kind in ("ValidatingWebhookConfiguration", "MutatingWebhookConfiguration"):
            with self.subTest(kind=kind):
                deployment.documents["platform"] = [doc for doc in documents if not (
                    doc.get("kind") == kind and doc["metadata"]["name"] == "cetirun-sandbox-admission")]
                with self.assertRaisesRegex(ValueError, "rendered admission registrations"):
                    deployment.preflight()
                self.assertFalse(deployment.writes)
        deployment.documents["platform"] = documents
        deployment.preflight()

    def test_registered_webhooks_require_correct_service_trust_and_rules(self):
        deployment = self.installed()
        for kind in ("validatingwebhookconfiguration", "mutatingwebhookconfiguration"):
            key = (kind, "", "cetirun-sandbox-admission")
            original = copy.deepcopy(deployment.live[key])
            mutations = [lambda hook: hook.update(name="unrelated.example.com"),
                         lambda hook: hook.update(failurePolicy="Ignore"),
                         lambda hook: hook.update(rules=[]),
                         lambda hook: hook["rules"][0].update(resources=["unrelated"]),
                         lambda hook: hook["rules"][0].update(scope="Namespaced"),
                         lambda hook: hook["clientConfig"]["service"].update(namespace="other"),
                         lambda hook: hook["clientConfig"]["service"].update(path="/unrelated"),
                         lambda hook: hook["clientConfig"].update(caBundle="different-ca"),
                         lambda hook: hook.update(objectSelector={"matchLabels": {"skip": "true"}}),
                         lambda hook: hook.setdefault("matchConditions", []).append({"name": "skip", "expression": "false"}),
                         lambda hook: hook.update(matchPolicy="Exact")]
            for index, mutate in enumerate(mutations):
                with self.subTest(kind=kind, mutation=index):
                    deployment.live[key] = copy.deepcopy(original)
                    mutate(deployment.live[key]["webhooks"][0])
                    with self.assertRaisesRegex(ValueError, "admission registration"):
                        deployment.preflight()
                    self.assertFalse(deployment.writes)
            deployment.live[key] = original
            hook = deployment.live[key]["webhooks"][0]
            hook.pop("matchPolicy", None)  # Kubernetes defaults to Equivalent.
            hook.update(objectSelector={}, namespaceSelector={})
            hook["matchConditions"].reverse()  # Conditions are an unordered conjunction.
        deployment.preflight()
        self.assertFalse(deployment.writes)

    def test_namespace_selector_does_not_filter_cluster_scoped_governance(self):
        deployment = self.installed()
        for kind in ("validatingwebhookconfiguration", "mutatingwebhookconfiguration"):
            hook = deployment.live[(kind, "", "cetirun-sandbox-admission")]["webhooks"][0]
            self.assertTrue(all(rule["scope"] == "Cluster" for rule in hook["rules"]))
            # Hosted clusters can add namespace exclusions; unlike an object
            # selector, these do not filter Agent/Team/Sandbox/Policy CRDs.
            hook["namespaceSelector"] = {"matchExpressions": [
                {"key": "example.com/managed-namespace", "operator": "DoesNotExist"}]}
        deployment.preflight()
        self.assertTrue(deployment.enforced)
        self.assertFalse(deployment.writes)


class StorageClassPreflightTests(DeploymentFixture, unittest.TestCase):
    def _seed_sc(self, deployment, name, *, uid=None, provisioner="disk.csi.azure.com", terminating=False, register_driver=True):
        sc_uid = uid or f"uid-{name}"
        meta = {"name": name, "uid": sc_uid}
        if terminating:
            meta["deletionTimestamp"] = "2026-12-20T00:00:00Z"
        deployment.objects[("storageclass", "", name)] = dict(meta)
        deployment.live[("storageclass", "", name)] = {
            "apiVersion": "storage.k8s.io/v1",
            "kind": "StorageClass",
            "metadata": dict(meta),
            "provisioner": provisioner,
        }
        if register_driver:
            deployment.live[("csidriver", "", provisioner)] = {
                "apiVersion": "storage.k8s.io/v1",
                "kind": "CSIDriver",
                "metadata": {"name": provisioner, "uid": f"uid-{provisioner}"},
            }

    def _seed_nfs_csi(self, deployment, *, controller_ready=1, node_ready=2):
        deployment.live[("deployment", "kube-system", "csi-nfs-controller")] = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "csi-nfs-controller", "namespace": "kube-system", "uid": "uid-nfs-ctrl"},
            "status": {"readyReplicas": controller_ready},
        }
        deployment.live[("daemonset", "kube-system", "csi-nfs-node")] = {
            "apiVersion": "apps/v1",
            "kind": "DaemonSet",
            "metadata": {"name": "csi-nfs-node", "namespace": "kube-system", "uid": "uid-nfs-node"},
            "status": {"numberReady": node_ready},
        }

    def test_terminating_storageclass_and_missing_or_terminating_csidriver_fail_closed(self):
        deployment = self.deployment(name="sc-terminating")
        deployment.live[("storageclass", "", "example-home")]["metadata"]["deletionTimestamp"] = "2026-12-20T00:00:00Z"
        with self.assertRaisesRegex(ValueError, "Required StorageClass is terminating: example-home"):
            deployment.preflight()
        self.assertFalse(deployment.writes)

        deployment.live[("storageclass", "", "example-home")]["metadata"].pop("deletionTimestamp")
        deployment.live.pop(("csidriver", "", "disk.csi.azure.com"))
        with self.assertRaisesRegex(ValueError, "Required CSIDriver is not registered: disk.csi.azure.com"):
            deployment.preflight()

        deployment.live[("csidriver", "", "disk.csi.azure.com")] = {
            "apiVersion": "storage.k8s.io/v1",
            "kind": "CSIDriver",
            "metadata": {"name": "disk.csi.azure.com", "uid": "uid-disk", "deletionTimestamp": "2026-12-20T00:00:00Z"},
        }
        with self.assertRaisesRegex(ValueError, "Required CSIDriver is terminating: disk.csi.azure.com"):
            deployment.preflight()
        self.assertFalse(deployment.writes)

    def test_platform_json_available_pools_registrations_pins_and_nfs_csi_readiness(self):
        config = copy.deepcopy(self.config)
        config.pop("sharedSkills", None)
        operator = config["platform"]["values"]["cetirun-operator"]
        operator["sandboxAdmission"]["podsEnabled"] = True
        operator["sandboxSources"] = {
            "enabled": True,
            "nativeExecution": True,
            "bootstrapOwnedPrerequisites": True,
            "platformConfigMapName": "sandbox-platform",
        }
        config["platform"]["values"].setdefault("cetirun-portal", {})["sandboxStorage"] = {
            "defaultStorageClassName": "portal-default-sc",
        }
        deployment = self.deployment(config, name="sc-platform-nfs")
        self._seed_sc(deployment, "portal-default-sc", uid="uid-portal-default", provisioner="disk.csi.azure.com")
        self._seed_sc(deployment, "flex-nfs-site-a", uid="uid-flex-nfs-a", provisioner="nfs.csi.k8s.io")
        self._seed_sc(deployment, "kata-home-sc", uid="uid-kata-home", provisioner="disk.csi.azure.com")

        # Include an Available=false pool pointing at a missing/broken StorageClass pin to verify
        # disabled pools never block healthy targets (#813 alignment), plus Available=true default
        # registration and Available=true Flex NFS pool.
        platform_doc = {
            "version": "v2",
            "registrations": {
                "kata": {"Available": True, "allowedHomeStorageClasses": ["kata-home-sc"]},
                "disabled-type": {"Available": False, "allowedHomeStorageClasses": ["missing-disabled-reg-sc"]},
            },
            "platforms": {},
            "runtimeClasses": {},
            "pools": {
                "flex-site-a": {
                    "type": "container",
                    "registration": {"Available": True},
                    "allowedHomeStorageClasses": ["flex-nfs-site-a"],
                },
                "flex-site-b": {
                    "type": "container",
                    "registration": {"Available": False},
                    "allowedHomeStorageClasses": ["missing-disabled-pool-sc"],
                },
            },
            "storageClasses": {
                "flex-nfs-site-a": {"UID": "uid-flex-nfs-a", "Provisioner": "nfs.csi.k8s.io"},
                "kata-home-sc": {"UID": "uid-kata-home", "Provisioner": "disk.csi.azure.com"},
                "missing-disabled-pool-sc": {"UID": "bad-uid", "Provisioner": "nfs.csi.k8s.io"},
            },
        }
        pns = config["platform"]["namespace"]
        deployment.live[("configmap", pns, "sandbox-platform")] = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "sandbox-platform", "namespace": pns, "uid": "uid-sandbox-platform"},
            "data": {"platform.json": json.dumps(platform_doc)},
        }

        # Missing NFS CSI controller fails closed before install.
        with self.assertRaisesRegex(ValueError, "csi-nfs-controller is not Ready"):
            deployment.preflight()

        # Ready controller + 0-ready node DaemonSet fails closed.
        self._seed_nfs_csi(deployment, controller_ready=1, node_ready=0)
        with self.assertRaisesRegex(ValueError, "csi-nfs-node has no Ready replicas"):
            deployment.preflight()

        # Both NFS CSI workloads Ready -> preflight succeeds even with no sharedSkills & disabled broken pool!
        self._seed_nfs_csi(deployment, controller_ready=1, node_ready=2)
        deployment.preflight()
        self.assertNotIn(("storageclass", "", "example-skills"), deployment.objects)
        self.assertFalse(deployment.writes)

        # UID pin drift on an Available=true StorageClass fails closed.
        deployment.live[("storageclass", "", "flex-nfs-site-a")]["metadata"]["uid"] = "drifted-uid"
        with self.assertRaisesRegex(ValueError, "UID drifted-uid does not match platform.json pin uid-flex-nfs-a"):
            deployment.preflight()

        # Provisioner pin drift fails closed.
        deployment.live[("storageclass", "", "flex-nfs-site-a")]["metadata"]["uid"] = "uid-flex-nfs-a"
        deployment.live[("storageclass", "", "flex-nfs-site-a")]["provisioner"] = "disk.csi.azure.com"
        with self.assertRaisesRegex(ValueError, "provisioner disk.csi.azure.com does not match platform.json pin nfs.csi.k8s.io"):
            deployment.preflight()

    def _sandbox_enabled_deployment(self, name):
        config = copy.deepcopy(self.config)
        operator = config["platform"]["values"]["cetirun-operator"]
        operator["sandboxAdmission"]["podsEnabled"] = True
        operator["sandboxSources"] = {
            "enabled": True,
            "nativeExecution": True,
            "bootstrapOwnedPrerequisites": True,
            "platformConfigMapName": "sandbox-platform",
        }
        return self.deployment(config, name=name), config["platform"]["namespace"]

    def _set_platform_cm(self, deployment, namespace, *, data=None, binary_data=None, terminating=False):
        meta = {"name": "sandbox-platform", "namespace": namespace, "uid": "uid-sandbox-platform"}
        if terminating:
            meta["deletionTimestamp"] = "2026-12-21T00:00:00Z"
        cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta}
        if data is not None:
            cm["data"] = data
        if binary_data is not None:
            cm["binaryData"] = binary_data
        deployment.objects[("configmap", namespace, "sandbox-platform")] = dict(meta)
        deployment.live[("configmap", namespace, "sandbox-platform")] = cm

    def test_only_the_active_portal_default_is_checked(self):
        deployment, _ = self._sandbox_enabled_deployment("sc-portal")
        umbrella = deployment.values["platform"]["cetirun-portal"]
        umbrella["sandboxStorage"]["defaultStorageClassName"] = "bundled-home"
        with self.assertRaisesRegex(ValueError, "Required StorageClass is missing: bundled-home"):
            deployment.check_storage_classes()

        umbrella["enabled"] = False
        deployment.check_storage_classes()
        deployment.values["portal"] = {"sandboxStorage": {"defaultStorageClassName": "standalone-home"}}
        with self.assertRaisesRegex(ValueError, "Required StorageClass is missing: standalone-home"):
            deployment.check_storage_classes()
        self._seed_sc(deployment, "standalone-home")
        deployment.check_storage_classes()
        self.assertFalse(deployment.writes)

    def test_disabled_operator_does_not_require_sandbox_sources(self):
        deployment, namespace = self._sandbox_enabled_deployment("sc-disabled-operator")
        deployment.values["platform"]["cetirun-operator"]["enabled"] = False
        deployment.live.pop(("configmap", namespace, "sandbox-platform"))
        deployment.check_storage_classes()
        self.assertNotIn(("ConfigMap", namespace, "sandbox-platform", ""), deployment.references())
        self.assertFalse(deployment.writes)

    def test_malformed_selectors_fail_before_writes_without_probing_disabled_classes(self):
        deployment, namespace = self._sandbox_enabled_deployment("sc-selectors")
        document = {
            "version": "v2", "platforms": {}, "runtimeClasses": {},
            "registrations": {
                "kata": {"Available": True, "allowedHomeStorageClasses": ["example-home"]},
                "gvisor": {"allowedHomeStorageClasses": ["disabled-home"]},
            },
            "storageClasses": {
                "example-home": {"UID": "uid-example-home", "Provisioner": "disk.csi.azure.com"},
                "disabled-home": {"UID": "uid-disabled", "Provisioner": "disk.csi.azure.com"},
            },
        }
        deployment.fail = "get storageclass disabled-home"
        self._set_platform_cm(deployment, namespace, data={"platform.json": json.dumps(document)})
        deployment.preflight()
        document["pools"] = {"flex": {"type": "container", "registration": {"Available": False},
                                      "allowedHomeStorageClasses": ["disabled-home"]}}
        self._set_platform_cm(deployment, namespace, data={"platform.json": json.dumps(document)})
        deployment.preflight()

        for path, value, error in (
            ("unexpected", {}, "unsupported fields"),
            ("pools", None, "null"),
            ("registrations.gvisor.Available", "true", "Available must be a boolean"),
            ("registrations.gvisor.Available", None, "null"),
            ("pools.flex.registration.Available", 1, "Available must be a boolean"),
            ("pools.flex.registration.Available", None, "null"),
            ("pools.flex.registration.allowedHomeStorageClasses", None, "null"),
            ("registrations.gvisor.Capabilities.homeAccessModes", [None], "null"),
        ):
            with self.subTest(path=path, value=value):
                malformed = copy.deepcopy(document)
                DEPLOY.set_value(malformed, path, value)
                self._set_platform_cm(deployment, namespace, data={"platform.json": json.dumps(malformed)})
                with self.assertRaisesRegex(ValueError, error):
                    deployment.preflight()
                self.assertFalse(deployment.writes)

    def test_unrestricted_available_default_registration_requires_all_approved_storage_classes(self):
        deployment, pns = self._sandbox_enabled_deployment("sc-unrestricted-default")
        # An Available=true default registration omitting allowedHomeStorageClasses can use any
        # approved StorageClass in storageClasses (LookupResult.AllowsHomeStorageClass).
        # Even when no other deployment input names "kata-only-pinned-sc", deleting or recreating
        # it must fail preflight.
        unrestricted_doc = {
            "version": "v1",
            "registrations": {"kata": {"Available": True}},
            "platforms": {},
            "runtimeClasses": {},
            "storageClasses": {
                "kata-only-pinned-sc": {"UID": "uid-kata-only", "Provisioner": "disk.csi.azure.com"},
            },
        }
        self._set_platform_cm(deployment, pns, data={"platform.json": json.dumps(unrestricted_doc)})

        # Deleted approved StorageClass fails closed.
        with self.assertRaisesRegex(ValueError, "Required StorageClass is missing: kata-only-pinned-sc"):
            deployment.preflight()

        # Recreated approved StorageClass with new UID fails closed.
        self._seed_sc(deployment, "kata-only-pinned-sc", uid="uid-recreated", provisioner="disk.csi.azure.com")
        with self.assertRaisesRegex(ValueError, "UID uid-recreated does not match platform.json pin uid-kata-only"):
            deployment.preflight()

        # Matching live StorageClass passes (and unrelated deployment refs need no platform.json pins).
        self._seed_sc(deployment, "kata-only-pinned-sc", uid="uid-kata-only", provisioner="disk.csi.azure.com")
        deployment.preflight()
        self.assertFalse(deployment.writes)

        # Contrast: an Available=true default registration with an EXPLICIT allowedHomeStorageClasses
        # stays scoped strictly to its own listed class and ignores an unrelated missing class.
        scoped_doc = {
            "version": "v2",
            "registrations": {"kata": {"Available": True, "allowedHomeStorageClasses": ["kata-only-pinned-sc"]}},
            "platforms": {},
            "runtimeClasses": {},
            "pools": {
                "disabled-pool": {
                    "type": "container",
                    "registration": {"Available": False},
                    "allowedHomeStorageClasses": ["unrelated-missing-sc"],
                },
            },
            "storageClasses": {
                "kata-only-pinned-sc": {"UID": "uid-kata-only", "Provisioner": "disk.csi.azure.com"},
                "unrelated-missing-sc": {"UID": "uid-unrelated", "Provisioner": "disk.csi.azure.com"},
            },
        }
        self._set_platform_cm(deployment, pns, data={"platform.json": json.dumps(scoped_doc)})
        deployment.preflight()
        self.assertFalse(deployment.writes)

    def test_enabled_sandbox_sources_require_readable_platform_json_and_complete_sandbox_pins(self):
        deployment, pns = self._sandbox_enabled_deployment("sc-strict-platform-cm")

        # 1. Valid empty inventories (v1 and v2) pass without requiring platform.json pins for
        #    unrelated deployment StorageClass references (example-home, example-database, example-skills).
        for empty_doc in (
            {"version": "v1", "registrations": {}, "platforms": {}, "runtimeClasses": {}, "storageClasses": {}},
            {"version": "v2", "registrations": {}, "platforms": {}, "pools": {}, "runtimeClasses": {}, "storageClasses": {}},
        ):
            with self.subTest(empty_version=empty_doc["version"]):
                self._set_platform_cm(deployment, pns, data={"platform.json": json.dumps(empty_doc)})
                deployment.preflight()
                self.assertFalse(deployment.writes)

        # 2. Terminating ConfigMap, missing/blank/binary/malformed/incomplete platform.json all fail closed.
        empty_v1 = json.dumps({"version": "v1", "registrations": {}, "platforms": {}, "runtimeClasses": {}, "storageClasses": {}})
        self._set_platform_cm(deployment, pns, data={"platform.json": empty_v1}, terminating=True)
        with self.assertRaisesRegex(ValueError, "Required Sandbox platform ConfigMap is terminating"):
            deployment.preflight()

        bad_cm_cases = (
            ("missing-key", {"other.json": "{}"}, None, "must supply platform.json as text data"),
            ("blank-text", {"platform.json": "   \n"}, None, "must be nonempty UTF-8 JSON"),
            ("binary-data", {"platform.json": empty_v1}, {"platform.json": "e30="}, "must supply platform.json as text data"),
            ("invalid-json", {"platform.json": "{not-json"}, None, "is invalid JSON"),
            ("duplicate-key", {"platform.json": '{"version":"v1","version":"v1","registrations":{},"platforms":{},"runtimeClasses":{},"storageClasses":{}}'}, None, "duplicate JSON key"),
            ("missing-storageClasses-map", {"platform.json": json.dumps({"version": "v1", "registrations": {}, "platforms": {}, "runtimeClasses": {}})}, None, "requires storageClasses object"),
            ("v1-with-pools", {"platform.json": json.dumps({"version": "v1", "registrations": {}, "platforms": {}, "pools": {}, "runtimeClasses": {}, "storageClasses": {}})}, None, "named pools require platform version v2"),
            ("empty-explicit-allowlist", {"platform.json": json.dumps({"version": "v2", "registrations": {"kata": {"Available": True, "allowedHomeStorageClasses": []}}, "platforms": {}, "runtimeClasses": {}, "storageClasses": {}})}, None, "requires at least one approved HOME StorageClass"),
        )
        for label, cm_data, cm_bin, pattern in bad_cm_cases:
            with self.subTest(bad_cm=label):
                self._set_platform_cm(deployment, pns, data=cm_data, binary_data=cm_bin)
                with self.assertRaisesRegex(ValueError, pattern):
                    deployment.preflight()
                self.assertFalse(deployment.writes)

        # 3. Explicitly listed HOME StorageClass with a healthy live StorageClass + CSIDriver still
        #    fails closed when missing from storageClasses or missing UID or Provisioner pin.
        self._seed_sc(deployment, "healthy-pool-sc", uid="uid-healthy-pool", provisioner="disk.csi.azure.com")
        base_pool_doc = {
            "version": "v2",
            "registrations": {},
            "platforms": {},
            "runtimeClasses": {},
            "pools": {
                "pool-a": {
                    "type": "container",
                    "registration": {"Available": True},
                    "allowedHomeStorageClasses": ["healthy-pool-sc"],
                },
            },
            "storageClasses": {},
        }
        for pin_label, storage_classes, pattern in (
            ("missing-pin-entry", {}, "missing its pin in platform.json storageClasses"),
            ("missing-uid", {"healthy-pool-sc": {"Provisioner": "disk.csi.azure.com"}}, "requires non-empty UID and Provisioner pins"),
            ("missing-provisioner", {"healthy-pool-sc": {"UID": "uid-healthy-pool"}}, "requires non-empty UID and Provisioner pins"),
            ("blank-uid", {"healthy-pool-sc": {"UID": " ", "Provisioner": "disk.csi.azure.com"}}, "requires non-empty UID and Provisioner pins"),
            ("unknown-pin-field", {"healthy-pool-sc": {"UID": "uid-healthy-pool", "Provisioner": "disk.csi.azure.com", "extra": "x"}}, "unsupported fields"),
        ):
            with self.subTest(bad_pin=pin_label):
                doc = copy.deepcopy(base_pool_doc)
                doc["storageClasses"] = storage_classes
                self._set_platform_cm(deployment, pns, data={"platform.json": json.dumps(doc)})
                with self.assertRaisesRegex(ValueError, pattern):
                    deployment.preflight()
                self.assertFalse(deployment.writes)

        # Complete pin + healthy live StorageClass passes.
        good_doc = copy.deepcopy(base_pool_doc)
        good_doc["storageClasses"] = {"healthy-pool-sc": {"UID": "uid-healthy-pool", "Provisioner": "disk.csi.azure.com"}}
        self._set_platform_cm(deployment, pns, data={"platform.json": json.dumps(good_doc)})
        deployment.preflight()
        self.assertFalse(deployment.writes)


if __name__ == "__main__":
    unittest.main()
