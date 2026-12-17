"""Add the Run scan script to index.html if it isn't there.

The daily snapshot replaces index.html with a fresh copy of the bot's page, so this runs after every push
(.github/workflows/scan.yml). Prints whether it changed anything. Standard library only.
"""
from pathlib import Path

TAG = '<script src="scan/scan.js" defer></script>'
page = Path(__file__).resolve().parent.parent / "index.html"
html = page.read_text(encoding="utf-8")
if TAG in html:
    print("index.html already loads scan/scan.js")
elif "</body>" not in html:
    raise SystemExit("index.html has no </body>")
else:
    page.write_text(html.replace("</body>", f"{TAG}\n</body>", 1), encoding="utf-8")
    print("Added scan/scan.js to index.html")
