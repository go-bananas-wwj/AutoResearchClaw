"""Offline data contracts. Only the model and external HTTPS transport are fixtures."""
from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import pytest
import yaml

from researchclaw.config import ExecutionCheckConfig, ExperimentConfig, SandboxConfig
from researchclaw.data_acquisition import planner, public_file, sources
from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.ideation import availability
from researchclaw.ideation.store import fingerprint
from researchclaw.llm.client import LLMResponse
from researchclaw.pipeline import execution_contract as contract, experiment_prep as prep, experiment_spec as specs
from researchclaw.pipeline.patch_agent import DONE


class Model:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    def chat(self, messages, **kwargs):
        self.prompts.append(messages[0]["content"])
        return LLMResponse(content=self.answers.pop(0), model="deepseek-flash", finish_reason="stop")


@pytest.fixture
def network(monkeypatch):
    """Mock DNS and TLS connections. Exercise the real host/size/redirect checks."""
    state = SimpleNamespace(body=b"1,2\n", etag='"v1"', status=200, calls=[], length=None,
                            addresses=["8.8.8.8"], media="application/octet-stream")

    def dns(host, port, **kw):
        assert host == "data.example.org" and port == 443
        return [(0, 0, 0, "", (ip, port)) for ip in state.addresses]

    def connect(address, **kwargs):
        assert address in state.addresses
        assert kwargs["server_hostname"] == kwargs["assert_hostname"] == "data.example.org"
        assert kwargs["cert_reqs"] == "CERT_REQUIRED" and kwargs["port"] == 443

        def request(method, path, *, headers, **flags):
            assert not flags["redirect"] and not flags["preload_content"]
            assert headers["Host"] == "data.example.org"
            state.calls.append((method, path, headers))
            reply = {"Content-Type": state.media, "Content-Length": str(
                len(state.body) if state.length is None else state.length)}
            if state.etag:
                reply["ETag"] = state.etag
            return nullcontext(SimpleNamespace(headers=reply, status=state.status,
                                               stream=lambda _: iter([state.body[:2], state.body[2:]])))
        return nullcontext(SimpleNamespace(urlopen=request))

    monkeypatch.setattr(public_file.socket, "getaddrinfo", dns)
    monkeypatch.setattr(public_file.urllib3, "HTTPSConnectionPool", connect)
    monkeypatch.setattr(sources, "earthdata_token", lambda: pytest.fail("unrelated remote sensing tool"))
    return state


def project(run, url="https://data.example.org/public.csv", *, selected=True):
    paper = run / "ideation_evidence"
    article = paper / "related work" / "p-1" / "fulltext.txt"
    article.parent.mkdir(parents=True, exist_ok=True)
    quote = "The complete data table is published at " + url
    article.write_text("Appendix\n" + quote + ".")
    document = {"pages": [{"location": "Appendix", "text": quote + "."}]}
    (paper / "fulltext").mkdir(exist_ok=True)
    (paper / "fulltext/p-1.json").write_text(json.dumps(document))
    record = {"paper_id": "p-1", "overview": "fixture", "asset_document_hash": fingerprint(document),
              "selected": selected}
    (paper / "manifest.json").write_text(json.dumps({"papers": [record]}))
    (run / "research_brief.json").write_text(json.dumps({"topic": run.name, "datasets": ["raw"]}))
    return {"targets": [{"id": "corpus", "name": run.name, "reference": {
        "paper_id": "p-1", "quote": quote, "claim": "availability"}}],
            "acquisitions": [{"tool": "http_file", "target": "corpus",
                              "params": {"url": url, "license": "fixture"}}]}


def validated(run, proposal):
    problems, estimates = planner.validate(proposal, run, {"max_gb": 1})
    assert not problems
    return {**proposal, "estimates": estimates}


def acquire(run, data, plan):
    return planner.execute(plan, run, data, should_stop=lambda: False)


