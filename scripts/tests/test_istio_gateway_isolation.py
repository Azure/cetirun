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
    def _call_rendered_lua(script, function, value=None):
        """Evaluate a rendered Envoy Lua helper with a synthetic value/fixture."""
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
            arguments = 0
            if value is not None:
                lua.lua_pushstring(state, value.encode())
                arguments = 1
            if lua.lua_pcallk(state, arguments, 1, 0, 0, None) != 0:
                raise AssertionError(f"rendered Lua helper {function} failed")
            length = ctypes.c_size_t()
            result = lua.lua_tolstring(state, -1, ctypes.byref(length))
            return result[:length.value].decode() if result else None
        finally:
            lua.lua_close(state)

    @staticmethod
    def _inline_lua(rendered, name):
        for document in yaml.safe_load_all(rendered):
            if document and document.get("kind") == "EnvoyFilter" and document.get("metadata", {}).get("name") == name:
                for patch in document["spec"]["configPatches"]:
                    config = patch.get("patch", {}).get("value", {}).get("typed_config", {})
                    if config.get("inline_code"):
                        return config["inline_code"]
        raise AssertionError(f"rendered EnvoyFilter {name} has no Lua code")

    @staticmethod
    def _header_fixture(path, host="demo-11111111-1111-1111-1111-111111111111.apps.example.com"):
        return f'''
function header_fixture()
  local values = {{
    [":path"] = {json.dumps(path)}, [":method"] = "GET",
    [":authority"] = {json.dumps(host)},
    ["authorization"] = "Bearer native-token",
    ["x-cetirun-owner-object-id"] = "spoofed",
    ["x-cetirun-owner-tenant-id"] = "spoofed",
    ["x-cetirun-portal-id-token"] = "spoofed-token",
    ["cookie"] = "__Host-cetirun_oauth2=platform; app_session=keep",
    ["set-cookie"] = {{"__Host-cetirun_oauth2=bad; Path=/", "app_session=ok; Path=/", "other=x; Domain=apps.example.com"}},
  }}
  local metadata = {{}}
  function metadata:get(key)
    return key == "cetirun" and metadata.cetirun or nil
  end
  function metadata:set(namespace, key, value)
    metadata[namespace] = metadata[namespace] or {{}}
    metadata[namespace][key] = value
  end
  local headers = {{}}
  function headers:get(name) return values[name] end
  function headers:remove(name)
    values[name] = nil
  end
  function headers:replace(name, value) values[name] = value end
  function headers:add(name, value)
    values[name] = values[name] or {{}}
    table.insert(values[name], value)
  end
  function headers:getNumValues(name)
    return values[name] and #values[name] or 0
  end
  function headers:getAtIndex(name, index)
    return values[name] and values[name][index + 1]
  end
  local stream, handle = {{}}, {{}}
  function stream:dynamicMetadata() return metadata end
  function handle:headers() return headers end
  function handle:streamInfo() return stream end
  function handle:respond(response_headers, body) values["response_status"] = response_headers[":status"] end
  function handle:httpCall(cluster, request, body, timeout)
    return {{[":status"] = "200",
      ["x-cetirun-owner-tenant-id"] = "tenant-without-uuid",
      ["x-cetirun-owner-object-id"] = "object-without-uuid",
      ["x-cetirun-instance-name"] = "demo",
      ["x-cetirun-instance-uid"] = "11111111-1111-1111-1111-111111111111"}}, ""
  end
  if security_request then security_request(handle) end
  envoy_on_request(handle)
  local cookie = values["cookie"] or ""
  local auth = values["authorization"] or ""
  local request_host = values["x-cetirun-request-host"] or ""
  local request_path = values["x-cetirun-request-path"] or ""
  return table.concat({{auth, cookie, request_host, request_path,
    values["x-cetirun-owner-object-id"] or "", values["x-cetirun-portal-id-token"] or ""}}, "\\t")
end
'''

    @staticmethod
    def _yield_scope_fixture():
        return r'''
function yield_scope_fixture()
  local values = { [":authority"] = "demo-11111111-1111-1111-1111-111111111111.apps.example.com",
    [":method"] = "GET", [":path"] = "/desktop", ["cookie"] = "__Host-cetirun_instance=session" }
  local metadata = {}
  function metadata:get(name) return metadata[name] end
  function metadata:set(namespace, name, value) metadata[namespace] = metadata[namespace] or {}; metadata[namespace][name] = value end
  local stream = {}; function stream:dynamicMetadata() return metadata end
  local current, response = nil, ""
  local function make_headers(object)
    function object:get(name) return values[name] end
    function object:remove(name) if object.stale then error("header scope expired") end; values[name] = nil end
    function object:replace(name, value) if object.stale then error("header scope expired") end; values[name] = value end
    return object
  end
  local handle = {}
  function handle:headers()
    if not current or current.stale then current = make_headers({}) end
    return current
  end
  function handle:streamInfo() return stream end
  function handle:respond(headers, body) response = headers[":status"] or "" end
  function handle:httpCall(cluster, request, body, timeout)
    current.stale = true
    return {[":status"] = "200", ["x-cetirun-owner-tenant-id"] = "tenant",
      ["x-cetirun-owner-object-id"] = "object", ["x-cetirun-instance-name"] = "demo",
      ["x-cetirun-instance-uid"] = "11111111-1111-1111-1111-111111111111"}, ""
  end
  envoy_on_request(handle)
  return table.concat({response, values["x-cetirun-owner-object-id"] or "", values["cookie"] or ""}, "\t")
end
'''

    @staticmethod
    def _denied_response_fixture():
        return r'''
function denied_response_fixture()
  local values = { [":authority"] = "demo-11111111-1111-1111-1111-111111111111.apps.example.com",
    [":method"] = "GET", [":path"] = "/desktop", ["cookie"] = "__Host-cetirun_instance=session" }
  local metadata = {}; function metadata:get(name) return metadata[name] end
  function metadata:set(namespace, name, value) metadata[namespace] = metadata[namespace] or {}; metadata[namespace][name] = value end
  local headers = {}; function headers:get(name) return values[name] end
  function headers:remove(name) values[name] = nil end
  function headers:replace(name, value) values[name] = value end
  function headers:add(name, value) values[name] = value end
  function headers:getNumValues(name) return 0 end
  function headers:getAtIndex(name, index) return nil end
  local stream, handle = {}, {}; function stream:dynamicMetadata() return metadata end
  function handle:headers() return headers end; function handle:streamInfo() return stream end
  function handle:respond(response, body) values["response-status"] = response[":status"] end
  function handle:httpCall(cluster, request, body, timeout) return {[":status"] = "403"}, "private" end
  envoy_on_request(handle); envoy_on_response(handle)
  return table.concat({values["response-status"] or "", values["cache-control"] or "", values["referrer-policy"] or ""}, "\t")
end
'''

    @staticmethod
    def _instance_auth_fixture():
        """Exercise the rendered request filter with a controllable Portal mock."""
        return r'''
function instance_auth_fixture(kind)
  local instance_name = kind == "long-name" and "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" or "demo"
  local host_name = instance_name:sub(1, 26):gsub("-+$", "")
  local host = host_name .. "-11111111-1111-1111-1111-111111111111.apps.example.com"
  local method = kind == "post" and "POST" or "GET"
  local path = kind == "bootstrap" and "/_cetirun/auth/start" or "/desktop?x=1"
  if kind == "post" then path = "/desktop" end
  if kind == "bootstrap-post" then method = "POST"; path = "/_cetirun/auth/start" end
  local values = {
    [":authority"] = host, [":method"] = method, [":path"] = path,
    ["cookie"] = "__Host-cetirun_instance=session; __Host-cetirun_family=family; _cetirun_oauth2=must-not-forward",
    ["authorization"] = "Bearer native-token", ["origin"] = "https://" .. host,
    ["sec-fetch-site"] = "same-origin", ["sec-fetch-mode"] = "navigate",
    ["sec-fetch-dest"] = "document", ["upgrade"] = "websocket",
    ["x-cetirun-owner-object-id"] = "spoofed",
    ["x-cetirun-owner-tenant-id"] = "spoofed",
  }
  local metadata = {}
  function metadata:get(name) return metadata[name] end
  function metadata:set(namespace, name, value)
    metadata[namespace] = metadata[namespace] or {}; metadata[namespace][name] = value
  end
  local headers = {}
  function headers:get(name) return values[name] end
  function headers:remove(name) values[name] = nil end
  function headers:replace(name, value) values[name] = value end
  local stream, handle, call = {}, {}, {}
  function stream:dynamicMetadata() return metadata end
  function handle:headers() return headers end
  function handle:streamInfo() return stream end
  function handle:respond(response, body)
    call.status = response[":status"] or ""; call.location = response["location"] or ""
    call.cache = response["cache-control"] or ""; call.referrer = response["referrer-policy"] or ""
  end
  function handle:httpCall(cluster, request, body, timeout)
    call.cluster = cluster; call.timeout = tostring(timeout or "")
    call.path = request[":path"] or ""; call.authority = request[":authority"] or ""
    call.cookie = request["cookie"] or ""; call.authorization = request["authorization"] or ""
    call.request_host = request["x-cetirun-request-host"] or ""
    call.request_path = request["x-cetirun-request-path"] or ""
    call.request_method = request["x-cetirun-request-method"] or ""
    call.origin = request["origin"] or ""; call.fetch = request["sec-fetch-mode"] or ""
    if kind == "exception" then error("private backend detail") end
    if kind == "timeout" then return nil, "private backend detail" end
    if kind == "missing" then return {[":status"] = "200"}, "" end
    if kind == "alias" or kind == "alias-empty" or kind == "tenant-only" or kind == "object-only" then
      local response = {[":status"] = "200", ["x-cetirun-instance-name"] = instance_name,
        ["x-cetirun-instance-uid"] = "11111111-1111-1111-1111-111111111111"}
      if kind == "alias-empty" then
        response["x-cetirun-owner-tenant-id"] = ""; response["x-cetirun-owner-object-id"] = ""
      elseif kind == "tenant-only" then response["x-cetirun-owner-tenant-id"] = "tenant"
      elseif kind == "object-only" then response["x-cetirun-owner-object-id"] = "object" end
      return response, ""
    end
    if kind == "wrong-uid" then
      return {[":status"] = "200", ["x-cetirun-owner-tenant-id"] = "tenant",
        ["x-cetirun-owner-object-id"] = "object", ["x-cetirun-instance-name"] = instance_name,
        ["x-cetirun-instance-uid"] = "22222222-2222-2222-2222-222222222222"}, ""
    end
    if kind == "unknown" then return {[":status"] = "201"}, "" end
    if kind == "redirect-good" then
      return {[":status"] = "302", ["location"] = "https://" .. host .. "/_cetirun/auth/start?return=%2Fdesktop"}, ""
    end
    if kind == "redirect-bad" then
      return {[":status"] = "302", ["location"] = "https://attacker.example/collect"}, ""
    end
    return {[":status"] = "200", ["x-cetirun-owner-tenant-id"] = "tenant-not-uuid",
      ["x-cetirun-owner-object-id"] = "object-not-uuid", ["x-cetirun-instance-name"] = instance_name,
      ["x-cetirun-instance-uid"] = "11111111-1111-1111-1111-111111111111"}, ""
  end
  envoy_on_request(handle)
  if kind == "alias" or kind == "alias-empty" then
    return table.concat({call.status or "", values["x-cetirun-owner-tenant-id"] or "",
      values["x-cetirun-owner-object-id"] or "", values["x-cetirun-instance-name"] or "",
      values["x-cetirun-instance-uid"] or ""}, "\t")
  end
  return table.concat({call.cluster or "", call.path or "", call.authority or "", call.timeout or "",
    call.cookie or "", call.authorization or "", call.request_host or "", call.request_path or "",
    call.request_method or "", call.origin or "", call.fetch or "", call.status or "", call.location or "",
    call.cache or "", call.referrer or "", values["x-cetirun-owner-object-id"] or ""}, "\t")
end
'''

    def _run_instance_auth_fixture(self, kind, *extra):
        rendered = self.render(*extra)
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        security = self._inline_lua(rendered.stdout, "cetirun-security-headers")
        alias = self._inline_lua(rendered.stdout, "cetirun-ownership-check")
        return self._call_rendered_lua(
            security + "\nsecurity_request = envoy_on_request\n" + alias + self._instance_auth_fixture(),
            "instance_auth_fixture", kind,
        ).split("\t")

    @staticmethod
    def _response_fixture(path, method="GET", host="demo-11111111-1111-1111-1111-111111111111.apps.example.com"):
        return f'''
function response_fixture()
  local values = {{
    ["set-cookie"] = {{"__Host-cetirun_oauth2=bad; Path=/", "app_session=ok; Path=/", "other=x; Domain=apps.example.com"}},
  }}
  local metadata = {{cetirun = {{path = {json.dumps(path)}, method = {json.dumps(method)}, host = {json.dumps(host)}}}}}
  function metadata:get(key) return metadata[key] end
  local headers = {{}}
  function headers:get(name) return values[name] end
  function headers:remove(name) values[name] = nil end
  function headers:replace(name, value) values[name] = value end
  function headers:add(name, value) values[name] = values[name] or {{}}; table.insert(values[name], value) end
  function headers:getNumValues(name) return values[name] and #values[name] or 0 end
  function headers:getAtIndex(name, index) return values[name] and values[name][index + 1] end
  local stream = {{}}
  function stream:dynamicMetadata() return metadata end
  local handle = {{}}
  function handle:headers() return headers end
  function handle:streamInfo() return stream end
  envoy_on_response(handle)
  local cookies = values["set-cookie"] or {{}}
  return table.concat(cookies, "\\t") .. "\\n" .. (values["cache-control"] or "") .. "\\n" .. (values["referrer-policy"] or "")
end
'''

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

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_legacy_portal_redirect_is_exact_and_drops_callback_data(self):
        rendered = self.render("--set-string", "legacyPortalDomain=old.example.com")
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        objects = [o for o in yaml.safe_load_all(rendered.stdout) if o]
        gateway = next(o for o in objects if o["kind"] == "Gateway")
        self.assertEqual(gateway["spec"]["servers"][0]["hosts"], ["example.com", "old.example.com"])
        policy = next(o for o in objects if o["metadata"]["name"] == "cetirun-auth-portal")
        self.assertEqual(policy["spec"]["rules"][0]["to"][0]["operation"]["hosts"], ["example.com"])
        script = self._inline_lua(rendered.stdout, "cetirun-ownership-check")
        script += '''
function redirect_fixture(authority)
  local values = {[":authority"] = authority, [":method"] = "POST",
    [":path"] = "/oauth2/callback?code=secret&rd=https://attacker.example",
    ["authorization"] = "Bearer synthetic", ["cookie"] = "synthetic=session"}
  local headers, handle, response = {}, {}, {}
  function headers:get(name) return values[name] end
  function headers:remove(name) values[name] = nil end
  function headers:replace(name, value) values[name] = value end
  function handle:headers() return headers end
  function handle:respond(h, body) response = h; response.body = body end
  envoy_on_request(handle)
  return table.concat({response[":status"] or "", response.location or "",
    response["cache-control"] or "", response.body or ""}, "\\t")
end
'''
        for authority in ("old.example.com", "OLD.EXAMPLE.COM:443", "old.example.com."):
            with self.subTest(authority=authority):
                result = self._call_rendered_lua(script, "redirect_fixture", authority).split("\t")
                self.assertEqual(result, ["301", "https://example.com/", "no-store", ""])
        for authority in ("old.example.com.attacker.example", "other.example.com", "old@example.com"):
            with self.subTest(authority=authority):
                self.assertTrue(self._call_rendered_lua(script, "redirect_fixture", authority).startswith("403\t"))

    def test_legacy_portal_cannot_claim_instance_or_malformed_hosts(self):
        for value in ("example.com", "apps.example.com", "demo.apps.example.com",
                      "*.example.com", "Old.example.com", "192.0.2.1", "old.example.com:443"):
            with self.subTest(value=value):
                result = self.render("--set-string", "legacyPortalDomain=" + value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("legacyPortalDomain", result.stderr)

    def test_only_exact_get_auth_paths_bypass_instance_auth(self):
        self.assertIn('path == "/_cetirun/auth/start"', ALIAS)
        self.assertIn('path == "/_cetirun/auth/callback"', ALIAS)
        self.assertIn(') and method == "GET")', ALIAS)
        self.assertNotIn('instance-auth/logout" and method == "POST"', ALIAS)
        rendered = self.render().stdout
        self.assertNotIn("name: cetirun-auth-instance", rendered)
        portal = next(o for o in yaml.safe_load_all(rendered)
                      if o and o.get("metadata", {}).get("name") == "cetirun-auth-portal")
        self.assertEqual(portal["spec"]["provider"]["name"], "oauth2-proxy")

    def test_spoofed_identity_headers_are_stripped_before_ext_authz(self):
        for header in (
            "x-cetirun-owner-tenant-id", "x-cetirun-owner-object-id",
            "x-cetirun-instance-name", "x-cetirun-instance-uid", "x-cetirun-portal-id-token",
        ):
            self.assertIn(f'"{header}"', SECURITY)
        self.assertIn('handle:headers():replace("x-cetirun-request-host", host)', SECURITY)
        self.assertIn('handle:headers():replace("x-cetirun-request-path", path)', SECURITY)

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_request_filters_strip_spoofed_headers_and_restore_native_credential(self):
        rendered = self.render().stdout
        security = self._inline_lua(rendered, "cetirun-security-headers")
        alias = self._inline_lua(rendered, "cetirun-ownership-check")
        result = self._call_rendered_lua(
            security + "\nsecurity_request = envoy_on_request\n" + alias
            + self._header_fixture("/desktop"), "header_fixture"
        ).split("\t")
        self.assertEqual(result[0], "Bearer native-token")
        self.assertEqual(result[1], "app_session=keep")
        self.assertEqual(result[2], "demo-11111111-1111-1111-1111-111111111111.apps.example.com")
        self.assertEqual(result[3], "/desktop")
        self.assertEqual(result[4:], ["object-without-uuid", ""])

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_instance_auth_sends_only_bound_metadata_and_cookies(self):
        result = self._run_instance_auth_fixture("ok")
        self.assertEqual(result[0:4], ["portal_auth_mtls_cluster", "/internal/instance-auth/check",
                                       "cetirun-portal.cetirun-portal.svc.cluster.local", "1500"])
        self.assertEqual(result[4], "__Host-cetirun_instance=session; __Host-cetirun_family=family")
        self.assertEqual(result[5], "")  # Authorization is never sent to Portal Check.
        self.assertEqual(result[6:11], [
            "demo-11111111-1111-1111-1111-111111111111.apps.example.com",
            "/desktop?x=1", "GET", "https://demo-11111111-1111-1111-1111-111111111111.apps.example.com", "navigate",
        ])
        self.assertEqual(result[11:], ["", "", "", "", "object-not-uuid"])

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_instance_auth_uses_canonical_truncated_long_name_for_host_binding(self):
        result = self._run_instance_auth_fixture("long-name")
        self.assertEqual(result[11], "")
        self.assertEqual(result[6], "a" * 26 + "-11111111-1111-1111-1111-111111111111.apps.example.com")

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_instance_auth_rejects_bad_identity_and_backend_failures(self):
        for kind in ("missing", "wrong-uid", "exception", "timeout", "unknown", "tenant-only", "object-only"):
            with self.subTest(kind=kind):
                result = self._run_instance_auth_fixture(kind)
                self.assertEqual(result[11], "503")
                self.assertEqual(result[15], "spoofed")

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_instance_auth_accepts_alias_ownership_and_removes_spoofed_entra_headers(self):
        for kind in ("alias", "alias-empty"):
            with self.subTest(kind=kind):
                self.assertEqual(self._run_instance_auth_fixture(kind),
                                 ["", "", "", "demo", "11111111-1111-1111-1111-111111111111"])

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_instance_auth_redirect_is_same_host_and_safe(self):
        good = self._run_instance_auth_fixture("redirect-good")
        self.assertEqual(good[11:15], ["302", good[12], "no-store", "no-referrer"])
        self.assertTrue(good[12].startswith("https://demo-"))
        bad = self._run_instance_auth_fixture("redirect-bad")
        self.assertEqual(bad[11:15], ["503", "", "no-store", "no-referrer"])

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_instance_auth_mtls_disabled_fails_closed_and_bootstrap_is_get_only(self):
        disabled = self._run_instance_auth_fixture("ok", "--set", "portalAuth.mtls.enabled=false")
        self.assertEqual(disabled[11:15], ["503", "", "no-store", "no-referrer"])
        self.assertEqual(disabled[0], "")
        bootstrap = self._run_instance_auth_fixture("bootstrap")
        self.assertEqual(bootstrap[11], "")
        self.assertEqual(bootstrap[0], "")
        post = self._run_instance_auth_fixture("bootstrap-post")
        self.assertEqual(post[0], "portal_auth_mtls_cluster")

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_instance_auth_refreshes_headers_after_http_call_scope_yield(self):
        rendered = self.render()
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        script = self._inline_lua(rendered.stdout, "cetirun-ownership-check") + self._yield_scope_fixture()
        result = self._call_rendered_lua(script, "yield_scope_fixture").split("\t")
        self.assertEqual(result[0], "")
        self.assertEqual(result[1], "object")

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_denied_instance_response_keeps_no_store_and_no_referrer(self):
        rendered = self.render()
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        security = self._inline_lua(rendered.stdout, "cetirun-security-headers")
        alias = self._inline_lua(rendered.stdout, "cetirun-ownership-check")
        result = self._call_rendered_lua(
            security + "\n" + alias + self._denied_response_fixture(),
            "denied_response_fixture",
        ).split("\t")
        self.assertEqual(result, ["403", "no-store", "no-referrer"])

    def test_all_set_cookie_values_are_filtered_and_normal_cookies_retained(self):
        self.assertIn('getNumValues("set-cookie")', SECURITY)
        self.assertIn('getAtIndex("set-cookie", index)', SECURITY)
        self.assertIn('headers():add("set-cookie", value)', SECURITY)
        self.assertIn('name:match("^__Host%-cetirun_")', SECURITY)
        self.assertIn('name:match("^_cetirun_oauth2[_%-]")', SECURITY)
        self.assertIn('lower:match(";%s*domain%s*=")', SECURITY)

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_response_filter_removes_platform_and_domain_cookies(self):
        script = self._inline_lua(self.render().stdout, "cetirun-security-headers")
        result = self._call_rendered_lua(
            script + self._response_fixture("/desktop"), "response_fixture"
        ).split("\n")
        self.assertEqual(result[0], "app_session=ok; Path=/")
        self.assertEqual(result[1:], ["", "strict-origin-when-cross-origin"])

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_auth_callback_keeps_cookie_exchange_and_sets_no_store(self):
        script = self._inline_lua(self.render().stdout, "cetirun-security-headers")
        result = self._call_rendered_lua(
            script + self._response_fixture("/_cetirun/auth/callback?code=synthetic"),
            "response_fixture",
        ).split("\n")
        self.assertIn("__Host-cetirun_oauth2=bad", result[0])
        self.assertEqual(result[1:], ["no-store", "no-referrer"])

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_workload_responses_under_auth_prefix_still_filter_cookies(self):
        script = self._inline_lua(self.render().stdout, "cetirun-security-headers")
        for path, method in (
            ("/_cetirun/auth/other", "GET"),
            ("/_cetirun/auth/callback/extra", "GET"),
            ("/_cetirun/auth/start", "POST"),
            ("/_cetirun/auth/callback?code=synthetic", "POST"),
            ("/_cetirun/auth/callback", "HEAD"),
        ):
            with self.subTest(path=path, method=method):
                result = self._call_rendered_lua(
                    script + self._response_fixture(path, method), "response_fixture"
                ).split("\n")
                self.assertEqual(result[0], "app_session=ok; Path=/")

    @unittest.skipUnless(LUA_LIBRARY, "requires liblua5.4")
    def test_response_filter_recognizes_gateway_host_spellings(self):
        script = self._inline_lua(self.render().stdout, "cetirun-security-headers")
        host = "demo-11111111-1111-1111-1111-111111111111.apps.example.com"
        for suffix in ("", ":443", ".", ".:443"):
            with self.subTest(suffix=suffix):
                result = self._call_rendered_lua(
                    script + self._response_fixture("/desktop", host=host.upper() + suffix),
                    "response_fixture",
                ).split("\n")
                self.assertEqual(result[0], "app_session=ok; Path=/")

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
        self.assertNotIn("metadata:\n  name: cetirun-instance-auth\n", rendered)
        self.assertIn("name: oauth2-proxy", rendered)
        self.assertIn('local PORTAL_AUTH_CLUSTER = "portal_auth_mtls_cluster"', rendered)
        self.assertIn('request_handle:httpCall(PORTAL_AUTH_CLUSTER', rendered)

    def test_instance_stream_duration_is_route_scoped(self):
        rendered = self.render().stdout
        for route in (
            "cetirun-instance-openclaw-ws", "cetirun-instance-terminal",
            "cetirun-instance-desktop", "cetirun-instance-hermes-api",
            "cetirun-instance-root",
        ):
            self.assertIn(f'name: "{route}"', rendered)
        self.assertIn("applyTo: HTTP_ROUTE", STREAM_DURATION)
        self.assertIn("route:\n            max_stream_duration:\n              max_stream_duration: 300s", STREAM_DURATION)
        self.assertNotIn("applyTo: NETWORK_FILTER", STREAM_DURATION)
        self.assertNotIn("http_connection_manager", STREAM_DURATION)
        self.assertNotIn("portal", STREAM_DURATION.lower())


if __name__ == "__main__":
    unittest.main()
