# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Remove models that the AI Gateway does not offer from the staged OpenClaw HOME config.

The owner can select a model for one agent in OpenClaw, for sub-agents and for
compaction. With a model that is not offered, each request fails, because
OpenClaw has no fallback there. Included files stay as they are. An empty name in
openclaw.json hides such a model of an included file.
"""

import ast
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sys


# An authentication profile after a name. OpenClaw reads a date or a quantization
# as a part of the model ID.
PROFILE = re.compile(r"(?<=[^/])@(?!(?:\d{8}|i?q\d+(?:_[a-z0-9]+)*|\d+bit)(?:@|$))[^/]+$", re.IGNORECASE)
# A string, a comment, or a word without quotes. A string or a comment can also end
# with the file, so that this does not take long for an incomplete file.
JSON5 = re.compile(r"""("(?:\\[\s\S]|[^"\\])*"?|'(?:\\[\s\S]|[^'\\])*'?)|//.*|/\*[\s\S]*?(?:\*/|$)|(?<![\w$.])((?:[^\W\d]|\$)[\w$]*)""")
# A backslash that JSON5 ignores, because the next character has no special meaning.
IGNORED = re.compile(r"""(\\[\\'"\nbfnrtv0xu])|\\""")


def section(settings, name):
    value = settings.get(name)
    return value if isinstance(value, dict) else {}


def put(settings, name, value):
    if value is None:
        settings.pop(name, None)
    else:
        settings[name] = value


def find(settings, path):
    for name in path:
        try:
            settings = settings[name]
        except (KeyError, IndexError, TypeError):
            return None
    return settings


def parse(text):
    def literal(part):
        string, word = part.groups()
        if string:
            return IGNORED.sub(lambda escape: escape[1] or "", string)
        return repr(word) if word else " "

    try:
        return json.loads(text)
    except ValueError:
        # OpenClaw also accepts JSON5. Without comments, and with its words as
        # strings, this is a Python literal.
        return ast.literal_eval(JSON5.sub(literal, text).strip())


def merge(base, other):
    if isinstance(base, dict) and isinstance(other, dict):
        return base | {name: merge(base[name], value) if name in base else value for name, value in other.items()}
    return base + other if isinstance(base, list) and isinstance(other, list) else other


def include(value, file, load):
    """Add the content of the files in `$include`. The settings next to it have priority."""
    if isinstance(value, list):
        return [include(item, file, load) for item in value]
    if not isinstance(value, dict):
        return value
    own = {name: include(item, file, load) for name, item in value.items() if name != "$include"}
    if "$include" not in value:
        return own
    content = {}
    paths = value["$include"]
    for path in [paths] if isinstance(paths, str) else paths:
        path = os.path.normpath(os.path.join(os.path.dirname(file), path))
        content = merge(content, include(load(path), path, load))
    return merge(content, own) if own else content


def selection(model):
    """Return a model setting as an object. A text is the primary."""
    return {"primary": model} if isinstance(model, str) else model if isinstance(model, dict) else {}


class Settings:
    """The staged openclaw.json. The path of a setting is the list of names from the root."""

    def __init__(self, config, file, load):
        self.config, self.file, self.load = config, file, load

    def effective(self, path):
        """Return the value that OpenClaw uses. An included file can contain it."""
        config = {name: self.config[name] for name in ("$include", "agents") if name in self.config}
        return find(include(config, self.file, self.load), path)

    def own(self, path):
        """Return the value that openclaw.json sets. It can be the content of a file."""
        return include(find(self.config, path), self.file, self.load)

    def write(self, path, value):
        if path[1] == "list" and find(self.config, path[:3]) is None:
            # This agent is in the `list` of an included file. OpenClaw joins the lists
            # and does not accept an agent that is in both.
            return
        settings = self.config
        for name in path[:-1]:
            if isinstance(settings, dict) and not isinstance(settings.get(name), (dict, list)):
                settings[name] = {}
            settings = settings[name]
        put(settings, path[-1], value)

    def show(self, path):
        """Remove an empty name. An earlier start can have hidden the name of an included file."""
        model = find(self.config, path)
        if model == "":
            self.write(path, None)
        elif isinstance(model, dict) and model.get("primary") == "":
            del model["primary"]

    def agents(self):
        """Return the path and the settings of each agent."""
        agents = self.effective(["agents"])
        # OpenClaw ignores the older `list` if `entries` exists.
        roster = "entries" if "entries" in agents else "list"
        entries = agents.get(roster) or {}
        if isinstance(entries, list):
            # Count from the end, because the items of an included file come first.
            entries = {index - len(entries): entry for index, entry in enumerate(entries)}
        return [(["agents", roster, name], entry) for name, entry in entries.items() if isinstance(entry, dict)]


