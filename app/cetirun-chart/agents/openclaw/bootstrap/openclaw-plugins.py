# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Reconcile chart-owned plugin settings in the staged OpenClaw HOME config."""

import hashlib
import json
from pathlib import Path
import re
import sys


INTEGRATIONS = ("acpx", "brave", "perplexity", "telegram", "slack", "discord", "feishu")
SHA256 = re.compile("[0-9a-f]{64}")


def fingerprint(entry):
    return hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()


def read_record(path):
    try:
        record = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if (not isinstance(record, dict) or set(record) != {"version", "allow", "entries", "configSHA256"}
            or type(record["version"]) is not int or record["version"] != 1
            or not isinstance(record["allow"], list)
            or not all(isinstance(name, str) for name in record["allow"])
            or not isinstance(record["entries"], dict)
            or not all(name in INTEGRATIONS and isinstance(value, str) and SHA256.fullmatch(value)
                       for name, value in record["entries"].items())
            or not isinstance(record["configSHA256"], str) or not SHA256.fullmatch(record["configSHA256"])):
        raise ValueError("invalid plugin record")
    return record


def web_search(config):
    return ((config.get("tools") or {}).get("web") or {}).get("search") or {}


def reconcile(config, source, saved, previous):
    desired = source.get("plugins") or {}
    requested = set(desired.get("allow") or [])
    provider = web_search(source).get("provider")
    if provider not in ("brave", "perplexity"):
        provider = None
    if not requested and not provider:
        # Without an authoritative list, retain HOME permissions as before.
        return previous

    plugins = config.setdefault("plugins", {})
    entries = plugins.get("entries") or {}
    allowed = plugins.get("allow") or []
    denied = plugins.get("deny") or []
    saved_plugins = saved.get("plugins") or {}
    saved_entries = saved_plugins.get("entries") or {}
    old_grants = set(previous["allow"])
    personal = set(saved_plugins.get("allow") or []) - old_grants
    managed = {}

    for name in INTEGRATIONS:
        # Compare *before* the chart merge. An untracked or edited entry belongs
        # to the owner, including an explicit opt-out and a key from `configure`.
        old = saved_entries.get(name, {})
        ours = previous["entries"].get(name) == fingerprint(old)
        owner_entry = name in saved_entries and not ours
        if owner_entry:
            personal.add(name)
            if old.get("enabled") is False:
                entries[name]["enabled"] = False
                continue

        explicit = (desired.get("entries") or {}).get(name, {}).get("enabled")
        blocked = (plugins.get("enabled") is False or name in denied or explicit is False
                   or (name in ("brave", "perplexity") and web_search(config).get("enabled") is False))
        if name == provider and not blocked:
            requested.add(name)
            if name not in allowed:
                allowed.append(name)
        if owner_entry or not (ours or explicit is not None or name == provider):
            continue

        # Doctor can restore an omitted grant from a saved enabled entry.
        entry = entries.setdefault(name, {})
        entry["enabled"] = not blocked and (name in requested or explicit is True)
        managed[name] = fingerprint(entry)

    if entries:
        plugins["entries"] = entries
    retired = old_grants - requested - personal
    if ((config.get("browser") or {}).get("enabled") is False or plugins.get("enabled") is False
            or (entries.get("browser") or {}).get("enabled") is False or "browser" in denied):
        retired.add("browser")
        if "browser" not in (desired.get("entries") or {}) and entries.get("browser") == {"enabled": True}:
            del entries["browser"]
    plugins["allow"] = [name for name in allowed if name not in retired]
    grants = sorted(requested.intersection(plugins["allow"]) - personal)
    return {"version": 1, "allow": grants, "entries": managed}


def main(source, dest, staged, state, pending):
    try:
        original = dest.read_bytes()
    except FileNotFoundError:
        original = None
    previous = read_record(state) or {"version": 1, "allow": [], "entries": {}}
    # A crash between the two renames must not turn a user opt-out into our own.
    candidate = read_record(pending)
    if candidate is not None:
        if original is not None and hashlib.sha256(original).hexdigest() == candidate["configSHA256"]:
            pending.replace(state)
            previous = candidate
        else:
            pending.unlink()
    config = json.loads(staged.read_bytes())
    saved = json.loads(original) if original is not None else {}
    record = reconcile(config, json.loads(source.read_bytes()), saved, previous)
    content = (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()
    staged.write_bytes(content)
    if previous["allow"] != record["allow"] or previous["entries"] != record["entries"]:
        record["configSHA256"] = hashlib.sha256(content).hexdigest()
        print(json.dumps(record, separators=(",", ":")))


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
