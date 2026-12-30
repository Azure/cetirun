# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import base64
import configparser
from contextlib import redirect_stderr
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import os
from pathlib import Path
from queue import SimpleQueue
import runpy
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

CHART = Path(__file__).resolve().parents[1]


class DesktopReadinessTests(unittest.TestCase):
    def setUp(self):
        self.upgrade = 101
        self.invalid_accept = False
        self.frame = b"\x82\x0cRFB 003.008\n"
        self.cdp = b'{"Browser":"synthetic"}'
        self.release = threading.Event()
        self.close_frame = None
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path in ("/desktop/", "/json/version"):
                    body = fixture.cdp if self.path == "/json/version" else b"<html></html>"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if (self.path != "/desktop/websockify" or self.headers.get("Upgrade") != "websocket"
                        or self.headers.get("Sec-WebSocket-Version") != "13"):
                    self.send_error(400)
                    return
                self.close_connection = True
                key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                digest = hashlib.sha1(key.encode("ascii"), usedforsecurity=False).digest()
                accept = base64.b64encode(digest).decode("ascii")
                self.send_response(fixture.upgrade)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", "invalid" if fixture.invalid_accept else accept)
                self.end_headers()
                if fixture.frame is None:
                    fixture.release.wait(timeout=5)
                else:
                    self.wfile.write(fixture.frame)
                    if fixture.close_frame is not None:
                        fixture.close_frame.put(self.rfile.read(8))

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.release.set)

    def probe(self):
        connect = socket.create_connection

        def local(address, *args, **kwargs):
            host, port = address
            self.assertEqual(host, "127.0.0.1")
            if port == 5900:
                # A direct VNC connection works even when websockify cannot forward.
                peer, backend = socket.socketpair()
                with backend:
                    backend.sendall(b"RFB 003.008\n")
                return peer
            self.assertIn(port, (6080, 18800))
            return connect(self.server.server_address, *args, **kwargs)

        output = io.StringIO()
        with patch("socket.create_connection", local), redirect_stderr(output), self.assertRaises(SystemExit) as result:
            runpy.run_path(str(CHART / "configs/desktop-ingress-probe.py"), run_name="__main__")
        self.diagnostic = output.getvalue()
        return result.exception.code

    def test_requires_valid_websocket_upgrade(self):
        self.upgrade = 200
        self.assertEqual(self.probe(), 1)
        self.upgrade = 101
        self.invalid_accept = True
        self.assertEqual(self.probe(), 1)
        self.assertIn("WebSocket", self.diagnostic)

    def test_requires_complete_binary_vnc_banner(self):
        for frame in (b"", b"\x88\x00", b"\x81\x0cRFB 003.008\n", b"\x82\x0cRFB ", b"\x82\x0cnot a banner"):
            with self.subTest(frame=frame):
                self.frame = frame
                self.assertEqual(self.probe(), 1)

    def test_stalled_forwarding_fails_before_kubelet_timeout_then_recovers(self):
        self.frame = None
        start = time.monotonic()
        self.assertEqual(self.probe(), 1)
        self.assertLess(time.monotonic() - start, 4)
        self.assertIn("websockify", self.diagnostic)
        self.release.set()
        self.frame = b"\x82\x04RFB \x82\x08003.008\n"
        self.assertEqual(self.probe(), 0)

    def test_healthy_vnc_still_requires_cdp(self):
        self.assertEqual(self.probe(), 0)
        self.cdp = b"[]"
        self.assertEqual(self.probe(), 1)

    def test_successful_probe_closes_websocket_normally(self):
        self.close_frame = SimpleQueue()
        self.assertEqual(self.probe(), 0)
        frame = self.close_frame.get(timeout=2)
        self.assertEqual(frame[:2], b"\x88\x82")
        code = int.from_bytes(frame[6:], "big") ^ int.from_bytes(frame[2:4], "big")
        self.assertEqual(code, 1000)


