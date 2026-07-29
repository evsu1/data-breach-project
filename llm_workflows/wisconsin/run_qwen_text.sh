#!/bin/bash

#SBATCH -p l40-gpu
#SBATCH --qos=gpu_access
#SBATCH -N 1
#SBATCH -n 1
#SBATCH --gres=gpu:1
#SBATCH --mem=64g
#SBATCH -t 3-00:00:00
#SBATCH --mail-type=all
#SBATCH --job-name=wi_qwen_text

set -euo pipefail

# Submit from local_LLMs/wisconsin:
#   sbatch < run_qwen_text.sh
if [[ ! -f "../config.sh" ]]; then
    echo "Could not find ../config.sh. Submit this job from local_LLMs/wisconsin."
    exit 1
fi

source ../config.sh

DEFAULT_LLM_CONDA_ENV_PATH="/users/e/v/evsu1/local_LLMs/llm-env-v1"
if [[ -z "${LLM_CONDA_ENV_PATH:-}" || "${LLM_CONDA_ENV_PATH}" == *"/proj/mylab/projects/myonyen/"* || ! -d "${LLM_CONDA_ENV_PATH}" ]]; then
    echo "LLM_CONDA_ENV_PATH is missing, placeholder, or not found: ${LLM_CONDA_ENV_PATH:-<unset>}"
    echo "Using Wisconsin Longleaf default: ${DEFAULT_LLM_CONDA_ENV_PATH}"
    LLM_CONDA_ENV_PATH="$DEFAULT_LLM_CONDA_ENV_PATH"
fi

module purge
module load anaconda
if [[ -n "${CUDA_MODULE_VERSION:-}" ]]; then
    module load "$CUDA_MODULE_VERSION"
fi

conda activate "$LLM_CONDA_ENV_PATH"

echo "LLM_CONDA_ENV_PATH=${LLM_CONDA_ENV_PATH}"
echo "python3.12 path: $(which python3.12)"
python3.12 -m pip --version

export HF_HOME
export HF_TOKEN="${HUGGING_FACE_HUB_TOKEN:-}"
export HUGGING_FACE_HUB_TOKEN="${HUGGING_FACE_HUB_TOKEN:-}"
export PYTHONWARNINGS="ignore"

is_true() {
    case "${1:-}" in
        1|true|TRUE|yes|YES|y|Y) return 0 ;;
        *) return 1 ;;
    esac
}

ARGS=()

if [[ -n "${WI_QWEN_INPUT_MANIFEST:-}" ]]; then
    ARGS+=(--input-manifest "$WI_QWEN_INPUT_MANIFEST")
fi
if [[ -n "${WI_QWEN_RECORD_LINKS_CSV:-}" ]]; then
    ARGS+=(--record-links-csv "$WI_QWEN_RECORD_LINKS_CSV")
fi
if [[ -n "${WI_QWEN_OUTPUT_DIR:-}" ]]; then
    ARGS+=(--output-dir "$WI_QWEN_OUTPUT_DIR")
fi
if [[ -n "${WI_QWEN_SCHEMA_PATH:-}" ]]; then
    ARGS+=(--schema-path "$WI_QWEN_SCHEMA_PATH")
fi
if [[ -n "${WI_QWEN_PROMPT_PATH:-}" ]]; then
    ARGS+=(--prompt-path "$WI_QWEN_PROMPT_PATH")
fi
if [[ -n "${WI_QWEN_MODEL:-}" ]]; then
    ARGS+=(--model "$WI_QWEN_MODEL")
fi
if [[ -n "${WI_QWEN_LIMIT:-}" ]]; then
    ARGS+=(--limit "$WI_QWEN_LIMIT")
fi
if [[ -n "${WI_QWEN_BATCH_SIZE:-}" ]]; then
    ARGS+=(--batch-size "$WI_QWEN_BATCH_SIZE")
fi
if [[ -n "${WI_QWEN_MAX_MODEL_LEN:-}" ]]; then
    ARGS+=(--max-model-len "$WI_QWEN_MAX_MODEL_LEN")
fi
if [[ -n "${WI_QWEN_MAX_OUTPUT_TOKENS:-}" ]]; then
    ARGS+=(--max-output-tokens "$WI_QWEN_MAX_OUTPUT_TOKENS")
fi
if [[ -n "${WI_QWEN_MIN_TEXT_CHARS:-}" ]]; then
    ARGS+=(--min-text-chars "$WI_QWEN_MIN_TEXT_CHARS")
fi
if is_true "${WI_QWEN_OVERWRITE:-}"; then
    ARGS+=(--overwrite)
fi

echo "Running: python3.12 run_qwen_text.py ${ARGS[*]}"
python3.12 run_qwen_text.py "${ARGS[@]}"
