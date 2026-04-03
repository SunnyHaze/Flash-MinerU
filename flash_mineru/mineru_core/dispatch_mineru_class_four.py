# Copyright (c) OpenDataLab
# This file is derived from the MinerU project:
# https://github.com/opendatalab/MinerU
#
# Modifications and adaptations have been made by the Flash-MinerU authors.
#
# This file is licensed under the GNU Affero General Public License v3.0 (AGPL-3.0).
# You may obtain a copy of the License at:
#     https://www.gnu.org/licenses/agpl-3.0.html
import json
import ray
import os, sys, io
from vllm import LLM
from mineru_vl_utils import MinerUClient
from PIL import Image
from pathlib import Path
from typing import List, Optional, Tuple
from loguru import logger
import pypdfium2 as pdfium
from flash_mineru.mineru_core.utils.pdf_image_tools import load_images_from_pdf
from flash_mineru.mineru_core.data.data_reader_writer import FileBasedDataWriter
from flash_mineru.mineru_core.engine.model_output_to_middle_json import result_to_middle_json
from flash_mineru.mineru_core.engine.vlm_middle_json_mkcontent import union_make as vlm_union_make
from flash_mineru.mineru_core.utils.enum_class import MakeMode

def get_end_page_id(end_page_id, pdf_page_num):
    end_page_id = end_page_id if end_page_id is not None and end_page_id >= 0 else pdf_page_num - 1
    if end_page_id > pdf_page_num - 1:
        logger.warning("end_page_id is out of range, use images length")
        end_page_id = pdf_page_num - 1
    return end_page_id

def convert_pdf_bytes_to_bytes_by_pypdfium2(pdf_bytes, start_page_id=0, end_page_id=None):
    pdf = pdfium.PdfDocument(pdf_bytes)
    output_pdf = pdfium.PdfDocument.new()
    try:
        end_page_id = get_end_page_id(end_page_id, len(pdf))
        # 逐页导入,失败则跳过
        output_index = 0
        for page_index in range(start_page_id, end_page_id + 1):
            try:
                output_pdf.import_pages(pdf, pages=[page_index])
                output_index += 1
            except Exception as page_error:
                output_pdf.del_page(output_index)
                logger.warning(f"Failed to import page {page_index}: {page_error}, skipping this page.")
                continue

        # 将新PDF保存到内存缓冲区
        output_buffer = io.BytesIO()
        output_pdf.save(output_buffer)

        # 获取字节数据
        output_bytes = output_buffer.getvalue()
    except Exception as e:
        logger.warning(f"Error in converting PDF bytes: {e}, Using original PDF bytes.")
        output_bytes = pdf_bytes
    pdf.close()
    output_pdf.close()
    
    return output_bytes, end_page_id

def prepare_env(output_dir, pdf_file_name, parse_method):
    local_md_dir = str(os.path.join(output_dir, pdf_file_name, parse_method))
    local_image_dir = os.path.join(str(local_md_dir), "images")
    os.makedirs(local_image_dir, exist_ok=True)
    os.makedirs(local_md_dir, exist_ok=True)
    return local_image_dir, local_md_dir

class Pdf2ImageOp:
    
    def __init__(self):
        pass
    
    def run(self, pdf_path_list: List[str], start_page_id: int = 0, end_page_id: int = None):
        images = []
        for path in pdf_path_list:
            if not isinstance(path, Path):
                path = Path(path)
            image = []
            with open(str(path), "rb") as input_file:
                file_bytes = input_file.read()
                pdf_bytes, end_page_id_this = convert_pdf_bytes_to_bytes_by_pypdfium2(file_bytes, start_page_id, end_page_id)
                images_list, pdf_doc = load_images_from_pdf(pdf_bytes, image_type='pil_img', start_page_id=start_page_id, end_page_id=end_page_id_this)
                counter = start_page_id
                for img in images_list:
                    if img is None:
                        continue
                    width, height = map(int, pdf_doc[counter].get_size())
                    img.update({'pdf_path': str(path), 'page_id': counter, 'page_width': width, 'page_height': height, 'pdf_len': end_page_id_this - start_page_id + 1})
                    image.append(img)
                    counter += 1
                images.append(image)

        # [[{'scale': 2.7777777777777777, 'img_pil': <PIL.Image.Image image mode=RGB size=1654x2339 at 0x7F407834EBA0>, 'pdf_path': '/mnt/DataFlow/xiaochen/workspace/Flash-MinerU/test/sample_pdfs/YuzheLiResume2.pdf', 'page_id': 0, 'page_width': 595, 'page_height': 841, 'pdf_len': 1}]]
        return images
