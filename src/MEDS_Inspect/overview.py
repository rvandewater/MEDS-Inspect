"""A headless, aggregate-only overview ("dataset card") of any MEDS dataset.

The card answers, before anyone defines a prediction task: how big is this dataset, how is it split, which
years does it cover, how much history does a subject have, which code namespaces and event families
(admissions, deaths, labs, ...) does it contain, which codes carry numeric or text values, and what will
limit task definition here.

This module imports only the standard library and Polars (never Dash), so other tools can use it without
the app. It reads the dataset with lazy scans collected on the streaming engine, in a fixed number of
passes that does not grow with the number of codes.

Privacy is by construction, and it is k-suppression, **not** differential privacy:

- every subject count below ``min_subjects`` (default 20) is reported as ``null`` (unknown), never as 0;
- an event count is reported only for a group whose subject count is reported;
- rare namespaces, codes and time buckets are pooled; a pool is reported only when it has enough subjects;
- no subject id, no timestamp finer than the chosen bucket (year or quarter), no value of
  ``numeric_value`` or ``text_value``, and no minimum or maximum of anything per subject leaves this module;
- quantiles are reported only when at least ``min_subjects`` subjects lie on each side of them.

What it does not protect against is listed in :data:`PRIVACY_NOTES` and repeated in every card.

Event families are detected with regular expressions on code names (:data:`DEFAULT_FAMILY_RULES`). That is
a heuristic about naming, not a clinical statement; pass your own rules to override it.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import inspect
import json
import math
import sys
import warnings
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

import polars as pl

SCHEMA_VERSION = "1.0.0"
LEVELS = ("credentialed", "public")
CARD_KIND = "meds-dataset-card"
CARD_FILENAME = "dataset_card.json"
SCHEMA_FILENAME = "dataset_card.schema.json"
TOOL = "MEDS-Inspect"

RARE = "__RARE__"
OTHER = "__OTHER__"
UNCLASSIFIED = "unclassified"
BIRTH = "birth"

# Ordered: a code belongs to the first family one of whose patterns it matches (case-insensitive, searched
# from the start of the code). These are naming conventions of MEDS ETLs, nothing more.
DEFAULT_FAMILY_RULES: list[dict[str, Any]] = [
    {"family": "birth", "patterns": [r"^MEDS_BIRTH", r"^BIRTH"]},
    {"family": "death", "patterns": [r"^MEDS_DEATH", r"^DEATH"]},
    {"family": "icu_stay", "patterns": [r"^ICU_(ADMISSION|DISCHARGE|STAY)", r"^ICU/"]},
    {
        "family": "ed_visit",
        "patterns": [
            r"^ED_(REGISTRATION|OUT|ADMISSION|DISCHARGE|VISIT)",
            r"^EMERGENCY",
        ],
    },
    {
        "family": "admission",
        "patterns": [
            r"^(HOSPITAL_)?ADMISSION",
            r"^VISIT(_START)?/",
            r"^ENCOUNTER_START",
        ],
    },
    {
        "family": "discharge",
        "patterns": [r"^(HOSPITAL_)?DISCHARGE", r"^VISIT_END", r"^ENCOUNTER_END"],
    },
    {"family": "transfer", "patterns": [r"^TRANSFER"]},
    {"family": "labs", "patterns": [r"^LAB", r"^LOINC"]},
    {
        "family": "vitals",
        "patterns": [
            r"^VITAL",
            r"^CHART",
            r"^SUBJECT_WEIGHT",
            r"^(BLOOD PRESSURE|HEART RATE|WEIGHT|HEIGHT|BMI|TEMPERATURE|SPO2|RESPIRATORY RATE)\b",
        ],
    },
    {
        "family": "procedures",
        "patterns": [r"^PROCEDURE", r"^CPT", r"^HCPCS", r"^ICD(9|10)?(PCS|PROC)"],
    },
    {
        "family": "diagnoses",
        "patterns": [r"^DIAGNOSIS", r"^ICD", r"^SNOMED", r"^CONDITION"],
    },
    {
        "family": "medications",
        "patterns": [
            r"^MEDICATION",
            r"^DRUG",
            r"^RXNORM",
            r"^NDC",
            r"^ATC",
            r"^INFUSION",
            r"^PRESCRIPTION",
        ],
    },
    {
        "family": "demographics",
        "patterns": [r"^(GENDER|SEX|RACE|ETHNICITY|LANGUAGE|MARITAL|INSURANCE)"],
    },
]

FOLLOW_UP_DAYS = (30, 90, 180, 365, 730, 1825, 3650)
QUANTILES = (0.1, 0.25, 0.5, 0.75, 0.9)
EVENT_BINS = ((1, 9), (10, 99), (100, 999), (1000, 9999), (10000, None))
UNIT_COLUMNS = ("unit", "units", "valueuom", "unit_of_measure")
SPLIT_COLUMNS = ("split",)
STANDARD_SPLITS = ("train", "tuning", "held_out")
DATASET_JSON_KEYS = (
    "dataset_name",
    "dataset_version",
    "etl_name",
    "etl_version",
    "meds_version",
)

PRIVACY_NOTES = [
    "k-suppression only: this is not differential privacy and gives no formal guarantee.",
    "A count of subjects below min_subjects is null (unknown), never 0; a true 0 is reported as 0.",
    (
        "An event count is given only for a group whose subject count is given. The event count of a pool "
        "that is withheld can still be bounded by subtracting the reported groups from the total."
    ),
    (
        "Counts from two cards of the same dataset made with different parameters can be compared; make one "
        "card per dataset and threshold."
    ),
    (
        "Code names, namespace names and unit strings are released when at least min_subjects subjects have "
        "them. A dataset whose code names embed patient-level text is not safe to summarize this way."
    ),
]


@dataclass(frozen=True)
class OverviewConfig:
    """How a card is computed. Every field is recorded in the card's provenance."""

    # Small-cell threshold: subject counts below it are unknown. 20 matches suMEDS and Ask-MEDS; 1 turns
    # suppression off, which is only right for openly licensed data.
    min_subjects: int = 20
    # "year" or "quarter": the finest time resolution in the card.
    time_bucket: str = "year"
    # Most common released codes listed per namespace (0: none).
    top_codes: int = 5
    # Namespaces listed; the rest (by events) are pooled as "__OTHER__".
    max_namespaces: int = 100
    # What separates a code's namespace from the rest ("//" or "/"); None: detected from the codes.
    delimiter: str | None = None
    # Ordered [{"family": ..., "patterns": [...]}]; None: DEFAULT_FAMILY_RULES.
    family_rules: list[dict[str, Any]] | None = None
    # Longest code description copied from metadata/codes.parquet.
    description_chars: int = 80
    # Calendar years outside this range are called implausible (date-shifted or synthetic timestamps).
    plausible_years: tuple[int, int] = (1900, 2100)
    # "credentialed": the detailed card, for people who may use the dataset. "public": the coarse card
    # (names, order-of-magnitude bands, time span, families; no count), see ``coarsen``.
    level: str = "credentialed"
    # The dataset's id in the system that serves the card (default: the root folder's name).
    dataset_id: str | None = None
    # When the card was made (ISO 8601, UTC); None: now. It is the one field the content hash leaves out.
    generated_at: str | None = None
    # The program that makes the card, when this module is used from another tool (default: MEDS-Inspect).
    tool: str | None = None
    tool_version: str | None = None

    def __post_init__(self):
        if self.level not in LEVELS:
            raise ValueError(f"level must be one of {LEVELS}.")
        if self.min_subjects < 1:
            raise ValueError("min_subjects must be at least 1.")
        if self.time_bucket not in ("year", "quarter"):
            raise ValueError("time_bucket must be 'year' or 'quarter'.")
        if self.delimiter is not None and not self.delimiter:
            raise ValueError(
                "delimiter must be a non-empty string, or None to detect it."
            )


