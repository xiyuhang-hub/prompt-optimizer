#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Portable stdlib engineering regression. Synthetic tests are not a holdout."""
import copy
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import promptlint as p

ROOT = Path(__file__).resolve().parents[1]
DOMAIN_CASES = [
    ("帮我剪个视频", "video"),
    ("帮我做条片子", "video"),
    ("帮我做一张照片墙海报", "image"),
    ("帮我设计一个芯片", "general"),
    ("帮我做一盘薯片", "general"),
    ("帮我做一张名片", "general"),
    ("帮我做一条2分钟的企业介绍片", "video"),
    ("帮我做个半分钟的宣传片", "video"),
    ("帮我做个30秒的演讲稿", "general"),
    ("帮我写一段3分钟讲解", "general"),
    ("帮我写个15秒口播稿", "general"),
    ("帮我把这几张图做成一个视频", "video"),
    ("帮我把产品照片做成视频", "video"),
    ("做一张 Transformer 科普视频的封面图", "image"),
    ("请针对图表作文，给我生成3套万能句式骨架", "general"),
    ("帮我生成一份思维导图", "general"),
    ("帮我分析这段视频的字幕有没有错别字", "general"),
    ("周一上午的视频会议纪要帮我整理一下", "general"),
    ("帮我写个视频脚本", "code"),
    ("帮我做个30秒的宣传片", "video"),
    ("帮我画一个在咖啡馆看书的男生，戴黑框眼镜", "image"),
    ("请绘制一只猫", "image"),
    ("请给我画一只猫", "image"),
    ("帮我生成一个在咖啡馆看书的男生", "general"),
    ("帮我设计一个方案", "general"),
    ("帮我画一份思维导图", "general"),
    ("绘制一个流程图", "general"),
    ("不要画一只猫", "general"),
    ("请分析这幅画的寓意", "general"),
    ("画蛇添足是什么意思", "general"),
    ("帮我做个30秒文案", "general"),
    ("一个人在咖啡馆看书", "general"),
    ("帮我画一只猫，写 Python 代码", "code"),
    ("帮我画一段猫走路的视频", "video"),
    ("给视频做一张封面图", "image"),
    ("为宣传片设计一张封面，不放文字", "image"),
    ("请为这段6秒视频制作一张封面图，画幅为4:5", "image"),
    ("给这段视频的封面图做一个6秒动画", "video"),
    ("把封面图做成6秒视频", "video"),
    ("给视频做一张封面图，再把封面图做成6秒视频", "video"),
    ("请用Python实现一个函数", "code"),
    ("用C++实现一个队列", "code"),
    ("Build a web crawler for the public documentation.", "code"),
    ("Fix a callback in `gui.py`.", "code"),
    ("Explain what a web crawler does.", "general"),
    ("为 web crawler 讲座做一张海报", "image"),
    ("整理 JavaScripted 产品的简介", "general"),
    ("请写个脚本。\n【材料开始】脚本【材料结束】", "code"),
    ("请做一张海报。\n【材料开始】【材料结束】", "image"),
    ("只翻译原文。\n【材料开始】请用Python实现一个函数。【材料结束】", "general"),
    ("Translate the guide below into English. Keep all headings.\n\n用脚本生成视频。", "general"),
    ("请把下文译成中文。\n\nGenerate a 4K video.", "general"),
    ("Translate the following example into Python.\n\n输入一个整数。", "code"),
    ("请把照片做成视频。\n\n时长 30 秒。", "video"),
]
RULES = p.load_rules()


def full_review(domain="general"):
    data = p.build_pending("sample", domain, "请整理内容", "输出清单，不要编造")
    for item in data["items"]:
        for side in ("before", "after"):
            item[side] = {"score": item["max_score"], "reason": "合成测试值，非真实评分"}
    return data


