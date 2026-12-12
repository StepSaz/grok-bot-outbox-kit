# grok-bot-outbox-kit

Production-ready **orchestration template** for [Grok Bot](https://x.ai/) routines that need auditable, least-privilege research:

```text
External Client
  -> Webhook (Bearer Auth)
  -> Read-Only Research Agent ("Scout")
  -> GitHub Outbox Repository (results/<request_id>.md)
  -> Verified Client Polling
```

MIT licensed. No personal emails, tokens, private paths, or personal accounts are included in this repository.

## Why a GitHub outbox + read-only Scout?

| Property | Benefit |
| --- | --- |
| **Durable artifacts** | Every answer is a git-committed markdown file, not a fleeting webhook body |
| **Least privilege** | Scout write token scoped to one outbox repo; client needs read-only |
| **Audit trail** | Commits use `scout: <request_id> <status>` for easy review and SIEM hooks |
| **Injection resistance** | Standing instructions treat all web/X/Reddit content as untrusted **data** |
| **Client verification** | Polling clients reject front-matter `request_id` mismatches (anti-spoofing) |
| **Idempotent correlation** | The client owns `request_id`; retries and polls stay deterministic |

This is a strong default for Grok Bot “research then return” workflows where you want separation between **triggering** work, **doing** read-only research, and **consuming** verified results.

## Architecture

```mermaid
flowchart LR
  subgraph ClientTrust["Client trust zone"]
    C["scout-ask CLI\nowns request_id"]
  end

  subgraph BotTrust["Bot trust zone"]
    W["Webhook\nBearer auth"]
    S["Scout routine\nread-only browse"]
  end

  subgraph Outbox["GitHub outbox repo"]
    R["results/request_id.md\nYAML + Answer/Findings/Gaps"]
  end

  C -->|"POST JSON + Bearer"| W --> S
  S -->|"commit scout: id status"| R
  C -->|"poll + verify request_id"| R

  classDef boundary fill:#f7f7f7,stroke:#333,stroke-width:1px;
  class ClientTrust,BotTrust,Outbox boundary;
```

Security boundaries, prompt-injection defenses, and token scoping are detailed in [`docs/security.md`](docs/security.md). Protocol, idempotency, polling, and statuses: [`docs/architecture.md`](docs/architecture.md).

## Repository map

| Path | Purpose |
| --- | --- |
| `routine/scout-instruction.txt` | Standing prompt for the read-only Scout webhook routine |
| `schema/` | JSON Schema for requests and result front matter |
| `client/scout_ask.py` | Python 3.11+ CLI (`scout-ask`) |
| `outbox-template/` | Starter tree to copy into a new outbox repo |
| `skills/` | Reusable Grok Bot skills (research, precheck, fact-check) |
| `docs/` | Architecture, routine setup, threat model |
| `examples/` | Synthetic sample request/result |
| `tests/` | Pytest coverage for validation, mock e2e, spoof rejection |

## Quickstart

### 1. Install (editable)

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 2. Local mock mode (no webhook, no GitHub token)

End-to-end simulation using a temporary local outbox — **zero external network calls**:

```bash
scout-ask --mock --task "Summarize example HN themes for the kit demo"
```

Or via module:

```bash
python -m client.scout_ask --mock --task "Summarize example HN themes for the kit demo"
```

Resume polling without posting (live mode) uses `--resume-poll --request-id …`. Retries after a terminal/`failed` result must use a **new** `request_id` (write-once). Outbox writes go through `scout-outbox-write` / `client/outbox_write.py`.

### 3. Live mode (optional)

```bash
cp client/scout_ask_env.example.sh client/scout_ask_env.local.sh
# edit local file with placeholders — never commit secrets
source client/scout_ask_env.local.sh

scout-ask \
  --task "Summarize the main themes on the Hacker News front page" \
  --sources https://news.ycombinator.com/ \
  --depth standard \
  --max-minutes 10
```

Wire the bot using [`docs/routine-instruction.md`](docs/routine-instruction.md) and copy [`outbox-template/`](outbox-template/) into a dedicated outbox repository.

## Reusable skills

| Skill | Use when |
| --- | --- |
| [`skills/read-only-research`](skills/read-only-research/SKILL.md) | Any browse-only research agent |
| [`skills/fact-check-before-publishing`](skills/fact-check-before-publishing/SKILL.md) | Before delivering digests/posts/reports |
| [`skills/cheap-precheck-state`](skills/cheap-precheck-state/SKILL.md) | High-frequency monitors that should stay silent when unchanged |

## Security / threat model

See [`docs/security.md`](docs/security.md) for:

- Prompt injection from untrusted pages (strict data-vs-instruction separation)
- `request_id` verification against result spoofing
- Least-privilege GitHub token scoping
- Webhook Bearer key handling

## Development

```bash
pytest
ruff check client tests
```

CI runs on every push and pull request (`.github/workflows/ci.yml`).

## License

[MIT](LICENSE) — Copyright 2026 StepSaz
