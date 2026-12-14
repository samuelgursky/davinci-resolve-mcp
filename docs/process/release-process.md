# Release Process

This checklist is the required path for version bumps, tags, and GitHub
Releases. It exists so fixes do not ship without the matching release artifact,
and so Resolve behavior changes are live-tested before release.

## Version Selection

Use semantic versioning:

- Patch (`x.y.Z`) for bug fixes, docs, test harnesses, and release-process
  hardening that do not add public tool surface.
- Minor (`x.Y.0`) for new MCP actions, new documented parameters, new tools, or
  workflow capabilities.
- Major (`X.0.0`) for breaking behavior, renamed tools/actions, or removed
  public API surface without a compatible replacement.

When in doubt, choose the smallest version bump that accurately describes the
public API impact.

## Files To Update

The version itself is written by a script:

```bash
venv/bin/python scripts/bump_version.py X.Y.Z   # every surface below, and the lockfile
venv/bin/python scripts/bump_version.py --check # do they all agree with package.json?
```

It writes `package.json`, the three `VERSION` constants, the README badges, the
two translation lines and the plugin pins, regenerates `package-lock.json`, and
then says whether `CHANGELOG.md` has an entry for the new version. It finds each
surface by its own pattern and stops before writing anything if one is missing,
so a renamed constant fails loudly instead of being skipped. It does not write
the changelog entry, README prose, the translations' prose, or generated docs:
those are still yours, and are listed below with the mechanical surfaces so the
list stays the whole picture.

Every release bump must update all version surfaces:

- `src/server.py`
- `src/granular/common.py`
- `install.py`
- `package.json`
- `package-lock.json` — regenerate with `npm install --package-lock-only`, do
  not hand-edit the version. It carries the version in two places and, more
  importantly, the resolved dependency tree. When it disagrees with
  `package.json`, **`npm ci` refuses to install at all** (`EUSAGE — Missing: X
  from lock file`), which breaks CI, fresh clones, and container builds while
  `npm install` and `npm publish` stay green and hide it. The
  `tests.test_import` guard `test_package_lock_in_sync` fails the suite on
  either drift.
- `resolve-advanced/package.json` and `resolve-advanced/package-lock.json` when
  a Node dependency changed. The advanced server's runtime dependencies are
  declared in the root `package.json` **and** in `resolve-advanced/package.json`;
  change both to the same ranges, then regenerate both lockfiles (`npm install
  --package-lock-only` in the root and in `resolve-advanced/`). The advanced
  lockfile is published, and a managed install provisions from it, so it is
  what pins the versions users get. `tests.test_node_dependency_manifests`
  fails the suite when the manifests disagree or that lockfile is stale.
- README version badge
- README current stats or latest-release summary when they changed
- `README.zh-CN.md` — the Simplified Chinese translation. Update its version
  badge and the `本翻译对应 vX.Y.Z 版 README` line, and carry over any
  substantive English change. **If you cannot keep it current, delete the file
  and the language switcher at the top of `README.md`** — a translation that
  silently lags is worse than no translation, because its version line then
  makes a claim that is false. No drift guard covers this; it is a human check.
- `README.zh-TW.md` — the Traditional Chinese (Taiwan) translation. Same rules
  as `README.zh-CN.md`: update its version badge and the
  `本翻譯對應 vX.Y.Z 版 README` line, carry over substantive English changes, or
  delete the file and its entry in the language switchers if it cannot be kept current.
- `CHANGELOG.md` latest release entry
- `plugins/davinci-resolve-mcp/.mcp.json` — both `npx` entries pin
  `davinci-resolve-mcp@X.Y.Z`. The plugin directory refuses an unpinned package
  (the code could change after review). `test_release_surface_drift` fails the
  suite if the pin lags `package.json`.
