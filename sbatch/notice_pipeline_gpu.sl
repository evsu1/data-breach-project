#!/bin/bash
#SBATCH --job-name=notice_pipeline_gpu
#SBATCH --partition=l40-gpu
#SBATCH --qos=gpu_access
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=4
#SBATCH --gres=gpu:1
#SBATCH --mem=64G
#SBATCH --time=2-00:00:00

set -eo pipefail
source llm_workflows/notice_pipeline/stage_env.sh
if [[ -n "${CUDA_MODULE_VERSION:-}" ]]; then
    module load "$CUDA_MODULE_VERSION"
fi
exec python3.12 -u -m llm_workflows.notice_pipeline.worker "$@"
