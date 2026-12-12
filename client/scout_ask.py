#!/usr/bin/env python3
"""scout-ask: validate, trigger, poll, and verify Scout outbox results."""

from __future__ import annotations

import argparse
import base64
import json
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

FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
VALID_STATUSES = frozenset({"ok", "partial", "blocked", "login_required", "failed"})
KEYCHAIN_SERVICE = "grok-bot-outbox-kit"
KEYCHAIN_ACCOUNTS = {
    "GROK_SCOUT_WEBHOOK_URL": "grok-scout-webhook-url",
    "GROK_SCOUT_WEBHOOK_KEY": "grok-scout-webhook-key",
    "GROK_OUTBOX_REPO": "grok-outbox-repo",
    "GITHUB_TOKEN": "github-token",
}


class ScoutClientError(Exception):
    """User-facing client error."""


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


def load_json_schema(name: str) -> dict[str, Any]:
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


def validate_request(payload: dict[str, Any]) -> dict[str, Any]:
    schema = load_json_schema("request.schema.json")
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
    if errors:
        messages = "; ".join(
            f"{'/'.join(str(p) for p in err.path) or '<root>'}: {err.message}" for err in errors
        )
        raise ScoutClientError(f"Request validation failed: {messages}")
    # Apply schema defaults for omitted optional fields.
    normalized = {
        "request_id": payload["request_id"],
        "task": payload["task"],
        "sources": list(payload.get("sources", [])),
        "depth": payload.get("depth", "standard"),
        "max_minutes": int(payload.get("max_minutes", 10)),
    }
    validator.validate(normalized)
    return normalized


def _json_safe(value: Any) -> Any:
    """Normalize YAML-parsed values so JSON Schema sees JSON-compatible types."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


def parse_front_matter(markdown: str) -> tuple[dict[str, Any], str]:
    match = FRONT_MATTER_RE.match(markdown)
    if not match:
        raise ScoutClientError("Result is missing YAML front matter delimited by ---")
    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ScoutClientError(f"Invalid YAML front matter: {exc}") from exc
    if not isinstance(meta, dict):
        raise ScoutClientError("Front matter must be a YAML mapping")
    body = markdown[match.end() :]
    return _json_safe(meta), body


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


def post_webhook(url: str, bearer: str, payload: dict[str, Any], *, timeout: float = 60.0) -> None:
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                raise ScoutClientError(f"Webhook returned HTTP {resp.status}")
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
) -> str | None:
    """Return markdown text or None if the file does not exist yet."""
    owner_repo = repo.strip()
    if owner_repo.count("/") != 1:
        raise ScoutClientError("GROK_OUTBOX_REPO must be 'owner/name'")
    path = f"results/{request_id}.md"
    api = (
        f"https://api.github.com/repos/{owner_repo}/contents/"
        f"{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref)}"
    )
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
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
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
) -> str:
    fetch = fetcher or (
        lambda: fetch_github_result(repo, request_id, token)
    )
    deadline = time.monotonic() + timeout_seconds
    delay = interval_seconds
    while True:
        text = fetch()
        if text is not None:
            return text
        if time.monotonic() >= deadline:
            raise ScoutClientError(
                f"Timed out after {timeout_seconds:.0f}s waiting for results/{request_id}.md"
            )
        time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
        delay = min(delay * 1.5, 15.0)


def verify_result_markdown(markdown: str, expected_request_id: str) -> ScoutResult:
    meta, _body = parse_front_matter(markdown)
    meta = validate_front_matter(meta, expected_request_id=expected_request_id)
    return ScoutResult(
        request_id=str(meta["request_id"]),
        status=str(meta["status"]),
        markdown=markdown,
        meta=meta,
    )


def render_mock_result(payload: dict[str, Any]) -> str:
    completed = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sources = payload.get("sources") or ["https://news.ycombinator.com/"]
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


def run_mock(payload: dict[str, Any], *, out_dir: Path | None = None) -> ScoutResult:
    base = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="scout-outbox-"))
    results = base / "results"
    results.mkdir(parents=True, exist_ok=True)
    path = results / f"{payload['request_id']}.md"
    markdown = render_mock_result(payload)
    path.write_text(markdown, encoding="utf-8")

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


def run_live(payload: dict[str, Any], *, poll_seconds: float | None = None) -> ScoutResult:
    url = load_secret("GROK_SCOUT_WEBHOOK_URL")
    key = load_secret("GROK_SCOUT_WEBHOOK_KEY")
    repo = load_secret("GROK_OUTBOX_REPO")
    token = load_secret("GITHUB_TOKEN")
    assert url and key and repo and token

    post_webhook(url, key, payload)
    timeout = poll_seconds
    if timeout is None:
        env_poll = os.environ.get("GROK_SCOUT_POLL_SECONDS")
        if env_poll:
            timeout = float(env_poll)
        else:
            timeout = float(payload["max_minutes"]) * 60.0 + 60.0

    text = poll_for_result(
        repo=repo,
        request_id=payload["request_id"],
        token=token,
        timeout_seconds=timeout,
    )
    return verify_result_markdown(text, payload["request_id"])


def save_result(result: ScoutResult, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(result.markdown, encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scout-ask",
        description=(
            "Send a Scout research request via webhook (or --mock), "
            "poll the GitHub outbox, and print a verified result."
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
        help="Opaque request id (default: generated)",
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
        help="Override poll timeout seconds (live mode)",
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
        payload = build_request_payload(args)
        if args.mock:
            out = Path(args.mock_outbox) if args.mock_outbox else None
            result = run_mock(payload, out_dir=out)
        else:
            result = run_live(payload, poll_seconds=args.poll_seconds)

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
