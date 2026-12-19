"""Build-only fixed executable ELF closure, preserving truthful package evidence."""

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path("/runtime")


def copy(source):
    target = ROOT / source.relative_to("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target, follow_symlinks=True)


shutil.copytree("/opt/tesseract", ROOT / "opt/tesseract")
shutil.copytree("/opt/ocr-data", ROOT / "opt/ocr-data")
shutil.copytree("/usr/share/doc", ROOT / "usr/share/doc", symlinks=True)
shutil.copytree("/usr/share/common-licenses", ROOT / "usr/share/common-licenses")
copy(Path("/src/tesseract/LICENSE"))
for source in ("/etc/os-release", "/usr/lib/os-release", "/etc/debian_version", "/etc/ld.so.cache"):
    copy(Path(source))
(ROOT / "tmp").mkdir(mode=0o1777)
libraries = set()
for path in list((ROOT / "opt/tesseract").rglob("*")):
    if path.is_file() and path.read_bytes()[:4] == b"\x7fELF":
        result = subprocess.run(["ldd", str(path)], capture_output=True, text=True, check=False)
        if "not found" in result.stdout:
            raise RuntimeError("unresolved_native_dependency")
        libraries.update(Path(p) for p in re.findall(r"(?:=>\s*)?(/[^\s()]+)", result.stdout))
for path in sorted(libraries):
    if path.exists() and not str(path).startswith(str(ROOT)):
        copy(path.resolve())
        alias = "/usr" + str(path) if str(path).startswith(("/lib/", "/lib64/")) else str(path)
        target = ROOT / alias.lstrip("/")
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(str(path.resolve()))
for name in ("lib", "lib64"):
    (ROOT / name).symlink_to("usr/" + name)
included = []
for stanza in Path("/var/lib/dpkg/status").read_text().strip().split("\n\n"):
    package = re.search(r"^Package: (.+)$", stanza, re.MULTILINE).group(1)
    if any(
        (ROOT / p.lstrip("/")).is_file()
        for listing in Path("/var/lib/dpkg/info").glob(package + "*.list")
        for p in listing.read_text().splitlines()
        if not p.startswith("/usr/share/") and p != "/."
    ):
        included.append(stanza)
target = ROOT / "var/lib/dpkg/status"
target.parent.mkdir(parents=True)
target.write_text("\n\n".join(included) + "\n")
inventory = subprocess.check_output(
    ["dpkg-query", "-W", "-f=${Package}\t${Version}\t${Architecture}\n"]
)
(ROOT / "opt/ocr-data/build-packages.tsv").write_bytes(inventory)
records = {
    str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
    for p in ROOT.rglob("*")
    if p.is_file() and p.read_bytes()[:4] == b"\x7fELF"
}
(ROOT / "opt/ocr-data/native-closure.json").write_text(json.dumps(records, indent=2) + "\n")
