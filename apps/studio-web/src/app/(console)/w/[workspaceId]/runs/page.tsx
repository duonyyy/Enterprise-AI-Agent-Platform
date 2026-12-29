import { RunConsole } from "./run-console";

export default async function RunsPage({
  params,
}: {
  params: Promise<{ workspaceId: string }>;
}) {
  const { workspaceId } = await params;
  return <RunConsole workspaceId={workspaceId} />;
}
