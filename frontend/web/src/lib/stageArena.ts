import { useSyncExternalStore } from "react";

const key = "qd-battle-stage-arena";

export type StageArenaPref = "led" | "neon" | "glade" | "solid" | "flat";
export const STAGE_ARENAS: readonly StageArenaPref[] = ["led", "neon", "glade", "solid", "flat"];
export const DEFAULT_STAGE_ARENA: StageArenaPref = "led";

function isStageArena(value: string | null): value is StageArenaPref {
  return STAGE_ARENAS.includes(value as StageArenaPref);
}

function subscribe(refresh: () => void) {
  window.addEventListener(key, refresh);
  window.addEventListener("storage", refresh);
  return () => {
    window.removeEventListener(key, refresh);
    window.removeEventListener("storage", refresh);
  };
}

let fallback: StageArenaPref = DEFAULT_STAGE_ARENA;

export function readStageArena(): StageArenaPref {
  try {
    const raw = localStorage.getItem(key);
    return isStageArena(raw) ? raw : DEFAULT_STAGE_ARENA;
  } catch {
    return fallback;
  }
}

export function useStageArena(): StageArenaPref {
  return useSyncExternalStore(subscribe, readStageArena, () => DEFAULT_STAGE_ARENA);
}

export function chooseStageArena(arena: StageArenaPref): void {
  if (!isStageArena(arena)) return;
  fallback = arena;
  try {
    localStorage.setItem(key, arena);
  } catch {
    // Private-mode storage restrictions: keep in-memory fallback.
  }
  window.dispatchEvent(new Event(key));
}
