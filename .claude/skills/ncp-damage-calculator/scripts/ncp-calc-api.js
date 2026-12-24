#!/usr/bin/env node
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = __dirname;

function jqueryStub(val) {
  const stub = {
    is: () => false,
    text: () => stub,
    val: () => val,
    prop: () => false,
    find: () => stub,
    show: () => stub,
    hide: () => stub,
    trigger: () => stub,
    not: () => stub,
  };
  return stub;
}

function deepExtend(target, ...sources) {
  for (const src of sources) {
    if (!src) continue;
    for (const [key, value] of Object.entries(src)) {
      if (value && typeof value === 'object' && !Array.isArray(value)) {
        target[key] = deepExtend(target[key] && typeof target[key] === 'object' ? target[key] : {}, value);
      } else if (Array.isArray(value)) {
        target[key] = value.slice();
      } else {
        target[key] = value;
      }
    }
  }
  return target;
}

function createContext() {
  // Aura abilities (Fairy/Dark Aura, Aura Break) are field-wide effects the NCP UI exposes as
  // checkboxes; headless we derive them per-calc from the on-field abilities (see calculate()) and
  // answer the calculator's checkbox probes from this state instead of always reporting "unchecked".
  const auraState = { auras: new Set(), auraBreak: false, ruins: new Set() };
  const $ = function (selector) {
    if (typeof selector === 'string') {
      const aura = selector.match(/id='([a-z]+)-aura'/);
      if (aura) return jqueryStub(auraState.auras.has(aura[1]) ? 'on' : undefined);
      if (selector.includes("id='aura-break'")) return jqueryStub(auraState.auraBreak ? 'on' : undefined);
      const ruin = selector.match(/id='(tablets|vessel|sword|beads)-of-ruin'/);
      if (ruin) return jqueryStub(auraState.ruins.has(ruin[1]) ? 'on' : undefined);
    }
    return jqueryStub();
  };
  $.extend = function (...args) {
    let deep = false;
    if (typeof args[0] === 'boolean') {
      deep = args.shift();
    }
    const target = args.shift() || {};
    if (!deep) return Object.assign(target, ...args);
    return deepExtend(target, ...args);
  };
  $.isEmptyObject = obj => !obj || Object.keys(obj).length === 0;

  // Vendored calculator files occasionally contain upstream debug console.log calls. The CLI stdout
  // is a JSON protocol, so the sandbox must never inherit Node's host console (one stray log makes the
  // entire response unparsable and also breaks byte parity with the quiet quickjs host).
  const quietConsole = {};
  ['log', 'error', 'warn', 'info', 'debug'].forEach(key => { quietConsole[key] = () => {}; });

  const context = {
    console: quietConsole,
    Math,
    JSON,
    $,
    window: {},
    document: { getElementById: () => ({ value: 'light' }) },
    localStorage: { getItem: key => (key === 'dex' ? '' : null), setItem: () => {} },
    mechanicsTests: {},
    // ap_calc.js (the UI file the headless wrapper never loads) owns these two globals; the engine
    // helpers CALCULATE_ALL_MOVES_SV runs read them, so the sandbox has to supply the same defaults.
    lastHighestStat: [0, 0],
    manualProtoQuark: false,
    isCustomMods: false,
    transformSpecies: { p1: '', p2: '' },
    autoLevel: 50,
    resultDisplayMode: 'SPs',
    _auraState: auraState,
    // The UI defines this global; additionalDamageCalcs (Parental Bond, etc.) deep-copies a Pokémon
    // — losing its methods — then restores hasType from it. Mirror buildPokemon's hasType exactly.
    setHasTypeFunc(type) {
      return this.type1 === type || this.type2 === type || (this.isTerastalize && this.tera_type === type);
    },
  };
  context.window = context;
  return vm.createContext(context);
}

function runFile(context, relPath) {
  const fullPath = path.join(ROOT, relPath);
  const code = fs.readFileSync(fullPath, 'utf8');
  vm.runInContext(code, context, { filename: relPath });
}

function loadCalculator() {
  const ctx = createContext();
  [
    'script_res/stat_data.js',
    'script_res/nature_data.js',
    'script_res/type_data.js',
    'script_res/ability_data.js',
    'script_res/item_data.js',
    'script_res/move_data.js',
    'script_res/move_data_za.js',
    'script_res/pokedex.js',
    'script_res/ko_chance.js',
    'script_res/damage_MASTER.js',
    'script_res/damage_rby.js',
    'script_res/damage_gsc.js',
    'script_res/damage_rse.js',
    'script_res/damage_dpp.js',
    'script_res/damage_xy.js',
    'script_res/damage_SV.js',
  ].forEach(file => runFile(ctx, file));

  ctx.gen = 10;
  // Clone the top-level maps so Champions Dex compatibility shims never mutate vendored globals.
  ctx.pokedex = Object.assign({}, ctx.POKEDEX_CHAMPIONS);
  // Greninja-Bond (ROM 0658001) shares Greninja's stats/types/weight and Mega Stone; only Battle Bond differs.
  if (ctx.pokedex.Greninja && !ctx.pokedex['Greninja-Bond']) {
    ctx.pokedex['Greninja-Bond'] = Object.assign({}, ctx.pokedex.Greninja, { ab: 'Battle Bond' });
  }
  vm.runInContext(
    "if (typeof MEGA_STONE_USER_LOOKUP !== 'undefined' && MEGA_STONE_USER_LOOKUP['Greninjite'] === 'Greninja') {" +
    " MEGA_STONE_USER_LOOKUP['Greninjite'] = ['Greninja', 'Greninja-Bond']; }",
    ctx,
  );
  ctx.typeChart = ctx.TYPE_CHART_SV;
  ctx.moves = Object.assign({}, ctx.MOVES_CHAMPIONS);
  // Spit Up is legal in Champions learnsets but commented out upstream (no Stockpile counter);
  // register at 0 BP (true 0-Stockpile damage) so it does not fail calcs and honors explicit `power` overrides.
  if (!ctx.moves['Spit Up']) {
    ctx.moves['Spit Up'] = { bp: 0, type: 'Normal', category: 'Special' };
  }
  ctx.items = ctx.ITEMS_CHAMPIONS;
  ctx.abilities = ctx.ABILITIES_CHAMPIONS;
  ctx.STATS = ctx.STATS_GSC;
  ctx.calcHP = ctx.CALC_HP_CHAMP;
  ctx.calcStat = ctx.CALC_STAT_CHAMP;
  return ctx;
}

function champStat(base, points, nature, stat, ctx) {
  const mods = ctx.NATURES[nature || 'Serious'] || ['', ''];
  const natureMod = mods[0] === stat ? 1.1 : mods[1] === stat ? 0.9 : 1;
  return Math.floor((Math.floor((base * 2 + 31) * 50 / 100) + 5 + (points || 0)) * natureMod);
}

function champHP(base, points) {
  if (base === 1) return 1;
  return Math.floor((base * 2 + 31) * 50 / 100) + 60 + (points || 0);
}

// --- Canonical I/O contract boundary (dev/conventions.md) --------------------------------
// Callers send smogon stat keys (hp/atk/def/spa/spd/spe), `power`, and lower-case format; the vendored
// NCP engine is native short-key / Title-case, so normalize HERE (still accepting the legacy short keys
// for safety). Damage output carries no stat keys; errors use the uniform {ok,error:{code,message}}.
const SPS_SOURCES = { hp: ['hp'], at: ['atk', 'at'], df: ['def', 'df'], sa: ['spa', 'sa'], sd: ['spd', 'sd'], sp: ['spe', 'sp'] };

function toShortStats(obj, includeHp) {
  const out = {};
  if (!obj || typeof obj !== 'object') return out;
  // Case-insensitive key match: AI/users routinely write Atk/HP/Spe (Title-case). The SPS_SOURCES keys
  // are lower-case, so without folding, obj['atk'] misses an 'Atk' key and the SP silently reads as 0 —
  // a 32-SP build calc'd as a 0-SP blank, with no warning (audit 2026-06-28). Fold input keys to lower.
  const lower = {};
  for (const key of Object.keys(obj)) lower[key.toLowerCase()] = obj[key];
  for (const short of Object.keys(SPS_SOURCES)) {
    if (!includeHp && short === 'hp') continue;
    for (const k of SPS_SOURCES[short]) {
      if (lower[k] != null) { out[short] = lower[k]; break; }
    }
  }
  return out;
}

function normFormat(f) {
  return String(f || '').toLowerCase().startsWith('double') ? 'Doubles' : 'Singles';
}

// A readable echo of the OFFENDING input for the error `query` field (conventions.md error shape).
// `message` (when supplied) lets the echo follow the actual fault: an unknown-Pokémon error must not
// anchor on the move (which parsed fine) — it echoes the Pokémon the engine rejected, named in the
// message — otherwise a batch caller can't see WHICH input failed (audit 2026-06-28).
function queryOf(item, message) {
  if (!item || typeof item !== 'object') return undefined;
  const monName = p => (p && (p.name || p.species || p.pokemon)) || undefined;
  if (message && /unknown pok/i.test(message)) {
    const m = /:\s*(.+?)\s*$/.exec(message);     // "Unknown Pokémon: garchomp" -> "garchomp"
    if (m) return m[1];
    return monName(item.attacker) || monName(item.defender);
  }
  return item.move || monName(item.attacker) || monName(item.defender);
}

function errorObj(message, index, query) {
  let code = 'bad_input';
  if (/unknown move/i.test(message)) code = 'unknown_move';
  else if (/unknown pok/i.test(message)) code = 'unknown_pokemon';
  const out = { ok: false };
  if (query != null) out.query = query;          // echo the offending input (conventions.md error shape)
  if (index != null) out.index = index;
  out.error = { code, message };
  return out;
}

// Expected hit count for a variable multi-hit move (design "分情况按期望"): the standard 2-5 move
// distribution (37.5% 2, 37.5% 3, 12.5% 4, 12.5% 5) has mean exactly 3.0, so default to 3 instead of
// the old min-hits (2), which underestimated damage and mis-called KOs — dangerously so on the
// them->us threat side, where fewer hits reads as "you survive" (audit 2026-06-24). Fixed-count and
// rarer ranges fall back to the rounded midpoint. A max-hit ability (Skill Link) overrides this in
// calculate(), where the attacker's ability is known.
function expectedHits(hitRange) {
  if (hitRange == null) return 1;
  if (!Array.isArray(hitRange)) return hitRange || 1;
  const lo = hitRange[0], hi = hitRange[1] ?? hitRange[0];
  if (lo === hi) return lo;
  if (lo === 2 && hi === 5) return 3;        // standard 2-5 distribution: E[hits] ~= 3.1 -> 3
  return Math.round((lo + hi) / 2);          // other variable ranges (rare): midpoint
}

