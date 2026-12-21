/** The desktop client's menu at the right end of the top bar: public-beta account status,
 * layered CAS delta updates, and native shell actions (pinned mini window, folders, diagnostics). */
import {
  IconChevronRight, IconCloudDownload, IconDeviceDesktopCog, IconFileText, IconFileZip,
  IconFolder, IconPictureInPictureTop, IconRefresh, IconX,
} from "@tabler/icons-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import type {
  DesktopAccount, DesktopApi, DesktopFolder, DesktopInfo, DesktopUpdateStatus,
} from "../../runtime/adapter.ts";
import { roveFocus, useFocusOnOpen, usePopover } from "../../lib/popover.ts";
import { useRuntime } from "../../runtime/context.tsx";
import { useDesktopT } from "./messages.ts";
import {
  remindLater, shouldPromptUpdate, skipVersion, STATUS_POLL_MS, STATUS_POLL_STEADY_MS, updateActionable,
  updateInHand, updatePromptMarks,
} from "./updateNotice.ts";
import "./desktop.css";

type Status = { kind: "idle" } | { kind: "working" } | { kind: "done"; text: string } | { kind: "failed" };

function accountLine(t: ReturnType<typeof useDesktopT>, account: DesktopAccount): { text: string; tone: string } {
  if (!account.enforced) {
    return { text: t("desktop.account.devOpen"), tone: "ok" };
  }
  if (account.authenticated) {
    const u = account.username || "tester";
    const d = account.offlineDaysLeft != null ? String(account.offlineDaysLeft) : "7";
    return {
      text: t("desktop.account.signedIn").replace("{u}", u).replace("{d}", d),
      tone: (account.offlineDaysLeft ?? 99) < 2 ? "warn" : "ok",
    };
  }
  if (account.state === "account_banned" || account.state === "device_banned") {
    return { text: t("desktop.account.banned"), tone: "bad" };
  }
  return {
    text: t(account.state === "expired" ? "desktop.account.expired" : "desktop.account.signedOut"),
    tone: "warn",
  };
}

function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

/** The one next step for an update in hand: restart, launch the updater, open the full download,
 * or fetch the delta. The menu and the update card share it. */
function UpdateAction({ desktop, upd, onDownload, role }: {
  desktop: DesktopApi; upd: DesktopUpdateStatus; onDownload: () => void; role?: "menuitem";
}) {
  const t = useDesktopT();
  if (upd.state === "ready_restart") {
    return <button type="button" role={role} className="desktop-row desktop-cta"
      onClick={() => desktop.window ? desktop.window.restart() : location.reload()}>
      <IconRefresh aria-hidden /><b>{t("desktop.update.readyRestart")}</b>
    </button>;
  }
  if (upd.state === "ready_updater") {
    return <button type="button" role={role} className="desktop-row desktop-cta" onClick={() => desktop.window?.applyUpdater()}>
      <IconRefresh aria-hidden /><b>{t("desktop.update.readyUpdater")}</b>
    </button>;
  }
  if (upd.mode === "full_download" && upd.fullDownloadUrl) {
    return <a role={role} className="desktop-row desktop-cta" href={upd.fullDownloadUrl} target="_blank" rel="noopener noreferrer">
      <IconCloudDownload aria-hidden /><b>{t("desktop.update.fullDownload")}</b>
    </a>;
  }
  return <button type="button" role={role} className="desktop-row desktop-cta" onClick={onDownload}>
    <IconCloudDownload aria-hidden /><b>{t("desktop.update.download")}</b>
  </button>;
}