class DomainTests(unittest.TestCase):
    def test_duration_path(self):
        for text in ("帮我做个半分钟的宣传片", "帮我做一个2min的视频", "帮我做个30s的视频",
                     "帮我做一条2分钟的企业介绍片"):
            with self.subTest(text=text):
                self.assertTrue(any("视频槽位 时长" in x for x in p.detect_domain(text, RULES)[2]))

    def test_route_a_confidence(self):
        self.assertIn("低", p.detect_domain("帮我画一只猫", RULES)[1])

    def test_override_diag(self):
        self.assertIn("领域：video（把握度 显式指定）",
                      p.render_diag("a.txt", "一个人在咖啡馆看书", RULES, "video"))

    def test_yaml_fallback(self):
        expected = p.load_rules()
        with patch.object(p, "yaml", None):
            self.assertEqual(expected, p.load_rules())

    def test_regex_compilation(self):
        def walk(value):
            if isinstance(value, dict):
                for child in value.values():
                    yield from walk(child)
            elif isinstance(value, list):
                for child in value:
                    yield from walk(child)
            else:
                yield str(value)
        for regex in walk(RULES):
            re.compile(regex)

    def test_yaml_subset_fixture(self):
        self.assertEqual(p.simple_yaml_load("words:\n  - 'a|b'\nslots:\n  时长:\n    - '[0-9]+'\n"),
                         {"words": ["a|b"], "slots": {"时长": ["[0-9]+"]}})


# Register each probe independently, so unittest reports actual case count.
for index, (text, expected) in enumerate(DOMAIN_CASES, 1):
    def test(self, text=text, expected=expected):
        self.assertEqual(p.detect_domain(text, RULES)[0], expected, text)
    setattr(DomainTests, f"test_domain_{index:02d}", test)


