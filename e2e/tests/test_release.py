"""The `build` run type (RELEASE-PLAN.md step 2): config, phases, report, locks.

Dry runs use the fake backend. Real-backend tests put fake `godot` and
`xcodebuild` scripts first on PATH, so neither tool needs to be installed."""

import json
import os
import signal
import stat
import subprocess
import sys
import time
import unittest

import yaml

from e2ekit import config, locks, store
from tests.helpers import E2E_DIR, HomeCase
from tests.test_godot import GODOT_YML, put

RELEASE_BLOCK = """\
release:
  engine: godot
  preset: iOS
  export_to: Eldmark.xcodeproj
  scheme: Eldmark
  bundle_id: com.muzaparoff.eldmark
  team_id: 83HPSY452Y
  version_from: export_presets.cfg
  gate: [unit]
  limits: {{build: {build}}}
"""

PRESETS = """\
[preset.0]

name="macOS"
platform="macOS"

[preset.0.options]

application/short_version="9.9.9"

[preset.1]

name="iOS"
platform="iOS"
export_path="build/ios/Eldmark.xcodeproj"

[preset.1.options]

application/bundle_identifier="com.muzaparoff.eldmark"
application/short_version="0.1.0"
application/version="0.1.0"
"""

# Behaviour follows env vars so one script serves every test.
FAKE_GODOT = """#!/bin/sh
case "$*" in
  *--export-release*)
    echo "args: $*"
    echo "ERROR: Node already has a parent"
    case "$E2E_T_EXPORT" in
      fail) echo "ERROR: export template missing"; exit 7 ;;
      slow) sleep 300 & echo $! > "$E2E_T_PIDFILE"; sleep 300; exit 0 ;;
    esac
    for last; do :; done
    mkdir -p "$last" && echo proj > "$last/project.pbxproj"
    exit 0 ;;
esac
echo "unit ok"
"""

FAKE_XCODEBUILD = """#!/bin/sh
echo "args: $*"
while [ $# -gt 0 ]; do
  [ "$1" = "-archivePath" ] && out="$2"
  shift
done
if [ "$E2E_T_ARCHIVE" = fail ]; then echo "error: no signing"; exit 65; fi
mkdir -p "$out/Products/Applications/Eldmark.app"
echo plist > "$out/Products/Applications/Eldmark.app/Info.plist"
echo bin > "$out/Products/Applications/Eldmark.app/Eldmark"; chmod 755 "$out/Products/Applications/Eldmark.app/Eldmark"
echo "** ARCHIVE SUCCEEDED **"
"""


