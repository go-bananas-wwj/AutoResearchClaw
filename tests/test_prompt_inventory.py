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


def test_prepared_patch_and_large_refinement_load_same_unmodified_spec(tmp_path):
    from researchclaw.pipeline.stage_impls._execution import load_project_files
    from researchclaw.pipeline.patch_agent import apply_edits, PatchError
    from tests.test_patch_agent import LAYOUT, REQ, WIRE, SPEC, Scripted

    spec = dict(SPEC, prepared_data=_large())
    agent = PatchCodeAgent(
        Scripted([LAYOUT, REQ, WIRE]), run_dir=tmp_path, stage_dir=tmp_path, spec=spec, plan_text="plan"
    )
    files = agent.generate()
    body = files["experiment_spec.json"]
    assert len(body.encode()) > 1_000_000 and json.loads(body)["prepared_data"] == spec["prepared_data"]
    folder = tmp_path / "experiment"
    folder.mkdir()
    for name, data in files.items():
        (folder / name).write_text(data)
    (folder / "large_log.json").write_text(body)
    assert load_project_files(folder) == files
    for name in ("experiment_spec.json", "./experiment_spec.json", ".git/config"):
        with pytest.raises(PatchError):
            apply_edits(files, [{"op": "file", "path": name, "body": "{}"}])


def test_entry_repair_preserves_raw_files_and_forwards_only_the_view(tmp_path):
    from researchclaw.pipeline.stage_impls._code_generation import _ensure_executable_entry

    captured = []

    def render(name, **kw):
        captured.append(kw["all_files_ctx"])
        return SimpleNamespace(system="repair", user="entry")

    source = json.dumps({"prepared_data": _large()})
    files = {"main.py": "def main():\n    pass\n", "experiment_spec.json": source}
    client = SimpleNamespace(
        chat=lambda *a, **k: SimpleNamespace(
            content='def main():\n    pass\nif __name__ == "__main__":\n    main()\n'
        )
    )
    assert _ensure_executable_entry(
        files, client, exp_dir=tmp_path, prompts=SimpleNamespace(sub_prompt=render)
    )
    assert len(captured[0].encode()) < 100000 and "inventory_sha256" in captured[0]
    assert files["experiment_spec.json"] == source


def test_replication_review_binds_full_spec_but_sends_compact_view(tmp_path, monkeypatch):
    from researchclaw.research_loop import fixed_execution as fx
    from researchclaw.ideation.store import fingerprint

    inputs = []

    def judge(client, system, material, **kw):
        inputs.append(material)
        return dict(
            ok=True,
            method_locked=True,
            no_holdout_in_validation=True,
            controls_complete=True,
            assessment="checked",
            issues=[],
        )

    monkeypatch.setattr(LLMClient, "from_rc_config", lambda config: object())
    monkeypatch.setattr(fx, "ask_json", judge)
    original = {"a.py": "pass"}
    card = _large()

    def review():
        full = {"prepared_data": card}
        candidate = {**original, "experiment_spec.json": json.dumps(full)}
        approval = fx._review(
            tmp_path, object(), original, candidate, {"registered_protocol": {}}, {"summary": {"ok": True}}
        )
        expected = {
            "registration": {},
            "new_preflight": {"ok": True},
            "parent_files": original,
            "new_spec": full,
            "changes": {},
        }
        assert approval["input_hash"] == fingerprint([fx.REVIEW, expected])
        return approval

    first = review()
    assert review() == first and len(inputs) == 1
    assert (
        len(json.dumps(inputs[0])) < 100000 and inputs[0]["new_spec"]["prepared_data"]["file_count"] == 1200
    )
    card["files"][37]["description"] = "distinct"
    assert review() != first and len(inputs) == 2


def test_many_small_groups_fit_together_without_losing_failing_measurements(monkeypatch):
    captured = []
    monkeypatch.setattr(diagnostic, "ask_json", lambda *a, **kw: captured.append(a[2]))
    counts = {f"g{i}": 40 for i in range(320)}
    members = {f"counts.{key}": [f"{i * 40 + j:064x}" for j in range(40)] for i, key in enumerate(counts)}
    summary = {
        "audit_only": True,
        "model_trained": False,
        "primary_metric_computed": False,
        "gates": {"pass": True, "hard_limit": False},
        "gates_passed": False,
        "counts": counts,
    }
    output = dict(summary=summary, members=members)
    diagnostic._check_output(output, "primary")
    assert len(json.dumps(output, indent=1).encode()) > diagnostic._INPUT_BYTES
    request = {"registered_protocol": {"immutable": True}, "prepared_data": _large(), "output": output}
    before = deepcopy(request)
    diagnostic._request(object(), "preflight", request, 8192)
    data = captured[0]
    assert "audit_inputs()" in data["prepared_data"]["runtime_contract"]
    assert "experiment_spec.json" not in data["prepared_data"]["runtime_contract"]
    assert len(json.dumps(data, ensure_ascii=False, indent=1).encode()) < diagnostic._INPUT_BYTES
    assert data["output"]["summary"] == summary and request == before
    assert data["output"]["members"].keys() == members.keys()
    for name, group in data["output"]["members"].items():
        assert group["count"] == 40 and group["sha256"] == execution_contract.digest(members[name])
        assert len(group["examples"]) + group["omitted"] == 40


