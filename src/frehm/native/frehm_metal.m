/*
 * frehm_metal.m — Real macOS Metal GPU compute compositor bridge for Frehm.
 *
 * Compiles MSL shaders directly via Metal.framework runtime compiler and dispatches
 * multi-layer transform + scale + Porter-Duff Source-Over compositing on the actual
 * macOS GPU (Apple Silicon unified memory MTLResourceStorageModeShared).
 *
 * Exposes real GPU execution telemetry (device name, registryID, unified memory,
 * hardware dispatch count, actual MTLCommandBuffer GPUEndTime - GPUStartTime).
 */

#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#include <stdint.h>
#include <string.h>

typedef struct {
    int32_t width;
    int32_t height;
    uint8_t bg_r;
    uint8_t bg_g;
    uint8_t bg_b;
    uint8_t _pad;
} ClearParams;

typedef struct {
    int32_t canvas_w;
    int32_t canvas_h;
    int32_t src_w;
    int32_t src_h;
    int32_t src_channels;
    int32_t rot_deg;
    int32_t crop_x;
    int32_t crop_y;
    int32_t crop_w;
    int32_t crop_h;
    int32_t dst_x;
    int32_t dst_y;
    int32_t dst_w;
    int32_t dst_h;
    int32_t clip_x0;
    int32_t clip_y0;
    int32_t clip_w;
    int32_t clip_h;
    int32_t opacity_u8;
    int32_t exact_box2;
} LayerParams;

typedef struct {
    int32_t width;
    int32_t height;
} PackParams;

typedef struct {
    const uint8_t *src_ptr;
    int32_t src_w;
    int32_t src_h;
    int32_t src_channels;
    int32_t rot_deg;
    int32_t crop_x;
    int32_t crop_y;
    int32_t crop_w;
    int32_t crop_h;
    int32_t dst_x;
    int32_t dst_y;
    int32_t dst_w;
    int32_t dst_h;
    int32_t opacity_u8;
} FrehmMetalLayerDesc;

typedef struct {
    int32_t available;
    int32_t has_unified_memory;
    uint64_t registry_id;
    uint64_t recommended_max_working_set_bytes;
    uint64_t total_dispatches;
    uint64_t total_frames;
    uint64_t total_layers;
    double total_gpu_kernel_ms;
    double last_gpu_kernel_ms;
    char device_name[128];
    char last_error[256];
} FrehmMetalStats;

static id<MTLDevice> g_device = nil;
static id<MTLCommandQueue> g_queue = nil;
static id<MTLComputePipelineState> g_clear_pso = nil;
static id<MTLComputePipelineState> g_layer_pso = nil;
static id<MTLComputePipelineState> g_lanczos_h_pso = nil;
static id<MTLComputePipelineState> g_lanczos_v_pso = nil;
static id<MTLComputePipelineState> g_pack_pso = nil;

static id<MTLBuffer> g_canvas_buf = nil;
static size_t g_canvas_cap = 0;
static id<MTLBuffer> g_out_buf = nil;
static size_t g_out_cap = 0;
static id<MTLBuffer> g_lanczos_tmp_buf = nil;
static size_t g_lanczos_tmp_cap = 0;

/* Reusable per-slot staging buffers for up to 32 layers/frame */
#define MAX_LAYER_SLOTS 32
static id<MTLBuffer> g_layer_bufs[MAX_LAYER_SLOTS];
static size_t g_layer_caps[MAX_LAYER_SLOTS];

static uint64_t g_dispatches = 0;
static uint64_t g_frames = 0;
static uint64_t g_layers = 0;
static double g_total_gpu_ms = 0.0;
static double g_last_gpu_ms = 0.0;
static char g_last_error[256] = {0};
static int g_initialized = 0;

static void set_err(const char *msg) {
    if (!msg) return;
    strncpy(g_last_error, msg, sizeof(g_last_error) - 1);
    g_last_error[sizeof(g_last_error) - 1] = '\0';
}

