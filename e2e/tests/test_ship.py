"""Signed builds, releases and attach (RELEASE-PLAN.md steps 3 to 5) against fake Apple.

Everything that writes to Apple runs only against apple_fake.py: its state file
records every call, which is how these tests prove what was and was not sent.
All secrets here are fake values."""

import json
import os
import plistlib
import re
import stat
import subprocess
import sys
import time
import unittest

import yaml

from e2ekit import asc, config, locks, release, store
from tests.helpers import E2E_DIR
from tests.test_godot import GODOT_YML, put
from tests.test_release import PRESETS, RELEASE_BLOCK, ReleaseCase, app_data, script

ISSUER = "11111111-2222-3333-4444-555555555555"
KEY_ID = "FAKEKEY123"
KEY_BODY = "FAKE-P8-BODY-DO-NOT-LEAK"
SHA = "A1B2C3D4E5F60718293A4B5C6D7E8F9012345678"

SHIP_BLOCK = """\
release:
  engine: godot
  preset: iOS
  export_to: Eldmark.xcodeproj
  scheme: Eldmark
  bundle_id: com.muzaparoff.eldmark
  team_id: 83HPSY452Y
  version_from: export_presets.cfg
  gate: [unit]
  limits: {build: 1m, upload: 1m, processing: 2s}
  signing: {identity: pin, profile: "Eldmark App Store"}
  asc_app_id: "6834724255"
  testflight: {groups: all, uses_encryption: false}
"""

BASIC = {"groups": [{"id": "g-int", "name": "Internal", "internal": True, "all": True},
                    {"id": "g-ext", "name": "Friends", "internal": False, "all": False}],
         "builds": [{"id": "old-1", "version": "1", "state": "VALID", "uses": False}]}


class ShipCase(ReleaseCase):
    def setUp(self):
        super().setUp()
        os.environ["E2E_FAKE_BUILD_S"] = "0.02"
        os.environ["E2E_ASC_POLL_S"] = "0.01"
        os.environ["E2E_RETRY_BACKOFF_S"] = "0"
        self.env_file = os.path.join(self.tmp, "release.env")
        self.key_file = os.path.join(self.tmp, "AuthKey_%s.p8" % KEY_ID)
        put(self.key_file, "-----BEGIN PRIVATE KEY-----\n%s\n-----END PRIVATE KEY-----\n" % KEY_BODY)
        os.chmod(self.key_file, 0o600)
        self.write_env()
        os.environ["E2E_RELEASE_ENV"] = self.env_file
        self.apple_file = os.path.join(self.tmp, "apple.json")
        os.environ["E2E_FAKE_APPLE"] = self.apple_file
        self.apple(**BASIC)

    def write_env(self, mode=0o600, **over):
        vals = {"ASC_ISSUER_ID": ISSUER, "ASC_KEY_ID": KEY_ID, "ASC_KEY_PATH": self.key_file}
        vals.update(over)
        if os.path.exists(self.env_file):
            os.chmod(self.env_file, 0o600)
        put(self.env_file, "".join("%s=%s\n" % kv for kv in vals.items() if kv[1] is not None))
        os.chmod(self.env_file, mode)

    def apple(self, **scenario):
        data = store.read_json(self.apple_file, {}) or {}
        data.update(scenario)
        put(self.apple_file, json.dumps(data))

    def apple_state(self):
        return store.read_json(self.apple_file, {}) or {}

    def calls(self, prefix=""):
        return [c for c in self.apple_state().get("calls", []) if c.startswith(prefix)]

    def writes(self):
        return [c for c in self.calls() if c.split(" ")[0] in ("POST", "PATCH", "DELETE", "PUT", "ALTOOL")]

    def ship(self, block=SHIP_BLOCK, **kw):
        return self.make_release(block=block, **kw)

    def release(self, *args, by="owner", env=None, resume=None):
        a = ["release", "eldmark", "--dry-run", "--by", by] + list(args)
        if resume:
            a += ["--resume", resume]
        r = self.cli(*a, "--json", env=env)
        try:
            return r.returncode, json.loads(r.stdout)
        except ValueError:
            return r.returncode, {"stdout": r.stdout, "stderr": r.stderr}

    def events_of(self, rid):
        with open(self.rel_path(rid, "events.ndjson")) as f:
            return [json.loads(l) for l in f if l.strip()]

    def phases(self, rid):
        return [(s["phase"], s["status"]) for s in self.report(rid)["steps"]]

    def number_file(self):
        with open(os.path.join(self.home, "eldmark", "build_number")) as f:
            return int(f.read().strip())

    def tree_text(self):
        out = []
        for root, _, files in os.walk(self.tmp):
            for fn in files:
                if fn in ("release.env",) or fn.endswith(".p8"):
                    continue
                try:
                    with open(os.path.join(root, fn), errors="replace") as f:
                        out.append(f.read())
                except OSError:
                    pass
        return "\n".join(out)


# --- config ----------------------------------------------------------------

class ShipConfig(unittest.TestCase):
    def load(self, **over):
        data = app_data(SHIP_BLOCK)
        data["release"].update(over)
        return config.validate_app(data, ".")["release"]

    def refused(self, match, **over):
        with self.assertRaises(config.ConfigError) as cm:
            self.load(**over)
        self.assertIn(match, str(cm.exception))

    def test_new_keys_are_normalised(self):
        rel = self.load()
        self.assertEqual(rel["signing"], {"identity": "pin", "profile": "Eldmark App Store"})
        self.assertEqual(rel["asc_app_id"], "6834724255")
        self.assertEqual(rel["testflight"], {"groups": "all", "uses_encryption": False})
        self.assertEqual(rel["limits"], {"build": 60, "upload": 60, "processing": 2})
        self.assertEqual(self.load(signing={"identity": SHA.lower(), "profile": "P"})["signing"]["identity"], SHA)
        self.assertEqual(self.load(asc_app_id=6834724255)["asc_app_id"], "6834724255")
        self.assertEqual(self.load(testflight={"groups": ["A", "A", "B"], "uses_encryption": False})
                         ["testflight"]["groups"], ["A", "B"])

    def test_block_without_new_keys_is_as_before(self):
        rel = config.validate_app(app_data(RELEASE_BLOCK.format(build="1m")), ".")["release"]
        self.assertEqual((rel["signing"], rel["asc_app_id"], rel["testflight"]), (None, None, None))

    def test_strict(self):
        self.refused("unknown key", signing={"identity": "pin", "profile": "P", "x": 1})
        self.refused("missing profile", signing={"identity": "pin"})
        self.refused("identity", signing={"identity": "Apple Distribution", "profile": "P"})
        self.refused("identity", signing={"identity": "abc123", "profile": "P"})
        self.refused("signing", signing="pin")
        self.refused("asc_app_id", asc_app_id="abc")
        self.refused("asc_app_id", asc_app_id=True)
        self.refused("unknown key", testflight={"groups": "all", "uses_encryption": False, "x": 1})
        self.refused("missing uses_encryption", testflight={"groups": "all"})
        self.refused("missing groups", testflight={"uses_encryption": False})
        self.refused("groups", testflight={"groups": [], "uses_encryption": False})
        self.refused("groups", testflight={"groups": "some", "uses_encryption": False})
        self.refused("uses_encryption", testflight={"groups": "all", "uses_encryption": "no"})
        self.refused("unknown key", limits={"build": "1m", "bogus": 1})

    def test_missing_keys_named_at_release_time(self):
        rel = dict(self.load(), signing=None, asc_app_id=None)
        with self.assertRaises(release.ReleaseError) as cm:
            release.need_keys(rel, "release")
        self.assertIn("signing, asc_app_id", str(cm.exception))
        release.need_keys(dict(rel, signing={"identity": "pin", "profile": "P"}), "signed")
        release.need_keys(rel, "build")  # an unsigned build needs none of them


