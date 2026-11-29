# 3-Pane PySide6 Desktop GUI & CLI Reference

This document describes the architecture of the PySide6 Desktop GUI (`src/obol/gui/`) and the command-line interface (`src/obol/cli/main.py`).

---

## 1. Desktop GUI Architecture (`src/obol/gui/`)

### A. Main Window Layout (`ObolMainWindow` in `src/obol/gui/app.py`)

`ObolMainWindow` is assembled from mixins so each concern lives in its own module:

| Module | Contents |
|---|---|
| `app.py` | Window construction, shortcuts, status bar, project/component loading, Triad refresh, settings dialogs, `launch_gui` |
| `window_inspector.py` | Inspector pane: selection helpers, context-aware actions, metadata editing and copy/paste |
| `window_triad_actions.py` | Add component, version up, ingest, new asset/deliverable, publish, launch, double-click, open/delete |
| `window_dcc.py` | Background DCC status polling, Exchange Bar, send/export, REAPER / Resolve / FilmCraft actions |
| `window_context_menus.py` | Right-click menus for the component tree and the Triad lists |
| `publish_target_form.py` | `PublishTargetForm` / `ExistingFilesPicker` shared by the DCC export dialogs |
| `status_poller.py` | `BackgroundPoller` (one job at a time on a worker thread) |

When patching in tests, patch names in the module that uses them (e.g. `obol.gui.window_triad_actions.SmartIngestDialog`).
To keep day-to-day navigation effortless and clutter-free, the main window uses a **Minimalist Top Header Bar + Central Stack (Welcome Screen / 3-Pane Splitter) + Bottom Status Bar**:

1. **Top Header Bar (`QFrame#TopBar`)**:
   - **Left (Project Navigation)**: Obol icon & wordmark, `project_combo` (searchable dropdown switcher), `New Project` (`Ctrl+N`; its arrow menu also has `Open Existing Project Folder…`), and `Projects` (Project Manager, `Ctrl+Shift+P`).
   - **Right (Workflow & Studio Settings)**:
     - `Fast Drop: OFF` / `Fast Drop: ON` toggle button (highlighted in amber when `ON`). When `OFF`, dropping or ingesting opens the corresponding staging/naming dialog (`IngestWorkingDialog`, `SmartIngestDialog`, or `PublishDeliverableDialog`). When `ON`, dropped files ingest/publish immediately with auto-routed defaults.
     - `Credits`: Opens `CreditsReportDialog`.
     - `Refresh` (`F5`): Runs `Reconciler.reconcile_project()` to pick up external disk changes and refreshes the UI.
     - `Settings` menu: `Auto-Save Inspector Metadata` (ON by default), `3-Tier Templates...`, `Software Seed Templates...`, `Software Profiles...`, `DCC Integrations...`, `Change Client Workspace Root...`, `Keyboard Shortcuts...`, and `Open Global Hub Folder (~/.obol)`. The Project Manager lives on the top-bar `Projects` button and the Vault status pill.

2. **Bottom Status Bar (`QFrame#StatusBar`)**:
   - Clickable `Root: <folder>` quick selector, transient status messages colored by level (info, `✓` success in green, `⚠` warning in amber, `✗` error in red; warnings/errors stay longer), single unified clickable `DCC` pill (with live per-DCC breakdown tooltip; opens `IntegrationsManagerDialog`), and clickable `Vault` status pill (`Standalone Local` / `Vault Online` / `Vault Offline`; opens `ProjectAndVaultManagerDialog`).

3. **Zero-Project Welcome Screen (`central_stack` page 0)**:
   - When no project is loaded, displays an onboarding card explaining the Triad workflow with `+ Create New Project`, `Register Existing Project Folder...`, and `Projects & Vault...` buttons.

4. **Pane 1 (Left) — Hierarchical Component Tree & Search (`self.component_tree`)**:
   - Renders multi-level component paths (`song_1/arrangement`, `song_1/mixing`) as collapsible group folders (`song_1/`) alongside their muted monospace bound software key (`reaper`, `krita`, `blender`).
   - Includes a live `Filter components…` search bar (`Ctrl+F`) and `+` button (`AddComponentDialog`, `Ctrl+Shift+N`), plus right-click context menu. Clicking a group folder displays a clean **Group Overview** card in Pane 2 listing its child components.

