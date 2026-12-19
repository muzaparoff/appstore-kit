# Release pipeline in the console: plan

Move builds and releases from GitHub Actions into the test console, pilot on
Eldmark only. Camipack and BabyLogly stay on GitHub until Eldmark has shipped
two or three builds this way. Approved by the owner, 14 Nov 2026 (every
recommended option). Written from reading files; "code only" = read, not seen
running.

## Decisions (owner approved)

1. **Start**: owner presses a Release button; no automatic trigger in the
   pilot. Later: the console runs `git fetch` every 60 s and starts the test
   gate when main moves; the release itself still waits for the owner. No
   GitHub webhook (it would open a public inbound endpoint).
2. **Secrets**: signing certificate stays in the Mac keychain. The App Store
   Connect key and ids go in a chmod 600 file under `~/.config/e2e/`. Never in
   run folders; step logs scrubbed of key id and issuer id.
3. **Commit status to GitHub**: not for Eldmark (no checks to lose); yes
   before Camipack moves (needs a token with status scope).
4. **History**: `~/e2e-runs/<project>/releases/` plus append-only
   `releases.ndjson`; nightly copy of the small files to a second machine.
   The .ipa is not backed up (App Store Connect holds it).
5. **Who may release**: owner only (desktop session, CSRF, typed version,
   Cloudflare Access before the first real release). Agents (`--by claude`)
   may run `build` (unsigned, no upload), never `release`. Phones view only.
6. **Bug card Done** needs a shipped build for projects with a `release:`
   block (seventh check, `shipped`).
7. **Which Mac**: the one that runs the console and holds the Apple
   Distribution certificate (one machine today).

## Architecture

New run types: `build` (gate, export, archive; no upload; safe for agents),
`release` (gate, build, sign, validate and upload, attach; owner only),
`attach` (repair: wait for VALID, answer compliance, attach groups).
Console calls only the CLI, as today.

`app.yml` gets an optional block (Eldmark, Godot):

```yaml
release:
  engine: godot            # godot | xcode (xcode: shape only, refused for now)
  preset: iOS              # name in export_presets.cfg
  export_to: Eldmark.xcodeproj   # under the engine's build folder, not the repo
  scheme: Eldmark
  bundle_id: com.muzaparoff.eldmark
  team_id: 83HPSY452Y
  version_from: export_presets.cfg   # application/short_version of the preset
  gate: [unit]             # suites that must pass on this commit
  limits: {build: 40m, upload: 20m, processing: 30m}
```
Added by the release slice: `signing: {identity: pin|<sha1>, profile}`,
`asc_app_id`, `testflight: {groups: all|[names], uses_encryption: false}`;
`trigger` comes later. Unknown keys are refused. An Xcode app (Camipack) uses `engine: xcode` with
`export_options`, `build_number_offset`, profiles, cloudkit, site notes.

Folder per build, separate from `runs/` on purpose (the bug board's checks
read finished test runs; release runs have no flows):

```
<project>/releases.ndjson   append-only {release, finished, status, version, build, commit, sha256}
<project>/build_number      last number handed out (App Store Connect max wins if higher)
<project>/releases/<project>-rel-<n>/
  request.json  state.json (status + phase)  events.ndjson  steps/<phase>.log
  artifacts/    report.json (written once; folder then read-only; hash in releases.ndjson)
```
Phases: gate, export, archive, then sign, upload, processing, attach.
Each phase writes its result before the next starts, so a retry resumes from
the failed phase. Never auto-retry a whole release; auto-retry a phase twice
only for network and Apple 5xx errors. Before any re-upload, ask App Store
Connect whether the build number exists. Signing and export errors stop the
run with the last 40 log lines in the report. Stop works as for runs.

Locks: one signing slot shared with `build.lock`, plus the project lock;
flock locks die with their process, so nothing wedges.

## Incident fixes carried over from the GitHub workflows

| Incident | Carried over as |
|---|---|
| Keychain search list destroyed | default path touches no search list; a temp keychain would prepend, restore exactly, never write an empty list |
| Two releases overlapped, signing broke (2026-08-12) | one signing slot, all projects |
| Several Apple Distribution certs | identity pinned by hash, also in the export options |
| altool exit 0 on fatal error, retries past CDN 500s | closing verdict first, ERROR scan only if none, then confirm with App Store Connect |
| Uploaded builds not installable | not done until attach finishes and a tester group sees the build |
| Missing export compliance hides a build | attach answers it from app.yml |
| Internal group with all builds: attach gives 422 | skip, count as attached |
| Tag pushes with the default token trigger nothing | no GitHub event in the loop |
| Version commit retriggers CI | poller ignores console-made commits by marker |
| Simulator by name, Xcode via sudo | UDID selection and DEVELOPER_DIR kept |
| No xcpretty, swallowed errors | full log in `steps/`, last 40 lines in the report |
| Dry run proves signing without spending a version | `release --no-upload` |
| Build number from GitHub run number (BabyLogly offset 20) | App Store Connect max plus 1 |
| CloudKit promotion has no API | optional warn-only key, never a gate |

