import type { ConsoleUser, UserState, UserStatusFilter } from "../../../lib/api";
import { MAX_EXTEND_DAYS } from "../../../lib/userCreate";
import type { TagTone } from "../../ui";

// shared with the create-account form (both consoles)
export { DEFAULT_GRANT, MAX_EXTEND_DAYS } from "../../../lib/userCreate";

/** What the list can be narrowed to, in the order both consoles show it. */
export const USER_FILTERS: Exclude<UserStatusFilter, "all">[] = ["pending", "active", "expiring", "expired", "disabled"];
export const STATUS_FILTERS: UserStatusFilter[] = ["all", ...USER_FILTERS];

/** Nobody has to extend a single sign-on account: its next sign-in does (`sso_mapping._renew`).
 *  Said where its validity is over or nearly so — the home page does not count it. */
export function renewsAtSignIn(user: ConsoleUser): boolean {
  return user.source === "sso" && user.expires_at !== null && (user.state === "expired" || Boolean(user.expires_soon));
}

/** Somebody has to extend it soon: what the "expiring" filter lists, and the amber of a row. */
export function needsExtending(user: ConsoleUser): boolean {
  return Boolean(user.expires_soon) && user.source !== "sso";
}

/** Server-side page size of the account list (the backend pages, not the client). */
export const PAGE_SIZE = 25;

export const STATE_TONE: Record<UserState, TagTone> = {
  pending: "blue",
  active: "green",
  expired: "orange",
  disabled: "gray",
};

export function clampDays(raw: string): number {
  return Math.min(MAX_EXTEND_DAYS, Math.max(1, Math.round(Number(raw)) || 1));
}

export function isStatusFilter(value: string | null): value is UserStatusFilter {
  return value !== null && (STATUS_FILTERS as string[]).includes(value);
}
