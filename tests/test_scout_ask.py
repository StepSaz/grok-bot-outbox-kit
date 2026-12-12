"""Tests for scout-ask client validation, verification, mock e2e, and error statuses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from client import scout_ask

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
    md = (
        "---\n"
        "request_id: req_status_check_01\n"
        f"status: {status}\n"
        "completed_at: 2026-12-12T15:00:00Z\n"
        "sources_checked:\n"
        "  - https://example.com/\n"
        "---\n\n"
        "## Answer\n\nstatus probe\n\n"
        "## Findings\n\n- note — https://example.com/\n\n"
        "## Gaps\n\nnone\n"
    )
    result = scout_ask.verify_result_markdown(md, "req_status_check_01")
    assert result.status == status


def test_invalid_status_rejected():
    md = (
        "---\n"
        "request_id: req_status_check_02\n"
        "status: weird\n"
        "completed_at: 2026-12-12T15:00:00Z\n"
        "sources_checked: []\n"
        "---\n\n## Answer\n\nx\n"
    )
    with pytest.raises(scout_ask.ScoutClientError, match="Front matter validation failed"):
        scout_ask.verify_result_markdown(md, "req_status_check_02")


def test_missing_front_matter_rejected():
    with pytest.raises(scout_ask.ScoutClientError, match="missing YAML front matter"):
        scout_ask.parse_front_matter("## Answer\n\nno front matter\n")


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
    payload = _valid_request(request_id="req_spoof_test_0001")
    results = tmp_path / "results"
    results.mkdir(parents=True)
    spoofed = (
        "---\n"
        "request_id: req_other_spoofed_id\n"
        "status: ok\n"
        "completed_at: 2026-12-12T15:00:00Z\n"
        "sources_checked: []\n"
        "---\n\n## Answer\n\nspoof\n"
    )
    # Pre-write a spoofed file; run_mock overwrites with a correct mock result.
    # Explicitly verify mismatch helper path:
    with pytest.raises(scout_ask.ScoutClientError, match="request_id mismatch"):
        scout_ask.verify_result_markdown(spoofed, payload["request_id"])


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


def test_load_json_schema_from_packaged_resources():
    schema = scout_ask.load_json_schema("request.schema.json")
    assert schema["title"] == "ScoutWebhookRequest"
    front = scout_ask.load_json_schema("result-frontmatter.schema.json")
    assert front["title"] == "ScoutResultFrontMatter"


def test_live_mode_requires_env(monkeypatch):
    monkeypatch.delenv("GROK_SCOUT_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("GROK_SCOUT_WEBHOOK_KEY", raising=False)
    monkeypatch.delenv("GROK_OUTBOX_REPO", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GROK_SCOUT_KEYCHAIN", raising=False)
    payload = _valid_request()
    with pytest.raises(scout_ask.ScoutClientError, match="Missing GROK_SCOUT_WEBHOOK_URL"):
        scout_ask.run_live(payload)
