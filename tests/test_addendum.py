"""Read supplementary evidence without changing the winner, paper criteria or original review."""
from __future__ import annotations

from copy import deepcopy

import pytest

from researchclaw.data_acquisition.download import sha256_file
from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline import execution_contract as ec
from researchclaw.research_loop import addendum as ad, paper, protocol_check as pc
from researchclaw.research_loop.common import read_json, round_dir, save_state, write_json
from researchclaw.writing.ledger import build_ledger, check_claims
from tests.test_protocol_check import project, reply  # noqa: F401
from tests.test_research_paper import OUTLINE


@pytest.fixture
def supplement(project):
    p = project
    p.replies = [reply("revise")]
    check = pc.review(p.run, p.config)
    p.check = check
    tree = ec._tree(p.run, p.config)
    best = tree.best()
    p.tree, p.best = tree, best
    p.folder = p.run / "research_loop" / "addendum" / best["node"]
    p.folder.mkdir(parents=True)
    meta = {k: check[k] for k in ("input_hash", "reply_hash", "protocol_review_hash", "node", "results_sha256")}
    accepted = read_json(p.run / "stage-10/execution_acceptance.json")
    meta.update(ok=True, timed_out=False, returncode=0, plan_hash=accepted["plan_hash"],
                formal_code_hash=accepted["code_hash"], requirements=["stop_rule"], commit=best["commit"],
                model=p.config.llm.primary_model)
    review_file = ad._original_review(p.run, meta, best)
    formal, _, meta["inputs"] = ad.input_bindings(p.run, meta, best, tree.node(p.node), review_file)
    (p.folder / "supplement.py").write_text("def supplement():\n    return measure()\n")
    write_json(p.folder / "review.json", {"ok": True, "issues": [], "checks": [{
        "id": "stop_rule", "ok": True, "code_quote": "return measure()", "output_key": "measurement",
        "reason": "checked"}]})
    write_json(p.folder / "supplemental_results.json", {"evidence": [{
        "id": "stop_rule", "values": {"measurement": 87.1234}, "limitations": "disclose the scope"}]})
    entry = formal["receipts"][0]
    write_json(p.folder / "data_receipts.json", {
        "ok": True, "node": p.node, "results_sha256": best["results_sha256"], "files": [
            {"kind": "results", "path": best["results_path"], "sha256": best["results_sha256"]},
            {"kind": "prepared", "path": entry["path"], "sha256": entry["sha256"]}]})
    meta.update(code_sha256=sha256_file(p.folder / "supplement.py"),
                review_sha256=sha256_file(p.folder / "review.json"),
                addendum_sha256=sha256_file(p.folder / "supplemental_results.json"),
                data_receipts_sha256=sha256_file(p.folder / "data_receipts.json"))
    write_json(p.folder / "receipt.json", meta)
    return p


def test_no_supplement_has_no_files_no_extra_fields_and_same_review_key(project):
    run, cfg = project.run, project.config
    assert ad.load_verified(run, ec._tree(run, cfg).best()) is None
    assert not (run / "research_loop/addendum").exists()
    payload = pc.materials(run, cfg)
    assert pc.materials(run, cfg, include_supplements=False) == payload
    assert pc._instructions(payload) == pc.SYSTEM and "addendum" not in payload
    assert "addendum" not in build_ledger(run)


def test_supplement_requires_real_recheck_preserves_original_thresholds(supplement, monkeypatch):
    p = supplement
    original = pc.materials(p.run, p.config, include_supplements=False)
    assert fingerprint([pc.SYSTEM, p.config.llm.primary_model, original]) == p.check["input_hash"]
    extended = pc.materials(p.run, p.config)
    for key in ("requirements", "best", "results", "benchmark_protocol", "protocol_review"):
        assert original[key] == extended[key]
    assert extended["evidence"]["A1"]["values"] == {"measurement": 87.1234}
    assert original["evidence"].items() <= extended["evidence"].items()
    assert pc.validate(reply(), extended)  # Cannot approve a disputed item without considering its supplement.
    accepted = reply()
    accepted["checks"][1]["evidence"].append("A1")
    assert not pc.validate(accepted, extended)
    no_original = deepcopy(accepted)
    no_original["checks"][1]["evidence"] = ["A1"]
    assert pc.validate(no_original, extended)
    seen = []

    def independent(client, system, payload, **kw):
        seen.append(payload)
        return accepted

    monkeypatch.setattr(pc, "ask_json", independent)
    after = pc.review(p.run, p.config)
    assert after["verdict"] == "proceed" and after["input_hash"] != p.check["input_hash"]
    assert pc.review(p.run, p.config) == after and len(seen) == 1
    assert p.tree.best() == p.best and sha256_file(p.run / p.best["results_path"]) == p.best["results_sha256"]


@pytest.mark.parametrize("filename", [*ad.FILES, "original", "raw_data", "code_input", "symlink"])
def test_mutation_cannot_reuse_old_supplement(supplement, filename):
    p = supplement
    assert ad.load_verified(p.run, p.best)
    if filename == "symlink":
        path = p.folder / "supplement.py"
        path.rename(p.run / "copy")
        path.symlink_to(p.run / "copy")
    elif filename == "raw_data":
        from pathlib import Path
        data = read_json(p.folder / "data_receipts.json")
        Path(data["files"][1]["path"]).write_bytes(b"modified")
    elif filename == "original":
        write_json(p.run / p.best["results_path"], {"score": 0})
    elif filename == "code_input":
        write_json(p.run / "stage-10/method_acceptance.json", {"ok": True})
    else:
        (p.folder / filename).write_text("{}")
    with pytest.raises(ValueError):
        ad.load_verified(p.run, p.best)
    with pytest.raises(ValueError):
        build_ledger(p.run)


