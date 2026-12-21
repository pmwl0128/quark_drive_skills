/** One UEP session — a STATUS view, not a ledger view (design §6). The page answers three
 * things at a glance: where the flow is (banner + gate stepper), what came out (the final
 * team as a party strip, candidates as cards), and what the user must do (the decision
 * card, top-most while a checkpoint waits). The append-only artifact timeline stays intact
 * but folded away as the full record. Artifacts render verbatim-first: structured cards are
 * lenient readers, raw JSON is always reachable. Live updates ride the SSE feed; the one
 * panel-authored artifact (`decision`) goes through the store's optimistic lock. */
import {
  CheckpointDecisionDtoSchema,
  type CheckpointDecisionDto, type LedgerEntryDto, type SessionWithLedgerDto,
} from "@pokemon-champions/protocol";
import { IconArrowLeft } from "@tabler/icons-react";
import { lazy, Suspense, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useAsync } from "../../hooks.ts";
import { useLang } from "../../i18n.ts";
import { useUepT, optionalUepKey } from "./messages.ts";
import { useProseRenderer } from "../../lib/prose.tsx";
import { stashCalcTeams, stashMatchupFill, stashTuneFill, teamToCalcMembers }
  from "../../lib/team.ts";
import { HttpError, type SessionApi } from "../../runtime/adapter.ts";
import { useRuntime } from "../../runtime/context.tsx";
import { renderArtifactCard } from "./artifacts.tsx";
import { KindBadge, localTime, orderSessionKinds, prettyPayload, shortHash } from "./kinds.tsx";
import { SessionState, sessionState } from "../../components/session/SessionState.tsx";
import { SessionHandoff } from "../../components/session/SessionHandoff.tsx";
import { SessionActivity } from "../../components/session/SessionActivity.tsx";
import { LiveBadge } from "../../components/session/LiveBadge.tsx";
import { useSessionChanges } from "../../components/session/live.ts";
import { SessionChips } from "./SessionsPage.tsx";
import { IntakeForm } from "./IntakeForm.tsx";
import { SessionActions } from "./SessionActions.tsx";
import { SessionLive, waitingNow } from "../../components/session/SessionLive.tsx";
import { sessionTeamId, sessionTitle } from "../../components/session/title.ts";
import { ReviseSourceTeam } from "./ReviseSourceTeam.tsx";

// The report and its stylesheet load only for a session that holds a diagnosis.
const SessionDiagnosis = lazy(() => import("./SessionDiagnosis.tsx"));
import "../../styles.local.css";
import { TeamCard, type ExtraExport } from "../../components/team/TeamCard.tsx";
import { buildSessionSheet, renderBringSheetMarkdown } from "../../lib/bringSheet.ts";
import { saveMarkdown } from "../../lib/download.ts";
import { AdaptiveSelect } from "../../components/AdaptiveSelect.tsx";
import { useTransferT } from "../../lib/library/transferMessages.ts";
import { useLibrarySource } from "../../lib/library/workspace.tsx";
import { toTeamDoc } from "../../lib/teamDoc.ts";
import { useSharedT } from "../../components/messages.ts";

/** Payload view: a structured card when the kind renderer recognizes the shape (real gate
 * artifacts), with a raw-JSON toggle; raw only when it doesn't. */
function ArtifactBody({ sessions, hash, kind }: {
  sessions: SessionApi; hash: string; kind?: string;
}) {
  const t = useUepT();
  const [showRaw, setShowRaw] = useState(false);
  const state = useAsync(() => sessions.artifact(hash), [hash]);
  if (state.status === "loading") return <div className="spinner">{t("state.loading")}</div>;
  if (state.status === "error") {
    return <div className="notice">{t("state.errorDetail")}</div>;
  }
  const card = renderArtifactCard(kind ?? state.data.kind, state.data.text);
  return (
    <>
      {card}
      {card && (
        <button className="linkish" onClick={() => setShowRaw(!showRaw)}>
          {showRaw ? t("uep.card") : t("uep.raw")}
        </button>
      )}
      {(!card || showRaw) && <pre className="artifact-pre mono">{prettyPayload(state.data.text)}</pre>}
    </>
  );
}