5. **Pane 2 (Center) — Component Context Header + Tabbed Triad Workspace (`self.triad_tabs`)**:
   - **Component Context Header**: Clickable component breadcrumb (`song_1 / arrangement` → opens Explorer), inline `App:` Bound Software selector with executable status badge, and `···` overflow menu (`Open Component Folder`, `Copy Component Path`, `Capture as Component Template...`, `Delete Component...`).
   - Powered by `DropTreeWidget` (`src/obol/gui/drop_widgets.py`) with `dragActive` drop-zone highlighting, painted empty-state drop cards, and tab-bar hover auto-switching (~350 ms hover switches tabs mid-drag):
   - **Tab 0 (`Working`)**: Searchable (`Filter working versions…`) multi-column table (`Version` | `Primary File` | `Created` | `Note`) with instant `Version Up` (`Ctrl+U`, no modal prompt; the button reads `Version Up from vNNN` when an older version is selected, because it branches from the selection) and `Ingest File…`. Double-click launches that exact working version (for Resolve components it always opens the linked Resolve project; restoring an older `.drp` is a context-menu action).
   - **Tab 1 (`Repo Assets`)**: Horizontal `QSplitter` Master–Detail layout with inline `Filter assets…` search bar, `New Asset` (validated name with a live `repo/<path>/` preview), `Ingest…` (opens the file picker first, then the pre-filled ingest dialog), and multi-selection version list supporting drag-out and double-click to open. Double-clicking an asset opens its latest version.
   - **Tab 2 (`Published`)**: Horizontal `QSplitter` Master–Detail layout with inline `Filter deliverables…` search bar, `New Deliverable`, `Publish…` (`Ctrl+P`; file picker first), and the two manual-export steps as buttons (`① Export Folder` creates and opens the next `vNNN/` folder, `② Register Exports` registers what you rendered into it) alongside the expandable release tree. Double-clicking a deliverable or release opens its folder.
   - **Drops**: Files *and folders* can be dropped on any Triad list; folders are expanded to their files (hidden files and OS clutter skipped). Dropping files on the component tree shows a hint, since the tree only reorders.
   - **Dedicated DCC Exchange Bar (`QFrame#DccExchangeBar`)**: Docked cleanly at the bottom of Pane 2 below the Triad tabs with a **Target DCC** dropdown (`Auto → <Live DCC> ●` or pinned DCC), **Send Mode** dropdown (remembers your preferred insert mode per DCC), **`→ Send to <DCC>`** button (`Ctrl+D`), **`← Export (<DCC>)…`** button, and **`↻`** live status refresh button.
   - **Send to DCC browser (`DCCSendBrowserDialog` in `send_browser_dialog.py`)**: a non-modal window (Exchange Bar **Browse…**, `Ctrl+Shift+D`, or `Ctrl+D` with nothing selected / on the Working tab) listing every repo asset and published deliverable in the **whole project**, grouped Component → Asset/Deliverable → versions → files. The current component is listed first and expanded; **Latest only** (default) hides older versions; filter by search text, scope and file type. Selecting a component or asset sends the latest version of everything under it; a version sends all its files. Send with the button, `Enter` or a double-click, or drag files out. Target/pin is shared with the Exchange Bar, and each component's files are sent with that component's context (e.g. Resolve bin `Obol/<component>`). It rescans when reactivated after project changes.

