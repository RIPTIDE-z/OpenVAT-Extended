# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: restructured as openvat_extended)

"""插件算子与统一运行前校验 - 负责按钮置灰判据、异常回滚与明确的 UI 提示"""

import os
import subprocess
import sys
from pathlib import Path

import bpy

from . import core, utils
from .translate import CONTEXT, tr, tr_report

# 烘焙完成后存放预览解码对象的集合名称, 禁止将其本身选为编码目标
PREVIEW_COLLECTION = "OpenVATPreview"


def _get_active_object(context):
    """统一读取当前活动物体, 避免不同区域上下文中 active_object 与 object 行为不一致

    context 当前 Blender 上下文
    返回 活动 Blender 物体或 None
    """
    return getattr(context, "active_object", None) or getattr(context, "object", None)


def _resolve_output_dir(settings):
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
    _out_dir, error = _resolve_output_dir(scene.vat_settings)
    return (error, {}) if error is not None else None


def validate_scan_state(context):
    """校验当前能否扫描自定义浮点顶点属性

    context 当前 Blender 上下文
    返回 (英文消息模板, 格式化参数字典), 合法时返回 None
    """
    obj = _get_active_object(context)
    if obj is None or obj.type != "MESH" or len(obj.data.vertices) == 0:
        return ("Select a valid mesh object to scan attributes", {})
    return None


def _validate_target(context, settings):
    """校验编码目标物体或目标集合是否有效

    context 当前 Blender 上下文
    settings 场景的 VATSettings 配置对象
    返回 (英文消息模板, 格式化参数字典), 合法时返回 None
    """
    # 自定义属性编码只走单物体路径, 避免集合模式下静默退回活动物体或空指针崩溃
    if settings.encode_type == "CUSTOM" and settings.encode_target != "ACTIVE_OBJECT":
        return ("Custom attributes mode requires Active Object target", {})

    if settings.encode_target == "ACTIVE_OBJECT":
        obj = _get_active_object(context)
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
    """在 poll 阶段做 O(1) 轻量校验, 求值后顶点数校验延后至 execute 以兼容修改器

    context 当前 Blender 上下文
    settings 场景的 VATSettings 配置对象
    返回 (英文消息模板, 格式化参数字典), 合法时返回 None
    """
    if settings.encode_target != "ACTIVE_OBJECT":
        return ("Custom proxy requires Active Object target mode", {})
    selected = list(getattr(context, "selected_objects", ()))
    active = _get_active_object(context)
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

    # core.create_geo_nodes_bake 依赖物体模式下的复制、转换与合并算子
    if getattr(context, "mode", "OBJECT") != "OBJECT":
        return ("Switch to Object Mode before encoding", {})

    # 依次校验几何目标、帧范围、模式专属条件与输出目录, 返回最先命中的阻塞原因
    target_err = _validate_target(context, settings)
    if target_err is not None:
        return target_err

    if scene.frame_end < scene.frame_start:
        return ("End frame must not be before start frame", {})

    if settings.encode_type == "DEFAULT" and settings.proxy_method == "SELECTED_OBJECT":
        proxy_err = _validate_custom_proxy_poll(context, settings)
        if proxy_err is not None:
            return proxy_err

    if settings.encode_type == "CUSTOM":
        attrs = (settings.custom_attr_1, settings.custom_attr_2, settings.custom_attr_3)
        if all(not name or name == "NONE" for name in attrs):
            return ("Select at least one custom attribute to encode", {})

    return validate_output_directory(context)


def compute_vat_resolution(settings, num_vertices, num_frames):
    """按编码模式、法线打包与单行设置计算 VAT 分辨率, 超出多行上限时返回 None

    settings 场景的 VATSettings 配置对象
    num_vertices 待编码网格的顶点数
    num_frames 待编码动画的总帧数
    返回 (width, height, num_wraps, pack_normals), 无法满足 8192 多行约束时返回 None
    """
    # 自定义属性模式不导出法线, 仅标准模式且选择 PACKED 时高度翻倍打包法线
    pack_normals = settings.encode_type != "CUSTOM" and settings.vat_normal_encoding == "PACKED"
    if settings.use_single_row:
        height = num_frames * 2 if pack_normals else num_frames
        return num_vertices, height, 1, pack_normals
    if pack_normals:
        result = utils.calculate_packed_vat_resolution(num_vertices, num_frames)
    else:
        result = utils.calculate_optimal_vat_resolution(num_vertices, num_frames)
    if result is None:
        return None
    width, height, num_wraps = result
    return width, height, num_wraps, pack_normals


