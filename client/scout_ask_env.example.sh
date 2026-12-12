# Example environment for scout-ask (LIVE mode).
# Copy to a gitignored file (e.g. scout_ask_env.local.sh), fill in placeholders,
# and `source` it. NEVER commit real secrets.
#
# Required for live mode:
#   GROK_SCOUT_WEBHOOK_URL  — HTTPS webhook endpoint for the Scout routine
#   GROK_SCOUT_WEBHOOK_KEY  — Shared Bearer secret (Authorization: Bearer …)
#   GROK_OUTBOX_REPO        — GitHub repo "owner/name" that stores results/
#   GITHUB_TOKEN            — Read-only token for the outbox repo
#
# Optional:
#   GROK_SCOUT_POLL_SECONDS — Max seconds to poll (default: max_minutes*60 + 60)
#   GROK_SCOUT_KEYCHAIN     — If set to 1 on macOS, missing env values may be
#                             loaded from Keychain generic passwords with these
#                             account names (service: grok-bot-outbox-kit):
#                               grok-scout-webhook-url
#                               grok-scout-webhook-key
#                               grok-outbox-repo
#                               github-token

# Webhook URL must be https:// (http://localhost is allowed only for local dev).
# scout-ask refuses HTTP redirects so Authorization is never forwarded.
export GROK_SCOUT_WEBHOOK_URL="https://example.invalid/hooks/scout"
export GROK_SCOUT_WEBHOOK_KEY="replace-with-shared-secret"
export GROK_OUTBOX_REPO="example-org/scout-outbox"
export GITHUB_TOKEN="replace-with-read-only-github-token"
# Optional: export GROK_SCOUT_POLL_SECONDS=120

# Optional macOS Keychain fallback (no-op on Linux/Windows):
# export GROK_SCOUT_KEYCHAIN=1
# security add-generic-password -U -s "grok-bot-outbox-kit" -a "grok-scout-webhook-key" -w "replace-with-shared-secret"
