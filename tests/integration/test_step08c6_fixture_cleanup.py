"""Owned Redis fixture must reap its own anonymous image-declared volume."""

import json

import pytest
from test_postgres_fixture import docker, verify_owned

from tests.integration.test_run_admission_real_postgres import owned_redis_cluster

pytestmark = pytest.mark.integration


def test_owned_redis_fixture_removes_only_its_verified_container_anonymous_volume():
    with owned_redis_cluster() as resource:
        verify_owned(resource)
        mounts = json.loads(
            docker("inspect", "--format", "{{json .Mounts}}", resource["container_id"])
        )
        volumes = [m["Name"] for m in mounts if m["Type"] == "volume"]
        assert volumes
        for name in volumes:
            record = json.loads(docker("volume", "inspect", name))[0]
            assert "com.docker.volume.anonymous" in record["Labels"]
    remaining = set(docker("volume", "ls", "-q").split())
    assert not remaining.intersection(volumes)
