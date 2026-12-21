"""Compile the input data into the price snapshot that model_prices reads.

The inputs in data/ are models.dev price history, prices observed on official pages for
models models.dev does not list (observed.json), and the files that adjust them: corrections,
one-hour cache-write multiples, batch discounts, time-of-day schedules, name aliases, and
plans. Combining
them happens here, once, rather than in every client: each model's snapshot entry is its
final timeline, a list of intervals that each give the rates from their start. A client
looks rates up by time, so a client release prices any later snapshot of the same schema
correctly.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import asdict, replace
from datetime import datetime, timezone
from functools import cache
import json
from pathlib import Path
import re
import tomllib
from typing import Any

from model_prices import SCHEMA, THINKING, Rates, _modalities, _parse_time, _tiers

RATE_FIELDS = ("input", "output", "cache_read", "cache_read_explicit", "cache_write")

# Evaluated for usage before every recorded change, which takes a model's first price.
_EARLIEST = datetime.min.replace(tzinfo=timezone.utc)
# The mode that batch.toml derives from each model's standard rates.
BATCH = "batch"


# Whether the prices pricing pages state, which data/pages.json records from the readings,
# take precedence over models.dev's from each page's first reading. The daily job writes the file
# either way, and `model-prices readings shadow` compares the two builds.
PAGES_FIRST = True


def load_pages(data: Path) -> dict[tuple[str, str], list[dict]]:
    """The page entries data/pages.json records, by provider and model."""
    path = data / "pages.json"
    if not path.exists():
        return {}
    return {(provider, model): entries
            for provider, models in json.loads(path.read_text())["providers"].items()
            for model, entries in models.items()}


class _Inputs:
    """The merge rules over one set of input files."""

    def __init__(self, data: Path, pages: dict[tuple[str, str], list[dict]] | None = None):
        if pages is None and PAGES_FIRST:
            pages = load_pages(data)
        self.prices = json.loads((data / "prices.json").read_text())
        observed = data / "observed.json"
        for provider, models in (json.loads(observed.read_text())["providers"].items()
                                 if observed.exists() else ()):
            listed = self.prices["providers"].setdefault(provider, {})
            for model, entries in models.items():
                # A model read from its provider's pricing page is sold, even when models.dev
                # deleted its file, as it did a claude-mythos-5-1 file added by mistake.
                if self.prices["status"].get(provider, {}).get(model) == "removed":
                    del self.prices["status"][provider][model]
                # Once models.dev lists an observed model, its history takes over from its
                # first entry.
                start = _parse_time(listed[model][0]["valid_from"]) if model in listed else None
                listed[model] = [entry for entry in entries if start is None
                                 or _parse_time(entry["valid_from"]) < start] + listed.get(model, [])
        # A correction's `replaces` names models.dev's values, so it is compared with models.dev's
        # entries alone, before any page's prices are merged over them.
        self.recorded = json.loads(json.dumps(self.prices["providers"]))
        for (provider, model), entries in (pages or {}).items():
            listed = self.prices["providers"].setdefault(provider, {})
            listed[model] = _with_pages(listed.get(model, []), entries)
            if self.prices["status"].get(provider, {}).get(model) == "removed":
                del self.prices["status"][provider][model]
        # Regional factor rules, such as OpenAI's uplift, by provider and model, oldest first.
        self.region_rules: dict[str, dict[str, list[dict]]] = {}
        for item in sorted(tomllib.loads((data / "regions.toml").read_text())["region"],
                           key=lambda item: _parse_time(item["valid_from"])):
            for model in item["models"]:
                self.region_rules.setdefault(item["provider"], {}).setdefault(model, []).append(item)
        self.config = {name: tomllib.loads((data / name).read_text()) for name in (
            "aliases.toml", "batch.toml", "cache_writes.toml", "corrections.toml", "estimates.toml",
            "plans.toml", "tools.toml",
            "research_corrections.toml", "schedules.toml")}
        self.cache_write_1h = {item["provider"]: item["multiple"]
                               for item in self.config["cache_writes.toml"]["cache_write_1h"]}
        self.entry_times = cache(self._entry_times)
        self.corrections = cache(self._corrections)
        self.batches = cache(self._batches)

    def _batches(self, provider: str, model: str) -> tuple[tuple[datetime, dict], ...]:
        """The batch discounts that apply to the model, oldest first."""
        return tuple(sorted(
            ((_parse_time(item["valid_from"]), item) for item in self.config["batch.toml"]["batch"]
             if item["provider"] == provider and re.search(item.get("models", ""), model)),
            key=lambda pair: pair[0]))

    def batch(self, provider: str, model: str, at: datetime, corrected: bool) -> Rates | None:
        """Standard rates scaled by the batch discount in effect at `at`, dated by whichever
        of the two took effect later."""
        discount = [item for start, item in self.batches(provider, model) if start <= at]
        found = self.rates(provider, model, at, None, corrected) if discount else None
        if found is None:
            return None
        item = discount[-1]
        batched = _batched(found, item)
        if _parse_time(found.valid_from) >= _parse_time(item["valid_from"]):
            return batched
        return replace(batched, valid_from=item["valid_from"], source=item["source"],
                       valid_from_basis=item.get("valid_from_basis", "documented"))

    def _corrections(self, provider: str, model: str):
        return tuple(
            (_parse_time(item["valid_from"]),
             _parse_time(item["valid_until"]) if "valid_until" in item else None, item)
            # Hand corrections first, so they take precedence over researched ones.
            for name in ("corrections.toml", "research_corrections.toml")
            for item in self.config[name].get("correction", [])
            if item["provider"] == provider and item["model"] == model
        )

    def regions(self, provider: str, model: str, at: datetime,
                recorded: dict[str, float] | None) -> tuple[tuple[str, float], ...]:
        """A model's regional factors at `at`: models.dev's, with those of the regions.toml
        rule in effect then."""
        entries = self.region_rules.get(provider, {}).get(model, [])
        ruled = next((entry["regions"] for entry in reversed(entries)
                      if _parse_time(entry["valid_from"]) <= at), {})
        return _regions({**(recorded or {}), **ruled})

    def tools(self, provider: str, model: str, at: datetime,
              recorded: dict[str, float] | None) -> tuple[tuple[str, float], ...]:
        """A model's tool fees at `at`: models.dev's or a correction's, with the tools.toml
        rules in effect adding fees for tools those lack, never replacing one."""
        fees = dict(recorded or {})
        for item in self.config["tools.toml"].get("tool", []):
            if (item["provider"] == provider and _parse_time(item["valid_from"]) <= at
                    and re.search(item.get("models", ""), model)):
                for name, price in item["tools"].items():
                    fees.setdefault(name, float(price))
        return _regions(fees)

    def _entry_times(self, provider: str, model: str) -> tuple[datetime, ...]:
        entries = self.prices["providers"].get(provider, {}).get(model, [])
        return tuple(_parse_time(entry["valid_from"]) for entry in entries)

    def link(self, provider: str, model: str, at: datetime) -> str | None:
        """The model an alias points to at `at`, when the alias has no price of its own then."""
        link = self.prices["links"].get(provider, {}).get(model)
        times = self.entry_times(provider, model)
        return link if link and (not times or at < times[0]) else None

    def correction(self, provider: str, model: str, at: datetime,
                   mode: str | None = None) -> Rates | None:
        """The corrected rates at `at`; in a mode, only when the correction states that
        mode's prices."""
        for start, end, item in self.corrections(provider, model):
            if start <= at and (end is None or at < end):
                if "replaces" in item:
                    # An open-ended correction stops once models.dev records anything else;
                    # one for a model models.dev lacks, with an empty `replaces`, stops once
                    # models.dev lists the model, which a price read from the model's page,
                    # such as an announced change the page states, does not.
                    recorded = self.history(provider, model, at, None, rules=False, recorded=True)
                    if not item["replaces"]:
                        if recorded is not None and recorded.valid_from_basis != "first observed":
                            continue
                    elif recorded is None or any(
                            getattr(recorded, key) != (_modalities(value) if key == "modalities"
                                                       else _regions(value) if key == "tools"
                                                       else value)
                            for key, value in item["replaces"].items()):
                        continue
                values = {key: item.get(key) for key in (*RATE_FIELDS, "modalities", "regions", "tools")}
                tiers = item.get("tiers")
                if mode is not None:
                    if mode not in item.get("modes", {}):
                        return None
                    values, tiers = _in_stated_mode(values, tiers, item["modes"][mode])
                return Rates(
                    provider=provider, model=model, valid_from=item["valid_from"],
                    source=item["source"], **{**values, "modalities": _modalities(
                        values["modalities"]), "regions": self.regions(
                            provider, model, at, values["regions"]),
                       "tools": self.tools(provider, model, at, values["tools"])},
                    tiers=_tiers(tiers),
                    valid_from_basis="documented",
                )
        # An alias without its own history at this time takes the corrections of the model
        # it points to, just as it takes that model's price history.
        link = self.link(provider, model, at)
        return self.correction(provider, link, at, mode) if link else None

    def history(self, provider: str, model: str, at: datetime, mode: str | None,
                rules: bool = True, recorded: bool = False) -> Rates | None:
        """The price history's rates at `at`, with the tool fees tools.toml adds unless `rules`
        is False, as a correction's `replaces` compares them; `recorded` takes models.dev's
        entries without the prices pricing pages stated over them."""
        link = self.link(provider, model, at)
        if link:
            return self.history(provider, link, at, mode, rules, recorded)
        entries = (self.recorded if recorded else self.prices["providers"]).get(provider, {}).get(model, [])
        if not entries:
            return None
        # Usage before a model's first recorded price uses that first price.
        times = [_parse_time(entry["valid_from"]) for entry in entries]
        entry = entries[max(bisect_right(times, at) - 1, 0)]
        values = dict(entry["rates"])
        tiers = values.pop("tiers", None)
        modes = values.pop("modes", {})
        if mode is not None and mode not in modes and mode != THINKING:
            return None
        if mode in modes:
            values, tiers = _in_stated_mode(values, tiers, modes[mode])
        # An observed entry names its page, and is dated by the run that first saw it; a
        # scheduled one takes effect on the date a models.dev file or a page announces.
        return Rates(
            provider=provider, model=model, valid_from=entry["valid_from"],
            source=entry.get("source") or f"{self.prices['source']}/commit/{entry['commit']}",
            input=values["input"], output=values["output"],
            cache_read=values.get("cache_read"), cache_write=values.get("cache_write"),
            cache_read_explicit=values.get("cache_read_explicit"), tiers=_tiers(tiers),
            modalities=_modalities(values.get("modalities")),
            regions=self.regions(provider, model, at, values.get("regions")),
            tools=(self.tools(provider, model, at, values.get("tools")) if rules
                   else _regions(values.get("tools"))),
            valid_from_basis=("scheduled" if entry.get("scheduled") else "first observed"
                              if "source" in entry else "models.dev commit"),
        )

    def rates(self, provider: str, model: str, at: datetime, mode: str | None,
              corrected: bool) -> Rates | None:
        if mode == BATCH:
            return self.batch(provider, model, at, corrected)
        # Usage before the first recorded price takes that first price, corrected as it is.
        firsts = [times[0] for name in (model, self.prices["links"].get(provider, {}).get(model))
                  if name and (times := self.entry_times(provider, name))]
        # A model only corrections price starts at its first correction.
        starts = [start for start, _, _ in self.corrections(provider, model)]
        firsts = firsts or ([min(starts)] if starts else [])
        listed = max(at, min(firsts)) if firsts else at
        found = self.correction(provider, model, listed) if corrected else None
        stated = self.correction(provider, model, listed, mode) if found and mode else None
        if stated is not None:
            found = stated
        elif found is not None and mode is not None:
            # A correction without the mode's prices gives standard rates; the mode keeps its
            # models.dev ratio to them.
            standard, moded = (self.history(provider, model, at, name) for name in (None, mode))
            found = _in_mode(found, standard, moded) if moded is not None and standard else None
            if moded is None:
                return None
        found = found or self.history(provider, model, at, mode)
        if found is not None and provider in self.cache_write_1h:
            found = replace(found, cache_write_1h_multiple=self.cache_write_1h[provider])
        return found

    def change_times(self, provider: str, model: str) -> list[datetime]:
        """Every time at which the model's rates can change."""
        times: set[datetime] = set()
        for name in (model, self.prices["links"].get(provider, {}).get(model)):
            if name:
                times |= set(self.entry_times(provider, name))
                for start, end, _ in self.corrections(provider, name):
                    times |= {start} | ({end} if end else set())
        times |= {start for start, _ in self.batches(provider, model)}
        times |= {_parse_time(entry["valid_from"])
                  for entry in self.region_rules.get(provider, {}).get(model, [])}
        times |= {_parse_time(item["valid_from"]) for item in self.config["tools.toml"].get("tool", [])
                  if item["provider"] == provider and re.search(item.get("models", ""), model)}
        return sorted(times)

    def modes(self, provider: str, model: str) -> list[str]:
        found: set[str] = set()
        for name in (model, self.prices["links"].get(provider, {}).get(model)):
            for entry in self.prices["providers"].get(provider, {}).get(name or "", []):
                found |= set(entry["rates"].get("modes", {}))
        if self.batches(provider, model):
            found.add(BATCH)
        return sorted(found)


