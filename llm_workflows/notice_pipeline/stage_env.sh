if [[ ! -f llm_workflows/config.sh ]]; then
    echo "Create llm_workflows/config.sh from config.sh.example in the repository checkout." >&2
    exit 1
fi

source llm_workflows/config.sh
if [[ -z "${LLM_CONDA_ENV_PATH:-}" || ! -d "$LLM_CONDA_ENV_PATH" ]]; then
    echo "Set LLM_CONDA_ENV_PATH to the installed Longleaf environment in config.sh." >&2
    exit 1
fi
module purge
module load anaconda
conda activate "$LLM_CONDA_ENV_PATH"
export HF_HOME
export HF_TOKEN="${HUGGING_FACE_HUB_TOKEN:-${HF_TOKEN:-}}"
