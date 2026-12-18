# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""跨层数据契约 - 定义配置、原始采集缓冲、UV 排布与编码产物的纯数据结构 (零 bpy 依赖)"""

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import numpy as np

# 顶点在贴图中的索引排布方向: reversed 兼容 OpenVAT 原版解码节点, ascending 面向标准引擎协议
VertexOrder = Literal["reversed", "ascending"]

# Windows 非法路径字符与控制字符正则
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# Windows 保留设备名集合
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def sanitize_output_name(raw_name, fallback="vat_output"):
    """清洗物体或集合名称为安全单层文件名, 防止路径穿越与 Windows 非法文件名

    raw_name 原始 Blender 物体名或集合名
    fallback 清洗后为空时的默认回退名
    返回 安全的单层文件/目录基础名
    """
    cleaned = _INVALID_FILENAME_CHARS.sub("_", str(raw_name or ""))
    # 消除任何 ".." 路径穿越片段, 并去掉首尾空格与句点 (Windows 禁止文件名以空格或点结尾)
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned.strip(" .")
    if not cleaned or not cleaned.strip("_"):
        return fallback
    if cleaned.split(".", 1)[0].rstrip().upper() in _WINDOWS_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


@dataclass(frozen=True)
class AnimClip:
    """单条命名动画片段的时间轴元数据"""

    name: str
    start_frame: int
    end_frame: int
    framerate: float
    looping: bool


@dataclass(frozen=True)
class BakeConfig:
    """单次 VAT 烘焙的完整显式配置, 隔离 UI 属性组与底层管线"""

    output_dir: Path
    output_name: str
    frame_start: int
    frame_end: int
    fps: float = 30.0
    protocol: str = "openvat"
    encode_type: str = "DEFAULT"
    normal_mode: str | None = None
    image_format: str = "EXR16"
    no_remap: bool = False
    use_single_row: bool | None = None
    mesh_format: str = "FBX"
    export_mesh: bool = True
    clean_mesh: bool = True
    unit_scale: float | None = None
    fbx_unit_scale: float | None = None
    embed_bounds_geo: bool = True
    target_width: int | Literal["AUTO"] | None = None
    interframe_interpolation: bool = True
    custom_attrs: tuple[str, str, str] = ("NONE", "NONE", "NONE")
    animations: tuple[AnimClip, ...] = ()
    proxy_method: str = "START_FRAME"
    rest_frame: float | None = None
    memory_limit_mb: int = 4096

    def __post_init__(self):
        """按协议补齐缺省值, 区分显式指定的 POT 与未指定的 UE 默认排布"""
        ue = self.protocol == "ue_vat3_sbd"
        if self.normal_mode is None:
            mode = "QUATERNION" if ue else "PACKED"
            object.__setattr__(
                self, "normal_mode", "NONE" if self.encode_type == "CUSTOM" else mode
            )
        if self.use_single_row is None:
            object.__setattr__(self, "use_single_row", not ue)
            if ue and self.target_width is None:
                object.__setattr__(self, "target_width", 1024)

    @property
    def num_frames(self):
        """返回本次烘焙包含的总帧数"""
        return self.frame_end - self.frame_start + 1


def _validate_clips(config):
    """动画名称是清单键, 禁止在字典构造时静默丢失片段"""
    seen = set()
    for clip in config.animations:
        name = clip.name.strip()
        if not name or name in seen:
            raise ValueError(f"动画片段名称为空或重复: {clip.name!r}")
        seen.add(name)
        if not config.frame_start <= clip.start_frame <= clip.end_frame <= config.frame_end:
            raise ValueError(f"片段 {name} 不在烘焙区间内")
        if not math.isfinite(clip.framerate) or clip.framerate <= 0:
            raise ValueError(f"片段 {name} 的帧率无效")


def _validate_encoding(config):
    """协议与文件格式必须能表达全部请求的通道"""
    if config.protocol == "ue_vat3_sbd":
        if config.num_frames < 2 or config.encode_type != "DEFAULT":
            raise ValueError("UE VAT 3.0 只支持至少两帧的标准动画")
        if config.normal_mode not in {"QUATERNION", "COMPRESSED_ALPHA"}:
            raise ValueError("UE VAT 3.0 的法线模式无效")
        if config.image_format == "PNG8" and config.normal_mode == "COMPRESSED_ALPHA":
            raise ValueError("PNG8 的 Alpha 无法保存 10 位法线, 请改用 EXR16 或四元数")
        if config.export_mesh and config.mesh_format != "FBX":
            raise ValueError("UE 一键导入仅支持 FBX 静态网格")
        if config.use_single_row and config.target_width is not None:
            raise ValueError("单行模式不能同时设置定宽或自动排布")
    elif config.protocol != "openvat" or config.normal_mode not in {"PACKED", "SEPARATE", "NONE"}:
        raise ValueError("不支持的编码协议或法线模式")
    _validate_channels(config)


def _validate_channels(config):
    """自定义属性保留旧元数据字段, 拒绝与新增保留键重名"""
    if config.encode_type == "CUSTOM":
        if config.proxy_method == "SELECTED_OBJECT":
            raise ValueError("自定义属性模式不支持另选代理")
        attrs = [a for a in config.custom_attrs if a and a.upper() != "NONE"]
        if len(config.custom_attrs) != 3 or not attrs or len(set(attrs)) != len(attrs):
            raise ValueError("自定义 RGB 属性至少选择一个, 且不能重复")
        if set(attrs) & {"animations", "channels", "os-remap", "_openvat"}:
            raise ValueError("自定义属性名称与清单保留字段冲突")
    elif config.encode_type != "DEFAULT":
        raise ValueError("不支持的编码模式")


