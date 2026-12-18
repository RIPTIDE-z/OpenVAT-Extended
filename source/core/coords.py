# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""跨引擎坐标系与旋转变换数学库 (纯 numpy float32 向量化, 零 bpy 依赖)"""

import numpy as np

# 按顶点帧样本数限制临时缓冲, 单帧超大网格也要分批
_TBN_BLOCK_SIZE = 65536


def _vector_buffer(vectors, in_place):
    """仅复用可写 float32 数组, 其余输入在当前块内转为独立缓冲"""
    if (
        in_place
        and isinstance(vectors, np.ndarray)
        and vectors.dtype == np.float32
        and vectors.flags.writeable
    ):
        return vectors
    return np.array(vectors, dtype=np.float32, copy=True)


def _normalize_in_place(vectors, min_sq, *, normalized=False):
    """复用长度平方缓冲做单位化, 返回需要由调用方按语义回退的退化掩码"""
    length_sq = np.einsum("...i,...i->...", vectors, vectors)
    invalid = ~(np.isfinite(length_sq) & (length_sq > min_sq))
    if invalid.any():
        length_sq[invalid] = np.float32(1.0)
    else:
        invalid = None
    if not normalized:
        np.sqrt(length_sq, out=length_sq)
        np.reciprocal(length_sq, out=length_sq)
        vectors *= length_sq[..., None]
    return invalid


def blender_to_ue_positions(pos_bl, unit_scale=100.0, *, in_place=False):
    """将 Blender 右手 Z-up 米制坐标/偏移转换为 UE 左手 Z-up 厘米坐标: (x, -y, z) * unit_scale

    pos_bl shape=(..., 3) 的浮点坐标或位移数组
    unit_scale 单位缩放系数, 默认 100.0 (米转厘米)
    in_place 为 True 且输入为可写 float32 数组时原地改写, 省去整份大缓冲拷贝
    返回 同形状的 float32 UE 坐标数组
    """
    out = _vector_buffer(pos_bl, in_place)
    out[..., 1] *= np.float32(-1.0)
    if unit_scale != 1.0:
        out *= np.float32(unit_scale)
    return out


def ue_to_blender_point(point_ue, fbx_unit_scale=100.0):
    """将 UE 左手厘米坐标反算回 Blender 右手米制坐标, 用于在 FBX 中埋入隐藏 Bounds 三角形

    point_ue 三元素 (x, y, z) UE 坐标
    fbx_unit_scale Blender FBX 导出至 UE 的默认单位倍率 (100.0)
    返回 (bx, by, bz) 浮点三元组
    """
    inv = 1.0 / float(fbx_unit_scale)
    return (float(point_ue[0]) * inv, -float(point_ue[1]) * inv, float(point_ue[2]) * inv)


def blender_to_ue_vectors(vec_bl, *, in_place=False):
    """将 Blender 方向向量 (法线/切线) 转换到 UE 左手 Z-up 并单位化: normalize(x, -y, z)

    vec_bl shape=(..., 3) 的方向向量数组
    in_place 为 True 且输入为可写 float32 数组时原地改写, 降低大网格编码期峰值内存
    返回 单位化后的 float32 UE 方向向量数组
    """
    out = _vector_buffer(vec_bl, in_place)
    out[..., 1] *= np.float32(-1.0)
    # 连续采集缓冲只需一组, 非连续视图按前导维度取子视图以免 reshape 复制整份数据
    data = out.reshape(-1, 3) if out.flags.c_contiguous else np.atleast_2d(out)
    for index in np.ndindex(data.shape[:-2]):
        vectors = data[index]
        for start in range(0, len(vectors), _TBN_BLOCK_SIZE):
            block = vectors[start : start + _TBN_BLOCK_SIZE]
            invalid = _normalize_in_place(block, np.float32(1e-16))
            if invalid is not None:
                block[invalid] = np.float32(0.0)
    return out


def _fallback_tangents(normals):
    """当网格无切线或切线与法线共线时, 构造确定且连续的正交备选切线

    normals shape=(..., 3) 的单位法线数组
    返回 与法线正交的单位切线数组
    """
    ref = np.empty_like(normals, dtype=np.float32)
    use_y = np.abs(normals[..., 0]) > np.float32(0.9)
    ref[:] = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    ref[use_y] = np.array([0.0, 1.0, 0.0], dtype=np.float32)
    # 施密特正交化: T = normalize(ref - dot(ref, N) * N)
    dot_rn = np.einsum("...i,...i->...", ref, normals)
    ref -= dot_rn[..., None] * normals
    len_sq = np.einsum("...i,...i->...", ref, ref)
    inv_len = np.float32(1.0) / np.sqrt(np.maximum(len_sq, np.float32(1e-16)))
    ref *= inv_len[..., None]
    return ref


