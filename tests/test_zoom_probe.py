"""Exercise the offscreen probe without a browser or optional dependencies."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import zoom_probe as probe


class MotionTests(unittest.TestCase):
    def test_require_zoom_progress_and_a_visible_jump_on_release(self):
        trial = dict(count=13, steps=13, ratio=2, ended=True, duration=1.4, contrast=40,
                     content_delta=60, changed=1, longest_still=12, release_delta=63)
        self.assertEqual(probe._motion(**trial), "frozen")
        moving = dict(trial, changed=13, longest_still=0, release_delta=0)
        self.assertEqual(probe._motion(**moving), "smooth")
        for override in (dict(count=6, steps=6), dict(steps=1), dict(ratio=1.1),
                         dict(ended=False), dict(duration=3), dict(contrast=0),
                         dict(content_delta=0), dict(changed=6), dict(longest_still=4),
                         dict(release_delta=0)):
            with self.subTest(override=override):
                self.assertEqual(probe._motion(**dict(trial, **override)), "inconclusive")


class FixtureTests(unittest.TestCase):
    def test_pdf_offsets_and_page_count(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "probe.pdf"
            probe._fixture(path)
            data = path.read_bytes()
        self.assertEqual(data.count(b"/Type /Page "), 3)
        start = int(data.split(b"startxref\n")[1].splitlines()[0])
        table = data[start:].splitlines()
        self.assertEqual(table[0], b"xref")
        for i in range(1, int(table[1].split()[1])):
            offset = int(table[i + 2].split()[0])
            self.assertTrue(data[offset:].startswith(f"{i} 0 obj\n".encode("ascii")))


@patch.dict(os.environ, {"PWDEBUG": ""})
class ProbeTests(unittest.TestCase):
    version = "172.0.0.123"
    exe = Path(__file__).resolve()  # A real path. The launch itself is mocked.

    def setUp(self):
        self.driver = MagicMock()
        self.launch = AsyncMock()
        self.driver.return_value.__aenter__.return_value.chromium.launch_persistent_context = self.launch
        self.context = self.launch.return_value
        self.page = AsyncMock()
        self.context.pages = [self.page]
        self.session = self.context.new_cdp_session.return_value
        self.session.send.return_value = {"product": "Chrome/" + self.version}
        viewer = AsyncMock()
        viewer.url = probe._VIEWER + "index.html"
        self.page.frames = [viewer]
        self.measure = AsyncMock()
        for mock in (patch.object(probe, "_driver", self.driver),
                     patch.object(probe, "_measure", self.measure),
                     patch.object(probe.asyncio, "sleep", AsyncMock())):
            mock.start()
            self.addCleanup(mock.stop)

    def test_offscreen_native_viewer_only_and_profile_cleanup(self):
        self.measure.side_effect = [{"motion": "frozen"}, {"motion": "smooth"}]
        result = probe.probe(self.exe, self.version)
        self.assertEqual(result["verdict"], "frozen")
        self.launch.assert_awaited_once()
        args, kwargs = self.launch.await_args
        self.assertEqual(kwargs["executable_path"], str(self.exe))
        for key in ("headless", "chromium_sandbox", "offline"):
            self.assertIs(kwargs[key], True)
        profile = Path(args[0])
        self.assertEqual(profile.name, "profile")
        self.assertEqual(self.page.goto.await_args.args[0], (profile.parent / "probe.pdf").as_uri())
        self.assertEqual([call.args[-1] for call in self.measure.await_args_list], [1, -1])
        self.context.close.assert_awaited_once()
        self.assertFalse(profile.parent.exists())

    def test_control_must_be_smooth(self):
        self.measure.side_effect = [{"motion": "frozen"}, {"motion": "inconclusive"}]
        result = probe.probe(self.exe, self.version)
        self.assertEqual(result["verdict"], "inconclusive")
        self.measure.assert_awaited()

    def test_no_headed_fallback_and_no_leaked_exception_paths(self):
        self.launch.side_effect = RuntimeError("private path")
        result = probe.probe(self.exe, self.version)
        self.assertEqual(result, {"verdict": "inconclusive", "reason": "RuntimeError"})
        self.launch.assert_awaited_once()
        self.assertIs(self.launch.await_args.kwargs["headless"], True)
        self.assertFalse(Path(self.launch.await_args.args[0]).parent.exists())

    def test_version_change_during_launch(self):
        result = probe.probe(self.exe, "173.0.0.0")
        self.assertEqual(result, {"verdict": "inconclusive", "reason": "version_mismatch"})
        self.page.goto.assert_not_awaited()
        self.context.close.assert_awaited_once()

    def test_native_viewer_missing(self):
        self.page.frames = []
        result = probe.probe(self.exe, self.version)
        self.assertEqual(result, {"verdict": "inconclusive", "reason": "viewer_missing"})
        self.measure.assert_not_awaited()
        self.context.close.assert_awaited_once()

    def test_never_open_the_interactive_debugger(self):
        os.environ["PWDEBUG"] = "1"
        result = probe.probe(self.exe, self.version)
        self.assertEqual(result["verdict"], "inconclusive")
        self.driver.assert_not_called()
