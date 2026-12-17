# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: restructured as openvat_extended)

"""OpenVAT 底层工具函数 - 节点组加载、版本兼容赋值、极值统计、分辨率规划与网格预处理"""

import json
import math
import os

import bmesh
import bpy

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
    """逐帧统计最多三个自定义标量顶点属性的全局极值, 并写出重映射与动画 JSON

    obj_name 已挂载几何节点的目标物体名称
    attr_names 对应 R/G/B 通道的属性名列表, 空项为 "NONE"
    frame_start 统计起始帧
    frame_end 统计结束帧(含)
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
    channel_remap_data = {}

    # 逐通道遍历整个帧区间并统计标量极值
    for attr in attr_names:
        if not attr or attr.upper() == "NONE":
            channel_remap_data["None"] = {
                "Min": 0.0,
                "Max": 0.0,
                "Frames": frames,
            }
            continue

        frame_data = {}
        for frame in range(frame_start, frame_end + 1):
            bpy.context.scene.frame_set(frame)
            values = get_geometry_nodes_data(obj, attr)
            frame_data[frame] = values

        attr_min, attr_max = find_scalar_max_min(frame_data)
        channel_remap_data[attr] = {
            "Min": attr_min,
            "Max": attr_max,
            "Frames": frames,
        }

    # 先写出三通道的 Min/Max 统计结果
    with open(remap_output_filepath, "w") as f:
        json.dump(channel_remap_data, f, indent=4)

    # 再向输出 JSON 合并单条全区间动画元数据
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
    """逐帧统计矢量位移(及可选标量通道)的全局 Min/Max, 写出 remap_info.json 与动画列表

    obj_name 已挂载 ov_generated-pos 的临时烘焙物体名称
    attribute_name 要采样的顶点矢量属性名, 默认 "colPos" 会映射为 JSON 键 "os-remap"
    frame_start 统计起始帧
    frame_end 统计结束帧(含)
    output_filepath 追加动画列表的目标 JSON 路径
    remap_output_filepath 写入重映射范围的 JSON 路径
    animations 场景中定义的 VATAnimEntry 集合
    scalar_value 可选的附加标量属性名, 非空时一并统计极值
    """
    import json
    import os

    obj = bpy.data.objects.get(obj_name)
    if obj is None:
        print(f"Object '{obj_name}' not found")
        return

    all_frames_data = {}
    scalar_data = {}
    frames = frame_end - frame_start + 1

    # 逐帧切换时间轴并读取求值后的顶点位移数组
    for frame in range(frame_start, frame_end + 1):
        bpy.context.scene.frame_set(frame)
        frame_data = get_geometry_nodes_data(obj, attribute_name)
        all_frames_data[frame] = frame_data
    overall_max, overall_min = find_max_min_values(all_frames_data)

    # 沿用 OpenVAT 协议约定, 将内部属性名 colPos 改写为对外键名 os-remap
    if attribute_name == "colPos":
        attribute_name = "os-remap"

    # 若指定了标量 Alpha 属性, 额外遍历全帧计算标量极值
    if scalar_value:
        for frame in range(frame_start, frame_end + 1):
            bpy.context.scene.frame_set(frame)
            frame_data = get_geometry_nodes_data(obj, scalar_value)
            scalar_data[frame] = frame_data

        scalar_max, scalar_min = find_scalar_max_min(scalar_data)

        remap_info = {
            attribute_name: {
                "Min": overall_min,
                "Max": overall_max,
                "Frames": frames,
            },
            scalar_value: {
                "Min": scalar_min,
                "Max": scalar_max,
            },
        }
    else:
        remap_info = {
            attribute_name: {
                "Min": overall_min,
                "Max": overall_max,
                "Frames": frames,
            }
        }

    # 写出重映射 JSON 供后续跟踪器与目标引擎读取
    write_json(remap_info, remap_output_filepath)
    print(f"Remap information saved to {remap_output_filepath}")

    # 将面板中定义的命名动画片段写入 animations 字段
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


def get_geometry_nodes_data(obj, attribute_name):
    """从当前帧求值后的依赖图网格中读取指定顶点属性数组

    obj 目标 Blender 物体
    attribute_name 求值网格上的属性名称
    返回 矢量属性返回 [[x, y, z], ...], 标量属性返回 [v, ...], 缺失时返回空列表
    """
    data = []
    depsgraph = bpy.context.evaluated_depsgraph_get()
    obj_eval = obj.evaluated_get(depsgraph)
    mesh = obj_eval.data

    if attribute_name in mesh.attributes:
        attr = mesh.attributes[attribute_name]
        attr_data = attr.data

        # VAT 贴图按顶点索引排布, 非 POINT 域属性给出提示
        if attr.domain not in {"POINT"}:
            print(f"Warning: Unsupported domain '{attr.domain}' for attribute '{attribute_name}'")

        for item in attr_data:
            if hasattr(item, "vector"):
                data.append([round(val, 8) for val in item.vector])
            elif hasattr(item, "value"):
                data.append(round(item.value, 8))
            else:
                print(f"Warning: Unknown attribute type for '{attribute_name}'")
    else:
        print(f"Attribute '{attribute_name}' not found in '{obj.name}'")

    return data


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

    for frame, data in all_frames_data.items():
        for value in data:
            max_value = max(max_value, value)
            min_value = min(min_value, value)
    if max_value == float("-inf"):
        max_value = None
    if min_value == float("inf"):
        min_value = None

    # 上界向上取整、下界向下取整, 留出微小安全裕量防止归一化后越界截断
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
    max_values = [float("-inf"), float("-inf"), float("-inf")]
    min_values = [float("inf"), float("inf"), float("inf")]

    for frame, data in all_frames_data.items():
        for vector in data:
            for i in range(3):
                max_values[i] = max(max_values[i], vector[i])
                min_values[i] = min(min_values[i], vector[i])

    max_values = [val if val != float("-inf") else None for val in max_values]
    min_values = [val if val != float("inf") else None for val in min_values]

    # X/Y/Z 分别向外取整到 0.1 步长以保证所有帧值均落在 [0, 1] 重映射范围内
    overall_max = [
        round_to_nearest_ten(val, math.ceil) if val is not None else None for val in max_values
    ]
    overall_min = [
        round_to_nearest_ten(val, math.floor) if val is not None else None for val in min_values
    ]

    return overall_max, overall_min


def round_to_nearest_ten(val, func):
    """使用指定取整函数将数值对齐到小数点后一位(0.1 步长)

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
        # 移除全部浮点或字节顶点色属性
        color_attrs = [
            attr for attr in mesh.attributes if attr.data_type in {"FLOAT_COLOR", "BYTE_COLOR"}
        ]
        for attr in color_attrs:
            mesh.attributes.remove(attr)
        # 逐个移除形态键并清空形态键数据块
        if mesh.shape_keys:
            key = mesh.shape_keys
            for block in list(key.key_blocks):
                key.key_blocks.remove(block)
            obj.shape_key_clear()
        # 移除所有骨骼/权重顶点组
        while obj.vertex_groups:
            obj.vertex_groups.active_index = 0
            obj.vertex_groups.remove(obj.vertex_groups[0])


