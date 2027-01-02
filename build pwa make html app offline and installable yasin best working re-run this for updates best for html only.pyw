#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PWA Builder - HTML apps only (offline + installable).

HOW TO USE
----------
Double-click this script INSIDE one app folder (the folder that holds its
index.html). It creates / refreshes:

    favicon.ico, apple-touch-icon.png, icon-*.png
    manifest.json, sw.js, pwa-register.js, offline.html, version.json

...and injects the manifest / icon / service-worker tags into every HTML page
of THAT folder only.

Re-run it any time to publish updates: version.json is bumped, sw.js changes,
the browser installs the new service worker and refreshes the cache.

SAFETY GUARD
------------
If the script detects that it is sitting in a server root / a folder that
contains many apps (for example C:\\phpserver\\www), it REFUSES to run,
because that would rewrite every project and try to cache the whole server.
Run it from inside the project folder instead.

Overrides:
    --force    ignore the safety guard (only if you really mean it)
    --quiet    do not show the result dialog

You can also drop a file named ".pwa-skip" into a folder to always block it.
"""

import fnmatch
import json
import os
import re
import sys
import time
import traceback

VERSION = "3.0.1"

SOURCE_LOGO_PATH = r"C:\Users\Yasin\Downloads\Yasin Soft\logo.png"
# A wrapper (for example scripts/build-pwa.py) can point the build at the
# folder that really holds the app instead of the script's own folder.
PROJECT_DIR = os.path.abspath(
    os.environ.get("PWA_PROJECT_DIR") or os.path.dirname(os.path.abspath(__file__)))

APP_NAME = "My Web App"
SHORT_NAME = "WebApp"
APP_DESCRIPTION = "A description of the web application."
BACKGROUND_COLOR = "#ffffff"
THEME_COLOR = "#007bff"

HTML_EXTS = {".html", ".htm", ".xhtml"}

# Only real web assets are put in the offline cache. Never .php / .pyw / .sql /
# .exe / .rar etc. - caching those would either break the app or waste quota.
PRECACHE_EXTS = {
    ".html", ".htm", ".xhtml",
    ".css", ".js", ".mjs", ".json", ".webmanifest",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".bmp", ".ico",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".wav", ".ogg", ".m4a",
    ".mp4", ".webm", ".ogv",
    ".txt", ".xml", ".pdf", ".wasm",
}

SKIP_DIRS = {
    ".git", ".svn", ".hg", "node_modules", "__pycache__", ".idea", ".vscode",
    ".sass-cache", ".parcel-cache", ".next", ".nuxt", ".cache",
    "bower_components", "__MACOSX", "$RECYCLE.BIN", "System Volume Information",
    # Packaging / browser-profile leftovers: cached copies of the app, never the
    # app itself. Caching them wastes the whole offline quota.
    "android_project", "intermediates", "webcache", "release-assets", "release",
    "dist-native", "electron-build",
    # Build outputs of the app itself: they are stale copies, never assets.
    "build", "dist", "out", "target",
}

ROOT_DIR_NAMES = {
    "www", "htdocs", "public_html", "wwwroot", "webroot", "inetpub", "html", "web",
}

MAX_PRECACHE_MB = 12          # skip single files bigger than this
MAX_HTML_FILES = 400          # more than this = almost certainly a parent folder

MANIFEST_LINK_RE = re.compile(
    r'<link\b[^>]*\brel\s*=\s*["\']manifest["\'][^>]*>', re.IGNORECASE)
ICON_LINK_RE = re.compile(
    r'<link\b[^>]*\brel\s*=\s*["\'](?:shortcut\s+)?icon["\'][^>]*>', re.IGNORECASE)
APPLE_LINK_RE = re.compile(
    r'<link\b[^>]*\brel\s*=\s*["\']apple-touch-icon["\'][^>]*>', re.IGNORECASE)
THEME_META_RE = re.compile(
    r'<meta\b[^>]*\bname\s*=\s*["\']theme-color["\'][^>]*>', re.IGNORECASE)
REGISTER_SRC_RE = re.compile(
    r'<script\b[^>]*\bsrc\s*=\s*(["\'])[^"\']*pwa-register[^"\']*\1[^>]*>'
    r'\s*</script\s*>', re.IGNORECASE)
# Inline scripts that merely *mention* the service worker API must never be
# deleted: a single-file app keeps its whole logic in one <script>, and it
# usually calls navigator.serviceWorker.register() itself. Deleting it turns the
# app into an empty page. Only small, purpose-built registration snippets are
# removed, anything bigger is left alone.
INLINE_SW_MAX_CHARS = 4000
INLINE_SW_MARKER_RE = re.compile(
    r'workbox-window|navigator\s*\.\s*serviceWorker|wb\.register|messageSW',
    re.IGNORECASE)

_RAW_TEXT_TAGS = ("script", "style", "textarea", "title")
_TAG_NAME_RE = re.compile(r"<([a-zA-Z][a-zA-Z0-9:_-]*)")


def _find_open_tag_end(text, start):
    """Index just after an opening tag's '>', ignoring '>' inside attributes."""
    quote = None
    i = start
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == ">":
            return i + 1
        i += 1
    return len(text)


