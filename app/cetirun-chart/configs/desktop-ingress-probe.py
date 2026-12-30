#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Check Desktop on loopback without using Gateway client credentials."""

import base64
from contextlib import closing
import hashlib
import http.client
import json
import os
import re
import sys


def get(connection, path):
    connection.request("GET", path)
    with connection.getresponse() as response:
        body = response.read(65537)
        if response.status != 200 or len(body) > 65536:
            raise ValueError
        return body


def upgrade(connection):
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    connection.request("GET", "/desktop/websockify", headers={
        "Connection": "Upgrade",
        "Upgrade": "websocket",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": key,
    })
    response = connection.getresponse()
    challenge = (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
    accept = base64.b64encode(hashlib.sha1(challenge, usedforsecurity=False).digest()).decode("ascii")
    connection_tokens = response.getheader("Connection", "").lower().split(",")
    if (response.status != 101 or response.getheader("Upgrade", "").lower() != "websocket"
            or "upgrade" not in (token.strip() for token in connection_tokens)
            or response.getheader("Sec-WebSocket-Accept") != accept):
        response.close()
        raise ValueError
    return response


def check_banner(stream):
    # websockify sends 101 before connecting to VNC. Each backend read becomes
    # a complete binary frame (0x82), so the 12-byte RFB version can span frames.
    banner = b""
    while len(banner) < 12:
        header = stream.read(2)
        if len(header) != 2 or header[0] != 0x82 or not 0 < header[1] <= 12 - len(banner):
            raise ValueError
        banner += stream.read(header[1])
    if not re.fullmatch(rb"RFB 003\.00[378]\n", banner):
        raise ValueError


def close_websocket(connection):
    # A masked Close(1000) keeps successful probes out of websockify's abnormal closures.
    mask = os.urandom(4)
    status = (1000).to_bytes(2, "big")
    connection.send(b"\x88\x82" + mask + bytes(a ^ b for a, b in zip(status, mask)))


def check():
    try:
        stage = "Chrome DevTools"
        with closing(http.client.HTTPConnection("127.0.0.1", 18800, timeout=1)) as chrome:
            if not isinstance(json.loads(get(chrome, "/json/version")), dict):
                raise ValueError
        stage = "noVNC HTTP"
        with closing(http.client.HTTPConnection("127.0.0.1", 6080, timeout=1)) as desktop:
            get(desktop, "/desktop/")
            stage = "noVNC WebSocket upgrade"
            with upgrade(desktop) as response:
                stage = "VNC banner through websockify"
                # HTTP 101 has no body. Its buffered reader may already hold the first frame.
                check_banner(response.fp)
                stage = "noVNC WebSocket close"
                close_websocket(desktop)
        return True
    except (OSError, ValueError, http.client.HTTPException):
        print(f"Desktop readiness failed at {stage}", file=sys.stderr)
        return False


if __name__ == "__main__":
    sys.exit(0 if check() else 1)
