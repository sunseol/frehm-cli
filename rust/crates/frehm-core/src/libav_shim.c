/*
 * Minimal C ABI bridge to host libavformat/libavcodec/libswscale/libswresample.
 * Scope strictly limited to C struct/function ABI access across FFmpeg 5/6/7/8:
 *   1) Container header/packet PTS demux (`frehm_av_probe`)
 *   2) Raw video frame open/seek/decode_next/close (`frehm_av_video_*`)
 *   3) Raw audio stream range decode/format-convert (`frehm_av_audio_decode_window`)
 *
 * ALL VFR analysis, PTS sorting, end-PTS estimation, seek/tolerance/fallback state
 * machines, mono->stereo duplication, and exact sample range slicing live in Rust
 * (`src/libav_io.rs`). ZERO libavfilter, ZERO editing/scaling/composition in C.
 */

#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <pthread.h>
#include <sys/stat.h>

#include <libavformat/avformat.h>
#include <libavcodec/avcodec.h>
#include <libavutil/avutil.h>
#include <libavutil/cpu.h>
#include <libavutil/imgutils.h>
#include <libavutil/opt.h>
#include <libavutil/pixdesc.h>
#include <libavutil/dict.h>
#include <libswscale/swscale.h>
#include <libswresample/swresample.h>

/* One-slot handoff cache so an immediately following `frehm_av_video_open` on the
 * same unchanged file (verified by path + stat dev/ino/size/mtime) reuses the
 * AVFormatContext probed with `scan_packets == 0`, eliminating duplicate
 * `avformat_open_input` + `avformat_find_stream_info` latency. */
static pthread_mutex_t g_probe_handoff_mu = PTHREAD_MUTEX_INITIALIZER;
static AVFormatContext *g_probe_handoff_fmt = NULL;
static char g_probe_handoff_path[2048] = {0};
static struct stat g_probe_handoff_st;
static int g_probe_handoff_has_st = 0;

static void probe_handoff_store(const char *path, AVFormatContext *fmt) {
    struct stat st;
    if (!path || !fmt || strlen(path) >= sizeof(g_probe_handoff_path) || stat(path, &st) != 0) {
        avformat_close_input(&fmt);
        return;
    }
    pthread_mutex_lock(&g_probe_handoff_mu);
    if (g_probe_handoff_fmt) {
        avformat_close_input(&g_probe_handoff_fmt);
        g_probe_handoff_fmt = NULL;
        g_probe_handoff_path[0] = '\0';
        g_probe_handoff_has_st = 0;
    }
    g_probe_handoff_fmt = fmt;
    strncpy(g_probe_handoff_path, path, sizeof(g_probe_handoff_path) - 1);
    g_probe_handoff_path[sizeof(g_probe_handoff_path) - 1] = '\0';
    g_probe_handoff_st = st;
    g_probe_handoff_has_st = 1;
    pthread_mutex_unlock(&g_probe_handoff_mu);
}

static AVFormatContext *probe_handoff_take(const char *path) {
    if (!path) return NULL;
    struct stat cur_st;
    int has_cur = (stat(path, &cur_st) == 0);
    AVFormatContext *taken = NULL;
    pthread_mutex_lock(&g_probe_handoff_mu);
    if (g_probe_handoff_fmt && strcmp(g_probe_handoff_path, path) == 0) {
        int same_file = has_cur && g_probe_handoff_has_st
            && cur_st.st_dev == g_probe_handoff_st.st_dev
            && cur_st.st_ino == g_probe_handoff_st.st_ino
            && cur_st.st_size == g_probe_handoff_st.st_size
            && cur_st.st_mtime == g_probe_handoff_st.st_mtime;
        if (same_file) {
            taken = g_probe_handoff_fmt;
        } else {
            avformat_close_input(&g_probe_handoff_fmt);
        }
        g_probe_handoff_fmt = NULL;
        g_probe_handoff_path[0] = '\0';
        g_probe_handoff_has_st = 0;
    }
    pthread_mutex_unlock(&g_probe_handoff_mu);
    return taken;
}

#define FREHM_PIX_RGB24   0
#define FREHM_PIX_YUV420P 1
#define FREHM_PIX_BGR0    2
#define FREHM_PIX_GRAY    3

static enum AVPixelFormat map_pix_fmt(int code) {
    switch (code) {
        case FREHM_PIX_YUV420P: return AV_PIX_FMT_YUV420P;
        case FREHM_PIX_BGR0:    return AV_PIX_FMT_BGR0;
        case FREHM_PIX_GRAY:    return AV_PIX_FMT_GRAY8;
        case FREHM_PIX_RGB24:
        default:                return AV_PIX_FMT_RGB24;
    }
}

static void copy_str(char *dst, size_t cap, const char *src) {
    if (!dst || cap == 0) return;
    if (!src) { dst[0] = '\0'; return; }
    strncpy(dst, src, cap - 1);
    dst[cap - 1] = '\0';
}

/* ============================================================================
 * 1. Raw container/stream metadata & unsorted packet PTS reader
 * ============================================================================ */

typedef struct {
    int ok;
    int has_video;
    int has_audio;
    int width;
    int height;
    int64_t r_fps_num;
    int64_t r_fps_den;
    int64_t avg_fps_num;
    int64_t avg_fps_den;
    int64_t nb_frames;
    int64_t meta_nb_frames;
    double fmt_duration_s;
    double video_duration_s;
    double audio_duration_s;
    int audio_sample_rate;
    int audio_channels;
    int64_t v_tb_num;
    int64_t v_tb_den;
    double format_start_time_s;
    double video_start_time_s;
    double audio_start_time_s;
    int64_t *pkt_pts;
    int64_t *pkt_durs;
    size_t pkt_len;
    char video_codec[64];
    char audio_codec[64];
    char pix_fmt[64];
    char color_primaries[64];
    char color_transfer[64];
    char color_space[64];
    char err_msg[256];
} FrehmAvRawProbe;

void frehm_av_probe_free(FrehmAvRawProbe *p) {
    if (!p) return;
    if (p->pkt_pts) { free(p->pkt_pts); p->pkt_pts = NULL; }
    if (p->pkt_durs) { free(p->pkt_durs); p->pkt_durs = NULL; }
    p->pkt_len = 0;
}

int frehm_av_probe_raw(const char *path, int scan_packets, FrehmAvRawProbe *out) {
    memset(out, 0, sizeof(*out));
    av_log_set_level(AV_LOG_QUIET);

    AVFormatContext *fmt = NULL;
    int rc = avformat_open_input(&fmt, path, NULL, NULL);
    if (rc < 0) {
        av_strerror(rc, out->err_msg, sizeof(out->err_msg));
        return -1;
    }
    rc = avformat_find_stream_info(fmt, NULL);
    if (rc < 0) {
        av_strerror(rc, out->err_msg, sizeof(out->err_msg));
        avformat_close_input(&fmt);
        return -1;
    }

    int v_idx = -1, a_idx = -1;
    for (unsigned i = 0; i < fmt->nb_streams; i++) {
        enum AVMediaType mt = fmt->streams[i]->codecpar->codec_type;
        if (mt == AVMEDIA_TYPE_VIDEO && v_idx < 0) v_idx = (int)i;
        else if (mt == AVMEDIA_TYPE_AUDIO && a_idx < 0) a_idx = (int)i;
    }
    if (v_idx < 0 && a_idx < 0) {
        copy_str(out->err_msg, sizeof(out->err_msg), "No video or audio streams found");
        avformat_close_input(&fmt);
        return -1;
    }

    out->fmt_duration_s = (fmt->duration != AV_NOPTS_VALUE && fmt->duration > 0)
        ? ((double)fmt->duration / (double)AV_TIME_BASE) : 0.0;
    out->format_start_time_s = (fmt->start_time != AV_NOPTS_VALUE)
        ? ((double)fmt->start_time / (double)AV_TIME_BASE) : 0.0;

    if (a_idx >= 0) {
        AVStream *as = fmt->streams[a_idx];
        AVCodecParameters *ap = as->codecpar;
        out->has_audio = 1;
        out->audio_sample_rate = ap->sample_rate > 0 ? ap->sample_rate : 48000;
#if LIBAVUTIL_VERSION_MAJOR >= 58 || (LIBAVUTIL_VERSION_MAJOR == 57 && LIBAVUTIL_VERSION_MINOR >= 28)
        out->audio_channels = ap->ch_layout.nb_channels > 0 ? ap->ch_layout.nb_channels : 2;
#else
        out->audio_channels = ap->channels > 0 ? ap->channels : 2;
#endif
        const AVCodecDescriptor *acd = avcodec_descriptor_get(ap->codec_id);
        copy_str(out->audio_codec, sizeof(out->audio_codec), acd ? acd->name : "");
        if (as->start_time != AV_NOPTS_VALUE && as->time_base.den > 0) {
            out->audio_start_time_s = (double)as->start_time * av_q2d(as->time_base);
        }
        if (as->duration != AV_NOPTS_VALUE && as->duration > 0 && as->time_base.den > 0) {
            out->audio_duration_s = (double)as->duration * av_q2d(as->time_base);
        }
    }

    if (v_idx >= 0) {
        AVStream *vs = fmt->streams[v_idx];
        AVCodecParameters *vp = vs->codecpar;
        out->has_video = 1;
        out->width = vp->width;
        out->height = vp->height;
        out->r_fps_num = vs->r_frame_rate.num;
        out->r_fps_den = vs->r_frame_rate.den;
        out->avg_fps_num = vs->avg_frame_rate.num;
        out->avg_fps_den = vs->avg_frame_rate.den;
        out->nb_frames = vs->nb_frames > 0 ? vs->nb_frames : 0;
        out->v_tb_num = vs->time_base.num;
        out->v_tb_den = vs->time_base.den;

        const AVCodecDescriptor *vcd = avcodec_descriptor_get(vp->codec_id);
        copy_str(out->video_codec, sizeof(out->video_codec), vcd ? vcd->name : "");
        const char *pf_name = av_get_pix_fmt_name((enum AVPixelFormat)vp->format);
        copy_str(out->pix_fmt, sizeof(out->pix_fmt), pf_name ? pf_name : "");
        if (vp->color_primaries != AVCOL_PRI_UNSPECIFIED) {
            copy_str(out->color_primaries, sizeof(out->color_primaries), av_color_primaries_name(vp->color_primaries));
        }
        if (vp->color_trc != AVCOL_TRC_UNSPECIFIED) {
            copy_str(out->color_transfer, sizeof(out->color_transfer), av_color_transfer_name(vp->color_trc));
        }
        if (vp->color_space != AVCOL_SPC_UNSPECIFIED) {
            copy_str(out->color_space, sizeof(out->color_space), av_color_space_name(vp->color_space));
        }
        if (vs->duration != AV_NOPTS_VALUE && vs->duration > 0 && vs->time_base.den > 0) {
            out->video_duration_s = (double)vs->duration * av_q2d(vs->time_base);
        }
        if (vs->start_time != AV_NOPTS_VALUE && vs->time_base.den > 0) {
            out->video_start_time_s = (double)vs->start_time * av_q2d(vs->time_base);
        }
        if (vs->metadata) {
            AVDictionaryEntry *e = av_dict_get(vs->metadata, "NUMBER_OF_FRAMES", NULL, AV_DICT_IGNORE_SUFFIX);
            if (!e) e = av_dict_get(vs->metadata, "NUMBER_OF_FRAMES-eng", NULL, AV_DICT_IGNORE_SUFFIX);
            if (e && e->value) {
                int64_t v = strtoll(e->value, NULL, 10);
                if (v > 0) out->meta_nb_frames = v;
            }
        }
        if (scan_packets) {
            size_t cap = 256, len = 0;
            int64_t *pts_arr = (int64_t *)malloc(cap * sizeof(int64_t));
            int64_t *dur_arr = (int64_t *)malloc(cap * sizeof(int64_t));
            AVPacket *pkt = av_packet_alloc();
            if (pts_arr && dur_arr && pkt) {
                while (av_read_frame(fmt, pkt) >= 0) {
                    if (pkt->stream_index == v_idx) {
                        int64_t p = (pkt->pts != AV_NOPTS_VALUE) ? pkt->pts : pkt->dts;
                        if (p != AV_NOPTS_VALUE) {
                            if (len >= cap) {
                                cap *= 2;
                                pts_arr = (int64_t *)realloc(pts_arr, cap * sizeof(int64_t));
                                dur_arr = (int64_t *)realloc(dur_arr, cap * sizeof(int64_t));
                            }
                            pts_arr[len] = p;
                            dur_arr[len] = pkt->duration > 0 ? pkt->duration : 0;
                            len++;
                        }
                    }
                    av_packet_unref(pkt);
                }
                out->pkt_pts = pts_arr;
                out->pkt_durs = dur_arr;
                out->pkt_len = len;
                pts_arr = NULL;
                dur_arr = NULL;
            }
            if (pkt) av_packet_free(&pkt);
            if (pts_arr) free(pts_arr);
            if (dur_arr) free(dur_arr);
        }
    }

    out->ok = 1;
    if (!scan_packets && out->has_video) {
        probe_handoff_store(path, fmt);
    } else {
        avformat_close_input(&fmt);
    }
    return 0;
}

