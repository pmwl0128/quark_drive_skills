/** Top-bar Battle Lab entry: an anchored, non-blocking popover that gently explains the
 * invite-only beta and exposes the community QQ group (copy / invite link / optional QR) right
 * beside the direct outbound link for testers who already have an account or invite code. */
import { IconCopy, IconDeviceDesktop, IconDownload, IconExternalLink, IconQrcode, IconX } from "@tabler/icons-react";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useLocation } from "react-router-dom";
import qqCode from "../../../assets/community/qq-group-857634818.webp";
import { useT } from "../i18n.ts";
import { BATTLE_LAB_URL, DESKTOP_CLIENT_DOWNLOAD_URL, QQ_GROUP, QQ_INVITE_URL } from "../lib/links.ts";
import { useOutsidePress } from "../lib/popover.ts";
import { useEscapeLayer } from "./EscapeLayers.tsx";
import { useToast } from "./Toast.tsx";
import { useAnchoredPopover } from "./useAnchoredPopover.ts";

export function BattleNavItem() {
  const t = useT();
  const toast = useToast();
  const { pathname } = useLocation();
  const panelId = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const popup = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [showQr, setShowQr] = useState(false);

  const close = useCallback(() => {
    setOpen(false);
    setShowQr(false);
  }, []);
  const closeAndFocus = useCallback(() => {
    close();
    trigger.current?.focus();
  }, [close]);

  useEffect(() => { close(); }, [pathname, close]);
  useOutsidePress(open, [popup, trigger], close);
  useEscapeLayer(open, closeAndFocus, 50);

  const position = useAnchoredPopover(open, trigger, popup, {
    minWidth: 300,
    matchAnchor: false,
    align: "start",
    maxHeight: 520,
  });

  const copyGroup = async () => {
    try {
      await navigator.clipboard.writeText(QQ_GROUP);
      toast({ text: t("footer.qqCopied") });
    } catch {
      toast({ text: t("footer.copyFailed") });
    }
  };

  return (
    <>
      <button
        ref={trigger}
        type="button"
        className={`nav-battle-trigger${open ? " open" : ""}`}
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        onClick={() => setOpen((value) => !value)}
      >
        <span>{t("nav.battle")}</span>
        <span className="nav-beta-tag">{t("nav.beta")}</span>
      </button>
      {open && createPortal(
        <div
          ref={popup}
          id={panelId}
          className="battle-beta-popover"
          role="region"
          aria-label="Battle Lab"
          style={position}
        >
          <div className="battle-beta-head">
            <div className="battle-beta-title">
              <strong>Battle Lab</strong>
              <span className="battle-beta-pill">{t("battle.beta.badge")}</span>
            </div>
            <button
              type="button"
              className="battle-beta-close"
              aria-label={t("battle.beta.close")}
              onClick={closeAndFocus}
            >
              <IconX aria-hidden />
            </button>
          </div>
          <p className="battle-beta-body">{t("battle.beta.body")}</p>
          <div className="battle-beta-group">
            <div className="battle-beta-group-row">
              <a
                className="battle-beta-qq-link"
                href={QQ_INVITE_URL}
                target="_blank"
                rel="noopener noreferrer"
                title={t("battle.beta.join")}
              >
                <span>{t("footer.qqGroup")}</span>
                <span className="num">{QQ_GROUP}</span>
              </a>
              <div className="battle-beta-group-actions">
                <button type="button" className="battle-beta-icon-btn" onClick={() => void copyGroup()}>
                  <IconCopy aria-hidden />
                  <span>{t("footer.qqCopy")}</span>
                </button>
                <button
                  type="button"
                  className={`battle-beta-qr-btn${showQr ? " on" : ""}`}
                  aria-expanded={showQr}
                  aria-label={t("battle.beta.qrToggle")}
                  title={t("footer.qqScan")}
                  onClick={() => setShowQr((value) => !value)}
                >
                  <IconQrcode aria-hidden />
                </button>
              </div>
            </div>
            {showQr && (
              <div className="battle-beta-qr-wrap">
                <img src={qqCode} width="980" height="980" alt={t("footer.qqImageAlt")} decoding="async" />
              </div>
            )}
          </div>
          <a
            className="battle-beta-enter"
            href={BATTLE_LAB_URL}
            target="_blank"
            rel="noopener noreferrer"
            onClick={close}
          >
            <span>{t("battle.beta.enter")}</span>
            <IconExternalLink aria-hidden />
          </a>
          <div className="battle-beta-desktop">
            <div className="battle-beta-desktop-copy">
              <IconDeviceDesktop aria-hidden />
              <span>{t("desktop.beta.navHint")}</span>
            </div>
            {DESKTOP_CLIENT_DOWNLOAD_URL ? (
              <a
                className="battle-beta-desktop-btn"
                href={DESKTOP_CLIENT_DOWNLOAD_URL}
                target="_blank"
                rel="noopener noreferrer"
                onClick={close}
              >
                <IconDownload aria-hidden />
                <span>{t("desktop.beta.download")}</span>
              </a>
            ) : (
              <span className="battle-beta-desktop-tag">{t("desktop.beta.comingSoon")}</span>
            )}
          </div>
        </div>,
        document.body,
      )}
    </>
  );
}
