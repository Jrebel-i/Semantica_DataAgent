import { useEffect } from "react";
import { KnowledgePage } from "../KnowledgePage";
import type { Messages } from "../i18n";
import { hrefFor, parseRef } from "../refs";

export function EffectivePage({
  token,
  messages,
  project,
  initialRef,
  generation,
  originHref,
  onReturnToOrigin,
  onNavigate,
}: {
  token: string;
  messages: Messages;
  project?: string;
  initialRef?: string;
  generation?: string;
  originHref?: string;
  onReturnToOrigin?: () => void;
  onNavigate: (path: string) => void;
}) {
  const parsedRef = initialRef ? parseRef(initialRef) : null;
  const refKind = parsedRef?.kind.toLowerCase();
  const fieldRefHref =
    initialRef && refKind === "field"
      ? hrefFor(initialRef, { project: project ?? "" })
      : null;

  useEffect(() => {
    if (fieldRefHref) onNavigate(fieldRefHref);
  }, [onNavigate, fieldRefHref]);

  return (
    <div className="effective-page">
      <header className="effective-banner">
        <div className="effective-rule" aria-hidden="true">
          <span />
          <span />
          <span />
        </div>
        <div>
          <strong>{messages.effectiveBanner}</strong>
          <p className="muted">{messages.effectiveWriteRemoved}</p>
        </div>
        <span className="effective-generation">
          {messages.effectiveGeneration.replace(
            "{generation}",
            generation || "—",
          )}
        </span>
      </header>
      <KnowledgePage
        token={token}
        messages={messages}
        initialProject={project}
        initialRef={initialRef}
        originHref={originHref}
        onReturnToOrigin={onReturnToOrigin}
        readOnly
        generation={generation}
        onNavigate={onNavigate}
      />
    </div>
  );
}
