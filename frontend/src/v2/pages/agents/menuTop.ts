const GAP = 6;
/** How near the window's edge a row's menu may come. */
export const MENU_EDGE = 8;

/** The menu's top: under its button, or above it when the window ends before the menu does. */
export function menuTop(button: { top: number; bottom: number }, height: number, windowHeight: number): number {
  const under = button.bottom + GAP;
  if (under + height + MENU_EDGE <= windowHeight) return under;
  const above = button.top - GAP - height;
  return above >= MENU_EDGE ? above : Math.max(MENU_EDGE, windowHeight - MENU_EDGE - height);
}
