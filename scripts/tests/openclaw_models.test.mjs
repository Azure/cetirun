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
  { "cetirun/b": { alias: "fast" }, "cetirun/old": { alias: "cetirun/b" } },
  { "cetirun/b": { alias: "fast" }, "cetirun/a": { alias: "cetirun/b" }, "cetirun/old": { alias: "cetirun/a" } },
  { "cetirun/b": { alias: "fast@work" }, "cetirun/old": { alias: "b@work" } },
  { "cetirun/b": { alias: "fast" }, "cetirun/old": { alias: "fast@work" } },
  { "cetirun/d@x": { alias: "fast" } },
  { "cetirun/b": { alias: "b" }, "vendor/b": {} },
  { "cetirun/old": {}, "vendor/old": {}, "cetirun/b": { alias: "old" } },
  { b: {} },
  { b: { alias: "fast" } },
  { old: { alias: "fast" } },
  { "openai/b": {} },
  { "openai/B": {} },
  { "openai/B": {}, "cetirun/b": {} },
  { "openai/old": {}, "cetirun/b": { alias: "old" } },
  { "openai/old": {}, "vendor/old": {}, "cetirun/b": { alias: "old" } },
];

test("the initializer and the pinned OpenClaw find the same models", {
  skip: !source && "Set CETIRUN_OPENCLAW_SOURCE to the separately installed pinned package",
}, async () => {
  // OpenClaw prints a warning for each name without a provider.
  process.env.OPENCLAW_LOG_LEVEL = "silent";
  const native = name => import(pathToFileURL(path.join(source, "dist", name)).href);
  const { buildModelAliasIndex, resolveDefaultModelForAgent, resolveModelRefFromString } = await native("plugin-sdk/agent-runtime.js");
  // The plugin SDK does not export these functions.
  const { l: resolveConfigIncludes } = await native("includes-CaaCq-XN.mjs");
  const { o: resolveSubagentSpawnModelSelection } = await native("model-selection-CMR944NR.mjs");
  const { _: resolveEmbeddedCompactionTarget } = await native("context-engine-maintenance-VqmqPz8h.mjs");

  const home = mkdtempSync(path.join(os.tmpdir(), "cetirun-openclaw-models-"));
  const defaults = { model: { primary: offered[0] }, models: Object.fromEntries(offered.map(model => [model, {}])) };
  const providers = { cetirun: { api: "openai-completions", models: offered.map(model => ({ id: model.slice("cetirun/".length) })) } };
  // OpenClaw ignores the case of a provider.
  const isOffered = ({ provider, model }) => offered.includes(`${provider.toLowerCase()}/${model}`);
  // The settings of these agents that select an offered model with this name.
  const find = (agents, name) => {
    const { defaults: { models }, entries: { main } } = resolveConfigIncludes(agents, path.join(home, ".openclaw/openclaw.json"));
    const config = (entry, compaction) => ({
      agents: { defaults: { ...defaults, models, compaction }, entries: { main: { models: main.models, ...entry } } },
      models: { providers },
    });
    const agent = { cfg: config({ subagents: { model: name } }), agentId: "main", defaultProvider: "cetirun", manifestPlugins: [] };
    const resolve = raw => resolveModelRefFromString({ ...agent, raw, aliasIndex: buildModelAliasIndex(agent) }).ref;
    const subAgent = resolve(resolveSubagentSpawnModelSelection(agent).model);
    return {
      main: isOffered(resolveDefaultModelForAgent({ ...agent, cfg: config({ model: name }) })),
      // For a visible session, OpenClaw reads the model as a name again.
      subAgent: isOffered(subAgent) && isOffered(resolve(`${subAgent.provider}/${subAgent.model}`)),
      fallback: isOffered(resolve(name)),
      compaction: isOffered(resolveEmbeddedCompactionTarget({
        config: config({}, { model: name }), provider: "cetirun", modelId: "a", defaultProvider: "cetirun", defaultModel: "a",
      })),
    };
  };

  try {
    mkdirSync(path.join(home, ".openclaw"));
    const chart = path.join(home, "chart.json"), staged = [], expected = {};
    writeFileSync(chart, JSON.stringify({ agents: { defaults } }));
    for (const [index, map] of maps.entries()) {
      const lines = Object.entries(map).map(([key, { alias }]) => `  '${key}': { ${alias === undefined ? "" : `alias: '${alias}',`} },\n`);
      writeFileSync(path.join(home, `.openclaw/${index}.json5`), `// The models of one agent or of all agents.\n{\n${lines.join("")}}\n`);
      const included = { $include: `./${index}.json5` };
      for (const [form, [shared, own]] of Object.entries({ own: [{}, map], "own, included": [{}, included], shared: [included, {}] })) {
        for (const name of names) {
          const settings = ({ main, subAgent, fallback, compaction }) => ({
            defaults: { ...defaults, models: { ...shared, ...defaults.models }, compaction: { ...compaction && { model: name } } },
            entries: { main: {
              models: own,
              ...(main || fallback) && { model: { ...main && { primary: name }, ...fallback && { fallbacks: [name] } } },
              subagents: { ...subAgent && { model: name } },
            } },
          });
          const agents = settings({ main: true, subAgent: true, fallback: true, compaction: true });
          const file = path.join(home, `${staged.length}.json`);
          writeFileSync(file, JSON.stringify({ agents }));
          staged.push(file);
          expected[`${JSON.stringify(map)} ${form}: ${name}`] = settings(find(agents, name));
        }
      }
    }
    const run = "import runpy, sys\nmain = runpy.run_path(sys.argv[1])['main']\nfor staged in sys.argv[5:]:\n    main(sys.argv[2], staged, *sys.argv[3:5])";
    execFileSync("python3", ["-I", "-c", run, script, chart, home, "/home/vibe", ...staged]);
    const results = staged.map(file => JSON.parse(readFileSync(file, "utf8")).agents);
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((id, index) => [id, results[index]])), expected);
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
});
