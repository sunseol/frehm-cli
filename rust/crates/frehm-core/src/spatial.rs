//! Pure-Rust multi-threaded spatial transform pipeline:
//! - Rotation (0/90/180/270 CW), integer crop, bilinear resize
//! - Exact >=3x integer box-area downscale (0-LSB parity with C11/Metal)
//! - 2-pass separable scale-adapted Lanczos-3 resampling (multi-threaded via std::thread::scope)
//! - Aspect-aware fitting modes: exact, stretch, cover, contain

use std::cell::RefCell;
use std::f64::consts::PI;
#[cfg(panic = "abort")]
use std::sync::atomic::{AtomicUsize, Ordering};
#[cfg(panic = "abort")]
use std::sync::Condvar;
use std::sync::{Arc, Mutex, OnceLock};

use crate::error::{FrehmError, FrehmResult};
use crate::media_io::Yuv420pPlaneView;

/// Reusable per-thread scratch buffers for the fused YUV420p Lanczos-3 path,
/// eliminating per-frame large heap allocations and zero-fill page faults.
struct FusedYuvScratch {
    ring: Vec<f32>,
    r_col: Vec<[f32; ROW_BATCH]>,
    g_col: Vec<[f32; ROW_BATCH]>,
    b_col: Vec<[f32; ROW_BATCH]>,
}

impl FusedYuvScratch {
    fn new() -> Self {
        Self {
            ring: Vec::new(),
            r_col: Vec::new(),
            g_col: Vec::new(),
            b_col: Vec::new(),
        }
    }

    fn ensure(&mut self, ring_elems: usize, cw: usize) {
        if self.ring.len() < ring_elems {
            self.ring.resize(ring_elems, 0.0);
        }
        if self.r_col.len() < cw {
            self.r_col.resize(cw, [0.0; ROW_BATCH]);
        }
        if self.g_col.len() < cw {
            self.g_col.resize(cw, [0.0; ROW_BATCH]);
        }
        if self.b_col.len() < cw {
            self.b_col.resize(cw, [0.0; ROW_BATCH]);
        }
    }
}

thread_local! {
    static FUSED_SCRATCH: RefCell<FusedYuvScratch> = RefCell::new(FusedYuvScratch::new());
}

/// Lightweight spatial band executor (lazy-initialized on first 720p+ lossy YUV420p spatial
/// transform so SD/passthrough paths pay zero thread/RSS cost).
///
/// - Under `panic = "abort"` (release binaries), uses persistent worker threads to avoid
///   per-frame thread spawn overhead. Because any panic immediately aborts the process rather
///   than unwinding past the join barrier, the stack-borrowed closure pointer `&F` cannot become
///   dangling and a worker panic cannot leave the barrier deadlocked.
/// - Under `panic = "unwind"` (debug, `cargo test`, or external workspace embeddings), uses
///   `std::thread::scope` so caller or worker panics automatically join all worker threads
///   before unwinding and leave the executor cleanly reusable without raw pointers.
#[cfg(panic = "abort")]
struct SpatialBandTask {
    generation: usize,
    total_bands: usize,
    fn_ptr: usize,
    ctx_ptr: usize,
}

#[cfg(panic = "abort")]
struct SpatialPool {
    n_threads: usize,
    state: Arc<(Mutex<SpatialBandTask>, Condvar)>,
    done_count: Arc<AtomicUsize>,
    done_lock: Arc<(Mutex<()>, Condvar)>,
    call_lock: Mutex<()>,
}

#[cfg(panic = "abort")]
impl SpatialPool {
    fn global() -> &'static SpatialPool {
        static POOL: OnceLock<SpatialPool> = OnceLock::new();
        POOL.get_or_init(|| {
            let n_threads = std::thread::available_parallelism()
                .map(|n| n.get().clamp(1, 8))
                .unwrap_or(4);
            let state = Arc::new((
                Mutex::new(SpatialBandTask {
                    generation: 0,
                    total_bands: 0,
                    fn_ptr: 0,
                    ctx_ptr: 0,
                }),
                Condvar::new(),
            ));
            let done_count = Arc::new(AtomicUsize::new(0));
            let done_lock = Arc::new((Mutex::new(()), Condvar::new()));

            for worker_id in 1..n_threads {
                let st = Arc::clone(&state);
                let dc = Arc::clone(&done_count);
                let dl = Arc::clone(&done_lock);
                std::thread::Builder::new()
                    .name(format!("frehm-spatial-{}", worker_id))
                    .spawn(move || {
                        let mut last_gen = 0usize;
                        loop {
                            let (gen, total_bands, fptr, cptr) = {
                                let mut guard = st.0.lock().unwrap();
                                while guard.generation == last_gen {
                                    guard = st.1.wait(guard).unwrap();
                                }
                                (
                                    guard.generation,
                                    guard.total_bands,
                                    guard.fn_ptr,
                                    guard.ctx_ptr,
                                )
                            };
                            last_gen = gen;
                            if worker_id < total_bands && fptr != 0 {
                                // SAFETY: `fptr` is `trampoline::<F>` and `cptr` points to the
                                // caller's `f: &F` (`F: Sync`). `call_lock` serializes dispatches,
                                // `run_bands` waits on `done_count == n_threads - 1` before
                                // returning, and this impl is compiled ONLY under `panic = "abort"`,
                                // so neither caller nor worker can unwind past the join barrier.
                                let func: fn(usize, usize) = unsafe { std::mem::transmute(fptr) };
                                func(cptr, worker_id);
                            }
                            let prev = dc.fetch_add(1, Ordering::AcqRel);
                            if prev + 1 == n_threads - 1 {
                                let _g = dl.0.lock().unwrap();
                                dl.1.notify_one();
                            }
                        }
                    })
                    .expect("failed to spawn spatial pool worker");
            }

            SpatialPool {
                n_threads,
                state,
                done_count,
                done_lock,
                call_lock: Mutex::new(()),
            }
        })
    }

    /// Executes `f(band_idx)` exactly once for every `band_idx` in `0..total_bands`:
    /// workers `1..n_threads` run bands `1..n_threads.min(total_bands)`, while the
    /// caller thread runs band `0` and any overflow bands `n_threads..total_bands`.
    fn run_bands<F: Fn(usize) + Sync>(&self, total_bands: usize, f: &F) {
        if total_bands <= 1 || self.n_threads <= 1 {
            for idx in 0..total_bands {
                f(idx);
            }
            return;
        }
        fn trampoline<F: Fn(usize) + Sync>(ctx_ptr: usize, band_idx: usize) {
            // SAFETY: `ctx_ptr` is a valid shared reference to `f: &F` for the entire
            // duration of the barriered dispatch under `panic = "abort"`.
            let f_ref = unsafe { &*(ctx_ptr as *const F) };
            f_ref(band_idx);
        }
        let _serial = self.call_lock.lock().unwrap();
        let active_workers = self.n_threads - 1;
        self.done_count.store(0, Ordering::Release);
        {
            let mut guard = self.state.0.lock().unwrap();
            guard.total_bands = total_bands;
            guard.fn_ptr = trampoline::<F> as *const () as usize;
            guard.ctx_ptr = (f as *const F) as usize;
            guard.generation = guard.generation.wrapping_add(1);
            self.state.1.notify_all();
        }
        // Main thread runs band 0 and any overflow bands (disjoint from worker_id in 1..n_threads).
        f(0);
        for extra in self.n_threads..total_bands {
            f(extra);
        }
        // Join all workers before returning so stack-borrowed `f` stays valid.
        if self.done_count.load(Ordering::Acquire) < active_workers {
            let mut g = self.done_lock.0.lock().unwrap();
            while self.done_count.load(Ordering::Acquire) < active_workers {
                g = self.done_lock.1.wait(g).unwrap();
            }
        }
    }
}

#[cfg(not(panic = "abort"))]
struct SpatialPool {
    n_threads: usize,
}

#[cfg(not(panic = "abort"))]
impl SpatialPool {
    fn global() -> &'static SpatialPool {
        static POOL: OnceLock<SpatialPool> = OnceLock::new();
        POOL.get_or_init(|| {
            let n_threads = std::thread::available_parallelism()
                .map(|n| n.get().clamp(1, 8))
                .unwrap_or(4);
            SpatialPool { n_threads }
        })
    }

    /// Unwind-safe scoped execution: executes `f(band_idx)` exactly once for every
    /// `band_idx` in `0..total_bands` with guaranteed worker join even on caller or
    /// background worker panic.
    fn run_bands<F: Fn(usize) + Sync>(&self, total_bands: usize, f: &F) {
        if total_bands <= 1 || self.n_threads <= 1 {
            for idx in 0..total_bands {
                f(idx);
            }
            return;
        }
        let bg_end = self.n_threads.min(total_bands);
        std::thread::scope(|s| {
            for worker_id in 1..bg_end {
                s.spawn(move || f(worker_id));
            }
            f(0);
            for extra in self.n_threads..total_bands {
                f(extra);
            }
        });
    }
}

/// Thin pointer wrapper preserving strict provenance when partitioning an output
/// buffer into pairwise-disjoint mutable row bands across `SpatialPool::run_bands`.
#[derive(Clone, Copy)]
struct SendMutPtr(*mut u8);
impl SendMutPtr {
    #[inline]
    fn as_ptr(self) -> *mut u8 {
        self.0
    }
}
// SAFETY: Shared only with `SpatialPool::run_bands`, where each band index `ti`
// constructs a strictly disjoint `[ti * chunk_bytes .. min((ti + 1) * chunk_bytes, total_len))`
// slice inside a single uniquely owned `Vec<u8>`.
unsafe impl Send for SendMutPtr {}
unsafe impl Sync for SendMutPtr {}

#[inline]
fn map_rot_coord(rx: usize, ry: usize, rot_deg: i32, sw: usize, sh: usize) -> (usize, usize) {
    match rot_deg {
        0 => (rx, ry),
        90 => (ry, sh - 1 - rx),
        180 => (sw - 1 - rx, sh - 1 - ry),
        _ => (sw - 1 - ry, rx),
    }
}

#[inline]
fn lanczos3_weight(x: f64) -> f64 {
    let ax = x.abs();
    if ax < 1e-7 {
        1.0
    } else if ax >= 3.0 {
        0.0
    } else {
        let px = PI * ax;
        let px3 = px / 3.0;
        (px.sin() / px) * (px3.sin() / px3)
    }
}

pub fn normalize_rot_deg(deg: i64) -> FrehmResult<i32> {
    let d = deg.rem_euclid(360) as i32;
    if matches!(d, 0 | 90 | 180 | 270) {
        Ok(d)
    } else {
        Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Unsupported rotation_deg={}; must be 0/90/180/270", deg),
        ))
    }
}

/// Compute effective (crop_x, crop_y, crop_w, crop_h) and placement (ox, oy, nw, nh) on target.
#[allow(clippy::too_many_arguments)]
pub fn compute_spatial_plan(
    src_w: u32,
    src_h: u32,
    rot_deg: i32,
    crop: Option<[i64; 4]>,
    target_w: u32,
    target_h: u32,
    resize_mode: &str,
) -> FrehmResult<([usize; 4], usize, usize, usize, usize)> {
    let (rot_w, rot_h) = if rot_deg == 90 || rot_deg == 270 {
        (src_h as i64, src_w as i64)
    } else {
        (src_w as i64, src_h as i64)
    };
    let (mut cx0, mut cy0, mut cw, mut ch_h) = if let Some([cx, cy, w, h]) = crop {
        let x0 = cx.clamp(0, (rot_w - 1).max(0));
        let y0 = cy.clamp(0, (rot_h - 1).max(0));
        let x1 = (x0 + w).clamp(x0 + 1, rot_w.max(x0 + 1));
        let y1 = (y0 + h).clamp(y0 + 1, rot_h.max(y0 + 1));
        (x0, y0, x1 - x0, y1 - y0)
    } else {
        (0, 0, rot_w, rot_h)
    };

    let tw = target_w as usize;
    let th = target_h as usize;

    match resize_mode {
        "exact" | "stretch" => Ok((
            [cx0 as usize, cy0 as usize, cw as usize, ch_h as usize],
            0,
            0,
            tw,
            th,
        )),
        "cover" => {
            let src_ar = (cw as f64) / (ch_h as f64);
            let dst_ar = (tw as f64) / (th as f64);
            if src_ar > dst_ar {
                let new_w = ((ch_h as f64) * dst_ar).round().max(1.0) as i64;
                cx0 += (cw - new_w) / 2;
                cw = new_w;
            } else if src_ar < dst_ar {
                let new_h = ((cw as f64) / dst_ar).round().max(1.0) as i64;
                cy0 += (ch_h - new_h) / 2;
                ch_h = new_h;
            }
            Ok((
                [cx0 as usize, cy0 as usize, cw as usize, ch_h as usize],
                0,
                0,
                tw,
                th,
            ))
        }
        "contain" => {
            let scale = ((tw as f64) / (cw as f64)).min((th as f64) / (ch_h as f64));
            let nw = ((cw as f64) * scale).round().clamp(1.0, tw as f64) as usize;
            let nh = ((ch_h as f64) * scale).round().clamp(1.0, th as f64) as usize;
            let ox = (tw - nw) / 2;
            let oy = (th - nh) / 2;
            Ok((
                [cx0 as usize, cy0 as usize, cw as usize, ch_h as usize],
                ox,
                oy,
                nw,
                nh,
            ))
        }
        other => Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Unsupported resize_mode={:?}", other),
        )),
    }
}

