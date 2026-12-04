"""MAPS_TO graph expansion, concept_matches and field-to-table recall (#439)."""

import pytest
from semantica_dataagent import knowledge


def _node(ref, generation="g", **props):
    kind = ref.split(":", 1)[0]
    data = {
        "ref": ref,
        "name": props.pop("name", ref.split(":")[-1].rsplit(".", 1)[-1]),
        "generation": generation,
    }
    data.update(props)
    return kind, data


class Stores:
    """Small Neo4j stand-in driven by the actual Cypher branches.

    It deliberately decides what to return from markers present in the query:
    dropping a generation predicate, a MAPS_TO branch, an edge property or the
    expansion limit changes the returned rows instead of being papered over in
    Python.
    """

    def __init__(self):
        self.concepts = {}
        self.tables = {}
        self.fields = {}
        self.structural = []
        self.maps = []
        self.exact = []
        self.fulltext = []
        self.vectors = []
        self.queries = []
        self.mapping_row_counts = []

    def add_node(self, ref, **props):
        kind, data = _node(ref, **props)
        {"concept": self.concepts, "table": self.tables, "field": self.fields}[kind][
            ref
        ] = data
        return data

    def node(self, ref):
        kind = ref.split(":", 1)[0]
        return {
            "concept": self.concepts,
            "table": self.tables,
            "field": self.fields,
        }[kind].get(ref)

    def execute_query(self, query, params):
        self.queries.append((query, params))
        if "db.index.fulltext.queryNodes" in query:
            return {"success": True, "records": self._lexical(query, params)}
        return {"success": True, "records": self._graph(query, params)}

    @staticmethod
    def _scope(item):
        kind = item["ref"].split(":", 1)[0]
        return "docs" if kind == "chunk" else kind + "s"

    def _lexical(self, query, params):
        generation = params["generation"]
        scopes = params["scopes"]
        rows = [
            {"source": "exact", "item": item}
            for item in self.exact
            if item.get("generation") == generation
            and self._scope(item) in scopes
            and item.get("name", "").casefold() == params["query"].casefold()
        ]
        if "RETURN 'alias' AS source" in query and "concepts" in scopes:
            term = params["alias_term"]
            matches = sorted(
                (
                    item
                    for item in self.concepts.values()
                    if item.get("generation") == generation
                    and term
                    and any(
                        term == value.strip().casefold()
                        for value in [item["name"], *item.get("synonyms", [])]
                    )
                ),
                key=lambda item: item["ref"],
            )
            rows.append(
                {
                    "source": "alias",
                    "item": {
                        "hits": matches[: params["limit"]],
                        "refs": [item["ref"] for item in matches],
                    },
                }
            )
        for item in self.fulltext:
            if item.get("generation") != generation or self._scope(item) not in scopes:
                continue
            if item["ref"].startswith("concept:") and "node:SDAConcept" not in query:
                continue
            if item["ref"].startswith("field:") and "node:SDAField" not in query:
                continue
            if item["ref"].startswith("table:") and "node:SDATable" not in query:
                continue
            rows.append({"source": "fulltext", "item": item})
        return rows

    def _graph(self, query, params):
        generation = params["generation"]
        scopes = params["scopes"]
        seeds = list(params["seeds"])
        structural_limit = params["limit"] if "[..$limit]" in query else None
        mapping_limit = (
            params["mapping_limit"] if "[..$mapping_limit]" in query else None
        )
        structural_generation = (
            "MATCH (seed)-[:HAS_FIELD|PRODUCES|DEPENDS_ON]-(n:SDAEntity {generation:$generation})"
            in query
        )
        forward_generation = (
            "MATCH (seed:SDAConcept {generation:$generation})-[m:MAPS_TO]->(n:SDAEntity {generation:$generation})"
            in query
        )
        if "WHERE n:SDAField OR n:SDATable" in query:
            forward_targets = {"field", "table"}
        elif "WHERE n:SDAField" in query:
            forward_targets = {"field"}
        elif "WHERE n:SDATable" in query:
            forward_targets = {"table"}
        else:
            forward_targets = None
        reverse_generation = (
            "MATCH (concept:SDAConcept {generation:$generation})-[m:MAPS_TO]->(seed:SDAEntity {generation:$generation})"
            in query
        )
        via_field_generation = (
            "MATCH (seed:SDATable {generation:$generation})-[:HAS_FIELD]->(field:SDAField {generation:$generation})<-[m:MAPS_TO]-(concept:SDAConcept {generation:$generation})"
            in query
        )
        # The reverse branch is derived from the Cypher text itself: only a
        # WHERE on the seed's labels restricts it to physical nodes. If that
        # predicate is dropped, Concept/Task/Chunk seeds must be reverse
        # expanded too, so the mutation is observable here.
        reverse_physical_seeds_only = "WHERE seed:SDAField OR seed:SDATable" in query
        has_global_maps = (
            "MATCH (c:SDAConcept {generation:$generation})-[m:MAPS_TO]->()" in query
        )
        returns_condition = "m.condition AS mapping_condition" in query
        returns_description = "m.description AS mapping_description" in query
        returns_primary = "m.is_primary AS mapping_is_primary" in query
        relations = {
            relation
            for relation in ("HAS_FIELD", "PRODUCES", "DEPENDS_ON")
            if f":{relation}" in query
        }

        maps = self.maps
        if has_global_maps:
            maps = [row for row in maps if row.get("generation", "g") == generation]
        has_maps_to = bool(maps)

        def mapping_row(seed, item, concept, row, target_ref, table_ref):
            return {
                "seed_ref": seed,
                "item": item,
                "concept_ref": concept["ref"] if returns_description else None,
                "concept_name": concept["name"] if returns_description else None,
                "mapping_description": row.get("description")
                if returns_description
                else None,
                "mapping_condition": row.get("condition")
                if returns_condition
                else None,
                "mapping_is_primary": row.get("is_primary")
                if returns_primary
                else None,
                "target_ref": target_ref,
                "table_ref": table_ref,
                "row_kind": "mapping",
            }

        structural = []
        mapped = []
        for seed in seeds:
            for relation, left, right in self.structural:
                if relation not in relations:
                    continue
                neighbour_ref = (
                    right if left == seed else left if right == seed else None
                )
                if neighbour_ref is None:
                    continue
                item = self.node(neighbour_ref)
                if item is None:
                    continue
                if structural_generation and item.get("generation", "g") != generation:
                    continue
                if self._scope(item) not in scopes:
                    continue
                category = params.get("category")
                if category is not None and item.get("category") != category:
                    continue
                structural.append({"seed_ref": seed, "item": item})

            # The Cypher UNION branches are independent: a row can be returned
            # by more than one branch, so each guard must not skip the others.
            for row in self.maps:
                safe = row.get("generation", "g") == generation
                if seed in self.concepts and not (
                    "MATCH (seed:SDAConcept" not in query
                    or "[m:MAPS_TO]->(n:SDAEntity" not in query
                    or (forward_generation and not safe)
                    or row["concept_ref"] != seed
                ):
                    target = self.node(row["target_ref"])
                    target_kind = target["ref"].split(":", 1)[0] if target else None
                    if target is not None and (
                        forward_targets is None or target_kind in forward_targets
                    ):
                        table_ref = row["target_ref"]
                        if target["ref"].startswith("field:"):
                            table_ref = next(
                                (
                                    left
                                    for relation, left, right in self.structural
                                    if relation == "HAS_FIELD"
                                    and right == target["ref"]
                                ),
                                target["ref"],
                            )
                        mapped.append(
                            mapping_row(
                                seed,
                                self.node(table_ref)
                                if scopes == ["tables"]
                                and "THEN coalesce(t, n) ELSE n END AS item" in query
                                else target,
                                self.concepts[seed],
                                row,
                                row["target_ref"],
                                table_ref,
                            )
                        )
                if not (
                    "MATCH (concept:SDAConcept" not in query
                    or "[m:MAPS_TO]->(seed:SDAEntity" not in query
                    or (reverse_generation and not safe)
                    or row["target_ref"] != seed
                    or (
                        reverse_physical_seeds_only
                        and seed not in self.tables
                        and seed not in self.fields
                    )
                ):
                    concept = self.concepts.get(row["concept_ref"])
                    if concept is not None:
                        table_ref = seed
                        if seed.startswith("field:"):
                            table_ref = next(
                                (
                                    left
                                    for relation, left, right in self.structural
                                    if relation == "HAS_FIELD" and right == seed
                                ),
                                seed,
                            )
                        mapped.append(
                            mapping_row(
                                seed,
                                concept,
                                concept,
                                row,
                                seed,
                                table_ref,
                            )
                        )
                if seed in self.tables:
                    fields = [
                        right
                        for relation, left, right in self.structural
                        if relation == "HAS_FIELD" and left == seed
                    ]
                    if (
                        "MATCH (seed:SDATable" in query
                        and "<-[m:MAPS_TO]-(concept:SDAConcept" in query
                        and "[m:MAPS_TO]-(concept:SDAConcept" in query
                        and not (via_field_generation and not safe)
                        and row["target_ref"] in fields
                    ):
                        concept = self.concepts.get(row["concept_ref"])
                        if concept is not None:
                            mapped.append(
                                mapping_row(
                                    seed,
                                    concept,
                                    concept,
                                    row,
                                    row["target_ref"],
                                    seed,
                                )
                            )

        structural.sort(key=lambda row: (row["seed_ref"], row["item"]["ref"]))

        def mapping_priority(row):
            if "AS mapping_relevance" not in query:
                return ()
            target = self.node(row["target_ref"])
            text = " ".join(
                str(value)
                for value in (
                    target.get("name"),
                    target.get("comment"),
                    target.get("description"),
                    row["mapping_description"],
                    row["mapping_condition"],
                )
                if value
            ).lower()
            return (
                not any(term in text for term in params["mapping_terms"]),
                not row["mapping_is_primary"],
            )

        mapped.sort(
            key=lambda row: (
                row["seed_ref"],
                *mapping_priority(row),
                row["item"]["ref"],
                row["concept_ref"] or "",
                row["target_ref"],
            )
        )
        if structural_limit is not None:
            limited = []
            for seed in seeds:
                limited.extend(
                    [row for row in structural if row["seed_ref"] == seed][
                        :structural_limit
                    ]
                )
            structural = limited
        if mapping_limit is not None:
            limited = []
            for seed in seeds:
                limited.extend(
                    [row for row in mapped if row["seed_ref"] == seed][:mapping_limit]
                )
            mapped = limited
        self.mapping_row_counts.append(len(mapped))
        rows = structural + mapped
        if "WHEN size(selected) = 0" in query:
            expanded_seeds = {row["seed_ref"] for row in rows}
            rows.extend(
                {
                    "seed_ref": seed,
                    "item": None,
                    "row_kind": "none",
                }
                for seed in seeds
                if seed not in expanded_seeds
            )
        for row in rows:
            row["has_maps_to"] = has_maps_to
        return rows

    def search(self, **kwargs):
        scope_filter = kwargs["filter"]
        return [
            [
                {"entity": {"metadata": item}}
                for item in self.vectors
                if item.get("generation", "g") in scope_filter
                and f'"{self._scope(item)}"' in scope_filter
            ]
        ]


