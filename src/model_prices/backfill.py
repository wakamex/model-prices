"""Build effective-dated API prices from the git history of a models.dev checkout."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import tomllib
from typing import Any, Iterator

SOURCE_URL = "https://github.com/sst/models.dev"

# Labs whose first-party API prices define API-equivalent cost.
TRACKED_PROVIDERS = (
    "ai21",
    "alibaba",
    "amazon-bedrock",
    "anthropic",
    "arcee",
    "bailing",
    "cohere",
    "deepseek",
    "google",
    "inception",
    "longcat",
    "meta",
    "minimax",
    "mistral",
    "moonshotai",
    "nova",
    "openai",
    "perplexity",
    "poolside",
    "sakana",
    "sarvam",
    "sensenova",
    "stepfun-ai",
    "tencent-tokenhub",
    "thinkingmachines",
    "upstage",
    "volcengine",
    "xai",
    "xiaomi",
    "zai",
)

# Providers that also sell other labs' models are tracked only for their own, which each
# pattern names: Bedrock's Amazon Nova, Model Studio's Qwen and Alibaba models, Tinker's
# Inkling, TokenHub's Hunyuan and Kinfra, ByteDance's Doubao on Volcengine, and MiniMax's
# own models beside the DeepSeek model it resells.
TRACKED_MODELS = {"amazon-bedrock": re.compile(r"(^|\.)amazon\.nova-"),
                  "alibaba": re.compile(r"^(qwen|qwq-|qvq-|text-embedding-|decision-model$)"),
                  "thinkingmachines": re.compile(r"^thinkingmachines/"),
                  "tencent-tokenhub": re.compile(r"^(hy|hunyuan-|kinfra-)"),
                  "arcee": re.compile(r"^trinity-"),
                  "mistral": re.compile(r"^(codestral|devstral|labs-|magistral|ministral|mistral|open-mi[sx]tral|pixtral|voxtral)"),
                  "sarvam": re.compile(r"^sarvam-"),
                  "sensenova": re.compile(r"^sensenova-"),
                  "volcengine": re.compile(r"^doubao-", re.IGNORECASE),
                  "minimax": re.compile(r"^MiniMax-", re.IGNORECASE)}
# Models billed other than per token, which models.dev records at $0 per token: Google's
# Lyria music models cost a fixed price per generated song.
UNPRICED_MODELS = {"google": re.compile(r"^lyria-")}

def _tracked(path: str) -> bool:
    """Whether a model file belongs to a tracked model of its provider."""
    _, provider, _, *model_parts = path.removesuffix(".toml").split("/")
    model = "/".join(model_parts)
    pattern = TRACKED_MODELS.get(provider)
    unpriced = UNPRICED_MODELS.get(provider)
    return ((pattern is None or bool(pattern.search(model)))
            and not (unpriced and unpriced.search(model)))


# cache_read_explicit is a cache hit on a prefix the request marked for caching, where a
# provider prices it apart from an implicit hit, as Alibaba does; absent, it is cache_read.
RATE_FIELDS = ("input", "output", "cache_read", "cache_read_explicit", "cache_write")

# models.dev lab ids that differ from the id of the lab's own API provider.
LAB_PROVIDERS = {"bytedance-seed": "volcengine", "stepfun": "stepfun-ai", "zhipuai": "zai"}

# Providers whose models.dev `reasoning` cost is the output price in thinking mode, which bills
# the chain of thought and the answer alike. Elsewhere the field means other things, such as
# Perplexity's separate charge for Sonar Deep Research's reasoning tokens.
THINKING_OUTPUT = {"alibaba"}


def _utc(value: str) -> str:
    parsed = datetime.fromisoformat(value).astimezone(timezone.utc)
    return parsed.isoformat().replace("+00:00", "Z")


def _rate_values(cost: dict[str, Any]) -> dict[str, float]:
    return {
        field: float(cost[field])
        for field in RATE_FIELDS
        if isinstance(cost.get(field), (int, float))
    }


def _modalities(cost: dict[str, Any], rates: dict[str, Any]) -> dict[str, dict[str, float]] | None:
    """Prices by modality from a schema 1 cost: the schema 2 translation's `modalities`, or
    schema 1's input_audio and output_audio. They are kept, with every modality priced and
    text among them, when any differs from the text prices in `rates`."""
    found = cost.get("modalities")
    if found is None:
        audio = {side: float(cost[f"{side}_audio"]) for side in ("input", "output")
                 if isinstance(cost.get(f"{side}_audio"), (int, float))}
        found = {"audio": audio} if audio else {}
    text = {key: rates[key] for key in ("input", "output", "cache_read") if key in rates}
    if not any(value != text.get(key) for prices in found.values()
               for key, value in prices.items()):
        return None
    return {**{name: dict(prices) for name, prices in found.items()}, "text": text}


def _context_tiers(cost: dict[str, Any]) -> list[dict[str, Any]]:
    """A schema 1 cost's long-context tiers, each with the size it starts above."""
    tiers = []
    for tier in cost.get("tiers") or []:
        size = (tier.get("tier") or {}).get("size")
        values = _rate_values(tier)
        if isinstance(size, int) and values:
            modalities = tier.get("modalities")
            tiers.append({"above": size, **values, **({"modalities": modalities} if modalities else {})})
    return sorted(tiers, key=lambda item: item["above"])