## Risks

- **Single machine**: history, pipeline and certificate die with the Mac.
  Nightly small-file copy; keep p12 and key exports in the encrypted secrets
  repo (owner step); keep old workflows a month per app.
- **Losing green checks**: status post before Camipack moves.
- **Re-breaking incident fixes**: each becomes a named test on the fake
  backend before its code is written.
- **Public URL could start releases**: Cloudflare Access with a second factor
  first; typed version; optionally refuse release routes unless direct.
- **Secrets on disk**: smallest set, scrub logs, rotate the key after the
  pilot. **Godot export untested for devices**: hence the hand spike.

## Plan

Owner preconditions before step 3: register the bundle id, create the App
Store Connect record, create an internal TestFlight group, confirm the
Distribution certificate and profile.

| # | Step | Proof |
|---|---|---|
| 0 | Console Mac = certificate Mac | done |
| 1 | Eldmark hand spike: export, archive, .ipa | `codesign -dv` shows team and Apple Distribution |
| **2** | **config reads `release:`; `build` run type; Builds page (read-only). Fake-backend tests first** | **built; a real `build eldmark` left a report and an archive** |
| **3** | **`asc.py`: signed build, validate, upload with the verdict rule, wait for processing (built, `bin/e2e release`; unit-tested on a fake Apple; a real `build --signed` and one real `altool --validate-app` proven; the real upload stays the owner's action)** | build 0.1.0 (1) VALID in App Store Connect (done by hand) |
| **4** | **`attach` run and the compliance/attach phases of `release` (built, fake-tested; read-only proof against the real app)** | installable in TestFlight (by hand) |
| 5 | Release and Retry buttons, owner only; Cloudflare Access | desktop start works; phone and outside Access refused |
| 6 | `shipped` check on bug cards; Builds page links cards | a card shows its build number |
| 7 | Ship 2 or 3 Eldmark builds; nightly backup | three TestFlight builds, no manual steps |
| 8 | Rebuild-the-Mac note and restore test | reports readable from the copy |
| 9 | Camipack: `engine: xcode`, profiles, CloudKit warn, notes, status | two builds; BabyLogly numbers keep rising |
| 10 | BabyLogly (offset 20, CloudKit); retire old workflows after a month | same proof |

## Release slice: choices made where the plan was open

- **Owner only**: `release` and `attach` refuse any `--by` but `owner`, in the
  CLI and in the library (`--via chat|console` is recorded). Agents may run
  `build` and `build --signed`.
- **Phase names**: gate, export, archive (signed), sign (ipa export + local
  `codesign` check), validate, upload, processing, compliance, attach.
- **Resume = a new record** (`resumed_from`) that carries `done`, the build
  number and the file paths, not a rewrite of the old one: reports stay
  write-once and `releases.ndjson` stays append-only and verifiable. Only the
  latest release of a project can be resumed, so files cannot be gone stale.
- **Build number**: `max(Apple's highest, build_number file) + 1`, applied to
  the exported project (Info.plist where literal, plus `CURRENT_PROJECT_VERSION`
  and `MARKETING_VERSION` on the archive command), checked in the archive's
  own Info.plist. Not committed to the app repo. The counter file is written
  when an upload is attempted, not by `build --signed` or `--no-upload`.
- **`build --signed` and Apple**: it reads the app's builds (GET, enforced by a
  read-only client) to pick the number; without a settings file it uses the
  counter. It never writes to Apple.
- **Identity**: `pin` = the single valid Apple Distribution identity for the
  team; several -> refuse and ask for a hash. The hash is held in memory only.
- **Locks**: `signing.lock`, taken before `build.lock`; build slot released
  after sign, signing slot after upload.
- **altool key**: found through `API_PRIVATE_KEYS_DIR` pointing at the key's
  own folder; nothing copied.
- **"Passed"** for a release also needs `internalBuildState` READY_FOR_BETA_TESTING or
  IN_BETA_TESTING (the latter is what the real app shows once a tester has the build; internal group) and, per group that needed a call, that the group lists the build.
- **Open, unproven**: whether the launchd console service can sign (below).

Unproven: signing under the launchd service. The hand spike and the real
`build --signed` ran from a terminal session; the first run needed an
"Always Allow" click on the login keychain. A launchd job may not reach the
login keychain the same way (session type, `security unlock-keychain`,
partition list). Prove it with a real `build --signed --detach` started by the
service before step 5 (buttons).

Waits: Camipack and BabyLogly, polling, commit status, notes, resend-invite,
store listing and review workflows. New console strings stay English until
integration tests pass.

Open: export compliance answer for Eldmark (Godot bundles its own crypto
code; owner to decide); where the nightly copy goes.
