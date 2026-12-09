import { KnowledgePage } from "../KnowledgePage";
import type { Messages } from "../i18n";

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
        showTables={false}
        generation={generation}
        onNavigate={onNavigate}
      />
    </div>
  );
}
