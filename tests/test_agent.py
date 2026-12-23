"""Run the real request parser and job queue against in-memory responses."""

import json
import queue
import tempfile
import threading
import unittest
from io import BytesIO
from unittest.mock import patch

import requests

import engine
import server
import worker


class InlineWorker(worker.Worker):
    """Leave jobs queued until the test executes them, without a vector worker."""

    def __init__(self, db):
        self.db = db
        self.q = queue.Queue()
        self.stop = threading.Event()
        self.vec_error = ""


def response(body, status=200):
    reply = requests.Response()
    reply.status_code = status
    reply.raw = BytesIO(body.encode("utf-8"))
    return reply


def tool_call(call_id, name, **kwargs):
    command = {"name": name, "arguments": json.dumps(kwargs)}
    call = {"id": call_id, "type": "function", "function": command}
    message = {"role": "assistant", "content": None, "tool_calls": [call]}
    return response(json.dumps({"choices": [{"message": message, "finish_reason": "tool_calls"}]}))


def completion(data, stream=False):
    content = json.dumps(data, ensure_ascii=False)
    if not stream:
        return response(
            json.dumps({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})
        )
    parts = []
    for offset in range(0, len(content), 12):
        parts.append({"delta": {"content": content[offset : offset + 12]}})
    parts.append({"delta": {}, "finish_reason": "stop"})
    events = "".join("data: " + json.dumps({"choices": [part]}) + "\n\n" for part in parts)
    return response(events + "data: [DONE]\n\n")


class AgentTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("server.Worker", InlineWorker))
        self.enterContext(patch("sources.PATENT_ROUTE", "direct"))
        self.enterContext(patch("storage.Library.key", return_value="offline-fixture"))
        for target in (
            "socket.socket.connect",
            "requests.Session.send",
            "discovery.find",
            "discovery.web",
            "sources.fetch",
        ):
            blocked = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(blocked.assert_not_called)
        self.post = self.enterContext(
            patch("requests.Session.post", side_effect=AssertionError("unexpected"))
        )
        self.app = server.App(folder)
        self.db = self.app.db
        self.addCleanup(self.db.c.close)
        self.topic = self.app.api("new", {"mode": "chat"})

    def run_job(self, task_id, expected="done"):
        self.assertEqual(self.app.w.q.get_nowait(), task_id)
        sql = "SELECT * FROM tasks WHERE id=?"
        worker.Job(self.app.w, self.db.one(sql, task_id)).execute()
        task = self.db.one(sql, task_id)
        self.assertEqual(task["state"], expected, task["detail"])
        self.assertNotIn("offline-fixture", str(task))
        return task

    def send(self, prompt, *replies, scope="auto", online=False):
        self.post.side_effect = replies
        request = dict(id=self.topic, auto=True, ai=True, scope=scope, online=online, prompt=prompt)
        task = self.run_job(self.app.api("send", request))
        self.assertEqual(self.post.call_count, len(replies))
        return self.db.topic(self.topic)["messages"][-1], task

    def test_ambiguous_source_clarified_before_paid_work(self):
        request = dict(id=self.topic, auto=True, prompt="搜索书签专利", ai=True, online=True)
        self.assertTrue(self.app.api("send", request)["clarify"])
        self.assertTrue(self.app.w.q.empty())
        self.assertEqual(self.db.topic(self.topic)["messages"], [])
        self.post.assert_not_called()

    def test_local_search_returns_ids_without_raw_claims_to_planner(self):
        doc_id, _ = self.db.ingest(dict(number="CN100001A", title="书签", claims="1. 内页带圆孔。"))
        answer, _ = self.send(
            "检索书签专利",
            tool_call("local", "patent_database_search", query="书签"),
            tool_call("finish", "route", intent="search", queries=["书签"]),
            scope="local",
        )
        feedback = self.post.call_args.kwargs["json"]["messages"][-1]
        self.assertEqual(feedback["tool_call_id"], "local")
        self.assertEqual(json.loads(feedback["content"])["items"][0]["id"], doc_id)
        self.assertNotIn("内页带圆孔", feedback["content"])
        self.assertEqual(answer["refs"], [doc_id])

    def test_planner_cannot_override_user_local_scope(self):
        doc_id, _ = self.db.ingest(dict(number="CN100001A", title="书签"))
        answer, task = self.send(
            "不要联网，检索 CN100001A 专利",
            tool_call("remote", "patent_search", query="书签"),
            tool_call("finish", "route", intent="web", queries=["其他"]),
            scope="both",
            online=True,
        )
        feedback = self.post.call_args.kwargs["json"]["messages"][-1]
        self.assertIn("error", json.loads(feedback["content"]))
        self.assertFalse(json.loads(task["args"])["online"])
        self.assertEqual(answer["refs"], [doc_id])

    def test_attachment_analysis_streams_citation_then_runs_audit(self):
        doc_id, _ = self.db.ingest(dict(number="CN100001A", title="书签", claims="1. 书签带有圆孔。"))
        self.app.api("attach", {"id": self.topic, "ids": [doc_id]})
        section = {"text": "书签上有一个圆孔。", "refs": [{"source": "P1", "quote": "书签带有圆孔"}]}
        answer, task = self.send(
            "分析这份专利的技术特征",
            completion({"sections": [section]}, stream=True),
            completion({"pass": True}),
        )
        self.assertIn(f"patent:{doc_id}", answer["content"])
        self.assertIn("独立复核", task["events"])

    def test_import_keeps_original_on_provider_failure(self):
        claims = "1. 一种书签，边缘为圆角。\r\n"
        raw = ("标题：书签\r\n权利要求书\r\n" + claims + "说明书\r\n其他").encode()
        self.post.side_effect = [response("{}", status=402)]
        task_id = self.app.upload("sample.txt", raw, self.topic, False, ai=True, model=engine.PRO)
        task = self.run_job(task_id, expected="partial")
        doc = self.db.doc(json.loads(task["results"])[0])
        self.assertFalse(doc.get("ai_import"))
        self.assertEqual(doc["claims"], claims)
        self.assertEqual((self.db.base / "originals" / doc["original"]).read_bytes(), raw)
