# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""跨引擎坐标系与旋转变换数学库 (纯 numpy float32 向量化, 零 bpy 依赖)"""

import numpy as np


def blender_to_ue_positions(pos_bl, unit_scale=100.0, *, in_place=False):
    """将 Blender 右手 Z-up 米制坐标/偏移转换为 UE 左手 Z-up 厘米坐标: (x, -y, z) * unit_scale

    pos_bl shape=(..., 3) 的浮点坐标或位移数组
    unit_scale 单位缩放系数, 默认 100.0 (米转厘米)
    in_place 为 True 且输入为可写 float32 数组时原地改写, 省去整份大缓冲拷贝
    返回 同形状的 float32 UE 坐标数组
    """
    if (
        in_place
        and isinstance(pos_bl, np.ndarray)
        and pos_bl.dtype == np.float32
        and pos_bl.flags.writeable
    ):
        out = pos_bl
    else:
        out = np.array(pos_bl, dtype=np.float32, copy=True)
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
    if (
        in_place
        and isinstance(vec_bl, np.ndarray)
        and vec_bl.dtype == np.float32
        and vec_bl.flags.writeable
    ):
        out = vec_bl
    else:
        out = np.array(vec_bl, dtype=np.float32, copy=True)
    out[..., 1] *= np.float32(-1.0)
    len_sq = np.einsum("...i,...i->...", out, out)
    valid = len_sq > np.float32(1e-16)
    inv_len = np.zeros_like(len_sq)
    inv_len[valid] = np.float32(1.0) / np.sqrt(len_sq[valid])
    out *= inv_len[..., None]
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

    if np.any(b0):
        s = np.sqrt(np.maximum(trace[b0] + np.float32(1.0), eps)) * np.float32(2.0)
        inv_s = np.float32(1.0) / s
        q[b0, 3] = quarter * s
        q[b0, 0] = (m21[b0] - m12[b0]) * inv_s
        q[b0, 1] = (m02[b0] - m20[b0]) * inv_s
        q[b0, 2] = (m10[b0] - m01[b0]) * inv_s
    if np.any(b1):
        s = np.sqrt(np.maximum(np.float32(1.0) + m00[b1] - m11[b1] - m22[b1], eps)) * np.float32(
            2.0
        )
        inv_s = np.float32(1.0) / s
        q[b1, 3] = (m21[b1] - m12[b1]) * inv_s
        q[b1, 0] = quarter * s
        q[b1, 1] = (m01[b1] + m10[b1]) * inv_s
        q[b1, 2] = (m02[b1] + m20[b1]) * inv_s
    if np.any(b2):
        s = np.sqrt(np.maximum(np.float32(1.0) + m11[b2] - m00[b2] - m22[b2], eps)) * np.float32(
            2.0
        )
        inv_s = np.float32(1.0) / s
        q[b2, 3] = (m02[b2] - m20[b2]) * inv_s
        q[b2, 0] = (m01[b2] + m10[b2]) * inv_s
        q[b2, 1] = quarter * s
        q[b2, 2] = (m12[b2] + m21[b2]) * inv_s
    if np.any(b3):
        s = np.sqrt(np.maximum(np.float32(1.0) + m22[b3] - m00[b3] - m11[b3], eps)) * np.float32(
            2.0
        )
        inv_s = np.float32(1.0) / s
        q[b3, 3] = (m10[b3] - m01[b3]) * inv_s
        q[b3, 0] = (m02[b3] + m20[b3]) * inv_s
        q[b3, 1] = (m12[b3] + m21[b3]) * inv_s
        q[b3, 2] = quarter * s

    norm_sq = np.einsum("ij,ij->i", q, q)
    valid = norm_sq > eps
    inv_norm = np.zeros_like(norm_sq)
    inv_norm[valid] = np.float32(1.0) / np.sqrt(norm_sq[valid])
    q *= inv_norm[:, None]
    if not np.all(valid):
        q[~valid] = np.array([0.0, 0.0, 0.0, 1.0], dtype=np.float32)
    return q.reshape((*shape, 4))


