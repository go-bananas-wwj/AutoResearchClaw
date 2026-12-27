"""ExperimentSpec：阶段9静态校验指标方向、真实数据使用、方法清单。"""
import json

from researchclaw.pipeline.experiment_spec import (build_spec, manifest_summary, normalize_direction,
                                                   primary_direction, validate_spec, write_spec)

REQ = [{'id': 'M1', 'description': 'd', 'acceptance_test': 't', 'source_quote': 'q'}]


def _plan(**kw):
    plan = {'execution_target': {'metric_key': 'CRPS', 'direction': 'minimize'},
            'metrics': [{'metric_key': 'CRPS', 'direction': 'minimize'}],
            'method_requirements': REQ,
            'execution': {'validation_level': 'synthetic', 'datasets': [{'id': 's', 'kind': 'synthetic'}]}}
    plan.update(kw)
    return plan


def test_direction_normalization():
    assert normalize_direction('lower_better') == 'minimize' and normalize_direction('maximize') == 'maximize'
    assert normalize_direction('closer_to_nominal') is None


def test_contradictory_primary_direction_rejected():
    # The real stage-09 failure: execution_target maximize vs scoring_direction lower_better.
    plan = _plan(execution_target={'metric_key': 'CRPS', 'direction': 'maximize'},
                 metrics=[{'metric_key': 'CRPS', 'direction': 'maximize', 'scoring_direction': 'lower_better'}])
    spec = build_spec(plan, {}, {}, metric_key='CRPS', metric_direction='minimize')
    errors = validate_spec(spec, plan)
    assert any('方向矛盾' in e for e in errors)


def test_missing_direction_rejected():
    plan = _plan()
    spec = build_spec(plan, {}, {}, metric_key='CRPS', metric_direction='')
    assert any('方向未确定' in e for e in validate_spec(spec, plan))


def test_synthetic_only_plan_rejected_when_real_data_available(tmp_path):
    root = tmp_path / 'real'
    root.mkdir()
    (root / 'data_manifest.json').write_text(json.dumps({'entries': [
        {'id': 'a', 'kind': 'insar_product', 'bytes': 10, 'site': 'xinmo'},
        {'id': 'r', 'kind': 'reference', 'source_url': 'https://doi.org/x', 'failure_date': '2017-06-24', 'site': 'xinmo'}]}))
    summary = manifest_summary(root)
    assert summary['entries'] == 2 and summary['sites'] == ['xinmo'] and summary['references'][0]['failure_date']
    plan = _plan()
    spec = build_spec(plan, {}, {'real_data': [summary]}, metric_key='CRPS', metric_direction='minimize')
    assert any('只使用合成数据' in e for e in validate_spec(spec, plan))
    plan['execution'] = {'validation_level': 'real', 'datasets': [{'id': 'r', 'kind': 'local', 'path': str(root)}]}
    spec = build_spec(plan, {}, {'real_data': [summary]}, metric_key='CRPS', metric_direction='minimize')
    assert validate_spec(spec, plan) == []


def test_spec_roundtrip_and_direction_lookup(tmp_path):
    plan = _plan()
    spec = build_spec(plan, {'topic': 't'}, {}, metric_key='CRPS', metric_direction='minimize')
    assert spec['method_requirements'][0]['passes'] is False
    write_spec(tmp_path, spec)
    assert primary_direction(tmp_path, 'maximize') == 'minimize'
    assert primary_direction(tmp_path / 'missing', 'maximize') == 'maximize'


def test_manifest_summary_tells_code_how_to_find_files(tmp_path):
    import json as _json
    from researchclaw.pipeline.experiment_spec import manifest_summary
    run = tmp_path / "runs" / "rc-x"
    run.mkdir(parents=True)
    entries = [{"id": f"a/{n}", "kind": "insar_product", "path": f"shared/p/S1_1_IW2_ABCD_{n}.tif", "bytes": 1}
               for n in ("wrapped_phase", "corr")] * 2
    (run / "data_manifest.json").write_text(_json.dumps({"files_root": str(tmp_path), "entries": entries}))
    s = manifest_summary(run)
    assert s["files_root"] == str(tmp_path) and "files_root" in s["path_rule"]
    assert s["file_variants"]["insar_product"] == {"wrapped_phase.tif": 2, "corr.tif": 2}
    assert len(s["entry_examples"]["insar_product"]) == 2


def test_manifest_summary_includes_text_file_samples(tmp_path):
    import json as _json
    from researchclaw.pipeline.experiment_spec import manifest_summary
    run = tmp_path / "runs" / "rc-x"
    run.mkdir(parents=True)
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "S1_A_meta.txt").write_text("Baseline: -18.52\nHeading: -12.4\n")
    (tmp_path / "shared" / "S1_A_phase.tif").write_bytes(b"\x00" * 8)
    entries = [{"id": "a/meta", "kind": "insar_product", "path": "shared/S1_A_meta.txt", "bytes": 1},
               {"id": "a/phase", "kind": "insar_product", "path": "shared/S1_A_phase.tif", "bytes": 8}]
    (run / "data_manifest.json").write_text(_json.dumps({"files_root": str(tmp_path), "entries": entries}))
    samples = manifest_summary(run)["file_samples"]
    assert samples == {"shared/S1_A_meta.txt": "Baseline: -18.52\nHeading: -12.4\n"}  # 二进制不取样


def test_local_path_must_be_explicit_even_when_working_directory_exists(tmp_path):
    for path in (None, "", "  ", str(tmp_path/"missing")):
        plan = _plan(execution={"validation_level":"real","datasets":[{"id":"r","kind":"local","path":path}]})
        spec = build_spec(plan,{}, {},metric_key="CRPS",metric_direction="minimize")
        assert any("数据路径" in p for p in validate_spec(spec,plan))


def test_recovery_rejects_stale_contracts_and_task_endpoint():
    from copy import deepcopy
    plan = _plan(protocol_actions={"x":{"result_key":"checks/a"}})
    base = build_spec(plan,{}, {},metric_key="CRPS",metric_direction="minimize")
    assert not validate_spec(base,plan,metric_key="CRPS",metric_direction="minimize")
    assert validate_spec(base,plan,metric_key="score",metric_direction="maximize")
    for key in ("protocol_actions","method_requirements","datasets","hashes"):
        broken=deepcopy(base)
        broken[key]=None
        assert validate_spec(broken,plan)
    changed=deepcopy(base)
    changed["method_requirements"][0]["acceptance_test"]="other"
    assert validate_spec(changed,plan)
    plan["execution_target"]["metric_key"]="score"
    assert validate_spec(build_spec(plan,{}, {},metric_key="CRPS",metric_direction="minimize"),plan)
