# e2e: engine ↔ console contract

The e2e module has two halves that meet only on disk and through the CLI:

- **engine** (`e2e/e2ekit/`, CLI `bin/e2e`): builds apps, drives simulators,
  runs Maestro / XCUITest, writes run folders.
- **console** (`e2e/console/`): a web UI on 127.0.0.1:4020 that *reads* run
  folders and *starts/stops* runs only by invoking the CLI.

Neither imports the other. Anything the console shows comes from files below;
anything it changes goes through `bin/e2e`.

Python: macOS system `/usr/bin/python3` (3.9). Stdlib only, except PyYAML,
which `bin/e2e` installs once into a private venv
(`~/.local/share/e2e/venv`, `pyyaml==6.0.2`) and re-execs into. The console
uses the same venv. No other dependencies.

## Runs root

`$E2E_HOME` (default `~/e2e-runs`):

```
~/e2e-runs/
  projects.json              registry: [{"name","path","added"}]   (admin: e2e add)
  engine/
    build.lock               fcntl lock: the one build slot
    signing.lock             fcntl lock: one signing/upload at a time, all projects
    fake-apple.json          dry runs only: the fake Apple's state and call log
    sim-1.lock … sim-N.lock  fcntl locks: the simulator pool (N = machine cap 3)
    project-<name>.lock      fcntl lock: one active run per project
    golden.json              {"<device>|<runtime>": "<udid>"} golden sims
  build/<project>/           DerivedData for that project (kept between runs);
                             release-export/ = Godot's Xcode project of the last build
  <project>/
    history.ndjson           append-only: one line per finished run
                             {"run","finished","status","counts","sha256"}
    triage.ndjson            append-only: {"ts","run","flow","mark","by","note"}
                             mark ∈ fix | not-a-bug | flaky
    quarantine.json          {"<flow>": {"flaky_runs": n, "since": ts}}
    bugs.ndjson              append-only: one line per bug-card event ("Bug board")
    releases.ndjson          append-only: one line per finished build (see "Builds")
    build_number             last build number handed out (`release` writes it when it uploads)
    releases/<project>-rel-<n>/  one build; see "Builds"
    runs/<run-id>/           run-id = "<project>-<n>", n increments
      request.json           written by `e2e run` before anything else
      state.json             rewritten atomically (tmp + rename) as it goes
      events.ndjson          append-only event stream
      live/sim-<k>.png       latest screenshot per sim, ~1 fps, deleted at end
      flows/<flow-id>/       per-flow artifacts: junit.xml, maestro/, xcresult,
                             video.mp4, log.txt, screenshot.png
      report.json            written ONCE at the end; then the whole run folder
                             is chmod -R a-w (dirs 0555, files 0444)
```

### request.json
```json
{"run":"camipack-14","project":"camipack","suites":["trips","budget"],
 "mode":"scripted","requested_by":"console|cli|claude","requested_at":"ISO",
 "commit":"79907d9","branch":"main","dry_run":false,
 "flows":null,"from":null}
```
`flows` is the list of flow ids of a `--flow` run (null = whole suites);
`from` is the folder of a `--from` run (null = the registered folder).
`commit` and `branch` are read from the folder the run was built from.

### state.json
```json
{"run":"camipack-14","project":"camipack","status":"queued|building|running|finishing|passed|failed|stopped|error",
 "phase":"waiting for build slot","started":"ISO","updated":"ISO","finished":null,
 "estimate_s":1140,"elapsed_s":702,
 "sims":[{"slot":1,"udid":"…","name":"e2e-camipack-14-1","flow":"budget/04-split-edit","since":"ISO"}],
 "counts":{"total":19,"passed":11,"failed":1,"flaky":1,"skipped":0,"running":2,"pending":4},
 "flows":[{"id":"trips/01-create-trip","suite":"trips","engine":"maestro",
           "status":"pending|running|passed|failed|flaky|skipped|timeout|crashed",
           "attempts":1,"duration_s":38,"error":null,"quarantined":false}],
 "pid":12345}
```

### events.ndjson (one JSON per line)
`{"ts","type","run",…}` with type ∈ `queued, build_start, build_end, sim_up,
sim_down, flow_start, flow_end, step, log, limit_hit, stop_requested, done`.
`step` carries `{"sim":k,"text":"tap id=budget.split.amount"}` for the live log.