def _merged(base: dict[str, Any], stated: dict[str, Any]) -> dict[str, Any]:
    """Rates with the fields a page states over those of a models.dev entry: a tier, mode, or
    modality the page states replaces those fields of the entry's, and keeps the rest. A price
    the page shows rounded from the entry's keeps the entry's exact price."""
    merged = dict(base)
    for key, value in stated.items():
        if key == "tiers":
            # A page that states tiers states all of them, so a threshold it moved or dropped
            # leaves the entry's old tier out; a tier it keeps keeps the entry's other fields.
            tiers = {tier["above"]: tier for tier in base.get("tiers", [])}
            merged["tiers"] = sorted((_merged(tiers.get(tier["above"], {}), tier) for tier in value),
                                     key=lambda tier: tier["above"])
        elif key == "tools":
            merged[key] = {**base.get(key, {}), **value}
        elif key in {"modes", "modalities"}:
            merged[key] = {**base.get(key, {}), **{name: _merged(base.get(key, {}).get(name, {}), rates)
                                                   for name, rates in value.items()}}
        else:
            # A page may show a price rounded, as OpenAI shows $0.125 as $0.13, so a page price
            # that the entry's rounds to keeps the entry's.
            from model_prices.checks import _matches
            number = lambda item: isinstance(item, (int, float)) and not isinstance(item, bool)
            kept = (key != "above" and number(value) and number(base.get(key))
                    and _matches(base[key], value, 1e-9))
            merged[key] = base[key] if kept else value
    return merged