def test_linear_patch_refine_sends_one_copy_of_full_plan_and_workspace(tmp_path, monkeypatch):
    from dataclasses import replace
    from tests.test_rc_executor import rc_config, TestIterativeRefine
    from researchclaw.adapters import AdapterBundle
    from researchclaw.pipeline.stage_impls import _execution

    config = rc_config.__wrapped__(tmp_path)
    exp = config.experiment
    config = replace(config, experiment=replace(exp, code_agent=replace(exp.code_agent, backend="patch")))
    TestIterativeRefine()._prepare_refine_inputs(tmp_path)
    folder = tmp_path / "stage-10/experiment"
    folder.mkdir(parents=True)
    (folder / "main.py").write_text("print('unique_marker_47')\n")
    (folder / "experiment_spec.json").write_text(json.dumps({"prepared_data": _large()}))
    plan = tmp_path / "stage-09/exp_plan.yaml"
    plan.parent.mkdir(exist_ok=True)
    plan.write_text("plan: " + "a" * 6000 + "\nfinal_required_field: 4711\n")
    stage = tmp_path / "stage-13"
    stage.mkdir(exist_ok=True)
    captured = []

    class Intercept(BaseException):
        pass

    def inspect(agent, prompt, *args):
        captured.append(prompt)
        raise Intercept()

    monkeypatch.setattr(PatchCodeAgent, "_ask", inspect)
    with pytest.raises(Intercept):
        _execution._execute_iterative_refine(stage, tmp_path, config, AdapterBundle(), llm=object())
    assert captured[0].count("final_required_field: 4711") == captured[0].count("unique_marker_47") == 1
    assert "inventory_sha256" in captured[0] and len(captured[0].encode()) < 100000


def test_high_volume_review_groups_all_ids_but_keeps_authoritative_facts_outside_the_prompt():
    from researchclaw.research_loop import replication_review as rr
    from researchclaw.ideation.store import fingerprint

    rows = {
        f"D{i}": {
            "kind": "local",
            "dataset_id": f"group{i % 2}",
            "file": f"data-{i}.npy",
            "sha256": f"{i:064x}",
            "arrays": [{"array": "input", "shape": [i, 8]}],
        }
        for i in range(12000)
    }
    raw = {"evidence": {**rows, "R1": {"value": -3}}}
    view = protocol_check.review_view(raw)
    assert len(json.dumps(view, ensure_ascii=False).encode()) < 400_000
    assert view["evidence"].keys() == raw["evidence"].keys()
    assert view["evidence"]["D0"] == "G1" and view["evidence"]["D1"] == "G2"
    assert view["input_inventory"]["groups"][0]["example_ids"] == ["D0", "D11998"]
    assert view["input_inventory"]["groups"][1]["example_ids"] == ["D1", "D11999"]
    assert view["evidence"]["R1"] == {"value": -3}
    first = view["input_inventory"]["evidence_sha256"]
    raw["evidence"]["D428"]["arrays"][0]["shape"][0] = 1234
    assert protocol_check.review_view(raw)["input_inventory"]["evidence_sha256"] != first
    facts, key = rr._bound_materials(raw, "model", None)
    assert key == fingerprint([rr.SYSTEM, "model", raw]) and facts == raw


@pytest.mark.parametrize("legacy", ["paths", "descriptors"])
def test_previously_sealed_replication_views_replay_only_for_matching_facts(legacy):
    from researchclaw.research_loop import replication_review as rr
    from researchclaw.ideation.store import fingerprint

    rows = {f"D{i}": {**v, "sources": list(range(65))} for i, v in enumerate(_large()["files"])}
    facts = {"evidence": rows, "binding": "study-A"}
    history = protocol_check.review_view(facts, legacy=legacy)
    history.pop("input_inventory", None)
    key = fingerprint([rr.SYSTEM, "model", history])
    assert rr._bound_materials(facts, "model", {"input_hash": key}) == (history, key)
    rows["D79"]["sources"][42] = "changed"
    with pytest.raises(ValueError, match="禁止重复评阅"):
        rr._bound_materials(facts, "model", {"input_hash": key})


@pytest.mark.parametrize("role", ["patch", "source_review", "plan", "json_retry"])
def test_rejected_input_is_not_resent_with_error_text_or_a_new_model(tmp_path, monkeypatch, role):
    from researchclaw.llm.client import LLMInputTooLarge
    from researchclaw.pipeline._helpers import _chat_with_prompt

    client = LLMClient(
        LLMConfig(
            base_url="https://fixture.invalid/v1",
            api_key="fixture",
            primary_model="first",
            fallback_models=["second"],
            max_retries=2,
            retry_base_delay=0.001,
        )
    )
    requests = []

    def fail(request, **kw):
        requests.append(request.data)
        raise urllib.error.HTTPError(
            request.full_url, 413, "Payload too large", {}, BytesIO(b'{"error":"not-for-logs"}')
        )

    monkeypatch.setattr("urllib.request.urlopen", fail)
    with pytest.raises(LLMInputTooLarge) as exc:
        if role == "patch":
            agent = PatchCodeAgent(client, run_dir=tmp_path, stage_dir=tmp_path, spec={}, plan_text="full")
            agent.step("work", "test", {})
        elif role == "source_review":
            execution_contract.audit_implementation({}, {}, {}, client)
        elif role == "plan":
            execution_contract._plan_chat(client, "plan", "{}", 1024)
        else:
            _chat_with_prompt(client, "system", "{}", json_mode=True, retries=2)
    assert "HTTP 413" in str(exc.value) and "not-for-logs" not in str(exc.value)
    assert len(requests) == 1
