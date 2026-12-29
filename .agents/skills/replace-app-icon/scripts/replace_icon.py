#!/usr/bin/env python3
"""Generate every launcher / splash / store icon asset of an Android app from one square PNG.

Requires only Pillow (with WebP support). Run from the root of the Gradle project:

    python3 -I replace_icon.py SOURCE.png --check
    python3 -I replace_icon.py SOURCE.png --scan
    python3 -I replace_icon.py SOURCE.png --preview /tmp/preview.png --dry-run
    python3 -I replace_icon.py SOURCE.png [--module app] [--scale 70]

The source is a full-bleed square icon (opaque background, no rounded corners).
Resource names come from the module's AndroidManifest.xml (android:icon / android:roundIcon,
default ic_launcher). For an icon named NAME it writes:

  res/mipmap-*/NAME_foreground.webp        adaptive foreground (108dp); artwork scaled to
                                           --scale dp, padding filled by extending edge pixels
  res/mipmap-*/NAME_monochrome.webp        themed-icon silhouette (near-white pixels)
  res/mipmap-*/NAME.webp, NAME_round.webp  legacy icons, rounded square / circle (48dp)
  res/mipmap-anydpi[-v26]/NAME*.xml        adaptive icon definitions
  @color/NAME_background                   edge color of the artwork (updated in place,
                                           or created in values/NAME_background.xml)
  splash icon                              every raster file of the drawable referenced by
                                           windowSplashScreenAnimatedIcon in any module,
                                           regenerated at its current size, circle-cropped
  src/main/NAME-playstore.png              512x512 Google Play icon

Raster siblings with another extension (e.g. NAME.png next to the new NAME.webp) are removed
to avoid duplicate resources, and an unreferenced template drawable NAME_background is deleted.

Exit codes: 0 success, 1 runtime / project error, 2 invalid source image.
"""

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:
    from PIL import Image, ImageChops, ImageDraw, features
except ImportError:
    sys.exit("Pillow is required: pip install Pillow")

MIN_SIZE = 512
DENSITIES = {"mdpi": 1.0, "hdpi": 1.5, "xhdpi": 2.0, "xxhdpi": 3.0, "xxxhdpi": 4.0}
ADAPTIVE_DP = 108  # full adaptive layer canvas
VISIBLE_DP = 72  # area launchers show after masking
LEGACY_DP = 48
SPLASH_ART_FRACTION = 0.6  # Android masks the splash icon to a circle of 2/3 of its canvas
PLAYSTORE_PX = 512
SUPERSAMPLE = 4
RASTER_EXTS = (".png", ".webp", ".jpg", ".jpeg")
SKIP_DIRS = {"build", ".gradle", ".git", ".idea", "node_modules", ".cxx"}
MONO_COVERAGE_WARN = 0.6

ADAPTIVE_XML = """<?xml version="1.0" encoding="utf-8"?>
<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">
    <background android:drawable="@color/{name}_background"/>
    <foreground android:drawable="@mipmap/{name}_foreground"/>
{mono}</adaptive-icon>
"""
MONO_LINE = '    <monochrome android:drawable="@mipmap/{name}_monochrome"/>\n'

BACKGROUND_XML = """<?xml version="1.0" encoding="utf-8"?>
<resources>
    <color name="{name}_background">{color}</color>
</resources>
"""


class SourceError(Exception):
    pass


class ProjectError(Exception):
    pass


# ---------------------------------------------------------------- image processing

def load_source(path: Path) -> Image.Image:
    if not path.is_file():
        raise SourceError(f"File not found: {path}")
    try:
        img = Image.open(path)
        img.load()
    except Exception as e:
        raise SourceError(f"Not a readable image: {path} ({e})")
    if img.format != "PNG":
        raise SourceError(f"Expected a PNG, got {img.format}")
    w, h = img.size
    if w != h:
        raise SourceError(f"Icon must be square, got {w}x{h}")
    if w < MIN_SIZE:
        raise SourceError(f"Icon must be at least {MIN_SIZE}x{MIN_SIZE}px, got {w}x{h}")
    rgba = img.convert("RGBA")
    if rgba.getextrema()[3][0] < 255:
        print("warning: source has transparent pixels; it is treated as a full-bleed "
              "icon, so transparent areas render black under launcher masks", file=sys.stderr)
    return rgba


