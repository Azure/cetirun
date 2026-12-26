# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Offline tests for the OpenClaw image's patch that applies the owner's switches to the plugins of the image.

These tests do not have the published OpenClaw package. They run the patch on
synthetic functions of the same shape.
"""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


OPENCLAW = Path(__file__).resolve().parents[2] / "app/cetirun-chart/agents/openclaw"
INSTALLER = OPENCLAW / "compat/apply-plugin-switches.mjs"
SOURCES = {
    "SEARCH": """\
function withBundledPluginEnablementCompat(params) {
\tconst existingEntries = params.config?.plugins?.entries ?? {};
\tconst forcePluginsEnabled = params.config?.plugins?.enabled === false;
\tlet hasEligiblePlugin = false;
\tlet changed = false;
\tconst nextEntries = { ...existingEntries };
\tfor (const pluginId of params.pluginIds) {
\t\thasEligiblePlugin = true;
\t\tif (existingEntries[pluginId] !== void 0) continue;
\t\tnextEntries[pluginId] = { enabled: true };
\t\tchanged = true;
\t}
\tif (!changed) {
\t\tif (!forcePluginsEnabled || !hasEligiblePlugin) return params.config;
\t}
\treturn { ...params.config, plugins: { ...params.config?.plugins, enabled: true, entries: nextEntries } };
}
""",
    "CHANNELS": """\
function* resolveOutboundChannelPluginSteps(params) {
\tconst { channel: normalized } = yield* normalizeOutboundChannelForResolution(params);
\tconst resolveLoaded = () => getLoadedChannelPlugin(normalized);
\tconst resolve = () => getChannelPlugin(normalized);
\treturn resolveRuntimeOutboundPluginCandidate({
\t\tloaded: resolveLoaded(),
\t\tbundled: resolve()
\t});
}
""",
    "SELECTION": """\
