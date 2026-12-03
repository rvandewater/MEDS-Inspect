![MEDS-Inspect Logo](assets/meds_inspect_logo.svg)

# 🕵️ MEDS-Inspect

[![PyPI - Version](https://img.shields.io/pypi/v/MEDS-Inspect)](https://pypi.org/project/MEDS-Inspect/)
[![Documentation Status](https://readthedocs.org/projects/meds-inspect/badge/?version=latest)](https://meds-inspect.readthedocs.io/en/latest/?badge=latest)
[![codecov](https://codecov.io/gh/rvandewater/MEDS-Inspect/graph/badge.svg?token=E7H6HKZV3O)](https://codecov.io/gh/rvandewater/MEDS-Inspect)
[![tests](https://github.com/rvandewater/MEDS-Inspect/actions/workflows/tests.yaml/badge.svg)](https://github.com/rvandewater/MEDS-Inspect/actions/workflows/tests.yml)
[![code-quality](https://github.com/rvandewater/MEDS-Inspect/actions/workflows/code-quality-main.yaml/badge.svg)](https://github.com/rvandewater/MEDS-Inspect/actions/workflows/code-quality-main.yaml)
![python](https://img.shields.io/badge/-Python_3.12-blue?logo=python&logoColor=white)
![Static Badge](https://img.shields.io/badge/MEDS-0.3.3-blue)
[![license](https://img.shields.io/badge/License-MIT-green.svg?labelColor=gray)](https://github.com/rvandewater/MEDS-Inspect#license)
[![PRs](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](https://github.com/rvandewater/MEDS-Inspect/pulls)
[![contributors](https://img.shields.io/github/contributors/rvandewater/MEDS-Inspect.svg)](https://github.com/rvandewater/MEDS-Inspect/graphs/contributors)
[![DOI](https://zenodo.org/badge/914776878.svg)](https://doi.org/10.5281/zenodo.14892253)

MEDS (Medical Event Data Standard) is "the simplest possible standard for health AI" (https://medical-event-data-standard.github.io/).

But after building your own MEDS ETL you might be wondering:

- Is my ETL missing data?
- What codes are contained in my dataset?
- How does my data compare to other MEDS datasets?
- What preprocessing steps are still needed in order to train models?

.. and many more questions related to data exploration.

MEDS-Inspect is an interactive data visualization app that supports you in your data quest.

## Getting started

You can use any of the ETLs available in the MEDS ecosystem to create your own MEDS dataset, see [here for an updated list](https://medical-event-data-standard.github.io/docs/intro_pages/ecosystem?topics=Dataset+ETLs).

```bash
pip install MEDS-Inspect
```

Then start a server with the following:

```bash
MEDS_Inspect port=8052 +initial_path="path/to/your/meds/dataset"
```

This will start a local web app that you can access in your browser. Running this command without a file path will
default to the MIMIC-IV Demo data in MEDS

You should also be able to enter an arbitrary filepath from the GUI.

On HPC systems you might need to forward the port, for example with SSH tunneling:

```bash
ssh -N -f -L localhost:8090:localhost:8090 remote_user@remote_host
```

Then access the app at `localhost:8090` in your browser. For any problems, please refer to your
system administrator.

## Dataset card (headless)

Before defining a prediction task, get an aggregate-only overview of a dataset: sizes, splits, covered
years, follow-up per subject, event families, value types and what will limit task definition.

```bash
meds-inspect overview path/to/your/meds/dataset --output dataset_card.json
meds-inspect overview path/to/your/meds/dataset --format markdown
```

The same card is shown in the app's *Dataset Card* tab. Subject counts below 20 are reported as unknown
(k-suppression, not differential privacy). See [docs/dataset-card.md](docs/dataset-card.md) for the
schema, the two levels (`credentialed` and `public`) and the heuristics.

## Getting started (development)

Clone repository:

```bash
git clone https://github.com/rvandewater/MEDS-Inspect.git
cd MEDS-Inspect
```

Create environment:

```bash
conda create -n "meds-inspect" python=3.12
conda activate meds-inspect
```

Install requirements:

```bash
pip install -r requirements.txt
```

Launch app:

```bash
python src/MEDS_Inspect/__main__.py
```

This should start a locally hosted web app.

## Functionality

You can start the caching directly from the command line. Caching creates the folder `.meds-inspect-cache`

```bash
python MEDS_Inspect_cache path/to/your/favorite/meds/dataset
```

> [!NOTE]
> you need to input the directory with your /data and /metadata folder, for example: `/sicdb/MEDS_cohort`\\

Impression:
![Screenshot 2025-01-13 at 11-53-07 MEDS INSPECT](https://github.com/user-attachments/assets/03b81fdd-689c-4151-a522-b5b52db74e66)