def _format_issue(issue, *, for_report=False):
    """按界面或报告上下文翻译校验问题

    issue (英文消息模板, 格式化参数字典) 二元组
    for_report 为 True 时走报告翻译开关, 否则走界面翻译开关
    返回 翻译并填充参数后的中文/英文消息字符串
    """
    template, params = issue
    func = tr_report if for_report else tr
    return func(template, **params)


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


def _prepare_proxy_object(context, settings, obj, selected_temp):
    """按代理方式复制烘焙基准网格或直接复用选中的自定义代理

    context 当前 Blender 上下文
    settings 场景的 VATSettings 配置对象
    obj 已生成的 _ovbake 临时跟踪物体
    selected_temp 自定义代理模式下用户选中的代理物体, 否则为 None
    返回 用作位移计算基准的代理物体
    """
    if selected_temp is not None:
        return selected_temp
    # 复制 _ovbake 并在基准帧冻结所有修改器, 得到静态绑定姿态代理
    temp_obj = obj.copy()
    temp_obj.data = obj.data.copy()
    if settings.proxy_method == "START_FRAME":
        context.scene.frame_current = context.scene.frame_start
    context.scene.collection.objects.link(temp_obj)
    for modifier in temp_obj.modifiers[:]:
        utils.apply_modifier(temp_obj, modifier)
    return temp_obj


def _write_remap_bounds(context, settings, obj_name, remap_path):
    """逐帧统计极值、写出 remap JSON 并把边界存入当前场景供节点组读取

    context 当前 Blender 上下文
    settings 场景的 VATSettings 配置对象
    obj_name _ovbake 临时物体名称
    remap_path 输出 remap_info.json 的完整路径
    """
    frame_start = context.scene.frame_start
    frame_end = context.scene.frame_end
    if settings.encode_type == "DEFAULT":
        attribute_name = "colPos"
        utils.make_remap_data(
            obj_name,
            attribute_name,
            frame_start,
            frame_end,
            remap_path,
            remap_path,
            context.scene.vat_anim_data,
            "",
        )
        bounds = utils.read_remap_info(remap_path, attribute_name)
    else:
        attrs = [settings.custom_attr_1, settings.custom_attr_2, settings.custom_attr_3]
        utils.make_custom_data(obj_name, attrs, frame_start, frame_end, remap_path, remap_path)
        bounds = utils.read_custom_info(remap_path, attrs)

    # 将三通道 Min/Max 缓存到场景自定义属性, 供后续跟踪器与解码节点组读取
    for key, val in zip(
        ("min_x", "min_y", "min_z", "max_x", "max_y", "max_z"), bounds, strict=True
    ):
        context.scene[key] = val


def _cleanup_temp_data(obj_name, obj, temp_obj, *, custom_proxy):
    """安全清理烘焙产生的临时对象与临时场景, 兼容中途异常回滚

    obj_name _ovbake 临时物体名称
    obj 失败回滚时待清理的 _ovbake 对象, 成功路径由 setup_proxy_scene 删除并传入 None
    temp_obj 临时生成的代理对象或自定义代理对象
    custom_proxy 为 True 时表示 temp_obj 属于用户场景物体, 禁止删除
    """
    if obj is not None and obj.name in bpy.data.objects:
        bpy.data.objects.remove(obj)
    if not custom_proxy and temp_obj is not None and temp_obj.name in bpy.data.objects:
        bpy.data.objects.remove(temp_obj)
    for suffix in ("_proxy_scene", "_vat"):
        scene = bpy.data.scenes.get(obj_name + suffix)
        if scene is not None:
            bpy.data.scenes.remove(scene)
    bpy.ops.outliner.orphans_purge()


class _EncodeValidationError(Exception):
    """携带待翻译消息模板的运行期校验异常, 便于 execute 精准弹窗提示"""

    def __init__(self, template, **params):
        """初始化校验异常

        template 英文消息模板 (对应语言目录键名)
        params 格式化占位符参数
        """
        super().__init__(template)
        self.issue = (template, params)


