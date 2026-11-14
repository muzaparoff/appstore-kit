"""The godot suite engine: app.yml without Xcode, flows as plain subprocesses.

Dry runs use the fake backend; the real-backend tests put a fake `godot`
script first on PATH, so no Godot install is needed."""

import os
import stat
import subprocess
import sys
import unittest

import yaml

from e2ekit import config
from tests.helpers import APP_YML, E2E_DIR, HomeCase

GODOT_YML = """\
project: {project}
kind: godot
suites:
  unit: {{engine: godot, script: tests/unit/run_all.gd, budget: 2m}}
  play: {{engine: godot, flows: tests/e2e, budget: 30m}}
limits: {{flow: 5s, retries: 0}}
"""

FAKE_GODOT = """#!/bin/sh
# fake godot: exit code and speed follow the last argument
for last; do :; done
echo "args: $*"
case "$last" in
  *slow*) sleep 30 ;;
  *fail*) echo "first line"; echo ""; echo "ERROR: assertion failed in $last"; exit 3 ;;
esac
echo "all good"
"""


def put(path, text):
    with open(path, "w") as f:
        f.write(text)


class GodotCase(HomeCase):
    def make_godot(self, project="eldmark", scenes=("Play_ok", "Play_fail"), yml=GODOT_YML):
        repo = os.path.join(self.tmp, "repo-" + project)
        for d in ("tests/unit", "tests/e2e", "e2e"):
            os.makedirs(os.path.join(repo, d), exist_ok=True)
        put(os.path.join(repo, "tests/unit/run_all.gd"), "extends SceneTree\n")
        for n in scenes:
            put(os.path.join(repo, "tests/e2e", n + ".tscn"), "[gd_scene]\n")
        put(os.path.join(repo, "tests/e2e/notes.txt"), "not a scene\n")
        put(os.path.join(repo, "e2e", "app.yml"), yml.format(project=project))
        return repo

    def fake_bin(self):
        d = os.path.join(self.tmp, "bin")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "godot")
        put(path, FAKE_GODOT)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return {"PATH": d + os.pathsep + os.environ.get("PATH", "")}


class GodotConfig(GodotCase):
    def test_godot_only_needs_no_xcode_fields(self):
        app = config.load_app(self.make_godot())
        self.assertFalse(app["needs_xcode"])
        self.assertEqual((app["kind"], app["device"], app["bundle_id"], app["scheme"]),
                         ("godot", None, None, None))
        self.assertEqual([f["id"] for f in config.list_flows(app, "unit")], ["unit/run_all"])
        flows = config.list_flows(app, "play")
        self.assertEqual([f["id"] for f in flows], ["play/Play_fail", "play/Play_ok"])
        self.assertEqual(flows[1]["scene"], "res://tests/e2e/Play_ok.tscn")

    def test_ios_projects_unchanged(self):
        app = config.validate_app(yaml.safe_load(APP_YML.format(project="demo", extra="")), self.make_repo())
        self.assertTrue(app["needs_xcode"])
        self.assertEqual((app["kind"], app["device"]), ("ios", "iPhone 17 Pro"))
        data = yaml.safe_load(APP_YML.format(project="demo", extra=""))
        del data["bundle_id"]
        with self.assertRaises(config.ConfigError):
            config.validate_app(data, self.make_repo())

    def test_mixed_project_needs_xcode_fields(self):
        data = yaml.safe_load(GODOT_YML.format(project="eldmark"))
        data.pop("kind")
        data["suites"]["ios"] = {"engine": "maestro", "flows": "e2e/flows/ios"}
        with self.assertRaises(config.ConfigError):
            config.validate_app(data, ".")  # maestro suite, no scheme/bundle_id/device
        data.update(xcodeproj="E.xcodeproj", scheme="E", bundle_id="com.example.e", device="iPhone 17")
        app = config.validate_app(data, ".")
        self.assertEqual((app["needs_xcode"], app["kind"]), (True, "ios"))
        data["kind"] = "godot"
        with self.assertRaises(config.ConfigError):
            config.validate_app(data, ".")

    def test_bad_godot_suites(self):
        for suite in ({"engine": "godot"}, {"engine": "godot", "script": "a.gd", "flows": "t"}):
            data = {"project": "x", "kind": "godot", "suites": {"s": suite}}
            with self.assertRaises(config.ConfigError):
                config.validate_app(data, ".")