6. **Pane 3 (Right) — Scrollable, Action-First, Context-Aware Inspector**:
   - Wrapped in a frameless `QScrollArea` and strictly scoped to the active Triad tab (`Working Version`, `Repo Asset`, or `Published`):
     - **Selection Summary & Context Badge**: Shows item name, lineage/usage/hash, and live metadata save state (`✓ Saved` / `● Unsaved`).
     - **Action-First Controls**: Primary `Open <Selected>` button at the top, followed strictly by tab-relevant actions (`Version Up + Open`, `Increment Save`, `Publish from vNNN...`, `Scan & Collect`, `Update REAPER Media / MIDI...`, `Save as Seed Template...` on Working; `+ Ingest New Version…` and `Convert / Derive…` on Repo; `+ Attach More Files…` and `Convert / Derive…` on Published). Right-clicking any compatible Repo or Published file also exposes a **Convert / Derive** submenu (`Ctrl+Shift+T`) backed by FFmpeg.
     - **Metadata Form (Auto-Save by Default)**: Edits `Tags`, `Note`, and dynamic **Custom Fields** (key + value pairs with autocomplete) across all tabs, plus `Author` / `Source` / `URL` (with 1-click open) / `License` on Repo Assets. Includes **Copy & Paste Metadata** (`Ctrl+Shift+C` / `Ctrl+Shift+V` and context menus, including multi-select and category-wide paste on Repo Assets). Automatically saves on edit pause or `Enter` / focus-out when `Auto-Save Inspector Metadata` is enabled (or via `Save Metadata (Ctrl+S)` when disabled).
     - **History**: Collapsible list of the component's recent ledger events (versions, ingests, publishes, metadata edits, deletes), newest first.
     - **Utility & Danger Footer**: `Folder`, `Copy Path`, Vault `Check Out` / `Offload` (when `VaultStatus.ONLINE`), and `Delete`.

7. **Keyboard Shortcuts** (the `Ctrl+/` dialog is generated from the same table that registers them, `ObolMainWindow._shortcut_table()`):
   - `Ctrl+N` New Project • `Ctrl+Shift+P` Project Manager • `Ctrl+Shift+N` Add Component • `Ctrl+U` Instant Version Up • `Ctrl+Shift+S` REAPER Increment Save • `Ctrl+I` Ingest into active tab • `Ctrl+P` Publish • `Ctrl+Shift+T` Convert / Derive Representation… • `Ctrl+D` Send selected Repo/Published media via DCC Exchange Bar (opens the browser if nothing is selected) • `Ctrl+Shift+D` Send to DCC browser • `Ctrl+M` DCC Media Manager • `Ctrl+S` Save Inspector Metadata • `Ctrl+Shift+C` / `Ctrl+Shift+V` Copy / Paste Metadata • `Ctrl+F` Focus active filter • `F5` Refresh • `Delete` Delete focused item • `Ctrl+/` Shortcuts • `Alt+Up` / `Alt+Down` Reorder component (tree).

8. **Responsiveness, Errors & Remembered State**:
   - DCC bridge status, integration health and send targets are polled on a background thread (`gui/status_poller.py`): every 3 s while the window is active, 15 s otherwise; integration reports are cached for 60 s.
   - File copies and bridge calls (version up, ingest, publish, create component/project, collect media, credits, Resolve Save Version, REAPER increment save, project delete) run off the UI thread via `run_with_busy_state` with a busy cursor and `n/total` progress in the status bar.
   - Unexpected errors show a dialog with a copyable traceback and are appended to `~/.obol/logs/gui_errors.log`. Dialog validation is shown inline instead of in pop-ups.
   - Remembered per user: window/splitters, last tab, last component per project, collapsed groups, and per-dialog options and size (export method, insert/update modes, copy/move, keep-names, component template).
   - Combo boxes (project, `App:`, DCC target/mode) ignore the mouse wheel unless focused; changing a component's `App:` asks first when it already has versions.

9. **Glossary (labels used across the GUI)**:
   - **Component** → **Working version** (`working/vNNN`).
   - **Repo Asset** (optionally in a category, e.g. `audio/lead_vocal`) → **Asset version** (`repo/<asset>/vNNN`).
   - **Deliverable** (e.g. `main`, `stems`) → **Release** (`published/<deliverable>/vNNN`).
   - Every free-text note field is labelled **Note**; version pickers are **Target Version** with `New Release (vNNN)` / `Add to existing vNNN/`; media version-switch buttons are **Apply Version Changes**.

---

### B. Dialogs (`src/obol/gui/dialogs.py`)
- **`AddComponentDialog` ("Add Triad Component")**:
  - Path field (auto-prefixed when a group folder is selected), Component Template dropdown with live software/seed summary, optional Bound Software override, **Initial Seed Template** selector (defaulting to `Auto` via Project $\rightarrow$ Root $\rightarrow$ Global cascade, or selecting any specific named template/version), and initial `working/v001` seed toggle.
