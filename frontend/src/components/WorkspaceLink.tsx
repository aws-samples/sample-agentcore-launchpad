import type { ReactNode } from "react";
import { Link, useNavigate } from "react-router-dom";

import { useWorkspace } from "../workspace/workspace-context";

/**
 * A link to a page that may open only in another workspace: a URL carries no workspace, so
 * that one is a button which switches first. A workspace the console does not list (just
 * removed) goes to the workspace list instead of to a page that answers 404.
 */
export function WorkspaceLink({ to, workspace, className, children }: {
  to: string;
  workspace?: { id: string } | null;
  className?: string;
  children: ReactNode;
}) {
  const { current, workspaces, select } = useWorkspace();
  const navigate = useNavigate();
  if (!workspace || workspace.id === current?.id) return <Link to={to} className={className}>{children}</Link>;
  if (!workspaces.some((w) => w.id === workspace.id)) return <Link to="/v2/workspaces" className={className}>{children}</Link>;
  return (
    <button type="button" className={className} data-workspace={workspace.id}
      onClick={() => {
        select(workspace.id);
        navigate(to);
      }}>
      {children}
    </button>
  );
}
