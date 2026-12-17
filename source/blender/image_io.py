# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted generic TextureArtifact writer)

"""Blender 通用贴图落盘模块 - 消费任意协议产出的 TextureArtifact 并通过 Raw 场景一次性写盘"""

import bpy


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

    if raw_format == "PNG8":
        img_settings.file_format = "PNG"
        img_settings.color_mode = "RGBA" if has_alpha else "RGB"
        img_settings.color_depth = "8"
        img_settings.compression = 0
    elif raw_format == "PNG16":
        img_settings.file_format = "PNG"
        img_settings.color_mode = "RGBA" if has_alpha else "RGB"
        img_settings.color_depth = "16"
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


def save_textures(textures, target_dir):
    """批量将 EncodedVAT.textures 落盘到目标子目录, 复用单个 Raw 场景并按需回载预览 Image

    textures TextureArtifact 元组
    target_dir 贴图输出子目录 Path
    返回 标记了 reload_for_preview=True 的首个已加载 Blender Image (无则返回 None)
    """
    if not textures:
        return None

    target_dir.mkdir(parents=True, exist_ok=True)
    save_scene = bpy.data.scenes.new(name="__ov_save_scene")
    tmp_cache = {}
    preview_image = None

    try:
        for artifact in textures:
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
                tmp_img.colorspace_settings.name = "Non-Color"
                tmp_cache[size_key] = tmp_img

            output_path = str(target_dir / artifact.filename)
            tmp_img.pixels.foreach_set(artifact.pixels_rgba.ravel())
            _configure_save_scene(
                save_scene,
                artifact.raw_format,
                is_normal=artifact.is_normal,
                has_alpha=artifact.has_alpha,
            )
            tmp_img.save_render(output_path, scene=save_scene)

            if artifact.reload_for_preview:
                existing = bpy.data.images.get(artifact.filename)
                if existing is not None:
                    bpy.data.images.remove(existing)
                loaded = bpy.data.images.load(output_path, check_existing=False)
                loaded.name = artifact.filename
                loaded.colorspace_settings.name = "Non-Color"
                if "EXR" in artifact.raw_format:
                    loaded.use_half_precision = False
                if preview_image is None:
                    preview_image = loaded
    finally:
        for img in tmp_cache.values():
            bpy.data.images.remove(img)
        bpy.data.scenes.remove(save_scene)

    return preview_image
