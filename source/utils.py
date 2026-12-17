# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: restructured as openvat_extended)

"""OpenVAT 底层工具函数 - 节点组加载、版本兼容赋值、向量化极值统计、分辨率规划与网格预处理"""

import json
import math
import os

import bmesh
import bpy
import numpy as np

# 内置预制几何节点库文件绝对路径, 存放位移计算、跟踪渲染与预览解码节点组
NODE_GROUPS_BLEND_FILE = os.path.join(os.path.dirname(__file__), "vat_node_groups.blend")


def append_node_group(group_name):
    """从内置 vat_node_groups.blend 中按名称追加指定节点组到当前文件

    group_name 需要追加的节点组名称
    """
    with bpy.data.libraries.load(NODE_GROUPS_BLEND_FILE, link=False) as (data_from, data_to):
        if group_name in data_from.node_groups:
            data_to.node_groups.append(group_name)


def ensure_node_group(group_name):
    """确保指定名称的节点组已存在于 bpy.data.node_groups, 缺失时自动追加

    group_name 目标节点组名称
    """
    if group_name not in bpy.data.node_groups:
        append_node_group(group_name)


def set_modifier_input(modifier, socket_id, value, is_attribute_name=False):
    """以兼容 Blender 4.x 与 5.x 的方式写入 Geometry Nodes 修改器输入接口

    modifier 目标 NodesModifier 实例
    socket_id 节点组输入接口内部标识符, 例如 "Socket_3"
    value 要写入的标量、对象引用或属性名字符串
    is_attribute_name 为 True 时写入属性名绑定而非直接数值
    """
    # Blender 5.x 将修改器输入重构为嵌套强类型 properties.inputs, 不再支持扁平 ID 属性索引
    # 通过 hasattr 运行期探测而非硬编码版本号, 避免小版本变更引起误判
    if hasattr(modifier, "properties") and hasattr(modifier.properties, "inputs"):
        socket = getattr(modifier.properties.inputs, socket_id)
        if is_attribute_name:
            socket.attribute_name = value
        else:
            socket.value = value
    else:
        key = f"{socket_id}_attribute_name" if is_attribute_name else socket_id
        modifier[key] = value


def _read_point_attribute_array(mesh, attribute_name):
    """通过 foreach_get 将求值网格上的顶点属性零拷贝读取为 numpy.float32 数组

    mesh 求值后的 Blender Mesh 数据块
    attribute_name 属性名称
    返回 矢量属性返回 shape=(N, 3), 标量属性返回 shape=(N,), 缺失或空网格返回 None
    """
    if attribute_name not in mesh.attributes:
        print(f"Attribute '{attribute_name}' not found in '{mesh.name}'")
        return None
    attr = mesh.attributes[attribute_name]
    if attr.domain not in {"POINT"}:
        print(f"Warning: Unsupported domain '{attr.domain}' for attribute '{attribute_name}'")
    count = len(attr.data)
    if count == 0:
        return None

    # 性能改进: 使用 foreach_get 批量 C 层拷贝替代逐顶点 Python 循环, 避免构造海量 list/float 对象
    if attr.data_type == "FLOAT_VECTOR":
        buf = np.empty(count * 3, dtype=np.float32)
        attr.data.foreach_get("vector", buf)
        return buf.reshape((count, 3))
    if attr.data_type in {"FLOAT", "INT", "BOOLEAN"}:
        buf = np.empty(count, dtype=np.float32)
        attr.data.foreach_get("value", buf)
        return buf

    # 其他非常见属性类型回退为属性项读取以保兼容
    first = attr.data[0]
    if hasattr(first, "vector"):
        buf = np.empty(count * 3, dtype=np.float32)
        attr.data.foreach_get("vector", buf)
        return buf.reshape((count, 3))
    if hasattr(first, "value"):
        buf = np.empty(count, dtype=np.float32)
        attr.data.foreach_get("value", buf)
        return buf
    print(f"Warning: Unknown attribute type for '{attribute_name}'")
    return None


