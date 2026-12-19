/** React bindings of the browser library: the live library that re-renders on any write (from this
 * tab or another), how much of it this browser may open, and the snapshot a new record carries. */
import { useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { useRuntime } from "../../runtime/context.tsx";
import { LIBRARY_TIERS, type LibraryAccess, type LibrarySnapshot } from "./records.ts";
import type { LibraryState } from "./repo.ts";
import { readLibrarySnapshot, subscribeLibrary, type LiveRead } from "./live.ts";
export type { LiveRead } from "./live.ts";

/** A live read: undefined while the first read is in flight, "unavailable" when the browser refuses
 * IndexedDB to this site (private mode, blocked site data). The failure is a value rather than a
 * throw, because a thrown read would reach the app's error boundary and take the whole page down
 * for what is only "this browser can't keep a library". */
export function useLibrary(): LiveRead<LibraryState> {
  return useSyncExternalStore(subscribeLibrary, readLibrarySnapshot);
}

/** Who may open more of the library. A local runtime (desktop / local Console, backed by
 * `adapter.storage` and no online quota) has only a generous robustness ceiling. The online server
 * says whether this browser is past visitor limits (an owner or tester key); until the answer
 * arrives, and whenever it can't be had, an online browser starts at visitor — that only hides the
 * "open more" controls, never anything already open. */
function useLibraryAccess(): LibraryAccess {
  const { adapter } = useRuntime();
  const isLocal = Boolean(adapter.storage) || !adapter.quota;
  const [access, setAccess] = useState<LibraryAccess>(isLocal ? "local" : "visitor");
  useEffect(() => {
    if (isLocal || !adapter.quota) {
      setAccess("local");
      return;
    }
    setAccess("visitor");
    let live = true;
    adapter.quota().then((quota) => { if (live) setAccess(quota.access ?? "visitor"); }, () => {});
    return () => { live = false; };
  }, [adapter, isLocal]);
  return access;
}

/** The most boxes and team slots per format this browser may open. */
export function useLibraryLimits() {
  return LIBRARY_TIERS[useLibraryAccess()];
}

/** The data this page is showing, as the snapshot a record saved from it carries. */
export function useLibrarySnapshot(): LibrarySnapshot {
  const { capabilities } = useRuntime();
  const { season, rule, asOf } = capabilities.environment;
  return useMemo(() => ({
    season: season ?? null, rule: rule ?? null, asOf: asOf ?? null,
    deploymentId: capabilities.deploymentId ?? null,
  }), [season, rule, asOf, capabilities.deploymentId]);
}
