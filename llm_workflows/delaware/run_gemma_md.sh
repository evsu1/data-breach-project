#!/bin/bash

#SBATCH -p l40-gpu
#SBATCH --qos=gpu_access
#SBATCH -N 1
#SBATCH -n 1
#SBATCH --gres=gpu:1
#SBATCH --mem=64g
#SBATCH -t 3-00:00:00
#SBATCH --mail-type=all
#SBATCH --job-name=de_gemma_md

set -euo pipefail

# Submit from local_LLMs/delaware:
#   sbatch < run_gemma_md.sh
if [[ ! -f "../config.sh" ]]; then
    echo "Could not find ../config.sh. Submit this job from local_LLMs/delaware."
    exit 1
fi

source ../config.sh

DEFAULT_LLM_CONDA_ENV_PATH="/users/e/v/evsu1/local_LLMs/llm-env-v1"
if [[ -z "${LLM_CONDA_ENV_PATH:-}" || "${LLM_CONDA_ENV_PATH}" == *"/proj/mylab/projects/myonyen/"* || ! -d "${LLM_CONDA_ENV_PATH}" ]]; then
    echo "LLM_CONDA_ENV_PATH is missing, placeholder, or not found: ${LLM_CONDA_ENV_PATH:-<unset>}"
    echo "Using Delaware Longleaf default: ${DEFAULT_LLM_CONDA_ENV_PATH}"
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

if is_true "${DE_GEMMA_INSTALL_DEPS:-}"; then
    echo "Installing Gemma Markdown extraction dependencies into the active Python environment..."
    python3.12 -m pip install --no-user -U transformers torch torchvision accelerate
fi

if ! python3.12 -c "import torch, transformers" >/dev/null 2>&1; then
    echo "Missing dependencies for Gemma Markdown extraction."
    echo "Submit a one-time install/smoke job from local_LLMs/delaware with:"
    echo "  sbatch --export=ALL,DE_GEMMA_INSTALL_DEPS=1,DE_GEMMA_LIMIT=2 < run_gemma_md.sh"
    exit 1
fi

ARGS=()

if [[ -n "${DE_GEMMA_INPUT_MANIFEST:-}" ]]; then
    ARGS+=(--input-manifest "$DE_GEMMA_INPUT_MANIFEST")
fi
if [[ -n "${DE_GEMMA_OUTPUT_DIR:-}" ]]; then
    ARGS+=(--output-dir "$DE_GEMMA_OUTPUT_DIR")
fi
if [[ -n "${DE_GEMMA_SCHEMA_PATH:-}" ]]; then
    ARGS+=(--schema-path "$DE_GEMMA_SCHEMA_PATH")
fi
if [[ -n "${DE_GEMMA_PROMPT_PATH:-}" ]]; then
    ARGS+=(--prompt-path "$DE_GEMMA_PROMPT_PATH")
fi
if [[ -n "${DE_GEMMA_METADATA_CSV:-}" ]]; then
    ARGS+=(--metadata-csv "$DE_GEMMA_METADATA_CSV")
fi
if [[ -n "${DE_GEMMA_MODEL:-}" ]]; then
    ARGS+=(--model "$DE_GEMMA_MODEL")
fi
if [[ -n "${DE_GEMMA_LIMIT:-}" ]]; then
    ARGS+=(--limit "$DE_GEMMA_LIMIT")
fi
if [[ -n "${DE_GEMMA_MAX_MODEL_LEN:-}" ]]; then
    ARGS+=(--max-model-len "$DE_GEMMA_MAX_MODEL_LEN")
fi
if [[ -n "${DE_GEMMA_MAX_NEW_TOKENS:-}" ]]; then
    ARGS+=(--max-new-tokens "$DE_GEMMA_MAX_NEW_TOKENS")
fi
if [[ -n "${DE_GEMMA_MIN_TEXT_CHARS:-}" ]]; then
    ARGS+=(--min-text-chars "$DE_GEMMA_MIN_TEXT_CHARS")
fi
if [[ -n "${DE_GEMMA_TORCH_DTYPE:-}" ]]; then
    ARGS+=(--torch-dtype "$DE_GEMMA_TORCH_DTYPE")
fi
if [[ -n "${DE_GEMMA_DEVICE_MAP:-}" ]]; then
    ARGS+=(--device-map "$DE_GEMMA_DEVICE_MAP")
fi
if is_true "${DE_GEMMA_OVERWRITE:-}"; then
    ARGS+=(--overwrite)
fi
if [[ "${DE_GEMMA_USE_OAG_METADATA:-1}" == "0" ]]; then
    ARGS+=(--no-oag-metadata)
fi

echo "Running: python3.12 run_gemma_md.py ${ARGS[*]}"
python3.12 run_gemma_md.py "${ARGS[@]}"
