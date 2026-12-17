# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted UI-independent bake pipeline)

"""VAT 端到端线性编排管线 - 串联 Capture -> Profile.encode -> Write -> Preview/Export (不依赖 ui/)"""

import json
from dataclasses import replace

import bpy

from .blender import capture, helpers, image_io, mesh_io
from .core.contracts import sanitize_output_name
from .core.profiles import get_profile


class PipelineValidationError(Exception):
    """携带英文消息模板与格式化参数的运行期校验异常, 供算子层统一翻译弹窗"""

    def __init__(self, template, **params):
        """初始化校验异常

        template 语言目录中的英文消息模板
        params 模板占位符参数
        """
        super().__init__(template)
        self.issue = (template, params)


def _remove_object_and_owned_data(obj):
    """精准移除单个插件临时物体及其独占的临时 Mesh 和临时 GeometryNodeTree

    obj 待清理的插件临时物体
    """
    if obj is None or obj.name not in bpy.data.objects:
        return
    mesh_data = obj.data if isinstance(obj.data, bpy.types.Mesh) else None
    node_groups = [
        mod.node_group
        for mod in obj.modifiers
        if mod.type == "NODES"
        and mod.node_group is not None
        and mod.node_group.name.endswith("_ovbake_group")
    ]
    bpy.data.objects.remove(obj)
    if mesh_data is not None and mesh_data.users == 0:
        bpy.data.meshes.remove(mesh_data)
    for ng in node_groups:
        if ng.users == 0:
            bpy.data.node_groups.remove(ng)


def cleanup_temp_data(bake_obj, proxy_obj, *, custom_proxy):
    """精准清理本次烘焙产生的临时对象与数据块, 绝不调用全局 orphans_purge 以免误删用户孤立资产

    bake_obj 本次创建的 _ovbake 临时封装物体
    proxy_obj 临时生成的基准代理物体或用户自定义代理物体
    custom_proxy 为 True 时 proxy_obj 属于用户场景物体, 禁止删除
    """
    _remove_object_and_owned_data(bake_obj)
    if not custom_proxy:
        _remove_object_and_owned_data(proxy_obj)


def _safe_target_dir(output_dir, safe_name):
    """构造输出子目录并校验其严格位于 output_dir 内部, 防止路径穿越

    output_dir 已校验存在的导出根目录 Path
    safe_name 已清洗的导出基础名
    返回 位于 output_dir 下的安全子目录 Path
    """
    base_resolved = output_dir.resolve()
    target_dir = (base_resolved / f"{safe_name}_vat").resolve()
    if base_resolved not in target_dir.parents:
        raise ValueError(f"Unsafe export path outside output directory: {target_dir}")
    return target_dir


def _validate_custom_proxy_positions(context, custom_proxy_obj, num_verts):
    """读取并校验自定义代理网格求值后的顶点数与目标一致"""
    if custom_proxy_obj is None:
        return None
    pos = capture.read_proxy_positions(context, custom_proxy_obj)
    if pos.shape[0] != num_verts:
        raise PipelineValidationError(
            "Custom proxy vertex count ({proxy_verts}) must match target ({target_verts})",
            proxy_verts=pos.shape[0],
            target_verts=num_verts,
        )
    return pos


def run_bake(context, config, target):
    """执行一次完整的 VAT 烘焙流程并返回导出子目录 Path, 失败或结束后恢复原帧并精准清理临时数据

    context 当前 Blender 上下文
    config BakeConfig 显式烘焙配置
    target CaptureTarget Blender 侧目标物体/集合与代理配置
    返回 本次烘焙产物所在的输出子目录 Path
    """
    original_scene = context.scene
    original_frame = original_scene.frame_current
    custom_proxy = target.custom_proxy_obj is not None
    profile = get_profile(config.protocol)

    # 统一清洗输出名并校验目录边界, 即使非 UI 脚本直接调用也能防路径穿越与非法文件名
    safe_name = sanitize_output_name(config.output_name)
    if safe_name != config.output_name:
        config = replace(config, output_name=safe_name)

    # START_FRAME 模式下先通过 frame_set 触发完整依赖图求值, 确保封装与基准代理读取第 1 帧姿态
    if target.proxy_method == "START_FRAME":
        original_scene.frame_set(config.frame_start)

    bake_obj = None
    proxy_obj = None
    succeeded = False
    try:
        # 1. 建立 _ovbake 几何节点封装 (若开启 rip_edges 则在节点树末端动态拆边, 保证全帧拓扑一致)
        split_edges = config.normal_mode != "NONE" and target.rip_edges
        bake_obj = capture.create_geo_nodes_bake(
            context,
            source_obj=target.source_obj,
            use_collection=target.use_collection,
            collection_name=target.collection_name,
            transform_space=target.transform_space,
            split_hard_edges=split_edges,
        )

        # 2. 对自定义代理使用求值后顶点数做一致校验, 兼容带修改器的代理网格
        num_verts = len(bake_obj.data.vertices)
        preloaded_proxy_pos = _validate_custom_proxy_positions(
            context, target.custom_proxy_obj, num_verts
        )

        uv_layout = profile.plan_layout(
            num_verts,
            config.num_frames,
            encode_type=config.encode_type,
            normal_mode=config.normal_mode,
            use_single_row=config.use_single_row,
            target_width=config.target_width,
        )
        if uv_layout is None:
            raise PipelineValidationError(
                "Resolution exceeds 8192x8192 multi-row limit; "
                "enable Single Row or reduce frames/vertices"
            )

        # 3. 准备基准代理、安全输出子目录与预览解码节点组
        bake_obj.select_set(True)
        proxy_obj = capture.prepare_proxy_object(
            context,
            bake_obj,
            proxy_method=target.proxy_method,
            custom_proxy_obj=target.custom_proxy_obj,
        )
        existing_preview = bpy.data.objects.get(f"{config.output_name}_vat")
        if existing_preview is not None:
            _remove_object_and_owned_data(existing_preview)

        target_dir = _safe_target_dir(config.output_dir, config.output_name)
        target_dir.mkdir(parents=True, exist_ok=True)

        # 4. 单遍采集 -> 协议编码 -> 通用写盘 (元数据 JSON + 贴图) -> 预览与模型导出
        try:
            captured = capture.capture_animation(
                context,
                bake_obj,
                proxy_obj,
                config,
                pos_proxy=preloaded_proxy_pos,
            )
        except capture.TopologyChangedError as exc:
            raise PipelineValidationError(
                "Mesh vertex count changed on frame {frame} ({actual} != {expected}); "
                "VAT requires constant topology",
                frame=exc.frame,
                actual=exc.actual,
                expected=exc.expected,
            ) from exc

        encoded = profile.encode(config, captured, uv_layout)
        if encoded.enable_blender_preview:
            helpers.ensure_node_group("ov_vat-decoder-vs")

        meta_path = target_dir / encoded.metadata_filename
        meta_path.write_text(json.dumps(encoded.metadata, indent=4), encoding="utf-8")

        preview_image = image_io.save_textures(encoded.textures, target_dir)

        mesh_io.finalize_preview_and_export(
            original_scene,
            proxy_obj,
            encoded,
            preview_image,
            config,
            target_dir,
        )
        succeeded = True
        return target_dir
    finally:
        if context.window is not None and context.window.scene != original_scene:
            context.window.scene = original_scene
        original_scene.frame_set(original_frame)
        if bake_obj is not None and (not succeeded or target.perform_cleanup):
            cleanup_temp_data(
                bake_obj,
                proxy_obj,
                custom_proxy=custom_proxy,
            )
