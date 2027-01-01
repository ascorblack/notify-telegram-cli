"""Exercise the actual bundled CLI without touching system PATH or user settings."""

import contextlib
import io
import json
import os
from pathlib import Path, PureWindowsPath
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import install


class InstallerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "Agent's test home"
        self.home.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.home / "AppData"),
            "NOTIFY_INSTALL_CONFIG_DIR": str(self.home / "cfg"),
        }
        for name in (
            "XDG_CONFIG_HOME",
            "ZDOTDIR",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
            "TELEGRAM_PROXY_URL",
        ):
            self.env.pop(name, None)
        self.directory = (
            self.home / "AppData/notify-telegram-cli/bin"
            if os.name == "nt"
            else self.home / ".local/share/notify-telegram-cli/bin"
        )
        self.target = self.directory / ("notify.exe" if os.name == "nt" else "notify")
        self.registry = r"%SystemRoot%\System32;C:\tools"

    def run_install(self, **kwargs):
        def update(system, old, new):
            self.assertFalse(system)
            self.assertEqual(old, self.registry)
            self.registry = new

        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(install, "windows_registry", return_value=contextlib.nullcontext()),
            patch.object(install, "registry_value", return_value=(self.registry, 2)),
            patch.object(install, "set_windows_path", side_effect=update),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            install.install(**kwargs)

    def test_install_upgrade_execute_and_uninstall(self):
        before = b"# unrelated user settings (no final newline)"
        profile = self.home / ".bash_profile"
        profile.write_bytes(before)
        start = self.registry
        self.run_install(dry_run=True)
        self.assertFalse(self.target.exists())
        self.assertEqual(profile.read_bytes(), before)
        self.run_install()
        self.run_install()
        self.assertTrue(install.managed(self.target))
        self.assertTrue(zipfile.is_zipfile(self.target))
        if os.name == "nt":
            self.assertEqual(self.registry, f"{self.directory};{start}")
        else:
            self.assertEqual(profile.read_bytes().count(install.BEGIN), 1)
            command = '. "$HOME/.bash_profile"; . "$HOME/.bashrc"; command -v notify; printf "%s" "$PATH"'
            res = subprocess.check_output(
                ["bash", "--noprofile", "--norc", "-c", command], env=self.env, text=True
            )
            resolved, path = res.split("\n", 1)
            self.assertEqual(resolved, str(self.target))
            self.assertEqual(path.split(":").count(str(self.directory)), 1)
        (self.home / "artifact.txt").write_text("uploaded only in preview", encoding="utf-8")
        # A malicious module in the current directory must not shadow the bundled code.
        (self.home / "notify_cli.py").write_text("raise SystemExit(90)", encoding="ascii")
        data = {
            "state": "succeeded",
            "summary": "Complete ✓",
            "attachments": [{"kind": "document", "path": "artifact.txt"}],
        }
        out = subprocess.run(
            [str(self.target), "--validate", "--json", "-"],
            cwd=self.home,
            env=self.env,
            input=json.dumps(data),
            capture_output=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertEqual(json.loads(out.stdout)["methods"], ["sendRichMessage", "sendDocument"])
        self.assertIn("✓", out.stdout)
        self.assertFalse((self.home / "cfg").exists())
        self.run_install(remove=True)
        self.run_install(remove=True)
        self.assertEqual(profile.read_bytes(), before)
        self.assertEqual(self.registry, start)
        self.assertFalse(self.target.exists())

    def test_unrelated_launcher_preserved(self):
        self.directory.mkdir(parents=True)
        self.target.write_bytes(b"unrelated")
        for remove in (False, True):
            with self.assertRaises(ValueError):
                self.run_install(remove=remove)
        self.assertEqual(self.target.read_bytes(), b"unrelated")

    def test_rollback(self):
        original = install.write

        def fail(path, data, mode):
            if path.name == ".bashrc":
                raise PermissionError("read only")
            original(path, data, mode)

        with (
            patch.object(install, "write", side_effect=fail),
            patch.object(install, "set_windows_path", side_effect=PermissionError),
        ):
            if os.name == "nt":
                self.skipTest("POSIX profile rollback")
            with self.assertRaises(PermissionError):
                self.run_install()
        self.assertFalse(self.target.exists())
        self.assertFalse((self.home / ".profile").exists())

    def test_windows_preserves_long_expandable_path(self):
        directory = PureWindowsPath(r"C:\Program Files\notify-telegram-cli\bin")
        before = r"%SYSTEMROOT%\System32;C:\tools;;" + "X;" * 1200
        new = install.windows_path(before, directory, False)
        self.assertEqual(install.windows_path(new, directory, False), new)
        self.assertEqual(install.windows_path(new, directory, True), before)
        existing = f'"{str(directory).upper()}\\";{before}'
        self.assertEqual(install.windows_path(existing, directory, False), existing)

    def test_windows_native_zip_layout(self):
        with patch.object(install.sysconfig, "get_platform", return_value="win-amd64"):
            try:
                exe = install.launcher(True)
            except (ImportError, ValueError):
                if os.name == "nt":
                    raise
                self.skipTest("This Unix Python omits the Windows launcher")
        self.assertTrue(exe.startswith(b"MZ"))
        self.assertIn(b" -I -X utf8\nPK\x03\x04", exe)
        with zipfile.ZipFile(io.BytesIO(exe)) as archive:
            self.assertIn("__main__.py", archive.namelist())
            self.assertEqual(archive.comment, b"")

    @unittest.skipIf(os.name == "nt", "POSIX paths")
    def test_machine_scope_and_protected_profile(self):
        for mac in (True, False):
            directory, (path,) = install.posix_targets(self.home, True, mac)
            self.assertEqual(directory, Path("/usr/local/bin"))
            block = install.profile_content(path, None, directory, False)
            self.assertIn(b"/usr/local/bin", block)
            self.assertEqual(install.profile_content(path, block, directory, False), block)
            self.assertIsNone(install.profile_content(path, block, directory, True))
            with self.assertRaises(ValueError):
                install.profile_content(path, b"foreign", directory, False)
        self.run_install()
        rc = self.home / ".zshrc"
        altered = rc.read_bytes().replace(b"export PATH", b"# user edit")
        rc.write_bytes(altered)
        with self.assertRaises(ValueError):
            self.run_install(remove=True)
        self.assertTrue(self.target.exists())
        self.assertEqual(rc.read_bytes(), altered)


if __name__ == "__main__":
    unittest.main()
