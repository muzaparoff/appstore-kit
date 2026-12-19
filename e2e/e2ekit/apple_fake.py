"""Fake Apple for dry runs and tests: altool, App Store Connect, the keychain.

State lives in a JSON file ($E2E_FAKE_APPLE, default <home>/engine/fake-apple.json)
so a resumed release in a new process sees what the first one did. A test
writes a scenario into it; the fake appends every call to `calls`, which is
how tests prove "nothing was uploaded" or "no second upload".

Scenario keys (all optional):
  altool      {"validate": MODE, "upload": MODE}   MODE: ok | stray | exit0fail |
              noverdict | noverdict_delivered | exit1 | transient_once | fail
              ("stray": a CDUploader ERROR line, then SUCCEEDED; "exit0fail":
              exit 0 and UPLOAD FAILED; "noverdict": exit 0, no verdict, build
              never arrives; "noverdict_delivered": no verdict but the build
              arrives; "transient_once": a network timeout the first time)
  builds      [{"id","version","state","uses":null|bool}]   already at Apple
  absent_polls  int   polls on which a freshly uploaded build is not listed
  processing  ["PROCESSING", ..., "VALID"]   one entry per poll, last repeats
  groups      [{"id","name","internal","all"}]
  attach      {"<group id>": 422}   forced status for the attach call
  internal_state  READY_FOR_BETA_TESTING   (buildBetaDetail)
  fail_get    {"<path prefix>": n}   n Apple 500s before an answer
  identities  [["<sha1>", "<name>"], ...]
  codesign    "ok" | "bad"
  patch       status   forced answer to the compliance PATCH
  echo_secrets  true   altool output repeats key id and issuer id (scrubber test)
"""

import json
import os
import re

from . import store

DEFAULT_IDENTITY = ("A1B2C3D4E5F60718293A4B5C6D7E8F9012345678",
                    "Apple Distribution: Fake Studio (%s)")


def state_path():
    return os.environ.get("E2E_FAKE_APPLE") or os.path.join(store.engine_dir(), "fake-apple.json")


def load():
    return store.read_json(state_path(), {}) or {}


def save(data):
    store.atomic_write_json(state_path(), data)


class FakeApple(object):
    """Same request() as asc.Client, answered from the scenario."""

    def request(self, method, path, body=None, timeout=30):
        d = load()
        d.setdefault("calls", []).append("%s %s" % (method, path))
        try:
            return self._answer(d, method, path, body)
        finally:
            save(d)

    # -- helpers
    def _builds(self, d):
        return d.setdefault("builds", [])

    def _attrs(self, b):
        return {"version": b["version"], "processingState": b["state"],
                "usesNonExemptEncryption": b.get("uses")}

    def _answer(self, d, method, path, body):
        for prefix, n in list((d.get("fail_get") or {}).items()):
            if method == "GET" and path.startswith(prefix) and n > 0:
                d["fail_get"][prefix] = n - 1
                from .asc import Transient
                raise Transient("Apple answered 500")
        m = re.match(r"^/v1/builds\?filter\[app\]=\d+", path)
        if method == "GET" and m:
            return 200, {"data": self._visible(d, path)}
        m = re.match(r"^/v1/builds/([^/]+)/buildBetaDetail$", path)
        if method == "GET" and m:
            return 200, {"data": {"attributes": {
                "internalBuildState": d.get("internal_state", "READY_FOR_BETA_TESTING")}}}
        m = re.match(r"^/v1/builds/([^/?]+)$", path)
        if method == "PATCH" and m:
            if d.get("patch"):
                return d["patch"], {}
            for b in self._builds(d):
                if b["id"] == m.group(1):
                    b["uses"] = body["data"]["attributes"]["usesNonExemptEncryption"]
                    return 200, {"data": {"id": b["id"], "attributes": self._attrs(b)}}
            return 404, {}
        m = re.match(r"^/v1/apps/\d+/betaGroups", path)
        if method == "GET" and m:
            return 200, {"data": [
                {"id": g["id"], "attributes": {"name": g["name"], "isInternalGroup": bool(g.get("internal")),
                                               "hasAccessToAllBuilds": bool(g.get("all"))}}
                for g in d.get("groups", [])]}
        m = re.match(r"^/v1/betaGroups/([^/]+)/relationships/builds$", path)
        if method == "POST" and m:
            gid = m.group(1)
            forced = (d.get("attach") or {}).get(gid)
            if forced:
                return forced, {"errors": [{"status": str(forced)}]}
            d.setdefault("attached", {}).setdefault(gid, []).append(body["data"][0]["id"])
            return 204, {}
        m = re.match(r"^/v1/betaGroups/([^/]+)/builds", path)
        if method == "GET" and m:
            return 200, {"data": [{"id": i} for i in (d.get("attached") or {}).get(m.group(1), [])]}
        return 404, {}

    def _visible(self, d, path):
        """Builds the list shows. A fresh upload hides for `absent_polls` polls,
        then moves through `processing`."""
        want = re.search(r"filter\[version\]=(\d+)", path)
        out = []
        for b in self._builds(d):
            if b.get("fresh"):
                if b.get("absent", 0) > 0:
                    if want:
                        b["absent"] -= 1
                    continue
                seq = d.get("processing") or ["VALID"]
                i = b.get("poll", 0)
                b["state"] = seq[min(i, len(seq) - 1)]
                if want:
                    b["poll"] = i + 1
            if want and b["version"] != want.group(1):
                continue
            out.append({"id": b["id"], "attributes": self._attrs(b)})
        return out


