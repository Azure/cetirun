# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Unit tests for live AI Gateway model configuration synchronization."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import threading
import unittest
from unittest.mock import patch

import yaml

CHART = Path(__file__).resolve().parents[1]
SYNC_SCRIPT = CHART / "configs/model-config-sync.py"

spec = importlib.util.spec_from_file_location("model_config_sync", SYNC_SCRIPT)
assert spec is not None and spec.loader is not None
sync_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync_mod)


def sample_openclaw_config(default_model: str, model_ids: list[str], *, reasoning: list[str] | None = None) -> dict:
    reasoning_set = set(reasoning or [])
    models_dict = {f"cetirun/{mid}": {} for mid in model_ids}
    allow = [f"cetirun/{mid}" for mid in model_ids]
    provider_models = [
        {
            "id": mid,
            "name": mid,
            "api": "openai-completions",
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            "contextWindow": 128000,
            "maxTokens": 16384,
            "input": ["text", "image"],
            "reasoning": mid in reasoning_set,
        }
        for mid in model_ids
    ]
    return {
        "auth": {"profiles": {}},
        "agents": {
            "defaults": {
                "compaction": {"memoryFlush": {"enabled": True, "softThresholdTokens": 4000}},
                "model": {"primary": f"cetirun/{default_model}"},
                "models": models_dict,
                "modelPolicy": {"allow": allow},
                "utilityModel": f"cetirun/{default_model}",
            }
        },
        "models": {
            "providers": {
                "cetirun": {
                    "api": "openai-completions",
                    "auth": "api-key",
                    "apiKey": {"source": "env", "provider": "default", "id": "OPENAI_API_KEY"},
                    "baseUrl": "http://cetirun-ai-gateway.cetirun-system.svc.cluster.local:4000/v1",
                    "models": provider_models,
                }
            }
        },
        "tools": {"profile": "full"},
    }


def sample_hermes_config(default_model: str, model_ids: list[str], *, reasoning: list[str] | None = None) -> dict:
    reasoning_set = set(reasoning or [])
    models = {mid: {"context_length": 128000, "supports_vision": True} for mid in model_ids}
    overrides = {
        provider: {mid: {"supports_reasoning": mid in reasoning_set} for mid in model_ids}
        for provider in ("custom", "cetirun-gateway")
    }
    return {
        "model": {"default": default_model, "provider": "cetirun-gateway"},
        "providers": {
            "cetirun-gateway": {
                "name": "CetiRun AI Gateway",
                "api": "http://cetirun-ai-gateway.cetirun-system.svc.cluster.local:4000/v1",
                "key_env": "CETIRUN_GATEWAY_API_KEY",
                "transport": "chat_completions",
                "default_model": default_model,
                "discover_models": False,
                "models": models,
            }
        },
        "model_overrides": overrides,
    }