/** The update card: opens by itself once per release, with the full notes and the next step. */
function UpdateNotice({ desktop, upd, onDownload, onClose }: {
  desktop: DesktopApi; upd: DesktopUpdateStatus; onDownload: () => void; onClose: (skip: boolean) => void;
}) {
  const t = useDesktopT();
  return (
    <section className="desktop-update-notice" role="dialog" aria-modal="false" aria-labelledby="desktop-update-notice-title">
      <header>
        <strong id="desktop-update-notice-title">{t("desktop.update.available").replace("{v}", upd.appVersion || "new")}</strong>
        {upd.mandatory
          ? <span className="desktop-update-required">{t("desktop.notice.mandatory")}</span>
          : <button type="button" className="desktop-notice-close" aria-label={t("desktop.notice.later")}
              title={t("desktop.notice.later")} onClick={() => onClose(false)}><IconX aria-hidden /></button>}
      </header>
      {upd.notes.length > 0 && (
        <div className="desktop-update-notes">
          <span>{t("desktop.notice.notes")}</span>
          <ul>{upd.notes.map((note, i) => <li key={i}>{note}</li>)}</ul>
        </div>
      )}
      {upd.state === "downloading" ? (
        <div className="desktop-update-progress">
          <div className="desktop-bar"><span style={{ width: `${Math.min(100, Math.max(4, upd.progressPct))}%` }} /></div>
          <small className="num">{t("desktop.update.downloading").replace("{p}", String(upd.progressPct)).replace("{r}", String(upd.reusedFiles))}</small>
        </div>
      ) : <UpdateAction desktop={desktop} upd={upd} onDownload={onDownload} />}
      {!upd.mandatory && (
        <div className="desktop-notice-foot">
          <button type="button" className="linkish" onClick={() => onClose(false)}>{t("desktop.notice.later")}</button>
          <button type="button" className="linkish" onClick={() => onClose(true)}>{t("desktop.notice.skip")}</button>
        </div>
      )}
    </section>
  );
}