@pytest.mark.parametrize("case", ["no_checks", "quote", "unknown_output", "unread", "foreign", "primary", "nonfinite"])
def test_rehashing_invalid_outputs_is_not_sufficient(supplement, case):
    p = supplement
    if case in ("no_checks", "quote", "unknown_output"):
        name, key = "review.json", "review_sha256"
        data = read_json(p.folder / name)
        if case == "no_checks":
            data["checks"] = []
        elif case == "quote":
            data["checks"][0]["code_quote"] = "invented"
        else:
            data["checks"][0]["output_key"] = "invented"
    elif case in ("unread", "foreign"):
        name, key = "data_receipts.json", "data_receipts_sha256"
        data = read_json(p.folder / name)
        if case == "unread":
            data["files"] = []
        else:
            data["files"][1]["path"] = str(p.run / "another.npy")
    else:
        name, key = "supplemental_results.json", "addendum_sha256"
        data = read_json(p.folder / name)
        data["evidence"][0]["values"]["score" if case == "primary" else "measurement"] = (
            0 if case == "primary" else float("nan"))
    write_json(p.folder / name, data)
    receipt = read_json(p.folder / "receipt.json")
    receipt[key] = sha256_file(p.folder / name)
    write_json(p.folder / "receipt.json", receipt)
    with pytest.raises(ValueError):
        ad.load_verified(p.run, p.best)


def test_writing_uses_separate_appendix_and_final_response_with_all_rounds(supplement):
    p = supplement
    for n in range(1, 7):
        write_json(round_dir(p.run, n) / "review.json",
                   {"decision": "continue", "paper_core_claim": f"old-{n}"})
    assert paper.research_history(p.run)["paper_core_claim"] == "old-6"
    response = {"decision": "write", "input_hash": "a" * 64, "paper_core_claim": "latest",
                "must_report_limitations": ["disclosure"]}
    path = p.run / "research_loop/response/review.json"
    write_json(path, response)
    save_state(p.run, status="write", response_review=response["input_hash"])
    writer = paper.PaperWriter(p.run, p.config, None, p.tree)
    table = writer.materials()["ledger"]
    history = writer.materials()["research_history"]
    assert len(history["rounds"]) == 6 and history["paper_core_claim"] == "latest"
    assert history["must_report_limitations"] == ["disclosure"]
    assert table["addendum"]["measurements"] == [{"name": "stop_rule/measurement", "value": 87.1234}]
    assert table["addendum"]["limitations"] == {"stop_rule": "disclose the scope"}
    assert not any(r["value"] == 87.1234 for r in table["results"])
    assert writer.ledger["best"]["metric"] == 9
    assert check_claims("Supplementary measurement 87.1234.", writer.ledger)["unsupported"] == []
    assert writer.evidence_hashes["research_loop/response/review.json"] == sha256_file(path)
    for name in ad.FILES:
        assert writer.evidence_hashes[str((p.folder / name).relative_to(p.run))] == sha256_file(p.folder / name)
    outline = deepcopy(OUTLINE)
    for section in outline["sections"]:
        section["claims"][0]["evidence"] = ["addendum:stop_rule/measurement"]
    problems = paper.validate_outline(outline, ledger=writer.ledger, lit_keys=set(), schema=writer.schema, venue=writer.venue)
    assert not any("addendum" in problem for problem in problems)
    initial = writer.inputs_digest()
    write_json(path, {**response, "paper_core_claim": "updated"})
    assert paper.PaperWriter(p.run, p.config, None, p.tree).inputs_digest() != initial
    path.unlink()
    with pytest.raises(ValueError):
        paper.research_history(p.run)


def test_diagnostic_is_never_primary_or_numeric_ledger_evidence(supplement, monkeypatch):
    from researchclaw.research_loop import diagnostic
    p = supplement
    path = p.run / "research_loop/diagnostics/round-06/receipt.json"
    write_json(path, {"example": "test"})
    record = {"round": 6, "ok": True, "verdict": "proceed", "assessment": "independent",
              "summary": {"private_count": 736.812}, "hashes": {str(path.relative_to(p.run)): sha256_file(path)}}
    monkeypatch.setattr(diagnostic, "load_verified", lambda run, best: record, raising=False)
    assert pc.materials(p.run, p.config)["diagnostic"]["summary"] == record["summary"]
    writer = paper.PaperWriter(p.run, p.config, None, p.tree)
    assert writer.materials()["independent_diagnostic"]["summary"] == record["summary"]
    assert writer.evidence_hashes[str(path.relative_to(p.run))] == sha256_file(path)
    assert all(e.get("value") != 736.812 for e in writer.ledger["entries"])
    record["verdict"] = "stop"
    with pytest.raises(ValueError):
        pc.materials(p.run, p.config)
    with pytest.raises(ValueError):
        paper.PaperWriter(p.run, p.config, None, p.tree)
