import { useSyncExternalStore } from "react";

/** The tactical skin (`html[data-skin="tq"]`, src/skin/). It is still being polished, so only a build
 * with `VITE_SKIN_TACTICAL=1` carries it: there it is the default and the settings offer the classic
 * look for comparison; every other build never loads its stylesheet and always reports "classic". */
export const TACTICAL_BUILD = import.meta.env.VITE_SKIN_TACTICAL === "1";
export type Skin = "tq" | "classic";
const SKIN_KEY = "pcui-skin";

function readSkin(): Skin {
  if (!TACTICAL_BUILD) return "classic";
  try { return localStorage.getItem(SKIN_KEY) === "classic" ? "classic" : "tq"; } catch { return "tq"; }
}

let current: Skin = readSkin();
const listeners = new Set<() => void>();

function applySkin(skin: Skin, root: HTMLElement = document.documentElement): void {
  if (skin === "tq") root.dataset.skin = "tq";
  else delete root.dataset.skin;
}

// Applied when the module loads, before the first render, so the page never paints the other skin.
if (typeof document !== "undefined") applySkin(current);

export function setSkin(skin: Skin): void {
  if (!TACTICAL_BUILD || skin === current) return;
  try { if (skin === "classic") localStorage.setItem(SKIN_KEY, skin); else localStorage.removeItem(SKIN_KEY); } catch { /* private mode */ }
  current = skin;
  applySkin(skin);
  for (const listener of listeners) listener();
}

const subscribe = (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; };
const snapshot = () => current;

export function useSkin(): Skin {
  return useSyncExternalStore(subscribe, snapshot, snapshot);
}

/** True while the tactical skin is on: the few places whose markup differs read this. */
export function useTactical(): boolean {
  const skin = useSkin();
  return TACTICAL_BUILD && skin === "tq";
}
