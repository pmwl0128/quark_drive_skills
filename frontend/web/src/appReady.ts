/** The moment the first screen has rendered (or the app has given up with an error screen). A host
 * page that covers the load, such as the desktop client's startup screen, listens for this event and
 * steps aside; with no listener it goes nowhere. */
export const APP_READY_EVENT = "qd:app-ready";

let signalled = false;

export function signalAppReady(): void {
  if (signalled || typeof window === "undefined") return;
  signalled = true;
  window.dispatchEvent(new Event(APP_READY_EVENT));
}
