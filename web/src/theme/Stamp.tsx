import { useEffect, useRef, useState, type ReactNode } from "react";
import "./theme.css";

export type StampStatus = "verified" | "inferred" | "stale" | "conflicted";

export const STAMP_STATUS_META: Record<
  StampStatus,
  { label: string; mark: string }
> = {
  verified: { label: "可信", mark: "■" },
  inferred: { label: "推导", mark: "◇" },
  stale: { label: "过期", mark: "▤" },
  conflicted: { label: "冲突", mark: "✕" },
};

export interface StampProps {
  status: StampStatus;
  children?: ReactNode;
  ariaLabel?: string;
  className?: string;
}

export function Stamp({ status, children, ariaLabel, className }: StampProps) {
  const previousStatus = useRef(status);
  const [revision, setRevision] = useState(0);
  const meta = STAMP_STATUS_META[status];
  const label = children ?? meta.label;

  useEffect(() => {
    if (previousStatus.current === status) return;
    previousStatus.current = status;
    setRevision((value) => value + 1);
  }, [status]);

  return (
    <span
      aria-label={ariaLabel ?? `状态：${label}`}
      className={["sda-stamp", className].filter(Boolean).join(" ")}
      data-reimpress={revision > 0 ? "true" : "false"}
      data-revision={revision}
      data-status={status}
      role="status"
    >
      <span className="sda-stamp__face" key={`${status}-${revision}`}>
        <span aria-hidden="true" className="sda-stamp__mark">
          {meta.mark}
        </span>
        <span className="sda-stamp__label">{label}</span>
      </span>
    </span>
  );
}
