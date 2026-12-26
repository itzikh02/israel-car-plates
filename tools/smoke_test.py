"""Live smoke test against data.gov.il.

Usage:  .botenv/bin/python tools/smoke_test.py

Checks, for a set of real plates covering every vehicle category:
- category / status detection
- latency (cold and warm cache)
- every view renders, is valid Telegram HTML, fits the length limit
- no garbage values ("None", "nan", "לא ידוע" in optional fields, empty lines)
- inline button callback_data fits Telegram's 64-byte limit
Plus fault injection: secondary sources failing must not break the main answer,
and a full outage must raise DataSourceError.
"""

import asyncio
import os
import re
import sys
import time
from html.parser import HTMLParser

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from utils import requestAPI  # noqa: E402
from utils.formatter import VIEWS, build_keyboard, build_view  # noqa: E402

# plate -> (description, expected vehicle_type, expected status)
CASES = {
    72485804: ("private, new (2026)", "private", "active"),
    2580950: ("private, old (2004)", "private", "active"),
    40430501: ("private + disabled tag", "private", "active"),
    1574486: ("private, multiple owners", "private", "active"),
    6395862: ("private, open recall", "private", "active"),
    26327202: ("motorcycle", "motorcycle", "active"),
    1028839: ("heavy", "heavy", "active"),
    4707526: ("taxi (private + public)", "private", "active"),
    1005464: ("inactive (with model code)", "private", "inactive"),
    9485061: ("inactive (no model code)", "heavy", "inactive"),
    9978513: ("cancelled (dead)", "private", "dead"),
    131565: ("heavy equipment (tzama)", "tzama", "active"),
}
NOT_FOUND = 99999999

ALLOWED_TAGS = {"b", "i", "code", "a", "u", "s", "pre"}
# Core fields may legitimately say "לא ידוע"
CORE_LABELS = ("יצרן", "דגם", "שנת ייצור")


class TagChecker(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.errors = [], []

    def handle_starttag(self, tag, attrs):
        if tag not in ALLOWED_TAGS:
            self.errors.append(f"disallowed tag <{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"unbalanced </{tag}>")
        else:
            self.stack.pop()


def check_text(text):
    problems = []
    p = TagChecker()
    p.feed(text)
    p.close()
    problems += p.errors
    if p.stack:
        problems.append(f"unclosed tags {p.stack}")
    if len(text) > 4096:
        problems.append(f"too long ({len(text)})")
    for ln in text.split("\n"):
        plain = re.sub(r"<[^>]+>", "", ln)
        if re.search(r"\b(None|nan|null)\b", plain):
            problems.append(f"garbage value: {plain!r}")
        if "לא ידוע" in plain and not any(lbl in plain for lbl in CORE_LABELS):
            problems.append(f"'לא ידוע' in optional field: {plain!r}")
        if re.search(r":\s*$", plain) and "</b>" in ln and not plain.strip().endswith(("פתוחים:", "בטיחות:", "ציבורי:")):
            problems.append(f"empty value: {plain!r}")
    return problems


def check_keyboard(kb):
    problems = []
    if kb is None:
        return problems
    for row in kb.inline_keyboard:
        for b in row:
            if b.callback_data and len(b.callback_data.encode()) > 64:
                problems.append(f"callback_data too long: {b.callback_data}")
    return problems


async def run_cases():
    failures = 0
    print(f"{'plate':>9}  {'case':<28} {'type/status':<20} {'cold':>6} {'warm':>6}  views")
    for plate, (desc, exp_type, exp_status) in CASES.items():
        t = time.perf_counter()
        data = await requestAPI.getData(plate)
        cold = time.perf_counter() - t
        t = time.perf_counter()
        await requestAPI.getData(plate)
        warm = time.perf_counter() - t

        problems = []
        if data is None:
            problems.append("not found")
        else:
            if data["vehicle_type"] != exp_type or data["status"] != exp_status:
                problems.append(f"expected {exp_type}/{exp_status}, got {data['vehicle_type']}/{data['status']}")
            kb = build_keyboard(data)
            problems += check_keyboard(kb)
            views = ["main"] + [v for v in VIEWS if VIEWS[v](data)]
            for v in views:
                text, vkb = build_view(data, v)
                problems += [f"[{v}] {p}" for p in check_text(text)]
                problems += check_keyboard(vkb)
        ts = f"{data['vehicle_type']}/{data['status']}" if data else "-"
        vs = ",".join(views[1:]) if data else ""
        print(f"{plate:>9}  {desc:<28} {ts:<20} {cold:6.2f} {warm:6.2f}  {vs}")
        for p in problems:
            failures += 1
            print(f"           ❌ {p}")

    data = await requestAPI.getData(NOT_FOUND)
    if data is not None:
        failures += 1
        print(f"❌ {NOT_FOUND} should not be found")
    else:
        print(f"{NOT_FOUND:>9}  not found -> None ✅")
    return failures


async def run_fault_injection():
    failures = 0
    real_query = requestAPI._query
    secondary = {"history", "disabled", "owners", "recalls_open", "models", "model_count", "prices", "recall_catalog"}

    async def flaky(resource, *a, **kw):
        if resource in secondary:
            return None  # simulate network error
        return await real_query(resource, *a, **kw)

    async def outage(resource, *a, **kw):
        return None

    requestAPI.model_cache._data.clear()
    requestAPI._query = flaky
    try:
        data = await requestAPI.getData(6395862)
        text, _ = build_view(data, "main")
        probs = check_text(text)
        ok = data is not None and not probs
        print(f"fault injection: secondary sources down -> main answer {'OK ✅' if ok else 'BROKEN ❌'}")
        failures += 0 if ok else 1
        for p in probs:
            print("   ❌", p)

        requestAPI._query = outage
        try:
            await requestAPI.getData(6395862)
            print("fault injection: full outage -> no exception ❌")
            failures += 1
        except requestAPI.DataSourceError:
            print("fault injection: full outage -> DataSourceError ✅")
    finally:
        requestAPI._query = real_query
    return failures


async def main():
    try:
        failures = await run_cases()
        failures += await run_fault_injection()
    finally:
        await requestAPI.close_session()
    print(f"\n{'ALL PASSED ✅' if not failures else f'{failures} problem(s) ❌'}")
    return failures


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(main()) else 0)