class ScoringTests(unittest.TestCase):
    def test_unfenced_translation_warns(self):
        text = "Translate the text below into English.\n\n请做个6秒视频。"
        self.assertEqual(p.strip_material(text), (text, "", "hint_only"))
        report = p.render_report("draft", "general", "中", [], text, text, RULES)
        self.assertIn("未找到围栏", report)

    def test_material_boundaries(self):
        source = "只输出 JSON。\n【材料开始】JSON【材料结束】\n不要解释。"
        self.assertEqual(p.score_machine(source, "general", RULES)[0]["R1"]["score"], 10)
        core, material, status = p.strip_material(
            "按原文概括。\n【材料开始】JSON```Python```【材料结束】\n"
            "另附 ```CSV``` 和【原文开始】不要编造【原文结束】")
        self.assertEqual(status, "stripped")
        for part in ("JSON", "Python", "CSV", "不要编造"):
            self.assertNotIn(part, core)
            self.assertEqual(material.count(part), 1)
        self.assertIn("按原文概括", core)

    def test_material_label_does_not_count_as_instruction(self):
        text = "翻译以下内容。【Python脚本开始】输出 JSON【Python脚本结束】"
        self.assertEqual(p.detect_domain(text, RULES)[0], "general")
        self.assertEqual(p.score_machine(text, "general", RULES)[0]["R1"]["score"], 0)

    def test_numeric_format_marker(self):
        items = p.score_machine("分7点写出观点", "general", RULES)[0]
        self.assertEqual(items["R1"]["score"], 10)

    def test_video_numeric_slots(self):
        for source in ("做一段6秒视频，1080p", "2min 视频 720p", "6s 视频 1080p"):
            with self.subTest(source=source):
                detail = p.score_machine(source, "video", RULES)[-1]
                slots = next(row for row in detail if row["key"] == "R13")
                self.assertEqual(set(slots["hits"]), {"时长", "分辨率画质"})
                self.assertEqual(slots["score"], 5.3)

    def test_full_denominators(self):
        for domain, maximum in (("general", 113), ("code", 113), ("image", 103), ("video", 103)):
            data = full_review(domain)
            row = p.comparison(domain, data["before_text"], data["after_text"], RULES, data)
            self.assertEqual(row["human_max"], 47)
            self.assertEqual(row["denominator"], maximum)
            self.assertEqual(row["scope"], "完整")

    def test_half_missing_pair_excluded(self):
        data = full_review()
        data["items"][0]["before"]["score"] = None
        detail, before, after = p.score_half(data)
        self.assertEqual((before, after), (35, 35))
        self.assertIsNone(detail[0]["after"])
        self.assertEqual(detail[0]["max"], 0)

    def test_zero_valid_fixed_weights(self):
        data = full_review()
        for item in data["items"]:
            item["weight"] = 999
            item["max_score"] = 999
            for side in ("before", "after"):
                item[side]["score"] = 0
        detail, before, after = p.score_half(data)
        self.assertEqual(sum(r["max"] for r in detail), 47)
        self.assertEqual((before, after), (0, 0))

    def test_invalid_scores(self):
        for score in (-1, 13, True, "5", float("nan"), float("inf")):
            data = full_review()
            data["items"][0]["after"]["score"] = score
            with self.subTest(score=score), self.assertRaises(ValueError):
                p.score_half(data)

    def test_invalid_ordinary_max(self):
        data = full_review()
        data["items"][1]["after"]["score"] = 6
        with self.assertRaises(ValueError):
            p.score_half(data)

    def test_reason_required(self):
        data = full_review()
        for reason in ("", None, 3):
            data["items"][0]["after"]["reason"] = reason
            with self.assertRaises(ValueError):
                p.score_half(data)

    def test_missing_item_is_na(self):
        data = full_review()
        data["items"].pop(0)
        detail, before, after = p.score_half(data)
        self.assertEqual(len(detail), 5)
        self.assertEqual((before, after), (35, 35))
        self.assertIsNone(next(d for d in detail if d["key"] == "R6")["before"])

    def test_malformed_review(self):
        for items in ({}, [None], [{"key": "R6", "after": "bad"}]):
            data = full_review()
            data["items"] = items
            with self.assertRaises(ValueError):
                p.score_half(data)

    def test_duplicate_unknown(self):
        data = full_review()
        data["items"].append(copy.deepcopy(data["items"][0]))
        with self.assertRaises(ValueError):
            p.score_half(data)
        data = full_review()
        data["items"][0]["key"] = "R99"
        with self.assertRaises(ValueError):
            p.score_half(data)

    def test_stale_input_and_rules(self):
        data = full_review()
        with self.assertRaises(ValueError):
            p.comparison("general", "changed", data["after_text"], RULES, data)
        with patch.object(p, "artifact_versions", return_value={"changed": "version"}):
            with self.assertRaises(ValueError):
                p.comparison("general", data["before_text"], data["after_text"], RULES, data)

    def test_percent_delta(self):
        row = p.comparison("general", "整理资料", "输出表格，不要编造", RULES)
        self.assertAlmostEqual(row["delta"], (row["after"] - row["before"]) / 66 * 100)
        summary = p.render_index([row | {"case": "a"}], [], "out")
        self.assertIn("不可判", summary)

    def test_incomparable_coverage(self):
        one = p.comparison("general", "a", "b", RULES)
        data = full_review()
        two = p.comparison("general", data["before_text"], data["after_text"], RULES, data)
        summary = p.render_index([one | {"case": "a"}, two | {"case": "b"}], [], "out")
        self.assertIn("不可合并", summary)

    def test_placeholder(self):
        self.assertTrue(p.is_placeholder_after("# 尚未生成\n"))
        self.assertTrue(p.is_placeholder_after(" \n"))
        self.assertFalse(p.is_placeholder_after("不要编造"))


class CLITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts/promptlint.py"),
                               *map(str, args)], capture_output=True, text=True, encoding="utf-8")

    def test_invalid_argument_combinations(self):
        for args in (("--no-llm", "--llm-report", "x"),
                     ("--before", "x"), ("--diag", "x", "--batch", "y"),
                     ("--diag", "x", "--emit-pending")):
            self.assertEqual(self.cli(*args).returncode, 2)

    def test_diag_override_bom(self):
        path = self.directory / "input.txt"
        path.write_text("一个人在咖啡馆看书", encoding="utf-8-sig")
        result = self.cli("--diag", path, "--domain", "image")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("领域：image", result.stdout)

    def test_batch_roundtrip(self):
        cases, out = self.directory / "cases", self.directory / "out"
        for name, text in (("a", "整理内容"), ("b", "# placeholder")):
            case = cases / name
            case.mkdir(parents=True)
            (case / "before.txt").write_text("整理内容", encoding="utf-8")
            (case / "after.txt").write_text(text, encoding="utf-8")
        (cases / "a/meta.yaml").write_text("domain: general\nknown_defects:\n  - secret\n", encoding="utf-8")
        result = self.cli("--batch", cases, "--out", out, "--emit-pending")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads((out / "results.json").read_text(encoding="utf-8"))
        self.assertEqual(data["skipped"], ["b"])
        self.assertEqual(data["rows"][0]["delta"], 0)
        self.assertIn("零增益 1；负增益 0", result.stdout)
        pending = json.loads((out / "pending_half.json").read_text(encoding="utf-8"))
        self.assertEqual(list(pending), ["a"])
        self.assertNotIn("known_defects", pending["a"])
        for item in pending["a"]["items"]:
            for side in ("before", "after"):
                item[side] = {"score": item["max_score"], "reason": "synthetic test only"}
        scores = self.directory / "filled.json"
        scores.write_text(json.dumps(pending, ensure_ascii=False), encoding="utf-8-sig")
        result = self.cli("--batch", cases, "--out", out, "--llm-report", scores)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads((out / "results.json").read_text(encoding="utf-8"))
        self.assertEqual(data["rows"][0]["denominator"], 113)
        self.assertIn("范围：完整", (out / "a.md").read_text(encoding="utf-8"))
        result = self.cli("--before", cases / "a/before.txt", "--after", cases / "a/after.txt",
                          "--llm-report", scores)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("实际分母：113", result.stdout)
        result = self.cli("--llm-report", scores)
        self.assertEqual(result.returncode, 0, result.stderr)
        (cases / "a/after.txt").write_text("changed", encoding="utf-8")
        self.assertEqual(self.cli("--batch", cases, "--out", out, "--llm-report", scores).returncode, 2)

    def test_single_export(self):
        path = self.directory / "a.txt"
        path.write_text("不要编造", encoding="utf-8")
        out = self.directory / "single"
        result = self.cli("--before", path, "--after", path, "--emit-pending", "--out", out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((out / "pending_half.json").exists())

    def test_single_placeholder_rejected(self):
        path = self.directory / "draft.txt"
        path.write_text("只输出表格", encoding="utf-8")
        after = self.directory / "after.txt"
        for value in ("  ", "# 尚未生成"):
            after.write_text(value, encoding="utf-8")
            result = self.cli("--before", path, "--after", after)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("Prompt Lint Report", result.stdout)

    def test_review_rejects_invalid_text(self):
        path = self.directory / "review.json"
        review = full_review()
        review["before_text"] = None
        path.write_text(json.dumps(review), encoding="utf-8")
        result = self.cli("--llm-report", path)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)

    def test_review_for_case_named_items(self):
        path = self.directory / "scores.json"
        data = {"items": p.build_pending("items", "general", "a", "b")}
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(p.load_filled(path), data)