def _with_pages(entries: list[dict], pages: list[dict]) -> list[dict]:
    """A model's models.dev entries with the prices its pricing page stated from its first
    reading: before it, the entries as they are; from it, an entry wherever either changes,
    giving the page's prices over the entry's for the fields the page states, and dated and
    sourced by whichever changed."""
    first = _parse_time(pages[0]["valid_from"])
    times = sorted({_parse_time(entry["valid_from"]) for entry in (*entries, *pages)
                    if _parse_time(entry["valid_from"]) >= first})
    merged = [entry for entry in entries if _parse_time(entry["valid_from"]) < first]
    last = _parse_time(pages[-1]["valid_from"])
    for at in times:
        # A page that lists a model before models.dev does gets the model's first models.dev
        # entry as its base, as the published build extends that entry back over earlier times,
        # so the fields the page does not state, such as tool fees, are the same in both.
        base = next((entry for entry in reversed(entries) if _parse_time(entry["valid_from"]) <= at),
                    entries[0] if entries else None)
        page = next(entry for entry in reversed(pages) if _parse_time(entry["valid_from"]) <= at)
        # A change announced for after the page was last read, such as the end of a
        # launch price, is the page's own next price, which no reading has yet stated.
        if base is not None and base.get("scheduled") and at > last:
            # The page's own prices are left out, as a price set before the change, such as a
            # cache price at the old input price, may not hold after it.
            merged.append(base)
            continue
        dated = page if _parse_time(page["valid_from"]) == at else base
        entry = {key: value for key, value in dated.items() if key != "rates"}
        merged.append({**entry, "valid_from": at.isoformat().replace("+00:00", "Z"),
                       "rates": _merged(base["rates"] if base else {}, page["rates"])})
    return merged


