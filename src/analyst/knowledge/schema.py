"""Live schema plus approved descriptions and logical join relationships.

No database driver or agent-framework dependencies. The source adapter supplies
metadata SQL, and the caller supplies a bounded read function.
"""

from collections import defaultdict

from analyst.errors import PolicyError
from analyst.knowledge.retrieval import match_score, terms


class SchemaCatalog:
    def __init__(self, columns: list[dict], metadata: dict):
        self.tables = defaultdict(list)
        for column in columns:
            self.tables[column["table_name"]].append(column)
        self.metadata = metadata

    @classmethod
    def inspect(cls, source, read, metadata: dict):
        names, rows, truncated = read(source.schema_sql())
        if truncated:
            raise PolicyError("Schema catalog exceeds metadata limits; use describe_table for known tables.")
        return cls([dict(zip(names, row)) for row in rows], metadata)

    def supports(self, required: dict[str, list[str]]) -> bool:
        return all(table in self.tables and set(columns) <= {c["column_name"] for c in self.tables[table]}
                   for table, columns in required.items())

    def search(self, query: str, limit: int) -> list[dict]:
        query_terms = terms(query)
        matches = []
        for table, columns in self.tables.items():
            doc = self.metadata.get("tables", {}).get(table, {})
            descriptions = doc.get("columns", {})
            ranked = sorted(columns, key=lambda c: -match_score(
                query_terms, c["column_name"], descriptions.get(c["column_name"], ""),
            ))
            score = match_score(query_terms, table + " " + doc.get("description", ""),
                                " ".join(c["column_name"] + " " + descriptions.get(c["column_name"], "")
                                         for c in columns))
            if score:
                matches.append((score, {
                    "table": table, "description": doc.get("description", ""),
                    "grain": doc.get("grain", "Not documented; inspect keys before joining."),
                    "columns": [{"name": c["column_name"], "type": c["data_type"],
                                 "primary_key_position": c["primary_key_position"],
                                 "description": descriptions.get(c["column_name"], "")}
                                for c in ranked[:8]],
                    "columns_omitted": max(0, len(columns)-8),
                }))
        return [record for _, record in sorted(matches, key=lambda item: (-item[0], item[1]["table"]))[:limit]]

    def relationships(self, foreign_keys: list[dict], table: str | None = None) -> list[dict]:
        groups = defaultdict(list)
        for key in foreign_keys:
            groups[(key["from_table"], key["constraint_id"])].append(key)
        result = []
        for (child, _), keys in groups.items():
            keys.sort(key=lambda key: key["position"])
            parent = keys[0]["to_table"]
            primary = sorted((c for c in self.tables.get(parent, []) if c["primary_key_position"]),
                             key=lambda c: c["primary_key_position"])
            result.append({
                "from_table": child, "from_columns": [key["from_column"] for key in keys],
                "to_table": parent,
                "to_columns": [key["to_column"] or (primary[i]["column_name"] if i < len(primary) else None)
                               for i, key in enumerate(keys)],
                "source": "declared_foreign_key",
                "cardinality": "Child uniqueness is not inferred from a foreign key.",
                "join_rule": "Use every column of composite keys; declaration does not prove data integrity.",
            })
        for relation in self.metadata.get("relationships", []):
            if (self.supports({relation["from_table"]: relation["from_columns"]})
                    and self.supports({relation["to_table"]: relation["to_columns"]})) and not any(
                all(existing[key] == relation[key] for key in
                    ("from_table", "from_columns", "to_table", "to_columns")) for existing in result
            ):
                result.append({**relation, "source": "documented_logical_join"})
        return [r for r in result if table is None or table in (r["from_table"], r["to_table"])]