class OBJECT_OT_OpenOutputDirectory(bpy.types.Operator):
    """在系统文件管理器中打开输出目录"""

    bl_idname = "object.open_output_directory"
    bl_label = "Open Output Directory"
    bl_description = "Open the output directory in the system file explorer"
    bl_translation_context = CONTEXT

    @classmethod
    def poll(cls, context):
        """输出目录未设置或不存在时置灰按钮并设置悬停说明

        context 当前 Blender 上下文
        返回 目录有效为 True, 否则为 False
        """
        issue = validate_output_directory(context)
        if issue is not None:
            cls.poll_message_set(_format_issue(issue))
            return False
        return True

    def execute(self, context):
        """校验并打开输出目录, 失败时通过报告弹窗提示具体原因

        context 当前 Blender 上下文
        返回 算子执行状态集合
        """
        out_dir, error = _resolve_output_dir(context.scene.vat_settings)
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
        """任一前置烘焙条件不满足时置灰主按钮并提示首条阻塞原因

        context 当前 Blender 上下文
        返回 满足烘焙前提为 True, 否则为 False
        """
        issue = validate_encode_state(context)
        if issue is not None:
            cls.poll_message_set(_format_issue(issue))
            return False
        return True

    def _validate_custom_attributes_runtime(self, context, settings):
        """在求值网格上核对所选自定义浮点属性是否真实存在

        context 当前 Blender 上下文
        settings 场景的 VATSettings 配置对象
        返回 缺失的属性名列表
        """
        custom_obj = _get_active_object(context)
        attr_names = [settings.custom_attr_1, settings.custom_attr_2, settings.custom_attr_3]
        depsgraph = context.evaluated_depsgraph_get()
        eval_obj = custom_obj.evaluated_get(depsgraph)
        eval_mesh = eval_obj.to_mesh()
        try:
            mesh_attrs = {attr.name for attr in eval_mesh.attributes}
            return [name for name in attr_names if name != "NONE" and name not in mesh_attrs]
        finally:
            # 即时释放临时求值网格, 防止内存泄漏
            eval_obj.to_mesh_clear()

    def _run_encode(self, context, export_directory):
        """执行核心烘焙管线并返回导出子目录路径, 失败时恢复原场景并清理临时数据

        context 当前 Blender 上下文
        export_directory 已校验存在的导出根目录 Path
        返回 本次烘焙产物的输出子目录 Path
        """
        original_scene = context.scene
        settings = original_scene.vat_settings
        custom_proxy = (
            settings.encode_type == "DEFAULT" and settings.proxy_method == "SELECTED_OBJECT"
        )
        selected_temp = None
        if settings.proxy_method == "START_FRAME":
            original_scene.frame_current = original_scene.frame_start
        elif custom_proxy:
            active_object = _get_active_object(context)
            selected_temp = next(
                (item for item in context.selected_objects if item != active_object),
                None,
            )

        collection_mode = (
            settings.encode_type != "CUSTOM" and settings.encode_target == "COLLECTION_COMBINE"
        )
        collection_target = settings.vat_collection.name if collection_mode else ""

        obj = None
        obj_name = ""
        temp_obj = None
        succeeded = False
        try:
            # 1. 创建引用目标对象或集合的 _ovbake 临时几何节点代理
            core.create_geo_nodes_bake(
                use_collection=collection_mode, collection_name=collection_target
            )
            obj = context.view_layer.objects.active
            obj_name = obj.name

            if settings.vat_normal_encoding != "NONE" and settings.rip_edges:
                utils.rip_hard_edges(obj)

            # 2. 对修改器求值后的真实顶点数做自定义代理一致性校验, 避免误拦截或烘焙畸变
            if custom_proxy and len(selected_temp.data.vertices) != len(obj.data.vertices):
                raise _EncodeValidationError(
                    "Custom proxy vertex count ({proxy_verts}) must match target ({target_verts})",
                    proxy_verts=len(selected_temp.data.vertices),
                    target_verts=len(obj.data.vertices),
                )

            # 3. 计算最终贴图分辨率, 超出多行上限时提前中止
            frame_start = original_scene.frame_start
            num_frames = original_scene.frame_end - frame_start + 1
            res = compute_vat_resolution(settings, len(obj.data.vertices), num_frames)
            if res is None:
                raise _EncodeValidationError(
                    "Resolution exceeds 8192x8192 multi-row limit; "
                    "enable Single Row or reduce frames/vertices"
                )
            width, height, num_wraps, pack_normals = res

            # 4. 冻结静态基准代理并准备输出子目录与内置节点组
            obj.select_set(True)
            temp_obj = _prepare_proxy_object(context, settings, obj, selected_temp)
            output_rename = obj_name.replace("_ovbake", "")
            existing_obj = bpy.data.objects.get(output_rename + "_vat")
            if existing_obj:
                bpy.data.objects.remove(existing_obj)

            object_directory = export_directory / f"{output_rename}_vat"
            object_directory.mkdir(parents=True, exist_ok=True)
            remap_path = str(object_directory / f"{output_rename}-remap_info.json")

            for group_name in (
                "ov_generated-pos",
                "ov_vat-decoder-vs",
                "ov_calculate-position-vs",
            ):
                utils.ensure_node_group(group_name)

            # 5. 挂载位移计算节点组, 扫描全帧极值并写入 remap_info.json
            bpy.ops.object.select_all(action="DESELECT")
            context.view_layer.objects.active = obj
            obj.select_set(True)

            bpy.ops.object.modifier_add(type="NODES")
            obj.modifiers[-1].name = "positionCalculation"
            obj.modifiers[-1].node_group = bpy.data.node_groups["ov_generated-pos"]
            utils.set_modifier_input(obj.modifiers[-1], "Socket_3", temp_obj)

            _write_remap_bounds(context, settings, obj_name, remap_path)
            original_scene.frame_current = frame_start

            # 6. 构建代理场景与 VAT 渲染场景, 完成逐帧渲染、预览创建与模型导出
            core.setup_proxy_scene(
                obj, num_frames, width, height, num_wraps, temp_obj, pack_normals, frame_start
            )
            succeeded = True
            return object_directory
        finally:
            # 无论成功或异常均切回原始工作场景, 避免窗口停留在临时渲染场景中
            if context.window is not None and context.window.scene != original_scene:
                context.window.scene = original_scene
            if obj_name and (not succeeded or original_scene.vat_settings.vat_cleanup_enabled):
                _cleanup_temp_data(
                    obj_name,
                    None if succeeded else obj,
                    temp_obj,
                    custom_proxy=custom_proxy,
                )

    def execute(self, context):
        """校验状态并执行 VAT 烘焙, 通过界面报告反馈成功路径或具体错误

        context 当前 Blender 上下文
        返回 算子执行状态集合
        """
        issue = validate_encode_state(context)
        if issue is not None:
            self.report({"ERROR"}, _format_issue(issue, for_report=True))
            return {"CANCELLED"}

        settings = context.scene.vat_settings
        export_directory, error = _resolve_output_dir(settings)
        if error is not None:
            self.report({"ERROR"}, tr_report(error))
            return {"CANCELLED"}

        if settings.encode_type == "CUSTOM":
            missing = self._validate_custom_attributes_runtime(context, settings)
            if missing:
                self.report(
                    {"ERROR"},
                    tr_report(
                        "Missing attributes: {names}. Please rescan.",
                        names=", ".join(missing),
                    ),
                )
                return {"CANCELLED"}

        try:
            output_dir = self._run_encode(context, export_directory)
        except _EncodeValidationError as error:
            self.report({"ERROR"}, _format_issue(error.issue, for_report=True))
            return {"CANCELLED"}
        except Exception as error:
            self.report(
                {"ERROR"},
                tr_report("VAT encoding failed: {detail}", detail=str(error)),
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
        """无有效活动网格时置灰扫描按钮并显示原因

        context 当前 Blender 上下文
        返回 可扫描为 True, 否则为 False
        """
        issue = validate_scan_state(context)
        if issue is not None:
            cls.poll_message_set(_format_issue(issue))
            return False
        return True

    def execute(self, context):
        """扫描求值网格上的浮点顶点属性, 更新下拉缓存并自动填充前三个通道

        context 当前 Blender 上下文
        返回 算子执行状态集合
        """
        issue = validate_scan_state(context)
        if issue is not None:
            self.report({"ERROR"}, _format_issue(issue, for_report=True))
            return {"CANCELLED"}

        items = utils.get_evaluated_point_float_attributes(context)
        if not items:
            items = [("NONE", "None", "")]

        # 先重置枚举值为 NONE 再替换缓存, 确保旧属性名失效时不会触发非法枚举告警
        settings = context.scene.vat_settings
        settings.custom_attr_1 = "NONE"
        settings.custom_attr_2 = "NONE"
        settings.custom_attr_3 = "NONE"

        utils._openvat_enum_cache["1"] = items
        utils._openvat_enum_cache["2"] = items
        utils._openvat_enum_cache["3"] = items

        # 按发现顺序自动为 R/G/B 槽位填入前三个有效属性
        valid_names = [item[0] for item in items if item[0] != "NONE"]
        if len(valid_names) > 0:
            settings.custom_attr_1 = valid_names[0]
        if len(valid_names) > 1:
            settings.custom_attr_2 = valid_names[1]
        if len(valid_names) > 2:
            settings.custom_attr_3 = valid_names[2]

        if not valid_names:
            self.report({"WARNING"}, tr_report("No float point attributes found on active mesh"))
        else:
            self.report(
                {"INFO"},
                tr_report("Found {count} float point attribute(s)", count=len(valid_names)),
            )
        return {"FINISHED"}


# 供 __init__.py 统一注册的主流程算子类
classes = [
    OBJECT_OT_CalculateVATResolution,
    OBJECT_OT_OpenOutputDirectory,
    OBJECT_OT_ScanFloatPointAttributes,
]
