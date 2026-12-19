"""E2E console HTTP server (stdlib only). Roles and auth: e2e/CONTRACT.md "Console roles"."""
import base64
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import time
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from console import cli, data, pages  # noqa: E402

STATIC = Path(__file__).resolve().parent / "static"
MOBILE_RE = re.compile(r"Mobi|iPhone|iPad|iPod|Android|Silk|Kindle|BlackBerry|Opera Mini|IEMobile", re.I)
MARKS = ("fix", "not-a-bug", "flaky")
MAX_BODY = 16 * 1024
# Bug board (CONTRACT.md "Bug board"). Everything below is checked before it reaches argv.
BUG_RE = re.compile(r"^B-[1-9][0-9]{0,8}$")
FLOW_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}$")
PRIORITIES = ("P1", "P2", "P3")
BUG_KINDS = ("bug", "lag")
PHONE_BUG_ACTIONS = ("approve", "reject", "reopen")  # the only POSTs a phone may send; see bugs_post
BUG_ACTIONS = PHONE_BUG_ACTIONS + ("edit",)
BUG_TEXT = (("title", 200), ("do", 2000), ("see", 2000), ("want", 2000), ("proof", 2000))
BUG_EDIT_TEXT = BUG_TEXT + (("done_when", 2000),)
COOKIE = "e2e_session"
SESSION_S = 90 * 86400
RENEW_S = 86400  # a session used at least daily never expires
SSE_MAX_S = 3 * 3600
CSP = ("default-src 'self'; img-src 'self'; media-src 'self'; style-src 'self'; script-src 'self'; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")

ENV_HELP = """\
e2e console: credentials file {path} {problem}.
Create it yourself (pick a long password; never commit it):

  mkdir -p ~/.config/e2e && touch ~/.config/e2e/console.env && chmod 600 ~/.config/e2e/console.env
  open -e ~/.config/e2e/console.env      # add two lines:
      E2E_CONSOLE_USER=sergey
      E2E_CONSOLE_PASS=<long random password>
"""


class Config:
    def __init__(self, user, password):
        self.user = user.encode("utf-8")
        self.password = password.encode("utf-8")
        # Keys come from the login, so sessions and open tabs survive a console
        # restart, and changing E2E_CONSOLE_PASS signs every browser out.
        self.session_key = hashlib.sha256(b"session:" + self.user + b":" + self.password).digest()

    def csrf(self):
        return hmac.new(self.session_key, b"csrf:" + self.user, hashlib.sha256).hexdigest()

    def session_sig(self, exp):
        return hmac.new(self.session_key, str(exp).encode(), hashlib.sha256).hexdigest()

    def check_login(self, user, pw):
        # Evaluate both compares so timing doesn't reveal which half failed.
        u_ok = hmac.compare_digest(user, self.user)
        p_ok = hmac.compare_digest(pw, self.password)
        return u_ok and p_ok


def env_path():
    return Path(os.environ.get("E2E_CONSOLE_ENV") or os.path.expanduser("~/.config/e2e/console.env"))


def load_config():
    """Read creds; refuse (SystemExit with instructions) unless the file is 0600 and ours."""
    path = env_path()
    try:
        st = path.stat()
    except OSError:
        raise SystemExit(ENV_HELP.format(path=path, problem="is missing"))
    if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid():
        raise SystemExit(ENV_HELP.format(path=path, problem="must be a file you own with mode 600 (chmod 600 %s)" % path))
    vals = {}
    for ln in path.read_text("utf-8").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#") or "=" not in ln:
            continue
        k, v = ln.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[7:].strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        vals[k] = v
    user, pw = vals.get("E2E_CONSOLE_USER", ""), vals.get("E2E_CONSOLE_PASS", "")
    if not user or not pw:
        raise SystemExit(ENV_HELP.format(path=path, problem="needs both E2E_CONSOLE_USER and E2E_CONSOLE_PASS"))
    return Config(user, pw)


def bug_text(body, caps, keep_empty):
    """([(name, text)], None) for the text fields a body carries, or (None, why not).

    keep_empty: an edit may clear a field; an add simply leaves an empty one out.
    """
    out = []
    for name, cap in caps:
        v = body.get(name)
        if v is None:
            continue
        if not isinstance(v, str) or "\x00" in v:
            return None, "%s must be text" % name
        v = v.strip()
        if len(v) > cap:
            return None, "%s: at most %d characters" % (name, cap)
        if v or keep_empty:
            out.append((name, v))
    return out, None