@dataclass
class _Found:
    """What is on disk, before any data is read."""

    root: Path
    shards: list[Path]
    split_dirs: dict[str, list[Path]]
    schema: dict[str, Any]
    subject_column: str
    data_bytes: int
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------------------------------------
# Suppression


def suppress(value: int | None, k: int) -> int | None:
    """A count, or ``None`` (unknown) when it is a small cell. A true zero stays zero.

    >>> [suppress(v, 20) for v in (0, 1, 19, 20, 500, None)]
    [0, None, None, 20, 500, None]
    """
    if value is None:
        return None
    value = int(value)
    return None if 0 < value < k else value


def suppress_subset(value: int | None, total: int | None, k: int) -> int | None:
    """A count of subjects within a reported total: unknown when it or its complement is a small cell.

    >>> [suppress_subset(v, 100, 20) for v in (0, 5, 50, 95, 100)]
    [0, None, 50, None, 100]
    """
    shown = suppress(value, k)
    if shown is None or total is None:
        return None
    return None if 0 < total - shown < k else shown


def suppress_partition(counts: list[int], k: int) -> list[int | None]:
    """Counts of subjects that add up to a reported total, with small cells unknown.

    When exactly one cell is small it could be found by subtraction, so the smallest other non-zero cell is
    withheld with it (secondary suppression).

    >>> suppress_partition([80, 10, 10], 20)
    [80, None, None]
    >>> suppress_partition([80, 5, 30], 20)
    [80, None, None]
    >>> suppress_partition([80, 0, 30], 20)
    [80, 0, 30]
    """
    shown: list[int | None] = [suppress(c, k) for c in counts]
    if sum(value is None for value in shown) == 1:
        rest = [(c, i) for i, c in enumerate(counts) if shown[i] is not None and c > 0]
        if rest:
            shown[min(rest)[1]] = None
    return shown


def _fraction(part: int | None, whole: int | None, digits: int = 4) -> float | None:
    if part is None or not whole:
        return None
    return round(part / whole, digits)


# ---------------------------------------------------------------------------------------------------------
# Reading the dataset


def _discover(root: Path) -> _Found:
    root = Path(root).expanduser()
    data_dir = root / "data"
    if not data_dir.is_dir():
        raise FileNotFoundError(
            f"{root.name!r} is not a MEDS dataset root: it has no data/ folder."
        )
    shards = sorted(data_dir.rglob("*.parquet"))
    if not shards:
        raise FileNotFoundError(f"{root.name!r} has no parquet files under data/.")
    split_dirs: dict[str, list[Path]] = {}
    data_bytes = 0
    for shard in shards:
        data_bytes += shard.stat().st_size
        parts = shard.relative_to(data_dir).parts
        if len(parts) > 1:
            split_dirs.setdefault(parts[0], []).append(shard)
    schema = dict(pl.read_parquet_schema(shards[0]))
    notes = []
    if "subject_id" in schema:
        subject_column = "subject_id"
    elif "patient_id" in schema:
        subject_column = "patient_id"
        notes.append(
            "The data uses patient_id (MEDS before 0.3.3) instead of subject_id."
        )
    else:
        raise ValueError("The data has neither a subject_id nor a patient_id column.")
    for required in ("time", "code"):
        if required not in schema:
            raise ValueError(f"The data has no {required} column.")
    return _Found(root, shards, split_dirs, schema, subject_column, data_bytes, notes)


def _scan(paths: list[Path], found: _Found) -> pl.LazyFrame:
    """The columns the card needs from ``paths``, as flags and ids: no value leaves this function."""
    supported = inspect.signature(pl.scan_parquet).parameters
    options: dict[str, Any] = {}
    # Shards written at different times may differ in their optional columns.
    if "missing_columns" in supported:
        options["missing_columns"] = "insert"
    if "extra_columns" in supported:
        options["extra_columns"] = "ignore"
    frame = pl.scan_parquet([str(path) for path in paths], **options)
    schema = found.schema
    if "numeric_value" in schema:
        numeric = pl.col("numeric_value").cast(pl.Float64, strict=False)
        has_numeric = numeric.is_not_null() & numeric.is_not_nan()
    else:
        has_numeric = pl.lit(False)
    if "text_value" in schema:
        text = pl.col("text_value").cast(pl.String, strict=False)
        has_text = text.is_not_null() & (text.str.len_bytes() > 0)
    else:
        has_text = pl.lit(False)
    time = pl.col("time").cast(pl.Datetime("us"), strict=False)
    return frame.select(
        pl.col(found.subject_column).alias("subject_id"),
        time.alias("time"),
        pl.col("code").cast(pl.String).alias("code"),
        has_numeric.alias("has_numeric"),
        has_text.alias("has_text"),
    )


def _collect(frame: pl.LazyFrame) -> pl.DataFrame:
    try:
        return frame.collect(engine="streaming")
    except TypeError:  # Polars before the engine argument
        return frame.collect(streaming=True)


def _collect_all(frames: list[pl.LazyFrame]) -> list[pl.DataFrame]:
    """Several aggregates of one scan, collected together so that Polars can share the scan."""
    try:
        return pl.collect_all(frames, engine="streaming")
    except TypeError:
        return pl.collect_all(frames)


def _bucket(config: OverviewConfig) -> pl.Expr:
    """The time bucket as a sortable integer: the year, or year * 10 + quarter."""
    year = pl.col("time").dt.year().cast(pl.Int64)
    if config.time_bucket == "year":
        return year
    return year * 10 + pl.col("time").dt.quarter().cast(pl.Int64)


def _bucket_label(value: int, config: OverviewConfig) -> str:
    return (
        str(value) if config.time_bucket == "year" else f"{value // 10}-Q{value % 10}"
    )


def _bucket_year(value: int, config: OverviewConfig) -> int:
    return value if config.time_bucket == "year" else value // 10


# ---------------------------------------------------------------------------------------------------------
# Codes, namespaces and families


def detect_delimiter(codes: pl.Series) -> str | None:
    """``"//"`` or ``"/"`` when most distinct codes contain it, else ``None`` (codes have no namespace).

    >>> detect_delimiter(pl.Series(["LAB//1//mg", "MEDS_DEATH", "DIAGNOSIS//ICD//9//4280"]))
    '//'
    >>> detect_delimiter(pl.Series(["SNOMED/1", "LOINC/2", "RxNorm/3"]))
    '/'
    >>> detect_delimiter(pl.Series(["4280", "25000"])) is None
    True
    """
    if not len(codes):
        return None
    for delimiter in ("//", "/"):
        if codes.str.contains(delimiter, literal=True).mean() >= 0.5:
            return delimiter
    return None


def _family_expr(rules: list[dict[str, Any]]) -> pl.Expr:
    expr = pl.lit(UNCLASSIFIED)
    for rule in reversed(rules):
        pattern = "(?i)" + "|".join(f"(?:{p})" for p in rule["patterns"])
        expr = (
            pl.when(pl.col("code").str.contains(pattern))
            .then(pl.lit(rule["family"]))
            .otherwise(expr)
        )
    return expr


