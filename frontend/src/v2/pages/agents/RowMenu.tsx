import { Ellipsis } from "lucide-react";
import { Fragment, type KeyboardEvent, useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { EDIT_HINT_KEY, EDIT_LABEL_KEY } from "../../../lib/agent-admin/edit";
import type { AgentPermissions } from "../../../lib/agent-admin/permissions";
import type { AgentInfo } from "../../../lib/api";
import { type RowEntry, rowEntries } from "../../../v3/pages/agents-list/rows";
import { MENU_EDGE, menuTop } from "./menuTop";

const LABEL_KEY: Record<RowEntry["key"], string> = {
  edit: EDIT_LABEL_KEY,
  convert: "v2.agents.convert",
  delete: "v2.common.delete",
  remove: "v2.agents.remove",
};

/**
 * A row's "⋯" menu (ARIA menu button, same keys as the top bar's HelpMenu); what it offers
 * is V3's row menu (`rowEntries`), so both lists answer to the same permissions. The table
 * scrolls sideways and would clip a dropdown, so the menu is placed on the window next to
 * its button — and closes as soon as it would stand next to another row, or offer something
 * else than when it was opened. An entry that cannot be used stays focusable, with its reason
 * under it.
 */
export function RowMenu({
  agent,
  perms,
  lockTitle,
  run,
}: {
  agent: AgentInfo;
  perms: AgentPermissions;
  lockTitle: string | undefined;
  run: Record<"edit" | "convert" | "delete", () => void>;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const popRef = useRef<HTMLDivElement>(null);
  const id = useId();
  const entries = rowEntries(agent, perms);

  const items = () => Array.from(popRef.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? []);
  /** Close; `refocus` puts the focus back on the button, from where Tab goes on. */
  const close = useCallback((refocus: boolean) => {
    if (refocus) buttonRef.current?.focus({ preventScroll: true });
    setOpen(false);
  }, []);

  const offer = entries.map((e) => `${e.key}:${e.why ?? ""}`).join();
  const opened = useRef<{ top: number; left: number; offer: string } | null>(null);
  // Runs after every render, before it is painted: the list refreshes itself while an agent
  // deploys, and its rows then move, change or go under an open menu.
  useLayoutEffect(() => {
    if (!open) {
      opened.current = null;
      return;
    }
    const pop = popRef.current;
    const box = buttonRef.current?.getBoundingClientRect();
    if (!pop || !box) return setOpen(false);
    const was = opened.current;
    if (!was) {
      opened.current = { top: box.top, left: box.left, offer };
      pop.style.top = `${menuTop(box, pop.offsetHeight, window.innerHeight)}px`;
      pop.style.right = `${Math.max(MENU_EDGE, document.documentElement.clientWidth - box.right)}px`;
      pop.querySelector<HTMLElement>('[role="menuitem"]')?.focus({ preventScroll: true });
    } else if (was.offer !== offer || Math.abs(was.top - box.top) > 1 || Math.abs(was.left - box.left) > 1) {
      close(pop.contains(document.activeElement));
    }
  });

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (!popRef.current?.contains(target) && !buttonRef.current?.contains(target)) close(false);
    };
    // the button moves away from under a menu that stays where it is
    const onMove = () => close(!!popRef.current?.contains(document.activeElement));
    document.addEventListener("mousedown", onDown);
    window.addEventListener("scroll", onMove, true);
    window.addEventListener("resize", onMove);
    return () => {
      document.removeEventListener("mousedown", onDown);
      window.removeEventListener("scroll", onMove, true);
      window.removeEventListener("resize", onMove);
    };
  }, [open, close]);

  // keeps the rows' Chat links in one line
  if (entries.length === 0) return <span className="v2-agents-more" aria-hidden="true" />;

  const onMenuKey = (e: KeyboardEvent<HTMLDivElement>) => {
    const list = items();
    const at = list.indexOf(document.activeElement as HTMLElement);
    const to = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: list.length - 1 }[e.key];
    if (to !== undefined) {
      e.preventDefault();
      list[(to + list.length) % list.length]?.focus({ preventScroll: true });
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      close(true);
    } else if (e.key === "Tab") {
      close(true);
    }
  };
  const reasonOf = (why: RowEntry["why"]) => (why === "locked" ? lockTitle : why ? t(`v3.agent.editBlocked.${why}`) : undefined);
  const label = t("v2.agents.list.rowMenu", { name: agent.display_name || agent.name });

  return (
    <>
      <button
        ref={buttonRef}
        type="button"
        className="v2-agents-more"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={label}
        title={label}
        onClick={() => setOpen((v) => !v)}
        onKeyDown={(e) => {
          if (open || (e.key !== "ArrowDown" && e.key !== "ArrowUp")) return;
          e.preventDefault();
          setOpen(true);
        }}
        data-testid={`v2-agents-row-menu-${agent.name}`}
      >
        <Ellipsis size={16} aria-hidden="true" />
      </button>
      {open && (
        <div ref={popRef} className="v2-agents-menu">
          <div role="menu" aria-label={label} onKeyDown={onMenuKey}>
            {entries.map((entry, i) => {
              const reason = reasonOf(entry.why);
              return (
                <Fragment key={entry.key}>
                  <button
                    type="button"
                    role="menuitem"
                    tabIndex={-1}
                    className={entry.danger ? "danger" : undefined}
                    aria-disabled={entry.disabled || undefined}
                    aria-describedby={reason ? `${id}-${entry.why}` : undefined}
                    title={entry.key === "edit" && !entry.disabled ? t(EDIT_HINT_KEY) : undefined}
                    onClick={() => {
                      if (entry.disabled) return;
                      // the dialog an entry opens gives the focus back to the button
                      close(true);
                      run[entry.key === "remove" ? "delete" : entry.key]();
                    }}
                    data-testid={`v2-agent-${entry.key === "remove" ? "delete" : entry.key}-${agent.name}`}
                  >
                    {t(LABEL_KEY[entry.key])}
                  </button>
                  {/* once, under the last of the entries that share it */}
                  {reason && entries[i + 1]?.why !== entry.why && (
                    <p id={`${id}-${entry.why}`} role="presentation">{reason}</p>
                  )}
                </Fragment>
              );
            })}
          </div>
        </div>
      )}
    </>
  );
}
