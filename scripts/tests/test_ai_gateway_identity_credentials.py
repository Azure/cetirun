# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check credential conflicts with local Helm and a synthetic Kubernetes API."""

import base64
import copy
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock

import yaml


ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "app/cetirun-ai-gateway/chart"
OFFLINE_ENV = {**os.environ, "KUBECONFIG": os.devnull, "HELM_REGISTRY_CONFIG": os.devnull}
SPEC = importlib.util.spec_from_file_location("identity_deployment", ROOT / "scripts/cetirun_platform_deploy.py")
DEPLOY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DEPLOY)
AMBIENT = (
    "AZURE_CLIENT_SECRET", "AZURE_AD_TOKEN", "AZURE_USERNAME", "AZURE_PASSWORD",
    "AZURE_CLIENT_CERTIFICATE_PATH", "AZURE_CLIENT_CERTIFICATE_PASSWORD",
    "AZURE_CLIENT_SEND_CERTIFICATE_CHAIN", "AZURE_CERTIFICATE_PATH", "AZURE_CERTIFICATE_PASSWORD",
    "AZURE_CREDENTIAL", "AZURE_TOKEN_CREDENTIALS", "AZURE_SCOPE",
)
PROVIDER_KEYS = {"azure_ai": ("AZURE_AI_API_KEY",), "azure": ("AZURE_API_KEY", "AZURE_OPENAI_API_KEY")}
EXPLICIT = (
    {"api_key": "os.environ/MODEL_KEY"},
    {"azure_ad_token": "os.environ/MODEL_TOKEN"},
    {"tenant_id": "os.environ/MODEL_TENANT", "client_id": "os.environ/MODEL_CLIENT",
     "client_secret": "os.environ/MODEL_SECRET"},
    {"client_id": "os.environ/MODEL_CLIENT", "azure_username": "os.environ/MODEL_USER",
     "azure_password": "os.environ/MODEL_PASSWORD"},
)


def values(provider, credentials=None):
    return {
        "replicaCount": 1,
        "providerIdentity": {"enabled": True, "clientId": "11111111-1111-1111-1111-111111111111"},
        "providerCredentials": {"existingSecret": "provider-creds"},
        "models": [{"model_name": "example", "litellm_params": {
            "model": f"{provider}/example", "api_base": "https://models.example.com", **(credentials or {})}}],
        "auth": {"masterKey": {"existingSecret": "gateway-auth"},
                 "saltKey": {"existingSecret": "gateway-auth"},
                 "adminUI": {"passwordSecret": {"existingSecret": "gateway-auth"}}},
        "postgresql": {"bundled": {"enabled": False}, "urlSecret": {"existingSecret": "database"}},
        "redis": {"bundled": {"enabled": False}},
    }


def check_preflight(gateway, keys):
    deployment = object.__new__(DEPLOY.Deployment)
    deployment.config = {"platform": {"namespace": "default"}}
    deployment.values = {"platform": {"cetirun-ai-gateway": gateway}}
    deployment.secret_keys = Mock(return_value=set(keys))
    deployment.check_provider_identity_credentials()
    return deployment.secret_keys


