# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Reconcile chart-owned plugin settings in the staged OpenClaw HOME config."""

import hashlib
import json
from pathlib import Path
import re
import sys


SEARCH = ("brave", "perplexity")
CHANNELS = {
    "telegram": ("botToken", "tokenFile"),
    "slack": ("botToken", "appToken"),
    "discord": ("token",),
    "feishu": ("appSecret",),
}
INTEGRATIONS = ("acpx", *SEARCH, *CHANNELS)
SHA256 = re.compile("[0-9a-f]{64}")


def fingerprint(entry):
    return hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()


def read_record(path):
    try:
        record = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] not in (1, 2, 3):
        raise ValueError("invalid plugin record")
    fields = {"version", "allow", "entries", "configSHA256"}
    if record["version"] >= 2:
        fields.add("disabled")
    if record["version"] == 3:
        fields.add("selector")
        selector = record.get("selector")
        if selector is not None and (
                not isinstance(selector, dict) or set(selector) != {"chart", "home"}
                or selector["chart"] not in SEARCH
                or (selector["home"] is not None and not isinstance(selector["home"], str))):
            raise ValueError("invalid search selector record")
    if (set(record) != fields
            or not isinstance(record["allow"], list)
            or not all(isinstance(name, str) for name in record["allow"])
            or not isinstance(record.get("disabled", []), list)
            or not all(name in INTEGRATIONS for name in record.get("disabled", []))
            or not isinstance(record["entries"], dict)
            or not all(name in INTEGRATIONS and isinstance(value, str) and SHA256.fullmatch(value)
                       for name, value in record["entries"].items())
            or not isinstance(record["configSHA256"], str) or not SHA256.fullmatch(record["configSHA256"])):
        raise ValueError("invalid plugin record")
    return record


def web_search(config):
    return ((config.get("tools") or {}).get("web") or {}).get("search") or {}


def reconcile_selector(config, source, saved, previous):
    # The recursive merge keeps an omitted selector. Only undo our last
    # selection if the owner has not replaced it in HOME.
    desired = web_search(source)
    owner = web_search(saved).get("provider")
    prior = previous.get("selector")
    if prior and owner == prior["chart"]:
        owner = prior["home"]
        if "provider" not in desired:
            search = web_search(config)
            if owner is None:
                search.pop("provider", None)
            else:
                search["provider"] = owner
    if desired.get("provider") in SEARCH:
        if owner is not None and not isinstance(owner, str):
            raise ValueError("invalid HOME search provider")
        return {"chart": desired["provider"], "home": owner}, None
    # A HOME choice can arrive after withdrawal or outlive a temporary denial.
    return None, owner if "provider" not in desired else None


def search_key(entry):
    search = (entry.get("config") or {}).get("webSearch") or {}
    return search.get("apiKey")


def has_credential(name, channel):
    return any(channel.get(key) for key in CHANNELS[name])


def activation_fingerprint(name, entry, channel):
    # A disable needs a baseline for the next HOME selection. Never track
    # credential values or unrelated options such as search mode or ACPX timeout.
    fields = {"enabled": entry.get("enabled")}
    if name == "acpx":
        # Tell this record from those of earlier charts, which enabled ACPX by default.
        fields["default"] = False
    if name in SEARCH:
        fields["searchConfigured"] = bool(search_key(entry))
    elif name in CHANNELS and fields["enabled"] is False:
        fields["channelEnabled"] = channel.get("enabled") is True
        if fields["channelEnabled"]:
            fields["channelConfigured"] = has_credential(name, channel)
    return fingerprint(fields)


def disabled_baselines(name):
    if name in SEARCH:
        return (activation_fingerprint(name, {"enabled": False}, {}),)
    if name in CHANNELS:
        # Doctor can set enabled from an environment variable without writing
        # a credential to HOME. A later first credential is also an opt-in.
        return tuple(activation_fingerprint(name, {"enabled": False}, channel)
                     for channel in ({}, {"enabled": True}))
    return ()


def held_choice(credential):
    # The chart can turn a channel off before a HOME choice takes effect. HOME
    # then no longer shows the choice, so the record keeps it.
    return fingerprint({"heldChoice": True, "credential": credential})


def release_choice(name, recorded, channel):
    # Return the baseline for the HOME comparison, and the channel as the owner
    # left it.
    if recorded not in (held_choice(False), held_choice(True)):
        return recorded, channel
    if channel.get("enabled") is False and (has_credential(name, channel) or recorded == held_choice(False)):
        # The chart, not the owner, turned the channel off.
        channel = {**channel, "enabled": True}
    return disabled_baselines(name)[0], channel


def pending_choice(name, channel):
    # A choice with a credential ends when the owner removes the last one.
    # Without a credential, the switch alone is the choice.
    credential = has_credential(name, channel)
    if channel.get("enabled") is False:
        return held_choice(credential)
    switched_off, without_credential = disabled_baselines(name)
    return without_credential if credential else switched_off


def native_selections(source, chart_entries):
    # Only the current render selects a native integration, never the old
    # provider, key or channel settings retained by the recursive HOME merge.
    provider = web_search(source).get("provider")
    channels = source.get("channels") or {}
    selected = {name for name in SEARCH if name == provider or search_key(chart_entries.get(name, {}))}
    selected.update(name for name in CHANNELS if channels.get(name))
    selected.update(name for name in INTEGRATIONS if chart_entries.get(name, {}).get("enabled") is True)
    return selected


