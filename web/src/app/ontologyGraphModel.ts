import { MarkerType, Position, type Edge, type Node } from "@xyflow/react";
import type { components } from "../api";

export type OntologyGraphView = components["schemas"]["OntologyGraphView"];
export type OntologyGraphNode = components["schemas"]["GraphNode"];
export type OntologyGraphEdge = components["schemas"]["GraphEdge"];

export type OntologyLayoutLabels = {
  hasField: string;
  mapsTo: string;
  dependsOn: string;
  lineage: string;
  join: string;
  derivedFrom: string;
  suppressed: string;
  cardinality: string;
};

export type OntologyNodeData = Record<string, unknown> & {
  graphNode: OntologyGraphNode;
  statusLabel?: string;
  onOpen: (node: OntologyGraphNode) => void;
  onExpand: (node: OntologyGraphNode) => void;
  expandLabel: string;
};

export type OntologyEdgeData = Record<string, unknown> & {
  graphEdge: OntologyGraphEdge;
  title: string;
  labelText?: string;
  suppressed: boolean;
};

export type OntologyFlowNode = Node<OntologyNodeData, "ontologyNode">;
export type OntologyFlowEdge = Edge<OntologyEdgeData, "ontologyEdge">;

export type OntologyFlowElements = {
  nodes: OntologyFlowNode[];
  edges: OntologyFlowEdge[];
};

export type OntologyEdgeState = {
  suppressed: boolean;
  cardinality?: string;
};

const NODE_COLUMNS = 4;
const FIELD_COLUMNS = 6;
const NODE_WIDTH = {
  table: 210,
  field: 170,
  concept: 190,
  metric: 190,
  document: 210,
} as const;
const NODE_HEIGHT = { table: 82, field: 58, concept: 68, metric: 68 } as const;
const X_GAP = 46;
const Y_GAP = 34;
const BAND_GAP = 112;

function edgeKey(edge: OntologyGraphEdge): string {
  const ref = typeof edge.ref === "string" ? edge.ref.trim() : "";
  return ref || `${edge.kind}:${edge.source}:${edge.target}`;
}

function objectValue(value: unknown): Record<string, unknown> | undefined {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  if (typeof value !== "string") return undefined;
  try {
    const parsed: unknown = JSON.parse(value);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : undefined;
  } catch {
    return undefined;
  }
}

