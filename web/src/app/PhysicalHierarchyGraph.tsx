import { useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  Controls,
  ReactFlow,
  type Edge,
  type Node,
} from "@xyflow/react";
import type { components } from "../api";

type Graph = components["schemas"]["DatasourceGraph"];
export type Database = components["schemas"]["PhysicalDatabase"];
type Props = {
  token: string;
  project: string;
  generation?: string;
  instanceId?: string;
  search?: string;
  expandAll?: number;
  onDatabaseClick?: (database: Database, search?: string) => void;
};

export function PhysicalHierarchyGraph({
  token,
  project,
  generation,
  instanceId,
  search = "",
  expandAll = 0,
  onDatabaseClick,
}: Props) {
  const [graph, setGraph] = useState<Graph | null>(null);
  const [error, setError] = useState(false);
  const callback = useRef(onDatabaseClick);
  callback.current = onDatabaseClick;
  const scope = useRef(0);
  useEffect(() => {
    const expectedScope = ++scope.current;
    const controller = new AbortController();
    setGraph(null);
    setError(false);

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
  const { nodes, edges, databases } = useMemo(() => {
    const nodes: Node[] = [];
    const edges: Edge[] = [];
    const databases = new Map<string, Database>();
    let y = 0;
    for (const [i, instance] of (graph?.instances ?? []).entries()) {
      if (instanceId && instance.id !== instanceId) continue;
      const instanceNodeId = `i:${i}`;
      const start = y;
      for (const [j, db] of instance.databases.entries()) {
        const id = `${instanceNodeId}:d:${j}`;
        databases.set(id, db);
        nodes.push({
          id,
          position: { x: 300, y: y++ * 75 },
          data: { label: `${db.name || "未归属"} (${db.tables.length})` },
          style: { background: "#f3f6fa" },
        });
        edges.push({
          id: `${instanceNodeId}-${id}`,
          source: instanceNodeId,
          target: id,
        });
      }
      if (start === y) y++;
      nodes.push({
        id: instanceNodeId,
        position: { x: 0, y: start * 75 },
        data: { label: instance.display_name },
        style: { border: "2px solid #1677ff", fontWeight: 600 },
      });
    }
    return { nodes, edges, databases };
  }, [graph, instanceId]);
  useEffect(() => {
    if (!search.trim()) return;
    const needle = search.trim().toLowerCase();
    const match = Array.from(databases.values()).find((db) =>
      db.tables.some((table) => table.name.toLowerCase().includes(needle)),
    );
    if (match) callback.current?.(match, search);
  }, [search, databases]);
  // The graph is always expanded through the database level.
  void expandAll;
  const onNodeClick = (_event: unknown, node: Node) => {
    const database = databases.get(node.id);
    if (database) callback.current?.(database);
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
