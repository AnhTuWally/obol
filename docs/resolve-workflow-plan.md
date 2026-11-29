# Plan: Smoother DaVinci Resolve (Free) workflow in Obol

> Status: **implemented** (Phases 1–4; "Future: small-team support" not started). Revision 2 adds a workflow/UX review (see "Review findings"). User guide: `docs/GUI_AND_CLI_GUIDE.md` §3 "DaVinci Resolve (Free) Workflow".
>
> **Phase 0 was not run** (it needs Resolve). Outcome chosen without it: **1A-manual is the default** (one *Obol - Start Bridge* script + Obol's non-modal "Waiting for Resolve…" banner). **1A-auto ships as an experimental, off-by-default** toggle (`Fusion/Scripts/Obol_AutoStart.scriptlib`, Integrations checkbox / `obol resolve install --auto-start-bridge`). It is **unverified on Resolve Free**: it writes `~/.obol/bridge/resolve/autostart_marker.json` each time it runs and the "Auto-Start Bridge (experimental)" health row reports it, so the spike can be done by simply enabling it and restarting Resolve. Review finding #11 (can in-Resolve scripts run while the bridge loop runs? does the picker block Resolve?) is still open; in-Resolve actions remain separate scripts.
>
> **Deviations from the plan**
> - Line references in this plan predate the `ObolMainWindow` mixin split: the Resolve GUI code lives in `gui/window_dcc.py` (banner, Open/Link/Save Version/Restore/Unlink), `gui/window_context_menus.py` and `gui/window_triad_actions.py`.
> - "Obol - Start Bridge" can't be forced to the top of Resolve's Scripts menu (Resolve sorts scripts by name); the name follows the vocabulary instead.
> - `pending_open.json` processing in Lua no longer auto-imports `latest_drp` when the project is missing: it reports `missing` and Obol shows the shared chooser (W6), as Phase 1B describes.
> - Bindings matching is tolerant: an entry recorded with an empty database/folder (or an old name-only key) matches any; an entry for a different database/folder never does. New writes use `db|folder|name` and migrate the old key.
> - `save_resolve_version` gained `copy_mode` and `auto_link` keyword arguments (used by "Import a .drp" in the Link dialog and by Roll back). A shared `restore_resolve_version` (copy / rollback) lives in the same module and is used by the Restore dialog and `obol resolve restore --rollback`.
> - Roll back saves the restored `.drp` file itself as the next working version instead of re-exporting it from Resolve (identical content, one round trip fewer). Rolled-back projects are named `<linked>_rollback_vNNN` (suffix `_2`, `_3`… if taken).
> - Publish dialog: "Save Version first" is disabled for the "Publish Existing Rendered File(s)" method (those files predate any version saved now). In the GUI path it saves the project that is *open* in Resolve (`on_mismatch="current"`), since that is what gets rendered.
> - CLI `save-version`/`snapshot` default to `--on-mismatch error` (they used to snapshot whatever was open).
> - The reminder threshold (`resolve_save_reminder_minutes`, default 60) is a hub config value in `~/.obol/config.toml`; there's no settings UI for it.
> - `ResolvePlugin.get_inspector_actions` was only relabelled (`resolve_save_version`); no dispatch was added.
> - "Waiting for Resolve…" gives up after 5 minutes (deletes the staged request).

## Context
Resolve keeps projects in its own database, not as files, so "open file X" doesn't map onto it. Obol already has most of the pieces:
- a component ↔ Resolve-project link (`ResolveProjectLink` in `core/models.py:482`, `ws.set_resolve_link` in `core/workspace.py:605`)
- a file-IPC bridge (`plugins/resolve_bridge.py`) plus a Lua "Live Bridge" running inside Resolve (`plugins/resolve_scripts.py:1221`)
- `.drp` snapshots into `working/vNNN`

The team runs **Resolve Free only**, so there's no external scripting API. Obol can only talk to Resolve while an Obol Lua script is running inside it.

Pain points the user confirmed:
1. **Launching doesn't open the project.** `_action_open_resolve_project` (`gui/app.py:4383`) writes `pending_open.json`, launches Resolve, then shows a popup telling the user to run a script by hand.
2. **Linking is confusing.** `ResolveProjectLinkDialog` (`gui/resolve_dialogs.py:1219`) mixes every option in one form. Offline it saves a link but does nothing else. The in-Resolve picker only lists components that are *already* linked.
3. **Archive should be "manual + automatic before publish", and reliable.** The snapshot logic is copied in 3 places (GUI `app.py:4491`, CLI `cli/main.py:1730`, Lua `resolve_scripts.py:1377`). The Lua copy loses the metadata and the link. Export doesn't navigate to the linked DB/folder first. The version number ignores what's on disk.

Goal: one click in Obol launches Resolve and lands in the right project. Linking is a guided choice with a sensible default. Every `.drp` archive goes through one reliable code path.

---

## Vocabulary (use these words everywhere: UI, scripts, docs)
| Term | Meaning | Old names being replaced |
|---|---|---|
| **Open in Resolve** | The one primary button. Does whatever is needed (link, launch, wait, open) | Open Linked Project, Launch |
| **Link** | The saved pointer from an Obol component to one Resolve project | Bind, Connect Resolve Project |
| **Obol Bridge** | The Obol script running inside Resolve. Resolve menu item **"Obol - Start Bridge"** | Live Bridge, Obol - Connect |
| **Save Version** | Export the Resolve project as `.drp` into the next `working/vNNN` | Snapshot .drp, Snapshot Working .drp |
| **Restore** | Bring back an older saved version | Restore Snapshot |

Why: in rev 1 "Connect" meant both "link a project" and "start the bridge", and "snapshot", "version up" and "ingest" all meant the same thing. One word per idea.

## How linking works (concept)
A Resolve project isn't a file. It lives in Resolve's Project Library database. A **link** is a record in the component's `snapshot.toml` that says "this component's Resolve project is `EP01_edit` in database X, folder Y". Open, Save Version and Restore all rely on it.
```
Obol component  EP01/edit          Resolve Project Library
 ├ working/v001/edit_v001.drp      └ Obol/EP01/EP01_edit   ← live project
 ├ working/v002/edit_v002.drp  ▲            ▲
 └ snapshot.toml: link ────────┼────────────┘
                                └── saved versions (.drp) exported from that project
```
Name independence: the Resolve project name (`EP01_edit`), the `.drp` file name (`edit_v002.drp`), the timeline name and the rendered video name (`<deliverable>_vNNN`) are all separate. They're tied together by metadata: each saved version records `resolve_project`/`resolve_timeline`, and each published video records `source_working_version`.

---

## User-facing workflows (target experience)

### W1. First time on a machine
1. The user clicks **Open in Resolve** on a Resolve component.
2. If the Obol scripts aren't installed in Resolve, Obol shows: *"Obol needs to add a few scripts to Resolve (one time)."* → **[Install]**. If Resolve is running it adds: *"Restart Resolve so the scripts appear."*
3. The flow continues as W2/W3.

### W2. New edit (the most common case, should need zero decisions)
1. Create a component with the `resolve_video` template, then click **Open in Resolve**.
2. It isn't linked yet, so the Link dialog opens with **"Create new project `EP01_edit`"** pre-selected. The user clicks **[Link & Open]**.
3. Obol launches Resolve if needed. The banner shows **"Waiting for Resolve…"**. Once the bridge is up (automatically, or after one click on *Obol - Start Bridge*), the project is created in `Obol/<project code>/` and opened. The banner shows **"✓ EP01_edit open in Resolve"**.

### W3. I already started cutting in Resolve
- With Resolve open and the bridge running, **Open in Resolve** on an unlinked component pre-selects **"Use the open project `My Cut`"**.
- From inside Resolve: *Workspace → Scripts → Obol - Link This Project* → pick the component.

### W4. Daily work
- **Open in Resolve.** Already open: focus only. Resolve running: switch project. Resolve closed: launch, wait, open.
- **Save Version** works from the Obol banner, the component toolbar, or *Obol - Save Version* inside Resolve. Each produces `working/vNNN/<component>_vNNN.drp` with metadata.
- The banner shows **"Last saved: v004 · 2h ago"**. It turns amber after a configurable time (default 60 min) while the project is open, as a gentle reminder. It never auto-saves (the user chose manual + publish).

### W5. Publish
- The Publish dialog has **"Save Version first"** ticked by default. The published video then records the exact working version (`.drp`) it was rendered from.

### W6. Project missing (reinstall, new PC, deleted project)
1. **Open in Resolve** finds the linked project missing from this machine's Resolve library.
2. Obol offers **"Import latest saved version (v007, 2h ago) & Open"** as the default button.

> Scope: Obol is used by **one person at a time**. Warnings when two machines or people have diverged are out of scope for now. See "Future: small-team support".

### W7. Rollback / look at an old version
Restore gives two clearly different options:
- **"Open a copy to look at"** imports as `EP01_edit_v003`. Not linked, nothing changes in Obol.
- **"Roll back to v003"** imports as a new project, relinks the component to it, and immediately saves it as the next working version (`v009`, comment "Rolled back from v003"). History stays linear and the previous project stays in Resolve, untouched.

### W8. Unlink / change link
In the right-click menu, the banner menu, and the Link dialog. See Phase 2.

---

## Review findings (rev 2) and how the plan addresses them
| # | Issue in rev 1 | Fix |
|---|---|---|
| 1 | "Connect" meant two different things, and snapshot/version-up/ingest were three names for one action | Vocabulary table above, applied to buttons, Lua script names and docs |
| 2 | Linking was a separate step the user had to understand before Open worked | **Open in Resolve** is the single entry point and opens the Link dialog only when needed (W2) |
| 3 | Four equal radio choices = decision fatigue for the 90% case | A smart default (create new, or the open unlinked project), with the rest under **"Other options ▸"** |
| 4 | "Use open project" and "Pick from library" are dead ends while Resolve is closed | The dialog shows **[Start Resolve]** inline. Those options enable themselves once the bridge is up |
| 5 | A stale `pending_open.json` could switch projects unexpectedly days later | Pending requests carry `created_at`. The bridge ignores any older than 10 min, and Obol clears them on Cancel/timeout |
| 6 | "Create new" when a project with that name already exists would fail or duplicate | Check first: *"`EP01_edit` already exists in Resolve. Link to it instead?"* |
| 7 | Restore created extra projects with unclear link semantics | Two explicit options: look at a copy vs roll back (W7) |
| 8 | Multi-machine: an old local project could silently overwrite newer work | **Deferred** (single user). Saved versions still record `machine`/`user`, so the future staleness check has data. See "Future: small-team support" |
| 9 | Users forget to save versions (no auto-save, by choice) | "Last saved" age on the banner with an amber reminder (W4) |
| 10 | Scripts not installed → confusing failures | First-run install prompt (W1) |
| 11 | Unknown: can an in-Resolve Obol script run while the bridge loop is running? Does the Obol picker block the Resolve UI? | Added to the Phase 0 spike. If they conflict, in-Resolve actions go through the running bridge instead of separate scripts |

---

## Phase 0 — Spike (half a day; decides Phase 1A)
Test on the team's Resolve Free version:
- **Auto-start:** one forum thread says `*.scriptlib` files in `Fusion\Scripts\` / `Scripts\Utility\` run at startup. Another post in the same thread says Resolve has no startup script. Drop a test `obol_autostart.scriptlib` that writes a marker file and check:
  - it runs
  - `resolve`/`Resolve()` is reachable
  - a long-running bridge loop can start without blocking Resolve (e.g. `fusion:RunScript`, or `bmd.wait` polling)
- **Concurrency:** while the bridge loop runs, can the user still run *Obol - Save Version* / *Link This Project* from the menu?
- **Blocking:** does the Obol picker launched from Lua (`run_obol_cli`) freeze Resolve while it's open? That's acceptable if it does, but it decides whether pickers should run non-blocking.
- **Outcome:** auto-bridge works → 1A-auto. It doesn't → 1A-manual. The rest of the plan is the same either way.

## Phase 1 — Open in Resolve: launch and land in the project

**1A. Getting the bridge running inside Resolve**
- *Auto (spike passes):* the installer (`plugins/resolve_installer.py`) adds a fenced auto-start file, following the REAPER `__startup.lua` marker pattern (`plugins/reaper_installer.py:26-207`). An Integrations toggle turns it on or off; mirror REAPER's "Startup Auto-Bridge" row (`plugins/integrations.py:230`).
- *Manual (fallback):* Live Bridge and Open Linked Project become one first-in-menu script, **"Obol - Start Bridge"**. The bridge already processes `pending_open.json` on start (`resolve_scripts.py:1245`). One click per Resolve session.
- First-run check (W1): **Open in Resolve** checks install status through the existing installer status call and offers **[Install]**.

**1B. Obol waits and finishes the job (no second click, no popup)**
- Replace the information popup with a non-modal **"Waiting for Resolve…"** banner state (`_refresh_resolve_project_banner`, `app.py:4319`). A `QTimer` polls `resolve_bridge.get_state()` about once a second, with a timeout and **[Cancel]**. In manual mode the banner says *"In Resolve: Workspace → Scripts → Obol - Start Bridge"*.
- When the bridge reports the linked project open, show "✓ … open in Resolve". If the pending open reported `missing`, show the shared missing-project chooser: refactor `app.py:4421-4465` into one helper used by the live and post-launch paths, with *Import latest saved version* as the default button.
- `launch_resolve_app` (`resolve_bridge.py:1095`): don't relaunch if Resolve is already running (`tasklist` on Windows, `pgrep` elsewhere). Only stage the request and show the hint.
- `pending_open.json` gets a `created_at`. Lua ignores requests older than 10 min, and Obol deletes the file on Cancel/timeout.
- Lua `process_pending_open` writes `outbox/pending_open_result.json` (`opened` / `missing` / `error`).

**1C. Bindings key fix**
- `project_bindings.json` (written in `ws.set_resolve_link`) is keyed by project name only. Change the key to `db|folder|name`, keep reading old keys, and update the Lua reader to match.

## Phase 2 — Link dialog (clearer linking)
Rework `ResolveProjectLinkDialog` (`resolve_dialogs.py:1219`):
- **Default choice, pre-selected:**
  - bridge up and the open project isn't linked to any component → **"Use the open project `<name>`"**
  - otherwise → **"Create new project `<default name>`"** (`default_resolve_project_name`, `workspace.py:592`; folder `Obol/<project code>`)
- **"Other options ▸"** (collapsed): *Pick from Resolve library*, *Import a .drp file*, and the other of the two defaults.
  - Library and open-project options need the bridge. While it's offline they show an inline **[Start Resolve]** and enable themselves when the bridge appears.
  - *Import .drp* imports into Resolve **and** stores that file as the next working version (through the Phase 3 service).
- **"Advanced ▸"** (collapsed): database name/type, folder.
- **One action button: [Link & Open].** Online, it opens immediately. Offline, it uses the 1B launch-and-wait flow (fixes the "offline save does nothing" gap in `_on_save`).
- **Name collision:** if "Create new" finds an existing project of that name, ask *"Link to the existing `EP01_edit` instead?"*
- **Link from inside Resolve:** add the Utility script **"Obol - Link This Project"**. It runs `obol resolve ui --mode link --context-file … --result-file …`, a picker of **all** components (Resolve components first, with search) that calls `ws.set_resolve_link`. It replaces the broken unlinked branch of the Lua save script (`resolve_scripts.py:1400-1410`). If the open project is already linked, it shows "Linked to `<component>`", with **[Change]** and **[Unlink]**.
- Creating a `resolve_video` component (`core/templates.py:139`) offers **"Open in Resolve now"**, which runs W2.

### Unlink / change link
Unlinking already works: `ws.set_resolve_link(..., None)`, the Unlink button (`resolve_dialogs.py:1335`) and `obol resolve link --unlink` (`cli/main.py:434`). It's just hidden and unexplained. Changes:
- **Where to find it:** the component right-click menu (`app.py` near `:5088`), the Resolve banner's ⋯ menu (`app.py:506-541`), and the Link dialog when a link exists.
- **Confirmation:** shows the project name, database and folder, and says: *"This only removes the link in Obol. The Resolve project and all saved versions in working/ are kept."*
- **Change link…:** unlinks and reopens the Link dialog in one step. The ledger keeps both `RESOLVE_LINK_UPDATED` events.
- **Bindings cleanup:** removes the reverse entry (1C key), so the in-Resolve scripts stop associating the project with the component.
- **After unlinking:** Open in Resolve shows the Link dialog again. Restore still works on every saved version.

## Phase 3 — Save Version: one reliable `.drp` path (manual + before publish)
New module `src/obol/plugins/resolve_snapshot.py`:
```
save_resolve_version(ws, bridge, project_root, component_path, *,
                     comment="", on_mismatch="error"|"switch"|"current",
                     drp_path=None, context=None) -> VersionBundle
```
- With `drp_path` (from Lua) it skips the export. Otherwise it navigates to the link's database and folder before `ExportProject`: add `database_name/folder_path` to `export_project_drp` (bridge `:833`, Lua `exec_export_project_drp` at `resolve_scripts.py:1056`) and use `_navigate_pm`.
- Uses a **disk-aware** next version: extract the logic from `prepare_next_working_version` (`workspace.py:418-430`) into a helper that `ingest_working_files` (`workspace.py:693`) also uses.
- Records `custom={resolve_project, resolve_database, resolve_folder, resolve_timeline, machine, user}`, and includes `custom` in the `WORKING_INGESTED` ledger payload (`workspace.py:822`). `machine`/`user` aren't used yet; they're there for future team support.
- Auto-links when the component has no link yet.
- **Mismatch** (a different project is open than the linked one): keep the existing dialog (`app.py:4509-4534`), reworded as *"Switch to `EP01_edit` and save"* or *"Save `<open project>` instead"*.

Callers:
- GUI `_action_resolve_snapshot_drp` → renamed and calls the service. Banner button and toolbar label: **Save Version**. The existing "version up → snapshot" routing (`app.py:3316-3336`) points at the same action.
- CLI: `obol resolve snapshot` calls the service. Add `obol resolve save-version` as the preferred alias.
- New CLI `obol resolve register-version --drp <path> --context-file <json> -p … -t …`, used by Lua *Obol - Save Version* and the publish script (`resolve_scripts.py:1170-1185`) in place of `work ingest`, so metadata and the link are kept.
- Publish: in `ResolveExportPublishDialog` (`resolve_dialogs.py:588`), **"Save Version first"** is on by default, and the new version is passed as `source_working_version` to `sync-publish`.
- Banner: **"Last saved: vNNN · <age>"**, amber after the configurable threshold (hub setting, default 60 min) while the linked project is open.
- Offline: keep the "add an existing .drp from disk" fallback, worded as *"Resolve isn't running. Add a .drp file from disk instead?"*

## Phase 4 — Restore (W7) and cleanup
- Rework `ResolveRestoreSnapshotDialog` (`resolve_dialogs.py:1463`) into two radio options, **Open a copy to look at** and **Roll back to this version**. Roll back = import + relink + save as the next version with the comment "Rolled back from vNNN".
- Rename the Lua utility scripts to match the vocabulary (`RESOLVE_UTILITY_SCRIPTS`, `resolve_scripts.py:1438`). The installer removes the old script names on reinstall.
- `ResolvePlugin.get_inspector_actions` (`plugins/resolve.py:31`): align the ids with the real actions, or leave it alone. No generic plugin-action dispatch.
- Docs: a "Resolve Free workflow" page that walks through W1–W8.

## Future: small-team support (not in this round)
The design above assumes one person at a time. For a small team (2–5 people sharing a project folder on a NAS or a synced drive), add these later in roughly this order. The data each step needs is already recorded by this plan.

1. **Staleness check on Open.** New per-machine `~/.obol/bridge/resolve/local_sync.json`, mapping link key → last working version saved or imported on this machine. On Open, if the latest working version came from another machine/user and is newer, warn: *"A newer version (v008 by Sam on WS-02) exists than your local project (last saved here as v006)."*
   - **[Use newer version]** imports it under the linked name and relinks. The local project is kept as `<name>_local_<date>`, because Resolve can't overwrite or rename projects through the API.
   - **[Open my local project]**
2. **Save Version guard.** Before saving, if someone else saved a newer version since this machine last synced, warn that saving would branch the history. Options: *[Save anyway]* (comment marks it as a branch) or *[Cancel]*.
3. **Checkout / edit lock.** An optional `RESOLVE_CHECKOUT` ledger event (user, machine, time) set by Open and cleared by an explicit "Done editing" or a timeout. Other users see "Being edited by Sam (since 10:42)" on the banner and get a read-only "Open a copy" by default. The lock is advisory and can be overridden with a confirmation.
4. **Per-user link details.** Resolve database names differ per machine ("Local Database" vs "Disk DB"). Keep project name and folder in the shared link, and move database name/type into a per-machine override in the hub settings, so one teammate's setup doesn't break another's.
5. **Shared Resolve database (optional).** If the team moves to a Resolve shared database (PostgreSQL on Studio, or a network Disk DB), the link points straight at it. Save Version stays the archive, and the staleness/lock steps become less important.
6. **Activity in the banner/history.** Show who saved each version (`user`/`machine` from `custom`) in the working-versions list and the Restore dialog.

## Critical files
- `src/obol/plugins/resolve_bridge.py`: launch guard, export navigation, pending expiry/result
- `src/obol/plugins/resolve_scripts.py`: Start Bridge / Link This Project / Save Version scripts, pending expiry/result
- `src/obol/plugins/resolve_installer.py`: auto-start (if the spike passes), renamed script list, install status
- `src/obol/plugins/resolve_snapshot.py` (new): Save Version service
- `src/obol/core/workspace.py`: shared next-version helper, `custom` in ledger, binding key
- `src/obol/gui/app.py`: single Open in Resolve flow, waiting banner, last-saved indicator, missing/stale choosers, unlink menu items
- `src/obol/gui/resolve_dialogs.py`: Link dialog redesign, link-mode picker, Restore options, publish default
- `src/obol/cli/main.py`: `resolve ui --mode link`, `resolve save-version`, `resolve register-version`

## Verification
- **Unit/integration** (`tests/test_resolve_integration.py`, reusing `_MockResolveApp` and the fake-Lua-daemon thread pattern at `:323-408`):
  - Save Version service: navigates to the linked folder, disk-aware version (stray `working/v005` → v006), `custom` (incl. machine/user) in the bundle and ledger, auto-link.
  - `register-version` CLI round trip with a context file.
  - Open flow:
    - fake daemon comes online after a delay → banner reaches "open"
    - a `missing` result → chooser, with import as the default
    - a stale `pending_open` (older than 10 min) is ignored
    - Resolve already running → no relaunch
  - Link dialog:
    - the default selection follows bridge state
    - each option produces the right link and bridge calls
    - offline Create stages `create_if_missing`
    - a name collision offers link-existing
  - Bindings: composite key, and old name-only keys still resolve.
  - Unlink: clears the link, logs an event, removes the binding. The Resolve project and `.drp` files are untouched. Change link… records both events.
  - Restore: "copy" leaves the link unchanged; "roll back" relinks and creates the next version with the right comment.
  - Publish dialog default → `drp_snapshot` plan + `source_working_version`.
- Run `pytest tests/test_resolve_integration.py tests/test_project_management.py`.
- **Manual on Resolve Free:** walk through W1–W8 end to end. Check:
  - no extra clicks in Obol after **Open in Resolve**
  - `working/vNNN/*.drp` with metadata after every Save Version
  - a publish references its working version
  - deleting the project in Resolve → Open restores it from the latest version
  - Unlink keeps everything on disk and in Resolve
