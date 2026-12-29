from datetime import datetime, timedelta, timezone
import http.client
import io
import json
import os
from pathlib import Path
import re
import unittest
from unittest import mock
import urllib.error

from html_fixtures import as_html
import model_prices
from model_prices import checks, main
from model_prices.checks import Observed

FIXTURES = Path(__file__).parent / "fixtures"
TODAY = datetime(2026, 9, 30, 12, tzinfo=timezone.utc)
# Synthetic pages in the layouts of the official pricing pages, with their 2026-09-30 prices.
PAGES = {
    "alibaba": (FIXTURES / "alibaba.md").read_text(),
    checks.ALIBABA_CACHE: (FIXTURES / "alibaba-cache.md").read_text(),
    "ai21": (FIXTURES / "ai21.html").read_text(),
    "amazon-bedrock": (FIXTURES / "bedrock.html").read_text(),
    checks.BEDROCK_PRICES: (FIXTURES / "bedrock-prices.json").read_text(),
    "anthropic": (FIXTURES / "anthropic.md").read_text(),
    "arcee": (FIXTURES / "arcee.md").read_text(),
    "cohere": (FIXTURES / "cohere.html").read_text(),
    "deepseek": (FIXTURES / "deepseek.html").read_text(),
    "deepseek:zh": (FIXTURES / "deepseek-zh.html").read_text(),
    "google": (FIXTURES / "google.md").read_text(),
    "inception": (FIXTURES / "inception.md").read_text(),
    "meta": (FIXTURES / "meta.html").read_text(),
    "https://dev.meta.ai/models/muse-spark/": (FIXTURES / "meta-muse-spark.html").read_text(),
    "https://dev.meta.ai/models/muse-image/": (FIXTURES / "meta-muse-image.html").read_text(),
    "https://dev.meta.ai/models/muse-wonder/": (FIXTURES / "meta-muse-wonder.html").read_text(),
    "https://dev.meta.ai/models/muse-ember/": (FIXTURES / "meta-muse-ember.html").read_text(),
    "minimax": (FIXTURES / "minimax.md").read_text(),
    "mistral": (FIXTURES / "mistral.html").read_text(),
    "https://docs.mistral.ai/models/mistral-large-3-25-12":
        (FIXTURES / "mistral-docs-large-3.html").read_text(),
    "https://docs.mistral.ai/models/mistral-large-4-0":
        (FIXTURES / "mistral-docs-large-4.html").read_text(),
    "moonshotai": (FIXTURES / "moonshot.html").read_text(),
    "perplexity": (FIXTURES / "perplexity.md").read_text(),
    "sakana": (FIXTURES / "sakana.html").read_text(),
    "stepfun-ai": (FIXTURES / "stepfun.md").read_text(),
    "upstage": (FIXTURES / "upstage.html").read_text(),
    "xiaomi": (FIXTURES / "xiaomi.md").read_text(),
    "thinkingmachines": (FIXTURES / "thinkingmachines.md").read_text(),
    "openai": (FIXTURES / "openai.md").read_text(),
    "xai": (FIXTURES / "xai.md").read_text(),
    "zai": (FIXTURES / "zai.md").read_text(),
    "longcat": (FIXTURES / "longcat.html").read_text(),
    "https://longcat.chat/platform/docs/pricing/longcat-2.0":
        (FIXTURES / "longcat-2.0.html").read_text(),
    "https://longcat.chat/platform/docs/pricing/longcat-2.5":
        (FIXTURES / "longcat-2.0.html").read_text().replace("LongCat-2.0.", "LongCat-2.5-Preview."),
    "volcengine": (FIXTURES / "volcengine.json").read_text(),
    # Ark's model list document as served on 2026-11-14, reduced to the field the parser reads.
    checks.VOLCENGINE_MODELS: (FIXTURES / "volcengine-models.json").read_text(),
}


def _prices(provider, mode=None, modality=None):
    parser = checks.SOURCES[provider][1]
    extra = (PAGES.__getitem__,) if provider in {"alibaba", "amazon-bedrock", "meta", "mistral", "volcengine"} else ()
    return {(item.model, item.field, item.above, item.at): item.value
            for item in parser(PAGES[provider], TODAY, *extra)
            if item.mode == mode and item.modality == modality}


def _terms(pages):
    results = checks.run(["deepseek"], today=TODAY, pages=pages)
    return {result.field: result for result in results if result.field.startswith("peak_terms")}