/* ============================================================================
 * 2. Minimal video decoder primitives (state machine & seek policy live in Rust)
 * ============================================================================ */

typedef struct {
    int width;
    int height;
    int64_t tb_num;
    int64_t tb_den;
    int64_t start_pts;
    size_t frame_bytes;
} FrehmAvVideoMeta;

typedef struct {
    AVFormatContext *fmt;
    AVCodecContext *dec;
    struct SwsContext *sws;
    struct SwsContext *bt709_sws;
    AVBufferPool *bt709_pool;
    size_t bt709_pool_buf_size;
    AVPacket *pkt;
    AVFrame *frame;
    int v_idx;
    int width;
    int height;
    int pix_fmt_code;
    enum AVPixelFormat dst_av_fmt;
    enum AVPixelFormat last_src_fmt;
    enum AVPixelFormat last_bt709_src_fmt;
    int drained;
    uint8_t *cur_buf;
    size_t cur_buf_len;
} FrehmAvVideoDec;

static size_t calc_frame_bytes(int w, int h, int code) {
    switch (code) {
        case FREHM_PIX_YUV420P: return (size_t)w * (size_t)h * 3 / 2;
        case FREHM_PIX_BGR0:    return (size_t)w * (size_t)h * 4;
        case FREHM_PIX_GRAY:    return (size_t)w * (size_t)h;
        case FREHM_PIX_RGB24:
        default:                return (size_t)w * (size_t)h * 3;
    }
}

static int map_av_colorspace_to_sws(enum AVColorSpace spc) {
    switch (spc) {
        case AVCOL_SPC_BT709:       return SWS_CS_ITU709;
        case AVCOL_SPC_FCC:         return SWS_CS_FCC;
        case AVCOL_SPC_BT470BG:
        case AVCOL_SPC_SMPTE170M:   return SWS_CS_ITU601;
        case AVCOL_SPC_SMPTE240M:   return SWS_CS_SMPTE240M;
        case AVCOL_SPC_BT2020_NCL:
        case AVCOL_SPC_BT2020_CL:   return SWS_CS_BT2020;
        default:                    return SWS_CS_DEFAULT;
    }
}

void *frehm_av_video_open(const char *path, int pix_fmt_code, FrehmAvVideoMeta *meta_out) {
    av_log_set_level(AV_LOG_QUIET);
    FrehmAvVideoDec *r = (FrehmAvVideoDec *)calloc(1, sizeof(FrehmAvVideoDec));
    if (!r) return NULL;
    r->fmt = probe_handoff_take(path);
    if (!r->fmt) {
        if (avformat_open_input(&r->fmt, path, NULL, NULL) < 0) { free(r); return NULL; }
        if (avformat_find_stream_info(r->fmt, NULL) < 0) { avformat_close_input(&r->fmt); free(r); return NULL; }
    }

    r->v_idx = -1;
    for (unsigned i = 0; i < r->fmt->nb_streams; i++) {
        if (r->fmt->streams[i]->codecpar->codec_type == AVMEDIA_TYPE_VIDEO) {
            r->v_idx = (int)i;
            break;
        }
    }
    if (r->v_idx < 0) { avformat_close_input(&r->fmt); free(r); return NULL; }

    AVStream *vs = r->fmt->streams[r->v_idx];
    const AVCodec *codec = avcodec_find_decoder(vs->codecpar->codec_id);
    if (!codec) { avformat_close_input(&r->fmt); free(r); return NULL; }
    r->dec = avcodec_alloc_context3(codec);
    if (!r->dec || avcodec_parameters_to_context(r->dec, vs->codecpar) < 0) {
        if (r->dec) avcodec_free_context(&r->dec);
        avformat_close_input(&r->fmt);
        free(r);
        return NULL;
    }
    /* Keep multi-threaded decode for HD+ and FFV1, but cap SD non-FFV1 (e.g. 640x360 H.264)
     * to 1 thread to eliminate unnecessary 10-thread DPB memory bloat (0-LSB identical decode). */
    int64_t dec_pixels = (int64_t)vs->codecpar->width * (int64_t)vs->codecpar->height;
    if (dec_pixels > 0 && dec_pixels <= 640 * 480 && vs->codecpar->codec_id != AV_CODEC_ID_FFV1) {
        r->dec->thread_count = 1;
    } else {
        r->dec->thread_count = 0;
    }
    if (avcodec_open2(r->dec, codec, NULL) < 0) {
        avcodec_free_context(&r->dec);
        avformat_close_input(&r->fmt);
        free(r);
        return NULL;
    }

    r->width = vs->codecpar->width;
    r->height = vs->codecpar->height;
    r->pix_fmt_code = pix_fmt_code;
    r->dst_av_fmt = map_pix_fmt(pix_fmt_code);
    r->last_src_fmt = AV_PIX_FMT_NONE;
    r->last_bt709_src_fmt = AV_PIX_FMT_NONE;
    r->pkt = av_packet_alloc();
    r->frame = av_frame_alloc();
    r->cur_buf_len = calc_frame_bytes(r->width, r->height, pix_fmt_code);
    r->cur_buf = NULL; /* Lazy-allocated only when frehm_av_video_convert_current is called */
    if (!r->pkt || !r->frame) {
        if (r->frame) av_frame_free(&r->frame);
        if (r->pkt) av_packet_free(&r->pkt);
        avcodec_free_context(&r->dec);
        avformat_close_input(&r->fmt);
        free(r);
        return NULL;
    }
    if (meta_out) {
        meta_out->width = r->width;
        meta_out->height = r->height;
        meta_out->tb_num = vs->time_base.num;
        meta_out->tb_den = vs->time_base.den;
        meta_out->start_pts = (vs->start_time != AV_NOPTS_VALUE) ? vs->start_time : 0;
        meta_out->frame_bytes = r->cur_buf_len;
    }
    return (void *)r;
}

int frehm_av_video_seek(void *handle, int64_t seek_ts) {
    FrehmAvVideoDec *r = (FrehmAvVideoDec *)handle;
    if (!r) return -1;
    int rc = av_seek_frame(r->fmt, r->v_idx, seek_ts, AVSEEK_FLAG_BACKWARD);
    if (rc < 0) return rc;
    avcodec_flush_buffers(r->dec);
    r->drained = 0;
    return 0;
}

/* Returns: 1 = decoded frame, 0 = EOF, -1 = error. Sets has_pts/out_pts. */
int frehm_av_video_decode_next(void *handle, int *has_pts_out, int64_t *pts_out) {
    FrehmAvVideoDec *r = (FrehmAvVideoDec *)handle;
    if (!r) return -1;
    while (1) {
        int rc = avcodec_receive_frame(r->dec, r->frame);
        if (rc == 0) {
            int64_t p = (r->frame->best_effort_timestamp != AV_NOPTS_VALUE)
                ? r->frame->best_effort_timestamp : r->frame->pts;
            if (has_pts_out) *has_pts_out = (p != AV_NOPTS_VALUE) ? 1 : 0;
            if (pts_out) *pts_out = (p != AV_NOPTS_VALUE) ? p : 0;
            return 1;
        }
        if (rc == AVERROR_EOF) return 0;
        if (rc != AVERROR(EAGAIN)) return -1;
        if (r->drained) return 0;
        int sent = 0;
        while (!sent) {
            int prc = av_read_frame(r->fmt, r->pkt);
            if (prc < 0) {
                avcodec_send_packet(r->dec, NULL);
                r->drained = 1;
                sent = 1;
            } else if (r->pkt->stream_index == r->v_idx) {
                avcodec_send_packet(r->dec, r->pkt);
                av_packet_unref(r->pkt);
                sent = 1;
            } else {
                av_packet_unref(r->pkt);
            }
        }
    }
}

/* SIMD converters may write row padding. Keep packed caller buffers exact
 * and give swscale an aligned AVFrame when rows are not naturally aligned. */
static int scale_to_packed(struct SwsContext *ctx, const uint8_t *const src[],
                           const int strides[], int w, int h, enum AVPixelFormat fmt,
                           uint8_t *dst, size_t capacity) {
    uint8_t *planes[4] = {0};
    int lines[4] = {0};
    int size = av_image_fill_arrays(planes, lines, dst, fmt, w, h, 1);
    if (size < 0 || (size_t)size > capacity) return -1;
    if ((lines[0] | lines[1] | lines[2] | lines[3]) % 32 == 0) {
        return sws_scale(ctx, src, strides, 0, h, planes, lines) == h ? 0 : -1;
    }

    AVFrame *frame = av_frame_alloc();
    if (!frame) return -1;
    frame->format = fmt;
    frame->width = w;
    frame->height = h;
    int ok = av_frame_get_buffer(frame, 64) >= 0 &&
             sws_scale(ctx, src, strides, 0, h, frame->data, frame->linesize) == h &&
             av_image_copy_to_buffer(dst, size, (const uint8_t *const *)frame->data,
                                     frame->linesize, fmt, w, h, 1) == size;
    av_frame_free(&frame);
    return ok ? 0 : -1;
}

