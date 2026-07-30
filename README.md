# Data Breach Notice Extraction Project

This repository contains scraping, parsing, and structured extraction workflows
for U.S. data breach notification records. The project collects breach notice
metadata and PDFs from state data breach databases, converts PDFs into
Markdown, and extracts standardized JSON fields with either the
OpenAI API or local LLM workflows on UNC's Longleaf cluster.

Raw PDFs, generated model outputs, temporary files, local virtual environments,
and private credential files are intentionally excluded from GitHub.

## Repository Layout

| Path | Purpose |
| --- | --- |
| `scripts/scrapers/` | State-specific scrapers for data breach notice pages and PDFs. |
| `scripts/parse_breach_pdfs.py` | Converts raw breach notice PDFs into Markdown and also creates manifests, logs, and review queues. |
| `scripts/breach_extraction/` | OpenAI extraction prompts, shared extraction cores, state entry points, comparison utilities, and review tooling. |
| `schema/` | JSON schemas used for structured extraction and validation. |
| `llm_workflows/` | Sanitized copy of local_LLMs, currently containing extraction scripts for Delaware, Hawaii, Maryland, Vermont, and Wisconsin. |
| `sbatch/` | SLURM job scripts for running scrapers and extraction jobs on Longleaf. |
| `data-breach-list-2026-05-15T14-18-11.csv` | Committed source snapshot/list used by the project. |
| `.gitignore` | Keeps raw data, outputs, local LLM config, caches, and tokens/keys out of Git. |

## State Coverage

The repository currently includes scripts for California, Delaware, Hawaii,
Iowa, Maryland, Vermont, Washington, and Wisconsin. Some states have scripts for
extraction using local_LLMs on Longleaf.

The local_LLMs directory includes state-specific work for:

- Delaware
- Hawaii
- Maryland
- Vermont
- Wisconsin

## Setup

Create and activate a Python environment:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
```

Install the common dependencies used by the scrapers, PDF parser, and OpenAI
extraction scripts:

```powershell
python -m pip install requests beautifulsoup4 urllib3 playwright pymupdf openai pandas numpy
python -m playwright install chromium
```

The local LLM workflows have heavier GPU/HPC dependencies such as PyTorch,
Transformers, vLLM, and Hugging Face tooling. See
[`llm_workflows/README.md`](llm_workflows/README.md) for that setup path.

## Data And Credential Policy

The following are intentionally not tracked:

- `data/`
- `outputs/`
- `archive/`
- `backups/`
- `tmp/`
- `.venv/`
- `local_LLMs/`
- `llm_workflows/config.sh`

Do not commit API keys or access tokens. OpenAI extraction scripts read keys
from `OPENAI_API_KEY` or from `--api-key-file`. Local LLM scripts use
`llm_workflows/config.sh`, which should be created from
`llm_workflows/config.sh.example` and kept local.

PowerShell example for OpenAI extraction:

```powershell
$env:OPENAI_API_KEY = "sk-..."
```

File-based example:

```powershell
python scripts/breach_extraction/extraction_scripts/extract_breach_info_ca.py `
  --input-dir data/interim/california/markdown `
  --api-key-file C:\path\to\openai_api_key.txt `
  --limit 10
```

## Typical Workflow

### 1. Scrape State Breach Notices

Run a state scraper to download notice PDFs, raw HTML, metadata, and logs into
the ignored `data/` folder.

California example:

```powershell
python scripts/scrapers/scrape_ca_pdfs.py `
  --output-dir data/california `
  --limit 10 `
  --delay 1
```

Maryland example:

```powershell
python scripts/scrapers/scrape_md_pdfs.py `
  --output-dir data/maryland `
  --limit 10 `
  --delay 0.5
```

Wisconsin stores data breach notices as structured HTML records rather than a simple PDF table:

```powershell
python scripts/scrapers/scrape_wi_data_breaches.py `
  --output-dir data/wisconsin `
  --interim-dir data/interim/wisconsin `
  --sources all
