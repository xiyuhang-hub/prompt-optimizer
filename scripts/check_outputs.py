#!/usr/bin/env python
"""Compare paired, saved model outputs against the same offline checks."""
import argparse
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path


def unique_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"重复的 JSON 键 {key!r}")
        data[key] = value
    return data


def finite_number(token):
    try:
        value = Decimal(token)
    except InvalidOperation as exc:
        raise ValueError("无效的 JSON 数值") from exc
    if not value.is_finite():
        raise ValueError("JSON 数值必须有限")
    return value


def parse(text):
    return json.loads(text, object_pairs_hook=unique_keys, parse_float=finite_number,
                      parse_constant=finite_number)


def same_json(left, right):
    """Compare without rounding decimals or treating a boolean as an integer."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same_json(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(same_json(a, b) for a, b in zip(left, right))
    return left == right


def read_cases(path):
    try:
        data = parse(path.read_text(encoding="utf-8-sig"))
    except ValueError as error:
        raise ValueError(f"{path} 中的 JSON 无效，{error}") from error
    if not isinstance(data, dict) or not data or not all(key.strip() for key in data):
        raise ValueError(f"{path} 必须是含有用例名的非空 JSON 对象")
    return data


def has_text(value):
    return isinstance(value, str) and bool(value.strip())


def failures(case, rules, output):
    """Return an independent failure per assertion, including each required literal."""
    if not has_text(output):
        raise ValueError(f"{case} 缺少有效的输出文本")
    if not isinstance(rules, dict) or not rules:
        raise ValueError(f"{case} 缺少检查条件")
    failed = []
    for name, expected in rules.items():
        if name in ("contains", "excludes"):
            if not isinstance(expected, list) or not expected or not all(map(has_text, expected)):
                raise ValueError(f"{case}.{name} 需要非空字符串列表")
            for literal in dict.fromkeys(expected):
                if (literal in output) != (name == "contains"):
                    failed.append(f"{name} {literal!r}")
            continue
        if name == "lines":
            if type(expected) is not int or expected < 1:
                raise ValueError(f"{case}.lines 需要正整数")
            passed = len(output.splitlines()) == expected
        elif name == "equals":
            if not has_text(expected):
                raise ValueError(f"{case}.equals 需要非空字符串")
            passed = output == expected
        elif name == "json_equals":
            try:
                passed = same_json(parse(output), expected)
            except (ValueError, RecursionError):
                passed = False
        else:
            raise ValueError(f"{case} 未知检查项 {name!r}")
        if not passed:
            failed.append(name)
    return failed


def compare(checks, before, after):
    for label, data in (("before", before), ("after", after)):
        mismatch = data.keys() ^ checks.keys()
        if mismatch:
            raise ValueError(f"{label} 与检查清单的用例名不一致 {sorted(mismatch)}")
    cases = {}
    for case, rules in checks.items():
        old = failures(case, rules, before[case])
        new = failures(case, rules, after[case])
        cases[case] = {"before": old, "after": new,
                       "fixed": [rule for rule in old if rule not in new],
                       "regressions": [rule for rule in new if rule not in old]}
    return {"total": len(cases), "before_passed": sum(not v["before"] for v in cases.values()),
            "after_passed": sum(not v["after"] for v in cases.values()), "cases": cases}


def main():
    parser = argparse.ArgumentParser(description="离线检查原稿和改稿对应的两组实际输出")
    parser.add_argument("--checks", required=True, type=Path, help="逐例检查条件 JSON")
    parser.add_argument("--before", required=True, type=Path, help="原稿执行结果 JSON")
    parser.add_argument("--after", required=True, type=Path, help="改稿执行结果 JSON")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出检查结果")
    args = parser.parse_args()
    try:
        result = compare(read_cases(args.checks), read_cases(args.before), read_cases(args.after))
    except (ValueError, OSError, RecursionError) as error:
        parser.error(str(error))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"逐例检查通过数：原稿 {result['before_passed']}/{result['total']}，"
              f"改稿 {result['after_passed']}/{result['total']}")
        for case, row in result["cases"].items():
            print(f"{case}  原稿：{', '.join(row['before']) or '通过'}  "
                  f"改稿：{', '.join(row['after']) or '通过'}")
    return 0 if result["after_passed"] == result["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