def producer(root, read):
    script = f"""import json
from pathlib import Path
import numpy as np
manifest = json.loads(Path({str(root / 'data_manifest.json')!r}).read_text())
entry, = [e for e in manifest["entries"] if e.get("path")]
source = Path(manifest["files_root"]) / entry["path"]
values = {read}
out = Path("prepared")
out.mkdir()
np.save(out / "values.npy", values)
index = [dict(dataset_id="raw", file="values.npy", sources=[entry["id"]], units="unitless", description="values")]
(out / "index.json").write_text(json.dumps(index))
(out / "unregistered.txt").write_text("must not be published")
print("RC_PREP_OK")
"""
    return f"<<<FILE prepare.py>>>\n{script}<<<END>>>\n{DONE}\n"


def test_two_independent_non_spatial_projects_reach_real_preparation_and_receipts(tmp_path, network):
    base = tmp_path / "data"
    config = SimpleNamespace(experiment=ExperimentConfig(
        mode="sandbox", time_budget_sec=60, sandbox=SandboxConfig(python_path=sys.executable),
        execution_check=ExecutionCheckConfig(enabled=True, data_base=str(base))))
    projects = [
        ("rc-prices", "prices.csv", b"amount,units\n2,8\n9,3\n", "np.loadtxt(source, delimiter=',', skiprows=1)",
         [[2, 8], [9, 3]]),
        ("rc-labels", "labels.jsonl", b'{"word":"blue"}\n{"word":"green"}\n',
         "np.array([json.loads(line)['word'] for line in source.read_text().splitlines()])", ["blue", "green"]),
    ]
    cards = []
    for rid, filename, body, script, expected in projects:
        run = tmp_path / rid
        network.body = body
        proposal = project(run, "https://data.example.org/" + filename)
        llm = Model(json.dumps(proposal))
        plan = planner.draft(llm, run, {"max_gb": 1})
        assert plan["estimates"]["0"]["bytes"] == len(body)
        assert plan["estimates"]["total"]["gb"] == len(body) / 1e9
        root = acquire(run, base, plan)
        manifest = Manifest(root)
        assert manifest.verify()["ok"] and manifest.verify()["files"] == 1
        refs = manifest.get("corpus/reference")
        assert "location" not in refs and "failure_date" not in refs and "site" not in refs
        entry, = [e for e in manifest.data["entries"] if e.get("path")]
        assert entry["sha256"] == sha256(body).hexdigest()
        assert entry["source_url"].endswith(filename)
        assert network.calls[-1][2]["If-Match"] == '"v1"'
        summary = specs.manifest_summary(root)
        assert summary["file_samples"][entry["path"]] == body.decode()
        execution = {"result_contract": {"fixture": rid},
                     "execution": {"datasets": [{"id": "raw", "kind": "local", "path": str(root)}],
                                   "validation_level": "real"}}
        spec = specs.build_spec(execution, {"topic": rid}, {"real_data": [summary]},
                                metric_key="score", metric_direction="maximize")
        assert spec["result_contract"] == execution["result_contract"]
        text = yaml.safe_dump(execution, allow_unicode=True)
        (run / "stage-09/exp_plan.yaml").write_text(text)
        specs.write_spec(run, spec)
        writer = Model(producer(root, script))
        card = prep.ensure_prepared(config, run, writer, spec, text)
        cards.append(card)
        assert all(term not in writer.prompts[0] for term in ("影像", "相位", "经纬度", "burst"))
        assert prep._card_intact(card) and not (Path(card["root"]) / "unregistered.txt").exists()
        row, = card["files"]
        assert row["sources"] == [entry["id"]]
        assert np.load(row["path"], allow_pickle=False).tolist() == expected
        assert prep.attach_card(deepcopy(spec), run)["prepared_data"] == prep.card_summary(card)
        experiment = run / "fixture_experiment"
        experiment.mkdir()
        (experiment / "data_manifest.json").write_text(json.dumps([{"id": "raw", "path": row["path"]}]))
        receipts = contract.collect_data_receipts(experiment, execution, card["root"])
        assert receipts[0]["sha256"] == row["sha256"]
        restarted = planner.draft(Model(), run, {"max_gb": 1})
        acquire(run, base, restarted)
        assert prep.ensure_prepared(config, run, Model(), spec, text) == card

    assert cards[0]["root"] != cards[1]["root"] and all(prep._card_intact(card) for card in cards)
    assert sum(method == "GET" for method, *_ in network.calls) == 2
    (run / "prep/workspace/prepare.py").write_text("# changed")
    assert "prepared_data" not in prep.attach_card(deepcopy(spec), run)
    source = base / entry["path"]
    source.write_bytes(b"x" * len(body))
    with pytest.raises(prep.PrepError, match="哈希不符"):
        prep.ensure_prepared(config, run, Model(), spec, text)
    manifest = Manifest(root)
    manifest.get(entry["id"])["sha256"] = sha256(source.read_bytes()).hexdigest()
    manifest.save()
    reloaded = specs.load_spec(run)
    assert reloaded["real_data"][0]["manifest_sha256"] == summary["manifest_sha256"]
    with pytest.raises(prep.PrepError, match="清单版本"):
        prep.ensure_prepared(config, run, Model(), reloaded, text)


