"""The node suite engine (kind web): app.yml without Xcode, flows as `node <file>`.

Dry runs use the fake backend; the real-backend tests put a fake `node`
script first on PATH, so no Node install is needed."""

import os
import stat
import subprocess
import unittest

from e2ekit import config
from tests.helpers import HomeCase

NODE_YML = """\
project: {project}
kind: web
suites:
  unit: {{engine: node, script: e2e/unit.mjs, budget: 2m}}
  web:  {{engine: node, flows: e2e/flows, budget: 10m}}
limits: {{flow: 5s, retries: 0}}
"""

FAKE_NODE = """#!/bin/sh
# fake node: exit code and speed follow the script name
echo "node $* in $(pwd)"
echo "env $E2E_RUN_ID $E2E_FLOW $E2E_OUT"
echo "path $PATH"
case "$1" in
  *slow*) sleep 30 ;;
  *fail*) printf 'png' > "$E2E_OUT/screenshot.png"; echo "first line"; echo ""
          echo "AssertionError: expected 200 in $1"; exit 2 ;;
esac
echo "all good"
"""


def put(path, text):
    with open(path, "w") as f:
        f.write(text)


class NodeCase(HomeCase):
    def make_node(self, project="ochlus", names=("home_ok", "login_fail"), yml=NODE_YML):
        repo = os.path.join(self.tmp, "repo-" + project)
        os.makedirs(os.path.join(repo, "e2e", "flows"), exist_ok=True)
        put(os.path.join(repo, "e2e", "unit.mjs"), "process.exit(0)\n")
        for n in names:
            put(os.path.join(repo, "e2e", "flows", n + ".mjs"), "process.exit(0)\n")
        put(os.path.join(repo, "e2e", "flows", "helpers.js"), "not a flow\n")
        put(os.path.join(repo, "e2e", "app.yml"), yml.format(project=project))
        return repo

    def fake_bin(self):
        d = os.path.join(self.tmp, "bin")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "node")
        put(path, FAKE_NODE)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        # No /opt/homebrew/bin here: the engine must add it for the child.
        return {"PATH": d + os.pathsep + "/usr/bin:/bin"}


class NodeConfig(NodeCase):
    def test_node_only_needs_no_xcode_fields(self):
        app = config.load_app(self.make_node())
        self.assertFalse(app["needs_xcode"])
        self.assertEqual((app["kind"], app["device"], app["bundle_id"], app["scheme"]),
                         ("web", None, None, None))
        self.assertEqual([f["id"] for f in config.list_flows(app, "unit")], ["unit/unit"])
        flows = config.list_flows(app, "web")
        self.assertEqual([f["id"] for f in flows], ["web/home_ok", "web/login_fail"])
        self.assertEqual(flows[0]["script"], "e2e/flows/home_ok.mjs")

    def test_kind_web_is_inferred(self):
        data = {"project": "x", "suites": {"s": {"engine": "node", "script": "a.mjs"}}}
        self.assertEqual(config.validate_app(data, ".")["kind"], "web")

    def test_refuses_mixing_and_bad_suites(self):
        bad = [
            {"project": "x", "kind": "web", "suites": {"s": {"engine": "godot", "script": "a.gd"}}},
            {"project": "x", "kind": "godot", "suites": {"s": {"engine": "node", "script": "a.mjs"}}},
            {"project": "x", "suites": {"s": {"engine": "node", "script": "a.mjs"},
                                        "g": {"engine": "godot", "script": "a.gd"}}},
            {"project": "x", "xcodeproj": "E.xcodeproj", "scheme": "E", "bundle_id": "com.e.x",
             "device": "iPhone 17", "suites": {"s": {"engine": "node", "script": "a.mjs"},
                                               "m": {"engine": "maestro", "flows": "f"}}},
            {"project": "x", "suites": {"s": {"engine": "node"}}},
            {"project": "x", "suites": {"s": {"engine": "node", "script": "a.mjs", "flows": "f"}}},
            {"project": "x", "suites": {"s": {"engine": "node", "script": "a.mjs"}},
             "release": {"engine": "xcode", "scheme": "E", "bundle_id": "com.e.x", "team_id": "ABCDE12345"}},
        ]
        for data in bad:
            with self.assertRaises(config.ConfigError, msg=data):
                config.validate_app(data, ".")

    def test_bad_flow_name(self):
        repo = self.make_node(names=("ok", "bad name"))
        with self.assertRaises(config.ConfigError):
            config.list_flows(config.load_app(repo), "web")


