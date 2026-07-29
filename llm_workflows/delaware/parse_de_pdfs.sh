#!/bin/bash

#SBATCH -p general
#SBATCH -N 1
#SBATCH -n 1
#SBATCH --mem=16g
#SBATCH -t 0-04:00:00
#SBATCH --mail-type=all
#SBATCH --job-name=de_pdf_parse

set -euo pipefail

# This wrapper assumes it is submitted from local_LLMs/delaware:
#   sbatch < parse_de_pdfs.sh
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

conda activate "$LLM_CONDA_ENV_PATH"

is_true() {
    case "${1:-}" in
        1|true|TRUE|yes|YES|y|Y) return 0 ;;
        *) return 1 ;;
    esac
}

echo "LLM_CONDA_ENV_PATH=${LLM_CONDA_ENV_PATH}"
echo "python3.12 path: $(which python3.12)"
python3.12 -m pip --version

if is_true "${DE_PARSE_INSTALL_PYMUPDF:-}"; then
    echo "Installing PyMuPDF into the active Python environment..."
    python3.12 -m pip install --no-user pymupdf
fi

if ! python3.12 -c "import fitz; print('PyMuPDF import check passed')" ; then
    echo "PyMuPDF import failed in the active Slurm environment."
    echo "Submit a one-time install job from local_LLMs/delaware with:"
    echo "  sbatch --export=ALL,DE_PARSE_INSTALL_PYMUPDF=1,DE_PARSE_LIMIT=1 < parse_de_pdfs.sh"
    exit 1
fi

ARGS=()

if [[ -n "${DE_PARSE_INPUT_DIR:-}" ]]; then
    ARGS+=(--input-dir "$DE_PARSE_INPUT_DIR")
fi
if [[ -n "${DE_PARSE_OUTPUT_DIR:-}" ]]; then
    ARGS+=(--output-dir "$DE_PARSE_OUTPUT_DIR")
fi
if [[ -n "${DE_PARSE_LIMIT:-}" ]]; then
    ARGS+=(--limit "$DE_PARSE_LIMIT")
fi
if is_true "${DE_PARSE_OVERWRITE:-}"; then
    ARGS+=(--overwrite)
fi
if is_true "${DE_PARSE_INCLUDE_PAGE_TEXT:-}"; then
    ARGS+=(--include-page-text)
fi
if is_true "${DE_PARSE_RECURSIVE:-}"; then
    ARGS+=(--recursive)
fi

echo "Running: python3.12 parse_de_pdfs.py ${ARGS[*]}"
python3.12 parse_de_pdfs.py "${ARGS[@]}"