int frehm_metal_init_with_metallib(const char *metallib_path, const char *msl_source) {
    @autoreleasepool {
        if (g_initialized && g_device != nil && g_clear_pso != nil && g_layer_pso != nil && g_lanczos_h_pso != nil && g_lanczos_v_pso != nil && g_pack_pso != nil) {
            return 0;
        }
        g_last_error[0] = '\0';
        g_device = MTLCreateSystemDefaultDevice();
        if (g_device == nil) {
            set_err("MTLCreateSystemDefaultDevice returned nil");
            return -1;
        }
        g_queue = [g_device newCommandQueue];
        if (g_queue == nil) {
            set_err("Failed to create MTLCommandQueue");
            return -2;
        }

        NSError *err = nil;
        id<MTLLibrary> lib = nil;
        if (metallib_path && metallib_path[0] != '\0') {
            NSString *pathStr = [NSString stringWithUTF8String:metallib_path];
            NSURL *url = [NSURL fileURLWithPath:pathStr];
            lib = [g_device newLibraryWithURL:url error:&err];
        }
        if (lib == nil) {
            if (!msl_source || msl_source[0] == '\0') {
                set_err("Empty MSL shader source and metallib unavailable");
                return -3;
            }
            NSString *srcStr = [NSString stringWithUTF8String:msl_source];
            MTLCompileOptions *opts = [[MTLCompileOptions alloc] init];
            lib = [g_device newLibraryWithSource:srcStr options:opts error:&err];
            if (lib == nil) {
                set_err(err ? [[err localizedDescription] UTF8String] : "MSL compile failed");
                return -4;
            }
        }

        id<MTLFunction> fn_clear = [lib newFunctionWithName:@"frehm_clear_canvas"];
        id<MTLFunction> fn_layer = [lib newFunctionWithName:@"frehm_composite_layer"];
        id<MTLFunction> fn_lh = [lib newFunctionWithName:@"frehm_lanczos_h"];
        id<MTLFunction> fn_lv = [lib newFunctionWithName:@"frehm_lanczos_v_blend"];
        id<MTLFunction> fn_pack = [lib newFunctionWithName:@"frehm_rgba_to_rgb24"];
        if (!fn_clear || !fn_layer || !fn_lh || !fn_lv || !fn_pack) {
            set_err("Missing required Metal kernel function(s)");
            return -5;
        }

        g_clear_pso = [g_device newComputePipelineStateWithFunction:fn_clear error:&err];
        if (!g_clear_pso) {
            set_err(err ? [[err localizedDescription] UTF8String] : "clear PSO failed");
            return -6;
        }
        g_layer_pso = [g_device newComputePipelineStateWithFunction:fn_layer error:&err];
        if (!g_layer_pso) {
            set_err(err ? [[err localizedDescription] UTF8String] : "layer PSO failed");
            return -7;
        }
        g_lanczos_h_pso = [g_device newComputePipelineStateWithFunction:fn_lh error:&err];
        if (!g_lanczos_h_pso) {
            set_err(err ? [[err localizedDescription] UTF8String] : "lanczos_h PSO failed");
            return -9;
        }
        g_lanczos_v_pso = [g_device newComputePipelineStateWithFunction:fn_lv error:&err];
        if (!g_lanczos_v_pso) {
            set_err(err ? [[err localizedDescription] UTF8String] : "lanczos_v PSO failed");
            return -10;
        }
        g_pack_pso = [g_device newComputePipelineStateWithFunction:fn_pack error:&err];
        if (!g_pack_pso) {
            set_err(err ? [[err localizedDescription] UTF8String] : "pack PSO failed");
            return -8;
        }

        g_initialized = 1;
        return 0;
    }
}

int frehm_metal_init(const char *msl_source) {
    return frehm_metal_init_with_metallib(NULL, msl_source);
}