class IdentityCredentialPreflightTests(unittest.TestCase):
    def test_both_providers_reject_ambient_credentials_and_selectors(self):
        for provider in PROVIDER_KEYS:
            for key in (*AMBIENT, *PROVIDER_KEYS[provider]):
                with self.subTest(provider=provider, key=key):
                    with self.assertRaisesRegex(ValueError, f"Keyless Azure.*{key}"):
                        check_preflight(values(provider), [key])

    def test_explicit_authentication_and_custom_variables_are_preserved(self):
        for provider in PROVIDER_KEYS:
            for credentials in EXPLICIT:
                with self.subTest(provider=provider, credentials=credentials):
                    gateway = values(provider, credentials)
                    before = copy.deepcopy(gateway)
                    references = [value.removeprefix("os.environ/") for value in credentials.values()
                                  if value.startswith("os.environ/")]
                    check_preflight(gateway, references).assert_not_called()
                    self.assertEqual(gateway, before)
                    gateway["models"].append(values(provider)["models"][0])
                    check_preflight(gateway, ["MODEL_KEY", "MODEL_TOKEN", "MODEL_TENANT", "MODEL_CLIENT",
                                             "MODEL_SECRET", "MODEL_USER", "MODEL_PASSWORD"])
                    with self.assertRaisesRegex(ValueError, "AZURE_CLIENT_SECRET"):
                        check_preflight(gateway, ["AZURE_CLIENT_SECRET"])

    def test_partial_authentication_does_not_bypass_the_guard(self):
        for credentials in ({"client_secret": "os.environ/MODEL_SECRET"},
                            {"client_id": "os.environ/MODEL_CLIENT", "azure_username": "os.environ/MODEL_USER"},
                            {"azure_ad_token_provider": "example.token_provider"},
                            {"api_key": ""}, {"azure_ad_token": False}):
            with self.subTest(credentials=credentials), self.assertRaisesRegex(ValueError, "AZURE_CLIENT_SECRET"):
                check_preflight(values("azure_ai", credentials), ["AZURE_CLIENT_SECRET"])

    def test_disabled_identity_and_gateway_leave_existing_credentials_alone(self):
        for field in ("identity", "gateway"):
            gateway = values("azure_ai")
            if field == "identity":
                gateway["providerIdentity"]["enabled"] = False
            else:
                gateway["enabled"] = False
            check_preflight(gateway, AMBIENT).assert_not_called()


@contextmanager
def secret_api():
    state = {"keys": [], "missing": False, "denied": False, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            state["requests"].append(path)
            status = 200
            if path == "/version":
                body = {"major": "1", "minor": "37", "gitVersion": "v1.37.0"}
            elif path == "/api":
                body = {"kind": "APIVersions", "versions": ["v1"]}
            elif path == "/apis":
                version = {"groupVersion": "apps/v1", "version": "v1"}
                body = {"kind": "APIGroupList", "groups": [
                    {"name": "apps", "versions": [version], "preferredVersion": version}]}
            elif path == "/api/v1":
                body = {"kind": "APIResourceList", "groupVersion": "v1", "resources": [
                    {"name": name, "singularName": kind.lower(), "namespaced": True,
                     "kind": kind, "verbs": ["get"]}
                    for name, kind in (("secrets", "Secret"), ("configmaps", "ConfigMap"),
                                       ("services", "Service"), ("serviceaccounts", "ServiceAccount"))]}
            elif path == "/apis/apps/v1":
                body = {"kind": "APIResourceList", "groupVersion": "apps/v1", "resources": [
                    {"name": "deployments", "singularName": "deployment", "namespaced": True,
                     "kind": "Deployment", "verbs": ["get"]}]}
            elif path == "/api/v1/namespaces/default/secrets/provider-creds" and not state["missing"] and not state["denied"]:
                body = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "provider-creds"},
                        "data": {key: base64.b64encode(b"sk-dummy-private-value").decode() for key in state["keys"]}}
            else:
                status = 403 if state["denied"] else 404
                body = {"apiVersion": "v1", "kind": "Status", "status": "Failure", "code": status,
                        "reason": "Forbidden" if status == 403 else "NotFound", "message": "synthetic lookup failure"}
            encoded = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