def reconcile(config, source, saved, previous):
    desired = source.get("plugins") or {}
    chart_entries = desired.get("entries") or {}
    native = native_selections(source, chart_entries)
    requested = set(desired.get("allow") or []) | native
    if not requested and not previous.get("selector") and not any(name in chart_entries for name in INTEGRATIONS):
        # Without an authoritative list, retain HOME permissions as before.
        return previous

    selector, home_provider = reconcile_selector(config, source, saved, previous)
    plugins = config.setdefault("plugins", {})
    entries = plugins.get("entries") or {}
    allowed = plugins.get("allow") or []
    denied = plugins.get("deny") or []
    saved_plugins = saved.get("plugins") or {}
    saved_entries = saved_plugins.get("entries") or {}
    old_grants = set(previous["allow"])
    saved_grants = set(saved_plugins.get("allow") or [])
    personal_grants = saved_grants - old_grants
    personal = personal_grants.copy()
    managed = {}
    disabled = []
    retired = set()

    for name in INTEGRATIONS:
        old = saved_entries.get(name, {})
        old_channel = (saved.get("channels") or {}).get(name) or {}
        channel = (config.get("channels") or {}).get(name) or {}
        recorded, old_channel = release_choice(name, previous["entries"].get(name), old_channel)
        signature = fingerprint(old) if previous["version"] == 1 else activation_fingerprint(name, old, old_channel)
        ours = recorded == signature
        if name == "acpx" and old.get("enabled") and recorded in (fingerprint(old), fingerprint({"enabled": True})):
            # An earlier chart enabled ACPX. If the current chart does not select it,
            # this was only the earlier default, and the settings belong to the owner.
            ours = name in requested
        if (name == "acpx" and name in entries and "enabled" not in old
                and name in {*chart_entries, *requested, *old_grants}):
            # OpenClaw enables a plugin that has options but no switch, and downloads
            # it if it is missing. Set the switch, so that options do not select ACPX.
            ours = True
        baselines = disabled_baselines(name)
        if not ours and name in SEARCH and search_key(old) != search_key(entries.get(name, {})):
            # An added HOME key that the chart replaced cannot transfer ownership.
            # Check the saved switch without that key, not the chart's new switch.
            ours = recorded == activation_fingerprint(name, {"enabled": old.get("enabled")}, {})
        elif name in CHANNELS and recorded in baselines and old.get("enabled") is False:
            if any(old_channel.get(key) != channel.get(key) for key in CHANNELS[name]):
                ours = True
        # A chart disable can also overlay an otherwise personal entry.
        chart_disabled = old.get("enabled") is False and (ours or name in previous.get("disabled", []))
        owner_disabled = old.get("enabled") is False and not chart_disabled
        new_choice = (chart_disabled and not ours and recorded in baselines
                      and (name in SEARCH or old_channel.get("enabled") is True))
        if chart_disabled and recorded and not new_choice:
            # Removing a key or turning a channel off in HOME does not select the plugin.
            ours = True
        owner_entry = name in saved_entries and not ours
        owner_selected = (name in SEARCH and name == home_provider) or new_choice
        if owner_entry or owner_selected:
            personal.add(name)

        explicit = chart_entries.get(name, {}).get("enabled")
        blocked = (owner_disabled or plugins.get("enabled") is False or name in denied or explicit is False
                   or (name in SEARCH and web_search(config).get("enabled") is False)
                   or (name in CHANNELS and channel.get("enabled") is False))
        selected = name in requested or owner_selected
        if blocked and not (name in personal and name in saved_grants):
            retired.add(name)
        if selected and not blocked and name not in allowed:
            allowed.append(name)
        if owner_disabled:
            entries[name]["enabled"] = False
            continue
        if owner_entry and explicit is None and not chart_disabled:
            continue
        if not (ours or name in native or explicit is False or chart_disabled):
            continue

        # Doctor can restore an omitted grant from a saved enabled entry.
        entry = entries.setdefault(name, {})
        entry["enabled"] = not blocked and (selected or name in personal_grants)
        if not entry["enabled"]:
            disabled.append(name)
        current = activation_fingerprint(name, entry, channel)
        if new_choice and blocked:
            # Keep the evidence of the owner's choice across a temporary denial.
            managed[name] = pending_choice(name, channel) if name in CHANNELS else recorded
        elif current in baselines or not (owner_entry or owner_selected):
            managed[name] = current

    if entries:
        plugins["entries"] = entries
    retired.update(old_grants - requested - personal)
    if ((config.get("browser") or {}).get("enabled") is False or plugins.get("enabled") is False
            or (entries.get("browser") or {}).get("enabled") is False or "browser" in denied):
        retired.add("browser")
        if "browser" not in chart_entries and entries.get("browser") == {"enabled": True}:
            del entries["browser"]
    plugins["allow"] = [name for name in allowed if name not in retired]
    grants = sorted(requested.intersection(plugins["allow"]) - personal)
    return {"version": 3, "allow": grants, "entries": managed, "disabled": disabled, "selector": selector}


def main(source, dest, staged, state, pending, home):
    try:
        original = dest.read_bytes()
    except FileNotFoundError:
        original = None
    previous = read_record(state) or {"version": 3, "allow": [], "entries": {}, "disabled": [], "selector": None}
    # A crash between the two renames must not turn a user opt-out into our own.
    candidate = read_record(pending)
    if candidate is not None:
        if original is not None and hashlib.sha256(original).hexdigest() == candidate["configSHA256"]:
            pending.replace(state)
            previous = candidate
        else:
            pending.unlink()
    config = json.loads(staged.read_bytes())
    # The HOME configuration without the settings of a retired plugin.
    saved = json.loads(home.read_bytes()) if original is not None else {}
    record = reconcile(config, json.loads(source.read_bytes()), saved, previous)
    content = (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()
    staged.write_bytes(content)
    if any(previous.get(key) != record.get(key) for key in ("version", "allow", "entries", "disabled", "selector")):
        record["configSHA256"] = hashlib.sha256(content).hexdigest()
        print(json.dumps(record, separators=(",", ":")))


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
