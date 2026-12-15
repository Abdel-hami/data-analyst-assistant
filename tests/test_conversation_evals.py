"""Offline tests for ordered conversation scoring and effective SQL scopes."""

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from pydantic_ai import models
from pydantic_ai.messages import ModelMessagesTypeAdapter, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from analyst.config import RunLimits
from analyst.runtime import Runtime
from evals.run_conversation import (
    check_references, check_scope, evaluate_conversation, load_conversation, run_evaluation,
)
from tests.support import response


class ConversationFixture:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db_path = self.root / "data.db"
        self.glossary = self.root / "glossary.md"
        self.glossary.write_text("Revenue is delivered item price; freight is item freight_value.", encoding="utf-8")
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript("""
                CREATE TABLE customers(customer_id TEXT, customer_unique_id TEXT, customer_state TEXT);
                INSERT INTO customers VALUES
                  ('c1','p1','RJ'),('c2','p2','SP'),('c3','p3','RJ'),
                  ('c4','p4','SP'),('c5','p5','RJ'),('c6','p6','RJ');
                CREATE TABLE orders(order_id TEXT, customer_id TEXT, order_status TEXT,
                                    order_purchase_timestamp TEXT);
                INSERT INTO orders VALUES
                  ('a','c1','delivered','2017-06-01'),('b','c2','delivered','2017-06-01'),
                  ('c','c3','delivered','2018-06-01'),('d','c4','delivered','2018-06-01'),
                  ('e','c5','canceled','2017-06-01'),('f','c6','delivered','2017-06-01');
                CREATE TABLE order_items(order_id TEXT, price REAL, freight_value REAL);
                INSERT INTO order_items VALUES
                  ('a',60,6),('a',40,4),('b',200,20),('c',300,30),('d',400,40),('e',999,99);
            """)
            conn.commit()
        # Keep the original 15-turn baseline covered independently of the new default.
        self.conversation = deepcopy(load_conversation(
            Path(__file__).resolve().parents[1] / "evals" / "conversation.yaml",
        ))
        values = ["300.0", "700.0", "400.0", "300.0", "100.0", "1", "100.0", "1",
                  "300.0", "30.0", "300.0", "400.0", "300.0", "1000.0", "300.0"]
        for case, value in zip(self.conversation["turns"], values):
            case["expected_answer"] = value
        self.network = patch.object(models, "ALLOW_MODEL_REQUESTS", False)
        self.network.start()
        self.addCleanup(self.network.stop)

    def make_runtime(self, incorrect=False, fail_turn=None, **kwargs):
        cases = {case["question"].strip(): case for case in self.conversation["turns"]}
        def respond(messages, info):
            start = max(i for i, message in enumerate(messages)
                        if any(isinstance(p, UserPromptPart) for p in message.parts))
            question = next(p.content for p in messages[start].parts if isinstance(p, UserPromptPart))
            case = cases[question]
            if case["id"] == fail_turn:
                raise RuntimeError("Deterministic model failure for this turn.")
            sql = case["gold_sql"]
            if incorrect and case["id"] in {"c11", "c15"}:
                sql = self.conversation["turns"][4]["gold_sql"]  # Incorrectly restore RJ.
            elif incorrect and case["id"] == "c10":
                sql = self.conversation["turns"][8]["gold_sql"]  # Price is not freight.
            queried = [p for m in messages[start:] for p in m.parts
                       if isinstance(p, ToolReturnPart) and p.tool_name == "run_sql"]
            if not queried:
                return response("run_sql", {"query": sql})
            value = queried[-1].content.strip().splitlines()[-1]
            return response(info.output_tools[0].name,
                            {"value": value, "explanation": "Read from SQL result.", "sql": sql})
        return Runtime(db_path=self.db_path, glossary_path=self.glossary,
                       model=FunctionModel(respond), limits=RunLimits(timeout_s=5), **kwargs)


class ScopeTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.runtime = self.make_runtime(state_path=self.root / "scope.db")
        self.conn = self.runtime.source.connect()
        self.addCleanup(self.runtime.source.close, self.conn)

    def test_all_reference_answers_and_filters_are_consistent(self):
        check_references(self.runtime.source, self.conn, self.conversation["turns"], 1)
        turns = self.conversation["turns"]
        self.assertEqual(len(turns), 15)
        self.assertEqual(turns[10]["expected_scope"]["customer_state"], None)
        self.assertEqual(turns[14]["expected_scope"], turns[8]["expected_scope"])

    def test_scope_accepts_equivalent_date_range_and_state_subquery(self):
        sql = """SELECT SUM(item.price) FROM orders ord
            JOIN order_items item ON item.order_id=ord.order_id
            WHERE ord.order_status='delivered'
              AND ord.order_purchase_timestamp >= '2017-01-01'
              AND ord.order_purchase_timestamp < '2018-01-01'
              AND ord.customer_id IN (SELECT customer_id FROM customers WHERE customer_state='RJ')"""
        scope = self.conversation["turns"][4]["expected_scope"]
        self.assertTrue(check_scope(self.runtime.source, self.conn, sql, scope, 1)["passed"])

    def test_scope_detects_missing_or_stale_filters_and_ignores_irrelevant_literals(self):
        cases = self.conversation["turns"]
        for sql, expected in ((cases[13]["gold_sql"], cases[4]["expected_scope"]),
                              (cases[4]["gold_sql"], cases[8]["expected_scope"]),
                              (cases[2]["gold_sql"], cases[4]["expected_scope"])):
            with self.subTest(sql=sql):
                result = check_scope(self.runtime.source, self.conn, sql, expected, 1)
                self.assertFalse(result["passed"])
                self.assertGreater(result["missing_orders"] + result["unexpected_orders"], 0)
        sql = cases[13]["gold_sql"] + " AND ('RJ'='RJ' OR 1=1)"
        self.assertFalse(check_scope(self.runtime.source, self.conn, sql, cases[4]["expected_scope"], 1)["passed"])

    def test_scope_reports_unsupported_sql_instead_of_passing(self):
        for sql in ("SELECT 300", "SELECT COUNT(*) FROM orders GROUP BY order_status"):
            result = check_scope(self.runtime.source, self.conn, sql,
                                 self.conversation["turns"][8]["expected_scope"], 1)
            self.assertFalse(result["passed"])
            self.assertIsNotNone(result["error"])


