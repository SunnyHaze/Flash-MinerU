#!/usr/bin/env bash
# Parse all PDFs under test/mypdf with Flash-MinerU v1.0.x (DAG pipeline + inflight).
#
# Usage (from repo root or test/):
#   ./test/run_mypdf.sh
#
# Override defaults:
#   MINERU_MODEL=/path/to/model MINERU_SAVE_DIR=outputs_custom ./test/run_mypdf.sh
#
# Monitor GPUs on this machine (MetaX C500 x4):
#   mx-smi

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

MODEL="${MINERU_MODEL:-/mnt/DataFlow/models/MinerU2.5-2509-1.2B/MinerU2.5-2509-1.2B}"
SAVE_DIR="${MINERU_SAVE_DIR:-outputs_mineru_mypdf_dag}"
PDF_DIR="${MINERU_PDF_DIR:-${ROOT}/test/mypdf}"
TIMELINE_PATH="${MINERU_TIMELINE:-${ROOT}/test/mypdf_timeline.json}"
RUNTIME_LOG="${MINERU_RUNTIME_LOG:-${ROOT}/test/mypdf_runtime.json}"

BATCH_SIZE="${MINERU_BATCH_SIZE:-4}"
REPLICAS="${MINERU_REPLICAS:-4}"
INFLIGHT="${MINERU_INFLIGHT:-4}"
GPUS_PER_REPLICA="${MINERU_GPUS_PER_REPLICA:-1}"
GPU_UTIL_CAP="${MINERU_GPU_UTIL_CAP:-0.9}"

if [[ ! -e "${MODEL}" ]]; then
  echo "Model not found: ${MODEL}" >&2
  exit 1
fi

shopt -s nullglob
PDFS=( "${PDF_DIR}"/*.pdf )
shopt -u nullglob

if [[ ${#PDFS[@]} -eq 0 ]]; then
  echo "No PDFs under ${PDF_DIR}" >&2
  exit 1
fi

echo "=== Flash-MinerU v1.0.x: parse mypdf (DAG + inflight) ==="
echo "Repo:              ${ROOT}"
echo "Model:             ${MODEL}"
echo "PDF dir:           ${PDF_DIR}"
echo "PDF count:         ${#PDFS[@]}"
echo "Save dir:          ${SAVE_DIR}"
echo "batch_size:        ${BATCH_SIZE}"
echo "replicas:          ${REPLICAS}"
echo "inflight:          ${INFLIGHT}"
echo "num_gpus/replica:  ${GPUS_PER_REPLICA}"
echo "gpu_util_cap:      ${GPU_UTIL_CAP}"
echo "timeline:          ${TIMELINE_PATH}"
echo "runtime log:       ${RUNTIME_LOG}"
echo
echo "=== GPU status (mx-smi) ==="
if command -v mx-smi >/dev/null 2>&1; then
  mx-smi
else
  echo "mx-smi not found in PATH" >&2
fi
echo

export MINERU_MODEL="${MODEL}"
export MINERU_SAVE_DIR="${SAVE_DIR}"
export MINERU_BATCH_SIZE="${BATCH_SIZE}"
export MINERU_REPLICAS="${REPLICAS}"
export MINERU_INFLIGHT="${INFLIGHT}"
export MINERU_GPUS_PER_REPLICA="${GPUS_PER_REPLICA}"
export MINERU_GPU_UTIL_CAP="${GPU_UTIL_CAP}"
export MINERU_PDF_DIR="${PDF_DIR}"
export MINERU_TIMELINE="${TIMELINE_PATH}"
export MINERU_RUNTIME_LOG="${RUNTIME_LOG}"

exec python -u - <<'PY'
import glob
import json
import os
import time
from datetime import datetime, timezone

import ray
from flash_mineru import MineruEngine, __version__

pdf_dir = os.environ["MINERU_PDF_DIR"]
save_dir = os.environ["MINERU_SAVE_DIR"]
timeline_path = os.environ["MINERU_TIMELINE"]
runtime_log = os.environ["MINERU_RUNTIME_LOG"]
pdfs = sorted(glob.glob(os.path.join(pdf_dir, "*.pdf")))
if not pdfs:
    raise SystemExit(f"No PDFs found under {pdf_dir}")

print(f"flash_mineru version: {__version__}")
print("PDFs to parse:")
for p in pdfs:
    print(f"  - {p}")
print()

ray.init(ignore_reinit_error=True)
start = time.perf_counter()
results = None
ray_timeline_written = None
error = None
try:
    engine = MineruEngine(
        model=os.environ["MINERU_MODEL"],
        save_dir=save_dir,
        batch_size=int(os.environ["MINERU_BATCH_SIZE"]),
        replicas=int(os.environ["MINERU_REPLICAS"]),
        num_gpus_per_replica=float(os.environ["MINERU_GPUS_PER_REPLICA"]),
        engine_gpu_util_rate_to_ray_cap=float(os.environ["MINERU_GPU_UTIL_CAP"]),
        inflight=int(os.environ["MINERU_INFLIGHT"]),
    )
    results = engine.run(pdfs)
except Exception as e:
    error = repr(e)
    raise
finally:
    if ray.is_initialized():
        try:
            ray.timeline(timeline_path)
            ray_timeline_written = os.path.abspath(timeline_path)
            print(f"Ray timeline saved: {ray_timeline_written}")
        except Exception as e:
            print(f"WARNING: ray.timeline failed: {e}")
        ray.shutdown()

elapsed = time.perf_counter() - start
save_abs = os.path.abspath(save_dir)
md_files = sorted(glob.glob(os.path.join(save_abs, "**", "vlm", "*.md"), recursive=True))

runtime_payload = {
    "tool": "flash_mineru_dag",
    "flash_mineru_version": __version__,
    "started_at": datetime.fromtimestamp(start, tz=timezone.utc).isoformat(),
    "wall_seconds": round(elapsed, 3),
    "num_pdfs": len(pdfs),
    "pdf_dir": pdf_dir,
    "model": os.environ["MINERU_MODEL"],
    "save_dir": save_abs,
    "batch_size": int(os.environ["MINERU_BATCH_SIZE"]),
    "replicas": int(os.environ["MINERU_REPLICAS"]),
    "inflight": int(os.environ["MINERU_INFLIGHT"]),
    "num_gpus_per_replica": float(os.environ["MINERU_GPUS_PER_REPLICA"]),
    "engine_gpu_util_rate_to_ray_cap": float(os.environ["MINERU_GPU_UTIL_CAP"]),
    "ray_timeline_path": ray_timeline_written,
    "markdown_files": len(md_files),
    "result_batches": len(results) if results is not None else 0,
    "exit_code": 0 if error is None else 1,
    "error": error,
}
os.makedirs(os.path.dirname(runtime_log) or ".", exist_ok=True)
with open(runtime_log, "w", encoding="utf-8") as f:
    json.dump(runtime_payload, f, ensure_ascii=False, indent=2)
print(f"Runtime log saved: {os.path.abspath(runtime_log)}")

print()
print("=== Done ===")
print(f"Total time: {elapsed:.1f}s")
print(f"Results under: {save_abs}")
print(f"Markdown files: {len(md_files)}")
for md in md_files:
    print(f"  - {md}")
print(results)
PY
