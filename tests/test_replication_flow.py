import json
import pytest

from researchclaw.ideation.store import fingerprint
from researchclaw.worker import catalogue_gate as gate
from researchclaw.research_loop.common import write_json
from researchclaw.research_loop import fixed_execution


def test_catalogue_gate_member_identity():
    output = {"eligible": True, "gates":{"a":True}, "counts":{"g":2}, "members":{"g":["a","b"]},
              "unmeasured":["pixel quality"]}
    gate.check(output)
    with pytest.raises(ValueError):
        gate.check({**output,"members":{"g":["a","a"]}})
    with pytest.raises(ValueError):
        gate.check({**output,"eligible": False})


def test_stopped_catalogue_cannot_queue(tmp_path, monkeypatch):
    root = tmp_path / "parent"
    selection = {"proposal":{"targets":[],"acquisitions":[]},"estimates":{}}
    link = {"registered_protocol":{"independent_catalogue":{"selection":selection}}, "protocol_hash":"a"}
    key = fingerprint([link,{}])
    path = tmp_path / "replications/parent/catalogue_checks" / key / "receipt.json"
    write_json(path, {"ok":False,"inputs":key,"registered":"a","review":{"decision":"stop"}})
    with pytest.raises(ValueError,match="禁止"):
        gate.verify_catalogue(root,link)
    assert not list(tmp_path.glob("rc-*/job.json"))


def test_only_one_formal_authorization(tmp_path, monkeypatch):
    from researchclaw.research_loop import preflight
    checks = {"verdict":"proceed","ok":True}
    link = {"registered_protocol":{"frozen_implementation":{"code_hash":"old"}},"protocol_hash":"reg"}
    monkeypatch.setattr(fixed_execution, "verify_registration", lambda r: link)
    monkeypatch.setattr(preflight, "verify_preflight", lambda r: checks)
    write_json(tmp_path / "stage-10/execution_acceptance.json", {"ok":True,"node":"nA","code_hash":"new"})
    record = {"node":"nA", "code_hash":"new", "protocol_hash":"reg", "preflight_hash":fingerprint(checks),
              "parent_code_hash":"old","assessment":"ok", "issues":[], "ok":True,
              "method_locked":True, "no_holdout_in_validation":True,"controls_complete":True}
    write_json(tmp_path / "stage-10/replication_implementation.json",record)
    with pytest.raises(ValueError):
        fixed_execution.authorize_once(tmp_path,"nB")
    fixed_execution.authorize_once(tmp_path,"nA")
    with pytest.raises(ValueError):
        fixed_execution.authorize_once(tmp_path,"nA")
    from researchclaw.experiment.formal import _save, _outputs
    key = f"{tmp_path.name[-6:]}-nA"
    work = tmp_path/".formal_runs"
    (work/key).mkdir(parents=True)
    _save(work/f"{key}.state.json",{"binding":"unchanged"})
    fixed_execution.authorize_once(tmp_path,"nA")
    (work/key/"results.json").write_bytes(b"{}")
    _save(work/f"{key}.finished.json",{"outputs":_outputs(work/key)})
    fixed_execution.finish_once(tmp_path,b"{}")
    fixed_execution.authorize_once(tmp_path,"nA")
    fixed_execution.finish_once(tmp_path,b"{}")
    (work/key/"results.json").write_bytes(b"changed")
    with pytest.raises(ValueError):
        fixed_execution.authorize_once(tmp_path,"nA")
    with pytest.raises(ValueError):
        fixed_execution.finish_once(tmp_path,b'{"x":1}')
    receipt = json.loads((tmp_path / "replication_execution.json").read_text())
    assert receipt["status"] == "completed" and receipt["node"] == "nA"


def test_preflight_must_precede_code_generation(tmp_path,monkeypatch):
    from researchclaw.pipeline.stage_impls import _code_generation
    from researchclaw.pipeline.stages import StageStatus
    write_json(tmp_path / "replication.json", {})
    def reject(*args):
        raise ValueError("preflight failed")
    monkeypatch.setattr(fixed_execution,"implement",reject)
    result = _code_generation._execute_code_generation(tmp_path/"stage-10",tmp_path,None,None)
    assert result.status == StageStatus.FAILED and "preflight" in result.error
    assert not (tmp_path / "stage-10/experiment").exists()
