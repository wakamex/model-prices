"""Compare effective prices with each provider's official pricing page.

Each parser reads a fixed page format without heuristics beyond its own table layout, so
a changed page fails loudly instead of producing a guessed price.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import gzip
import html
import itertools
import http.client
import inspect
import json
import math
from pathlib import Path
import re
import time
import tomllib
from typing import Callable, Iterable
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from model_prices.backfill import TRACKED_MODELS
from model_prices import (_data, _ids, _parse_time, _period, _schedule, archive, genai_prices, rates,
                          resolve)

FIELDS = ("input", "cache_write", "cache_read", "cache_read_explicit", "output")


@dataclass(frozen=True)
class Observed:
    """One price stated by an official page, in USD per million tokens."""

    provider: str
    model: str
    field: str
    value: float
    above: int | None = None
    at: str | None = None
    mode: str | None = None
    # The official price in yuan, when value is its conversion to dollars.
    yuan: float | None = None
    # The modality a price is stated for, such as "audio", when a page prices it apart.
    modality: str | None = None
    # The time-of-day period a price is stated for, such as "PEAK"; `at` is then its next
    # hour after the page was read.
    period: str | None = None


@dataclass(frozen=True)
class Result:
    provider: str
    model: str
    field: str
    above: int | None
    at: str | None
    official: float | str
    effective: float | str | None
    models_dev: float | None
    status: str
    genai_prices: float | None = None
    yuan: float | None = None


def _price(cell: str) -> float | None:
    cell = cell.replace("\\$", "$")
    if cell.strip().lower() == "free":
        return 0.0
    match = re.search(r"\$\s*([0-9]+(?:\.[0-9]+)?)", cell)
    return float(match.group(1)) if match else None


def _markdown_tables(text: str) -> Iterable[tuple[dict[int, str], list[str], list[list[str]]]]:
    """Yield (enclosing headings by level, header cells, rows) for each Markdown table."""
    headings: dict[int, str] = {}
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        heading = re.match(r"(#+)\s+(.*)", line)
        if heading:
            level = len(heading.group(1))
            headings = {key: value for key, value in headings.items() if key < level}
            headings[level] = heading.group(2).strip()
        if line.startswith("|") and index + 1 < len(lines) and re.fullmatch(
            r"\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?", lines[index + 1].strip()
        ):
            header = [cell.strip() for cell in line.strip("|").split("|")]
            rows = []
            index += 2
            while index < len(lines) and lines[index].strip().startswith("|"):
                rows.append([cell.strip() for cell in lines[index].strip().strip("|").split("|")])
                index += 1
            yield dict(headings), header, rows
            continue
        index += 1


GOOGLE_TABS = ("Standard", "Batch", "Flex", "Priority")


def _markdoc_tables(text: str) -> Iterable[tuple[dict[int, str], list[str], list[list[str]]]]:
    """Yield (enclosing heading and tab, header cells, rows) for each table, given as Markdoc,
    which lists each row's cells as "* cell" items, a cell continuing on the lines below it,
    and separates rows with "---", inside "{% tab %}" blocks; or, as Google's page has since
    2026-12-15, as HTML, after a line naming its tab, such as "Standard". A heading may end
    with an anchor, "{#gemini-4-carbon}". The tab title is given as level 3."""
    headings: dict[int, str] = {}
    lines = iter(text.splitlines())
    for line in lines:
        line = line.strip()
        heading = re.match(r"(#+)\s+(.*?)\s*(?:\{%.*%\}|\{#[^}]*\})?$", line)
        tab = re.fullmatch(r'\{% tab title="([^"]+)" %\}', line)
        rows: list[list[str]] = []
        if heading:
            level = len(heading.group(1))
            headings = {key: value for key, value in headings.items() if key < level}
            headings[level] = heading.group(2)
        elif tab:
            headings[3] = tab.group(1)
        elif line == "{% /tab %}":
            headings.pop(3, None)
        elif line in GOOGLE_TABS:
            headings[3] = line
        elif line == "{% table %}":
            rows = [[]]
            for line in lines:
                line = line.strip()
                if line == "{% /table %}":
                    break
                if line == "---":
                    rows.append([])
                elif line.startswith("* "):
                    rows[-1].append(line[2:])
                elif line and rows[-1]:
                    rows[-1][-1] += " " + line
        elif line == "<table>":
            markup = []
            for line in lines:
                if line.strip() == "</table>":
                    break
                markup.append(line)
            # Only tags are dropped; a cell's text can hold "<" and ">", as "prompts <= 200k".
            rows = [[html.unescape(re.sub(r"</?[A-Za-z][^>]*>", " ", cell)) for cell in
                     re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)]
                    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", "\n".join(markup), re.S)]
        rows = [[" ".join(cell.split()) for cell in row] for row in rows if row]
        if rows:
            yield dict(headings), rows[0], rows[1:]


def parse_anthropic(text: str, today: datetime) -> list[Observed]:
    """Read the model pricing table and the Batch API's table, the first of each."""
    tables = {"Base input tokens": (None, {
        "Base input tokens": "input", "5m cache writes": "cache_write",
        "1h cache writes": "cache_write_1h", "Cache hits and refreshes": "cache_read",
        "Output tokens": "output"}),
        "Batch input": ("batch", {"Batch input": "input", "Batch output": "output"})}
    found = []
    for _, header, rows in _markdown_tables(text):
        if header[0] != "Model" or header[1:2] == [] or header[1] not in tables:
            continue
        mode, columns = tables.pop(header[1])
        for row in rows:
            name = re.sub(r"\s*\(.*\)", "", row[0]).strip()
            model = "-".join(name.lower().replace(".", " ").split())
            # Prices for long prompts: "(for prompts over 100,000 tokens)".
            tier = re.search(r"\(for prompts over ([0-9,]+) tokens\)", row[0])
            for title, field in columns.items():
                value = _price(row[header.index(title)])
                if value is not None:
                    found.append(Observed("anthropic", model, field, value, mode=mode,
                                          above=int(tier.group(1).replace(",", "")) if tier else None))
    if tables:
        raise ValueError(f"anthropic: no table headed {', '.join(tables)}; the page format changed")
    return found


def parse_openai(text: str, today: datetime) -> list[Observed]:
    """Read every table of the page's first pricing section by service tier: Standard, Batch,
    Flex, Fast, and Ultrafast. OpenAI renamed its priority tier Fast on 2026-07-30, and
    models.dev records it under both names, so the Fast section prices both modes. Flex is its own section, or a Flex table
    within the Batch section as the page gave it until November 2026. A model whose
    Ultrafast price is a launch price gives it in the "Ultrafast promotion" section, and the
    price that follows in the "Ultrafast list" section, which applies from the date the page
    states in Pacific time."""
    found = []
    section = None
    listed = re.search(r"times the Standard rate starting ([A-Z][a-z]+ \d{1,2}, \d{4}) \(Pacific time\)", text)
    for headings, header, rows in _markdown_tables(text):
        if section not in (None, headings.get(2)):
            break
        mode = {"Standard pricing data": (None,), "Batch pricing data": ("batch",),
                "Flex pricing data": ("flex",), "Fast pricing data": ("priority", "fast"),
                "Ultrafast pricing data": ("ultrafast",),
                "Ultrafast promotion pricing data": ("ultrafast",)}.get(headings.get(3, ""))
        if headings.get(3) == "Batch pricing data" and headings.get(4):
            mode = {"Batch": ("batch",), "Flex": ("flex",)}.get(headings.get(4, ""))
        at = None
        if headings.get(3) == "Ultrafast list pricing data":
            if listed is None:
                raise ValueError("openai: no start date for the Ultrafast list prices; the page format changed")
            start = datetime.strptime(listed.group(1), "%B %d, %Y").replace(tzinfo=ZoneInfo("America/Los_Angeles"))
            at = start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            mode = ("ultrafast",)
        if mode is None:
            continue
        section = headings.get(2)
        for row in rows:
            model = re.sub(r"\s*\(.*\)", "", row[0]).strip()
            for title, value_text in zip(header[1:], row[1:]):
                value = _price(value_text)
                if value is None:
                    continue
                span, _, kind = title.partition(" context ") if " context " in title else (
                    "", "", title.lower())
                # 30-minute writes are cache writes; 12-hour writes, OpenAI's longer
                # lifetime, are compared as cache_write_1h.
                field = {"input": "input", "cached input": "cache_read",
                         "cache writes": "cache_write", "30m write": "cache_write",
                         "12h write": "cache_write_1h", "output": "output"}[kind]
                found += [Observed("openai", model, field, value, mode=name, at=at,
                                   above=272_000 if span == "Long" else None) for name in mode]
    return found + _openai_by_modality(text)


_OPENAI_MODALITY_FIELDS = {"Input": "input", "Output": "output", "Output / cost": "output",
                           "Cached input": "cache_read"}


def _openai_by_modality(text: str) -> list[Observed]:
    """Prices from the tables that give a row per model and modality, such as "Realtime and
    audio generation models" and "Image generation models". A table counts as Batch when a
    "Batch" line stands just above its heading, as the image tables' are; a dash, or a price
    per character, is no token price."""
    lines = text.splitlines()
    found = []
    for index, line in enumerate(lines):
        if not line.startswith("| Model | Modality |"):
            continue
        marker = next((above.strip() for above in reversed(lines[max(index - 8, 0):index])
                       if above.strip() in {"Standard", "Batch"}), "Standard")
        titles = [cell.strip() for cell in line.strip("|").split("|")]
        for row in lines[index + 2:]:
            if not row.startswith("|"):
                break
            cells = [cell.strip() for cell in row.strip("|").split("|")]
            for title, cell in zip(titles[2:], cells[2:]):
                field = _OPENAI_MODALITY_FIELDS.get(title)
                if field and re.fullmatch(r"\\?\$[0-9]+(?:\.[0-9]+)?", cell):
                    found.append(Observed("openai", cells[0], field, _price(cell),
                                          mode="batch" if marker == "Batch" else None,
                                          modality=cells[1].lower()))
    return found


def parse_zai(text: str, today: datetime) -> list[Observed]:
    """Read the Latest Models and Text Models tables, including those of the "Other Pricing"
    section, which the page's Markdown copy writes as a quoted block, every line opening "> "."""
    columns = {"Input": "input", "Cached Input": "cache_read", "Output": "output"}
    text = re.sub(r"^> ?", "", text, flags=re.M)
    found, sections = [], set()
    for headings, header, rows in _markdown_tables(text):
        if headings.get(3) not in {"Latest Models", "Text Models"} or header[0] != "Model":
            continue
        sections.add(headings[3])
        for row in rows:
            for title, field in columns.items():
                value = _price(row[header.index(title)])
                if value is not None:
                    # The page writes ids in capitals, such as GLM-4.5-X; its API ids are lowercase.
                    found.append(Observed("zai", row[0].lower(), field, value))
    if sections != {"Latest Models", "Text Models"}:
        raise ValueError("zai: the Latest Models or Text Models table is missing; the page format changed")
    return found


def parse_xai(text: str, today: datetime) -> list[Observed]:
    columns = {"Input / 1M tokens": "input", "Cached input / 1M tokens": "cache_read",
               "Output / 1M tokens": "output"}
    found = []
    for headings, header, rows in _markdown_tables(text):
        if headings.get(3) != "Text API Pricing" or header[0] != "Model":
            continue
        for row in rows:
            model = re.sub(r"\s*\(.*\)", "", row[0]).strip()
            tier = re.search(r"≥\s*([0-9]+)k prompt tokens", row[0])
            for title, field in columns.items():
                value = _price(row[header.index(title)])
                if value is not None:
                    found.append(Observed("xai", model, field, value,
                                          above=int(tier.group(1)) * 1000 if tier else None))
    return found


def xai_batch(text: str) -> dict[str, float]:
    """The batch multiple of each model xAI's pricing page lists under "Batch API Pricing",
    from its "**20% off standard rates**" headings and the model ids listed below each."""
    # The heading is "Batch API pricing" since 2026-11-30, "Batch API Pricing" before.
    section = re.search(r"^## Batch API [Pp]ricing$(.*?)^Models not listed above have no batch discount\.$",
                        text, re.M | re.S)
    if section is None:
        raise ValueError("xai: no batch discount list; the page format changed")
    found, multiple = {}, None
    for line in section.group(1).splitlines():
        heading = re.fullmatch(r"\*\*([0-9]+)% off standard rates\*\*", line.strip())
        model = re.fullmatch(r"- ([a-z0-9.-]+)", line.strip())
        if heading:
            multiple = 1 - int(heading.group(1)) / 100
        elif model and multiple is not None:
            found[model.group(1)] = multiple
    if not found:
        raise ValueError("xai: the batch discount list is empty; the page format changed")
    return found


def compare_xai_batch(text: str, today: datetime) -> list[Result]:
    """Compare each model's batch discount on xAI's page with the batch prices model-prices
    gives it, which batch.toml sets; a model either one discounts and the other does not is a
    mismatch."""
    listed = xai_batch(text)
    results = []
    for model in sorted(set(listed) | set(_data()["prices"].get("xai", {}))):
        standard = rates(f"xai/{model}", at=today, provider="xai")
        batch = rates(f"xai/{model}", at=today, provider="xai", mode="batch")
        effective = round(batch.input / standard.input, 9) if standard and batch and standard.input else None
        if model not in listed and effective is None:
            continue
        official = listed.get(model)
        status = "ok" if official is not None and effective is not None and abs(official - effective) < 1e-9 else "mismatch"
        results.append(Result("xai", f"xai/{model}", "rule:batch", None, None, official, effective, None, status))
    return results


def parse_moonshot(text: str, today: datetime) -> list[Observed]:
    """Read Kimi's price tables from its pricing page's HTML. The page builds each table
    with a compiled DocTable component, `_jsx(DocTable,{className:..., columns:[{title:`Model`},
    {title:_jsx(Tooltip,{tip:`...`,children:`Cached Input`})}, ...], rows:[[_jsx(_components.a,
    {href:`...`,children:`kimi-k3`}), `$3.00 / MTok`, ...]]})`; earlier versions wrote a
    price as `_jsxs(_Fragment,{children:[`$`,`3.00`]})`. The page's Markdown copy renders
    those tables empty."""
    columns = {"Input": "input", "Input Price": "input", "Input Price (Cache Miss)": "input",
               "Cached Input": "cache_read", "Cached Input Price": "cache_read",
               "Input Price (Cache Hit)": "cache_read", "5m writes": "cache_write",
               "Cache Write Price (TTL 5min)": "cache_write", "1h writes": "cache_write_1h",
               "Cache Write Price (TTL 1h)": "cache_write_1h", "Output": "output",
               "Output Price": "output"}
    found = []
    for table in re.finditer(r"_jsx\(DocTable,\{(?:(?!rows:).)*?columns:\[(.*?)\],rows:\[(.*?)\]\]\}\)",
                             text, re.S):
        titles = [plain or tooltip for plain, tooltip in re.findall(
            r"title:(?:`([^`]*)`|_jsx\(Tooltip,\{tip:`[^`]*`,children:`([^`]*)`\}\))", table.group(1))]
        rows: list[list[str]] = [[]]
        for match in re.finditer(r"_jsxs\(_Fragment,\{children:\[`\$`,`([^`]*)`\]\}\)"
                                 r"|_jsx\(_components\.a,\{href:`[^`]*`,children:`([^`]*)`\}\)"
                                 r"|`([^`]*)`|(\],\[)", table.group(2)):
            fragment, link, cell, next_row = match.groups()
            if next_row:
                rows.append([])
            else:
                rows[-1].append(f"${fragment}" if fragment is not None else link or cell)
        for cells in rows:
            if len(cells) != len(titles) or titles[0] != "Model":
                continue
            for title, cell in zip(titles, cells):
                value = _price(cell) if title in columns else None
                if value is not None:
                    found.append(Observed("moonshotai", cells[0], columns[title], value))
    return found


