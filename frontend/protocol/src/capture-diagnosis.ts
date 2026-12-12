/** Capture calibration and single-frame diagnosis (`/api/local/replay-stream/v1/calibrate`,
 * `/diagnose-frame`; local Console only; `frontend/replay-records-plan.md` M4). Rects are normalised
 * to the canonical 16:9 game frame; crop boxes are pixels of the raw picture. */
import { z } from "zod";

export const CropBoxSchema = z.object({
  x: z.number().int(),
  y: z.number().int(),
  w: z.number().int(),
  h: z.number().int(),
});

export const FrameDiagnosisRegionSchema = z.object({
  key: z.string(),
  x0: z.number(),
  y0: z.number(),
  x1: z.number(),
  y1: z.number(),
  /** Whether that region holds what it should (null = not checked on this scene). */
  hit: z.boolean().nullable(),
});

export const FrameDiagnosisDtoSchema = z.object({
  rawWidth: z.number().int(),
  rawHeight: z.number().int(),
  calibration: z.object({
    occlusionReason: z.string().nullable(),
    suggestedCropBox: CropBoxSchema.nullable(),
    effectiveCrop: CropBoxSchema.nullable(),
    colorRange: z.string().nullable(),
    lutApplied: z.boolean(),
  }),
  layout: z.enum(["standard", "compact_preview", "mobile"]),
  mobileLetterbox: z.object({ y0: z.number().int(), y1: z.number().int() }).nullable(),
  scene: z.string(),
  hud: z.object({ mine: z.number().int(), foe: z.number().int() }),
  caption: z
    .object({
      lines: z.array(z.string()),
      outlined: z.boolean(),
      /** Script vote of the line (`zh` / `ja` / `en` / `ko`), null when it says too little. */
      script: z.string().nullable(),
      /** UI-language grammar it was parsed with. */
      grammar: z.string(),
      noise: z.boolean(),
      /** Parsed caption without team context (actors resolve by name only). */
      parsed: z.record(z.string(), z.unknown()).nullable(),
    })
    .nullable(),
  preview: z
    .object({
      mine: z.array(z.string()),
      foe: z.array(z.string()),
      foeSource: z.string(),
      mineTrainer: z.string(),
      foeTrainer: z.string(),
      /** The UI showed its placeholder instead of the opponent's name. */
      foeTrainerHidden: z.boolean(),
      warnings: z.array(z.string()),
    })
    .nullable(),
  regions: z.array(FrameDiagnosisRegionSchema),
  /** The normalised frame the reader saw (JPEG data URL), null when the frame was rejected. */
  frameDataUrl: z.string().nullable(),
});

export const FrameDiagnosisResponseDtoSchema = z.object({
  ok: z.boolean(),
  diagnosis: FrameDiagnosisDtoSchema,
});

/** One grabbed calibration frame (`calibrate` response `sample`). */
export const CalibrationSampleDtoSchema = z.object({
  ok: z.boolean().optional(),
  occlusionReason: z.string().nullable().optional(),
  suggestedCropBox: CropBoxSchema.nullable().optional(),
  status: z
    .object({
      effectiveCrop: CropBoxSchema.nullable().optional(),
      detectedColorRange: z.string().nullable().optional(),
      lutApplied: z.boolean().optional(),
    })
    .passthrough()
    .optional(),
  previewDataUrl: z.string().optional(),
  rawWidth: z.number().int().optional(),
  rawHeight: z.number().int().optional(),
  error: z.unknown().optional(),
  diagnosis: FrameDiagnosisDtoSchema.optional(),
}).passthrough();

export const CalibrationResponseDtoSchema = z.object({
  ok: z.boolean(),
  saved: z.boolean().optional(),
  profile: z.record(z.string(), z.unknown()).optional(),
  sample: CalibrationSampleDtoSchema.nullable().optional(),
}).passthrough();

export type CropBoxDto = z.infer<typeof CropBoxSchema>;
export type FrameDiagnosisRegionDto = z.infer<typeof FrameDiagnosisRegionSchema>;
export type FrameDiagnosisDto = z.infer<typeof FrameDiagnosisDtoSchema>;
export type FrameDiagnosisResponseDto = z.infer<typeof FrameDiagnosisResponseDtoSchema>;
export type CalibrationSampleDto = z.infer<typeof CalibrationSampleDtoSchema>;
export type CalibrationResponseDto = z.infer<typeof CalibrationResponseDtoSchema>;
