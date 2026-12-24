import { useEscapeLayer } from "./EscapeLayers.tsx";
/** Compact, complete configuration cards shared by the calculator's environment picker and the
 * simulation table headers. The surrounding Pokemon card/header already establishes the species,
 * so this popover deliberately starts with the configurations instead of repeating its portrait. */
import { STAT_KEYS, type OppSetDto, type StatKey } from "@pokemon-champions/protocol";
import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode, type RefObject } from "react";
import { createPortal } from "react-dom";
import { displayName, useLang } from "../i18n.ts";
import { useSharedT } from "./messages.ts";
import { useDexByName, useMovesByName, useNatures } from "../hooks.ts";
import { localName, useNameMaps } from "../lib/names.ts";
import { actualStat, natureMultiplier } from "../lib/stats.ts";
import { SP_MAX, MOVE_SLOTS } from "../lib/battle.ts";
import type { LibraryOrigin } from "../lib/library/records.ts";
import { KeepMonButton } from "./KeepMonButton.tsx";
import { TypeBadge } from "./TypeBadge.tsx";
import { SetOriginBadge, buildSourceOrigin } from "./SetOrigin.tsx";
import { useOutsidePress } from "../lib/popover.ts";

export interface BuildCardOption {
  key: string;
  source: "aggregate" | "meta" | "custom";
  coverage: number | null;
  isModal: boolean;
  set: OppSetDto;
  /** Original A/B/C position when this option is rendered outside its picker list. */
  labelIndex?: number;
  /** One line the picker's caller adds above the card body (whose build it is, what it computes). */
  note?: string;
}

const pct = (n: number | null | undefined) => n == null ? null : `${Math.round(n * 100)}%`;
const buildLabel = (i: number) => String.fromCharCode(65 + i);
export const STAT_SHORT: Record<StatKey, string> = {
  hp: "H", atk: "A", def: "B", spa: "C", spd: "D", spe: "S",
};

/** A source build; the library entry normalizes its Mega form, stone and ability together. */
export function setMember(set: OppSetDto) {
  return {
    species: set.species, item: set.item ?? null, ability: set.baseAbility ?? set.ability ?? null,
    nature: set.nature ?? null, moves: set.moves ?? [], spread: set.sps ?? null,
  };
}

/** The direct-on-card configuration summary. It is intentionally dense, but no field is hidden
 * behind another hover: item, ability, nature, every SP value and all retained moves are visible.
 * With `keep` the card's top-right corner carries the small "+" that keeps this build in the reader's
 * current box instead of its share — only on cards that stay on screen (a result panel), never in a
 * popover. `corner` puts the caller's own actions there instead (a library box's edit / delete). */