- `docs/reference/api-limitations.md` when any `submit`-tagged entry in
  `src/utils/api_truth.py` was added or changed (a newly documented Resolve API
  gap/bug, a closed won't-fix issue, etc.). Regenerate it — do not hand-edit:
  `venv/bin/python scripts/gen_api_limitations.py`. The
  `tests.test_api_limitations_doc` drift guard fails the suite if it is stale.
- `docs/SKILL.md` when tool discovery, examples, or behavior changed
- `docs/guides/control-panel.md` — check EVERY release, not only when the
  panel "changed": panel surfaces grow transitively (new tools, new docs pages,
  new diagnostics cards), so review the guide for accuracy and update it plus
  regenerated screenshots: start the panel against a project with analysis
  data, then run `venv/bin/python scripts/regen_panel_screenshots.py`.
  The `tests.test_panel_docs_drift` guard fails the suite (and the publish
  workflow) when the guide drifts from the panel's navigation or screenshots —
  but the guard checks presence, not prose accuracy; the human pass is the
  accuracy check.
- Git tag, e.g. `v2.4.1`
- GitHub Release notes

Do not consider a release complete until the GitHub Release exists and is marked
latest when appropriate.

## Required Validation

Always run static checks before release:

```bash
venv/bin/python scripts/bump_version.py --check        # every version surface agrees with package.json
venv/bin/python tests/test_import.py
npm install --package-lock-only --no-audit --no-fund   # re-stage package-lock.json if it moved
venv/bin/python scripts/audit_api_parity.py
venv/bin/python scripts/gen_api_limitations.py --check
venv/bin/python scripts/gen_tool_action_index.py --check   # regenerate (no flag) after adding/removing/renaming an action
venv/bin/python scripts/audit_readwrite_symmetry.py --check
node scripts/agent-rules/generate.mjs --check
venv/bin/python -m unittest tests.test_static_undefined_names tests.test_duplicate_definitions tests.test_action_list_drift tests.test_panel_docs_drift tests.test_doc_tool_counts tests.test_agent_rules_drift tests.test_release_surface_drift
node bin/davinci-resolve-mcp.mjs --help
node bin/davinci-resolve-mcp.mjs --version
npm pack --dry-run
venv/bin/python scripts/packed_install_smoke.py
git diff --check
```

`packed_install_smoke.py` is the only check that starts from the tarball instead
of the checkout. It packs, unpacks, runs the packed launcher's `sync` into a
temporary root, and checks from that root alone that the knowledge corpus is
whole, `requirements.txt` arrived, and the advanced server completes an MCP
handshake. Every other install check reads a checkout, where a file left out of
`files` in `package.json` still exists: v5.7.18 and earlier shipped without the
workflow skills and `requirements.txt` while all of them passed. It needs the
network for the Node dependency install; `--no-deps` skips that and the
handshake. It also runs in CI and in the publish workflow.

`test_import` carries `test_package_lock_in_sync`, which is the actual gate on the
lockfile: it asserts both version fields and the root dependency blocks match
`package.json`. Run the `npm install --package-lock-only` line above first so the
regeneration is in the working tree when the test reads it — that ordering is why
the check is a regeneration followed by a test, not a `git diff --exit-code`,
which would fire on the release bump's own legitimate change.

`test_release_surface_drift` is the gate on the version bump itself: it asserts
the README badge, the `README.zh-CN.md` badge and its `本翻译对应 vX.Y.Z` line, the
`README.zh-TW.md` badge and its `本翻譯對應 vX.Y.Z` line, and
a `CHANGELOG.md` entry all match `package.json`. It was not in this list until
v3.2.2, and v3.2.1 shipped with a zh-CN badge still reading v3.2.0 as a direct
result — every other gate passed, because none of them looks at a version
surface. Run it before tagging, not after.

`test_duplicate_definitions` asserts no module-level name is defined twice under
`src/`. A second `def foo` silently replaces the first, and in a module the size
of `src/server.py` the two can be thousands of lines apart with different
signatures. pyflakes does **not** catch this — it only reports redefinition of an
*unused* name, so the dangerous case (first definition used, then shadowed)
passes clean.

The drift guards (undefined names in `src/`, tool action lists vs dispatch,
control-panel guide vs panel navigation/screenshots, api-limitations vs the
api_truth ledger, and **tool counts across the docs vs reality** —
`test_doc_tool_counts`) also run in the `Publish npm package` workflow on every
`v*` tag, so a stale doc or drifted action list fails the publish — fix the drift
rather than bypassing the gate.

`test_doc_tool_counts` also requires every quoted figure of a kind to agree
(`StaleCountsTest`): finding the right count somewhere in a file is not enough
when a stale one sits beside it, which is how the coverage page came to say 36
compound and 365 granular in one table and 37 and 390 in the next.

`test_doc_tool_counts` statically counts the compound (`src/server.py`), granular
(`src/granular/`), and Node advanced (`resolve-advanced/server/index.mjs`) tools and
asserts the numbers quoted in README, `resolve-advanced/README.md`, `docs/contributing.md`,
`docs/SKILL.md`, `docs/reference/api-coverage.md`, and `.github/copilot-instructions.md`
still match. When you add/remove a tool, update those docs to the counts the test prints.

The cross-platform agent rule files (`.cursor/rules/*`, `.github/instructions/*`,
`.windsurf/rules/*`, `.cursorrules`, `.windsurfrules`, the `AGENTS.md` domain-routing
block, and `.github/copilot-instructions.md`) are **generated** by
`scripts/agent-rules/generate.mjs`, which parses those same counts from their
canonical docs. After a count or tool-routing change, run
`node scripts/agent-rules/generate.mjs` and commit the result;
`test_agent_rules_drift` fails the suite (and publish) if the committed files are
stale. See `scripts/agent-rules/README.md`.

Run focused unit tests for the changed surface. For recent timeline/marker
helpers, this usually includes:

```bash
venv/bin/python -m unittest tests.test_extract_source_frame_ranges tests.test_marker_params tests.test_v232_helpers tests.test_v233_helpers tests.test_append_clip_infos_result_handling
```

Behavior changes that touch DaVinci Resolve scripting must also have a live
Resolve validation before release. Use disposable projects and synthetic media
only. Never modify, transcode, proxy, or create derivatives of source media
unless the user explicitly requests it.

**Changes to the offline `.drp` authoring tier must run the round-trip harness,
and a structural readback is NOT sufficient evidence on its own:**

```bash
RESOLVE_VERIFY=1 venv/bin/python tests/live_drp_roundtrip_verification.py
```

It authors a `.drp` per primitive, imports it into Resolve, asserts intent
against structural readback, **and exports the composited frame to assert the
item is visible on screen.** That last assertion exists because
`place_fusion_title` passes every structural check — right track, frame,
duration, type, and correctly-encoded text — while rendering nothing. Anything
that only diffs `GetStart()`/`GetDuration()` will call that green. Known-broken
cases are declared in the harness rather than skipped, so a fix reports
`UNEXPECTED PASS` and fails until the docs describing it are updated.

The harness needs a **Resolve 21.x host**: it authors the Resolve 21 project
format, which 19.x refuses at `ImportProject`, so on 19.x it stops with
`CANNOT RUN` (exit 2) instead of reporting every case as a failure. External
scripting is Studio-only, so it also cannot drive the free edition. When no
21.x Studio is available, say in the release notes that the harness was not
run and why; a manual import into the free edition (as done for
`place_fusion_title` on 21.1.0) is evidence for that one case, not a harness
pass.

The same rule generalises: **"the file round-trips" and "Resolve honours it" are
different claims.** Only a live import establishes the second one. Do not write
"verified live" in a doc unless a runnable command produced that result.

**Changes to `install.py`'s verification or summary must run the installer's live
probe.** It is the offline suite's one live test, and it is opt-in, because its
child process reaches the open Resolve past the offline guard:

```bash
RESOLVE_VERIFY=1 venv/bin/python -m unittest tests.test_scripting_lib_discovery.SetupExitStatusTests.test_the_live_probe_agrees_with_the_summary
```

Examples:

```bash
env RESOLVE_SCRIPT_API="/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting" \
  RESOLVE_SCRIPT_LIB="/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so" \
  PYTHONPATH="/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules" \
  python3.11 tests/live_marker_validation.py

env RESOLVE_SCRIPT_API="/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting" \
  RESOLVE_SCRIPT_LIB="/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so" \
  PYTHONPATH="/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules" \
  venv/bin/python tests/live_v233_validation.py
```

For Fusion comp changes (masks, Text+/title text), run the issue #73 harness,
which creates a disposable Fusion-title project, exercises `add_fusion_mask` and
`set_text_plus` / `get_text_plus`, and deletes the project:

```bash
env RESOLVE_SCRIPT_API="/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting" \
  RESOLVE_SCRIPT_LIB="/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so" \
  PYTHONPATH="/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules" \
  venv/bin/python tests/live_fusion_mask_title_validation.py
```

**Record live runs with the ledger.** `scripts/live_ledger.py run` executes the
live scripts that are safe to batch and appends one line per script, as each
finishes, to `docs/reference/evidence/live-runs.jsonl`: commit, server version,
Resolve product and build, OS, script, outcome. `report` shows the latest result
per script on each Resolve build, which is how to answer "was this ever run on
that build". A script that prints `SKIP` is recorded as skipped, not passed.

What it will run is decided by `tests/live_manifest.json`: by default only
scripts that read Resolve or work inside their own disposable project, and only
ones somebody has read and classified. Name any other with `--only` after
reading it. A script that works in its own project still switches Resolve away
from the one that is open, and Resolve discards an unsaved project when that
happens: **save first, and do not run this with work open that matters.** A
script that times out is killed and the batch stops there; check Resolve for a
leftover disposable project before running again.

Each script runs with the server's analysis folder and its audit, operation and
trace logs pointed at that run's directory under `logs/live-runs/`, which is not
tracked. Script output goes there too and stays out of the ledger, because it
carries paths and project names.

**The safety round** is one script that asks a real Resolve whether the calls
people depend on do what they say: exports to files, read-back of the common
setters, answers on empty things, mixed frame rates and drop-frame, marks and
timecode, move-then-delete, grade calls per page, import of files we write, and
the isolated connection. The ledger never starts it. Save your work, stop
playback, open the Edit page, then:

```bash
venv/bin/python tests/live_safety_round.py --list            # the sections
venv/bin/python tests/live_safety_round.py --run             # all of them, safest first
venv/bin/python tests/live_safety_round.py --run --only marks,append
```

It needs a running Resolve, which it never starts, and ffmpeg for its test
clips (node too, for the EDL and OTIO imports). It saves the open project, works in one
disposable project, and puts project, timeline, page and playhead back, also
after a failure. Results go to `logs/live-runs/live-safety-<time>.jsonl`, one
line per check as it finishes, with the server's log beside it. Exit code 0 is
a pass, 1 a failed check, 2 refused to begin, and 3 a call that did not return,
an interrupted run, or something that could not be put back: then look at
Resolve first, because a dialog may be open, and for a leftover `_mcp_round_…`
project. A stuck call is never sent again.

Three things to know when reading the results. A check whose expected value is
"a measurement" passes with any answer: the answer is the result. If no
drop-frame timeline can be made inside a 24 fps project those lines are
skipped; run `--only append,marks --project-rate "29.97 DF"` for them. And
`--only restart` quits Resolve and starts it again, so it runs only when named,
after the user's project is back.

One-off live harnesses are acceptable during review, but reusable coverage
should live under `tests/`. Do not commit generated media or disposable project
artifacts.

Docs-only releases do not require a Resolve live run, but the release notes
should say that no behavior changed.

## Release Checklist

1. Start from a clean tracked worktree. Leave unrelated untracked user files
   alone.
2. Merge or land the feature/fix commit.
3. Run `venv/bin/python scripts/bump_version.py X.Y.Z` for the version
   surfaces, then update README current stats and write the `CHANGELOG.md`
   entry by hand.
4. Run required static checks, focused unit tests, and live Resolve validation
   when behavior changed.
5. Commit the release bump with a conventional commit, for example:

   ```bash
   git commit -m "chore(release): bump version to 2.4.1"
   ```

6. Push `main`.
7. Create and push the annotated tag. **Push one release tag at a time and wait
   for its `Publish npm package` run to finish before pushing the next.** Runs for
   tags pushed together execute in parallel, and npm points `latest` at whichever
   publish finishes *last*: on 2026-09-15 v4.6.0–v4.6.2 pushed in one command
   finished in the order 4.6.1, 4.6.2, 4.6.0, and `latest` landed on 4.6.0. The
   workflow's final step now re-points `latest` at the highest published version
   when it lags, but it is a backstop, not the plan — the trusted-publishing token
   may not be allowed to edit dist-tags, in which case the fix is
   `npm dist-tag add davinci-resolve-mcp@X.Y.Z latest` by a logged-in maintainer,
   or simply the next release's publish, which sets `latest` itself.

   ```bash
   git tag -a v2.4.1 -m "v2.4.1"
   git push origin v2.4.1
   ```

8. Create the GitHub Release:

   ```bash
   gh release create v2.4.1 \
     --repo samuelgursky/davinci-resolve-mcp \
     --title "v2.4.1" \
     --notes-file /path/to/release-notes.md \
     --latest
   ```

9. Verify the result:

   The `Publish npm package` workflow publishes the npm package from `v*` tags.
   It first runs the whole `CI` workflow against the tagged ref (the Python
   suite on Linux, Windows and macOS, the Node suite on all three, the drift
   guards and the install checks) and publishes only if every required job
   passed. So a publish takes about as long as a CI run plus a minute or two,
   and a tag on a commit that fails a required job does not reach npm: fix
   `main`, bump, and tag again. A cell marked `continue-on-error` in `ci.yml`
   is new and not yet required: it reports a failure as an annotation without
   blocking, and still shows a green tick, so read its log before making it
   required. Re-dispatching the workflow (`gh workflow run "Publish npm
   package" -f ref=vX.Y.Z`) runs CI again before publishing; there is no
   switch to skip it. If only the `ci` job failed, for a reason that is not the
   code (a package mirror, a runner), "re-run failed jobs" is enough: the
   publish job never started. The workflow resolves the ref to one commit
   first and tests and publishes that commit, so a push to a branch named in a
   dispatch cannot slip in between. To re-publish an *older* tag, dispatch the
   workflow as of that tag (`gh workflow run "Publish npm package" --ref
   vX.Y.Z`): the checks are loaded from the dispatching ref, and `main`'s are
   not guaranteed to pass against an older tree. `tests.test_publish_gate` fails the suite if either half
   of that link is removed.

   After CI, the `build` job packs the tarball once and tests that file, and the
   `publish` job uploads it. Only `publish` has `id-token: write`, so it checks
   out nothing and installs nothing: add a new check to `build`, never there. If
   `publish` fails, dispatch the workflow again rather than re-running the job.
   Versions already on npm are skipped, with a warning when the registry's
   tarball is not the one this commit packs to.
   The npm package should use trusted publishing/OIDC and provenance, not a
   long-lived npm token.

   ```bash
   gh release list --repo samuelgursky/davinci-resolve-mcp --limit 5
   git tag --list "v2.4.*" --sort=-v:refname
   ```

## Release Notes Template

```markdown
## vX.Y.Z

Short release summary.

### Added

- ...

### Fixed

- ...

### Documentation

- ...

### Validation

- Unit/static checks run.
- Live Resolve validation details, or "No Resolve behavior changed; live test
  not required."
```
