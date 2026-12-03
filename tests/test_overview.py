"""The dataset card: its schema, its suppression and what it must never contain. Synthetic data only."""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import jsonschema
import polars as pl
import pytest

from MEDS_Inspect import overview
from MEDS_Inspect.overview import OverviewConfig, compute_dataset_card

from . import synthetic_meds

DEMO = Path(overview.__file__).parent / "assets" / "MIMIC-IV-DEMO-MEDS"


@pytest.fixture(scope="module")
def root(tmp_path_factory):
    return synthetic_meds.write(tmp_path_factory.mktemp("meds") / "synthetic-site")


@pytest.fixture(scope="module")
def card(root):
    return compute_dataset_card(root)


@pytest.fixture(scope="module")
def open_card(root):
    return compute_dataset_card(root, OverviewConfig(min_subjects=1))


def family(card, name):
    return next(
        item for item in card["event_families"]["items"] if item["family"] == name
    )


def namespace(card, name):
    return next(
        (item for item in card["namespaces"]["items"] if item["namespace"] == name),
        None,
    )


def walk(node, path=()):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk(value, (*path, key))
    elif isinstance(node, list):
        for value in node:
            yield from walk(value, path)
    else:
        yield path, node


def test_card_matches_its_schema_and_hash(card):
    jsonschema.validate(card, overview.load_schema())
    overview.validate_card(card)
    assert (
        card["kind"] == "meds-dataset-card"
        and card["schema_version"] == overview.SCHEMA_VERSION
    )
    assert (
        card["privacy"]["differential_privacy"] is False
        and card["privacy"]["min_subjects"] == 20
    )


def test_card_is_deterministic(root, card):
    again = compute_dataset_card(
        root, OverviewConfig(generated_at="2020-01-01T00:00:00+00:00")
    )
    assert (
        again["content_hash"] == card["content_hash"]
    )  # the hash leaves out when the card was made
    again["provenance"]["generated_at"] = card["provenance"]["generated_at"]
    assert json.dumps(again, sort_keys=True) == json.dumps(card, sort_keys=True)


def test_public_level_has_names_and_bands_but_no_counts(root, card):
    public = compute_dataset_card(
        root, OverviewConfig(level="public", dataset_id="site-a")
    )
    overview.validate_card(public)
    assert public["level"] == "public" and public["dataset"]["id"] == "site-a"
    assert (
        public["size"]["subjects"] is None
        and public["size"]["bands"]["subjects"] == "100-999"
    )
    assert (
        public["time_coverage"]["first_bucket"] == "2015"
        and public["time_coverage"]["items"] == []
    )
    assert [item["split"] for item in public["splits"]["items"]] == [
        "held_out",
        "train",
        "tuning",
    ]
    assert {item["namespace"] for item in public["namespaces"]["items"]} >= {
        "LAB",
        "HOSPITAL_ADMISSION",
    }
    assert all(item["subjects"] is None for item in public["namespaces"]["items"])
    # Vocabulary and ETL provenance are the same at both levels, minus the ETL's row counts.
    assert public["code_prefixes"] == card["code_prefixes"]
    assert card["etl"]["omop_meds"]["midnight_decisions"] == [
        {"table": "visit", "rows": 7, "kept": True}
    ]
    assert public["etl"]["omop_meds"] == {
        "midnight_is_unknown_time": True,
        "midnight_decisions": [{"table": "visit", "kept": True}],
        "splits": {"train": 0.7},
    }
    assert (
        family(public, "labs")["status"] == "detected"
        and family(public, "death")["status"] == "suppressed"
    )
    text = json.dumps(public)
    assert "LAB//50912" not in text and "Creatinine" not in text
    # No number above 1 survives outside the parameters, the rules and the layout: no count, no quantile.
    kept = (
        "provenance",
        "privacy",
        "dataset",
        "event_families",
        "code_prefixes",
        "etl",
    )
    numbers = [
        (path, value)
        for path, value in walk(
            {key: value for key, value in public.items() if key not in kept}
        )
        if isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value > 1
        and path[-1] != "days"
    ]
    assert numbers == [
        (("time_coverage", "span_years"), public["time_coverage"]["span_years"])
    ]
    assert overview.coarsen(card)["size"] == public["size"]


def test_provenance_names_the_folder_not_its_path(root, card):
    text = json.dumps(card)
    assert card["provenance"]["dataset_root_name"] == "synthetic-site"
    assert str(root.parent) not in text and str(Path.home()) not in text
    assert (
        card["etl"]["meds_version"] == "0.4.1"
        and card["dataset"]["name"] == "Synthetic"
    )
    assert "anything_else" not in text and "created_at" not in text


