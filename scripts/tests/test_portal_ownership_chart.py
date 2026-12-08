# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Offline checks for the internal Portal ownership transport."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(shutil.which("helm"), "requires Helm")
class PortalOwnershipChartTests(unittest.TestCase):
    def render(self, enabled=None, identity=None, cloud="AzureCloud", admins=None, sessions=None, upgrade=False):
        istio = {"host": "portal.example.com", "gatewayNamespace": "test-ingress", "gatewayServiceAccount": "test-gateway"}
        if enabled is not None:
            istio["internalAuthMTLS"] = enabled
        return subprocess.run(
            ["helm", "template", "owner-test", str(ROOT / "app/cetirun-portal/chart"),
             "--namespace", "test-platform", "--values", "-", *(["--is-upgrade"] if upgrade else [])],
            input=json.dumps({
                "cloud": cloud,
                "istio": istio,
                "features": {"agentIdentityEnabled": False, "agentToolsEnabled": False},
                "admins": admins or {},
                **({"instanceSessions": sessions} if sessions is not None else {}),
                "agentIdentity": identity if identity is not None else {
                    "tenantId": "11111111-1111-1111-1111-111111111111",
                    "portalClientId": "22222222-2222-2222-2222-222222222222",
                },
            }),
            text=True, capture_output=True, timeout=30,
            env={**os.environ, "KUBECONFIG": os.devnull, "HELM_REGISTRY_CONFIG": os.devnull},
        )

    def test_cloud_reaches_portal_verifier(self):
        for cloud in ("AzureCloud", "AzureChinaCloud"):
            with self.subTest(cloud=cloud):
                result = self.render(cloud=cloud)
                self.assertEqual(result.returncode, 0, result.stderr)
                objects = [x for x in yaml.safe_load_all(result.stdout) if x]
                deployment = next(x for x in objects if x["kind"] == "Deployment")
                env = {item["name"]: item.get("value") for item in
                       deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
                self.assertEqual(env["AZURE_CLOUD"], cloud)
                self.assertIn("ENTRA_TENANT_ID", env)
                self.assertIn("PORTAL_OIDC_CLIENT_ID", env)

    def test_browser_authorization_can_watch_agents_without_expanding_other_resources(self):
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        objects = [x for x in yaml.safe_load_all(result.stdout) if x]
        role = next(x for x in objects if x["kind"] == "ClusterRole")
        agents = next(rule for rule in role["rules"] if rule["resources"] == ["agents"])
        self.assertTrue({"get", "list", "watch"}.issubset(agents["verbs"]))
        secrets = next(rule for rule in role["rules"] if rule["resources"] == ["secrets"])
        self.assertNotIn("watch", secrets["verbs"])

    def test_unsupported_cloud_is_rejected(self):
        result = self.render(cloud="unknown")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cloud must be AzureCloud or AzureChinaCloud", result.stderr)

    def test_mtls_requires_gateway_principal_on_internal_port(self):
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        objects = [x for x in yaml.safe_load_all(result.stdout) if x]
        peer = next(x for x in objects if x["kind"] == "PeerAuthentication")["spec"]
        self.assertEqual(peer["mtls"], {"mode": "STRICT"})
        self.assertNotIn("portLevelMtls", peer)
        policy = next(x for x in objects if x["kind"] == "AuthorizationPolicy")["spec"]
        self.assertEqual(policy["rules"], [{"from": [{"source": {
            "principals": ["cluster.local/ns/test-ingress/sa/test-gateway"],
        }}]}])
        self.assertTrue(any(x["kind"] == "NetworkPolicy" for x in objects))

    def test_explicit_owner_verification_does_not_depend_on_agent_features_or_mtls(self):
        for mtls in (None, True, False):
            with self.subTest(mtls=mtls):
                result = self.render(mtls)
                self.assertEqual(result.returncode, 0, result.stderr)
                objects = [x for x in yaml.safe_load_all(result.stdout) if x]
                deployment = next(x for x in objects if x["kind"] == "Deployment")
                env = {item["name"]: item.get("value") for item in
                       deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
                self.assertEqual(env["FEATURE_AGENT_IDENTITY_ENABLED"], "false")
                self.assertEqual(env["FEATURE_AGENT_TOOLS_ENABLED"], "false")
                self.assertEqual(env["ENTRA_TENANT_ID"], "11111111-1111-1111-1111-111111111111")
                self.assertEqual(env["PORTAL_OIDC_CLIENT_ID"], "22222222-2222-2222-2222-222222222222")

    def test_rejects_partial_owner_verification_identity(self):
        for mtls in (None, True, False):
            for field in ("tenantId", "portalClientId"):
                with self.subTest(mtls=mtls, field=field):
                    identity = {"tenantId": "test-tenant", "portalClientId": "test-client"}
                    identity[field] = ""
                    result = self.render(mtls, identity)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"agentIdentity.{field} is required", result.stderr)

    def test_legacy_mode_preserves_alias_only_port(self):
        result = self.render(False, {})
        self.assertEqual(result.returncode, 0, result.stderr)
        objects = [x for x in yaml.safe_load_all(result.stdout) if x]
        peer = next(x for x in objects if x["kind"] == "PeerAuthentication")["spec"]
        self.assertEqual(peer["portLevelMtls"], {8081: {"mode": "DISABLE"}})
        policy = next(x for x in objects if x["kind"] == "AuthorizationPolicy")["spec"]
        self.assertIn({"to": [{"operation": {"ports": ["8081"]}}]}, policy["rules"])
        deployment = next(x for x in objects if x["kind"] == "Deployment")
        env = {item["name"] for item in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertNotIn("ENTRA_TENANT_ID", env)
        self.assertNotIn("PORTAL_OIDC_CLIENT_ID", env)

    def test_mtls_setting_rejects_non_boolean(self):
        result = self.render("false")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("istio.internalAuthMTLS must be a boolean", result.stderr)

    def test_admin_object_ids_are_separate_from_legacy_aliases(self):
        owner = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        result = self.render(admins={"objectIDs": [owner], "aliases": ["alice"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        objects = [x for x in yaml.safe_load_all(result.stdout) if x]
        admins = next(x for x in objects if x["kind"] == "ConfigMap" and x["metadata"]["name"].endswith("-admins"))
        self.assertEqual(admins["data"]["objectIDs"].splitlines(), [owner])
        self.assertEqual(admins["data"]["aliases"].splitlines(), ["alice"])
        deployment = next(x for x in objects if x["kind"] == "Deployment")
        env = {item["name"]: item.get("value") for item in
               deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["ADMIN_OBJECT_IDS_FILE"], "/etc/cetirun-portal/admins/objectIDs")

    def test_a_changed_admin_list_restarts_the_portal(self):
        # The Portal reads its administrators when it starts, so another list needs new Pods.
        def checksum(admins):
            result = self.render(admins=admins)
            self.assertEqual(result.returncode, 0, result.stderr)
            deployment = next(x for x in yaml.safe_load_all(result.stdout) if x and x["kind"] == "Deployment")
            return deployment["spec"]["template"]["metadata"]["annotations"]["checksum/admins"]

        owner = {"objectIDs": ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"]}
        self.assertEqual(checksum(owner), checksum(dict(owner)))
        for other in ({"objectIDs": ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"]},
                      {"objectIDs": []}, {"objectIDs": ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"], "aliases": ["alice"]}):
            with self.subTest(other=other):
                self.assertNotEqual(checksum(owner), checksum(other))

    def test_admin_object_ids_reject_names_and_incomplete_ids(self):
        for value in ("alice", "alice@example.com", "", "not-a-uuid", 42):
            with self.subTest(value=value):
                result = self.render(admins={"objectIDs": [value]})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("admins.objectIDs must contain Entra object UUIDs", result.stderr)

    def test_instance_session_store_is_separate_ephemeral_and_network_restricted(self):
        # An existing deployment can add the dedicated store on its first upgrade.
        result = self.render(upgrade=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        objects = [x for x in yaml.safe_load_all(result.stdout) if x]
        store = next(x for x in objects if x["kind"] == "Deployment" and x["metadata"]["name"].endswith("-instance-sessions"))
        name = store["metadata"]["name"]
        spec = store["spec"]["template"]["spec"]
        self.assertEqual(store["spec"]["strategy"], {"type": "Recreate"})
        self.assertFalse(spec["automountServiceAccountToken"])
        args = spec["containers"][0]["args"]
        self.assertEqual(args[args.index("--appendonly") + 1], "no")
        self.assertEqual(args[args.index("--save") + 1], "")
        self.assertIn("noeviction", args)
        self.assertFalse(any(x["kind"] == "PersistentVolumeClaim" for x in objects))
        policy = next(x for x in objects if x["kind"] == "NetworkPolicy" and x["metadata"]["name"] == name)["spec"]
        self.assertEqual(policy["ingress"][0]["ports"], [{"port": 6379, "protocol": "TCP"}])
        self.assertEqual(len(policy["ingress"]), 1)
        self.assertIn("podSelector", policy["ingress"][0]["from"][0])
        secret = next(x for x in objects if x["kind"] == "Secret" and x["metadata"]["name"] == name)
        self.assertIn("password", secret["data"])
        portal = next(x for x in objects if x["kind"] == "Deployment" and x["metadata"]["name"] != name)
        env = {e["name"]: e for e in portal["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["INSTANCE_SESSION_REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"], {"name": name, "key": "password"})
        self.assertIn(name, env["INSTANCE_SESSION_REDIS_URL"]["value"])

    def test_external_instance_store_requires_separate_secret_and_disables_bundle(self):
        settings = {"bundled": {"enabled": False}, "redisURL": "rediss://sessions.example.com:6379/0"}
        result = self.render(sessions=settings)
        self.assertNotEqual(result.returncode, 0)
        settings["existingSecret"] = "instance-session-credentials"
        result = self.render(sessions=settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        objects = [x for x in yaml.safe_load_all(result.stdout) if x]
        self.assertFalse(any(x["metadata"]["name"].endswith("-instance-sessions") for x in objects))
        portal = next(x for x in objects if x["kind"] == "Deployment")
        env = {e["name"]: e for e in portal["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["INSTANCE_SESSION_REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"], settings["existingSecret"])
