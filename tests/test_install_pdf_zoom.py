import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import install_pdf_zoom as installer


class InstallationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pack = self.root / "resources.pak"
        self.pack.write_bytes(b"original")
        self.backup = self.root / "resources.pak.before-pdf-zoom-fix"
        shell = patch.object(installer, "_powershell", return_value="0")
        self.shell = shell.start()
        self.addCleanup(shell.stop)
        patcher = patch.object(installer, "patch_bytes", side_effect=self.fake_patch)
        self.patcher = patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def fake_patch(data):
        patched = data + b"-patched"
        return patched, {"original_sha256": installer.sha256(data),
                         "patched_sha256": installer.sha256(patched)}

    def test_selects_executable_version_even_when_update_staged(self):
        chrome = self.root / "Google/Chrome/Application/chrome.exe"
        chrome.parent.mkdir(parents=True)
        chrome.touch()
        for version in ("123.4.5.6", "999.0.0.0"):
            (chrome.parent / version).mkdir()
        self.shell.return_value = "123.4.5.6"
        with patch.dict(os.environ, {"ProgramFiles": str(self.root)}, clear=True):
            self.assertEqual(installer.find_pack(), chrome.parent / "123.4.5.6/resources.pak")

    def test_check_and_incompatible_input_do_not_write(self):
        self.assertEqual(installer.install(self.pack, "check"), "Compatible")
        self.patcher.side_effect = ValueError("No matching viewer")
        with self.assertRaisesRegex(ValueError, "No matching viewer"):
            installer.install(self.pack, "apply")
        self.assertEqual(list(self.root.iterdir()), [self.pack])
        self.assertEqual(self.pack.read_bytes(), b"original")
        self.shell.assert_not_called()

    def test_apply_and_restore_are_repeatable(self):
        for _ in range(2):
            self.assertEqual(installer.install(self.pack, "apply"), "Applied")
            self.assertEqual(installer.install(self.pack, "check"), "Already patched")
            self.assertEqual(installer.install(self.pack, "apply"), "Already patched")
            self.assertEqual(self.pack.read_bytes(), b"original-patched")
            self.assertEqual(self.backup.read_bytes(), b"original")
            self.assertEqual(installer.install(self.pack, "restore"), "Restored")
            self.assertEqual(installer.install(self.pack, "restore"), "Already restored")
            self.assertEqual(self.pack.read_bytes(), b"original")

    def test_refuses_to_replace_while_chrome_is_open(self):
        self.shell.return_value = "2"
        with self.assertRaisesRegex(ValueError, "Quit Chrome"):
            installer.install(self.pack, "apply")
        self.assertEqual(list(self.root.iterdir()), [self.pack])
        self.assertEqual(self.pack.read_bytes(), b"original")
        self.shell.return_value = "0"
        installer.install(self.pack, "apply")
        self.shell.return_value = "1"
        with self.assertRaisesRegex(ValueError, "Quit Chrome"):
            installer.install(self.pack, "restore")
        self.assertEqual(self.pack.read_bytes(), b"original-patched")

    def test_interrupted_replacement_is_retryable(self):
        with patch.object(Path, "replace", side_effect=PermissionError("File locked")):
            with self.assertRaises(PermissionError):
                installer.install(self.pack, "apply")
        self.assertEqual(self.pack.read_bytes(), b"original")
        self.assertEqual(installer.install(self.pack, "apply"), "Applied")
        self.assertEqual(installer.install(self.pack, "restore"), "Restored")
        self.assertEqual(self.pack.read_bytes(), b"original")

    def test_restore_refuses_tampered_backup_or_changed_target(self):
        installer.install(self.pack, "apply")
        self.backup.write_bytes(b"wrong backup")
        with self.assertRaisesRegex(ValueError, "Backup does not match"):
            installer.install(self.pack, "restore")
        self.assertEqual(self.pack.read_bytes(), b"original-patched")
        self.backup.write_bytes(b"original")
        self.pack.write_bytes(b"updated")
        for action in ("apply", "restore"):
            with self.assertRaisesRegex(ValueError, "Installed pack does not match"):
                installer.install(self.pack, action)
        self.assertEqual(self.pack.read_bytes(), b"updated")

    def test_update_during_generation_cannot_be_overwritten(self):
        def concurrent_update(data):
            self.pack.write_bytes(b"new Chrome")
            return self.fake_patch(data)

        self.patcher.side_effect = concurrent_update
        with self.assertRaisesRegex(ValueError, "changed"):
            installer.install(self.pack, "apply")
        self.assertEqual(self.pack.read_bytes(), b"new Chrome")
        self.assertFalse(self.backup.exists())
