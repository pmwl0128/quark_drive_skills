/** The desktop client's menu at the right end of the top bar: license and data status, and the
 * client's own actions (pinned mini window, folders, diagnostics) that the tray menu also offers —
 * here they are one click away inside the window. Rendered only where `adapter.desktop` exists. */
import {
  IconChevronRight, IconDeviceDesktopCog, IconFileText, IconFileZip, IconFolder, IconPictureInPictureTop,
} from "@tabler/icons-react";
import { useEffect, useRef, useState } from "react";
import type { DesktopApi, DesktopFolder, DesktopInfo, DesktopLicense } from "../../runtime/adapter.ts";
import { roveFocus, useFocusOnOpen, usePopover } from "../../lib/popover.ts";
import { useRuntime } from "../../runtime/context.tsx";
import { useDesktopT } from "./messages.ts";
import "./desktop.css";

type Status = { kind: "idle" } | { kind: "working" } | { kind: "done"; text: string } | { kind: "failed" };

function licenseLine(t: ReturnType<typeof useDesktopT>, license: DesktopLicense): { text: string; tone: string } {
  if (license.licensed) {
    const scope = license.scope === "all" || license.scope === "showdown" || license.scope === "replay"
      ? ` · ${t(`desktop.scope.${license.scope}`)}` : "";
    const text = license.enforced && license.offlineDaysLeft != null
      ? t("desktop.license.ok").replace("{d}", String(license.offlineDaysLeft))
      : t("desktop.license.okOpen");
    return { text: text + scope, tone: license.enforced && (license.offlineDaysLeft ?? 99) < 2 ? "warn" : "ok" };
  }
  return { text: t(license.state === "expired" ? "desktop.license.expired" : "desktop.license.none"), tone: "warn" };
}

export function DesktopMenu({ desktop }: { desktop: DesktopApi }) {
  const t = useDesktopT();
  const { capabilities } = useRuntime();
  const pop = usePopover<HTMLDivElement>();
  const list = useRef<HTMLDivElement>(null);
  useFocusOnOpen(pop.open, list, "[role=menuitem]");
  const [info, setInfo] = useState<DesktopInfo | null>(null);
  const [license, setLicense] = useState<DesktopLicense | null>(null);
  const [status, setStatus] = useState<Status>({ kind: "idle" });

  // Read fresh on every open: the lease renews in the background and a data pack can be swapped.
  useEffect(() => {
    if (!pop.open) return;
    let live = true;
    desktop.info().then((value) => { if (live) setInfo(value); }, () => {});
    desktop.license().then((value) => { if (live) setLicense(value); }, () => {});
    return () => { live = false; };
  }, [pop.open, desktop]);

  const reveal = (folder: DesktopFolder) => {
    pop.setOpen(false);
    desktop.reveal(folder).catch(() => setStatus({ kind: "failed" }));
  };
  const exportDiagnostics = async () => {
    setStatus({ kind: "working" });
    try {
      const file = await desktop.exportDiagnostics();
      setStatus({ kind: "done", text: t("desktop.diagnostics.done").replace("{f}", file) });
      await desktop.reveal("diagnostics").catch(() => {});
    } catch {
      setStatus({ kind: "failed" });
    }
  };
  const pack = info?.dataPack;
  // A dev-tree launch has no pack manifest; the served environment is the same fact either way.
  const env = capabilities.environment;
  const packLine = [pack?.season ?? env.season, pack?.rule ?? env.rule, pack?.asOf ?? env.asOf].filter(Boolean).join(" · ");
  const packSource = pack?.source === "bundled" ? "desktop.data.bundled"
    : pack?.source === "user_update" ? "desktop.data.updated" : null;
  const lic = license ? licenseLine(t, license) : null;

  return (
    <div className="desktop-entry" ref={pop.wrap} onBlur={pop.onBlur}>
      <button ref={pop.trigger} type="button" className={`topbar-tool${pop.open ? " on" : ""}`}
        aria-haspopup="menu" aria-expanded={pop.open} aria-label={t("desktop.menu")} title={t("desktop.menu")}
        onClick={() => { pop.toggle(); setStatus({ kind: "idle" }); }}>
        <IconDeviceDesktopCog aria-hidden />
      </button>
      {pop.open && (
        <div ref={list} className="desktop-pop" role="menu" aria-label={t("desktop.menu")}
          onKeyDown={(event) => roveFocus(event, "[role=menuitem]")}>
          <div className="desktop-pop-head">
            <strong>Quark Drive</strong>
            {info && <span className="num">{t("desktop.version").replace("{v}", info.daemonVersion)}</span>}
          </div>
          <dl className="desktop-facts">
            <div>
              <dt>{t("desktop.license")}</dt>
              <dd>
                {lic ? <span className={`desktop-dot ${lic.tone}`}>{lic.text}</span> : <span className="desktop-wait">…</span>}
                {license?.enforced && (
                  <a role="menuitem" className="desktop-link" href="/license">
                    {t("desktop.license.manage")}<IconChevronRight aria-hidden />
                  </a>
                )}
              </dd>
            </div>
            <div>
              <dt>{t("desktop.data")}</dt>
              <dd className="num">
                {packLine || "—"}{packSource && <small>{t(packSource)}</small>}
              </dd>
            </div>
          </dl>
          <div className="desktop-sep" role="separator" />
          {desktop.window && (
            <button type="button" role="menuitem" className="desktop-row"
              onClick={() => { pop.setOpen(false); desktop.window?.toggleMiniHud(); }}>
              <IconPictureInPictureTop aria-hidden /><b>{t("desktop.miniHud")}</b><small>{t("desktop.miniHud.hint")}</small>
            </button>
          )}
          <button type="button" role="menuitem" className="desktop-row" onClick={() => reveal("data")}>
            <IconFolder aria-hidden /><b>{t("desktop.openData")}</b>
          </button>
          <button type="button" role="menuitem" className="desktop-row" onClick={() => reveal("logs")}>
            <IconFileText aria-hidden /><b>{t("desktop.openLogs")}</b>
          </button>
          <button type="button" role="menuitem" className="desktop-row" disabled={status.kind === "working"}
            onClick={() => void exportDiagnostics()}>
            <IconFileZip aria-hidden />
            <b>{t(status.kind === "working" ? "desktop.diagnostics.working" : "desktop.diagnostics")}</b>
            <small>{t("desktop.diagnostics.hint")}</small>
          </button>
          {(status.kind === "done" || status.kind === "failed") && (
            <p className={`desktop-status ${status.kind}`} role="status">
              {status.kind === "done" ? status.text : t("desktop.failed")}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
