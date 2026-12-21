/** Best-effort structured views over agent-authored gate artifacts — the DEFAULT view for
 * every known kind; raw JSON stays one toggle away, never the front door. The store
 * guarantees the VERBATIM payload, not a schema (design §6), so every renderer is a lenient
 * reader over `unknown`: shapes come from real M-4 sessions, any miss returns null and the
 * caller falls back to raw. Skill vocab tokens (gap fields, speed-control modes, audit
 * counters) map to trilingual labels via optionalUepKey — unknown tokens render verbatim
 * rather than breaking. Never Zod-validate these payloads. */
import type { ReactNode } from "react";
import type { TuneCardDto } from "@pokemon-champions/protocol";
import { TypeBadge } from "../../components/TypeBadge.tsx";
import { displayName, useLang } from "../../i18n.ts";
import { useUepT, optionalUepKey } from "./messages.ts";
import { TuneCard } from "../calc/TuneCard.tsx";
import { MonRow } from "../../components/team/MonChip.tsx";
import { readTeamMembers, type TeamMemberish } from "../../lib/team.ts";
import { useDexByName } from "../../hooks.ts";
import { useKindLabel } from "../../components/session/SessionActivity.tsx";

const obj = (v: unknown): Record<string, unknown> | null =>
  v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
const arr = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
const str = (v: unknown): string => (typeof v === "string" ? v : "");
const num = (v: unknown): number | null => (typeof v === "number" ? v : null);
const strs = (v: unknown): string[] => arr(v).map(str).filter(Boolean);

function Chip({ tone, children }: { tone?: "ok" | "warn" | "bad"; children: ReactNode }) {
  return <span className={`uep-chip${tone ? ` ${tone}` : ""}`}>{children}</span>;
}

// -- context (build-context: the user's intent, in their language) --------------------------
function ContextCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  const { lang } = useLang();
  const dex = useDexByName();
  const styleKey = optionalUepKey(`style.${str(d.style_lean)}`);
  const locked = strs(d.locked);
  const prefer = strs(d.prefer);
  const avoid = strs(d.avoid);
  const benchmarks = arr(d.benchmarks);
  return (
    <div className="uep-card">
      <div className="uep-card-row">
        {(d.format === "single" || d.format === "double") && (
          <Chip>{t("ctx.format")}: {t(d.format === "single" ? "format.single" : "format.double")}</Chip>
        )}
        {styleKey && <Chip>{t("ctx.styleLean")}: {t(styleKey)}</Chip>}
        {d.owned_only === true && <Chip>{t("ctx.ownedOnly")}</Chip>}
        {benchmarks.length > 0 && <Chip>{t("ctx.benchmarks")} ×{benchmarks.length}</Chip>}
      </div>
      {locked.length > 0 && (
        <div className="uep-card-row">
          <span className="muted">{t("ctx.locked")}:</span>
          <MonRow names={locked} dex={dex} lang={lang} />
        </div>
      )}
      {prefer.length > 0 && (
        <div className="uep-card-row">
          <span className="muted">{t("ctx.prefer")}:</span>
          <MonRow names={prefer} dex={dex} lang={lang} />
        </div>
      )}
      {avoid.length > 0 && (
        <div className="uep-card-row">
          <span className="muted">{t("ctx.avoid")}:</span>
          <MonRow names={avoid} dex={dex} lang={lang} />
        </div>
      )}
    </div>
  );
}