async function resolveMessageChannelSelection(params) {
\tconst normalized = normalizeMessageChannel(params.channel);
\tif (normalized) {
\t\tconst availableExplicit = resolveAvailableChannel({
\t\t\tvalue: params.channel
\t\t});
\t\tif (!availableExplicit) {
\t\t\tconst fallback = resolveAvailableChannel({
\t\t\t\tvalue: params.fallbackChannel
\t\t\t});
\t\t\tif (fallback) return { channel: fallback.channel };
\t\t\tthrow new Error(`Channel is unavailable: ${normalized}`);
\t\t}
\t\treturn { channel: availableExplicit.channel };
\t}
\tconst fallback = resolveAvailableChannel({
\t\tvalue: params.fallbackChannel
\t});
\treturn { channel: fallback.channel };
}
""",
}


@unittest.skipUnless(shutil.which("node"), "requires Node for the OpenClaw image's patch")
class OpenClawPluginSwitchesPatchTests(unittest.TestCase):
    def node(self, expression):
        """Return the value of a JavaScript expression, or the message of its error."""
        code = (f"import * as installer from {json.dumps(INSTALLER.as_uri())};\n"
                "const { SEARCH, CHANNELS, SELECTION } = installer;\n"
                f"const sources = {json.dumps(SOURCES)};\n"
                "const patched = (name) => installer.patch(sources[name], installer[name]);\n"
                "const outcome = async (run) => { try { return (await run()) ?? null; } catch (error) { return error.message; } };\n"
                f"console.log(JSON.stringify(await outcome(() => {expression})));\n")
        result = subprocess.run(["node", "--input-type=module", "-e", code],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_brave_and_perplexity_follow_the_switch_for_all_plugins(self):
        everything = ["brave", "duckduckgo", "perplexity"]
        for plugins, published, patched in (
            ({"enabled": False}, everything, ["duckduckgo"]),
            ({"enabled": False, "entries": {"brave": {"enabled": True}}}, everything, ["duckduckgo"]),
            ({"enabled": False, "entries": {"Brave": {"enabled": True}}}, ["Brave", *everything], ["duckduckgo"]),
            # After plugins are enabled again, both are available, unless the owner disabled one of them.
            ({"enabled": True}, everything, everything),
            ({"enabled": True, "entries": {"brave": {"enabled": False}}}, everything[1:], everything[1:]),
        ):
            with self.subTest(plugins=plugins):
                arguments = json.dumps(plugins)
                self.assertEqual(self.node(f"installer.enabledPlugins(sources.SEARCH, {arguments})"), published)
                self.assertEqual(self.node(f"installer.enabledPlugins(patched('SEARCH'), {arguments})"), patched)

    def test_messages_use_a_channel_of_the_image_only_after_openclaw_loaded_it(self):
        for channel, loaded, published, patched in (
            ("discord", "false", "package", "none"),
            ("feishu", "false", "package", "none"),
            ("slack", "false", "package", "none"),
            ("slack", "true", "loaded", "loaded"),
            # A channel of the published package.
            ("telegram", "false", "package", "package"),
        ):
            with self.subTest(channel=channel, loaded=loaded):
                arguments = f"'{channel}', {loaded}"
                self.assertEqual(self.node(f"installer.channelSource(sources.CHANNELS, {arguments})"), published)
                self.assertEqual(self.node(f"installer.channelSource(patched('CHANNELS'), {arguments})"), patched)

    def test_a_message_for_a_channel_that_is_not_available_does_not_go_to_the_current_conversation(self):
        # The current conversation is in Telegram.
        for channel, available, published, patched in (
            ("discord", ["telegram"], "telegram", "Channel is unavailable: discord"),
            ("feishu", ["telegram"], "telegram", "Channel is unavailable: feishu"),
            ("slack", ["telegram"], "telegram", "Channel is unavailable: slack"),
            ("feishu", ["feishu", "telegram"], "feishu", "feishu"),
            # A message without a channel, and a channel that the image does not add.
            (None, ["telegram"], "telegram", "telegram"),
            ("other", ["telegram"], "telegram", "telegram"),
        ):
            with self.subTest(channel=channel, available=available):
                arguments = f"{json.dumps(channel)}, {json.dumps(available)}"
                self.assertEqual(self.node(f"installer.selectedChannel(sources.SELECTION, {arguments})"), published)
                self.assertEqual(self.node(f"installer.selectedChannel(patched('SELECTION'), {arguments})"), patched)

    def test_the_installer_checks_its_own_changes(self):
        for name, error in (
            ("SEARCH", 'OpenClaw enables brave,duckduckgo,perplexity for {"enabled":false}'),
            ("CHANNELS", "OpenClaw finds the channel discord here: package"),
            ("SELECTION", "OpenClaw selects telegram for a message to discord"),
        ):
            with self.subTest(change=name):
                self.assertIsNone(self.node(f"installer.verify(patched('{name}'), {name})"))
                self.assertEqual(self.node(f"installer.verify(sources.{name}, {name})"), error)
                self.assertEqual(self.node(f"installer.original(patched('{name}'), {name})"), SOURCES[name])

    def test_an_unknown_openclaw_source_fails_the_build(self):
        for name in SOURCES:
            for source in (f"patched('{name}')", f"sources.{name} + sources.{name}", "''"):
                with self.subTest(change=name, source=source):
                    self.assertIn("OpenClaw changed where CetiRun patches", self.node(f"installer.patch({source}, {name})"))
        with tempfile.TemporaryDirectory() as directory:
            chunk = Path(directory) / self.node("SEARCH.file")
            chunk.parent.mkdir()
            chunk.write_text(SOURCES["SEARCH"])
            self.assertIn("Unsupported OpenClaw source", self.node(f"installer.apply({json.dumps(directory)})"))
            self.assertEqual(chunk.read_text(), SOURCES["SEARCH"])

    def test_the_patch_knows_each_plugin_that_the_image_adds(self):
        dockerfile = (OPENCLAW / "Dockerfile").read_text(encoding="utf-8")
        plugins = json.loads(dockerfile.split("plugins='", 1)[1].split("'", 1)[0])
        installer = INSTALLER.read_text(encoding="utf-8")
        self.assertEqual(sorted(plugins), ["brave", "discord", "feishu", "perplexity", "slack"])
        for change in ('["brave", "perplexity"].includes', """CHANNEL_PLUGINS = '["discord", "feishu", "slack"]'"""):
            self.assertIn(change, installer)

    def test_the_image_patches_openclaw_after_its_last_package_install(self):
        dockerfile = (OPENCLAW / "Dockerfile").read_text(encoding="utf-8")
        patch = "node /tmp/cetirun-openclaw-compat/apply-plugin-switches.mjs /usr/local/share/npm-global/lib/node_modules/openclaw"
        self.assertIn(patch, dockerfile)
        self.assertGreater(dockerfile.index(patch), dockerfile.rindex("npm install"))


if __name__ == "__main__":
    unittest.main()
