"""Save Version / Restore for DaVinci Resolve: the single code path for every `.drp` archive.

Resolve keeps projects in its Project Library database, so a "version" of a Resolve component is a `.drp`
export stored in `working/vNNN/`. Every caller goes through this module:

- Obol GUI (`Save Version` button / banner, Publish "Save Version first", Restore → Roll back)
- CLI (`obol resolve save-version` / `snapshot`, `obol resolve register-version`, `obol resolve restore`)
- the Lua scripts inside Resolve (they export the `.drp` themselves and call `obol resolve register-version`)
"""

from __future__ import annotations

import getpass
import platform
import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Optional

from obol.core.models import ResolveProjectLink, VersionBundle
from obol.core.storage import load_component_snapshot, normalize_rel_path
from obol.core.workspace import ObolWorkspace
from obol.plugins.resolve_bridge import ResolveBridgeClient

MISMATCH_MODES = ("error", "switch", "current")


class ResolveOfflineError(RuntimeError):
    """Resolve isn't reachable (no Studio API and no running Obol Bridge)."""


class ResolveProjectMismatchError(RuntimeError):
    """A different Resolve project is open than the one linked to the component."""

    def __init__(self, linked_project: str, open_project: str) -> None:
        super().__init__(
            f"This component is linked to '{linked_project}', but Resolve has '{open_project}' open. "
            "Choose 'switch' (open the linked project and save it) or 'current' (save the open project instead)."
        )
        self.linked_project = linked_project
        self.open_project = open_project


def _machine_and_user() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        out["machine"] = platform.node() or ""
    except Exception:
        out["machine"] = ""
    try:
        out["user"] = getpass.getuser() or ""
    except Exception:
        out["user"] = ""
    return out


def resolve_version_metadata(context: dict[str, Any], link: Optional[ResolveProjectLink] = None) -> dict[str, Any]:
    """`custom` metadata stored on each saved version (machine/user are recorded for future team support)."""
    meta = {
        "resolve_project": str(context.get("project_name") or (link.project_name if link else "") or ""),
        "resolve_database": str(context.get("database_name") or (link.database_name if link else "") or ""),
        "resolve_folder": str(context.get("folder_path") or (link.folder_path if link else "") or ""),
        "resolve_timeline": str(context.get("timeline_name") or ""),
    }
    out: dict[str, Any] = {k: v for k, v in meta.items() if v}
    out.update(_machine_and_user())
    return out


def _state_context(bridge: ResolveBridgeClient) -> dict[str, Any]:
    st = bridge.get_state()
    if not st.connected:
        raise ResolveOfflineError(
            "DaVinci Resolve isn't connected. In Resolve run Workspace → Scripts → Obol - Start Bridge, "
            "or add an existing .drp file from disk instead."
        )
    return {
        "project_name": st.project_name,
        "database_name": st.database_name,
        "database_type": st.database_type,
        "folder_path": st.folder_path,
        "timeline_name": st.timeline_name,
    }