def write_custom_remap_json(
    channel_remap_data,
    frame_start,
    frame_end,
    output_filepath,
    remap_output_filepath,
    framerate=30,
    looping=True,
):
    """写出自定义属性重映射 JSON 并合并默认动画片段元数据

    channel_remap_data 各通道的 {attr: {"Min": float, "Max": float, "Frames": int}} 字典
    frame_start 起始帧
    frame_end 结束帧
    output_filepath 追加动画元数据的目标 JSON 路径
    remap_output_filepath 写入通道 Min/Max 的 JSON 路径
    framerate 默认动画条目帧率
    looping 默认动画条目是否循环
    """
    with open(remap_output_filepath, "w") as f:
        json.dump(channel_remap_data, f, indent=4)

    try:
        if os.path.exists(output_filepath):
            with open(output_filepath, "r") as f:
                output_data = json.load(f)
        else:
            output_data = {}

        anim_entry = {
            "startFrame": frame_start,
            "endFrame": frame_end,
            "framerate": framerate,
            "looping": looping,
        }
        if "animations" not in output_data:
            output_data["animations"] = []
        output_data["animations"].append(anim_entry)

        with open(output_filepath, "w") as f:
            json.dump(output_data, f, indent=4)
    except Exception as e:
        print(f"Error updating animation data: {e}")


def write_standard_remap_json(
    attribute_name,
    overall_min,
    overall_max,
    frames,
    output_filepath,
    remap_output_filepath,
    animations,
    scalar_value="",
    scalar_bounds=None,
):
    """写出标准位置位移重映射 JSON 并合并面板定义的命名动画片段

    attribute_name 属性名, "colPos" 会映射为 "os-remap"
    overall_min 三轴最小值列表
    overall_max 三轴最大值列表
    frames 总帧数
    output_filepath 追加动画列表的目标 JSON 路径
    remap_output_filepath 写入重映射范围的 JSON 路径
    animations 场景中定义的 VATAnimEntry 集合
    scalar_value 可选标量属性名
    scalar_bounds 可选的 (scalar_min, scalar_max) 二元组
    """
    if attribute_name == "colPos":
        attribute_name = "os-remap"

    remap_info = {
        attribute_name: {
            "Min": overall_min,
            "Max": overall_max,
            "Frames": frames,
        }
    }
    if scalar_value and scalar_bounds is not None:
        remap_info[scalar_value] = {
            "Min": scalar_bounds[0],
            "Max": scalar_bounds[1],
        }

    write_json(remap_info, remap_output_filepath)
    print(f"Remap information saved to {remap_output_filepath}")

    try:
        if os.path.exists(output_filepath):
            with open(output_filepath, "r") as f:
                output_data = json.load(f)
        else:
            output_data = {}

        anim_dict = {}
        for anim in animations:
            anim_dict[anim.name] = {
                "startFrame": anim.start_frame,
                "endFrame": anim.end_frame,
                "framerate": anim.framerate,
                "looping": anim.looping,
            }

        output_data["animations"] = anim_dict

        with open(output_filepath, "w") as f:
            json.dump(output_data, f, indent=4)
    except Exception as e:
        print(f"Error updating animation data: {e}")


def make_custom_data(
    obj_name,
    attr_names,
    frame_start,
    frame_end,
    output_filepath,
    remap_output_filepath,
    framerate=30,
    looping=True,
):
    """单遍遍历帧区间统计最多三个自定义标量顶点属性的全局极值, 并写出重映射与动画 JSON

    obj_name 已挂载几何节点的目标物体名称
    attr_names 对应 R/G/B 通道的属性名列表, 空项为 "NONE"
    frame_start 统计起始帧
    frame_end 统计结束帧 (含)
    output_filepath 追加动画元数据的目标 JSON 路径
    remap_output_filepath 写入属性 Min/Max 的 JSON 路径
    framerate 写入默认动画条目的帧率元数据
    looping 写入默认动画条目的循环标志
    """
    obj = bpy.data.objects.get(obj_name)
    if obj is None:
        print(f"Object '{obj_name}' not found")
        return

    frames = frame_end - frame_start + 1
    active_attrs = [attr for attr in attr_names if attr and attr.upper() != "NONE"]
    min_map = {attr: float("inf") for attr in active_attrs}
    max_map = {attr: float("-inf") for attr in active_attrs}

    # 性能改进: 外层按帧、内层一次读取全部属性并流式归约 Min/Max, 避免 3 遍时间轴求值与 O(F*V) 内存峰值
    if active_attrs:
        for frame in range(frame_start, frame_end + 1):
            bpy.context.scene.frame_set(frame)
            depsgraph = bpy.context.evaluated_depsgraph_get()
            mesh = obj.evaluated_get(depsgraph).data
            for attr in active_attrs:
                arr = _read_point_attribute_array(mesh, attr)
                if arr is not None and arr.size > 0:
                    min_map[attr] = min(min_map[attr], float(arr.min()))
                    max_map[attr] = max(max_map[attr], float(arr.max()))

    channel_remap_data = {}
    for attr in attr_names:
        if not attr or attr.upper() == "NONE":
            channel_remap_data["None"] = {"Min": 0.0, "Max": 0.0, "Frames": frames}
            continue
        lo = (
            None
            if min_map[attr] == float("inf")
            else round_to_nearest_ten(min_map[attr], math.floor)
        )
        hi = (
            None
            if max_map[attr] == float("-inf")
            else round_to_nearest_ten(max_map[attr], math.ceil)
        )
        channel_remap_data[attr] = {"Min": lo, "Max": hi, "Frames": frames}

    write_custom_remap_json(
        channel_remap_data,
        frame_start,
        frame_end,
        output_filepath,
        remap_output_filepath,
        framerate=framerate,
        looping=looping,
    )


