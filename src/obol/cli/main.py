"""Obol Command-Line Interface (pure Python argparse implementation)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

from obol.core.hub import ObolHub
from obol.core.models import SoftwareProfile, TemplateScope, VersionUpStrategy
from obol.core.storage import discover_project_components, load_component_snapshot
from obol.core.sync import SyncEngine
from obol.core.workspace import ObolWorkspace


def _resolve_project_root(hub: ObolHub, project_arg: Optional[str]) -> tuple[str, Path]:
    if project_arg:
        entry = hub.get_project(project_arg)
        if not entry:
            raise SystemExit(f"Error: Project '{project_arg}' is not registered.")
        return entry.name, Path(entry.local_path)

    cwd = Path.cwd().resolve()
    for candidate in [cwd] + list(cwd.parents):
        if (candidate / ".obol" / "project.toml").is_file():
            entry = hub.register_project(candidate)
            return entry.name, candidate

    projects = hub.list_projects()
    if len(projects) == 1:
        return projects[0].name, Path(projects[0].local_path)
    raise SystemExit("Error: Could not detect active project. Pass -p / --project <name> or cd into a project folder.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="obol",
        description="Obol — Personal Media Production Pipeline & Multi-Project File Manager",
    )
    sub = parser.add_subparsers(dest="command")

    # obol init
    p_init = sub.add_parser("init", help="Initialize a new Obol project from a template")
    p_init.add_argument("name", help="Project name")
    p_init.add_argument("--path", help="Target directory (defaults to <client_root>/<name>)")
    p_init.add_argument("--template", default="simple_media", help="Tier-1 Project template (simple_media, music_album, single_track)")
    p_init.add_argument("--code", help="Short project code")

    # obol root
    p_root = sub.add_parser("root", help="View or set the remembered Client Workspace Root location")
    root_sub = p_root.add_subparsers(dest="root_cmd")
    root_sub.add_parser("show", help="Show the currently remembered Client Workspace Root")
    p_rset = root_sub.add_parser("set", help="Set and remember the Client Workspace Root directory")
    p_rset.add_argument("path", help="Directory path for local client projects")

    # obol project
    p_proj = sub.add_parser("project", help="Create, list, register, archive, or unarchive projects")
    proj_sub = p_proj.add_subparsers(dest="project_cmd")
    p_plist = proj_sub.add_parser("list", help="List registered local and vault projects")
    p_plist.add_argument("--all", action="store_true", help="Include archived projects")
    p_plist.add_argument("--archived", action="store_true", help="Show archived projects only")
    for create_alias in ("create", "new"):
        p_pnew = proj_sub.add_parser(create_alias, help="Create a new project in the Client Workspace Root")
        p_pnew.add_argument("name", help="Project name")
        p_pnew.add_argument("--path", help="Target directory (defaults to <client_root>/<name>)")
        p_pnew.add_argument(
            "--template",
            default="simple_media",
            help="Tier-1 Project template (simple_media, music_album, single_track)",
        )
        p_pnew.add_argument("--code", help="Short project code")
    p_reg = proj_sub.add_parser("register", help="Register an existing project directory")
    p_reg.add_argument("path", help="Path to existing project root containing .obol/")
    p_parch = proj_sub.add_parser("archive", help="Archive a project (hides it from active project lists)")
    p_parch.add_argument("name", help="Project name or code")
    p_parch.add_argument(
        "--offload",
        action="store_true",
        help="Also push to Server Vault and offload local media files (requires online Vault)",
    )
    p_punarch = proj_sub.add_parser("unarchive", help="Un-archive a project back to active status")
    p_punarch.add_argument("name", help="Project name or code")
    p_punarch.add_argument(
        "--checkout",
        action="store_true",
        help="Also check out files from Server Vault (requires online Vault)",
    )

    # obol task
    p_task = sub.add_parser("task", help="Create or list Triad Components (Tasks)")
    task_sub = p_task.add_subparsers(dest="task_cmd")
    p_tc = task_sub.add_parser("create", help="Create a new component triad at any depth (e.g. audio or song_1/mixing)")
    p_tc.add_argument("component_path", help="Relative component path (e.g. 'audio' or 'song_1/mixing')")
    p_tc.add_argument("-p", "--project", help="Project name or code")
    p_tc.add_argument("--template", default="reaper_daw", help="Tier-2 Task template (reaper_daw, blender_3d, krita_art, generic_media)")
    p_tc.add_argument("--software", help="Override bound software profile key")
    p_tc.add_argument("--seed", help="Override initial working seed template (seed:... spec, name, or filename)")
    p_tl = task_sub.add_parser("list", help="List all components in a project")
    p_tl.add_argument("-p", "--project", help="Project name or code")

    # obol work
    p_work = sub.add_parser("work", help="Manage working/ versions and software launches")
    work_sub = p_work.add_subparsers(dest="work_cmd")
    p_wup = work_sub.add_parser("up", help="Version up a component's working folder (v001 -> v002)")
    p_wup.add_argument("component_path", help="Component path")
    p_wup.add_argument("-p", "--project", help="Project name or code")
    p_wup.add_argument("-m", "--comment", default="", help="Version comment")
    p_wup.add_argument("--strategy", choices=[s.value for s in VersionUpStrategy], help="Override Version-Up strategy")

    p_wopen = work_sub.add_parser("open", help="Launch a working version in its bound software")
    p_wopen.add_argument("component_path", help="Component path")
    p_wopen.add_argument("-p", "--project", help="Project name or code")
    p_wopen.add_argument("-v", "--version", type=int, help="Specific version number (defaults to latest)")

    p_wscan = work_sub.add_parser("scan", help="Scan working file (e.g. Reaper .rpp) for external dependencies outside repo/")
    p_wscan.add_argument("component_path", help="Component path")
    p_wscan.add_argument("-p", "--project", help="Project name or code")
    p_wscan.add_argument("--collect", action="store_true", help="Auto-ingest external media into repo/ and relink working file")

    p_wing = work_sub.add_parser("ingest", help="Ingest external working file(s) or folder into the next working/vNNN/")
    p_wing.add_argument("files", nargs="+", help="Working file(s) or folder to ingest")
    p_wing.add_argument("-t", "--task", required=True, help="Target component path")
    p_wing.add_argument("-p", "--project", help="Project name or code")
    p_wing.add_argument("-m", "--comment", default="", help="Version comment")
    p_wing.add_argument("--keep-name", action="store_true", help="Keep original filename instead of renaming to component convention")

    # obol ingest
    p_ing = sub.add_parser("ingest", help="Ingest an external file into a versioned repo/ asset container")
    p_ing.add_argument("file", help="Path to external file to ingest")
    p_ing.add_argument("-t", "--task", required=True, help="Target component path (e.g. 'audio' or 'song_1/audio')")
    p_ing.add_argument("-p", "--project", help="Project name or code")
    p_ing.add_argument("--asset", help="Explicit asset sub-path inside repo/ (e.g. 'audio/lead_vocal' or 'midi/chords')")
    p_ing.add_argument("--author", default="", help="Original author / creator")
    p_ing.add_argument("--source", default="", help="Original source pack, session, or path")
    p_ing.add_argument("--url", default="", help="Reference or download URL")
    p_ing.add_argument("--license", default="", help="License or usage rights (e.g. CC-BY-4.0, Royalty-Free)")
    p_ing.add_argument("--tag", action="append", default=[], help="Tag (can be specified multiple times)")
    p_ing.add_argument("-m", "--comment", default="", help="Version comment")
    p_ing.add_argument("--meta", action="append", default=[], help="Custom metadata key=value")

    # obol publish
    p_pub = sub.add_parser("publish", help="Publish exported deliverable(s) into published/<name>/vNNN/")
    p_pub.add_argument("files", nargs="+", help="File(s) to publish")
    p_pub.add_argument("-t", "--task", required=True, help="Component path")
    p_pub.add_argument("-p", "--project", help="Project name or code")
    p_pub.add_argument("--name", default="main", help="Deliverable name inside published/ (default: main)")
    p_pub.add_argument("--from-working", type=int, help="Source working version number (defaults to latest)")
    p_pub.add_argument("--into-version", type=int, help="Append file(s) into an existing published version instead of bumping")
    p_pub.add_argument("--keep-names", action="store_true", help="Keep original filenames inside the release bundle")
    p_pub.add_argument("-m", "--comment", default="", help="Publish comment")

    # obol credits
    p_cred = sub.add_parser("credits", help="Generate project attribution & license report from repo/ assets")
    p_cred.add_argument("-p", "--project", help="Project name or code")

    # obol template
    p_tpl = sub.add_parser("template", help="List or capture 3-tier templates")
    tpl_sub = p_tpl.add_subparsers(dest="tpl_cmd")
    tpl_sub.add_parser("list", help="List available Project, Task, and Seed File templates")
    p_cap = tpl_sub.add_parser("capture", help="Capture an existing file, component, or project as a reusable template")
    p_cap.add_argument("source", help="Path to source file, component folder, or project root")
    p_cap.add_argument("--name", required=True, help="Template name")
    p_cap.add_argument("--tier", choices=["project", "task", "file"], required=True, help="Template tier")

    # obol seed
    p_seed = sub.add_parser("seed", help="Manage scoped, versioned software seed templates (Project -> Root -> Global)")
    seed_sub = p_seed.add_subparsers(dest="seed_cmd")

    p_slist = seed_sub.add_parser("list", help="List versioned seed templates across scopes")
    p_slist.add_argument("--software", help="Filter by software key (e.g. reaper, blender)")
    p_slist.add_argument("--scope", choices=["project", "client_root", "global", "all"], default="all", help="Scope filter")
    p_slist.add_argument("--root", help="Client Workspace Root override")
    p_slist.add_argument("-p", "--project", help="Project name or code")
    p_slist.add_argument("--json", action="store_true", help="Output JSON")

    p_sres = seed_sub.add_parser("resolve", help="Show which seed template resolves for a software")
    p_sres.add_argument("software", help="Software key (e.g. reaper, blender)")
    p_sres.add_argument("--root", help="Client Workspace Root override")
    p_sres.add_argument("-p", "--project", help="Project name or code")
    p_sres.add_argument("--override", help="Explicit seed override spec or name")
    p_sres.add_argument("--json", action="store_true", help="Output JSON")

    p_sadd = seed_sub.add_parser("add", help="Import a file or folder as the next version of a named seed template")
    p_sadd.add_argument("source", help="Path to starter file or folder bundle")
    p_sadd.add_argument("--software", required=True, help="Software key (e.g. reaper)")
    p_sadd.add_argument("--name", default="default", help="Template stream name (default: default)")
    p_sadd.add_argument("--scope", choices=["client_root", "project", "global"], default="client_root", help="Target scope")
    p_sadd.add_argument("--root", help="Client Workspace Root override")
    p_sadd.add_argument("-p", "--project", help="Project name or code (for project scope)")
    p_sadd.add_argument("-m", "--comment", default="", help="Version note")
    p_sadd.add_argument("--description", default="", help="Template stream description")
    p_sadd.add_argument("--tag", action="append", default=[], help="Tag (can be specified multiple times)")
    p_sadd.add_argument("--set-default", action="store_true", help="Set as default template for this software in scope")
    p_sadd.add_argument("--no-set-default", action="store_true", help="Do not auto-set as default template")
    p_sadd.add_argument("--pin-version", action="store_true", help="Pin this new version as the stream default")
    p_sadd.add_argument("--json", action="store_true", help="Output JSON")

    p_svup = seed_sub.add_parser("version-up", help="Clone an existing seed template version to v(N+1)")
    p_svup.add_argument("--software", required=True, help="Software key (e.g. reaper)")
    p_svup.add_argument("--name", default="default", help="Template stream name (default: default)")
    p_svup.add_argument("--from-version", type=int, help="Source version number (defaults to resolved/latest)")
    p_svup.add_argument("--scope", choices=["client_root", "project", "global"], default="client_root", help="Target scope")
    p_svup.add_argument("--root", help="Client Workspace Root override")
    p_svup.add_argument("-p", "--project", help="Project name or code (for project scope)")
    p_svup.add_argument("-m", "--comment", default="", help="Version note")
    p_svup.add_argument("--pin-version", action="store_true", help="Pin this new version as default")
    p_svup.add_argument("--open", action="store_true", help="Launch the new template version in its software")
    p_svup.add_argument("--json", action="store_true", help="Output JSON")

    p_sdef = seed_sub.add_parser("set-default", help="Set default template or pin default version for a software")
    p_sdef.add_argument("--software", required=True, help="Software key (e.g. reaper)")
    p_sdef.add_argument("--name", default="", help="Template stream name")
    p_sdef.add_argument("--version", help="Pin version number (e.g. 2) or 'latest' / '0' for Always Latest")
    p_sdef.add_argument("--clear", action="store_true", help="Clear scope default override so it inherits from parent")
    p_sdef.add_argument("--scope", choices=["client_root", "project", "global"], default="client_root", help="Target scope")
    p_sdef.add_argument("--root", help="Client Workspace Root override")
    p_sdef.add_argument("-p", "--project", help="Project name or code (for project scope)")
    p_sdef.add_argument("--json", action="store_true", help="Output JSON")

    p_sdel = seed_sub.add_parser("delete", help="Delete a seed template version or entire template stream")
    p_sdel.add_argument("--software", required=True, help="Software key (e.g. reaper)")
    p_sdel.add_argument("--name", required=True, help="Template stream name")
    p_sdel.add_argument("--version", type=int, help="Version number to delete (omit to delete entire stream)")
    p_sdel.add_argument("--scope", choices=["client_root", "project", "global"], default="client_root", help="Target scope")
    p_sdel.add_argument("--root", help="Client Workspace Root override")
    p_sdel.add_argument("-p", "--project", help="Project name or code (for project scope)")
    p_sdel.add_argument("--json", action="store_true", help="Output JSON")

    # obol software
    p_sw = sub.add_parser("software", help="List or configure software profiles and version-up strategies")
    sw_sub = p_sw.add_subparsers(dest="sw_cmd")
    sw_sub.add_parser("list", help="List configured software profiles")
    p_swset = sw_sub.add_parser("set", help="Add or update a software profile")
    p_swset.add_argument("key", help="Software key (e.g. reaper, blender, ableton, krita)")
    p_swset.add_argument("--name", help="Display name")
    p_swset.add_argument("--exe", default="", help="Executable path")
    p_swset.add_argument("--ext", action="append", default=[], help="File extension (e.g. .rpp)")
    p_swset.add_argument(
        "--strategy",
        choices=[s.value for s in VersionUpStrategy],
        default=VersionUpStrategy.CLONE_PRIMARY_FILE.value,
        help="Version-Up strategy",
    )
    p_swset.add_argument("--icon", default=None, help="Optional icon path (.ico/.png/.svg/.exe) shown in the GUI")

    # obol vault / push / archive / checkout
    p_vault = sub.add_parser("vault", help="Manage optional SMB / Network Server Vault connection")
    vault_sub = p_vault.add_subparsers(dest="vault_cmd")
    p_vconn = vault_sub.add_parser("connect", help="Connect a folder or SMB path as the Server Vault")
    p_vconn.add_argument("path", help="Path to Server Vault directory")
    vault_sub.add_parser("disconnect", help="Disconnect Server Vault and return to Standalone Local Mode")
    vault_sub.add_parser("status", help="Show Server Vault connection status")

    p_push = sub.add_parser("push", help="Backup (push) project or filtered paths to the Server Vault")
    p_push.add_argument("project", help="Project name or code")
    p_push.add_argument("--filter", action="append", default=[], help="Optional path glob filter (e.g. 'song_1/audio/**')")

    p_arch = sub.add_parser("archive", help="Push to Server Vault, verify SHA-256, and offload local media files")
    p_arch.add_argument("project", help="Project name or code")
    p_arch.add_argument("--filter", action="append", default=[], help="Optional path glob filter to selectively offload")

    p_co = sub.add_parser("checkout", help="Selectively check out project, component, repo asset, version, or file from Server Vault")
    p_co.add_argument("project", help="Project name or code")
    p_co.add_argument("--filter", action="append", default=[], help="Optional path glob filter (e.g. '*/repo/audio/lead_vocal/v002/*')")

    # obol delete
    p_del = sub.add_parser("delete", help="Delete a working/repo/published version, named repo/deliverable, component, or project")
    del_sub = p_del.add_subparsers(dest="delete_cmd")

    p_dp = del_sub.add_parser("project", help="Unregister a project (and optionally delete local/vault files)")
    p_dp.add_argument("name", help="Project name or code")
    p_dp.add_argument("--delete-files", action="store_true", help="Also delete the local project directory tree on disk")
    p_dp.add_argument("--delete-vault", action="store_true", help="Also delete the project copy on the Server Vault")

    p_dc = del_sub.add_parser("component", help="Delete a component triad and its metadata")
    p_dc.add_argument("component_path", help="Component path")
    p_dc.add_argument("-p", "--project", help="Project name or code")
    p_dc.add_argument("--keep-files", action="store_true", help="Keep component files on disk and only remove .obol metadata")

    p_dw = del_sub.add_parser("working", help="Delete a working version (working/vNNN/)")
    p_dw.add_argument("component_path", help="Component path")
    p_dw.add_argument("-v", "--version", type=int, required=True, help="Version number to delete")
    p_dw.add_argument("-p", "--project", help="Project name or code")

    p_dr = del_sub.add_parser("repo", help="Delete a named repo asset or a specific repo version")
    p_dr.add_argument("asset_path", help="Repo asset path (e.g. audio/lead_vocal)")
    p_dr.add_argument("-t", "--task", required=True, help="Component path")
    p_dr.add_argument("-v", "--version", type=int, help="Version number to delete (omit to delete entire named asset)")
    p_dr.add_argument("-p", "--project", help="Project name or code")

    p_dpub = del_sub.add_parser("publish", help="Delete a named deliverable or a specific published version")
    p_dpub.add_argument("deliverable_name", help="Deliverable name (e.g. main, stems)")
    p_dpub.add_argument("-t", "--task", required=True, help="Component path")
    p_dpub.add_argument("-v", "--version", type=int, help="Version number to delete (omit to delete entire deliverable)")
    p_dpub.add_argument("-p", "--project", help="Project name or code")

    # obol reaper
    p_reap = sub.add_parser("reaper", help="REAPER DAW bridge, ReaScript installer, and session helpers")
    reap_sub = p_reap.add_subparsers(dest="reaper_cmd")

    p_rstat = reap_sub.add_parser("status", help="Inspect REAPER integration & live bridge status")
    p_rstat.add_argument("--resource-dir", help="Override REAPER resource directory")
    p_rstat.add_argument("--json", action="store_true", help="Output JSON")

    p_rinst = reap_sub.add_parser("install", help="Install Obol Lua ReaScripts, Actions, and bridge into REAPER")
    p_rinst.add_argument("--resource-dir", help="Override REAPER resource directory")
    p_rinst.add_argument("--exe", default="", help="Optional path to reaper.exe")
    p_rinst.add_argument("--no-autostart", action="store_true", help="Do not add bridge auto-start to __startup.lua")
    p_rinst.add_argument("--json", action="store_true", help="Output JSON")

    p_runinst = reap_sub.add_parser("uninstall", help="Remove Obol Lua ReaScripts and hooks from REAPER")
    p_runinst.add_argument("--resource-dir", help="Override REAPER resource directory")
    p_runinst.add_argument("--json", action="store_true", help="Output JSON")

    p_rctx = reap_sub.add_parser("context", help="Resolve an .rpp path to its Obol project, component, and working version")
    p_rctx.add_argument("--rpp", required=True, help="Path to .rpp file")
    p_rctx.add_argument("--json", action="store_true", help="Output JSON")

    p_rvup = reap_sub.add_parser("version-up", help="Version up the Obol component owning the given .rpp file")
    p_rvup.add_argument("--rpp", required=True, help="Path to active working .rpp file")
    p_rvup.add_argument("-m", "--comment", default="", help="Version note")
    p_rvup.add_argument("--json", action="store_true", help="Output JSON")

    p_rpw = reap_sub.add_parser("prepare-working", help="Reserve the next working/vNNN/ folder and .rpp filename")
    p_rpw.add_argument("--rpp", required=True, help="Path to active working .rpp file")
    p_rpw.add_argument("--json", action="store_true", help="Output JSON")

    p_rrw = reap_sub.add_parser("register-working", help="Register an already-saved working/vNNN/.rpp into Obol")
    p_rrw.add_argument("--rpp", required=True, help="Path to newly saved working/vNNN/*.rpp file")
    p_rrw.add_argument("--parent-version", type=int, default=0, help="Parent working version number")
    p_rrw.add_argument("-m", "--comment", default="", help="Version note")
    p_rrw.add_argument("--json", action="store_true", help="Output JSON")

    p_rinc = reap_sub.add_parser("increment-save", help="Save the active REAPER session directly as the next working version without reloading")
    p_rinc.add_argument("--rpp", default="", help="Active REAPER .rpp path (optional when bridge is live)")
    p_rinc.add_argument("-p", "--project", default="", help="Project name or code override")
    p_rinc.add_argument("-t", "--task", default="", help="Component path override")
    p_rinc.add_argument("-m", "--comment", default="", help="Version note")
    p_rinc.add_argument("--json", action="store_true", help="Output JSON")

    p_rcol = reap_sub.add_parser("collect", help="Scan and collect external media referenced in an .rpp into repo/")
    p_rcol.add_argument("--rpp", required=True, help="Path to active working .rpp file")
    p_rcol.add_argument("--json", action="store_true", help="Output JSON")

    p_rprep = reap_sub.add_parser("prepare-publish", help="Create the next published/<deliverable>/vNNN/ export folder for an .rpp")
    p_rprep.add_argument("--rpp", required=True, help="Path to active working .rpp file")
    p_rprep.add_argument("--name", default="main", help="Deliverable name (default: main)")
    p_rprep.add_argument("--into-version", type=int, help="Target existing version number")
    p_rprep.add_argument("--json", action="store_true", help="Output JSON")

    p_rsync = reap_sub.add_parser("sync-publish", help="Register files rendered into published/<deliverable>/vNNN/")
    p_rsync.add_argument("--rpp", required=True, help="Path to active working .rpp file")
    p_rsync.add_argument("--name", default="main", help="Deliverable name (default: main)")
    p_rsync.add_argument("--version", type=int, required=True, help="Prepared published version number")
    p_rsync.add_argument("-m", "--comment", default="", help="Release note")
    p_rsync.add_argument("--tag", action="append", default=[], help="Tag (can be specified multiple times)")
    p_rsync.add_argument("--json", action="store_true", help="Output JSON")

    p_rui = reap_sub.add_parser("ui", help="Launch a focused Obol PySide6 companion dialog for REAPER")
    p_rui.add_argument("--mode", choices=["open", "import", "update", "publish", "setup"], required=True, help="Companion dialog mode")
    p_rui.add_argument("--rpp", default="", help="Active REAPER .rpp path")
    p_rui.add_argument("-p", "--project", default="", help="Project name override")
    p_rui.add_argument("-c", "--component", default="", help="Component path override")

    p_rupd = reap_sub.add_parser("update-media", help="Scan & update imported MIDI or media takes in REAPER to newer Obol versions")
    p_rupd.add_argument("--rpp", default="", help="Active REAPER .rpp path (optional when bridge is live; required with --offline)")
    p_rupd.add_argument("-p", "--project", default="", help="Project name or code override")
    p_rupd.add_argument("--check", action="store_true", help="Scan and report outdated takes without modifying REAPER or .rpp")
    p_rupd.add_argument("--offline", action="store_true", help="Scan/relink FILE references in --rpp on disk instead of live bridge")
    p_rupd.add_argument("--mode", choices=["replace_source", "add_take"], default="replace_source", help="Take update mode (default: replace_source)")
    p_rupd.add_argument("--midi-mode", choices=["preserve", "in_project", "file_ref"], default="preserve", help="MIDI storage behavior (default: preserve)")
    p_rupd.add_argument("--match-length", choices=["auto", "always", "never"], default="auto", help="Resize item length behavior (default: auto)")
    p_rupd.add_argument("--json", action="store_true", help="Output JSON")

    # obol resolve
    p_dvr = sub.add_parser("resolve", help="DaVinci Resolve bridge, Lua script installer, and session helpers")
    dvr_sub = p_dvr.add_subparsers(dest="resolve_cmd")

    p_dstat = dvr_sub.add_parser("status", help="Inspect DaVinci Resolve integration & live bridge status")
    p_dstat.add_argument("--scripts-dir", help="Override Resolve Fusion/Scripts directory")
    p_dstat.add_argument("--no-studio-api", action="store_true", help="Skip external Studio Python API check")
    p_dstat.add_argument("--json", action="store_true", help="Output JSON")

    p_dinst = dvr_sub.add_parser("install", help="Install Obol Lua scripts into DaVinci Resolve")
    p_dinst.add_argument("--scripts-dir", help="Override Resolve Fusion/Scripts directory")
    p_dinst.add_argument("--exe", default="", help="Optional path to Resolve executable")
    p_dinst.add_argument("--no-studio-api", action="store_true", help="Skip external Studio Python API check")
    p_dauto = p_dinst.add_mutually_exclusive_group()
    p_dauto.add_argument(
        "--auto-start-bridge",
        dest="auto_start_bridge",
        action="store_const",
        const=True,
        default=None,
        help="EXPERIMENTAL: also install a .scriptlib that tries to start the Obol Bridge when Resolve opens",
    )
    p_dauto.add_argument(
        "--no-auto-start-bridge",
        dest="auto_start_bridge",
        action="store_const",
        const=False,
        help="Remove the experimental auto-start .scriptlib",
    )
    p_dinst.add_argument("--json", action="store_true", help="Output JSON")

    p_duninst = dvr_sub.add_parser("uninstall", help="Remove Obol Lua scripts from DaVinci Resolve")
    p_duninst.add_argument("--scripts-dir", help="Override Resolve Fusion/Scripts directory")
    p_duninst.add_argument("--no-studio-api", action="store_true", help="Skip external Studio Python API check")
    p_duninst.add_argument("--json", action="store_true", help="Output JSON")

    p_dbind = dvr_sub.add_parser("bind", help="Get or set remembered Resolve project -> Obol component binding")
    p_dbind.add_argument("--resolve-project", required=True, help="DaVinci Resolve project name")
    p_dbind.add_argument("-p", "--project", default="", help="Obol project name")
    p_dbind.add_argument("-t", "--task", default="", help="Obol component path")
    p_dbind.add_argument("--json", action="store_true", help="Output JSON")

    p_dprep = dvr_sub.add_parser("prepare-publish", help="Create the next published/<deliverable>/vNNN/ export folder")
    p_dprep.add_argument("-p", "--project", help="Project name or code")
    p_dprep.add_argument("-t", "--task", required=True, help="Component path")
    p_dprep.add_argument("--name", default="main", help="Deliverable name (default: main)")
    p_dprep.add_argument("--into-version", type=int, help="Target existing version number")
    p_dprep.add_argument("--json", action="store_true", help="Output JSON")

    p_dsync = dvr_sub.add_parser("sync-publish", help="Register files rendered by Resolve into published/<deliverable>/vNNN/")
    p_dsync.add_argument("-p", "--project", help="Project name or code")
    p_dsync.add_argument("-t", "--task", required=True, help="Component path")
    p_dsync.add_argument("--name", default="main", help="Deliverable name (default: main)")
    p_dsync.add_argument("--version", type=int, required=True, help="Prepared published version number")
    p_dsync.add_argument("--from-working", type=int, help="Source working version number")
    p_dsync.add_argument("-m", "--comment", default="", help="Release note")
    p_dsync.add_argument("--tag", action="append", default=[], help="Tag (can be specified multiple times)")
    p_dsync.add_argument("--json", action="store_true", help="Output JSON")

    p_dui = dvr_sub.add_parser("ui", help="Launch a focused Obol PySide6 companion dialog for DaVinci Resolve")
    p_dui.add_argument(
        "--mode", choices=["import", "publish", "setup", "projects", "link"], required=True, help="Companion dialog mode"
    )
    p_dui.add_argument("--context-file", default="", help="Path to JSON session context exported by Resolve Lua")
    p_dui.add_argument("--result-file", default="", help="Path to write execution plan JSON back to Resolve Lua")
    p_dui.add_argument("-p", "--project", default="", help="Project name override")
    p_dui.add_argument("-c", "--component", default="", help="Component path override")

    p_dlink = dvr_sub.add_parser("link", help="Get, set, or clear the DaVinci Resolve project linked to an Obol component")
    p_dlink.add_argument("-p", "--project", help="Obol project name or code")
    p_dlink.add_argument("-t", "--task", required=True, help="Obol component path")
    p_dlink.add_argument("--resolve-project", default="", help="DaVinci Resolve project name to link")
    p_dlink.add_argument("--database", default="", help="Optional Resolve Project Library (database) name")
    p_dlink.add_argument("--database-type", default="", help="Optional Resolve database type (Disk / PostgreSQL)")
    p_dlink.add_argument("--folder", default="", help="Optional Resolve Project Manager folder path")
    p_dlink.add_argument("--unlink", action="store_true", help="Remove the Resolve project link from this component")
    p_dlink.add_argument("--json", action="store_true", help="Output JSON")

    p_dopen = dvr_sub.add_parser("open", help="Open (or stage) the component's linked DaVinci Resolve project")
    p_dopen.add_argument("-p", "--project", help="Obol project name or code")
    p_dopen.add_argument("-t", "--task", required=True, help="Obol component path")
    p_dopen.add_argument("--create-if-missing", action="store_true", help="Create the Resolve project if it does not exist yet")
    p_dopen.add_argument("--no-launch", action="store_true", help="When offline, stage pending_open.json without launching Resolve")
    p_dopen.add_argument("--no-studio-api", action="store_true", help="Skip external Studio Python API check")
    p_dopen.add_argument("--json", action="store_true", help="Output JSON")

    for save_cmd, save_help in (
        ("save-version", "Save Version: export the linked Resolve project as .drp into the next working/vNNN/"),
        ("snapshot", "Alias of save-version (kept for older scripts)"),
    ):
        p_dsnap = dvr_sub.add_parser(save_cmd, help=save_help)
        p_dsnap.add_argument("-p", "--project", help="Obol project name or code")
        p_dsnap.add_argument("-t", "--task", required=True, help="Obol component path")
        p_dsnap.add_argument("-m", "--comment", default="", help="Version comment")
        p_dsnap.add_argument(
            "--on-mismatch",
            choices=["error", "switch", "current"],
            default="error",
            help="When Resolve has a different project open: error (default), switch to the linked one, or save the open one",
        )
        p_dsnap.add_argument("--no-studio-api", action="store_true", help="Skip external Studio Python API check")
        p_dsnap.add_argument("--json", action="store_true", help="Output JSON")

    p_dreg = dvr_sub.add_parser(
        "register-version",
        help="Register a .drp exported inside Resolve as the next working version (used by the Obol Lua scripts)",
    )
    p_dreg.add_argument("--drp", required=True, help="Path to the exported .drp (moved into working/vNNN/ unless --copy)")
    p_dreg.add_argument("--context-file", default="", help="JSON session context written by the Resolve Lua script")
    p_dreg.add_argument("-p", "--project", help="Obol project name or code")
    p_dreg.add_argument("-t", "--task", required=True, help="Obol component path")
    p_dreg.add_argument("-m", "--comment", default="", help="Version comment")
    p_dreg.add_argument("--copy", action="store_true", help="Copy the .drp instead of moving it")
    p_dreg.add_argument("--json", action="store_true", help="Output JSON")

    p_drest = dvr_sub.add_parser("restore", help="Import a working/vNNN/*.drp snapshot into Resolve under a new project name")
    p_drest.add_argument("-p", "--project", help="Obol project name or code")
    p_drest.add_argument("-t", "--task", required=True, help="Obol component path")
    p_drest.add_argument("--version", type=int, help="Working version number to restore (default: latest)")
    p_drest.add_argument("--as-name", default="", help="Target Resolve project name (default: <linked>_vNNN)")
    p_drest.add_argument("--folder", default="", help="Optional target Resolve Project Manager folder")
    p_drest.add_argument("--no-open", action="store_true", help="Import without opening the restored project immediately")
    p_drest.add_argument("--relink", action="store_true", help="Re-link this Obol component to the restored Resolve project")
    p_drest.add_argument(
        "--rollback",
        action="store_true",
        help="Roll back: import as a new project, relink to it and save it as the next working version",
    )
    p_drest.add_argument("--no-studio-api", action="store_true", help="Skip external Studio Python API check")
    p_drest.add_argument("--json", action="store_true", help="Output JSON")

    p_dlist = dvr_sub.add_parser("list-projects", help="List projects in the connected DaVinci Resolve Project Library")
    p_dlist.add_argument("--database", default="", help="Optional Resolve database name")
    p_dlist.add_argument("--folder", default="", help="Optional Resolve folder path")
    p_dlist.add_argument("--no-studio-api", action="store_true", help="Skip external Studio Python API check")
    p_dlist.add_argument("--json", action="store_true", help="Output JSON")

    # obol filmcraft
    p_fc = sub.add_parser("filmcraft", help="FilmCraft NLE bridge, headless CLI automation, and session helpers")
    fc_sub = p_fc.add_subparsers(dest="filmcraft_cmd")

    p_fstat = fc_sub.add_parser("status", help="Inspect FilmCraft integration, CLI engine, and live bridge status")
    p_fstat.add_argument("--install-dir", help="Override FilmCraft install folder")
    p_fstat.add_argument("--json", action="store_true", help="Output JSON")

    p_finst = fc_sub.add_parser("install", help="Configure FilmCraft Obol bridge & launcher")
    p_finst.add_argument("--install-dir", help="Override FilmCraft install folder")
    p_finst.add_argument("--exe", default="", help="Optional path to filmcraft.exe")
    p_finst.add_argument("--port", type=int, default=47420, help="TCP control server port (default: 47420)")
    p_finst.add_argument("--json", action="store_true", help="Output JSON")

    p_funinst = fc_sub.add_parser("uninstall", help="Remove FilmCraft bridge configuration and launcher")
    p_funinst.add_argument("--json", action="store_true", help="Output JSON")

    p_flaunch = fc_sub.add_parser("launch", help="Launch FilmCraft (with --control bridge enabled by default)")
    p_flaunch.add_argument("--fcproj", default="", help="Optional .fcproj file to open")
    p_flaunch.add_argument("--no-control", action="store_true", help="Launch without --control port")

    p_fctx = fc_sub.add_parser("context", help="Resolve an .fcproj path to its Obol project, component, and working version")
    p_fctx.add_argument("--fcproj", required=True, help="Path to .fcproj file")
    p_fctx.add_argument("--json", action="store_true", help="Output JSON")

    p_finsp = fc_sub.add_parser("inspect", help="Inspect a .fcproj file or live FilmCraft session")
    p_finsp.add_argument("--fcproj", default="", help="Path to .fcproj file (omit to query live --control bridge)")
    p_finsp.add_argument("--json", action="store_true", help="Output JSON")

    p_fpres = fc_sub.add_parser("presets", help="List available FilmCraft export presets")
    p_fpres.add_argument("query", nargs="?", default="", help="Optional preset filter query")
    p_fpres.add_argument("--json", action="store_true", help="Output JSON")

    p_fvup = fc_sub.add_parser("version-up", help="Version up the Obol component owning the given .fcproj file")
    p_fvup.add_argument("--fcproj", required=True, help="Path to active working .fcproj file")
    p_fvup.add_argument("-m", "--comment", default="", help="Version note")
    p_fvup.add_argument("--json", action="store_true", help="Output JSON")

    p_fcol = fc_sub.add_parser("collect", help="Scan and collect external media referenced in an .fcproj into repo/")
    p_fcol.add_argument("--fcproj", required=True, help="Path to active working .fcproj file")
    p_fcol.add_argument("--json", action="store_true", help="Output JSON")

    p_fimp = fc_sub.add_parser("import", help="Import media file(s) into a FilmCraft .fcproj or live session")
    p_fimp.add_argument("files", nargs="+", help="Media file path(s) to import")
    p_fimp.add_argument("--fcproj", default="", help="Target .fcproj path (omit to use live --control bridge)")
    p_fimp.add_argument("--bin", default="", help="Target project bin path (e.g. 'Obol/video/repo')")
    p_fimp.add_argument("--place", action="store_true", help="Also place imported media onto the active timeline")
    p_fimp.add_argument("--json", action="store_true", help="Output JSON")

    p_fexp = fc_sub.add_parser("export", help="Export sequence media from FilmCraft directly into published/<name>/vNNN/")
    p_fexp.add_argument("-p", "--project", help="Project name or code")
    p_fexp.add_argument("-t", "--task", help="Component path (inferred from --fcproj when omitted)")
    p_fexp.add_argument("--fcproj", default="", help="Target .fcproj path (omit to use live --control bridge)")
    p_fexp.add_argument("--name", default="main", help="Deliverable name (default: main)")
    p_fexp.add_argument("--into-version", type=int, help="Target existing published version number")
    p_fexp.add_argument("--preset", default="", help="FilmCraft export preset name")
    p_fexp.add_argument("--format", default="h264", help="Export format when no preset is specified (default: h264)")
    p_fexp.add_argument("--sequence", type=int, help="Target sequence item ID")
    p_fexp.add_argument("--range", default="entire", choices=["entire", "inOut", "workArea", "custom"], help="Export range")
    p_fexp.add_argument("--start", type=float, help="Custom range start in seconds")
    p_fexp.add_argument("--end", type=float, help="Custom range end in seconds")
    p_fexp.add_argument("--scale", type=float, help="Resolution scale factor (e.g. 0.5)")
    p_fexp.add_argument("--quality", type=int, help="Quality 0-100")
    p_fexp.add_argument("--no-audio", action="store_true", help="Omit audio")
    p_fexp.add_argument("--allow-offline", action="store_true", help="Allow offline placeholder frames")
    p_fexp.add_argument("-m", "--comment", default="", help="Release note")
    p_fexp.add_argument("--tag", action="append", default=[], help="Tag (can be specified multiple times)")
    p_fexp.add_argument("--json", action="store_true", help="Output JSON")

    p_fstill = fc_sub.add_parser("render-still", help="Render a single PNG frame from FilmCraft into published/<name>/vNNN/")
    p_fstill.add_argument("-p", "--project", help="Project name or code")
    p_fstill.add_argument("-t", "--task", help="Component path (inferred from --fcproj when omitted)")
    p_fstill.add_argument("--fcproj", default="", help="Target .fcproj path (omit to use live --control bridge)")
    p_fstill.add_argument("--name", default="still", help="Deliverable name (default: still)")
    p_fstill.add_argument("--seconds", type=float, default=0.0, help="Frame timestamp in seconds")
    p_fstill.add_argument("--scale", type=float, help="Resolution scale factor")
    p_fstill.add_argument("--allow-offline", action="store_true", help="Allow offline placeholder media")
    p_fstill.add_argument("-m", "--comment", default="", help="Release note")
    p_fstill.add_argument("--tag", action="append", default=[], help="Tag (can be specified multiple times)")
    p_fstill.add_argument("--json", action="store_true", help="Output JSON")

    p_fint = fc_sub.add_parser("interchange", help="Export XML/FCPXML/EDL/OTIO/AAF/OMF interchange into published/<name>/vNNN/")
    p_fint.add_argument("-p", "--project", help="Project name or code")
    p_fint.add_argument("-t", "--task", help="Component path (inferred from --fcproj when omitted)")
    p_fint.add_argument("--fcproj", default="", help="Target .fcproj path (omit to use live --control bridge)")
    p_fint.add_argument("--name", default="interchange", help="Deliverable name (default: interchange)")
    p_fint.add_argument("--format", default="xml", choices=["edl", "xml", "fcpxml", "otio", "aaf", "omf"], help="Interchange format")
    p_fint.add_argument("--sequence", type=int, help="Target sequence item ID")
    p_fint.add_argument("-m", "--comment", default="", help="Release note")
    p_fint.add_argument("--tag", action="append", default=[], help="Tag (can be specified multiple times)")
    p_fint.add_argument("--json", action="store_true", help="Output JSON")

    p_fui = fc_sub.add_parser("ui", help="Launch a focused Obol PySide6 companion dialog for FilmCraft")
    p_fui.add_argument("--mode", choices=["import", "publish", "setup"], required=True, help="Companion dialog mode")
    p_fui.add_argument("--fcproj", default="", help="Active FilmCraft .fcproj path")
    p_fui.add_argument("-p", "--project", default="", help="Project name override")
    p_fui.add_argument("-c", "--component", default="", help="Component path override")

    # obol integrations
    p_int = sub.add_parser("integrations", help="Unified DCC integration manager (REAPER, DaVinci Resolve, FilmCraft)")
    int_sub = p_int.add_subparsers(dest="int_cmd")

    p_istat = int_sub.add_parser("status", help="Show health, drift, and bridge status for all DCC integrations")
    p_istat.add_argument("--no-studio-api", action="store_true", help="Skip external Resolve Studio API check")
    p_istat.add_argument("--json", action="store_true", help="Output JSON")

    p_iinst = int_sub.add_parser("install", help="Install or update one or all detected DCC integrations")
    p_iinst.add_argument("dcc", nargs="?", choices=["reaper", "resolve", "filmcraft"], help="DCC key (omit with --all)")
    p_iinst.add_argument("--all", action="store_true", help="Install or update all detected DCCs")
    p_iinst.add_argument("--target-dir", help="Override target resource/scripts/install directory for a single DCC")
    p_iinst.add_argument("--exe", default="", help="Optional executable path override")
    p_iinst.add_argument("--no-autostart", action="store_true", help="REAPER: do not add __startup.lua bridge hook")
    p_iinst.add_argument("--no-studio-api", action="store_true", help="Skip external Resolve Studio API check")
    p_iinst.add_argument("--json", action="store_true", help="Output JSON")

    p_iuninst = int_sub.add_parser("uninstall", help="Uninstall a DCC integration")
    p_iuninst.add_argument("dcc", choices=["reaper", "resolve", "filmcraft"], help="DCC key to uninstall")
    p_iuninst.add_argument("--target-dir", help="Override target resource/scripts/install directory")
    p_iuninst.add_argument("--no-studio-api", action="store_true", help="Skip external Resolve Studio API check")
    p_iuninst.add_argument("--json", action="store_true", help="Output JSON")

    p_iui = int_sub.add_parser("ui", help="Launch the unified DCC Integrations Manager window")
    p_iui.add_argument("--dcc", default="", choices=["", "reaper", "resolve", "filmcraft"], help="Initial DCC to select")

    # obol derive
    p_der = sub.add_parser("derive", help="Convert or derive a new representation from a repo/ or published/ file")
    der_sub = p_der.add_subparsers(dest="derive_cmd")

    p_dops = der_sub.add_parser("ops", help="List available conversion/derive operations")
    p_dops.add_argument("--ext", default="", help="Filter by source file extension (e.g. .mp4, .wav)")
    p_dops.add_argument("--json", action="store_true", help="Output JSON")

    p_drun = der_sub.add_parser("run", help="Run a conversion/derive operation and register the output")
    p_drun.add_argument("-p", "--project", help="Project name or code")
    p_drun.add_argument("-t", "--task", required=True, help="Source component path")
    src_grp = p_drun.add_mutually_exclusive_group(required=True)
    src_grp.add_argument("--from-repo", help="Source repo asset path (e.g. references/clip)")
    src_grp.add_argument("--from-publish", help="Source published deliverable name (e.g. main)")
    p_drun.add_argument("--version", type=int, help="Source version number (defaults to latest)")
    p_drun.add_argument("--file", default="", help="Specific filename or rel_path inside a multi-file release")
    p_drun.add_argument("--op", required=True, help="Operation ID (see `obol derive ops`)")
    p_drun.add_argument("--opt", action="append", default=[], help="Operation option key=value (repeatable)")
    p_drun.add_argument(
        "--to",
        choices=["same-release", "published", "repo"],
        default="",
        help="Destination mode (defaults to smart mode based on source)",
    )
    p_drun.add_argument("--target-task", default="", help="Destination component path (defaults to source component)")
    p_drun.add_argument("--deliverable", default="", help="Deliverable name when --to published")
    p_drun.add_argument("--into-version", type=int, help="Existing release version to append to when --to published")
    p_drun.add_argument("--label", default="", help="Optional output label for published outputs")
    p_drun.add_argument("--asset", default="", help="Explicit repo asset path when --to repo")
    p_drun.add_argument("-m", "--comment", default="", help="Note/comment for the derived output")
    p_drun.add_argument("--tag", action="append", default=[], help="Tag (can be specified multiple times)")
    p_drun.add_argument("--json", action="store_true", help="Output JSON")

    # obol gui
    p_gui = sub.add_parser("gui", help="Launch the 3-Pane Obol Desktop GUI")
    p_gui.add_argument("-p", "--project", default="", help="Initial project name to open")
    p_gui.add_argument("-c", "--component", default="", help="Initial component path to select")

    return parser


def run_cli(argv: Optional[list[str]] = None, hub: Optional[ObolHub] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    active_hub = hub or ObolHub()
    ws = ObolWorkspace(active_hub)
    sync = SyncEngine(active_hub)

    if not args.command:
        parser.print_help()
        return 0

    if args.command == "init":
        base_dir = Path(args.path) if args.path else (active_hub.get_client_root() / args.name)
        proj_root = ws.init_project(
            name=args.name,
            root_path=base_dir,
            project_template=args.template,
            code=args.code,
        )
        active_hub.set_last_active_project(args.name)
        print(f"Initialized project '{args.name}' at {proj_root} (template: {args.template})")
        return 0

    if args.command == "root":
        if args.root_cmd == "set":
            new_root = active_hub.set_client_root(Path(args.path))
            print(f"Remembered Client Workspace Root: {new_root}")
            return 0
        print(f"Client Workspace Root: {active_hub.get_client_root()}")
        return 0

    if args.command == "project":
        if args.project_cmd in ("create", "new"):
            base_dir = Path(args.path) if args.path else (active_hub.get_client_root() / args.name)
            proj_root = ws.init_project(
                name=args.name,
                root_path=base_dir,
                project_template=args.template,
                code=args.code,
            )
            active_hub.set_last_active_project(args.name)
            print(f"Created project '{args.name}' at {proj_root} (template: {args.template})")
            return 0
        if args.project_cmd == "register":
            entry = active_hub.register_project(Path(args.path))
            active_hub.set_last_active_project(entry.name)
            print(f"Registered project '{entry.name}' ({entry.local_path})")
            return 0
        if args.project_cmd == "archive":
            entry = active_hub.archive_project(args.name)
            if args.offload:
                res = sync.push_paths(entry.name, path_filters=["**"], evict_local=True)
                print(
                    f"Archived project '{entry.name}' and offloaded to Server Vault "
                    f"(pushed {res['pushed']}, offloaded {res['evicted']})."
                )
            else:
                print(f"Archived project '{entry.name}'.")
            return 0
        if args.project_cmd == "unarchive":
            entry = active_hub.unarchive_project(args.name)
            if args.checkout:
                res = sync.pull_paths(entry.name, path_filters=["**"])
                print(f"Un-archived project '{entry.name}' and checked out {res['pulled']} file(s) from Server Vault.")
            else:
                print(f"Un-archived project '{entry.name}'.")
            return 0
        show_archived = bool(getattr(args, "archived", False))
        show_all = bool(getattr(args, "all", False))
        if show_archived:
            projects_to_show = active_hub.list_archived_projects()
        elif show_all:
            projects_to_show = active_hub.list_projects(include_archived=True)
        else:
            projects_to_show = active_hub.list_active_projects()
        for p in projects_to_show:
            pres = sync.compute_project_presence(p.name).value
            arch_tag = " [archived]" if p.archived else ""
            print(f"- {p.name} [{p.code}]{arch_tag} | {pres} | {p.local_path}")
        return 0

    if args.command == "task":
        pname, proot = _resolve_project_root(active_hub, getattr(args, "project", None))
        if args.task_cmd == "create":
            snap = ws.create_component(
                proot,
                args.component_path,
                task_template=args.template,
                software_override=getattr(args, "software", None),
                seed_override=getattr(args, "seed", None),
            )
            print(f"Created component '{snap.component_path}' in project '{pname}' (software: {snap.software})")
            return 0
        for comp in discover_project_components(proot):
            snap = load_component_snapshot(proot, comp)
            w_cnt = len(snap.working_versions)
            r_cnt = len(snap.repo_assets)
            p_cnt = sum(len(d.versions) for d in snap.published_deliverables.values()) + len(snap.published_versions)
            print(f"- {comp} [{snap.software}] | working: {w_cnt}v | repo assets: {r_cnt} | published: {p_cnt}v")
        return 0

    if args.command == "work":
        pname, proot = _resolve_project_root(active_hub, getattr(args, "project", None))
        if args.work_cmd == "up":
            strat = VersionUpStrategy(args.strategy) if args.strategy else None
            bundle = ws.version_up_working(proot, args.component_path, comment=args.comment, strategy=strat)
            print(f"Created {args.component_path}/{bundle.folder_rel} -> {bundle.primary_file}")
            return 0
        if args.work_cmd == "open":
            launched = ws.launch_working_version(proot, args.component_path, version=args.version)
            print(f"Launched {launched}")
            return 0
        if args.work_cmd == "scan":
            if args.collect:
                collected = ws.collect_external_dependencies(proot, args.component_path)
                print(f"Collected {len(collected)} external files into repo/ and relinked working file.")
            else:
                exts = ws.scan_external_dependencies(proot, args.component_path)
                print(f"Found {len(exts)} external media references outside repo/:")
                for d in exts:
                    print(f"  - {d.raw_reference} -> suggested repo/{d.suggested_category}/{d.suggested_asset_name}")
            return 0
        if args.work_cmd == "ingest":
            bundle = ws.ingest_working_files(
                project_root=proot,
                component_path=args.task,
                source_paths=[Path(f) for f in args.files],
                comment=args.comment,
                rename_to_convention=not args.keep_name,
            )
            print(f"Ingested {args.task}/{bundle.folder_rel} -> {bundle.primary_file}")
            return 0

    if args.command == "ingest":
        _, proot = _resolve_project_root(active_hub, args.project)
        custom_meta: dict[str, Any] = {}
        for item in args.meta:
            if "=" in item:
                k, v = item.split("=", 1)
                custom_meta[k.strip()] = v.strip()
        asset, bundle = ws.ingest_repo_asset(
            project_root=proot,
            component_path=args.task,
            source_file=Path(args.file),
            asset_path=args.asset,
            author=args.author,
            source_info=args.source,
            url=args.url,
            license_info=args.license,
            tags=args.tag,
            comment=args.comment,
            custom=custom_meta,
        )
        print(
            f"Ingested repo/{asset.asset_path}/{bundle.version_label} "
            f"(author='{asset.author}', source='{asset.source}', license='{asset.license}')"
        )
        return 0

    if args.command == "publish":
        _, proot = _resolve_project_root(active_hub, args.project)
        src_files = [Path(f) for f in args.files]
        bundle = ws.publish_version(
            project_root=proot,
            component_path=args.task,
            source_files=src_files,
            source_working_version=args.from_working,
            comment=args.comment,
            deliverable_name=args.name,
            target_version=args.into_version,
            keep_original_names=args.keep_names,
        )
        print(
            f"Published {args.task}/{bundle.folder_rel} "
            f"(bound to working v{bundle.source_working_version:03d})"
        )
        return 0

    if args.command == "credits":
        pname, proot = _resolve_project_root(active_hub, args.project)
        rows = ws.generate_credits_report(proot)
        print(f"=== Attribution & Credits Report for Project '{pname}' ===")
        for r in rows:
            print(
                f"- [{r['component']}] repo/{r['asset_path']} ({r['latest_version']}) | "
                f"Author: {r['author']} | Source: {r['source']} | License: {r['license']}"
            )
        return 0

    if args.command == "template":
        tm = active_hub.template_manager
        if args.tpl_cmd == "capture":
            dest = tm.capture_template(args.tier, Path(args.source), args.name)
            print(f"Captured {args.tier} template '{args.name}' -> {dest}")
            return 0
        print("Tier-1 Project Templates:", ", ".join(tm.list_project_templates().keys()))
        print("Tier-2 Task Templates:   ", ", ".join(tm.list_task_templates().keys()))
        print("Tier-3 Legacy Seeds:     ", ", ".join(tm.list_file_templates().keys()))
        croot = active_hub.get_client_root()
        root_sw = tm.seeds.list_scope_software(TemplateScope.CLIENT_ROOT, client_root=croot)
        if root_sw:
            summaries = []
            for sw_k in root_sw:
                man = tm.seeds.load_manifest(sw_k, TemplateScope.CLIENT_ROOT, client_root=croot)
                summaries.append(f"{sw_k}:{man.default_template or '(inherit)'}")
            print(f"Root Seeds ({croot}):", ", ".join(summaries))
        return 0

    if args.command == "seed":
        tm = active_hub.template_manager

        def _seed_ctx(scope_str: str, root_arg: Optional[str], proj_arg: Optional[str]) -> tuple[TemplateScope, Optional[Path], Optional[Path]]:
            sc = TemplateScope(scope_str)
            croot = Path(root_arg).expanduser().resolve() if root_arg else active_hub.get_client_root()
            proot: Optional[Path] = None
            if sc == TemplateScope.PROJECT or proj_arg:
                _, proot = _resolve_project_root(active_hub, proj_arg)
            return sc, proot, croot

        if args.seed_cmd == "list" or not args.seed_cmd:
            scope_arg = getattr(args, "scope", "all")
            root_arg = getattr(args, "root", None)
            proj_arg = getattr(args, "project", None)
            sw_filter = getattr(args, "software", None)
            as_json = getattr(args, "json", False)

            croot = Path(root_arg).expanduser().resolve() if root_arg else active_hub.get_client_root()
            proot: Optional[Path] = None
            if proj_arg:
                _, proot = _resolve_project_root(active_hub, proj_arg)
            elif scope_arg == "project":
                _, proot = _resolve_project_root(active_hub, None)

            scopes = (
                [TemplateScope.PROJECT, TemplateScope.CLIENT_ROOT, TemplateScope.GLOBAL]
                if scope_arg == "all"
                else [TemplateScope(scope_arg)]
            )
            payload: list[dict[str, Any]] = []
            for sc in scopes:
                if sc == TemplateScope.PROJECT and proot is None:
                    continue
                sw_list = [sw_filter] if sw_filter else tm.seeds.list_scope_software(sc, project_root=proot, client_root=croot)
                for sw_k in sw_list:
                    man = tm.seeds.load_manifest(sw_k, sc, project_root=proot, client_root=croot)
                    if not man.templates and not man.default_template:
                        continue
                    payload.append({
                        "scope": sc.value,
                        "scope_root": str(tm.seeds.get_scope_root(sc, project_root=proot, client_root=croot)),
                        "software": man.software,
                        "default_template": man.default_template,
                        "templates": {k: v.to_dict() for k, v in sorted(man.templates.items())},
                    })
            if as_json:
                print(json.dumps({"ok": True, "scopes": payload}))
            else:
                if not payload:
                    print("No scoped versioned seed templates configured.")
                for entry in payload:
                    print(f"[{entry['scope']}] {entry['software']} (default: {entry['default_template'] or 'inherit'}) @ {entry['scope_root']}")
                    for tname, tdata in entry["templates"].items():
                        pin = f"pinned v{tdata['default_version']:03d}" if tdata.get("default_version", 0) > 0 else "latest"
                        vers = ", ".join(f"v{v['version']:03d}" for v in tdata.get("versions", []))
                        mark = "*" if tname == entry["default_template"] else " "
                        print(f"  {mark} {tname} ({pin}) [{vers}]")
            return 0

        if args.seed_cmd == "resolve":
            croot = Path(args.root).expanduser().resolve() if args.root else active_hub.get_client_root()
            proot: Optional[Path] = None
            if args.project:
                _, proot = _resolve_project_root(active_hub, args.project)
            res = tm.resolve_seed_template(
                software=args.software,
                project_root=proot,
                client_root=croot,
                seed_override=args.override,
            )
            if args.json:
                print(
                    json.dumps({
                        "found": res is not None,
                        "software": args.software,
                        "scope": res.scope.value if res else None,
                        "template_name": res.template_name if res else None,
                        "version": res.version if res else None,
                        "primary_file": str(res.primary_file) if res else None,
                        "spec": res.reference_spec() if res else None,
                        "label": res.display_label() if res else None,
                    })
                )
            else:
                if res is None:
                    print(f"No seed template resolved for '{args.software}'.")
                else:
                    print(f"{res.display_label()} -> {res.primary_file} ({res.reference_spec()})")
            return 0

        if args.seed_cmd == "add":
            sc, proot, croot = _seed_ctx(args.scope, args.root, args.project)
            prof = active_hub.get_software_profile(args.software)
            set_def: Optional[bool] = True if args.set_default else (False if args.no_set_default else None)
            stream, ver = tm.seeds.add_version(
                software=args.software,
                template_name=args.name,
                source_path=Path(args.source),
                scope=sc,
                comment=args.comment,
                author=active_hub.config.author_name,
                description=args.description or None,
                tags=args.tag,
                set_as_default_template=set_def,
                set_as_default_version=args.pin_version,
                project_root=proot,
                client_root=croot,
                ignore_patterns=prof.ignore_patterns,
                lock_previous=prof.lock_previous_versions,
                preferred_extensions=prof.extensions,
            )
            if args.json:
                print(json.dumps({"ok": True, "scope": sc.value, "software": stream.software, "name": stream.name, "version": ver.version, "primary_file": ver.primary_file}))
            else:
                print(f"Added [{sc.value}] {stream.software}/{stream.name} {ver.version_label} -> {ver.primary_file}")
            return 0

        if args.seed_cmd == "version-up":
            sc, proot, croot = _seed_ctx(args.scope, args.root, args.project)
            prof = active_hub.get_software_profile(args.software)
            stream, ver = tm.seeds.version_up_template(
                software=args.software,
                template_name=args.name,
                scope=sc,
                source_version=args.from_version,
                comment=args.comment,
                author=active_hub.config.author_name,
                set_as_default_version=args.pin_version,
                project_root=proot,
                client_root=croot,
                ignore_patterns=prof.ignore_patterns,
                lock_previous=prof.lock_previous_versions,
                preferred_extensions=prof.extensions,
            )
            sw_dir = tm.seeds.get_seeds_dir(sc, project_root=proot, client_root=croot) / stream.software
            p_abs = sw_dir / ver.primary_file
            if args.open and p_abs.is_file():
                from obol.plugins.base import launch_file_with_profile

                launch_file_with_profile(p_abs, prof)
            if args.json:
                print(json.dumps({"ok": True, "scope": sc.value, "software": stream.software, "name": stream.name, "version": ver.version, "primary_file": str(p_abs)}))
            else:
                print(f"Created [{sc.value}] {stream.software}/{stream.name} {ver.version_label} -> {p_abs}")
            return 0

        if args.seed_cmd == "set-default":
            sc, proot, croot = _seed_ctx(args.scope, args.root, args.project)
            if args.clear:
                man = tm.seeds.set_default_template(args.software, "", sc, project_root=proot, client_root=croot)
                if args.json:
                    print(json.dumps({"ok": True, "scope": sc.value, "software": man.software, "default_template": ""}))
                else:
                    print(f"Cleared default template override for [{sc.value}] {man.software} (now inherits from parent scope)")
                return 0

            tname = args.name
            if args.version is not None:
                if not tname:
                    man = tm.seeds.load_manifest(args.software, sc, project_root=proot, client_root=croot)
                    tname = man.default_template or "default"
                ver_num = 0 if str(args.version).strip().lower() in ("latest", "auto", "0") else int(args.version)
                stream = tm.seeds.set_default_version(args.software, tname, ver_num, sc, project_root=proot, client_root=croot)
                if args.name:
                    tm.seeds.set_default_template(args.software, tname, sc, project_root=proot, client_root=croot)
                if args.json:
                    print(json.dumps({"ok": True, "scope": sc.value, "software": stream.software, "name": stream.name, "default_version": stream.default_version}))
                else:
                    mode = f"v{stream.default_version:03d}" if stream.default_version > 0 else "Always Latest"
                    print(f"Set [{sc.value}] {stream.software}/{stream.name} default version -> {mode}")
                return 0

            if not tname:
                raise SystemExit("Error: Pass --name <template_name>, --version <N|latest>, or --clear.")
            man = tm.seeds.set_default_template(args.software, tname, sc, project_root=proot, client_root=croot)
            if args.json:
                print(json.dumps({"ok": True, "scope": sc.value, "software": man.software, "default_template": man.default_template}))
            else:
                print(f"Set [{sc.value}] {man.software} default template -> '{man.default_template}'")
            return 0

        if args.seed_cmd == "delete":
            sc, proot, croot = _seed_ctx(args.scope, args.root, args.project)
            if args.version is not None:
                ok = tm.seeds.delete_version(args.software, args.name, args.version, sc, project_root=proot, client_root=croot)
            else:
                ok = tm.seeds.delete_template(args.software, args.name, sc, project_root=proot, client_root=croot)
            if not ok:
                raise SystemExit("Error: Target seed template or version not found.")
            if args.json:
                print(json.dumps({"ok": True, "deleted": True}))
            else:
                print(f"Deleted [{sc.value}] {args.software}/{args.name}" + (f" v{args.version:03d}" if args.version else ""))
            return 0

    if args.command == "software":
        if args.sw_cmd == "set":
            prof = SoftwareProfile(
                key=args.key,
                display_name=args.name or args.key.title(),
                executable=args.exe,
                extensions=args.ext or [".txt"],
                version_up_strategy=VersionUpStrategy(args.strategy),
            )
            existing = active_hub.config.software.get(args.key)
            prof.icon = args.icon if args.icon is not None else (existing.icon if existing else "")
            active_hub.set_software_profile(prof)
            print(f"Configured software profile '{prof.key}' (strategy: {prof.version_up_strategy.value})")
            return 0
        for k, prof in active_hub.config.software.items():
            print(f"- {k}: {prof.display_name} | exts={prof.extensions} | strategy={prof.version_up_strategy.value}")
        return 0

    if args.command == "vault":
        if args.vault_cmd == "connect":
            st = active_hub.connect_vault(Path(args.path))
            print(f"Server Vault connected: {active_hub.config.vault.path} ({st.value})")
            return 0
        if args.vault_cmd == "disconnect":
            active_hub.disconnect_vault()
            print("Server Vault disconnected (Standalone Local Mode active).")
            return 0
        print(f"Vault status: {active_hub.get_vault_status().value} ({active_hub.config.vault.path or 'None'})")
        return 0

    if args.command == "push":
        res = sync.push_paths(args.project, path_filters=args.filter or ["**"], evict_local=False)
        print(f"Pushed {res['pushed']} file(s) to Server Vault.")
        return 0

    if args.command == "archive":
        res = sync.push_paths(args.project, path_filters=args.filter or ["**"], evict_local=True)
        print(f"Archived '{args.project}': pushed {res['pushed']} file(s), offloaded {res['evicted']} local file(s).")
        return 0

    if args.command == "checkout":
        res = sync.pull_paths(args.project, path_filters=args.filter or ["**"])
        print(f"Checked out {res['pulled']} file(s) from Server Vault.")
        return 0

    if args.command == "delete":
        if args.delete_cmd == "project":
            ok = active_hub.delete_project(
                args.name,
                delete_files=args.delete_files,
                delete_vault_files=getattr(args, "delete_vault", False),
            )
            if not ok:
                raise SystemExit(f"Error: Project '{args.name}' not found.")
            print(
                f"Deleted project '{args.name}' "
                f"(delete_files={args.delete_files}, delete_vault={getattr(args, 'delete_vault', False)})"
            )
            return 0
        _, proot = _resolve_project_root(active_hub, getattr(args, "project", None))
        if args.delete_cmd == "component":
            ok = ws.delete_component(proot, args.component_path, delete_files=not args.keep_files)
            if not ok:
                raise SystemExit(f"Error: Component '{args.component_path}' not found.")
            print(f"Deleted component '{args.component_path}'")
            return 0
        if args.delete_cmd == "working":
            ok = ws.delete_working_version(proot, args.component_path, args.version)
            if not ok:
                raise SystemExit(f"Error: Working v{args.version:03d} not found in '{args.component_path}'.")
            print(f"Deleted {args.component_path}/working/v{args.version:03d}")
            return 0
        if args.delete_cmd == "repo":
            if args.version is not None:
                ok = ws.delete_repo_version(proot, args.task, args.asset_path, args.version)
                msg = f"Deleted {args.task}/repo/{args.asset_path}/v{args.version:03d}"
            else:
                ok = ws.delete_repo_asset(proot, args.task, args.asset_path)
                msg = f"Deleted {args.task}/repo/{args.asset_path}"
            if not ok:
                raise SystemExit("Error: Target repo asset/version not found.")
            print(msg)
            return 0
        if args.delete_cmd == "publish":
            if args.version is not None:
                ok = ws.delete_published_version(proot, args.task, args.deliverable_name, args.version)
                msg = f"Deleted {args.task}/published/{args.deliverable_name}/v{args.version:03d}"
            else:
                ok = ws.delete_published_deliverable(proot, args.task, args.deliverable_name)
                msg = f"Deleted {args.task}/published/{args.deliverable_name}"
            if not ok:
                raise SystemExit("Error: Target published deliverable/version not found.")
            print(msg)
            return 0

    if args.command == "reaper":
        from obol.plugins.reaper_installer import ReaperInstaller

        installer = ReaperInstaller(active_hub)
        res_dir = Path(args.resource_dir) if getattr(args, "resource_dir", None) else None

        if args.reaper_cmd == "status" or not args.reaper_cmd:
            st = installer.status(resource_dir=res_dir)
            if getattr(args, "json", False):
                print(json.dumps(st))
            else:
                print(f"REAPER Resource Dir: {st['resource_dir'] or 'Not found'} (exists={st['resource_dir_exists']})")
                print(f"REAPER Executable:   {st['executable'] or 'Not configured'} (exists={st['executable_exists']})")
                print(f"Scripts Installed:   {len(st['scripts_installed'])} ({'OK' if st['all_scripts_installed'] else 'Incomplete'})")
                print(f"Actions Registered:  {len(st['actions_registered'])}")
                print(f"Startup Auto-Bridge: {st['startup_hook_installed']}")
                print(f"Bridge Connected:    {st['bridge_connected']} ({st['reaper_version'] or 'offline'})")
            return 0

        if args.reaper_cmd == "install":
            st = installer.install(
                resource_dir=res_dir,
                auto_start_bridge=not args.no_autostart,
                executable_override=args.exe,
            )
            if args.json:
                print(json.dumps({"ok": True, "status": st}))
            else:
                print(f"Installed Obol REAPER integration into {st['resource_dir']}")
                print(f"Actions registered: {len(st['actions_registered'])} | Startup bridge: {st['startup_hook_installed']}")
                if st["toolbar_menu_path"]:
                    print(f"Toolbar MenuSet exported: {st['toolbar_menu_path']}")
            return 0

        if args.reaper_cmd == "uninstall":
            st = installer.uninstall(resource_dir=res_dir)
            if args.json:
                print(json.dumps({"ok": True, "status": st}))
            else:
                print(f"Uninstalled Obol REAPER integration from {st.get('resource_dir') or 'REAPER'}")
            return 0

        if args.reaper_cmd == "ui":
            from obol.gui.reaper_dialogs import launch_reaper_dialog

            return launch_reaper_dialog(
                hub=active_hub,
                mode=args.mode,
                active_rpp=args.rpp,
                project=args.project,
                component=args.component,
            )

        if args.reaper_cmd == "increment-save":
            from obol.plugins.reaper_bridge import ReaperBridgeClient

            bridge = ReaperBridgeClient(active_hub)
            if not bridge.is_connected():
                err = {"ok": False, "error": "REAPER bridge is offline. Start REAPER with Obol Bridge running."}
                if args.json:
                    print(json.dumps(err))
                    return 1
                raise SystemExit(f"Error: {err['error']}")

            st = bridge.get_state()
            cand_rpp = str(getattr(args, "rpp", "") or "").strip() or st.active_rpp
            ctx_inc = ws.resolve_working_file_context(Path(cand_rpp)) if cand_rpp else None

            if ctx_inc is not None and not getattr(args, "project", "") and not getattr(args, "task", ""):
                target_proot = ctx_inc.project_root
                target_comp = ctx_inc.component_path
                src_ver: Optional[int] = ctx_inc.working_version
            else:
                _, target_proot = _resolve_project_root(active_hub, getattr(args, "project", "") or None)
                target_comp = str(getattr(args, "task", "") or (ctx_inc.component_path if ctx_inc else "")).strip()
                if not target_comp:
                    err = {"ok": False, "error": "Could not determine component path. Pass -t/--task or open an Obol working .rpp."}
                    if args.json:
                        print(json.dumps(err))
                        return 1
                    raise SystemExit(f"Error: {err['error']}")
                src_ver = ctx_inc.working_version if (ctx_inc and ctx_inc.component_path == target_comp) else None

            prep = ws.prepare_next_working_version(
                target_proot,
                target_comp,
                source_version=src_ver,
                extension=".rpp",
            )
            target_rpp = Path(prep["primary_file"])
            ver_dir = Path(prep["version_dir"])
            try:
                save_res = bridge.save_project_as(target_rpp, ensure_open=True)
                if not target_rpp.is_file():
                    raise FileNotFoundError(f"REAPER did not create target file: {target_rpp}")
            except Exception as exc:
                if ver_dir.is_dir() and not any(ver_dir.iterdir()):
                    ver_dir.rmdir()
                err = {"ok": False, "error": str(exc)}
                if args.json:
                    print(json.dumps(err))
                    return 1
                raise SystemExit(f"Error: {err['error']}")

            bundle = ws.register_saved_working_version(
                target_proot,
                target_comp,
                version=int(prep["version"]),
                primary_file=target_rpp,
                parent_version=int(prep["parent_version"]),
                comment=args.comment or f"Increment saved from REAPER ({prep['version_label']})",
            )
            primary_abs = (target_proot / target_comp / bundle.primary_file).resolve()
            res = {
                "ok": True,
                "version": bundle.version,
                "version_label": bundle.version_label,
                "parent_version": bundle.parent_version,
                "primary_file": str(primary_abs),
                "component_path": target_comp,
                "active_rpp": str(save_res.get("active_rpp") or primary_abs),
                "switched_in_place": bool(save_res.get("switched_in_place", True)),
                "reloaded": bool(save_res.get("reloaded", False)),
                "reaper_version": str(save_res.get("reaper_version") or st.reaper_version or ""),
            }
            if args.json:
                print(json.dumps(res))
            else:
                suffix = (
                    " (reloaded — upgrade REAPER to 7.34+ for in-place Save As without reloading)"
                    if (res["reloaded"] or not res["switched_in_place"])
                    else ""
                )
                print(f"Increment saved {target_comp}/{bundle.folder_rel} -> {primary_abs}{suffix}")
            return 0

        if args.reaper_cmd == "update-media":
            from obol.plugins.reaper import ReaperPlugin
            from obol.plugins.reaper_bridge import ReaperBridgeClient

            rpp_arg = str(getattr(args, "rpp", "") or "").strip()
            rpp_cand = Path(rpp_arg) if rpp_arg else None
            ctx_rpp = ws.resolve_working_file_context(rpp_cand) if (rpp_cand and rpp_cand.is_file()) else None
            proot: Optional[Path] = None
            if getattr(args, "project", ""):
                _, proot = _resolve_project_root(active_hub, args.project)
            elif ctx_rpp is not None:
                proot = ctx_rpp.project_root
            else:
                try:
                    _, proot = _resolve_project_root(active_hub, None)
                except SystemExit:
                    proot = None

            if args.offline:
                if not rpp_cand or not rpp_cand.is_file() or proot is None:
                    err = {"ok": False, "error": "--offline requires a valid --rpp inside an Obol project (or pass -p/--project)."}
                    if args.json:
                        print(json.dumps(err))
                        return 1
                    raise SystemExit(f"Error: {err['error']}")
                refs = ReaperPlugin.find_outdated_rpp_references(rpp_cand, proot, ws)
                outdated = [r for r in refs if r.get("update_available")]
                updated_count = 0
                if not args.check and outdated:
                    upd_res = ReaperPlugin.update_rpp_references(rpp_cand, proot, ws)
                    updated_count = int(upd_res.get("updated_count", 0))
                payload = {
                    "ok": True,
                    "mode": "offline",
                    "rpp": str(rpp_cand.resolve()),
                    "matched_count": len(refs),
                    "outdated_count": len(outdated),
                    "updated_count": updated_count,
                    "checked_only": bool(args.check),
                    "items": [
                        {
                            "component": r["component"],
                            "kind": r["kind"],
                            "asset_key": r["asset_key"],
                            "media_kind": r.get("media_kind", "media"),
                            "current_version": r["current_version"],
                            "latest_version": r["latest_version"],
                            "update_available": bool(r["update_available"]),
                            "raw_reference": r["raw_reference"],
                            "latest_file": str(r["latest_file"]),
                        }
                        for r in refs
                    ],
                }
                if args.json:
                    print(json.dumps(payload))
                else:
                    print(
                        f"Offline .rpp scan ({rpp_cand.name}): {len(refs)} tracked reference(s), "
                        f"{len(outdated)} outdated, {updated_count} relinked."
                    )
                return 0

            bridge = ReaperBridgeClient(active_hub)
            if not bridge.is_connected():
                if rpp_cand and rpp_cand.is_file() and proot is not None:
                    refs = ReaperPlugin.find_outdated_rpp_references(rpp_cand, proot, ws)
                    outdated = [r for r in refs if r.get("update_available")]
                    updated_count = 0
                    if not args.check and outdated:
                        upd_res = ReaperPlugin.update_rpp_references(rpp_cand, proot, ws)
                        updated_count = int(upd_res.get("updated_count", 0))
                    payload = {
                        "ok": True,
                        "mode": "offline_fallback",
                        "rpp": str(rpp_cand.resolve()),
                        "matched_count": len(refs),
                        "outdated_count": len(outdated),
                        "updated_count": updated_count,
                        "checked_only": bool(args.check),
                    }
                    if args.json:
                        print(json.dumps(payload))
                    else:
                        print(f"Bridge offline; .rpp scan ({rpp_cand.name}): {len(outdated)} outdated, {updated_count} relinked.")
                    return 0
                err = {"ok": False, "error": "REAPER bridge is offline. Open REAPER with Obol Bridge or pass --offline --rpp <path>."}
                if args.json:
                    print(json.dumps(err))
                    return 1
                raise SystemExit(f"Error: {err['error']}")

            st = bridge.get_state()
            if proot is None and st.active_rpp:
                act_ctx = ws.resolve_working_file_context(Path(st.active_rpp))
                if act_ctx is not None:
                    proot = act_ctx.project_root

            session_items = bridge.query_session_media()
            resolved_items: list[dict[str, Any]] = []
            for sit in session_items:
                info = ws.resolve_reaper_session_item(proot, sit)
                if info is not None:
                    resolved_items.append(info)

            outdated_items = [it for it in resolved_items if it.get("update_available")]
            take_updates: list[dict[str, Any]] = []
            replacements: dict[str, str] = {}
            for it in outdated_items:
                latest_path = Path(str(it["latest_file"]))
                curr_path = Path(str(it["current_file"]))
                replacements[str(curr_path)] = str(latest_path)
                meta_root = str(proot.resolve()) if proot else str((it.get("obol_ext") or {}).get("project_root") or "")
                take_updates.append({
                    "take_guid": str(it.get("take_guid") or ""),
                    "item_guid": str(it.get("item_guid") or ""),
                    "old_path": str(curr_path),
                    "target_path": str(latest_path),
                    "asset_meta": {
                        "project_root": meta_root,
                        "scope": str(it["kind"]),
                        "component": str(it["component"]),
                        "asset_key": str(it["asset_key"]),
                        "version": int(it["latest_version"]),
                        "file_path": str(latest_path.resolve()),
                        "file_name": latest_path.name,
                        "media_kind": str(it.get("media_kind") or ("midi" if latest_path.suffix.lower() in (".mid", ".midi") else "media")),
                    },
                })

            upd_result: dict[str, Any] = {}
            if not args.check and take_updates:
                upd_result = bridge.update_media_sources(
                    replacements=replacements,
                    take_updates=take_updates,
                    update_mode=args.mode,
                    midi_mode=args.midi_mode,
                    match_length=args.match_length,
                )

            payload = {
                "ok": True,
                "mode": "live",
                "session_takes": len(session_items),
                "matched_count": len(resolved_items),
                "outdated_count": len(outdated_items),
                "updated_takes": int(upd_result.get("updated_takes", 0)),
                "updated_items": int(upd_result.get("updated_items", 0)),
                "updated_midi_takes": int(upd_result.get("updated_midi_takes", 0)),
                "updated_media_takes": int(upd_result.get("updated_media_takes", 0)),
                "checked_only": bool(args.check),
                "items": [
                    {
                        "track_name": it.get("track_name", ""),
                        "take_name": it.get("take_name", ""),
                        "is_midi": bool(it.get("is_midi")),
                        "midi_storage": it.get("midi_storage", ""),
                        "matched_by": it.get("matched_by", ""),
                        "component": it["component"],
                        "kind": it["kind"],
                        "asset_key": it["asset_key"],
                        "current_version": it["current_version"],
                        "latest_version": it["latest_version"],
                        "update_available": bool(it["update_available"]),
                    }
                    for it in resolved_items
                ],
            }
            if args.json:
                print(json.dumps(payload))
            else:
                print(
                    f"REAPER session scan: {len(resolved_items)} Obol asset take(s), "
                    f"{len(outdated_items)} outdated, {payload['updated_takes']} take(s) updated."
                )
            return 0

        rpp_path = Path(args.rpp)
        ctx = ws.resolve_working_file_context(rpp_path)

        if args.reaper_cmd == "context":
            if ctx is None:
                out = {"found": False, "rpp": str(rpp_path)}
            else:
                out = {
                    "found": True,
                    "project_name": ctx.project_name,
                    "project_root": str(ctx.project_root),
                    "component_path": ctx.component_path,
                    "working_version": ctx.working_version,
                    "working_label": f"v{ctx.working_version:03d}",
                    "deliverables": sorted(ctx.snapshot.published_deliverables.keys()),
                }
            if args.json:
                print(json.dumps(out))
            elif ctx is None:
                print(f"Not an Obol working file: {rpp_path}")
            else:
                print(f"{ctx.project_name} / {ctx.component_path} / working/v{ctx.working_version:03d}")
            return 0

        if ctx is None:
            err = {"ok": False, "error": f"File is not inside an Obol working/vNNN/ folder: {rpp_path}"}
            if getattr(args, "json", False):
                print(json.dumps(err))
                return 1
            raise SystemExit(f"Error: {err['error']}")

        if args.reaper_cmd == "version-up":
            bundle = ws.version_up_working(
                project_root=ctx.project_root,
                component_path=ctx.component_path,
                comment=args.comment,
                source_version=ctx.working_version,
            )
            primary_abs = (ctx.project_root / ctx.component_path / bundle.primary_file).resolve()
            res = {
                "ok": True,
                "version": bundle.version,
                "version_label": bundle.version_label,
                "primary_file": str(primary_abs),
                "component_path": ctx.component_path,
            }
            if args.json:
                print(json.dumps(res))
            else:
                print(f"Created {ctx.component_path}/{bundle.folder_rel} -> {primary_abs}")
            return 0

        if args.reaper_cmd == "prepare-working":
            prep = ws.prepare_next_working_version(
                project_root=ctx.project_root,
                component_path=ctx.component_path,
                source_version=ctx.working_version,
                extension=rpp_path.suffix or ".rpp",
            )
            res = {
                "ok": True,
                "version": prep["version"],
                "version_label": prep["version_label"],
                "parent_version": prep["parent_version"],
                "folder_rel": prep["folder_rel"],
                "version_dir": str(prep["version_dir"]),
                "primary_file": str(prep["primary_file"]),
                "primary_rel": prep["primary_rel"],
                "component_path": ctx.component_path,
            }
            if args.json:
                print(json.dumps(res))
            else:
                print(str(prep["primary_file"]))
            return 0

        if args.reaper_cmd == "register-working":
            bundle = ws.register_saved_working_version(
                project_root=ctx.project_root,
                component_path=ctx.component_path,
                version=ctx.working_version,
                primary_file=rpp_path,
                parent_version=int(getattr(args, "parent_version", 0) or 0),
                comment=args.comment,
            )
            primary_abs = (ctx.project_root / ctx.component_path / bundle.primary_file).resolve()
            res = {
                "ok": True,
                "version": bundle.version,
                "version_label": bundle.version_label,
                "parent_version": bundle.parent_version,
                "primary_file": str(primary_abs),
                "component_path": ctx.component_path,
            }
            if args.json:
                print(json.dumps(res))
            else:
                print(f"Registered {ctx.component_path}/{bundle.folder_rel} -> {primary_abs}")
            return 0

        if args.reaper_cmd == "collect":
            collected = ws.collect_external_dependencies(
                project_root=ctx.project_root,
                component_path=ctx.component_path,
                working_version=ctx.working_version,
            )
            res = {
                "ok": True,
                "collected_count": len(collected),
                "assets": [a.asset_path for a in collected],
            }
            if args.json:
                print(json.dumps(res))
            else:
                print(f"Collected {len(collected)} external media file(s) into repo/.")
            return 0

        if args.reaper_cmd == "prepare-publish":
            deliv_path, ver_num, export_dir = ws.prepare_publish_export_folder(
                project_root=ctx.project_root,
                component_path=ctx.component_path,
                deliverable_name=args.name,
                target_version=args.into_version,
            )
            res = {
                "ok": True,
                "deliverable_path": deliv_path,
                "version": ver_num,
                "version_label": f"v{ver_num:03d}",
                "export_dir": str(export_dir.resolve()),
                "source_working_version": ctx.working_version,
            }
            if args.json:
                print(json.dumps(res))
            else:
                print(f"Prepared export folder: {export_dir}")
            return 0

        if args.reaper_cmd == "sync-publish":
            deliv_path = ws.normalize_deliverable_name(args.name)
            ver_dir = ctx.project_root / ctx.component_path / "published" / deliv_path / f"v{args.version:03d}"
            bundle = ws.sync_published_folder(
                project_root=ctx.project_root,
                component_path=ctx.component_path,
                deliverable_name=deliv_path,
                version=args.version,
                source_working_version=ctx.working_version,
                comment=args.comment,
            )
            if bundle is None:
                if ver_dir.is_dir() and not any(ver_dir.iterdir()):
                    ver_dir.rmdir()
                res = {"ok": False, "empty": True, "error": "No rendered files found in export folder."}
                if args.json:
                    print(json.dumps(res))
                    return 1
                raise SystemExit("Error: No rendered files found in export folder.")
            if args.tag:
                ws.update_published_metadata(
                    project_root=ctx.project_root,
                    component_path=ctx.component_path,
                    deliverable_name=deliv_path,
                    version=bundle.version,
                    tags=list(dict.fromkeys(list(bundle.tags) + list(args.tag))),
                )
            res = {
                "ok": True,
                "deliverable_path": deliv_path,
                "version": bundle.version,
                "version_label": bundle.version_label,
                "files": [f.rel_path for f in bundle.files],
                "source_working_version": bundle.source_working_version,
            }
            if args.json:
                print(json.dumps(res))
            else:
                print(f"Synced published/{deliv_path}/{bundle.version_label} ({len(bundle.files)} file(s))")
            return 0

    if args.command == "resolve":
        from obol.plugins.resolve_bridge import ResolveBridgeClient
        from obol.plugins.resolve_installer import ResolveInstaller
        from obol.plugins.resolve_scripts import RESOLVE_UTILITY_SCRIPTS

        installer = ResolveInstaller(active_hub)
        sdir = Path(args.scripts_dir) if getattr(args, "scripts_dir", None) else None
        allow_studio = not getattr(args, "no_studio_api", False)

        if args.resolve_cmd == "status" or not args.resolve_cmd:
            st = installer.status(scripts_dir=sdir, allow_studio_api=allow_studio)
            if getattr(args, "json", False):
                print(json.dumps(st))
            else:
                print(f"Resolve Scripts Dir: {st['scripts_dir'] or 'Not found'} (exists={st['scripts_dir_exists']})")
                print(f"Resolve Executable:  {st['executable'] or 'Not configured'} (exists={st['executable_exists']})")
                print(
                    f"Utility Scripts:     {len(st['scripts_installed'])}/{len(RESOLVE_UTILITY_SCRIPTS)} "
                    f"| Deliver: {st['deliver_script_installed']}"
                )
                print(f"Bridge Status:       {st['bridge_mode']} (connected={st['bridge_connected']})")
            return 0

        if args.resolve_cmd == "install":
            st = installer.install(
                scripts_dir=sdir,
                executable_override=args.exe,
                allow_studio_api=allow_studio,
                auto_start_bridge=args.auto_start_bridge,
            )
            if args.json:
                print(json.dumps({"ok": True, "status": st}))
            else:
                print(f"Installed Obol DaVinci Resolve scripts into {st['scripts_dir']}")
            return 0

        if args.resolve_cmd == "uninstall":
            st = installer.uninstall(scripts_dir=sdir, allow_studio_api=allow_studio)
            if args.json:
                print(json.dumps({"ok": True, "status": st}))
            else:
                print(f"Uninstalled Obol scripts from {st.get('scripts_dir') or 'DaVinci Resolve'}")
            return 0

        if args.resolve_cmd == "bind":
            bridge = ResolveBridgeClient(active_hub, allow_studio_api=False)
            if args.project and args.task:
                bridge.set_project_binding(args.resolve_project, args.project, args.task)
            binding = bridge.get_project_binding(args.resolve_project)
            out = {"resolve_project": args.resolve_project, "binding": binding}
            if args.json:
                print(json.dumps(out))
            else:
                print(f"{args.resolve_project} -> {binding}")
            return 0

        if args.resolve_cmd == "ui":
            from obol.gui.resolve_dialogs import launch_resolve_dialog

            return launch_resolve_dialog(
                hub=active_hub,
                mode=args.mode,
                context_file=args.context_file,
                result_file=args.result_file,
                project=args.project,
                component=args.component,
            )

        if args.resolve_cmd == "list-projects":
            bridge = ResolveBridgeClient(active_hub, allow_studio_api=allow_studio)
            listing = bridge.list_projects(database_name=args.database, folder_path=args.folder)
            if args.json:
                print(json.dumps(listing))
            else:
                print(f"Database: {listing.get('database_name') or 'Default'} | Folder: {listing.get('folder_path') or '/'}")
                for pname in listing.get("projects") or []:
                    mark = " *" if pname == listing.get("current_project") else ""
                    print(f"  - {pname}{mark}")
            return 0

        _, proot = _resolve_project_root(active_hub, getattr(args, "project", None))
        if args.resolve_cmd == "link":
            from obol.core.models import ResolveProjectLink

            if args.unlink:
                snap = ws.set_resolve_link(proot, args.task, None)
            elif args.resolve_project:
                snap = ws.set_resolve_link(
                    proot,
                    args.task,
                    ResolveProjectLink(
                        project_name=args.resolve_project,
                        database_name=args.database,
                        database_type=args.database_type,
                        folder_path=args.folder,
                    ),
                )
            else:
                from obol.core.storage import load_component_snapshot

                snap = load_component_snapshot(proot, args.task)
            link_dict = snap.resolve_link.to_dict() if snap.resolve_link else None
            out = {"component": snap.component_path, "resolve_link": link_dict}
            if args.json:
                print(json.dumps(out))
            else:
                print(f"{snap.component_path} -> {link_dict}")
            return 0

        if args.resolve_cmd == "open":
            from obol.core.storage import load_component_snapshot

            snap = load_component_snapshot(proot, args.task)
            if not snap.resolve_link or not snap.resolve_link.project_name:
                raise SystemExit(
                    f"Error: Component '{args.task}' has no linked DaVinci Resolve project. "
                    "Run `obol resolve link` first."
                )
            latest_drp: Optional[Path] = None
            if snap.working_versions:
                cand = (proot / snap.component_path / snap.working_versions[-1].primary_file).resolve()
                if cand.is_file() and cand.suffix.lower() == ".drp":
                    latest_drp = cand
            bridge = ResolveBridgeClient(active_hub, allow_studio_api=allow_studio)
            res = bridge.open_or_stage_project(
                snap.resolve_link.project_name,
                database_name=snap.resolve_link.database_name,
                database_type=snap.resolve_link.database_type,
                folder_path=snap.resolve_link.folder_path,
                create_if_missing=args.create_if_missing,
                latest_drp=latest_drp,
                launch_if_offline=not args.no_launch,
            )
            if args.json:
                print(json.dumps(res))
            else:
                print(f"Resolve open ({res.get('mode')}): {snap.resolve_link.project_name}")
            return 0

        if args.resolve_cmd in ("snapshot", "save-version", "register-version"):
            from obol.plugins.resolve_snapshot import save_resolve_version

            if args.resolve_cmd == "register-version":
                ctx_data: dict[str, Any] = {}
                if args.context_file and Path(args.context_file).is_file():
                    try:
                        loaded = json.loads(Path(args.context_file).read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            ctx_data = loaded
                    except (OSError, json.JSONDecodeError):
                        ctx_data = {}
                bundle = save_resolve_version(
                    ws,
                    None,
                    proot,
                    args.task,
                    comment=args.comment,
                    drp_path=Path(args.drp),
                    context=ctx_data,
                    copy_mode="copy" if args.copy else "move",
                )
            else:
                from obol.plugins.resolve_snapshot import ResolveOfflineError, ResolveProjectMismatchError

                bridge = ResolveBridgeClient(active_hub, allow_studio_api=allow_studio)
                try:
                    bundle = save_resolve_version(
                        ws, bridge, proot, args.task, comment=args.comment, on_mismatch=args.on_mismatch
                    )
                except (ResolveOfflineError, ResolveProjectMismatchError) as exc:
                    raise SystemExit(f"Error: {exc}")
            out = {
                "ok": True,
                "version": bundle.version,
                "version_label": bundle.version_label,
                "primary_file": bundle.primary_file,
                "resolve_project": str(bundle.custom.get("resolve_project", "")),
                "custom": dict(bundle.custom),
            }
            if args.json:
                print(json.dumps(out))
            else:
                print(f"Saved version {bundle.version_label} -> {bundle.primary_file}")
            return 0

        if args.resolve_cmd == "restore":
            from obol.core.models import ResolveProjectLink
            from obol.core.storage import load_component_snapshot
            from obol.plugins.resolve_snapshot import restore_resolve_version

            snap = load_component_snapshot(proot, args.task)
            if not snap.working_versions:
                raise SystemExit(f"Error: Component '{args.task}' has no saved .drp versions.")
            version = args.version if args.version is not None else snap.working_versions[-1].version
            bridge = ResolveBridgeClient(active_hub, allow_studio_api=allow_studio)
            try:
                res = restore_resolve_version(
                    ws,
                    bridge,
                    proot,
                    args.task,
                    version,
                    mode="rollback" if args.rollback else "copy",
                    target_name=args.as_name,
                    folder_path=(args.folder.strip() or None),
                    open_after=not args.no_open,
                )
            except FileNotFoundError as exc:
                raise SystemExit(f"Error: {exc}")
            if args.relink and not args.rollback:
                ws.set_resolve_link(
                    proot,
                    args.task,
                    ResolveProjectLink(
                        project_name=res["project_name"],
                        database_name=(snap.resolve_link.database_name if snap.resolve_link else ""),
                        database_type=(snap.resolve_link.database_type if snap.resolve_link else ""),
                        folder_path=(args.folder.strip() or (snap.resolve_link.folder_path if snap.resolve_link else "")),
                    ),
                )
            if args.json:
                print(json.dumps(res))
            else:
                verb = "Rolled back to" if args.rollback else "Restored"
                print(f"{verb} v{version:03d} in Resolve as '{res['project_name']}'")
            return 0

        if args.resolve_cmd == "prepare-publish":
            deliv_path, ver_num, export_dir = ws.prepare_publish_export_folder(
                project_root=proot,
                component_path=args.task,
                deliverable_name=args.name,
                target_version=args.into_version,
            )
            res = {
                "ok": True,
                "deliverable_path": deliv_path,
                "version": ver_num,
                "version_label": f"v{ver_num:03d}",
                "export_dir": str(export_dir.resolve()),
            }
            if args.json:
                print(json.dumps(res))
            else:
                print(f"Prepared export folder: {export_dir}")
            return 0

        if args.resolve_cmd == "sync-publish":
            deliv_path = ws.normalize_deliverable_name(args.name)
            ver_dir = proot / args.task / "published" / deliv_path / f"v{args.version:03d}"
            bundle = ws.sync_published_folder(
                project_root=proot,
                component_path=args.task,
                deliverable_name=deliv_path,
                version=args.version,
                source_working_version=args.from_working,
                comment=args.comment,
            )
            if bundle is None:
                if ver_dir.is_dir() and not any(ver_dir.iterdir()):
                    ver_dir.rmdir()
                res = {"ok": False, "empty": True, "error": "No rendered files found in export folder."}
                if args.json:
                    print(json.dumps(res))
                    return 1
                raise SystemExit("Error: No rendered files found in export folder.")
            if args.tag:
                ws.update_published_metadata(
                    project_root=proot,
                    component_path=args.task,
                    deliverable_name=deliv_path,
                    version=bundle.version,
                    tags=list(dict.fromkeys(list(bundle.tags) + list(args.tag))),
                )
            res = {
                "ok": True,
                "deliverable_path": deliv_path,
                "version": bundle.version,
                "version_label": bundle.version_label,
                "files": [f.rel_path for f in bundle.files],
                "source_working_version": bundle.source_working_version,
            }
            if args.json:
                print(json.dumps(res))
            else:
                print(f"Synced published/{deliv_path}/{bundle.version_label} ({len(bundle.files)} file(s))")
            return 0

    if args.command == "filmcraft":
        from obol.plugins.filmcraft_bridge import FilmCraftBridgeClient
        from obol.plugins.filmcraft_installer import FilmCraftInstaller

        installer = FilmCraftInstaller(active_hub)
        bridge = FilmCraftBridgeClient(active_hub)
        idir = Path(args.install_dir) if getattr(args, "install_dir", None) else None

        if args.filmcraft_cmd == "status" or not args.filmcraft_cmd:
            st = installer.status(install_dir=idir, query_live=False)
            if getattr(args, "json", False):
                print(json.dumps(st))
            else:
                print(f"FilmCraft Install Dir: {st['install_dir'] or 'Not found'} (exists={st['install_dir_exists']})")
                print(f"FilmCraft Executable:  {st['executable'] or 'Not configured'} (exists={st['executable_exists']})")
                print(f"FilmCraft CLI:         {st['cli_executable'] or 'Not found'} ({st['cli_version'] or 'n/a'})")
                print(f"Bridge Config Sync:    {st['config_in_sync']} ({st['config_detail']})")
                print(f"Live Control Bridge:   {st['bridge_connected']} ({st['control_host']}:{st['control_port']})")
            return 0

        if args.filmcraft_cmd == "install":
            st = installer.install(
                install_dir=idir,
                executable_override=args.exe,
                control_port=args.port,
            )
            if args.json:
                print(json.dumps({"ok": True, "status": st}))
            else:
                print(f"Configured FilmCraft integration ({st['install_dir']}) on port {st['control_port']}")
            return 0

        if args.filmcraft_cmd == "uninstall":
            st = installer.uninstall()
            if args.json:
                print(json.dumps({"ok": True, "status": st}))
            else:
                print("Removed FilmCraft bridge configuration and launcher.")
            return 0

        if args.filmcraft_cmd == "launch":
            fc_path = Path(args.fcproj) if args.fcproj else None
            proc = bridge.launch_app(fcproj_path=fc_path, with_control=not args.no_control)
            print(f"Launched FilmCraft (pid={proc.pid}, control={not args.no_control})")
            return 0

        if args.filmcraft_cmd == "presets":
            presets = bridge.list_export_presets(args.query)
            if args.json:
                print(json.dumps({"presets": presets}))
            else:
                for pr in presets:
                    print(f"- [{pr.get('category', '')}] {pr.get('name', '')} (.{pr.get('extension', '')})")
            return 0

        if args.filmcraft_cmd == "ui":
            from obol.gui.filmcraft_dialogs import launch_filmcraft_dialog

            return launch_filmcraft_dialog(
                hub=active_hub,
                mode=args.mode,
                active_fcproj=args.fcproj,
                project=args.project,
                component=args.component,
            )

        if args.filmcraft_cmd == "inspect":
            fc_path = Path(args.fcproj) if args.fcproj else None
            res = bridge.inspect_project(project_path=fc_path)
            print(json.dumps(res, indent=2 if not args.json else None))
            return 0

        if args.filmcraft_cmd == "import":
            fc_path = Path(args.fcproj) if args.fcproj else None
            res = bridge.import_media(
                [Path(f) for f in args.files],
                bin_path=args.bin,
                place_on_timeline=args.place,
                project_path=fc_path,
            )
            if args.json:
                print(json.dumps({"ok": True, **res}))
            else:
                print(f"Imported {res.get('imported', len(args.files))} file(s) into bin '{res.get('bin', 'Root')}'")
            return 0

        if args.filmcraft_cmd in ("context", "version-up", "collect"):
            fc_path = Path(args.fcproj)
            ctx = ws.resolve_working_file_context(fc_path)
            if args.filmcraft_cmd == "context":
                if ctx is None:
                    out = {"found": False, "fcproj": str(fc_path)}
                else:
                    out = {
                        "found": True,
                        "project_name": ctx.project_name,
                        "project_root": str(ctx.project_root),
                        "component_path": ctx.component_path,
                        "working_version": ctx.working_version,
                        "working_label": f"v{ctx.working_version:03d}",
                        "deliverables": sorted(ctx.snapshot.published_deliverables.keys()),
                    }
                if args.json:
                    print(json.dumps(out))
                elif ctx is None:
                    print(f"Not an Obol working file: {fc_path}")
                else:
                    print(f"{ctx.project_name} / {ctx.component_path} / working/v{ctx.working_version:03d}")
                return 0

            if ctx is None:
                err = {"ok": False, "error": f"File is not inside an Obol working/vNNN/ folder: {fc_path}"}
                if args.json:
                    print(json.dumps(err))
                    return 1
                raise SystemExit(f"Error: {err['error']}")

            if args.filmcraft_cmd == "version-up":
                bundle = ws.version_up_working(
                    project_root=ctx.project_root,
                    component_path=ctx.component_path,
                    comment=args.comment,
                    source_version=ctx.working_version,
                )
                primary_abs = (ctx.project_root / ctx.component_path / bundle.primary_file).resolve()
                res = {
                    "ok": True,
                    "version": bundle.version,
                    "version_label": bundle.version_label,
                    "primary_file": str(primary_abs),
                    "component_path": ctx.component_path,
                }
                if args.json:
                    print(json.dumps(res))
                else:
                    print(f"Created {ctx.component_path}/{bundle.folder_rel} -> {primary_abs}")
                return 0

            collected = ws.collect_external_dependencies(
                project_root=ctx.project_root,
                component_path=ctx.component_path,
                working_version=ctx.working_version,
            )
            res = {
                "ok": True,
                "collected_count": len(collected),
                "assets": [a.asset_path for a in collected],
            }
            if args.json:
                print(json.dumps(res))
            else:
                print(f"Collected {len(collected)} external media file(s) into repo/.")
            return 0

        if args.filmcraft_cmd in ("export", "render-still", "interchange"):
            fc_path = Path(args.fcproj) if getattr(args, "fcproj", "") else None
            ctx = ws.resolve_working_file_context(fc_path) if fc_path else None
            if ctx is not None:
                proot = ctx.project_root
                comp_path = args.task or ctx.component_path
                work_ver: Optional[int] = ctx.working_version
            else:
                if not args.task:
                    raise SystemExit("Error: Pass -t/--task or --fcproj inside an Obol working/vNNN/ folder.")
                _, proot = _resolve_project_root(active_hub, getattr(args, "project", None))
                comp_path = args.task
                work_ver = None
                if fc_path is None and not bridge.is_live_bridge_listening():
                    snap = load_component_snapshot(proot, comp_path)
                    if snap.working_versions and snap.working_versions[-1].primary_file:
                        cand = (proot / comp_path / snap.working_versions[-1].primary_file).resolve()
                        if cand.is_file():
                            fc_path = cand

            target_ver = getattr(args, "into_version", None)
            deliv_path, ver_num, export_dir = ws.prepare_publish_export_folder(
                project_root=proot,
                component_path=comp_path,
                deliverable_name=args.name,
                target_version=target_ver,
            )
            base_name = f"{deliv_path}_v{ver_num:03d}"

            try:
                if args.filmcraft_cmd == "export":
                    ext = "mp4"
                    if args.preset:
                        matched = [p for p in bridge.list_export_presets(args.preset) if p.get("name") == args.preset]
                        if matched and matched[0].get("extension"):
                            ext = str(matched[0]["extension"]).lstrip(".")
                    else:
                        ext = {
                            "h264": "mp4",
                            "hevc": "mp4",
                            "prores": "mov",
                            "dnxhr": "mov",
                            "apv": "mov",
                            "mjpeg": "mov",
                            "mxf-op1a": "mxf",
                            "mxf-opatom": "mxf",
                        }.get(args.format.lower(), args.format.lower())
                    out_file = export_dir / f"{base_name}.{ext}"
                    bridge.export_media(
                        out_file,
                        project_path=fc_path,
                        preset=args.preset,
                        fmt="" if args.preset else args.format,
                        sequence_id=args.sequence,
                        range_mode=args.range,
                        start_seconds=args.start,
                        end_seconds=args.end,
                        scale=args.scale,
                        quality=args.quality,
                        no_audio=args.no_audio,
                        allow_offline=args.allow_offline,
                    )
                elif args.filmcraft_cmd == "render-still":
                    out_file = export_dir / f"{base_name}_still.png"
                    bridge.render_still(
                        out_file,
                        seconds=args.seconds,
                        scale=args.scale,
                        project_path=fc_path,
                        allow_offline=args.allow_offline,
                    )
                else:
                    out_file = export_dir / f"{base_name}.{args.format}"
                    bridge.export_interchange(
                        out_file,
                        fmt=args.format,
                        sequence_id=args.sequence,
                        project_path=fc_path,
                    )

                bundle = ws.sync_published_folder(
                    project_root=proot,
                    component_path=comp_path,
                    deliverable_name=deliv_path,
                    version=ver_num,
                    source_working_version=work_ver,
                    comment=args.comment,
                )
                if bundle is None:
                    raise RuntimeError("FilmCraft export produced no output files.")
                if args.tag:
                    ws.update_published_metadata(
                        project_root=proot,
                        component_path=comp_path,
                        deliverable_name=deliv_path,
                        version=bundle.version,
                        tags=list(dict.fromkeys(list(bundle.tags) + list(args.tag))),
                    )
                res = {
                    "ok": True,
                    "deliverable_path": deliv_path,
                    "version": bundle.version,
                    "version_label": bundle.version_label,
                    "files": [f.rel_path for f in bundle.files],
                    "source_working_version": bundle.source_working_version,
                }
                if args.json:
                    print(json.dumps(res))
                else:
                    print(f"Exported & published {comp_path}/published/{deliv_path}/{bundle.version_label}")
                return 0
            except Exception as exc:
                if export_dir.is_dir() and not any(export_dir.iterdir()):
                    export_dir.rmdir()
                if args.json:
                    print(json.dumps({"ok": False, "error": str(exc)}))
                    return 1
                raise SystemExit(f"Error: {exc}")

    if args.command == "integrations":
        from obol.plugins.integrations import DCCIntegrationManager

        allow_studio = not getattr(args, "no_studio_api", False)
        mgr = DCCIntegrationManager(active_hub, allow_resolve_studio_api=allow_studio)

        if args.int_cmd == "status" or not args.int_cmd:
            reps = mgr.list_reports()
            if getattr(args, "json", False):
                print(json.dumps({"integrations": [r.to_dict() for r in reps]}))
            else:
                for r in reps:
                    print(f"- {r.display_name} [{r.key}]: {r.overall_state} | dir={r.target_dir or 'N/A'}")
            return 0

        if args.int_cmd == "install":
            tdir = Path(args.target_dir) if args.target_dir else None
            if args.all or not args.dcc:
                reps = mgr.install_all_detected()
                if args.json:
                    print(json.dumps({"ok": True, "integrations": [r.to_dict() for r in reps]}))
                else:
                    for r in reps:
                        print(f"- {r.display_name}: {r.overall_state}")
                return 0
            rep = mgr.install(
                args.dcc,
                target_dir=tdir,
                executable=args.exe,
                # --no-autostart is the REAPER __startup.lua hook; Resolve keeps its (experimental) auto-start as is
                options=({"auto_start_bridge": not args.no_autostart} if args.dcc == "reaper" else {}),
            )
            if args.json:
                print(json.dumps({"ok": True, "integration": rep.to_dict()}))
            else:
                print(f"Installed {rep.display_name}: {rep.overall_state} ({rep.target_dir})")
            return 0

        if args.int_cmd == "uninstall":
            tdir = Path(args.target_dir) if args.target_dir else None
            rep = mgr.uninstall(args.dcc, target_dir=tdir)
            if args.json:
                print(json.dumps({"ok": True, "integration": rep.to_dict()}))
            else:
                print(f"Uninstalled {rep.display_name}: {rep.overall_state}")
            return 0

        if args.int_cmd == "ui":
            from obol.gui.integrations_dialog import launch_integrations_manager

            return launch_integrations_manager(active_hub, initial_dcc=args.dcc)

    if args.command == "derive":
        from obol.core.derive import (
            DeriveDestination,
            execute_derive,
            get_operation,
            list_operations,
            resolve_source_from_snapshot,
            suggest_destination,
            suggest_repo_asset_path,
        )
        from obol.core.storage import load_component_snapshot

        if args.derive_cmd == "ops" or not args.derive_cmd:
            ops = list_operations(getattr(args, "ext", "") or None)
            if getattr(args, "json", False):
                payload = [
                    {
                        "id": op.id,
                        "label": op.label,
                        "category": op.category,
                        "description": op.description,
                        "input_extensions": sorted(op.input_extensions),
                        "output_extension": op.output_extension,
                        "options": [
                            {
                                "key": o.key,
                                "label": o.label,
                                "kind": o.kind,
                                "default": o.default,
                                "choices": [{"value": v, "label": l} for v, l in o.choices],
                            }
                            for o in op.options
                        ],
                    }
                    for op in ops
                ]
                print(json.dumps({"operations": payload}))
            else:
                for op in ops:
                    exts = ", ".join(sorted(op.input_extensions))
                    opt_keys = ", ".join(o.key for o in op.options) or "none"
                    print(f"- {op.id}: {op.label} [{exts} -> {op.output_extension}] (options: {opt_keys})")
            return 0

        if args.derive_cmd == "run":
            _pname, proot = _resolve_project_root(active_hub, args.project)
            try:
                op = get_operation(args.op)
                src_snap = load_component_snapshot(proot, args.task)
                if args.from_repo:
                    source = resolve_source_from_snapshot(
                        proot,
                        args.task,
                        src_snap,
                        kind="repo",
                        asset_path=args.from_repo,
                        version=args.version,
                        rel_path=args.file,
                    )
                else:
                    source = resolve_source_from_snapshot(
                        proot,
                        args.task,
                        src_snap,
                        kind="published",
                        deliverable_path=args.from_publish,
                        version=args.version,
                        rel_path=args.file,
                    )

                if not op.supports_extension(source.abs_path.suffix):
                    raise ValueError(
                        f"Operation '{op.id}' does not support '{source.abs_path.suffix}' files."
                    )

                opts: dict[str, str] = {}
                for raw_opt in args.opt:
                    if "=" not in raw_opt:
                        raise ValueError(f"Invalid --opt '{raw_opt}' (expected key=value).")
                    ok_key, ok_val = raw_opt.split("=", 1)
                    opts[ok_key.strip()] = ok_val.strip()

                target_comp = args.target_task.strip() or source.component_path
                if args.to:
                    mode = "same_release" if args.to == "same-release" else args.to
                    if mode == "same_release":
                        if source.kind != "published" or source.deliverable_path == "__legacy__":
                            raise ValueError("--to same-release requires a named published release source.")
                        dest = DeriveDestination(
                            mode="same_release",
                            component_path=source.component_path,
                            deliverable_name=source.deliverable_path,
                            target_version=source.version,
                            output_label=args.label.strip(),
                            comment=args.comment,
                            tags=list(args.tag),
                        )
                    elif mode == "published":
                        dest = DeriveDestination(
                            mode="published",
                            component_path=target_comp,
                            deliverable_name=args.deliverable.strip() or "main",
                            target_version=args.into_version,
                            output_label=args.label.strip(),
                            comment=args.comment,
                            tags=list(args.tag),
                        )
                    else:
                        t_snap = load_component_snapshot(proot, target_comp)
                        asset_p = args.asset.strip() or suggest_repo_asset_path(ws, t_snap, source, op)
                        dest = DeriveDestination(
                            mode="repo",
                            component_path=target_comp,
                            asset_path=asset_p,
                            comment=args.comment,
                            tags=list(args.tag),
                        )
                else:
                    dest = suggest_destination(ws, source, op)
                    if target_comp != source.component_path:
                        dest.component_path = target_comp
                        if dest.mode == "same_release":
                            dest.mode = "published"
                            dest.target_version = args.into_version
                        if dest.mode == "repo" and not args.asset.strip():
                            t_snap = load_component_snapshot(proot, target_comp)
                            dest.asset_path = suggest_repo_asset_path(ws, t_snap, source, op)
                    if args.deliverable.strip():
                        dest.mode = "published"
                        dest.deliverable_name = args.deliverable.strip()
                        dest.target_version = args.into_version
                    if args.asset.strip():
                        dest.mode = "repo"
                        dest.asset_path = args.asset.strip()
                    if args.label.strip():
                        dest.output_label = args.label.strip()
                    if args.comment:
                        dest.comment = args.comment
                    if args.tag:
                        dest.tags = list(args.tag)

                result = execute_derive(ws, source, op, dest, options=opts)
            except Exception as exc:
                if args.json:
                    print(json.dumps({"ok": False, "error": str(exc)}))
                    return 1
                raise SystemExit(f"Error: {exc}")

            if args.json:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "op_id": result.operation.id,
                            "source": result.source.source_ref(),
                            "target_component": result.destination.component_path,
                            "output_rel_path": result.output_rel_path,
                            "output_abs_path": str(result.output_abs_path),
                            "version": result.bundle.version,
                            "asset_path": result.asset_path,
                            "deliverable_path": result.deliverable_path,
                        }
                    )
                )
            else:
                print(f"Derived {result.destination.component_path}/{result.output_rel_path} ({result.operation.label})")
            return 0

    if args.command == "gui":
        from obol.gui.app import launch_gui

        return launch_gui(
            active_hub,
            initial_project=getattr(args, "project", ""),
            initial_component=getattr(args, "component", ""),
        )

    return 0


def main() -> None:
    sys.exit(run_cli())


if __name__ == "__main__":
    main()