### report.json
state.json's final shape plus:
```json
{"failures":[{"flow":"budget/03-huge-amount","kind":"failed|timeout|crashed",
  "message":"…","screenshot":"flows/…/screenshot.png","video":"flows/…/video.mp4",
  "log_excerpt":"last 40 lines","crash":"…or null","repro":["step 1","step 2"]}],
 "limits":{"flow_s":240,"suite_s":1500,"run_s":5400,"sims":2,"retries":1},
 "machine":{"ram_free_gb":5.1,"disk_free_gb":31.0}}
```
`history.ndjson` stores `sha256(report.json)`; `e2e verify` and the console
flag a report whose hash no longer matches as **tampered**.

## app.yml (in each app repo: `e2e/app.yml`)

```yaml
project: camipack
xcodeproj: Camipack.xcodeproj      # or workspace:
scheme: Camipack                   # Debug, build-for-testing
bundle_id: com.muzaparoff.camipack
device: iPhone 17e                 # iPhone only
runtime: latest                    # or "iOS 27.0"
seams:                             # shared seam names -> this app's launch args
  reset: [-e2e.reset]
  pro:   [-proUnlocked]
  seed:  [-seedTrip, "{name}"]
  open:  [-openURL, "{url}"]
permissions: [photos, location, notifications]   # simctl privacy grant
suites:
  smoke:   {engine: maestro,  flows: e2e/flows/smoke,  budget: 5m}
  trips:   {engine: maestro,  flows: e2e/flows/trips,  budget: 12m}
  paywall: {engine: xcuitest, tests: [CamipackUITests/PaywallTests], budget: 8m}
limits: {sims: 2, flow: 4m, suite: 25m, run: 90m, retries: 1}
```
### Godot projects

A project whose suites all use `engine: godot` needs none of `xcodeproj`,
`workspace`, `scheme`, `bundle_id`, `device` (they are required as before as
soon as one suite is maestro or xcuitest). `kind: godot` is optional and, when
set, refuses non-godot suites.
```yaml
project: eldmark
kind: godot
suites:
  unit: {engine: godot, script: tests/unit/run_all.gd, budget: 2m}  # one flow: unit/run_all
  play: {engine: godot, flows: tests/e2e, budget: 30m}              # one flow per *.tscn: play/<name>
```
A godot suite has exactly one of `script:` (run as `godot --headless --path
<repo> -s <script>`) or `flows:` (each `*.tscn` in the folder is a flow, run
as `godot --headless --path <repo> --fixed-fps 60 res://<dir>/<name>.tscn`).
A flow passes when the process exits 0, fails on any other code, and times
out at the flow limit; the process group is killed on timeout or stop. Per
flow: `log.txt` (stdout+stderr), failure message = last three non-empty
lines. Retries and flow/suite limits apply as for other engines. A run of
godot suites only takes no build lock and no simulator slot and runs flows one
at a time; its state has `sims: []`. `--flow`, `--from` and `--dry-run`
(outcomes by name, as below) work as usual. In a mixed project godot flows go
through the same scheduler, on a simulator worker, without video.

### Node (web) projects

