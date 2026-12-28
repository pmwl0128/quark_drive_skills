import { EscapeLayers } from "./components/EscapeLayers.tsx";
import "./components/build/styles.fields.css";
import { usePopover } from "./lib/popover.ts";
import { useSpriteMode, chooseSpriteMode } from "./lib/spriteMode.ts";
import { STAGE_ARENAS, useStageArena, chooseStageArena } from "./lib/stageArena.ts";
import "./settings.css";
import { IconAdjustmentsHorizontal, IconChevronRight, IconClock, IconUsers, IconX } from "@tabler/icons-react";
import { Component, Suspense, lazy, useEffect, useLayoutEffect, useRef, useState, type ComponentType, type ReactNode } from "react";
import { Link, Navigate, NavLink, Route, Routes, useLocation } from "react-router-dom";
import { signalAppReady } from "./appReady.ts";
import { BRAND_LOGO } from "./assets/icons.ts";
import { PageRailProvider, SearchEntry, useSiteSearch } from "./components/SideRail.tsx";
import { LibraryDockButton } from "./components/LibraryDockButton.tsx";
import { SiteFooter } from "./components/SiteFooter.tsx";
import { ThemeToggle } from "./components/ThemeToggle.tsx";
import { useThemePreference, type ThemePreference } from "./lib/theme.ts";
import { TACTICAL_BUILD, setSkin, useSkin } from "./lib/skin.ts";
import { ShellNavContext } from "./lib/shellNav.ts";
import { LibraryWorkspaceProvider, useLibraryWorkspace } from "./lib/library/workspace.tsx";
import { LangContext, detectLang, saveLang, useLang, useT, type Lang } from "./i18n.ts";
import { HomePage } from "./pages/HomePage.tsx";
import { RuntimeProvider, useRuntime } from "./runtime/context.tsx";
import { ToastProvider } from "./components/Toast.tsx";
import { preloadable } from "./lib/preloadable.ts";
import { BattleNavItem } from "./components/BattleNavItem.tsx";
import { StorageFailureNotice } from "./components/StorageFailureNotice.tsx";

// Keep the home launchpad in the entry chunk and split every other surface. Navigation intent
// preloads the relevant module, so desktop hover/keyboard focus hides the network boundary while a
// direct URL still downloads only the page it needs.
const loadRankingPage = () => import("./pages/RankingPage.tsx");
const loadDexPage = () => import("./pages/DexPage.tsx");
const loadPokemonPage = () => import("./pages/PokemonPage.tsx");
const loadMetaPage = () => import("./pages/MetaPage.tsx");
const loadMatchupPage = () => import("./pages/MatchupPage.tsx");
const loadCalcPage = () => import("./pages/CalcPage.tsx");
const loadAssistantPage = () => import("./pages/AssistantPage.tsx");
const loadTeamsPage = () => import("./pages/TeamsPage.tsx");
const loadUepPages = () => import("./pages/uep/index.ts");
const replayPageModules = import.meta.env.VITE_ENABLE_REPLAY === "1"
  ? import.meta.glob<{ ReplayWorkbenchPage: ComponentType; BattleLogPage: ComponentType }>("./pages/replay/index.ts")
  : {};
const loadReplayPage = replayPageModules["./pages/replay/index.ts"];
const battlePageModules = import.meta.env.VITE_ENABLE_BATTLE === "1"
  ? import.meta.glob<{ BattleClientPage: ComponentType<{ onLiveChange?: (live: boolean) => void }> }>("./pages/battle/index.ts")
  : {};
const loadBattlePage = battlePageModules["./pages/battle/index.ts"];
const showdownModules = import.meta.env.VITE_ENABLE_BATTLE === "1"
  ? import.meta.glob<{ ShowdownLogPage: ComponentType }>("./pages/battle/ShowdownLog.tsx")
  : {};
const loadShowdownLog = showdownModules["./pages/battle/ShowdownLog.tsx"];
const clientAdminModules = import.meta.env.VITE_PUBLIC_BUNDLE === "1"
  ? {}
  : import.meta.glob<{ ClientAdminPage: ComponentType }>("./pages/client-admin/index.ts");