// Resolve a move's hit count using attacker context: a CENTRAL estimate (move.hits, used for the
// headline damage band) plus a realistic [lo,hi] ENVELOPE (move.hitsBand) that consumers widen the
// possible/guaranteed range over. Don't report a single deceptive count — surface the spread, the
// same way the 16 damage rolls are surfaced (audit 2026-06-24). Explicit caller hits collapses both.
function resolveMultiHit(move, attacker) {
  const hr = move.hitRange;
  // Explicit caller count, or no/scalar hitRange (fixed move, or ability-driven like Parental Bond):
  // the realistic band is [hits,hits]. For Parental Bond move.hits is still 1 here and the HANDLER
  // bumps it to 2, so leave the band null -> calculate() defaults it to [final hits, final hits].
  if (move.hitsExplicit) { move.hitsBand = [move.hits, move.hits]; return; }
  if (!Array.isArray(hr)) { move.hitsBand = null; return; }   // scalar (Surging Strikes:3) / none
  const lo = hr[0], hi = hr[1] ?? hr[0];
  if (lo === hi) { move.hits = lo; move.hitsBand = [lo, hi]; return; }
  const skillLink = attacker.abilityOn !== false && attacker.ability === 'Skill Link';
  if (move.isTripleHit) {
    // Escalating per-hit BP (Triple Axel/Kick: 20/40/60). It always ATTEMPTS the max; fewer hits only
    // on an in-game miss (the calc ignores accuracy), so the headline is the full count and the
    // realistic floor is hitRange[0]. calculate() builds the envelope from the real escalating per-hit
    // damage — a linear ratio would be wrong here (that was the audit 2026-06-24 finding).
    move.hits = hi; move.hitsBand = [lo, hi]; return;
  }
  if (move.name === 'Population Bomb') {
    // Item-conditioned CENTRAL (expected) count from the per-hit accuracy distribution (NOT simulated):
    // ~5.9 hits bare, ~9.5 with Wide Lens (+10% accuracy -> 99%). Maushold is a doubles staple. The
    // realistic band is the TRUE [1,10] — low counts genuinely happen (it whiffs per hit), so the
    // envelope floor must be 1, never a fabricated 2/8 that invents a false 'guaranteed' (audit
    // 2026-06-24). Wide Lens (こうかくレンズ) is the accuracy item, NOT Scope Lens (焦点镜, crit).
    move.hits = (skillLink ? hi : attacker.item === 'Wide Lens' ? 9 : 6);
    move.hitsBand = [lo, hi];
    return;
  }
  if (skillLink) { move.hits = hi; move.hitsBand = [hi, hi]; return; }   // Skill Link -> always max
  move.hits = expectedHits(hr);
  move.hitsBand = [lo, hi];
}

// Parse the vendored engine's human KO-chance string into structured fields. The engine (ko_chance.js)
// models between-turn recovery (Sitrus/Leftovers/berries), hazards and end-of-turn chip — so for N>=2
// it is far more accurate than a static N x roll band (audit 2026-06-24, e.g. a Sitrus defender that
// survives a "static 2HKO"). Returns {text, n, guaranteed, chance_pct} or null for status/no-damage.
function parseKoChance(txt) {
  if (typeof txt !== 'string' || !txt) return null;
  // Standard capture (`s.match`) not the legacy static `RegExp.$1`: `$1` is a non-standard V8/Spider
  // Monkey extension absent from quickjs-ng, where reading it yields NaN -> a null `n`. `.match` is
  // spec-compliant and identical under Node, so both the Node and quickjs runtimes agree.
  const nOf = s => { if (/OHKO/i.test(s)) return 1; const m = s.match(/(\d+)HKO/i); return m ? +m[1] : null; };
  let g = txt.match(/guaranteed\s+(\w*HKO)/i);
  if (g) return { text: txt, n: nOf(g[1]), guaranteed: true, chance_pct: 100 };
  let c = txt.match(/([\d.]+)%\s*chance to\s+(\w*HKO)/i);
  if (c) return { text: txt, n: nOf(c[2]), guaranteed: false, chance_pct: +c[1] };
  let p = txt.match(/(\w*HKO)/i);
  if (p) return { text: txt, n: nOf(p[1]), guaranteed: false, chance_pct: null };
  return null;                                   // "No damage for you" / "It's a status move" / etc.
}

// Static-KO reliability FLAGS (audit 2026-06-24). We do NOT recompute a multi-turn trajectory — that
// crosses from calculator into simulator and has no bounded whitelist (self-buff/drop, Stamina, Sash,
// Disguise, Metronome, Knock Off, Contrary/Simple/White Herb modifiers, speed-BP moves ... all share
// the same logic basis and interact combinatorially). Instead, by INSPECTING THIS ONE SNAPSHOT, we tag
// the known effects that make the static N-hit projection unreliable, with a DIRECTION — so an AI
// reader knows to chain explicit-state snapshots or caveat. Detecting is cheap and near-complete where
// modelling is not: we don't model Contrary x Overheat, we just flag "stat-change interaction present".
// `direction` is relative to the static NHKO: 'overstates' = static is too optimistic (real KO harder),
// 'understates' = too pessimistic (real easier), 'unclear' = depends.
const _ITEM_REMOVAL_MOVES = new Set(['Knock Off', 'Thief', 'Covet', 'Trick', 'Switcheroo',
  'Bug Bite', 'Pluck', 'Incinerate', 'Corrosive Gas']);
const _SPEED_BP_MOVES = new Set(['Electro Ball', 'Gyro Ball']);
const _HP_HALVE_ABIL = new Set(['Multiscale', 'Shadow Shield']);
const _ONE_TIME_SURVIVE_ABIL = new Set(['Sturdy', 'Disguise']);
const _ONE_TIME_SURVIVE_ITEM = new Set(['Focus Sash', 'Focus Band']);
const _STAT_MOD_ABIL = new Set(['Contrary', 'Simple', 'Clear Body', 'Full Metal Body', 'White Smoke',
  'Hyper Cutter', 'Big Pecks', 'Mirror Armor', 'Defiant', 'Competitive']);

function _holdsOwnMegaStone(ctx, pokemon) {
  if (!pokemon || !pokemon.item) return false;
  const users = ctx && ctx.MEGA_STONE_USER_LOOKUP && ctx.MEGA_STONE_USER_LOOKUP[pokemon.item];
  if (!users) return /^Mega\s/.test(pokemon.name || '') && /ite(\s+[XYZ])?$/i.test(pokemon.item);
  if (Array.isArray(users)) return users.includes(pokemon.name) || /^Mega\s/.test(pokemon.name || '');
  return users === pokemon.name || pokemon.name === `Mega ${users}` || pokemon.name.startsWith(`Mega ${users} `);
}

function detectKoCaveats(ctx, attacker, defender, move) {
  const out = [];
  const add = (code, direction, cause) => out.push({ code, direction, cause });
  const dAb = defender.abilityOn === false ? '' : (defender.ability || '');
  const aAb = attacker.abilityOn === false ? '' : (attacker.ability || '');
  const ignoresDefAbil = MOLD_BREAKER_ABILITIES.has(aAb) || MOLD_BREAKER_MOVES.has(move.name);
  const effDAb = (ignoresDefAbil && dAb !== 'Shadow Shield' && dAb !== 'Prism Armor') ? '' : dAb;
  const multiHit = (move.hits || 1) > 1;
  // 1. the move's own deterministic stat change (Draco Meteor/Overheat self -SpA, Torch Song +SpA,
  //    Power-Up Punch +Atk, Acid Spray/Apple Acid target -SpD, ...). Read generically from statChange.
  const sc = (ctx.moves[move.name] || {}).statChange;            // [stat, stages, target]
  if (Array.isArray(sc) && sc[1]) {
    const stat = sc[0], stages = sc[1], self = sc[2] === 'user';
    const off = stat === 'attack' || stat === 'special attack';
    const def = stat === 'defense' || stat === 'special defense';
    if (self && off) add(stages < 0 ? 'self_offense_drop' : 'self_offense_buff',
      stages < 0 ? 'overstates' : 'understates', `${move.name}: ${stages > 0 ? '+' : ''}${stages} ${stat} on the user per use`);
    else if (!self && def) add(stages < 0 ? 'target_defense_drop' : 'target_defense_buff',
      stages < 0 ? 'understates' : 'overstates', `${move.name}: ${stages > 0 ? '+' : ''}${stages} ${stat} on the target per use`);
  }
  // 2. defender abilities that change incoming damage across hits (respecting Mold Breaker & multi-hit)
  if (effDAb === 'Stamina') add('defender_stamina', 'overstates', 'Stamina: +1 Def per hit (tankier each turn)');
  if (effDAb === 'Weak Armor' && move.category === 'Physical') add('defender_weak_armor', 'understates', 'Weak Armor: -1 Def per physical hit (softer each turn)');
  if (_HP_HALVE_ABIL.has(effDAb) && defender.curHP >= defender.maxHP) {
    add('defender_hp_halve', 'understates', `${effDAb}: halves damage ONLY at full HP — this static number over-applies it past turn 1`);
  }
  if (effDAb === 'Sturdy' && !multiHit && defender.curHP >= defender.maxHP) {
    add('defender_one_time_survive', 'overstates', 'Sturdy: survives a lethal hit once (turn-1 OHKO/2HKO claims can be wrong)');
  } else if (effDAb === 'Disguise') {
    add('defender_one_time_survive', 'overstates',
      multiHit
        ? 'Disguise: absorbs the first hit (-1/8 max HP) while remaining hits strike normally'
        : 'Disguise: survives a lethal hit once (turn-1 OHKO/2HKO claims can be wrong)');
  }
  // 3. items: one-time survive (broken through by multi-hit moves; Focus Sash requires full HP), ramp
  if (_ONE_TIME_SURVIVE_ITEM.has(defender.item)
      && !(defender.item === 'Focus Sash' && (multiHit || defender.curHP < defender.maxHP))) {
    add('defender_one_time_survive', 'overstates', `${defender.item}: survives a OHKO from full HP once`);
  }
  if (attacker.item === 'Metronome') add('attacker_ramp', 'understates', 'Metronome: damage ramps on consecutive same-move use');
  // 4. move-driven downstream change / state-dependent BP (own Mega Stones cannot be knocked off or tricked)
  if (_ITEM_REMOVAL_MOVES.has(move.name) && !_holdsOwnMegaStone(ctx, defender)) {
    add('item_removal', 'unclear', `${move.name} removes the target's item — downstream recovery/berry/Sash/Multiscale assumptions change`);
  }
  if (_SPEED_BP_MOVES.has(move.name)) add('speed_bp', 'unclear', `${move.name} BP depends on the speed ratio — changes with paralysis / speed boosts`);
  // 5. stat-change MODIFIER abilities/items — only relevant when a stat change is actually in play
  //    (Contrary flips Overheat's drop to a +2 buff; White Herb resets it). Gated to that, so a mon's
  //    Clear Body with no stat change in the matchup doesn't add noise.
  if (out.some(c => /_offense_|_defense_|stamina|weak_armor/.test(c.code))) {
    if (_STAT_MOD_ABIL.has(aAb)) add('stat_change_modifier', 'unclear', `attacker ${aAb} can alter how those stat changes apply`);
    if (_STAT_MOD_ABIL.has(dAb)) add('stat_change_modifier', 'unclear', `defender ${dAb} can alter how those stat changes apply`);
    if (attacker.item === 'White Herb' || defender.item === 'White Herb') add('white_herb', 'unclear', 'White Herb resets a stat drop once');
  }
  return out.length ? out : null;
}

