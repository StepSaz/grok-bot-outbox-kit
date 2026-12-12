#!/usr/bin/env python3
"""Atomic write-once helper for Scout outbox results under results/<request_id>.md.

GitHub ``contents: write`` tokens are repository-scoped, not path-scoped. Prompt text
alone cannot enforce the write boundary. Operators and routines MUST validate
``request_id`` with this module (or equivalent) before constructing the outbox path,
and MUST use write-once semantics so retries of a failed run use a new ``request_id``.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import urllib.parse
from pathlib import Path

# Python ``$`` matches before a trailing newline; use ``\A...\Z`` so ``"id\\n"`` fails.
REQUEST_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{7,127}\Z")
# Approximate URL finder for sanitizing query secrets already present in markdown.
_MARKDOWN_URL_RE = re.compile(r"https?://[^\s<>\]\)\"']+")
SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "auth",
        "authorization",
        "api_key",
        "apikey",
        "key",
        "sig",
        "signature",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "awsaccesskeyid",
        "password",
        "secret",
        "client_secret",
        "refresh_token",
        "id_token",
        "session",
        "sessionid",
    }
)


class OutboxWriteError(ValueError):
    """Invalid request_id or outbox write policy violation."""


def validate_request_id(request_id: str) -> str:
    if not isinstance(request_id, str):
        raise OutboxWriteError("request_id must be a string")
    if not REQUEST_ID_RE.match(request_id):
        raise OutboxWriteError(
            "invalid request_id: must be 8–128 chars [A-Za-z0-9._-], "
            "no whitespace/newlines (validated with \\A...\\Z)"
        )
    return request_id


def sanitize_url(value: str) -> str:
    """Strip sensitive query parameters and fragments from http(s) URLs."""
    text = value.strip()
    if not text:
        return text
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in {"http", "https"}:
        # Non-URL hints (plain site names) pass through unchanged.
        return text
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    cleaned = [
        (k, v)
        for k, v in query
        if k.lower() not in SENSITIVE_QUERY_KEYS and not k.lower().startswith("x-amz-")
    ]
    return urllib.parse.urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            urllib.parse.urlencode(cleaned),
            "",  # drop fragments
        )
    )


def sanitize_sources(sources: list[str]) -> list[str]:
    return [sanitize_url(s) for s in sources]


def sanitize_markdown_urls(markdown: str) -> str:
    """Rewrite http(s) URLs in markdown so secret query params are not committed."""

    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        # Trim trailing markdown punctuation that is not part of the URL.
        trailing = ""
        while raw and raw[-1] in ".,;:!?":
            trailing = raw[-1] + trailing
            raw = raw[:-1]
        return sanitize_url(raw) + trailing

    return _MARKDOWN_URL_RE.sub(_replace, markdown)


def results_dir(outbox_root: Path) -> Path:
    """Return the real ``results/`` directory under ``outbox_root``, refusing symlinks."""
    root = Path(outbox_root).resolve()
    results = root / "results"
    if results.is_symlink():
        raise OutboxWriteError(
            f"refusing symlinked results/ directory: {results} -> {os.readlink(results)}"
        )
    if results.exists() and not results.is_dir():
        raise OutboxWriteError(f"results path is not a directory: {results}")
    results.mkdir(parents=True, exist_ok=True)
    # Re-check after mkdir in case of a race that planted a symlink.
    if results.is_symlink():
        raise OutboxWriteError(
            f"refusing symlinked results/ directory: {results} -> {os.readlink(results)}"
        )
    resolved = results.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise OutboxWriteError(
            f"refusing results/ outside outbox root: {resolved} (root {root})"
        ) from exc
    return resolved


def outbox_result_path(outbox_root: Path, request_id: str) -> Path:
    """Return ``results/<request_id>.md`` under ``outbox_root``, or raise."""
    rid = validate_request_id(request_id)
    root = Path(outbox_root).resolve()
    allowed = results_dir(root)
    # Build the target under the verified real results directory (no symlink hops).
    target = allowed / f"{rid}.md"
    if target.is_symlink():
        raise OutboxWriteError(
            f"refusing symlinked outbox target: {target} -> {os.readlink(target)}"
        )
    # Lexical + resolve containment: even if a non-symlink oddity appears, stay inside.
    resolved_target = target.resolve()
    try:
        resolved_target.relative_to(allowed)
    except ValueError as exc:
        raise OutboxWriteError(
            f"refusing path outside results/: {resolved_target} (allowed under {allowed})"
        ) from exc
    if target.name != f"{rid}.md":
        raise OutboxWriteError("refusing unexpected outbox filename")
    return target


def write_outbox_result(
    outbox_root: Path,
    request_id: str,
    markdown: str,
    *,
    write_once: bool = True,
) -> Path:
    """Atomically write ``results/<request_id>.md``.

    When ``write_once`` is true (default), create the destination exclusively via
    ``os.link`` so a concurrent writer cannot overwrite through a TOCTOU race on
    ``exists()`` + ``os.replace()``. Retries of a ``failed``/``partial`` run must
    use a new ``request_id``.
    """
    path = outbox_result_path(outbox_root, request_id)
    data = sanitize_markdown_urls(markdown)
    if not data.endswith("\n"):
        data += "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if write_once:
            # Hard-link publish is atomic and fails with EEXIST if the name is taken.
            try:
                os.link(tmp_path, path)
            except FileExistsError as exc:
                raise OutboxWriteError(
                    f"write-once violation: {path} already exists; "
                    "use a new request_id to retry"
                ) from exc
            tmp_path.unlink(missing_ok=True)
        else:
            if path.is_symlink():
                raise OutboxWriteError(
                    f"refusing to overwrite through symlink target: {path}"
                )
            os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate request_id and atomically write results/<request_id>.md"
    )
    parser.add_argument("--outbox-root", required=True, help="Outbox repository root")
    parser.add_argument("--request-id", required=True)
    parser.add_argument(
        "--file",
        required=True,
        help="Markdown file to write (must include YAML front matter)",
    )
    parser.add_argument(
        "--allow-overwrite",
        action="store_true",
        help="Disable write-once (not recommended)",
    )
    args = parser.parse_args(argv)
    try:
        markdown = Path(args.file).read_text(encoding="utf-8")
        path = write_outbox_result(
            Path(args.outbox_root),
            args.request_id,
            markdown,
            write_once=not args.allow_overwrite,
        )
    except (OSError, OutboxWriteError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