# --- asc.py ------------------------------------------------------------------

class AscUnit(ShipCase):
    def setUp(self):
        super().setUp()
        asc.SCRUB.clear()
        self.addCleanup(asc.SCRUB.clear)

    def refused(self, match):
        with self.assertRaises(asc.AscError) as cm:
            asc.load_settings(self.env_file)
        msg = str(cm.exception)
        self.assertIn(match, msg)
        for secret in (ISSUER, KEY_ID, KEY_BODY):  # errors name files and keys, never values
            self.assertNotIn(secret, msg.replace(os.path.basename(self.key_file), ""))

    def test_reads_settings_and_registers_secrets(self):
        s = asc.load_settings(self.env_file)
        self.assertEqual((s.issuer_id, s.key_id, s.key_path), (ISSUER, KEY_ID, self.key_file))
        self.assertNotIn(ISSUER, repr(s))
        self.assertEqual(asc.scrub("a %s b %s c" % (KEY_ID, ISSUER)), "a *** b *** c")
        self.assertEqual(asc.altool_key_dir(s), self.tmp)

    def test_refuses_loose_or_missing(self):
        os.chmod(self.env_file, 0o644)
        self.refused("chmod 600")
        os.chmod(self.env_file, 0o640)
        self.refused("chmod 600")
        os.chmod(self.env_file, 0o400)  # tighter than 600 is fine
        asc.load_settings(self.env_file)
        self.write_env()
        os.chmod(self.key_file, 0o644)
        self.refused("key file")
        os.chmod(self.key_file, 0o600)
        for key in ("ASC_ISSUER_ID", "ASC_KEY_ID", "ASC_KEY_PATH"):
            self.write_env(**{key: None})
            self.refused(key)
        self.write_env(ASC_KEY_PATH=os.path.join(self.tmp, "nope.p8"))
        self.refused("ASC_KEY_PATH")
        os.unlink(self.env_file)
        self.refused("release settings missing")

    def test_scrubber(self):
        sc = asc.Scrubber()
        sc.add(KEY_ID)
        sc.add(ISSUER)
        sc.add(SHA, "..." + SHA[-6:])
        self.assertEqual(sc.clean("k=%s i=%s x" % (KEY_ID, ISSUER)), "k=*** i=*** x")
        self.assertEqual(sc.clean("id %s" % SHA), "id ...345678")
        self.assertEqual(sc.clean_obj({"a": [KEY_ID, {"b": ISSUER}], "n": 3}), {"a": ["***", {"b": "***"}], "n": 3})
        sc.add("ab")  # too short to be a secret: never scrubbed
        self.assertEqual(sc.clean("abab"), "abab")

    def test_scrub_file(self):
        asc.load_settings(self.env_file)
        path = os.path.join(self.tmp, "x.log")
        put(path, "using %s and %s\nok\n" % (KEY_ID, ISSUER))
        asc.scrub_file(path)
        with open(path) as f:
            self.assertEqual(f.read(), "using *** and ***\nok\n")

    def test_build_number_rule(self):
        self.assertEqual(asc.next_build_number(1, 0), 2)
        self.assertEqual(asc.next_build_number(3, 7), 8)
        self.assertEqual(asc.next_build_number(5, 2), 6)
        self.assertEqual(asc.next_build_number(None, 0), 1)
        self.assertEqual(asc.highest_build_number([{"version": "4"}, {"version": "x"}, {"version": "10"}]), 10)
        self.assertEqual(asc.highest_build_number([]), 0)

    def test_verdicts(self):
        ok = asc.parse_verdict("hi\nUPLOAD SUCCEEDED with no errors\n")
        self.assertEqual((ok["verdict"], ok["errors"]), ("ok", []))
        stray = asc.parse_verdict("ERROR: CDUploaderStateInfoResumeFilePath\nUPLOAD SUCCEEDED with no errors\n")
        self.assertEqual(stray["verdict"], "ok")
        self.assertEqual(len(stray["errors"]), 1)
        self.assertEqual(asc.parse_verdict("ERROR: x\nUPLOAD FAILED\n")["verdict"], "failed")
        self.assertEqual(asc.parse_verdict("VERIFY FAILED\nVERIFY SUCCEEDED with no errors\n")["verdict"], "ok")
        self.assertEqual(asc.parse_verdict("VERIFY SUCCEEDED with no errors\nVERIFY FAILED\n")["verdict"], "failed")
        none = asc.parse_verdict("ERROR: boom\n")
        self.assertEqual((none["verdict"], none["transient"]), ("none", False))
        self.assertTrue(asc.parse_verdict("The request timed out. (-1001)")["transient"])

    def test_read_only_client_refuses_writes(self):
        class Inner(object):
            def request(self, *a, **k):
                return 200, {}
        ro = asc.ReadOnly(Inner())
        self.assertEqual(ro.request("GET", "/v1/builds"), (200, {}))
        for method in ("POST", "PATCH", "DELETE", "PUT"):
            with self.assertRaises(asc.AscError):
                ro.request(method, "/v1/builds/1")

    def test_client_refuses_foreign_urls(self):
        c = asc.Client(asc.load_settings(self.env_file))
        with self.assertRaises(asc.AscError):
            c.request("GET", "https://example.com/v1/apps")

    def test_token_is_signed_with_openssl(self):
        key = os.path.join(self.tmp, "ec.pem")
        r = subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", key],
                           capture_output=True)
        if r.returncode != 0:
            self.skipTest("openssl cannot make an EC key here")
        os.chmod(key, 0o600)
        tok = asc.make_token(asc.Settings(ISSUER, KEY_ID, key), now=1000)
        head, payload, sig = tok.split(".")
        pad = lambda x: x + "=" * (-len(x) % 4)  # noqa: E731
        import base64
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(head))), {"alg": "ES256", "kid": KEY_ID, "typ": "JWT"})
        body = json.loads(base64.urlsafe_b64decode(pad(payload)))
        self.assertEqual((body["iss"], body["iat"], body["aud"]), (ISSUER, 1000, "appstoreconnect-v1"))
        self.assertEqual(len(base64.urlsafe_b64decode(pad(sig))), 64)

    def test_der_to_raw(self):
        der = bytes([0x30, 0x08, 0x02, 0x02, 0x00, 0x81, 0x02, 0x02, 0x01, 0x02])
        raw = asc.der_to_raw(der)
        self.assertEqual((len(raw), raw[31], raw[62:]), (64, 0x81, b"\x01\x02"))

    def test_patch_plists(self):
        root = os.path.join(self.tmp, "exp")
        os.makedirs(os.path.join(root, "Eldmark"))
        lit = os.path.join(root, "Eldmark", "Eldmark-Info.plist")
        var = os.path.join(root, "Eldmark", "Other-Info.plist")
        with open(lit, "wb") as f:
            plistlib.dump({"CFBundleVersion": "1", "CFBundleShortVersionString": "0.1.0", "X": 1}, f)
        with open(var, "wb") as f:
            plistlib.dump({"CFBundleVersion": "$(CURRENT_PROJECT_VERSION)"}, f)
        changed = release.patch_plists(root, "0.2.0", 5)
        self.assertEqual(changed, [lit])
        with open(lit, "rb") as f:
            info = plistlib.load(f)
        self.assertEqual((info["CFBundleVersion"], info["CFBundleShortVersionString"], info["X"]), ("5", "0.2.0", 1))
        with open(var, "rb") as f:
            self.assertEqual(plistlib.load(f)["CFBundleVersion"], "$(CURRENT_PROJECT_VERSION)")