// Guaranteed critical-hit mechanics (Gen 6-10 / Champions) beyond move_data's static `alwaysCrit`:
// Merciless against a poisoned/badly-poisoned target, and deterministic crit stage >= +3 (1/1 rate).
// Explicit caller `isCrit` (true or false) always takes precedence, matching `alwaysCrit` in moveDetails().
const HIGH_CRIT_MOVES = new Set([
  'Aeroblast', 'Air Cutter', 'Aqua Cutter', 'Attack Order', 'Blaze Kick', 'Crabhammer',
  'Cross Chop', 'Cross Poison', 'Drill Run', 'Esper Wing', 'Ivy Cudgel', 'Karate Chop',
  'Leaf Blade', 'Night Slash', 'Poison Tail', 'Psycho Cut', 'Razor Leaf', 'Razor Wind',
  'Shadow Claw', 'Sky Attack', 'Slash', 'Snipe Shot', 'Spacial Rend', 'Stone Edge',
  'Triple Arrows',
]);
const LEEK_USERS = new Set(["Farfetch'd", "Farfetch'd-Galar", "Sirfetch'd"]);
// Gen 9 / Champions moves with flags.minimize: sure-hit + 2x final-damage chainMod (0x2000) vs a Minimized target.
const MINIMIZE_DOUBLE_MOVES = new Set([
  'Body Slam', 'Dragon Rush', 'Flying Press', 'Heat Crash', 'Heavy Slam',
  'Malicious Moonsault', 'Steamroller', 'Stomp', 'Supercell Slam',
]);
const DIG_DOUBLE_MOVES = new Set(['Earthquake', 'Magnitude']);
const DIVE_DOUBLE_MOVES = new Set(['Surf', 'Whirlpool']);
const FLY_DOUBLE_MOVES = new Set(['Gust', 'Twister']);
const MOLD_BREAKER_ABILITIES = new Set(['Mold Breaker', 'Turboblaze', 'Teravolt']);
const MOLD_BREAKER_MOVES = new Set(['Moongeist Beam', 'Sunsteel Strike', 'Photon Geyser']);

function resolveDeterministicCrit(move, attacker, defender, attackerSide) {
  if (move.critExplicit || move.isCrit || move.category === 'Status') return;
  const aAb = attacker.abilityOn === false ? '' : (attacker.ability || '');
  if (aAb === 'Merciless' && (defender.status === 'Poisoned' || defender.status === 'Badly Poisoned')) {
    move.isCrit = true;
    return;
  }
  let stage = 0;
  if (HIGH_CRIT_MOVES.has(move.name)) stage += 1;
  if (aAb === 'Super Luck') stage += 1;
  if (attacker.item === 'Scope Lens' || attacker.item === 'Razor Claw') stage += 1;
  if ((attacker.item === 'Leek' || attacker.item === 'Stick') && LEEK_USERS.has(attacker.name)) stage += 2;
  if (attackerSide && attackerSide.isFocusEnergy) stage += 2;
  if (attackerSide && attackerSide.isLaserFocus) stage += 3;
  if (attackerSide && attackerSide.isDragonCheer) stage += (attacker.hasType('Dragon') ? 2 : 1);
  if (stage >= 3) move.isCrit = true;
}

const STATUS_ALIASES = {
  healthy: 'Healthy', none: 'Healthy', normal: 'Healthy', '健康': 'Healthy', '正常': 'Healthy', '无异常': 'Healthy', '無異常': 'Healthy', '通常': 'Healthy',
  burned: 'Burned', burn: 'Burned', brn: 'Burned', '灼伤': 'Burned', '灼傷': 'Burned', '烧伤': 'Burned', '燒傷': 'Burned', '灼伤状态': 'Burned', '烧伤状态': 'Burned', 'やけど': 'Burned', 'やけど状態': 'Burned', '火傷': 'Burned',
  paralyzed: 'Paralyzed', paralyze: 'Paralyzed', paralysis: 'Paralyzed', par: 'Paralyzed', '麻痹': 'Paralyzed', '麻痺': 'Paralyzed', '麻痹状态': 'Paralyzed', 'まひ': 'Paralyzed', 'まひ状態': 'Paralyzed',
  badlypoisoned: 'Badly Poisoned', toxic: 'Badly Poisoned', tox: 'Badly Poisoned', badpoison: 'Badly Poisoned', '剧毒': 'Badly Poisoned', '劇毒': 'Badly Poisoned', '剧毒状态': 'Badly Poisoned', '劇毒狀態': 'Badly Poisoned', '猛毒': 'Badly Poisoned', 'もうどく': 'Badly Poisoned', 'もうどく状態': 'Badly Poisoned',
  poisoned: 'Poisoned', poison: 'Poisoned', psn: 'Poisoned', '中毒': 'Poisoned', '中毒状态': 'Poisoned', '中毒狀態': 'Poisoned', '毒状态': 'Poisoned', '毒狀態': 'Poisoned', 'どく': 'Poisoned', 'どく状態': 'Poisoned', '毒状態': 'Poisoned',
  asleep: 'Asleep', sleep: 'Asleep', slp: 'Asleep', '睡眠': 'Asleep', '睡眠状态': 'Asleep', '睡着': 'Asleep', 'ねむり': 'Asleep', 'ねむり状態': 'Asleep', '眠り': 'Asleep',
  frozen: 'Frozen', freeze: 'Frozen', frz: 'Frozen', '冰冻': 'Frozen', '冰凍': 'Frozen', '冰冻状态': 'Frozen', '冻住': 'Frozen', 'こおり状態': 'Frozen', '氷状態': 'Frozen',
};

function normalizeStatus(raw) {
  if (raw == null || String(raw).trim() === '') return 'Healthy';
  const key = String(raw).normalize('NFKC').trim().toLowerCase().replace(/[\s_\-./]+/g, '');
  const hit = STATUS_ALIASES[key];
  if (!hit) throw new Error(`Unsupported status: ${raw}`);
  return hit;
}

const PRESET_TABLE = {
  max_spa: { sps: { sa: 32 }, up: 'sa' },
  full_spa: { sps: { sa: 32 } },
  max_atk: { sps: { at: 32 }, up: 'at' },
  full_atk: { sps: { at: 32 } },
  max_phys_bulk: { sps: { hp: 32, df: 32 }, up: 'df' },
  full_phys_bulk: { sps: { hp: 32, df: 32 } },
  max_spec_bulk: { sps: { hp: 32, sd: 32 }, up: 'sd' },
  full_spec_bulk: { sps: { hp: 32, sd: 32 } },
  full_hp: { sps: { hp: 32 } },
  max_def: { sps: { df: 32 }, up: 'df' },
  full_def: { sps: { df: 32 } },
  max_spd: { sps: { sd: 32 }, up: 'sd' },
  full_spd: { sps: { sd: 32 } },
  fastest: { sps: { sp: 32 }, up: 'sp' },
  full_spe: { sps: { sp: 32 } },
  min_spe: { sps: { sp: 0 }, down: 'sp' },
  uninvested: { sps: { hp: 0, at: 0, df: 0, sa: 0, sd: 0, sp: 0 }, uninvested: true },
};

