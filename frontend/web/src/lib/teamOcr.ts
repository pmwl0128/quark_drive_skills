import type { FormatId, TeamOcrResultDto } from "@pokemon-champions/protocol";
import type { LibraryMsgKey } from "../components/library/messages.ts";
import { HttpError, type RuntimeAdapter } from "../runtime/adapter.ts";

export interface PreparedOcrImage {
  dataUrl: string;
  name: string;
}

/** Downscale screenshots or camera photos in the browser (<= 1920px JPEG 0.92) so two uploads stay
 * lean (~400-800 KB total) while keeping every stat digit and glyph crisp. */
export async function prepareImageForOcr(file: Blob & { name?: string }): Promise<PreparedOcrImage> {
  if (!file || !(file instanceof Blob)) throw new Error("invalid_image");
  const url = URL.createObjectURL(file);
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("invalid_image"));
      el.src = url;
    });
    const w = img.naturalWidth || img.width;
    const h = img.naturalHeight || img.height;
    if (!w || !h) throw new Error("invalid_image");
    const maxSide = 1920;
    const scale = Math.max(w, h) > maxSide ? maxSide / Math.max(w, h) : 1;
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(w * scale));
    canvas.height = Math.max(1, Math.round(h * scale));
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("invalid_image");
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
    return { dataUrl: canvas.toDataURL("image/jpeg", 0.92), name: file.name || "screenshot.jpg" };
  } finally {
    URL.revokeObjectURL(url);
  }
}

export function ocrErrorKey(error: unknown): LibraryMsgKey {
  const detail = error instanceof HttpError ? error.detail : null;
  const code = (detail && typeof detail === "object" && "error" in detail
    && detail.error && typeof detail.error === "object" && "code" in detail.error)
    ? String((detail.error as { code?: unknown }).code || "")
    : error instanceof Error ? error.message : "";
  switch (code) {
    case "need_two_images": return "lib.ocr.err.needTwo";
    case "invalid_image": return "lib.ocr.err.invalidImage";
    case "duplicate_tab": return "lib.ocr.err.duplicateTab";
    case "team_mismatch": return "lib.ocr.err.teamMismatch";
    case "unsupported_layout": return "lib.ocr.err.unsupportedLayout";
    case "unsolved_team": return "lib.ocr.err.unsolved";
    case "busy": return "lib.ocr.err.busy";
    case "rate_limited": return "lib.ocr.err.rateLimited";
    case "not_configured": return "lib.ocr.err.notConfigured";
    default: return "lib.ocr.err.failed";
  }
}

export function readTeamImages(
  adapter: RuntimeAdapter,
  images: [string, string],
  format: FormatId,
  onStage?: (stage: string) => void,
): Promise<TeamOcrResultDto> {
  return adapter.teamOcr(images, format, onStage);
}
