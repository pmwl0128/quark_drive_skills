import type { ReactNode } from "react";
import { TACTICAL_BUILD, useTactical } from "../lib/skin.ts";
import { useSectionMark } from "../lib/shellNav.ts";

export function PageHeader({
  title,
  titleAside,
  description,
  children,
  className,
  sticky = false,
}: {
  title: ReactNode;
  /** Controls that belong to the title itself (kept outside the heading element, right after it). */
  titleAside?: ReactNode;
  description?: ReactNode;
  children?: ReactNode;
  className?: string;
  /** Keep the title and its controls (the page's tabs) under the top bar while the page scrolls.
   * The lead is not part of it: it sits under the ruled header and scrolls away with the page. */
  sticky?: boolean;
}) {
  const skinOn = useTactical();
  const mark = useSectionMark();
  const tactical = TACTICAL_BUILD && skinOn;
  // The tactical skin sets every header as the same banner, so a page that pins its header in the
  // classic look (the tabs under the top bar) keeps the banner here like every other section.
  const pinned = sticky && !tactical;
  // The tactical skin sets the header as a banner: the section's number as an outlined ghost, and an
  // English caption under the title. Both are decoration, hidden from assistive technology.
  const caption = tactical && mark.caption ? <span className="page-caption" aria-hidden>{mark.caption}</span> : null;
  const header = (
    <header className={`page-header${pinned ? " page-header-sticky" : ""}${className ? ` ${className}` : ""}`}>
      {tactical && mark.index && <span className="page-index" aria-hidden>{mark.index}</span>}
      <div className="page-heading-row">
        {titleAside ? (
          <div className="page-title-group">
            <h1 className="page-title">{title}</h1>
            {titleAside}
          </div>
        ) : <h1 className="page-title">{title}</h1>}
        {caption}
        {children && <div className="page-heading-actions">{children}</div>}
      </div>
      {!pinned && description && <p className="page-lead">{description}</p>}
    </header>
  );
  if (!pinned || !description) return header;
  return <>{header}<p className="page-lead page-lead-detached">{description}</p></>;
}