def test_no_subject_count_is_a_small_cell(card):
    k = card["privacy"]["min_subjects"]
    counts = [
        (path, value)
        for path, value in walk(card)
        if path[-1] == "subjects" and "bands" not in path
    ]
    assert len(counts) > 30
    assert all(value is None or value == 0 or value >= k for _, value in counts), counts


def test_rare_groups_are_unknown_not_zero(card):
    death = family(card, "death")
    assert (
        death["status"] == "suppressed"
        and death["subjects"] is None
        and death["events"] is None
    )
    assert namespace(card, "RARE_NS") is None and namespace(card, "MEDS_DEATH") is None
    pooled = card["namespaces"]["pooled_rare"]
    assert (
        pooled["namespaces"] == 2
        and pooled["subjects"] is None
        and pooled["events"] is None
    )
    assert "few_death_subjects" in {item["id"] for item in card["limitations"]}
    # The five subjects admitted in 2001 are a rare time bucket: pooled, and too few to count.
    assert card["time_coverage"]["first_bucket"] == "2015"
    pooled_years = card["time_coverage"]["pooled_rare"]
    assert pooled_years["buckets"] >= 1 and (
        pooled_years["subjects"] is None or pooled_years["subjects"] >= 20
    )
    assert (pooled_years["events"] is None) == (pooled_years["subjects"] is None)
    assert card["size"]["codes_rare"] == 6


def test_small_split_takes_the_next_smallest_with_it(card):
    # held_out has 15 subjects; alone it could be found by subtraction from the total.
    splits = {item["split"]: item for item in card["splits"]["items"]}
    assert splits["train"]["subjects"] == 140
    assert (
        splits["held_out"]["subjects"] is None and splits["tuning"]["subjects"] is None
    )
    assert splits["tuning"]["events"] is None
    assert "small_splits" in {item["id"] for item in card["limitations"]}


def test_nothing_row_level_is_in_the_card(card, open_card):
    for made in (card, open_card):
        text = json.dumps(made)
        assert synthetic_meds.SECRET_TEXT not in text
        assert "987654" not in text
        ids = set(range(synthetic_meds.FIRST_ID, synthetic_meds.FIRST_ID + 200))
        numbers = {
            value
            for _, value in walk(made)
            if isinstance(value, int) and not isinstance(value, bool)
        }
        assert not numbers & ids
        # No timestamp finer than the bucket: nothing that looks like a date.
        assert "2015-0" not in text and "T08:30" not in text


def test_counts_are_exact_without_suppression(open_card):
    frame = synthetic_meds.events()
    assert open_card["size"]["subjects"] == 200
    assert open_card["size"]["events"] == frame.height
    assert (
        open_card["size"]["static_events"]
        == frame.filter(pl.col("time").is_null()).height
    )
    assert open_card["size"]["codes"] == frame["code"].n_unique()
    labs = frame.filter(pl.col("code").str.starts_with("LAB//"))
    assert namespace(open_card, "LAB")["subjects"] == labs["subject_id"].n_unique()
    assert namespace(open_card, "LAB")["events"] == labs.height
    assert namespace(open_card, "LAB")["value_modality"] == "numeric"
    assert namespace(open_card, "NOTE")["value_modality"] == "text"
    assert namespace(open_card, "GENDER")["codes_static"] == 2
    assert family(open_card, "death")["subjects"] == synthetic_meds.RARE_SUBJECTS
    assert [s["subjects"] for s in open_card["splits"]["items"]] == [15, 140, 45]
    years = frame.filter(
        pl.col("time").is_not_null() & (pl.col("code") != "MEDS_BIRTH")
    )
    per_year = (
        years.group_by(pl.col("time").dt.year())
        .agg(pl.len(), pl.col("subject_id").n_unique())
        .sort("time")
    )
    assert [
        (b["bucket"], b["events"], b["subjects"])
        for b in open_card["time_coverage"]["items"]
    ] == [
        (str(year), events, subjects) for year, events, subjects in per_year.iter_rows()
    ]


def test_follow_up_and_density(card):
    density = card["subject_density"]
    assert density["subjects"] == 200
    # Births are left out of the span: half the subjects have a second stay 400 days later.
    over_a_year = next(
        item for item in density["subjects_with_span_at_least"] if item["days"] == 365
    )
    assert over_a_year == {"days": 365, "subjects": 100, "fraction": 0.5}
    assert density["observed_span_days"]["p25"] < 10
    assert density["observed_span_days"]["p75"] > 365
    assert (
        sum(b["subjects"] or 0 for b in density["events_per_subject_histogram"]) == 200
    )


