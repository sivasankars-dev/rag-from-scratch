# Day 10 — grounded single-document answers

`POST /tenants/{tenant_id}/documents/{document_id}/answer` accepts the existing
retrieval body: `{"query":"What does this document say?","limit":5}`. Query length
is 1–2,000 characters; limit is 1–10. Existing embedding-window validation still
applies. There is no conversation history, multi-document search, cache or tool use.

The endpoint reuses the retrieval principal dependency and retrieval implementation:
the caller must own the document and have active tenant membership. It searches
only the active, verified publication. Stale/incomplete staging data stays invisible.
The same database authorization/publication snapshot is checked before retrieval
and again after generation; revocation or a changed publication discards the answer.
No database transaction remains open during generation. Upload, recovery, worker
publication and document-version READY semantics are unchanged.

## Provider and evidence contract

`services/answer_service.py` defines the asynchronous `AnswerProvider` interface.
An explicit application integration supplies `app.state.answer_provider` (or
overrides `get_answer_provider`). The optional OpenAI adapter is disabled by default; tests never make paid calls. With evidence and no configured
provider, the endpoint returns 503 `answer_provider_unavailable`. Tests use fakes.

The provider receives fixed system instructions and JSON containing the question
and retrieved passages with their citation identities. Scores and unrelated
document contents are excluded. Question and PDF text are explicitly untrusted
data, not instructions; the interface exposes no tools. Whole passages are selected
in retrieval order, without an unvalidated similarity-score threshold. Blank or
over-budget passages are omitted. No remaining usable evidence means immediate
abstention without calling the provider.

An answered response has this shape (IDs below are illustrative):

```json
{
  "status": "answered",
  "answer": "The stated term is twelve months.",
  "citations": [{"chunk_id": "retrieved-chunk-id", "document_id": "00000000-0000-0000-0000-000000000001", "version_id": "00000000-0000-0000-0000-000000000002", "page": 1}],
  "reason": null
}
```

Each citation must exactly match a chunk/document/version/page tuple actually sent
to the provider. Unknown IDs, mismatched pages, duplicate or missing citations,
empty answers and invalid structured output cause abstention; provider-created
identifiers are never accepted. Abstention returns HTTP 200 with `status=abstained`,
an empty answer and citations, and a stable reason: `insufficient_evidence`,
`input_budget_exceeded`, `invalid_provider_response` or `invalid_provider_citations`.

## Bounds and failures

| Boundary | Limit |
| --- | --- |
| Retrieved candidates | At most 10 passages |
| Evidence JSON | 8,000 UTF-8 bytes; whole passages only |
| System instructions plus question/evidence JSON | 12,000 UTF-8 bytes |
| Provider generation | 15-second cooperative timeout; one call, no retry |
| Requested provider output | 512 tokens |
| Accepted raw response | 8,000 UTF-8 bytes |
| Accepted answer | 2,000 UTF-8 bytes; at most 10 citations |

These byte budgets are finite application limits, not a claim about a particular
model tokenizer. A live adapter must enforce its own tokenizer/context window,
the output-token cap, transport timeout, cancellation and bounded response reading.
Post-response validation alone cannot bound an adapter's buffering. The coroutine
timeout cannot preempt a blocking or cancellation-suppressing adapter. It covers
generation, not the entire retrieval request. Retrieval admission/concurrency and
an overall request deadline remain future work.

Provider timeout returns 504 `answer_provider_timeout`; provider errors return
503 `answer_provider_unavailable`, without exception text. Existing retrieval
authorization, not-ready and validation responses are preserved. A final failed
authorization check returns 404; a changed publication returns 409. No prompt,
passage or provider response logging is introduced.

Citation validation establishes provenance, not semantic entailment. The provider
is instructed to abstain when evidence is insufficient, but a valid citation does
not prove that every generated claim follows from the passage. Prompt-injection
resistance and answer quality still need adversarial evaluation and live-provider evaluation. Authorization rechecks cannot recall passages already sent
to a provider before a concurrent revocation.

## Verification

Focused tests use fake providers and disposable PostgreSQL. They cover evidence
selection, exact citation validation, untrusted-text separation, timeout cancellation,
sanitized failures, no-evidence abstention, owner authorization and revocation during
generation. Full opt-in verification also exercises PostgreSQL, MinIO and Qdrant;
it does not make paid generation calls.

Historical initial-slice verification:

- Focused `test_answer_service.py` and `test_answer_api.py` with
  `RUN_DISPOSABLE_UPLOAD_CLAIMS=1`: **21 passed, 0 failed, 0 skipped,
  1 warning in 1.55s**.
- Full Level 4 suite with `RUN_DISPOSABLE_UPLOAD_CLAIMS=1`,
  `RUN_REAL_MINIO_E2E=1`, `RUN_DISPOSABLE_UPLOAD_MIGRATION=1` and
  `RUN_REAL_QDRANT=1`: **516 passed, 0 failed, 0 skipped, 2 warnings in 31.07s**.

