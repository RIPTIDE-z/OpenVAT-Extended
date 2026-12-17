# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: restructured as openvat_extended)

"""侧栏面板与动画片段列表交互"""

import bpy

from . import operators, utils
from .translate import CONTEXT, SIDEBAR_CATEGORY, tr, tr_report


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
        """绘制目标选择、帧范围、顶点编码模式与网格设置

        context 当前 Blender UI 上下文
        """
        layout = self.layout
        settings = context.scene.vat_settings
        scene = context.scene

        # 目标类型选择, 非活动物体模式时展开集合选择器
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

        # 场景渲染帧范围配置, 结束帧早于起始帧时就地告警
        grid = layout.grid_flow(
            row_major=True, columns=2, even_columns=True, even_rows=True, align=True
        )
        grid.label(text="Frame Range", text_ctxt=CONTEXT, icon="ANIM")
        grid.prop(scene, "frame_start", text="Start", text_ctxt=CONTEXT)
        grid.separator()
        grid.prop(scene, "frame_end", text="End", text_ctxt=CONTEXT)
        if scene.frame_end < scene.frame_start:
            layout.label(
                text="End frame must not be before start frame",
                text_ctxt=CONTEXT,
                icon="ERROR",
            )

        layout.separator()
        row = layout.row()
        row.label(text="Vertex Data", text_ctxt=CONTEXT, icon="RNA")
        row.prop(settings, "encode_type", text="")

        # 按编码模式分支: 标准模式配置变形基准/空间/法线, 自定义模式扫描并选择 RGB 属性
        if settings.encode_type == "DEFAULT":
            row = layout.row()
            row.label(text="Vertex Position", text_ctxt=CONTEXT, icon="EMPTY_ARROWS")
            grid = layout.grid_flow(
                row_major=True, columns=2, even_columns=True, even_rows=True, align=True
            )
            grid.label(text="Deformation Basis", text_ctxt=CONTEXT)
            grid.prop(settings, "proxy_method", text="")

            row = layout.row(align=True)
            row.label(text="Transform", text_ctxt=CONTEXT)
            row.prop(settings, "vat_transform", expand=True)

            layout.separator()
            row = layout.row()
            row.label(text="Vertex Normals", text_ctxt=CONTEXT, icon="NORMALS_VERTEX")
            row = layout.row()
            row.prop(settings, "vat_normal_encoding", text="")
        else:
            box = layout.box()
            box.operator(
                "object.scan_attributes",
                text="Scan For Attributes",
                text_ctxt=CONTEXT,
                icon="VIEWZOOM",
            )
            box.prop(settings, "custom_attr_1", text="R Channel", text_ctxt=CONTEXT)
            box.prop(settings, "custom_attr_2", text="G Channel", text_ctxt=CONTEXT)
            box.prop(settings, "custom_attr_3", text="B Channel", text_ctxt=CONTEXT)

        # 导出代理网格的公共清理与拆边选项
        layout.separator()
        row = layout.row()
        row.label(text="Mesh Settings", text_ctxt=CONTEXT, icon="SETTINGS")
        row = layout.row()
        row.prop(settings, "clean_mesh", text="Strip Vertex Data", text_ctxt=CONTEXT)
        row = layout.row()
        row.prop(settings, "rip_edges")