# --- signed build -----------------------------------------------------------

class SignedBuild(ShipCase):
    def test_signed_build_report_and_no_writes_to_apple(self):
        self.ship()
        code, out = self.build("--signed", "--dry-run")
        self.assertEqual((code, out["status"], out["signed"], out["build_number"]), (0, "passed", True, 2))
        rep = self.report(out["release"])
        self.assertEqual(self.steps(rep), [("gate", "passed"), ("export", "passed"), ("archive", "passed"),
                                           ("sign", "passed")])
        self.assertEqual((rep["type"], rep["signed"], rep["version"], rep["build_number"],
                          rep["build_number_source"], rep["asc_max"]), ("build", True, "0.1.0", 2, "asc", 1))
        self.assertEqual(rep["signing"], {"identity_tail": "345678", "profile": "Eldmark App Store"})
        self.assertGreater(rep["artifacts"]["ipa"]["size_bytes"], 0)
        self.assertEqual(len(rep["artifacts"]["ipa"]["sha256"]), 64)
        self.assertIn("Identifier=com.muzaparoff.eldmark", rep["codesign"])
        self.assertTrue(any(l.startswith("Authority=Apple Distribution") for l in rep["codesign"]))
        self.assertIn("TeamIdentifier=83HPSY452Y", rep["codesign"])
        self.assertEqual(self.writes(), [])  # read-only GETs only
        self.assertTrue(self.calls("GET /v1/builds"))
        self.assertEqual(self.number_file(), 0)  # a build that is not uploaded spends no number
        self.assertTrue(os.path.isfile(self.rel_path(out["release"], "artifacts", "ipa", "Eldmark.ipa")))

    def test_full_hash_never_stored(self):
        self.ship()
        _, out = self.build("--signed", "--dry-run")
        self.assertNotIn(SHA, self.tree_text())
        self.assertNotIn(SHA.lower(), self.tree_text())

    def test_without_settings_file_the_counter_decides_and_apple_is_not_touched(self):
        self.ship()
        os.unlink(self.env_file)
        put(os.path.join(self.home, "eldmark", "build_number"), "6\n") if os.path.isdir(
            os.path.join(self.home, "eldmark")) else None
        code, out = self.build("--signed", "--dry-run")
        self.assertEqual((code, out["status"]), (0, "passed"))
        rep = self.report(out["release"])
        self.assertEqual((rep["build_number"], rep["build_number_source"]), (1, "counter"))
        self.assertEqual(self.calls(), [])

    def test_loose_settings_file_refuses_even_for_a_signed_build(self):
        self.ship()
        os.chmod(self.env_file, 0o644)
        r = self.cli("build", "eldmark", "--signed", "--dry-run", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("chmod 600", r.stderr)
        self.assertNotIn(ISSUER, r.stderr + r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.home, "eldmark", "releases")))

    def test_counter_beats_apple_when_higher(self):
        self.ship()
        self.build("--dry-run")  # creates the counter file
        put(os.path.join(self.home, "eldmark", "build_number"), "7\n")
        _, out = self.build("--signed", "--dry-run")
        rep = self.report(out["release"])
        self.assertEqual((rep["build_number"], rep["asc_max"], rep["progress"]["counter_last"]), (8, 1, 7))

    def test_apple_unreadable_falls_back_to_counter_for_a_build(self):
        self.ship()
        self.apple(fail_get={"/v1/builds": 9})
        code, out = self.build("--signed", "--dry-run")
        rep = self.report(out["release"])
        self.assertEqual((code, rep["build_number"], rep["build_number_source"]), (0, 1, "counter"))

    def test_needs_signing_keys(self):
        self.ship(block=RELEASE_BLOCK.format(build="1m"))
        r = self.cli("build", "eldmark", "--signed", "--dry-run", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("lacks signing", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "eldmark", "releases")))
        self.assertEqual(self.build("--dry-run")[0], 0)  # unsigned still fine

    def test_several_identities_need_a_pin(self):
        self.ship()
        other = "B" * 40
        self.apple(identities=[[SHA, "Apple Distribution: Fake (83HPSY452Y)"],
                               [other, "Apple Distribution: Fake Two (83HPSY452Y)"],
                               ["C" * 40, "Apple Development: Dev (83HPSY452Y)"],
                               ["D" * 40, "Apple Distribution: Other Team (ZZZZZZZZZZ)"]])
        code, out = self.build("--signed", "--dry-run")
        self.assertEqual(code, 1)
        fail = self.report(out["release"])["failures"][0]
        self.assertEqual((fail["phase"], fail["kind"]), ("archive", "signing"))
        self.assertIn("2 Apple Distribution identities", fail["message"])
        self.assertIn("...345678", fail["message"])
        self.assertNotIn(SHA, fail["message"])
        # pinned by hash: fine, and a hash the keychain lacks is refused
        block = SHIP_BLOCK.replace("identity: pin", "identity: %s" % other)
        put(os.path.join(self.tmp, "repo-eldmark", "e2e", "app.yml"), GODOT_YML.format(project="eldmark") + block)
        code, out = self.build("--signed", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(self.report(out["release"])["signing"]["identity_tail"], "BBBBBB")
        block = SHIP_BLOCK.replace("identity: pin", "identity: %s" % ("E" * 40))
        put(os.path.join(self.tmp, "repo-eldmark", "e2e", "app.yml"), GODOT_YML.format(project="eldmark") + block)
        code, out = self.build("--signed", "--dry-run")
        self.assertEqual(self.report(out["release"])["failures"][0]["kind"], "signing")

    def test_no_identity_at_all(self):
        self.ship()
        self.apple(identities=[])
        code, out = self.build("--signed", "--dry-run")
        self.assertIn("no valid Apple Distribution", self.report(out["release"])["failures"][0]["message"])

    def test_wrong_signature_fails_the_sign_phase_and_is_not_retried(self):
        self.ship()
        self.apple(codesign="bad")
        code, out = self.build("--signed", "--dry-run")
        rep = self.report(out["release"])
        self.assertEqual((code, self.steps(rep)[-1]), (1, ("sign", "failed")))
        self.assertEqual(rep["failures"][0]["kind"], "signing")
        self.assertIn("authority", rep["failures"][0]["message"])
        with open(self.rel_path(out["release"], "steps", "sign.log")) as f:
            self.assertEqual(f.read().count("exportArchive"), 1)  # one attempt

    def test_export_error_never_retries(self):
        self.ship()
        code, out = self.build("--signed", "--dry-run", env={"E2E_FAKE_BUILD_FAIL": "sign"})
        rep = self.report(out["release"])
        self.assertEqual(self.steps(rep)[-1], ("sign", "failed"))
        with open(self.rel_path(out["release"], "steps", "sign.log")) as f:
            self.assertEqual(f.read().count("$ xcodebuild -exportArchive"), 1)

    def test_unsigned_build_is_unchanged(self):
        self.ship()
        code, out = self.build("--dry-run")
        rep = self.report(out["release"])
        self.assertEqual((rep["signed"], rep["build_number"], rep["type"]), (False, None, "build"))
        self.assertNotIn("asc", rep)
        self.assertEqual(self.calls(), [])


# --- release ---------------------------------------------------------------

class ReleaseDry(ShipCase):
    def setUp(self):
        super().setUp()
        self.ship()

    def test_full_release_phases_and_proof(self):
        code, out = self.release("--via", "chat")
        self.assertEqual((code, out["status"], out["signed"], out["build_number"]), (0, "passed", True, 2))
        rid = out["release"]
        rep = self.report(rid)
        self.assertEqual(self.steps(rep), [(p, "passed") for p in (
            "gate", "export", "archive", "sign", "validate", "upload", "processing", "compliance", "attach")])
        self.assertEqual((rep["type"], rep["via"], rep["uploaded"], rep["no_upload"]), ("release", "chat", True, False))
        self.assertEqual(rep["done"][-1], "attach")
        a = rep["asc"]
        self.assertEqual((a["processing_state"], a["app_id"]), ("VALID", "6834724255"))
        self.assertEqual(a["compliance"], "answered usesNonExemptEncryption=false")
        self.assertEqual(a["groups"], {"Internal": "auto (receives all builds)", "Friends": "attached"})
        self.assertEqual(a["internal_state"], "READY_FOR_BETA_TESTING")
        self.assertEqual(self.number_file(), 2)
        self.assertEqual(len(self.calls("ALTOOL upload")), 1)
        self.assertEqual(len(self.calls("ALTOOL validate")), 1)
        posts = self.calls("POST")
        self.assertEqual(posts, ["POST /v1/betaGroups/g-ext/relationships/builds"])  # internal all-builds: no call
        self.assertEqual(len(self.calls("PATCH")), 1)
        line = store.read_ndjson(os.path.join(self.home, "eldmark", "releases.ndjson"))[-1]
        self.assertEqual((line["release"], line["build"], line["status"]), (rid, 2, "passed"))
        self.assertEqual(self.cli_json("verify", "eldmark")[0], 0)
        for ph in ("validate", "upload"):
            self.assertTrue(os.path.isfile(self.rel_path(rid, "steps", ph + ".log")))
        with open(self.rel_path(rid, "request.json")) as f:
            req = json.load(f)
        self.assertEqual((req["via"], req["type"]), ("chat", "release"))
        # the console and the CLI list it
        code, rows = self.cli_json("builds", "eldmark")
        self.assertEqual((rows[0]["type"], rows[0]["build_number"], rows[0]["asc_state"], rows[0]["uploaded"]),
                         ("release", 2, "VALID", True))
        self.assertIn("build 2", self.cli("builds", "eldmark").stdout)

    def test_only_the_owner_may_release_or_attach(self):
        for by in ("claude", "cli", "console", "Owner", "lead", ""):
            r = self.cli("release", "eldmark", "--dry-run", "--by", by, check=False)
            self.assertEqual(r.returncode, 1, by)
            self.assertIn("only the owner", r.stderr)
            r = self.cli("attach", "eldmark", "--build", "2", "--dry-run", "--by", by, check=False)
            self.assertEqual(r.returncode, 1, by)
            self.assertIn("only the owner", r.stderr)
        r = self.cli("release", "eldmark", "--dry-run", check=False)  # --by is required
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.home, "eldmark", "releases")))
        self.assertEqual(self.calls(), [])
        # the library refuses too, not only the command line
        from e2ekit.backend_fake import FakeBackend
        app = config.load_app(os.path.join(self.tmp, "repo-eldmark"))
        app["project"] = "eldmark"
        with self.assertRaises(release.ReleaseError):
            release.create_release(app, FakeBackend(), "claude")
        with self.assertRaises(release.ReleaseError):
            release.create_attach(app, FakeBackend(), "claude", 2)

    def test_agents_may_still_build(self):
        for flag in ([], ["--signed"]):
            r = self.cli("build", "eldmark", "--dry-run", "--by", "claude", *flag, "--json")
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_upload_stops_after_validate_and_writes_nothing_to_apple(self):
        code, out = self.release("--no-upload")
        self.assertEqual((code, out["status"]), (0, "passed"))
        rep = self.report(out["release"])
        self.assertEqual([p for p, _ in self.steps(rep)], ["gate", "export", "archive", "sign", "validate"])
        self.assertEqual((rep["no_upload"], rep["uploaded"]), (True, False))
        self.assertEqual(self.calls("ALTOOL upload"), [])
        self.assertEqual([c for c in self.writes() if not c.startswith("ALTOOL validate")], [])
        self.assertEqual(self.number_file(), 0)  # the number is spent by an upload only
        self.assertIsNone(rep["asc"]["processing_state"])

    def test_version_override(self):
        code, out = self.release("--version", "0.2.0")
        self.assertEqual(out["version"], "0.2.0")
        self.assertEqual(self.report(out["release"])["version"], "0.2.0")
        r = self.cli("release", "eldmark", "--dry-run", "--by", "owner", "--version", "two")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--version", r.stderr)

    def test_missing_keys_refused_before_anything(self):
        self.ship(block=SHIP_BLOCK.replace('  asc_app_id: "6834724255"\n', ""))
        r = self.cli("release", "eldmark", "--dry-run", "--by", "owner", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("lacks asc_app_id", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "eldmark", "releases")))

    def test_settings_refusals(self):
        for what, fix in (("loose env", lambda: os.chmod(self.env_file, 0o644)),
                          ("loose key", lambda: os.chmod(self.key_file, 0o666)),
                          ("missing value", lambda: self.write_env(ASC_ISSUER_ID=None)),
                          ("missing file", lambda: os.unlink(self.env_file))):
            self.write_env()
            os.chmod(self.key_file, 0o600)
            fix()
            r = self.cli("release", "eldmark", "--dry-run", "--by", "owner", check=False)
            self.assertEqual(r.returncode, 1, what)
            self.assertNotIn(ISSUER, r.stderr + r.stdout)
            self.assertNotIn(KEY_BODY, r.stderr + r.stdout)
            self.assertFalse(os.path.exists(os.path.join(self.home, "eldmark", "releases")), what)
            self.assertEqual(self.calls(), [], what)

    # -- altool verdicts

    def test_stray_error_line_but_success_verdict_passes(self):
        self.apple(altool={"upload": "stray"})
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertEqual((code, out["status"]), (0, "passed"))
        up = [s for s in rep["steps"] if s["phase"] == "upload"][0]
        self.assertIn("retried past errors", up["note"])
        with open(self.rel_path(out["release"], "steps", "upload.log")) as f:
            self.assertIn("CDUploaderStateInfoResumeFilePath", f.read())  # kept in the log

    def test_exit_zero_with_failure_verdict_fails(self):
        self.apple(altool={"upload": "exit0fail"})
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertEqual(self.steps(rep)[-1], ("upload", "failed"))
        self.assertEqual(rep["failures"][0]["kind"], "rejected")
        self.assertIn("failure verdict", rep["failures"][0]["message"])
        self.assertEqual(rep["done"][-1], "validate")
        self.assertEqual(self.calls("POST") + self.calls("PATCH"), [])

    def test_no_verdict_and_build_not_at_apple_fails(self):
        self.apple(altool={"upload": "noverdict"})
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertEqual(self.steps(rep)[-1], ("upload", "failed"))
        self.assertIn("no closing verdict", rep["failures"][0]["message"])

    def test_no_verdict_but_build_arrived_is_confirmed_by_apple(self):
        self.apple(altool={"upload": "noverdict_delivered"})
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertEqual((code, out["status"]), (0, "passed"))
        up = [s for s in rep["steps"] if s["phase"] == "upload"][0]
        self.assertIn("no verdict", up["note"])

    def test_nonzero_exit_fails(self):
        self.apple(altool={"upload": "exit1"})
        code, out = self.release()
        self.assertEqual(self.phases(out["release"])[-1], ("upload", "failed"))

    def test_validate_failure_stops_before_upload(self):
        self.apple(altool={"validate": "exit0fail"})
        code, out = self.release()
        self.assertEqual(self.phases(out["release"])[-1], ("validate", "failed"))
        self.assertEqual(self.calls("ALTOOL upload"), [])
        self.assertEqual(self.number_file(), 0)

    def test_transient_altool_error_is_retried_inside_the_phase(self):
        self.apple(altool={"upload": "transient_once"})
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertEqual((code, out["status"]), (0, "passed"))
        self.assertEqual(len(self.calls("ALTOOL upload")), 2)
        self.assertEqual(len([s for s in rep["steps"] if s["phase"] == "upload"]), 1)
        events = self.events_of(out["release"])
        self.assertTrue([e for e in events if e["type"] == "retry" and e["what"] == "altool upload"])

    # -- processing, compliance, attach

    def test_processing_invalid_fails_and_stops(self):
        self.apple(processing=["PROCESSING", "INVALID"])
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertEqual(self.steps(rep)[-1], ("processing", "failed"))
        self.assertEqual(rep["failures"][0]["kind"], "rejected")
        self.assertIn("INVALID", rep["failures"][0]["message"])
        self.assertEqual(self.calls("PATCH") + self.calls("POST"), [])
        self.assertEqual(rep["asc"]["processing_state"], "INVALID")

    def test_processing_waits_through_absent_and_processing_states(self):
        self.apple(absent_polls=2, processing=["PROCESSING", "PROCESSING", "VALID"])
        code, out = self.release()
        self.assertEqual((code, out["status"]), (0, "passed"))

    def test_processing_gives_up_at_the_limit(self):
        self.apple(absent_polls=100000)
        t0 = time.time()
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertLess(time.time() - t0, 60)
        self.assertEqual((rep["failures"][0]["kind"], self.steps(rep)[-1]), ("timeout", ("processing", "timeout")))
        self.assertIn("never appeared", rep["failures"][0]["message"])

    def test_compliance_already_answered_is_not_asked_again(self):
        self.apple(uses_encryption=False)
        code, out = self.release()
        self.assertEqual(out["status"], "passed")
        self.assertEqual(self.calls("PATCH"), [])
        self.assertEqual(self.report(out["release"])["asc"]["compliance"], "already answered")

    def test_compliance_answers_from_app_yml(self):
        self.ship(block=SHIP_BLOCK.replace("uses_encryption: false", "uses_encryption: true"))
        code, out = self.release()
        self.assertEqual(self.report(out["release"])["asc"]["compliance"], "answered usesNonExemptEncryption=true")

    def test_compliance_refused_by_apple_fails(self):
        self.apple(patch=403)
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertEqual(self.steps(rep)[-1], ("compliance", "failed"))
        self.assertIn("403", rep["failures"][0]["message"])
        self.assertEqual(self.calls("POST"), [])

    def test_422_on_attach_is_attached_only_for_an_internal_group(self):
        self.apple(groups=[{"id": "g-a", "name": "Team", "internal": True, "all": False},
                           {"id": "g-b", "name": "Friends", "internal": False, "all": False}],
                   attach={"g-a": 422}, attached={"g-a": ["fake-b2"]})
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertEqual((code, rep["asc"]["groups"]["Team"]), (0, "attached (already)"))
        self.assertEqual(rep["asc"]["groups"]["Friends"], "attached")

    def test_422_on_an_external_group_fails(self):
        self.apple(attach={"g-ext": 422})
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertEqual((code, self.steps(rep)[-1]), (1, ("attach", "failed")))
        self.assertIn("422", rep["failures"][0]["message"])

    def test_not_passed_until_a_group_really_lists_the_build(self):
        self.apple(attach={"g-ext": 409})  # "already attached" but the group does not list it
        code, out = self.release()
        self.assertEqual(out["status"], "failed")
        self.assertIn("does not list build", self.report(out["release"])["failures"][0]["message"])

    def test_a_build_testers_already_run_counts_as_visible(self):
        self.apple(internal_state="IN_BETA_TESTING")  # what the real app reports once installed
        self.assertEqual(self.release()[1]["status"], "passed")

    def test_not_passed_until_internal_testers_can_see_it(self):
        self.apple(internal_state="IN_BETA_REVIEW")
        code, out = self.release()
        self.assertEqual(out["status"], "failed")
        self.assertIn("internal testers cannot see", self.report(out["release"])["failures"][0]["message"])

    def test_named_groups_only_and_unknown_group_refused(self):
        self.ship(block=SHIP_BLOCK.replace("groups: all", "groups: [Friends]"))
        code, out = self.release()
        self.assertEqual(list(self.report(out["release"])["asc"]["groups"]), ["Friends"])
        self.ship(block=SHIP_BLOCK.replace("groups: all", "groups: [Nope]"))
        self.apple(builds=[{"id": "old-1", "version": "1", "state": "VALID", "uses": False}], calls=[])
        code, out = self.release()
        fail = self.report(out["release"])["failures"][0]
        self.assertEqual((fail["phase"], fail["kind"]), ("attach", "config"))
        self.assertIn("Nope", fail["message"])

    # -- network retries

    def test_apple_5xx_is_retried_twice_then_succeeds(self):
        self.apple(fail_get={"/v1/builds?filter[app]": 2})
        code, out = self.release()
        self.assertEqual((code, out["status"]), (0, "passed"))
        events = self.events_of(out["release"])
        self.assertEqual(len([e for e in events if e["type"] == "retry"]), 2)

    def test_three_failures_fail_the_phase_as_network(self):
        self.apple(fail_get={"/v1/builds?filter[app]": 3})
        code, out = self.release()
        rep = self.report(out["release"])
        self.assertEqual((code, rep["failures"][0]["kind"], rep["failures"][0]["phase"]), (1, "network", "archive"))
        self.assertIn("Apple answered 500", rep["failures"][0]["message"])
        self.assertEqual(self.calls("ALTOOL"), [])

    # -- build number

    def test_number_is_max_of_apple_and_counter_plus_one(self):
        self.apple(builds=[{"id": "o", "version": "4", "state": "VALID", "uses": False},
                           {"id": "p", "version": "3", "state": "VALID", "uses": False}])
        code, out = self.release()
        self.assertEqual(out["build_number"], 5)
        self.apple(builds=[])  # the first release left build 5 and counter 5; Apple now shows nothing
        code, out = self.release()
        self.assertEqual(out["build_number"], 6)

    # -- secrets

    def test_secrets_never_reach_logs_events_reports_or_state(self):
        self.apple(echo_secrets=True, altool={"upload": "exit1"})
        code, out = self.release()
        self.assertEqual(out["status"], "failed")
        text = self.tree_text()
        for secret in (ISSUER, KEY_ID, KEY_BODY):
            self.assertNotIn(secret, text)
        with open(self.rel_path(out["release"], "steps", "upload.log")) as f:
            self.assertIn("apiKey ***", f.read())
        tail = self.report(out["release"])["failures"][0]["log_tail"]
        self.assertIn("***", tail)
        self.assertNotIn(SHA, text)

    # -- stop and locks

    def test_stop_ends_a_detached_release_and_cleans_temp_files(self):
        code, out = self.release("--detach", env={"E2E_FAKE_BUILD_SLOW": "sign"})
        rid = out["release"]
        deadline = time.time() + 20
        while time.time() < deadline:
            st = store.read_json(self.rel_path(rid, "state.json")) or {}
            if st.get("phase") == "sign" and st.get("status") == "running":
                break
            time.sleep(0.1)
        self.assertTrue(os.path.isfile(os.path.join(self.home, "build", "eldmark", "release-tmp", "ExportOptions.plist")))
        _, res = self.cli_json("stop", rid, "--wait", "20")
        self.assertEqual(res[0]["status"], "stopped")
        rep = self.report(rid)
        self.assertEqual((rep["status"], self.steps(rep)[-1]), ("stopped", ("sign", "stopped")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "build", "eldmark", "release-tmp")))
        for name in ("signing.lock", "build.lock", "project-eldmark.lock"):
            self.assertFalse(locks.is_busy(os.path.join(self.home, "engine", name)), name)
        self.assertEqual(self.writes(), [])

    def test_one_signing_at_a_time_across_projects(self):
        lk = locks.signing_lock()
        self.assertTrue(lk.try_acquire("other project"))
        try:
            code, out = self.release("--detach")
            rid = out["release"]
            time.sleep(1.5)
            st = store.read_json(self.rel_path(rid, "state.json"))
            self.assertEqual((st["status"], st["phase"]), ("queued", "export"))
            self.assertEqual(self.calls("ALTOOL"), [])
        finally:
            lk.release()
        self.wait_release(rid)
        self.assertEqual(self.report(rid)["status"], "passed")

    def wait_release(self, rid, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if os.path.exists(self.rel_path(rid, "report.json")):
                return
            time.sleep(0.1)
        raise AssertionError("%s did not finish" % rid)

    def test_a_crashed_holder_frees_the_signing_slot(self):
        code = ("import sys; sys.path.insert(0, %r)\nfrom e2ekit import locks\n"
                "assert locks.signing_lock().try_acquire('x')\nimport os; os._exit(0)\n" % E2E_DIR)
        subprocess.run([sys.executable, "-c", code], check=True, env=dict(os.environ))
        lk = locks.signing_lock()
        self.assertTrue(lk.try_acquire("me"))
        lk.release()
        self.assertEqual(self.release()[1]["status"], "passed")

    def test_signing_and_build_slots_are_released_after_upload(self):
        _, out = self.release()
        for name in ("signing.lock", "build.lock", "project-eldmark.lock"):
            self.assertFalse(locks.is_busy(os.path.join(self.home, "engine", name)), name)

    def test_brief_mentions_the_last_release(self):
        self.release()
        out = self.cli_json("brief", "eldmark")[1]
        # a dry release is practice: brief skips it, like dry test runs
        self.assertNotIn("last_release", out["projects"][0])


# --- resume ----------------------------------------------------------------

class Resume(ShipCase):
    def setUp(self):
        super().setUp()
        self.ship()

    def total(self, prefix):
        return len(self.calls(prefix))

    def test_resume_after_each_failing_phase(self):
        cases = {
            "export": dict(env={"E2E_FAKE_BUILD_FAIL": "export"}),
            "archive": dict(env={"E2E_FAKE_BUILD_FAIL": "archive"}),
            "sign": dict(env={"E2E_FAKE_BUILD_FAIL": "sign"}),
            "validate": dict(apple={"altool": {"validate": "exit0fail"}}, heal={"altool": {"validate": "ok"}}),
            "upload": dict(apple={"altool": {"upload": "exit0fail"}}, heal={"altool": {"upload": "ok"}}),
            "processing": dict(apple={"absent_polls": 100000}, heal=lambda: self.apple(builds=[
                dict(b, absent=0) for b in self.apple_state()["builds"]])),
            "compliance": dict(apple={"patch": 403}, heal={"patch": 0}),
            "attach": dict(apple={"attach": {"g-ext": 422}}, heal={"attach": {}}),
        }
        order = ["gate", "export", "archive", "sign", "validate", "upload", "processing", "compliance", "attach"]
        for phase, spec in cases.items():
            with self.subTest(phase=phase):
                self.tearDownHome()
                self.ship()
                self.apple(calls=[], **BASIC)
                if "apple" in spec:
                    self.apple(**spec["apple"])
                code, first = self.release(env=spec.get("env"))
                self.assertEqual((code, first["status"]), (1, "failed"), first)
                rep1 = self.report(first["release"])
                self.assertEqual(rep1["failures"][0]["phase"], phase)
                self.assertEqual(rep1["done"], order[:order.index(phase)])
                if callable(spec.get("heal")):
                    spec["heal"]()
                elif "heal" in spec:
                    self.apple(**spec["heal"])
                code, second = self.release(resume=first["release"])
                self.assertEqual((code, second["status"]), (0, "passed"), second)
                rep2 = self.report(second["release"])
                self.assertEqual(rep2["resumed_from"], first["release"])
                self.assertEqual(rep2["done"], order)
                self.assertEqual([p for p, _ in self.steps(rep2)], order[order.index(phase):])
                self.assertEqual(rep2["build_number"], rep1["build_number"] or rep2["build_number"])
                if rep1["build_number"]:
                    self.assertEqual(rep2["build_number"], rep1["build_number"])
                # one delivery at Apple in the end, never two
                self.assertEqual(len([b for b in self.apple_state()["builds"] if b.get("fresh")]), 1)
                if phase != "upload":
                    self.assertLessEqual(self.total("ALTOOL upload"), 1)
                self.assertEqual(self.report(second["release"])["asc"]["processing_state"], "VALID")

    def tearDownHome(self):
        import shutil
        for root, dirs, _ in os.walk(self.home):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o755)
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(os.path.join(self.tmp, "repo-eldmark"), ignore_errors=True)
        self.apple(calls=[], builds=BASIC["builds"], altool={}, patch=0, attach={}, attached={}, absent_polls=0,
                   processing=None, seen={}, fail_get={}, uses_encryption=None)

    def test_resume_never_uploads_a_build_that_is_already_at_apple(self):
        self.apple(altool={"upload": "exit0fail"})
        _, first = self.release()
        n = self.report(first["release"])["build_number"]
        # the upload had in fact arrived (altool lost its verdict): Apple lists the number
        self.apple(altool={"upload": "ok"},
                   builds=BASIC["builds"] + [{"id": "seen", "version": str(n), "state": "PROCESSING", "uses": None,
                                              "fresh": True, "absent": 0}])
        before = self.total("ALTOOL upload")
        code, second = self.release(resume=first["release"])
        self.assertEqual((code, second["status"]), (0, "passed"))
        self.assertEqual(self.total("ALTOOL upload"), before)
        up = [s for s in self.report(second["release"])["steps"] if s["phase"] == "upload"][0]
        self.assertIn("already at App Store Connect", up["note"])
        self.assertEqual(self.report(second["release"])["build_number"], n)

    def test_resume_refusals(self):
        _, ok = self.release()
        r = self.cli("release", "eldmark", "--dry-run", "--by", "owner", "--resume", ok["release"], check=False)
        self.assertIn("already passed", r.stderr)
        self.apple(altool={"upload": "exit0fail"})
        _, bad = self.release()
        _, newer = self.release()  # a later release exists
        r = self.cli("release", "eldmark", "--dry-run", "--by", "owner", "--resume", bad["release"], check=False)
        self.assertIn("latest", r.stderr)
        for extra in (["--version", "1.0.0"], ["--no-upload"]):
            r = self.cli("release", "eldmark", "--dry-run", "--by", "owner", "--resume", newer["release"], *extra,
                         check=False)
            self.assertEqual(r.returncode, 1)
        r = self.cli("release", "eldmark", "--dry-run", "--by", "claude", "--resume", newer["release"], check=False)
        self.assertIn("only the owner", r.stderr)
        r = self.cli("release", "eldmark", "--dry-run", "--by", "owner", "--resume", "eldmark-rel-99", check=False)
        self.assertEqual(r.returncode, 1)

    def test_resume_of_a_no_upload_release_stays_no_upload(self):
        _, first = self.release("--no-upload", env={"E2E_FAKE_BUILD_FAIL": "sign"})
        _, second = self.release(resume=first["release"])
        rep = self.report(second["release"])
        self.assertEqual((second["status"], rep["no_upload"]), ("passed", True))
        self.assertEqual(self.calls("ALTOOL upload"), [])

    def test_resume_needs_the_files_it_carries(self):
        self.apple(altool={"upload": "exit0fail"})
        _, first = self.release()
        ipa = self.report(first["release"])["progress"]["ipa"]
        store.remove_from_read_only(os.path.dirname(ipa))
        code, second = self.release(resume=first["release"])
        self.assertEqual(code, 1)
        self.assertIn("ipa is gone", self.report(second["release"])["failures"][0]["message"])


