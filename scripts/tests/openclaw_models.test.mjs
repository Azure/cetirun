// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// The initializer keeps the name of a model only if OpenClaw uses an offered
// model for it. Thus, both must find the same model for each name.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const source = process.env.CETIRUN_OPENCLAW_SOURCE;
const script = fileURLToPath(new URL("../../app/cetirun-chart/agents/openclaw/bootstrap/openclaw-models.py", import.meta.url));
const offered = ["cetirun/a", "cetirun/b", "cetirun/vendor/c", "cetirun/d@x"];
const names = [
  "a", "b", "B", "old", "fast", " FAST ", "vendor/c", "openai/b", "openai/fast",
  "cetirun/a", "cetirun/b", "cetirun/B", "CetiRun/b", "cetirun/old", "cetirun/fast", "cetirun/vendor/c",
  "b@work", "fast@work", "cetirun/b@work", "cetirun/old@work", "cetirun/b@20260101", "d@x", "cetirun/d@x", "cetirun/d@x@work",
];
const maps = [
  {},
  { "cetirun/b": { alias: "fast" } },
  { "cetirun/old": { alias: "fast" } },
  { "cetirun/b": { alias: "old" }, "cetirun/old": { alias: "b" } },
  { "cetirun/b": { alias: "cetirun/old" }, "cetirun/old": { alias: "cetirun/b" } },
  { "cetirun/b": { alias: "vendor/c" }, "openai/old": { alias: "fast" } },
  { "cetirun/b": { alias: "fast" }, "cetirun/old": { alias: "Fast" } },
  { "cetirun/old": { alias: "fast" }, "cetirun/b": { alias: "fast" } },
  { "cetirun/b": { alias: "fast" }, "CetiRun/b": { alias: "" } },
  { "cetirun/b": { alias: "slow" }, "cetirun/old": { alias: "fast" }, "CetiRun/b": { alias: "fast" } },
  { "cetirun/b": { alias: "fast" }, "cetirun/*": { alias: "fast" } },
  { b: {} },
  { b: { alias: "fast" } },
  { old: { alias: "fast" } },
  { "openai/b": {} },
  { "openai/B": {} },
  { "openai/B": {}, "cetirun/b": {} },
];

test("the initializer and the pinned OpenClaw find the same models", {
  skip: !source && "Set CETIRUN_OPENCLAW_SOURCE to the separately installed pinned package",
}, async () => {
  // OpenClaw prints a warning for each name without a provider.
  process.env.OPENCLAW_LOG_LEVEL = "silent";
  const { buildModelAliasIndex, resolveDefaultModelForAgent, resolveModelRefFromString } =
    await import(pathToFileURL(path.join(source, "dist/plugin-sdk/agent-runtime.js")).href);
  const defaults = { model: { primary: offered[0] }, models: Object.fromEntries(offered.map(model => [model, {}])) };
  const providers = { cetirun: { api: "openai-completions", models: offered.map(model => ({ id: model.slice("cetirun/".length) })) } };
  const keeps = (models, name) => {
    const target = {
      cfg: { agents: { defaults, entries: { main: { models, model: name } } }, models: { providers } },
      agentId: "main", manifestPlugins: [],
    };
    const others = { ...target, defaultProvider: "cetirun" };
    const other = resolveModelRefFromString({ ...others, raw: name, aliasIndex: buildModelAliasIndex(others) }).ref;
    return [resolveDefaultModelForAgent(target), other].map(ref => offered.includes(`${ref.provider}/${ref.model}`));
  };

  const home = mkdtempSync(path.join(os.tmpdir(), "cetirun-openclaw-models-"));
  try {
    mkdirSync(path.join(home, ".openclaw"));
    const saved = {}, expected = {};
    for (const [index, map] of maps.entries()) {
      const lines = Object.entries(map).map(([key, { alias }]) => `  '${key}': { ${alias === undefined ? "" : `alias: '${alias}',`} },\n`);
      writeFileSync(path.join(home, `.openclaw/${index}.json5`), `// The models of one agent.\n{\n${lines.join("")}}\n`);
      for (const [form, models] of Object.entries({ inline: map, included: { $include: `./${index}.json5` } })) {
        for (const name of names) {
          const [main, other] = keeps(map, name);
          const id = `${JSON.stringify(map)} ${form}: ${name}`;
          saved[id] = { models, model: name, subagents: { model: name } };
          expected[id] = { models, ...main && { model: name }, subagents: { ...other && { model: name } } };
        }
      }
    }
    const chart = path.join(home, "chart.json"), staged = path.join(home, "staged.json");
    writeFileSync(chart, JSON.stringify({ agents: { defaults } }));
    writeFileSync(staged, JSON.stringify({ agents: { defaults, entries: saved } }));
    execFileSync("python3", ["-I", script, chart, staged, home, "/home/vibe"]);
    assert.deepEqual(JSON.parse(readFileSync(staged, "utf8")).agents.entries, expected);
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
});