@pytest.mark.parametrize("tool", ["planetary_computer", "asf_insar_burst"])
def test_spatial_tools_still_require_locations_before_catalogue_queries(tmp_path, network, monkeypatch, tool):
    plan = project(tmp_path)
    plan["acquisitions"][0]["tool"] = tool
    monkeypatch.setattr(sources.REGISTRY[tool], "estimate", lambda *a: pytest.fail("missing location"))
    errors, _ = planner.validate(plan, tmp_path, {})
    assert any("坐标" in e for e in errors)
    assert "按各自坐标" in prep._instruction({"x": {"kind": "insar_product"}})


@pytest.mark.parametrize("fault", ["unselected", "quote", "url", "prefix", "paper", "text", "wrong_version",
                                   "missing_manifest", "missing_hash"])
def test_unapproved_paper_or_url_never_reaches_network(tmp_path, network, fault):
    proposal = project(tmp_path, selected=fault != "unselected")
    params = proposal["acquisitions"][0]["params"]
    ref = proposal["targets"][0]["reference"]
    if fault == "quote":
        ref["quote"] = "The source does not say this"
    elif fault == "url":
        params["url"] += "/other"
    elif fault == "prefix":
        params["url"] = params["url"].removesuffix(".csv")
    elif fault == "paper":
        ref["paper_id"] = "../other"
    elif fault == "text":
        (tmp_path / "ideation_evidence/related work/p-1/fulltext.txt").write_text(ref["quote"] + " changed")
    elif fault == "wrong_version":
        (tmp_path / "ideation_evidence/fulltext/p-1.json").write_text("{}")
    elif fault == "missing_manifest":
        (tmp_path / "ideation_evidence/manifest.json").unlink()
    elif fault == "missing_hash":
        manifest = tmp_path / "ideation_evidence/manifest.json"
        data = json.loads(manifest.read_text())
        data["papers"][0].pop("asset_document_hash")
        manifest.write_text(json.dumps(data))
        assert ref["quote"] in planner.evidence(tmp_path)["papers"][0]["fulltext"]
    assert planner.validate(proposal, tmp_path, {})[0]
    assert network.calls == []


def test_public_file_rechecks_the_document_pin_on_resume(tmp_path, network):
    plan = validated(tmp_path, project(tmp_path))
    manifest = tmp_path / "ideation_evidence/manifest.json"
    data = json.loads(manifest.read_text())
    data["papers"][0].pop("asset_document_hash")
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="入选文献"):
        acquire(tmp_path, tmp_path / "data", plan)
    assert [call[0] for call in network.calls] == ["HEAD"]


