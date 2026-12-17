# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted pure numpy layout module)

"""VAT 贴图分辨率规划、UV 坐标计算与连续折行块画布排布 (零 bpy 依赖)"""

import math

import numpy as np

from .contracts import UVLayout


def calculate_pot_resolution(num_vertices, num_frames, *, packed=False):
    """在 64~8192 的 2 的幂范围内搜索面积最小且长宽比不超过 2:1 的多行 VAT 分辨率

    num_vertices 待编码顶点数
    num_frames 待编码总帧数
    packed 为 True 时上下两半分别容纳位置与法线, 需求高度翻倍
    返回 (width, height, num_wraps) 三元组, 无合适候选时返回 None
    """
    height_factor = 2 if packed else 1
    best = None
    best_area = float("inf")

    width = 64
    while width <= 8192:
        num_wraps = math.ceil(num_vertices / width)
        raw_height = num_frames * num_wraps * height_factor
        height = 1 if raw_height <= 1 else 2 ** math.ceil(math.log2(raw_height))

        # 过滤长宽比大于 2:1 的狭长纹理, 避免游戏引擎纹理流送或硬件尺寸受限
        if abs(math.log2(width) - math.log2(height)) <= 1:
            area = width * height
            if area < best_area:
                best = (width, height, num_wraps)
                best_area = area
        width *= 2

    return best


def plan_uv_layout(
    num_vertices,
    num_frames,
    *,
    use_single_row=True,
    packed=False,
    vertex_order="reversed",
):
    """按单行或 2 的幂多行策略规划贴图与 UV 布局契约

    num_vertices 待编码顶点数
    num_frames 待编码总帧数
    use_single_row 为 True 时贴图宽等于顶点数, 为 False 时自动 2 的幂多行折行
    packed 是否在单张贴图上下半区打包位置与法线
    vertex_order 顶点槽位顺序 ("reversed" 或 "ascending")
    返回 UVLayout 实例, 超出多行上限时返回 None
    """
    if use_single_row:
        height = num_frames * 2 if packed else num_frames
        return UVLayout(
            width=num_vertices,
            height=height,
            num_frames=num_frames,
            num_wraps=1,
            vertex_order=vertex_order,
        )

    pot = calculate_pot_resolution(num_vertices, num_frames, packed=packed)
    if pot is None:
        return None
    width, height, num_wraps = pot
    return UVLayout(
        width=width,
        height=height,
        num_frames=num_frames,
        num_wraps=num_wraps,
        vertex_order=vertex_order,
    )


def compute_loop_uvs(loop_vertex_indices, num_verts, uv_layout):
    """按 UVLayout 契约向量化计算每个网格 Loop 的 VAT_UV 像素中心坐标

    loop_vertex_indices shape=(L,) 的 int32 数组, 记录每个 Loop 对应的顶点索引
    num_verts 网格总顶点数
    uv_layout UVLayout 布局契约
    返回 shape=(L * 2,) 的 float32 扁平 UV 数组 [u0, v0, u1, v1, ...]
    """
    # 与 scatter_frames_to_canvas 共享同一份 vertex_order 约定, 杜绝 UV 与贴图列序错位
    if uv_layout.vertex_order == "reversed":
        slots = (num_verts - 1) - loop_vertex_indices
    else:
        slots = loop_vertex_indices

    inv_w = np.float32(1.0 / uv_layout.width)
    inv_h = np.float32(1.0 / uv_layout.height)
    uv_x = (slots % uv_layout.width).astype(np.float32) * inv_w + inv_w * np.float32(0.5)
    uv_y = (
        np.float32(1.0)
        - ((slots // uv_layout.width) * uv_layout.num_frames).astype(np.float32) * inv_h
        - inv_h * np.float32(0.5)
    )

    uv_flat = np.empty(loop_vertex_indices.shape[0] * 2, dtype=np.float32)
    uv_flat[0::2] = uv_x
    uv_flat[1::2] = uv_y
    return uv_flat


def scatter_frames_to_canvas(canvas, data_fvc, uv_layout, y_base):
    """按连续折行块将 (F, V, 3) 顶点帧数据切片写入 (H, W, 4) 画布, 零随机花式索引开销

    canvas 目标 shape=(H, W, 4) 的 float32 画布 (原地写入)
    data_fvc shape=(F, V, 3) 的编码后三通道 float32 数据
    uv_layout UVLayout 布局契约
    y_base 第 0 帧第 0 折行在 Blender 底边坐标系下的起始 Y 索引 (位置区为 H-1, 打包法线区为 H//2-1)
    """
    num_verts = data_fvc.shape[1]
    width = uv_layout.width
    num_frames = uv_layout.num_frames
    num_wraps = math.ceil(num_verts / width)

    # 帧序反转以适配 Blender 图像数组第 0 行在底部的存储约定, 顶点序按契约决定是否反转
    ordered = data_fvc[::-1, ::-1, :] if uv_layout.vertex_order == "reversed" else data_fvc[::-1]
    for wrap_idx in range(num_wraps):
        start = wrap_idx * width
        end = min(start + width, num_verts)
        span = end - start
        y_top = y_base - wrap_idx * num_frames
        y_low = y_top - num_frames + 1
        canvas[y_low : y_top + 1, :span, :3] = ordered[:, start:end, :]
        canvas[y_low : y_top + 1, :span, 3] = np.float32(1.0)