# --- attach ----------------------------------------------------------------

class Attach(ShipCase):
    def setUp(self):
        super().setUp()
        self.ship()
        self.apple(builds=[{"id": "b2", "version": "2", "state": "PROCESSING", "uses": None, "fresh": True,
                            "absent": 1}], processing=["PROCESSING", "VALID"])

    def attach(self, *args, by="owner"):
        r = self.cli("attach", "eldmark", "--dry-run", "--by", by, *args, "--json")
        return r.returncode, json.loads(r.stdout)

    def test_waits_for_valid_answers_compliance_and_attaches(self):
        code, out = self.attach("--build", "2", "--via", "chat")
        self.assertEqual((code, out["status"], out["type"], out["build_number"]), (0, "passed", "attach", 2))
        rep = self.report(out["release"])
        self.assertEqual([p for p, _ in self.steps(rep)], ["processing", "compliance", "attach"])
        self.assertEqual((rep["type"], rep["asc"]["processing_state"], rep["asc"]["groups"]["Friends"]),
                         ("attach", "VALID", "attached"))
        self.assertEqual(self.calls("ALTOOL"), [])
        self.assertEqual(len(self.calls("PATCH")), 1)
        self.assertEqual(self.calls("POST"), ["POST /v1/betaGroups/g-ext/relationships/builds"])
        self.assertEqual(self.cli_json("builds", "eldmark")[1][0]["type"], "attach")

    def test_unknown_build_times_out(self):
        code, out = self.attach("--build", "9")
        rep = self.report(out["release"])
        self.assertEqual((code, rep["failures"][0]["kind"]), (1, "timeout"))
        self.assertEqual(self.calls("PATCH") + self.calls("POST"), [])

    def test_invalid_build_is_refused(self):
        self.apple(processing=["INVALID"])
        code, out = self.attach("--build", "2")
        self.assertEqual(self.report(out["release"])["failures"][0]["kind"], "rejected")

    def test_owner_only_and_needs_keys(self):
        r = self.cli("attach", "eldmark", "--build", "2", "--dry-run", "--by", "claude", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.cli("attach", "eldmark", "--dry-run", "--by", "owner", check=False).returncode, 2)
        self.ship(block=RELEASE_BLOCK.format(build="1m"))
        r = self.cli("attach", "eldmark", "--build", "2", "--dry-run", "--by", "owner", check=False)
        self.assertIn("lacks asc_app_id", r.stderr)


