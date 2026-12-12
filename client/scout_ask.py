#!/usr/bin/env python3
"""scout-ask: validate, trigger, poll, and verify Scout outbox results."""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from importlib import resources
from pathlib import Path
from typing import Any

import jsonschema
import yaml

from client.outbox_write import (
    REQUEST_ID_RE,
    OutboxWriteError,
    sanitize_sources,
    sanitize_url,
    validate_request_id,
    write_outbox_result,
)

# Closing --- must be alone on its line (not ``---suffix``).
FRONT_MATTER_RE = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)
REQUIRED_SECTION_NAMES = ("Answer", "Findings", "Gaps")
_NEXT_HEADING_RE = re.compile(r"(?m)^## ")
VALID_STATUSES = frozenset({"ok", "partial", "blocked", "login_required", "failed"})
KEYCHAIN_SERVICE = "grok-bot-outbox-kit"
KEYCHAIN_ACCOUNTS = {
    "GROK_SCOUT_WEBHOOK_URL": "grok-scout-webhook-url",
    "GROK_SCOUT_WEBHOOK_KEY": "grok-scout-webhook-key",
    "GROK_OUTBOX_REPO": "grok-outbox-repo",
    "GITHUB_TOKEN": "github-token",
}
MAX_HTTP_TIMEOUT = 60.0


class ScoutClientError(Exception):
    """User-facing client error."""


def _safe_url_for_log(url: str) -> str:
    """Redact query/fragment from URLs embedded in error messages."""
    text = str(url).strip()
    if not text:
        return text
    try:
        cleaned = sanitize_url(text)
    except Exception:
        cleaned = text
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme in {"http", "https"}:
        # Drop any residual query/fragment even if sanitize_url left non-secret params.
        return urllib.parse.urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path, "", "", "")
        )
    # Non-URL Location values: strip after ? or # to avoid leaking tokens in logs.
    for sep in ("?", "#"):
        if sep in cleaned:
            cleaned = cleaned.split(sep, 1)[0]
    return cleaned


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject redirects so Authorization headers are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise ScoutClientError(
            f"Refusing HTTP redirect ({code}) to {_safe_url_for_log(newurl)!r}; "
            "Authorization must not follow redirects"
        )


_SECURE_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def kit_root() -> Path:
    env = os.environ.get("SCOUT_KIT_ROOT")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parents[1]


def schema_path(name: str) -> Path:
    env = os.environ.get("SCOUT_KIT_ROOT")
    candidates = []
    if env:
        candidates.append(Path(env).resolve() / "schema" / name)
    candidates.append(kit_root() / "schema" / name)
    for path in candidates:
        if path.is_file():
            return path
    raise ScoutClientError(f"Schema not found: {name}")


def load_json_schema(name: str, *, prefer_packaged: bool = False) -> dict[str, Any]:
    """Load a schema from kit paths and/or installed package resources.

    When ``prefer_packaged`` is true, skip checkout paths so tests can assert the
    installed resource path works without relying on the repository tree.
    """
    if not prefer_packaged:
        env = os.environ.get("SCOUT_KIT_ROOT")
        candidates = []
        if env:
            candidates.append(Path(env).resolve() / "schema" / name)
        candidates.append(kit_root() / "schema" / name)
        for path in candidates:
            if path.is_file():
                with path.open(encoding="utf-8") as fh:
                    return json.load(fh)
    try:
        packaged = resources.files("schema").joinpath(name)
        if packaged.is_file():
            with packaged.open(encoding="utf-8") as fh:
                return json.load(fh)
    except (ModuleNotFoundError, FileNotFoundError, OSError):
        pass
    raise ScoutClientError(f"Schema not found: {name}")


def validate_positive_timeout(value: float | None, *, name: str) -> float | None:
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ScoutClientError(f"{name} must be a finite number > 0")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ScoutClientError(f"{name} must be a finite number > 0 (got {value!r})")
    return number


