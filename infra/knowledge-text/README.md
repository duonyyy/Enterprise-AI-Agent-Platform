# Fixed TXT / Markdown preparation

Only KN-C2-DELTA rev1.0 A–F + KN-C2-RSS rev1.0 R1–R3 authorize this
qualification candidate. Runtime/security qualification is separate from approval.
Flags default off; no deployment, production host credentials or legacy backfill.

Prepare exact existing E5 tokenizer assets (no weights), then build:

```powershell
.venv/Scripts/python.exe infra/knowledge-text/prepare_context.py --snapshot artifacts/step08c2-assets/614241f622f53c4eeff9890bdc4f31cfecc418b3
docker --context desktop-linux build -t eap-c2-text:qualified infra/knowledge-text
```

Generated `code/`, `assets/` and `build_runtime.py` stay ignored. The builder is
copied from `infra/parser-runtime/build_runtime.py`; edit that source and rerun
context preparation before every build. Office preparation reuses this copy.
The reviewed workspace dependency
versions/wheel hashes are in requirements.lock. Build-only Transformers 5.25.0
initializes the exact full backend, recorded with original three asset hashes,
tokenizers 0.23.3 and derived backend hash. Runtime restores that complete state;
raw tokenizer.json alone has different normalization/whitespace behavior.
No weights, inference, registry pull, HTML rendering or remote link fetch at run.

The trusted host pins the built immutable full image ID and exact canonical
ProfilePin. The parser config hash is SHA256 of qualification-profile.json;
parser ID `fixed-text-markdown`, version `1.0`. The image must be qualified before
provisioning a profile: a label, constructor or successful build cannot qualify it.
Every accepted job retains its original profile and encrypted grant.

Inject TextProcessingConsumer into `JobWorker.from_environment(text_processing=...)`
with `KNOWLEDGE_TEXT_PROCESSING_ENABLED=true`. Without the flag no text job is
consumed; with the flag but missing trusted resources startup denies. The host
owns scoped PG/Redis/object clients, preloaded key resolver, exact profile,
local Docker executable/context/image and provisioned absolute per-worker journal
path. Never pass raw keys, sessions or client-selected images/options in job data.
ProcessingStorage must use the same repository and text sandbox; activation
replays the exact original in the fixed sandbox then independently recounts
and verifies the entire artifact/chunk set before fenced SQL activation.

One parse/process, workspace concurrency2 through the existing queue owner.
Non-root, no network/mounts/secrets, read-only image, capabilities dropped,
no-new-privileges, init, PID32, CPU1/15s, RAM512MiB with no extra swap,
tmpfs16MiB noexec/nosuid/nodev, TXT wall10s/MD15s, output32MiB. The RAM correction
does not expand input limits or ensure every complex input fits the budget.
Timeout/OOM/overflow/cancellation must reap the exact owned container tree;
durable journal locks support interpreter-crash reconciliation before any claim.

Successful C activation means runtime queued / ingestion running / version
ingesting with immutable parse pointers. No done/ready, embedding, vectors,
index or Publish. Rollback disables flags and drains workers while preserving
v1/v2 readers, original/receipts/grants/artifacts/chunks/history.