@pytest.fixture
def stores(monkeypatch):
    stores = Stores()
    monkeypatch.setattr(knowledge, "settings", lambda: {"knowledge_generation": "g"})
    monkeypatch.setattr(
        knowledge.project_context, "generation_is_readable", lambda *_: True
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: stores)
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: stores)
    monkeypatch.setattr(knowledge, "embedding_embed", lambda *_: [[1.0, 0.0]])
    return stores


def _by_ref(hits):
    return {hit["ref"]: hit for hit in hits}


def test_concept_seed_expands_maps_to_with_condition_and_generation(stores):
    carrier = stores.add_node(
        "concept:carrier", name="承运人", description="执行航班运输的航空公司"
    )
    stores.add_node("table:flt.flight", name="flight")
    stores.add_node("field:flt.flight.sales", name="sales", comment="销售承运人")
    stores.add_node("field:flt.flight.ops", name="ops", comment="运营承运人")
    stores.add_node("field:flt.flight.stale", name="stale", comment="旧代")
    stores.structural = [
        ("HAS_FIELD", "table:flt.flight", "field:flt.flight.sales"),
        ("HAS_FIELD", "table:flt.flight", "field:flt.flight.ops"),
        ("HAS_FIELD", "table:flt.flight", "field:flt.flight.stale"),
    ]
    stores.maps = [
        {
            "concept_ref": "concept:carrier",
            "target_ref": "field:flt.flight.sales",
            "description": "销售承运人",
            "condition": "sales_flag = 1",
            "is_primary": True,
            "generation": "g",
        },
        {
            "concept_ref": "concept:carrier",
            "target_ref": "field:flt.flight.ops",
            "description": "运营承运人",
            "condition": "operating_flag = 1",
            "is_primary": False,
            "generation": "g",
        },
        {
            "concept_ref": "concept:carrier",
            "target_ref": "field:flt.flight.stale",
            "description": "旧代映射",
            "condition": "old = 1",
            "is_primary": False,
            "generation": "old",
        },
    ]

    before = knowledge.round_trip_counts()
    hits = knowledge.search("承运人", "all", 10)
    after = knowledge.round_trip_counts()
    found = _by_ref(hits)

    assert found[carrier["ref"]]["sources"] == ["alias"]
    assert (
        found[carrier["ref"]]["concept_matches"]
        == found["field:flt.flight.sales"]["concept_matches"]
    )
    assert "field:flt.flight.sales" in found, found.keys()
    assert "field:flt.flight.ops" in found, found.keys()
    assert found["field:flt.flight.sales"]["concept_matches"] == [
        {
            "name": "承运人",
            "concept_ref": "concept:carrier",
            "description": "销售承运人",
            "condition": "sales_flag = 1",
            "is_primary": True,
        }
    ]
    assert found["field:flt.flight.ops"]["concept_matches"] == [
        {
            "name": "承运人",
            "concept_ref": "concept:carrier",
            "description": "运营承运人",
            "condition": "operating_flag = 1",
            "is_primary": False,
        }
    ]
    assert "field:flt.flight.stale" not in found
    assert sum(after[kind] - count for kind, count in before.items()) <= 5


