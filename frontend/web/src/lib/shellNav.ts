import { createContext, useContext } from "react";
import { useLocation } from "react-router-dom";

/** The top bar's sections in the order it shows them (each entry's link target). The tactical skin
 * numbers a page header after its section, so the number matches the one on the bar. */
export const ShellNavContext = createContext<readonly string[]>([]);

/** Pages reached from a section without being on the bar themselves. */
const PARENT: [RegExp, string[]][] = [
  [/^\/meta\//, ["/ranking", "/dex"]],
  [/^\/pokemon\//, ["/dex", "/ranking"]],
  [/^\/sessions\//, ["/sessions"]],
];

/** English section labels: a technical caption under the page title, the same in every language. */
const CAPTION: [RegExp, string][] = [
  [/^\/ranking/, "USAGE STANDINGS"],
  [/^\/dex/, "POKÉDEX"],
  [/^\/pokemon\//, "POKÉDEX · ENTRY"],
  [/^\/meta\//, "META · DETAIL"],
  [/^\/calc/, "BATTLE CALCULATION"],
  [/^\/matchup/, "MATCHUP"],
  [/^\/assist/, "ASSISTANT"],
  [/^\/teams/, "STORAGE · TEAMS & BOX"],
  [/^\/sessions/, "SESSIONS"],
  [/^\/replay/, "REPLAY · SPECTATE · ANALYSE"],
  [/^\/battles/, "BATTLE LOG · ARCHIVE"],
  [/^\/battle/, "BATTLE · SHOWDOWN & BATTLE LAB"],
  [/^\/admin\//, "CLIENT ADMIN"],
];

/** The current page's section number on the bar ("01"…) and its caption, or nulls off the bar. */
export function useSectionMark(): { index: string | null; caption: string | null } {
  const order = useContext(ShellNavContext);
  const { pathname } = useLocation();
  const path = pathname.replace(/\/+$/, "") || "/";
  const candidates = PARENT.find(([re]) => re.test(path))?.[1]
    ?? order.filter((to) => to !== "/" && (path === to || path.startsWith(`${to}/`)));
  const at = candidates.map((to) => order.indexOf(to)).find((i) => i >= 0);
  return {
    index: at === undefined ? null : String(at + 1).padStart(2, "0"),
    caption: CAPTION.find(([re]) => re.test(path))?.[1] ?? null,
  };
}