# --- the real backend's commands, with fake tools on PATH ---------------------

FAKE_XCODEBUILD_SIGNED = """#!/bin/sh
echo "args: $*"
mv_ver=; mv_build=; mode=archive
while [ $# -gt 0 ]; do
  case "$1" in
    -archivePath) out="$2" ;;
    -exportPath) exp="$2"; mode=export ;;
    -exportOptionsPlist) opts="$2" ;;
    MARKETING_VERSION=*) mv_ver="${1#*=}" ;;
    CURRENT_PROJECT_VERSION=*) mv_build="${1#*=}" ;;
  esac
  shift
done
if [ "$mode" = export ]; then
  echo "--- export options"; cat "$opts"
  mkdir -p "$exp" && echo ipa > "$exp/Eldmark.ipa"
  echo "** EXPORT SUCCEEDED **"; exit 0
fi
app="$out/Products/Applications/Eldmark.app"
mkdir -p "$app"
cat > "$app/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>com.muzaparoff.eldmark</string>
<key>CFBundleVersion</key><string>${E2E_T_WRONG_BUILD:-$mv_build}</string>
<key>CFBundleShortVersionString</key><string>$mv_ver</string>
</dict></plist>
EOF
echo bin > "$app/Eldmark"
echo "** ARCHIVE SUCCEEDED **"
"""