/* Convert currently decoded AVFrame into target pixel format buffer and return pointer. */
const uint8_t *frehm_av_video_convert_current(void *handle, size_t *out_len) {
    FrehmAvVideoDec *r = (FrehmAvVideoDec *)handle;
    if (!r || !r->frame) return NULL;
    if (!r->cur_buf) {
        r->cur_buf = (uint8_t *)malloc(r->cur_buf_len);
        if (!r->cur_buf) return NULL;
    }
    if (out_len) *out_len = r->cur_buf_len;
    AVFrame *f = r->frame;
    enum AVPixelFormat src_fmt = (enum AVPixelFormat)f->format;

    if (src_fmt == r->dst_av_fmt) {
        if (r->pix_fmt_code == FREHM_PIX_YUV420P) {
            int w = r->width, h = r->height;
            uint8_t *dst = r->cur_buf;
            for (int y = 0; y < h; y++) memcpy(dst + (size_t)y * (size_t)w, f->data[0] + (size_t)y * (size_t)f->linesize[0], (size_t)w);
            dst += (size_t)w * (size_t)h;
            int cw = w / 2, ch = h / 2;
            for (int y = 0; y < ch; y++) memcpy(dst + (size_t)y * (size_t)cw, f->data[1] + (size_t)y * (size_t)f->linesize[1], (size_t)cw);
            dst += (size_t)cw * (size_t)ch;
            for (int y = 0; y < ch; y++) memcpy(dst + (size_t)y * (size_t)cw, f->data[2] + (size_t)y * (size_t)f->linesize[2], (size_t)cw);
            return r->cur_buf;
        }
        int row_bytes = r->width * (r->pix_fmt_code == FREHM_PIX_BGR0 ? 4 : (r->pix_fmt_code == FREHM_PIX_GRAY ? 1 : 3));
        for (int y = 0; y < r->height; y++) {
            memcpy(r->cur_buf + (size_t)y * (size_t)row_bytes, f->data[0] + (size_t)y * (size_t)f->linesize[0], (size_t)row_bytes);
        }
        return r->cur_buf;
    }

    if (!r->sws || r->last_src_fmt != src_fmt) {
        if (r->sws) sws_freeContext(r->sws);
        r->sws = sws_alloc_context();
        if (r->sws) {
            av_opt_set_int(r->sws, "srcw", r->width, 0);
            av_opt_set_int(r->sws, "srch", r->height, 0);
            av_opt_set_int(r->sws, "src_format", src_fmt, 0);
            av_opt_set_int(r->sws, "dstw", r->width, 0);
            av_opt_set_int(r->sws, "dsth", r->height, 0);
            av_opt_set_int(r->sws, "dst_format", r->dst_av_fmt, 0);
            av_opt_set_int(r->sws, "sws_flags", SWS_BILINEAR, 0);
            av_opt_set_int(r->sws, "threads", 0, 0);
            if (sws_init_context(r->sws, NULL, NULL) < 0) {
                sws_freeContext(r->sws);
                r->sws = sws_getContext(r->width, r->height, src_fmt, r->width, r->height, r->dst_av_fmt, SWS_BILINEAR, NULL, NULL, NULL);
            }
        }
        r->last_src_fmt = src_fmt;
        if (!r->sws) return NULL;
        enum AVColorSpace spc = f->colorspace;
        if (spc == AVCOL_SPC_UNSPECIFIED && r->fmt && r->v_idx >= 0) spc = r->fmt->streams[r->v_idx]->codecpar->color_space;
        enum AVColorRange rng = f->color_range;
        if (rng == AVCOL_RANGE_UNSPECIFIED && r->fmt && r->v_idx >= 0) rng = r->fmt->streams[r->v_idx]->codecpar->color_range;
        int src_range = (rng == AVCOL_RANGE_JPEG) ? 1 : 0;
        int dst_range = (r->dst_av_fmt == AV_PIX_FMT_RGB24 || r->dst_av_fmt == AV_PIX_FMT_BGR0 || r->dst_av_fmt == AV_PIX_FMT_GRAY8) ? 1 : 0;
        sws_setColorspaceDetails(r->sws, sws_getCoefficients(map_av_colorspace_to_sws(spc)), src_range, sws_getCoefficients(SWS_CS_DEFAULT), dst_range, 0, 1 << 16, 1 << 16);
    }

    if (scale_to_packed(r->sws, (const uint8_t *const *)f->data, f->linesize,
                        r->width, r->height, r->dst_av_fmt, r->cur_buf, r->cur_buf_len) < 0)
        return NULL;
    return r->cur_buf;
}

const uint8_t *frehm_av_video_last_buf(void *handle, size_t *out_len) {
    FrehmAvVideoDec *r = (FrehmAvVideoDec *)handle;
    if (!r) return NULL;
    if (out_len) *out_len = r->cur_buf_len;
    return r->cur_buf;
}

typedef struct {
    const uint8_t *y_ptr;
    const uint8_t *u_ptr;
    const uint8_t *v_ptr;
    int y_stride;
    int u_stride;
    int v_stride;
    int width;
    int height;
    int color_matrix; /* 0 = BT.709, 1 = BT.601 */
    int full_range;   /* 0 = TV/MPEG, 1 = PC/JPEG */
} FrehmAvYuv420pView;

/* Zero-copy view into currently decoded AVFrame if it is standard even-dim YUV420P/YUVJ420P
 * with BT.709/BT.601/unspecified matrix and standard chroma location. Returns 1 on hit, 0 on fallback. */
int frehm_av_video_current_yuv420p(void *handle, FrehmAvYuv420pView *out) {
    FrehmAvVideoDec *r = (FrehmAvVideoDec *)handle;
    if (!r || !r->frame || !out) return 0;
    AVFrame *f = r->frame;
    enum AVPixelFormat fmt = (enum AVPixelFormat)f->format;
    if (fmt != AV_PIX_FMT_YUV420P && fmt != AV_PIX_FMT_YUVJ420P) return 0;
    if (r->width <= 0 || r->height <= 0 || (r->width & 1) != 0 || (r->height & 1) != 0) return 0;
    if (!f->data[0] || !f->data[1] || !f->data[2]) return 0;
    if (f->linesize[0] < r->width || f->linesize[1] < r->width / 2 || f->linesize[2] < r->width / 2) return 0;

    enum AVChromaLocation cloc = f->chroma_location;
    if (cloc == AVCHROMA_LOC_UNSPECIFIED && r->fmt && r->v_idx >= 0) {
        cloc = r->fmt->streams[r->v_idx]->codecpar->chroma_location;
    }
    if (cloc != AVCHROMA_LOC_UNSPECIFIED && cloc != AVCHROMA_LOC_LEFT && cloc != AVCHROMA_LOC_CENTER) {
        return 0;
    }

    enum AVColorSpace spc = f->colorspace;
    if (spc == AVCOL_SPC_UNSPECIFIED && r->fmt && r->v_idx >= 0) {
        spc = r->fmt->streams[r->v_idx]->codecpar->color_space;
    }
    int cmat = -1;
    if (spc == AVCOL_SPC_BT709) {
        cmat = 0;
    } else if (spc == AVCOL_SPC_BT470BG || spc == AVCOL_SPC_SMPTE170M || spc == AVCOL_SPC_UNSPECIFIED) {
        cmat = 1;
    } else {
        return 0;
    }

    enum AVColorRange rng = f->color_range;
    if (rng == AVCOL_RANGE_UNSPECIFIED && r->fmt && r->v_idx >= 0) {
        rng = r->fmt->streams[r->v_idx]->codecpar->color_range;
    }
    int full_rng = (fmt == AV_PIX_FMT_YUVJ420P || rng == AVCOL_RANGE_JPEG) ? 1 : 0;

    out->y_ptr = f->data[0];
    out->u_ptr = f->data[1];
    out->v_ptr = f->data[2];
    out->y_stride = f->linesize[0];
    out->u_stride = f->linesize[1];
    out->v_stride = f->linesize[2];
    out->width = r->width;
    out->height = r->height;
    out->color_matrix = cmat;
    out->full_range = full_rng;
    return 1;
}

/* Directly convert currently decoded YUV420P AVFrame into a caller-supplied packed
 * BT.709 TV-range YUV420P buffer using SWS_BICUBIC (threads=1), matching FFmpeg CLI
 * `auto_scale_0` 0-LSB while eliminating intermediate planar copies and extra SWS threads.
 * Returns 1 on success, 0 if fallback is required, -1 on error. */
int frehm_av_video_convert_current_yuv420p_bt709(void *handle, uint8_t *dst_buf, size_t dst_len) {
    FrehmAvVideoDec *r = (FrehmAvVideoDec *)handle;
    if (!r || !r->frame || !dst_buf) return 0;
    AVFrame *f = r->frame;
    enum AVPixelFormat src_fmt = (enum AVPixelFormat)f->format;
    if (src_fmt != AV_PIX_FMT_YUV420P && src_fmt != AV_PIX_FMT_YUVJ420P) return 0;
    if ((r->width & 1) != 0 || (r->height & 1) != 0) return 0;
    size_t need = (size_t)r->width * (size_t)r->height * 3 / 2;
    if (dst_len < need) return 0;

    if (!r->bt709_sws || r->last_bt709_src_fmt != src_fmt) {
        if (r->bt709_sws) sws_freeContext(r->bt709_sws);
        r->bt709_sws = sws_alloc_context();
        if (r->bt709_sws) {
            av_opt_set_int(r->bt709_sws, "srcw", r->width, 0);
            av_opt_set_int(r->bt709_sws, "srch", r->height, 0);
            av_opt_set_int(r->bt709_sws, "src_format", AV_PIX_FMT_YUV420P, 0);
            av_opt_set_int(r->bt709_sws, "dstw", r->width, 0);
            av_opt_set_int(r->bt709_sws, "dsth", r->height, 0);
            av_opt_set_int(r->bt709_sws, "dst_format", AV_PIX_FMT_YUV420P, 0);
            av_opt_set_int(r->bt709_sws, "sws_flags", SWS_BICUBIC, 0);
            av_opt_set_int(r->bt709_sws, "threads", 1, 0);
            if (sws_init_context(r->bt709_sws, NULL, NULL) < 0) {
                sws_freeContext(r->bt709_sws);
                r->bt709_sws = sws_getContext(r->width, r->height, AV_PIX_FMT_YUV420P, r->width, r->height, AV_PIX_FMT_YUV420P, SWS_BICUBIC, NULL, NULL, NULL);
            }
        }
        r->last_bt709_src_fmt = src_fmt;
        if (!r->bt709_sws) return -1;
        sws_setColorspaceDetails(
            r->bt709_sws,
            sws_getCoefficients(SWS_CS_DEFAULT),
            0,
            sws_getCoefficients(SWS_CS_ITU709),
            0,
            0,
            1 << 16,
            1 << 16
        );
    }

    return scale_to_packed(r->bt709_sws, (const uint8_t *const *)f->data, f->linesize,
                           r->width, r->height, AV_PIX_FMT_YUV420P, dst_buf, dst_len) == 0 ? 1 : -1;
}

