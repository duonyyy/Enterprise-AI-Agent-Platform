# Fixed DOCX/PPTX preparation

KN-C3-DELTA rev1.1 O1–O5 authorizes fixture qualification. Office admission and
worker flags default off. It does not authorize deployment or host privileges.

The native OOXML adapter reads actual local/central ZIP records, bounded raw
DEFLATE and XML nodes inside a fixed Linux image. It never extracts document
paths, loads Office applications, runs macros, fetches relationships or invokes
OCR/models. C2's exact E5 backend/assets, dependency lock and scratch ELF closure
are reused without changing the qualified TXT/MD image or core.

```powershell
.venv/Scripts/python.exe infra/knowledge-office/prepare_context.py --snapshot artifacts/step08c2-assets/614241f622f53c4eeff9890bdc4f31cfecc418b3
docker --context desktop-linux build -t eap-c3-office:candidate infra/knowledge-office
```

Generated code/assets/build copies remain ignored. Their source is the existing
reviewed C2 build plus the explicit Office source allowlist. Exact image/config
and source hashes, actual runtime identities, SBOM/notices and qualification
results must be recorded before provisioning a new trusted profile. Candidate
tags or constructors do not prove qualification. Existing jobs cannot be repinned.

`build_runtime.py` comes from `infra/parser-runtime/build_runtime.py` through Text
context preparation. Edit the shared source and rerun preparation before building;
do not edit the generated copy.

Trusted composition injects OfficeProcessingConsumer into
JobWorker.from_environment(office_processing=...) only with
KNOWLEDGE_OFFICE_PROCESSING_ENABLED=true. The API separately accepts a trusted
ProcessingAdmission for extensions (.docx,.pptx). Missing resources fail closed.
The host provisions scoped key/session/PG/object ports, fixed image/Docker context
and one absolute durable journal path per worker. No client selects these values.

Limits are pinned in qualification-profile.json. Actual containers use CPU1,
RSS1GiB/no extra swap, PID32, wall/CPU120s, tmpfs256MiB, output32MiB, no network,
no mounts/credentials, nonroot/readonly/dropALL/no-new-privileges. The shared
transport drains and reaps the exact owned process tree on cancellation/failure;
the shared state owner keeps current authority, heartbeat and full lease fencing.

DOCX body paragraph ordinals include blanks; table paragraph ordinals are local
to their native origin cell. GridSpan/vMerge preserve original origin and spans.
PPTX uses presentation order/native slide IDs, shape IDs/group paths, table grids,
notes ownership and hidden slides. Native units retain original extracted text;
NFC/LF normalized spans never claim raw-byte or rendering coordinates. LF
separators are synthetic and excluded from native-unit spans. Blank units remain
in the native coverage inventory. Tables currently bound columns to1000 and cells
to100000 (also bounded by XML/unit limits); nested Word tables are unsupported.
The shared C2 normalized-text ceiling remains5MiB UTF-8 in addition to the2M
codepoint limit. A larger original does not promise every complex input fits.

Unsupported meaningful images/charts/SmartArt, embedded/revision/field content,
Word nonbody content and unaccounted inherited PowerPoint content fail the whole
file with durable missing-unit evidence. There is no decorative-image guess or
silent fallback. Master/layout placeholder prompts are editing metadata; static
non-placeholder inherited content is rejected. This is structural/text support,
not render fidelity or a promise to handle every valid Office document.

Original replay in the same fixed sandbox plus an independent host token recount
precedes immutable native/normalized/manifest writes, verified readback and the
existing atomic SQL activation. Successful C leaves runtime queued, ingestion
running and version ingesting. No ready/index/Publish. Rollback disables Office
and drains workers while retaining original/receipts/grants/artifacts/chunks/audit.
