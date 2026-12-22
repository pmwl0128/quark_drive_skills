/** Lazy non-nav printable Pre-Match Bring Sheet route (`/sheet/:kind/:recordId`, P3b).
 *
 * Reads the persisted run record (or local Console session artifact) WITHOUT calling any model or
 * mutating the source record, binds strictly to the record's own 5-tuple watermark snapshot, and
 * offers print / PDF, Markdown download, copy, and a hand-authored user-notes box.
 */
import "./bringSheet.css";
import { useEffect, useMemo, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  ActualMatchupResponseDtoSchema, BuilderJobDtoSchema, BuilderResultDtoSchema,
  DiagnoseReportDtoSchema, type FormatId,
} from "@pokemon-champions/protocol";
import { useLang } from "../i18n.ts";
import { optionalSharedKey, useSharedT } from "../components/messages.ts";
import { useMatchupT } from "./matchup/messages.ts";
import { useEntityLabels } from "../lib/entityLabels.ts";
import { selectionFiltersFromParams, summarizeSelectionFilters, type SelectionWitnessKind } from "../lib/selectionFilters.ts";
import { sessionState } from "../components/session/SessionState.tsx";
import {
  buildBuilderSheet, buildDiagnoseSheet, buildMatchupSheet, buildSessionSheet, canonicalJson,
  renderBringSheetMarkdown, type BringSheetDoc, type BringSheetKind,
} from "../lib/bringSheet.ts";
import { copyText, saveMarkdown } from "../lib/download.ts";
import {
  freshness, readResult, useAssistRecords, type AssistKind, type AssistRecord,
} from "../lib/runRecords.ts";
import { useRuntime } from "../runtime/context.tsx";

function isAssistKind(kind: string | undefined): kind is AssistKind {
  return kind === "matchup" || kind === "diagnose" || kind === "build";
}

