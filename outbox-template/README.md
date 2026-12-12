# Scout outbox repository template

Copy this directory (or clone this kit and keep only `outbox-template/`) when creating a **dedicated** GitHub repository that stores Scout results.

## Layout

```text
.
├── README.md          # this file
└── results/
    └── .gitkeep       # keep the directory in git until the first result arrives
```

## Usage

1. Create a new empty GitHub repository (private recommended if tasks may be sensitive).
2. Push this template as the initial commit.
3. Grant the Scout routine a token with **contents: write** on **this repo only**.
4. Grant clients a token with **contents: read** on **this repo only**.
5. Configure the client:

   ```bash
   export GROK_OUTBOX_REPO="your-org/your-outbox-repo"
   export GITHUB_TOKEN="replace-with-read-only-token"
   ```

## Result contract

Scout writes:

```text
results/<request_id>.md
```

Each file must include YAML front matter (`request_id`, `status`, `completed_at`, `sources_checked`) plus `## Answer`, `## Findings`, and `## Gaps`. Commit messages look like:

```text
scout: <request_id> <status>
```

Clients must verify that front-matter `request_id` exactly matches the request they sent.

## Housekeeping

- Do not store secrets in this repository.
- Optional: add branch protection so only the Scout bot can push to `main`.
- Optional: periodically archive or delete old `results/` files per your retention policy.