const PRESET_ALIASES = {
  maxspa: 'max_spa', maxspatk: 'max_spa', maxspecialattack: 'max_spa', '252+spa': 'max_spa', '32+spa': 'max_spa', '极限特攻': 'max_spa', '極限特攻': 'max_spa', '特攻极限': 'max_spa', '特攻極限': 'max_spa', '特攻特化': 'max_spa', 'c特化': 'max_spa', '特化c': 'max_spa',
  fullspa: 'full_spa', fullspatk: 'full_spa', '252spa': 'full_spa', '32spa': 'full_spa', '满特攻': 'full_spa', '滿特攻': 'full_spa', '准特攻': 'full_spa', '準特攻': 'full_spa', '满c': 'full_spa', '滿c': 'full_spa', c252: 'full_spa', c32: 'full_spa', 'cぶっぱ': 'full_spa', 'c振り': 'full_spa',
  maxatk: 'max_atk', maxattack: 'max_atk', '252+atk': 'max_atk', '32+atk': 'max_atk', '极限物攻': 'max_atk', '極限物攻': 'max_atk', '物攻极限': 'max_atk', '物攻極限': 'max_atk', '极限攻击': 'max_atk', '極限攻擊': 'max_atk', '极限攻': 'max_atk', '極限攻': 'max_atk', '物攻特化': 'max_atk', '攻击特化': 'max_atk', 'a特化': 'max_atk', '特化a': 'max_atk',
  fullatk: 'full_atk', fullattack: 'full_atk', '252atk': 'full_atk', '32atk': 'full_atk', '满物攻': 'full_atk', '滿物攻': 'full_atk', '满攻击': 'full_atk', '滿攻擊': 'full_atk', '满攻': 'full_atk', '滿攻': 'full_atk', '准物攻': 'full_atk', '准攻': 'full_atk', '满a': 'full_atk', '滿a': 'full_atk', a252: 'full_atk', a32: 'full_atk', 'aぶっぱ': 'full_atk', 'a振り': 'full_atk',
  maxphysbulk: 'max_phys_bulk', maxphysicalbulk: 'max_phys_bulk', 'hb+': 'max_phys_bulk', '极限物耐': 'max_phys_bulk', '極限物耐': 'max_phys_bulk', '物耐极限': 'max_phys_bulk', '物耐特化': 'max_phys_bulk', 'hb特化': 'max_phys_bulk', '特化hb': 'max_phys_bulk',
  fullphysbulk: 'full_phys_bulk', fullphysicalbulk: 'full_phys_bulk', hb: 'full_phys_bulk', hb252: 'full_phys_bulk', hb32: 'full_phys_bulk', '满物耐': 'full_phys_bulk', '滿物耐': 'full_phys_bulk',
  maxspecbulk: 'max_spec_bulk', maxspecialbulk: 'max_spec_bulk', 'hd+': 'max_spec_bulk', '极限特耐': 'max_spec_bulk', '極限特耐': 'max_spec_bulk', '特耐极限': 'max_spec_bulk', '特耐特化': 'max_spec_bulk', 'hd特化': 'max_spec_bulk', '特化hd': 'max_spec_bulk',
  fullspecbulk: 'full_spec_bulk', fullspecialbulk: 'full_spec_bulk', hd: 'full_spec_bulk', hd252: 'full_spec_bulk', hd32: 'full_spec_bulk', '满特耐': 'full_spec_bulk', '滿特耐': 'full_spec_bulk',
  fullhp: 'full_hp', maxhp: 'full_hp', '252hp': 'full_hp', '32hp': 'full_hp', '满hp': 'full_hp', '滿hp': 'full_hp', '极限hp': 'full_hp', '满血': 'full_hp', '满体力': 'full_hp', h252: 'full_hp', h32: 'full_hp', 'hぶっぱ': 'full_hp', 'h振り': 'full_hp',
  maxdef: 'max_def', maxdefense: 'max_def', '252+def': 'max_def', '32+def': 'max_def', '极限物防': 'max_def', '极限防御': 'max_def', '物防极限': 'max_def', '物防特化': 'max_def', 'b特化': 'max_def', '特化b': 'max_def',
  fulldef: 'full_def', fulldefense: 'full_def', '252def': 'full_def', '32def': 'full_def', '满物防': 'full_def', '满防御': 'full_def', '满防': 'full_def', b252: 'full_def', b32: 'full_def',
  maxspd: 'max_spd', maxspdef: 'max_spd', maxspecialdefense: 'max_spd', '252+spd': 'max_spd', '32+spd': 'max_spd', '极限特防': 'max_spd', '特防极限': 'max_spd', '特防特化': 'max_spd', 'd特化': 'max_spd', '特化d': 'max_spd',
  fullspd: 'full_spd', fullspdef: 'full_spd', '252spd': 'full_spd', '32spd': 'full_spd', '满特防': 'full_spd', d252: 'full_spd', d32: 'full_spd',
  fastest: 'fastest', maxspe: 'fastest', maxspeed: 'fastest', '252+spe': 'fastest', '32+spe': 'fastest', '最速': 'fastest', '极限速度': 'fastest', '速度极限': 'fastest', '极限速': 'fastest', '速度特化': 'fastest', 's特化': 'fastest', '特化s': 'fastest',
  fullspe: 'full_spe', fullspeed: 'full_spe', '252spe': 'full_spe', '32spe': 'full_spe', '准速': 'full_spe', '準速': 'full_spe', '满速': 'full_spe', '滿速': 'full_spe', '满速度': 'full_spe', s252: 'full_spe', s32: 'full_spe',
  minspe: 'min_spe', minspeed: 'min_spe', '0-spe': 'min_spe', '极限低速': 'min_spe', '極限低速': 'min_spe', '底速': 'min_spe', '最慢': 'min_spe', '最遅': 'min_spe',
  uninvested: 'uninvested', blank: 'uninvested', '0ev': 'uninvested', '0evs': 'uninvested', '0sp': 'uninvested', '0sps': 'uninvested', zeroev: 'uninvested', zeroevs: 'uninvested', zerosp: 'uninvested', '0努力': 'uninvested', '0努力值': 'uninvested', '零努力': 'uninvested', '零努力值': 'uninvested', '无努力': 'uninvested', '無努力': 'uninvested', '无努力值': 'uninvested', '無努力值': 'uninvested', '零sp': 'uninvested', '无sp': 'uninvested', '無sp': 'uninvested', '无振': 'uninvested', '無振': 'uninvested', '無振り': 'uninvested', '白板': 'uninvested', '无投入': 'uninvested',
};

const NATURE_FROM_SHORT_MODS = {
  'at:sa': 'Adamant', 'at:sp': 'Brave', 'at:df': 'Lonely', 'at:sd': 'Naughty',
  'df:at': 'Bold', 'df:sa': 'Impish', 'df:sd': 'Lax', 'df:sp': 'Relaxed',
  'sa:at': 'Modest', 'sa:df': 'Mild', 'sa:sp': 'Quiet', 'sa:sd': 'Rash',
  'sd:at': 'Calm', 'sd:df': 'Gentle', 'sd:sp': 'Sassy', 'sd:sa': 'Careful',
  'sp:at': 'Timid', 'sp:df': 'Hasty', 'sp:sa': 'Jolly', 'sp:sd': 'Naive',
};

function evToSp(ev) {
  const n = Number(ev);
  if (!Number.isInteger(n) || n < 0 || n > 252) throw new Error(`Invalid EV value: ${ev}`);
  return n < 4 ? 0 : Math.min(32, Math.floor((n - 4) / 8) + 1);
}

function expandPresetShort(rawPreset) {
  const norm = s => String(s || '').normalize('NFKC').trim().toLowerCase().replace(/[\s_\-./]+/g, '');
  let tokens;
  if (typeof rawPreset === 'string') {
    tokens = PRESET_ALIASES[norm(rawPreset)] ? [rawPreset] : rawPreset.split(/[,+/、，＋]+/).map(t => t.trim()).filter(Boolean);
  } else if (Array.isArray(rawPreset) && rawPreset.length) {
    tokens = rawPreset.map(t => String(t || '').trim()).filter(Boolean);
  } else {
    throw new Error(`Invalid preset: ${rawPreset}`);
  }
  if (!tokens.length) throw new Error('Preset cannot be empty');
  const sps = { hp: 0, at: 0, df: 0, sa: 0, sd: 0, sp: 0 };
  let up = null, down = null, uninvested = false;
  for (const tok of tokens) {
    const id = PRESET_ALIASES[norm(tok)];
    if (!id) throw new Error(`Unknown preset: ${tok}`);
    const def = PRESET_TABLE[id];
    if (def.uninvested) {
      uninvested = true;
      for (const k of Object.keys(sps)) sps[k] = 0;
    } else {
      Object.assign(sps, def.sps);
    }
    if (def.up) {
      if (up && up !== def.up) throw new Error(`Conflicting +nature presets: ${up} vs ${def.up}`);
      up = def.up;
    }
    if (def.down) {
      if (down && down !== def.down) throw new Error(`Conflicting -nature presets: ${down} vs ${def.down}`);
      down = def.down;
    }
  }
  if (up === 'sp' && down === 'sp') throw new Error('Cannot combine fastest and min_spe presets');
  const total = Object.values(sps).reduce((a, b) => a + b, 0);
  if (total > 66) throw new Error(`Preset SP total ${total} exceeds 66`);
  let nature = null;
  if (up && down) nature = NATURE_FROM_SHORT_MODS[`${up}:${down}`] || 'Serious';
  else if (up === 'at') nature = 'Adamant';
  else if (up === 'sa') nature = 'Modest';
  else if (up === 'df') nature = (sps.at > 0 && sps.sa === 0) ? 'Impish' : 'Bold';
  else if (up === 'sd') nature = (sps.at > 0 && sps.sa === 0) ? 'Careful' : 'Calm';
  else if (up === 'sp') nature = (sps.sa > sps.at) ? 'Timid' : 'Jolly';
  else if (down === 'sp') nature = (sps.sa > sps.at) ? 'Quiet' : 'Brave';
  else if (uninvested) nature = 'Serious';
  return { sps, nature };
}

function normalizeCombatantInput(input) {
  if (!input || typeof input !== 'object') return input;
  const out = Object.assign({}, input);
  if (out.name == null && (out.species != null || out.pokemon != null)) {
    out.name = out.species != null ? out.species : out.pokemon;
  }
  if (!out.sps && out.spread && typeof out.spread === 'object') {
    out.sps = out.spread;
  }
  let baseSps = null;
  let presetNature = null;
  if (out.preset != null && out.preset !== '') {
    const expanded = expandPresetShort(out.preset);
    baseSps = expanded.sps;
    presetNature = expanded.nature;
  }
  if (out.evs && typeof out.evs === 'object' && !out.sps) {
    const rawEvs = toShortStats(out.evs, true);
    const evSum = Object.values(rawEvs).reduce((a, b) => a + Number(b || 0), 0);
    if (evSum > 510) throw new Error(`EV total ${evSum} exceeds 510`);
    const converted = {};
    for (const [k, v] of Object.entries(rawEvs)) converted[k] = evToSp(v);
    out.sps = baseSps ? Object.assign({}, baseSps, converted) : converted;
  } else if (out.sps && typeof out.sps === 'object') {
    const rawSps = toShortStats(out.sps, true);
    const vals = Object.values(rawSps);
    // Automatic 252-system EV fallback when any passed sps stat exceeds Champions' 0..32 SP cap.
    if (vals.some(v => typeof v === 'number' && v > 32)) {
      const evSum = vals.reduce((a, b) => a + Number(b || 0), 0);
      if (evSum > 510) throw new Error(`EV total ${evSum} exceeds 510`);
      const converted = {};
      for (const [k, v] of Object.entries(rawSps)) converted[k] = evToSp(v);
      out.sps = baseSps ? Object.assign({}, baseSps, converted) : converted;
    } else if (baseSps) {
      out.sps = Object.assign({}, baseSps, rawSps);
    }
  } else if (baseSps) {
    out.sps = baseSps;
  }
  if (!out.nature && presetNature) out.nature = presetNature;
  else if (!out.nature && baseSps) out.nature = 'Serious';
  if (out.status !== undefined) out.status = normalizeStatus(out.status);
  return out;
}

