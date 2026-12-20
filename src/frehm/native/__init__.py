"""Portable C11 + POSIX pthread native CPU accelerator loader with transparent NumPy fallback.

Zero external third-party dependencies. Compiles `frehm_native.c` once into a cached shared library
for the current OS/arch/source-hash (or loads a prebuilt binary shipped in the wheel), and exposes
zero-copy ctypes entrypoints for fused spatial transforms and Porter-Duff blending.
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
from pathlib import Path
from typing import Any

import numpy as np

_LOCK = threading.Lock()
_LIB: ctypes.CDLL | None = None
_TRIED: bool = False
_NATIVE_PATH: Path | None = None
_DEFAULT_THREADS = max(1, min(8, os.cpu_count() or 4))


def _shared_ext() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return ".dylib"
    if sys_name == "windows":
        return ".dll"
    return ".so"


def _compiler_bin() -> str | None:
    for cand in (os.environ.get("CC"), "clang", "gcc", "cc"):
        if cand:
            found = shutil.which(cand)
            if found:
                return found
    return None


def _compile_native(src_c: Path, dst_lib: Path) -> bool:
    cc = _compiler_bin()
    if not cc:
        return False
    dst_lib.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_lib.parent / f".{dst_lib.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    sys_name = platform.system().lower()
    shared_flag = "-dynamiclib" if sys_name == "darwin" else "-shared"
    # Prefer host-CPU SIMD (-march=native, e.g. x86_64 AVX2+FMA) with safe IEEE-754 vectorization flags.
    flag_sets = (
        ["-O3", "-march=native", "-fno-math-errno", "-fno-trapping-math", "-std=c11", "-fPIC", shared_flag],
        ["-O3", "-fno-math-errno", "-fno-trapping-math", "-std=c11", "-fPIC", shared_flag],
        ["-O3", "-std=c11", "-fPIC", shared_flag],
    )
    try:
        for flags in flag_sets:
            cmd = [cc, *flags, str(src_c), "-o", str(tmp), "-lm", "-lpthread"]
            res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30.0)
            if res.returncode == 0 and tmp.is_file():
                os.replace(tmp, dst_lib)
                return True
        return False
    except Exception:
        return False
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _configure_signatures(lib: ctypes.CDLL) -> None:
    u8_p = ctypes.POINTER(ctypes.c_uint8)
    lib.frehm_rotate_crop_resize_u8.argtypes = [
        u8_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        u8_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
    ]
    lib.frehm_rotate_crop_resize_u8.restype = ctypes.c_int

    lib.frehm_rotate_crop_resize_lanczos3_u8.argtypes = [
        u8_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        u8_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
    ]
    lib.frehm_rotate_crop_resize_lanczos3_u8.restype = ctypes.c_int

    lib.frehm_blend_onto_rgb24.argtypes = [
        u8_p,
        ctypes.c_int,
        ctypes.c_int,
        u8_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
    ]
    lib.frehm_blend_onto_rgb24.restype = ctypes.c_int

    if hasattr(lib, "frehm_yuv420p_to_rgb24_u8"):
        lib.frehm_yuv420p_to_rgb24_u8.argtypes = [
            u8_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            u8_p,
            ctypes.c_int,
        ]
        lib.frehm_yuv420p_to_rgb24_u8.restype = ctypes.c_int

    if hasattr(lib, "frehm_yuv420p_rotate_crop_resize_lanczos3_u8"):
        lib.frehm_yuv420p_rotate_crop_resize_lanczos3_u8.argtypes = [
            u8_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            u8_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        lib.frehm_yuv420p_rotate_crop_resize_lanczos3_u8.restype = ctypes.c_int


def load_native_lib() -> ctypes.CDLL | None:
    """Return loaded native C11 shared library, compiling on first use if needed (or None on fallback)."""
    global _LIB, _TRIED, _NATIVE_PATH
    if os.environ.get("FREHM_DISABLE_NATIVE", "").strip().lower() in ("1", "true", "yes"):
        return None
    if _TRIED:
        return _LIB
    with _LOCK:
        if _TRIED:
            return _LIB
        _TRIED = True
        pkg_dir = Path(__file__).resolve().parent
        src_c = pkg_dir / "frehm_native.c"
        if not src_c.is_file():
            return None

        src_hash = hashlib.sha256(src_c.read_bytes() + b"|v2-nomatherrno").hexdigest()[:12]
        arch = platform.machine().lower()
        sys_name = platform.system().lower()
        lib_name = f"libfrehm_native_{sys_name}_{arch}_{src_hash}{_shared_ext()}"

        # 1) Check prebuilt alongside package first
        prebuilt = pkg_dir / lib_name
        candidates = [prebuilt]
        # 2) User/temp writable cache directory
        cache_base = Path(os.environ.get("FREHM_NATIVE_CACHE_DIR", "")) if os.environ.get("FREHM_NATIVE_CACHE_DIR") else (Path(tempfile.gettempdir()) / "frehm_native_cache")
        cached = cache_base / lib_name
        candidates.append(cached)

        chosen: Path | None = None
        for cand in candidates:
            if cand.is_file():
                chosen = cand
                break

        if chosen is None:
            # Prefer compiling into pkg_dir if writable (dev repo), else cache_base (read-only wheel/container)
            if os.access(pkg_dir, os.W_OK) and _compile_native(src_c, prebuilt):
                chosen = prebuilt
            elif _compile_native(src_c, cached):
                chosen = cached

        if chosen is None:
            return None
        try:
            lib = ctypes.CDLL(str(chosen))
            _configure_signatures(lib)
            _LIB = lib
            _NATIVE_PATH = chosen
        except Exception:
            _LIB = None
        return _LIB


def native_cpu_info() -> dict[str, Any]:
    lib = load_native_lib()
    return {
        "available": lib is not None,
        "path": str(_NATIVE_PATH) if _NATIVE_PATH else None,
        "threads": _DEFAULT_THREADS,
        "platform": platform.system(),
        "machine": platform.machine(),
    }


def native_rotate_crop_resize(
    src: np.ndarray,
    *,
    rotation_deg: int,
    crop: tuple[int, int, int, int] | None,
    target_w: int,
    target_h: int,
    dst: np.ndarray | None = None,
    num_threads: int = _DEFAULT_THREADS,
) -> np.ndarray | None:
    """Fused C11 multi-threaded rotate+crop+resize directly into dst (or newly allocated uint8 array)."""
    lib = load_native_lib()
    if lib is None:
        return None
    if src.ndim != 3 or src.dtype != np.uint8 or src.shape[2] not in (3, 4):
        return None
    src_c = np.ascontiguousarray(src)
    sh, sw, ch = src_c.shape
    rot = int(rotation_deg) % 360
    rot_w, rot_h = (sh, sw) if rot in (90, 270) else (sw, sh)
    if crop is not None:
        cx, cy, cw, ch_h = int(crop[0]), int(crop[1]), int(crop[2]), int(crop[3])
    else:
        cx, cy, cw, ch_h = 0, 0, rot_w, rot_h

    if dst is not None and dst.dtype == np.uint8 and dst.shape == (target_h, target_w, ch) and dst.flags["C_CONTIGUOUS"]:
        out = dst
    else:
        out = np.empty((target_h, target_w, ch), dtype=np.uint8)

    u8_p = ctypes.POINTER(ctypes.c_uint8)
    rc = lib.frehm_rotate_crop_resize_u8(
        src_c.ctypes.data_as(u8_p),
        sw,
        sh,
        ch,
        rot,
        cx,
        cy,
        cw,
        ch_h,
        out.ctypes.data_as(u8_p),
        int(target_w),
        int(target_h),
        int(num_threads),
    )
    return out if rc == 0 else None


def native_rotate_crop_resize_lanczos3(
    src: np.ndarray,
    *,
    rotation_deg: int,
    crop: tuple[int, int, int, int] | None,
    target_w: int,
    target_h: int,
    dst: np.ndarray | None = None,
    num_threads: int = _DEFAULT_THREADS,
) -> np.ndarray | None:
    """High-precision 2-pass separable scale-adapted Lanczos-3 rotate+crop+resize in C11+pthread."""
    lib = load_native_lib()
    if lib is None:
        return None
    if src.ndim != 3 or src.dtype != np.uint8 or src.shape[2] not in (3, 4):
        return None
    src_c = np.ascontiguousarray(src)
    sh, sw, ch = src_c.shape
    rot = int(rotation_deg) % 360
    rot_w, rot_h = (sh, sw) if rot in (90, 270) else (sw, sh)
    if crop is not None:
        cx, cy, cw, ch_h = int(crop[0]), int(crop[1]), int(crop[2]), int(crop[3])
    else:
        cx, cy, cw, ch_h = 0, 0, rot_w, rot_h

    if dst is not None and dst.dtype == np.uint8 and dst.shape == (target_h, target_w, ch) and dst.flags["C_CONTIGUOUS"]:
        out = dst
    else:
        out = np.empty((target_h, target_w, ch), dtype=np.uint8)

    u8_p = ctypes.POINTER(ctypes.c_uint8)
    rc = lib.frehm_rotate_crop_resize_lanczos3_u8(
        src_c.ctypes.data_as(u8_p),
        sw,
        sh,
        ch,
        rot,
        cx,
        cy,
        cw,
        ch_h,
        out.ctypes.data_as(u8_p),
        int(target_w),
        int(target_h),
        int(num_threads),
    )
    return out if rc == 0 else None


def native_blend_onto_rgb24(
    canvas_rgb: np.ndarray,
    overlay: np.ndarray,
    x0: int,
    y0: int,
    *,
    opacity: float = 1.0,
    num_threads: int = _DEFAULT_THREADS,
) -> bool:
    """In-place C11 Porter-Duff Source-Over RGBA/RGB onto RGB24 canvas. Returns True if executed natively."""
    lib = load_native_lib()
    if lib is None:
        return False
    if (
        canvas_rgb.ndim != 3
        or canvas_rgb.dtype != np.uint8
        or canvas_rgb.shape[2] != 3
        or not canvas_rgb.flags["C_CONTIGUOUS"]
    ):
        return False
    if overlay.ndim != 3 or overlay.dtype != np.uint8 or overlay.shape[2] not in (3, 4):
        return False
    ov_c = np.ascontiguousarray(overlay)
    op_u8 = max(0, min(255, int(round(max(0.0, min(1.0, float(opacity))) * 255.0))))
    u8_p = ctypes.POINTER(ctypes.c_uint8)
    rc = lib.frehm_blend_onto_rgb24(
        canvas_rgb.ctypes.data_as(u8_p),
        int(canvas_rgb.shape[1]),
        int(canvas_rgb.shape[0]),
        ov_c.ctypes.data_as(u8_p),
        int(ov_c.shape[1]),
        int(ov_c.shape[0]),
        int(ov_c.shape[2]),
        int(x0),
        int(y0),
        op_u8,
        int(num_threads),
    )
    return rc == 0


def _yuv_color_flags(color_space: str, color_range: str) -> tuple[int, int]:
    cs = (color_space or "").strip().lower()
    cr = (color_range or "").strip().lower()
    color_matrix = 1 if cs == "bt709" else 0
    full_range = 1 if cr in ("pc", "jpeg", "full") else 0
    return color_matrix, full_range


def native_yuv420p_to_rgb24(
    yuv: np.ndarray,
    *,
    width: int,
    height: int,
    color_space: str = "",
    color_range: str = "",
    dst: np.ndarray | None = None,
    num_threads: int = _DEFAULT_THREADS,
) -> np.ndarray | None:
    """Convert raw planar yuv420p buffer to contiguous RGB24 using C11+pthread."""
    lib = load_native_lib()
    if lib is None or not hasattr(lib, "frehm_yuv420p_to_rgb24_u8"):
        return None
    if width <= 0 or height <= 0 or (width & 1) != 0 or (height & 1) != 0:
        return None
    need = width * height * 3 // 2
    yuv_c = np.ascontiguousarray(yuv, dtype=np.uint8)
    if yuv_c.nbytes < need:
        return None
    if dst is not None and dst.dtype == np.uint8 and dst.shape == (height, width, 3) and dst.flags["C_CONTIGUOUS"]:
        out = dst
    else:
        out = np.empty((height, width, 3), dtype=np.uint8)
    cm, fr = _yuv_color_flags(color_space, color_range)
    u8_p = ctypes.POINTER(ctypes.c_uint8)
    rc = lib.frehm_yuv420p_to_rgb24_u8(
        yuv_c.ctypes.data_as(u8_p),
        int(width),
        int(height),
        cm,
        fr,
        out.ctypes.data_as(u8_p),
        int(num_threads),
    )
    return out if rc == 0 else None


def native_yuv420p_rotate_crop_resize_lanczos3(
    yuv: np.ndarray,
    *,
    width: int,
    height: int,
    color_space: str = "",
    color_range: str = "",
    rotation_deg: int,
    crop: tuple[int, int, int, int] | None,
    target_w: int,
    target_h: int,
    dst: np.ndarray | None = None,
    num_threads: int = _DEFAULT_THREADS,
) -> np.ndarray | None:
    """Fused C11 yuv420p -> RGB -> rotate + crop + scale-adapted Lanczos-3 directly into dst."""
    lib = load_native_lib()
    if lib is None or not hasattr(lib, "frehm_yuv420p_rotate_crop_resize_lanczos3_u8"):
        return None
    if width <= 0 or height <= 0 or (width & 1) != 0 or (height & 1) != 0:
        return None
    need = width * height * 3 // 2
    yuv_c = np.ascontiguousarray(yuv, dtype=np.uint8)
    if yuv_c.nbytes < need:
        return None
    rot = int(rotation_deg) % 360
    rot_w, rot_h = (height, width) if rot in (90, 270) else (width, height)
    if crop is not None:
        cx, cy, cw, ch_h = int(crop[0]), int(crop[1]), int(crop[2]), int(crop[3])
    else:
        cx, cy, cw, ch_h = 0, 0, rot_w, rot_h
    if dst is not None and dst.dtype == np.uint8 and dst.shape == (target_h, target_w, 3) and dst.flags["C_CONTIGUOUS"]:
        out = dst
    else:
        out = np.empty((target_h, target_w, 3), dtype=np.uint8)
    cm, fr = _yuv_color_flags(color_space, color_range)
    u8_p = ctypes.POINTER(ctypes.c_uint8)
    rc = lib.frehm_yuv420p_rotate_crop_resize_lanczos3_u8(
        yuv_c.ctypes.data_as(u8_p),
        int(width),
        int(height),
        cm,
        fr,
        rot,
        cx,
        cy,
        cw,
        ch_h,
        out.ctypes.data_as(u8_p),
        int(target_w),
        int(target_h),
        int(num_threads),
    )
    return out if rc == 0 else None
