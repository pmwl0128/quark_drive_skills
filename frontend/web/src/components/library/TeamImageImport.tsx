import type { FormatId, TeamDoc, TeamOcrResultDto } from "@pokemon-champions/protocol";
import { useEffect, useRef, useState } from "react";
import { useRuntime } from "../../runtime/context.tsx";
import { ocrErrorKey, prepareImageForOcr, readTeamImages, type PreparedOcrImage } from "../../lib/teamOcr.ts";
import { useLibraryT, type LibraryMsgKey } from "./messages.ts";
import { ReplaceTeamNotice } from "./ReplaceTeamNotice.tsx";

export function TeamImageImport({ format, onPick, replaceCurrent = false }: {
  format: FormatId;
  onPick: (team: TeamDoc, meta?: { warnings: string[]; source: TeamOcrResultDto["source"] }) => void;
  replaceCurrent?: boolean;
}) {
  const t = useLibraryT();
  const { adapter, can } = useRuntime();
  const [slots, setSlots] = useState<[PreparedOcrImage | null, PreparedOcrImage | null]>([null, null]);
  const [busy, setBusy] = useState(false);
  const [stage, setStage] = useState<"idle" | "preparing" | "local_ocr" | "vlm_refine">("idle");
  const [errorKey, setErrorKey] = useState<LibraryMsgKey | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [dragging, setDragging] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const generation = useRef(0);

  useEffect(() => {
    setBusy(false);
    setStage("idle");
    setErrorKey(null);
    setConfirming(false);
    return () => { generation.current += 1; };
  }, [adapter, format]);

  if (!can("team.ocr")) return null;

  const readyCount = (slots[0] ? 1 : 0) + (slots[1] ? 1 : 0);

  const addFiles = async (files: Iterable<File | Blob>) => {
    if (busy) return;
    const list = [...files].filter((f): f is File => Boolean(f && f.type.startsWith("image/")));
    if (!list.length) return;
    setErrorKey(null);
    setConfirming(false);
    setStage("preparing");
    try {
      const prepared: PreparedOcrImage[] = [];
      for (const file of list.slice(0, 2)) {
        prepared.push(await prepareImageForOcr(file));
      }
      setSlots((prev) => {
        const next: [PreparedOcrImage | null, PreparedOcrImage | null] = [prev[0], prev[1]];
        for (const item of prepared) {
          if (!next[0]) next[0] = item;
          else if (!next[1]) next[1] = item;
          else { next[0] = next[1]; next[1] = item; }
        }
        return next;
      });
    } catch (err) {
      setErrorKey(ocrErrorKey(err));
    } finally {
      setStage("idle");
    }
  };

  const run = async () => {
    if (!slots[0] || !slots[1] || busy) return;
    const request = ++generation.current;
    setConfirming(false);
    setBusy(true);
    setStage("local_ocr");
    setErrorKey(null);
    try {
      const result = await readTeamImages(
        adapter,
        [slots[0].dataUrl, slots[1].dataUrl],
        format,
        (nextStage) => {
          if (request !== generation.current) return;
          if (nextStage === "vlm_refine") setStage("vlm_refine");
          else if (nextStage === "local_ocr") setStage("local_ocr");
        },
      );
      if (request === generation.current) {
        onPick(result.team, { warnings: result.warnings, source: result.source });
      }
    } catch (err) {
      if (request === generation.current) setErrorKey(ocrErrorKey(err));
    } finally {
      if (request === generation.current) {
        setBusy(false);
        setStage("idle");
      }
    }
  };

  const submit = () => {
    if (readyCount !== 2 || busy) return;
    if (replaceCurrent) setConfirming(true);
    else void run();
  };

  return (
    <div
      className={`team-ocr-import${dragging ? " drag" : ""}`}
      onDragOver={(e) => { e.preventDefault(); if (!busy) setDragging(true); }}
      onDragLeave={() => setDragging(false)}
      onDrop={(e) => { e.preventDefault(); setDragging(false); if (e.dataTransfer?.files?.length) void addFiles(e.dataTransfer.files); }}
      onPaste={(e) => {
        const imgs = [...(e.clipboardData?.items ?? [])]
          .filter((it) => it.type.startsWith("image/"))
          .map((it) => it.getAsFile())
          .filter((f): f is File => Boolean(f));
        if (imgs.length) { e.preventDefault(); void addFiles(imgs); }
      }}
    >
      <div className="team-ocr-head">
        <strong>{t("lib.ocr.label")}</strong>
        <span className="muted">{t("lib.ocr.hint")}</span>
      </div>
      <div className="team-ocr-slots">
        {slots.map((slot, idx) => (
          slot ? (
            <div key={idx} className="team-ocr-slot filled">
              <img src={slot.dataUrl} alt={slot.name} />
              <button
                type="button"
                className="team-ocr-rm"
                disabled={busy}
                aria-label={t("lib.ocr.remove")}
                onClick={() => {
                  setSlots((prev) => idx === 0 ? [null, prev[1]] : [prev[0], null]);
                  setErrorKey(null);
                  setConfirming(false);
                }}
              >×</button>
            </div>
          ) : (
            <button
              key={idx}
              type="button"
              className="team-ocr-slot empty"
              disabled={busy}
              onClick={() => inputRef.current?.click()}
            >
              <span>{t(idx === 0 ? "lib.ocr.slot1" : "lib.ocr.slot2")}</span>
            </button>
          )
        ))}
      </div>
      <input
        ref={inputRef}
        type="file"
        accept="image/*"
        multiple
        hidden
        onChange={(e) => {
          if (e.target.files?.length) void addFiles(e.target.files);
          e.target.value = "";
        }}
      />
      <div className="team-ocr-actions">
        <button type="button" className="second-btn" disabled={busy} onClick={() => inputRef.current?.click()}>
          {t("lib.ocr.pick")}
        </button>
        {!confirming && (
          <button type="button" className="second-btn primary-accent" disabled={busy || readyCount !== 2} onClick={submit}>
            {t(busy ? "lib.ocr.loading" : "lib.ocr.import")}
          </button>
        )}
        {readyCount > 0 && !busy && (
          <button
            type="button"
            className="second-btn"
            onClick={() => { setSlots([null, null]); setErrorKey(null); setConfirming(false); }}
          >{t("lib.ocr.clear")}</button>
        )}
      </div>
      {confirming && <ReplaceTeamNotice onCancel={() => setConfirming(false)} onConfirm={() => void run()} />}
      {readyCount === 1 && !busy && !errorKey && (
        <p role="status" className="notice team-ocr-note">{t("lib.ocr.needOneMore")}</p>
      )}
      {stage === "preparing" && <p role="status" className="notice team-ocr-note">{t("lib.ocr.preparing")}</p>}
      {stage === "local_ocr" && <p role="status" className="notice team-ocr-note">{t("lib.ocr.scanning")}</p>}
      {stage === "vlm_refine" && (
        <p role="status" className="notice team-ocr-upgrading">{t("lib.ocr.upgrading")}</p>
      )}
      {errorKey && <p role="alert" className="notice">{t(errorKey)}</p>}
    </div>
  );
}