const loadClientAdminPage = clientAdminModules["./pages/client-admin/index.ts"];
const LocalHomePage = lazy(() => import("./pages/LocalHomePage.tsx").then(m => ({ default: m.LocalHomePage })));
// Only a runtime with a session feed can lose it; the online entry never loads this.
const DesktopMenu = lazy(() => import("./components/desktop/DesktopMenu.tsx").then(m => ({ default: m.DesktopMenu })));
const ConnectionNotice = lazy(() => import("./components/session/ConnectionNotice.tsx").then(m => ({ default: m.ConnectionNotice })));

const RankingPage = lazy(() => loadRankingPage().then((m) => ({ default: m.RankingPage })));
const DexPage = lazy(() => loadDexPage().then((m) => ({ default: m.DexPage })));
const PokemonPage = lazy(() => loadPokemonPage().then((m) => ({ default: m.PokemonPage })));
const MetaPage = lazy(() => loadMetaPage().then((m) => ({ default: m.MetaPage })));
const MatchupPage = lazy(() => loadMatchupPage().then((m) => ({ default: m.MatchupPage })));
const CalcPage = lazy(() => loadCalcPage().then((m) => ({ default: m.CalcPage })));
const AssistantPage = lazy(() => loadAssistantPage().then((m) => ({ default: m.AssistantPage })));
const TeamsPage = lazy(() => loadTeamsPage().then((m) => ({ default: m.TeamsPage })));
// Non-navigation lazy print route for P3b pre-match Bring Sheet (zero entry-chunk impact).
const BringSheetPage = lazy(() => import("./pages/BringSheetPage.tsx").then((m) => ({ default: m.BringSheetPage })));
// The environment search pages without their own fall back to, and the library dock (with the storage
// code under it), are fetched on intent — a hover or focus of their entry — and open without a wait.
const MetaSearch = preloadable(() => import("./components/MetaSearch.tsx").then((m) => ({ default: m.MetaSearch })));
const LibraryDock = preloadable(() => import("./components/library/LibraryDock.tsx")
  .then((m) => ({ default: m.LibraryDock })));
// Both local UEP pages intentionally share one chunk; online runtimes never request it.
const SessionsPage = lazy(() => loadUepPages().then((m) => ({ default: m.SessionsPage })));
const SessionPage = lazy(() => loadUepPages().then((m) => ({ default: m.SessionPage })));
// Opt-in Replay Workbench chunk (VITE_ENABLE_REPLAY=1); default public builds omit it completely.
const ReplayWorkbenchPage = loadReplayPage
  ? lazy(() => loadReplayPage().then((m) => ({ default: m.ReplayWorkbenchPage })))
  : null;
// The local battle log shares the replay chunk: it only exists where the workbench does.
const BattleLogPage = loadReplayPage
  ? lazy(() => loadReplayPage().then((m) => ({ default: m.BattleLogPage })))
  : null;
// Opt-in Battle Client chunk (VITE_ENABLE_BATTLE=1); default public builds omit it completely.
const BattleClientPage = loadBattlePage
  ? lazy(() => loadBattlePage().then((m) => ({ default: m.BattleClientPage })))
  : null;
// Saved Showdown protocols are available in a client-only build too.
const ShowdownLogPage = loadShowdownLog
  ? lazy(() => loadShowdownLog().then((m) => ({ default: m.ShowdownLogPage })))
  : null;
// Owner-only public-beta PC client user & telemetry admin chunk (omitted from public publish.py exports).
const ClientAdminPage = loadClientAdminPage
  ? lazy(() => loadClientAdminPage().then((m) => ({ default: m.ClientAdminPage })))
  : null;

function NavItem({ to, label, badge, live, preload, end = false }: {
  to: string;
  label: string;
  badge?: string;
  /** A pulsing dot with this accessible label: something on that page is still running. */
  live?: string;
  preload?: () => Promise<unknown>;
  end?: boolean;
}) {
  return (
    <NavLink to={to} end={end} className={({ isActive }) => (isActive ? "active" : "")}
      onPointerEnter={preload} onFocus={preload} title={live}>
      {label}
      {badge ? <span className="nav-beta-tag">{badge}</span> : null}
      {live ? <span className="nav-live-dot" role="status" aria-label={live} /> : null}
    </NavLink>
  );
}