```

Scraper outputs generally include:

- `raw_html/`
- `raw_pdfs/`
- `metadata/`
- `logs/`

Use  `--delay` values when collecting live data from state databases

### 2. Parse PDFs To Markdown

Convert raw PDFs into Markdown, section JSON, parser profiles, manifests, and
review queues:

```powershell
python scripts/parse_breach_pdfs.py `
  --input-dir data/california/raw_pdfs `
  --output-dir data/interim/california `
  --state CA `
  --metadata-csv data/california/metadata/ca_completed_pdf_downloads.csv
```

Typical parser output:

```text
data/interim/<state>/
  markdown/
  sections/
  profiles/
  manifest.csv
  review_queue.csv
  logs/
```

PDFs with very little extractable text are flagged for human review or OCR.

### 3. Extract Structured JSON With OpenAI

The processed extraction scripts combine Markdown or PDFs with project prompts
and JSON schemas. Start with a dry run:

```powershell
python scripts/breach_extraction/extraction_scripts/extract_breach_info_ca.py `
  --input-dir data/interim/california/markdown `
  --limit 1 `
  --dry-run
```

Then run extraction:

```powershell
python scripts/breach_extraction/extraction_scripts/extract_breach_info_ca.py `
  --input-dir data/interim/california/markdown `
  --output-dir data/processed2/california/model_json `
  --limit 10 `
  --overwrite
```

Maryland also has a direct-PDF extraction entry point that can use Maryland OAG
metadata as supporting evidence:

```powershell
python scripts/breach_extraction/extraction_scripts/extract_breach_info_md.py `
  --input-dir data/maryland/raw_pdfs `
  --output-dir data/processed2/maryland/model_json_pdf `
  --metadata-csv data/maryland/metadata/md_completed_pdf_downloads.csv `
  --limit 10
```

Outputs are written under `data/processed2/...` and include model JSON, logs,
manifests, and review queues depending on the runner.

### 4. Run Local LLM Workflows

The `llm_workflows/` folder contains the sanitized Longleaf workflow copy for
local model runs. Create a local config file before using those scripts:

```bash
cd llm_workflows
cp config.sh.example config.sh
```

Edit `config.sh` with local Longleaf paths and Hugging Face settings. The file
is ignored by Git and should not be committed.

State folders contain parsing, OCR-to-Markdown, Gemma, Qwen, and GLM workflow
scripts where applicable.

### 5. Review And Compare Outputs

Utilities under `scripts/breach_extraction/extraction_scripts/` and
`scripts/` support comparison and manual review workflows, including:

- comparing LLM extraction outputs across different models and runs
- comparing Maryland extraction outputs against Office of the Attorney General (OAG) table metadata
- generating manual-review templates from processed outputs

Example:

```powershell
python scripts/generate_processed2_manual_review_template.py
```

## Schemas And Prompts

Structured extraction uses schemas in `schema/` and prompts in
`scripts/breach_extraction/extraction_prompts/`. The processed schemas are
designed around normalized breach-notice concepts such as:

- entity roles
- incident and discovery dates
- affected-individual counts
- exposed data types
- remediation actions
- evidence and confidence metadata

## Longleaf Notes

SLURM scripts for scrapers live in `sbatch/`. They use absolute paths from the
original research environment and should be reviewed before reuse on another
account or project directory.

The local LLM workflows are documented separately in
[`llm_workflows/README.md`](llm_workflows/README.md).

## GitHub Safety Checklist

Before committing new work, check that generated data and any tokens or API keys are not
staged:

```powershell
git status --short --ignored
git diff --cached --name-only
```

Useful secret-pattern check for staged changes:

```powershell
git diff --cached -U0 --no-ext-diff | rg --pcre2 -q "(sk-[A-Za-z0-9][A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9_]{30,}|github_pat_[A-Za-z0-9_]{20,}_[A-Za-z0-9_]{20,}|(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|hf_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|-----BEGIN (?:RSA |DSA |EC |OPENSSH |PGP )?PRIVATE KEY-----)"
if ($LASTEXITCODE -eq 0) { throw "Potential secret found in staged diff. Do not commit." } else { "No strong token patterns found in staged diff." }
```
