/*
 * frehm_native.c — Portable C11 + POSIX pthread native CPU core for Frehm.
 *
 * Implements:
 *   1. Fused single-pass rotate (0/90/180/270) + crop + bilinear / 2x-box-downscale
 *      directly on uint8 RGB24 or RGBA buffers with zero intermediate allocations.
 *   2. In-place integer Porter-Duff Source-Over RGBA-onto-RGB24 and RGB-onto-RGB24 blenders.
 *
 * Zero external library dependencies (standard C11 + pthreads only).
 */

#include <math.h>
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define MAX_THREADS 16

static inline int clamp_int(int v, int lo, int hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static inline void map_rotated_coord(
    int rx, int ry, int rot_deg, int src_w, int src_h, int *sx, int *sy
) {
    if (rot_deg == 0) {
        *sx = rx;
        *sy = ry;
    } else if (rot_deg == 90) {
        /* 90 deg CW: rotated (rx, ry) -> src (ry, src_h - 1 - rx) */
        *sx = ry;
        *sy = src_h - 1 - rx;
    } else if (rot_deg == 180) {
        *sx = src_w - 1 - rx;
        *sy = src_h - 1 - ry;
    } else {
        /* 270 deg CW: rotated (rx, ry) -> src (src_w - 1 - ry, rx) */
        *sx = src_w - 1 - ry;
        *sy = rx;
    }
}

typedef struct {
    const uint8_t *src;
    int src_w;
    int src_h;
    int channels;
    int rot_deg;
    int crop_x;
    int crop_y;
    int crop_w;
    int crop_h;
    uint8_t *dst;
    int dst_w;
    int dst_h;
    int y_start;
    int y_end;
    int exact_box2;
    int exact_1to1;
    const int *x0_lut;
    const int *x1_lut;
    const uint16_t *wx_lut; /* Q12 [0..4096] */
} TransformTask;

static void *transform_worker(void *arg) {
    const TransformTask *t = (const TransformTask *)arg;
    const uint8_t *src = t->src;
    uint8_t *dst = t->dst;
    const int sw = t->src_w;
    const int sh = t->src_h;
    const int ch = t->channels;
    const int rot = t->rot_deg;
    const int cx = t->crop_x;
    const int cy = t->crop_y;
    const int cw = t->crop_w;
    const int ch_h = t->crop_h;
    const int dw = t->dst_w;
    const int dh = t->dst_h;
    const size_t src_stride = (size_t)sw * (size_t)ch;
    const size_t dst_stride = (size_t)dw * (size_t)ch;

    if (t->exact_1to1) {
        if (rot == 0) {
            const size_t row_bytes = (size_t)dw * (size_t)ch;
            for (int dy = t->y_start; dy < t->y_end; ++dy) {
                const uint8_t *sp = src + (size_t)(cy + dy) * src_stride + (size_t)cx * (size_t)ch;
                uint8_t *dp = dst + (size_t)dy * dst_stride;
                memcpy(dp, sp, row_bytes);
            }
            return NULL;
        }
        for (int dy = t->y_start; dy < t->y_end; ++dy) {
            uint8_t *dp = dst + (size_t)dy * dst_stride;
            const int ry = cy + dy;
            for (int dx = 0; dx < dw; ++dx) {
                int sx, sy;
                map_rotated_coord(cx + dx, ry, rot, sw, sh, &sx, &sy);
                const uint8_t *sp = src + (size_t)sy * src_stride + (size_t)sx * (size_t)ch;
                for (int c = 0; c < ch; ++c) {
                    dp[(size_t)dx * (size_t)ch + c] = sp[c];
                }
            }
        }
        return NULL;
    }

    if (t->exact_box2) {
        /* Exact 2x2 integer box average matching spatial.py: (p00+p01+p10+p11+2)>>2 */
        if (rot == 0) {
            for (int dy = t->y_start; dy < t->y_end; ++dy) {
                const int sy0 = cy + dy * 2;
                const uint8_t *r0 = src + (size_t)sy0 * src_stride + (size_t)cx * (size_t)ch;
                const uint8_t *r1 = r0 + src_stride;
                uint8_t *dp = dst + (size_t)dy * dst_stride;
                for (int dx = 0; dx < dw; ++dx) {
                    const size_t off0 = (size_t)(dx * 2) * (size_t)ch;
                    const size_t off1 = off0 + (size_t)ch;
                    for (int c = 0; c < ch; ++c) {
                        uint32_t s = (uint32_t)r0[off0 + c] + (uint32_t)r0[off1 + c] +
                                     (uint32_t)r1[off0 + c] + (uint32_t)r1[off1 + c] + 2u;
                        dp[(size_t)dx * (size_t)ch + c] = (uint8_t)(s >> 2);
                    }
                }
            }
            return NULL;
        }
        if (rot == 90) {
            /* For rot=90 CW: (rx, ry) -> src_x = ry, src_y = sh - 1 - rx.
             * A 2x2 block at (rx0..rx0+1, ry0..ry0+1) maps to src cols (ry0, ry0+1) and src rows (sh-1-rx0, sh-2-rx0). */
            for (int dy = t->y_start; dy < t->y_end; ++dy) {
                const int sx0 = cy + dy * 2;
                const int sx1 = sx0 + 1;
                uint8_t *dp = dst + (size_t)dy * dst_stride;
                for (int dx = 0; dx < dw; ++dx) {
                    const int sy0 = sh - 1 - (cx + dx * 2);
                    const int sy1 = sy0 - 1;
                    const uint8_t *p00 = src + (size_t)sy0 * src_stride + (size_t)sx0 * (size_t)ch;
                    const uint8_t *p01 = src + (size_t)sy0 * src_stride + (size_t)sx1 * (size_t)ch;
                    const uint8_t *p10 = src + (size_t)sy1 * src_stride + (size_t)sx0 * (size_t)ch;
                    const uint8_t *p11 = src + (size_t)sy1 * src_stride + (size_t)sx1 * (size_t)ch;
                    uint8_t *outp = dp + (size_t)dx * (size_t)ch;
                    if (ch == 3) {
                        outp[0] = (uint8_t)(((uint32_t)p00[0] + p01[0] + p10[0] + p11[0] + 2u) >> 2);
                        outp[1] = (uint8_t)(((uint32_t)p00[1] + p01[1] + p10[1] + p11[1] + 2u) >> 2);
                        outp[2] = (uint8_t)(((uint32_t)p00[2] + p01[2] + p10[2] + p11[2] + 2u) >> 2);
                    } else {
                        for (int c = 0; c < ch; ++c) {
                            outp[c] = (uint8_t)(((uint32_t)p00[c] + p01[c] + p10[c] + p11[c] + 2u) >> 2);
                        }
                    }
                }
            }
            return NULL;
        }
        /* General rotated 2x2 box average (180 or 270) */
        for (int dy = t->y_start; dy < t->y_end; ++dy) {
            const int ry0 = cy + dy * 2;
            uint8_t *dp = dst + (size_t)dy * dst_stride;
            for (int dx = 0; dx < dw; ++dx) {
                const int rx0 = cx + dx * 2;
                int x00, y00, x01, y01, x10, y10, x11, y11;
                map_rotated_coord(rx0, ry0, rot, sw, sh, &x00, &y00);
                map_rotated_coord(rx0 + 1, ry0, rot, sw, sh, &x01, &y01);
                map_rotated_coord(rx0, ry0 + 1, rot, sw, sh, &x10, &y10);
                map_rotated_coord(rx0 + 1, ry0 + 1, rot, sw, sh, &x11, &y11);
                const uint8_t *p00 = src + (size_t)y00 * src_stride + (size_t)x00 * (size_t)ch;
                const uint8_t *p01 = src + (size_t)y01 * src_stride + (size_t)x01 * (size_t)ch;
                const uint8_t *p10 = src + (size_t)y10 * src_stride + (size_t)x10 * (size_t)ch;
                const uint8_t *p11 = src + (size_t)y11 * src_stride + (size_t)x11 * (size_t)ch;
                for (int c = 0; c < ch; ++c) {
                    dp[(size_t)dx * (size_t)ch + c] =
                        (uint8_t)(((uint32_t)p00[c] + p01[c] + p10[c] + p11[c] + 2u) >> 2);
                }
            }
        }
        return NULL;
    }

    /* General center-aligned bilinear transform using Q12 fixed-point weights (zero float inner loop) */
    const double scale_y = (double)ch_h / (double)dh;
    const int *x0_lut = t->x0_lut;
    const int *x1_lut = t->x1_lut;
    const uint16_t *wx_lut = t->wx_lut;

    for (int dy = t->y_start; dy < t->y_end; ++dy) {
        double fy = ((double)dy + 0.5) * scale_y - 0.5;
        if (fy < 0.0) fy = 0.0;
        if (fy > (double)(ch_h - 1)) fy = (double)(ch_h - 1);
        int ly0 = (int)floor(fy);
        int ly1 = ly0 + 1 < ch_h ? ly0 + 1 : ch_h - 1;
        uint32_t wy1 = (uint32_t)llround((fy - (double)ly0) * 4096.0);
        if (wy1 > 4096u) wy1 = 4096u;
        uint32_t wy0 = 4096u - wy1;
        uint8_t *dp = dst + (size_t)dy * dst_stride;

        if (rot == 0) {
            const uint8_t *row0 = src + (size_t)(cy + ly0) * src_stride;
            const uint8_t *row1 = src + (size_t)(cy + ly1) * src_stride;
            for (int dx = 0; dx < dw; ++dx) {
                const int sx0 = cx + x0_lut[dx];
                const int sx1 = cx + x1_lut[dx];
                const uint32_t wx1 = wx_lut[dx];
                const uint32_t wx0 = 4096u - wx1;
                const uint8_t *p00 = row0 + (size_t)sx0 * (size_t)ch;
                const uint8_t *p01 = row0 + (size_t)sx1 * (size_t)ch;
                const uint8_t *p10 = row1 + (size_t)sx0 * (size_t)ch;
                const uint8_t *p11 = row1 + (size_t)sx1 * (size_t)ch;
                uint8_t *outp = dp + (size_t)dx * (size_t)ch;
                for (int c = 0; c < ch; ++c) {
                    uint32_t top = (uint32_t)p00[c] * wx0 + (uint32_t)p01[c] * wx1;
                    uint32_t bot = (uint32_t)p10[c] * wx0 + (uint32_t)p11[c] * wx1;
                    uint64_t val = ((uint64_t)top * wy0 + (uint64_t)bot * wy1 + (1ULL << 23)) >> 24;
                    outp[c] = (uint8_t)(val > 255u ? 255u : val);
                }
            }
        } else {
            const int ry0 = cy + ly0;
            const int ry1 = cy + ly1;
            for (int dx = 0; dx < dw; ++dx) {
                const int rx0 = cx + x0_lut[dx];
                const int rx1 = cx + x1_lut[dx];
                const uint32_t wx1 = wx_lut[dx];
                const uint32_t wx0 = 4096u - wx1;
                int x00, y00, x01, y01, x10, y10, x11, y11;
                map_rotated_coord(rx0, ry0, rot, sw, sh, &x00, &y00);
                map_rotated_coord(rx1, ry0, rot, sw, sh, &x01, &y01);
                map_rotated_coord(rx0, ry1, rot, sw, sh, &x10, &y10);
                map_rotated_coord(rx1, ry1, rot, sw, sh, &x11, &y11);
                const uint8_t *p00 = src + (size_t)y00 * src_stride + (size_t)x00 * (size_t)ch;
                const uint8_t *p01 = src + (size_t)y01 * src_stride + (size_t)x01 * (size_t)ch;
                const uint8_t *p10 = src + (size_t)y10 * src_stride + (size_t)x10 * (size_t)ch;
                const uint8_t *p11 = src + (size_t)y11 * src_stride + (size_t)x11 * (size_t)ch;
                uint8_t *outp = dp + (size_t)dx * (size_t)ch;
                for (int c = 0; c < ch; ++c) {
                    uint32_t top = (uint32_t)p00[c] * wx0 + (uint32_t)p01[c] * wx1;
                    uint32_t bot = (uint32_t)p10[c] * wx0 + (uint32_t)p11[c] * wx1;
                    uint64_t val = ((uint64_t)top * wy0 + (uint64_t)bot * wy1 + (1ULL << 23)) >> 24;
                    outp[c] = (uint8_t)(val > 255u ? 255u : val);
                }
            }
        }
    }
    return NULL;
}

int frehm_rotate_crop_resize_u8(
    const uint8_t *src,
    int src_w,
    int src_h,
    int channels,
    int rot_deg,
    int crop_x,
    int crop_y,
    int crop_w,
    int crop_h,
    uint8_t *dst,
    int dst_w,
    int dst_h,
    int num_threads
) {
    if (!src || !dst || src_w <= 0 || src_h <= 0 || dst_w <= 0 || dst_h <= 0 || (channels != 3 && channels != 4)) {
        return -1;
    }
    int rot = ((rot_deg % 360) + 360) % 360;
    if (rot != 0 && rot != 90 && rot != 180 && rot != 270) {
        return -2;
    }
    int rot_w = (rot == 90 || rot == 270) ? src_h : src_w;
    int rot_h = (rot == 90 || rot == 270) ? src_w : src_h;

    int cx0 = clamp_int(crop_x, 0, rot_w - 1);
    int cy0 = clamp_int(crop_y, 0, rot_h - 1);
    int cx1 = clamp_int(cx0 + crop_w, cx0 + 1, rot_w);
    int cy1 = clamp_int(cy0 + crop_h, cy0 + 1, rot_h);
    int cw = cx1 - cx0;
    int ch_h = cy1 - cy0;

    int exact_1to1 = (cw == dst_w && ch_h == dst_h) ? 1 : 0;
    int exact_box2 = (!exact_1to1 && cw == dst_w * 2 && ch_h == dst_h * 2) ? 1 : 0;

    int *x0_lut = NULL;
    int *x1_lut = NULL;
    uint16_t *wx_lut = NULL;
    if (!exact_1to1 && !exact_box2) {
        x0_lut = (int *)malloc((size_t)dst_w * sizeof(int));
        x1_lut = (int *)malloc((size_t)dst_w * sizeof(int));
        wx_lut = (uint16_t *)malloc((size_t)dst_w * sizeof(uint16_t));
        if (!x0_lut || !x1_lut || !wx_lut) {
            free(x0_lut);
            free(x1_lut);
            free(wx_lut);
            return -3;
        }
        double scale_x = (double)cw / (double)dst_w;
        for (int dx = 0; dx < dst_w; ++dx) {
            double fx = ((double)dx + 0.5) * scale_x - 0.5;
            if (fx < 0.0) fx = 0.0;
            if (fx > (double)(cw - 1)) fx = (double)(cw - 1);
            int lx0 = (int)floor(fx);
            int lx1 = lx0 + 1 < cw ? lx0 + 1 : cw - 1;
            long wq = llround((fx - (double)lx0) * 4096.0);
            if (wq < 0) wq = 0;
            if (wq > 4096) wq = 4096;
            x0_lut[dx] = lx0;
            x1_lut[dx] = lx1;
            wx_lut[dx] = (uint16_t)wq;
        }
    }

    int nt = num_threads;
    if (nt < 1) nt = 1;
    if (nt > MAX_THREADS) nt = MAX_THREADS;
    if ((size_t)dst_w * (size_t)dst_h < 65536u || dst_h < nt * 8) {
        nt = 1;
    }

    TransformTask tasks[MAX_THREADS];
    pthread_t threads[MAX_THREADS];
    int rows_per = (dst_h + nt - 1) / nt;

    for (int i = 0; i < nt; ++i) {
        int ys = i * rows_per;
        int ye = ys + rows_per;
        if (ye > dst_h) ye = dst_h;
        tasks[i] = (TransformTask){
            .src = src,
            .src_w = src_w,
            .src_h = src_h,
            .channels = channels,
            .rot_deg = rot,
            .crop_x = cx0,
            .crop_y = cy0,
            .crop_w = cw,
            .crop_h = ch_h,
            .dst = dst,
            .dst_w = dst_w,
            .dst_h = dst_h,
            .y_start = ys,
            .y_end = ye,
            .exact_box2 = exact_box2,
            .exact_1to1 = exact_1to1,
            .x0_lut = x0_lut,
            .x1_lut = x1_lut,
            .wx_lut = wx_lut,
        };
    }

    if (nt == 1) {
        transform_worker(&tasks[0]);
    } else {
        for (int i = 0; i < nt - 1; ++i) {
            pthread_create(&threads[i], NULL, transform_worker, &tasks[i]);
        }
        transform_worker(&tasks[nt - 1]);
        for (int i = 0; i < nt - 1; ++i) {
            pthread_join(threads[i], NULL);
        }
    }

    free(x0_lut);
    free(x1_lut);
    free(wx_lut);
    return 0;
}

typedef struct {
    uint8_t *dst;
    int dst_w;
    const uint8_t *src;
    int src_w;
    int src_ch;
    int cx0;
    int ox0;
    int span_w;
    int cy_start;
    int cy_end;
    int oy_base;
    int opacity_u8;
} BlendTask;

static void *blend_worker(void *arg) {
    const BlendTask *t = (const BlendTask *)arg;
    const size_t dst_stride = (size_t)t->dst_w * 3u;
    const size_t src_stride = (size_t)t->src_w * (size_t)t->src_ch;
    const int span_w = t->span_w;
    const int op = t->opacity_u8;

    if (t->src_ch == 3) {
        if (op == 255) {
            const size_t row_bytes = (size_t)span_w * 3u;
            for (int cy = t->cy_start; cy < t->cy_end; ++cy) {
                int oy = t->oy_base + (cy - t->cy_start);
                memcpy(
                    t->dst + (size_t)cy * dst_stride + (size_t)t->cx0 * 3u,
                    t->src + (size_t)oy * src_stride + (size_t)t->ox0 * 3u,
                    row_bytes
                );
            }
            return NULL;
        }
        const uint32_t a = (uint32_t)op;
        const uint32_t inv = 255u - a;
        for (int cy = t->cy_start; cy < t->cy_end; ++cy) {
            int oy = t->oy_base + (cy - t->cy_start);
            uint8_t *dp = t->dst + (size_t)cy * dst_stride + (size_t)t->cx0 * 3u;
            const uint8_t *sp = t->src + (size_t)oy * src_stride + (size_t)t->ox0 * 3u;
            for (int x = 0; x < span_w * 3; ++x) {
                dp[x] = (uint8_t)(((uint32_t)sp[x] * a + (uint32_t)dp[x] * inv + 127u) / 255u);
            }
        }
        return NULL;
    }

    /* RGBA onto RGB24 */
    if (op == 255) {
        for (int cy = t->cy_start; cy < t->cy_end; ++cy) {
            int oy = t->oy_base + (cy - t->cy_start);
            uint8_t *dp = t->dst + (size_t)cy * dst_stride + (size_t)t->cx0 * 3u;
            const uint8_t *sp = t->src + (size_t)oy * src_stride + (size_t)t->ox0 * 4u;
            for (int x = 0; x < span_w; ++x) {
                uint32_t a = sp[3];
                if (a == 255u) {
                    dp[0] = sp[0];
                    dp[1] = sp[1];
                    dp[2] = sp[2];
                } else if (a > 0u) {
                    uint32_t inv = 255u - a;
                    dp[0] = (uint8_t)(((uint32_t)sp[0] * a + (uint32_t)dp[0] * inv + 127u) / 255u);
                    dp[1] = (uint8_t)(((uint32_t)sp[1] * a + (uint32_t)dp[1] * inv + 127u) / 255u);
                    dp[2] = (uint8_t)(((uint32_t)sp[2] * a + (uint32_t)dp[2] * inv + 127u) / 255u);
                }
                dp += 3;
                sp += 4;
            }
        }
    } else {
        const uint32_t op_u = (uint32_t)op;
        for (int cy = t->cy_start; cy < t->cy_end; ++cy) {
            int oy = t->oy_base + (cy - t->cy_start);
            uint8_t *dp = t->dst + (size_t)cy * dst_stride + (size_t)t->cx0 * 3u;
            const uint8_t *sp = t->src + (size_t)oy * src_stride + (size_t)t->ox0 * 4u;
            for (int x = 0; x < span_w; ++x) {
                uint32_t a = ((uint32_t)sp[3] * op_u + 127u) / 255u;
                if (a == 255u) {
                    dp[0] = sp[0];
                    dp[1] = sp[1];
                    dp[2] = sp[2];
                } else if (a > 0u) {
                    uint32_t inv = 255u - a;
                    dp[0] = (uint8_t)(((uint32_t)sp[0] * a + (uint32_t)dp[0] * inv + 127u) / 255u);
                    dp[1] = (uint8_t)(((uint32_t)sp[1] * a + (uint32_t)dp[1] * inv + 127u) / 255u);
                    dp[2] = (uint8_t)(((uint32_t)sp[2] * a + (uint32_t)dp[2] * inv + 127u) / 255u);
                }
                dp += 3;
                sp += 4;
            }
        }
    }
    return NULL;
}

int frehm_blend_onto_rgb24(
    uint8_t *dst_rgb,
    int dst_w,
    int dst_h,
    const uint8_t *src,
    int src_w,
    int src_h,
    int src_ch,
    int x0,
    int y0,
    int opacity_u8,
    int num_threads
) {
    if (!dst_rgb || !src || dst_w <= 0 || dst_h <= 0 || src_w <= 0 || src_h <= 0 || (src_ch != 3 && src_ch != 4)) {
        return -1;
    }
    if (opacity_u8 <= 0) return 0;
    if (opacity_u8 > 255) opacity_u8 = 255;

    int cx0 = x0 < 0 ? 0 : x0;
    int cy0 = y0 < 0 ? 0 : y0;
    int cx1 = x0 + src_w > dst_w ? dst_w : x0 + src_w;
    int cy1 = y0 + src_h > dst_h ? dst_h : y0 + src_h;
    if (cx1 <= cx0 || cy1 <= cy0) return 0;

    int span_w = cx1 - cx0;
    int span_h = cy1 - cy0;
    int ox0 = cx0 - x0;
    int oy0 = cy0 - y0;

    int nt = num_threads;
    if (nt < 1) nt = 1;
    if (nt > MAX_THREADS) nt = MAX_THREADS;
    if ((size_t)span_w * (size_t)span_h < 131072u || span_h < nt * 8) {
        nt = 1;
    }

    BlendTask tasks[MAX_THREADS];
    pthread_t threads[MAX_THREADS];
    int rows_per = (span_h + nt - 1) / nt;
    for (int i = 0; i < nt; ++i) {
        int rs = i * rows_per;
        int re = rs + rows_per;
        if (re > span_h) re = span_h;
        tasks[i] = (BlendTask){
            .dst = dst_rgb,
            .dst_w = dst_w,
            .src = src,
            .src_w = src_w,
            .src_ch = src_ch,
            .cx0 = cx0,
            .ox0 = ox0,
            .span_w = span_w,
            .cy_start = cy0 + rs,
            .cy_end = cy0 + re,
            .oy_base = oy0 + rs,
            .opacity_u8 = opacity_u8,
        };
    }

    if (nt == 1) {
        blend_worker(&tasks[0]);
    } else {
        for (int i = 0; i < nt - 1; ++i) {
            pthread_create(&threads[i], NULL, blend_worker, &tasks[i]);
        }
        blend_worker(&tasks[nt - 1]);
        for (int i = 0; i < nt - 1; ++i) {
            pthread_join(threads[i], NULL);
        }
    }
    return 0;
}

/* =========================================================================
 * High-precision 2-pass separable scale-adapted Lanczos-3 resampler (C11+pthread)
 * ========================================================================= */

static inline double lanczos3_weight(double x) {
    double ax = fabs(x);
    if (ax < 1e-12) return 1.0;
    if (ax >= 3.0) return 0.0;
    const double pi_x = 3.14159265358979323846 * ax;
    const double pi_x3 = pi_x / 3.0;
    return (sin(pi_x) / pi_x) * (sin(pi_x3) / pi_x3);
}

typedef struct {
    int start_idx;
    int count;
    int weight_offset;
} LanczosSpan;

typedef struct {
    const uint8_t *src;
    int src_w;
    int src_h;
    int ch;
    int rot;
    int cx;
    int cy;
    int cw;
    int ch_h;
    float *tmp;
    int dst_w;
    const LanczosSpan *x_spans;
    const float *x_weights;
    int y_start;
    int y_end;
} LanczosHPassTask;

static void *lanczos_h_worker(void *arg) {
    const LanczosHPassTask *t = (const LanczosHPassTask *)arg;
    const uint8_t *src = t->src;
    const int sw = t->src_w;
    const int sh = t->src_h;
    const int ch = t->ch;
    const int rot = t->rot;
    const int cx = t->cx;
    const int cy = t->cy;
    const int cw = t->cw;
    const int dw = t->dst_w;
    const size_t src_stride = (size_t)sw * (size_t)ch;
    const size_t tmp_stride = (size_t)dw * (size_t)ch;

    /* 8-row planar SIMD H-pass for ch == 3 and rot in {0, 90, 270}:
     * eliminates 11.5 KB strided cache thrashing on 90/270 rotations and enables
     * contiguous 8-wide AVX2 / 4-wide NEON FMA vectorization with exact same tap order. */
    if (ch == 3 && (rot == 0 || rot == 90 || rot == 270) && cw > 0) {
        enum { RB = 8 };
        float *planar = (float *)calloc((size_t)cw * 3u * RB, sizeof(float));
        if (planar) {
            float *r_col = planar;
            float *g_col = planar + (size_t)cw * RB;
            float *b_col = planar + (size_t)cw * 2u * RB;

            for (int ly = t->y_start; ly < t->y_end; ly += RB) {
                int b = t->y_end - ly;
                if (b > RB) b = RB;
                if (rot == 0) {
                    for (int r = 0; r < b; ++r) {
                        const uint8_t *sr = src + (size_t)(cy + ly + r) * src_stride + (size_t)cx * 3u;
                        for (int lx = 0; lx < cw; ++lx) {
                            const size_t idx = (size_t)lx * RB + (size_t)r;
                            r_col[idx] = (float)sr[(size_t)lx * 3u];
                            g_col[idx] = (float)sr[(size_t)lx * 3u + 1u];
                            b_col[idx] = (float)sr[(size_t)lx * 3u + 2u];
                        }
                    }
                } else if (rot == 90) {
                    const int sx_base = cy + ly;
                    const int sy_lo = sh - (cx + cw);
                    const int sy_hi = sh - cx;
                    for (int sy = sy_lo; sy < sy_hi; ++sy) {
                        const int lx = (sh - 1 - sy) - cx;
                        const uint8_t *sp = src + (size_t)sy * src_stride + (size_t)sx_base * 3u;
                        float *rc = r_col + (size_t)lx * RB;
                        float *gc = g_col + (size_t)lx * RB;
                        float *bc = b_col + (size_t)lx * RB;
                        for (int r = 0; r < b; ++r) {
                            rc[r] = (float)sp[r * 3];
                            gc[r] = (float)sp[r * 3 + 1];
                            bc[r] = (float)sp[r * 3 + 2];
                        }
                    }
                } else {
                    /* rot == 270 */
                    const int sx_min = sw - 1 - (cy + ly + b - 1);
                    for (int lx = 0; lx < cw; ++lx) {
                        const int sy = cx + lx;
                        const uint8_t *sp = src + (size_t)sy * src_stride + (size_t)sx_min * 3u;
                        float *rc = r_col + (size_t)lx * RB;
                        float *gc = g_col + (size_t)lx * RB;
                        float *bc = b_col + (size_t)lx * RB;
                        for (int r = 0; r < b; ++r) {
                            const int dr = b - 1 - r;
                            rc[dr] = (float)sp[r * 3];
                            gc[dr] = (float)sp[r * 3 + 1];
                            bc[dr] = (float)sp[r * 3 + 2];
                        }
                    }
                }

                for (int dx = 0; dx < dw; ++dx) {
                    const LanczosSpan sp = t->x_spans[dx];
                    const float *w = t->x_weights + sp.weight_offset;
                    float ar[RB] = {0}, ag[RB] = {0}, ab[RB] = {0};
                    for (int k = 0; k < sp.count; ++k) {
                        const float wk = w[k];
                        const size_t base = (size_t)(sp.start_idx + k) * RB;
                        const float *rc = r_col + base;
                        const float *gc = g_col + base;
                        const float *bc = b_col + base;
                        for (int r = 0; r < RB; ++r) {
                            ar[r] += wk * rc[r];
                            ag[r] += wk * gc[r];
                            ab[r] += wk * bc[r];
                        }
                    }
                    const size_t doff = (size_t)dx * 3u;
                    for (int r = 0; r < b; ++r) {
                        float *op = t->tmp + (size_t)(ly + r) * tmp_stride + doff;
                        op[0] = ar[r];
                        op[1] = ag[r];
                        op[2] = ab[r];
                    }
                }
            }
            free(planar);
            return NULL;
        }
    }

    for (int ly = t->y_start; ly < t->y_end; ++ly) {
        float *out_row = t->tmp + (size_t)ly * tmp_stride;
        const int ry = cy + ly;
        if (rot == 0) {
            const uint8_t *src_row = src + (size_t)ry * src_stride + (size_t)cx * (size_t)ch;
            for (int dx = 0; dx < dw; ++dx) {
                const LanczosSpan sp = t->x_spans[dx];
                const float *w = t->x_weights + sp.weight_offset;
                float acc0 = 0.0f, acc1 = 0.0f, acc2 = 0.0f, acc3 = 0.0f;
                if (ch == 3) {
                    for (int k = 0; k < sp.count; ++k) {
                        const float wk = w[k];
                        const uint8_t *p = src_row + (size_t)(sp.start_idx + k) * 3u;
                        acc0 += wk * (float)p[0];
                        acc1 += wk * (float)p[1];
                        acc2 += wk * (float)p[2];
                    }
                    float *op = out_row + (size_t)dx * 3u;
                    op[0] = acc0;
                    op[1] = acc1;
                    op[2] = acc2;
                } else {
                    for (int k = 0; k < sp.count; ++k) {
                        const float wk = w[k];
                        const uint8_t *p = src_row + (size_t)(sp.start_idx + k) * 4u;
                        acc0 += wk * (float)p[0];
                        acc1 += wk * (float)p[1];
                        acc2 += wk * (float)p[2];
                        acc3 += wk * (float)p[3];
                    }
                    float *op = out_row + (size_t)dx * 4u;
                    op[0] = acc0;
                    op[1] = acc1;
                    op[2] = acc2;
                    op[3] = acc3;
                }
            }
        } else if (rot == 90 && ch == 3) {
            /* rot 90 CW: (rx, ry) -> sx = ry, sy = (sh - 1) - rx; as rx increases by +1, p moves by -src_stride */
            const int sx = ry;
            const ptrdiff_t step = -(ptrdiff_t)src_stride;
            for (int dx = 0; dx < dw; ++dx) {
                const LanczosSpan sp = t->x_spans[dx];
                const float *w = t->x_weights + sp.weight_offset;
                const int sy0 = (sh - 1) - (cx + sp.start_idx);
                const uint8_t *p = src + (size_t)sy0 * src_stride + (size_t)sx * 3u;
                float acc0 = 0.0f, acc1 = 0.0f, acc2 = 0.0f;
                for (int k = 0; k < sp.count; ++k) {
                    const float wk = w[k];
                    acc0 += wk * (float)p[0];
                    acc1 += wk * (float)p[1];
                    acc2 += wk * (float)p[2];
                    p += step;
                }
                float *op = out_row + (size_t)dx * 3u;
                op[0] = acc0;
                op[1] = acc1;
                op[2] = acc2;
            }
        } else if (rot == 270 && ch == 3) {
            /* rot 270 CW: (rx, ry) -> sx = (sw - 1) - ry, sy = rx; as rx increases by +1, p moves by +src_stride */
            const int sx = (sw - 1) - ry;
            const ptrdiff_t step = (ptrdiff_t)src_stride;
            for (int dx = 0; dx < dw; ++dx) {
                const LanczosSpan sp = t->x_spans[dx];
                const float *w = t->x_weights + sp.weight_offset;
                const int sy0 = cx + sp.start_idx;
                const uint8_t *p = src + (size_t)sy0 * src_stride + (size_t)sx * 3u;
                float acc0 = 0.0f, acc1 = 0.0f, acc2 = 0.0f;
                for (int k = 0; k < sp.count; ++k) {
                    const float wk = w[k];
                    acc0 += wk * (float)p[0];
                    acc1 += wk * (float)p[1];
                    acc2 += wk * (float)p[2];
                    p += step;
                }
                float *op = out_row + (size_t)dx * 3u;
                op[0] = acc0;
                op[1] = acc1;
                op[2] = acc2;
            }
        } else if (rot == 180 && ch == 3) {
            /* rot 180: (rx, ry) -> sx = (sw - 1) - rx, sy = (sh - 1) - ry; p moves by -3 */
            const int sy = (sh - 1) - ry;
            const uint8_t *row_base = src + (size_t)sy * src_stride;
            for (int dx = 0; dx < dw; ++dx) {
                const LanczosSpan sp = t->x_spans[dx];
                const float *w = t->x_weights + sp.weight_offset;
                const int sx0 = (sw - 1) - (cx + sp.start_idx);
                const uint8_t *p = row_base + (size_t)sx0 * 3u;
                float acc0 = 0.0f, acc1 = 0.0f, acc2 = 0.0f;
                for (int k = 0; k < sp.count; ++k) {
                    const float wk = w[k];
                    acc0 += wk * (float)p[0];
                    acc1 += wk * (float)p[1];
                    acc2 += wk * (float)p[2];
                    p -= 3;
                }
                float *op = out_row + (size_t)dx * 3u;
                op[0] = acc0;
                op[1] = acc1;
                op[2] = acc2;
            }
        } else {
            for (int dx = 0; dx < dw; ++dx) {
                const LanczosSpan sp = t->x_spans[dx];
                const float *w = t->x_weights + sp.weight_offset;
                float acc[4] = {0.0f, 0.0f, 0.0f, 0.0f};
                for (int k = 0; k < sp.count; ++k) {
                    const float wk = w[k];
                    int sx, sy;
                    map_rotated_coord(cx + sp.start_idx + k, ry, rot, sw, sh, &sx, &sy);
                    const uint8_t *p = src + (size_t)sy * src_stride + (size_t)sx * (size_t)ch;
                    for (int c = 0; c < ch; ++c) {
                        acc[c] += wk * (float)p[c];
                    }
                }
                float *op = out_row + (size_t)dx * (size_t)ch;
                for (int c = 0; c < ch; ++c) {
                    op[c] = acc[c];
                }
            }
        }
    }
    return NULL;
}

typedef struct {
    const float *tmp;
    int dst_w;
    int ch;
    uint8_t *dst;
    const LanczosSpan *y_spans;
    const float *y_weights;
    int dy_start;
    int dy_end;
} LanczosVPassTask;

static void *lanczos_v_worker(void *arg) {
    const LanczosVPassTask *t = (const LanczosVPassTask *)arg;
    const int dw = t->dst_w;
    const int ch = t->ch;
    const size_t row_elems = (size_t)dw * (size_t)ch;
    enum { TILE = 256 };
    float acc_tile[TILE];

    for (int dy = t->dy_start; dy < t->dy_end; ++dy) {
        const LanczosSpan sp = t->y_spans[dy];
        const float *w = t->y_weights + sp.weight_offset;
        uint8_t *out_row = t->dst + (size_t)dy * row_elems;
        for (size_t base = 0; base < row_elems; base += TILE) {
            const size_t n = (row_elems - base < TILE) ? (row_elems - base) : TILE;
            const float w0 = w[0];
            const float *r0 = t->tmp + (size_t)sp.start_idx * row_elems + base;
            for (size_t j = 0; j < n; ++j) {
                acc_tile[j] = w0 * r0[j];
            }
            for (int k = 1; k < sp.count; ++k) {
                const float wk = w[k];
                const float *rk = t->tmp + (size_t)(sp.start_idx + k) * row_elems + base;
                for (size_t j = 0; j < n; ++j) {
                    acc_tile[j] += wk * rk[j];
                }
            }
            uint8_t *op = out_row + base;
            for (size_t j = 0; j < n; ++j) {
                int iv = (int)lrintf(acc_tile[j]);
                if (iv < 0) iv = 0;
                else if (iv > 255) iv = 255;
                op[j] = (uint8_t)iv;
            }
        }
    }
    return NULL;
}

static int build_lanczos3_table(int src_len, int dst_len, LanczosSpan **out_spans, float **out_weights) {
    double scale = (double)src_len / (double)dst_len;
    double filter_scale = scale > 1.0 ? scale : 1.0;
    double support = 3.0 * filter_scale;
    int max_taps = (int)ceil(2.0 * support) + 4;

    LanczosSpan *spans = (LanczosSpan *)malloc((size_t)dst_len * sizeof(LanczosSpan));
    float *weights = (float *)malloc((size_t)dst_len * (size_t)max_taps * sizeof(float));
    if (!spans || !weights) {
        free(spans);
        free(weights);
        return -1;
    }

    int w_cursor = 0;
    for (int d = 0; d < dst_len; ++d) {
        double center = ((double)d + 0.5) * scale - 0.5;
        int left = (int)floor(center - support);
        int right = (int)ceil(center + support);
        if (left < 0) left = 0;
        if (right > src_len - 1) right = src_len - 1;
        int count = right - left + 1;
        if (count < 1) {
            left = clamp_int((int)llround(center), 0, src_len - 1);
            count = 1;
        }
        double sum = 0.0;
        for (int k = 0; k < count; ++k) {
            double dist = ((double)(left + k) - center) / filter_scale;
            double wt = lanczos3_weight(dist);
            weights[w_cursor + k] = (float)wt;
            sum += wt;
        }
        if (fabs(sum) > 1e-12) {
            float inv = (float)(1.0 / sum);
            for (int k = 0; k < count; ++k) {
                weights[w_cursor + k] *= inv;
            }
        } else {
            weights[w_cursor] = 1.0f;
            for (int k = 1; k < count; ++k) weights[w_cursor + k] = 0.0f;
        }
        spans[d] = (LanczosSpan){.start_idx = left, .count = count, .weight_offset = w_cursor};
        w_cursor += count;
    }

    *out_spans = spans;
    *out_weights = weights;
    return 0;
}

/* Thread-safe bounded 1-slot float scratch buffer reuse (<= 64 MiB) to avoid per-frame glibc mmap/page-fault overhead */
static pthread_mutex_t g_lanczos_scratch_mu = PTHREAD_MUTEX_INITIALIZER;
static float *g_lanczos_scratch_buf = NULL;
static size_t g_lanczos_scratch_cap_floats = 0;
static int g_lanczos_scratch_in_use = 0;

static float *acquire_lanczos_scratch(size_t need_floats, int *out_from_pool) {
    const size_t max_pool_floats = (64u * 1024u * 1024u) / sizeof(float); /* 64 MiB cap */
    *out_from_pool = 0;
    if (need_floats <= max_pool_floats) {
        pthread_mutex_lock(&g_lanczos_scratch_mu);
        if (!g_lanczos_scratch_in_use) {
            if (g_lanczos_scratch_cap_floats < need_floats) {
                float *nb = (float *)realloc(g_lanczos_scratch_buf, need_floats * sizeof(float));
                if (!nb) {
                    pthread_mutex_unlock(&g_lanczos_scratch_mu);
                    return NULL;
                }
                g_lanczos_scratch_buf = nb;
                g_lanczos_scratch_cap_floats = need_floats;
            }
            g_lanczos_scratch_in_use = 1;
            float *ret = g_lanczos_scratch_buf;
            pthread_mutex_unlock(&g_lanczos_scratch_mu);
            *out_from_pool = 1;
            return ret;
        }
        pthread_mutex_unlock(&g_lanczos_scratch_mu);
    }
    return (float *)malloc(need_floats * sizeof(float));
}

static void release_lanczos_scratch(float *buf, int from_pool) {
    if (!buf) return;
    if (from_pool) {
        pthread_mutex_lock(&g_lanczos_scratch_mu);
        g_lanczos_scratch_in_use = 0;
        pthread_mutex_unlock(&g_lanczos_scratch_mu);
    } else {
        free(buf);
    }
}

typedef struct {
    const uint8_t *src;
    int src_w;
    int src_h;
    int ch;
    int rot;
    int cx;
    int cy;
    int kx;
    int ky;
    uint8_t *dst;
    int dst_w;
    int dy_start;
    int dy_end;
} ExactBoxNTask;

static void *exact_box_n_worker(void *arg) {
    const ExactBoxNTask *t = (const ExactBoxNTask *)arg;
    const uint8_t *src = t->src;
    uint8_t *dst = t->dst;
    const int sw = t->src_w;
    const int sh = t->src_h;
    const int ch = t->ch;
    const int rot = t->rot;
    const int cx = t->cx;
    const int cy = t->cy;
    const int kx = t->kx;
    const int ky = t->ky;
    const int dw = t->dst_w;
    const uint64_t area = (uint64_t)kx * (uint64_t)ky;
    const uint64_t half = area / 2u;
    const size_t src_stride = (size_t)sw * (size_t)ch;
    const size_t dst_stride = (size_t)dw * (size_t)ch;

    if (rot == 0 && ch == 3) {
        for (int dy = t->dy_start; dy < t->dy_end; ++dy) {
            const int sy0 = cy + dy * ky;
            uint8_t *out_row = dst + (size_t)dy * dst_stride;
            for (int dx = 0; dx < dw; ++dx) {
                const int sx0 = cx + dx * kx;
                uint64_t s0 = 0, s1 = 0, s2 = 0;
                for (int iy = 0; iy < ky; ++iy) {
                    const uint8_t *rp = src + (size_t)(sy0 + iy) * src_stride + (size_t)sx0 * 3u;
                    for (int ix = 0; ix < kx; ++ix) {
                        s0 += rp[0];
                        s1 += rp[1];
                        s2 += rp[2];
                        rp += 3;
                    }
                }
                uint8_t *op = out_row + (size_t)dx * 3u;
                op[0] = (uint8_t)((s0 + half) / area);
                op[1] = (uint8_t)((s1 + half) / area);
                op[2] = (uint8_t)((s2 + half) / area);
            }
        }
        return NULL;
    }

    if (rot == 0 && ch == 4) {
        for (int dy = t->dy_start; dy < t->dy_end; ++dy) {
            const int sy0 = cy + dy * ky;
            uint8_t *out_row = dst + (size_t)dy * dst_stride;
            for (int dx = 0; dx < dw; ++dx) {
                const int sx0 = cx + dx * kx;
                uint64_t s0 = 0, s1 = 0, s2 = 0, s3 = 0;
                for (int iy = 0; iy < ky; ++iy) {
                    const uint8_t *rp = src + (size_t)(sy0 + iy) * src_stride + (size_t)sx0 * 4u;
                    for (int ix = 0; ix < kx; ++ix) {
                        s0 += rp[0];
                        s1 += rp[1];
                        s2 += rp[2];
                        s3 += rp[3];
                        rp += 4;
                    }
                }
                uint8_t *op = out_row + (size_t)dx * 4u;
                op[0] = (uint8_t)((s0 + half) / area);
                op[1] = (uint8_t)((s1 + half) / area);
                op[2] = (uint8_t)((s2 + half) / area);
                op[3] = (uint8_t)((s3 + half) / area);
            }
        }
        return NULL;
    }

    for (int dy = t->dy_start; dy < t->dy_end; ++dy) {
        const int ry0 = cy + dy * ky;
        uint8_t *out_row = dst + (size_t)dy * dst_stride;
        for (int dx = 0; dx < dw; ++dx) {
            const int rx0 = cx + dx * kx;
            uint64_t acc[4] = {0, 0, 0, 0};
            for (int iy = 0; iy < ky; ++iy) {
                for (int ix = 0; ix < kx; ++ix) {
                    int sx, sy;
                    map_rotated_coord(rx0 + ix, ry0 + iy, rot, sw, sh, &sx, &sy);
                    const uint8_t *p = src + (size_t)sy * src_stride + (size_t)sx * (size_t)ch;
                    for (int c = 0; c < ch; ++c) {
                        acc[c] += p[c];
                    }
                }
            }
            uint8_t *op = out_row + (size_t)dx * (size_t)ch;
            for (int c = 0; c < ch; ++c) {
                op[c] = (uint8_t)((acc[c] + half) / area);
            }
        }
    }
    return NULL;
}

typedef struct {
    float y_off;
    float y_scale;
    float rv;
    float gu;
    float gv;
    float bu;
} YuvMatrix;

static inline YuvMatrix make_yuv_matrix(int color_matrix, int full_range) {
    /* color_matrix: 0 = BT.601, 1 = BT.709; full_range: 0 = TV/limited, 1 = PC/full */
    if (color_matrix == 1) {
        if (full_range) {
            return (YuvMatrix){0.0f, 1.0f, 1.57480000f, -0.18732427f, -0.46812427f, 1.85560000f};
        }
        return (YuvMatrix){16.0f, 1.16438356f, 1.79274107f, -0.21324861f, -0.53290933f, 2.11240179f};
    }
    if (full_range) {
        return (YuvMatrix){0.0f, 1.0f, 1.40200000f, -0.34413629f, -0.71413629f, 1.77200000f};
    }
    return (YuvMatrix){16.0f, 1.16438356f, 1.59602679f, -0.39176229f, -0.81296765f, 2.01723214f};
}

static inline float clamp_f255(float v) {
    if (v < 0.0f) return 0.0f;
    if (v > 255.0f) return 255.0f;
    return v;
}

typedef struct {
    const uint8_t *src;
    int sw;
    int sh;
    int rot;
    int cx;
    int cy;
    int cw;
    uint8_t *dst;
    int dw;
    int max_y_taps;
    int dy_start;
    int dy_end;
    const LanczosSpan *x_spans;
    const float *x_weights;
    const LanczosSpan *y_spans;
    const float *y_weights;
    float *ring;
    float *planar;
    int is_yuv420;
    int yuv_matrix;
    int yuv_full_range;
    int ok;
} FusedPlanar8Task;

static pthread_mutex_t g_fused_pool_mu = PTHREAD_MUTEX_INITIALIZER;
static int g_fused_pool_busy = 0;
static float *g_fused_rings[MAX_THREADS] = {0};
static size_t g_fused_ring_cap[MAX_THREADS] = {0};
static float *g_fused_planars[MAX_THREADS] = {0};
static size_t g_fused_planar_cap[MAX_THREADS] = {0};

static int acquire_fused_buffers(
    int nt,
    size_t ring_floats,
    size_t planar_floats,
    float **out_rings,
    float **out_planars,
    int *out_from_pool
) {
    pthread_mutex_lock(&g_fused_pool_mu);
    if (!g_fused_pool_busy) {
        g_fused_pool_busy = 1;
        pthread_mutex_unlock(&g_fused_pool_mu);
        for (int i = 0; i < nt; ++i) {
            if (g_fused_ring_cap[i] < ring_floats) {
                float *nr = (float *)malloc(ring_floats * sizeof(float));
                if (!nr) {
                    pthread_mutex_lock(&g_fused_pool_mu);
                    g_fused_pool_busy = 0;
                    pthread_mutex_unlock(&g_fused_pool_mu);
                    return -1;
                }
                free(g_fused_rings[i]);
                g_fused_rings[i] = nr;
                g_fused_ring_cap[i] = ring_floats;
            }
            if (g_fused_planar_cap[i] < planar_floats) {
                float *np = (float *)malloc(planar_floats * sizeof(float));
                if (!np) {
                    pthread_mutex_lock(&g_fused_pool_mu);
                    g_fused_pool_busy = 0;
                    pthread_mutex_unlock(&g_fused_pool_mu);
                    return -1;
                }
                free(g_fused_planars[i]);
                g_fused_planars[i] = np;
                g_fused_planar_cap[i] = planar_floats;
            }
            out_rings[i] = g_fused_rings[i];
            out_planars[i] = g_fused_planars[i];
        }
        *out_from_pool = 1;
        return 0;
    }
    pthread_mutex_unlock(&g_fused_pool_mu);

    *out_from_pool = 0;
    for (int i = 0; i < nt; ++i) {
        out_rings[i] = (float *)malloc(ring_floats * sizeof(float));
        out_planars[i] = (float *)malloc(planar_floats * sizeof(float));
        if (!out_rings[i] || !out_planars[i]) {
            for (int j = 0; j <= i; ++j) {
                free(out_rings[j]);
                free(out_planars[j]);
                out_rings[j] = NULL;
                out_planars[j] = NULL;
            }
            return -1;
        }
    }
    return 0;
}

static void release_fused_buffers(int nt, float **rings, float **planars, int from_pool) {
    if (from_pool) {
        pthread_mutex_lock(&g_fused_pool_mu);
        g_fused_pool_busy = 0;
        pthread_mutex_unlock(&g_fused_pool_mu);
        return;
    }
    for (int i = 0; i < nt; ++i) {
        free(rings[i]);
        free(planars[i]);
    }
}

static void *lanczos_fused_planar8_worker(void *arg) {
    FusedPlanar8Task *t = (FusedPlanar8Task *)arg;
    const int dy0 = t->dy_start;
    const int dy1 = t->dy_end;
    if (dy1 <= dy0) {
        t->ok = 1;
        return NULL;
    }
    enum { RB = 8, V_TILE = 128 };
    const uint8_t * restrict src = t->src;
    uint8_t * restrict dst = t->dst;
    const int sw = t->sw;
    const int sh = t->sh;
    const int rot = t->rot;
    const int cx = t->cx;
    const int cy = t->cy;
    const int cw = t->cw;
    const int dw = t->dw;
    const size_t src_stride = (size_t)sw * 3u;
    const size_t row_elems = (size_t)dw * 3u;
    const int ring_len = (t->max_y_taps > 1 ? t->max_y_taps : 1) + RB;

    float * restrict ring = t->ring;
    float * restrict r_col = t->planar;
    float * restrict g_col = r_col + (size_t)cw * RB;
    float * restrict b_col = g_col + (size_t)cw * RB;
    const LanczosSpan * restrict x_spans = t->x_spans;
    const float * restrict x_weights = t->x_weights;
    const LanczosSpan * restrict y_spans = t->y_spans;
    const float * restrict y_weights = t->y_weights;

    const int is_yuv = t->is_yuv420;
    const YuvMatrix ym = make_yuv_matrix(t->yuv_matrix, t->yuv_full_range);
    const size_t uv_stride = (size_t)(sw >> 1);
    const uint8_t * restrict y_plane = src;
    const uint8_t * restrict u_plane = src + (size_t)sw * (size_t)sh;
    const uint8_t * restrict v_plane = u_plane + uv_stride * (size_t)(sh >> 1);

    const LanczosSpan last_sp = y_spans[dy1 - 1];
    const int band_ly_limit = last_sp.start_idx + last_sp.count;
    int next_ly = y_spans[dy0].start_idx;
    float acc[V_TILE];
    const float *r_ptrs_buf[64];

    for (int dy = dy0; dy < dy1; ++dy) {
        const LanczosSpan ysp = y_spans[dy];
        const int need_end = ysp.start_idx + ysp.count;
        if (next_ly < ysp.start_idx) next_ly = ysp.start_idx;

        while (next_ly < need_end) {
            int b = band_ly_limit - next_ly;
            if (b > RB) b = RB;
            if (b < 1) b = 1;

            if (!is_yuv) {
                if (rot == 0) {
                    for (int r = 0; r < b; ++r) {
                        const uint8_t * restrict sr = src + (size_t)(cy + next_ly + r) * src_stride + (size_t)cx * 3u;
                        for (int lx = 0; lx < cw; ++lx) {
                            const size_t idx = (size_t)lx * RB + (size_t)r;
                            r_col[idx] = (float)sr[(size_t)lx * 3u];
                            g_col[idx] = (float)sr[(size_t)lx * 3u + 1u];
                            b_col[idx] = (float)sr[(size_t)lx * 3u + 2u];
                        }
                    }
                    if (b < RB) {
                        for (int lx = 0; lx < cw; ++lx) {
                            const size_t base = (size_t)lx * RB;
                            for (int r = b; r < RB; ++r) {
                                r_col[base + r] = 0.0f;
                                g_col[base + r] = 0.0f;
                                b_col[base + r] = 0.0f;
                            }
                        }
                    }
                } else if (rot == 90) {
                    const int sx_base = cy + next_ly;
                    const int sy_lo = sh - (cx + cw);
                    const int sy_hi = sh - cx;
                    if (b == RB) {
                        for (int sy = sy_lo; sy < sy_hi; ++sy) {
                            const int lx = (sh - 1 - sy) - cx;
                            const uint8_t * restrict sp = src + (size_t)sy * src_stride + (size_t)sx_base * 3u;
                            if (sy + 4 < sy_hi) {
                                __builtin_prefetch(sp + src_stride * 4u, 0, 0);
                            }
                            float * restrict rc = r_col + (size_t)lx * RB;
                            float * restrict gc = g_col + (size_t)lx * RB;
                            float * restrict bc = b_col + (size_t)lx * RB;
                            for (int r = 0; r < RB; ++r) {
                                rc[r] = (float)sp[r * 3];
                                gc[r] = (float)sp[r * 3 + 1];
                                bc[r] = (float)sp[r * 3 + 2];
                            }
                        }
                    } else {
                        for (int sy = sy_lo; sy < sy_hi; ++sy) {
                            const int lx = (sh - 1 - sy) - cx;
                            const uint8_t * restrict sp = src + (size_t)sy * src_stride + (size_t)sx_base * 3u;
                            float * restrict rc = r_col + (size_t)lx * RB;
                            float * restrict gc = g_col + (size_t)lx * RB;
                            float * restrict bc = b_col + (size_t)lx * RB;
                            for (int r = 0; r < b; ++r) {
                                rc[r] = (float)sp[r * 3];
                                gc[r] = (float)sp[r * 3 + 1];
                                bc[r] = (float)sp[r * 3 + 2];
                            }
                            for (int r = b; r < RB; ++r) {
                                rc[r] = 0.0f;
                                gc[r] = 0.0f;
                                bc[r] = 0.0f;
                            }
                        }
                    }
                } else {
                    const int sx_min = sw - 1 - (cy + next_ly + b - 1);
                    if (b == RB) {
                        for (int lx = 0; lx < cw; ++lx) {
                            const int sy = cx + lx;
                            const uint8_t * restrict sp = src + (size_t)sy * src_stride + (size_t)sx_min * 3u;
                            if (lx + 4 < cw) {
                                __builtin_prefetch(sp + src_stride * 4u, 0, 0);
                            }
                            float * restrict rc = r_col + (size_t)lx * RB;
                            float * restrict gc = g_col + (size_t)lx * RB;
                            float * restrict bc = b_col + (size_t)lx * RB;
                            for (int r = 0; r < RB; ++r) {
                                const int dr = RB - 1 - r;
                                rc[dr] = (float)sp[r * 3];
                                gc[dr] = (float)sp[r * 3 + 1];
                                bc[dr] = (float)sp[r * 3 + 2];
                            }
                        }
                    } else {
                        for (int lx = 0; lx < cw; ++lx) {
                            const int sy = cx + lx;
                            const uint8_t * restrict sp = src + (size_t)sy * src_stride + (size_t)sx_min * 3u;
                            float * restrict rc = r_col + (size_t)lx * RB;
                            float * restrict gc = g_col + (size_t)lx * RB;
                            float * restrict bc = b_col + (size_t)lx * RB;
                            for (int r = 0; r < b; ++r) {
                                const int dr = b - 1 - r;
                                rc[dr] = (float)sp[r * 3];
                                gc[dr] = (float)sp[r * 3 + 1];
                                bc[dr] = (float)sp[r * 3 + 2];
                            }
                            for (int r = b; r < RB; ++r) {
                                rc[r] = 0.0f;
                                gc[r] = 0.0f;
                                bc[r] = 0.0f;
                            }
                        }
                    }
                }
            } else {
                /* Direct YUV420p -> RGB float unpack of cropped strip only */
                const float y_off = ym.y_off;
                const float y_sc = ym.y_scale;
                const float c_rv = ym.rv;
                const float c_gu = ym.gu;
                const float c_gv = ym.gv;
                const float c_bu = ym.bu;
                if (rot == 0) {
                    for (int r = 0; r < b; ++r) {
                        const int sy = cy + next_ly + r;
                        const uint8_t * restrict yp = y_plane + (size_t)sy * (size_t)sw;
                        const uint8_t * restrict up = u_plane + (size_t)(sy >> 1) * uv_stride;
                        const uint8_t * restrict vp = v_plane + (size_t)(sy >> 1) * uv_stride;
                        for (int lx = 0; lx < cw; ++lx) {
                            const int sx = cx + lx;
                            const float yy = ((float)yp[sx] - y_off) * y_sc;
                            const float du = (float)up[sx >> 1] - 128.0f;
                            const float dv = (float)vp[sx >> 1] - 128.0f;
                            const size_t idx = (size_t)lx * RB + (size_t)r;
                            r_col[idx] = clamp_f255(yy + c_rv * dv);
                            g_col[idx] = clamp_f255(yy + c_gu * du + c_gv * dv);
                            b_col[idx] = clamp_f255(yy + c_bu * du);
                        }
                    }
                    if (b < RB) {
                        for (int lx = 0; lx < cw; ++lx) {
                            const size_t base = (size_t)lx * RB;
                            for (int r = b; r < RB; ++r) {
                                r_col[base + r] = 0.0f;
                                g_col[base + r] = 0.0f;
                                b_col[base + r] = 0.0f;
                            }
                        }
                    }
                } else if (rot == 90) {
                    const int sx_base = cy + next_ly;
                    const int sy_lo = sh - (cx + cw);
                    const int sy_hi = sh - cx;
                    if (b == RB && (sx_base & 1) == 0) {
                        const int uv_x = sx_base >> 1;
                        for (int sy = sy_lo; sy < sy_hi; ++sy) {
                            const int lx = (sh - 1 - sy) - cx;
                            const uint8_t * restrict yp = y_plane + (size_t)sy * (size_t)sw + (size_t)sx_base;
                            const uint8_t * restrict up = u_plane + (size_t)(sy >> 1) * uv_stride + (size_t)uv_x;
                            const uint8_t * restrict vp = v_plane + (size_t)(sy >> 1) * uv_stride + (size_t)uv_x;
                            if (sy + 4 < sy_hi) {
                                __builtin_prefetch(yp + (size_t)sw * 4u, 0, 0);
                            }
                            float * restrict rc = r_col + (size_t)lx * RB;
                            float * restrict gc = g_col + (size_t)lx * RB;
                            float * restrict bc = b_col + (size_t)lx * RB;
                            for (int p = 0; p < 4; ++p) {
                                const float du = (float)up[p] - 128.0f;
                                const float dv = (float)vp[p] - 128.0f;
                                const float dr = c_rv * dv;
                                const float dg = c_gu * du + c_gv * dv;
                                const float db = c_bu * du;
                                const float y0 = ((float)yp[p * 2] - y_off) * y_sc;
                                const float y1 = ((float)yp[p * 2 + 1] - y_off) * y_sc;
                                rc[p * 2] = clamp_f255(y0 + dr);
                                gc[p * 2] = clamp_f255(y0 + dg);
                                bc[p * 2] = clamp_f255(y0 + db);
                                rc[p * 2 + 1] = clamp_f255(y1 + dr);
                                gc[p * 2 + 1] = clamp_f255(y1 + dg);
                                bc[p * 2 + 1] = clamp_f255(y1 + db);
                            }
                        }
                    } else {
                        for (int sy = sy_lo; sy < sy_hi; ++sy) {
                            const int lx = (sh - 1 - sy) - cx;
                            const uint8_t * restrict yp = y_plane + (size_t)sy * (size_t)sw;
                            const uint8_t * restrict up = u_plane + (size_t)(sy >> 1) * uv_stride;
                            const uint8_t * restrict vp = v_plane + (size_t)(sy >> 1) * uv_stride;
                            float * restrict rc = r_col + (size_t)lx * RB;
                            float * restrict gc = g_col + (size_t)lx * RB;
                            float * restrict bc = b_col + (size_t)lx * RB;
                            for (int r = 0; r < b; ++r) {
                                const int sx = sx_base + r;
                                const float yy = ((float)yp[sx] - y_off) * y_sc;
                                const float du = (float)up[sx >> 1] - 128.0f;
                                const float dv = (float)vp[sx >> 1] - 128.0f;
                                rc[r] = clamp_f255(yy + c_rv * dv);
                                gc[r] = clamp_f255(yy + c_gu * du + c_gv * dv);
                                bc[r] = clamp_f255(yy + c_bu * du);
                            }
                            for (int r = b; r < RB; ++r) {
                                rc[r] = 0.0f;
                                gc[r] = 0.0f;
                                bc[r] = 0.0f;
                            }
                        }
                    }
                } else {
                    const int sx_min = sw - 1 - (cy + next_ly + b - 1);
                    for (int lx = 0; lx < cw; ++lx) {
                        const int sy = cx + lx;
                        const uint8_t * restrict yp = y_plane + (size_t)sy * (size_t)sw;
                        const uint8_t * restrict up = u_plane + (size_t)(sy >> 1) * uv_stride;
                        const uint8_t * restrict vp = v_plane + (size_t)(sy >> 1) * uv_stride;
                        if (lx + 4 < cw) {
                            __builtin_prefetch(yp + (size_t)sx_min + (size_t)sw * 4u, 0, 0);
                        }
                        float * restrict rc = r_col + (size_t)lx * RB;
                        float * restrict gc = g_col + (size_t)lx * RB;
                        float * restrict bc = b_col + (size_t)lx * RB;
                        for (int r = 0; r < b; ++r) {
                            const int sx = sx_min + r;
                            const int dr = b - 1 - r;
                            const float yy = ((float)yp[sx] - y_off) * y_sc;
                            const float du = (float)up[sx >> 1] - 128.0f;
                            const float dv = (float)vp[sx >> 1] - 128.0f;
                            rc[dr] = clamp_f255(yy + c_rv * dv);
                            gc[dr] = clamp_f255(yy + c_gu * du + c_gv * dv);
                            bc[dr] = clamp_f255(yy + c_bu * du);
                        }
                        for (int r = b; r < RB; ++r) {
                            rc[r] = 0.0f;
                            gc[r] = 0.0f;
                            bc[r] = 0.0f;
                        }
                    }
                }
            }

            float *ring_ptrs[RB];
            for (int r = 0; r < b; ++r) {
                ring_ptrs[r] = ring + (size_t)((next_ly + r) % ring_len) * row_elems;
            }
            for (int dx = 0; dx < dw; ++dx) {
                const LanczosSpan xsp = x_spans[dx];
                const float * restrict xw = x_weights + xsp.weight_offset;
                float ar[RB] = {0}, ag[RB] = {0}, ab[RB] = {0};
                for (int k = 0; k < xsp.count; ++k) {
                    const float wk = xw[k];
                    const size_t base = (size_t)(xsp.start_idx + k) * RB;
                    const float * restrict rc = r_col + base;
                    const float * restrict gc = g_col + base;
                    const float * restrict bc = b_col + base;
                    for (int r = 0; r < RB; ++r) {
                        ar[r] += wk * rc[r];
                        ag[r] += wk * gc[r];
                        ab[r] += wk * bc[r];
                    }
                }
                const size_t doff = (size_t)dx * 3u;
                for (int r = 0; r < b; ++r) {
                    float * restrict op = ring_ptrs[r] + doff;
                    op[0] = ar[r];
                    op[1] = ag[r];
                    op[2] = ab[r];
                }
            }
            next_ly += b;
        }

        const float * restrict yw = y_weights + ysp.weight_offset;
        const int yc = ysp.count;
        uint8_t * restrict out_row = dst + (size_t)dy * row_elems;
        if (yc <= 64) {
            for (int k = 0; k < yc; ++k) {
                r_ptrs_buf[k] = ring + (size_t)((ysp.start_idx + k) % ring_len) * row_elems;
            }
        }
        for (size_t base = 0; base < row_elems; base += V_TILE) {
            const size_t n = (row_elems - base < V_TILE) ? (row_elems - base) : V_TILE;
            const float w0 = yw[0];
            const float * restrict r0 = (yc <= 64) ? (r_ptrs_buf[0] + base) : (ring + (size_t)(ysp.start_idx % ring_len) * row_elems + base);
            for (size_t j = 0; j < n; ++j) acc[j] = w0 * r0[j];
            int k = 1;
            if (yc <= 64) {
                for (; k + 3 < yc; k += 4) {
                    const float wa = yw[k];
                    const float wb = yw[k + 1];
                    const float wc = yw[k + 2];
                    const float wd = yw[k + 3];
                    const float * restrict ra = r_ptrs_buf[k] + base;
                    const float * restrict rb = r_ptrs_buf[k + 1] + base;
                    const float * restrict rc = r_ptrs_buf[k + 2] + base;
                    const float * restrict rd = r_ptrs_buf[k + 3] + base;
                    for (size_t j = 0; j < n; ++j) {
                        acc[j] = ((acc[j] + wa * ra[j]) + wb * rb[j]) + (wc * rc[j] + wd * rd[j]);
                    }
                }
                for (; k < yc; ++k) {
                    const float wk = yw[k];
                    const float * restrict rk = r_ptrs_buf[k] + base;
                    for (size_t j = 0; j < n; ++j) acc[j] += wk * rk[j];
                }
            } else {
                for (; k < yc; ++k) {
                    const float wk = yw[k];
                    const float * restrict rk = ring + (size_t)((ysp.start_idx + k) % ring_len) * row_elems + base;
                    for (size_t j = 0; j < n; ++j) acc[j] += wk * rk[j];
                }
            }
            uint8_t * restrict op = out_row + base;
            for (size_t j = 0; j < n; ++j) {
                float v = acc[j];
                if (v < 0.0f) v = 0.0f;
                else if (v > 255.0f) v = 255.0f;
                op[j] = (uint8_t)(int)(v + 0.5f);
            }
        }
    }

    t->ok = 1;
    return NULL;
}

typedef struct {
    const uint8_t *yuv;
    uint8_t *dst_rgb;
    int sw;
    int sh;
    int color_matrix;
    int full_range;
    int y_start;
    int y_end;
} YuvToRgbTask;

static void *yuv420p_to_rgb24_worker(void *arg) {
    YuvToRgbTask *t = (YuvToRgbTask *)arg;
    const int sw = t->sw;
    const int sh = t->sh;
    const size_t uv_stride = (size_t)(sw >> 1);
    const uint8_t * restrict y_plane = t->yuv;
    const uint8_t * restrict u_plane = t->yuv + (size_t)sw * (size_t)sh;
    const uint8_t * restrict v_plane = u_plane + uv_stride * (size_t)(sh >> 1);
    const YuvMatrix ym = make_yuv_matrix(t->color_matrix, t->full_range);
    const float y_off = ym.y_off;
    const float y_sc = ym.y_scale;
    const float c_rv = ym.rv;
    const float c_gu = ym.gu;
    const float c_gv = ym.gv;
    const float c_bu = ym.bu;

    for (int y = t->y_start; y < t->y_end; ++y) {
        const uint8_t * restrict yp = y_plane + (size_t)y * (size_t)sw;
        const uint8_t * restrict up = u_plane + (size_t)(y >> 1) * uv_stride;
        const uint8_t * restrict vp = v_plane + (size_t)(y >> 1) * uv_stride;
        uint8_t * restrict op = t->dst_rgb + (size_t)y * (size_t)sw * 3u;
        const int pairs = sw >> 1;
        for (int p = 0; p < pairs; ++p) {
            const float du = (float)up[p] - 128.0f;
            const float dv = (float)vp[p] - 128.0f;
            const float dr = c_rv * dv;
            const float dg = c_gu * du + c_gv * dv;
            const float db = c_bu * du;
            const float y0 = ((float)yp[p * 2] - y_off) * y_sc;
            const float y1 = ((float)yp[p * 2 + 1] - y_off) * y_sc;
            op[p * 6] = (uint8_t)(int)(clamp_f255(y0 + dr) + 0.5f);
            op[p * 6 + 1] = (uint8_t)(int)(clamp_f255(y0 + dg) + 0.5f);
            op[p * 6 + 2] = (uint8_t)(int)(clamp_f255(y0 + db) + 0.5f);
            op[p * 6 + 3] = (uint8_t)(int)(clamp_f255(y1 + dr) + 0.5f);
            op[p * 6 + 4] = (uint8_t)(int)(clamp_f255(y1 + dg) + 0.5f);
            op[p * 6 + 5] = (uint8_t)(int)(clamp_f255(y1 + db) + 0.5f);
        }
    }
    return NULL;
}

int frehm_yuv420p_to_rgb24_u8(
    const uint8_t *yuv,
    int src_w,
    int src_h,
    int color_matrix,
    int full_range,
    uint8_t *dst_rgb,
    int num_threads
) {
    if (!yuv || !dst_rgb || src_w <= 0 || src_h <= 0 || (src_w & 1) != 0 || (src_h & 1) != 0) {
        return -1;
    }
    int nt = num_threads;
    if (nt < 1) nt = 1;
    if (nt > MAX_THREADS) nt = MAX_THREADS;
    if ((size_t)src_w * (size_t)src_h < 65536u || src_h < nt * 4) nt = 1;
    YuvToRgbTask tasks[MAX_THREADS];
    pthread_t th[MAX_THREADS];
    int rows = (src_h + nt - 1) / nt;
    for (int i = 0; i < nt; ++i) {
        int ys = i * rows;
        int ye = ys + rows;
        if (ye > src_h) ye = src_h;
        tasks[i] = (YuvToRgbTask){
            .yuv = yuv, .dst_rgb = dst_rgb, .sw = src_w, .sh = src_h,
            .color_matrix = color_matrix, .full_range = full_range,
            .y_start = ys, .y_end = ye,
        };
    }
    if (nt == 1) {
        yuv420p_to_rgb24_worker(&tasks[0]);
    } else {
        for (int i = 0; i < nt - 1; ++i) pthread_create(&th[i], NULL, yuv420p_to_rgb24_worker, &tasks[i]);
        yuv420p_to_rgb24_worker(&tasks[nt - 1]);
        for (int i = 0; i < nt - 1; ++i) pthread_join(th[i], NULL);
    }
    return 0;
}

int frehm_yuv420p_rotate_crop_resize_lanczos3_u8(
    const uint8_t *yuv,
    int src_w,
    int src_h,
    int color_matrix,
    int full_range,
    int rot_deg,
    int crop_x,
    int crop_y,
    int crop_w,
    int crop_h,
    uint8_t *dst_rgb,
    int dst_w,
    int dst_h,
    int num_threads
) {
    if (!yuv || !dst_rgb || src_w <= 0 || src_h <= 0 || dst_w <= 0 || dst_h <= 0 || (src_w & 1) != 0 || (src_h & 1) != 0) {
        return -1;
    }
    int rot = ((rot_deg % 360) + 360) % 360;
    if (rot != 0 && rot != 90 && rot != 270) {
        return -4;
    }
    int rot_w = (rot == 90 || rot == 270) ? src_h : src_w;
    int rot_h = (rot == 90 || rot == 270) ? src_w : src_h;
    int cx0 = clamp_int(crop_x, 0, rot_w - 1);
    int cy0 = clamp_int(crop_y, 0, rot_h - 1);
    int cx1 = clamp_int(cx0 + crop_w, cx0 + 1, rot_w);
    int cy1 = clamp_int(cy0 + crop_h, cy0 + 1, rot_h);
    int cw = cx1 - cx0;
    int ch_h = cy1 - cy0;
    if (cw == dst_w && ch_h == dst_h) {
        return -4;
    }
    if ((cw % dst_w) == 0 && (ch_h % dst_h) == 0 && (cw / dst_w) >= 3 && (ch_h / dst_h) >= 3) {
        return -4;
    }

    LanczosSpan *x_spans = NULL, *y_spans = NULL;
    float *x_weights = NULL, *y_weights = NULL;
    if (build_lanczos3_table(cw, dst_w, &x_spans, &x_weights) != 0) {
        return -3;
    }
    if (build_lanczos3_table(ch_h, dst_h, &y_spans, &y_weights) != 0) {
        free(x_spans);
        free(x_weights);
        return -3;
    }

    int max_y_taps = 1;
    for (int dy = 0; dy < dst_h; ++dy) {
        if (y_spans[dy].count > max_y_taps) max_y_taps = y_spans[dy].count;
    }
    int nt = num_threads;
    if (nt < 1) nt = 1;
    if (nt > MAX_THREADS) nt = MAX_THREADS;
    int nt_f = ((size_t)dst_h * (size_t)dst_w < 32768u || dst_h < nt * 4) ? 1 : nt;

    const size_t ring_floats = (size_t)(max_y_taps + 8) * (size_t)dst_w * 3u;
    const size_t planar_floats = (size_t)cw * 3u * 8u;
    float *rings[MAX_THREADS] = {0};
    float *planars[MAX_THREADS] = {0};
    int from_pool = 0;
    if (acquire_fused_buffers(nt_f, ring_floats, planar_floats, rings, planars, &from_pool) != 0) {
        free(x_spans);
        free(x_weights);
        free(y_spans);
        free(y_weights);
        return -3;
    }

    FusedPlanar8Task f_tasks[MAX_THREADS];
    pthread_t f_threads[MAX_THREADS];
    int rows_f = (dst_h + nt_f - 1) / nt_f;
    for (int i = 0; i < nt_f; ++i) {
        int ys = i * rows_f;
        int ye = ys + rows_f;
        if (ye > dst_h) ye = dst_h;
        f_tasks[i] = (FusedPlanar8Task){
            .src = yuv, .sw = src_w, .sh = src_h, .rot = rot, .cx = cx0, .cy = cy0, .cw = cw,
            .dst = dst_rgb, .dw = dst_w, .max_y_taps = max_y_taps, .dy_start = ys, .dy_end = ye,
            .x_spans = x_spans, .x_weights = x_weights, .y_spans = y_spans, .y_weights = y_weights,
            .ring = rings[i], .planar = planars[i],
            .is_yuv420 = 1, .yuv_matrix = color_matrix, .yuv_full_range = full_range,
            .ok = 0,
        };
    }
    if (nt_f == 1) {
        lanczos_fused_planar8_worker(&f_tasks[0]);
    } else {
        for (int i = 0; i < nt_f - 1; ++i) pthread_create(&f_threads[i], NULL, lanczos_fused_planar8_worker, &f_tasks[i]);
        lanczos_fused_planar8_worker(&f_tasks[nt_f - 1]);
        for (int i = 0; i < nt_f - 1; ++i) pthread_join(f_threads[i], NULL);
    }
    int all_ok = 1;
    for (int i = 0; i < nt_f; ++i) {
        if (!f_tasks[i].ok) all_ok = 0;
    }
    release_fused_buffers(nt_f, rings, planars, from_pool);
    free(x_spans);
    free(x_weights);
    free(y_spans);
    free(y_weights);
    return all_ok ? 0 : -3;
}

int frehm_rotate_crop_resize_lanczos3_u8(
    const uint8_t *src,
    int src_w,
    int src_h,
    int channels,
    int rot_deg,
    int crop_x,
    int crop_y,
    int crop_w,
    int crop_h,
    uint8_t *dst,
    int dst_w,
    int dst_h,
    int num_threads
) {
    if (!src || !dst || src_w <= 0 || src_h <= 0 || dst_w <= 0 || dst_h <= 0 || (channels != 3 && channels != 4)) {
        return -1;
    }
    int rot = ((rot_deg % 360) + 360) % 360;
    if (rot != 0 && rot != 90 && rot != 180 && rot != 270) {
        return -2;
    }
    int rot_w = (rot == 90 || rot == 270) ? src_h : src_w;
    int rot_h = (rot == 90 || rot == 270) ? src_w : src_h;

    int cx0 = clamp_int(crop_x, 0, rot_w - 1);
    int cy0 = clamp_int(crop_y, 0, rot_h - 1);
    int cx1 = clamp_int(cx0 + crop_w, cx0 + 1, rot_w);
    int cy1 = clamp_int(cy0 + crop_h, cy0 + 1, rot_h);
    int cw = cx1 - cx0;
    int ch_h = cy1 - cy0;

    if (cw == dst_w && ch_h == dst_h) {
        /* 1:1 lossless copy/rotate */
        return frehm_rotate_crop_resize_u8(
            src, src_w, src_h, channels, rot, cx0, cy0, cw, ch_h, dst, dst_w, dst_h, num_threads
        );
    }

    /* Exact high-ratio integer box-area downscale (kx >= 3 && ky >= 3, e.g. 4K -> 960x540 4:1):
     * zero negative-lobe ringing, exact sensor-cell integral, zero float scratch buffer.
     * Preserves Lanczos-3 for 1.5x (1080p->720p) and 2x (4K->1080p). */
    if ((cw % dst_w) == 0 && (ch_h % dst_h) == 0 && (cw / dst_w) >= 3 && (ch_h / dst_h) >= 3) {
        int nt_box = num_threads;
        if (nt_box < 1) nt_box = 1;
        if (nt_box > MAX_THREADS) nt_box = MAX_THREADS;
        if ((size_t)dst_w * (size_t)dst_h < 32768u || dst_h < nt_box * 4) nt_box = 1;
        ExactBoxNTask b_tasks[MAX_THREADS];
        pthread_t b_threads[MAX_THREADS];
        int rows_b = (dst_h + nt_box - 1) / nt_box;
        for (int i = 0; i < nt_box; ++i) {
            int ys = i * rows_b;
            int ye = ys + rows_b;
            if (ye > dst_h) ye = dst_h;
            b_tasks[i] = (ExactBoxNTask){
                .src = src, .src_w = src_w, .src_h = src_h, .ch = channels, .rot = rot,
                .cx = cx0, .cy = cy0, .kx = cw / dst_w, .ky = ch_h / dst_h,
                .dst = dst, .dst_w = dst_w, .dy_start = ys, .dy_end = ye,
            };
        }
        if (nt_box == 1) {
            exact_box_n_worker(&b_tasks[0]);
        } else {
            for (int i = 0; i < nt_box - 1; ++i) pthread_create(&b_threads[i], NULL, exact_box_n_worker, &b_tasks[i]);
            exact_box_n_worker(&b_tasks[nt_box - 1]);
            for (int i = 0; i < nt_box - 1; ++i) pthread_join(b_threads[i], NULL);
        }
        return 0;
    }

    LanczosSpan *x_spans = NULL, *y_spans = NULL;
    float *x_weights = NULL, *y_weights = NULL;
    if (build_lanczos3_table(cw, dst_w, &x_spans, &x_weights) != 0) {
        return -3;
    }
    if (build_lanczos3_table(ch_h, dst_h, &y_spans, &y_weights) != 0) {
        free(x_spans);
        free(x_weights);
        return -3;
    }

    int nt = num_threads;
    if (nt < 1) nt = 1;
    if (nt > MAX_THREADS) nt = MAX_THREADS;

    /* Single-barrier L2-resident fused rolling-ring 8-row planar SIMD H+V path for RGB24 (rot 0/90/270):
     * eliminates 41.5 MiB DRAM round-trip, second pthread barrier, and per-frame mmap/munmap. */
    if (channels == 3 && (rot == 0 || rot == 90 || rot == 270) && cw > 0 && ch_h > 0) {
        int max_y_taps = 1;
        for (int dy = 0; dy < dst_h; ++dy) {
            if (y_spans[dy].count > max_y_taps) max_y_taps = y_spans[dy].count;
        }
        int nt_f = ((size_t)dst_h * (size_t)dst_w < 32768u || dst_h < nt * 4) ? 1 : nt;
        const size_t ring_floats = (size_t)(max_y_taps + 8) * (size_t)dst_w * 3u;
        const size_t planar_floats = (size_t)cw * 3u * 8u;
        float *rings[MAX_THREADS] = {0};
        float *planars[MAX_THREADS] = {0};
        int from_pool = 0;
        if (acquire_fused_buffers(nt_f, ring_floats, planar_floats, rings, planars, &from_pool) == 0) {
            FusedPlanar8Task f_tasks[MAX_THREADS];
            pthread_t f_threads[MAX_THREADS];
            int rows_f = (dst_h + nt_f - 1) / nt_f;
            for (int i = 0; i < nt_f; ++i) {
                int ys = i * rows_f;
                int ye = ys + rows_f;
                if (ye > dst_h) ye = dst_h;
                f_tasks[i] = (FusedPlanar8Task){
                    .src = src, .sw = src_w, .sh = src_h, .rot = rot, .cx = cx0, .cy = cy0, .cw = cw,
                    .dst = dst, .dw = dst_w, .max_y_taps = max_y_taps, .dy_start = ys, .dy_end = ye,
                    .x_spans = x_spans, .x_weights = x_weights, .y_spans = y_spans, .y_weights = y_weights,
                    .ring = rings[i], .planar = planars[i],
                    .is_yuv420 = 0, .yuv_matrix = 0, .yuv_full_range = 0,
                    .ok = 0,
                };
            }
            if (nt_f == 1) {
                lanczos_fused_planar8_worker(&f_tasks[0]);
            } else {
                for (int i = 0; i < nt_f - 1; ++i) pthread_create(&f_threads[i], NULL, lanczos_fused_planar8_worker, &f_tasks[i]);
                lanczos_fused_planar8_worker(&f_tasks[nt_f - 1]);
                for (int i = 0; i < nt_f - 1; ++i) pthread_join(f_threads[i], NULL);
            }
            int all_ok = 1;
            for (int i = 0; i < nt_f; ++i) {
                if (!f_tasks[i].ok) all_ok = 0;
            }
            release_fused_buffers(nt_f, rings, planars, from_pool);
            if (all_ok) {
                free(x_spans);
                free(x_weights);
                free(y_spans);
                free(y_weights);
                return 0;
            }
        }
    }

    int tmp_from_pool = 0;
    size_t need_floats = (size_t)ch_h * (size_t)dst_w * (size_t)channels;
    float *tmp = acquire_lanczos_scratch(need_floats, &tmp_from_pool);
    if (!tmp) {
        free(x_spans);
        free(x_weights);
        free(y_spans);
        free(y_weights);
        return -3;
    }

    /* Pass 1: horizontal Lanczos-3 + rotation/crop */
    int nt_h = ((size_t)ch_h * (size_t)dst_w < 32768u || ch_h < nt * 4) ? 1 : nt;
    LanczosHPassTask h_tasks[MAX_THREADS];
    pthread_t threads[MAX_THREADS];
    int rows_h = (ch_h + nt_h - 1) / nt_h;
    for (int i = 0; i < nt_h; ++i) {
        int ys = i * rows_h;
        int ye = ys + rows_h;
        if (ye > ch_h) ye = ch_h;
        h_tasks[i] = (LanczosHPassTask){
            .src = src, .src_w = src_w, .src_h = src_h, .ch = channels, .rot = rot,
            .cx = cx0, .cy = cy0, .cw = cw, .ch_h = ch_h,
            .tmp = tmp, .dst_w = dst_w, .x_spans = x_spans, .x_weights = x_weights,
            .y_start = ys, .y_end = ye,
        };
    }
    if (nt_h == 1) {
        lanczos_h_worker(&h_tasks[0]);
    } else {
        for (int i = 0; i < nt_h - 1; ++i) pthread_create(&threads[i], NULL, lanczos_h_worker, &h_tasks[i]);
        lanczos_h_worker(&h_tasks[nt_h - 1]);
        for (int i = 0; i < nt_h - 1; ++i) pthread_join(threads[i], NULL);
    }

    /* Pass 2: vertical Lanczos-3 */
    int nt_v = ((size_t)dst_h * (size_t)dst_w < 32768u || dst_h < nt * 4) ? 1 : nt;
    LanczosVPassTask v_tasks[MAX_THREADS];
    int rows_v = (dst_h + nt_v - 1) / nt_v;
    for (int i = 0; i < nt_v; ++i) {
        int ys = i * rows_v;
        int ye = ys + rows_v;
        if (ye > dst_h) ye = dst_h;
        v_tasks[i] = (LanczosVPassTask){
            .tmp = tmp, .dst_w = dst_w, .ch = channels, .dst = dst,
            .y_spans = y_spans, .y_weights = y_weights,
            .dy_start = ys, .dy_end = ye,
        };
    }
    if (nt_v == 1) {
        lanczos_v_worker(&v_tasks[0]);
    } else {
        for (int i = 0; i < nt_v - 1; ++i) pthread_create(&threads[i], NULL, lanczos_v_worker, &v_tasks[i]);
        lanczos_v_worker(&v_tasks[nt_v - 1]);
        for (int i = 0; i < nt_v - 1; ++i) pthread_join(threads[i], NULL);
    }

    release_lanczos_scratch(tmp, tmp_from_pool);
    free(x_spans);
    free(x_weights);
    free(y_spans);
    free(y_weights);
    return 0;
}
