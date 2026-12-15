#!/usr/bin/env python3
"""Assemble prompteur.py (un seul fichier, rien a installer) a partir du dossier src/."""
import os

base = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(base, "src", "server_template.py"), encoding="utf-8") as f:
    out = f.read()
for name, fname in (("EDITOR_HTML", "editor.html"), ("PROMPTER_HTML", "prompter.html")):
    with open(os.path.join(base, "src", fname), encoding="utf-8") as f:
        html = f.read()
    assert "'''" not in html, fname + " ne doit pas contenir de triple apostrophe"
    assert not html.rstrip("\n").endswith("\\"), fname + " ne doit pas finir par une barre oblique inverse"
    out = out.replace("@@%s@@" % name, html)
with open(os.path.join(base, "prompteur.py"), "w", encoding="utf-8") as f:
    f.write(out)
print("prompteur.py : %d octets" % len(out.encode("utf-8")))
