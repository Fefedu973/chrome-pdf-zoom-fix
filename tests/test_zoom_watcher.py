"""Use synthetic packs and mocked Windows services. Never touch installed Chrome."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

from test_patch_pdf_zoom import make_pack
import install_pdf_zoom
import zoom_watcher as watcher


VERSION = "123.4.5.6"
FROZEN = {"verdict": "frozen", "zoom_in": {"motion": "frozen"},
          "zoom_out": {"motion": "smooth"}}


class WatcherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "Zoom"
        self.root.mkdir()
        self.chrome = self.base / "Google/Chrome/Application/chrome.exe"
        self.pack = self.chrome.parent / VERSION / "resources.pak"
        self.pack.parent.mkdir(parents=True)
        self.chrome.touch()
        self.original = make_pack()
        self.pack.write_bytes(self.original)
        self.backup = self.pack.with_name(self.pack.name + ".before-pdf-zoom-fix")
        self.status = self.root / "last-apply.json"
        self.busy = Mock(return_value=False)
        self.registry = MagicMock()
        self.values = {"Paused": (0, self.registry.REG_DWORD)}
        self.registry.QueryValueEx.side_effect = lambda key, name: self.values[name]
        self.version = Mock(return_value=VERSION)
        mocks = patch.multiple(watcher, ROOT=self.root, STATUS=self.status, winreg=self.registry,
                               chrome_running=self.busy, version_of=self.version)
        mocks.start()
        self.addCleanup(mocks.stop)
        self.probe = Mock(return_value=FROZEN)

    def report(self, previous=None):
        row = watcher.observe(self.chrome, previous or {}, self.probe)
        self.values["Observation"] = json.dumps(row), self.registry.REG_SZ
        return row

    def unchanged(self):
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.pack.read_bytes(), self.original)

    def test_allowed_locations_and_privilege(self):
        config = self.root / "config.json"
        for machine, folder in [(True, 0x26), (True, 0x2a), (False, 0x1c)]:
            config.write_text(json.dumps({"chrome": str(self.chrome), "machine": machine}),
                              encoding="utf-8-sig")

            def known_folder(i):
                return self.base if i == folder else self.base / "different"

            with self.subTest(folder=folder), patch.object(watcher, "_known_folder", known_folder):
                self.assertEqual(watcher.configured_chrome(False, False), self.chrome)
                self.assertEqual(watcher.configured_chrome(True, machine), self.chrome)
                for args in [(False, True), (True, not machine)]:
                    with self.assertRaisesRegex(ValueError, "privilege"):
                        watcher.configured_chrome(*args)
                config.write_text(json.dumps({"chrome": str(self.root / "chrome.exe"),
                                              "machine": machine}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Unsupported"):
                    watcher.configured_chrome(True, machine)

    def test_reparse_point_in_pack_parent_is_blocked(self):
        fixed = Mock(st_file_attributes=0)
        link = Mock(st_file_attributes=watcher.stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with patch.object(Path, "resolve", return_value=self.pack), \
                patch.object(Path, "lstat", side_effect=[fixed, link]):
            with self.assertRaisesRegex(ValueError, "reparse point"):
                watcher._fixed_path(self.pack)

    def test_unrecognized_does_not_launch_browser(self):
        self.pack.write_bytes(make_pack(b"no compatible viewer"))
        row = self.report()
        self.assertEqual(row["verdict"], "unrecognized")
        self.assertEqual(watcher.install_if_needed(self.chrome, row), "no-action")
        self.probe.assert_not_called()
        self.assertFalse(self.backup.exists())

    def test_smooth_and_inconclusive_do_not_patch(self):
        for verdict in ("smooth", "inconclusive", "unknown"):
            self.probe.return_value = {"verdict": verdict}
            row = self.report()
            self.assertEqual(watcher.install_if_needed(self.chrome, row), "no-action")
            self.unchanged()

    def test_unchanged_files_cached_but_uncertain_results_retried(self):
        self.probe.return_value = {"verdict": "inconclusive"}
        row = self.report()
        self.assertEqual(self.report(row), row)
        self.probe.assert_called_once_with(self.chrome, VERSION)
        self.probe.return_value = {"verdict": "smooth"}
        with patch.object(watcher.time, "time", return_value=row["next_check"]):
            smooth = self.report(row)
        self.assertEqual(self.report(smooth), smooth)
        self.assertEqual(self.probe.call_count, 2)

    def test_update_during_probe_or_while_waiting(self):
        other = self.chrome.parent / "999.0.0.0"
        other.mkdir()
        (other / self.pack.name).write_bytes(self.original)
        self.version.side_effect = [VERSION, other.name]
        self.assertEqual(self.report()["verdict"], "changed")
        self.version.side_effect = None
        row = self.report()
        self.busy.return_value = True
        self.assertEqual(watcher.install_if_needed(self.chrome, row), "waiting-for-chrome-exit")
        self.version.return_value = other.name
        self.assertEqual(watcher.install_if_needed(self.chrome, row), "stale")
        self.unchanged()
        self.assertEqual((other / self.pack.name).read_bytes(), self.original)

    def test_paused_revoked_and_invalid_reports(self):
        row = self.report()
        self.values["Paused"] = (1, self.registry.REG_DWORD)
        self.assertEqual(watcher.install_if_needed(self.chrome, row), "stale")
        self.values["Paused"] = (0, self.registry.REG_DWORD)
        self.values["Observation"] = ("not JSON", self.registry.REG_SZ)
        self.assertEqual(watcher.install_if_needed(self.chrome, row), "stale")
        for change in (dict(test={}), dict(next_check="invalid"), dict(checked=0),
                       dict(sha256="?" * 64),
                       dict(test={**FROZEN, "zoom_out": {"motion": "inconclusive"}})):
            self.assertFalse(watcher.confirmed({**row, **change}))
        with patch.object(watcher.time, "time", return_value=row["next_check"]):
            self.assertEqual(watcher.install_if_needed(self.chrome, row), "no-action")
        self.unchanged()

    def test_forged_hash_or_unrecognized_pack_cannot_be_applied(self):
        row = self.report()
        for key in ("sha256", "patched"):
            forged = {**row, key: "0" * 64}
            self.values["Observation"] = json.dumps(forged), self.registry.REG_SZ
            with self.assertRaises(ValueError):
                watcher.install_if_needed(self.chrome, forged)
            self.unchanged()
        bad = make_pack(b"unknown controller")
        self.pack.write_bytes(bad)
        row.update(sha256=hashlib.sha256(bad).hexdigest(),
                   file=watcher.signature(self.chrome, self.pack))
        self.values["Observation"] = json.dumps(row), self.registry.REG_SZ
        with self.assertRaises(ValueError):
            watcher.install_if_needed(self.chrome, row)
        self.assertEqual(self.pack.read_bytes(), bad)
        self.assertFalse(self.backup.exists())

    def test_reopening_before_atomic_swap_prevents_replacement_and_allows_retry(self):
        row = self.report()
        self.busy.side_effect = [False, False, True]
        with self.assertRaisesRegex(ValueError, "reopened"):
            watcher.install_if_needed(self.chrome, row)
        self.assertEqual(self.backup.read_bytes(), self.original)
        self.assertEqual(self.pack.read_bytes(), self.original)
        self.busy.side_effect = None
        self.assertEqual(watcher.install_if_needed(self.chrome, row), "applied")

    def test_apply_once_and_respect_manual_restore(self):
        row = self.report()
        self.assertEqual(watcher.install_if_needed(self.chrome, row), "applied")
        self.assertEqual(self.backup.read_bytes(), self.original)
        self.assertEqual(hashlib.sha256(self.pack.read_bytes()).hexdigest(), row["patched"])
        self.assertEqual(watcher.install_if_needed(self.chrome, row), "stale")
        self.assertEqual(self.report(row)["verdict"], "patched")
        with patch.object(install_pdf_zoom, "_require_closed"):
            self.assertEqual(install_pdf_zoom.install(self.pack, "restore"), "Restored")
        self.assertEqual(self.report()["verdict"], "restored")
        self.probe.assert_called_once_with(self.chrome, VERSION)


if __name__ == "__main__":
    unittest.main()
