/** "Diagnose this team" across a navigation. The diagnose tab lives on the assist page, so the team
 * crosses a route change instead of sibling-tab state: a structured team (optionally with goal and
 * anchor locks from the builder), a plain team-json from the library, or raw text pasted on the
 * home page. Kept apart from lib/team.ts so the home page can hand text over without loading the
 * team readers. */
import type { DIAGNOSIS_CHANGE_FIELDS, FormatId } from "@pokemon-champions/protocol";

const DIAGNOSE_FILL_KEY = "pc-diagnose-fill-v1";

type ChangeField = typeof DIAGNOSIS_CHANGE_FIELDS[number];

/** Raw pasted text; the diagnose form parses it like anything typed there. */
export interface DiagnoseTextFill { handoff: "text"; text: string; format?: FormatId }

/** Structured team hand-off preserving optional goal, locked slots, and edit permissions. */
export interface DiagnoseStructuredFill {
  handoff: "structured";
  team: unknown;
  format?: FormatId;
  goal?: string;
  lockedSlots?: number[];
  allowedChanges?: ChangeField[];
  sourceLabel?: string;
}

export const isDiagnoseTextFill = (fill: unknown): fill is DiagnoseTextFill =>
  typeof fill === "object" && fill !== null && (fill as { handoff?: unknown }).handoff === "text"
  && typeof (fill as { text?: unknown }).text === "string";

export const isDiagnoseStructuredFill = (fill: unknown): fill is DiagnoseStructuredFill =>
  typeof fill === "object" && fill !== null && (fill as { handoff?: unknown }).handoff === "structured"
  && "team" in fill;

/** Base species name with either prefix (`Mega Charizard X`) or suffix (`Charizard-Mega-X`)
 * stripped and lowercased, so Mega anchors always match their base stone-holding team slot. */
function megaBase(name: string): string {
  const s = name.trim().toLowerCase();
  if (s.startsWith("mega ")) {
    return s.slice(5).replace(/\s+[xyz]$/, "").trim();
  }
  return s.replace(/-mega(?:-[xyz])?$/, "").trim();
}

export interface AnchorDexEntry {
  name: string;
  nameZh?: string;
  nameJa?: string;
  isMega?: boolean;
  baseSpecies?: string;
  megaForms?: Array<{ name: string; requiredItem?: string | null }>;
}

/** Resolve a user-typed anchor token (English canonical, prefix/suffix Mega, localized nameZh/nameJa,
 * or non-trivial Mega hosts such as Greninja-Bond <-> Mega Greninja) to candidate canonical English
 * species names via the real `DexIndexEntry` map (audit #08). */
function resolveAnchorCandidates(
  token: string,
  dex?: Iterable<AnchorDexEntry> | Map<string, AnchorDexEntry>,
): string[] {
  const trimmed = token.trim();
  if (!trimmed) return [];
  const out = new Set<string>([trimmed]);
  if (!dex) return [...out];
  const lower = trimmed.toLowerCase();
  const list = dex instanceof Map ? [...dex.values()] : [...dex];
  const matchedEntries: AnchorDexEntry[] = [];
  for (const entry of list) {
    if (
      entry.name.toLowerCase() === lower
      || (entry.nameZh && entry.nameZh.trim().toLowerCase() === lower)
      || (entry.nameJa && entry.nameJa.trim().toLowerCase() === lower)
    ) {
      out.add(entry.name);
      matchedEntries.push(entry);
    }
  }
  for (const entry of matchedEntries) {
    // Mega form -> include all declared dex hosts (covers Greninja-Bond, Floette-Eternal, etc.) & baseSpecies.
    if (entry.isMega) {
      if (entry.baseSpecies) out.add(entry.baseSpecies);
      for (const host of list) {
        if (!host.isMega && host.megaForms?.some((mf) => mf.name === entry.name)) {
          out.add(host.name);
        }
      }
    } else if (entry.megaForms?.length) {
      // Base host -> include its declared Mega forms so a roster registered as Mega matches too.
      for (const mf of entry.megaForms) out.add(mf.name);
    }
  }
  return [...out];
}

/** Match builder anchor text (one or more species separated by commas/punctuation, supporting
 * prefix `Mega X`, suffix `X-Mega`, and localized zh/ja dex names) against team slots so handing
 * a candidate into Diagnose preserves the anchor lock without mutating anything. */
export function deriveAnchorLockedSlots(
  team: unknown,
  anchor: string | undefined,
  dex?: Iterable<AnchorDexEntry> | Map<string, AnchorDexEntry>,
): number[] {
  if (!anchor?.trim() || team === null || typeof team !== "object") return [];
  const rawMons = (team as { pokemon?: unknown }).pokemon;
  if (!Array.isArray(rawMons)) return [];
  const species = rawMons.slice(0, 6).map((m) =>
    m && typeof m === "object" && typeof (m as { species?: unknown }).species === "string"
      ? (m as { species: string }).species.trim()
      : "",
  );
  const targets = anchor
    .split(/[,，、;/|\n]+/)
    .map((part) => part.trim())
    .filter(Boolean);
  const locked = new Set<number>();
  for (const rawTarget of targets) {
    const candidates = resolveAnchorCandidates(rawTarget, dex);
    let matched = false;
    for (const target of candidates) {
      const exactKey = target.toLowerCase();
      species.forEach((sp, index) => {
        if (sp && sp.toLowerCase() === exactKey) {
          locked.add(index);
          matched = true;
        }
      });
    }
    if (!matched) {
      const baseKeys = new Set(candidates.map(megaBase).filter(Boolean));
      species.forEach((sp, index) => {
        if (sp && baseKeys.has(megaBase(sp))) locked.add(index);
      });
    }
  }
  return [...locked].sort((a, b) => a - b);
}

export function stashDiagnoseFill(team: unknown): void {
  try {
    sessionStorage.setItem(DIAGNOSE_FILL_KEY, JSON.stringify(team));
  } catch { /* storage blocked — the diagnose tab just opens on its own form */ }
}

export function stashDiagnoseText(text: string, format?: FormatId): void {
  stashDiagnoseFill({ handoff: "text", text, format } satisfies DiagnoseTextFill);
}

export function stashDiagnoseStructured(fill: Omit<DiagnoseStructuredFill, "handoff">): void {
  stashDiagnoseFill({ handoff: "structured", ...fill } satisfies DiagnoseStructuredFill);
}

/** Read AND CLEAR, like every hand-off: one trip only. */
export function takeDiagnoseFill(): unknown | null {
  try {
    const raw = sessionStorage.getItem(DIAGNOSE_FILL_KEY);
    if (!raw) return null;
    sessionStorage.removeItem(DIAGNOSE_FILL_KEY);
    return JSON.parse(raw) as unknown;
  } catch {
    return null;
  }
}
