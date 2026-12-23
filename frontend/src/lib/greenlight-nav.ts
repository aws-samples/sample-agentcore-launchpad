import { useEffect, useSyncExternalStore } from "react";

import { useAuth } from "../auth/auth-context";
import { scopeKey, useProject } from "../workspace/project-context";
import { useWorkspace } from "../workspace/workspace-context";
import { greenlightApi } from "./api/greenlight";
import type { AccessProject } from "./api/projects";
import { offered } from "./greenlight";

/**
 * Whether the consoles' menus and ⌘K list Greenlight for this caller. An administrator
 * always sees the entry (its page says why Greenlight is off or not ready). Anyone else
 * sees it only once the status of the current project answered that they may use or read
 * it: not while that loads, not when it failed, and not in a project they hold no
 * `project.use` in — the backend would refuse the read, and journal the refusal.
 *
 * A **view filter, not authorization**, like Menu settings: the page still opens by URL
 * and every Greenlight route checks its caller itself.
 */
export interface GreenlightQuestion {
  /** who asks, and where: an answer counts for this key only */
  key: string;
  projectId: string;
}

/** What to ask the backend, or null when there is nothing to ask. */
export function greenlightQuestion(caller: {
  isAdmin: boolean;
  username: string | null;
  workspaceId: string | null | undefined;
  project: Pick<AccessProject, "id" | "permissions"> | null;
}): GreenlightQuestion | null {
  const { isAdmin, username, workspaceId, project } = caller;
  if (isAdmin || !project?.permissions.includes("project.use")) return null;
  return { key: `${username ?? ""}|${scopeKey(workspaceId, project.id)}`, projectId: project.id };
}

let answer: { key: string; offered: boolean } | null = null;
let latest = 0;
const listeners = new Set<() => void>();

function settle(next: typeof answer): void {
  answer = next;
  listeners.forEach((notify) => notify());
}

/** Ask, and keep the answer. Asked again for the same caller, workspace and project (a shell
 *  mounted again), the earlier answer stands until this one is there; for any other nothing
 *  is offered meanwhile. One that a later question overtook is dropped. No AWS call. */
export async function loadGreenlightOffer(question: GreenlightQuestion): Promise<void> {
  const turn = ++latest;
  if (answer !== null && answer.key !== question.key) settle(null);
  let value = false;
  try {
    value = offered(await greenlightApi.status(question.projectId));
  } catch {
    // unreadable reads as "not offered": the menu does not point at a page that refuses
  }
  if (turn === latest) settle({ key: question.key, offered: value });
}

/** Drop the kept answer, and one on its way: the caller is now somewhere nothing is asked,
 *  so what held before must not show when they come back. */
export function forgetGreenlightOffer(): void {
  latest += 1;
  if (answer !== null) settle(null);
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** For a console shell: asks on mount and whenever the caller, workspace or project changes. */
export function useGreenlightListed(): boolean {
  const { isAdmin, username } = useAuth();
  const { current: workspace } = useWorkspace();
  const { current: project } = useProject();
  const kept = useSyncExternalStore(subscribe, () => answer, () => answer);
  const question = greenlightQuestion({ isAdmin, username, workspaceId: workspace?.id, project });
  const key = question?.key ?? null;
  const projectId = question?.projectId ?? null;
  useEffect(() => {
    if (key !== null && projectId !== null) void loadGreenlightOffer({ key, projectId });
    else forgetGreenlightOffer();
  }, [key, projectId]);
  return isAdmin || (key !== null && kept?.key === key && kept.offered);
}
