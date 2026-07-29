#!/bin/bash

#SBATCH --job-name=scrape_vt_pdfs
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --time=24:00:00
#SBATCH --mem=8G
#SBATCH --output=/users/e/v/evsu1/logs/vermont/scrape_vt_pdfs_%j.out
#SBATCH --error=/users/e/v/evsu1/logs/vermont/scrape_vt_pdfs_%j.err

cd /users/e/v/evsu1/scripts

python -u scrape_vt_pdfs.py \
  --start-page 0 \
  --delay 0.5 \
  --pages 50 \
  --output-dir /users/e/v/evsu1/data/vermont