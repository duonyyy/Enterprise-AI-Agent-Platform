"""Apply the approved, attested non-V8 native overlay; no fallback or latest.

Archive bytes are checked against the approved immutable source manifest. Release qualification separately verifies Sigstore signer/workflow/hash
and upstream CVE fix lineage. The lockfile still identifies the Python binding;
the source record identifies the replacement binary and retained notices.
"""

import base64
import csv
import hashlib
import json
import re
import struct
import sysconfig
import tarfile
import urllib.request
from pathlib import Path

SOURCE = Path("/opt/pdf/pdfium-source.json")
ARCHIVE = Path("/opt/pdf/pdfium-linux-x64.tgz")
source = json.loads(SOURCE.read_text())
with urllib.request.urlopen(source["archive_url"], timeout=40) as response:
    content = response.read(10 * 1048576 + 1)
assert len(content) <= 10 * 1048576
ARCHIVE.write_bytes(content)
data = ARCHIVE.read_bytes()
assert hashlib.sha256(data).hexdigest() == source["archive_sha256"]
target = Path(sysconfig.get_paths()["purelib"]) / "pypdfium2_raw"
bindings = (target / "bindings.py").read_text()
expected = set(re.findall(r"_libs\['pdfium'\]\['([^']+)'\]", bindings))
assert len(expected) == 469
with tarfile.open(ARCHIVE) as archive:
    native = archive.extractfile("lib/libpdfium.so").read()
    args = archive.extractfile("args.gn").read().decode()
    assert "pdf_enable_v8 = false" in args and "pdf_enable_xfa = false" in args
    assert archive.extractfile("VERSION").read() == b"MAJOR=161\nMINOR=0\nBUILD=8206\nPATCH=0\n"
    assert native[:6] == b"\x7fELF\x02\x01"
    offset = struct.unpack_from("<Q", native, 40)[0]
    entry_size, count = struct.unpack_from("<HH", native, 58)
    sections = [
        struct.unpack_from("<IIQQQQIIQQ", native, offset + i * entry_size) for i in range(count)
    ]
    exports = set()
    for section in sections:
        if section[1] != 11:
            continue
        strings = sections[section[6]]
        strings = native[strings[4] : strings[4] + strings[5]]
        for entry in range(section[4], section[4] + section[5], section[9]):
            name, info, _other, index, _value, _size = struct.unpack_from("<IBBHQQ", native, entry)
            if index and info >> 4 in (1, 2):
                exports.add(strings[name : strings.index(b"\0", name)].decode())
    assert expected <= exports  # Before loading or copying any native code.
    notices = target / "pdfium-8206-notices"
    notices.mkdir()
    for member in archive.getmembers():
        if member.isfile() and (
            member.name in ("LICENSE", "args.gn", "VERSION") or member.name.startswith("licenses/")
        ):
            # Copy only bounded regular license files into a safe flat namespace.
            assert member.size < 4 * 1048576
            name = member.name.replace("/", "__")
            assert re.fullmatch(r"[A-Za-z0-9_.-]+", name)
            (notices / name).write_bytes(archive.extractfile(member).read())
previous_native_sha256 = hashlib.sha256((target / "libpdfium.so").read_bytes()).hexdigest()
(target / "libpdfium.so").write_bytes(native)
(target / "version.json").write_text(
    json.dumps(
        {
            "major": 161,
            "minor": 0,
            "build": 8206,
            "patch": 0,
            "n_commits": 0,
            "hash": None,
            "origin": "bblanchon-attested-overlay",
            "flags": [],
        }
    )
)
source.update(
    lib_sha256=hashlib.sha256(native).hexdigest(),
    binding_sha256=hashlib.sha256(bindings.encode()).hexdigest(),
    required_symbols=len(expected),
    exports=len(exports),
    replaced_lib_sha256=previous_native_sha256,
)
(target / "native-source.json").write_text(json.dumps(source, indent=2))
(Path("/opt/pdf") / "native-overlay.json").write_text(json.dumps(source, indent=2))
# The original wheel hash remains the binding provenance in requirements.lock.
# RECORD must describe the installed overlay rather than the replaced bytes.
distribution = target.parent / "pypdfium2-5.15.2.dist-info"
record = distribution / "RECORD"
original_record = record.read_bytes()
(Path("/opt/pdf") / "original-pypdfium2-RECORD.csv").write_bytes(original_record)
with record.open(newline="") as stream:
    rows = {row[0]: row for row in csv.reader(stream)}
for path in target.rglob("*"):
    if path.is_file():
        content = path.read_bytes()
        checksum = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
        name = str(path.relative_to(target.parent))
        rows[name] = [name, "sha256=" + checksum, str(len(content))]
with record.open("w", newline="") as stream:
    csv.writer(stream).writerows(rows[key] for key in sorted(rows))
ARCHIVE.unlink()