struct LanczosTable {
    /// Each entry is (start_idx, count, weight_offset) into `weights`.
    spans: Vec<(usize, usize, usize)>,
    weights: Vec<f32>,
    max_taps: usize,
}

type LanczosCacheEntry = ((usize, usize), Arc<LanczosTable>);

fn get_lanczos3_table(src_len: usize, dst_len: usize) -> Arc<LanczosTable> {
    static CACHE: OnceLock<Mutex<Vec<LanczosCacheEntry>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(Vec::with_capacity(32)));
    if let Ok(guard) = cache.lock() {
        if let Some((_, tbl)) = guard
            .iter()
            .find(|((s, d), _)| *s == src_len && *d == dst_len)
        {
            return Arc::clone(tbl);
        }
    }
    let built = Arc::new(build_lanczos3_table(src_len, dst_len));
    if let Ok(mut guard) = cache.lock() {
        if guard.len() >= 32 {
            guard.remove(0);
        }
        guard.push(((src_len, dst_len), Arc::clone(&built)));
    }
    built
}

#[inline]
fn yuv_coeffs(color_matrix: i32, full_range: bool) -> (f32, f32, f32, f32, f32, f32) {
    match (color_matrix, full_range) {
        (0, false) => (
            16.0,
            255.0 / 219.0,
            1.792_741,
            -0.213_249,
            -0.532_909,
            2.112_402,
        ), // BT.709 TV
        (0, true) => (0.0, 1.0, 1.574_8, -0.187_324, -0.468_124, 1.855_6), // BT.709 PC
        (_, false) => (
            16.0,
            255.0 / 219.0,
            1.596_027,
            -0.391_762,
            -0.812_968,
            2.017_232,
        ), // BT.601 TV
        (_, true) => (0.0, 1.0, 1.402, -0.344_136, -0.714_136, 1.772),     // BT.601 PC
    }
}

const ROW_BATCH: usize = 8;

/// 8-wide planar H-pass convolving `r_col`/`g_col`/`b_col` into `b` ring rows (aarch64 NEON FMA + portable).
#[inline(always)]
#[allow(clippy::too_many_arguments)]
fn hpass_planar8_into_ring(
    x_table: &LanczosTable,
    r_col: &[[f32; ROW_BATCH]],
    g_col: &[[f32; ROW_BATCH]],
    b_col: &[[f32; ROW_BATCH]],
    ring: &mut [f32],
    ring_len: usize,
    tmp_row_elems: usize,
    next_ly: usize,
    b: usize,
) {
    let slots: [usize; ROW_BATCH] = std::array::from_fn(|r| (next_ly + r) % ring_len);
    let ring_ptr = ring.as_mut_ptr();
    let row_ptrs: [*mut f32; ROW_BATCH] =
        std::array::from_fn(|r| unsafe { ring_ptr.add(slots[r] * tmp_row_elems) });

    #[cfg(target_arch = "aarch64")]
    unsafe {
        use std::arch::aarch64::*;
        let mut ar_buf = [0.0f32; ROW_BATCH];
        let mut ag_buf = [0.0f32; ROW_BATCH];
        let mut ab_buf = [0.0f32; ROW_BATCH];
        let w_base = x_table.weights.as_ptr();
        let rc_base = r_col.as_ptr();
        let gc_base = g_col.as_ptr();
        let bc_base = b_col.as_ptr();
        for (dx, &(start, count, w_off)) in x_table.spans.iter().enumerate() {
            let mut ar0 = vdupq_n_f32(0.0);
            let mut ar1 = vdupq_n_f32(0.0);
            let mut ag0 = vdupq_n_f32(0.0);
            let mut ag1 = vdupq_n_f32(0.0);
            let mut ab0 = vdupq_n_f32(0.0);
            let mut ab1 = vdupq_n_f32(0.0);
            let wp = w_base.add(w_off);
            let rp = rc_base.add(start);
            let gp = gc_base.add(start);
            let bp = bc_base.add(start);
            for k in 0..count {
                let w = *wp.add(k);
                let sr = (*rp.add(k)).as_ptr();
                let sg = (*gp.add(k)).as_ptr();
                let sb = (*bp.add(k)).as_ptr();
                ar0 = vaddq_f32(ar0, vmulq_n_f32(vld1q_f32(sr), w));
                ar1 = vaddq_f32(ar1, vmulq_n_f32(vld1q_f32(sr.add(4)), w));
                ag0 = vaddq_f32(ag0, vmulq_n_f32(vld1q_f32(sg), w));
                ag1 = vaddq_f32(ag1, vmulq_n_f32(vld1q_f32(sg.add(4)), w));
                ab0 = vaddq_f32(ab0, vmulq_n_f32(vld1q_f32(sb), w));
                ab1 = vaddq_f32(ab1, vmulq_n_f32(vld1q_f32(sb.add(4)), w));
            }
            vst1q_f32(ar_buf.as_mut_ptr(), ar0);
            vst1q_f32(ar_buf.as_mut_ptr().add(4), ar1);
            vst1q_f32(ag_buf.as_mut_ptr(), ag0);
            vst1q_f32(ag_buf.as_mut_ptr().add(4), ag1);
            vst1q_f32(ab_buf.as_mut_ptr(), ab0);
            vst1q_f32(ab_buf.as_mut_ptr().add(4), ab1);
            let doff = dx * 3;
            for r in 0..b {
                let dp = row_ptrs[r].add(doff);
                *dp = ar_buf[r];
                *dp.add(1) = ag_buf[r];
                *dp.add(2) = ab_buf[r];
            }
        }
    }

    #[cfg(not(target_arch = "aarch64"))]
    {
        for (dx, &(start, count, w_off)) in x_table.spans.iter().enumerate() {
            let mut ar = [0.0f32; ROW_BATCH];
            let mut ag = [0.0f32; ROW_BATCH];
            let mut ab = [0.0f32; ROW_BATCH];
            let w_slice = &x_table.weights[w_off..w_off + count];
            let rc_slice = &r_col[start..start + count];
            let gc_slice = &g_col[start..start + count];
            let bc_slice = &b_col[start..start + count];
            for (((&w, sr), sg), sb) in w_slice
                .iter()
                .zip(rc_slice.iter())
                .zip(gc_slice.iter())
                .zip(bc_slice.iter())
            {
                for r in 0..ROW_BATCH {
                    ar[r] += w * sr[r];
                    ag[r] += w * sg[r];
                    ab[r] += w * sb[r];
                }
            }
            let doff = dx * 3;
            unsafe {
                for r in 0..b {
                    let dp = row_ptrs[r].add(doff);
                    *dp = ar[r];
                    *dp.add(1) = ag[r];
                    *dp.add(2) = ab[r];
                }
            }
        }
    }
}

/// 4-tap unrolled V-pass with exact hardware round-to-nearest-even (0-LSB identical to round_ties_even).
#[inline(always)]
fn vpass_accumulate_and_store(
    ring: &[f32],
    ring_len: usize,
    tmp_row_elems: usize,
    y_start: usize,
    y_weights: &[f32],
    d_row: &mut [u8],
) {
    let yc = y_weights.len();
    #[cfg(target_arch = "aarch64")]
    if yc <= 64 {
        unsafe {
            use std::arch::aarch64::*;
            let ring_ptr = ring.as_ptr();
            let mut rptrs = [ring_ptr; 64];
            for (k, slot) in rptrs.iter_mut().enumerate().take(yc) {
                *slot = ring_ptr.add(((y_start + k) % ring_len) * tmp_row_elems);
            }
            let v_zero = vdupq_n_f32(0.0);
            let v_max = vdupq_n_f32(255.0);
            let dst_ptr = d_row.as_mut_ptr();
            let mut i = 0usize;
            // Process 16 floats -> 16 u8 bytes per iteration
            while i + 16 <= tmp_row_elems {
                let w0 = y_weights[0];
                let p0 = rptrs[0].add(i);
                let mut a0 = vmulq_n_f32(vld1q_f32(p0), w0);
                let mut a1 = vmulq_n_f32(vld1q_f32(p0.add(4)), w0);
                let mut a2 = vmulq_n_f32(vld1q_f32(p0.add(8)), w0);
                let mut a3 = vmulq_n_f32(vld1q_f32(p0.add(12)), w0);
                let mut k = 1usize;
                while k + 4 <= yc {
                    let wk0 = y_weights[k];
                    let wk1 = y_weights[k + 1];
                    let wk2 = y_weights[k + 2];
                    let wk3 = y_weights[k + 3];
                    let pk0 = rptrs[k].add(i);
                    let pk1 = rptrs[k + 1].add(i);
                    let pk2 = rptrs[k + 2].add(i);
                    let pk3 = rptrs[k + 3].add(i);
                    a0 = vaddq_f32(a0, vmulq_n_f32(vld1q_f32(pk0), wk0));
                    a1 = vaddq_f32(a1, vmulq_n_f32(vld1q_f32(pk0.add(4)), wk0));
                    a2 = vaddq_f32(a2, vmulq_n_f32(vld1q_f32(pk0.add(8)), wk0));
                    a3 = vaddq_f32(a3, vmulq_n_f32(vld1q_f32(pk0.add(12)), wk0));

                    a0 = vaddq_f32(a0, vmulq_n_f32(vld1q_f32(pk1), wk1));
                    a1 = vaddq_f32(a1, vmulq_n_f32(vld1q_f32(pk1.add(4)), wk1));
                    a2 = vaddq_f32(a2, vmulq_n_f32(vld1q_f32(pk1.add(8)), wk1));
                    a3 = vaddq_f32(a3, vmulq_n_f32(vld1q_f32(pk1.add(12)), wk1));

                    a0 = vaddq_f32(a0, vmulq_n_f32(vld1q_f32(pk2), wk2));
                    a1 = vaddq_f32(a1, vmulq_n_f32(vld1q_f32(pk2.add(4)), wk2));
                    a2 = vaddq_f32(a2, vmulq_n_f32(vld1q_f32(pk2.add(8)), wk2));
                    a3 = vaddq_f32(a3, vmulq_n_f32(vld1q_f32(pk2.add(12)), wk2));

                    a0 = vaddq_f32(a0, vmulq_n_f32(vld1q_f32(pk3), wk3));
                    a1 = vaddq_f32(a1, vmulq_n_f32(vld1q_f32(pk3.add(4)), wk3));
                    a2 = vaddq_f32(a2, vmulq_n_f32(vld1q_f32(pk3.add(8)), wk3));
                    a3 = vaddq_f32(a3, vmulq_n_f32(vld1q_f32(pk3.add(12)), wk3));
                    k += 4;
                }
                while k < yc {
                    let wk = y_weights[k];
                    let pk = rptrs[k].add(i);
                    a0 = vaddq_f32(a0, vmulq_n_f32(vld1q_f32(pk), wk));
                    a1 = vaddq_f32(a1, vmulq_n_f32(vld1q_f32(pk.add(4)), wk));
                    a2 = vaddq_f32(a2, vmulq_n_f32(vld1q_f32(pk.add(8)), wk));
                    a3 = vaddq_f32(a3, vmulq_n_f32(vld1q_f32(pk.add(12)), wk));
                    k += 1;
                }
                // Exact round_ties_even + clamp [0, 255] + narrow to u8x16
                let u0 = vcvtq_u32_f32(vminq_f32(vmaxq_f32(vrndnq_f32(a0), v_zero), v_max));
                let u1 = vcvtq_u32_f32(vminq_f32(vmaxq_f32(vrndnq_f32(a1), v_zero), v_max));
                let u2 = vcvtq_u32_f32(vminq_f32(vmaxq_f32(vrndnq_f32(a2), v_zero), v_max));
                let u3 = vcvtq_u32_f32(vminq_f32(vmaxq_f32(vrndnq_f32(a3), v_zero), v_max));
                let h01 = vcombine_u16(vqmovn_u32(u0), vqmovn_u32(u1));
                let h23 = vcombine_u16(vqmovn_u32(u2), vqmovn_u32(u3));
                let bytes = vcombine_u8(vqmovn_u16(h01), vqmovn_u16(h23));
                vst1q_u8(dst_ptr.add(i), bytes);
                i += 16;
            }
            while i < tmp_row_elems {
                let mut v = y_weights[0] * *rptrs[0].add(i);
                for k in 1..yc {
                    v += y_weights[k] * *rptrs[k].add(i);
                }
                *dst_ptr.add(i) = v.round_ties_even().clamp(0.0, 255.0) as u8;
                i += 1;
            }
            return;
        }
    }

    const V_TILE: usize = 256;
    let mut acc = [0.0f32; V_TILE];
    let mut base = 0usize;
    while base < tmp_row_elems {
        let n = (tmp_row_elems - base).min(V_TILE);
        let w0 = y_weights[0];
        let slot0 = y_start % ring_len;
        let r0 = &ring[slot0 * tmp_row_elems + base..slot0 * tmp_row_elems + base + n];
        for (a, &v) in acc[..n].iter_mut().zip(r0.iter()) {
            *a = w0 * v;
        }
        let mut k = 1usize;
        while k + 4 <= yc {
            let s0 = ((y_start + k) % ring_len) * tmp_row_elems + base;
            let s1 = ((y_start + k + 1) % ring_len) * tmp_row_elems + base;
            let s2 = ((y_start + k + 2) % ring_len) * tmp_row_elems + base;
            let s3 = ((y_start + k + 3) % ring_len) * tmp_row_elems + base;
            let (wk0, wk1, wk2, wk3) = (
                y_weights[k],
                y_weights[k + 1],
                y_weights[k + 2],
                y_weights[k + 3],
            );
            let a_sl = &mut acc[..n];
            let r_0 = &ring[s0..s0 + n];
            let r_1 = &ring[s1..s1 + n];
            let r_2 = &ring[s2..s2 + n];
            let r_3 = &ring[s3..s3 + n];
            for idx in 0..n {
                a_sl[idx] += wk0 * r_0[idx] + wk1 * r_1[idx] + wk2 * r_2[idx] + wk3 * r_3[idx];
            }
            k += 4;
        }
        while k < yc {
            let wk = y_weights[k];
            let slot = (y_start + k) % ring_len;
            let rk = &ring[slot * tmp_row_elems + base..slot * tmp_row_elems + base + n];
            for (a, &v) in acc[..n].iter_mut().zip(rk.iter()) {
                *a += wk * v;
            }
            k += 1;
        }
        let out_seg = &mut d_row[base..base + n];
        for (d, &v) in out_seg.iter_mut().zip(acc[..n].iter()) {
            *d = v.round_ties_even().clamp(0.0, 255.0) as u8;
        }
        base += n;
    }
}

