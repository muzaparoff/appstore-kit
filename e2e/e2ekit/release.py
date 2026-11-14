"""Build, signed build, release and attach runs (RELEASE-PLAN.md).

One folder per build, beside the test runs and never mixed into them:
<project>/releases/<project>-rel-<n>/ with request.json, state.json,
events.ndjson, steps/<phase>.log, artifacts/, then report.json once, the folder
read-only, and one line with the report's hash in <project>/releases.ndjson.

Four modes share one engine and one folder layout:
  build            gate, export, unsigned archive. "signed": false. No Apple.
  build --signed   + signed archive, .ipa, local signature check. Read-only
                   App Store Connect GET for the build number, nothing else.
  release          gate, export, archive, sign, validate, upload, processing,
                   compliance, attach. Owner only. The only mode that writes
                   to Apple. `--no-upload` stops after validate.
  attach           repair: processing, compliance, attach for a build number.
Each phase writes its result (state.json) before the next one starts, so
`release --resume <id>` continues from the failed phase in a new record.
"""

import os
import plistlib
import re
import shutil
import signal
import threading
import time
import traceback

from . import asc, lifecycle, locks, store
from .scheduler import FAILED

PHASES = ("gate", "export", "archive")
PLANS = {
    "build": ("gate", "export", "archive"),
    "signed": ("gate", "export", "archive", "sign"),
    "release": ("gate", "export", "archive", "sign", "validate", "upload", "processing",
                "compliance", "attach"),
    "attach": ("processing", "compliance", "attach"),
}
BUILD_PHASES = ("export", "archive", "sign")      # hold build.lock
SIGNING_PHASES = ("archive", "sign", "validate", "upload")  # hold signing.lock (signed modes)
TYPE_OF = {"build": "build", "signed": "build", "release": "release", "attach": "attach"}
# buildBetaDetail.internalBuildState values that mean internal testers can install
# (IN_BETA_TESTING is what the real app showed once a tester had the build).
INTERNAL_OK = ("READY_FOR_BETA_TESTING", "IN_BETA_TESTING")
RETRIES = 2                                       # network / Apple 5xx: tries after the first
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
            return asc.scrub("".join(f.readlines()[-n:]))
    except OSError:
        return ""


def backoff_s(i):
    try:
        return float(os.environ["E2E_RETRY_BACKOFF_S"])
    except (KeyError, ValueError):
        return (10, 30)[min(i, 1)]


def poll_s():
    try:
        return float(os.environ["E2E_ASC_POLL_S"])
    except (KeyError, ValueError):
        return 30.0


class PhaseFail(Exception):
    def __init__(self, kind, message):
        Exception.__init__(self, message)
        self.kind, self.message = kind, message


class Stopped(Exception):
    pass


def need_keys(rel, mode):
    """Keys a mode needs from the release block, checked before anything runs:
    a release must not get as far as signing to learn asc_app_id is missing."""
    need = {"signed": ("signing",), "release": ("signing", "asc_app_id", "testflight"),
            "attach": ("asc_app_id", "testflight")}.get(mode, ())
    missing = [k for k in need if not rel.get(k)]
    if missing:
        raise ReleaseError("app.yml release block lacks %s (needed for %s; see CONTRACT.md)" % (
            ", ".join(missing), {"signed": "build --signed"}.get(mode, mode)))


