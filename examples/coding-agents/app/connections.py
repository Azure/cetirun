# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Bounded, GitHub read-only stdio bridge to the Connections service."""

import http.client
import json
import os
from pathlib import Path
import re
import ssl
import sys
from urllib.parse import urlsplit


PROTOCOL = "2025-11-25"
MAX_MESSAGE = 1024 * 1024
MAX_PROOF = 16384
MAX_CA = 65536
CONFIG_KEYS = (
    "CETIRUN_CONNECTIONS_MCP_URL",
    "CETIRUN_CONNECTIONS_MCP_TOKEN_FILE",
    "CETIRUN_CONNECTIONS_MCP_CA_FILE",
)
TOOLS = ("connections_status", "connections_start_link", "services_list", "service_request")


def configuration(env):
    values = [env.get(key, "") for key in CONFIG_KEYS]
    if not any(values):
        return None
    if not all(values):
        raise ValueError("Incomplete Connections configuration")
    endpoint = urlsplit(values[0])
    try:
        port = endpoint.port
    except ValueError:
        raise ValueError("Invalid Connections URL") from None
    if (
        endpoint.scheme != "https"
        or not re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+\.svc\.cluster\.local", endpoint.hostname or "")
        or endpoint.path != "/mcp"
        or endpoint.username is not None
        or endpoint.password is not None
        or "?" in values[0]
        or "#" in values[0]
        or port == 0
    ):
        raise ValueError("Invalid Connections URL")
    return endpoint, Path(values[1]), Path(values[2])


def read_bounded(path, limit):
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("Invalid Connections proof or trust")
    return data


def post(endpoint, proof, ca, body):
    context = ssl.create_default_context(cadata=ca.decode("ascii"))
    connection = http.client.HTTPSConnection(
        endpoint.hostname, endpoint.port or 443, timeout=30, context=context,
    )
    try:
        connection.request("POST", endpoint.path, body, {
            "Authorization": "Bearer " + proof,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL,
        })
        response = connection.getresponse()
        data = response.read(MAX_MESSAGE + 1)
        if len(data) > MAX_MESSAGE:
            raise ValueError("Connections response too large")
        return response.status, data
    finally:
        connection.close()


def allowed_tool_call(params):
    if not isinstance(params, dict) or params.get("name") not in TOOLS:
        return False
    arguments = params.get("arguments", {})
    if not isinstance(arguments, dict):
        return False
    if params["name"] != "service_request":
        return not arguments
    return arguments.get("service") == "github" and arguments.get("method") == "GET" and "body" not in arguments


def restrict_tool_list(result):
    tools = []
    for tool in result["tools"]:
        if tool["name"] not in TOOLS:
            continue
        if tool["name"] == "service_request":
            tool["description"] = (
                "Make one read-only GitHub REST GET through a bound connection. "
                "Use a relative API path and a separate query. Repository permissions still apply."
            )
            properties = tool["inputSchema"]["properties"]
            properties["service"] = {"type": "string", "enum": ["github"]}
            properties["method"] = {"type": "string", "enum": ["GET"]}
            properties.pop("body", None)
        tools.append(tool)
    result["tools"] = tools


class Client:
    def __init__(self, config):
        self.endpoint, self.proof_path, self.ca_path = config

    def dispatch(self, message):
        request_id = message.get("id")
        notification = "id" not in message
        method = message.get("method")
        if notification and method == "notifications/cancelled":
            return None
        if method == "tools/call" and not allowed_tool_call(message.get("params")):
            if notification:
                raise RuntimeError("Connections rejected a disallowed tool call")
            return {"jsonrpc": "2.0", "id": request_id, "error": {
                "code": -32602, "message": "Connections allows only metadata tools and GitHub GET without a body.",
            }}
        try:
            proof = read_bounded(self.proof_path, MAX_PROOF).decode("ascii").strip()
            ca = read_bounded(self.ca_path, MAX_CA)
            if not re.fullmatch(r"[A-Za-z0-9._~-]{1,16384}", proof) or b"PRIVATE KEY" in ca:
                raise ValueError("Invalid Connections proof or trust")
            body = json.dumps(message, separators=(",", ":")).encode()
            if len(body) > MAX_MESSAGE:
                raise ValueError("Connections request too large")
            status, data = post(self.endpoint, proof, ca, body)
            if proof.encode() in data:
                raise ValueError("Connections response contained proof")
            if notification:
                if status != 202 or data:
                    raise ValueError("Connections notification rejected")
                return None
            response = json.loads(data)
            if (
                not isinstance(response, dict)
                or response.get("jsonrpc") != "2.0"
                or response.get("id") != request_id
                or ("result" not in response and "error" not in response)
                or (status != 200 and "error" not in response)
            ):
                raise ValueError("Invalid Connections response")
            if method == "tools/list" and "result" in response:
                restrict_tool_list(response["result"])
            return response
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
            if notification:
                raise RuntimeError("Connections notification failed") from None
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32000,
                    "message": "Connections request failed; an operation may have an unknown outcome. Check state before retrying.",
                },
            }


def main():
    config = configuration(os.environ)
    if config is None:
        raise ValueError("Connections configuration is required")
    client = Client(config)
    while True:
        line = sys.stdin.buffer.readline(MAX_MESSAGE + 1)
        if not line:
            return
        if len(line) > MAX_MESSAGE:
            raise ValueError("Connections request too large")
        message = json.loads(line)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            raise ValueError("Invalid Connections request")
        response = client.dispatch(message)
        if response is not None:
            print(json.dumps(response, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