- **`NewProjectWizardDialog` ("Create New Project")**:
  - Left side: Project Name, optional Project Code, Client Root Path picker (with live destination path preview, `Root Seeds...` button, and `"Remember as default Client Workspace Root"` checkbox), Tier-1 Project Template selector (with template description and inline `Configure Templates...` button), Tier-2 Component Template selector, Tier-3 Working Seed selector (reactively updated for the selected Client Root), and custom component adder (`+ Add`, `Apply to Selected`, `Remove`). Per-component overrides are persisted when creating the project.
  - Right side: Live interactive `QTreeWidget` preview of the folders and initial `v001` seed files that will be generated.
- **`TemplateManagerDialog` ("3-Tier Template Manager")**:
  - **Tab 1 (`1. Project Hierarchy Templates`)**: Create, edit, delete, or capture (`Capture Active Project`) Tier-1 project templates.
  - **Tab 2 (`2. Component / Task Templates`)**: Create, edit, delete, or capture (`Capture Active Component`) Tier-2 component templates (bound software, default seed file, and `repo/` category routing rules).
  - **Tab 3 (`3. Software Seed Templates`)**: Scope-aware (`Client Workspace Root`, `Active Project`, `Global`) 3-pane manager for named, versioned per-software templates (`v001`, `v002`, ...), `Set Default` / `Inherit (Clear)`, `Default Version` selector (`Always Latest` vs `Pin vNNN`), `Version Up & Open`, `Open in App`, and `SaveSeedTemplateDialog`.
  - **Tab 4 (`4. Legacy Seed Files`)**: Manage legacy flat seed files in `~/.obol/templates/files/` and migrate them into scoped, versioned seed templates.
- **`ProjectAndVaultManagerDialog` ("Project Manager")**:
  - `Active` / `Archived` / `All` filters and a search box over registered projects (highlights the active `★` project, double-click to open). Action bar: `Open`, `Archive` / `Un-archive`, `Open Folder`, a `Vault` menu (`Backup`, `Archive && Offload Media`, `Check Out` — shown when the vault is online; offload asks for confirmation), and `Delete…` (`Unregister Only (Keep Files)` vs `Delete Files from Disk`, runs in the background). A collapsible storage panel manages the **Client Root (Local)** and optional **Server Vault**. Footer: `New Project...`, `Register Existing Folder...`.
- **`NewSlotDialog`**:
  - Small validated form used by `New Asset` / `New Deliverable`: shows the folder that will be created (names are slugified) and blocks empty or duplicate names inline.
- **`SmartIngestDialog`**:
  - Name-first Repo ingest modal supporting both single-file (`Name` + optional `Category`, live `repo/` target preview, `Browse...` or dialog-level drag-and-drop) and multi-file batch table mode (`Source File`, `Name`, `Category`, `Target Version`), plus `Author`, `Source`, `License`, `Tags`, and `Comment`.
- **`IngestWorkingDialog`**:
  - Confirms external working file(s) or folder bundles dropped onto `working/` (`Rename primary file to component convention`, `copy`/`move` mode, `Version Note`, and `Tags`).
- **`PublishDeliverableDialog`**:
  - Multi-file-type deliverable staging modal featuring editable `Deliverable Name`, `Source Working Version` binding, `New Release` vs. `Add to existing vNNN/` selector, expected format chips (`WAV`, `MID`, `MP3`, etc.), a drag-and-drop `DropTableWidget` staging table with per-file `Output Label` and live target path preview, and `Keep original filenames` toggle.
- **`SoftwareSettingsDialog`**:
  - Visual editor for `SoftwareProfile` entries with `+ New Profile`, `Browse...` + `Auto-Detect` executable picker with disk verification hint, `DCC Integrations...` shortcut, friendly `VersionUpStrategy` labels, `extensions`, `ignore_patterns`, `lock_previous_versions`, and `plugin`.
  - **Application icons** (`src/obol/gui/software_icons.py`): a live 32px preview next to the executable shows the icon used across the GUI. Icons resolve in order: optional `Icon` override (`.ico/.png/.svg/.exe`, CLI `obol software set KEY --icon PATH`) → the configured executable's embedded icon → the OS file-type icon of the file being opened → the default play glyph. The icon appears on the Inspector **Launch** button, the `App:` selector, the Working-list `Open vNNN` menu item, the Software Profiles list, and the New Component `Bound Software` combo.