function RouteLoading() {
  const t = useT();
  return <div className="spinner route-loading" role="status" aria-live="polite">{t("state.loading")}</div>;
}

function PageCrashFallback() {
  const t = useT();
  return (
    <main className="content" role="alert">
      <section className="panel route-missing">
        <h1>{t("state.pageCrashTitle")}</h1>
        <p>{t("state.pageCrashBody")}</p>
        <button type="button" className="primary-btn" onClick={() => window.location.reload()}>
          {t("state.reload")}
        </button>
      </section>
    </main>
  );
}

class AppErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch(error: Error) {
    console.error("UI render failed", error);
    signalAppReady();
  }

  render() {
    return this.state.failed ? <PageCrashFallback /> : this.props.children;
  }
}

/** Sits beside the routes inside their Suspense boundary, so it commits only together with the first page. */
function FirstScreenReady() {
  useEffect(() => {
    signalAppReady();
  }, []);
  return null;
}

/** A route change starts at the top — unless the link names a section of the page (`/#home-install`),
 * which is then scrolled into view once it has rendered (a page may still be loading its parts). */
function RouteScrollReset() {
  const { pathname, hash } = useLocation();
  const landing = useRef(true);
  useEffect(() => {
    const first = landing.current;
    landing.current = false;
    const id = hash ? decodeURIComponent(hash.slice(1)) : "";
    if (!id) {
      // Only a move between pages resets: a fresh load already starts at the top (or where the browser
      // restores it), and scrolling there would force the first page's layout inside the render.
      if (!first) window.scrollTo({ top: 0, left: 0 });
      return;
    }
    // Parts above the section may still be loading and push it down: align again a few times while
    // the page settles, and stop the moment the reader scrolls on their own.
    let frame = 0;
    let tries = 0;
    let stopped = false;
    const timers: number[] = [];
    const stop = () => { stopped = true; };
    const align = () => { if (!stopped) document.getElementById(id)?.scrollIntoView({ block: "start" }); };
    const seek = () => {
      if (document.getElementById(id)) {
        align();
        for (const ms of [250, 600, 1200, 2000]) timers.push(window.setTimeout(align, ms));
      } else if (tries++ < 60) frame = requestAnimationFrame(seek);
      else window.scrollTo({ top: 0, left: 0 });
    };
    const events = ["wheel", "touchstart", "keydown"] as const;
    for (const name of events) window.addEventListener(name, stop, { passive: true });
    seek();
    return () => {
      cancelAnimationFrame(frame);
      for (const timer of timers) window.clearTimeout(timer);
      for (const name of events) window.removeEventListener(name, stop);
    };
  }, [pathname, hash]);
  return null;
}

function MissingRoute() {
  const t = useT();
  return (
    <section className="panel route-missing" role="status">
      <h1>{t("route.missingTitle")}</h1>
      <p>{t("route.missingBody")}</p>
      <NavLink className="primary-btn" to="/">{t("route.home")}</NavLink>
    </section>
  );
}

/** The site search on a page without its own. */
function FallbackSearch() {
  const { slot, fallbackOpen } = useSiteSearch();
  if (slot || !fallbackOpen) return null;
  return <MetaSearch />;
}

/** The dock, once opened: the shell owns it, so it stays open across pages. */
function LibraryDockLayer() {
  const { open } = useLibraryWorkspace("open");
  if (!open) return null;
  return <LibraryDock />;
}

