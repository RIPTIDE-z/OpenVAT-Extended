# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted pure numpy OpenVAT protocol)

"""OpenVAT 标准编码协议 - 纯 numpy 实现位移/法线/自定义浮点属性编码与元数据组装 (零 bpy 依赖)"""

import math

import numpy as np

from ..contracts import EncodedVAT, RemapBounds, TextureArtifact
from ..layout import plan_uv_layout, scatter_frames_to_canvas


def round_to_nearest_ten(val, func):
    """使用指定取整函数将数值向外对齐到小数点后一位 (0.1 步长)

    val 原始浮点数值
    func 取整函数, 通常为 math.ceil 或 math.floor
    返回 对齐后的浮点数
    """
    return func(val * 10) / 10


def plan_layout(
    num_vertices,
    num_frames,
    *,
    encode_type="DEFAULT",
    normal_mode="PACKED",
    use_single_row=True,
    target_width=None,
):
    """按 OpenVAT 协议规则规划贴图尺寸与倒序 VAT_UV 布局

    num_vertices 待编码顶点数
    num_frames 待编码总帧数
    encode_type 编码模式 ("DEFAULT" 或 "CUSTOM")
    normal_mode 法线输出方式 ("NONE" / "PACKED" / "SEPARATE")
    use_single_row 是否单行排布
    target_width 兼容统一协议签名的可选定宽参数 (OpenVAT 保持单行或 2 的幂)
    返回 UVLayout 实例, 超出 8192 多行上限时返回 None
    """
    _ = target_width
    packed = encode_type != "CUSTOM" and normal_mode == "PACKED"
    return plan_uv_layout(
        num_vertices,
        num_frames,
        use_single_row=use_single_row,
        packed=packed,
        vertex_order="reversed",
    )


def _normalize_in_place_f32(buf, mins_f32, maxs_f32):
    """全程 float32 原地执行 (buf - mins) / (maxs - mins), 零 span 通道归零, 避免 float64 隐式提升

    buf shape=(F, V, 3) 的 float32 数组 (原地修改)
    mins_f32 shape=(3,) 的 float32 最小值数组
    maxs_f32 shape=(3,) 的 float32 最大值数组
    """
    spans = maxs_f32 - mins_f32
    inv_spans = np.zeros(3, dtype=np.float32)
    nonzero = spans != np.float32(0.0)
    inv_spans[nonzero] = np.float32(1.0) / spans[nonzero]
    buf -= mins_f32
    buf *= inv_spans


def _encode_normals_in_place_f32(normals):
    """全程 float32 原地将法线数组单位化并映射到 [0, 1], 消除 float64 提升与临时大数组

    normals shape=(F, V, 3) 的 float32 法线数组 (原地修改)
    """
    sq_len = np.einsum("fvc,fvc->fv", normals, normals)
    valid = sq_len > np.float32(1e-16)
    inv_len = np.zeros_like(sq_len)
    inv_len[valid] = np.float32(1.0) / np.sqrt(sq_len[valid])
    normals *= inv_len[:, :, None]
    normals *= np.float32(0.5)
    normals += np.float32(0.5)


def _image_extension(raw_format):
    """从格式枚举名推导小写文件扩展名 (如 EXR16 -> .exr, PNG8 -> .png)"""
    return "." + "".join(filter(str.isalpha, raw_format)).lower()


def _encode_custom(config, captured, uv_layout, *, in_place=True):
    """编码自定义三通道浮点顶点属性并生成 EncodedVAT 产物

    config BakeConfig 烘焙配置
    captured CapturedAnimation 原始采集缓冲
    uv_layout UVLayout 布局契约
    in_place 为 True 时原地归一化以省内存, 为 False 时先拷贝以保留原始缓冲
    返回 EncodedVAT 实例
    """
    attrs = captured.custom_attrs
    values = captured.custom_values if in_place else captured.custom_values.copy()
    num_frames = config.num_frames
    mins = np.zeros(3, dtype=np.float32)
    maxs = np.zeros(3, dtype=np.float32)
    metadata = {}

    for ch, attr in enumerate(attrs):
        if not attr or attr.upper() == "NONE":
            metadata["None"] = {"Min": 0.0, "Max": 0.0, "Frames": num_frames}
            continue
        lo = round_to_nearest_ten(float(values[:, :, ch].min()), math.floor)
        hi = round_to_nearest_ten(float(values[:, :, ch].max()), math.ceil)
        mins[ch] = np.float32(lo)
        maxs[ch] = np.float32(hi)
        metadata[attr] = {"Min": lo, "Max": hi, "Frames": num_frames}

    # 保留上游按属性名查询的格式, 同时显式记录 RGB 的顺序和空槽
    metadata["channels"] = [a if a and a.upper() != "NONE" else None for a in attrs]
    metadata["animations"] = [
        {
            "name": clip.name,
            "startFrame": clip.start_frame,
            "endFrame": clip.end_frame,
            "framerate": clip.framerate,
            "looping": clip.looping,
        }
        for clip in config.animations
    ] or [
        {
            "startFrame": config.frame_start,
            "endFrame": config.frame_end,
            "framerate": config.fps,
            "looping": True,
        }
    ]

    _normalize_in_place_f32(values, mins, maxs)
    canvas = np.zeros((uv_layout.height, uv_layout.width, 4), dtype=np.float32)
    scatter_frames_to_canvas(canvas, values, uv_layout, uv_layout.height - 1)

    ext = _image_extension(config.image_format)
    pos_artifact = TextureArtifact(
        filename=f"{config.output_name}_vat{ext}",
        pixels_rgba=canvas,
        raw_format=config.image_format,
        is_normal=False,
        reload_for_preview=False,
    )
    return EncodedVAT(
        textures=(pos_artifact,),
        uv_layout=uv_layout,
        bounds=RemapBounds(
            min_xyz=(float(mins[0]), float(mins[1]), float(mins[2])),
            max_xyz=(float(maxs[0]), float(maxs[1]), float(maxs[2])),
        ),
        metadata_filename=f"{config.output_name}-remap_info.json",
        metadata=metadata,
        enable_blender_preview=False,
    )


