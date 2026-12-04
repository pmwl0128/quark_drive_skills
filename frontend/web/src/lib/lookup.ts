import type { DexIndexEntry } from "../runtime/adapter.ts";
import type { ItemRef } from "../runtime/projection.ts";

/** Slug and name lookups over one dex / item list, built once per list. These run for every mon on
 * every render of the calculator pages; a linear `find` over a thousand-entry dex each time was a
 * measurable share of opening a tab. First match wins, as `find` did. */
const dexLookups = new WeakMap<readonly DexIndexEntry[], { bySlug: Map<string, DexIndexEntry>; byName: Map<string, DexIndexEntry> }>();
const itemLookups = new WeakMap<readonly ItemRef[], Map<string, ItemRef>>();

export function dexLookup(dex: readonly DexIndexEntry[]) {
  let hit = dexLookups.get(dex);
  if (!hit) {
    hit = { bySlug: new Map(), byName: new Map() };
    for (const entry of dex) {
      if (!hit.bySlug.has(entry.slug)) hit.bySlug.set(entry.slug, entry);
      if (!hit.byName.has(entry.name)) hit.byName.set(entry.name, entry);
    }
    dexLookups.set(dex, hit);
  }
  return hit;
}

function itemLookup(items: readonly ItemRef[]): Map<string, ItemRef> {
  let hit = itemLookups.get(items);
  if (!hit) {
    hit = new Map();
    for (const item of items) if (!hit.has(item.name)) hit.set(item.name, item);
    itemLookups.set(items, hit);
  }
  return hit;
}

/** The Mega form this side's held stone unlocks for its species, or null. The engine does
 * NOT auto-mega on a held stone (measured: Garchomp+Garchompite still computes base-102
 * Speed), so the tabs substitute the Mega form themselves and badge the sprite.
 *
 * Prefers the dex-authoritative `base.megaForms` host mapping (`champdex.mega_forms_for`), which
 * covers multi-host stones (Greninja-Bond, Meowstic-F, Floette-Eternal, Tatsugiri-*) while keeping
 * regional non-hosts (Raichu-Alola, Slowbro-Galar) excluded. Falls back to `item.requiredBy` +
 * `mega.baseSpecies === base.name` for fixtures that omit `megaForms`. */
export function megaFor(slug: string, item: string, dex: DexIndexEntry[],
                        items: ItemRef[]): DexIndexEntry | null {
  if (!slug || !item) return null;
  const { bySlug, byName } = dexLookup(dex);
  const base = bySlug.get(slug);
  if (!base || base.isMega) return null;
  const declared = base.megaForms?.find((mf) => mf.requiredItem === item);
  if (declared) {
    const mega = byName.get(declared.name);
    return mega && mega.isMega ? mega : null;
  }
  const target = itemLookup(items).get(item)?.requiredBy?.[0];
  if (!target) return null;
  const mega = byName.get(target);
  return mega && mega.isMega && mega.baseSpecies === base.name ? mega : null;
}

/** All Mega forms a non-mega roster form can evolve into. */
export function megaFormsOf(entry: DexIndexEntry | undefined, dex: readonly DexIndexEntry[]): DexIndexEntry[] {
  if (!entry || entry.isMega) return [];
  if (entry.megaForms?.length) {
    const { byName } = dexLookup(dex);
    return entry.megaForms
      .map((mf) => byName.get(mf.name))
      .filter((mega): mega is DexIndexEntry => !!mega && mega.isMega);
  }
  return dex.filter((candidate) => candidate.isMega && candidate.baseSpecies === entry.name);
}

/** All non-mega roster forms that can Mega Evolve into `mega`. */
export function megaHostsOf(mega: DexIndexEntry | undefined, dex: readonly DexIndexEntry[]): DexIndexEntry[] {
  if (!mega || !mega.isMega) return [];
  const declared = dex.filter((candidate) => !candidate.isMega
    && candidate.megaForms?.some((mf) => mf.name === mega.name));
  if (declared.length) return declared;
  return mega.baseSpecies
    ? dex.filter((candidate) => !candidate.isMega && candidate.name === mega.baseSpecies)
    : [];
}

/** Default non-mega host for a Mega form (used for usage/detail fallback when bare `baseSpecies`
 * is absent from the roster, e.g. Mega Floette -> Floette-Eternal, Mega Tatsugiri -> Tatsugiri-Curly). */
export function primaryMegaHost(mega: DexIndexEntry | undefined,
                                dex: readonly DexIndexEntry[]): DexIndexEntry | undefined {
  const hosts = megaHostsOf(mega, dex);
  if (!hosts.length) return undefined;
  return (mega?.baseSpecies ? hosts.find((host) => host.name === mega.baseSpecies) : undefined) ?? hosts[0];
}
