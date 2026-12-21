/** Reader-language labels for the English-canonical entities the skill and bridge emit (design:
 * entities stay canonical on the wire and the renderer localizes them). Unknown names pass through. */
import { useMemo } from "react";
import { useAbilitiesByName, useDexByName, useItemsByName, useMovesByName, useNatures } from "../hooks.ts";
import { displayName, useLang } from "../i18n.ts";

export interface VariantFacts {
  species?: string; item?: string; ability?: string;
  /** A short mark that tells apart two sets of one Pokémon with the same item and ability. */
  mark?: string;
}

/** A field-pool set's id, `<species> [<item>( / <ability>)? #<8 hex>]`: several sets of one Pokémon
 * may share an item and an ability, so the id carries a fingerprint of the whole set. */
const POOL_SET_ID = /^(.+?) \[(.+?)(?: \/ (.+?))? #([0-9a-f]{8})\]$/;

function decode(value: string): string {
  try { return decodeURIComponent(value); } catch { return value; }
}

/** One opponent build's canonical key, `variant:<species>|item=<x>|ability=<y>` with URL-encoded
 * values, or a field-pool set id. */
export function variantFacts(key: string | null | undefined): VariantFacts {
  const pool = key ? POOL_SET_ID.exec(key) : null;
  if (pool) {
    const [, species, item, ability, hash] = pool;
    return {
      species,
      ...(item && item !== "No Item" ? { item } : {}),
      ...(ability ? { ability } : {}),
      mark: `#${hash!.slice(0, 4)}`,
    };
  }
  if (!key?.startsWith("variant:")) return {};
  const [head, ...parts] = key.slice("variant:".length).split("|");
  const fields = Object.fromEntries(parts.flatMap((part) => {
    const at = part.indexOf("=");
    return at > 0 ? [[part.slice(0, at), decode(part.slice(at + 1))]] : [];
  }));
  return {
    ...(head ? { species: decode(head) } : {}),
    ...(fields.item ? { item: fields.item } : {}),
    ...(fields.ability ? { ability: fields.ability } : {}),
  };
}

type Named = { name: string; nameZh?: string; nameJa?: string };

export interface EntityLabels {
  mon: (name: string) => string;
  item: (name: string) => string;
  ability: (name: string) => string;
  move: (name: string) => string;
  nature: (name: string) => string;
  /** A variant key as "species (item · ability)"; anything that is not a variant key passes through. */
  variant: (key: string) => string;
}

export function useEntityLabels(enabled = true): EntityLabels {
  const { lang } = useLang();
  const dex = useDexByName(enabled);
  const items = useItemsByName(enabled);
  const abilities = useAbilitiesByName(enabled);
  const moves = useMovesByName(enabled);
  const natures = useNatures(enabled);
  return useMemo(() => {
    const natureMap = new Map<string, Named>(natures.status === "ready" ? natures.data.map((n) => [n.name, n]) : []);
    const pick = (map: Map<string, Named>) => (name: string) => {
      const row = map.get(name);
      return row ? displayName(row, lang) : name;
    };
    const labels = { mon: pick(dex), item: pick(items), ability: pick(abilities), move: pick(moves), nature: pick(natureMap) };
    const variant = (key: string) => {
      const facts = variantFacts(key);
      if (!facts.species) return key;
      const extra = [facts.item && labels.item(facts.item), facts.ability && labels.ability(facts.ability), facts.mark]
        .filter(Boolean).join(" · ");
      if (!extra) return labels.mon(facts.species);
      return lang === "en" ? `${labels.mon(facts.species)} (${extra})` : `${labels.mon(facts.species)}（${extra}）`;
    };
    return { ...labels, variant };
  }, [lang, dex, items, abilities, moves, natures]);
}
