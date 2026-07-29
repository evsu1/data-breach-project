#!/bin/bash

#SBATCH -p l40-gpu
#SBATCH --qos=gpu_access
#SBATCH -N 1
#SBATCH -n 1
#SBATCH --gres=gpu:1
#SBATCH --mem=64g
#SBATCH -t 3-00:00:00
#SBATCH --mail-type=all
#SBATCH --job-name=md_gemma_ocr_md

set -euo pipefail

# Submit from local_LLMs/maryland:
#   sbatch < run_gemma_ocr_to_md.sh
if [[ ! -f "../config.sh" ]]; then
    echo "Could not find ../config.sh. Submit this job from local_LLMs/maryland."
    exit 1
fi

source ../config.sh

DEFAULT_LLM_CONDA_ENV_PATH="/users/e/v/evsu1/local_LLMs/llm-env-v1"
if [[ -z "${LLM_CONDA_ENV_PATH:-}" || "${LLM_CONDA_ENV_PATH}" == *"/proj/mylab/projects/myonyen/"* || ! -d "${LLM_CONDA_ENV_PATH}" ]]; then
    echo "LLM_CONDA_ENV_PATH is missing, placeholder, or not found: ${LLM_CONDA_ENV_PATH:-<unset>}"
    echo "Using Maryland Longleaf default: ${DEFAULT_LLM_CONDA_ENV_PATH}"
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

if is_true "${MD_GEMMA_OCR_INSTALL_DEPS:-}"; then
    echo "Installing Gemma OCR-to-Markdown dependencies into the active Python environment..."
    python3.12 -m pip install --no-user -U transformers torch torchvision accelerate pymupdf pillow
fi

if ! python3.12 -c "import torch, transformers, fitz; from PIL import Image" >/dev/null 2>&1; then
    echo "Missing dependencies for Gemma OCR-to-Markdown."
    echo "Submit a one-time install/smoke job from local_LLMs/maryland with:"
    echo "  sbatch --export=ALL,MD_GEMMA_OCR_INSTALL_DEPS=1,MD_GEMMA_OCR_LIMIT=1,MD_GEMMA_OCR_MAX_PAGES=3 < run_gemma_ocr_to_md.sh"
    exit 1
fi

ARGS=()

if [[ -n "${MD_GEMMA_OCR_INPUT_MANIFEST:-}" ]]; then
    ARGS+=(--input-manifest "$MD_GEMMA_OCR_INPUT_MANIFEST")
fi
if [[ -n "${MD_GEMMA_OCR_OUTPUT_DIR:-}" ]]; then
    ARGS+=(--output-dir "$MD_GEMMA_OCR_OUTPUT_DIR")
fi
if [[ -n "${MD_GEMMA_OCR_MODEL:-}" ]]; then
    ARGS+=(--model "$MD_GEMMA_OCR_MODEL")
fi
if [[ -n "${MD_GEMMA_OCR_LIMIT:-}" ]]; then
    ARGS+=(--limit "$MD_GEMMA_OCR_LIMIT")
fi
if [[ -n "${MD_GEMMA_OCR_MAX_PAGES:-}" ]]; then
    ARGS+=(--max-pages "$MD_GEMMA_OCR_MAX_PAGES")
fi
if [[ -n "${MD_GEMMA_OCR_RENDER_DPI:-}" ]]; then
    ARGS+=(--render-dpi "$MD_GEMMA_OCR_RENDER_DPI")
fi
if [[ -n "${MD_GEMMA_OCR_MAX_IMAGE_SIDE:-}" ]]; then
    ARGS+=(--max-image-side "$MD_GEMMA_OCR_MAX_IMAGE_SIDE")
fi
if [[ -n "${MD_GEMMA_OCR_MAX_NEW_TOKENS:-}" ]]; then
    ARGS+=(--max-new-tokens "$MD_GEMMA_OCR_MAX_NEW_TOKENS")
fi
if [[ -n "${MD_GEMMA_OCR_TORCH_DTYPE:-}" ]]; then
    ARGS+=(--torch-dtype "$MD_GEMMA_OCR_TORCH_DTYPE")
fi
if [[ -n "${MD_GEMMA_OCR_DEVICE_MAP:-}" ]]; then
    ARGS+=(--device-map "$MD_GEMMA_OCR_DEVICE_MAP")
fi
if is_true "${MD_GEMMA_OCR_OVERWRITE:-}"; then
    ARGS+=(--overwrite)
fi

echo "Running: python3.12 run_gemma_ocr_to_md.py ${ARGS[*]}"
python3.12 run_gemma_ocr_to_md.py "${ARGS[@]}"
