#include <metal_stdlib>
using namespace metal;

struct ClearParams {
    int width;
    int height;
    uchar bg_r;
    uchar bg_g;
    uchar bg_b;
    uchar _pad;
};

kernel void frehm_clear_canvas(
    device uchar4 *canvas [[buffer(0)]],
    constant ClearParams &p [[buffer(1)]],
    uint2 gid [[thread_position_in_grid]]
) {
    if ((int)gid.x >= p.width || (int)gid.y >= p.height) {
        return;
    }
    int idx = (int)gid.y * p.width + (int)gid.x;
    canvas[idx] = uchar4(p.bg_r, p.bg_g, p.bg_b, 255);
}

struct LayerParams {
    int canvas_w;
    int canvas_h;
    int src_w;
    int src_h;
    int src_channels; // 3 (RGB24) or 4 (RGBA8)
    int rot_deg;      // 0, 90, 180, 270 CW
    int crop_x;
    int crop_y;
    int crop_w;
    int crop_h;
    int dst_x;        // top-left on canvas
    int dst_y;
    int dst_w;        // target resized width
    int dst_h;        // target resized height
    int clip_x0;      // clipped canvas region [clip_x0, clip_x0 + clip_w)
    int clip_y0;
    int clip_w;
    int clip_h;
    int opacity_u8;   // 0..255
    int exact_box2;   // 1 if crop_w == dst_w*2 && crop_h == dst_h*2
};

inline int2 map_rot_coord(int rx, int ry, int rot_deg, int sw, int sh) {
    if (rot_deg == 0) {
        return int2(rx, ry);
    } else if (rot_deg == 90) {
        return int2(ry, sh - 1 - rx);
    } else if (rot_deg == 180) {
        return int2(sw - 1 - rx, sh - 1 - ry);
    } else {
        return int2(sw - 1 - ry, rx);
    }
}

inline uint4 load_src_pixel(const device uchar *src, int sx, int sy, int sw, int ch) {
    size_t off = ((size_t)sy * (size_t)sw + (size_t)sx) * (size_t)ch;
    if (ch == 4) {
        return uint4(src[off], src[off + 1], src[off + 2], src[off + 3]);
    }
    return uint4(src[off], src[off + 1], src[off + 2], 255u);
}

inline float lanczos3_w(float x) {
    float ax = fabs(x);
    if (ax < 1e-6f) return 1.0f;
    if (ax >= 3.0f) return 0.0f;
    const float pi_x = 3.14159265358979323846f * ax;
    const float pi_x3 = pi_x * (1.0f / 3.0f);
    return (sin(pi_x) / pi_x) * (sin(pi_x3) / pi_x3);
}