def _generated_output(rates: dict[str, Any], modalities: dict[str, Any]) -> None:
    """An image or video generation model's output price is that of the media it generates,
    as models.dev gave it before pricing text output apart, in each mode as in standard; text
    output keeps its own price as the text modality's."""
    generated = [name for name in ("image", "video") if "output" in modalities.get(name, {})]
    if len(generated) == 1:
        rates["output"] = modalities[generated[0]]["output"]


def parse_rates(document: dict[str, Any], provider: str = "") -> dict[str, Any] | None:
    """Return per-million rates, long-context tiers, and alternate modes from a model file."""
    cost = document.get("cost")
    if not isinstance(cost, dict):
        return None
    rates: dict[str, Any] = _rate_values(cost)
    if "input" not in rates or "output" not in rates:
        return None

    tiers = _context_tiers(cost)
    legacy = cost.get("context_over_200k")
    if not tiers and isinstance(legacy, dict) and _rate_values(legacy):
        tiers.append({"above": 200_000, **_rate_values(legacy)})
    if tiers:
        rates["tiers"] = sorted(tiers, key=lambda item: item["above"])
    for key in ("regions", "tools"):
        if isinstance(cost.get(key), dict):
            rates[key] = cost[key]
    modalities = _modalities(cost, rates)
    for tier in tiers:
        overridden = tier.pop("modalities", {})
        # A tier on a model that prices modalities apart gives every modality's price in it:
        # text at the tier's prices, a modality its own override, and any other its base price.
        if modalities:
            tier["modalities"] = {name: {**prices, **overridden.get(name, {})}
                                  for name, prices in modalities.items() if name != "text"} | {
                "text": {key: tier.get(key, rates.get(key)) for key in ("input", "output", "cache_read")
                         if tier.get(key, rates.get(key)) is not None}}
    if modalities:
        rates["modalities"] = modalities
        _generated_output(rates, modalities)

    experimental = document.get("experimental")
    configured = experimental.get("modes") if isinstance(experimental, dict) else None
    modes = {}
    for name, mode in (configured if isinstance(configured, dict) else {}).items():
        values = _rate_values(mode.get("cost") or {}) if isinstance(mode, dict) else {}
        if values:
            modalities = _modalities(mode["cost"], values) if "input" in values else None
            if modalities:
                _generated_output(values, modalities)
            mode_tiers = _context_tiers(mode["cost"])
            modes[name] = {**values, **({"modalities": modalities} if modalities else {}),
                           **({"tiers": mode_tiers} if mode_tiers else {})}
    reasoning = cost.get("reasoning")
    if provider in THINKING_OUTPUT and isinstance(reasoning, (int, float)):
        modes["thinking"] = {"output": float(reasoning)}
    if modes:
        rates["modes"] = dict(sorted(modes.items()))
    return rates


# models.dev's schema 2 model files, which every tracked provider uses since 2026-10-21,
# are read through the translation models.dev itself applies to publish them in schema 1
# (costV2ToV1 and toV1Experimental in packages/core/src/translate.ts), so their prices
# continue the schema 1 history unchanged.
SCHEMAS = (1, 2)


def _first_price(write: Any) -> Any:
    """The first cache write price, the provider's default time to live, of `write`, which
    may be keyed by time to live, such as {"5m": 5, "1h": 8}."""
    return next(iter(write.values()), None) if isinstance(write, dict) else write


def _cache_write(cache: dict[str, Any] | None) -> Any:
    """Schema 1 has one cache write price; implicit caching usually has no write fee, so a
    file with only an explicit write price gives that one."""
    if cache is None:
        return None
    explicit = _first_price((cache.get("explicit") or {}).get("write"))
    return _first_price(cache.get("write")) if cache.get("write") is not None else explicit


def _explicit_read(cache: dict[str, Any] | None) -> Any:
    """An explicit cache hit's price, which schema 1 has no field for, where it differs
    from the cache read price."""
    read = (cache or {}).get("read")
    explicit = ((cache or {}).get("explicit") or {}).get("read")
    return explicit if explicit != read else None