class GodotRuns(GodotCase):
    def setUp(self):
        super().setUp()
        self.env = self.fake_bin()
        self.repo = os.path.realpath(self.make_godot())
        self.assertEqual(self.cli("add", self.repo).returncode, 0)

    def test_real_run_passes_and_fails_by_exit_code(self):
        code, out = self.cli_json("run", "eldmark", "--suite", "unit", env=self.env)
        self.assertEqual((code, out["status"]), (0, "passed"))
        with open(self.run_path(out["run"], "flows", "unit", "run_all", "log.txt")) as f:
            log = f.read()
        self.assertIn("--headless --path %s -s tests/unit/run_all.gd" % self.repo, log)
        code, out = self.cli_json("run", "eldmark", "--suite", "play", env=self.env)
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertEqual((out["counts"]["passed"], out["counts"]["failed"]), (1, 1))
        _, rep = self.cli_json("report", out["run"])
        fail = rep["failures"][0]
        self.assertEqual((fail["flow"], fail["kind"]), ("play/Play_fail", "failed"))
        self.assertEqual(fail["message"], "args: --headless --path %s --fixed-fps 60 "
                         "res://tests/e2e/Play_fail.tscn | first line | ERROR: assertion failed in "
                         "res://tests/e2e/Play_fail.tscn" % self.repo)
        self.assertIn("ERROR: assertion failed", fail["log_excerpt"])
        # no build, no simulator
        types = {e["type"] for e in self.events(out["run"])}
        self.assertFalse(types & {"build_start", "sim_up"})
        self.assertFalse(os.path.exists(os.path.join(self.home, "build")))

    def test_flow_and_from(self):
        code, out = self.cli_json("run", "eldmark", "--flow", "play/Play_ok", env=self.env)
        self.assertEqual((code, out["counts"]["total"], out["status"]), (0, 1, "passed"))
        other = os.path.join(self.tmp, "wt")
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@e.x",
                        "add", "-A"], check=True)
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@e.x",
                        "commit", "-q", "-m", "x"], check=True)
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-q", "-b", "fix", other], check=True)
        code, out = self.cli_json("run", "eldmark", "--flow", "unit/run_all", "--from", other, env=self.env)
        self.assertEqual((code, out["status"]), (0, "passed"))
        with open(self.run_path(out["run"], "request.json")) as f:
            self.assertIn('"branch": "fix"', f.read())

    def test_timeout_kills_the_process_group(self):
        put(os.path.join(self.repo, "tests/e2e/Play_slow.tscn"), "[gd_scene]\n")
        code, out = self.cli_json("run", "eldmark", "--flow", "play/Play_slow", env=self.env)
        self.assertEqual((code, out["status"]), (1, "failed"))
        _, rep = self.cli_json("report", out["run"])
        self.assertEqual(rep["failures"][0]["kind"], "timeout")
        ps = subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True).stdout
        self.assertNotIn("sleep 30", ps)

    def test_dry_run_uses_the_same_names(self):
        code, out = self.cli_json("run", "eldmark", "--suite", "unit,play", "--dry-run")
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertEqual((out["counts"]["total"], out["counts"]["failed"]), (3, 1))
        _, st = self.cli_json("status", out["run"])
        self.assertEqual({f["id"]: f["status"] for f in st["flows"]},
                         {"unit/run_all": "passed", "play/Play_fail": "failed", "play/Play_ok": "passed"})

    def test_plan_and_projects(self):
        _, plan = self.cli_json("plan", "eldmark", "--suite", "play")
        self.assertEqual((plan["flows"], plan["needs_build"], plan["build_s"]), (2, False, 0))
        code, projects = self.cli_json("projects")
        self.assertEqual((code, projects[0]["error"], projects[0]["device"]), (0, None, None))


if __name__ == "__main__":
    unittest.main()
