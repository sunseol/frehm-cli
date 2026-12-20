//! Pure-Rust macOS Metal GPU compute controller calling Metal.framework & libobjc directly.
//! Zero Objective-C `.m` files, zero external Rust crates.
//! Compiles embedded `frehm_metal.metal` once, reuses MTLResourceStorageModeShared buffers,
//! and dispatches `frehm_clear_canvas`, `frehm_composite_layer`, 2-pass `frehm_lanczos_h` +
//! `frehm_lanczos_v_blend`, and `frehm_rgba_to_rgb24` on real Apple GPU hardware.

use crate::error::FrehmResult;
use crate::json::JsonValue;

#[derive(Debug, Clone)]
pub struct MetalLayerOp<'a> {
    pub data: &'a [u8],
    pub src_w: u32,
    pub src_h: u32,
    pub src_channels: usize, // 3 (RGB24) or 4 (RGBA8)
    pub dst_x: i32,
    pub dst_y: i32,
    pub dst_w: u32,
    pub dst_h: u32,
    pub rot_deg: i32,
    pub crop: [usize; 4], // [cx, cy, cw, ch]
    pub opacity: f64,
}

#[derive(Debug, Clone)]
pub struct MetalTelemetry {
    pub available: bool,
    pub device_name: Option<String>,
    pub total_frames: u64,
    pub total_dispatches: u64,
    pub total_gpu_kernel_ms: f64,
}

impl MetalTelemetry {
    pub fn to_json(&self) -> JsonValue {
        JsonValue::Object(vec![
            ("available".into(), JsonValue::Bool(self.available)),
            (
                "device_name".into(),
                match &self.device_name {
                    Some(s) => JsonValue::Str(s.clone()),
                    None => JsonValue::Null,
                },
            ),
            (
                "total_frames".into(),
                JsonValue::Int(self.total_frames as i64),
            ),
            (
                "total_dispatches".into(),
                JsonValue::Int(self.total_dispatches as i64),
            ),
            (
                "total_gpu_kernel_ms".into(),
                JsonValue::Float((self.total_gpu_kernel_ms * 10000.0).round() / 10000.0),
            ),
        ])
    }
}

#[cfg(target_os = "macos")]
mod macos_impl {
    use super::*;
    use crate::error::FrehmError;
    use std::ffi::{CStr, CString};
    use std::os::raw::{c_char, c_void};
    use std::ptr;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::{Mutex, OnceLock};
    use std::time::Instant;

    const METAL_SHADER_SOURCE: &str = include_str!("../assets/frehm_metal.metal");

    #[link(name = "Metal", kind = "framework")]
    extern "C" {
        fn MTLCreateSystemDefaultDevice() -> *mut c_void;
    }

    #[link(name = "Foundation", kind = "framework")]
    extern "C" {}

    #[link(name = "objc")]
    extern "C" {
        fn objc_getClass(name: *const c_char) -> *mut c_void;
        fn sel_registerName(name: *const c_char) -> *mut c_void;
        fn objc_msgSend();
        fn objc_autoreleasePoolPush() -> *mut c_void;
        fn objc_autoreleasePoolPop(pool: *mut c_void);
    }

    #[repr(C)]
    #[derive(Clone, Copy)]
    struct MtlSize {
        width: usize,
        height: usize,
        depth: usize,
    }

    #[repr(C)]
    struct ClearParams {
        width: i32,
        height: i32,
        bg_r: u8,
        bg_g: u8,
        bg_b: u8,
        _pad: u8,
    }

    #[repr(C)]
    struct LayerParams {
        canvas_w: i32,
        canvas_h: i32,
        src_w: i32,
        src_h: i32,
        src_channels: i32,
        rot_deg: i32,
        crop_x: i32,
        crop_y: i32,
        crop_w: i32,
        crop_h: i32,
        dst_x: i32,
        dst_y: i32,
        dst_w: i32,
        dst_h: i32,
        clip_x0: i32,
        clip_y0: i32,
        clip_w: i32,
        clip_h: i32,
        opacity_u8: i32,
        exact_box2: i32,
    }

    #[repr(C)]
    struct PackParams {
        width: i32,
        height: i32,
    }

    unsafe fn sel(name: &str) -> *mut c_void {
        let cs = CString::new(name).unwrap();
        sel_registerName(cs.as_ptr())
    }

