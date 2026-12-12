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
from pathlib import Path

# Python ``$`` matches before a trailing newline; use ``\A...\Z`` so ``"id\\n"`` fails.
REQUEST_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{7,127}\Z")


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


def results_dir(outbox_root: Path) -> Path:
    return (outbox_root / "results").resolve()


def outbox_result_path(outbox_root: Path, request_id: str) -> Path:
    """Return ``results/<request_id>.md`` resolved under ``outbox_root``, or raise."""
    rid = validate_request_id(request_id)
    root = Path(outbox_root).resolve()
    target = (root / "results" / f"{rid}.md").resolve()
    allowed = results_dir(root)
    try:
        target.relative_to(allowed)
    except ValueError as exc:
        raise OutboxWriteError(
            f"refusing path outside results/: {target} (allowed under {allowed})"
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

    When ``write_once`` is true (default), refuse if the file already exists so a
    retry of a ``failed``/``partial`` run cannot silently overwrite; clients should
    generate a new ``request_id`` instead.
    """
    path = outbox_result_path(outbox_root, request_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if write_once and path.exists():
        raise OutboxWriteError(
            f"write-once violation: {path} already exists; "
            "use a new request_id to retry"
        )

    data = markdown if markdown.endswith("\n") else markdown + "\n"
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
