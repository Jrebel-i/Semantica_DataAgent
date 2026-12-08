import { useId, useState, type ReactNode } from "react";
import "./theme.css";

export type ProvenanceStatus = "verified" | "inferred" | "stale" | "conflicted";
export type ProvenanceTuple = readonly [boolean, boolean, boolean];

export const PROVENANCE_TICK_AXES = ["L0a", "L1", "L2"] as const;

export const PROVENANCE_STATUS_META: Record<
  ProvenanceStatus,
  { label: string }
> = {
  verified: { label: "可信" },
  inferred: { label: "推导" },
  stale: { label: "过期" },
  conflicted: { label: "冲突" },
};

export function provenanceTickPattern(ticks: ProvenanceTuple): string {
  return ticks.map((filled) => (filled ? "▪" : "▫")).join("");
}

export function describeProvenanceTicks(
  ticks: ProvenanceTuple,
  status: ProvenanceStatus,
): string {
  const sources = PROVENANCE_TICK_AXES.map(
    (axis, index) => `${axis} ${ticks[index] ? "有" : "无"}`,
  ).join("，");
  return `来源刻度：${sources}；${PROVENANCE_STATUS_META[status].label}`;
}

export interface ProvenanceTicksProps {
  ticks: ProvenanceTuple;
  status: ProvenanceStatus;
  evidence?: ReactNode;
  statusLabel?: string;
  ariaLabel?: string;
  evidenceLabel?: string;
  emptyEvidenceLabel?: string;
  defaultExpanded?: boolean;
  expanded?: boolean;
  onExpandedChange?: (expanded: boolean) => void;
  className?: string;
}

export function ProvenanceTicks({
  ticks,
  status,
  evidence,
  statusLabel,
  ariaLabel,
  evidenceLabel = "证据链",
  emptyEvidenceLabel = "暂无证据链",
  defaultExpanded = false,
  expanded,
  onExpandedChange,
  className,
}: ProvenanceTicksProps) {
  const [uncontrolledExpanded, setUncontrolledExpanded] =
    useState(defaultExpanded);
  const panelId = useId();
  const controlled = expanded !== undefined;
  const open = controlled ? expanded : uncontrolledExpanded;
  const label = statusLabel ?? PROVENANCE_STATUS_META[status].label;
  const accessibleLabel = ariaLabel ?? describeProvenanceTicks(ticks, status);

  const toggle = () => {
    const next = !open;
    if (!controlled) setUncontrolledExpanded(next);
    onExpandedChange?.(next);
  };

  return (
    <div
      className={["sda-provenance", className].filter(Boolean).join(" ")}
      data-status={status}
    >
      <button
        aria-controls={panelId}
        aria-expanded={open}
        aria-label={accessibleLabel}
        className="sda-provenance__trigger"
        onClick={toggle}
        type="button"
      >
        <span aria-hidden="true" className="sda-provenance__ticks">
          {ticks.map((filled, index) => (
            <span
              className="sda-provenance__tick"
              data-filled={filled ? "true" : "false"}
              key={PROVENANCE_TICK_AXES[index]}
            >
              {filled ? "▪" : "▫"}
            </span>
          ))}
        </span>
        <span className="sda-provenance__label">{label}</span>
      </button>
      <div
        aria-label={evidenceLabel}
        className="sda-provenance__evidence"
        hidden={!open}
        id={panelId}
        role="region"
      >
        {evidence ?? emptyEvidenceLabel}
      </div>
    </div>
  );
}
