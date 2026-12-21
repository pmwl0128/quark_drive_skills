/** "导出": a panel as text on the clipboard, or as a PNG of the panel at three sizes (its own width at
 * 1x, 2x and 3x). The team card and the matchup inspector both export through this one menu. */
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { useSharedT } from "./messages.ts";
import { copyText, saveBlob } from "../lib/download.ts";
import { roveFocus, useFocusOnOpen, usePopover } from "../lib/popover.ts";

const EXPORT_SCALES = [1, 2, 3] as const;
const TIER_KEY = { 1: "team.export.tier1", 2: "team.export.tier2", 3: "team.export.tier3" } as const;

/** Wait for web fonts and every sprite in the panel, so the picture never shows a placeholder. */
async function settle(root: HTMLElement): Promise<void> {
  await document.fonts?.ready;
  const deadline = performance.now() + 6000;
  while (performance.now() < deadline) {
    const images = Array.from(root.querySelectorAll("img"));
    if (!root.querySelector("[data-img-pending], [data-export-pending]") && images.every((img) => img.complete)) break;
    await new Promise((resolve) => setTimeout(resolve, 60));
  }
}

/** One more way out of the menu that only some panels have (the library's own file). */
export interface ExtraExport {
  label: string;
  hint: string;
  run: () => void;
}

export function ExportMenu({ text, textHint, shot, fileName, exclude, extra, extras, imageOptions,
  prepareShot, imageWidth, onExportActiveChange, className = "" }: {
  /** The text to copy; read when chosen. */
  text: string | (() => string);
  textHint?: string;
  shot: RefObject<HTMLElement | null>;
  /** The PNG's file name at a scale. */
  fileName: (scale: number) => string;
  /** Selector of parts of `shot` the picture leaves out (the menu's own button row). */
  exclude?: string;
  extra?: ExtraExport;
  extras?: ExtraExport[];
  imageOptions?: ReactNode;
  /** Optional offscreen export layout. Dispose it even if capture or download fails. */
  prepareShot?: (node: HTMLElement) => { node: HTMLElement; dispose: () => void };
  imageWidth?: (width: number) => number;
  /** Mount export-only content while the menu or an image capture needs it. */
  onExportActiveChange?: (active: boolean) => void;
  className?: string;
}) {
  const t = useSharedT();
  const pop = usePopover<HTMLSpanElement>();
  const list = useRef<HTMLDivElement>(null);
  useFocusOnOpen(pop.open, list, "button");
  const [status, setStatus] = useState<"idle" | "copied" | "saved" | "working" | "failed">("idle");
  const exportActive = pop.open || status === "working";
  useLayoutEffect(() => { onExportActiveChange?.(exportActive); }, [exportActive, onExportActiveChange]);
  const [width, setWidth] = useState(0);
  const [above, setAbove] = useState(false);
  useLayoutEffect(() => {
    if (!pop.open) return;
    const place = () => {
      const anchor = pop.trigger.current?.getBoundingClientRect();
      const menu = list.current?.getBoundingClientRect();
      if (!anchor || !menu) return;
      setAbove(window.innerHeight - anchor.bottom < menu.height + 12 && anchor.top > menu.height + 12);
    };
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, { capture: true, passive: true });
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [pop.open, pop.trigger]);
  useEffect(() => {
    if (pop.open) setWidth(Math.round(shot.current?.getBoundingClientRect().width ?? 0));
  }, [pop.open, shot]);
  const flash = (next: typeof status) => {
    setStatus(next);
    if (next !== "working") window.setTimeout(() => setStatus("idle"), 1800);
  };
  const copy = async () => {
    if (onExportActiveChange) setStatus("working");
    pop.setOpen(false);
    if (onExportActiveChange && shot.current) await settle(shot.current);
    flash(await copyText(typeof text === "function" ? text() : text) ? "copied" : "failed");
  };
  const save = async (scale: number) => {
    let node = shot.current;
    pop.setOpen(false);
    if (!node) return;
    setStatus("working");
    let prepared: ReturnType<NonNullable<typeof prepareShot>> | undefined;
    try {
      const { domToBlob } = await import("modern-screenshot");
      // Export-only React content can still be localizing. Settle it before freezing a DOM clone.
      if (prepareShot) await settle(node);
      prepared = prepareShot?.(node);
      node = prepared?.node ?? node;
      await settle(node);
      const background = getComputedStyle(node).getPropertyValue("--panel").trim() || "#ffffff";
      const blob = await domToBlob(node, {
        scale, backgroundColor: background, type: "image/png",
        ...(exclude ? { filter: (child: Node) => !(child instanceof Element && child.matches(exclude)) } : {}),
      });
      saveBlob(blob, fileName(scale));
      flash("saved");
    } catch (error) {
      console.error("image export failed:", error);
      flash("failed");
    } finally {
      prepared?.dispose();
    }
  };
  const label = status === "copied" ? t("team.copied") : status === "saved" ? t("team.export.saved")
    : status === "working" ? t("team.export.working") : t("team.export");
  return (
    <span className={`team-export${className ? ` ${className}` : ""}`} ref={pop.wrap} onBlur={pop.onBlur}>
      <button ref={pop.trigger} type="button" className={`second-btn team-export-btn${pop.open ? " open" : ""}`}
        aria-haspopup="menu" aria-expanded={pop.open} disabled={status === "working"}
        onClick={pop.toggle}>
        {label}
        <svg viewBox="0 0 10 10" aria-hidden><path d="M2 3.5 5 6.5 8 3.5" /></svg>
      </button>
      {status === "failed" && <span className="muted team-export-failed">{t("team.copyFailed")}</span>}
      {pop.open && (
        <div ref={list} className="team-export-pop" role="menu" aria-label={t("team.export")}
             style={above ? { top: "auto", bottom: "calc(100% + 6px)" } : undefined}
             onKeyDown={(event) => roveFocus(event, "button")}>
          <button type="button" role="menuitem" className="team-export-row" onClick={() => void copy()}>
            <b>{t("team.export.text")}</b>
            {textHint && <small>{textHint}</small>}
          </button>
          {[...(extra ? [extra] : []), ...(extras ?? [])].map((item, idx) => (
            <button key={`${item.label}-${idx}`} type="button" role="menuitem" className="team-export-row"
                    onClick={() => { pop.setOpen(false); item.run(); }}>
              <b>{item.label}</b>
              <small>{item.hint}</small>
            </button>
          ))}
          <div className="team-export-sep" role="separator" />
          <div className="team-export-cap"><span>{t("team.export.image")}</span>{imageOptions}</div>
          {EXPORT_SCALES.map((scale) => (
            <button key={scale} type="button" role="menuitem" className="team-export-row"
                    onClick={() => void save(scale)}>
              <b>{t(TIER_KEY[scale])}</b>
              {width > 0 && <small className="num">{(imageWidth?.(width) ?? width) * scale} px</small>}
            </button>
          ))}
        </div>
      )}
    </span>
  );
}