def safe_next(path):
    """A local path to return to after sign-in; never another site."""
    if not path.startswith("/") or path.startswith("//") or "\\" in path or path.startswith("/login"):
        return "/"
    return path[:500]


class Handler(BaseHTTPRequestHandler):
    server_version = "e2e-console"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    config = None  # set by make_server

    # ---------------------------------------------------------- plumbing

    def log_message(self, fmt, *args):
        # Default logging prints only the request line; credentials never reach the log.
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.security_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        headers = dict(headers or {})
        if getattr(self, "renew", False) and "Set-Cookie" not in headers:
            headers["Set-Cookie"] = self.session_cookie()
        self.renew = False  # the handler is reused across keep-alive requests
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def security_headers(self):
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")

    def send_json(self, code, obj):
        self.send(code, json.dumps(obj), "application/json", {"Cache-Control": "no-store"})

    def page(self, code, html):
        self.send(code, html, headers={"Cache-Control": "no-store"})

    def not_found(self):
        if self.path.startswith("/api/"):
            return self.send_json(404, {"error": "not found"})
        self.page(404, pages.error_page(self.ctx(), 404, "Not found."))

    # ---------------------------------------------------------- auth

    def cookies(self, name):
        # HTTP/2 browsers send one cookie per header and Cloudflare forwards them
        # that way, so read every Cookie header, not just the first. A browser may
        # also hold a stale copy beside the fresh one, so return every value.
        out = []
        for part in ";".join(self.headers.get_all("Cookie") or []).split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                out.append(v.strip().strip('"'))
        return out

    def session_ok(self):
        self.renew = False
        for v in self.cookies(COOKIE):
            exp, _, sig = v.partition(".")
            if exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, self.config.session_sig(exp)):
                self.renew = int(exp) - time.time() < SESSION_S - RENEW_S
                return True
        return False

    def why_signed_out(self):
        """One log line on a refused page view: cookie names and verdicts, never values."""
        names = [p.strip().partition("=")[0] for p in ";".join(self.headers.get_all("Cookie") or []).split(";") if p.strip()]
        verdicts = []
        for v in self.cookies(COOKIE):
            exp, _, sig = v.partition(".")
            verdicts.append("malformed" if not exp.isdigit() else "expired" if int(exp) <= time.time() else "bad-sig")
        return "signed out: cookie headers=%d names=%s session=%s" % (
            len(self.headers.get_all("Cookie") or []), names, verdicts or "none")

    def session_cookie(self):
        exp = int(time.time()) + SESSION_S
        return "%s=%d.%s; Max-Age=%d; Path=/; HttpOnly; Secure; SameSite=Lax" % (
            COOKIE, exp, self.config.session_sig(exp), SESSION_S)

    def basic_ok(self):
        hdr = self.headers.get("Authorization", "")
        if hdr[:6].lower() != "basic ":
            return False
        try:
            raw = base64.b64decode(hdr[6:].strip(), validate=True)
        except (ValueError, base64.binascii.Error):
            return False
        user, _, pw = raw.partition(b":")
        return self.config.check_login(user, pw)

    def authorized(self):
        """Browsers sign in on /login and get a 90-day signed cookie, renewed on use; scripts may send Basic auth."""
        if self.session_ok() or self.basic_ok():
            return True
        if self.path.startswith("/api/") or self.command == "POST":
            self.send_json(401, {"error": "sign in first"})
        else:
            # No WWW-Authenticate, so browsers show the form instead of the Basic popup.
            sys.stderr.write("%s %s\n" % (self.log_date_time_string(), self.why_signed_out()))
            self.page(401, pages.login_page(safe_next(self.path)))
        return False

    def login(self):
        form = self.read_form()
        nxt = safe_next(form.get("next", "/"))
        if self.config.check_login(form.get("username", "").encode("utf-8"), form.get("password", "").encode("utf-8")):
            # 200 + meta refresh, not a 303: WebKit apps (iOS Firefox, Chrome) can drop a
            # cookie set on a redirect, which looped them back to the form.
            return self.send(200, pages.signed_in_page(nxt),
                             headers={"Set-Cookie": self.session_cookie(), "Cache-Control": "no-store"})
        time.sleep(1)  # slows guessing
        self.page(401, pages.login_page(nxt, "Wrong user or password."))

    def logout(self):
        self.send(303, "", headers={"Location": "/login",
                                    "Set-Cookie": "%s=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax" % COOKIE})

    def read_form(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if n <= 0 or n > MAX_BODY:
            return {}
        try:
            return {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8")).items()}
        except UnicodeDecodeError:
            return {}

    def is_mobile(self):
        return bool(MOBILE_RE.search(self.headers.get("User-Agent", "")))

    def ctx(self):
        return {"viewer": self.is_mobile(), "csrf": self.config.csrf(), "user": self.config.user.decode()}

    # ---------------------------------------------------------- GET

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path
        if path == "/static/console.css":  # the sign-in page needs it; no data in it
            return self.static("console.css")
        if path == "/login":
            if self.session_ok():
                return self.send(303, "", headers={"Location": "/"})
            return self.page(200, pages.login_page(safe_next(parse_qs(parts.query).get("next", ["/"])[0])))
        if not self.authorized():
            return
        q = parse_qs(parts.query)
        try:
            self.route_get(path, q)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.crashed()

    def route_get(self, path, q):
        ctx = self.ctx()
        if path in ("/", "/projects"):
            return self.page(200, pages.projects_page(ctx))
        if path.startswith("/static/"):
            return self.static(path[len("/static/"):])
        if path == "/runs":
            return self.page(200, pages.runs_page(ctx))
        if path == "/triage":
            return self.page(200, pages.triage_page(ctx))
        if path == "/machine":
            return self.page(200, pages.machine_page(ctx))
        if path == "/api/plan":
            return self.api_plan(q)
        if path == "/bugs":
            return self.bugs_index(ctx)
        if path.startswith("/bugs/"):
            return self.bugs_get(ctx, [unquote(p) for p in path.split("/")[2:]])
        m = re.match(r"^/projects/([^/]+)/builds$", path)
        if m:
            name = unquote(m.group(1))
            if not self.has_release(name):
                return self.not_found()
            return self.page(200, pages.builds_page(ctx, name))
        m = re.match(r"^/builds/([^/]+)/steps/([a-z]+)\.log$", path)
        if m:
            return self.build_log(unquote(m.group(1)), m.group(2))
        m = re.match(r"^/projects/([^/]+)$", path)
        if m:
            name = unquote(m.group(1))
            if not data.NAME_RE.match(name) or name not in set(data.project_names()) | set(cli.projects_or_empty()[0]):
                return self.not_found()
            return self.page(200, pages.project_page(ctx, name))
        m = re.match(r"^/(?:api/)?runs/([^/]+)(/.*)?$", path)
        if not m:
            return self.not_found()
        rid, rest = unquote(m.group(1)), m.group(2) or ""
        if rest.startswith("/files/"):
            return self.artifact(rid, unquote(rest[len("/files/"):]))
        run = data.load_run(rid)
        if not run:
            return self.not_found()
        api = path.startswith("/api/")
        if api and rest == "/events":
            return self.sse(run)
        if api and rest == "":
            return self.send_json(200, {k: v for k, v in run.items() if k != "dir"})
        if not api and rest == "":
            return self.page(200, pages.live_page(ctx, run))
        if not api and rest == "/fragment":
            return self.page(200, pages.live_fragment(ctx, run))
        if not api and rest == "/report":
            if not run["has_report"]:
                return self.page(200, pages.live_page(ctx, run))
            return self.page(200, pages.report_page(ctx, run))
        if not api and rest == "/junit":
            return self.page(200, pages.junit_page(ctx, run))
        return self.not_found()

    def has_release(self, name):
        """A registered project whose app.yml has a release: block."""
        return self.known_project(name) and bool(cli.projects_or_empty()[0].get(name, {}).get("release"))

    def build_log(self, rid, phase):
        m = data.REL_RE.match(rid)
        path = data.build_log(m.group(1), rid, phase) if m else None
        if not path or not self.has_release(m.group(1)):
            return self.not_found()
        with open(path, "rb") as f:
            f.seek(max(0, path.stat().st_size - data.LOG_MAX))
            body = f.read()
        self.send(200, body, "text/plain; charset=utf-8",
                  {"Cache-Control": "no-cache", "Content-Security-Policy": "sandbox; default-src 'none'"})

    def known_project(self, name):
        """A name from the registry (`e2e projects`): never a path, never an option."""
        return isinstance(name, str) and bool(data.NAME_RE.match(name)) and name in cli.projects_or_empty()[0]

    def bugs_index(self, ctx):
        boards = {}
        for name in sorted(cli.projects_or_empty()[0]):
            try:
                b = cli.bug_list(name)
                boards[name] = b if isinstance(b, dict) else {"error": "unexpected answer"}
            except cli.CLIError as e:
                boards[name] = {"error": str(e)}
        busy = [n for n, b in boards.items() if b.get("bugs")]
        # Nothing to pick with one project, or with one board that has cards.
        go = busy[0] if len(busy) == 1 else next(iter(boards)) if len(boards) == 1 else None
        if go:
            return self.send(303, "", headers={"Location": "/bugs/%s" % quote(go, safe="")})
        return self.page(200, pages.bugs_index_page(ctx, boards))

    def bugs_get(self, ctx, parts):
        """/bugs/<project>[/<id>][/fragment]; the fragment is what the page polls."""
        fragment = len(parts) > 1 and parts[-1] == "fragment"
        if fragment:
            parts = parts[:-1]
        if len(parts) not in (1, 2) or not self.known_project(parts[0]):
            return self.not_found()
        project = parts[0]
        if len(parts) == 1:
            board, err = None, None
            try:
                board = cli.bug_list(project)
            except cli.CLIError as e:
                err = str(e)
            if fragment:
                return self.page(200, pages.bug_board_fragment(ctx, project, board, err))
            return self.page(200, pages.bug_board_page(ctx, project, board, err))
        if not BUG_RE.match(parts[1]):
            return self.not_found()
        try:
            card = cli.bug_show(project, parts[1])
        except cli.CLIError as e:
            return self.page(404, pages.error_page(ctx, 404, "e2e bug show: %s" % e))
        if not isinstance(card, dict):
            return self.not_found()
        if fragment:
            return self.page(200, pages.bug_card_fragment(ctx, project, card))
        return self.page(200, pages.bug_card_page(ctx, project, card))

    def static(self, name):
        types = {"console.css": "text/css; charset=utf-8", "console.js": "text/javascript; charset=utf-8"}
        if name not in types:
            return self.not_found()
        self.send(200, (STATIC / name).read_bytes(), types[name], {"Cache-Control": "no-cache"})

    def artifact(self, rid, rel):
        hit = data.artifact(rid, rel)
        if not hit:
            return self.not_found()
        path, ctype = hit
        size = path.stat().st_size
        live = rel.startswith("live/")
        headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-cache" if live else "private, max-age=300"}
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        m = re.match(r"^bytes=(\d*)-(\d*)$", rng.strip())
        if m and size and (m.group(1) or m.group(2)):
            # Safari will not play <video> without byte ranges.
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.security_headers()
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
            headers["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
        with open(path, "rb") as f:
            f.seek(start)
            body = f.read(end - start + 1)
        if ctype.startswith(("application/xml", "application/json", "text/plain")):
            # Artifacts are shown, never run: a sandbox CSP stops any HTML/SVG tricks.
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        self.send(code, body, ctype, headers)

    def api_plan(self, q):
        project = (q.get("project") or [""])[0]
        suites = [s for s in (q.get("suite") or [""])[0].split(",") if s]
        err = self.validate_choice(project, suites, "scripted")
        if err:
            return self.send_json(400, {"error": err})
        try:
            return self.send_json(200, cli.plan(project, suites))
        except cli.CLIError as e:
            return self.send_json(502, {"error": str(e)})

    def sse(self, run):
        """Tail events.ndjson and watch state.json; the event id is the byte offset."""
        d = run["dir"]
        self.send_response(200)
        self.security_headers()
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        last_id = self.headers.get("Last-Event-ID", "")
        offset = int(last_id) if last_id.isdigit() else None
        evpath, stpath, rpath = d / "events.ndjson", d / "state.json", d / "report.json"
        if offset is None:
            # First connect: replay only the tail so a long run doesn't flood the page.
            try:
                size = evpath.stat().st_size
                offset = max(0, size - 64 * 1024)
                if offset:
                    with open(evpath, "rb") as f:
                        f.seek(offset)
                        offset += len(f.readline())
            except OSError:
                offset = 0
        last_state = None
        t0 = beat = time.time()
        w = self.wfile
        while time.time() - t0 < SSE_MAX_S:
            try:
                with open(evpath, "rb") as f:
                    f.seek(offset)
                    chunk = f.read(256 * 1024)
                # Only whole lines: the engine may be mid-append.
                cut = chunk.rfind(b"\n") + 1
                for ln in chunk[:cut].splitlines():
                    offset += len(ln) + 1
                    if ln.strip():
                        w.write(b"id: %d\nevent: ev\ndata: %s\n\n" % (offset, ln.strip()))
                if cut != len(chunk) and cut == 0 and len(chunk) == 256 * 1024:
                    offset += len(chunk)  # absurdly long line: skip it rather than stall
            except OSError:
                pass
            try:
                st = stpath.stat()
                sig = (st.st_mtime_ns, st.st_size, rpath.exists())
            except OSError:
                sig = None
            if sig != last_state:
                last_state = sig
                s = data.read_json(stpath, {}) or {}
                w.write(b"event: state\ndata: %s\n\n" % json.dumps(
                    {"status": s.get("status"), "updated": s.get("updated"), "report": bool(sig and sig[2])}).encode())
                if sig and sig[2]:
                    w.write(b"event: end\ndata: {}\n\n")
                    w.flush()
                    return
            if time.time() - beat > 15:
                beat = time.time()
                w.write(b": keepalive\n\n")
            w.flush()
            time.sleep(0.5)

    # ---------------------------------------------------------- POST

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/login":
            return self.login()
        if path == "/logout":
            return self.logout()
        if not self.authorized():
            return
        try:
            self.route_post(urlsplit(self.path).path)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.crashed()

    def crashed(self):
        # Traceback to the log only; the client gets no paths or internals.
        traceback.print_exc()
        try:
            self.send(500, "Internal error.\n", "text/plain; charset=utf-8")
        except OSError:
            pass

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if n <= 0 or n > MAX_BODY:
            return None
        raw = self.rfile.read(n)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return body if isinstance(body, dict) else None

    def operator_check(self, body, need_confirm, phone_ok=False):
        """None if this request may act as operator, else (code, message).

        phone_ok lifts only the "not a phone" rule, for the three bug decisions
        (see bugs_post); the sign-in and the CSRF token are needed all the same.
        """
        if self.is_mobile() and not phone_ok:
            return 403, "view only on phones"
        token = self.headers.get("X-CSRF-Token", "") or str((body or {}).get("csrf", ""))
        if not hmac.compare_digest(token.encode(), self.config.csrf().encode()):
            return 403, "missing or bad CSRF token"
        if body is None:
            return 400, "bad JSON body"
        if need_confirm and body.get("confirm") is not True:
            return 400, "confirm required"
        return None

    def validate_choice(self, project, suites, mode):
        if not isinstance(project, str) or not data.NAME_RE.match(project):
            return "unknown project"
        try:
            projs = cli.projects()
        except cli.CLIError as e:
            return "cannot list projects: %s" % e
        p = projs.get(project)
        if not p:
            return "unknown project"
        if (not isinstance(suites, list) or not suites or len(suites) > 64
                or not all(isinstance(s, str) for s in suites) or len(set(suites)) != len(suites)):
            return "pick at least one suite"
        bad = [s for s in suites if s not in p["suites"]]
        if bad:
            return "unknown suite: %s" % ", ".join(sorted(bad))[:200]
        if mode not in cli.ALLOWED_MODES:
            return "unknown mode"
        return None

    def route_post(self, path):
        body = self.read_body()
        if path == "/api/runs":
            denied = self.operator_check(body, need_confirm=True)
            if denied:
                return self.send_json(denied[0], {"error": denied[1]})
            project, suites, mode = body.get("project"), body.get("suites"), body.get("mode", "scripted")
            err = self.validate_choice(project, suites, mode)
            if err:
                return self.send_json(400, {"error": err})
            try:
                rid = cli.start(project, suites, mode)
            except cli.CLIError as e:
                return self.send_json(409, {"error": str(e)})
            if not data.split_run_id(rid):
                return self.send_json(502, {"error": "e2e run returned no run-id"})
            return self.send_json(201, {"run": rid, "url": "/runs/%s" % rid})
        if path == "/api/projects":
            denied = self.operator_check(body, need_confirm=False)
            if denied:
                return self.send_json(denied[0], {"error": denied[1]})
            return self.add_project(body)
        m = re.match(r"^/api/runs/([^/]+)/stop$", path)
        if m:
            denied = self.operator_check(body, need_confirm=True)
            if denied:
                return self.send_json(denied[0], {"error": denied[1]})
            run = data.load_run(unquote(m.group(1)))
            if not run:
                return self.send_json(404, {"error": "no such run"})
            if run["request"].get("requested_by") != "console":
                return self.send_json(403, {"error": "only runs started from the console can be stopped here"})
            if run["status"] in data.TERMINAL or run["has_report"]:
                return self.send_json(409, {"error": "run already finished"})
            try:
                cli.stop(run["run"])
            except cli.CLIError as e:
                return self.send_json(409, {"error": str(e)})
            return self.send_json(202, {"run": run["run"], "stopping": True})
        if path == "/api/triage":
            denied = self.operator_check(body, need_confirm=False)
            if denied:
                return self.send_json(denied[0], {"error": denied[1]})
            return self.triage(body)
        m = re.match(r"^/api/bugs/([^/]+)(?:/([^/]+)/([^/]+))?$", path)
        if m:
            return self.bugs_post(body, unquote(m.group(1)), m.group(2) and unquote(m.group(2)), m.group(3))
        return self.send_json(404, {"error": "not found"})

    def bugs_post(self, body, project, bug, action):
        """POST /api/bugs/<project> (add) and /api/bugs/<project>/<id>/<action>."""
        if bug is not None and action not in BUG_ACTIONS:
            return self.send_json(404, {"error": "not found"})
        # CONTRACT.md "Console roles", phone: the one deliberate exception to
        # "mobile user agents are always viewer". A signed-in phone may send
        # exactly approve / reject / reopen on a bug, because that is the owner
        # deciding from the phone, and it is recorded as `--via phone`. Adding
        # and editing a bug stay operator-only, like runs, stops and triage
        # marks. Do not grow PHONE_BUG_ACTIONS without changing the contract.
        phone_ok = bug is not None and action in PHONE_BUG_ACTIONS
        denied = self.operator_check(body, need_confirm=False, phone_ok=phone_ok)
        if denied:
            return self.send_json(denied[0], {"error": denied[1]})
        if not self.known_project(project):
            return self.send_json(400, {"error": "unknown project"})
        if bug is None:
            return self.bug_add(body, project)
        if not BUG_RE.match(bug):
            return self.send_json(400, {"error": "bad bug id (like B-12)"})
        via = "phone" if self.is_mobile() else "console"
        priority, reason, text = None, None, ()
        if action == "approve":
            priority = body.get("priority")
            if priority not in PRIORITIES:
                return self.send_json(400, {"error": "priority must be one of %s" % ", ".join(PRIORITIES)})
        elif action == "reject":
            reason = body.get("reason")
            reason = reason.strip() if isinstance(reason, str) else ""
            if not reason or len(reason) > pages.BUG_REASON_MAX or "\x00" in reason:
                return self.send_json(400, {"error": "reason: 1 to %d characters" % pages.BUG_REASON_MAX})
        elif action == "edit":
            text, err = bug_text(body, BUG_EDIT_TEXT, keep_empty=True)
            if err:
                return self.send_json(400, {"error": err})
            if ("title", "") in text:
                return self.send_json(400, {"error": "title cannot be empty"})
            priority = body.get("priority")
            if priority is not None and priority not in PRIORITIES:
                return self.send_json(400, {"error": "priority must be one of %s" % ", ".join(PRIORITIES)})
            if not text and not priority:
                return self.send_json(400, {"error": "nothing to change"})
        try:
            card = cli.bug_write(cli.bug_decide_argv(project, bug, action, via, priority, reason, text))
        except cli.CLIError as e:
            return self.send_json(409, {"error": str(e)})
        return self.send_json(200, card if isinstance(card, dict) else {})

    def bug_add(self, body, project):
        text, err = bug_text(body, BUG_TEXT, keep_empty=False)
        if err:
            return self.send_json(400, {"error": err})
        if not text or text[0][0] != "title":
            return self.send_json(400, {"error": "title is required"})
        kind, suggest, flow, rid = body.get("kind", "bug"), body.get("suggest"), body.get("flow"), body.get("run")
        if kind not in BUG_KINDS:
            return self.send_json(400, {"error": "kind must be one of %s" % ", ".join(BUG_KINDS)})
        if suggest not in (None, "") + PRIORITIES:
            return self.send_json(400, {"error": "suggest must be one of %s" % ", ".join(PRIORITIES)})
        if flow not in (None, "") and not (isinstance(flow, str) and FLOW_RE.match(flow)):
            return self.send_json(400, {"error": "flow must look like suite/flow"})
        if rid not in (None, ""):
            run = data.load_run(rid) if isinstance(rid, str) else None
            # load_run found the folder, so rid is a well-formed run-id of this runs root.
            if not run or run["project"] != project or data.split_run_id(rid)[0] != project:
                return self.send_json(400, {"error": "no such run in %s" % project})
            known = {f.get("flow") for f in run.get("failures") or []} | {f.get("id") for f in run.get("flows") or []}
            if flow and flow not in known:
                return self.send_json(400, {"error": "unknown flow in that run"})
        try:
            card = cli.bug_write(cli.bug_add_argv(project, text, kind, flow or None, rid or None, suggest or None))
        except cli.CLIError as e:
            return self.send_json(409, {"error": str(e)})
        return self.send_json(201, card if isinstance(card, dict) else {})

    def add_project(self, body):
        path, name = body.get("path"), body.get("name")
        if not isinstance(name, str) or not data.NAME_RE.match(name) or len(name) > 40:
            return self.send_json(400, {"error": "name: lowercase letters, digits, - or _"})
        if not isinstance(path, str) or not path.startswith("/") or len(path) > 400 or "\x00" in path:
            return self.send_json(400, {"error": "path must be an absolute local path"})
        # Only folders under the owner's home: the console must not be a way
        # to point the engine at arbitrary places on the Mac.
        real = os.path.realpath(path)
        if not real.startswith(os.path.realpath(os.path.expanduser("~")) + os.sep) or not os.path.exists(real):
            return self.send_json(400, {"error": "path must exist inside your home folder"})
        try:
            res = cli.add(real, name)
        except cli.CLIError as e:
            return self.send_json(400, {"error": str(e)})
        return self.send_json(201, res if isinstance(res, dict) else {"name": name})

    def triage(self, body):
        rid, flow, mark = body.get("run"), body.get("flow"), body.get("mark")
        note = body.get("note", "")
        if mark not in MARKS:
            return self.send_json(400, {"error": "mark must be one of %s" % ", ".join(MARKS)})
        if not isinstance(note, str) or len(note) > 500:
            return self.send_json(400, {"error": "note too long"})
        run = data.load_run(rid) if isinstance(rid, str) else None
        if not run or not run["has_report"]:
            return self.send_json(404, {"error": "no finished run %s" % rid})
        known = {f.get("flow") for f in run.get("failures") or []} | {f.get("id") for f in run.get("flows") or []}
        if not isinstance(flow, str) or flow not in known:
            return self.send_json(400, {"error": "unknown flow"})
        try:
            entry = cli.triage(run["run"], flow, mark, "console:%s" % self.config.user.decode(), note)
        except cli.CLIError as e:
            return self.send_json(409, {"error": str(e)})
        return self.send_json(201, entry)


def make_server(host, port, config):
    handler = type("BoundHandler", (Handler,), {"config": config})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def main():
    config = load_config()
    host = os.environ.get("E2E_CONSOLE_HOST", "127.0.0.1")
    port = int(os.environ.get("E2E_CONSOLE_PORT", "4020"))
    srv = make_server(host, port, config)
    sys.stderr.write("e2e console on http://%s:%d (E2E_HOME=%s, bin=%s)\n" % (host, port, data.home(), cli.e2e_bin()))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
