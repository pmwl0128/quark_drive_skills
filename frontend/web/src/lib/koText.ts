import type { Lang } from "../i18n.ts";

const CN_DIGITS = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九"];

/** The calculator's residual-damage clauses ("after Stealth Rock and Leftovers recovery"). A closed
 * set: `ko_chance.js` builds them from these fragments only. `{n}` is a Spikes layer count; `{x}` is
 * an ability whose weather damage is named after it. */
const AFTER_FRAGMENTS: Array<[RegExp, { zh: string; ja: string }]> = [
  [/^Stealth Rock$/i, { zh: "隐形岩", ja: "ステルスロック" }],
  [/^Steelsurge$/i, { zh: "超极巨钢铁阵法", ja: "キョダイコウジン" }],
  [/^Spikes$/i, { zh: "撒菱", ja: "まきびし" }],
  [/^(\d+) layers? of Spikes$/i, { zh: "{n} 层撒菱", ja: "まきびし{n}層" }],
  [/^sandstorm damage$/i, { zh: "沙暴伤害", ja: "すなあらしダメージ" }],
  [/^hail damage$/i, { zh: "冰雹伤害", ja: "あられダメージ" }],
  [/^Ice Body recovery$/i, { zh: "冰冻之躯回复", ja: "アイスボディ回復" }],
  [/^Dry Skin recovery$/i, { zh: "干燥皮肤回复", ja: "かんそうはだ回復" }],
  [/^Rain Dish recovery$/i, { zh: "雨盘回复", ja: "あめうけざら回復" }],
  [/^Dry Skin damage$/i, { zh: "干燥皮肤伤害", ja: "かんそうはだダメージ" }],
  [/^Solar Power damage$/i, { zh: "太阳之力伤害", ja: "サンパワーダメージ" }],
  [/^Leftovers recovery$/i, { zh: "吃剩的东西回复", ja: "たべのこし回復" }],
  [/^Black Sludge recovery$/i, { zh: "黑色污泥回复", ja: "くろいヘドロ回復" }],
  [/^Black Sludge damage$/i, { zh: "黑色污泥伤害", ja: "くろいヘドロダメージ" }],
  [/^Poison Heal$/i, { zh: "毒疗回复", ja: "ポイズンヒール回復" }],
  [/^poison damage$/i, { zh: "中毒伤害", ja: "どくダメージ" }],
  [/^toxic damage$/i, { zh: "剧毒伤害", ja: "もうどくダメージ" }],
  [/^reduced burn damage$/i, { zh: "灼伤伤害（减半）", ja: "やけどダメージ（半減）" }],
  [/^burn damage$/i, { zh: "灼伤伤害", ja: "やけどダメージ" }],
  [/^extra Salt Cure damage$/i, { zh: "盐腌伤害（加倍）", ja: "しおづけダメージ（倍）" }],
  [/^Salt Cure damage$/i, { zh: "盐腌伤害", ja: "しおづけダメージ" }],
  [/^Sea of Fire damage$/i, { zh: "火海伤害", ja: "ひのうみダメージ" }],
  [/^G-Max field damage$/i, { zh: "超极巨场地伤害", ja: "キョダイマックスの場のダメージ" }],
  [/^Grassy Terrain recovery$/i, { zh: "青草场地回复", ja: "グラスフィールド回復" }],
  [/^Aqua Ring recovery$/i, { zh: "水流环回复", ja: "アクアリング回復" }],
  [/^Ingrain recovery$/i, { zh: "扎根回复", ja: "ねをはる回復" }],
  [/^Leech Seed damage$/i, { zh: "寄生种子伤害", ja: "やどりぎのタネダメージ" }],
  [/^Nightmare$/i, { zh: "恶梦伤害", ja: "あくむダメージ" }],
  [/^ghost Curse$/i, { zh: "诅咒伤害", ja: "のろいダメージ" }],
  [/^Bad Dreams$/i, { zh: "梦魇伤害", ja: "ナイトメアダメージ" }],
  [/^Sticky Barb damage$/i, { zh: "附着针伤害", ja: "くっつきバリダメージ" }],
  [/^binding damage$/i, { zh: "束缚伤害", ja: "バインドダメージ" }],
  [/^(.+) damage$/i, { zh: "{x}伤害", ja: "{x}ダメージ" }],
  [/^(.+) recovery$/i, { zh: "{x}回复", ja: "{x}回復" }],
];