@pytest.mark.parametrize("url", ["http://data.example.org/raw", "https://user:password@data.example.org/raw",
                                  "https://data.example.org:8000/raw", "https://data.example.org/raw?token=x",
                                  "https://data.example.org/x%2Fraw", "https://data.example.org/a#part"])
def test_nonpublic_links_rejected_before_dns(tmp_path, network, url):
    assert planner.validate(project(tmp_path, url), tmp_path, {})[0]
    assert not network.calls


@pytest.mark.parametrize("name", ["../escape", "/absolute", "..", "foo/bar", ".part", "C:\\out"])
def test_unsafe_filename_rejected_before_dns(tmp_path, network, name):
    plan = project(tmp_path)
    plan["acquisitions"][0]["params"]["filename"] = name
    assert planner.validate(plan, tmp_path, {})[0]
    assert not network.calls


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.0.1", "::1", "169.254.169.254", "100.64.0.1", "ff00::1"])
def test_mixed_dns_is_rejected_at_both_checks(tmp_path, network, address):
    proposal = project(tmp_path)
    plan = validated(tmp_path, proposal)
    network.addresses.append(address)
    assert planner.validate(proposal, tmp_path, {})[0]
    with pytest.raises(ValueError, match="公网"):
        acquire(tmp_path, tmp_path / "root", plan)
    assert len(network.calls) == 1


@pytest.mark.parametrize("fault", ["redirect", "etag", "oversize", "short", "source", "version", "html"])
def test_download_never_registers_different_resource_or_unapproved_size(tmp_path, network, fault):
    run, base = tmp_path / "rc-one", tmp_path / "raw"
    proposal = project(run)
    plan = validated(run, proposal)
    if fault == "redirect":
        network.status = 302
    elif fault == "etag":
        network.etag = '"v2"'
    elif fault in ("oversize", "short"):
        network.length = len(network.body)
        network.body = network.body + b"x" if fault == "oversize" else network.body[:-1]
    elif fault == "source":
        plan["acquisitions"][0]["params"]["url"] += "/different"
    elif fault == "version":
        project(run, selected=False)
    elif fault == "html":
        network.media = "text/html"
    with pytest.raises(ValueError):
        acquire(run, base, plan)
    assert not Manifest(base / "runs" / run.name).verify()["files"]
    assert not list(base.rglob("*.csv"))


def test_no_version_never_trusts_a_stale_file_and_budget_is_not_rounded_away(tmp_path, network):
    run, base = tmp_path / "rc-one", tmp_path / "raw"
    network.etag = None
    proposal = project(run)
    assert any("超过预算" in e for e in planner.validate(proposal, run, {"max_gb": 1e-9})[0])
    plan = validated(run, proposal)
    root = acquire(run, base, plan)
    network.body = b"3,4\n"
    with pytest.raises(ValueError, match="已变更"):
        acquire(run, base, plan)
    assert Manifest(root).verify()["ok"]
    assert sum(method == "GET" for method, *_ in network.calls) == 2


def test_manifest_and_prepared_paths_cannot_escape_or_use_citation_only(tmp_path):
    root = tmp_path / "inputs"
    root.mkdir()
    outside = tmp_path / "outside.csv"
    outside.write_text("restricted")
    (root / "link.csv").symlink_to(outside)
    for rel in ("../outside.csv", str(outside), "link.csv"):
        (root / "data_manifest.json").write_text(json.dumps(
            {"entries": [{"id": "x", "path": rel, "kind": "http_file"}]}))
        with pytest.raises(ValueError, match="路径"):
            specs.manifest_summary(root)
    spec = {"datasets": [{"id": "r", "kind": "local"}]}
    raw = {"citation": {"kind": "reference", "path": None}, "x": {"kind": "http_file", "path": "a.csv"}}
    np.save(root / "a.npy", np.arange(5))
    (root / "link.npy").symlink_to(root / "a.npy")
    for name, source in (("link.npy", "x"), ("a.npy", "citation"), (str(root / "a.npy"), "x")):
        (root / "index.json").write_text(json.dumps([{"dataset_id": "r", "file": name, "sources": [source]}]))
        assert prep.check_prepared(root, spec, raw)[0]


