#!/bin/bash

#SBATCH -p l40-gpu
#SBATCH --qos=gpu_access
#SBATCH -N 1
#SBATCH -n 1
#SBATCH --gres=gpu:1
#SBATCH --mem=64g
#SBATCH -t 3-00:00:00
#SBATCH --mail-type=all
#SBATCH --job-name=de_qwen_ocr_md

set -euo pipefail

# Submit from local_LLMs/delaware:
#   sbatch < run_qwen_ocr_to_md.sh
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

if is_true "${DE_QWEN_OCR_INSTALL_DEPS:-}"; then
    echo "Installing Qwen OCR-to-Markdown dependencies into the active Python environment..."
    python3.12 -m pip install --no-user pymupdf pillow
fi

if ! python3.12 -c "import fitz; from PIL import Image" >/dev/null 2>&1; then
    echo "PyMuPDF and Pillow are required for PDF rendering."
    echo "Submit a one-time install/smoke job from local_LLMs/delaware with:"
    echo "  sbatch --export=ALL,DE_QWEN_OCR_INSTALL_DEPS=1,DE_QWEN_OCR_LIMIT=1,DE_QWEN_OCR_MAX_PAGES=3 < run_qwen_ocr_to_md.sh"
    exit 1
fi

ARGS=()

if [[ -n "${DE_QWEN_OCR_INPUT_MANIFEST:-}" ]]; then
    ARGS+=(--input-manifest "$DE_QWEN_OCR_INPUT_MANIFEST")
fi
if [[ -n "${DE_QWEN_OCR_OUTPUT_DIR:-}" ]]; then
    ARGS+=(--output-dir "$DE_QWEN_OCR_OUTPUT_DIR")
fi
if [[ -n "${DE_QWEN_OCR_MODEL:-}" ]]; then
    ARGS+=(--model "$DE_QWEN_OCR_MODEL")
fi
if [[ -n "${DE_QWEN_OCR_LIMIT:-}" ]]; then
    ARGS+=(--limit "$DE_QWEN_OCR_LIMIT")
fi
if [[ -n "${DE_QWEN_OCR_BATCH_SIZE:-}" ]]; then
    ARGS+=(--batch-size "$DE_QWEN_OCR_BATCH_SIZE")
fi
if [[ -n "${DE_QWEN_OCR_MAX_PAGES:-}" ]]; then
    ARGS+=(--max-pages "$DE_QWEN_OCR_MAX_PAGES")
fi
if [[ -n "${DE_QWEN_OCR_RENDER_DPI:-}" ]]; then
    ARGS+=(--render-dpi "$DE_QWEN_OCR_RENDER_DPI")
fi
if [[ -n "${DE_QWEN_OCR_MAX_IMAGE_SIDE:-}" ]]; then
    ARGS+=(--max-image-side "$DE_QWEN_OCR_MAX_IMAGE_SIDE")
fi
if [[ -n "${DE_QWEN_OCR_MAX_MODEL_LEN:-}" ]]; then
    ARGS+=(--max-model-len "$DE_QWEN_OCR_MAX_MODEL_LEN")
fi
if [[ -n "${DE_QWEN_OCR_MAX_OUTPUT_TOKENS:-}" ]]; then
    ARGS+=(--max-output-tokens "$DE_QWEN_OCR_MAX_OUTPUT_TOKENS")
fi
if [[ -n "${DE_QWEN_OCR_GPU_MEMORY_UTILIZATION:-}" ]]; then
    ARGS+=(--gpu-memory-utilization "$DE_QWEN_OCR_GPU_MEMORY_UTILIZATION")
fi
if is_true "${DE_QWEN_OCR_OVERWRITE:-}"; then
    ARGS+=(--overwrite)
fi

echo "Running: python3.12 run_qwen_ocr_to_md.py ${ARGS[*]}"
python3.12 run_qwen_ocr_to_md.py "${ARGS[@]}"
