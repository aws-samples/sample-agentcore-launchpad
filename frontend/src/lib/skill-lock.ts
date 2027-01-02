import type { SkillContentLock } from "./api";

/**
 * Why the files of a Skill cannot be changed by who is signed in, and whom to ask: agents
 * use it that they may not deploy (`content_lock` of a Registry record). Undefined when they
 * can be. Agents they cannot see are never named.
 */
export function skillLockReason(
  t: (key: string, opts?: Record<string, unknown>) => string,
  record: { content_lock?: SkillContentLock | null } | null | undefined,
): string | undefined {
  const lock = record?.content_lock;
  if (!lock) return undefined;
  const names = lock.agents.join(t("skillLock.comma"));
  const users = !names ? t("skillLock.hidden") : lock.others ? t("skillLock.namedAndHidden", { names }) : names;
  return t(`skillLock.${lock.ask}`, { users });
}
