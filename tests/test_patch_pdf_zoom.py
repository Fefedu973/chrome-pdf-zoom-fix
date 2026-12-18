import gzip
import struct
import tempfile
import unittest
from pathlib import Path

import brotli

import patch_pdf_zoom as zoom
from test_behavior import VIEWER


def make_pack(script=VIEWER):
    resources = [(10, b"unrelated resource"), (20, gzip.compress(script, mtime=0)),
                 (30, b"other bytes")]
    return zoom.repack(1, resources, struct.pack("<HH", 40, 0))


class ResourcePatchTests(unittest.TestCase):
    def test_round_trip_preserves_aliases_and_all_payloads(self):
        original = make_pack()
        self.assertEqual(zoom.repack(*zoom.unpack(original)), original)

    def test_only_viewer_changes_and_workaround_is_present(self):
        original = make_pack()
        result, manifest = zoom.patch_bytes(original)
        before, after = zoom.unpack(original), zoom.unpack(result)
        self.assertEqual(before[0], after[0])
        self.assertEqual(before[2], after[2])
        self.assertEqual(before[1][0], after[1][0])
        self.assertEqual(before[1][2], after[1][2])
        script = gzip.decompress(after[1][1][1])
        self.assertIn(b"pinchPhase:pinchPhase", script.split(b"afterZoom()")[0])
        self.assertEqual(script.count(b"pinchPhase:pinchPhase"), 1)
        self.assertEqual(manifest["modified_resources"][0]["resource_id"], 20)
        self.assertEqual(manifest["original_sha256"], zoom.sha256(original))
        self.assertEqual(manifest["patched_sha256"], zoom.sha256(result))

    def test_other_ids_encodings_compressions_and_pack_formats(self):
        compressed = b"\x1e\x9b" + len(VIEWER).to_bytes(6, "little") + brotli.compress(VIEWER)
        for version in (4, 5):
            for kind, script in [("plain", VIEWER), ("gzip", gzip.compress(VIEWER)),
                                 ("brotli", compressed)]:
                with self.subTest(version=version, kind=kind):
                    pack = zoom.repack(0, [(32123, script)], b"", version=version)
                    result, manifest = zoom.patch_bytes(pack)
                    self.assertEqual(result[:4], pack[:4])
                    self.assertEqual(manifest["modified_resources"][0]["resource_id"], 32123)
                    payload = dict(zoom.unpack(result)[1])[32123]
                    self.assertEqual(payload[:2], script[:2])
                    self.assertNotEqual(zoom.decode(payload), VIEWER)
                    with self.assertRaisesRegex(ValueError, "already mapped"):
                        zoom.patch_bytes(result)

    def test_split_modules_shorthand_spacing_renames_and_object_enum(self):
        producer, controller = VIEWER.split(b"class PluginController")
        producer = (b"const E={NONE:0,START:1,UPDATE_ZOOM_OUT:2,UPDATE_ZOOM_IN:6,END:7};"
                    + producer[producer.index(b"class Viewport"):].replace(b"PinchPhase", b"E"))
        controller = (b"class C" + controller.replace(b"postMessage_", b"send")
                      .replace(b"message", b"m").replace(b"pinchPhase:pinchPhase,", b"pinchPhase,")
                      .replace(b'assert(this.plugin_);', b'/* comment */')
                      .replace(b'type:"viewport"', b"'type' : 'viewport'"))
        original = zoom.repack(1, [(10, producer), (11, controller)], b"")
        patched, manifest = zoom.patch_bytes(original)
        resources = dict(zoom.unpack(patched)[1])
        self.assertEqual(resources[10], producer)
        self.assertIn(b"pinchPhase:(p=>p===6?7:p)(pinchPhase)", resources[11])
        self.assertEqual(manifest["modified_resources"][0]["resource_id"], 11)

    def test_direct_send_and_inlined_getter(self):
        direct = VIEWER.replace(b"this.postMessage_({", b"this.plugin_.postMessage({")
        direct = direct.replace(b"pinchPhase:pinchPhase,", b"pinchPhase:this.viewport_.pinchPhase,")
        result, _ = zoom.patch_bytes(make_pack(direct))
        script = gzip.decompress(zoom.unpack(result)[1][1][1])
        self.assertEqual(script.count(b"this.viewport_.pinchPhase"),
                         direct.count(b"this.viewport_.pinchPhase"))

    def test_missing_or_changed_behavior_is_rejected(self):
        for reason, script in {
            "only a comment": b"/*" + VIEWER + b"*/",
            "only a string": b"const fake = " + repr(VIEWER.decode()).encode() + b";",
            "wrong message": VIEWER.replace(b'"viewport"', b'"other"'),
            "zoom already ends": VIEWER.replace(b":PinchPhase.UPDATE_ZOOM_IN;", b":PinchPhase.END;"),
            "getter remaps": VIEWER.replace(b"return this.pinchPhase_", b"return PinchPhase.END"),
            "mapped at source": VIEWER.replace(b"=this.viewport_.pinchPhase;", b"=PinchPhase.END;"),
            "old workaround": VIEWER.replace(
                b"this.plugin_.postMessage(message)",
                b'if(message.type==="viewport"&&message.pinchPhase===3)'
                b"{message={...message,pinchPhase:4}}this.plugin_.postMessage(message)"),
            "unknown phase": VIEWER.replace(b'["END"]=14', b'["END"]=f()'),
            "duplicate code": VIEWER.replace(b'["END"]=14', b'["END"]=13'),
            "unrelated enum": VIEWER.replace(b"PinchPhase.", b"OtherPhase."),
            "unrelated data": b"pinchVectorX;class Test{postMessage_(m){this.plugin_.postMessage(m)}}",
            "spread": VIEWER.replace(b"pinchVectorY:-6", b"pinchVectorY:-6,...more"),
            "invalid JS": VIEWER + b"function {",
        }.items():
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                zoom.patch_bytes(make_pack(script))

    def test_duplicate_patch_locations_are_rejected(self):
        duplicate = VIEWER + VIEWER[VIEWER.index(b"class PluginController"):]
        for original in (make_pack(duplicate), zoom.repack(1, [(1, VIEWER), (2, VIEWER)], b"")):
            with self.assertRaisesRegex(ValueError, "exactly one"):
                zoom.patch_bytes(original)

    def test_missing_viewer_is_rejected(self):
        original = make_pack(b"not the PDF viewer")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            zoom.patch_bytes(original)

    def test_alias_to_viewer_and_broken_compression_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "shared"):
            zoom.patch_bytes(zoom.repack(1, [(10, VIEWER)], struct.pack("<HH", 20, 0)))
        for bad in (b"\x1f\x8b", b"\x1e\x9b" + b"\x00"*6 + brotli.compress(VIEWER)):
            with self.assertRaises(ValueError):
                zoom.patch_bytes(zoom.repack(1, [(10, bad)], b""))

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
        _, manifest = zoom.patch_bytes(original)
        self.assertNotIn("source", manifest)
        self.assertNotIn("destination", manifest)


if __name__ == "__main__":
    unittest.main()
