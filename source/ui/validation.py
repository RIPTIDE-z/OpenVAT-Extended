# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""UI 与算子共享的前置校验与布局规划辅助 - 解耦 panels 与 operators 的反向依赖"""

import math
from pathlib import Path

import bpy

from ..blender.capture import PREVIEW_COLLECTION
from ..core.profiles import get_profile
from .translate import tr, tr_report


def get_active_object(context):
    """统一读取当前活动物体, 避免不同区域上下文中 active_object 与 object 行为不一致

    context 当前 Blender 上下文
    返回 活动 Blender 物体或 None
    """
    return getattr(context, "active_object", None) or getattr(context, "object", None)


def resolve_output_dir(settings):
    """把输出目录转为绝对 Path 并校验目录有效性

    settings 场景的 VATSettings 配置对象
    返回 (绝对路径 Path | None, 错误消息模板 | None)
    """
    raw = (settings.vat_output_directory or "").strip()
    if not raw:
        return None, "Export directory is not set"
    # 未保存的 .blend 中 "//" 会被 bpy.path.abspath 解析为空串, Path("") 会误指向进程工作目录
    if raw.startswith("//") and not bpy.data.filepath:
        return None, "Save the .blend file first to use a relative output path"
    resolved = bpy.path.abspath(raw).strip()
    if not resolved:
        return None, "Export directory is not set"
    out_dir = Path(resolved)
    if not out_dir.is_dir():
        return None, "Export directory does not exist"
    return out_dir, None


def validate_output_directory(context):
    """校验输出目录是否已配置且真实存在

    context 当前 Blender 上下文
    返回 (英文消息模板, 格式化参数字典), 合法时返回 None
    """
    scene = getattr(context, "scene", None)
    if scene is None or not hasattr(scene, "vat_settings"):
        return ("Export directory is not set", {})
    _out_dir, error = resolve_output_dir(scene.vat_settings)
    return (error, {}) if error is not None else None


def validate_scan_state(context):
    """校验当前能否扫描自定义浮点顶点属性

    context 当前 Blender 上下文
    返回 (英文消息模板, 格式化参数字典), 合法时返回 None
    """
    obj = get_active_object(context)
    if obj is None or obj.type != "MESH" or len(obj.data.vertices) == 0:
        return ("Select a valid mesh object to scan attributes", {})
    return None


def is_ue_vat3(settings):
    """判断当前是否启用 UE4/UE5 VAT 3.0 SBD 编码协议"""
    return getattr(settings, "vat_protocol", "openvat") == "ue_vat3_sbd"


def effective_encode_type(settings):
    """返回当前协议下生效的编码类型 (UE VAT 3.0 固定走标准位置/法线编码)"""
    return "DEFAULT" if is_ue_vat3(settings) else settings.encode_type


def effective_normal_mode(settings):
    """返回当前协议下生效的法线编码模式"""
    if is_ue_vat3(settings):
        return settings.ue_normal_mode
    return "NONE" if settings.encode_type == "CUSTOM" else settings.vat_normal_encoding


def effective_rip_edges(settings):
    """无输出法线时不拆边, 避免隐藏选项改变自定义属性的顶点索引"""
    return effective_normal_mode(settings) != "NONE" and settings.rip_edges


def supports_no_remap(settings):
    """只允许标准 OpenVAT 位移贴图输出 EXR32 原值"""
    return (
        settings.vat_protocol == "openvat"
        and settings.encode_type == "DEFAULT"
        and settings.image_format == "EXR32"
    )


def effective_custom_attrs(settings):
    """非自定义模式不读取上次扫描留下的动态枚举值"""
    if effective_encode_type(settings) != "CUSTOM":
        return ("NONE", "NONE", "NONE")
    return settings.custom_attr_1, settings.custom_attr_2, settings.custom_attr_3


