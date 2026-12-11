import { describe, expect, test } from "vitest";
import type {
  OntologyGraphEdge,
  OntologyGraphView,
  OntologyLayoutLabels,
} from "./ontologyGraphModel";
import {
  mergeOntologyGraph,
  ontologyEdgeState,
  ontologyGraphElements,
  ontologyGraphLimitReached,
} from "./ontologyGraphModel";

const labels: OntologyLayoutLabels = {
  hasField: "字段",
  mapsTo: "映射",
  dependsOn: "依赖",
  lineage: "血缘",
  join: "关联",
  derivedFrom: "DERIVED_FROM",
  suppressed: "已抑制",
  cardinality: "基数",
};

const base: OntologyGraphView = {
  generation: "g1",
  nodes: [
    {
      ref: "table:t.orders",
      kind: "table",
      name: "orders",
      layer: "L0a",
      status: "active",
    },
    {
      ref: "concept:orders",
      kind: "concept",
      name: "订单",
      layer: "L1",
      status: "active",
    },
  ],
  edges: [
    { kind: "maps_to", source: "concept:orders", target: "table:t.orders" },
  ],
  truncated: false,
  total_nodes: 2,
  hidden_edges: 0,
  focus_found: true,
};

describe("mergeOntologyGraph", () => {
  test.each([
    {
      name: "dedupes nodes by ref and updates the existing record",
      incoming: {
        ...base,
        nodes: [
          {
            ref: "table:t.orders",
            kind: "table",
            name: "orders_v2",
            layer: "L0a",
            status: "stale",
          },
          {
            ref: "field:t.orders.id",
            kind: "field",
            name: "id",
            layer: "L0a",
            status: "active",
          },
        ],
        edges: [
          {
            kind: "has_field",
            source: "table:t.orders",
            target: "field:t.orders.id",
            ref: "hf1",
          },
        ],
      },
      expectedNodes: 3,
      expectedEdges: 2,
      expectedName: "orders_v2",
      expectedStatus: "stale",
    },
    {
      name: "keeps nodes and edges that are absent from the expansion response",
      incoming: {
        ...base,
        generation: "g1",
        nodes: [
          {
            ref: "field:t.orders.id",
            kind: "field",
            name: "id",
            layer: "L0a",
            status: "active",
          },
        ],
        edges: [],
        truncated: true,
        hidden_edges: 2,
      },
      expectedNodes: 3,
      expectedEdges: 1,
      expectedName: "orders",
      expectedStatus: "active",
    },
  ])(
    "$name",
    ({
      incoming,
      expectedNodes,
      expectedEdges,
      expectedName,
      expectedStatus,
    }) => {
      const merged = mergeOntologyGraph(base, incoming);
      expect(merged.nodes).toHaveLength(expectedNodes);
      expect(merged.edges).toHaveLength(expectedEdges);
      expect(
        merged.nodes.find((node) => node.ref === "table:t.orders")?.name,
      ).toBe(expectedName);
      expect(
        merged.nodes.find((node) => node.ref === "table:t.orders")?.status,
      ).toBe(expectedStatus);
      expect(merged.truncated).toBe(incoming.truncated);
      expect(merged.total_nodes).toBe(incoming.total_nodes);
    },
  );
});

describe("ontologyEdgeState", () => {
  test.each([
    {
      name: "active edge",
      edge: { kind: "join", source: "a", target: "b" },
      suppressed: false,
      cardinality: undefined,
    },
    {
      name: "explicit suppressed flag",
      edge: { kind: "join", source: "a", target: "b", suppressed: true },
      suppressed: true,
      cardinality: undefined,
    },
    {
      name: "suppressed status",
      edge: { kind: "join", source: "a", target: "b", status: "suppressed" },
      suppressed: true,
      cardinality: undefined,
    },
    {
      name: "structured state lifecycle and cardinality",
      edge: {
        kind: "join",
        source: "a",
        target: "b",
        state: JSON.stringify({
          lifecycle: "suppressed",
          cardinality: "many_to_one",
        }),
      },
      suppressed: true,
      cardinality: "many_to_one",
    },
    {
      name: "structured boolean suppressed flag",
      edge: {
        kind: "join",
        source: "a",
        target: "b",
        state: JSON.stringify({ suppressed: true }),
      },
      suppressed: true,
      cardinality: undefined,
    },
  ])("$name", ({ edge, suppressed, cardinality }) => {
    expect(ontologyEdgeState(edge as OntologyGraphEdge)).toEqual({
      suppressed,
      ...(cardinality ? { cardinality } : {}),
    });
  });
});