def _in_stated_mode(values: dict[str, Any], tiers: list[dict] | None,
                    mode: dict[str, Any]) -> tuple[dict[str, Any], list[dict] | None]:
    """Standard rates with a mode's stated prices. The mode's tiers replace the fields they
    give in the standard tier of the same size, and a mode without tiers has none."""
    mode_tiers = {tier["above"]: tier for tier in mode.get("tiers", [])}
    stated = {key: value for key, value in mode.items() if key != "tiers"}
    # A mode that states its prices without modalities, such as Alibaba's thinking output,
    # prices text tokens at those prices too.
    if values.get("modalities") and "modalities" not in stated:
        text = {**values["modalities"]["text"],
                **{key: value for key, value in stated.items()
                   if key in {"input", "output", "cache_read"}}}
        stated["modalities"] = {**values["modalities"], "text": text}
    values = {**values, **stated}
    return values, [{**tier, **mode_tiers[tier["above"]]} for tier in tiers or []
                    if tier["above"] in mode_tiers] or None


def _in_mode(corrected: Rates, standard: Rates, moded: Rates) -> Rates:
    """Corrected rates in a mode, scaled by the mode's ratio to models.dev's standard rates."""
    def scaled(field: str) -> float | None:
        value, base, mode_value = (getattr(item, field) for item in (corrected, standard, moded))
        if value is None or not base or mode_value is None:
            return value
        # Rounded past float noise, so $0.4 scaled by $0.5 / $0.5 stays $0.4.
        return round(value * mode_value / base, 10)

    def ratio(field: str) -> float:
        base, mode_value = getattr(standard, field), getattr(moded, field)
        return mode_value / base if base and mode_value is not None else 1.0

    def by_modality(items):
        return tuple(replace(item, **{field: round(getattr(item, field) * ratio(field), 10)
                                      for field in ("input", "output", "cache_read")
                                      if getattr(item, field) is not None}) for item in items)
    modalities = by_modality(corrected.modalities)
    # Long-prompt tiers keep each price's ratio, as the mode's own tiers do.
    tiers = tuple(replace(tier, **{field: round(getattr(tier, field) * ratio(field), 10)
                                   for field in ("input", "output", "cache_read", "cache_write")
                                   if getattr(tier, field) is not None},
                          modalities=by_modality(tier.modalities))
                  for tier in corrected.tiers)
    return replace(corrected, **{field: scaled(field) for field in RATE_FIELDS}, tiers=tiers,
                   modalities=modalities)