def reference(name, provider):
    """Return provider/model for a name that is not an alias."""
    before, slash, after = name.strip().partition("/")
    provider, model = (before.strip().lower(), after.strip()) if slash else (provider, before)
    return f"{provider}/{model}" if provider and model else ""


class Names:
    """Find the model of a name in the settings of one agent, in the order of OpenClaw.

    scripts/tests/openclaw_models.test.mjs compares this with the pinned OpenClaw.
    """

    def __init__(self, offered, shared, own):
        self.offered, self.shared, self.own = offered, shared, own

    def aliases(self, provider):
        """Return the models by alias and by provider/alias. A key without a provider gets this one."""
        aliases = {}
        for key, entry in [*self.shared.items(), *self.own.items()]:
            model = reference(key, provider)
            if model and not model.endswith("/*") and isinstance(entry, dict) and "alias" in entry:
                # The last entry of a model counts, also if its alias is empty.
                aliases.pop(model, None)
                aliases[model] = entry["alias"].strip().lower() if isinstance(entry["alias"], str) else ""
        return ({alias: model for model, alias in aliases.items() if alias},
                {f"{model.partition('/')[0]}/{alias}": model for model, alias in aliases.items() if alias})

    def providers(self, models, name):
        """Return the providers with this model ID. The case counts only if one ID is equal."""
        ids = [reference(key, "").partition("/")[::2] for key in models]
        return ({provider for provider, model in ids if model == name}
                or {provider for provider, model in ids if model and model.lower() == name.lower()})

    def main(self, text):
        """The model of the agent itself. A full name of the Gateway comes before an alias."""
        name = PROFILE.sub("", text)
        aliases, scoped = self.aliases("openai")
        # Only here, a complete name with a profile can be an alias.
        alias, model = aliases.get(text.lower()) or aliases.get(name.lower()), reference(name, "openai")
        if alias and (name != text or not model.startswith("cetirun/")):
            return alias
        if "/" not in name:
            providers = self.providers(self.own, text) or self.providers(self.shared, text)
            return f"{providers.pop()}/{text}" if len(providers) == 1 else model
        return model if alias or model in self.offered else scoped.get(model.lower(), model)

    def fallback(self, text):
        """A fallback model of the agent or of its sub-agents. An alias comes before a full name."""
        name = PROFILE.sub("", text)
        aliases, scoped = self.aliases("cetirun")
        model = reference(name, "cetirun")
        return aliases.get(name.lower()) or scoped.get(model.lower(), model)

    def sub_agent(self, text):
        """The model of sub-agents. After it replaces an alias, OpenClaw reads the result as a name again."""
        name = PROFILE.sub("", text)
        if "/" not in name:
            text = self.aliases("cetirun")[0].get(name.lower(), name)
        model = self.fallback(text)
        # For a sub-agent with a visible session, OpenClaw does this once more.
        return self.fallback(model) if model in self.offered else model

    def compaction(self, text):
        """The model of compaction. The ID of a shared model comes before an alias, also if it is not offered."""
        model = reference(text, "cetirun")
        if "/" in text or model.lower() in {reference(key, "").lower() for key in self.shared}:
            return model
        providers = self.providers(self.shared, text)
        if len(providers) == 1:
            return f"{providers.pop()}/{text}"
        return self.aliases("cetirun")[0].get(PROFILE.sub("", text).lower(), model)

    def offers(self, name, find_model):
        return isinstance(name, str) and find_model(self, name.strip()) in self.offered

    def fallbacks(self, names):
        """Return the offered names, or None if all of them are removed."""
        if not names or not isinstance(names, list):
            # An empty list stays, because it disables the fallbacks.
            return names
        return [name for name in names if self.offers(name, Names.fallback)] or None