void frehm_metal_get_stats(FrehmMetalStats *out) {
    if (!out) return;
    memset(out, 0, sizeof(*out));
    out->available = (g_initialized && g_device != nil) ? 1 : 0;
    if (g_device != nil) {
        out->has_unified_memory = [g_device hasUnifiedMemory] ? 1 : 0;
        out->registry_id = (uint64_t)[g_device registryID];
        out->recommended_max_working_set_bytes = (uint64_t)[g_device recommendedMaxWorkingSetSize];
        const char *nm = [[g_device name] UTF8String];
        if (nm) {
            strncpy(out->device_name, nm, sizeof(out->device_name) - 1);
        }
    }
    out->total_dispatches = g_dispatches;
    out->total_frames = g_frames;
    out->total_layers = g_layers;
    out->total_gpu_kernel_ms = g_total_gpu_ms;
    out->last_gpu_kernel_ms = g_last_gpu_ms;
    strncpy(out->last_error, g_last_error, sizeof(out->last_error) - 1);
}

void frehm_metal_reset_counters(void) {
    g_dispatches = 0;
    g_frames = 0;
    g_layers = 0;
    g_total_gpu_ms = 0.0;
    g_last_gpu_ms = 0.0;
}

static id<MTLBuffer> ensure_shared_buffer(id<MTLBuffer> __strong *slot, size_t *cap, size_t need) {
    if (*slot != nil && *cap >= need) {
        return *slot;
    }
    size_t alloc_sz = need < 4096u ? 4096u : need;
    *slot = [g_device newBufferWithLength:alloc_sz options:MTLResourceStorageModeShared];
    *cap = (*slot != nil) ? alloc_sz : 0;
    return *slot;
}

