import { useSyncExternalStore } from "react";

/** The tactical skin (`html[data-skin="tq"]`, src/skin/). Every build that has src/skin/ carries it
 * (the Web site, the local Console and the desktop client): it is the default and the settings offer
 * the classic look. The public source tree ships without src/skin/, and the public app bundle pins
 * `VITE_SKIN_TACTICAL=0`; those builds never load its stylesheet and always report "classic". */
const skinModules = import.meta.env.VITE_SKIN_TACTICAL === "0" ? {} : import.meta.glob("../skin/index.ts");
const loadStylesheet = skinModules["../skin/index.ts"];
export const TACTICAL_BUILD = Boolean(loadStylesheet);
export type Skin = "tq" | "classic";
const SKIN_KEY = "pcui-skin";

function readSkin(): Skin {
  if (!TACTICAL_BUILD) return "classic";
  try { return localStorage.getItem(SKIN_KEY) === "classic" ? "classic" : "tq"; } catch { return "tq"; }
}

let current: Skin = readSkin();
let wanted: Skin = current;
const listeners = new Set<() => void>();

// The skin's stylesheet chunk, fetched once and only when the tactical look is wanted, so a reader
// who keeps the classic look never downloads it. A failed fetch is retried on the next switch.
let stylesheet: Promise<void> | null = null;
function ensureStylesheet(): Promise<void> {
  if (!loadStylesheet) return Promise.resolve();
  return stylesheet ??= loadStylesheet().then(() => {}, () => { stylesheet = null; });
}

function applySkin(skin: Skin, root: HTMLElement = document.documentElement): void {
  if (skin === "tq") root.dataset.skin = "tq";
  else delete root.dataset.skin;
}

// Applied when the module loads, before the first render, so the page never paints the other skin.
if (typeof document !== "undefined") applySkin(current);

/** Settles once the first render can paint the chosen skin (its stylesheet is in, when it is on). */
export const skinReady: Promise<void> = current === "tq" ? ensureStylesheet() : Promise.resolve();

export function setSkin(skin: Skin): void {
  if (!TACTICAL_BUILD || skin === wanted) return;
  wanted = skin;
  try { if (skin === "classic") localStorage.setItem(SKIN_KEY, skin); else localStorage.removeItem(SKIN_KEY); } catch { /* private mode */ }
  // The markup that differs between the skins switches with the stylesheet, never ahead of it.
  void (skin === "tq" ? ensureStylesheet() : Promise.resolve()).then(() => {
    if (wanted !== skin || current === skin) return;
    current = skin;
    applySkin(skin);
    for (const listener of listeners) listener();
  });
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
