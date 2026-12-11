/** Copy for the desktop client's own menu; it loads with that lazy chunk, never with the shell. */
import { defineMessages } from "../../i18n.ts";

export const useDesktopT = defineMessages({
  "desktop.menu": { zh: "客户端", en: "Client", ja: "クライアント" },
  "desktop.version": { zh: "版本 {v}", en: "Version {v}", ja: "バージョン {v}" },
  "desktop.license": { zh: "授权", en: "License", ja: "ライセンス" },
  "desktop.license.manage": { zh: "管理", en: "Manage", ja: "管理" },
  "desktop.license.ok": { zh: "已授权 · 离线可用 {d} 天", en: "Active · {d} days offline left", ja: "有効 · オフライン残り {d} 日" },
  "desktop.license.okOpen": { zh: "已授权", en: "Active", ja: "有効" },
  "desktop.license.expired": { zh: "离线租约已到期", en: "Offline lease expired", ja: "オフライン期限切れ" },
  "desktop.license.none": { zh: "未激活", en: "Not activated", ja: "未認証" },
  "desktop.scope.all": { zh: "对战 + 复盘", en: "Battle + Replay", ja: "対戦 + リプレイ" },
  "desktop.scope.showdown": { zh: "对战", en: "Battle", ja: "対戦" },
  "desktop.scope.replay": { zh: "复盘", en: "Replay", ja: "リプレイ" },
  "desktop.data": { zh: "数据版本", en: "Data", ja: "データ" },
  "desktop.data.bundled": { zh: "内置", en: "bundled", ja: "同梱" },
  "desktop.data.updated": { zh: "已更新", en: "updated", ja: "更新済み" },
  "desktop.miniHud": { zh: "置顶小窗", en: "Pinned mini window", ja: "最前面ミニウィンドウ" },
  "desktop.miniHud.hint": { zh: "再次选择恢复", en: "choose again to restore", ja: "もう一度で元に戻す" },
  "desktop.openData": { zh: "打开数据文件夹", en: "Open data folder", ja: "データフォルダを開く" },
  "desktop.openLogs": { zh: "打开日志文件夹", en: "Open logs folder", ja: "ログフォルダを開く" },
  "desktop.diagnostics": { zh: "导出诊断包", en: "Export diagnostics", ja: "診断パッケージを書き出す" },
  "desktop.diagnostics.hint": { zh: "已脱敏，可直接发给管理员", en: "redacted, safe to send", ja: "秘匿化済み・そのまま送付可" },
  "desktop.diagnostics.working": { zh: "正在导出…", en: "Exporting…", ja: "書き出し中…" },
  "desktop.diagnostics.done": { zh: "已导出 {f}", en: "Exported {f}", ja: "{f} を書き出しました" },
  "desktop.failed": { zh: "操作失败，请重试", en: "That did not work; try again", ja: "失敗しました。もう一度お試しください" },
});
