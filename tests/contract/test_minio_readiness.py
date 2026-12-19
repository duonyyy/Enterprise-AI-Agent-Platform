"""Regression for the post-merge MinIO admin-startup race."""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import test_minio_fixture as fixture


def test_alias_retries_initialization_then_succeeds(monkeypatch):
    calls = []
    waits = []

    def execute(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) < 3:
            raise RuntimeError("Server not initialized yet, please try again.")
        return "alias configured"

    monkeypatch.setattr(fixture, "docker", execute)
    monkeypatch.setattr(fixture.Event, "wait", lambda self, delay: waits.append(delay))
    fixture.configure_minio_alias("owned-container", "fixture-secret")
    assert len(calls) == 3
    assert waits == [0.3, 0.3]
    assert all(1 <= call[1]["timeout"] <= 10 for call in calls)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("Access Denied"),
        RuntimeError("Docker daemon unavailable"),
        subprocess.TimeoutExpired("docker", 10),
    ],
)
def test_alias_does_not_retry_other_failures(monkeypatch, error):
    calls = []

    def execute(*args, **kwargs):
        calls.append(args)
        raise error

    monkeypatch.setattr(fixture, "docker", execute)
    with pytest.raises(type(error)) as caught:
        fixture.configure_minio_alias("owned-container", "fixture-secret")
    assert caught.value is error
    assert len(calls) == 1


def test_alias_stops_at_deadline_without_secret_in_error(monkeypatch):
    ticks = iter([0, 0, 40])
    monkeypatch.setattr(fixture.time, "monotonic", lambda: next(ticks))

    def execute(*args, **kwargs):
        raise RuntimeError("Server not initialized yet, please try again.")

    monkeypatch.setattr(fixture, "docker", execute)
    with pytest.raises(RuntimeError, match="admin readiness timed out") as caught:
        fixture.configure_minio_alias("owned-container", "fixture-secret")
    assert "fixture-secret" not in str(caught.value)
