# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: decoupled panels from operators via validation)

"""3D 视图侧栏面板与动画片段列表绘制 (只依赖 validation 与 translate, 不反向依赖 operators)"""

import bpy

from ..blender import helpers
from . import validation
from .translate import CONTEXT, SIDEBAR_CATEGORY, tr


class OBJECT_PT_VAT_OPTIONS(bpy.types.Panel):
    """编码目标、帧范围、顶点数据与网格预处理选项面板"""

    bl_idname = "OBJECT_PT_vat_options"
    bl_label = "OpenVAT Encoding"
    bl_description = "Configure target geometry, deformation basis, and vertex data for VAT baking"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = SIDEBAR_CATEGORY
    bl_translation_context = CONTEXT

    def draw(self, context):
        """绘制目标选择、帧范围、顶点编码模式与网格设置"""
        layout = self.layout
        settings = context.scene.vat_settings
        scene = context.scene
        ue_mode = validation.is_ue_vat3(settings)

        grid = layout.grid_flow(
            row_major=True, columns=2, even_columns=True, even_rows=True, align=True
        )
        grid.label(text="Protocol", text_ctxt=CONTEXT, icon="EXPORT")
        grid.prop(settings, "vat_protocol", text="")

        grid = layout.grid_flow(
            row_major=True, columns=2, even_columns=True, even_rows=True, align=True
        )
        grid.label(text="Target", text_ctxt=CONTEXT, icon="CON_OBJECTSOLVER")
        grid.prop(settings, "encode_target", text="")

        if settings.encode_target != "ACTIVE_OBJECT":
            grid = layout.grid_flow(
                row_major=True, columns=2, even_columns=True, even_rows=True, align=True
            )
            grid.label(text="Target Collection", text_ctxt=CONTEXT)
            grid.prop(settings, "vat_collection", text="")

        layout.separator()

        grid = layout.grid_flow(
            row_major=True, columns=2, even_columns=True, even_rows=True, align=True
        )
        grid.label(text="Frame Range", text_ctxt=CONTEXT, icon="ANIM")
        grid.prop(scene, "frame_start", text="Start", text_ctxt=CONTEXT)
        grid.separator()
        grid.prop(scene, "frame_end", text="End", text_ctxt=CONTEXT)
        issue = validation.validate_frame_range(scene)
        if issue is not None:
            layout.label(text=validation.format_issue(issue), translate=False, icon="ERROR")

        layout.separator()
        if not ue_mode:
            row = layout.row()
            row.label(text="Vertex Data", text_ctxt=CONTEXT, icon="RNA")
            row.prop(settings, "encode_type", text="")

        if ue_mode or settings.encode_type == "DEFAULT":
            row = layout.row()
            row.label(text="Vertex Position", text_ctxt=CONTEXT, icon="EMPTY_ARROWS")
            grid = layout.grid_flow(
                row_major=True, columns=2, even_columns=True, even_rows=True, align=True
            )
            grid.label(text="Deformation Basis", text_ctxt=CONTEXT)
            grid.prop(settings, "proxy_method", text="")

            row = layout.row(align=True)
            row.label(text="Transform", text_ctxt=CONTEXT)
            if settings.encode_target == "COLLECTION_COMBINE":
                row.label(text="World", text_ctxt=CONTEXT)
            else:
                row.prop(settings, "vat_transform", expand=True)

            layout.separator()
            row = layout.row()
            row.label(text="Vertex Normals", text_ctxt=CONTEXT, icon="NORMALS_VERTEX")
            row = layout.row()
            if ue_mode:
                row.prop(settings, "ue_normal_mode", text="")
                box = layout.box()
                box.label(text="UE VAT 3.0 Settings", text_ctxt=CONTEXT, icon="PREFERENCES")
                box.prop(settings, "ue_unit_scale")
                box.prop(settings, "ue_embed_bounds_geo")
                box.prop(settings, "ue_interframe_interpolation")
            else:
                row.prop(settings, "vat_normal_encoding", text="")
        else:
            box = layout.box()
            # 允许从标准模式切换后直接修正不兼容的代理选择
            if settings.proxy_method == "SELECTED_OBJECT":
                box.prop(settings, "proxy_method")
            box.label(
                text="No displacement preview for custom attributes", text_ctxt=CONTEXT, icon="INFO"
            )
            box.operator(
                "object.scan_attributes",
                text="Scan For Attributes",
                text_ctxt=CONTEXT,
                icon="VIEWZOOM",
            )
            box.prop(settings, "custom_attr_1", text="R Channel", text_ctxt=CONTEXT)
            box.prop(settings, "custom_attr_2", text="G Channel", text_ctxt=CONTEXT)
            box.prop(settings, "custom_attr_3", text="B Channel", text_ctxt=CONTEXT)

        layout.separator()
        row = layout.row()
        row.label(text="Mesh Settings", text_ctxt=CONTEXT, icon="SETTINGS")
        row = layout.row()
        row.prop(settings, "clean_mesh", text="Strip Vertex Data", text_ctxt=CONTEXT)
        if validation.effective_normal_mode(settings) != "NONE":
            layout.prop(settings, "rip_edges")


