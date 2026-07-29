#!/bin/bash

#SBATCH -p l40-gpu
#SBATCH --qos=gpu_access
#SBATCH -N 1
#SBATCH -n 1
#SBATCH --gres=gpu:1
#SBATCH --mem=64g
#SBATCH -t 0-12:00:00
#SBATCH --mail-type=all
#SBATCH --job-name=md_glm_ocr

set -euo pipefail

# This wrapper assumes it is submitted from local_LLMs/maryland:
#   sbatch < run_glm_ocr.sh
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

is_true() {
    case "${1:-}" in
        1|true|TRUE|yes|YES|y|Y) return 0 ;;
        *) return 1 ;;
    esac
}

if is_true "${MD_OCR_INSTALL_GLMOCR:-}"; then
    echo "Installing GLM-OCR SDK into the active Python environment..."
    python3.12 -m pip install --no-user "glmocr[selfhosted]"
fi

if ! command -v glmocr >/dev/null 2>&1; then
    echo "glmocr executable not found in the active Slurm environment."
    echo "Submit a one-time install job from local_LLMs/maryland with:"
    echo "  sbatch --export=ALL,MD_OCR_INSTALL_GLMOCR=1,MD_OCR_LIMIT=1 < run_glm_ocr.sh"
    exit 1
fi

echo "glmocr path: $(command -v glmocr)"

export HF_HOME
export HF_TOKEN="${HUGGING_FACE_HUB_TOKEN:-}"

MD_OCR_INPUT_CSV="${MD_OCR_INPUT_CSV:-/users/e/v/evsu1/data/interim/maryland_native_pdf_parse/manifest.csv}"
GLM_OCR_OUTPUT_DIR="${MD_OCR_OUTPUT_DIR:-${GLM_OCR_OUTPUT_DIR:-/users/e/v/evsu1/data/interim/maryland_glm_ocr}}"
GLM_OCR_PORT="${GLM_OCR_PORT:-8080}"
START_GLM_OCR_SERVER="${START_GLM_OCR_SERVER:-1}"
GLM_OCR_CONFIG="${GLM_OCR_CONFIG:-${GLM_OCR_OUTPUT_DIR}/config.yaml}"
GLM_OCR_LAYOUT_MODEL_DIR="${GLM_OCR_LAYOUT_MODEL_DIR:-PaddlePaddle/PP-DocLayoutV3_safetensors}"

mkdir -p "${GLM_OCR_OUTPUT_DIR}/logs"

cat > "$GLM_OCR_CONFIG" <<EOF
pipeline:
  maas:
    enabled: false
  layout:
    model_dir: ${GLM_OCR_LAYOUT_MODEL_DIR}
  ocr_api:
    api_host: localhost
    api_port: ${GLM_OCR_PORT}
EOF

echo "GLM_OCR_LAYOUT_MODEL_DIR=${GLM_OCR_LAYOUT_MODEL_DIR}"

SERVER_PID=""
cleanup() {
    if [[ -n "$SERVER_PID" ]]; then
        kill "$SERVER_PID" 2>/dev/null || true
    fi
}
trap cleanup EXIT

if [[ "$START_GLM_OCR_SERVER" == "1" ]]; then
    echo "Starting local GLM-OCR vLLM server on port ${GLM_OCR_PORT}"
    vllm serve "zai-org/GLM-OCR" \
        --allowed-local-media-path / \
        --port "$GLM_OCR_PORT" \
        --served-model-name "glm-ocr" \
        > "${GLM_OCR_OUTPUT_DIR}/logs/glm_ocr_vllm_server.log" 2>&1 &
    SERVER_PID=$!

    python3.12 - <<PY
import socket
import sys
import time

host = "127.0.0.1"
port = int("${GLM_OCR_PORT}")
deadline = time.time() + 900
while time.time() < deadline:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        if sock.connect_ex((host, port)) == 0:
            print(f"GLM-OCR server is listening on {host}:{port}")
            sys.exit(0)
    time.sleep(5)
print(f"Timed out waiting for GLM-OCR server on {host}:{port}", file=sys.stderr)
sys.exit(1)
PY
fi

ARGS=(
    --config "$GLM_OCR_CONFIG"
    --input-csv "$MD_OCR_INPUT_CSV"
    --output-dir "$GLM_OCR_OUTPUT_DIR"
)

if [[ -n "${MD_OCR_LIMIT:-}" ]]; then
    ARGS+=(--limit "$MD_OCR_LIMIT")
fi
if [[ -n "${MD_OCR_TIMEOUT_SECONDS:-}" ]]; then
    ARGS+=(--timeout-seconds "$MD_OCR_TIMEOUT_SECONDS")
fi
if is_true "${MD_OCR_OVERWRITE:-}"; then
    ARGS+=(--overwrite)
fi

echo "Running: python3.12 run_glm_ocr.py ${ARGS[*]}"
python3.12 run_glm_ocr.py "${ARGS[@]}"
