"""Persistent identity log/OS lock, not native parser or authority evidence."""

import json
from uuid import uuid4

import pytest
from jobs_worker.knowledge.container_journal import ContainerJournal, ContainerJournalError

IMAGE = "sha256:" + "1" * 64


def test_exclusive_lock_and_persisted_identity_survive_new_adapter(tmp_path):
    path = (tmp_path / "cleanup.json").resolve()
    first = ContainerJournal(path, image_id=IMAGE)
    owner = uuid4().hex
    assert first.acquire() is None
    first.write("eap-c4-" + owner, owner, created=False)
    second = ContainerJournal(path, image_id=IMAGE)
    with pytest.raises(ContainerJournalError, match="container_journal_in_use"):
        second.acquire()
    first.write("eap-c4-" + owner, owner, created=True)
    first.close()
    assert second.acquire() == {
        "revision": 1,
        "name": "eap-c4-" + owner,
        "owner": owner,
        "image": IMAGE,
        "created": True,
    }
    second.clear()
    second.close()
    assert not path.exists()


@pytest.mark.parametrize(
    "fault",
    [
        "image",
        "owner",
        "name",
        "revision_bool",
        "created_int",
        "extra",
        "duplicate",
        "malformed",
        "oversize",
    ],
)
def test_corrupt_or_unbound_journal_denies_without_deleting_record(tmp_path, fault):
    path = (tmp_path / "cleanup.json").resolve()
    owner = uuid4().hex
    value = {
        "revision": 1,
        "name": "eap-c4-" + owner,
        "owner": owner,
        "image": IMAGE,
        "created": True,
    }
    if fault == "image":
        value["image"] = "sha256:" + "2" * 64
    elif fault == "owner":
        value["owner"] = "unsafe/"
    elif fault == "name":
        value["name"] = "some-shared-container"
    elif fault == "revision_bool":
        value["revision"] = True
    elif fault == "created_int":
        value["created"] = 1
    elif fault == "extra":
        value["arbitrary"] = "untrusted"
    raw = json.dumps(value)
    if fault == "duplicate":
        raw = raw[:-1] + ',"created":false}'
    elif fault == "malformed":
        raw = "{invalid"
    elif fault == "oversize":
        raw += " " * 4097
    path.write_text(raw)
    journal = ContainerJournal(path, image_id=IMAGE)
    try:
        with pytest.raises(ContainerJournalError, match="container_journal_invalid"):
            journal.acquire()
        assert path.read_text() == raw
    finally:
        journal.close()