class VAT_UL_AnimList(bpy.types.UIList):
    """动画片段列表项绘制"""

    def draw_item(
        self, _context, layout, _data, item, _icon, _active_data, _active_propname, _index
    ):
        """逐行显示动画片段名称, 关闭翻译以免用户自定义名称被错误匹配词条"""
        layout.label(text=item.name, translate=False)


class VAT_PT_AnimDataPanel(bpy.types.Panel):
    """命名动画片段元数据面板"""

    bl_label = "Animation Data"
    bl_idname = "VAT_PT_anim_data_panel"
    bl_description = "Define named animation clip ranges written into the exported JSON metadata"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = SIDEBAR_CATEGORY
    bl_translation_context = CONTEXT

    def draw(self, context):
        """绘制动画列表、增删按钮及当前选中片段的详细编辑项"""
        layout = self.layout
        scene = context.scene

        row = layout.row()
        row.template_list(
            "VAT_UL_AnimList", "", scene, "vat_anim_data", scene, "vat_anim_index", rows=3
        )

        col = row.column(align=True)
        col.operator("vat.add_anim_entry", icon="ADD", text="")
        col.operator("vat.remove_anim_entry", icon="REMOVE", text="")

        issue = validation.validate_animation_clips(scene)
        if issue is not None:
            layout.label(text=validation.format_issue(issue), translate=False, icon="ERROR")

        if scene.vat_anim_data and 0 <= scene.vat_anim_index < len(scene.vat_anim_data):
            entry = scene.vat_anim_data[scene.vat_anim_index]
            layout.separator()
            layout.prop(entry, "name")
            layout.prop(entry, "start_frame")
            layout.prop(entry, "end_frame")
            layout.prop(entry, "framerate")
            layout.prop(entry, "looping")


def _evaluated_counts(obj, depsgraph):
    """从同一次求值读取顶点与面角数, 只释放回退路径创建的临时网格"""
    eval_obj = obj.evaluated_get(depsgraph)
    mesh, needs_clear = helpers.get_evaluated_mesh(eval_obj)
    try:
        return len(mesh.vertices), len(mesh.loops)
    finally:
        if needs_clear:
            eval_obj.to_mesh_clear()


def _collect_encoding_stats(context, settings):
    """统计当前有效目标的顶点数与按需预估硬边拆点上限

    context 当前 Blender 上下文
    settings 场景的 VATSettings 配置对象
    返回 (目标名称, 当前顶点数, 最大拆边顶点数), 无有效网格目标时返回 None
    """
    need_ripped = validation.effective_rip_edges(settings)
    if settings.encode_target == "ACTIVE_OBJECT":
        target = validation.get_active_object(context)
        if target is None or target.type != "MESH":
            return None
        objects = (target,)
    else:
        target = settings.vat_collection
        if target is None:
            return None
        objects = target.all_objects

    # 只有展开预估面板且存在启用的修改器时才获取依赖图, 集合内物体共用一次求值
    depsgraph = None
    num_vertices = 0
    max_verts = 0
    for obj in objects:
        if obj.type != "MESH":
            continue
        if any(mod.show_viewport for mod in obj.modifiers):
            if depsgraph is None:
                depsgraph = context.evaluated_depsgraph_get()
            vertices, loops = _evaluated_counts(obj, depsgraph)
        else:
            vertices, loops = len(obj.data.vertices), len(obj.data.loops)
        if settings.encode_target == "ACTIVE_OBJECT" and not loops:
            return None
        num_vertices += vertices
        max_verts += max(vertices, loops) if need_ripped else vertices
    if num_vertices == 0:
        return None
    return target.name, num_vertices, max_verts