class DesktopIngressTests(unittest.TestCase):
    def test_mtls_authority_overrides_only_listener_bindings(self):
        source = (CHART / "configs/desktop-entrypoint.sh").read_text()
        bindings = source[source.index("DISPLAY_NUM="):source.index("# Resolve log destinations")]
        output = '\nprintf "%s\\n" "$VNC_PORT" "$NOVNC_PORT" "$NOVNC_LISTEN" "$VNC_BIND_ARGS" "$CHROME_BIND_ARGS" "$SCREEN_RES"\n'
        for enabled, expected in (
            ("false", ["5901", "6081", "6081", "", "", "1280x720x24"]),
            ("true", ["5900", "6080", "127.0.0.1:6080", "-listen 127.0.0.1 -localhost",
                      "--remote-debugging-address=127.0.0.1", "1280x720x24"]),
        ):
            with self.subTest(mtls=enabled):
                result = subprocess.run(["bash", "-eu", "-c", bindings + output],
                                        env=dict(os.environ, CETIRUN_INGRESS_MTLS=enabled,
                                                 VNC_PORT="5901", NOVNC_PORT="6081", SCREEN_RESOLUTION="1280x720x24"),
                                        text=True, capture_output=True, check=True)
                self.assertEqual(result.stdout.splitlines(), expected)

    def test_managed_startup_and_probe_are_chart_owned(self):
        template = (CHART / "templates/_platform.tpl").read_text()
        config = (CHART / "templates/configmap.yaml").read_text()
        source = (CHART / "configs/desktop-entrypoint.sh").read_text()
        self.assertIn('command: ["/bin/bash", "/etc/cetirun/desktop-ingress-entrypoint.sh"]', template)
        self.assertIn('command: ["python3", "/etc/cetirun/desktop-ingress-probe.py"]', template)
        self.assertIn('configs/desktop-ingress-probe.py', config)
        self.assertIn('${VNC_BIND_ARGS} -rfbport ${VNC_PORT}', source)
        self.assertIn('${NOVNC_LISTEN} localhost:${VNC_PORT}', source)
        self.assertIn('--remote-debugging-port=18800 ${CHROME_BIND_ARGS}', source)

    def test_chrome_profile_relocates_to_local_scratch_only_on_nfs_home(self):
        source = (CHART / "configs/desktop-entrypoint.sh").read_text()
        profile_block = source[source.index("DESKTOP_HOME_DIR="):source.index("# noVNC ships without an index.html")]
        chrome_section = source[source.index("[program:chrome]"):source.index("EOF\n\nexec supervisord")]
        probe_script = (
            "set -eu\n"
            "CHROME_BIND_ARGS=\n"
            + profile_block
            + '\nprintf "USER_DATA=%s\\nCACHE_ARGS=%s\\nENV_LINE=%s\\n" "$CHROME_USER_DATA_DIR" "$CHROME_CACHE_ARGS" "$CHROME_ENV_LINE"\n'
            + "cat <<EOF > \"${OUT_CONF}\"\n"
            + chrome_section
            + "EOF\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home/vibe"
            home.mkdir(parents=True)
            scratch = root / "scratch"
            scratch.mkdir()
            no_awk_bin = root / "no-awk-bin"
            no_awk_bin.mkdir()
            awk_stub = no_awk_bin / "awk"
            awk_stub.write_text("#!/bin/sh\necho 'awk must not be required in minimal desktop image' >&2\nexit 127\n")
            awk_stub.chmod(0o755)

            def run_case(mountinfo_lines, *, override=None):
                mi = root / "mountinfo"
                mi.write_text("\n".join(mountinfo_lines) + "\n", encoding="utf-8")
                out_conf = root / "supervisord.conf"
                env = dict(
                    os.environ,
                    PATH=f"{no_awk_bin}:{os.environ['PATH']}",
                    DESKTOP_HOME_DIR=str(home),
                    CETIRUN_MOUNTINFO_PATH=str(mi),
                    CETIRUN_CHROME_SCRATCH_DIR=str(scratch),
                    OUT_CONF=str(out_conf),
                )
                env.pop("CETIRUN_DESKTOP_HOME_NFS", None)
                if override is not None:
                    env["CETIRUN_DESKTOP_HOME_NFS"] = override
                res = subprocess.run(["bash", "-c", probe_script], env=env, text=True, capture_output=True, check=True)
                parser = configparser.RawConfigParser()
                parser.read_string(out_conf.read_text(encoding="utf-8"))
                return res.stdout, parser

            # 1. NFSv4.1 HOME mount (with optional mountinfo tags) relocates Chrome profile + bounded cache to scratch.
            _, cfg_nfs4 = run_case([
                "22 1 0:21 / / rw,relatime shared:1 - overlay overlay rw",
                f"99 22 0:55 /export/pvc {home} rw,relatime shared:42 master:7 - nfs4 10.82.1.6:/srv/nfs/site-a rw,vers=4.1",
            ])
            cmd_nfs4 = cfg_nfs4.get("program:chrome", "command")
            self.assertIn(f"--user-data-dir={scratch}/chrome-user-data", cmd_nfs4)
            self.assertIn(f"--disk-cache-dir={scratch}/chrome-cache --disk-cache-size=67108864", cmd_nfs4)
            self.assertIn(f'XDG_CACHE_HOME="{scratch}/chrome-cache"', cfg_nfs4.get("program:chrome", "environment"))
            self.assertEqual(os.stat(scratch / "chrome-user-data").st_mode & 0o777, 0o700)

            # 2. NFSv3 HOME mount also relocates Chrome profile to scratch.
            _, cfg_nfs3 = run_case([
                "22 1 0:21 / / rw,relatime - overlay overlay rw",
                f"99 22 0:55 /export/pvc {home} rw,relatime - nfs 10.82.1.6:/srv/nfs/site-a rw",
            ])
            self.assertIn(f"--user-data-dir={scratch}/chrome-user-data", cfg_nfs3.get("program:chrome", "command"))

            # 3. Non-NFS block HOME (ext4) AND sibling prefix (/home/vibe2 on nfs4) keep HOME persistence unchanged.
            _, cfg_ext4 = run_case([
                "22 1 0:21 / / rw,relatime - overlay overlay rw",
                f"98 22 8:16 / {home} rw,relatime - ext4 /dev/sdb rw",
                f"99 22 0:55 /export/other {home}2 rw,relatime - nfs4 10.82.1.6:/srv/nfs/other rw",
            ])
            cmd_ext4 = cfg_ext4.get("program:chrome", "command")
            self.assertIn(f"--user-data-dir={home}/.config/google-chrome/openclaw", cmd_ext4)
            self.assertNotIn("--disk-cache-dir=", cmd_ext4)
            self.assertFalse(cfg_ext4.has_option("program:chrome", "environment"))

            # 4. Explicit CETIRUN_DESKTOP_HOME_NFS=true/false overrides mountinfo detection.
            _, cfg_forced_on = run_case(
                [f"98 22 8:16 / {home} rw,relatime - ext4 /dev/sdb rw"], override="true"
            )
            self.assertIn(f"--user-data-dir={scratch}/chrome-user-data", cfg_forced_on.get("program:chrome", "command"))
            _, cfg_forced_off = run_case(
                [f"99 22 0:55 / {home} rw,relatime - nfs4 10.82.1.6:/srv/nfs rw"], override="false"
            )
            self.assertIn(f"--user-data-dir={home}/.config/google-chrome/openclaw", cfg_forced_off.get("program:chrome", "command"))


if __name__ == "__main__":
    unittest.main()