def test_physical_seed_expands_back_to_mapping_concept(stores):
    stores.add_node("concept:carrier", name="承运人")
    stores.add_node("table:flt.flight", name="flight")
    field = stores.add_node(
        "field:flt.flight.sales", name="sales", comment="销售承运人编号"
    )
    stores.structural = [("HAS_FIELD", "table:flt.flight", field["ref"])]
    stores.maps = [
        {
            "concept_ref": "concept:carrier",
            "target_ref": field["ref"],
            "description": "销售承运人",
            "condition": "sales_flag = 1",
            "is_primary": True,
            "generation": "g",
        }
    ]
    stores.fulltext = [field]

    hits = _by_ref(knowledge.search("销售承运人编号", "fields", 10))

    assert hits["concept:carrier"]["sources"] == ["graph"]
    assert hits["concept:carrier"]["concept_matches"] == [
        {
            "name": "承运人",
            "concept_ref": "concept:carrier",
            "description": "销售承运人",
            "condition": "sales_flag = 1",
            "is_primary": True,
        }
    ]
    assert (
        hits[field["ref"]]["concept_matches"]
        == hits["concept:carrier"]["concept_matches"]
    )


def test_physical_field_seed_reverse_mapping_respects_generation(stores):
    stores.add_node("concept:carrier", name="承运人")
    stores.add_node("concept:carrier_old", name="旧承运人")
    stores.add_node("table:flt.flight", name="flight")
    field = stores.add_node(
        "field:flt.flight.sales", name="sales", comment="销售承运人"
    )
    stores.structural = [("HAS_FIELD", "table:flt.flight", field["ref"])]
    stores.maps = [
        {
            "concept_ref": "concept:carrier",
            "target_ref": field["ref"],
            "description": "销售承运人",
            "condition": "sales_flag = 1",
            "is_primary": True,
            "generation": "g",
        },
        {
            "concept_ref": "concept:carrier_old",
            "target_ref": field["ref"],
            "description": "旧代销售承运人",
            "condition": "old_sales_flag = 1",
            "is_primary": False,
            "generation": "old",
        },
    ]
    stores.fulltext = [field]

    hits = _by_ref(knowledge.search("销售承运人", "fields", 10))

    assert "concept:carrier" in hits
    assert "concept:carrier_old" not in hits
    assert hits["concept:carrier"]["concept_matches"] == [
        {
            "name": "承运人",
            "concept_ref": "concept:carrier",
            "description": "销售承运人",
            "condition": "sales_flag = 1",
            "is_primary": True,
        }
    ]