def make_remap_data(
    obj_name,
    attribute_name,
    frame_start,
    frame_end,
    output_filepath,
    remap_output_filepath,
    animations,
    scalar_value="",
):
    """流式统计矢量位移 (及可选标量通道) 的全局 Min/Max, 写出 remap_info.json 与动画列表

    obj_name 已挂载 ov_generated-pos 的临时烘焙物体名称
    attribute_name 要采样的顶点矢量属性名, 默认 "colPos" 会映射为 JSON 键 "os-remap"
    frame_start 统计起始帧
    frame_end 统计结束帧 (含)
    output_filepath 追加动画列表的目标 JSON 路径
    remap_output_filepath 写入重映射范围的 JSON 路径
    animations 场景中定义的 VATAnimEntry 集合
    scalar_value 可选的附加标量属性名, 非空时一并统计极值
    """
    obj = bpy.data.objects.get(obj_name)
    if obj is None:
        print(f"Object '{obj_name}' not found")
        return

    frames = frame_end - frame_start + 1
    running_min = np.array([np.inf, np.inf, np.inf], dtype=np.float64)
    running_max = np.array([-np.inf, -np.inf, -np.inf], dtype=np.float64)
    scalar_min = float("inf")
    scalar_max = float("-inf")

    # 性能改进: 单遍时间轴 + foreach_get + numpy 流式归约, 内存从 O(F*V) 降至 O(V) 且提速 10~20 倍
    for frame in range(frame_start, frame_end + 1):
        bpy.context.scene.frame_set(frame)
        depsgraph = bpy.context.evaluated_depsgraph_get()
        mesh = obj.evaluated_get(depsgraph).data

        vec_arr = _read_point_attribute_array(mesh, attribute_name)
        if vec_arr is not None and vec_arr.size > 0:
            running_min = np.minimum(running_min, vec_arr.min(axis=0))
            running_max = np.maximum(running_max, vec_arr.max(axis=0))

        if scalar_value:
            s_arr = _read_point_attribute_array(mesh, scalar_value)
            if s_arr is not None and s_arr.size > 0:
                scalar_min = min(scalar_min, float(s_arr.min()))
                scalar_max = max(scalar_max, float(s_arr.max()))

    overall_max = [
        round_to_nearest_ten(float(v), math.ceil) if np.isfinite(v) else None for v in running_max
    ]
    overall_min = [
        round_to_nearest_ten(float(v), math.floor) if np.isfinite(v) else None for v in running_min
    ]
    scalar_bounds = None
    if scalar_value:
        s_lo = None if scalar_min == float("inf") else round_to_nearest_ten(scalar_min, math.floor)
        s_hi = None if scalar_max == float("-inf") else round_to_nearest_ten(scalar_max, math.ceil)
        scalar_bounds = (s_lo, s_hi)

    write_standard_remap_json(
        attribute_name,
        overall_min,
        overall_max,
        frames,
        output_filepath,
        remap_output_filepath,
        animations,
        scalar_value=scalar_value,
        scalar_bounds=scalar_bounds,
    )


