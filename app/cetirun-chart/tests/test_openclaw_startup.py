# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Run OpenClaw startup with synthetic databases that a killed gateway left behind."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest


ENTRYPOINT = Path(__file__).resolve().parents[1] / "agents/openclaw/bootstrap/entrypoint.sh"
AGENT_DATABASE = "agents/main/agent/openclaw-agent.sqlite"
STATE_DATABASE = "state/openclaw.sqlite"

# Commits one row, then dies in the middle of a write that already reached the database file.
KILLED_WRITER = """
import os, signal, sqlite3, sys
connection = sqlite3.connect(sys.argv[1], isolation_level=None)
connection.execute("CREATE TABLE messages (text TEXT)")
connection.execute("INSERT INTO messages VALUES ('committed')")
connection.execute("PRAGMA cache_size = 2")
connection.execute("BEGIN IMMEDIATE")
connection.execute("UPDATE messages SET text = 'unfinished'")
connection.executemany("INSERT INTO messages VALUES (?)", [("x" * 3000,)] * 200)
os.kill(os.getpid(), signal.SIGKILL)
"""


class OpenClawStartupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "home dir/.openclaw"
        for database in (AGENT_DATABASE, STATE_DATABASE):
            (self.state / database).parent.mkdir(parents=True)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.startup = self.root / "entrypoint.sh"
        self.startup.write_text(ENTRYPOINT.read_text().replace("/tmp/", f"{self.scratch}/"))
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.command("supervisord", """\
            import configparser
            import os
            import shlex
            import sys

            config = configparser.RawConfigParser()
            config.read(sys.argv[sys.argv.index("-c") + 1])
            command = shlex.split(config["program:openclaw"]["command"])
            os.execvp(command[0], command)
        """)
        # Like OpenClaw, read each database through a read-only connection.
        self.command("openclaw", """\
            import json
            import os
            from pathlib import Path
            import sqlite3
            import sys

            result = {"args": sys.argv[1:]}
            for path in Path(os.environ["OPENCLAW_STATE_DIR"]).rglob("*.sqlite"):
                try:
                    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
                    result[path.name] = [row[0] for row in connection.execute("SELECT text FROM messages")]
                except sqlite3.Error as error:
                    result[path.name] = str(error)
            print(json.dumps(result))
        """)

    def command(self, name, source):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(source))
        path.chmod(0o755)

    def kill_writer(self, database):
        path = self.state / database
        result = subprocess.run([sys.executable, "-c", KILLED_WRITER, str(path)])
        self.assertEqual(result.returncode, -9)
        with self.assertRaisesRegex(sqlite3.OperationalError, "readonly database"):
            sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True).execute("SELECT * FROM messages")
        return path

    def start(self):
        result = subprocess.run(
            ["bash", str(self.startup), "--port", "18789", "--bind", "lan"],
            env={"PATH": f"{self.bin}:{Path(sys.executable).parent}:{os.defpath}", "HOME": str(self.root),
                 "OPENCLAW_STATE_DIR": str(self.state)},
            text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout.splitlines()
        gateway = json.loads(output.pop())
        self.assertEqual(gateway.pop("args"), ["gateway", "--port", "18789", "--bind", "lan", "--allow-unconfigured"])
        return gateway, output, result.stderr

    def test_start_rolls_back_the_write_of_a_killed_gateway(self):
        databases = [self.kill_writer(AGENT_DATABASE), self.kill_writer(STATE_DATABASE)]
        gateway, output, errors = self.start()
        self.assertEqual(gateway, {path.name: ["committed"] for path in databases})
        self.assertEqual(errors, "")
        self.assertEqual(len(output), 2)
        for path in databases:
            self.assertFalse(Path(f"{path}-journal").exists())
            self.assertTrue(any(str(path) in line for line in output))

    def test_start_without_a_journal_does_not_open_a_database(self):
        path = self.state / AGENT_DATABASE
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE messages (text TEXT)")
        connection.close()
        path.chmod(0o400)
        gateway, output, errors = self.start()
        self.assertEqual((gateway, output, errors), ({path.name: []}, [], ""))

    def test_gateway_starts_when_a_database_cannot_be_recovered(self):
        broken = self.state / STATE_DATABASE
        broken.write_bytes(b"not a database" * 100)
        Path(f"{broken}-journal").write_bytes(b"")
        recovered = self.kill_writer(AGENT_DATABASE)
        gateway, output, errors = self.start()
        self.assertEqual(gateway[recovered.name], ["committed"])
        self.assertEqual(len(output), 1)
        self.assertIn(f"cannot recover {broken}", errors)


if __name__ == "__main__":
    unittest.main()
