"""App Store Connect: settings file, scrubber, small API client, altool verdicts.

Stdlib only. The ES256 token is signed by `openssl dgst -sha256 -sign` and the
DER signature converted to raw r||s, so no JWT library is needed.

Secrets (RELEASE-PLAN.md decision 2): ASC_ISSUER_ID, ASC_KEY_ID, ASC_KEY_PATH
live in ~/.config/e2e/release.env (mode 600). This module reads them and
never prints them: `load_settings()` registers key id and issuer id with the
scrubber, and everything the engine writes to a step log or an event goes
through `scrub()` first. The .p8 is read only by openssl, never copied.
"""

import base64
import json
import os
import re
import stat
import subprocess
import time
import urllib.error
import urllib.request

API = "https://api.appstoreconnect.apple.com"
ENV_KEYS = ("ASC_ISSUER_ID", "ASC_KEY_ID", "ASC_KEY_PATH")


class AscError(Exception):
    """Settings problem or an API answer that retrying will not fix."""


class Transient(AscError):
    """Network trouble or an Apple 5xx: worth retrying."""


# --- scrubber ---------------------------------------------------------------

class Scrubber(object):
    def __init__(self):
        self.items = []

    def add(self, secret, replacement="***"):
        if secret and len(secret) >= 4 and all(secret != s for s, _ in self.items):
            self.items.append((secret, replacement))
            self.items.sort(key=lambda x: -len(x[0]))  # longest first

    def clear(self):
        self.items = []

    def clean(self, text):
        if not isinstance(text, str):
            return text
        for secret, repl in self.items:
            if secret in text:
                text = text.replace(secret, repl)
        return text

    def clean_obj(self, obj):
        if isinstance(obj, str):
            return self.clean(obj)
        if isinstance(obj, dict):
            return {k: self.clean_obj(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.clean_obj(v) for v in obj]
        return obj


SCRUB = Scrubber()


def scrub(text):
    return SCRUB.clean(text)


def scrub_file(path):
    """Rewrite a log in place with secrets removed. Missing file: nothing."""
    try:
        with open(path, errors="replace") as f:
            text = f.read()
    except OSError:
        return
    clean = SCRUB.clean(text)
    if clean != text:
        with open(path, "w") as f:
            f.write(clean)


# --- settings ---------------------------------------------------------------

class Settings(object):
    def __init__(self, issuer_id, key_id, key_path):
        self.issuer_id, self.key_id, self.key_path = issuer_id, key_id, key_path

    def __repr__(self):  # never show values
        return "Settings(<hidden>)"


def env_path():
    return os.environ.get("E2E_RELEASE_ENV") or os.path.expanduser("~/.config/e2e/release.env")


def _loose(path):
    return stat.S_IMODE(os.stat(path).st_mode) & 0o077


def parse_env(text):
    out = {}
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#") or "=" not in ln:
            continue
        k, _, v = ln.partition("=")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip().removeprefix("export ").strip()] = v
    return out


def load_settings(path=None):
    """Read the release settings. Refuses a missing file, a file or key that
    group/others can read, and any missing value. Registers the key id and
    issuer id with the scrubber. Error text names files and keys, never values."""
    path = path or env_path()
    if not os.path.isfile(path):
        raise AscError("release settings missing: %s (ASC_ISSUER_ID, ASC_KEY_ID, ASC_KEY_PATH)" % path)
    if _loose(path):
        raise AscError("%s is readable by others; run: chmod 600 %s" % (path, path))
    with open(path) as f:
        vals = parse_env(f.read())
    missing = [k for k in ENV_KEYS if not vals.get(k)]
    if missing:
        raise AscError("%s: missing %s" % (path, ", ".join(missing)))
    key_path = os.path.expanduser(vals["ASC_KEY_PATH"])
    if not os.path.isfile(key_path):
        raise AscError("ASC_KEY_PATH: no such file (%s)" % key_path)
    if _loose(key_path):
        raise AscError("the key file %s is readable by others; run: chmod 600 on it" % key_path)
    SCRUB.add(vals["ASC_KEY_ID"])
    SCRUB.add(vals["ASC_ISSUER_ID"])
    return Settings(vals["ASC_ISSUER_ID"], vals["ASC_KEY_ID"], key_path)


def altool_key_dir(settings):
    """altool finds `AuthKey_<id>.p8` in a few fixed folders, or in
    API_PRIVATE_KEYS_DIR. Point it at the key's own folder; nothing is copied."""
    if os.path.basename(settings.key_path) == "AuthKey_%s.p8" % settings.key_id:
        return os.path.dirname(settings.key_path)
    return None


# --- token and client -------------------------------------------------------

def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=")