# @ray.remote(num_gpus=1)
class LayoutDetectionOp:
    def __init__(
        self,
        model="/home/dataset-local/models/MinerU2.5-2509-1.2B",
        gpu_memory_utilization=0.8
    ):
        pass
        llm = LLM(
            model=model,
            gpu_memory_utilization=gpu_memory_utilization
        )
        self.client = MinerUClient(
            backend="vllm-engine",
            vllm_llm=llm
        )
    def run(self, image_dict_list: List[List[dict]]):
        output: List[List[List]] = []
        # print(image_dict_list)
        for pdf_pages in image_dict_list:
            # pdf_pages is List[page_dict]
            images_pil_list = [p["img_pil"] for p in pdf_pages]
            # safe: don't pass dicts into vllm; we only pass PIL images
            blocks_list = self.client.batch_layout_detect(images_pil_list, priority=None)
            # blocks_list: List[List[ContentBlock]] (one element per page)
            output.append(blocks_list)
        return output

# @ray.remote(num_gpus=1)
class OCROP:
    def __init__(
        self,
        model="/home/dataset-local/models/MinerU2.5-2509-1.2B",
        gpu_memory_utilization=0.8
    ):
        llm = LLM(
            model=model,
            gpu_memory_utilization=gpu_memory_utilization
        )
        self.client = MinerUClient(
            backend="vllm-engine",
            vllm_llm=llm
        )   
        self.helper = self.client.helper
    def run(self, image_dict_list: List[List[dict]], blocks_list_per_pdf: List[List[List]]):
        """
        image_dict_list: List[pdf_pages]; each pdf_pages = List[page_dict]
        blocks_list_per_pdf: List[blocks_list] aligned with image_dict_list;
            each blocks_list is List[page_blocks], where page_blocks is List[ContentBlock]
        Return:
          List[postprocessed_blocks_list] (one per pdf)
        """
        results_per_pdf = []

        # Iterate per-pdf to avoid mixing pages across PDFs
        for pdf_idx, pdf_pages in enumerate(image_dict_list):
            # get the blocks for this pdf
            blocks_list = blocks_list_per_pdf[pdf_idx]  # List[page_blocks]

            # prepare PIL image list for helper
            images_pil = [p["img_pil"] for p in pdf_pages]

            # helper.batch_prepare_for_extract expects (executor, images:list[PIL], blocks_list)
            prepared_inputs = self.helper.batch_prepare_for_extract(None, images_pil, blocks_list, None)

            all_images = []
            all_prompts = []
            all_params = []
            all_indices = []

            for img_idx, (block_images, prompts, params, indices) in enumerate(prepared_inputs):
                all_images.extend(block_images)
                all_prompts.extend(prompts)
                all_params.extend(params)
                all_indices.extend([(img_idx, idx) for idx in indices])

            # If there are no blocks to extract (empty), skip predict
            if not all_images:
                results_per_pdf.append(self.helper.batch_post_process(None, blocks_list))
                continue

            # Call the underlying client (MinerUClient wraps a 'client' that has batch_predict)
            # Use priority=None or construct flat_priority if needed.
            flat_outputs = self.client.client.batch_predict(all_images, all_prompts, all_params, priority=None)

            # scatter outputs back to blocks_list
            for (img_idx, bidx), text in zip(all_indices, flat_outputs):
                blocks_list[img_idx][bidx].content = text

            # postprocess
            blocks_list = self.helper.batch_post_process(None, blocks_list)
            # 转成纯 dict，避免 Ray pickle 自定义对象
            out_pdf = []
            for page_blocks in blocks_list:
                out_page = []
                for b in page_blocks:
                    out_page.append({
                        "type": b.type,
                        "bbox": b.bbox,
                        "angle": b.angle,
                        "content": b.content,
                    })
                out_pdf.append(out_page)

            results_per_pdf.append(out_pdf)
  

        return results_per_pdf