function localizeFragment(raw: string, lang: "zh" | "ja", nameOf?: (en: string) => string): string {
  const text = raw.trim();
  for (const [re, out] of AFTER_FRAGMENTS) {
    const m = re.exec(text);
    if (!m) continue;
    const x = m[1] ?? "";
    return out[lang].replace("{n}", x).replace("{x}", nameOf && x ? nameOf(x) : x);
  }
  return text;
}

/** "A", "A and B", "A, B, and C" -> fragments. */
function splitAfterList(list: string): string[] {
  return list
    .replace(/,\s*and\s+/gi, ", ")
    .replace(/\s+and\s+/gi, ", ")
    .split(/\s*,\s*/)
    .map((s) => s.trim())
    .filter(Boolean);
}

/** Re-express the calculator's English KO wording ("guaranteed 2HKO", "62.5% chance to 3HKO
 * after sandstorm damage", "possible 6HKO", "OHKO 100%", "KO 25–75%") in Chinese / Japanese;
 * English and unknown shapes pass through. `nameOf` localizes the item / ability names the residual
 * clauses carry ("Sitrus Berry recovery"). */
export function localizeKoText(text: string, lang: Lang, nameOf?: (en: string) => string): string {
  if (lang === "en" || !text) return text;
  const hits = (n: number) => (lang === "zh" ? (CN_DIGITS[n] ?? String(n)) : String(n));
  const sure = (n: number) => (lang === "zh" ? `确${hits(n)}` : `確${n}`);
  const roll = (n: number, pct: string) => (lang === "zh" ? `乱${hits(n)} ${pct}%` : `乱${n} ${pct}%`);
  const maybe = (n: number) => (lang === "zh" ? `可能乱${hits(n)}` : `乱${n}（可能性）`);
  const nOf = (tok: string) => (/^OHKO$/i.test(tok) ? 1 : parseInt(tok, 10));
  let t = text.trim();

  // Residual-damage clause: localized separately and appended in parentheses.
  let suffix = "";
  const after = /\s+after\s+(.+)$/i.exec(t);
  if (after) {
    t = t.slice(0, after.index).trim();
    const parts = splitAfterList(after[1]!).map((p) => localizeFragment(p, lang, nameOf));
    suffix = lang === "zh" ? `（计入${parts.join("、")}）` : `（${parts.join("・")}込み）`;
  }

  let core: string | null = null;
  let m = /^guaranteed\s+(OHKO|(\d+)HKO)$/i.exec(t);
  if (m) core = sure(nOf(m[2] ?? m[1]!));
  if (!core && (m = /^([<>]?[\d.]+)%\s+chance\s+to\s+(OHKO|(\d+)HKO)$/i.exec(t))) core = roll(nOf(m[3] ?? m[2]!), m[1]!);
  if (!core && (m = /^possible\s+(OHKO|(\d+)HKO)$/i.exec(t))) core = maybe(nOf(m[2] ?? m[1]!));
  if (!core && (m = /^([<>]?[\d.]+)%\s+(\d+)HKO$/i.exec(t))) core = roll(parseInt(m[2]!, 10), m[1]!);
  if (!core && (m = /^(OHKO|(\d+)HKO)$/i.exec(t))) core = sure(nOf(m[2] ?? m[1]!));
  if (!core && /^OHKO\s+100%$/i.test(t)) core = lang === "zh" ? "击倒 100%" : "撃破 100%";
  if (!core && (m = /^KO\s+(.+)$/i.exec(t))) core = `${lang === "zh" ? "击倒" : "撃破"} ${m[1]}`;
  if (!core) return text;
  return core + suffix;
}