function ArtifactRow({ sessions, entry }: { sessions: SessionApi; entry: LedgerEntryDto }) {
  const t = useUepT();
  const [open, setOpen] = useState(false);
  return (
    <div className="artifact-row">
      <div className="artifact-row-head">
        <span className="mono muted num">#{entry.sequence}</span>
        <KindBadge kind={entry.kind} />
        <span className="muted num">{localTime(entry.createdAt)}</span>
        <span className="mono muted artifact-hash" title={entry.artifactHash}>
          {shortHash(entry.artifactHash)}
        </span>
        <button className="linkish" onClick={() => setOpen(!open)}>
          {open ? t("uep.hidePayload") : t("uep.viewPayload")}
        </button>
      </div>
      {open && <ArtifactBody sessions={sessions} hash={entry.artifactHash} kind={entry.kind} />}
    </div>
  );
}

const asObj = (v: unknown): Record<string, unknown> | null =>
  v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;

/** The session artifacts the status view itself reads (parsed leniently, null on any miss). */
interface GateReads {
  draft: Record<string, unknown> | null;
  delivery: Record<string, unknown> | null;
  intake: Record<string, unknown> | null;
  target: Record<string, unknown> | null;
}

function useGateReads(sessions: SessionApi, session: SessionWithLedgerDto | null): GateReads {
  const heads = session?.heads ?? {};
  const keys = [heads["draft"], heads["delivery"], heads["intake"], heads["review"], heads["trial"], heads["diagnose"]];
  const state = useAsync(async () => {
    const fetch1 = (h: string | undefined) =>
      h ? sessions.artifact(h).then((a) => asObj(JSON.parse(a.text))).catch(() => null)
        : Promise.resolve(null);
    const [draft, delivery, intake] = await Promise.all([fetch1(heads["draft"]), fetch1(heads["delivery"]), fetch1(heads["intake"])]);
    let target: Record<string, unknown> | null = null;
    const tk = typeof delivery?.targetKind === "string" ? delivery.targetKind : "";
    const th = typeof delivery?.targetHash === "string" ? delivery.targetHash : "";
    if (tk && tk !== "draft" && th && heads[tk] === th) {
      target = await fetch1(th);
    }
    return { draft: draft ?? null, delivery: delivery ?? null, intake: intake ?? null, target };
  }, keys);
  return state.status === "ready" ? state.data
    : { draft: null, delivery: null, intake: null, target: null };
}

// -- decision card (panel-authored write-back) ----------------------------------------------

/** A decision belongs to the checkpoint AND revision the reader actually saw. Do not mount a
 * writable form until that snapshot is loaded; a head/revision change also clears local choices. */
function CheckpointDecision({ sessions, session, onCommitted }: {
  sessions: SessionApi; session: SessionWithLedgerDto; onCommitted: () => void;
}) {
  const t = useUepT();
  const [retry, setRetry] = useState(0);
  const hash = session.heads["checkpoint"];
  const state = useAsync(async () => {
    if (!hash) throw new Error("missing checkpoint");
    const checkpoint = asObj(JSON.parse((await sessions.artifact(hash)).text));
    if (!checkpoint) throw new Error("checkpoint must be an object");
    return checkpoint;
  }, [sessions, session.id, session.revision, hash, retry]);
  if (state.status !== "ready") return (
    <section className="panel uep-checkpoint" aria-busy={state.status === "loading"}>
      <h2>{t("uep.checkpoint.title")}</h2>
      {state.status === "loading" ? <div className="spinner">{t("state.loading")}</div> : (
        <div className="notice" role="alert">
          <p>{t("state.errorDetail")}</p>
          <button className="linkish" onClick={() => setRetry(n => n + 1)}>{t("uep.checkpoint.retry")}</button>
        </div>
      )}
    </section>
  );
  return <DecisionForm key={`${session.id}:${hash}:${session.revision}`} sessions={sessions}
    session={session} checkpoint={state.data} onCommitted={onCommitted} waiting={waitingNow(session)} />;
}