def _draw_encoding_details(layout, context, settings):
    """绘制编码分辨率与顶点预估详情, 与编码协议共用布局规划函数"""
    scene = context.scene
    if validation.validate_frame_range(scene) is not None:
        return
    stats = _collect_encoding_stats(context, settings)
    if stats is None:
        return

    target_name, num_vertices, max_verts = stats
    num_frames = scene.frame_end - scene.frame_start + 1

    # 未拆边或顶点数相同时只规划一次, 尤其避免重复搜索 AUTO 候选
    use_range = max_verts > num_vertices
    uv_min = validation.plan_settings_layout(settings, num_vertices, num_frames)

    info_box = layout.box()
    target_icon = (
        "MESH_DATA" if settings.encode_target == "ACTIVE_OBJECT" else "OUTLINER_COLLECTION"
    )
    info_box.label(
        text=tr("Encode Target: {name}", name=target_name),
        translate=False,
        icon=target_icon,
    )
    info_box.label(
        text=tr("Total Frames: {count}", count=num_frames),
        translate=False,
        icon="ANIM",
    )

    if use_range:
        info_box.label(
            text="Estimated Min-Max (Edge-split Potential)",
            text_ctxt=CONTEXT,
            icon="INFO",
        )
        info_box.label(
            text=tr(
                "Vertices: {min_verts} - {max_verts}",
                min_verts=num_vertices,
                max_verts=max_verts,
            ),
            translate=False,
            icon="VERTEXSEL",
        )
    else:
        info_box.label(
            text=tr("Vertices: {count}", count=num_vertices),
            translate=False,
            icon="VERTEXSEL",
        )

    if uv_min is None:
        info_box.label(
            text="No valid VAT layout: check the 8192 pixel and 1980 UE row limits",
            text_ctxt=CONTEXT,
            icon="ERROR",
        )
    else:
        res_text = tr("Resolution: {width} x {height}", width=uv_min.width, height=uv_min.height)
        if use_range:
            uv_max = validation.plan_settings_layout(settings, max_verts, num_frames)
            if uv_max is None:
                # 拆边上限超标不等于实际烘焙一定超标, 仍显示拆边前的有效分辨率
                info_box.label(
                    text="Edge splitting may exceed layout limits", text_ctxt=CONTEXT, icon="INFO"
                )
            else:
                res_text = tr(
                    "Resolution: {width} x {height} - {max_width} x {max_height}",
                    width=uv_min.width,
                    height=uv_min.height,
                    max_width=uv_max.width,
                    max_height=uv_max.height,
                )
        info_box.label(
            text=res_text,
            translate=False,
            icon="FILE_IMAGE" if use_range else "IMAGE_DATA",
        )
    use_single_row, target_width = validation.effective_layout_args(settings)
    if use_single_row:
        info_box.label(
            text="Single Row Mode Enabled",
            text_ctxt=CONTEXT,
            icon="SEQ_LUMA_WAVEFORM",
        )
    elif target_width == "AUTO":
        info_box.label(text="Auto (Fewest Pixels)", text_ctxt=CONTEXT, icon="SEQ_LUMA_WAVEFORM")
    elif target_width is not None:
        info_box.label(
            text=tr("CustomSize Fixed Width ({width} px)", width=target_width),
            translate=False,
            icon="SEQ_LUMA_WAVEFORM",
        )


class OBJECT_PT_VAT_OUTPUT(bpy.types.Panel):
    """输出目录、格式选项、预估详情与执行烘焙面板"""

    bl_idname = "OBJECT_PT_vat_output"
    bl_label = "OpenVAT Output"
    bl_description = "Configure export directory, formats, and execute VAT baking"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = SIDEBAR_CATEGORY
    bl_translation_context = CONTEXT

    def draw(self, context):
        """绘制输出目录、阻塞原因提示、烘焙按钮、格式参数与编码详情"""
        layout = self.layout
        settings = context.scene.vat_settings

        row = layout.row(align=True)
        row.prop(settings, "vat_output_directory", text="")
        row.operator("object.open_output_directory", text="", icon="FILE_FOLDER")

        issue = validation.validate_encode_state(context)
        if issue is not None:
            layout.label(
                text=validation.format_issue(issue),
                translate=False,
                icon="ERROR",
            )

        row = layout.row()
        row.scale_y = 1.6
        row.operator(
            "object.calculate_vat_resolution",
            text="Encode Vertex Animation Texture",
            text_ctxt=CONTEXT,
            icon="MOD_DATA_TRANSFER",
        )

        grid = layout.grid_flow(
            row_major=True, columns=2, even_columns=True, even_rows=True, align=True
        )
        grid.prop(settings, "export_mesh", text="Export Model", text_ctxt=CONTEXT)
        grid.label(text="")

        if settings.export_mesh:
            grid.label(text="Model Format", text_ctxt=CONTEXT)
            grid.prop(settings, "mesh_format", text="")

        grid.label(text="Image Format", text_ctxt=CONTEXT)
        grid.prop(settings, "image_format", text="")

        if validation.is_ue_vat3(settings):
            grid.label(text="UE Texture Layout", text_ctxt=CONTEXT)
            grid.prop(settings, "ue_layout_mode", text="")
            if settings.ue_layout_mode == "CUSTOM_WIDTH":
                grid.label(text="Max Texture Width", text_ctxt=CONTEXT)
                grid.prop(settings, "ue_target_width", text="")
        else:
            row = layout.row()
            row.prop(settings, "use_single_row")
            if validation.supports_no_remap(settings):
                row = layout.row()
                row.prop(
                    settings,
                    "no_remap",
                    text="Use Absolute Values",
                    text_ctxt=CONTEXT,
                )

        box = layout.box()
        box.prop(settings, "show_encoding_info", icon="INFO", emboss=False)
        if settings.show_encoding_info:
            _draw_encoding_details(layout, context, settings)


# 供扩展入口统一注册的面板与列表类
classes = [
    OBJECT_PT_VAT_OPTIONS,
    OBJECT_PT_VAT_OUTPUT,
    VAT_UL_AnimList,
    VAT_PT_AnimDataPanel,
]
