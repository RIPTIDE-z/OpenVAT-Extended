# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted generic TextureArtifact writer)

"""通用贴图落盘与回读校验, 数据 Alpha 不参与颜色预乘或反预乘"""

import struct
import zlib
from contextlib import ExitStack

import bpy
import numpy as np

_PNG_BITS = {"PNG8": 8, "PNG16": 16}


def _png_chunk(stream, tag, data):
    """PNG 块的 CRC 只覆盖类型与数据, 分次计算以免复制整个 IDAT"""
    stream.write(struct.pack(">I", len(data)))
    stream.write(tag)
    stream.write(data)
    stream.write(struct.pack(">I", zlib.crc32(data, zlib.crc32(tag))))


def _write_data_png(path, pixels, bits):
    """直接写无色彩元数据的 RGBA PNG, 保留 A=0 处的 RGB 和独立的第四分量"""
    height, width, _ = pixels.shape
    dtype = np.dtype(">u2" if bits == 16 else "u1")
    levels = (1 << bits) - 1
    header = struct.pack(">IIBBBBB", width, height, bits, 6, 0, 0, 0)
    compressor = zlib.compressobj(level=1)
    # Blender 画布自下而上, PNG 自上而下; 限制单块量化缓冲在约 2 MiB
    top_down = pixels[::-1]
    rows_per_block = max(1, 65536 // width)
    with path.open("wb") as stream:
        stream.write(b"\x89PNG\r\n\x1a\n")
        _png_chunk(stream, b"IHDR", header)
        for first in range(0, height, rows_per_block):
            block = top_down[first : first + rows_per_block]
            if not np.isfinite(block).all():
                raise ValueError(f"{path.name} 含有非有限像素")
            # 用双精度完成 UNORM 舍入, 避免 float32 乘法把临界值提前舍到半格
            scaled = np.multiply(block, levels, dtype=np.float64)
            np.clip(scaled, 0, levels, out=scaled)
            np.rint(scaled, out=scaled)
            # 每行前缀为滤波器 0, 16 位通道按 PNG 约定写成大端序
            rows = np.empty((len(block), 1 + width * 4 * dtype.itemsize), dtype=np.uint8)
            rows[:, 0] = 0
            rows[:, 1:].view(dtype).reshape(block.shape)[:] = scaled
            compressed = compressor.compress(rows)
            if compressed:
                _png_chunk(stream, b"IDAT", compressed)
        _png_chunk(stream, b"IDAT", compressor.flush())
        _png_chunk(stream, b"IEND", b"")


def _configure_save_scene(save_scene, raw_format, *, is_normal=False, has_alpha=False):
    """配置轻量写盘场景的色彩管理与图像位深/压缩参数

    save_scene 临时写盘场景
    raw_format 贴图格式枚举 ("PNG8" / "PNG16" / "EXR16" / "EXR32")
    is_normal 为 True 时按独立法线图通道约定配置
    has_alpha 为 True 时强制保留 Alpha 通道 (用于 UE VAT 3.0 压缩法线与四元数)
    """
    save_scene.display_settings.display_device = "sRGB"
    save_scene.view_settings.view_transform = "Raw"
    save_scene.render.dither_intensity = 0.0
    img_settings = save_scene.render.image_settings

    if raw_format in _PNG_BITS:
        img_settings.file_format = "PNG"
        img_settings.color_mode = "RGB"
        img_settings.color_depth = str(_PNG_BITS[raw_format])
        img_settings.compression = 0
    elif raw_format == "EXR16":
        img_settings.file_format = "OPEN_EXR"
        img_settings.color_mode = "RGBA" if has_alpha else "RGB"
        img_settings.color_depth = "16"
        img_settings.exr_codec = "ZIP"
    elif raw_format == "EXR32":
        img_settings.file_format = "OPEN_EXR"
        img_settings.color_mode = "RGBA" if (has_alpha or not is_normal) else "RGB"
        img_settings.color_depth = "32"
        img_settings.exr_codec = "NONE"
    else:
        raise ValueError(f"不支持的贴图格式: {raw_format}")


def _write_textures(textures, target_dir):
    """先写完整批次并释放临时浮点图, 避免回读大图时同时驻留两份 Blender 缓冲"""
    save_scene = None
    tmp_cache = {}
    with ExitStack() as cleanup:
        for artifact in textures:
            path = target_dir / artifact.filename
            # save_render 对 PNG 执行 RGB / A, 切换 alpha_mode 也无法保持数据通道
            if artifact.has_alpha and artifact.raw_format in _PNG_BITS:
                _write_data_png(path, artifact.pixels_rgba, _PNG_BITS[artifact.raw_format])
                continue

            if save_scene is None:
                save_scene = bpy.data.scenes.new(name="__ov_save_scene")
                cleanup.callback(bpy.data.scenes.remove, save_scene)
            height, width, _ = artifact.pixels_rgba.shape
            size_key = (width, height)
            # 同尺寸多张贴图 (如 SEPARATE 位置图+法线图) 复用同一临时浮点 Image, 减少分配开销
            tmp_img = tmp_cache.get(size_key)
            if tmp_img is None:
                tmp_img = bpy.data.images.new(
                    name=f"__ov_tmp_{width}x{height}",
                    width=width,
                    height=height,
                    alpha=True,
                    float_buffer=True,
                )
                cleanup.callback(bpy.data.images.remove, tmp_img)
                tmp_img.colorspace_settings.name = "Non-Color"
                tmp_cache[size_key] = tmp_img

            tmp_img.pixels.foreach_set(artifact.pixels_rgba.ravel())
            _configure_save_scene(
                save_scene,
                artifact.raw_format,
                is_normal=artifact.is_normal,
                has_alpha=artifact.has_alpha,
            )
            tmp_img.save_render(str(path), scene=save_scene)


def _verify_pixels(artifact, actual, expected):
    """校验真实文件相对编码缓冲的误差, RGB 贴图的隐式 Alpha 不承载数据"""
    if not np.isfinite(actual).all() or not np.isfinite(expected).all():
        raise ValueError(f"{artifact.filename} 回读检查发现非有限像素")
    if not artifact.has_alpha:
        actual, expected = actual[..., :3], expected[..., :3]
    fmt = artifact.raw_format
    tolerance = 0.0
    if fmt in _PNG_BITS:
        # Blender 的 RGB 写盘在半格处可向任一侧舍入, 读回 UNORM 时还会有一次浮点舍入
        tolerance = 0.5 / ((1 << _PNG_BITS[fmt]) - 1) + np.finfo(np.float32).eps
    elif fmt == "EXR16":
        expected = expected.astype(np.float16).astype(np.float32)
    error = float(np.max(np.abs(actual - expected)))
    if error > tolerance:
        raise ValueError(f"{artifact.filename} 回读误差 {error:g} 超出 {fmt} 容差 {tolerance:g}")


def _verify_readback(image, artifact):
    """小图逐像素核对, 大图覆盖首中尾整行及四角, 避免为大画布再分配整张 numpy 数组"""
    expected = artifact.pixels_rgba
    height, width, _ = expected.shape
    if tuple(image.size) != (width, height) or image.channels != 4:
        raise ValueError(f"{artifact.filename} 回读尺寸或通道不匹配, 应为 {width}x{height} RGBA")
    file_format = "PNG" if artifact.raw_format in _PNG_BITS else "OPEN_EXR"
    if image.file_format != file_format or image.is_float != (artifact.raw_format != "PNG8"):
        raise ValueError(f"{artifact.filename} 回读格式不符合 {artifact.raw_format}")
    # Blender 在内存中将 PNG16 和 EXR 统一展开为每通道 32 位浮点
    if artifact.has_alpha and image.depth not in (32, 128):
        raise ValueError(f"{artifact.filename} 回读缺少数据 Alpha")
    if width * height <= 65536:
        actual = np.empty(expected.shape, dtype=np.float32)
        image.pixels.foreach_get(actual.ravel())
        _verify_pixels(artifact, actual, expected)
    else:
        for row in (0, height // 2, height - 1):
            start = row * width * 4
            actual = np.asarray(image.pixels[start : start + width * 4], dtype=np.float32)
            _verify_pixels(artifact, actual.reshape(width, 4), expected[row])


def _reload_texture(artifact, target_dir, *, verify, keep):
    """只接管本次独立加载的图像, 校验失败或无需预览时立即回收"""
    with ExitStack() as cleanup:
        loaded = bpy.data.images.load(str(target_dir / artifact.filename), check_existing=False)
        cleanup.callback(bpy.data.images.remove, loaded)
        loaded.colorspace_settings.name = "Non-Color"
        if artifact.has_alpha:
            loaded.alpha_mode = "CHANNEL_PACKED"
        if artifact.raw_format.startswith("EXR"):
            loaded.use_half_precision = False
        if verify:
            _verify_readback(loaded, artifact)
        if keep:
            cleanup.pop_all()
            return loaded
    return None


def save_textures(textures, target_dir):
    """写盘后校验含数据 Alpha 的整批贴图, 返回首张请求预览的独立 Image 或 None"""
    if not textures:
        return None

    textures = tuple(textures)
    target_dir.mkdir(parents=True, exist_ok=True)
    _write_textures(textures, target_dir)
    preview = next((a for a in textures if a.reload_for_preview), None)
    # 双图协议的位置图本身没有数据 Alpha, 也必须与旋转图一起校验
    verify = any(a.has_alpha for a in textures)
    if verify:
        for artifact in textures:
            if artifact is not preview:
                _reload_texture(artifact, target_dir, verify=True, keep=False)
    # 最后才交付预览图, 后续发布和旧预览释放由持有者负责
    if preview is not None:
        return _reload_texture(preview, target_dir, verify=verify, keep=True)
    return None
