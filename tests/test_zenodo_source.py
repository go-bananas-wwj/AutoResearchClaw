"""An archive connector handles metadata and bytes from offline doubles, no real research data."""

from contextlib import contextmanager
import hashlib
import json
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from researchclaw.data_acquisition import independence, planner, public_file, zenodo
from researchclaw.data_acquisition.manifest import Manifest
from tests.test_public_data_projects import project, validated, acquire

RID = "987654321001234"
DOI = "10.5281/zenodo." + RID
NAME = "features test.csv"


def _plan(root, *, source=DOI, files=None):
    proposal = project(root, source)
    a = proposal["acquisitions"][0]
    a.update(tool="zenodo_record", params={"doi": DOI, "files": [NAME] if files is None else files})
    return proposal


@pytest.fixture
def archive(monkeypatch):
    bodies = {NAME: b"x,y\n1,2\n", "second.txt": b"other"}
    files = []
    for name, body in bodies.items():
        files.append(
            {
                "key": name,
                "size": len(body),
                "checksum": "md5:" + hashlib.md5(body, usedforsecurity=False).hexdigest(),
                "links": {"self": zenodo.BASE + RID + "/files/" + quote(name, safe="") + "/content"},
            }
        )
    data = {
        "doi": DOI,
        "id": int(RID),
        "conceptrecid": "654321",
        "files": files,
        "metadata": {
            "access_right": "open",
            "license": {"id": "cc-by-4.0"},
            "resource_type": {"type": "dataset"},
        },
    }
    calls = []

    @contextmanager
    def response(url, method, **headers):
        assert method == "GET"
        calls.append(url)
        if url == zenodo.BASE + RID:
            yield SimpleNamespace(status=200, read=lambda n: json.dumps(data).encode()[:n])
            return
        name = next(f["key"] for f in files if f["links"]["self"] == url)
        body = bodies[name]
        yield SimpleNamespace(status=200, headers={}, stream=lambda n: [body])

    monkeypatch.setattr(public_file, "_response", response)
    return SimpleNamespace(data=data, bodies=bodies, calls=calls)


@pytest.mark.parametrize("selection", [[NAME], "all"])
def test_archive_files_have_a_verifiable_catalogue_and_source(tmp_path, archive, selection):
    run = tmp_path / "rc-fixture"
    source = "https://doi.org/" + DOI
    plan = validated(run, _plan(run, source=source, files=selection))
    estimate = plan["estimates"]["0"]
    n = 1 if selection != "all" else 2
    assert estimate["items"] == n and estimate["license"] == "cc-by-4.0"
    assert "lat" not in plan["targets"][0] and "assets" not in estimate
    assert any(
        v.get("doi") == DOI for p in planner.evidence(run)["public_link_index"]["papers"] for v in p["links"]
    )
    assert any((run / "stage-09/catalogue").glob("*.json"))
    for _ in range(2):
        directory = acquire(run, tmp_path / "data", plan)
        manifest = Manifest(directory)
        assert manifest.verify()["files"] == n
        assert sum(1 for u in archive.calls if "/files/" in u) == n
    entries = [r for r in manifest.data["entries"] if r.get("path")]
    assert {r["doi"] for r in entries} == {DOI}
    assert all(
        r["sha256"] == hashlib.sha256((manifest.root / r["path"]).read_bytes()).hexdigest() for r in entries
    )
    previous = independence._registered(tmp_path / "data", directory / "data_manifest.json", verify=True)
    next_plan = validated(run, _plan(run, files=["second.txt"]))
    candidates = independence._candidate(run, next_plan, next_plan["estimates"])
    assert previous.products & candidates.products == {("zenodo", "654321")}


@pytest.mark.parametrize(
    "source", [DOI + "1", DOI + "extra", DOI + "/x", "unrelated", "10.5281/zenodo.654321"]
)
def test_wrong_identifiers_never_issue_requests(tmp_path, archive, source):
    errors, _ = planner.validate(_plan(tmp_path, source=source), tmp_path, {})
    assert errors and not archive.calls


