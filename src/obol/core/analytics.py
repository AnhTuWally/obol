"""Qt-free Project Health, Activity Timeline & Storage Analyzer engine."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from obol.core.models import ComponentSnapshot, VersionBundle, utc_now_iso
from obol.core.storage import (
    discover_project_components,
    load_component_snapshot,
    read_component_history,
)

LEDGER_EVENT_LABELS: dict[str, str] = {
    "COMPONENT_CREATED": "Component created",
    "COMPONENT_APPEARANCE_UPDATED": "Icon/color changed",
    "WORKING_VERSIONED": "Working {version_label}",
    "WORKING_INGESTED": "Ingested working {version_label}",
    "WORKING_DISCOVERED": "Found working {version_label} on disk",
    "WORKING_METADATA_UPDATED": "Edited working {version_label} metadata",
    "WORKING_VERSION_DELETED": "Deleted working {version_label}",
    "REPO_ASSET_CREATED": "New repo asset {asset_path}",
    "REPO_INGESTED": "Ingested {asset_path} {version_label}",
    "REPO_METADATA_UPDATED": "Edited {asset_path} metadata",
    "REPO_VERSION_DELETED": "Deleted {asset_path} {version_label}",
    "REPO_ASSET_DELETED": "Deleted repo asset {asset_path}",
    "DELIVERABLE_CREATED": "New deliverable {deliverable_path}",
    "FILE_PUBLISHED": "Published {deliverable_path} {version_label}",
    "FILE_PUBLISHED_ADDED": "Added files to {deliverable_path} {version_label}",
    "PUBLISHED_METADATA_UPDATED": "Edited {deliverable_path} {version_label} metadata",
    "PUBLISHED_VERSION_DELETED": "Deleted {deliverable_path} {version_label}",
    "DELIVERABLE_DELETED": "Deleted deliverable {deliverable_path}",
    "FILE_DERIVED": "Derived {output_rel} ({op_label})",
    "RESOLVE_LINK_UPDATED": "Resolve project link changed",
}


def _has_meaningful_license(license_str: str) -> bool:
    cleaned = (license_str or "").strip().lower()
    return bool(cleaned and cleaned not in ("unspecified", "unknown", "none", "-"))


def describe_ledger_event(event_type: str, payload: dict[str, Any]) -> str:
    """Formats a ledger event + payload into a concise human-readable summary."""
    fields = dict(payload)
    if "version_label" not in fields:
        ver = fields.get("version")
        fields["version_label"] = (
            f"v{int(ver):03d}" if isinstance(ver, (int, float, str)) and str(ver).isdigit() else ""
        )
    for key in ("asset_path", "deliverable_path", "output_rel", "op_label"):
        fields.setdefault(key, "")
    template = LEDGER_EVENT_LABELS.get(event_type, event_type.replace("_", " ").capitalize())
    try:
        text = template.format(**fields)
    except (KeyError, ValueError, IndexError):
        text = template
    comment = str(payload.get("comment") or "").strip()
    if comment:
        text += f" — {comment[:60]}"
    return " ".join(text.split())


def infer_event_target(event_type: str, payload: dict[str, Any]) -> tuple[str, str, int]:
    """Maps a ledger event to (triad_type, asset_path, version) for click-to-jump navigation."""
    ver_raw = payload.get("version")
    ver = int(ver_raw) if isinstance(ver_raw, (int, float, str)) and str(ver_raw).isdigit() else 0

    if event_type.startswith("WORKING_"):
        return ("working", "", 0 if event_type == "WORKING_VERSION_DELETED" else ver)
    if event_type.startswith("REPO_"):
        apath = str(payload.get("asset_path") or "")
        if event_type == "REPO_ASSET_DELETED":
            return ("repo", "", 0)
        return ("repo", apath, 0 if event_type == "REPO_VERSION_DELETED" else ver)
    if event_type in ("DELIVERABLE_CREATED", "FILE_PUBLISHED", "FILE_PUBLISHED_ADDED", "PUBLISHED_METADATA_UPDATED"):
        dpath = str(payload.get("deliverable_path") or "main")
        return ("published", dpath, ver)
    if event_type in ("PUBLISHED_VERSION_DELETED", "DELIVERABLE_DELETED"):
        dpath = "" if event_type == "DELIVERABLE_DELETED" else str(payload.get("deliverable_path") or "main")
        return ("published", dpath, 0)
    if event_type == "FILE_DERIVED":
        dest_scope = str(payload.get("dest_scope") or payload.get("target_scope") or "").lower()
        if dest_scope == "repo":
            return ("repo", str(payload.get("asset_path") or ""), ver)
        if dest_scope == "published":
            return ("published", str(payload.get("deliverable_path") or "main"), ver)
    return ("", "", 0)


def _dir_size_and_count(path: Path) -> tuple[int, int]:
    """Fast recursive os.scandir size & file counter ignoring symlinks and unreadable entries."""
    if not path.is_dir():
        return (0, 0)
    total_bytes = 0
    file_count = 0
    stack: list[Path] = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_file(follow_symlinks=False):
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                            file_count += 1
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return (total_bytes, file_count)


def _other_project_bytes(project_root: Path, component_paths: list[str]) -> int:
    """Computes bytes in project_root outside .obol/ and all discovered component directories."""
    excluded = {(project_root / ".obol").resolve()}
    for cpath in component_paths:
        excluded.add((project_root / cpath).resolve())

    total = 0
    stack: list[Path] = [project_root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        ep = Path(entry.path)
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            if ep.resolve() in excluded:
                                continue
                            stack.append(ep)
                    except OSError:
                        continue
        except OSError:
            continue
    return total


@dataclass
class ActivityEntry:
    ts: str
    event_type: str
    component_path: str
    summary: str
    triad_type: str = ""
    asset_path: str = ""
    version: int = 0
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class ComponentHealthRow:
    component_path: str
    software: str
    latest_working_ver: int
    latest_published_ver: int
    latest_published_source_working: int
    repo_asset_count: int
    missing_license_count: int
    missing_local_files_count: int
    status: str  # "ready" | "unpublished_work" | "no_publish" | "empty"
    status_label: str
    last_activity_at: str


@dataclass
class LargestItemRow:
    component_path: str
    triad_type: str
    label: str
    asset_path: str
    version: int
    size_bytes: int
    file_count: int
    folder_path: Path


@dataclass
class ComponentStorageRow:
    component_path: str
    software: str
    working_bytes: int
    repo_bytes: int
    published_bytes: int
    total_bytes: int
    working_versions: int
    repo_versions: int
    published_versions: int
    file_count: int


@dataclass
class ProjectOverviewReport:
    project_name: str
    project_root: Path
    generated_at: str
    component_count: int
    working_version_count: int
    repo_asset_count: int
    published_release_count: int
    unpublished_component_count: int
    ready_component_count: int
    missing_license_count: int
    missing_local_files_count: int
    total_bytes: int
    working_bytes: int
    repo_bytes: int
    published_bytes: int
    meta_bytes: int
    other_bytes: int
    last_active_component: str
    last_active_summary: str
    last_active_at: str
    health_rows: list[ComponentHealthRow] = field(default_factory=list)
    activity: list[ActivityEntry] = field(default_factory=list)
    storage_rows: list[ComponentStorageRow] = field(default_factory=list)
    largest_items: list[LargestItemRow] = field(default_factory=list)


def _check_latest_bundle_missing(comp_dir: Path, bundle: Optional[VersionBundle]) -> int:
    if bundle is None or not bundle.primary_file:
        return 0
    return 0 if (comp_dir / bundle.primary_file).is_file() else 1


def _collect_largest_for_bundle(
    comp_path: str,
    comp_dir: Path,
    triad_type: str,
    label: str,
    asset_path: str,
    bundle: VersionBundle,
    out: list[LargestItemRow],
) -> None:
    folder = comp_dir / bundle.folder_rel if bundle.folder_rel else comp_dir / triad_type
    size_b, fcount = _dir_size_and_count(folder)
    if size_b <= 0:
        return
    out.append(
        LargestItemRow(
            component_path=comp_path,
            triad_type=triad_type,
            label=label,
            asset_path=asset_path,
            version=bundle.version,
            size_bytes=size_b,
            file_count=fcount,
            folder_path=folder,
        )
    )


def _compute_component_health(
    comp: str,
    comp_dir: Path,
    snap: ComponentSnapshot,
    newest_event_ts: str,
) -> tuple[ComponentHealthRow, int, int]:
    lw = snap.working_versions[-1].version if snap.working_versions else 0
    lw_at = snap.working_versions[-1].created_at if snap.working_versions else ""

    all_pub = list(snap.published_versions)
    for deliv in snap.published_deliverables.values():
        all_pub.extend(deliv.versions)
    lp = max((pv.version for pv in all_pub), default=0)
    lp_at = ""
    lp_src_w = 0
    if all_pub:
        most_recent_pub = max(all_pub, key=lambda pv: (pv.created_at or "", pv.version))
        lp_at = most_recent_pub.created_at or ""
        lp_src_w = int(most_recent_pub.source_working_version or 0)

    if lw == 0 and lp == 0:
        status, status_label = "empty", "Empty"
    elif lw > 0 and lp == 0:
        status, status_label = "no_publish", f"Never published (w:v{lw:03d})"
    elif lw > 0 and ((lp_src_w > 0 and lw > lp_src_w) or (lp_src_w == 0 and lw_at > lp_at)):
        status, status_label = "unpublished_work", f"Working ahead (w:v{lw:03d})"
    else:
        status, status_label = "ready", f"Up to date (p:v{lp:03d})"

    missing_lic = sum(1 for a in snap.repo_assets.values() if not _has_meaningful_license(a.license))

    missing_files = 0
    if snap.working_versions:
        missing_files += _check_latest_bundle_missing(comp_dir, snap.working_versions[-1])
    for asset in snap.repo_assets.values():
        if asset.versions:
            latest_rv = max(asset.versions, key=lambda v: v.version)
            missing_files += _check_latest_bundle_missing(comp_dir, latest_rv)
    if snap.published_versions:
        latest_legacy = max(snap.published_versions, key=lambda v: v.version)
        missing_files += _check_latest_bundle_missing(comp_dir, latest_legacy)
    for deliv in snap.published_deliverables.values():
        if deliv.versions:
            latest_pv = max(deliv.versions, key=lambda v: v.version)
            missing_files += _check_latest_bundle_missing(comp_dir, latest_pv)

    last_at = max((newest_event_ts, lw_at, lp_at), default="")
    row = ComponentHealthRow(
        component_path=comp,
        software=snap.software,
        latest_working_ver=lw,
        latest_published_ver=lp,
        latest_published_source_working=lp_src_w,
        repo_asset_count=len(snap.repo_assets),
        missing_license_count=missing_lic,
        missing_local_files_count=missing_files,
        status=status,
        status_label=status_label,
        last_activity_at=last_at,
    )
    return row, len(all_pub), missing_files


def build_project_overview(
    project_root: Path,
    *,
    project_name: str = "",
    activity_limit: int = 150,
    largest_limit: int = 15,
) -> ProjectOverviewReport:
    """Builds a read-only Project Health, Activity Timeline & Storage Analyzer report."""
    resolved_root = project_root.resolve()
    pname = project_name or resolved_root.name
    components = discover_project_components(resolved_root)

    health_rows: list[ComponentHealthRow] = []
    all_activity: list[ActivityEntry] = []
    storage_rows: list[ComponentStorageRow] = []
    largest_candidates: list[LargestItemRow] = []

    total_working_vers = 0
    total_repo_assets = 0
    total_pub_releases = 0
    unpublished_count = 0
    ready_count = 0
    total_missing_lic = 0
    total_missing_files = 0
    total_w_bytes = 0
    total_r_bytes = 0
    total_p_bytes = 0

    for comp in components:
        comp_dir = resolved_root / comp
        snap = load_component_snapshot(resolved_root, comp)

        events = read_component_history(resolved_root, comp, limit=activity_limit)
        newest_ts = events[0].ts if events else ""
        for evt in events:
            triad_t, asset_p, ver = infer_event_target(evt.event, evt.payload)
            all_activity.append(
                ActivityEntry(
                    ts=evt.ts,
                    event_type=evt.event,
                    component_path=comp,
                    summary=describe_ledger_event(evt.event, evt.payload),
                    triad_type=triad_t,
                    asset_path=asset_p,
                    version=ver,
                    payload=dict(evt.payload),
                )
            )

        hrow, pub_count, _mf = _compute_component_health(comp, comp_dir, snap, newest_ts)
        health_rows.append(hrow)

        total_working_vers += len(snap.working_versions)
        total_repo_assets += len(snap.repo_assets)
        total_pub_releases += pub_count
        total_missing_lic += hrow.missing_license_count
        total_missing_files += hrow.missing_local_files_count
        if hrow.status in ("unpublished_work", "no_publish"):
            unpublished_count += 1
        elif hrow.status == "ready":
            ready_count += 1

        wb, wc = _dir_size_and_count(comp_dir / "working")
        rb, rc = _dir_size_and_count(comp_dir / "repo")
        pb, pc = _dir_size_and_count(comp_dir / "published")
        total_w_bytes += wb
        total_r_bytes += rb
        total_p_bytes += pb

        repo_ver_count = sum(len(a.versions) for a in snap.repo_assets.values())
        storage_rows.append(
            ComponentStorageRow(
                component_path=comp,
                software=snap.software,
                working_bytes=wb,
                repo_bytes=rb,
                published_bytes=pb,
                total_bytes=wb + rb + pb,
                working_versions=len(snap.working_versions),
                repo_versions=repo_ver_count,
                published_versions=pub_count,
                file_count=wc + rc + pc,
            )
        )

        for wv in snap.working_versions:
            _collect_largest_for_bundle(comp, comp_dir, "working", wv.version_label, "", wv, largest_candidates)
        for apath, asset in snap.repo_assets.items():
            for rv in asset.versions:
                _collect_largest_for_bundle(
                    comp, comp_dir, "repo", f"{apath} {rv.version_label}", apath, rv, largest_candidates
                )
        for pv in snap.published_versions:
            _collect_largest_for_bundle(
                comp, comp_dir, "published", f"(legacy) {pv.version_label}", "__legacy__", pv, largest_candidates
            )
        for dpath, deliv in snap.published_deliverables.items():
            for pv in deliv.versions:
                _collect_largest_for_bundle(
                    comp, comp_dir, "published", f"{dpath} {pv.version_label}", dpath, pv, largest_candidates
                )

    meta_bytes, _meta_files = _dir_size_and_count(resolved_root / ".obol")
    other_bytes = _other_project_bytes(resolved_root, components)
    total_bytes = total_w_bytes + total_r_bytes + total_p_bytes + meta_bytes + other_bytes

    all_activity.sort(key=lambda e: e.ts, reverse=True)
    trimmed_activity = all_activity[:activity_limit]

    last_comp = ""
    last_summary = ""
    last_at = ""
    if trimmed_activity:
        newest = trimmed_activity[0]
        last_comp = newest.component_path
        last_summary = newest.summary
        last_at = newest.ts
    elif health_rows:
        newest_h = max(health_rows, key=lambda r: (r.last_activity_at, r.component_path))
        last_comp = newest_h.component_path
        last_summary = newest_h.status_label
        last_at = newest_h.last_activity_at

    status_rank = {"unpublished_work": 0, "no_publish": 1, "empty": 2, "ready": 3}
    health_rows.sort(key=lambda r: (status_rank.get(r.status, 9), r.component_path.lower()))
    storage_rows.sort(key=lambda r: (-r.total_bytes, r.component_path.lower()))
    largest_candidates.sort(key=lambda r: (-r.size_bytes, r.component_path.lower()))

    return ProjectOverviewReport(
        project_name=pname,
        project_root=resolved_root,
        generated_at=utc_now_iso(),
        component_count=len(components),
        working_version_count=total_working_vers,
        repo_asset_count=total_repo_assets,
        published_release_count=total_pub_releases,
        unpublished_component_count=unpublished_count,
        ready_component_count=ready_count,
        missing_license_count=total_missing_lic,
        missing_local_files_count=total_missing_files,
        total_bytes=total_bytes,
        working_bytes=total_w_bytes,
        repo_bytes=total_r_bytes,
        published_bytes=total_p_bytes,
        meta_bytes=meta_bytes,
        other_bytes=other_bytes,
        last_active_component=last_comp,
        last_active_summary=last_summary,
        last_active_at=last_at,
        health_rows=health_rows,
        activity=trimmed_activity,
        storage_rows=storage_rows,
        largest_items=largest_candidates[:largest_limit],
    )