def _raw_regions(html):
    """List real raw-text elements and comments the way a browser sees them.

    Markup that only exists inside a JavaScript string or a comment (for
    example a printable report template) is NOT a real <script>/<head>/<body>,
    so it must never be used as an injection point.
    """
    lower = html.lower()
    regions = []
    i = 0
    n = len(html)
    while i < n:
        if lower.startswith("<!--", i):
            end = lower.find("-->", i + 4)
            end = n if end == -1 else end + 3
            regions.append({
                "tag": "comment", "start": i, "open_end": i,
                "content_start": i, "content_end": end,
                "close_start": end, "close_end": end, "closed": True,
            })
            i = end
            continue
        match = _TAG_NAME_RE.match(html, i)
        if not match:
            i += 1
            continue
        tag = match.group(1).lower()
        open_end = _find_open_tag_end(html, match.start())
        if tag in _RAW_TEXT_TAGS:
            close = re.search(r"</%s\s*>" % tag, lower[open_end:])
            if close:
                close_start = open_end + close.start()
                close_end = open_end + close.end()
            else:
                close_start = close_end = n
            regions.append({
                "tag": tag, "start": match.start(), "open_end": open_end,
                "content_start": open_end, "content_end": close_start,
                "close_start": close_start, "close_end": close_end,
                "closed": bool(close),
            })
            if not close:
                break
            i = close_end
            continue
        i = open_end
    return regions


def _mask_raw_text(html):
    """Blank out script/style/textarea/title/comment content, keeping offsets."""
    chars = list(html)
    for region in _raw_regions(html):
        start = region["start"] if region["tag"] == "comment" else region["content_start"]
        for j in range(start, region["content_end"]):
            if chars[j] not in "\r\n":
                chars[j] = " "
    return "".join(chars)


def strip_inline_sw_registration(html):
    """Remove only small inline service-worker registration snippets."""
    for region in reversed(_raw_regions(html)):
        if region["tag"] != "script" or not region["closed"]:
            continue
        opening = html[region["start"]:region["open_end"]]
        if re.search(r'\bsrc\s*=', opening, re.IGNORECASE):
            continue
        block = html[region["start"]:region["close_end"]]
        if len(block) > INLINE_SW_MAX_CHARS:
            continue
        if INLINE_SW_MARKER_RE.search(block):
            html = html[:region["start"]] + html[region["close_end"]:]
    return html


REGISTER_TAG_CLEAN_RE = re.compile(
    r'[ \t]*<script\b[^>]*\bsrc\s*=\s*(["\'])[^"\']*pwa-register[^"\']*\1[^>]*>'
    r'\s*</script\s*>[ \t]*\r?\n?', re.IGNORECASE)


def strip_all_register_tags(html):
    """Remove every builder-injected registration tag, including old copies
    that ended up inside a JS template string."""
    return REGISTER_TAG_CLEAN_RE.sub("", html)


try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # Pillow not installed / broken
    Image = ImageDraw = ImageFont = None


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _safe_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def is_gui_app():
    try:
        return (os.path.basename(sys.executable).lower().startswith("pythonw")
                or sys.stdout is None)
    except Exception:
        return False


def notify(title, message, error=False):
    """Show a Windows dialog (pythonw has no console, so this is the only feedback)."""
    try:
        import ctypes
        flags = 0x00000010 if error else 0x00000040  # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(None, str(message), str(title), flags)
    except Exception:
        pass


def fail(message, code=2):
    print(message)
    if is_gui_app():
        notify("PWA Builder - stopped", message, error=True)
    return code


def _rel_url(target_abs, html_path):
    rel = os.path.relpath(target_abs, os.path.dirname(os.path.abspath(html_path)))
    rel = rel.replace("\\", "/")
    if not rel.startswith("."):
        rel = "./" + rel
    return rel


def _hex_to_rgba(value, alpha=255):
    value = (value or "#000000").lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    try:
        return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16), alpha)
    except Exception:
        return (0, 0, 0, alpha)


