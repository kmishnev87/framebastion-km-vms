"""The real updater lifecycle and the schema gate must agree, not bypass it."""
from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.services import schema_update_control as control
from app.services import schema_update_pipeline as pipeline
from test_stage661_activation_convergence import bridge


ROOT = Path(__file__).resolve().parents[3]
REQUEST = "update-" + "1" * 32
COMMIT = "2" * 40
VERSION = "0.8.25"


def status_payload(status: str) -> dict:
    return {"schema_version": 1, "request_id": REQUEST, "status": status,
            "target_version": VERSION, "expected_commit": COMMIT,
            "source": {"commit": COMMIT, "version": VERSION}}


def test_every_real_helper_status_is_recognized_by_schema_reader():
    tree = ast.parse((ROOT / "scripts/km-vms-update-helper.py").read_text())
    assignments = {node.targets[0].id: node.value for node in tree.body
                   if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)}
    assert ast.literal_eval(assignments["RUNNING"]) <= control.ACTIVE_UPDATE_STATUSES
    assert ast.literal_eval(assignments["TERMINAL"]) <= control.TERMINAL_UPDATE_STATUSES


@pytest.mark.parametrize("status", ["preparing", "staging", "activating", "reconnecting", "rolling_back", "failed_rolled_back"])
def test_lifecycle_status_is_parsed_without_changing_its_meaning(tmp_path, monkeypatch, status):
    path = tmp_path / "status.json"
    path.write_text(json.dumps(status_payload(status)))
    monkeypatch.setattr(control, "UPDATE_STATUS_PATH", path)
    assert control._read_update_status_for_execution()["status"] == status


@pytest.mark.parametrize("status", ["preparing", "staging", "applying"])
def test_pre_mutation_phase_still_binds_exact_request_release_and_commit(status):
    control._validate_matching_active_update_status(
        status_payload(status), request_id=REQUEST, request_profile="current",
        request_target_version=VERSION, target_release=VERSION, target_commit=COMMIT,
    )
    for field, wrong in [("request_id", "update-" + "3" * 32),
                         ("expected_commit", "3" * 40), ("target_version", "0.8.99"),
                         ("source", {"commit": "3" * 40})]:
        changed = status_payload(status) | {field: wrong}
        with pytest.raises(control.SchemaControlError, match="schema_execution_active_status_mismatch"):
            control._validate_matching_active_update_status(
                changed, request_id=REQUEST, request_profile="current",
                request_target_version=VERSION, target_release=VERSION, target_commit=COMMIT,
            )


@pytest.mark.parametrize("status", ["activating", "reconnecting", "rolling_back", "failed_rolled_back", "arbitrary_status"])
def test_post_mutation_and_unknown_stages_never_admit_ddl(status):
    with pytest.raises(control.SchemaControlError, match="schema_execution_active_status_mismatch"):
        control._validate_matching_active_update_status(
            status_payload(status), request_id=REQUEST, request_profile="current",
            request_target_version=VERSION, target_release=VERSION, target_commit=COMMIT,
        )


@pytest.mark.parametrize("status", ["preparing", "activating", "reconnecting"])
def test_completed_schema_can_start_target_during_activation_only_after_authority_validation(monkeypatch, status):
    payload = status_payload(status)
    context = SimpleNamespace(request_id=REQUEST, target_release=VERSION, target_commit=COMMIT)
    completed = SimpleNamespace(state="completed", request_id=REQUEST, target_release=VERSION, target_commit=COMMIT)
    monkeypatch.setattr(control, "forward_runtime_startup_noop", lambda _db: False)
    monkeypatch.setattr(control, "_read_update_status_for_execution", lambda: payload)
    monkeypatch.setattr(control, "schema_execution_authority_presence", lambda: {"request": True, "pre_overlay_identity": True})
    monkeypatch.setattr(control, "read_regular_json", lambda *_args, **_kwargs: {"request_id": REQUEST, "source": {"version": VERSION}})
    monkeypatch.setattr(control, "validate_update_request", lambda _value: "current")
    monkeypatch.setattr(control, "target_identity", lambda *_args, **_kwargs: (VERSION, COMMIT))
    monkeypatch.setattr(control, "_schema_control_row_for_execution", lambda _db: completed)
    checked = []
    monkeypatch.setattr(control, "_validate_completed_terminal_authority", lambda _db: (checked.append(True) or context))
    assert control.resolve_schema_execution_mode(object()) == "exact_target_noop"
    assert checked == [True]
    payload["expected_commit"] = "f" * 40
    with pytest.raises(control.SchemaControlError, match="schema_execution_active_status_mismatch"):
        control.resolve_schema_execution_mode(object())
    payload["expected_commit"] = COMMIT
    def missing_receipt(_db):
        raise control.SchemaControlError("schema_gate_receipt_missing")
    monkeypatch.setattr(control, "_validate_completed_terminal_authority", missing_receipt)
    with pytest.raises(control.SchemaControlError, match="schema_gate_receipt_missing"):
        control.resolve_schema_execution_mode(object())


