/** What the actual-matchup page says when a battery is refused or fails. The server names the
 * refusal by error code and the entries it concerns (design §7); the page branches on the code and
 * never reads the message text. */
import { HttpError } from "../../runtime/adapter.ts";
import type { MatchupMessageKey } from "./messages.ts";

const ERROR_KEYS: Readonly<Record<string, MatchupMessageKey>> = {
  unresolved_names: "actual.error.unresolved",
  partial_opponent: "actual.error.partial",
  no_form_set: "actual.error.noFormSet",
  illegal_opponents: "actual.error.illegal",
  too_many_opponents: "actual.error.tooMany",
  bad_input: "actual.error.input",
  rate_limited: "actual.error.rateLimit",
};

export interface MatchupErrorView {
  key: MatchupMessageKey;
  /** The entries the refusal concerns, as typed or as dex canonical names; empty when it names none. */
  names: readonly string[];
}

export function matchupError(error: unknown): MatchupErrorView {
  // A fetch that never got an answer rejects with a TypeError: the input is intact, only the network failed.
  if (!(error instanceof HttpError)) return { key: error instanceof TypeError ? "actual.error.network" : "actual.error", names: [] };
  return { key: ERROR_KEYS[error.code ?? ""] ?? "actual.error", names: error.names ?? [] };
}