    unsafe fn msg0(obj: *mut c_void, s: *mut c_void) -> *mut c_void {
        let f: extern "C" fn(*mut c_void, *mut c_void) -> *mut c_void =
            std::mem::transmute(objc_msgSend as *const ());
        f(obj, s)
    }

    unsafe fn msg0_void(obj: *mut c_void, s: *mut c_void) {
        let f: extern "C" fn(*mut c_void, *mut c_void) =
            std::mem::transmute(objc_msgSend as *const ());
        f(obj, s);
    }

    unsafe fn msg0_usize(obj: *mut c_void, s: *mut c_void) -> usize {
        let f: extern "C" fn(*mut c_void, *mut c_void) -> usize =
            std::mem::transmute(objc_msgSend as *const ());
        f(obj, s)
    }

    unsafe fn msg1_ptr(obj: *mut c_void, s: *mut c_void, a1: *mut c_void) -> *mut c_void {
        let f: extern "C" fn(*mut c_void, *mut c_void, *mut c_void) -> *mut c_void =
            std::mem::transmute(objc_msgSend as *const ());
        f(obj, s, a1)
    }

    unsafe fn msg1_void_ptr(obj: *mut c_void, s: *mut c_void, a1: *mut c_void) {
        let f: extern "C" fn(*mut c_void, *mut c_void, *mut c_void) =
            std::mem::transmute(objc_msgSend as *const ());
        f(obj, s, a1);
    }

    unsafe fn msg_new_buf(
        dev: *mut c_void,
        s: *mut c_void,
        len: usize,
        opts: usize,
    ) -> *mut c_void {
        let f: extern "C" fn(*mut c_void, *mut c_void, usize, usize) -> *mut c_void =
            std::mem::transmute(objc_msgSend as *const ());
        f(dev, s, len, opts)
    }

    unsafe fn msg_new_lib(
        dev: *mut c_void,
        s: *mut c_void,
        src: *mut c_void,
        opts: *mut c_void,
        err: *mut *mut c_void,
    ) -> *mut c_void {
        let f: extern "C" fn(
            *mut c_void,
            *mut c_void,
            *mut c_void,
            *mut c_void,
            *mut *mut c_void,
        ) -> *mut c_void = std::mem::transmute(objc_msgSend as *const ());
        f(dev, s, src, opts, err)
    }

    unsafe fn msg_new_pso(
        dev: *mut c_void,
        s: *mut c_void,
        func: *mut c_void,
        err: *mut *mut c_void,
    ) -> *mut c_void {
        let f: extern "C" fn(
            *mut c_void,
            *mut c_void,
            *mut c_void,
            *mut *mut c_void,
        ) -> *mut c_void = std::mem::transmute(objc_msgSend as *const ());
        f(dev, s, func, err)
    }

    unsafe fn msg_set_buffer(
        enc: *mut c_void,
        s: *mut c_void,
        buf: *mut c_void,
        offset: usize,
        idx: usize,
    ) {
        let f: extern "C" fn(*mut c_void, *mut c_void, *mut c_void, usize, usize) =
            std::mem::transmute(objc_msgSend as *const ());
        f(enc, s, buf, offset, idx);
    }

    unsafe fn msg_set_bytes(
        enc: *mut c_void,
        s: *mut c_void,
        bytes: *const c_void,
        len: usize,
        idx: usize,
    ) {
        let f: extern "C" fn(*mut c_void, *mut c_void, *const c_void, usize, usize) =
            std::mem::transmute(objc_msgSend as *const ());
        f(enc, s, bytes, len, idx);
    }

    unsafe fn msg_dispatch_threads(enc: *mut c_void, s: *mut c_void, grid: MtlSize, tg: MtlSize) {
        let f: extern "C" fn(*mut c_void, *mut c_void, MtlSize, MtlSize) =
            std::mem::transmute(objc_msgSend as *const ());
        f(enc, s, grid, tg);
    }

    unsafe fn nsstring_from_str(s: &str) -> *mut c_void {
        let cls = objc_getClass(c"NSString".as_ptr());
        let sel_utf8 = sel("stringWithUTF8String:");
        let cs = CString::new(s).unwrap();
        let f: extern "C" fn(*mut c_void, *mut c_void, *const c_char) -> *mut c_void =
            std::mem::transmute(objc_msgSend as *const ());
        f(cls, sel_utf8, cs.as_ptr())
    }