def _regions(raw: dict[str, float] | None) -> tuple[tuple[str, float], ...]:
    return tuple(sorted((raw or {}).items()))


def _batched(found: Rates, item: dict[str, Any]) -> Rates:
    """Rates scaled by a batch discount: `multiple`, or a field's own `FIELD_multiple`."""
    factors = {field: item.get(f"{field}_multiple", item["multiple"]) for field in RATE_FIELDS}

    def scaled(rates: Any) -> dict[str, float | None]:
        return {field: None if getattr(rates, field) is None else getattr(rates, field) * factor
                for field, factor in factors.items()}
    def by_modality(items):
        return tuple(replace(item, **{field: getattr(item, field) * factors[field]
                                      for field in ("input", "output", "cache_read")
                                      if getattr(item, field) is not None}) for item in items)
    return replace(found, **scaled(found),
                   tiers=tuple(replace(tier, **scaled(tier), modalities=by_modality(tier.modalities))
                               for tier in found.tiers),
                   modalities=by_modality(found.modalities))


def _stored(found: Rates | None, model: str) -> dict[str, Any] | None:
    """Rates as a snapshot stores them: without the provider, which the key gives, without
    fields a lookup fills in, and without unset values."""
    if found is None:
        return None
    stored = {key: value for key, value in asdict(found).items()
              if key not in {"provider", "period", "removed_suffix"}
              and value is not None and value != () and key != "region"}
    if found.model == model:
        del stored["model"]
    if "tiers" in stored:
        stored["tiers"] = [{key: _by_modality(value) if key == "modalities" else value
                            for key, value in tier.items() if value is not None and value != ()}
                           for tier in stored["tiers"]]
    for key in ("regions", "tools"):
        if key in stored:
            stored[key] = dict(stored[key])
    if "modalities" in stored:
        stored["modalities"] = _by_modality(stored["modalities"])
    return stored


