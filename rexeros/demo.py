"""The demo site: the real dashboard with a pretend server inside the page.

The app store's "RexerOS demo" app is made of it. By hand: python3 -m rexeros.demo <folder>
The result is plain files for any web host. Nothing about this server goes into them.
"""
import hashlib
import json
import pathlib
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PARTS = ROOT / "catalog/rexeros-demo"
NODE = pathlib.Path("/usr/share/nodejs")
RULES = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'"


def swap(text, *pairs):
    for old, new, times in pairs:
        if text.count(old) != times:
            raise RuntimeError(f"The dashboard has changed: found {old!r} {text.count(old)} times, not {times}.")
        text = text.replace(old, new)
    return text


def build(out):
    out = pathlib.Path(out)
    static = out / "static"
    static.mkdir(parents=True, exist_ok=True)
    for source, name in ((NODE / "xterm/css/xterm.css", "xterm.css"), (NODE / "xterm/lib/xterm.js", "xterm.js"),
                         (NODE / "xterm-addon-fit/lib/xterm-addon-fit.js", "xterm-addon-fit.js"),
                         (pathlib.Path("/usr/share/doc/node-xterm/copyright"), "xterm-LICENSE")):
        shutil.copyfile(source, static / name)
    for name in ("style.css", "icons.svg", "logo.svg", "icons-LICENSE"):
        shutil.copyfile(ROOT / "web" / name, static / name)
    for name in ("screen.js", "demo.css"):
        shutil.copyfile(PARTS / name, static / name)

    catalog = [{"id": path.parent.name, **json.loads(path.read_text("utf-8"))}
               for path in sorted((ROOT / "catalog").glob("*/app.json")) if path.parent != PARTS]
    version = (ROOT / "VERSION").read_text().strip()
    fake = swap((PARTS / "server.js").read_text("utf-8"),
                ("[/* catalog */]", json.dumps(catalog), 1), ("/* version */", version, 1))
    app, page = ((ROOT / "web" / name).read_text("utf-8") for name in ("app.js", "index.html"))
    # Addresses change with the contents, so that no cache mixes old files with new ones.
    mark = hashlib.sha256("".join([fake, app, page]).encode())
    for path in sorted(static.iterdir()):
        mark.update(path.read_bytes())
    mark = mark.hexdigest()[:12]

    # A web host may serve the site from a folder, so no address starts with a slash.
    app = swap(app, ("/static/icons.svg${new URL(import.meta.url).search}", f"static/icons.svg?{mark}", 1),
               ('"/static/logo.svg"', '"static/logo.svg"', 2),
               ('import("/novnc/core/rfb.js")', f'import("./screen.js?{mark}")', 1))
    page = swap(page, ('"/static/logo.svg"', '"static/logo.svg"', 1),
                ('"/static/style.css">', f'"static/style.css?{mark}">\n<link rel="stylesheet" href="static/demo.css?{mark}">', 1),
                ('"/xterm/css/xterm.css"', f'"static/xterm.css?{mark}"', 1), ('"/xterm/lib/xterm.js"', f'"static/xterm.js?{mark}"', 1),
                ('"/xterm-fit/lib/xterm-addon-fit.js"', f'"static/xterm-addon-fit.js?{mark}"', 1),
                ('<script type="module" src="/static/app.js"></script>',
                 f'<script src="static/server.js?{mark}"></script>\n<script type="module" src="static/app.js?{mark}"></script>', 1),
                ("<title>RexerOS</title>", f'<meta http-equiv="Content-Security-Policy" content="{RULES}">\n<title>RexerOS demo</title>', 1),
                ('<div id="app"></div>', '<div class="demo"><span>Demo: nothing here is real<span class="more">, so click anything. Reload to start '
                 'over.</span></span><a href="https://github.com/nikolajalbrechtsen/RexerOS">Get RexerOS</a></div>\n<div id="app"></div>', 1))
    for name, text in (("static/server.js", fake), ("static/app.js", app), ("index.html", page), (".nojekyll", "")):
        (out / name).write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    build(sys.argv[1])