/* Convert currently decoded YUV420P AVFrame directly into a newly allocated BT.709 TV
 * AVFrame for zero-copy handoff into `frehm_av_enc_write_avframe`. */
void *frehm_av_video_convert_bt709_avframe(void *handle) {
    FrehmAvVideoDec *r = (FrehmAvVideoDec *)handle;
    if (!r || !r->frame) return NULL;
    AVFrame *f = r->frame;
    enum AVPixelFormat src_fmt = (enum AVPixelFormat)f->format;
    if (src_fmt != AV_PIX_FMT_YUV420P && src_fmt != AV_PIX_FMT_YUVJ420P) return NULL;
    if (r->width <= 0 || r->height <= 0 || (r->width & 1) != 0 || (r->height & 1) != 0) return NULL;

    if (!r->bt709_sws || r->last_bt709_src_fmt != src_fmt) {
        if (r->bt709_sws) sws_freeContext(r->bt709_sws);
        r->bt709_sws = sws_alloc_context();
        if (r->bt709_sws) {
            av_opt_set_int(r->bt709_sws, "srcw", r->width, 0);
            av_opt_set_int(r->bt709_sws, "srch", r->height, 0);
            av_opt_set_int(r->bt709_sws, "src_format", AV_PIX_FMT_YUV420P, 0);
            av_opt_set_int(r->bt709_sws, "dstw", r->width, 0);
            av_opt_set_int(r->bt709_sws, "dsth", r->height, 0);
            av_opt_set_int(r->bt709_sws, "dst_format", AV_PIX_FMT_YUV420P, 0);
            av_opt_set_int(r->bt709_sws, "sws_flags", SWS_BICUBIC, 0);
            av_opt_set_int(r->bt709_sws, "threads", 1, 0);
            if (sws_init_context(r->bt709_sws, NULL, NULL) < 0) {
                sws_freeContext(r->bt709_sws);
                r->bt709_sws = sws_getContext(r->width, r->height, AV_PIX_FMT_YUV420P, r->width, r->height, AV_PIX_FMT_YUV420P, SWS_BICUBIC, NULL, NULL, NULL);
            }
        }
        r->last_bt709_src_fmt = src_fmt;
        if (!r->bt709_sws) return NULL;
        sws_setColorspaceDetails(
            r->bt709_sws,
            sws_getCoefficients(SWS_CS_DEFAULT),
            0,
            sws_getCoefficients(SWS_CS_ITU709),
            0,
            0,
            1 << 16,
            1 << 16
        );
    }

    AVFrame *out = av_frame_alloc();
    if (!out) return NULL;
    out->format = AV_PIX_FMT_YUV420P;
    out->width = r->width;
    out->height = r->height;
    out->color_primaries = AVCOL_PRI_BT709;
    out->color_trc = AVCOL_TRC_BT709;
    out->colorspace = AVCOL_SPC_BT709;
    out->color_range = AVCOL_RANGE_MPEG;

    int y_stride = (r->width + 31) & ~31;
    int uv_stride = ((r->width / 2) + 31) & ~31;
    size_t y_bytes = (size_t)y_stride * (size_t)r->height;
    size_t uv_bytes = (size_t)uv_stride * (size_t)(r->height / 2);
    size_t total_bytes = y_bytes + uv_bytes * 2 + 64;
    if (!r->bt709_pool || r->bt709_pool_buf_size != total_bytes) {
        if (r->bt709_pool) av_buffer_pool_uninit(&r->bt709_pool);
        r->bt709_pool = av_buffer_pool_init(total_bytes, av_buffer_alloc);
        r->bt709_pool_buf_size = total_bytes;
    }
    AVBufferRef *buf_ref = r->bt709_pool ? av_buffer_pool_get(r->bt709_pool) : NULL;
    if (buf_ref) {
        out->buf[0] = buf_ref;
        out->data[0] = buf_ref->data;
        out->data[1] = buf_ref->data + y_bytes;
        out->data[2] = buf_ref->data + y_bytes + uv_bytes;
        out->linesize[0] = y_stride;
        out->linesize[1] = uv_stride;
        out->linesize[2] = uv_stride;
    } else if (av_frame_get_buffer(out, 32) < 0) {
        av_frame_free(&out);
        return NULL;
    }
    int h = sws_scale(r->bt709_sws, (const uint8_t * const *)f->data, f->linesize, 0, r->height, out->data, out->linesize);
    if (h != r->height) {
        av_frame_free(&out);
        return NULL;
    }
    return (void *)out;
}

void frehm_av_frame_free_raw(void *frame_ptr) {
    if (!frame_ptr) return;
    AVFrame *f = (AVFrame *)frame_ptr;
    av_frame_free(&f);
}

void frehm_av_video_close(void *handle) {
    FrehmAvVideoDec *r = (FrehmAvVideoDec *)handle;
    if (!r) return;
    if (r->sws) sws_freeContext(r->sws);
    if (r->bt709_sws) sws_freeContext(r->bt709_sws);
    if (r->bt709_pool) av_buffer_pool_uninit(&r->bt709_pool);
    if (r->frame) av_frame_free(&r->frame);
    if (r->pkt) av_packet_free(&r->pkt);
    if (r->dec) avcodec_free_context(&r->dec);
    if (r->fmt) avformat_close_input(&r->fmt);
    if (r->cur_buf) free(r->cur_buf);
    free(r);
}

/* ============================================================================
 * 3. Minimal audio stream window decoder (channel duplication & slicing in Rust)
 * ============================================================================ */

int frehm_av_audio_decode_window(
    const char *path,
    double seek_preroll_sec,
    int do_seek,
    int target_sr,
    int64_t max_raw_frames,
    int16_t **out_pcm_i16,
    size_t *out_frames,
    int *out_channels,
    double *out_stream_start_s,
    double *out_first_pts_s
) {
    *out_pcm_i16 = NULL;
    *out_frames = 0;
    *out_channels = 2;
    *out_stream_start_s = 0.0;
    *out_first_pts_s = 0.0;
    av_log_set_level(AV_LOG_QUIET);

    AVFormatContext *fmt = NULL;
    if (avformat_open_input(&fmt, path, NULL, NULL) < 0) return -1;
    if (avformat_find_stream_info(fmt, NULL) < 0) { avformat_close_input(&fmt); return -1; }

    int a_idx = -1;
    for (unsigned i = 0; i < fmt->nb_streams; i++) {
        if (fmt->streams[i]->codecpar->codec_type == AVMEDIA_TYPE_AUDIO) { a_idx = (int)i; break; }
    }
    if (a_idx < 0) { avformat_close_input(&fmt); return 0; }

    AVStream *as = fmt->streams[a_idx];
    const AVCodec *codec = avcodec_find_decoder(as->codecpar->codec_id);
    if (!codec) { avformat_close_input(&fmt); return -1; }
    AVCodecContext *dec = avcodec_alloc_context3(codec);
    if (!dec || avcodec_parameters_to_context(dec, as->codecpar) < 0 || avcodec_open2(dec, codec, NULL) < 0) {
        if (dec) avcodec_free_context(&dec);
        avformat_close_input(&fmt);
        return -1;
    }

    SwrContext *swr = NULL;
    int decode_ch = 2;
#if LIBSWRESAMPLE_VERSION_MAJOR >= 4
    AVChannelLayout in_ch = dec->ch_layout;
    if (in_ch.nb_channels <= 0) av_channel_layout_default(&in_ch, 2);
    decode_ch = (in_ch.nb_channels == 1) ? 1 : 2;
    AVChannelLayout out_ch = (decode_ch == 1) ? (AVChannelLayout)AV_CHANNEL_LAYOUT_MONO : (AVChannelLayout)AV_CHANNEL_LAYOUT_STEREO;
    if (swr_alloc_set_opts2(&swr, &out_ch, AV_SAMPLE_FMT_S16, target_sr, &in_ch, dec->sample_fmt, dec->sample_rate, 0, NULL) < 0 || swr_init(swr) < 0) {
        if (swr) swr_free(&swr); avcodec_free_context(&dec); avformat_close_input(&fmt); return -1;
    }
#else
    decode_ch = (dec->channels == 1) ? 1 : 2;
    int64_t in_l = dec->channel_layout ? (int64_t)dec->channel_layout : av_get_default_channel_layout(dec->channels > 0 ? dec->channels : 2);
    int64_t out_l = (decode_ch == 1) ? AV_CH_LAYOUT_MONO : AV_CH_LAYOUT_STEREO;
    swr = swr_alloc_set_opts(NULL, out_l, AV_SAMPLE_FMT_S16, target_sr, in_l, dec->sample_fmt, dec->sample_rate, 0, NULL);
    if (!swr || swr_init(swr) < 0) {
        if (swr) swr_free(&swr); avcodec_free_context(&dec); avformat_close_input(&fmt); return -1;
    }
#endif
    *out_channels = decode_ch;

    double tb_d = (as->time_base.num > 0 && as->time_base.den > 0) ? av_q2d(as->time_base) : 0.0;
    double a_start_s = (as->start_time != AV_NOPTS_VALUE && tb_d > 0.0) ? ((double)as->start_time * tb_d) : 0.0;
    *out_stream_start_s = a_start_s;
    *out_first_pts_s = a_start_s;

    if (do_seek && tb_d > 0.0) {
        double target_s = a_start_s + seek_preroll_sec;
        if (target_s < a_start_s) target_s = a_start_s;
        int64_t seek_ts = (int64_t)(target_s / tb_d);
        if (av_seek_frame(fmt, a_idx, seek_ts, AVSEEK_FLAG_BACKWARD) >= 0) avcodec_flush_buffers(dec);
    }

    size_t cap = (max_raw_frames > 0) ? (size_t)max_raw_frames + 4096 : 65536;
    int16_t *buf = (int16_t *)malloc(cap * (size_t)decode_ch * sizeof(int16_t));
    size_t out_len = 0;
    int got_first_pts = 0;
    AVPacket *pkt = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();
    int done = 0;

    while (!done) {
        int prc = av_read_frame(fmt, pkt);
        int send_rc;
        if (prc < 0) { send_rc = avcodec_send_packet(dec, NULL); done = 1; }
        else if (pkt->stream_index != a_idx) { av_packet_unref(pkt); continue; }
        else { send_rc = avcodec_send_packet(dec, pkt); av_packet_unref(pkt); }
        if (send_rc < 0 && send_rc != AVERROR_EOF) break;

        while (1) {
            int rrc = avcodec_receive_frame(dec, frame);
            if (rrc == AVERROR(EAGAIN) || rrc == AVERROR_EOF) break;
            if (rrc < 0) { done = 1; break; }
            if (!got_first_pts) {
                if (frame->best_effort_timestamp != AV_NOPTS_VALUE && tb_d > 0.0) *out_first_pts_s = (double)frame->best_effort_timestamp * tb_d;
                else if (frame->pts != AV_NOPTS_VALUE && tb_d > 0.0) *out_first_pts_s = (double)frame->pts * tb_d;
                got_first_pts = 1;
            }
            int64_t delay = swr_get_delay(swr, dec->sample_rate);
            int max_conv = (int)av_rescale_rnd(delay + frame->nb_samples, target_sr, dec->sample_rate, AV_ROUND_UP);
            if (max_conv <= 0) continue;
            if (out_len + (size_t)max_conv > cap) {
                while (out_len + (size_t)max_conv > cap) cap *= 2;
                buf = (int16_t *)realloc(buf, cap * (size_t)decode_ch * sizeof(int16_t));
            }
            uint8_t *out_planes[1] = { (uint8_t *)(buf + out_len * (size_t)decode_ch) };
            int conv = swr_convert(swr, out_planes, max_conv, (const uint8_t **)frame->data, frame->nb_samples);
            if (conv > 0) {
                out_len += (size_t)conv;
                if (max_raw_frames > 0 && (int64_t)out_len >= max_raw_frames) { done = 1; break; }
            }
        }
    }

    av_frame_free(&frame);
    av_packet_free(&pkt);
    swr_free(&swr);
    avcodec_free_context(&dec);
    avformat_close_input(&fmt);

    *out_pcm_i16 = buf;
    *out_frames = out_len;
    return 0;
}