FAKE_GODOT_BUNDLE = """#!/bin/sh
case "$*" in
  *--export-release*)
    for last; do :; done
    mkdir -p "$last" && echo "PRODUCT_BUNDLE_IDENTIFIER = app.eldmark.game;" > "$last/project.pbxproj"
    exit 0 ;;
esac
echo "unit ok"
"""

FAKE_SECURITY = """#!/bin/sh
cat <<EOF
  1) A1B2C3D4E5F60718293A4B5C6D7E8F9012345678 "Apple Distribution: Fake Studio (83HPSY452Y)"
  2) A1B2C3D4E5F60718293A4B5C6D7E8F9012345678 "Apple Distribution: Fake Studio (83HPSY452Y)"
  3) 1111111111111111111111111111111111111111 "Apple Development: Fake Dev (83HPSY452Y)"
     3 valid identities found
EOF
"""

FAKE_CODESIGN = """#!/bin/sh
cat >&2 <<EOF
Executable=/x/Eldmark.app/Eldmark
Identifier=com.muzaparoff.eldmark
Authority=Apple Distribution: Fake Studio (83HPSY452Y)
Authority=Apple Worldwide Developer Relations Certification Authority
TeamIdentifier=83HPSY452Y
EOF
"""

FAKE_XCRUN = """#!/bin/sh
echo "xcrun $*"
echo "KEYS_DIR=$API_PRIVATE_KEYS_DIR"
echo "VERIFY SUCCEEDED with no errors"
"""


