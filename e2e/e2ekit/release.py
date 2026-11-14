"""The `build` run type: gate, Godot export, unsigned archive (RELEASE-PLAN.md).

One folder per build, beside the test runs and never mixed into them:
<project>/releases/<project>-rel-<n>/ with request.json, state.json,
events.ndjson, steps/<phase>.log, artifacts/, then report.json once, the folder
read-only, and one line with the report's hash in <project>/releases.ndjson.

No signing, no upload, no App Store Connect in this slice: the archive is
built with CODE_SIGNING_ALLOWED=NO and the report says "signed": false.
"""

import os
import re
import shutil
import signal
import threading
import time
import traceback

from . import lifecycle, locks, store
from .scheduler import FAILED

PHASES = ("gate", "export", "archive")
# A build needs room for an export plus an archive, not for simulators.
BUILD_DISK_FREE_GB = 5
VERSION_RE = re.compile(r"^\d+(\.\d+){0,2}$")
GODOT_FALLBACK = "/opt/homebrew/bin/godot"  # launchd has no Homebrew PATH
TAIL_LINES = 40


class ReleaseError(lifecycle.RunError):
    pass


def godot_exe():
    return shutil.which("godot") or GODOT_FALLBACK


def export_root(project):
    """Where Godot writes its Xcode project: the engine's kept build folder
    (beside DerivedData), so the app repo stays untouched. Godot only needs a
    path; one outside the repo works, and a failed export leaves its files here
    to look at. Wiped before every export (Godot wants an empty target)."""
    return os.path.join(store.home(), "build", project, "release-export")


