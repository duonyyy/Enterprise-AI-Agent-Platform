import { RunConsole } from "./run-console";

export default function RunsPage({
  params,
}: {
  params: { workspaceId: string };
}) {
  return <RunConsole workspaceId={params.workspaceId} />;
}