def test_table_seed_field_mapping_respects_generation(stores):
    stores.add_node("concept:carrier", name="承运人")
    stores.add_node("concept:carrier_old", name="旧承运人")
    table = stores.add_node("table:flt.flight", name="flight")
    current = stores.add_node("field:flt.flight.sales", name="sales")
    stale = stores.add_node("field:flt.flight.stale", name="stale")
    stores.structural = [
        ("HAS_FIELD", table["ref"], current["ref"]),
        ("HAS_FIELD", table["ref"], stale["ref"]),
    ]
    stores.maps = [
        {
            "concept_ref": "concept:carrier",
            "target_ref": current["ref"],
            "description": "当前代字段",
            "condition": "sales_flag = 1",
            "is_primary": True,
            "generation": "g",
        },
        {
            "concept_ref": "concept:carrier_old",
            "target_ref": stale["ref"],
            "description": "旧代字段",
            "condition": "old_sales_flag = 1",
            "is_primary": False,
            "generation": "old",
        },
    ]
    stores.exact = [table]

    hits = _by_ref(knowledge.search("flight", "all", 10))

    assert "concept:carrier" in hits
    assert "concept:carrier_old" not in hits
    assert hits["concept:carrier"]["concept_matches"] == [
        {
            "name": "承运人",
            "concept_ref": "concept:carrier",
            "description": "当前代字段",
            "condition": "sales_flag = 1",
            "is_primary": True,
        }
    ]


