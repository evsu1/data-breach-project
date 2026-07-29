#!/bin/bash

#SBATCH --job-name=scrape_md_pdfs
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --time=24:00:00
#SBATCH --mem=8G
#SBATCH --output=/users/e/v/evsu1/logs/maryland/scrape_md_pdfs_%j.out
#SBATCH --error=/users/e/v/evsu1/logs/maryland/scrape_md_pdfs_%j.err

cd /users/e/v/evsu1/scripts

python -u scrape_md_pdfs.py \
  --delay 0.5 \
  --max-pages 200 \
  --output-dir /users/e/v/evsu1/data/maryland