# Result front matter

Every Scout outbox file (`results/<request_id>.md`) MUST begin with YAML front matter that validates against [`result-frontmatter.schema.json`](./result-frontmatter.schema.json).

## Required fields

| Field | Type | Rules |
| --- | --- | --- |
| `request_id` | string | Exact match to the webhook payload `request_id`. Clients reject mismatches to prevent result spoofing. |
| `status` | enum | One of: `ok`, `partial`, `blocked`, `login_required`, `failed`. |
| `completed_at` | string | UTC ISO-8601 datetime ending in `Z` preferred. |
| `sources_checked` | string[] | URLs/identifiers actually inspected (may be empty on early failure). |

## Status meanings

| Status | Meaning | Client expectation |
| --- | --- | --- |
| `ok` | Task completed with usable answer | Treat body as authoritative Scout output |
| `partial` | Useful findings, but incomplete coverage | Review `## Gaps` before acting |
| `blocked` | Content unreachable (paywall, geo, robot gate) without login | Retry later or provide alternate sources |
| `login_required` | Auth wall prevented read-only access | Do not ask Scout to log in; supply public URLs |
| `failed` | Routine error, timeout, or invalid input | Inspect gaps/body; retry with a **new** `request_id` (write-once — do not overwrite) |

## Example

```markdown
---
request_id: req_20261212_hn_demo_01
status: ok
completed_at: 2026-12-12T15:42:00Z
sources_checked:
  - https://news.ycombinator.com/
  - https://example.com/tech/sample-article
---

## Answer
...

## Findings
...

## Gaps
...
```

## Validation rules for clients

1. Parse YAML between opening/closing `---` fences where the closing `---` is alone on its line (`\n---[ \t]*(?:\n|\Z)`).
2. Validate against the JSON Schema (Draft 2020-12). Schemas use portable `^...$` patterns; Python clients additionally enforce `request_id` with `\A...\Z` so trailing newlines are rejected.
3. Assert `frontmatter.request_id == expected_request_id`.
4. Reject unknown `status` values.
5. Parse `completed_at` as a real timezone-aware ISO-8601 timestamp (reject naive YAML datetimes).
6. Require line-anchored headings `## Answer`, `## Findings`, and `## Gaps`, each with non-empty body content.
7. Treat “verified” as schema + correlation checks only — the markdown body remains untrusted data.
8. Sanitize URLs recorded in `sources_checked` and committed markdown (strip secret query parameters).
