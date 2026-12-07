import "./theme.css";

export type OntologyLayerId = "L0a" | "L0b" | "L1" | "L2";

export interface LayerSpineItem {
  id: OntologyLayerId;
  title: string;
}

export const LAYER_SPINE_ITEMS: readonly LayerSpineItem[] = [
  { id: "L0a", title: "物理事实" },
  { id: "L0b", title: "算法推断" },
  { id: "L1", title: "人类权威" },
  { id: "L2", title: "LLM 推导" },
];

export interface LayerSpineProps {
  activeLayer: OntologyLayerId;
  disabledLayers?: readonly OntologyLayerId[];
  onLayerChange?: (layer: OntologyLayerId) => void;
  label?: string;
  className?: string;
}

export function LayerSpine({
  activeLayer,
  disabledLayers = [],
  onLayerChange,
  label = "知识分层",
  className,
}: LayerSpineProps) {
  return (
    <nav
      aria-label={label}
      className={["sda-layer-spine", className].filter(Boolean).join(" ")}
    >
      <ol className="sda-layer-spine__list">
        {LAYER_SPINE_ITEMS.map((item) => {
          const active = item.id === activeLayer;
          const disabled = disabledLayers.includes(item.id);
          const state = disabled ? "disabled" : active ? "active" : "inactive";
          return (
            <li className="sda-layer-spine__item" key={item.id}>
              <button
                aria-current={active ? "page" : undefined}
                className="sda-layer-spine__button"
                data-state={state}
                disabled={disabled}
                onClick={() => onLayerChange?.(item.id)}
                title={`${item.id} ${item.title}`}
                type="button"
              >
                <span className="sda-layer-spine__id">{item.id}</span>
                <span className="sda-layer-spine__title">{item.title}</span>
              </button>
            </li>
          );
        })}
      </ol>
    </nav>
  );
}