void frehm_av_free_i16(int16_t *ptr) {
    if (ptr) free(ptr);
}

/* ============================================================================
 * 4. Minimal in-process Video+Audio Encoder / Muxer C-ABI (zero libavfilter)
 * ============================================================================ */

typedef struct {
    const char *output_path;
    int width;
    int height;
    int fps_num;
    int fps_den;
    int in_pix_fmt_code;   /* 0=rgb24, 1=yuv420p, 2=bgr0, 3=gray */
    int out_pix_fmt_code;  /* 0=rgb24, 1=yuv420p, 2=bgr0, 3=gray, 4=yuv444p */
    int codec_kind;        /* 0=libx264, 1=ffv1 */
    const char *preset;
    int crf;
    int lossless;
    int gop;
    int bframes;
    int timescale;
    int is_mkv;
    int is_chunk_encode;
    int has_audio;
    int audio_codec_kind;  /* 0=aac, 1=pcm_s16le */
    int audio_sample_rate;
    int audio_channels;
    int64_t audio_bitrate_bps;
} FrehmAvEncConfig;

typedef struct {
    AVFormatContext *oc;
    AVStream *vs;
    AVCodecContext *vctx;
    AVFrame *vframe;
    struct SwsContext *sws;
    enum AVPixelFormat in_fmt;
    enum AVPixelFormat out_fmt;
    int width;
    int height;
    int in_pix_fmt_code;
    int out_pix_fmt_code;
    int64_t video_pts;
    int is_mkv;

    int has_audio;
    AVStream *as;
    AVCodecContext *actx;
    AVFrame *aframe;
    int audio_codec_kind;
    int audio_channels;
    int64_t audio_pts;
    int16_t *audio_fifo;
    size_t audio_fifo_len;
    size_t audio_fifo_cap;

    AVPacket *pkt;
    int header_written;
} FrehmAvEncoder;

static enum AVPixelFormat map_enc_pix_fmt(int code) {
    switch (code) {
        case 1: return AV_PIX_FMT_YUV420P;
        case 2: return AV_PIX_FMT_BGR0;
        case 3: return AV_PIX_FMT_GRAY8;
        case 4: return AV_PIX_FMT_YUV444P;
        case 0:
        default: return AV_PIX_FMT_RGB24;
    }
}

static int enc_drain_packets(FrehmAvEncoder *e, AVCodecContext *ctx, AVStream *st) {
    while (1) {
        int rc = avcodec_receive_packet(ctx, e->pkt);
        if (rc == AVERROR(EAGAIN) || rc == AVERROR_EOF) return 0;
        if (rc < 0) return rc;
        av_packet_rescale_ts(e->pkt, ctx->time_base, st->time_base);
        e->pkt->stream_index = st->index;
        int wrc = av_interleaved_write_frame(e->oc, e->pkt);
        av_packet_unref(e->pkt);
        if (wrc < 0) return wrc;
    }
}

static void enc_destroy(FrehmAvEncoder *e) {
    if (!e) return;
    if (e->sws) sws_freeContext(e->sws);
    if (e->vframe) av_frame_free(&e->vframe);
    if (e->aframe) av_frame_free(&e->aframe);
    if (e->pkt) av_packet_free(&e->pkt);
    if (e->vctx) avcodec_free_context(&e->vctx);
    if (e->actx) avcodec_free_context(&e->actx);
    if (e->oc) {
        if (!(e->oc->oformat->flags & AVFMT_NOFILE) && e->oc->pb) {
            avio_closep(&e->oc->pb);
        }
        avformat_free_context(e->oc);
    }
    if (e->audio_fifo) free(e->audio_fifo);
    free(e);
}

void *frehm_av_enc_open(const FrehmAvEncConfig *cfg, char *err_buf, size_t err_buf_len) {
    av_log_set_level(AV_LOG_QUIET);
    if (err_buf && err_buf_len > 0) err_buf[0] = '\0';
    if (!cfg || !cfg->output_path || cfg->width <= 0 || cfg->height <= 0) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Invalid encoder config");
        return NULL;
    }

    FrehmAvEncoder *e = (FrehmAvEncoder *)calloc(1, sizeof(FrehmAvEncoder));
    if (!e) return NULL;
    e->width = cfg->width;
    e->height = cfg->height;
    e->in_pix_fmt_code = cfg->in_pix_fmt_code;
    e->out_pix_fmt_code = cfg->out_pix_fmt_code;
    e->in_fmt = map_enc_pix_fmt(cfg->in_pix_fmt_code);
    e->out_fmt = map_enc_pix_fmt(cfg->out_pix_fmt_code);
    e->is_mkv = cfg->is_mkv;
    e->has_audio = cfg->has_audio;
    e->audio_codec_kind = cfg->audio_codec_kind;
    e->audio_channels = (cfg->audio_channels == 1) ? 1 : 2;

    const char *fmt_name = cfg->is_mkv ? "matroska" : "mp4";
    if (avformat_alloc_output_context2(&e->oc, NULL, fmt_name, cfg->output_path) < 0 || !e->oc) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avformat_alloc_output_context2 failed");
        enc_destroy(e);
        return NULL;
    }

    const AVCodec *vcodec = (cfg->codec_kind == 1)
        ? avcodec_find_encoder_by_name("ffv1")
        : avcodec_find_encoder_by_name("libx264");
    if (!vcodec) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Video encoder not found (kind=%d)", cfg->codec_kind);
        enc_destroy(e);
        return NULL;
    }

    e->vs = avformat_new_stream(e->oc, NULL);
    e->vctx = avcodec_alloc_context3(vcodec);
    if (!e->vs || !e->vctx) {
        enc_destroy(e);
        return NULL;
    }

    e->vctx->width = cfg->width;
    e->vctx->height = cfg->height;
    e->vctx->pix_fmt = e->out_fmt;
    e->vctx->time_base = (AVRational){cfg->fps_den, cfg->fps_num};
    e->vctx->framerate = (AVRational){cfg->fps_num, cfg->fps_den};
    e->vctx->sample_aspect_ratio = (AVRational){1, 1};
    e->vctx->thread_count = 0;

    if (cfg->codec_kind == 1) {
        /* FFV1 lossless level 3 */
        e->vctx->level = 3;
        av_opt_set_int(e->vctx->priv_data, "level", 3, 0);
        e->vctx->gop_size = 1;
    } else {
        /* libx264 */
        if (cfg->lossless) {
            av_opt_set(e->vctx->priv_data, "preset", "ultrafast", 0);
            av_opt_set(e->vctx->priv_data, "qp", "0", 0);
        } else {
            char crf_s[32];
            snprintf(crf_s, sizeof(crf_s), "%d", cfg->crf);
            av_opt_set(e->vctx->priv_data, "preset", cfg->preset ? cfg->preset : "medium", 0);
            av_opt_set(e->vctx->priv_data, "crf", crf_s, 0);
            /* For short SD cached chunks (<=640x480, gop<=30, e.g. VEB B07/B08), use slice-based
             * threading with bounded lookahead (threads<=4, sliced-threads=1, rc-lookahead=10,
             * sync-lookahead=0) instead of 15 frame-thread + 40-frame lookahead pools, cutting
             * encoder RSS by ~32 MiB while maintaining or improving speed and PSNR.
             * Non-chunk and HD+ renders keep exact default parameters for 0-LSB parity. */
            int64_t enc_pixels = (int64_t)cfg->width * (int64_t)cfg->height;
            int sd_short_chunk = (cfg->is_chunk_encode && !cfg->is_mkv && enc_pixels > 0
                && enc_pixels <= 640 * 480 && cfg->gop > 0 && cfg->gop <= 30);
            if (sd_short_chunk) {
                int ncpu = av_cpu_count();
                if (ncpu > 4) {
                    e->vctx->thread_count = 4;
                }
                av_opt_set(e->vctx->priv_data, "x264-params",
                    "sar=1/1:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off:scenecut=0:sliced-threads=1:rc-lookahead=6:sync-lookahead=0", 0);
            } else {
                av_opt_set(e->vctx->priv_data, "x264-params",
                    "sar=1/1:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off:scenecut=0", 0);
            }
            e->vctx->gop_size = cfg->gop > 0 ? cfg->gop : 60;
            e->vctx->keyint_min = e->vctx->gop_size;
            e->vctx->max_b_frames = cfg->bframes >= 0 ? cfg->bframes : 0;
            e->vctx->color_primaries = AVCOL_PRI_BT709;
            e->vctx->color_trc = AVCOL_TRC_BT709;
            e->vctx->colorspace = AVCOL_SPC_BT709;
            e->vctx->color_range = AVCOL_RANGE_MPEG;
        }
    }

    if (e->oc->oformat->flags & AVFMT_GLOBALHEADER) {
        e->vctx->flags |= AV_CODEC_FLAG_GLOBAL_HEADER;
    }

    int orc = avcodec_open2(e->vctx, vcodec, NULL);
    if (orc < 0) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avcodec_open2(video) failed rc=%d", orc);
        enc_destroy(e);
        return NULL;
    }
    if (avcodec_parameters_from_context(e->vs->codecpar, e->vctx) < 0) {
        enc_destroy(e);
        return NULL;
    }
    e->vs->avg_frame_rate = (AVRational){cfg->fps_num, cfg->fps_den};
    e->vs->sample_aspect_ratio = (AVRational){1, 1};
    e->vs->time_base = cfg->is_mkv
        ? (AVRational){1, 1000}
        : (AVRational){1, cfg->timescale > 0 ? cfg->timescale : 30000};

    if (e->has_audio) {
        const AVCodec *acodec = (cfg->audio_codec_kind == 1)
            ? avcodec_find_encoder(AV_CODEC_ID_PCM_S16LE)
            : avcodec_find_encoder_by_name("aac");
        if (!acodec && cfg->audio_codec_kind == 0) {
            acodec = avcodec_find_encoder(AV_CODEC_ID_AAC);
        }
        if (!acodec) {
            if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Audio encoder not found");
            enc_destroy(e);
            return NULL;
        }
        e->as = avformat_new_stream(e->oc, NULL);
        e->actx = avcodec_alloc_context3(acodec);
        if (!e->as || !e->actx) {
            enc_destroy(e);
            return NULL;
        }
        e->actx->sample_rate = cfg->audio_sample_rate > 0 ? cfg->audio_sample_rate : 48000;
        e->actx->time_base = (AVRational){1, e->actx->sample_rate};
        e->actx->sample_fmt = (cfg->audio_codec_kind == 1) ? AV_SAMPLE_FMT_S16 : AV_SAMPLE_FMT_FLTP;
        if (cfg->audio_codec_kind == 0) {
            e->actx->bit_rate = cfg->audio_bitrate_bps > 0 ? cfg->audio_bitrate_bps : 192000;
        }
#if LIBSWRESAMPLE_VERSION_MAJOR >= 4
        av_channel_layout_default(&e->actx->ch_layout, e->audio_channels);
#else
        e->actx->channels = e->audio_channels;
        e->actx->channel_layout = av_get_default_channel_layout(e->audio_channels);
#endif
        if (e->oc->oformat->flags & AVFMT_GLOBALHEADER) {
            e->actx->flags |= AV_CODEC_FLAG_GLOBAL_HEADER;
        }
        if (avcodec_open2(e->actx, acodec, NULL) < 0) {
            if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avcodec_open2(audio) failed");
            enc_destroy(e);
            return NULL;
        }
        if (avcodec_parameters_from_context(e->as->codecpar, e->actx) < 0) {
            enc_destroy(e);
            return NULL;
        }
        e->as->time_base = (AVRational){1, e->actx->sample_rate};
        e->aframe = av_frame_alloc();
        if (!e->aframe) {
            enc_destroy(e);
            return NULL;
        }
    }

    e->vframe = av_frame_alloc();
    e->pkt = av_packet_alloc();
    if (!e->vframe || !e->pkt) {
        enc_destroy(e);
        return NULL;
    }
    e->vframe->format = e->out_fmt;
    e->vframe->width = cfg->width;
    e->vframe->height = cfg->height;
    if (!cfg->lossless && cfg->codec_kind == 0) {
        e->vframe->color_primaries = AVCOL_PRI_BT709;
        e->vframe->color_trc = AVCOL_TRC_BT709;
        e->vframe->colorspace = AVCOL_SPC_BT709;
        e->vframe->color_range = AVCOL_RANGE_MPEG;
    }
    /* Lazy-allocate e->vframe pixel buffer on first frehm_av_enc_write_video_frame call
     * so zero-copy AVFrame submission (frehm_av_enc_write_avframe) avoids unused allocation. */

    if (!(e->oc->oformat->flags & AVFMT_NOFILE)) {
        if (avio_open(&e->oc->pb, cfg->output_path, AVIO_FLAG_WRITE) < 0) {
            if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avio_open failed for output");
            enc_destroy(e);
            return NULL;
        }
    }

    AVDictionary *mux_opts = NULL;
    if (!cfg->is_mkv) {
        char ts_s[32];
        snprintf(ts_s, sizeof(ts_s), "%d", cfg->timescale > 0 ? cfg->timescale : 30000);
        av_dict_set(&mux_opts, "movflags", "+faststart", 0);
        av_dict_set(&mux_opts, "video_track_timescale", ts_s, 0);
    }
    int hrc = avformat_write_header(e->oc, &mux_opts);
    av_dict_free(&mux_opts);
    if (hrc < 0) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avformat_write_header failed rc=%d", hrc);
        enc_destroy(e);
        return NULL;
    }
    e->header_written = 1;
    return (void *)e;
}

