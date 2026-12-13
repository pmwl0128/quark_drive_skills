/**
 * Owner-only public-beta PC client account, operational telemetry, and moderation DTOs
 * (`/api/client-admin/v1/*`). Authenticated strictly by `X-PCUI-Dev-Key` (`PCUI_DEV_KEY`).
 */
import { z } from "zod";

export const ClientFeaturesDtoSchema = z.object({
  basic: z.boolean(),
  replay: z.boolean(),
  showdown: z.boolean(),
});
export type ClientFeaturesDto = z.infer<typeof ClientFeaturesDtoSchema>;

export const ClientPolicyDtoSchema = z.object({
  registrationEnabled: z.boolean(),
  defaultFeatures: ClientFeaturesDtoSchema,
  minBuildSeq: z.number().int().nonnegative(),
});
export type ClientPolicyDto = z.infer<typeof ClientPolicyDtoSchema>;

export const ClientUserUsageDtoSchema = z.object({
  basicOps: z.number().int().nonnegative(),
  replayOps: z.number().int().nonnegative(),
  showdownOps: z.number().int().nonnegative(),
  activeMinutes: z.number().int().nonnegative(),
  heartbeats: z.number().int().nonnegative(),
  todayBasicOps: z.number().int().nonnegative(),
  todayReplayOps: z.number().int().nonnegative(),
  todayShowdownOps: z.number().int().nonnegative(),
});
export type ClientUserUsageDto = z.infer<typeof ClientUserUsageDtoSchema>;

export const ClientUserRowDtoSchema = z.object({
  id: z.string().min(1),
  username: z.string(),
  status: z.string(),
  banReason: z.string(),
  bannedAt: z.number().int().nullable(),
  features: ClientFeaturesDtoSchema,
  note: z.string(),
  createdAt: z.number().int(),
  lastSeenAt: z.number().int().nullable(),
  onlineNow: z.boolean(),
  deviceCount: z.number().int().nonnegative(),
  lastAppVersion: z.string(),
  lastBuildSeq: z.number().int().nonnegative(),
  lastOsFamily: z.string(),
  usage: ClientUserUsageDtoSchema,
});
export type ClientUserRowDto = z.infer<typeof ClientUserRowDtoSchema>;

export const ClientDeviceRowDtoSchema = z.object({
  deviceTag: z.string().min(1),
  banned: z.boolean(),
  banReason: z.string(),
  appVersion: z.string(),
  shellVersion: z.string(),
  buildSeq: z.number().int().nonnegative(),
  runtimeAbi: z.string(),
  osFamily: z.string(),
  installMode: z.string(),
  runtimeHealth: z.record(z.string(), z.unknown()),
  firstSeenAt: z.number().int(),
  lastSeenAt: z.number().int(),
});
export type ClientDeviceRowDto = z.infer<typeof ClientDeviceRowDtoSchema>;

export const ClientTelemetryDayDtoSchema = z.object({
  day: z.string(),
  basicOps: z.number().int().nonnegative(),
  replayOps: z.number().int().nonnegative(),
  showdownOps: z.number().int().nonnegative(),
  activeMinutes: z.number().int().nonnegative(),
  heartbeats: z.number().int().nonnegative(),
  errorCounts: z.record(z.string(), z.number()),
  lastHealth: z.record(z.string(), z.unknown()),
  updatedAt: z.number().int(),
});
export type ClientTelemetryDayDto = z.infer<typeof ClientTelemetryDayDtoSchema>;

export const ClientAdminEventDtoSchema = z.object({
  seq: z.number().int().positive(),
  ts: z.number().int(),
  userId: z.string().nullable(),
  deviceTag: z.string().nullable(),
  kind: z.string().min(1),
  detail: z.record(z.string(), z.unknown()).nullable(),
});
export type ClientAdminEventDto = z.infer<typeof ClientAdminEventDtoSchema>;

