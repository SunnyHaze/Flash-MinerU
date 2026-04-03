"""
MinerU four-stage pipeline using current RayOrch ``Pipeline`` + ``Executor`` split.

This is the **new** entrypoint: graph definition lives in a ``DagNewPipeline`` subclass
(``super().__init__()`` only), while batch overlap is selected via ``DagExecutor`` at
run time. It does **not** replace ``main_four_rayorch_dag_new.py`` (legacy API).

Drop-in style (same flags as ``main_four_rayorch_dag_new.py``; ``dag-new`` here runs
``DagExecutor`` overlap)::

    python -m flash_mineru.main_four_rayorch_pipeline_executor \\
      --pdf /path/to/sample_pdfs/*.pdf \\
      --model /mnt/DataFlow/models/MinerU2.5-2509-1.2B/MinerU2.5-2509-1.2B \\
      --mode dag-new \\
      --batch-size 4 \\
      --replicas 4 \\
      --num-gpus-per-replica 1 \\
      --inflight 4 \\
      --gpu-util-cap 0.9

From the Flash-MinerU repo you can use ``test/run_rayorch_pipeline_executor.sh`` (same
defaults as above; set ``MINERU_MODEL`` etc. to override).
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import List

import ray

try:
    from rayorch import DagExecutor, DagNewPipeline, Dispatch, RayModule
except ImportError:
    repo_root = Path(__file__).resolve().parents[2]
    rayorch_repo = repo_root / "RayOrch"
    if rayorch_repo.exists():
        sys.path.insert(0, str(rayorch_repo))
    from rayorch import DagExecutor, DagNewPipeline, Dispatch, RayModule

from flash_mineru.mineru_core.dispatch_mineru_class_four import (
    Convert2MDOp,
    LayoutDetectionOp,
    OCROP,
    Pdf2ImageOp,
)


def abspaths(paths: List[str]) -> List[str]:
    return [os.path.abspath(p) for p in paths]


def chunked(items: List[str], batch_size: int) -> List[List[str]]:
    return [items[i : i + batch_size] for i in range(0, len(items), batch_size)]


def flatten(nested: List[List[str]]) -> List[str]:
    out: List[str] = []
    for x in nested:
        out.extend(x)
    return out


class MinerURayOrchSyncPipeline:
    """Reference synchronous pipeline using RayOrch ``RayModule`` (no DAG compile)."""

    def __init__(
        self,
        *,
        model: str = "/home/dataset-local/models/MinerU2.5-2509-1.2B",
        replicas: int = 1,
        num_gpus_per_replica: float = 1.0,
        engine_gpu_util_rate_to_ray_cap: float = 0.9,
        save_dir: str = "outputs_mineru",
        dev_mode: bool = True,
    ):
        self.pdf2img = RayModule(
            Pdf2ImageOp,
            replicas=1,
            num_gpus_per_replica=0.0,
            dev_mode=dev_mode,
        ).pre_init()

        self.layout = RayModule(
            LayoutDetectionOp,
            replicas=replicas,
            num_gpus_per_replica=num_gpus_per_replica,
            dispatch_mode=Dispatch.SHARD_CONTIGUOUS,
            max_inflight=max(1, replicas),
            dev_mode=dev_mode,
        ).pre_init(
            model=model,
            gpu_memory_utilization=engine_gpu_util_rate_to_ray_cap * num_gpus_per_replica,
        )

        self.ocr = RayModule(
            OCROP,
            replicas=replicas,
            num_gpus_per_replica=num_gpus_per_replica,
            dispatch_mode=Dispatch.SHARD_CONTIGUOUS,
            max_inflight=max(1, replicas),
            dev_mode=dev_mode,
        ).pre_init(
            model=model,
            gpu_memory_utilization=engine_gpu_util_rate_to_ray_cap * num_gpus_per_replica,
        )

        self.img2md = RayModule(
            Convert2MDOp,
            replicas=1,
            num_gpus_per_replica=0.0,
            dispatch_mode=Dispatch.BROADCAST,
            dev_mode=dev_mode,
        ).pre_init(output_dir=save_dir, parse_method="vlm")

    def run_batch(self, pdf_paths: List[str]) -> List[str]:
        images = self.pdf2img(pdf_paths)
        layout_items = self.layout(images)
        ocr_results = self.ocr(images, layout_items)
        return self.img2md(model_results=ocr_results, images=images)


class MinerURayOrchExecutorPipeline(DagNewPipeline):
    """
    Declarative DAG (same wiring as ``MinerURayOrchDagNewPipeline`` in
    ``main_four_rayorch_dag_new.py``), compatible with ``SequentialExecutor`` and
    ``DagExecutor``.
    """

    def __init__(
        self,
        *,
        model: str = "/home/dataset-local/models/MinerU2.5-2509-1.2B",
        replicas: int = 1,
        num_gpus_per_replica: float = 1.0,
        engine_gpu_util_rate_to_ray_cap: float = 0.9,
        save_dir: str = "outputs_mineru",
        dev_mode: bool = True,
    ):
        self.pdf2img = RayModule(
            Pdf2ImageOp,
            replicas=1,
            num_gpus_per_replica=0.0,
            dev_mode=dev_mode,
        ).pre_init()

        self.layout = RayModule(
            LayoutDetectionOp,
            replicas=replicas,
            num_gpus_per_replica=num_gpus_per_replica,
            dispatch_mode=Dispatch.SHARD_CONTIGUOUS,
            max_inflight=max(1, replicas),
            dev_mode=dev_mode,
        ).pre_init(
            model=model,
            gpu_memory_utilization=engine_gpu_util_rate_to_ray_cap * num_gpus_per_replica,
        )

        self.ocr = RayModule(
            OCROP,
            replicas=replicas,
            num_gpus_per_replica=num_gpus_per_replica,
            dispatch_mode=Dispatch.SHARD_CONTIGUOUS,
            max_inflight=max(1, replicas),
            dev_mode=dev_mode,
        ).pre_init(
            model=model,
            gpu_memory_utilization=engine_gpu_util_rate_to_ray_cap * num_gpus_per_replica,
        )

        self.img2md = RayModule(
            Convert2MDOp,
            replicas=1,
            num_gpus_per_replica=0.0,
            dispatch_mode=Dispatch.BROADCAST,
            dev_mode=dev_mode,
        ).pre_init(output_dir=save_dir, parse_method="vlm")

        super().__init__()

    def forward(self, x):
        images = self.pdf2img(x)
        layout_items = self.layout(images)
        ocr_results = self.ocr(images, layout_items)
        return self.img2md(model_results=ocr_results, images=images)


class MinerURayOrchExecutorBenchmark:
    """Compares sync RayModule loop vs compiled DAG (serial vs ``DagExecutor`` overlap)."""

    def __init__(
        self,
        *,
        model: str,
        save_dir: str,
        batch_size: int,
        replicas: int,
        num_gpus_per_replica: float,
        engine_gpu_util_rate_to_ray_cap: float,
        dag_inflight: int,
        dev_mode: bool = True,
    ):
        self.batch_size = batch_size
        self._pipeline_kwargs = {
            "model": model,
            "save_dir": save_dir,
            "replicas": replicas,
            "num_gpus_per_replica": num_gpus_per_replica,
            "engine_gpu_util_rate_to_ray_cap": engine_gpu_util_rate_to_ray_cap,
            "dev_mode": dev_mode,
        }
        self._dag_inflight = max(1, dag_inflight)
        self.sync_pipeline: MinerURayOrchSyncPipeline | None = None
        self.executor_pipeline: MinerURayOrchExecutorPipeline | None = None

    def _ensure_sync_pipeline(self) -> MinerURayOrchSyncPipeline:
        if self.sync_pipeline is None:
            self.sync_pipeline = MinerURayOrchSyncPipeline(**self._pipeline_kwargs)
        return self.sync_pipeline

    def _ensure_executor_pipeline(self) -> MinerURayOrchExecutorPipeline:
        if self.executor_pipeline is None:
            self.executor_pipeline = MinerURayOrchExecutorPipeline(**self._pipeline_kwargs)
        return self.executor_pipeline

    def _validate_inputs(self, pdf_paths: List[str]) -> List[str]:
        abs_paths = abspaths(pdf_paths)
        missing = [p for p in abs_paths if not os.path.exists(p)]
        if missing:
            raise FileNotFoundError(f"Missing PDF files: {missing}")
        return abs_paths

    def run_sync(self, pdf_paths: List[str]) -> List[str]:
        inputs = self._validate_inputs(pdf_paths)
        batches = chunked(inputs, self.batch_size)
        outputs: List[str] = []
        sync_pipeline = self._ensure_sync_pipeline()
        for batch in batches:
            outputs.extend(sync_pipeline.run_batch(batch))
        return outputs

    def run_dag_serial(self, pdf_paths: List[str]) -> List[str]:
        """Compiled DAG, default ``SequentialExecutor`` (no cross-batch overlap)."""
        inputs = self._validate_inputs(pdf_paths)
        batches = chunked(inputs, self.batch_size)
        pipe = self._ensure_executor_pipeline()
        return flatten(pipe(batches))

    def run_dag_overlap(self, pdf_paths: List[str]) -> List[str]:
        """Compiled DAG with ``DagExecutor`` (``max_batches_inflight`` overlap)."""
        inputs = self._validate_inputs(pdf_paths)
        batches = chunked(inputs, self.batch_size)
        pipe = self._ensure_executor_pipeline()
        executor = DagExecutor(max_batches_inflight=self._dag_inflight)
        return flatten(executor.run(pipe, batches))

    def benchmark(self, pdf_paths: List[str], warmup: int = 1, rounds: int = 1):
        for _ in range(max(0, warmup)):
            self.run_sync(pdf_paths)
            self.run_dag_overlap(pdf_paths)

        sync_times: List[float] = []
        dag_times: List[float] = []
        for _ in range(max(1, rounds)):
            t0 = time.perf_counter()
            sync_result = self.run_sync(pdf_paths)
            sync_times.append(time.perf_counter() - t0)

            t1 = time.perf_counter()
            dag_result = self.run_dag_overlap(pdf_paths)
            dag_times.append(time.perf_counter() - t1)

            if len(sync_result) != len(dag_result):
                raise RuntimeError(
                    "Sync and dag-overlap output lengths differ: "
                    f"{len(sync_result)} vs {len(dag_result)}"
                )

        sync_avg = sum(sync_times) / len(sync_times)
        dag_avg = sum(dag_times) / len(dag_times)
        speedup = sync_avg / dag_avg if dag_avg > 0 else float("inf")
        return {
            "sync_times": sync_times,
            "dag_overlap_times": dag_times,
            "sync_avg_sec": sync_avg,
            "dag_overlap_avg_sec": dag_avg,
            "speedup_x": speedup,
        }


def ensure_ray_initialized() -> None:
    if not ray.is_initialized():
        ray.init()


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            "MinerU via RayOrch Pipeline + DagExecutor (same CLI shape as "
            "main_four_rayorch_dag_new.py)."
        )
    )
    parser.add_argument(
        "--pdf",
        nargs="+",
        required=True,
        help="PDF paths (shell expands globs before Python sees them).",
    )
    parser.add_argument(
        "--model",
        type=str,
        default="/mnt/DataFlow/models/MinerU2.5-2509-1.2B/MinerU2.5-2509-1.2B",
        help="MinerU model path.",
    )
    parser.add_argument("--save-dir", type=str, default="outputs_mineru")
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--replicas", type=int, default=1)
    parser.add_argument("--num-gpus-per-replica", type=float, default=1.0)
    parser.add_argument("--gpu-util-cap", type=float, default=0.9)
    parser.add_argument(
        "--inflight",
        type=int,
        default=4,
        help="DagExecutor max_batches_inflight (batch-level overlap).",
    )
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument(
        "--mode",
        choices=["sync", "dag-new", "dag-serial", "dag-overlap", "bench"],
        default="bench",
        help=(
            "sync: RayModule loop per batch; dag-new: compiled DAG + DagExecutor overlap "
            "(same name as legacy entrypoint); dag-serial: compiled DAG, serial executor; "
            "dag-overlap: same as dag-new; bench: sync vs dag-new timing."
        ),
    )
    return parser.parse_args()


def main():
    args = parse_args()
    ensure_ray_initialized()

    bench = MinerURayOrchExecutorBenchmark(
        model=args.model,
        save_dir=args.save_dir,
        batch_size=args.batch_size,
        replicas=args.replicas,
        num_gpus_per_replica=args.num_gpus_per_replica,
        engine_gpu_util_rate_to_ray_cap=args.gpu_util_cap,
        dag_inflight=args.inflight,
        dev_mode=True,
    )

    if args.mode == "sync":
        t0 = time.perf_counter()
        out = bench.run_sync(args.pdf)
        dt = time.perf_counter() - t0
        print(f"sync done: {len(out)} files, {dt:.2f}s")
        return

    if args.mode == "dag-serial":
        t0 = time.perf_counter()
        out = bench.run_dag_serial(args.pdf)
        dt = time.perf_counter() - t0
        print(f"dag-serial done: {len(out)} files, {dt:.2f}s")
        return

    if args.mode in ("dag-new", "dag-overlap"):
        t0 = time.perf_counter()
        out = bench.run_dag_overlap(args.pdf)
        dt = time.perf_counter() - t0
        # Match legacy script message when using --mode dag-new
        label = "dag-new" if args.mode == "dag-new" else "dag-overlap"
        print(f"{label} done: {len(out)} files, {dt:.2f}s")
        return

    metrics = bench.benchmark(args.pdf, warmup=args.warmup, rounds=args.rounds)
    print("benchmark metrics:", metrics)


if __name__ == "__main__":
    main()
    ray.timeline("main_four_rayorch_pipeline_executor.json")
