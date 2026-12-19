"""app.yml loading and limit clamping."""

import os
import re

import yaml

# (default, cap) in seconds / counts. Caps protect the one shared Mac: an
# app.yml can ask for less, never for more.
LIMITS = {
    "wait": (10, 30),
    "flow": (240, 600),
    "suite": (1500, 2700),
    "run": (5400, 7200),
    "sims": (2, 2),
    "retries": (1, 2),
}
MACHINE_SIMS = 3
QUARANTINE_AFTER = 3
RAM_FREE_GB = 3.0
DISK_FREE_GB = 12.0

# Release block (RELEASE-PLAN.md): (default, cap) seconds. upload and processing
# are used by `release` (upload and processing waits).
RELEASE_LIMITS = {"build": (2400, 3600), "upload": (1200, 3600), "processing": (1800, 7200)}
RELEASE_ENGINES = ("godot", "xcode")
RELEASE_COMMON = ("engine", "scheme", "bundle_id", "team_id", "gate", "limits",
                  "signing", "asc_app_id", "testflight")
RELEASE_KEYS = {
    "godot": RELEASE_COMMON + ("preset", "export_to", "version_from"),
    "xcode": RELEASE_COMMON + ("export_options", "build_number_offset"),
}
RELEASE_REQUIRED = {
    "godot": ("preset", "export_to", "scheme", "bundle_id", "team_id", "version_from"),
    "xcode": ("scheme", "bundle_id", "team_id"),
}
VERSION_FILES = ("export_presets.cfg",)
BUNDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*(\.[A-Za-z0-9-]+)+$")
SHA1_RE = re.compile(r"^[0-9A-Fa-f]{40}$")
ASC_APP_RE = re.compile(r"^\d{5,15}$")
TEAM_RE = re.compile(r"^[A-Z0-9]{10}$")
SCHEME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,99}$")
ENGINES = ("maestro", "xcuitest", "godot", "node")
KINDS = ("ios", "godot", "web")
NO_XCODE = ("godot", "node")  # engines that are plain subprocesses
# simctl privacy services an app.yml may grant; anything else is a typo.
PERMISSIONS = (
    "all", "calendar", "contacts-limited", "contacts", "location",
    "location-always", "photos-add", "photos", "media-library", "microphone",
    "motion", "reminders", "siri", "camera", "notifications",
)
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_]*(-[a-z0-9_]+)*$")


class ConfigError(Exception):
    pass


def parse_duration(value, what):
    """'90s' / '4m' / '1h' / bare seconds -> int seconds."""
    if isinstance(value, bool):
        raise ConfigError("%s: not a duration: %r" % (what, value))
    if isinstance(value, (int, float)):
        return int(value)
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*$", str(value))
    if not m:
        raise ConfigError("%s: not a duration: %r" % (what, value))
    return int(float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)])


def clamp_limits(raw):
    """Return (limits, hits). hits lists every value the caps cut down."""
    raw = raw or {}
    if not isinstance(raw, dict):
        raise ConfigError("limits: must be a mapping")
    unknown = set(raw) - set(LIMITS)
    if unknown:
        raise ConfigError("limits: unknown key(s) %s" % ", ".join(sorted(unknown)))
    limits, hits = {}, []
    for key, (default, cap) in LIMITS.items():
        if key not in raw:
            limits[key] = default
            continue
        if key in ("sims", "retries"):
            try:
                asked = int(raw[key])
            except (TypeError, ValueError):
                raise ConfigError("limits.%s: not a number: %r" % (key, raw[key]))
        else:
            asked = parse_duration(raw[key], "limits." + key)
        floor = 1 if key in ("sims", "flow", "suite", "run", "wait") else 0
        value = max(floor, min(asked, cap))
        if value != asked:
            hits.append({"limit": key, "asked": asked, "used": value, "cap": cap})
        limits[key] = value
    return limits, hits


