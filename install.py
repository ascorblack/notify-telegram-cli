#!/usr/bin/env python3
"""Offline installer for the notify command. Does not configure or contact Telegram."""

from __future__ import annotations

import argparse
import io
import ntpath
import os
from pathlib import Path
import shlex
import stat
import sys
import sysconfig
import tempfile
import zipfile

SOURCE = Path(__file__).resolve().parent
MODULES = ("cli", "blocks", "delivery", "methods", "reports", "transport")
MARK = b"notify-telegram-cli: managed launcher v1"
BEGIN = b"# >>> notify-telegram-cli PATH >>>"
END = b"# <<< notify-telegram-cli PATH <<<"
MAIN = b"""import os, sys
os.environ['NOTIFY_LAUNCHER_PATH'] = os.path.abspath(sys.argv[0])
from notify_cli import main
raise SystemExit(main())
"""


def windows_stub():
    """Use exactly the native console launcher supplied with this Python's pip.

    The official Windows distribution ships pip's wheel in ensurepip, even
    when pip has not been installed. Never download a binary or run pip.
    """
    import ensurepip

    names = {"win32": "t32.exe", "win-amd64": "t64.exe", "win-arm64": "t64-arm.exe"}
    name = names.get(sysconfig.get_platform())
    if name:
        for wheel in (Path(ensurepip.__file__).parent / "_bundled").glob("pip-*.whl"):
            with zipfile.ZipFile(wheel) as source:
                member = "pip/_vendor/distlib/" + name
                if member in source.namelist():
                    return source.read(member)
    raise ValueError("The native console launcher is missing. Use a standard Windows Python with ensurepip.")


def launcher(windows, owns_path=True):
    # A zip application is independent of the checkout and retains the caller's cwd.
    python = sys.executable
    if not python or "\n" in python or "\r" in python or '"' in python:
        raise ValueError("Choose a permanent Python interpreter with a valid executable path.")
    if windows:
        prefix = windows_stub() + f'#!"{python}" -I -X utf8\n'.encode()
    else:
        prefix = f'#!/bin/sh\nexec {shlex.quote(python)} -I -X utf8 "$0" "$@"\nexit 1\n'.encode()
    out = io.BytesIO()
    # Windows console stubs locate their shebang relative to the start of the zip.
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("notify.install", MARK + (b":path" if owns_path else b":existing"))
        archive.writestr("__main__.py", MAIN)
        for name in MODULES:
            path = SOURCE / f"notify_{name}.py"
            data = path.read_bytes()
            compile(data, path.name, "exec")
            archive.writestr(path.name, data)
    return prefix + out.getvalue()


def managed(path):
    if path.is_symlink():
        raise ValueError(f"Refusing to replace a symlink: {path}")
    if not path.exists():
        return None
    if path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            if "notify.install" in archive.namelist():
                marker = archive.read("notify.install")
                if marker in (MARK + b":path", MARK + b":existing"):
                    return marker == MARK + b":path"
    raise ValueError(f"Existing file is not owned by this installer: {path}")


def write(path, data, mode):
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".notify-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def posix_targets(home, system, mac):
    if system:
        directory = Path("/usr/local/bin")
        profiles = [
            Path("/etc/paths.d/notify-telegram-cli") if mac else Path("/etc/profile.d/notify-telegram-cli.sh")
        ]
    else:
        directory = home / ".local/share/notify-telegram-cli/bin"
        profiles = [home / ".profile", home / ".bashrc"]
        # Don't create a login file that would mask an existing profile.
        profiles.extend(p for p in (home / ".bash_profile", home / ".bash_login") if p.exists())
        zdot = Path(os.environ.get("ZDOTDIR") or home)
        profiles.extend([zdot / ".zprofile", zdot / ".zshrc"])
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        profiles.append(config / "fish/conf.d/notify-telegram-cli.fish")
    return directory, profiles


def profile_content(path, old, directory, remove):
    if path.parent.name == "paths.d":
        entry = os.fsencode(directory) + b"\n"
        if old not in (None, entry):
            raise ValueError(f"Existing path helper file is not managed: {path}")
        return None if remove else entry
    if path.suffix == ".fish":
        escaped = str(directory).replace("\\", "\\\\").replace("'", "\\'")
        body = f"fish_add_path --global --prepend '{escaped}'"
    else:
        quoted = shlex.quote(str(directory))
        body = (
            f'case ":${{PATH-}}:" in\n  *:{quoted}:*) ;;\n'
            f'  *) export PATH={quoted}${{PATH:+":$PATH"}} ;;\nesac'
        )
    block = b"\n" + BEGIN + b"\n" + os.fsencode(body) + b"\n" + END + b"\n"
    base = old or b""
    if BEGIN in base or END in base:
        if base.count(BEGIN) != 1 or base.count(END) != 1 or block not in base:
            raise ValueError(f"The managed PATH block was edited. Check {path} before continuing.")
        if not remove:
            return old
        return base.replace(block, b"") or None
    if remove:
        return old
    if base and path.name in ("notify-telegram-cli.sh", "notify-telegram-cli.fish"):
        raise ValueError(f"Existing file is not managed: {path}")
    return base + block


def windows_path(value, directory, remove):
    """Change one entry, retaining raw %VARIABLES%, order, quoting and value type."""

    def same(item):
        return ntpath.normcase(ntpath.normpath(item.strip().strip('"'))) == ntpath.normcase(str(directory))

    items = value.split(";") if value else []
    if remove:
        return ";".join(item for item in items if not same(item))
    if any(same(item) for item in items):
        return value
    return ";".join([str(directory), *items])