function moveDetails(name, ctx, overrides = {}) {
  const base = ctx.moves[name];
  if (!base) throw new Error(`Unknown move: ${name}`);
  return Object.assign({}, base, {
    name,
    bp: overrides.power ?? overrides.bp ?? base.bp ?? 0,
    type: overrides.type ?? base.type,
    category: overrides.category ?? base.category,
    isCrit: overrides.isCrit !== undefined ? !!overrides.isCrit : !!base.alwaysCrit,
    critExplicit: overrides.isCrit !== undefined,
    // Spread moves take the 0.75x doubles reduction ONLY while they actually hit two targets. A
    // spread move aimed at a lone opponent (partner fainted / not yet sent out, or redirected) keeps
    // full power, and the engine gates that reduction on move.isSpread alone — so the caller needs a
    // per-call override. Switching `field.format` instead is NOT equivalent: it would also drop the
    // doubles screen multiplier from 2/3 back to 1/2. Conditional spread (Expanding Force in Psychic
    // Terrain, Tera Starstorm) is re-asserted inside the handler and correctly ignores this: those
    // genuinely cannot be aimed at a single target.
    isSpread: overrides.isSpread !== undefined ? !!overrides.isSpread : !!base.isSpread,
    isZ: false,
    hits: overrides.hits ?? expectedHits(base.hitRange),
    hitRange: base.hitRange ?? null,          // kept so calculate() can apply a max-hit ability
    hitsExplicit: overrides.hits != null,     // an explicit caller count wins over ability adjustment
    isDouble: 0,
    combinePledge: 0,
    timesAffected: overrides.timesAffected || 0,
    usedOppMoveIndex: 0,
    getsStellarBoost: false,
    isPlusMove: false,
  });
}

// Abilities the NCP UI ships toggled OFF (script_res/ap_calc.js ABILITY_TOGGLE_OFF, gen >= 9): each
// needs a trigger that a single damage frame cannot see, so "on" is a caller decision, not a default.
const ABILITY_TOGGLE_OFF = new Set(['Flash Fire', 'Plus', 'Minus', 'Trace', 'Stakeout', 'Sand Spit',
                                    'Battle Bond', 'Electromorphosis', 'Wind Power', 'Seed Sower']);

// Champions Dex canonical spellings that differ from vendored POKEDEX_CHAMPIONS keys (kept as
// lookup aliases instead of extra ctx.pokedex keys so speedTable does not emit duplicate rows).
const POKEDEX_ALIASES = {
  'Toxtricity-Low Key': 'Toxtricity-Low-Key',
};

function lookupPokedex(ctx, name) {
  if (!name || !ctx || !ctx.pokedex) return undefined;
  if (Object.prototype.hasOwnProperty.call(ctx.pokedex, name)) return ctx.pokedex[name];
  const alias = POKEDEX_ALIASES[name];
  return alias && Object.prototype.hasOwnProperty.call(ctx.pokedex, alias) ? ctx.pokedex[alias] : undefined;
}

function buildPokemon(rawInput, ctx) {
  const input = normalizeCombatantInput(rawInput);
  const name = input.name;
  const dex = lookupPokedex(ctx, name);
  if (!dex) throw new Error(`Unknown Pokémon: ${name}`);
  const sps = Object.assign({ hp: 0, at: 0, df: 0, sa: 0, sd: 0, sp: 0 }, toShortStats(input.sps, true));
  const boosts = Object.assign({ at: 0, df: 0, sa: 0, sd: 0, sp: 0 }, toShortStats(input.boosts, false));
  const rawStats = {
    at: champStat(dex.bs.at, sps.at, input.nature, 'at', ctx),
    df: champStat(dex.bs.df, sps.df, input.nature, 'df', ctx),
    sa: champStat(dex.bs.sa, sps.sa, input.nature, 'sa', ctx),
    sd: champStat(dex.bs.sd, sps.sd, input.nature, 'sd', ctx),
    sp: champStat(dex.bs.sp, sps.sp, input.nature, 'sp', ctx),
  };
  const maxHP = champHP(dex.bs.hp, sps.hp);
  const rawCurHp = input.curHP ?? input.cur_hp;
  const rawCurHpPct = input.curHpPct ?? input.cur_hp_pct;
  let curHP = maxHP;
  if (typeof rawCurHp === 'number' && Number.isFinite(rawCurHp) && rawCurHp > 0) {
    curHP = Math.max(1, Math.min(maxHP, Math.floor(rawCurHp)));
  } else if (typeof rawCurHpPct === 'number' && Number.isFinite(rawCurHpPct) && rawCurHpPct > 0) {
    curHP = rawCurHpPct === 33
      ? Math.max(1, Math.floor(maxHP / 3))
      : Math.max(1, Math.min(maxHP, Math.floor(maxHP * rawCurHpPct / 100)));
  }
  const rawAbilityOn = input.abilityOn !== undefined ? input.abilityOn : input.ability_on;
  const resolvedAbility = input.ability !== undefined ? input.ability : (dex.ab || '');
  const moves = (input.moves || ['(No Move)', '(No Move)', '(No Move)', '(No Move)'])
    .slice(0, 4)
    .map(m => typeof m === 'string' ? moveDetails(m, ctx) : moveDetails(m.name, ctx, m));
  while (moves.length < 4) moves.push(moveDetails('(No Move)', ctx));
  return {
    name,
    type1: input.type1 || dex.t1,
    type2: input.type2 || dex.t2,
    tera_type: input.teraType || input.type1 || dex.t1,
    level: 50,
    maxHP,
    curHP,
    HPSPs: sps.hp,
    HPEVs: sps.hp,
    HPIVs: 31,
    HPraw: maxHP,
    isDynamax: false,
    gmax_factor: false,
    isTerastalize: !!input.tera,
    rawStats,
    boosts,
    stats: Object.assign({}, rawStats),
    sps,
    evs: sps,
    ivs: { hp: 31, at: 31, df: 31, sa: 31, sd: 31, sp: 31 },
    nature: input.nature || 'Serious',
    ability: resolvedAbility,
    abilityOn: rawAbilityOn !== undefined
      ? !!rawAbilityOn
      : !ABILITY_TOGGLE_OFF.has(resolvedAbility),
    supremeOverlord: input.supremeOverlord ?? input.supreme_overlord ?? 0,
    rivalryGender: '',
    highestStat: input.highestStat ?? -1,
    item: input.item || '',
    status: input.status || 'Healthy',
    toxicCounter: 0,
    moves,
    glaiveRushMod: !!(input.glaiveRush || input.glaive_rush || input.glaiveRushMod),
    weight: input.weight || dex.w || 0,
    canEvolve: !!dex.canEvolve,
    isMinimized: !!(input.minimized || input.isMinimized),
    isDigging: !!(input.digging || input.isDigging),
    isDiving: !!(input.diving || input.isDiving),
    isFlyingSemi: !!(input.flying || input.isFlying),
    isTransformed: false,
    hasType(type) { return this.type1 === type || this.type2 === type || (this.isTerastalize && this.tera_type === type); },
  };
}

function side(rawInput = {}, shared = {}) {
  // Canonical contract uses snake_case side flags (helping_hand / light_screen / aurora_veil); accept
  // those AND the legacy camelCase by folding snake_case keys to camelCase before reading (audit 2026-06-23).
  const input = {};
  for (const [k, v] of Object.entries(rawInput)) {
    input[k] = v;
    const camel = k.replace(/_([a-z])/g, (_, c) => c.toUpperCase());
    if (camel !== k && !(camel in rawInput)) input[camel] = v;
  }
  return {
    format: shared.format || 'Singles',
    terrain: shared.terrain || '',
    weather: shared.weather || '',
    isGravity: !!shared.gravity,
    isReflect: !!input.reflect,
    isLightScreen: !!input.lightScreen,
    isAuroraVeil: !!input.auroraVeil,
    isForesight: !!input.foresight,
    isHelpingHand: !!input.helpingHand,
    isFriendGuard: !!input.friendGuard,
    isBattery: !!input.battery,
    isPowerSpot: !!input.powerSpot,
    isSteelySpirit: !!input.steelySpirit,
    isFlowerGiftAtk: !!input.flowerGiftAtk,
    isFlowerGiftSpD: !!input.flowerGiftSpD,
    isTailwind: !!input.tailwind,
    isSwamp: !!input.swamp,
    isSeaFire: !!input.seaFire,
    isRedItem: !!input.redItem,
    isBlueItem: !!input.blueItem,
    isCharge: !!input.charge,
    isFocusEnergy: !!input.focusEnergy,
    isLaserFocus: !!input.laserFocus,
    isDragonCheer: !!input.dragonCheer,
    spikes: input.spikes || 0,
    steelsurge: !!input.steelsurge,
    vinelash: !!input.vinelash,
    wildfire: !!input.wildfire,
    cannonade: !!input.cannonade,
    volcalith: !!input.volcalith,
    isSR: !!input.stealthRock,
    isSeeded: !!input.seeded,
    isProtected: !!input.protect,
    isNeutralizingGas: false,
    isGMaxField: false,
    isSaltCure: false,
  };
}

function field(input = {}) {
  const shared = {
    format: normFormat(input.format),
    terrain: input.terrain || '',
    weather: input.weather || '',
    gravity: !!input.gravity,
  };
  const sides = [side(input.attackerSide, shared), side(input.defenderSide, shared)];
  return {
    format: normFormat(input.format),
    weather: input.weather || '',
    terrain: input.terrain || '',
    isGravity: !!input.gravity,
    isForesight: !!input.foresight,
    isMagicRoom: !!(input.magicRoom || input.magic_room || input.isMagicRoom),
    isWonderRoom: !!(input.wonderRoom || input.wonder_room || input.isWonderRoom),
    isBeadsOfRuin: !!(input.beadsOfRuin || input.beads_of_ruin || input.isBeadsOfRuin),
    isSwordOfRuin: !!(input.swordOfRuin || input.sword_of_ruin || input.isSwordOfRuin),
    isTabletsOfRuin: !!(input.tabletsOfRuin || input.tablets_of_ruin || input.isTabletsOfRuin),
    isVesselOfRuin: !!(input.vesselOfRuin || input.vessel_of_ruin || input.isVesselOfRuin),
    clearWeather() {
      this.weather = '';
      for (const s of sides) s.weather = '';
    },
    getWeather() { return this.weather; },
    getTerrain() { return this.terrain; },
    getNeutralGas() { return false; },
    getTailwind(i) { return sides[i]?.isTailwind || false; },
    getSwamp(i) { return sides[i]?.isSwamp || false; },
    getSide(i) { return sides[i] || side(); },
  };
}

