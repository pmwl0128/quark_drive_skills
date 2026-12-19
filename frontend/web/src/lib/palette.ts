import { useCallback, useState } from "react";

/** The colour family the chrome wears (design §2.2): `cool` (core blue, the default) or `warm`
 * (capsule orange). It recolours chrome and interaction only — data colours (types, KO buckets,
 * grades, build labels, battle sides) read the same in both — so changing it never recalculates. */
export type Palette = "cool" | "warm";
const PALETTE_KEY = "pcui-palette";

export function readPalette(): Palette {
  try { return localStorage.getItem(PALETTE_KEY) === "warm" ? "warm" : "cool"; } catch { return "cool"; }
}

export function applyPalette(palette: Palette, root: HTMLElement = document.documentElement): void {
  if (palette === "warm") root.dataset.palette = "warm";
  else delete root.dataset.palette;
}

// Applied when the module loads, before the first render, so the page never paints the other palette.
if (typeof document !== "undefined") applyPalette(readPalette());

export function usePalette(): [Palette, (palette: Palette) => void] {
  const [palette, setState] = useState<Palette>(readPalette);
  const set = useCallback((next: Palette) => {
    try { if (next === "warm") localStorage.setItem(PALETTE_KEY, next); else localStorage.removeItem(PALETTE_KEY); } catch { /* private mode */ }
    applyPalette(next);
    setState(next);
  }, []);
  return [palette, set];
}