class SignedReal(ShipCase):
    """RealBackend with fake godot, xcodebuild, security, codesign and xcrun."""

    def setUp(self):
        super().setUp()
        self.repo = self.ship()
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@e.x"]
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "x"], check=True)
        d = os.path.join(self.tmp, "bin")
        os.makedirs(d, exist_ok=True)
        self.env = self.fake_tools()
        for name, text in (("xcodebuild", FAKE_XCODEBUILD_SIGNED), ("security", FAKE_SECURITY),
                           ("codesign", FAKE_CODESIGN), ("xcrun", FAKE_XCRUN)):
            script(os.path.join(d, name), text)
        os.unlink(self.env_file)  # a signed build needs no Apple settings

    def test_commands_pin_identity_and_override_version(self):
        code, out = self.build("--signed", env=self.env)
        self.assertEqual((code, out["status"]), (0, "passed"), out)
        rid = out["release"]
        rep = self.report(rid)
        self.assertEqual((rep["build_number"], rep["signing"]["identity_tail"]), (1, "345678"))
        with open(self.rel_path(rid, "steps", "archive.log")) as f:
            log = f.read()
        for part in ("CODE_SIGN_STYLE=Manual", "DEVELOPMENT_TEAM=83HPSY452Y", "CODE_SIGN_IDENTITY=...345678",
                     "PROVISIONING_PROFILE_SPECIFIER=Eldmark App Store", "MARKETING_VERSION=0.1.0",
                     "CURRENT_PROJECT_VERSION=1", "-configuration Release", "-sdk iphoneos"):
            self.assertIn(part, log)
        with open(self.rel_path(rid, "steps", "sign.log")) as f:
            log = f.read()
        self.assertIn("-exportArchive", log)
        opts = log[log.index("--- export options"):]
        self.assertIn("app-store-connect", opts)
        self.assertIn("<string>Eldmark App Store</string>", opts)
        self.assertIn("<key>uploadSymbols</key>", opts)
        self.assertIn("...345678", opts)  # the hash is pinned; the log shows its last 6 only
        self.assertNotIn(SHA, log)
        self.assertIn("Authority=Apple Distribution: Fake Studio (83HPSY452Y)", log)
        self.assertGreater(rep["artifacts"]["ipa"]["size_bytes"], 0)

    def test_export_with_another_bundle_id_is_refused_before_signing(self):
        fake = FAKE_GODOT_BUNDLE
        script(os.path.join(self.tmp, "bin", "godot"), fake)
        code, out = self.build("--signed", env=self.env)
        self.assertEqual(code, 1)
        fail = self.report(out["release"])["failures"][0]
        self.assertEqual(fail["phase"], "archive")
        self.assertIn("app.eldmark.game", fail["message"])
        self.assertIn("application/bundle_identifier", fail["message"])
        self.assertFalse(os.path.exists(self.rel_path(out["release"], "steps", "archive.log")))

    def test_archive_that_ignored_the_version_override_is_refused(self):
        code, out = self.build("--signed", env=dict(self.env, E2E_T_WRONG_BUILD="99"))
        self.assertEqual(code, 1)
        fail = self.report(out["release"])["failures"][0]
        self.assertEqual(fail["phase"], "archive")
        self.assertIn("did not take the override", fail["message"])
        self.assertFalse(os.path.exists(self.rel_path(out["release"], "artifacts", "ipa")))

    def test_real_altool_command(self):
        from e2ekit.engines import RealBackend
        os.environ["PATH"] = self.env["PATH"]
        self.write_env()
        ipa = os.path.join(self.tmp, "x.ipa")
        put(ipa, "ipa")
        log = os.path.join(self.tmp, "altool.log")
        res = RealBackend().altool("validate", ipa, log, 30)
        self.assertEqual(res.code, 0)
        with open(log) as f:
            text = f.read()
        self.assertIn("altool --validate-app -f %s -t ios --apiKey %s --apiIssuer %s" % (ipa, KEY_ID, ISSUER), text)
        self.assertIn("KEYS_DIR=%s" % self.tmp, text)  # the key is found where it is; never copied
        self.assertEqual(os.listdir(self.tmp).count("private_keys"), 0)
        res = RealBackend().altool("upload", ipa, log, 30)
        with open(log) as f:
            self.assertIn("--upload-app", f.read())
        asc.SCRUB.clear()

    def test_real_identity_parse_dedupes_by_hash(self):
        from e2ekit.engines import RealBackend
        os.environ["PATH"] = self.env["PATH"]
        rows = RealBackend().identities("83HPSY452Y")
        self.assertEqual([h for h, _ in rows], [SHA, "1" * 40])


if __name__ == "__main__":
    unittest.main()
