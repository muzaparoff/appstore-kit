"""Real backend: xcodebuild + simctl + Maestro / XCUITest.

The fake twin lives in backend_fake.py; both expose the same methods so the
scheduler never knows which one it drives.
"""

import json
import os
import re
import shutil
import subprocess
import sys

from . import asc, build, machine, proc, sims

MAESTRO_HOME = os.path.expanduser("~/.maestro/bin")
CRASH_RE = re.compile(r"crash", re.I)
GODOT_FALLBACK = "/opt/homebrew/bin/godot"  # launchd has no Homebrew PATH
NODE_FALLBACK = "/opt/homebrew/bin/node"


def java_home():
    # Same lookup as bin/e2e-run.sh: Maestro needs Java 17+ from Homebrew.
    try:
        prefix = subprocess.run(["brew", "--prefix", "openjdk@17"], capture_output=True,
                                text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        prefix = ""
    jdk = os.path.join(prefix, "libexec/openjdk.jdk/Contents/Home") if prefix else ""
    if not jdk or not os.access(os.path.join(jdk, "bin", "java"), os.X_OK):
        raise RuntimeError("Java 17 missing: brew install openjdk@17")
    return jdk


def maestro_env():
    env = dict(os.environ)
    jdk = java_home()
    env["JAVA_HOME"] = jdk
    env["PATH"] = "%s:%s:%s" % (os.path.join(jdk, "bin"), MAESTRO_HOME, env.get("PATH", ""))
    env["MAESTRO_CLI_NO_ANALYTICS"] = "1"
    return env


def seam_env(app, limits):
    """Seams reach flows as env vars: SEAM_RESET="-e2e.reset" etc."""
    env = {"APP_ID": app["bundle_id"], "E2E_WAIT_MS": str(limits["wait"] * 1000)}
    for name, args in app["seams"].items():
        env["SEAM_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()] = " ".join(args)
    return env


def tail(path, n=40):
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except OSError:
        return ""


# XCTest's last summary line; after it xcodebuild only tidies up.
SUITE_END_RE = re.compile(r"^Test Suite 'Selected tests' (passed|failed) at ")


class RealBackend(object):
    dry_run = False

    def __init__(self):
        self._env = None

    def machine(self):
        return {"ram_free_gb": machine.ram_free_gb(), "disk_free_gb": machine.disk_free_gb()}

    def build(self, app, run_dir, timeout, on_line=None):
        return build.build(app, os.path.join(run_dir, "build.log"), timeout, on_line)

    def release_step(self, phase, cmd, log_path, timeout, cwd, outputs):
        """One external step of a build (godot export, xcodebuild archive).
        `outputs` is for the dry-run twin only."""
        return proc.run(cmd, timeout=timeout, log_path=log_path, cwd=cwd, keep_out=False)

    # --- Apple side ---------------------------------------------------------

    def asc(self):
        return asc.Client(asc.load_settings())

    def altool(self, kind, ipa, log_path, timeout):
        """`xcrun altool --validate-app|--upload-app`. Output goes to the log
        (scrubbed later by the caller); altool finds the key by its id."""
        s = asc.load_settings()
        flag = "--upload-app" if kind == "upload" else "--validate-app"
        cmd = ["xcrun", "altool", flag, "-f", ipa, "-t", "ios", "--apiKey", s.key_id, "--apiIssuer", s.issuer_id]
        env = dict(os.environ)
        key_dir = asc.altool_key_dir(s)
        if key_dir:
            env["API_PRIVATE_KEYS_DIR"] = key_dir
        return proc.run(cmd, timeout=timeout, log_path=log_path, env=env, keep_out=False)

    def unlock_signing(self):
        """Unlock the signing keychain named in the release settings, so that
        codesign never asks a human (SIGNING_KEYCHAIN, SIGNING_KEYCHAIN_PASSWORD;
        both optional). The command goes in on stdin: the password must not
        show in the process list."""
        try:
            with open(asc.env_path()) as f:
                vals = asc.parse_env(f.read())
        except OSError:
            return
        path, pw = vals.get("SIGNING_KEYCHAIN"), vals.get("SIGNING_KEYCHAIN_PASSWORD")
        if not path or not pw:
            return
        asc.SCRUB.add(pw)
        subprocess.run(["security", "-i"], input='unlock-keychain -p %s "%s"\n' % (pw, os.path.expanduser(path)),
                       capture_output=True, text=True, timeout=60)

    def identities(self, team):
        """[(sha1, name)] of valid code-signing identities, one row per hash."""
        self.unlock_signing()  # every signing phase asks for the identity first
        out = proc.run(["security", "find-identity", "-v", "-p", "codesigning"], timeout=60).out
        seen, rows = set(), []
        for m in re.finditer(r'^\s*\d+\) ([0-9A-F]{40}) "(.*)"', out, re.M):
            if m.group(1) not in seen:
                seen.add(m.group(1))
                rows.append((m.group(1), m.group(2)))
        return rows

    def codesign(self, app_path, bundle_id, team):
        return proc.run(["codesign", "-dv", "--verbose=2", app_path], timeout=120).out

    def prepare_golden(self, app):
        return sims.ensure_golden(app["device"], app["runtime"])

    def sim_up(self, app, artifacts, golden, name):
        udid = sims.clone(golden, name)
        try:
            sims.boot(udid)
            sims.install(udid, artifacts["app"])
            refused = sims.grant(udid, app["bundle_id"], app["permissions"])
            if refused:
                print("warning: simctl privacy refused %s on %s" % (", ".join(refused), name),
                      file=sys.stderr, flush=True)
        except Exception:
            sims.delete(udid)
            raise
        return udid

    def sim_down(self, udid):
        sims.delete(udid)

    def screenshot(self, udid, path):
        return sims.screenshot(udid, path)

    def kill_all(self):
        proc.kill_all()

    def rearm(self):
        pass

    def run_flow(self, app, artifacts, flow, udid, outdir, timeout, attempt, on_step, limits):
        if flow["engine"] == "godot":  # a plain subprocess: no simulator, video or screenshot
            return self._godot(app, flow, outdir, timeout, on_step)
        if flow["engine"] == "node":  # likewise; the flow may save its own screenshot.png
            return self._node(app, flow, outdir, timeout, on_step)
        video = os.path.join(outdir, "video.mp4")
        rec = sims.record_video(udid, video)
        try:
            if flow["engine"] == "maestro":
                res = self._maestro(app, flow, udid, outdir, timeout, on_step, limits)
            else:
                res = self._xcuitest(artifacts, flow, udid, outdir, timeout, on_step)
        finally:
            proc.stop(rec)
        if res["status"] != "passed":
            sims.screenshot(udid, os.path.join(outdir, "screenshot.png"))
        elif os.path.exists(video):
            os.unlink(video)  # passing videos are never looked at; save the disk
        return res

    def _godot(self, app, flow, outdir, timeout, on_step):
        """Passes on exit 0, fails on any other code, times out at the flow limit."""
        exe = shutil.which("godot") or GODOT_FALLBACK
        cmd = [exe, "--headless", "--path", app["repo"]]
        if "script" in flow:
            cmd += ["-s", flow["script"]]
        else:
            cmd += ["--fixed-fps", "60", flow["scene"]]
        return _subprocess_flow("godot", cmd, app, outdir, timeout, on_step)

    def _node(self, app, flow, outdir, timeout, on_step):
        """`node <script>` in the repo; same pass/fail/timeout rules as godot."""
        exe = shutil.which("node") or NODE_FALLBACK
        path = os.environ.get("PATH", "")
        if "/opt/homebrew/bin" not in path.split(os.pathsep):  # npx/npm inside flows
            path = os.pathsep.join(p for p in (path, "/opt/homebrew/bin") if p)
        # outdir is <run dir>/flows/<suite>/<name>; the run dir is named by the run id.
        run_id = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(outdir))))
        env = dict(os.environ, PATH=path, E2E_RUN_ID=run_id, E2E_FLOW=flow["id"], E2E_OUT=outdir)
        return _subprocess_flow("node", [exe, flow["script"]], app, outdir, timeout, on_step, env)

    def _maestro(self, app, flow, udid, outdir, timeout, on_step, limits):
        if self._env is None:
            self._env = maestro_env()
        cmd = [os.path.join(MAESTRO_HOME, "maestro"), "--device", udid, "test", "--no-ansi"]
        for k, v in sorted(seam_env(app, limits).items()):
            cmd += ["-e", "%s=%s" % (k, v)]
        cmd += ["--format", "junit", "--output", os.path.join(outdir, "junit.xml"),
                "--test-output-dir", os.path.join(outdir, "maestro"), flow["path"]]
        log = os.path.join(outdir, "log.txt")

        def line(text):
            text = text.strip()
            if text:
                on_step(text[:200])

        r = proc.run(cmd, timeout=timeout, log_path=log, on_line=line, env=self._env,
                     cwd=app["repo"])
        lines = [l for l in r.out.splitlines() if l.strip()]
        crash = [l for l in lines if CRASH_RE.search(l)]
        if r.timed_out:
            return {"status": "timeout", "message": "flow exceeded %ds" % timeout, "crash": None}
        if r.code == 0:
            return {"status": "passed", "message": None, "crash": None}
        if crash:
            return {"status": "crashed", "message": crash[-1][:500], "crash": "\n".join(crash[-20:])}
        failing = [l for l in lines if "FAILED" in l or "Assertion" in l or "Error" in l]
        msg = (failing or lines or ["maestro exited %s" % r.code])[-1]
        return {"status": "failed", "message": msg.strip()[:500], "crash": None}

    def _xcuitest(self, artifacts, flow, udid, outdir, timeout, on_step):
        if not artifacts.get("xctestrun"):
            return {"status": "failed", "message": "no .xctestrun from build-for-testing", "crash": None}
        bundle = os.path.join(outdir, "result.xcresult")
        cmd = ["xcodebuild", "test-without-building", "-xctestrun", artifacts["xctestrun"],
               "-destination", "id=" + udid,
               "-parallel-testing-enabled", "NO", "-resultBundlePath", bundle]
        cmd += ["-only-testing:" + t for t in flow["tests"]]

        def line(text):
            # XCTest activity lines ("t =  1.20s Tap ...") are the live steps.
            m = re.match(r"^\s*t =\s+[\d.]+s\s+(.*)$", text)
            if m:
                on_step(m.group(1)[:200])

        verdict = {}

        def finished(text):
            m = SUITE_END_RE.match(text)
            if m:
                verdict["passed"] = m.group(1) == "passed"
            return bool(m)

        r = proc.run(cmd, timeout=timeout, log_path=os.path.join(outdir, "log.txt"), on_line=line,
                     done=finished)
        if r.timed_out and "passed" not in verdict:
            return {"status": "timeout", "message": "test exceeded %ds" % timeout, "crash": None}
        if r.code == 0 or verdict.get("passed"):
            return {"status": "passed", "message": None, "crash": None}
        failures = self._xcresult_failures(bundle)
        msg = failures[0] if failures else "xcodebuild exited %s" % r.code
        crashes = [f for f in failures if CRASH_RE.search(f)]
        if crashes:
            return {"status": "crashed", "message": crashes[0][:500], "crash": "\n".join(crashes)}
        return {"status": "failed", "message": msg[:500], "crash": None}

    def _xcresult_failures(self, bundle):
        if not os.path.exists(bundle):
            return []
        r = proc.run(["xcrun", "xcresulttool", "get", "test-results", "summary",
                      "--path", bundle, "--compact"], timeout=60)
        try:
            data = json.loads(r.out)
        except ValueError:
            return []
        return ["%s: %s" % (f.get("testName", "?"), f.get("failureText", ""))
                for f in data.get("testFailures", [])]


def _subprocess_flow(tool, cmd, app, outdir, timeout, on_step, env=None):
    """Passes on exit 0, fails on any other code, times out at the flow limit."""
    def line(text):
        if text.strip():
            on_step(text.strip()[:200])

    try:
        r = proc.run(cmd, timeout=timeout, log_path=os.path.join(outdir, "log.txt"),
                     on_line=line, cwd=app["repo"], env=env)
    except OSError as e:
        return {"status": "failed", "message": "cannot start %s: %s" % (tool, e), "crash": None}
    if r.timed_out:
        return {"status": "timeout", "message": "flow exceeded %ds" % timeout, "crash": None}
    if r.code == 0:
        return {"status": "passed", "message": None, "crash": None}
    lines = [l.strip() for l in r.out.splitlines() if l.strip()]
    msg = " | ".join(lines[-3:]) or "%s exited %s" % (tool, r.code)
    return {"status": "failed", "message": msg[-500:], "crash": None}