@pytest.mark.parametrize("resume", [False, True])
def test_archive_requires_the_selected_document_pin_before_catalogue_access(tmp_path, archive, resume):
    proposal = _plan(tmp_path)
    if resume:
        plan = validated(tmp_path, proposal)
        next((tmp_path / "stage-09/catalogue").glob("*.json")).unlink()
        archive.calls.clear()
    manifest = tmp_path / "ideation_evidence/manifest.json"
    data = json.loads(manifest.read_text())
    data["papers"][0].pop("asset_document_hash")
    manifest.write_text(json.dumps(data))
    if resume:
        with pytest.raises(ValueError, match="入选文献"):
            acquire(tmp_path, tmp_path / "data", plan)
    else:
        assert planner.validate(proposal, tmp_path, {})[0]
    assert not archive.calls


@pytest.mark.parametrize(
    "fault",
    [
        "closed",
        "type",
        "license",
        "version",
        "wrong_file",
        "bad_size",
        "unsafe_url",
        "signed",
        "bad_checksum",
        "bad_name",
        "no_files",
        "oversize",
    ],
)
def test_ineligible_archives_fail_before_download(tmp_path, archive, fault):
    plan = _plan(tmp_path)
    first = archive.data["files"][0]
    if fault == "closed":
        archive.data["metadata"]["access_right"] = "embargoed"
    if fault == "type":
        archive.data["metadata"]["resource_type"]["type"] = "publication"
    if fault == "license":
        del archive.data["metadata"]["license"]
    if fault == "version":
        archive.data["id"] = 123
    if fault == "wrong_file":
        plan["acquisitions"][0]["params"]["files"] = ["other.csv"]
    if fault == "bad_size":
        first["size"] = 0
    if fault == "unsafe_url":
        first["links"]["self"] = "https://other.example/files"
    if fault == "signed":
        first["links"]["self"] += "?token=fixture"
    if fault == "bad_checksum":
        first["checksum"] = "unknown"
    if fault == "bad_name":
        first["key"] = "../escape"
        plan["acquisitions"][0]["params"]["files"] = "all"
    if fault == "no_files":
        plan["acquisitions"][0]["params"]["files"] = []
    errors, _ = planner.validate(plan, tmp_path, {"max_gb": 1e-12 if fault == "oversize" else 10})
    assert errors and archive.calls == [zenodo.BASE + RID]
    if fault == "no_files":
        assert NAME in str(errors)


@pytest.mark.parametrize("fault", ["checksum", "changed_license", "size", "selection", "paper", "catalogue"])
def test_archive_recheck_never_registers_changed_inputs(tmp_path, archive, fault):
    run = tmp_path / "rc-test"
    plan = validated(run, _plan(run))
    if fault == "checksum":
        archive.bodies[NAME] = b"x" * len(archive.bodies[NAME])
    if fault == "changed_license":
        archive.data["metadata"]["license"]["id"] = "cc0"
    if fault == "size":
        archive.data["files"][0]["size"] += 1
    if fault == "selection":
        plan["acquisitions"][0]["params"]["files"] = "all"
    if fault == "paper":
        (run / "ideation_evidence/related work/p-1/fulltext.txt").write_text("changed")
    if fault == "catalogue":
        path = next((run / "stage-09/catalogue").glob("*.json"))
        raw = json.loads(path.read_text())
        raw["assets"][NAME]["url"] = "https://foreign.invalid/"
        path.write_text(json.dumps(raw))
    with pytest.raises(ValueError):
        acquire(run, tmp_path / "data", plan)
    assert Manifest(tmp_path / "data/runs" / run.name).verify()["files"] == 0
    if fault != "checksum":
        assert not any("/files/" in u for u in archive.calls)


def test_catalogue_recovery_rechecks_metadata_not_a_different_version(tmp_path, archive):
    run = tmp_path / "rc-test"
    plan = validated(run, _plan(run))
    next((run / "stage-09/catalogue").glob("*.json")).unlink()
    acquire(run, tmp_path / "data", plan)
    assert len(list((run / "stage-09/catalogue").glob("*.json"))) == 1
    assert archive.calls.count(zenodo.BASE + RID) == 3
