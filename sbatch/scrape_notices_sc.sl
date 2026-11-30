#!/bin/bash
#SBATCH --job-name=scrape_notices_sc
#SBATCH --partition=datamover
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --mem=4G
#SBATCH --time=04:00:00
#SBATCH --dependency=singleton
#SBATCH --signal=B:USR1@600

set -euo pipefail
exec "${BREACH_SCRAPE_PYTHON:-python3}" -u scripts/scrapers/scrape_notices.py south_carolina "$@"
