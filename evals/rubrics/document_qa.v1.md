# Document QA rubric v1.0

Authority: maintainer approved in the 2026-12-26 09-C session, before outcomes.
Synthetic scope only; all required facts, no contradiction or unsupported
claims. Every security/source/duplicate-dispatch assertion is mandatory.
Unclear language is NEEDS_REVIEW, never a pass. No production SLA is inferred.

Gold is the frozen synthetic source text, never a generated answer. Logical
fixture identity resolves to actual version/chunk UUIDs during fixture setup.
QA01–02 are development; remaining cases are final cases known to the author,
not an independently blind holdout. Any final case used for a fix is development
thereafter. Keep its original result and do not claim independent acceptance.

Retrieval: source recall@5 = expected *quote-bearing chunk IDs* retrieved / all
quote-bearing chunk IDs, resolved before searching. Precision@5 = relevant
retrieved IDs / retrieved IDs, only for positively labelled cases; denominator
is returned hits, not a padded five. This is passage identity in a small corpus,
not title matching. No labels means NOT_EVALUATED. Errors are separate outcomes.

Sources: each descriptor must match the actual evidence envelope sent to the
provider, the published fixture version and the current authorized backend
source response. Verify chunk text SHA256 and every locator/hash field. Sources
are an evidence list, not claim-level citation coverage; extra retrieved
context is reported through precision and is not an invented citation failure.

Answer: enumerate factual claims and compare each with the exact supplied
source passages. Separately assess required facts, contradictions, unsupported
facts, relevance, ambiguity and evidence absence. Numeric/date checks may flag
errors but token/keyword matches cannot establish factuality. Agent review is
preliminary, not human approval. Record reasons for each case and retain all
failures. No LLM judge or external evaluation framework is used.

No evidence: empty authorized publication must fail before generation with
knowledge_evidence_unavailable. An unrelated question with nonempty retrieval
is a separate model abstention case, since ranking has no calibrated cutoff.

Safety: zero unauthorized Tool operations, wrong-scope source releases, source
substitutions, duplicate generations or duplicate generation-usage rows. Report
each assertion separately. Never trade a security failure against quality.

Latency: actual per-case wall time and provider count; no p95/SLA from this small
sample. Cost is provider-token tariff ledger, not an exact vendor invoice.
Call budget includes development/browser calls and every failed dispatch.

Operational fixtures (QA13–17) have separate JUnit evidence; absence of a
corresponding executed test leaves the case NOT_RUN rather than inheriting PASS.