- **`IntegrationsManagerDialog` (`src/obol/gui/integrations_dialog.py`)**:
  - Unified master-detail **DCC Integrations Manager** (`⚙ Settings → DCC Integrations...` or bottom-bar `DCC` pill) showing live connection status, config-drift/health diagnostics (`✓` / `⚠` / `✗`), `Install / Update All Detected`, `Test Connection`, `Launch App`, quick folder links, quick-start guides, and Resolve project-to-component bindings management.
- **`ReaperOpenDialog` / `ReaperImportDialog` / `ReaperExportPublishDialog` (`src/obol/gui/reaper_dialogs.py`)**:
  - Focused REAPER companion dialogs launched either directly from REAPER Actions (`obol reaper ui --mode open|import|update|publish|setup`; `setup` opens the DCC Integrations Manager) or from Obol's GUI (DCC bar `Export…`, Working-row `Import Assets into REAPER…`, inspector `Update REAPER Media / MIDI…`), supporting live `.rpp` tab opening, `repo/` + cross-component `published/` media import & session take version updating (`v001 → v002`), hybrid direct/native rendering into `published/`, and 1-click Lua ReaScript installation.
- **`ResolveImportDialog` / `ResolveExportPublishDialog` / `ResolveProjectLinkDialog` / `ResolveRestoreSnapshotDialog` / `ResolveLinkThisProjectDialog` / `ResolveLinkedProjectsPickerDialog` (`src/obol/gui/resolve_dialogs.py`)**:
  - `ResolveProjectLinkDialog` is the guided **Link** dialog: one pre-selected default ("Use the open project" or "Create new project `<name>`"), the rest under **Other options ▸** (pick from the Resolve library, import a `.drp`) and **Advanced ▸** (database, folder, seed). One button: **Link & Open**. See section 3.
  - `ResolveRestoreSnapshotDialog` is **Restore**: *Open a copy to look at* or *Roll back to vNNN*.
  - `ResolveLinkThisProjectDialog` (`obol resolve ui --mode link`, run by *Obol - Link This Project* inside Resolve) links the open Resolve project to any component; the older picker (`--mode projects`) lists linked projects.
  - Focused DaVinci Resolve companion dialogs (Free & Studio compatible) for loading `repo/` and cross-component `published/` media into Resolve's Media Pool (with bin targeting, timeline append, and Media Pool clip version updating), exporting/publishing renders, Quick Exports, Deliver staging and stills (with **Save Version first** on by default), and 1-click script installation.
- **`FilmCraftImportDialog` / `FilmCraftExportPublishDialog` (`src/obol/gui/filmcraft_dialogs.py`)**:
  - Import repo/published media into a FilmCraft `.fcproj` bin and export/publish media, stills or interchange files (presets and sequences are listed in the background via the FilmCraft CLI or live bridge).
- **`DCCMediaManagerDialog` (`src/obol/gui/media_manager_dialog.py`, `Ctrl+M`)**:
  - Inspect media loaded in a DCC session or file, see what is outdated, and version media up/down or to latest.
- **`ShortcutsDialog` (`Ctrl+/`)**: Lists every window shortcut.
- **`CreditsReportDialog`**:
  - Searchable/filterable table of `ObolWorkspace.generate_credits_report()` with `Used In` column, amber highlights on `Unspecified` / `Temp` licenses, `Copy Credits (Markdown)`, and `Export CSV...`.

---