def _release_str(rel, key, pattern=None):
    v = rel[key]
    if not isinstance(v, str) or not v.strip() or len(v) > 200 or any(ord(c) < 32 for c in v):
        raise ConfigError("release.%s: must be a non-empty string" % key)
    if pattern is not None and not pattern.match(v):
        raise ConfigError("release.%s: %r is not valid" % (key, v))
    return v


def _release_signing(raw):
    """signing: {identity: pin | <sha1>, profile: <name>}. None when absent."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("release.signing: must be a mapping")
    unknown = set(raw) - {"identity", "profile"}
    if unknown:
        raise ConfigError("release.signing: unknown key(s) %s" % ", ".join(sorted(map(str, unknown))))
    for key in ("identity", "profile"):
        if raw.get(key) in (None, ""):
            raise ConfigError("release.signing: missing %s" % key)
    ident = _release_str(raw, "identity")
    if ident != "pin" and not SHA1_RE.match(ident):
        raise ConfigError("release.signing.identity: 'pin' or a 40-character SHA-1 hash "
                          "(security find-identity -v -p codesigning)")
    return {"identity": ident if ident == "pin" else ident.upper(),
            "profile": _release_str(raw, "profile")}


def _release_asc_app(raw):
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (str, int)) or not ASC_APP_RE.match(str(raw)):
        raise ConfigError("release.asc_app_id: the App Store Connect app id, digits only")
    return str(raw)


def _release_testflight(raw):
    """testflight: {groups: all | [names], uses_encryption: false}. None when absent."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("release.testflight: must be a mapping")
    unknown = set(raw) - {"groups", "uses_encryption"}
    if unknown:
        raise ConfigError("release.testflight: unknown key(s) %s" % ", ".join(sorted(map(str, unknown))))
    for key in ("groups", "uses_encryption"):
        if raw.get(key) is None:
            raise ConfigError("release.testflight: missing %s" % key)
    groups = raw["groups"]
    if groups != "all":
        if (not isinstance(groups, list) or not groups
                or not all(isinstance(g, str) and g.strip() and len(g) <= 100 for g in groups)):
            raise ConfigError("release.testflight.groups: 'all' or a list of group names")
        groups = list(dict.fromkeys(groups))
    if not isinstance(raw["uses_encryption"], bool):
        raise ConfigError("release.testflight.uses_encryption: true or false")
    return {"groups": groups, "uses_encryption": raw["uses_encryption"]}


