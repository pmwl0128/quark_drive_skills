/** Shared bits of the Console session chunk: kind badges + payload pretty-printing. Artifact
 * payloads are agent-authored skill JSON the panel must NOT re-validate (design §4.2 keeps
 * them verbatim) — rendering is best-effort, the raw text is always the fallback. */
import { SESSION_ARTIFACT_ORDER } from "@pokemon-champions/protocol";
import { useKindLabel } from "../../components/session/SessionActivity.tsx";

const STYLED_KINDS = new Set<string>([
  ...SESSION_ARTIFACT_ORDER,
  "audit",
  "answer-audit",
  "team",
  "tune-request",
]);

export function orderSessionKinds(heads: Record<string, string>): string[] {
  const present = Object.keys(heads);
  const ordered = SESSION_ARTIFACT_ORDER.filter((k) => k in heads);
  const rest = present.filter((k) => !(SESSION_ARTIFACT_ORDER as readonly string[]).includes(k));
  return [...ordered, ...rest];
}

export function KindBadge({ kind }: { kind: string }) {
  const label = useKindLabel();
  const cls = STYLED_KINDS.has(kind) ? kind : "other";
  return <span className={`uep-kind uep-kind-${cls}`}>{label(kind)}</span>;
}

/** Pretty-print a payload for DISPLAY only (the stored artifact stays verbatim). */
export function prettyPayload(text: string): string {
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return text;
  }
}

export function shortHash(hash: string): string {
  return hash.slice(0, 10);
}

export function localTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}