    unsafe fn nsstring_to_rust(ns: *mut c_void) -> String {
        if ns.is_null() {
            return String::new();
        }
        let f: extern "C" fn(*mut c_void, *mut c_void) -> *const c_char =
            std::mem::transmute(objc_msgSend as *const ());
        let ptr = f(ns, sel("UTF8String"));
        if ptr.is_null() {
            String::new()
        } else {
            CStr::from_ptr(ptr).to_string_lossy().into_owned()
        }
    }

    struct MetalSelectors {
        new_buf: *mut c_void,
        contents: *mut c_void,
        release: *mut c_void,
        command_buffer: *mut c_void,
        compute_encoder: *mut c_void,
        set_pso: *mut c_void,
        set_buffer: *mut c_void,
        set_bytes: *mut c_void,
        dispatch_threads: *mut c_void,
        end_encoding: *mut c_void,
        commit: *mut c_void,
        wait_completed: *mut c_void,
        status: *mut c_void,
    }

    struct ReusableBuffer {
        ptr: *mut c_void,
        cap: usize,
    }

    impl ReusableBuffer {
        fn empty() -> Self {
            Self {
                ptr: ptr::null_mut(),
                cap: 0,
            }
        }

        unsafe fn ensure(
            &mut self,
            dev: *mut c_void,
            sels: &MetalSelectors,
            need: usize,
        ) -> FrehmResult<*mut c_void> {
            let need = need.max(64);
            if !self.ptr.is_null() && self.cap >= need {
                return Ok(self.ptr);
            }
            if !self.ptr.is_null() {
                msg0_void(self.ptr, sels.release);
                self.ptr = ptr::null_mut();
                self.cap = 0;
            }
            let alloc_sz = need.next_power_of_two().max(need);
            let buf = msg_new_buf(
                dev,
                sels.new_buf,
                alloc_sz,
                0, /* MTLResourceStorageModeShared */
            );
            if buf.is_null() {
                return Err(FrehmError::new(
                    "FREHM_E_GPU_UNAVAILABLE",
                    "Metal buffer allocation failed",
                ));
            }
            self.ptr = buf;
            self.cap = alloc_sz;
            Ok(buf)
        }
    }

    struct MetalContext {
        device: *mut c_void,
        device_name: String,
        queue: *mut c_void,
        pso_clear: *mut c_void,
        pso_composite: *mut c_void,
        pso_lanczos_h: *mut c_void,
        pso_lanczos_v: *mut c_void,
        pso_pack: *mut c_void,
        sels: MetalSelectors,
        canvas_buf: ReusableBuffer,
        out_rgb_buf: ReusableBuffer,
        tmp_lanczos_buf: ReusableBuffer,
        src_bufs: Vec<ReusableBuffer>,
    }

    unsafe impl Send for MetalContext {}

    static TOTAL_FRAMES: AtomicU64 = AtomicU64::new(0);
    static TOTAL_DISPATCHES: AtomicU64 = AtomicU64::new(0);
    static TOTAL_GPU_NS: AtomicU64 = AtomicU64::new(0);
    static METAL_CTX: OnceLock<Option<Mutex<MetalContext>>> = OnceLock::new();