# --- altool ------------------------------------------------------------------

def altool_text(mode, ipa, kind):
    """(output text, exit code) of a fake altool run; registers the upload."""
    d = load()
    d.setdefault("calls", []).append("ALTOOL %s" % kind)
    scenario = (d.get("altool") or {}).get(kind, "ok")
    word = "UPLOAD" if kind == "upload" else "VERIFY"
    head = "Running altool at path ...\n"
    text, code = head + "%s SUCCEEDED with no errors\n" % word, 0
    if scenario == "stray":
        text = (head + "ERROR: Failed to write CDUploaderStateInfoResumeFilePath: The file doesn't exist\n"
                + "%s SUCCEEDED with no errors\n" % word)
    elif scenario == "exit0fail":
        text = head + "ERROR: [ContentDelivery.Uploader] bad bundle\n%s FAILED\n" % word
    elif scenario in ("noverdict", "noverdict_delivered"):
        text = head + "ERROR: something odd happened\n"
    elif scenario == "exit1":
        text, code = head + "%s FAILED\n" % word, 1
    elif scenario == "transient_once":
        if not d.setdefault("seen", {}).get(kind):
            d["seen"][kind] = True
            text, code = head + "ERROR: The request timed out. (-1001)\n%s FAILED\n" % word, 1
    delivered = kind == "upload" and (scenario in ("ok", "stray", "noverdict_delivered")
                                      or (scenario == "transient_once" and code == 0))
    if delivered:
        number = _ipa_build(ipa)
        d.setdefault("builds", []).append({"id": "fake-b%s" % number, "version": str(number),
                                           "state": "PROCESSING", "uses": d.get("uses_encryption"),
                                           "fresh": True, "absent": d.get("absent_polls", 0)})
    save(d)
    return text, code


def _ipa_build(ipa):
    try:
        with open(ipa, "rb") as f:
            m = re.search(rb"build=(\d+)", f.read())
        return int(m.group(1)) if m else 0
    except OSError:
        return 0


def identities(app_team):
    d = load()
    if d.get("identities") is not None:
        return [tuple(i) for i in d["identities"]]
    return [(DEFAULT_IDENTITY[0], DEFAULT_IDENTITY[1] % app_team)]


def codesign_text(app_path, bundle_id, team):
    if load().get("codesign") == "bad":
        return "Identifier=%s\nAuthority=Apple Development: Someone\nTeamIdentifier=WRONGTEAM1\n" % bundle_id
    return ("Executable=%s\nIdentifier=%s\nAuthority=Apple Distribution: Fake Studio (%s)\n"
            "TeamIdentifier=%s\n" % (app_path, bundle_id, team, team))