kernel void frehm_composite_layer(
    device uchar4 *canvas [[buffer(0)]],
    const device uchar *src [[buffer(1)]],
    constant LayerParams &p [[buffer(2)]],
    uint2 gid [[thread_position_in_grid]]
) {
    if ((int)gid.x >= p.clip_w || (int)gid.y >= p.clip_h) {
        return;
    }
    int cx = p.clip_x0 + (int)gid.x;
    int cy = p.clip_y0 + (int)gid.y;
    int dx = cx - p.dst_x;
    int dy = cy - p.dst_y;

    uint4 sample_u;
    if (p.crop_w == p.dst_w && p.crop_h == p.dst_h) {
        int2 sc = map_rot_coord(p.crop_x + dx, p.crop_y + dy, p.rot_deg, p.src_w, p.src_h);
        sample_u = load_src_pixel(src, sc.x, sc.y, p.src_w, p.src_channels);
    } else if (p.exact_box2 == 1) {
        /* Exact integer box-area average for >= 3x integer downscale (matches C11 exact_box_n_worker) */
        int kx = p.crop_w / p.dst_w;
        int ky = p.crop_h / p.dst_h;
        uint area = (uint)(kx * ky);
        uint half_area = area / 2u;
        uint4 acc_u = uint4(0u);
        int rx0 = p.crop_x + dx * kx;
        int ry0 = p.crop_y + dy * ky;
        for (int iy = 0; iy < ky; ++iy) {
            for (int ix = 0; ix < kx; ++ix) {
                int2 sc = map_rot_coord(rx0 + ix, ry0 + iy, p.rot_deg, p.src_w, p.src_h);
                acc_u += load_src_pixel(src, sc.x, sc.y, p.src_w, p.src_channels);
            }
        }
        sample_u = (acc_u + uint4(half_area)) / area;
    } else {
        /* Scale-adapted separable Lanczos-3 resampling (matches C11 native_rotate_crop_resize_lanczos3) */
        float scale_x = (float)p.crop_w / (float)p.dst_w;
        float scale_y = (float)p.crop_h / (float)p.dst_h;
        float fscale_x = max(1.0f, scale_x);
        float fscale_y = max(1.0f, scale_y);
        float supp_x = min(14.0f, 3.0f * fscale_x);
        float supp_y = min(14.0f, 3.0f * fscale_y);

        float center_x = ((float)dx + 0.5f) * scale_x - 0.5f;
        float center_y = ((float)dy + 0.5f) * scale_y - 0.5f;

        int lx0 = max(0, (int)floor(center_x - supp_x));
        int lx1 = min(p.crop_w - 1, (int)ceil(center_x + supp_x));
        int ly0 = max(0, (int)floor(center_y - supp_y));
        int ly1 = min(p.crop_h - 1, (int)ceil(center_y + supp_y));

        int nx = min(29, max(1, lx1 - lx0 + 1));
        float wx[29];
        float wx_sum = 0.0f;
        for (int i = 0; i < nx; ++i) {
            float w = lanczos3_w(((float)(lx0 + i) - center_x) / fscale_x);
            wx[i] = w;
            wx_sum += w;
        }
        float inv_wx = (fabs(wx_sum) > 1e-6f) ? (1.0f / wx_sum) : 1.0f;
        for (int i = 0; i < nx; ++i) wx[i] *= inv_wx;

        float4 acc = float4(0.0f);
        float wy_sum = 0.0f;
        for (int ry = ly0; ry <= ly1; ++ry) {
            float wy = lanczos3_w(((float)ry - center_y) / fscale_y);
            if (fabs(wy) < 1e-7f) continue;
            float4 row_acc = float4(0.0f);
            for (int i = 0; i < nx; ++i) {
                float w = wx[i];
                if (fabs(w) < 1e-7f) continue;
                int2 sc = map_rot_coord(p.crop_x + lx0 + i, p.crop_y + ry, p.rot_deg, p.src_w, p.src_h);
                row_acc += w * float4(load_src_pixel(src, sc.x, sc.y, p.src_w, p.src_channels));
            }
            acc += wy * row_acc;
            wy_sum += wy;
        }
        if (fabs(wy_sum) > 1e-6f) acc /= wy_sum;
        float4 res = clamp(rint(acc), 0.0f, 255.0f);
        sample_u = uint4(res);
    }

    uint eff_a = (p.opacity_u8 == 255) ? sample_u.w : ((sample_u.w * (uint)p.opacity_u8 + 127u) / 255u);
    if (eff_a == 0u) {
        return;
    }

    int cidx = cy * p.canvas_w + cx;
    if (eff_a == 255u) {
        canvas[cidx] = uchar4((uchar)sample_u.x, (uchar)sample_u.y, (uchar)sample_u.z, 255);
        return;
    }
    uchar4 dst_px = canvas[cidx];
    uint inv = 255u - eff_a;
    uchar r = (uchar)((sample_u.x * eff_a + (uint)dst_px.x * inv + 127u) / 255u);
    uchar g = (uchar)((sample_u.y * eff_a + (uint)dst_px.y * inv + 127u) / 255u);
    uchar b = (uchar)((sample_u.z * eff_a + (uint)dst_px.z * inv + 127u) / 255u);
    canvas[cidx] = uchar4(r, g, b, 255);
}

