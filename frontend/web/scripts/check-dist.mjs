import { existsSync, readdirSync, statSync } from "node:fs";
import { resolve } from "node:path";

const customOutDir = process.env.QD_VITE_OUT_DIR?.trim();
const dist = customOutDir
  ? resolve(import.meta.dirname, "..", customOutDir)
  : resolve(import.meta.dirname, "../dist");
const forbidden = ["runtime-config.json", "projection"];
const leaked = forbidden.filter((name) => existsSync(resolve(dist, name)));

if (!existsSync(resolve(dist, "index.html"))) {
  throw new Error(`web build did not produce ${resolve(dist, "index.html")}`);
}
if (leaked.length > 0) {
  throw new Error(
    `deployment-owned files leaked into the shared SPA dist: ${leaked.join(", ")}`,
  );
}

console.log("dist boundary: shared SPA only (runtime config and projection stay deployment-owned)");

// Raw emitted JS bytes per chunk; workers do not run on the UI thread and contain the vendored
// damage engine, so they have a separate ceiling. These are failures, not Vite warning hints.
const assets = readdirSync(resolve(dist, "assets"));
const stageEnabled = process.env.VITE_ENABLE_BATTLE === "1" || process.env.VITE_ENABLE_REPLAY === "1";
if (!stageEnabled) {
  const leakedGpu = assets.filter((name) => /^(?:vfx-|backend-pixi)/.test(name));
  if (leakedGpu.length > 0) {
    throw new Error(`GPU VFX chunks leaked into non-battle public build: ${leakedGpu.join(", ")}`);
  }
}
// Keep the public build's 300 kB ceiling independent of desktop replay and stage assets.
const standardBudget = stageEnabled ? 350_000 : 300_000;
const heavyLazyChunk = /^(?:replay|battle|substitute|vfx-|backend-pixi|fx-)/;
for (const name of assets) {
  if (!name.endsWith(".js")) continue;
  const budget = name.startsWith("worker-") ? 1_000_000
    : stageEnabled && heavyLazyChunk.test(name) ? 500_000 : standardBudget;
  const size = statSync(resolve(dist, "assets", name)).size;
  if (size > budget) throw new Error(`${name}: ${size} bytes exceeds the ${budget}-byte JS chunk budget`);
}
console.log(`JS budget: standard chunks <= ${standardBudget / 1000} kB${stageEnabled ? ", heavy lazy chunks <= 500 kB" : ""}, workers <= 1000 kB (uncompressed)`);