# ---------------------------------------------------------------------------
# 0. Safety guard - refuse to run in the server root / parent folder
# ---------------------------------------------------------------------------
def _has_html_within(folder, max_depth=2):
    folder = os.path.abspath(folder)
    base_depth = folder.rstrip(os.sep).count(os.sep)
    try:
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs
                       if not d.startswith(".") and d.lower() not in SKIP_DIRS]
            depth = root.rstrip(os.sep).count(os.sep) - base_depth
            if depth >= max_depth:
                dirs[:] = []
            for name in files:
                if os.path.splitext(name)[1].lower() in HTML_EXTS:
                    return True
    except OSError:
        pass
    return False


def _has_builder_script(folder):
    try:
        for name in os.listdir(folder):
            low = name.lower()
            if low.endswith((".py", ".pyw")) and "pwa" in low and (
                    "build" in low or "builder" in low):
                return True
    except OSError:
        pass
    return False


BACKUP_DIR_PREFIXES = ("backup", "copy of", "copy -", "copy_", "old ", "archive",
                       "test the", "test-", "test_", "before pwa", "legacy")


def _looks_like_backup_dir(name):
    n = (name or "").strip().lower()
    return any(n.startswith(prefix) for prefix in BACKUP_DIR_PREFIXES)


def detect_server_root(project_dir):
    """Return a human readable reason if this folder must not be built, else None."""
    norm = os.path.normpath(project_dir)
    name = os.path.basename(norm).lower()
    parent = os.path.dirname(norm)

    if os.path.normpath(parent) == norm:
        return "This folder is a drive / filesystem root."

    if os.path.exists(os.path.join(norm, ".pwa-skip")):
        return ("A '.pwa-skip' marker file exists in this folder, so building "
                "is permanently disabled here.")

    children = []
    try:
        with os.scandir(norm) as it:
            for entry in it:
                try:
                    if (entry.is_dir(follow_symlinks=False)
                            and not entry.name.startswith(".")
                            and entry.name.lower() not in SKIP_DIRS):
                        children.append(entry.path)
                except OSError:
                    continue
    except OSError:
        pass

    child_apps = 0
    child_builders = 0
    for child in children:
        # "backup"/"copy of"/"old" folders usually hold stale duplicates of the
        # same app (sometimes with an old builder inside) - they must not make
        # the real app look like a collection root.
        if _looks_like_backup_dir(os.path.basename(child)):
            continue
        if _has_html_within(child, 2):
            child_apps += 1
        if _has_builder_script(child):
            child_builders += 1

    if child_builders >= 2:
        return ("%d sub-folders contain their own PWA builder script - this is a "
                "parent folder, not a single app." % child_builders)
    if name in ROOT_DIR_NAMES and child_apps >= 2:
        return ("'%s' looks like a web-server root and contains %d app folders."
                % (os.path.basename(norm), child_apps))
    if child_apps >= 8:
        return ("This folder contains %d separate app folders." % child_apps)
    if os.path.exists(os.path.join(norm, "apps_metadata.json")) and child_apps >= 3:
        return ("This folder keeps an apps_metadata.json index and contains %d app "
                "folders, so it is a collection root." % child_apps)
    return None


# ---------------------------------------------------------------------------
# 1. Logo / icons
# ---------------------------------------------------------------------------
def _make_placeholder_logo():
    """Generate a simple themed icon so the app is still installable."""
    img = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([16, 16, 496, 496], radius=96, fill=_hex_to_rgba(THEME_COLOR))
    letter = (APP_NAME or "A").strip()[:1].upper() or "A"
    font = None
    for candidate in ("arialbd.ttf", "arial.ttf", "segoeuib.ttf", "calibrib.ttf"):
        try:
            font = ImageFont.truetype(candidate, 300)
            break
        except Exception:
            font = None
    if font is None:
        font = ImageFont.load_default()
    try:
        draw.text((256, 256), letter, font=font, fill=(255, 255, 255, 255), anchor="mm")
    except Exception:
        draw.text((190, 150), letter, font=font, fill=(255, 255, 255, 255))
    return img


