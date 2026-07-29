#!/bin/bash

#SBATCH --job-name=scrape_ia_pdfs
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --time=24:00:00
#SBATCH --mem=8G
#SBATCH --output=/users/e/v/evsu1/logs/iowa/scrape_ia_pdfs_%j.out
#SBATCH --error=/users/e/v/evsu1/logs/iowa/scrape_ia_pdfs_%j.err

cd /users/e/v/evsu1/scripts

python -u scrape_ia_pdfs.py \
  --start-year 2017 \
  --delay 0.5 \
  --output-dir /users/e/v/evsu1/data/iowa