export function BuildSetSummary({ option, index, selected = false, title, keep, corner, originBadge }: {
  option: BuildCardOption;
  index: number;
  selected?: boolean;
  title?: ReactNode;
  keep?: LibraryOrigin;
  corner?: ReactNode;
  originBadge?: ReactNode;
}) {
  const { lang } = useLang();
  const t = useSharedT();
  const maps = useNameMaps();
  const moves = useMovesByName();
  const dex = useDexByName();
  const natures = useNatures();
  const set = option.set;
  const entry = dex.get(set.runForm ?? set.species) ?? dex.get(set.species);
  const nature = natures.status === "ready"
    ? natures.data.find((candidate) => candidate.name === set.nature) : undefined;
  const share = pct(option.coverage);
  const moveLabel = (name: string) => {
    const hit = moves.get(name);
    return hit ? displayName(hit, lang) : name;
  };
  const tag = option.source === "meta" ? "META"
    : option.source === "custom" ? t("calc.customSetShort") : buildLabel(option.labelIndex ?? index);
  const sideLabel = option.source === "meta" ? t("calc.metaFallback")
    : option.source === "custom" ? t("calc.customSet") : share ?? "—";
  const abilityLabel = set.ability ? localName(maps.ability, set.ability, lang) : "—";
  const natureLabel = set.nature ? localName(maps.nature, set.nature, lang) : "—";
  const actuals = STAT_KEYS.map((key) => {
    if (!entry || !set.sps || (key !== "hp" && !nature)) return { key, value: null };
    const mult = natureMultiplier(nature, key);
    return { key, value: actualStat(entry.stats[key], key, set.sps[key] ?? 0, mult) };
  });
  const actualMax = Math.max(1, ...actuals.map(({ value }) => value ?? 0));
  const moveSlots = Array.from({ length: MOVE_SLOTS }, (_, index) => set.moves?.[index] ?? "");

  return (
    <span className={`build-card-body${selected ? " selected" : ""}`}
      data-export-pending={!maps.item.size || !maps.nature.size || !maps.ability.size || !moves.size || !dex.size
        ? "" : undefined}>
      <span className="build-card-top">
        {originBadge ?? <SetOriginBadge origin={buildSourceOrigin(option.source)} label={tag} className="build-card-tag" />}
        <span className="build-card-primary">
          <b>{set.item ? localName(maps.item, set.item, lang) : "—"}</b>
          {entry?.isMega && <span className="build-mega-badge">MEGA</span>}
          <span className="build-card-identity"
            title={set.baseAbility && set.baseAbility !== set.ability
              ? `${t("matchup.variantBaseAbilityLabel")} ${localName(maps.ability, set.baseAbility, lang)}`
              : undefined}>
            <span>{abilityLabel}</span>
            <span className="build-card-sep"> · </span>
            <span>{natureLabel}</span>
          </span>
        </span>
        {corner || keep ? (
          <span className="build-card-corner">
            {corner ?? <KeepMonButton member={() => setMember(set)} origin={keep!} />}
          </span>
        ) : (
          <span className="build-card-share num">
            {sideLabel}
            {option.isModal && option.source === "aggregate" && <em>{t("matchup.variantModal")}</em>}
          </span>
        )}
      </span>
      {title && <span className="build-card-title">{title}</span>}
      <span className="build-card-sp-row num">
        <span className="build-card-sp-label">SP</span>
        <span className="build-card-sp-bars">
          {STAT_KEYS.map((key) => {
            const value = set.sps?.[key] ?? 0;
            const width = Math.round((value / SP_MAX) * 100);
            return (
              <span key={key} className="build-card-sp-stat"
                style={{
                  background: `linear-gradient(to right, color-mix(in srgb, var(--brand) 30%, transparent) ${width}%, transparent ${width}%)`,
                }}>
                <span>{STAT_SHORT[key]}</span>{set.sps ? value : "—"}
              </span>
            );
          })}
        </span>
      </span>
      <span className="build-card-detail-grid">
        <span className="build-card-moves">
          {moveSlots.map((move, index) => {
            const hit = move ? moves.get(move) : undefined;
            return (
              <span className={`build-card-move${move ? "" : " empty"}`} key={`${move}-${index}`}>
                {hit ? <TypeBadge type={hit.type} iconOnly /> : <span className="build-card-move-dot" />}
                <span>{move ? moveLabel(move) : "—"}</span>
              </span>
            );
          })}
        </span>
        <span className="build-card-stats num">
          {actuals.map(({ key, value }) => {
            const width = value == null ? 0 : Math.max(8, Math.round((value / actualMax) * 100));
            return (
              <span key={key} className="build-card-stat"
                style={value == null ? undefined : {
                  background: `linear-gradient(to right, color-mix(in srgb, var(--success) 28%, transparent) ${width}%, transparent ${width}%)`,
                }}>
                <span className="muted">{STAT_SHORT[key]}</span> {value ?? "—"}
              </span>
            );
          })}
        </span>
      </span>
    </span>
  );
}

/** One labelled group of cards (a format's builds when the picker shows both formats at once). */
export interface BuildPickerSection {
  key: string;
  label: ReactNode;
  options: BuildCardOption[];
}

const CARD_WIDTH = 352;
const SPLIT_GAP = 12;
/** The least height (about three cards) at which the list stays on one side of its button. */
const MIN_SIDE_ROOM = 320;