@pytest.mark.parametrize("error,reason", [
    (control.SchemaControlError("schema_execution_active_status_mismatch"), "schema_execution_active_status_mismatch"),
    (RuntimeError("postgresql://sensitive-example must never be logged"), "schema_pipeline_unexpected"),
])
def test_cli_retains_only_stable_failure_code(monkeypatch, capsys, error, reason):
    def failed(_args):
        raise error
    monkeypatch.setattr(pipeline, "main", failed)
    assert pipeline.cli(["--migrate"]) == 1
    output = capsys.readouterr()
    assert output.err == f"schema_failure_reason={reason}\n"
    assert output.out == ""


def test_bridge_failure_reason_is_bounded_single_machine_code():
    def parse(value):
        return bridge.schema_pipeline_failure_reason(subprocess.CompletedProcess([], 1, "", value), "schema_update_failed")
    assert parse("schema_failure_reason=schema_execution_active_status_mismatch\n") == "schema_execution_active_status_mismatch"
    for unsafe in ["raw sensitive traceback", "schema_failure_reason=not a machine code\n",
                   "schema_failure_reason=" + "a" * 81,
                   "schema_failure_reason=first\nschema_failure_reason=second\n"]:
        assert parse(unsafe) == "schema_update_failed"


def terminal_fixture(tmp_path):
    root = tmp_path / "data/update-control"
    root.mkdir(parents=True)
    request = {
        "schema_version": 1, "intent": "apply_update", "confirmed": True,
        "request_id": REQUEST, "requested_at": "2026-11-27T00:00:00Z",
        "source": {"version": VERSION, "commit": COMMIT},
    }
    (root / "schema-update-request.json").write_text(json.dumps(request))
    journal = {
        "request_id": REQUEST, "phase": "quiescing",
        "target": {"version": VERSION, "commit": COMMIT},
        "previous": {"commit": "a" * 40},
        "created_at": "2026-11-27T00:00:00.100Z", "updated_at": "2026-11-27T00:00:02.100Z",
    }
    return request, journal, root / "update-status.json"


def test_terminal_status_lifecycle_feeds_the_unmodified_schema_gate(tmp_path, monkeypatch):
    request, journal, path = terminal_fixture(tmp_path)
    assert bridge.terminal_schema_request(tmp_path, REQUEST) == request
    monkeypatch.setattr(control, "UPDATE_STATUS_PATH", path)
    profile = control.validate_update_request(request)
    with bridge.terminal_activation_admission(tmp_path, request, target=journal["target"]):
        bridge.update_terminal_activation_status(tmp_path, journal, claim=request)
    active = control._read_update_status_for_execution()
    assert active["status"] == "preparing"
    control._validate_matching_active_update_status(
        active, request_id=REQUEST, request_profile=profile, request_target_version=VERSION,
        target_release=VERSION, target_commit=COMMIT,
    )
    bridge.update_terminal_activation_status(tmp_path, journal | {"phase": "activating"})
    switching = control._read_update_status_for_execution()
    with pytest.raises(control.SchemaControlError, match="schema_execution_active_status_mismatch"):
        control._validate_matching_active_update_status(
            switching, request_id=REQUEST, request_profile=profile, request_target_version=VERSION,
            target_release=VERSION, target_commit=COMMIT,
        )
    control._validate_matching_active_update_status(
        switching, request_id=REQUEST, request_profile=profile, request_target_version=VERSION,
        target_release=VERSION, target_commit=COMMIT, schema_completed=True,
    )
    bridge.update_terminal_activation_status(
        tmp_path, journal | {"phase": "completed", "target_verified": True},
    )
    payload = control._read_update_status_for_execution()
    assert payload["installed_commit"] == COMMIT
    control._validate_matching_completed_update_status(
        payload, context=SimpleNamespace(
            request=request, request_id=REQUEST, target_release=VERSION, target_commit=COMMIT,
        ),
    )
    bridge.update_terminal_activation_status(
        tmp_path, journal | {"phase": "failed_rolled_back", "failure_category": "target_health_failed"},
    )
    payload = control._read_update_status_for_execution()
    assert payload["installed_commit"] == journal["previous"]["commit"]
    assert payload["commit_verified"] is False and payload["status"] == "failed_rolled_back"


