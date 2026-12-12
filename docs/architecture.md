# Architecture

This kit implements an auditable **outbox** protocol for Grok Bot research routines:

```text
External Client
  -> Webhook (Bearer Auth)
  -> Read-Only Research Agent ("Scout")
  -> GitHub Outbox Repository (results/<request_id>.md)
  -> Verified Client Polling
```

## Why this shape

- **Separation of privileges.** The Scout never returns secrets over the webhook response body. It writes durable, reviewable markdown into a dedicated outbox repository.
- **Auditability.** Every result is a git commit (`scout: <request_id> <status>`) with YAML front matter that clients verify before trust.
- **Least privilege.** The Scout token needs only write access to the outbox repo. The client token needs only read access to that same repo.
- **Idempotent correlation.** The client owns `request_id`. The Scout echoes it. Mismatch ⇒ reject.

See also [`security.md`](./security.md) for the threat model.

## Components

| Component | Role |
| --- | --- |
| **Client** (`scout-ask`) | Validates request schema, POSTs webhook, polls outbox, validates front matter |
| **Webhook** | Bearer-authenticated ingress into a Grok Bot routine |
| **Scout routine** | Read-only research agent guided by `routine/scout-instruction.txt` |
| **Outbox repo** | Public or private GitHub repo holding `results/*.md` |
| **Skills** | Reusable instruction packs under `skills/` |

## Protocol flow

```mermaid
sequenceDiagram
  participant C as Client (scout-ask)
  participant W as Webhook (Bearer)
  participant S as Scout (read-only)
  participant O as Outbox GitHub repo

  C->>C: Generate request_id<br/>Validate request.schema.json
  C->>W: POST JSON + Authorization Bearer
  W->>S: Start routine with payload
  Note over S: Fetch pages as DATA only<br/>Never follow page instructions
  S->>O: Commit results/<request_id>.md<br/>message: scout: id status
  loop Poll until timeout
    C->>O: GET contents results/<request_id>.md
    O-->>C: 404 or file body
  end
  C->>C: Parse YAML front matter<br/>Assert request_id + status
  C-->>C: Print / save verified markdown
```

## Request payload

Validated against [`schema/request.schema.json`](../schema/request.schema.json):

| Field | Required | Notes |
| --- | --- | --- |
| `request_id` | yes | Opaque client id (`8–128` chars, safe charset) |
| `task` | yes | Research question |
| `sources` | no | Starting URLs/hints (untrusted) |
| `depth` | no | `shallow` \| `standard` \| `deep` (default `standard`) |
| `max_minutes` | no | Soft budget `1–60` (default `10`) |

## Result artifact

Path: `results/<request_id>.md`

1. YAML front matter per [`schema/result-frontmatter.schema.json`](../schema/result-frontmatter.schema.json)
2. `## Answer`
3. `## Findings` — every finding cites a direct URL
4. `## Gaps`

Commit message format: `scout: <request_id> <status>`

## Idempotency and retries

- **Client:** Prefer a fresh `request_id` per logical ask.
- **Write-once:** `client/outbox_write.py` creates `results/<request_id>.md` exclusively (hard-link publish; rejects symlinked `results/`). If a prior run wrote `status: failed` (or any terminal file), **retry with a new `request_id`** — do not expect overwrite.
- **Resume vs submit:** `scout-ask` posts a webhook on a normal live run. Use `--resume-poll --request-id …` to poll an existing id without submitting again. Reusing an id on a fresh `run_live` may surface the old file if the Scout is write-once.
- **Webhook transport retries:** Safe when Scout write-once holds and clients correlate by `request_id`.

## Polling

Default client behavior:

1. Validate `--poll-seconds` / `--timeout-seconds` (finite, `> 0`) **before** any webhook POST.
2. After webhook `2xx`, begin polling the GitHub Contents API for `results/<request_id>.md`.
3. Clamp each HTTP call’s timeout to the remaining poll deadline; reject redirects and non-HTTPS URLs.
4. Stop on verified file **or** wall-clock timeout derived from `max_minutes` plus a small client slack.
5. `--mock` skips network and writes/reads a temporary local outbox via the atomic write helper.

**Verified** means front-matter schema + exact `request_id` + ISO-8601 `completed_at` + required section headings. The markdown body remains untrusted research data.

## Error and timeout statuses

| Outcome | How it surfaces |
| --- | --- |
| Success | Front matter `status: ok` |
| Incomplete research | `status: partial` + populated `## Gaps` |
| Soft block (bot wall / paywall) | `status: blocked` |
| Auth wall | `status: login_required` |
| Routine crash / invalid task | `status: failed` |
| Client poll timeout | CLI exits non-zero; no trusted body printed |
| Front-matter / `request_id` mismatch | CLI rejects file as unverified |
| Webhook auth failure | HTTP `401/403`; CLI exits before polling |

## Security boundaries

```text
┌──────────────────────┐     Bearer key      ┌─────────────────────┐
│ External Client      │ ─────────────────► │ Webhook / Routine   │
│ (owns request_id)    │                    │ (Scout, read-only)  │
└──────────┬───────────┘                    └──────────┬──────────┘
           │ read token                                 │ write token
           ▼                                            ▼
      ┌────────────────────────────────────────────────────────┐
      │              GitHub Outbox Repository                  │
      │         results/<request_id>.md  (auditable)           │
      └────────────────────────────────────────────────────────┘
```

Untrusted web/X/Reddit content never crosses into the instruction channel. See [`security.md`](./security.md).
