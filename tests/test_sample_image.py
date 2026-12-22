"""HDPlayer 示例图 sample.png 的识别与平铺预渲染（business.sample_image）单测。"""

import base64
import hashlib

from business import sample_image as si

# 真实 sample.png（64×64 RGBA，840 字节）的 base64，用于锁定 md5 与 8 位 PNG 解码口径
SAMPLE_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAABHNCSVQICAgIfAhkiAAAAv9JREFUeJztWrtu20AQXMdJkQhwEbWE"
    "/RsEGKZWGqfRP6RJoYoCqCYNBVBN9BEG3KhSJaQ0TYBf4D4SWzUCVCeFsTZNk/e+W9i+AdRI1HJ27m5vb8iTz59+/4M3jHfUBKj"
    "hBaAmQA0vADUBangBqAlQwwtATYAapAIkaQhRHFBSgPeub5ikIQAATGfhk+/LooY8q6Asaqd8TlycBaI4gCgOniXdB5diOFkCZV"
    "E/fERweyN+rS6czIAmcCa01z6O+KtYApic62RUYG0JrDdjWG/GWlU+SUNI0hD2x4m13cLqLhDFAaw3YwCQK2xJGgoXTF046wNQD"
    "NwGu4Cj7Sp5AIJGaDoLO0VwOepNkHSCXYlSJA9A2Ao3ixplO+wPQ9QEqOEFoCZADSsCvIQWGGFtBlyOVkaEyLMKhoOlNVGtCVAWN"
    "VyOVspCYOKLeWWB3SOs1wBZIVwljjAmAPbx++Oks9VlCYEHJVbizfi6p8wmtP0AVg+fZ5X2SLLim7DOlAWQObyoCCETX0cIaQF0T"
    "m0iQujEVxFCWICmuaEDrAVdMLW2ZXae048fRr9ELtxtD1AWNZxfnMH5xZkSsTyr4OePP72/X1/dAQDAl69qIuRZBd+/rWC3PQj/R6"
    "kG9Dm7LGI2a4COo8ydAevNGLZ/D09U3W0PcH11x50ROCIqxDAhXvyyqGExr56NOj52492bOwP2x8kDob4C037qc3tTM/dzjIex8P"
    "8i8aM4gDy7j911j/ajt+FgyUpPXACE6pbTJtYsVKruMSs+gieAtC2OZEWJ9hGjit+GcissanNPZ2r7uu34CO2zgG2b23Z8I4ch2z"
    "a3zfjGToO2bW5b8b0nSE2AGl4A3gV9JzeTsGV4YsfIAleAsqhhOFgac3mRWDuWSaFlfEXhJaDr8vKIodAio6YSvw/SNUBFCBlii3"
    "klLYSOk6z8igwKwXr/T8cUXczvlwnLdzBhujp/TU4FXW+dJWlo5NnBixDAJnwfQE2AGl4AagLU8AJQE6CGF4CaADXevAD/Ae+M9QY"
    "gQp2kAAAAAElFTkSuQmCC"
)


def test_sample_png_md5_matches_constant():
    data = base64.b64decode(SAMPLE_PNG_B64)
    assert len(data) == 840
    assert hashlib.md5(data).hexdigest() == si.SAMPLE_IMAGE_MD5
    w, h, channels, _pixels = si.decode_png(data)
    assert (w, h, channels) == (64, 64, 4)
    assert si.is_sample_image_md5(si.SAMPLE_IMAGE_MD5.upper())
    assert not si.is_sample_image_md5("0" * 32)


def test_tile_png_bytes_tiles_at_original_size_and_clips():
    src = base64.b64decode(SAMPLE_PNG_B64)
    tiled = si.tile_png_bytes(src, 172, 86)
    w, h, channels, pixels = si.decode_png(tiled)
    _sw, _sh, _sch, src_pixels = si.decode_png(src)
    assert (w, h, channels) == (172, 86, 4)
    # 平铺：目标 (x, y) = 源 (x % 64, y % 64)
    for x, y in ((0, 0), (64, 0), (171, 85), (130, 70)):
        dst_off = (y * w + x) * 4
        src_off = ((y % 64) * 64 + (x % 64)) * 4
        assert pixels[dst_off:dst_off + 4] == src_pixels[src_off:src_off + 4]


def test_tile_png_bytes_rejects_invalid_input():
    try:
        si.tile_png_bytes(b"not png", 10, 10)
    except ValueError:
        pass
    else:
        raise AssertionError("非法 PNG 应抛 ValueError")
