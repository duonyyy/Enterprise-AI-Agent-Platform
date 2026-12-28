# Shared parser image builder

`build_runtime.py` is the authored ELF-closure builder for Text, PDF and Office.
Its required `--app-root` accepts only `/opt/text` or `/opt/pdf`. Library discovery,
symlinks, native-extension exclusions, package inventories and license notices
are shared without changing the parser entrypoints or qualification profiles.

Each Docker build has an isolated directory context. Preparation copies the
builder into that context as ignored output; never edit the copies:

- Text preparation verifies the existing E5 assets and copies the shared builder.
- Office preparation invokes Text preparation, then copies its builder and the
  existing reviewed Office inputs.
- PDF preparation copies the shared builder directly.

From the repository root, with the existing offline E5 snapshot provisioned:

```powershell
.venv/Scripts/python.exe infra/knowledge-text/prepare_context.py --snapshot artifacts/step08c2-assets/614241f622f53c4eeff9890bdc4f31cfecc418b3
.venv/Scripts/python.exe infra/knowledge-pdf/prepare_context.py
.venv/Scripts/python.exe infra/knowledge-office/prepare_context.py --snapshot artifacts/step08c2-assets/614241f622f53c4eeff9890bdc4f31cfecc418b3
docker --context desktop-linux build -t eap-dr017-text:candidate infra/knowledge-text
docker --context desktop-linux build -t eap-dr017-pdf:candidate infra/knowledge-pdf
docker --context desktop-linux build -t eap-dr017-office:candidate infra/knowledge-office
```

For each qualification run, create three fresh evidence directories. Write the
corresponding candidate's `docker image inspect` object (the first element of
the returned array, including its full `Id`) to each directory's `image.json`.
Set `DOCKER_CONTEXT=desktop-linux` and `C2_TEXT_EVIDENCE_DIR`,
`C3_OFFICE_EVIDENCE_DIR`, `C4_PDF_EVIDENCE_DIR` to those directories, then run:

```powershell
.venv/Scripts/python.exe -m pytest tests/integration/knowledge/processing/text/test_sandbox.py tests/integration/knowledge/processing/office/test_sandbox.py tests/integration/knowledge/processing/pdf/test_native_parser.py -q
```

Compare the old and candidate `os-packages.tsv`, `installed.txt`,
`runtime-closure.json`, library bytes/symlinks and retained package/license
metadata. The existing apt update/upgrade step can introduce OS drift on a fresh
build. Explain every difference and investigate failures before qualification;
do not refresh expected outputs or pins to make tests pass.

Candidate builds and these regression suites do not authorize deployment or
promotion into a serving profile. Keep the old immutable images and profile
pins for rollback. Provisioning a new profile remains a separate release gate.