    fn init_metal() -> Option<Mutex<MetalContext>> {
        if std::env::var("FREHM_DISABLE_METAL")
            .map(|v| v == "1")
            .unwrap_or(false)
        {
            return None;
        }
        unsafe {
            let pool = objc_autoreleasePoolPush();
            let dev = MTLCreateSystemDefaultDevice();
            if dev.is_null() {
                objc_autoreleasePoolPop(pool);
                return None;
            }
            let dev_name = nsstring_to_rust(msg0(dev, sel("name")));
            let src_ns = nsstring_from_str(METAL_SHADER_SOURCE);
            let mut err: *mut c_void = ptr::null_mut();
            let lib = msg_new_lib(
                dev,
                sel("newLibraryWithSource:options:error:"),
                src_ns,
                ptr::null_mut(),
                &mut err,
            );
            if lib.is_null() {
                objc_autoreleasePoolPop(pool);
                return None;
            }

            let make_pso = |fname: &str| -> *mut c_void {
                let fn_ns = nsstring_from_str(fname);
                let func = msg1_ptr(lib, sel("newFunctionWithName:"), fn_ns);
                if func.is_null() {
                    return ptr::null_mut();
                }
                let mut e2: *mut c_void = ptr::null_mut();
                let pso = msg_new_pso(
                    dev,
                    sel("newComputePipelineStateWithFunction:error:"),
                    func,
                    &mut e2,
                );
                msg0_void(func, sel("release"));
                pso
            };

            let pso_clear = make_pso("frehm_clear_canvas");
            let pso_composite = make_pso("frehm_composite_layer");
            let pso_lanczos_h = make_pso("frehm_lanczos_h");
            let pso_lanczos_v = make_pso("frehm_lanczos_v_blend");
            let pso_pack = make_pso("frehm_rgba_to_rgb24");
            msg0_void(lib, sel("release"));

            if pso_clear.is_null()
                || pso_composite.is_null()
                || pso_lanczos_h.is_null()
                || pso_lanczos_v.is_null()
                || pso_pack.is_null()
            {
                objc_autoreleasePoolPop(pool);
                return None;
            }

            let queue = msg0(dev, sel("newCommandQueue"));
            if queue.is_null() {
                objc_autoreleasePoolPop(pool);
                return None;
            }

            let sels = MetalSelectors {
                new_buf: sel("newBufferWithLength:options:"),
                contents: sel("contents"),
                release: sel("release"),
                command_buffer: sel("commandBuffer"),
                compute_encoder: sel("computeCommandEncoder"),
                set_pso: sel("setComputePipelineState:"),
                set_buffer: sel("setBuffer:offset:atIndex:"),
                set_bytes: sel("setBytes:length:atIndex:"),
                dispatch_threads: sel("dispatchThreads:threadsPerThreadgroup:"),
                end_encoding: sel("endEncoding"),
                commit: sel("commit"),
                wait_completed: sel("waitUntilCompleted"),
                status: sel("status"),
            };

            objc_autoreleasePoolPop(pool);
            Some(Mutex::new(MetalContext {
                device: dev,
                device_name: dev_name,
                queue,
                pso_clear,
                pso_composite,
                pso_lanczos_h,
                pso_lanczos_v,
                pso_pack,
                sels,
                canvas_buf: ReusableBuffer::empty(),
                out_rgb_buf: ReusableBuffer::empty(),
                tmp_lanczos_buf: ReusableBuffer::empty(),
                src_bufs: Vec::new(),
            }))
        }
    }

