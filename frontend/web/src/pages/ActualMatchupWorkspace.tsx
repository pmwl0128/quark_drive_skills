import type { ActualMatchupResponseDto, ActualOpponentsDto, BattleConditionsDto, FieldBucketDto, FormatId, TeamDoc, TeamMemberDoc } from "@pokemon-champions/protocol";
import { ActualMatchupResponseDtoSchema } from "@pokemon-champions/protocol";
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { IconFileImport, IconHistory } from "@tabler/icons-react";
import { CalcRail, type CalcRailApi, type CalcRailTarget } from "../components/CalcRail.tsx";
import { RailHandle, useSideRail } from "../components/SideRail.tsx";
import { SegmentedControl } from "../components/SegmentedControl.tsx";
import { useAsync, useDexIndex } from "../hooks.ts";
import {
  bucketSpeciesCount, deleteCustomBucket, estimateBucketTargets, loadCustomBuckets, saveCustomBucket,
  serializeBucketToText, type SavedCustomBucket,
} from "../lib/fieldBuckets.ts";
import { parseTeamInput } from "../lib/parseTeamInput.ts";
import { displayName, useLang } from "../i18n.ts";
import { matchupError } from "./matchup/errors.ts";
import { useMatchupT } from "./matchup/messages.ts";
import { formatTeamPlainText, readTeamMembers, takeMatchupFill, type TeamMemberish } from "../lib/team.ts";
import { TeamImageImport } from "../components/library/TeamImageImport.tsx";
import { useRuntime } from "../runtime/context.tsx";
import { useTeamCodeLookup } from "../lib/teamCodeLookup.ts";
import { useTransferT } from "../lib/library/transferMessages.ts";
import { useLibraryDrop, useLibraryReceiver, useLibrarySource } from "../lib/library/workspace.tsx";
import { toTeamDoc } from "../lib/teamDoc.ts";
import type { DexIndexEntry } from "../runtime/adapter.ts";
import type { BuildOption } from "../lib/buildState.ts";
import { roveFocus, useFocusOnOpen, usePopover } from "../lib/popover.ts";
import { MonBuildEditor } from "../components/library/MonBuildEditor.tsx";
import { TeamSprites } from "../components/TeamDots.tsx";
import { clearRecords, deleteRecord, finishRecord, freshness, isCutOff, readResult, readSelected, relativeTime, saveSelected, snapshotOf, startRecord, useAssistRecords, type AssistRecord } from "../lib/runRecords.ts";
import { preloadable } from "../lib/preloadable.ts";

const ActualResult = lazy(() => import("./matchup/ActualResult.tsx").then(module => ({ default: module.ActualResult })));

// The library store loads with the list, not with the page.
const TeamImportList = preloadable(() => import("../components/library/TeamImportList.tsx"));

type InputMode = "manual" | "text";
type OpponentScope = "top_k" | "roster" | "field_pool";
type Spread = Record<"hp" | "atk" | "def" | "spa" | "spd" | "spe", number>;
interface DraftMember extends TeamMemberish { id: string; spread: Spread; moves: string[] }

const WEATHER_OPTIONS = ["", "Sun", "Rain", "Sand", "Snow"] as const;
const TERRAIN_OPTIONS = ["", "Electric", "Grassy", "Psychic", "Misty"] as const;

/** Session storage keeps the editable draft. Complete batteries live in runRecords; writing their
 * tables synchronously on every draft edit would duplicate IndexedDB and block the page. */
const STORE_KEY = "pc-actual-matchup-v1";

interface Stash {
  mode?: InputMode;
  members?: DraftMember[];
  text?: string;
  topK?: number;
  opponentScope?: OpponentScope;
  opponentsText?: string;
  opponentsDoc?: unknown;
  fieldPoolText?: string;
  conditions?: BattleConditionsDto;
  /** Read-only compatibility with a session saved before runRecords. */
  response?: unknown;
}

function readStash(): Stash {
  try {
    return JSON.parse(sessionStorage.getItem(STORE_KEY) ?? "{}") as Stash;
  } catch {
    return {};
  }
}

function writeStash(s: Omit<Stash, "response">): void {
  try {
    sessionStorage.setItem(STORE_KEY, JSON.stringify(s));
  } catch { /* storage blocked — continuity just won't survive navigation */ }
}

/** Module scope keeps a paid battery alive across navigation. The original continuation finishes
 * its run record even after unmount; a returning workspace attaches to the same promise. */
/** What a battery in flight is calculating, for the progress line; a count the page cannot know
 * before the server has read the text (a pasted team, typed opponents, a pool) stays null. */
interface BatteryScope {
  kind: OpponentScope;
  sources: number | null;
  targets: number | null;
}
interface ActiveBatteryTask {
  promise: Promise<ActualMatchupResponseDto>;
  scope: BatteryScope;
}
let activeBatteryTask: ActiveBatteryTask | null = null;

const EMPTY_SPREAD: Spread = { hp: 0, atk: 0, def: 0, spa: 0, spd: 0, spe: 0 };
const TOP_K_PRESETS = [8, 20, 30, 50, 60] as const;
/** One team's worth of builds per battery (the bridge's MATCHUP_SOURCE_MAX). */
const MAX_BUILDS = 6;

function newMember(seed?: TeamMemberish, index = 0): DraftMember {
  return {
    id: `${Date.now()}-${index}-${Math.random().toString(36).slice(2, 7)}`,
    species: seed?.species ?? "",
    item: seed?.item ?? "",
    ability: seed?.ability ?? "",
    nature: seed?.nature ?? "",
    moves: [...(seed?.moves ?? []), "", "", "", ""].slice(0, 4),
    spread: { ...EMPTY_SPREAD, ...(seed?.spread ?? {}) },
  };
}

function membersFromTeam(team: unknown): DraftMember[] {
  return readTeamMembers(team).slice(0, MAX_BUILDS).map((member, index) => newMember(member, index));
}

function teamFromMembers(format: FormatId, members: DraftMember[]) {
  return {
    schema_version: 1, format, season: null, rule: null,
    pokemon: members.filter((member) => member.species.trim()).map((member) => ({
      species: member.species.trim(), item: member.item?.trim() || null,
      ability: member.ability?.trim() || null, nature: member.nature?.trim() || null,
      moves: member.moves.map((move) => move.trim()).filter(Boolean).slice(0, 4),
      spread: member.spread, tera: null, completeness: "extracted_set",
    })),
    provenance: null,
  };
}

/** 导入队伍: one of the reader's kept teams of this format replaces the builds. A page that works on
 * one whole team takes it straight from here; the dock stays the way for a single Pokémon. */