def edge_color(img: Image.Image) -> tuple:
    """Average color of the outermost pixel ring."""
    w, h = img.size
    px = img.load()
    ring = [px[x, 0] for x in range(w)] + [px[x, h - 1] for x in range(w)]
    ring += [px[0, y] for y in range(1, h - 1)] + [px[w - 1, y] for y in range(1, h - 1)]
    return tuple(round(sum(c[i] for c in ring) / len(ring)) for i in range(3))


def extend_edges(img: Image.Image, size: int) -> Image.Image:
    """Center img on a size x size canvas, filling the padding by stretching edge pixels."""
    a = img.width
    p = (size - a) // 2
    q = size - a - p
    c = Image.new("RGBA", (size, size))
    c.paste(img, (p, p))
    if p <= 0:
        return c
    c.paste(img.crop((0, 0, 1, a)).resize((p, a)), (0, p))
    c.paste(img.crop((a - 1, 0, a, a)).resize((q, a)), (p + a, p))
    c.paste(img.crop((0, 0, a, 1)).resize((a, p)), (p, 0))
    c.paste(img.crop((0, a - 1, a, a)).resize((a, q)), (p, p + a))
    corners = [((0, 0), (0, 0, p, p)), ((a - 1, 0), (p + a, 0, size, p)),
               ((0, a - 1), (0, p + a, p, size)), ((a - 1, a - 1), (p + a, p + a, size, size))]
    for xy, box in corners:
        c.paste(img.getpixel(xy), box)
    return c


def shape_mask(size: int, shape: str, inset: float = 0.0) -> Image.Image:
    """Antialiased circle / rounded-square mask."""
    s = size * SUPERSAMPLE
    m = Image.new("L", (s, s), 0)
    d = ImageDraw.Draw(m)
    box = (inset * s, inset * s, s - 1 - inset * s, s - 1 - inset * s)
    if shape == "circle":
        d.ellipse(box, fill=255)
    else:
        d.rounded_rectangle(box, radius=(box[2] - box[0]) * 0.2, fill=255)
    return m.resize((size, size), Image.LANCZOS)


def apply_mask(img: Image.Image, mask: Image.Image) -> Image.Image:
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, mask=mask)
    return out


def silhouette(src: Image.Image, lo: int, hi: int) -> Image.Image:
    """White layer whose alpha ramps up as the darkest RGB channel goes from lo to hi."""
    r, g, b, _ = src.split()
    lut = [0 if v <= lo else 255 if v >= hi else round((v - lo) * 255 / (hi - lo)) for v in range(256)]
    alpha = ImageChops.darker(ImageChops.darker(r, g), b).point(lut)
    layer = Image.new("RGBA", src.size, (255, 255, 255, 0))
    layer.putalpha(alpha)
    return layer


