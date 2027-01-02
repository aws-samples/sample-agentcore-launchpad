// What looks like a secret, and which programs run next to the agent: for a form that is not
// saved yet. The same rules as the backend's `services/command_access.py`.

const SECRET_NAME =
  /(secret|passw(or)?d|passphrase|token|credential|api[-_]?key|access[-_]?key|private[-_]?key|authorization|cookie|signature|\bkey\b|[-_]key$|^key[-_]|[-_]pwd$|^pwd$)/i;
const SECRET_VALUE =
  /(^(bearer|basic|token)\s+\S{6,}|^(sk|pk|rk|xox[a-z]|gh[pousr]|glpat|AKIA|ASIA)[-_A-Za-z0-9]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY|:\/\/[^/\s:@]+:[^/\s@]+@)/i;
const NOT_SECRET = /(^(LAUNCHPAD_|OTEL_|MODEL_ID$|MEMORY_)|(_ARN|_ID|_URL|_NAME|_REGION)$)/;

function looksSecret(name: string, value: unknown): boolean {
  if (typeof value !== "string" || !value.trim() || value.startsWith("${arn:")) return false;
  return SECRET_VALUE.test(value.trim()) || (SECRET_NAME.test(name) && !NOT_SECRET.test(name));
}

interface McpEntry {
  command?: unknown;
  url?: unknown;
  headers?: Record<string, unknown>;
  env?: Record<string, unknown>;
}

function mcpEntries(json: string): [string, McpEntry][] {
  try {
    const parsed: unknown = JSON.parse(json || "{}");
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return [];
    return Object.entries(parsed).filter((e): e is [string, McpEntry] => !!e[1] && typeof e[1] === "object");
  } catch {
    return [];
  }
}

/** Names of the variables that look like secrets; never a value. */
export function secretEnvNames(rows: { key: string; value: string }[]): string[] {
  return rows.filter((r) => looksSecret(r.key, r.value)).map((r) => r.key);
}

/** `server: Header` for what looks like a secret in an MCP configuration. */
export function secretMcpNames(json: string): string[] {
  return mcpEntries(json).flatMap(([server, entry]) => [
    ...[...Object.entries(entry.headers ?? {}), ...Object.entries(entry.env ?? {})]
      .filter(([name, value]) => looksSecret(name, value)).map(([name]) => `${server}: ${name}`),
    ...(looksSecret("url", entry.url) ? [`${server}: url`] : []),
  ]);
}

/** The MCP servers a Claude Agent SDK agent starts as local programs. */
export function localMcpPrograms(json: string): string[] {
  return mcpEntries(json).filter(([, entry]) => !!entry.command || !entry.url).map(([name]) => name);
}
