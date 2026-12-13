import { useSyncExternalStore } from "react";

const key = "qd-battle-sprite-mode";
function subscribe(refresh: () => void) {
  window.addEventListener(key, refresh);
  window.addEventListener("storage", refresh);
  return () => {
    window.removeEventListener(key, refresh);
    window.removeEventListener("storage", refresh);
  };
}

type Mode = "classic" | "champions";
let fallback: Mode = "champions";

function readMode(): Mode {
  try {
    return localStorage.getItem(key) === "classic" ? "classic" : "champions";
  } catch {
    return fallback;
  }
}

export function useSpriteMode() {
  return useSyncExternalStore(subscribe, readMode);
}

export function chooseSpriteMode(mode: Mode) {
  try {
    localStorage.setItem(key, mode);
  } catch {
    fallback = mode;
  }
  window.dispatchEvent(new Event(key));
}