def _by_modality(items: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Prices by modality as a snapshot stores them, {"audio": {"input": 32.0}}."""
    return {item["modality"]: {key: value for key, value in item.items()
                               if key != "modality" and value is not None} for item in items}


def _timeline(inputs: _Inputs, provider: str, model: str, mode: str | None) -> list[dict]:
    """The intervals of one model's rates: each applies from its start until the next, and
    the first, with no start, also to every earlier time. An interval's rates are null when
    the model is not offered in that mode then. `recorded`, present only when it differs,
    is what models.dev alone listed."""
    intervals: list[dict] = []
    for at in (_EARLIEST, *inputs.change_times(provider, model)):
        effective = _stored(inputs.rates(provider, model, at, mode, True), model)
        recorded = _stored(inputs.rates(provider, model, at, mode, False), model)
        interval: dict[str, Any] = {"start": None if at is _EARLIEST else
                                    at.isoformat().replace("+00:00", "Z"), "rates": effective}
        # models.dev records no batch prices, so a batch interval has nothing to compare.
        if recorded != effective and mode != BATCH:
            interval["recorded"] = recorded
        if intervals and {**intervals[-1], "start": None} == {**interval, "start": None}:
            continue
        intervals.append(interval)
    return intervals


def build(data: Path, pages: dict[tuple[str, str], list[dict]] | None = None) -> dict[str, Any]:
    """The snapshot content of the inputs in `data`, without its updated_at time. `pages`
    gives, for a provider and model, the prices its pricing page stated over time, as entries
    with the time each was first read, its page as `source`, and its stated `rates`."""
    inputs = _Inputs(data, pages)
    prices: dict[str, dict[str, dict[str, list]]] = {}
    # Models that only corrections price, because models.dev lacks them and no page lists
    # them as rows, such as Tencent's translation models.
    corrected = {(item["provider"], item["model"]) for name in ("corrections.toml",
                                                                 "research_corrections.toml")
                 for item in inputs.config[name].get("correction", [])}
    for provider in sorted({*inputs.prices["providers"], *inputs.prices["links"]}):
        models = {*inputs.prices["providers"].get(provider, {}),
                  *inputs.prices["links"].get(provider, {}),
                  *(model for listed, model in corrected if listed == provider)}
        prices[provider] = {
            model: {mode or "standard": _timeline(inputs, provider, model, mode)
                    for mode in (None, *inputs.modes(provider, model))}
            for model in sorted(models)
        }
    return {
        "schema": SCHEMA,
        "models_dev": {"source": inputs.prices["source"],
                       "commit": inputs.prices["source_commit"],
                       "committed_at": inputs.prices["source_committed_at"],
                       **({"held": inputs.prices["held"]} if inputs.prices.get("held") else {})},
        "prices": prices,
        "bases": inputs.prices["bases"],
        # Models models.dev marks deprecated or no longer lists, as "deprecated" or "removed".
        "status": inputs.prices["status"],
        "aliases": inputs.config["aliases.toml"],
        "schedules": inputs.config["schedules.toml"],
        "plans": inputs.config["plans.toml"].get("plan", []),
        # Stand-in rates for models with no per-token price, returned only on request.
        "estimates": inputs.config["estimates.toml"].get("estimate", []),
    }


# The rate and tier fields releases up to 0.0.5 know. They build each rate entry from all of
# its fields and raise on any other, so the schema 1 snapshot keeps exactly these.
V1_RATE_FIELDS = frozenset({
    "model", "valid_from", "source", "input", "output", "cache_read", "cache_write", "tiers",
    "valid_from_basis", "cache_write_1h_multiple"})
V1_TIER_FIELDS = frozenset({"above", "input", "output", "cache_read", "cache_write"})


def as_v1(snapshot: dict[str, Any]) -> dict[str, Any]:
    """The schema 1 snapshot of a schema 2 one: the same prices and updated_at, without the
    rate fields schema 1 readers do not know."""
    def rates(stored: dict[str, Any] | None) -> dict[str, Any] | None:
        if stored is None:
            return None
        kept = {key: value for key, value in stored.items() if key in V1_RATE_FIELDS}
        if "tiers" in kept:
            kept["tiers"] = [{key: value for key, value in tier.items() if key in V1_TIER_FIELDS}
                             for tier in kept["tiers"]]
        return kept

    prices = {
        provider: {model: {mode: [
            {**interval, "rates": rates(interval["rates"]),
             **({"recorded": rates(interval["recorded"])} if "recorded" in interval else {})}
            for interval in intervals] for mode, intervals in timelines.items()}
            for model, timelines in models.items()}
        for provider, models in snapshot["prices"].items()}
    return {**snapshot, "schema": 1, "prices": prices}


def serialize(snapshot: dict[str, Any]) -> bytes:
    return (json.dumps(snapshot, indent=1, sort_keys=True, ensure_ascii=False) + "\n").encode()


def write(data: Path, output: Path, now: datetime | None = None) -> bool:
    """Compile `data` into `output`; return whether its content changed.

    updated_at records when the content last changed, so recompiling unchanged inputs
    leaves the file, and its hash, as they were.
    """
    content = build(data)
    if output.exists():
        current = json.loads(output.read_text())
        if {key: value for key, value in current.items() if key != "updated_at"} == content:
            return False
    stamp = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    content["updated_at"] = stamp.isoformat().replace("+00:00", "Z")
    output.write_bytes(serialize(content))
    return True
