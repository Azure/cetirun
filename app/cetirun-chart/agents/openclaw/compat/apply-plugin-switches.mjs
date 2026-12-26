// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// bundle-plugins.py moves five external plugins into the OpenClaw package. For
// the plugins of its own package, OpenClaw 2026.9.6 ignores some settings of the
// owner. Two changes make these settings apply to the five plugins:
//
// - SEARCH: with plugins.enabled: false, OpenClaw still uses the web search
//   providers of its package. Brave and Perplexity now stay off, whatever search
//   keys and plugin settings exist. This changes only the configuration that
//   OpenClaw derives in memory. So when plugins are enabled again, the keys and
//   the switch of each plugin apply as usual.
// - CHANNELS: the message tool and command use the channels of the package even
//   if the owner disabled or denied them. They now use Discord, Feishu and Slack
//   only if OpenClaw loaded the plugin, which follows the settings of the owner.

import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import vm from "node:vm";

const COMPLETE = "\t\tif (!forcePluginsEnabled || !hasEligiblePlugin) return params.config;\n\t}\n";

export const SEARCH = {
  file: "dist/installed-plugin-index-Co7NdEae.mjs",
  sha256: "09ca31d2972d5e62c30877c2568b5e8d6ab5005245f30b8a339098acfdb9228c",
  name: "withBundledPluginEnablementCompat",
  before: COMPLETE,
  // OpenClaw ignores case and spaces in the ID of an entry.
  after: `${COMPLETE}\tif (forcePluginsEnabled) for (const id of ["brave", "perplexity", ...Object.keys(nextEntries)]) {
\t\tif (["brave", "perplexity"].includes(normalizePluginId(id))) nextEntries[id] = { ...nextEntries[id], enabled: false };
\t}
`,
};

export const CHANNELS = {
  file: "dist/channel-resolution-CT5R9tVI.mjs",
  sha256: "40d3282e73a4ff1166922a1adeb1a35656647fe5b16cf4f811f9eb3857a11c82",
  name: "resolveOutboundChannelPluginSteps",
  before: "\tconst resolve = () => getChannelPlugin(normalized);\n",
  after: '\tconst resolve = () => ["discord", "feishu", "slack"].includes(normalized) ? void 0 : getChannelPlugin(normalized);\n',
};

const count = (text, part) => text.split(part).length - 1;

export function original(source, change) {
  return count(source, change.after) === 1 ? source.replace(change.after, change.before) : source;
}

export function patch(source, change) {
  if (count(source, change.before) !== 1 || count(source, change.after) !== 0) {
    throw new Error(`OpenClaw changed where CetiRun patches ${change.name}; review the pinned integration`);
  }
  return source.replace(change.before, change.after);
}

/** The function that a change is for, as this source has it. */
function load(source, { name }, context) {
  const start = source.search(new RegExp(`^function\\*? ${name}\\(`, "m"));
  return vm.runInNewContext(`${source.slice(start, source.indexOf("\n}\n", start) + 2)}\n${name}`, context);
}

/** The IDs of the search plugins that OpenClaw enables for a plugin configuration. */
export function enabledPlugins(source, plugins) {
  const enable = load(source, SEARCH, {
    normalizePluginId: (id) => id.trim().toLowerCase(),
    readBundledDiscoveryModeMemoized: () => "compat",
  });
  const config = enable({ config: { plugins }, pluginIds: ["brave", "duckduckgo", "perplexity"] });
  return Object.entries(config.plugins.entries).filter(([, entry]) => entry.enabled).map(([id]) => id).sort();
}

/** Where the message tool finds the plugin of a channel. */
export function channelSource(source, channel, loaded) {
  const loadedPlugin = () => loaded ? "loaded" : void 0;
  const none = () => void 0;
  const steps = load(source, CHANNELS, {
    * normalizeOutboundChannelForResolution() { return { channel, didBootstrap: true }; },
    getPluginRuntimeGatewayRequestScope: none,
    findChannelPluginInRegistry: none,
    getLoadedChannelPlugin: loadedPlugin,
    getChannelPlugin: () => loadedPlugin() ?? "package",
    resolveActivatedOutboundPluginFromRuntimeRegistry: none,
    resolveDirectFromRuntimeRegistry: none,
    resolveRuntimeOutboundPluginCandidate: (plugins) => plugins.loaded ?? plugins.bundled,
  });
  return steps({ channel, allowBootstrap: true }).next().value ?? "none";
}

export function verify(source, change) {
  if (change === SEARCH) {
    for (const [plugins, expected] of [
      [{ enabled: false }, ["duckduckgo"]],
      [{ enabled: false, allow: ["brave"], entries: { brave: { enabled: true } } }, ["duckduckgo"]],
      [{ enabled: false, entries: { brave: {}, " Brave": { enabled: true } } }, ["duckduckgo"]],
      [{ enabled: true, entries: { brave: { enabled: false } } }, ["duckduckgo", "perplexity"]],
      [undefined, ["brave", "duckduckgo", "perplexity"]],
    ]) {
      const enabled = enabledPlugins(source, plugins);
      if (enabled.join() !== expected.join()) throw new Error(`OpenClaw enables ${enabled} for ${JSON.stringify(plugins)}`);
    }
    return;
  }
  for (const [channel, loaded, expected] of [
    ...["discord", "feishu", "slack"].flatMap((id) => [[id, false, "none"], [id, true, "loaded"]]),
    ["telegram", false, "package"],
  ]) {
    const found = channelSource(source, channel, loaded);
    if (found !== expected) throw new Error(`OpenClaw finds the channel ${channel} here: ${found}`);
  }
}

export function apply(root, { check = false } = {}) {
  for (const change of [SEARCH, CHANNELS]) {
    const file = join(root, change.file);
    const source = readFileSync(file, "utf8");
    const published = original(source, change);
    if (createHash("sha256").update(published).digest("hex") !== change.sha256) {
      throw new Error(`Unsupported OpenClaw source ${change.file}; review the pinned integration`);
    }
    const changed = patch(published, change);
    verify(changed, change);
    if (!check && changed !== source) writeFileSync(file, changed);
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  if (!process.argv[2]) throw new Error("Provide the pinned OpenClaw package root");
  apply(process.argv[2], { check: process.argv.includes("--check") });
}