fn build_lanczos3_table(src_len: usize, dst_len: usize) -> LanczosTable {
    let scale = (src_len as f64) / (dst_len as f64);
    let fscale = scale.max(1.0);
    let supp = (3.0 * fscale).min(14.0);
    let est_taps = (2.0 * supp).ceil() as usize + 4;
    let mut spans = Vec::with_capacity(dst_len);
    let mut weights = Vec::with_capacity(dst_len * est_taps);
    let mut w_tmp = Vec::with_capacity(est_taps);
    let mut max_taps = 1usize;

    for d in 0..dst_len {
        let center = ((d as f64) + 0.5) * scale - 0.5;
        let i0 = (center - supp).floor().max(0.0) as usize;
        let i1 = (center + supp)
            .ceil()
            .min((src_len - 1) as f64)
            .max(i0 as f64) as usize;
        w_tmp.clear();
        let mut wsum = 0.0f64;
        for s in i0..=i1 {
            let w = lanczos3_weight(((s as f64) - center) / fscale);
            w_tmp.push(w);
            wsum += w;
        }
        let inv = if wsum.abs() > 1e-12 { 1.0 / wsum } else { 1.0 };
        let w_off = weights.len();
        for &w in &w_tmp {
            weights.push((w * inv) as f32);
        }
        let count = w_tmp.len();
        max_taps = max_taps.max(count);
        spans.push((i0, count, w_off));
    }
    LanczosTable {
        spans,
        weights,
        max_taps,
    }
}

/// High-precision fused rotate + crop + resize (1:1 copy, exact >=3x integer box-area, or 2-pass Lanczos-3).
#[allow(clippy::too_many_arguments)]
pub fn rotate_crop_resize_lanczos3(
    src: &[u8],
    src_w: u32,
    src_h: u32,
    channels: usize,
    rot_deg: i32,
    crop: [usize; 4],
    dst_w: usize,
    dst_h: usize,
) -> Vec<u8> {
    let sw = src_w as usize;
    let sh = src_h as usize;
    let [cx, cy, cw, ch_h] = crop;
    let mut out = vec![0u8; dst_w * dst_h * channels];

    // Fast-path 1: 1:1 exact copy (with optional rotation/crop)
    if cw == dst_w && ch_h == dst_h {
        if rot_deg == 0 && cx == 0 && cy == 0 && sw == dst_w && sh == dst_h {
            out.copy_from_slice(&src[..dst_w * dst_h * channels]);
            return out;
        }
        if rot_deg == 0 {
            let row_bytes = dst_w * channels;
            for dy in 0..dst_h {
                let s_off = ((cy + dy) * sw + cx) * channels;
                let d_off = dy * row_bytes;
                out[d_off..d_off + row_bytes].copy_from_slice(&src[s_off..s_off + row_bytes]);
            }
            return out;
        }
        for dy in 0..dst_h {
            for dx in 0..dst_w {
                let (sx, sy) = map_rot_coord(cx + dx, cy + dy, rot_deg, sw, sh);
                let s_off = (sy * sw + sx) * channels;
                let d_off = (dy * dst_w + dx) * channels;
                out[d_off..d_off + channels].copy_from_slice(&src[s_off..s_off + channels]);
            }
        }
        return out;
    }

    let n_threads = std::thread::available_parallelism()
        .map(|n| n.get().clamp(1, 8))
        .unwrap_or(4);
    let use_mt = dst_w * dst_h >= 120_000 && n_threads >= 2;

    // Fast-path 2: Exact integer >=3x box-area downscale (matches C11 exact_box_n_worker & Metal 0-LSB)
    if dst_w > 0
        && dst_h > 0
        && cw % dst_w == 0
        && ch_h % dst_h == 0
        && (cw / dst_w) >= 3
        && (ch_h / dst_h) >= 3
    {
        let kx = cw / dst_w;
        let ky = ch_h / dst_h;
        let area = (kx * ky) as u32;
        let half = area / 2;
        let row_stride = dst_w * channels;

        let run_band = |out_band: &mut [u8], y0: usize| {
            let band_h = out_band.len() / row_stride;
            for by in 0..band_h {
                let dy = y0 + by;
                let ry0 = cy + dy * ky;
                let d_row = &mut out_band[by * row_stride..(by + 1) * row_stride];
                if rot_deg == 0 {
                    for dx in 0..dst_w {
                        let rx0 = cx + dx * kx;
                        let mut acc = [0u32; 4];
                        for iy in 0..ky {
                            let base = ((ry0 + iy) * sw + rx0) * channels;
                            for ix in 0..kx {
                                let off = base + ix * channels;
                                for c in 0..channels {
                                    acc[c] += src[off + c] as u32;
                                }
                            }
                        }
                        let doff = dx * channels;
                        for c in 0..channels {
                            d_row[doff + c] = ((acc[c] + half) / area) as u8;
                        }
                    }
                } else {
                    for dx in 0..dst_w {
                        let rx0 = cx + dx * kx;
                        let mut acc = [0u32; 4];
                        for iy in 0..ky {
                            for ix in 0..kx {
                                let (sx, sy) = map_rot_coord(rx0 + ix, ry0 + iy, rot_deg, sw, sh);
                                let off = (sy * sw + sx) * channels;
                                for c in 0..channels {
                                    acc[c] += src[off + c] as u32;
                                }
                            }
                        }
                        let doff = dx * channels;
                        for c in 0..channels {
                            d_row[doff + c] = ((acc[c] + half) / area) as u8;
                        }
                    }
                }
            }
        };

        if use_mt {
            let rows_per = dst_h.div_ceil(n_threads);
            let chunk_bytes = rows_per * row_stride;
            std::thread::scope(|s| {
                for (ti, band) in out.chunks_mut(chunk_bytes).enumerate() {
                    let y0 = ti * rows_per;
                    s.spawn(move || run_band(band, y0));
                }
            });
        } else {
            run_band(&mut out, 0);
        }
        return out;
    }

    // General path: L2-cache-resident rolling-ring fused H+V scale-adapted Lanczos-3
    // with flat weight tables, 16-row batched cache-line gather for 90/270 deg rotations,
    // bounds-check-free H-pass, and L1-tiled V-pass (0-LSB identical to C11/reference).
    let x_table = get_lanczos3_table(cw, dst_w);
    let y_table = get_lanczos3_table(ch_h, dst_h);
    let max_y_taps = y_table.max_taps;

    let tmp_row_elems = dst_w * channels;
    let out_row_bytes = dst_w * channels;
    let x_table_ref = x_table.as_ref();
    let y_table_ref = y_table.as_ref();

    let h_convolve = |row_src: &[u8], t_row: &mut [f32]| {
        if channels == 3 {
            for (dst_px, &(start, count, w_off)) in
                t_row.chunks_exact_mut(3).zip(x_table_ref.spans.iter())
            {
                let mut r = 0.0f32;
                let mut g = 0.0f32;
                let mut b = 0.0f32;
                let s_slice = &row_src[start * 3..(start + count) * 3];
                let w_slice = &x_table_ref.weights[w_off..w_off + count];
                for (px, &w) in s_slice.chunks_exact(3).zip(w_slice.iter()) {
                    r += w * (px[0] as f32);
                    g += w * (px[1] as f32);
                    b += w * (px[2] as f32);
                }
                dst_px[0] = r;
                dst_px[1] = g;
                dst_px[2] = b;
            }
        } else {
            for (dst_px, &(start, count, w_off)) in t_row
                .chunks_exact_mut(channels)
                .zip(x_table_ref.spans.iter())
            {
                let mut acc = [0.0f32; 4];
                let s_slice = &row_src[start * channels..(start + count) * channels];
                let w_slice = &x_table_ref.weights[w_off..w_off + count];
                for (px, &w) in s_slice.chunks_exact(channels).zip(w_slice.iter()) {
                    for (a, &p) in acc.iter_mut().zip(px.iter()) {
                        *a += w * (p as f32);
                    }
                }
                dst_px.copy_from_slice(&acc[..channels]);
            }
        }
    };

    let run_fused_band = |out_band: &mut [u8], dy0: usize| {
        let band_h = out_band.len() / out_row_bytes;
        if band_h == 0 {
            return;
        }
        // Extra ROW_BATCH slots guarantee writing up to 8 rows at once never overwrites active y_taps.
        let ring_len = max_y_taps.max(1) + ROW_BATCH;
        let mut ring = vec![0.0f32; ring_len * tmp_row_elems];
        let cw_bytes = cw * channels;
        let use_planar8 =
            channels == 3 && (rot_deg == 0 || rot_deg == 90 || rot_deg == 180 || rot_deg == 270);
        let mut r_col = if use_planar8 {
            vec![[0.0f32; ROW_BATCH]; cw]
        } else {
            Vec::new()
        };
        let mut g_col = if use_planar8 {
            vec![[0.0f32; ROW_BATCH]; cw]
        } else {
            Vec::new()
        };
        let mut b_col = if use_planar8 {
            vec![[0.0f32; ROW_BATCH]; cw]
        } else {
            Vec::new()
        };
        let mut gather_buf = if !use_planar8 && rot_deg != 0 {
            vec![0u8; cw_bytes]
        } else {
            Vec::new()
        };

        let last_span = y_table_ref.spans[dy0 + band_h - 1];
        let band_ly_limit = last_span.0 + last_span.1;
        let mut next_ly = y_table_ref.spans[dy0].0;
        let src_stride = sw * channels;

        for by in 0..band_h {
            let dy = dy0 + by;
            let (y_start, y_count, y_woff) = y_table_ref.spans[dy];
            let need_end = y_start + y_count;
            if next_ly < y_start {
                next_ly = y_start;
            }
            if use_planar8 {
                while next_ly < need_end {
                    let b = (band_ly_limit.saturating_sub(next_ly)).clamp(1, ROW_BATCH);
                    if rot_deg == 0 {
                        for r in 0..b {
                            let s_base = ((cy + next_ly + r) * sw + cx) * 3;
                            let s_row = &src[s_base..s_base + cw * 3];
                            for (lx, px) in s_row.chunks_exact(3).enumerate() {
                                r_col[lx][r] = px[0] as f32;
                                g_col[lx][r] = px[1] as f32;
                                b_col[lx][r] = px[2] as f32;
                            }
                        }
                    } else if rot_deg == 90 {
                        // Forward memory scan over sy reads `b` contiguous pixels (up to 24B) per row
                        // and unpacks straight into L2-resident planar [f32; 8] columns.
                        let sx_base = cy + next_ly;
                        let sy_lo = sh - (cx + cw);
                        let sy_hi = sh - cx;
                        let row_b_bytes = b * 3;
                        for sy in sy_lo..sy_hi {
                            let lx = (sh - 1 - sy) - cx;
                            let s_off = sy * src_stride + sx_base * 3;
                            let s_seg = &src[s_off..s_off + row_b_bytes];
                            let rc = &mut r_col[lx];
                            let gc = &mut g_col[lx];
                            let bc = &mut b_col[lx];
                            for (r, px) in s_seg.chunks_exact(3).enumerate() {
                                rc[r] = px[0] as f32;
                                gc[r] = px[1] as f32;
                                bc[r] = px[2] as f32;
                            }
                        }
                    } else if rot_deg == 180 {
                        for r in 0..b {
                            let sy = sh - 1 - (cy + next_ly + r);
                            let sx_lo = sw - (cx + cw);
                            let s_base = (sy * sw + sx_lo) * 3;
                            let s_row = &src[s_base..s_base + cw * 3];
                            for (i, px) in s_row.chunks_exact(3).enumerate() {
                                let lx = cw - 1 - i;
                                r_col[lx][r] = px[0] as f32;
                                g_col[lx][r] = px[1] as f32;
                                b_col[lx][r] = px[2] as f32;
                            }
                        }
                    } else {
                        // rot_deg == 270
                        let sx_min = sw - 1 - (cy + next_ly + b - 1);
                        let row_b_bytes = b * 3;
                        for lx in 0..cw {
                            let sy = cx + lx;
                            let s_off = sy * src_stride + sx_min * 3;
                            let s_seg = &src[s_off..s_off + row_b_bytes];
                            let rc = &mut r_col[lx];
                            let gc = &mut g_col[lx];
                            let bc = &mut b_col[lx];
                            for (r, px) in s_seg.chunks_exact(3).enumerate() {
                                let dst_r = b - 1 - r;
                                rc[dst_r] = px[0] as f32;
                                gc[dst_r] = px[1] as f32;
                                bc[dst_r] = px[2] as f32;
                            }
                        }
                    }

                    // 8-wide contiguous SIMD H-pass (aarch64 NEON FMA / portable auto-vectorized)
                    hpass_planar8_into_ring(
                        x_table_ref,
                        &r_col,
                        &g_col,
                        &b_col,
                        &mut ring,
                        ring_len,
                        tmp_row_elems,
                        next_ly,
                        b,
                    );
                    next_ly += b;
                }
            } else {
                while next_ly < need_end {
                    let slot = next_ly % ring_len;
                    let dst_slice = &mut ring[slot * tmp_row_elems..(slot + 1) * tmp_row_elems];
                    if rot_deg == 0 {
                        let s_base = ((cy + next_ly) * sw + cx) * channels;
                        h_convolve(&src[s_base..s_base + cw_bytes], dst_slice);
                    } else {
                        let ry = cy + next_ly;
                        for lx in 0..cw {
                            let (sx, sy) = map_rot_coord(cx + lx, ry, rot_deg, sw, sh);
                            let off = (sy * sw + sx) * channels;
                            let d = lx * channels;
                            gather_buf[d..d + channels].copy_from_slice(&src[off..off + channels]);
                        }
                        h_convolve(&gather_buf[..cw_bytes], dst_slice);
                    }
                    next_ly += 1;
                }
            }

            let y_weights = &y_table_ref.weights[y_woff..y_woff + y_count];
            let d_row = &mut out_band[by * out_row_bytes..(by + 1) * out_row_bytes];
            vpass_accumulate_and_store(&ring, ring_len, tmp_row_elems, y_start, y_weights, d_row);
        }
    };

    if use_mt {
        let rows_per = dst_h.div_ceil(n_threads);
        let chunk_bytes = rows_per * out_row_bytes;
        std::thread::scope(|s| {
            for (ti, band) in out.chunks_mut(chunk_bytes).enumerate() {
                let dy0 = ti * rows_per;
                s.spawn(move || run_fused_band(band, dy0));
            }
        });
    } else {
        run_fused_band(&mut out, 0);
    }

    out
}