def patch_plists(root, version, number):
    """Put the version and build number into the exported project's Info.plist
    files that hold them literally (the export lives under the engine's build
    folder, never in the app repo). Returns the files changed."""
    changed = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.endswith((".xcodeproj", ".framework", ".xcassets", ".bundle"))]
        for fn in files:
            if not fn.endswith("Info.plist"):
                continue
            path = os.path.join(base, fn)
            try:
                with open(path, "rb") as f:
                    raw = f.read()
                info = plistlib.loads(raw)
                fmt = plistlib.FMT_BINARY if raw[:6] == b"bplist" else plistlib.FMT_XML
            except (OSError, plistlib.InvalidFileException, ValueError):
                continue
            hit = False
            for key, val in (("CFBundleVersion", str(number)), ("CFBundleShortVersionString", version)):
                cur = info.get(key)
                if isinstance(cur, str) and not cur.startswith("$(") and cur != val:
                    info[key] = val
                    hit = True
            if hit:
                with open(path, "wb") as f:
                    plistlib.dump(info, f, fmt=fmt)
                changed.append(path)
    return changed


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

    def __init__(self, app, backend, rid, request, project_lock, version, build_number_last,
                 mode="build", api=None, carried=None):
        self.mode = mode
        self.api = api
        carried = carried or {}
        self.done = list(carried.get("done", []))
        self.progress = dict(carried.get("progress", {}))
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
        self.tmp_dir = os.path.join(store.home(), "build", self.project, "release-tmp")
        self.signing_lock = None
        self.ipa = None
        self.sha = None
        self.codesign = None
        self.state = {
            "release": rid, "project": self.project, "type": TYPE_OF[mode], "status": "queued",
            "phase": "starting", "started": store.now_iso(), "updated": store.now_iso(),
            "finished": None, "elapsed_s": 0, "commit": request["commit"], "version": version,
            "signed": "sign" in self.done, "dry_run": backend.dry_run, "steps": self.steps, "pid": os.getpid(),
        }
        if mode != "build":
            self.state.update({"build_number": self.progress.get("build_number"), "done": self.done,
                               "progress": self.progress})

    # --- state ------------------------------------------------------------

    def save(self):
        with self.mu:
            self.state["updated"] = store.now_iso()
            self.state["elapsed_s"] = int(time.time() - self.t0)
            store.atomic_write_json(os.path.join(self.dir, "state.json"), asc.SCRUB.clean_obj(self.state))

    def event(self, type_, **kw):
        ev = {"ts": store.now_iso(), "type": type_, "release": self.id}
        ev.update(kw)
        store.append_ndjson(os.path.join(self.dir, "events.ndjson"), asc.SCRUB.clean_obj(ev))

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
        self.event("queued", gate=self.rel["gate"], dry_run=self.backend.dry_run, mode=self.mode)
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
        plan = [p for p in PLANS[self.mode] if p not in self.done]
        if "gate" in plan:
            plan.remove("gate")
            if self.rel["gate"]:
                if not self._gate() or self.stopping:
                    return
            self._done("gate")
        if self.mode == "build":
            self.phase("queued", "export")
            self.build_lock = locks.build_lock()
            self.event("waiting_build_slot")
            if not self.build_lock.acquire(self.id, should_stop=lambda: self.stopping):
                return
            if not self._export() or self.stopping:
                return
            self._archive()
            return
        # One signing slot for every project, taken before the build slot so a
        # project waiting to sign never holds up test runs' builds.
        if any(p in plan for p in SIGNING_PHASES):
            self.phase("queued", plan[0])
            self.signing_lock = locks.signing_lock()
            self.event("waiting_signing_slot")
            if not self.signing_lock.acquire(self.id, should_stop=lambda: self.stopping):
                return
        if any(p in plan for p in BUILD_PHASES):
            self.build_lock = locks.build_lock()
            self.event("waiting_build_slot")
            if not self.build_lock.acquire(self.id, should_stop=lambda: self.stopping):
                return
        steps = {"export": self._export, "archive": self._archive, "sign": self._sign,
                 "validate": lambda: self._altool("validate"), "upload": lambda: self._altool("upload"),
                 "processing": self._processing, "compliance": self._compliance, "attach": self._attach}
        for ph in plan:
            if self.opts_no_upload() and ph in ("upload", "processing", "compliance", "attach"):
                break
            if not steps[ph]() or self.stopping:
                return
            self._done(ph)
            if ph == "sign" and self.build_lock:
                self.build_lock.release()
                self.build_lock = None
            if ph in ("sign", "validate", "upload") and self.signing_lock and (
                    ph == "upload" or self.mode == "signed" or (ph == "validate" and self.opts_no_upload())):
                self.signing_lock.release()
                self.signing_lock = None

    def opts_no_upload(self):
        return bool(self.request.get("no_upload")) and self.mode == "release"

    def _done(self, phase):
        with self.mu:
            if phase not in self.done:
                self.done.append(phase)
            self.state["signed"] = "sign" in self.done
            if self.mode != "build":
                self.state["build_number"] = self.progress.get("build_number")
        self.save()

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
        if self.mode != "build":
            return self._archive_signed()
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

    # --- signed phases ----------------------------------------------------

    def _plist_bytes(self):
        return plistlib.dumps({"CFBundleIdentifier": self.rel["bundle_id"],
                               "CFBundleVersion": str(self.progress.get("build_number")),
                               "CFBundleShortVersionString": self.version})

    def _bail(self, phase, t0, kind, message, log=None):
        """End a phase that is already started, as failed."""
        self._phase_end(phase, "timeout" if kind == "timeout" else "failed", t0,
                        os.path.join("steps", phase + ".log") if log else None)
        self.failures.append({"phase": phase, "kind": kind, "message": asc.scrub(message),
                              "log_tail": tail(log) if log else ""})
        return False

    def _log(self, phase, text):
        steps_dir = store.ensure_dir(os.path.join(self.dir, "steps"))
        with open(os.path.join(steps_dir, phase + ".log"), "a") as f:
            f.write(asc.scrub(text.rstrip("\n")) + "\n")
        return os.path.join(steps_dir, phase + ".log")

    def _resolve_identity(self):
        """The signing identity's SHA-1: pinned in app.yml, or the single
        valid Apple Distribution identity for the team. Several and no pin:
        refuse rather than let Xcode pick one by name."""
        want = self.rel["signing"]["identity"]
        team = self.rel["team_id"]
        rows = [(h, n) for h, n in self.backend.identities(team)
                if n.startswith("Apple Distribution") and "(%s)" % team in n]
        if want != "pin":
            if want not in [h for h, _ in rows]:
                raise PhaseFail("signing", "identity ...%s is not a valid Apple Distribution identity for team %s "
                                "in the keychain" % (want[-6:], team))
            return want
        if not rows:
            raise PhaseFail("signing", "no valid Apple Distribution identity for team %s in the keychain "
                            "(security find-identity -v -p codesigning)" % team)
        if len(rows) > 1:
            raise PhaseFail("signing", "%d Apple Distribution identities for team %s (...%s); set "
                            "signing.identity to the hash of the one to use" % (
                                len(rows), team, ", ...".join(h[-6:] for h, _ in rows)))
        return rows[0][0]

    def _retry(self, what, fn):
        """Run fn; network errors and Apple 5xx (asc.Transient) are tried again
        twice with backoff. Signing and export never come through here."""
        for i in range(RETRIES + 1):
            try:
                return fn()
            except asc.Transient as e:
                if i == RETRIES:
                    raise
                self.event("retry", what=what, attempt=i + 1, text=str(e))
                self._sleep(backoff_s(i))

    def _sleep(self, secs):
        end = time.time() + secs
        while time.time() < end:
            if self.stopping:
                raise Stopped()
            time.sleep(min(0.2, max(0.0, end - time.time())))
        if self.stopping:
            raise Stopped()

    def _choose_number(self):
        """next = max(App Store Connect's highest build number, the counter
        file) + 1. A signed build only reads Apple (GET); a release needs the
        answer and fails without it. Carried over on resume."""
        if self.progress.get("build_number"):
            return
        counter = read_build_number(self.project)
        asc_max, source = None, "counter"
        if self.api is not None and self.rel.get("asc_app_id"):
            try:
                asc_max = asc.highest_build_number(self._retry(
                    "build numbers", lambda: asc.builds_of_app(self.api, self.rel["asc_app_id"])))
                source = "asc"
            except asc.AscError as e:
                if self.mode == "release":
                    raise PhaseFail("network" if isinstance(e, asc.Transient) else "apple",
                                    "cannot read App Store Connect build numbers: %s" % e)
                self.event("log", level="warn", text="build number from the counter file only: %s" % e)
        elif self.mode == "release":
            raise PhaseFail("config", "no App Store Connect access: cannot choose a build number")
        number = asc.next_build_number(asc_max, counter)
        self.progress.update({"build_number": number, "build_number_source": source, "asc_max": asc_max,
                              "counter_last": counter})
        self.event("build_number", number=number, source=source, asc_max=asc_max, counter=counter)
        self.state["build_number"] = number
        self.save()

    def _check_export_bundle_id(self):
        """The exported project must carry app.yml's bundle id, or the
        provisioning profile will not match (preset application/bundle_identifier)."""
        try:
            with open(os.path.join(self.target, "project.pbxproj"), errors="replace") as f:
                text = f.read()
        except OSError:
            return
        found = set(re.findall(r"PRODUCT_BUNDLE_IDENTIFIER = ([^;\s]+);", text))
        if found and found != {self.rel["bundle_id"]}:
            raise PhaseFail("failed", "the export's bundle id is %s but app.yml says %s: fix "
                            "application/bundle_identifier in the %r preset" % (
                                ", ".join(sorted(found)), self.rel["bundle_id"], self.rel["preset"]))

    def _archive_signed(self):
        phase = "archive"
        self._phase_start(phase)
        t0 = time.time()
        try:
            self._check_export_bundle_id()
            sha = self._resolve_identity()
            self._choose_number()
        except PhaseFail as e:
            return self._bail(phase, t0, e.kind, e.message)
        except asc.AscError as e:
            return self._bail(phase, t0, "apple", str(e))
        asc.SCRUB.add(sha, "..." + sha[-6:])
        number = self.progress["build_number"]
        patched = patch_plists(export_root(self.project), self.version, number)
        self.event("version_applied", version=self.version, build=number, plists=len(patched))
        art = store.ensure_dir(os.path.join(self.dir, "artifacts"))
        path = os.path.join(art, self.name + ".xcarchive")
        sg = self.rel["signing"]
        cmd = ["xcodebuild", "-project", self.target, "-scheme", self.rel["scheme"],
               "-configuration", "Release", "-sdk", "iphoneos", "-destination", "generic/platform=iOS",
               "-archivePath", path, "CODE_SIGN_STYLE=Manual", "DEVELOPMENT_TEAM=" + self.rel["team_id"],
               "CODE_SIGN_IDENTITY=" + sha, "PROVISIONING_PROFILE_SPECIFIER=" + sg["profile"],
               "MARKETING_VERSION=" + self.version, "CURRENT_PROJECT_VERSION=%d" % number, "archive"]
        app_dir = os.path.join(path, "Products", "Applications", self.name + ".app")
        outputs = {os.path.join(app_dir, "Info.plist"): self._plist_bytes(),
                   os.path.join(path, "dry-run.bin"): b"0" * 4096}
        if not self._step(phase, cmd, os.path.dirname(self.target), outputs, started=t0):
            return False
        apps = [n for n in os.listdir(os.path.join(path, "Products", "Applications"))
                if n.endswith(".app")] if os.path.isdir(os.path.join(path, "Products", "Applications")) else []
        if not apps:
            self._fail(phase, "failed", "archive has no .app in Products/Applications",
                       os.path.join(self.dir, "steps", "archive.log"))
            return False
        try:
            with open(os.path.join(path, "Products", "Applications", apps[0], "Info.plist"), "rb") as f:
                info = plistlib.load(f)
        except (OSError, plistlib.InvalidFileException, ValueError):
            info = {}
        got = (info.get("CFBundleVersion"), info.get("CFBundleShortVersionString"))
        if got != (str(number), self.version) or info.get("CFBundleIdentifier") != self.rel["bundle_id"]:
            self._fail(phase, "failed", "archive carries version %s build %s (bundle %s), wanted %s build %d: "
                       "the export's Info.plist did not take the override" % (
                           got[1], got[0], info.get("CFBundleIdentifier"), self.version, number),
                       os.path.join(self.dir, "steps", "archive.log"))
            return False
        self.archive = {"path": os.path.join("artifacts", os.path.basename(path)),
                        "size_bytes": tree_size(path), "app": apps[0]}
        self.progress["archive"] = os.path.join(self.dir, self.archive["path"])
        self.progress["identity_tail"] = sha[-6:]
        self.sha = sha
        return True

    def _sign(self):
        """exportArchive to an .ipa, then the local signature check."""
        phase = "sign"
        self._phase_start(phase)
        t0 = time.time()
        sg = self.rel["signing"]
        arch = self.progress.get("archive")
        if not arch or not os.path.isdir(arch):
            return self._bail(phase, t0, "failed", "the archive is gone (%s); start a new release" % (
                os.path.basename(arch or "none")))
        sha = self.sha
        if not sha:  # resumed: the hash is never stored, ask the keychain again
            try:
                sha = self._resolve_identity()
            except PhaseFail as e:
                return self._bail(phase, t0, e.kind, e.message)
            self.progress["identity_tail"] = sha[-6:]
        asc.SCRUB.add(sha, "..." + sha[-6:])
        store.ensure_dir(self.tmp_dir)
        plist = os.path.join(self.tmp_dir, "ExportOptions.plist")
        with open(plist, "wb") as f:
            plistlib.dump({"method": "app-store-connect", "destination": "export", "teamID": self.rel["team_id"],
                           "signingStyle": "manual", "signingCertificate": sha,
                           "provisioningProfiles": {self.rel["bundle_id"]: sg["profile"]},
                           "uploadSymbols": True}, f)
        out = os.path.join(store.ensure_dir(os.path.join(self.dir, "artifacts")), "ipa")
        shutil.rmtree(out, ignore_errors=True)
        cmd = ["xcodebuild", "-exportArchive", "-archivePath", arch, "-exportPath", out,
               "-exportOptionsPlist", plist]
        number = self.progress["build_number"]
        outputs = {os.path.join(out, self.name + ".ipa"): b"dry-run ipa\nbuild=%d\n" % number + b"0" * 2048}
        if not self._step(phase, cmd, os.path.dirname(arch), outputs, started=t0, end=False):
            return False
        ipas = [n for n in os.listdir(out) if n.endswith(".ipa")] if os.path.isdir(out) else []
        log = os.path.join(self.dir, "steps", "sign.log")
        if not ipas:
            return self._bail(phase, t0, "failed", "export finished but wrote no .ipa", log)
        ipa = os.path.join(out, ipas[0])
        app_dir = os.path.join(arch, "Products", "Applications", self.name + ".app")
        text = asc.scrub(self.backend.codesign(app_dir, self.rel["bundle_id"], self.rel["team_id"]))
        self._log(phase, "$ codesign -dv --verbose=2 <archive>/%s.app\n%s" % (self.name, text))
        lines = [ln for ln in text.splitlines() if ln.split("=", 1)[0] in ("Identifier", "Authority", "TeamIdentifier")]
        ident = next((ln for ln in lines if ln.startswith("Identifier=")), "")
        auth = [ln for ln in lines if ln.startswith("Authority=")]
        team = next((ln for ln in lines if ln.startswith("TeamIdentifier=")), "")
        bad = []
        if ident != "Identifier=" + self.rel["bundle_id"]:
            bad.append("identifier")
        if not auth or not auth[0].startswith("Authority=Apple Distribution"):
            bad.append("authority")
        if team != "TeamIdentifier=" + self.rel["team_id"]:
            bad.append("team")
        if bad:
            return self._bail(phase, t0, "signing", "codesign check failed (%s): %s" % (
                ", ".join(bad), "; ".join(lines)), log)
        self.codesign = lines
        self.ipa = {"path": os.path.relpath(ipa, self.dir), "size_bytes": os.path.getsize(ipa),
                    "sha256": store.sha256_file(ipa)}
        self.progress["ipa"] = ipa
        self._phase_end(phase, "passed", t0, os.path.join("steps", "sign.log"))
        return True

    # --- Apple phases -----------------------------------------------------

    def _apple(self, phase, body):
        """Run body() as phase. It returns a note or None, or raises PhaseFail /
        asc errors (Transient: already tried three times)."""
        self._phase_start(phase)
        t0 = time.time()
        kind = msg = None
        note = None
        try:
            note = body()
        except Stopped:
            self._phase_end(phase, "stopped", t0, self._rel_log(phase))
            return False
        except PhaseFail as e:
            kind, msg = e.kind, e.message
        except asc.Transient as e:
            kind, msg = "network", "%s (tried %d times)" % (e, RETRIES + 1)
        except asc.AscError as e:
            kind, msg = "apple", str(e)
        if kind:
            return self._bail(phase, t0, kind, msg, self._abs_log(phase))
        self._phase_end(phase, "passed", t0, self._rel_log(phase), note=note)
        return True

    def _abs_log(self, phase):
        p = os.path.join(self.dir, "steps", phase + ".log")
        return p if os.path.exists(p) else None

    def _rel_log(self, phase):
        return os.path.join("steps", phase + ".log") if self._abs_log(phase) else None

    def _app_id(self):
        return self.rel["asc_app_id"]

    def _build_at_apple(self):
        rows = self._retry("build lookup", lambda: asc.builds_of_app(
            self.api, self._app_id(), version=self.progress["build_number"]))
        return rows[0] if rows else None

    def _altool(self, kind):
        def body():
            ipa = self.progress.get("ipa")
            if not ipa or not os.path.isfile(ipa):
                raise PhaseFail("failed", "the .ipa is gone (%s); start a new release" % os.path.basename(ipa or "none"))
            number = self.progress["build_number"]
            log = os.path.join(store.ensure_dir(os.path.join(self.dir, "steps")), kind + ".log")
            timeout = self.rel["limits"]["upload"]
            for attempt in range(RETRIES + 1):
                if kind == "upload" and self._build_at_apple():
                    # a resumed release, or a retry after a half-seen upload: never twice
                    self.progress["upload"] = "already at Apple"
                    return "build %d already at App Store Connect; not uploading again" % number
                if kind == "upload":  # handed out: the counter keeps it even if the upload fails
                    with open(build_number_file(self.project), "w") as f:
                        f.write("%d\n" % number)
                off = os.path.getsize(log) if os.path.exists(log) else 0
                res = lifecycle.in_thread(self.backend.altool, (kind, ipa, log, timeout),
                                          lambda: self.stopping, self.backend.kill_all)
                asc.scrub_file(log)
                if self.stopping:
                    raise Stopped()
                with open(log, errors="replace") as f:
                    f.seek(off)
                    text = f.read()
                v = asc.parse_verdict(text)
                if res.timed_out:
                    raise PhaseFail("timeout", "altool %s timed out after %ds" % (kind, timeout))
                if v["verdict"] == "ok":
                    if res.code != 0:
                        raise PhaseFail("failed", "altool %s exited %s despite its verdict" % (kind, res.code))
                    note = None
                    if v["errors"]:
                        note = "altool retried past errors; closing verdict is success"
                        self.event("log", level="info", text="%s: %s: %s" % (kind, note, "; ".join(v["errors"][:3])))
                    if kind == "upload":
                        self.progress["upload"] = "verdict ok"
                    return note
                if v["verdict"] == "none" and kind == "upload" and self._build_at_apple():
                    self.progress["upload"] = "build seen at Apple, no verdict"
                    return "altool printed no verdict, but build %d is at App Store Connect" % number
                if v["transient"] and attempt < RETRIES:
                    self.event("retry", what="altool " + kind, attempt=attempt + 1)
                    self._sleep(backoff_s(attempt))
                    continue
                why = ("exit %s with a failure verdict" % res.code if v["verdict"] == "failed"
                       else "no closing verdict (exit %s)" % res.code)
                raise PhaseFail("rejected" if v["verdict"] == "failed" else "failed",
                                "altool %s: %s. %s" % (kind, why, " | ".join(v["errors"][:3])))
        return self._apple(kind, body)

    def _processing(self):
        def body():
            n = self.progress["build_number"]
            limit = self.rel["limits"]["processing"]
            t0 = time.time()
            while True:
                b = self._build_at_apple()
                if b and b["state"] != "PROCESSING":
                    self.progress.update({"asc_build_id": b["id"], "processing_state": b["state"]})
                    if b["state"] != "VALID":
                        raise PhaseFail("rejected", "build %d ended %s at App Store Connect" % (n, b["state"]))
                    return "build %d VALID" % n
                if time.time() - t0 > limit:
                    raise PhaseFail("timeout", "build %d %s after %ds" % (
                        n, "still PROCESSING" if b else "never appeared at App Store Connect", limit))
                self._sleep(poll_s())
        return self._apple("processing", body)

    def _need_build_row(self):
        b = self._build_at_apple()
        if not b:
            raise PhaseFail("apple", "build %d is not at App Store Connect" % self.progress["build_number"])
        return b

    def _compliance(self):
        def body():
            b = self._need_build_row()
            self.progress["asc_build_id"] = b["id"]
            if b["uses_encryption"] is not None:
                self.progress["compliance"] = "already answered"
                return "already answered"
            value = self.rel["testflight"]["uses_encryption"]
            status, _ = self._retry("compliance", lambda: self.api.request(
                "PATCH", "/v1/builds/%s" % b["id"],
                {"data": {"type": "builds", "id": b["id"], "attributes": {"usesNonExemptEncryption": value}}}))
            if status != 200:
                raise PhaseFail("apple", "answering export compliance: App Store Connect said %d" % status)
            self.progress["compliance"] = "answered usesNonExemptEncryption=%s" % str(value).lower()
            return self.progress["compliance"]
        return self._apple("compliance", body)

    def _attach(self):
        def body():
            b = self._need_build_row()
            bid = b["id"]
            status, data = self._retry("groups", lambda: self.api.request(
                "GET", "/v1/apps/%s/betaGroups?limit=200" % self._app_id()))
            if status != 200:
                raise PhaseFail("apple", "reading TestFlight groups: App Store Connect said %d" % status)
            groups = [{"id": g["id"], "name": g["attributes"].get("name"),
                       "internal": bool(g["attributes"].get("isInternalGroup")),
                       "all": bool(g["attributes"].get("hasAccessToAllBuilds"))} for g in data.get("data", [])]
            want = self.rel["testflight"]["groups"]
            if want == "all":
                targets = groups
            else:
                missing = [w for w in want if w not in [g["name"] for g in groups]]
                if missing:
                    raise PhaseFail("config", "TestFlight group(s) not found: %s (have: %s)" % (
                        ", ".join(missing), ", ".join(g["name"] for g in groups) or "none"))
                targets = [g for g in groups if g["name"] in want]
            if not targets:
                raise PhaseFail("config", "the app has no TestFlight groups; the build would be invisible")
            result = {}
            for g in targets:
                if g["all"]:
                    result[g["name"]] = "auto (receives all builds)"
                    continue
                st, _ = self._retry("attach", lambda g=g: self.api.request(
                    "POST", "/v1/betaGroups/%s/relationships/builds" % g["id"],
                    {"data": [{"type": "builds", "id": bid}]}))
                if st in (200, 201, 204):
                    result[g["name"]] = "attached"
                elif st == 409 or (st == 422 and g["internal"]):
                    result[g["name"]] = "attached (already)"
                else:
                    raise PhaseFail("apple", "attaching to group %r: App Store Connect said %d" % (g["name"], st))
            self.progress["groups"] = result
            # not done until the build is really visible: re-read, do not trust the POST
            fresh = self._need_build_row()
            if fresh["state"] != "VALID" or fresh["uses_encryption"] is None:
                raise PhaseFail("apple", "build %s is %s, compliance %s" % (
                    fresh["version"], fresh["state"], "unanswered" if fresh["uses_encryption"] is None else "ok"))
            if any(g["internal"] for g in targets):
                st, det = self._retry("beta detail", lambda: self.api.request(
                    "GET", "/v1/builds/%s/buildBetaDetail" % bid))
                state = ((det.get("data") or {}).get("attributes") or {}).get("internalBuildState")
                self.progress["internal_state"] = state
                if st != 200 or state not in INTERNAL_OK:
                    raise PhaseFail("apple", "internal testers cannot see build %s yet (state %s)" % (
                        fresh["version"], state))
            for g in targets:
                if g["all"]:
                    continue
                st, lst = self._retry("group builds", lambda g=g: self.api.request(
                    "GET", "/v1/betaGroups/%s/builds?limit=200" % g["id"]))
                if st != 200 or bid not in [x["id"] for x in lst.get("data", [])]:
                    raise PhaseFail("apple", "group %r does not list build %s" % (g["name"], fresh["version"]))
            return ", ".join("%s: %s" % kv for kv in result.items())
        return self._apple("attach", body)

    # --- one external step ------------------------------------------------

    def _phase_start(self, phase):
        self.phase("running", phase)
        self.event("phase_start", phase=phase)

    def _phase_end(self, phase, status, t0, log, note=None):
        dur = round(time.time() - t0, 1)
        with self.mu:
            entry = {"phase": phase, "status": status, "duration_s": dur, "log": log}
            if note:
                entry["note"] = asc.scrub(note)
            self.steps.append(entry)
        self.event("phase_end", phase=phase, status=status, duration_s=dur)
        self.save()

    def _fail(self, phase, kind, message, log):
        self.failures.append({"phase": phase, "kind": kind, "message": message, "log_tail": tail(log)})
        for s in self.steps:
            if s["phase"] == phase and s["status"] == "passed":
                s["status"] = kind

    def _step(self, phase, cmd, cwd, outputs, started=None, end=True):
        """`started`: the phase is already running since then (signed archive
        picks identity and number first). `end=False`: the caller closes a
        passed phase itself after more checks; failures always close here."""
        if started is None:
            self._phase_start(phase)
        t0 = started or time.time()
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
        asc.scrub_file(log)  # xcodebuild echoes the signing hash: keep only its last 6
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
        if end:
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
        if self.signing_lock:
            self.signing_lock.release()
        self._safe(shutil.rmtree, self.tmp_dir, ignore_errors=True)  # export options, temp files
        for name in self._safe_list(os.path.join(self.dir, "steps")):
            self._safe(asc.scrub_file, os.path.join(self.dir, "steps", name))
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

    def _safe_list(self, path):
        try:
            return sorted(os.listdir(path))
        except OSError:
            return []

    def _report(self):
        rep = {
            "release": self.id, "project": self.project, "type": TYPE_OF[self.mode],
            "status": self.state["status"],
            "phase": self.state["phase"], "commit": self.request["commit"], "branch": self.request["branch"],
            "dirty": self.request["dirty"], "version": self.version, "build_number": None,
            "build_number_last": self.build_number_last, "signed": False,
            "dry_run": self.backend.dry_run, "requested_by": self.request["requested_by"],
            "started": self.state["started"], "finished": self.state["finished"],
            "gate": self.gate, "steps": self.steps, "failures": self.failures,
            "artifacts": {"archive": self.archive} if self.archive else {},
            "limits": {"build_s": self.rel["limits"]["build"]},
        }
        if self.mode != "build":
            pg = self.progress
            rep.update({
                "signed": "sign" in self.done, "build_number": pg.get("build_number"),
                "build_number_source": pg.get("build_number_source"), "asc_max": pg.get("asc_max"),
                "done": list(self.done), "via": self.request.get("via"),
                "no_upload": bool(self.request.get("no_upload")),
                "resumed_from": self.request.get("resumed_from"),
                "signing": {"identity_tail": pg.get("identity_tail"),
                            "profile": (self.rel.get("signing") or {}).get("profile")},
                "codesign": self.codesign,
                "uploaded": pg.get("upload") in ("verdict ok", "build seen at Apple, no verdict"),
                "progress": {k: v for k, v in pg.items()},
                "asc": {"app_id": self.rel.get("asc_app_id"), "build_id": pg.get("asc_build_id"),
                        "processing_state": pg.get("processing_state"), "compliance": pg.get("compliance"),
                        "internal_state": pg.get("internal_state"), "groups": pg.get("groups")},
            })
            rep["limits"].update({"upload_s": self.rel["limits"]["upload"],
                                  "processing_s": self.rel["limits"]["processing"]})
            if self.ipa:
                rep["artifacts"]["ipa"] = self.ipa
            elif pg.get("ipa"):
                rep["artifacts"]["ipa"] = {"path": pg["ipa"]}
        store.atomic_write_json(os.path.join(self.dir, "report.json"), asc.SCRUB.clean_obj(rep))

    def _log_line(self):
        store.append_ndjson(store.releases_log(self.project), {
            "release": self.id, "finished": self.state["finished"], "status": self.state["status"],
            "version": self.version, "build": self.progress.get("build_number") if self.mode != "build" else None,
            "commit": self.request["commit"],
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


def _precheck(app, backend):
    rel = app.get("release")
    if not rel:
        raise ReleaseError("%s has no release block in e2e/app.yml" % app["project"])
    if rel["engine"] != "godot":
        raise ReleaseError("release engine %s: not built yet" % rel["engine"])
    disk = backend.machine().get("disk_free_gb")
    if disk is not None and disk < BUILD_DISK_FREE_GB:
        raise ReleaseError("only %.1f GB disk free; need %d GB to start a build" % (disk, BUILD_DISK_FREE_GB))
    return rel


def _api_for(backend, mode):
    """The Apple client a mode may use. release and attach need it and refuse
    to start without good settings; a signed build reads build numbers when the
    settings file exists (GET only) and falls back to the counter when absent."""
    try:
        if mode in ("release", "attach"):
            return backend.asc()
        if not os.path.exists(asc.env_path()):
            return None
        return asc.ReadOnly(backend.asc())
    except asc.AscError as e:
        raise ReleaseError(str(e))


def _open(app, backend, requested_by, mode, version, source=None, via=None, extra=None, carried=None, api=None):
    """Project lock, build folder, request.json. Returns a Release ready to
    execute(); the caller may fork first (--detach), the project lock is
    inherited by the child."""
    rel = app["release"]
    plock = locks.project_lock(app["project"])
    if not plock.try_acquire("build"):
        raise ReleaseError("%s already has a run in progress" % app["project"])
    try:
        last = read_build_number(app["project"])
        rid = store.next_release_id(app["project"])
        rdir = store.ensure_dir(store.release_dir(rid))
        commit, branch = lifecycle.git_info(app["repo"])
        request = {"release": rid, "project": app["project"], "type": TYPE_OF[mode], "version": version,
                   "commit": commit, "branch": branch, "dirty": git_dirty(app["repo"]),
                   "requested_by": requested_by, "requested_at": store.now_iso(),
                   "dry_run": backend.dry_run, "from": source, "gate": rel["gate"], "no_upload": True}
        if mode != "build":
            request.update({"signed": mode in ("signed", "release"), "via": via})
            request.update(extra or {})
        if carried and carried.get("commit"):
            request["commit"] = carried["commit"]
        store.atomic_write_json(os.path.join(rdir, "request.json"), request)
        return Release(app, backend, rid, request, plock, version, last, mode=mode, api=api, carried=carried)
    except BaseException:
        plock.release()
        raise


def create(app, backend, requested_by, source=None, signed=False):
    """`build` (unsigned) or `build --signed`."""
    rel = _precheck(app, backend)
    mode = "signed" if signed else "build"
    need_keys(rel, mode)
    version = read_version(app["repo"], rel["preset"])
    api = _api_for(backend, mode) if signed else None
    return _open(app, backend, requested_by, mode, version, source=source, api=api)


def create_release(app, backend, requested_by, via=None, version=None, no_upload=False, resume=None):
    """`release`: owner only (the CLI checks; this checks again). `resume`
    continues the failed release with that id in a new record."""
    if requested_by != "owner":
        raise ReleaseError("only the owner can release (--by owner)")
    rel = _precheck(app, backend)
    need_keys(rel, "release")
    api = _api_for(backend, "release")
    carried, extra = None, {"no_upload": bool(no_upload), "version_override": version}
    if resume:
        if version or no_upload:
            raise ReleaseError("--resume continues the same release: no --version, no --no-upload")
        carried = _carry(app, resume)
        version = carried["version"]
        extra = {"no_upload": carried["no_upload"], "resumed_from": resume}
    else:
        if version is not None and not VERSION_RE.match(version):
            raise ReleaseError("--version: want like 1.2.3, got %r" % version)
        version = version or read_version(app["repo"], rel["preset"])
    return _open(app, backend, requested_by, "release", version, via=via, extra=extra, carried=carried, api=api)


def create_attach(app, backend, requested_by, build, via=None):
    if requested_by != "owner":
        raise ReleaseError("only the owner can attach (--by owner)")
    rel = _precheck(app, backend)
    need_keys(rel, "attach")
    api = _api_for(backend, "attach")
    if not isinstance(build, int) or build < 1:
        raise ReleaseError("--build: a build number, 1 or more")
    carried = {"done": [], "progress": {"build_number": build}}
    return _open(app, backend, requested_by, "attach", None, via=via,
                 extra={"build": build}, carried=carried, api=api)


def _carry(app, old_id):
    """What a failed release left: which phases passed and where its files are."""
    project = app["project"]
    if not store.is_release_id(old_id) or store.release_project_of(old_id) != project:
        raise ReleaseError("%s is not a release of %s" % (old_id, project))
    d = store.release_dir(old_id)
    rep = store.read_json(os.path.join(d, "report.json"))
    req = store.read_json(os.path.join(d, "request.json"))
    if not rep or not req:
        raise ReleaseError("%s has no report (still running? e2e clean closes dead ones)" % old_id)
    if rep.get("type") != "release":
        raise ReleaseError("%s is a %s, only a release can be resumed" % (old_id, rep.get("type")))
    if rep["status"] == "passed":
        raise ReleaseError("%s already passed" % old_id)
    if store.release_ids(project)[-1] != old_id:
        raise ReleaseError("%s is not the latest release of %s; resume only the latest" % (old_id, project))
    done = rep.get("done") or [s["phase"] for s in rep.get("steps", []) if s["status"] == "passed"]
    pg = dict(rep.get("progress") or {})
    return {"done": done, "progress": pg, "version": rep["version"], "no_upload": bool(req.get("no_upload")),
            "commit": rep.get("commit")}


# --- reading ----------------------------------------------------------------

def summary(rid):
    """One row for `e2e builds`: the report when there is one, else the state."""
    d = store.release_dir(rid)
    req = store.read_json(os.path.join(d, "request.json"), {}) or {}
    rep = store.read_json(os.path.join(d, "report.json"))
    src = rep or store.read_json(os.path.join(d, "state.json"), {}) or {}
    asc_info = (rep or {}).get("asc") or {}
    return {"release": rid, "status": src.get("status", "queued"), "phase": src.get("phase"),
            "commit": src.get("commit") or req.get("commit"), "version": src.get("version") or req.get("version"),
            "signed": bool(src.get("signed", False)), "dry_run": bool(req.get("dry_run")),
            "finished": src.get("finished"), "requested_by": req.get("requested_by"),
            "final": rep is not None, "type": src.get("type") or req.get("type") or "build",
            "build_number": src.get("build_number"), "uploaded": bool(src.get("uploaded")),
            "no_upload": bool(req.get("no_upload")) and (src.get("type") or req.get("type")) == "release",
            "asc_state": asc_info.get("processing_state"), "groups": asc_info.get("groups")}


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
