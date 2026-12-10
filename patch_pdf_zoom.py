#!/usr/bin/env python3
"""Build a patched Chrome PDF-viewer resource pack; never modify the input.

Tested input: Chrome 158.0.8127.89 for Windows, identified by SHA-256.
Only Python's standard library is required.
"""
import argparse
import gzip
import hashlib
import json
import struct
from pathlib import Path

SUPPORTED_VERSION = "158.0.8127.89"
SUPPORTED_ORIGINAL_SHA256 = "8220a44d3c5560b1ffb4c7710b90c4e6af9a784ecc8f8f2baa9a5bfe34c3a2a0"
BEFORE = b"postMessage_(message){assert(this.plugin_);this.plugin_.postMessage(message)}"
AFTER = (b"postMessage_(message){assert(this.plugin_);"
         b'if(message.type==="viewport"&&message.pinchPhase===3)'
         b"{message={...message,pinchPhase:4}}this.plugin_.postMessage(message)}")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def unpack(data):
    """Read a Chromium DataPack v5 without changing aliases or payload order."""
    if len(data) < 12:
        raise ValueError("Truncated DataPack header")
    version, encoding, count, alias_count = struct.unpack_from("<IBxxxHH", data)
    if version != 5:
        raise ValueError("Only Chromium DataPack version 5 is supported")
    table_end = 12 + (count + 1) * 6 + alias_count * 4
    if table_end > len(data):
        raise ValueError("Truncated resource/alias table")
    entries = [struct.unpack_from("<HI", data, 12 + i * 6) for i in range(count + 1)]
    offsets = [offset for _, offset in entries]
    if not offsets or offsets[0] != table_end or offsets[-1] != len(data):
        raise ValueError("Unexpected resource offsets")
    if offsets != sorted(offsets) or entries[-1][0] != 0:
        raise ValueError("Invalid resource ordering or sentinel")
    ids = [rid for rid, _ in entries[:-1]]
    if ids != sorted(set(ids)):
        raise ValueError("Resource IDs must be unique and sorted")
    alias_data = data[12 + (count + 1) * 6:table_end]
    for i in range(alias_count):
        _, index = struct.unpack_from("<HH", alias_data, i * 4)
        if index >= count:
            raise ValueError("Alias points outside the resource table")
    resources = [(entries[i][0], data[offsets[i]:offsets[i + 1]]) for i in range(count)]
    return encoding, resources, alias_data


def repack(encoding, resources, aliases):
    count = len(resources)
    offset = 12 + (count + 1) * 6 + len(aliases)
    parts = [struct.pack("<IBxxxHH", 5, encoding, count, len(aliases) // 4)]
    for rid, payload in resources:
        parts.append(struct.pack("<HI", rid, offset))
        offset += len(payload)
    parts.extend([struct.pack("<HI", 0, offset), aliases])
    parts.extend(payload for _, payload in resources)
    return b"".join(parts)


def patch_bytes(original):
    """Patch a recognized pack, with exact round-trip and resource checks."""
    if sha256(original) != SUPPORTED_ORIGINAL_SHA256:
        raise ValueError(
            "Unsupported or already modified resources.pak. "
            f"This release only supports the tested Windows Chrome {SUPPORTED_VERSION} pack. "
            "Nothing was changed. Do not copy an old pack into a newer Chrome version."
        )
    encoding, resources, aliases = unpack(original)
    if repack(encoding, resources, aliases) != original:
        raise ValueError("Original pack did not round-trip byte for byte")
    changed = []
    rewritten = []
    for rid, payload in resources:
        raw = gzip.decompress(payload) if payload.startswith(b"\x1f\x8b") else payload
        if b"pinchVectorX" in raw and BEFORE in raw:
            if raw.count(BEFORE) != 1:
                raise ValueError("Ambiguous patch location")
            replacement = raw.replace(BEFORE, AFTER)
            changed.append({"resource_id": rid, "original_script_sha256": sha256(raw),
                            "patched_script_sha256": sha256(replacement)})
            # Fix the gzip timestamp and OS marker for reproducible output
            # across Python versions/platforms. Byte 9 is the gzip OS field.
            packed = bytearray(gzip.compress(replacement, compresslevel=9, mtime=0))
            packed[9] = 255
            payload = bytes(packed)
        rewritten.append((rid, payload))
    if len(changed) != 1:
        raise ValueError(f"Expected exactly one PDF-viewer resource; found {len(changed)}")
    patched = repack(encoding, rewritten, aliases)
    checked_encoding, checked, checked_aliases = unpack(patched)
    differences = [rid for (rid, a), (_, b) in zip(resources, checked) if a != b]
    if (checked_encoding != encoding or checked_aliases != aliases or
            len(checked) != len(resources) or differences != [changed[0]["resource_id"]]):
        raise ValueError("Unexpected changes outside the targeted resource")
    manifest = {
        "tested_chrome_version": SUPPORTED_VERSION,
        "original_sha256": sha256(original), "patched_sha256": sha256(patched),
        "resource_count": len(resources), "modified_resources": changed,
        "other_resources_and_aliases_unchanged": True,
        "workaround": "Force native rerasterization for zoom-in viewport messages",
    }
    return patched, manifest


def patch_file(source, destination):
    source, destination = Path(source), Path(destination)
    manifest_path = destination.with_name(destination.name + ".manifest.json")
    if source.resolve() == destination.resolve():
        raise ValueError("Input and output must be different files")
    if destination.exists() or manifest_path.exists():
        raise ValueError("Output or manifest already exists; choose a fresh destination")
    patched, manifest = patch_bytes(source.read_bytes())
    # Exclusive creation also guards against an output appearing after the check.
    with destination.open("xb") as stream:
        stream.write(patched)
    with manifest_path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(manifest, stream, indent=2)
        stream.write("\n")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Original installed resources.pak")
    parser.add_argument("output", type=Path, help="New patched pack; input stays untouched")
    args = parser.parse_args()
    try:
        manifest = patch_file(args.source, args.output)
    except (OSError, ValueError, struct.error) as error:
        parser.exit(1, f"Error: {error}\n")
    print(json.dumps(manifest, indent=2))
    print("Patched output created. The installed Chrome files have NOT been changed.")


if __name__ == "__main__":
    main()