def test_concept_seed_maps_directly_to_table(stores):
    stores.add_node("concept:carrier_table", name="承运人表", synonyms=["航司表"])
    table = stores.add_node("table:flt.flight", name="flight")
    stores.maps = [
        {
            "concept_ref": "concept:carrier_table",
            "target_ref": table["ref"],
            "description": "承运人所在航班表",
            "condition": "flight_no IS NOT NULL",
            "is_primary": False,
            "generation": "g",
        }
    ]

    hits = _by_ref(knowledge.search("航司表", "all", 10))

    assert hits[table["ref"]]["type"] == "table"
    assert hits[table["ref"]]["concept_matches"] == [
        {
            "name": "承运人表",
            "concept_ref": "concept:carrier_table",
            "description": "承运人所在航班表",
            "condition": "flight_no IS NOT NULL",
            "is_primary": False,
        }
    ]


def test_multiple_concepts_mapping_same_field_merge_deterministically(stores):
    stores.add_node("concept:carrier_b", name="承运人乙", synonyms=["承运人"])
    stores.add_node("concept:carrier_a", name="承运人甲", synonyms=["承运人"])
    stores.add_node("table:flt.flight", name="flight")
    field = stores.add_node("field:flt.flight.code", name="code")
    stores.structural = [("HAS_FIELD", "table:flt.flight", field["ref"])]
    maps = [
        {
            "concept_ref": "concept:carrier_a",
            "target_ref": field["ref"],
            "description": "甲说明",
            "condition": "a = 1",
            "is_primary": False,
            "generation": "g",
        },
        {
            "concept_ref": "concept:carrier_b",
            "target_ref": field["ref"],
            "description": "乙说明",
            "condition": "b = 1",
            "is_primary": True,
            "generation": "g",
        },
    ]
    stores.maps = maps
    first = _by_ref(knowledge.search("承运人", "fields", 10))[field["ref"]]
    stores.maps = list(reversed(maps))
    second = _by_ref(knowledge.search("承运人", "fields", 10))[field["ref"]]

    expected = [
        {
            "name": "承运人乙",
            "concept_ref": "concept:carrier_b",
            "description": "乙说明",
            "condition": "b = 1",
            "is_primary": True,
        },
        {
            "name": "承运人甲",
            "concept_ref": "concept:carrier_a",
            "description": "甲说明",
            "condition": "a = 1",
            "is_primary": False,
        },
    ]
    assert first["concept_matches"] == expected
    assert second["concept_matches"] == expected


