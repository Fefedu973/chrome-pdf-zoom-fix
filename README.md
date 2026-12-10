# Chrome PDF zoom freeze workaround

An unofficial JavaScript workaround for Chrome's **built-in PDF viewer** when
zooming in freezes the page content until the gesture stops. It keeps the native
viewer and PDFium; it does not install a replacement PDF extension.

**Tested on Windows with Chrome 158.0.8127.89.** The patcher accepts only the
SHA-256 fingerprint of the original resource pack tested with that version. This
is a local workaround, not an official Google fix or a general PDF performance fix.
Do not downgrade Chrome to use it; unsupported versions need a new review.

## The symptom

- Pinch-to-zoom in: the zoom percentage changes, but the page image stays mostly
  frozen and catches up when the gesture ends.
- Ctrl + wheel zoom-in has the same behavior.
- Zooming out behaves differently and continues to redraw.

The workaround was reproduced in a clean Chrome profile without user extensions,
on both a generated test PDF and a local five-page text PDF. The user also
confirmed that zooming worked after installation in their normal Chrome profile.

**A delay before the first scroll movement is a separate issue. This repository
does not claim to fix that delay or guarantee 120/240 Hz scrolling.**

## What changes

Chrome's PDF-viewer JavaScript sends `viewport` messages to the native renderer.
During zoom-in, native code normally scales the existing snapshot to avoid
rerasterizing every step. In the affected case, that snapshot does not visibly
update during the gesture; a fresh raster at gesture end makes the page catch up.

This workaround changes only zoom-in viewport messages:

```typescript
if (message.type === 'viewport' &&
    message.pinchPhase === PinchPhase.UPDATE_ZOOM_IN) {
  message = {...message, pinchPhase: PinchPhase.END};
}
```

The native enum values are `UPDATE_ZOOM_IN = 3` and `END = 4`. Sending `END` here
requests a new native raster for each zoom-in update. It does **not** end the
gesture in the JavaScript UI. Zoom-out and ordinary scrolling messages are left
unchanged.

This is a workaround for the snapshot-transform path. An absent paint
invalidation in `PdfViewWebPlugin::UpdateLayerTransform()` is a plausible native
cause, but this repository does not establish a fully tested upstream C++ fix.

**Tradeoff:** rerasterizing each update may increase CPU use on complex PDFs.

Relevant Chromium sources at the exact revision examined:

- [JavaScript controller](https://chromium.googlesource.com/chromium/src/+/1de57fa19722fa6d6841d4f596c394d015580656/chrome/browser/resources/pdf/controller.ts)
- [Native viewer](https://chromium.googlesource.com/chromium/src/+/1de57fa19722fa6d6841d4f596c394d015580656/pdf/pdf_view_web_plugin.cc)
- [Readable TypeScript diff](patches/controller.ts.patch)

## Build a patched resource pack locally

Requirements: Windows Chrome **158.0.8127.89**, Python **3.10+**, and a backup.
The patcher uses only Python's standard library. No Chrome binaries or resource
packs are distributed by this repository.

The supported original `resources.pak` fingerprint is:

```text
8220a44d3c5560b1ffb4c7710b90c4e6af9a784ecc8f8f2baa9a5bfe34c3a2a0
```

From a downloaded/cloned copy of this repository, in PowerShell:

```powershell
python .\patch_pdf_zoom.py `
  'C:\Program Files\Google\Chrome\Application\158.0.8127.89\resources.pak' `
  '.\resources.pak.patched'
```

This creates a new pack and a SHA-256 manifest. **It does not modify the installed
Chrome file.** Unknown versions, modified inputs, ambiguous matches and existing
output files are rejected. An already patched input is also rejected.

The script reads Chromium DataPack v5, decompresses the target JavaScript,
patches the recognized function, recompresses it, and rebuilds resource offsets.
It verifies an exact round-trip of the original pack and that every other
resource and every alias stays unchanged. In the tested pack, one JavaScript
resource is modified out of 5,962 resources.

## Install and undo

Save your work and **quit Chrome completely**, including background processes.
Replacing the pack requires administrator rights for a normal Program Files
installation. These instructions deliberately keep installation separate from
generation of the patched file.

Open PowerShell as administrator and adapt the second path to the patched file
you just generated:

```powershell
$target = 'C:\Program Files\Google\Chrome\Application\158.0.8127.89\resources.pak'
$patched = 'C:\path\to\chrome-pdf-zoom-fix\resources.pak.patched'
$backup = $target + '.before-pdf-zoom-fix'

if (Get-Process chrome -ErrorAction SilentlyContinue) { throw 'Quit Chrome first.' }
if (Test-Path -LiteralPath $backup) { throw 'Backup already exists; inspect it first.' }
if ((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne
    '8220a44d3c5560b1ffb4c7710b90c4e6af9a784ecc8f8f2baa9a5bfe34c3a2a0') {
  throw 'Unsupported or already modified Chrome pack.'
}
$manifest = Get-Content -Raw -LiteralPath ($patched + '.manifest.json') | ConvertFrom-Json
if ((Get-FileHash -LiteralPath $patched -Algorithm SHA256).Hash -ne $manifest.patched_sha256) {
  throw 'Patched file does not match its generated manifest.'
}
Copy-Item -LiteralPath $target -Destination $backup
Copy-Item -LiteralPath $patched -Destination $target -Force
```

Reopen Chrome normally. Test pinch-in/out, Ctrl + wheel in/out, scrolling,
selection and any PDF forms or annotations you use.

To undo, quit Chrome and use an administrator PowerShell:

```powershell
$target = 'C:\Program Files\Google\Chrome\Application\158.0.8127.89\resources.pak'
if (Get-Process chrome -ErrorAction SilentlyContinue) { throw 'Quit Chrome first.' }
$backup = $target + '.before-pdf-zoom-fix'
if ((Get-FileHash -LiteralPath $backup -Algorithm SHA256).Hash -ne
    '8220a44d3c5560b1ffb4c7710b90c4e6af9a784ecc8f8f2baa9a5bfe34c3a2a0') {
  throw 'Backup does not match the supported original.'
}
Copy-Item -LiteralPath $backup -Destination $target -Force
```

Chrome updates can overwrite the workaround. **Never copy an old resource pack
into a new Chrome version**, and do not disable updates to keep this patch.
An unknown version needs a new review, fingerprint and regression test.

## Measurements

These are the medians of the longest captured content-change gaps over two runs
on one Windows machine, using the same local five-page PDF:

| Scenario | Original pack | Patched pack |
| --- | ---: | ---: |
| Ctrl + wheel zoom-in, about 2 s of input | 1,869.75 ms | 196.70 ms |
| Synthetic touch pinch-in, about 1.2 s of input | 1,026.71 ms | 113.01 ms |

The patched-pack tests used the same executable with a modified resource pack,
not a per-test JavaScript injection. A later test against the installed Chrome
measured 192.07 ms and 121.37 ms, respectively. Raw numeric results, with local
paths and frame identifiers removed, are in [results/](results/).

These are **capture-derived gaps, not physical display FPS or touchpad input
latency**. Capture adds overhead. The pinch is a synthetic touchscreen gesture,
not a recording of a physical precision touchpad. The five-page PDF is private
and is not distributed; the benchmark generates a separate synthetic fixture by
default. Results do not establish universal performance on other documents or
machines.

## Tests

Resource-patcher unit tests require no third-party packages:

```powershell
python -m unittest discover -s tests -v
```

The optional browser benchmark needs installed Chrome and the packages below:

```powershell
python -m pip install -r requirements-benchmark.txt
python tools\benchmark.py --variants baseline --repeat 2 --assert-no-freeze
```

Use `--pdf 'C:\path\example.pdf'` for another local PDF or `--chrome
'C:\path\chrome.exe'` for a separate Chrome copy. The benchmark opens a separate
test profile and serves the fixture only on `127.0.0.1`. It does not use or copy
your normal profile. Run before and after patching for a comparison; `baseline`
means the executable/resource pack currently selected, not necessarily an
unpatched pack.

`--assert-no-freeze` exits nonzero when the zoom-in capture gap exceeds 250 ms,
when too few zoom changes are observed, or when a requested scroll produces no
meaningful movement. This is a freeze detector, not a smoothness certification.
CI runs the resource-patcher tests, not the Windows/GPU benchmark.

## Scope and contributing

This project was developed with AI-assisted source inspection and testing.
Please report the exact Chrome version, OS, original pack SHA-256, gesture,
whether a clean profile reproduces it, and sanitized measurements. Do not upload
private PDFs, browser profiles, cookies or traces containing personal data.

Changes supporting another version should include a reviewed code match, pack
round-trip checks, preserved unrelated resources, and before/after zoom tests.