/// Center-aligned bilinear resize (matches Python `resize_bilinear`, used for text mask & subtitle scaling).
pub fn resize_bilinear(
    src: &[u8],
    src_w: usize,
    src_h: usize,
    channels: usize,
    dst_w: usize,
    dst_h: usize,
) -> Vec<u8> {
    if src_w == dst_w && src_h == dst_h {
        return src[..src_w * src_h * channels].to_vec();
    }
    let mut out = vec![0u8; dst_w * dst_h * channels];
    let scale_x = (src_w as f32) / (dst_w as f32);
    let scale_y = (src_h as f32) / (dst_h as f32);
    let max_x = (src_w.saturating_sub(1)) as f32;
    let max_y = (src_h.saturating_sub(1)) as f32;

    for dy in 0..dst_h {
        let yc = (((dy as f32) + 0.5) * scale_y - 0.5).clamp(0.0, max_y);
        let y0 = yc.floor() as usize;
        let y1 = (y0 + 1).min(src_h - 1);
        let wy = yc - (y0 as f32);
        let inv_wy = 1.0 - wy;
        for dx in 0..dst_w {
            let xc = (((dx as f32) + 0.5) * scale_x - 0.5).clamp(0.0, max_x);
            let x0 = xc.floor() as usize;
            let x1 = (x0 + 1).min(src_w - 1);
            let wx = xc - (x0 as f32);
            let inv_wx = 1.0 - wx;
            let o00 = (y0 * src_w + x0) * channels;
            let o10 = (y0 * src_w + x1) * channels;
            let o01 = (y1 * src_w + x0) * channels;
            let o11 = (y1 * src_w + x1) * channels;
            let doff = (dy * dst_w + dx) * channels;
            for c in 0..channels {
                let top = (src[o00 + c] as f32) * inv_wx + (src[o10 + c] as f32) * wx;
                let bot = (src[o01 + c] as f32) * inv_wx + (src[o11 + c] as f32) * wx;
                out[doff + c] = (top * inv_wy + bot * wy)
                    .round_ties_even()
                    .clamp(0.0, 255.0) as u8;
            }
        }
    }
    out
}

/// Full spatial transform: rotate -> crop -> aspect-aware resize (`exact`|`stretch`|`cover`|`contain`).
#[allow(clippy::too_many_arguments)]
pub fn apply_spatial_transform(
    src: &[u8],
    src_w: u32,
    src_h: u32,
    channels: usize,
    rotation_deg: i64,
    crop: Option<[i64; 4]>,
    target_w: u32,
    target_h: u32,
    resize_mode: &str,
    pad_rgb: [u8; 3],
) -> FrehmResult<Vec<u8>> {
    let deg = normalize_rot_deg(rotation_deg)?;
    let (eff_crop, ox, oy, nw, nh) =
        compute_spatial_plan(src_w, src_h, deg, crop, target_w, target_h, resize_mode)?;
    let resized = rotate_crop_resize_lanczos3(src, src_w, src_h, channels, deg, eff_crop, nw, nh);
    let tw = target_w as usize;
    let th = target_h as usize;
    if ox == 0 && oy == 0 && nw == tw && nh == th {
        return Ok(resized);
    }
    let mut canvas = vec![0u8; tw * th * channels];
    for px in canvas.chunks_exact_mut(channels) {
        px[0] = pad_rgb[0];
        px[1] = pad_rgb[1];
        px[2] = pad_rgb[2];
        if channels == 4 {
            px[3] = 255;
        }
    }
    for y in 0..nh {
        let s_off = y * nw * channels;
        let d_off = ((oy + y) * tw + ox) * channels;
        canvas[d_off..d_off + nw * channels]
            .copy_from_slice(&resized[s_off..s_off + nw * channels]);
    }
    Ok(canvas)
}

/// Pure-Rust YUV420p -> RGB24 conversion (4:2:0 block chroma matching libswscale default, reference helper).
pub fn yuv420p_to_rgb24(view: &Yuv420pPlaneView<'_>) -> Vec<u8> {
    let w = view.width as usize;
    let h = view.height as usize;
    let (y_off, y_sc, c_rv, c_gu, c_gv, c_bu) = yuv_coeffs(view.color_matrix, view.full_range);
    let mut out = vec![0u8; w * h * 3];
    for sy in 0..h {
        let y_row = &view.y[sy * view.y_stride..sy * view.y_stride + w];
        let u_row = &view.u[(sy >> 1) * view.u_stride..(sy >> 1) * view.u_stride + (w >> 1)];
        let v_row = &view.v[(sy >> 1) * view.v_stride..(sy >> 1) * view.v_stride + (w >> 1)];
        let d_row = &mut out[sy * w * 3..(sy + 1) * w * 3];
        for (sx, &y_byte) in y_row.iter().enumerate().take(w) {
            let yy = (y_byte as f32 - y_off) * y_sc;
            let du = u_row[sx >> 1] as f32 - 128.0;
            let dv = v_row[sx >> 1] as f32 - 128.0;
            let o = sx * 3;
            d_row[o] = (yy + c_rv * dv).round_ties_even().clamp(0.0, 255.0) as u8;
            d_row[o + 1] = (yy + c_gu * du + c_gv * dv)
                .round_ties_even()
                .clamp(0.0, 255.0) as u8;
            d_row[o + 2] = (yy + c_bu * du).round_ties_even().clamp(0.0, 255.0) as u8;
        }
    }
    out
}

/// Lossy fused-YUV fast H-pass using hardware FMA on aarch64 (only invoked when `exact_pixel_mode == false`).
#[inline(always)]
#[allow(clippy::too_many_arguments)]
fn hpass_planar8_into_ring_fast(
    x_table: &LanczosTable,
    r_col: &[[f32; ROW_BATCH]],
    g_col: &[[f32; ROW_BATCH]],
    b_col: &[[f32; ROW_BATCH]],
    ring: &mut [f32],
    ring_len: usize,
    tmp_row_elems: usize,
    next_ly: usize,
    b: usize,
) {
    #[cfg(target_arch = "aarch64")]
    unsafe {
        use std::arch::aarch64::*;
        let slots: [usize; ROW_BATCH] = std::array::from_fn(|r| (next_ly + r) % ring_len);
        let ring_ptr = ring.as_mut_ptr();
        let row_ptrs: [*mut f32; ROW_BATCH] =
            std::array::from_fn(|r| ring_ptr.add(slots[r] * tmp_row_elems));

        let mut ar_buf = [0.0f32; ROW_BATCH];
        let mut ag_buf = [0.0f32; ROW_BATCH];
        let mut ab_buf = [0.0f32; ROW_BATCH];
        let w_base = x_table.weights.as_ptr();
        let rc_base = r_col.as_ptr();
        let gc_base = g_col.as_ptr();
        let bc_base = b_col.as_ptr();
        for (dx, &(start, count, w_off)) in x_table.spans.iter().enumerate() {
            let wp = w_base.add(w_off);
            let rp = rc_base.add(start);
            let gp = gc_base.add(start);
            let bp = bc_base.add(start);
            let w0 = *wp;
            let sr0 = (*rp).as_ptr();
            let sg0 = (*gp).as_ptr();
            let sb0 = (*bp).as_ptr();
            let mut ar0 = vmulq_n_f32(vld1q_f32(sr0), w0);
            let mut ar1 = vmulq_n_f32(vld1q_f32(sr0.add(4)), w0);
            let mut ag0 = vmulq_n_f32(vld1q_f32(sg0), w0);
            let mut ag1 = vmulq_n_f32(vld1q_f32(sg0.add(4)), w0);
            let mut ab0 = vmulq_n_f32(vld1q_f32(sb0), w0);
            let mut ab1 = vmulq_n_f32(vld1q_f32(sb0.add(4)), w0);
            for k in 1..count {
                let w = *wp.add(k);
                let sr = (*rp.add(k)).as_ptr();
                let sg = (*gp.add(k)).as_ptr();
                let sb = (*bp.add(k)).as_ptr();
                ar0 = vfmaq_n_f32(ar0, vld1q_f32(sr), w);
                ar1 = vfmaq_n_f32(ar1, vld1q_f32(sr.add(4)), w);
                ag0 = vfmaq_n_f32(ag0, vld1q_f32(sg), w);
                ag1 = vfmaq_n_f32(ag1, vld1q_f32(sg.add(4)), w);
                ab0 = vfmaq_n_f32(ab0, vld1q_f32(sb), w);
                ab1 = vfmaq_n_f32(ab1, vld1q_f32(sb.add(4)), w);
            }
            vst1q_f32(ar_buf.as_mut_ptr(), ar0);
            vst1q_f32(ar_buf.as_mut_ptr().add(4), ar1);
            vst1q_f32(ag_buf.as_mut_ptr(), ag0);
            vst1q_f32(ag_buf.as_mut_ptr().add(4), ag1);
            vst1q_f32(ab_buf.as_mut_ptr(), ab0);
            vst1q_f32(ab_buf.as_mut_ptr().add(4), ab1);
            let doff = dx * 3;
            for r in 0..b {
                let dp = row_ptrs[r].add(doff);
                *dp = ar_buf[r];
                *dp.add(1) = ag_buf[r];
                *dp.add(2) = ab_buf[r];
            }
        }
    }

    #[cfg(not(target_arch = "aarch64"))]
    {
        hpass_planar8_into_ring(
            x_table,
            r_col,
            g_col,
            b_col,
            ring,
            ring_len,
            tmp_row_elems,
            next_ly,
            b,
        );
    }
}