class VAT_OT_AddAnimEntry(bpy.types.Operator):
    """新增一条动画片段元数据记录"""

    bl_idname = "vat.add_anim_entry"
    bl_label = "Add Animation"
    bl_description = "Add a new animation clip metadata entry"
    bl_translation_context = CONTEXT

    def execute(self, context):
        """按当前场景起止帧与帧率初始化新动画条目并设为列表选中项

        context 当前 Blender 上下文
        返回 算子执行状态集合
        """
        scene = context.scene
        entry = scene.vat_anim_data.add()
        entry.name = f"Anim{len(scene.vat_anim_data)}"
        entry.start_frame = scene.frame_start
        entry.end_frame = max(scene.frame_start, scene.frame_end)
        entry.framerate = max(1, int(scene.render.fps))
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
        """列表为空或索引越界时置灰移除按钮并给出悬停提示

        context 当前 Blender 上下文
        返回 可移除为 True, 否则为 False
        """
        scene = getattr(context, "scene", None)
        data = getattr(scene, "vat_anim_data", None)
        idx = getattr(scene, "vat_anim_index", -1)
        if not data or not (0 <= idx < len(data)):
            cls.poll_message_set(tr("No animation entry to remove"))
            return False
        return True

    def execute(self, context):
        """删除当前选中动画条目并修正列表活动索引

        context 当前 Blender 上下文
        返回 算子执行状态集合
        """
        idx = context.scene.vat_anim_index
        data = context.scene.vat_anim_data
        if not data or not (0 <= idx < len(data)):
            self.report({"WARNING"}, tr_report("No animation entry to remove"))
            return {"CANCELLED"}
        data.remove(idx)
        context.scene.vat_anim_index = min(idx, len(data) - 1)
        return {"FINISHED"}


class VAT_UL_AnimList(bpy.types.UIList):
    """动画片段列表项绘制"""

    def draw_item(
        self, _context, layout, _data, item, _icon, _active_data, _active_propname, _index
    ):
        """逐行显示动画片段名称, 关闭翻译以免用户自定义名称被错误匹配词条

        _context Blender 上下文
        layout 当前行 UI 布局
        _data 列表所属数据块
        item 当前行对应的 VATAnimEntry 实例
        _icon 图标标识
        _active_data 活动索引所属数据块
        _active_propname 活动索引属性名
        _index 当前行索引
        """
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
        """绘制动画列表、增删按钮及当前选中片段的详细编辑项

        context 当前 Blender UI 上下文
        """
        layout = self.layout
        scene = context.scene

        # 左侧列表展示全部片段, 右侧纵向排列新增与移除按钮
        row = layout.row()
        row.template_list(
            "VAT_UL_AnimList", "", scene, "vat_anim_data", scene, "vat_anim_index", rows=3
        )

        col = row.column(align=True)
        col.operator("vat.add_anim_entry", icon="ADD", text="")
        col.operator("vat.remove_anim_entry", icon="REMOVE", text="")

        # 选中有效条目时在下方展开其名称、帧范围、帧率与循环属性
        if scene.vat_anim_data and 0 <= scene.vat_anim_index < len(scene.vat_anim_data):
            entry = scene.vat_anim_data[scene.vat_anim_index]
            layout.separator()
            layout.prop(entry, "name")
            layout.prop(entry, "start_frame")
            layout.prop(entry, "end_frame")
            if entry.end_frame < entry.start_frame:
                layout.label(
                    text="Animation end frame must not be before start frame",
                    text_ctxt=CONTEXT,
                    icon="ERROR",
                )
            layout.prop(entry, "framerate")
            layout.prop(entry, "looping")


def _collect_encoding_stats(context, settings):
    """统计当前有效目标的顶点数与按需预估硬边拆点上限

    context 当前 Blender 上下文
    settings 场景的 VATSettings 配置对象
    返回 (目标名称, 当前顶点数, 最大拆边顶点数), 无有效网格目标时返回 None
    """
    # 性能改进: 仅当同时启用拆边与法线编码时才估算拆边上限, 避免普通重绘期白白触发修改器求值
    need_ripped = settings.vat_normal_encoding != "NONE" and settings.rip_edges

    if settings.encode_target == "ACTIVE_OBJECT":
        obj = getattr(context, "active_object", None) or getattr(context, "object", None)
        if obj is None or obj.type != "MESH" or len(obj.data.polygons) == 0:
            return None
        v_count = len(obj.data.vertices)
        max_verts = utils.get_virtual_ripped_vertex_count(obj) if need_ripped else v_count
        return obj.name, v_count, max_verts

    coll = settings.vat_collection
    if coll is None:
        return None
    # 集合合并模式下累加集合内所有网格的顶点数与按需拆边上限
    num_vertices = 0
    max_verts = 0
    for child_obj in coll.all_objects:
        if child_obj.type == "MESH":
            v_count = len(child_obj.data.vertices)
            num_vertices += v_count
            max_verts += (
                utils.get_virtual_ripped_vertex_count(child_obj) if need_ripped else v_count
            )
    if num_vertices == 0:
        return None
    return coll.name, num_vertices, max_verts