def script(path, text):
    put(path, text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


class ReleaseCase(HomeCase):
    def make_release(self, project="eldmark", build="1m", yml=GODOT_YML, block=None, presets=PRESETS):
        repo = os.path.join(self.tmp, "repo-" + project)
        for d in ("tests/unit", "tests/e2e", "e2e"):
            os.makedirs(os.path.join(repo, d), exist_ok=True)
        put(os.path.join(repo, "tests/unit/run_all.gd"), "extends SceneTree\n")
        put(os.path.join(repo, "tests/e2e/Play_ok.tscn"), "[gd_scene]\n")
        put(os.path.join(repo, "tests/e2e/Play_fail.tscn"), "[gd_scene]\n")
        put(os.path.join(repo, "export_presets.cfg"), presets)
        text = yml.format(project=project) + (block if block is not None else RELEASE_BLOCK.format(build=build))
        put(os.path.join(repo, "e2e", "app.yml"), text)
        repo = os.path.realpath(repo)
        self.assertEqual(self.cli("add", repo).returncode, 0)
        return repo

    def fake_tools(self):
        d = os.path.join(self.tmp, "bin")
        os.makedirs(d, exist_ok=True)
        script(os.path.join(d, "godot"), FAKE_GODOT)
        script(os.path.join(d, "xcodebuild"), FAKE_XCODEBUILD)
        return {"PATH": d + os.pathsep + os.environ.get("PATH", "")}

    def rel_path(self, rid, *parts):
        project = rid.rpartition("-rel-")[0]
        return os.path.join(self.home, project, "releases", rid, *parts)

    def build(self, *args, env=None, project="eldmark"):
        code, out = self.cli_json("build", project, *args, env=env)
        return code, out

    def report(self, rid):
        with open(self.rel_path(rid, "report.json")) as f:
            return json.load(f)

    def steps(self, rep):
        return [(s["phase"], s["status"]) for s in rep["steps"]]


# --- config ----------------------------------------------------------------

def app_data(block):
    return yaml.safe_load(GODOT_YML.format(project="eldmark") + block)


class ReleaseConfig(unittest.TestCase):
    def load(self, **over):
        data = app_data(RELEASE_BLOCK.format(build="1m"))
        data["release"].update(over)
        return config.validate_app(data, ".")

    def refused(self, match, **over):
        with self.assertRaises(config.ConfigError) as cm:
            self.load(**over)
        self.assertIn(match, str(cm.exception))

    def test_project_without_block_has_no_release(self):
        app = config.validate_app(yaml.safe_load(GODOT_YML.format(project="eldmark")), ".")
        self.assertIsNone(app["release"])

    def test_godot_block_is_normalised(self):
        rel = self.load()["release"]
        self.assertEqual((rel["engine"], rel["preset"], rel["export_to"], rel["scheme"]),
                         ("godot", "iOS", "Eldmark.xcodeproj", "Eldmark"))
        self.assertEqual((rel["bundle_id"], rel["team_id"], rel["gate"]),
                         ("com.muzaparoff.eldmark", "83HPSY452Y", ["unit"]))
        self.assertEqual(rel["limits"], {"build": 60, "upload": 1200, "processing": 1800})

    def test_limits_default_and_clamp(self):
        rel = self.load(limits={"build": "99h", "processing": 0})["release"]
        self.assertEqual(rel["limits"]["build"], 3600)
        self.assertEqual(rel["limits"]["processing"], 1)
        app = self.load(limits={"build": "99h"})
        self.assertEqual([h["limit"] for h in app["limit_hits"] if h["limit"].startswith("release.")],
                         ["release.build"])
        self.assertEqual(self.load(limits=None)["release"]["limits"]["build"], 2400)

    def test_unknown_keys_refused(self):
        self.refused("unknown key", signing={"identity": "pin"})
        self.refused("unknown key", limits={"build": "1m", "bogus": 1})

    def test_required_keys(self):
        for key in ("preset", "export_to", "scheme", "bundle_id", "team_id", "version_from"):
            data = app_data(RELEASE_BLOCK.format(build="1m"))
            del data["release"][key]
            with self.assertRaises(config.ConfigError, msg=key) as cm:
                config.validate_app(data, ".")
            self.assertIn(key, str(cm.exception))

    def test_values_are_checked(self):
        self.refused("engine", engine="swift")
        self.refused("gate", gate=["nope"])
        self.refused("gate", gate="unit")
        self.refused("export_to", export_to="/tmp/Eldmark.xcodeproj")
        self.refused("export_to", export_to="../Eldmark.xcodeproj")
        self.refused("export_to", export_to="Eldmark.app")
        self.refused("team_id", team_id="short")
        self.refused("bundle_id", bundle_id="no spaces.allowed here")
        self.refused("version_from", version_from="Info.plist")
        self.refused("preset", preset="")
        self.refused("scheme", scheme="a;b")
        with self.assertRaises(config.ConfigError):
            config.validate_app(dict(app_data(RELEASE_BLOCK.format(build="1m")), release="godot"), ".")

    def test_gate_defaults_to_nothing(self):
        data = app_data(RELEASE_BLOCK.format(build="1m"))
        del data["release"]["gate"]
        self.assertEqual(config.validate_app(data, ".")["release"]["gate"], [])

    def test_xcode_engine_is_checked_for_shape_only(self):
        block = ("release:\n  engine: xcode\n  scheme: Camipack\n  bundle_id: com.muzaparoff.camipack\n"
                 "  team_id: 83HPSY452Y\n  export_options: ExportOptions.plist\n"
                 "  build_number_offset: 20\n  gate: [unit]\n")
        rel = config.validate_app(app_data(block), ".")["release"]
        self.assertEqual((rel["engine"], rel["build_number_offset"]), ("xcode", 20))
        with self.assertRaises(config.ConfigError):  # godot-only key
            config.validate_app(app_data(block + "  preset: iOS\n"), ".")

    def test_godot_engine_needs_a_godot_project(self):
        from tests.helpers import APP_YML
        data = yaml.safe_load(APP_YML.format(project="demo", extra=""))
        data["release"] = app_data(RELEASE_BLOCK.format(build="1m"))["release"]
        with self.assertRaises(config.ConfigError) as cm:
            config.validate_app(data, ".")
        self.assertIn("kind godot", str(cm.exception))


# --- runs ------------------------------------------------------------------

class BuildDry(ReleaseCase):
    def test_phase_order_report_and_folder(self):
        self.make_release()
        code, out = self.build("--dry-run")
        self.assertEqual((code, out["status"]), (0, "passed"))
        rid = out["release"]
        self.assertEqual(rid, "eldmark-rel-1")
        rep = self.report(rid)
        self.assertEqual(self.steps(rep), [("gate", "passed"), ("export", "passed"), ("archive", "passed")])
        self.assertEqual((rep["version"], rep["signed"], rep["dry_run"], rep["type"]),
                         ("0.1.0", False, True, "build"))
        self.assertEqual(rep["gate"]["suites"], ["unit"])
        self.assertEqual(rep["gate"]["status"], "passed")
        self.assertTrue(rep["gate"]["run"].startswith("eldmark-"))
        self.assertGreater(rep["artifacts"]["archive"]["size_bytes"], 0)
        types = [e["type"] for e in self.events_of(rid)]
        starts = [e["phase"] for e in self.events_of(rid) if e["type"] == "phase_start"]
        self.assertEqual(starts, ["gate", "export", "archive"])
        self.assertEqual(types[0], "queued")
        self.assertEqual(types[-1], "done")
        for phase in ("export", "archive"):
            self.assertTrue(os.path.isfile(self.rel_path(rid, "steps", phase + ".log")))
        with open(self.rel_path(rid, "request.json")) as f:
            req = json.load(f)
        self.assertEqual((req["type"], req["project"], req["requested_by"]), ("build", "eldmark", "cli"))
        # the gate is a normal run in the project's history
        self.assertEqual(self.cli_json("status", rep["gate"]["run"])[1]["status"], "passed")

    def events_of(self, rid):
        with open(self.rel_path(rid, "events.ndjson")) as f:
            return [json.loads(l) for l in f if l.strip()]

    def test_folder_is_read_only_and_hash_is_recorded(self):
        self.make_release()
        _, out = self.build("--dry-run")
        rid = out["release"]
        rdir = self.rel_path(rid)
        self.assertEqual(stat.S_IMODE(os.stat(rdir).st_mode), 0o555)
        with self.assertRaises(OSError):
            put(os.path.join(rdir, "report.json"), "x")
        with self.assertRaises(OSError):
            put(os.path.join(rdir, "new.txt"), "x")
        lines = store.read_ndjson(os.path.join(self.home, "eldmark", "releases.ndjson"))
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["release"], lines[0]["status"], lines[0]["version"],
                          lines[0]["build"], lines[0]["commit"]),
                         (rid, "passed", "0.1.0", None, self.report(rid)["commit"]))
        self.assertEqual(lines[0]["sha256"], store.sha256_file(self.rel_path(rid, "report.json")))
        code, rows = self.cli_json("verify", "eldmark")
        self.assertEqual([r["status"] for r in rows if r.get("release") == rid], ["ok"])
        os.chmod(rdir, 0o755)
        os.chmod(self.rel_path(rid, "report.json"), 0o644)
        with open(self.rel_path(rid, "report.json"), "a") as f:
            f.write(" ")
        code, rows = self.cli_json("verify", "eldmark")
        self.assertEqual((code, [r["status"] for r in rows if r.get("release") == rid]), (1, ["tampered"]))

    def test_build_number_file_is_created_and_not_spent(self):
        self.make_release()
        path = os.path.join(self.home, "eldmark", "build_number")
        self.assertFalse(os.path.exists(path))
        _, out = self.build("--dry-run")
        with open(path) as f:
            self.assertEqual(f.read().strip(), "0")
        put(path, "7\n")
        _, out = self.build("--dry-run")
        with open(path) as f:
            self.assertEqual(f.read().strip(), "7")
        rep = self.report(out["release"])
        self.assertEqual((rep["build_number"], rep["build_number_last"]), (None, 7))

    def test_ids_count_up_and_list(self):
        self.make_release()
        self.build("--dry-run")
        _, out = self.build("--dry-run")
        self.assertEqual(out["release"], "eldmark-rel-2")
        code, rows = self.cli_json("builds", "eldmark")
        self.assertEqual([r["release"] for r in rows], ["eldmark-rel-2", "eldmark-rel-1"])
        self.assertEqual((rows[0]["status"], rows[0]["version"], rows[0]["signed"]), ("passed", "0.1.0", False))
        r = self.cli("builds", "eldmark")
        self.assertIn("eldmark-rel-2", r.stdout)
        code, rep = self.cli_json("build-report", "eldmark-rel-1")
        self.assertEqual((code, rep["release"], rep["final"]), (0, "eldmark-rel-1", True))
        self.assertEqual(self.cli("build-report", "eldmark-rel-99", check=False).returncode, 1)

    def test_gate_failure_stops_before_export(self):
        block = RELEASE_BLOCK.format(build="1m").replace("gate: [unit]", "gate: [play]")
        self.make_release(block=block)
        code, out = self.build("--dry-run")
        self.assertEqual((code, out["status"]), (1, "failed"))
        rep = self.report(out["release"])
        self.assertEqual(self.steps(rep), [("gate", "failed")])
        self.assertEqual(rep["failures"][0]["phase"], "gate")
        self.assertIn("play/Play_fail", rep["failures"][0]["message"])
        self.assertFalse(os.path.exists(self.rel_path(out["release"], "steps", "export.log")))

    def test_empty_gate_skips_the_phase(self):
        block = RELEASE_BLOCK.format(build="1m").replace("  gate: [unit]\n", "")
        self.make_release(block=block)
        _, out = self.build("--dry-run")
        rep = self.report(out["release"])
        self.assertEqual(self.steps(rep), [("export", "passed"), ("archive", "passed")])
        self.assertIsNone(rep["gate"])

    def test_dry_export_failure_stops_before_archive(self):
        self.make_release()
        code, out = self.build("--dry-run", env={"E2E_FAKE_BUILD_FAIL": "export"})
        self.assertEqual((code, out["status"]), (1, "failed"))
        rep = self.report(out["release"])
        self.assertEqual(self.steps(rep), [("gate", "passed"), ("export", "failed")])
        self.assertIn("ERROR", rep["failures"][0]["log_tail"])

    def test_xcode_engine_is_refused_at_run_time(self):
        block = ("release:\n  engine: xcode\n  scheme: Eldmark\n  bundle_id: com.muzaparoff.eldmark\n"
                 "  team_id: 83HPSY452Y\n")
        self.make_release(block=block)
        r = self.cli("build", "eldmark", "--dry-run", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not built yet", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "eldmark", "releases")))

    def test_no_release_block_refuses(self):
        self.make_godot_plain()
        r = self.cli("build", "eldmark", "--dry-run", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no release block", r.stderr)

    def make_godot_plain(self):
        from tests.test_godot import GodotCase
        repo = GodotCase.make_godot(self)
        self.assertEqual(self.cli("add", repo).returncode, 0)

    def test_unreadable_version_refused_before_anything(self):
        self.make_release(presets=PRESETS.replace('application/short_version="0.1.0"', 'application/short_version="x"'))
        r = self.cli("build", "eldmark", "--dry-run", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("version", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "eldmark", "releases")))

    def test_project_lock_is_taken(self):
        self.make_release()
        lk = locks.project_lock("eldmark")
        self.assertTrue(lk.try_acquire("test"))
        try:
            r = self.cli("build", "eldmark", "--dry-run", check=False)
        finally:
            lk.release()
        self.assertEqual(r.returncode, 1)
        self.assertIn("already has a run in progress", r.stderr)
        self.assertEqual(self.cli("build", "eldmark", "--dry-run").returncode, 0)

    def test_stop_ends_a_detached_build(self):
        self.make_release()
        env = {"E2E_FAKE_BUILD_SLOW": "export"}
        code, out = self.build("--dry-run", "--detach", env=env)
        rid = out["release"]
        self.assertEqual(code, 0)
        deadline = time.time() + 20
        while time.time() < deadline:
            st = store.read_json(self.rel_path(rid, "state.json")) or {}
            if st.get("phase") == "export" and st.get("status") == "running":
                break
            time.sleep(0.1)
        _, status = self.cli_json("status")
        self.assertEqual([b["release"] for b in status["builds"]], [rid])
        self.assertIn(rid, self.cli("status").stdout)
        _, res = self.cli_json("stop", rid, "--wait", "20")
        self.assertEqual(res[0]["status"], "stopped")
        rep = self.report(rid)
        self.assertEqual(rep["status"], "stopped")
        self.assertEqual(self.steps(rep)[-1], ("export", "stopped"))
        self.assertFalse(locks.is_busy(os.path.join(self.home, "engine", "build.lock")))
        self.assertFalse(locks.is_busy(os.path.join(self.home, "engine", "project-eldmark.lock")))

    def test_retention_keeps_only_the_latest_archive(self):
        self.make_release()
        _, a = self.build("--dry-run")
        arch = lambda rid: self.rel_path(rid, "artifacts", "Eldmark.xcarchive")  # noqa: E731
        self.assertTrue(os.path.isdir(arch(a["release"])))
        _, b = self.build("--dry-run")
        self.assertFalse(os.path.exists(os.path.join(self.rel_path(a["release"]), "artifacts")))
        self.assertTrue(os.path.isdir(arch(b["release"])))
        self.assertEqual(self.report(a["release"])["status"], "passed")  # the report stays
        self.assertEqual(self.cli_json("verify", "eldmark")[0], 0)
        # a failed build leaves the last good archive alone
        _, c = self.build("--dry-run", env={"E2E_FAKE_BUILD_FAIL": "archive"})
        self.assertEqual(c["status"], "failed")
        self.assertTrue(os.path.isdir(arch(b["release"])))

    def test_existing_projects_see_nothing_new(self):
        repo = self.make_repo("demo")
        self.assertEqual(self.cli("add", repo).returncode, 0)
        _, projects = self.cli_json("projects")
        self.assertNotIn("release", projects[0])
        _, status = self.cli_json("status")
        self.assertEqual(set(status), {"machine", "runs"})
        _, out = self.cli_json("run", "demo", "--suite", "smoke", "--dry-run")
        self.assertEqual(out["status"], "passed")
        _, brief = self.cli_json("brief", "demo")
        self.assertNotIn("last_build", brief["projects"][0])
        self.assertFalse(os.path.exists(os.path.join(self.home, "demo", "releases")))
        self.assertEqual(self.cli("build", "demo", "--dry-run", check=False).returncode, 1)

    def test_status_projects_brief_mention_builds(self):
        self.make_release()
        self.build("--dry-run")
        _, projects = self.cli_json("projects")
        self.assertEqual(projects[0]["release"]["engine"], "godot")
        # a dry build is practice: brief ignores it, like it ignores dry test runs
        _, brief = self.cli_json("brief", "eldmark")
        self.assertNotIn("last_build", brief["projects"][0])


class BuildReal(ReleaseCase):
    """Fake godot and xcodebuild on PATH: the real backend, its commands, its kills."""

    def setUp(self):
        super().setUp()
        self.env = self.fake_tools()
        self.repo = self.make_release(build="30s")
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@e.x"]
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "x"], check=True)

    def test_commands_and_unsigned_report(self):
        code, out = self.build(env=self.env)
        self.assertEqual((code, out["status"]), (0, "passed"))
        rid = out["release"]
        rep = self.report(rid)
        self.assertFalse(rep["signed"])
        self.assertFalse(rep["dry_run"])
        self.assertRegex(rep["commit"], r"^[0-9a-f]{7,}$")
        self.assertFalse(rep["dirty"])
        export_dir = os.path.join(self.home, "build", "eldmark", "release-export")
        with open(self.rel_path(rid, "steps", "export.log")) as f:
            log = f.read()
        self.assertIn("--headless --path %s --export-release iOS %s" % (
            self.repo, os.path.join(export_dir, "Eldmark.xcodeproj")), log)
        with open(self.rel_path(rid, "steps", "archive.log")) as f:
            log = f.read()
        for part in ("-project %s" % os.path.join(export_dir, "Eldmark.xcodeproj"), "-scheme Eldmark",
                     "-configuration Release", "-sdk iphoneos", "-destination generic/platform=iOS",
                     "-archivePath %s" % os.path.join(self.rel_path(rid, "artifacts", "Eldmark.xcarchive")),
                     "CODE_SIGNING_ALLOWED=NO", "CODE_SIGNING_REQUIRED=NO archive"):
            self.assertIn(part, log)
        binary = self.rel_path(rid, "artifacts", "Eldmark.xcarchive", "Products", "Applications",
                               "Eldmark.app", "Eldmark")
        self.assertEqual(stat.S_IMODE(os.stat(binary).st_mode), 0o555)  # read-only, still executable
        self.assertEqual(stat.S_IMODE(os.stat(self.rel_path(rid, "report.json")).st_mode), 0o444)
        self.assertEqual(rep["artifacts"]["archive"]["app"], "Eldmark.app")
        # nothing was written into the app repo, apart from git's own files
        self.assertEqual(subprocess.run(["git", "-C", self.repo, "status", "--porcelain"],
                                        capture_output=True, text=True).stdout.strip(), "")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "build")))
        # brief mentions a real build
        _, brief = self.cli_json("brief", "eldmark")
        self.assertEqual(brief["projects"][0]["last_build"]["release"], rid)
        self.assertIn("eldmark-rel-1 passed 0.1.0 unsigned", self.cli("brief", "eldmark").stdout)

    def test_failing_export_stops_before_archive_with_log_tail(self):
        code, out = self.build(env=dict(self.env, E2E_T_EXPORT="fail"))
        self.assertEqual((code, out["status"]), (1, "failed"))
        rep = self.report(out["release"])
        self.assertEqual(self.steps(rep), [("gate", "passed"), ("export", "failed")])
        fail = rep["failures"][0]
        self.assertEqual((fail["phase"], fail["kind"]), ("export", "failed"))
        self.assertIn("exit 7", fail["message"])
        self.assertIn("export template missing", fail["log_tail"])
        self.assertFalse(os.path.exists(self.rel_path(out["release"], "steps", "archive.log")))
        self.assertFalse(locks.is_busy(os.path.join(self.home, "engine", "build.lock")))

    def test_failing_archive(self):
        code, out = self.build(env=dict(self.env, E2E_T_ARCHIVE="fail"))
        rep = self.report(out["release"])
        self.assertEqual(self.steps(rep)[-1], ("archive", "failed"))
        self.assertIn("error: no signing", rep["failures"][0]["log_tail"])

    def test_timeout_kills_the_process_group(self):
        pidfile = os.path.join(self.tmp, "child.pid")
        block = RELEASE_BLOCK.format(build="2s")
        put(os.path.join(self.repo, "e2e", "app.yml"), GODOT_YML.format(project="eldmark") + block)
        t0 = time.time()
        code, out = self.build(env=dict(self.env, E2E_T_EXPORT="slow", E2E_T_PIDFILE=pidfile))
        self.assertLess(time.time() - t0, 60)
        self.assertEqual((code, out["status"]), (1, "failed"))
        rep = self.report(out["release"])
        fail = rep["failures"][0]
        self.assertEqual((fail["phase"], fail["kind"]), ("export", "timeout"))
        self.assertEqual(self.steps(rep)[-1], ("export", "timeout"))
        with open(pidfile) as f:
            child = int(f.read().strip())
        time.sleep(0.3)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_gate_runs_on_the_real_backend_too(self):
        _, out = self.build(env=self.env)
        gate_run = self.report(out["release"])["gate"]["run"]
        rep = self.cli_json("report", gate_run)[1]
        self.assertEqual(rep["status"], "passed")
        self.assertFalse(rep["dry_run"])

    def test_from_another_checkout(self):
        other = os.path.join(self.tmp, "wt")
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-q", "-b", "fix", other], check=True)
        _, out = self.build("--from", other, env=self.env)
        self.assertEqual(out["status"], "passed")
        with open(self.rel_path(out["release"], "request.json")) as f:
            req = json.load(f)
        self.assertEqual((req["branch"], req["from"]), ("fix", os.path.realpath(other)))


if __name__ == "__main__":
    unittest.main()