/// Lossy fused-YUV fast V-pass using hardware FMA on aarch64 (only invoked when `exact_pixel_mode == false`).
#[inline(always)]
fn vpass_accumulate_and_store_fast(
    ring: &[f32],
    ring_len: usize,
    tmp_row_elems: usize,
    y_start: usize,
    y_weights: &[f32],
    d_row: &mut [u8],
) {
    #[cfg(target_arch = "aarch64")]
    if y_weights.len() <= 64 {
        let yc = y_weights.len();
        unsafe {
            use std::arch::aarch64::*;
            let ring_ptr = ring.as_ptr();
            let mut rptrs = [ring_ptr; 64];
            for (k, slot) in rptrs.iter_mut().enumerate().take(yc) {
                *slot = ring_ptr.add(((y_start + k) % ring_len) * tmp_row_elems);
            }
            let v_zero = vdupq_n_f32(0.0);
            let v_max = vdupq_n_f32(255.0);
            let dst_ptr = d_row.as_mut_ptr();
            let mut i = 0usize;
            while i + 16 <= tmp_row_elems {
                let w0 = y_weights[0];
                let p0 = rptrs[0].add(i);
                let mut a0 = vmulq_n_f32(vld1q_f32(p0), w0);
                let mut a1 = vmulq_n_f32(vld1q_f32(p0.add(4)), w0);
                let mut a2 = vmulq_n_f32(vld1q_f32(p0.add(8)), w0);
                let mut a3 = vmulq_n_f32(vld1q_f32(p0.add(12)), w0);
                let mut k = 1usize;
                while k + 4 <= yc {
                    let wk0 = y_weights[k];
                    let wk1 = y_weights[k + 1];
                    let wk2 = y_weights[k + 2];
                    let wk3 = y_weights[k + 3];
                    let pk0 = rptrs[k].add(i);
                    let pk1 = rptrs[k + 1].add(i);
                    let pk2 = rptrs[k + 2].add(i);
                    let pk3 = rptrs[k + 3].add(i);
                    a0 = vfmaq_n_f32(a0, vld1q_f32(pk0), wk0);
                    a1 = vfmaq_n_f32(a1, vld1q_f32(pk0.add(4)), wk0);
                    a2 = vfmaq_n_f32(a2, vld1q_f32(pk0.add(8)), wk0);
                    a3 = vfmaq_n_f32(a3, vld1q_f32(pk0.add(12)), wk0);

                    a0 = vfmaq_n_f32(a0, vld1q_f32(pk1), wk1);
                    a1 = vfmaq_n_f32(a1, vld1q_f32(pk1.add(4)), wk1);
                    a2 = vfmaq_n_f32(a2, vld1q_f32(pk1.add(8)), wk1);
                    a3 = vfmaq_n_f32(a3, vld1q_f32(pk1.add(12)), wk1);

                    a0 = vfmaq_n_f32(a0, vld1q_f32(pk2), wk2);
                    a1 = vfmaq_n_f32(a1, vld1q_f32(pk2.add(4)), wk2);
                    a2 = vfmaq_n_f32(a2, vld1q_f32(pk2.add(8)), wk2);
                    a3 = vfmaq_n_f32(a3, vld1q_f32(pk2.add(12)), wk2);

                    a0 = vfmaq_n_f32(a0, vld1q_f32(pk3), wk3);
                    a1 = vfmaq_n_f32(a1, vld1q_f32(pk3.add(4)), wk3);
                    a2 = vfmaq_n_f32(a2, vld1q_f32(pk3.add(8)), wk3);
                    a3 = vfmaq_n_f32(a3, vld1q_f32(pk3.add(12)), wk3);
                    k += 4;
                }
                while k < yc {
                    let wk = y_weights[k];
                    let pk = rptrs[k].add(i);
                    a0 = vfmaq_n_f32(a0, vld1q_f32(pk), wk);
                    a1 = vfmaq_n_f32(a1, vld1q_f32(pk.add(4)), wk);
                    a2 = vfmaq_n_f32(a2, vld1q_f32(pk.add(8)), wk);
                    a3 = vfmaq_n_f32(a3, vld1q_f32(pk.add(12)), wk);
                    k += 1;
                }
                let u0 = vcvtq_u32_f32(vminq_f32(vmaxq_f32(vrndnq_f32(a0), v_zero), v_max));
                let u1 = vcvtq_u32_f32(vminq_f32(vmaxq_f32(vrndnq_f32(a1), v_zero), v_max));
                let u2 = vcvtq_u32_f32(vminq_f32(vmaxq_f32(vrndnq_f32(a2), v_zero), v_max));
                let u3 = vcvtq_u32_f32(vminq_f32(vmaxq_f32(vrndnq_f32(a3), v_zero), v_max));
                let h01 = vcombine_u16(vqmovn_u32(u0), vqmovn_u32(u1));
                let h23 = vcombine_u16(vqmovn_u32(u2), vqmovn_u32(u3));
                let bytes = vcombine_u8(vqmovn_u16(h01), vqmovn_u16(h23));
                vst1q_u8(dst_ptr.add(i), bytes);
                i += 16;
            }
            while i < tmp_row_elems {
                let mut v = y_weights[0] * *rptrs[0].add(i);
                for k in 1..yc {
                    v += y_weights[k] * *rptrs[k].add(i);
                }
                *dst_ptr.add(i) = v.round_ties_even().clamp(0.0, 255.0) as u8;
                i += 1;
            }
            return;
        }
    }
    vpass_accumulate_and_store(ring, ring_len, tmp_row_elems, y_start, y_weights, d_row);
}

#[cfg(target_arch = "aarch64")]
#[inline(always)]
unsafe fn neon_load_chroma8_f32(
    c_row: *const u8,
    sx_base: usize,
    reverse: bool,
) -> (
    std::arch::aarch64::float32x4_t,
    std::arch::aarch64::float32x4_t,
) {
    use std::arch::aarch64::*;
    let v128 = vdupq_n_f32(128.0);
    let c0 = sx_base >> 1;
    let expanded = if (sx_base & 1) == 0 {
        let mut raw = [0u8; 8];
        std::ptr::copy_nonoverlapping(c_row.add(c0), raw.as_mut_ptr(), 4);
        let v = vld1_u8(raw.as_ptr());
        vzip1_u8(v, v)
    } else {
        // sx_base odd: positions are c0, c0+1, c0+1, c0+2, c0+2, c0+3, c0+3, c0+4
        let raw = [
            *c_row.add(c0),
            *c_row.add(c0 + 1),
            *c_row.add(c0 + 1),
            *c_row.add(c0 + 2),
            *c_row.add(c0 + 2),
            *c_row.add(c0 + 3),
            *c_row.add(c0 + 3),
            *c_row.add(c0 + 4),
        ];
        vld1_u8(raw.as_ptr())
    };
    let ordered = if reverse {
        vrev64_u8(expanded)
    } else {
        expanded
    };
    let u16v = vmovl_u8(ordered);
    let lo = vsubq_f32(vcvtq_f32_u32(vmovl_u16(vget_low_u16(u16v))), v128);
    let hi = vsubq_f32(vcvtq_f32_u32(vmovl_u16(vget_high_u16(u16v))), v128);
    (lo, hi)
}

#[cfg(target_arch = "aarch64")]
#[inline(always)]
#[allow(clippy::too_many_arguments)]
unsafe fn neon_yuv8_row_to_rgb_cols(
    y_ptr: *const u8,
    reverse: bool,
    v_yoff: std::arch::aarch64::float32x4_t,
    v_ysc: std::arch::aarch64::float32x4_t,
    rv0: std::arch::aarch64::float32x4_t,
    rv1: std::arch::aarch64::float32x4_t,
    guv0: std::arch::aarch64::float32x4_t,
    guv1: std::arch::aarch64::float32x4_t,
    bu0: std::arch::aarch64::float32x4_t,
    bu1: std::arch::aarch64::float32x4_t,
    v_zero: std::arch::aarch64::float32x4_t,
    v_max: std::arch::aarch64::float32x4_t,
    rc_dst: *mut f32,
    gc_dst: *mut f32,
    bc_dst: *mut f32,
) {
    use std::arch::aarch64::*;
    let y8 = vld1_u8(y_ptr);
    let y_ord = if reverse { vrev64_u8(y8) } else { y8 };
    let y16 = vmovl_u8(y_ord);
    let yy0 = vmulq_f32(
        vsubq_f32(vcvtq_f32_u32(vmovl_u16(vget_low_u16(y16))), v_yoff),
        v_ysc,
    );
    let yy1 = vmulq_f32(
        vsubq_f32(vcvtq_f32_u32(vmovl_u16(vget_high_u16(y16))), v_yoff),
        v_ysc,
    );

    vst1q_f32(
        rc_dst,
        vminq_f32(vmaxq_f32(vaddq_f32(yy0, rv0), v_zero), v_max),
    );
    vst1q_f32(
        rc_dst.add(4),
        vminq_f32(vmaxq_f32(vaddq_f32(yy1, rv1), v_zero), v_max),
    );
    vst1q_f32(
        gc_dst,
        vminq_f32(vmaxq_f32(vaddq_f32(yy0, guv0), v_zero), v_max),
    );
    vst1q_f32(
        gc_dst.add(4),
        vminq_f32(vmaxq_f32(vaddq_f32(yy1, guv1), v_zero), v_max),
    );
    vst1q_f32(
        bc_dst,
        vminq_f32(vmaxq_f32(vaddq_f32(yy0, bu0), v_zero), v_max),
    );
    vst1q_f32(
        bc_dst.add(4),
        vminq_f32(vmaxq_f32(vaddq_f32(yy1, bu1), v_zero), v_max),
    );
}