def _draw_encoding_details(layout, context, settings):
    """绘制编码分辨率与顶点预估详情, 与算子共用分辨率计算逻辑

    layout 目标面板 UI 布局
    context 当前 Blender 上下文
    settings 场景的 VATSettings 配置对象
    """
    scene = context.scene
    stats = _collect_encoding_stats(context, settings)
    if stats is None or scene.frame_end < scene.frame_start:
        return

    target_name, num_vertices, max_verts = stats
    num_frames = scene.frame_end - scene.frame_start + 1

    # 与算子共用 compute_vat_resolution, 避免面板预估与实际烘焙分辨率不一致
    res = operators.compute_vat_resolution(settings, num_vertices, num_frames)
    max_res = operators.compute_vat_resolution(settings, max_verts, num_frames)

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

    # 开启硬边拆点且导出法线时展示区间预估, 否则展示精确顶点数与分辨率
    use_range = settings.vat_normal_encoding != "NONE" and settings.rip_edges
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
        if res is not None and max_res is not None:
            res_text = tr(
                "Resolution: {width} x {height} - {max_width} x {max_height}",
                width=res[0],
                height=res[1],
                max_width=max_res[0],
                max_height=max_res[1],
            )
        else:
            res_text = None
    else:
        info_box.label(
            text=tr("Vertices: {count}", count=num_vertices),
            translate=False,
            icon="VERTEXSEL",
        )
        res_text = (
            tr("Resolution: {width} x {height}", width=res[0], height=res[1]) if res else None
        )

    # 多行分辨率超出 8192x8192 上限时提示用户开启单行模式或缩减规模
    if res_text is None:
        info_box.label(
            text="Resolution exceeds 8192x8192 multi-row limit; "
            "enable Single Row or reduce frames/vertices",
            text_ctxt=CONTEXT,
            icon="ERROR",
        )
    else:
        info_box.label(
            text=res_text,
            translate=False,
            icon="FILE_IMAGE" if use_range else "IMAGE_DATA",
        )
    if settings.use_single_row:
        info_box.label(
            text="Single Row Mode Enabled",
            text_ctxt=CONTEXT,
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
        """绘制输出目录、阻塞原因提示、烘焙按钮、格式参数与编码详情

        context 当前 Blender UI 上下文
        """
        layout = self.layout
        settings = context.scene.vat_settings

        # 输出目录行附带快速打开目录按钮, 目录无效时由算子 poll 自动置灰
        row = layout.row(align=True)
        row.prop(settings, "vat_output_directory", text="")
        row.operator("object.open_output_directory", text="", icon="FILE_FOLDER")

        # 始终保留面板配置与主按钮; 条件不满足时就地展示原因并由 poll 自动置灰按钮
        issue = operators.validate_encode_state(context)
        if issue is not None:
            template, params = issue
            layout.label(
                text=tr(template, **params),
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

        # 导出模型开关、模型格式与贴图格式配置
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

        # 单行排布与 EXR32 专属无重映射绝对值开关
        row = layout.row()
        row.prop(settings, "use_single_row")
        if settings.image_format == "EXR32":
            row = layout.row()
            row.prop(
                settings,
                "no_remap",
                text="Use Absolute Values",
                text_ctxt=CONTEXT,
            )

        # 折叠式编码预估详情区
        box = layout.box()
        box.prop(settings, "show_encoding_info", icon="INFO", emboss=False)
        if settings.show_encoding_info:
            _draw_encoding_details(layout, context, settings)


# 供 __init__.py 统一注册的面板、列表与动画条目算子类
classes = [
    OBJECT_PT_VAT_OPTIONS,
    OBJECT_PT_VAT_OUTPUT,
    VAT_OT_AddAnimEntry,
    VAT_OT_RemoveAnimEntry,
    VAT_UL_AnimList,
    VAT_PT_AnimDataPanel,
]