int frehm_av_enc_write_video_frame(void *handle, const uint8_t *raw_data, size_t raw_len) {
    FrehmAvEncoder *e = (FrehmAvEncoder *)handle;
    if (!e || !raw_data || raw_len == 0) return -1;
    if (!e->vframe->buf[0]) {
        if (av_frame_get_buffer(e->vframe, 32) < 0) return -1;
    }
    if (av_frame_make_writable(e->vframe) < 0) return -1;

    if (e->in_fmt == e->out_fmt) {
        if (e->out_fmt == AV_PIX_FMT_YUV420P) {
            int w = e->width, h = e->height, cw = w / 2, ch = h / 2;
            const uint8_t *src = raw_data;
            for (int y = 0; y < h; y++) {
                memcpy(e->vframe->data[0] + (size_t)y * (size_t)e->vframe->linesize[0], src + (size_t)y * (size_t)w, (size_t)w);
            }
            src += (size_t)w * (size_t)h;
            for (int y = 0; y < ch; y++) {
                memcpy(e->vframe->data[1] + (size_t)y * (size_t)e->vframe->linesize[1], src + (size_t)y * (size_t)cw, (size_t)cw);
            }
            src += (size_t)cw * (size_t)ch;
            for (int y = 0; y < ch; y++) {
                memcpy(e->vframe->data[2] + (size_t)y * (size_t)e->vframe->linesize[2], src + (size_t)y * (size_t)cw, (size_t)cw);
            }
        } else {
            int bpp = (e->out_fmt == AV_PIX_FMT_BGR0) ? 4 : (e->out_fmt == AV_PIX_FMT_GRAY8 ? 1 : 3);
            size_t row_bytes = (size_t)e->width * (size_t)bpp;
            for (int y = 0; y < e->height; y++) {
                memcpy(e->vframe->data[0] + (size_t)y * (size_t)e->vframe->linesize[0], raw_data + (size_t)y * row_bytes, row_bytes);
            }
        }
    } else {
        if (!e->sws) {
            e->sws = sws_alloc_context();
            if (e->sws) {
                av_opt_set_int(e->sws, "srcw", e->width, 0);
                av_opt_set_int(e->sws, "srch", e->height, 0);
                av_opt_set_int(e->sws, "src_format", e->in_fmt, 0);
                av_opt_set_int(e->sws, "dstw", e->width, 0);
                av_opt_set_int(e->sws, "dsth", e->height, 0);
                av_opt_set_int(e->sws, "dst_format", e->out_fmt, 0);
                av_opt_set_int(e->sws, "sws_flags", SWS_BICUBIC, 0);
                av_opt_set_int(e->sws, "threads", 0, 0);
                if (sws_init_context(e->sws, NULL, NULL) < 0) {
                    sws_freeContext(e->sws);
                    e->sws = sws_getContext(e->width, e->height, e->in_fmt, e->width, e->height, e->out_fmt, SWS_BICUBIC, NULL, NULL, NULL);
                }
            }
            if (!e->sws) return -1;
            int src_range = (e->in_fmt == AV_PIX_FMT_RGB24 || e->in_fmt == AV_PIX_FMT_BGR0 || e->in_fmt == AV_PIX_FMT_GRAY8) ? 1 : 0;
            int dst_cs = (!e->is_mkv && e->out_fmt == AV_PIX_FMT_YUV420P) ? SWS_CS_ITU709 : SWS_CS_DEFAULT;
            int dst_range = (e->out_fmt == AV_PIX_FMT_RGB24 || e->out_fmt == AV_PIX_FMT_BGR0 || e->out_fmt == AV_PIX_FMT_GRAY8) ? 1 : 0;
            sws_setColorspaceDetails(e->sws, sws_getCoefficients(SWS_CS_DEFAULT), src_range, sws_getCoefficients(dst_cs), dst_range, 0, 1 << 16, 1 << 16);
        }
        uint8_t *src_data[4] = {0};
        int src_linesize[4] = {0};
        av_image_fill_arrays(src_data, src_linesize, raw_data, e->in_fmt, e->width, e->height, 1);
        sws_scale(e->sws, (const uint8_t * const *)src_data, src_linesize, 0, e->height, e->vframe->data, e->vframe->linesize);
    }

    e->vframe->pts = e->video_pts++;
    int src = avcodec_send_frame(e->vctx, e->vframe);
    if (src < 0) return src;
    return enc_drain_packets(e, e->vctx, e->vs);
}

/* Zero-copy AVFrame submission: takes ownership of `frame_ptr`, sends directly to
 * encoder without intermediate planar memcpy, then releases the caller's AVFrame. */
int frehm_av_enc_write_avframe(void *handle, void *frame_ptr) {
    FrehmAvEncoder *e = (FrehmAvEncoder *)handle;
    AVFrame *f = (AVFrame *)frame_ptr;
    if (!e || !f) {
        if (f) av_frame_free(&f);
        return -1;
    }
    f->pts = e->video_pts++;
    int src = avcodec_send_frame(e->vctx, f);
    av_frame_free(&f);
    if (src < 0) return src;
    return enc_drain_packets(e, e->vctx, e->vs);
}

static int enc_send_audio_block(FrehmAvEncoder *e, const int16_t *pcm_i16, int nb_samples) {
    av_frame_unref(e->aframe);
    e->aframe->format = e->actx->sample_fmt;
    e->aframe->sample_rate = e->actx->sample_rate;
    e->aframe->nb_samples = nb_samples;
#if LIBSWRESAMPLE_VERSION_MAJOR >= 4
    av_channel_layout_copy(&e->aframe->ch_layout, &e->actx->ch_layout);
#else
    e->aframe->channels = e->audio_channels;
    e->aframe->channel_layout = e->actx->channel_layout;
#endif
    if (av_frame_get_buffer(e->aframe, 0) < 0) return -1;
    if (e->audio_codec_kind == 1) {
        memcpy(e->aframe->data[0], pcm_i16, (size_t)nb_samples * (size_t)e->audio_channels * sizeof(int16_t));
    } else {
        /* AV_SAMPLE_FMT_FLTP */
        if (e->audio_channels == 1) {
            float *ch0 = (float *)e->aframe->data[0];
            for (int i = 0; i < nb_samples; i++) ch0[i] = (float)pcm_i16[i] / 32768.0f;
        } else {
            float *ch0 = (float *)e->aframe->data[0];
            float *ch1 = (float *)e->aframe->data[1];
            for (int i = 0; i < nb_samples; i++) {
                ch0[i] = (float)pcm_i16[i * 2] / 32768.0f;
                ch1[i] = (float)pcm_i16[i * 2 + 1] / 32768.0f;
            }
        }
    }
    e->aframe->pts = e->audio_pts;
    e->audio_pts += nb_samples;
    int rc = avcodec_send_frame(e->actx, e->aframe);
    if (rc < 0) return rc;
    return enc_drain_packets(e, e->actx, e->as);
}

