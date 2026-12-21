/** When the desktop client shows its update card on its own (DesktopMenu). The daemon checks in the
 * background shortly after start and every 6-12 hours; the badge on the menu button stays as long
 * as an update is in hand, and the card opens once per release (`latestBuildSeq`): "later" hides it
 * for this run of the client, "skip this version" until a newer build appears. A mandatory update
 * cannot be put off. */
import type { DesktopUpdateStatus } from "../../runtime/adapter.ts";

const SKIP_KEY = "qd-update-skip";
const LATER_KEY = "qd-update-later";

export const UPDATE_PROMPT_STATES = ["available", "ready_restart", "ready_updater"] as const;

export function updateInHand(status: DesktopUpdateStatus | null): boolean {
  return Boolean(status && (UPDATE_PROMPT_STATES as readonly string[]).includes(status.state)
    && status.latestBuildSeq > status.currentBuildSeq);
}

/** An update the reader can act on now: download it, restart, or launch the updater. The server also
 * offers one at the same build number when a layer differs (a repair), so this does not compare build
 * numbers; the badge and the card (`updateInHand`) announce a newer build only. */
export function updateActionable(status: DesktopUpdateStatus | null): boolean {
  return Boolean(status && (UPDATE_PROMPT_STATES as readonly string[]).includes(status.state));
}

export function shouldPromptUpdate(status: DesktopUpdateStatus | null,
                                   marks: { skipped: number | null; later: number | null }): boolean {
  if (!status || !updateInHand(status)) return false;
  if (status.mandatory) return true;
  return status.latestBuildSeq !== marks.skipped && status.latestBuildSeq !== marks.later;
}

function readSeq(storage: Storage | undefined, key: string): number | null {
  try {
    const raw = storage?.getItem(key);
    const value = raw == null ? NaN : Number(raw);
    return Number.isInteger(value) ? value : null;
  } catch { return null; }
}

function writeSeq(storage: Storage | undefined, key: string, seq: number): void {
  try { storage?.setItem(key, String(seq)); } catch { /* storage is optional */ }
}

const local = () => (typeof localStorage === "undefined" ? undefined : localStorage);
const session = () => (typeof sessionStorage === "undefined" ? undefined : sessionStorage);

export function updatePromptMarks(): { skipped: number | null; later: number | null } {
  return { skipped: readSeq(local(), SKIP_KEY), later: readSeq(session(), LATER_KEY) };
}

/** "Later": hidden for this run of the client (session storage), shown again next start. */
export function remindLater(seq: number): void { writeSeq(session(), LATER_KEY, seq); }

/** "Skip this version": hidden until a newer build is offered. */
export function skipVersion(seq: number): void { writeSeq(local(), SKIP_KEY, seq); }

/** How often the menu re-reads the daemon's status: a few early reads to catch the startup check
 * (3-5 s after the daemon is ready), then every ten minutes. Local and cheap; never a network call. */
export const STATUS_POLL_MS = [6_000, 15_000, 45_000] as const;
export const STATUS_POLL_STEADY_MS = 10 * 60_000;