export function DesktopMenu({ desktop, children }: { desktop: DesktopApi; children?: ReactNode }) {
  const t = useDesktopT();
  const { capabilities } = useRuntime();
  const pop = usePopover<HTMLDivElement>();
  const list = useRef<HTMLDivElement>(null);
  useFocusOnOpen(pop.open, list, "[role=menuitem]");
  const [info, setInfo] = useState<DesktopInfo | null>(null);
  const [account, setAccount] = useState<DesktopAccount | null>(null);
  const [upd, setUpd] = useState<DesktopUpdateStatus | null>(null);
  const [status, setStatus] = useState<Status>({ kind: "idle" });
  const [marks, setMarks] = useState(updatePromptMarks);
  const [noticeShown, setNoticeShown] = useState(false);
  // True while the reader's own "check for updates" request is in flight: the daemon may still
  // answer `idle` for a moment, and only then must `idle` not undo the page's "checking".
  const manualCheck = useRef(false);

  // Once the SPA renders cleanly inside the desktop client, confirm any pending hot-update overlay,
  // then keep reading the daemon's update status: its own background check lands a few seconds after
  // start, so the first reads come early and later ones every ten minutes (local, never a network call).
  useEffect(() => {
    desktop.confirmUpdates().catch(() => {});
    let live = true;
    let id = 0;
    let step = 0;
    const read = () => {
      desktop.updatesStatus().then((next) => {
        // A local action (download, manual check) owns the state while it runs.
        if (live) setUpd((current) => (current && ["downloading", "checking"].includes(current.state) ? current : next));
      }, () => {});
      const delay = STATUS_POLL_MS[step] ?? STATUS_POLL_STEADY_MS;
      step += 1;
      if (live) id = window.setTimeout(read, delay);
    };
    read();
    return () => { live = false; window.clearTimeout(id); };
  }, [desktop]);

  useEffect(() => {
    if (!pop.open) return;
    let live = true;
    desktop.info().then((value) => { if (live) setInfo(value); }, () => {});
    desktop.account().then((value) => { if (live) setAccount(value); }, () => {});
    desktop.updatesStatus().then((value) => { if (live) setUpd(value); }, () => {});
    return () => { live = false; };
  }, [pop.open, desktop]);

  // Poll download progress while an incremental delta update is staging.
  useEffect(() => {
    if (upd?.state !== "downloading" && upd?.state !== "checking") return;
    let live = true;
    let id: number;
    const poll = async () => {
      try {
        const next = await desktop.updatesStatus();
        // A "checking" the page merely observed is the daemon's background check; when that fails
        // silently the daemon is `idle` again, and so is the page (it used to stay "checking").
        if (live && !(manualCheck.current && next.state === "idle")) {
          setUpd((current) => current?.state === upd.state ? next : current);
        }
      } catch { /* The next poll retries while the updater is active. */ }
      if (live) id = window.setTimeout(poll, 500);
    };
    id = window.setTimeout(poll, 500);
    return () => { live = false; window.clearTimeout(id); };
  }, [upd?.state, desktop]);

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
  const checkUpdates = async () => {
    manualCheck.current = true;
    setUpd((prev) => (prev ? { ...prev, state: "checking", error: "" } : null));
    try {
      setUpd(await desktop.checkUpdates());
    } catch {
      setUpd(null);
      setStatus({ kind: "failed" });
    } finally {
      manualCheck.current = false;
    }
  };
  const downloadUpdates = async () => {
    try {
      setUpd(await desktop.downloadUpdates());
    } catch {
      setStatus({ kind: "failed" });
    }
  };

  const pack = info?.dataPack;
  const env = capabilities.environment;
  const packLine = [pack?.season ?? env.season, pack?.rule ?? env.rule, pack?.asOf ?? env.asOf].filter(Boolean).join(" · ");
  const packSource = pack?.source === "bundled" ? "desktop.data.bundled"
    : pack?.source === "user_update" ? "desktop.data.updated" : null;
  const acc = account ? accountLine(t, account) : null;
  const hasBadge = updateInHand(upd);
  const prompt = upd && !pop.open && (noticeShown || shouldPromptUpdate(upd, marks)) && (updateInHand(upd) || upd.state === "downloading");
  useEffect(() => { if (prompt) setNoticeShown(true); }, [prompt]);
  const closeNotice = (skip: boolean) => {
    if (!upd) return;
    (skip ? skipVersion : remindLater)(upd.latestBuildSeq);
    setMarks(updatePromptMarks());
    setNoticeShown(false);
  };

  return (
    <div className="desktop-entry" ref={pop.wrap} onBlur={pop.onBlur}>
      <button ref={pop.trigger} type="button" className={`topbar-tool${pop.open ? " on" : ""}`}
        aria-haspopup="menu" aria-expanded={pop.open} aria-label={t("desktop.menu")} title={t("desktop.menu")}
        onClick={() => { pop.toggle(); setStatus({ kind: "idle" }); }}>
        <IconDeviceDesktopCog aria-hidden />
        {hasBadge && <span className="desktop-badge" aria-hidden />}
      </button>
      {pop.open && (
        <div ref={list} className="desktop-pop" role="menu" aria-label={t("desktop.menu")}
          onKeyDown={(event) => roveFocus(event, "[role=menuitem]")}>
          <div className="desktop-pop-head">
            <strong>Quark Drive</strong>
            {info && (
              <span className="num">
                {t("desktop.version").replace("{v}", info.daemonVersion)}
                {info.buildSeq ? ` #${info.buildSeq}` : ""}
              </span>
            )}
          </div>
          {children}
          <dl className="desktop-facts">
            <div>
              <dt>{t("desktop.account")}</dt>
              <dd>
                {acc ? <span className={`desktop-dot ${acc.tone}`}>{acc.text}</span> : <span className="desktop-wait">…</span>}
                {account?.enforced && (
                  <a role="menuitem" className="desktop-link" href="/account">
                    {t("desktop.account.manage")}<IconChevronRight aria-hidden />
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

          <div className="desktop-update-box">
            <div className="desktop-update-head">
              <span>{t("desktop.update")}</span>
              {upd?.state === "up_to_date" && <small className="ok">{t("desktop.update.latest")}</small>}
              {upd?.state === "available" && (
                <small className="warn">{t("desktop.update.available").replace("{v}", upd.appVersion || "new")}</small>
              )}
            </div>
            {upd?.state === "downloading" && (
              <div className="desktop-update-progress">
                <div className="desktop-bar"><span style={{ width: `${Math.min(100, Math.max(4, upd.progressPct))}%` }} /></div>
                <small className="num">
                  {t("desktop.update.downloading")
                    .replace("{p}", String(upd.progressPct))
                    .replace("{r}", String(upd.reusedFiles))}
                  {upd.totalBytes > 0 ? ` · ${fmtBytes(upd.downloadedBytes)}/${fmtBytes(upd.totalBytes)}` : ""}
                </small>
              </div>
            )}
            {upd?.error && <p className="desktop-status failed">{upd.error}</p>}
            {upd && updateActionable(upd) ? (
              <UpdateAction desktop={desktop} upd={upd} role="menuitem" onDownload={() => void downloadUpdates()} />
            ) : (
              <button type="button" role="menuitem" className="desktop-row"
                disabled={upd?.state === "checking" || upd?.state === "downloading"}
                onClick={() => void checkUpdates()}>
                <IconCloudDownload aria-hidden />
                <b>{t(upd?.state === "checking" ? "desktop.update.checking" : "desktop.update.check")}</b>
              </button>
            )}
          </div>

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
      {prompt && upd && <UpdateNotice desktop={desktop} upd={upd} onDownload={() => void downloadUpdates()} onClose={closeNotice} />}
    </div>
  );
}
