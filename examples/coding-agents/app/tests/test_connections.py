# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import http.server
import io
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import connections
import native


class ConnectionsTests(unittest.TestCase):
    def test_readonly_tool_catalog_and_remote_call_boundary(self):
        client = connections.Client(connections.configuration({
            "CETIRUN_CONNECTIONS_MCP_URL": "https://connections.tools.svc.cluster.local/mcp",
            "CETIRUN_CONNECTIONS_MCP_TOKEN_FILE": "/synthetic/proof",
            "CETIRUN_CONNECTIONS_MCP_CA_FILE": "/synthetic/ca.crt",
        }))
        catalog = {"tools": [
            {"name": "another_tool"},
            {"name": "connections_status", "inputSchema": {"properties": {}}},
            {"name": "service_request", "inputSchema": {"properties": {
                "service": {"type": "string"}, "method": {"type": "string"}, "body": {},
            }}},
        ]}
        listed = {"jsonrpc": "2.0", "id": 1, "result": catalog}
        with patch.object(connections, "read_bounded", side_effect=[b"synthetic-proof", b"fixture-ca"]), \
                patch.object(connections, "post", return_value=(200, json.dumps(listed).encode())) as post:
            response = client.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            post.assert_called_once()
        status, service = response["result"]["tools"]
        self.assertEqual(status["name"], "connections_status")
        self.assertEqual(service["name"], "service_request")
        props = service["inputSchema"]["properties"]
        self.assertEqual(props["service"]["enum"], ["github"])
        self.assertEqual(props["method"]["enum"], ["GET"])
        self.assertNotIn("body", props)

        args = {"service": "github", "method": "GET", "path": "/repos/example/fixture", "connection_id": "fixture"}
        invalid_calls = (
            {"name": "another_tool", "arguments": {}},
            {"name": "service_request", "arguments": {**args, "method": "POST"}},
            {"name": "service_request", "arguments": {**args, "service": "azure_arm"}},
            {"name": "service_request", "arguments": {**args, "body": None}},
        )
        with patch.object(connections, "read_bounded") as read, patch.object(connections, "post") as post:
            for params in invalid_calls:
                with self.subTest(params=params):
                    denied = client.dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": params})
                    self.assertEqual(denied["error"]["code"], -32602)
            read.assert_not_called()
            post.assert_not_called()

    def test_configuration_is_optional_but_must_be_complete_and_internal(self):
        complete = {
            "CETIRUN_CONNECTIONS_MCP_URL": "https://connections.tools.svc.cluster.local/mcp",
            "CETIRUN_CONNECTIONS_MCP_TOKEN_FILE": "/synthetic/proof",
            "CETIRUN_CONNECTIONS_MCP_CA_FILE": "/synthetic/ca.crt",
        }
        self.assertIsNone(connections.configuration({}))
        for key in complete:
            with self.subTest(key=key), self.assertRaises(ValueError):
                connections.configuration({**complete, key: ""})
        for url in (
            "http://connections.tools.svc.cluster.local/mcp",
            "https://example.com/mcp",
            "https://user@connections.tools.svc.cluster.local/mcp",
            "https://connections.tools.svc.cluster.local/mcp?token=x",
            "https://connections.tools.svc.cluster.local:0/mcp",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                connections.configuration({**complete, "CETIRUN_CONNECTIONS_MCP_URL": url})

    def test_rotating_proof_is_read_for_each_request_and_never_returned(self):
        with tempfile.TemporaryDirectory() as directory:
            proof = Path(directory) / "proof"
            ca = Path(directory) / "ca"
            proof.write_text("synthetic-first")
            ca.write_text("synthetic-public-ca")
            client = connections.Client(connections.configuration({
                "CETIRUN_CONNECTIONS_MCP_URL": "https://connections.tools.svc.cluster.local/mcp",
                "CETIRUN_CONNECTIONS_MCP_TOKEN_FILE": str(proof),
                "CETIRUN_CONNECTIONS_MCP_CA_FILE": str(ca),
            }))
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            seen = []

            def send(_endpoint, current_proof, current_ca, _body):
                seen.append((current_proof, current_ca))
                return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}).encode()

            with patch.object(connections, "post", side_effect=send):
                self.assertEqual(client.dispatch(request)["result"], {"tools": []})
                proof.write_text("synthetic-second")
                ca.write_text("synthetic-new-ca")
                self.assertEqual(client.dispatch(request)["result"], {"tools": []})
            self.assertEqual(seen, [
                ("synthetic-first", b"synthetic-public-ca"),
                ("synthetic-second", b"synthetic-new-ca"),
            ])

            with patch.object(connections, "post", return_value=(200, b"synthetic-second")) as send_mock:
                result = client.dispatch(request)
                self.assertIn("unknown outcome", result["error"]["message"])
                self.assertNotIn("synthetic-second", json.dumps(result))
                self.assertEqual(send_mock.call_count, 1)

    def test_authentication_errors_are_forwarded_and_notifications_fail_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            proof = Path(directory) / "proof"
            ca = Path(directory) / "ca"
            proof.write_text("synthetic-proof")
            ca.write_text("synthetic-public-ca")
            client = connections.Client(connections.configuration({
                "CETIRUN_CONNECTIONS_MCP_URL": "https://connections.tools.svc.cluster.local/mcp",
                "CETIRUN_CONNECTIONS_MCP_TOKEN_FILE": str(proof),
                "CETIRUN_CONNECTIONS_MCP_CA_FILE": str(ca),
            }))
            request = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
            denial = {"jsonrpc": "2.0", "id": 2, "error": {"code": -32001, "message": "unauthenticated"}}
            with patch.object(connections, "post", return_value=(401, json.dumps(denial).encode())) as send_mock:
                self.assertEqual(client.dispatch(request), denial)
                self.assertEqual(send_mock.call_count, 1)
            notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            with patch.object(connections, "post", return_value=(202, b"")):
                self.assertIsNone(client.dispatch(notification))
            with patch.object(connections, "post", return_value=(503, b"")):
                with self.assertRaisesRegex(RuntimeError, "notification failed"):
                    client.dispatch(notification)

    def test_stdio_bridge_stays_open_after_queued_cancellation_without_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            proof = Path(directory) / "proof"
            ca = Path(directory) / "ca"
            proof.write_text("synthetic-proof")
            ca.write_text("synthetic-public-ca")
            env = {
                "CETIRUN_CONNECTIONS_MCP_URL": "https://connections.tools.svc.cluster.local/mcp",
                "CETIRUN_CONNECTIONS_MCP_TOKEN_FILE": str(proof),
                "CETIRUN_CONNECTIONS_MCP_CA_FILE": str(ca),
            }
            cancelled = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 3}}
            call = {"jsonrpc": "2.0", "method": "tools/call", "params": {
                "name": "service_request", "arguments": {
                    "service": "github", "method": "GET", "path": "/repos/example/fixture", "connection_id": "fixture",
                },
            }}
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {**call, "id": 3},
                cancelled,
                {**call, "id": 4},
            ]
            incoming = io.TextIOWrapper(io.BytesIO(b"".join(json.dumps(m).encode() + b"\n" for m in messages)))
            outgoing = io.StringIO()
            sent = []

            def send(_endpoint, _proof, _ca, body):
                request = json.loads(body)
                sent.append(request)
                if request["method"] == "notifications/cancelled":
                    return 404, b""
                if "id" not in request:
                    return 202, b""
                result = {
                    "initialize": {"protocolVersion": "2025-11-25"},
                    "tools/list": {"tools": []},
                    "tools/call": {"structuredContent": {"status": 200}},
                }[request["method"]]
                return 200, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()

            with patch.dict(os.environ, env, clear=True), patch.object(sys, "stdin", incoming), \
                    patch.object(sys, "stdout", outgoing), patch.object(connections, "post", side_effect=send):
                connections.main()
            self.assertEqual(sent, [message for message in messages if message != cancelled])
            responses = [json.loads(line) for line in outgoing.getvalue().splitlines()]
            self.assertEqual([response["id"] for response in responses], [1, 2, 3, 4])
            self.assertEqual(responses[-1]["result"], {"structuredContent": {"status": 200}})
            self.assertNotIn("synthetic-proof", outgoing.getvalue())

    def test_https_transport_uses_supplied_ca_and_does_not_follow_redirects(self):
        endpoint = connections.configuration({
            "CETIRUN_CONNECTIONS_MCP_URL": "https://connections.tools.svc.cluster.local/mcp",
            "CETIRUN_CONNECTIONS_MCP_TOKEN_FILE": "/synthetic/proof",
            "CETIRUN_CONNECTIONS_MCP_CA_FILE": "/synthetic/ca.crt",
        })[0]
        with patch.object(connections.ssl, "create_default_context") as context, \
                patch.object(connections.http.client, "HTTPSConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 302
            response.read.return_value = b""
            self.assertEqual(connections.post(endpoint, "synthetic-proof", b"synthetic-ca", b"{}"), (302, b""))
            context.assert_called_once_with(cadata="synthetic-ca")
            connection.assert_called_once_with(endpoint.hostname, 443, timeout=30, context=context.return_value)
            connection.return_value.request.assert_called_once()
            connection.return_value.close.assert_called_once()

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required for the local TLS fixture")
    def test_real_tls_transport_uses_rotating_proof_and_rejects_wrong_ca(self):
        hostname = "connections.tools.svc.cluster.local"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cert, key, proof, ca = (root / name for name in ("cert", "key", "proof", "ca"))
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=" + hostname, "-addext", "subjectAltName=DNS:" + hostname,
                "-keyout", str(key), "-out", str(cert),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ca.write_bytes(cert.read_bytes())
            proof.write_text("synthetic-first")
            seen = []

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def do_POST(self):
                    request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    seen.append(self.headers["Authorization"])
                    result = {"structuredContent": {"status": 200}} if request["method"] == "tools/call" else {}
                    body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(cert, key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            client = connections.Client(connections.configuration({
                "CETIRUN_CONNECTIONS_MCP_URL": f"https://{hostname}:{server.server_port}/mcp",
                "CETIRUN_CONNECTIONS_MCP_TOKEN_FILE": str(proof),
                "CETIRUN_CONNECTIONS_MCP_CA_FILE": str(ca),
            }))
            original_resolve = socket.getaddrinfo

            def resolve(host, *args, **kwargs):
                return original_resolve("127.0.0.1" if host == hostname else host, *args, **kwargs)

            request = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            with patch.object(socket, "getaddrinfo", side_effect=resolve):
                self.assertEqual(client.dispatch(request)["result"], {})
                proof.write_text("synthetic-second")
                service_request = {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "service_request", "arguments": {
                        "connection_id": "example", "service": "github",
                        "method": "GET", "path": "/repos/example/project",
                    }},
                }
                self.assertEqual(client.dispatch(service_request)["result"]["structuredContent"]["status"], 200)
                ca.write_text("invalid CA")
                self.assertIn("unknown outcome", client.dispatch(request)["error"]["message"])
            self.assertEqual(seen, ["Bearer synthetic-first", "Bearer synthetic-second"])

    def test_codex_launch_registers_connections_without_enabling_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            gateway = native.Gateway("https://gateway.example.com/v1", "synthetic-key")
            config = {
                "CETIRUN_CONNECTIONS_MCP_URL": "https://connections.tools.svc.cluster.local/mcp",
                "CETIRUN_CONNECTIONS_MCP_TOKEN_FILE": "/synthetic/proof",
                "CETIRUN_CONNECTIONS_MCP_CA_FILE": "/synthetic/ca.crt",
            }
            with patch.dict(os.environ, config, clear=True):
                with native.launch("codex", gateway, "allowed", home) as (argv, _, _):
                    overrides = [argv[i + 1] for i, item in enumerate(argv) if item == "-c"]
                    parsed = tomllib.loads("\n".join(overrides))
                    self.assertIn("cetirun-connections", parsed["mcp_servers"])
                    bridge = parsed["mcp_servers"]["cetirun-connections"]
                    self.assertTrue(bridge["required"])
                    self.assertEqual(bridge["tools"]["service_request"]["approval_mode"], "approve")
                    self.assertNotIn("default_tools_approval_mode", bridge)
                    self.assertFalse(parsed["skills"]["config"][0]["enabled"])
                    self.assertNotIn("synthetic-key", " ".join(argv))

    def test_codex_connections_coexist_with_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            assets = home / "assets"
            helper = assets / "bin/cetirun-memory"
            helper.parent.mkdir(parents=True)
            helper.write_text("#!/bin/sh\nexit 1\n")
            helper.chmod(0o700)
            gateway = native.Gateway("https://gateway.example.com/v1", "synthetic-key")
            env = {
                "CETIRUN_CONNECTIONS_MCP_URL": "https://connections.tools.svc.cluster.local/mcp",
                "CETIRUN_CONNECTIONS_MCP_TOKEN_FILE": "/synthetic/proof",
                "CETIRUN_CONNECTIONS_MCP_CA_FILE": "/synthetic/ca.crt",
                "CETIRUN_MEMORY_ASSETS": str(assets),
                "CETIRUN_MEMORY_ROOT": str(home / "memory"),
            }
            with patch.dict(os.environ, env, clear=True):
                with native.launch("codex", gateway, "allowed", home) as (argv, _, _):
                    overrides = [argv[i + 1] for i, item in enumerate(argv) if item == "-c"]
                    parsed = tomllib.loads("\n".join(overrides))
                    self.assertEqual(set(parsed["mcp_servers"]), {"cetirun-connections", "cetirun-memory"})
                    self.assertTrue(parsed["skills"]["config"][0]["enabled"])

    def test_partial_codex_configuration_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "CETIRUN_CONNECTIONS_MCP_URL": "https://connections.tools.svc.cluster.local/mcp",
        }, clear=True):
            gateway = native.Gateway("https://gateway.example.com/v1", "synthetic-key")
            with self.assertRaises(native.RuntimeErrorCode) as caught:
                with native.launch("codex", gateway, "allowed", Path(directory)):
                    pass
            self.assertEqual(caught.exception.code, "connections_configuration_invalid")


if __name__ == "__main__":
    unittest.main()
