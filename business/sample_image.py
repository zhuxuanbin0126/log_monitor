#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""HDPlayer 示例素材（sample.png）识别与「平铺」位图预渲染（纯标准库）。

参考项目逻辑（Asynchronous_Tool）：
- ``image_formats.FILL_DEFAULT = "tile"``：默认填充方式为复制平铺，与 HDPlayer
  「示例图」下发效果一致；
- ``image_fill.convert_image_fill(..., mode="tile")``：静态图设备端不认协议 ``fit``，
  平铺只能在上位机按区域尺寸预渲染成位图再上传；
- ``PlayTaskSendWorker``：转换图沿用原逻辑名上传，并按实际文件回填 FileInfo 的
  md5 / size。

本模块只处理 ``sample.png``（按 md5 命中）这一种素材，用标准库 zlib/struct 完成
8 位 RGB/RGBA 非隔行 PNG 的解码、原尺寸平铺与重新编码（不新增第三方依赖）。
"""

from __future__ import annotations

import struct
import zlib
from typing import Tuple

SAMPLE_IMAGE_MD5 = "e97cc4244fde53112170b59e4cf6c9de"
"""``HDPlayer_7.11.51.0/images/sample/sample.png``（64×64 RGBA，840 字节）的 md5。"""

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def is_sample_image_md5(md5: str) -> bool:
    """素材 md5 是否命中 HDPlayer 示例图 sample.png。"""
    return (md5 or "").strip().lower() == SAMPLE_IMAGE_MD5


def _paeth(left: int, up: int, upper_left: int) -> int:
    estimate = left + up - upper_left
    dist_left = abs(estimate - left)
    dist_up = abs(estimate - up)
    dist_ul = abs(estimate - upper_left)
    if dist_left <= dist_up and dist_left <= dist_ul:
        return left
    if dist_up <= dist_ul:
        return up
    return upper_left


def _unfilter(raw: bytes, width: int, height: int, bpp: int) -> bytes:
    stride = width * bpp
    if len(raw) != height * (stride + 1):
        raise ValueError("PNG 图像数据长度与 IHDR 不匹配")
    out = bytearray()
    previous = bytearray(stride)
    pos = 0
    for _y in range(height):
        ftype = raw[pos]
        pos += 1
        line = bytearray(raw[pos:pos + stride])
        pos += stride
        if ftype == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                line[i] = (line[i] + previous[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + previous[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                up = previous[i]
                upper_left = previous[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + _paeth(left, up, upper_left)) & 0xFF
        elif ftype != 0:
            raise ValueError(f"不支持的 PNG 行过滤类型: {ftype}")
        out.extend(line)
        previous = line
    return bytes(out)


def decode_png(data: bytes) -> Tuple[int, int, int, bytes]:
    """解码 8 位 RGB/RGBA 非隔行 PNG → ``(width, height, channels, 像素字节)``。"""
    if not data.startswith(_PNG_SIGNATURE):
        raise ValueError("不是合法 PNG（签名不符）")
    pos = len(_PNG_SIGNATURE)
    width = height = color_type = 0
    idat = bytearray()
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        chunk_type = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, compression, flt, interlace = struct.unpack(
                ">IIBBBBB", body)
            if bit_depth != 8 or compression != 0 or flt != 0 or interlace != 0:
                raise ValueError("仅支持 8 位非隔行 PNG")
        elif chunk_type == b"IDAT":
            idat.extend(body)
        elif chunk_type == b"IEND":
            break
    if color_type not in (2, 6):
        raise ValueError(f"不支持的 PNG 颜色类型: {color_type}")
    channels = 4 if color_type == 6 else 3
    raw = zlib.decompress(bytes(idat))
    return width, height, channels, _unfilter(raw, width, height, channels)


def _encode_png(width: int, height: int, channels: int, pixels: bytes) -> bytes:
    color_type = 6 if channels == 4 else 2
    stride = width * channels
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw.extend(pixels[y * stride:(y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)

    def _chunk(tag: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(tag + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", crc)

    return (_PNG_SIGNATURE + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + _chunk(b"IEND", b""))


def tile_png_bytes(source_png: bytes, width: int, height: int) -> bytes:
    """把源 PNG 按原尺寸重复平铺到 ``width``×``height``（超出裁剪），返回 PNG 字节。"""
    if width <= 0 or height <= 0:
        raise ValueError(f"目标区域尺寸非法: {width}×{height}")
    src_w, src_h, channels, pixels = decode_png(source_png)
    if src_w <= 0 or src_h <= 0:
        raise ValueError("源 PNG 尺寸非法")
    out = bytearray()
    src_stride = src_w * channels
    for y in range(height):
        src_row = (y % src_h) * src_stride
        for x in range(width):
            off = src_row + (x % src_w) * channels
            out.extend(pixels[off:off + channels])
    return _encode_png(width, height, channels, bytes(out))
