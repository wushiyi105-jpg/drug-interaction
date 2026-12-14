"""Actual confirmation, dual-output and BYOK evidence for drug_interaction."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from conftest import CASE_PATH, build_review
from fastapi.testclient import TestClient

from drug_interaction.domain.ai_settings import (
    clear_key,
    effective_config,
    save_settings,
)
from drug_interaction.domain.analysis import build_draft, load_case
from drug_interaction.domain.engine import (
    ConfirmError,
    confirm_bundle,
    export_json,
    export_markdown,
    run_agent_review,
)
from drug_interaction.domain.store import ReviewStore
from drug_interaction.iface.web import app


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, content: str) -> dict[str, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    encoded = content.encode("utf-8")
    return {"path": str(path), "sha256": _sha_bytes(encoded), "bytes": str(len(encoded))}


def _sample() -> dict[str, Any]:
    return load_case(CASE_PATH)


def _steps(output: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"action": "tool", "tool": "case_profile", "args": {}, "reason": "先看病例概览"},
        {
            "action": "tool",
            "tool": "candidate_detail",
            "args": {"candidate_id": "C7"},
            "reason": "核对关键候选允许证据",
        },
        {"action": "final", "output": copy.deepcopy(output), "reason": "依据可核事实写复核单"},
    ]


class _EvidenceHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        if not self.path.endswith("/chat/completions"):
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.requests.append(body)  # type: ignore[attr-defined]
        self.server.auth_headers.append(self.headers.get("Authorization", ""))  # type: ignore[attr-defined]
        queue = self.server.responses  # type: ignore[attr-defined]
        output = queue.pop(0) if queue else self.server.output  # type: ignore[attr-defined]
        self.server.replies.append(copy.deepcopy(output))  # type: ignore[attr-defined]
        response = json.dumps(
            {"choices": [{"message": {"content": json.dumps(output, ensure_ascii=False)}}]},
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, format: str, *args: Any) -> None:
        return


@contextmanager
def _endpoint(output: dict[str, Any]):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _EvidenceHandler)
    server.requests = []  # type: ignore[attr-defined]
    server.auth_headers = []  # type: ignore[attr-defined]
    server.replies = []  # type: ignore[attr-defined]
    server.output = output  # type: ignore[attr-defined]
    server.responses = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def evidence_dir() -> Path:
    path = Path(os.getenv("DRUG_INTERACTION_EVIDENCE_DIR", "test-evidence"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _run_with(
    server, case: dict[str, Any], output: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    start_request = len(server.requests)
    start_reply = len(server.replies)
    server.responses = _steps(output)
    bundle = run_agent_review(case)
    record = confirm_bundle(bundle, ReviewStore())
    return bundle, record, {
        "requests": server.requests[start_request:],
        "replies": server.replies[start_reply:],
        "auth_headers": server.auth_headers[start_request:],
    }


def test_same_input_dual_final_artifacts(isolated_db, evidence_dir, monkeypatch):
    case = _sample()
    draft = build_draft(case)
    critical = list(draft["critical_candidate_ids"])
    review_a = build_review(draft, critical)
    review_b = build_review(draft, critical + ["C3"])
    with _endpoint(review_a) as server:
        monkeypatch.setenv("LLM_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        monkeypatch.setenv("LLM_MODEL", "synthetic-model")
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_TIMEOUT", "5")
        bundle_a, record_a, exchange_a = _run_with(server, case, review_a)
        bundle_b, record_b, exchange_b = _run_with(server, case, review_b)

    assert record_a["input_sha256"] == record_b["input_sha256"]
    assert record_a["model_output_sha256"] != record_b["model_output_sha256"]
    assert record_a["review_id"] != record_b["review_id"]
    assert len(record_a["selected_candidate_ids"]) == 5
    assert len(record_b["selected_candidate_ids"]) == 6
    assert record_a["model_run"]["decisions"] == 3
    assert record_b["model_run"]["decisions"] == 3
    assert len(exchange_a["requests"]) == 3
    assert len(exchange_b["requests"]) == 3
    assert ReviewStore().count() == 2
    assert confirm_bundle(bundle_a, ReviewStore())["review_id"] == record_a["review_id"]
    assert ReviewStore().count() == 2

    client = TestClient(app)
    records = {}
    for label, record, bundle, exchange in (
        ("a", record_a, bundle_a, exchange_a),
        ("b", record_b, bundle_b, exchange_b),
    ):
        review_id = record["review_id"]
        actual_json = client.get(f"/api/reviews/{review_id}/export.json")
        actual_md = client.get(f"/api/reviews/{review_id}/export.md")
        assert actual_json.status_code == 200
        assert actual_md.status_code == 200
        assert actual_json.text == export_json(record)
        assert actual_md.text == export_markdown(record)
        records[f"record-{label}.json"] = _write(
            evidence_dir / f"drug-interaction-record-{label}.json", export_json(record)
        )
        records[f"review-{label}.md"] = _write(
            evidence_dir / f"drug-interaction-review-{label}.md", export_markdown(record)
        )
        records[f"plan-{label}.json"] = _write(
            evidence_dir / f"drug-interaction-plan-{label}.json",
            json.dumps(bundle["plan"], ensure_ascii=False, indent=2) + "\n",
        )
        records[f"exchange-{label}.json"] = _write(
            evidence_dir / f"drug-interaction-exchange-{label}.json",
            json.dumps(exchange, ensure_ascii=False, indent=2) + "\n",
        )
        records[f"download-json-{label}.sha256"] = _write(
            evidence_dir / f"download-json-{label}.sha256",
            _sha_bytes(actual_json.content) + "\n",
        )
        records[f"download-md-{label}.sha256"] = _write(
            evidence_dir / f"download-md-{label}.sha256",
            _sha_bytes(actual_md.content) + "\n",
        )
    manifest = {
        "task_id": "next40-06-drug-interaction-fix-6cc2437-20261214",
        "case_id": record_a["case_id"],
        "input_sha256": record_a["input_sha256"],
        "hard_facts_sha256": record_a["hard_facts_sha256"],
        "record_a": {
            "review_id": record_a["review_id"],
            "output_sha256": record_a["model_output_sha256"],
            "selected_count": len(record_a["selected_candidate_ids"]),
        },
        "record_b": {
            "review_id": record_b["review_id"],
            "output_sha256": record_b["model_output_sha256"],
            "selected_count": len(record_b["selected_candidate_ids"]),
        },
        "same_input": record_a["input_sha256"] == record_b["input_sha256"],
        "different_outputs": record_a["model_output_sha256"] != record_b["model_output_sha256"],
        "files": records,
    }
    _write(
        evidence_dir / "drug-interaction-manifest.json",
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )


def test_tool_error_recovery_is_archived(isolated_db, evidence_dir, monkeypatch):
    case = _sample()
    draft = build_draft(case)
    recovery = build_review(draft, list(draft["critical_candidate_ids"]))
    recovery["summary"] = recovery["summary"] + "先查错误候选后改查病例概览，按可核事实恢复。"
    steps = [
        {
            "action": "tool",
            "tool": "candidate_detail",
            "args": {"candidate_id": "C99"},
            "reason": "查错候选",
        },
        {"action": "tool", "tool": "case_profile", "args": {}, "reason": "改查病例概览"},
        {"action": "final", "output": recovery, "reason": "依据可核事实恢复"},
    ]
    with _endpoint(recovery) as server:
        monkeypatch.setenv("LLM_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        monkeypatch.setenv("LLM_MODEL", "synthetic-model")
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_TIMEOUT", "5")
        server.responses = copy.deepcopy(steps)
        start_request = len(server.requests)
        start_reply = len(server.replies)
        bundle = run_agent_review(case)
        record = confirm_bundle(bundle, ReviewStore())
        exchange = {
            "requests": server.requests[start_request:],
            "replies": server.replies[start_reply:],
            "auth_headers": server.auth_headers[start_request:],
        }
    assert record["status"] == "confirmed"
    assert record["plan"]["trace"][0]["ok"] is False
    assert record["plan"]["trace"][0]["error"].startswith("ToolArgumentError")
    assert record["plan"]["trace"][1]["ok"] is True
    client = TestClient(app)
    actual_json = client.get(f"/api/reviews/{record['review_id']}/export.json")
    actual_md = client.get(f"/api/reviews/{record['review_id']}/export.md")
    assert actual_json.status_code == 200
    assert actual_md.status_code == 200
    files = {
        "record": _write(
            evidence_dir / "drug-interaction-recovery-record.json", export_json(record)
        ),
        "plan": _write(
            evidence_dir / "drug-interaction-recovery-plan.json",
            json.dumps(bundle["plan"], ensure_ascii=False, indent=2) + "\n",
        ),
        "review": _write(
            evidence_dir / "drug-interaction-recovery-review.md", export_markdown(record)
        ),
        "exchange": _write(
            evidence_dir / "drug-interaction-recovery-exchange.json",
            json.dumps(exchange, ensure_ascii=False, indent=2) + "\n",
        ),
    }
    _write(
        evidence_dir / "drug-interaction-recovery.json",
        json.dumps(
            {
                "task_id": "next40-06-drug-interaction-fix-6cc2437-20261214",
                "case_id": record["case_id"],
                "review_id": record["review_id"],
                "input_sha256": record["input_sha256"],
                "error_step": record["plan"]["trace"][0],
                "recovery_step": record["plan"]["trace"][1],
                "download_json_sha256": _sha_bytes(actual_json.content),
                "download_markdown_sha256": _sha_bytes(actual_md.content),
                "files": files,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )


def test_confirm_rejects_tampered_trace_and_derived_fields(isolated_db):
    case = _sample()
    draft = build_draft(case)
    output = build_review(draft, list(draft["critical_candidate_ids"]))
    queue = [
        {"action": "tool", "tool": "case_profile", "args": {}, "reason": "概览"},
        {
            "action": "tool",
            "tool": "candidate_detail",
            "args": {"candidate_id": "C7"},
            "reason": "核对",
        },
        {"action": "final", "output": output, "reason": "收口"},
    ]

    def decider(state, trace):
        return queue.pop(0)

    bundle = run_agent_review(case, decide=decider)
    tampered = copy.deepcopy(bundle)
    tampered["plan"]["trace"][0]["observation_sha256"] = "random-non-empty"
    with pytest.raises(ConfirmError, match="observation"):
        confirm_bundle(tampered, ReviewStore())
    assert ReviewStore().count() == 0

    changed = copy.deepcopy(bundle)
    changed["plan"]["trace"][0]["observation"]["counts"]["candidate_count"] = 99
    changed["plan"]["trace"][0]["observation_sha256"] = _sha_bytes(
        json.dumps(
            changed["plan"]["trace"][0]["observation"],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    with pytest.raises(ConfirmError, match="replay|observation"):
        confirm_bundle(changed, ReviewStore())
    assert ReviewStore().count() == 0

    summary = copy.deepcopy(bundle)
    summary["plan"]["summary"]["tool_calls"] = 99
    with pytest.raises(ConfirmError, match="summary"):
        confirm_bundle(summary, ReviewStore())
    assert ReviewStore().count() == 0

    explanation = copy.deepcopy(bundle)
    explanation["explanation"] = "伪造解释"
    with pytest.raises(ConfirmError, match="explanation"):
        confirm_bundle(explanation, ReviewStore())
    assert ReviewStore().count() == 0

    relabelled = copy.deepcopy(bundle)
    relabelled["stage"] = "base"
    relabelled["bundle_version"] = "0.2"
    for key in ("plan", "capabilities", "explanation"):
        relabelled.pop(key)
    with pytest.raises(ConfirmError, match="request_sha256"):
        confirm_bundle(relabelled, ReviewStore())
    assert ReviewStore().count() == 0


def test_settings_page_and_business_use_live_effective_config(isolated_db, monkeypatch):
    for name in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    case = _sample()
    draft = build_draft(case)
    critical = list(draft["critical_candidate_ids"])
    output_a = build_review(draft, critical)
    output_b = build_review(draft, critical + ["C3"])
    with _endpoint(output_a) as endpoint_a, _endpoint(output_b) as endpoint_b:
        client = TestClient(app)
        page = client.get("/settings/ai")
        assert page.status_code == 200
        assert "生效配置" in page.text
        assert "应用保存值" in page.text

        saved_a = client.post(
            "/api/settings",
            json={
                "base_url": f"http://127.0.0.1:{endpoint_a.server_port}/v1",
                "model": "synthetic-a",
                "api_key": "key-a",
            },
        ).json()
        assert saved_a["source"] == "app"
        assert saved_a["effective_model"] == "synthetic-a"
        endpoint_a.responses = _steps(output_a)
        response_a = client.post("/api/agent", json=case)
        assert response_a.status_code == 200, response_a.text
        assert endpoint_a.auth_headers[-1] == "Bearer key-a"

        saved_b = client.post(
            "/api/settings",
            json={
                "base_url": f"http://127.0.0.1:{endpoint_b.server_port}/v1",
                "model": "synthetic-b",
                "api_key": "key-b",
            },
        ).json()
        assert saved_b["effective_model"] == "synthetic-b"
        endpoint_b.responses = _steps(output_b)
        response_b = client.post("/api/agent", json=case)
        assert response_b.status_code == 200, response_b.text
        assert endpoint_b.auth_headers[-1] == "Bearer key-b"

        cleared = client.post("/api/settings/clear").json()
        assert cleared["has_key"] is False
        endpoint_b.responses = _steps(output_b)
        response_after_clear = client.post("/api/agent", json=case)
        assert response_after_clear.status_code == 200, response_after_clear.text
        assert endpoint_b.auth_headers[-1] == ""
        assert client.get("/settings/ai").status_code == 200


def test_external_env_wins_and_clear_key_does_not_mutate_it(isolated_db, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://env.example/v1")
    monkeypatch.setenv("LLM_MODEL", "env-model")
    monkeypatch.setenv("LLM_API_KEY", "env-key")
    save_settings("http://app.example/v1", "app-model", "app-key")
    effective = effective_config()
    assert effective["base_url"] == "http://env.example/v1"
    assert effective["model"] == "env-model"
    assert effective["api_key"] == "env-key"
    assert effective["source"] == "env"
    assert set(effective["env_fields"]) == {"LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY"}
    clear_key()
    after_clear = effective_config()
    assert after_clear["api_key"] == "env-key"
    assert after_clear["base_url_source"] == "env"


def test_store_migrates_legacy_input_only_unique_key(isolated_db, tmp_path, monkeypatch):
    legacy = tmp_path / "legacy.db"
    record = {
        "review_id": "legacy-review",
        "case_id": "legacy-case",
        "input_sha256": "legacy-input",
        "model_output_sha256": "legacy-output",
        "created_at": "2026-12-14T00:00:00+00:00",
    }
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with sqlite3.connect(legacy) as conn:
        conn.execute(
            """
            CREATE TABLE reviews (
                review_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL,
                input_sha256 TEXT NOT NULL,
                record_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(case_id, input_sha256)
            )
            """
        )
        conn.execute(
            "INSERT INTO reviews (review_id, case_id, input_sha256, record_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                record["review_id"],
                record["case_id"],
                record["input_sha256"],
                payload,
                record["created_at"],
            ),
        )
    monkeypatch.setenv("DRUG_INTERACTION_DB", str(legacy))
    store = ReviewStore()
    assert store.count() == 1
    with sqlite3.connect(legacy) as conn:
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'reviews'"
        ).fetchone()[0]
        assert "output_sha256" in sql