def test_merge_concept_matches_deduplicates_same_concept_ref():
    duplicated = [
        {
            "name": "承运人",
            "concept_ref": "concept:carrier",
            "description": "a 非主说明",
            "condition": "old = 1",
            "is_primary": False,
        },
        {
            "name": "承运人",
            "concept_ref": "concept:carrier",
            "description": "z 主说明",
            "condition": "new = 1",
            "is_primary": True,
        },
        {
            "name": "机场",
            "concept_ref": "concept:airport",
            "description": "机场说明",
            "condition": "apt = 1",
            "is_primary": True,
        },
    ]

    forward = knowledge._merge_concept_matches(duplicated)
    backward = knowledge._merge_concept_matches(list(reversed(duplicated)))

    assert forward == backward
    refs = [match["concept_ref"] for match in forward]
    assert sorted(refs) == ["concept:airport", "concept:carrier"]
    assert len(refs) == len(set(refs))
    [carrier] = [
        match for match in forward if match["concept_ref"] == "concept:carrier"
    ]
    # The surviving row is a complete, unchanged input row, not a mixture.
    assert carrier == duplicated[1]


def test_table_seed_multiple_fields_same_concept_dedups_deterministically(stores):
    stores.add_node("concept:carrier", name="承运人")
    table = stores.add_node("table:flt.flight", name="flight")
    sales = stores.add_node("field:flt.flight.sales", name="sales")
    ops = stores.add_node("field:flt.flight.ops", name="ops")
    stores.structural = [
        ("HAS_FIELD", table["ref"], sales["ref"]),
        ("HAS_FIELD", table["ref"], ops["ref"]),
    ]
    maps = [
        {
            "concept_ref": "concept:carrier",
            "target_ref": sales["ref"],
            "description": "a 非主说明",
            "condition": "sales_flag = 1",
            "is_primary": False,
            "generation": "g",
        },
        {
            "concept_ref": "concept:carrier",
            "target_ref": ops["ref"],
            "description": "z 主说明",
            "condition": "ops_flag = 1",
            "is_primary": True,
            "generation": "g",
        },
    ]
    stores.maps = maps
    stores.fulltext = [table]

    first = _by_ref(knowledge.search("flight", "all", 10))
    stores.maps = list(reversed(maps))
    second = _by_ref(knowledge.search("flight", "all", 10))

    for ref in ("concept:carrier", table["ref"]):
        assert (
            first[ref]["concept_matches"]
            == second[ref]["concept_matches"]
            == [
                {
                    "name": "承运人",
                    "concept_ref": "concept:carrier",
                    "description": "z 主说明",
                    "condition": "ops_flag = 1",
                    "is_primary": True,
                }
            ]
        )


