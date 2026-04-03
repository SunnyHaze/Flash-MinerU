from functools import wraps
from contextlib import contextmanager, nullcontext
from typing import Optional, Literal
import torch

DevMode = Optional[Literal["ray_timeline", "nvtx"]]

# ================================
# Global switch
# ================================

g_trace_enabled = True

def is_trace_enabled():
    return g_trace_enabled


# ================================
# NVTX
# ================================

@contextmanager
def nvtx_range(msg: str):
    if not is_trace_enabled():
        yield
        return
    torch.cuda.nvtx.range_push(msg)
    try:
        yield
    finally:
        torch.cuda.nvtx.range_pop()


def nvtx(msg: str):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            with nvtx_range(msg):
                return func(*args, **kwargs)
        return wrapper
    return decorator


# ================================
# Ray timeline support
# ================================

def _safe_ascii_event_type(s: str) -> str:
    try:
        s.encode("ascii")
        return s
    except UnicodeEncodeError:
        return "raymodule.event"


@contextmanager
def ray_timeline_range(
    event_type: str,
    name: str,
    tag: str,
    replica: int,
    op: str,
    phase: str,
):
    if not is_trace_enabled():
        yield
        return

    import ray._private.profiling as profiling

    event_type = _safe_ascii_event_type(event_type)

    extra_data = {
        "name": str(name),
        "tag": str(tag),
        "replica": str(replica),
        "op": str(op),
        "phase": str(phase),
    }

    with profiling.profile(event_type, extra_data=extra_data):
        yield


# ================================
# Unified profile_cm
# ================================

@contextmanager
def profile_cm( # context manager for profiling, supports multiple dev modes
    *,
    dev_mode: DevMode,
    phase: str,
    op_name: str,
    replica: int,
    tag: str,
):
    if dev_mode is None:
        yield
        return

    # 统一后处理逻辑（你所有“标签替换”都在这里完成）
    label = f"op[{op_name}].{phase} | replica={replica} | tag={tag}"

    if dev_mode == "nvtx":
        with nvtx_range(label):
            yield
        return

    if dev_mode == "ray_timeline":
        with ray_timeline_range(
            event_type=f"raymodule.{phase}",   # 必须 ASCII
            name=label,
            tag=tag,
            replica=replica,
            op=op_name,
            phase=phase,
        ):
            yield
        return

    # fallback
    yield