class ConversationTests(ConversationFixture, unittest.IsolatedAsyncioTestCase):
    async def test_fifteen_questions_share_one_session_without_gold_history(self):
        runtime = self.make_runtime(state_path=self.root / "conversation.db")
        with redirect_stdout(io.StringIO()):
            report = await evaluate_conversation(runtime, self.conversation)
        self.assertEqual((report["score"], report["answer_score"], report["scope_score"]), (15, 15, 15))
        self.assertEqual(len(runtime.store.list_sessions()), 1)
        self.assertEqual({case["run"]["session_id"] for case in report["cases"]}, {report["session_id"]})
        history = ModelMessagesTypeAdapter.validate_json(runtime.store.history(report["session_id"]))
        questions = [p.content for m in history for p in m.parts if isinstance(p, UserPromptPart)]
        self.assertEqual(questions, [case["question"].strip() for case in self.conversation["turns"]])
        self.assertEqual(report["usage"]["requests"], 30)
        self.assertIsNone(report["estimated_cost_usd"])
        self.assertTrue(any(e["summarized_turns"] for case in report["cases"] for e in case["context"]))
        self.assertFalse(runtime._tasks)

    async def test_original_failure_patterns_are_scored_and_conversation_continues(self):
        runtime = self.make_runtime(incorrect=True, state_path=self.root / "mistakes.db")
        with redirect_stdout(io.StringIO()):
            report = await evaluate_conversation(runtime, self.conversation)
        self.assertEqual(report["score"], 12)
        self.assertEqual(report["answer_score"], 12)
        self.assertEqual(report["scope_score"], 13)
        self.assertEqual([case["id"] for case in report["cases"] if not case["passed"]], ["c10", "c11", "c15"])
        self.assertTrue(report["cases"][9]["scope_check"]["passed"])
        self.assertFalse(report["cases"][10]["scope_check"]["passed"])
        self.assertTrue(all(case["run"]["status"] == "succeeded" for case in report["cases"]))

    async def test_invalid_reference_stops_before_creating_session_or_calling_model(self):
        runtime = self.make_runtime(state_path=self.root / "bad_reference.db")
        self.conversation["turns"][0]["expected_answer"] = "999"
        with self.assertRaisesRegex(ValueError, "reference returned"):
            await evaluate_conversation(runtime, self.conversation)
        self.assertEqual(runtime.store.list_sessions(), [])

    async def test_unsuccessful_run_is_scored_and_later_questions_still_execute(self):
        runtime = self.make_runtime(fail_turn="c02", state_path=self.root / "failed_turn.db")
        with redirect_stdout(io.StringIO()):
            report = await evaluate_conversation(runtime, self.conversation)
        self.assertEqual((report["score"], report["total"]), (14, 15))
        self.assertEqual(report["cases"][1]["run"]["status"], "failed")
        self.assertIsNotNone(report["cases"][1]["scope_check"]["error"])
        self.assertTrue(report["cases"][-1]["passed"])

    async def test_compare_uses_separate_databases_sessions_and_identical_settings(self):
        path = self.root / "comparison.json"
        with patch("evals.run_conversation.Runtime", side_effect=self.make_runtime), redirect_stdout(io.StringIO()):
            report = await run_evaluation(self.conversation, path, ["off", "on"])
        off, on = report["variants"]["off"], report["variants"]["on"]
        self.assertEqual((off["score"], on["score"]), (15, 15))
        self.assertNotEqual(off["session_id"], on["session_id"])
        self.assertNotEqual(off["trace_database"], on["trace_database"])
        self.assertFalse(off["context_settings"]["enabled"])
        self.assertTrue(on["context_settings"]["enabled"])
        self.assertEqual({k:v for k,v in off["context_settings"].items() if k != "enabled"},
                         {k:v for k,v in on["context_settings"].items() if k != "enabled"})
        self.assertEqual(json.loads(path.read_text())["variants"]["on"]["score"], 15)
        self.assertTrue(Path(off["trace_database"]).exists())
        self.assertTrue(Path(on["trace_database"]).exists())


class MediumHardFixture(ConversationFixture):
    def setUp(self):
        super().setUp()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript("""
                ALTER TABLE orders ADD COLUMN order_delivered_customer_date TEXT;
                ALTER TABLE orders ADD COLUMN order_estimated_delivery_date TEXT;
                UPDATE orders SET order_delivered_customer_date='2017-06-04',
                                  order_estimated_delivery_date='2017-06-05';
                UPDATE orders SET order_delivered_customer_date='2018-06-10',
                                  order_estimated_delivery_date='2018-06-05' WHERE order_id='c';
                UPDATE orders SET order_delivered_customer_date='2018-06-02',
                                  order_estimated_delivery_date='2018-06-05' WHERE order_id='d';
                INSERT INTO customers VALUES
                  ('c7','p1','RJ'),('c8','p8','RJ'),('c9','p9','SP'),('c10','p10','RJ');
                INSERT INTO orders VALUES
                  ('g','c1','delivered','2017-11-01','2017-11-04','2017-11-05'),
                  ('h','c4','delivered','2018-11-01','2018-11-04','2018-11-05'),
                  ('i','c7','delivered','2017-01-01','2017-01-04','2017-01-05'),
                  ('j','c8','delivered','2017-02-01','2017-02-04','2017-02-05'),
                  ('k','c9','delivered','2018-05-01',NULL,'2018-05-05'),
                  ('l','c10','delivered','2018-05-01','2018-05-04',NULL);
                INSERT INTO order_items VALUES
                  ('g',250,25),('g',250,25),('h',300,30),('h',300,30),
                  ('i',50,5),('j',150,15),('k',100,10),('l',200,20);
                CREATE TABLE order_payments(order_id TEXT, payment_value REAL);
                INSERT INTO order_payments VALUES
                  ('a',60),('a',50),('b',100),('b',125),('c',330),('d',440),
                  ('e',1098),('g',560),('h',660),('i',55),('j',165),('k',110),('l',220);
            """)
            conn.commit()
        self.conversation = deepcopy(load_conversation())
        # Hand-calculated answers on this small dataset, independent of gold SQL.
        values = ["200", "200", "9.09", "225", "5", "300", "50", "500", "50", "300",
                  "125", "1000", "100", "50", "1100", "54.55", "75", "2600", "100", "100"]
        for case, value in zip(self.conversation["turns"], values):
            case["expected_answer"] = value


