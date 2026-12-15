# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Static packaging/example checks, not qualification of operations prose."""

import json
from pathlib import Path
import re
import shlex
import unittest


ASSETS = Path(__file__).resolve().parents[1] / "assets"
ENTRYPOINTS = (
    "skills/cetiadmin/SKILL.md",
    "cron/cetirun-monitor-cron.md",
)


def code_blocks(text, language):
    return re.findall(r"^```" + language + r"\n(.*?)^```", text, flags=re.MULTILINE | re.DOTALL)


def flat(text):
    return " ".join(text.split())


class AssetContractTest(unittest.TestCase):
    def test_entrypoints_exist_and_documents_are_nonempty(self):
        for relative in ENTRYPOINTS:
            self.assertTrue((ASSETS / relative).is_file(), relative)
        for path in ASSETS.rglob("*.md"):
            with self.subTest(path=path.relative_to(ASSETS)):
                self.assertFalse(path.is_symlink())
                self.assertTrue(path.read_text(encoding="utf-8").strip())

    def test_reference_links_are_portable(self):
        for path in ASSETS.rglob("*.md"):
            text = path.read_text()
            for link in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text):
                with self.subTest(path=path.relative_to(ASSETS), link=link):
                    filename, _, fragment = link.partition("#")
                    self.assertNotIn("://", filename)
                    self.assertFalse(Path(filename).is_absolute())
                    target = (path.parent / filename).resolve() if filename else path
                    self.assertTrue(target.is_relative_to(ASSETS))
                    self.assertTrue(target.is_file())
                    if fragment:
                        headings = re.findall(r"^#+ (.+)$", target.read_text(), re.MULTILINE)
                        anchors = {
                            re.sub(r"[^a-z0-9 -]", "", heading.lower()).replace(" ", "-")
                            for heading in headings
                        }
                        self.assertIn(fragment, anchors)

    def test_command_examples_send_no_model_request(self):
        # A model request from an Agent adds to its owner's history and spends its budget.
        for path in ASSETS.rglob("*.md"):
            for block in code_blocks(path.read_text(), "sh"):
                with self.subTest(path=path.relative_to(ASSETS)):
                    self.assertNotRegex(block, r"\bhermes\s+chat\b|/chat/completions|/v1/responses|/v1/messages")

    def test_json_examples_parse_and_audit_has_all_required_fields(self):
        examples = []
        for path in ASSETS.rglob("*.md"):
            for block in code_blocks(path.read_text(), "json"):
                with self.subTest(path=path.relative_to(ASSETS)):
                    examples.append(json.loads(block))
        audit = next(item for item in examples if isinstance(item, dict) and "actor" in item)
        self.assertEqual(set(audit), {
            "timestamp", "actor", "action", "resource_type", "resource_name", "namespace",
            "details", "result", "automation_tier", "request_id",
        })
        self.assertEqual(audit["actor"], "cetiadmin")
        monitor = next(item for item in examples if isinstance(item, dict) and "monitor" in item)
        self.assertEqual(set(monitor["instance"]), {"name", "namespace", "uid"})
        self.assertEqual(set(monitor["monitor"]), {
            "enabled", "schedule", "timezone", "deliver", "slackChannel", "slackSecretName", "model",
        })
        issue_state = next(item for item in examples if isinstance(item, dict) and "knownIssues" in item)
        self.assertEqual(issue_state["pendingDeliveries"], {})
        self.assertTrue(all(not issue["slackSent"] for issue in issue_state["knownIssues"].values()))

    def test_monitor_change_check_comes_first_and_is_committed_after_the_state_is_saved(self):
        prompt = (ASSETS / "cron/cetirun-monitor-cron.md").read_text()
        self.assertTrue((ASSETS / "scripts/monitor_digest.py").is_file())
        commands = [line for block in code_blocks(prompt, "sh") for line in block.splitlines()
                    if "monitor_digest.py" in line]
        self.assertEqual(commands, ['"$HERMES_PYTHON" /opt/cetirun/cetiadmin/scripts/monitor_digest.py check '
                                    '--state-dir "<stateDirectory>"'])
        self.assertLess(prompt.index(commands[0]), prompt.index("## 1. Check current Agents"))
        self.assertIn('exactly `{"result": "unchanged"}`, return exactly `[SILENT]`', " ".join(prompt.split()))
        self.assertRegex(prompt[prompt.index("## 6. Save the outcome"):],
                         r"with\s+`commit --check-id <checkId>` in place of `check`, with the `checkId` of step\s+0")
        # A run that saved its state commits, also after failed or denied requests: the commit and the confirmation
        # decide whether its state is recorded.
        self.assertIn("Run it after every run that saved its state, also when some of its requests failed or were "
                      "denied: it decides from the state whether to record it, and an `Unassessed` issue (step 2) "
                      "keeps the next tick complete.",
                      " ".join(prompt[prompt.index("## 6. Save the outcome"):].split()))
        # An object that a run could not judge is saved with the fault that the check looks for; a permission gap
        # is not one.
        fault = re.search(r'^UNASSESSED = "(\w+)"$', (ASSETS / "scripts/monitor_digest.py").read_text(), re.M).group(1)
        issue_state = " ".join(prompt[prompt.index("## 2. Load the private issue state"):
                                      prompt.index("## 3. Separate new")].split())
        self.assertIn(f"keep its known records and save one more with the fault `{fault}`", issue_state)
        self.assertIn("A Forbidden answer, a denied exec, or a namespace whose Pods you may not list is a permission gap "
                      f"that you report, not a reason for `{fault}`.", issue_state)
        self.assertIn(f"has no `{fault}` issue (step 2)", " ".join(prompt.split()))

    def test_command_examples_select_context_and_only_read_releases(self):
        helm_commands = 0
        kubectl_commands = 0
        for path in ASSETS.rglob("*.md"):
            for block in code_blocks(path.read_text(), "sh"):
                for line in block.replace("\\\n", " ").splitlines():
                    args = shlex.split(line)
                    if not args or args[0] not in {"kubectl", "helm"}:
                        continue
                    with self.subTest(path=path.relative_to(ASSETS), command=line):
                        context_flag = "--context" if args[0] == "kubectl" else "--kube-context"
                        self.assertIn(context_flag, args)
                        self.assertEqual(args[args.index(context_flag) + 1], "cetiadmin")
                        self.assertNotIn("--force", args)
                        if args[0] == "kubectl":
                            kubectl_commands += 1
                        else:
                            # The Operator writes Agent releases; CetiAdmin only reads them.
                            helm_commands += 1
                            self.assertIn(args[1], {"status", "history"})
        self.assertGreater(kubectl_commands, 0)
        self.assertGreater(helm_commands, 0)

    def test_flex_pools_and_nfs_home_escalate_instead_of_aks_storage_steps(self):
        # On a named pool or an NFS HOME, the size of the PVC is nominal and the nodes, network, and storage are not
        # AKS ones: CetiAdmin reports and escalates instead of growing the PVC (Azure/cetirun#754).
        guard = "agents-on-flex-pools-or-nfs-home"
        skill = flat((ASSETS / "skills/cetiadmin/SKILL.md").read_text())
        self.assertIn(f"(references/remediation-playbooks.md#{guard})", skill)
        for marker in ("`spec.pool`", "`nfs.csi.k8s.io`", "escalate to the administrator", "Do not grow its PVC"):
            self.assertIn(marker, skill)

        playbooks = (ASSETS / "skills/cetiadmin/references/remediation-playbooks.md").read_text()
        section = flat(playbooks[playbooks.index("## Agents on Flex pools or NFS HOME"):
                                 playbooks.index("## CrashLoopBackOff")])
        for marker in ("`status.sandbox.sandboxUID`", "`spec.pool`", "`nfs.csi.k8s.io`",
                       "escalate to the administrator", "Do not grow the PVC or raise `persistence.size`."):
            self.assertIn(marker, section)
        disk = flat(playbooks[playbooks.index("## Disk usage above 85 percent"):
                              playbooks.index("## PVC or workload stuck Pending")])
        self.assertLess(disk.index(f"(#{guard})"), disk.index("recommend expansion"))
        pending = playbooks[playbooks.index("## PVC or workload stuck Pending"):
                            playbooks.index("## Native authentication expired")]
        self.assertIn(f"(#{guard})", pending)
        self.assertIn("| Agent in a named pool or with NFS HOME |", playbooks[playbooks.index("## Failure branch index"):])

        lifecycle = (ASSETS / "skills/cetiadmin/references/instance-lifecycle.md").read_text()
        home_capacity = next(line for line in lifecycle.splitlines() if line.startswith("| HOME capacity |"))
        self.assertIn(f"(remediation-playbooks.md#{guard})", home_capacity)
        self.assertIn("With an `nfs.csi.k8s.io` HOME, `df` shows the whole NFS export",
                      flat((ASSETS / "cron/cetirun-monitor-cron.md").read_text()))


if __name__ == "__main__":
    unittest.main()