int frehm_av_enc_write_audio_i16(void *handle, const int16_t *pcm_i16, size_t num_frames) {
    FrehmAvEncoder *e = (FrehmAvEncoder *)handle;
    if (!e || !e->has_audio || !pcm_i16 || num_frames == 0) return 0;
    int frame_sz = (e->actx->frame_size > 0) ? e->actx->frame_size : 1024;
    size_t pos = 0;
    while (pos < num_frames) {
        int chunk = (int)((num_frames - pos > (size_t)frame_sz) ? (size_t)frame_sz : (num_frames - pos));
        int rc = enc_send_audio_block(e, pcm_i16 + pos * (size_t)e->audio_channels, chunk);
        if (rc < 0) return rc;
        pos += (size_t)chunk;
    }
    return 0;
}

int frehm_av_enc_finish_and_close(void *handle, int commit) {
    FrehmAvEncoder *e = (FrehmAvEncoder *)handle;
    if (!e) return 0;
    int rc = 0;
    if (commit && e->header_written) {
        if (e->vctx) {
            int s = avcodec_send_frame(e->vctx, NULL);
            if (s == 0 || s == AVERROR_EOF) {
                int d = enc_drain_packets(e, e->vctx, e->vs);
                if (d < 0) rc = d;
            }
        }
        if (rc == 0 && e->has_audio && e->actx) {
            int s = avcodec_send_frame(e->actx, NULL);
            if (s == 0 || s == AVERROR_EOF) {
                int d = enc_drain_packets(e, e->actx, e->as);
                if (d < 0) rc = d;
            }
        }
        if (rc == 0) {
            int trc = av_write_trailer(e->oc);
            if (trc < 0) rc = trc;
        }
    }
    enc_destroy(e);
    return rc;
}

/* Minimal in-process audio-only encoder/muxer (pcm_s16le MKV/WAV or aac MP4/M4A). */
int frehm_av_encode_audio_only(
    const char *output_path,
    const int16_t *pcm_i16,
    size_t num_frames,
    int sample_rate,
    int channels,
    int audio_codec_kind, /* 0=aac, 1=pcm_s16le */
    int64_t bitrate_bps,
    int is_mkv,
    char *err_buf,
    size_t err_buf_len
) {
    av_log_set_level(AV_LOG_QUIET);
    if (err_buf && err_buf_len > 0) err_buf[0] = '\0';
    if (!output_path || (!pcm_i16 && num_frames > 0)) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Invalid audio-only args");
        return -1;
    }

    FrehmAvEncoder *e = (FrehmAvEncoder *)calloc(1, sizeof(FrehmAvEncoder));
    if (!e) return -1;
    e->is_mkv = is_mkv;
    e->has_audio = 1;
    e->audio_codec_kind = audio_codec_kind;
    e->audio_channels = (channels == 1) ? 1 : 2;

    const char *fmt_name = is_mkv ? "matroska" : "mp4";
    if (avformat_alloc_output_context2(&e->oc, NULL, fmt_name, output_path) < 0 || !e->oc) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avformat_alloc_output_context2 failed");
        enc_destroy(e);
        return -1;
    }

    const AVCodec *acodec = (audio_codec_kind == 1)
        ? avcodec_find_encoder(AV_CODEC_ID_PCM_S16LE)
        : avcodec_find_encoder_by_name("aac");
    if (!acodec && audio_codec_kind == 0) acodec = avcodec_find_encoder(AV_CODEC_ID_AAC);
    if (!acodec) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Audio encoder not found");
        enc_destroy(e);
        return -1;
    }

    e->as = avformat_new_stream(e->oc, NULL);
    e->actx = avcodec_alloc_context3(acodec);
    e->aframe = av_frame_alloc();
    e->pkt = av_packet_alloc();
    if (!e->as || !e->actx || !e->aframe || !e->pkt) {
        enc_destroy(e);
        return -1;
    }

    e->actx->sample_rate = sample_rate > 0 ? sample_rate : 48000;
    e->actx->time_base = (AVRational){1, e->actx->sample_rate};
    e->actx->sample_fmt = (audio_codec_kind == 1) ? AV_SAMPLE_FMT_S16 : AV_SAMPLE_FMT_FLTP;
    if (audio_codec_kind == 0) {
        e->actx->bit_rate = bitrate_bps > 0 ? bitrate_bps : 192000;
    }
#if LIBSWRESAMPLE_VERSION_MAJOR >= 4
    av_channel_layout_default(&e->actx->ch_layout, e->audio_channels);
#else
    e->actx->channels = e->audio_channels;
    e->actx->channel_layout = av_get_default_channel_layout(e->audio_channels);
#endif
    if (e->oc->oformat->flags & AVFMT_GLOBALHEADER) {
        e->actx->flags |= AV_CODEC_FLAG_GLOBAL_HEADER;
    }
    if (avcodec_open2(e->actx, acodec, NULL) < 0) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avcodec_open2(audio) failed");
        enc_destroy(e);
        return -1;
    }
    if (avcodec_parameters_from_context(e->as->codecpar, e->actx) < 0) {
        enc_destroy(e);
        return -1;
    }
    e->as->time_base = (AVRational){1, e->actx->sample_rate};

    if (!(e->oc->oformat->flags & AVFMT_NOFILE)) {
        if (avio_open(&e->oc->pb, output_path, AVIO_FLAG_WRITE) < 0) {
            if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avio_open failed");
            enc_destroy(e);
            return -1;
        }
    }

    AVDictionary *mux_opts = NULL;
    if (!is_mkv) av_dict_set(&mux_opts, "movflags", "+faststart", 0);
    int hrc = avformat_write_header(e->oc, &mux_opts);
    av_dict_free(&mux_opts);
    if (hrc < 0) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avformat_write_header failed rc=%d", hrc);
        enc_destroy(e);
        return -1;
    }
    e->header_written = 1;

    int rc = 0;
    if (num_frames > 0) {
        rc = frehm_av_enc_write_audio_i16((void *)e, pcm_i16, num_frames);
    }
    int frc = frehm_av_enc_finish_and_close((void *)e, rc == 0 ? 1 : 0);
    return (rc != 0) ? rc : frc;
}

/* In-process video chunk packet-copy concatenator with optional audio encode/mux.
 * Eliminates external `ffmpeg -f concat` subprocess overhead while preserving exact
 * video packets, container timescale, color tags, +faststart, and -shortest audio. */
