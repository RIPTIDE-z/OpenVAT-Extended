# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: consolidated all operators into source/ui/operators.py)

"""插件全部算子 - 负责将 UI 状态组装为 BakeConfig 契约并调用独立管线执行"""

import os
import subprocess
import sys

import bpy

from .. import pipeline
from ..blender import helpers
from ..blender.capture import CaptureTarget
from ..core.contracts import AnimClip, BakeConfig, sanitize_output_name, validate_bake_config
from . import props, validation
from .translate import CONTEXT, tr, tr_report


def _open_folder(path):
    """按当前操作系统在文件管理器中打开指定文件夹

    path 目标文件夹 Path 对象
    """
    if sys.platform == "win32":
        os.startfile(str(path))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _scene_fps(scene):
    """场景与新增片段共用实际播放帧率, 避免把 30 / 1.001 截断成整数"""
    return scene.render.fps / scene.render.fps_base


def _build_bake_config(scene, output_dir, output_name):
    """从当前场景与 VATSettings 构建显式 BakeConfig 契约

    scene 当前 Blender 场景
    output_dir 已校验存在的导出根目录 Path
    output_name 不含 _vat 后缀的输出基础名称
    返回 BakeConfig 实例
    """
    settings = scene.vat_settings
    clips = tuple(
        AnimClip(
            name=anim.name,
            start_frame=anim.start_frame,
            end_frame=anim.end_frame,
            framerate=anim.framerate,
            looping=anim.looping,
        )
        for anim in scene.vat_anim_data
    )
    use_single_row, target_width = validation.effective_layout_args(settings)
    # Blender 的 FBX 导出器在无单位制时忽略 scale_length, 位移与静态网格须使用相同的场景倍率
    units = scene.unit_settings
    scene_scale = 1.0 if units.system == "NONE" else units.scale_length
    return BakeConfig(
        output_dir=output_dir,
        output_name=sanitize_output_name(output_name),
        frame_start=scene.frame_start,
        frame_end=scene.frame_end,
        fps=_scene_fps(scene),
        protocol=settings.vat_protocol,
        encode_type=validation.effective_encode_type(settings),
        normal_mode=validation.effective_normal_mode(settings),
        image_format=settings.image_format,
        no_remap=validation.supports_no_remap(settings) and settings.no_remap,
        use_single_row=use_single_row,
        mesh_format=settings.mesh_format,
        export_mesh=settings.export_mesh,
        clean_mesh=settings.clean_mesh,
        unit_scale=settings.ue_unit_scale * scene_scale,
        fbx_unit_scale=100.0 * scene_scale,
        embed_bounds_geo=settings.ue_embed_bounds_geo,
        target_width=target_width,
        interframe_interpolation=settings.ue_interframe_interpolation,
        custom_attrs=validation.effective_custom_attrs(settings),
        animations=clips,
        proxy_method=settings.proxy_method,
    )


class OBJECT_OT_OpenOutputDirectory(bpy.types.Operator):
    """在系统文件管理器中打开输出目录"""

    bl_idname = "object.open_output_directory"
    bl_label = "Open Output Directory"
    bl_description = "Open the output directory in the system file explorer"
    bl_translation_context = CONTEXT

    @classmethod
    def poll(cls, context):
        """输出目录未设置或不存在时置灰按钮并设置悬停说明"""
        issue = validation.validate_output_directory(context)
        if issue is not None:
            cls.poll_message_set(validation.format_issue(issue))
            return False
        return True

    def execute(self, context):
        """校验并打开输出目录, 失败时通过报告弹窗提示具体原因"""
        out_dir, error = validation.resolve_output_dir(context.scene.vat_settings)
        if error is not None:
            self.report({"ERROR"}, tr_report(error))
            return {"CANCELLED"}
        try:
            _open_folder(out_dir)
        except OSError as exc:
            self.report(
                {"ERROR"},
                tr_report("Failed to open directory: {detail}", detail=str(exc)),
            )
            return {"CANCELLED"}
        return {"FINISHED"}