class NodeRuns(NodeCase):
    def setUp(self):
        super().setUp()
        self.env = self.fake_bin()
        self.repo = os.path.realpath(self.make_node())
        self.assertEqual(self.cli("add", self.repo).returncode, 0)

    def test_real_run_passes_and_fails_by_exit_code(self):
        code, out = self.cli_json("run", "ochlus", "--suite", "unit", env=self.env)
        self.assertEqual((code, out["status"]), (0, "passed"))
        outdir = self.run_path(out["run"], "flows", "unit", "unit")
        with open(os.path.join(outdir, "log.txt")) as f:
            log = f.read()
        self.assertIn("node e2e/unit.mjs in %s" % self.repo, log)
        self.assertIn("env %s unit/unit %s" % (out["run"], os.path.realpath(outdir)),
                      log.replace(self.home, os.path.realpath(self.home)))
        self.assertIn("/opt/homebrew/bin", log.split("path ", 1)[1].splitlines()[0].split(os.pathsep))

        code, out = self.cli_json("run", "ochlus", "--suite", "web", env=self.env)
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertEqual((out["counts"]["passed"], out["counts"]["failed"]), (1, 1))
        _, rep = self.cli_json("report", out["run"])
        fail = rep["failures"][0]
        self.assertEqual((fail["flow"], fail["kind"]), ("web/login_fail", "failed"))
        self.assertTrue(fail["message"].endswith(
            "first line | AssertionError: expected 200 in e2e/flows/login_fail.mjs"), fail["message"])
        self.assertEqual(fail["screenshot"], "flows/web/login_fail/screenshot.png")
        types = {e["type"] for e in self.events(out["run"])}
        self.assertFalse(types & {"build_start", "sim_up"})
        self.assertFalse(os.path.exists(os.path.join(self.home, "build")))

    def test_from_folder_is_cwd(self):
        other = os.path.join(self.tmp, "wt")
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@e.x"]
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "x"], check=True)
        subprocess.run(git + ["worktree", "add", "-q", "-b", "fix", other], check=True)
        code, out = self.cli_json("run", "ochlus", "--flow", "unit/unit", "--from", other, env=self.env)
        self.assertEqual((code, out["status"]), (0, "passed"))
        with open(self.run_path(out["run"], "flows", "unit", "unit", "log.txt")) as f:
            self.assertIn("in %s" % os.path.realpath(other), f.read())

    def test_timeout_kills_the_process_group(self):
        put(os.path.join(self.repo, "e2e/flows/page_slow.mjs"), "")
        code, out = self.cli_json("run", "ochlus", "--flow", "web/page_slow", env=self.env)
        self.assertEqual((code, out["status"]), (1, "failed"))
        _, rep = self.cli_json("report", out["run"])
        self.assertEqual(rep["failures"][0]["kind"], "timeout")
        ps = subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True).stdout
        self.assertNotIn("sleep 30", ps)

    def test_dry_run_and_plan(self):
        code, out = self.cli_json("run", "ochlus", "--suite", "unit,web", "--dry-run")
        self.assertEqual((code, out["status"]), (1, "failed"))
        _, st = self.cli_json("status", out["run"])
        self.assertEqual({f["id"]: f["status"] for f in st["flows"]},
                         {"unit/unit": "passed", "web/home_ok": "passed", "web/login_fail": "failed"})
        _, plan = self.cli_json("plan", "ochlus", "--suite", "web")
        self.assertEqual((plan["flows"], plan["needs_build"], plan["build_s"]), (2, False, 0))


if __name__ == "__main__":
    unittest.main()