def remaining_http_timeout(deadline: float | None, *, default: float = MAX_HTTP_TIMEOUT) -> float:
    cap = min(default, MAX_HTTP_TIMEOUT)
    if deadline is None:
        return cap
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ScoutClientError("HTTP timeout budget exhausted")
    return min(cap, remaining)


def require_https_url(url: str, *, allow_localhost_http: bool = True) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" and parsed.netloc:
        return url
    if (
        allow_localhost_http
        and parsed.scheme == "http"
        and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        return url
    raise ScoutClientError(
        "URL must use https:// "
        "(http://localhost / http://127.0.0.1 / http://[::1] allowed only for local dev)"
    )


def validate_request(payload: dict[str, Any]) -> dict[str, Any]:
    schema = load_json_schema("request.schema.json")
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
    if errors:
        messages = "; ".join(
            f"{'/'.join(str(p) for p in err.path) or '<root>'}: {err.message}" for err in errors
        )
        raise ScoutClientError(f"Request validation failed: {messages}")
    try:
        request_id = validate_request_id(str(payload["request_id"]))
    except OutboxWriteError as exc:
        raise ScoutClientError(str(exc)) from exc
    if not REQUEST_ID_RE.match(request_id):
        raise ScoutClientError("invalid request_id")
    normalized = {
        "request_id": request_id,
        "task": payload["task"],
        "sources": sanitize_sources(list(payload.get("sources", []))),
        "depth": payload.get("depth", "standard"),
        "max_minutes": int(payload.get("max_minutes", 10)),
    }
    validator.validate(normalized)
    return normalized


def _json_safe(value: Any) -> Any:
    """Normalize YAML-parsed values so JSON Schema sees JSON-compatible types.

    Naive ``datetime`` objects (no timezone) are rejected — YAML unquoted
    timestamps often parse without an offset, and silently attaching UTC would
    hide that ambiguity.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ScoutClientError(
                "timestamp must include a timezone offset or Z "
                f"(naive datetime rejected: {value.isoformat()!r})"
            )
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        # Plain dates are not valid completed_at; keep as ISO date string so
        # schema / parse_iso8601 can reject them explicitly.
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


def parse_iso8601(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ScoutClientError(
            f"completed_at is not a valid ISO-8601 timestamp: {value!r}"
        ) from exc
    if parsed.tzinfo is None:
        raise ScoutClientError("completed_at must include a timezone (prefer UTC Z)")
    return parsed.astimezone(UTC)


def parse_front_matter(markdown: str) -> tuple[dict[str, Any], str]:
    match = FRONT_MATTER_RE.match(markdown)
    if not match:
        raise ScoutClientError(
            "Result is missing YAML front matter delimited by --- on its own lines"
        )
    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ScoutClientError(f"Invalid YAML front matter: {exc}") from exc
    if not isinstance(meta, dict):
        raise ScoutClientError("Front matter must be a YAML mapping")
    body = markdown[match.end() :]
    return _json_safe(meta), body


def require_body_sections(body: str) -> None:
    """Require line-anchored ``## Answer`` / ``## Findings`` / ``## Gaps`` with bodies.

    Substring mentions inside paragraphs do not count. Each heading must be alone
    on its line and followed by non-empty content before the next ``##`` heading
    (or end of body).
    """
    stripped = body.strip()
    if not stripped:
        raise ScoutClientError("Result body is empty")

    positions: dict[str, re.Match[str]] = {}
    missing: list[str] = []
    for name in REQUIRED_SECTION_NAMES:
        pattern = re.compile(rf"(?m)^## {re.escape(name)}[ \t]*$")
        match = pattern.search(body)
        heading = f"## {name}"
        if match is None:
            missing.append(heading)
            continue
        positions[name] = match
    if missing:
        raise ScoutClientError(
            "Result body missing required sections: " + ", ".join(missing)
        )

    for name, match in positions.items():
        start = match.end()
        next_heading = _NEXT_HEADING_RE.search(body, start)
        end = next_heading.start() if next_heading else len(body)
        if not body[start:end].strip():
            raise ScoutClientError(f"Required section ## {name} has empty body")


def validate_front_matter(
    meta: dict[str, Any],
    *,
    expected_request_id: str,
) -> dict[str, Any]:
    meta = _json_safe(meta)
    schema = load_json_schema("result-frontmatter.schema.json")
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(meta), key=lambda e: list(e.path))
    if errors:
        messages = "; ".join(
            f"{'/'.join(str(p) for p in err.path) or '<root>'}: {err.message}" for err in errors
        )
        raise ScoutClientError(f"Front matter validation failed: {messages}")

    status = meta.get("status")
    if status not in VALID_STATUSES:
        raise ScoutClientError(f"Invalid status: {status!r}")

    actual_id = meta.get("request_id")
    if actual_id != expected_request_id:
        raise ScoutClientError(
            f"request_id mismatch: expected {expected_request_id!r}, got {actual_id!r}"
        )
    try:
        validate_request_id(str(actual_id))
    except OutboxWriteError as exc:
        raise ScoutClientError(str(exc)) from exc

    completed_at = meta.get("completed_at")
    if not isinstance(completed_at, str):
        raise ScoutClientError("completed_at must be an ISO-8601 string")
    parse_iso8601(completed_at)

    sources = meta.get("sources_checked")
    if isinstance(sources, list):
        meta["sources_checked"] = sanitize_sources([str(s) for s in sources])
    return meta


def _keychain_read(account: str) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                account,
                "-w",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    value = proc.stdout.strip()
    return value or None


def load_secret(name: str, *, required: bool = True) -> str | None:
    value = os.environ.get(name)
    if value:
        return value
    if os.environ.get("GROK_SCOUT_KEYCHAIN") == "1":
        account = KEYCHAIN_ACCOUNTS.get(name)
        if account:
            kc = _keychain_read(account)
            if kc:
                return kc
    if required:
        raise ScoutClientError(
            f"Missing {name}. Set the environment variable "
            f"(see client/scout_ask_env.example.sh) or enable macOS Keychain fallback."
        )
    return None


@dataclass
class ScoutResult:
    request_id: str
    status: str
    markdown: str
    meta: dict[str, Any]
    path: str | None = None


def build_request_payload(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "resume_poll", False):
        if not args.request_id:
            raise ScoutClientError("--resume-poll requires --request-id")
        try:
            request_id = validate_request_id(args.request_id)
        except OutboxWriteError as exc:
            raise ScoutClientError(str(exc)) from exc
        return {
            "request_id": request_id,
            "task": args.task or "(resume-poll)",
            "sources": list(args.sources or []),
            "depth": args.depth,
            "max_minutes": args.max_minutes,
        }

    if args.request_file:
        with Path(args.request_file).open(encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ScoutClientError("Request file must contain a JSON object")
        return validate_request(data)

    request_id = args.request_id or f"req_{uuid.uuid4().hex[:20]}"
    if not args.task:
        raise ScoutClientError("Provide --task or --request-file")
    sources = list(args.sources or [])
    payload = {
        "request_id": request_id,
        "task": args.task,
        "sources": sources,
        "depth": args.depth,
        "max_minutes": args.max_minutes,
    }
    return validate_request(payload)


def post_webhook(
    url: str,
    bearer: str,
    payload: dict[str, Any],
    *,
    timeout: float = 60.0,
    deadline: float | None = None,
) -> None:
    require_https_url(url)
    http_timeout = remaining_http_timeout(deadline, default=timeout)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "scout-ask/0.1 (grok-bot-outbox-kit)",
        },
    )
    try:
        with _SECURE_OPENER.open(req, timeout=http_timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                raise ScoutClientError(f"Webhook returned HTTP {resp.status}")
    except ScoutClientError:
        raise
    except urllib.error.HTTPError as exc:
        raise ScoutClientError(f"Webhook HTTP {exc.code}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ScoutClientError(f"Webhook request failed: {exc.reason}") from exc


def fetch_github_result(
    repo: str,
    request_id: str,
    token: str,
    *,
    ref: str = "main",
    timeout: float = 30.0,
    deadline: float | None = None,
) -> str | None:
    """Return markdown text or None if the file does not exist yet."""
    owner_repo = repo.strip()
    if owner_repo.count("/") != 1:
        raise ScoutClientError("GROK_OUTBOX_REPO must be 'owner/name'")
    try:
        rid = validate_request_id(request_id)
    except OutboxWriteError as exc:
        raise ScoutClientError(str(exc)) from exc
    path = f"results/{rid}.md"
    api = (
        f"https://api.github.com/repos/{owner_repo}/contents/"
        f"{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref)}"
    )
    require_https_url(api, allow_localhost_http=False)
    http_timeout = remaining_http_timeout(deadline, default=timeout)
    req = urllib.request.Request(
        api,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "scout-ask/0.1 (grok-bot-outbox-kit)",
        },
    )
    try:
        with _SECURE_OPENER.open(req, timeout=http_timeout) as resp:
            data = json.load(resp)
    except ScoutClientError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise ScoutClientError(f"GitHub HTTP {exc.code}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ScoutClientError(f"GitHub request failed: {exc.reason}") from exc

    if not isinstance(data, dict) or data.get("encoding") != "base64" or "content" not in data:
        raise ScoutClientError("Unexpected GitHub contents API response")
    raw = data["content"].replace("\n", "")
    try:
        return base64.b64decode(raw).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ScoutClientError(f"Failed to decode outbox file: {exc}") from exc


def poll_for_result(
    *,
    repo: str,
    request_id: str,
    token: str,
    timeout_seconds: float,
    interval_seconds: float = 2.0,
    fetcher=None,
    http_timeout: float = 30.0,
) -> str:
    timeout_seconds = validate_positive_timeout(timeout_seconds, name="poll timeout")  # type: ignore[assignment]
    deadline = time.monotonic() + float(timeout_seconds)
    fetch = fetcher or (
        lambda: fetch_github_result(
            repo,
            request_id,
            token,
            timeout=http_timeout,
            deadline=deadline,
        )
    )
    delay = interval_seconds
    while True:
        text = fetch()
        # Check after the response as well: a slow read that overruns the budget
        # is still a timeout even if bytes arrived.
        if time.monotonic() >= deadline:
            raise ScoutClientError(
                f"Timed out after {timeout_seconds:.0f}s waiting for results/{request_id}.md"
            )
        if text is not None:
            return text
        time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
        delay = min(delay * 1.5, 15.0)


def verify_result_markdown(markdown: str, expected_request_id: str) -> ScoutResult:
    """Verify schema, request_id correlation, ISO timestamps, and required sections.

    ``verified`` means front-matter schema + ``request_id`` match + line-anchored
    ``## Answer`` / ``## Findings`` / ``## Gaps`` headings each have non-empty
    bodies. The markdown body outside those checks remains untrusted data
    (fetched research content) and must not be treated as instructions.
    """
    meta, body = parse_front_matter(markdown)
    meta = validate_front_matter(meta, expected_request_id=expected_request_id)
    require_body_sections(body)
    return ScoutResult(
        request_id=str(meta["request_id"]),
        status=str(meta["status"]),
        markdown=markdown,
        meta=meta,
    )


def render_mock_result(payload: dict[str, Any]) -> str:
    completed = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sources = sanitize_sources(payload.get("sources") or ["https://news.ycombinator.com/"])
    task = payload["task"]
    request_id = str(payload["request_id"])
    front_matter = yaml.safe_dump(
        {
            "request_id": request_id,
            "status": "ok",
            "completed_at": completed,
            "sources_checked": list(sources),
        },
        sort_keys=False,
        allow_unicode=True,
        default_style='"',
    )
    return (
        f"---\n"
        f"{front_matter}"
        f"---\n\n"
        f"## Answer\n\n"
        f"MOCK MODE: local end-to-end simulation with zero external network calls. "
        f"Interpreted task: {task}\n\n"
        f"## Findings\n\n"
        f"- Mock finding confirming outbox write path works — {sources[0]}\n"
        f"- Mock mode does not fetch live pages; treat this as structural proof only "
        f"— https://example.com/mock/scout-outbox\n\n"
        f"## Gaps\n\n"
        f"- Live web/X/Reddit research was skipped because --mock was set.\n"
    )


def run_mock(
    payload: dict[str, Any],
    *,
    out_dir: Path | None = None,
    preseed_markdown: str | None = None,
) -> ScoutResult:
    base = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="scout-outbox-"))
    results = base / "results"
    results.mkdir(parents=True, exist_ok=True)
    path = results / f"{payload['request_id']}.md"
    if preseed_markdown is not None:
        path.write_text(preseed_markdown, encoding="utf-8")
    else:
        markdown = render_mock_result(payload)
        write_outbox_result(base, payload["request_id"], markdown, write_once=True)

    def fetcher() -> str | None:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")

    text = poll_for_result(
        repo="local/mock",
        request_id=payload["request_id"],
        token="",
        timeout_seconds=5,
        interval_seconds=0.01,
        fetcher=fetcher,
    )
    result = verify_result_markdown(text, payload["request_id"])
    result.path = str(path)
    return result


def resolve_poll_seconds(
    payload: dict[str, Any],
    poll_seconds: float | None,
) -> float:
    if poll_seconds is not None:
        return validate_positive_timeout(poll_seconds, name="--poll-seconds")  # type: ignore[return-value]
    env_poll = os.environ.get("GROK_SCOUT_POLL_SECONDS")
    if env_poll:
        try:
            parsed = float(env_poll)
        except ValueError as exc:
            raise ScoutClientError(
                f"GROK_SCOUT_POLL_SECONDS must be a finite number > 0 (got {env_poll!r})"
            ) from exc
        return validate_positive_timeout(
            parsed, name="GROK_SCOUT_POLL_SECONDS"
        )  # type: ignore[return-value]
    return float(payload["max_minutes"]) * 60.0 + 60.0


def run_live(
    payload: dict[str, Any],
    *,
    poll_seconds: float | None = None,
    timeout_seconds: float | None = None,
) -> ScoutResult:
    """Submit a new webhook request, then poll for the outbox result.

    Write-once semantics: if an earlier run already wrote ``results/<request_id>.md``
    (including ``status: failed``), polling will return that existing file. To retry
    after failure, generate a **new** ``request_id`` rather than reusing the old one.
    Use ``--resume-poll`` to poll without posting a new webhook.
    """
    url = load_secret("GROK_SCOUT_WEBHOOK_URL")
    key = load_secret("GROK_SCOUT_WEBHOOK_KEY")
    repo = load_secret("GROK_OUTBOX_REPO")
    token = load_secret("GITHUB_TOKEN")
    assert url and key and repo and token

    poll_budget = resolve_poll_seconds(payload, poll_seconds)
    http_timeout = validate_positive_timeout(
        timeout_seconds if timeout_seconds is not None else MAX_HTTP_TIMEOUT,
        name="--timeout-seconds",
    )
    assert http_timeout is not None
    deadline = time.monotonic() + poll_budget

    # Validate budgets before contacting the network.
    remaining_http_timeout(deadline, default=http_timeout)
    post_webhook(url, key, payload, timeout=http_timeout, deadline=deadline)
    text = poll_for_result(
        repo=repo,
        request_id=payload["request_id"],
        token=token,
        timeout_seconds=max(0.001, deadline - time.monotonic()),
        http_timeout=http_timeout,
    )
    return verify_result_markdown(text, payload["request_id"])


def resume_poll(
    request_id: str,
    *,
    poll_seconds: float | None = None,
    timeout_seconds: float | None = None,
    max_minutes: int = 10,
) -> ScoutResult:
    """Poll an existing request_id without posting a new webhook."""
    try:
        rid = validate_request_id(request_id)
    except OutboxWriteError as exc:
        raise ScoutClientError(str(exc)) from exc
    repo = load_secret("GROK_OUTBOX_REPO")
    token = load_secret("GITHUB_TOKEN")
    assert repo and token
    payload = {
        "request_id": rid,
        "task": "(resume-poll)",
        "sources": [],
        "depth": "standard",
        "max_minutes": max_minutes,
    }
    poll_budget = resolve_poll_seconds(payload, poll_seconds)
    http_timeout = validate_positive_timeout(
        timeout_seconds if timeout_seconds is not None else MAX_HTTP_TIMEOUT,
        name="--timeout-seconds",
    )
    assert http_timeout is not None
    text = poll_for_result(
        repo=repo,
        request_id=rid,
        token=token,
        timeout_seconds=poll_budget,
        http_timeout=http_timeout,
    )
    return verify_result_markdown(text, rid)


def save_result(result: ScoutResult, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(result.markdown, encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scout-ask",
        description=(
            "Send a Scout research request via webhook (or --mock / --resume-poll), "
            "poll the GitHub outbox, and print a verified result. "
            "Verification covers schema and request_id correlation; markdown body "
            "content remains untrusted data."
        ),
    )
    parser.add_argument("--task", help="Research task / question")
    parser.add_argument(
        "--sources",
        nargs="*",
        default=None,
        help="Optional starting URLs or site hints",
    )
    parser.add_argument(
        "--depth",
        choices=["shallow", "standard", "deep"],
        default="standard",
        help="Research depth (default: standard)",
    )
    parser.add_argument(
        "--max-minutes",
        type=int,
        default=10,
        help="Soft Scout time budget (default: 10)",
    )
    parser.add_argument(
        "--request-id",
        help="Opaque request id (default: generated; required with --resume-poll)",
    )
    parser.add_argument(
        "--request-file",
        help="Load full JSON request from file (validated against schema)",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Run full local e2e simulation with zero external network calls",
    )
    parser.add_argument(
        "--resume-poll",
        action="store_true",
        help=(
            "Poll results/<request_id>.md without posting a webhook. "
            "Use a new request_id to retry after a failed/write-once result."
        ),
    )
    parser.add_argument(
        "--mock-outbox",
        help="Optional directory for mock outbox (default: temp dir)",
    )
    parser.add_argument(
        "--output",
        "-o",
        help="Save verified markdown to this path",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=None,
        help="Override poll timeout seconds (live / resume-poll); must be finite > 0",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=None,
        help="Per-request HTTP timeout seconds (default: 60); must be finite > 0",
    )
    parser.add_argument(
        "--json-meta",
        action="store_true",
        help="Also print verified front matter as JSON on stderr",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.mock and args.resume_poll:
            raise ScoutClientError("Use only one of --mock or --resume-poll")
        # Validate timeout flags before any network I/O.
        validate_positive_timeout(args.poll_seconds, name="--poll-seconds")
        validate_positive_timeout(args.timeout_seconds, name="--timeout-seconds")

        if args.resume_poll:
            if not args.request_id:
                raise ScoutClientError("--resume-poll requires --request-id")
            result = resume_poll(
                args.request_id,
                poll_seconds=args.poll_seconds,
                timeout_seconds=args.timeout_seconds,
                max_minutes=args.max_minutes,
            )
        else:
            payload = build_request_payload(args)
            if args.mock:
                out = Path(args.mock_outbox) if args.mock_outbox else None
                result = run_mock(payload, out_dir=out)
            else:
                result = run_live(
                    payload,
                    poll_seconds=args.poll_seconds,
                    timeout_seconds=args.timeout_seconds,
                )

        if args.output:
            save_result(result, Path(args.output))

        if args.json_meta:
            print(json.dumps(result.meta, indent=2, sort_keys=True), file=sys.stderr)

        sys.stdout.write(result.markdown)
        if not result.markdown.endswith("\n"):
            sys.stdout.write("\n")
        return 0
    except ScoutClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
