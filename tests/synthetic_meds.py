"""A small synthetic MEDS dataset with known counts. No real patient data."""

import json
import random
from datetime import datetime, timedelta
from pathlib import Path

import polars as pl

FIRST_ID = 9_100_001
SECRET_TEXT = "SECRET-FREE-TEXT-VALUE"
SECRET_NUMBER = 987654.321
SPLITS = {"train": 140, "tuning": 45, "held_out": 15}
RARE_SUBJECTS = 5  # subjects with a death, a rare namespace and an early (rare) year


def events(subjects: int = 200, seed: int = 0) -> pl.DataFrame:
    rng = random.Random(seed)
    rows = []
    for index in range(subjects):
        subject = FIRST_ID + index
        rows.append(
            (subject, None, "GENDER//F" if index % 2 else "GENDER//M", None, None)
        )
        rows.append(
            (subject, datetime(1950 + index % 40, 1, 1), "MEDS_BIRTH", None, None)
        )
        start = datetime(2015 + index % 4, 1 + index % 12, 1, 8, 30)
        if index < RARE_SUBJECTS:
            start = datetime(2001, 3, 1, 9, 0)
        stay = timedelta(days=3 + index % 5)
        rows.append((subject, start, "HOSPITAL_ADMISSION//EMERGENCY", None, None))
        for lab in range(10 + index % 7):
            when = start + timedelta(hours=1 + lab * 5)
            rows.append(
                (
                    subject,
                    when,
                    "LAB//50912//mg/dL",
                    round(rng.uniform(0.4, 3.0), 2),
                    None,
                )
            )
        rows.append(
            (subject, start + timedelta(hours=2), "LAB//51221//%", SECRET_NUMBER, None)
        )
        rows.append(
            (subject, start + timedelta(hours=3), "NOTE//TRIAGE", None, SECRET_TEXT)
        )
        rows.append(
            (
                subject,
                start + timedelta(hours=4),
                "MEDICATION//Aspirin//Administered",
                None,
                None,
            )
        )
        rows.append((subject, start + stay, "HOSPITAL_DISCHARGE//HOME", None, None))
        rows.append((subject, start + stay, "DIAGNOSIS//ICD//10//I10", None, None))
        if index % 2:
            # A second stay, 400 days later: half of the subjects are observed for over a year.
            later = start + timedelta(days=400)
            rows.append((subject, later, "HOSPITAL_ADMISSION//ELECTIVE", None, None))
            rows.append((subject, later + stay, "HOSPITAL_DISCHARGE//HOME", None, None))
            rows.append((subject, later + stay, "DIAGNOSIS//ICD//10//E119", None, None))
        if index < RARE_SUBJECTS:
            rows.append((subject, start + stay, "MEDS_DEATH", None, None))
            rows.append(
                (
                    subject,
                    start + timedelta(hours=6),
                    f"RARE_NS//ITEM_{index}",
                    1.0,
                    None,
                )
            )
    return pl.DataFrame(
        rows,
        schema={
            "subject_id": pl.Int64,
            "time": pl.Datetime("us"),
            "code": pl.String,
            "numeric_value": pl.Float32,
            "text_value": pl.String,
        },
        orient="row",
    )


def split_of(index: int) -> str:
    bound = 0
    for name, size in SPLITS.items():
        bound += size
        if index < bound:
            return name
    return "train"


def write(
    root: Path,
    frame: pl.DataFrame | None = None,
    shards_per_split: int = 2,
    metadata: bool = True,
    flat: bool = False,
    meds_version: str = "0.4.1",
) -> Path:
    """Write ``frame`` (default: ``events()``) as a MEDS dataset under ``root``."""
    frame = events() if frame is None else frame
    id_column = "subject_id" if "subject_id" in frame.columns else "patient_id"
    ids = sorted(frame[id_column].unique().to_list())
    split = {subject: split_of(position) for position, subject in enumerate(ids)}
    data = root / "data"
    if flat:
        data.mkdir(parents=True)
        frame.write_parquet(data / "0.parquet")
    else:
        for name in SPLITS:
            members = [subject for subject in ids if split[subject] == name]
            (data / name).mkdir(parents=True)
            for shard in range(shards_per_split):
                part = members[shard::shards_per_split]
                frame.filter(pl.col(id_column).is_in(part)).write_parquet(
                    data / name / f"{shard}.parquet"
                )
    if metadata:
        (root / "metadata").mkdir()
        pl.DataFrame(
            {"subject_id": ids, "split": [split[s] for s in ids]}
        ).write_parquet(root / "metadata" / "subject_splits.parquet")
        pl.DataFrame(
            {
                "code": [
                    "LAB//50912//mg/dL",
                    "LAB//51221//%",
                    "MEDS_DEATH",
                    "LAB//NEVER//x",
                ],
                "description": ["Creatinine", "Hematocrit", "Death", "Never observed"],
                "parent_codes": [["LOINC/2160-0"], [], [], []],
                "unit": ["mg/dL", "%", None, "x"],
            }
        ).write_parquet(root / "metadata" / "codes.parquet")
        (root / "metadata" / "dataset.json").write_text(
            json.dumps(
                {
                    "dataset_name": "Synthetic",
                    "dataset_version": "1",
                    "etl_name": "tests",
                    "etl_version": "0",
                    "meds_version": meds_version,
                    "created_at": "2026-01-01T00:00:00",
                    "anything_else": "not copied",
                    "omop_meds": {
                        "midnight_is_unknown_time": True,
                        "midnight_decisions": [
                            {"table": "visit", "rows": 7, "kept": True}
                        ],
                        "splits": {"train": 0.7},
                    },
                }
            )
        )
    return root