// Upstream runs CALCULATE_ALL_MOVES_SV before dispatching to GET_DAMAGE_HANDLER, and that wrapper --
// not the handler -- is where a Pokemon's on-field state is resolved: copied abilities, suppressed
// weather, terrain seeds, paradox boosts, weight modifiers and so on. It is jQuery-bound (it writes
// speed back into the page), so we call the handler directly and have to reproduce the state part
// ourselves. Skipping it silently dropped every effect below from the damage numbers.
function applySwitchInState(attacker, defender, f, ctx, switchInDrops) {
  const terrain = f.getTerrain(), weather = f.getWeather();
  ctx.checkTrace(attacker, defender);
  ctx.checkTrace(defender, attacker);
  ctx.checkNeutralGas(attacker, defender, f.getNeutralGas());
  // Air Lock / Cloud Nine clear the weather for BOTH sides, so this has to precede every weather read.
  ctx.checkAirLock(attacker, f);
  ctx.checkAirLock(defender, f);
  const activeWeather = f.getWeather();
  ctx.checkForecast(attacker, activeWeather);
  ctx.checkForecast(defender, activeWeather);
  ctx.checkMimicry(attacker, terrain);
  ctx.checkMimicry(defender, terrain);
  ctx.checkTerastal(attacker);
  ctx.checkTerastal(defender);
  ctx.checkKlutz(attacker);
  ctx.checkKlutz(defender);
  ctx.checkParadoxAbilities(attacker, terrain, activeWeather);
  ctx.checkParadoxAbilities(defender, terrain, activeWeather);
  ctx.checkSeeds(attacker, terrain);
  ctx.checkSeeds(defender, terrain);
  ctx.checkSwordShield(attacker);
  ctx.checkSwordShield(defender);
  ctx.checkWindRider(attacker, f.getTailwind(0));
  ctx.checkWindRider(defender, f.getTailwind(1));
  // Intimidate and Supersweet Syrup are the only two that move the OPPONENT's stat stages, so a caller
  // that already encodes the drop in `boosts` (the team skill's Intimidate lane does) turns them off.
  if (switchInDrops) {
    ctx.checkIntimidate(attacker, defender);
    ctx.checkIntimidate(defender, attacker);
    ctx.checkSupersweetSyrup(attacker, defender);
    ctx.checkSupersweetSyrup(defender, attacker);
  }
  ctx.checkDownload(attacker, defender);
  ctx.checkDownload(defender, attacker);
  ctx.checkEmbodyAspect(attacker);
  ctx.checkEmbodyAspect(defender);
  ctx.checkBattleBond(attacker);
  ctx.checkBattleBond(defender);
}

function calculate(input, ctx) {
  // ctx (the loaded calculator: pokedex/moves/type data + handlers) is reusable across calcs.
  // Loading it parses ~15 data files and dominates per-call cost, so batch mode loads it ONCE
  // and threads it through here; a single call still loads its own on demand.
  ctx = ctx || loadCalculator();
  const attacker = buildPokemon(input.attacker, ctx);
  const defender = buildPokemon(input.defender, ctx);
  const f = field(input.field || {});
  const moveName = input.move || attacker.moves[0].name;
  const switchInDrops = (input.switch_in_drops ?? input.switchInDrops) !== false;
  applySwitchInState(attacker, defender, f, ctx, switchInDrops);
  const rawMoveOverrides = input.move_overrides || input.moveOverrides;
  const moveOverrideObj = (rawMoveOverrides && typeof rawMoveOverrides === 'object' && !Array.isArray(rawMoveOverrides))
    ? (rawMoveOverrides[moveName] && typeof rawMoveOverrides[moveName] === 'object' ? rawMoveOverrides[moveName] : rawMoveOverrides)
    : undefined;
  let move = attacker.moves.find(m => m.name === moveName);
  if (move && moveOverrideObj) {
    move = moveDetails(moveName, ctx, Object.assign({}, move, moveOverrideObj));
  } else if (!move) {
    move = moveDetails(moveName, ctx, moveOverrideObj);
  }
  if (!move.critExplicit && (input.crit !== undefined || input.isCrit !== undefined)) {
    move.isCrit = !!(input.crit ?? input.isCrit);
    move.critExplicit = true;
  }
  resolveMultiHit(move, attacker);   // after the preamble: Skill Link may have arrived through Trace   // sets move.hits (central) + move.hitsBand ([lo,hi] envelope)
  resolveDeterministicCrit(move, attacker, defender, f.getSide(0));
  // GET_DAMAGE_HANDLER expects stats to already carry stat-stage boosts — the upstream UI applies
  // them in CALCULATE_ALL_MOVES_SV before dispatching, which we bypass by calling the handler
  // directly. Replicate that here so boosts (Swords Dance, Choice... -1, etc.) actually affect damage.
  const applyBoosts = (p) => {
    const s = Object.assign({}, p.rawStats);
    // Speed ('sp') is included so speed-stage boosts feed the speed-ratio variable-BP moves
    // (Electro Ball: faster = stronger; Gyro Ball: slower = stronger). Without it those moves were
    // computed off bare Speed regardless of Agility/Icy Wind/etc. (audit 2026-06-24). Every other
    // move ignores Speed in the damage formula, so this only affects Electro/Gyro BP.
    for (const k of ['at', 'df', 'sa', 'sd', 'sp']) {
      if (p.boosts && p.boosts[k]) s[k] = ctx.getModifiedStat(p.rawStats[k], p.boosts[k]);
    }
    p.stats = s;
  };
  applyBoosts(attacker);
  applyBoosts(defender);
  // Upstream resolves these AFTER the stats exist: the paradox abilities pick their highest stat from
  // the boosted spread, and the speed-ratio moves need the item/field/status-modified Speed.
  for (const [p, i] of [[attacker, 0], [defender, 1]]) {
    if (typeof p.highestStat === 'number') ctx.setHighestStat(p, i);
    p.stats.sp = ctx.getFinalSpeed(p, f.getWeather(), f.getTailwind(i), f.getSwamp(i), f.getTerrain());
  }
  // Auras are field-wide ability effects the UI gates behind checkboxes; headless, activate them from
  // the on-field abilities so e.g. an attacking Fairy Aura mon gets the 1.33x on its Fairy moves.
  if (ctx._auraState) {
    ctx._auraState.auras.clear();
    ctx._auraState.auraBreak = false;
    ctx._auraState.ruins.clear();
    if (f.isTabletsOfRuin) ctx._auraState.ruins.add('tablets');
    if (f.isVesselOfRuin) ctx._auraState.ruins.add('vessel');
    if (f.isSwordOfRuin) ctx._auraState.ruins.add('sword');
    if (f.isBeadsOfRuin) ctx._auraState.ruins.add('beads');
    for (const p of [attacker, defender]) {
      if (p.abilityOn === false || !p.ability) continue;
      if (p.ability === 'Aura Break') ctx._auraState.auraBreak = true;
      else if (p.ability.endsWith(' Aura')) ctx._auraState.auras.add(p.ability.slice(0, -5).toLowerCase());
      else if (p.ability.endsWith(' of Ruin')) ctx._auraState.ruins.add(p.ability.slice(0, -8).toLowerCase());
    }
  }
  // The handler reads BOTH offensive (Helping Hand / Battery / ...) and defensive (Reflect /
  // Light Screen / ...) flags off the single side it receives. Offensive flags belong to the
  // attacker's side and defensive ones to the defender's, so merge them: defender side as the base
  // (defensive + shared weather/terrain), with the attacker side's offensive flags overlaid.
  const OFFENSIVE_SIDE_FLAGS = ['isHelpingHand', 'isBattery', 'isPowerSpot', 'isSteelySpirit',
                                'isFlowerGiftAtk', 'isCharge', 'isFocusEnergy', 'isLaserFocus',
                                'isDragonCheer', 'isRedItem', 'isBlueItem'];
  const attackerSide = f.getSide(0);
  const handlerSide = Object.assign({}, f.getSide(1));
  for (const k of OFFENSIVE_SIDE_FLAGS) handlerSide[k] = attackerSide[k];
  // Infiltrator ignores the DEFENDER's screens, and the weight abilities/items feed the weight-based
  // base powers (Heavy Slam / Low Kick / Grass Knot). Both act on state the handler receives.
  ctx.checkInfiltrator(attacker, handlerSide);
  ctx.getWeightMods(attacker, defender);
  let stateDoubleLabel = '';
  const noGuard = (attacker.abilityOn !== false && attacker.ability === 'No Guard') ||
                  (defender.abilityOn !== false && defender.ability === 'No Guard');
  let semiInvulnMiss = false;
  if (move.category !== 'Status') {
    if (defender.isMinimized && MINIMIZE_DOUBLE_MOVES.has(move.name)) {
      stateDoubleLabel = ' vs. Minimized';
    } else if (defender.isDigging) {
      if (DIG_DOUBLE_MOVES.has(move.name)) stateDoubleLabel = ' vs. Dig';
      else if (move.name !== 'Fissure' && !noGuard) semiInvulnMiss = true;
    } else if (defender.isDiving) {
      if (DIVE_DOUBLE_MOVES.has(move.name)) stateDoubleLabel = ' vs. Dive';
      else if (!noGuard) semiInvulnMiss = true;
    } else if (defender.isFlyingSemi) {
      if (FLY_DOUBLE_MOVES.has(move.name)) stateDoubleLabel = ' vs. Fly/Bounce';
      else if (!['Thunder', 'Hurricane', 'Sky Uppercut', 'Smack Down'].includes(move.name) && !noGuard) semiInvulnMiss = true;
    }
    if (stateDoubleLabel) {
      attacker.hasCustomModifiers = true;
      attacker.customModifiers = { fnMods: [0x2000] };
    }
  }
  const result = semiInvulnMiss
    ? { damage: [0], description: `${attacker.name} ${moveName} vs. semi-invulnerable ${defender.name}` }
    : ctx.GET_DAMAGE_HANDLER(attacker, defender, move, handlerSide);
  // Multi-hit damage: build the CENTRAL band (the headline rolls) AND a TRUE damage envelope
  // [envLo, envHi] computed from the real per-hit damage — never a linear ratio. The realistic
  // hit-count band is move.hitsBand ([lo,hi]); ability-driven counts (Parental Bond) set move.hits in
  // the handler, so default the band to [hits,hits] when resolveMultiHit couldn't (no hitRange).
  const rawDamage = result.damage;
  const band = move.hitsBand || [move.hits, move.hits];
  const lo = band[0], hi = band[1];
  let central, envLo, envHi;
  if (Array.isArray(rawDamage) && Array.isArray(rawDamage[0])) {
    // Per-hit arrays: escalating moves (Triple Axel/Kick 20/40/60), Parental Bond, ability variance
    // (Multiscale, Shadow Shield, Resist/Kee/Maranga berries, Stamina, Weak Armor, Gooey).
    // When `uniqueHits` (`m`) is smaller than `move.hits` or `hi` (e.g. Multiscale returns 2 arrays for a
    // 3..5-hit move), remaining hits repeat `perHit[m - 1]`, matching ko_chance.js damageArrToDict().
    const perHit = rawDamage, n = perHit[0].length, m = perHit.length;
    const hitRow = idx => perHit[Math.min(idx, m - 1)];
    const partial = (k, i) => {
      let sum = 0;
      for (let h = 0; h < k; h++) sum += (hitRow(h)[i] || 0);
      return sum;
    };
    const centralHits = Math.max(1, move.hits || m);
    central = Array.from({ length: n }, (_, i) => partial(centralHits, i));
    const loHits = Math.max(1, lo), hiHits = Math.max(loHits, hi);
    envLo = Math.min(...Array.from({ length: n }, (_, i) => partial(loHits, i)));
    envHi = Math.max(...Array.from({ length: n }, (_, i) => partial(hiHits, i)));
  } else if (Array.isArray(rawDamage) && move.hits > 1) {
    // Uniform multi-hit (Scale Shot / Bullet Seed / Population Bomb ...): the handler returns ONE hit's
    // rolls; an N-hit total is N x that. Envelope ENDPOINTS are exact: lo hits x worst roll .. hi hits
    // x best roll (the interior distribution is approximate — independent rolls aren't convolved).
    const single = rawDamage, minS = Math.min(...single), maxS = Math.max(...single);
    central = single.map(d => d * move.hits);
    envLo = lo * minS; envHi = hi * maxS;
  } else {
    central = Array.isArray(rawDamage) ? rawDamage.slice() : [];
    envLo = central.length ? Math.min(...central) : 0;
    envHi = central.length ? Math.max(...central) : 0;
  }
  const damage = central.slice().sort((a, b) => a - b);
  const hp = defender.maxHP;
  const pct = d => +(d * 100 / hp).toFixed(1);
  // Engine-accurate KO chance (models Sitrus/Leftovers/hazards/end-of-turn recovery). Feed the RAW
  // handler damage + the move: getKOChanceText convolves the single-hit rolls move.hits times itself,
  // so passing our already-multiplied central band would double-count. handlerSide carries the field
  // (weather/terrain/hazards). Best-effort: any engine hiccup leaves ko_chance null, never fails the calc.
  let koChance = null;
  if (move.category !== 'Status' && Array.isArray(rawDamage) && rawDamage.length) {
    try {
      koChance = parseKoChance(ctx.getKOChanceText(rawDamage, move, defender, handlerSide, false, !attacker.item));
    } catch (e) { koChance = null; }
  }
  // Static-KO reliability flags: DETECT (don't model) the effects that make this snapshot's multi-turn
  // KO unreliable, with a direction. Single-snapshot inspection — stays a calculator (audit 2026-06-24).
  let koCaveats = null;
  if (move.category !== 'Status' && Array.isArray(rawDamage) && rawDamage.length) {
    try { koCaveats = detectKoCaveats(ctx, attacker, defender, move); } catch (e) { koCaveats = null; }
  }
  let description = typeof result.description === 'string'
    ? result.description
    : result.description
      ? ctx.buildDescription(result.description)
      : `${attacker.name} ${moveName} vs. ${defender.name}`;
  if (stateDoubleLabel) {
    description = description.replace(/ with custom modifiers$/, '') + stateDoubleLabel;
  }
  const perHitRolls = (move.category !== 'Status' && (move.hits || 1) > 1 && Array.isArray(rawDamage) && rawDamage.length)
    ? (Array.isArray(rawDamage[0])
        ? Array.from({ length: move.hits }, (_, h) => rawDamage[Math.min(h, rawDamage.length - 1)].slice())
        : Array.from({ length: move.hits }, () => rawDamage.slice()))
    : null;
  return {
    description,
    damage,
    damagePercent: damage.map(pct),
    min: damage[0] ?? null,
    max: damage[damage.length - 1] ?? null,
    minPercent: damage.length ? pct(damage[0]) : null,
    maxPercent: damage.length ? pct(damage[damage.length - 1]) : null,
    defenderHP: hp,
    ...(defender.curHP < hp ? { defenderCurHP: defender.curHP } : {}),
    ...(attacker.curHP < attacker.maxHP ? { attackerCurHP: attacker.curHP, attackerMaxHP: attacker.maxHP } : {}),
    hits: move.hits,                          // central hit count the headline band reflects
    hits_range: band,                         // [lo,hi] realistic hit-count band
    ...(perHitRolls ? { per_hit_rolls: perHitRolls } : {}),
    // TRUE damage envelope over hits_range (real per-hit damage, not a ratio): floor = fewest hits x
    // worst roll, ceiling = most hits x best roll. Consumers widen KO over this instead of rebuilding it.
    min_env: damage.length ? envLo : null,
    max_env: damage.length ? envHi : null,
    min_env_percent: damage.length ? pct(envLo) : null,
    max_env_percent: damage.length ? pct(envHi) : null,
    ko_chance: koChance,        // engine KO verdict (recovery-aware); null for status/no-damage
    ko_caveats: koCaveats,      // [{code,direction,cause}] effects that make the STATIC multi-turn KO
    //                            unreliable (DETECTED, not modelled); null when none apply
    category: move.category,    // 'Physical' | 'Special' | 'Status' — lets a consumer tell whether a
    //                            defensive-stat effect (Stamina/Iron Defense = +Def) is even relevant
    // Whether THIS calc resolved the move as a spread move (read after the handler, so conditional
    // spread is already applied). It is what makes the 0.75x doubles reduction apply, so a consumer
    // can tell whether offering a "single target" variant of this hit means anything at all.
    is_spread: !!move.isSpread,
    is_crit: /\bon a critical hit\b/.test(description),
    move: moveName,
    attacker: attacker.name,
    defender: defender.name,
  };
}

