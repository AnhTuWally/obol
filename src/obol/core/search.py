"""Qt-free cross-project omni-search engine and Shared Asset Crate service."""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Optional, Sequence

from obol.core.hub import ObolHub
from obol.core.index import ProjectIndex
from obol.core.models import RepoAsset, VersionBundle
from obol.core.storage import load_component_snapshot, normalize_rel_path
from obol.core.workspace import ObolWorkspace


class SearchHitKind(str, Enum):
    """Entity or command kind returned by CrossProjectSearchEngine."""

    ACTION = "action"
    PROJECT = "project"
    COMPONENT = "component"
    REPO_ASSET = "repo_asset"
    PUBLISHED = "published"
    WORKING = "working"


SMART_FILTER_PRESETS: tuple[tuple[str, str], ...] = (
    ("all", "All"),
    ("actions", "Actions"),
    ("repo", "Repo"),
    ("published", "Published"),
    ("components", "Components"),
    ("unpublished", "Unpublished"),
    ("recent", "Recent (7d)"),
    ("licensed", "Licensed"),
)

_KIND_ALIASES: dict[str, SearchHitKind] = {
    "action": SearchHitKind.ACTION,
    "actions": SearchHitKind.ACTION,
    "cmd": SearchHitKind.ACTION,
    "project": SearchHitKind.PROJECT,
    "projects": SearchHitKind.PROJECT,
    "proj": SearchHitKind.PROJECT,
    "component": SearchHitKind.COMPONENT,
    "components": SearchHitKind.COMPONENT,
    "comp": SearchHitKind.COMPONENT,
    "task": SearchHitKind.COMPONENT,
    "repo": SearchHitKind.REPO_ASSET,
    "asset": SearchHitKind.REPO_ASSET,
    "assets": SearchHitKind.REPO_ASSET,
    "repo_asset": SearchHitKind.REPO_ASSET,
    "published": SearchHitKind.PUBLISHED,
    "pub": SearchHitKind.PUBLISHED,
    "deliverable": SearchHitKind.PUBLISHED,
    "release": SearchHitKind.PUBLISHED,
    "working": SearchHitKind.WORKING,
    "work": SearchHitKind.WORKING,
}


@dataclass
class SearchHit:
    """Normalized hit returned by CrossProjectSearchEngine for palette & crate UI."""

    kind: SearchHitKind
    title: str
    subtitle: str
    badge: str
    project_name: str = ""
    project_root: Optional[Path] = None
    component_path: str = ""
    triad_type: str = ""
    asset_path: str = ""
    version: int = 0
    primary_file_rel: str = ""
    primary_file_abs: Optional[Path] = None
    author: str = ""
    source: str = ""
    url: str = ""
    license: str = ""
    tags: list[str] = field(default_factory=list)
    comment: str = ""
    created_at: str = ""
    software: str = ""
    is_archived_project: bool = False
    score: float = 0.0
    action_id: str = ""
    shortcut: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def can_pull_to_crate(self) -> bool:
        """True when this hit points to a local file in repo/ or published/ that can be pulled into another component."""
        return (
            self.kind in (SearchHitKind.REPO_ASSET, SearchHitKind.PUBLISHED)
            and self.primary_file_abs is not None
            and self.primary_file_abs.is_file()
        )

    def suggested_crate_asset_path(self) -> str:
        """Default destination asset_path inside a target component's repo/."""
        if self.kind == SearchHitKind.REPO_ASSET and self.asset_path:
            return self.asset_path
        if self.kind == SearchHitKind.PUBLISHED:
            if self.asset_path and self.asset_path not in ("main", "__legacy__"):
                return self.asset_path
            leaf = self.component_path.split("/")[-1] if self.component_path else ""
            if leaf:
                return leaf
        if self.primary_file_abs is not None:
            return self.primary_file_abs.stem
        return self.title