export function BuildPicker({
  options, sections, currentKey, onPick, onClose, anchorRef, hint, busy = false,
}: {
  options: BuildCardOption[];
  /** Instead of `options`: groups shown one under the other, or side by side when that is too tall. */
  sections?: BuildPickerSection[];
  currentKey?: string;
  onPick: (option: BuildCardOption) => void;
  onClose: () => void;
  anchorRef: RefObject<HTMLElement | null>;
  hint: ReactNode;
  busy?: boolean;
}) {
  const t = useSharedT();
  useEscapeLayer(true, onClose, 50);
  const ref = useRef<HTMLDivElement>(null);
  useOutsidePress(true, [ref, anchorRef], onClose);
  const [pos, setPos] = useState<CSSProperties>({ visibility: "hidden" });
  const [split, setSplit] = useState(false);

  // Two groups that do not fit one above the other go side by side, when the window is wide enough.
  useLayoutEffect(() => {
    const node = ref.current;
    if (!sections || busy || split || !node) return;
    if (node.scrollHeight > node.clientHeight + 1 && window.innerWidth >= CARD_WIDTH * 2 + SPLIT_GAP + 28) setSplit(true);
  }, [sections, busy, split]);

  useEffect(() => {
    const place = () => {
      const anchor = anchorRef.current?.getBoundingClientRect();
      if (!anchor) return;
      const width = Math.min(split ? CARD_WIDTH * 2 + SPLIT_GAP + 12 : CARD_WIDTH, window.innerWidth - 16);
      const gap = 8;
      const left = Math.min(Math.max(8, anchor.right - width), window.innerWidth - width - 8);
      // The sticky top bar is part of the frame: the list opens under it, never over it.
      const ceiling = (parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--topbar-offset")) || 0) + gap;
      const floor = window.innerHeight - 8;
      const node = ref.current;
      // The stylesheet's own limits (.build-picker): 70vh up to 620px, the whole window on a phone.
      const cap = window.innerWidth <= 480 ? window.innerHeight - 16 : Math.min(window.innerHeight * 0.7, 620);
      const height = Math.min(node ? node.scrollHeight + 2 : 300, cap, floor - ceiling);
      const below = anchor.bottom + gap;
      const roomBelow = floor - below;
      const roomAbove = anchor.top - gap - ceiling;
      // Whole below the button, else whole above it. From a button low in the window neither side
      // holds the whole list: it takes the larger side and scrolls there, keeping the button in
      // view, unless that side is too short to show a few cards, where it lies over the button.
      const room = Math.max(roomBelow, roomAbove);
      const [top, maxHeight] = height <= roomBelow ? [below, height]
        : height <= roomAbove ? [anchor.top - gap - height, height]
        : room >= MIN_SIDE_ROOM ? [roomBelow >= roomAbove ? below : ceiling, room]
        : [Math.max(ceiling, floor - height), height];
      setPos({ top, left, width, maxHeight, visibility: "visible" });
    };
    place();
    const frame = window.requestAnimationFrame(place);
    const scrollAway = (event: Event) => {
      // The list itself may need to scroll to reach a Meta fallback. Only movement of the page or
      // an enclosing grid invalidates the fixed anchor position.
      const target = event.target;
      if (!(target instanceof Node) || !ref.current?.contains(target)) onClose();
    };
    window.addEventListener("resize", onClose);
    window.addEventListener("scroll", scrollAway, true);
    return () => {
      window.cancelAnimationFrame(frame);
      window.removeEventListener("resize", onClose);
      window.removeEventListener("scroll", scrollAway, true);
    };
  }, [anchorRef, onClose, split]);

  const list = (items: BuildCardOption[]) => items.length ? (
    <ul className="build-picker-list">
      {items.map((option, index) => (
        <li key={option.key}>
          <button type="button" className={`build-card${option.key === currentKey ? " on" : ""}`}
            aria-pressed={option.key === currentKey}
            onClick={() => { onPick(option); onClose(); }}>
            <BuildSetSummary option={option} index={index}
              selected={option.key === currentKey} title={option.note} />
          </button>
        </li>
      ))}
    </ul>
  ) : <div className="build-picker-state">{t("calc.noSetOptions")}</div>;

  return createPortal(
    <div className={`build-picker${split ? " split" : ""}`} ref={ref} role="dialog" aria-label={t("calc.setPick")}
         style={pos}>
      <div className="build-picker-note">{hint}</div>
      {busy ? <div className="build-picker-state">{t("state.loading")}</div>
        : sections ? (
          <div className="build-picker-sections">
            {sections.map((section) => (
              <section key={section.key} className="build-picker-section">
                <h3 className="build-picker-section-head">{section.label}</h3>
                {list(section.options)}
              </section>
            ))}
          </div>
        ) : list(options)}
    </div>,
    anchorRef.current?.closest(".modal") ?? document.body,
  );
}