function Shell({ theme, setTheme }: { theme: ThemePreference; setTheme: (theme: ThemePreference) => void }) {
  const skin = useSkin();
  const tactical = TACTICAL_BUILD && skin === "tq";
  const topbar = useRef<HTMLElement>(null);
  useEffect(() => {
    const node = topbar.current;
    if (!node) return;
    // The observer reports the bar's height from the browser's own layout pass, before that frame is
    // painted, so nothing forces a layout here; the value is written only when it differs from the
    // stylesheet's (styles.css :root), which spares the whole page a second style pass.
    const root = document.documentElement;
    const observer = new ResizeObserver(([entry]) => {
      const height = entry?.borderBoxSize?.[0]?.blockSize ?? node.getBoundingClientRect().height;
      const value = `${Math.ceil(height)}px`;
      if (getComputedStyle(root).getPropertyValue("--topbar-offset").trim() !== value) root.style.setProperty("--topbar-offset", value);
    });
    observer.observe(node);
    return () => { observer.disconnect(); root.style.removeProperty("--topbar-offset"); };
  }, []);
  const { adapter, capabilities, can, battleMediaBase, battleMedia3d } = useRuntime();
  const t = useT();
  const { lang, setLang } = useLang();
  const sprite = useSpriteMode();
  const stageArena = useStageArena();
  const settings = usePopover();
  const nav = useRef<HTMLElement>(null);
  const { pathname, search } = useLocation();
  useEffect(() => {
    // A narrow window (the desktop client's pinned mini window, a phone) scrolls the section rail;
    // keep the current section in view instead of leaving it clipped at the edge.
    const reveal = () => {
      const bar = nav.current;
      const active = bar?.querySelector<HTMLElement>("a.active");
      if (!bar || !active || bar.scrollWidth <= bar.clientWidth) return;
      const a = active.getBoundingClientRect();
      const b = bar.getBoundingClientRect();
      if (a.left < b.left || a.right > b.right) bar.scrollBy({ left: a.left - b.left - (b.width - a.width) / 2 });
    };
    // The rail's width also changes without a window resize (a lazy top-bar tool arriving), so watch
    // the rail itself; the observer's first callback covers the initial check.
    const bar = nav.current;
    if (!bar) return;
    const observer = new ResizeObserver(reveal);
    observer.observe(bar);
    return () => observer.disconnect();
  }, [pathname]);
  // The bar's sections in order, read back from the bar itself, so a page header can carry its
  // section's number (tactical skin) without a second copy of the bar's visibility rules.
  const [navOrder, setNavOrder] = useState<readonly string[]>([]);
  useLayoutEffect(() => {
    const bar = nav.current;
    if (!bar) return;
    const next = Array.from(bar.children, (el) => el.getAttribute("href")
      ?? (el.classList.contains("nav-battle-trigger") ? "/battle" : ""));
    setNavOrder((prev) => (prev.length === next.length && prev.every((v, i) => v === next[i]) ? prev : next));
  });
  const showAssistant = (can("team.validate") && !!adapter.diagnose)
    || (can("llm.qa") && !!adapter.qa)
    || (can("llm.builder") && !!adapter.builder);
  const showReplay = Boolean(
    ReplayWorkbenchPage
    && adapter.replay
    && (capabilities.capabilities.includes("replay.workbench")
      || capabilities.capabilities.includes("replay.api")),
  );
  const showBattleLog = Boolean(
    showReplay
    && BattleLogPage
    && adapter.battleLog
    && capabilities.capabilities.includes("battle.log"),
  );
  const showBattle = Boolean(
    BattleClientPage
    && adapter.battle
    && capabilities.capabilities.includes("battle.client"),
  );
  // The battle client stays mounted once opened, hidden on other pages, so a live battle (its
  // connection, rooms and stage) is still there when the reader comes back.
  const battleHere = showBattle && pathname.replace(/\/+$/, "") === "/battle";
  const [battleKept, setBattleKept] = useState(false);
  const [battleLive, setBattleLive] = useState(false);
  useEffect(() => { if (battleHere) setBattleKept(true); }, [battleHere]);
  const showBasic = !adapter.desktop || can("meta.rank");
  const home = showBasic ? "/" : showBattle ? "/battle" : "/replay";
  const preferences = (
    <div className="qd-preferences">
      <div className="qd-setting"><span>{t("a11y.language")}</span>
        <div role="group" aria-label={t("a11y.language")}>
          {(["zh", "en", "ja"] as const).map((id) => <button key={id} type="button"
            aria-pressed={lang === id} onClick={() => setLang(id)}>{{ zh: "中文", en: "English", ja: "日本語" }[id]}</button>)}
        </div>
      </div>
      <div className="qd-setting"><span>{t("theme.selector")}</span><ThemeToggle theme={theme} onChange={setTheme} /></div>
      {TACTICAL_BUILD && (
        <div className="qd-setting"><span>{t("settings.skin")}</span>
          <div role="group" aria-label={t("settings.skin")}>
            {(["tq", "classic"] as const).map((id) => <button key={id} type="button" aria-pressed={skin === id}
              onClick={() => setSkin(id)}>{t(`settings.skin.${id}`)}</button>)}
          </div>
        </div>
      )}
      {battleMediaBase && battleMedia3d !== false && (
        <div className="qd-setting"><span>{t("settings.sprite")}</span>
          <div role="group" aria-label={t("settings.sprite")}>
            <button type="button" aria-pressed={sprite === "champions"} onClick={() => chooseSpriteMode("champions")}>3D</button>
            <button type="button" aria-pressed={sprite === "classic"} onClick={() => chooseSpriteMode("classic")}>{t("settings.pixel")}</button>
          </div>
        </div>
      )}
      {(showReplay || showBattle) && (
        <div className="qd-setting"><span>{t("settings.stage")}</span>
          <div role="group" aria-label={t("settings.stage")}>
            {STAGE_ARENAS.map((id) => (
              <button key={id} type="button" aria-pressed={stageArena === id}
                onClick={() => chooseStageArena(id)}>{t(`settings.stage.${id}`)}</button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
  const showClientAdmin = Boolean(
    ClientAdminPage
    && adapter.clientUsersAdmin
    && capabilities.capabilities.includes("admin.client_users"),
  );
  const isObsBroadcast = Boolean(
    showReplay
    && ReplayWorkbenchPage
    && pathname === "/replay"
    && new URLSearchParams(search).get("streamer") === "obs",
  );
  if (isObsBroadcast && ReplayWorkbenchPage) {
    return (
      <div className="sm-obs-shell">
        <EscapeLayers />
        <Suspense fallback={null}>
          <ReplayWorkbenchPage />
          <FirstScreenReady />
        </Suspense>
      </div>
    );
  }
  return (
    <div className="shell">
      <EscapeLayers />
      <RouteScrollReset />
      <a className="skip-link" href="#main-content">{t("a11y.skipContent")}</a>
      <header ref={topbar} className="topbar">
        {/* First in the bar, on every page: the site search (components/SideRail.tsx). */}
        {showBasic && <SearchEntry onFallbackIntent={() => void MetaSearch.preload().catch(() => {})} />}
        <Link className="logo" to={home} aria-label={t("nav.home")}>
          <img src={BRAND_LOGO} alt="" aria-hidden />
          {/* The desktop client is plain "Quark Drive", like its window title and installer. */}
          <span className="logo-text">Quark Drive{adapter.desktop ? null : <>{" "}<span className="logo-sub">{adapter.runtime === "local" ? "Console" : "Web"}</span></>}</span>
          {tactical && <small className="logo-tag" aria-hidden>{adapter.runtime === "local" ? "LOCAL OPS TERMINAL" : "WEB TERMINAL"}</small>}
        </Link>
        <nav ref={nav} aria-label={t("a11y.primaryNav")}>
          {showBasic && <NavItem to="/ranking" label={t("nav.ranking")} preload={loadRankingPage} />}
          {!adapter.desktop && <NavItem to="/dex" label={t("nav.dex")} preload={loadDexPage} />}
          {can("calc.damage") && (
            <NavItem to="/calc" label={t("nav.calc")} preload={loadCalcPage} />
          )}
          {can("team.matchup") && (
            <NavItem to="/matchup" label={t("nav.matchup")} preload={loadMatchupPage} />
          )}
          {showAssistant && (
            <NavItem to="/assist" label={t("nav.assistant")} preload={loadAssistantPage} />
          )}
          {/* The library is the browser's own, so both runtimes have this page. */}
          {showBasic && <NavItem to="/teams" label={t("nav.teams")} preload={loadTeamsPage} />}
          {can("team.uep") && (
            <NavItem to="/sessions" label={t("nav.sessions")} preload={loadUepPages} />
          )}
          {showReplay && (
            <NavItem to="/replay" label={t("nav.replay")}
              badge={capabilities.capabilities.includes("replay.api") ? t("nav.test") : undefined} preload={loadReplayPage} />
          )}
          {showBattle ? (
            <NavItem to="/battle" label={t("nav.battle")} preload={loadBattlePage}
              live={battleLive && !battleHere ? t("nav.battleLive") : undefined} />
          ) : (
            /* Battle Lab is invite-only beta on its own origin: open a gentle anchored popover with
                the community QQ group for invite requests plus a direct link for existing testers.
                No client route and no preload of another app's chunk. */
            !adapter.desktop && <BattleNavItem />
          )}
          {(showBattleLog || showBattle) && (
            <NavItem to="/battles" label={t("nav.battleLog")} preload={showBattleLog ? loadReplayPage : loadShowdownLog} />
          )}
        </nav>
        {tactical && (
          <dl className="tq-tele" aria-label={t("shell.telemetry")} title={capabilities.deploymentId}>
            <div><dt>SEASON</dt><dd>{capabilities.environment.season}</dd></div>
            <div><dt>RULE</dt><dd>{capabilities.environment.rule}</dd></div>
            {capabilities.environment.asOf && (
              <div><dt>DATA</dt><dd>{capabilities.environment.asOf.slice(5).replace("-", ".")}</dd></div>
            )}
          </dl>
        )}
        {adapter.desktop ? (
          <Suspense fallback={null}><DesktopMenu desktop={adapter.desktop}>{preferences}</DesktopMenu></Suspense>
        ) : (
          <div className="qd-tools">
            <LibraryDockButton preload={() => void LibraryDock.preload().catch(() => {})} />
            <div className="qd-settings" ref={settings.wrap} onBlur={settings.onBlur}>
              <button type="button" className="topbar-tool qd-settings-trigger" ref={settings.trigger}
                aria-expanded={settings.open} aria-controls={settings.open ? "qd-settings" : undefined}
                aria-label={t("settings.title")} title={t("settings.title")} onClick={settings.toggle}>
                <IconAdjustmentsHorizontal aria-hidden />
              </button>
              {settings.open && (
                <section className="qd-settings-panel" id="qd-settings" aria-label={t("settings.title")}>
                  <div className="qd-settings-head">
                    <strong>{t("settings.title")}</strong>
                    <button type="button" aria-label={t("rail.close")} onClick={() => {
                      settings.setOpen(false);
                      settings.trigger.current?.focus();
                    }}><IconX size={17} aria-hidden /></button>
                  </div>
                  {preferences}
                  {showClientAdmin && (
                    <NavLink to="/admin/clients" className="qd-admin"
                      onPointerEnter={() => void loadClientAdminPage?.()}
                      onFocus={() => void loadClientAdminPage?.()} onClick={() => settings.setOpen(false)}>
                      <IconUsers size={17} aria-hidden />{t("settings.clientAdmin")}
                      <IconChevronRight size={15} aria-hidden />
                    </NavLink>
                  )}
                  <div className="qd-data-stamp" title={capabilities.deploymentId}>
                    <span className="num">{capabilities.environment.season} · {capabilities.environment.rule}</span>
                    {capabilities.environment.asOf && (
                      <span><IconClock size={14} aria-hidden />{t("settings.updated")}
                        <time className="num">{capabilities.environment.asOf}</time>
                      </span>
                    )}
                  </div>
                </section>
              )}
            </div>
          </div>
        )}
      </header>
      <LibraryDockLayer />
      <FallbackSearch />
      <ShellNavContext.Provider value={navOrder}>
      <main id="main-content" className="content" tabIndex={-1}>
        <StorageFailureNotice />
        {can("team.uep") && adapter.sessions ? <Suspense fallback={null}><ConnectionNotice /></Suspense> : null}
        <Suspense fallback={<RouteLoading />}>
          <Routes>
          {!showBasic && <Route path="/" element={<Navigate to={home} replace />} />}
          {showBasic && <>
          <Route path="/" element={adapter.runtime === "local" ? <LocalHomePage /> : <HomePage />} />
          <Route path="/ranking" element={<RankingPage />} />
          <Route path="/dex" element={adapter.desktop ? <Navigate to="/teams" replace /> : <DexPage />} />
          <Route path="/pokemon/:slug" element={<PokemonPage />} />
          <Route path="/meta/:slug" element={<MetaPage />} />
          <Route path="/trend" element={<Navigate to="/ranking?view=trend" replace />} />
          <Route path="/matchup" element={adapter.desktop ? <Navigate to="/teams" replace /> : <MatchupPage />} />
          <Route path="/calc" element={<CalcPage />} />
          <Route path="/teams" element={<TeamsPage />} />
          </>}
          {showAssistant && (
            <Route path="/assist" element={<AssistantPage />} />
          )}
          {can("llm.qa") && <Route path="/qa" element={<Navigate to="/assist" replace />} />}
          {can("llm.builder") && (
            <Route path="/builder" element={<Navigate to="/assist?tab=wizard" replace />} />
          )}
          {can("team.uep") && (
            <>
              <Route path="/sessions" element={<SessionsPage />} />
              <Route path="/sessions/:id" element={<SessionPage />} />
            </>
          )}
          {showReplay && ReplayWorkbenchPage && (
            <Route path="/replay" element={<ReplayWorkbenchPage />} />
          )}
          {showBattleLog && BattleLogPage && (
            <Route path="/battles" element={<BattleLogPage />} />
          )}
          {!showBattleLog && showBattle && ShowdownLogPage && (
            <Route path="/battles" element={<ShowdownLogPage />} />
          )}
          {showBattle && BattleClientPage && (
            /* Rendered below, outside the routes, so it survives leaving the page. */
            <Route path="/battle" element={null} />
          )}
          {ClientAdminPage && adapter.clientUsersAdmin && (
            <Route path="/admin/clients" element={<ClientAdminPage />} />
          )}
          <Route path="/sheet/:kind/:recordId" element={<BringSheetPage />} />
          <Route path="*" element={<MissingRoute />} />
          </Routes>
          {!battleHere && <FirstScreenReady />}
        </Suspense>
        {showBattle && BattleClientPage && (battleHere || battleKept) && (
          <div className="battle-keepalive" hidden={!battleHere}>
            <Suspense fallback={battleHere ? <RouteLoading /> : null}>
              <BattleClientPage onLiveChange={setBattleLive} />
              {battleHere && <FirstScreenReady />}
            </Suspense>
          </div>
        )}
      </main>
      </ShellNavContext.Provider>
      <SiteFooter />
    </div>
  );
}

/** App-level objects every page can reach: the page rail slot and the library workspace. */
function Workspace({ children }: { children: ReactNode }) {
  return (
    <PageRailProvider>
      <LibraryWorkspaceProvider>{children}</LibraryWorkspaceProvider>
    </PageRailProvider>
  );
}

// Lang state lives above RuntimeProvider so error screens localize too.
export function App() {
  const [lang, setLangState] = useState<Lang>(detectLang());
  const [theme, setTheme] = useThemePreference();
  useEffect(() => {
    document.documentElement.lang = { zh: "zh-CN", en: "en", ja: "ja" }[lang];
  }, [lang]);
  const setLang = (l: Lang) => {
    saveLang(l);
    setLangState(l);
  };
  return (
    <LangContext.Provider value={{ lang, setLang }}>
      <AppErrorBoundary>
        <RuntimeProvider>
          <ToastProvider>
            <Workspace>
              <Shell theme={theme} setTheme={setTheme} />
            </Workspace>
          </ToastProvider>
        </RuntimeProvider>
      </AppErrorBoundary>
    </LangContext.Provider>
  );
}