def effective_layout_args(settings):
    """返回当前协议下生效的 (use_single_row, target_width) 排布参数对"""
    if is_ue_vat3(settings):
        mode = getattr(settings, "ue_layout_mode", "CUSTOM_WIDTH")
        if mode == "SINGLE_ROW":
            return True, None
        if mode == "AUTO":
            return False, "AUTO"
        if mode == "CUSTOM_WIDTH":
            return False, int(getattr(settings, "ue_target_width", "1024"))
        return False, None
    return settings.use_single_row, None


def validate_frame_range(scene):
    """统一帧范围控件和烘焙按钮的错误提示"""
    if scene.frame_end < scene.frame_start:
        return ("End frame must not be before start frame", {})
    if is_ue_vat3(scene.vat_settings) and scene.frame_end == scene.frame_start:
        return ("UE VAT 3.0 requires at least 2 frames (End Frame > Start Frame)", {})
    return None


def validate_animation_clips(scene):
    """直接检查场景片段, 轮询时不复制配置或采集网格"""
    seen = set()
    for clip in scene.vat_anim_data:
        name = clip.name.strip()
        if not name:
            return ("Animation clip name cannot be empty", {})
        if name in seen:
            return ("Duplicate animation clip name: {name}", {"name": name})
        seen.add(name)
        if not scene.frame_start <= clip.start_frame <= clip.end_frame <= scene.frame_end:
            return ("Invalid frame range for animation clip: {name}", {"name": name})
        if not math.isfinite(clip.framerate) or clip.framerate <= 0:
            return ("Invalid framerate for animation clip: {name}", {"name": name})
    return None


def is_custom_attr_name(name):
    """过滤空名称、通道占位名和 OpenVAT 清单保留键"""
    if not name or not name.strip() or name.upper() == "NONE":
        return False
    return name not in {"animations", "channels", "os-remap", "_openvat"}


def validate_mesh_attributes(mesh, attr_names):
    """按名称查询最多三个通道, 避免把同名的面属性或向量误当作浮点顶点属性"""
    invalid = []
    for name in attr_names:
        if name == "NONE":
            continue
        attr = mesh.attributes.get(name)
        if attr is None or attr.domain != "POINT" or attr.data_type != "FLOAT":
            invalid.append(name)
    if invalid:
        return (
            "Missing or invalid float point attributes: {names}. Rescan.",
            {"names": ", ".join(invalid)},
        )
    return None


def _validate_custom_settings(context, settings):
    """检查属性通道合法性, 修改器生成的属性留到执行时在求值网格上核对"""
    if settings.proxy_method == "SELECTED_OBJECT":
        return ("Custom attributes do not support a selected proxy", {})
    attrs = effective_custom_attrs(settings)
    selected = [name for name in attrs if name != "NONE"]
    if not selected:
        return ("Select at least one custom attribute to encode", {})
    if any(not is_custom_attr_name(name) for name in selected):
        return ("Invalid or reserved custom attribute name. Rescan.", {})
    if len(set(selected)) != len(selected):
        return ("Choose a different attribute for each RGB channel", {})
    obj = get_active_object(context)
    if any(mod.show_viewport for mod in obj.modifiers):
        return None
    return validate_mesh_attributes(obj.data, attrs)


def _validate_encoding(context, settings):
    """只检查当前协议生效的控件, 切换协议时忽略其他模式遗留的值"""
    if is_ue_vat3(settings):
        if settings.image_format == "PNG8" and settings.ue_normal_mode == "COMPRESSED_ALPHA":
            return ("PNG8 cannot store 10-bit normals. Use PNG16, EXR or Quaternion.", {})
        if settings.export_mesh and settings.mesh_format != "FBX":
            return ("UE VAT 3.0 mesh export requires FBX", {})
    if effective_encode_type(settings) == "CUSTOM":
        return _validate_custom_settings(context, settings)
    if settings.proxy_method == "SELECTED_OBJECT":
        return _validate_custom_proxy_poll(context, settings)
    return None