def load_logo():
    if Image is None:
        print("[WARN] Pillow is not installed -> icons cannot be generated.")
        print("       Install it with:  pip install pillow")
        return None
    # The app's own artwork always wins; the shared logo is only a fallback so a
    # rebuild never stamps one project's brand onto another project.
    candidates = [
        os.path.join(PROJECT_DIR, "logo.png"),
        os.path.join(PROJECT_DIR, "logo.jpg"),
        os.path.join(PROJECT_DIR, "logo.jpeg"),
        os.path.join(PROJECT_DIR, "icon.png"),
        os.path.join(PROJECT_DIR, "icon-512.png"),
        os.path.join(PROJECT_DIR, "favicon.png"),
        SOURCE_LOGO_PATH,
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            try:
                with Image.open(candidate) as img:
                    img.load()
                    print("Logo: %s" % candidate)
                    return img.convert("RGBA")
            except Exception as exc:
                print("[WARN] Could not open logo '%s': %s" % (candidate, exc))
    print("[WARN] No logo found - generating a placeholder icon.")
    return _make_placeholder_logo()


def _save_icon(logo, size, path, background=None, scale=1.0):
    canvas = Image.new("RGBA", (size, size), background or (0, 0, 0, 0))
    if logo is not None:
        copy = logo.copy()
        copy.thumbnail((max(1, int(size * scale)), max(1, int(size * scale))), Image.LANCZOS)
        x = (size - copy.width) // 2
        y = (size - copy.height) // 2
        canvas.paste(copy, (x, y), copy)
    canvas.save(path, "PNG", optimize=True)


def generate_icons(out_dir, logo):
    print("\n[1/6] Icons")
    metadata, files = [], []
    if Image is None:
        # Fall back to whatever icons already exist in the project.
        for size in (192, 512):
            name = "icon-%d.png" % size
            if os.path.exists(os.path.join(out_dir, name)):
                metadata.append({"src": name, "sizes": "%dx%d" % (size, size),
                                 "type": "image/png", "purpose": "any"})
        return metadata, files

    for size in (72, 96, 128, 144, 152, 192, 384, 512):
        name = "icon-%d.png" % size
        try:
            _save_icon(logo, size, os.path.join(out_dir, name))
            metadata.append({"src": name, "sizes": "%dx%d" % (size, size),
                             "type": "image/png", "purpose": "any"})
            files.append(name)
        except Exception as exc:
            print("[WARN] icon-%d.png failed: %s" % (size, exc))

    # Maskable icons (Android adaptive icons) need a safe-zone padded logo.
    for size in (192, 512):
        name = "icon-maskable-%d.png" % size
        try:
            _save_icon(logo, size, os.path.join(out_dir, name),
                       background=_hex_to_rgba(THEME_COLOR), scale=0.70)
            metadata.append({"src": name, "sizes": "%dx%d" % (size, size),
                             "type": "image/png", "purpose": "maskable"})
            files.append(name)
        except Exception as exc:
            print("[WARN] %s failed: %s" % (name, exc))

    try:
        _save_icon(logo, 180, os.path.join(out_dir, "apple-touch-icon.png"),
                   background=_hex_to_rgba(BACKGROUND_COLOR), scale=0.86)
        files.append("apple-touch-icon.png")
    except Exception as exc:
        print("[WARN] apple-touch-icon.png failed: %s" % exc)

    try:
        favicon = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        copy = logo.copy()
        copy.thumbnail((64, 64), Image.LANCZOS)
        favicon.paste(copy, ((64 - copy.width) // 2, (64 - copy.height) // 2), copy)
        favicon.save(os.path.join(out_dir, "favicon.ico"), format="ICO",
                     sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
        files.append("favicon.ico")
    except Exception as exc:
        print("[WARN] favicon.ico failed: %s" % exc)

    print("[OK] %d icon files ready." % len(files))
    return metadata, files


# ---------------------------------------------------------------------------
# 2. Files / offline cache list
# ---------------------------------------------------------------------------
def load_ignore_patterns(project_dir):
    """Optional '.pwaignore': one glob per line, keeps files out of the cache."""
    path = os.path.join(project_dir, ".pwaignore")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return [line.strip() for line in handle
                    if line.strip() and not line.strip().startswith("#")]
    except Exception:
        return []


def scan_project(project_dir):
    """Return (html_files, cache_urls) for real web assets only."""
    html_files, urls = [], []
    ignores = load_ignore_patterns(project_dir)
    max_bytes = MAX_PRECACHE_MB * 1024 * 1024
    skip_names = {"sw.js", "version.json", os.path.basename(__file__).lower()}
    seen = set()

    for root, dirs, files in os.walk(project_dir):
        dirs[:] = [d for d in dirs
                   if not d.startswith(".") and d.lower() not in SKIP_DIRS]
        for name in files:
            if name.startswith(".") or name.startswith("~$"):
                continue
            ext = os.path.splitext(name)[1].lower()
            full = os.path.join(root, name)
            rel = os.path.relpath(full, project_dir).replace("\\", "/")
            if ext in HTML_EXTS and rel.lower() != "offline.html":
                html_files.append(full)
            if name.lower() in skip_names or ext not in PRECACHE_EXTS:
                continue
            if any(fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(name, pattern)
                   for pattern in ignores):
                print("[SKIP] .pwaignore: %s" % rel)
                continue
            if rel in seen:
                continue
            try:
                if os.path.getsize(full) > max_bytes:
                    print("[SKIP] too big for offline cache (%d MB): %s"
                          % (os.path.getsize(full) // (1024 * 1024), rel))
                    continue
            except OSError:
                continue
            seen.add(rel)
            urls.append(rel)

    html_files.sort()
    urls.sort()
    return html_files, urls


# ---------------------------------------------------------------------------
# 3. manifest.json
# ---------------------------------------------------------------------------
def extract_title(html_path):
    try:
        content, _ = read_text_file(html_path)
        head = content[:400000]
    except Exception:
        return None
    match = re.search(r"<title[^>]*>(.*?)</title>", head, re.IGNORECASE | re.DOTALL)
    if match:
        title = re.sub(r"\s+", " ", match.group(1)).strip()
        if title:
            return title
    return None


def choose_start_file(html_files, out_dir):
    def score(path):
        rel = os.path.relpath(path, out_dir).replace("\\", "/")
        base = os.path.basename(path).lower()
        is_index = 0 if base == "index.html" else (1 if "index" in base else 2)
        return (is_index, rel.count("/"), rel.lower())

    start = sorted(html_files, key=score)[0]
    rel = os.path.relpath(start, out_dir).replace("\\", "/")
    return start, rel


def load_existing_manifest(out_dir):
    """Read manifest.json if present so a rebuild keeps the app's branding."""
    path = os.path.join(out_dir, "manifest.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def create_manifest(out_dir, html_files, icons):
    print("\n[2/6] manifest.json")
    start_file, start_url = choose_start_file(html_files, out_dir)
    title = extract_title(start_file)
    if title:
        print("Title: %s" % title)

    previous = load_existing_manifest(out_dir)
    name = previous.get("name") or title or APP_NAME
    # An existing manifest's short_name is curated by hand - never truncate it.
    short_name = previous.get("short_name") or ""
    if not short_name:
        short_name = title or SHORT_NAME
        if len(short_name) > 12:
            cut = short_name[:12]
            if " " in cut:
                cut = cut.rsplit(" ", 1)[0]
            short_name = cut.strip() or short_name[:12].strip()

    manifest = {
        "id": "./",
        "name": name,
        "short_name": short_name,
        "description": previous.get("description") or APP_DESCRIPTION,
        "start_url": "./" + start_url if not start_url.startswith(".") else start_url,
        "scope": "./",
        "display": previous.get("display") or "standalone",
        "display_override": ["standalone", "minimal-ui"],
        "orientation": previous.get("orientation") or "portrait-primary",
        "background_color": previous.get("background_color") or BACKGROUND_COLOR,
        "theme_color": previous.get("theme_color") or THEME_COLOR,
        "lang": previous.get("lang") or "en",
        "dir": "auto",
        "prefer_related_applications": False,
        "icons": icons,
    }
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False)
    print("[OK] manifest.json -> start_url: %s" % manifest["start_url"])
    return manifest


# ---------------------------------------------------------------------------
# 4. offline.html (kept if the user customised it)
# ---------------------------------------------------------------------------
def create_offline_page(out_dir, html_files):
    path = os.path.join(out_dir, "offline.html")
    marker = "Auto-generated by PWA builder"
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                if marker not in handle.read(4000):
                    print("\n[3/6] offline.html kept (custom file).")
                    return
        except Exception:
            return
    print("\n[3/6] offline.html")
    app_title = extract_title(choose_start_file(html_files, out_dir)[0]) or APP_NAME
    page = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Offline - __TITLE__</title>
<style>
  html,body{height:100%;margin:0}
  body{display:flex;align-items:center;justify-content:center;background:__BG__;
       color:#1f2937;font-family:system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif}
  .card{max-width:420px;padding:40px 28px;text-align:center}
  .badge{width:76px;height:76px;margin:0 auto 22px;border-radius:50%;
         display:flex;align-items:center;justify-content:center;
         background:__THEME__;color:#fff;font-size:34px}
  h1{margin:0 0 10px;font-size:22px}
  p{margin:0 0 24px;line-height:1.55;color:#4b5563}
  button{padding:12px 26px;border:0;border-radius:10px;background:__THEME__;
         color:#fff;font-size:15px;font-weight:600;cursor:pointer}
  button:active{transform:scale(.98)}
</style>
<!-- Auto-generated by PWA builder -->
</head>
<body>
  <div class="card">
    <div class="badge">!</div>
    <h1>You are offline</h1>
    <p>__TITLE__ needs an internet connection for this part. Pages you already
       opened are still available.</p>
    <button onclick="location.reload()">Try again</button>
  </div>
</body>
</html>
"""
    page = (page.replace("__TITLE__", app_title)
                .replace("__BG__", BACKGROUND_COLOR)
                .replace("__THEME__", THEME_COLOR))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(page)
    print("[OK] offline.html")


# ---------------------------------------------------------------------------
# 5. Service worker + registration
# ---------------------------------------------------------------------------
SW_TEMPLATE = r"""/* Auto-generated by PWA builder - do not edit manually. */
const APP_VERSION = '__VERSION__';
const PRECACHE_URLS = __PRECACHE__;
const CACHE_NAME = 'pwa-cache-' + APP_VERSION;
const OFFLINE_URL = './offline.html';

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE_NAME);
    await Promise.all(PRECACHE_URLS.map(async (url) => {
      try {
        const request = new Request(url, { cache: 'reload' });
        const response = await fetch(request);
        if (response && (response.ok || response.type === 'opaque')) {
          await cache.put(new Request(url), response);
        }
      } catch (error) {
        console.warn('[SW] Could not precache:', url, error);
      }
    }));
    const hasIndex = await cache.match(new Request('index.html'), { ignoreSearch: true })
      || await cache.match(new Request('./'), { ignoreSearch: true });
    if (!hasIndex) {
      throw new Error('Could not precache index.html');
    }
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const newCache = await caches.open(CACHE_NAME);
    const hasNewIndex = await newCache.match(new Request('index.html'), { ignoreSearch: true })
      || await newCache.match(new Request('./'), { ignoreSearch: true });
    if (hasNewIndex) {
      const keys = await caches.keys();
      await Promise.all(keys
        .filter((key) => key.startsWith('pwa-cache-') && key !== CACHE_NAME)
        .map((key) => caches.delete(key)));
    }
    await self.clients.claim();
  })());
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'SKIP_WAITING') self.skipWaiting();
});

async function offlineFallback() {
  const cache = await caches.open(CACHE_NAME);
  return (await cache.match(OFFLINE_URL)) || Response.error();
}

async function matchPage(cache, request) {
  const direct = await cache.match(request, { ignoreSearch: true });
  if (direct) return direct;
  try {
    const url = new URL(request.url);
    if (url.pathname.endsWith('/')) {
      const indexUrl = url.origin + url.pathname + 'index.html';
      return (await cache.match(indexUrl, { ignoreSearch: true })) || null;
    }
  } catch (error) {}
  return null;
}

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.endsWith('/sw.js')) return;

  if (request.mode === 'navigate') {
    event.respondWith((async () => {
      const cache = await caches.open(CACHE_NAME);
      const cached = await matchPage(cache, request);
      const refresh = fetch(request).then((response) => {
        if (response && response.ok) {
          return cache.put(request, response.clone()).catch(() => {}).then(() => response);
        }
        return response;
      }).catch(() => null);
      if (cached) {
        event.waitUntil(refresh);
        return cached;
      }
      const response = await refresh;
      if (response && response.ok) return response;
      const scopeIndex = new URL('index.html', self.registration.scope).toString();
      return (await cache.match(scopeIndex, { ignoreSearch: true }))
        || (await offlineFallback());
    })());
    return;
  }

  event.respondWith((async () => {
    const cache = await caches.open(CACHE_NAME);
    const cached = await cache.match(request, { ignoreSearch: true });
    if (cached) {
      fetch(request).then((response) => {
        if (response && response.ok) cache.put(request, response.clone());
      }).catch(() => {});
      return cached;
    }
    try {
      const response = await fetch(request);
      if (response && response.ok) cache.put(request, response.clone());
      return response;
    } catch (error) {
      return (await cache.match(OFFLINE_URL)) || Response.error();
    }
  })());
});
"""


def create_service_worker(out_dir, urls, version):
    print("\n[5/6] sw.js")
    unique = list(dict.fromkeys(urls))
    content = SW_TEMPLATE.replace("__VERSION__", str(version))
    content = content.replace("__PRECACHE__", json.dumps(unique, indent=2))
    with open(os.path.join(out_dir, "sw.js"), "w", encoding="utf-8") as handle:
        handle.write(content)
    print("[OK] sw.js (%d files precached)" % len(unique))


REGISTER_TEMPLATE = r"""/* Auto-generated by PWA builder - do not edit manually.
   Safe by design:
   - ONE service worker URL only. Registering "sw.js" and "sw.js?v=123" side by
     side makes the browser treat every page load as a brand new version, which
     installs, activates and reloads the page again: an endless reload loop.
   - no reload on the very first install (there was no controller yet).
   - reloads are throttled through sessionStorage, so a broken state can never
     spin the page forever. */
