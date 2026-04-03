from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import List

import ray

try:
    from rayorch import Dispatch, OverlappedPipeline, RayModule
except ImportError:
    # Allow local sibling checkout usage without pip install.
    repo_root = Path(__file__).resolve().parents[2]
    rayorch_repo = repo_root / "RayOrch"
    if rayorch_repo.exists():
        sys.path.insert(0, str(rayorch_repo))
    from rayorch import Dispatch, OverlappedPipeline, RayModule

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
    """Reference synchronous pipeline using RayOrch RayModule."""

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


class MinerURayOrchOverlappedPipeline(OverlappedPipeline):
    """
    Asynchronous microbatch pipeline.

    One work item == one PDF batch (List[str]).
    Overlap happens across batches through Ray refs.
    """

    def __init__(
        self,
        *,
        model: str = "/home/dataset-local/models/MinerU2.5-2509-1.2B",
        replicas: int = 1,
        num_gpus_per_replica: float = 1.0,
        engine_gpu_util_rate_to_ray_cap: float = 0.9,
        save_dir: str = "outputs_mineru",
        max_inflight: int = 4,
        dev_mode: bool = True,
    ):
        super().__init__(max_inflight=max_inflight)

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

    def forward(self, work_item: List[str]):
        images = self.pdf2img(work_item)
        layout_items = self.layout(images)
        ocr_results = self.ocr(images, layout_items)
        return self.img2md(model_results=ocr_results, images=images)


class MinerURayOrchBenchmark:
    def __init__(
        self,
        *,
        model: str,
        save_dir: str,
        batch_size: int,
        replicas: int,
        num_gpus_per_replica: float,
        engine_gpu_util_rate_to_ray_cap: float,
        overlapped_inflight: int,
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
        self._overlapped_inflight = overlapped_inflight
        self.sync_pipeline: MinerURayOrchSyncPipeline | None = None
        self.overlapped_pipeline: MinerURayOrchOverlappedPipeline | None = None

    def _ensure_sync_pipeline(self) -> MinerURayOrchSyncPipeline:
        if self.sync_pipeline is None:
            self.sync_pipeline = MinerURayOrchSyncPipeline(**self._pipeline_kwargs)
        return self.sync_pipeline

    def _ensure_overlapped_pipeline(self) -> MinerURayOrchOverlappedPipeline:
        if self.overlapped_pipeline is None:
            self.overlapped_pipeline = MinerURayOrchOverlappedPipeline(
                **self._pipeline_kwargs,
                max_inflight=self._overlapped_inflight,
            )
        return self.overlapped_pipeline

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

    def run_overlapped(self, pdf_paths: List[str]) -> List[str]:
        inputs = self._validate_inputs(pdf_paths)
        batches = chunked(inputs, self.batch_size)
        overlapped_pipeline = self._ensure_overlapped_pipeline()
        per_batch_outputs = overlapped_pipeline(batches)
        return flatten(per_batch_outputs)

    def benchmark(self, pdf_paths: List[str], warmup: int = 1, rounds: int = 1):
        for _ in range(max(0, warmup)):
            self.run_sync(pdf_paths)
            self.run_overlapped(pdf_paths)

        sync_times: List[float] = []
        overlapped_times: List[float] = []
        for _ in range(max(1, rounds)):
            t0 = time.perf_counter()
            sync_result = self.run_sync(pdf_paths)
            sync_times.append(time.perf_counter() - t0)

            t1 = time.perf_counter()
            overlapped_result = self.run_overlapped(pdf_paths)
            overlapped_times.append(time.perf_counter() - t1)

            if len(sync_result) != len(overlapped_result):
                raise RuntimeError(
                    "Sync and overlapped output lengths differ: "
                    f"{len(sync_result)} vs {len(overlapped_result)}"
                )

        sync_avg = sum(sync_times) / len(sync_times)
        overlapped_avg = sum(overlapped_times) / len(overlapped_times)
        speedup = sync_avg / overlapped_avg if overlapped_avg > 0 else float("inf")
        return {
            "sync_times": sync_times,
            "overlapped_times": overlapped_times,
            "sync_avg_sec": sync_avg,
            "overlapped_avg_sec": overlapped_avg,
            "speedup_x": speedup,
        }


def ensure_ray_initialized() -> None:
    if not ray.is_initialized():
        ray.init()


def parse_args():
    parser = argparse.ArgumentParser(
        description="Benchmark MinerU sync vs RayOrch OverlappedPipeline."
    )
    parser.add_argument("--pdf", nargs="+", required=True, help="PDF paths to parse.")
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
    parser.add_argument("--inflight", type=int, default=4, help="Overlapped max inflight batches.")
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument(
        "--mode",
        choices=["sync", "overlapped", "bench"],
        default="bench",
        help="Run only one mode or benchmark both.",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    ensure_ray_initialized()

    bench = MinerURayOrchBenchmark(
        model=args.model,
        save_dir=args.save_dir,
        batch_size=args.batch_size,
        replicas=args.replicas,
        num_gpus_per_replica=args.num_gpus_per_replica,
        engine_gpu_util_rate_to_ray_cap=args.gpu_util_cap,
        overlapped_inflight=args.inflight,
        dev_mode=True,
    )

    if args.mode == "sync":
        t0 = time.perf_counter()
        out = bench.run_sync(args.pdf)
        dt = time.perf_counter() - t0
        print(f"sync done: {len(out)} files, {dt:.2f}s")
        return

    if args.mode == "overlapped":
        t0 = time.perf_counter()
        out = bench.run_overlapped(args.pdf)
        dt = time.perf_counter() - t0
        print(f"overlapped done: {len(out)} files, {dt:.2f}s")
        return

    metrics = bench.benchmark(args.pdf, warmup=args.warmup, rounds=args.rounds)
    print("benchmark metrics:", metrics)


if __name__ == "__main__":
    main()
    import ray
    ray.timeline("main_four_rayorch_overlapped.json")   