class MediumHardScopeTests(MediumHardFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.runtime = self.make_runtime(state_path=self.root / "medium_hard_scope.db")
        self.conn = self.runtime.source.connect()
        self.addCleanup(self.runtime.source.close, self.conn)

    def test_default_has_twenty_medium_hard_turns_and_verified_references(self):
        cases = self.conversation["turns"]
        self.assertEqual([case["id"] for case in cases], [f"c{i:02d}" for i in range(1, 21)])
        self.assertEqual(sum(c["difficulty"] == "medium" for c in cases), 8)
        self.assertEqual(sum(c["difficulty"] == "hard" for c in cases), 12)
        check_references(self.runtime.source, self.conn, cases, 1)

    def test_month_filter_removal_and_delivery_eligibility_are_audited(self):
        cases = self.conversation["turns"]
        # Full-year 2018 SP includes November; first-half scope must exclude it.
        result = check_scope(self.runtime.source, self.conn, cases[14]["gold_sql"],
                             {**cases[14]["expected_scope"], "month_start": 1, "month_end": 6}, 1)
        self.assertEqual(result["unexpected_orders"], 1)
        # The revenue cohort includes two orders with incomplete delivery dates.
        result = check_scope(self.runtime.source, self.conn, cases[11]["gold_sql"],
                             cases[13]["expected_scope"], 1)
        self.assertEqual(result["unexpected_orders"], 2)
        # Eligibility for the late-delivery metric must not leak into restored freight.
        result = check_scope(self.runtime.source, self.conn, cases[13]["gold_sql"],
                             cases[18]["expected_scope"], 1)
        self.assertEqual(result["missing_orders"], 2)

    def test_historical_scopes_restore_exact_year_month_and_state(self):
        cases = self.conversation["turns"]
        self.assertEqual(cases[9]["expected_scope"], cases[6]["expected_scope"])
        self.assertEqual(cases[18]["expected_scope"], cases[12]["expected_scope"])
        self.assertEqual(cases[19]["expected_scope"], cases[6]["expected_scope"])
        self.assertIsNone(cases[17]["expected_scope"]["year"])
        self.assertIsNone(cases[17]["expected_scope"]["customer_state"])


class MediumHardConversationTests(MediumHardFixture, unittest.IsolatedAsyncioTestCase):
    async def test_twenty_turns_share_one_session_and_compact_history(self):
        runtime = self.make_runtime(state_path=self.root / "twenty_turns.db")
        with redirect_stdout(io.StringIO()):
            report = await evaluate_conversation(runtime, self.conversation)
        self.assertEqual((report["score"], report["answer_score"], report["scope_score"]), (20, 20, 20))
        self.assertEqual(report["usage"]["requests"], 40)
        self.assertEqual(len(runtime.store.list_sessions()), 1)
        self.assertEqual({case["run"]["session_id"] for case in report["cases"]}, {report["session_id"]})
        history = ModelMessagesTypeAdapter.validate_json(runtime.store.history(report["session_id"]))
        questions = [p.content for m in history for p in m.parts if isinstance(p, UserPromptPart)]
        self.assertEqual(questions, [case["question"].strip() for case in self.conversation["turns"]])
        self.assertTrue(any(e["summarized_turns"] for case in report["cases"] for e in case["context"]))


if __name__ == "__main__":
    unittest.main()