def test_concept_seed_is_not_reverse_expanded(stores):
    stores.add_node("concept:carrier", name="承运人", synonyms=["承运人"])
    stores.add_node("concept:other", name="其他概念")
    # Only a reverse mapping points at the seed; it must stay hidden because
    # the seed is a Concept, not a physical field/table.
    stores.maps = [
        {
            "concept_ref": "concept:other",
            "target_ref": "concept:carrier",
            "description": "不应展开的概念映射",
            "condition": "x = 1",
            "is_primary": True,
            "generation": "g",
        }
    ]

    hits = _by_ref(knowledge.search("承运人", "all", 10))

    assert "concept:carrier" in hits
    assert "concept:other" not in hits


def test_wide_mapping_relevant_late_ref_field_enters_top_five(stores):
    stores.add_node("concept:wide", name="宽表目标", synonyms=["宽表"])
    stores.add_node("table:wide.ds.t_wide", name="t_wide")
    stores.structural = []
    stores.maps = []
    for index in range(1, 81):
        ref = f"field:wide.ds.t_wide.c{index:03d}"
        stores.add_node(ref, name=f"c{index:03d}")
        stores.structural.append(("HAS_FIELD", "table:wide.ds.t_wide", ref))
        stores.maps.append(
            {
                "concept_ref": "concept:wide",
                "target_ref": ref,
                "description": "宽表目标字段，统计口径"
                if index == 80
                else f"普通字段 {index}",
                "condition": "status = 1",
                "is_primary": False,
                "generation": "g",
            }
        )

    before = knowledge.round_trip_counts()
    hits = knowledge.search("宽表目标", "fields", 5)
    after = knowledge.round_trip_counts()

    assert "field:wide.ds.t_wide.c080" in {hit["ref"] for hit in hits}
    assert sum(after[kind] - count for kind, count in before.items()) <= 5


def test_wide_mapping_expansion_keeps_relevant_row_before_limit(stores):
    stores.add_node("concept:wide", name="宽表目标")
    stores.add_node("table:wide.ds.t_wide", name="t_wide")
    stores.maps = []
    for index in range(1, 251):
        ref = f"field:wide.ds.t_wide.c{index:03d}"
        stores.add_node(ref, name=f"c{index:03d}")
        stores.maps.append(
            {
                "concept_ref": "concept:wide",
                "target_ref": ref,
                "description": f"字段 {index}",
                "condition": "宽表目标 = 1" if index == 250 else None,
                "is_primary": False,
                "generation": "g",
            }
        )

    hits = _by_ref(knowledge.search("宽表目标", "fields", 5))

    assert stores.mapping_row_counts == [knowledge.MAPPING_EXPANSION_LIMIT]
    assert hits["field:wide.ds.t_wide.c250"]["concept_matches"][0]["condition"] == (
        "宽表目标 = 1"
    )


def test_tables_scope_uses_field_comment_and_keeps_exact_table_first(stores):
    stores.add_node("table:shop.orders", name="orders")
    stores.add_node("table:shop.exact", name="业务时段")
    field = stores.add_node(
        "field:shop.orders.block_time", name="block_time", comment="业务时段"
    )
    stores.structural = [("HAS_FIELD", "table:shop.orders", field["ref"])]
    stores.fulltext = [field]
    stores.exact = [stores.tables["table:shop.exact"]]

    before = knowledge.round_trip_counts()
    hits = knowledge.search("业务时段", "tables", 5)
    after = knowledge.round_trip_counts()

    assert [hit["type"] for hit in hits] == ["table", "table"]
    assert hits[0]["ref"] == "table:shop.exact"
    assert {hit["ref"] for hit in hits} == {
        "table:shop.exact",
        "table:shop.orders",
    }
    assert sum(after[kind] - count for kind, count in before.items()) <= 5


def test_results_without_concept_mapping_have_empty_concept_matches(stores):
    stores.add_node("table:shop.orders", name="orders")
    stores.fulltext = [stores.tables["table:shop.orders"]]

    [hit] = knowledge.search("orders", "tables", 1)

    assert hit["ref"] == "table:shop.orders"
    assert hit["concept_matches"] == []