def _mdx_cell(cell: str) -> str:
    text = re.sub(r"<[^>]+>", " ", cell.replace("\\", ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _mdx_grid(table: str) -> tuple[list[list[str]], list[list[str]]]:
    """Header rows and body rows of an HTML or MDX <table>, each cell repeated across the
    rows and columns it spans."""
    grids: list[list[list[str]]] = []
    for section in ("thead", "tbody"):
        part = re.search(rf"<{section}[^>]*>(.*?)</{section}>", table, re.S)
        rows: list[list[str]] = []
        spanning: dict[int, tuple[str, int]] = {}
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", part.group(1) if part else "", re.S):
            cells = iter(re.findall(r"<t[hd]([^>]*)>(.*?)</t[hd]>", row, re.S))
            line: list[str] = []
            while True:
                while len(line) in spanning:
                    value, left = spanning.pop(len(line))
                    if left > 1:
                        spanning[len(line)] = (value, left - 1)
                    line.append(value)
                cell = next(cells, None)
                if cell is None:
                    break
                attributes, body = cell
                down, across = (int(next(filter(None, found.groups())) if found else 1)
                                for found in (re.search(rf'{name}=(?:\{{(\d+)\}}|"(\d+)")',
                                                        attributes, re.I)
                                              for name in ("rowspan", "colspan")))
                for _ in range(across):
                    if down > 1:
                        spanning[len(line)] = (_mdx_cell(body), down - 1)
                    line.append(_mdx_cell(body))
            rows.append(line)
        grids.append(rows)
    return grids[0], grids[1]


def _alibaba_tier(cell: str) -> int | None:
    """The tier a row's "Input tokens per request" cell starts above: "32K<Token≤128K" and
    "32K" start above 32,000; "0<Token≤1M", "0", and untiered rows are the base price."""
    match = re.match(r"([0-9]+)\s*([KM]?)", cell)
    if not match or match.group(1) == "0":
        return None
    return int(match.group(1)) * {"": 1, "K": 1_000, "M": 1_000_000}[match.group(2)]


# Alibaba's Model Studio docs host, which serves the same pages as www.alibabacloud.com/help;
# since 2026-11-29 that host answers about 40% of GitHub's runners only with 504s.
ALIBABA_CACHE = "https://docs.modelstudio.console.alibabacloud.com/en/model-studio/context-cache.md"
_ALIBABA_ID = r"(?:qwen|deepseek|glm|kimi)[a-z0-9.-]*[a-z0-9]"


def _markdown(page: str) -> str:
    """An HTML docs page as the Markdown its .md address used to serve: headings as #
    lines, list items as - lines, code in backticks, and <strong> kept. Code samples are
    left out, since their comments would read as headings."""
    page = re.sub(r"<(script|style|pre)\b.*?</\1>", "", page, flags=re.S)
    page = re.sub(r"<h([1-6])\b[^>]*>(.*?)</h\1>",
                  lambda found: "\n" + "#" * int(found.group(1)) + " " + found.group(2) + "\n",
                  page, flags=re.S)
    page = re.sub(r"<li\b[^>]*>", "\n- ", page)
    page = re.sub(r"</?code\b[^>]*>", "`", page)
    page = re.sub(r"</?(p|div|section|tr|br|ul|ol|table)\b[^>]*>", "\n", page)
    page = re.sub(r"<(?!/?strong>)[^>]+>", "", page)
    lines = (" ".join(html.unescape(line).split()) for line in page.splitlines())
    return "\n".join(line for line in lines if line)


def _alibaba_cache_section(page: str, title: str) -> tuple[str, str]:
    """A cache mode's Singapore supported-model list and its billing text. The page marks
    regions with <Tab title=...> in Markdown and #### headings in converted HTML."""
    if re.match(r"\s*<(!doctype|html)", page, re.I):
        page = _markdown(page)
    # Since 2026-12-07 the headings capitalize Cache, and Explicit Cache's billing is "How
    # billing works".
    section = re.search(rf"^## {title}\b(.*?)(?=^## |\Z)", page, re.M | re.S | re.I)
    tab = section and re.search(r'### Supported models.*?(?:<Tab title="Singapore">(.*?)</Tab>'
                                r'|^#### Singapore\n(.*?)(?=^#{3,4} |\Z))',
                                section.group(1), re.S | re.M)
    billing = section and re.search(r"^### (?:Billing|How billing works)(.*?)(?=^### |\Z)",
                                    section.group(1), re.M | re.S)
    if not tab or not billing:
        raise ValueError(f"alibaba: no {title} models or billing in {ALIBABA_CACHE}; "
                         "the page format changed")
    return tab.group(1) or tab.group(2), billing.group(1)


def parse_alibaba_cache(page: str) -> tuple[set[str], set[str]]:
    """The Singapore models with implicit caching, and those with explicit caching.

    Alibaba bills implicit cache hits, which need no setup, at 20% of input, and explicit
    cache hits at 10% and writes at 125%; it lists exceptions, whose prices only its
    console shows. A model with only explicit caching has only explicit hits, which are its
    cache reads.
    """
    implicit, implicit_billing = _alibaba_cache_section(page, "Implicit cache")
    explicit, explicit_billing = _alibaba_cache_section(page, "Explicit cache")
    others = re.search(r"(?:For models|Models) other than (.*?): [Tt]he unit price of `cached_token` "
                       r"is <strong>20%</strong> of the (?:`input_token` unit price|unit price of "
                       r"`input_token`)", implicit_billing)
    # Exceptions are a sentence, "The explicit cache hit price for ... is not 10%", a bullet
    # per group of models whose hit or creation price is "not 10%" or "not 125%", or, since
    # 2026-12-07, every bullet nested under an "Exceptions" bullet, whatever its rule.
    nested = re.search(r"^- <strong>Exceptions</strong>:[^\n]*\n((?:\n|  [^\n]*\n)*)", explicit_billing + "\n", re.M)
    exceptions = [names for names in re.findall(
        r"The explicit cache hit price for (.*?) is not 10%", explicit_billing)] + [
        names for names, rule in re.findall(r"^\s*- ([^:\n]+): (.*)$", explicit_billing, re.M)
        if re.search(r"not (?:10|125)%", rule)] + (
        re.findall(r"^\s+- ([^:\n]+):", nested.group(1), re.M) if nested else [])
    if (not others or not exceptions
            or not re.search(r"billed at 125% of the standard input (?:token|unit) price", explicit_billing)
            or not re.search(r"Billed at 10% of the standard input (?:token|unit) price", explicit_billing)):
        raise ValueError(f"alibaba: cache billing rules changed in {ALIBABA_CACHE}")
    excluded = set(re.findall(_ALIBABA_ID, others.group(1) + " " + " ".join(exceptions)))
    return (set(re.findall(_ALIBABA_ID, implicit)) - excluded,
            set(re.findall(_ALIBABA_ID, explicit)) - excluded)


def parse_alibaba(text: str, today: datetime, get: Callable[[str], str]) -> list[Observed]:
    """Read text-generation prices for the Singapore (international) deployment, which
    models.dev's Alibaba provider uses, with cache prices from the cache page's rules.

    A table that splits input prices by modality is skipped, as is a cell that prices peak
    and off-peak hours separately. Output is the non-thinking price, or for a thinking-only
    model its thinking price; a hybrid model's thinking price is its `thinking` mode output.
    A limited-time discount gives the price charged while it lasts.
    """
    found = []
    heading = tab = ""
    # The page's Markdown copy marks sections with "## " and regions with <Tab title=...>;
    # its HTML, which the .md address now serves, uses <h2> and <h4> headings.
    for match in re.finditer(r'^## ([^\n]*)$|<h2[^>]*>([^<]*)|<Tab title="([^"]*)"'
                             r'|<h4[^>]*>([^<]*)</h4>|<table.*?</table>', text, re.M | re.S):
        if match.group(1) is not None or match.group(2) is not None:
            heading, tab = (match.group(1) or match.group(2)).strip(), ""
            continue
        if match.group(3) is not None or match.group(4) is not None:
            tab = (match.group(3) or match.group(4)).strip()
            continue
        if not heading.lower().startswith("text generation") or tab != "Singapore":
            continue
        header, rows = _mdx_grid(match.group(0))
        # A table without a <thead>, as Qwen Flash's, opens its body with the header row.
        if not header and rows:
            header, rows = rows[:1], rows[1:]
        if not header or header[0][0] != "Model ID":
            continue
        titles = header[0]
        detail = header[1] if len(header) > 1 else titles
        inputs = [index for index, title in enumerate(titles)
                  if title.startswith(("Input price", "Input unit price"))]
        outputs = [index for index, title in enumerate(titles)
                   if title.startswith(("Output price", "Output unit price"))]
        if len(inputs) != 1 or not outputs or (len(outputs) > 1 and not all(
                "thinking mode" in detail[index].lower() for index in outputs)):
            continue
        # Since 2026-12-09 some tables title it "Number of input tokens per request".
        tiers = next((titles.index(title) for title in ("Input tokens per request", "Input token range per request",
                                                        "Number of input tokens per request")
                      if title in titles), None)
        for row in rows:
            # Qwen Flash's older models leave out the thinking "Pattern" cell.
            if "Pattern" in titles and len(row) == len(titles) - 1:
                row = [*row[:titles.index("Pattern")], "", *row[titles.index("Pattern"):]]
            if len(row) != len(titles):
                raise ValueError(f"alibaba: a row of {row[0]} has {len(row)} cells under "
                                 f"{len(titles)} columns; the page format changed")
            # A model's id can link to its page, as "[kimi-k3.1-pro](/help/...)".
            model = re.sub(r"^\[([^]]+)\]\(.*", r"\1", row[0].split()[0])
            # Alibaba also resells other labs' models, which model-prices does not track.
            if not TRACKED_MODELS["alibaba"].search(model):
                continue
            # Since 2026-12-07 a model can also have a Global row in the Singapore tab, priced
            # apart; models.dev's Alibaba is the International deployment.
            if "Service Deployment Scope" in titles:
                scope = row[titles.index("Service Deployment Scope")]
                if scope == "Global":
                    continue
                if scope != "International":
                    raise ValueError(f"alibaba: {model} has a {scope!r} deployment row; the page format changed")
            above = _alibaba_tier(row[tiers]) if tiers is not None else None
            prices = {("input", None): row[inputs[0]],
                      ("output", None): next((row[index] for index in outputs
                                              if _price(row[index]) is not None), "")}
            thinking = [index for index in outputs if detail[index].startswith("Thinking mode")]
            if len(outputs) == 2 and len(thinking) == 1:
                prices["output", "thinking"] = row[thinking[0]]
            for (field, mode), cell in prices.items():
                value = None if "Busy hours" in cell or "Off-peak" in cell else _price(cell)
                # A list price "(20% off for a limited time)" is charged at the discount; a
                # night and daytime discount depends on the hour and is not modeled.
                # Since 2026-12-09 also "(limited-time 20% discount)".
                discount = re.search(r"Limited-time (\d+)% off|(\d+)% off for a limited time"
                                     r"|[Ll]imited-time (\d+)% discount", cell)
                if "night" in cell.lower():
                    value = None
                elif value is not None and discount:
                    value = round(value * (100 - int(next(filter(None, discount.groups())))) / 100, 6)
                if value is not None:
                    found.append(Observed("alibaba", model, field, value, above=above,
                                          mode=mode))
    implicit, explicit = parse_alibaba_cache(get(ALIBABA_CACHE))
    # The cache rules are checked on Alibaba's own Qwen models: for models it resells, its
    # pages disagree, such as Qwen Cloud's $0.26 cache read for glm-5.1, 18.57% of input.
    for item in [item for item in found if item.field == "input" and item.model.startswith("qwen")]:
        # A model without implicit caching has only explicit hits, priced as its cache reads.
        shares = {"cache_read": 0.2 if item.model in implicit else 0.1}
        if item.model in implicit and item.model in explicit:
            shares["cache_read_explicit"] = 0.1
        if item.model in explicit:
            shares["cache_write"] = 1.25
        if item.model in implicit | explicit:
            found += [replace(item, field=field, value=round(item.value * share, 6))
                      for field, share in shares.items()]
    return found


def parse_minimax(text: str, today: datetime) -> list[Observed]:
    """Read MiniMax's pay-as-you-go text model prices. The Priority tab or table prices a
    faster service tier, which model-prices does not model, so it is skipped. A struck-out price
    is the list price before a discount; the price after it is charged."""
    columns = {"Input": "input", "Output": "output", "Prompt caching Read": "cache_read",
               "Prompt caching Write": "cache_write"}
    text = re.sub(r'<Tab title="Priority[^"]*">.*?</Tab>', "", text, flags=re.S)
    # The page also labels the Priority table with a bold "**Priority**" line instead.
    text = re.sub(r"^\*\*Priority\*\*[^\n]*\n\s*\n(?:\|[^\n]*\n)+", "", text, flags=re.M)
    found = []
    for _, header, rows in _markdown_tables(text):
        # Header cells can be bold and carry the unit: "**Input** \\$ / M tokens".
        header = [re.sub(r"\*\*|\\?\$\s*/\s*M tokens", "", cell).strip() for cell in header]
        if header[:2] != ["Model", "Input"]:
            continue
        for row in rows:
            name = re.match(r"\*\*([^*]+)\*\*(.*)", row[0])
            # A "US Hosting (by partners)" row, since 2026-12-17, prices the model's US endpoint,
            # a regional factor data/corrections.toml gives.
            if name is None or "US Hosting" in name.group(2):
                continue
            tier = re.search(r">\s*([0-9]+)k input tokens", name.group(2))
            for title, field in columns.items():
                if title not in header:
                    continue
                amounts = re.findall(r"\$\s*([0-9]+(?:\.[0-9]+)?)", row[header.index(title)].replace("\\$", "$"))
                if amounts:
                    found.append(Observed("minimax", name.group(1), field, float(amounts[-1]),
                                          above=int(tier.group(1)) * 1000 if tier else None))
    return found


def parse_perplexity(text: str, today: datetime) -> list[Observed]:
    """Read Perplexity's own models from the Perplexity section of its Agent API model
    list, a tab or a bold heading, where `perplexity/sonar` is Sonar; the other sections
    resell other labs' models, some as `perplexity/` ids. Tool fees,
    such as web search calls, are not modeled. Since 2026-10-30 the page's Markdown writes
    a tab as a "> [tab] Perplexity" quote block."""
    tab = (re.search(r'<Tab title="Perplexity">(.*?)</Tab>', text, re.S)
           or re.search(r"^\*\*Perplexity\*\*\n(.*?)(?=^\*\*|^## )", text, re.M | re.S)
           or re.search(r"^> \[tab\] Perplexity\n(.*?)(?=^> \[tab\]|^## )", text, re.M | re.S))
    found = []
    for model, *prices in re.findall(
            r"^[\s>]*\| `perplexity/([a-z0-9.-]+)` \| ([0-9.]+) \| ([0-9.]+) \| ([0-9.]+|—) \|",
            tab.group(1) if tab else "", re.M):
        found += [Observed("perplexity", model, field, float(price))
                  for field, price in zip(("input", "output", "cache_read"), prices)
                  if price != "—"]
    return found


# The realtime voice table states its unit, USD per 1M tokens, above it rather than per row.
_STEPFUN_VOICE = ["Model ID", "Input Price (Cache Miss)", "Input Price (Cache Hit)", "Output Price", "Status"]


def parse_stepfun(text: str, today: datetime) -> list[Observed]:
    """Read token prices from StepFun's global pricing tables, and from its realtime voice
    table, whose header names its columns differently."""
    columns = {"Input (cache miss)": "input", "Input (cache hit)": "cache_read", "Output": "output",
               "Input Price (Cache Miss)": "input", "Input Price (Cache Hit)": "cache_read",
               "Output Price": "output"}
    found, layouts = [], set()
    for headings, header, rows in _markdown_tables(text):
        voice = (header == _STEPFUN_VOICE
                 and headings.get(3) == "Realtime Voice & Voice Chat (Billed by Token)")
        if not voice and (header[:2] != ["Model", "Billing unit"]
                          or not {"Input (cache miss)", "Input (cache hit)", "Output"} <= set(header)):
            continue
        layouts.add(voice)
        for row in rows:
            if not voice and row[header.index("Billing unit")] != "1M tokens":
                continue
            model = row[0].strip("`")
            for title, field in columns.items():
                value = _price(row[header.index(title)]) if title in header else None
                if value is not None:
                    found.append(Observed("stepfun-ai", model, field, value))
    if layouts != {True, False}:
        raise ValueError("stepfun-ai: the token price tables or the realtime voice table is missing; "
                         "the page format changed")
    return found


def parse_arcee(text: str, today: datetime) -> list[Observed]:
    """Read text model prices from Arcee's pricing page, which lists its own and resold
    models under their Arcee ids."""
    columns = {"Input": "input", "Output": "output", "Cached Input": "cache_read"}
    found = []
    for table in re.findall(r"<table.*?</table>", text, re.S):
        header, rows = _mdx_grid(table)
        titles = header[0] if header else []
        if titles[:1] != ["Model Name"]:
            continue
        for row in rows:
            for title, field in columns.items():
                value = _price(row[titles.index(title)]) if title in titles else None
                if value is not None:
                    found.append(Observed("arcee", row[0], field, value))
    return found


def parse_thinkingmachines(text: str, today: datetime) -> list[Observed]:
    """Read Tinker's sampling prices for Thinking Machines' own models: prefill is input, with
    its cached price, and sample is output. A struck-out list price is followed by the
    discounted price charged."""
    found = []
    for _, header, rows in _markdown_tables(text):
        if "Tinker ID" not in header or "Sample" not in header:
            continue
        prefill = next(title for title in header if title.startswith("Prefill"))
        for row in rows:
            model = row[header.index("Tinker ID")]
            # Tinker also serves other labs' models, which model-prices does not track.
            if not model.startswith("thinkingmachines/"):
                continue
            cell = re.sub(r"~~[^~]*~~", "", row[header.index(prefill)]).replace("\\$", "$")
            cached = re.search(r"\$([0-9.]+) \(cached\)", cell)
            uncached = re.search(r"\$([0-9.]+)(?! \(cached\))", cell)
            sample = re.findall(r"\$([0-9.]+)", re.sub(r"~~[^~]*~~", "", row[header.index("Sample")]))
            for field, match in (("input", uncached), ("cache_read", cached)):
                if match:
                    found.append(Observed("thinkingmachines", model, field, float(match.group(1))))
            if sample:
                found.append(Observed("thinkingmachines", model, "output", float(sample[-1])))
    return found


def _display_id(provider: str, name: str) -> str:
    """The model id a display name denotes: its slug, such as command-a-plus for
    "Command A+", or the newest id that adds a date or version to the slug, such as
    command-a-plus-05-2026."""
    slug = re.sub(r"[\s_]+", "-", name.strip().lower().replace("+", "-plus")).replace("--", "-")
    ids = _ids(provider)[0]
    # Some labs join a trailing version to the name, such as solar-pro4 for "Solar Pro 4".
    for candidate in (slug, re.sub(r"-(\d+(?:\.\d+)?)$", r"\1", slug)):
        if candidate in ids:
            return ids[candidate]
    dated = [key for key in ids if re.fullmatch(re.escape(slug) + r"-(\d{2})-(\d{4})", key)]
    if dated:
        return ids[max(dated, key=lambda key: (key[-4:], key[-7:-5]))]
    versions = [key for key in ids if re.fullmatch(re.escape(slug) + r"-\d+(-\d+)?", key)]
    return ids[versions[0]] if len(versions) == 1 else slug


def parse_cohere(text: str, today: datetime) -> list[Observed]:
    """Read model prices from the content data Cohere's pricing page embeds, which names
    models for display. A card marked Free, such as an open-weights model's, states no API
    price and is skipped."""
    found = []
    data = text.replace('\\"', '"')
    for record in re.finditer(r'"_type":"model".*?"modelName":"([^"]+)","per":"([^"]*)"', data):
        if record.group(2) == "Free":
            continue
        pricing = re.search(r'"pricings":\[\{[^]]*?"inputPrice":([0-9.]+)[^]]*?"outputPrice":([0-9.]+)',
                            data[record.end():record.end() + 4000])
        following = data.find('"_type":"model"', record.end())
        if pricing is None or (following != -1 and record.end() + pricing.start() > following):
            continue
        model = _display_id("cohere", record.group(1))
        found += [Observed("cohere", model, "input", float(pricing.group(1))),
                  Observed("cohere", model, "output", float(pricing.group(2)))]
    return found


def parse_sakana(text: str, today: datetime) -> list[Observed]:
    """Read Sakana AI's pay-as-you-go tables, each under a heading naming its model. A
    column is the standard price, a long-context tier such as "Input context 272K or
    above", or an announced price, such as "From Dec 1, 2026, 10:00 JST", which replaces
    the "Current" column from that time and is checked at its start until then. A column
    titled with a versioned model id, such as Fugu Max's "fugu-max-v2.0" and "fugu-max-v1.0"
    since 2026-12-15, prices that version."""
    fields = {"Input": "input", "Output": "output", "Cached input": "cache_read"}
    found = []
    for table in re.finditer(r"<table.*?</table>", text, re.S):
        headings = re.findall(r"<h[1-4][^>]*>(.*?)</h[1-4]>", text[:table.start()], re.S)
        header, rows = _mdx_grid(table.group(0))
        titles = header[0] if header else []
        if not headings or titles[:1] != ["Token type"]:
            continue
        name = _mdx_cell(headings[-1])
        model = _display_id("sakana", re.sub(r"-v\d+(\.\d+)?$", "", name))
        columns = []
        for title in titles[1:]:
            tier = re.fullmatch(r"(?:Context > ?|Input context )([0-9]+)K(?: or above)?", title)
            start = re.fullmatch(r"From ([A-Z][a-z]{2} [0-9]{1,2}, [0-9]{4}, [0-9]{2}:[0-9]{2}) JST",
                                 title)
            if start:
                at = (datetime.strptime(start.group(1), "%b %d, %Y, %H:%M")
                      - timedelta(hours=9)).replace(tzinfo=timezone.utc)
                columns.append((title, None, None if at <= today else
                                at.isoformat().replace("+00:00", "Z"), model))
            elif tier:
                columns.append((title, int(tier.group(1)) * 1000, None, model))
            elif title in {"Price", "Standard price", "Current"} or re.fullmatch(
                    r"Input context below [0-9]+K", title):
                columns.append((title, None, None, model))
            elif re.fullmatch(r"[a-z0-9][a-z0-9-]*-v[0-9]+(\.[0-9]+)?", title):
                columns.append((title, None, None, _display_id("sakana", title)))
            else:
                raise ValueError(f"sakana: unknown price column {title!r} for {name}")
        # Once an announced price starts, the "Current" column it replaces is stale.
        if any(title.startswith("From ") and at is None for title, _, at, _ in columns):
            columns = [column for column in columns if column[0] != "Current"]
        for row in rows:
            field = fields.get(row[0])
            for title, above, at, priced in columns:
                value = _price(row[titles.index(title)])
                if field and value is not None:
                    found.append(Observed("sakana", priced, field, value, above=above, at=at))
    return found


def parse_ai21(text: str, today: datetime) -> list[Observed]:
    """Read Jamba prices, which AI21's pricing page states in prose."""
    found = []
    for name, prompt, completion in re.findall(
            r"\| (Jamba [A-Za-z0-9 .]+?) \|[^$]*?\$([0-9.]+) / 1M input tokens \| \$([0-9.]+) / 1M output tokens",
            _html_text(text)):
        model = _display_id("ai21", name)
        found += [Observed("ai21", model, "input", float(prompt)),
                  Observed("ai21", model, "output", float(completion))]
    return found


def parse_inception(text: str, today: datetime) -> list[Observed]:
    """Read Inception's models table; a struck-out list price is followed by the price
    charged."""
    columns = {"Input Price (1M Tokens)": "input", "Cached Input Price (1M Tokens)": "cache_read",
               "Output Price (1M Tokens)": "output"}
    found = []
    for _, header, rows in _markdown_tables(text):
        if header[:1] != ["Model"] or not set(columns) <= set(header):
            continue
        for row in rows:
            model = _display_id("inception", row[0].strip("*"))
            for title, field in columns.items():
                amounts = re.findall(r"\$([0-9.]+)", re.sub(r"~~[^~]*~~", "", row[header.index(title)].replace("\\$", "$")))
                if amounts:
                    found.append(Observed("inception", model, field, float(amounts[-1])))
    return found


# A promotional window: its start, its end unless it runs on, and its prices or "free".
_UPSTAGE_WINDOW = re.compile(
    r"(\d{4}-\d\d-\d\dT[\d:]+Z) \| (?:(\d{4}-\d\d-\d\dT[\d:]+Z) \| )?"
    r"(free|input=([0-9.]+) \| cached=([0-9.]+) \| output=([0-9.]+))")


def parse_upstage(text: str, today: datetime) -> list[Observed]:
    """Read Upstage's LLM price cards: a list price, and dated promotional windows whose
    prices apply instead within them; the last can run on without an end, as Solar Mini
    4.5's "2027-01-07" price does. Each later window start or end is also given as the
    price announced from then, so the change is scheduled before it happens."""
    found = []
    card = re.compile(
        r"((?:Solar|Syn) [^|]+?) \|(?: New \|)? [^|]+ \|(?: \* End of service[^|]* \|)? "
        r"Input \| ([0-9.]+) \| 1M tokens \| Input\(Cached\) \| ([0-9.]+) \| 1M tokens \| "
        r"Output \| ([0-9.]+) \| 1M tokens(.*)")
    # One chunk per card, so each card's promotional windows stay with it.
    chunks = re.split(r"\| (?=(?:Solar|Syn) )", _html_text(text))
    cards = (match.groups() for match in map(card.match, chunks) if match)
    for name, prompt, cached, completion, windows in cards:
        listed = {"input": float(prompt), "cache_read": float(cached), "output": float(completion)}
        spans = [(_parse_time(start), _parse_time(end) if end else None,
                  {field: 0.0 for field in listed} if kind == "free" else
                  {"input": float(w_in), "cache_read": float(w_cached), "output": float(w_out)})
                 for start, end, kind, w_in, w_cached, w_out in _UPSTAGE_WINDOW.findall(windows)]

        def at(moment: datetime) -> dict[str, float]:
            return next((prices for start, end, prices in spans
                         if start <= moment and (end is None or moment < end)), listed)

        model = _display_id("upstage", name)
        found += [Observed("upstage", model, field, value) for field, value in at(today).items()]
        changes = sorted({moment for start, end, _ in spans for moment in (start, end)
                          if moment is not None and moment > today})
        found += [Observed("upstage", model, field, value,
                           at=moment.isoformat().replace("+00:00", "Z"))
                  for moment in changes for field, value in at(moment).items()]
    return found


def parse_xiaomi(text: str, today: datetime) -> list[Observed]:
    """Read Xiaomi MiMo's overseas real-time API prices; batch prices are not modeled. A
    cell can name several models that share its prices."""
    columns = {"Input (Cache Miss)": "input", "Input (Cache Hit)": "cache_read", "Output": "output"}
    start = text.find("### Overseas Pricing")
    found = []
    for table in re.findall(r"<table.*?</table>", text[start:] if start >= 0 else "", re.S):
        header, rows = _mdx_grid(table)
        titles = [title.strip("* ") for title in header[0]] if header else []
        if "Model Name" not in titles or not set(columns) <= set(titles):
            continue
        for row in rows:
            if titles[0] == "Inference Type" and "Real-time" not in row[0]:
                continue
            for model in re.findall(r"`([^`]+)`", row[titles.index("Model Name")]):
                for title, field in columns.items():
                    value = _price(row[titles.index(title)])
                    if value is not None:
                        found.append(Observed("xiaomi", model.strip(), field, value))
    return found


META_SITE = "https://dev.meta.ai"


# The Muse pages title each price column one of two ways, in an order that varies by page.
_META_COLUMNS = {"Input (Mtok)": "input", "Mtok input": "input",
                 "Cached input (Mtok)": "cache_read", "Mtok cached input (Mtok)": "cache_read",
                 # Since 2026-12-08 Muse Ember's grid writes it without the trailing "(Mtok)".
                 "Mtok cached input": "cache_read",
                 "Output (Mtok)": "output", "Mtok output": "output"}


def _meta_per_unit(page: str) -> bool:
    """Whether a model page's pricing grid gives every price per unit, "$0.08/sec": its
    titles run from "Model" to the first model id, then each row is a model id and a cell
    per title."""
    cells = page.split("| Models and pricing | Model | ", 1)[-1].split(" | ")
    titles = list(itertools.takewhile(lambda cell: not cell.startswith("muse-"), cells))
    prices = []
    rest = cells[len(titles):]
    while rest and rest[0].startswith("muse-"):
        prices += rest[1:len(titles) + 1]
        rest = rest[len(titles) + 1:]
    return bool(prices) and all(re.fullmatch(r"\$[0-9.]+/[a-z]+", cell) for cell in prices)


def parse_meta(text: str, today: datetime, get: Callable[[str], str]) -> list[Observed]:
    """Read the "Models and pricing" grid on each Muse model page the Meta developer site
    links: model id, a description, context window, then input, cached input, and output in
    the order the header names them. A description such as ">200k context" is the tier above
    200K tokens. A model sold only through a Muse Code subscription, such as
    muse-wonder-full-1.0, lists "-" and gives no price, and a grid that prices each model
    per image is skipped."""
    titles = "|".join(re.escape(title) for title in _META_COLUMNS)
    found = []
    # The site writes model links with or without a trailing slash.
    for path in sorted({f"{path}/" for path in re.findall(r'href="(/models/muse-[a-z0-9-]+)/?"', text)}):
        page = _html_text(get(META_SITE + path))
        if "| Models and pricing |" not in page:
            continue
        # A grid that prices each model per item or per second, as Muse Image 2's
        # "$0.01/image" and Muse Video 2's "$0.08/sec" since 2026-12-17, has no per-token price.
        if _meta_per_unit(page):
            continue
        header = re.search(rf"\| Models and pricing \| Model \| Context window(?: \(Mtok\))? \| "
                           rf"({titles}) \| ({titles}) \| ({titles}) \|", page)
        fields = [_META_COLUMNS[title] for title in header.groups()] if header else []
        if sorted(fields) != ["cache_read", "input", "output"]:
            raise ValueError(f"meta: the pricing grid on {path} has columns it does not read; "
                             "the page format changed")
        # A row may leave out the description, as Muse Ember's does since 2026-12-08.
        for model, description, *prices in re.findall(
                r"\| (muse-[a-z0-9.-]+) \|(?: ([^|$]+) \|)? [^|$]+ \| \$([0-9.]+) \| \$([0-9.]+) \| \$([0-9.]+)",
                page):
            tier = re.fullmatch(r"([<>])([0-9]+)k context", description.strip())
            above = int(tier.group(2)) * 1000 if tier and tier.group(1) == ">" else None
            found += [Observed("meta", model, field, float(price), above=above)
                      for field, price in zip(fields, prices)]
    return found


BEDROCK_PRICES = ("https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrock/USD/current/"
                  "bedrock.json")
_BEDROCK_REGION = "US East (N. Virginia)"
_BEDROCK_FIELDS = {"Price per 1M input tokens": "input",
                   "Price per 1M input tokens (cache read)": "cache_read",
                   "Price per 1M output tokens": "output"}


def parse_bedrock(text: str, today: datetime, get: Callable[[str], str]) -> list[Observed]:
    """Read Amazon Nova's on-demand prices on Amazon Bedrock, in US East (N. Virginia).

    The pricing page's tables are templates whose cells name a price in AWS's published
    price data. A table under "Global Cross-region Inference" prices the global. ids, and
    one under "Geo Cross-region inference and in-region" the unprefixed and us. ids. A
    separate table adds cache-read prices, which apply to whichever of those routes its
    input price matches.
    """
    prices = json.loads(get(BEDROCK_PRICES))["regions"][_BEDROCK_REGION]
    routes = {"Global Cross-region Inference": ("global.",),
              "Geo Cross-region inference and in-region": ("", "us.")}
    standard: dict[tuple[str, str], dict[str, float]] = {}
    cached: dict[str, dict[str, float]] = {}
    for match in re.finditer(r'data-pricing-markup="([^"]*)"', text):
        table = re.sub(r"(\s*\|\s*)+", " | ",
                       re.sub(r"<[^>]+>", " | ", html.unescape(match.group(1))))
        if "Amazon Nova" not in table:
            continue
        titles = [title.strip() for title in
                  re.findall(r"Price per 1M [a-z ]+(?:\([a-z ]+\))?", table)]
        if not titles or not set(titles) <= set(_BEDROCK_FIELDS):
            continue
        before = text[:match.start()]
        route = max(routes, key=before.rfind)
        on_demand = "| On Demand Inference |" in table
        if not on_demand and ("| Standard Tier |" not in table or before.rfind(route) < 0):
            continue
        rows = (re.match(r"(?:([0-9.]+) )?([A-Za-z]+) \|((?: \{priceOf![^}]+\} \|?)+)", row)
                for row in table.split("| Amazon Nova ")[1:])
        for version, family, cells in (row.groups() for row in rows if row):
            slug = f"nova-{version.removesuffix('.0') + '-' if version else ''}{family.lower()}"
            values = {}
            for title, (code, scale) in zip(titles, re.findall(
                    r"\{priceOf!bedrock/bedrock!([^!}]+)!\*!(\d+)", cells)):
                if code in prices:
                    values[_BEDROCK_FIELDS[title]] = round(float(prices[code]["price"]) * int(scale), 10)
            if on_demand:
                cached[slug] = values
            else:
                standard[(route, slug)] = values
    found = []
    for (route, slug), values in standard.items():
        extra = cached.get(slug, {})
        if "cache_read" in extra and extra.get("input") == values.get("input"):
            values = {**values, "cache_read": extra["cache_read"]}
        for prefix in routes[route]:
            found += [Observed("amazon-bedrock", f"{prefix}amazon.{slug}-v1:0", field, value)
                      for field, value in values.items()]
    return found


MISTRAL_DOCS = "https://docs.mistral.ai"


def _mistral_ids(page: str, slug: str) -> list[str]:
    """Every API name a Mistral docs model page lists for its own model, such as
    ["codestral-2508", "codestral-latest"] for the page /models/codestral. The page embeds a
    record for each model it mentions, and the page's own is the one whose slug is its path."""
    page = page.replace('\\"', '"')
    start = page.find(f'"slug":"{slug}"')
    ids = re.search(r'"modelIds":\[((?:"[a-z0-9.-]+",?)*)\]', page[start:]) if start >= 0 else None
    following = page.find('{"id":', start)
    if ids is None or (following != -1 and start + ids.start() > following):
        raise ValueError(f"mistral: no model ids for {slug} on its docs page; the page format changed")
    return re.findall(r'"([a-z0-9.-]+)"', ids.group(1))


def parse_mistral(text: str, today: datetime, get: Callable[[str], str]) -> list[Observed]:
    """Read token prices from Mistral's API pricing tables. Rows name models by display
    name and link to a docs page that gives the API id. A sale price is the price charged."""
    columns = {"Input": "input", "Cached input": "cache_read", "Output": "output"}
    found = []
    for match in re.finditer(r"<table.*?</table>", text, re.S):
        table = match.group(0)
        # A table whose label prices another unit, such as OCR's "Prices /1000 Pages",
        # holds no token prices.
        unit = re.search(r"Prices\s*/\s*([A-Za-z0-9 ]+?)\s*<",
                         re.sub(r"<(?!/?table)[^>]+>", "<", text[match.end():match.end() + 600]))
        if unit and unit.group(1) != "M Tokens":
            continue
        header, rows = _mdx_grid(table)
        titles = header[0] if header else []
        if titles[:1] != ["Model"] or not set(columns) <= set(titles):
            continue
        body = re.search(r"<tbody[^>]*>(.*?)</tbody>", table, re.S)
        for row_html, row in zip(re.findall(r"<tr[^>]*>(.*?)</tr>", body.group(1), re.S), rows):
            # Cells priced per page, minute, or character are not token prices, though an
            # audio model's row can price its output in tokens.
            cells = {title: row[titles.index(title)] for title in columns
                     if not re.search(r"/\s*(1000 Pages|Min|M Chars)", row[titles.index(title)])}
            # Since 2026-11-24 the page writes the link with two leading slashes, "//models/...".
            link = re.search(r'href="/+(models/[^"]+)"', row_html)
            # Self-hosted open-weight models have no API price, and their docs pages list
            # no API names.
            if link is None or not any("$" in cell or cell == "Free" for cell in cells.values()):
                continue
            models = _mistral_ids(get(f"{MISTRAL_DOCS}/{link.group(1)}"), link.group(1).rsplit("/", 1)[-1])
            for title, field in columns.items():
                cell = cells.get(title, "")
                amounts = re.findall(r"\$\s*([0-9]+(?:\.[0-9]+)?)", cell)
                value = float(amounts[-1]) if amounts else (0.0 if cell == "Free" else None)
                if value is not None:
                    found.extend(Observed("mistral", model, field, value) for model in models)
    return found


_GOOGLE_DATE = r"([A-Z][a-z]+ [0-9]{1,2}, [0-9]{4})"


_GOOGLE_MODALITIES = {"text": "text", "thinking": "text", "image": "image", "images": "image",
                      "audio": "audio", "video": "video"}


def _without_per_minute(cell: str) -> str:
    """A Paid Tier cell without the per-minute alternative between an amount and its
    modality, "$3.00 or $0.005/min (audio)", or an approximate one, "$1.00 or ~$0.015/min
    (image/video at 1 FPS)", so each amount stays next to its own modality."""
    return re.sub(r"\s+or\s+~?\$[0-9]+(?:\.[0-9]+)?/min", "", cell)


def _google_modalities(qualifier: str) -> set[str]:
    """The modalities an amount's qualifier names, such as "(text / image)", as written; a
    label can end with how they are sampled, as "(image/video at 1 FPS)"."""
    listed = re.search(r"\(([a-z /]+?)(?:\s+at\s+[^)]*)?\)", qualifier)
    return set(re.split(r"\s*/\s*|\s+and\s+", listed.group(1))) if listed else set()


def _google_by_modality(cell: str, today: datetime) -> list[tuple[str, float, int | None]]:
    """The price a Paid Tier cell states for each modality it names, in effect today, as
    (modality, price, tier size): "$0.75 (text) $3.00 or $0.005/min (audio)" gives text and
    audio prices. Amounts per item or per hour are left out."""
    cell = _without_per_minute(cell.replace("\\<", "<").replace("\\>", ">"))
    found = []
    for amount, qualifier in re.findall(r"\$([0-9]+(?:\.[0-9]+)?)([^$]*)", cell):
        # A label with a footnote mark prices an item, as in Gemini 3 Pro Image's batch
        # "$0.0006 (image)^*^", whose footnote gives the price per image.
        if ("per hour" in qualifier or re.match(r"\s*per\b", qualifier)
                or re.match(r"\s*\([a-z /]+\)\^", qualifier)):
            continue
        until = re.search(r"through " + _GOOGLE_DATE, qualifier)
        start = re.search(r"starting " + _GOOGLE_DATE, qualifier)
        if until and today.date() > datetime.strptime(until.group(1), "%B %d, %Y").date():
            continue
        if start and today.date() < datetime.strptime(start.group(1), "%B %d, %Y").date():
            continue
        above = re.search(r"prompts\s*>\s*([0-9]+)k", qualifier)
        found += [(_GOOGLE_MODALITIES[name], float(amount), int(above.group(1)) * 1000 if above else None)
                  for name in sorted(_google_modalities(qualifier)) if name in _GOOGLE_MODALITIES]
    return list(dict.fromkeys(found))


def _google_price(cell: str, today: datetime,
                  field: str = "input") -> list[tuple[float, int | None]]:
    """Return (price, tier size) pairs in effect today from a Paid Tier cell.

    Each dollar amount is read with the qualifier text that follows it: a date range,
    a modality list such as "(text / image)", or a prompt-size tier such as "prompts > 200k".
    The text price applies, as it does in models.dev, except that an output cell listing
    generated images or video gives that price, since image and video generation models
    output almost only those tokens, and a cell without a text price gives its one price,
    such as a speech model's audio output. An output cell that prices its images or video
    only per item, as batch tables do, gives no price.
    """
    cell = cell.replace("\\<", "<").replace("\\>", ">")
    cell = _without_per_minute(cell)
    entries = []
    per_item = False
    for amount, qualifier in re.findall(r"\$([0-9]+(?:\.[0-9]+)?)([^$]*)", cell):
        if "per hour" in qualifier or re.match(r"\s*per\b", qualifier):
            per_item = per_item or bool(re.search(r"\b(image|video)", qualifier))
            continue
        until = re.search(r"through " + _GOOGLE_DATE, qualifier)
        start = re.search(r"starting " + _GOOGLE_DATE, qualifier)
        if until and today.date() > datetime.strptime(until.group(1), "%B %d, %Y").date():
            continue
        if start and today.date() < datetime.strptime(start.group(1), "%B %d, %Y").date():
            continue
        modalities = _google_modalities(qualifier) or {"text"}
        above = re.search(r"prompts\s*>\s*([0-9]+)k", qualifier)
        entries.append((float(amount), int(above.group(1)) * 1000 if above else None,
                        modalities))
    media = [entry for entry in entries if entry[2] & {"images", "video"}]
    if field == "output" and per_item and not media:
        return []
    for wanted in ({"images", "video"} if field == "output" else set(), {"text"}):
        chosen = [(amount, above) for amount, above, modalities in entries
                  if modalities & wanted]
        if chosen:
            return chosen
    if len({frozenset(modalities) for *_, modalities in entries}) == 1:
        return [(amount, above) for amount, above, _ in entries]
    return []


def _google_ids(text: str) -> dict[str, list[str]]:
    """The API ids each pricing section names under its heading, such as
    "*[`gemini-3.8-flash-tts`](...)*", which can continue over several lines, by heading."""
    ids = {}
    for heading, body in re.findall(r"^## (.+?)\s*(?:\{%[^\n]*%\}|\{#[^}\n]*\})?\n(.*?)(?=^## |\Z)", text,
                                    re.M | re.S):
        names = re.search(r"^\s*\*\[`.*?\)\*", body, re.M | re.S)
        if names:
            ids[heading] = re.findall(r"\[`([a-z0-9.-]+)`\]", names.group(0))
    return ids


def parse_google(text: str, today: datetime) -> list[Observed]:
    """Read each section's tables by tab. A Flex or Priority tab whose output cell prices
    images only per image, as Gemini 2.5 Flash Image's does, is left out for its models: its
    token output price is unstated, and the tier would otherwise take the Standard one."""
    rows = {"Input price": "input", "Output price": "output", "Context caching price": "cache_read"}
    ids = _google_ids(text)
    found = []
    unpriced: set[tuple[str, str]] = set()
    for headings, header, table in _markdoc_tables(text):
        # A section with one table, such as a Live model's, gives it outside any tab.
        heading, tab = headings.get(2, ""), headings.get(3, "Standard")
        modes = {"Standard": None, "Batch": "batch", "Flex": "flex", "Priority": "priority"}
        if (not heading.startswith("Gemini") or tab not in modes
                or header[-1] != "Paid Tier, per 1M tokens in USD"):
            continue
        mode = modes[tab]
        # A section names the API ids it prices, one or several, under its heading.
        if heading not in ids:
            raise ValueError(f"google: no API ids under {heading!r}; the page format changed")
        for row in table:
            # Grounding with Google Search is a tool fee: per grounded prompt on Gemini 2.5,
            # per search query on Gemini 3 and later, which the row calls requests.
            grounding = re.search(r"\$([0-9]+(?:\.[0-9]+)?) (?:per|/) 1,000 (requests|grounded prompts)",
                                  row[-1]) if row[0].startswith("Grounding with Google Search") else None
            if grounding and mode is None:
                tool = "web_search_prompt" if grounding.group(2) == "grounded prompts" else "web_search"
                found.extend(Observed("google", model, f"tool:{tool}", float(grounding.group(1)))
                             for model in ids[heading])
            field = next((value for key, value in rows.items() if row[0].startswith(key)), None)
            if field is None:
                continue
            prices = _google_price(row[-1], today, field)
            if (field == "output" and mode in {"flex", "priority"} and not prices
                    and re.search(r"\$[0-9.]+ per (?:image|video)", row[-1])):
                unpriced.update((model, mode) for model in ids[heading])
            for value, above in prices:
                found.extend(Observed("google", model, field, value, above=above, mode=mode)
                             for model in ids[heading])
            for modality, value, above in _google_by_modality(row[-1], today):
                found.extend(Observed("google", model, field, value, above=above, mode=mode,
                                      modality=modality) for model in ids[heading])
            # An announced price is checked at its start, against the scheduled entry the
            # history gives it: "$4.00 starting December 1, 2026".
            for start in re.findall(r"starting " + _GOOGLE_DATE, row[-1]):
                at = datetime.strptime(start, "%B %d, %Y").replace(tzinfo=timezone.utc)
                if at > today:
                    found.extend(Observed("google", model, field, value, above=above,
                                          at=at.isoformat().replace("+00:00", "Z"), mode=mode)
                                 for value, above in _google_price(row[-1], at, field)
                                 for model in ids[heading])
                found.extend(Observed("google", model, field, value, above=above, mode=mode,
                                      at=at.isoformat().replace("+00:00", "Z"), modality=modality)
                             for modality, value, above in _google_by_modality(row[-1], at)
                             for model in ids[heading])
    # A deprecated model whose requests route to another from a date is billed at that model's
    # rates from then, grounding included, as its section says, whatever its own table still
    # lists. Before the date, those rates are its announced prices from then.
    for start, source, target in _google_routes(text):
        if start <= today:
            found = [entry for entry in found if entry.model != source] + [
                replace(entry, model=source) for entry in found if entry.model == target]
        else:
            when = start.isoformat().replace("+00:00", "Z")
            found += [replace(entry, model=source, at=entry.at or when)
                      for entry in parse_google(text, start) if entry.model == target]
    return [entry for entry in found if (entry.model, entry.mode) not in unpriced]


def _google_routes(text: str) -> list[tuple[datetime, str, str]]:
    """Each routing notice on Google's pricing page, as (start, model routed, model it routes
    to), in either wording Google uses: "Effective December 1, 2026, all API requests to
    `gemini-2.5-pro` will automatically route to [Gemini 3.8 Flash (`gemini-3.8-flash`)](...)
    and be billed at ... rates", or, since 2026-12-03, a notice that "Effective December 15,
    2026, it will no longer be available to select in Google AI Studio. API requests to
    `gemini-4-argon` will automatically route to [...(`gemini-4-carbon`)](...) at [... rates]",
    whose section also says "Starting December 15, 2026, requests automatically route to" the
    same model. A notice may sit in a quoted callout, whose lines open with ">", as Argon's
    does since 2026-12-15. Any other wording, or a section that gives another date or model,
    fails."""
    flat = re.sub(r"\s+", " ", re.sub(r"^[ \t]*(?:>[ \t]?)+", "", text, flags=re.M))
    target = r"\[[^\]]*?`([a-z0-9.-]+)`[^\]]*\]\([^)]*\)"
    routes = re.findall(r"Effective " + _GOOGLE_DATE + r", all API requests to `([a-z0-9.-]+)` (?:will )?"
                        r"automatically route to " + target + r" and (?:be|are) billed at", flat)
    retired = re.findall(r"Effective " + _GOOGLE_DATE + r", it will no longer be available to select in "
                         r"Google AI Studio\. API requests to `([a-z0-9.-]+)` will automatically route to "
                         + target + r" at \[[^\]]+ rates\]", flat)
    confirmed = re.findall(r"Starting " + _GOOGLE_DATE + r", requests automatically route to "
                           r"\[[^\]]+\]\(/docs/pricing#([a-z0-9.-]+)\)", flat)
    if (len(routes) + len(retired) + len(confirmed) != flat.count("automatically route to")
            or sorted(confirmed) != sorted((start, to) for start, _, to in retired)):
        raise ValueError("google: a routing notice is worded in a way the reader does not know")
    return [(datetime.strptime(start, "%B %d, %Y").replace(tzinfo=timezone.utc), source, to)
            for start, source, to in routes + retired]


def _html_text(page: str) -> str:
    page = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
    text = html.unescape(re.sub(r"<[^>]+>", " | ", page)).replace("\u200b", "")
    return re.sub(r"(\s*\|\s*)+", " | ", re.sub(r"\s+", " ", text))


def _moments(provider: str, today: datetime) -> dict[str, str]:
    """The first upcoming hours that the provider's schedule treats as peak and off-peak."""
    found: dict[str, str] = {}
    moment = today.replace(minute=0, second=0, microsecond=0)
    for _ in range(24 * 60):
        moment += timedelta(hours=1)
        period = _period(provider, moment)
        label = {"peak": "PEAK", "off_peak": "OFF-PEAK"}.get(period[0] if period else "")
        if label and label not in found:
            found[label] = moment.isoformat().replace("+00:00", "Z")
        if len(found) == 2:
            return found
    raise ValueError(f"{provider}: no upcoming peak and off-peak hours in the schedule")


def parse_deepseek(page: str, today: datetime) -> list[Observed]:
    text = _html_text(page)
    names = re.search(r"\| MODEL \|(.*?)\| BASE URL", text)
    pricing = re.search(r"\| PRICING \|(.*?)\| Concurrency Limit", text)
    if not names or not pricing:
        return []
    models = [cell.strip() for cell in names.group(1).split("|")
              if re.fullmatch(r"deepseek-[a-z0-9.-]+", cell.strip())]
    moments = _moments("deepseek", today)
    found = []
    pattern = (r"1M (INPUT|OUTPUT) TOKENS \|(?: \((CACHE HIT|CACHE MISS)\) \|)?"
               r" (OFF-PEAK) \|((?: \$[0-9.]+ \|)+) (PEAK) \|((?: \$[0-9.]+ \|)+)")
    for match in re.finditer(pattern, pricing.group(1).strip() + " |"):
        kind, cache = match.group(1), match.group(2)
        field = {"CACHE HIT": "cache_read", "CACHE MISS": "input"}.get(cache, "output")
        for period, values in ((match.group(3), match.group(4)), (match.group(5), match.group(6))):
            prices = [float(value) for value in re.findall(r"\$([0-9.]+)", values)]
            for model, value in zip(models, prices):
                found.append(Observed("deepseek", model, field, value, at=moments[period],
                                      period=period))
    return found


# Pages that state time-of-day pricing terms, each compared verbatim with the wording in
# schedules.toml: {provider: {language: (url, pattern matching the terms)}}.
TERMS: dict[str, dict[str, tuple[str, str]]] = {
    "deepseek": {
        "en": ("https://api-docs.deepseek.com/quick_start/pricing/",
               r"Off-peak rates are half of the peak rates\. Peak hours are .*? in full\."),
        "zh": ("https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
               r"空闲时段价格为高峰时段价格的一半。.*?空闲时段。"),
    },
}


def peak_terms(provider: str, language: str, page: str) -> str:
    """The peak-hour terms a page states, verbatim."""
    url, pattern = TERMS[provider][language]
    match = re.search(pattern, _html_text(page))
    if match is None:
        raise ValueError(f"{provider}: no peak-hour terms found in {url}; the page format changed")
    return match.group(0)


def compare_terms(provider: str, language: str, page: str, today: datetime) -> Result:
    """Check that a page states the same peak-hour terms that schedules.toml records."""
    stated = peak_terms(provider, language, page)
    schedule = _schedule(provider, today)
    expected = (schedule or {}).get("terms", {}).get(language)
    return Result(provider, provider, f"peak_terms:{language}", None, None, stated,
                  expected, None, "ok" if stated == expected else "mismatch")


CALENDAR_WARNING_DAYS = 45


def check_calendars(providers: set[str], today: datetime) -> list[Result]:
    """Fail when a schedule's holiday calendar ends within CALENDAR_WARNING_DAYS."""
    config = _data()["schedules"]
    results = []
    for name in sorted({schedule["holidays"] for schedule in config.get("schedule", [])
                        if schedule["provider"] in providers and "holidays" in schedule}):
        ends = datetime.fromisoformat(config["holidays"][name]["covers_through"]).date()
        remaining = (ends - today.date()).days
        status = "ok" if remaining > CALENDAR_WARNING_DAYS else "mismatch"
        results.append(Result("holidays", name, "holiday_calendar", None, None,
                              f"covers through {ends}", f"{remaining} days left", None, status))
    return results


_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"]


def _clock(when: dict) -> tuple[tuple[tuple[str, str], ...], bool, str | None]:
    """A models.dev time-of-day condition as schedules.toml writes one: its UTC windows,
    whether it holds on weekdays only, and the holiday calendar it excludes."""
    windows: list[tuple[str, str]] = []
    weekdays, holidays = False, None
    for key, value in when.items():
        hours = [item.get("utc_hours") for item in value] if key == "all" else [
            value if key == "utc_hours" else None]
        if all(isinstance(bounds, dict) and set(bounds) <= {"gte", "lt"} for bounds in hours):
            bounds = {name: limit for item in hours for name, limit in item.items()}
            windows.append((bounds.get("gte", "00:00"), bounds.get("lt", "00:00")))
        elif key == "any":
            for item in value:
                found, *rest = _clock(item)
                if rest != [False, None]:
                    raise ValueError(f"unsupported time-of-day condition {when}")
                windows += found
        elif key == "utc_days" and value == {"in": _WEEKDAYS}:
            weekdays = True
        elif key == "not" and list(value) == ["holiday"] and list(value["holiday"]) == ["equals"]:
            holidays = value["holiday"]["equals"].lower()
        else:
            raise ValueError(f"unsupported time-of-day condition {when}")
    return tuple(sorted(windows)), weekdays, holidays


def _rule(windows, weekdays: bool, holidays: str | None, factor: float) -> str:
    days = " on weekdays" if weekdays else ""
    excluded = f" except {holidays} holidays" if holidays else ""
    return f"{factor:g}x in {', '.join('-'.join(window) for window in windows)} UTC{days}{excluded}"


def _time_of_day(provider: str, models: dict, today: datetime) -> list[Result]:
    """Compare models.dev's time-of-day multipliers with the schedule in effect today for
    each model."""
    results = []
    for model, rule in sorted(models.items()):
        schedule = _schedule(provider, today, model) or {}
        off_peak = schedule.get("off_peak_multiplier", {})
        for item in rule.get("multipliers", []):
            factor = item["factor"]
            # A factor keyed by modality is a text factor for these text models.
            if isinstance(factor, dict) and list(factor) == ["text"]:
                factor = factor["text"]
            try:
                stated = _rule(*_clock(item["when"]), factor)
            except (ValueError, TypeError) as error:
                stated = str(error)
            # A rise prices peak hours over recorded off-peak rates; a cut prices off-peak
            # hours under recorded standard rates.
            if isinstance(factor, (int, float)) and factor > 1 and "peak_hours_utc" in schedule:
                ours = _rule(tuple(map(tuple, sorted(schedule["peak_hours_utc"]))),
                             schedule.get("weekdays_only", False), schedule.get("holidays"),
                             schedule["peak_multiplier"])
            elif model in off_peak:
                ours = _rule(tuple(map(tuple, sorted(schedule["off_peak_hours_utc"]))),
                             False, None, off_peak[model])
            else:
                ours = None
            results.append(Result(provider, f"{provider}/{model}", "rule:time_of_day", None, None,
                                  stated, ours, None, "ok" if stated == ours else "mismatch"))
    # A provider-wide schedule needs models.dev's rule on the models it names, or on some model.
    schedule = _schedule(provider, today) or {}
    off_peak = schedule.get("off_peak_multiplier", {})
    for model in sorted(set(off_peak) - {model for model, rule in models.items()
                                         if rule.get("multipliers")}):
        results.append(Result(provider, f"{provider}/{model}", "rule:time_of_day", None, None,
                              "no time-of-day rule", "off-peak discount", None, "mismatch"))
    if "peak_hours_utc" in schedule and not any(rule.get("multipliers")
                                                 for rule in models.values()):
        results.append(Result(provider, provider, "rule:time_of_day", None, None,
                              "no time-of-day rule", "peak hours", None, "mismatch"))
    return results


def _minutes(lifetime: str) -> float:
    """A cache lifetime such as "5m" or "1h" in minutes."""
    number, unit = re.fullmatch(r"([0-9.]+)([mhd])", lifetime).groups()
    return float(number) * {"m": 1, "h": 60, "d": 1440}[unit]


def _cache_lifetimes(provider: str, models: dict, today: datetime) -> list[Result]:
    """Compare models.dev's longer-lived cache write prices, as multiples of input, with
    the one-hour cache write multiple model-prices charges."""
    results = []
    for model, rule in sorted(models.items()):
        writes = rule.get("cache_write", {})
        found = rates(f"{provider}/{model}", at=today, provider=provider)
        # The shortest lifetime is the cache write price, such as Anthropic's five minutes.
        for lifetime in sorted(writes, key=_minutes)[1:]:
            price = writes[lifetime]
            stated = round(price / rule["input"], 6)
            ours = found.cache_write_1h_multiple if found else None
            status = "ok" if ours is not None and abs(ours - stated) < 1e-9 else "mismatch"
            results.append(Result(provider, f"{provider}/{model}", f"rule:cache_write_{lifetime}",
                                  None, None, f"{stated:g}x input",
                                  f"{ours:g}x input" if ours is not None else None, None, status))
    return results


def compare_rules(rules: dict[str, dict], providers: set[str] | None,
                  today: datetime) -> list[Result]:
    """Compare the rules models.dev now records, as data/prices.json keeps them, with the
    ones model-prices applies from schedules.toml and cache_writes.toml."""
    scheduled = {item["provider"] for item in _data()["schedules"].get("schedule", [])}
    results = []
    for provider in sorted(set(rules) | scheduled):
        if providers is None or provider in providers:
            models = rules.get(provider, {})
            results += _time_of_day(provider, models, today)
            results += _cache_lifetimes(provider, models, today)
            results += [Result(provider, f"{provider}/{model}", "rule:regions", None, None,
                               f"{', '.join(rule['unpriced_regions'])} factors that differ by "
                               "modality", None, None, "mismatch")
                        for model, rule in sorted(models.items()) if "unpriced_regions" in rule]
    return results


def _ark_cell(cell: str) -> str:
    """A ModelArk docs table cell without Markdown emphasis, escapes, line breaks, or
    units, which BytePlus writes in English and Volcengine in Chinese, such as "元/M token"
    or, before November 2026, "元/百万token"."""
    text = re.sub(r"\*\*|<br>", " ", cell.replace("\\", ""))
    # Since 2026-12-07 Volcengine writes "输入<br>（非音频）" for "输入(非音频)", and since
    # 2026-12-08 "输入 非音频".
    text = re.sub(r"\s*（\s*", "(", text).replace("）", ")")
    text = re.sub(r"\((?:USD|K tokens)[^)]*\)|元/(?:百万token|M token)\S*|输入长度：(?:千|K) token", "", text)
    return re.sub(r"^(输入|缓存命中) (非音频|音频)$", r"\1(\2)", " ".join(text.split()))


def ark_rows(markdown: str, heading: str, provider: str,
             columns: dict[str, str]) -> list[tuple[str, str, dict[str, float | None]]]:
    """The rows of a pricing table on BytePlus's or Volcengine's ModelArk docs, as
    (model, pricing condition, {field: price}); a row that continues a model's tiers
    repeats its name, and "-" is no price."""
    # Since 2026-12-12 Volcengine puts the table under a "计费单价" subheading, and since
    # 2026-12-16 its section headings are a level lower, "### 在线推理（常规）", so the section
    # is found at any level, runs to the next heading of its level or above, and its first
    # table is read.
    found = re.search(rf"^(#+) {re.escape(heading)}\n", markdown, re.M)
    level = len(found.group(1)) if found else 0
    section = re.search(rf"(.*?)(?=^#{{1,{level}}} |\Z)", markdown[found.end():], re.M | re.S) if found else None
    table = re.search(r"^\|.*?(?=^[^|]|\Z)", section.group(1) if section else "", re.M | re.S)
    lines = (table.group(0) if table else "").splitlines()
    rows = [line.strip().removeprefix("|").removesuffix("|").split("|") for line in lines]
    titles = [_ark_cell(cell) for cell in rows[0]] if rows else []
    if len(titles) < 2 or not set(columns) <= set(titles):
        raise ValueError(f"{provider}: {heading} table columns are {titles}; the page format "
                         "changed")
    found, model = [], ""
    for row in rows[2:]:
        cells = [_ark_cell(cell) for cell in row]
        model = cells[0] or model
        found.append((model, cells[1], {field: None if cells[titles.index(title)] == "-"
                                        else float(cells[titles.index(title)])
                                        for title, field in columns.items()}))
    return found


LONGCAT_DOCS = "https://longcat.chat/platform/docs/"
_LONGCAT_ITEMS = {"Uncached Input": "input", "Cached Input": "cache_read", "Output": "output"}


def parse_longcat(page: str, today: datetime, get: Callable[[str], str]) -> list[Observed]:
    """Prices of each model on LongCat's pricing pages, which its docs index links to. Each
    page names its model in "Pay-As-You-Go currently supports LongCat-2.0." and gives a
    dollar table, then a yuan one; a "Discounted Price (limited-time)" is the price charged."""
    found = []
    for path in sorted(set(re.findall(r'href="(/platform/docs/pricing/[^"#]+)"', page))):
        url = urllib.parse.urljoin(LONGCAT_DOCS, path)
        text = get(url)
        model = re.search(r"Pay-As-You-Go currently supports (LongCat-[A-Za-z0-9.-]+)\.", text)
        table = re.search(r"<table.*?</table>", text, re.S)
        if model is None or table is None or "$/1M Tokens" not in table.group(0):
            raise ValueError(f"longcat: no model or dollar price table in {url}; the page "
                             "format changed")
        for item, cell in re.findall(r"<tr><td>([^<]+)</td><td>([^<]+)</td></tr>", table.group(0)):
            if item in _LONGCAT_ITEMS and (price := _price(cell)) is not None:
                found.append(Observed("longcat", model.group(1), _LONGCAT_ITEMS[item], price))
    return found


# Yuan prices are compared in dollars at the rate models.dev converts each provider's prices
# at, within 1%, so a changed official price fails while models.dev's rounding does not.
YUAN_TO_USD = {
    # providers/volcengine/provider.toml: "CNY→USD rate: 6.737012, 2026-08-26".
    "volcengine": 1 / 6.737012,
}
YUAN_TOLERANCE = 0.01


def _yuan(provider: str, model: str, field: str, price: float, above: int | None = None) -> Observed:
    return Observed(provider, model, field, price * YUAN_TO_USD[provider], above=above, yuan=price)


VOLCENGINE_COLUMNS = {"输入(非音频)": "input", "缓存命中(非音频)": "cache_read", "输出": "output"}


VOLCENGINE_MODELS = ("https://www.volcengine.com/api/doc/getDocDetail?LibraryID=82379"
                     "&DocumentID=1330310&type=online")


def volcengine_ids(page: str) -> list[str]:
    """The dated API ids, such as doubao-seed-2-0-pro-260215, that Ark's model list document
    names."""
    try:
        markdown = json.loads(page)["Result"]["MDContent"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("volcengine: no model list document; the page format changed") from None
    ids = sorted(set(re.findall(r"\b[a-z][a-z0-9.-]*-\d{6}\b", markdown)))
    if not ids:
        raise ValueError("volcengine: no dated model ids in the model list; the page format changed")
    return ids


def parse_volcengine(page: str, today: datetime, get: Callable[[str], str]) -> list[Observed]:
    """Volcengine Ark's standard online inference prices in yuan, from the document API
    that its pricing page loads.

    The page names model families, such as doubao-seed-2.0-pro, whose API ids add a date,
    such as doubao-seed-2-0-pro-260215, which Ark's model list gives; "正式版" (generally
    available) is the -ga id. An
    "输入长度 (32, 128]" row is the tier above 32K input tokens. Peak and off-peak rows,
    and superseded "调整前价格" rows, are left out. A model's cache-write tier rows, such as
    "缓存写入（5min）" and "缓存写入（1h）", repeat its base input, cache hit and output prices
    with the write fee in another column, which is not read; the first such row gives the
    base prices, and the rest are left out.
    """
    try:
        markdown = json.loads(page)["Result"]["MDContent"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("volcengine: no pricing document; the page format changed") from None
    ids = volcengine_ids(get(VOLCENGINE_MODELS))
    found = []
    cache_tiered: set[str] = set()
    for name, condition, prices in ark_rows(markdown, "在线推理（常规）", "volcengine",
                                            VOLCENGINE_COLUMNS):
        if "调整前" in name or condition in {"空闲时段", "高峰时段"}:
            continue
        if condition.startswith("缓存写入"):
            if name in cache_tiered:
                continue
            cache_tiered.add(name)
            condition = "-"
        family = name.split()[0].replace(".", "-").replace("正式版", "-ga").replace(
            "预览版", "-preview")
        tier = re.fullmatch(r"输入长度 ([\[(])(\d+), (\d+)\]", condition)
        if condition != "-" and tier is None:
            raise ValueError(f"volcengine: unknown pricing condition {condition!r} for {name}")
        above = int(tier.group(2)) * 1000 if tier and tier.group(1) == "(" else None
        models = [model for model in ids if re.fullmatch(re.escape(family) + r"(-\d{6})?", model)]
        for model in models or [family]:
            found += [_yuan("volcengine", model, field, price, above)
                      for field, price in prices.items() if price is not None]
    return found


SOURCES: dict[str, tuple[str, Callable[[str, datetime], list[Observed]]]] = {
    "alibaba": ("https://docs.modelstudio.console.alibabacloud.com/en/model-studio/model-pricing.md",
                parse_alibaba),
    "ai21": ("https://www.ai21.com/pricing/", parse_ai21),
    "arcee": ("https://docs.arcee.ai/get-started/pricing.md", parse_arcee),
    "cohere": ("https://cohere.com/pricing", parse_cohere),
    "amazon-bedrock": ("https://aws.amazon.com/bedrock/pricing/", parse_bedrock),
    "anthropic": ("https://platform.claude.com/docs/en/about-claude/pricing.md", parse_anthropic),
    "deepseek": ("https://api-docs.deepseek.com/quick_start/pricing/", parse_deepseek),
    "google": ("https://ai.google.dev/gemini-api/docs/pricing.md.txt", parse_google),
    "longcat": (LONGCAT_DOCS, parse_longcat),
    "inception": ("https://docs.inceptionlabs.ai/get-started/models.md", parse_inception),
    "meta": ("https://dev.meta.ai/models/muse-spark/", parse_meta),
    "minimax": ("https://platform.minimax.io/docs/pricing/overview.md", parse_minimax),
    "mistral": ("https://mistral.ai/pricing/api", parse_mistral),
    "perplexity": ("https://docs.perplexity.ai/docs/agent-api/models.md", parse_perplexity),
    "thinkingmachines": (
        "https://tinker-docs.thinkingmachines.ai/tinker/models/models_and_pricing/index.md",
        parse_thinkingmachines),
    "sakana": ("https://console.sakana.ai/pricing", parse_sakana),
    "xiaomi": ("https://mimo.mi.com/docs/en-US/price/pay-as-you-go.md", parse_xiaomi),
    "upstage": ("https://www.upstage.ai/pricing", parse_upstage),
    "stepfun-ai": ("https://platform.stepfun.ai/docs/en/guides/pricing/details.md", parse_stepfun),
    "volcengine": ("https://www.volcengine.com/api/doc/getDocDetail?LibraryID=82379"
                   "&DocumentID=1544106&type=online", parse_volcengine),
    "moonshotai": ("https://platform.kimi.ai/docs/pricing/chat", parse_moonshot),
    "openai": ("https://developers.openai.com/api/docs/pricing.md", parse_openai),
    "xai": ("https://docs.x.ai/developers/pricing.md", parse_xai),
    "zai": ("https://docs.z.ai/guides/overview/pricing.md", parse_zai),
}


# Every request asks for English, so a page cannot switch language with the reader's region.
HEADERS = {"User-Agent": "model-prices", "Accept-Language": "en-US,en;q=0.9"}


BYTEPLUS_PRICING = "https://docs.byteplus.com/en/docs/ModelArk/1544106"
# Pages a server sometimes answers with a bare shell, by the text every whole copy contains:
# BytePlus serves about one request in 15 without its pricing document.
WHOLE_PAGES = {BYTEPLUS_PRICING: ("_ROUTER_DATA", "MDContent")}


def is_whole(url: str, page: str) -> bool:
    """Whether a page holds the text every whole copy of it contains."""
    return all(text in page for text in WHOLE_PAGES.get(url, ()))


def _request(url: str) -> str:
    request = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
            # Some hosts, such as AWS's price data, send gzip whatever the request accepts.
            if response.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            archive.record(url, body, response.status, content_type=response.headers.get("Content-Type"),
                           final_url=response.geturl())
            return body.decode()
    except urllib.error.HTTPError as error:
        archive.record(url, None, error.code, error=str(error))
        raise
    # A response cut off before its end, such as an IncompleteRead, is a failed fetch.
    except http.client.HTTPException as error:
        archive.record(url, None, error=f"{type(error).__name__}: {error}")
        raise OSError(f"{url}: {type(error).__name__}: {error}") from error
    except (OSError, ValueError) as error:
        archive.record(url, None, error=f"{type(error).__name__}: {error}")
        raise


def fetch(url: str, attempts: int = 3) -> str:
    """A page, from this run's archive when the run already holds a whole copy, and fetched up
    to `attempts` times while the server answers with a bare shell, times out, or cuts the
    response off; a refusal, such as a 403, is not retried."""
    if (body := archive.fetched(url)) is not None and is_whole(url, body.decode()):
        return body.decode()
    for attempt in range(1, attempts + 1):
        try:
            page = _request(url)
        except urllib.error.HTTPError:
            raise
        except OSError:
            if attempt == attempts:
                raise
            time.sleep(5 * attempt)
            continue
        if is_whole(url, page) or attempt == attempts:
            return page
    raise AssertionError("unreachable")


def _value(found, field: str, above: int | None, modality: str | None = None) -> float | None:
    if found is None:
        return None
    if field.startswith("tool:"):
        return dict(found.tools).get(field[5:])
    # A modality's price is the one cost() charges its tokens, stated or filled in.
    if modality is not None:
        _, plain, modalities = found._tiered(above + 1 if above else 0)
        return found._modality_prices(modality, plain, modalities)[field]
    keys = ("input", "output", "cache_read", "cache_read_explicit", "cache_write")
    values = {key: getattr(found, key) for key in keys}
    if above is not None:
        tier = next((tier for tier in found.tiers if tier.above == above), None)
        if tier is None:
            return None
        # A tier's cache read price without an explicit one prices both kinds of hit.
        if tier.cache_read is not None:
            values["cache_read_explicit"] = None
        values = {key: getattr(tier, key) if getattr(tier, key) is not None else values[key]
                  for key in values}
    if field == "cache_write_1h":
        if found.cache_write_1h_multiple is None:
            return None
        return values["input"] * found.cache_write_1h_multiple
    # A missing explicit hit price is the cache read price, and missing cache prices are
    # charged at the input price.
    if values[field] is None and field == "cache_read_explicit":
        field = "cache_read"
    if values[field] is None and field in {"cache_read", "cache_write"}:
        return values["input"]
    return values[field]


def _matches(value: float | None, official: float, margin: float) -> bool:
    """Whether a price matches the official one, which a page may show rounded half up to
    the cent or to the digits it shows: Google lists half of $0.03 as $0.02, and OpenAI
    half of $0.25 as $0.13 and $0.1375 as $0.138."""
    if value is None:
        return False
    digits = max(2, len(repr(official).partition(".")[2]))
    shown = math.floor(value * 10 ** digits + 0.5 + 1e-9) / 10 ** digits
    return abs(value - official) <= margin or (value != shown and abs(shown - official) < 1e-9)


def compare(observed: Iterable[Observed], today: datetime,
            genai: list | None = None) -> list[Result]:
    """Classify each official price against model-prices and against models.dev alone, and
    record what genai-prices lists for it when its data is given."""
    results = []
    for item in observed:
        at = item.at or today.isoformat()
        # Official names must match exactly: a fuzzy match such as gpt-3.5-turbo-1106 to
        # gpt-3.5-turbo would compare different models.
        # An exact id comes first: some ids contain a slash, such as Arcee's
        # deepseek/deepseek-v4-flash-latest, which resolve would read as a provider prefix.
        exact = _ids(item.provider)[0].get(item.model.lower())
        resolved = (item.provider, exact) if exact else resolve(item.model, item.provider, strict=True)
        # A page compares only its own provider's prices: Alibaba's page also lists the
        # prices it resells DeepSeek and Kimi models at, which are not DeepSeek's or Moonshot's.
        if resolved and resolved[0] != item.provider:
            resolved = None
        # A row for a model the provider resells is not compared or counted.
        own = TRACKED_MODELS.get(item.provider)
        if not resolved and own and not own.search(item.model):
            continue
        name = "/".join(resolved) if resolved else item.model
        effective = (rates(name, at=at, provider=item.provider, mode=item.mode)
                     if resolved else None)
        raw = (rates(name, at=at, provider=item.provider, mode=item.mode, corrected=False)
               if resolved else None)
        effective_value = _value(effective, item.field, item.above, item.modality)
        raw_value = _value(raw, item.field, item.above, item.modality)
        # A price converted from yuan matches within YUAN_TOLERANCE of the conversion.
        margin = item.value * YUAN_TOLERANCE if item.yuan is not None else 1e-9
        if effective is None:
            status = "untracked"
        elif _matches(effective_value, item.value, margin):
            status = "ok" if _matches(raw_value, item.value, margin) else "corrected"
        else:
            status = "mismatch"
        model = f"{effective.provider}/{effective.model}" if effective else item.model
        api_name = resolved[1] if resolved else item.model
        # genai-prices lists no thinking-mode prices.
        listed = (genai_prices.price(genai, item.provider, api_name, item.field,
                                     _parse_time(at), item.above)
                  if genai is not None and not item.mode and item.yuan is None
                  and item.modality is None else None)
        field = " ".join(part for part in (item.mode, item.modality, item.field) if part)
        results.append(Result(item.provider, model, field, item.above, item.at,
                              item.value, effective_value, raw_value, status, listed, item.yuan))
    return results


# Service tiers a provider's page prices in their own tables: a table the parser stops
# reading, such as after its heading changes, fails instead of leaving the tier unchecked.
REQUIRED_MODES = {"anthropic": {"batch"}, "google": {"batch", "flex", "priority"},
                  "openai": {"batch", "flex", "priority", "ultrafast"}}


def parse(provider: str, page: str, moment: datetime,
          get: Callable[[str], str]) -> list[Observed]:
    """The prices a provider's pricing page states; `get` fetches any further pages."""
    url, parser = SOURCES[provider]
    # A check that reads further pages, such as Mistral's per-model docs, gets a fetcher.
    if len(inspect.signature(parser).parameters) == 3:
        observed = parser(page, moment, get)
    else:
        observed = parser(page, moment)
    if not observed:
        raise ValueError(f"{provider}: no prices parsed from {url}; the page format changed")
    missing = REQUIRED_MODES.get(provider, set()) - {item.mode for item in observed}
    if missing:
        raise ValueError(f"{provider}: no {', '.join(sorted(missing))} prices parsed from {url}; "
                         "the page format changed")
    return observed


def compare_openai_regions(get: Callable[[str], str], today: datetime) -> list[Result]:
    """Compare OpenAI's regional factors, as its pages give them today, with the factors
    model-prices charges, and report models whose release evidence disagrees."""
    from model_prices import openai_regions
    regional = openai_regions.read(get)
    results = [Result("openai", f"openai/{model}", "release", None, None, "; ".join(evidence),
                      None, None, "mismatch") for model, evidence in sorted(regional.conflicts.items())]
    # The pricing page's models, and those the join gives a factor that model-prices prices,
    # such as dated snapshots; a model with no token price has none for a factor to scale.
    listed = set(_ids("openai")[0].values())
    for model in sorted(listed | set(regional.factors)):
        found = rates(f"openai/{model}", at=today, provider="openai")
        if found is None and model not in listed:
            continue
        ours = dict(found.regions) if found else {}
        stated = regional.factors.get(model, {})
        if stated or ours:
            results.append(Result("openai", f"openai/{model}", "regions", None, None,
                                  _rule_regions(sorted(stated.items())),
                                  _rule_regions(sorted(ours.items())), None,
                                  "ok" if stated == ours else "mismatch"))
    return results


def _rule_regions(factors) -> str:
    return ", ".join(f"{name} {factor:g}x" for name, factor in factors) or "none"


# Pages that state a provider's tool fees for all its models, and the prices each states
# per 1,000 calls by tool name, read from one fixed sentence or table row.
TOOL_PAGES = {
    "openai": "https://developers.openai.com/api/docs/pricing.md",
    "anthropic": "https://platform.claude.com/docs/en/about-claude/pricing.md",
    "xai": "https://docs.x.ai/developers/pricing.md",
    "perplexity": "https://docs.perplexity.ai/docs/agent-api/tools/web-search.md",
    "alibaba": "https://docs.modelstudio.console.alibabacloud.com/en/model-studio/web-search.md",
    "meta": "https://dev.meta.ai/docs/pricing-rate-limits.md",
}


def tool_prices(provider: str, page: str) -> dict[str, set[float]]:
    """The tool fees a provider's page states, by tool name; a name can have several prices,
    as OpenAI's preview search costs $10 on reasoning models and $25 on others."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", page)).replace("\\$", "$")
    patterns = {
        "openai": [("web_search", r"\| Web search \| Web search \(incl\. images\) \| \$([0-9.]+) / 1k calls"),
                   ("web_search_preview", r"\| Web search \| Web search preview \([^)]*\) \| \$([0-9.]+) / 1k calls")],
        "anthropic": [("web_search", r"(?:Web search is available on the Claude API for|On the Claude API, web search costs) \*\*\$([0-9.]+) USD per 1,000 searches")],
        "xai": [("web_search", r"\| Web Search \| `web_search` \|[^|]*\| \$([0-9.]+) \|")],
        "meta": [("web_search", r"\*\*Web search grounding\*\*: \*\*\$([0-9.]+) per 1,000 search queries\*\*")],
        "perplexity": [("web_search", r"`web_search` is billed at \*\*\$([0-9.]+) per 1,000 invocations\*\*"),
                       ("web_search_fast", r"or \*\*\$([0-9.]+) per 1,000 invocations\*\* with `search_type: \"fast\"`")],
        # Served as HTML or as Markdown, which lists each region as a bullet. The agent policy
        # states its fee per call; a limited-time agent_max policy, while offered, states its
        # web search tool's fee. Since 2026-11-27 the bullets start with the region's name, and
        # since 2026-11-30 a table gives each region's price per 1,000 calls in one row; the
        # International deployment scope's is model-prices' basis for Alibaba.
        "alibaba": [("web_search", r"(?:Fee per 1,000 calls for the web search tool|The fee per 1,000 calls is as follows|The fee for every 1,000 calls is|Web search tool fee per 1,000 calls):\s*(?:- )?(?:For the )?China[^$]*\$[0-9.]+\.?\s*(?:- )?(?:For the )?Singapore region: \$([0-9]+(?:\.[0-9]+)?)"
                                  r"|agent、agent\\?_max、web\\?_search\s+Singapore\s+\$([0-9]+(?:\.[0-9]+)?)\s"
                                  # Since 2026-12-08 each row names its deployment scope.
                                  r"|agent、agent\\?_max、web\\?_search\s+International deployment scope: Singapore\s+\$([0-9]+(?:\.[0-9]+)?)\s"
                                  # Since 2026-12-11 the tools are listed as `agent`, `agent_max`, `web_search`.
                                  r"|`agent`, `agent_max`, `web_search`\s+International deployment scope: Singapore\s+\$([0-9]+(?:\.[0-9]+)?)\s")],
    }[provider]
    found = {}
    for tool, pattern in patterns:
        # A pattern with several forms gives the price in whichever group matched.
        prices = {float(next(filter(None, match)) if isinstance(match, tuple) else match)
                  for match in re.findall(pattern, text)}
        if not prices:
            raise ValueError(f"{provider}: no {tool} price in {TOOL_PAGES[provider]}; the page format changed")
        found[tool] = prices
    return found


def compare_tools(provider: str, page: str, today: datetime, listed: set[str]) -> list[Result]:
    """Compare a provider page's tool fees with the fee model-prices charges each model the
    provider's price page lists, since a fee for all models applies to those it sells."""
    stated = tool_prices(provider, page)
    results = []
    for model in sorted(model.split("/", 1)[1] for model in listed if model.startswith(f"{provider}/")):
        found = rates(f"{provider}/{model}", at=today, provider=provider)
        for tool, price in (found.tools if found else ()):
            if tool in stated:
                official = min(stated[tool], key=lambda value: abs(value - price))
                results.append(Result(provider, f"{provider}/{model}", f"tool:{tool}", None, None,
                                      official, price, None,
                                      "ok" if abs(official - price) < 1e-9 else "mismatch"))
    return results


# At least half the models each page listed on 2026-11-11, so a page that silently loses most
# of its rows fails instead of leaving them unchecked. Only the live page is held to it; tests
# read excerpts.
MINIMUM_MODELS = {"alibaba": 28, "amazon-bedrock": 5, "anthropic": 10, "arcee": 3, "google": 17,
                  "inception": 3, "meta": 3, "mistral": 12, "moonshotai": 3, "openai": 22,
                  "sakana": 2, "stepfun-ai": 5, "thinkingmachines": 3,
                  "upstage": 2, "volcengine": 8, "xai": 4, "zai": 8}


def _check(provider: str, moment: datetime, pages: dict[str, str] | None,
           genai: list | None) -> list[Result]:
    url = SOURCES[provider][0]
    page = pages[provider] if pages and provider in pages else fetch(url)
    observed = parse(provider, page, moment,
                     lambda other: pages[other] if pages and other in pages else fetch(other))
    listed = len({item.model for item in observed})
    if pages is None and listed < MINIMUM_MODELS.get(provider, 0):
        raise ValueError(f"{provider}: only {listed} models parsed from {url}, fewer than "
                         f"{MINIMUM_MODELS[provider]}; the page format changed")
    results = compare(observed, moment, genai)
    for language, (terms_url, _) in TERMS.get(provider, {}).items():
        key = f"{provider}:{language}"
        if terms_url == url:
            terms_page = page
        else:
            terms_page = pages[key] if pages and key in pages else fetch(terms_url)
        results.append(compare_terms(provider, language, terms_page, moment))
    # Tool fees, from the main page or a tool page, which a test supplies or leaves out.
    if provider in TOOL_PAGES:
        key = f"{provider}:tools"
        if pages is None or key in pages:
            tool_url = TOOL_PAGES[provider]
            tool_page = pages[key] if pages else (page if tool_url == url else fetch(tool_url))
            results += compare_tools(provider, tool_page, moment,
                                     {result.model for result in results if result.status != "untracked"})
    if provider == "xai":
        results += compare_xai_batch(page, moment)
    # OpenAI's regional uplift is read from its other pages, which a test supplies or leaves out.
    if provider == "openai":
        from model_prices import openai_regions
        if pages is None or openai_regions.DATA_RESIDENCY in pages:
            results += compare_openai_regions(
                lambda other: pages[other] if pages and other in pages else fetch(other), moment)
    return results


# Service tiers that cost no more than standard, and those that cost no less.
_CHEAPER_MODES = {"batch", "flex"}
_DEARER_MODES = {"priority", "fast", "ultrafast"}


def _invalid(rates: "Rates") -> list[str]:
    """What is impossible about one rate card: a negative price, cached input above input,
    a nonzero cache write below cached input, or a longer-context tier below the one before."""
    found = []
    cards = [("", rates.input, rates.output, rates.cache_read, rates.cache_write)]
    cards += [(f" {modality.modality}", modality.input, modality.output, modality.cache_read, None)
              for modality in rates.modalities]
    for label, prompt, completion, cached, written in cards:
        if any(price is not None and (price < 0 or price != price) for price in (prompt, completion, cached, written)):
            found.append(f"a negative price{label}")
        if cached is not None and prompt is not None and cached > prompt + 1e-9:
            found.append(f"cached input{label} ${cached:g} above input ${prompt:g}")
        if written and cached is not None and written < cached - 1e-9:
            found.append(f"cache write{label} ${written:g} below cached input ${cached:g}")
    previous = (rates.input, rates.output)
    for tier in rates.tiers:
        for name, price, below in (("input", tier.input, previous[0]), ("output", tier.output, previous[1])):
            if price is not None and below is not None and price < below - 1e-9:
                found.append(f"{name} above {tier.above:,} tokens ${price:g} below ${below:g}")
        previous = (tier.input if tier.input is not None else previous[0],
                    tier.output if tier.output is not None else previous[1])
    return found


def card_problems(standard: "Rates", modes: dict[str, "Rates | None"]) -> list[str]:
    """What is impossible about a model's rate cards at one time: each card's own problems,
    and each service tier priced on the wrong side of standard."""
    problems = _invalid(standard)
    for mode, moded in sorted(modes.items()):
        if moded is None:
            continue
        problems += [f"{problem} in {mode}" for problem in _invalid(moded)]
        for name in ("input", "output"):
            price, base = getattr(moded, name), getattr(standard, name)
            if price is None or base is None:
                continue
            if mode in _CHEAPER_MODES and price > base + 1e-9:
                problems.append(f"{mode} {name} ${price:g} above standard ${base:g}")
            if mode in _DEARER_MODES and price < base - 1e-9:
                problems.append(f"{mode} {name} ${price:g} below standard ${base:g}")
    return problems


def check_invariants(providers: set[str] | None, today: datetime) -> list[Result]:
    """Each published rate card that is impossible, in any mode, tier, or modality, and each
    service tier priced on the wrong side of standard; a mismatch holds the provider."""
    results = []
    for provider, models in sorted(_data()["prices"].items()):
        if providers is not None and provider not in providers:
            continue
        for model, timelines in sorted(models.items()):
            standard = rates(f"{provider}/{model}", at=today, provider=provider)
            if standard is None:
                continue
            problems = card_problems(standard, {
                mode: rates(f"{provider}/{model}", at=today, provider=provider, mode=mode)
                for mode in sorted(set(timelines) - {"standard"})})
            if problems:
                results.append(Result(provider, f"{provider}/{model}", "rule:invariant", None, None,
                                      "; ".join(problems), None, None, "mismatch"))
    return results


_PROVENANCE = {"source", "valid_from", "valid_from_basis"}


def _rates_at(timeline: list[dict], at: str) -> dict | None:
    found = None
    for interval in timeline:
        if interval["start"] is None or interval["start"] <= at:
            found = interval["rates"]
    return found


def canonical_rates(rates: dict | None) -> dict | None:
    """Rates without the modality prices that equal the price of a token without a modality,
    which cost the same whether listed or not."""
    if not rates or "modalities" not in rates:
        return rates
    plain = {key: rates.get(key) for key in ("input", "cache_read", "output")}
    modalities = {name: kept for name, prices in rates["modalities"].items()
                  if (kept := {key: value for key, value in prices.items() if value != plain.get(key)})}
    return {**rates, "modalities": modalities} if modalities else {
        key: value for key, value in rates.items() if key != "modalities"}


def _rule_tools(rules: list[dict], provider: str, model: str, at: str) -> dict[str, float]:
    """The tool fees data/tools.toml's rules in effect at `at` add to a model."""
    fees: dict[str, float] = {}
    for item in rules:
        if (item["provider"] == provider and _parse_time(item["valid_from"]) <= _parse_time(at)
                and re.search(item.get("models", ""), model)):
            for name, price in item["tools"].items():
                fees.setdefault(name, float(price))
    return fees


def _only_rule_tools(new: dict, old: dict, rules: dict[str, float]) -> bool:
    """Whether `new` differs from `old` only by tool fees a rule gives, which a rule's source
    dates, as a fee models.dev recorded late."""
    if {k: v for k, v in new.items() if k not in _PROVENANCE | {"tools"}} != {
            k: v for k, v in old.items() if k not in _PROVENANCE | {"tools"}}:
        return False
    before, after = old.get("tools") or {}, new.get("tools") or {}
    return all(after.get(name) == price for name, price in before.items()) and all(
        rules.get(name) == price for name, price in after.items() if before.get(name) != price)


def rewritten_history(candidate: dict, published: dict, providers: set[str] | None) -> list[Result]:
    """Earlier prices the candidate snapshot changes from the published one on models.dev's
    word alone. Published history only gains a latest price; a past interval may change only
    where a correction, a provider page, or a tools.toml rule citing one gives the new price,
    so a models.dev value that was held back, such as a wrong price it later fixed, never
    enters the dated history."""
    # A models.dev commit after the one the published snapshot was built from is news, even when
    # it came before the snapshot was published; a provider held for review stops earlier.
    built_from = published.get("models_dev") or {}
    cutoff = built_from.get("committed_at") or published["updated_at"]
    rules_path = Path(__file__).resolve().parents[2] / "data" / "tools.toml"
    rules = tomllib.loads(rules_path.read_text()).get("tool", []) if rules_path.exists() else []
    results = []
    for provider, models in sorted(candidate["prices"].items()):
        if providers is not None and provider not in providers:
            continue
        until = (built_from.get("held") or {}).get(provider, cutoff)
        for model, timelines in sorted(models.items()):
            for mode, timeline in sorted(timelines.items()):
                before = published["prices"].get(provider, {}).get(model, {}).get(mode)
                if not before:
                    continue
                times = sorted({interval["start"] or "" for interval in timeline + before} - {""})
                for at in [time for time in times if time < until] or []:
                    new, old = _rates_at(timeline, at), _rates_at(before, at)
                    if new is None or old is None or "models.dev/commit/" not in new.get("source", ""):
                        continue
                    # Before both prices began, as before a model's release, each only carries its
                    # earliest price back, and no past price is recorded to change.
                    if min(new.get("valid_from") or "", old.get("valid_from") or "") > at:
                        continue
                    # A modality price equal to the plain price costs the same listed or not.
                    new, old = canonical_rates(new), canonical_rates(old)
                    if ({k: v for k, v in new.items() if k not in _PROVENANCE} != {
                            k: v for k, v in old.items() if k not in _PROVENANCE}
                            and not _only_rule_tools(new, old, _rule_tools(rules, provider, model, at))):
                        results.append(Result(provider, f"{provider}/{model}", "rule:history", None, at,
                                              mode, new.get("source"), None, "mismatch"))
                        break
    return results


def run(providers: Iterable[str] | None = None, today: datetime | None = None,
        pages: dict[str, str] | None = None, genai: list | None = None,
        rules: dict[str, dict] | None = None) -> list[Result]:
    """Check each provider's official page and, given `rules` from data/prices.json,
    models.dev's current rules against model-prices' own."""
    moment = today or datetime.now(timezone.utc)
    providers = list(providers) if providers else None
    results = []
    # A provider without an official page is checked only against models.dev's rules.
    for provider in [provider for provider in providers or SOURCES if provider in SOURCES]:
        # A page that cannot be fetched or read fails its own provider's check, and the
        # other providers are still checked.
        try:
            results.extend(_check(provider, moment, pages, genai))
        except (OSError, ValueError) as error:
            results.append(Result(provider, provider, "page", None, None, SOURCES[provider][0],
                                  str(error), None, "error"))
    results.extend(check_calendars(set(providers or SOURCES), moment))
    results.extend(check_invariants(set(providers) if providers else None, moment))
    # The live check compares the snapshot it would publish with the one last published.
    if pages is None:
        from model_prices import SNAPSHOT_URL
        try:
            latest = json.loads(fetch(SNAPSHOT_URL + "latest.json"))["sha256"]
            published = json.loads(fetch(f"{SNAPSHOT_URL}{latest}.json"))
        except (OSError, ValueError, KeyError) as error:
            # Without the published snapshot, the guard reports itself unchecked for this run.
            results.append(Result("model-prices", "published history", "rule:history", None, None,
                                  SNAPSHOT_URL, str(error), None, "unchecked"))
        else:
            results.extend(rewritten_history(_data(), published, set(providers) if providers else None))
    # Tool fees on a provider whose pages no check reads for them are listed as unchecked.
    for provider in sorted(set(providers or _data()["prices"]) - set(TOOL_PAGES) - {"google"}):
        priced = sorted(model for model in _data()["prices"].get(provider, {})
                        if (found := rates(f"{provider}/{model}", at=moment, provider=provider))
                        and found.tools)
        if priced:
            results.append(Result(provider, provider, "tool fees", None, None,
                                  f"{len(priced)} models", None, None, "unchecked"))
    if rules is not None:
        results.extend(compare_rules(rules, set(providers) if providers else None, moment))
    return results


def unchecked(results: list[Result], corrections: list[dict], providers: set[str] | None,
              today: datetime) -> list[Result]:
    """Corrections in effect today for a model no official page compared, which only a
    check that reads the model's price would show to have gone stale."""
    compared = {result.model for result in results}
    found = []
    for item in corrections:
        current = (_parse_time(item["valid_from"]) <= today
                   and ("valid_until" not in item or today < _parse_time(item["valid_until"])))
        model = f"{item['provider']}/{item['model']}"
        if (current and (providers is None or item["provider"] in providers)
                and model not in compared):
            found.append(Result(item["provider"], model, "correction", None, None,
                                item["source"], None, None, "unchecked"))
    return sorted(set(found), key=lambda result: result.model)


# For each rule file's table, whether a compared result covers one of its entries.
_RULE_COVERS: dict[str, Callable[[dict, Result], bool]] = {
    "batch": lambda entry, result: result.field.startswith("batch ") or result.field == "rule:batch",
    "cache_write_1h": lambda entry, result: result.field.endswith("cache_write_1h"),
    "schedule": lambda entry, result: result.field == "rule:time_of_day" or result.field.startswith("peak_terms:"),
    "tool": lambda entry, result: result.field in {f"tool:{name}" for name in entry["tools"]},
    "region": lambda entry, result: result.field == "regions",
}


def unchecked_rules(results: list[Result], rules: dict[str, list[dict]], providers: set[str] | None,
                    today: datetime) -> list[Result]:
    """Rule-file entries in effect today, keyed by table such as "batch", that no comparison
    covered: none of today's results for the entry's provider prices what it sets for a model
    its pattern matches or its list names."""
    compared = [result for result in results if result.status in {"ok", "corrected", "mismatch"}]
    found = []
    for table, entries in rules.items():
        for entry in entries:
            def started(item: dict) -> bool:
                return "valid_from" not in item or _parse_time(item["valid_from"]) <= today
            later = any(other is not entry and started(other) and other["provider"] == entry["provider"]
                        and other.get("models") == entry.get("models")
                        and other.get("valid_from", "") > entry.get("valid_from", "") for other in entries)
            current = (started(entry) and not later
                       and ("valid_until" not in entry or today < _parse_time(entry["valid_until"])))
            if not current or (providers is not None and entry["provider"] not in providers):
                continue
            # `models` is a pattern, or in regions.toml a list of model ids.
            listed = entry.get("models", "")
            pattern = re.compile(listed) if isinstance(listed, str) else None
            if not any(result.provider == entry["provider"] and _RULE_COVERS[table](entry, result)
                       and (pattern.search(model) if pattern else model in listed)
                       for result in compared for model in [result.model.partition("/")[2]]):
                found.append(Result(entry["provider"], f"{entry['provider']} {table}", "rule entry", None,
                                    None, entry["source"], None, None, "unchecked"))
    return found


def unlisted_parsed(results: list[Result], observed: dict[str, dict], history: dict[str, dict],
                    read: set[str]) -> list[Result]:
    """Parsed prices still in effect, for models models.dev has never listed, that no page
    stated today: neither a comparison nor the observe step's readers, whose models `read`
    names, saw the model. One result per provider names its models."""
    compared = {result.model for result in results if result.status in {"ok", "corrected", "mismatch"}}
    found = []
    for provider, models in sorted(observed.items()):
        unlisted = sorted(model for model in models if model not in history.get(provider, {})
                          and f"{provider}/{model}" not in compared | read)
        if unlisted:
            found.append(Result(provider, provider, "parsed prices", None, None, ", ".join(unlisted),
                                len(unlisted), None, "unchecked"))
    return found


def _score(results: list[Result], field: str) -> str:
    """How many official prices a source lists correctly, lists wrongly, or omits."""
    values = [(result.official, getattr(result, field)) for result in results
              if isinstance(result.official, (int, float))]
    right = sum(value is not None and abs(value - official) < 1e-9 for official, value in values)
    missing = sum(value is None for _, value in values)
    return f"{right} right, {len(values) - right - missing} wrong, {missing} not listed"


def report(results: list[Result], genai: bool = False) -> str:
    lines = []
    for result in results:
        if result.status in {"ok", "untracked"}:
            continue
        if result.field == "plan":
            if result.status == "error":
                lines.append(f"error     {result.model} plan page {result.official}: {result.effective}")
            elif result.status == "unchecked":
                lines.append(f"unchecked {result.model} plan from {result.official}: no page can be "
                             "read for it")
            else:
                recorded = "not listed" if result.effective is None else f"${result.effective:g}"
                lines.append(f"{result.status:9} {result.model} plan: official ${result.official:g}, "
                             f"plans.toml {recorded}")
            continue
        if result.status == "unchecked" and result.field == "parsed prices":
            lines.append(f"unchecked {result.provider}: {result.effective} parsed prices no page lists "
                         f"today: {result.official}")
            continue
        if result.status == "unchecked" and result.field == "rule entry":
            lines.append(f"unchecked {result.model} rule from {result.official}: no official page "
                         "compared it today")
            continue
        if result.status == "unchecked":
            lines.append(f"unchecked {result.model} tool fees on {result.official}: no official page "
                         "states them" if result.field == "tool fees" else
                         f"unchecked {result.model} correction from {result.official}: "
                         "no official page compared it today")
            continue
        if result.status == "error":
            lines.append(f"error     {result.provider} page {result.official}: {result.effective}")
            continue
        if result.field == "holiday_calendar":
            lines.append(f"{result.status:9} {result.model} holiday calendar {result.official}, "
                         f"{result.effective}; add the next year's holidays to schedules.toml")
            continue
        if result.field in {"regions", "release"}:
            what = "regional factors" if result.field == "regions" else "release evidence conflicts:"
            lines.append(f"{result.status:9} {result.model} {what} OpenAI's pages {result.official}"
                         + (f", model-prices {result.effective}" if result.field == "regions" else ""))
            continue
        if result.field == "rule:history" and result.status == "unchecked":
            lines.append(f"unchecked published history: the snapshot at {result.official} could not "
                         f"be read ({result.effective})")
            continue
        if result.field == "rule:history":
            lines.append(f"{result.status:9} {result.model} {result.official} history changes its price "
                         f"at {result.at} on models.dev's word alone ({result.effective}); a past "
                         "price changes only with a correction or a page reading")
            continue
        if result.field == "rule:invariant":
            lines.append(f"{result.status:9} {result.model} impossible rate card: {result.official}")
            continue
        if result.field == "rule:batch":
            lines.append(f"{result.status:9} {result.model} batch multiple: xAI's page {result.official}, "
                         f"batch.toml {result.effective}")
            continue
        if result.field.startswith("rule:"):
            source = {"rule:time_of_day": "schedules.toml",
                      "rule:regions": "model-prices"}.get(result.field, "cache_writes.toml")
            lines.append(f"{result.status:9} {result.model} {result.field[5:]}: models.dev "
                         f"{result.official}, {source} {result.effective}")
            continue
        if result.field.startswith("peak_terms:"):
            language = result.field.partition(":")[2]
            lines.append(f"{result.status:9} {result.provider} peak-hour terms ({language}): "
                         f"official {result.official!r}, schedules.toml {result.effective!r}")
            continue
        tier = f" above {result.above:,}" if result.above else ""
        when = f" at {result.at}" if result.at else ""
        official = (f"¥{result.yuan:g} (${result.official:.4g})" if result.yuan is not None
                    else f"${result.official:g}")
        lines.append(
            f"{result.status:9} {result.model} {result.field}{tier}{when}: "
            f"official {official}, model-prices {result.effective}, "
            f"models.dev {result.models_dev}"
        )
    if genai:
        for result in results:
            if (isinstance(result.official, (int, float)) and result.genai_prices is not None
                    and abs(result.genai_prices - result.official) >= 1e-9):
                tier = f" above {result.above:,}" if result.above else ""
                when = f" at {result.at}" if result.at else ""
                lines.append(f"genai     {result.model} {result.field}{tier}{when}: "
                             f"official ${result.official:g}, genai-prices {result.genai_prices:g}")
    counts = {status: sum(r.status == status for r in results)
              for status in ("ok", "corrected", "mismatch", "untracked", "unchecked", "error")}
    lines.append(", ".join(f"{count} {status}" for status, count in counts.items()))
    if genai:
        lines.append(f"official prices in models.dev: {_score(results, 'models_dev')}; "
                     f"in genai-prices: {_score(results, 'genai_prices')}")
    return "\n".join(lines)


def as_json(results: list[Result]) -> list[dict]:
    return [asdict(result) for result in results]
