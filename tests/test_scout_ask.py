"""Tests for scout-ask client validation, verification, mock e2e, and error statuses."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

import pytest

from client import outbox_write, scout_ask

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_REQUEST = ROOT / "examples" / "sample-request.json"
SAMPLE_RESULT = ROOT / "examples" / "sample-result.md"


def _valid_request(**overrides):
    data = {
        "request_id": "req_test_abcdef01",
        "task": "Example research task",
        "sources": ["https://news.ycombinator.com/"],
        "depth": "standard",
        "max_minutes": 5,
    }
    data.update(overrides)
    return data


def _result_md(
    request_id: str = "req_status_check_01",
    status: str = "ok",
    completed_at: str = "2026-12-12T15:00:00Z",
    body: str | None = None,
) -> str:
    if body is None:
        body = (
            "## Answer\n\nstatus probe\n\n"
            "## Findings\n\n- note — https://example.com/\n\n"
            "## Gaps\n\nnone\n"
        )
    return (
        "---\n"
        f"request_id: {request_id}\n"
        f"status: {status}\n"
        f"completed_at: {completed_at}\n"
        "sources_checked:\n"
        "  - https://example.com/\n"
        "---\n\n"
        f"{body}"
    )


def test_validate_request_accepts_sample_file():
    payload = json.loads(SAMPLE_REQUEST.read_text(encoding="utf-8"))
    normalized = scout_ask.validate_request(payload)
    assert normalized["request_id"] == payload["request_id"]
    assert normalized["depth"] == "standard"


def test_validate_request_applies_defaults():
    normalized = scout_ask.validate_request(
        {"request_id": "req_test_defaults1", "task": "Hello"}
    )
    assert normalized["sources"] == []
    assert normalized["depth"] == "standard"
    assert normalized["max_minutes"] == 10


def test_validate_request_rejects_bad_id_and_depth():
    with pytest.raises(scout_ask.ScoutClientError, match="Request validation failed"):
        scout_ask.validate_request({"request_id": "bad", "task": "x"})
    with pytest.raises(scout_ask.ScoutClientError, match="Request validation failed"):
        scout_ask.validate_request(
            {"request_id": "req_test_baddepth1", "task": "x", "depth": "extreme"}
        )


def test_validate_request_rejects_trailing_newline_request_id():
    with pytest.raises(scout_ask.ScoutClientError):
        scout_ask.validate_request(
            {"request_id": "req_newline_id01\n", "task": "x"}
        )
    with pytest.raises(outbox_write.OutboxWriteError):
        outbox_write.validate_request_id("req_newline_id01\n")


def test_parse_and_validate_sample_front_matter():
    text = SAMPLE_RESULT.read_text(encoding="utf-8")
    meta, body = scout_ask.parse_front_matter(text)
    validated = scout_ask.validate_front_matter(
        meta, expected_request_id="req_20261212_hn_demo_01"
    )
    assert validated["status"] == "ok"
    assert "example.com/tech/sample-open-source-kit" in text
    assert "## Answer" in body
    assert "## Findings" in body
    assert "## Gaps" in body
    result = scout_ask.verify_result_markdown(text, "req_20261212_hn_demo_01")
    assert result.status == "ok"


def test_request_id_mismatch_rejected():
    text = SAMPLE_RESULT.read_text(encoding="utf-8")
    meta, _ = scout_ask.parse_front_matter(text)
    with pytest.raises(scout_ask.ScoutClientError, match="request_id mismatch"):
        scout_ask.validate_front_matter(meta, expected_request_id="req_other_id_9999")


@pytest.mark.parametrize(
    "status",
    ["ok", "partial", "blocked", "login_required", "failed"],
)
def test_error_and_success_statuses_accepted(status):
    result = scout_ask.verify_result_markdown(
        _result_md(status=status), "req_status_check_01"
    )
    assert result.status == status


def test_invalid_status_rejected():
    with pytest.raises(scout_ask.ScoutClientError, match="Front matter validation failed"):
        scout_ask.verify_result_markdown(
            _result_md(request_id="req_status_check_02", status="weird"),
            "req_status_check_02",
        )


def test_missing_front_matter_rejected():
    with pytest.raises(scout_ask.ScoutClientError, match="missing YAML front matter"):
        scout_ask.parse_front_matter("## Answer\n\nno front matter\n")


def test_front_matter_closing_fence_must_be_own_line():
    bad = (
        "---\n"
        "request_id: req_fence_check_01\n"
        "status: ok\n"
        "completed_at: 2026-12-12T15:00:00Z\n"
        "sources_checked: []\n"
        "---suffix\n\n## Answer\n\nx\n"
    )
    with pytest.raises(scout_ask.ScoutClientError, match="missing YAML front matter"):
        scout_ask.parse_front_matter(bad)


def test_verify_rejects_missing_sections_and_bad_completed_at():
    missing = _result_md(body="## Answer\n\nonly answer\n")
    with pytest.raises(scout_ask.ScoutClientError, match="missing required sections"):
        scout_ask.verify_result_markdown(missing, "req_status_check_01")

    empty = (
        "---\n"
        "request_id: req_status_check_01\n"
        "status: ok\n"
        "completed_at: 2026-12-12T15:00:00Z\n"
        "sources_checked: []\n"
        "---\n\n"
    )
    with pytest.raises(scout_ask.ScoutClientError, match="empty"):
        scout_ask.verify_result_markdown(empty, "req_status_check_01")

    bad_time = _result_md(completed_at="not-a-timestamp")
    with pytest.raises(scout_ask.ScoutClientError, match="ISO-8601"):
        scout_ask.verify_result_markdown(bad_time, "req_status_check_01")


def test_verify_requires_line_anchored_sections_with_bodies():
    # Substring mentions must not satisfy required headings.
    substring_only = _result_md(
        body=(
            "See ## Answer in the docs.\n\n"
            "Also ## Findings and ## Gaps somewhere.\n"
        )
    )
    with pytest.raises(scout_ask.ScoutClientError, match="missing required sections"):
        scout_ask.verify_result_markdown(substring_only, "req_status_check_01")

    empty_findings = _result_md(
        body=("## Answer\n\nok\n\n## Findings\n\n## Gaps\n\nnone\n")
    )
    with pytest.raises(scout_ask.ScoutClientError, match="## Findings has empty body"):
        scout_ask.verify_result_markdown(empty_findings, "req_status_check_01")


def test_verify_rejects_naive_yaml_datetime():
    # Unquoted YAML timestamp without offset parses as naive datetime.
    naive = (
        "---\n"
        "request_id: req_status_check_01\n"
        "status: ok\n"
        "completed_at: 2026-12-12T15:00:00\n"
        "sources_checked:\n"
        "  - https://example.com/\n"
        "---\n\n"
        "## Answer\n\nx\n\n## Findings\n\n- y — https://example.com/\n\n## Gaps\n\nnone\n"
    )
    with pytest.raises(scout_ask.ScoutClientError, match="timezone|naive"):
        scout_ask.verify_result_markdown(naive, "req_status_check_01")


def test_sanitize_url_strips_sensitive_query_params():
    dirty = (
        "https://example.com/path?token=secret&keep=1&X-Amz-Signature=abc&sig=x#frag"
    )
    clean = scout_ask.sanitize_url(dirty)
    assert "token=" not in clean
    assert "sig=" not in clean
    assert "X-Amz-Signature" not in clean
    assert "keep=1" in clean
    assert "#frag" not in clean


def test_require_https_and_reject_redirect_handler():
    scout_ask.require_https_url("https://example.com/hook")
    scout_ask.require_https_url("http://localhost:8080/hook")
    with pytest.raises(scout_ask.ScoutClientError, match="https"):
        scout_ask.require_https_url("http://evil.example/hook")
    handler = scout_ask._NoRedirectHandler()
    with pytest.raises(scout_ask.ScoutClientError, match="redirect"):
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/")


def test_redirect_error_strips_query_and_fragment_from_location():
    handler = scout_ask._NoRedirectHandler()
    dirty = "https://evil.example/cb?token=supersecret&sig=abc#frag"
    with pytest.raises(scout_ask.ScoutClientError) as excinfo:
        handler.redirect_request(None, None, 302, "Found", {}, dirty)
    message = str(excinfo.value)
    assert "supersecret" not in message
    assert "token=" not in message
    assert "sig=" not in message
    assert "#frag" not in message
    assert "https://evil.example/cb" in message


def test_validate_positive_timeout_rejects_nan_inf_nonpositive():
    with pytest.raises(scout_ask.ScoutClientError):
        scout_ask.validate_positive_timeout(float("nan"), name="--poll-seconds")
    with pytest.raises(scout_ask.ScoutClientError):
        scout_ask.validate_positive_timeout(math.inf, name="--timeout-seconds")
    with pytest.raises(scout_ask.ScoutClientError):
        scout_ask.validate_positive_timeout(0, name="--poll-seconds")
    with pytest.raises(scout_ask.ScoutClientError):
        scout_ask.validate_positive_timeout(-1, name="--poll-seconds")
    assert scout_ask.validate_positive_timeout(1.5, name="x") == 1.5


def test_cli_rejects_bad_poll_seconds_before_network(capsys):
    code = scout_ask.main(
        ["--task", "x", "--request-id", "req_poll_bad_00001", "--poll-seconds", "nan"]
    )
    assert code == 2
    assert "poll-seconds" in capsys.readouterr().err.lower()


def test_mock_end_to_end(tmp_path, capsys):
    outbox = tmp_path / "outbox"
    code = scout_ask.main(
        [
            "--mock",
            "--mock-outbox",
            str(outbox),
            "--request-id",
            "req_mock_e2e_00001",
            "--task",
            "Mock HN theme summary",
            "--sources",
            "https://news.ycombinator.com/",
            "--json-meta",
        ]
    )
    assert code == 0
    captured = capsys.readouterr()
    assert "MOCK MODE" in captured.out
    assert "req_mock_e2e_00001" in captured.out
    assert "## Findings" in captured.out
    meta = json.loads(captured.err)
    assert meta["request_id"] == "req_mock_e2e_00001"
    assert meta["status"] == "ok"
    written = outbox / "results" / "req_mock_e2e_00001.md"
    assert written.is_file()


def test_mock_saves_output_file(tmp_path):
    outbox = tmp_path / "outbox"
    dest = tmp_path / "saved.md"
    code = scout_ask.main(
        [
            "--mock",
            "--mock-outbox",
            str(outbox),
            "--task",
            "Save me",
            "--request-id",
            "req_mock_save_00001",
            "-o",
            str(dest),
        ]
    )
    assert code == 0
    assert dest.is_file()
    assert "req_mock_save_00001" in dest.read_text(encoding="utf-8")


def test_build_request_payload_from_file():
    ns = scout_ask.build_parser().parse_args(["--request-file", str(SAMPLE_REQUEST)])
    payload = scout_ask.build_request_payload(ns)
    assert payload["request_id"].startswith("req_")


def test_run_mock_rejects_spoofed_file(tmp_path):
    """Preseed a spoofed outbox file and ensure mock polling rejects request_id mismatch."""
    payload = _valid_request(request_id="req_spoof_test_0001")
    spoofed = (
        "---\n"
        "request_id: req_other_spoofed_id\n"
        "status: ok\n"
        "completed_at: 2026-12-12T15:00:00Z\n"
        "sources_checked:\n"
        "  - https://example.com/\n"
        "---\n\n"
        "## Answer\n\nspoof\n\n"
        "## Findings\n\n- x — https://example.com/\n\n"
        "## Gaps\n\nnone\n"
    )
    with pytest.raises(scout_ask.ScoutClientError, match="request_id mismatch"):
        scout_ask.run_mock(payload, out_dir=tmp_path, preseed_markdown=spoofed)


def test_outbox_write_once_and_path_boundary(tmp_path):
    md = _result_md(request_id="req_write_once_001")
    path = outbox_write.write_outbox_result(tmp_path, "req_write_once_001", md)
    assert path.is_file()
    with pytest.raises(outbox_write.OutboxWriteError, match="write-once"):
        outbox_write.write_outbox_result(tmp_path, "req_write_once_001", md)
    with pytest.raises(outbox_write.OutboxWriteError):
        outbox_write.outbox_result_path(tmp_path, "../escape01")


def test_outbox_rejects_symlinked_results_and_target(tmp_path):
    real_results = tmp_path / "elsewhere"
    real_results.mkdir()
    linked = tmp_path / "results"
    linked.symlink_to(real_results)
    md = _result_md(request_id="req_symlink_dir_01")
    with pytest.raises(outbox_write.OutboxWriteError, match="symlinked results"):
        outbox_write.write_outbox_result(tmp_path, "req_symlink_dir_01", md)

    # Real results dir, but target path is a symlink escaping the outbox.
    clean_root = tmp_path / "clean"
    clean_root.mkdir()
    results = clean_root / "results"
    results.mkdir()
    escape = tmp_path / "escape_target.md"
    escape.write_text("nope\n", encoding="utf-8")
    target = results / "req_symlink_file01.md"
    target.symlink_to(escape)
    with pytest.raises(outbox_write.OutboxWriteError, match="symlinked outbox target"):
        outbox_write.write_outbox_result(
            clean_root, "req_symlink_file01", _result_md(request_id="req_symlink_file01")
        )


def test_outbox_write_sanitizes_secret_query_params(tmp_path):
    dirty = (
        "---\n"
        "request_id: req_sanitize_write1\n"
        "status: ok\n"
        "completed_at: 2026-12-12T15:00:00Z\n"
        "sources_checked:\n"
        "  - https://example.com/a?token=sekrit&keep=1\n"
        "---\n\n"
        "## Answer\n\nsee https://example.com/b?sig=abc&ok=1\n\n"
        "## Findings\n\n- note — https://example.com/c?key=leak\n\n"
        "## Gaps\n\nnone\n"
    )
    path = outbox_write.write_outbox_result(tmp_path, "req_sanitize_write1", dirty)
    text = path.read_text(encoding="utf-8")
    assert "sekrit" not in text
    assert "sig=abc" not in text
    assert "key=leak" not in text
    assert "keep=1" in text
    assert "ok=1" in text


def test_schema_patterns_are_ecma262_portable():
    request_schema = scout_ask.load_json_schema("request.schema.json")
    front_schema = scout_ask.load_json_schema("result-frontmatter.schema.json")
    assert request_schema["properties"]["request_id"]["pattern"].startswith("^")
    assert request_schema["properties"]["request_id"]["pattern"].endswith("$")
    assert "\\A" not in request_schema["properties"]["request_id"]["pattern"]
    assert front_schema["properties"]["request_id"]["pattern"].startswith("^")
    assert "\\A" not in front_schema["properties"]["request_id"]["pattern"]
    # Python path still rejects trailing newlines via \\A...\\Z.
    with pytest.raises(outbox_write.OutboxWriteError):
        outbox_write.validate_request_id("req_schema_nl_0001\n")


def test_poll_for_result_times_out_after_slow_response():
    calls = {"n": 0}

    def slow_fetch():
        calls["n"] += 1
        time.sleep(0.05)
        return "late markdown"

    with pytest.raises(scout_ask.ScoutClientError, match="Timed out"):
        scout_ask.poll_for_result(
            repo="local/mock",
            request_id="req_poll_slow_0001",
            token="",
            timeout_seconds=0.01,
            interval_seconds=0.01,
            fetcher=slow_fetch,
        )
    assert calls["n"] >= 1


def test_resolve_poll_seconds_rejects_non_numeric_env(monkeypatch):
    monkeypatch.setenv("GROK_SCOUT_POLL_SECONDS", "not-a-number")
    with pytest.raises(scout_ask.ScoutClientError, match="GROK_SCOUT_POLL_SECONDS"):
        scout_ask.resolve_poll_seconds(
            {"max_minutes": 1, "request_id": "req_env_poll_00001"}, None
        )


def test_mock_preserves_numeric_request_id_and_colon_source(tmp_path):
    outbox = tmp_path / "outbox"
    code = scout_ask.main(
        [
            "--mock",
            "--mock-outbox",
            str(outbox),
            "--request-id",
            "12345678",
            "--task",
            "Numeric id probe",
            "--sources",
            "example: hints",
        ]
    )
    assert code == 0
    written = (outbox / "results" / "12345678.md").read_text(encoding="utf-8")
    result = scout_ask.verify_result_markdown(written, "12345678")
    assert result.request_id == "12345678"
    assert result.meta["sources_checked"] == ["example: hints"]


def test_load_json_schema_from_packaged_resources(tmp_path, monkeypatch):
    """Force packaged-resource loading without depending on the checkout schema path."""
    monkeypatch.delenv("SCOUT_KIT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    # Point kit_root at an empty directory so checkout paths miss.
    monkeypatch.setattr(scout_ask, "kit_root", lambda: tmp_path)
    schema = scout_ask.load_json_schema("request.schema.json", prefer_packaged=True)
    assert schema["title"] == "ScoutWebhookRequest"
    front = scout_ask.load_json_schema(
        "result-frontmatter.schema.json", prefer_packaged=True
    )
    assert front["title"] == "ScoutResultFrontMatter"


def test_resume_poll_requires_request_id():
    with pytest.raises(scout_ask.ScoutClientError, match="request-id"):
        scout_ask.build_request_payload(
            scout_ask.build_parser().parse_args(["--resume-poll"])
        )


def test_live_mode_requires_env(monkeypatch):
    monkeypatch.delenv("GROK_SCOUT_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("GROK_SCOUT_WEBHOOK_KEY", raising=False)
    monkeypatch.delenv("GROK_OUTBOX_REPO", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GROK_SCOUT_KEYCHAIN", raising=False)
    payload = _valid_request()
    with pytest.raises(scout_ask.ScoutClientError, match="Missing GROK_SCOUT_WEBHOOK_URL"):
        scout_ask.run_live(payload)
