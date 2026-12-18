"""Test Chrome's native PDF renderer offscreen in a disposable profile."""

import argparse
import asyncio
import base64
import io
import json
import os
import tempfile
import time
from pathlib import Path


_VIEWER = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/"
_READY = """() => {
    const v = document.querySelector('pdf-viewer');
    return v?.getLoadSucceededForTesting?.() === true &&
        v.documentDimensions?.pageDimensions?.length === 3;
}"""
_STATE = """() => {
    const v = document.querySelector('pdf-viewer').viewport;
    return [v.getZoom(), v.pinchPhase];
}"""


def _fixture(path):
    """Draw text and horizontal rules using only PDF's built-in operators."""
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Count 3 /Kids [3 0 R 5 0 R 7 0 R] /MediaBox [0 0 595 842] "
        "/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 "
        "/BaseFont /Helvetica >> >> >> >>",
    ]
    for n in range(3):
        objects.append(f"<< /Type /Page /Parent 2 0 R /Contents {4 + 2*n} 0 R >>")
        stream = "0.8 w\n"
        for row in range(40):
            y = 802 - row * 19
            text = f"{n+1}.{row+1}  " + "PDF 0123456789  " * 6
            stream += f"BT /F1 10 Tf 40 {y} Td ({text}) Tj ET\n40 {y-5} m 550 {y-5} l S\n"
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}endstream")
    # All objects are ASCII so string lengths are byte offsets, including on Windows.
    pdf = "%PDF-1.4\n"
    xref = f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n"
    for index, obj in enumerate(objects, 1):
        xref += f"{len(pdf):010d} 00000 n \n"
        pdf += f"{index} 0 obj\n{obj}\nendobj\n"
    trailer = f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{len(pdf)}\n%%EOF\n"
    path.write_bytes((pdf + xref + trailer).encode("ascii"))


async def _image(cdp):
    from PIL import Image

    # Compare only the central page area. Exclude controls, sidebar and scrollbars.
    result = await cdp.send("Page.captureScreenshot", {
        "format": "jpeg", "quality": 80, "captureBeyondViewport": False,
        "clip": {"x": 500, "y": 160, "width": 460, "height": 430, "scale": 1},
    })
    with Image.open(io.BytesIO(base64.b64decode(result["data"]))) as image:
        return image.convert("L").resize((192, 160))


def _delta(a, b):
    from PIL import ImageChops, ImageStat

    return ImageStat.Stat(ImageChops.difference(a, b)).mean[0]


async def _wheel(page, direction):
    await page.keyboard.down("Control")
    try:
        start = time.monotonic()
        for i in range(42):
            await page.mouse.wheel(0, -2 * direction)
            await asyncio.sleep(max(0, start + (i + 1) / 30 - time.monotonic()))
    finally:
        await page.keyboard.up("Control")


def _motion(*, count, steps, ratio, ended, duration, contrast, content_delta,
            changed, longest_still, release_delta):
    # Require the viewer's actual zoom to advance, a detailed image and a complete
    # gesture. Sparse captures and a slow machine cannot establish a freeze.
    valid = (count >= 8 and steps >= 7 and steps >= count * 0.75
             and ratio > 1.4 and ended and duration < 2.4
             and contrast > 4 and content_delta > 4)
    if valid and changed >= 7 and changed >= count * 0.75:
        return "smooth"
    if valid and changed <= 2 and longest_still >= count * 0.6 and release_delta > 4:
        return "frozen"
    return "inconclusive"