class Convert2MDOp:
    def __init__(self, output_dir="./outputs_mineru", parse_method="vlm"):
        self.output_dir = output_dir
        self.parse_method = parse_method

    def run(self, model_results, images):
        from mineru_vl_utils.structs import ContentBlock

        output = []
        print(f"model_results length: {len(model_results)}, images length: {len(images)}")

        for idx in range(len(model_results)):
            model_result_dict = model_results[idx]  # per-pdf: [page][block_dict]
            image_pages = images[idx]               # per-pdf: [page_dict]

            pdf_file_name = Path(image_pages[0]["pdf_path"]).stem
            local_image_dir, local_md_dir = prepare_env(self.output_dir, pdf_file_name, self.parse_method)
            img_writer, md_writer = FileBasedDataWriter(local_image_dir), FileBasedDataWriter(local_md_dir)

            # dict -> ContentBlock
            model_result_blocks = []
            for page in model_result_dict:
                page_blocks = []
                for b in page:
                    cb = ContentBlock(b["type"], b["bbox"], angle=b.get("angle"))
                    cb.content = b.get("content")
                    page_blocks.append(cb)
                model_result_blocks.append(page_blocks)

            middle_json = result_to_middle_json(model_result_blocks, image_pages, img_writer)

            md_content_str = vlm_union_make(middle_json["pdf_info"], MakeMode.MM_MD, "images")
            md_writer.write_string(f"{pdf_file_name}.md", md_content_str)

            content_list = vlm_union_make(middle_json["pdf_info"], MakeMode.CONTENT_LIST, "images")
            md_writer.write_string(
                f"{pdf_file_name}_content_list.json",
                json.dumps(content_list, ensure_ascii=False, indent=4),
            )

            with open(os.path.join(local_md_dir, "layout.json"), "w") as f:
                json.dump(middle_json, f, indent=4)

            output.append(f"{pdf_file_name}.md")

        return output

# class ProcessImagesOp:
    
#     def __init__(
#         self, 
#         model="/home/dataset-local/models/MinerU2.5-2509-1.2B",
#         gpu_memory_utilization=0.2
#     ):
#         llm = LLM(
#             model=model,
#             gpu_memory_utilization=gpu_memory_utilization,

#         )

#         self.llm = llm
#         self.client = MinerUClient(
#             backend="vllm-engine",
#             vllm_llm=llm
#         )
        
#     def run(self, images):
#         output = []
#         for idx, images_list in enumerate(images):
#             images_list = images_list[0]
#             images_pil_list = [img_dict['img_pil'] for img_dict in images_list]
#             contents = self.client.batch_two_step_extract(images=images_pil_list)
#             results = []
#             for page_info in contents:
#                 results.append(page_info)
#             output.append([results])
        
#         return output
    
#     def close(self):
#         del self.llm
if __name__ == "__main__":
    ray.init()  # 关键：要 init

    pdf2image = Pdf2ImageOp()

    img2layout = LayoutDetectionOp.remote(
        model="/mnt/DataFlow/xiaochen/models/MinerU2.5-2509-1.2B/opendatalab/MinerU2.5-2509-1.2B",
        gpu_memory_utilization=0.8
    )

    layout2ocr = OCROP.remote(
        model="/mnt/DataFlow/xiaochen/models/MinerU2.5-2509-1.2B/opendatalab/MinerU2.5-2509-1.2B",
        gpu_memory_utilization=0.8
    )
    my_inputs = []
    relative_dir = "test/sample_pdfs"

    for file in os.listdir(relative_dir):
        my_inputs.append(os.path.abspath(os.path.join(relative_dir, file)))
    # myinputs = [
    #     "/mnt/DataFlow/xiaochen/workspace/Flash-MinerU/test/sample_pdfs/YuzheLiResume2.pdf",
    #     "/mnt/DataFlow/xiaochen/workspace/Flash-MinerU/test/sample_pdfs/Supplementary_1640.pdf"
    # ]

    image_items = pdf2image.run(my_inputs)

    # 关键：actor.method.remote(...)
    layout_ref = img2layout.run.remote(image_items)
    layout_items = ray.get(layout_ref)

    ocr_ref = layout2ocr.run.remote(image_items, layout_items)
    ocr_results = ray.get(ocr_ref)

    # Convert2MDOp 你现在写的是“吃旧结构(images[idx][0])”，而你 Pdf2ImageOp 现在返回的是 images.append(image)
    # 所以 Convert2MDOp 也要对应改一下：把 images[idx][0] 改成 images[idx]
    ocr2mkdown = Convert2MDOp()
    markdown_results = ocr2mkdown.run(ocr_results, image_items)

    print(markdown_results)