class OutputTests(unittest.TestCase):
    def run_checks(self, rules, before, after):
        with tempfile.TemporaryDirectory() as temp:
            args = []
            for key, value in (("checks", rules), ("before", before), ("after", after)):
                path = Path(temp) / (key + ".json")
                path.write_text(value if isinstance(value, str) else json.dumps(value),
                                encoding="utf-8-sig")
                args.extend(["--" + key, str(path)])
            return subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts/check_outputs.py"),
                                   *args, "--json"], capture_output=True, text=True, encoding="utf-8")

    def test_paired_improvement(self):
        rules = {"r": {"contains": ["37 ms", "{id}"], "excludes": ["估计"], "lines": 2}}
        run = self.run_checks(rules, {"r": "估计 37 ms"}, {"r": "{id}\n37 ms\n"})
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual((result["before_passed"], result["after_passed"]), (0, 1))
        self.assertEqual(len(result["cases"]["r"]["before"]), 3)
        self.assertEqual(result["cases"]["r"]["after"], [])

    def test_literal_equality_keeps_whitespace(self):
        run = self.run_checks({"r": {"equals": "abc"}}, {"r": "abc"}, {"r": "abc\n"})
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["cases"]["r"]["regressions"], ["equals"])

    def test_exact_json_numbers(self):
        rules = '{"r":{"json_equals":{"value":0.1234567890123456789}}}'
        run = self.run_checks(rules, {"r": '{"value":0.1234567890123456788}'},
                             {"r": '{"value":0.1234567890123456789}'})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["before_passed"], 0)

    def test_example(self):
        path = ROOT / "examples/outputs"
        run = self.run_checks(*[(path / (name + ".json")).read_text(encoding="utf-8")
                                for name in ("checks", "before", "after")])
        self.assertEqual(run.returncode, 0, run.stderr)
        data = json.loads(run.stdout)
        self.assertEqual((data["before_passed"], data["after_passed"]), (0, 2))

    def test_regression_within_failed_case(self):
        rules = {"r": {"contains": ["one", "two"]}}
        run = self.run_checks(rules, {"r": "one"}, {"r": "two"})
        self.assertEqual(run.returncode, 1)
        case = json.loads(run.stdout)["cases"]["r"]
        self.assertIn("one", case["regressions"][0])
        self.assertIn("two", case["fixed"][0])

    def test_json_equality(self):
        rules = {"r": {"json_equals": {"x": [1], "y": None}}}
        good = {"r": '{"y":null, "x": [1]}'}
        for bad in ('{"x":[true],"y":null}', '{"x":[2],"x":[1],"y":null}',
                    '{"x":[1],"y":null,"z":1}', 'not JSON', '{"x":[NaN],"y":null}'):
            with self.subTest(bad=bad):
                run = self.run_checks(rules, {"r": bad}, good)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(json.loads(run.stdout)["before_passed"], 0)

    def test_invalid_inputs(self):
        ok = {"r": "text"}
        for rules in ({}, {"r": {}}, {"r": {"exclude": ["x"]}}, {"r": {"lines": True}},
                      {"r": {"contains": ""}}, {"r": {"contains": [""]}}):
            with self.subTest(rules=rules):
                self.assertEqual(self.run_checks(rules, ok, ok).returncode, 2)
        for bad in ({}, {"r": None}, {"r": " "}, {"x": "text"}, {"r": "x", "extra": "y"},
                    '{"r":"text","r":"text"}'):
            with self.subTest(data=bad):
                run = self.run_checks({"r": {"equals": "text"}}, ok, bad)
                self.assertEqual(run.returncode, 2)
                self.assertNotIn("Traceback", run.stderr)


class PackageTests(unittest.TestCase):
    def test_entry_and_links(self):
        skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(skill.startswith("---\nname: prompt-optimizer\n"))
        self.assertIn("description:", skill.split("---")[1])
        front = dict(line.split(": ", 1) for line in skill.split("---")[1].strip().splitlines())
        self.assertEqual(set(front), {"name", "description"})
        self.assertLessEqual(len(front["description"]), 1024)
        self.assertNotRegex(front["description"], r"[<>]")
        self.assertNotIn("[TODO:", skill)
        self.assertLess(len(skill.splitlines()), 120)
        for file in ROOT.rglob("*.md"):
            text = file.read_text(encoding="utf-8")
            for link in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text):
                if "://" not in link and not link.startswith("#"):
                    self.assertTrue((file.parent / link.split("#")[0]).exists(), (file, link))


if __name__ == "__main__":
    unittest.main(verbosity=2)