def test_campaign_inventory_describes_public_files_only_for_approved_originals(tmp_path, network):
    from researchclaw.worker import jobs
    rid = "rc-20260101-123456-aaaaaa"
    run = tmp_path / rid
    jobs.write_job(run, {"paper_campaign": True})
    plan = validated(run, project(run))
    (run / "stage-09").mkdir(exist_ok=True)
    (run / "stage-09/data_plan.json").write_text(json.dumps(plan))
    data = json.loads((run / "ideation_evidence/manifest.json").read_text())
    data.update(parent_campaign={"run_id": rid, "session_id": "prior"}, direction="fixture")
    material = json.loads((run / "ideation_evidence/fulltext/p-1.json").read_text())
    service = SimpleNamespace(store=SimpleNamespace(root=tmp_path / "ideation"),
                              snapshot=lambda sid: {"direction": "fixture", "run_id": rid},
                              _summary_material=lambda *args: material)
    record, = availability.inventory(service, data)["records"]
    assert record["catalogue"]["version"] == "matching_etag" and record["catalogue"]["bytes"] == len(network.body)
    material["pages"][0]["text"] += " changed"
    assert availability.inventory(service, data)["records"] == []
    assert [call[0] for call in network.calls] == ["HEAD", "HEAD"]


def test_generic_mask_and_shared_lookup_do_not_imply_image_specific_failure(tmp_path):
    rows = []
    raw = {}
    for key in ("a", "b"):
        np.savez(tmp_path / (key + ".npz"), ids=np.arange(6), ids_mask=np.zeros(6, dtype=bool),
                 encoding=np.arange(1024).reshape(32, 32))
        rows.append({"dataset_id": "r", "file": key + ".npz", "sources": [key]})
        raw[key] = {"kind": "http_file", "path": key + ".csv", "target": key}
    (tmp_path / "index.json").write_text(json.dumps(rows))
    assert not prep.check_prepared(tmp_path, {"datasets": [{"id": "r", "kind": "local"}]}, raw)[0]


def test_interrupted_reacquisition_cannot_supply_an_old_complete_manifest(tmp_path, network):
    run, base = tmp_path / "rc-one", tmp_path / "root"
    plan = validated(run, project(run))
    root = acquire(run, base, plan)
    assert specs.manifest_summary(root)
    network.etag = '"next"'
    next_plan = validated(run, project(run))
    network.status = 503
    with pytest.raises(ValueError):
        acquire(run, base, next_plan)
    assert specs.manifest_summary(root) is None
    network.status = 200
    acquire(run, base, next_plan)
    assert specs.manifest_summary(root)["entry_examples"]["http_file"][0]["etag"] == '"next"'


def test_new_review_scope_is_host_owned_and_existing_v2_cache_keeps_scope(tmp_path, network, monkeypatch):
    from researchclaw.research_loop import protocol_review
    from researchclaw.worker import execution, jobs
    proposal = project(tmp_path)
    jobs.write_job(tmp_path, {"paper_campaign": True})
    proposal.update(benchmark_protocol={"purpose": "fixture"}, review_scope="acquisition_v2")
    monkeypatch.setattr(execution, "load_job_config", lambda _: None)
    seen = []

    def review(**kwargs):
        seen.append(kwargs["plan"]["review_scope"])
        return {"verdict": "proceed"}

    monkeypatch.setattr(protocol_review, "review", review)
    plan = planner.draft(Model(json.dumps(proposal)), tmp_path, {"max_gb": 1})
    assert plan["review_scope"] == "acquisition_v3"
    cache, = (tmp_path / ".cache/data_plan").glob("*.json")
    cache.write_text(json.dumps({**plan, "review_scope": "acquisition_v2"}))
    assert planner.draft(Model(), tmp_path, {"max_gb": 1})["review_scope"] == "acquisition_v2"
    assert seen == ["acquisition_v3", "acquisition_v2"]



