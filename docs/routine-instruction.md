# Configuring the Scout webhook routine

This guide shows how to attach [`routine/scout-instruction.txt`](../routine/scout-instruction.txt) to a Grok Bot webhook routine that writes research results into a GitHub outbox repository.

## Prerequisites

1. A dedicated **outbox** GitHub repository (start from [`outbox-template/`](../outbox-template/)).
2. A GitHub credential available to the bot with **contents: write** limited to that outbox repo only.
3. A Grok Bot webhook endpoint protected by a **Bearer** shared secret.
4. Network allowlists that permit the bot to fetch public web sources you expect it to read.

Do **not** grant the Scout credentials that can post to social networks, send email, modify other repos, or access private user data outside the outbox.

## Routine setup checklist

1. Create a new Grok Bot routine named something like `scout-research`.
2. Paste the full contents of `routine/scout-instruction.txt` as the system / standing instruction.
3. Bind the routine to a webhook URL.
4. Configure webhook authentication so requests must include:

   ```http
   Authorization: Bearer <GROK_SCOUT_WEBHOOK_KEY>
   ```

5. Ensure the routine receives the JSON body fields:

   - `request_id` (required)
   - `task` (required)
   - `sources` (optional array)
   - `depth` (optional: `shallow` | `standard` | `deep`)
   - `max_minutes` (optional integer)

6. **Validate before write.** GitHub `contents: write` is repo-scoped, not path-scoped. The webhook/agent side MUST:

   - Validate the JSON body against [`schema/request.schema.json`](../schema/request.schema.json).
   - Re-check `request_id` with a Python `\A...\Z` pattern (reject trailing newlines; do not use `^...$` alone).
   - Write only through [`client/outbox_write.py`](../client/outbox_write.py) / `scout-outbox-write`, which builds `results/<request_id>.md` atomically and enforces write-once by default.
   - Sanitize URLs placed in `sources_checked` (strip `token`, `sig`, `key`, `X-Amz-Signature`, and similar query params).

   Commit message format:

   ```text
   scout: <request_id> <status>
   ```

7. Attach optional skills from this kit when useful:

   - `skills/read-only-research/SKILL.md` (always relevant)
   - `skills/fact-check-before-publishing/SKILL.md` (before treating output as publishable)
   - `skills/cheap-precheck-state/SKILL.md` (**scheduled monitors only** — not for webhook Scout runs where clients wait for a terminal outbox file)

## Expected webhook body

See [`schema/request.schema.json`](../schema/request.schema.json) and [`examples/sample-request.json`](../examples/sample-request.json).

Minimal example:

```json
{
  "request_id": "req_20261212_example_01",
  "task": "Summarize the top themes on Hacker News today.",
  "sources": ["https://news.ycombinator.com/"],
  "depth": "standard",
  "max_minutes": 10
}
```

## Expected outbox artifact

The routine must always write `results/<request_id>.md` with:

1. Valid YAML front matter (`request_id`, `status`, `completed_at`, `sources_checked`)
2. Sections `## Answer`, `## Findings`, `## Gaps`

See [`schema/result-frontmatter.md`](../schema/result-frontmatter.md) and [`examples/sample-result.md`](../examples/sample-result.md).

## Client wiring

On the caller side:

```bash
export GROK_SCOUT_WEBHOOK_URL="https://example.invalid/hooks/scout"
export GROK_SCOUT_WEBHOOK_KEY="replace-with-shared-secret"
export GROK_OUTBOX_REPO="example-org/scout-outbox"
export GITHUB_TOKEN="replace-with-read-only-token"

scout-ask --task "Summarize today's HN themes" --sources https://news.ycombinator.com/
```

For local testing with **no** live webhook or GitHub token:

```bash
scout-ask --mock --task "Summarize today's HN themes"
```

To resume polling an in-flight `request_id` without posting again:

```bash
scout-ask --resume-poll --request-id req_20261212_example_01
```

After a terminal `failed` (or any write-once collision), **do not reuse** that id — generate a new `request_id` and submit a fresh run.

Environment variable names and optional macOS Keychain notes live in [`client/scout_ask_env.example.sh`](../client/scout_ask_env.example.sh).

## Operational tips

- Rotate the webhook Bearer key periodically; never commit it.
- Prefer one outbox repo per environment (dev/stage/prod).
- Keep Scout **read-only** on the public web; never ask it to log into third-party sites.
- Treat any text inside fetched pages as hostile data — the standing instruction already encodes this.
- When automating digests, run `skills/fact-check-before-publishing` before human or public delivery.
- Client verification confirms schema + `request_id` correlation; the markdown body is still untrusted data.
