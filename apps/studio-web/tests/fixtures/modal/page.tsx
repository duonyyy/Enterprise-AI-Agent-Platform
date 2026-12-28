"use client";

import React, { useEffect, useState } from "react";
import { Modal, ConfirmDialog, Button } from "@enterprise/ui";
import { AgentCreateModal } from "../../../src/app/(console)/w/[workspaceId]/agents/agent-create-modal";
import { AgentPublishModal, AgentPromoteModal } from "../../../src/app/(console)/w/[workspaceId]/agents/agent-release-modal";

// Render real components without auth, backend traffic or application routes.
// Pending state is controlled by a fixture event so no real mutation is sent.
const agent = {
  agent_id: "00000000-0000-4000-8000-000000000001", slug: "fixture",
  display_name: "Fixture Agent", revision: 1, archived_at: null,
  created_at: "2026-01-01T00:00:00Z",
};
const version = {
  agent_id: agent.agent_id, agent_version_id: "00000000-0000-4000-8000-000000000002",
  version: 1, bundle_sha256: "a".repeat(64), is_immutable: true,
  created_at: agent.created_at,
};

export default function ModalFixture() {
  const [kind, setKind] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [nested, setNested] = useState(false);
  const [count, setCount] = useState(0);
  const [requests, setRequests] = useState(0);
  const [submissions, setSubmissions] = useState(0);
  useEffect(() => {
    const updatePending = (event: Event) => {
      if (event instanceof CustomEvent) setPending(event.detail === true);
    };
    window.addEventListener("fixture:pending", updatePending);
    return () => window.removeEventListener("fixture:pending", updatePending);
  }, []);
  const close = () => setKind(null);
  const guardedClose = () => {
    setRequests((value) => value + 1);
    if (!pending) close();
  };

  return <main style={{ minHeight: "200vh", padding: 24 }}>
    <output id="requests">{requests}</output>
    <output id="submissions">{submissions}</output>
    {["basic", "datafocus", "disabled-focus", "empty", "nested", "guarded", "create", "publish", "promote", "confirm"].map((item) =>
      <Button key={item} id={`open-${item}`} onClick={() => setKind(item)}>Open {item}</Button>)}
    <Button id="background">Background action</Button>
    <AgentCreateModal workspaceId="modal-fixture" isOpen={kind === "create"} onClose={close}
      onSubmit={() => {
        setPending(true);
        setSubmissions((value) => value + 1);
        return new Promise<boolean>((resolve) => {
          window.addEventListener("fixture:complete-create", () => {
            setPending(false);
            resolve(false);
          }, { once: true });
        });
      }}
      isSubmitting={pending} onClearError={() => {}} />
    <AgentPublishModal isOpen={kind === "publish"} targetAgent={agent} onClose={close}
      idempotencyKey="fixture-only" expectedRevision={1} isPublishing={pending}
      publishReceipt={null} publishMessage={null} isRecoveredIntent={false}
      pendingCreatedAt={null} onConfirmPublish={() => setPending(true)}
      onCreateFreshIntent={() => {}} onCopyText={() => {}} copiedKey={null}
      onGoToOverview={close} />
    <AgentPromoteModal isOpen={kind === "promote"} targetVersion={version}
      agentDisplayName={agent.display_name} onClose={close} publications={[]}
      promoteEnvironment="development" onSetEnvironment={() => {}}
      isPromoting={pending} promoteError={null} promoteConflict={false}
      onConfirmPromote={() => setPending(true)} onReloadPromotionState={() => {}}
      isLoadingHistory={false} isLoadingHistoryMore={false} historyError={null} />
    <ConfirmDialog isOpen={kind === "confirm"} onClose={close}
      onConfirm={() => setPending(true)} title="Confirm fixture" message="Fixture message"
      isConfirming={pending} />
    <Modal isOpen={kind !== null && ["basic", "datafocus", "disabled-focus", "empty", "nested", "guarded"].includes(kind)}
      onClose={kind === "guarded" ? guardedClose : close}
      title="Shared fixture" description={kind === "empty" ? undefined : "Fixture description"}
      maxWidth="620px" footer={kind !== "empty" &&
        <Button id="last" disabled={pending} onClick={kind === "guarded" ? guardedClose : close}>Done</Button>}>
      {kind !== "empty" && <>
        <label>Fixture input<input id="first" disabled={kind === "disabled-focus"}
          data-autofocus={kind === "datafocus" || kind === "disabled-focus" ? "" : undefined} /></label>
        <button id="rerender" onClick={() => setCount((value) => value + 1)}>Rerender {count}</button>
        <button id="open-child" onClick={() => setNested(true)}>Open child</button>
        <Modal isOpen={nested} onClose={() => setNested(false)} title="Child fixture">
          <input aria-label="Child input" autoFocus />
        </Modal>
      </>}
    </Modal>
  </main>;
}