class CheckTests(unittest.TestCase):
    def test_parsers_read_official_tables(self):
        anthropic = _prices("anthropic")
        self.assertEqual(anthropic[("claude-opus-5-5", "input", None, None)], 4)
        self.assertEqual(anthropic[("claude-opus-5-5", "cache_write", None, None)], 5)
        self.assertEqual(anthropic[("claude-opus-5-5", "cache_read", None, None)], 0.2)
        self.assertEqual(anthropic[("claude-opus-5-5", "cache_write_1h", None, None)], 8)

        openai = _prices("openai")
        self.assertEqual(openai[("gpt-6-astra", "output", 272_000, None)], 75)
        self.assertNotIn(("gpt-5.4-mini", "input", 272_000, None), openai)

        self.assertEqual(_prices("zai")[("glm-5.3", "cache_read", None, None)], 0.26)

        xai = _prices("xai")
        self.assertEqual(xai[("grok-4.6", "input", None, None)], 2)
        self.assertEqual(xai[("grok-4.6", "output", 200_000, None)], 12)

        google = _prices("google")
        self.assertEqual(google[("gemini-3.8-flash", "input", None, None)], 0.75)
        self.assertEqual(google[("gemini-2.5-pro", "input", 200_000, None)], 2.5)
        self.assertEqual(google[("gemini-2.5-flash", "cache_read", None, None)], 0.03)
        self.assertIn(("gemini-3.8-flash", "cache_read", None, None), google)
        self.assertNotIn(0.5, {value for (model, field, _, _), value in google.items()
                               if model == "gemini-3.8-flash" and field == "cache_read"})

        deepseek = _prices("deepseek")
        self.assertEqual(sorted(value for (model, field, _, _), value in deepseek.items()
                                if model == "deepseek-flash" and field == "input"), [0.15, 0.3])

    def test_minimax_reads_bold_headers_and_skips_the_priority_table(self):
        page = """**Standard**

| **Model** | **Input** \\$ / M tokens | **Output** \\$ / M tokens | **Prompt caching Read** \\$ / M tokens |
| :- | :-: | :-: | :-: |
| **MiniMax-M3** ≤ 512k input tokens Permanent 50% off | ~~\\$0.60~~ \\$0.30 | ~~\\$2.40~~ \\$1.20 | ~~\\$0.12~~ \\$0.06 |

**Priority**\\*

| Model | Input | Output | Prompt caching Read |
| :- | :- | :- | :- |
| **MiniMax-M3** ≤ 512k input tokens | \\$0.45 / M tokens | \\$1.80 / M tokens | \\$0.09 / M tokens |

| Model | Input | Output | Prompt caching Read |
| :- | :- | :- | :- |
| **MiniMax-M2.7** | \\$0.30 / M tokens | \\$1.20 / M tokens | \\$0.06 / M tokens |
"""
        found = [(item.model, item.field, item.value) for item in checks.parse_minimax(page, TODAY)]

        self.assertIn(("MiniMax-M3", "input", 0.3), found)
        self.assertNotIn(("MiniMax-M3", "input", 0.45), found)
        self.assertIn(("MiniMax-M2.7", "input", 0.3), found)

    def test_openai_parser_reads_30_minute_and_12_hour_writes(self):
        page = """### Standard pricing data

| Model | Short context input | Short context output | Short context cached input | Short context 30m write | Short context 12h write | Long context input | Long context output | Long context cached input | Long context 30m write | Long context 12h write |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| gpt-6.1-sol | $2.00 | $10.00 | $0.10 | $2.50 | $5.00 | $4.00 | $15.00 | $0.20 | $5.00 | $10.00 |
| gpt-5.5 (<272K context length) | $5.00 | $30.00 | $0.50 | - | - | $10.00 | $45.00 | $1.00 | - | - |

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-4.1 | $2.00 | $8.00 | $0.50 |

### Batch pricing data

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-4.1 | $1.00 | $4.00 | $0.25 |
"""
        parsed = checks.parse_openai(page, TODAY)
        found = {(item.model, item.field, item.above): item.value for item in parsed if item.mode is None}

        self.assertEqual(found[("gpt-6.1-sol", "cache_write", None)], 2.5)
        self.assertEqual(found[("gpt-6.1-sol", "cache_write_1h", 272_000)], 10)
        self.assertNotIn(("gpt-5.5", "cache_write", None), found)
        # The section's plain table is read too, and the Batch section's table is batch.
        self.assertEqual(found[("gpt-4.1", "input", None)], 2)
        self.assertIn(("gpt-4.1", "input", 1.0), {(item.model, item.field, item.value)
                                                  for item in parsed if item.mode == "batch"})

    def test_alibaba_parser_reads_its_markdown_page(self):
        # The layout of 2026-11-18: reworded columns, a table whose header row opens its body,
        # and older models that leave out the Pattern cell.
        def table(*rows):
            cells = lambda row: "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>"
            return "<table><tbody>" + "".join(map(cells, rows)) + "</tbody></table>"

        titles = ["Model ID", "Service Deployment Scope", "Pattern", "Input token range per request",
                  "Input unit price (per million tokens)", "Output unit price (per million tokens)"]
        page = "\n".join([
            "## Text Generation - Qwen", '<Tab title="Singapore">',
            table(titles,
                  ["qwen3.8-flash", "International", "Non-thinking and thinking modes", "0<Token≤1M", "\\$0.15", "\\$0.47"],
                  ["qwen-flash", "International", "0<Token≤256K", "\\$0.05", "\\$0.4"],
                  ["qwen-flash", "International", "256K<Token≤1M", "\\$0.25", "\\$2"],
                  ["qwen3.7-plus", "International", "-", "0<Token≤256K", "Original\\$0.4 (20% off for a limited time)", "\\$1.6"],
                  ["[kimi-k3.1-pro](/help/zh/model-studio/kimi-k3-1-pro)", "International", "-", "0", "\\$2", "\\$10"],
                  ["deepseek-flash", "International", "-", "0", "Peak \\$0.3 Off-peak \\$0.15", "\\$1"]),
            "</Tab>"])
        found = {(item.model, item.field, item.above): item.value
                 for item in checks.parse_alibaba(page, TODAY, PAGES.__getitem__)}
        self.assertEqual(found[("qwen3.8-flash", "output", None)], 0.47)
        self.assertEqual(found[("qwen-flash", "input", None)], 0.05)
        self.assertEqual(found[("qwen-flash", "output", 256_000)], 2)
        self.assertEqual(found[("qwen3.7-plus", "input", None)], 0.32)
        # Since 2026-12-09 the label reads "(limited-time 20% discount)", and the tier column
        # "Number of input tokens per request".
        reworded = page.replace("(20% off for a limited time)", "(limited-time 20% discount)").replace(
            "Input token range per request", "Number of input tokens per request")
        found = {(item.model, item.field, item.above): item.value
                 for item in checks.parse_alibaba(reworded, TODAY, PAGES.__getitem__)}
        self.assertEqual(found[("qwen3.7-plus", "input", None)], 0.32)
        self.assertEqual(found[("qwen-flash", "output", 256_000)], 2)
        # A model Alibaba resells, such as Kimi K3.1 Pro, is not read.
        self.assertNotIn(("kimi-k3.1-pro", "input", None), found)
        self.assertNotIn(("deepseek-flash", "input", None), found)
        short = page.replace("<td>\\$0.47</td>", "").replace("<td>0<Token≤1M</td>", "")
        with self.assertRaisesRegex(ValueError, "4 cells|5 cells"):
            checks.parse_alibaba(short, TODAY, PAGES.__getitem__)

    def test_a_cut_off_or_timed_out_fetch_is_retried_but_a_refusal_is_not(self):
        self.enterContext(mock.patch.dict("os.environ", {}, clear=False))
        os.environ.pop("MODEL_PRICES_ARCHIVE", None)
        whole = mock.MagicMock()
        whole.__enter__.return_value.read.return_value = b"page"
        whole.__enter__.return_value.headers = {}
        cut = mock.MagicMock()
        cut.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b"pag", 1)
        with mock.patch("urllib.request.urlopen", side_effect=[cut, TimeoutError("timed out"), whole]), \
                mock.patch("time.sleep"):
            self.assertEqual(checks.fetch("https://example.com/pricing"), "page")
        refused = urllib.error.HTTPError("https://example.com", 403, "Forbidden", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=refused) as urlopen, \
                self.assertRaises(urllib.error.HTTPError):
            checks.fetch("https://example.com/pricing")
        self.assertEqual(urlopen.call_count, 1)

    def test_openai_fast_section_prices_both_names_of_the_tier(self):
        # OpenAI renamed its priority tier Fast, and models.dev records both modes.
        found = {item.mode: item.value for item in checks.parse_openai((FIXTURES / "openai.md").read_text(), TODAY)
                 if item.model == "gpt-6-astra" and item.field == "input" and item.above is None}
        self.assertEqual((found["fast"], found["priority"]), (20.0, 20.0))

    def test_openai_parser_reads_flex_and_ultrafast_launch_sections(self):
        # The layout of 2026-11-17: Flex is its own section, and GPT-6.2's Ultrafast launch
        # price is followed by its list price from a date in Pacific time.
        row = "| gpt-6.2-astra | $24.00 | $120.00 | $1.20 |"
        page = "\n".join([
            "### Standard pricing data", "", "| Model | Input | Output | Cached input |", "| --- | --- | --- | --- |",
            "| gpt-6.2-astra | $8.00 | $40.00 | $0.40 |", "",
            "### Flex pricing data", "", "| Model | Input | Output | Cached input |", "| --- | --- | --- | --- |",
            "| gpt-6-astra | $5.00 | $25.00 | $0.50 |", "",
            "For GPT-6.2 Astra, Ultrafast costs 3 times the Standard rate through February 28, 2027, "
            "and 6 times the Standard rate starting March 1, 2027 (Pacific time).", "",
            "### Ultrafast promotion pricing data", "", "| Model | Input | Output | Cached input |",
            "| --- | --- | --- | --- |", row, "",
            "### Ultrafast list pricing data", "", "| Model | Input | Output | Cached input |",
            "| --- | --- | --- | --- |", "| gpt-6.2-astra | $48.00 | $240.00 | $2.40 |", ""])
        found = {(item.mode, item.at): item.value for item in checks.parse_openai(page, TODAY)
                 if item.field == "input"}
        self.assertEqual(found, {(None, None): 8.0, ("flex", None): 5.0, ("ultrafast", None): 24.0,
                                 ("ultrafast", "2027-03-01T08:00:00Z"): 48.0})
        with self.assertRaisesRegex(ValueError, "no start date"):
            checks.parse_openai(page.replace("(Pacific time)", ""), TODAY)

    def test_moonshot_parser_reads_tooltip_titles_and_linked_models(self):
        # The 2026-10-23 layout: options before columns, titles in tooltips, model names in
        # links, and plain "$2.00 / MTok" cells.
        page = ("_jsx(DocTable,{className:`doc-table-bordered`,corner:{top:`Model`,bottom:`Name`},"
                "groups:[{title:`Base tokens`,span:2},{title:`Prompt caching`,span:2}],"
                "columns:[{title:`Model`,width:`25%`},{title:`Input`,width:`15%`},"
                "{title:`Output`,width:`15%`},{title:_jsx(Tooltip,{tip:`Cached input is billed "
                "at this rate.`,children:`Cached Input`}),width:`15%`},{title:_jsx(Tooltip,"
                "{tip:`A 1-hour TTL.`,children:`1h writes`}),width:`15%`}],rows:[[_jsx("
                "_components.a,{href:`/guide/kimi-k3-quickstart`,children:`kimi-k3`}),"
                "`$3.00 / MTok`,`$15.00 / MTok`,`$0.30 / MTok`,`$6.00 / MTok`]]})")

        found = {(item.model, item.field): item.value
                 for item in checks.parse_moonshot(page, TODAY)}

        self.assertEqual(found, {("kimi-k3", "input"): 3.0, ("kimi-k3", "output"): 15.0,
                                 ("kimi-k3", "cache_read"): 0.3, ("kimi-k3", "cache_write_1h"): 6.0})

    def test_moonshot_parser_reads_both_table_layouts(self):
        moonshot = _prices("moonshotai")

        self.assertEqual(moonshot[("kimi-k3", "cache_write_1h", None, None)], 6)
        self.assertEqual(moonshot[("kimi-k3", "cache_read", None, None)], 0.3)
        self.assertEqual(moonshot[("kimi-k2.6", "cache_read", None, None)], 0.16)
        self.assertEqual(moonshot[("kimi-k2.6", "input", None, None)], 0.95)

    def test_alibaba_parser_reads_singapore_text_prices(self):
        alibaba = _prices("alibaba")

        # Merged cells repeat down their rows; a tier starts above its lower bound.
        self.assertEqual(alibaba[("qwen3.7-plus", "input", None, None)], 0.32)
        self.assertEqual(alibaba[("qwen3.7-plus", "output", 256_000, None)], 3.84)
        self.assertEqual(alibaba[("qwen3-coder-480b-a35b-instruct", "input", 32_000, None)], 2.7)
        # Output is the non-thinking price, and a hybrid model's thinking price is its mode.
        self.assertEqual(alibaba[("qwen-turbo", "output", None, None)], 0.2)
        self.assertEqual(_prices("alibaba", "thinking")[("qwen-turbo", "output", None, None)], 0.5)
        # Other regions, per-modality tables, busy-hour prices, and images are skipped.
        self.assertNotIn(0.115, alibaba.values())
        models = {model for model, *_ in alibaba}
        self.assertFalse(models & {"qwen3.5-omni-plus", "deepseek-v4-flash-0731", "qwen-image"})

    def test_alibaba_parser_reads_the_html_page(self):
        # Since 2026-10-27 the page's .md address serves HTML, with <h2> and <h4> headings.
        page = as_html(PAGES["alibaba"])

        self.assertEqual(checks.parse_alibaba(page, TODAY, PAGES.__getitem__),
                         checks.parse_alibaba(PAGES["alibaba"], TODAY, PAGES.__getitem__))

    def test_alibaba_cache_rules_price_both_kinds_of_cache_hit(self):
        # qwen3.7-max is on both of the cache page's lists; here qwen3.7-plus takes its place.
        pages = {**PAGES, checks.ALIBABA_CACHE: PAGES[checks.ALIBABA_CACHE].replace(
            "qwen3.7-max", "qwen3.7-plus")}
        found = {(item.model, item.field, item.above): item.value for item in
                 checks.parse_alibaba(PAGES["alibaba"], TODAY, pages.__getitem__)
                 if item.mode is None}

        # An implicit hit costs 20% of input and an explicit one 10%, in every tier.
        self.assertEqual(found[("qwen3.7-plus", "cache_read", None)], 0.064)
        self.assertEqual(found[("qwen3.7-plus", "cache_read_explicit", None)], 0.032)
        self.assertEqual(found[("qwen3.7-plus", "cache_write", None)], 0.4)
        self.assertEqual(found[("qwen3.7-plus", "cache_read_explicit", 256_000)], 0.096)
        # Models the cache page does not list have no cache prices.
        self.assertNotIn(("qwen-turbo", "cache_read", None), found)

    def test_models_dev_rules_are_compared_with_schedules_and_cache_writes(self):
        peak = {"utc_days": {"in": ["mon", "tue", "wed", "thu", "fri"]},
                "not": {"holiday": {"equals": "CN"}},
                "any": [{"all": [{"utc_hours": {"gte": "01:00"}}, {"utc_hours": {"lt": "04:00"}}]},
                        {"all": [{"utc_hours": {"gte": "06:00"}}, {"utc_hours": {"lt": "10:00"}}]}]}
        rules = {
            "deepseek": {"deepseek-v4-pro": {"multipliers": [{"when": peak, "factor": 2}]}},
            "anthropic": {"claude-opus-5-5": {"input": 4, "cache_write": {"1h": 8, "5m": 5}}},
        }
        today = datetime(2026, 10, 29, tzinfo=timezone.utc)

        results = checks.compare_rules(rules, None, today)
        self.assertEqual({r.status for r in results}, {"ok"})
        self.assertIn(("anthropic/claude-opus-5-5", "rule:cache_write_1h"),
                      {(r.model, r.field) for r in results})
        # A changed factor and a different one-hour write price each fail.
        rules["deepseek"]["deepseek-v4-pro"]["multipliers"][0]["factor"] = 3
        rules["anthropic"]["claude-opus-5-5"]["cache_write"]["1h"] = 10
        failed = {r.model for r in checks.compare_rules(rules, None, today)
                  if r.status == "mismatch"}
        self.assertEqual(failed, {"deepseek/deepseek-v4-pro", "anthropic/claude-opus-5-5"})
        self.assertEqual(checks.compare_rules(rules, {"openai"}, today), [])

    def test_alibaba_pages_of_2026_12_07_read_as_before(self):
        # The cache page capitalizes Cache, renames Explicit Cache's billing, words its rules in
        # unit prices, and nests its exceptions under an Exceptions bullet; the pricing page adds
        # a Global row, priced apart, beside a model's International one in the Singapore tab.
        cache = (FIXTURES / "alibaba-cache-2026-12-07.md").read_text()
        implicit, explicit = checks.parse_alibaba_cache(cache)
        self.assertIn("qwen-plus", implicit)
        # Models whose cache prices only the console gives, such as Qwen4 Max, or whose writes
        # cost 100% or 200%, such as Kimi K3, are left out.
        self.assertFalse({"qwen4-max", "qwen4-35b-a3b", "kimi-k3", "kimi-k3.1-pro"} & (implicit | explicit))
        page = (FIXTURES / "alibaba-qwen4-max-2026-12-07.md").read_text()
        found = {(item.model, item.field): item.value for item in
                 checks.parse_alibaba(page, datetime(2026, 12, 7, tzinfo=timezone.utc), lambda url: cache)}
        self.assertEqual((found["qwen4-max", "input"], found["qwen4-max", "output"]), (1.5, 4.5))
        self.assertNotIn(("qwen4-max", "cache_read"), found)
        with self.assertRaisesRegex(ValueError, "deployment row"):
            checks.parse_alibaba(page.replace(">Global<", ">Regional<", 1).replace("Global", "Regional", 1),
                                 TODAY, lambda url: cache)

    def test_volcengine_columns_written_with_full_width_parentheses_read_as_before(self):
        # Since 2026-12-07 Volcengine writes "输入<br>（非音频）" for "输入(非音频)".
        self.assertEqual(checks._ark_cell("**输入<br>（非音频）**"), "输入(非音频)")
        self.assertEqual(checks._ark_cell("缓存命中 （音频）"), "缓存命中(音频)")
        self.assertEqual(checks._ark_cell("<br>输入<br><br><br><br>非音频<br><br><br><br>元/M token<br> "), "输入(非音频)")

    def test_ark_table_under_a_subheading_is_read(self):
        # Since 2026-12-12 Volcengine puts each table under "### 计费单价", with notes after it.
        page = ("## 在线推理（常规）\n### 计费单价\n| 模型 | 输入 | 输出 |\n| --- | --- | --- |\n"
                "| doubao-x | 1.00 | 4.00 |\n\n### 补充说明\n| 说明 | 输入 | 输出 |\n| --- | --- | --- |\n"
                "| 注 | 9.00 | 9.00 |\n## 在线推理（低延迟）\n")
        rows = checks.ark_rows(page, "在线推理（常规）", "volcengine", {"输入": "input", "输出": "output"})
        self.assertEqual([row[0] for row in rows], ["doubao-x"])
        # Since 2026-12-16 the headings are a level lower.
        lower = page.replace("## ", "### ").replace("### 计费单价", "#### 计费单价").replace("### 补充说明", "#### 补充说明")
        self.assertEqual([row[0] for row in checks.ark_rows(lower, "在线推理（常规）", "volcengine",
                                                           {"输入": "input", "输出": "output"})], ["doubao-x"])

    def test_minimax_us_hosting_rows_are_not_the_models_own_prices(self):
        # MiniMax's table of 2026-12-17 adds a row per model for its US endpoint.
        page = ("| **Model** | **Input** \\$ / M tokens | **Output** \\$ / M tokens | **Prompt caching Read** \\$ / M tokens |\n"
                "| :- | :-: | :-: | :-: |\n| **MiniMax-M4** | \\$0.80 | \\$3.10 | \\$0.05 |\n"
                "| **MiniMax-M4** US Hosting (by partners) | \\$1.20 | \\$4.65 | \\$0.075 |\n")
        found = {(item.model, item.field): item.value for item in checks.parse_minimax(page, TODAY)}
        self.assertEqual(found, {("MiniMax-M4", "input"): 0.8, ("MiniMax-M4", "output"): 3.1,
                                 ("MiniMax-M4", "cache_read"): 0.05})

    def test_meta_grids_priced_per_image_or_second_are_skipped(self):
        # Muse Image 2's and Muse Video 2's grids of 2026-12-17 price per image and per second.
        image = "Models and pricing | Model | Cost | muse-image-2.0 | $0.01/image | Cookbooks and quickstarts | Read"
        video = "Models and pricing | Model | Input | Output | muse-video-2.0 | $0.08/sec | $0.08/sec | Cookbooks"
        tokens = ("Models and pricing | Model | Context window | Mtok cached input | Mtok input | Mtok output | "
                  "muse-ember-1.1 | 1M | $0.002 | $0.07 | $0.35 | Cookbooks")
        self.assertTrue(checks._meta_per_unit("| " + image))
        self.assertTrue(checks._meta_per_unit("| " + video))
        self.assertFalse(checks._meta_per_unit("| " + tokens))
        index = '<a href="/models/muse-image/">Muse Image</a>'
        self.assertEqual(checks.parse_meta(index, TODAY, lambda url: "<p>Models and pricing</p><table><tr><th>Model</th>"
                                           "<th>Cost</th></tr><tr><td>muse-image-2.0</td><td>$0.01/image</td></tr></table>"), [])

    def test_meta_grid_titled_without_a_trailing_unit_is_read(self):
        # Muse Ember's grid on 2026-12-08: "Mtok cached input" before input and output.
        index = '<a href="/models/muse-ember/">Muse Ember</a>'
        page = ("<p>Models and pricing</p><table><tr><th>Model</th><th>Context window</th><th>Mtok cached input</th>"
                "<th>Mtok input</th><th>Mtok output</th></tr><tr><td>muse-ember-1.1</td><td>1M</td>"
                "<td>$0.002</td><td>$0.07</td><td>$0.35</td></tr></table>")
        found = {(item.model, item.field): item.value
                 for item in checks.parse_meta(index, TODAY, lambda url: page)}
        self.assertEqual(found, {("muse-ember-1.1", "cache_read"): 0.002, ("muse-ember-1.1", "input"): 0.07,
                                 ("muse-ember-1.1", "output"): 0.35})

    def test_alibaba_limited_time_discount_is_the_price_charged(self):
        # The fixture lists qwen3.7-plus at "List price $1.6 (Limited-time 20% off)".
        night = "List price \\$1.6 (Limited-time night 60% off), daytime 20% off"
        page = PAGES["alibaba"].replace("List price \\$1.6 (Limited-time 20% off)", night, 1)
        found = {(item.model, item.field, item.above, item.mode): item.value
                 for item in checks.parse_alibaba(page, TODAY, PAGES.__getitem__)}

        self.assertEqual(found[("qwen3.7-plus", "input", None, None)], 0.32)
        self.assertEqual(found[("qwen3.7-plus", "output", None, "thinking")], 1.28)
        # A night and daytime discount depends on the hour, so it is not compared.
        self.assertNotIn(("qwen3.7-plus", "output", None, None), found)

    def test_longcat_reads_each_linked_pricing_page(self):
        found = {(item.model, item.field): item.value for item in
                 checks.parse_longcat(PAGES["longcat"], TODAY, PAGES.__getitem__)}

        # The limited-time dollar price is charged, and the yuan table is skipped.
        self.assertEqual(found[("LongCat-2.0", "input")], 0.3)
        self.assertEqual(found[("LongCat-2.0", "cache_read")], 0.006)
        self.assertEqual(found[("LongCat-2.5-Preview", "output")], 1.2)
        self.assertEqual(len(found), 6)

    def test_ark_titles_drop_units_in_either_form(self):
        # Volcengine wrote "元/百万token" until November 2026, and "元/M token" since.
        for old, new in (("输出<br><br>元/百万token", "输出<br><br>元/M token"),
                         ("条件<br><br>输入长度：千 token", "条件<br><br>输入长度：K token"),
                         ("缓存存储<br><br>元/百万token/小时", "缓存存储<br><br>元/M token/小时")):
            self.assertEqual(checks._ark_cell(new), checks._ark_cell(old))
        self.assertEqual(checks._ark_cell("输入(非音频)<br><br>元/M token"), "输入(非音频)")

    def test_volcengine_yuan_prices_reach_dated_ids_in_dollars(self):
        found = {(item.model, item.field, item.above): item for item in
                 checks.parse_volcengine(PAGES["volcengine"], TODAY, PAGES.__getitem__)}

        # A family name reaches its dated id, and the tier starts above 32K tokens.
        pro = found[("doubao-seed-2-0-pro-260215", "input", 32_000)]
        self.assertEqual(pro.yuan, 4.8)
        self.assertAlmostEqual(pro.value, 4.8 / 6.737012)
        self.assertIn(("deepseek-v4-pro-ga-260813", "output", None), found)
        # Peak and off-peak rows, superseded prices, and other tables are left out.
        self.assertFalse({key for key in found if key[0].startswith(
            ("deepseek-v4-1-flash", "deepseek-v4-pro-preview"))})
        self.assertNotIn(9.9, {item.yuan for item in found.values()})

    def test_volcengine_cache_write_tiers_give_base_prices_once(self):
        # Kimi-K3.2-Flash's cache-write tiers, 缓存写入（5min）and 缓存写入（1h）, each repeat its
        # input, cache hit and output prices; the write fee is in a column the parser does not read.
        # The rows follow this fixture's column order, which the parser reads by title.
        page = json.loads(PAGES["volcengine"])
        rows = ("|Kimi\\-K3.2\\-Flash |缓存写入（5min） |<br>2.00<br> |<br>\\-<br> |<br>2.00 元/M token<br> |"
                "<br>0.04<br> |<br>\\-<br> |<br>8.00<br> |\n"
                "||缓存写入（1h） |<br>2.00<br> |<br>\\-<br> |<br>4.00 元/M token<br> |"
                "<br>0.04<br> |<br>\\-<br> |<br>8.00<br> |\n")
        marker = "|---|---|---|---|---|---|---|---|\n"
        page["Result"]["MDContent"] = page["Result"]["MDContent"].replace(marker, marker + rows, 1)
        found = [(item.model, item.field, item.yuan) for item in
                 checks.parse_volcengine(json.dumps(page), TODAY, PAGES.__getitem__)]

        # The row's base prices are read once each, under the family's name as the page gives it.
        kimi = sorted(item for item in found if item[0].lower().startswith("kimi"))
        self.assertEqual(kimi, [("Kimi-K3-2-Flash", "cache_read", 0.04),
                                ("Kimi-K3-2-Flash", "input", 2.0),
                                ("Kimi-K3-2-Flash", "output", 8.0)])

    def test_a_yuan_price_matches_within_rounding_of_its_conversion(self):
        # models.dev lists doubao-seed-2-0-pro-260215's 16 yuan output as $2.37494, as the
        # conversion gives it; 17 yuan is a changed price.
        close = checks._yuan("volcengine", "doubao-seed-2-0-pro-260215", "output", 16)
        changed = checks._yuan("volcengine", "doubao-seed-2-0-pro-260215", "output", 17)

        self.assertEqual([r.status for r in checks.compare([close, changed], TODAY)],
                         ["ok", "mismatch"])

    def test_sonar_is_priced_from_the_agent_api_after_chat_completions(self):
        after = checks.run(["perplexity"], pages=PAGES,
                           today=datetime(2026, 10, 20, tzinfo=timezone.utc))

        self.assertEqual({r.status for r in after}, {"corrected"})

    def test_mistral_skips_self_hosted_models_without_an_api_price(self):
        row = ('<tr><td><a href="/models/shieldstral-1-0">Shieldstral 1.0</a></td>'
               "<td>Costs depend on your own infrastructure</td>"
               "<td>Costs depend on your own infrastructure</td>"
               "<td>Costs depend on your own infrastructure</td></tr>")
        page = PAGES["mistral"].replace("<tbody>", "<tbody>" + row, 1)

        def get(url):
            if url.endswith("/models/shieldstral-1-0"):
                raise AssertionError("a self-hosted model's docs page was read")
            return PAGES[url]

        self.assertTrue(checks.parse_mistral(page, TODAY, get))

    def test_mistral_skips_tables_priced_per_page(self):
        # A table labelled with another unit, such as OCR's per 1,000 pages, holds no token
        # prices, while an unlabelled one keeps its rows.
        ocr = ('<table><thead><tr><th>Model</th><th>Input</th><th>Cached input</th><th>Output</th></tr></thead>'
               '<tbody><tr><td><a href="/models/mistral-ocr-4-1">OCR 4.1</a></td><td>$4</td><td>$0.4</td><td>-</td></tr>'
               '</tbody></table><p>Prices /1000 Pages</p>')
        page = PAGES["mistral"].replace("<table", ocr + "<table", 1)

        def get(url):
            if url.endswith("/models/mistral-ocr-4-1"):
                raise AssertionError("an OCR model's docs page was read")
            return PAGES[url]

        self.assertTrue(checks.parse_mistral(page, TODAY, get))

    def test_parsers_read_batch_tables(self):
        self.assertEqual(_prices("openai", "batch")[("gpt-6-astra", "input", None, None)], 5.0)
        self.assertEqual(_prices("openai", "batch")[("gpt-6-astra", "output", 272_000, None)], 37.5)
        self.assertEqual(_prices("anthropic", "batch"),
                         {("claude-opus-5-5", "input", None, None): 2.0,
                          ("claude-opus-5-5", "output", None, None): 10.0})
        self.assertEqual(_prices("google", "batch")[("gemini-3.8-flash", "input", None, None)], 0.375)
        # A batch table prices generated images per image, not per million tokens.
        cell = "$6.00 (text and thinking) $0.067 per 1K/2K image $0.12 per 4K image"
        self.assertEqual(checks._google_price(cell, TODAY, "output"), [])
        self.assertEqual(checks._google_price("$12.00 (text and thinking) $120.00 (images) "
                                              "Equivalent to $0.134 per 1K/2K image", TODAY, "output"),
                         [(120.0, None)])

    def test_prices_shown_rounded_to_the_cent_match(self):
        self.assertTrue(checks._matches(0.125, 0.13, 1e-9))
        self.assertTrue(checks._matches(0.015, 0.02, 1e-9))
        self.assertFalse(checks._matches(0.125, 0.12, 1e-9))
        self.assertFalse(checks._matches(0.12, 0.13, 1e-9))

    def test_mistral_docs_pages_give_their_own_models_ids(self):
        # A docs page embeds records of related models; its own is the one named by its path.
        page = (FIXTURES / "mistral-docs-large-4.html").read_text()
        self.assertEqual(checks._mistral_ids(page, "mistral-large-4-0"), ["mistral-large-4"])
        with self.assertRaisesRegex(ValueError, "page format changed"):
            checks._mistral_ids(page, "codestral")
        # The pricing page of 2026-11-24 writes its links with two leading slashes.
        doubled = PAGES["mistral"].replace('href="/models/', 'href="//models/')
        self.assertNotEqual(doubled, PAGES["mistral"])
        self.assertEqual(sorted(map(repr, checks.parse_mistral(doubled, TODAY, PAGES.get))),
                         sorted(map(repr, checks.parse_mistral(PAGES["mistral"], TODAY, PAGES.get))))

    def test_mistral_reads_token_prices_beside_audio_minute_prices(self):
        row = ('<tr><td><a href="/models/voxtral-small-25-07">Voxtral Small</a></td>'
               "<td>$0.004 /Min</td><td>$0.0004 /Min</td><td>$0.4 /M Tokens</td></tr>")
        page = PAGES["mistral"].replace("<tbody>", "<tbody>" + row, 1)

        def get(url):
            if url.endswith("/models/voxtral-small-25-07"):
                return '{"id":1,"slug":"voxtral-small-25-07","modelIds":["voxtral-small-2507","voxtral-small-latest"]}'
            return PAGES[url]

        found = {(item.model, item.field): item.value
                 for item in checks.parse_mistral(page, TODAY, get)}
        self.assertEqual(found[("voxtral-small-latest", "output")], 0.4)
        self.assertNotIn(("voxtral-small-latest", "input"), found)

    def test_mistral_parser_reads_sale_prices_under_every_api_name(self):
        mistral = _prices("mistral")

        self.assertEqual(mistral[("mistral-large-4", "input", None, None)], 0.68)
        self.assertEqual(mistral[("mistral-large-4", "output", None, None)], 2.09)
        # Each docs page lists every API name of its model.
        self.assertEqual(mistral[("mistral-large-2512", "cache_read", None, None)], 0.05)
        self.assertEqual(mistral[("mistral-large-latest", "output", None, None)], 1.5)
        # Rows priced per page are not token prices.
        self.assertEqual({model for model, *_ in mistral},
                         {"mistral-large-4", "mistral-large-2512", "mistral-large-latest"})

    def test_minimax_parser_reads_discounted_standard_prices_and_tiers(self):
        minimax = _prices("minimax")

        self.assertEqual(minimax[("MiniMax-M3", "input", None, None)], 0.3)
        self.assertEqual(minimax[("MiniMax-M3", "output", 512_000, None)], 2.4)
        self.assertEqual(minimax[("MiniMax-M2.7", "cache_write", None, None)], 0.375)
        # The Priority tab's faster service tier is not read.
        self.assertNotIn(0.45, minimax.values())

    def test_perplexity_stepfun_arcee_and_tinker_parsers(self):
        perplexity = _prices("perplexity")
        self.assertEqual(perplexity[("sonar", "output", None, None)], 2.5)
        self.assertEqual(perplexity[("sonar", "cache_read", None, None)], 0.0625)
        # Other tabs resell other labs' models.
        self.assertEqual({model for model, *_ in perplexity}, {"sonar"})
        stepfun = _prices("stepfun-ai")
        self.assertEqual(stepfun[("step-3.5-flash", "cache_read", None, None)], 0.02)
        # A free preview has no token price to read.
        self.assertFalse(any(model == "stepaudio-3-chat-preview" for model, *_ in stepfun))
        self.assertEqual(_prices("arcee")[("moonshotai/kimi-k3", "cache_read", None, None)], 0.3)
        tinker = _prices("thinkingmachines")
        self.assertEqual(tinker[("thinkingmachines/Inkling", "input", None, None)], 1.87)
        self.assertEqual(tinker[("thinkingmachines/Inkling", "cache_read", None, None)], 0.374)
        self.assertEqual(tinker[("thinkingmachines/Inkling", "output", None, None)], 4.68)

    def test_display_names_map_to_dated_ids(self):
        # Cohere names Command R, whose models.dev id adds a date; a Free card has no price.
        self.assertEqual(_prices("cohere"), {("command-r-08-2024", "input", None, None): 0.15,
                                             ("command-r-08-2024", "output", None, None): 0.6})
        sakana = _prices("sakana")
        self.assertEqual(sakana[("fugu-ultra", "output", 272_000, None)], 45)
        self.assertEqual(sakana[("fugu-ultra", "cache_read", None, None)], 0.5)
        # Fugu's tier column reads "Input context 272K or above".
        self.assertEqual(sakana[("fugu", "output", 272_000, None)], 35)

    def test_sakana_announced_prices_are_checked_at_their_start(self):
        found = {(item.field, item.at): item.value for item in
                 checks.parse_sakana(PAGES["sakana"], TODAY) if item.model == "sakana-namazu"}
        self.assertEqual(found[("input", None)], 0.95)
        self.assertEqual(found[("input", "2026-12-01T01:00:00Z")], 1.9)
        # From its start, the announced price is the current one.
        later = {(item.field, item.at): item.value for item in checks.parse_sakana(
            PAGES["sakana"], datetime(2026, 12, 2, tzinfo=timezone.utc)) if item.model == "sakana-namazu"}
        self.assertEqual(later, {("input", None): 1.9, ("output", None): 6.0, ("cache_read", None): 0.3})
        with self.assertRaisesRegex(ValueError, "unknown price column"):
            checks.parse_sakana(PAGES["sakana"].replace("Standard price", "Launch price"), TODAY)
        self.assertEqual(_prices("ai21")[("jamba-large", "output", None, None)], 8)

    def test_sakana_columns_titled_with_a_version_price_that_version(self):
        # Fugu Max's table of 2026-12-15 gives one column per version.
        page = ('<h4 id="fugu-max-pricing">Fugu Max</h4><table><thead><tr><th scope="col">Token type</th>'
                '<th scope="col"><code>fugu-max-v2.0</code></th><th scope="col"><code>fugu-max-v1.0</code></th>'
                '</tr></thead><tbody><tr><th scope="row">Input</th><td>$1.00</td><td>$2.00</td></tr>'
                '<tr><th scope="row">Output</th><td>$4.50</td><td>$6.00</td></tr></tbody></table>')
        found = {(item.model, item.field): item.value for item in checks.parse_sakana(page, TODAY)}
        self.assertEqual(found, {("fugu-max-v2.0", "input"): 1.0, ("fugu-max-v1.0", "input"): 2.0,
                                 ("fugu-max-v2.0", "output"): 4.5, ("fugu-max-v1.0", "output"): 6.0})

    def test_inception_sale_prices_and_upstage_dated_promotions(self):
        inception = _prices("inception")
        self.assertEqual(inception[("mercury-2.5", "input", None, None)], 0.04)
        self.assertEqual(inception[("mercury-2", "cache_read", None, None)], 0.025)

        page = PAGES["upstage"]
        def solar_pro4(day):
            moment = datetime.fromisoformat(f"{day}T12:00:00+00:00")
            return {item.field: item.value for item in checks.parse_upstage(page, moment)
                    if item.model == "solar-pro4" and item.at is None}
        self.assertEqual(solar_pro4("2026-08-08")["input"], 0.0)
        self.assertEqual(solar_pro4("2026-08-20"), {"input": 0.03, "cache_read": 0.006,
                                                    "output": 0.12})
        self.assertEqual(solar_pro4("2026-10-15")["output"], 0.36)
        # A window without an end runs on, and its start is announced before it.
        self.assertEqual(solar_pro4("2026-10-25")["output"], 0.6)
        # Solar Mini 4.5's card on 2026-12-15, launched after the fixture's date.
        mini = ("<html><body>"
                '<div><h3>Solar Mini 4.5</h3><span>New</span><p>Compact LLM with stronger agentic performance</p>'
                '<dl><dt>Input</dt><dd>0.10</dd><dd>1M tokens</dd><dt>Input(Cached)</dt><dd>0.01</dd><dd>1M tokens</dd><dt>Output</dt><dd>0.40</dd><dd>1M tokens</dd></dl>'
                '<ul><li><span>2026-11-23T05:00:00Z</span><span>2026-12-16T00:00:00Z</span><span>input=0.01</span><span>cached=0.001</span><span>output=0.04</span><span>note=short</span></li>'
                '<li><span>2026-12-16T00:00:00Z</span><span>2027-01-07T00:00:00Z</span><span>input=0.03</span><span>cached=0.003</span><span>output=0.12</span><span>note=short</span></li>'
                '<li><span>2027-01-07T00:00:00Z</span><span>input=0.08</span><span>cached=0.008</span><span>output=0.32</span></li></ul></div>'
                "</body></html>")
        announced = {(item.at, item.field): item.value for item in checks.parse_upstage(
            mini, datetime(2026, 12, 15, tzinfo=timezone.utc)) if item.model == "solar-mini-4.5"}
        self.assertEqual((announced[("2026-12-16T00:00:00Z", "input")], announced[("2027-01-07T00:00:00Z", "input")],
                          announced[(None, "input")]), (0.03, 0.08, 0.01))
        # "Solar Pro 4" is models.dev's solar-pro4.
        self.assertIn(("solar-pro4", "input", None, None), _prices("upstage"))

    def test_xiaomi_overseas_real_time_and_meta_model_pages(self):
        xiaomi = _prices("xiaomi")
        # One cell names two models; domestic yuan prices and batch prices are not read.
        self.assertEqual(xiaomi[("mimo-v2.5", "input", None, None)], 0.14)
        self.assertEqual(xiaomi[("mimo-v2.6-flash", "cache_read", None, None)], 0.0028)
        self.assertEqual(xiaomi[("mimo-v2.6-pro", "output", None, None)], 0.87)
        self.assertNotIn(0.07, xiaomi.values())
        meta = _prices("meta")
        self.assertEqual(meta[("muse-spark-1.3", "output", None, None)], 4.25)
        self.assertEqual(meta[("muse-spark-1.3-contributor", "cache_read", None, None)], 0.002)
        # The Wonder page titles its columns "Mtok input"; Wonder Full, sold only through a
        # Muse Code subscription, has no per-token price.
        self.assertEqual(meta[("muse-wonder-1.0", "output", None, None)], 20.0)
        self.assertNotIn("muse-wonder-full-1.0", {model for model, *_ in meta})
        # The Ember page lists cached input first, and a row per prompt-size tier.
        self.assertEqual(meta[("muse-ember-1.0", "input", None, None)], 0.1)
        self.assertEqual(meta[("muse-ember-1.0", "cache_read", None, None)], 0.004)
        self.assertEqual(meta[("muse-ember-1.0", "output", 200_000, None)], 1.5)
        changed = {**PAGES, "https://dev.meta.ai/models/muse-ember/": PAGES[
            "https://dev.meta.ai/models/muse-ember/"].replace("Mtok input", "Mtok prompt")}
        with self.assertRaisesRegex(ValueError, "pricing grid on /models/muse-ember/"):
            checks.parse_meta(PAGES["meta"], TODAY, changed.__getitem__)
        # The site also writes its model links without a trailing slash.
        bare = PAGES["meta"].replace('/">', '">')
        self.assertEqual(checks.parse_meta(bare, TODAY, PAGES.__getitem__),
                         checks.parse_meta(PAGES["meta"], TODAY, PAGES.__getitem__))

    def test_bedrock_prices_nova_by_inference_route(self):
        bedrock = _prices("amazon-bedrock")

        self.assertEqual(bedrock[("global.amazon.nova-2-lite-v1:0", "input", None, None)], 0.3)
        self.assertEqual(bedrock[("us.amazon.nova-2-lite-v1:0", "input", None, None)], 0.33)
        self.assertEqual(bedrock[("amazon.nova-micro-v1:0", "output", None, None)], 0.14)
        # The caching table's cache price applies where its input price matches the route.
        self.assertEqual(bedrock[("global.amazon.nova-2-lite-v1:0", "cache_read", None, None)], 0.075)
        self.assertNotIn(("us.amazon.nova-2-lite-v1:0", "cache_read", None, None), bedrock)
        self.assertEqual(bedrock[("us.amazon.nova-micro-v1:0", "cache_read", None, None)], 0.00875)
        # Batch and latency-optimized prices are not read.
        self.assertFalse(any(value in {0.0175, 1.0} for value in bedrock.values()))

    def test_anthropic_long_prompt_rows_are_tiers(self):
        page = (FIXTURES / "anthropic.md").read_text().replace(
            "| Claude Opus 5.5 ", "| Claude Haiku 5.5 (for prompts over 100,000 tokens) | $0.50 / MTok "
            "| $0.625 / MTok | $1 / MTok | $0.05 / MTok | $2.50 / MTok |\n| Claude Opus 5.5 ", 1)
        found = {(item.model, item.field, item.above): item.value
                 for item in checks.parse_anthropic(page, TODAY)}
        self.assertEqual(found[("claude-haiku-5-5", "output", 100_000)], 2.5)

    def test_ids_with_a_slash_match_exactly(self):
        results = checks.run(["thinkingmachines"], pages=PAGES, today=TODAY)
        self.assertIn("thinkingmachines/thinkingmachines/Inkling", {r.model for r in results if r.status == "ok"})

    def test_resold_models_are_not_compared(self):
        # Alibaba and Arcee resell DeepSeek, GLM and Kimi models, which model-prices does not
        # track: their pages' rows for them are read neither as the reseller's prices nor as
        # their labs', and are not counted as untracked.
        results = checks.run(["alibaba", "arcee"], pages=PAGES, today=TODAY)
        self.assertFalse([r for r in results if "deepseek" in r.model or "glm" in r.model or "kimi" in r.model])
        self.assertIn("arcee/trinity-large-thinking", {r.model for r in results})

    def test_google_html_tables_and_quoted_routing_notices_are_read(self):
        # Google's page as of 2026-12-15: anchored headings, a tab named on its own line before
        # an HTML table, a cell holding "<=", and a routing notice inside a quoted callout.
        def table(cell):
            return ("<table>\n<tr><th>\n\nFeature\n\n</th><th>\n\nFree Tier\n\n</th><th>\n\n"
                    "Paid Tier, per 1M tokens in USD\n\n</th></tr>\n<tr><th>\n\nInput price\n\n</th>"
                    f"<th>\n\nNot available\n\n</th><th>\n\n{cell}\n\n</th></tr>\n</table>\n")
        page = ("## Gemini 9 Pro {#gemini-9-pro}\n\n*[`gemini-9-pro`](/docs/models/gemini-9-pro)*\n\n"
                "Standard\n\n" + table("$2.00, prompts <= 200k tokens\n$4.00, prompts > 200k tokens")
                + "\nBatch\n\n" + table("$1.00") + "\n"
                "## Gemini 9 Old {#gemini-9-old}\n\n*[`gemini-9-old`](/docs/models/gemini-9-old)*\n\n"
                "> **Caution:**\n>\n> Gemini 9 Old is deprecated. Effective December 15, 2026,\n"
                "> it will no longer be available to select in Google AI Studio. API requests to\n"
                "> `gemini-9-old` will automatically route to\n> [Gemini 9 Pro (`gemini-9-pro`)](/docs/models/gemini-9-pro) at\n"
                "> [Gemini 9 Pro rates](/docs/pricing#gemini-9-pro).\n\nStarting December 15, 2026, requests "
                "automatically route to [Gemini 9 Pro](/docs/pricing#gemini-9-pro).\n\nStandard\n\n" + table("$9.00"))
        found = {(item.model, item.field, item.above, item.mode): item.value for item in
                 checks.parse_google(page, datetime(2026, 12, 16, tzinfo=timezone.utc))}
        self.assertEqual(found[("gemini-9-pro", "input", None, None)], 2.0)
        self.assertEqual(found[("gemini-9-pro", "input", 200_000, None)], 4.0)
        self.assertEqual(found[("gemini-9-pro", "input", None, "batch")], 1.0)
        # From the routing date, the routed model is billed at the target's rates.
        self.assertEqual(found[("gemini-9-old", "input", None, None)], 2.0)

    def test_google_section_pricing_several_models_prices_each(self):
        google = _prices("google")
        names = {model for model, *_ in google}

        # A section names its API ids under its heading.
        self.assertLessEqual({"gemini-3.8-live", "gemini-3.8-live-extended-thinking",
                              "gemini-3.1-flash-live-preview"}, names)
        # "$0.75 (text) $3.00 or $0.005/min (audio)": only the text price counts.
        self.assertEqual(google[("gemini-3.1-flash-live-preview", "input", None, None)], 0.75)

    def test_google_cells_with_approximate_per_minute_prices_and_sampling_notes(self):
        # Gemini Live 1's input cell of 2026-12-16.
        cell = "$0.75 (text) $3.00 or $0.005/min (audio) $1.00 or ~$0.015/min (image/video at 1 FPS)"
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        self.assertEqual(checks._google_price(cell, now), [(0.75, None)])
        self.assertEqual(sorted(checks._google_by_modality(cell, now)),
                         [("audio", 3.0, None), ("image", 1.0, None), ("text", 0.75, None), ("video", 1.0, None)])

    def test_google_media_models_price_their_generated_output(self):
        google = _prices("google")

        # An image model's output is its image price, its input the text price.
        self.assertEqual(google[("gemini-3.1-flash-image", "output", None, None)], 60)
        self.assertEqual(google[("gemini-3.1-flash-image", "input", None, None)], 0.5)
        # A speech model's only output price is audio, and the dated price is today's.
        self.assertEqual(google[("gemini-3.8-flash-tts", "output", None, None)], 9)
        self.assertEqual(google[("gemini-omni-1.1-flash", "output", None, None)], 17.5)

    def test_google_tier_pricing_output_only_per_image_is_left_out(self):
        # Gemini 2.5 Flash Image's section as the page gave it on 2026-11-21: Flex and Priority
        # price its image output only per image, so those tiers have no token output price.
        page = (FIXTURES / "google-per-image.md").read_text()
        found = {(item.mode, item.field): item.value for item in checks.parse_google(page, TODAY)}
        self.assertEqual(found[(None, "input")], 0.3)
        self.assertFalse({mode for mode, _ in found} & {"flex", "priority"})

    def test_google_dated_prices_follow_the_check_date(self):
        cell = "$0.75 through December 31, 2026. $1.50 starting January 1, 2027."

        self.assertEqual(checks._google_price(cell, TODAY), [(0.75, None)])
        self.assertEqual(checks._google_price(cell, datetime(2027, 1, 2, tzinfo=timezone.utc)),
                         [(1.5, None)])

    def test_perplexity_tabs_written_as_quote_blocks(self):
        page = """> [tab] Anthropic
>
> | Model | Input (\\$/1M) | Output (\\$/1M) | Cache read (\\$/1M) | Service tiers | Docs |
> | - | - | - | - | - | - |
> | `anthropic/claude-opus-5-5` | 4.00 | 20.00 | 0.20 | — | — |

> [tab] Perplexity
>
> | Model | Input (\\$/1M) | Output (\\$/1M) | Cache read (\\$/1M) | Service tiers | Docs |
> | - | - | - | - | - | - |
> | `perplexity/sonar` | 0.25 | 2.50 | 0.0625 | — | — |

## Service tiers
"""
        self.assertEqual({(item.model, item.field): item.value
                          for item in checks.parse_perplexity(page, TODAY)},
                         {("sonar", "input"): 0.25, ("sonar", "output"): 2.5,
                          ("sonar", "cache_read"): 0.0625})
    def test_google_announced_prices_are_checked_at_their_start(self):
        found = [item for item in checks.parse_google(PAGES["google"], TODAY)
                 if item.model == "gemini-3.8-flash" and item.field == "input" and item.mode is None]

        # Today's price, and the announced one at 00:00 UTC on its date.
        self.assertEqual({(item.value, item.at) for item in found},
                         {(0.75, None), (1.5, "2027-01-01T00:00:00Z")})
        results = checks.compare(found, TODAY)
        self.assertEqual({r.status for r in results}, {"ok"})

    def test_pages_priced_by_modality_are_compared_by_modality(self):
        cell = "$0.75 (text) $3.00 or $0.005/min (audio) $1.00 or $0.002/min (image/video)"
        self.assertEqual(checks._google_by_modality(cell, TODAY), [
            ("text", 0.75, None), ("audio", 3.0, None), ("image", 1.0, None), ("video", 1.0, None)])
        # Thinking is text, and a label with a footnote mark is a price per item.
        self.assertEqual(checks._google_by_modality(
            "$3 (text and thinking) $60.00 (images) Equivalent to $0.045 per 0.5K image", TODAY),
            [("text", 3.0, None), ("image", 60.0, None)])
        self.assertEqual(checks._google_by_modality("$1.00 (text), $0.0006 (image)^\\*^", TODAY),
                         [("text", 1.0, None)])
        page = """Realtime and audio generation models

### Grouped Pricing Table data

| Model | Modality | Input | Output / cost | Cached input |
| --- | --- | --- | --- | --- |
| gpt-realtime-1.5 | Audio | $32.00 | $64.00 | $0.40 |
| gpt-realtime-1.5 | Image | $5.00 | - | $0.50 |
| tts-1 | Text | $15.00 / 1M characters | - | - |

Batch

### Grouped Pricing Table data

| Model | Modality | Input | Output | Cached input |
| --- | --- | --- | --- | --- |
| gpt-image-2 | Image | $4.00 | $15.00 | $1.00 |
"""
        found = {(item.model, item.modality, item.field, item.mode): item.value
                 for item in checks._openai_by_modality(page)}
        self.assertEqual(found, {
            ("gpt-realtime-1.5", "audio", "input", None): 32.0,
            ("gpt-realtime-1.5", "audio", "output", None): 64.0,
            ("gpt-realtime-1.5", "audio", "cache_read", None): 0.4,
            ("gpt-realtime-1.5", "image", "input", None): 5.0,
            ("gpt-realtime-1.5", "image", "cache_read", None): 0.5,
            ("gpt-image-2", "image", "input", "batch"): 4.0,
            ("gpt-image-2", "image", "output", "batch"): 15.0,
            ("gpt-image-2", "image", "cache_read", "batch"): 1.0})
        results = checks.compare([item for item in checks._openai_by_modality(page)
                                  if item.mode is None], datetime(2026, 10, 29, tzinfo=timezone.utc))
        self.assertEqual({r.status for r in results}, {"ok"})

    def test_service_tier_tables_are_compared_with_their_modes(self):
        header = ("| Model | Short context input | Short context output | Short context cached input "
                  "| Short context 30m write | Short context 12h write | Long context input "
                  "| Long context output | Long context cached input | Long context 30m write "
                  "| Long context 12h write |\n| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n")
        page = ("# Pricing\n\n### Batch pricing data\n\n#### Flex\n\n" + header
                + "| gpt-6.1-sol | $1.00 | $5.00 | $0.05 | $1.25 | $2.50 | $2.00 | $7.50 | $0.10 | $2.50 | $5.00 |\n"
                "\n### Fast pricing data\n\n" + header
                + "| gpt-6.1-sol | $4.00 | $20.00 | $0.20 | $5.00 | $10.00 | $8.00 | $30.00 | $0.40 | $10.00 | $20.00 |\n")
        found = checks.parse_openai(page, TODAY)

        # OpenAI's Flex table is the flex tier, and its Fast table the tier models.dev records
        # as both priority and fast.
        self.assertEqual({item.mode for item in found}, {"flex", "priority", "fast"})
        results = checks.compare(found, datetime(2026, 10, 30, tzinfo=timezone.utc))
        self.assertEqual({r.status for r in results}, {"ok"})
        self.assertIn(("flex input", 272_000), {(r.field, r.above) for r in results})

    def test_tool_fees_are_read_from_each_provider_page(self):
        pages = {
            "openai": "| Web search | Web search (incl. images) | $10.00 / 1k calls + Search content tokens billed at model rates. |\n"
                      "| Web search | Web search preview (reasoning models, including `gpt-5`, `o-series`) | $10.00 / 1k calls + tokens. |\n"
                      "| Web search | Web search preview (non-reasoning models) | $25.00 / 1k calls + Search content tokens are free. |",
            "anthropic": "On the Claude API, web search costs **$10 USD per 1,000 searches**, plus standard token costs.",
            "xai": "| Web Search | `web_search` | Search the internet and browse web pages | $5 |",
            "perplexity": "`web_search` is billed at **$2.50 per 1,000 invocations**, or **$1.00 per 1,000 invocations** with `search_type: \"fast\"`.",
            "alibaba": "<p>Fee per 1,000 calls for the web search tool:</p><ul><li>For the China (Beijing) regions: $0.573411.</li><li>For the Singapore region: $10.00.</li></ul>",
        }
        self.assertEqual({provider: checks.tool_prices(provider, page) for provider, page in pages.items()}, {
            "openai": {"web_search": {10.0}, "web_search_preview": {10.0, 25.0}},
            "anthropic": {"web_search": {10.0}}, "xai": {"web_search": {5.0}},
            "perplexity": {"web_search": {2.5}, "web_search_fast": {1.0}},
            "alibaba": {"web_search": {10.0}}})
        # Alibaba's page is served as Markdown too, as on 2026-11-13, with each region a bullet.
        self.assertEqual(checks.tool_prices("alibaba", (
            "    - Fee per 1,000 calls for the web search tool:\n\n"
            "      - For the China (Beijing), US (Virginia) regions: \\$0.573411.\n"
            "      - For the Singapore region: \\$10.00.\n")), {"web_search": {10.0}})
        # Without the limited-time agent_max policy, as on 2026-11-16, the agent policy's fee.
        self.assertEqual(checks.tool_prices("alibaba", (
            "  - <strong>agent policy</strong>:\n\n    - The fee per 1,000 calls is as follows:\n\n"
            "      - For the China (Beijing), US (Virginia) regions: \\$0.573411.\n"
            "      - For the Singapore region: \\$10.00.\n")), {"web_search": {10.0}})
        # Since 2026-11-27 each bullet starts with the region, and the agent policy's China
        # price has no full stop.
        self.assertEqual(checks.tool_prices("alibaba", (
            "    - The fee for every 1,000 calls is:\n\n"
            "      - China (Beijing), US (Virginia), Hong Kong (China), Japan (Tokyo), and Germany "
            "(Frankfurt) regions: \\$0.573411\n"
            "      - Singapore region: \\$10.00.\n")), {"web_search": {10.0}})
        self.assertEqual(checks.tool_prices("alibaba", (
            "    - Web search tool fee per 1,000 calls:\n\n"
            "      - China (Beijing), US (Virginia) regions: \\$0.573411.\n"
            "      - Singapore region: \\$12.00.\n")), {"web_search": {12.0}})
        # Since 2026-12-08 each row names its deployment scope; the International one is read.
        self.assertEqual(checks.tool_prices("alibaba", (
            "<tr><td>agent、agent\\_max、web\\_search</td><td>Beijing<br />Global deployment scope: "
            "Singapore, Virginia</td><td>\\$0.573411</td></tr><tr><td>agent、agent\\_max、web\\_search</td>"
            "<td>International deployment scope: Singapore</td><td>\\$10.00</td></tr>")), {"web_search": {10.0}})
        # Since 2026-11-30 a table row gives each region's price.
        self.assertEqual(checks.tool_prices("alibaba", (
            "<tr><td>agent、agent\\_max、web\\_search</td><td>Beijing, Virginia</td><td>\\$0.573411</td></tr>"
            "<tr><td>agent、agent\\_max、web\\_search</td><td>Singapore</td><td>\\$10.00</td></tr>")),
            {"web_search": {10.0}})
        self.assertEqual(checks.tool_prices("meta", (
            "- **Web search grounding**: **$2.50 per 1,000 search queries**, in addition to the "
            "request's token cost.")), {"web_search": {2.5}})
        with self.assertRaisesRegex(ValueError, "page format changed"):
            checks.tool_prices("anthropic", "Web search costs money.")
        # Google's grounding row names its unit: grounded prompts on Gemini 2.5, search
        # requests on Gemini 3 and later.
        found = {(item.model, item.field): item.value for item in
                 checks.parse_google(PAGES["google"], TODAY) if item.field.startswith("tool:") and not item.at}
        self.assertEqual(found[("gemini-2.5-pro", "tool:web_search_prompt")], 35)
        self.assertEqual(found[("gemini-3.8-flash", "tool:web_search")], 14)
        self.assertNotIn(("gemini-2.5-pro", "tool:web_search"), found)

    def test_a_routed_google_model_is_compared_with_the_model_it_routes_to(self):
        # Google's notice on 2026-12-01, above a table that still lists Gemini 2.5 Pro's own prices.
        def section(heading, model, notice, price):
            return (f"## {heading}\n\n*[`{model}`](/docs/models/{model})*\n\n{notice}\n\n"
                    "{% table %}\n* Feature\n* Free Tier\n* Paid Tier, per 1M tokens in USD\n---\n"
                    f"* Input price\n* Free of charge\n* ${price}\n{{% /table %}}\n\n")
        page = (section("Gemini 2.5 Pro", "gemini-2.5-pro",
                        "Effective December 1, 2026, all API\n  requests to `gemini-2.5-pro` will automatically "
                        "route to\n  [Gemini 3.8 Flash (`gemini-3.8-flash`)](/docs/models/gemini-3.8-flash) and be\n"
                        "  billed at [Gemini 3.8 Flash rates](/docs/pricing#gemini-3.8-flash).", "1.25")
                + section("Gemini 3.8 Flash", "gemini-3.8-flash", "", "0.75"))
        def inputs(day):
            return {(entry.model, entry.at): entry.value for entry in checks.parse_google(page, day)
                    if entry.field == "input"}
        # Before its date, the routed price is announced from then.
        self.assertEqual(inputs(datetime(2026, 11, 30, tzinfo=timezone.utc)),
                         {("gemini-2.5-pro", None): 1.25, ("gemini-3.8-flash", None): 0.75,
                          ("gemini-2.5-pro", "2026-12-01T00:00:00Z"): 0.75})
        self.assertEqual(inputs(datetime(2026, 12, 1, tzinfo=timezone.utc)),
                         {("gemini-2.5-pro", None): 0.75, ("gemini-3.8-flash", None): 0.75})
        with self.assertRaisesRegex(ValueError, "routing notice"):
            checks.parse_google(page.replace("will automatically route to\n  [Gemini", "will automatically route to\n  Gemini ["), TODAY)
        # Since 2026-12-03 a caution box names the routed model and its target, and the section
        # confirms the date; one that gives another date fails.
        retired = ("Effective December 15, 2026, it will no longer be available to select in Google AI "
                   "Studio. API requests to `gemini-4-argon` will automatically route to [Gemini 4 Carbon "
                   "(`gemini-4-carbon`)](/docs/models/gemini-4-carbon) at [Gemini 4 Carbon rates]"
                   "(/docs/pricing#gemini-4-carbon). Starting December 15, 2026, requests automatically "
                   "route to [Gemini 4 Carbon](/docs/pricing#gemini-4-carbon).")
        self.assertEqual(checks._google_routes(retired),
                         [(datetime(2026, 12, 15, tzinfo=timezone.utc), "gemini-4-argon", "gemini-4-carbon")])
        with self.assertRaisesRegex(ValueError, "routing notice"):
            checks._google_routes(retired.replace("Starting December 15", "Starting December 16"))

    def test_official_pages_match_effective_prices(self):
        # Perplexity's fixture lists Sonar's Agent API price, which applies from 2026-10-19,
        # and Google's is the page of 2026-11-04, so each is compared on its own date.
        results = checks.run([p for p in checks.SOURCES if p not in {"perplexity", "google"}],
                             pages=PAGES, today=TODAY)
        google = checks.run(["google"], pages=PAGES, today=datetime(2026, 11, 4, tzinfo=timezone.utc))
        self.assertNotIn("mismatch", {result.status for result in google})
        statuses = {result.status for result in results}

        self.assertNotIn("mismatch", statuses)
        corrected = {(r.model, r.field) for r in results if r.status == "corrected"}
        self.assertIn(("deepseek/deepseek-v4-pro", "input"), corrected)
        one_hour = [r for r in results if r.field == "cache_write_1h" and r.status != "untracked"]
        self.assertTrue(one_hour)
        self.assertEqual({r.status for r in one_hour}, {"ok"})

    def test_check_scores_genai_prices_against_official_pages(self):
        # Anthropic and OpenAI entries of genai-prices' data.json at commit 36d4e77c (2026-09-29).
        genai = json.loads((FIXTURES / "genai-prices.json").read_text())
        results = checks.run(["anthropic", "openai"], pages=PAGES, today=TODAY, genai=genai)
        listed = {(r.model, r.field, r.above): r.genai_prices for r in results}

        # genai-prices lacks Opus 5.5; its Opus 5 rule would accept the name only as a prefix.
        self.assertIsNone(listed[("anthropic/claude-opus-5-5", "input", None)])
        # It still lists GPT-5.6 Sol at the price before the 2026-08-21 cut.
        self.assertEqual(listed[("openai/gpt-5.6-sol", "input", None)], 5)
        self.assertEqual(listed[("openai/gpt-5.6-sol", "input", 272000)], 10)
        report = checks.report(results, genai=True)
        self.assertIn("genai     openai/gpt-5.6-sol input: official $4, genai-prices 5", report)
        self.assertIn("in genai-prices: ", report.splitlines()[-1])

    def test_compare_flags_prices_that_differ(self):
        wrong = Observed("anthropic", "claude-opus-5-5", "input", 3.0)
        unknown = Observed("anthropic", "claude-unreleased-9", "input", 10.0)

        mismatch, untracked = checks.compare([wrong, unknown], TODAY)

        self.assertEqual((mismatch.status, mismatch.effective), ("mismatch", 4.0))
        self.assertEqual(untracked.status, "untracked")

    def test_changed_page_format_fails_loudly(self):
        results = checks.run(["zai"], today=TODAY, pages={"zai": "# Pricing\n"})

        self.assertEqual([(r.provider, r.status) for r in results], [("zai", "error")])
        self.assertIn("page format changed", checks.report(results))

    def test_unreachable_page_fails_only_its_provider(self):
        def fetch(url):
            if url == checks.SOURCES["xai"][0]:
                raise TimeoutError("timed out")
            return PAGES["zai"]

        with mock.patch.object(checks, "fetch", fetch):
            results = checks.run(["xai", "zai"], today=TODAY)

        self.assertEqual([(r.provider, r.status) for r in results if r.status == "error"],
                         [("xai", "error")])
        self.assertIn("ok", {r.status for r in results if r.provider == "zai"})
        with (mock.patch.object(checks, "fetch", fetch),
              mock.patch("sys.stdout", new_callable=io.StringIO) as stdout):
            self.assertEqual(main(["check", "xai", "zai"]), 1)
        self.assertIn("error     xai page https://docs.x.ai/developers/pricing.md: timed out",
                      stdout.getvalue())

    def test_xai_batch_list_is_compared_with_batch_toml(self):
        page = (FIXTURES / "xai-batch.md").read_text()
        today = datetime(2026, 11, 7, tzinfo=timezone.utc)
        results = {r.model: r for r in checks.compare_xai_batch(page, today)}

        self.assertEqual(results["xai/grok-4.7"].official, 0.8)
        self.assertEqual({r.status for r in results.values()}, {"ok"})
        # A model the rule discounts that the page no longer lists, and a changed discount.
        dropped = {r.model: r.status for r in checks.compare_xai_batch(page.replace("- grok-4.3\n", ""), today)}
        self.assertEqual(dropped["xai/grok-4.3"], "mismatch")
        changed = checks.compare_xai_batch(page.replace("20% off", "25% off"), today)
        self.assertEqual({r.status for r in changed}, {"mismatch"})
        with self.assertRaisesRegex(ValueError, "page format changed"):
            checks.xai_batch("## Batch API Pricing\n\nNo list.\n")

    def test_stepfun_realtime_voice_table_is_read(self):
        found = {(o.model, o.field): o.value for o in
                 checks.parse_stepfun(PAGES["stepfun-ai"], TODAY)}
        self.assertEqual(found[("step-audio-2", "output")], 10)
        self.assertEqual(found[("stepaudio-2.5-chat", "cache_read")], 0.3)
        self.assertTrue({"stepaudio-2.5-realtime", "step-1o-audio", "step-audio-r1.5"} <= {model for model, _ in found})
        # A page without one of its two table layouts fails rather than dropping its models.
        with self.assertRaisesRegex(ValueError, "realtime voice table is missing"):
            checks.parse_stepfun(PAGES["stepfun-ai"].replace("| Model ID | Input Price (Cache Miss)",
                                                            "| Model | Input Price (Cache Miss)"), TODAY)

    def test_zai_reads_its_quoted_other_pricing_section(self):
        found = {(o.model, o.field): o.value for o in checks.parse_zai(PAGES["zai"], TODAY)}
        self.assertEqual(found[("glm-4-32b-0414-128k", "input")], 0.1)
        with self.assertRaisesRegex(ValueError, "Text Models table is missing"):
            checks.parse_zai(PAGES["zai"].replace("### Text Models", "### Chat Models"), TODAY)

    def test_a_page_missing_a_tier_or_table_fails(self):
        no_batch = PAGES["anthropic"].replace("| Batch input", "| Batched input")
        with self.assertRaisesRegex(ValueError, "no table headed Batch input"):
            checks.parse_anthropic(no_batch, TODAY)
        no_fast = PAGES["openai"].replace("### Fast pricing data", "### Quick pricing data")
        with self.assertRaisesRegex(ValueError, "no priority prices parsed"):
            checks.parse("openai", no_fast, TODAY, PAGES.__getitem__)

    def test_parsed_prices_no_page_lists_are_named_per_provider(self):
        observed = {"openai": {"gpt-4-0613": [], "davinci-002": [], "gpt-3.5-turbo": []},
                    "cursor": {"composer-2.5": []}}
        history = {"openai": {"gpt-3.5-turbo": []}}
        compared = [checks.Result("openai", "openai/davinci-002", "input", None, None, 2.0, 2.0, None, "ok")]

        found = checks.unlisted_parsed(compared, observed, history, read={"cursor/composer-2.5"})
        # davinci-002 was compared, gpt-3.5-turbo is priced by models.dev, and the observe step
        # read composer-2.5, so only gpt-4-0613 is unlisted.
        self.assertEqual([(r.provider, r.official) for r in found], [("openai", "gpt-4-0613")])
        self.assertIn("unchecked openai: 1 parsed prices no page lists today: gpt-4-0613", checks.report(found))

    def test_rule_entries_no_comparison_covered_are_listed(self):
        rules = {"batch": [{"provider": "xai", "models": "^grok-4\\.7$", "valid_from": "2026-10-22T00:00:00Z",
                            "source": "https://docs.x.ai/developers/pricing"}],
                 "tool": [{"provider": "perplexity", "models": "^sonar$", "tools": {"web_search_fast": 1.0},
                           "valid_from": "2026-11-01T00:00:00Z", "source": "https://docs.perplexity.ai"}]}
        today = datetime(2026, 11, 7, tzinfo=timezone.utc)
        covered = [checks.Result("xai", "xai/grok-4.7", "rule:batch", None, None, 0.8, 0.8, None, "ok")]

        found = checks.unchecked_rules(covered, rules, None, today)
        self.assertEqual([r.model for r in found], ["perplexity tool"])
        self.assertIn("unchecked perplexity tool rule from https://docs.perplexity.ai", checks.report(found))
        # A result for another model the pattern does not match covers nothing.
        other = [checks.Result("xai", "xai/grok-4.6", "rule:batch", None, None, 0.8, 0.8, None, "ok")]
        self.assertIn("xai batch", [r.model for r in checks.unchecked_rules(other, rules, None, today)])
        # An entry not yet started is not in effect.
        self.assertEqual(checks.unchecked_rules([], rules, None, datetime(2026, 10, 1, tzinfo=timezone.utc)), [])
        # A regions.toml entry names its models in a list, which a regions comparison covers.
        region = {"region": [{"provider": "openai", "models": ["gpt-6.1-sol"], "regions": {"eu": 1.1},
                              "valid_from": "2026-10-31T00:00:00Z", "source": "https://developers.openai.com"}]}
        sol = [checks.Result("openai", "openai/gpt-6.1-sol", "regions", None, None, "eu 1.1x", "eu 1.1x", None, "ok")]
        self.assertEqual(checks.unchecked_rules(sol, region, None, today), [])
        self.assertEqual([r.model for r in checks.unchecked_rules(
            [checks.Result("openai", "openai/gpt-6.1-sol-pro", "regions", None, None, "eu 1.1x", "eu 1.1x",
                           None, "ok")], region, None, today)], ["openai region"])

    def test_impossible_rate_cards_are_found(self):
        from model_prices import ModalityRates, Rates, Tier
        def card(**values):
            return Rates(provider="p", model="m", valid_from="2026-01-01T00:00:00Z", source="s",
                         **{"input": 1.0, "output": 4.0, **values})
        self.assertEqual(checks._invalid(card(cache_read=0.1, cache_write=1.25)), [])
        # A $0 cache write is no charge, not an inverted price.
        self.assertEqual(checks._invalid(card(cache_read=0.1, cache_write=0.0)), [])
        self.assertIn("cached input $2 above input $1", checks._invalid(card(cache_read=2.0)))
        self.assertTrue(checks._invalid(card(tiers=(Tier(above=200_000, input=0.5, output=4.0),))))
        self.assertTrue(checks._invalid(card(output=-1.0)))
        self.assertTrue(checks._invalid(card(modalities=(ModalityRates("audio", input=3.0, cache_read=5.0),))))
        # Published data has no impossible rate card.
        self.assertEqual(checks.check_invariants(None, datetime(2026, 11, 11, tzinfo=timezone.utc)), [])

    def test_a_past_price_changes_only_with_a_correction_or_a_page(self):
        def interval(start, price, source):
            return {"start": start, "rates": {"input": price, "output": 1.0, "source": source,
                                              "valid_from": start or "2026-01-01T00:00:00Z"}}
        md = "https://github.com/sst/models.dev/commit/abc"
        published = {"updated_at": "2026-11-10T00:00:00Z", "prices": {"google": {"m": {"standard": [
            interval(None, 9.0, md)]}}}}
        # models.dev's wrong $12 from 2026-11-05, held back and later fixed, would enter the past.
        replayed = {"prices": {"google": {"m": {"standard": [
            interval(None, 9.0, md), interval("2026-11-05T00:00:00Z", 12.0, md),
            interval("2026-11-09T00:00:00Z", 9.0, md)]}}}}
        found = checks.rewritten_history(replayed, published, None)
        self.assertEqual([(r.model, r.at) for r in found], [("google/m", "2026-11-05T00:00:00Z")])
        self.assertIn("on models.dev's word alone", checks.report(found))
        # A correction may change the past, and a new latest price is no rewrite.
        corrected = {"prices": {"google": {"m": {"standard": [
            interval(None, 9.0, md), interval("2026-11-05T00:00:00Z", 12.0, "https://ai.google.dev/pricing")]}}}}
        appended = {"prices": {"google": {"m": {"standard": [
            interval(None, 9.0, md), interval("2026-11-10T06:00:00Z", 12.0, md)]}}}}
        self.assertEqual(checks.rewritten_history(corrected, published, None), [])
        self.assertEqual(checks.rewritten_history(appended, published, None), [])
        # A models.dev commit after the one the published snapshot was built from is news, even
        # when it landed before that snapshot was published.
        built_from = {**published, "models_dev": {"committed_at": "2026-11-09T00:00:00Z"}}
        late = {"prices": {"google": {"m": {"standard": [
            interval(None, 9.0, md), interval("2026-11-09T12:00:00Z", 12.0, md)]}}}}
        self.assertEqual(checks.rewritten_history(late, built_from, None), [])
        self.assertTrue(checks.rewritten_history(late, published, None))
        # A provider held for review stops at an earlier models.dev time.
        held = {**published, "models_dev": {"committed_at": "2026-11-12T00:00:00Z",
                                            "held": {"google": "2026-11-09T00:00:00Z"}}}
        self.assertEqual(checks.rewritten_history(late, held, None), [])
        # A fee a tools.toml rule gives, dated by the page it cites, may enter past intervals,
        # as Meta's web search fee does from 2026-08-04; any other fee may not.
        rule = [{"provider": "google", "models": "^m$", "valid_from": "2026-01-01T00:00:00Z",
                 "tools": {"web_search": 2.5}}]
        old_rates = {"input": 9.0, "output": 1.0}
        self.assertTrue(checks._only_rule_tools({**old_rates, "tools": {"web_search": 2.5}}, old_rates,
                                                checks._rule_tools(rule, "google", "m", "2026-11-05T00:00:00Z")))
        self.assertFalse(checks._only_rule_tools({**old_rates, "tools": {"web_search": 3.0}}, old_rates,
                                                 checks._rule_tools(rule, "google", "m", "2026-11-05T00:00:00Z")))
        self.assertFalse(checks._only_rule_tools({**old_rates, "input": 12.0, "tools": {"web_search": 2.5}},
                                                 old_rates, checks._rule_tools(rule, "google", "m", "2026-11-05T00:00:00Z")))
        # Before a new model's first price began, both snapshots only carry that price back: a
        # model first priced from its page and then by models.dev, as GPT-6.3 Astra on
        # 2026-12-11, changes no recorded past price there.
        def launched(price, source, valid_from):
            return [{"start": None, "rates": {"input": price, "output": 1.0, "source": source, "valid_from": valid_from}},
                    {"start": "2025-06-24T00:00:00Z", "rates": {"input": price, "output": 1.0, "source": source,
                                                                "valid_from": valid_from, "tools": {"web_search": 10.0}}
                     if source == md else {"input": price, "output": 1.0, "source": source, "valid_from": valid_from}}]
        page = {"updated_at": "2026-12-11T20:00:00Z", "prices": {"openai": {"n": {"standard": launched(
            8.0, "https://developers.openai.com/api/docs/pricing.md", "2026-12-11T19:18:00Z")}}}}
        later = {"prices": {"openai": {"n": {"standard": launched(8.0, md, "2026-12-11T19:16:04Z")}}}}
        self.assertEqual(checks.rewritten_history(later, page, None), [])
        # Listing a modality at the plain price, as Google's page states image input, costs the same.
        listed = json.loads(json.dumps(published))
        listed["prices"]["google"]["m"]["standard"][0]["rates"]["modalities"] = {"image": {"input": 9.0}}
        self.assertEqual(checks.rewritten_history(listed, published, None), [])

    def test_a_live_page_that_loses_most_of_its_models_fails(self):
        with (mock.patch.object(checks, "fetch", lambda url: PAGES["zai"]),
              mock.patch.dict(checks.MINIMUM_MODELS, {"zai": 999}),
              mock.patch.object(checks, "rewritten_history", lambda *args: [])):
            results = checks.run(["zai"], today=TODAY)
        self.assertIn("fewer than 999", next(r.effective for r in results if r.status == "error"))

    def test_check_command_exit_status(self):
        with (mock.patch.object(checks, "fetch", lambda url: PAGES["zai"]),
              mock.patch("sys.stdout", new_callable=io.StringIO) as stdout):
            self.assertEqual(main(["check", "zai"]), 0)
        self.assertIn("0 mismatch", stdout.getvalue())

        changed = PAGES["zai"].replace("\\$1.4", "\\$9.9")
        with (mock.patch.object(checks, "fetch", lambda url: changed),
              mock.patch("sys.stdout", new_callable=io.StringIO)):
            self.assertEqual(main(["check", "zai"]), 1)

    def test_peak_hour_terms_must_match_in_both_languages(self):
        pages = {"deepseek": PAGES["deepseek"], "deepseek:zh": PAGES["deepseek:zh"]}
        self.assertEqual({field: result.status for field, result in _terms(pages).items()},
                         {"peak_terms:en": "ok", "peak_terms:zh": "ok"})

        changed = {**pages,
                   "deepseek:zh": pages["deepseek:zh"].replace("14:00 - 18:00", "14:00 - 19:00")}
        terms = _terms(changed)
        self.assertEqual((terms["peak_terms:en"].status, terms["peak_terms:zh"].status),
                         ("ok", "mismatch"))
        self.assertIn("14:00 - 19:00",
                      checks.report(checks.run(["deepseek"], today=TODAY, pages=changed)))

    def test_holiday_calendar_must_cover_the_coming_weeks(self):
        ok, = checks.check_calendars({"deepseek"}, TODAY)
        # Thirty days before the calendar ends is inside the 45-day warning.
        ends = datetime.fromisoformat(model_prices._data()["schedules"]["holidays"]["cn"]["covers_through"])
        late, = checks.check_calendars({"deepseek"}, ends.replace(tzinfo=timezone.utc) - timedelta(days=30))

        self.assertEqual((ok.status, late.status), ("ok", "mismatch"))
        self.assertIn("add the next year's holidays", checks.report([late]))
        self.assertEqual(checks.check_calendars({"anthropic"}, TODAY), [])


if __name__ == "__main__":
    unittest.main()
