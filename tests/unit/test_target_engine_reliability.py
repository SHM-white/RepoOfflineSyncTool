from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from repo_offline_sync import scan_target, target_engine
from repo_offline_sync.core import SyncError, atomic_json, load_json


def _configure_state_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    state_root = tmp_path / "state"
    state_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(target_engine, "target_state_root", lambda: state_root)
    monkeypatch.setattr(scan_target, "target_state_root", lambda: state_root)
    monkeypatch.setattr(
        target_engine,
        "load_target_config",
        lambda: {"target_id": "target-1", "pairing_token": "a" * 32},
    )
    return state_root


def _make_manifest(
    tmp_path: Path,
    *,
    package_id: str = "pkg-1",
    generation: int = 2,
    failure_policy: str = "rollback",
    service_unit: str = "app.service",
    actions: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[Path, Path]:
    dest = tmp_path / "deploy" / "current"
    dest.parent.mkdir(parents=True, exist_ok=True)
    old_release = tmp_path / "releases-old"
    old_release.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(old_release)

    pkg = tmp_path / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": "manifest-v1",
        "package_id": package_id,
        "target_id": "target-1",
        "media_id": "media-1",
        "root_repo_id": "repo-1",
        "target_commit": "b" * 40,
        "pairing_token": "a" * 32,
        "generation": generation,
        "destination": str(dest),
        "service_unit": service_unit,
        "failure_policy": failure_policy,
        "persistent_paths": [],
        "repositories": [{"repo_id": "repo-1", "target_commit": "b" * 40}],
        "actions": actions or {},
    }
    atomic_json(pkg / "manifest.json", manifest)
    return pkg, dest


def _mock_apply_deps(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    initial_service_state: str = "active",
    fail_phase: str | None = None,
) -> list[list[str]]:
    systemctl_calls: list[list[str]] = []
    new_release = tmp_path / "releases-new"
    new_release.mkdir(parents=True, exist_ok=True)

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv and argv[0] == "systemctl":
            systemctl_calls.append(list(argv))
            if argv[1] == "is-active":
                return subprocess.CompletedProcess(
                    argv, 0 if initial_service_state == "active" else 3, f"{initial_service_state}\n", ""
                )
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected subprocess call: {argv}")

    def fake_run_phase(
        manifest: dict[str, Any],
        release: Path,
        phase: str,
        context: dict[str, str],
        report: list[dict[str, Any]],
    ) -> None:
        if phase == fail_phase:
            raise SyncError(f"{phase} action failed", 8)

    monkeypatch.setattr(target_engine, "run", fake_run)
    monkeypatch.setattr(target_engine, "_import_repositories", lambda pkg, manifest: {"repo-1": "b" * 40})
    monkeypatch.setattr(target_engine, "_install_lfs", lambda pkg, manifest: [])
    monkeypatch.setattr(target_engine, "_materialize", lambda pkg, manifest: new_release)
    monkeypatch.setattr(target_engine, "_run_phase", fake_run_phase)
    return systemctl_calls


@pytest.mark.parametrize("fail_phase", ["preflight", "build", "pre_activate"])
def test_pre_activation_failure_keeps_running_old_service_under_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fail_phase: str
) -> None:
    state_root = _configure_state_root(monkeypatch, tmp_path)
    pkg, dest = _make_manifest(tmp_path, failure_policy="rollback")
    calls = _mock_apply_deps(monkeypatch, tmp_path, initial_service_state="active", fail_phase=fail_phase)

    result = target_engine.apply_package(pkg)

    assert result["status"] == "failed-preserved"
    assert result["service_state_before"] == "active"
    assert result["service_stopped"] is False
    assert [c for c in calls if c[:2] == ["systemctl", "stop"]] == []
    assert dest.resolve(strict=True) == (tmp_path / "releases-old").resolve(strict=True)
    tx = load_json(state_root / "transactions" / f"{result['transaction_id']}.json")
    assert tx["phase"] == "failed-preserved"


def test_pre_activation_failure_stops_service_when_keep_failed_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure_state_root(monkeypatch, tmp_path)
    pkg, dest = _make_manifest(tmp_path, failure_policy="keep-failed-stopped")
    calls = _mock_apply_deps(monkeypatch, tmp_path, initial_service_state="active", fail_phase="build")

    result = target_engine.apply_package(pkg)

    assert result["status"] == "failed-preserved"
    assert result["service_state_before"] == "active"
    assert result["service_stopped"] is True
    assert ["systemctl", "stop", "app.service"] in calls
    assert dest.resolve(strict=True) == (tmp_path / "releases-old").resolve(strict=True)


