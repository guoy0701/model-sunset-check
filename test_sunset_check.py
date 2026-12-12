"""python -m unittest test_sunset_check -v   （不联网、不调用任何接口）"""
import contextlib
import csv
import datetime as dt
import io
import json
import os
import re
import shutil
import tempfile
import unittest

import sunset_check as sc

HERE = os.path.dirname(os.path.abspath(__file__))
TODAY = dt.date(2026, 12, 3)


def run_cli(*argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = sc.main(list(argv))
    return code, buf.getvalue()


class DataFilesTest(unittest.TestCase):
    """自带的两张表本身要合格：每条都有来源和核对日期，日期能解析，名字不重复。"""

    def test_table_entries_well_formed(self):
        data = sc.load_json(sc.DEFAULT_TABLE)
        seen = set()
        for e in data["entries"]:
            for key in ("provider", "names", "status", "shutdown_date", "replacements", "source", "checked"):
                self.assertIn(key, e, e)
            self.assertIn(e["status"], sc.STATUS_LABEL)
            self.assertTrue(e["source"].startswith("https://"))
            sc.parse_date(e["shutdown_date"])
            sc.parse_date(e["checked"])
            if e.get("announced"):
                self.assertLessEqual(sc.parse_date(e["announced"]), sc.parse_date(e["shutdown_date"]))
            for n in e["names"]:
                self.assertNotIn(n.lower(), seen, "重复的型号名：" + n)
                seen.add(n.lower())

    def test_prices_well_formed(self):
        data = sc.load_json(sc.DEFAULT_PRICES)
        for name, plist in data["models"].items():
            for p in plist:
                self.assertGreater(p["input"], 0, name)
                self.assertGreater(p["output"], 0, name)
                self.assertTrue(p["source"].startswith("https://"), name)
                sc.parse_date(p["checked"])

    def test_key_facts(self):
        t = sc.Table.load()
        for n in ("gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-5-pro", "o3", "o3-pro"):
            e = t.lookup(n)
            self.assertEqual(e["shutdown_date"], "2026-12-11", n)
            self.assertEqual(e["status"], "shutdown")  # 2026-12-12 核实 OpenAI 直连已停
        self.assertEqual(t.lookup("gpt-5-mini")["replacements"][0]["model"], "gpt-6.1-terra")
        self.assertEqual(sc.azure_retire(t.lookup("gpt-5-mini"))["retire"], "2027-07-13")
        self.assertEqual(sc.azure_retire(t.lookup("gpt-5"))["retire"], "2027-02-09")
        self.assertEqual(sc.azure_retire(t.lookup("o3"))["retire"], "2026-11-19")
        self.assertEqual(sc.azure_retire(t.lookup("gpt-4o-2024-05-13"))["retire"], "2027-01-14")
        self.assertEqual(sc.azure_retire(t.lookup("gpt-4.1-nano"))["retire"], "2027-04-14")
        self.assertEqual(t.lookup("o1")["shutdown_date"], "2026-10-23")
        self.assertIsNone(sc.azure_retire(t.lookup("o1")))
        self.assertEqual(t.lookup("gpt-4o-2024-08-06")["shutdown_date"], "2027-01-14")
        self.assertEqual(t.lookup("gemini-2.5-pro")["status"], "rerouted")
        self.assertIsNone(t.lookup("gpt-5.1-chat-latest"))
        self.assertIsNone(t.lookup("gpt-6.2-sol"))


class ScanTest(unittest.TestCase):
    def setUp(self):
        self.t = sc.Table.load()

    def models(self, text):
        return [h["model"] for h in sc.scan_text(text, self.t)]

    def test_exact_boundaries(self):
        self.assertEqual(self.models('m = "gpt-5"'), ["gpt-5"])
        self.assertEqual(self.models('m = "gpt-5-mini"'), ["gpt-5-mini"])
        self.assertEqual(self.models('m = "gpt-5.1-chat-latest"'), [])
        self.assertEqual(self.models('m = "gpt-5.2"'), [])
        self.assertEqual(self.models('m = "gpt-50"'), [])
        self.assertEqual(self.models('m = "my-gpt-5"'), [])

    def test_sentence_end_and_prefixes(self):
        self.assertEqual(self.models("we still call gpt-5-nano."), ["gpt-5-nano"])
        self.assertEqual(self.models('model: "openai/gpt-5-mini"'), ["gpt-5-mini"])
        self.assertEqual(self.models('"ft:gpt-4o-mini-2024-07-18:acme::abc123"'), ["gpt-4o-mini-2024-07-18"])

    def test_openai_fine_tuning_api_1215(self):
        self.assertEqual(self.models("curl https://api.openai.com/v1/fine_tuning/jobs"), ["fine_tuning"])
        self.assertEqual(self.models("job = client.fine_tuning.jobs.create(training_file=f)"),
                         ["client.fine_tuning.jobs.create"])
        self.assertEqual(self.models("await openai.fineTuning.jobs.create({})"), ["openai.fineTuning.jobs.create"])
        e = self.t.lookup("fine_tuning")
        self.assertEqual(e["shutdown_date"], "2026-12-15")

    def test_unknown_dated_snapshot_falls_back_to_base(self):
        hits = sc.scan_text('m = "gpt-5-mini-2025-09-30"', self.t)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["entry"]["shutdown_date"], "2026-12-11")

    def test_short_names_need_value_position(self):
        self.assertEqual(self.models("# o3 推理更强"), [])
        self.assertEqual(self.models("price of o3 is high"), [])
        self.assertEqual(self.models('create(model="o3")'), ["o3"])
        self.assertEqual(self.models("MODEL=o3"), ["o3"])
        self.assertEqual(self.models("model: o3"), ["o3"])
        self.assertEqual(self.models('"o3-mini"'), ["o3-mini"])
        self.assertEqual(self.models('"o3-pro"'), ["o3-pro"])

    def test_case_insensitive(self):
        self.assertEqual(self.models('MODEL = "GPT-5-MINI"'), ["GPT-5-MINI"])

    def test_secrets_masked_in_context(self):
        h = sc.scan_text('call("gpt-5", key="sk-abcdefghijklmnop1234")', self.t)[0]
        self.assertNotIn("abcdefghijklmnop", h["context"])
        self.assertIn("sk-***", h["context"])

    def test_scan_directory(self):
        d = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(d, "src"))
            os.makedirs(os.path.join(d, "node_modules", "pkg"))
            with open(os.path.join(d, "src", "a.py"), "w", encoding="utf-8") as f:
                f.write('M = "gpt-5-mini"\n')
            with open(os.path.join(d, ".env"), "w", encoding="utf-8") as f:
                f.write("OPENAI_MODEL=o3\n")
            with open(os.path.join(d, "settings.ini"), "w", encoding="gbk") as f:
                f.write("[模型]\nname = gpt-4o-mini\n")
            with open(os.path.join(d, "node_modules", "pkg", "x.js"), "w") as f:
                f.write('"gpt-5"')
            with open(os.path.join(d, "NOTES.md"), "w", encoding="utf-8") as f:
                f.write("旧代码用过 gpt-5-nano\n")
            with open(os.path.join(d, "blob.bin.json"), "wb") as f:
                f.write(b"\x00\x01gpt-5")
            hits, n = sc.scan_paths([d], self.t)
            self.assertEqual(sorted(h["model"] for h in hits), ["gpt-4o-mini", "gpt-5-mini", "o3"])
            hits, _ = sc.scan_paths([d], self.t, include_docs=True)
            self.assertIn("gpt-5-nano", [h["model"] for h in hits])
            hits, _ = sc.scan_paths([d], self.t, exclude={"src"})
            self.assertNotIn("gpt-5-mini", [h["model"] for h in hits])
        finally:
            shutil.rmtree(d)

    def test_days_and_labels(self):
        e = self.t.lookup("gpt-5")
        self.assertEqual(sc.days_left(e, TODAY), 8)
        self.assertEqual(sc.describe_days(e, TODAY), "还剩 8 天")
        self.assertEqual(sc.describe_days(e, dt.date(2026, 12, 11)), "今天关停")
        self.assertEqual(sc.describe_days(e, dt.date(2026, 12, 13)), "已关停 2 天")
        self.assertEqual(sc.describe_days(self.t.lookup("gemini-2.5-pro"), TODAY), "已被转发 2 天")

    def test_cli_scan_formats_and_exit_code(self):
        demo = os.path.join(HERE, "examples", "demo_project")
        code, out = run_cli("--today", "2026-12-03", "scan", demo, "--format", "json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        names = {r["model"] for r in data["hits"]}
        self.assertEqual(names, {"gpt-5-mini", "gpt-5-mini-2025-08-07", "o3", "gpt-4o-mini", "gemini-2.5-pro"})
        self.assertNotIn("gpt-5", names)  # node_modules 被跳过
        self.assertEqual([r["days_left"] for r in data["hits"]], sorted(r["days_left"] for r in data["hits"]))
        code, out = run_cli("--today", "2026-12-03", "scan", demo, "--fail-within", "10")
        self.assertEqual(code, 1)
        self.assertIn("还剩 8 天", out)
        code, _ = run_cli("--today", "2026-11-01", "scan", demo, "--fail-within", "10", "--exclude", "config.yaml")
        self.assertEqual(code, 0)
        code, out = run_cli("--today", "2026-12-03", "scan", demo, "--format", "csv")
        rows = list(csv.DictReader(io.StringIO(out)))
        self.assertEqual(len(rows), 5)


class CostTest(unittest.TestCase):
    def setUp(self):
        self.t = sc.Table.load()
        self.p = sc.Prices.load()
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def write(self, text, name="u.csv"):
        path = os.path.join(self.d, name)
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            f.write(text)
        return path

    def test_bill_math(self):
        price = {"input": 1.0, "cached_input": 0.1, "output": 5.0}
        u = {"input": 1_000_000, "cached": 200_000, "output": 100_000, "calls": 1}
        self.assertAlmostEqual(sc.bill(u, price), 0.8 + 0.02 + 0.5)
        self.assertAlmostEqual(sc.bill(u, {"input": 1.0, "cached_input": None, "output": 5.0}), 1.5)
        self.assertIsNone(sc.bill(u, None))

    def test_estimate_against_official_prices(self):
        path = self.write("model,input_tokens,output_tokens\ngpt-5-mini,1000000,1000000\ngpt-5-mini,1000000,0\n")
        rows = sc.estimate(sc.read_usage(path), self.t, self.p, TODAY)
        r = rows[0]
        self.assertEqual(r["calls"], 2)
        self.assertEqual(r["target"], "gpt-6.1-terra")
        self.assertAlmostEqual(r["old_cost"], 2 * 0.25 + 2.0)
        self.assertAlmostEqual(r["new_cost"], 2 * 1.0 + 5.0)
        self.assertAlmostEqual(r["ratio"], 7.0 / 2.5)
        self.assertEqual(r["flags"], [])

    def test_pending_when_no_official_price(self):
        path = self.write("model,input_tokens,output_tokens\ngpt-5-pro,1000,1000\nsome-relay-model,10,10\ngemini-2.5-pro,1000000,0\n")
        rows = {r["model"]: r for r in sc.estimate(sc.read_usage(path), self.t, self.p, TODAY)}
        self.assertIsNone(rows["gpt-5-pro"]["new_cost"])  # pro 推理模式没有单列价格
        self.assertIn("新型号单价待核", rows["gpt-5-pro"]["flags"])
        self.assertIsNone(rows["some-relay-model"]["old_cost"])
        self.assertEqual(rows["some-relay-model"]["target"], "（不用换）")
        self.assertIsNone(rows["gemini-2.5-pro"]["old_cost"])
        self.assertAlmostEqual(rows["gemini-2.5-pro"]["new_cost"], 0.75)

    def test_price_valid_dates(self):
        path = self.write("model,input_tokens,output_tokens\ngemini-2.5-pro,1000000,1000000\n")
        u = sc.read_usage(path)
        dec = sc.estimate(u, self.t, self.p, dt.date(2026, 12, 31))[0]["new_cost"]
        jan = sc.estimate(u, self.t, self.p, dt.date(2027, 1, 1))[0]["new_cost"]
        self.assertAlmostEqual(dec, 0.75 + 3.75)
        self.assertAlmostEqual(jan, 1.5 + 7.5)

    def test_map_and_output_factor_and_snapshot_price(self):
        path = self.write("模型,prompt_tokens,completion_tokens,cached_tokens\ngpt-5-mini-2025-08-07,\"1,000,000\",1000000,0\n")
        rows = sc.estimate(sc.read_usage(path), self.t, self.p, TODAY,
                           mapping={"GPT-5-MINI-2025-08-07": "gpt-6-luna"}, output_factor=1.5)
        r = rows[0]
        self.assertEqual(r["target"], "gpt-6-luna")
        self.assertEqual(r["target_how"], "手动指定")
        self.assertAlmostEqual(r["old_cost"], 0.25 + 2.0)  # 带日期快照退回 gpt-5-mini 的价
        self.assertAlmostEqual(r["new_cost"], 0.1 + 1.5 * 0.5)

    def test_missing_column(self):
        path = self.write("model,tokens\ngpt-5,1\n")
        with self.assertRaises(ValueError):
            sc.read_usage(path)

    def test_cli_cost(self):
        code, out = run_cli("--today", "2026-12-03", "cost", os.path.join(HERE, "examples", "usage.csv"))
        self.assertEqual(code, 0)
        self.assertIn("gpt-6.1-terra", out)
        self.assertIn("待核", out)
        code, out = run_cli("--today", "2026-12-03", "cost", os.path.join(HERE, "examples", "usage.csv"), "--format", "json")
        self.assertEqual(json.loads(out)["price_date"], "2026-12-03")
        code, out = run_cli("cost", os.path.join(HERE, "examples", "usage.csv"), "--format", "csv",
                            "--map", "o3=gpt-6.1-terra")
        rows = {r["model"]: r for r in csv.DictReader(io.StringIO(out))}
        self.assertEqual(rows["o3"]["target"], "gpt-6.1-terra")


class RegressTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_jsonl_samples_to_tasks(self):
        out = os.path.join(self.d, "out")
        code, text = run_cli("--today", "2026-12-03", "regress", os.path.join(HERE, "examples", "samples.jsonl"),
                             "--old", "gpt-5-mini", "--new", "gpt-6.1-terra", "--out", out)
        self.assertEqual(code, 0)
        self.assertIn("未调用任何接口", text)
        with open(os.path.join(out, "tasks.jsonl"), encoding="utf-8") as f:
            tasks = [json.loads(line) for line in f]
        self.assertEqual(len(tasks), 6)
        self.assertEqual({t["model"] for t in tasks}, {"gpt-5-mini", "gpt-6.1-terra"})
        self.assertEqual(len({t["task_id"] for t in tasks}), 6)
        with open(os.path.join(out, "results_template.csv"), encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([r["sample_id"] for r in rows], ["a1", "a2", "a3"])
        self.assertEqual(rows[0]["expected"], "中性")
        with open(os.path.join(out, "CHECKLIST.md"), encoding="utf-8") as f:
            md = f.read()
        self.assertIn("还剩 8 天", md)
        self.assertIn("不调用任何接口", md)

    def test_csv_and_txt_and_messages(self):
        p = os.path.join(self.d, "s.csv")
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write("id,prompt,expected\nx,你好,hi\ny,,\nz,再见,\n")
        self.assertEqual([s["id"] for s in sc.read_samples(p)], ["x", "z"])
        p = os.path.join(self.d, "s.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("第一条\n\n第二条\n")
        self.assertEqual([s["input"] for s in sc.read_samples(p)], ["第一条", "第二条"])
        p = os.path.join(self.d, "m.jsonl")
        with open(p, "w", encoding="utf-8") as f:
            f.write(json.dumps({"messages": [{"role": "user", "content": "hi"}]}) + "\n")
        s = sc.read_samples(p)
        self.assertEqual(s[0]["input"][0]["content"], "hi")
        res = sc.build_regress(s, "o3", "gpt-6.2-sol", os.path.join(self.d, "o"))
        self.assertEqual(res["samples"], 1)

    def test_duplicate_ids_rejected(self):
        p = os.path.join(self.d, "d.jsonl")
        with open(p, "w", encoding="utf-8") as f:
            f.write('{"id": 1, "input": "a"}\n{"id": 1, "input": "b"}\n')
        with self.assertRaises(ValueError):
            sc.read_samples(p)

    def test_summary(self):
        p = os.path.join(self.d, "r.csv")
        with open(p, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=sc.TEMPLATE_COLS)
            w.writeheader()
            for v in ["一样", "一样", "新的更差", "新的不能用", "", "差不多"]:
                w.writerow({"sample_id": v or "x", "verdict": v})
        s = sc.summarize_results(p)
        self.assertEqual(s["total"], 6)
        self.assertEqual(s["filled"], 5)
        self.assertEqual(s["counts"]["其他写法"], 1)
        self.assertAlmostEqual(s["bad_rate"], 2 / 5)
        code, out = run_cli("regress-summary", p)
        self.assertIn("建议先别切", out)


class ChannelTest(unittest.TestCase):
    def setUp(self):
        self.t = sc.Table.load()

    def test_azure_code_gets_azure_date(self):
        code = 'client = AzureOpenAI(azure_endpoint="https://x.openai.azure.com")\nr = client.chat.completions.create(model="gpt-5-mini")\n'
        hits = sc.scan_text(code, self.t)
        self.assertEqual([h["model"] for h in hits], ["gpt-5-mini"])
        self.assertTrue(any("Azure 退役日 2027-07-13" in n for n in hits[0]["channel_notes"]))
        row = sc.hit_row(hits[0], sc.parse_date("2026-12-12"))
        self.assertIn("2027-07-13", sc.render_scan([row], 1, "text"))

    def test_plain_openai_code_has_no_channel_note(self):
        hits = sc.scan_text('client = OpenAI()\nm = "gpt-5-mini"\n', self.t)
        self.assertEqual(hits[0]["channel_notes"], [])
        row = sc.hit_row(hits[0], sc.parse_date("2026-12-12"))
        self.assertNotIn("Azure 退役日", sc.render_scan([row], 1, "text"))

    def test_openrouter_note(self):
        hits = sc.scan_text('base_url = "https://openrouter.ai/api/v1"\nm = "openai/gpt-5-nano"\n', self.t)
        self.assertEqual([h["model"] for h in hits], ["gpt-5-nano"])
        self.assertTrue(any("OpenRouter" in n for n in hits[0]["channel_notes"]))
        self.assertFalse(any("Azure 退役日" in n for n in hits[0]["channel_notes"]))

    def test_list_shows_azure(self):
        out = sc.render_list(self.t, sc.parse_date("2026-12-12"), 400)
        self.assertIn("Azure 退役日 2027-02-09", out)


class ListTest(unittest.TestCase):
    def test_list_within(self):
        code, out = run_cli("--today", "2026-12-03", "list", "--within", "10", "--format", "json")
        rows = json.loads(out)
        self.assertTrue(rows)
        self.assertTrue(all(abs(r["days_left"]) <= 10 for r in rows))
        self.assertIn("gpt-5", [n for r in rows for n in r["names"]])
        code, out = run_cli("list")
        self.assertEqual(code, 0)
        self.assertTrue(re.search(r"2026-12-11", out))


class DomesticVendorTest(unittest.TestCase):
    """12-05 补：阿里云百炼、腾讯云开发、火山方舟（数据取自官方页，见 sunset_table.json 的 source）。"""

    def setUp(self):
        self.t = sc.Table.load()

    def test_bailian_aliases_and_embeddings(self):
        for n in ("qwen-plus", "qwen-max", "qwen-flash", "qwen-long", "text-embedding-v1", "text-embedding-v2", "qwen-plus-latest"):
            e = self.t.lookup(n)
            self.assertIsNotNone(e, n)
            self.assertEqual(e["shutdown_date"], "2027-03-01", n)
        self.assertEqual(self.t.lookup("qwen3.5-plus")["shutdown_date"], "2027-01-19")

    def test_bailian_unlisted_snapshot_not_flagged(self):
        self.assertIsNone(self.t.lookup("qwen-plus-2026-09-01"))   # 没列进名单的快照不报
        self.assertIsNotNone(self.t.lookup("qwen-plus-2025-07-14"))
        self.assertIsNone(self.t.lookup("text-embedding-v3"))
        self.assertIsNone(self.t.lookup("text-embedding-v4"))

    def test_us_only_note(self):
        e = self.t.lookup("qwen3.6-flash")
        self.assertIn("美东", e["note"])

    def test_cloudbase_and_ark(self):
        self.assertEqual(self.t.lookup("hy3")["status"], "rerouted")
        self.assertEqual(self.t.lookup("hy-role")["shutdown_date"], "2026-12-30")
        e = self.t.lookup("doubao-seed-2-0-pro-260215")
        self.assertEqual(e["replacements"][0]["model"], "doubao-seed-2-1-lite-260915")

    def test_scan_python_snippet(self):
        code = "\n".join(['llm = ChatTongyi(model="qwen-plus")',
                          'emb = DashScopeEmbeddings(model="text-embedding-v2")',
                          'x = "hy3"',
                          '# hy3 is short'])
        hits = sc.scan_text(code, self.t, "app.py")
        self.assertEqual(sorted(h["model"] for h in hits), ["hy3", "qwen-plus", "text-embedding-v2"])


if __name__ == "__main__":
    unittest.main()
