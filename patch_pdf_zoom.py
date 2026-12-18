#!/usr/bin/env python3
"""Build a patched Chrome PDF-viewer pack when the original zoom path is present."""
import argparse
import gzip
import hashlib
import json
import struct
import zlib
from pathlib import Path

import brotli

from pdf_viewer import find_viewer


GZIP = b"\x1f\x8b"
BROTLI = b"\x1e\x9b"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def unpack(data):
    """Read a Chromium DataPack without changing aliases or payload order."""
    if len(data) < 9:
        raise ValueError("Truncated DataPack header")
    version, = struct.unpack_from("<I", data)
    if version == 4:
        count, encoding = struct.unpack_from("<IB", data, 4)
        header_size, alias_count = 9, 0
    elif version == 5:
        if len(data) < 12:
            raise ValueError("Truncated DataPack header")
        encoding, count, alias_count = struct.unpack_from("<BxxxHH", data, 4)
        header_size = 12
    else:
        raise ValueError(f"Unknown Chromium DataPack format {version}")
    if encoding not in (0, 1, 2) or count > 65535:
        raise ValueError("Invalid DataPack encoding or resource count")
    alias_start = header_size + (count + 1) * 6
    table_end = alias_start + alias_count * 4
    if table_end > len(data):
        raise ValueError("Truncated resource/alias table")
    entries = list(struct.iter_unpack("<HI", data[header_size:alias_start]))
    offsets = [offset for _, offset in entries]
    if not offsets or offsets[0] != table_end or offsets[-1] != len(data):
        raise ValueError("Unexpected resource offsets")
    if offsets != sorted(offsets) or entries[-1][0] != 0:
        raise ValueError("Invalid resource ordering or sentinel")
    ids = [rid for rid, _ in entries[:-1]]
    if ids != sorted(set(ids)):
        raise ValueError("Resource IDs must be unique and sorted")
    alias_data = data[alias_start:table_end]
    taken = set(ids)
    for alias, index in struct.iter_unpack("<HH", alias_data):
        if index >= count:
            raise ValueError("Alias points outside the resource table")
        if alias in taken:
            raise ValueError("Alias ID collides with another entry")
        taken.add(alias)
    resources = [(entries[i][0], data[offsets[i]:offsets[i + 1]]) for i in range(count)]
    return encoding, resources, alias_data


def repack(encoding, resources, aliases, *, version=5):
    count = len(resources)
    if version == 4 and not aliases:
        header = struct.pack("<IIB", 4, count, encoding)
    elif version == 5 and len(aliases) % 4 == 0:
        header = struct.pack("<IBxxxHH", 5, encoding, count, len(aliases) // 4)
    else:
        raise ValueError("Invalid DataPack version or alias table")
    offset = len(header) + (count + 1) * 6 + len(aliases)
    parts = [header]
    for rid, payload in resources:
        parts.append(struct.pack("<HI", rid, offset))
        offset += len(payload)
    parts.extend([struct.pack("<HI", 0, offset), aliases])
    parts.extend(payload for _, payload in resources)
    return b"".join(parts)


def decode(payload):
    """Chromium GRIT uses a two-byte Brotli tag plus a 48-bit LE length."""
    try:
        if payload.startswith(GZIP):
            return gzip.decompress(payload)
        if payload.startswith(BROTLI):
            raw = brotli.decompress(payload[8:])
            if len(raw) != int.from_bytes(payload[2:8], "little"):
                raise ValueError("Invalid Brotli resource length")
            return raw
    except (gzip.BadGzipFile, EOFError, zlib.error, brotli.error) as error:
        raise ValueError("Corrupt compressed resource") from error
    return payload


def encode_like(payload, raw):
    if payload.startswith(GZIP):
        packed = bytearray(gzip.compress(raw, compresslevel=9, mtime=0))
        packed[9] = 255  # Keep the gzip OS field reproducible.
        return bytes(packed)
    if payload.startswith(BROTLI):
        return BROTLI + len(raw).to_bytes(6, "little") + brotli.compress(raw)
    return raw


def detect_viewer(resources, aliases):
    viewer = find_viewer((rid, decode(data)) for rid, data in resources)
    index = next(i for i, (rid, _) in enumerate(resources) if rid == viewer.resource_id)
    if any(i == index for _, i in struct.iter_unpack("<HH", aliases)):
        raise ValueError("Viewer script is shared by an alias")
    return index, viewer


def patch_bytes(original):
    """Check the viewer code, rewrite one field, and verify the resulting pack."""
    encoding, resources, aliases = unpack(original)
    version, = struct.unpack_from("<I", original)
    if repack(encoding, resources, aliases, version=version) != original:
        raise ValueError("Original pack did not round-trip byte for byte")
    index, viewer = detect_viewer(resources, aliases)
    rewritten = resources.copy()
    replacement = viewer.rewrite()
    rewritten[index] = (viewer.resource_id, encode_like(resources[index][1], replacement))
    patched = repack(encoding, rewritten, aliases, version=version)
    checked_encoding, checked, checked_aliases = unpack(patched)
    if (checked_encoding != encoding or checked_aliases != aliases or
            checked != rewritten or decode(checked[index][1]) != replacement):
        raise ValueError("Rebuilt pack failed resource verification")
    manifest = {
        "datapack_version": version,
        "original_sha256": sha256(original), "patched_sha256": sha256(patched),
        "resource_count": len(resources),
        "modified_resources": [{
            "resource_id": viewer.resource_id,
            "original_script_sha256": sha256(viewer.script),
            "patched_script_sha256": sha256(replacement),
            "update_zoom_in": viewer.zoom_in, "end": viewer.end,
        }],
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