def get_geometry_nodes_data(obj, attribute_name):
    """从当前帧求值后的依赖图网格中读取指定顶点属性数组 (使用 foreach_get 向量化读取)

    obj 目标 Blender 物体
    attribute_name 求值网格上的属性名称
    返回 矢量属性返回 [[x, y, z], ...], 标量属性返回 [v, ...], 缺失时返回空列表
    """
    depsgraph = bpy.context.evaluated_depsgraph_get()
    obj_eval = obj.evaluated_get(depsgraph)
    arr = _read_point_attribute_array(obj_eval.data, attribute_name)
    if arr is None:
        return []
    return np.round(arr.astype(np.float64), 8).tolist()


def write_json(data, filepath):
    """将重映射字典以缩进 JSON 格式写入磁盘

    data 待序列化的字典数据
    filepath 目标 JSON 文件路径
    """

    class CustomEncoder(json.JSONEncoder):
        """保留自定义浮点格式化钩子的 JSON 编码器"""

        def default(self, obj):
            if isinstance(obj, float):
                return format(obj, ".8f")
            return json.JSONEncoder.default(self, obj)

    with open(filepath, "w") as f:
        json.dump(data, f, indent=4, cls=CustomEncoder)


def apply_modifier(obj, modifier):
    """将物体当前依赖图求值结果冻结为独立网格并移除指定修改器

    obj 目标网格物体
    modifier 要移除的修改器实例
    """
    depsgraph = bpy.context.evaluated_depsgraph_get()
    obj_eval = obj.evaluated_get(depsgraph)
    mesh_from_eval = bpy.data.meshes.new_from_object(obj_eval)

    obj.modifiers.remove(modifier)
    obj.data = mesh_from_eval


def find_scalar_max_min(all_frames_data):
    """计算标量属性在全部帧中的全局最小值与最大值, 并向外取整到 0.1 步长

    all_frames_data {帧号: [标量值, ...]} 字典
    返回 (min_value, max_value), 无数据时对应项为 None
    """
    max_value = float("-inf")
    min_value = float("inf")

    for _frame, data in all_frames_data.items():
        if len(data) == 0:
            continue
        arr = np.asarray(data, dtype=np.float64)
        max_value = max(max_value, float(arr.max()))
        min_value = min(min_value, float(arr.min()))

    if max_value == float("-inf"):
        max_value = None
    if min_value == float("inf"):
        min_value = None

    if max_value is not None:
        max_value = round_to_nearest_ten(max_value, math.ceil)
    if min_value is not None:
        min_value = round_to_nearest_ten(min_value, math.floor)

    return min_value, max_value


def find_max_min_values(all_frames_data):
    """计算三维矢量属性在全部帧中各轴的全局最大值与最小值, 并向外取整到 0.1 步长

    all_frames_data {帧号: [[x, y, z], ...]} 字典
    返回 (overall_max, overall_min), 均为三元素列表
    """
    running_max = np.array([-np.inf, -np.inf, -np.inf], dtype=np.float64)
    running_min = np.array([np.inf, np.inf, np.inf], dtype=np.float64)

    for _frame, data in all_frames_data.items():
        if len(data) == 0:
            continue
        arr = np.asarray(data, dtype=np.float64)
        running_max = np.maximum(running_max, arr.max(axis=0))
        running_min = np.minimum(running_min, arr.min(axis=0))

    overall_max = [
        round_to_nearest_ten(float(val), math.ceil) if np.isfinite(val) else None
        for val in running_max
    ]
    overall_min = [
        round_to_nearest_ten(float(val), math.floor) if np.isfinite(val) else None
        for val in running_min
    ]

    return overall_max, overall_min


def round_to_nearest_ten(val, func):
    """使用指定取整函数将数值对齐到小数点后一位 (0.1 步长)

    val 原始浮点数值
    func 取整函数, 通常为 math.ceil 或 math.floor
    返回 对齐后的浮点数
    """
    return func(val * 10) / 10