export const ClientUsersSummaryDtoSchema = z.object({
  totalUsers: z.number().int().nonnegative(),
  activeUsers: z.number().int().nonnegative(),
  bannedUsers: z.number().int().nonnegative(),
  restrictedUsers: z.number().int().nonnegative(),
  onlineNow: z.number().int().nonnegative(),
  todayActiveUsers: z.number().int().nonnegative(),
  totalDevices: z.number().int().nonnegative(),
  bannedDevices: z.number().int().nonnegative(),
  healthIssues: z.number().int().nonnegative(),
  todayBasicOps: z.number().int().nonnegative(),
  todayReplayOps: z.number().int().nonnegative(),
  todayShowdownOps: z.number().int().nonnegative(),
  todayActiveMinutes: z.number().int().nonnegative(),
  versionDistribution: z.record(z.string(), z.number()),
  osDistribution: z.record(z.string(), z.number()),
});
export type ClientUsersSummaryDto = z.infer<typeof ClientUsersSummaryDtoSchema>;

export const ClientUsersOverviewDtoSchema = z.object({
  pubkey: z.string().min(1),
  fingerprint: z.string().min(1),
  policy: ClientPolicyDtoSchema,
  summary: ClientUsersSummaryDtoSchema,
  users: z.array(ClientUserRowDtoSchema),
  recentEvents: z.array(ClientAdminEventDtoSchema),
});
export type ClientUsersOverviewDto = z.infer<typeof ClientUsersOverviewDtoSchema>;

export const ClientUserDetailDtoSchema = z.object({
  userId: z.string().min(1),
  username: z.string(),
  devices: z.array(ClientDeviceRowDtoSchema),
  telemetry: z.array(ClientTelemetryDayDtoSchema),
  events: z.array(ClientAdminEventDtoSchema),
});
export type ClientUserDetailDto = z.infer<typeof ClientUserDetailDtoSchema>;

export const ClientUserActionRequestDtoSchema = z.discriminatedUnion("action", [
  z.object({ action: z.literal("ban"), reason: z.string().max(240).optional(), banDevices: z.boolean().optional() }),
  z.object({ action: z.literal("unban"), unbanDevices: z.boolean().optional() }),
  z.object({
    action: z.literal("set_features"),
    basic: z.boolean().optional(),
    replay: z.boolean().optional(),
    showdown: z.boolean().optional(),
  }),
  z.object({ action: z.literal("revoke_sessions") }),
  z.object({ action: z.literal("set_note"), note: z.string().max(240) }),
]);
export type ClientUserActionRequestDto = z.infer<typeof ClientUserActionRequestDtoSchema>;

export const ClientUserActionResponseDtoSchema = z.object({
  ok: z.literal(true),
  userId: z.string().min(1),
  action: z.string().min(1),
  features: ClientFeaturesDtoSchema.optional(),
  bannedDevices: z.number().int().nonnegative().optional(),
  unbannedDevices: z.number().int().nonnegative().optional(),
  revokedSessions: z.number().int().nonnegative().optional(),
});
export type ClientUserActionResponseDto = z.infer<typeof ClientUserActionResponseDtoSchema>;

export const ClientDeviceActionRequestDtoSchema = z.discriminatedUnion("action", [
  z.object({ action: z.literal("ban"), reason: z.string().max(240).optional() }),
  z.object({ action: z.literal("unban") }),
]);
export type ClientDeviceActionRequestDto = z.infer<typeof ClientDeviceActionRequestDtoSchema>;

export const ClientDeviceActionResponseDtoSchema = z.object({
  ok: z.literal(true),
  deviceTag: z.string().min(1),
  action: z.string().min(1),
});
export type ClientDeviceActionResponseDto = z.infer<typeof ClientDeviceActionResponseDtoSchema>;

export const ClientPolicyUpdateRequestDtoSchema = z.object({
  registrationEnabled: z.boolean().optional(),
  defaultFeatures: ClientFeaturesDtoSchema.partial().optional(),
  minBuildSeq: z.number().int().nonnegative().optional(),
});
export type ClientPolicyUpdateRequestDto = z.infer<typeof ClientPolicyUpdateRequestDtoSchema>;

export const ClientPolicyUpdateResponseDtoSchema = z.object({
  ok: z.literal(true),
  policy: ClientPolicyDtoSchema,
});
export type ClientPolicyUpdateResponseDto = z.infer<typeof ClientPolicyUpdateResponseDtoSchema>;