def prune(settings, path, find_model, users):
    """Remove the names of a model setting that are not offered.

    The primary must be correct for all users of the setting. The fallbacks are for
    the first user, because the others can have their own list.
    """
    def usable(name):
        return all(user.offers(name, find_model) for user in users)

    settings.show(path)
    model = kept = settings.own(path)
    if isinstance(model, dict):
        kept = {name: value for name, value in model.items() if name != "primary" or usable(value)}
        put(kept, "fallbacks", users[0].fallbacks(model.get("fallbacks")))
    elif not usable(model):
        kept = None
    if kept != model or kept == {}:
        settings.write(path, kept or None)
        if kept == {} and isinstance(settings.effective(path), str):
            # An object replaces a name in an included file, also if it is empty.
            settings.write(path, kept)
    # Without the removed name, OpenClaw can use the name of an included file.
    model = settings.effective(path)
    name = selection(model).get("primary")
    if name and not usable(name):
        settings.write([*path, "primary"] if isinstance(model, dict) else path, "")


def prune_shared(settings, agents, new):
    """Remove names from the model that the agents share for their sub-agents.

    An agent uses each part of this model, the primary and the fallbacks, that it
    does not set itself. The aliases of an agent can give a name another meaning.
    The names that stay shared are correct for a new agent, which has no aliases. An
    agent that needs other names gets its own setting.
    """
    path = ["agents", "defaults", "subagents", "model"]
    settings.show(path)
    shared = selection(settings.effective(path))
    primary, fallbacks = shared.get("primary"), shared.get("fallbacks")
    users = [(new, None, False)]
    for agent, names in agents:
        model = [*agent, "subagents", "model"]
        own = selection(settings.effective(model))
        if not own.get("primary"):
            users.append((names, model, "fallbacks" in own))
    stays = all(names.offers(primary, Names.sub_agent) for names, _, _ in users)
    others = [new]
    for names, model, has_fallbacks in users[1:]:
        kept = names.fallbacks(fallbacks)
        if not stays and names.offers(primary, Names.sub_agent):
            # An agent cannot ignore the shared primary, so it moves to the agents that
            # can use it. A primary without fallbacks disables them.
            settings.write([*model, "primary"], primary)
            if not has_fallbacks:
                settings.write([*model, "fallbacks"], kept)
        else:
            others.append(names)
            if not has_fallbacks and kept != new.fallbacks(fallbacks):
                settings.write([*model, "fallbacks"], kept or [])
    prune(settings, path, Names.sub_agent, others)


def main(source, staged, target_home, runtime_home):
    home = Path(target_home).resolve()

    @lru_cache
    def load(path):
        # In this container, HOME has another path. A link must not lead to a file
        # elsewhere in this container, and a FIFO must not wait for a writer.
        file = (home / Path(path).relative_to(runtime_home)).resolve()
        if not file.is_relative_to(home / ".openclaw") or not file.is_file():
            raise ValueError("OpenClaw does not accept this file")
        return parse(file.read_text("utf-8-sig"))

    settings = Settings(json.loads(Path(staged).read_bytes()), f"{runtime_home}/.openclaw/openclaw.json", load)
    offered = section(json.loads(Path(source).read_bytes())["agents"]["defaults"], "models")
    shared = settings.effective(["agents", "defaults", "models"])
    new = Names(offered, shared, {})
    agents = [(path, Names(offered, shared, section(entry, "models"))) for path, entry in settings.agents()]
    # The second time is for the names of included files that count after the first time.
    for _ in range(2):
        for path, names in agents:
            prune(settings, [*path, "model"], Names.main, [names])
            prune(settings, [*path, "subagents", "model"], Names.sub_agent, [names])
        prune(settings, ["agents", "defaults", "compaction", "model"], Names.compaction, [new])
        prune_shared(settings, agents, new)
    Path(staged).write_bytes((json.dumps(settings.config, indent=2, ensure_ascii=False) + "\n").encode())


if __name__ == "__main__":
    main(*sys.argv[1:])