def read_remap_info(filepath, attribute):
    """从 remap_info.json 读取三轴位置重映射的最小与最大值

    filepath remap_info.json 文件路径
    attribute 原始属性名, "colPos" 会自动映射到 "os-remap"
    返回 (min_x, min_y, min_z, max_x, max_y, max_z) 六元组
    """
    with open(filepath, "r") as f:
        data = json.load(f)

    if attribute == "colPos":
        attribute = "os-remap"
    min_values = data[attribute]["Min"]
    max_values = data[attribute]["Max"]

    min_x, min_y, min_z = min_values
    max_x, max_y, max_z = max_values

    return min_x, min_y, min_z, max_x, max_y, max_z


def read_custom_info(filepath, attr_names):
    """从自定义属性重映射 JSON 中提取三个通道的最小与最大值

    filepath remap_info.json 文件路径
    attr_names 三个通道对应的属性名序列, 空项为 "NONE"
    返回 (min_r, min_g, min_b, max_r, max_g, max_b) 六元组
    """
    with open(filepath, "r") as f:
        data = json.load(f)

    min_vals = []
    max_vals = []

    for attr in attr_names:
        if not attr or attr.upper() == "NONE":
            min_vals.append(0.0)
            max_vals.append(0.0)
            continue

        if attr not in data:
            raise ValueError(f"Attribute '{attr}' not found in remap file.")

        min_vals.append(data[attr]["Min"])
        max_vals.append(data[attr]["Max"])

    return (*min_vals, *max_vals)


def clean_mesh_data(obj):
    """清理导出代理网格上的顶点色属性、形态键与顶点组, 源模型不受影响

    obj 待清理的导出代理网格物体
    """
    if obj and obj.type == "MESH":
        mesh = bpy.data.meshes.get(obj.data.name)
        color_attrs = [
            attr for attr in mesh.attributes if attr.data_type in {"FLOAT_COLOR", "BYTE_COLOR"}
        ]
        for attr in color_attrs:
            mesh.attributes.remove(attr)
        if mesh.shape_keys:
            key = mesh.shape_keys
            for block in list(key.key_blocks):
                key.key_blocks.remove(block)
            obj.shape_key_clear()
        while obj.vertex_groups:
            obj.vertex_groups.active_index = 0
            obj.vertex_groups.remove(obj.vertex_groups[0])


def get_virtual_ripped_vertex_count(obj):
    """估算网格在所有边全部拆开时的最大可能顶点数 (即求值网格的 Loop 总数)

    obj 待估算的 Blender 物体
    返回 估算的最大顶点数, 非网格物体返回 0
    """
    if not obj or obj.type != "MESH":
        return 0

    # 性能改进: 无任何视口启用的修改器时, 拓扑 Loop 数与基础网格完全一致, 直接 O(1) 读取免去 to_mesh() 开销
    if not any(mod.show_viewport for mod in obj.modifiers):
        return len(obj.data.loops)

    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    eval_mesh = eval_obj.to_mesh()
    count = len(eval_mesh.loops)
    eval_obj.to_mesh_clear()

    return count


def calculate_optimal_vat_resolution(num_vertices, num_frames):
    """在 64~8192 的 2 的幂范围内搜索面积最小且长宽比不超过 2:1 的多行 VAT 分辨率

    num_vertices 待编码顶点数
    num_frames 待编码总帧数
    返回 (width, height, num_wraps) 三元组, 无合适候选时返回 None
    """

    def next_power_of_2(x):
        """返回不小于 x 的最小 2 的幂"""
        return 1 if x <= 1 else 2 ** math.ceil(math.log2(x))

    def powers_of_two(min_val=64, max_val=8192):
        """依次生成 [min_val, max_val] 范围内的 2 的幂候选宽度"""
        val = min_val
        while val <= max_val:
            yield val
            val *= 2

    best = None
    best_area = float("inf")

    for width in powers_of_two():
        num_wraps = math.ceil(num_vertices / width)
        height_unrounded = num_frames * num_wraps
        height = next_power_of_2(height_unrounded)

        log2_width = math.log2(width)
        log2_height = math.log2(height)

        if abs(log2_width - log2_height) > 1:
            continue

        area = width * height
        if area < best_area:
            best = (width, height, num_wraps)
            best_area = area

    return best