def _present(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


def _schema1_cost(cost: dict[str, Any], where: str) -> dict[str, Any] | None:
    """A schema 2 cost in schema 1's per-token fields, or None when it has no per-token text
    input and output price, such as a model priced per image or per second. A speech model,
    with text input and only audio output, takes its audio output price as its output, as
    model-prices prices the speech models pricing pages list; models.dev's own schema 1
    copy leaves it unpriced, as it has the Gemini 3.8 TTS models since 2026-11-29."""
    text = cost.get("text") or {}
    given, made = text.get("input"), text.get("output")
    per_token = lambda price: price.get("unit") in (None, "token")
    if made is None and not any((cost.get(name) or {}).get("output") for name in ("image", "video")):
        made = (cost.get("audio") or {}).get("output")
    if given is None or made is None or not per_token(given) or not per_token(made):
        return None
    tiers: dict[float, dict[str, Any]] = {}

    def tier(when: dict[str, Any]) -> dict[str, Any]:
        context = when.get("context") if len(when) == 1 else None
        size = (context or {}).get("gt", (context or {}).get("gte"))
        if not isinstance(size, (int, float)):
            raise ValueError(f"{where}: unsupported long-context override {when}")
        return tiers.setdefault(size, {"tier": {"type": "context", "size": size},
                                       "input": given["price"], "output": made["price"]})

    # Overrides on other conditions, such as service tier or region, have no schema 1 field.
    context_only = lambda override: set(override["when"]) <= {"context"}
    for override in filter(context_only, given.get("overrides") or []):
        cache = override.get("cache")
        tier(override["when"]).update(_present({
            "input": override.get("price"), "cache_read": (cache or {}).get("read"),
            "cache_read_explicit": _explicit_read(cache), "cache_write": _cache_write(cache)}))
    for override in filter(context_only, made.get("overrides") or []):
        tier(override["when"]).update(_present({
            "output": override.get("price"), "reasoning": override.get("reasoning")}))
    cache = given.get("cache")
    # Each modality's per-token prices, which schema 1 has no field for; prices per image
    # or per minute are left out.
    modalities = {}
    for name in ("audio", "image", "video"):
        section = cost.get(name) or {}
        # A context override of a modality's price is that modality's price in the text's
        # long-context tier of the same size; any other override has no schema 1 field.
        for side in ("input", "output"):
            for override in (section.get(side) or {}).get("overrides") or []:
                if not context_only(override):
                    raise ValueError(f"{where}: unsupported {name} override")
                cached = (override.get("cache") or {}) if side == "input" else {}
                tier(override["when"]).setdefault("modalities", {}).setdefault(name, {}).update(
                    {key: float(value) for key, value in _present({
                        side: override.get("price"), "cache_read": cached.get("read")}).items()})
        sides = {side: section[side] for side in ("input", "output")
                 if side in section and per_token(section[side])}
        prices = _present({"input": sides.get("input", {}).get("price"),
                           "cache_read": (sides.get("input", {}).get("cache") or {}).get("read"),
                           "output": sides.get("output", {}).get("price")})
        if prices:
            modalities[name] = {key: float(value) for key, value in prices.items()}
    return _present({
        "input": given["price"], "output": made["price"], "reasoning": made.get("reasoning"),
        "modalities": modalities or None,
        "cache_read": (cache or {}).get("read"), "cache_read_explicit": _explicit_read(cache),
        "cache_write": _cache_write(cache), "tiers": list(tiers.values()) or None,
    })


# Where each schema 1 price sits in a schema 2 cost, for reading a multiplier's factor.
_FACTOR_PATHS = {"input": ("text", "input", "price"), "output": ("text", "output", "price"),
                 "reasoning": ("text", "output", "reasoning"),
                 "cache_read": ("text", "input", "cache", "read"),
                 "cache_read_explicit": ("text", "input", "cache", "explicit", "read"),
                 "cache_write": ("text", "input", "cache", "write")}


def _factor(factor: Any, path: tuple[str, ...]) -> float:
    """A multiplier's factor for one price: a number scales every price below it, and a price
    an object factor does not name keeps factor 1."""
    for key in path:
        if not isinstance(factor, dict):
            break
        factor = factor.get(key)
    if isinstance(factor, dict):
        factor = _first_price(factor)
    return factor if isinstance(factor, (int, float)) else 1


def _tier_priced(cost: dict[str, Any], factor: Any) -> dict[str, Any]:
    """Schema 1 prices scaled by a service tier's factor, price by price, long-context tiers
    and modality prices included; a price the factor does not name keeps its value."""
    def scaled(prices: dict[str, Any]) -> dict[str, Any]:
        return {key: round(value * _factor(factor, _FACTOR_PATHS[key]), 10)
                for key, value in prices.items() if key in _FACTOR_PATHS}
    priced = scaled(cost)
    if cost.get("tiers"):
        priced["tiers"] = [{"tier": tier["tier"], **scaled(tier)} for tier in cost["tiers"]]
    if "modalities" in cost:
        priced["modalities"] = {
            name: {key: round(value * _factor(factor, (name, *_FACTOR_PATHS[key][1:])), 10)
                   for key, value in prices.items()}
            for name, prices in cost["modalities"].items()}
    return priced


def _schema1_modes(document: dict[str, Any], cost: dict[str, Any] | None,
                   where: str) -> dict[str, Any]:
    """Schema 1 modes, each with its own prices: a mode's stated cost, or the base prices
    scaled by the multiplier for its service tier, which defaults to the mode's name. Every
    service tier models.dev prices is also a mode named after the tier, such as `priority`
    and `flex`, the names the providers' APIs use; where a declared mode serves that tier
    under another name, such as OpenAI's `fast` for `priority`, both names give its prices."""
    modes = {}
    multipliers = (document.get("cost") or {}).get("multipliers") or []
    tiers = {item["when"]["service_tier"]["equals"]: item["factor"] for item in multipliers
             if list(item.get("when") or {}) == ["service_tier"]
             and list(item["when"]["service_tier"]) == ["equals"]}
    served = {}
    for name, mode in ((document.get("experimental") or {}).get("modes") or {}).items():
        tier = mode.get("service_tier", name)
        if "cost" in mode:
            priced = _schema1_cost(mode["cost"], where)
        elif tier in tiers and cost is not None:
            priced = _tier_priced(cost, tiers[tier])
        else:
            priced = None
        if priced:
            modes[name] = {"cost": priced}
            served.setdefault(tier, modes[name])
    for tier, factor in tiers.items():
        if tier not in modes and (tier in served or cost is not None):
            modes[tier] = served.get(tier) or {"cost": _tier_priced(cost, factor)}
    return modes


def _region_factor(cost: dict[str, Any], factor: Any) -> float | None:
    """A regional multiplier's factor as one number for every token price, or None when it
    scales some priced modalities and not others, which the rates leave out."""
    if isinstance(factor, (int, float)):
        return float(factor)
    priced = [name for name in _MODALITIES if name in cost]
    values = {factor.get(name) for name in priced} if isinstance(factor, dict) else {None}
    if len(values) == 1 and isinstance(next(iter(values)), (int, float)):
        return float(next(iter(values)))
    return None


def _regions(cost: dict[str, Any]) -> dict[str, float] | None:
    """The factor on token prices for requests served in each region, such as Anthropic's
    US-only inference at 1.1 times, from multipliers whose only condition is a region."""
    found = {}
    for item in cost.get("multipliers") or []:
        when = item.get("when") or {}
        if list(when) == ["region"] and list(when["region"]) == ["equals"]:
            factor = _region_factor(cost, item["factor"])
            if factor is not None:
                found[when["region"]["equals"]] = factor
    return dict(sorted(found.items())) or None


def schema1(document: dict[str, Any], where: str = "") -> dict[str, Any]:
    """A models.dev model file in schema 1's shape, translating a schema 2 file's prices;
    an unknown schema raises, so a format change stops the history build."""
    schema = document.get("schema", 1)
    if schema not in SCHEMAS:
        raise ValueError(f"{where}: models.dev schema {schema!r} is not supported")
    if schema == 1:
        return document
    cost = _schema1_cost(document["cost"], where) if document.get("cost") else None
    reasoning = (document.get("capabilities") or {}).get("reasoning")
    # Schema 1 drops the reasoning price of a model that does not reason.
    if cost and isinstance(reasoning, dict) and reasoning.get("supported") is False:
        cost.pop("reasoning", None)
        for tier in cost.get("tiers", []):
            tier.pop("reasoning", None)
    modes = _schema1_modes(document, cost, where)
    regions = _regions(document["cost"]) if cost else None
    if regions:
        cost["regions"] = regions
    # Tool fees per 1,000 calls; a fee that depends on a request option, such as
    # Perplexity's search context size, keeps its base price.
    search = (document["cost"].get("web_search") or {}) if cost else {}
    if isinstance(search.get("price"), (int, float)):
        cost["tools"] = {"web_search": float(search["price"])}
    return _present({"base_model": document.get("base_model"), "status": document.get("status"),
                     "cost": cost, "experimental": {"modes": modes} if modes else None})


def _day(value: str | None) -> str | None:
    """A multiplier's date bound as a UTC time: a date takes effect at 00:00 UTC."""
    if value is None:
        return None
    moment = datetime.fromisoformat(value)
    return _utc((moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).isoformat())


def _date_rules(document: dict[str, Any], where: str) -> list[tuple[str | None, str | None, dict, Any]]:
    """A schema 2 file's dated multipliers, as (UTC start, UTC end, other condition, factor):
    one applies from its `gte` date, if any, until its `lt` date, if any, either to every
    price or, with a service tier condition, such as OpenAI's ultrafast launch price, to that
    tier's. A `not: batch` condition, such as Tencent's promotion that excludes batch
    requests, leaves the rule for every price: models.dev has no batch mode, and batch
    prices come from data/batch.toml, which no multiplier there changes. Any other date
    condition stops the build until it is handled."""
    rules = []
    for item in (document.get("cost") or {}).get("multipliers") or []:
        when = item.get("when") or {}
        if "date" not in repr(when):
            continue
        bounds = when.get("date")
        rest = {key: value for key, value in when.items() if key not in ("date", "not")}
        if (not isinstance(bounds, dict) or not bounds or set(bounds) - {"gte", "lt"}
                or set(rest) - {"service_tier"} or when.get("not", NOT_BATCH) != NOT_BATCH):
            raise ValueError(f"{where}: unsupported date condition {when}")
        rules.append((_day(bounds.get("gte")), _day(bounds.get("lt")), rest, item["factor"]))
    return rules


_MODALITIES = ("text", "audio", "image", "video")


def _scaled(value: Any, factor: Any) -> Any:
    """Schema 2 prices multiplied by a multiplier's factor, as models.dev applies them: a
    number scales every price below it, and an object scales the prices it names. A
    long-context override takes the factor of the prices it replaces."""
    if isinstance(value, list):
        return [_scaled(item, factor) for item in value]
    if isinstance(value, dict):
        scaled = dict(value)
        for key, item in value.items():
            if key == "when":
                continue
            if isinstance(factor, (int, float)) or key == "overrides":
                scaled[key] = _scaled(item, factor)
            elif key in factor:
                scaled[key] = _scaled(item, factor[key])
        return scaled
    if isinstance(value, (int, float)) and isinstance(factor, (int, float)):
        return round(value * factor, 10)
    return value


def _priced(cost: dict[str, Any], factor: Any) -> dict[str, Any]:
    """A schema 2 cost with its token prices scaled; tool fees, such as web_search, are not."""
    sections = {key: cost[key] for key in _MODALITIES if key in cost}
    return {**cost, **_scaled(sections, factor)}


NOT_BATCH = {"batch": {"equals": True}}


def _dated_overrides(document: dict[str, Any], where: str) -> list[tuple[str | None, str | None]]:
    """The (UTC start, UTC end) of each price override a schema 2 file conditions on a date
    alone, such as Gemini 2.5 Pro's lower prices from 2026-12-01, or on a date for requests
    other than batch ones, such as Gemini 4's cache-write price from 2027-01-12: batch prices
    come from data/batch.toml, so the override sets the standard prices they are drawn from,
    and batch.toml states what the exclusion means for them. Any other date condition on an
    override stops the build until it is handled."""
    bounds = []
    for section in _sections(document.get("cost") or {}):
        for override in section.get("overrides") or []:
            when = override.get("when") or {}
            if "date" not in repr(when):
                continue
            dates = when.get("date")
            if (set(when) - {"date", "not"} or when.get("not", NOT_BATCH) != NOT_BATCH
                    or not isinstance(dates, dict) or not dates
                    or set(dates) - {"gte", "lt"}):
                raise ValueError(f"{where}: unsupported dated override {when}")
            bounds.append((_day(dates.get("gte")), _day(dates.get("lt"))))
    return bounds


def _sections(cost: dict[str, Any]) -> list[dict[str, Any]]:
    """The input and output prices of each modality a schema 2 cost prices."""
    return [cost[name][side] for name in _MODALITIES for side in ("input", "output")
            if isinstance((cost.get(name) or {}).get(side), dict)]


def _merged_prices(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """`base` with an override's prices merged over it field by field, as models.dev merges
    matching overrides."""
    merged = dict(base)
    for key, value in override.items():
        if key == "when":
            continue
        merged[key] = (_merged_prices(base[key], value) if isinstance(value, dict)
                       and isinstance(base.get(key), dict) else value)
    return merged


def _on_overrides(section: dict[str, Any], at: str) -> dict[str, Any]:
    """A price section as it prices requests at `at`. Matching overrides merge in order, so a
    dated override in effect then sets the base price and every override before it, as a
    request that matches both takes the later one's prices; an override that then states the
    base price adds nothing, and one out of effect is dropped."""
    base = {key: value for key, value in section.items() if key != "overrides"}
    kept: list[dict[str, Any]] = []
    for override in section.get("overrides") or []:
        dates = (override.get("when") or {}).get("date")
        if dates is None:
            kept.append(override)
            continue
        start, end = _day(dates.get("gte")), _day(dates.get("lt"))
        if (start is None or start <= at) and (end is None or at < end):
            base = _merged_prices(base, override)
            kept = [_merged_prices(item, override) for item in kept]
    kept = [item for item in kept if _merged_prices(base, item) != base]
    return {**base, **({"overrides": kept} if kept else {})}


def _on(document: dict[str, Any], at: str, where: str) -> dict[str, Any]:
    """A schema 2 file as it prices requests at `at`: every dated price override in effect
    then sets its prices, and every dated multiplier in effect then multiplies the prices it
    covers, including those a mode states, or its service tier's."""
    rules = _date_rules(document, where)
    if _dated_overrides(document, where):
        cost = dict(document["cost"])
        for name in _MODALITIES:
            if isinstance(cost.get(name), dict):
                cost[name] = {side: _on_overrides(prices, at) if side in ("input", "output")
                              and isinstance(prices, dict) else prices
                              for side, prices in cost[name].items()}
        document = {**document, "cost": cost}
    if not rules:
        return document
    active = [(rest, factor) for start, end, rest, factor in rules
              if (start is None or start <= at) and (end is None or at < end)]
    factors = [factor for rest, factor in active if not rest]
    # A dated multiplier on a service tier applies as that tier's multiplier while in effect.
    cost = {**document["cost"], "multipliers": [
        item for item in document["cost"].get("multipliers") or []
        if "date" not in repr(item.get("when"))] + [
        {"when": rest, "factor": factor} for rest, factor in active if rest]}
    modes = (document.get("experimental") or {}).get("modes") or {}
    for factor in factors:
        cost = _priced(cost, factor)
        modes = {name: {**mode, "cost": _priced(mode["cost"], factor)} if "cost" in mode else mode
                 for name, mode in modes.items()}
    dated = {**document, "cost": cost}
    if modes:
        dated["experimental"] = {**document["experimental"], "modes": modes}
    return dated


def _entries(versions: list[tuple[str, str, dict[str, Any] | None]], provider: str,
             model: str) -> list[dict[str, Any]]:
    """A file's price history: an entry at each commit that changed its prices, and one at
    each dated change its file carries at the last commit before that date, so a change
    models.dev drops or moves first never enters the history. A dated entry is marked
    scheduled, since its date comes from the announcement models.dev recorded."""
    where = f"providers/{provider}/models/{model}.toml"
    starts = {bound for _, _, document in versions if document and document.get("schema") == 2
              for start, end in [(start, end) for start, end, _, _ in _date_rules(document, where)]
              + _dated_overrides(document, where) for bound in (start, end) if bound}
    commits = {committed_at for committed_at, _, _ in versions}
    entries: list[dict[str, Any]] = []
    schemas: list[int] = []
    index = -1
    for at in sorted(commits | starts, key=lambda value: datetime.fromisoformat(
            value.replace("Z", "+00:00"))):
        moment = datetime.fromisoformat(at.replace("Z", "+00:00"))
        while (index + 1 < len(versions) and datetime.fromisoformat(
                versions[index + 1][0].replace("Z", "+00:00")) <= moment):
            index += 1
        if index < 0 or versions[index][2] is None:
            continue
        _, commit, document = versions[index]
        if document.get("schema") == 2:
            document = _on(document, at, f"{commit[:12]}:{where}")
        rates = parse_rates(schema1(document, f"{commit[:12]}:{where}"), provider)
        if rates is None or (entries and entries[-1]["rates"] == rates):
            continue
        entry = {"valid_from": at, "commit": commit[:12], "rates": rates}
        if at not in commits:
            entry["scheduled"] = True
        entries.append(entry)
        schemas.append(document.get("schema", 1))
    entries = _with_first_tools(_with_cached_audio(entries, schemas), schemas)
    return [entry for index, entry in enumerate(entries)
            if index == 0 or entry["rates"] != entries[index - 1]["rates"]]


# The end of the days on which models.dev filled tool fees into its schema 2 files.
TOOLS_FILLED_BY = datetime(2026, 10, 24, tzinfo=timezone.utc)


def _with_first_tools(entries: list[dict[str, Any]], schemas: list[int]) -> list[dict[str, Any]]:
    """Entries with a model's first recorded tool fees carried back over its earlier entries,
    as a model's first price covers earlier usage: schema 1 had no field for tool fees, and
    models.dev filled them into its schema 2 files on 2026-10-22 and 2026-10-23. A fee first
    recorded after that, such as Meta's web search fee on 2026-11-23, is a change models.dev
    made then, so it starts at its commit."""
    first = next((index for index, entry in enumerate(entries) if "tools" in entry["rates"]), None)
    if first is None or datetime.fromisoformat(entries[first]["valid_from"].replace("Z", "+00:00")) >= TOOLS_FILLED_BY:
        return entries
    tools = entries[first]["rates"]["tools"]
    for index in range(first):
        entries[index] = {**entries[index], "rates": {**entries[index]["rates"], "tools": tools}}
    return entries


def _with_cached_audio(entries: list[dict[str, Any]], schemas: list[int]) -> list[dict[str, Any]]:
    """Entries with schema 2's first cached audio price carried back over the schema 1
    entries before it, which could not record one, while their audio input price is the
    same and they have a cache price, which shows the model had caching then. OpenAI's
    Realtime models bill cached audio at $0.40 against $32 audio input."""
    audio = lambda entry: (entry["rates"].get("modalities") or {}).get("audio") or {}
    first = next((index for index, entry in enumerate(entries)
                  if schemas[index] == 2 and "cache_read" in audio(entry)), None)
    if first is None:
        return entries
    price = audio(entries[first])
    for index in range(first - 1, -1, -1):
        earlier = audio(entries[index])
        if (schemas[index] != 1 or earlier.get("input") != price.get("input")
                or "cache_read" in earlier or entries[index]["rates"].get("cache_read") is None):
            break
        modalities = dict(entries[index]["rates"]["modalities"])
        modalities["audio"] = {**earlier, "cache_read": price["cache_read"]}
        entries[index] = {**entries[index], "rates": {**entries[index]["rates"],
                                                      "modalities": modalities}}
    return entries


def _link_target(blob: bytes) -> str | None:
    """Return the target of a symlinked model file, whose blob is just the target path."""
    text = blob.decode(errors="replace").strip()
    if "\n" in text or "=" in text or not text.endswith(".toml"):
        return None
    return text


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def _changes(repo: Path, providers: tuple[str, ...]) -> Iterator[tuple[str, str, str, str]]:
    """Yield (status, commit, committed_at, path) for model file changes on main's history."""
    paths = [f"providers/{provider}/models" for provider in providers]
    log = _git(
        repo, "log", "--reverse", "--first-parent", "--diff-merges=first-parent",
        "--no-renames", "--name-status", "--format=%x00%H %cI", "--", *paths,
    )
    commit = committed_at = ""
    for line in log.splitlines():
        if line.startswith("\0"):
            commit, committed_at = line[1:].split(" ", 1)
            continue
        status, _, path = line.partition("\t")
        # T is a type change, such as a link becoming a file with its own prices.
        if status in {"A", "M", "D", "T"} and path.endswith(".toml"):
            yield status, commit, _utc(committed_at), path


def _read_blobs(repo: Path, specs: list[str]) -> list[bytes | None]:
    process = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        input="".join(f"{spec}\n" for spec in specs).encode(),
        check=True, capture_output=True,
    )
    output = process.stdout
    blobs: list[bytes | None] = []
    offset = 0
    for _ in specs:
        end = output.index(b"\n", offset)
        header = output[offset:end].split()
        offset = end + 1
        if len(header) < 3 or header[1] != b"blob":
            blobs.append(None)
            continue
        size = int(header[2])
        blobs.append(output[offset:offset + size])
        offset += size + 1
    return blobs


def _replay(repo: Path, providers: tuple[str, ...]) -> tuple[dict, dict, dict, dict, dict]:
    """Each provider's price history, its aliases, the lab model each file serves, the
    models models.dev retired, and each file's current document."""
    changes = [change for change in _changes(repo, providers) if _tracked(change[3])]
    blobs = iter(_read_blobs(repo, [
        f"{commit}:{path}" for status, commit, _, path in changes if status != "D"
    ]))
    history: dict[str, dict[str, list[dict[str, Any]]]] = {}
    links: dict[str, dict[str, str]] = {}
    # The lab model each first-party provider file currently serves, and whether the
    # file is deprecated, so lab model names resolve to the id that prices them.
    serves: dict[tuple[str, str], tuple[str, bool]] = {}
    # Models models.dev marks deprecated, or whose file it deleted.
    retired: dict[tuple[str, str], str] = {}
    current: dict[tuple[str, str], dict[str, Any]] = {}
    # Each file's versions, with None while it is deleted or a link.
    versions: dict[tuple[str, str], list[tuple[str, str, dict[str, Any] | None]]] = {}
    for status, commit, committed_at, path in changes:
        _, provider, _, *model_parts = path.removesuffix(".toml").split("/")
        # No API accepts an id with surrounding spaces, such as a file models.dev later
        # renamed to drop a trailing space, so its history belongs to the trimmed id.
        model = "/".join(model_parts).strip()
        blob = None if status == "D" else next(blobs)
        if blob is None:
            serves.pop((provider, model), None)
            current.pop((provider, model), None)
            versions.setdefault((provider, model), []).append((committed_at, commit, None))
            retired[(provider, model)] = "removed"
            continue
        target = _link_target(blob)
        if target is not None:
            # An alias follows its target's history, including periods before the alias
            # later became a regular file.
            linked = (Path(model).parent / target.removesuffix(".toml")).as_posix()
            links.setdefault(provider, {})[model] = linked.removeprefix("./")
            current.pop((provider, model), None)
            versions.setdefault((provider, model), []).append((committed_at, commit, None))
            continue
        try:
            document = tomllib.loads(blob.decode())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            continue
        current[(provider, model)] = document
        versions.setdefault((provider, model), []).append((committed_at, commit, document))
        where = f"{commit[:12]}:{path}"
        # Read for its status and base model, as it prices requests when committed.
        document = schema1(_on(document, committed_at, where) if document.get("schema") == 2
                           else document, where)
        if document.get("status") == "deprecated":
            retired[(provider, model)] = "deprecated"
        else:
            retired.pop((provider, model), None)
        base = document.get("base_model")
        lab, _, lab_model = base.partition("/") if isinstance(base, str) else ("", "", "")
        if lab_model and LAB_PROVIDERS.get(lab, lab) == provider:
            serves[(provider, model)] = (lab_model, document.get("status") == "deprecated")
        else:
            serves.pop((provider, model), None)
    for (provider, model), changes_ in versions.items():
        entries = _entries(changes_, provider, model)
        if entries:
            history.setdefault(provider, {})[model] = entries
    statuses: dict[str, dict[str, str]] = {}
    for (provider, model), state in sorted(retired.items()):
        if model in history.get(provider, {}):
            statuses.setdefault(provider, {})[model] = state
    return history, links, serves, statuses, current


# Conditions on the time of a request, which schedules.toml records for model-prices.
_CLOCK = re.compile(r"'(utc_hours|utc_days|holiday)'")


def _rules(current: dict[tuple[str, str], dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The rules models.dev now gives that model-prices keeps in its own files, for the
    check to compare: time-of-day multipliers, which schedules.toml records, cache write
    prices by lifetime, whose longer lifetimes cache_writes.toml records, and modality
    prices model-prices does not price yet."""
    rules: dict[str, dict[str, Any]] = {}
    for (provider, model), document in sorted(current.items()):
        cost = document.get("cost") or {}
        given = (cost.get("text") or {}).get("input") or {}
        write = (given.get("cache") or {}).get("write")
        rule: dict[str, Any] = {}
        clock = [item for item in cost.get("multipliers") or []
                 if _CLOCK.search(repr(item.get("when")))]
        if clock:
            rule["multipliers"] = clock
        if isinstance(write, dict) and len(write) > 1:
            rule |= {"input": given.get("price"), "cache_write": write}
        # A regional factor that scales some priced modalities and not others is left out.
        unpriced = sorted(item["when"]["region"].get("equals", "") for item in cost.get("multipliers") or []
                          if list(item.get("when") or {}) == ["region"]
                          and _region_factor(cost, item["factor"]) is None)
        if unpriced:
            rule["unpriced_regions"] = unpriced
        if rule:
            rules.setdefault(provider, {})[model] = rule
    return rules


def build(repo: Path, providers: tuple[str, ...] = TRACKED_PROVIDERS) -> dict[str, Any]:
    """Replay every price change of the tracked providers into effective-dated entries."""
    history, links, serves, statuses, current = _replay(repo, providers)
    # An alias of another provider's file, such as StepFun's global models linking to its
    # China ones, takes that file's history.
    foreign = {(provider, model): target.split("/", 3)
               for provider, models in links.items() for model, target in models.items()
               if target.startswith("../../")}
    if foreign:
        other, *_ = _replay(repo, tuple(sorted({parts[2] for parts in foreign.values()})))
        for (provider, model), (_, _, source, path) in foreign.items():
            del links[provider][model]
            entries = other.get(source, {}).get(path.removeprefix("models/"), [])
            # The linked history applies until the file's own prices begin, as when StepFun's
            # global files, links before schema 2, became files with their own prices.
            own = history.get(provider, {}).get(model, [])
            start = own[0]["valid_from"] if own else None
            entries = [entry for entry in entries if start is None or entry["valid_from"] < start]
            joined = [entry for index, entry in enumerate(entries + own)
                      if index == 0 or entry["rates"] != (entries + own)[index - 1]["rates"]]
            if joined:
                history.setdefault(provider, {})[model] = joined

    head = _git(repo, "log", "-1", "--format=%H %cI").split()
    return {
        "schema_version": 1,
        "source": SOURCE_URL,
        "source_commit": head[0],
        "source_committed_at": _utc(head[1]),
        "providers": {
            provider: dict(sorted(models.items()))
            for provider, models in sorted(history.items())
        },
        "links": {
            provider: dict(sorted(models.items()))
            for provider, models in sorted(links.items()) if models
        },
        "bases": _bases(serves),
        "status": statuses,
        "rules": _rules(current),
    }


def _bases(serves: dict[tuple[str, str], tuple[str, bool]]) -> dict[str, dict[str, str]]:
    """Map each lab model to the first-party id serving it, preferring current ids."""
    bases: dict[str, dict[str, str]] = {}
    ranked = sorted(serves.items(), key=lambda item: (item[1][1], item[0][1]))
    for (provider, model), (lab_model, _) in ranked:
        if lab_model != model:
            bases.setdefault(provider, {}).setdefault(lab_model, model)
    return {provider: dict(sorted(models.items())) for provider, models in sorted(bases.items())}


_PER_PROVIDER = ("providers", "links", "bases", "status", "rules")


def _current(output: Path) -> dict[str, Any]:
    return json.loads(output.read_text()) if output.exists() else {}


def changed_providers(output: Path, data: dict[str, Any]) -> list[str]:
    """The providers whose history, aliases, or served ids differ from those in `output`."""
    current = _current(output)
    return sorted({provider for key in _PER_PROVIDER
                   for provider in {*current.get(key, {}), *data[key]}
                   if current.get(key, {}).get(provider) != data[key].get(provider)})


def hold(data: dict[str, Any], output: Path, providers: set[str]) -> dict[str, Any]:
    """Keep the history of `providers` as `output` has it, such as while their changes
    await review."""
    current = _current(output)
    held = dict(data)
    for key in _PER_PROVIDER:
        merged = {provider: value for provider, value in data[key].items()
                  if provider not in providers}
        merged |= {provider: value for provider, value in current.get(key, {}).items()
                   if provider in providers}
        held[key] = dict(sorted(merged.items()))
    # The models.dev time each held provider's history stops at, kept while the hold lasts,
    # so the history guard reads its later entries as news rather than rewrites.
    held["held"] = {provider: current.get("held", {}).get(provider) or current["source_committed_at"]
                    for provider in sorted(providers) if "source_committed_at" in current}
    return held


def write(data: dict[str, Any], output: Path) -> bool:
    """Write the price history if any tracked price changed; return whether it did."""
    if output.exists():
        current = json.loads(output.read_text())
        if all(current.get(key) == data[key]
               for key in ("schema_version", *_PER_PROVIDER)):
            return False
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    return True
