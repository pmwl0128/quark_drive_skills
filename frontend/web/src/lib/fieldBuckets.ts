/** Local storage & text serializer for weighted Field Buckets (#1).
 *
 * Built-in observed archetype buckets arrive via `adapter.fieldBuckets(format)` (projection on
 * online, `/api/meta/field-buckets` on local). Users can clone any built-in bucket into editable
 * `# Label xWeight` + `---` text, adjust weights or paste OTS/Showdown teams, and store custom
 * buckets locally per format in browser localStorage.
 */
import type { FieldBucketDto, FormatId } from "@pokemon-champions/protocol";

const CUSTOM_STORE_KEY = "pc-custom-field-buckets-v1";

export interface SavedCustomBucket {
  id: string;
  name: string;
  format: FormatId;
  text: string;
  updatedAt: number;
}

const STAT_ORDER: Array<[string, string]> = [
  ["hp", "HP"], ["atk", "Atk"], ["def", "Def"], ["spa", "SpA"], ["spd", "SpD"], ["spe", "Spe"],
];

export function serializeBucketToText(bucket: FieldBucketDto): string {
  const blocks: string[] = [];
  for (const tm of bucket.teams) {
    const wTag = tm.weight && tm.weight !== 1 ? ` x${tm.weight}` : "";
    const lines: string[] = [`# ${tm.label}${wTag}`];
    for (const m of tm.pokemon) {
      const bare = m.spread_source === "species_only"
        || (!m.item && !m.ability && !m.nature && !(m.moves && m.moves.length));
      if (bare) {
        lines.push(m.species);
        continue;
      }
      lines.push(m.item ? `${m.species} @ ${m.item}` : m.species);
      if (m.ability) lines.push(`Ability: ${m.ability}`);
      const spParts = STAT_ORDER.flatMap(([k, lbl]) => {
        const v = Number(m.spread?.[k] ?? 0);
        return Number.isFinite(v) && v > 0 ? [`${v} ${lbl}`] : [];
      });
      if (spParts.length > 0) lines.push(`EVs: ${spParts.join(" / ")}`);
      if (m.nature) lines.push(`${m.nature} Nature`);
      for (const mv of (m.moves ?? []).slice(0, 4)) lines.push(`- ${mv}`);
      lines.push("");
    }
    blocks.push(lines.join("\n").trim());
  }
  return blocks.join("\n\n---\n\n");
}

export function loadCustomBuckets(format: FormatId): SavedCustomBucket[] {
  try {
    const raw = localStorage.getItem(CUSTOM_STORE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (b): b is SavedCustomBucket =>
        Boolean(b && typeof b === "object"
          && typeof (b as SavedCustomBucket).id === "string"
          && typeof (b as SavedCustomBucket).name === "string"
          && typeof (b as SavedCustomBucket).text === "string"
          && (b as SavedCustomBucket).format === format),
    );
  } catch {
    return [];
  }
}

export function saveCustomBucket(bucket: Omit<SavedCustomBucket, "id" | "updatedAt"> & { id?: string }): SavedCustomBucket {
  const all = (() => {
    try {
      const raw = localStorage.getItem(CUSTOM_STORE_KEY);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? (parsed as SavedCustomBucket[]) : [];
    } catch {
      return [];
    }
  })();
  const entry: SavedCustomBucket = {
    id: bucket.id || `custom_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
    name: bucket.name.trim() || "Custom Field Bucket",
    format: bucket.format,
    text: bucket.text,
    updatedAt: Date.now(),
  };
  const next = [entry, ...all.filter((x) => x.id !== entry.id)].slice(0, 24);
  try {
    localStorage.setItem(CUSTOM_STORE_KEY, JSON.stringify(next));
  } catch { /* ignore storage quota */ }
  return entry;
}

export function deleteCustomBucket(id: string): void {
  try {
    const raw = localStorage.getItem(CUSTOM_STORE_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw) as SavedCustomBucket[];
    if (!Array.isArray(parsed)) return;
    localStorage.setItem(CUSTOM_STORE_KEY, JSON.stringify(parsed.filter((x) => x.id !== id)));
  } catch { /* ignore */ }
}

/** How many different Pokémon a bucket's teams field. */
export function bucketSpeciesCount(bucket: FieldBucketDto): number {
  return new Set(bucket.teams.flatMap((tm) => tm.pokemon.map((m) => m.species))).size;
}

/** Rough client-side estimate of unique opponents in a bucket (for workload preview only): the
 * distinct sets as listed. The server may split a set further (open-sheet sets get their observed
 * spreads), so the count a battery reports can be higher. */
export function estimateBucketTargets(bucket: FieldBucketDto | null, text: string): number {
  if (bucket) {
    const uniq = new Set<string>();
    for (const tm of bucket.teams) {
      for (const m of tm.pokemon) {
        uniq.add(JSON.stringify([m.species, m.item ?? "", m.ability ?? "", m.nature ?? "",
          [...(m.moves ?? [])].sort(), m.spread ?? null]));
      }
    }
    return Math.max(1, uniq.size);
  }
  const blocks = text.split(/^\s*-{3,}\s*$/m).map((b) => b.trim()).filter(Boolean);
  return Math.min(60, Math.max(1, blocks.length * 4));
}
