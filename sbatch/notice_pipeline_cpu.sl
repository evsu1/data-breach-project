#!/bin/bash
#SBATCH --job-name=notice_pipeline_cpu
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --mem=8G
#SBATCH --time=04:00:00

set -eo pipefail
source llm_workflows/notice_pipeline/stage_env.sh
exec python3.12 -u -m llm_workflows.notice_pipeline.worker "$@"