class OBJECT_OT_CalculateVATResolution(bpy.types.Operator):
    """执行 VAT 顶点动画贴图烘焙、重映射 JSON 与代理模型导出"""

    bl_idname = "object.calculate_vat_resolution"
    bl_label = "Calculate VAT Resolution"
    bl_description = (
        "Export a UV-Based Vertex Animation Texture, sidecar data and compatible model "
        "to the defined Export location"
    )
    bl_translation_context = CONTEXT

    @classmethod
    def poll(cls, context):
        """任一前置烘焙条件不满足时置灰主按钮并提示首条阻塞原因"""
        issue = validation.validate_encode_state(context)
        if issue is not None:
            cls.poll_message_set(validation.format_issue(issue))
            return False
        return True

    def _validate_custom_attributes_runtime(self, context, attr_names):
        """仅在执行时检查修改器求值后的属性域与类型, 避免轮询时复制网格"""
        custom_obj = validation.get_active_object(context)
        depsgraph = context.evaluated_depsgraph_get()
        eval_obj = custom_obj.evaluated_get(depsgraph)
        eval_mesh, needs_clear = helpers.get_evaluated_mesh(eval_obj)
        try:
            return validation.validate_mesh_attributes(eval_mesh, attr_names)
        finally:
            if needs_clear:
                eval_obj.to_mesh_clear()

    def execute(self, context):
        """校验状态、构建 BakeConfig 契约并交由 pipeline.run_bake 执行"""
        issue = validation.validate_encode_state(context)
        if issue is not None:
            self.report({"ERROR"}, validation.format_issue(issue, for_report=True))
            return {"CANCELLED"}

        scene = context.scene
        settings = scene.vat_settings
        export_directory, error = validation.resolve_output_dir(settings)
        if error is not None:
            self.report({"ERROR"}, tr_report(error))
            return {"CANCELLED"}

        collection_mode = settings.encode_target == "COLLECTION_COMBINE"
        source_obj = None if collection_mode else validation.get_active_object(context)
        collection_name = settings.vat_collection.name if collection_mode else ""
        output_name = collection_name if collection_mode else source_obj.name

        custom_proxy_obj = None
        if settings.proxy_method == "SELECTED_OBJECT":
            custom_proxy_obj = next(
                (item for item in context.selected_objects if item != source_obj),
                None,
            )

        target = CaptureTarget(
            source_obj=source_obj,
            use_collection=collection_mode,
            collection_name=collection_name,
            # Collection Info 固定使用世界空间, 不读取单物体模式遗留的选择
            transform_space="RELATIVE" if collection_mode else settings.vat_transform,
            proxy_method=settings.proxy_method,
            custom_proxy_obj=custom_proxy_obj,
            rip_edges=validation.effective_rip_edges(settings),
            perform_cleanup=settings.vat_cleanup_enabled,
        )
        try:
            # 轮询只给出轻量提示, 真正采集前按无头管线的同一份契约校验完整配置
            config = _build_bake_config(scene, export_directory, output_name)
            validate_bake_config(config)
            if config.encode_type == "CUSTOM":
                issue = self._validate_custom_attributes_runtime(context, config.custom_attrs)
                if issue is not None:
                    self.report({"ERROR"}, validation.format_issue(issue, for_report=True))
                    return {"CANCELLED"}
            output_dir = pipeline.run_bake(context, config, target)
        except pipeline.PipelineValidationError as exc:
            self.report({"ERROR"}, validation.format_issue(exc.issue, for_report=True))
            return {"CANCELLED"}
        except Exception as exc:
            self.report(
                {"ERROR"},
                tr_report("VAT encoding failed: {detail}", detail=str(exc)),
            )
            return {"CANCELLED"}

        self.report(
            {"INFO"},
            tr_report("VAT encoding completed: {path}", path=str(output_dir)),
        )
        return {"FINISHED"}