function TeamImport({ format, onPick, replaceCurrent }: { format: FormatId; onPick: (doc: TeamDoc) => void; replaceCurrent: boolean }) {
  const t = useMatchupT();
  const canTeamCode = useTeamCodeLookup();
  const pop = usePopover();
  const list = useRef<HTMLDivElement>(null);
  useFocusOnOpen(pop.open, list, "[role=menuitem]");
  const preloadList = () => void TeamImportList.preload().catch(() => {});
  return (
    <div className="team-import" ref={pop.wrap} onBlur={pop.onBlur}>
      <button ref={pop.trigger} type="button" className={`ghost-btn team-import-btn${pop.open ? " open" : ""}`}
        aria-haspopup="menu" aria-expanded={pop.open} title={t(canTeamCode ? "actual.importTeamHint" : "actual.importTeamHintNoCode")} onClick={pop.toggle}
        onPointerEnter={preloadList} onFocus={preloadList}>
        <IconFileImport size={16} aria-hidden />{t("actual.importTeam")}
      </button>
      {pop.open && (
        <div ref={list} className="duel-pop team-import-pop" role="menu" aria-label={t("actual.importTeam")}
          onKeyDown={(event) => { if (!(event.target instanceof HTMLInputElement)) roveFocus(event, "[role=menuitem]"); }}>
          <TeamImportList format={format} autoFocus replaceCurrent={replaceCurrent} onPick={(doc) => { pop.setOpen(false); onPick(doc); }} />
        </div>
      )}
    </div>
  );
}

/** A draft member as the build editor's document, and back. */
const docOf = (member: DraftMember): TeamMemberDoc => ({
  species: member.species, item: member.item || null, ability: member.ability || null,
  nature: member.nature || null, moves: member.moves.filter(Boolean), spread: member.spread,
});
const fromDoc = (doc: TeamMemberDoc, id: string): DraftMember => ({
  id, species: doc.species, item: doc.item ?? "", ability: doc.ability ?? "", nature: doc.nature ?? "",
  moves: [...doc.moves, "", "", "", ""].slice(0, 4), spread: { ...EMPTY_SPREAD, ...(doc.spread ?? {}) },
});

/** One of our builds, edited with the same editor as a box Pokémon (the calculator's inputs), its
 * environment builds taken from this page's format. */
function MemberEditor({ member, index, count, format, onChange, onRemove }: {
  member: DraftMember; index: number; count: number; format: FormatId;
  onChange: (next: DraftMember) => void; onRemove: () => void;
}) {
  const t = useMatchupT();
  return (
    <article className="actual-member-card">
      <header className="actual-member-head">
        <span className="actual-member-index num">{String(index + 1).padStart(2, "0")}</span>
        <button type="button" className="mini-x" onClick={onRemove} disabled={count === 1}
          aria-label={t("actual.remove")} title={t("actual.remove")}>✕</button>
      </header>
      <div className="actual-member-body">
        <MonBuildEditor value={docOf(member)} onChange={(doc) => onChange(fromDoc(doc, member.id))}
          formats={[format]} />
      </div>
    </article>
  );
}

function Elapsed() {
  const t = useMatchupT();
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const started = Date.now();
    const timer = window.setInterval(() => setSeconds(Math.floor((Date.now() - started) / 1000)), 1000);
    return () => window.clearInterval(timer);
  }, []);
  return <span className="num">{t("actual.elapsed").replace("{n}", String(seconds))}</span>;
}

/** A battery as it was run: its format, its opponent range and its team (builds or text). */
interface BatteryInput {
  format: FormatId;
  topK: number;
  mode: InputMode;
  members?: DraftMember[];
  text?: string;
  opponentScope?: OpponentScope;
  opponents?: unknown;
  opponentsText?: string;
  fieldPool?: FieldBucketDto;
  fieldPoolText?: string;
  conditions?: BattleConditionsDto;
}

/** The stated roster as the request carries it: every member the lenient reader sees, with empty
 * fields left out so a bare name stays a name. Whether a half-filled set is acceptable is the
 * server's call, and it names the member. */
function opponentsRequest(doc: unknown): ActualOpponentsDto {
  return {
    pokemon: readTeamMembers(doc).map((m) => ({
      species: m.species,
      ...(m.item ? { item: m.item } : {}),
      ...(m.ability ? { ability: m.ability } : {}),
      ...(m.nature ? { nature: m.nature } : {}),
      ...(m.moves?.length ? { moves: m.moves } : {}),
      ...(m.spread && Object.values(m.spread).some((v) => Number(v) > 0) ? { spread: m.spread } : {}),
    })),
  };
}

function recoverConditions(record: AssistRecord<BatteryInput>, past: ActualMatchupResponseDto | null): BattleConditionsDto {
  const fromInput = record.input.conditions;
  if (fromInput && Object.keys(fromInput).length > 0) return { ...fromInput };
  const fromRes = (past?.result as { conditions?: BattleConditionsDto } | undefined)?.conditions;
  return fromRes && typeof fromRes === "object" ? { ...fromRes } : {};
}

function recoverOpponentState(record: AssistRecord<BatteryInput>, past: ActualMatchupResponseDto | null): {
  scope: OpponentScope;
  opponentsDoc: unknown;
  opponentsText: string;
  fieldPoolText: string;
  partialRecovery: boolean;
} {
  const resScope = (past?.result as { opponent_scope?: string } | undefined)?.opponent_scope;
  const isFieldPool = record.input.opponentScope === "field_pool"
    || Boolean(record.input.fieldPool) || Boolean(record.input.fieldPoolText?.trim())
    || Boolean(past?.fieldPlan) || resScope === "field_pool";
  if (isFieldPool) {
    const txt = record.input.fieldPoolText?.trim()
      || (record.input.fieldPool ? serializeBucketToText(record.input.fieldPool) : "");
    return { scope: "field_pool", opponentsDoc: null, opponentsText: "", fieldPoolText: txt, partialRecovery: !txt };
  }
  const isRoster = record.input.opponentScope === "roster" || Boolean(record.input.opponents)
    || Boolean(record.input.opponentsText?.trim()) || Boolean(past?.opponents) || resScope === "stated_roster";
  if (!isRoster) {
    return { scope: "top_k", opponentsDoc: null, opponentsText: "", fieldPoolText: "", partialRecovery: false };
  }
  const doc = record.input.opponents ?? past?.opponents ?? null;
  if (doc && readTeamMembers(doc).length > 0) {
    return { scope: "roster", opponentsDoc: doc, opponentsText: "", fieldPoolText: "", partialRecovery: false };
  }
  if (record.input.opponentsText?.trim()) {
    return { scope: "roster", opponentsDoc: null, opponentsText: record.input.opponentsText.trim(), fieldPoolText: "", partialRecovery: false };
  }
  const previewOpps = past?.selection?.preview_matrix?.opponents ?? [];
  if (previewOpps.length > 0) {
    return { scope: "roster", opponentsDoc: null, opponentsText: previewOpps.join("\n"), fieldPoolText: "", partialRecovery: true };
  }
  return { scope: "roster", opponentsDoc: null, opponentsText: "", fieldPoolText: "", partialRecovery: true };
}

function batteryOf(record: AssistRecord<BatteryInput>): ActualMatchupResponseDto | null {
  return readResult(record, ActualMatchupResponseDtoSchema);
}