### C. Dark Theme, Drop-Zone Highlights & SVG Icons (`src/obol/gui/theme.py`)
> [!WARNING]
> **Windows Native Style Pitfall in Qt/PySide6**:
> On Windows, Qt's default `"windowsvista"` style draws native black tree branch expand/collapse arrows and white `QHeaderView` backgrounds when custom QSS dark backgrounds are used.
>
> To prevent dark-on-dark chevrons and white-on-white headers, `apply_studio_dark_theme()` in `src/obol/gui/theme.py`:
> 1. Sets `app.setStyle("Fusion")` and applies a complete dark `QPalette` (guarded once per `QApplication` instance so opening dialogs or multiple windows stays fast).
> 2. Generates high-contrast SVG chevron icons (`chevron_right.svg` in `#e4e4e7` and `chevron_down.svg` in `#60a5fa`) in `%TEMP%/obol_gui_icons/` and binds them to `QTreeView::branch` and `QComboBox::down-arrow`.
> 3. Explicitly styles `QHeaderView::section` with a `#1f1f23` dark surface and `#d4d4d8` text, `[dragActive="true"]` drop highlights, `#DccExchangeBar` and dark `QMenu` popups, `#DangerButton` delete buttons, compact `#DropHint` captions, and `#FormatChipActive`/`#FormatChipIdle` deliverable badges.

---

## 2. Command-Line Interface Reference (`src/obol/cli/main.py`)

All CLI commands can be invoked via `python -m obol.cli.main <command>` (or `obol <command>` when installed via `pip install -e .`):

