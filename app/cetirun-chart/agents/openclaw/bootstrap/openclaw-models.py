# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Remove models that the AI Gateway does not offer from the staged OpenClaw HOME config.

The owner can select a model for one agent in OpenClaw, for sub-agents and for
compaction. With a model that is not offered, each request fails, because
OpenClaw has no fallback there. Included files stay as they are.
"""

import ast
import json
import os
from pathlib import Path
import re
import sys


# An authentication profile after a name. OpenClaw reads a date or a quantization
# as a part of the model ID.
PROFILE = re.compile(r"(?<=[^/])@(?!(?:\d{8}|i?q\d+(?:_[a-z0-9]+)*|\d+bit)(?:@|$))[^/]+$", re.IGNORECASE)
# A string, a comment, or a word without quotes.
JSON5 = re.compile(r"""("(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*')|//.*|/\*[\s\S]*?\*/|(?<![\w$.])((?:[^\W\d]|\$)[\w$]*)""")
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


def roster(agents):
    # OpenClaw ignores the older `list` if `entries` exists.
    entries = agents.get("entries", agents.get("list"))
    if isinstance(entries, list):
        # Count from the end, because the items of an included file come first.
        entries = dict(enumerate(reversed(entries)))
    return {name: entry for name, entry in (entries or {}).items() if isinstance(entry, dict)}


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


def include(value, file, volume):
    """Add the content of the files in `$include`. The settings next to it have priority."""
    if isinstance(value, list):
        return [include(item, file, volume) for item in value]
    if not isinstance(value, dict):
        return value
    own = {name: include(item, file, volume) for name, item in value.items() if name != "$include"}
    if "$include" not in value:
        return own
    content = {}
    paths = value["$include"]
    for path in [paths] if isinstance(paths, str) else paths:
        path = os.path.normpath(os.path.join(os.path.dirname(file), path))
        if not volume(path).is_file():
            # Do not wait for a writer if this is a FIFO.
            raise ValueError("OpenClaw does not accept this file")
        content = merge(content, include(parse(volume(path).read_text("utf-8-sig")), path, volume))
    return merge(content, own) if own else content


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
        alias, model = aliases.get(name.lower()), reference(name, "openai")
        if alias and (name != text or not model.startswith("cetirun/")):
            return alias
        if "/" not in name:
            providers = self.providers(self.own, text) or self.providers(self.shared, text)
            return f"{providers.pop()}/{text}" if len(providers) == 1 else model
        return model if alias or model in self.offered else scoped.get(model.lower(), model)

    def other(self, text):
        """A fallback, or the model of sub-agents. An alias comes before a full name."""
        name = PROFILE.sub("", text)
        aliases, scoped = self.aliases("cetirun")
        model = reference(name, "cetirun")
        return aliases.get(name.lower()) or scoped.get(model.lower(), model)

    def compaction(self, text):
        """The model of compaction. Only a name that is not a model can be an alias."""
        model = reference(text, "cetirun")
        if "/" in text or model in self.offered:
            return model
        return self.aliases("cetirun")[0].get(PROFILE.sub("", text).lower(), model)

    def offers(self, name, find=None):
        return isinstance(name, str) and (find or self.other)(name.strip()) in self.offered

    def fallbacks(self, names):
        """Return the offered names, or None if all of them are removed."""
        if not names or not isinstance(names, list):
            # An empty list stays, because it disables the fallbacks.
            return names
        return [name for name in names if self.offers(name)] or None


def prune(settings, names, find):
    model = settings.get("model")
    if isinstance(model, dict):
        if not names.offers(model.get("primary"), find):
            model.pop("primary", None)
        put(model, "fallbacks", names.fallbacks(model.get("fallbacks")))
    elif not names.offers(model, find):
        model = None
    put(settings, "model", model or None)


def selection(subagents):
    model = subagents.get("model")
    return {"primary": model} if isinstance(model, str) else dict(section(subagents, "model"))


def prune_shared(subagents, agents, view, names):
    """Remove names from the model that the agents share for their sub-agents.

    An agent uses each part of this model, the primary and the fallbacks, that it
    does not set itself. The part stays shared if all agents that use it can use
    the same names. The aliases of an agent can give a name another meaning. If no
    agent uses the part, the names must be correct for an agent without aliases.
    """
    model = selection(subagents)
    own = {name: selection(section(entry, "subagents")) for name, entry in view.items()}
    copies = {}

    users = [name for name in own if not own[name].get("primary")] or [None]
    able = [name for name in users if names[name].offers(model.get("primary"))]
    if len(able) < len(users):
        # An agent cannot ignore the shared primary, so only the agents that can use
        # it get a copy. A primary without fallbacks disables them. Thus, the copy
        # contains the fallbacks that the agent uses.
        primary = model.pop("primary", None)
        for name in able:
            copies[name] = {"primary": primary}
            put(copies[name], "fallbacks", own[name].get("fallbacks", names[name].fallbacks(model.get("fallbacks"))))

    users = [name for name in users if name not in copies and "fallbacks" not in own.get(name, {})] or [None]
    kept = {name: names[name].fallbacks(model.get("fallbacks")) for name in users}
    shared = kept[users[0]]
    if any(fallbacks != shared for fallbacks in kept.values()):
        shared = names[None].fallbacks(model.get("fallbacks"))
        copies |= {name: {"fallbacks": fallbacks or []} for name, fallbacks in kept.items() if fallbacks != shared}
    put(model, "fallbacks", shared)

    if not copies.keys() <= agents.keys():
        # The settings of an agent are only in an included file.
        return
    for name, copy in copies.items():
        agents[name]["subagents"] = section(agents[name], "subagents") | {"model": copy}
    if not model:
        subagents.pop("model", None)
    elif isinstance(subagents["model"], dict):
        subagents["model"] = model


def main(source, staged, target_home, runtime_home):
    config = json.loads(Path(staged).read_bytes())
    settings = config["agents"]
    offered = section(json.loads(Path(source).read_bytes())["agents"]["defaults"], "models")

    def volume(path):
        # In this container, HOME has another path. All included files are in HOME.
        return Path(target_home, Path(path).relative_to(runtime_home))

    def view():
        content = {name: config[name] for name in ("$include", "agents") if name in config}
        return include(content, f"{runtime_home}/.openclaw/openclaw.json", volume)["agents"]

    agents = view()
    shared = section(agents["defaults"], "models")
    names = {name: Names(offered, shared, section(entry, "models")) for name, entry in roster(agents).items()}
    names[None] = Names(offered, shared, {})
    for name, entry in roster(settings).items():
        prune(entry, names[name], names[name].main)
        prune(section(entry, "subagents"), names[name], names[name].other)
    prune(section(settings["defaults"], "compaction"), names[None], names[None].compaction)
    prune_shared(section(settings["defaults"], "subagents"), roster(settings), roster(view()), names)
    Path(staged).write_bytes((json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode())


if __name__ == "__main__":
    main(*sys.argv[1:])