def test_quantiles_need_enough_subjects_on_each_side(tmp_path):
    frame = synthetic_meds.events(subjects=60)
    card = compute_dataset_card(synthetic_meds.write(tmp_path / "small", frame))
    quantiles = card["subject_density"]["events_per_subject"]
    assert (
        quantiles["p10"] is None
        and quantiles["p90"] is None
        and quantiles["p25"] is None
    )
    assert quantiles["p50"] is not None


def test_families_values_units_and_limitations(card):
    assert card["event_families"]["detection"] == "heuristic"
    assert (
        family(card, "admission")["status"] == "detected"
        and family(card, "labs")["subjects"] == 200
    )
    assert family(card, "transfer") == {
        "family": "transfer", "status": "not_detected", "subjects": 0, "events": 0, "codes": 0
    }  # fmt: skip
    assert card["event_families"]["diagnoses_at_discharge_time_fraction"] == 1.0
    assert card["value_modalities"]["codes_with_numeric_values"] == 2
    assert card["value_modalities"]["codes_with_text_values"] == 1
    units = card["value_modalities"]["units"]
    assert units["source_column"] == "metadata/codes.parquet:unit"
    assert units["top_units"] == [
        {"unit": "%", "codes": 1},
        {"unit": "mg/dL", "codes": 1},
    ]
    assert card["code_metadata"]["metadata_codes_not_observed"] == 1
    prefixes = {item["prefix"]: item["codes"] for item in card["code_prefixes"]}
    assert (
        prefixes["LAB"] == 2
        and prefixes["RARE_NS"] == 5
        and prefixes["MEDS_DEATH"] == 1
    )
    ids = {item["id"] for item in card["limitations"]}
    assert {"diagnoses_at_discharge_time", "few_code_descriptions"} <= ids
    assert "no_death_events" not in ids
    assert all(item["heuristic"] for item in card["limitations"])


def test_a_bare_dataset_without_metadata_or_optional_columns(tmp_path):
    frame = synthetic_meds.events().select("subject_id", "time", "code")
    root = synthetic_meds.write(tmp_path / "bare", frame, metadata=False, flat=True)
    card = compute_dataset_card(root)
    overview.validate_card(card)
    assert card["etl"]["meds_version"] is None and card["dataset"]["name"] == "bare"
    assert card["splits"] == {
        "source": "none",
        "items": [],
        "unassigned_subjects": None,
    }
    assert card["value_modalities"]["numeric_value_column"] is False
    ids = {item["id"] for item in card["limitations"]}
    assert {"no_splits", "no_code_metadata", "no_numeric_values"} <= ids


def test_splits_fall_back_to_the_data_folders(tmp_path):
    root = synthetic_meds.write(tmp_path / "nometa", metadata=False)
    card = compute_dataset_card(root, OverviewConfig(min_subjects=1))
    assert card["splits"]["source"] == "data directory"
    assert {
        s["split"]: s["subjects"] for s in card["splits"]["items"]
    } == synthetic_meds.SPLITS


def test_patient_id_and_shards_with_different_columns(tmp_path):
    frame = synthetic_meds.events().rename({"subject_id": "patient_id"})
    root = tmp_path / "old"
    (root / "data").mkdir(parents=True)
    ids = frame["patient_id"].unique().sort()
    frame.filter(pl.col("patient_id").is_in(ids[:100].to_list())).write_parquet(
        root / "data" / "0.parquet"
    )
    frame.filter(pl.col("patient_id").is_in(ids[100:].to_list())).drop(
        "text_value"
    ).write_parquet(root / "data" / "1.parquet")
    card = compute_dataset_card(root)
    assert (
        card["size"]["subjects"] == 200
        and card["dataset"]["layout"]["subject_id_column"] == "patient_id"
    )
    assert "layout_note" in {item["id"] for item in card["limitations"]}