/// Fused pure-Rust YUV420p -> RGB (BT.709/BT.601, TV/PC) -> Rotate(0/90/270) + Crop + Lanczos-3.
/// Only converts pixels inside the cropped source window, eliminating full-frame RGB conversion & copy.
/// Uses persistent worker pool, thread-local scratch buffers, and aarch64 NEON 8-wide YUV->RGB + FMA.
/// Returns `None` if parameters require the general RGB24 path (e.g., rot=180, 1:1 copy, >=3x box).
#[allow(clippy::too_many_arguments)]
pub fn try_apply_spatial_transform_yuv420p(
    view: &Yuv420pPlaneView<'_>,
    rotation_deg: i64,
    crop: Option<[i64; 4]>,
    target_w: u32,
    target_h: u32,
    resize_mode: &str,
    pad_rgb: [u8; 3],
) -> FrehmResult<Option<Vec<u8>>> {
    let deg = normalize_rot_deg(rotation_deg)?;
    if deg != 0 && deg != 90 && deg != 270 {
        return Ok(None);
    }
    let sw = view.width as usize;
    let sh = view.height as usize;
    if (sw & 1) != 0 || (sh & 1) != 0 || sw == 0 || sh == 0 {
        return Ok(None);
    }
    let (eff_crop, ox, oy, dst_w, dst_h) = compute_spatial_plan(
        view.width,
        view.height,
        deg,
        crop,
        target_w,
        target_h,
        resize_mode,
    )?;
    let [cx, cy, cw, ch_h] = eff_crop;
    // Let exact 1:1 copy or >=3x integer box-area use the exact RGB24 fast-paths.
    if (cw == dst_w && ch_h == dst_h)
        || (dst_w > 0
            && dst_h > 0
            && cw % dst_w == 0
            && ch_h % dst_h == 0
            && (cw / dst_w) >= 3
            && (ch_h / dst_h) >= 3)
    {
        return Ok(None);
    }

    let (y_off, y_sc, c_rv, c_gu, c_gv, c_bu) = yuv_coeffs(view.color_matrix, view.full_range);
    let x_table = get_lanczos3_table(cw, dst_w);
    let y_table = get_lanczos3_table(ch_h, dst_h);
    let max_y_taps = y_table.max_taps;
    let tmp_row_elems = dst_w * 3;
    let out_row_bytes = dst_w * 3;
    let x_table_ref = x_table.as_ref();
    let y_table_ref = y_table.as_ref();

    let tw = target_w as usize;
    let th = target_h as usize;
    let direct_out = ox == 0 && oy == 0 && dst_w == tw && dst_h == th;
    let mut resized = if direct_out {
        #[cfg(frehm_has_libav)]
        {
            crate::libav_io::acquire_frame_buf(dst_w * dst_h * 3, false)
        }
        #[cfg(not(frehm_has_libav))]
        {
            vec![0u8; dst_w * dst_h * 3]
        }
    } else {
        vec![0u8; dst_w * dst_h * 3]
    };

    let y_plane = view.y;
    let u_plane = view.u;
    let v_plane = view.v;
    let y_stride = view.y_stride;
    let u_stride = view.u_stride;
    let v_stride = view.v_stride;

    let run_fused_yuv_band = |out_band: &mut [u8], dy0: usize| {
        let band_h = out_band.len() / out_row_bytes;
        if band_h == 0 {
            return;
        }
        let ring_len = max_y_taps.max(1) + ROW_BATCH;
        let ring_elems = ring_len * tmp_row_elems;

        FUSED_SCRATCH.with(|cell| {
            let mut scratch = cell.borrow_mut();
            scratch.ensure(ring_elems, cw);
            let FusedYuvScratch {
                ring,
                r_col,
                g_col,
                b_col,
            } = &mut *scratch;
            let ring_sl = &mut ring[..ring_elems];
            let r_col_sl = &mut r_col[..cw];
            let g_col_sl = &mut g_col[..cw];
            let b_col_sl = &mut b_col[..cw];

            let last_span = y_table_ref.spans[dy0 + band_h - 1];
            let band_ly_limit = last_span.0 + last_span.1;
            let mut next_ly = y_table_ref.spans[dy0].0;

            for by in 0..band_h {
                let dy = dy0 + by;
                let (y_start, y_count, y_woff) = y_table_ref.spans[dy];
                let need_end = y_start + y_count;
                if next_ly < y_start {
                    next_ly = y_start;
                }
                while next_ly < need_end {
                    let b = (band_ly_limit.saturating_sub(next_ly)).clamp(1, ROW_BATCH);
                    if deg == 0 {
                        for r in 0..b {
                            let sy = cy + next_ly + r;
                            let yr = &y_plane[sy * y_stride..];
                            let ur = &u_plane[(sy >> 1) * u_stride..];
                            let vr = &v_plane[(sy >> 1) * v_stride..];
                            for lx in 0..cw {
                                let sx = cx + lx;
                                let yy = (yr[sx] as f32 - y_off) * y_sc;
                                let du = ur[sx >> 1] as f32 - 128.0;
                                let dv = vr[sx >> 1] as f32 - 128.0;
                                r_col_sl[lx][r] = (yy + c_rv * dv).clamp(0.0, 255.0);
                                g_col_sl[lx][r] = (yy + c_gu * du + c_gv * dv).clamp(0.0, 255.0);
                                b_col_sl[lx][r] = (yy + c_bu * du).clamp(0.0, 255.0);
                            }
                        }
                    } else if deg == 90 {
                        let sx_base = cy + next_ly;
                        let sy_lo = sh - (cx + cw);
                        let sy_hi = sh - cx;

                        #[cfg(target_arch = "aarch64")]
                        let handled_neon = if b == ROW_BATCH {
                            unsafe {
                                use std::arch::aarch64::*;
                                let v_yoff = vdupq_n_f32(y_off);
                                let v_ysc = vdupq_n_f32(y_sc);
                                let v_zero = vdupq_n_f32(0.0);
                                let v_max = vdupq_n_f32(255.0);
                                let y_base = y_plane.as_ptr();
                                let u_base = u_plane.as_ptr();
                                let v_base = v_plane.as_ptr();
                                let mut sy = sy_lo;
                                while sy < sy_hi {
                                    let cy_idx = sy >> 1;
                                    let u_row = u_base.add(cy_idx * u_stride);
                                    let v_row = v_base.add(cy_idx * v_stride);
                                    let (du0, du1) = neon_load_chroma8_f32(u_row, sx_base, false);
                                    let (dv0, dv1) = neon_load_chroma8_f32(v_row, sx_base, false);
                                    let rv0 = vmulq_n_f32(dv0, c_rv);
                                    let rv1 = vmulq_n_f32(dv1, c_rv);
                                    let guv0 = vfmaq_n_f32(vmulq_n_f32(du0, c_gu), dv0, c_gv);
                                    let guv1 = vfmaq_n_f32(vmulq_n_f32(du1, c_gu), dv1, c_gv);
                                    let bu0 = vmulq_n_f32(du0, c_bu);
                                    let bu1 = vmulq_n_f32(du1, c_bu);

                                    let lx0 = (sh - 1 - sy) - cx;
                                    neon_yuv8_row_to_rgb_cols(
                                        y_base.add(sy * y_stride + sx_base),
                                        false,
                                        v_yoff,
                                        v_ysc,
                                        rv0,
                                        rv1,
                                        guv0,
                                        guv1,
                                        bu0,
                                        bu1,
                                        v_zero,
                                        v_max,
                                        r_col_sl.get_unchecked_mut(lx0).as_mut_ptr(),
                                        g_col_sl.get_unchecked_mut(lx0).as_mut_ptr(),
                                        b_col_sl.get_unchecked_mut(lx0).as_mut_ptr(),
                                    );
                                    // Reuse chroma row for the paired odd line if within [sy_lo, sy_hi)
                                    if (sy & 1) == 0 && sy + 1 < sy_hi {
                                        let sy1 = sy + 1;
                                        let lx1 = (sh - 1 - sy1) - cx;
                                        neon_yuv8_row_to_rgb_cols(
                                            y_base.add(sy1 * y_stride + sx_base),
                                            false,
                                            v_yoff,
                                            v_ysc,
                                            rv0,
                                            rv1,
                                            guv0,
                                            guv1,
                                            bu0,
                                            bu1,
                                            v_zero,
                                            v_max,
                                            r_col_sl.get_unchecked_mut(lx1).as_mut_ptr(),
                                            g_col_sl.get_unchecked_mut(lx1).as_mut_ptr(),
                                            b_col_sl.get_unchecked_mut(lx1).as_mut_ptr(),
                                        );
                                        sy += 2;
                                    } else {
                                        sy += 1;
                                    }
                                }
                            }
                            true
                        } else {
                            false
                        };
                        #[cfg(not(target_arch = "aarch64"))]
                        let handled_neon = false;

                        if !handled_neon {
                            for sy in sy_lo..sy_hi {
                                let lx = (sh - 1 - sy) - cx;
                                let yr =
                                    &y_plane[sy * y_stride + sx_base..sy * y_stride + sx_base + b];
                                let ur = &u_plane[(sy >> 1) * u_stride..];
                                let vr = &v_plane[(sy >> 1) * v_stride..];
                                let rc = &mut r_col_sl[lx];
                                let gc = &mut g_col_sl[lx];
                                let bc = &mut b_col_sl[lx];
                                for (r, &y_byte) in yr.iter().enumerate().take(b) {
                                    let sx = sx_base + r;
                                    let yy = (y_byte as f32 - y_off) * y_sc;
                                    let du = ur[sx >> 1] as f32 - 128.0;
                                    let dv = vr[sx >> 1] as f32 - 128.0;
                                    rc[r] = (yy + c_rv * dv).clamp(0.0, 255.0);
                                    gc[r] = (yy + c_gu * du + c_gv * dv).clamp(0.0, 255.0);
                                    bc[r] = (yy + c_bu * du).clamp(0.0, 255.0);
                                }
                            }
                        }
                    } else {
                        // deg == 270
                        let sx_min = sw - 1 - (cy + next_ly + b - 1);

                        #[cfg(target_arch = "aarch64")]
                        let handled_neon = if b == ROW_BATCH {
                            unsafe {
                                use std::arch::aarch64::*;
                                let v_yoff = vdupq_n_f32(y_off);
                                let v_ysc = vdupq_n_f32(y_sc);
                                let v_zero = vdupq_n_f32(0.0);
                                let v_max = vdupq_n_f32(255.0);
                                let y_base = y_plane.as_ptr();
                                let u_base = u_plane.as_ptr();
                                let v_base = v_plane.as_ptr();
                                let mut lx = 0usize;
                                while lx < cw {
                                    let sy = cx + lx;
                                    let cy_idx = sy >> 1;
                                    let u_row = u_base.add(cy_idx * u_stride);
                                    let v_row = v_base.add(cy_idx * v_stride);
                                    let (du0, du1) = neon_load_chroma8_f32(u_row, sx_min, true);
                                    let (dv0, dv1) = neon_load_chroma8_f32(v_row, sx_min, true);
                                    let rv0 = vmulq_n_f32(dv0, c_rv);
                                    let rv1 = vmulq_n_f32(dv1, c_rv);
                                    let guv0 = vfmaq_n_f32(vmulq_n_f32(du0, c_gu), dv0, c_gv);
                                    let guv1 = vfmaq_n_f32(vmulq_n_f32(du1, c_gu), dv1, c_gv);
                                    let bu0 = vmulq_n_f32(du0, c_bu);
                                    let bu1 = vmulq_n_f32(du1, c_bu);

                                    neon_yuv8_row_to_rgb_cols(
                                        y_base.add(sy * y_stride + sx_min),
                                        true,
                                        v_yoff,
                                        v_ysc,
                                        rv0,
                                        rv1,
                                        guv0,
                                        guv1,
                                        bu0,
                                        bu1,
                                        v_zero,
                                        v_max,
                                        r_col_sl.get_unchecked_mut(lx).as_mut_ptr(),
                                        g_col_sl.get_unchecked_mut(lx).as_mut_ptr(),
                                        b_col_sl.get_unchecked_mut(lx).as_mut_ptr(),
                                    );
                                    if (sy & 1) == 0 && lx + 1 < cw {
                                        let sy1 = sy + 1;
                                        let lx1 = lx + 1;
                                        neon_yuv8_row_to_rgb_cols(
                                            y_base.add(sy1 * y_stride + sx_min),
                                            true,
                                            v_yoff,
                                            v_ysc,
                                            rv0,
                                            rv1,
                                            guv0,
                                            guv1,
                                            bu0,
                                            bu1,
                                            v_zero,
                                            v_max,
                                            r_col_sl.get_unchecked_mut(lx1).as_mut_ptr(),
                                            g_col_sl.get_unchecked_mut(lx1).as_mut_ptr(),
                                            b_col_sl.get_unchecked_mut(lx1).as_mut_ptr(),
                                        );
                                        lx += 2;
                                    } else {
                                        lx += 1;
                                    }
                                }
                            }
                            true
                        } else {
                            false
                        };
                        #[cfg(not(target_arch = "aarch64"))]
                        let handled_neon = false;

                        if !handled_neon {
                            for lx in 0..cw {
                                let sy = cx + lx;
                                let yr =
                                    &y_plane[sy * y_stride + sx_min..sy * y_stride + sx_min + b];
                                let ur = &u_plane[(sy >> 1) * u_stride..];
                                let vr = &v_plane[(sy >> 1) * v_stride..];
                                let rc = &mut r_col_sl[lx];
                                let gc = &mut g_col_sl[lx];
                                let bc = &mut b_col_sl[lx];
                                for (r, &y_byte) in yr.iter().enumerate().take(b) {
                                    let sx = sx_min + r;
                                    let dr = b - 1 - r;
                                    let yy = (y_byte as f32 - y_off) * y_sc;
                                    let du = ur[sx >> 1] as f32 - 128.0;
                                    let dv = vr[sx >> 1] as f32 - 128.0;
                                    rc[dr] = (yy + c_rv * dv).clamp(0.0, 255.0);
                                    gc[dr] = (yy + c_gu * du + c_gv * dv).clamp(0.0, 255.0);
                                    bc[dr] = (yy + c_bu * du).clamp(0.0, 255.0);
                                }
                            }
                        }
                    }

                    hpass_planar8_into_ring_fast(
                        x_table_ref,
                        r_col_sl,
                        g_col_sl,
                        b_col_sl,
                        ring_sl,
                        ring_len,
                        tmp_row_elems,
                        next_ly,
                        b,
                    );
                    next_ly += b;
                }

                let y_weights = &y_table_ref.weights[y_woff..y_woff + y_count];
                let d_row = &mut out_band[by * out_row_bytes..(by + 1) * out_row_bytes];
                vpass_accumulate_and_store_fast(
                    ring_sl,
                    ring_len,
                    tmp_row_elems,
                    y_start,
                    y_weights,
                    d_row,
                );
            }
        });
    };

    let use_mt = dst_w * dst_h >= 120_000;
    if use_mt {
        let pool = SpatialPool::global();
        let n_threads = pool.n_threads;
        let rows_per = dst_h.div_ceil(n_threads);
        let chunk_bytes = rows_per * out_row_bytes;
        let total_bands = resized.len().div_ceil(chunk_bytes);
        let base_ptr = SendMutPtr(resized.as_mut_ptr());
        let total_len = resized.len();
        pool.run_bands(total_bands, &|ti| {
            let start = ti * chunk_bytes;
            let len = chunk_bytes.min(total_len.saturating_sub(start));
            if len > 0 {
                // SAFETY: `resized` is uniquely owned and outlives `run_bands`; `chunk_bytes > 0`
                // and `run_bands` invokes each `ti` in `0..total_bands` exactly once, so every
                // `[start .. start + len)` range is in-bounds and pairwise non-overlapping.
                let band =
                    unsafe { std::slice::from_raw_parts_mut(base_ptr.as_ptr().add(start), len) };
                run_fused_yuv_band(band, ti * rows_per);
            }
        });
    } else {
        run_fused_yuv_band(&mut resized, 0);
    }

    if direct_out {
        return Ok(Some(resized));
    }
    let mut canvas = vec![0u8; tw * th * 3];
    for px in canvas.chunks_exact_mut(3) {
        px.copy_from_slice(&pad_rgb);
    }
    for y in 0..dst_h {
        let s_off = y * dst_w * 3;
        let d_off = ((oy + y) * tw + ox) * 3;
        canvas[d_off..d_off + dst_w * 3].copy_from_slice(&resized[s_off..s_off + dst_w * 3]);
    }
    Ok(Some(canvas))
}