def _basis_columns_to_quaternions_xyzw(col_x, col_y, col_z):
    """直接由三个正交基列向量 [BasisX, BasisY, BasisZ] 在 float32 下向量化计算单位四元数

    相比先 stack 3x3 矩阵再转 float64, 省去完整 (F,V,3,3) 矩阵与 float64 中间缓冲分配,
    Shepperd 四分支法在每条分支均满足 s >= 2.0, float32 精度即可达到 < 1e-6
    """
    shape = col_x.shape[:-1]
    t = col_x.reshape(-1, 3)
    b = col_y.reshape(-1, 3)
    n = col_z.reshape(-1, 3)
    count = t.shape[0]
    q = np.empty((count, 4), dtype=np.float32)

    m00, m10, m20 = t[:, 0], t[:, 1], t[:, 2]
    m01, m11, m21 = b[:, 0], b[:, 1], b[:, 2]
    m02, m12, m22 = n[:, 0], n[:, 1], n[:, 2]
    trace = m00 + m11 + m22

    # Shepperd 四分支法: 始终取最大对角项开方, 避免接近 180 度旋转时的数值奇点
    b0 = trace > np.float32(0.0)
    b1 = (~b0) & (m00 >= m11) & (m00 >= m22)
    b2 = (~b0) & (~b1) & (m11 >= m22)
    b3 = (~b0) & (~b1) & (~b2)

    eps = np.float32(1e-12)
    quarter = np.float32(0.25)

    # 每个分支只扫描一次布尔掩码, 后续各分量读写复用同一组整数索引
    idx = np.flatnonzero(b0)
    if idx.size:
        s = np.sqrt(np.maximum(trace[idx] + np.float32(1.0), eps)) * np.float32(2.0)
        inv_s = np.float32(1.0) / s
        q[idx, 3] = quarter * s
        q[idx, 0] = (m21[idx] - m12[idx]) * inv_s
        q[idx, 1] = (m02[idx] - m20[idx]) * inv_s
        q[idx, 2] = (m10[idx] - m01[idx]) * inv_s
    idx = np.flatnonzero(b1)
    if idx.size:
        s = np.sqrt(np.maximum(np.float32(1.0) + m00[idx] - m11[idx] - m22[idx], eps)) * np.float32(
            2.0
        )
        inv_s = np.float32(1.0) / s
        q[idx, 3] = (m21[idx] - m12[idx]) * inv_s
        q[idx, 0] = quarter * s
        q[idx, 1] = (m01[idx] + m10[idx]) * inv_s
        q[idx, 2] = (m02[idx] + m20[idx]) * inv_s
    idx = np.flatnonzero(b2)
    if idx.size:
        s = np.sqrt(np.maximum(np.float32(1.0) + m11[idx] - m00[idx] - m22[idx], eps)) * np.float32(
            2.0
        )
        inv_s = np.float32(1.0) / s
        q[idx, 3] = (m02[idx] - m20[idx]) * inv_s
        q[idx, 0] = (m01[idx] + m10[idx]) * inv_s
        q[idx, 1] = quarter * s
        q[idx, 2] = (m12[idx] + m21[idx]) * inv_s
    idx = np.flatnonzero(b3)
    if idx.size:
        s = np.sqrt(np.maximum(np.float32(1.0) + m22[idx] - m00[idx] - m11[idx], eps)) * np.float32(
            2.0
        )
        inv_s = np.float32(1.0) / s
        q[idx, 3] = (m10[idx] - m01[idx]) * inv_s
        q[idx, 0] = (m02[idx] + m20[idx]) * inv_s
        q[idx, 1] = (m12[idx] + m21[idx]) * inv_s
        q[idx, 2] = quarter * s

    invalid = _normalize_in_place(q, eps)
    if invalid is not None:
        q[invalid] = (0.0, 0.0, 0.0, 1.0)
    return q.reshape((*shape, 4))


