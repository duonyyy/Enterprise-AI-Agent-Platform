/** Recovery metadata only; never persist question, answer, token or hidden instructions. */
export interface RunIntent { actor: string; workspace: string; version: string; key: string; environment?: string }
export interface IntentStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}
export function intentStorageKey(actor: string, workspace: string): string {
  return `run-intent:v1:${encodeURIComponent(actor)}:${encodeURIComponent(workspace)}`;
}
export function readRunIntent(storage: IntentStorage, actor: string, workspace: string): RunIntent | null {
  const raw = storage.getItem(intentStorageKey(actor, workspace));
  if (!raw) return null;
  const value: unknown = JSON.parse(raw);
  if (typeof value !== "object" || value === null) throw new Error("Invalid pending intent");
  const intent = value as Partial<RunIntent>;
  if (intent.actor !== actor || intent.workspace !== workspace || typeof intent.version !== "string"
    || typeof intent.key !== "string" || !intent.key || intent.key.length > 200) throw new Error("Invalid pending intent");
  return { actor, workspace, version: intent.version, key: intent.key,
    ...(typeof intent.environment === "string" ? { environment: intent.environment } : {}) };
}
export function storeRunIntent(storage: IntentStorage, intent: RunIntent): void {
  const previous = readRunIntent(storage, intent.actor, intent.workspace);
  if (previous && (previous.key !== intent.key || previous.version !== intent.version || previous.environment !== intent.environment)) {
    throw new Error("An unresolved run intent already exists");
  }
  storage.setItem(intentStorageKey(intent.actor, intent.workspace), JSON.stringify({
    actor: intent.actor, workspace: intent.workspace, version: intent.version, key: intent.key, environment: intent.environment,
  }));
}
export function clearRunIntent(storage: IntentStorage, intent: RunIntent): void {
  if (readRunIntent(storage, intent.actor, intent.workspace)?.key === intent.key) {
    storage.removeItem(intentStorageKey(intent.actor, intent.workspace));
  }
}
