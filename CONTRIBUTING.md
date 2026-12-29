# Contributing

## Local bootstrap

Read [AGENTS.md](./AGENTS.md), [coding rules](./AGENT_CODING_RULES.md) and the [architecture overview](./ARCHITECTURE.md) before editing. These public guides work without the private documentation directory.

1. Cài Python 3.12+, `uv 0.11.26`, Node.js 22, pnpm 10.18.3 và Docker Desktop.
2. Copy `.env.example` thành `.env`; thay tất cả giá trị `replace-with-*` bằng secret development riêng. Không commit file này.
3. Cài dependency đúng lockfile:

```powershell
uv sync --all-packages --locked --group dev
pnpm install --frozen-lockfile
```

4. Kiểm tra trước khi gửi PR:

```powershell
uv run python -B -m compileall -q apps libs tests
uv run python scripts/run_quick_tests.py
uv run python -B scripts/validate_database_schema.py
pnpm --filter studio-web build
```

Trên PowerShell, nếu đã có môi trường `.venv`, chạy
`.\.venv\Scripts\python.exe scripts/run_quick_tests.py`. Runner dùng cấu hình
test riêng cho Model Gateway và tắt các cờ model live. Có thể thêm `-k ten_test`
để kiểm tra một nhóm hẹp.

5. Trên Windows, chạy `./scripts/local-start.ps1` sau khi Docker Desktop hoạt động. Script tạo bootstrap từ canonical migrations và chạy upgrade trước các ứng dụng. Worker là profile riêng; chỉ bật khi có `WORKER_TENANT_ID` và `WORKER_WORKSPACE_ID` hợp lệ.

Trên máy khác, tạo bootstrap trước lệnh Compose:

```sh
uv run python -B scripts/run_migrations.py --write-bootstrap artifacts/evidence/local-bootstrap/01-migrations.sql
docker compose -f infra/compose/docker-compose.dev.yml up --build
```

Bootstrap chỉ áp dụng khi volume PostgreSQL còn mới. Với volume đã có history,
đặt `MIGRATION_DATABASE_URL` bằng migration identity qua environment và chạy
`uv run python -B scripts/run_migrations.py` trước khi khởi động ứng dụng mới.
Database cũ có domain tables nhưng thiếu history sẽ bị từ chối để chờ đối chiếu
và tiếp nhận lịch sử được review; không tự đánh dấu đã apply, chạy lại baseline
hoặc xóa volume. Không dùng app role để chạy migrations.

Integration tests dùng Docker fixtures riêng, không dùng DSN của ứng dụng.
Chọn test theo nghiệp vụ, ví dụ `tests/contract/model_gateway/`,
`tests/integration/runtime/checkpoints/` hoặc
`tests/integration/knowledge/processing/pdf/`. Các bộ trong `apps/*/tests/`
cũng được chia theo nghiệp vụ của từng ứng dụng. Integration cho phục hồi sau
sự cố nằm cùng nghiệp vụ, ví dụ `tests/integration/runtime/recovery/`.

Khi thêm integration test, đăng ký đường dẫn tương đối với `tests/integration/`
trong `scripts/select_ci_tests.py`, gồm cả thư mục con. Các runner nghiệm thu
thủ công nằm trong `scripts/acceptance/`. Browser driver được integration test
gọi bằng subprocess vẫn nằm trong `tests/e2e/`.

Trước `uv run pytest tests/integration/`, build image S3 cho dev/CI bằng lệnh sau.

```sh
docker build -t enterprise-agent-platform-minio:silo-20261226 infra/minio
```

