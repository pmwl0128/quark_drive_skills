import { z } from "zod";
import { FormatIdSchema } from "./common.ts";
import { TeamDocSchema } from "./team.ts";

export const TeamOcrRequestDtoSchema = z.object({
  images: z.array(z.string().min(32).max(8_000_000)).length(2),
  format: FormatIdSchema,
}).strict();
export type TeamOcrRequestDto = z.infer<typeof TeamOcrRequestDtoSchema>;

export const TeamOcrResultDtoSchema = z.object({
  schema: z.literal("team-ocr.v1"),
  lang: z.enum(["zh", "ja", "en"]),
  source: z.enum(["local_ocr", "local_ocr+vlm"]),
  warnings: z.array(z.string()),
  team: TeamDocSchema.extend({ pokemon: TeamDocSchema.shape.pokemon.length(6) }),
});
export type TeamOcrResultDto = z.infer<typeof TeamOcrResultDtoSchema>;
