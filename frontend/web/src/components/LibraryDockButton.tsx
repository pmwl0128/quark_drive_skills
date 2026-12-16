import { IconPokeball } from "@tabler/icons-react";
import { useT } from "../i18n.ts";
import { useLibraryWorkspace } from "../lib/library/workspace.tsx";

export function LibraryDockButton({ preload }: { preload: () => void }) {
  const t = useT();
  const { open, setOpen } = useLibraryWorkspace("open", "setOpen");
  return (
    <button type="button" className="topbar-tool dock-toggle" aria-expanded={open}
      aria-controls={open ? "library-dock" : undefined} title={t("library.open")}
      onClick={() => setOpen(!open)} onPointerEnter={preload} onFocus={preload}>
      <IconPokeball aria-hidden />
      <span>{t("library.entry")}</span>
    </button>
  );
}
