import importlib.util
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import re
import shutil
import subprocess
import tempfile
import unittest

import model_prices

ROOT = Path(__file__).resolve().parent.parent
# The site builder is a script in tools/, loaded by path.
_spec = importlib.util.spec_from_file_location("build_site", ROOT / "tools" / "build_site.py")
build_site = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_site)
FIELDS = ("input", "output", "cache_read", "cache_write", "cache_write_1h")


def _cases(count: int, seed: int = 0) -> list[dict]:
    """Requests for every model the package resolves to itself, at times that cross price
    changes, peak and off-peak hours, weekends, holidays, and long-context tiers."""
    data = model_prices._data()
    rng = random.Random(seed)
    models = [(provider, model, [None, *sorted(timelines), "thinking"])
              for provider, listed in data["prices"].items()
              for model, timelines in listed.items()
              if (model_prices.resolve_details(model, provider) or ())[:3] == (provider, model, "")]
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    modal = {provider: {model for model, timelines in listed.items()
                        if any((interval["rates"] or {}).get("modalities")
                               for intervals in timelines.values() for interval in intervals)}
             for provider, listed in data["prices"].items()}
    regional = {provider: {model for model, timelines in listed.items()
                           if any((interval["rates"] or {}).get("regions")
                                  for intervals in timelines.values() for interval in intervals)}
                for provider, listed in data["prices"].items()}
    tooled = {provider: {model for model, timelines in listed.items()
                         if any((interval["rates"] or {}).get("tools")
                                for intervals in timelines.values() for interval in intervals)}
              for provider, listed in data["prices"].items()}
    # Every model priced by modality, by region, or with tool fees is drawn often enough to be
    # tested; tool fees are common, so their models are drawn less often than the others.
    base = list(models)
    models += [entry for entry in base if entry[1] in modal.get(entry[0], ())
               or entry[1] in regional.get(entry[0], ())] * 20
    models += [entry for entry in base if entry[1] in tooled.get(entry[0], ())] * 3
    # A third of the cases fall inside a time-of-day schedule, for the models it covers.
    scheduled = []
    for schedule in data["schedules"]["schedule"]:
        begin = model_prices._parse_time(schedule["valid_from"])
        end = model_prices._parse_time(schedule.get("valid_until", "2027-01-01T00:00:00Z"))
        covered = [entry for entry in models if entry[0] == schedule["provider"] and (
            re.search(schedule.get("models", ""), entry[1]) if "peak_hours_utc" in schedule
            else entry[1] in schedule["off_peak_multiplier"])]
        scheduled += [(entry, begin, end) for entry in covered]
    cases = []
    for _ in range(count):
        provider, model, modes = rng.choice(models)
        at = start + timedelta(seconds=rng.randrange(0, 760 * 86400))
        if rng.random() < 0.33:
            (provider, model, modes), begin, end = rng.choice(scheduled)
            at = begin + timedelta(seconds=rng.randrange(int((end - begin).total_seconds())))
        if rng.random() < 0.3:
            # Close to an hour boundary, where time-of-day windows open and close.
            at = at.replace(minute=rng.choice((0, 29, 30, 59)), second=rng.choice((0, 59)))
        prompt = rng.choice((1_000, 33_000, 130_000, 210_000, 260_000, 300_000, 600_000))
        tokens = {"input": rng.randrange(prompt), "output": rng.randrange(200_000),
                  "cache_read": rng.randrange(prompt), "cache_write": rng.randrange(prompt // 4),
                  "cache_write_1h": rng.randrange(prompt // 8)}
        # Models priced by modality also get requests split by modality, some naming a
        # modality the model does not list.
        if model in modal.get(provider, ()) and rng.random() < 0.5:
            names = rng.sample(["text", "audio", "image", "video", "document"], rng.randint(1, 3))
            tokens |= {"input": 0, "output": 0, "cache_read": 0, "modalities": {
                name: {"input": rng.randrange(prompt), "cache_read": rng.randrange(prompt // 2),
                       "output": rng.randrange(50_000)} for name in names}}
        # Models priced by region also get requests served in one, or in one they do not list.
        region = rng.choice([None, "us", "eu"]) if model in regional.get(provider, ()) else None
        mode = rng.choice(modes)
        when = at.isoformat().replace("+00:00", "Z")
        # Half the requests to a model with tool fees make some of its tool calls.
        found = model_prices.rates(model, at=when, provider=provider, mode=mode, region=region)
        if found is not None and found.tools and rng.random() < 0.5:
            tokens["tool_calls"] = {tool: rng.randrange(0, 40) for tool, _ in found.tools}
        cases.append({"provider": provider, "model": model, "mode": mode, "at": when,
                      "region": region, "tokens": tokens})
    return cases


@unittest.skipUnless(shutil.which("node") and (ROOT / "site").is_dir(),
                     "Node.js runs the site's calculator, which a source distribution leaves out")
class CalculatorTests(unittest.TestCase):
    def test_models_their_source_no_longer_lists_are_read_from_the_check(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "check.json"
            path.write_text(json.dumps([
                {"provider": "openai", "model": "openai", "field": "parsed prices", "status": "unchecked",
                 "official": "gpt-4-0613, davinci-002", "effective": 2},
                {"provider": "openai", "model": "openai/gpt-4o", "field": "input", "status": "ok",
                 "official": 2.5, "effective": 2.5}]))
            self.assertEqual(build_site.unlisted(path), {("openai", "gpt-4-0613"), ("openai", "davinci-002")})
        self.assertEqual(build_site.unlisted(None), set())

    def test_plans_page_gives_each_measured_quota_value(self):
        plans = model_prices._data()["plans"]
        lines = build_site.quota_value(plans, datetime(2026, 11, 19, tzinfo=timezone.utc))
        row = next(line for line in lines if line.startswith("| Claude Ultra | Weekly limit"))
        # $29.80 a point against $200 a month: a plan dollar buys $64.8 of API usage. Each rate
        # gives its measured range and how it was measured.
        self.assertIn("| $29.80 | $27.71 to $32.29 | single-model stretches | 64.8 |", row)
        muse = next(line for line in lines if line.startswith("| Muse Code Power Usage"))
        self.assertIn("| unknown | whole weeks |", muse)
        self.assertTrue(any(line.startswith("Not yet measured:") and "Claude Pro" in line for line in lines))

    def test_benchmarks_page_prices_tasks_in_plan_dollars(self):
        page = build_site.benchmarks_page(model_prices._data()["plans"], datetime(2026, 11, 19, tzinfo=timezone.utc))
        # Neon's $6.86 task at $6.00 a point on Google AI Ultra $100: $0.263, 87 a week.
        self.assertIn("| Gemini 4 Neon xhigh | 59 | $6.86 | Google AI Ultra $100, Antigravity, Gemini | $0.263 | 87 |", page)
        # Each benchmark's results reach the chart script as JSON, with both costs and tokens.
        charts = [json.loads(found) for found in re.findall(r'<div class="bench"><script type="application/json">(.*?)</script>', page)]
        self.assertEqual([chart["name"] for chart in charts][:2], ["Artificial Analysis Coding Agent Index", "CursorBench 4.1"])
        neon = next(item for item in charts[2]["results"] if item["model"] == "Gemini 4 Neon" and item["effort"] == "high")
        self.assertEqual((neon["harness"], neon["tokens"] > 0, neon["plan"] < neon["api"]), ("Antigravity CLI", True, True))
        # Each lab's plans reach the page with their prices and discounts, the measured plan's
        # measured and Anthropic's others from the usage their names state.
        labs = json.loads(re.search(r'<div class="bench-plans"><script type="application/json">(.*?)</script>', page).group(1))
        anthropic = next(lab for lab in labs if lab["lab"] == "anthropic")
        self.assertEqual(anthropic["measured"], "max_20x")
        discounts = {plan["id"]: (plan["discount"], plan["source"]) for plan in anthropic["plans"]}
        # Ultra's measured $64.79 a plan dollar; Max gives a quarter of the usage for half the price.
        self.assertEqual((discounts["max_20x"], discounts["max_5x"], discounts["pro"]),
                         ((64.79, "measured"), (32.39, "stated"), (32.39, "stated")))
        self.assertEqual(discounts["team_standard"], (64.79, "assumed"))

    def test_front_page_flagships_are_current_models(self):
        # Each flagship the front page lists first is a model the data prices and has not
        # deprecated or delisted, so the list is updated when a lab replaces one.
        data = model_prices._data()
        for provider, model in build_site.FLAGSHIPS:
            self.assertIn(model, data["prices"].get(provider, {}), (provider, model))
            self.assertIsNone(data["status"].get(provider, {}).get(model), (provider, model))
        # Every provider has a display name.
        self.assertFalse(set(data["prices"]) - set(build_site.PROVIDER_NAMES))

    def test_calculator_matches_the_package_exactly(self):
        cases = _cases(5000)
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / "snapshot.json"
            snapshot.write_text(json.dumps(model_prices._data()))
            listed = Path(directory) / "cases.json"
            listed.write_text(json.dumps(cases))
            output = subprocess.run(
                ["node", str(ROOT / "tests" / "price_cases.mjs"), str(snapshot), str(listed),
                 str(ROOT / "site" / "static" / "model-prices.js")],
                check=True, capture_output=True, text=True).stdout
        priced = 0
        for case, result in zip(cases, json.loads(output), strict=True):
            found = model_prices.rates(case["model"], at=case["at"], provider=case["provider"],
                                       mode=case["mode"], region=case["region"])
            if found is None:
                self.assertIsNone(result, case)
                continue
            parts = found.breakdown(*(case["tokens"][field] for field in FIELDS),
                                    modality_tokens=case["tokens"].get("modalities"),
                                    tool_calls=case["tokens"].get("tool_calls"))
            expected = {"period": found.period, "region": found.region, "tier_above": parts.tier_above,
                        "total": parts.total, "tools": parts.tools,
                        **{field: getattr(parts, field) for field in FIELDS}}
            self.assertEqual(result, expected, case)
            priced += 1
        self.assertGreater(priced, 4000)
        self.assertGreater(sum("modalities" in case["tokens"] for case in cases), 500)
        self.assertGreater(sum(case["region"] == "us" for case in cases), 100)
        self.assertGreater(sum(any(case["tokens"].get("tool_calls", {}).values()) for case in cases), 500)
        self.assertGreater(sum(1 for case in cases if model_prices.rates(
            case["model"], at=case["at"], provider=case["provider"]).period), 1000)