def matrices_to_quaternions_xyzw(mats):
    """将批量 3x3 正交旋转矩阵 (det=+1) 向量化转换为单位四元数 (qx, qy, qz, qw)

    mats shape=(..., 3, 3) 的旋转矩阵数组, 列向量为 [BasisX, BasisY, BasisZ]
    返回 shape=(..., 4) 的 float32 单位四元数数组 (qx, qy, qz, qw)
    """
    m = np.asarray(mats, dtype=np.float32)
    return _basis_columns_to_quaternions_xyzw(m[..., :, 0], m[..., :, 1], m[..., :, 2])


def build_tbn_quaternions_ue(normals_ue, tangents_ue=None, *, in_place=False):
    """由每帧 UE 空间法线与可选切线构造绝对 TBN 朝向四元数, 保证 det=+1 与帧间半球对齐

    normals_ue shape=(F, V, 3) 的 UE 空间单位法线数组
    tangents_ue 可选 shape=(F, V, 3) 的 UE 空间切线数组, 为 None 时自动生成正交切线
    in_place 为 True 时直接复用已单位化的 normals_ue 与可写 tangents_ue 缓冲, 减少峰值内存
    返回 shape=(F, V, 4) 的 float32 单位四元数 (qx, qy, qz, qw),
        满足 Rotate(q, (0,0,1)) == N_ue 且 Rotate(q, (1,0,0)) == T_ue
    """
    reuse_n = (
        in_place
        and isinstance(normals_ue, np.ndarray)
        and normals_ue.dtype == np.float32
        and normals_ue.flags.writeable
    )
    n = normals_ue if reuse_n else np.array(normals_ue, dtype=np.float32, copy=True)
    n_sq = np.einsum("...i,...i->...", n, n)
    valid_n = n_sq > np.float32(1e-16)
    inv_n = np.zeros_like(n_sq)
    inv_n[valid_n] = np.float32(1.0) / np.sqrt(n_sq[valid_n])
    n *= inv_n[..., None]
    if not np.all(valid_n):
        n[~valid_n] = np.array([0.0, 0.0, 1.0], dtype=np.float32)

    if tangents_ue is None:
        t = _fallback_tangents(n)
    else:
        # 对输入切线做施密特正交化, 仅对极少数共线/零切线顶点延迟计算备选切线
        reuse_t = (
            in_place
            and isinstance(tangents_ue, np.ndarray)
            and tangents_ue.dtype == np.float32
            and tangents_ue.flags.writeable
        )
        t = tangents_ue if reuse_t else np.array(tangents_ue, dtype=np.float32, copy=True)
        proj = np.einsum("...i,...i->...", t, n)
        t -= proj[..., None] * n
        t_sq = np.einsum("...i,...i->...", t, t)
        valid_t = t_sq > np.float32(1e-8)
        inv_t = np.zeros_like(t_sq)
        inv_t[valid_t] = np.float32(1.0) / np.sqrt(t_sq[valid_t])
        t *= inv_t[..., None]
        if not np.all(valid_t):
            t[~valid_t] = _fallback_tangents(n[~valid_t])

    # 因 n 与 t 已严格单位化且正交, BasisY = N x T 天然为单位正交向量且 det([T, B, N]) == +1
    b = np.cross(n, t)
    quats = _basis_columns_to_quaternions_xyzw(t, b, n)

    # 向量化前缀积帧间半球对齐 (零 Python 帧循环): 保证相邻两帧 dot(q_t, q_{t-1}) >= 0
    if quats.shape[0] > 1:
        dots = np.einsum("fvk,fvk->fv", quats[1:], quats[:-1])
        step_signs = np.where(dots < np.float32(0.0), np.int8(-1), np.int8(1))
        cum_signs = np.cumprod(step_signs, axis=0, dtype=np.int8)
        quats[1:] *= cum_signs[..., None].astype(np.float32)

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