def der_to_raw(der):
    """DER ECDSA signature -> 64-byte r||s."""
    i = 2 if der[1] < 0x80 else 2 + (der[1] & 0x7F)
    rl = der[i + 1]
    r = der[i + 2:i + 2 + rl]
    i += 2 + rl
    sl = der[i + 1]
    s = der[i + 2:i + 2 + sl]
    return r[-32:].rjust(32, b"\0") + s[-32:].rjust(32, b"\0")


def make_token(settings, now=None):
    now = int(now or time.time())
    h = _b64(json.dumps({"alg": "ES256", "kid": settings.key_id, "typ": "JWT"}).encode())
    p = _b64(json.dumps({"iss": settings.issuer_id, "iat": now, "exp": now + 600,
                         "aud": "appstoreconnect-v1"}).encode())
    r = subprocess.run(["openssl", "dgst", "-sha256", "-sign", settings.key_path],
                       input=h + b"." + p, capture_output=True, timeout=30)
    if r.returncode != 0:
        raise AscError("openssl could not sign the token (is ASC_KEY_PATH a .p8 key?)")
    return (h + b"." + p + b"." + _b64(der_to_raw(r.stdout))).decode()


class Client(object):
    """request(method, path, body) -> (status, json). 5xx and network errors
    raise Transient; other statuses come back to the caller."""

    def __init__(self, settings):
        self.settings = settings

    def request(self, method, path, body=None, timeout=30):
        url = path if path.startswith("https://") else API + path
        if not url.startswith(API + "/"):
            raise AscError("refusing a non-Apple URL")
        req = urllib.request.Request(
            url, method=method, data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": "Bearer " + make_token(self.settings),
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            raise Transient("network: %s" % type(e).__name__)
        if status >= 500:
            raise Transient("Apple answered %d" % status)
        try:
            return status, json.loads(raw or b"{}")
        except ValueError:
            return status, {}


class ReadOnly(object):
    """Wraps a client so only GET gets through: builds that must not change
    anything at Apple (`build --signed`) use this."""

    def __init__(self, inner):
        self.inner = inner

    def request(self, method, path, body=None, timeout=30):
        if method.upper() != "GET":
            raise AscError("read-only client: refusing %s" % method)
        return self.inner.request(method, path, body, timeout)


# --- reading builds ---------------------------------------------------------

def builds_of_app(api, app_id, version=None):
    """Builds of the app (newest first): [{id, version, state, uses_encryption}]."""
    path = "/v1/builds?filter[app]=%s&limit=200&sort=-uploadedDate" % app_id
    if version is not None:
        path += "&filter[version]=%s" % version
    out = []
    for _ in range(5):
        status, data = api.request("GET", path)
        if status != 200:
            raise AscError("builds: App Store Connect answered %d" % status)
        for b in data.get("data", []):
            a = b.get("attributes", {})
            out.append({"id": b["id"], "version": str(a.get("version")),
                        "state": a.get("processingState"),
                        "uses_encryption": a.get("usesNonExemptEncryption")})
        nxt = (data.get("links") or {}).get("next")
        if not nxt or version is not None:
            break
        path = nxt
    return out


def highest_build_number(builds):
    nums = [int(b["version"]) for b in builds if re.match(r"^\d+$", b["version"])]
    return max(nums) if nums else 0


def next_build_number(asc_max, counter):
    """RELEASE-PLAN.md: max(App Store Connect's highest, the counter file) + 1."""
    return max(asc_max or 0, counter or 0) + 1


# --- altool -----------------------------------------------------------------

VERDICT_OK_RE = re.compile(r"(UPLOAD|VERIFY) SUCCEEDED with no errors")
VERDICT_BAD_RE = re.compile(r"(UPLOAD|VERIFY) FAILED")
TRANSIENT_RE = re.compile(
    r"timed out|NSURLErrorDomain|network connection was lost|could not connect|"
    r"Internal Server Error|Service Unavailable|Bad Gateway|\b50[0234]\b|-1001|-1005|-1009", re.I)


def parse_verdict(text):
    """altool's closing verdict first; ERROR lines only matter without one
    (release.yml, v1.52.0: a stray ERROR after a delivered build marked the
    release failed). Returns {"verdict": ok|failed|none, "errors": [...]}."""
    ok = VERDICT_OK_RE.findall(text)
    bad = VERDICT_BAD_RE.findall(text)
    errors = [ln.strip() for ln in text.splitlines() if "ERROR:" in ln][:5]
    pos_ok = [m.start() for m in VERDICT_OK_RE.finditer(text)]
    pos_bad = [m.start() for m in VERDICT_BAD_RE.finditer(text)]
    if ok or bad:
        verdict = "ok" if (pos_ok and (not pos_bad or max(pos_ok) > max(pos_bad))) else "failed"
    else:
        verdict = "none"
    return {"verdict": verdict, "errors": errors, "transient": bool(TRANSIENT_RE.search(text))}