def save_resolve_version(
    ws: ObolWorkspace,
    bridge: Optional[ResolveBridgeClient],
    project_root: Path,
    component_path: str,
    *,
    comment: str = "",
    on_mismatch: str = "error",
    drp_path: Optional[Path] = None,
    context: Optional[dict[str, Any]] = None,
    copy_mode: str = "move",
    auto_link: bool = True,
) -> VersionBundle:
    """Stores a Resolve project as the next `working/vNNN/<component>_vNNN.drp` (disk-aware numbering).

    - With `drp_path` (e.g. exported by a Lua script) the export is skipped and that file is registered.
    - Otherwise the linked project is exported through the bridge after navigating to its database/folder.
    - `on_mismatch` decides what happens when Resolve has a different project open than the linked one:
      "error" raises ResolveProjectMismatchError, "switch" opens the linked project first, "current" saves the
      open project instead.
    - Records `custom` = resolve_project/database/folder/timeline + machine/user (also in the ledger).
    - Links the component to the saved project when it has no link yet.
    """
    if on_mismatch not in MISMATCH_MODES:
        raise ValueError(f"on_mismatch must be one of {MISMATCH_MODES}, got '{on_mismatch}'")
    norm_comp = normalize_rel_path(component_path)
    snap = load_component_snapshot(project_root, norm_comp)
    link = snap.resolve_link if (snap.resolve_link and snap.resolve_link.project_name) else None
    ctx: dict[str, Any] = {k: v for k, v in dict(context or {}).items() if v not in (None, "")}

    source = Path(drp_path) if drp_path is not None else None
    if source is None:
        if bridge is None:
            raise ResolveOfflineError("No Resolve bridge available to export the project.")
        if not ctx:
            ctx = _state_context(bridge)
        open_name = str(ctx.get("project_name") or "")

        export_linked = link is not None
        if link is not None and open_name and open_name != link.project_name:
            if on_mismatch == "error":
                raise ResolveProjectMismatchError(link.project_name, open_name)
            if on_mismatch == "switch":
                res = bridge.open_project(
                    link.project_name,
                    database_name=link.database_name,
                    database_type=link.database_type,
                    folder_path=link.folder_path,
                )
                if not res.get("opened"):
                    raise RuntimeError(f"Could not open the linked Resolve project '{link.project_name}'.")
                ctx = {
                    "project_name": link.project_name,
                    "database_name": str(res.get("database_name") or link.database_name),
                    "database_type": str(res.get("database_type") or link.database_type),
                    "folder_path": str(res.get("folder_path") or link.folder_path),
                }
            else:  # "current"
                export_linked = False

        if export_linked:
            assert link is not None
            target = link.project_name
            nav = {"database_name": link.database_name, "database_type": link.database_type, "folder_path": link.folder_path}
            ctx.setdefault("project_name", target)
            ctx["project_name"] = target
        else:
            target = open_name
            if not target:
                raise RuntimeError("No DaVinci Resolve project is open to save.")
            nav = {
                "database_name": str(ctx.get("database_name") or ""),
                "database_type": str(ctx.get("database_type") or ""),
                "folder_path": str(ctx.get("folder_path") or ""),
            }

        leaf = norm_comp.split("/")[-1]
        tmp_drp = bridge.tmp_dir / f"{leaf}_save_{uuid.uuid4().hex[:8]}.drp"
        bridge.export_project_drp(
            tmp_drp,
            with_stills_and_luts=True,
            save_first=True,
            project_name=target,
            database_name=nav["database_name"],
            database_type=nav["database_type"],
            folder_path=nav["folder_path"],
        )
        if not tmp_drp.is_file():
            raise RuntimeError("Resolve did not write the .drp file.")
        source = tmp_drp
        copy_mode = "move"
    elif not source.is_file():
        raise FileNotFoundError(f".drp file not found: {source}")

    proj_label = str(ctx.get("project_name") or (link.project_name if link else "") or source.stem)
    # Fill missing db/folder from the link only when the saved project IS the linked one.
    meta_link = link if (link is not None and ctx.get("project_name") in (None, "", link.project_name)) else None
    bundle = ws.ingest_working_files(
        project_root=project_root,
        component_path=norm_comp,
        source_paths=[source],
        comment=comment or f"Save Version ({proj_label})",
        copy_mode=copy_mode,
        custom=resolve_version_metadata(ctx, meta_link),
    )

    if link is None and auto_link and ctx.get("project_name"):
        ws.set_resolve_link(
            project_root,
            norm_comp,
            ResolveProjectLink(
                project_name=str(ctx["project_name"]),
                database_name=str(ctx.get("database_name") or ""),
                database_type=str(ctx.get("database_type") or ""),
                folder_path=str(ctx.get("folder_path") or ""),
            ),
        )
    return bundle