function DecisionForm({ sessions, session, checkpoint, onCommitted, waiting }: {
  sessions: SessionApi;
  session: SessionWithLedgerDto;
  checkpoint: Record<string, unknown>;
  onCommitted: () => void;
  /** An assistant is blocked in `pcui session wait`: it continues as soon as this is submitted. */
  waiting: boolean;
}) {
  const t = useUepT();
  const { lang } = useLang();
  // The agent's ACTUAL questions from the checkpoint artifact (trilingual) — the decision
  // buttons answer these, so they must be visible, live, in the viewer's language.
  const questions = (Array.isArray(checkpoint?.questions_to_ask) ? checkpoint.questions_to_ask : [])
    .flatMap((q) => {
      const o = asObj(q);
      const texts = o ? asObj(o.text) : null;
      const s = texts ? String(texts[lang] ?? texts.en ?? "") : "";
      return s ? [s] : [];
    });
  const [action, setAction] =
    useState<CheckpointDecisionDto["action"]>("chooseCandidate");
  // The slate's SURVIVING candidate indices, from the checkpoint's candidate_frames — the pick
  // must be one of these. Free-typing 0 when survivors are [1,2] would steer the agent onto an
  // eliminated candidate. Fall back to a free input only when the checkpoint carries no frames.
  const survivorOpts = (Array.isArray(checkpoint?.candidate_frames) ? checkpoint.candidate_frames : [])
    .map(asObj)
    .filter((f): f is Record<string, unknown> => !!f && f.survivor === true && typeof f.index === "number")
    .map((f) => f.index as number);
  const [candidateIndex, setCandidateIndex] = useState(() => survivorOpts[0] ?? 0);
  const [note, setNote] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  const submit = async () => {
    if (submitting) return;
    setSubmitting(true);
    setError("");
    try {
      const decision: CheckpointDecisionDto = CheckpointDecisionDtoSchema.parse({
        gate: "checkpoint",
        action,
        ...(action === "chooseCandidate" ? { candidateIndex } : {}),
        ...(note.trim() ? { note: note.trim() } : {}),
        decidedAt: new Date().toISOString(),
      });
      await sessions.putArtifact(
        session.id, "decision", JSON.stringify(decision), session.revision);
      onCommitted();
    } catch (e) {
      // 409: another writer moved the session; reload so the user decides on fresh state.
      console.error("Decision submission failed:", e);
      setError(e instanceof HttpError && e.status === 409 ? t("uep.conflict") : t("uep.submitError"));
      if (e instanceof HttpError && e.status === 409) onCommitted();
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="panel uep-checkpoint">
      <h2>{t("uep.checkpoint.title")}</h2>
      <p className="muted">{t("uep.checkpoint.hint")}</p>
      {waiting ? <p><SessionLive session={session} /></p> : null}
      {questions.length > 0 && (
        <ul className="uep-questions">
          {questions.map((q, i) => <li key={i}>{q}</li>)}
        </ul>
      )}
      <div className="decision-actions seg">
        <button className={action === "chooseCandidate" ? "on" : ""}
                onClick={() => setAction("chooseCandidate")}>
          {t("uep.checkpoint.choose")}
        </button>
        <button className={action === "requestChanges" ? "on" : ""}
                onClick={() => setAction("requestChanges")}>
          {t("uep.checkpoint.changes")}
        </button>
        <button className={action === "proceed" ? "on" : ""}
                onClick={() => setAction("proceed")}>
          {t("uep.checkpoint.proceed")}
        </button>
      </div>
      {action === "chooseCandidate" && (
        <label className="decision-field">
          {t("uep.checkpoint.candidate")}
          {survivorOpts.length > 0 ? (
            <AdaptiveSelect value={candidateIndex} onValueChange={(value) => setCandidateIndex(Number(value))}>
              {survivorOpts.map((idx) => <option key={idx} value={idx}>#{idx}</option>)}
            </AdaptiveSelect>
          ) : (
            <input type="number" min={0} value={candidateIndex}
                   onChange={(e) => setCandidateIndex(Math.max(0, Number(e.target.value) || 0))} />
          )}
        </label>
      )}
      <textarea rows={2} value={note} placeholder={t("uep.checkpoint.notePh")}
                onChange={(e) => setNote(e.target.value)} />
      <div className="decision-submit-row">
        {/* requestChanges without a note tells the agent nothing — force the note. */}
        <button className="primary-btn" onClick={submit}
                disabled={submitting || (action === "requestChanges" && !note.trim())}>
          {t("uep.checkpoint.submit")}
        </button>
        {action === "requestChanges" && !note.trim() && (
          <span className="muted decision-hint">{t("uep.checkpoint.noteRequired")}</span>
        )}
      </div>
      {error && <div className="notice">{error}</div>}
    </div>
  );
}

// -- final result (draft.recommended → party strips + honest disclosures) --------------------

function ResultSection({ draft, intent, sessionId, provisional, teamRef, artifact, artifactHash }: {
  draft: Record<string, unknown>; intent?: string; sessionId?: string;
  /** The library team the session started from, which a result can update. */
  teamRef?: string | null;
  /** true when this draft is NOT covered by a current explicit delivery — show it as a
   * work-in-progress draft, never as the certified final team. */
  provisional?: boolean;
  /** Full underlying session artifact (review / trial / diagnose / draft) for watermark & facts. */
  artifact?: Record<string, unknown> | null;
  /** Content hash of the exact displayed artifact so Bring Sheet printing binds to it. */
  artifactHash?: string;
}) {
  const t = useUepT();
  const { lang } = useLang();
  const sharedT = useSharedT();
  const { can } = useRuntime();
  const navigate = useNavigate();
  const loc = useProseRenderer();
  const recommended = Array.isArray(draft.recommended) ? draft.recommended : [];
  // Hand the team to the calc bulk-tune page, where it becomes our roster (format included).
  const sendToTune = (team: unknown) => {
    stashTuneFill({ team, label: intent, sessionId });
    navigate("/calc?tab=tune");
  };
  const sendToMatchup = (team: unknown) => {
    const format = (team as { format?: string })?.format === "double" ? "double" : "single";
    stashMatchupFill({ source: "session", label: intent || t("actual.source.session"), format, team });
    navigate("/matchup?mode=actual");
  };
  const sendToCalc = (team: unknown) => {
    const format = (team as { format?: string })?.format === "double" ? "double" : "single";
    stashCalcTeams({ format, attackers: teamToCalcMembers(team), defenders: [] });
    navigate("/calc?tab=damage");
  };
  const tradeoffs = recommended.flatMap((r) => {
    const o = asObj(r);
    return o && Array.isArray(o.tradeoffs) ? o.tradeoffs.filter((x): x is string => typeof x === "string") : [];
  });
  const assumptions = Array.isArray(draft.assumptions) ? draft.assumptions : [];
  const confidenceNotes = Array.isArray(draft.confidence_notes)
    ? draft.confidence_notes.filter((x): x is string => typeof x === "string") : [];
  const tuning = asObj(draft.tuning_summary);
  if (recommended.length === 0) return null;
  return (
    <div className={`panel uep-result${provisional ? " provisional" : ""}`}>
      <h2>{provisional ? t("uep.result.draftTitle") : t("uep.result.title")}</h2>
      {provisional && <p className="notice uep-provisional-note">{t("uep.result.provisionalHint")}</p>}
      {recommended.map((r, i) => {
        const o = asObj(r);
        if (!o) return null;
        const candTradeoffs = Array.isArray(o.tradeoffs)
          ? o.tradeoffs.filter((x): x is string => typeof x === "string")
          : [];
        const megaDev = asObj(o.mega_registration_deviation);
        const megaRat = asObj(o.mega_registration_rationale);
        return (
          <div key={i} className="uep-team-block">
            <TeamCard team={o.team} keepOrigin="session" extraExports={(() => {
              const fmt = (o.team as { format?: string })?.format === "double" ? "double" : "single";
              const items: ExtraExport[] = [{
                label: sharedT("sheet.download"),
                hint: sharedT("sheet.downloadHint"),
                run: () => {
                  const sheet = buildSessionSheet(sessionId ?? "session", o.team, {
                    aiNotes: candTradeoffs,
                    artifact,
                    artifactHash,
                    candidateIndex: i,
                    delivered: !provisional,
                  });
                  saveMarkdown(renderBringSheetMarkdown(sheet, lang), `bring-sheet_session_${fmt}_${sheet.inputDigest.slice(0, 8)}.md`);
                },
              }];
              if (sessionId) {
                const qp = new URLSearchParams();
                if (artifactHash) qp.set("artifact", artifactHash);
                qp.set("candidate", String(i));
                items.push({
                  label: sharedT("sheet.print"),
                  hint: sharedT("sheet.printHint"),
                  run: () => navigate(`/sheet/session/${sessionId}?${qp.toString()}`),
                });
              }
              return items;
            })()} />
            <KeepSessionTeam team={o.team} index={i} count={recommended.length} />
            {(megaDev || megaRat) && (
              <div className="uep-result-block muted">
                {megaDev && (
                  <p className="uep-disclosure">
                    <b>{t("uep.result.megaDeviation")}:</b> {loc(String(megaDev.reason ?? ""))}
                    {megaDev.opportunity_cost ? <> — {loc(String(megaDev.opportunity_cost))}</> : null}
                  </p>
                )}
                {megaRat && (
                  <p className="uep-disclosure">
                    <b>{t("uep.result.megaRationale")}:</b> {loc(String(megaRat.primary ?? ""))}
                    {megaRat.opportunity_cost ? <> — {loc(String(megaRat.opportunity_cost))}</> : null}
                  </p>
                )}
              </div>
            )}
            <div className="uep-team-actions">
              <button className="second-btn" title={t("team.sendCalcHint")}
                onClick={() => sendToCalc(o.team)}>
                {t("team.sendCalc")} →
              </button>
              {can("team.tune") && <button className="second-btn" onClick={() => sendToTune(o.team)}>
                {t("uep.tune.open")} →
              </button>}
              {can("team.matchup") && <button className="second-btn" onClick={() => sendToMatchup(o.team)}>
                {t("actual.sendMatchup")} →
              </button>}
              {teamRef ? <ReviseSourceTeam teamId={teamRef} team={o.team} provisional={!!provisional} /> : null}
            </div>
          </div>
        );
      })}
      {tradeoffs.length > 0 && (
        <div className="uep-result-block">
          <h3>{t("uep.result.tradeoffs")}</h3>
          <ul>{tradeoffs.map((x, i) => <li key={i}>{loc(x)}</li>)}</ul>
        </div>
      )}
      {confidenceNotes.length > 0 && (
        <div className="uep-result-block muted">
          <h3>{t("uep.result.confidence")}</h3>
          <ul>{confidenceNotes.map((x, i) => <li key={i}>{loc(x)}</li>)}</ul>
        </div>
      )}
      {(assumptions.length > 0 || tuning) && (
        <div className="uep-result-block muted">
          <h3>{t("uep.result.assumptions")}</h3>
          <ul>
            {assumptions.map((a, i) => {
              const o = asObj(a);
              if (!o) return <li key={i}>{String(a)}</li>;
              const gap = String(o.gap ?? "");
              const gapKey = optionalUepKey(`gapfield.${gap}`);
              return <li key={i}>{gapKey ? t(gapKey) : gap}{o.note ? <> — {loc(String(o.note))}</> : null}</li>;
            })}
            {tuning && typeof tuning.status === "string" && (() => {
              const sKey = optionalUepKey(`tune.status.${tuning.status}`);
              return (
                <li>{t("uep.result.tuning")}: {sKey ? t(sKey) : tuning.status}
                  {typeof tuning.reason === "string" && tuning.reason ? ` — ${tuning.reason}` : ""}</li>
              );
            })()}
          </ul>
        </div>
      )}
    </div>
  );
}

// -- page -----------------------------------------------------------------------------------

/** Resolve whether the session's certified final team comes from `draft` or another delivered
 * artifact (`review` / `trial` / `diagnose`), so an older draft is never shown as the final team
 * when explicit delivery targets a newer artifact (R0 audit #04). */
export function resolveSessionDeliveryDisplay(
  stage: string,
  heads: Record<string, string>,
  delivery: Record<string, unknown> | null,
  target: Record<string, unknown> | null,
): { draftCertified: boolean; deliveredTargetTeam: Record<string, unknown> | null } {
  const deliveryHash = heads["delivery"];
  const targetKind = typeof delivery?.targetKind === "string" ? delivery.targetKind : null;
  const targetHash = typeof delivery?.targetHash === "string" ? delivery.targetHash : null;
  const draftCertified = Boolean(
    stage === "done" && (
      !deliveryHash
      || (targetKind === "draft" && targetHash === heads["draft"])
    ),
  );
  let deliveredTargetTeam: Record<string, unknown> | null = null;
  if (stage === "done" && target && targetKind && targetKind !== "draft") {
    if (targetKind === "review" || targetKind === "diagnose") {
      deliveredTargetTeam = asObj(target.team);
    } else if (targetKind === "trial") {
      deliveredTargetTeam = asObj(asObj(target.after)?.team) ?? asObj(target.team);
    }
  }
  return { draftCertified, deliveredTargetTeam };
}

export function SessionPage() {
  const { id = "" } = useParams();
  const { adapter } = useRuntime();
  const t = useUepT();
  const sessions = adapter.sessions;
  const [refresh, setRefresh] = useState(0);
  const bump = () => setRefresh((n) => n + 1);

  const state = useAsync(
    () => (sessions ? sessions.get(id) : Promise.reject(new Error("no session api"))),
    [sessions, id, refresh]);
  // Keep the last good session rendered through SSE-triggered refreshes — every agent
  // artifact fires one, and flashing the whole page to a spinner per event reads as broken.
  // Router reuses this component across /sessions/A -> /sessions/B (same :id route, no key),
  // so `last` must be scoped to the CURRENT id: never show — or write a decision to — the
  // previous session while the new one loads.
  const [last, setLast] = useState<SessionWithLedgerDto | null>(null);
  useEffect(() => {
    if (state.status === "ready") setLast(state.data);
  }, [state]);
  const session = state.status === "ready" ? state.data
    : last && last.id === id ? last : null;
  const reads = useGateReads(sessions!, session);

  // An append to this session, its live activity, its title or archive state, or a reconnect that
  // may have missed any of them, means: read it again.
  useSessionChanges((change) => {
    if (change.type === "resync" || (change.type === "artifact" ? change.event.sessionId === id : change.sessionId === id)) bump();
  });

  if (!sessions) return <div className="notice">{t("uep.unavailable")}</div>;
  if (state.status === "error") {
    return <div className="notice">{state.httpStatus === 404
      ? t("uep.notFound")
      : t("state.errorDetail")}</div>;
  }
  if (!session) return <div className="spinner">{t("state.loading")}</div>;

  const stage = sessionState(session);
  const kinds = orderSessionKinds(session.heads);
  const slateHash = session.heads["slate"];
  const reviewHash = session.heads["review"];
  const trialHash = session.heads["trial"];
  const deliveryHash = session.heads["delivery"];
  const { draftCertified: deliveryBoundToDraft, deliveredTargetTeam } =
    resolveSessionDeliveryDisplay(stage, session.heads, reads.delivery, reads.target);

  return (
    <main className="session-page stage-tokens">
      <section className={`session-hero state-${stage}`}>
        <div className="session-hero-top">
          <Link className="session-back" to="/sessions"><IconArrowLeft size={16} aria-hidden />{t("uep.back")}</Link>
          <div className="session-hero-tools">
            <SessionActions sessions={sessions} session={session} onChanged={bump} />
            <LiveBadge />
          </div>
        </div>
        <h1 className="session-title">{sessionTitle(session)}</h1>
        <div className="session-hero-meta">
          <SessionState session={session} />
          {session.archived ? <span className="session-chip">{t("uep.archived")}</span> : null}
          <SessionChips session={session} />
          <SessionActivity session={session} />
          <SessionLive session={session} />
        </div>
        {kinds.length > 0 && (
          <ol className="gate-track" aria-label={t("uep.stages")}>
            {kinds.map((k) => (
              <li key={k} className={`on${session.lastKind === k ? " last" : ""}`}>
                <i aria-hidden /><KindBadge kind={k} />
              </li>
            ))}
          </ol>
        )}
        <p className="session-ids mono">
          {t("uep.sessionId").replace("{id}", session.id)} · {t("uep.revision")} {session.revision} · {localTime(session.createdAt)}
        </p>
      </section>

      <SessionHandoff key={session.id} session={session} />

      {stage === "questions" && (
        <IntakeForm key={session.heads["intake"]} sessions={sessions} session={session}
          intake={reads.intake} onCommitted={bump} />
      )}

      {stage === "awaiting" && (
        <CheckpointDecision sessions={sessions} session={session} onCommitted={bump} />
      )}

      {session.heads["diagnose"] && (
        <Suspense fallback={<div className="spinner">{t("state.loading")}</div>}>
          <SessionDiagnosis sessions={sessions} sessionId={session.id} artifactHash={session.heads["diagnose"]} />
        </Suspense>
      )}

      {deliveryHash && stage === "done" && (
        <div className="panel">
          <ArtifactBody sessions={sessions} hash={deliveryHash} kind="delivery" />
        </div>
      )}

      {deliveredTargetTeam && (
        <ResultSection draft={{ recommended: [{ team: deliveredTargetTeam }] }}
          sessionId={session.id} provisional={false}
          artifact={reads.target}
          artifactHash={typeof reads.delivery?.targetHash === "string" ? reads.delivery.targetHash : undefined}
          teamRef={sessionTeamId(session)}
          intent={typeof session.meta.intent === "string" ? session.meta.intent : undefined} />
      )}

      {reads.draft && (
        <ResultSection draft={reads.draft} sessionId={session.id} provisional={!deliveryBoundToDraft}
          artifact={reads.draft}
          artifactHash={session.heads["draft"]}
          teamRef={sessionTeamId(session)}
          intent={typeof session.meta.intent === "string" ? session.meta.intent : undefined} />
      )}

      {reviewHash && (
        <div className="panel">
          <ArtifactBody sessions={sessions} hash={reviewHash} kind="review" />
        </div>
      )}

      {trialHash && (
        <div className="panel">
          <ArtifactBody sessions={sessions} hash={trialHash} kind="trial" />
        </div>
      )}

      {slateHash && (
        <div className="panel">
          <h2>{t("uep.slate.title")}</h2>
          <div className="uep-slate-wrap">
            <ArtifactBody sessions={sessions} hash={slateHash} kind="slate" />
          </div>
        </div>
      )}

      <details className="uep-details">
        <summary>{t("uep.detail.toggle")}</summary>
        <div className="panel">
          {session.ledger.length === 0
            ? <p className="muted uep-timeline-empty">{t("uep.timelineEmpty")}</p>
            : session.ledger.map((e) => (
                <ArtifactRow key={e.sequence} sessions={sessions} entry={e} />
              ))}
        </div>
      </details>
    </main>
  );
}

/** A recommended team can be kept in the library (design §2.4); with several, each is numbered. */
function KeepSessionTeam({ team, index, count }: { team: unknown; index: number; count: number }) {
  const bt = useTransferT();
  const label = count > 1 ? `${bt("transfer.session.save")} ${index + 1}` : bt("transfer.session.save");
  useLibrarySource({ id: `session-keep-${index}`, origin: "session", kind: "team", label, read: () => toTeamDoc(team) });
  return null;
}
