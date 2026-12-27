"""Only repeated host inventory may be summarized. Scientific evidence and source remain exact."""

from copy import deepcopy
from io import BytesIO
import json
from types import SimpleNamespace
import urllib.error

import pytest

from researchclaw.llm.client import LLMClient, LLMConfig, LLMResponse
from researchclaw.pipeline import prompt_inventory, execution_contract
from researchclaw.pipeline.patch_agent import PatchCodeAgent
from researchclaw.research_loop import diagnostic, protocol_check
from tests.test_execution_contract import plan_fixture


def _large():
    files = [
        {
            "dataset_id": "input",
            "kind": "local",
            "path": f"/mount/{i}.npz",
            "description": "row" * 300,
            "units": "s",
            "arrays": [{"array": "signal", "dtype": "float32", "shape": [i + 1, 2], "min": float(i)}],
        }
        for i in range(1200)
    ]
    files[357]["arrays"].append({"array": "optional", "dtype": "int32", "shape": [3]})
    return {"root": "/mount", "files": files}


def test_prompt_view_preserves_runtime_code_shape_variation_and_full_plan(tmp_path):
    card = _large()
    specification = {"topic": "test", "prepared_data": card, "result_contract": "protocol_checks_v1"}
    files = {"main.py": "a = 2\n", "experiment_spec.json": json.dumps(specification)}
    original = deepcopy(files)
    complete = "start\n" + "method\n" * 3000 + "end of plan"
    agent = PatchCodeAgent(
        None, run_dir=tmp_path, stage_dir=tmp_path / "work", spec=specification, plan_text=complete
    )
    rendered = agent._prompt("layout", "build", files, [])
    assert len(rendered.encode()) < len(files["experiment_spec.json"].encode()) / 8
    assert complete in rendered and files["main.py"] in rendered and "optional" in rendered
    assert files == original and card == _large()
    view = prompt_inventory.card_view(card)
    assert view["file_count"] == 1200 and len(view["groups"]) == 1
    fields = view["groups"][0]["fields"]
    assert fields["optional"]["count"] == 1
    assert fields["signal"]["shape_bounds_by_rank"] == {"2": [[1, 2], [1200, 2]]}
    card["files"][80]["description"] = "changed even outside sample"
    assert prompt_inventory.card_view(card)["inventory_sha256"] != view["inventory_sha256"]


def test_empty_small_or_unrelated_workspaces_preserve_the_prompt_contract():
    for files in (
        {},
        {"experiment_spec.json": "{}"},
        {"experiment_spec.json": "x" * 90000},
        {"experiment_spec.json": json.dumps({"other": "x" * 100000})},
    ):
        assert prompt_inventory.workspace_view(files) is files
    card = {"files": [{"dataset_id": "example"}]}
    assert prompt_inventory.card_view(card) is card


def test_high_cardinality_index_discloses_omissions_without_cutting_json():
    card = _large()
    for i, row in enumerate(card["files"]):
        row["dataset_id"] = f"item-{i}"
    summary = prompt_inventory.card_view(card)
    assert summary["groups_omitted"] > 0 and summary["groups_total"] == len(card["files"])
    assert len(json.dumps(summary, ensure_ascii=False, separators=(",", ":")).encode()) <= 96000


def test_diagnostic_and_protocol_views_preserve_identifiers_and_do_not_modify_data(monkeypatch):
    card = _large()
    files = {"experiment_spec.json": json.dumps({"prepared_data": card}), "main.py": "def load(): return 1"}
    request = {"sources": files, "prepared_data": card, "plan": {"decision_rule": "immutable"}}
    before = deepcopy(request)
    captured = []
    monkeypatch.setattr(diagnostic, "ask_json", lambda *a, **kw: captured.append(a[2]))
    diagnostic._request(object(), "audit", request, 2048)
    assert captured[0]["plan"] == request["plan"] and captured[0]["sources"]["main.py"] == files["main.py"]
    assert len(json.dumps(captured[0])) < 800000 and request == before
    evidence = {f"D{n}": v for n, v in enumerate(card["files"])}
    evidence.update(
        R1={"path": "score", "value": -42}, E1={"receipts": [{"sha256": str(i)} for i in range(200)]}
    )
    payload = {"evidence": evidence, "requirements": {"test": "check this"}}
    view = protocol_check.review_view(payload)
    assert view["evidence"].keys() == evidence.keys()
    assert view["input_inventory"]["file_count"] == 1200 and view["evidence"]["R1"] == evidence["R1"]
    assert view["evidence"]["E1"]["receipts"]["count"] == 200
    assert "arrays" in evidence["D356"] and request == before


def test_source_review_uses_small_view_but_returns_hash_of_original_files():
    plan, _, source = plan_fixture()
    files = {
        "main.py": "def solve(): return 1",
        "method_checks.py": "assert solve() == 1",
        "experiment_spec.json": json.dumps({"prepared_data": _large()}),
    }

    def chat(messages, **kwargs):
        text = messages[-1]["content"]
        assert len(text.encode()) < 100000
        body = json.loads(text)
        assert body["files"]["main.py"] == files["main.py"]
        return LLMResponse(
            model="mock",
            content=json.dumps(
                {
                    "ok": True,
                    "issues": [],
                    "requirements": [
                        {
                            "id": "M1",
                            "status": "implemented",
                            "code_evidence": [{"file": "main.py", "quote": "return 1"}],
                            "test_evidence": [{"file": "method_checks.py", "quote": "assert solve() == 1"}],
                        }
                    ],
                }
            ),
        )

    audit = execution_contract.audit_implementation(files, plan, source, SimpleNamespace(chat=chat))
    assert audit["ok"] and audit["code_hash"] == execution_contract.digest(files)


def test_http_client_reports_sanitized_size_and_does_not_repeat_same_rejected_request(monkeypatch):
    endpoint = "https://fixture.invalid/v1"
    client = LLMClient(
        LLMConfig(
            base_url=endpoint,
            api_key="fixture",
            primary_model="fixture",
            fallback_models=[],
            fallback_url=endpoint,
            max_retries=2,
            retry_base_delay=0.001,
        )
    )
    calls = []

    def fail(request, **kwargs):
        calls.append(request.data)
        raise urllib.error.HTTPError(
            request.full_url,
            400,
            "Bad Request",
            {},
            BytesIO(b'{"error":"context_length_exceeded too many tokens unknown-private-content"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", fail)
    with pytest.raises(RuntimeError) as exc:
        client.chat([{"role": "user", "content": "模型输入"}])
    assert len(calls) == 1 and "模型输入".encode() in calls[0]
    assert "unknown-private-content" not in str(exc.value)
    assert "上下文超限" in str(exc.value) and str(len(calls[0])) in str(exc.value)