    fn get_ctx() -> Option<&'static Mutex<MetalContext>> {
        METAL_CTX.get_or_init(init_metal).as_ref()
    }

    pub fn is_loaded() -> bool {
        METAL_CTX.get().map(|o| o.is_some()).unwrap_or(false)
    }

    pub fn telemetry() -> MetalTelemetry {
        let dev_name = get_ctx().and_then(|m| m.lock().ok().map(|g| g.device_name.clone()));
        MetalTelemetry {
            available: dev_name.is_some(),
            device_name: dev_name,
            total_frames: TOTAL_FRAMES.load(Ordering::Relaxed),
            total_dispatches: TOTAL_DISPATCHES.load(Ordering::Relaxed),
            total_gpu_kernel_ms: (TOTAL_GPU_NS.load(Ordering::Relaxed) as f64) / 1_000_000.0,
        }
    }

    pub fn require_gpu() -> FrehmResult<()> {
        if get_ctx().is_none() {
            return Err(FrehmError::new(
                "FREHM_E_GPU_UNAVAILABLE",
                "macOS Metal GPU backend is unavailable on this device/environment",
            ));
        }
        Ok(())
    }

    pub fn compose_frame(
        width: u32,
        height: u32,
        bg_rgb: [u8; 3],
        layers: &[MetalLayerOp<'_>],
    ) -> FrehmResult<Vec<u8>> {
        let mtx = get_ctx().ok_or_else(|| {
            FrehmError::new(
                "FREHM_E_GPU_UNAVAILABLE",
                "macOS Metal GPU backend unavailable",
            )
        })?;
        let mut ctx = mtx
            .lock()
            .map_err(|_| FrehmError::new("FREHM_E_INTERNAL", "Metal context mutex poisoned"))?;

        let w = width as usize;
        let h = height as usize;
        let canvas_bytes = w * h * 4;
        let out_bytes = w * h * 3;
        let dev = ctx.device;
        let sels = &ctx.sels as *const MetalSelectors;

        unsafe {
            let pool = objc_autoreleasePoolPush();
            let canvas_buf = ctx.canvas_buf.ensure(dev, &*sels, canvas_bytes)?;
            let out_rgb_buf = ctx.out_rgb_buf.ensure(dev, &*sels, out_bytes)?;

            // Ensure per-layer reusable source buffers & upload layer bytes
            while ctx.src_bufs.len() < layers.len() {
                ctx.src_bufs.push(ReusableBuffer::empty());
            }
            let mut max_tmp_bytes = 0usize;
            for (li, layer) in layers.iter().enumerate() {
                let sbuf = ctx.src_bufs[li].ensure(dev, &*sels, layer.data.len())?;
                let dst_ptr = msg0(sbuf, (*sels).contents) as *mut u8;
                ptr::copy_nonoverlapping(layer.data.as_ptr(), dst_ptr, layer.data.len());

                let [_, _, cw, ch_h] = layer.crop;
                let dw = layer.dst_w as usize;
                let dh = layer.dst_h as usize;
                let is_exact_box = cw != dw
                    && ch_h != dh
                    && cw % dw == 0
                    && ch_h % dh == 0
                    && (cw / dw) >= 3
                    && (ch_h / dh) >= 3;
                if (cw != dw || ch_h != dh) && !is_exact_box {
                    let need = ch_h * dw * 16; // float4 per pixel
                    if need > max_tmp_bytes {
                        max_tmp_bytes = need;
                    }
                }
            }
            let tmp_buf = if max_tmp_bytes > 0 {
                Some(ctx.tmp_lanczos_buf.ensure(dev, &*sels, max_tmp_bytes)?)
            } else {
                None
            };

            let cmd_buf = msg0(ctx.queue, (*sels).command_buffer);
            let enc = msg0(cmd_buf, (*sels).compute_encoder);
            if cmd_buf.is_null() || enc.is_null() {
                objc_autoreleasePoolPop(pool);
                return Err(FrehmError::new(
                    "FREHM_E_GPU_UNAVAILABLE",
                    "Failed creating Metal command encoder",
                ));
            }

            let tg16 = MtlSize {
                width: 16,
                height: 16,
                depth: 1,
            };
            let mut dispatches = 0u64;

            // 1. Clear RGBA canvas
            let clear_p = ClearParams {
                width: width as i32,
                height: height as i32,
                bg_r: bg_rgb[0],
                bg_g: bg_rgb[1],
                bg_b: bg_rgb[2],
                _pad: 0,
            };
            msg1_void_ptr(enc, (*sels).set_pso, ctx.pso_clear);
            msg_set_buffer(enc, (*sels).set_buffer, canvas_buf, 0, 0);
            msg_set_bytes(
                enc,
                (*sels).set_bytes,
                &clear_p as *const ClearParams as *const c_void,
                std::mem::size_of::<ClearParams>(),
                1,
            );
            msg_dispatch_threads(
                enc,
                (*sels).dispatch_threads,
                MtlSize {
                    width: w,
                    height: h,
                    depth: 1,
                },
                tg16,
            );
            dispatches += 1;

            // 2. Composite each layer in z-order
            for (li, layer) in layers.iter().enumerate() {
                let op_u8 = (layer.opacity.clamp(0.0, 1.0) * 255.0).round() as i32;
                if op_u8 <= 0 {
                    continue;
                }
                let cx0 = layer.dst_x.max(0);
                let cy0 = layer.dst_y.max(0);
                let cx1 = (layer.dst_x + layer.dst_w as i32).min(width as i32);
                let cy1 = (layer.dst_y + layer.dst_h as i32).min(height as i32);
                if cx1 <= cx0 || cy1 <= cy0 {
                    continue;
                }
                let clip_w = (cx1 - cx0) as usize;
                let clip_h = (cy1 - cy0) as usize;
                let [crop_x, crop_y, crop_w, crop_h] = layer.crop;
                let dw = layer.dst_w as usize;
                let dh = layer.dst_h as usize;
                let is_1to1 = crop_w == dw && crop_h == dh;
                let is_exact_box = !is_1to1
                    && crop_w % dw == 0
                    && crop_h % dh == 0
                    && (crop_w / dw) >= 3
                    && (crop_h / dh) >= 3;

                let lp = LayerParams {
                    canvas_w: width as i32,
                    canvas_h: height as i32,
                    src_w: layer.src_w as i32,
                    src_h: layer.src_h as i32,
                    src_channels: layer.src_channels as i32,
                    rot_deg: layer.rot_deg,
                    crop_x: crop_x as i32,
                    crop_y: crop_y as i32,
                    crop_w: crop_w as i32,
                    crop_h: crop_h as i32,
                    dst_x: layer.dst_x,
                    dst_y: layer.dst_y,
                    dst_w: layer.dst_w as i32,
                    dst_h: layer.dst_h as i32,
                    clip_x0: cx0,
                    clip_y0: cy0,
                    clip_w: clip_w as i32,
                    clip_h: clip_h as i32,
                    opacity_u8: op_u8,
                    exact_box2: if is_exact_box { 1 } else { 0 },
                };
                let sbuf = ctx.src_bufs[li].ptr;

                if is_1to1 || is_exact_box {
                    msg1_void_ptr(enc, (*sels).set_pso, ctx.pso_composite);
                    msg_set_buffer(enc, (*sels).set_buffer, canvas_buf, 0, 0);
                    msg_set_buffer(enc, (*sels).set_buffer, sbuf, 0, 1);
                    msg_set_bytes(
                        enc,
                        (*sels).set_bytes,
                        &lp as *const LayerParams as *const c_void,
                        std::mem::size_of::<LayerParams>(),
                        2,
                    );
                    msg_dispatch_threads(
                        enc,
                        (*sels).dispatch_threads,
                        MtlSize {
                            width: clip_w,
                            height: clip_h,
                            depth: 1,
                        },
                        tg16,
                    );
                    dispatches += 1;
                } else {
                    let tb = tmp_buf.unwrap();
                    // Pass 1: horizontal Lanczos-3
                    msg1_void_ptr(enc, (*sels).set_pso, ctx.pso_lanczos_h);
                    msg_set_buffer(enc, (*sels).set_buffer, tb, 0, 0);
                    msg_set_buffer(enc, (*sels).set_buffer, sbuf, 0, 1);
                    msg_set_bytes(
                        enc,
                        (*sels).set_bytes,
                        &lp as *const LayerParams as *const c_void,
                        std::mem::size_of::<LayerParams>(),
                        2,
                    );
                    msg_dispatch_threads(
                        enc,
                        (*sels).dispatch_threads,
                        MtlSize {
                            width: dw,
                            height: crop_h,
                            depth: 1,
                        },
                        tg16,
                    );
                    // Pass 2: vertical Lanczos-3 + blend
                    msg1_void_ptr(enc, (*sels).set_pso, ctx.pso_lanczos_v);
                    msg_set_buffer(enc, (*sels).set_buffer, canvas_buf, 0, 0);
                    msg_set_buffer(enc, (*sels).set_buffer, tb, 0, 1);
                    msg_set_bytes(
                        enc,
                        (*sels).set_bytes,
                        &lp as *const LayerParams as *const c_void,
                        std::mem::size_of::<LayerParams>(),
                        2,
                    );
                    msg_dispatch_threads(
                        enc,
                        (*sels).dispatch_threads,
                        MtlSize {
                            width: clip_w,
                            height: clip_h,
                            depth: 1,
                        },
                        tg16,
                    );
                    dispatches += 2;
                }
            }

            // 3. Pack RGBA -> RGB24
            let pack_p = PackParams {
                width: width as i32,
                height: height as i32,
            };
            msg1_void_ptr(enc, (*sels).set_pso, ctx.pso_pack);
            msg_set_buffer(enc, (*sels).set_buffer, canvas_buf, 0, 0);
            msg_set_buffer(enc, (*sels).set_buffer, out_rgb_buf, 0, 1);
            msg_set_bytes(
                enc,
                (*sels).set_bytes,
                &pack_p as *const PackParams as *const c_void,
                std::mem::size_of::<PackParams>(),
                2,
            );
            msg_dispatch_threads(
                enc,
                (*sels).dispatch_threads,
                MtlSize {
                    width: w,
                    height: h,
                    depth: 1,
                },
                tg16,
            );
            dispatches += 1;

            msg0_void(enc, (*sels).end_encoding);
            let t0 = Instant::now();
            msg0_void(cmd_buf, (*sels).commit);
            msg0_void(cmd_buf, (*sels).wait_completed);
            let gpu_ns = t0.elapsed().as_nanos() as u64;
            let status = msg0_usize(cmd_buf, (*sels).status);

            let mut out = vec![0u8; out_bytes];
            if status == 4
            /* MTLCommandBufferStatusCompleted */
            {
                let src_ptr = msg0(out_rgb_buf, (*sels).contents) as *const u8;
                ptr::copy_nonoverlapping(src_ptr, out.as_mut_ptr(), out_bytes);
            }
            objc_autoreleasePoolPop(pool);

            if status != 4 {
                return Err(FrehmError::new(
                    "FREHM_E_GPU_UNAVAILABLE",
                    format!("Metal command buffer failed with status={}", status),
                ));
            }

            TOTAL_FRAMES.fetch_add(1, Ordering::Relaxed);
            TOTAL_DISPATCHES.fetch_add(dispatches, Ordering::Relaxed);
            TOTAL_GPU_NS.fetch_add(gpu_ns, Ordering::Relaxed);
            Ok(out)
        }
    }
}