def windows_registry(system, change=False):
    import winreg

    if system:
        root, key = winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    else:
        root, key = winreg.HKEY_CURRENT_USER, "Environment"
    access = winreg.KEY_QUERY_VALUE | (winreg.KEY_SET_VALUE if change else 0)
    return winreg.OpenKey(root, key, 0, access)


def registry_value(key):
    import winreg

    try:
        value, kind = winreg.QueryValueEx(key, "Path")
    except FileNotFoundError:
        return "", winreg.REG_EXPAND_SZ
    if kind not in (winreg.REG_EXPAND_SZ, winreg.REG_SZ):
        raise ValueError("The Windows Path registry value is not a string.")
    return value, kind


def set_windows_path(system, old, new):
    import ctypes
    import winreg

    with windows_registry(system, True) as key:
        current, kind = registry_value(key)
        if current != old:
            raise ValueError("Windows Path changed during installation. Run the command again.")
        if new:
            winreg.SetValueEx(key, "Path", 0, kind, new)
        else:
            winreg.DeleteValue(key, "Path")
    # WM_SETTINGCHANGE. Existing shells still need restarting.
    if not ctypes.windll.user32.SendMessageTimeoutW(
        0xFFFF, 0x1A, 0, ctypes.c_wchar_p("Environment"), 2, 2000, None
    ):
        print("Windows did not acknowledge the refresh. Sign out and back in to pick up PATH.")


def install(system=False, remove=False, dry_run=False):
    windows = os.name == "nt"
    if windows:
        base = Path(os.environ["ProgramFiles" if system else "LOCALAPPDATA"])
        directory = base / "notify-telegram-cli" / "bin"
        profiles = []
    else:
        if sys.platform not in ("linux", "darwin"):
            raise ValueError("Supported operating systems: Linux, macOS and Windows.")
        directory, profiles = posix_targets(Path.home(), system, sys.platform == "darwin")
    if not directory.is_absolute() or any(c in str(directory) for c in ("\n", "\r", os.pathsep)):
        raise ValueError("The installation directory must be absolute and contain no PATH separator.")
    target = directory / ("notify.exe" if windows else "notify")
    ownership = managed(target)
    if remove and ownership is None:
        print("No managed installation found.")
        return
    if system and not dry_run:
        if windows:
            import ctypes

            admin = ctypes.windll.shell32.IsUserAnAdmin()
        else:
            admin = os.geteuid() == 0
        if not admin:
            raise ValueError(
                "All-users installation requires an administrator. Omit --system for your account."
            )
    if not remove and system and not dry_run and sys.prefix != sys.base_prefix:
        raise ValueError("Use a permanent, system-wide Python, not a virtual environment, for --system.")
    if windows:
        with windows_registry(system) as key:
            before, _ = registry_value(key)
        after = windows_path(before, directory, remove)
        if remove and ownership is False:
            after = before
        if len(after) >= 32767:
            raise ValueError("Windows Path is too long. No changes made.")
        ownership = ownership or before != after
    changes = []
    for profile in profiles:
        if not profile.is_absolute() or profile.is_symlink():
            raise ValueError(f"Expected an absolute, non-symlink profile: {profile}")
        old = profile.read_bytes() if profile.exists() else None
        new = profile_content(profile, old, directory, remove)
        if old != new:
            mode = stat.S_IMODE(profile.stat().st_mode) if old is not None else (0o644 if system else 0o600)
            changes.append((profile, old, new, mode))
    binary = None if remove else launcher(windows, ownership is not False)
    old = target.read_bytes() if target.exists() else None
    if old != binary or (not windows and not remove and not os.access(target, os.X_OK)):
        changes.insert(0, (target, old, binary, 0o755))
    print(
        ("Remove" if remove else "Install")
        + (" for all users: " if system else " for this user: ")
        + str(target)
    )
    for path, _, _, _ in changes:
        if path != target:
            print("PATH:", path)
    if windows and before != after:
        print("PATH: Windows " + ("Machine" if system else "User") + " environment")
    if dry_run:
        print("Dry run. Nothing changed.")
        return
    applied = []
    try:
        for path, previous, data, mode in changes:
            write(path, data, mode)
            applied.append((path, previous, mode))
        if windows and before != after:
            set_windows_path(system, before, after)
    except BaseException:
        for path, previous, mode in reversed(applied):
            write(path, previous, mode)
        raise
    if remove:
        print("Removed. Telegram configuration and pairing were preserved.")
    else:
        print("Restart your terminal and agent, then run: notify --help")
        print("No Telegram settings changed. The operator must pair a new profile with notify --pair.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--system", action="store_true", help="install for all users (administrator required)"
    )
    parser.add_argument(
        "--uninstall", action="store_true", help="remove the selected installation and PATH entries"
    )
    parser.add_argument("--dry-run", action="store_true", help="show changes without writing anything")
    args = parser.parse_args()
    if sys.version_info < (3, 10):
        parser.error("Python 3.10 or newer is required.")
    try:
        install(args.system, args.uninstall, args.dry_run)
    except (OSError, ValueError, KeyError, ImportError) as exc:
        parser.exit(1, f"notify installer: {exc}\n")


if __name__ == "__main__":
    main()