class ModelConfigSyncTests(unittest.TestCase):
    def test_openclaw_sync_preserves_inode_and_runtime_user_settings(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "config/openclaw.json"
            target = root / "home/.openclaw/openclaw.json"
            source.parent.mkdir(parents=True)
            target.parent.mkdir(parents=True)

            initial_source = sample_openclaw_config("gpt-shared", ["gpt-shared"])
            source.write_text(json.dumps(initial_source, indent=2) + "\n", encoding="utf-8")

            home_doc = copy.deepcopy(initial_source) if hasattr(self, "_unused") else json.loads(json.dumps(initial_source))
            home_doc["ui"] = {"theme": "dark"}
            home_doc["channels"] = {"slack": {"enabled": True, "groupPolicy": "open"}}
            home_doc["agents"]["entries"] = {
                "researcher": {"model": "cetirun/gpt-shared"},
                "helper": {"workspace": "/home/vibe/sub", "model": "cetirun/stale-model"},
            }
            target.write_text(json.dumps(home_doc, indent=2) + "\n", encoding="utf-8")
            target.chmod(0o600)

            # First sync prunes only unoffered per-agent models; offered selections stay.
            self.assertTrue(sync_mod.sync_once("openclaw", source, target))
            self.assertFalse(sync_mod.sync_once("openclaw", source, target))
            inode_before = target.stat().st_ino

            # Simulate Copilot sign-in adding models and owner switching default model.
            updated_source = sample_openclaw_config(
                "claude-sonnet-4.5",
                ["gpt-shared", "claude-sonnet-4.5"],
                reasoning=["claude-sonnet-4.5"],
            )
            source.write_text(json.dumps(updated_source, indent=2) + "\n", encoding="utf-8")
            self.assertTrue(sync_mod.sync_once("openclaw", source, target))

            # In-place rewrite must preserve inode so single-file chokidar watchers stay attached.
            self.assertEqual(target.stat().st_ino, inode_before)
            result = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(result["agents"]["defaults"]["model"], {"primary": "cetirun/claude-sonnet-4.5"})
            self.assertEqual(result["agents"]["defaults"]["utilityModel"], "cetirun/claude-sonnet-4.5")
            self.assertEqual(
                sorted(result["agents"]["defaults"]["models"].keys()),
                ["cetirun/claude-sonnet-4.5", "cetirun/gpt-shared"],
            )
            self.assertEqual(result["ui"], {"theme": "dark"})
            self.assertEqual(result["channels"], {"slack": {"enabled": True, "groupPolicy": "open"}})
            self.assertEqual(
                result["agents"]["entries"],
                {
                    "researcher": {"model": "cetirun/gpt-shared"},
                    "helper": {"workspace": "/home/vibe/sub"},
                },
            )

    def test_openclaw_native_sandbox_validates_contract_and_removes_agent_list(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "openclaw.json"
            target = root / "target-openclaw.json"
            valid = sample_openclaw_config("gpt-shared", ["gpt-shared", "copilot-gpt"])
            source.write_text(json.dumps(valid), encoding="utf-8")
            target_doc = json.loads(json.dumps(valid))
            target_doc["agents"]["list"] = [{"id": "disallowed"}]
            target.write_text(json.dumps(target_doc), encoding="utf-8")

            self.assertTrue(sync_mod.sync_once("openclaw", source, target, native_sandbox=True))
            synced = json.loads(target.read_text(encoding="utf-8"))
            self.assertNotIn("list", synced["agents"])

            bad = json.loads(json.dumps(valid))
            bad["models"]["providers"]["openai"] = {"baseUrl": "https://api.openai.com/v1"}
            source.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                sync_mod.sync_once("openclaw", source, target, native_sandbox=True)

    def test_hermes_sync_replaces_inode_and_preserves_user_preferences_and_overrides(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "config/hermes-config.yaml"
            target = root / "home/.hermes/config.yaml"
            source.parent.mkdir(parents=True)
            target.parent.mkdir(parents=True)

            initial = sample_hermes_config("gpt-shared", ["gpt-shared"], reasoning=[])
            source.write_text(yaml.safe_dump(initial, sort_keys=False), encoding="utf-8")

            home_doc = yaml.safe_load(yaml.safe_dump(initial))
            home_doc["approvals"] = {"deny": ["rm -rf /"]}
            home_doc["telemetry"] = {"shared_metrics": {"enabled": False, "send": False, "offer_version": 2}}
            home_doc["model_overrides"]["custom"]["GPT-Shared"] = {
                "context_window": 64000,
                "supports_reasoning": False,
            }
            home_doc["model_overrides"]["custom"]["retired-copilot-model"] = {"supports_reasoning": True}
            home_doc["model_overrides"]["custom"].pop("gpt-shared", None)
            target.write_text(yaml.safe_dump(home_doc, sort_keys=False), encoding="utf-8")
            target.chmod(0o600)

            inode_before = target.stat().st_ino
            updated_source = sample_hermes_config(
                "claude-sonnet-4.5",
                ["gpt-shared", "claude-sonnet-4.5"],
                reasoning=["gpt-shared", "claude-sonnet-4.5"],
            )
            source.write_text(yaml.safe_dump(updated_source, sort_keys=False), encoding="utf-8")

            self.assertTrue(sync_mod.sync_once("hermes", source, target))
            self.assertNotEqual(target.stat().st_ino, inode_before)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

            result = yaml.safe_load(target.read_text(encoding="utf-8"))
            self.assertEqual(result["model"], {"default": "claude-sonnet-4.5", "provider": "cetirun-gateway"})
            self.assertEqual(result["providers"]["cetirun-gateway"]["default_model"], "claude-sonnet-4.5")
            self.assertIn("claude-sonnet-4.5", result["providers"]["cetirun-gateway"]["models"])
            self.assertEqual(result["approvals"], {"deny": ["rm -rf /"]})
            # Case-insensitive user override entry keeps its custom context_window and gets updated reasoning flag.
            self.assertEqual(
                result["model_overrides"]["custom"]["GPT-Shared"],
                {"context_window": 64000, "supports_reasoning": True},
            )
            self.assertEqual(
                result["model_overrides"]["custom"]["claude-sonnet-4.5"],
                {"supports_reasoning": True},
            )
            self.assertNotIn("retired-copilot-model", result["model_overrides"]["custom"])
            # Re-running without source change is a no-op.
            inode_after = target.stat().st_ino
            self.assertFalse(sync_mod.sync_once("hermes", source, target))
            self.assertEqual(target.stat().st_ino, inode_after)

    def test_watch_loop_leaves_in_agent_edits_alone_until_source_changes_and_redacts_errors(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "hermes-config.yaml"
            target = root / "config.yaml"
            v1 = sample_hermes_config("model-one", ["model-one", "model-two"])
            source.write_text(yaml.safe_dump(v1), encoding="utf-8")
            target.write_text(yaml.safe_dump(v1), encoding="utf-8")

            stop = threading.Event()
            step = {"count": 0}
            secret_sentinel = "sk-secret-sentinel-never-echo"

            original_wait = stop.wait

            def scripted_wait(_timeout=None):
                step["count"] += 1
                if step["count"] == 1:
                    # Simulate user changing default model inside Hermes CLI while ConfigMap is unchanged.
                    local_edit = yaml.safe_load(target.read_text(encoding="utf-8"))
                    local_edit["model"]["default"] = "model-two"
                    target.write_text(yaml.safe_dump(local_edit), encoding="utf-8")
                elif step["count"] == 2:
                    # Verify local CLI edit was NOT overwritten when source ConfigMap did not change.
                    current = yaml.safe_load(target.read_text(encoding="utf-8"))
                    self.assertEqual(current["model"]["default"], "model-two")
                    # Corrupt target with a secret sentinel and update source ConfigMap.
                    target.write_text(f"[unclosed_flow_seq, {secret_sentinel}\n", encoding="utf-8")
                    v2 = sample_hermes_config("model-copilot", ["model-one", "model-two", "model-copilot"])
                    source.write_text(yaml.safe_dump(v2), encoding="utf-8")
                elif step["count"] == 3:
                    # Repair target; watch_loop should now apply v2 automatically.
                    target.write_text(yaml.safe_dump(v1), encoding="utf-8")
                elif step["count"] >= 4:
                    stop.set()
                return original_wait(0)

            stderr = io.StringIO()
            with patch.object(stop, "wait", side_effect=scripted_wait), patch("sys.stderr", stderr):
                sync_mod.watch_loop("hermes", source, target, interval=0.01, native_sandbox=False, stop_event=stop)

            self.assertNotIn(secret_sentinel, stderr.getvalue())
            self.assertIn("SyncSkipped", stderr.getvalue())
            final_doc = yaml.safe_load(target.read_text(encoding="utf-8"))
            self.assertEqual(final_doc["model"]["default"], "model-copilot")

    def test_symlink_and_hardlink_targets_are_rejected(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "openclaw.json"
            real_file = root / "real.json"
            symlink_target = root / "symlink.json"
            hardlink_target = root / "hardlink.json"

            doc = sample_openclaw_config("m1", ["m1", "m2"])
            source.write_text(json.dumps(sample_openclaw_config("m2", ["m1", "m2"])), encoding="utf-8")
            real_file.write_text(json.dumps(doc), encoding="utf-8")
            symlink_target.symlink_to(real_file)

            with self.assertRaises(ValueError):
                sync_mod.sync_once("openclaw", source, symlink_target)

            os.link(real_file, hardlink_target)
            with self.assertRaises(ValueError):
                sync_mod.sync_once("openclaw", source, hardlink_target)


if __name__ == "__main__":
    unittest.main()