#[cfg(not(target_os = "macos"))]
mod non_macos_impl {
    use super::*;
    use crate::error::FrehmError;

    pub fn is_loaded() -> bool {
        false
    }

    pub fn telemetry() -> MetalTelemetry {
        MetalTelemetry {
            available: false,
            device_name: None,
            total_frames: 0,
            total_dispatches: 0,
            total_gpu_kernel_ms: 0.0,
        }
    }

    pub fn require_gpu() -> FrehmResult<()> {
        Err(FrehmError::new(
            "FREHM_E_GPU_UNAVAILABLE",
            "macOS Metal GPU backend is not available on this OS",
        ))
    }

    pub fn compose_frame(
        _width: u32,
        _height: u32,
        _bg_rgb: [u8; 3],
        _layers: &[MetalLayerOp<'_>],
    ) -> FrehmResult<Vec<u8>> {
        require_gpu()?;
        unreachable!()
    }
}

#[cfg(target_os = "macos")]
pub use macos_impl::{
    compose_frame as metal_compose_frame, is_loaded as metal_is_loaded,
    require_gpu as require_metal_gpu, telemetry as metal_gpu_info,
};

#[cfg(not(target_os = "macos"))]
pub use non_macos_impl::{
    compose_frame as metal_compose_frame, is_loaded as metal_is_loaded,
    require_gpu as require_metal_gpu, telemetry as metal_gpu_info,
};

#[cfg(all(test, target_os = "macos"))]
mod tests {
    use super::*;
    use crate::compositor::blend_onto_rgb24;

