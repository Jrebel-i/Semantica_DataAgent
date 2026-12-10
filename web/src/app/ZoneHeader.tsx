export function ZoneHeader({
  title,
  hint,
  total,
  children,
}: {
  children?: React.ReactNode;
  title: string;
  hint: string;
  total?: number;
}) {
  return (
    <header className="zone-header">
      <div>
        <h1>{title}</h1>
        <p className="muted">{hint}</p>
      </div>
      {total !== undefined && <span className="zone-total">{total}</span>}
      {children}
    </header>
  );
}