def get_virtual_ripped_vertex_count(obj):
    """估算网格在所有边全部拆开时的最大可能顶点数(即求值网格的 Loop 总数)

    obj 待估算的 Blender 物体
    返回 估算的最大顶点数, 非网格物体返回 0
    """
    if not obj or obj.type != "MESH":
        return 0

    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    eval_mesh = eval_obj.to_mesh()
    count = len(eval_mesh.loops)
    # 即时释放临时求值网格以免内存泄漏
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

        # 过滤长宽比大于 2:1 的狭长纹理, 避免游戏引擎纹理流送或硬件尺寸受限
        if abs(log2_width - log2_height) > 1:
            continue

        area = width * height
        if area < best_area:
            best = (width, height, num_wraps)
            best_area = area

    return best


def calculate_packed_vat_resolution(num_vertices, num_frames):
    """为位置与法线上下打包同图(PACKED)模式搜索最优 2 的幂多行分辨率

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

        # 上半区存位置、下半区存法线, 总高度需同时容纳两份帧序列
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

    # 从修改器求值后的网格收集所有标记为锐边的边索引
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

    # 筛选显式锐边、非平滑边以及两侧均为平直着色面的边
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

    # 执行 BMesh 拆边并回写到目标网格数据块
    bmesh.ops.split_edges(bm, edges=edges_to_split)

    bm.to_mesh(mesh)
    bm.free()
    mesh.update()


def get_point_attributes_filtered(self, context, data_type_filter=None):
    """按数据类型过滤活动网格上的公开顶点属性(遗留回调辅助函数)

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
            # 过滤内部隐藏属性与超长名称属性
            if attr.name.startswith(".") or attr.name.startswith("_") or len(attr.name) > 32:
                continue
            if data_type_filter and attr.data_type != data_type_filter:
                continue
            items.append((attr.name, attr.name, ""))

    if not items:
        items.append(("None", "None", "No attributes found"))

    return items


def get_evaluated_point_float_attributes(context):
    """安全扫描活动网格求值结果上的全部标量浮点(FLOAT)顶点属性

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
