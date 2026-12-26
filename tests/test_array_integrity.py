import copy

import numpy as np
import pytest

from researchclaw.data_acquisition.download import sha256_file
from researchclaw.pipeline.experiment_prep import _describe_array
from researchclaw.research_loop import array_integrity as ai


def test_array_check_proves_encoding_only(tmp_path):
    path = tmp_path / "a.npz"
    np.savez(path, field=np.arange(1024, dtype=np.float32).reshape(32, 32))
    card = {"files": [{"arrays": _describe_array(path), "path": str(path), "bytes": path.stat().st_size,
                       "sha256": sha256_file(path)}]}
    evidence = ai.verify_arrays(card, tmp_path)
    assert len(evidence) == 1 and evidence[0]["registered"] != evidence[0]["bytes_only"]
    bad = copy.deepcopy(card)
    bad["files"][0]["arrays"][0]["shape"] = [64, 16]
    with pytest.raises(ValueError):
        ai.verify_arrays(bad, tmp_path)
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(ValueError):
        ai.verify_arrays(card, tmp_path)


def test_only_approved_digest_change_is_permitted():
    old = "return hashlib.sha256(np.ascontiguousarray(arr).tobytes()).hexdigest()"
    new = "return " + ai.CONTRACT.split(" = ")[1]
    reply = {"decision": "correct_digest", "reason": "missing metadata", "old": old, "new": new}
    code = "def digest(arr):\n    " + old
    assert ai.checked_change(code, reply) == code.replace(old, new)
    for altered in ({"new": "return True"}, {"old": "def digest(arr):"}, {"decision": "retain_stop"},
                    {"new": new + "; gates_passed=True"}):
        with pytest.raises(ValueError):
            ai.checked_change(code, {**reply, **altered})


def test_real_scientific_stop_or_changed_members_fail_closed():
    key = "frozen_window_set_unchanged"
    report = {"stop_conditions_triggered": [key], "gates_passed": False, key: False,
              "gates": {key: False, "enough": True}, "frozen_window_identity_detail": "array_hash_mismatch:x"}
    ai._isolated(report, [{"name": "x"}])
    with pytest.raises(ValueError):
        ai._isolated({**report, "gates": {key: False, "enough": False}}, [{"name": "x"}])
    old = {"summary": report, "members": {"n": ["a"]}}
    other = copy.deepcopy(old)
    other["members"]["n"] = ["b"]
    assert ai._invariants(old) != ai._invariants(other)
