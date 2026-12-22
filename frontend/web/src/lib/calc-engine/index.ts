/** Main-thread client for the calc-engine worker (frontend/design.md §7.1).
 *
 * Lazily spins up workers per lane (interactive / inference; the engine chunk loads only when the calc page
 * actually computes), pairs requests to replies by id, and maps the vendored wrapper's raw output to
 * the Web DTO shapes — the browser twin of the bridge's mappers.map_damage / map_speedline, so the
 * OnlineAdapter returns byte-identical DTOs to what `pcui serve` would. */

type EngineLane = "interactive" | "inference";
interface EngineReply { output: unknown; exit: number }
interface Client {
  worker: Worker;
  pending: Map<number, { resolve: (value: EngineReply) => void; reject: (error: Error) => void }>;
}
/** Workers a lane may hold. Interactive work is one calc at a time, so one engine serves it; the
 * inference sweep sends thousands of requests in batches, and runs them on up to three engines at
 * once, leaving a core for the page and one for the other workers. Each engine is a full copy of
 * the calculator (about 1 MB of script to load), so a lane opens another only while every engine it
 * has is busy. */
const LANE_WIDTH: Record<EngineLane, number> = {
  interactive: 1,
  inference: Math.min(3, Math.max(1, (globalThis.navigator?.hardwareConcurrency ?? 2) - 2)),
};
const lanes = new Map<EngineLane, Client[]>();
let seq = 0;
function ensureClient(lane: EngineLane): Client {
  const pool = lanes.get(lane) ?? [];
  lanes.set(lane, pool);
  const idle = pool.find((client) => client.pending.size === 0);
  if (idle) return idle;
  if (pool.length >= LANE_WIDTH[lane]) {
    return pool.reduce((least, client) => client.pending.size < least.pending.size ? client : least);
  }
  const worker = new Worker(new URL("./worker.ts", import.meta.url), { type: "module" });
  const client: Client = { worker, pending: new Map() };
  worker.onmessage = (event: MessageEvent<{ id: number; result?: EngineReply; error?: string }>) => {
    const { id, result, error } = event.data;
    const request = client.pending.get(id);
    if (!request) return;
    client.pending.delete(id);
    if (error !== undefined) request.reject(new Error(error));
    else request.resolve(result!);
  };
  worker.onerror = (event) => {
    for (const request of client.pending.values()) request.reject(new Error(event.message));
    client.pending.clear();
    worker.terminate();
    const at = pool.indexOf(client);
    if (at >= 0) pool.splice(at, 1);
  };
  pool.push(client);
  return client;
}
function call(engine: "calc" | "speed", command: string, input: unknown, kind?: string,
  lane: EngineLane = "interactive"): Promise<EngineReply> {
  const client = ensureClient(lane), id = ++seq;
  return new Promise((resolve, reject) => {
    client.pending.set(id, { resolve, reject });
    try {
      client.worker.postMessage({ id, engine, command, inputJson: JSON.stringify(input), kind });
    } catch (error) {
      client.pending.delete(id);
      reject(error instanceof Error ? error : new Error(String(error)));
    }
  });
}

// --- wrapper -> Web DTO mapping (parity with frontend/bridge/pcui/mappers.py) -----------------------

const isErr = (v: unknown): boolean =>
  typeof v === "object" && v !== null && "error" in (v as Record<string, unknown>);

/** map_damage: the wrapper is native snake_case (hits_range/min_env/ko_chance/chance_pct); the DTO is
 * camelCase and drops damagePercent. Optional env fields only appear when non-null. */
function mapDamage(raw: any): Record<string, unknown> {
  const out: Record<string, unknown> = {
    description: raw.description,
    damage: raw.damage,
    min: raw.min, max: raw.max,
    minPercent: raw.minPercent, maxPercent: raw.maxPercent,
    defenderHP: raw.defenderHP,
    hits: raw.hits, hitsRange: raw.hits_range,
    koChance: null, category: raw.category,
    move: raw.move, attacker: raw.attacker, defender: raw.defender,
  };
  // Optional-not-nullable in the DTO, and absent from results produced by an older engine snapshot.
  if (raw.is_spread != null) out.isSpread = raw.is_spread;
  if (raw.is_crit != null) out.isCrit = !!raw.is_crit;
  for (const [src, dst] of [["min_env", "minEnv"], ["max_env", "maxEnv"],
    ["min_env_percent", "minEnvPercent"], ["max_env_percent", "maxEnvPercent"]] as const) {
    if (raw[src] != null) out[dst] = raw[src];
  }
  if (raw.ko_chance) {
    const k = raw.ko_chance;
    const ko: Record<string, unknown> = { text: k.text };
    // `n` can be null (parseKoChance returns n=null for a non-standard KO string), but KoChanceDto.n is
    // optional-NOT-nullable — a null would fail DamageResultDtoSchema.parse, and in a batch one bad cell
    // sinks the whole matrix. Guard it like the env fields above (parity with mappers.map_damage).
    if (k.n != null) ko.n = k.n;
    if ("guaranteed" in k) ko.guaranteed = k.guaranteed;
    if ("chance_pct" in k) ko.chancePct = k.chance_pct;
    out.koChance = ko;
  }
  if (raw.ko_caveats) {
    out.koCaveats = raw.ko_caveats.map((c: any) => ({
      code: c.code, direction: c.direction, ...(c.cause ? { cause: c.cause } : {}),
    }));
  }
  return out;
}

const SPEEDLINE_KEYS = ["name", "types", "baseSpeed", "nature", "speedSPs", "speedIV",
  "speedBoost", "rawSpeed", "boostedSpeed", "finalSpeed"] as const;

function mapSpeedline(raw: any): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const k of SPEEDLINE_KEYS) out[k] = raw[k];
  return out;
}

// --- high-level ops the OnlineAdapter consumes --------------------------------------------------

/** Single damage calc. A request-level failure (unknown mon/move) throws, matching the bridge's
 * `_raw_or_error` on /api/calc/damage; the caller Zod-parses the returned object. */
export async function engineDamage(req: unknown): Promise<Record<string, unknown>> {
  const { output } = await call("calc", "one", req);
  if (isErr(output)) {
    const e = output as { error: { message?: string } };
    throw new Error(e.error?.message ?? "calc failed");
  }
  return mapDamage(output);
}

/** Batch calc. The wrapper's `batch` command is input.map(), so results align 1:1 with items and a
 * bad cell is an error object in place — never a dropped/shifted slot. Each cell is passed through
 * (error shape) or mapped (success). */
export async function engineDamageBatch(items: unknown[], lane: EngineLane = "interactive"): Promise<unknown[]> {
  const { output } = await call("calc", "batch", items, undefined, lane);
  if (!Array.isArray(output)) throw new Error("calc batch produced a non-array");
  return output.map((r) => (isErr(r) ? r : mapDamage(r)));
}

export async function engineSpeedBatch(items: unknown[], lane: EngineLane = "interactive"): Promise<unknown[]> {
  const { output } = await call("speed", "batch", items, undefined, lane);
  if (!Array.isArray(output)) throw new Error("speed batch produced a non-array");
  return output.map((r) => (isErr(r) ? r : mapSpeedline(r)));
}
