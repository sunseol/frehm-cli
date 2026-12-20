"""macOS real Metal GPU compute shader compositor loader & telemetry interface.

Zero external Python dependencies. Compiles `frehm_metal.m` against Apple's system
`Metal.framework` and `Foundation.framework` using `clang`, compiles `frehm_metal.metal`
at runtime on the actual `MTLDevice`, and exposes batched multi-layer GPU compositing
plus authentic hardware execution telemetry (device name, dispatch counts, GPU kernel ms).

Never counts CPU fallback as GPU execution: when caller requests `backend='gpu'` and
Metal is unavailable, `require_metal_gpu()` raises `FREHM_E_GPU_UNAVAILABLE`.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import platform
import shutil
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from frehm.errors import FrehmError


class _FrehmMetalLayerDesc(ctypes.Structure):
    _fields_ = [
        ("src_ptr", ctypes.POINTER(ctypes.c_uint8)),
        ("src_w", ctypes.c_int32),
        ("src_h", ctypes.c_int32),
        ("src_channels", ctypes.c_int32),
        ("rot_deg", ctypes.c_int32),
        ("crop_x", ctypes.c_int32),
        ("crop_y", ctypes.c_int32),
        ("crop_w", ctypes.c_int32),
        ("crop_h", ctypes.c_int32),
        ("dst_x", ctypes.c_int32),
        ("dst_y", ctypes.c_int32),
        ("dst_w", ctypes.c_int32),
        ("dst_h", ctypes.c_int32),
        ("opacity_u8", ctypes.c_int32),
    ]


class _FrehmMetalStats(ctypes.Structure):
    _fields_ = [
        ("available", ctypes.c_int32),
        ("has_unified_memory", ctypes.c_int32),
        ("registry_id", ctypes.c_uint64),
        ("recommended_max_working_set_bytes", ctypes.c_uint64),
        ("total_dispatches", ctypes.c_uint64),
        ("total_frames", ctypes.c_uint64),
        ("total_layers", ctypes.c_uint64),
        ("total_gpu_kernel_ms", ctypes.c_double),
        ("last_gpu_kernel_ms", ctypes.c_double),
        ("device_name", ctypes.c_char * 128),
        ("last_error", ctypes.c_char * 256),
    ]


@dataclass(frozen=True)
class MetalLayerOp:
    """Single GPU layer descriptor (RGB24 or RGBA8 uint8 array + fused transform + placement)."""

    image: np.ndarray
    dst_x: int
    dst_y: int
    dst_w: int
    dst_h: int
    rotation_deg: int = 0
    crop: tuple[int, int, int, int] | None = None
    opacity: float = 1.0


_LOCK = threading.Lock()
_LIB: ctypes.CDLL | None = None
_TRIED: bool = False
_LIB_PATH: Path | None = None
_INIT_ERROR: str = ""


def _compile_metal_bridge(src_m: Path, dst_dylib: Path) -> tuple[bool, str]:
    clang = shutil.which("clang") or shutil.which("cc")
    if not clang:
        return False, "clang compiler not found on PATH"
    dst_dylib.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_dylib.parent / f".{dst_dylib.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    cmd = [
        clang,
        "-O3",
        "-fobjc-arc",
        "-dynamiclib",
        "-x",
        "objective-c",
        str(src_m),
        "-framework",
        "Metal",
        "-framework",
        "Foundation",
        "-o",
        str(tmp),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=45.0)
        if res.returncode != 0 or not tmp.is_file():
            return False, (res.stderr or res.stdout or "clang failed").strip()[:400]
        os.replace(tmp, dst_dylib)
        return True, ""
    except Exception as exc:
        return False, str(exc)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _compile_metallib(src_metal: Path, dst_metallib: Path) -> bool:
    xcrun = shutil.which("xcrun")
    if not xcrun:
        return False
    dst_metallib.parent.mkdir(parents=True, exist_ok=True)
    tag = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
    tmp_air = dst_metallib.parent / f".{dst_metallib.name}.{tag}.air"
    tmp_lib = dst_metallib.parent / f".{dst_metallib.name}.{tag}.metallib"
    try:
        r1 = subprocess.run(
            [xcrun, "-sdk", "macosx", "metal", "-O2", "-c", str(src_metal), "-o", str(tmp_air)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30.0,
        )
        if r1.returncode != 0 or not tmp_air.is_file():
            return False
        r2 = subprocess.run(
            [xcrun, "-sdk", "macosx", "metallib", str(tmp_air), "-o", str(tmp_lib)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30.0,
        )
        if r2.returncode != 0 or not tmp_lib.is_file():
            return False
        os.replace(tmp_lib, dst_metallib)
        return True
    except Exception:
        return False
    finally:
        for t in (tmp_air, tmp_lib):
            if t.exists():
                try:
                    t.unlink()
                except OSError:
                    pass


def _configure_sigs(lib: ctypes.CDLL) -> None:
    lib.frehm_metal_init.argtypes = [ctypes.c_char_p]
    lib.frehm_metal_init.restype = ctypes.c_int

    if hasattr(lib, "frehm_metal_init_with_metallib"):
        lib.frehm_metal_init_with_metallib.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        lib.frehm_metal_init_with_metallib.restype = ctypes.c_int

    lib.frehm_metal_get_stats.argtypes = [ctypes.POINTER(_FrehmMetalStats)]
    lib.frehm_metal_get_stats.restype = None

    lib.frehm_metal_reset_counters.argtypes = []
    lib.frehm_metal_reset_counters.restype = None

    lib.frehm_metal_compose_frame.argtypes = [
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.POINTER(_FrehmMetalLayerDesc),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_uint8),
    ]
    lib.frehm_metal_compose_frame.restype = ctypes.c_int


def load_metal_lib() -> ctypes.CDLL | None:
    """Load and initialize macOS Metal GPU bridge (returns None cleanly on non-macOS or if disabled)."""
    global _LIB, _TRIED, _LIB_PATH, _INIT_ERROR
    if os.environ.get("FREHM_DISABLE_METAL", "").strip().lower() in ("1", "true", "yes"):
        return None
    if platform.system().lower() != "darwin":
        return None
    if _TRIED:
        return _LIB
    with _LOCK:
        if _TRIED:
            return _LIB
        _TRIED = True
        pkg_dir = Path(__file__).resolve().parent
        src_m = pkg_dir / "frehm_metal.m"
        src_metal = pkg_dir / "frehm_metal.metal"
        if not src_m.is_file() or not src_metal.is_file():
            _INIT_ERROR = "Missing frehm_metal.m or frehm_metal.metal"
            return None

        h = hashlib.sha256(src_m.read_bytes()).hexdigest()[:12]
        arch = platform.machine().lower()
        lib_name = f"libfrehm_metal_darwin_{arch}_{h}.dylib"
        prebuilt = pkg_dir / lib_name
        cache_base = (
            Path(os.environ["FREHM_NATIVE_CACHE_DIR"])
            if os.environ.get("FREHM_NATIVE_CACHE_DIR")
            else (Path(tempfile.gettempdir()) / "frehm_native_cache")
        )
        cached = cache_base / lib_name

        chosen: Path | None = None
        for cand in (prebuilt, cached):
            if cand.is_file():
                chosen = cand
                break
        if chosen is None:
            if os.access(pkg_dir, os.W_OK):
                ok, err = _compile_metal_bridge(src_m, prebuilt)
                if ok:
                    chosen = prebuilt
                else:
                    _INIT_ERROR = err
            if chosen is None:
                ok, err = _compile_metal_bridge(src_m, cached)
                if ok:
                    chosen = cached
                else:
                    _INIT_ERROR = err

        if chosen is None:
            return None

        try:
            lib = ctypes.CDLL(str(chosen))
            _configure_sigs(lib)
            msl_bytes = src_metal.read_bytes()
            mh = hashlib.sha256(msl_bytes).hexdigest()[:12]
            mlib_name = f"frehm_metal_darwin_{arch}_{mh}.metallib"
            mlib_chosen: Path | None = None
            for cand_m in (pkg_dir / mlib_name, cache_base / mlib_name):
                if cand_m.is_file():
                    mlib_chosen = cand_m
                    break
            if mlib_chosen is None:
                target_m = (pkg_dir / mlib_name) if os.access(pkg_dir, os.W_OK) else (cache_base / mlib_name)
                if _compile_metallib(src_metal, target_m):
                    mlib_chosen = target_m
            if hasattr(lib, "frehm_metal_init_with_metallib") and mlib_chosen is not None:
                rc = lib.frehm_metal_init_with_metallib(str(mlib_chosen).encode("utf-8"), msl_bytes)
            else:
                rc = lib.frehm_metal_init(msl_bytes)
            if rc != 0:
                st = _FrehmMetalStats()
                lib.frehm_metal_get_stats(ctypes.byref(st))
                _INIT_ERROR = f"frehm_metal_init rc={rc}: {st.last_error.decode('utf-8', errors='replace')}"
                return None
            _LIB = lib
            _LIB_PATH = chosen
            return _LIB
        except Exception as exc:
            _INIT_ERROR = str(exc)
            _LIB = None
            return None


def metal_is_loaded() -> bool:
    return _LIB is not None


def metal_gpu_info() -> dict[str, Any]:
    """Return real Metal GPU device metadata and cumulative hardware execution telemetry."""
    lib = load_metal_lib()
    if lib is None:
        return {
            "available": False,
            "platform": platform.system(),
            "device_name": None,
            "has_unified_memory": False,
            "registry_id": 0,
            "recommended_max_working_set_mb": 0.0,
            "total_dispatches": 0,
            "total_frames": 0,
            "total_layers": 0,
            "total_gpu_kernel_ms": 0.0,
            "last_gpu_kernel_ms": 0.0,
            "library_path": None,
            "error": _INIT_ERROR or ("Metal GPU requires macOS" if platform.system().lower() != "darwin" else "disabled"),
        }
    st = _FrehmMetalStats()
    lib.frehm_metal_get_stats(ctypes.byref(st))
    return {
        "available": bool(st.available),
        "platform": platform.system(),
        "device_name": st.device_name.decode("utf-8", errors="replace"),
        "has_unified_memory": bool(st.has_unified_memory),
        "registry_id": int(st.registry_id),
        "recommended_max_working_set_mb": round(st.recommended_max_working_set_bytes / (1024.0 * 1024.0), 2),
        "total_dispatches": int(st.total_dispatches),
        "total_frames": int(st.total_frames),
        "total_layers": int(st.total_layers),
        "total_gpu_kernel_ms": round(float(st.total_gpu_kernel_ms), 4),
        "last_gpu_kernel_ms": round(float(st.last_gpu_kernel_ms), 4),
        "library_path": str(_LIB_PATH) if _LIB_PATH else None,
        "error": st.last_error.decode("utf-8", errors="replace"),
    }


def reset_metal_counters() -> None:
    lib = load_metal_lib()
    if lib is not None:
        lib.frehm_metal_reset_counters()


def require_metal_gpu() -> ctypes.CDLL:
    lib = load_metal_lib()
    if lib is None:
        info = metal_gpu_info()
        raise FrehmError(
            "FREHM_E_GPU_UNAVAILABLE",
            f"Metal GPU backend was explicitly requested but is unavailable: {info.get('error')}",
        )
    return lib


def metal_compose_frame(
    *,
    width: int,
    height: int,
    bg_rgb: tuple[int, int, int],
    layers: Sequence[MetalLayerOp],
    out_rgb: np.ndarray | None = None,
) -> np.ndarray:
    """Execute full multi-layer frame compositing on the macOS Metal GPU."""
    lib = require_metal_gpu()
    w, h = int(width), int(height)
    if out_rgb is not None and out_rgb.dtype == np.uint8 and out_rgb.shape == (h, w, 3) and out_rgb.flags["C_CONTIGUOUS"]:
        dst = out_rgb
    else:
        dst = np.empty((h, w, 3), dtype=np.uint8)

    u8_p = ctypes.POINTER(ctypes.c_uint8)
    n = len(layers)
    c_arr = (_FrehmMetalLayerDesc * max(1, n))()
    keepalive: list[np.ndarray] = []

    for i, lay in enumerate(layers):
        img = np.ascontiguousarray(lay.image, dtype=np.uint8)
        keepalive.append(img)
        sh, sw, ch = img.shape
        rot = int(lay.rotation_deg) % 360
        rot_w, rot_h = (sh, sw) if rot in (90, 270) else (sw, sh)
        if lay.crop is not None:
            cx, cy, cw, ch_h = int(lay.crop[0]), int(lay.crop[1]), int(lay.crop[2]), int(lay.crop[3])
        else:
            cx, cy, cw, ch_h = 0, 0, rot_w, rot_h
        op_u8 = max(0, min(255, int(round(max(0.0, min(1.0, float(lay.opacity))) * 255.0))))
        c_arr[i] = _FrehmMetalLayerDesc(
            src_ptr=img.ctypes.data_as(u8_p),
            src_w=sw,
            src_h=sh,
            src_channels=ch,
            rot_deg=rot,
            crop_x=cx,
            crop_y=cy,
            crop_w=cw,
            crop_h=ch_h,
            dst_x=int(lay.dst_x),
            dst_y=int(lay.dst_y),
            dst_w=int(lay.dst_w),
            dst_h=int(lay.dst_h),
            opacity_u8=op_u8,
        )

    rc = lib.frehm_metal_compose_frame(
        w,
        h,
        int(bg_rgb[0]) & 0xFF,
        int(bg_rgb[1]) & 0xFF,
        int(bg_rgb[2]) & 0xFF,
        c_arr,
        n,
        dst.ctypes.data_as(u8_p),
    )
    if rc != 0:
        info = metal_gpu_info()
        raise FrehmError("FREHM_E_GPU_EXECUTION_FAILED", f"Metal GPU frame compose failed (rc={rc}): {info.get('error')}")
    return dst