A project whose suites all use `engine: node` (a web app, e.g. SvelteKit +
Workers) needs none of the Xcode fields either; it is `kind: web` (inferred
when unset). Node suites cannot be mixed with other engines, and a web
project takes no `release:` block.
```yaml
project: ochlus
kind: web
suites:
  unit: {engine: node, script: e2e/unit.mjs, budget: 5m}   # one flow: unit/unit
  web:  {engine: node, flows: e2e/flows, budget: 20m}       # one flow per *.mjs: web/<name>
```
`script:` runs as `node <script>`, `flows:` runs each `<dir>/<name>.mjs` as
`node <dir>/<name>.mjs` (names: letters, digits, `_ . -`); cwd is the repo
(or the `--from` folder). Node comes from PATH, else `/opt/homebrew/bin/node`;
the child's PATH always includes `/opt/homebrew/bin` so `npx`/`npm` work
under launchd. The child also gets `E2E_RUN_ID`, `E2E_FLOW` (flow id) and
`E2E_OUT` (the flow's output folder); a `screenshot.png` the flow writes there
is the failure screenshot in the report. Pass/fail/timeout, `log.txt`, the
failure message, retries, limits, no build lock / no simulator, one flow at a
time and `--dry-run` all work as for godot projects.

Maestro flows get seams as env: `-e SEAM_RESET="-e2e.reset"` etc., and
`APP_ID=<bundle_id>`.

### Release block (optional)

`release:` in app.yml enables `e2e build`. Unknown keys are refused. A project
without it behaves exactly as before. Plan and later slices: `RELEASE-PLAN.md`.
```yaml
release:
  engine: godot             # godot | xcode (xcode: shape only; a build is refused "not built yet")
  preset: iOS               # godot: preset name in export_presets.cfg
  export_to: Eldmark.xcodeproj  # godot: relative, ends .xcodeproj, lives under build/<project>/release-export/
  scheme: Eldmark
  bundle_id: com.muzaparoff.eldmark
  team_id: 83HPSY452Y
  version_from: export_presets.cfg   # godot: application/short_version of the preset
  gate: [unit]              # existing suites, run on this commit first (default: none)
  limits: {build: 40m, upload: 20m, processing: 30m}   # per phase; defaults, caps 60m/60m/2h
  # needed by `build --signed` and `release` (checked when they start, not at `build`):
  signing: {identity: pin, profile: "Eldmark App Store"}   # pin | "<40-char SHA-1>"; profile name
  asc_app_id: "6834724255"            # App Store Connect app id (digits)
  testflight: {groups: all, uses_encryption: false}   # all | [group names]; compliance answer
```
`engine: godot` needs `kind: godot`. xcode takes `export_options` and
`build_number_offset` instead of the godot-only keys. `limits.build` bounds
export, archive and sign; `upload` bounds each altool run; `processing` bounds
the wait for Apple. `signing.identity: pin` takes the one valid "Apple
Distribution … (<team_id>)" identity in the keychain and refuses when there
are several (pin one by hash instead); the hash is passed to both xcodebuild
calls and is never written anywhere (reports show its last 6 characters).
`build --signed` needs `signing`; `release` needs `signing`, `asc_app_id` and
`testflight`; `attach` needs the last two. A missing key is named and nothing
starts.

## Builds (`e2e build`)

`e2e build <project> [--from <folder>] [--by …] [--dry-run] [--detach]` makes
one build: **gate** (the `gate` suites as an ordinary test run on this commit,
inside the build's project lock; it appears in `history.ndjson`; skipped when
the list is empty), **export** (`godot --headless --path <repo> --export-release
<preset> <export root>/<export_to>`), **archive** (`xcodebuild … -configuration
Release -sdk iphoneos -destination generic/platform=iOS -archivePath … 
CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO archive`). Export and archive
hold `build.lock`; the whole build holds `project-<name>.lock`. Each of export
and archive is killed (process group) at `limits.build`. No signing, no upload,
no App Store Connect: the report says `"signed": false`. Disk free ≥ 5 GB.
`--signed` goes on to a signed archive, an .ipa and a local signature check
(next section); it never uploads.
`--dry-run` uses the fake backend (`E2E_FAKE_BUILD_FAIL=<phase>` /
`E2E_FAKE_BUILD_SLOW=<phase>` force a failure or a hang). Export goes under
`build/<project>/release-export/`, never into the app repo.

```
<project>/releases/<project>-rel-<n>/
  request.json   {"release","project","type":"build","version","commit","branch","dirty",
                  "requested_by","requested_at","dry_run","from","gate","no_upload":true}
  state.json     {"release","status","phase","steps":[…],"pid",…}   status as for runs
  events.ndjson  queued, phase_start/phase_end{phase,status,duration_s}, gate_run, limit_hit, done
  steps/<phase>.log   export, archive (full output)
  artifacts/<Scheme>.xcarchive   kept only for the latest passed build (earlier ones are
                  removed; a dry build never removes a real archive)
  report.json    written once, then the folder is read-only (executable bits kept)
```
`report.json`: `release, project, type, status (passed|failed|stopped|error),
phase, commit, branch, dirty, version, build_number (null: unsigned builds spend
none), build_number_last, signed (false), dry_run, requested_by, started,
finished, gate {suites,run,status}|null, steps [{phase,status,duration_s,log}],
failures [{phase,kind: failed|timeout,message,log_tail (last 40 lines)}],
artifacts {archive {path,size_bytes,app}}, limits`. A failing phase stops the
build; later phases do not run. The marketing version is read from
`application/short_version` of the preset (format `1.2.3`) before anything is
taken; `build_number` file is created as `0` and only read.
`releases.ndjson` line: `{"release","finished","status","version","build":null,
"commit","sha256"}`; `e2e verify` checks it (`{"release","status","project"}`).
For `release` and signed builds `build` carries the build number.

## Signed builds, releases, attach

Secrets: `~/.config/e2e/release.env` (mode 600; `$E2E_RELEASE_ENV` overrides
the path) holds `ASC_ISSUER_ID`, `ASC_KEY_ID`, `ASC_KEY_PATH` (a .p8, mode
600 too). `e2ekit/asc.py` refuses to run when either file is looser than
600, a value is missing or the key file is absent; errors name files and keys,
never values. Key id and issuer id go through a scrubber before anything is
written to a step log, event, state, report or `engine.log`. The .p8 is read
by `openssl` only and never copied; altool is pointed at the key's own folder
through `API_PRIVATE_KEYS_DIR` (the key file must be named `AuthKey_<id>.p8`
for that, else altool's usual folders apply).

`e2e build <project> --signed`: phases gate, export, **archive** (signed:
`CODE_SIGN_STYLE=Manual DEVELOPMENT_TEAM=… CODE_SIGN_IDENTITY=<sha1>
PROVISIONING_PROFILE_SPECIFIER=<profile> MARKETING_VERSION=<v>
CURRENT_PROJECT_VERSION=<n>`), **sign** (`-exportArchive`, method
app-store-connect, hash pinned in the export options; then `codesign -dv
--verbose=2` must show the bundle id, `Authority=Apple Distribution` and the
team). The exported project is patched in its Info.plist files (only where
the version is a literal, under the engine's build folder, never the app
repo) and the archive's own Info.plist must then carry the chosen version and
number, else the archive phase fails. Agents may run it. Apple contact:
read-only GET of the app's builds for the number (a `ReadOnly` client refuses
any other method); with no settings file the counter alone decides. No upload,
no counter spent.

**Build number** = max(App Store Connect's highest `version` for the app, the
`build_number` file) + 1.

`e2e release <project> [--version X.Y.Z] [--no-upload] [--via chat|console]
[--from …] [--dry-run] [--detach] --by owner` (**owner only**; any other `--by`
is refused before anything happens; the library refuses too). Phases: gate,
export, archive, sign, **validate** (`xcrun altool --validate-app`), **upload**
(`--upload-app`), **processing** (poll until the build leaves PROCESSING; it
is absent from the list for the first minutes), **compliance** (PATCH
`usesNonExemptEncryption` from `testflight.uses_encryption` when it is null),
**attach** (GET the app's beta groups; those named in `testflight.groups`, or
all: an internal group with `hasAccessToAllBuilds` is counted attached with no
call; others get POST `/v1/betaGroups/<id>/relationships/builds`; 409, or 422
on an internal group, counts as already attached; any other status fails).
`passed` only when the build is VALID, compliance is answered, internal
testers' `internalBuildState` is READY_FOR_BETA_TESTING or IN_BETA_TESTING (when an
internal group is targeted) and every group that needed a call lists the build. `--no-upload`
stops after validate and ends `passed` with `"uploaded": false`; it spends no
number. Each finished phase is in `state.json` (`done`, `progress`) before the
next starts.

