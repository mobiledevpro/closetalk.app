---
name: replace-app-icon
description: Replace an Android app's icon (adaptive launcher icon, themed monochrome icon, legacy mipmaps, Android 12+ splash screen icon and the Google Play store icon) with a new PNG supplied by the user. Use when the user asks to change, replace, update or swap the app icon, launcher icon or splash icon, e.g. for a seasonal (Christmas, Halloween) or rebranded icon.
metadata:
  author: Dmitriy Chernysh
  last-updated: '2026-12-23'
  keywords:
  - replace app icon
  - change launcher icon
  - update splash icon
  - new app icon
---

# Replace the app icon

Regenerates every icon asset of an Android application module from one square PNG
with `scripts/replace_icon.py`, which needs only Python 3.10+ and Pillow. The script
finds what to update by reading the project:

- **icon names:** `android:icon` / `android:roundIcon` in the module's
  `AndroidManifest.xml` (default `ic_launcher`)
- **adaptive icon dir:** whichever of `mipmap-anydpi-v26` or `mipmap-anydpi` already
  holds the icon XML
- **background color:** an existing `<color name="NAME_background">` in any `values*`
  file, updated in place, or a new `values/NAME_background.xml`
- **splash icon:** the drawable referenced by `windowSplashScreenAnimatedIcon` in any
  module's themes. Every PNG/WebP copy of it is regenerated at its current size.

Run every command from the Gradle project root. `SCRIPT` stands for the absolute path of
`scripts/replace_icon.py` inside this skill's directory.

## 1. Get the icon from the user

The skill needs a **PNG, square, at least 512x512px**. The artwork should be full-bleed:
an opaque background that fills the square, with no rounded corners and no transparent
margin. Android applies its own masks.

Look for the icon in the user's message: an attached image that shows a source path
(e.g. `[Image: source: /home/.../icon.png]`), or a file path written in the text.

- **No icon attached and no path given:** stop and reply that there is no icon to apply.
  Ask them to attach a PNG icon of at least 512x512px. Make no changes.
- **Image pasted from the clipboard without a file path:** you can see it but cannot read
  its bytes. Ask the user for the PNG's file path.
- **Several images:** ask which one to use.

## 2. Validate and scan

```bash
python3 -I SCRIPT "<icon.png>" --check
python3 -I SCRIPT "<icon.png>" --module <app-module> --scan
```

- **`--check` exits with code 2:** the file is missing, isn't a PNG, isn't square, or is
  smaller than 512px. Pass the error on to the user, ask for a corrected file, and stop.
  A transparency warning is not fatal. Tell the user about it, because transparent areas
  render black under launcher masks.
- **`--module`:** the application module, i.e. the one that applies
  `com.android.application`. The default is `app`. Find it in `settings.gradle(.kts)` and
  the module build files if unsure. Nested modules use Gradle notation, e.g.
  `:apps:mobile`.
- **`--scan`:** prints the icon names, the adaptive icon directory, the splash files and
  the splash backgrounds it found, and any warnings. Handle each warning before
  generating:
  - *manifest points at `@drawable/...`*: the generated icons are mipmaps. Offer to
    change the manifest attribute to `@mipmap/<name>`.
  - *splash icon is not a PNG/WebP*: it's a vector or XML drawable, so it's left
    untouched. Tell the user. If they want the new artwork on the splash screen too,
    delete the XML and create a transparent placeholder PNG of the same name (e.g.
    852x852 in `drawable/`), then re-run the script. It fills the placeholder in at that
    size.
  - *monochrome covers N% of the artwork*: the artwork has a light background, so the
    themed-icon silhouette would be a solid square. Raise `--mono-threshold` or use
    `--no-monochrome`.
  - *splash: none found*: the app has no Android 12 splash icon. Skip it.

## 3. Preview before writing

Write a contact sheet to the session scratchpad (or another temp dir) without touching
the project:

```bash
python3 -I SCRIPT "<icon.png>" --module <app-module> --preview "<scratchpad>/icon_preview.png" --dry-run
```

Open the preview with the Read tool and check:

- **circle / squircle mask:** nothing important (badges, hats, pencil tips, text) is
  clipped. If something is clipped, lower `--scale` (default `70` dp of the 108dp canvas;
  `66` fits a circle mask exactly). If there's too much plain padding, raise it.
- **themed (mono):** the silhouette is recognisable. It's built from the artwork's
  near-white pixels. If too much or too little shows up, tune
  `--mono-threshold LO HI` (default `185 225`, the darkest-RGB-channel range that maps to
  alpha 0..255). Lower values include more of the artwork. If no threshold gives a
  usable result, use `--no-monochrome`.
- **splash light / dark:** the icon reads well on both splash backgrounds (resolved from
  `windowSplashScreenBackground` for day and night).

If anything looks off, describe it to the user and agree on parameters first.

## 4. Generate the assets

Run the same command with the agreed flags, without `--preview` and `--dry-run`:

```bash
python3 -I SCRIPT "<icon.png>" --module <app-module> [--scale N] [--mono-threshold LO HI] \
  [--no-monochrome] [--no-splash] [--no-playstore]
```

For an icon named `NAME` in module `<m>`:

| Output | What it is |
|---|---|
| `<m>/src/main/res/mipmap-{m,h,xh,xxh,xxxh}dpi/NAME_foreground.webp` | Adaptive foreground, 108dp. The artwork is scaled to `--scale` dp and the padding is filled by extending the edge pixels. |
| `<m>/src/main/res/mipmap-*/NAME_monochrome.webp` | Android 13+ themed-icon silhouette |
| `<m>/src/main/res/mipmap-*/NAME.webp` (+ the round icon if declared) | Legacy 48dp icons (rounded square / circle) |
| `<m>/src/main/res/mipmap-anydpi[-v26]/NAME.xml` (+ round) | Adaptive icon: `@color/NAME_background` + foreground + monochrome |
| `@color/NAME_background` | Background color sampled from the artwork's edge |
| splash drawable(s), any module | Circle-cropped artwork at 60% of each file's existing canvas, transparent around |
| `<m>/src/main/NAME-playstore.png` | 512x512 Google Play icon |

Side effects the script prints as `deleted`:

- Raster files with the same name but another extension, e.g. an old `NAME.png` next to
  the new `NAME.webp`. Leaving both would cause a duplicate resource build error.
- The template drawable `drawable*/NAME_background.xml`, if nothing references it any
  more.

The script is idempotent, so running it again with another icon is safe.

## 5. Verify

Find the module's resource task (its name depends on the product flavors) and run it:

```bash
./gradlew :<app-module>:tasks --all -q | grep -oE 'process\w*DebugResources' | sort -u
./gradlew :<app-module>:process<Variant>DebugResources
git status --short
```

The resource task must succeed. It catches broken XML, duplicate resources and missing
references. If a device or emulator is connected and the user agrees, install the debug
build and check the launcher icon and the cold-start splash screen.

## 6. Report

Tell the user which files changed or were deleted, and the parameters used. Show the
preview image path, and mention any warnings you didn't resolve. Don't commit unless
asked. The Play Store listing icon is uploaded separately in the Play Console, so mention
that `NAME-playstore.png` is the file to upload there.