def encode(config, captured, uv_layout, *, in_place=False):
    """按 OpenVAT 协议将原始采集缓冲编码为贴图产物与元数据字典

    config BakeConfig 烘焙配置
    captured CapturedAnimation 原始采集缓冲
    uv_layout UVLayout 布局契约
    in_place 为 True 时原地归一化最小化内存峰值, 多协议扇出复用缓冲时可传 False
    返回 EncodedVAT 标准化产物
    """
    if config.protocol != "openvat" or uv_layout is None or uv_layout.row_layout != "wrap_major":
        raise ValueError("OpenVAT 排布或协议不匹配")
    packed = config.encode_type == "DEFAULT" and config.normal_mode == "PACKED"
    if config.num_frames * uv_layout.num_wraps * (2 if packed else 1) > uv_layout.height:
        raise ValueError("OpenVAT 画布高度不足")
    captured.validate(config, uv_layout, in_place=in_place)
    if captured.mode == "CUSTOM":
        return _encode_custom(config, captured, uv_layout, in_place=in_place)

    deltas = captured.deltas if in_place else captured.deltas.copy()
    normals = None
    if config.normal_mode != "NONE":
        normals = captured.normals if in_place else captured.normals.copy()
    raw_min = deltas.min(axis=(0, 1))
    raw_max = deltas.max(axis=(0, 1))
    overall_min = [round_to_nearest_ten(float(v), math.floor) for v in raw_min]
    overall_max = [round_to_nearest_ten(float(v), math.ceil) for v in raw_max]

    metadata = {
        "os-remap": {
            "Min": overall_min,
            "Max": overall_max,
            "Frames": config.num_frames,
            "remapped": not config.no_remap,
        },
        "animations": {
            clip.name: {
                "startFrame": clip.start_frame,
                "endFrame": clip.end_frame,
                "framerate": clip.framerate,
                "looping": clip.looping,
            }
            for clip in config.animations
        },
    }

    # EXR32 且启用无重映射时直接保留真实浮点位移, 否则全程 float32 原地归一化
    if not (config.image_format == "EXR32" and config.no_remap):
        _normalize_in_place_f32(
            deltas,
            np.asarray(overall_min, dtype=np.float32),
            np.asarray(overall_max, dtype=np.float32),
        )

    pos_canvas = np.zeros((uv_layout.height, uv_layout.width, 4), dtype=np.float32)
    scatter_frames_to_canvas(pos_canvas, deltas, uv_layout, uv_layout.height - 1)

    ext = _image_extension(config.image_format)
    textures = []

    if normals is not None:
        _encode_normals_in_place_f32(normals)
        if config.normal_mode == "PACKED":
            # 与原版正交相机 Y=0 对齐: 打包法线从图像纵向中线 (height // 2 - 1) 向下排布
            scatter_frames_to_canvas(pos_canvas, normals, uv_layout, uv_layout.height // 2 - 1)

    textures.append(
        TextureArtifact(
            filename=f"{config.output_name}_vat{ext}",
            pixels_rgba=pos_canvas,
            raw_format=config.image_format,
            is_normal=False,
            reload_for_preview=True,
        )
    )

    if normals is not None and config.normal_mode == "SEPARATE":
        nrm_canvas = np.zeros((uv_layout.height, uv_layout.width, 4), dtype=np.float32)
        scatter_frames_to_canvas(nrm_canvas, normals, uv_layout, uv_layout.height - 1)
        textures.append(
            TextureArtifact(
                filename=f"{config.output_name}_vnrm{ext}",
                pixels_rgba=nrm_canvas,
                raw_format=config.image_format,
                is_normal=True,
                reload_for_preview=False,
            )
        )

    return EncodedVAT(
        textures=tuple(textures),
        uv_layout=uv_layout,
        bounds=RemapBounds(
            min_xyz=(overall_min[0], overall_min[1], overall_min[2]),
            max_xyz=(overall_max[0], overall_max[1], overall_max[2]),
        ),
        metadata_filename=f"{config.output_name}-remap_info.json",
        metadata=metadata,
        enable_blender_preview=True,
    )