Compose cũng build image này cho `minio` và dùng cùng image cho `minio-init`.
Dockerfile ghim digest của SILO Server và mc theo [bản phát hành PGSTY 20261226](https://silo.pgsty.com/compatibility/versions/).
Image này phục vụ dev/CI. Nghiệm thu production và chính sách bảo trì storage
thuộc đợt review phát hành riêng.

The static database validator recognizes baseline declarations after masking SQL
comments and quoted spans. It pins the reviewed `0002` program by a lexical
fingerprint; it does not execute or semantically validate PL/pgSQL. The current
authored `0002` leaves `iam.workspaces` without its policy; forward migration
`0003` restores it without editing published `0001`/`0002`.
Static PASS does not close PostgreSQL/RLS, privileges, restore or upgrade gates.
Reviewed forward migrations require an explicit update to the static migration
inventory and relevant tests; do not edit applied migrations or refresh a
fingerprint merely to suppress a failure.

## Gemini local đã provision

Với workspace Gemini local đã được tạo trên máy này, bật Docker Desktop rồi chạy:

```powershell
.\scripts\local-gemini.ps1
# Xem trạng thái hoặc tắt riêng stack này:
.\scripts\local-gemini.ps1 status
.\scripts\local-gemini.ps1 stop
```

Mở URL script in ra bằng `127.0.0.1`; đăng nhập `local-owner`, mật khẩu trong
`artifacts/local-gemini/LOGIN.txt`. API key Gemini ở `.env` (`MODEL_LIVE_API_KEY`),
chỉ được chuyển cho worker qua secret scope phía server. Không gửi key lên UI.
Stack này dùng volume riêng; không tiếp nhận hoặc xóa database local cũ.
Khởi động lại giữ nguyên dữ liệu và số tiền đã dùng, không gọi thử model.

Đợt local đã duyệt tổng ngân sách ứng dụng 0,10 USD, tối đa 2.048 token đầu ra
mỗi câu hỏi, không tự retry generation. Đây là giới hạn theo token/biểu giá,
không phải khóa hóa đơn Google chính xác. Script local dùng policy
`gemini_count_tokens_estimate` trong development. Khi dùng lại file cũ, thêm
`"token_policy": "gemini_count_tokens_estimate"` cho route thử nghiệm text.

## Cấu hình Model Gateway

Bắt đầu với [file mẫu](examples/model-gateway.routes.json). Các route mẫu
đang tắt, giá và giới hạn chỉ minh họa. Thay UUID, provider và modelId theo
`catalog.model_configs` đang active, dùng đúng snapshot của Agent đã publish.
Đặt endpoint gốc của Chat Completions, capabilities, giới hạn và giá USD/token
đã kiểm tra trong `profile`. Đặt `MODEL_GATEWAY_CONFIG_PATH` cho tiến trình host.
Overlay Docker dùng `MODEL_GATEWAY_CONFIG_FILE` và `MODEL_GATEWAY_SECRETS_FILE`.
Cấp biến môi trường scoped theo mẫu trong `.env.example` cho tiến trình thực thi.
Hậu tố là `secret_ref` trong catalog, viết hoa và thay dấu gạch ngang bằng gạch dưới.
Không đặt API key vào JSON. Worker cần cùng cấu hình khi chạy ở tiến trình riêng.

- `utf8_bound` cần `utf8_bound_verified: true` sau khi kiểm chứng giới hạn byte,
  template và framing cho mọi capability bật. Cờ cũ vẫn chọn policy này.
- `tokenizer_bound` dùng extra Python `r1c` và object `tokenizer` gồm `path`
  tới tokenizer.json, `sha256`, `framing_tokens` và `bound_verified: true`.
  Chỉ xác nhận khi đã kiểm chứng cận trên của envelope chuẩn, kể cả tool và
  schema, so với template thực. Hash chỉ kiểm tra file. Đổi counter cần UUID mới.
- `gemini_count_tokens_estimate` dùng cùng host và khóa cho endpoint native
  cạnh đường dẫn kết thúc bằng /openai. Chỉ dùng text trong development/test.
  Không dùng ước lượng này để nén Knowledge hay giữ ngân sách production.
- `billing_policy` mặc định là `total_tokens`, tính cả reasoning. Chỉ chọn
  `completion_tokens` nếu provider đã xác nhận trường này bao gồm toàn bộ
  output tính phí. Khi có total, gateway luôn kiểm tra và dùng total trừ prompt.
  `output_parameter` chọn `max_tokens` hoặc `max_completion_tokens`.
- `RUN_CONTEXT_ENABLED` mặc định bật cho text. `RUN_KNOWLEDGE_COMPACTION_ENABLED`
  mặc định tắt. Khi bật R2 cần Knowledge, storage và khóa scoped riêng
  `MODEL_GATEWAY_SECRET_AGENT_RUNTIME_<TENANT>_<WORKSPACE>_RUNTIME_COMPACTION_V1`.
  Khi tắt kích hoạt mới vẫn giữ route và khóa để đọc artifact cũ.
- vLLM, Ollama và LiteLLM dùng adapter `openai-chat`. Production yêu cầu HTTPS
  qua địa chỉ public được phép. Loopback chỉ dùng khi bật
  `MODEL_GATEWAY_ALLOW_LOCAL_ENDPOINTS` trong development/test.

## CI cho PR và nghiệm thu đầy đủ

Không chạy toàn bộ bộ nghiệm thu sau mỗi lần push. Hai workflow có mục đích riêng:

| Khi chạy | Kiểm tra |
| --- | --- |
| Mỗi PR vào `main`/`master`, và push vào `main`/`master`/`release/**` | Compile Python, kiểm tra schema, contracts, security và unit test của các ứng dụng |
| Thay database, auth, Agent, model, run, Knowledge hoặc worker | Chạy thêm integration test thuộc phạm vi ảnh hưởng, với PostgreSQL/Redis/MinIO thật |
| Thay frontend hoặc cấu hình Docker/dependency tương ứng | Test/build Studio hoặc kiểm tra/build Docker images |
| Trước khi khép bước lớn hoặc phát hành | Maintainer chạy **Full Acceptance** thủ công cho đúng commit |

`.github/workflows/ci-python.yml` giữ tên check **Contract & Unit Test Suite**.
Check này phải đạt cả bộ nhanh và integration đã chọn. Lỗi chọn test hoặc lỗi
static check khiến check này thất bại; không biến lỗi Git diff thành "không có test".
Không dùng `continue-on-error` để cho phép merge khi test được chọn đang lỗi.
CI chạy thêm Ruff và mypy cho các dòng Python được thêm hoặc sửa. Kiểm tra kiểu
áp dụng cho source của ba ứng dụng Python và thư viện dùng chung. Job bảo mật
kiểm tra secret trong snapshot Git và lỗ hổng mức HIGH/CRITICAL trong lockfile.
Khi có thay đổi liên quan đến Docker, **Docker Deployment Spec Gate** xác minh
image S3 dùng chung, kiểm tra cấu hình Compose và build ba image Python.
Chỉ **Full Acceptance** chạy Trivy quét cả bốn image sau khi build. Phát hiện
HIGH/CRITICAL còn hiệu lực sẽ chặn nghiệm thu và phát hành.

Để tạo GitHub Release, chạy **Full Acceptance** từ `main` hoặc `master` với
`commit_sha` bằng SHA của nhánh tại thời điểm chạy và `release_tag` dạng
`v1.2.3`. Workflow chỉ tạo tag và release sau khi nghiệm thu cùng các bước quét
đạt. Để chạy nghiệm thu đơn thuần, bỏ trống `release_tag`. Kết quả cần đọc cùng
danh sách pytest skip trong artifact của SHA tương ứng.

Các build không bị ảnh hưởng được phép `SKIPPED`. Giữ yêu cầu review và checks
của repository; thay đổi workflow không tự thay branch protection trên GitHub.

`scripts/select_ci_tests.py` dùng merge-base của PR; với push, so sánh commit
trước/sau. Checkout đầy đủ lịch sử để tính diff. Rename được xét như xóa đường
dẫn cũ và thêm đường dẫn mới, nên không bỏ sót mã bị chuyển khỏi một phân hệ.

| Phạm vi thay đổi | Integration PR |
| --- | --- |
| Agent | Agent CRUD/publish/quyền và worker |
| Model Gateway | Budget/model, Agent và worker |
| Identity hoặc Workspace | Auth và các consumer của quyền trong Agent/model/run/Knowledge/worker |
| Runtime LLM / Knowledge | Model/worker hoặc Knowledge/model/worker tương ứng |
| Worker | Worker, run, Knowledge; gửi lời mời còn kiểm tra auth |
| Migration, thư viện dùng chung, contracts, dependency Python, fixture dùng chung, CI hoặc đường dẫn chưa nhận diện | Toàn bộ nhóm integration PR |
| Chỉ tài liệu hướng dẫn | Bộ nhanh; không khởi động integration hoặc build không liên quan |

Danh mục hiện tại phân loại rõ 32 module integration cho PR và 41 module nghiệm
thu thủ công. Các bộ parser/OCR, E5 thật, browser E2E và những bộ nghiệm thu
chuyên biệt về phục hồi/crash/mất ACK được đánh dấu `MANUAL_TESTS` không tự chạy
trong PR, kể cả khi mở rộng phạm vi PR. Module PR vẫn có thể giữ các ca restart,
rollback, backup/restore hoặc outage cơ bản để kiểm tra tính bền vững và fail
closed trong phạm vi bị sửa. **Không xóa test**: workflow đầy đủ vẫn chạy toàn bộ
`tests/integration/` cùng các bộ khác.
Thêm/xóa integration module phải cập nhật `PR_SUITES` hoặc `MANUAL_TESTS` và
test phân loại; module chưa được phân loại sẽ làm CI lỗi thay vì bị bỏ qua.

Xem artifact **ci-selection** hoặc phần **PR test selection** trong Summary để
biết những gì đã được chọn. `full_required: true` là yêu cầu nghiệm thu trước
khi khép bước lớn/phát hành, không phải bằng chứng rằng nghiệm thu đã chạy.
CI PR xanh không thay thế kết quả **Full Acceptance**.

### Chạy Full Acceptance trên GitHub

1. Push commit cần nghiệm thu, lấy SHA đầy đủ bằng `git rev-parse HEAD`.
2. Vào repository → **Actions** → **Full Acceptance** → **Run workflow**.
3. Chọn nhánh chứa phiên bản workflow được review; nhập SHA 40 ký tự vào
   **commit_sha**. Không nhập tên nhánh hoặc SHA viết tắt.
4. Xem kết quả job và tải artifact **full-test-results-<SHA>**. Đối chiếu
   `revision.json` (`tested_sha`) với SHA cần nghiệm thu; xem cả failures/errors
   và skipped trong JUnit `ci-tests.xml`.
5. Khi có commit mới sau nghiệm thu, chạy lại cho SHA mới trước khi khép bước.

Nút **Run workflow** chỉ xuất hiện sau khi `ci-full.yml` có trên default branch.
Trong lần đưa workflow mới vào repository, dùng kết quả kiểm thử local và CI PR
để review thay đổi workflow; sau merge mới chạy nghiệm thu thủ công cho commit
đã tích hợp. Không ghi nhận một lần chưa chạy là `PASS`.

Workflow checkout đúng SHA yêu cầu và từ chối nếu HEAD khác SHA đó. Run name,
Summary và artifact ghi SHA thực sự được test. GitHub có thể hiển thị revision
của nhánh chứa workflow khác revision được checkout; dùng `tested_sha`, không
suy từ biểu tượng xanh trên một commit khác. Workflow này không tự tạo status
check trên commit đầu vào, không tự merge hoặc phát hành.

Full Acceptance phục hồi các parser/OCR image và dữ liệu tổng hợp theo hash đã
ghim, chạy toàn bộ Python tests, test/build Studio và build các image ứng dụng.
Live LLM có chi phí, browser E2E và E5 thật vẫn cần môi trường/tài nguyên riêng;
nếu chúng `SKIPPED`, ghi `NOT_RUN` cho các khả năng đó. Tên workflow "Full" không
đồng nghĩa mọi cổng production đã được chứng minh. Không thêm secret production
vào workflow kiểm thử để ép các ca này chạy.

Kiểm tra bộ chọn test trước khi sửa mapping:

```powershell
uv run --all-packages --extra text-processing pytest tests/contract/platform/test_ci_test_selection.py -q
```

## Knowledge index và Publish (08-D)

Các flag mới mặc định tắt: `KNOWLEDGE_INDEX_PROCESSING_ENABLED` cho worker và
`KNOWLEDGE_PUBLICATION_ENABLED` cho Control API. `KNOWLEDGE_QDRANT_URL`/API key
là cấu hình phía server; client không được chọn endpoint/collection/model.
Control API cần cấu hình này để xác minh index trước Publish. E5 dùng snapshot
được provision offline theo revision đã ghim; `MODEL_GATEWAY_CONFIG_PATH` cần
route E5 có model config active và pricing local zero được khai báo rõ.

Entry point `python -m jobs_worker.main` ráp consumer và quản lý tài nguyên trên
cùng event loop. Mỗi process nhận đúng một tenant/workspace/profile; các worker
khác có thể xử lý profile khác. Không tự tạo model config, budget, bucket,
collection, profile hoặc grant cho backlog.

Chuẩn bị trên execution host đã được phê duyệt:

1. Dùng các dependency đã ghim: `uv sync --locked --package jobs-worker --extra text-processing --extra indexing`.
2. Copy `apps/jobs-worker/knowledge-worker.example.json` ra thư mục cấu hình riêng,
   thay các placeholder. Schema cấu hình: `contracts/jsonschema/knowledge-worker.v1.schema.json`.
   `KNOWLEDGE_WORKER_CONFIG_PATH` phải là đường dẫn tuyệt đối.
   `profile_path` trỏ tới đúng JSON canonical ProfilePin đã qualify; `profile_sha256`
   khớp byte chính xác. Không tạo profile mới chỉ để worker khởi động.
3. `grant_key_env` ánh xạ các key ID đang dùng bởi admission sang tên biến
   `KNOWLEDGE_INGEST_KEY_*`. Host cấp khóa base64 32 bytes, scope riêng cho
   knowledge-processing / tenant / workspace / knowledge_parse_chunk; không dùng
   khóa session/run/model và không ghi key vào JSON/Git. Giữ key ID cũ khi cần
   recovery; worker không tự rotate hoặc cấp lại grant đã hết hạn.
4. Cấu hình `WORKER_TENANT_ID`, `WORKER_WORKSPACE_ID`, `DATABASE_URL` bằng application
   role có RLS, `REDIS_URL`, S3, `MODEL_GATEWAY_CONFIG_PATH`, snapshot E5 offline,
   Qdrant URL/API key. Model config local E5 phải active và workspace có budget.
   Collection đúng 384d Cosine phải được provision trước; startup chỉ đọc kiểm tra.
5. Chỉ bật flag parse khớp profile: `KNOWLEDGE_TEXT_PROCESSING_ENABLED`,
   `KNOWLEDGE_OFFICE_PROCESSING_ENABLED`, `KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED`
   hoặc `KNOWLEDGE_PDF_OCR_PROCESSING_ENABLED`. Để chỉ xử lý output 08-C đã có,
   tắt cả bốn flag parse. Bật `KNOWLEDGE_INDEX_PROCESSING_ENABLED` để nối index.
6. Với parse: host cung cấp Docker executable tuyệt đối, context đã duyệt và
   thư mục journal bền vững riêng cho từng process. Không dùng journal của worker
   khác. OCR thêm `ocr_config_path` tới compound config đã qualify, đúng cả ba
   image digest; code giữ nguyên image/asset/sandbox checks. Thiếu parser image
   không tải ngầm hoặc đổi backend.

Nạp biến development từ file đã ignore và chạy một lượt xử lý thực:

```powershell
uv run --no-sync --env-file .env python -m jobs_worker.main --mode jobs --once
```

Bỏ `--once` để chạy liên tục. Giữ flags tắt cho đến khi host được provision;
startup sai cấu hình sẽ báo lỗi. `--once` chỉ xử lý job đến hạn, không chờ retry
đến hạn trong tương lai. API admission vẫn phải được host cấu hình profile/key
đúng như thiết kế 08-C; worker không tự bật admission hoặc thay quyền upload.

Image worker cơ bản giữ mặc định nhẹ. Khi cần E5/parser Python dependencies,
build với `--build-arg KNOWLEDGE_PROCESSING=true`; extra `indexing` dùng lại
`agent-runtime[retrieval]` đã ghim, không thêm model/provider mới. Runtime cần
mount snapshot/config/journal theo execution-host policy; image không chứa key,
model weights hoặc tự cấp quyền Docker socket. Worker parse cần host Docker
executable phù hợp; không đưa daemon credentials vào parser sandbox.

`JobWorker.from_environment(index_processing=...)` vẫn hỗ trợ host injection có
chủ đích; main mặc định đã dùng composition thật. Fixture mẫu nằm ở
`tests/integration/knowledge/indexing/test_index_publication.py`, có ca chạy subprocess
bằng chính entrypoint trên, không dùng factory thay thế.

Các endpoint mới dưới `/v1/workspaces/{workspace_id}/knowledge`:

- `GET /document-versions/{version_id}/preview?offset=0&limit=20`: cần read + manage,
  trả ETag revision của document và các chunk/locator giới hạn trong response.
- `POST /document-versions/{version_id}/publish`: body `{}`, header `If-Match` lấy
  từ ETag; cần read + manage. Kiểm lại file nguồn/index/quyền trước transaction
  công bố, giữ phiên bản cũ dưới trạng thái superseded. Upload-only không Publish.

Migration tiến `0016_knowledge_index_publication.sql` không thêm bảng/status.
Cần review và chạy bằng migration identity theo quy trình ở trên; các tests chỉ
apply vào fixture do chúng tạo. Không chạy migration trên database ứng dụng chỉ
vì có hướng dẫn này. JSON Schema index/Publish/event ở
`contracts/jsonschema/knowledge-indexing.v1.schema.json`.

Bộ integration này thuộc Full Acceptance: cần PostgreSQL, Redis, MinIO, Qdrant,
weights E5 thật và các resource parser đã qualify để chạy cả các mẫu định dạng.
Dùng fixture có ownership marker; test source-loss chỉ xóa object tổng hợp do
fixture sở hữu. Phần này chưa cung cấp search/answer/UI hoặc physical purge.

## Knowledge search and source access

Apply forward migration `0017_knowledge_query_reservation.sql` through the
normal migration process before using the new ledger writer. To enable
retrieval, install `uv sync --locked --package control-api --extra retrieval`
or build Control with `--build-arg KNOWLEDGE_RETRIEVAL=true`. Provision
`MODEL_GATEWAY_CONFIG_PATH`, offline `E5_MODEL_SNAPSHOT`, an active local
E5 route with explicit zero tariff matching the index plan, workspace budget,
`KNOWLEDGE_QDRANT_URL` and the existing SQL, session Redis and S3 settings.
Enable `KNOWLEDGE_INTAKE_ENABLED` and `KNOWLEDGE_RETRIEVAL_ENABLED` on Control.
Default request timeout is 60 seconds. Disable the retrieval flag and drain
requests to roll back serving without deleting publications or usage.

Under `/v1/workspaces/{workspace_id}/knowledge`, a current reader can
POST `/bases/{base_id}/search` with `{"query":"nghỉ phép","top_k":5}`.
Use the exact hit identifiers to GET
`/document-versions/{document_version_id}/source?chunk_id={chunk_id}`.
Each hit contains a short snippet, reciprocal rank fusion score and source.
Treat text as untrusted plain text. Normalized offsets are half-open Unicode
code point ranges over the full normalized text. Subtract the first span's
start to locate a native span within the returned chunk. The text digest
and serialized artifact digest cover different bytes. Keep the complete
locator list, including optional PDF geometry and Office unit identifiers.
New searches select current publications. A superseded citation requires
current read access and a live document on every open.

The synchronous API scans the authorized snapshot in batches. More than
1024 published documents or 10000 total chunks, a response over 1 MiB,
or a timeout returns 503. Retry after checking dependency and capacity
errors. Integrity errors return 409 and require operator investigation.
An empty authorized published set returns 200 with an empty hits array.
No calibrated relevance threshold is applied to dense results.

## Studio single-turn document questions (09-A)

Studio sends questions through the existing durable Runtime run API. It exchanges
the current session for a workspace token, keeps that token in request memory,
and sends it only through `/runtime-api/v1/runs` on the same origin. Configure
`RUNTIME_API_URL` on the Studio server; never let a browser request choose the
upstream host. Control session and Origin protections remain unchanged.

Run DTOs are projected from canonical OpenAPI with
`python scripts/generate_runtime_client.py`; use `--check` to detect drift.
Recovery storage contains only actor/workspace/version/environment/operation
identity. Questions, answers and bearer tokens are not persisted there.

Knowledge execution is off by default. Apply forward migration
`0024_run_knowledge_query.sql` through the normal reviewed migration process.
It changes two checks without adding tables or grants. On a provisioned host,
install `agent-runtime` with the `knowledge` extra for protected result reads;
the worker uses `jobs-worker[rag]` and the pinned offline E5 snapshot, Qdrant and
existing model/S3/session configuration. Set `RUN_KNOWLEDGE_ENABLED=true` only
on the intended Runtime API/worker processes. Keep the existing execution-grant
and worker flags, provisioned generation route and budget requirements. Image
build arguments are `INSTALL_KNOWLEDGE=1` for Runtime and `RUN_KNOWLEDGE=true`
for jobs-worker; image builds do not enable serving or provision models.

Document questions carry `{question, environment}` inside the existing `inputs`
object. The server checks the sealed Agent binding, current publication and
the creator's current read access. At most five bound bases/five complete chunks
are used, within 64 KiB and 4096 verified evidence tokens plus the full model/run
budget. An empty authorized published set returns the durable
`knowledge_evidence_unavailable` notice before generation; outage remains an
error. Ranking scores are not calibrated relevance or answer-quality proof.

Results with sources use immutable `run-result.v2`; older text-only v1 results
stay readable. Every v2 read rechecks exact source identities and current ACLs;
if a source is unavailable, the derived answer is withheld. Source links use
the existing protected endpoint. Disabling the read capability also withholds
v2 content; never roll back to a reader that skips this check. Drain claims and
preserve receipts, checkpoints, source identities and ledger history when
rolling back. Do not down-migrate or rewrite existing results.

## Optional Gemini 09-A acceptance

The text-only Gemini route uses the existing `openai-chat` adapter with provider
`gemini` and Google's `/v1beta/openai/` endpoint. It counts the native text
envelope through an explicitly allowlisted `countTokens` endpoint before
admission, with a conservative framing reserve; it does not assert an unknown
vendor tokenizer has a verified UTF-8 bound. Counting sends text externally and
requires the same current scope/source checks and scoped credential. Streaming,
tools and structured output are not qualified for this route. Settlement uses
`total_tokens - prompt_tokens` for all generated tokens, including thinking.
This profile is enabled only for synthetic acceptance with `ENVIRONMENT=test`.
Arbitrary-input serving requires separate counting/billing qualification;
provider limits and a local reservation are not an invoice-level hard cap.

For explicitly authorized synthetic acceptance, put `MODEL_LIVE_PROVIDER=gemini`,
`MODEL_LIVE_MODEL=gemini-3.5-flash-lite`, `MODEL_LIVE_BASE_URL` set to Google's
endpoint, and `MODEL_LIVE_API_KEY` in the ignored root `.env`. Set
`MODEL_LIVE_MAX_CALLS=1` and an approved positive `MODEL_LIVE_MAX_USD<=0.10`.
`python scripts/acceptance/document_qa_live.py` performs a local check only. After explicit
spending/data authority, `--execute` starts owned fixtures and maps the key only
into the new worker's scoped secret. It never uses the application database or
changes serving flags. The relay permits counting separately, forwards at most
one generation, and records an exclusive durable permission marker before
outbound generation. A consumed/unknown permission requires investigation and
new explicit authority; do not delete the marker to retry. Ledger costs are
calculated from provider token usage and pinned tariffs, not a verified invoice.

## Rules

- Không sửa `0001_baseline.sql` sau khi môi trường đã áp dụng migration; thêm forward migration.
- Không thêm secret, `.env`, node_modules hay artefact build vào Git.
- Dùng `uv lock` và `pnpm install --lockfile-only` mỗi khi đổi dependency; commit cả `uv.lock` và `pnpm-lock.yaml`.
- Dùng Conventional Commits, ví dụ: `feat(runtime): persist checkpoints` hoặc `fix(control-api): reject stale approval`.
- Mọi side effect phải qua Tool Gateway; runtime không được thêm fallback RAM/mock success.
- Báo cáo kết quả kiểm thử là `PASS`, `FAIL`, `NOT_RUN` hoặc `BLOCKED` kèm lệnh chạy.
- Dùng một nhánh và một PR nhỏ cho một outcome; không push trực tiếp vào `main`.

## Branches, ownership and review

- `main` là nhánh tích hợp dài hạn. Mỗi công việc dùng nhánh ngắn `feat/...`, `fix/...`, `test/...`, `chore/...` hoặc `codex/...` cho agent; không tạo nhánh `develop` dài hạn mặc định.
- Bắt đầu từ integration SHA đã được maintainer chấp nhận. Kiểm branch, HEAD, status và staged changes trước khi làm. Không switch, reset, clean hoặc stash để xử lý một working tree đang có thay đổi của người khác.
- Khai báo outcome và owned paths trong PR. Chỉ một người/PR sửa một contract hoặc migration chain tại một thời điểm; thống nhất thứ tự tích hợp trước khi thay schema/API chung.
- Không import nội bộ chéo giữa Control API và Runtime. Domain phụ thuộc ports/contracts; adapter/framework được nối tại startup.
- Maintainer cấu hình GitHub yêu cầu PR, human review, checks liên quan đạt và review conversations được giải quyết trước merge. Đây là yêu cầu workflow, không phải khẳng định branch protection đã bật.
- Xóa nhánh công việc sau merge. Không commit/push, deploy hay sửa quyền ngoài phạm vi được giao.

## Private specifications and task packets

Use cases, full approved coding policy, design decisions/ADRs, audit reports, evidence and the implementation runbook are maintained separately. They are not required to run the public static validator or build tools. Feature implementation still requires the relevant approved requirements.

Before assigning a feature, the maintainer supplies a task packet containing:

1. Outcome/use-case ID and exact code baseline.
2. Applicable approved SPEC/policy/ADR/CR IDs and revisions (or approved excerpts), with a private access location.
3. Decisions still open, owned paths and contract/migration impact.
4. Acceptance tests, environment/authority needed, rollback and evidence requirements.

Không có nội dung yêu cầu bắt buộc thì báo BLOCKED phần phụ thuộc, không tự suy endpoint, schema hoặc quyền từ README. Các file local có thể đặt trong thư mục `docs/` đã ignore; việc có file không chứng minh nó đã được duyệt. Không copy tài liệu nội bộ vào public issue/PR hoặc ép thêm bằng `git add -f`.

Local handoff snapshots and dedicated worktrees can be kept under `.private-docs-export/`, which is excluded from Git and the Docker build context alongside `docs/` and `artifacts/evidence/`. Original files remain in place. Treat any local snapshot as private material and review it before sharing. To preserve relative links to source/contracts while working locally, use the documentation as an ignored overlay in the code checkout. When copying updated docs, reconcile local edits rather than overwriting them blindly.

## Evidence and publication

Use `.github/pull_request_template.md`. Report PASS/FAIL/NOT_RUN/BLOCKED with exact commands, environment and what the test actually proves. Static SQL inventory is not PostgreSQL execution/RLS evidence; unit/mock tests are not recovery or provider proof. Never put raw prompts, secrets or tenant data in public artifacts.

Public changes include source, contracts, canonical migrations, tests, infrastructure, scripts and the small root-level guides. Internal material under `docs/`, local private exports and evidence stays out of the public source tree and Docker context. Check the staged diff before committing.

Untracking a path and adding ignore rules affect future commits. They do not remove copies already present in old commits, remote branches, forks or downloads. Do not rewrite shared history or force-push without a separately approved migration plan.