def _check_rules(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    checked = []
    for rule in rules:
        family, patterns = rule.get("family"), rule.get("patterns")
        if not isinstance(family, str) or not family or family == UNCLASSIFIED:
            raise ValueError(
                f"A family rule needs a 'family' name other than {UNCLASSIFIED!r}."
            )
        if (
            not isinstance(patterns, list)
            or not patterns
            or not all(isinstance(p, str) for p in patterns)
        ):
            raise ValueError(
                f"Family rule {family!r} needs a list of regex 'patterns'."
            )
        checked.append({"family": family, "patterns": list(patterns)})
    return checked


def load_family_rules(path: str | Path) -> list[dict[str, Any]]:
    """Family rules from a JSON file: ``{"extend_default": bool, "families": [{"family", "patterns"}]}``.

    With ``extend_default`` (the default) the file's rules are tried first and the built-in ones after.
    """
    content = json.loads(Path(path).read_text(encoding="utf-8"))
    rules = _check_rules(content.get("families") or [])
    if content.get("extend_default", True):
        named = {rule["family"] for rule in rules}
        rules += [rule for rule in DEFAULT_FAMILY_RULES if rule["family"] not in named]
    return rules


def _code_table(
    per_code: pl.DataFrame, config: OverviewConfig, rules: list[dict[str, Any]]
):
    """Per distinct code: its namespace, family and whether it may be released."""
    k = config.min_subjects
    delimiter = config.delimiter or detect_delimiter(per_code["code"])
    if delimiter:
        namespace = pl.col("code").str.split(delimiter).list.first()
    else:
        namespace = pl.col("code")
    table = per_code.with_columns(
        namespace.alias("raw_namespace"),
        _family_expr(rules).alias("family"),
        (pl.col("subjects") >= k).alias("released"),
        (pl.col("numeric_subjects") >= k).alias("numeric_released"),
        (pl.col("text_subjects") >= k).alias("text_released"),
    )
    # Only the largest namespaces are listed by name; the others are pooled before any subject is counted.
    ranked = (
        table.group_by("raw_namespace")
        .agg(pl.col("events").sum())
        .sort(["events", "raw_namespace"], descending=[True, False])
        .head(config.max_namespaces)["raw_namespace"]
    )
    table = table.with_columns(
        pl.when(pl.col("raw_namespace").is_in(ranked.to_list()))
        .then(pl.col("raw_namespace"))
        .otherwise(pl.lit(OTHER))
        .alias("namespace")
    )
    return table, delimiter


# ---------------------------------------------------------------------------------------------------------
# Sections


def _quantiles(values: pl.Series, k: int) -> dict[str, float | None]:
    """Quantiles with at least ``k`` subjects on each side; the others are unknown."""
    values = values.drop_nulls()
    n = len(values)
    out = {}
    for q in QUANTILES:
        enough = math.floor(n * min(q, 1 - q)) >= k
        out[f"p{int(q * 100)}"] = (
            float(values.quantile(q, interpolation="lower")) if enough else None
        )
    return out


def _density(subjects: pl.DataFrame, k: int) -> dict:
    total = subjects.height
    timed = subjects.filter(pl.col("first").is_not_null())
    span = timed.with_columns(
        ((pl.col("last") - pl.col("first")).dt.total_seconds() // 86400).alias("span")
    )
    with_span = suppress(timed.height, k)
    follow_up = []
    for days in FOLLOW_UP_DAYS:
        count = suppress_subset(
            span.filter(pl.col("span") >= days).height, timed.height, k
        )
        follow_up.append(
            {
                "days": days,
                "subjects": count,
                "fraction": _fraction(count, timed.height) if with_span else None,
            }
        )
    bins = []
    counts = []
    for low, high in EVENT_BINS:
        inside = pl.col("events") >= low
        if high is not None:
            inside = inside & (pl.col("events") <= high)
        counts.append(subjects.filter(inside).height)
        bins.append(f"{low}-{high}" if high is not None else f"{low}+")
    shown = suppress_partition(counts, k)
    return {
        "span_excludes_families": [BIRTH],
        "subjects": suppress(total, k),
        "subjects_with_observed_events": suppress_subset(timed.height, total, k),
        "events_per_subject": _quantiles(subjects["events"], k),
        "timestamps_per_subject": _quantiles(timed["timestamps"], k),
        "observed_span_days": _quantiles(span["span"], k),
        "subjects_with_span_at_least": follow_up,
        "events_per_subject_histogram": [
            {"events": b, "subjects": s} for b, s in zip(bins, shown)
        ],
    }


def _splits(found: _Found, subjects: pl.DataFrame, k: int) -> dict:
    """Subjects and events per split: from metadata/subject_splits.parquet, else from the data folders."""
    path = found.root / "metadata" / "subject_splits.parquet"
    assigned = None
    source = "none"
    if path.is_file():
        schema = pl.read_parquet_schema(path)
        id_column = next((c for c in ("subject_id", "patient_id") if c in schema), None)
        split_column = next((c for c in SPLIT_COLUMNS if c in schema), None)
        if id_column and split_column:
            assigned = _collect(
                pl.scan_parquet(path).select(
                    pl.col(id_column).alias("subject_id"),
                    pl.col(split_column).cast(pl.String).alias("split"),
                )
            ).unique("subject_id", keep="first", maintain_order=True)
            source = "metadata/subject_splits.parquet"
    if assigned is None and 1 < len(found.split_dirs) <= 20:
        # One small aggregate per top-level folder of data/: which subjects it holds.
        frames = [
            _collect(_scan(paths, found).select("subject_id").unique()).with_columns(
                pl.lit(name).alias("split")
            )
            for name, paths in sorted(found.split_dirs.items())
        ]
        assigned = pl.concat(frames).unique(
            "subject_id", keep="first", maintain_order=True
        )
        source = "data directory"
    if assigned is None:
        return {"source": source, "items": [], "unassigned_subjects": None}
    try:
        assigned = assigned.with_columns(
            pl.col("subject_id").cast(subjects.schema["subject_id"])
        )
    except (
        pl.exceptions.PolarsError,
        TypeError,
        ValueError,
    ):  # ids of another type: no subject can be matched
        return {"source": source, "items": [], "unassigned_subjects": None}
    joined = subjects.join(assigned, on="subject_id", how="left")
    per_split = (
        joined.filter(pl.col("split").is_not_null())
        .group_by("split")
        .agg(pl.len().alias("subjects"), pl.col("events").sum().alias("events"))
        .sort("split")
    )
    unassigned = joined.filter(pl.col("split").is_null()).height
    shown = suppress_partition(per_split["subjects"].to_list() + [unassigned], k)
    items = []
    for row, count in zip(per_split.iter_rows(named=True), shown):
        items.append(
            {
                "split": row["split"],
                "subjects": count,
                "events": int(row["events"]) if count is not None else None,
                "fraction_of_subjects": _fraction(count, subjects.height),
            }
        )
    return {"source": source, "items": items, "unassigned_subjects": shown[-1]}


def _time_coverage(buckets: pl.DataFrame, pools: dict, config: OverviewConfig) -> dict:
    k = config.min_subjects
    buckets = buckets.filter(pl.col("bucket").is_not_null()).sort("bucket")
    released = buckets.filter(pl.col("subjects") >= k)
    rare = buckets.filter(pl.col("subjects") < k)
    items = [
        {
            "bucket": _bucket_label(row["bucket"], config),
            "events": int(row["events"]),
            "subjects": int(row["subjects"]),
        }
        for row in released.iter_rows(named=True)
    ]
    pooled = None
    if rare.height:
        subjects = suppress(pools.get("bucket_subjects"), k)
        pooled = {
            "buckets": rare.height,
            "subjects": subjects,
            "events": int(rare["events"].sum()) if subjects is not None else None,
        }
    years = [_bucket_year(value, config) for value in released["bucket"].to_list()]
    low, high = config.plausible_years
    return {
        "bucket": config.time_bucket,
        "excludes_families": [BIRTH],
        "first_bucket": items[0]["bucket"] if items else None,
        "last_bucket": items[-1]["bucket"] if items else None,
        "span_years": (max(years) - min(years) + 1) if years else None,
        "implausible_years": bool(years) and (min(years) < low or max(years) > high),
        "items": items,
        "pooled_rare": pooled,
    }


def _namespaces(
    table: pl.DataFrame,
    subjects_by: dict[str, int],
    pools: dict,
    delimiter,
    descriptions,
    config,
):
    k = config.min_subjects
    grouped = (
        table.group_by("namespace")
        .agg(
            pl.len().alias("codes"),
            pl.col("released").sum().alias("codes_released"),
            pl.col("numeric_released").sum().alias("codes_numeric"),
            pl.col("text_released").sum().alias("codes_text"),
            (pl.col("released") & (pl.col("static_events") == pl.col("events")))
            .sum()
            .alias("codes_static"),
            pl.col("events").sum().alias("events"),
            pl.col("events")
            .filter(pl.col("numeric_released"))
            .sum()
            .alias("numeric_basis"),
            pl.col("numeric_events")
            .filter(pl.col("numeric_released"))
            .sum()
            .alias("numeric_events"),
            pl.col("text_events")
            .filter(pl.col("text_released"))
            .sum()
            .alias("text_events"),
            pl.col("static_events").sum().alias("static_events"),
            pl.col("family").unique().sort().alias("families"),
        )
        .sort(["events", "namespace"], descending=[True, False])
    )
    items, rare_names = [], []
    for row in grouped.iter_rows(named=True):
        name = row["namespace"]
        subjects = subjects_by.get(name, 0)
        if name == OTHER:
            continue
        if subjects < k:
            rare_names.append(name)
            continue
        events = int(row["events"])
        item = {
            "namespace": name,
            "subjects": int(subjects),
            "events": events,
            "codes": int(row["codes"]),
            "codes_released": int(row["codes_released"]),
            "codes_with_numeric_values": int(row["codes_numeric"]),
            "codes_with_text_values": int(row["codes_text"]),
            "codes_static": int(row["codes_static"]),
            "numeric_events": int(row["numeric_events"]),
            "text_events": int(row["text_events"]),
            "static_events": int(row["static_events"]),
            "value_modality": _modality(
                row["numeric_events"], row["text_events"], events
            ),
            "families": row["families"],
            "top_codes": _top_codes(
                table.filter(pl.col("namespace") == name), descriptions, config
            ),
        }
        items.append(item)
    rare = table.filter(pl.col("namespace").is_in(rare_names))
    pooled_rare = None
    if rare_names:
        subjects = suppress(pools.get("namespace_subjects"), k)
        pooled_rare = {
            "namespaces": len(rare_names),
            "codes": rare.height,
            "subjects": subjects,
            "events": int(rare["events"].sum()) if subjects is not None else None,
        }
    other = table.filter(pl.col("namespace") == OTHER)
    pooled_other = None
    if other.height:
        subjects = suppress(subjects_by.get(OTHER, 0), k)
        pooled_other = {
            "namespaces": other["raw_namespace"].n_unique(),
            "codes": other.height,
            "subjects": subjects,
            "events": int(other["events"].sum()) if subjects is not None else None,
        }
    return {
        "delimiter": delimiter,
        "detection": "prefix of the code before the delimiter"
        if delimiter
        else "none: codes have no prefix",
        "items": items,
        "pooled_rare": pooled_rare,
        "pooled_other": pooled_other,
    }


def _modality(numeric_events: int, text_events: int, events: int) -> str:
    """A coarse label from the share of events with a value (0.8 and 0.05 are this function's thresholds)."""
    if not events:
        return "none"
    numeric, text = numeric_events / events, text_events / events
    if numeric >= 0.8 and text < 0.05:
        return "numeric"
    if text >= 0.8 and numeric < 0.05:
        return "text"
    if numeric < 0.05 and text < 0.05:
        return "none"
    return "mixed"


def _top_codes(
    codes: pl.DataFrame, descriptions: dict[str, str], config: OverviewConfig
) -> list[dict]:
    if config.top_codes <= 0:
        return []
    top = (
        codes.filter(pl.col("released"))
        .sort(["subjects", "events", "code"], descending=[True, True, False])
        .head(config.top_codes)
    )
    out = []
    for row in top.iter_rows(named=True):
        item = {
            "code": row["code"],
            "subjects": int(row["subjects"]),
            "events": int(row["events"]),
            "numeric_events": int(row["numeric_events"])
            if row["numeric_released"]
            else None,
            "text_events": int(row["text_events"]) if row["text_released"] else None,
            "static": row["static_events"] == row["events"],
        }
        if row["numeric_subjects"] == 0:
            item["numeric_events"] = 0
        if row["text_subjects"] == 0:
            item["text_events"] = 0
        if row["code"] in descriptions:
            item["description"] = descriptions[row["code"]]
        out.append(item)
    return out


def _families(
    table: pl.DataFrame,
    subjects_by: dict[str, int],
    shown_namespaces: set[str],
    rules,
    k: int,
) -> dict:
    grouped = {
        row["family"]: row
        for row in table.group_by("family")
        .agg(
            pl.len().alias("codes"),
            pl.col("released").sum().alias("codes_released"),
            pl.col("events").sum().alias("events"),
            pl.col("timed_events").sum().alias("timed_events"),
            pl.col("midnight_events").sum().alias("midnight_events"),
            pl.col("namespace").unique().sort().alias("namespaces"),
        )
        .iter_rows(named=True)
    }
    items = []
    for family in [rule["family"] for rule in rules] + [UNCLASSIFIED]:
        row = grouped.get(family)
        subjects = subjects_by.get(family, 0)
        if row is None or subjects == 0:
            items.append(
                {
                    "family": family,
                    "status": "not_detected",
                    "subjects": 0,
                    "events": 0,
                    "codes": 0,
                }
            )
            continue
        if subjects < k:
            items.append(
                {
                    "family": family,
                    "status": "suppressed",
                    "subjects": None,
                    "events": None,
                    "codes": None,
                }
            )
            continue
        timed = int(row["timed_events"])
        items.append(
            {
                "family": family,
                "status": "detected",
                "subjects": int(subjects),
                "events": int(row["events"]),
                "codes": int(row["codes"]),
                "codes_released": int(row["codes_released"]),
                "namespaces": [n for n in row["namespaces"] if n in shown_namespaces],
                "midnight_fraction": _fraction(int(row["midnight_events"]), timed, 3),
            }
        )
    return {
        "detection": "heuristic",
        "note": "Families are matched by regular expressions on code names. A family that is not detected "
        "may exist under a name the rules do not know; a detected one may hold other things.",
        "rules": rules,
        "items": items,
    }


def _code_metadata(found: _Found, table: pl.DataFrame, config: OverviewConfig):
    """Descriptions, parents and units from metadata/codes.parquet, for released codes only."""
    path = found.root / "metadata" / "codes.parquet"
    empty = {
        "source": None,
        "codes_in_metadata": None,
        "observed_codes_in_metadata": None,
        "observed_codes_with_description": None,
        "observed_codes_with_parents": None,
        "metadata_codes_not_observed": None,
    }
    units = {"source_column": None, "codes_with_unit": None, "top_units": []}
    if not path.is_file():
        return empty, units, {}
    schema = pl.read_parquet_schema(path)
    if "code" not in schema:
        return empty, units, {}
    columns = [pl.col("code").cast(pl.String)]
    if "description" in schema:
        columns.append(pl.col("description").cast(pl.String, strict=False))
    if "parent_codes" in schema:
        columns.append(pl.col("parent_codes"))
    unit_column = next((c for c in UNIT_COLUMNS if c in schema), None)
    if unit_column:
        columns.append(pl.col(unit_column))
    metadata = _collect(pl.scan_parquet(path).select(columns)).unique(
        "code", keep="first", maintain_order=True
    )
    observed = table.select("code", "released").join(
        metadata, on="code", how="left", coalesce=True
    )
    in_metadata = table.join(metadata.select("code"), on="code", how="semi").height
    described = parents = None
    descriptions: dict[str, str] = {}
    if "description" in metadata.columns:
        has = observed.filter(
            pl.col("description").is_not_null()
            & (pl.col("description").str.len_bytes() > 0)
        )
        described = has.height
        kept = has.filter(pl.col("released")).select(
            "code", pl.col("description").str.slice(0, config.description_chars)
        )
        descriptions = dict(zip(kept["code"].to_list(), kept["description"].to_list()))
    if "parent_codes" in metadata.columns:
        parent = pl.col("parent_codes")
        filled = (
            parent.list.len() > 0
            if isinstance(schema["parent_codes"], pl.List)
            else parent.is_not_null()
        )
        parents = observed.filter(filled.fill_null(False)).height
    if unit_column:
        released = observed.filter(pl.col("released"))
        unit = pl.col(unit_column)
        if isinstance(schema[unit_column], pl.List):
            # Rows without a unit are dropped first, so exploding means the same in every Polars version.
            released = released.filter(unit.list.len() > 0)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                released = released.explode(unit_column)
        released = released.with_columns(
            unit.cast(pl.String, strict=False).alias("unit")
        ).filter(pl.col("unit").is_not_null() & (pl.col("unit").str.len_bytes() > 0))
        top = (
            released.group_by("unit")
            .agg(pl.col("code").n_unique().alias("codes"))
            .sort(["codes", "unit"], descending=[True, False])
            .head(15)
        )
        units = {
            "source_column": f"metadata/codes.parquet:{unit_column}",
            "codes_with_unit": released["code"].n_unique(),
            "top_units": [
                {"unit": u, "codes": int(c)} for u, c in zip(top["unit"], top["codes"])
            ],
        }
    info = {
        "source": "metadata/codes.parquet",
        "codes_in_metadata": metadata.height,
        "observed_codes_in_metadata": in_metadata,
        "observed_codes_with_description": described,
        "observed_codes_with_parents": parents,
        "metadata_codes_not_observed": metadata.join(
            table.select("code"), on="code", how="anti"
        ).height,
    }
    return info, units, descriptions


def _dataset_json(root: Path) -> dict:
    path = root / "metadata" / "dataset.json"
    if not path.is_file():
        return {}
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(content, dict):
        return {}
    return {
        key: str(content[key])
        for key in DATASET_JSON_KEYS
        if content.get(key) is not None
    }


def _fingerprint(found: _Found) -> str:
    """Names and sizes of the data and metadata files: changes when the dataset does."""
    paths = found.shards + sorted((found.root / "metadata").glob("*.parquet"))
    lines = [
        f"{path.relative_to(found.root).as_posix()}:{path.stat().st_size}"
        for path in paths
    ]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]


def tool_version() -> str:
    try:
        return version(TOOL)
    except PackageNotFoundError:
        return "unknown"


# ---------------------------------------------------------------------------------------------------------
# Limitations


def _family(card: dict, name: str) -> dict:
    return next(
        (f for f in card["event_families"]["items"] if f["family"] == name),
        {"status": "not_detected"},
    )


def _limitations(card: dict, k: int) -> list[dict]:
    """What will limit task definition here. Each entry is derived from the card's own numbers."""
    out = []

    def add(id_, severity, message, **evidence):
        out.append(
            {
                "id": id_,
                "severity": severity,
                "heuristic": True,
                "message": message,
                "evidence": evidence,
            }
        )

    size, density, time = card["size"], card["subject_density"], card["time_coverage"]
    if size["subjects"] is None:
        add(
            "too_few_subjects",
            "blocker",
            f"Fewer than {k} subjects: almost every count is withheld, and no task can be assessed.",
            min_subjects=k,
        )
    needs = {
        "death": "Mortality outcomes and death as a censoring event need one.",
        "admission": "Admission-triggered tasks (in-hospital mortality, length of stay) need one.",
        "discharge": "Discharge-triggered tasks (readmission) and in-hospital windows need one.",
        "birth": "Age at prediction time cannot be derived without one.",
        "diagnoses": "Diagnosis-based outcomes and exclusions need them.",
        "labs": "Laboratory-value tasks need them.",
        "medications": "Medication-based criteria need them.",
        "demographics": "Sex and similar static criteria need them.",
    }
    for name, why in needs.items():
        family = _family(card, name)
        if family["status"] == "not_detected":
            severity = (
                "caution" if name in ("death", "admission", "discharge") else "info"
            )
            add(
                f"no_{name}_events",
                severity,
                f"No {name} codes were detected by the naming rules. {why}",
                family=name,
            )
        elif family["status"] == "suppressed":
            add(
                f"few_{name}_subjects",
                "caution",
                f"{name.capitalize()} codes exist in fewer than {k} subjects: too few for a task.",
                family=name,
                min_subjects=k,
            )
    if card["event_families"]["rules_source"] == "default":
        unclassified = _family(card, UNCLASSIFIED)
        share = _fraction(unclassified.get("events"), size["events"])
        if share is not None and share > 0.5:
            add(
                "families_mostly_unclassified",
                "caution",
                "Most events belong to codes the naming rules do not recognize, so the family table says "
                "little about this dataset. Supply family rules for its code names.",
                unclassified_event_fraction=share,
            )
    if card["namespaces"]["delimiter"] is None:
        add(
            "no_code_namespaces",
            "info",
            "Codes have no namespace prefix, so namespaces are single codes and families are mostly undetected.",
        )
    median_span = density["observed_span_days"]["p50"]
    if median_span is None:
        add(
            "follow_up_unknown",
            "caution",
            "Too few subjects to report how long subjects are observed.",
        )
    elif median_span < 365:
        add(
            "short_follow_up",
            "caution",
            "Half of the subjects are observed for less than a year: long-horizon outcomes (1 year or more) "
            "will be censored for most of them.",
            median_observed_span_days=median_span,
        )
    if time["span_years"] is not None and time["span_years"] < 2:
        add(
            "short_time_span",
            "caution",
            "The data covers less than two calendar years: temporal validation and long horizons are limited.",
            span_years=time["span_years"],
        )
    if time["implausible_years"]:
        add(
            "implausible_calendar_years",
            "caution",
            "Calendar years fall outside the plausible range, which suggests date-shifted or synthetic "
            "timestamps: calendar time, seasons and secular trends cannot be used.",
            first_bucket=time["first_bucket"],
            last_bucket=time["last_bucket"],
        )
    for name in ("diagnoses", "labs", "medications", "admission"):
        fraction = _family(card, name).get("midnight_fraction")
        if fraction is not None and fraction >= 0.9:
            add(
                f"{name}_dates_only",
                "caution",
                f"Nearly all {name} events are stamped at midnight, so they probably carry a date and no time: "
                "windows shorter than a day are unreliable for them.",
                family=name,
                midnight_fraction=fraction,
            )
    at_discharge = card["event_families"].get("diagnoses_at_discharge_time_fraction")
    if at_discharge is not None and at_discharge >= 0.5:
        add(
            "diagnoses_at_discharge_time",
            "caution",
            "Most diagnosis codes share their timestamp with a discharge event, as billing codes assigned at "
            "discharge do: they date the end of a stay, not the onset of the condition.",
            diagnoses_at_discharge_time_fraction=at_discharge,
        )
    splits = card["splits"]
    names = {item["split"] for item in splits["items"]}
    if not splits["items"]:
        add(
            "no_splits",
            "caution",
            "No subject splits were found: a task here has no predefined held-out set.",
        )
    else:
        missing = [name for name in STANDARD_SPLITS if name not in names]
        if missing:
            add(
                "nonstandard_splits",
                "info",
                "The splits are not MEDS's train / tuning / held_out.",
                missing=missing,
                found=sorted(names),
            )
        small = [item["split"] for item in splits["items"] if item["subjects"] is None]
        if small:
            add(
                "small_splits",
                "caution",
                f"A split has fewer than {k} subjects.",
                splits=small,
                min_subjects=k,
            )
    values = card["value_modalities"]
    if not values["numeric_value_column"] or not values["codes_with_numeric_values"]:
        add(
            "no_numeric_values",
            "info",
            "No code carries numeric values: value-threshold criteria cannot be written.",
        )
    if values["codes_with_numeric_values"] and not values["units"]["codes_with_unit"]:
        add(
            "no_units_in_metadata",
            "info",
            "Code metadata records no units; a unit may be part of the code name instead. Check before "
            "writing a numeric threshold.",
        )
    metadata = card["code_metadata"]
    if metadata["source"] is None:
        add(
            "no_code_metadata",
            "info",
            "There is no metadata/codes.parquet: codes have no descriptions.",
        )
    elif metadata["observed_codes_with_description"] is not None:
        share = _fraction(metadata["observed_codes_with_description"], size["codes"])
        if share is not None and share < 0.5:
            add(
                "few_code_descriptions",
                "info",
                "Fewer than half of the observed codes have a description: concept search by name will miss codes.",
                described_fraction=share,
            )
    if size["events_without_code"]:
        add(
            "events_without_code",
            "info",
            "Some events have no code.",
            events=size["events_without_code"],
        )
    for note in card["dataset"]["layout"]["notes"]:
        add("layout_note", "info", note)
    return out


# ---------------------------------------------------------------------------------------------------------
# The card


def band(value: int | None) -> str | None:
    """The order of magnitude of a count, as a range.

    >>> [band(v) for v in (None, 0, 7, 100, 364627)]
    [None, '0', '1-9', '100-999', '100,000-999,999']
    """
    if value is None:
        return None
    if value <= 0:
        return "0"
    low = 10 ** (len(str(int(value))) - 1)
    return f"{low:,}-{low * 10 - 1:,}"


def coarsen(card: dict) -> dict:
    """The public-level card of a detailed one: what someone without access to the dataset may see.

    It keeps names (dataset, splits, namespaces, families, limitations), order-of-magnitude bands, the
    covered time span and follow-up fractions rounded to one decimal. Every count, every code and every
    quantile is removed. What was unknown in the detailed card stays unknown.
    """
    out = copy.deepcopy(card)
    out["level"] = "public"
    for key in out["size"]:
        if key != "bands":
            out["size"][key] = None
    for item in out["splits"]["items"]:
        item.update(subjects=None, events=None, fraction_of_subjects=None)
    out["splits"]["unassigned_subjects"] = None
    out["time_coverage"].update(items=[], pooled_rare=None)
    density = out["subject_density"]
    density.update(subjects=None, subjects_with_observed_events=None)
    for key in ("events_per_subject", "timestamps_per_subject", "observed_span_days"):
        density[key] = {name: None for name in density[key]}
    for item in density["subjects_with_span_at_least"]:
        fraction = item["fraction"]
        item.update(
            subjects=None, fraction=None if fraction is None else round(fraction, 1)
        )
    for item in density["events_per_subject_histogram"]:
        item["subjects"] = None
    for item in out["namespaces"]["items"]:
        for key, value in item.items():
            if isinstance(value, int) and not isinstance(value, bool):
                item[key] = None
        item["top_codes"] = []
    for key in ("pooled_rare", "pooled_other"):
        out["namespaces"][key] = None
    families = out["event_families"]
    families["diagnoses_at_discharge_time_fraction"] = None
    for item in families["items"]:
        detected = item["status"] != "not_detected"
        item.update(
            subjects=None if detected else 0,
            events=None if detected else 0,
            codes=None if detected else 0,
        )
        item.pop("codes_released", None)
        item.pop("midnight_fraction", None)
    values = out["value_modalities"]
    for key in (
        "numeric_events",
        "text_events",
        "codes_with_numeric_values",
        "codes_with_text_values",
    ):
        values[key] = None
    values["units"].update(codes_with_unit=None, top_units=[])
    for key in out["code_metadata"]:
        if key != "source":
            out["code_metadata"][key] = None
    for item in out["limitations"]:
        item["evidence"] = {}
    out["content_hash"] = content_hash(out)
    return out


def content_hash(card: dict) -> str:
    """SHA-256 of the card without ``content_hash`` and ``provenance.generated_at``, as canonical JSON."""
    body = {key: value for key, value in card.items() if key != "content_hash"}
    if isinstance(body.get("provenance"), dict):
        body["provenance"] = {
            k: v for k, v in body["provenance"].items() if k != "generated_at"
        }
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_dataset_card(
    root: str | Path, config: OverviewConfig | None = None
) -> dict:
    """The dataset card of the MEDS dataset at ``root``: a JSON-serializable dict of aggregates only."""
    config = config or OverviewConfig()
    k = config.min_subjects
    rules = (
        _check_rules(config.family_rules)
        if config.family_rules is not None
        else DEFAULT_FAMILY_RULES
    )
    found = _discover(Path(root))
    data = _scan(found.shards, found)
    timed = pl.col("time").is_not_null()
    midnight = timed & (pl.col("time").dt.truncate("1d") == pl.col("time"))

    # Pass 1: one row per distinct code.
    per_code = _collect(
        data.group_by("code").agg(
            pl.len().alias("events"),
            pl.col("subject_id").n_unique().alias("subjects"),
            timed.sum().alias("timed_events"),
            pl.col("time").is_null().sum().alias("static_events"),
            midnight.sum().alias("midnight_events"),
            pl.col("has_numeric").sum().alias("numeric_events"),
            pl.col("has_text").sum().alias("text_events"),
            pl.col("subject_id")
            .filter(pl.col("has_numeric"))
            .n_unique()
            .alias("numeric_subjects"),
            pl.col("subject_id")
            .filter(pl.col("has_text"))
            .n_unique()
            .alias("text_subjects"),
        )
    )
    events_without_code = int(per_code.filter(pl.col("code").is_null())["events"].sum())
    per_code = per_code.filter(pl.col("code").is_not_null()).sort("code")
    table, delimiter = _code_table(per_code, config, rules)

    # Pass 2: distinct subjects per namespace, family and time bucket, and one row per subject.
    lookup = table.select("code", "namespace", "family").lazy()
    joined = data.filter(pl.col("subject_id").is_not_null()).join(
        lookup, on="code", how="left"
    )
    # A birth event is usually derived from a birth date, long before the record starts: it says nothing
    # about when a subject was observed, so time coverage and observed spans leave birth events out.
    observed = timed & pl.col("family").ne_missing(BIRTH)
    by_namespace, by_family, by_bucket, subjects, totals = _collect_all(
        [
            joined.group_by("namespace").agg(
                pl.col("subject_id").n_unique().alias("subjects")
            ),
            joined.group_by("family").agg(
                pl.col("subject_id").n_unique().alias("subjects")
            ),
            joined.filter(observed)
            .group_by(_bucket(config).alias("bucket"))
            .agg(
                pl.len().alias("events"),
                pl.col("subject_id").n_unique().alias("subjects"),
            ),
            joined.group_by("subject_id").agg(
                pl.len().alias("events"),
                timed.sum().alias("timed_events"),
                pl.col("time").drop_nulls().n_unique().alias("timestamps"),
                pl.col("time").filter(observed).min().alias("first"),
                pl.col("time").filter(observed).max().alias("last"),
            ),
            data.select(
                pl.len().alias("events"),
                timed.sum().alias("timed_events"),
                pl.col("subject_id").is_null().sum().alias("without_subject"),
                pl.col("has_numeric").sum().alias("numeric_events"),
                pl.col("has_text").sum().alias("text_events"),
            ),
        ]
    )
    namespace_subjects = dict(
        zip(by_namespace["namespace"].to_list(), by_namespace["subjects"].to_list())
    )
    family_subjects = dict(
        zip(by_family["family"].to_list(), by_family["subjects"].to_list())
    )
    total_subjects = subjects.height
    released_subjects = suppress(total_subjects, k)

    # Pass 3, only when something was pooled: distinct subjects of each pool, to decide whether it is shown.
    rare_namespaces = [
        n for n, s in namespace_subjects.items() if n not in (None, OTHER) and s < k
    ]
    rare_buckets = by_bucket.filter(
        (pl.col("subjects") < k) & pl.col("bucket").is_not_null()
    )["bucket"].to_list()
    pools: dict[str, int] = {}
    if rare_namespaces or rare_buckets:
        pooled = _collect(
            joined.select(
                pl.col("subject_id")
                .filter(pl.col("namespace").is_in(rare_namespaces))
                .n_unique()
                .alias("ns"),
                pl.col("subject_id")
                .filter(observed & _bucket(config).is_in(rare_buckets))
                .n_unique()
                .alias("bucket"),
            )
        )
        pools = {
            "namespace_subjects": pooled["ns"].item(),
            "bucket_subjects": pooled["bucket"].item(),
        }

    code_metadata, units, descriptions = _code_metadata(found, table, config)
    namespaces = _namespaces(
        table, namespace_subjects, pools, delimiter, descriptions, config
    )
    shown_namespaces = {item["namespace"] for item in namespaces["items"]}
    families = _families(table, family_subjects, shown_namespaces, rules, k)
    families["rules_source"] = "default" if config.family_rules is None else "custom"

    # Pass 4, only when both families are shown: diagnosis events stamped exactly at a discharge.
    families["diagnoses_at_discharge_time_fraction"] = None
    if all(family_subjects.get(name, 0) >= k for name in ("diagnoses", "discharge")):
        discharges = (
            joined.filter((pl.col("family") == "discharge") & timed)
            .select("subject_id", "time")
            .unique()
        )
        diagnoses = joined.filter((pl.col("family") == "diagnoses") & timed)
        counts = _collect_all(
            [
                diagnoses.join(
                    discharges, on=["subject_id", "time"], how="semi"
                ).select(pl.len().alias("n")),
                diagnoses.select(pl.len().alias("n")),
            ]
        )
        families["diagnoses_at_discharge_time_fraction"] = _fraction(
            counts[0]["n"].item(), counts[1]["n"].item(), 3
        )

    row = totals.row(0, named=True)
    known = released_subjects is not None
    dataset_json = _dataset_json(found.root)
    released_codes = table.filter(pl.col("released"))
    card: dict[str, Any] = {
        "kind": CARD_KIND,
        "schema_version": SCHEMA_VERSION,
        "level": "credentialed",
        "provenance": {
            "tool": config.tool or TOOL,
            "tool_version": config.tool_version or tool_version(),
            "generated_at": config.generated_at
            or datetime.now(UTC).replace(microsecond=0).isoformat(),
            "dataset_root_name": found.root.resolve().name,
            "data_fingerprint": _fingerprint(found),
            "parameters": {
                "min_subjects": k,
                "time_bucket": config.time_bucket,
                "top_codes": config.top_codes,
                "max_namespaces": config.max_namespaces,
                "delimiter": config.delimiter,
                "family_rules": "default" if config.family_rules is None else "custom",
                "description_chars": config.description_chars,
                "plausible_years": list(config.plausible_years),
                "level": config.level,
            },
        },
        "dataset": {
            "id": config.dataset_id or found.root.resolve().name,
            "name": dataset_json.get("dataset_name") or found.root.resolve().name,
            "meds_version": dataset_json.get("meds_version"),
            "dataset_version": dataset_json.get("dataset_version"),
            "etl_name": dataset_json.get("etl_name"),
            "etl_version": dataset_json.get("etl_version"),
            "layout": {
                "shards": len(found.shards),
                "shards_by_folder": {
                    name: len(paths) for name, paths in sorted(found.split_dirs.items())
                },
                "data_bytes": found.data_bytes,
                "columns": sorted(found.schema),
                "subject_id_column": found.subject_column,
                "has_dataset_json": bool(dataset_json),
                "has_codes_metadata": (
                    found.root / "metadata" / "codes.parquet"
                ).is_file(),
                "has_subject_splits": (
                    found.root / "metadata" / "subject_splits.parquet"
                ).is_file(),
                "notes": found.notes,
            },
        },
        "privacy": {
            "method": "k-suppression",
            "differential_privacy": False,
            "min_subjects": k,
            "suppressed_value": None,
            "notes": PRIVACY_NOTES,
        },
        "size": {
            "subjects": released_subjects,
            "events": int(row["events"]) if known else None,
            "timed_events": int(row["timed_events"]) if known else None,
            "static_events": int(row["events"] - row["timed_events"])
            if known
            else None,
            "events_without_code": suppress(events_without_code, k) if known else None,
            "events_without_subject": suppress(int(row["without_subject"]), k)
            if known
            else None,
            "codes": table.height,
            "codes_released": released_codes.height,
            "codes_rare": table.height - released_codes.height,
            "bands": {
                "subjects": band(released_subjects),
                "events": band(int(row["events"])) if known else None,
                "codes": band(table.height),
            },
        },
        "splits": _splits(found, subjects, k),
        "time_coverage": _time_coverage(by_bucket, pools, config),
        "subject_density": _density(subjects, k),
        "namespaces": namespaces,
        "event_families": families,
        "value_modalities": {
            "numeric_value_column": "numeric_value" in found.schema,
            "text_value_column": "text_value" in found.schema,
            "numeric_events": int(
                table.filter(pl.col("numeric_released"))["numeric_events"].sum()
            ),
            "text_events": int(
                table.filter(pl.col("text_released"))["text_events"].sum()
            ),
            "codes_with_numeric_values": table.filter(
                pl.col("numeric_released")
            ).height,
            "codes_with_text_values": table.filter(pl.col("text_released")).height,
            "note": "Counted over codes whose values come from at least min_subjects subjects.",
            "units": units,
        },
        "code_metadata": code_metadata,
    }
    card["limitations"] = _limitations(card, k)
    card["content_hash"] = content_hash(card)
    return coarsen(card) if config.level == "public" else card


# ---------------------------------------------------------------------------------------------------------
# Files and the schema


def load_schema() -> dict:
    """The card's JSON schema (``schemas/dataset_card.schema.json`` in this package)."""
    return json.loads(
        (Path(__file__).parent / "schemas" / SCHEMA_FILENAME).read_text(
            encoding="utf-8"
        )
    )


def validate_card(card: Any) -> None:
    """Raise ``ValueError`` unless ``card`` is a dataset card this version can read, with an intact hash.

    Uses ``jsonschema`` when it is installed; otherwise checks the kind, the version and the top-level keys.
    """
    if not isinstance(card, dict) or card.get("kind") != CARD_KIND:
        raise ValueError(f"Not a dataset card (kind must be {CARD_KIND!r}).")
    major = str(card.get("schema_version", "")).split(".")[0]
    if major != SCHEMA_VERSION.split(".")[0]:
        raise ValueError(
            f"Dataset card schema {card.get('schema_version')!r} is not supported ({SCHEMA_VERSION})."
        )
    schema = load_schema()
    try:
        import jsonschema
    except ImportError:
        missing = [key for key in schema["required"] if key not in card]
        if missing:
            raise ValueError(f"Dataset card is missing {', '.join(missing)}.") from None
    else:
        try:
            jsonschema.validate(card, schema)
        except jsonschema.ValidationError as error:
            where = "/".join(str(part) for part in error.absolute_path)
            raise ValueError(
                f"Invalid dataset card at {where or 'the top level'}: {error.message}"
            ) from None
    if card.get("content_hash") != content_hash(card):
        raise ValueError("The dataset card's content_hash does not match its content.")


def write_card(card: dict, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(card, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return path


def load_card(path: str | Path) -> dict:
    card = json.loads(Path(path).read_text(encoding="utf-8"))
    validate_card(card)
    return card


# ---------------------------------------------------------------------------------------------------------
# Text


def _n(value: Any) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:,.0f}" if value == int(value) else f"{value:,.2f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def _percent(value: float | None) -> str:
    return "unknown" if value is None else f"{value:.0%}"


def render_markdown(card: dict) -> str:
    """The card as Markdown for people. "unknown" marks a withheld small cell."""
    k = card["privacy"]["min_subjects"]
    size, time, density = card["size"], card["time_coverage"], card["subject_density"]
    dataset = card["dataset"]
    lines = [
        f"# Dataset card: {dataset['name']}",
        "",
        (
            f"Level: {card['level']}. MEDS {dataset['meds_version'] or 'version unknown'}; "
            f"{_n(dataset['layout']['shards'])} shards; "
            f"made by {card['provenance']['tool']} {card['provenance']['tool_version']}."
        ),
        f"Aggregates only. Subject counts below {k} are **unknown** (k-suppression, not differential privacy).",
        "",
        "## Size",
        "",
        f"- Subjects: {_n(size['subjects'])} (order of magnitude: {_n(size['bands']['subjects'])})",
        (
            f"- Events: {_n(size['events'])} ({_n(size['static_events'])} static; "
            f"order of magnitude: {_n(size['bands']['events'])})"
        ),
        f"- Distinct codes: {_n(size['codes'])} ({_n(size['codes_rare'])} in fewer than {k} subjects)",
        "",
        "## Splits",
        "",
    ]
    if card["splits"]["items"]:
        lines += ["| Split | Subjects | Events |", "| --- | ---: | ---: |"]
        lines += [
            f"| {s['split']} | {_n(s['subjects'])} | {_n(s['events'])} |"
            for s in card["splits"]["items"]
        ]
    else:
        lines.append("No splits found.")
    lines += [
        "",
        "## Time and follow-up",
        "",
        f"- Covered: {time['first_bucket'] or 'unknown'} to {time['last_bucket'] or 'unknown'} (by {time['bucket']})",
        f"- Events per subject, median: {_n(density['events_per_subject']['p50'])}",
        f"- Observed span per subject, median: {_n(density['observed_span_days']['p50'])} days",
    ]
    for item in density["subjects_with_span_at_least"]:
        lines.append(
            f"- Observed for at least {item['days']} days: {_percent(item['fraction'])} of subjects"
        )
    lines += ["", "## Event families (detected heuristically from code names)", ""]
    lines += [
        "| Family | Status | Subjects | Events | Namespaces |",
        "| --- | --- | ---: | ---: | --- |",
    ]
    for item in card["event_families"]["items"]:
        names = ", ".join(item.get("namespaces") or [])
        lines.append(
            f"| {item['family']} | {item['status'].replace('_', ' ')} | {_n(item['subjects'])} | "
            f"{_n(item['events'])} | {names} |"
        )
    lines += ["", "## Namespaces", ""]
    lines += [
        "| Namespace | Subjects | Events | Codes | Values |",
        "| --- | ---: | ---: | ---: | --- |",
    ]
    for item in card["namespaces"]["items"]:
        lines.append(
            f"| {item['namespace']} | {_n(item['subjects'])} | {_n(item['events'])} | {_n(item['codes'])} | "
            f"{item['value_modality']} |"
        )
    for key, label in (
        ("pooled_rare", f"in fewer than {k} subjects"),
        ("pooled_other", "beyond the listed ones"),
    ):
        pool = card["namespaces"][key]
        if pool:
            lines.append(
                f"| ({_n(pool['namespaces'])} namespaces {label}) | {_n(pool['subjects'])} | {_n(pool['events'])} | "
                f"{_n(pool['codes'])} | |"
            )
    lines += ["", "## What will limit task definition here", ""]
    if card["limitations"]:
        lines += [
            f"- **{item['severity']}** ({item['id']}): {item['message']}"
            for item in card["limitations"]
        ]
    else:
        lines.append(
            "Nothing was flagged. That is not a statement that any task is feasible."
        )
    lines += ["", f"Content hash: `{card['content_hash']}`", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------------------
# Command line


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meds-inspect", description="Headless MEDS-Inspect commands."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser(
        "overview",
        help="write an aggregate-only dataset card (JSON) for a MEDS dataset",
        description="Compute a dataset card: sizes, splits, time coverage, per-subject density, namespaces, "
        "event families, value modalities and what will limit task definition. Aggregates only, with "
        "small-cell suppression (k-suppression, not differential privacy).",
    )
    p.add_argument(
        "dataset_root", help="the MEDS dataset root (with data/ and metadata/)"
    )
    p.add_argument(
        "-o",
        "--output",
        help=f"where to write the card (default: print it); e.g. {CARD_FILENAME}",
    )
    p.add_argument(
        "--min-subjects",
        type=int,
        default=20,
        help="small-cell threshold (default 20; 1: none)",
    )
    p.add_argument("--time-bucket", choices=["year", "quarter"], default="year")
    p.add_argument(
        "--top-codes",
        type=int,
        default=5,
        help="released codes listed per namespace (default 5)",
    )
    p.add_argument("--max-namespaces", type=int, default=100)
    p.add_argument(
        "--delimiter",
        help="namespace delimiter in codes (default: detected, '//' or '/')",
    )
    p.add_argument(
        "--family-rules",
        help="JSON file of family rules, tried before the built-in ones",
    )
    p.add_argument(
        "--level",
        choices=LEVELS,
        default="credentialed",
        help="credentialed: the detailed card (default); public: names, bands and time span, no counts",
    )
    p.add_argument(
        "--dataset-id",
        help="the dataset's id where the card is served (default: the folder name)",
    )
    p.add_argument(
        "--format",
        choices=["json", "markdown"],
        default="json",
        help="what to print or write",
    )
    p = sub.add_parser("schema", help="print the dataset card's JSON schema")
    p = sub.add_parser(
        "validate", help="check a dataset card file against the schema and its hash"
    )
    p.add_argument("card")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "schema":
            print(json.dumps(load_schema(), indent=2))
            return 0
        if args.command == "validate":
            card = load_card(args.card)
            print(
                f"Valid dataset card (schema {card['schema_version']}, {card['content_hash']})."
            )
            return 0
        config = OverviewConfig(
            min_subjects=args.min_subjects,
            time_bucket=args.time_bucket,
            top_codes=args.top_codes,
            max_namespaces=args.max_namespaces,
            delimiter=args.delimiter,
            family_rules=load_family_rules(args.family_rules)
            if args.family_rules
            else None,
            level=args.level,
            dataset_id=args.dataset_id,
        )
        card = compute_dataset_card(args.dataset_root, config)
    except (FileNotFoundError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    text = (
        render_markdown(card)
        if args.format == "markdown"
        else json.dumps(card, indent=2, sort_keys=True)
    )
    if args.output:
        if args.format == "json":
            write_card(card, args.output)
        else:
            Path(args.output).write_text(text, encoding="utf-8")
        print(
            f"Wrote {Path(args.output).name} ({card['content_hash']}).", file=sys.stderr
        )
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
