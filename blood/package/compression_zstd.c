// Minimal C binding for the zstd frame operations used by NSH format 2.
//
// This is intentionally a thin wrapper around libzstd: no compression or
// decompression logic lives here. The package manifest must allow the
// `bsh_zstd_*` symbols, compile this source, and link libzstd.
#include <stddef.h>
#include <stdint.h>
#include <zstd.h>

size_t bsh_zstd_compress_bound(size_t src_len) {
    size_t bound = ZSTD_compressBound(src_len);
    return ZSTD_isError(bound) ? 0 : bound;
}

int64_t bsh_zstd_compress_frame(
    const uint8_t *src,
    size_t src_len,
    uint8_t *dst,
    size_t dst_cap) {
    if ((src_len != 0 && src == NULL) || dst == NULL || dst_cap == 0) {
        return -1;
    }
    static const uint8_t empty_input = 0;
    const uint8_t *in_ptr = src_len != 0 ? src : &empty_input;
    ZSTD_CCtx *cctx = ZSTD_createCCtx();
    if (cctx == NULL) {
        return -2;
    }
    // Format 2's encode parameters: level 19, an 8 MiB window, the
    // content size recorded, no checksum.
    size_t rc = ZSTD_CCtx_setParameter(cctx, ZSTD_c_compressionLevel, 19);
    if (!ZSTD_isError(rc)) {
        rc = ZSTD_CCtx_setParameter(cctx, ZSTD_c_windowLog, 23);
    }
    if (!ZSTD_isError(rc)) {
        rc = ZSTD_CCtx_setParameter(cctx, ZSTD_c_contentSizeFlag, 1);
    }
    if (!ZSTD_isError(rc)) {
        rc = ZSTD_CCtx_setParameter(cctx, ZSTD_c_checksumFlag, 0);
    }
    if (!ZSTD_isError(rc)) {
        rc = ZSTD_compress2(cctx, dst, dst_cap, in_ptr, src_len);
    }
    ZSTD_freeCCtx(cctx);
    if (ZSTD_isError(rc)) {
        return -3;
    }
    return (int64_t)rc;
}

int32_t bsh_zstd_decompress_exact(
    const uint8_t *src,
    size_t src_len,
    uint8_t *dst,
    size_t dst_len) {
    if ((src_len != 0 && src == NULL) || (dst_len != 0 && dst == NULL)) {
        return -1;
    }
    if (src_len == 0) {
        return -8;
    }
    ZSTD_DCtx *dctx = ZSTD_createDCtx();
    if (dctx == NULL) {
        return -2;
    }
    size_t rc = ZSTD_DCtx_setParameter(dctx, ZSTD_d_windowLogMax, 23);
    if (ZSTD_isError(rc)) {
        ZSTD_freeDCtx(dctx);
        return -3;
    }
    static uint8_t empty_output = 0;
    uint8_t *out_ptr = dst_len != 0 ? dst : &empty_output;
    ZSTD_inBuffer in = { src, src_len, 0 };
    ZSTD_outBuffer out = { out_ptr, dst_len, 0 };
    int32_t status = 0;
    for (;;) {
        size_t before_in = in.pos;
        size_t before_out = out.pos;
        size_t ret = ZSTD_decompressStream(dctx, &out, &in);
        if (ZSTD_isError(ret)) {
            status = -4;
            break;
        }
        if (ret == 0) {
            if (in.pos != in.size) {
                status = -5;
            }
            break;
        }
        if (out.pos == out.size) {
            status = -7;
            break;
        }
        if (in.pos == in.size) {
            status = -8;
            break;
        }
        if (in.pos == before_in && out.pos == before_out) {
            status = -6;
            break;
        }
    }
    ZSTD_freeDCtx(dctx);
    if (status != 0) {
        return status;
    }
    if (out.pos != out.size) {
        return -9;
    }
    return 0;
}

uint64_t bsh_zstd_frame_content_size(const uint8_t *src, size_t src_len) {
    if (src_len != 0 && src == NULL) {
        return UINT64_MAX - 1;
    }
    return (uint64_t)ZSTD_getFrameContentSize(src, src_len);
}

uint64_t bsh_zstd_find_frame_compressed_size(const uint8_t *src, size_t src_len) {
    if (src_len != 0 && src == NULL) {
        return 0;
    }
    size_t size = ZSTD_findFrameCompressedSize(src, src_len);
    if (ZSTD_isError(size)) {
        return 0;
    }
    return (uint64_t)size;
}
