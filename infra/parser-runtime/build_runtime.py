"""Build-time ELF closure for the fixed parser, retaining package/license evidence.

No arbitrary PDF is opened here. Runtime has no shell/package manager and no
unused SQL, terminal or UUID native extension. Missing dependencies fail build.
"""

import argparse
import json
import re
import shutil
import subprocess
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument(
    "--app-root",
    choices=("/opt/text", "/opt/pdf"),
    required=True,
)
args = parser.parse_args()
app_root = Path(args.app_root)

ROOT = Path("/runtime")
runtime_app_root = ROOT / app_root.relative_to("/")
EXCLUDE = {
    "__pycache__",
    "test",
    "tests",
    "idlelib",
    "tkinter",
    "turtledemo",
    "ensurepip",
    "pip",
    "setuptools",
    "wheel",
    "_distutils_hack",
}


def ignored(_path, names):
    return [
        n
        for n in names
        if n in EXCLUDE
        or n.startswith(
            (
                "_tkinter.",
                "_sqlite3.",
                "readline.",
                "_curses.",
                "_curses_panel.",
                "_uuid.",
                "pip-",
                "setuptools-",
                "wheel-",
            )
        )
    ]


def copy(source):
    target = ROOT / source.relative_to("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target, follow_symlinks=True)


shutil.copytree("/usr/local/lib/python3.12", ROOT / "usr/local/lib/python3.12", ignore=ignored)
copy(Path("/usr/local/bin/python3.12"))
copy(Path("/usr/local/lib/libpython3.12.so.1.0"))
(ROOT / "usr/local/bin/python").symlink_to("python3.12")
shutil.copytree(app_root, runtime_app_root)
shutil.copytree("/usr/share/doc", ROOT / "usr/share/doc")
shutil.copytree("/usr/share/common-licenses", ROOT / "usr/share/common-licenses")
(ROOT / "tmp").mkdir(mode=0o1777)
copy(Path("/etc/os-release"))
copy(Path("/usr/lib/os-release"))
copy(Path("/etc/debian_version"))
copy(Path("/etc/ld.so.cache"))

libraries = set()
for source in list(ROOT.rglob("*")):
    if source.is_file():
        with source.open("rb") as stream:
            elf = stream.read(4) == b"\x7fELF"
        if not elf:
            continue
        result = subprocess.run(["ldd", str(source)], capture_output=True, text=True, check=False)
        if "not found" in result.stdout:
            raise RuntimeError("unresolved ELF dependency: " + str(source))
        for path in re.findall(r"(?:=>\s*)?(/[^\s()]+)", result.stdout):
            libraries.add(Path(path))

for source in sorted(libraries):
    if source.exists() and not str(source).startswith(str(ROOT)):
        # Debian usr-merge aliases must not hide a copied library from its
        # dpkg file inventory or the vulnerability scanner.
        copy(source.resolve())
        alias_path = str(source)
        if alias_path.startswith(("/lib/", "/lib64/")):
            alias_path = "/usr" + alias_path
        library_alias = ROOT / alias_path.lstrip("/")
        if not library_alias.exists():
            library_alias.parent.mkdir(parents=True, exist_ok=True)
            library_alias.symlink_to(str(source.resolve()))

for alias in ("lib", "lib64"):
    (ROOT / alias).symlink_to("usr/" + alias)

# dpkg status is filtered to actual copied OS files. Keep complete build-time
# inventory separately too; do not make the scanner blind by removing metadata.
status = Path("/var/lib/dpkg/status").read_text()
included = []
for stanza in status.strip().split("\n\n"):
    package = re.search(r"^Package: (.+)$", stanza, re.MULTILINE).group(1)
    files = list(Path("/var/lib/dpkg/info").glob(package + "*.list"))
    owned = any(
        (ROOT / file.lstrip("/")).is_file()
        for listing in files
        for file in listing.read_text().splitlines()
        if not file.startswith("/usr/share/") and file != "/."
    )
    if owned:
        included.append(stanza)
target = ROOT / "var/lib/dpkg/status"
target.parent.mkdir(parents=True)
target.write_text("\n\n".join(included) + "\n")
(runtime_app_root / "runtime-closure.json").write_text(
    json.dumps(
        {
            "libraries": sorted(map(str, libraries)),
            "os_packages": [
                re.search(r"^Package: (.+)$", s, re.MULTILINE).group(1) for s in included
            ],
            "excluded_native_extensions": [
                "_sqlite3",
                "readline",
                "_curses",
                "_curses_panel",
                "_uuid",
            ],
            "build_inventory": str(app_root / "os-packages.tsv"),
        },
        indent=2,
    )
)
