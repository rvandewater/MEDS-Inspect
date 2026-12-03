# Dataset card

A dataset card is a small JSON file that says what is in a MEDS dataset, in aggregates only. It is made
once per dataset, before anyone defines a prediction task, and it is meant to be read by people (the
*Dataset Card* tab, `--format markdown`) and by programs (Ask-MEDS, task-authoring agents, TaskGUIder).

```bash
meds-inspect overview /path/to/meds --output dataset_card.json
meds-inspect overview /path/to/meds --format markdown # for reading
meds-inspect overview /path/to/meds --level public -o dataset_card.public.json
meds-inspect validate dataset_card.json               # schema and content hash
meds-inspect schema                                   # the JSON schema
```

```python
from MEDS_Inspect.overview import OverviewConfig, compute_dataset_card

card = compute_dataset_card("/path/to/meds", OverviewConfig(min_subjects=20))
```

`MEDS_Inspect.overview` imports only Polars and the standard library, never Dash.

## What it answers

| Question                                              | Section                                                           |
| ----------------------------------------------------- | ----------------------------------------------------------------- |
| How big is it, and how is it split?                   | `size`, `splits`                                                  |
| Which years does it cover?                            | `time_coverage` (by year or quarter)                              |
| Is there enough history and follow-up?                | `subject_density` (`observed_span_days`, `subjects_with_span_at_least`) |
| Which kinds of events exist?                          | `event_families`, `namespaces`                                    |
| Which codes carry numeric or text values? What units? | `value_modalities`, `namespaces[].value_modality`, `top_codes`    |
| What will limit task definition here?                 | `limitations`                                                     |

The schema is [`dataset_card.schema.json`](../src/MEDS_Inspect/schemas/dataset_card.schema.json)
(`schema_version` 1.x). Minor versions only add fields; a reader must ignore fields it does not know and
refuse another major version.

## Two levels

| `level`        | For                                    | Contains                                                                                  |
| -------------- | -------------------------------------- | ----------------------------------------------------------------------------------------- |
| `credentialed` | people who may use the dataset         | counts with small-cell suppression, quantiles, the most common codes per namespace       |
| `public`       | people who may only know it exists     | names (splits, namespaces, families), order-of-magnitude bands, the covered years, limitations; no count, no code, no quantile |

`coarsen(card)` derives the public card from a credentialed one. Whether a public card of a restricted
dataset may be shown at all is the data owner's decision, not this tool's.

## Privacy: k-suppression, not differential privacy

- A subject count below `min_subjects` (default 20, as in suMEDS and Ask-MEDS) is `null`, which means
  *unknown*. It is never written as 0. A true 0 is 0.
- An event count is given only for a group whose subject count is given.
- Rare namespaces and rare time buckets are pooled. The pool is counted only when it has enough subjects.
- When exactly one split or histogram bin is small, the next smallest is withheld too, so that it cannot
  be found by subtraction.
- A quantile is given only when at least `min_subjects` subjects lie on each side of it. No minimum or
  maximum per subject is given.
- The card holds no subject id, no timestamp finer than the bucket, no `numeric_value` and no
  `text_value`. Its provenance names the dataset folder, not its path.

This gives no formal guarantee. The event count of a withheld pool can be bounded by subtracting the
reported groups from the total. Two cards of one dataset made with different parameters can be compared
with each other. Code names, namespace names and unit strings are released when enough subjects have
them, so a dataset whose code names embed patient-level text must not be summarized this way.
`--min-subjects 1` turns suppression off and is only right for openly licensed data.

## Heuristics, and how to override them

- **Namespaces** are the part of a code before `//` (or `/` when most codes have no `//`); `--delimiter`
  sets it.
- **Event families** (birth, death, admission, discharge, ICU stay, ED visit, transfer, labs, vitals,
  diagnoses, procedures, medications, demographics) are matched by regular expressions on code names,
  listed in the card under `event_families.rules`. They describe naming, not medicine: *not detected*
  means the rules found no such name. `--family-rules rules.json` adds rules that are tried first:

  ```json
  {"extend_default": true, "families": [{"family": "death", "patterns": ["^Outcome/Passed_Away"]}]}
  ```

- **Limitations** are derived from the card's own numbers, each with its evidence, and marked
  `heuristic`. Examples: no death codes detected, half of the subjects observed for less than a year,
  calendar years outside 1900 to 2100 (date-shifted data), events stamped at midnight (dates without
  times), diagnosis codes that share their timestamp with a discharge, a split with too few subjects.
  Site information is not part of MEDS, so the card says nothing about single-site data.
- Birth events are left out of time coverage and observed spans, because a birth date says nothing about
  when a subject was observed.

## Cost

The data is read with lazy Polars scans on the streaming engine in two passes, plus at most two small
ones (when something was pooled; when diagnoses and discharges both exist). The number of passes does
not grow with the number of codes or shards. One row per subject and one per distinct code are held in
memory. Shards may differ in their optional columns; they must agree on the types of `subject_id`,
`time` and `code`.
