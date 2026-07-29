#!/bin/bash

#SBATCH --job-name=scrape_ca_pdfs
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --time=24:00:00
#SBATCH --mem=8G
#SBATCH --output=logs/scrape_ca_pdfs_%j.out
#SBATCH --error=logs/scrape_ca_pdfs_%j.err

mkdir -p logs

python scrape_ca_pdfs.py --delay 1.0 --output-dir data/california