describe("ontologyGraphLimitReached", () => {
  test("is false unless the response is truncated", () => {
    expect(ontologyGraphLimitReached(base, 2)).toBe(false);
  });

  test("is true when the overview node count reaches the requested limit", () => {
    expect(ontologyGraphLimitReached({ ...base, truncated: true }, 2)).toBe(
      true,
    );
  });

  test("ignores field and document nodes when judging the overview limit", () => {
    const graph: OntologyGraphView = {
      ...base,
      truncated: true,
      nodes: [
        ...base.nodes,
        {
          ref: "field:t.orders.id",
          kind: "field",
          name: "id",
          layer: "L0a",
          status: "active",
        },
      ],
    };
    expect(ontologyGraphLimitReached(graph, 3)).toBe(false);
  });
});

describe("ontologyGraphElements", () => {
  test.each([undefined, null])(
    "returns empty elements when the graph is %s",
    (graph) => {
      expect(ontologyGraphElements(graph, labels)).toEqual({
        nodes: [],
        edges: [],
      });
    },
  );

  test("returns empty elements when the graph has neither nodes nor edges", () => {
    expect(ontologyGraphElements({} as OntologyGraphView, labels)).toEqual({
      nodes: [],
      edges: [],
    });
  });

  test("treats missing edges as empty while keeping nodes", () => {
    const graph = { nodes: base.nodes } as OntologyGraphView;
    const elements = ontologyGraphElements(graph, labels);
    expect(elements.nodes.map((node) => node.data.graphNode.ref)).toEqual([
      "table:t.orders",
      "concept:orders",
    ]);
    expect(elements.edges).toEqual([]);
  });

  test("keeps normal graph data intact", () => {
    const elements = ontologyGraphElements(base, labels);
    expect(elements.nodes.map((node) => node.data.graphNode.ref)).toEqual([
      "table:t.orders",
      "concept:orders",
    ]);
    expect(elements.edges).toHaveLength(1);
  });

  test("places concepts and metrics above tables and fields below them", () => {
    const graph: OntologyGraphView = {
      ...base,
      nodes: [
        ...base.nodes,
        {
          ref: "metric:gmv",
          kind: "metric",
          name: "GMV",
          layer: "L2",
          status: "active",
        },
        {
          ref: "field:t.orders.id",
          kind: "field",
          name: "id",
          layer: "L0a",
          status: "active",
        },
      ],
      edges: [
        ...base.edges,
        {
          kind: "has_field",
          source: "table:t.orders",
          target: "field:t.orders.id",
        },
      ],
    };
    const elements = ontologyGraphElements(graph, labels);
    const y = Object.fromEntries(
      elements.nodes.map((node) => [node.data.graphNode.ref, node.position.y]),
    );
    expect(y["concept:orders"]).toBeLessThan(y["table:t.orders"]);
    expect(y["metric:gmv"]).toBeLessThan(y["table:t.orders"]);
    expect(y["field:t.orders.id"]).toBeGreaterThan(y["table:t.orders"]);
    expect(
      new Set(
        elements.nodes.map((node) => `${node.position.x}:${node.position.y}`),
      ).size,
    ).toBe(4);
  });

  test("renders direction/cardinality labels and dashed suppressed joins", () => {
    const graph: OntologyGraphView = {
      ...base,
      nodes: [
        ...base.nodes,
        {
          ref: "table:t.customers",
          kind: "table",
          name: "customers",
          layer: "L0a",
          status: "active",
        },
      ],
      edges: [
        {
          kind: "join",
          source: "table:t.orders",
          target: "table:t.customers",
          cardinality: "many_to_one",
          status: "suppressed",
        },
      ],
    };
    const elements = ontologyGraphElements(graph, labels);
    const edge = elements.edges[0];
    expect(edge.data?.labelText).toContain("many_to_one");
    expect(edge.style?.strokeDasharray).toBe("6 4");
    expect(edge.data?.title).toContain(labels.suppressed);
  });
});

test("places source documents below graph nodes and uses a dashed provenance edge", () => {
  const target = "document:sales/orders.md";
  const { nodes, edges } = ontologyGraphElements(
    {
      ...base,
      nodes: [
        ...base.nodes,
        {
          ref: target,
          kind: "document",
          name: "orders.md",
          layer: "L0b",
          status: "active",
        },
      ],
      edges: [
        ...base.edges,
        { kind: "derived_from", source: "concept:orders", target },
      ],
    },
    labels,
  );
  expect(nodes.find((node) => node.id === target)?.position.y).toBeGreaterThan(
    Math.max(
      ...nodes
        .filter((node) => node.id !== target)
        .map((node) => node.position.y),
    ),
  );
  expect(edges.find((edge) => edge.target === target)).toMatchObject({
    style: { strokeDasharray: "6 4" },
    data: { suppressed: false },
  });
});