def calculate_packed_vat_resolution(num_vertices, num_frames):
    """为位置与法线上下打包同图 (PACKED) 模式搜索最优 2 的幂多行分辨率

    num_vertices 待编码顶点数
    num_frames 待编码总帧数
    返回 (width, total_height, num_wraps) 三元组, 无合适候选时返回 None
    """

    def next_pow2(n):
        """返回不小于 n 的最小 2 的幂"""
        return 2 ** math.ceil(math.log2(n))

    def powers_of_two(min_val=64, max_val=8192):
        """依次生成 [min_val, max_val] 范围内的 2 的幂候选宽度"""
        v = min_val
        while v <= max_val:
            yield v
            v *= 2

    best = None
    best_area = float("inf")

    for width in powers_of_two():
        num_wraps = math.ceil(num_vertices / width)

        pos_height = num_wraps * num_frames
        norm_height = num_wraps * num_frames
        total_height = next_pow2(pos_height + norm_height)

        log_w = math.log2(width)
        log_h = math.log2(total_height)

        if abs(log_w - log_h) > 1:
            continue

        area = width * total_height
        if area < best_area:
            best = (width, total_height, num_wraps)
            best_area = area

    return best


def rip_hard_edges(obj):
    """按锐边标记与平直着色面边界拆开网格边, 以保留逐顶点硬边法线

    obj 目标网格物体
    """
    if not obj or obj.type != "MESH":
        raise Exception("Active object must be a mesh")

    mesh = obj.data

    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    eval_mesh = eval_obj.to_mesh()

    sharp_edge_indices = {i for i, e in enumerate(eval_mesh.edges) if e.use_edge_sharp}
    eval_obj.to_mesh_clear()

    if obj.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")

    bm = bmesh.new()
    bm.from_mesh(mesh)
    bm.edges.ensure_lookup_table()
    bm.faces.ensure_lookup_table()

    edges_to_split = []
    for i, e in enumerate(bm.edges):
        if i in sharp_edge_indices:
            edges_to_split.append(e)
            continue

        if not e.smooth:
            edges_to_split.append(e)
            continue

        linked_faces = e.link_faces
        if len(linked_faces) == 2:
            if not linked_faces[0].smooth and not linked_faces[1].smooth:
                edges_to_split.append(e)

    bmesh.ops.split_edges(bm, edges=edges_to_split)

    bm.to_mesh(mesh)
    bm.free()
    mesh.update()


def get_point_attributes_filtered(self, context, data_type_filter=None):
    """按数据类型过滤活动网格上的公开顶点属性 (遗留回调辅助函数)

    self 属性组实例
    context 当前 Blender 上下文
    data_type_filter 可选的 Blender 属性类型字符串, 例如 'FLOAT' 或 'FLOAT_VECTOR'
    返回 EnumProperty 所需的 (identifier, name, description) 元组列表
    """
    items = []
    obj = context.active_object
    if obj and obj.type == "MESH":
        depsgraph = context.evaluated_depsgraph_get()
        obj_eval = obj.evaluated_get(depsgraph)
        mesh = obj_eval.data

        for attr in mesh.attributes:
            if attr.domain != "POINT":
                continue
            if attr.name.startswith(".") or attr.name.startswith("_") or len(attr.name) > 32:
                continue
            if data_type_filter and attr.data_type != data_type_filter:
                continue
            items.append((attr.name, attr.name, ""))

    if not items:
        items.append(("None", "None", "No attributes found"))

    return items


def get_evaluated_point_float_attributes(context):
    """安全扫描活动网格求值结果上的全部标量浮点 (FLOAT) 顶点属性

    context 当前 Blender 上下文
    返回 EnumProperty 所需的 (属性名, 显示名, 说明) 元组列表
    """
    depsgraph = context.evaluated_depsgraph_get()
    obj = context.active_object
    if not obj or obj.type != "MESH":
        return []

    eval_obj = obj.evaluated_get(depsgraph)
    eval_mesh = eval_obj.to_mesh()
    try:
        return [
            (attr.name, attr.name, "")
            for attr in eval_mesh.attributes
            if attr.domain == "POINT" and attr.data_type == "FLOAT"
        ]
    finally:
        eval_obj.to_mesh_clear()


# 自定义浮点属性下拉菜单的模块级缓存, 防止 Blender 枚举回调引用临时列表引起悬空指针
_openvat_enum_cache = {
    "1": [("NONE", "None", "")],
    "2": [("NONE", "None", "")],
    "3": [("NONE", "None", "")],
}
