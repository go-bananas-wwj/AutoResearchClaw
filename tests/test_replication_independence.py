"""Replication gates use only synthetic manifests; no actual catalogue calls."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from researchclaw.data_acquisition import independence as gate, planner, sources
from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.research_loop.common import write_json


def _manifest(base, root):
    return Manifest(base / "runs" / root.name, files_root=base)


def _register(base, root, pair, label, *, content=None, job=None, suffix="_corr.tif", target="target"):
    manifest = _manifest(base, root)
    file = base / "shared" / (label + suffix)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(label.encode() if content is None else content)
    manifest.add_file(f"{target}/{label}/{suffix}", file, kind="insar_product", target=target,
                      source_url=f"https://example.invalid/{label}.zip?token=PRIVATE_VALUE",
                      granules=list(pair), burst="burst", looks="10x2", hyp3_job_id=job or label, license="test")
    manifest.save()
    return file


@pytest.fixture
def case(tmp_path, monkeypatch):
    base = tmp_path / "data"
    parent = tmp_path / "rc-original"
    current = tmp_path / "rc-replication"
    parent.mkdir()
    write_json(current / "replication.json", {"parent_run_id": parent.name})
    _register(base, parent, ("a", "b"), "old")
    cfg = SimpleNamespace(experiment=SimpleNamespace(
        execution_check=SimpleNamespace(data_base=str(base), data_max_credits=50, data_max_gb=10)))
    monkeypatch.setattr(gate, "load_job_config", lambda job: cfg)
    monkeypatch.setattr(sources, "earthdata_token", lambda: None)
    remote = Mock()
    remote.credits.return_value = 25
    remote.all_jobs.return_value = []
    monkeypatch.setattr(sources, "Hyp3", lambda _: remote)
    yield base, parent, current, cfg, remote
    remote.submit.assert_not_called()


def _candidate(root, pair=None, *, looks="10x2", tool="asf_insar_burst", params=None, selection=None):
    target = {"id": "new-target"}
    req = {"tool": tool, "target": target["id"], "params": params or {"looks": looks}}
    if selection is None:
        pairs = [list(pair)] if pair else []
        selection = {"looks": looks, "credits": len(pairs), "gb": 0.03,
                     "bursts": {"burst": {"granule_pairs": pairs, "pairs": len(pairs)}}}
    receipt = planner._selection_receipt(root, req, target, selection)
    return {"targets": [target], "acquisitions": [req]}, {"0": receipt}


@pytest.mark.parametrize("pair", [("a", "b"), ("b", "a"), ("a", "new"), ("other", "B")])
def test_shared_granule_or_reversed_pair_blocked_before_billing(case, pair):
    _, _, root, _, remote = case
    plan, estimates = _candidate(root, pair, looks="20x4")
    errors = gate.check_candidate(root, plan, estimates)
    assert any("granules" in e for e in errors)
    assert all("PRIVATE_VALUE" not in e for e in errors)
    remote.all_jobs.assert_not_called()


def test_valid_new_observations_same_group_new_dates_are_allowed(case):
    base, _, root, cfg, _ = case
    plan, estimates = _candidate(root, ("c", "d"))
    assert not gate.check_candidate(root, plan, estimates, config=cfg)
    write_json(root / "stage-09/data_plan.json", {**plan, "estimates": estimates})
    _register(base, root, ("c", "d"), "unique")
    assert not gate.check_acquired(root, cfg)
    assert not gate.check_candidate(root, plan, estimates)  # This attempt is resumable.


def test_family_and_shared_inventory_count_products_not_file_rows(case):
    base, parent, root, cfg, _ = case
    sibling = root.parent / "rc-sibling"
    write_json(sibling / "replication.json", {"parent_run_id": parent.name})
    _register(base, parent, ("a", "b"), "old", suffix="_unw_phase.tif", target="another-target")
    _register(base, sibling, ("prefix_20070101T020000", "prefix_20070201T020000"), "sibling")
    unrelated = root.parent / "rc-unrelated"
    _register(base, unrelated, ("e", "f"), "outside")
    result = gate.inventory(root, cfg)
    assert result["ok"] and result["family"]["unique_products"] == 2
    assert result["family"]["unique_jobs"] == 2 and result["shared_store"]["unique_products"] == 3
    assert result["family"]["groups"][0]["first_observation"] == "2007-01-01"
    assert result["family"]["groups"][0]["last_observation"] == "2007-02-01"
    assert result["resources"]["hyp3_remaining_credits"] == 25
    assert "PRIVATE_VALUE" not in json.dumps(result) and "example.invalid" not in json.dumps(result)
    assert gate.check_candidate(root, *_candidate(root, ("g", "e")))


def test_legacy_campaign_parent_links_scope_the_summary(case):
    base, parent, root, cfg, _ = case
    earlier = root.parent / "rc-earlier"
    write_json(parent / "ideation_evidence/manifest.json", {"parent_campaign": {"run_id": earlier.name}})
    _register(base, earlier, ("x", "y"), "earlier")
    assert gate.inventory(root, cfg)["family"]["unique_products"] == 2


@pytest.mark.parametrize("fault", ["cycle", "traversal", "broken", "no_measurement"])
def test_broken_lineage_is_not_independence(case, fault):
    base, parent, root, cfg, _ = case
    if fault == "cycle":
        write_json(parent / "replication.json", {"parent_run_id": root.name})
    elif fault == "traversal":
        write_json(root / "replication.json", {"parent_run_id": "../rc-original"})
    elif fault == "broken":
        (base / "runs" / parent.name / "data_manifest.json").write_text("not json")
    elif fault == "no_measurement":
        write_json(base / "runs" / parent.name / "data_manifest.json",
                   {"files_root": str(base), "entries": [{"kind": "reference"}]})
    assert not gate.inventory(root, cfg)["ok"]
    assert gate.check_candidate(root, *_candidate(root, ("c", "d")))


@pytest.mark.parametrize("fault", ["empty", "missing", "tampered", "duplicate"])
def test_candidate_requires_a_verified_nonempty_unique_catalogue(case, fault):
    _, _, root, _, _ = case
    plan, estimates = _candidate(root, None if fault == "empty" else ("c", "d"))
    snapshot = next((root / "stage-09/catalogue").glob("*.json"))
    if fault == "missing":
        snapshot.unlink()
    elif fault == "tampered":
        plan["acquisitions"][0]["params"]["looks"] = "5x1"
    elif fault == "duplicate":
        plan["acquisitions"] *= 2
        estimates["1"] = estimates["0"]
    assert gate.check_candidate(root, plan, estimates)


@pytest.mark.parametrize("suffix", ["_dem.tif", "_lv_theta.tif", "_lv_phi.tif", "_conncomp.tif", "_README.md.txt"])
def test_equal_ancillary_data_does_not_prove_leakage(case, suffix):
    base, parent, root, cfg, _ = case
    _register(base, parent, ("a", "b"), "old", suffix=suffix, content=b"aux")
    _register(base, root, ("c", "d"), "new", suffix=suffix, content=b"aux")
    assert gate.check_acquired(root, cfg)  # ancillary files alone are not measurements
    _register(base, root, ("c", "d"), "new")
    assert not gate.check_acquired(root, cfg)


@pytest.mark.parametrize("fault", ["bytes", "job", "changed_file", "different_than_selected"])
def test_post_acquisition_checks_bytes_identity_and_selected_products(case, fault):
    base, _, root, cfg, _ = case
    plan, estimates = _candidate(root, ("c", "d"))
    write_json(root / "stage-09/data_plan.json", {**plan, "estimates": estimates})
    path = _register(base, root, ("c", "d") if fault != "different_than_selected" else ("f", "g"),
                     "new", content=b"old" if fault == "bytes" else None, job="old" if fault == "job" else None)
    if fault == "changed_file":
        path.write_bytes(b"bad")
    assert gate.check_acquired(root, cfg)


def test_stac_product_and_direct_link_aliases_are_not_independent(case):
    base, parent, root, _, _ = case
    product = base / "shared/sample.tif"
    product.write_bytes(b"sample")
    manifest = _manifest(base, parent)
    manifest.add_file("item", product, source_url="https://example.invalid/file.tif?sig=PRIVATE_VALUE",
                      kind="stac_asset", collection="demo", item="item-3", asset="band-one", license="fixture")
    manifest.save()
    plan, estimates = _candidate(root, tool="planetary_computer", params={"collection": "demo", "asset": "alt"},
        selection={"collection": "demo", "asset": "alt", "items": 1, "assets": {"item-3": "https://example.invalid/alt"}})
    assert gate.check_candidate(root, plan, estimates)
    request = {"url": "https://example.invalid/file.tif?sig=refreshed"}
    plan, estimates = _candidate(root, tool="http_file", params=request, selection={"credits": 0, "gb": 0.1})
    assert gate.check_candidate(root, plan, estimates)


def test_charged_but_unavailable_pairs_cannot_trigger_a_second_payment(case):
    base, parent, root, _, remote = case
    record = {"pairs": [["c", "d"]], "looks": "10x2"}
    (base / "runs" / parent.name / "hyp3_submissions.jsonl").write_text(json.dumps(record) + "\n")
    plan, estimates = _candidate(root, ("c", "d"))
    assert gate.check_candidate(root, plan, estimates)
    remote.all_jobs.return_value = [{"status_code": "SUCCEEDED", "files": [{"size": 1}],
                                    "job_parameters": {"looks": "10x2", "granules": ["c", "d"]}}]
    assert not gate.check_candidate(root, plan, estimates)
    assert gate.check_candidate(root, *_candidate(root, ("d", "c")))


def test_resumption_counts_previously_submitted_requests_and_redacts_failed_balance(case):
    base, _, root, cfg, remote = case
    remote.credits.side_effect = RuntimeError("PRIVATE_VALUE")
    cfg.experiment.execution_check.data_max_credits = 1
    directory = base / "runs" / root.name
    directory.mkdir()
    (directory / "hyp3_submissions.jsonl").write_text(json.dumps({"pairs": [["c", "d"]], "looks": "10x2"}))
    inv = gate.inventory(root, cfg)
    assert inv["resources"]["remaining_run_credits"] == 0 and inv["resources"]["hyp3_remaining_credits"] is None
    assert "PRIVATE_VALUE" not in json.dumps(inv)
    assert not gate.check_candidate(root, *_candidate(root, ("c", "d")))
    assert gate.check_candidate(root, *_candidate(root, ("e", "f")))
    remote.all_jobs.return_value = [{"status_code": "RUNNING",
                                    "job_parameters": {"looks": "10x2", "granules": ["e", "f"]}}]
    assert not gate.check_candidate(root, *_candidate(root, ("e", "f")))


def test_ordinary_projects_are_unaffected(tmp_path, monkeypatch):
    remote = Mock(side_effect=AssertionError("unexpected read"))
    monkeypatch.setattr(gate, "load_job_config", remote)
    assert gate.inventory(tmp_path, None) == {}
    assert gate.check_candidate(tmp_path, {}, {}) == []
    assert gate.check_acquired(tmp_path, None) == []
    remote.assert_not_called()


def test_disjoint_scenes_do_not_imply_disjoint_dates():
    history, candidate = gate._Products(), gate._Products()
    history.add_pair("previous", ["a_20160101T000000", "a_20160102T000000"], "10x2")
    candidate.add_pair("current", ["b_20160101T123456", "b_20160103T123456"], "10x2")
    assert not gate._overlap(history, candidate)
    evidence = gate.calendar_evidence(history, candidate)
    assert evidence["shared_days"] == ["2016-01-01"]
    for design in ({"historical_date_policy":"exclude"}, {"scope":"排除与历史采集日期共享的观测"}):
        assert gate.calendar_checks(history, candidate, {"registered_protocol":{"design":design}})
    assert not gate.calendar_checks(history, candidate, {"registered_protocol":{
        "design":{"historical_date_policy":"distinct_acquisitions"}}})
