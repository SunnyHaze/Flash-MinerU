from flash_mineru.ray_utils import (
    RayModule,
    Dispatch,
)

from flash_mineru.mineru_core.dispatch_mineru_class_four import (
    Convert2MDOp,
    Pdf2ImageOp,
    OCROP,
    LayoutDetectionOp
)

import os
from typing import Optional, List

def abspaths(paths: List[str]) -> List[str]:
    return [os.path.abspath(p) for p in paths]

class MinerUPipeline:
    def __init__(
        self,
        *,
        model: str = "/home/dataset-local/models/MinerU2.5-2509-1.2B",
        replicas: int = 1,
        num_gpus_per_replica: float = 1.0,
        engine_gpu_util_rate_to_ray_cap: float = 0.9,
        save_dir: str = "outputs_mineru",
    ):
        self.save_dir = save_dir

        self.pdf2img = RayModule(
            Pdf2ImageOp,
            replicas=1,
            num_gpus_per_replica=0.0,
            dev_mode=True
        ).pre_init()

        # 1) Layout
        self.layout = RayModule(
            LayoutDetectionOp,
            replicas=replicas,
            num_gpus_per_replica=num_gpus_per_replica,
            dispatch_mode=Dispatch.ALL_SLICED_TO_ALL,  # 按 PDF 切外层 list
            dev_mode=True
        ).pre_init(
            model=model,
            gpu_memory_utilization=engine_gpu_util_rate_to_ray_cap * num_gpus_per_replica,
        )

        # 2) OCR
        self.ocr = RayModule(
            OCROP,
            replicas=replicas,
            num_gpus_per_replica=num_gpus_per_replica,
            dispatch_mode=Dispatch.ALL_SLICED_TO_ALL,  # 按 PDF 切外层 list,
            dev_mode=True
        ).pre_init(
            model=model,
            gpu_memory_utilization=engine_gpu_util_rate_to_ray_cap * num_gpus_per_replica,
        )

        # 3) Markdown
        self.img2md = RayModule(
            Convert2MDOp,
            replicas=1,
            num_gpus_per_replica=0.0,
            dispatch_mode=Dispatch.ONE_TO_ALL,  # 这里其实不需要切片，单 worker 写文件最稳
            dev_mode=True
        ).pre_init(output_dir=self.save_dir, parse_method="vlm")

    def run(self, pdf_paths: list[str]):
        print("Running MinerU Pipeline on data:", pdf_paths)

        # images: List[pdf_pages], pdf_pages: List[page_dict]
        images = self.pdf2img(pdf_paths)

        # layout_items: List[blocks_list] aligned with images
        layout_items = self.layout(images)

        # ocr_results: List[pdf_blocks_dict] aligned with images
        ocr_results = self.ocr(images, layout_items)

        # markdown output paths
        ans = self.img2md(model_results=ocr_results, images=images)

        return ans

class MineruEngine():
    def __init__(
        self,
        *,
        model: str = "/home/dataset-local/models/MinerU2.5-2509-1.2B",
        save_dir: str = "outputs_mineru",
        batch_size: int = 4,
        replicas: int = 1,
        num_gpus_per_replica: float = 1,
        engine_gpu_util_rate_to_ray_cap: float = 0.9,
    ):
        import torch
        gpu_count = torch.cuda.device_count()
        
        assert (replicas is None or num_gpus_per_replica is not None), "Please specify num_gpus_per_replica when replicas is given."
        assert (replicas is None or num_gpus_per_replica * replicas <= gpu_count), f"Too many gpus requested: num_gpus_per_replica * replicas = {num_gpus_per_replica * replicas}, max allowed: {gpu_count}"
        
        self.pipeline = MinerUPipeline(
            model=model,
            save_dir=save_dir,
            replicas=replicas,
            num_gpus_per_replica=num_gpus_per_replica,
            engine_gpu_util_rate_to_ray_cap=engine_gpu_util_rate_to_ray_cap,
        )
        self.batch_size = batch_size

    def _check_path_exists(self, path_of_pdfs: list[str]):
        for path in path_of_pdfs:
            if not os.path.exists(path):
                raise FileNotFoundError(f"PDF file not found: {path}")
    
    def run(self, path_of_pdfs: list[str]):

        print("MineruEngine is running... for ", path_of_pdfs)
        # check file exists
        self._check_path_exists(path_of_pdfs)
        # Absolute paths, since Ray worker may have different cwd
        path_of_pdfs = abspaths(path_of_pdfs)

        steps = (len(path_of_pdfs) + self.batch_size - 1) // self.batch_size
        results = []
        for step in range(steps):
            batch_paths = path_of_pdfs[step * self.batch_size : (step + 1) * self.batch_size]

            result = self.pipeline.run(batch_paths)
            results.append(result)
            print(f"MineruEngine finished batch {step + 1}/{steps}")
        print("MineruEngine finished.")
        return results