def test_rejected_signed_links_are_not_persisted_or_repeated(tmp_path, network):
    proposal = project(tmp_path)
    wrong = deepcopy(proposal)
    wrong["acquisitions"][0]["params"]["url"] += "?token=fixture-non-secret"
    model = Model(json.dumps(wrong), json.dumps(proposal))
    planner.draft(model, tmp_path, {"max_gb": 1})
    assert len(model.prompts) == 2 and "fixture-non-secret" not in model.prompts[1]
    review = (tmp_path / "stage-09/data_plan_review_0.json").read_text()
    assert "fixture-non-secret" not in review and "带凭据" in review
    assert len(network.calls) == 1


def _archived_papers(run, bodies):
    """The session archive and its stage-9 export have identical relative paths."""
    root = run / "ideation_evidence"
    (root / "fulltext").mkdir(parents=True)
    papers = []
    for n, body in enumerate(bodies, 1):
        pid = f"p-{n}"
        document = {"pages": [{"location": "Body", "text": body}]}
        (root / "fulltext" / f"{pid}.json").write_text(json.dumps(document))
        folder = root / "related work" / pid
        folder.mkdir(parents=True)
        (folder / "fulltext.txt").write_text("Body\n" + body)
        papers.append({"paper_id": pid, "selected": True, "relevance": 100 - n,
                       "overview": "fixture", "asset_document_hash": fingerprint(document)})
    data = {"session_id": "fixture", "papers": papers}
    (root / "manifest.json").write_text(json.dumps(data))
    service = SimpleNamespace(store=SimpleNamespace(directory=lambda sid: root),
                              _summary_material=lambda data, paper: {"source_type": "fulltext"})
    return service, data


def test_link_index_reaches_long_appendix_and_papers_outside_prompt_window(tmp_path, network):
    first = "https://data.example.org/long.csv"
    ninth = "https://data.example.org/ninth.jsonl"
    service, data = _archived_papers(tmp_path, [
        "x" * 42000 + "\nAppendix. Download the data table here: " + first + ".",
        *(["No links."] * 7),
        "All observations are archived here: " + ninth + "。\nDuplicate: " + ninth,
    ])
    index = availability.public_link_index(service, data)
    context = planner.evidence(tmp_path)
    assert network.calls == []
    assert index == context["public_link_index"]
    assert first not in context["papers"][0]["fulltext"] and "fulltext" not in context["papers"][8]
    assert [paper["paper_id"] for paper in index["papers"]] == ["p-1", "p-9"]
    for paper, url in zip(index["papers"], [first, ninth]):
        source = planner.fulltext(tmp_path, paper["paper_id"])
        assert paper["source_text_sha256"] == sha256(source.encode()).hexdigest()
        link, = paper["links"]
        assert paper["omitted"] == 0 and link["url"] == url
        assert url in link["excerpt"] and link["excerpt"] in source

    # The model still has to choose a source and pass the ordinary approval checks.
    plan = {"targets": [{"id": "chosen", "reference": {"paper_id": "p-9",
             "quote": "All observations are archived here", "claim": "fixture"}}],
            "acquisitions": [{"tool": "http_file", "target": "chosen", "params": {"url": ninth}}]}
    model = Model(json.dumps(plan))
    approved = planner.draft(model, tmp_path, {"max_gb": 1})
    assert json.loads(model.prompts[0])["evidence"]["public_link_index"] == index
    assert [(method, path) for method, path, _ in network.calls] == [("HEAD", "/ninth.jsonl")]
    assert approved["estimates"]["0"]["source_text_sha256"] == index["papers"][1]["source_text_sha256"]


