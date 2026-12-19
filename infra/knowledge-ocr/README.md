# Fixed PDF/OCR processing boundary

`Dockerfile.integrated` builds the approved Tesseract5.5.5 source and exact
tessdata_best eng/vie assets into a minimal native closure. Both fixed language
orders are independently pinned. `Dockerfile.renderer` extends the exact C4
PDFium/Docling image with the100-page OCR limit and conservative grid denial.
`qualified-resources.json` records actual candidate resource identities; its
presence is not qualification or permission to enable production.

The trusted host constructs PdfSandbox and BilingualRasterSandbox with three
separate preprovisioned absolute journal paths, then PdfOcrSandbox with the exact
canonical resource config. Compose ProcessingStorage(pdf_ocr_preparation=...) and
PdfOcrProcessingConsumer using the same scoped ProcessingRepository, current
session/key/object/tokenizer ports. Inject with
JobWorker.from_environment(pdf_ocr_processing=...). Resources are server owned;
no client/document chooses image, executable, arguments, imports or credentials.

The independent `KNOWLEDGE_PDF_OCR_PROCESSING_ENABLED` defaults off. API supplies
`app.state.knowledge_pdf_ocr_processing_admission`; worker supplies the typed
consumer. Missing resources deny startup/claim. PDF text and PDF OCR flags
together deny admission/startup as ambiguous. TXT/Markdown and Office use their
existing profiles. New OCR grants only; no NULL backlog authorization or profile
repin. Production resource provisioning/deployment is a separate host operation.

One workspace OCR lease at a time under the existing queue coordinator; one
native process per branch. Hard nonroot/read-only/no-network/no-mount/ALL-drop,
CPU1, PID32, OCR3GiB/no extra swap, temp1GiB, output32MiB. The owner has a600s
ceiling including replay/storage. Each entire render+recognize preparation has
a conservative30s envelope, which also bounds every individual page including
blocked native calls. It may reject large valid files; maximum pages/bytes are
ceilings, not performance guarantees. Watchdogs drain/reap before returning.

Supported OCR layout is qualified single-column text with nonoverlapping native
blocks/required image regions. Ruled tables, ambiguous columns/reading order,
empty required image and unknown/unsupported native content fail closed. No table
cell/header geometry is invented. Native PDF and raw TSV/probe evidence persist;
generated separators have no native locator and clipped words omit geometry.
Do not claim universal layout detection, all PDF variants or business accuracy.

Immutable artifact put/readback and independent same-profile PDF/OCR replay
precede exact fenced SQL activation. C output remains queued/running/ingesting
with parse pointers/chunks; no vectors/ready/index/Publish or model inference.
Raw scanner results and per-CVE applicability evidence must remain separate.
Rollback: flags off, stop/drain owned workers, retain compatible readers,
receipts/grants/originals/native/artifacts/chunks; no destructive migration.