class OBJECT_OT_ScanFloatPointAttributes(bpy.types.Operator):
    """扫描当前活动网格上的浮点顶点属性供自定义编码选择"""

    bl_idname = "object.scan_attributes"
    bl_label = "Scan Float Attributes"
    bl_description = "Scan the active object for float point attributes"
    bl_translation_context = CONTEXT

    @classmethod
    def poll(cls, context):
        """无有效活动网格时置灰扫描按钮并显示原因"""
        issue = validation.validate_scan_state(context)
        if issue is not None:
            cls.poll_message_set(validation.format_issue(issue))
            return False
        return True

    def execute(self, context):
        """扫描求值网格上的浮点顶点属性, 更新下拉缓存并自动填充前三个通道"""
        issue = validation.validate_scan_state(context)
        if issue is not None:
            self.report({"ERROR"}, validation.format_issue(issue, for_report=True))
            return {"CANCELLED"}

        # 排除占位名和清单保留字段, 避免自动填入无法编码的属性
        items = [
            item
            for item in helpers.get_evaluated_point_float_attributes(context)
            if validation.is_custom_attr_name(item[0])
        ]
        settings = context.scene.vat_settings
        settings.custom_attr_1 = "NONE"
        settings.custom_attr_2 = "NONE"
        settings.custom_attr_3 = "NONE"

        props.set_custom_attr_items(items)

        for channel, item in enumerate(items[:3], start=1):
            setattr(settings, f"custom_attr_{channel}", item[0])
        if not items:
            self.report({"WARNING"}, tr_report("No float point attributes found on active mesh"))
        else:
            self.report(
                {"INFO"},
                tr_report("Found {count} float point attribute(s)", count=len(items)),
            )
        return {"FINISHED"}


class VAT_OT_AddAnimEntry(bpy.types.Operator):
    """新增一条动画片段元数据记录"""

    bl_idname = "vat.add_anim_entry"
    bl_label = "Add Animation"
    bl_description = "Add a new animation clip metadata entry"
    bl_translation_context = CONTEXT

    def execute(self, context):
        """按当前场景起止帧与帧率初始化新动画条目并设为列表选中项"""
        scene = context.scene
        # 删除中间条目后列表长度不再对应最大编号, 不要自动生成重名片段
        names = {clip.name.strip() for clip in scene.vat_anim_data}
        index = len(names) + 1
        while f"Anim{index}" in names:
            index += 1
        entry = scene.vat_anim_data.add()
        entry.name = f"Anim{index}"
        entry.start_frame = scene.frame_start
        entry.end_frame = max(scene.frame_start, scene.frame_end)
        entry.framerate = _scene_fps(scene)
        entry.looping = True
        scene.vat_anim_index = len(scene.vat_anim_data) - 1
        return {"FINISHED"}


class VAT_OT_RemoveAnimEntry(bpy.types.Operator):
    """移除当前选中的动画片段元数据记录"""

    bl_idname = "vat.remove_anim_entry"
    bl_label = "Remove Animation"
    bl_description = "Remove the selected animation clip metadata entry"
    bl_translation_context = CONTEXT

    @classmethod
    def poll(cls, context):
        """列表为空或索引越界时置灰移除按钮并给出悬停提示"""
        scene = getattr(context, "scene", None)
        data = getattr(scene, "vat_anim_data", None)
        idx = getattr(scene, "vat_anim_index", -1)
        if not data or not (0 <= idx < len(data)):
            cls.poll_message_set(tr("No animation entry to remove"))
            return False
        return True

    def execute(self, context):
        """删除当前选中动画条目并修正列表活动索引"""
        idx = context.scene.vat_anim_index
        data = context.scene.vat_anim_data
        if not data or not (0 <= idx < len(data)):
            self.report({"WARNING"}, tr_report("No animation entry to remove"))
            return {"CANCELLED"}
        data.remove(idx)
        context.scene.vat_anim_index = min(idx, len(data) - 1)
        return {"FINISHED"}


# 供扩展入口统一注册的全部算子类
classes = [
    OBJECT_OT_CalculateVATResolution,
    OBJECT_OT_OpenOutputDirectory,
    OBJECT_OT_ScanFloatPointAttributes,
    VAT_OT_AddAnimEntry,
    VAT_OT_RemoveAnimEntry,
]