#[inline(always)]
fn rgb24_to_yuv420p_bt709_tv_scalar_pair(
    row0: &[u8],
    row1: &[u8],
    y_out0: &mut [u8],
    y_out1: &mut [u8],
    u_out: &mut [u8],
    v_out: &mut [u8],
    start_x: usize,
) {
    let width = y_out0.len();
    let mut x = start_x;
    while x + 1 < width {
        let p00 = x * 3;
        let p01 = p00 + 3;
        let r00 = row0[p00] as i32;
        let g00 = row0[p00 + 1] as i32;
        let b00 = row0[p00 + 2] as i32;
        let r01 = row0[p01] as i32;
        let g01 = row0[p01 + 1] as i32;
        let b01 = row0[p01 + 2] as i32;

        let r10 = row1[p00] as i32;
        let g10 = row1[p00 + 1] as i32;
        let b10 = row1[p00 + 2] as i32;
        let r11 = row1[p01] as i32;
        let g11 = row1[p01 + 1] as i32;
        let b11 = row1[p01 + 2] as i32;

        y_out0[x] =
            (((5983 * r00 + 20127 * g00 + 2032 * b00 + 16384) >> 15) + 16).clamp(16, 235) as u8;
        y_out0[x + 1] =
            (((5983 * r01 + 20127 * g01 + 2032 * b01 + 16384) >> 15) + 16).clamp(16, 235) as u8;
        y_out1[x] =
            (((5983 * r10 + 20127 * g10 + 2032 * b10 + 16384) >> 15) + 16).clamp(16, 235) as u8;
        y_out1[x + 1] =
            (((5983 * r11 + 20127 * g11 + 2032 * b11 + 16384) >> 15) + 16).clamp(16, 235) as u8;

        let rm = (r00 + r01 + r10 + r11 + 2) >> 2;
        let gm = (g00 + g01 + g10 + g11 + 2) >> 2;
        let bm = (b00 + b01 + b10 + b11 + 2) >> 2;

        let cx = x >> 1;
        u_out[cx] =
            (((-3298 * rm - 11094 * gm + 14392 * bm + 16384) >> 15) + 128).clamp(16, 240) as u8;
        v_out[cx] =
            (((14392 * rm - 13073 * gm - 1319 * bm + 16384) >> 15) + 128).clamp(16, 240) as u8;
        x += 2;
    }
}

#[cfg(target_arch = "aarch64")]
#[inline(always)]
unsafe fn neon_rgb_row_to_y16(
    r: std::arch::aarch64::uint8x16_t,
    g: std::arch::aarch64::uint8x16_t,
    b: std::arch::aarch64::uint8x16_t,
) -> std::arch::aarch64::uint8x16_t {
    use std::arch::aarch64::*;
    let cy_r = vdup_n_s16(5983);
    let cy_g = vdup_n_s16(20127);
    let cy_b = vdup_n_s16(2032);
    let c16 = vdupq_n_s16(16);
    let cmin = vdupq_n_u8(16);
    let cmax = vdupq_n_u8(235);

    let rl = vreinterpretq_s16_u16(vmovl_u8(vget_low_u8(r)));
    let gl = vreinterpretq_s16_u16(vmovl_u8(vget_low_u8(g)));
    let bl = vreinterpretq_s16_u16(vmovl_u8(vget_low_u8(b)));

    let y0 = vmlal_s16(
        vmlal_s16(vmull_s16(vget_low_s16(rl), cy_r), vget_low_s16(gl), cy_g),
        vget_low_s16(bl),
        cy_b,
    );
    let y1 = vmlal_s16(
        vmlal_s16(vmull_s16(vget_high_s16(rl), cy_r), vget_high_s16(gl), cy_g),
        vget_high_s16(bl),
        cy_b,
    );
    let yl16 = vaddq_s16(
        vcombine_s16(vrshrn_n_s32(y0, 15), vrshrn_n_s32(y1, 15)),
        c16,
    );

    let rh = vreinterpretq_s16_u16(vmovl_u8(vget_high_u8(r)));
    let gh = vreinterpretq_s16_u16(vmovl_u8(vget_high_u8(g)));
    let bh = vreinterpretq_s16_u16(vmovl_u8(vget_high_u8(b)));

    let y2 = vmlal_s16(
        vmlal_s16(vmull_s16(vget_low_s16(rh), cy_r), vget_low_s16(gh), cy_g),
        vget_low_s16(bh),
        cy_b,
    );
    let y3 = vmlal_s16(
        vmlal_s16(vmull_s16(vget_high_s16(rh), cy_r), vget_high_s16(gh), cy_g),
        vget_high_s16(bh),
        cy_b,
    );
    let yh16 = vaddq_s16(
        vcombine_s16(vrshrn_n_s32(y2, 15), vrshrn_n_s32(y3, 15)),
        c16,
    );

    let y8 = vcombine_u8(vqmovun_s16(yl16), vqmovun_s16(yh16));
    vminq_u8(vmaxq_u8(y8, cmin), cmax)
}

#[cfg(target_arch = "aarch64")]
#[inline(always)]
unsafe fn rgb24_to_yuv420p_bt709_tv_neon_pair(
    row0: &[u8],
    row1: &[u8],
    y_out0: &mut [u8],
    y_out1: &mut [u8],
    u_out: &mut [u8],
    v_out: &mut [u8],
    width: usize,
) {
    use std::arch::aarch64::*;
    let cu_r = vdup_n_s16(-3298);
    let cu_g = vdup_n_s16(-11094);
    let cu_b = vdup_n_s16(14392);
    let cv_r = vdup_n_s16(14392);
    let cv_g = vdup_n_s16(-13073);
    let cv_b = vdup_n_s16(-1319);
    let c128 = vdupq_n_s16(128);
    let cmin = vdup_n_u8(16);
    let cmax = vdup_n_u8(240);

    let mut x = 0usize;
    while x + 16 <= width {
        let rgb0 = vld3q_u8(row0.as_ptr().add(x * 3));
        let rgb1 = vld3q_u8(row1.as_ptr().add(x * 3));

        let y0 = neon_rgb_row_to_y16(rgb0.0, rgb0.1, rgb0.2);
        let y1 = neon_rgb_row_to_y16(rgb1.0, rgb1.1, rgb1.2);
        vst1q_u8(y_out0.as_mut_ptr().add(x), y0);
        vst1q_u8(y_out1.as_mut_ptr().add(x), y1);

        let rm = vreinterpretq_s16_u16(vrshrq_n_u16(
            vaddq_u16(vpaddlq_u8(rgb0.0), vpaddlq_u8(rgb1.0)),
            2,
        ));
        let gm = vreinterpretq_s16_u16(vrshrq_n_u16(
            vaddq_u16(vpaddlq_u8(rgb0.1), vpaddlq_u8(rgb1.1)),
            2,
        ));
        let bm = vreinterpretq_s16_u16(vrshrq_n_u16(
            vaddq_u16(vpaddlq_u8(rgb0.2), vpaddlq_u8(rgb1.2)),
            2,
        ));

        let u_lo = vmlal_s16(
            vmlal_s16(vmull_s16(vget_low_s16(rm), cu_r), vget_low_s16(gm), cu_g),
            vget_low_s16(bm),
            cu_b,
        );
        let u_hi = vmlal_s16(
            vmlal_s16(vmull_s16(vget_high_s16(rm), cu_r), vget_high_s16(gm), cu_g),
            vget_high_s16(bm),
            cu_b,
        );
        let u16v = vaddq_s16(
            vcombine_s16(vrshrn_n_s32(u_lo, 15), vrshrn_n_s32(u_hi, 15)),
            c128,
        );
        let u8v = vmin_u8(vmax_u8(vqmovun_s16(u16v), cmin), cmax);
        vst1_u8(u_out.as_mut_ptr().add(x >> 1), u8v);

        let v_lo = vmlal_s16(
            vmlal_s16(vmull_s16(vget_low_s16(rm), cv_r), vget_low_s16(gm), cv_g),
            vget_low_s16(bm),
            cv_b,
        );
        let v_hi = vmlal_s16(
            vmlal_s16(vmull_s16(vget_high_s16(rm), cv_r), vget_high_s16(gm), cv_g),
            vget_high_s16(bm),
            cv_b,
        );
        let v16v = vaddq_s16(
            vcombine_s16(vrshrn_n_s32(v_lo, 15), vrshrn_n_s32(v_hi, 15)),
            c128,
        );
        let v8v = vmin_u8(vmax_u8(vqmovun_s16(v16v), cmin), cmax);
        vst1_u8(v_out.as_mut_ptr().add(x >> 1), v8v);

        x += 16;
    }
    if x < width {
        rgb24_to_yuv420p_bt709_tv_scalar_pair(row0, row1, y_out0, y_out1, u_out, v_out, x);
    }
}