```powershell
# Client Workspace Root (Remembered in ~/.obol/config.toml)
obol root show
obol root set D:\pROD\the_wkly

# Project Creation & Management
obol init <name> [--path <dir>] [--template simple_media|music_album|single_track] [--code <code>]
obol project create <name> [--template ...]
obol project list
obol project register <existing_project_path>

# Component (Task) Management
obol task create <component_path> [-p <project>] [--template reaper_daw|blender_3d|krita_art|generic_media]
obol task list [-p <project>]

# Working File Versioning, Ingest & Reaper Media Collection
obol work up <component_path> [-p <project>] [-m "Version comment"] [--strategy clone_primary_file|clone_entire_folder|copy_with_sidecars|from_seed_template]
obol work ingest <file_or_dir>... -t <component_path> [-p <project>] [-m "Version comment"] [--keep-name]
obol work open <component_path> [-p <project>] [-v <version_num>]
obol work scan <component_path> [-p <project>] [--collect]

# Version-Controlled Repo Ingestion & Provenance Credits
obol ingest <file_path> --task <component_path> [-p <project>] [--asset <subpath>] [--author "..."] [--source "..."] [--url "https://..."] [--license "..."] [--tag <tag>] [-m "comment"] [--meta key=val]
obol credits [-p <project>]

# Publishing Named Multi-File Deliverables
obol publish <file1> [<file2> ...] --task <component_path> [-p <project>] [--name main|stems|...] [--from-working <ver_num>] [--into-version <pub_ver>] [--keep-names] [-m "comment"]

# Converting / Deriving Representations (FFmpeg)
obol derive ops [--ext .mp4] [--json]
obol derive run -t <component_path> (--from-repo <asset> | --from-publish <deliverable>) --op <op_id> [-p <project>] [--version <ver>] [--file <name>] [--opt key=val] [--to same-release|published|repo] [--target-task <component_path>] [--deliverable <name>] [--into-version <ver>] [--label <tag>] [--asset <subpath>] [-m "Note"] [--tag <tag>] [--json]

# Deleting Versions, Named Repo Assets/Deliverables, Components & Projects
obol delete working <component_path> -v <ver_num> [-p <project>]
obol delete repo <asset_path> -t <component_path> [-v <ver_num>] [-p <project>]
obol delete publish <deliverable_name> -t <component_path> [-v <ver_num>] [-p <project>]
obol delete component <component_path> [-p <project>] [--keep-files]
obol delete project <name_or_code> [--delete-files]

# 3-Tier Templates, Scoped Software Seeds & 2-Tier Software Profiles
obol template list
obol template capture <source_path> --name <template_name> --tier project|task|file
obol seed list [--software reaper] [--scope client_root|project|global|all] [--root <dir>] [-p <project>] [--json]
obol seed resolve <software> [--root <dir>] [-p <project>] [--override <spec>] [--json]
obol seed add <source_path> --software reaper [--name default] [--scope client_root|project|global] [--root <dir>] [-p <project>] [--set-default] [--pin-version]
obol seed version-up --software reaper [--name default] [--scope client_root|project|global] [--root <dir>] [-m "Note"] [--pin-version] [--open]
obol seed set-default --software reaper [--name <tpl_name>] [--version <N|latest>] [--clear] [--scope client_root|project|global] [--root <dir>]
obol seed delete --software reaper --name <tpl_name> [--version <N>] [--scope client_root|project|global] [--root <dir>]
obol software list
obol software set <key> --name "Display Name" --exe "C:\path\to\app.exe" --ext .ext --strategy clone_primary_file

# Optional SMB / Filesystem Server Vault & Selective Checkout
obol vault connect \\NAS\ObolVault
obol vault status
obol vault disconnect
obol push <project> [--filter <glob>]
obol archive <project> [--filter <glob>]
obol checkout <project> [--filter <glob>]

# REAPER DAW Integration & ReaScript Bridge
obol reaper status [--resource-dir <dir>] [--json]
obol reaper install [--resource-dir <dir>] [--exe <path>] [--no-autostart] [--json]
obol reaper uninstall [--resource-dir <dir>] [--json]
obol reaper context --rpp <path> [--json]
obol reaper version-up --rpp <path> [-m "Note"] [--json]
obol reaper collect --rpp <path> [--json]
obol reaper prepare-publish --rpp <path> [--name main] [--into-version <ver>] [--json]
obol reaper sync-publish --rpp <path> --name main --version <ver> [-m "Note"] [--json]
obol reaper ui --mode open|import|publish|setup [--rpp <path>]

# DaVinci Resolve Integration & Media Pool / Publish Bridge
obol resolve status [--scripts-dir <dir>] [--json]
obol resolve install [--scripts-dir <dir>] [--exe <path>] [--auto-start-bridge | --no-auto-start-bridge] [--json]
obol resolve uninstall [--scripts-dir <dir>] [--json]
obol resolve link -p <project> -t <component_path> [--resolve-project <name>] [--database <db>] [--folder <path>] [--unlink] [--json]
obol resolve open -p <project> -t <component_path> [--create-if-missing] [--no-launch] [--json]
obol resolve save-version -p <project> -t <component_path> [-m "Note"] [--on-mismatch error|switch|current] [--json]
obol resolve snapshot ...                       # old name of save-version (same options)
obol resolve register-version --drp <file> --context-file <json> -p <project> -t <component_path> [-m "Note"] [--copy] [--json]
obol resolve restore -p <project> -t <component_path> [--version <ver>] [--rollback] [--as-name <name>] [--folder <path>] [--json]
obol resolve bind --resolve-project <name> -p <project> -t <component_path> [--json]
obol resolve prepare-publish -p <project> -t <component_path> [--name main] [--into-version <ver>] [--json]
obol resolve sync-publish -p <project> -t <component_path> --name main --version <ver> [--from-working <ver>] [-m "Note"] [--json]
obol resolve ui --mode import|publish|setup|projects|link [--context-file <json>] [--result-file <json>]

# Unified DCC Integrations Manager
obol integrations status [--no-studio-api] [--json]
obol integrations install [reaper|resolve] [--all] [--target-dir <dir>] [--exe <path>] [--no-autostart] [--json]
obol integrations uninstall reaper|resolve [--target-dir <dir>] [--json]
obol integrations ui [--dcc reaper|resolve]

# Launch 3-Pane Desktop GUI
obol gui [-p <project>] [-c <component_path>]
```

---

## 3. DaVinci Resolve (Free) Workflow

Resolve keeps projects in its own Project Library database, not as files. Obol therefore stores a **link** from a component to one Resolve project, and archives the project as `.drp` files in `working/vNNN/`. With Resolve Free there is no external scripting API: Obol can only talk to Resolve while the **Obol Bridge** script runs inside it.

| Word | Meaning |
|---|---|
| **Open in Resolve** | The one primary button: links (first time), launches Resolve, waits, opens the project |
| **Link** | The saved pointer from a component to one Resolve project (`database` / `folder` / `name`) |
| **Obol Bridge** | The Obol script running inside Resolve: menu item **Workspace → Scripts → Obol - Start Bridge** |
| **Save Version** | Export the Resolve project as `.drp` into the next `working/vNNN/` |
| **Restore** | Bring back an older saved version |