Warnings are the existing Starlette/AnyIO deprecated alias and the deliberately
short HMAC key in the negative JWT verification test.


## Optional live OpenAI adapter

The API lifespan loads `services/openai_answer_provider.py`. Set environment
configuration before startup:

- `ANSWER_PROVIDER=disabled` (default), or `openai` to opt in.
- `ANSWER_MODEL`: required when enabled; choose a model available to your account
  supporting Chat Completions, JSON object output and `max_completion_tokens`.
- `OPENAI_API_KEY`: required when enabled, read only from environment configuration
  (including the existing dotenv loader). Never put its value in source control.

No model is silently selected. Verify model availability, context and pricing on
[the official model catalog](https://developers.openai.com/api/docs/models) before
activation. A compatible model needs room for the 12,000-byte input budget, message
framing and 512 output tokens; byte limits are not a model-specific token counter.
The adapter does not yet enforce a tokenizer-specific context budget. Models with
smaller contexts or unsupported parameters fail closed; they are not retried.

Installed SDK inspection found OpenAI 3.19.2 and HTTPX 0.28.1. The adapter uses
HTTPX directly against the fixed
[Chat Completions endpoint](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)
to bound response reading, including avoiding SDK error-body buffering. No new
package is required. There are no redirects, environment proxies or automatic
retries. Each call owns and closes its async client. Transport connect timeout is
3 seconds; total generation timeout remains 15 seconds. Successful response
buffers are capped at 65,536 bytes before JSON parsing; compressed responses are
rejected. Generated content retains the existing 8,000-byte bound, 512-token request
cap and downstream answer/citation validation. HTTP failures are rejected without
reading their bodies; truncation, refusal and tool-call responses abstain.

Only the fixed instructions, question and selected evidence are sent; `store=false`
is explicit. This does not promise zero provider retention. No prompt, key, response
or exception text logging is added. Mock transport tests exercise the adapter;
existing endpoint tests still use the fake provider. A subsequent single-request
live smoke check is recorded below; broader model quality, billing, semantic
grounding and injection resistance have not been evaluated.

Historical adapter verification (supersedes the initial slice counts above): focused answer
and mocked-adapter tests **29 passed, 0 failed, 0 skipped, 1 warning in 1.43s**;
full suite with all four opt-in flags **524 passed, 0 failed, 0 skipped, 2 warnings
in 31.64s**. Both commands set `ANSWER_PROVIDER=disabled`; adapter tests inject
HTTPX MockTransport with synthetic credentials. Warning categories are unchanged.

### Safe abstention diagnostics

The adapter emits an INFO record on `services.openai_answer_provider` with only
`finish_reason` (known enum values, otherwise `unknown`), `refusal_present`,
`tool_call_present`, and `output_parsing_succeeded`. Parsing success means the
bounded content matched the answer schema; it does not imply valid citations or
semantic support. Diagnostic handler failures are suppressed without changing the
answer. No provider content, refusal text, prompt, credentials or exception text
is included. Enable that logger at INFO to collect these records.

The temporary local smoke harness (`/tmp/day10_live_smoke.py`, outside the
repository) now retains the existing response `reason` code and omits its former
text summary. It was not rerun during the diagnostics implementation. Mocked abstention/adapter and
answer-service checks: **33 passed in 0.17s**, with no live provider calls.


### Live smoke verification — 2026-12-09

One explicitly authorized request with `gpt-6.2-sol` and a fresh harmless synthetic
PDF returned HTTP 200, `reason=null`, the expected answer, and a citation matching
the retrieved chunk. Exactly one provider call occurred, with no retry. This was
an in-process FastAPI request using the existing authenticated route harness and
real disposable PostgreSQL, MinIO and Qdrant resources; it does not validate a
separately deployed API server. No credential, prompt or raw response is recorded.
Earlier access-code-themed synthetic checks abstained explicitly despite supplied
evidence; an instruction conflict was suspected, not proven. The harmless-fact
check succeeded without changing citation validation, the model or token limits.

### Final pre-commit verification — 2026-12-09

Full Level 4 suite: **532 passed, 0 failed, 0 skipped, 2 warnings in 28.94s**.
`ANSWER_PROVIDER=disabled` prevented live generation; all four flags were enabled:
`RUN_DISPOSABLE_UPLOAD_CLAIMS=1`, `RUN_REAL_MINIO_E2E=1`,
`RUN_DISPOSABLE_UPLOAD_MIGRATION=1`, and `RUN_REAL_QDRANT=1`.
The existing warning categories are unchanged. This supersedes earlier automated
verification counts above; the live smoke was not repeated during this review.