async def _measure(page, viewer, cdp, direction):
    from PIL import ImageStat

    initial, idle = await viewer.evaluate(_STATE)
    if not isinstance(idle, int) or initial <= 0:
        raise ValueError("invalid initial state")
    baseline = previous = await _image(cdp)
    changed = steps = count = 0
    still = longest_still = 0
    last_zoom = initial
    start = time.monotonic()
    async with asyncio.TaskGroup() as group:
        task = group.create_task(_wheel(page, direction))
        while not task.done():
            await asyncio.sleep(0.06)
            zoom, phase = await viewer.evaluate(_STATE)
            if phase == idle or task.done():
                continue
            image = await _image(cdp)
            _, phase_after = await viewer.evaluate(_STATE)
            if phase_after != phase or task.done():
                continue
            count += 1
            steps += (zoom - last_zoom) * direction > 0.001
            moved = _delta(previous, image) > 1.0
            changed += moved
            still = 0 if moved else still + 1
            longest_still = max(longest_still, still)
            previous, last_zoom = image, zoom
    duration = time.monotonic() - start
    await asyncio.sleep(0.55)
    final_zoom, final_phase = await viewer.evaluate(_STATE)
    final = await _image(cdp)
    ratio = (final_zoom / initial) ** direction
    content_delta, release_delta = _delta(baseline, final), _delta(previous, final)
    motion = _motion(
        count=count, steps=steps, ratio=ratio, ended=final_phase == idle, duration=duration,
        contrast=min(ImageStat.Stat(img).stddev[0] for img in (baseline, previous, final)),
        content_delta=content_delta, changed=changed, longest_still=longest_still,
        release_delta=release_delta,
    )
    return {
        "motion": motion, "samples": count, "zoom_steps": steps, "changes": changed,
        "zoom_ratio": round(final_zoom / initial, 3), "ended": idle == final_phase,
        "content_delta": round(content_delta, 2), "release_delta": round(release_delta, 2),
        "duration_ms": round(1000 * duration), "longest_still_samples": longest_still,
    }


def _driver():
    from playwright.async_api import async_playwright

    return async_playwright()


async def _run(exe, version, root):
    pdf = root / "probe.pdf"
    _fixture(pdf)
    async with _driver() as pw:
        context = await pw.chromium.launch_persistent_context(
            str(root / "profile"), executable_path=str(exe.resolve(strict=True)),
            headless=True, chromium_sandbox=True, offline=True, timeout=15000,
            viewport={"width": 1200, "height": 780}, device_scale_factor=1,
            args=["--no-first-run", "--no-default-browser-check",
                  "--disable-extensions", "--disable-background-networking",
                  "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        try:
            page = context.pages[0]
            cdp = await context.new_cdp_session(page)
            if (await cdp.send("Browser.getVersion"))["product"] != "Chrome/" + version:
                return {"verdict": "inconclusive", "reason": "version_mismatch"}
            await page.goto(pdf.as_uri(), timeout=8000)
            for _ in range(60):
                viewer = next((f for f in page.frames if f.url.startswith(_VIEWER)), None)
                if viewer:
                    break
                await asyncio.sleep(0.1)
            else:
                return {"verdict": "inconclusive", "reason": "viewer_missing"}
            await viewer.wait_for_function(_READY, timeout=8000)
            await page.mouse.move(650, 420)
            await asyncio.sleep(0.6)
            zoom_in = await _measure(page, viewer, cdp, 1)
            zoom_out = await _measure(page, viewer, cdp, -1)
            verdict = zoom_in["motion"] if zoom_out["motion"] == "smooth" else "inconclusive"
            return {"verdict": verdict, "zoom_in": zoom_in, "zoom_out": zoom_out}
        finally:
            await context.close()


def probe(exe: Path, version: str) -> dict:
    """Only a live viewer with smooth zoom-out can confirm a zoom-in freeze."""
    if os.environ.get("PWDEBUG"):
        # Playwright's interactive debugger can open an Inspector window.
        return {"verdict": "inconclusive", "reason": "debugger_enabled"}
    try:
        with tempfile.TemporaryDirectory(prefix="pdf-zoom-", ignore_cleanup_errors=True) as root:
            return asyncio.run(asyncio.wait_for(_run(exe, version, Path(root)), timeout=45))
    except Exception as exc:
        # Exception messages from Chrome and Playwright can contain local paths.
        return {"verdict": "inconclusive", "reason": type(exc).__name__}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path, help="Path to chrome.exe")
    parser.add_argument("version", help="Expected Chrome product version")
    args = parser.parse_args()
    print(json.dumps(probe(args.exe, args.version)))