def _unique_project_name(bridge: ResolveBridgeClient, base: str, link: Optional[ResolveProjectLink], folder: str) -> str:
    try:
        listing = bridge.list_projects(
            database_name=link.database_name if link else "",
            database_type=link.database_type if link else "",
            folder_path=folder,
        )
        existing = {str(p) for p in (listing.get("projects") or [])}
    except Exception:
        return base
    name, n = base, 2
    while name in existing:
        name = f"{base}_{n}"
        n += 1
    return name


def restore_resolve_version(
    ws: ObolWorkspace,
    bridge: ResolveBridgeClient,
    project_root: Path,
    component_path: str,
    version: int,
    *,
    mode: str = "copy",
    target_name: str = "",
    folder_path: Optional[str] = None,
    open_after: bool = True,
) -> dict[str, Any]:
    """Restore (W7).

    - mode="copy": import `working/vNNN` as `<linked>_vNNN` to look at. The link and Obol history are unchanged.
    - mode="rollback": import it as a new project, relink the component to it and save it straight away as the
      next working version ("Rolled back from vNNN"). History stays linear; the old project stays in Resolve.
    """
    if mode not in ("copy", "rollback"):
        raise ValueError("mode must be 'copy' or 'rollback'")
    norm_comp = normalize_rel_path(component_path)
    snap = load_component_snapshot(project_root, norm_comp)
    bundle = next((v for v in snap.working_versions if v.version == version), None)
    if bundle is None or not bundle.primary_file:
        raise FileNotFoundError(f"Working version v{version:03d} not found in '{norm_comp}'.")
    drp = (project_root / norm_comp / bundle.primary_file).resolve()
    if not drp.is_file() or drp.suffix.lower() != ".drp":
        raise FileNotFoundError(f"No .drp file found for working/v{version:03d}/.")

    link = snap.resolve_link if (snap.resolve_link and snap.resolve_link.project_name) else None
    base = link.project_name if link else ws.default_resolve_project_name(project_root, norm_comp)
    base = re.sub(r"_rollback_v\d{3,}(_\d+)?$", "", base) or base  # rolling back twice: no stacked suffixes
    folder = folder_path if folder_path is not None else (link.folder_path if link else "")
    db_name = link.database_name if link else ""
    db_type = link.database_type if link else ""

    if mode == "copy":
        name = target_name.strip() or f"{base}_v{version:03d}"
        res = bridge.import_project_drp(
            drp, name, database_name=db_name, database_type=db_type, folder_path=folder, open_after=open_after
        )
        return {"mode": "copy", "project_name": name, "source_version": version, "result": res}

    name = target_name.strip() or _unique_project_name(bridge, f"{base}_rollback_v{version:03d}", link, folder)
    res = bridge.import_project_drp(
        drp, name, database_name=db_name, database_type=db_type, folder_path=folder, open_after=True
    )
    new_link = ResolveProjectLink(
        project_name=name,
        database_name=str(res.get("database_name") or db_name),
        database_type=str(res.get("database_type") or db_type),
        folder_path=str(res.get("folder_path") or folder),
    )
    ws.set_resolve_link(project_root, norm_comp, new_link)
    # The imported project is byte-identical to the .drp, so the new working version is a copy of it
    # (no second round trip through Resolve).
    tmp = bridge.tmp_dir / f"{norm_comp.split('/')[-1]}_rollback_{uuid.uuid4().hex[:8]}.drp"
    shutil.copy2(drp, tmp)
    new_bundle = save_resolve_version(
        ws,
        bridge,
        project_root,
        norm_comp,
        comment=f"Rolled back from v{version:03d}",
        drp_path=tmp,
        context={
            "project_name": name,
            "database_name": new_link.database_name,
            "database_type": new_link.database_type,
            "folder_path": new_link.folder_path,
        },
        copy_mode="move",
    )
    return {
        "mode": "rollback",
        "project_name": name,
        "source_version": version,
        "version": new_bundle.version,
        "version_label": new_bundle.version_label,
        "result": res,
    }