altool verdict rule: the closing line decides. "UPLOAD|VERIFY SUCCEEDED with
no errors" is success even with ERROR lines before it (kept in the log, noted
in the step); "… FAILED" is failure even at exit 0; a verdict with a nonzero
exit fails; no verdict: for upload, ask App Store Connect whether the build
number exists (then pass, noted), else fail with the ERROR lines. A transient
sign (timeout, 5xx, connection lost) retries the phase twice (backoff 10 s,
30 s); network errors and Apple 5xx on API calls likewise. Signing and export
errors never retry. Before every upload attempt the engine asks Apple whether
that build number exists and skips the upload when it does.

`e2e release <project> --resume <release-id> --by owner`: opens a **new**
record (`resumed_from`) that carries the old one's version, build number,
archive and .ipa paths and its `done` list, and runs the phases after it.
Only the latest release of a project, not `passed`, resumes; `--version` and
`--no-upload` are refused (the old ones stay). The old record and the append-only history are untouched.

`e2e attach <project> --build N --by owner [--via …]`: repair path: processing
(wait VALID), compliance, attach for that build number.

Locks: `signing.lock` (all projects) is taken before `build.lock` and held
through upload (released after sign for `build --signed`, after validate for
`--no-upload`); `project-<name>.lock` throughout. `attach` takes the project
lock only. Stop ends altool or the polling and removes the temp export options.