def _tbn_block(normals, tangents, *, in_place, normalized):
    """仅在当前块内构造右手正交基, 退化法线回退到 +Z"""
    n = _vector_buffer(normals, in_place)
    invalid_n = _normalize_in_place(n, np.float32(1e-16), normalized=normalized)
    if invalid_n is not None:
        n[invalid_n] = (0.0, 0.0, 1.0)

    if tangents is None:
        t = _fallback_tangents(n)
    else:
        # 即使输入已单位化, 正交投影仍会改变切线长度, 必须对投影结果归一化
        t = _vector_buffer(tangents, in_place)
        proj = np.einsum("...i,...i->...", t, n)
        t -= proj[..., None] * n
        invalid_t = _normalize_in_place(t, np.float32(1e-8))
        if invalid_t is not None:
            t[invalid_t] = _fallback_tangents(n[invalid_t])

    # 因 n 与 t 已严格单位化且正交, BasisY = N x T 天然为单位正交向量且 det([T, B, N]) == +1
    return _basis_columns_to_quaternions_xyzw(t, np.cross(n, t), n)


def _align_hemispheres(quats, previous_sign):
    """保留首帧方向, 用帧间点积符号的前缀积将后续帧对齐到相邻半球"""
    if quats.shape[0] <= 1:
        return previous_sign
    dots = np.einsum("fvk,fvk->fv", quats[1:], quats[:-1])
    signs = np.where(dots < np.float32(0.0), np.int8(-1), np.int8(1))
    if previous_sign is not None:
        # 精确旋转 180 度时点积为零, 锚点本身无法传递符号, 沿用上块前缀积以匹配整块计算
        np.copyto(signs[0], previous_sign, where=dots[0] == 0)
    np.cumprod(signs, axis=0, dtype=np.int8, out=signs)
    quats[1:] *= signs[..., None]
    return signs[-1].copy()


def build_tbn_quaternions_ue(normals_ue, tangents_ue=None, *, in_place=False, normalized=False):
    """由每帧 UE 空间法线与可选切线构造绝对 TBN 朝向四元数, 保证 det=+1 与帧间半球对齐

    normals_ue shape=(F, V, 3) 的 UE 空间法线数组
    tangents_ue 可选同形状 UE 空间切线数组, 为 None 时自动生成正交切线
    in_place 为 True 时可复用可写 float32 输入缓冲
    normalized 为 True 表示输入已单位化, 跳过法线重复归一化, 仍处理零向量和共线切线
    返回 shape=(F, V, 4) 的 float32 单位四元数 (qx, qy, qz, qw)
    """
    normals = np.asarray(normals_ue)
    tangents = None if tangents_ue is None else np.asarray(tangents_ue)
    if normals.ndim != 3 or normals.shape[-1] != 3:
        raise ValueError("Normals must have shape (frames, vertices, 3)")
    if tangents is not None and tangents.shape != normals.shape:
        raise ValueError("Tangents and normals must have the same shape")
    # 输入可能是同一数组的重叠视图, 原地投影会改写法线或尚未处理的块
    if in_place and tangents is not None and np.may_share_memory(normals, tangents):
        in_place = False

    frames, vertices, _ = normals.shape
    quats = np.empty((frames, vertices, 4), dtype=np.float32)
    for v in range(0, vertices, _TBN_BLOCK_SIZE):
        end_v = min(v + _TBN_BLOCK_SIZE, vertices)
        frame_step = _TBN_BLOCK_SIZE // (end_v - v)
        previous_sign = None
        for f in range(0, frames, frame_step):
            end_f = min(f + frame_step, frames)
            block = np.s_[f:end_f, v:end_v]
            quats[block] = _tbn_block(
                normals[block],
                None if tangents is None else tangents[block],
                in_place=in_place,
                normalized=normalized,
            )
            # 以上一块已对齐的末帧为锚点, 只修正当前块的符号
            previous_sign = _align_hemispheres(quats[max(0, f - 1) : end_f, v:end_v], previous_sign)
    return quats


def rotate_vector_by_quat(quats, vec):
    """按 UE4 MF_VAT_SoftBodyDeformation 相同公式用四元数旋转向量: v + 2(i x (w*v + i x v))

    quats shape=(..., 4) 的四元数数组 (qx, qy, qz, qw)
    vec 三元素基向量, 如 (0, 0, 1) 或 (1, 0, 0)
    返回 shape=(..., 3) 的旋转后向量数组
    """
    q_xyz = quats[..., :3]
    q_w = quats[..., 3:4]
    v = np.broadcast_to(np.asarray(vec, dtype=np.float32), q_xyz.shape)
    return v + np.float32(2.0) * np.cross(q_xyz, q_w * v + np.cross(q_xyz, v))
