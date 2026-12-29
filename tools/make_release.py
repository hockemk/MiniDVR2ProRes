#!/usr/bin/env python3
"""
Build the distributable ZIP (what end users download) into dist/.

    python tools/make_release.py

The ZIP is flat (and install.ps1 gets the program's version number): install.bat, install.ps1, uninstall.*, mdvr2prores.py, README.txt.
Scripts get CRLF line endings; README.txt gets a UTF-8 BOM so Windows Notepad shows Japanese correctly.
"""
import re, sys, zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
src = (ROOT / "src" / "mdvr2prores.py").read_text(encoding="utf-8")
version = re.search(r'__version__\s*=\s*"([^"]+)"', src).group(1)
# Full version in the name: a short "V1.3" cannot tell 1.3.0/1.3.1/1.3.2 apart,
# which already caused confusion when several same-named ZIPs were sent.
name = f"MiniDVR2ProRes_V{version}"

files = {
    "install.bat": ROOT / "installer" / "install.bat",
    "install.ps1": ROOT / "installer" / "install.ps1",
    "uninstall.bat": ROOT / "installer" / "uninstall.bat",
    "uninstall.ps1": ROOT / "installer" / "uninstall.ps1",
    "README.txt": ROOT / "installer" / "README.txt",
    "mdvr2prores.py": ROOT / "src" / "mdvr2prores.py",
}


def prepared(arc, path):
    text = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    if arc == "install.ps1":                       # keep the installer's version in step with the program
        text = re.sub(r"\$Version = '[^']*'", f"$Version = '{version}'", text)
    if arc.endswith((".bat", ".ps1", ".txt")):
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8-sig" if arc == "README.txt" else "utf-8")


out = ROOT / "dist" / f"{name}.zip"
out.parent.mkdir(exist_ok=True)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for arc, path in files.items():
        z.writestr(f"{name}/{arc}", prepared(arc, path))
print(f"built {out}  (program version {version})")