def test_health_failure_rolls_back_and_restarts_service(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_root = _configure_state_root(monkeypatch, tmp_path)
    pkg, dest = _make_manifest(tmp_path, failure_policy="rollback")
    calls = _mock_apply_deps(monkeypatch, tmp_path, initial_service_state="active", fail_phase="health")

    result = target_engine.apply_package(pkg)

    assert result["status"] == "failed-rolled-back"
    assert result["service_stopped"] is False
    assert dest.resolve(strict=True) == (tmp_path / "releases-old").resolve(strict=True)
    assert ["systemctl", "stop", "app.service"] in calls
    assert calls[-1] == ["systemctl", "start", "app.service"]
    tx = load_json(state_root / "transactions" / f"{result['transaction_id']}.json")
    assert tx["phase"] == "rolled-back"


def test_commit_order_writes_transaction_before_receipt_and_recovery_backfills(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_root = _configure_state_root(monkeypatch, tmp_path)
    pkg, _ = _make_manifest(tmp_path, generation=3)
    _mock_apply_deps(monkeypatch, tmp_path, initial_service_state="active")

    write_order: list[str] = []
    real_atomic_json = target_engine.atomic_json

    def tracking_atomic_json(path: Path, data: Any) -> None:
        if path.parent.name == "transactions" and data.get("phase") == "committed":
            write_order.append("tx-committed")
        elif path.parent.name == "results" and data.get("status") == "success":
            write_order.append("receipt-success")
        real_atomic_json(path, data)

    monkeypatch.setattr(target_engine, "atomic_json", tracking_atomic_json)
    result = target_engine.apply_package(pkg)
    assert write_order == ["tx-committed", "receipt-success"]

    # Simulate crash after transaction commit before receipt write.
    tx_id = result["transaction_id"]
    receipt_path = state_root / "results" / f"{tx_id}.json"
    receipt_path.unlink()
    assert scan_target._installed_generations() == {"repo-1": 3}

    recovered = target_engine.recover_transactions()
    assert any("backfilled committed receipt" in msg for msg in recovered)
    assert load_json(receipt_path)["status"] == "success"
    assert scan_target._installed_generations() == {"repo-1": 3}
    pending_path = state_root / "pending-results" / "media-1" / f"{tx_id}.json"
    assert pending_path.is_file()


def test_interrupted_health_checked_with_stale_success_receipt_rolls_back_and_reconciles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_root = _configure_state_root(monkeypatch, tmp_path)
    pkg, dest = _make_manifest(tmp_path, package_id="pkg-5", generation=5)
    calls = _mock_apply_deps(monkeypatch, tmp_path, initial_service_state="active")

    old_release = (tmp_path / "releases-old").resolve(strict=True)
    new_release = (tmp_path / "releases-new").resolve(strict=True)
    dest.unlink()
    dest.symlink_to(new_release)

    tx_id = "deadbeef01"
    tx_path = state_root / "transactions" / f"{tx_id}.json"
    result_path = state_root / "results" / f"{tx_id}.json"
    pending_path = state_root / "pending-results" / "media-1" / f"{tx_id}.json"
    atomic_json(
        tx_path,
        {
            "schema": "transaction-v1",
            "transaction_id": tx_id,
            "package_id": "pkg-5",
            "target_id": "target-1",
            "root_repo_id": "repo-1",
            "media_id": "media-1",
            "generation": 5,
            "destination": str(dest),
            "service_unit": "app.service",
            "service_state_before": "active",
            "failure_policy": "rollback",
            "previous_symlink": str(old_release),
            "adopted_original": None,
            "phase": "health-checked",
        },
    )
    stale = {
        "schema": "result-v1",
        "transaction_id": tx_id,
        "package_id": "pkg-5",
        "root_repo_id": "repo-1",
        "generation": 5,
        "status": "success",
        "active_release": str(new_release),
    }
    atomic_json(result_path, stale)
    atomic_json(pending_path, stale)

    # Before recovery, stale success receipt must NOT be trusted.
    assert scan_target._installed_generations() == {}
    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    assert target_engine._existing_success(manifest) is None

    recovered = target_engine.recover_transactions()
    assert any("rolled back" in msg for msg in recovered)
    assert dest.resolve(strict=True) == old_release
    assert load_json(tx_path)["phase"] == "rolled-back"
    assert load_json(result_path)["status"] == "failed-rolled-back"
    assert load_json(pending_path)["status"] == "failed-rolled-back"
    assert scan_target._installed_generations() == {}
    assert ["systemctl", "start", "app.service"] in calls
