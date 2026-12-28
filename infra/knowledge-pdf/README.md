# PDF parse/chunk worker candidate

This image reads PDF bytes through the fixed `entry.py` stdin/stdout protocol.
It uses strict pypdf preflight and Docling's PDFium page backend. It does not
load layout models, OCR engines, conversion plugins or network resources.
`requirements.lock` fixes the Python wheels. `pdfium-source.json` separately
pins the approved non-V8/non-XFA PDFium8206 binary overlay, archive hash,
attestation and CVE fix. The installed wheel RECORD is updated for that overlay;
the original RECORD and replacement manifest remain under `/opt/pdf`.
The base image is pinned. The final scratch image contains the ELF runtime
closure, actual OS package metadata and license notices, without a shell/package
manager or unused SQL/GUI/terminal extensions. `/opt/pdf/os-packages.tsv` records
the build OS; `runtime-closure.json` records packages actually copied. A rebuild
requires new image qualification, scan and source/artifact verification.

The worker-side `PdfSandbox` accepts a trusted absolute Docker executable,
context and immutable image ID. It uses the same owned-container transport as
the existing OCR adapter. Original bytes cannot select an executable, image,
arguments, mount, network or credential. No host PDF parser fallback exists.

An uncertain Docker create ACK requires bounded label/name reconciliation;
one empty listing cannot establish absence. If cleanup remains unconfirmed,
the adapter refuses subsequent execution. Worker composition requires an absolute
trusted cleanup-journal path in a provisioned host directory. Before Docker
create, the transport persists name/owner/image; the OS lock prevents a second
worker using that journal. Restart reconciles only that exact label/name/image
before claiming more work. Cancellation drains file/native/CLI work before
releasing slots. An unresolved create after the bounded reconciliation window
stays blocked with its journal; absence alone is not converted into success.
Physical host/power-loss durability and daemon crash are not established by
interpreter kill tests. Do not delete unrelated worker journals or resources.

The result is a typed `NativePdf` observation with an independent page count,
page classifications, native text fragments and required image crops. Frames
are PDF points after CropBox/page rotation; boxes are normalized top-left.
Raster crops are 300 DPI in that same display plane, with native page and
region identities, pixel offsets, PNG byte hashes and measured dimensions.
The pinned Docling renderer internally samples at 1.5x before resizing;
qualification must account for its larger intermediate allocation as well.

Every image is conservatively required for OCR. Scan/mixed pages return
`needs_ocr`; unsupported or overlapping content returns `incomplete`. Text
mapping is available only for complete native text coverage. A clipped text
fragment omits its box because character geometry is unavailable. All-blank
coverage does not supply usable text. No synthetic page separators, header
deduplication, inferred table topology or made-up confidence is emitted.

The tested layout is single-column native text and disjoint image content.
Tables, multi-column order, vectors, forms, annotations, optional layers,
RTL/bidi and unproved transformations remain unsupported. See
`qualification-profile.json` for reviewed ceilings and explicit exclusions.

The canonical processing schema includes PDF native inventory/source locators.
The serializer creates normalized/native/manifest objects; storage replays the
original through the pinned sandbox and recounts chunks, writes immutable
objects, reads back hashes/bytes, then activates chunks/pointers under current
authority and the full lease fence. Scan/mixed/unsupported/blank outcomes persist
safe diagnostics with a native-evidence reference and cannot activate chunks.
Required OCR crops stay in that evidence; C4 never runs OCR or changes profiles.

`PdfProcessingConsumer` is injected into the existing `JobWorker`; its scoped
processing owner handles claim/recovery/heartbeat/error/retry. Generic INGEST
lease/complete/fail remain excluded. `main --mode jobs --once` and the normal
loop use the same consumer. Trusted execution-host composition supplies scoped
keys/sessions/PG/object ports, exact canonical profile, tokenizer assets, Docker
image/path/context and journal. `JobWorker.from_environment(pdf_processing=...)`
requires `KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED=true`; a missing composition
fails boot. The API has the independent default-off flag and trusted
`app.state.knowledge_pdf_processing_admission` with extensions `(".pdf",)`.
Neither request/document values nor UUIDs configure those resources.

This is **not production enabled**. The private C4 handoff records exact tested
profile/image, vulnerability DB, SBOM/license/native fix evidence and limits.
Execution-host production provisioning/deployment remain separate gates.
Upload acceptance and native observations never grant execution authority.
Legacy NULL-authority jobs remain untouched. Successful parse activation leaves
runtime queued, ingestion running, version ingesting for D; it is not done,
indexed, ready or published. A new image/config requires a new version, never
repinning retry/receipt/payload. Roll back by disabling the flag and retaining
compatible readers, immutable originals/artifacts/grants and history.

Reproduce in an authorized, isolated Docker fixture environment:

```powershell
.venv/Scripts/python.exe infra/knowledge-pdf/prepare_context.py
docker --context desktop-linux build -t eap-c4-pdf:qualification infra/knowledge-pdf
```

Preparation copies `infra/parser-runtime/build_runtime.py` into this isolated
context as ignored `build_runtime.py`. Edit the shared source and rerun preparation
before every build; do not edit the generated copy. Existing locks, base image,
PDFium overlay and qualification profile remain the build inputs.

Pin the resulting image ID in a new private evidence folder. The integration
test records original PDF bytes before dispatch and page/crop hashes afterward.
It uses no application DSN. The Vietnamese fixture uses a trusted local test
font (`C4_GOLD_FONT_FILE`, Windows Arial by default); the font is not shipped
in this image or committed. Parser code, models and fixtures must not be
downloaded or repinned during a processing job.
