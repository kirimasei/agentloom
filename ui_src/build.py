#!/usr/bin/env python3
"""Assemble src/agentloom/hub/static/index.html from ui_src/ (template + app.js + helpers.js)."""
from pathlib import Path

here = Path(__file__).resolve().parent
html = (here / "index.template.html").read_text(encoding="utf-8")
html = html.replace("/*__APP__*/", (here / "app.js").read_text(encoding="utf-8"))
html = html.replace("/*__HELPERS__*/", (here / "helpers.js").read_text(encoding="utf-8"))
out = here.parent / "src" / "agentloom" / "hub" / "static" / "index.html"
out.write_text(html, encoding="utf-8")
print(f"wrote {out} ({len(html)} bytes)")