def validate_release(raw, suites, kind, hits):
    """The optional `release:` block. Unknown keys are refused, not ignored."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("release: must be a mapping")
    engine = raw.get("engine")
    if engine not in RELEASE_ENGINES:
        raise ConfigError("release.engine: must be one of %s" % ", ".join(RELEASE_ENGINES))
    unknown = set(raw) - set(RELEASE_KEYS[engine])
    if unknown:
        raise ConfigError("release: unknown key(s) %s for engine %s" % (", ".join(sorted(map(str, unknown))), engine))
    for key in RELEASE_REQUIRED[engine]:
        if raw.get(key) in (None, ""):
            raise ConfigError("release: missing %s" % key)
    if engine == "godot" and kind != "godot":
        raise ConfigError("release: engine godot needs kind godot")
    rel = {"engine": engine}
    rel["scheme"] = _release_str(raw, "scheme", SCHEME_RE)
    rel["bundle_id"] = _release_str(raw, "bundle_id", BUNDLE_RE)
    rel["team_id"] = _release_str(raw, "team_id", TEAM_RE)
    gate = raw.get("gate", [])
    if not isinstance(gate, list) or not all(isinstance(g, str) for g in gate):
        raise ConfigError("release.gate: must be a list of suite names")
    missing = [g for g in gate if g not in suites]
    if missing:
        raise ConfigError("release.gate: unknown suite(s) %s (have: %s)" % (", ".join(missing), ", ".join(suites)))
    rel["gate"] = list(dict.fromkeys(gate))
    if engine == "godot":
        rel["preset"] = _release_str(raw, "preset")
        export_to = _release_str(raw, "export_to")
        parts = export_to.split("/")
        if (export_to.startswith("/") or any(p in ("", ".", "..") for p in parts)
                or not export_to.endswith(".xcodeproj") or "\\" in export_to):
            raise ConfigError("release.export_to: a relative path ending in .xcodeproj, no '..' "
                              "(it lives under the engine's build folder, never in the app repo)")
        rel["export_to"] = export_to
        if raw["version_from"] not in VERSION_FILES:
            raise ConfigError("release.version_from: must be one of %s" % ", ".join(VERSION_FILES))
        rel["version_from"] = raw["version_from"]
    else:
        opts = raw.get("export_options")
        rel["export_options"] = _release_str(raw, "export_options") if opts is not None else None
        off = raw.get("build_number_offset", 0)
        if isinstance(off, bool) or not isinstance(off, int) or off < 0:
            raise ConfigError("release.build_number_offset: must be a whole number, 0 or more")
        rel["build_number_offset"] = off
    rel["signing"] = _release_signing(raw.get("signing"))
    rel["asc_app_id"] = _release_asc_app(raw.get("asc_app_id"))
    rel["testflight"] = _release_testflight(raw.get("testflight"))
    lraw = raw.get("limits") or {}
    if not isinstance(lraw, dict):
        raise ConfigError("release.limits: must be a mapping")
    bad = set(lraw) - set(RELEASE_LIMITS)
    if bad:
        raise ConfigError("release.limits: unknown key(s) %s" % ", ".join(sorted(map(str, bad))))
    rel["limits"] = {}
    for key, (default, cap) in RELEASE_LIMITS.items():
        asked = parse_duration(lraw[key], "release.limits." + key) if key in lraw else default
        used = max(1, min(asked, cap))
        if used != asked:
            hits.append({"limit": "release." + key, "asked": asked, "used": used, "cap": cap})
        rel["limits"][key] = used
    return rel


def _str_list(value, what):
    if not isinstance(value, list) or not all(isinstance(v, (str, int, float)) for v in value):
        raise ConfigError("%s: must be a list of strings" % what)
    return [str(v) for v in value]


def _xcuitest_tests(value, suite):
    """Each entry is one flow: "Target/Class[/method]", or a named group
    {name, only: [...]} run in one xcodebuild, so a long class can be split
    into halves that run on two simulators at once."""
    if not isinstance(value, list):
        raise ConfigError("suite %s tests: must be a list" % suite)
    out = []
    for t in value:
        if isinstance(t, str):
            out.append({"name": t.split("/")[-1], "only": [t]})
        elif isinstance(t, dict) and t.get("name") and t.get("only"):
            name = str(t["name"])
            if not NAME_RE.match(name):
                raise ConfigError("suite %s tests: group name %r must be lowercase" % (suite, name))
            out.append({"name": name, "only": _str_list(t["only"], "suite %s %s" % (suite, name))})
        else:
            raise ConfigError("suite %s tests: each entry is a string or {name, only}" % suite)
    return out


def validate_app(data, repo):
    if not isinstance(data, dict):
        raise ConfigError("app.yml: must be a mapping")
    for key in ("project", "suites"):
        if not data.get(key):
            raise ConfigError("app.yml: missing %s" % key)
    project = str(data["project"])
    if not NAME_RE.match(project):
        raise ConfigError("app.yml: project must be lowercase letters, digits, - or _")
    if not isinstance(data["suites"], dict):
        raise ConfigError("app.yml: suites must be a mapping")
    kind = str(data.get("kind") or "")
    if kind and kind not in KINDS:
        raise ConfigError("app.yml: kind must be one of %s" % ", ".join(KINDS))
    # Xcode, a bundle id and a simulator are needed only when some suite is not a
    # godot or node suite. A project of godot (or node) suites alone has none of them.
    engines = {s.get("engine") for s in data["suites"].values() if isinstance(s, dict)}
    needs_xcode = bool(engines - set(NO_XCODE))
    if kind == "godot" and engines - {"godot"}:
        raise ConfigError("app.yml: kind godot takes only suites with engine: godot")
    if kind == "web" and engines - {"node"}:
        raise ConfigError("app.yml: kind web takes only suites with engine: node")
    if "node" in engines and engines - {"node"}:
        raise ConfigError("app.yml: node suites cannot be mixed with other engines")
    kind = kind or ("ios" if needs_xcode else "web" if "node" in engines else "godot")
    device = None
    if needs_xcode:
        for key in ("scheme", "bundle_id", "device"):
            if not data.get(key):
                raise ConfigError("app.yml: missing %s" % key)
        if bool(data.get("xcodeproj")) == bool(data.get("workspace")):
            raise ConfigError("app.yml: set exactly one of xcodeproj / workspace")
        device = str(data["device"])
        if not device.startswith("iPhone"):
            raise ConfigError("app.yml: device must be an iPhone, got %r" % device)

    seams = data.get("seams") or {}
    if not isinstance(seams, dict):
        raise ConfigError("app.yml: seams must be a mapping")
    seams = {str(k): _str_list(v, "seams." + str(k)) for k, v in seams.items()}

    perms = _str_list(data.get("permissions") or [], "permissions")
    bad = [p for p in perms if p not in PERMISSIONS]
    if bad:
        raise ConfigError("app.yml: unknown permission(s) %s" % ", ".join(bad))

    limits, hits = clamp_limits(data.get("limits"))

    suites = {}
    for name, s in data["suites"].items():
        name = str(name)
        if not NAME_RE.match(name):
            raise ConfigError("suite %r: bad name" % name)
        if not isinstance(s, dict) or s.get("engine") not in ENGINES:
            raise ConfigError("suite %s: engine must be one of %s" % (name, ", ".join(ENGINES)))
        suite = {"engine": s["engine"]}
        if s["engine"] == "maestro":
            if not s.get("flows"):
                raise ConfigError("suite %s: maestro needs flows: <dir>" % name)
            suite["flows"] = str(s["flows"])
        elif s["engine"] == "godot":
            if bool(s.get("script")) == bool(s.get("flows")):
                raise ConfigError("suite %s: godot needs exactly one of script: <file.gd> "
                                  "or flows: <dir of .tscn scenes>" % name)
            suite["script" if s.get("script") else "flows"] = str(s.get("script") or s["flows"])
        elif s["engine"] == "node":
            if bool(s.get("script")) == bool(s.get("flows")):
                raise ConfigError("suite %s: node needs exactly one of script: <file> "
                                  "or flows: <dir of .mjs files>" % name)
            suite["script" if s.get("script") else "flows"] = str(s.get("script") or s["flows"])
        else:
            suite["tests"] = _xcuitest_tests(s.get("tests") or [], name)
            if not suite["tests"]:
                raise ConfigError("suite %s: xcuitest needs tests: [Target/Class]" % name)
        budget = parse_duration(s.get("budget", limits["suite"]), "suite %s budget" % name)
        if budget > limits["suite"]:
            hits.append({"limit": "suite:" + name, "asked": budget,
                         "used": limits["suite"], "cap": limits["suite"]})
            budget = limits["suite"]
        suite["budget"] = max(1, budget)
        suites[name] = suite

    if kind == "web" and data.get("release") is not None:
        raise ConfigError("release: not supported for kind web")
    release = validate_release(data.get("release"), suites, kind, hits)

    return {
        "project": project,
        "repo": os.path.abspath(repo),
        "kind": kind,
        "needs_xcode": needs_xcode,
        "xcodeproj": data.get("xcodeproj"),
        "workspace": data.get("workspace"),
        "scheme": str(data["scheme"]) if needs_xcode else None,
        "bundle_id": str(data["bundle_id"]) if needs_xcode else None,
        "device": device,
        "runtime": str(data.get("runtime") or "latest"),
        "seams": seams,
        "permissions": perms,
        "suites": suites,
        "limits": limits,
        "limit_hits": hits,
        "release": release,
    }


def load_app(repo):
    path = os.path.join(repo, "e2e", "app.yml")
    if not os.path.isfile(path):
        raise ConfigError("no e2e/app.yml in %s" % repo)
    with open(path) as f:
        try:
            data = yaml.safe_load(f)
        except yaml.YAMLError as e:
            raise ConfigError("app.yml: %s" % e)
    return validate_app(data, repo)


def pick_suites(app, requested):
    """Fixed choices only: every requested suite must exist in app.yml."""
    names = [s.strip() for s in (requested or "").split(",") if s.strip()]
    if not names:
        raise ConfigError("--suite is required (one of: %s)" % ", ".join(app["suites"]))
    unknown = [n for n in names if n not in app["suites"]]
    if unknown:
        raise ConfigError("unknown suite(s) %s for %s (have: %s)" % (
            ", ".join(unknown), app["project"], ", ".join(app["suites"])))
    seen = []
    for n in names:
        if n not in seen:
            seen.append(n)
    return seen


def list_flows(app, suite_name):
    """Flow descriptors for one suite, in a stable order."""
    suite = app["suites"][suite_name]
    flows = []
    if suite["engine"] == "maestro":
        root = os.path.join(app["repo"], suite["flows"])
        if not os.path.isdir(root):
            raise ConfigError("suite %s: no flows dir %s" % (suite_name, root))
        for fn in sorted(os.listdir(root)):
            stem, ext = os.path.splitext(fn)
            # config.yaml is Maestro's workspace config, not a flow.
            if ext not in (".yaml", ".yml") or stem == "config":
                continue
            flows.append({"id": "%s/%s" % (suite_name, stem), "suite": suite_name,
                          "engine": "maestro", "path": os.path.join(root, fn)})
    elif suite["engine"] == "godot":
        if "script" in suite:
            stem = os.path.splitext(os.path.basename(suite["script"]))[0]
            if not os.path.isfile(os.path.join(app["repo"], suite["script"])):
                raise ConfigError("suite %s: no script %s" % (suite_name, suite["script"]))
            flows.append({"id": "%s/%s" % (suite_name, stem), "suite": suite_name,
                          "engine": "godot", "script": suite["script"]})
        else:
            root = os.path.join(app["repo"], suite["flows"])
            if not os.path.isdir(root):
                raise ConfigError("suite %s: no flows dir %s" % (suite_name, root))
            for fn in sorted(os.listdir(root)):
                stem, ext = os.path.splitext(fn)
                if ext != ".tscn":
                    continue
                if not re.match(r"^[A-Za-z0-9_.-]+$", stem):
                    raise ConfigError("suite %s: scene name %r: use letters, digits, _ . -" % (suite_name, fn))
                flows.append({"id": "%s/%s" % (suite_name, stem), "suite": suite_name,
                              "engine": "godot",
                              "scene": "res://%s/%s" % (suite["flows"].strip("/"), fn)})
    elif suite["engine"] == "node":
        if "script" in suite:
            stem = os.path.splitext(os.path.basename(suite["script"]))[0]
            if not os.path.isfile(os.path.join(app["repo"], suite["script"])):
                raise ConfigError("suite %s: no script %s" % (suite_name, suite["script"]))
            flows.append({"id": "%s/%s" % (suite_name, stem), "suite": suite_name,
                          "engine": "node", "script": suite["script"]})
        else:
            root = os.path.join(app["repo"], suite["flows"])
            if not os.path.isdir(root):
                raise ConfigError("suite %s: no flows dir %s" % (suite_name, root))
            for fn in sorted(os.listdir(root)):
                stem, ext = os.path.splitext(fn)
                if ext != ".mjs":
                    continue
                if not re.match(r"^[A-Za-z0-9_.-]+$", stem):
                    raise ConfigError("suite %s: flow name %r: use letters, digits, _ . -" % (suite_name, fn))
                flows.append({"id": "%s/%s" % (suite_name, stem), "suite": suite_name,
                              "engine": "node",
                              "script": "%s/%s" % (suite["flows"].strip("/"), fn)})
    else:
        for t in suite["tests"]:
            flows.append({"id": "%s/%s" % (suite_name, t["name"]), "suite": suite_name,
                          "engine": "xcuitest", "tests": t["only"]})
    if not flows:
        raise ConfigError("suite %s: no flows" % suite_name)
    return flows