/* Pass 1 of 2-pass Separable Lanczos-3: rotate + crop + horizontal Lanczos-3 into float4(crop_h, dst_w) */
kernel void frehm_lanczos_h(
    device float4 *tmp_out [[buffer(0)]],
    const device uchar *src [[buffer(1)]],
    constant LayerParams &p [[buffer(2)]],
    uint2 gid [[thread_position_in_grid]]
) {
    int dx = (int)gid.x;
    int ly = (int)gid.y;
    if (dx >= p.dst_w || ly >= p.crop_h) {
        return;
    }
    float scale_x = (float)p.crop_w / (float)p.dst_w;
    float fscale_x = max(1.0f, scale_x);
    float supp_x = min(14.0f, 3.0f * fscale_x);
    float center_x = ((float)dx + 0.5f) * scale_x - 0.5f;
    int lx0 = max(0, (int)floor(center_x - supp_x));
    int lx1 = min(p.crop_w - 1, (int)ceil(center_x + supp_x));

    float4 acc = float4(0.0f);
    float wsum = 0.0f;
    int ry = p.crop_y + ly;
    for (int rx_l = lx0; rx_l <= lx1; ++rx_l) {
        float w = lanczos3_w(((float)rx_l - center_x) / fscale_x);
        if (fabs(w) < 1e-7f) continue;
        int2 sc = map_rot_coord(p.crop_x + rx_l, ry, p.rot_deg, p.src_w, p.src_h);
        acc += w * float4(load_src_pixel(src, sc.x, sc.y, p.src_w, p.src_channels));
        wsum += w;
    }
    if (fabs(wsum) > 1e-6f) {
        acc /= wsum;
    }
    tmp_out[(size_t)ly * (size_t)p.dst_w + (size_t)dx] = acc;
}

/* Pass 2 of 2-pass Separable Lanczos-3: vertical Lanczos-3 from float4(crop_h, dst_w) + Porter-Duff blend */
kernel void frehm_lanczos_v_blend(
    device uchar4 *canvas [[buffer(0)]],
    const device float4 *tmp_in [[buffer(1)]],
    constant LayerParams &p [[buffer(2)]],
    uint2 gid [[thread_position_in_grid]]
) {
    if ((int)gid.x >= p.clip_w || (int)gid.y >= p.clip_h) {
        return;
    }
    int cx = p.clip_x0 + (int)gid.x;
    int cy = p.clip_y0 + (int)gid.y;
    int dx = cx - p.dst_x;
    int dy = cy - p.dst_y;

    float scale_y = (float)p.crop_h / (float)p.dst_h;
    float fscale_y = max(1.0f, scale_y);
    float supp_y = min(14.0f, 3.0f * fscale_y);
    float center_y = ((float)dy + 0.5f) * scale_y - 0.5f;
    int ly0 = max(0, (int)floor(center_y - supp_y));
    int ly1 = min(p.crop_h - 1, (int)ceil(center_y + supp_y));

    float4 acc = float4(0.0f);
    float wsum = 0.0f;
    for (int ly = ly0; ly <= ly1; ++ly) {
        float w = lanczos3_w(((float)ly - center_y) / fscale_y);
        if (fabs(w) < 1e-7f) continue;
        acc += w * tmp_in[(size_t)ly * (size_t)p.dst_w + (size_t)dx];
        wsum += w;
    }
    if (fabs(wsum) > 1e-6f) {
        acc /= wsum;
    }
    uint4 sample_u = uint4(clamp(rint(acc), 0.0f, 255.0f));

    uint eff_a = (p.opacity_u8 == 255) ? sample_u.w : ((sample_u.w * (uint)p.opacity_u8 + 127u) / 255u);
    if (eff_a == 0u) {
        return;
    }
    int cidx = cy * p.canvas_w + cx;
    if (eff_a == 255u) {
        canvas[cidx] = uchar4((uchar)sample_u.x, (uchar)sample_u.y, (uchar)sample_u.z, 255);
        return;
    }
    uchar4 dst_px = canvas[cidx];
    uint inv = 255u - eff_a;
    uchar r = (uchar)((sample_u.x * eff_a + (uint)dst_px.x * inv + 127u) / 255u);
    uchar g = (uchar)((sample_u.y * eff_a + (uint)dst_px.y * inv + 127u) / 255u);
    uchar b = (uchar)((sample_u.z * eff_a + (uint)dst_px.z * inv + 127u) / 255u);
    canvas[cidx] = uchar4(r, g, b, 255);
}

struct PackParams {
    int width;
    int height;
};

kernel void frehm_rgba_to_rgb24(
    const device uchar4 *canvas [[buffer(0)]],
    device uchar *out_rgb [[buffer(1)]],
    constant PackParams &p [[buffer(2)]],
    uint2 gid [[thread_position_in_grid]]
) {
    if ((int)gid.x >= p.width || (int)gid.y >= p.height) {
        return;
    }
    int idx = (int)gid.y * p.width + (int)gid.x;
    uchar4 px = canvas[idx];
    size_t out_off = (size_t)idx * 3u;
    out_rgb[out_off] = px.x;
    out_rgb[out_off + 1u] = px.y;
    out_rgb[out_off + 2u] = px.z;
}