/// Pure-Rust BT.709 limited-range (TV) RGB24 -> YUV420p converter with 2x2 box chroma average
/// and aarch64 NEON acceleration (bit-exact 0-LSB parity with scalar).
pub fn rgb24_to_yuv420p_bt709_tv(rgb: &[u8], width: usize, height: usize, dst: &mut [u8]) {
    debug_assert_eq!(width % 2, 0);
    debug_assert_eq!(height % 2, 0);
    let y_len = width * height;
    let cw = width >> 1;
    let ch = height >> 1;
    let uv_len = cw * ch;
    debug_assert!(rgb.len() >= y_len * 3);
    debug_assert!(dst.len() >= y_len + uv_len * 2);

    let (y_plane, uv_rest) = dst.split_at_mut(y_len);
    let (u_plane, v_plane) = uv_rest.split_at_mut(uv_len);
    let rgb_stride = width * 3;

    for cy in 0..ch {
        let y0 = cy << 1;
        let row0 = &rgb[y0 * rgb_stride..(y0 + 1) * rgb_stride];
        let row1 = &rgb[(y0 + 1) * rgb_stride..(y0 + 2) * rgb_stride];
        let (y_pair_head, _) = y_plane[y0 * width..(y0 + 2) * width].split_at_mut(width * 2);
        let (y_out0, y_out1) = y_pair_head.split_at_mut(width);
        let u_out = &mut u_plane[cy * cw..(cy + 1) * cw];
        let v_out = &mut v_plane[cy * cw..(cy + 1) * cw];

        #[cfg(target_arch = "aarch64")]
        unsafe {
            rgb24_to_yuv420p_bt709_tv_neon_pair(row0, row1, y_out0, y_out1, u_out, v_out, width);
        }
        #[cfg(not(target_arch = "aarch64"))]
        {
            rgb24_to_yuv420p_bt709_tv_scalar_pair(row0, row1, y_out0, y_out1, u_out, v_out, 0);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_exact_4x_box_downscale_psnr_above_50db() {
        // 4K-ratio 4:1 exact box-area test on smooth gradient + pattern
        let sw = 320u32;
        let sh = 180u32;
        let tw = 80usize;
        let th = 45usize;
        let mut src = vec![0u8; (sw * sh * 3) as usize];
        for y in 0..sh as usize {
            for x in 0..sw as usize {
                let off = (y * (sw as usize) + x) * 3;
                src[off] = ((x * 255) / (sw as usize - 1)) as u8;
                src[off + 1] = ((y * 255) / (sh as usize - 1)) as u8;
                src[off + 2] = (((x + y) * 127) / ((sw + sh) as usize)) as u8;
            }
        }
        let out = rotate_crop_resize_lanczos3(
            &src,
            sw,
            sh,
            3,
            0,
            [0, 0, sw as usize, sh as usize],
            tw,
            th,
        );
        assert_eq!(out.len(), tw * th * 3);
        // Check exact center pixel matches analytic 4x4 average
        let mut sum = [0u32; 3];
        for iy in 0..4 {
            for ix in 0..4 {
                let off = ((40 + iy) * (sw as usize) + (80 + ix)) * 3;
                for c in 0..3 {
                    sum[c] += src[off + c] as u32;
                }
            }
        }
        let doff = (10 * tw + 20) * 3;
        for c in 0..3 {
            assert_eq!(out[doff + c], ((sum[c] + 8) / 16) as u8);
        }
    }

    #[test]
    fn test_lanczos3_1080p_to_720p_smooth_zone_high_psnr() {
        let sw = 192u32;
        let sh = 108u32;
        let tw = 128usize;
        let th = 72usize;
        let mut src = vec![0u8; (sw * sh * 3) as usize];
        for y in 0..sh as usize {
            for x in 0..sw as usize {
                let off = (y * (sw as usize) + x) * 3;
                let v = (127.5
                    + 100.0
                        * (2.0 * PI * (x as f64) / 32.0).sin()
                        * (2.0 * PI * (y as f64) / 24.0).cos())
                .round() as u8;
                src[off] = v;
                src[off + 1] = v;
                src[off + 2] = v;
            }
        }
        let out = rotate_crop_resize_lanczos3(
            &src,
            sw,
            sh,
            3,
            0,
            [0, 0, sw as usize, sh as usize],
            tw,
            th,
        );
        let mut mse = 0.0f64;
        let mut cnt = 0usize;
        for y in 4..th - 4 {
            for x in 4..tw - 4 {
                let sx = ((x as f64) + 0.5) * (sw as f64 / tw as f64) - 0.5;
                let sy = ((y as f64) + 0.5) * (sh as f64 / th as f64) - 0.5;
                let expected =
                    127.5 + 100.0 * (2.0 * PI * sx / 32.0).sin() * (2.0 * PI * sy / 24.0).cos();
                let obs = out[(y * tw + x) * 3] as f64;
                mse += (obs - expected) * (obs - expected);
                cnt += 1;
            }
        }
        let psnr = 10.0 * (255.0 * 255.0 / (mse / cnt as f64).max(1e-12)).log10();
        assert!(psnr >= 45.0, "Lanczos-3 PSNR too low: {:.2} dB", psnr);
    }

    #[test]
    fn test_rot90_and_rot270_batched_gather_matches_prerotated_0lsb() {
        let sw = 96usize;
        let sh = 64usize;
        let mut src = vec![0u8; sw * sh * 3];
        for y in 0..sh {
            for x in 0..sw {
                let o = (y * sw + x) * 3;
                src[o] = ((x * 7 + y * 13) & 0xff) as u8;
                src[o + 1] = ((x * 3 + y * 29 + 11) & 0xff) as u8;
                src[o + 2] = ((x * 17 + y * 5 + 37) & 0xff) as u8;
            }
        }
        for &rot in &[90i32, 270i32] {
            let rot_w = sh;
            let rot_h = sw;
            let mut prerot = vec![0u8; rot_w * rot_h * 3];
            for ry in 0..rot_h {
                for rx in 0..rot_w {
                    let (sx, sy) = map_rot_coord(rx, ry, rot, sw, sh);
                    let so = (sy * sw + sx) * 3;
                    let doff = (ry * rot_w + rx) * 3;
                    prerot[doff..doff + 3].copy_from_slice(&src[so..so + 3]);
                }
            }
            let crop = [4usize, 6usize, rot_w - 8, rot_h - 12];
            let got = rotate_crop_resize_lanczos3(&src, sw as u32, sh as u32, 3, rot, crop, 30, 44);
            let ref_out = rotate_crop_resize_lanczos3(
                &prerot,
                rot_w as u32,
                rot_h as u32,
                3,
                0,
                crop,
                30,
                44,
            );
            assert_eq!(got, ref_out, "rot={} must match pre-rotated 0-LSB", rot);
        }
    }

    #[test]
    fn test_all_rotations_odd_crops_and_resize_modes_0lsb() {
        let sw = 80usize;
        let sh = 60usize;
        let mut src = vec![0u8; sw * sh * 3];
        for y in 0..sh {
            for x in 0..sw {
                let o = (y * sw + x) * 3;
                src[o] = ((x * 11 + y * 5 + 17) % 251) as u8;
                src[o + 1] = ((x * 3 + y * 19 + 41) % 247) as u8;
                src[o + 2] = ((x * 23 + y * 7 + 9) % 239) as u8;
            }
        }
        for &rot in &[0i32, 90, 180, 270] {
            let (rot_w, rot_h) = if rot == 90 || rot == 270 {
                (sh, sw)
            } else {
                (sw, sh)
            };
            let mut prerot = vec![0u8; rot_w * rot_h * 3];
            for ry in 0..rot_h {
                for rx in 0..rot_w {
                    let (sx, sy) = map_rot_coord(rx, ry, rot, sw, sh);
                    let so = (sy * sw + sx) * 3;
                    let doff = (ry * rot_w + rx) * 3;
                    prerot[doff..doff + 3].copy_from_slice(&src[so..so + 3]);
                }
            }
            let odd_crop = [5usize, 7usize, rot_w - 11, rot_h - 13];
            let got =
                rotate_crop_resize_lanczos3(&src, sw as u32, sh as u32, 3, rot, odd_crop, 37, 29);
            let ref_out = rotate_crop_resize_lanczos3(
                &prerot,
                rot_w as u32,
                rot_h as u32,
                3,
                0,
                odd_crop,
                37,
                29,
            );
            assert_eq!(
                got, ref_out,
                "rot={} odd_crop must match pre-rotated 0-LSB",
                rot
            );
            for mode in ["exact", "stretch", "cover", "contain"] {
                let a = apply_spatial_transform(
                    &src,
                    sw as u32,
                    sh as u32,
                    3,
                    rot as i64,
                    Some([5, 7, (rot_w - 11) as i64, (rot_h - 13) as i64]),
                    42,
                    34,
                    mode,
                    [10, 20, 30],
                )
                .unwrap();
                let b = apply_spatial_transform(
                    &prerot,
                    rot_w as u32,
                    rot_h as u32,
                    3,
                    0,
                    Some([5, 7, (rot_w - 11) as i64, (rot_h - 13) as i64]),
                    42,
                    34,
                    mode,
                    [10, 20, 30],
                )
                .unwrap();
                assert_eq!(a, b, "rot={} mode={} must match 0-LSB", rot, mode);
            }
        }
    }

    #[test]
    fn test_yuv420p_fused_lanczos3_matches_two_step_rgb24() {
        let w = 160usize;
        let h = 120usize;
        let mut y = vec![0u8; w * h];
        let mut u = vec![0u8; (w / 2) * (h / 2)];
        let mut v = vec![0u8; (w / 2) * (h / 2)];
        for sy in 0..h {
            for sx in 0..w {
                y[sy * w + sx] = (16 + ((sx * 3 + sy * 5) % 220)) as u8;
            }
        }
        for cy in 0..h / 2 {
            for cx in 0..w / 2 {
                u[cy * (w / 2) + cx] = (40 + ((cx * 7 + cy * 3) % 176)) as u8;
                v[cy * (w / 2) + cx] = (48 + ((cx * 5 + cy * 11) % 168)) as u8;
            }
        }
        for cmat in [0i32, 1i32] {
            for full_range in [false, true] {
                let view = Yuv420pPlaneView {
                    y: &y,
                    u: &u,
                    v: &v,
                    y_stride: w,
                    u_stride: w / 2,
                    v_stride: w / 2,
                    width: w as u32,
                    height: h as u32,
                    color_matrix: cmat,
                    full_range,
                };
                let rgb = yuv420p_to_rgb24(&view);
                for rot in [0i64, 90, 270] {
                    let (rw, rh) = if rot == 90 || rot == 270 {
                        (h as i64, w as i64)
                    } else {
                        (w as i64, h as i64)
                    };
                    let odd_crop = Some([7, 9, rw - 16, rh - 18]);
                    let ref_out = apply_spatial_transform(
                        &rgb,
                        w as u32,
                        h as u32,
                        3,
                        rot,
                        odd_crop,
                        64,
                        48,
                        "exact",
                        [0, 0, 0],
                    )
                    .unwrap();
                    let fused = try_apply_spatial_transform_yuv420p(
                        &view,
                        rot,
                        odd_crop,
                        64,
                        48,
                        "exact",
                        [0, 0, 0],
                    )
                    .unwrap()
                    .expect("expected fused YUV420p hit");
                    assert_eq!(ref_out.len(), fused.len());
                    let mut max_diff = 0i32;
                    let mut mse = 0.0f64;
                    for (&a, &b) in ref_out.iter().zip(fused.iter()) {
                        let d = (a as i32 - b as i32).abs();
                        if d > max_diff {
                            max_diff = d;
                        }
                        mse += (d as f64) * (d as f64);
                    }
                    let psnr = if mse == 0.0 {
                        99.0
                    } else {
                        10.0 * (255.0 * 255.0 / (mse / ref_out.len() as f64)).log10()
                    };
                    assert!(
                        max_diff <= 1 && psnr >= 54.0,
                        "cmat={} full={} rot={}: max_diff={} psnr={:.2}",
                        cmat,
                        full_range,
                        rot,
                        max_diff,
                        psnr
                    );
                }
            }
        }
    }

    #[test]
    fn test_rgb24_to_yuv420p_bt709_tv_exact_and_scalar_parity() {
        let w = 70usize; // intentionally non-multiple of 16 to exercise NEON + scalar tail
        let h = 42usize;
        let mut rgb = vec![0u8; w * h * 3];
        for y in 0..h {
            for x in 0..w {
                let off = (y * w + x) * 3;
                rgb[off] = ((x * 255) / (w - 1)) as u8;
                rgb[off + 1] = ((y * 255) / (h - 1)) as u8;
                rgb[off + 2] = ((x * 7 + y * 13) % 256) as u8;
            }
        }
        let mut out = vec![0u8; w * h * 3 / 2];
        rgb24_to_yuv420p_bt709_tv(&rgb, w, h, &mut out);

        // Compare against pure scalar 0-LSB
        let mut ref_out = vec![0u8; w * h * 3 / 2];
        let y_len = w * h;
        let cw = w / 2;
        let ch = h / 2;
        let (ry, ruv) = ref_out.split_at_mut(y_len);
        let (ru, rv) = ruv.split_at_mut(cw * ch);
        for cy in 0..ch {
            let y0 = cy * 2;
            let (yp, _) = ry[y0 * w..(y0 + 2) * w].split_at_mut(w * 2);
            let (yo0, yo1) = yp.split_at_mut(w);
            rgb24_to_yuv420p_bt709_tv_scalar_pair(
                &rgb[y0 * w * 3..(y0 + 1) * w * 3],
                &rgb[(y0 + 1) * w * 3..(y0 + 2) * w * 3],
                yo0,
                yo1,
                &mut ru[cy * cw..(cy + 1) * cw],
                &mut rv[cy * cw..(cy + 1) * cw],
                0,
            );
        }
        assert_eq!(
            out, ref_out,
            "NEON and scalar rgb24->yuv420p must match 0-LSB"
        );

        // Verify BT.709 TV endpoints: black=(16,128,128), white=(235,128,128)
        let mut solid = vec![0u8; 4 * 4 * 3];
        let mut yuv_blk = vec![0u8; 4 * 4 * 3 / 2];
        rgb24_to_yuv420p_bt709_tv(&solid, 4, 4, &mut yuv_blk);
        assert!(yuv_blk[..16].iter().all(|&v| v == 16));
        assert!(yuv_blk[16..].iter().all(|&v| v == 128));

        solid.fill(255);
        let mut yuv_wht = vec![0u8; 4 * 4 * 3 / 2];
        rgb24_to_yuv420p_bt709_tv(&solid, 4, 4, &mut yuv_wht);
        assert!(yuv_wht[..16].iter().all(|&v| v == 235));
        assert!(yuv_wht[16..].iter().all(|&v| v == 128));
    }

    #[test]
    fn test_spatial_pool_runs_every_band_exactly_once() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        let pool = SpatialPool::global();
        for total_bands in [0usize, 1, 2, pool.n_threads, pool.n_threads + 5] {
            let hits: Vec<AtomicUsize> = (0..total_bands).map(|_| AtomicUsize::new(0)).collect();
            pool.run_bands(total_bands, &|ti| {
                hits[ti].fetch_add(1, Ordering::Relaxed);
            });
            for (idx, h) in hits.iter().enumerate() {
                assert_eq!(
                    h.load(Ordering::Relaxed),
                    1,
                    "band {} must run exactly once for total_bands={}",
                    idx,
                    total_bands
                );
            }
        }
    }

    #[cfg(not(panic = "abort"))]
    #[test]
    fn test_spatial_pool_caller_panic_joins_workers_and_remains_reusable() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        let pool = SpatialPool::global();
        let total_bands = pool.n_threads.max(2) + 2;

        // Case 1: panic in band 0 on caller thread; workers must be joined before unwind completes.
        let bg_done = AtomicUsize::new(0);
        let res0 = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            pool.run_bands(total_bands, &|ti| {
                if ti == 0 {
                    std::thread::sleep(std::time::Duration::from_millis(2));
                    panic!("simulated caller band-0 panic");
                }
                std::thread::sleep(std::time::Duration::from_millis(5));
                bg_done.fetch_add(1, Ordering::AcqRel);
            });
        }));
        assert!(res0.is_err(), "band-0 panic must propagate to catch_unwind");
        let expected_bg = pool.n_threads.min(total_bands).saturating_sub(1);
        assert_eq!(
            bg_done.load(Ordering::Acquire),
            expected_bg,
            "all spawned background workers must be joined before unwind exits"
        );

        // Case 2: panic in overflow band on caller thread.
        let overflow_idx = pool.n_threads;
        let bg_done2 = AtomicUsize::new(0);
        let res_ov = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            pool.run_bands(total_bands, &|ti| {
                if ti == overflow_idx {
                    panic!("simulated caller overflow-band panic");
                }
                if ti >= 1 && ti < pool.n_threads {
                    bg_done2.fetch_add(1, Ordering::AcqRel);
                }
            });
        }));
        assert!(res_ov.is_err(), "overflow-band panic must propagate");
        assert_eq!(bg_done2.load(Ordering::Acquire), expected_bg);

        // Reuse check: every band runs exactly once after prior panics.
        let hits: Vec<AtomicUsize> = (0..total_bands).map(|_| AtomicUsize::new(0)).collect();
        pool.run_bands(total_bands, &|ti| {
            hits[ti].fetch_add(1, Ordering::Relaxed);
        });
        assert!(hits.iter().all(|h| h.load(Ordering::Relaxed) == 1));
    }

    #[cfg(not(panic = "abort"))]
    #[test]
    fn test_spatial_pool_worker_panic_terminates_and_remains_reusable() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        let pool = SpatialPool::global();
        let total_bands = pool.n_threads.max(2) + 2;

        // Panic in background worker band 1; must terminate finitely (no deadlock) and remain reusable.
        let res_w = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            pool.run_bands(total_bands, &|ti| {
                if ti == 1 {
                    panic!("simulated background worker panic");
                }
            });
        }));
        assert!(res_w.is_err(), "worker panic must propagate finitely");

        let hits: Vec<AtomicUsize> = (0..total_bands).map(|_| AtomicUsize::new(0)).collect();
        pool.run_bands(total_bands, &|ti| {
            hits[ti].fetch_add(1, Ordering::Relaxed);
        });
        assert!(hits.iter().all(|h| h.load(Ordering::Relaxed) == 1));
    }
}