function asObj(v: unknown): Record<string, unknown> | null {
  return v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

function parseJsonObj(text: string): Record<string, unknown> | null {
  try {
    return asObj(JSON.parse(text));
  } catch {
    return null;
  }
}

interface LoadedSessionSheet {
  status: "idle" | "loading" | "ready" | "error";
  reason?: string;
  team?: unknown;
  aiNotes?: string[];
  sessionId?: string;
  artifact?: Record<string, unknown> | null;
  artifactHash?: string;
  candidateIndex?: number;
  delivered?: boolean;
  superseded?: boolean;
}

export function BringSheetPage() {
  const { kind, recordId = "" } = useParams<{ kind: string; recordId: string }>();
  const [params] = useSearchParams();
  const candidateLabel = params.get("candidate") ?? undefined;
  const artifactHashParam = params.get("artifact") ?? undefined;
  const navigate = useNavigate();
  const { adapter, capabilities } = useRuntime();
  const { lang } = useLang();
  const labels = useEntityLabels();
  const sharedT = useSharedT();
  const matchupT = useMatchupT();

  const assistKind: AssistKind = isAssistKind(kind) ? kind : "matchup";
  const { records, ready } = useAssistRecords(assistKind);
  const [sessionStateVal, setSessionStateVal] = useState<LoadedSessionSheet>({
    status: kind === "session" ? "loading" : "idle",
  });
  const [userNotes, setUserNotes] = useState("");
  const [copyStatus, setCopyStatus] = useState<"idle" | "copied" | "failed">("idle");
  const [printError, setPrintError] = useState(false);

  useEffect(() => {
    if (kind !== "session") return;
    if (!adapter.sessions || !recordId) {
      setSessionStateVal({ status: "error" });
      return;
    }
    let live = true;
    const sessions = adapter.sessions;
    setSessionStateVal({ status: "loading" });
    (async () => {
      try {
        const s = await sessions.get(recordId);
        const stage = sessionState(s);
        let delObj: Record<string, unknown> | null = null;
        if (s.heads["delivery"]) {
          delObj = parseJsonObj((await sessions.artifact(s.heads["delivery"])).text);
        }
        const delTargetHash = typeof delObj?.targetHash === "string" ? delObj.targetHash : null;
        const delTargetKind = typeof delObj?.targetKind === "string" ? delObj.targetKind : null;
        const isCurrentDelivery = (hash: string) => (
          stage === "done" && (
            (delTargetHash !== null && hash === delTargetHash)
            || (!s.heads["delivery"] && hash === s.heads["draft"])
            || (delTargetKind === "draft" && delTargetHash === s.heads["draft"] && hash === s.heads["draft"])
          )
        );

        let chosenHash: string | undefined = artifactHashParam;
        if (!chosenHash) {
          // Only read delivery target when the session is currently `done` (never a stale earlier-rev delivery).
          if (stage === "done" && delTargetHash) {
            chosenHash = delTargetHash;
          } else if (s.heads["draft"]) {
            chosenHash = s.heads["draft"];
          } else if (s.heads["review"]) {
            chosenHash = s.heads["review"];
          } else if (s.heads["trial"]) {
            chosenHash = s.heads["trial"];
          }
        }
        if (!chosenHash) {
          if (live) setSessionStateVal({ status: "error", reason: "no_artifact" });
          return;
        }
        // Verify requested artifact actually belongs to this session's ledger when explicitly specified.
        const inLedger = s.ledger.some((entry) => entry.artifactHash === chosenHash);
        if (artifactHashParam && !inLedger) {
          if (live) setSessionStateVal({ status: "error", reason: "artifact_not_in_session" });
          return;
        }
        const artResp = await sessions.artifact(chosenHash);
        const artObj = parseJsonObj(artResp.text);
        if (!artObj) {
          if (live) setSessionStateVal({ status: "error", reason: "unparseable_artifact" });
          return;
        }

        let team: unknown = null;
        let aiNotes: string[] = [];
        let candIndex: number | undefined;
        if (Array.isArray(artObj.recommended)) {
          const idx = candidateLabel !== undefined ? Number(candidateLabel) : 0;
          if (!Number.isInteger(idx) || idx < 0 || idx >= artObj.recommended.length) {
            if (live) setSessionStateVal({ status: "error", reason: "invalid_candidate" });
            return;
          }
          candIndex = idx;
          const rec = asObj(artObj.recommended[idx]);
          team = rec?.team ?? null;
          if (Array.isArray(rec?.tradeoffs)) {
            aiNotes = rec.tradeoffs.filter((x): x is string => typeof x === "string");
          }
        } else {
          if (candidateLabel !== undefined && candidateLabel !== "0") {
            if (live) setSessionStateVal({ status: "error", reason: "invalid_candidate" });
            return;
          }
          team = artObj.team ?? asObj(artObj.after)?.team ?? null;
        }

        const delivered = isCurrentDelivery(chosenHash);
        const isCurrentHead = Object.values(s.heads).includes(chosenHash) || chosenHash === delTargetHash;
        if (live) {
          setSessionStateVal(team ? {
            status: "ready",
            team,
            aiNotes,
            sessionId: s.id,
            artifact: artObj,
            artifactHash: chosenHash,
            candidateIndex: candIndex,
            delivered,
            superseded: !delivered && !isCurrentHead,
          } : { status: "error", reason: "missing_team" });
        }
      } catch {
        if (live) setSessionStateVal({ status: "error" });
      }
    })();
    return () => { live = false; };
  }, [kind, recordId, adapter, artifactHashParam, candidateLabel]);

  const t = (zh: string, en: string, ja: string) => (lang === "zh" ? zh : lang === "ja" ? ja : en);
  const monLabel = labels.mon;
  /** The field conditions a battery ran under, in words; the exact canonical value stays in the tooltip. */
  const conditionsText = (conds: Record<string, unknown>): string => {
    const weather = (["Sun", "Rain", "Sand", "Snow"] as const).find((w) => w === conds.weather);
    const terrain = (["Electric", "Grassy", "Psychic", "Misty"] as const).find((w) => w === conds.terrain);
    const parts = [
      weather ? matchupT(`actual.cond.weather.${weather}`) : typeof conds.weather === "string" ? conds.weather : "",
      terrain ? matchupT(`actual.cond.terrain.${terrain}`) : typeof conds.terrain === "string" ? conds.terrain : "",
      conds.trick_room === true ? matchupT("actual.cond.trickRoom") : "",
    ].filter(Boolean);
    return parts.length ? parts.join(" · ") : canonicalJson(conds);
  };
  const listSep = lang === "en" ? ", " : "、";
  const colon = lang === "en" ? ": " : "：";
  /** `code: cause` from the damage facts, in the reader's language when the code is known. */
  const caveatText = (label: string) => {
    if (lang === "en") return label;
    const at = label.indexOf(": ");
    const key = optionalSharedKey(`calc.caveat.${at > 0 ? label.slice(0, at) : label}`);
    return key ? sharedT(key) : sharedT("calc.caveat.generic");
  };
  const sideText = (side: "offense" | "incoming") => (side === "offense"
    ? t("我方出招", "Our attack", "こちらの攻撃") : t("对手来袭", "Incoming", "相手の攻撃"));
  /** Witness codes are `kind` or `kind:A,B` (selectionFilters.witnessCode). */
  const witnessText = (code: string) => {
    const at = code.indexOf(":");
    const kind = (at > 0 ? code.slice(0, at) : code) as SelectionWitnessKind;
    const label = matchupT(`actual.sel.witness.${kind}` as never);
    const names = at > 0 ? code.slice(at + 1).split(",").filter(Boolean) : [];
    return names.length ? `${label}${colon}${names.map(monLabel).join(listSep)}` : label;
  };
  const filterText = (af: Record<string, unknown>) => [
    af.require_no_c0 ? matchupT("actual.sel.noC0") : null,
    Array.isArray(af.must_cover) && af.must_cover.length
      ? `${matchupT("actual.sel.mustCover")}${colon}${af.must_cover.map(String).map(monLabel).join(listSep)}` : null,
    Array.isArray(af.require_member) && af.require_member.length
      ? `${matchupT("actual.sel.requireMember")}${colon}${af.require_member.map(String).map(monLabel).join(listSep)}` : null,
    typeof af.active_mega === "string" && af.active_mega
      ? `${matchupT("actual.sel.activeMega")}${colon}${af.active_mega === "none" ? matchupT("actual.sel.megaNone") : monLabel(af.active_mega)}` : null,
  ].filter(Boolean).join(" · ");

  const validKind: BringSheetKind | null = (
    kind === "matchup" || kind === "diagnose" || kind === "build" || kind === "session"
  ) ? kind : null;

  const assistRecord: AssistRecord | undefined = useMemo(
    () => (isAssistKind(kind) ? records.find((r) => r.id === recordId) : undefined),
    [kind, records, recordId],
  );

  const doc: BringSheetDoc | null = useMemo(() => {
    if (!validKind) return null;
    if (validKind === "session") {
      if (sessionStateVal.status !== "ready" || !sessionStateVal.team || !sessionStateVal.sessionId) return null;
      return buildSessionSheet(sessionStateVal.sessionId, sessionStateVal.team, {
        aiNotes: sessionStateVal.aiNotes,
        userNotes,
        artifact: sessionStateVal.artifact,
        artifactHash: sessionStateVal.artifactHash,
        candidateIndex: sessionStateVal.candidateIndex,
        delivered: sessionStateVal.delivered,
      });
    }
    if (!assistRecord) return null;
    if (validKind === "matchup") {
      const parsed = readResult(assistRecord, ActualMatchupResponseDtoSchema);
      if (!parsed) return null;
      const input = asObj(assistRecord.input);
      // The print route re-reads the filters the matchup page put in the URL and evaluates them with
      // the page's own function, so the sheet lists exactly the lineups the reader was looking at.
      const activeFilters = parsed.selection
        ? summarizeSelectionFilters(parsed.selection.combos, selectionFiltersFromParams(params)) : undefined;
      return buildMatchupSheet(parsed, assistRecord.snapshot, {
        userNotes,
        conditions: asObj(input?.conditions) ?? undefined,
        activeFilters,
      });
    }
    if (validKind === "diagnose") {
      const parsed = readResult(assistRecord, DiagnoseReportDtoSchema);
      if (!parsed) return null;
      return buildDiagnoseSheet(parsed, assistRecord.snapshot, { userNotes });
    }
    // Builder records store BuilderJobDto (`{ status: "done", result: BuilderResultDto }`); unwrap strictly (audit #04).
    const job = readResult(assistRecord, BuilderJobDtoSchema);
    const buildResult = job
      ? (job.status === "done" && job.result ? job.result : null)
      : readResult(assistRecord, BuilderResultDtoSchema);
    if (!buildResult) return null;
    const input = asObj(assistRecord.input);
    const fmt: FormatId | undefined = input?.format === "double" ? "double" : input?.format === "single" ? "single" : undefined;
    return buildBuilderSheet(buildResult, assistRecord.snapshot, { format: fmt, candidateLabel, userNotes });
  }, [validKind, sessionStateVal, assistRecord, candidateLabel, userNotes, params]);

  const fresh = useMemo(() => {
    if (!assistRecord || !doc) return null;
    return freshness(assistRecord, capabilities, [doc.format]);
  }, [assistRecord, doc, capabilities]);

  const loading = (validKind === "session" && sessionStateVal.status === "loading")
    || (isAssistKind(kind) && !ready);

  if (!validKind) {
    return (
      <section className="sheet-page">
        <div className="panel">
          <h1>{t("赛前单类型无效", "Invalid Bring Sheet type", "無効な Bring Sheet 種別")}</h1>
          <button type="button" className="second-btn" onClick={() => navigate(-1)}>{t("返回", "Back", "戻る")}</button>
        </div>
      </section>
    );
  }

  if (loading) {
    return <div className="spinner">{t("正在读取记录…", "Loading record…", "記録を読み込み中…")}</div>;
  }

  if (!doc) {
    return (
      <section className="sheet-page">
        <div className="panel">
          <h1>{t("未找到对应的运行记录或候选", "Record or candidate not found", "対象の記録・候補が見つかりません")}</h1>
          <p className="muted">
            {t(
              "该记录或指定的候选/工件不存在、尚未完成、来自其他浏览器设备，或旧版结果格式已不再兼容。请返回对应页面重新生成。",
              "This record or requested candidate/artifact is missing, incomplete, belongs to another browser, or uses an unreadable legacy payload. Return to the source page to regenerate.",
              "対象の記録や候補・アーティファクトが存在しないか未完了、または別ブラウザのデータです。元のページから再度開いてください。",
            )}
          </p>
          <button type="button" className="second-btn" onClick={() => navigate(-1)}>{t("返回", "Back", "戻る")}</button>
        </div>
      </section>
    );
  }

  const md = renderBringSheetMarkdown(doc, lang);
  const fileName = `bring-sheet_${doc.kind}_${doc.format}_${doc.inputDigest.slice(0, 8)}.md`;
  const triggerPrint = () => {
    setPrintError(false);
    try {
      // The desktop shell prints through its own window action; a browser tab prints itself.
      (adapter.desktop?.window?.print ?? (() => window.print()))();
    } catch {
      setPrintError(true);
    }
  };
  const triggerCopy = async () => {
    const ok = await copyText(md);
    setCopyStatus(ok ? "copied" : "failed");
    window.setTimeout(() => setCopyStatus("idle"), 1800);
  };

  // The watermark keeps the exact values (the Markdown export and the tooltips carry them in full);
  // on screen they read as dates and short fingerprints.
  const formatLabel = (f: string) => (f === "double" ? t("双打", "Doubles", "ダブル") : f === "single" ? t("单打", "Singles", "シングル") : f);
  const shortHash = (v: unknown) => { const text = String(v); return text.length > 12 ? `${text.slice(0, 12)}…` : text; };
  const asOfKeyLabel = (k: string) => (k === "dex_built_at" ? t("图鉴", "dex", "図鑑")
    : k === "meta_updated_at" ? t("环境", "meta", "環境") : k);
  const asOf = doc.watermark.asOf;
  const asOfDisplay = asOf && typeof asOf === "object"
    ? Object.entries(asOf).map(([k, v]) => `${asOfKeyLabel(k)} ${String(v).slice(0, 10)}`).join(" · ")
    : (asOf ?? "—");
  const fpObj = doc.watermark.sourceFingerprints;
  const fingerprintText = (fp: Record<string, unknown>): string => {
    const entry = (o: Record<string, unknown>) => {
      const team = o.teamLibrary ?? o.team_library;
      return [o.meta != null ? `${t("环境", "meta", "環境")} ${shortHash(o.meta)}` : null,
        team != null ? `${t("队伍库", "teams", "構築")} ${shortHash(team)}` : null].filter(Boolean).join(" · ");
    };
    if ("meta" in fp || "teamLibrary" in fp || "team_library" in fp) return entry(fp);
    return Object.entries(fp).map(([k, v]) => {
      const o = asObj(v);
      return o ? `${formatLabel(k)}${colon}${entry(o)}` : `${k} ${shortHash(v)}`;
    }).join(lang === "en" ? "; " : "；");
  };
  const hasRoles = Boolean(doc.roleSignals && Object.keys(doc.roleSignals).length > 0);

  return (
    <section className="sheet-page">
      <div className="sheet-toolbar">
        <button type="button" className="ghost-btn" onClick={() => navigate(-1)}>
          ← {t("返回", "Back", "戻る")}
        </button>
        <div className="sheet-toolbar-actions">
          <button type="button" className="primary-btn" onClick={triggerPrint}>
            {t("打印 / 另存 PDF", "Print / Save PDF", "印刷 / PDF保存")}
          </button>
          <button type="button" className="second-btn" onClick={() => saveMarkdown(md, fileName)}>
            {t("下载 Markdown (.md)", "Download Markdown (.md)", "Markdown (.md) ダウンロード")}
          </button>
          <button type="button" className="second-btn" onClick={() => void triggerCopy()}>
            {copyStatus === "copied"
              ? t("已复制", "Copied", "コピー済み")
              : copyStatus === "failed"
                ? t("复制失败", "Copy failed", "コピー失敗")
                : t("复制 Markdown", "Copy Markdown", "Markdown コピー")}
          </button>
        </div>
      </div>

      {printError && (
        <p className="notice" role="alert">
          {t("当前浏览器无法唤起打印对话框，请改用上方「下载 Markdown (.md)」保存离线赛前单。",
             "Browser print dialog is unavailable. Use Download Markdown (.md) above for an offline sheet.",
             "印刷ダイアログを開けません。上の「Markdown (.md) ダウンロード」をご利用ください。")}
        </p>
      )}
      {doc.sessionMeta && !doc.sessionMeta.delivered && (
        <p className="notice" role="status">
          {sessionStateVal.superseded
            ? t("历史工件提示：当前展示的是该会话较早版本的只读工件，已被后续版本取代。",
                "Historical artifact: showing an earlier read-only revision superseded by newer session work.",
                "過去バージョンのアーティファクトです。後続の作業で置き換えられています。")
            : t("草稿状态：该工件尚未经过当前会话版本的显式最终交付。",
                "Draft artifact: not yet explicitly certified as delivered on the current session revision.",
                "下書き状態：現在のセッション版では最終納品されていません。")}
        </p>
      )}
      {doc.watermark.incompleteIdentity && (
        <p className="notice" role="status">
          <strong>{t("身份不完整", "Incomplete Identity", "識別情報不完全")}</strong> —{" "}
          {t(
            `缺少 ${doc.watermark.missingFields.join(", ")}。旧记录保持只读且未回填当前值，不可称原样复算。`,
            `Missing ${doc.watermark.missingFields.join(", ")}. Legacy values are preserved read-only (never backfilled) and cannot claim exact recomputation.`,
            `${doc.watermark.missingFields.join(", ")} が欠損しています。現在値で補完していないため同一再計算とは見なせません。`,
          )}
        </p>
      )}
      {fresh && (fresh.ruleChanged || fresh.dataChanged || fresh.engineChanged) && (
        <p className="notice" role="status">
          {t(
            "快照已过期：生成此单后环境数据、规则或计算引擎已更新。旧赛前单保持只读，如需按最新环境结果请回到对应页面重算。",
            "Snapshot changed: metagame data, rules, or calc engine has updated since this run. This sheet stays read-only; re-run on the source page for current results.",
            "スナップショットが古くなっています（データ・ルール・計算エンジン更新）。最新結果が必要な場合は元のページで再計算してください。",
          )}
        </p>
      )}

      <article className="sheet-doc">
        <h1>
          {t("赛前 Bring Sheet", "Pre-Match Bring Sheet", "試合前 Bring Sheet")} · {formatLabel(doc.format)}
          {" "}({t(`选出 ${doc.pickSize}`, `Pick ${doc.pickSize}`, `${doc.pickSize}体選出`)})
        </h1>

        <h2>{t("可复算五元组水印", "Reproducibility Watermark (5-Tuple)", "再現性ウォーターマーク（5要素）")}</h2>
        <div className="sheet-wm-grid">
          <div><b>{t("赛季", "Season", "シーズン")}</b> <span className="mono">{doc.watermark.season ?? "—"}</span></div>
          <div><b>{t("规则", "Rule", "ルール")}</b> <span className="mono">{doc.watermark.rule ?? "—"}</span></div>
          <div><b>{t("数据日期", "Data as of", "データ時点")}</b> <span className="mono" title={asOf && typeof asOf === "object" ? canonicalJson(asOf) : undefined}>{asOfDisplay}</span></div>
          <div><b>{t("计算引擎", "Calc engine", "計算エンジン")}</b> <span className="mono">{doc.watermark.calcEngineDigest ?? "—"}</span></div>
          {doc.watermark.digestScope.startsWith("browser-capabilities") && (
            <div className="muted small sheet-wm-note">
              {t(
                "水印来源：记录发起时浏览器 capabilities 快照（缺原环境或原输入时按当前条件重算，不作原样复算承诺）。",
                "Watermark source: browser capabilities snapshot captured when the run started (re-run under current conditions if original inputs/environment differ).",
                "ウォーターマーク出典：実行開始時のブラウザ capabilities スナップショット（元環境がない場合は現在条件で再計算）。",
              )}
            </div>
          )}
          <div>
            <b>{t("数据来源", "Sources", "データ出典")}</b>{" "}
            <span className="mono" title={fpObj ? canonicalJson(fpObj) : undefined}>
              {fpObj ? fingerprintText(fpObj as Record<string, unknown>) : "—"}
            </span>
          </div>
          <div>
            <b>{t("输入摘要", "Input digest", "入力ダイジェスト")}</b> <span className="mono">{doc.inputDigest}</span>
            {" · "}<span className="mono">{doc.operatorVersion}</span>
          </div>
          {doc.conditions && Object.keys(doc.conditions).length > 0 && (
            <div><b>{t("场况", "Conditions", "場の状態")}</b> <span title={canonicalJson(doc.conditions)}>{conditionsText(doc.conditions)}</span></div>
          )}
          {doc.sessionMeta?.artifactHash && (
            <div><b>{t("会话工件", "Artifact", "アーティファクト")}</b> <span className="mono">{doc.sessionMeta.artifactHash.slice(0, 12)}</span></div>
          )}
        </div>

        <h2>{t("登记队伍与 SP 配置", "Registered Roster & SP Spreads", "登録パーティと SP 配分")}</h2>
        <table className="data-table">
          <thead>
            <tr>
              <th>#</th>
              <th>{t("宝可梦", "Pokémon", "ポケモン")}</th>
              <th>{t("道具", "Item", "持ち物")}</th>
              <th>{t("特性", "Ability", "特性")}</th>
              <th>{t("性格", "Nature", "性格")}</th>
              <th>SP</th>
              <th>{t("招式", "Moves", "わざ")}</th>
            </tr>
          </thead>
          <tbody>
            {doc.members.map((m, i) => (
              <tr key={`${i}-${m.species}`}>
                <td className="num">{i + 1}</td>
                <td><strong>{monLabel(m.species)}</strong></td>
                <td>{m.item ? labels.item(m.item) : "—"}</td>
                <td>{m.ability ? labels.ability(m.ability) : "—"}</td>
                <td>{m.nature ? labels.nature(m.nature) : "—"}</td>
                <td className="num">
                  {Object.entries(m.spread ?? {}).filter(([, v]) => v > 0).map(([k, v]) => `${k.toUpperCase()} ${v}`).join(" / ") || "—"}
                </td>
                <td>{(m.moves ?? []).map(labels.move).join(listSep) || "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>

        {doc.speedOrder.length > 0 && (
          <>
            <h2>{t("队内速度线", "Team Speed Lines", "チーム素早さライン")}</h2>
            <p className="num">
              {t("常规：", "Normal: ", "通常：")}
              {doc.speedOrder.map((s) => `${monLabel(s.species)} ${s.speed ?? "?"}`).join(" > ")}
            </p>
            {doc.speedOrderTr.length > 0 && (
              <p className="num muted">
                {t("戏法空间：", "Trick Room: ", "トリル：")}
                {doc.speedOrderTr.map((s) => `${monLabel(s.species)} ${s.speed ?? "?"}`).join(" > ")}
              </p>
            )}
          </>
        )}

        <h2>{t("确定 OHKO 暴露与伤害边界", "Guaranteed OHKO Exposure & KO Caveats", "確定一発露出とダメージ注記")}</h2>
        {!doc.ohkoComputed && doc.ohkoExposures.length === 0 && doc.koCaveats.length === 0 ? (
          <p className="muted">
            {t("当前工件未包含逐格伤害明细，无法判定 OHKO 暴露与伤害边界（非零风险）。",
               "Per-cell damage details are absent from this artifact; OHKO exposure and caveats are uncomputed (not zero risk).",
               "セル別のダメージ詳細が含まれていないため、確定一発露出と注記は未算出です。")}
          </p>
        ) : (
          <>
            {doc.ohkoExposures.length > 0 ? (
              <>
                <p className="muted num">
                  {t(`共 ${doc.ohkoExposures.length} 条确定 OHKO 路线（需结合下方伤害边界判读）`,
                     `${doc.ohkoExposures.length} guaranteed OHKO route(s) (read with the KO caveats below)`,
                     `確定一発ルート ${doc.ohkoExposures.length} 件（下の注記と併せて確認）`)}
                </p>
                <ul>
                  {doc.ohkoExposures.map((row, idx) => (
                    <li key={idx}>
                      <strong>{row.variant ? labels.variant(row.variant) : monLabel(row.opponent)}</strong>
                      {" · "}{labels.move(row.move)} → <strong>{monLabel(row.member)}</strong>
                      {row.koCaveats?.length ? <span className="muted"> [{row.koCaveats.map(caveatText).join(listSep)}]</span> : null}
                    </li>
                  ))}
                </ul>
              </>
            ) : (
              <p className="muted">
                {t("当前电池未发现对手确定 OHKO 路线（已计算，结果为 0）。",
                   "No guaranteed incoming OHKO routes in this battery (computed: 0).",
                   "相手の確定一発ルートは検出されませんでした（算出結果 0）。")}
              </p>
            )}
            {doc.koCaveats.length > 0 && (
              <div>
                <p className="muted"><b>{t("伤害边界", "KO caveats", "ダメージ注記")} ({doc.koCaveats.length})</b></p>
                <ul>
                  {doc.koCaveats.map((c, idx) => (
                    <li key={idx} className="muted">
                      [{sideText(c.side)}] <strong>{c.variant ? labels.variant(c.variant) : monLabel(c.opponent)}</strong>
                      {c.move ? ` · ${labels.move(c.move)}` : ""} ↔ <strong>{monLabel(c.member)}</strong>{colon}{caveatText(c.caveat)}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </>
        )}

        {(doc.checkSummary || doc.slotDuty) && (
          <>
            <h2>{t("静态 CHECK 覆盖与成员承担（非选出率）", "Static CHECK Coverage & Member Duty (Not Bring Rate)", "静的 CHECK カバーと担当（選出率ではない）")}</h2>
            {doc.checkSummary && (
              <p className="num">
                C2 {doc.checkSummary.c2} · C1 {doc.checkSummary.c1} · C0 {doc.checkSummary.c0}
                {doc.checkSummary.holes.length > 0 && (
                  <> — {t("缺口：", "Holes: ", "穴：")}{doc.checkSummary.holes.map((h) => `${monLabel(h.opponent)}(${h.floor})`).join(", ")}</>
                )}
              </p>
            )}
            {doc.slotDuty && doc.slotDuty.members.length > 0 && (
              <>
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>{t("成员", "Member", "メンバー")}</th>
                      {hasRoles && <th>{t("队伍职能", "Team Roles", "役割")}</th>}
                      <th>{t("静态 CHECK 承担", "Static CHECK Duty", "静的 CHECK 担当")} ({doc.slotDuty.opponentsConsidered}/{doc.slotDuty.opponentsTotal})</th>
                    </tr>
                  </thead>
                  <tbody>
                    {doc.slotDuty.members.map((dm) => (
                      <tr key={`${dm.slot}-${dm.species}`}>
                        <td><strong>{monLabel(dm.species)}</strong></td>
                        {hasRoles && <td className="muted">{(doc.roleSignals?.[dm.species] ?? []).join(", ") || "—"}</td>}
                        <td>
                          {dm.unassigned
                            ? t("静态 CHECK 无承担", "No static CHECK duty", "静的CHECK担当なし")
                            : [
                                dm.essentialCount > 0 ? `${t("必需", "Essential", "必須")} ${dm.essentialCount} (${dm.essentialOpponents.map(monLabel).join(", ")})` : null,
                                dm.eligibleCount > 0 ? `${t("可替", "Replaceable", "代替可")} ${dm.eligibleCount} (${dm.eligibleOpponents.map(monLabel).join(", ")})` : null,
                              ].filter(Boolean).join(" · ") || "—"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {!hasRoles && (
                  <p className="muted">
                    {t("说明：静态 CHECK 承担仅反映 1v1 应对，不含辅助/掩护职能，非选出率或强度评分。",
                       "Note: static CHECK duty reflects 1v1 checks only (support roles not included here), never a bring rate or score.",
                       "注：静的 CHECK 担当は 1対1 の対応のみを示し、選出率や強さの評価ではありません。")}
                  </p>
                )}
              </>
            )}
          </>
        )}

        {doc.selectionSummary && (
          <>
            <h2>{t("合法选出事实（中性排序，不指定首发）", "Legal Selection Facts (Neutral Order, No Lead Claim)", "合法選出事実（中立順・先発指定なし）")}</h2>
            <p className="num">
              {doc.selectionSummary.legalPickComplete && doc.selectionSummary.legalCombosCount === doc.selectionSummary.totalCombos
                ? `${t("合法组合数：", "Legal pick subsets: ", "合法選出数：")}${doc.selectionSummary.legalCombosCount}`
                : `${t("合法完整组合数：", "Legal complete lineups: ", "合法完全選出数：")}${doc.selectionSummary.legalCombosCount} (${t("枚举组数：", "enumerated: ", "列挙数：")}${doc.selectionSummary.totalCombos})`}
              {doc.selectionSummary.matchedCombos !== undefined && ` · ${t("筛选命中：", "Matched: ", "一致：")}${doc.selectionSummary.matchedCombos}/${doc.selectionSummary.totalCombos}`}
              {doc.selectionSummary.previewMode && ` · ${doc.selectionSummary.previewMode === "pick_subsets"
                ? t("对手按合法选出组合预览", "opponents previewed as legal picks", "相手は合法選出で表示")
                : t("对手逐只预览", "opponents previewed one by one", "相手は1体ずつ表示")}`}
            </p>
            {doc.selectionSummary.appliedFilters && Object.keys(doc.selectionSummary.appliedFilters).length > 0 && (
              <p className="muted">
                {t("已应用筛选：", "Applied filters: ", "適用フィルタ：")}{filterText(doc.selectionSummary.appliedFilters)}
              </p>
            )}
            {doc.selectionSummary.excludedSummaries && doc.selectionSummary.excludedSummaries.length > 0 && (
              <ul>
                {doc.selectionSummary.excludedSummaries.map((ex, idx) => (
                  <li key={idx} className="muted">
                    <strong>{ex.members.map(monLabel).join(" + ")}</strong>{colon}{ex.witnesses.map(witnessText).join(" · ")}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}

        {doc.fieldPlan && doc.fieldPlan.grouped_by_lineup.length > 0 && (
          <section className="sheet-field-plan">
            <h2>{t("对手池按选出分组对照表（三列中性事实）", "Grouped Field-Pool Matchup Plan (Neutral 3-Column Facts)", "相手プール選出グループ別対照表（中立3列事実）")}</h2>
            <p className="muted num">
              {doc.fieldPlan.bucket_name ?? "—"} · {t(`共 ${doc.fieldPlan.team_count} 支构筑，按最广覆盖选出合并为 ${doc.fieldPlan.grouped_by_lineup.length} 组`, `${doc.fieldPlan.team_count} teams grouped into ${doc.fieldPlan.grouped_by_lineup.length} lineups`, `${doc.fieldPlan.team_count}構築を${doc.fieldPlan.grouped_by_lineup.length}グループに統合`)}
            </p>
            {doc.fieldPlan.grouped_by_lineup.map((grp, gIdx) => (
              <div key={gIdx} className="sheet-plan-group">
                <h3>
                  {t(`选出组 ${gIdx + 1}`, `Lineup Group ${gIdx + 1}`, `選出グループ ${gIdx + 1}`)}:{" "}
                  <strong>{grp.lineup_members.map(monLabel).join(" / ")}</strong>{" "}
                  <span className="muted num">({grp.team_count} {t("队", "teams", "構築")} · {Math.round(grp.weight_share_sum * 1000) / 10}%)</span>
                </h3>
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>{t("对手构筑", "Opponent Team", "相手構築")}</th>
                      <th>{t("权重", "Weight", "重み")}</th>
                      <th>{t("最广覆盖（最少 C0 / 最多 C2）", "Broadest Coverage", "最大カバー")}</th>
                      <th>{t("无 C0 兜底", "Zero-C0 Floor", "0-C0 保険")}</th>
                      <th>{t("针对变阵（触发条件）", "Counter-Switch (Trigger)", "対策スイッチ（条件）")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {grp.teams.map((tm) => (
                      <tr key={tm.team_id}>
                        <td><strong>{tm.label.split(" / ").map((part) => monLabel(part.trim())).join(" / ")}</strong></td>
                        <td className="num">{Math.round(tm.weight_share * 1000) / 10}% (x{tm.weight})</td>
                        <td>
                          {tm.broadest_coverage ? (
                            <>
                              <strong>{tm.broadest_coverage.members.map(monLabel).join(" / ")}</strong>
                              <span className="muted num"> (C2 {tm.broadest_coverage.c2} · C1 {tm.broadest_coverage.c1} · C0 {tm.broadest_coverage.c0})</span>
                            </>
                          ) : "—"}
                        </td>
                        <td>
                          {!tm.zero_c0_floor ? "—" : !tm.zero_c0_floor.available
                            ? <span className="muted">{t(`无 0-C0（最少 C0=${tm.zero_c0_floor.min_c0_observed ?? "?"}）`, `None (min C0=${tm.zero_c0_floor.min_c0_observed ?? "?"})`, `0-C0 なし（最小 C0=${tm.zero_c0_floor.min_c0_observed ?? "?"}）`)}</span>
                            : tm.zero_c0_floor.same_as_broadest
                              ? <span className="muted">{t("同最广覆盖", "Same as broadest", "最大カバーと同一")}</span>
                              : <span>{tm.zero_c0_floor.members.map(monLabel).join(" / ")} <span className="muted num">(C2 {tm.zero_c0_floor.c2 ?? 0} · C1 {tm.zero_c0_floor.c1 ?? 0})</span></span>}
                        </td>
                        <td>
                          {!tm.counter_switch.needed
                            ? <span className="muted">{t("无需变阵", "No switch needed", "変更不要")}</span>
                            : !tm.counter_switch.available
                              ? <span className="muted">{t(`缺口 ${monLabel(tm.counter_switch.trigger_opponent ?? "?")} 无上位替代`, `Hole ${monLabel(tm.counter_switch.trigger_opponent ?? "?")}: no alt`, `穴 ${monLabel(tm.counter_switch.trigger_opponent ?? "?")}：代替なし`)}</span>
                              : <>
                                  <span>{t("针对", "vs", "対策")} <strong>{monLabel(tm.counter_switch.trigger_opponent ?? "?")}</strong> ({tm.counter_switch.baseline_grade}→{tm.counter_switch.switch_grade}): </span>
                                  <span>{(tm.counter_switch.members ?? []).map(monLabel).join(" / ")}</span>
                                </>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ))}
          </section>
        )}

        {!doc.fieldPlan && doc.selectionHighlights && (
          <section className="sheet-field-plan">
            <h2>{t("选出三列中性摘要（基于当前电池静态 CHECK）", "Neutral 3-Column Selection Facts (Static CHECK)", "中立3列選出サマリー（静的 CHECK）")}</h2>
            <ul>
              <li>
                <strong>{t("最广覆盖", "Broadest Coverage", "最大カバー")}:</strong>{" "}
                {doc.selectionHighlights.broadest_coverage.members.map(monLabel).join(" / ")}{" "}
                <span className="muted num">
                  (C2 {doc.selectionHighlights.broadest_coverage.c2} · C1 {doc.selectionHighlights.broadest_coverage.c1} · C0 {doc.selectionHighlights.broadest_coverage.c0})
                </span>
              </li>
              <li>
                <strong>{t("无 C0 兜底", "Zero-C0 Floor", "0-C0 保険")}:</strong>{" "}
                {!doc.selectionHighlights.zero_c0_floor.available
                  ? t(`无 0-C0 组合（最少 C0=${doc.selectionHighlights.zero_c0_floor.min_c0_observed ?? "?"}）`, `None (min C0=${doc.selectionHighlights.zero_c0_floor.min_c0_observed ?? "?"})`, `0-C0 なし（最小 C0=${doc.selectionHighlights.zero_c0_floor.min_c0_observed ?? "?"}）`)
                  : doc.selectionHighlights.zero_c0_floor.same_as_broadest
                    ? t("同最广覆盖", "Same as broadest", "最大カバーと同一")
                    : doc.selectionHighlights.zero_c0_floor.members.map(monLabel).join(" / ")}
              </li>
              <li>
                <strong>{t("针对变阵", "Counter-Switch", "対策スイッチ")}:</strong>{" "}
                {!doc.selectionHighlights.counter_switch.needed
                  ? t("无需变阵（全员覆盖）", "No switch needed", "変更不要")
                  : !doc.selectionHighlights.counter_switch.available
                    ? t(`缺口 ${monLabel(doc.selectionHighlights.counter_switch.trigger_opponent ?? "?")} 无更高静态覆盖替代`, `Hole ${monLabel(doc.selectionHighlights.counter_switch.trigger_opponent ?? "?")}: no higher alt`, `穴 ${monLabel(doc.selectionHighlights.counter_switch.trigger_opponent ?? "?")}：上位代替なし`)
                    : `${t("若针对", "If targeting", "対策時")} ${monLabel(doc.selectionHighlights.counter_switch.trigger_opponent ?? "?")} (${doc.selectionHighlights.counter_switch.baseline_grade}→${doc.selectionHighlights.counter_switch.switch_grade}): ${(doc.selectionHighlights.counter_switch.members ?? []).map(monLabel).join(" / ")}`}
              </li>
            </ul>
          </section>
        )}

        <h2>{t("用户临场笔记（手填，非确定性算子结论）", "User Notes (Hand-Authored, Non-Authoritative)", "ユーザーメモ（手入力・非公式）")}</h2>
        <textarea
          className="sheet-notes-box"
          value={userNotes}
          onChange={(e) => setUserNotes(e.target.value)}
          placeholder={t(
            "在此记录你自己的首发/后排计划与临场备注（确定性算子不生成推荐首发）…",
            "Write your own lead/backline plan and match notes here (deterministic operators never fabricate leads)…",
            "先発・裏選出や立ち回りメモを記入（確定的ツールは推奨先発を生成しません）…",
          )}
        />

        {doc.aiNotes.length > 0 && (
          <>
            <h2>{t("AI 辅助说明（非权威散文，以确定性事实为准）", "AI Commentary (Non-Authoritative Prose)", "AI解説（非権威テキスト・確定事実優先）")}</h2>
            <div className="sheet-ai-box muted">{doc.aiNotes.join("\n\n")}</div>
          </>
        )}
      </article>
    </section>
  );
}
