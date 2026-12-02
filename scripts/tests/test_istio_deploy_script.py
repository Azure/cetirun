# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Offline black-box checks for the standalone Istio deployment helper."""

import base64
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "infra/istio/deploy.sh"


class IstioDeployScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="cetirun-istio-script-")
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "calls.log"
        self.cert, self.key = self._certificate("*.apps.example.invalid", 2)
        self.portal_cert = self.root / "portal.crt"
        self.portal_key = self.root / "portal.key"
        shutil.copyfile(self.cert, self.portal_cert)
        shutil.copyfile(self.key, self.portal_key)
        self._write_stubs()

    def tearDown(self):
        self.tmp.cleanup()

    def _certificate(self, san, days):
        cert, key = self.root / "instance.crt", self.root / "instance.key"
        subprocess.run([
            shutil.which("openssl"), "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-subj", "/CN=synthetic.invalid", "-addext", f"subjectAltName=DNS:{san}",
            "-days", str(days), "-keyout", str(key), "-out", str(cert),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return cert, key

    def _write(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def _write_stubs(self):
        real_openssl = shutil.which("openssl")
        real_jq = shutil.which("jq")
        self._write("kubectl", r'''#!/usr/bin/env bash
set -euo pipefail
printf 'kubectl %s\n' "$*" >> "$FAKE_LOG"
if [[ "$*" == *"config current-context"* ]]; then echo ci; exit 0; fi
if [[ "$*" == *"get secret"* ]]; then
  case "${FAKE_SECRET_MODE}" in
    missing) exit 0 ;;
    wrong-type) [[ "$*" == *"jsonpath"* ]] && echo Opaque || true; exit 0 ;;
    missing-key) [[ "$*" == *"jsonpath"* ]] && echo kubernetes.io/tls || true; [[ "$*" == *"tls.crt"* ]] && cat "$FAKE_CERT_B64"; exit 0 ;;
  esac
  if [[ "$*" == *"jsonpath"* ]]; then echo kubernetes.io/tls; else
    if [[ "$*" == *"tls.crt"* ]]; then cat "$FAKE_CERT_B64"; else echo present; fi
  fi
  exit 0
fi
if [[ "$*" == *"get authorizationpolicy cetirun-auth-instance"* ]]; then
  if [[ "${FAKE_POLICY_READ_FAILURE:-}" == 1 ]]; then exit 1; fi
  [[ "${FAKE_LEGACY_POLICY:-}" == 1 ]] && echo authorizationpolicy.security.istio.io/cetirun-auth-instance
  exit 0
fi
if [[ "$*" == *"get pods"*"istiod"* ]]; then echo rev1; exit 0; fi
if [[ "$*" == *"get configmap"* ]]; then exit 0; fi
if [[ "$*" == *"create --filename"* || "$*" == *"patch configmap"* || "$*" == *"rollout status"* ]]; then exit 0; fi
exit 0
''')
        self._write("helm", r'''#!/usr/bin/env bash
set -euo pipefail
printf 'helm %s\n' "$*" >> "$FAKE_LOG"
if [[ "$*" == *"get values"* ]]; then echo '{"authPolicy":{"adminAliases":[]}}'; fi
exit 0
''')
        self._write("jq", f'''#!/usr/bin/env bash
exec {real_jq} "$@"
''')
        self._write("openssl", f'''#!/usr/bin/env bash
if [[ "${{FAKE_FUTURE_CERT:-}}" == 1 && "$*" == *"-startdate"* ]]; then
  echo 'notBefore=Jan  1 00:00:00 2099 GMT'
  exit 0
fi
if [[ "${{FAKE_EXPIRED_CERT:-}}" == 1 && "$*" == *"-enddate"* ]]; then
  echo 'notAfter=Jan  1 00:00:00 2000 GMT'
  exit 0
fi
exec {real_openssl} "$@"
''')

    def _run(self, mode, *, san=None, days=2, legacy=False, future=False, expired=False, policy_error=False):
        cert = self.cert
        if san is not None or days != 2:
            cert, _ = self._certificate(san or "*.apps.example.invalid", days)
        b64 = self.root / "cert.b64"
        b64.write_text(base64.b64encode(cert.read_bytes()).decode())
        env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_SECRET_MODE": mode,
            "FAKE_CERT_B64": str(b64),
            "FAKE_LEGACY_POLICY": "1" if legacy else "",
            "FAKE_POLICY_READ_FAILURE": "1" if policy_error else "",
            "FAKE_FUTURE_CERT": "1" if future else "",
            "FAKE_EXPIRED_CERT": "1" if expired else "",
            "SKIP_AZ_VALIDATION": "1",
            "CLIENT_ID": "client-id",
            "TENANT_ID": "tenant-id",
            "ALLOWED_GROUPS": "group-id",
            "PORTAL_AUTH_SERVER_IDENTITY": "spiffe://cluster.local/ns/portal/sa/portal",
            "AKS_CLUSTER_NAME": "synthetic",
            "RESOURCE_GROUP": "synthetic-rg",
            "DOMAIN": "example.invalid",
            "KEY_VAULT_NAME": "synthetic-vault",
            "TLS_CERT_PATH": str(self.portal_cert),
            "TLS_KEY_PATH": str(self.portal_key),
            "INSTANCE_DOMAIN_SUFFIX": "apps.example.invalid",
        }
        return subprocess.run(["bash", str(SCRIPT)], env=env, text=True, capture_output=True)

    def test_missing_secret_fails_before_helm(self):
        for mode in ("missing", "wrong-type", "missing-key"):
            with self.subTest(mode=mode):
                result = self._run(mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("wildcard TLS Secret", result.stderr)
                self.assertNotIn("helm upgrade", self.log.read_text())

    def test_single_host_san_is_rejected(self):
        result = self._run("valid", san="instance.apps.example.invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not cover", result.stderr)

    def test_wrong_wildcard_san_is_rejected(self):
        result = self._run("valid", san="*.other.example.invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not cover", result.stderr)

    def test_expired_certificate_is_rejected(self):
        result = self._run("valid", expired=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expired or not yet valid", result.stderr)

    def test_future_certificate_is_rejected(self):
        result = self._run("valid", future=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expired or not yet valid", result.stderr)

    def test_legacy_policy_fails_before_helm(self):
        result = self._run("valid", legacy=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("legacy AuthorizationPolicy", result.stderr)
        self.assertNotIn("helm upgrade", self.log.read_text())

    def test_valid_secret_reaches_helm(self):
        result = self._run("valid")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("helm upgrade", self.log.read_text())

    def test_policy_read_error_fails_before_helm(self):
        result = self._run("valid", policy_error=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot check the legacy instance policy", result.stderr)
        self.assertNotIn("helm upgrade", self.log.read_text())


if __name__ == "__main__":
    unittest.main()
