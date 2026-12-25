---
title: "Using agents"
description: "Choose a model, connect accounts, chat with a Custom Agent, and manage the lifecycle of an Agent."
weight: 40
no_list: true
---

These guides are for the users of a CetiRun deployment that already exists.
You need the Portal address from your platform administrator. A few steps
change Kubernetes, Azure, or your tailnet. These steps say so, and you need the
matching permissions for them.

- [Tour the portal](portal.md) — the header, the Agent list, the sidebar, and the
  Overview and Status tabs
- [Choose an Agent type](agent-types.md) — Hermes, OpenClaw, and Custom
- [Choose a model](models.md) — select shared models or GitHub Copilot through
  the AI Gateway
- [Agent Connections and Identity](agent-identity.md) — give an Agent access to
  Azure, GitHub, or Google without giving it your credentials
- [Shared GitHub App](github-app.md) — give an Agent access to selected
  repositories through a shared GitHub App
- [Use memory](memory.md) — what the Agent remembers, and how to pause, limit,
  and delete notes
- [Use skills](skills.md) — platform skills, Team skills, and your own skills
- [Chat with a Custom Agent](custom-chat.md) — chat with a Custom Agent that has
  no Web UI, and keep the history in your browser
- [Manage your Agent](lifecycle.md) — edit, restart, suspend, resume, upgrade,
  and delete your Agent
- [Protect your data](data.md) — what each action keeps, copies of your files,
  and privacy
- [Troubleshoot your Agent](troubleshooting.md) — common problems and the default
  limits
- [Frequently asked questions](faq.md)

## Integrations

- [Connect Tailscale](tailscale.md) — give an Agent a path from your tailnet

Portal administrators [configure Teams](teams.md) in Operations. A Team sets
the context, the Agent Policy and Sandbox bindings, the smart-routing models,
and the skills of its Agents.