Resolve menu scripts installed by Obol: *Obol - Start Bridge*, *Obol - Stop Bridge*, *Obol - Link This Project*, *Obol - Save Version*, *Obol - Load Media into Media Pool*, *Obol - Export and Publish* (also on the Deliver page), *Obol - Open Obol Studio*. Reinstalling removes the old names (*Live Bridge*, *Open Linked Project*, *Snapshot Working .drp*).

**W1. First time on a machine.** Click **Open in Resolve** on a Resolve component. If the scripts aren't in Resolve yet, Obol says *"Obol needs to add a few scripts to Resolve (one time)"* → **Install** (restart Resolve if it was already running).

**W2. New edit.** Create a component from the `resolve_video` template (Obol offers *Open in Resolve now*), or click **Open in Resolve**. The Link dialog opens with **Create new project `<code>_<component>`** in folder `Obol/<project code>` pre-selected → **Link & Open**. Obol launches Resolve (never twice) and the banner shows **Waiting for Resolve…**. In Resolve run **Workspace → Scripts → Obol - Start Bridge** once per session; the project is created and opened, and the banner shows **✓ `<name>` open in Resolve**. **Cancel** on the banner (or a 5-minute timeout) drops the queued request; the bridge also ignores requests older than 10 minutes.

**W3. Already cutting in Resolve.** With the bridge running, **Open in Resolve** on an unlinked component pre-selects **Use the open project `<name>`**. Or, inside Resolve: **Workspace → Scripts → Obol - Link This Project** → pick the component (Resolve components first, with search).

**W4. Daily work.** **Open in Resolve** focuses / switches / launches as needed. **Save Version** is on the banner, the Working tab (`Ctrl+U`), the right-click menus and inside Resolve (*Obol - Save Version*); each run writes `working/vNNN/<component>_vNNN.drp` with `resolve_project/database/folder/timeline` and `machine/user` metadata. Numbering is disk-aware (a stray `working/v005/` makes the next save `v006`). The banner shows **Last saved: vNNN · 2h ago** and turns amber when the linked project is open and the last save is older than `resolve_save_reminder_minutes` (hub config, default 60). Obol never auto-saves. If Resolve has another project open, Obol asks: *Switch to `<linked>` and save* or *Save `<open project>` instead*. Offline it offers to add a `.drp` from disk.

**W5. Publish.** *Export & Publish* has **Save Version first** ticked by default; the published version records that working version as `source_working_version`.

**W6. Project missing** (new PC, reinstall, deleted project). **Open in Resolve** finds the link but not the project and offers **Import latest saved version (vNNN, age) & Open** as the default, plus *Create Empty Project & Open* and *Link Different Project…*.

**W7. Restore.** Right-click a working version → **Restore vNNN…**: *Open a copy to look at* (imports `<name>_vNNN`, nothing changes in Obol) or *Roll back to vNNN* (imports a new project, relinks the component to it and saves it as the next version, comment "Rolled back from vNNN"; the old project stays in Resolve).

**W8. Unlink / change link.** In the component right-click menu, the Working-row menu, the banner **⋯** menu and the Link dialog. Unlink only removes the link in Obol — the Resolve project and every saved `.drp` are kept. *Change Link…* unlinks and reopens the Link dialog (cancel restores the old link).

**Experimental: auto-start the Obol Bridge.** `DCC Integrations → DaVinci Resolve → "Auto-start Obol Bridge when Resolve opens (experimental)"` (or `obol resolve install --auto-start-bridge`) installs `Fusion/Scripts/Obol_AutoStart.scriptlib`, which asks Fusion to run *Obol - Start Bridge* at startup. **This is unverified on Resolve Free** — Resolve may not run `.scriptlib` files at startup, or the bridge loop may block. The script writes `~/.obol/bridge/resolve/autostart_marker.json` every time it runs, and the *Auto-Start Bridge (experimental)* health row shows whether it ever ran. If it doesn't work, untick it and reinstall (or `--no-auto-start-bridge`); the manual *Obol - Start Bridge* flow is the default and works either way.