def test_custom_family_rules(tmp_path):
    frame = pl.DataFrame(
        {
            "subject_id": list(range(1, 41)) * 2,
            "time": [datetime(2020, 1, 1, 12)] * 80,
            "code": ["SNOMED//22298006"] * 40 + ["Outcome/Passed_Away"] * 40,
        }
    )
    root = synthetic_meds.write(tmp_path / "omop", frame, metadata=False, flat=True)
    default = compute_dataset_card(root)
    assert family(default, "death")["status"] == "not_detected"
    assert "no_death_events" in {item["id"] for item in default["limitations"]}
    rules_file = tmp_path / "rules.json"
    rules_file.write_text(
        json.dumps({"families": [{"family": "death", "prefixes": ["Outcome/Passed"]}]})
    )
    custom = compute_dataset_card(
        root, OverviewConfig(family_rules=overview.load_family_rules(rules_file))
    )
    assert (
        family(custom, "death")["subjects"] == 40
        and custom["event_families"]["rules_source"] == "custom"
    )
    assert (
        family(custom, "diagnoses")["subjects"] == 40
    )  # the built-in rules still apply after the file's


def test_fewer_subjects_than_the_threshold(tmp_path):
    card = compute_dataset_card(
        synthetic_meds.write(tmp_path / "tiny", synthetic_meds.events(subjects=10))
    )
    overview.validate_card(card)
    assert card["size"]["subjects"] is None and card["size"]["events"] is None
    assert card["namespaces"]["items"] == [] and card["time_coverage"]["items"] == []
    assert card["limitations"][0]["id"] == "too_few_subjects"


def test_many_shards(tmp_path):
    root = synthetic_meds.write(tmp_path / "many", shards_per_split=40)
    card = compute_dataset_card(root)
    assert (
        card["dataset"]["layout"]["shards"] == 120 and card["size"]["subjects"] == 200
    )


def test_a_tampered_or_foreign_card_is_refused(card, tmp_path):
    changed = json.loads(json.dumps(card))
    changed["size"]["subjects"] = 7
    with pytest.raises(ValueError, match="content_hash"):
        overview.validate_card(changed)
    with pytest.raises(ValueError, match="Not a dataset card"):
        overview.validate_card({"kind": "something-else"})
    newer = {**card, "schema_version": "2.0.0"}
    with pytest.raises(ValueError, match="not supported"):
        overview.validate_card(newer)
    with pytest.raises(FileNotFoundError):
        compute_dataset_card(tmp_path / "missing")


def test_command_line_writes_validates_and_renders(root, tmp_path, capsys):
    out = tmp_path / "out" / overview.CARD_FILENAME
    assert (
        overview.main(
            ["overview", str(root), "--output", str(out), "--time-bucket", "quarter"]
        )
        == 0
    )
    written = overview.load_card(out)
    assert written["time_coverage"]["bucket"] == "quarter"
    assert overview.main(["validate", str(out)]) == 0
    assert overview.main(["overview", str(root), "--format", "markdown"]) == 0
    printed = capsys.readouterr().out
    assert "not differential privacy" in printed and "detected heuristically" in printed
    assert "| death | suppressed | unknown | unknown |" in printed
    assert overview.main(["overview", str(tmp_path / "nowhere")]) == 2
    assert overview.main(["schema"]) == 0


def test_the_module_needs_no_dash():
    code = "import sys, MEDS_Inspect.overview; assert 'dash' not in sys.modules and 'pandas' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.integration
@pytest.mark.skipif(
    not (DEMO / "data").is_dir(), reason="the bundled MIMIC-IV demo is not present"
)
def test_public_mimic_demo():
    card = compute_dataset_card(DEMO, OverviewConfig(min_subjects=1))
    overview.validate_card(card)
    assert card["size"]["subjects"] == 100 and card["etl"]["meds_version"] == "0.3.3"
    assert {s["split"]: s["subjects"] for s in card["splits"]["items"]} == {
        "train": 80,
        "tuning": 10,
        "held_out": 10,
    }
    assert (
        family(card, "death")["subjects"] == 31
        and family(card, "admission")["status"] == "detected"
    )
    assert (
        card["time_coverage"]["implausible_years"] is True
    )  # MIMIC's dates are shifted
    suppressed = compute_dataset_card(DEMO)
    assert all(
        s["subjects"] is None
        for s in suppressed["splits"]["items"]
        if s["split"] != "train"
    )


def test_card_renders_in_the_app_and_is_cached(root, tmp_path):
    import shutil

    from MEDS_Inspect.overview_view import cached_card, render_card

    copy = tmp_path / "copy"
    shutil.copytree(root, copy)
    first = cached_card(str(copy))
    assert (copy / ".meds_inspect_cache" / overview.CARD_FILENAME).is_file()
    assert cached_card(str(copy)) == first  # read back, not computed again
    assert cached_card(str(copy), min_subjects=1)["privacy"]["min_subjects"] == 1
    text = str(render_card(first))
    assert "not differential privacy" in text and "unknown" in text
    assert synthetic_meds.SECRET_TEXT not in text
