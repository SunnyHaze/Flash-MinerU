from flash_mineru.main_four import MineruEngine
import os, time
import ray
ray.init()
start_time = time.perf_counter()
engine = MineruEngine(
    batch_size=4, 
    replicas=4, 
    num_gpus_per_replica=1, 
    # model="/mnt/DataFlow/xiaochen/models/MinerU2.5-2509-1.2B/opendatalab/MinerU2.5-2509-1.2B", 
    model="/mnt/DataFlow/models/opendatalab/MinerU2.5-2509-1.2B",
    engine_gpu_util_rate_to_ray_cap=0.8
)
data = []

relative_dir = "test/sample_pdfs"

for file in os.listdir(relative_dir):
    data.append(os.path.abspath(os.path.join(relative_dir, file)))
    
result = engine.run(data)

print(result)

end_time = time.perf_counter()

print(f"Total time taken: {end_time - start_time} seconds")

ray.timeline(filename="timeline_longer4*4.json")



# ray._private