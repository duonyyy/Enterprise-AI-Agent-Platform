"""Production imports stay separate from explicitly requested teaching helpers."""

import os
import subprocess
import sys
from pathlib import Path


def test_production_imports_do_not_load_legacy_helpers() -> None:
    root = Path(__file__).resolve().parents[3]
    paths = [
        "apps/agent-runtime/src",
        "libs/python/platform-common/src",
        "libs/python/agent-contracts/src",
    ]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(str(root / path) for path in paths))
    script = """
import sys
import agent_runtime.execution_api
import agent_runtime.application as application
import agent_runtime.knowledge as knowledge
legacy = ['application.state_graph', 'application.approval_manager', 'application.outbox_dispatcher', 'knowledge.feast_store', 'knowledge.delta_audit_ledger']
assert all('agent_runtime.' + name not in sys.modules for name in legacy)
from agent_runtime.application import StateGraphEngine, RunState, ApprovalManager, ApprovalStatus, OutboxDispatcher
from agent_runtime.application.state_graph import StateGraphEngine as direct_graph
from agent_runtime.application.approval_manager import ApprovalManager as direct_approval
from agent_runtime.application.outbox_dispatcher import OutboxDispatcher as direct_outbox
from agent_runtime.knowledge import FeastDualStore, DeltaAuditLedger
from agent_runtime.knowledge.feast_store import FeastDualStore as direct_feast
from agent_runtime.knowledge.delta_audit_ledger import DeltaAuditLedger as direct_delta
assert (StateGraphEngine, ApprovalManager, OutboxDispatcher, FeastDualStore, DeltaAuditLedger) == (direct_graph, direct_approval, direct_outbox, direct_feast, direct_delta)
assert all(name in dir(application) for name in application.__all__)
assert all(name in dir(knowledge) for name in knowledge.__all__)
for package in (application, knowledge):
    try:
        getattr(package, 'missing_export')
    except AttributeError:
        pass
    else:
        raise AssertionError('Unknown export must raise AttributeError')
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
