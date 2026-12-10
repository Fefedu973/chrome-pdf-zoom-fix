import gzip
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import patch_pdf_zoom as zoom


def make_pack(script=None):
    if script is None:
        script = b"/* synthetic test fixture */ pinchVectorX;" + zoom.BEFORE
    resources = [(10, b"unrelated resource"), (20, gzip.compress(script, mtime=0)), (30, b"other bytes")]
    return zoom.repack(1, resources, struct.pack("<HH", 40, 0))


class ResourcePatchTests(unittest.TestCase):
    def test_round_trip_preserves_aliases_and_all_payloads(self):
        original = make_pack()
        self.assertEqual(zoom.repack(*zoom.unpack(original)), original)

    def test_only_viewer_changes_and_workaround_is_present(self):
        original = make_pack()
        with patch.object(zoom, "SUPPORTED_ORIGINAL_SHA256", zoom.sha256(original)):
            result, manifest = zoom.patch_bytes(original)
        before, after = zoom.unpack(original), zoom.unpack(result)
        self.assertEqual(before[0], after[0])
        self.assertEqual(before[2], after[2])
        self.assertEqual(before[1][0], after[1][0])
        self.assertEqual(before[1][2], after[1][2])
        script = gzip.decompress(after[1][1][1])
        self.assertIn(zoom.AFTER, script)
        self.assertNotIn(zoom.BEFORE, script)
        self.assertEqual(manifest["modified_resources"][0]["resource_id"], 20)

    def test_unknown_pack_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            zoom.patch_bytes(make_pack())

    def test_duplicate_patch_locations_are_rejected(self):
        original = make_pack(b"pinchVectorX;" + zoom.BEFORE * 2)
        with patch.object(zoom, "SUPPORTED_ORIGINAL_SHA256", zoom.sha256(original)):
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                zoom.patch_bytes(original)

    def test_missing_viewer_is_rejected(self):
        original = make_pack(b"not the PDF viewer")
        with patch.object(zoom, "SUPPORTED_ORIGINAL_SHA256", zoom.sha256(original)):
            with self.assertRaisesRegex(ValueError, "exactly one"):
                zoom.patch_bytes(original)

    def test_corrupt_offsets_are_rejected(self):
        original = bytearray(make_pack())
        struct.pack_into("<I", original, 14, 0)
        with self.assertRaisesRegex(ValueError, "offsets"):
            zoom.unpack(bytes(original))

    def test_truncated_header_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Truncated"):
            zoom.unpack(b"\x05")

    def test_invalid_alias_is_rejected(self):
        bad = zoom.repack(1, [(10, b"data")], struct.pack("<HH", 20, 1))
        with self.assertRaisesRegex(ValueError, "Alias"):
            zoom.unpack(bad)

    def test_file_patch_leaves_source_unchanged_and_refuses_overwrite(self):
        original = make_pack()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "original.pak"
            output = Path(directory) / "patched.pak"
            source.write_bytes(original)
            with patch.object(zoom, "SUPPORTED_ORIGINAL_SHA256", zoom.sha256(original)):
                zoom.patch_file(source, output)
                self.assertEqual(source.read_bytes(), original)
                self.assertTrue(output.with_name("patched.pak.manifest.json").exists())
                with self.assertRaisesRegex(ValueError, "already exists"):
                    zoom.patch_file(source, output)

    def test_same_input_and_output_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "original.pak"
            source.write_bytes(make_pack())
            with self.assertRaisesRegex(ValueError, "different"):
                zoom.patch_file(source, source)

    def test_manifest_has_no_local_paths(self):
        original = make_pack()
        with patch.object(zoom, "SUPPORTED_ORIGINAL_SHA256", zoom.sha256(original)):
            _, manifest = zoom.patch_bytes(original)
        self.assertNotIn("source", manifest)
        self.assertNotIn("destination", manifest)


if __name__ == "__main__":
    unittest.main()