@pytest.mark.parametrize("other_owner", ["active_status", "active_web", "active_restore"])
def test_terminal_does_not_replace_another_active_maintenance_operation(tmp_path, other_owner):
    request, journal, status_path = terminal_fixture(tmp_path)
    if other_owner == "active_status":
        path = status_path
        value = status_payload("preparing") | {"request_id": "update-" + "e" * 32}
    elif other_owner == "active_web":
        path = status_path.with_name("update-request.json")
        value = {"state": "admitted"}
    else:
        path = tmp_path / "data/restore-control/restore-request.json"
        path.parent.mkdir()
        value = {"state": "claimed"}
    path.write_text(json.dumps(value))
    with pytest.raises(bridge.BridgeError) as excinfo:
        with bridge.terminal_activation_admission(tmp_path, request, target=journal["target"]):
            pytest.fail("maintenance must not be taken from another owner")
    assert excinfo.value.code == "terminal_admission_busy"
    assert json.loads(path.read_text()) == value


def test_terminal_does_not_publish_for_a_different_target_or_change_helper_status(tmp_path):
    request, journal, path = terminal_fixture(tmp_path)
    helper_payload = status_payload("applying")
    path.write_text(json.dumps(helper_payload))
    bridge.update_terminal_activation_status(tmp_path, journal)
    assert json.loads(path.read_text()) == helper_payload
    with pytest.raises(bridge.BridgeError) as excinfo:
        with bridge.terminal_activation_admission(
            tmp_path, request, target=journal["target"] | {"commit": "f" * 40},
        ):
            pytest.fail("request must match the sealed target")
    assert excinfo.value.code == "terminal_request_target_mismatch"


def test_terminal_schema_request_uses_the_verified_owner_and_real_actor_contract(tmp_path):
    request, _journal, path = terminal_fixture(tmp_path)
    sql = create_engine("sqlite://")
    with Session(sql) as db:
        db.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, role TEXT, is_active BOOLEAN)"))
        db.execute(text("INSERT INTO users VALUES (1, 'observer', 'observer', true), (5, 'retired', 'owner', false)"))
        with pytest.raises(control.SchemaControlError, match="terminal_schema_owner_not_unique"):
            pipeline.terminal_schema_owner(db)
        db.execute(text("INSERT INTO users VALUES (12, 'local-owner', 'owner', true)"))
        owner_id = pipeline.terminal_schema_owner(db)
        assert owner_id == 12
        enriched = bridge.terminal_request_with_owner(request, owner_id)
        path.with_name("schema-update-request.json").write_text(json.dumps(enriched))
        assert bridge.terminal_schema_request(tmp_path, REQUEST) == enriched
        assert control.validate_update_request(enriched) == "historical"
        assert control.actor_snapshot(db, enriched, installed_version="1.0.14") == (12, "local-owner", "owner")
        db.execute(text("INSERT INTO users VALUES (19, 'other-owner', 'owner', true)"))
        with pytest.raises(control.SchemaControlError, match="terminal_schema_owner_not_unique"):
            pipeline.terminal_schema_owner(db)


@pytest.mark.parametrize(
    "result,fence_clear,should_stop",
    [
        ("failed_rolled_back", True, False),
        ("completed", True, False),
        ("failed_rolled_back", False, True),
        ("blocked", False, True),
        ("", True, True),
    ],
)
def test_terminal_failure_handler_preserves_only_verified_runtime(result, fence_clear, should_stop):
    source = (ROOT / "scripts/update.sh").read_text(encoding="utf-8")
    functions = [re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", source).group()
                 for name in ("fail", "verified_slot_owns_writers")]
    fixture = "\n".join(functions) + "\n" + """
SCHEMA_MUTATION_STARTED=1
COMPOSE_COMMON_LOADED=1
SCHEMA_WRITERS_STOPPED=0
DRY_RUN=1
APP_DIR=.
PHASE=activation
SLOT_ACTIVATION_RESULT=$1
refresh_schema_mutation_truth() { return 0; }
write_helper_progress() { return 0; }
writer_start_allowed() { [ "$FENCE_CLEAR" = yes ]; }
compose_with_archive_roots() { echo "$*" >&3; }
export FENCE_CLEAR=$2
fail 'test activation result'
"""
    done = subprocess.run(["sh", "-c", "exec 3>&1\n" + fixture, "test", result, "yes" if fence_clear else "no"],
                          capture_output=True, text=True, check=False)
    assert done.returncode == 1
    assert "test activation result" in done.stderr
    assert ("stop api recorder" in done.stdout) is should_stop
