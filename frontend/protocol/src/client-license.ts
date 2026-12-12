/**
 * Owner-only PC Client License Administration DTOs (`/api/client-license/v1/admin/*`).
 *
 * Authenticated strictly by the owner's browser-extension-injected `X-PCUI-Dev-Key`
 * (`PCUI_DEV_KEY`); tester keys (`pct_...`), smoke keys, and anonymous visitors are rejected.
 */
import { z } from "zod";

export const ClientLicenseScopeSchema = z.enum(["all", "replay", "showdown"]);
export type ClientLicenseScope = z.infer<typeof ClientLicenseScopeSchema>;

export const ClientLicenseKeyRowDtoSchema = z.object({
  id: z.string().min(1),
  label: z.string(),
  holder: z.string(),
  generation: z.number().int().positive(),
  scope: ClientLicenseScopeSchema,
  maxDevices: z.number().int().positive(),
  devicesUsed: z.number().int().nonnegative(),
  leaseDays: z.number().int().positive(),
  expiresAt: z.number().int().nullable(),
  expired: z.boolean(),
  revoked: z.boolean(),
  createdAt: z.number().int(),
  rotatedAt: z.number().int(),
  lastUsedAt: z.number().int().nullable(),
});
export type ClientLicenseKeyRowDto = z.infer<typeof ClientLicenseKeyRowDtoSchema>;

export const ClientLicenseDeviceDtoSchema = z.object({
  deviceTag: z.string().min(1),
  app: z.string(),
  appVersion: z.string(),
  platform: z.string(),
  firstSeenAt: z.number().int(),
  lastSeenAt: z.number().int(),
});
export type ClientLicenseDeviceDto = z.infer<typeof ClientLicenseDeviceDtoSchema>;

export const ClientLicenseEventDtoSchema = z.object({
  seq: z.number().int().positive(),
  ts: z.number().int(),
  keyId: z.string().min(1),
  kind: z.string().min(1),
  deviceTag: z.string().nullable(),
  detail: z.record(z.string(), z.unknown()).nullable(),
});
export type ClientLicenseEventDto = z.infer<typeof ClientLicenseEventDtoSchema>;

export const ClientLicenseSummaryDtoSchema = z.object({
  total: z.number().int().nonnegative(),
  active: z.number().int().nonnegative(),
  revoked: z.number().int().nonnegative(),
  expired: z.number().int().nonnegative(),
  boundDevices: z.number().int().nonnegative(),
});
export type ClientLicenseSummaryDto = z.infer<typeof ClientLicenseSummaryDtoSchema>;

export const ClientLicenseOverviewDtoSchema = z.object({
  pubkey: z.string().min(1),
  fingerprint: z.string().min(1),
  summary: ClientLicenseSummaryDtoSchema,
  keys: z.array(ClientLicenseKeyRowDtoSchema),
  recentEvents: z.array(ClientLicenseEventDtoSchema),
});
export type ClientLicenseOverviewDto = z.infer<typeof ClientLicenseOverviewDtoSchema>;

export const ClientLicenseKeyDetailDtoSchema = z.object({
  keyId: z.string().min(1),
  devices: z.array(ClientLicenseDeviceDtoSchema),
  events: z.array(ClientLicenseEventDtoSchema),
});
export type ClientLicenseKeyDetailDto = z.infer<typeof ClientLicenseKeyDetailDtoSchema>;

export const ClientLicenseCreateRequestDtoSchema = z.object({
  label: z.string().min(1).max(120),
  holder: z.string().max(120).optional(),
  scope: ClientLicenseScopeSchema.optional(),
  maxDevices: z.number().int().min(1).max(16).optional(),
  leaseDays: z.number().int().min(1).max(90).optional(),
  expiresDays: z.number().int().min(1).max(3650).nullable().optional(),
  count: z.number().int().min(1).max(50).optional(),
});
export type ClientLicenseCreateRequestDto = z.infer<typeof ClientLicenseCreateRequestDtoSchema>;

export const ClientLicenseCreatedKeyDtoSchema = z.object({
  id: z.string().min(1),
  label: z.string(),
  holder: z.string(),
  key: z.string().min(1),
  scope: ClientLicenseScopeSchema,
  maxDevices: z.number().int().positive(),
  leaseDays: z.number().int().positive(),
  expiresAt: z.number().int().nullable(),
});
export type ClientLicenseCreatedKeyDto = z.infer<typeof ClientLicenseCreatedKeyDtoSchema>;

export const ClientLicenseCreateResponseDtoSchema = z.object({
  ok: z.literal(true),
  pubkey: z.string().min(1),
  fingerprint: z.string().min(1),
  created: z.array(ClientLicenseCreatedKeyDtoSchema),
});
export type ClientLicenseCreateResponseDto = z.infer<typeof ClientLicenseCreateResponseDtoSchema>;

export const ClientLicenseActionRequestDtoSchema = z.discriminatedUnion("action", [
  z.object({ action: z.literal("revoke") }),
  z.object({ action: z.literal("restore") }),
  z.object({ action: z.literal("reset_devices") }),
  z.object({ action: z.literal("remove_device"), deviceTag: z.string().min(1).max(32) }),
  z.object({ action: z.literal("rotate"), clearDevices: z.boolean().optional() }),
  z.object({
    action: z.literal("update"),
    label: z.string().min(1).max(120).optional(),
    holder: z.string().max(120).optional(),
    scope: ClientLicenseScopeSchema.optional(),
    maxDevices: z.number().int().min(1).max(16).optional(),
    leaseDays: z.number().int().min(1).max(90).optional(),
    expiresDays: z.number().int().min(1).max(3650).nullable().optional(),
    clearExpiry: z.boolean().optional(),
  }),
]);
export type ClientLicenseActionRequestDto = z.infer<typeof ClientLicenseActionRequestDtoSchema>;

export const ClientLicenseActionResponseDtoSchema = z.object({
  ok: z.literal(true),
  keyId: z.string().min(1),
  action: z.string().min(1),
  key: z.string().optional(),
  removedDevices: z.number().int().nonnegative().optional(),
});
export type ClientLicenseActionResponseDto = z.infer<typeof ClientLicenseActionResponseDtoSchema>;