def _validate_target(context, settings):
    """校验编码目标物体或目标集合是否有效"""
    # 自定义属性编码只走单物体路径, 避免集合模式下静默退回活动物体或空指针崩溃
    if effective_encode_type(settings) == "CUSTOM" and settings.encode_target != "ACTIVE_OBJECT":
        return ("Custom attributes mode requires Active Object target", {})

    if settings.encode_target == "ACTIVE_OBJECT":
        obj = get_active_object(context)
        if obj is None or obj.type != "MESH" or len(obj.data.polygons) == 0:
            return ("No valid mesh object selected", {})
        if any(coll.name == PREVIEW_COLLECTION for coll in obj.users_collection):
            return ("Target in OpenVATPreview collection is not allowed", {})
        return None

    coll = settings.vat_collection
    if coll is None:
        return ("No valid collection selected", {})
    if coll.name == PREVIEW_COLLECTION:
        return ("Collection 'OpenVATPreview' cannot be targeted", {})
    has_mesh = any(o.type == "MESH" and len(o.data.vertices) > 0 for o in coll.all_objects)
    if not has_mesh:
        return ("Selected collection contains no valid mesh objects", {})
    return None


def _validate_custom_proxy_poll(context, settings):
    """在 poll 阶段做 O(1) 轻量校验, 求值后顶点数校验延后至管线执行期以兼容修改器"""
    if settings.encode_target != "ACTIVE_OBJECT":
        return ("Custom proxy requires Active Object target mode", {})
    selected = list(getattr(context, "selected_objects", ()))
    active = get_active_object(context)
    if len(selected) != 2 or active not in selected:
        return ("Select exactly 2 mesh objects (active target and custom proxy)", {})
    proxy = next((item for item in selected if item != active), None)
    if proxy is None or proxy.type != "MESH" or len(proxy.data.vertices) == 0:
        return ("Custom proxy must be a valid mesh object", {})
    return None


def validate_encode_state(context):
    """汇总 VAT 烘焙的全部前置校验, 供按钮 poll、面板提示与算子 execute 共享

    context 当前 Blender 上下文
    返回 (英文消息模板, 格式化参数字典), 全部满足时返回 None
    """
    scene = getattr(context, "scene", None)
    if scene is None or not hasattr(scene, "vat_settings"):
        return ("No valid mesh object selected", {})
    settings = scene.vat_settings

    # 几何节点封装与对象选择切换需要处于物体模式
    if getattr(context, "mode", "OBJECT") != "OBJECT":
        return ("Switch to Object Mode before encoding", {})

    return (
        _validate_target(context, settings)
        or validate_frame_range(scene)
        or _validate_encoding(context, settings)
        or validate_animation_clips(scene)
        or validate_output_directory(context)
    )


def plan_settings_layout(settings, num_vertices, num_frames, protocol=None):
    """按当前界面配置调用目标协议规划贴图与 UV 布局, 供预估面板与管线共用

    settings 场景的 VATSettings 配置对象
    num_vertices 待编码顶点数
    num_frames 待编码总帧数
    protocol 可选编码协议 ID, 为 None 时自动读取 settings.vat_protocol
    返回 UVLayout 实例, 找不到可用排布时返回 None
    """
    active_protocol = protocol or getattr(settings, "vat_protocol", "openvat")
    profile = get_profile(active_protocol)
    use_single_row, target_width = effective_layout_args(settings)
    return profile.plan_layout(
        num_vertices,
        num_frames,
        encode_type=effective_encode_type(settings),
        normal_mode=effective_normal_mode(settings),
        use_single_row=use_single_row,
        target_width=target_width,
    )


def format_issue(issue, *, for_report=False):
    """按界面或报告上下文翻译校验问题

    issue (英文消息模板, 格式化参数字典) 二元组
    for_report 为 True 时走报告翻译开关, 否则走界面翻译开关
    返回 翻译并填充参数后的消息字符串
    """
    template, params = issue
    func = tr_report if for_report else tr
    return func(template, **params)
