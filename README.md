# Chrome PDF zoom freeze workaround

Chrome's built-in PDF viewer can freeze the page image during a pinch or
Ctrl + wheel zoom-in. The zoom percentage changes, but the page only catches up
when the gesture ends. This workaround asks the native PDF renderer to redraw at
each zoom-in step. It keeps Chrome's viewer, PDFium and the normal gesture state.

**Compatibility follows the viewer code.** There is no Chrome version, resource
ID or SHA-256 allowlist. The patcher checks the JavaScript in your own
`resources.pak` on every run. Tested on Windows with Chrome 158.0.8127.89 and
159.0.8154.113.

## Automatic updates on Windows

The optional [installer](install-automation.ps1) checks your installed Chrome
after updates. It applies the workaround only when the viewer code matches
**and a local, offscreen zoom test reproduces the freeze**. You can also
[apply the patch manually](#manual-installation-on-windows).

### Install

1. [Download the repository ZIP](https://github.com/Fefedu973/chrome-pdf-zoom-fix/archive/refs/heads/main.zip)
   and extract it, or clone this repository. Review the script before running it.
2. Open **64-bit Windows PowerShell** in the extracted folder containing
   `install-automation.ps1`. Use the same Windows account you use for Chrome.
   For Chrome under **Program Files**, run PowerShell as administrator.
   For Chrome under **LocalAppData**, use a normal PowerShell window.
3. Run this command once.

```powershell
.\install-automation.ps1
```

Automation supports x64 Windows, PowerShell 5.1 or later and standard Google
Chrome Stable installations. If both installations exist, append `-Scope Machine`
or `-Scope User`. Use the manual method for custom locations. If Windows blocks
the downloaded script, review its contents and use **Properties → Unblock** on
the trusted script if your policy allows it.

The installer downloads about 59 MB from Python.org and PyPI, checks each
[pinned SHA-256](automation-windows.lock.json) before extraction and sets up a
private Python runtime. No separate Python, Node.js or browser installation is
required. To check downloads, imports and task definitions first, run
`.\install-automation.ps1 -Action Verify`. This leaves Chrome and Task Scheduler
unchanged. For offline setup, supply `-CacheDirectory` with all nine archives
named as in the lock file.

### What runs in the background

Windows Task Scheduler runs two tasks at sign-in and every ten minutes while
you are signed in. The first check starts shortly after installation.
Chrome continues to update normally. There is no GitHub release polling or
automatic download of new patcher code.

1. **Chrome PDF Zoom - Check** runs without elevation. When the executable
   or pack changes, it checks the active version's JavaScript. If the code
   matches, it runs the installed Chrome **headless**, with a fresh temporary
   profile, a generated three-page PDF and networking disabled for the page.
   It compares images of the PDF during Ctrl + wheel zoom-in and uses zoom-out
   as a control. It never uses your open tabs, documents or desktop screenshots.
   There is no visible fallback if headless rendering is unavailable.
2. **Chrome PDF Zoom - Apply** waits for **all Chrome processes to exit**,
   including background apps. It never closes your windows. It checks the
   version and file hashes again, rebuilds the patch locally, saves a
   [per-version backup](#updates-and-backups) and replaces the file atomically.
   Only this task needs elevation for a machine-wide install. Both tasks run
   with normal rights for per-user Chrome.

The tasks use `pythonw.exe` to avoid console windows. The installation lives
under `Chrome PDF Zoom Fix` in Program Files or LocalAppData. The latest
observation is in `HKCU\Software\ChromePdfZoomFix` and the latest apply event
is in `last-apply.json` in the installation folder. No screenshots are saved.

### Check status or undo

Run the command you need from the repository folder.

| PowerShell command | Effect |
| --- | --- |
| `.\install-automation.ps1 -Action Status` | Show task results, the last observation and any apply event. |
| `.\install-automation.ps1 -Action Pause` | Stop checks and pending applications. Keep the current patch. |
| `.\install-automation.ps1 -Action Resume` | Resume at the next scheduled check. |
| `.\install-automation.ps1 -Action Restore` | Pause automation and restore the active version's backup. Quit Chrome first. |
| `.\install-automation.ps1 -Action Uninstall` | Remove the tasks and private runtime. Leave Chrome and backups unchanged. |

Use the same privileges as installation for **Restore** and **Uninstall**.
To remove everything and undo the patch, run **Restore** before **Uninstall**.
To upgrade the automation itself, uninstall it, then run the new installer.

**Reading the result.** `frozen` allows a patch for that exact build for up
to 24 hours. If Chrome stays open longer, the test runs again. `patched`
means the backup and active patch match. `smooth`, `unrecognized` and
`restored` leave the build alone. An `inconclusive` test is retried in an hour.
Headless rendering can differ from a physical touchpad or your display driver.
If Chrome changes the viewer internals, automatic testing may stop recognizing
it. Use the [benchmark](#benchmark) to investigate manually.

## Manual installation on Windows

Download or clone this repository. Open PowerShell in its directory. Use
Python 3.10+ and install the parser and compression dependencies.

```powershell
python -m pip install -r requirements.txt
python .\install_pdf_zoom.py check
```

`check` is read-only. **Compatible** means the viewer forwards zoom-in updates
unchanged and the pack can be rebuilt safely. Chrome can also fix the freeze in
native code without changing this JavaScript. If the PDF already redraws smoothly
as you zoom in, skip the workaround. You can measure the symptom with the
[optional benchmark](#benchmark).

If the freeze is present, save your work and quit Chrome completely, including
background processes. For a system installation under Program Files, open an
administrator PowerShell in the same folder and use the same Python environment.

```powershell
python .\install_pdf_zoom.py apply
```

Reopen Chrome and test pinch-in/out, Ctrl + wheel, scrolling, selection and any
forms or annotations you use. Extra redraws may increase CPU use on complex PDFs.
The separate delay at the start of scrolling is outside the scope of this fix.

To undo the change, quit Chrome and run the following command.

```powershell
python .\install_pdf_zoom.py restore
```

The installer finds the active version from `chrome.exe`. To select another
installation, append `--chrome 'C:\path\to\chrome.exe'` or
`--pak 'C:\path\to\resources.pak'` to any of the three commands. The installer
never closes the browser, requests elevation or changes Chrome's update settings.

## Updates and backups

- If you use the manual installer, repeat `check` after Chrome updates and
  run `apply` only if the freeze is still present. Automatic mode handles this
  locally. **Never copy a pack between Chrome versions.**
- The installer keeps `resources.pak.before-pdf-zoom-fix` and its
  `.manifest.json` in the same version directory as the original. It verifies
  the backup and stages the replacement in that directory for an atomic swap.
  Each backup belongs to one exact original/patch pair. The files are retained
  after restoration for repeat use.
- Repeating `apply` on a recognized installation reports `Already patched`.
  A mismatched backup, changed pack, unknown code path or ambiguous match stops
  the operation before replacement. If you installed an older manual workaround,
  use that installation's original backup to undo it first.

## Build a separate pack

For inspection, testing or another platform, provide the original pack and a
fresh destination. This command works independently of the Windows installer.

```powershell
python .\patch_pdf_zoom.py 'C:\path\to\resources.pak' .\resources.pak.patched
```

It creates a separate pack and a manifest with the input and output hashes,
resource ID, script hashes and detected phase values. The original stays intact.
This repository distributes no Chrome binaries or resource packs.

## What the patcher checks

1. Read the Chromium DataPack (v4 or v5) and require a byte-for-byte round trip.
   Inspect raw, gzip and Chromium Brotli resources, preserving their encoding.
2. Parse candidate JavaScript with Tree-sitter. Look for an unambiguous numeric
   phase enum and a viewport that exposes both zoom directions and the end phase.
   Read the numbers from the enum, including when a newer build renumbers them.
3. Identify the outgoing `viewport` object with zoom and pinch vectors. Verify
   that its phase comes straight from the viewport and that it is sent to the
   plugin directly or through an unchanged relay. Leave the start message alone.
4. Rewrite just the phase value in that object. The equivalent readable change in
   [controller.ts](patches/controller.ts.patch) is shown below.

```typescript
pinchPhase: pinchPhase === PinchPhase.UPDATE_ZOOM_IN
    ? PinchPhase.END : pinchPhase,
```

5. Parse the rewritten script again, rebuild offsets and verify the replacement,
   every unrelated payload, resource ID and alias. Reject a shared target or
   more than one candidate.

Formatting, local variable names, property order, resource IDs, compression and
unrelated pack contents may differ between builds. A redesigned controller,
unrecognized phase protocol or new pack format requires review. A successful
code match cannot establish whether the native renderer still freezes on a
particular device.

For background, see Chromium's [viewer controller](https://chromium.googlesource.com/chromium/src/+/1de57fa19722fa6d6841d4f596c394d015580656/chrome/browser/resources/pdf/controller.ts)
and [native plugin](https://chromium.googlesource.com/chromium/src/+/1de57fa19722fa6d6841d4f596c394d015580656/pdf/pdf_view_web_plugin.cc).
The native snapshot transform may miss a paint invalidation. The workaround
avoids that path during zoom-in. The precise upstream cause remains unconfirmed.

## Measurements

Longest interval without a visible page change during zoom-in, using the median
of two runs on the same Windows computer with Chrome 159.0.8154.113 and the
generated eight-page test PDF. Both tests used the same executable in a separate
Chrome copy. Only its resource pack changed.

| Gesture | Original | Patched |
| --- | ---: | ---: |
| Ctrl + wheel, about 2 s | 1,872.95 ms | 199.23 ms |
| Synthetic pinch, about 1.2 s | 1,037.48 ms | 58.64 ms |

The new patch also passed a regression run on Chrome 158.0.8127.89 (213.37 ms
and 60.08 ms). The viewer moved from resource 21360 of 5,962 in Chrome 158 to
19490 of 5,924 in Chrome 159. One script changed in each pack.

[Cross-version measurements](results/cross-version.json) contain the numeric
results. Earlier measurements on a different five-page PDF with the original
Chrome 158 workaround are in [results/](results/). These intervals come from
captured content changes. Capture adds overhead, and the synthetic pinch uses
touchscreen input. Physical touchpad latency and display FPS can differ.

## Tests

```powershell
python -m unittest discover -s tests -v
```

The JavaScript behavior test uses Node.js when available. It exercises
renumbered phases, compares emitted messages and verifies that the gesture
state stays intact. CI also checks malformed and already patched packs,
multiple matches, mixed compression and installation/rollback on temporary
files. Automation tests simulate Chrome updates, stale reports, pauses,
offscreen launch failures and a browser reopening during replacement.
The Windows packaging check builds a temporary runtime without registering
tasks. The tests use synthetic packs and mocked browser input.

## Benchmark

```powershell
python -m pip install -r requirements-benchmark.txt
python tools\benchmark.py --variants baseline --repeat 2 --assert-no-freeze
```

Run before and after applying the workaround. `baseline` uses the selected
executable and its current pack. Use `--chrome 'C:\path\to\chrome.exe'` for
a different copy or `--pdf 'C:\path\example.pdf'` for another local PDF.
The benchmark launches a separate test profile and serves the fixture on
`127.0.0.1`. Its working files stay under `work/`.

The check fails if a zoom-in capture gap exceeds 250 ms, too few changes are
observed, or a requested scroll produces no meaningful movement. CI runs
the automated patcher tests. The browser benchmark requires a graphical
desktop and runs separately.

## Contributing

This unofficial project was developed with AI-assisted source inspection and
testing. To report an incompatible build, include the Chrome version, OS,
original pack SHA-256, gesture, exact error and sanitized measurements.
Please keep private PDFs, browser profiles, cookies and personal traces out
of public reports.
