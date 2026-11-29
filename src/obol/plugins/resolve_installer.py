"""1-Click DaVinci Resolve script installer, status inspector, and clean uninstaller."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Optional

from obol.core.hub import ObolHub
from obol.plugins.reaper_installer import _resolve_python_executables, _resolve_pythonpath
from obol.plugins.resolve_bridge import (
    ResolveBridgeClient,
    _try_connect_studio_api,
    detect_resolve_executable,
    detect_resolve_scripts_dir,
    get_resolve_bridge_dir,
)
from obol.plugins.resolve_scripts import (
    AUTOSTART_BEGIN_MARKER,
    AUTOSTART_END_MARKER,
    AUTOSTART_SCRIPTLIB_NAME,
    LEGACY_RESOLVE_UTILITY_SCRIPTS,
    RESOLVE_UTILITY_SCRIPTS,
    START_BRIDGE_SCRIPT,
    render_resolve_autostart_scriptlib,
    render_resolve_config_lua,
    render_resolve_lib_lua,
    render_resolve_publish_action_lua,
)


def autostart_scriptlib_path(scripts_dir: Path) -> Path:
    """Where the EXPERIMENTAL auto-start `.scriptlib` goes (root of Resolve's Fusion/Scripts folder)."""
    return Path(scripts_dir) / AUTOSTART_SCRIPTLIB_NAME


class ResolveInstaller:
    """Installs, inspects, and uninstalls Obol's DaVinci Resolve Lua menu scripts."""

    def __init__(self, hub: ObolHub) -> None:
        self.hub = hub

    def _scripts_dir(self, scripts_dir: Optional[Path]) -> Optional[Path]:
        return Path(scripts_dir).expanduser().resolve() if scripts_dir else detect_resolve_scripts_dir()

    @staticmethod
    def _autostart_installed(sdir: Optional[Path]) -> bool:
        if not sdir:
            return False
        p = autostart_scriptlib_path(sdir)
        if not p.is_file():
            return False
        txt = p.read_text(encoding="utf-8", errors="replace")
        return AUTOSTART_BEGIN_MARKER in txt and AUTOSTART_END_MARKER in txt

    def autostart_installed(self, scripts_dir: Optional[Path] = None) -> bool:
        return self._autostart_installed(self._scripts_dir(scripts_dir))

    def read_autostart_marker(self) -> Optional[dict[str, Any]]:
        """Diagnostic marker written by the auto-start .scriptlib each time it runs (None = never ran)."""
        marker = ResolveBridgeClient(self.hub, allow_studio_api=False).autostart_marker_path
        if not marker.is_file():
            return None
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def scripts_installed(self, scripts_dir: Optional[Path] = None) -> Optional[bool]:
        """Cheap first-run check (no bridge / Studio API probing): True when every Obol menu script is present,
        False when some are missing, None when Resolve's Scripts folder can't be found on this machine."""
        sdir = self._scripts_dir(scripts_dir)
        if sdir is None or not sdir.is_dir():
            return None
        util_dir = sdir / "Utility"
        return all((util_dir / fname).is_file() for fname in RESOLVE_UTILITY_SCRIPTS)

    def status(
        self,
        scripts_dir: Optional[Path] = None,
        allow_studio_api: bool = True,
    ) -> dict[str, Any]:
        sdir = self._scripts_dir(scripts_dir)
        prof = self.hub.get_software_profile("resolve")
        detected_exe = detect_resolve_executable()
        configured_exe = prof.executable or (str(detected_exe) if detected_exe else "")
        exe_exists = bool(configured_exe and Path(configured_exe).expanduser().is_file())

        scripts_installed: list[str] = []
        legacy_scripts: list[str] = []
        deliver_installed = False
        if sdir and sdir.is_dir():
            util_dir = sdir / "Utility"
            for fname in RESOLVE_UTILITY_SCRIPTS:
                if (util_dir / fname).is_file():
                    scripts_installed.append(fname)
            legacy_scripts = [f for f in LEGACY_RESOLVE_UTILITY_SCRIPTS if (util_dir / f).is_file()]
            deliver_installed = (sdir / "Deliver" / "Obol - Export and Publish.lua").is_file()

        bridge_state = ResolveBridgeClient(self.hub, allow_studio_api=allow_studio_api).get_state()
        studio_available = bool(_try_connect_studio_api() is not None) if allow_studio_api else False

        return {
            "scripts_dir": str(sdir) if sdir else "",
            "scripts_dir_exists": bool(sdir and sdir.is_dir()),
            "executable": configured_exe,
            "executable_exists": exe_exists,
            "studio_api_available": studio_available,
            "scripts_installed": scripts_installed,
            "legacy_scripts": legacy_scripts,
            "deliver_script_installed": deliver_installed,
            "all_scripts_installed": len(scripts_installed) == len(RESOLVE_UTILITY_SCRIPTS) and deliver_installed,
            "autostart_installed": self._autostart_installed(sdir),
            "autostart_marker": self.read_autostart_marker(),
            "bridge_connected": bridge_state.connected,
            "bridge_mode": bridge_state.mode,
            "resolve_version": bridge_state.version,
            "active_project": bridge_state.project_name,
            "active_timeline": bridge_state.timeline_name,
        }

    def install(
        self,
        scripts_dir: Optional[Path] = None,
        configure_executable: bool = True,
        executable_override: str = "",
        allow_studio_api: bool = True,
        auto_start_bridge: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Installs/refreshes the Obol scripts. `auto_start_bridge`: True installs the EXPERIMENTAL auto-start
        `.scriptlib`, False removes it, None keeps whatever is there (default: off)."""
        sdir = self._scripts_dir(scripts_dir)
        if sdir is None:
            raise FileNotFoundError(
                "Could not auto-detect DaVinci Resolve Fusion/Scripts directory. Pass --scripts-dir or select it manually."
            )

        util_dir = sdir / "Utility"
        obol_lib_dir = util_dir / "Obol"
        deliver_dir = sdir / "Deliver"
        util_dir.mkdir(parents=True, exist_ok=True)
        obol_lib_dir.mkdir(parents=True, exist_ok=True)
        deliver_dir.mkdir(parents=True, exist_ok=True)

        py_exe, pyw_exe = _resolve_python_executables()
        py_path = _resolve_pythonpath()
        bridge_dir = get_resolve_bridge_dir(self.hub)
        obol_home = str(self.hub.hub_dir)

        (obol_lib_dir / "obol_resolve_config.lua").write_text(
            render_resolve_config_lua(
                python_exe=py_exe,
                pythonw_exe=pyw_exe,
                pythonpath=py_path,
                obol_home=obol_home,
                bridge_dir=str(bridge_dir),
            ),
            encoding="utf-8",
        )
        (obol_lib_dir / "obol_resolve_lib.lua").write_text(render_resolve_lib_lua(), encoding="utf-8")

        # Renamed scripts: drop the old menu entries so Resolve doesn't show both names.
        for old in LEGACY_RESOLVE_UTILITY_SCRIPTS:
            (util_dir / old).unlink(missing_ok=True)

        for fname, builder in RESOLVE_UTILITY_SCRIPTS.items():
            (util_dir / fname).write_text(builder(), encoding="utf-8")

        (deliver_dir / "Obol - Export and Publish.lua").write_text(
            render_resolve_publish_action_lua(lib_rel_path="../Utility/Obol/obol_resolve_lib.lua"),
            encoding="utf-8",
        )

        want_autostart = self._autostart_installed(sdir) if auto_start_bridge is None else bool(auto_start_bridge)
        lib_path = autostart_scriptlib_path(sdir)
        if want_autostart:
            lib_path.write_text(
                render_resolve_autostart_scriptlib(
                    start_bridge_path=str((util_dir / START_BRIDGE_SCRIPT).resolve()).replace("\\", "/"),
                    marker_path=str(ResolveBridgeClient(self.hub, allow_studio_api=False).autostart_marker_path).replace(
                        "\\", "/"
                    ),
                ),
                encoding="utf-8",
            )
        elif self._autostart_installed(sdir):
            lib_path.unlink(missing_ok=True)

        if configure_executable:
            prof = self.hub.get_software_profile("resolve")
            chosen_exe = executable_override.strip()
            if not chosen_exe and not prof.executable:
                detected = detect_resolve_executable()
                if detected:
                    chosen_exe = str(detected)
            if chosen_exe:
                prof.executable = chosen_exe
                self.hub.set_software_profile(prof)

        return self.status(scripts_dir=sdir, allow_studio_api=allow_studio_api)

    def uninstall(
        self,
        scripts_dir: Optional[Path] = None,
        allow_studio_api: bool = True,
    ) -> dict[str, Any]:
        sdir = self._scripts_dir(scripts_dir)
        if sdir is None or not sdir.is_dir():
            return {"uninstalled": False, "reason": "Resolve Scripts directory not found"}

        obol_lib_dir = sdir / "Utility" / "Obol"
        if obol_lib_dir.exists():
            shutil.rmtree(obol_lib_dir, ignore_errors=True)

        util_dir = sdir / "Utility"
        for fname in list(RESOLVE_UTILITY_SCRIPTS) + list(LEGACY_RESOLVE_UTILITY_SCRIPTS):
            (util_dir / fname).unlink(missing_ok=True)

        (sdir / "Deliver" / "Obol - Export and Publish.lua").unlink(missing_ok=True)
        if self._autostart_installed(sdir):
            autostart_scriptlib_path(sdir).unlink(missing_ok=True)
        return self.status(scripts_dir=sdir, allow_studio_api=allow_studio_api)
