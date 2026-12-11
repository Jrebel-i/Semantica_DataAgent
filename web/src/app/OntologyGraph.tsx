import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import { Alert, Button } from "antd";
import {
  BaseEdge,
  EdgeLabelRenderer,
  Handle,
  Position,
  ReactFlow,
  getSmoothStepPath,
  useNodesState,
  type EdgeProps,
  type EdgeTypes,
  type NodeProps,
  type NodeTypes,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import type { Messages } from "../i18n";
import {
  expandedTableRefs,
  mergeOntologyGraph,
  ontologyGraphElements,
  ontologyGraphLimitReached,
  type OntologyFlowEdge,
  type OntologyFlowNode,
  type OntologyGraphNode,
  type OntologyGraphView,
} from "./ontologyGraphModel";

type Props = {
  token: string;
  project: string;
  messages: Messages;
  generation?: string;
  focus?: string;
  depth?: number;
  kinds?: string;
  limit?: number;
  onlyMapped?: boolean;
  includeDocuments?: boolean;
  includeTables?: boolean;
  allowTableExpansion?: boolean;
  onlyRenderVisibleElements?: boolean;
  className?: string;
  onSelect?: (node: OntologyGraphNode) => void;
};

function graphUrl({
  project,
  focus,
  depth,
  kinds,
  limit,
  expand,
  onlyMapped,
  includeDocuments,
  includeTables,
}: {
  project: string;
  focus?: string;
  depth: number;
  kinds?: string;
  limit: number;
  expand: string[];
  onlyMapped?: boolean;
  includeDocuments?: boolean;
  includeTables?: boolean;
}) {
  const params = new URLSearchParams();
  if (project) params.set("project", project);
  if (focus) {
    params.set("focus", focus);
    params.set("depth", String(depth));
  }
  if (kinds) params.set("kinds", kinds);
  if (onlyMapped) params.set("mapped", "only");
  if (includeDocuments) params.set("include_documents", "true");
  if (includeTables) params.set("include_tables", "true");
  if (expand.length) params.set("expand", expand.join(","));
  params.set("limit", String(limit));
  return `/api/v1/ontology-graph?${params}`;
}

function useReducedMotion() {
  const [reduced, setReduced] = useState(false);
  useEffect(() => {
    const media = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    if (!media) return;
    const update = () => setReduced(Boolean(media.matches));
    update();
    media.addEventListener?.("change", update);
    return () => media.removeEventListener?.("change", update);
  }, []);
  return reduced;
}

function openWithKeyboard(
  event: KeyboardEvent<HTMLButtonElement>,
  open: () => void,
) {
  if (event.key !== "Enter") return;
  event.preventDefault();
  open();
}

function nodeStatusLabel(status: string | undefined, messages: Messages) {
  if (!status) return undefined;
  switch (status.toLowerCase()) {
    case "stale":
      return messages.ontologyGraphStatusStale;
    case "retired":
      return messages.ontologyGraphStatusRetired;
    case "conflicted":
      return messages.ontologyGraphStatusConflicted;
    default:
      return undefined;
  }
}

function OntologyGraphLegend({ messages }: { messages: Messages }) {
  return (
    <div
      className="ontology-graph-legend"
      role="group"
      aria-label={messages.ontologyGraphLegend}
    >
      <span className="ontology-graph-legend-title">
        {messages.ontologyGraphLegend}
      </span>
      <div
        className="ontology-graph-legend-group"
        role="group"
        aria-label={messages.ontologyGraphLegendNodes}
      >
        <span className="ontology-graph-legend-item">
          <span
            aria-hidden="true"
            className="ontology-graph-legend-node ontology-graph-legend-node--concept"
          />
          <span
            aria-hidden="true"
            className="ontology-graph-legend-node ontology-graph-legend-node--metric"
          />
          {messages.ontologyGraphLegendConceptMetric}
        </span>
        <span className="ontology-graph-legend-item">
          <span
            aria-hidden="true"
            className="ontology-graph-legend-node ontology-graph-legend-node--table"
          />
          {messages.ontologyGraphLegendTable}
        </span>
        <span className="ontology-graph-legend-item">
          <span
            aria-hidden="true"
            className="ontology-graph-legend-node ontology-graph-legend-node--document"
          />
          {messages.ontologyGraphLegendDocument}
        </span>
      </div>
      <div
        className="ontology-graph-legend-group"
        role="group"
        aria-label={messages.ontologyGraphLegendEdges}
      >
        <span className="ontology-graph-legend-item">
          <span
            aria-hidden="true"
            className="ontology-graph-legend-edge ontology-graph-legend-edge--maps-to"
          />
          {messages.ontologyGraphLegendEdgeMapsTo}
        </span>
        <span className="ontology-graph-legend-item">
          <span
            aria-hidden="true"
            className="ontology-graph-legend-edge ontology-graph-legend-edge--derived-from"
          />
          {messages.ontologyGraphLegendEdgeDerivedFrom}
        </span>
        <span className="ontology-graph-legend-item">
          <span
            aria-hidden="true"
            className="ontology-graph-legend-edge ontology-graph-legend-edge--suppressed"
          />
          {messages.ontologyGraphLegendEdgeSuppressed}
        </span>
      </div>
    </div>
  );
}

function OntologyNodeCard({ data }: NodeProps<OntologyFlowNode>) {
  const node = data.graphNode;
  const open = () => data.onOpen(node);
  return (
    <>
      <Handle type="target" position={Position.Top} isConnectable={false} />
      <button
        type="button"
        className={`ontology-node-card ontology-node-card--${node.kind}`}
        aria-label={`${node.layer} ${node.name} ${node.kind}`}
        title={data.expandLabel || undefined}
        onClick={open}
        onDoubleClick={(event) => {
          event.stopPropagation();
          if (node.kind === "table") data.onExpand(node);
        }}
        onKeyDown={(event) => openWithKeyboard(event, open)}
      >
        <span className="ontology-node-kind">{node.kind}</span>
        <strong className="ontology-node-name">{node.name}</strong>
        <span className="ontology-node-meta">
          <span className="ontology-node-layer">{node.layer}</span>
          {data.statusLabel && (
            <span
              className="ontology-node-status"
              data-status={node.status.toLowerCase()}
            >
              {data.statusLabel}
            </span>
          )}
        </span>
      </button>
      <Handle type="source" position={Position.Bottom} isConnectable={false} />
    </>
  );
}

function OntologyEdgeLine(props: EdgeProps<OntologyFlowEdge>) {
  const [path, labelX, labelY] = getSmoothStepPath({
    sourceX: props.sourceX,
    sourceY: props.sourceY,
    targetX: props.targetX,
    targetY: props.targetY,
    sourcePosition: props.sourcePosition,
    targetPosition: props.targetPosition,
    borderRadius: 12,
  });
  return (
    <>
      <g>
        <title>{props.data?.title}</title>
        <BaseEdge
          path={path}
          markerEnd={props.markerEnd}
          style={props.style}
          interactionWidth={18}
        />
      </g>
      {props.data?.labelText && (
        <EdgeLabelRenderer>
          <div
            className={`ontology-edge-label${props.data.suppressed ? " is-suppressed" : ""}`}
            title={props.data.title}
            style={{
              transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
            }}
          >
            {props.data.labelText}
          </div>
        </EdgeLabelRenderer>
      )}
    </>
  );
}

const nodeTypes = { ontologyNode: OntologyNodeCard } satisfies NodeTypes;
const edgeTypes = { ontologyEdge: OntologyEdgeLine } satisfies EdgeTypes;

export function OntologyGraph({
  token,
  project,
  messages,
  generation,
  focus,
  depth = 1,
  kinds,
  limit = 200,
  onlyMapped = false,
  includeDocuments = false,
  includeTables = false,
  allowTableExpansion = true,
  onlyRenderVisibleElements = true,
  className,
  onSelect,
}: Props) {
  const [data, setData] = useState<OntologyGraphView | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  const [expandedTables, setExpandedTables] = useState<Set<string>>(new Set());
  const [expandingTable, setExpandingTable] = useState<string | null>(null);
  const [expandError, setExpandError] = useState(false);
  const scope = useRef(0);
  const expandController = useRef<AbortController | null>(null);
  const reducedMotion = useReducedMotion();

  useEffect(() => {
    const expectedScope = ++scope.current;
    const controller = new AbortController();
    expandController.current?.abort();
    setData(null);
    setLoading(true);
    setError(false);
    setExpandedTables(new Set());
    setExpandingTable(null);
    setExpandError(false);
    const url = graphUrl({
      project,
      focus,
      depth,
      kinds,
      limit,
      expand: [],
      onlyMapped,
      includeDocuments,
      includeTables,
    });
    void fetch(url, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok) throw new Error("ontology graph request failed");
        return response.json() as Promise<OntologyGraphView>;
      })
      .then((result) => {
        if (controller.signal.aborted || scope.current !== expectedScope)
          return;
        setData(result);
        setExpandedTables(new Set(expandedTableRefs(result)));
        setLoading(false);
      })
      .catch(() => {
        if (controller.signal.aborted || scope.current !== expectedScope)
          return;
        setLoading(false);
        setError(true);
      });
    return () => {
      controller.abort();
      expandController.current?.abort();
    };
  }, [
    depth,
    focus,
    generation,
    includeDocuments,
    includeTables,
    kinds,
    limit,
    onlyMapped,
    project,
    retry,
    token,
  ]);

  const openNode = useCallback(
    (node: OntologyGraphNode) => {
      onSelect?.(node);
    },
    [onSelect],
  );

  const expandNode = useCallback(
    (node: OntologyGraphNode) => {
      if (
        !allowTableExpansion ||
        node.kind !== "table" ||
        expandedTables.has(node.ref)
      )
        return;
      const expectedScope = scope.current;
      const nextExpanded = new Set(expandedTables);
      nextExpanded.add(node.ref);
      const controller = new AbortController();
      expandController.current?.abort();
      expandController.current = controller;
      setExpandingTable(node.ref);
      setExpandError(false);
      const url = graphUrl({
        project,
        focus,
        depth,
        kinds,
        limit,
        expand: [...nextExpanded].sort(),
        onlyMapped,
        includeDocuments,
        includeTables,
      });
      void fetch(url, {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      })
        .then((response) => {
          if (!response.ok) throw new Error("ontology graph expansion failed");
          return response.json() as Promise<OntologyGraphView>;
        })
        .then((result) => {
          if (controller.signal.aborted || scope.current !== expectedScope)
            return;
          setData((previous) =>
            previous ? mergeOntologyGraph(previous, result) : result,
          );
          setExpandedTables(nextExpanded);
        })
        .catch(() => {
          if (controller.signal.aborted || scope.current !== expectedScope)
            return;
          setExpandError(true);
        })
        .finally(() => {
          if (scope.current === expectedScope) setExpandingTable(null);
        });
    },
    [
      allowTableExpansion,
      depth,
      expandedTables,
      focus,
      includeDocuments,
      includeTables,
      kinds,
      limit,
      onlyMapped,
      project,
      token,
    ],
  );

  const labels = useMemo(
    () => ({
      hasField: messages.ontologyEdgeHasField,
      mapsTo: messages.ontologyEdgeMapsTo,
      dependsOn: messages.ontologyEdgeDependsOn,
      lineage: messages.ontologyEdgeLineage,
      join: messages.ontologyEdgeJoin,
      derivedFrom: messages.ontologyEdgeDerivedFrom,
      suppressed: messages.ontologyGraphSuppressedEdge,
      cardinality: messages.ontologyGraphCardinality,
    }),
    [
      messages.ontologyEdgeDependsOn,
      messages.ontologyEdgeDerivedFrom,
      messages.ontologyEdgeHasField,
      messages.ontologyEdgeJoin,
      messages.ontologyEdgeLineage,
      messages.ontologyEdgeMapsTo,
      messages.ontologyGraphCardinality,
      messages.ontologyGraphSuppressedEdge,
    ],
  );

  const elements = useMemo(
    () =>
      data ? ontologyGraphElements(data, labels) : { nodes: [], edges: [] },
    [data, labels],
  );
  const mappedNodes = useMemo(
    () =>
      elements.nodes.map((node) => ({
        ...node,
        data: {
          ...node.data,
          onOpen: openNode,
          onExpand: expandNode,
          expandLabel:
            allowTableExpansion && node.data.graphNode.kind === "table"
              ? messages.ontologyGraphNodeHint
              : "",
          statusLabel: nodeStatusLabel(node.data.graphNode.status, messages),
        },
      })),
    [
      allowTableExpansion,
      elements.nodes,
      expandNode,
      messages.ontologyGraphNodeHint,
      messages.ontologyGraphStatusConflicted,
      messages.ontologyGraphStatusRetired,
      messages.ontologyGraphStatusStale,
      openNode,
    ],
  );
  const [nodes, setNodes, onNodesChange] =
    useNodesState<OntologyFlowNode>(mappedNodes);
  useEffect(() => {
    setNodes(mappedNodes);
  }, [mappedNodes, setNodes]);
  const limitReached = ontologyGraphLimitReached(data, limit);

  if (loading && !data) {
    return (
      <div className={`ontology-graph ${className ?? ""}`.trim()}>
        <div
          className="ontology-graph-skeleton"
          role="status"
          aria-label={messages.ontologyGraphLoading}
        >
          <span className="ontology-skeleton-line" />
          <span className="ontology-skeleton-line" />
          <span className="ontology-skeleton-line" />
          <span className="ontology-skeleton-hint">
            {messages.ontologyGraphLoading}
          </span>
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className={`ontology-graph ${className ?? ""}`.trim()}>
        <Alert
          type="error"
          title={messages.ontologyGraphLoadFailed}
          action={
            <Button size="small" onClick={() => setRetry((value) => value + 1)}>
              {messages.ontologyGraphRetry}
            </Button>
          }
        />
      </div>
    );
  }

  if (!data || data.nodes.length === 0) {
    return (
      <div className={`ontology-graph ${className ?? ""}`.trim()}>
        <Alert
          type={data?.focus_found === false ? "warning" : "info"}
          title={
            data?.focus_found === false
              ? messages.ontologyGraphFocusMissing
              : messages.ontologyGraphEmpty
          }
        />
      </div>
    );
  }

  return (
    <section
      className={`ontology-graph${reducedMotion ? " ontology-graph--reduced-motion" : ""} ${className ?? ""}`.trim()}
      aria-label={messages.ontologyGraph}
    >
      <div className="ontology-graph-toolbar">
        <span className="ontology-graph-summary">
          {messages.ontologyGraphSummary
            .replace("{nodes}", String(data.nodes.length))
            .replace("{edges}", String(data.edges.length))}
        </span>
        {allowTableExpansion && (
          <span className="muted">{messages.ontologyGraphNodeHint}</span>
        )}
      </div>
      {(limitReached || (data.truncated && expandedTables.size > 0)) && (
        <div className="ontology-graph-notices">
          {limitReached && (
            <Alert
              type="warning"
              title={messages.ontologyGraphTruncated
                .replace("{shown}", String(data.nodes.length))
                .replace("{total}", String(data.total_nodes))}
            />
          )}
          {limitReached && data.hidden_edges > 0 && (
            <Alert
              type="warning"
              title={messages.ontologyGraphHiddenEdges.replace(
                "{count}",
                String(data.hidden_edges),
              )}
            />
          )}
          {expandedTables.size > 0 && (
            <Alert
              type="info"
              title={messages.ontologyGraphExpandedTruncated}
            />
          )}
        </div>
      )}
      {expandError && (
        <Alert type="error" title={messages.ontologyGraphExpandFailed} />
      )}
      <div className="ontology-graph-canvas">
        <ReactFlow
          nodes={nodes}
          edges={elements.edges}
          onNodesChange={onNodesChange}
          nodeTypes={nodeTypes}
          edgeTypes={edgeTypes}
          fitView
          fitViewOptions={{ padding: 0.18, maxZoom: 1.15 }}
          nodesDraggable
          nodesConnectable={false}
          nodesFocusable={false}
          edgesFocusable={false}
          onlyRenderVisibleElements={onlyRenderVisibleElements}
          elementsSelectable
          zoomOnDoubleClick={false}
          minZoom={0.2}
          maxZoom={1.6}
          proOptions={{ hideAttribution: true }}
        />
        <OntologyGraphLegend messages={messages} />
        {expandingTable && (
          <div className="ontology-graph-expanding" role="status">
            {messages.ontologyGraphExpanding}
          </div>
        )}
      </div>
    </section>
  );
}