@unittest.skipUnless(shutil.which("helm"), "requires Helm")
class IdentityCredentialChartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        version = subprocess.check_output(
            ["helm", "version", "--short"], env=OFFLINE_ENV, text=True, timeout=30,
        )
        if not version.startswith(("v3.", "v4.")):
            raise RuntimeError("AI Gateway chart tests require Helm 3 or 4")
        cls.helm3 = version.startswith("v3.")

    def render(self, gateway, *, server=None, upgrade=False):
        with tempfile.TemporaryDirectory(prefix="cetirun-identity-chart-") as temporary:
            root = Path(temporary)
            source = root / "values.yaml"
            source.write_text(yaml.safe_dump(gateway))
            command = ["helm", "template", "identity-test", str(CHART), "-f", str(source)]
            if server:
                kubeconfig = root / "kubeconfig.yaml"
                kubeconfig.write_text(yaml.safe_dump({
                    "apiVersion": "v1", "kind": "Config", "current-context": "synthetic",
                    "clusters": [{"name": "synthetic", "cluster": {"server": server}}],
                    "contexts": [{"name": "synthetic", "context": {"cluster": "synthetic", "user": "synthetic"}}],
                    "users": [{"name": "synthetic", "user": {}}],
                }))
                kubeconfig.chmod(0o600)
                # Helm 3 needs --validate for resource discovery in addition to
                # --dry-run=server for lookup. Helm 4 rejects the combination.
                command.extend(["--kubeconfig", str(kubeconfig), "--dry-run=server", "--disable-openapi-validation"])
                if self.helm3:
                    command.append("--validate")
            if upgrade:
                command.append("--is-upgrade")
            return subprocess.run(command, text=True, capture_output=True, check=False, timeout=30, env=OFFLINE_ENV)

    def assert_conflict(self, result, key):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Keyless Azure", result.stderr)
        self.assertIn(key, result.stderr)
        self.assertNotIn("sk-dummy-private-value", result.stderr + result.stdout)

    def test_inline_secret_rejects_all_ambient_authentication_inputs(self):
        for provider in PROVIDER_KEYS:
            for key in (*AMBIENT, *PROVIDER_KEYS[provider]):
                with self.subTest(provider=provider, key=key):
                    gateway = values(provider)
                    gateway["providerCredentials"] = {"inline": {key: "sk-dummy-private-value"}}
                    self.assert_conflict(self.render(gateway), key)

    def test_existing_secret_lookup_rejects_conflicts_at_install_and_upgrade(self):
        with secret_api() as (state, server):
            for provider in PROVIDER_KEYS:
                for key in (*AMBIENT, *PROVIDER_KEYS[provider]):
                    with self.subTest(provider=provider, key=key):
                        state["keys"] = [key]
                        self.assert_conflict(self.render(values(provider), server=server), key)
                state["keys"] = ["AZURE_CLIENT_SECRET"]
                self.assert_conflict(self.render(values(provider), server=server, upgrade=True), "AZURE_CLIENT_SECRET")
            self.assertIn("/api/v1/namespaces/default/secrets/provider-creds", state["requests"])

    def test_live_missing_or_unreadable_secret_fails_while_offline_render_remains_available(self):
        gateway = values("azure_ai")
        offline = self.render(gateway)
        self.assertEqual(offline.returncode, 0, offline.stderr)
        with secret_api() as (state, server):
            state["missing"] = True
            for upgrade in (False, True):
                with self.subTest(upgrade=upgrade):
                    state["requests"].clear()
                    missing = self.render(gateway, server=server, upgrade=upgrade)
                    self.assertIn("/api/v1/namespaces/default/secrets/provider-creds", state["requests"])
                    self.assertNotEqual(missing.returncode, 0)
                    self.assertIn("requires existing provider Secret", missing.stderr)
            state["missing"], state["denied"] = False, True
            denied = self.render(gateway, server=server)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("synthetic lookup failure", denied.stderr)

    def test_existing_secret_preserves_mixed_identity_and_service_principal_routes(self):
        credentials = EXPLICIT[2]
        with secret_api() as (state, server):
            state["keys"] = [value.removeprefix("os.environ/") for value in credentials.values()]
            for provider in PROVIDER_KEYS:
                for upgrade in (False, True):
                    with self.subTest(provider=provider, upgrade=upgrade):
                        gateway = values(provider, credentials)
                        other = values(provider)["models"][0]
                        other["model_name"] = "identity-model"
                        gateway["models"].append(other)
                        result = self.render(gateway, server=server, upgrade=upgrade)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        config = next(doc for doc in yaml.safe_load_all(result.stdout)
                                      if doc and doc["kind"] == "ConfigMap" and "config.yaml" in doc.get("data", {}))
                        rendered = yaml.safe_load(config["data"]["config.yaml"])["model_list"]
                        self.assertEqual([entry["litellm_params"] for entry in rendered],
                                         [entry["litellm_params"] for entry in gateway["models"]])
            self.assertIn("/api/v1/namespaces/default/secrets/provider-creds", state["requests"])

    def test_explicit_and_mixed_credentials_keep_their_original_references(self):
        for provider in PROVIDER_KEYS:
            for credentials in EXPLICIT:
                for mixed in (False, True):
                    with self.subTest(provider=provider, credentials=credentials, mixed=mixed):
                        gateway = values(provider, credentials)
                        if mixed:
                            other = values(provider)["models"][0]
                            other["model_name"] = "identity-model"
                            gateway["models"].append(other)
                        keys = [value.removeprefix("os.environ/") for value in credentials.values()
                                if value.startswith("os.environ/")]
                        gateway["providerCredentials"] = {"inline": {key: "sk-dummy-private-value" for key in keys}}
                        result = self.render(gateway)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        config = next(doc for doc in yaml.safe_load_all(result.stdout)
                                      if doc and doc["kind"] == "ConfigMap" and "config.yaml" in doc.get("data", {}))
                        rendered = yaml.safe_load(config["data"]["config.yaml"])["model_list"]
                        self.assertEqual([entry["litellm_params"] for entry in rendered],
                                         [entry["litellm_params"] for entry in gateway["models"]])

    def test_complete_service_principal_keeps_its_default_secret_reference(self):
        credentials = {"tenant_id": "22222222-2222-2222-2222-222222222222",
                       "client_id": "33333333-3333-3333-3333-333333333333",
                       "client_secret": "os.environ/AZURE_CLIENT_SECRET"}
        for provider in PROVIDER_KEYS:
            with self.subTest(provider=provider):
                gateway = values(provider, credentials)
                check_preflight(gateway, ["AZURE_CLIENT_SECRET"]).assert_not_called()
                gateway["providerCredentials"] = {"inline": {"AZURE_CLIENT_SECRET": "sk-dummy-private-value"}}
                result = self.render(gateway)
                self.assertEqual(result.returncode, 0, result.stderr)
                config = next(doc for doc in yaml.safe_load_all(result.stdout)
                              if doc and doc["kind"] == "ConfigMap" and "config.yaml" in doc.get("data", {}))
                params = yaml.safe_load(config["data"]["config.yaml"])["model_list"][0]["litellm_params"]
                self.assertEqual(params, gateway["models"][0]["litellm_params"])

    def test_partial_authentication_does_not_bypass_inline_secret_checks(self):
        for provider in PROVIDER_KEYS:
            for credentials in ({"client_secret": "os.environ/MODEL_SECRET"},
                                {"azure_ad_token_provider": "example.token_provider"}):
                with self.subTest(provider=provider, credentials=credentials):
                    gateway = values(provider, credentials)
                    gateway["providerCredentials"] = {"inline": {"AZURE_CLIENT_SECRET": "sk-dummy-private-value"}}
                    self.assert_conflict(self.render(gateway), "AZURE_CLIENT_SECRET")

    def test_disabled_identity_leaves_ambient_credentials_available(self):
        gateway = values("azure_ai")
        gateway["providerIdentity"]["enabled"] = False
        gateway["providerCredentials"] = {"inline": {"AZURE_CLIENT_SECRET": "sk-dummy-private-value"}}
        result = self.render(gateway)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
