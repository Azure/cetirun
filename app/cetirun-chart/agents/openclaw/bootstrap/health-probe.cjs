// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

"use strict";

const fs = require("node:fs");
const http = require("node:http");
const args = process.argv.slice(2);
const [rawPort, path, rawTimeout] = args;
const port = Number(rawPort);
const timeoutMs = Number(rawTimeout);
if (
  args.length !== 3 ||
  !/^[0-9]+$/.test(rawPort) || !Number.isInteger(port) || port < 1 || port > 65535 ||
  !["/health", "/healthz", "/readyz", "/startupz"].includes(path) ||
  !/^[0-9]+$/.test(rawTimeout) || !Number.isInteger(timeoutMs) ||
  timeoutMs < 1 || timeoutMs > 2147483647
) {
  console.error("native health probe: invalid probe arguments");
  process.exit(1);
}

let finished = false;
let request;
const deadline = setTimeout(() => finish(1, "request timed out"), timeoutMs);

function finish(code, message) {
  if (finished) return;
  finished = true;
  clearTimeout(deadline);
  if (request) request.destroy();
  if (message) console.error(`native health probe: ${message}`);
  process.exit(code);
}

// OpenClaw's /readyz also fails if a service refuses a message channel, for
// example because of a wrong token. The gateway works in this case, and the owner
// needs it to correct the channel. Other names in `failing` are failures of the
// gateway itself, for example `state-database`.
function onlyChannelsFailed(body) {
  try {
    const { failing } = JSON.parse(body);
    const { channels } = JSON.parse(fs.readFileSync(process.env.OPENCLAW_CONFIG_PATH, "utf8"));
    return failing.length > 0 && failing.every((name) => Object.hasOwn(channels, name));
  } catch {
    return false;
  }
}

function checkManagedProxies() {
  const ingress = () => {
    if (process.env.CETIRUN_INGRESS_MTLS === "true") {
      try {
        require("/etc/cetirun/ingress-health.cjs")((ready) =>
          finish(ready ? 0 : 1, ready ? undefined : "managed ingress TLS is not current"));
      } catch {
        finish(1, "managed ingress TLS probe is unavailable");
      }
    } else {
      finish(0);
    }
  };
  if (process.env.CETIRUN_EGRESS_SNI === "true") {
    try {
      require("/etc/cetirun/proxy-health.cjs")((ready) =>
        ready ? ingress() : finish(1, "managed egress proxy is unavailable"));
    } catch {
      finish(1, "managed egress probe is unavailable");
    }
  } else {
    ingress();
  }
}

// Never use a Pod IP, the global proxy agent, or model credentials for probes.
request = http.get({ hostname: "127.0.0.1", port, path, agent: false }, (response) => {
  if (response.statusCode >= 200 && response.statusCode < 400) {
    response.resume();
    checkManagedProxies();
    return;
  }
  let body = "";
  response.setEncoding("utf8");
  response.on("data", (chunk) => { body += chunk; });
  response.on("error", () => finish(1, "connection failed"));
  response.on("end", () => {
    if (path === "/readyz" && onlyChannelsFailed(body)) checkManagedProxies();
    else finish(1, `HTTP ${response.statusCode}`);
  });
});
request.on("error", () => finish(1, "connection failed"));