function stringValue(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

function isSuppressedValue(value: unknown): boolean {
  if (value === true) return true;
  return stringValue(value)?.toLowerCase() === "suppressed";
}

export function mergeOntologyGraph(
  current: OntologyGraphView,
  incoming: OntologyGraphView,
): OntologyGraphView {
  const incomingNodes = new Map(incoming.nodes.map((node) => [node.ref, node]));
  const nodes = current.nodes.map(
    (node) => incomingNodes.get(node.ref) ?? node,
  );
  const seenNodes = new Set(nodes.map((node) => node.ref));
  for (const node of incoming.nodes) {
    if (seenNodes.has(node.ref)) continue;
    nodes.push(node);
    seenNodes.add(node.ref);
  }

  const incomingEdges = new Map(
    incoming.edges.map((edge) => [edgeKey(edge), edge]),
  );
  const edges = current.edges.map(
    (edge) => incomingEdges.get(edgeKey(edge)) ?? edge,
  );
  const seenEdges = new Set(edges.map(edgeKey));
  for (const edge of incoming.edges) {
    const key = edgeKey(edge);
    if (seenEdges.has(key)) continue;
    edges.push(edge);
    seenEdges.add(key);
  }

  return {
    generation: incoming.generation || current.generation,
    nodes,
    edges,
    truncated: current.truncated || incoming.truncated,
    total_nodes: Math.max(current.total_nodes, incoming.total_nodes),
    hidden_edges: Math.max(current.hidden_edges, incoming.hidden_edges),
    focus_found: current.focus_found && incoming.focus_found,
  };
}

export function ontologyEdgeState(edge: OntologyGraphEdge): OntologyEdgeState {
  const state = objectValue(edge.state);
  const suppressed =
    edge.suppressed === true ||
    edge.is_suppressed === true ||
    [
      edge.status,
      edge.lifecycle,
      edge.relationship_status,
      state?.lifecycle,
      state?.status,
      state?.suppressed,
    ].some(isSuppressedValue);
  const cardinality =
    stringValue(edge.cardinality) || stringValue(state?.cardinality);
  return { suppressed, ...(cardinality ? { cardinality } : {}) };
}

const OVERVIEW_NODE_KINDS = new Set(["concept", "metric", "table"]);

export function ontologyGraphLimitReached(
  graph: OntologyGraphView | null | undefined,
  limit: number,
): boolean {
  if (!graph?.truncated) return false;
  const shown = (Array.isArray(graph.nodes) ? graph.nodes : []).filter((node) =>
    OVERVIEW_NODE_KINDS.has(node.kind),
  ).length;
  return shown >= limit;
}

export function ontologyGraphElements(
  graph: OntologyGraphView | null | undefined,
  labels: OntologyLayoutLabels,
): OntologyFlowElements {
  const graphNodes = Array.isArray(graph?.nodes) ? graph.nodes : [];
  const graphEdges = Array.isArray(graph?.edges) ? graph.edges : [];
  const concepts = graphNodes
    .filter((node) => node.kind === "concept")
    .sort(byLayerThenRef);
  const metrics = graphNodes
    .filter((node) => node.kind === "metric")
    .sort(byLayerThenRef);
  const tables = graphNodes
    .filter((node) => node.kind === "table")
    .sort(byLayerThenRef);
  const parentByField = new Map<string, string>();
  for (const edge of graphEdges) {
    if (edge.kind === "has_field") parentByField.set(edge.target, edge.source);
  }
  const fields = graphNodes
    .filter((node) => node.kind === "field")
    .sort((left, right) => {
      const leftParent = parentByField.get(left.ref) || "";
      const rightParent = parentByField.get(right.ref) || "";
      return (
        leftParent.localeCompare(rightParent) ||
        left.ref.localeCompare(right.ref)
      );
    });

  const positions = new Map<string, { x: number; y: number }>();
  const top = [...concepts, ...metrics];
  const topRows = placeGrid(top, NODE_COLUMNS, 0, positions);
  const tableStartY = top.length
    ? topRows * (NODE_HEIGHT.concept + Y_GAP) + BAND_GAP
    : 0;
  const tableRows = placeGrid(tables, NODE_COLUMNS, tableStartY, positions);
  const fieldStartY = tables.length
    ? tableStartY + tableRows * (NODE_HEIGHT.table + Y_GAP) + BAND_GAP
    : tableStartY;
  const fieldRows = placeGrid(
    fields,
    FIELD_COLUMNS,
    fieldStartY,
    positions,
    true,
  );
  const documents = graphNodes
    .filter((node) => node.kind === "document")
    .sort(byLayerThenRef);
  const documentStartY = fields.length
    ? fieldStartY + fieldRows * (NODE_HEIGHT.table + Y_GAP) + BAND_GAP
    : fieldStartY;
  placeGrid(documents, NODE_COLUMNS, documentStartY, positions);

  const nodes: OntologyFlowNode[] = graphNodes.map((node) => ({
    id: node.ref,
    type: "ontologyNode",
    position: positions.get(node.ref) ?? { x: 0, y: 0 },
    data: {
      graphNode: node,
      onOpen: () => {},
      onExpand: () => {},
      expandLabel: "",
    },
    className: `ontology-flow-node ontology-flow-node--${node.kind}`,
    style: { width: NODE_WIDTH[node.kind as keyof typeof NODE_WIDTH] },
    sourcePosition: Position.Bottom,
    targetPosition: Position.Top,
    focusable: false,
    ariaLabel: `${node.layer} ${node.name} ${node.kind}`,
  }));

  const seenEdges = new Set<string>();
  const edges: OntologyFlowEdge[] = [];
  for (const edge of graphEdges) {
    const key = edgeKey(edge);
    if (seenEdges.has(key)) continue;
    seenEdges.add(key);
    const state = ontologyEdgeState(edge);
    const sourceDocument = edge.kind === "derived_from";
    const kindLabel = edgeKindLabel(edge.kind, labels);
    const labelText =
      edge.kind === "has_field"
        ? undefined
        : [kindLabel, state.cardinality].filter(Boolean).join(" · ");
    const title = edgeTitle(edge, labels, state);
    edges.push({
      id: key,
      type: "ontologyEdge",
      source: edge.source,
      target: edge.target,
      label: labelText,
      ariaLabel: title,
      data: {
        graphEdge: edge,
        title,
        ...(labelText ? { labelText } : {}),
        suppressed: state.suppressed,
      },
      style: {
        stroke: state.suppressed ? "var(--ink-4)" : "var(--ink-3)",
        strokeWidth: 1.5,
        ...(state.suppressed || sourceDocument
          ? { strokeDasharray: "6 4" }
          : {}),
      },
      markerEnd:
        edge.kind === "join" || sourceDocument
          ? { type: MarkerType.ArrowClosed, color: "var(--ink-3)" }
          : undefined,
      focusable: false,
    });
  }
  return { nodes, edges };
}

export function expandedTableRefs(graph: OntologyGraphView): string[] {
  const fields = new Set(
    graph.nodes.filter((node) => node.kind === "field").map((node) => node.ref),
  );
  return [
    ...new Set(
      graph.edges
        .filter((edge) => edge.kind === "has_field" && fields.has(edge.target))
        .map((edge) => edge.source),
    ),
  ].sort();
}

function byLayerThenRef(left: OntologyGraphNode, right: OntologyGraphNode) {
  return (
    left.layer.localeCompare(right.layer) || left.ref.localeCompare(right.ref)
  );
}

function placeGrid(
  nodes: OntologyGraphNode[],
  columns: number,
  startY: number,
  positions: Map<string, { x: number; y: number }>,
  fields = false,
): number {
  const width = fields ? NODE_WIDTH.field : NODE_WIDTH.table;
  for (let index = 0; index < nodes.length; index++) {
    positions.set(nodes[index].ref, {
      x: (index % columns) * (width + X_GAP),
      y: startY + Math.floor(index / columns) * (NODE_HEIGHT.table + Y_GAP),
    });
  }
  return Math.ceil(nodes.length / columns);
}

function edgeKindLabel(kind: string, labels: OntologyLayoutLabels): string {
  switch (kind) {
    case "has_field":
      return labels.hasField;
    case "maps_to":
      return labels.mapsTo;
    case "depends_on":
      return labels.dependsOn;
    case "lineage":
      return labels.lineage;
    case "join":
      return labels.join;
    case "derived_from":
      return labels.derivedFrom;
    default:
      return kind;
  }
}

function edgeTitle(
  edge: OntologyGraphEdge,
  labels: OntologyLayoutLabels,
  state: OntologyEdgeState,
): string {
  const details = [
    `${edgeKindLabel(edge.kind, labels)} · ${edge.source} → ${edge.target}`,
  ];
  if (state.cardinality) {
    details.push(`${labels.cardinality}: ${state.cardinality}`);
  }
  const fromColumns = Array.isArray(edge.from_columns)
    ? edge.from_columns.filter(
        (value): value is string => typeof value === "string",
      )
    : [];
  const toColumns = Array.isArray(edge.to_columns)
    ? edge.to_columns.filter(
        (value): value is string => typeof value === "string",
      )
    : [];
  if (fromColumns.length || toColumns.length) {
    details.push(`${fromColumns.join(", ")} → ${toColumns.join(", ")}`);
  }
  if (state.suppressed) details.push(labels.suppressed);
  return details.join(" · ");
}