(function () {
  if (!('serviceWorker' in navigator)) return;

  var host = location.hostname;
  var isLocal = host === 'localhost' || host === '127.0.0.1' || host === '[::1]' || host === '';
  if (!isLocal && location.protocol !== 'https:') return;

  var script = document.currentScript;
  var base;
  try {
    base = script && script.src ? new URL('.', script.src) : new URL('./', location.href);
  } catch (error) {
    base = new URL('./', location.href);
  }

  var RELOAD_KEY = 'pwa-register-last-reload';
  var RELOAD_COOLDOWN_MS = 30000;
  var hadController = !!navigator.serviceWorker.controller;
  var reloading = false;

  function allowReload() {
    try {
      var last = Number(window.sessionStorage.getItem(RELOAD_KEY) || 0);
      if (last && Date.now() - last < RELOAD_COOLDOWN_MS) return false;
      window.sessionStorage.setItem(RELOAD_KEY, String(Date.now()));
    } catch (error) {}
    return true;
  }

  navigator.serviceWorker.addEventListener('controllerchange', function () {
    if (reloading || !hadController || !allowReload()) return;
    reloading = true;
    window.location.reload();
  });

  function activateWhenReady(registration) {
    if (registration.waiting && navigator.serviceWorker.controller) {
      registration.waiting.postMessage({ type: 'SKIP_WAITING' });
      return;
    }
    registration.addEventListener('updatefound', function () {
      var incoming = registration.installing;
      if (!incoming) return;
      incoming.addEventListener('statechange', function () {
        if (incoming.state === 'installed' && navigator.serviceWorker.controller) {
          incoming.postMessage({ type: 'SKIP_WAITING' });
        }
      });
    });
  }

  var swUrl = new URL('sw.js', base).toString();

  function register() {
    navigator.serviceWorker.register(swUrl, { scope: base.pathname, updateViaCache: 'none' })
      .then(function (registration) {
        activateWhenReady(registration);
        var check = function () { registration.update().catch(function () {}); };
        check();
        setInterval(check, 30 * 60 * 1000);
        document.addEventListener('visibilitychange', function () {
          if (document.visibilityState === 'visible') check();
        });
      })
      .catch(function (error) {
        console.warn('[PWA] Service worker registration failed:', error);
      });
  }

  register();
})();
"""


def create_register_file(out_dir):
    print("\n[4/6] pwa-register.js")
    with open(os.path.join(out_dir, "pwa-register.js"), "w", encoding="utf-8") as handle:
        handle.write(REGISTER_TEMPLATE)
    print("[OK] pwa-register.js")


# ---------------------------------------------------------------------------
# 6. HTML pages
# ---------------------------------------------------------------------------
def read_text_file(path):
    with open(path, "rb") as handle:
        raw = handle.read()
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "ignore"), "utf-8-sig"
    head = raw[:4096].decode("ascii", "ignore").lower()
    match = re.search(r'charset\s*=\s*["\']?([a-z0-9_\-]+)', head)
    encoding = match.group(1) if match else "utf-8"
    try:
        return raw.decode(encoding), encoding
    except Exception:
        try:
            return raw.decode("utf-8"), "utf-8"
        except Exception:
            return raw.decode("latin-1"), "latin-1"


def _insert_in_head(html, tag):
    masked = _mask_raw_text(html)
    match = re.search(r"</head\s*>", masked, re.IGNORECASE)
    if match:
        return html[:match.start()] + tag + html[match.start():]
    match = re.search(r"<head\b[^>]*>", masked, re.IGNORECASE)
    if match:
        end = _find_open_tag_end(html, match.start())
        return html[:end] + tag + html[end:]
    match = re.search(r"<html\b[^>]*>", masked, re.IGNORECASE)
    if match:
        end = _find_open_tag_end(html, match.start())
        return html[:end] + tag + html[end:]
    return tag + html


def update_html_files(out_dir, html_files, version):
    print("\n[6/6] HTML pages")
    updated_count = 0
    errors = 0
    register_path = os.path.join(out_dir, "pwa-register.js")
    manifest_path = os.path.join(out_dir, "manifest.json")
    favicon_path = os.path.join(out_dir, "favicon.ico")
    apple_path = os.path.join(out_dir, "apple-touch-icon.png")

    for html_path in html_files:
        try:
            content, encoding = read_text_file(html_path)
            if "Auto-generated by PWA builder" in content[:4000]:
                continue
            updated = content

            # Remove every previously injected registration tag first. Old
            # builds could place one inside a JS template string, where its
            # literal </script> closes the real script element and makes the
            # browser print the rest of the app's code as page text.
            updated = strip_all_register_tags(updated)

            # Drop small inline service-worker registration snippets.
            updated = strip_inline_sw_registration(updated)

            masked = _mask_raw_text(updated)
            head_tags = []
            if not MANIFEST_LINK_RE.search(masked):
                head_tags.append('<link rel="manifest" href="%s">\n'
                                 % _rel_url(manifest_path, html_path))
            if os.path.exists(favicon_path) and not ICON_LINK_RE.search(masked):
                head_tags.append('<link rel="icon" type="image/x-icon" href="%s">\n'
                                 % _rel_url(favicon_path, html_path))
            if os.path.exists(apple_path) and not APPLE_LINK_RE.search(masked):
                head_tags.append('<link rel="apple-touch-icon" href="%s">\n'
                                 % _rel_url(apple_path, html_path))
            if not THEME_META_RE.search(masked):
                head_tags.append('<meta name="theme-color" content="%s">\n'
                                 % THEME_COLOR)
            if head_tags:
                updated = _insert_in_head(updated, "".join(head_tags))

            # Add exactly one registration tag before the REAL </body>. A
            # </body> that only exists inside a JS template is ignored.
            register_tag = '<script src="%s" defer></script>' % _rel_url(
                register_path, html_path)
            masked = _mask_raw_text(updated)
            body_end = re.search(r"</body\s*>", masked, re.IGNORECASE)
            if body_end:
                updated = (updated[:body_end.start()] + register_tag + "\n"
                           + updated[body_end.start():])
            else:
                updated += ("" if not updated or updated.endswith("\n") else "\n")
                updated += register_tag + "\n"

            if updated != content:
                with open(html_path, "w", encoding=encoding, newline="") as handle:
                    handle.write(updated)
                print("  - Updated %s" % os.path.relpath(html_path, out_dir))
                updated_count += 1
        except Exception as exc:
            errors += 1
            print("  [WARN] Could not update %s: %s"
                  % (os.path.basename(html_path), exc))

    with open(os.path.join(out_dir, "version.json"), "w", encoding="utf-8") as handle:
        json.dump({"version": version,
                   "built_at": time.strftime("%Y-%m-%d %H:%M:%S")}, handle, indent=2)

    print("[OK] %d page(s) updated, %d unchanged, %d error(s)."
          % (updated_count, len(html_files) - updated_count - errors, errors))
    return updated_count, errors


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main(argv):
    _safe_stdout()
    force = "--force" in argv or "/force" in argv
    quiet = "--quiet" in argv or "/quiet" in argv
    gui = is_gui_app()

    print("=" * 64)
    print(" PWA Builder v%s - offline + installable (HTML only)" % VERSION)
    print(" Folder: %s" % PROJECT_DIR)
    print("=" * 64)

    reason = detect_server_root(PROJECT_DIR)
    if reason:
        if not force:
            message = (
                "PWA Builder refused to run in this folder.\n\n"
                "%s\n\n"
                "Nothing was changed.\n\n"
                "Open the project folder you want to build (the one that "
                "contains the app's index.html) and run the script there.\n\n"
                "If you really want to build this folder anyway, run:\n"
                "    \"%s\" --force"
                % (reason, os.path.basename(__file__))
            )
            return fail(message)
        print("[WARN] Safety guard overridden with --force.")
        print("[WARN] %s" % reason)

    html_files, urls = scan_project(PROJECT_DIR)

    if not html_files:
        return fail(
            "No HTML files were found in:\n%s\n\n"
            "Run this script inside the app folder that contains index.html."
            % PROJECT_DIR)

    if len(html_files) > MAX_HTML_FILES and not force:
        return fail(
            "This folder contains %d HTML files.\n\n"
            "That looks like a parent / server folder, not a single app. "
            "Nothing was changed.\n\n"
            "Run the script inside the project folder instead, or use --force."
            % len(html_files))

    version = int(time.time())
    logo = load_logo()
    icon_metadata, icon_files = generate_icons(PROJECT_DIR, logo)
    create_manifest(PROJECT_DIR, html_files, icon_metadata)
    create_offline_page(PROJECT_DIR, html_files)
    create_register_file(PROJECT_DIR)

    # Everything that must be available offline.
    extra = ["manifest.json", "pwa-register.js", "offline.html"] + icon_files
    urls = list(dict.fromkeys(urls + extra))
    create_service_worker(PROJECT_DIR, urls, version)
    updated_count, errors = update_html_files(PROJECT_DIR, html_files, version)

    summary = (
        "PWA build complete (v%s)\n\n"
        "Folder:\n%s\n\n"
        "HTML pages: %d\n"
        "Files cached offline: %d\n"
        "Version: %d\n\n"
        "Re-run this script after changing the app to publish an update."
        % (VERSION, PROJECT_DIR, len(html_files), len(urls), version))

    print("\n" + "=" * 64)
    print(summary)
    print("=" * 64)
    if gui and not quiet:
        notify("PWA Builder - done", summary)
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except Exception:
        details = traceback.format_exc()
        print(details)
        if is_gui_app():
            notify("PWA Builder - error", details[-1500:], error=True)
        sys.exit(1)