int frehm_av_concat_chunks(
    const char *const *chunk_paths,
    size_t num_chunks,
    const char *output_path,
    int fps_num,
    int fps_den,
    int mp4_timescale,
    const int16_t *audio_pcm,
    size_t audio_num_frames,
    int sample_rate,
    int channels,
    int audio_codec_kind, /* 0=aac, 1=pcm_s16le */
    int64_t audio_bitrate_bps,
    int is_mkv,
    int lossless,
    char *err_buf,
    size_t err_buf_len
) {
    av_log_set_level(AV_LOG_QUIET);
    if (err_buf && err_buf_len > 0) err_buf[0] = '\0';
    if (!chunk_paths || num_chunks == 0 || !output_path || fps_num <= 0 || fps_den <= 0) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Invalid concat args");
        return -1;
    }

    AVFormatContext *ic0 = NULL;
    if (avformat_open_input(&ic0, chunk_paths[0], NULL, NULL) < 0) {
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Failed to open first chunk");
        return -1;
    }
    if (avformat_find_stream_info(ic0, NULL) < 0) {
        avformat_close_input(&ic0);
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Failed to probe first chunk");
        return -1;
    }
    int v_idx0 = av_find_best_stream(ic0, AVMEDIA_TYPE_VIDEO, -1, -1, NULL, 0);
    if (v_idx0 < 0) {
        avformat_close_input(&ic0);
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "No video stream in first chunk");
        return -1;
    }
    AVStream *in_v0 = ic0->streams[v_idx0];

    FrehmAvEncoder *e = (FrehmAvEncoder *)calloc(1, sizeof(FrehmAvEncoder));
    if (!e) {
        avformat_close_input(&ic0);
        return -1;
    }
    e->is_mkv = is_mkv;
    e->has_audio = (audio_pcm != NULL && audio_num_frames > 0) ? 1 : 0;
    e->audio_codec_kind = audio_codec_kind;
    e->audio_channels = (channels == 1) ? 1 : 2;

    const char *fmt_name = is_mkv ? "matroska" : "mp4";
    if (avformat_alloc_output_context2(&e->oc, NULL, fmt_name, output_path) < 0 || !e->oc) {
        avformat_close_input(&ic0);
        enc_destroy(e);
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avformat_alloc_output_context2 failed");
        return -1;
    }

    e->vs = avformat_new_stream(e->oc, NULL);
    e->pkt = av_packet_alloc();
    if (!e->vs || !e->pkt) {
        avformat_close_input(&ic0);
        enc_destroy(e);
        return -1;
    }
    if (avcodec_parameters_copy(e->vs->codecpar, in_v0->codecpar) < 0) {
        avformat_close_input(&ic0);
        enc_destroy(e);
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avcodec_parameters_copy failed");
        return -1;
    }
    e->vs->codecpar->codec_tag = 0;
    if (!is_mkv && !lossless) {
        e->vs->codecpar->color_primaries = AVCOL_PRI_BT709;
        e->vs->codecpar->color_trc = AVCOL_TRC_BT709;
        e->vs->codecpar->color_space = AVCOL_SPC_BT709;
        e->vs->codecpar->color_range = AVCOL_RANGE_MPEG;
    }
    e->vs->avg_frame_rate = (AVRational){fps_num, fps_den};
    e->vs->r_frame_rate = (AVRational){fps_num, fps_den};
    e->vs->time_base = is_mkv
        ? in_v0->time_base
        : (AVRational){1, mp4_timescale > 0 ? mp4_timescale : 30000};

    if (e->has_audio) {
        const AVCodec *acodec = (audio_codec_kind == 1)
            ? avcodec_find_encoder(AV_CODEC_ID_PCM_S16LE)
            : avcodec_find_encoder_by_name("aac");
        if (!acodec && audio_codec_kind == 0) acodec = avcodec_find_encoder(AV_CODEC_ID_AAC);
        if (!acodec) {
            avformat_close_input(&ic0);
            enc_destroy(e);
            if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Audio encoder not found");
            return -1;
        }
        e->as = avformat_new_stream(e->oc, NULL);
        e->actx = avcodec_alloc_context3(acodec);
        e->aframe = av_frame_alloc();
        if (!e->as || !e->actx || !e->aframe) {
            avformat_close_input(&ic0);
            enc_destroy(e);
            return -1;
        }
        e->actx->sample_rate = sample_rate > 0 ? sample_rate : 48000;
        e->actx->time_base = (AVRational){1, e->actx->sample_rate};
        e->actx->sample_fmt = (audio_codec_kind == 1) ? AV_SAMPLE_FMT_S16 : AV_SAMPLE_FMT_FLTP;
        if (audio_codec_kind == 0) {
            e->actx->bit_rate = audio_bitrate_bps > 0 ? audio_bitrate_bps : 192000;
        }
#if LIBSWRESAMPLE_VERSION_MAJOR >= 4
        av_channel_layout_default(&e->actx->ch_layout, e->audio_channels);
#else
        e->actx->channels = e->audio_channels;
        e->actx->channel_layout = av_get_default_channel_layout(e->audio_channels);
#endif
        if (e->oc->oformat->flags & AVFMT_GLOBALHEADER) {
            e->actx->flags |= AV_CODEC_FLAG_GLOBAL_HEADER;
        }
        if (avcodec_open2(e->actx, acodec, NULL) < 0) {
            avformat_close_input(&ic0);
            enc_destroy(e);
            if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avcodec_open2(audio) failed");
            return -1;
        }
        if (avcodec_parameters_from_context(e->as->codecpar, e->actx) < 0) {
            avformat_close_input(&ic0);
            enc_destroy(e);
            return -1;
        }
        e->as->time_base = (AVRational){1, e->actx->sample_rate};
    }

    if (!(e->oc->oformat->flags & AVFMT_NOFILE)) {
        if (avio_open(&e->oc->pb, output_path, AVIO_FLAG_WRITE) < 0) {
            avformat_close_input(&ic0);
            enc_destroy(e);
            if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avio_open failed");
            return -1;
        }
    }

    AVDictionary *mux_opts = NULL;
    if (!is_mkv) {
        char ts_s[32];
        snprintf(ts_s, sizeof(ts_s), "%d", mp4_timescale > 0 ? mp4_timescale : 30000);
        av_dict_set(&mux_opts, "movflags", "+faststart", 0);
        av_dict_set(&mux_opts, "video_track_timescale", ts_s, 0);
    }
    int hrc = avformat_write_header(e->oc, &mux_opts);
    av_dict_free(&mux_opts);
    if (hrc < 0) {
        avformat_close_input(&ic0);
        enc_destroy(e);
        if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "avformat_write_header failed rc=%d", hrc);
        return -1;
    }
    e->header_written = 1;

    AVPacket *rpkt = av_packet_alloc();
    if (!rpkt) {
        avformat_close_input(&ic0);
        frehm_av_enc_finish_and_close((void *)e, 0);
        return -1;
    }

    int rc = 0;
    int64_t total_video_frames = 0;
    int64_t last_dts = AV_NOPTS_VALUE;
    int64_t default_dur = av_rescale_q(1, (AVRational){fps_den, fps_num}, e->vs->time_base);
    if (default_dur <= 0) default_dur = 1;

    for (size_t ci = 0; ci < num_chunks && rc == 0; ci++) {
        AVFormatContext *ic = NULL;
        int v_idx = -1;
        if (ci == 0) {
            ic = ic0;
            ic0 = NULL;
            v_idx = v_idx0;
        } else {
            if (avformat_open_input(&ic, chunk_paths[ci], NULL, NULL) < 0 ||
                avformat_find_stream_info(ic, NULL) < 0) {
                if (ic) avformat_close_input(&ic);
                if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Failed opening chunk %zu", ci);
                rc = -1;
                break;
            }
            v_idx = av_find_best_stream(ic, AVMEDIA_TYPE_VIDEO, -1, -1, NULL, 0);
            if (v_idx < 0) {
                avformat_close_input(&ic);
                if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "No video stream in chunk %zu", ci);
                rc = -1;
                break;
            }
        }

        AVStream *in_v = ic->streams[v_idx];
        if (in_v->codecpar->codec_id != e->vs->codecpar->codec_id ||
            in_v->codecpar->width != e->vs->codecpar->width ||
            in_v->codecpar->height != e->vs->codecpar->height) {
            avformat_close_input(&ic);
            if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Incompatible chunk %zu codec/size", ci);
            rc = -1;
            break;
        }

        int64_t chunk_start_out = 0;
        if (in_v->start_time != AV_NOPTS_VALUE && in_v->start_time > 0) {
            chunk_start_out = av_rescale_q(in_v->start_time, in_v->time_base, e->vs->time_base);
        }
        int64_t video_offset_out = av_rescale_q(total_video_frames, (AVRational){fps_den, fps_num}, e->vs->time_base);
        int64_t chunk_pkts = 0;

        while (av_read_frame(ic, rpkt) >= 0) {
            if (rpkt->stream_index != v_idx) {
                av_packet_unref(rpkt);
                continue;
            }
            int64_t p_pts = (rpkt->pts != AV_NOPTS_VALUE)
                ? av_rescale_q(rpkt->pts, in_v->time_base, e->vs->time_base) - chunk_start_out + video_offset_out
                : AV_NOPTS_VALUE;
            int64_t p_dts = (rpkt->dts != AV_NOPTS_VALUE)
                ? av_rescale_q(rpkt->dts, in_v->time_base, e->vs->time_base) - chunk_start_out + video_offset_out
                : AV_NOPTS_VALUE;
            int64_t p_dur = (rpkt->duration > 0)
                ? av_rescale_q(rpkt->duration, in_v->time_base, e->vs->time_base)
                : default_dur;
            if (p_dur <= 0) p_dur = default_dur;

            if (p_dts == AV_NOPTS_VALUE && p_pts != AV_NOPTS_VALUE) {
                p_dts = p_pts;
            }
            if (p_dts != AV_NOPTS_VALUE && last_dts != AV_NOPTS_VALUE && p_dts <= last_dts) {
                int64_t delta = (last_dts + 1) - p_dts;
                p_dts += delta;
                if (p_pts != AV_NOPTS_VALUE && p_pts < p_dts) p_pts = p_dts;
            }
            if (p_dts != AV_NOPTS_VALUE) last_dts = p_dts;

            rpkt->pts = p_pts;
            rpkt->dts = p_dts;
            rpkt->duration = p_dur;
            rpkt->stream_index = e->vs->index;
            rpkt->pos = -1;

            int wrc = av_interleaved_write_frame(e->oc, rpkt);
            if (wrc < 0) {
                if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "av_interleaved_write_frame failed rc=%d", wrc);
                rc = wrc;
                break;
            }
            chunk_pkts++;
            total_video_frames++;
        }

        avformat_close_input(&ic);
        if (rc == 0 && chunk_pkts == 0) {
            if (err_buf && err_buf_len > 0) snprintf(err_buf, err_buf_len, "Empty video chunk %zu", ci);
            rc = -1;
        }
    }

    if (ic0) avformat_close_input(&ic0);
    av_packet_free(&rpkt);

    if (rc == 0 && e->has_audio && total_video_frames > 0) {
        int64_t max_audio = av_rescale_rnd(
            total_video_frames * (int64_t)fps_den,
            (int64_t)e->actx->sample_rate,
            (int64_t)fps_num,
            AV_ROUND_NEAR_INF
        );
        size_t write_frames = audio_num_frames;
        if (max_audio > 0 && (size_t)max_audio < write_frames) {
            write_frames = (size_t)max_audio;
        }
        if (write_frames > 0) {
            rc = frehm_av_enc_write_audio_i16((void *)e, audio_pcm, write_frames);
        }
    }

    int frc = frehm_av_enc_finish_and_close((void *)e, rc == 0 ? 1 : 0);
    return (rc != 0) ? rc : frc;
}

/* Thread-independent SwsContext wrapper matching FFmpeg CLI `auto_scale_0`
 * (flags=SWS_BICUBIC, threads=1 per worker) so parallel frame workers produce
 * 0-LSB bit-identical frames to single-threaded FFmpeg CLI conversion. */
typedef struct {
    struct SwsContext *sws;
    int width;
    int height;
    enum AVPixelFormat in_fmt;
    enum AVPixelFormat out_fmt;
} FrehmAvSws;

void *frehm_av_sws_open(
    int width,
    int height,
    int in_pix_fmt_code,
    int out_pix_fmt_code,
    int src_cs_bt709,
    int src_range_full,
    int dst_cs_bt709,
    int dst_range_full
) {
    av_log_set_level(AV_LOG_QUIET);
    if (width <= 0 || height <= 0) return NULL;
    FrehmAvSws *s = (FrehmAvSws *)calloc(1, sizeof(FrehmAvSws));
    if (!s) return NULL;
    s->width = width;
    s->height = height;
    s->in_fmt = map_enc_pix_fmt(in_pix_fmt_code);
    s->out_fmt = map_enc_pix_fmt(out_pix_fmt_code);

    s->sws = sws_alloc_context();
    if (!s->sws) {
        free(s);
        return NULL;
    }
    av_opt_set_int(s->sws, "srcw", width, 0);
    av_opt_set_int(s->sws, "srch", height, 0);
    av_opt_set_int(s->sws, "src_format", s->in_fmt, 0);
    av_opt_set_int(s->sws, "dstw", width, 0);
    av_opt_set_int(s->sws, "dsth", height, 0);
    av_opt_set_int(s->sws, "dst_format", s->out_fmt, 0);
    av_opt_set_int(s->sws, "sws_flags", SWS_BICUBIC, 0);
    av_opt_set_int(s->sws, "threads", 1, 0);
    if (sws_init_context(s->sws, NULL, NULL) < 0) {
        sws_freeContext(s->sws);
        s->sws = sws_getContext(width, height, s->in_fmt, width, height, s->out_fmt, SWS_BICUBIC, NULL, NULL, NULL);
        if (!s->sws) {
            free(s);
            return NULL;
        }
    }
    int src_cs = src_cs_bt709 ? SWS_CS_ITU709 : SWS_CS_DEFAULT;
    int dst_cs = dst_cs_bt709 ? SWS_CS_ITU709 : SWS_CS_DEFAULT;
    sws_setColorspaceDetails(
        s->sws,
        sws_getCoefficients(src_cs),
        src_range_full ? 1 : 0,
        sws_getCoefficients(dst_cs),
        dst_range_full ? 1 : 0,
        0,
        1 << 16,
        1 << 16
    );
    return (void *)s;
}

int frehm_av_sws_convert(
    void *handle,
    const uint8_t *src_buf,
    size_t src_len,
    uint8_t *dst_buf,
    size_t dst_len
) {
    FrehmAvSws *s = (FrehmAvSws *)handle;
    if (!s || !s->sws || !src_buf || !dst_buf || src_len == 0 || dst_len == 0) return -1;
    uint8_t *src_data[4] = {0};
    int src_linesize[4] = {0};
    int size = av_image_fill_arrays(src_data, src_linesize, src_buf, s->in_fmt, s->width, s->height, 1);
    if (size < 0 || (size_t)size > src_len) return -1;
    return scale_to_packed(s->sws, (const uint8_t *const *)src_data, src_linesize,
                           s->width, s->height, s->out_fmt, dst_buf, dst_len);
}

void frehm_av_sws_close(void *handle) {
    FrehmAvSws *s = (FrehmAvSws *)handle;
    if (!s) return;
    if (s->sws) sws_freeContext(s->sws);
    free(s);
}