    #[test]
    fn test_metal_gpu_clear_and_rgba_composite_matches_cpu_0lsb() {
        let info = metal_gpu_info();
        assert!(
            info.available,
            "Expected real macOS Metal GPU to be available"
        );
        assert!(info.device_name.as_deref().unwrap_or("").len() > 2);

        let w = 64u32;
        let h = 48u32;
        let bg = [20u8, 40, 60];
        let mut rgba = vec![0u8; 20 * 16 * 4];
        for px in rgba.chunks_exact_mut(4) {
            px.copy_from_slice(&[200, 100, 50, 128]);
        }
        let op = MetalLayerOp {
            data: &rgba,
            src_w: 20,
            src_h: 16,
            src_channels: 4,
            dst_x: 10,
            dst_y: 8,
            dst_w: 20,
            dst_h: 16,
            rot_deg: 0,
            crop: [0, 0, 20, 16],
            opacity: 0.75,
        };
        let gpu_out = metal_compose_frame(w, h, bg, &[op]).unwrap();

        let mut cpu_out = vec![0u8; (w * h * 3) as usize];
        for px in cpu_out.chunks_exact_mut(3) {
            px.copy_from_slice(&bg);
        }
        blend_onto_rgb24(
            &mut cpu_out,
            w as i32,
            h as i32,
            &rgba,
            20,
            16,
            4,
            10,
            8,
            0.75,
        );
        assert_eq!(gpu_out, cpu_out, "Metal GPU output must match CPU 0-LSB!");

        let after = metal_gpu_info();
        assert!(after.total_frames >= 1 && after.total_dispatches >= 3);
    }
}