/** 历史计算: the batteries this browser has run (lib/runRecords.ts) — each spends allowance, so each
 * is kept with the data it was run against. Picking one puts its team back in the editor and its
 * result on screen. Built like 导入队伍 beside it: a button and a menu. */
function BatteryHistory({ records, shown, onPick }: {
  records: AssistRecord<BatteryInput>[]; shown: string | null; onPick: (record: AssistRecord<BatteryInput>) => void;
}) {
  const t = useMatchupT();
  const { lang } = useLang();
  const { capabilities } = useRuntime();
  const pop = usePopover();
  const list = useRef<HTMLDivElement>(null);
  const [confirming, setConfirming] = useState(false);
  useFocusOnOpen(pop.open, list, "[role=menuitem]");
  return (
    <div className="team-import battery-history" ref={pop.wrap} onBlur={pop.onBlur}>
      <button ref={pop.trigger} type="button" className={`ghost-btn team-import-btn${pop.open ? " open" : ""}`}
        aria-haspopup="menu" aria-expanded={pop.open} onClick={pop.toggle}>
        <IconHistory size={16} aria-hidden />{t("actual.history")}
        {records.length > 0 && <span className="battery-count num">{records.length}</span>}
      </button>
      {pop.open && (
        <div ref={list} className="duel-pop team-import-pop battery-pop" role="menu" aria-label={t("actual.history")}
          onKeyDown={(event) => roveFocus(event, "[role=menuitem]")}>
          {records.length === 0 && <p className="battery-empty">{t("actual.historyEmpty")}</p>}
          {records.map((record) => {
            const result = batteryOf(record);
            const species = result ? readTeamMembers(result.team).map((m) => m.species)
              : (record.input.members ?? []).map((m) => m.species).filter(Boolean);
            const cutOff = isCutOff(record);
            const { dataChanged, engineChanged } = freshness(record, capabilities, [record.input.format]);
            const badge = record.status === "running" ? (cutOff ? "actual.historyInterrupted" : "actual.historyRunning")
              : (dataChanged || engineChanged) ? "actual.historyStale" : null;
            return (
              <div key={record.id} className={`battery-row${record.id === shown ? " on" : ""}`}>
                <button type="button" role="menuitem" className="battery-pick" disabled={!result}
                  onClick={() => { if (result) { pop.setOpen(false); onPick(record); } }}>
                  <TeamSprites species={species} />
                  <span className="battery-meta">
                    <span>{t(`format.${record.input.format}`)} · {record.input.opponentScope === "field_pool" || record.input.fieldPool || record.input.fieldPoolText
                      ? t("actual.scope.fieldPool")
                      : record.input.opponentScope === "roster" || record.input.opponents || record.input.opponentsText
                        ? t("actual.customOpponents")
                        : t("actual.historyTop").replace("{k}", String(record.input.topK))}</span>
                    <span className="num">{relativeTime(record.createdAt, lang, t("actual.justNow"))}</span>
                    {badge && <span className={`battery-badge${dataChanged ? " stale" : ""}`}>{t(badge)}</span>}
                  </span>
                </button>
                <button type="button" className="battery-del" aria-label={t("actual.historyDelete")}
                  title={t("actual.historyDelete")} onClick={() => deleteRecord(record.id)}>×</button>
              </div>
            );
          })}
          {records.some((r) => r.status !== "running") && (
            <div className="battery-foot">
              {confirming ? (
                <>
                  <button type="button" className="linkish danger" onClick={() => { clearRecords("matchup"); setConfirming(false); }}>
                    {t("actual.historyConfirm")}</button>
                  <button type="button" className="linkish" onClick={() => setConfirming(false)}>{t("actual.historyCancel")}</button>
                </>
              ) : (
                <button type="button" className="linkish" onClick={() => setConfirming(true)}>{t("actual.historyClear")}</button>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/** The note over a result from history whose data has since changed. */
function BatteryFreshness({ record, onRerun }: { record: AssistRecord<BatteryInput>; onRerun: () => void }) {
  const t = useMatchupT();
  const { capabilities } = useRuntime();
  const { dataChanged, ruleChanged, engineChanged } = freshness(record, capabilities, [record.input.format]);
  if (!dataChanged && !ruleChanged && !engineChanged) return null;
  return (
    <div className="notice battery-fresh" role="status">
      {record.snapshot.deploymentId === "legacy-session" ? t("actual.legacyNote") : ruleChanged
        ? t("actual.ruleNote").replace("{season}", record.snapshot.season).replace("{rule}", record.snapshot.rule)
        : dataChanged
          ? t("actual.staleNote").replace("{asOf}", record.snapshot.asOf ?? "—")
          : t("actual.engineNote")}
      <button type="button" className="linkish" onClick={onRerun}>{t("actual.rerun")}</button>
    </div>
  );
}

/** What a built-in pool is made of, before anything is spent on it: its size and its heaviest teams. */
function BucketPreview({ bucket }: { bucket: FieldBucketDto }) {
  const t = useMatchupT();
  const total = bucket.teams.reduce((sum, team) => sum + team.weight, 0) || 1;
  const heaviest = [...bucket.teams].sort((a, b) => b.weight - a.weight).slice(0, 4);
  return (
    <div className="actual-pool-preview">
      <div className="actual-pool-stats num">
        <span>{t("actual.fieldPool.teams").replace("{n}", String(bucket.teams.length))}</span>
        <span>{t("actual.fieldPool.species").replace("{n}", String(bucketSpeciesCount(bucket)))}</span>
      </div>
      <div className="actual-pool-teams" aria-label={t("actual.fieldPool.topTeams")}>
        {heaviest.map((team) => (
          <div key={team.id} className="actual-pool-team">
            <TeamSprites species={team.pokemon.map((m) => m.species)} />
            <span className="actual-pool-team-label" title={team.label}>{team.label}</span>
            <span className="actual-pool-team-weight num">{Math.round(team.weight / total * 100)}%</span>
          </div>
        ))}
      </div>
      {bucket.teams.length > heaviest.length && (
        <span className="actual-scope-hint">{t("actual.fieldPool.more").replace("{n}", String(bucket.teams.length))}</span>
      )}
      <p className="actual-scope-hint">{t("actual.fieldPool.builtinNote")}</p>
    </div>
  );
}

export function ActualMatchupWorkspace({ format, onFormatChange }: {
  format: FormatId; onFormatChange: (format: FormatId) => void;
}) {
  const t = useMatchupT();
  const { adapter, capabilities } = useRuntime();
  const canTeamCode = useTeamCodeLookup();
  const { lang } = useLang();
  const dexIndex = useDexIndex();
  const species = dexIndex.status === "ready" ? dexIndex.data : [];
  /** A refusal the reader can fix names what to fix (by error code, design §7); anything else keeps
   * the generic retry line. Canonical names read in the page's language; typed text stays as typed. */
  const errorText = (reason: unknown): string => {
    const { key, names } = matchupError(reason);
    const shown = names.map((name) => {
      const mon = species.find((m) => m.name === name);
      return mon ? displayName(mon, lang) : name;
    });
    return t(key).replace("{names}", shown.join(lang === "en" ? ", " : "、"));
  };
  const stash = useMemo(readStash, []);
  const { records, ready } = useAssistRecords<BatteryInput>("matchup");
  // The history record whose result is on screen, when it came from one.
  const [shownId, setShownId] = useState<string | null>(readSelected("matchup"));
  const showRecord = useCallback((id: string | null) => { setShownId(id); saveSelected("matchup", id); }, []);
  const shownRecord = records.find((record) => record.id === shownId && record.status === "done") ?? null;
  // An older stash may name the retired "from other tools" mode: those teams arrive through the
  // library dock now.
  const [mode, setMode] = useState<InputMode>(stash.mode === "text" ? "text" : "manual");
  const [members, setMembers] = useState<DraftMember[]>(
    () => (stash.members?.length ? stash.members.slice(0, MAX_BUILDS) : [newMember()]));
  const [text, setText] = useState(stash.text ?? "");
  const [topK, setTopK] = useState(stash.topK ?? 30);
  const [opponentScope, setOpponentScope] = useState<OpponentScope>(
    stash.opponentScope === "roster" || stash.opponentScope === "field_pool" ? stash.opponentScope : "top_k",
  );
  const [opponentsText, setOpponentsText] = useState(stash.opponentsText ?? "");
  const [opponentsDoc, setOpponentsDoc] = useState<unknown>(stash.opponentsDoc ?? null);
  const [builtinBuckets, setBuiltinBuckets] = useState<FieldBucketDto[]>([]);
  const [bucketsLoaded, setBucketsLoaded] = useState(false);
  const [customBuckets, setCustomBuckets] = useState<SavedCustomBucket[]>(() => loadCustomBuckets(format));
  const [selectedBucketId, setSelectedBucketId] = useState<string>("builtin:0");
  const [fieldPoolText, setFieldPoolText] = useState(stash.fieldPoolText ?? "");
  const [customBucketName, setCustomBucketName] = useState("");
  const [conditions, setConditions] = useState<BattleConditionsDto>(stash.conditions ?? {});

  useEffect(() => {
    setCustomBuckets(loadCustomBuckets(format));
    setBucketsLoaded(false);
    let live = true;
    adapter.fieldBuckets?.(format).then((res) => {
      if (!live) return;
      setBuiltinBuckets(res.buckets ?? []);
      setBucketsLoaded(true);
    }, () => {
      if (live) {
        setBuiltinBuckets([]);
        setBucketsLoaded(true);
      }
    });
    return () => { live = false; };
  }, [adapter, format]);

  useEffect(() => {
    if (selectedBucketId === "text") return;
    if (!bucketsLoaded && selectedBucketId.startsWith("builtin:")) return;
    const validBuiltin = selectedBucketId.startsWith("builtin:")
      && Number(selectedBucketId.slice("builtin:".length)) < builtinBuckets.length;
    const validCustom = selectedBucketId.startsWith("custom:")
      && customBuckets.some((b) => b.id === selectedBucketId.slice("custom:".length));
    if (validBuiltin || validCustom) return;
    if (builtinBuckets.length > 0) setSelectedBucketId("builtin:0");
    else if (customBuckets.length > 0) setSelectedBucketId(`custom:${customBuckets[0]!.id}`);
    else setSelectedBucketId("text");
  }, [selectedBucketId, builtinBuckets, customBuckets, bucketsLoaded]);

  const activeBuiltinBucket = useMemo(() => {
    if (!selectedBucketId.startsWith("builtin:")) return null;
    const idx = Number(selectedBucketId.slice("builtin:".length));
    return builtinBuckets[idx] ?? null;
  }, [selectedBucketId, builtinBuckets]);

  const activeCustomBucket = useMemo(() => {
    if (!selectedBucketId.startsWith("custom:")) return null;
    const id = selectedBucketId.slice("custom:".length);
    return customBuckets.find((b) => b.id === id) ?? null;
  }, [selectedBucketId, customBuckets]);
  const [restoreWarning, setRestoreWarning] = useState(false);
  const [initialResultView, setInitialResultView] = useState<"ko" | "check" | "selection" | undefined>(undefined);
  const [running, setRunning] = useState(false);
  const [runScope, setRunScope] = useState<BatteryScope | null>(null);
  const [error, setError] = useState<unknown>(null);
  // A refusal names what to fix in the opponent input; once that input changes it no longer applies.
  useEffect(() => { setError(null); }, [opponentScope, opponentsText, opponentsDoc, fieldPoolText, selectedBucketId]);
  const [quota, setQuota] = useState<{ used: number; limit: number } | null>(null);
  const [response, setResponse] = useState<ActualMatchupResponseDto | null>(() => {
    // Re-validate through the schema rather than trusting readStash's raw JSON.parse: a response
    // cached by an OLDER build can lack fields this build reads unconditionally, and rendering it
    // raw would white-screen the tab. safeParse fills defaults for a compatible cache and drops
    // an incompatible one (same guard the diagnose tab applies to its report).
    const parsed = ActualMatchupResponseDtoSchema.safeParse(stash.response);
    return parsed.success ? parsed.data : null;
  });
  const resultRef = useRef<HTMLDivElement>(null);
  const rail = useSideRail(380, "calc");
  const restoreHistoryRecord = useCallback((record: AssistRecord<BatteryInput>, past: ActualMatchupResponseDto) => {
    if (record.input.format !== format) onFormatChange(record.input.format);
    const loaded = membersFromTeam(past.team);
    if (loaded.length) {
      setMembers(loaded);
      setMode("manual");
    } else if (record.input.mode === "text" && record.input.text) {
      setText(record.input.text);
      setMode("text");
    }
    setTopK(record.input.topK);
    const oppRecovered = recoverOpponentState(record, past);
    setOpponentScope(oppRecovered.scope);
    setOpponentsDoc(oppRecovered.opponentsDoc);
    setOpponentsText(oppRecovered.opponentsText);
    if (oppRecovered.scope === "field_pool" && oppRecovered.fieldPoolText) {
      setSelectedBucketId("text");
      setFieldPoolText(oppRecovered.fieldPoolText);
    }
    setRestoreWarning(oppRecovered.partialRecovery);
    setConditions(recoverConditions(record, past));
    setError(null);
    setResponse(past);
    showRecord(record.id);
  }, [format, onFormatChange, showRecord]);

  const restored = useRef(false);
  useEffect(() => {
    if (!ready || restored.current) return;
    restored.current = true;
    if (activeBatteryTask) return;
    const saved = records.find(record => record.id === shownId && record.status === "done");
    const previous = saved && batteryOf(saved);
    if (saved && previous) {
      restoreHistoryRecord(saved, previous);
      return;
    }
    // A legacy session result without an associated record is retained once in the asynchronous
    // history. Its data identity is unknown, so freshness must never label it current.
    const legacy = ActualMatchupResponseDtoSchema.safeParse(stash.response);
    if (!legacy.success) return;
    const record = startRecord<BatteryInput>("matchup", { format: legacy.data.result.format,
      topK: legacy.data.result.top_k, mode, members, text }, lang,
    { season: "unknown", rule: "unknown", asOf: null, deploymentId: "legacy-session", data: {} });
    finishRecord(record.id, legacy.data);
    showRecord(record.id);
    if (legacy.data.result.format !== format) onFormatChange(legacy.data.result.format);
  }, [ready, records, shownId, format, onFormatChange, stash, mode, members, text, lang, showRecord, restoreHistoryRecord]);

  const pickFromRail = useCallback((_target: CalcRailTarget, entry: DexIndexEntry,
                                    option: BuildOption | null) => {
    const emptyIndex = members.findIndex((member) => !member.species.trim());
    if (emptyIndex < 0 && members.length >= MAX_BUILDS) {
      return { ok: false as const, reason: "full" as const };
    }
    restored.current = true;
    const picked = newMember({
      species: entry.name,
      item: option?.modal.item ?? "",
      ability: option?.modal.ability ?? "",
      nature: option?.modal.nature ?? "",
      moves: option?.modal.moves ?? [],
      spread: { ...EMPTY_SPREAD, ...(option?.modal.sps ?? {}) },
    }, emptyIndex >= 0 ? emptyIndex : members.length);
    setMembers(emptyIndex >= 0
      ? members.map((member, index) => index === emptyIndex ? picked : member)
      : [...members, picked]);
    setMode("manual");
    setResponse(null);
    showRecord(null);
    setError(null);
    return { ok: true as const };
  }, [members, showRecord]);

  const railApi = useMemo<CalcRailApi>(() => ({
    format,
    targets: [{ id: "primary", label: t("actual.inputTitle") }],
    maxItems: MAX_BUILDS,
    pick: pickFromRail,
  }), [format, pickFromRail, t]);

  const loadTeam = (team: unknown, nextFormat?: FormatId) => {
    const loaded = membersFromTeam(team);
    if (!loaded.length) return;
    restored.current = true;
    setMembers(loaded); setMode("manual"); setResponse(null); showRecord(null); setError(null);
    if (nextFormat) onFormatChange(nextFormat);
  };
  useEffect(() => {
    const fill = takeMatchupFill();
    if (fill) {
      loadTeam(fill.team, fill.format);
      if (fill.opponents && readTeamMembers(fill.opponents).length > 0) {
        setOpponentScope("roster");
        setOpponentsDoc(fill.opponents);
        setOpponentsText("");
      } else {
        setOpponentScope("top_k");
        setOpponentsDoc(null);
        setOpponentsText("");
      }
      setConditions(fill.conditions ? { ...fill.conditions } : {});
      setRestoreWarning(false);
      setInitialResultView(fill.initialView ?? "check");
    }
  }, []);
  useEffect(() => {
    writeStash({ mode, members, text, topK, opponentScope, opponentsText, opponentsDoc, fieldPoolText, conditions });
  }, [mode, members, text, topK, opponentScope, opponentsText, opponentsDoc, fieldPoolText, conditions]);

  const sourceTeam = useMemo(() => teamFromMembers(format, members), [format, members]);
  const parsedText = useAsync(() => mode === "text" ? parseTeamInput(text, format, adapter, canTeamCode)
    : Promise.resolve({ doc: null, error: null }), [mode, text, format, adapter, canTeamCode]);
  const textError = mode === "text" && parsedText.status === "ready" ? parsedText.data.error : null;

  // The library workspace (design §2.4): a saved team becomes ours, a saved Pokémon joins our
  // builds, and our team on screen can be kept. The input panel is the drop zone.
  const bt = useTransferT();
  useLibraryReceiver({ id: "matchup-team", kind: "team", label: bt("transfer.matchup.team"),
    receive: ({ doc }) => {
      if (!membersFromTeam(doc).length) return { ok: false, message: bt("transfer.unreadable") };
      loadTeam(doc, doc.format);
      return { ok: true };
    } });
  useLibraryReceiver({ id: "matchup-mon", kind: "pokemon", label: bt("transfer.matchup.mon"),
    receive: ({ member }) => {
      const emptyIndex = members.findIndex((row) => !row.species.trim());
      if (emptyIndex < 0 && members.length >= MAX_BUILDS) return { ok: false, message: bt("transfer.matchup.full") };
      restored.current = true;
      const added = newMember(member, emptyIndex >= 0 ? emptyIndex : members.length);
      setMembers(emptyIndex >= 0
        ? members.map((row, index) => index === emptyIndex ? added : row) : [...members, added]);
      setMode("manual"); setResponse(null); showRecord(null); setError(null);
      return { ok: true };
    } });
  useLibraryReceiver({ id: "matchup-opponents", kind: "team", label: t("actual.opponentsImport"),
    receive: ({ doc }) => {
      if (!readTeamMembers(doc).length) return { ok: false, message: bt("transfer.unreadable") };
      setOpponentScope("roster");
      setOpponentsDoc(doc);
      setOpponentsText("");
      setRestoreWarning(false);
      return { ok: true };
    } });
  useLibrarySource({ id: "matchup-keep", origin: "matchup", kind: "team", label: bt("transfer.matchup.save"),
    read: () => mode === "text" ? (parsedText.status === "ready" ? parsedText.data.doc : null)
      : toTeamDoc(sourceTeam, format) });
  const drop = useLibraryDrop(["matchup-team", "matchup-mon"]);
  const sourceCount = mode === "text" ? null : readTeamMembers(sourceTeam).length;
  const oppRosterMembers = useMemo(() => readTeamMembers(opponentsDoc), [opponentsDoc]);
  const effectiveFieldPoolText = activeCustomBucket ? activeCustomBucket.text : fieldPoolText;
  const effectiveTargets = opponentScope === "roster"
    ? (oppRosterMembers.length || 6)
    : opponentScope === "field_pool"
      ? estimateBucketTargets(activeBuiltinBucket, effectiveFieldPoolText)
      : topK;
  const estimatedUnits = sourceCount ? Math.ceil(sourceCount * effectiveTargets / 30) : null;
  const refreshQuota = () => adapter.quota?.().then(
    (all) => setQuota(all.matchup), () => {});
  useEffect(() => { refreshQuota(); }, [adapter]);
  // Re-attach to a battery still in flight from an earlier mount of this workspace.
  useEffect(() => {
    const task = activeBatteryTask;
    if (!task) return;
    let live = true;
    setRunning(true);
    setRunScope(task.scope);
    setError(null);
    task.promise.then((next) => {
      if (!live) return;
      setResponse(next);
      const normalized = membersFromTeam(next.team);
      if (normalized.length) setMembers(normalized);
      refreshQuota();
    }, (reason: unknown) => {
      if (live) setError(reason ?? new Error("failed"));
    }).finally(() => {
      if (live) setRunning(false);
    });
    return () => { live = false; };
  }, []);

  const hasIllegalSpread = mode === "manual" && members.some((member) =>
    Object.values(member.spread).reduce((sum, value) => sum + value, 0) > 66);

  const cleanConditions = useMemo<BattleConditionsDto | undefined>(() => {
    const out: BattleConditionsDto = {};
    if (conditions.weather) out.weather = conditions.weather;
    if (conditions.terrain) out.terrain = conditions.terrain;
    if (conditions.trick_room) out.trick_room = true;
    return Object.keys(out).length > 0 ? out : undefined;
  }, [conditions]);

  const hasOpponentInput = opponentScope === "top_k"
    || (opponentScope === "roster" && (oppRosterMembers.length > 0 || !!opponentsText.trim()))
    || (opponentScope === "field_pool" && (
      Boolean(activeBuiltinBucket && activeBuiltinBucket.teams.length > 0)
      || Boolean(effectiveFieldPoolText.trim())
    ));

  const runWith = async (override?: { input: BatteryInput; past?: ActualMatchupResponseDto | null }) => {
    const reqFmt = override ? override.input.format : format;
    const reqTopK = override ? override.input.topK : topK;
    const reqMode: InputMode = override
      ? (override.input.mode === "text" && override.input.text ? "text" : "manual")
      : mode;
    const reqTeam = override
      ? (override.past?.team ?? (override.input.members?.length ? teamFromMembers(reqFmt, override.input.members) : null))
      : sourceTeam;
    const reqText = override ? (override.input.text ?? "").trim() : text.trim();
    const oppRec = override ? recoverOpponentState(override.input ? { input: override.input } as AssistRecord<BatteryInput> : shownRecord!, override.past ?? null) : null;
    const reqOppScope: OpponentScope = oppRec ? oppRec.scope : opponentScope;
    const reqOppDoc = oppRec ? oppRec.opponentsDoc : opponentsDoc;
    const reqOppText = oppRec ? oppRec.opponentsText : opponentsText.trim();
    const reqOppDocCount = readTeamMembers(reqOppDoc).length;
    const reqFieldPoolObj = override ? override.input.fieldPool : (reqOppScope === "field_pool" ? activeBuiltinBucket ?? undefined : undefined);
    const reqFieldPoolText = override
      ? (override.input.fieldPoolText ?? oppRec?.fieldPoolText ?? "").trim()
      : (reqOppScope === "field_pool" && !activeBuiltinBucket ? effectiveFieldPoolText.trim() : "");
    const rawConds = override ? recoverConditions({ input: override.input } as AssistRecord<BatteryInput>, override.past ?? null) : conditions;
    const reqConds: BattleConditionsDto | undefined = (() => {
      const out: BattleConditionsDto = {};
      if (rawConds.weather) out.weather = rawConds.weather;
      if (rawConds.terrain) out.terrain = rawConds.terrain;
      if (rawConds.trick_room) out.trick_room = true;
      return Object.keys(out).length > 0 ? out : undefined;
    })();

    const hasInput = reqMode === "text" ? !!reqText : readTeamMembers(reqTeam).length > 0;
    const hasOpp = reqOppScope === "top_k"
      || (reqOppScope === "roster" && (reqOppDocCount > 0 || !!reqOppText))
      || (reqOppScope === "field_pool" && (Boolean(reqFieldPoolObj) || !!reqFieldPoolText));
    if (!hasInput || !hasOpp || (!override && (hasIllegalSpread || textError)) || running || activeBatteryTask) return;
    const scope: BatteryScope = {
      kind: reqOppScope,
      sources: reqMode === "text" ? null : readTeamMembers(reqTeam).length,
      targets: reqOppScope === "top_k" ? reqTopK : reqOppScope === "roster" && reqOppDocCount > 0 ? reqOppDocCount : null,
    };
    setRunning(true); setRunScope(scope); setError(null); setResponse(null); setRestoreWarning(false);
    const reqMembers = reqMode === "manual" ? (override?.input.members ?? members) : undefined;
    const record = startRecord<BatteryInput>("matchup", {
      format: reqFmt,
      topK: reqTopK,
      mode: reqMode,
      opponentScope: reqOppScope,
      ...(reqMode === "text" ? { text: reqText } : { members: reqMembers }),
      ...(reqOppScope === "roster" && reqOppDocCount > 0 ? { opponents: reqOppDoc } : {}),
      ...(reqOppScope === "roster" && reqOppDocCount === 0 && reqOppText ? { opponentsText: reqOppText } : {}),
      ...(reqOppScope === "field_pool" && reqFieldPoolObj ? { fieldPool: reqFieldPoolObj } : {}),
      ...(reqOppScope === "field_pool" && !reqFieldPoolObj && reqFieldPoolText ? { fieldPoolText: reqFieldPoolText } : {}),
      ...(reqConds ? { conditions: reqConds } : {}),
    }, lang, snapshotOf(capabilities));
    showRecord(record.id);
    const promise = adapter.actualMatchup({
      format: reqFmt,
      topK: reqTopK,
      ...(reqMode === "text" ? { text: reqText } : { team: reqTeam }),
      ...(reqOppScope === "roster"
        ? (reqOppDocCount > 0 ? { opponents: opponentsRequest(reqOppDoc) } : { opponentsText: reqOppText })
        : reqOppScope === "field_pool"
          ? (reqFieldPoolObj ? { fieldPool: reqFieldPoolObj } : { fieldPoolText: reqFieldPoolText })
          : {}),
      ...(reqConds ? { conditions: reqConds } : {}),
      includeSelection: true,
    });
    const task: ActiveBatteryTask = { promise, scope };
    activeBatteryTask = task;
    try {
      const next = await promise;
      finishRecord(record.id, next);
      setResponse(next);
      const normalized = membersFromTeam(next.team);
      if (normalized.length) setMembers(normalized);
      if (next.opponents && readTeamMembers(next.opponents).length > 0) {
        setOpponentsDoc(next.opponents);
        setOpponentsText("");
      }
      refreshQuota();
      requestAnimationFrame(() => resultRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }));
    } catch (reason) {
      // A refused or failed battery leaves no record; its team is still in the editor.
      deleteRecord(record.id);
      setError(reason ?? new Error("failed"));
    } finally {
      if (activeBatteryTask === task) activeBatteryTask = null;
      setRunning(false);
    }
  };
  const run = () => { void runWith(); };

  return <>
    <RailHandle state={rail} label={t("calc.rail.title")} />
    <CalcRail state={rail} dex={species} tab="actual" api={railApi} />
    <div className="actual-workspace">
    {/* Both guides sit at the TOP of the tab, exactly where the two reference grids put theirs —
      * they describe how to read the whole tab, not just the results section, and having them
      * appear halfway down once a run finished made the three matchup views look unrelated. This
      * replaces the old "calculate with custom sets" disclosure line, which only restated the tab's
      * own name. */}
    <div className="matrix-guide" aria-live="polite">
      <span className="matrix-guide-mark" aria-hidden>↘</span>{t("actual.cellHint")}
    </div>
    <section className="panel actual-input-panel" {...drop}>
      <div className="actual-input-head">
        <div className="actual-input-title">
          <h3>{t("actual.inputTitle")}</h3>
          {mode === "manual" && <span className="actual-input-count num">{members.filter((member) => member.species).length}/{MAX_BUILDS}</span>}
        </div>
        <span className="actual-input-tools">
          <BatteryHistory records={records} shown={shownRecord?.id ?? null} onPick={(record) => {
            const past = batteryOf(record);
            if (!past) return;
            restoreHistoryRecord(record, past);
            requestAnimationFrame(() => resultRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }));
          }} />
          <TeamImport format={format} replaceCurrent={mode === "text" ? !!text.trim() : members.some(m => !!m.species)} onPick={(doc) => loadTeam(doc)} />
        </span>
        <SegmentedControl kind="tabs" idBase="actual-input" value={mode} onChange={setMode}
          ariaLabel={t("actual.inputMode")} className="seg" items={[
            { id: "manual", label: t("actual.manual") }, { id: "text", label: t("actual.text") },
          ]} />
      </div>
      {mode === "manual" && <div className="actual-members">
        {members.map((member, index) => <MemberEditor key={member.id} member={member} index={index} count={members.length}
          format={format}
          onChange={(next) => { setError(null); setMembers((rows) => rows.map((row) => row.id === member.id ? next : row)); }}
          onRemove={() => setMembers((rows) => rows.filter((row) => row.id !== member.id))} />)}
        {members.length < MAX_BUILDS && <button type="button" className="actual-add-member"
          onClick={() => setMembers((rows) => [...rows, newMember(undefined, rows.length)])}>
          <span>＋</span><b>{t("actual.addMember")}</b><small>{t("actual.addMemberHint")}</small></button>}
      </div>}
      {mode === "text" && <div className="actual-text-import"><label htmlFor="actual-text">{t(canTeamCode ? "actual.textLabel" : "actual.textLabelNoCode")}</label>
        <textarea id="actual-text" rows={12} maxLength={16000} value={text} onChange={(e) => { setText(e.target.value); setError(null); }}
          placeholder={t(canTeamCode ? "actual.textPlaceholder" : "actual.textPlaceholderNoCode")} />
        <p>{t("actual.textSupport")}</p>
        {textError && <p className="notice" role="alert">{t(textError === "too-many" ? "actual.textTooMany" : "actual.textInvalid")}
          {parsedText.status === "ready" && "unresolved" in parsedText.data && parsedText.data.unresolved?.join("、")}</p>}
        </div>}
    </section>
    <section className="panel actual-runbar">
      <div className="actual-setting">
        <div className="actual-setting-label">
          <b>{t("actual.scope")}</b>
          <small>{t("actual.scope.lead")}</small>
        </div>
        <div className="actual-setting-body">
          <SegmentedControl<OpponentScope> kind="radio" value={opponentScope} onChange={setOpponentScope}
            ariaLabel={t("actual.scope")} className="actual-scope-cards" buttonClassName="actual-scope-card"
            items={([
              ["top_k", "actual.scope.topK", "actual.scope.topKDesc"],
              ["roster", "actual.scope.roster", "actual.scope.rosterDesc"],
              ["field_pool", "actual.scope.fieldPool", "actual.scope.fieldPoolDesc"],
            ] as const).map(([id, title, desc]) => ({ id, label: <><b>{t(title)}</b><small>{t(desc)}</small></> }))} />
          <div className={`actual-scope-panel ${opponentScope}`}>
            {opponentScope === "top_k" ? (<>
              <div className="actual-scope-line">
                <span className="actual-scope-key">{t("actual.topK.count")}</span>
                <div className="actual-topk-presets">
                  {TOP_K_PRESETS.map((value) => <button type="button" key={value} aria-pressed={topK === value}
                    className={topK === value ? "on" : ""} onClick={() => setTopK(value)}>{value}</button>)}
                  <label><span>{t("actual.custom")}</span><input className="num" type="number" min={1} max={60} value={topK}
                    onChange={(e) => setTopK(Math.max(1, Math.min(60, Number(e.target.value) || 1)))} /></label>
                </div>
                <span className="actual-scope-key">{t("actual.topK.unit")}</span>
              </div>
              <p className="actual-scope-hint">{t("actual.topKHint")}</p>
            </>) : opponentScope === "field_pool" ? (<>
              <div className="actual-scope-line">
                <label className="actual-scope-key" htmlFor="actual-field-pool">{t("actual.fieldPool.select")}</label>
                <span className="actual-opponents-tools">
                  <select id="actual-field-pool" value={selectedBucketId} onChange={(e) => {
                    const val = e.target.value;
                    setSelectedBucketId(val);
                    if (val.startsWith("custom:")) {
                      const found = customBuckets.find((b) => b.id === val.slice("custom:".length));
                      if (found) { setFieldPoolText(found.text); setCustomBucketName(found.name); }
                    }
                  }}>
                    {builtinBuckets.map((b, idx) => (
                      <option key={`builtin:${idx}`} value={`builtin:${idx}`}>
                        {b.name} ({b.teams.length})
                      </option>
                    ))}
                    {customBuckets.map((b) => (
                      <option key={`custom:${b.id}`} value={`custom:${b.id}`}>
                        ★ {b.name}
                      </option>
                    ))}
                    <option value="text">{t("actual.fieldPool.customOpt")}</option>
                  </select>
                </span>
                {activeBuiltinBucket && (
                  <button type="button" className="ghost-btn" onClick={() => {
                    setFieldPoolText(serializeBucketToText(activeBuiltinBucket));
                    setCustomBucketName(`${activeBuiltinBucket.name} (Edit)`);
                    setSelectedBucketId("text");
                  }}>{t("actual.fieldPool.cloneEdit")}</button>
                )}
                {activeCustomBucket && (
                  <button type="button" className="linkish danger" onClick={() => {
                    deleteCustomBucket(activeCustomBucket.id);
                    setCustomBuckets(loadCustomBuckets(format));
                    setSelectedBucketId(builtinBuckets.length > 0 ? "builtin:0" : "text");
                  }}>{t("actual.fieldPool.deleteLocal")}</button>
                )}
              </div>
              {activeBuiltinBucket ? <BucketPreview bucket={activeBuiltinBucket} /> : (
                <div className="actual-pool-editor">
                  <textarea id="actual-field-pool-text" rows={6} maxLength={32000} value={fieldPoolText}
                    aria-label={t("actual.fieldPool.customOpt")}
                    onChange={(e) => {
                      setFieldPoolText(e.target.value);
                      if (selectedBucketId.startsWith("custom:")) setSelectedBucketId("text");
                    }}
                    placeholder={t("actual.fieldPool.textPlaceholder")} />
                  <p className="actual-scope-hint">{t("actual.fieldPool.textHint")}</p>
                  <div className="actual-opponents-tools">
                    <input type="text" value={customBucketName} onChange={(e) => setCustomBucketName(e.target.value)}
                      placeholder={t("actual.fieldPool.namePlaceholder")} maxLength={60} />
                    <button type="button" className="ghost-btn" disabled={!fieldPoolText.trim()} onClick={() => {
                      const saved = saveCustomBucket({ name: customBucketName || "Custom Bucket", format, text: fieldPoolText });
                      setCustomBuckets(loadCustomBuckets(format));
                      setSelectedBucketId(`custom:${saved.id}`);
                    }}>{t("actual.fieldPool.saveLocal")}</button>
                  </div>
                </div>
              )}
            </>) : (
              <div className="actual-roster">
                <div className="actual-roster-main">
                  {oppRosterMembers.length > 0 ? (
                    <div className="actual-opponents-loaded">
                      <TeamSprites species={oppRosterMembers.map((m) => m.species)} />
                      <span>{t("actual.opponentsLoaded").replace("{n}", String(oppRosterMembers.length))}</span>
                      <button type="button" className="linkish" onClick={() => {
                        // Lossless conversion to Showdown plain text so items/moves/SP survive editing (audit #15).
                        const fullText = formatTeamPlainText(opponentsDoc);
                        setOpponentsDoc(null);
                        setOpponentsText(fullText || oppRosterMembers.map((m) => m.species).join("\n"));
                      }}>{t("actual.opponentsClear")}</button>
                    </div>
                  ) : (<>
                    <label className="actual-scope-key" htmlFor="actual-opponents-text">{t("actual.roster.label")}</label>
                    <textarea id="actual-opponents-text" rows={5} maxLength={16000} value={opponentsText}
                      onChange={(e) => { setOpponentsText(e.target.value); setRestoreWarning(false); }}
                      placeholder={t("actual.opponentsPlaceholder")} />
                    <p className="actual-scope-hint">{t("actual.opponentsLabel")}</p>
                  </>)}
                  {restoreWarning && <p className="notice">{t("actual.opponentsRestoreMissing")}</p>}
                </div>
                <div className="actual-roster-side">
                  <span className="actual-scope-key">{t("actual.roster.importTitle")}</span>
                  <TeamImport format={format} replaceCurrent={oppRosterMembers.length > 0 || !!opponentsText.trim()}
                    onPick={(doc) => { setOpponentsDoc(doc); setOpponentsText(""); setRestoreWarning(false); }} />
                  <TeamImageImport format={format} replaceCurrent={oppRosterMembers.length > 0 || !!opponentsText.trim()}
                    onPick={(doc) => { setOpponentsDoc(doc); setOpponentsText(""); setRestoreWarning(false); }} />
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
      <div className="actual-setting">
        <div className="actual-setting-label">
          <b>{t("actual.cond.title")}</b>
          <small>{t("actual.cond.lead")}</small>
        </div>
        <div className="actual-setting-body">
          <div className="actual-conditions-row">
            <label>
              <span>{t("actual.cond.weather")}</span>
              <select value={conditions.weather ?? ""} onChange={(e) => setConditions((c) => ({
                ...c, weather: e.target.value || undefined,
              }))}>
                {WEATHER_OPTIONS.map((w) => <option key={w || "none"} value={w}>{w ? t(`actual.cond.weather.${w}`) : t("actual.cond.none")}</option>)}
              </select>
            </label>
            <label>
              <span>{t("actual.cond.terrain")}</span>
              <select value={conditions.terrain ?? ""} onChange={(e) => setConditions((c) => ({
                ...c, terrain: e.target.value || undefined,
              }))}>
                {TERRAIN_OPTIONS.map((tr) => <option key={tr || "none"} value={tr}>{tr ? t(`actual.cond.terrain.${tr}`) : t("actual.cond.none")}</option>)}
              </select>
            </label>
            <label className={`actual-cond-toggle${conditions.trick_room ? " on" : ""}`}>
              <input type="checkbox" checked={!!conditions.trick_room}
                onChange={(e) => setConditions((c) => ({ ...c, trick_room: e.target.checked || undefined }))} />
              <span>{t("actual.cond.trickRoom")}</span>
            </label>
          </div>
        </div>
      </div>
      <div className="actual-run-action"><span className="actual-budget muted num">
          {!adapter.quota
            ? t("actual.budget.local")
            : quota?.limit === 0
              ? t("actual.budget.unlimited")
              : estimatedUnits == null
                ? t("actual.budget.text").replace("{remaining}", quota
                    ? String(Math.max(0, quota.limit - quota.used)) : "—")
                : t("actual.budget.estimate")
                    .replace("{cost}", String(estimatedUnits))
                    .replace("{remaining}", quota
                      ? String(Math.max(0, quota.limit - quota.used)) : "—")}
        </span>
        <button type="button" className="primary-btn" disabled={running || hasIllegalSpread || !!textError || !hasOpponentInput || (mode === "text" ? !text.trim() || parsedText.status === "loading" : readTeamMembers(sourceTeam).length === 0)}
          onClick={run}>{running ? t("actual.running") : t("actual.run")}</button></div>
    </section>
    {running && <section className="panel actual-progress" aria-live="polite"><span className="actual-progress-orbit" aria-hidden />
      <div><h3>{t("actual.progressTitle")}</h3><p>{t("actual.progressScope")
        .replace("{own}", runScope?.sources != null ? t("actual.progress.own").replace("{n}", String(runScope.sources)) : t("actual.progress.ownText"))
        .replace("{targets}", runScope?.kind === "field_pool" ? t("actual.progress.fieldPool")
          : runScope?.kind === "roster"
            ? runScope.targets != null ? t("actual.progress.roster").replace("{n}", String(runScope.targets)) : t("actual.progress.rosterText")
            : t("actual.progress.topK").replace("{n}", String(runScope?.targets ?? topK)))}</p></div><Elapsed /></section>}
    {error != null && <div className="notice actual-error" role="alert">{errorText(error)}<button type="button" className="linkish" onClick={run}>{t("actual.retry")}</button></div>}
      <div ref={resultRef}>
        {response && shownRecord && (
          <BatteryFreshness record={shownRecord} onRerun={() => void runWith({ input: shownRecord.input, past: response })} />
        )}
        {response && <Suspense fallback={<div className="spinner">{t("state.loading")}</div>}>
          <ActualResult response={response} format={shownRecord?.input.format ?? response.result.format}
            sourceTeam={response.team}
            initialView={initialResultView} recordId={shownRecord?.id} snapshot={shownRecord?.snapshot}
            conditions={shownRecord ? recoverConditions(shownRecord, response) : cleanConditions} />
        </Suspense>}
      </div>
    </div>
  </>;
}