// -- audit (context-audit output) ----------------------------------------------------------
function AuditCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  const { lang } = useLang();
  const receipt = obj(d.audit_receipt);
  const gaps = arr(d.gaps).map(obj).filter(Boolean) as Record<string, unknown>[];
  const unresolved = arr(d.unresolved_names).map(obj).filter(Boolean) as Record<string, unknown>[];
  const blocking = receipt ? num(receipt.blocking) ?? 0 : 0;
  const conflicts = receipt ? num(receipt.conflicts) ?? 0 : 0;
  return (
    <div className="uep-card">
      <div className="uep-card-row">
        {blocking === 0 && conflicts === 0
          ? <Chip tone="ok">{t("audit.clean")}</Chip>
          : (
            <>
              {blocking > 0 && <Chip tone="bad">{t("audit.blockingChip")} {blocking}</Chip>}
              {conflicts > 0 && <Chip tone="warn">{t("audit.conflictChip")} {conflicts}</Chip>}
            </>
          )}
        {receipt && <span className="mono muted">{str(receipt.fingerprint).slice(0, 12)}</span>}
      </div>
      {unresolved.length > 0 && (
        <div className="uep-card-row">
          <span className="muted">{t("uep.audit.unresolved")}:</span>
          {unresolved.map((u, i) => <Chip key={i} tone="bad">{str(u.query)}</Chip>)}
        </div>
      )}
      {gaps.length > 0 && (
        <ul className="uep-card-list">
          {gaps.map((g, i) => {
            const level = str(g.level);
            const levelKey = optionalUepKey(`audit.level.${level}`);
            const field = str(g.field) || str(g.trigger);
            const fieldKey = optionalUepKey(`gapfield.${field}`);
            return (
              <li key={i} title={lang === "en" ? str(g.note) : undefined}>
                <Chip tone={level === "blocking" ? "bad" : level === "conflict" ? "warn" : undefined}>
                  {levelKey ? t(levelKey) : level}
                </Chip>
                {" "}{fieldKey ? t(fieldKey) : field}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

// -- frame (skeletons: the grounded lanes a build can take) ----------------------------------
function FrameCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  const { lang } = useLang();
  const dex = useDexByName();
  const skeletons = arr(d.skeletons).map(obj).filter(Boolean) as Record<string, unknown>[];
  if (skeletons.length === 0) return null;
  return (
    <div className="uep-card">
      {skeletons.map((s, i) => {
        const prev = obj(s.prevalence);
        const share = prev ? num(prev.share) : null;
        const count = prev ? num(prev.count) : null;
        const cores = (arr(s.core_candidates).map(obj).filter(Boolean) as Record<string, unknown>[])
          .map((c) => str(c.species)).filter(Boolean);
        // The Tier-1 GROUP KEY, which is format-specific (speed control in doubles, role
        // commitments in singles) — showing a singles frame's speed-control modes would name an axis
        // the partition did not use. Older frame outputs carry no group_signature: fall back to the
        // hard modes, minus `soft`, which co-occurs with everything and just adds noise.
        const modes = strs(obj(s.group_signature)?.key ?? null).length > 0
          ? strs(obj(s.group_signature)?.key ?? null)
          : Object.keys(obj(obj(s.structural_profile)?.speed_control_modes ?? null) ?? {})
            .filter((m) => m !== "soft");
        return (
          <div key={i} className="uep-frame-row">
            <div className="uep-card-row">
              <span className="mono muted">{str(s.frame_id).slice(0, 8)}</span>
              {modes.map((m) => {
                const k = optionalUepKey(`frame.mode.${m}`);
                return <Chip key={m}>{k ? t(k) : m}</Chip>;
              })}
              {count !== null && share !== null && (
                <span className="muted num">{count} {t("frame.teams")} · {(share * 100).toFixed(0)}%</span>
              )}
              <Chip tone={str(s.confidence) === "low" || s.thin === true ? "warn" : undefined}>
                {(() => { const k = optionalUepKey(`conf.${str(s.confidence)}`); return k ? t(k) : str(s.confidence); })()}
              </Chip>
            </div>
            {cores.length > 0 && (
              <div className="uep-card-row">
                <span className="muted">{t("frame.core")}:</span>
                <MonRow names={cores} dex={dex} lang={lang} />
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

// -- slate (slate-evaluate output: the candidate comparison) ---------------------------------
/** Flags collapse by kind: ONE "missing coverage" line and ONE "weak stack" line — a
 * per-flag prefix repeated five times read as noise, not information. */
function FlagLines({ flags }: { flags: Record<string, unknown>[] }) {
  const t = useUepT();
  const gaps = flags.filter((f) => str(f.kind) === "hard_gap").flatMap((f) => strs(f.types));
  const weaks = flags.filter((f) => str(f.kind) === "weakness_concentration");
  if (gaps.length === 0 && weaks.length === 0) return null;
  return (
    <div className="uep-card-row uep-flags">
      {gaps.length > 0 && (
        <span className="uep-flag">
          {t("slate.missingCoverage")} {gaps.map((tp) => <TypeBadge key={tp} type={tp} iconOnly />)}
        </span>
      )}
      {weaks.length > 0 && (
        <span className="uep-flag">
          {t("slate.weakStack")}
          {weaks.map((f, i) => (
            <span key={i} className="uep-flag-item">
              <TypeBadge type={str(f.type)} iconOnly />×{num(f.weak_count) ?? "?"}
            </span>
          ))}
        </span>
      )}
    </div>
  );
}

function SlateCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  const { lang } = useLang();
  const dex = useDexByName();
  const survivors = new Set(arr(d.survivors).map((x) => num(x)).filter((x) => x !== null));
  const candidates = arr(d.candidates).map(obj).filter(Boolean) as Record<string, unknown>[];
  if (candidates.length === 0) return null;
  const megaSlate = obj(d.mega_registration_slate);
  return (
    <div className="uep-card">
      {megaSlate?.status === "missing_modal_lane" && (
        <div className="uep-card-row">
          <Chip tone="warn">{t("mega.missingModal")}</Chip>
        </div>
      )}
      {candidates.map((c, i) => {
        const idx = num(c.index) ?? i;
        const legality = obj(c.legality);
        const issues = arr(legality?.messages).map(obj).filter(Boolean) as Record<string, unknown>[];
        const valid = legality?.status === "valid";
        const eliminated = obj(c.eliminated);
        const flags = arr(c.flags).map(obj).filter(Boolean) as Record<string, unknown>[];
        const mega = obj(c.mega_plan);
        const grades = obj(obj(obj(c.matchup_risk)?.check_coverage ?? null)?.grade_distribution ?? null);
        const species = (arr(obj(c.structural_profile)?.speed_lines ?? null)
          .map(obj).filter(Boolean) as Record<string, unknown>[]).map((l) => str(l.species));
        return (
          <div key={idx} className="uep-slate-cand">
            <div className="uep-card-row">
              <b>{t("uep.slate.candidate")} {idx}</b>
              <Chip tone={valid ? "ok" : "bad"}>{valid ? t("uep.slate.valid") : t("uep.slate.invalid")}</Chip>
              {survivors.has(idx)
                ? <Chip tone="ok">{t("uep.slate.survivor")}</Chip>
                : eliminated && <Chip tone="bad">{t("uep.slate.eliminated")}</Chip>}
              {mega && (() => {
                // 399fcf2: the frame-aware registration relation rides next to the raw count —
                // modal/common read neutral, minority warns, rare flags (labels, never a score).
                const rel = str(obj(c.mega_registration_assessment)?.relation ?? null);
                const relKey = optionalUepKey(`mega.rel.${rel}`);
                return (
                  <>
                    <Chip>{t("uep.slate.mega")} {num(mega.registered_mega_count) ?? "?"}</Chip>
                    {relKey && (
                      <Chip tone={rel === "rare" ? "bad" : rel === "minority" ? "warn" : undefined}>
                        {t(relKey)}
                      </Chip>
                    )}
                  </>
                );
              })()}
              {grades && (
                <Chip>{t("uep.slate.checks")} C2 {num(grades.C2) ?? 0} · C1 {num(grades.C1) ?? 0} · C0 {num(grades.C0) ?? 0}</Chip>
              )}
            </div>
            {species.length > 0 && <MonRow names={species} dex={dex} lang={lang} />}
            {(() => {
              const duty = obj(obj(c.selection)?.slot_duty ?? null);
              const dMembers = arr(duty?.members).map(obj).filter(Boolean) as Record<string, unknown>[];
              if (!duty || dMembers.length === 0) return null;
              return (
                <div className="uep-card-row">
                  <span className="muted">{t("slate.slotDuty")} ({num(duty.opponents_considered) ?? 0}/{num(duty.opponents_total) ?? 0}):</span>
                  {dMembers.map((dm, j) => {
                    const sp = str(dm.species);
                    const row = dex.get(sp);
                    const name = row ? displayName(row, lang) : sp;
                    const ess = num(dm.essential_count) ?? 0;
                    const elig = num(dm.eligible_count) ?? 0;
                    const un = dm.unassigned === true;
                    return (
                      <Chip key={`${j}-${sp}`} tone={ess > 0 ? "ok" : undefined}>
                        {name} {un ? t("slate.slotDutyNone") : `${t("slate.slotDutyEss")}${ess}/${t("slate.slotDutyElig")}${elig}`}
                      </Chip>
                    );
                  })}
                  <span className="muted small">{t("slate.slotDutyNote")}</span>
                </div>
              );
            })()}
            {flags.length > 0 && <FlagLines flags={flags} />}
            {!valid && legality && (
              <ul className="uep-card-list bad">
                {issues.length > 0
                  ? issues.map((issue, j) => {
                      const key = optionalUepKey(`validation.${str(issue.code)}`);
                      const params = obj(issue.params) ?? {};
                      const text = key ? t(key).replace(/\{([^}]+)\}/g,
                        (_, name: string) => String(params[name] ?? `{${name}}`))
                        : t("uep.slate.invalidDetail");
                      return <li key={j}>{text}</li>;
                    })
                  : lang === "en"
                    ? arr(legality.errors).map((e, j) => <li key={j}>{str(e)}</li>)
                    : <li>{t("uep.slate.invalidDetail")}</li>}
              </ul>
            )}
            {eliminated && (
              <ul className="uep-card-list bad">
                {lang === "en"
                  ? arr(eliminated.reasons).map((r, j) => <li key={j}>{str(r)}</li>)
                  : <li>{t("uep.slate.eliminatedDetail")}</li>}
              </ul>
            )}
          </div>
        );
      })}
    </div>
  );
}

// -- checkpoint ------------------------------------------------------------------------------
function CheckpointCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  const { lang } = useLang();
  const dex = useDexByName();
  if (typeof d.pause !== "boolean") return null;
  const frames = arr(d.candidate_frames).map(obj).filter(Boolean) as Record<string, unknown>[];
  const questions = arr(d.questions_to_ask).map(obj).filter(Boolean)
    .map((q) => str(obj((q as Record<string, unknown>).text)?.[lang] ?? "")).filter(Boolean);
  return (
    <div className="uep-card">
      <div className="uep-card-row">
        <Chip tone={d.pause ? "warn" : "ok"}>{d.pause ? t("uep.cp.pause") : t("uep.cp.noPause")}</Chip>
        {d.pause && <span className="muted">{t("uep.cp.reason")}</span>}
      </div>
      {questions.length > 0 && (
        <ul className="uep-card-list">
          {questions.map((q, i) => <li key={i}>{q}</li>)}
        </ul>
      )}
      {frames.map((f, i) => (
        <div key={i} className="uep-card-row">
          <span className="muted num">#{num(f.index) ?? i}</span>
          {f.survivor === true && <Chip tone="ok">{t("uep.slate.survivor")}</Chip>}
          <Chip tone={str(f.legality) === "valid" ? "ok" : "bad"}>
            {str(f.legality) === "valid" ? t("uep.slate.valid")
              : str(f.legality) === "invalid" ? t("uep.slate.invalid") : t("uep.slate.unknown")}
          </Chip>
          <MonRow names={strs(f.team_species)} dex={dex} lang={lang} />
        </div>
      ))}
    </div>
  );
}

// -- draft (the structured answer: recommended teams at a glance) -----------------------------
function DraftCard({ d }: { d: Record<string, unknown> }) {
  const { lang } = useLang();
  const dex = useDexByName();
  const recommended = arr(d.recommended).map(obj).filter(Boolean) as Record<string, unknown>[];
  if (recommended.length === 0) return null;
  return (
    <div className="uep-card">
      {recommended.map((r, i) => {
        // Full sets ride along: the chip hover can show item/moves/SP, not just the name.
        const members = readTeamMembers(r.team);
        const byName = new Map<string, TeamMemberish>(members.map((m) => [m.species, m]));
        return (
          <div key={i} className="uep-card-row">
            <span className="muted num">#{num(r.slate_index) ?? i}</span>
            <MonRow names={members.map((m) => m.species)} dex={dex} lang={lang} mons={byName} />
          </div>
        );
      })}
    </div>
  );
}

// -- answer-audit ----------------------------------------------------------------------------
function AnswerAuditCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  if (typeof d.pass !== "boolean") return null;
  const checked = obj(d.checked);
  const violations = arr(d.violations);
  return (
    <div className="uep-card">
      <div className="uep-card-row">
        <Chip tone={d.pass ? "ok" : "bad"}>{d.pass ? t("uep.aa.pass") : t("uep.aa.fail")}</Chip>
        {checked && Object.entries(checked).map(([k, v]) => {
          const key = optionalUepKey(`aa.checked.${k}`);
          return <span key={k} className="muted num">{key ? t(key) : k} {String(v)}</span>;
        })}
      </div>
      {violations.length > 0 && (
        <ul className="uep-card-list bad">
          <li>{t("uep.aa.problemCount").replace("{n}", String(violations.length))}</li>
        </ul>
      )}
    </div>
  );
}

// -- tune-request (panel-authored: the user's plain-language tune ask) -------------------------
function TuneRequestCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  const { lang } = useLang();
  const dex = useDexByName();
  const member = str(d.member);
  const benchCount = arr(d.form_benchmarks).length;
  return (
    <div className="uep-card">
      {str(d.note) && <div className="uep-tune-note">{str(d.note)}</div>}
      <div className="uep-card-row">
        {member && <MonRow names={[member]} dex={dex} lang={lang} />}
        {benchCount > 0 && <Chip>{t("ctx.benchmarks")} ×{benchCount}</Chip>}
      </div>
    </div>
  );
}

// -- tune-result (agent-authored: cliff cards OR 66-SP Pareto frontier summary) ---------------
function TuneFrontierArtifactCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  const { lang } = useLang();
  const dex = useDexByName();
  const member = obj(d.member);
  const baseline = obj(d.baseline);
  const objective = obj(d.objective);
  const conds = obj(d.conditions);
  const reps = arr(d.representatives).map(obj).filter(Boolean) as Record<string, unknown>[];
  const natures = arr(d.nature_branches).map(obj).filter(Boolean) as Record<string, unknown>[];
  if (!member || !baseline || reps.length === 0) return null;

  const koLabel = str(objective?.ko_tier).toUpperCase() || "OHKO";
  const fmtSpread = (sp: unknown) => {
    const rec = obj(sp);
    if (!rec) return "0 SP";
    const order = ["hp", "atk", "def", "spa", "spd", "spe"];
    const parts = order
      .map((k) => [k, num(rec[k])] as const)
      .filter(([, v]) => v !== null && v > 0)
      .map(([k, v]) => `${k.toUpperCase()} ${v}`);
    return parts.length ? parts.join(" / ") : "0 SP";
  };
  const fmtDelta = (n: number | null) => (n === null ? "" : n > 0 ? `+${n}` : `${n}`);
  const bSpecies = obj(baseline.species_summary);
  const poolSummary = obj(d.pool_summary);
  const skippedUncached = strs(poolSummary?.skipped_uncached_species);
  const skippedNames = skippedUncached.map((sp) => {
    const e = dex.get(sp);
    return e ? displayName(e, lang) : sp;
  }).join(lang === "en" ? ", " : "、");
  const coveredOpps = num(poolSummary?.evaluated_opponents)
    ?? ((num(poolSummary?.explicit_complete_count) ?? 0) + (num(poolSummary?.species_only_fallback_count) ?? 0));
  const requestedOpps = num(poolSummary?.requested_opponents)
    ?? num(poolSummary?.top_k)
    ?? (coveredOpps + skippedUncached.length);

  return (
    <div className="uep-card">
      <div className="uep-card-row">
        <Chip>{t("uep.frontier.title")}</Chip>
        {str(member.run_form || member.species) && (
          <MonRow names={[str(member.run_form || member.species)]} dex={dex} lang={lang} />
        )}
        {conds?.trick_room === true && <Chip tone="warn">{t("uep.frontier.tr")}</Chip>}
        {natures.length > 0 && <Chip>{t("uep.frontier.natures")} ×{natures.length}</Chip>}
      </div>
      {skippedUncached.length > 0 && (
        <div className="uep-card-row muted num">
          <Chip tone="warn">
            {t("uep.frontier.skippedUncached")
              .replace("{n}", String(skippedUncached.length))
              .replace("{names}", skippedNames)
              .replace("{covered}", String(coveredOpps))
              .replace("{requested}", String(requestedOpps))}
          </Chip>
        </div>
      )}
      <div className="uep-card-row muted num">
        <b>{t("uep.frontier.baseline")}:</b>
        <span>{str(baseline.nature)} ({fmtSpread(baseline.spread)}, {num(baseline.total_sp) ?? 0}/66 SP)</span>
        <span>
          · {t("uep.frontier.survive")} {num(baseline.survive_count) ?? 0}/{num(baseline.survive_total) ?? 0}
          · {koLabel} {num(baseline.ko_count) ?? 0}/{num(baseline.ko_total) ?? 0}
          · {t("uep.frontier.actFirst")} {num(baseline.outspeed_count) ?? 0}/{num(baseline.outspeed_total) ?? 0}
        </span>
        {bSpecies && (
          <span>
            ({t("uep.frontier.species")}: {num(bSpecies.survive_count) ?? 0}/{num(bSpecies.survive_total) ?? 0} ·{" "}
            {num(bSpecies.ko_count) ?? 0}/{num(bSpecies.ko_total) ?? 0} ·{" "}
            {num(bSpecies.outspeed_count) ?? 0}/{num(bSpecies.outspeed_total) ?? 0})
          </span>
        )}
      </div>
      {reps.map((rep, idx) => {
        const labels = strs(rep.labels);
        const deltas = obj(rep.deltas);
        const fl = obj(rep.flip_ledger);
        const flipTotal = fl
          ? (arr(fl.gained_survive).length + arr(fl.lost_survive).length
            + arr(fl.gained_ko).length + arr(fl.lost_ko).length
            + arr(fl.gained_first_action).length + arr(fl.lost_first_action).length
            + arr(fl.speed_ties).length)
          : 0;
        return (
          <div key={idx} className="uep-frame-row">
            <div className="uep-card-row num">
              {labels.map((lb) => <Chip key={lb}>{lb.replace(/_/g, " ")}</Chip>)}
              <span><b>{fmtSpread(rep.spread)}</b> ({num(rep.total_sp) ?? 0}/66 SP)</span>
              <span className="muted">
                {t("uep.frontier.survive")} {num(rep.survive_count) ?? 0}/{num(rep.survive_total) ?? 0} ({fmtDelta(num(deltas?.survive))})
                {" · "}{koLabel} {num(rep.ko_count) ?? 0}/{num(rep.ko_total) ?? 0} ({fmtDelta(num(deltas?.ko))})
                {" · "}{t("uep.frontier.actFirst")} {num(rep.outspeed_count) ?? 0}/{num(rep.outspeed_total) ?? 0} ({fmtDelta(num(deltas?.outspeed))})
              </span>
              {flipTotal > 0 && <Chip>{flipTotal} {t("uep.frontier.flips")}</Chip>}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function TuneResultCard({ d }: { d: Record<string, unknown> }) {
  if (d.kind === "tune_frontier") {
    return <TuneFrontierArtifactCard d={d} />;
  }
  const cards = arr(d.cards).filter((c) => obj(c)) as TuneCardDto[];
  if (cards.length === 0) return null;
  return (
    <div className="tune-cards">
      {cards.map((c, i) => <TuneCard key={i} card={c} />)}
    </div>
  );
}

// -- decision (panel-authored, render it nicely too) ------------------------------------------
function DecisionCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  if (d.gate !== "checkpoint" || !str(d.action)) return null;
  const label = d.action === "chooseCandidate" ? t("uep.checkpoint.choose")
    : d.action === "requestChanges" ? t("uep.checkpoint.changes")
    : t("uep.checkpoint.proceed");
  return (
    <div className="uep-card">
      <div className="uep-card-row">
        <Chip tone="ok">{label}{num(d.candidateIndex) !== null ? ` #${num(d.candidateIndex)}` : ""}</Chip>
        {str(d.note) && <span className="muted">{str(d.note)}</span>}
        <span className="mono muted num">{str(d.decidedAt)}</span>
      </div>
    </div>
  );
}

function DeliveryCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  const kindLabel = useKindLabel();
  const status = str(d.status) || "delivered";
  const statusKey = optionalUepKey(`uep.delivery.${status}`);
  const summary = str(d.summary);
  const targetKind = str(d.targetKind);
  const targetHash = str(d.targetHash);
  return (
    <div className="uep-card">
      <div className="uep-card-row">
        <Chip tone={status === "delivered" ? "ok" : "bad"}>{statusKey ? t(statusKey) : status}</Chip>
        {targetKind && <Chip>{kindLabel(targetKind)}{targetHash ? ` · ${targetHash.slice(0, 8)}` : ""}</Chip>}
        {typeof d.sourceRevision === "number" && (
          <span className="mono muted num">{t("uep.delivery.rev").replace("{n}", String(d.sourceRevision))}</span>
        )}
        {str(d.deliveredAt) && <span className="mono muted num">{str(d.deliveredAt)}</span>}
      </div>
      {summary && <p className="muted">{summary}</p>}
    </div>
  );
}

function ReviewCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  const { lang } = useLang();
  const dex = useDexByName();
  const status = str(d.status);
  const statusKey = optionalUepKey(`uep.review.${status}`);
  const legality = obj(d.legality);
  const legStatus = str(legality?.status);
  const team = obj(d.team);
  const species = arr(team?.pokemon).map((m) => str(obj(m)?.species)).filter(Boolean);
  const matchup = obj(d.matchup);
  const cc = obj(matchup?.check_coverage);
  const dist = obj(cc?.grade_distribution);
  const holes = arr(cc?.holes);
  return (
    <div className="uep-card">
      <div className="uep-card-row">
        {status && <Chip tone={status === "ready" ? "ok" : "warn"}>{statusKey ? t(statusKey) : status}</Chip>}
        {legStatus && (
          <Chip tone={legStatus === "valid" ? "ok" : "bad"}>
            {legStatus === "valid" ? t("uep.slate.valid") : legStatus === "invalid" ? t("uep.slate.invalid") : legStatus}
          </Chip>
        )}
        {dist && (
          <Chip>
            C2 {num(dist.C2) ?? 0} · C1 {num(dist.C1) ?? 0} · C0 {num(dist.C0) ?? 0}
          </Chip>
        )}
        {holes.length > 0 && <Chip tone="warn">{t("uep.review.holes").replace("{n}", String(holes.length))}</Chip>}
      </div>
      {species.length > 0 && <MonRow names={species} dex={dex} lang={lang} />}
    </div>
  );
}

function TrialDiffCard({ d }: { d: Record<string, unknown> }) {
  const t = useUepT();
  const { lang } = useLang();
  const dex = useDexByName();
  const mon = (name: string) => { const row = dex.get(name); return row ? displayName(row, lang) : name; };
  const changes = arr(d.changes).map((c) => obj(c)).filter((c): c is Record<string, unknown> => !!c);
  const comp = obj(d.comparison);
  const floors = arr(comp?.opponent_floors).map((f) => obj(f)).filter((f): f is Record<string, unknown> => !!f);
  const changed = floors.filter((f) => f.comparable === true && f.same_floor === false);
  return (
    <div className="uep-card">
      <div className="uep-card-row">
        <Chip tone="ok">{t("uep.trial.badge")}</Chip>
        {typeof comp?.comparable_opponents === "number" && (
          <Chip>{t("uep.trial.comparable").replace("{n}", String(comp.comparable_opponents))}</Chip>
        )}
        <Chip tone={changed.length > 0 ? "warn" : "ok"}>{t("uep.trial.floorDiff").replace("{n}", String(changed.length))}</Chip>
      </div>
      {changes.length > 0 && (
        <ul className="uep-list">
          {changes.map((c, idx) => (
            <li key={idx}>
              #{typeof c.slot === "number" ? c.slot + 1 : idx + 1}: {mon(str(obj(c.before)?.species))} → {mon(str(obj(c.after)?.species))}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

// Guard + component pairs: the guard is a PLAIN function (no hooks) so the caller knows
// up front whether a structured card exists and can fall back to raw JSON otherwise.
const RENDERERS: Record<string, {
  test: (d: Record<string, unknown>) => boolean;
  Component: (props: { d: Record<string, unknown> }) => ReactNode;
}> = {
  "context": {
    test: (d) => d.format === "single" || d.format === "double" || arr(d.locked).length > 0,
    Component: ContextCard,
  },
  "audit": { test: (d) => !!obj(d.audit_receipt) || arr(d.gaps).length > 0, Component: AuditCard },
  "frame": { test: (d) => arr(d.skeletons).some((s) => obj(s)), Component: FrameCard },
  "slate": { test: (d) => arr(d.candidates).some((c) => obj(c)), Component: SlateCard },
  "checkpoint": { test: (d) => typeof d.pause === "boolean", Component: CheckpointCard },
  "draft": { test: (d) => arr(d.recommended).some((r) => obj(r)), Component: DraftCard },
  "delivery": { test: (d) => d.status === "delivered" || d.status === "needs_changes", Component: DeliveryCard },
  "review": { test: (d) => d.kind === "review" && !!str(d.status), Component: ReviewCard },
  "trial": { test: (d) => d.kind === "try" && !!obj(d.comparison), Component: TrialDiffCard },
  "answer-audit": { test: (d) => typeof d.pass === "boolean", Component: AnswerAuditCard },
  "decision": { test: (d) => d.gate === "checkpoint" && !!str(d.action), Component: DecisionCard },
  "tune-request": { test: (d) => !!str(d.note), Component: TuneRequestCard },
  "tune-result": {
    test: (d) => arr(d.cards).some((c) => obj(c))
      || (d.kind === "tune_frontier" && arr(d.representatives).some((r) => obj(r))),
    Component: TuneResultCard,
  },
};

/** Structured summary for a known artifact kind, or null → caller shows raw JSON. */
export function renderArtifactCard(kind: string, payloadText: string): ReactNode | null {
  const entry = RENDERERS[kind];
  if (!entry) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(payloadText);
  } catch {
    return null;
  }
  const d = obj(parsed);
  if (!d || !entry.test(d)) return null;
  const { Component } = entry;
  return <Component d={d} />;
}