@dataclass
class ParsedSearchQuery:
    """Structured representation of a user search query with optional inline tokens."""

    raw: str = ""
    actions_only: bool = False
    terms: list[str] = field(default_factory=list)
    project_filters: list[str] = field(default_factory=list)
    kind_filters: list[SearchHitKind] = field(default_factory=list)
    tag_filters: list[str] = field(default_factory=list)
    license_filters: list[str] = field(default_factory=list)
    author_filters: list[str] = field(default_factory=list)
    software_filters: list[str] = field(default_factory=list)
    days_filter: Optional[int] = None
    flags: set[str] = field(default_factory=set)

    @property
    def has_asset_only_filters(self) -> bool:
        return bool(
            self.project_filters
            or self.kind_filters
            or self.tag_filters
            or self.license_filters
            or self.author_filters
            or self.software_filters
            or self.days_filter is not None
            or self.flags
        )


def _split_query_tokens(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def parse_search_query(raw: str) -> ParsedSearchQuery:
    """Parses `>` action mode, `key:value` inline filters, `#tag` tokens, and free-text terms."""
    stripped = (raw or "").strip()
    parsed = ParsedSearchQuery(raw=stripped)
    if stripped.startswith(">"):
        parsed.actions_only = True
        stripped = stripped[1:].strip()

    for tok in _split_query_tokens(stripped):
        low = tok.lower()
        if low.startswith("#") and len(tok) > 1:
            parsed.tag_filters.append(tok[1:].lower())
            continue
        if ":" in tok:
            prefix, val = tok.split(":", 1)
            p_low = prefix.lower()
            v_clean = val.strip()
            v_low = v_clean.lower()
            if p_low in ("project", "p") and v_low:
                parsed.project_filters.append(v_low)
                continue
            if p_low in ("kind", "in") and v_low:
                mapped = _KIND_ALIASES.get(v_low)
                if mapped is not None:
                    parsed.kind_filters.append(mapped)
                    continue
            if p_low in ("tag", "tags") and v_low:
                parsed.tag_filters.append(v_low)
                continue
            if p_low in ("license", "lic") and v_low:
                parsed.license_filters.append(v_low)
                continue
            if p_low == "author" and v_low:
                parsed.author_filters.append(v_low)
                continue
            if p_low in ("sw", "software") and v_low:
                parsed.software_filters.append(v_low)
                continue
            if p_low == "days" and v_low:
                try:
                    parsed.days_filter = max(0, int(v_low))
                    continue
                except ValueError:
                    pass
            if p_low == "is" and v_low in ("unpublished", "recent", "attributed", "missing_license"):
                parsed.flags.add(v_low)
                continue
        parsed.terms.append(tok.lower())
    return parsed


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def _parse_iso_utc(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _fuzzy_subsequence_match(needle: str, haystack: str) -> bool:
    if not needle or not haystack:
        return False
    it = iter(haystack)
    return all(ch in it for ch in needle)


def _has_meaningful_license(license_str: str) -> bool:
    cleaned = (license_str or "").strip().lower()
    return bool(cleaned and cleaned not in ("unspecified", "unknown", "none", "-"))


class CrossProjectSearchEngine:
    """Collects, filters, and ranks hits across all locally available Obol projects."""

    def __init__(self, hub: ObolHub) -> None:
        self.hub = hub

    def collect_hits(
        self,
        *,
        active_project: str = "",
        include_archived: bool = False,
        scope_project: str = "",
        exclude_project: str = "",
        force_rebuild: bool = False,
    ) -> list[SearchHit]:
        """Collects Project, Component, Repo Asset, Published, and Working hits from local .obol/index.db caches."""
        hits: list[SearchHit] = []
        scope_low = scope_project.strip().lower()
        excl_low = exclude_project.strip().lower()

        for entry in self.hub.list_projects(include_archived=include_archived):
            pname_low = entry.name.lower()
            pcode_low = entry.code.lower()
            if scope_low and scope_low not in (pname_low, pcode_low):
                continue
            if excl_low and excl_low in (pname_low, pcode_low):
                continue

            proot = Path(entry.local_path) if entry.local_path else None
            if proot is None or not (proot / ".obol").is_dir():
                continue

            idx = ProjectIndex(proot)
            if force_rebuild:
                idx.rebuild_all()
            else:
                idx.ensure_ready()

            comp_rows = idx.list_components()
            repo_rows = idx.list_repo_assets()
            ver_rows = idx.list_versions()

            # Group version rows for fast lookup without N+1 queries
            versions_by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
            for vr in ver_rows:
                key = (
                    str(vr.get("component_path") or ""),
                    str(vr.get("triad_type") or ""),
                    str(vr.get("asset_path") or ""),
                )
                versions_by_key.setdefault(key, []).append(vr)

            hits.append(
                SearchHit(
                    kind=SearchHitKind.PROJECT,
                    title=entry.name,
                    subtitle=f"{len(comp_rows)} component(s) · {proot}",
                    badge="ARCHIVED" if entry.archived else "Project",
                    project_name=entry.name,
                    project_root=proot,
                    is_archived_project=bool(entry.archived),
                    extra={"code": entry.code, "component_count": len(comp_rows)},
                )
            )

            comp_sw: dict[str, str] = {}
            for cr in comp_rows:
                cpath = str(cr.get("component_path") or "")
                sw = str(cr.get("software") or "")
                comp_sw[cpath] = sw
                lw = int(cr.get("latest_working_ver") or 0)
                lp = int(cr.get("latest_published_ver") or 0)
                lw_at = str(cr.get("latest_working_at") or "")
                lp_at = str(cr.get("latest_published_at") or "")
                lp_src_w = int(cr.get("latest_published_source_working") or 0)
                unpublished_work = bool(
                    lw > 0
                    and (
                        lp == 0
                        or (lp_src_w > 0 and lw > lp_src_w)
                        or (lp_src_w == 0 and lw_at > lp_at)
                    )
                )
                sub_parts = [entry.name]
                if sw:
                    sub_parts.append(sw)
                sub_parts.append(f"w:v{lw:03d}" if lw else "w:—")
                sub_parts.append(f"p:v{lp:03d}" if lp else "p:—")
                hits.append(
                    SearchHit(
                        kind=SearchHitKind.COMPONENT,
                        title=cpath,
                        subtitle=" · ".join(sub_parts),
                        badge="Unpublished" if unpublished_work else "Component",
                        project_name=entry.name,
                        project_root=proot,
                        component_path=cpath,
                        version=lw,
                        created_at=max(lw_at, lp_at),
                        software=sw,
                        is_archived_project=bool(entry.archived),
                        extra={
                            "unpublished_work": unpublished_work,
                            "latest_working_ver": lw,
                            "latest_published_ver": lp,
                            "repo_asset_count": int(cr.get("repo_asset_count") or 0),
                        },
                    )
                )

            # Repo assets (latest version details joined from versions table)
            for rr in repo_rows:
                cpath = str(rr.get("component_path") or "")
                apath = str(rr.get("asset_path") or "")
                latest_v = int(rr.get("latest_version") or 0)
                vlist = versions_by_key.get((cpath, "repo", apath), [])
                latest_vr = max(vlist, key=lambda r: int(r.get("version") or 0), default=None)
                if latest_vr is not None and latest_v <= 0:
                    latest_v = int(latest_vr.get("version") or 0)

                rel_file = str(latest_vr.get("primary_file") or "") if latest_vr else ""
                abs_file = (proot / cpath / rel_file) if rel_file else None
                created_at = str(latest_vr.get("created_at") or "") if latest_vr else ""
                comment = str(latest_vr.get("comment") or "") if latest_vr else ""
                tags_raw = _safe_json_loads(rr.get("tags_json"), [])
                tags = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
                author = str(rr.get("author") or "")
                lic = str(rr.get("license") or "")
                used_by = _safe_json_loads(rr.get("used_by_json"), [])
                ver_tag = f"v{latest_v:03d}" if latest_v > 0 else "empty"

                sub_bits = [f"{entry.name} / {cpath}", ver_tag]
                if author:
                    sub_bits.append(author)
                if _has_meaningful_license(lic):
                    sub_bits.append(lic)

                hits.append(
                    SearchHit(
                        kind=SearchHitKind.REPO_ASSET,
                        title=str(rr.get("name") or apath.split("/")[-1] or apath),
                        subtitle=" · ".join(sub_bits),
                        badge=f"Repo {ver_tag}",
                        project_name=entry.name,
                        project_root=proot,
                        component_path=cpath,
                        triad_type="repo",
                        asset_path=apath,
                        version=latest_v,
                        primary_file_rel=rel_file,
                        primary_file_abs=abs_file,
                        author=author,
                        source=str(rr.get("source") or ""),
                        url=str(rr.get("url") or ""),
                        license=lic,
                        tags=tags,
                        comment=comment,
                        created_at=created_at,
                        software=comp_sw.get(cpath, ""),
                        is_archived_project=bool(entry.archived),
                        extra={
                            "category": str(rr.get("category") or ""),
                            "used_by": used_by if isinstance(used_by, list) else [],
                            "version_count": len(vlist),
                        },
                    )
                )

            # Published deliverables (latest version per deliverable per component)
            for (cpath, ttype, apath), vlist in versions_by_key.items():
                if ttype != "published" or not vlist:
                    continue
                latest_vr = max(vlist, key=lambda r: int(r.get("version") or 0))
                ver = int(latest_vr.get("version") or 0)
                rel_file = str(latest_vr.get("primary_file") or "")
                abs_file = (proot / cpath / rel_file) if rel_file else None
                deliv_name = apath or "__legacy__"
                disp_deliv = "(legacy)" if deliv_name == "__legacy__" else deliv_name
                tags_raw = _safe_json_loads(latest_vr.get("tags_json"), [])
                tags = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
                custom = _safe_json_loads(latest_vr.get("custom_json"), {})
                src_w = int(latest_vr.get("source_working_version") or 0)
                sub_bits = [f"{entry.name} / {cpath}", f"v{ver:03d}"]
                if rel_file:
                    sub_bits.append(Path(rel_file).name)
                if src_w > 0:
                    sub_bits.append(f"from w:v{src_w:03d}")

                hits.append(
                    SearchHit(
                        kind=SearchHitKind.PUBLISHED,
                        title=f"{cpath.split('/')[-1]} / {disp_deliv}",
                        subtitle=" · ".join(sub_bits),
                        badge=f"Pub v{ver:03d}",
                        project_name=entry.name,
                        project_root=proot,
                        component_path=cpath,
                        triad_type="published",
                        asset_path=deliv_name,
                        version=ver,
                        primary_file_rel=rel_file,
                        primary_file_abs=abs_file,
                        tags=tags,
                        comment=str(latest_vr.get("comment") or ""),
                        created_at=str(latest_vr.get("created_at") or ""),
                        software=comp_sw.get(cpath, ""),
                        is_archived_project=bool(entry.archived),
                        extra={
                            "source_working_version": src_w,
                            "custom": custom if isinstance(custom, dict) else {},
                        },
                    )
                )

            # Working versions
            for (cpath, ttype, _apath), vlist in versions_by_key.items():
                if ttype != "working" or not vlist:
                    continue
                max_ver = max(int(r.get("version") or 0) for r in vlist)
                for vr in vlist:
                    ver = int(vr.get("version") or 0)
                    rel_file = str(vr.get("primary_file") or "")
                    abs_file = (proot / cpath / rel_file) if rel_file else None
                    tags_raw = _safe_json_loads(vr.get("tags_json"), [])
                    tags = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
                    fname = Path(rel_file).name if rel_file else f"v{ver:03d}"
                    is_latest = ver == max_ver
                    hits.append(
                        SearchHit(
                            kind=SearchHitKind.WORKING,
                            title=f"{cpath} v{ver:03d}",
                            subtitle=f"{entry.name} · {fname}",
                            badge=f"Work v{ver:03d}" + (" ★" if is_latest else ""),
                            project_name=entry.name,
                            project_root=proot,
                            component_path=cpath,
                            triad_type="working",
                            version=ver,
                            primary_file_rel=rel_file,
                            primary_file_abs=abs_file,
                            tags=tags,
                            comment=str(vr.get("comment") or ""),
                            created_at=str(vr.get("created_at") or ""),
                            software=comp_sw.get(cpath, ""),
                            is_archived_project=bool(entry.archived),
                            extra={"is_latest": is_latest},
                        )
                    )

        return hits

    def filter_and_rank(
        self,
        hits: Sequence[SearchHit],
        query: str,
        *,
        active_project: str = "",
        preset: str = "all",
        actions: Sequence[SearchHit] = (),
        limit: int = 80,
    ) -> list[SearchHit]:
        """Filters hits by preset + parsed inline tokens, then scores and sorts matches."""
        parsed = parse_search_query(query)
        preset_key = (preset or "all").strip().lower()
        now_utc = datetime.now(timezone.utc)

        candidates: list[SearchHit] = []
        if parsed.actions_only or preset_key == "actions":
            candidates.extend(actions)
        elif preset_key == "all" and not parsed.has_asset_only_filters:
            candidates.extend(actions)
            candidates.extend(hits)
        else:
            candidates.extend(hits)

        def _matches_preset(hit: SearchHit) -> bool:
            if parsed.actions_only or preset_key in ("all", "actions"):
                return True
            if preset_key == "repo":
                return hit.kind == SearchHitKind.REPO_ASSET
            if preset_key == "published":
                return hit.kind == SearchHitKind.PUBLISHED
            if preset_key == "components":
                return hit.kind == SearchHitKind.COMPONENT
            if preset_key == "unpublished":
                return hit.kind == SearchHitKind.COMPONENT and bool(hit.extra.get("unpublished_work"))
            if preset_key == "recent":
                dt = _parse_iso_utc(hit.created_at)
                return dt is not None and (now_utc - dt) <= timedelta(days=7)
            if preset_key == "licensed":
                return hit.kind == SearchHitKind.REPO_ASSET and (
                    _has_meaningful_license(hit.license) or bool(hit.author.strip())
                )
            return True

        def _matches_tokens(hit: SearchHit) -> bool:
            if parsed.kind_filters and hit.kind not in parsed.kind_filters:
                return False
            if parsed.project_filters:
                p_low = hit.project_name.lower()
                if not any(pf in p_low for pf in parsed.project_filters):
                    return False
            if parsed.tag_filters:
                hit_tags = [t.lower() for t in hit.tags]
                if not all(any(tf in ht for ht in hit_tags) for tf in parsed.tag_filters):
                    return False
            if parsed.license_filters:
                lic_low = hit.license.lower()
                if not all(lf in lic_low for lf in parsed.license_filters):
                    return False
            if parsed.author_filters:
                auth_low = hit.author.lower()
                if not all(af in auth_low for af in parsed.author_filters):
                    return False
            if parsed.software_filters:
                sw_low = hit.software.lower()
                if not all(sf in sw_low for sf in parsed.software_filters):
                    return False
            if parsed.days_filter is not None:
                dt = _parse_iso_utc(hit.created_at)
                if dt is None or (now_utc - dt) > timedelta(days=parsed.days_filter):
                    return False
            if "unpublished" in parsed.flags:
                if not (hit.kind == SearchHitKind.COMPONENT and hit.extra.get("unpublished_work")):
                    return False
            if "recent" in parsed.flags:
                dt = _parse_iso_utc(hit.created_at)
                if dt is None or (now_utc - dt) > timedelta(days=7):
                    return False
            if "attributed" in parsed.flags:
                if not (_has_meaningful_license(hit.license) or bool(hit.author.strip())):
                    return False
            if "missing_license" in parsed.flags:
                if hit.kind != SearchHitKind.REPO_ASSET or _has_meaningful_license(hit.license):
                    return False
            return True

        active_low = active_project.strip().lower()
        scored: list[SearchHit] = []
        for hit in candidates:
            if not _matches_preset(hit) or not _matches_tokens(hit):
                continue

            score = 0.0
            title_low = hit.title.lower()
            comp_low = hit.component_path.lower()
            file_name_low = Path(hit.primary_file_rel).name.lower() if hit.primary_file_rel else ""
            searchable = " ".join(
                bit
                for bit in (
                    hit.title,
                    hit.subtitle,
                    hit.project_name,
                    hit.component_path,
                    hit.asset_path,
                    file_name_low,
                    hit.author,
                    hit.license,
                    hit.source,
                    hit.comment,
                    hit.software,
                    " ".join(hit.tags),
                    hit.shortcut,
                )
                if bit
            ).lower()

            if parsed.terms:
                matched_all = True
                for term in parsed.terms:
                    if term == title_low:
                        score += 120.0
                    elif title_low.startswith(term):
                        score += 85.0
                    elif term in title_low:
                        score += 65.0
                    elif term in file_name_low or term in comp_low:
                        score += 48.0
                    elif term in searchable:
                        score += 30.0
                    elif len(term) >= 3 and _fuzzy_subsequence_match(term, title_low):
                        score += 14.0
                    else:
                        matched_all = False
                        break
                if not matched_all:
                    continue
            else:
                # Empty query: prioritize Actions in '>' mode, else latest/active items
                kind_base = {
                    SearchHitKind.ACTION: 45.0,
                    SearchHitKind.COMPONENT: 40.0,
                    SearchHitKind.REPO_ASSET: 38.0,
                    SearchHitKind.PUBLISHED: 36.0,
                    SearchHitKind.PROJECT: 32.0,
                    SearchHitKind.WORKING: 24.0,
                }
                score += kind_base.get(hit.kind, 20.0)

            if active_low and hit.project_name.lower() == active_low:
                score += 8.0
            if hit.kind == SearchHitKind.WORKING:
                score += 5.0 if hit.extra.get("is_latest") else -6.0
            if hit.is_archived_project:
                score -= 10.0

            hit.score = score
            scored.append(hit)

        scored.sort(
            key=lambda h: (
                -round(h.score, 4),
                -(dt.timestamp() if (dt := _parse_iso_utc(h.created_at)) else 0.0),
                h.title.lower(),
            )
        )
        return scored[:limit] if limit > 0 else scored

    def search(
        self,
        query: str = "",
        *,
        active_project: str = "",
        include_archived: bool = False,
        scope_project: str = "",
        exclude_project: str = "",
        preset: str = "all",
        actions: Sequence[SearchHit] = (),
        limit: int = 80,
        force_rebuild: bool = False,
    ) -> list[SearchHit]:
        """Collects and filters hits in one call."""
        hits = self.collect_hits(
            active_project=active_project,
            include_archived=include_archived,
            scope_project=scope_project,
            exclude_project=exclude_project,
            force_rebuild=force_rebuild,
        )
        return self.filter_and_rank(
            hits,
            query,
            active_project=active_project,
            preset=preset,
            actions=actions,
            limit=limit,
        )


@dataclass
class CratePullResult:
    """Result of pulling a repo asset or published deliverable into a target component's repo/."""

    source_project_name: str
    source_component_path: str
    source_triad_type: str
    source_asset_path: str
    source_version: int
    source_file: Path
    target_project_root: Path
    target_component_path: str
    asset: RepoAsset
    bundle: VersionBundle


def _pick_bundle(versions: Sequence[VersionBundle], version: int) -> Optional[VersionBundle]:
    if not versions:
        return None
    if version > 0:
        for vb in versions:
            if vb.version == version:
                return vb
    return max(versions, key=lambda v: v.version)


def pull_asset_into_component(
    ws: ObolWorkspace,
    *,
    source_project_name: str,
    source_project_root: Path,
    source_component_path: str,
    source_triad_type: str,
    source_asset_path: str,
    source_version: int = 0,
    source_file_rel: str = "",
    target_project_root: Path,
    target_component_path: str,
    target_asset_path: Optional[str] = None,
    comment: str = "",
    copy_mode: str = "copy",
) -> CratePullResult:
    """Copies a managed repo or published file from another project/component into target repo/ with full provenance."""
    norm_src_comp = normalize_rel_path(source_component_path)
    norm_dst_comp = normalize_rel_path(target_component_path)
    snap = load_component_snapshot(source_project_root, norm_src_comp)

    author = ""
    source_info = ""
    url = ""
    license_info = ""
    tags: list[str] = []
    custom: dict[str, Any] = {}
    bundle: Optional[VersionBundle] = None

    if source_triad_type == "repo":
        src_asset = snap.repo_assets.get(source_asset_path)
        if src_asset is None:
            raise ValueError(f"Source repo asset '{source_asset_path}' not found in {norm_src_comp}")
        bundle = _pick_bundle(src_asset.versions, source_version)
        if bundle is None:
            raise ValueError(f"Source repo asset '{source_asset_path}' has no versions")
        author = src_asset.author
        source_info = src_asset.source
        url = src_asset.url
        license_info = src_asset.license
        tags = list(src_asset.tags)
        custom = dict(src_asset.custom)
        for t in bundle.tags:
            if t not in tags:
                tags.append(t)
        custom.update(bundle.custom)
    elif source_triad_type == "published":
        if source_asset_path in ("", "__legacy__"):
            bundle = _pick_bundle(snap.published_versions, source_version)
        else:
            deliv = snap.published_deliverables.get(source_asset_path)
            if deliv is None:
                raise ValueError(f"Source published deliverable '{source_asset_path}' not found in {norm_src_comp}")
            bundle = _pick_bundle(deliv.versions, source_version)
        if bundle is None:
            raise ValueError(f"Source deliverable '{source_asset_path}' has no versions")
        tags = list(bundle.tags)
        custom = dict(bundle.custom)
        author = str(custom.get("author") or ws.hub.config.author_name or "")
        source_info = str(custom.get("source") or f"{source_project_name}:{norm_src_comp}/published/{source_asset_path}")
        url = str(custom.get("url") or "")
        license_info = str(custom.get("license") or "")
    else:
        raise ValueError(f"Unsupported crate source triad_type: {source_triad_type}")

    rel_path = source_file_rel or bundle.primary_file
    if not rel_path:
        raise FileNotFoundError(f"No primary file recorded for {norm_src_comp} ({source_asset_path})")
    src_file = source_project_root / norm_src_comp / rel_path
    if not src_file.is_file():
        raise FileNotFoundError(f"Source file is not present locally: {src_file}")

    # Do not carry over source-component-relative thumbnail paths across projects
    custom.pop("thumbnail", None)
    custom["crate_source_project"] = source_project_name
    custom["crate_source_component"] = norm_src_comp
    custom["crate_source_scope"] = source_triad_type
    custom["crate_source_asset"] = source_asset_path
    custom["crate_source_version"] = bundle.version

    cleaned_target_asset = normalize_rel_path(target_asset_path) if target_asset_path else ""
    dest_asset_arg: Optional[str]
    if cleaned_target_asset:
        dest_asset_arg = cleaned_target_asset
    elif source_triad_type == "repo" and source_asset_path:
        dest_asset_arg = source_asset_path
    else:
        dest_asset_arg = None

    pull_comment = comment.strip() or (
        f"Pulled via Asset Crate from {source_project_name} / {norm_src_comp} "
        f"({source_asset_path or 'main'} v{bundle.version:03d})"
    )

    dest_asset, dest_bundle = ws.ingest_repo_asset(
        project_root=target_project_root,
        component_path=norm_dst_comp,
        source_file=src_file,
        asset_path=dest_asset_arg,
        author=author,
        source_info=source_info or f"{source_project_name}:{norm_src_comp}/{rel_path}",
        url=url,
        license_info=license_info,
        tags=tags,
        comment=pull_comment,
        custom=custom,
        copy_mode=copy_mode,
    )

    return CratePullResult(
        source_project_name=source_project_name,
        source_component_path=norm_src_comp,
        source_triad_type=source_triad_type,
        source_asset_path=source_asset_path,
        source_version=bundle.version,
        source_file=src_file,
        target_project_root=target_project_root,
        target_component_path=norm_dst_comp,
        asset=dest_asset,
        bundle=dest_bundle,
    )