Release extra files and keys: `request.json` adds `signed`, `via`,
`version_override`, `resumed_from`; `state.json`/`report.json` add `done`,
`progress`, `signing {identity_tail, profile}`, `codesign` lines, `uploaded`,
`asc {app_id, build_id, processing_state, compliance, internal_state,
groups}`, `artifacts.ipa {path,size_bytes,sha256}`; `type` is `build`
(also for `--signed`), `release` or `attach`; failure `kind` adds `signing`,
`rejected`, `network`, `apple`, `config`. Steps: `steps/<phase>.log` for each,
`artifacts/ipa/<Scheme>.ipa`. Retention as for archives.

Dry runs use `e2ekit/apple_fake.py`: state and a call log in
`$E2E_FAKE_APPLE` (default `<home>/engine/fake-apple.json`); it never leaves
the machine. `E2E_ASC_POLL_S`, `E2E_RETRY_BACKOFF_S` shorten the waits.

## Limits

Defaults, and hard caps the app.yml can't exceed (engine clamps, logs
`limit_hit` when clamping):

| limit | default | cap |
|---|---|---|
| element wait (flows' own) | 10 s | 30 s |
| flow | 4 min | 10 min |
| suite | 25 min | 45 min |
| run | 90 min | 120 min |
| sims per project | 2 | 2 |
| sims machine-wide | 3 | 3 |
| builds at once | 1 | 1 |
| retries | 1 | 2 |
| quarantine after flaky runs | 3 | — |
| RAM free to boot a new sim | 3 GB | — |
| disk free to start a run | 12 GB | — |

## CLI (`bin/e2e`)

All commands accept `--json` for machine output. Exit 0 = ok.

| command | role | does |
|---|---|---|
| `e2e projects` | any | list projects with suites + last run |
| `e2e add <repo-path>` | admin | register a repo that has `e2e/app.yml`. One project name per repository: a second name for the same repo, or for a worktree of it, is refused |
| `e2e plan <project> --suite a,b` | any | estimate (s), sims, needs build?; runs nothing |
| `e2e run <project> --suite a,b [--mode scripted] [--by console\|cli\|claude] [--dry-run] [--detach]` | operator | create run, queue, build, test, report. `--detach` prints run-id and runs in background (new session, own process group) |
| `e2e run <project> --flow <suite>/<flow>[,…] [--from <folder>] …` | operator | `--flow` runs only the named flows (ids as in state.json; `--suite` not needed). `--from` builds from another checkout of the same repository (the registered folder or a worktree of it; anything else is refused): same project, same history |
| `e2e build <project> [--signed] [--from <folder>] [--by …] [--dry-run] [--detach]` | operator | build of a project with a `release:` block ("Builds"); `--signed` adds signed archive + .ipa + signature check. Never uploads. Agents may run both |
| `e2e release <project> [--version X.Y.Z] [--no-upload] [--resume <id>] --by owner [--via chat\|console]` | **owner only** | gate, build, sign, validate, upload, wait, compliance, attach ("Signed builds, releases, attach"). Writes to Apple |
| `e2e attach <project> --build N --by owner [--via …]` | **owner only** | repair: wait VALID, compliance, attach |
| `e2e builds <project>` / `e2e build-report <release-id>` | any | list builds (newest first) / print one report |
| `e2e stop <run-id>` / `e2e stop --all` | operator | SIGTERM the run's process group; run cleans up and ends `stopped`. Also takes a build id (`<project>-rel-<n>`) |
| `e2e status [<run-id>]` | any | machine gauges + active runs; unfinished builds in a `builds` key (only when there are some) |
| `e2e report <run-id>` | any | print report summary |
| `e2e verify [<project>]` | any | recheck report hashes |
| `e2e triage <run-id> <flow> --mark fix\|not-a-bug\|flaky --by <who> [--note …]` | operator | append one line to `triage.ndjson` |
| `e2e watch <run-id> [--quiet]` | any | follow a run: prints its events as they are written and ends when the run ends. With `--json` each line is the raw event, then one last line `{"type":"report","run","status","counts","failures":[{"flow","kind","message"}]}`. `--quiet` prints only `flow_end` that did not pass, `limit_hit`, and the last line |
| `e2e brief [<project>] [--line]` | any | one screen: active runs, last result per suite, last real build (one line; `last_build` in JSON, only when one exists), bug cards that need the owner, design freeze. `--line` = one line for a status line |
| `e2e bug …` | see "Bug board" | the only writer of `bugs.ndjson` |
| `e2e clean` | admin | delete orphan `e2e-*` sims, stale live/ dirs, stale locks |
| `e2e prune <project> --keep N` | admin | the only command that deletes history |

`e2e status --json`:
```json
{"machine":{"ram_free_gb":5.6,"ram_total_gb":17.2,"disk_free_gb":41.7,
            "build_busy":false,"sims_busy":[1,2],"sims_cap":3},
 "runs":[<state.json of each unfinished run, plus "alive": true|false>]}
```

`--dry-run` uses the fake backend: no xcodebuild, no simctl, no Maestro;
flows pass/fail/flake deterministically from their names (`*fail*` fails,
`*flaky*` passes on retry, `*slow*` takes 3 s; a Maestro flow file with the
line `# dry-run: fail` fails until the line is removed), live screenshots are
generated placeholder PNGs. The console is developed and tested against it.

## Bug board

A bug is a card with a life of its own, not a row in one run. `bugs.ndjson`
is append-only; a card is the fold of its lines, so history is free and
nothing is ever rewritten. Only `e2e bug` writes the file (under
`engine/bugs-<project>.lock`), and everybody else, the console included,
reads cards through `e2e bug list | show --json`, so the fold and the rules
exist once.

Every line: `{"ts","bug":"B-12","type","by",…}`; `via` (optional) says how
the owner's word arrived: `chat | console | phone`. `by` is a short name:
`owner`, `lead`, `reproducer`, `fixer-1`, `reviewer`, `engine`, `console`.

| type | written by | fields | effect |
|---|---|---|---|
| `add` | `bug add` | `title, kind (bug\|lag\|task), do, see, want, proof, flow?, run?, suggest? (P1\|P2\|P3), team?, dry_run?` | new card, state `found`; `dry_run` is also set when `run` is a `--dry-run` run |
| `approve` | `bug approve` (owner) | `priority (P1\|P2\|P3)` | `found → open` |
| `reject` | `bug reject` (owner) | `reason` (e.g. "not a bug", "same as B-4") | any state but `done → rejected` |
| `reopen` | `bug reopen` (owner) | — | `done \| rejected → open`; clears agent, branch, passes |
| `claim` | `bug claim` | — | `agent = by`, and the claimer has read the card (`acked = rev`) |
| `move` | `bug move` | `to (open\|poc\|inprogress\|testing), branch?` | see moves below |
| `note` | `bug note` | `text` | card's last note; the agent heartbeat |
| `edit` | `bug edit` | any of `title, do, see, want, proof, priority, flow, done_when, limit, limit_unit`, or `team` (a routing label: alone it changes nothing else, no `rev` bump, no bounce to poc; empty clears it) | changes fields, `rev += 1`. By the card's own agent: counts as read. By anybody else: a card in `inprogress \| testing` goes back to `poc`. `priority` only by the owner |
| `ack` | `bug ack` | `rev` | the agent has read revision `rev` |
| `review` | `bug review` | `ok, text` | a second pair of eyes on a card in `testing` (screens light and dark, the diff); never by the card's own agent |
| `measure` | `bug measure` | `value, unit, run?` | a lag number (typed by an agent for now; the engine reads it from the test result once speed tests exist) |
| `verify` | `bug verify` only | `ok, checks:[{"name","ok","detail"}], runs:[…]` | `ok` and state `testing` → `done` |

States: `found, open, poc, inprogress, testing, done, rejected`.
Owner-only types need `--by owner`. No command writes `done` except
`bug verify`.

Moves (`bug move --to`), all refused on `found`, `done`, `rejected`:

- `open → poc` (sets `agent = by` when unclaimed)
- a move to `inprogress | testing` by the card's agent is refused while
  `acked < rev`: somebody changed the card, so read it and `bug ack` first
- `poc → inprogress`: needs `flow` and `done_when`; a `lag` card also needs `limit`
- `inprogress → testing`: needs `branch` (given here or earlier)
- `testing → inprogress`, and `poc | inprogress | testing → open` (gives the card back; clears agent)

`kind: task` is planned feature work. It never counts for `freeze`, and
`bug verify` skips the `red` check for it. `team` is an optional short
lowercase label (`design`, `dev`, `qa`…, up to 24 characters) on any card.

### Card (`e2e bug list <project> --json`, `e2e bug show <project> <id> --json`)
```json
{"project":"camipack","freeze":true,
 "counts":{"found":2,"open":1,"poc":1,"inprogress":1,"testing":1,"done":2,"rejected":1},
 "bugs":[{"id":"B-12","state":"poc","title":"Map freezes about 1 s when a day opens",
   "kind":"lag","team":"dev","priority":"P1","suggest":"P1","dry_run":false,
   "do":"Open a day","see":"Map freezes about 1 s","want":"No freeze","proof":"video in run camipack-100",
   "flow":"days/07-day-map-open","run":"camipack-100",
   "done_when":"days/07 passes 3 runs in a row; open time under 300 ms","limit":300,"limit_unit":"ms",
   "agent":"reproducer","branch":null,"rev":2,"acked":1,"by":"lead","reason":null,
   "review":null,"testing_since":null,
   "note":{"ts":"ISO","by":"reproducer","text":"writing the failing test"},
   "measures":[{"ts":"ISO","by":"reproducer","value":980,"unit":"ms","run":"camipack-101"}],
   "passes":0,"last_verify":{"ts":"ISO","ok":false,"checks":[{"name":"red","ok":true,"detail":"…"}]},
   "created":"ISO","updated":"ISO"}]}
```
`show` returns one card plus `"history": [<its lines>]`. `list` sorts by
state (found first, as listed above), then priority, then id. `freeze` is
true while any card that is not `dry_run` is outside `done` and `rejected`.
`passes` = how many of the last three runs of `flow` on the card's branch,
asked for since the card entered `testing`, passed first try (0–3).
`review` is `{"ts","by","ok","text"}`, `reason` is why a card was rejected,
`by` is who filed it.

### `e2e bug verify <project> <id>`: the only way to Done

Reads finished runs (report.json) of the project. A `dry_run` card counts
only `--dry-run` runs, a real card only real runs. All checks must hold:

1. `red`: some finished run has `flow` as `failed | timeout | crashed`
   (the bug was caught by a test before the fix).
2. `green`: the last three finished runs that contain `flow`, were built
   from the card's `branch`, and started after the card last entered
   `testing`, all have it `passed` with `attempts == 1`.
3. `suite`: one finished run since `testing`, on the card's `branch`, ran the
   flow's whole suite (`request.flows` null) with no flow of that suite
   `failed | timeout | crashed`.
4. `limit` (lag cards): the last `measure` since `testing` is ≤ `limit`, and
   an earlier `measure` exists.
5. `review`: the last `review` since `testing` is ok.
6. `rev`: the card's agent has acked the current `rev`.

"Since testing" means the run was asked for (`requested_at`) after the card
last entered `testing`; going back to `inprogress` and in again starts the
count over. Not checked yet: new build warnings, and the owner's eye on a
visible change (the owner can `reopen`).

It appends one `verify` line either way and exits 0 when Done, 1 otherwise.

### Commands
```
e2e bug add <project> --title … --do … --see … --want … [--proof …] [--kind bug|lag|task] [--team t]
            [--flow suite/flow] [--run run-id] [--suggest P1|P2|P3] [--dry-run] --by <who>
e2e bug approve <project> <id> --priority P1|P2|P3 --by owner [--via chat|console|phone]
e2e bug reject  <project> <id> --reason … --by owner [--via …]
e2e bug reopen  <project> <id> --by owner [--via …]
e2e bug claim   <project> <id> --by <agent>
e2e bug move    <project> <id> --to open|poc|inprogress|testing [--branch name] --by <agent>
e2e bug note    <project> <id> --text … --by <who>
e2e bug edit    <project> <id> [--title …] [--do …] [--see …] [--want …] [--proof …]
            [--priority P1|P2|P3] [--flow …] [--team t] [--done-when …] [--limit N] [--limit-unit ms] --by <who>
e2e bug ack     <project> <id> --by <agent>
e2e bug measure <project> <id> --value N [--unit ms] [--run run-id] --by <who>
e2e bug review  <project> <id> [--no] [--text …] --by <another agent>
e2e bug verify  <project> <id>
e2e bug list    <project> [--state found,open,…] [--team t]
e2e bug show    <project> <id>
```
Text fields are capped (title 200, others 2000 characters). Each writing
command prints the card after the change (`--json`: the card object).

## Run lifecycle (engine)

1. Validate project + suites against app.yml (fixed choices only). Disk ≥ 12 GB.
2. Take `project-<name>.lock` (non-blocking → refuse "already running").
3. **Retention**: delete heavy files of this project's previous runs
   (`flows/*/video.mp4` except failed flows of the last run, raw logs, `live/`,
   xcresult bundles). Keep report.json, JUnit, failure screenshot + log excerpt.
   Runs are read-only; retention flips write bits only on the files it deletes.
4. Wait for `build.lock` (status `queued`, phase "waiting for build slot"),
   `xcodebuild build-for-testing` into `build/<project>`, release lock.
5. Acquire sim slots (≤ project cap, ≥ 1; wait while none free). Before each
   new sim: RAM free ≥ 3 GB. Sims = `simctl clone <golden> e2e-<run>-<k>`;
   golden created once per device+runtime, never booted by tests.
   Install app, grant permissions.
6. Scheduler hands flows to free sims; per-flow timeout; retry once; passes on
   retry → `flaky` (+ quarantine counter). Suite and run timers stop the rest
   as `skipped` with `limit_hit`.
7. Live screenshots: `simctl io <udid> screenshot` ~1 fps into `live/`.
8. Always (finally + SIGTERM/SIGINT handlers): shutdown + delete this run's
   sims, release slots, remove `live/`, write report.json, append history,
   chmod read-only.

Engine never touches simulators whose name doesn't start with `e2e-`, never
commits or pushes. It signs only for `build --signed` and `release`, and
uploads or changes anything at Apple only for `release` and `attach`, which
take `--by owner`.

## Console roles

- A project with a `release:` block gets a read-only Builds page
  (`/projects/<name>/builds`, step logs at `/builds/<id>/steps/<phase>.log`).
  It shows, for releases, type, build number, signed yes/no, phase, App Store
  Connect state and groups. No button starts or stops a build or release: that
  waits for access control on the public site.
- **viewer**: every GET. Mobile user agents are always viewer.
- **operator**: POST `/api/runs` (start), POST `/api/runs/<id>/stop`
  (only runs with `requested_by == console`), POST `/api/triage`
  (→ `e2e triage`).
  Needs a signed-in session (see below), a non-mobile UA,
  a CSRF token, and the start form's confirm field.
  Bug board: GET `/bugs`, `/bugs/<project>`, `/bugs/<project>/<id>`, and
  each page's `/fragment` (the part the browser polls);
  POST `/api/bugs/<project>` (add, e.g. "File as bug" on a Triage row
  → `e2e bug add … --by console`);
  POST `/api/bugs/<project>/<id>/approve | reject | reopen`
  (→ `e2e bug … --by owner --via console`);
  POST `/api/bugs/<project>/<id>/edit` (title, do, see, want, proof,
  done_when, priority → `e2e bug edit … --by owner --via console`).
  400 for input the console refuses, 409 with the engine's own words when
  the engine refuses (wrong state, unknown bug).
- **phone**: a signed-in mobile UA is a viewer plus exactly three bug
  decisions: POST `/api/bugs/<project>/<id>/approve | reject | reopen`
  (→ `--by owner --via phone`), with the CSRF token. Nothing else: no runs,
  no stops, no edits, no adds.
- **admin**: none in the console. CLI on the Mac only.

Every request except `/login` and `/static/console.css` needs a login
(`E2E_CONSOLE_USER` / `E2E_CONSOLE_PASS` from `~/.config/e2e/console.env`,
mode 600, owner-written). Browsers sign in on the `/login` form and get an
`e2e_session` cookie (HMAC-signed expiry, 90 days, HttpOnly, Secure,
SameSite=Lax, renewed when used after a day; keyed on the login, so changing the password signs everyone
out). Scripts may send Basic auth instead. `POST /logout` clears the cookie.
Inputs are validated against `e2e projects --json`; nothing from a request is
ever passed to a shell.
