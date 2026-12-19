/** Image resolution over the shipped asset pack (design §12): components ask by canonical
 * key + role; the three-tier semantics (exact / base_fallback / placeholder) surface to the
 * UI and are never disguised. */
import type { AssetRole } from "@pokemon-champions/protocol";
import { z } from "zod";

const RuntimeAssetSchema = z.object({
  key: z.string().regex(/^(pokemon|item):[a-z0-9][a-z0-9-]*$/),
  match: z.enum(["exact", "base_fallback", "placeholder"]),
  files: z.object({
    dense: z.string().regex(/^[^/].*/).optional(),
    card: z.string().regex(/^[^/].*/).optional(),
    artwork: z.string().regex(/^[^/].*/).optional(),
  }),
});
const RuntimeAssetIndexSchema = z.object({
  schema_version: z.literal("1"),
  assets: z.array(RuntimeAssetSchema),
});
type RuntimeAsset = z.infer<typeof RuntimeAssetSchema>;
type RuntimeAssetIndex = ReadonlyMap<string, RuntimeAsset>;

let indexPromise: Promise<RuntimeAssetIndex> | null = null;
let cachedIndex: RuntimeAssetIndex | null = null;
let projectionBase = "/projection";
let battleMediaIconBase: string | null = null;

export function configureAssets(base: string): void {
  if (base !== projectionBase) {
    indexPromise = null;
    cachedIndex = null;
  }
  projectionBase = base;
}

/** Enable explicit `battle-icon:<spriteId>` and non-Champions item icon resolution for desktop `/battle`. */
export function configureBattleMediaIcons(base: string | null | undefined): void {
  battleMediaIconBase = base ? base.trim().replace(/\/+$/, "") : null;
}

function assetIndex(): Promise<RuntimeAssetIndex> {
  if (!indexPromise) {
    const p = fetch(`${projectionBase}/assets/runtime.json`)
      .then((r) => {
        // A 404 is a definitive "no pack shipped" — cache the empty index (placeholders). Any
        // OTHER failure (network blip, 5xx, parse) must NOT be cached as empty, or a single
        // transient error downgrades every image to a placeholder for the whole session.
        if (r.status === 404) return null;
        if (!r.ok) throw new Error(`asset runtime index: ${r.status}`);
        return r.json();
      })
      .then((doc): RuntimeAssetIndex => {
        const idx: RuntimeAssetIndex = doc === null
          ? new Map()
          : new Map(RuntimeAssetIndexSchema.parse(doc).assets.map((asset) => [asset.key, asset]));
        cachedIndex = idx;
        return idx;
      });
    p.catch(() => { if (indexPromise === p) indexPromise = null; });   // transient -> retry
    indexPromise = p;
  }
  return indexPromise;
}

/** Warm the projection asset index so synchronous stage icon lookups hit cache immediately. */
export function preloadAssetIndex(): void {
  void assetIndex().catch(() => undefined);
}

/** Synchronous best-effort URL lookup (Champions runtime index if loaded, else battle-media item/icon). */
export function getCachedAssetUrl(key: string, role: AssetRole = "dense"): string | null {
  if (key.startsWith("battle-icon:")) {
    const sid = key.slice("battle-icon:".length);
    if (battleMediaIconBase && /^[a-z0-9-]+$/.test(sid)) {
      return `${battleMediaIconBase}/sprites/icons/${sid}.png`;
    }
    return null;
  }
  const asset = cachedIndex?.get(key);
  if (asset && asset.match !== "placeholder") {
    const path = asset.files[role] ?? asset.files.dense ?? asset.files.card ?? asset.files.artwork;
    if (path) return `${projectionBase}/assets/${path}`;
  }
  if (key.startsWith("item:")) {
    const slug = key.slice("item:".length);
    if (battleMediaIconBase && /^[a-z0-9-]+$/.test(slug)) {
      return `${battleMediaIconBase}/sprites/items/${slug}.png`;
    }
  }
  return null;
}

export interface ResolvedImage {
  tier: "exact" | "base_fallback" | "placeholder";
  url: string | null;                 // null => render the bundled placeholder art
}

export async function resolveImage(key: string, role: AssetRole): Promise<ResolvedImage> {
  if (key.startsWith("battle-icon:")) {
    const sid = key.slice("battle-icon:".length);
    if (battleMediaIconBase && /^[a-z0-9-]+$/.test(sid)) {
      return { tier: "exact", url: `${battleMediaIconBase}/sprites/icons/${sid}.png` };
    }
    return { tier: "placeholder", url: null };
  }
  const asset = (await assetIndex()).get(key);
  if (asset && asset.match !== "placeholder") {
    const path = asset.files[role]
      ?? asset.files.dense ?? asset.files.card ?? asset.files.artwork;
    if (path) return { tier: asset.match, url: `${projectionBase}/assets/${path}` };
  }
  if (key.startsWith("item:")) {
    const slug = key.slice("item:".length);
    if (battleMediaIconBase && /^[a-z0-9-]+$/.test(slug)) {
      return { tier: "exact", url: `${battleMediaIconBase}/sprites/items/${slug}.png` };
    }
  }
  return { tier: "placeholder", url: null };
}
