"""Release discovery and evidence access use only private temporary fixtures."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from researchclaw.data_acquisition import processing_provenance as evidence
from researchclaw.data_acquisition import sources
from researchclaw.data_acquisition.manifest import Manifest


def _case(tmp_path, count=2):
    root = tmp_path / "rc-fixture"
    root.mkdir()
    base = tmp_path / "data"
    cfg = SimpleNamespace(experiment=SimpleNamespace(execution_check=SimpleNamespace(data_base=str(base))))
    manifest = Manifest(base / "runs" / root.name, files_root=base)
    jobs = []
    for i in range(count):
        key = f"fixture-{i}"
        file = base / "shared" / key / "product_README.md.txt"
        file.parent.mkdir(parents=True)
        file.write_text("metadata\nProcessed using hyp3_isce2 plugin version\n9.4.7 running ISCE release 8.7.1.\n"
                        "Other user details https://example.invalid/a?credential=abcdef\n")
        pair = ["a" + str(i), "b" + str(i)]
        manifest.add_file(key, file, source_url="https://example.invalid/download", license="fixture",
                          kind="insar_product", hyp3_job_id=key, granules=pair, looks="requested")
        params = {"granules": pair, "mask": False, "alpha": 0, "user": "private",
                  "token": "private", "link": "https://example.invalid/download", "agent": "a@example.invalid",
                  "extra": {"nested": "private"}, "callback": "private"}
        if i == 0:
            params["looks"] = "actual"
        jobs.append({"job_id": key, "job_type": "INSAR_ISCE_BURST", "status_code": "SUCCEEDED",
                     "user": "private", "job_parameters": params, "files": [{"url": "private"}]})
    manifest.save()
    return root, cfg, jobs, manifest


def _blob(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


_CODE = b'raise AssertionError("this is evidence only")\nParameter = "Value"\n# empty? [abc].*\n'
_FILES = {"src/example.py": _CODE, "src/template.xml": b"<configuration/>\n",
          "tests/unused.py": b"hidden-test-contents", "nested/../escape.py": b"invalid",
          "private.bin": b"not-source", "testdata/scene.tiff": b"image", ".hidden": b"x"}


def _fake(monkeypatch, jobs, *, tamper=False):
    service = Mock()
    service.all_jobs.return_value = [*jobs, {"job_id": "unregistered", "status_code": "SUCCEEDED",
                                             "job_parameters": {"looks": "private"}}]
    monkeypatch.setattr(sources, "Hyp3", lambda token: service)
    monkeypatch.setattr(sources, "earthdata_token", lambda: None)
    calls = []

    def api(repo, path):
        calls.append((repo, path))
        plugin = repo == evidence._REPOS["plugin"]
        sha = "1" * 40 if plugin else "2" * 40
        if path.startswith("ref/tags/"):
            tag = path.rsplit("/", 1)[1]
            if not plugin and tag.startswith("v"):
                raise FileNotFoundError()
            obj = {"type": "tag", "sha": "3" * 40} if plugin else {"type": "commit", "sha": sha}
            return {"ref": "refs/tags/" + tag, "object": obj}
        if path == "tags/" + "3" * 40:
            return {"sha": "3" * 40, "object": {"type": "commit", "sha": sha}}
        assert path == f"trees/{sha}?recursive=1"
        return {"tree": [{"mode": "100644", "type": "blob", "path": k, "size": len(v), "sha": _blob(v)}
                         for k, v in _FILES.items()]}

    def get(url, bound):
        assert url.startswith("https://codeload.github.com/") and url.endswith(("1" * 40, "2" * 40))
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for name, body in _FILES.items():
                if tamper and name == "src/example.py":
                    body = b"x" * len(body)
                member = tarfile.TarInfo("repo-commit/" + name)
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
        return stream.getvalue()

    monkeypatch.setattr(evidence, "_api", api)
    monkeypatch.setattr(evidence, "_get", get)
    return calls, service


def test_pinned_grouped_parameters_and_source_reads(tmp_path, monkeypatch):
    root, cfg, jobs, manifest = _case(tmp_path)
    before = manifest.path.read_bytes()
    calls, service = _fake(monkeypatch, jobs)
    report = evidence.gather(root, cfg)
    assert report["ok"], report
    assert report["index"]["versions"] == [{"plugin": "9.4.7", "isce": "8.7.1", "jobs": 2}]
    assert report["index"]["registered_jobs"] == 2
    fields = report["index"]["job_parameters"]["fields"]
    assert fields["looks"] == {"reported_jobs": 1, "missing_jobs": 1, "distinct": 1,
                               "values": [{"value": "actual", "jobs": 1}]}
    assert fields["mask"]["values"] == [{"value": False, "jobs": 2}]
    assert fields["alpha"]["values"] == [{"value": 0, "jobs": 2}]
    assert set(fields) == {"looks", "mask", "alpha", "granules"}
    assert {r["tag"]: r["commit"] for r in report["index"]["repositories"]} == {
        "v9.4.7": "1" * 40, "8.7.1": "2" * 40}
    assert (evidence._REPOS["plugin"], "tags/" + "3" * 40) in calls
    assert (evidence._REPOS["isce"], "ref/tags/8.7.1") in calls
    assert not list((root / evidence._ROOT).rglob("*.py"))
    assert manifest.path.read_bytes() == before
    service.submit.assert_not_called()
    service.all_jobs.assert_called_once()

    def reject(*a, **kw):
        pytest.fail("cached evidence access made a network call")
    monkeypatch.setattr(evidence, "_get", reject)
    monkeypatch.setattr(evidence, "_api", reject)
    monkeypatch.setattr(sources, "earthdata_token", reject)
    assert evidence.snapshot(root) == report == evidence.gather(root, cfg)
    for name, digest in report["hashes"].items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest
    paths = evidence.list_paths(root)
    assert len(paths) == 6 and not any("unused" in p or "escape" in p for p in paths)
    prefix = "ASFHyP3/hyp3-isce2/v9.4.7/"
    path = prefix + "src/example.py"
    assert evidence.list_paths(root, prefix=prefix, contains="EXAMPLE") == [path]
    row = evidence.read_lines(root, path, 2, 3)
    assert row["total_lines"] == 3 and row["text"] == 'Parameter = "Value"\n# empty? [abc].*'
    assert row["commit"] == "1" * 40 and row["sha256"] == hashlib.sha256(_CODE).hexdigest()
    assert evidence.search(root, "[ABC].*", prefix=prefix) == [
        {"path": path, "line": 3, "text": "# empty? [abc].*"}]
    assert len(evidence.search(root, "pArAmEtEr", prefix=prefix, limit=1)) == 1
    readmes = evidence.read_lines(root, "metadata/readmes.jsonl")
    sample = json.loads(readmes["text"].splitlines()[0])
    assert sample["plugin"]["start_line"] == 2 and sample["plugin"]["end_line"] == 3
    rows = evidence.read_lines(root, "metadata/jobs.jsonl")
    assert [json.loads(line)["job_id"] for line in rows["text"].splitlines()] == ["fixture-0", "fixture-1"]
    for forbidden in ("private", "example.invalid", "requested", "unregistered"):
        assert forbidden not in json.dumps([report, rows, readmes])


@pytest.mark.parametrize("kind", ["readme", "metadata", "repository", "link"])
def test_modified_evidence_is_never_reused_as_proof(tmp_path, monkeypatch, kind):
    root, cfg, jobs, manifest = _case(tmp_path, count=1)
    _fake(monkeypatch, jobs)
    report = evidence.gather(root, cfg)
    if kind == "readme":
        source = manifest.root / manifest.data["entries"][0]["path"]
        source.write_text("different product")
        changed = evidence.gather(root, cfg)
        assert not changed["ok"] and not changed["index"]["versions"]
        return
    bundle = next(root / path for path in report["hashes"] if path.endswith(".zip"))
    if kind == "metadata":
        (root / evidence._ROOT / "metadata/jobs.jsonl").write_text("other")
    elif kind == "repository":
        bundle.write_bytes(b"wrong archive")
    else:
        other = tmp_path / "copy"
        bundle.rename(other)
        bundle.symlink_to(other)
    with pytest.raises(ValueError):
        evidence.snapshot(root)
    with pytest.raises(ValueError):
        evidence.search(root, "parameter")


def test_missing_or_wrong_job_is_not_substituted(tmp_path, monkeypatch):
    root, cfg, jobs, _ = _case(tmp_path)
    jobs[0]["job_parameters"]["granules"] = ["other", "pair"]
    _fake(monkeypatch, jobs[:1])
    report = evidence.gather(root, cfg)
    assert not report["ok"] and report["issues"]["granule_mismatch"] == 1
    assert report["index"]["job_parameters"]["matched_jobs"] == 0
    assert report["issues"]["job_parameters_unavailable"] == 2


def test_mismatched_archive_does_not_authorize_code(tmp_path, monkeypatch):
    root, cfg, jobs, _ = _case(tmp_path)
    _fake(monkeypatch, jobs, tamper=True)
    report = evidence.gather(root, cfg)
    assert not report["ok"] and report["issues"]
    assert not report["index"]["repositories"]
    assert set(evidence.list_paths(root)) == set(evidence._METADATA)


@pytest.mark.parametrize("path,start,end", [("../other", 1, 1), ("/tmp/file.py", 1, 1), ("unlisted", 1, 1),
                                             ("metadata/jobs.jsonl", 0, 1), ("metadata/jobs.jsonl", 1, 201)])
def test_line_reads_reject_unknown_paths_and_invalid_bounds(tmp_path, monkeypatch, path, start, end):
    root, cfg, jobs, _ = _case(tmp_path)
    _fake(monkeypatch, jobs)
    evidence.gather(root, cfg)
    with pytest.raises(ValueError):
        evidence.read_lines(root, path, start, end)


def test_service_failure_is_sanitized_and_snapshot_stays_offline(tmp_path, monkeypatch):
    root, cfg, jobs, _ = _case(tmp_path)
    calls, service = _fake(monkeypatch, jobs)
    service.all_jobs.side_effect = OSError("sensitive failure data")
    report = evidence.gather(root, cfg)
    assert not report["ok"] and "sensitive" not in json.dumps(report)
    assert report == evidence.snapshot(root)
    assert service.all_jobs.call_count == 1 and calls


def test_cancelled_gather_performs_no_account_or_network_call(tmp_path, monkeypatch):
    root, cfg, jobs, _ = _case(tmp_path)
    calls, service = _fake(monkeypatch, jobs)
    monkeypatch.setattr(evidence, "cancel_requested", lambda _: True)
    with pytest.raises(InterruptedError):
        evidence.gather(root, cfg)
    service.all_jobs.assert_not_called()
    assert not calls


def test_conflicting_versions_do_not_guess():
    with pytest.raises(ValueError):
        evidence._versions("hyp3-isce2 plugin version 4.1.2, running ISCE release 2.0.0 and ISCE release 9.0.0.")


def test_unavailable_github_archive_uses_pinned_bare_git(monkeypatch, tmp_path):
    repo, tag, commit = evidence._REPOS["plugin"], "v9.4.7", "1" * 40
    monkeypatch.setattr(evidence, "_resolve", lambda *a: (tag, commit))
    monkeypatch.setattr(evidence, "_github_files", Mock(side_effect=evidence.requests.ConnectionError()))
    oid = _blob(_CODE)
    calls = []

    def fake_git(cmd, *, cwd, env, input, capture_output, timeout, check):
        assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_ALLOW_PROTOCOL"] == "https"
        assert not any("TOKEN" in k for k in env)
        assert "core.hooksPath=/dev/null" in cmd and "credential.helper=" in cmd
        assert Path(cwd).is_dir() and capture_output and check and timeout > 0
        calls.append(cmd)
        if "clone" in cmd:
            assert "--bare" in cmd and "--no-checkout" in cmd and "--no-recurse-submodules" in cmd
            assert cmd[cmd.index("--branch") + 1] == tag
            assert f"https://github.com/{repo}.git" in cmd
            body = b""
        elif "rev-parse" in cmd:
            body = commit.encode()
        elif "ls-tree" in cmd:
            body = f"100644 blob {oid} {len(_CODE)}\tsrc/example.py\0".encode()
        else:
            assert cmd[-2:] == ["cat-file", "--batch"]
            assert input == (oid + "\n").encode()
            body = f"{oid} blob {len(_CODE)}\n".encode() + _CODE + b"\n"
        return SimpleNamespace(stdout=body)

    monkeypatch.setattr(evidence.subprocess, "run", fake_git)
    info, _ = evidence._repository(tmp_path, repo, "9.4.7")
    assert info["commit"] == commit and info["files"] == 1
    assert len(calls) == 4
    with pytest.raises(ValueError, match="已解析提交"):
        evidence._git_files(tmp_path, repo, "9.4.7", (tag, "2" * 40))


def test_network_failure_retry_reuses_jobs_and_other_repository(tmp_path, monkeypatch):
    root, cfg, jobs, _ = _case(tmp_path)
    calls, service = _fake(monkeypatch, jobs)
    actual = evidence._repository

    def fail_one(root, repo, version):
        if repo == evidence._REPOS["plugin"]:
            raise evidence.requests.ConnectionError("private credentials")
        return actual(root, repo, version)

    monkeypatch.setattr(evidence, "_repository", fail_one)
    prior = evidence.gather(root, cfg)
    assert not prior["ok"] and len(prior["index"]["repositories"]) == 1
    assert "private" not in json.dumps(prior)
    calls.clear()
    monkeypatch.setattr(evidence, "_repository", actual)
    report = evidence.gather(root, cfg)
    assert report["ok"] and len(report["index"]["repositories"]) == 2
    assert {repo for repo, _ in calls} == {evidence._REPOS["plugin"]}
    service.all_jobs.assert_called_once()