def validate_bake_config(config):
    """面板、无头管线与直接编码共用的输入约束, 不修改场景"""
    if any(
        type(v) is not int for v in (config.frame_start, config.frame_end, config.memory_limit_mb)
    ):
        raise ValueError("帧范围和内存预算必须是整数")
    if config.num_frames < 1 or not math.isfinite(config.fps) or config.fps <= 0:
        raise ValueError("烘焙区间或帧率无效")
    if config.image_format not in {"PNG8", "PNG16", "EXR16", "EXR32"}:
        raise ValueError("不支持的贴图格式")
    if config.export_mesh and config.mesh_format not in {"FBX", "GLB", "GLTF"}:
        raise ValueError("不支持的模型格式")
    if config.no_remap and (config.protocol, config.encode_type, config.image_format) != (
        "openvat",
        "DEFAULT",
        "EXR32",
    ):
        raise ValueError("只有 OpenVAT 标准 EXR32 可跳过重映射")
    for value in (config.unit_scale, config.fbx_unit_scale, config.memory_limit_mb):
        if value is not None and (not math.isfinite(value) or value <= 0):
            raise ValueError("单位倍率和内存预算必须是有限正数")
    _validate_encoding(config)
    _validate_clips(config)


@dataclass(frozen=True)
class RemapBounds:
    """三通道重映射上下界 (用于 JSON 写出与预览解码器还原)"""

    min_xyz: tuple[float, float, float]
    max_xyz: tuple[float, float, float]


@dataclass(frozen=True)
class UVLayout:
    """贴图分辨率、折行数与顶点顺序契约, 由编码协议生成并被 UV 写入与画布排布共同消费"""

    width: int
    height: int
    num_frames: int
    num_wraps: int
    vertex_order: VertexOrder = "reversed"
    row_layout: Literal["wrap_major", "frame_major"] = "wrap_major"


@dataclass
class CapturedAnimation:
    """引擎无关的 Blender 逐帧浮点原始缓冲 (上游采集层与下游编码协议之间的中间表示)"""

    mode: str
    vertex_count: int
    frame_start: int
    frame_end: int
    deltas: np.ndarray | None = None
    normals: np.ndarray | None = None
    tangents: np.ndarray | None = None
    rest_positions: np.ndarray | None = None
    custom_values: np.ndarray | None = None
    custom_attrs: tuple[str, str, str] = ("NONE", "NONE", "NONE")
    consumed: bool = field(default=False, init=False, repr=False)

    def validate(self, config, layout, *, in_place):
        """拒绝复用已消耗的缓冲, 在任何原地修改前检查输入和排布的一致性"""
        validate_bake_config(config)
        if self.consumed:
            raise ValueError("采集缓冲已被原地编码消耗, 复用时请使用 in_place=False")
        if (self.mode, self.frame_start, self.frame_end) != (
            config.encode_type,
            config.frame_start,
            config.frame_end,
        ):
            raise ValueError("采集区间或模式与配置不符")
        if self.vertex_count < 1 or layout is None or layout.num_frames != config.num_frames:
            raise ValueError("顶点数或排布无效")
        if not 1 <= layout.width <= 8192 or not 1 <= layout.height <= 8192:
            raise ValueError("贴图分辨率超出 8192 上限")
        if layout.num_wraps != math.ceil(self.vertex_count / layout.width):
            raise ValueError("排布折行数与顶点数不符")
        self._validate_buffers(config, in_place)
        self.consumed = in_place

    def _validate_buffers(self, config, in_place):
        """原地路径只接收可写、相互独立的数据, 防止别名使坐标被多次换算"""
        seen = []
        if self.rest_positions is not None:
            seen.append(self.rest_positions)
        for label, buf in self._buffers(config):
            if buf is None or buf.shape != (config.num_frames, self.vertex_count, 3):
                raise ValueError(f"{label} 缓冲形状不匹配")
            if in_place and (
                buf.dtype != np.float32
                or not buf.flags.writeable
                or any(np.may_share_memory(buf, other) for other in seen)
            ):
                raise ValueError(f"{label} 不是独立可写的 float32 缓冲, 请改用 in_place=False")
            seen.append(buf)
            if not np.isfinite(buf).all():
                raise ValueError(f"{label} 中存在 NaN 或 Inf")
        if self.rest_positions is not None and (
            self.rest_positions.shape != (self.vertex_count, 3)
            or not np.isfinite(self.rest_positions).all()
        ):
            raise ValueError("基准坐标无效")

    def _buffers(self, config):
        if self.mode == "CUSTOM":
            if self.custom_attrs != config.custom_attrs:
                raise ValueError("自定义通道与采集结果不一致")
            yield "自定义属性", self.custom_values
            return
        yield "位移", self.deltas
        if config.normal_mode != "NONE":
            yield "法线", self.normals
        if self.tangents is not None:
            yield "切线", self.tangents


@dataclass(frozen=True)
class TextureArtifact:
    """单张待落盘贴图的像素缓冲与写盘规格"""

    filename: str
    pixels_rgba: np.ndarray
    raw_format: str
    is_normal: bool = False
    has_alpha: bool = False
    reload_for_preview: bool = False


@dataclass(frozen=True)
class EncodedVAT:
    """编码协议的标准化完整产出, 供通用 I/O 层写盘与装配预览 (零协议硬编码)"""

    textures: tuple[TextureArtifact, ...]
    uv_layout: UVLayout
    bounds: RemapBounds
    metadata_filename: str
    metadata: dict
    enable_blender_preview: bool = True
    extra: dict = field(default_factory=dict)
