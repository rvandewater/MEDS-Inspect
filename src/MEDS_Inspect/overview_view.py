"""The dataset card (``overview.py``) as Dash components, and its cache next to the app's other results."""

import json
import logging
from pathlib import Path

from dash import dash_table, html

from .cache.cache_results import get_cache_dir
from .overview import (
    CARD_FILENAME,
    OverviewConfig,
    compute_dataset_card,
    load_card,
    write_card,
)

log = logging.getLogger(__name__)

log = logging.getLogger(__name__)


def cached_card(file_path, min_subjects=20, time_bucket="year"):
    """The dataset's card from the app's cache, computed when missing, outdated or made otherwise."""
    config = OverviewConfig(min_subjects=min_subjects, time_bucket=time_bucket)
    path = Path(get_cache_dir(file_path)) / CARD_FILENAME
    if path.is_file():
        try:
            card = load_card(path)
            fresh = (
                compute_fingerprint(file_path) == card["provenance"]["data_fingerprint"]
            )
            parameters = card["provenance"]["parameters"]
            same = (
                parameters["min_subjects"] == min_subjects
                and parameters["time_bucket"] == time_bucket
            )
            if fresh and same:
                return card
        except (ValueError, KeyError, json.JSONDecodeError) as error:
            log.info("Cached dataset card not usable (%s); computing again.", error)
    card = compute_dataset_card(file_path, config)
    write_card(card, path)
    return card


def compute_fingerprint(file_path):
    from .overview import _discover, _fingerprint

    return _fingerprint(_discover(Path(file_path)))


def _show(value):
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return str(value)


def _table(rows, columns):
    return dash_table.DataTable(
        columns=[{"name": label, "id": key} for key, label in columns],
        data=[{key: _show(row.get(key)) for key, _ in columns} for row in rows],
        sort_action="native",
        filter_action="native",
        page_size=25,
        style_table={"width": "100%", "marginBottom": "20px", "overflowX": "auto"},
        style_cell={"textAlign": "left", "whiteSpace": "normal", "height": "auto"},
    )


def render_card(card):
    """The card as a Div: headline numbers, splits, follow-up, families, namespaces and limitations."""
    k = card["privacy"]["min_subjects"]
    size, time = card["size"], card["time_coverage"]
    density, dataset = card["subject_density"], card["dataset"]
    headline = [
        {"what": "Subjects", "value": size["subjects"]},
        {"what": "Events", "value": size["events"]},
        {"what": "Distinct codes", "value": size["codes"]},
        {"what": f"Codes in fewer than {k} subjects", "value": size["codes_rare"]},
        {"what": "MEDS version", "value": card["etl"]["meds_version"]},
        {"what": "Shards", "value": dataset["layout"]["shards"]},
        {
            "what": f"Covered (by {time['bucket']}, births left out)",
            "value": f"{time['first_bucket'] or 'unknown'} to {time['last_bucket'] or 'unknown'}",
        },
        {
            "what": "Events per subject (median)",
            "value": density["events_per_subject"]["p50"],
        },
        {
            "what": "Observed span per subject in days (median)",
            "value": density["observed_span_days"]["p50"],
        },
    ]
    follow_up = [
        {
            "days": item["days"],
            "subjects": item["subjects"],
            "fraction": item["fraction"],
        }
        for item in density["subjects_with_span_at_least"]
    ]
    limitations = card["limitations"] or [
        {"severity": "", "id": "", "message": "Nothing was flagged."}
    ]
    return html.Div(
        [
            html.H2(f"Dataset card: {dataset['name']}", style={"textAlign": "center"}),
            html.P(
                f"Aggregates only. Subject counts below {k} are shown as unknown "
                "(k-suppression, not differential privacy). Event families are detected "
                "heuristically from code names. The same card is written by "
                "`meds-inspect overview`."
            ),
            _table(headline, [("what", ""), ("value", "")]),
            html.H3("Splits"),
            _table(
                card["splits"]["items"],
                [("split", "Split"), ("subjects", "Subjects"), ("events", "Events")],
            ),
            html.H3("Follow-up: subjects observed for at least"),
            _table(
                follow_up,
                [("days", "Days"), ("subjects", "Subjects"), ("fraction", "Fraction")],
            ),
            html.H3("Event families (detected heuristically)"),
            _table(
                card["event_families"]["items"],
                [
                    ("family", "Family"),
                    ("status", "Status"),
                    ("subjects", "Subjects"),
                    ("events", "Events"),
                    ("codes", "Codes"),
                    ("namespaces", "Namespaces"),
                    ("midnight_fraction", "At midnight"),
                ],
            ),
            html.H3("Namespaces"),
            _table(
                card["namespaces"]["items"],
                [
                    ("namespace", "Namespace"),
                    ("subjects", "Subjects"),
                    ("events", "Events"),
                    ("codes", "Codes"),
                    ("value_modality", "Values"),
                    ("families", "Families"),
                ],
            ),
            html.H3("What will limit task definition here"),
            _table(
                limitations,
                [("severity", "Severity"), ("id", "Id"), ("message", "What")],
            ),
            html.P(f"Content hash: {card['content_hash']}", style={"color": "gray"}),
        ]
    )
