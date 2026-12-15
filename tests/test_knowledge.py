"""Offline checks for schema tools, curated patterns and bounded example context."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelRequest, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel

from analyst import config
from analyst.agent.factory import build_agent
from analyst.context.policy import ContextSettings
from analyst.context.messages import ConversationContext, message_bytes
from analyst.sql.source import QueryError, SQLiteSource
from analyst.agent.deps import Deps
from analyst.knowledge.examples import ExampleCatalog, SQLExample
from analyst.errors import PolicyError
from analyst.runtime import Runtime
from analyst.knowledge.schema import SchemaCatalog
from tests.support import RuntimeFixture, count_orders, response


def complete_schema(catalog):
    columns = {(table, column) for e in catalog.examples for table, names in e.required_schema.items()
               for column in names}
    return SchemaCatalog([{"table_name": t, "column_name": c, "data_type": "TEXT",
                           "primary_key_position": 0} for t, c in sorted(columns)], {})


class SchemaToolTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "source.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript("""
                CREATE TABLE customers(customer_id TEXT PRIMARY KEY, customer_unique_id TEXT);
                CREATE TABLE orders(order_id TEXT PRIMARY KEY, customer_id TEXT REFERENCES customers);
                CREATE TABLE order_items(order_id TEXT, price REAL, freight_value REAL);
                CREATE TABLE parents(a TEXT, b TEXT, PRIMARY KEY(a,b));
                CREATE TABLE children(x TEXT,y TEXT, FOREIGN KEY(x,y) REFERENCES parents);
            """)
        source = SQLiteSource(path)
        self.deps = Deps(conn=source.connect(), source=source,
                         schema_metadata=json.loads(config.Settings.from_env().schema_catalog_path.read_text()))
        self.addCleanup(source.close, self.deps.conn)
        self.ctx = SimpleNamespace(deps=self.deps, run_id="schema-test")
        self.tools = build_agent(TestModel())._function_toolset.tools

    def call(self, name, **kwargs):
        return json.loads(self.tools[name].function(self.ctx, **kwargs))

    def test_schema_search_uses_business_aliases_and_live_columns(self):
        tables = self.call("search_schema", query="shipping charges")["tables"]
        self.assertEqual(tables[0]["table"], "order_items")
        self.assertEqual(tables[0]["columns"][0]["name"], "freight_value")
        self.assertNotIn("product_id", {c["name"] for c in tables[0]["columns"]})
        self.assertEqual(self.call("search_schema", query="neutrino spectroscopy")["tables"], [])
        self.assertEqual(self.call("search_schema", query="repeat buyers")["tables"][0]["table"], "customers")

    def test_declared_and_logical_relationships_have_separate_provenance(self):
        relations = self.call("get_relationships")["relationships"]
        declared = next(r for r in relations if r["from_table"] == "orders")
        self.assertEqual(declared["source"], "declared_foreign_key")
        self.assertEqual(declared["to_columns"], ["customer_id"])
        logical = next(r for r in relations if r["from_table"] == "order_items")
        self.assertEqual(logical["source"], "documented_logical_join")
        self.assertTrue(all(r["to_table"] not in {"products", "sellers", "geolocation"} for r in relations))
        focused = self.call("get_relationships", table="order_items")["relationships"]
        self.assertTrue(all("order_items" in (r["from_table"], r["to_table"]) for r in focused))

    def test_composite_implicit_primary_key_preserves_all_join_columns(self):
        relation = self.call("get_relationships", table="children")["relationships"][0]
        self.assertEqual(relation["from_columns"], ["x", "y"])
        self.assertEqual(relation["to_columns"], ["a", "b"])

    def test_metadata_and_tool_payloads_observe_limits(self):
        self.deps.max_result_bytes = 1024
        result = self.tools["search_schema"].function(self.ctx, query="shipping charges customers orders")
        self.assertLessEqual(len(result.encode()), 1024)
        self.assertTrue(json.loads(result)["truncated"])
        self.deps.schema = None
        self.deps.max_rows = 1
        with self.assertRaises(ModelRetry):
            self.call("search_schema", query="shipping charges")
        with self.assertRaises(ModelRetry):
            self.call("get_relationships", table="missing")

    def test_metadata_is_cached_per_run_and_never_counts_as_answer_sql(self):
        self.call("search_schema", query="shipping charges")
        with patch.object(self.deps.source, "schema_sql", side_effect=AssertionError("Should use cached schema")):
            self.call("search_schema", query="buyers")
        self.assertEqual(self.deps.executed_queries, {})


class ExampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ExampleCatalog.load(config.Settings.from_env().sql_examples_path)
        cls.schema = complete_schema(cls.catalog)

    def test_pattern_coverage_and_questions_are_separate_from_eval_fixtures(self):
        patterns = {p for e in self.catalog.examples for p in e.patterns}
        self.assertTrue({"cte", "multiple_ctes", "lag", "lead", "row_number", "dense_rank",
                         "running_total", "rolling_window", "conditional_aggregation",
                         "cohort_analysis", "rfm_analysis", "pareto_analysis", "self_join"} <= patterns)
        questions = set()
        for filename in ("questions.yaml", "conversation.yaml", "conversations.yaml"):
            fixture = yaml.safe_load((Path(__file__).resolve().parents[1] / "evals" / filename).read_text())
            cases = fixture if isinstance(fixture, list) else fixture["turns"]
            questions.update(" ".join(case["question"].casefold().split()) for case in cases)
        self.assertTrue(all(" ".join(e.question.casefold().split()) not in questions for e in self.catalog.examples))

    def test_simple_retrieval_is_relevant_bounded_and_filters_incompatible_schema(self):
        for query, expected in (("RFM recency frequency monetary customers", "customer_rfm_quintiles"),
                                ("previous next month growth", "monthly_neighbors"),
                                ("three month moving average", "monthly_rolling_revenue"),
                                ("seller ratings", "seller_order_reviews")):
            with self.subTest(query=query):
                found = self.catalog.search(query, self.schema, "SQLite")
                self.assertEqual(found[0]["id"], expected)
                self.assertLessEqual(len(found), 2)
        self.assertEqual(self.catalog.search("neutrino spectroscopy", self.schema, "SQLite"), [])
        self.assertEqual(self.catalog.search("RFM", self.schema, "PostgreSQL"), [])
        empty = SchemaCatalog([], {})
        self.assertEqual(self.catalog.search("RFM", empty, "SQLite"), [])
        self.assertEqual(dict(empty.tables), {})  # Compatibility checks cannot add phantom tables.

    def test_catalog_rejects_writes_and_duplicate_ids(self):
        example = self.catalog.examples[0]
        with self.assertRaises(PolicyError):
            ExampleCatalog([example.model_copy(update={"sql": "DELETE FROM orders"})])
        with self.assertRaises(ValueError):
            ExampleCatalog([example, example])

    def test_examples_fit_context_budget_without_mutating_history_or_live_turn(self):
        examples = self.catalog.search("RFM recency monetary customer", self.schema, "SQLite")
        live = [ModelRequest(parts=[UserPromptPart("Calculate RFM")], run_id="current")]
        original = deepcopy(live)
        context = ConversationContext([], "Calculate RFM", "current", ContextSettings(), examples=examples)
        selected, stats = context.prepare(live, 12000)
        self.assertTrue(stats["example_ids"])
        self.assertLessEqual(stats["example_bytes"], 8000)
        self.assertEqual(selected[-1], original[-1])
        self.assertEqual(live, original)
        self.assertLessEqual(message_bytes(selected), 12000)
        tight, stats = context.prepare(live, message_bytes(live)+10)
        self.assertEqual(stats["example_ids"], [])
        self.assertEqual(tight, live)

    def test_window_calendar_and_pareto_crossing_match_hand_calculated_results(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript("""
                CREATE TABLE orders(order_id TEXT, order_status TEXT, order_purchase_timestamp TEXT);
                CREATE TABLE order_items(order_id TEXT, product_id TEXT, price REAL);
                INSERT INTO orders VALUES ('a','delivered','2017-01-01'),('b','delivered','2017-03-01');
                INSERT INTO order_items VALUES ('a','x',100),('b','y',300);
            """)
            examples = {e.id: e.sql for e in self.catalog.examples}
            rolling = conn.execute(examples["monthly_rolling_revenue"]).fetchall()
            self.assertEqual(rolling[2], ("2017-03-01", 300.0, 400.0, 133.33, 3))
            neighbors = conn.execute(examples["monthly_neighbors"]).fetchall()
            self.assertEqual(neighbors[1][1:4], (0.0, 100.0, 300.0))
            conn.execute("DELETE FROM order_items")
            conn.executemany("INSERT INTO order_items VALUES ('a',?,?)", [("x",70),("y",20),("z",10)])
            self.assertEqual(conn.execute(examples["product_pareto_threshold"]).fetchone(), (2,90.0))

    def test_person_identity_cohort_rfm_and_consecutive_self_join(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript("""
                CREATE TABLE orders(order_id TEXT,customer_id TEXT,order_status TEXT,order_purchase_timestamp TEXT);
                CREATE TABLE customers(customer_id TEXT,customer_unique_id TEXT);
                CREATE TABLE order_items(order_id TEXT,price REAL);
                INSERT INTO customers VALUES ('c1','p1'),('c2','p1'),('c3','p1'),('c4','p2'),('c5','p3'),('c6','p3');
                INSERT INTO orders VALUES
                  ('a','c1','delivered','2017-01-01'),('b','c2','delivered','2017-01-02'),
                  ('c','c3','delivered','2017-03-01'),('x','c4','delivered','2017-01-01'),
                  ('prev','c5','delivered','2016-12-01'),('cur','c6','delivered','2017-02-01');
                INSERT INTO order_items VALUES ('a',40),('a',40),('b',20),('c',100),('x',5),('prev',1),('cur',1);
            """)
            examples = {e.id: e.sql for e in self.catalog.examples}
            pairs = conn.execute(examples["consecutive_customer_orders"]).fetchall()
            self.assertEqual({(r[1],r[2]) for r in pairs}, {("a","b"),("b","c"),("prev","cur")})
            self.assertIn(("p1","a","b",1.0), pairs)
            customer = conn.execute(examples["customer_rfm_quintiles"]).fetchone()
            self.assertEqual((customer[0],customer[2],customer[3]), ("p1",3,200.0))
            retention = conn.execute(examples["first_purchase_retention"]).fetchall()
            self.assertEqual(retention[0], ("2017-01-01",0,2,2,100.0))
            self.assertEqual(retention[2], ("2017-01-01",2,2,1,50.0))
            self.assertTrue(all(r[0] == "2017-01-01" for r in retention))

    def test_review_average_weights_orders_without_item_review_multiplication(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript("""
                CREATE TABLE orders(order_id TEXT,order_status TEXT);
                CREATE TABLE order_items(order_id TEXT,seller_id TEXT);
                CREATE TABLE order_reviews(order_id TEXT,review_score REAL);
            """)
            for i in range(20):
                conn.execute("INSERT INTO orders VALUES (?, 'delivered')", (str(i),))
                conn.execute("INSERT INTO order_items VALUES (?, 'seller')", (str(i),))
                conn.execute("INSERT INTO order_reviews VALUES (?,5)", (str(i),))
            conn.executemany("INSERT INTO order_items VALUES ('0','seller')", [(),()])
            conn.execute("INSERT INTO order_reviews VALUES ('0',1)")
            sql = next(e.sql for e in self.catalog.examples if e.id == "seller_order_reviews")
            self.assertEqual(conn.execute(sql).fetchone(), ("seller",20,4.9))


class ExampleRuntimeTests(RuntimeFixture, unittest.IsolatedAsyncioTestCase):
    def make_catalog(self):
        return ExampleCatalog([SQLExample(
            id="count_pattern", question="Count orders", patterns=["count"], grain="One scalar",
            assumptions=["Use current filters."], required_schema={"orders": ["id"]},
            sql="SELECT COUNT(*) FROM orders",
        )])

    def configured(self, function=count_orders):
        return Runtime(db_path=self.db_path, glossary_path=self.glossary_path, state_path=self.state_path,
                       model=FunctionModel(function), example_catalog=self.make_catalog())

    async def test_examples_reach_model_and_events_but_not_original_conversation(self):
        seen = []
        def inspect(messages, info):
            seen.extend(p.content for m in messages for p in m.parts if isinstance(p, TextPart))
            return count_orders(messages, info)
        runtime = self.configured(inspect)
        run = await runtime.run_analysis(self.session.id, "Count orders")
        self.assertEqual(run.status, "succeeded")
        self.assertTrue(any("count_pattern" in text for text in seen))
        self.assertEqual(run.versions["examples"], runtime.examples.version)
        self.assertNotIn("count_pattern", runtime.store.history(self.session.id))
        events = [e["details"] for e in runtime.store.events(run.id) if e["kind"] == "context_prepared"]
        self.assertTrue(all(e["example_ids"] == ["count_pattern"] for e in events))

    async def test_example_sql_cannot_satisfy_fresh_query_provenance(self):
        def fabricated(messages, info):
            return response(info.output_tools[0].name, {"value": "3", "explanation": "From example",
                                                      "sql": "SELECT COUNT(*) FROM orders"})
        runtime = self.configured(fabricated)
        run = await runtime.run_analysis(self.session.id, "Count orders")
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_code, "invalid_output")
        self.assertEqual(run.queries, [])

    async def test_optional_example_metadata_failure_does_not_fail_analysis(self):
        runtime = self.configured()
        with patch.object(runtime.source, "schema_sql", side_effect=QueryError("Metadata unavailable")):
            run = await runtime.run_analysis(self.session.id, "Count orders")
        self.assertEqual(run.status, "succeeded")
        self.assertTrue(any(e["kind"] == "examples_unavailable" for e in runtime.store.events(run.id)))


if __name__ == "__main__":
    unittest.main()