@pytest.mark.parametrize("fault", ["unselected", "changed_document", "changed_text", "missing_hash", "symlink"])
def test_no_link_index_for_unverified_material(tmp_path, network, fault):
    service, data = _archived_papers(tmp_path, ["Data: https://data.example.org/source.csv"])
    root = service.store.directory("fixture")
    paper = data["papers"][0]
    if fault == "unselected":
        paper["selected"] = False
    elif fault == "changed_document":
        (root / "fulltext/p-1.json").write_text("{}")
    elif fault == "changed_text":
        (root / "related work/p-1/fulltext.txt").write_text("Changed: https://data.example.org/other.csv")
    elif fault == "missing_hash":
        paper.pop("asset_document_hash")
    else:
        path = root / "fulltext/p-1.json"
        path.rename(root / "renamed.json")
        path.symlink_to(root / "renamed.json")
    (root / "manifest.json").write_text(json.dumps(data))
    assert availability.public_link_index(service, data) == {}
    assert "public_link_index" not in planner.evidence(tmp_path)
    assert not network.calls


def test_link_index_scrubs_other_credentials_and_retains_verbatim_excerpt(tmp_path, network):
    public = "https://data.example.org/open.csv"
    private = "https://data.example.org/private?%74oken=fixture-private"
    body = (private + " "
            "https://account:fixture-private@data.example.org/hidden "
            "Public file " + public + " https://data.example.org/signed?X-Amz-Signature=fixture-private "
            "https://data.example.org/other#access_token=fixture-private "
            "https://127.0.0.1/local https://localhost/file")
    service, data = _archived_papers(tmp_path, [body])
    data["papers"][0]["overview"] = {"data": private}
    (tmp_path / "ideation_evidence/manifest.json").write_text(json.dumps(data))
    (tmp_path / "research_brief.json").write_text(json.dumps({"datasets": [{"source": private}]}))
    context = planner.evidence(tmp_path)
    index = availability.public_link_index(service, data)
    assert index == context["public_link_index"]
    assert "fixture-private" not in json.dumps(context)
    link, = index["papers"][0]["links"]
    assert link["url"] == public and "Public file" in link["excerpt"] and link["excerpt"] in body
    assert not network.calls


def test_pre_index_approved_plan_is_revalidated_without_reselecting(tmp_path, network):
    proposal = project(tmp_path)
    plan = planner.draft(Model(json.dumps(proposal)), tmp_path, {"max_gb": 1})
    cache, = (tmp_path / ".cache/data_plan").glob("*.json")
    legacy = planner.evidence(tmp_path)
    legacy.pop("public_link_index")
    old_hash = contract.digest(legacy)
    cache.unlink()
    cache.with_name(old_hash + ".json").write_text(json.dumps({**plan, "evidence_hash": old_hash}))
    assert planner.draft(Model(), tmp_path, {"max_gb": 1})["evidence_hash"] == old_hash
    assert [method for method, *_ in network.calls] == ["HEAD", "HEAD"]


def test_fulltext_link_index_shares_a_byte_budget_and_discloses_omissions(tmp_path, network):
    bodies = ["\n".join("原文" * 70 + f" https://data.example.org/{pid}/{n}.csv " + "附录" * 60
                        for n in range(80)) for pid in range(30)]
    service, data = _archived_papers(tmp_path, bodies)
    index = availability.public_link_index(service, data)
    assert len(json.dumps(index, ensure_ascii=False).encode()) <= public_file.LINK_INDEX_BYTES
    assert index == planner.evidence(tmp_path, fulltext_papers=0)["public_link_index"]
    assert len(index["papers"]) == len(bodies)
    for paper in index["papers"]:
        assert len(paper["links"]) + paper["omitted"] == 80 and paper["omitted"] > 0
        assert paper["links"][0]["url"].endswith("/0.csv")
        assert any(link["url"].endswith("/79.csv") for link in paper["links"])
    assert not network.calls
