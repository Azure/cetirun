# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import ctypes
import ctypes.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "infra" / "istio"
ALIAS = (CHART / "templates/ingress/envoy-filter-alias.yaml").read_text()
SECURITY = (CHART / "templates/ingress/envoy-filter-security-headers.yaml").read_text()
STREAM_DURATION = (CHART / "templates/ingress/envoy-filter-stream-duration.yaml").read_text()
LUA_LIBRARY = ctypes.util.find_library("lua5.4")


class IstioGatewayIsolationTests(unittest.TestCase):
    @staticmethod
    def _call_rendered_lua(script, function, value):
        """Evaluate one pure helper from rendered Envoy Lua when liblua is available."""
        lua = ctypes.CDLL(LUA_LIBRARY)
        lua.luaL_newstate.restype = ctypes.c_void_p
        lua.luaL_openlibs.argtypes = [ctypes.c_void_p]
        lua.luaL_loadstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        lua.luaL_loadstring.restype = ctypes.c_int
        lua.lua_pcallk.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_longlong, ctypes.c_void_p]
        lua.lua_pcallk.restype = ctypes.c_int
        lua.lua_getglobal.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        lua.lua_pushstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        lua.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_size_t)]
        lua.lua_tolstring.restype = ctypes.c_char_p
        lua.lua_close.argtypes = [ctypes.c_void_p]
        state = lua.luaL_newstate()
        try:
            lua.luaL_openlibs(state)
            if lua.luaL_loadstring(state, script.encode()) != 0 or lua.lua_pcallk(state, 0, 0, 0, 0, None) != 0:
                raise AssertionError("rendered ownership Lua did not compile")
            lua.lua_getglobal(state, function.encode())
            lua.lua_pushstring(state, value.encode())
            if lua.lua_pcallk(state, 1, 1, 0, 0, None) != 0:
                raise AssertionError(f"rendered Lua helper {function} failed")
            length = ctypes.c_size_t()
            result = lua.lua_tolstring(state, -1, ctypes.byref(length))
            return result[:length.value].decode() if result else None
        finally:
            lua.lua_close(state)

    @staticmethod
    def render(*extra):
        return subprocess.run([
            "helm", "template", "cetirun-istio", str(CHART), "--namespace", "cetirun-istio",
            "--set-string", "clientId=lint-client", "--set-string", "tenantId=lint-tenant",
            "--set-string", "allowedGroups=lint-group", "--set-string", "cookieSecret=0123456789abcdef0123456789abcdef",
            "--set-string", "oauth2Proxy.sessionStore.redis.existingSecret=synthetic",
            "--set-string", "portalAuth.mtls.serverIdentity=spiffe://cluster.local/ns/synthetic/sa/portal", *extra,
        ], text=True, capture_output=True, env={**os.environ, "KUBECONFIG": os.devnull}, timeout=30)

    def test_uid_host_classifier_rejects_wrong_host_shape(self):
        self.assertIn("local INSTANCE_DOMAIN_SUFFIX", ALIAS)
        self.assertRegex(ALIAS, r'instance:match\("\^\[a-z0-9\]')
        self.assertIn('host ~= PORTAL_DOMAIN and not instance_host(authority)', ALIAS)
        self.assertIn('Forbidden: invalid instance host', ALIAS)

    def test_only_exact_get_auth_paths_bypass_instance_auth(self):
        self.assertIn('path == "/_cetirun/auth/start"', ALIAS)
        self.assertIn('path == "/_cetirun/auth/callback"', ALIAS)
        self.assertIn(') and method == "GET")', ALIAS)
        self.assertNotIn('instance-auth/logout" and method == "POST"', ALIAS)
        rendered = self.render().stdout
        policy = next(o for o in yaml.safe_load_all(rendered)
                      if o and o.get("metadata", {}).get("name") == "cetirun-auth-instance")
        rules = policy["spec"]["rules"]
        self.assertEqual(rules[1]["to"][0]["operation"]["notMethods"], ["GET"])

    def test_spoofed_identity_headers_are_stripped_before_ext_authz(self):
        for header in (
            "x-cetirun-owner-tenant-id", "x-cetirun-owner-object-id",
            "x-cetirun-instance-name", "x-cetirun-instance-uid", "x-cetirun-portal-id-token",
        ):
            self.assertIn(f'"{header}"', SECURITY)
        self.assertIn('handle:headers():replace("x-cetirun-request-host", host)', SECURITY)
        self.assertIn('handle:headers():replace("x-cetirun-request-path", path)', SECURITY)

    def test_all_set_cookie_values_are_filtered_and_normal_cookies_retained(self):
        self.assertIn('getNumValues("set-cookie")', SECURITY)
        self.assertIn('getAtIndex("set-cookie", index)', SECURITY)
        self.assertIn('headers():add("set-cookie", value)', SECURITY)
        self.assertIn('name:match("^__Host%-cetirun_")', SECURITY)
        self.assertIn('name:match("^_cetirun_oauth2[_%-]")', SECURITY)
        self.assertIn('lower:match(";%s*domain%s*=")', SECURITY)

    def test_callback_security_headers_and_application_csp_intersection(self):
        self.assertIn('handle:headers():replace("cache-control", "no-store")', SECURITY)
        self.assertIn('handle:headers():replace("referrer-policy", "no-referrer")', SECURITY)
        self.assertIn('headers():add("content-security-policy", "frame-ancestors \'none\'")', SECURITY)
        self.assertIn('local is_instance_host', SECURITY)

    def test_native_authorization_is_restored_from_pre_auth_metadata(self):
        self.assertIn('local client = client_authorization(request_handle)', ALIAS)
        self.assertIn('headers:replace("authorization", client)', ALIAS)
        self.assertIn('return instance_host(authority) and', ALIAS)
        self.assertIn('headers:remove("authorization")', ALIAS)

    def test_instance_auth_provider_and_mtls_san_render(self):
        rendered = self.render().stdout
        destination = next(o for o in yaml.safe_load_all(rendered)
                           if o and o.get("kind") == "DestinationRule")
        tls = destination["spec"]["trafficPolicy"]["portLevelSettings"][0]["tls"]
        self.assertEqual(tls["mode"], "ISTIO_MUTUAL")
        self.assertEqual(tls["subjectAltNames"], ["spiffe://cluster.local/ns/synthetic/sa/portal"])
        self.assertIn("name: cetirun-instance-auth", rendered)

    def test_instance_stream_duration_is_route_scoped(self):
        rendered = self.render().stdout
        for route in (
            "cetirun-instance-openclaw-ws", "cetirun-instance-terminal",
            "cetirun-instance-desktop", "cetirun-instance-hermes-api",
            "cetirun-instance-root",
        ):
            self.assertIn(f'name: "{route}"', rendered)
        self.assertIn("applyTo: HTTP_ROUTE", STREAM_DURATION)
        self.assertIn("max_stream_duration: 300s", STREAM_DURATION)
        self.assertNotIn("applyTo: NETWORK_FILTER", STREAM_DURATION)
        self.assertNotIn("http_connection_manager", STREAM_DURATION)
        self.assertNotIn("portal", STREAM_DURATION.lower())


if __name__ == "__main__":
    unittest.main()
