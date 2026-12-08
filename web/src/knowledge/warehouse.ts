import type { Messages } from "../i18n";
import type { LayerId } from "./types";

export const TABLE_PAGE_SIZE = 100;

export const WAREHOUSE_LAYERS: {
  id: LayerId;
  pattern: RegExp | null;
  label: keyof Messages;
}[] = [
  { id: "raw", pattern: /^ods(?:_|$)/i, label: "layerRaw" },
  { id: "detail", pattern: /^dwd(?:_|$)/i, label: "layerDetail" },
  { id: "summary", pattern: /^(?:dws|dwt)(?:_|$)/i, label: "layerSummary" },
  { id: "mart", pattern: /^dm(?:_|$)/i, label: "layerMart" },
  { id: "application", pattern: /^app(?:_|$)/i, label: "layerApplication" },
  {
    id: "dimension",
    pattern: /^dimensions(?:_|$)/i,
    label: "layerDimension",
  },
  { id: "temporary", pattern: /^tmp(?:_|$)/i, label: "layerTemporary" },
  { id: "other", pattern: null, label: "otherLayer" },
];

export function warehouseLayer(database: string): LayerId {
  return (
    WAREHOUSE_LAYERS.find((layer) => layer.pattern?.test(database))?.id ??
    "other"
  );
}
