import { useEffect, useRef, type ReactNode } from "react";

/** Controlled overlay shared by the three zones. */
export function DetailDrawer({
  open,
  project,
  zone,
  onClose,
  children,
}: {
  open: boolean;
  project: string;
  zone: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const previous = useRef({ project, zone });
  useEffect(() => {
    if (
      open &&
      (previous.current.project !== project || previous.current.zone !== zone)
    )
      onClose();
    previous.current = { project, zone };
  }, [project, zone, open, onClose]);
  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);
  return (
    <aside
      className={`detail-drawer${open ? " is-open" : ""}`}
      aria-label="详情"
      aria-hidden={!open}
      inert={!open}
    >
      <button type="button" aria-label="关闭详情" onClick={onClose}>
        ✕
      </button>
      {children}
    </aside>
  );
}