def read_version(repo, preset):
    """application/short_version of the named preset in export_presets.cfg."""
    path = os.path.join(repo, "export_presets.cfg")
    try:
        with open(path, errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        raise ReleaseError("version: cannot read %s" % path)
    sections, cur = {}, None
    for ln in lines:
        ln = ln.strip()
        m = re.match(r"^\[(.+)\]$", ln)
        if m:
            cur = sections.setdefault(m.group(1), {})
        elif cur is not None and "=" in ln and not ln.startswith(";"):
            k, _, v = ln.partition("=")
            cur[k.strip()] = v.strip().strip('"')
    for name, body in sections.items():
        if re.match(r"^preset\.\d+$", name) and body.get("name") == preset:
            v = sections.get(name + ".options", {}).get("application/short_version", "")
            if not VERSION_RE.match(v):
                raise ReleaseError("version: application/short_version of preset %r is %r, "
                                   "want like 1.2.3" % (preset, v))
            return v
    raise ReleaseError("version: no preset named %r in export_presets.cfg" % preset)


def build_number_file(project):
    return os.path.join(store.project_dir(project), "build_number")


def read_build_number(project):
    """The counter's last handed-out number. Created as 0 when absent; an
    unsigned build only reads it, a later signed release will spend it."""
    path = build_number_file(project)
    if not os.path.exists(path):
        store.ensure_dir(store.project_dir(project))
        with open(path, "w") as f:
            f.write("0\n")
    try:
        with open(path) as f:
            return int(f.read().strip())
    except ValueError:
        raise ReleaseError("%s does not hold a number" % path)


def git_dirty(repo):
    import subprocess
    try:
        r = subprocess.run(["git", "-C", repo, "status", "--porcelain"], capture_output=True,
                           text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(r.stdout.strip()) if r.returncode == 0 else None


def tail(path, n=TAIL_LINES):
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except OSError:
        return ""


def tree_size(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


class Release(object):
    """Owns state.json / events.ndjson / report.json of one build."""

    def __init__(self, app, backend, rid, request, project_lock, version, build_number_last):
        self.app = app
        self.rel = app["release"]
        self.project = app["project"]
        self.backend = backend
        self.id = rid
        self.dir = store.release_dir(rid)
        self.request = request
        self.project_lock = project_lock
        self.version = version
        self.build_number_last = build_number_last
        self.mu = threading.RLock()
        self.stopping = False
        self.build_lock = None
        self.t0 = time.time()
        self.steps = []
        self.failures = []
        self.gate = None
        self.archive = None
        self.name = self.rel["scheme"]
        self.target = os.path.join(export_root(self.project), self.rel["export_to"])
        self.state = {
            "release": rid, "project": self.project, "type": "build", "status": "queued",
            "phase": "starting", "started": store.now_iso(), "updated": store.now_iso(),
            "finished": None, "elapsed_s": 0, "commit": request["commit"], "version": version,
            "signed": False, "dry_run": backend.dry_run, "steps": self.steps, "pid": os.getpid(),
        }

    # --- state ------------------------------------------------------------

    def save(self):
        with self.mu:
            self.state["updated"] = store.now_iso()
            self.state["elapsed_s"] = int(time.time() - self.t0)
            store.atomic_write_json(os.path.join(self.dir, "state.json"), self.state)

    def event(self, type_, **kw):
        ev = {"ts": store.now_iso(), "type": type_, "release": self.id}
        ev.update(kw)
        store.append_ndjson(os.path.join(self.dir, "events.ndjson"), ev)

    def phase(self, status, phase):
        with self.mu:
            self.state["status"] = status
            self.state["phase"] = phase
        self.save()

    def request_stop(self, signum=None, frame=None):
        if not self.stopping:
            self.stopping = True
            try:
                self.event("stop_requested", signal=signum)
            except OSError:
                pass

    def _handlers(self):
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)

    # --- lifecycle --------------------------------------------------------

    def execute(self):
        self._handlers()
        self.save()
        self.event("queued", gate=self.rel["gate"], dry_run=self.backend.dry_run)
        for hit in self.app["limit_hits"]:
            if hit["limit"].startswith("release."):
                self.event("limit_hit", text="app.yml %(limit)s=%(asked)s clamped to %(used)s" % hit, **hit)
        error = None
        try:
            self._body()
        except Exception as e:
            error = e
            self.event("log", level="error", text="%s\n%s" % (e, traceback.format_exc()[-2000:]))
        finally:
            self._finalize(error)
        return self.state["status"]

    def _body(self):
        if self.rel["gate"]:
            if not self._gate() or self.stopping:
                return
        self.phase("queued", "export")
        self.build_lock = locks.build_lock()
        self.event("waiting_build_slot")
        if not self.build_lock.acquire(self.id, should_stop=lambda: self.stopping):
            return
        if not self._export() or self.stopping:
            return
        self._archive()

    def _gate(self):
        """The project's gate suites on this commit, as an ordinary test run:
        it lands in the project's history like any other, so the same
        machinery, limits and reports apply. It runs inside this build's
        project lock (HeldLock) and before the build lock is taken."""
        self._phase_start("gate")
        t0 = time.time()
        run = lifecycle.create(self.app, self.rel["gate"], self.backend, self.request["requested_by"],
                               source=self.request.get("from"), held_lock=lifecycle.HeldLock(),
                               disk_gb=BUILD_DISK_FREE_GB)
        self.gate = {"suites": list(self.rel["gate"]), "run": run.id, "status": None}
        self.event("gate_run", run=run.id)
        try:
            status = run.execute()  # installs its own signal handlers
        finally:
            self._handlers()
            if not self.stopping:
                self.backend.rearm()
        self.gate["status"] = status
        if status == "stopped":
            self.stopping = True
        bad = ["%s (%s)" % (f["id"], f["status"]) for f in run.state["flows"] if f["status"] in FAILED]
        ok = status == "passed"
        self._phase_end("gate", "stopped" if self.stopping else ("passed" if ok else "failed"), t0, None)
        if not ok and not self.stopping:
            self.failures.append({
                "phase": "gate", "kind": "failed", "log_tail": "",
                "message": "gate run %s %s%s" % (run.id, status, ": " + ", ".join(bad) if bad else "")})
        return ok

    def _export(self):
        root = export_root(self.project)
        shutil.rmtree(root, ignore_errors=True)  # Godot wants an empty or absent folder
        os.makedirs(os.path.dirname(self.target), exist_ok=True)
        cmd = [godot_exe(), "--headless", "--path", self.app["repo"],
               "--export-release", self.rel["preset"], self.target]
        outputs = {os.path.join(self.target, "project.pbxproj"): b"dry-run\n"}
        ok = self._step("export", cmd, root, outputs)
        if ok and not os.path.isdir(self.target):
            self._fail("export", "failed", "export finished but %s was not written" % self.rel["export_to"],
                       os.path.join(self.dir, "steps", "export.log"))
            return False
        return ok

    def _archive(self):
        art = store.ensure_dir(os.path.join(self.dir, "artifacts"))
        path = os.path.join(art, self.name + ".xcarchive")
        cmd = ["xcodebuild", "-project", self.target, "-scheme", self.rel["scheme"],
               "-configuration", "Release", "-sdk", "iphoneos", "-destination", "generic/platform=iOS",
               "-archivePath", path, "CODE_SIGNING_ALLOWED=NO", "CODE_SIGNING_REQUIRED=NO", "archive"]
        app_dir = os.path.join(path, "Products", "Applications", self.name + ".app")
        outputs = {os.path.join(app_dir, "Info.plist"): b"dry-run\n",
                   os.path.join(path, "dry-run.bin"): b"0" * 4096}
        if not self._step("archive", cmd, os.path.dirname(self.target), outputs):
            return False
        apps = [n for n in os.listdir(os.path.join(path, "Products", "Applications"))
                if n.endswith(".app")] if os.path.isdir(os.path.join(path, "Products", "Applications")) else []
        if not apps:
            self._fail("archive", "failed", "archive has no .app in Products/Applications",
                       os.path.join(self.dir, "steps", "archive.log"))
            return False
        self.archive = {"path": os.path.join("artifacts", os.path.basename(path)),
                        "size_bytes": tree_size(path), "app": apps[0]}
        return True

    # --- one external step ------------------------------------------------

    def _phase_start(self, phase):
        self.phase("running", phase)
        self.event("phase_start", phase=phase)

    def _phase_end(self, phase, status, t0, log):
        dur = round(time.time() - t0, 1)
        with self.mu:
            self.steps.append({"phase": phase, "status": status, "duration_s": dur, "log": log})
        self.event("phase_end", phase=phase, status=status, duration_s=dur)
        self.save()

    def _fail(self, phase, kind, message, log):
        self.failures.append({"phase": phase, "kind": kind, "message": message, "log_tail": tail(log)})
        for s in self.steps:
            if s["phase"] == phase and s["status"] == "passed":
                s["status"] = kind

    def _step(self, phase, cmd, cwd, outputs):
        self._phase_start(phase)
        t0 = time.time()
        timeout = self.rel["limits"]["build"]
        steps_dir = store.ensure_dir(os.path.join(self.dir, "steps"))
        log = os.path.join(steps_dir, phase + ".log")
        rel_log = os.path.join("steps", phase + ".log")
        os.makedirs(cwd, exist_ok=True)
        try:
            res = lifecycle.in_thread(self.backend.release_step, (phase, cmd, log, timeout, cwd, outputs),
                                      lambda: self.stopping, self.backend.kill_all)
        except OSError as e:
            self._phase_end(phase, "failed", t0, rel_log)
            self.failures.append({"phase": phase, "kind": "failed", "log_tail": tail(log),
                                  "message": "cannot start %s: %s" % (os.path.basename(cmd[0]), e)})
            return False
        if self.stopping:
            self._phase_end(phase, "stopped", t0, rel_log)
            return False
        if res.timed_out:
            self._phase_end(phase, "timeout", t0, rel_log)
            self.failures.append({"phase": phase, "kind": "timeout", "log_tail": tail(log),
                                  "message": "%s timed out after %ds" % (phase, timeout)})
            return False
        if res.code != 0:
            self._phase_end(phase, "failed", t0, rel_log)
            self.failures.append({"phase": phase, "kind": "failed", "log_tail": tail(log),
                                  "message": "%s failed (exit %s)" % (phase, res.code)})
            return False
        self._phase_end(phase, "passed", t0, rel_log)
        return True

    # --- finish -----------------------------------------------------------

    def _safe(self, fn, *args, **kw):
        try:
            fn(*args, **kw)
        except Exception as e:
            try:
                self.event("log", level="error", text="cleanup %s: %s" % (fn.__name__, e))
            except Exception:
                pass

    def _finalize(self, error):
        with self.mu:
            self.state["status"] = "finishing"
            self.state["phase"] = "cleaning up"
        self._safe(self.save)
        self._safe(self.backend.kill_all)
        if self.build_lock:
            self.build_lock.release()
        if self.stopping:
            status = "stopped"
        elif error is not None:
            status = "error"
        elif self.failures:
            status = "failed"
        else:
            status = "passed"
        with self.mu:
            self.state["status"] = status
            self.state["phase"] = "error: %s" % error if error is not None else (
                self.failures[0]["phase"] if self.failures else "done")
            self.state["finished"] = store.now_iso()
        self._safe(self.save)
        self._safe(self.event, "done", status=status)
        self._safe(self._report)
        self._safe(self._retention, status)
        self._safe(store.make_read_only, self.dir)
        self._safe(self._log_line)
        self.project_lock.release()

    def _report(self):
        rep = {
            "release": self.id, "project": self.project, "type": "build", "status": self.state["status"],
            "phase": self.state["phase"], "commit": self.request["commit"], "branch": self.request["branch"],
            "dirty": self.request["dirty"], "version": self.version, "build_number": None,
            "build_number_last": self.build_number_last, "signed": False,
            "dry_run": self.backend.dry_run, "requested_by": self.request["requested_by"],
            "started": self.state["started"], "finished": self.state["finished"],
            "gate": self.gate, "steps": self.steps, "failures": self.failures,
            "artifacts": {"archive": self.archive} if self.archive else {},
            "limits": {"build_s": self.rel["limits"]["build"]},
        }
        store.atomic_write_json(os.path.join(self.dir, "report.json"), rep)

    def _log_line(self):
        store.append_ndjson(store.releases_log(self.project), {
            "release": self.id, "finished": self.state["finished"], "status": self.state["status"],
            "version": self.version, "build": None, "commit": self.request["commit"],
            "sha256": store.sha256_file(os.path.join(self.dir, "report.json"))})

    def _retention(self, status):
        """Only the latest build keeps its .xcarchive. A failed build made none
        that counts, so the last good one stays. A practice (dry) build never
        removes a real archive."""
        if status != "passed" or not self.archive:
            return 0
        removed = 0
        for rid in store.release_ids(self.project):
            if rid == self.id:
                continue
            d = store.release_dir(rid)
            prev = store.read_json(os.path.join(d, "request.json"), {}) or {}
            if self.backend.dry_run and not prev.get("dry_run"):
                continue
            removed += store.remove_from_read_only(os.path.join(d, "artifacts"))
        if removed:
            self.event("log", text="retention removed the archive of %d earlier build(s)" % removed)
        return removed


def create(app, backend, requested_by, source=None):
    """Checks, project lock, build folder, request.json. Returns a Release
    ready to execute(); the caller may fork first (--detach), the project lock
    is inherited by the child."""
    rel = app.get("release")
    if not rel:
        raise ReleaseError("%s has no release block in e2e/app.yml" % app["project"])
    if rel["engine"] != "godot":
        raise ReleaseError("release engine %s: not built yet" % rel["engine"])
    version = read_version(app["repo"], rel["preset"])
    disk = backend.machine().get("disk_free_gb")
    if disk is not None and disk < BUILD_DISK_FREE_GB:
        raise ReleaseError("only %.1f GB disk free; need %d GB to start a build" % (disk, BUILD_DISK_FREE_GB))
    plock = locks.project_lock(app["project"])
    if not plock.try_acquire("build"):
        raise ReleaseError("%s already has a run in progress" % app["project"])
    try:
        last = read_build_number(app["project"])
        rid = store.next_release_id(app["project"])
        rdir = store.ensure_dir(store.release_dir(rid))
        commit, branch = lifecycle.git_info(app["repo"])
        request = {"release": rid, "project": app["project"], "type": "build", "version": version,
                   "commit": commit, "branch": branch, "dirty": git_dirty(app["repo"]),
                   "requested_by": requested_by, "requested_at": store.now_iso(),
                   "dry_run": backend.dry_run, "from": source, "gate": rel["gate"], "no_upload": True}
        store.atomic_write_json(os.path.join(rdir, "request.json"), request)
        return Release(app, backend, rid, request, plock, version, last)
    except BaseException:
        plock.release()
        raise


# --- reading ----------------------------------------------------------------

def summary(rid):
    """One row for `e2e builds`: the report when there is one, else the state."""
    d = store.release_dir(rid)
    req = store.read_json(os.path.join(d, "request.json"), {}) or {}
    rep = store.read_json(os.path.join(d, "report.json"))
    src = rep or store.read_json(os.path.join(d, "state.json"), {}) or {}
    return {"release": rid, "status": src.get("status", "queued"), "phase": src.get("phase"),
            "commit": src.get("commit") or req.get("commit"), "version": src.get("version") or req.get("version"),
            "signed": bool(src.get("signed", False)), "dry_run": bool(req.get("dry_run")),
            "finished": src.get("finished"), "requested_by": req.get("requested_by"),
            "final": rep is not None}


def list_builds(project):
    """Newest first."""
    return [summary(r) for r in reversed(store.release_ids(project))]


def active_builds():
    """State of every unfinished build, over every project."""
    out = []
    try:
        names = os.listdir(store.home())
    except OSError:
        return out
    for p in sorted(names):
        for rid in store.release_ids(p):
            st = store.read_json(os.path.join(store.release_dir(rid), "state.json"))
            if st and st.get("status") not in store.TERMINAL:
                out.append(st)
    return out


def finalize_dead(rid):
    """Close a build whose engine died without cleaning up, as for runs."""
    rdir = store.release_dir(rid)
    state = store.read_json(os.path.join(rdir, "state.json"))
    if not state or state.get("status") in store.TERMINAL or os.path.exists(os.path.join(rdir, "report.json")):
        return False
    project = state["project"]
    state.update({"status": "error", "phase": "engine died; closed by e2e clean", "finished": store.now_iso()})
    store.atomic_write_json(os.path.join(rdir, "state.json"), state)
    req = store.read_json(os.path.join(rdir, "request.json"), {}) or {}
    rep = {"release": rid, "project": project, "type": "build", "status": "error", "phase": state["phase"],
           "commit": state.get("commit"), "branch": req.get("branch"), "dirty": req.get("dirty"),
           "version": state.get("version"), "build_number": None, "signed": False,
           "dry_run": state.get("dry_run"), "requested_by": req.get("requested_by"),
           "started": state.get("started"), "finished": state["finished"], "gate": None,
           "steps": state.get("steps", []), "failures": [], "artifacts": {}}
    store.atomic_write_json(os.path.join(rdir, "report.json"), rep)
    store.append_ndjson(os.path.join(rdir, "events.ndjson"),
                        {"ts": store.now_iso(), "type": "done", "release": rid, "status": "error"})
    store.make_read_only(rdir)
    store.append_ndjson(store.releases_log(project), {
        "release": rid, "finished": state["finished"], "status": "error", "version": state.get("version"),
        "build": None, "commit": state.get("commit"),
        "sha256": store.sha256_file(os.path.join(rdir, "report.json"))})
    return True
