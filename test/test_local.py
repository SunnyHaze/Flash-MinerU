from flash_mineru import MineruEngine
import os, time

start_time = time.perf_counter()
engine = MineruEngine(batch_size=1, replicas=1, num_gpus_per_replica=1, model="/mnt/DataFlow/xiaochen/models/MinerU2.5-2509-1.2B/opendatalab/MinerU2.5-2509-1.2B", engine_gpu_util_rate_to_ray_cap=0.8)
data = []

relative_dir = "test/sample_pdfs"

for file in os.listdir(relative_dir):
    data.append(os.path.abspath(os.path.join(relative_dir, file)))
    
result = engine.run(data)

print(result)

end_time = time.perf_counter()

print(f"Total time taken: {end_time - start_time} seconds")