"""Local library round trips with fictitious records and temporary storage."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import load_workbook

import library_ops
import reports
import sources
import toolkit
from storage import Library


CLAIMS = "1. 一种书签，带有  圆孔。\r\n2. 如权利要求1所述的书签，带有丝带。\r\n"
RECORD = {"number": "CN100001A", "title": "示例书签", "claims": CLAIMS}


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline only")))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = Library(self.root)
        self.addCleanup(self.db.c.close)

    def test_claim_boundaries_and_references(self):
        text = "标题：示例书签\r\n权 利 要 求 书\r\n" + CLAIMS + "说 明 书\r\n其他信息"
        path = self.root / "example.txt"
        path.write_bytes(text.encode("utf-8-sig"))
        (doc,) = sources.parse_file(path)
        self.assertEqual(doc["claims"], CLAIMS)
        self.assertEqual(doc["claim_spans"][1]["references"], [1])
        self.assertEqual(doc["claims_sha256"], hashlib.sha256(CLAIMS.encode()).hexdigest())

    def test_same_record_reused_but_revised_claims_kept(self):
        first, _ = self.db.ingest(RECORD)
        again, _ = self.db.ingest(dict(RECORD, number="cn 100001 a"))
        revision, _ = self.db.ingest(dict(RECORD, claims=CLAIMS.replace("圆孔", "方孔")))
        self.assertEqual(first, again)
        self.assertNotEqual(first, revision)
        self.assertEqual(self.db.find("书签")["total"], 2)
        self.assertEqual([item["id"] for item in self.db.find("方孔")["items"]], [revision])
        self.assertEqual(self.db.doc(first)["claims"], CLAIMS)

    def test_verifier_requires_literal_quote_and_intact_source(self):
        doc_id, _ = self.db.ingest(RECORD)

        def verified(quote):
            args = {"doc_id": doc_id, "field": "claims", "quote": quote}
            return toolkit.execute("patent_evidence_verify", args, db=self.db)["verified"]

        self.assertTrue(verified("书签，带有丝带"))
        self.assertFalse(verified("书签,带有丝带"))
        self.assertFalse(verified("书签，带有夹子"))
        self.db.write("UPDATE docs SET claimhash=? WHERE id=?", "changed", doc_id)
        self.assertFalse(verified("书签，带有丝带"))

    def test_unlink_keeps_other_project_and_original(self):
        self.db.write("INSERT INTO projects(id,title) VALUES(2,?)", "第二项目")
        doc_id, _ = self.db.ingest(RECORD)
        self.db.ingest(RECORD, project=2)
        preview = library_ops.run(self.db, 1, "unlink", ids=[doc_id])
        self.assertEqual(self.db.find(project=1)["total"], 1)
        library_ops.run(self.db, 1, "unlink", ids=[doc_id], confirm=True, token=preview["token"])
        self.assertEqual(self.db.find(project=1)["total"], 0)
        self.assertEqual(self.db.find(project=2)["total"], 1)
        self.assertEqual(self.db.doc(doc_id)["claims"], CLAIMS)

    def test_changed_selection_needs_new_preview(self):
        self.db.ingest(RECORD)
        options = dict(all=True, query="书签", local=True)
        preview = library_ops.run(self.db, 1, "trash", **options)
        self.db.ingest(dict(RECORD, number="CN100002A"))
        with self.assertRaises(ValueError):
            library_ops.run(self.db, 1, "trash", **options, confirm=True, token=preview["token"])
        self.assertEqual(self.db.find()["total"], 2)

    def test_exports_keep_raw_claims_and_literal_text(self):
        docs = [dict(RECORD, assignee="=1+2", claims=CLAIMS + "附加文字" * 9000)]
        path = reports.export(self.root, "json", "示例报告", [], docs)
        self.assertEqual(json.loads(path.read_bytes())["docs"], docs)
        book = load_workbook(reports.export(self.root, "xlsx", "示例报告", [], docs))
        self.addCleanup(book.close)
        self.assertEqual(book["专利清单"]["C2"].data_type, "s")
        restored = "".join(c.value or "" for c in book["权利要求"]["D"][1:])
        self.assertEqual(restored, docs[0]["claims"])

    def test_tool_catalog_and_planner_permissions(self):
        for name in toolkit.NAMES:
            with self.subTest(name=name):
                self.assertEqual(toolkit.schema(name)["function"]["name"], name)
        self.assertEqual(toolkit.functions(False), [toolkit.schema("patent_database_search")])
        dispatch = Mock()
        with self.assertRaises(PermissionError):
            toolkit.execute("patent_search", {"query": "书签"}, call=dispatch)
        with self.assertRaises(PermissionError):
            toolkit.execute("patent_batch_import", {"uploads": ["1"]}, call=dispatch, online=True)
        dispatch.assert_not_called()