class IconGenerator:
    def __init__(self, src: Image.Image, scale_dp: float, mono_lo: int, mono_hi: int):
        self.src = src.convert("RGB").convert("RGBA")  # flatten any alpha onto black
        self.scale_dp = scale_dp
        self.mono = silhouette(self.src, mono_lo, mono_hi)

    def mono_coverage(self) -> float:
        hist = self.mono.getchannel("A").histogram()
        return sum(hist[128:]) / sum(hist)

    def _art(self, layer: Image.Image, px: int) -> Image.Image:
        return layer.resize((px, px), Image.LANCZOS)

    def foreground(self, density: float) -> Image.Image:
        size = round(ADAPTIVE_DP * density)
        return extend_edges(self._art(self.src, round(self.scale_dp * density)), size)

    def monochrome(self, density: float) -> Image.Image:
        size = round(ADAPTIVE_DP * density)
        art = self._art(self.mono, round(self.scale_dp * density))
        c = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        c.paste(art, ((size - art.width) // 2,) * 2)
        return c

    def visible(self, size: int) -> Image.Image:
        """What a launcher shows (central 72dp of the foreground) at size px."""
        density = size / VISIBLE_DP * 2  # render at 2x then downscale
        fg = self.foreground(density)
        cut = (fg.width - round(VISIBLE_DP * density)) // 2
        return fg.crop((cut, cut, fg.width - cut, fg.height - cut)).resize((size, size), Image.LANCZOS)

    def legacy(self, density: float, shape: str) -> Image.Image:
        size = round(LEGACY_DP * density)
        # Material legacy icons keep a small margin around the shape
        return apply_mask(self.visible(size), shape_mask(size, shape, inset=1 / 48 if shape == "circle" else 2 / 48))

    def splash(self, canvas: int) -> Image.Image:
        art_px = round(canvas * SPLASH_ART_FRACTION)
        art = apply_mask(self._art(self.src, art_px), shape_mask(art_px, "circle"))
        c = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
        c.paste(art, ((canvas - art_px) // 2,) * 2)
        return c

    def playstore(self) -> Image.Image:
        return self._art(self.src, PLAYSTORE_PX)


# ---------------------------------------------------------------- project discovery

def walk(root: Path, pattern: str):
    for p in root.rglob(pattern):
        if not SKIP_DIRS.intersection(p.relative_to(root).parts):
            yield p


def res_dirs(root: Path) -> list:
    return sorted(p for p in walk(root, "res") if p.is_dir() and p.parent.parent.name == "src")


def values_files(res_list: list):
    for res in res_list:
        for d in sorted(res.glob("values*")):
            yield from sorted(d.glob("*.xml"))


@dataclass
class Project:
    root: Path
    module: Path
    res: Path
    manifest: Path
    icon: str = "ic_launcher"
    round_icon: str | None = None
    anydpi: Path = None
    splash_names: list = field(default_factory=list)
    splash_files: list = field(default_factory=list)
    splash_skipped: list = field(default_factory=list)
    splash_bg: tuple = ("#FFFFFF", "#121212")
    warnings: list = field(default_factory=list)


def resolve_color(value: str, res_list: list, night: bool) -> str | None:
    value = value.strip()
    if value.startswith("#"):
        return "#" + value[1:][-6:]
    m = re.fullmatch(r"@(?:android:)?color/([\w.]+)", value)
    if not m:
        return None
    found = None
    for f in values_files(res_list):
        is_night = "night" in f.parent.name
        if is_night and not night:
            continue
        cm = re.search(rf'<color\s+name="{re.escape(m.group(1))}"\s*>\s*([^<]+)<', f.read_text(errors="ignore"))
        if cm:
            found = cm.group(1)
            if is_night == night:
                break
    return resolve_color(found, res_list, night) if found else None


def discover(root: Path, module: str) -> Project:
    mod = root / module.replace(":", "/").strip("/")
    res = mod / "src" / "main" / "res"
    manifest = mod / "src" / "main" / "AndroidManifest.xml"
    if not res.is_dir() or not manifest.is_file():
        raise ProjectError(f"{mod} has no src/main/res or AndroidManifest.xml; "
                           f"run from the project root and pass --module")
    proj = Project(root=root, module=mod, res=res, manifest=manifest)

    app_tag = re.search(r"<application\b[^>]*>", manifest.read_text(errors="ignore"), re.S)
    attrs = app_tag.group(0) if app_tag else ""
    for attr in ("icon", "roundIcon"):
        m = re.search(rf'android:{attr}="@(\w+)/([\w.]+)"', attrs)
        if not m:
            continue
        if m.group(1) != "mipmap":
            proj.warnings.append(f'manifest android:{attr} points at @{m.group(1)}/{m.group(2)}; '
                                 f'change it to @mipmap/{m.group(2)} to use the generated icon')
        if attr == "icon":
            proj.icon = m.group(2)
        else:
            proj.round_icon = m.group(2)
    if proj.round_icon is None and any(res.glob(f"mipmap-*/{proj.icon}_round.*")):
        proj.round_icon = f"{proj.icon}_round"

    anydpi = [d for d in (res / "mipmap-anydpi-v26", res / "mipmap-anydpi") if (d / f"{proj.icon}.xml").exists()]
    proj.anydpi = anydpi[0] if anydpi else res / "mipmap-anydpi-v26"

    all_res = res_dirs(root)
    names, bg_values = set(), []
    for f in values_files(all_res):
        text = f.read_text(errors="ignore")
        names.update(re.findall(r'name="(?:android:)?windowSplashScreenAnimatedIcon"\s*>\s*@(?:drawable|mipmap)/([\w.]+)', text))
        bg_values += re.findall(r'name="(?:android:)?windowSplashScreenBackground"\s*>\s*([^<]+)<', text)
    proj.splash_names = sorted(names)
    for name in proj.splash_names:
        if name == f"{proj.icon}_foreground":
            continue  # already regenerated as the adaptive foreground
        rasters = [p for r in all_res for d in r.glob("*") if d.name.startswith(("drawable", "mipmap"))
                   for p in d.glob(f"{name}.*") if p.suffix.lower() in RASTER_EXTS]
        if rasters:
            proj.splash_files += sorted(rasters)
        else:
            proj.splash_skipped.append(name)
            proj.warnings.append(f"splash icon '{name}' is not a PNG/WebP (vector, XML or missing); skipped")
    if bg_values:
        proj.splash_bg = (resolve_color(bg_values[0], all_res, False) or proj.splash_bg[0],
                          resolve_color(bg_values[0], all_res, True) or proj.splash_bg[1])
    return proj


def is_referenced(root: Path, rtype: str, name: str, exclude: set) -> bool:
    pattern = re.compile(rf"(@{rtype}/{re.escape(name)}\b|R\.{rtype}\.{re.escape(name)}\b)")
    for ext in ("*.xml", "*.kt", "*.java"):
        for f in walk(root, ext):
            if f not in exclude and pattern.search(f.read_text(errors="ignore")):
                return True
    return False


# ---------------------------------------------------------------- writing

def replace_raster(path: Path, img: Image.Image, written: list, removed: list):
    """Save img at path, removing same-named rasters with another extension."""
    path.parent.mkdir(parents=True, exist_ok=True)
    for sib in path.parent.glob(path.stem + ".*"):
        if sib != path and sib.suffix.lower() in RASTER_EXTS:
            sib.unlink()
            removed.append(sib)
    if path.suffix.lower() == ".webp":
        img.save(path, "WEBP", lossless=True, quality=100, method=6)
    else:
        img.save(path, optimize=True)
    written.append(path)


def write_background_color(proj: Project, color: str, written: list):
    name = f"{proj.icon}_background"
    pattern = re.compile(rf'(<color\s+name="{re.escape(name)}"\s*>)[^<]*(<)')
    hits = []
    for f in values_files([proj.res]):
        text = f.read_text()
        if pattern.search(text):
            f.write_text(pattern.sub(rf"\g<1>{color}\g<2>", text))
            hits.append(f)
    if not hits:
        f = proj.res / "values" / f"{name}.xml"
        f.write_text(BACKGROUND_XML.format(name=proj.icon, color=color))
        hits.append(f)
    written += hits


def write_assets(gen: IconGenerator, proj: Project, monochrome: bool, playstore: bool) -> tuple:
    written, removed = [], []
    icons = [(proj.icon, "square")] + ([(proj.round_icon, "circle")] if proj.round_icon else [])
    for dname, density in DENSITIES.items():
        d = proj.res / f"mipmap-{dname}"
        replace_raster(d / f"{proj.icon}_foreground.webp", gen.foreground(density), written, removed)
        mono = d / f"{proj.icon}_monochrome.webp"
        if monochrome:
            replace_raster(mono, gen.monochrome(density), written, removed)
        elif mono.exists():
            mono.unlink()
            removed.append(mono)
        for name, shape in icons:
            replace_raster(d / f"{name}.webp", gen.legacy(density, shape), written, removed)

    proj.anydpi.mkdir(parents=True, exist_ok=True)
    xml = ADAPTIVE_XML.format(name=proj.icon, mono=MONO_LINE.format(name=proj.icon) if monochrome else "")
    for name, _ in icons:
        (proj.anydpi / f"{name}.xml").write_text(xml)
        written.append(proj.anydpi / f"{name}.xml")

    write_background_color(proj, "#{:02X}{:02X}{:02X}".format(*edge_color(gen.src)), written)

    # Template drawable superseded by @color/NAME_background
    for old in proj.res.glob(f"drawable*/{proj.icon}_background.xml"):
        if not is_referenced(proj.root, "drawable", old.stem, exclude={old}):
            old.unlink()
            removed.append(old)

    for f in proj.splash_files:
        replace_raster(f, gen.splash(Image.open(f).width), written, removed)

    if playstore:
        f = proj.module / "src" / "main" / f"{proj.icon}-playstore.png"
        gen.playstore().save(f, optimize=True)
        written.append(f)
    return written, removed


# ---------------------------------------------------------------- preview

def build_preview(gen: IconGenerator, proj: Project, monochrome: bool, out: Path):
    t, gap = 192, 16
    vis = gen.visible(t)
    tiles = [
        ("circle mask", "#FFFFFF", apply_mask(vis, shape_mask(t, "circle", inset=3 / 72))),
        ("squircle mask", "#FFFFFF", apply_mask(vis, shape_mask(t, "square"))),
    ]
    if monochrome:
        # Tinted silhouette on a tinted circle, like Pixel themed icons
        mono = gen.monochrome(t / VISIBLE_DP)
        cut = (mono.width - t) // 2
        mono = mono.crop((cut, cut, cut + t, cut + t))
        themed = Image.new("RGBA", (t, t), (0, 0, 0, 0))
        themed.paste((0x3A, 0x4A, 0x6B, 255), mask=shape_mask(t, "circle", inset=3 / 72))
        themed.paste((0xD6, 0xE3, 0xFF, 255), mask=mono.getchannel("A"))
        tiles.append(("themed (mono)", "#2B2D31", themed))
    tiles += [("legacy", "#FFFFFF", gen.legacy(t / LEGACY_DP, "square"))]
    if proj.round_icon:
        tiles += [("legacy round", "#FFFFFF", gen.legacy(t / LEGACY_DP, "circle"))]
    if proj.splash_files:
        tiles += [("splash light", proj.splash_bg[0], gen.splash(t)),
                  ("splash dark", proj.splash_bg[1], gen.splash(t))]

    sheet = Image.new("RGB", (len(tiles) * (t + gap) + gap, t + gap * 2 + 20), "#FFFFFF")
    d = ImageDraw.Draw(sheet)
    for i, (label, bg, img) in enumerate(tiles):
        x = gap + i * (t + gap)
        sheet.paste(bg, (x, gap, x + t, gap + t))
        sheet.paste(img, (x, gap), img)
        d.text((x, gap + t + 4), label, fill="#000000")
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out)


def print_scan(proj: Project, monochrome: bool):
    rel = lambda p: p.relative_to(proj.root) if p.is_relative_to(proj.root) else p
    print(f"module      {rel(proj.module)}")
    print(f"icon        @mipmap/{proj.icon}" + (f", round @mipmap/{proj.round_icon}" if proj.round_icon else ", no round icon"))
    print(f"adaptive    {rel(proj.anydpi)} (monochrome: {'yes' if monochrome else 'no'})")
    print(f"splash      " + (", ".join(str(rel(f)) for f in proj.splash_files) or "none found"))
    if proj.splash_files:
        print(f"splash bg   light {proj.splash_bg[0]}, dark {proj.splash_bg[1]}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", type=Path, help="square PNG icon, at least 512x512")
    ap.add_argument("--root", type=Path, default=Path("."), help="Gradle project root (default: cwd)")
    ap.add_argument("--module", default="app", help="application module path, e.g. app or :apps:mobile")
    ap.add_argument("--scale", type=float, default=70.0,
                    help="artwork size in dp inside the 108dp adaptive canvas (default 70; "
                         "66 fits a circle mask exactly, 88 crops the edges)")
    ap.add_argument("--mono-threshold", type=int, nargs=2, default=(185, 225), metavar=("LO", "HI"),
                    help="darkest-channel range mapped to monochrome alpha 0..255 (default 185 225)")
    ap.add_argument("--no-monochrome", action="store_true", help="omit the themed-icon layer")
    ap.add_argument("--no-playstore", action="store_true", help="do not write NAME-playstore.png")
    ap.add_argument("--no-splash", action="store_true", help="do not touch splash icons")
    ap.add_argument("--check", action="store_true", help="only validate the source image")
    ap.add_argument("--scan", action="store_true", help="only print what would be generated")
    ap.add_argument("--preview", type=Path, help="write a contact sheet of the results to this PNG")
    ap.add_argument("--dry-run", action="store_true", help="with --preview, do not touch project files")
    args = ap.parse_args()

    try:
        src = load_source(args.source)
    except SourceError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"source OK   {args.source} {src.width}x{src.height}")
    if args.check:
        return 0

    try:
        proj = discover(args.root.resolve(), args.module)
    except ProjectError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.no_splash:
        proj.splash_files = []
    monochrome = not args.no_monochrome
    gen = IconGenerator(src, args.scale, *args.mono_threshold)
    if monochrome and gen.mono_coverage() > MONO_COVERAGE_WARN:
        proj.warnings.append(f"monochrome covers {gen.mono_coverage():.0%} of the artwork (light background?); "
                             f"raise --mono-threshold or use --no-monochrome")

    print_scan(proj, monochrome)
    for w in proj.warnings:
        print(f"warning: {w}", file=sys.stderr)
    if args.scan:
        return 0

    if not features.check("webp"):
        print("error: this Pillow build has no WebP support", file=sys.stderr)
        return 1
    if not 40 <= args.scale <= ADAPTIVE_DP:
        print(f"error: --scale must be between 40 and {ADAPTIVE_DP}", file=sys.stderr)
        return 1

    if args.preview:
        build_preview(gen, proj, monochrome, args.preview)
        print(f"preview     {args.preview}")
    if args.dry_run:
        return 0
    written, removed = write_assets(gen, proj, monochrome, not args.no_playstore)
    for p in removed:
        print(f"deleted     {p.relative_to(proj.root)}")
    for p in written:
        print(f"wrote       {p.relative_to(proj.root)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
