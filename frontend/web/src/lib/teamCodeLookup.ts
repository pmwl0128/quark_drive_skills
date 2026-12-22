import { useRuntime } from "../runtime/context.tsx";

/** Public team-code lookup is paused upstream (frontend/STATUS.md). While it is, no page mentions
 * team codes or offers the lookup, even where a runtime still advertises `team.code`: every wording
 * falls back to its text-only variant. Set this back to `false` when the lookup returns. */
export const TEAM_CODE_LOOKUP_PAUSED = true;

/** Whether this page may mention and offer the public team-code lookup. */
export function useTeamCodeLookup(): boolean {
  const { can } = useRuntime();
  return !TEAM_CODE_LOOKUP_PAUSED && can("team.code");
}