// --- Name resolution (cross-skill key alignment) --------------------------------------------------
// The pokedex is keyed by exact English NCP names, so a dex-canonical or user-typed name that differs
// only in case/spacing/hyphenation ("garchomp", "Rotom Wash" vs "Rotom-Wash") silently fails with
// "Unknown Pokémon". `resolve` lets a caller ALIGN any name to the real pokedex key (or get did-you-mean
// candidates) instead of hand-scanning script_res/pokedex.js. It never guesses into a calc — it just
// reports the canonical key, so the caller feeds that key back to `one`/`batch`.
function normName(s) {
  return String(s == null ? '' : s).normalize('NFKC').toLowerCase().replace(/[\s._'’\-]/g, '');
}
// The calc rejects an off-key move/item/ability just like an off-key Pokemon, so `resolve` aligns ANY
// of those name kinds to the exact NCP key (case/space/hyphen-insensitive) — not just pokemon. These
// are NCP's ENGLISH keys; a Chinese/Japanese name resolves through `$pokemon-champions-dex resolve`
// FIRST (NCP is deliberately dex-independent), then its canonical English feeds `resolve`/`one`/`batch`.
const KIND_DICT = { pokemon: (c) => c.pokedex, move: (c) => c.moves, item: (c) => c.items,
  ability: (c) => c.abilities };
const KIND_ERR = { pokemon: 'unknown_pokemon', move: 'unknown_move', item: 'unknown_item',
  ability: 'unknown_ability' };
function keyIndex(ctx, kind) {
  // The NCP data is not uniform: moves/pokedex are objects keyed by name (they carry per-entry data),
  // while items/abilities are bare arrays of name strings. Normalize both to a canonical NAME list so
  // resolution works the same across kinds.
  ctx._keyIndex = ctx._keyIndex || {};
  if (ctx._keyIndex[kind]) return ctx._keyIndex[kind];
  const data = (KIND_DICT[kind] || KIND_DICT.pokemon)(ctx) || {};
  const names = Array.isArray(data) ? data.slice() : Object.keys(data);
  const exact = new Set(names);
  const map = new Map();
  for (const k of names) map.set(normName(k), k);
  ctx._keyIndex[kind] = { map, names, exact };
  return ctx._keyIndex[kind];
}
function resolveNames(input, ctx, kind) {
  kind = kind || (input && !Array.isArray(input) && input.kind) || 'pokemon';
  if (!KIND_DICT[kind]) {  // an unknown kind is a request error (§3 bad_input), not a per-name miss
    return { ok: false, query: kind,
      error: { code: 'bad_input', message: `unknown kind '${kind}'; expected pokemon|move|item|ability` } };
  }
  const names = Array.isArray(input) ? input : (input && (input.names || input.pokemon)) || [];
  const { map, names: canon, exact } = keyIndex(ctx, kind);
  return names.map((q) => {
    const key = String(q);
    if (exact.has(key)) return { query: key, ok: true, kind, name: key, match: 'exact' };
    const hit = map.get(normName(key));
    if (hit) return { query: key, ok: true, kind, name: hit, match: 'normalized' };
    const nk = normName(key);
    const suggestions = nk ? canon.filter((k) => normName(k).includes(nk)).slice(0, 5) : [];
    return { query: key, ok: false, kind, name: null,
      error: { code: KIND_ERR[kind], message: `unknown ${kind}: ${key}` }, suggestions };
  });
}

function runCommand(command, input, ctx, kind) {
  if (command === 'resolve') return resolveNames(input, ctx, kind);
  if (command === 'batch') {
    // One loaded calculator reused for every request; each item fault-isolated.
    return input.map((item, i) => {
      try {
        return calculate(item, ctx);
      } catch (e) {
        const msg = String(e && e.message || e);
        return errorObj(msg, i, queryOf(item, msg));
      }
    });
  }
  return calculate(input, ctx);
}

function serve() {
  // Persistent worker (perf: amortize node startup + calculator load across a session). Reads
  // NDJSON requests {"argv":[cmd],"stdin":<payload-json>} on stdin, replies one line
  // {"ok":true,"stdout":<result-json>} — reusing ONE loaded calculator. Exits on EOF/_shutdown.
  const ctx = loadCalculator();
  const rl = require('readline').createInterface({ input: process.stdin });
  rl.on('line', (line) => {
    line = line.trim();
    if (!line) return;
    let req;
    try { req = JSON.parse(line); } catch (e) {
      process.stdout.write(JSON.stringify({ ok: false, error: 'bad request' }) + '\n'); return;
    }
    const argv = req.argv || [];
    if (argv[0] === '_shutdown') { rl.close(); return; }
    try {
      const input = JSON.parse(req.stdin || 'null');
      const ki = argv.indexOf('--kind');
      const result = runCommand(argv[0] || 'one', input, ctx, ki !== -1 ? argv[ki + 1] : undefined);
      process.stdout.write(JSON.stringify({ ok: true, stdout: JSON.stringify(result) }) + '\n');
    } catch (e) {
      process.stdout.write(JSON.stringify({ ok: false, error: String(e && e.message || e) }) + '\n');
    }
  });
  rl.on('close', () => process.exit(0));
}

// Machine-readable I/O contract (dev/conventions.md), emitted by `schema`. Side flags accept
// canonical snake_case (helping_hand/light_screen/aurora_veil); legacy camelCase is still accepted.
const SCHEMA = {
  skill: 'ncp-damage-calculator', cli: 'ncp-calc-api.js',
  contract: 'dev/conventions.md',
  stat_keys: ['hp', 'atk', 'def', 'spa', 'spd', 'spe'],
  commands: { one: 'single calc object on stdin', batch: 'array on stdin -> array (faults isolated per item)',
    resolve: 'names on stdin ([names] or {names:[...],kind?}) [--kind pokemon|move|item|ability] -> [{query,ok,kind,name,match:exact|normalized | error,suggestions}]; aligns a typed/dex-canonical name to the exact NCP KEY of that kind (case/space/hyphen-insensitive) so you never hand-scan the data files. Default kind=pokemon. NCP keys are English — a zh/ja name resolves through `$pokemon-champions-dex resolve --kind ...` first, then its canonical feeds this.',
    serve: 'NDJSON resident worker', schema: 'this contract' },
  input: {
    'attacker/defender': { name: 'str', ability: 'str', item: 'str', nature: 'str',
      preset: 'str|[str] | optional deterministic spread+nature preset (max_spa/极限特攻, full_spa/满特攻, max_atk/极限物攻, full_atk/满物攻, max_phys_bulk/极限物耐, max_spec_bulk/极限特耐, full_hp/满HP, fastest/最速, full_spe/准速, min_spe/极限低速, uninvested/0努力值/无振)',
      sps: '{hp,atk,def,spa,spd,spe:int}  (smogon; legacy at/df/sa/sd/sp still accepted)',
      evs: '{hp,atk,def,spa,spd,spe:0..252} | optional conventional EVs converted to exact Lv50 31-IV Champions SP when sps is omitted',
      boosts: '{atk,def,spa,spd,spe:-6..6}',
      moves: '[name | {name,power,type,category,hits,isCrit,isSpread}] | per-move overrides for the slot the `move` field names. isCrit forces/suppresses a critical hit (omitted auto-applies deterministic 100% crits: alwaysCrit moves, Merciless vs poisoned/badly-poisoned targets, and crit stage >= +3); isSpread:false drops the doubles 0.75x reduction for a spread move that actually hits ONE target (do not fake it by switching format — that also changes the screen multiplier)',
      status: 'Healthy|Burned|Paralyzed|Poisoned|Badly Poisoned|Asleep|Frozen (case-insensitive; zh/ja aliases accepted)', curHP: 'int',
      minimized: 'bool, optional | target is under the Minimize volatile status (2x final damage from Heavy Slam, Body Slam, Stomp, Heat Crash, Flying Press, Dragon Rush, Steamroller, Malicious Moonsault, Supercell Slam)',
      abilityOn: 'bool | whether a conditionally-activated ability has triggered. Defaults TRUE except for the ones whose trigger a single frame cannot see (Flash Fire, Plus, Minus, Trace, Stakeout, Sand Spit, Battle Bond, Electromorphosis, Wind Power, Seed Sower), which default FALSE — pass true to model them as active' },
    move: 'str (move name)',
    crit: 'bool, optional | top-level shorthand for moves:[{name:move,isCrit:crit}] when per-move isCrit is omitted',
    switch_in_drops: 'bool, default true | resolve the switch-in stat drops the two sides put on EACH OTHER (Intimidate, Supersweet Syrup). Set false when the caller already encodes the drop in `boosts`. Every other on-field effect (terrain seeds, Protosynthesis/Quark Drive, Trace, Klutz, Mimicry, Air Lock/Cloud Nine, Infiltrator, weight modifiers, Intrepid Sword/Dauntless Shield, Download) is always resolved and is not switchable',
    field: { format: 'single|double', weather: 'Rain|Sun|Sand|Snow|""',
      terrain: 'Electric|Grassy|Psychic|Misty|""', attackerSide: '{helping_hand,battery,...}',
      defenderSide: '{reflect,light_screen,aurora_veil,stealth_rock}  (snake_case; camelCase also accepted; stealth_rock chips the defender, affecting ko_chance only)' },
  },
  output: { description: 'str', damage: '[int] sorted (16 rolls; [0] if type-immune)', min: 'int', max: 'int',
    minPercent: 'float', maxPercent: 'float', defenderHP: 'int',
    hits: 'int (central hit count the headline band reflects; expected for variable multi-hit)',
    hits_range: '[lo,hi] realistic hit-count band (collapses to [n,n] for fixed/explicit)',
    min_env: 'int  | TRUE damage envelope over hits_range (real per-hit damage, not a ratio): fewest hits x worst roll',
    max_env: 'int  | ...most hits x best roll. With min/max_env_percent. Consumers widen KO over this, not the central band',
    ko_chance: '{text,n,guaranteed,chance_pct} | engine KO verdict modelling Sitrus/Leftovers/hazards (recovery-aware; null for status/no-damage)',
    ko_caveats: '[{code,direction,cause}] | DETECTED effects making the static multi-turn KO unreliable (self/target stat-change, Stamina/Weak Armor, Multiscale, Sash/Sturdy/Disguise, Metronome, Knock Off, speed-BP, Contrary/Simple/White Herb...). direction = static overstates|understates|unclear the KO. NOT modelled — chain explicit-state snapshots to resolve. null when none apply',
    category: "'Physical'|'Special'|'Status' | the move's damage category — lets a consumer tell whether a +Def effect (Stamina/Iron Defense) is even relevant to THIS hit (irrelevant vs a special move)",
    is_spread: 'bool | the move resolved as a spread move for THIS calc (conditional spread included). Only then does the doubles 0.75x reduction apply, so only then does a single-target variant differ',
    is_crit: 'bool | whether this hit resolved as a critical hit (explicit isCrit or deterministic 100% crit such as alwaysCrit moves, Merciless vs poisoned/badly-poisoned targets, or crit stage >= +3, after Battle Armor / Shell Armor checks)',
    move: 'str', attacker: 'str', defender: 'str' },
  error_shape: { ok: false, query: '<input echo: move or attacker name>', index: 'int (batch only)',
    error: { code: 'unknown_move|unknown_pokemon|unknown_item|unknown_ability|bad_input', message: 'str' } },
};

function main() {
  const args = process.argv.slice(2);
  const command = args[0] || 'one';
  if (command === 'serve') return serve();
  if (command === 'schema') { process.stdout.write(JSON.stringify(SCHEMA, null, 2) + '\n'); return; }
  // A mistyped subcommand used to fall through to `one` and calc a garbage object with a cryptic
  // error. Validate it up front so an unknown command is a clear bad_input (conventions §3), exit 1.
  if (!['one', 'batch', 'resolve'].includes(command)) {
    process.stdout.write(JSON.stringify({ ok: false, query: command,
      error: { code: 'bad_input', message: `unknown command '${command}'; expected one|batch|resolve|serve|schema` } }, null, 2) + '\n');
    process.exit(1);
  }
  const fileArg = args.find(a => a === '--input' || a === '-i');
  const file = fileArg ? args[args.indexOf(fileArg) + 1] : null;
  const payload = file ? fs.readFileSync(file, 'utf8') : fs.readFileSync(0, 'utf8');
  // One-shot: load the calculator once for this process and run the requested command. Batch
  // fault-isolates per item; a single/one calc surfaces a failure as the uniform error shape + exit 1.
  const kindArg = args.indexOf('--kind');
  const kind = kindArg !== -1 ? args[kindArg + 1] : undefined;
  let input;
  try {
    input = JSON.parse(payload);
    const output = runCommand(command, input, loadCalculator(), kind);
    process.stdout.write(JSON.stringify(output, null, 2) + '\n');
    // A request-level failure — a single {ok:false} object such as `resolve --kind bogus` — exits 1,
    // matching the unknown-command and thrown-error paths (conventions §3). Per-name misses inside a
    // resolve/batch ARRAY stay exit 0 (graceful not_found, aligned per index).
    if (output && !Array.isArray(output) && output.ok === false) process.exit(1);
  } catch (e) {
    const msg = String(e && e.message || e);
    process.stdout.write(JSON.stringify(
      errorObj(msg, undefined, queryOf(input, msg)), null, 2) + '\n');
    process.exit(1);
  }
}

if (require.main === module) main();
module.exports = { calculate, loadCalculator, buildPokemon, normalizeCombatantInput, normalizeStatus, lookupPokedex, champStat, champHP, toShortStats, errorObj, normFormat };