@pytest.mark.parametrize("target_kind", ["table", "field"])
@pytest.mark.parametrize("query", ["承运人", "航司"])
def test_tables_scope_recalls_concept_alias_via_mapping(stores, target_kind, query):
    concept = stores.add_node("concept:carrier", name="承运人", synonyms=["航司"])
    table = stores.add_node("table:flt.flight")
    field = stores.add_node("field:flt.flight.carrier")
    stores.structural = [("HAS_FIELD", table["ref"], field["ref"])]
    target = table if target_kind == "table" else field
    stores.maps = [
        {
            "concept_ref": concept["ref"],
            "target_ref": target["ref"],
            "description": "主承运映射",
            "condition": "is_active = 1",
            "is_primary": True,
        }
    ]

    expected = [
        {
            "name": "承运人",
            "concept_ref": concept["ref"],
            "description": "主承运映射",
            "condition": "is_active = 1",
            "is_primary": True,
        }
    ]
    for top_k in (1, 10):
        [hit] = knowledge.search(query, "tables", top_k)
        assert hit["ref"] == table["ref"]
        assert hit["sources"] == ["graph"]
        assert hit["concept_matches"] == expected


@pytest.mark.parametrize("scope", ["all", "tables"])
def test_shared_alias_cap_only_narrows_to_mapped_tables(stores, scope):
    stores.add_node("concept:orders_a", name="订单甲", synonyms=["订单"])
    stores.add_node("concept:orders_b", name="订单乙", synonyms=["订单"])
    mapped = stores.add_node("table:shop.orders", name="orders")
    unrelated = stores.add_node("table:shop.other", name="other")
    field = stores.add_node("field:shop.orders.carrier", name="carrier")
    stores.structural = [("HAS_FIELD", mapped["ref"], field["ref"])]
    stores.maps = [
        {
            "concept_ref": "concept:orders_a",
            "target_ref": field["ref"],
            "description": "映射字段",
            "condition": None,
            "is_primary": True,
            "generation": "g",
        }
    ]
    stores.fulltext = stores.vectors = [mapped, unrelated]

    hits = _by_ref(knowledge.search("订单", scope, 10))

    assert hits[mapped["ref"]]["confidence"] == "medium"
    assert hits[unrelated["ref"]]["confidence"] == "high"


@pytest.mark.parametrize("has_mappings", [False, True])
def test_shared_alias_cap_when_no_seed_has_expansion(stores, has_mappings):
    for ref in ("concept:a", "concept:b"):
        stores.add_node(ref, synonyms=["共享别名"])
    table = stores.add_node("table:shop.orders")
    stores.fulltext = stores.vectors = [table]
    if has_mappings:
        other = stores.add_node("table:shop.other")
        stores.add_node("concept:elsewhere")
        stores.maps = [{"concept_ref": "concept:elsewhere", "target_ref": other["ref"]}]

    [hit] = knowledge.search("共享别名", "tables", 10)

    assert hit["ref"] == table["ref"]
    assert hit["sources"] == ["fulltext", "vector"]
    assert hit["concept_matches"] == []
    assert hit["confidence"] == ("high" if has_mappings else "medium")


def test_unmapped_neighbors_keep_legacy_relevance():
    assert (
        knowledge._mapping_relevance(
            {"ref": "table:shop.orders", "name": "orders"}, [], "orders"
        )
        == 1
    )

    matches = [
        {
            "concept_ref": "concept:carrier",
            "description": "销售承运人",
            "condition": "sales_flag = 1",
            "is_primary": True,
        }
    ]
    assert (
        knowledge._mapping_relevance(
            {"ref": "field:shop.sales", "name": "sales"}, matches, "承运人"
        )
        == 0
    )
    assert (
        knowledge._mapping_relevance(
            {"ref": "field:shop.sales", "name": "sales"}, matches, "无关"
        )
        == 1
    )
