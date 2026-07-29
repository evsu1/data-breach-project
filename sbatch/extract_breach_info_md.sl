#!/bin/bash

#SBATCH --job-name=extract_md_pdf
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --time=96:00:00
#SBATCH --mem=16G
#SBATCH --output=/users/e/v/evsu1/logs/maryland/extract_md_pdf_%j.out
#SBATCH --error=/users/e/v/evsu1/logs/maryland/extract_md_pdf_%j.err

cd /users/e/v/evsu1/scripts

python -u breach_extraction/extraction_scripts/extract_breach_info_md.py \
  --input-dir /users/e/v/evsu1/data/maryland/raw_pdfs \
  --output-dir /users/e/v/evsu1/data/processed2/maryland/model_json_pdf \
  --metadata-csv /users/e/v/evsu1/data/maryland/metadata/md_completed_pdf_downloads.csv \
  --api-key-file /users/e/v/evsu1/.openai_api_key \
  --max-file-mb 50 \
  --max-output-tokens 12000 \
  --retries 3 \
  --sleep 2