"""Exercise ingestion, routing, checkpoints, and submission without a GPU."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import fitz

from llm_workflows.notice_pipeline import inputs, worker
from llm_workflows.notice_pipeline.engines import Generation
from llm_workflows.notice_pipeline.evidence import apply_table_fallback, notice_schema, validation_issues
from llm_workflows.notice_pipeline.storage import Deadline, file_hash, read_json, write_csv, write_json


def valid_notice():
    def value(property_schema):
        type_ = property_schema["type"]
        if type_ == "object":
            return {name: value(spec) for name, spec in property_schema["properties"].items()}
        if type_ == "array":
            return []
        if "null" in type_:
            return None
        return property_schema["enum"][0]

    return value(notice_schema())


class NoticePipelineTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = "vermont"
        self.state_root = self.root / self.state
        self.run = self.root / "run"
        self.meta = self.state_root / "metadata" / "scrape_batch"
        self.config = {
            "data_root": str(self.root), "allow_partial": False, "smoke_test": False,
            "models": ["gemma", "qwen"], "run_id": "testing",
        }

    def create_pdf(self, leaf, scan=False):
        path = self.state_root / "raw_pdfs" / leaf
        path.parent.mkdir(parents=True, exist_ok=True)
        with fitz.open() as doc:
            for _ in range(2 if scan else 1):
                page = doc.new_page()
                if not scan:
                    lines = "\n".join(["Text of a public data breach notice for testing."] * 20)
                    page.insert_text((40, 40), lines)
            doc.save(path)
        return path

    def make_document(self, record_id, document_id, kind, path):
        return {
            "record_id": record_id, "document_id": document_id, "document_type": kind,
            "download_status": "downloaded" if kind == "pdf" else "text",
            "document_role": "initial", "document_url": f"https://example.org/{document_id}",
            "local_path": path.relative_to(self.state_root).as_posix(), "sha256": file_hash(path),
        }

    def publish(self, records, documents, *, complete=True):
        row_data = [{
            "record_id": record, "state": "VT", "organization_name": f"Organization {record}",
            "reported_date": "11/20/2026", "state_residents": "0",
            "listing_url": "https://example.org/notices", "provenance": "public_listing",
        } for record in records]
        write_csv(self.meta / "breach_records.csv", tuple(row_data[0]), row_data)
        write_csv(self.meta / "document_manifest.csv", tuple(documents[0]), documents)
        summary = {"state": self.state, "smoke_test": False, "records": len(records), "completed": complete}
        write_json(self.meta / "summary.json", summary)
        if complete:
            write_json(self.meta / "_SCRAPE_COMPLETE", summary)

    def test_partial_gate_and_validated_frozen_pairs(self):
        path = self.create_pdf("native.pdf")
        documents = [self.make_document(record, "same", "pdf", path) for record in ("a", "b", "c")]
        documents[-1]["sha256"] = "stale"
        self.publish(("a", "b", "c"), documents, complete=False)
        with self.assertRaisesRegex(ValueError, "scrape incomplete"):
            inputs.snapshot(self.root, self.state, self.run, False)
        frozen = inputs.snapshot(self.root, self.state, self.run, True)
        self.assertTrue(frozen["partial"])
        self.assertEqual(len(frozen["items"]), 2)
        self.assertEqual(len({item["item_id"] for item in frozen["items"]}), 2)
        self.assertEqual(len(frozen["excluded"]), 1)
        self.publish(("a",), documents[:1])
        self.assertEqual(inputs.snapshot(self.root, self.state, self.run, True), frozen)

    def test_native_and_full_text_extract_without_loading_ocr(self):
        path = self.create_pdf("native.pdf")
        text = self.state_root / "raw_text" / "notice.txt"
        text.parent.mkdir()
        text.write_text("Short but complete notice.", encoding="utf-8")
        self.publish(("a", "b", "c", "d"), [
            self.make_document("a", "native", "pdf", path),
            self.make_document("b", "native", "pdf", path),
            self.make_document("c", "text", "text", text),
            self.make_document("d", "meta", "table_metadata", text),
        ])
        with redirect_stdout(StringIO()):
            self.assertTrue(inputs.prepare(self.config, self.state, self.run, Deadline(), False))
        prepared = read_json(self.run / "prepared.json")
        self.assertEqual({row["route"] for row in prepared["items"]}, {"native_pymupdf", "full_text"})
        self.assertEqual(len(list((self.run / "parsed").glob("*.md"))), 1)
        notice = valid_notice()
        notice["dates"]["notice_date"] = "2026-11-01"
        reply = Generation(json.dumps(notice), "stop")
        engine = Mock()
        engine.generate.side_effect = lambda requests, _: [reply for request in requests]
        with patch.object(worker, "load_engine", return_value=engine) as load, redirect_stdout(StringIO()):
            self.assertEqual(worker.ocr(prepared, self.run, "qwen", Deadline(), False), 0)
            load.assert_not_called()
            self.assertEqual(worker.extract(prepared, self.run, "qwen", Deadline(), False), 0)
            load.assert_called_once_with("qwen", "extract")
            self.assertEqual(worker.extract(prepared, self.run, "qwen", Deadline(), False), 0)
            load.assert_called_once()
        with patch.object(worker, "load_engine", return_value=engine), redirect_stdout(StringIO()):
            self.assertEqual(worker.extract(prepared, self.run, "gemma", Deadline(), False), 0)
            self.assertEqual(worker.report(self.config, self.state, self.run), 0)
        reports = read_json(self.run / "summary.json")
        self.assertTrue(reports["complete"])
        self.assertEqual(reports["table_only_records"], 1)
        for model in self.config["models"]:
            output = [read_json(path) for path in (self.run / f"{model}_json").glob("*.json")]
            self.assertEqual(len(output), 3)
            for result in output:
                self.assertEqual(result["document_extracted"]["dates"]["notice_date"], "2026-11-01")
                self.assertIsNone(result["document_extracted"]["dates"]["reported_date"])
                self.assertEqual(result["extracted"]["affected_individuals"]["state_residents"], 0)
                self.assertEqual(result["table_fallback"]["dates.reported_date"]["raw_value"], "11/20/2026")
                self.assertEqual(validation_issues(result["extracted"], notice_schema(), "Vermont"), [])

    def test_ocr_resumes_after_a_page_and_models_keep_separate_work(self):
        scan = self.create_pdf("scanned.pdf", scan=True)
        self.publish(("a",), [self.make_document("a", "scan", "pdf", scan)])
        with redirect_stdout(StringIO()):
            inputs.prepare(self.config, self.state, self.run, Deadline(), False)
        prepared = read_json(self.run / "prepared.json")
        item, = prepared["items"]
        self.assertEqual(item["route"], "ocr")
        deadline = Mock()
        deadline.ready.side_effect = [True, True, True, True, False]
        qwen = Mock()
        qwen.generate.return_value = [Generation("Qwen page one", "stop")]
        gemma = Mock()
        gemma.generate.return_value = [Generation("Gemma transcript", "stop")]
        with patch.object(worker, "load_engine", return_value=qwen), redirect_stdout(StringIO()):
            self.assertEqual(worker.ocr(prepared, self.run, "qwen", deadline, False), worker.TEMPORARY_EXIT)
            self.assertEqual(worker.ocr_state(self.run, "qwen", item)[2], 1)
            qwen.generate.return_value = [Generation("Qwen page two", "stop")]
            self.assertEqual(worker.ocr(prepared, self.run, "qwen", Deadline(), False), 0)
        with patch.object(worker, "load_engine", return_value=gemma), redirect_stdout(StringIO()):
            self.assertEqual(worker.ocr(prepared, self.run, "gemma", Deadline(), False), 0)
        self.assertEqual(qwen.generate.call_count, 2)
        self.assertEqual(gemma.generate.call_count, 2)
        qwen_text, _, missing, _ = worker.ocr_state(self.run, "qwen", item)
        self.assertEqual(missing, 0)
        self.assertLess(qwen_text.index("Qwen page one"), qwen_text.index("Qwen page two"))
        self.assertNotIn("Qwen", worker.ocr_state(self.run, "gemma", item)[0])

    def test_truncated_json_is_reviewed_and_retry_reopens_item(self):
        path = self.create_pdf("native.pdf")
        self.publish(("a",), [self.make_document("a", "native", "pdf", path)])
        self.config["models"] = ["qwen"]
        engine = Mock()
        engine.generate.return_value = [Generation(json.dumps(valid_notice()), "length")]
        with patch.object(worker, "load_engine", return_value=engine), redirect_stdout(StringIO()):
            inputs.prepare(self.config, self.state, self.run, Deadline(), False)
            prepared = read_json(self.run / "prepared.json")
            worker.extract(prepared, self.run, "qwen", Deadline(), False)
            self.assertEqual(worker.report(self.config, self.state, self.run), 1)
            self.assertEqual(read_json(self.run / "summary.json")["models"]["qwen"]["truncated_outputs"], 1)
            self.assertEqual(list((self.run / "qwen_json").glob("*.json")), [])
            worker.extract(prepared, self.run, "qwen", Deadline(), False)
            self.assertEqual(engine.generate.call_count, 1)
            engine.generate.return_value = [Generation(json.dumps(valid_notice()), "stop")]
            worker.extract(prepared, self.run, "qwen", Deadline(), True)
            self.assertEqual(worker.report(self.config, self.state, self.run), 0)
        self.assertEqual(engine.generate.call_count, 2)

    def test_conflict_preserves_document_and_fallback_preserves_precision(self):
        document = valid_notice()
        document["dates"]["notice_date"] = "2026-01-02"
        document["affected_individuals"].update(state="Vermont", state_residents=10)
        record = {"state_residents": "15", "reported_date": "2026", "breach_end_date": "2/30/2026",
                  "listing_url": "https://example.org"}
        final, fallback, conflicts = apply_table_fallback(document, record, "Vermont")
        self.assertEqual(final["dates"]["notice_date"], "2026-01-02")
        self.assertEqual(final["dates"]["reported_date"], "2026")
        self.assertIsNone(final["dates"]["breach_end_date"])
        self.assertEqual(final["affected_individuals"]["state_residents"], 10)
        self.assertEqual(conflicts["affected_individuals.state_residents"]["value"], 15)
        self.assertIn("dates.reported_date", fallback)
        self.assertTrue(validation_issues({"invalid": []}, notice_schema(), "Vermont"))
        self.assertEqual(validation_issues(final, notice_schema(), "Vermont"), [])


class SubmissionTest(unittest.TestCase):
    def test_two_passes_per_model_and_report_after_every_job(self):
        with patch.object(sys, "path", [str(Path("llm_workflows").resolve()), *sys.path]):
            from llm_workflows import submit_notice_pipeline as launcher

        with TemporaryDirectory() as temp, redirect_stdout(StringIO()), patch.object(
            launcher, "run_command", side_effect=[f"{job};cluster\n" for job in range(10, 16)],
        ) as sbatch:
            manifest = Path(temp) / "run.json"
            config = {"states": ["vermont"], "models": ["gemma", "qwen"], "smoke_test": False}
            launcher.submit(config, manifest, 48, 2, False, False)
            commands = [call.args[0] for call in sbatch.call_args_list]
            self.assertIn("--dependency=singleton,afterok:10", commands[1])
            self.assertIn("--dependency=singleton,afterok:10,afterany:11", commands[2])
            self.assertIn("--dependency=singleton,afterok:10,afterany:13", commands[4])
            self.assertIn("--dependency=afterany:10:11:12:13:14", commands[5])
            self.assertEqual(len(manifest.with_name("jobs.jsonl").read_text().splitlines()), 6)


if __name__ == "__main__":
    unittest.main()