static inline int clamp_i(int v, int lo, int hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static void dispatch_2d(id<MTLComputeCommandEncoder> enc, id<MTLComputePipelineState> pso, int w, int h) {
    NSUInteger tw = 16;
    NSUInteger th = 16;
    NSUInteger maxT = [pso maxTotalThreadsPerThreadgroup];
    while (tw * th > maxT && th > 1) {
        th >>= 1;
    }
    MTLSize grid = MTLSizeMake((NSUInteger)w, (NSUInteger)h, 1);
    MTLSize tg = MTLSizeMake(tw, th, 1);
    [enc dispatchThreads:grid threadsPerThreadgroup:tg];
}

int frehm_metal_compose_frame(
    int32_t canvas_w,
    int32_t canvas_h,
    uint8_t bg_r,
    uint8_t bg_g,
    uint8_t bg_b,
    const FrehmMetalLayerDesc *layers,
    int32_t num_layers,
    uint8_t *out_rgb24
) {
    @autoreleasepool {
        if (!g_initialized || !g_device || !g_queue || !out_rgb24 || canvas_w <= 0 || canvas_h <= 0) {
            set_err("Metal not initialized or invalid canvas dimensions");
            return -1;
        }
        size_t canvas_bytes = (size_t)canvas_w * (size_t)canvas_h * 4u;
        size_t out_bytes = (size_t)canvas_w * (size_t)canvas_h * 3u;
        id<MTLBuffer> cbuf = ensure_shared_buffer(&g_canvas_buf, &g_canvas_cap, canvas_bytes);
        id<MTLBuffer> obuf = ensure_shared_buffer(&g_out_buf, &g_out_cap, out_bytes);
        if (!cbuf || !obuf) {
            set_err("Failed to allocate Metal shared canvas buffers");
            return -2;
        }

        id<MTLCommandBuffer> cmd = [g_queue commandBuffer];
        if (!cmd) {
            set_err("Failed to create MTLCommandBuffer");
            return -3;
        }
        id<MTLComputeCommandEncoder> enc = [cmd computeCommandEncoder];
        if (!enc) {
            set_err("Failed to create MTLComputeCommandEncoder");
            return -4;
        }

        uint64_t dispatches_this_frame = 0;

        /* 1. Clear RGBA canvas on GPU (skip when layer 0 is an opaque full-canvas RGB24 cover) */
        int skip_clear = 0;
        if (num_layers >= 1) {
            const FrehmMetalLayerDesc *L0 = &layers[0];
            if (
                L0->src_ptr && L0->src_channels == 3 && L0->opacity_u8 >= 255
                && L0->dst_x <= 0 && L0->dst_y <= 0
                && (L0->dst_x + L0->dst_w) >= canvas_w && (L0->dst_y + L0->dst_h) >= canvas_h
            ) {
                skip_clear = 1;
            }
        }
        if (!skip_clear) {
            ClearParams cp = { canvas_w, canvas_h, bg_r, bg_g, bg_b, 0 };
            [enc setComputePipelineState:g_clear_pso];
            [enc setBuffer:cbuf offset:0 atIndex:0];
            [enc setBytes:&cp length:sizeof(cp) atIndex:1];
            dispatch_2d(enc, g_clear_pso, canvas_w, canvas_h);
            dispatches_this_frame++;
        }

        /* 2. Composite every active layer in z-order on GPU */
        uint64_t layers_done = 0;
        NSMutableArray<id<MTLBuffer>> *extra_bufs = nil;
        [enc setComputePipelineState:g_layer_pso];
        for (int32_t i = 0; i < num_layers; ++i) {
            const FrehmMetalLayerDesc *L = &layers[i];
            if (!L->src_ptr || L->src_w <= 0 || L->src_h <= 0 || L->dst_w <= 0 || L->dst_h <= 0 || L->opacity_u8 <= 0) {
                continue;
            }
            if (L->src_channels != 3 && L->src_channels != 4) {
                continue;
            }
            int clip_x0 = L->dst_x < 0 ? 0 : L->dst_x;
            int clip_y0 = L->dst_y < 0 ? 0 : L->dst_y;
            int clip_x1 = (L->dst_x + L->dst_w) > canvas_w ? canvas_w : (L->dst_x + L->dst_w);
            int clip_y1 = (L->dst_y + L->dst_h) > canvas_h ? canvas_h : (L->dst_y + L->dst_h);
            if (clip_x1 <= clip_x0 || clip_y1 <= clip_y0) {
                continue;
            }

            int rot = ((L->rot_deg % 360) + 360) % 360;
            int rot_w = (rot == 90 || rot == 270) ? L->src_h : L->src_w;
            int rot_h = (rot == 90 || rot == 270) ? L->src_w : L->src_h;
            int cx0 = clamp_i(L->crop_x, 0, rot_w - 1);
            int cy0 = clamp_i(L->crop_y, 0, rot_h - 1);
            int cx1 = clamp_i(cx0 + L->crop_w, cx0 + 1, rot_w);
            int cy1 = clamp_i(cy0 + L->crop_h, cy0 + 1, rot_h);
            int cw = cx1 - cx0;
            int ch_h = cy1 - cy0;
            int exact_box_n = ((cw % L->dst_w) == 0 && (ch_h % L->dst_h) == 0 && (cw / L->dst_w) >= 3 && (ch_h / L->dst_h) >= 3) ? 1 : 0;

            size_t src_bytes = (size_t)L->src_w * (size_t)L->src_h * (size_t)L->src_channels;
            id<MTLBuffer> sbuf = nil;
            if (i < MAX_LAYER_SLOTS) {
                sbuf = ensure_shared_buffer(&g_layer_bufs[i], &g_layer_caps[i], src_bytes);
            } else {
                sbuf = [g_device newBufferWithLength:src_bytes options:MTLResourceStorageModeShared];
                if (!extra_bufs) extra_bufs = [NSMutableArray array];
                if (sbuf) [extra_bufs addObject:sbuf];
            }
            if (!sbuf) {
                [enc endEncoding];
                set_err("Failed to allocate Metal source layer buffer");
                return -5;
            }
            memcpy([sbuf contents], L->src_ptr, src_bytes);

            LayerParams lp = {
                .canvas_w = canvas_w,
                .canvas_h = canvas_h,
                .src_w = L->src_w,
                .src_h = L->src_h,
                .src_channels = L->src_channels,
                .rot_deg = rot,
                .crop_x = cx0,
                .crop_y = cy0,
                .crop_w = cw,
                .crop_h = ch_h,
                .dst_x = L->dst_x,
                .dst_y = L->dst_y,
                .dst_w = L->dst_w,
                .dst_h = L->dst_h,
                .clip_x0 = clip_x0,
                .clip_y0 = clip_y0,
                .clip_w = clip_x1 - clip_x0,
                .clip_h = clip_y1 - clip_y0,
                .opacity_u8 = clamp_i(L->opacity_u8, 0, 255),
                .exact_box2 = exact_box_n,
            };
            if ((cw != L->dst_w || ch_h != L->dst_h) && !exact_box_n) {
                /* 2-pass Separable Lanczos-3 on GPU: O(nx + ny) coalesced memory vs O(nx * ny) 2D loop */
                size_t tmp_bytes = (size_t)ch_h * (size_t)L->dst_w * 4u * sizeof(float);
                id<MTLBuffer> tbuf = ensure_shared_buffer(&g_lanczos_tmp_buf, &g_lanczos_tmp_cap, tmp_bytes);
                if (!tbuf) {
                    [enc endEncoding];
                    set_err("Failed to allocate Metal separable Lanczos temp buffer");
                    return -5;
                }
                [enc setComputePipelineState:g_lanczos_h_pso];
                [enc setBuffer:tbuf offset:0 atIndex:0];
                [enc setBuffer:sbuf offset:0 atIndex:1];
                [enc setBytes:&lp length:sizeof(lp) atIndex:2];
                dispatch_2d(enc, g_lanczos_h_pso, lp.dst_w, lp.crop_h);
                dispatches_this_frame++;

                [enc setComputePipelineState:g_lanczos_v_pso];
                [enc setBuffer:cbuf offset:0 atIndex:0];
                [enc setBuffer:tbuf offset:0 atIndex:1];
                [enc setBytes:&lp length:sizeof(lp) atIndex:2];
                dispatch_2d(enc, g_lanczos_v_pso, lp.clip_w, lp.clip_h);
                dispatches_this_frame++;
            } else {
                [enc setComputePipelineState:g_layer_pso];
                [enc setBuffer:cbuf offset:0 atIndex:0];
                [enc setBuffer:sbuf offset:0 atIndex:1];
                [enc setBytes:&lp length:sizeof(lp) atIndex:2];
                dispatch_2d(enc, g_layer_pso, lp.clip_w, lp.clip_h);
                dispatches_this_frame++;
            }
            layers_done++;
        }

        /* 3. Pack RGBA canvas -> contiguous RGB24 output on GPU */
        PackParams pp = { canvas_w, canvas_h };
        [enc setComputePipelineState:g_pack_pso];
        [enc setBuffer:cbuf offset:0 atIndex:0];
        [enc setBuffer:obuf offset:0 atIndex:1];
        [enc setBytes:&pp length:sizeof(pp) atIndex:2];
        dispatch_2d(enc, g_pack_pso, canvas_w, canvas_h);
        dispatches_this_frame++;

        [enc endEncoding];
        [cmd commit];
        [cmd waitUntilCompleted];

        if ([cmd status] != MTLCommandBufferStatusCompleted) {
            NSError *cerr = [cmd error];
            set_err(cerr ? [[cerr localizedDescription] UTF8String] : "Metal command buffer failed");
            return -6;
        }

        memcpy(out_rgb24, [obuf contents], out_bytes);

        double gpu_ms = 0.0;
        if ([cmd GPUEndTime] > [cmd GPUStartTime]) {
            gpu_ms = ([cmd GPUEndTime] - [cmd GPUStartTime]) * 1000.0;
        }
        g_dispatches += dispatches_this_frame;
        g_frames += 1;
        g_layers += layers_done;
        g_total_gpu_ms += gpu_ms;
        g_last_gpu_ms = gpu_ms;
        return 0;
    }
}
