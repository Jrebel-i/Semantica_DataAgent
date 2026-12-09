import { useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  Controls,
  ReactFlow,
  type Edge,
  type Node,
} from "@xyflow/react";
import type { components } from "../api";
import { loadTableDetail } from "../tableDetail";

type Graph = components["schemas"]["DatasourceGraph"];
type Table = components["schemas"]["PhysicalTable"];
type Props = {
  token: string;
  project: string;
  generation?: string;
  instanceId?: string;
  search?: string;
  expandAll?: number;
  onTableClick?: (table: Table) => void;
};

export function PhysicalHierarchyGraph({
  token,
  project,
  generation,
  instanceId,
  search = "",
  expandAll = 0,
  onTableClick,
}: Props) {
  const [graph, setGraph] = useState<Graph | null>(null);
  const [error, setError] = useState(false);
  const [expanded, setExpanded] = useState<Record<string, string[]>>({});
  const scope = useRef(0);
  useEffect(() => {
    const expectedScope = ++scope.current;
    const controller = new AbortController();
    setGraph(null);
    setError(false);
    setExpanded({});
    void fetch(`/api/v1/datasource-graph?${new URLSearchParams({ project })}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok) throw new Error("graph");
        return response.json() as Promise<Graph>;
      })
      .then((data) => {
        if (scope.current !== expectedScope) return;
        setGraph(data);
      })
      .catch(() => {
        if (scope.current !== expectedScope) return;
        setError(true);
      });
    return () => {
      ++scope.current;
      controller.abort();
    };
  }, [token, project, generation]);
  const { nodes, edges, tables } = useMemo(() => {
    const nodes: Node[] = [];
    const edges: Edge[] = [];
    const tables = new Map<string, Table>();
    let y = 0;
    const add = (
      id: string,
      label: string,
      x: number,
      row: number,
      style: React.CSSProperties,
      parent?: string,
    ) => {
      nodes.push({ id, position: { x, y: row * 75 }, data: { label }, style });
      if (parent)
        edges.push({ id: `${parent}-${id}`, source: parent, target: id });
    };
    for (const [i, instance] of (graph?.instances ?? []).entries()) {
      if (instanceId && instance.id !== instanceId) continue;
      const instanceNodeId = `i:${i}`;
      const start = y;
      for (const [j, db] of instance.databases.entries()) {
        const dbId = `${instanceNodeId}:d:${j}`;
        const dbStart = y;
        for (const [k, table] of db.tables.entries()) {
          if (
            search &&
            !table.name.toLowerCase().includes(search.toLowerCase())
          )
            continue;
          const id = `${dbId}:t:${k}`;
          const tableStart = y;
          tables.set(id, table);
          for (const [index, field] of (expanded[id] ?? []).entries()) {
            add(
              `${id}:f:${index}`,
              field,
              900,
              y++,
              { opacity: 0.65, border: "1px solid #aaa" },
              id,
            );
          }
          if (y === tableStart) y++;
          add(id, table.name, 600, tableStart, {}, dbId);
        }
        if (y === dbStart) y++;
        add(
          dbId,
          db.name,
          300,
          dbStart,
          { background: "#f3f6fa" },
          instanceNodeId,
        );
      }
      if (y === start) y++;
      add(instanceNodeId, instance.display_name, 0, start, {
        border: "2px solid #1677ff",
        fontWeight: 600,
      });
    }
    return { nodes, edges, tables };
  }, [graph, expanded, instanceId, search]);
  useEffect(() => {
    if (!expandAll || !graph) return;
    const expectedScope = scope.current;
    for (const [id, table] of tables) {
      if (expanded[id]) continue;
      void loadTableDetail(
        token,
        table.database,
        table.name,
        project,
        table.catalog ?? undefined,
        generation,
      )
        .then((detail) => {
          if (scope.current === expectedScope)
            setExpanded((prev) => ({
              ...prev,
              [id]: detail.fields.map((field) => field.name),
            }));
        })
        .catch(() => {
          if (scope.current === expectedScope) setError(true);
        });
    }
    // Expand is an explicit user action; do not repeat as results arrive.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expandAll]);
  const onNodeClick = (_event: unknown, node: Node) => {
    const tableId = node.id.replace(/:f:\d+$/, "");
    const table = tables.get(tableId);
    if (!table) return;
    onTableClick?.(table);
    if (tableId !== node.id) return;
    if (expanded[node.id]) {
      setExpanded((prev) => {
        const next = { ...prev };
        delete next[node.id];
        return next;
      });
      return;
    }
    const expectedScope = scope.current;
    void loadTableDetail(
      token,
      table.database,
      table.name,
      project,
      table.catalog ?? undefined,
      generation,
    )
      .then((detail) => {
        if (scope.current !== expectedScope) return;
        setExpanded((prev) => ({
          ...prev,
          [node.id]: detail.fields.map((field) => field.name),
        }));
      })
      .catch(() => {
        if (scope.current !== expectedScope) return;
        setError(true);
      });
  };
  return (
    <div>
      {graph?.truncated && (
        <p role="status">已截断，共 {graph.total_tables} 表</p>
      )}
      {error && <p role="alert">加载物理层次数据失败</p>}
      {graph && nodes.length === 0 && <p>暂无物理层次数据</p>}
      {nodes.length > 0 && (
        <div style={{ height: 600, width: "100%" }}>
          <ReactFlow
            nodes={nodes}
            edges={edges}
            onNodeClick={onNodeClick}
            fitView
            nodesDraggable={false}
            nodesConnectable={false}
          >
            <Background />
            <Controls />
          </ReactFlow>
        </div>
      )}
    </div>
  );
}
