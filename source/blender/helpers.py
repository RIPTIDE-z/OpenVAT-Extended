# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted Blender helper utilities)

"""Blender 底层辅助函数 - OpenVAT 预览节点、修改器输入兼容、求值属性与网格清理"""

import bpy
import numpy as np

# 仅复用本版本构建的本地节点组, 不覆盖用户同名组或已保存的旧版修改器
PREVIEW_DECODER_NAME = "ov_vat-decoder-vs"
_DECODER_VERSION = 1
# Blender 按创建顺序分配标识符, 旧修改器按编号保留参数, 其中 5 和 8 已废弃
_DECODER_SOCKETS = (
    ("Geometry", "NodeSocketGeometry", "INPUT", None),
    ("Geometry", "NodeSocketGeometry", "OUTPUT", None),
    ("UV", "NodeSocketVector", "INPUT", None),
    ("x_min", "NodeSocketFloat", "INPUT", -10.0),
    ("x_max", "NodeSocketFloat", "INPUT", 10.0),
    None,
    ("framecount", "NodeSocketInt", "INPUT", 64),
    ("resY", "NodeSocketInt", "INPUT", 512),
    None,
    ("Image", "NodeSocketImage", "INPUT", None),
    ("y_min", "NodeSocketFloat", "INPUT", -10.0),
    ("y_max", "NodeSocketFloat", "INPUT", 10.0),
    ("z_min", "NodeSocketFloat", "INPUT", -10.0),
    ("z_max", "NodeSocketFloat", "INPUT", 10.0),
    ("frame_start", "NodeSocketFloat", "INPUT", 1.0),
)
_DECODER_SCHEMA = {
    f"Socket_{i}": spec[:3] for i, spec in enumerate(_DECODER_SOCKETS) if spec is not None
}


def _decoder_interface(group):
    """兼容旧组的插槽编号和排列, 保证手动切换解码器时原有参数不串位"""
    group.is_modifier = True
    interface = group.interface
    reserved = []
    for spec in _DECODER_SOCKETS:
        if spec is None:
            reserved.append(interface.new_socket(name="Reserved", socket_type="NodeSocketFloat"))
            continue
        name, kind, direction, default = spec
        socket = interface.new_socket(name=name, in_out=direction, socket_type=kind)
        if name == "UV":
            socket.default_attribute_name = "VAT_UV"
            socket.hide_value = True
        if default is not None:
            socket.force_non_field = name != "frame_start"
            socket.default_value = default
            if kind == "NodeSocketInt":
                socket.min_value = 1
    for socket in reserved:
        interface.remove(socket)
    for position, name in enumerate(("y_min", "y_max", "z_min", "z_max"), start=5):
        interface.move(interface.items_tree[name], position)


def _build_preview_decoder(group):
    """只构造位移预览的有效计算路径, 不依赖任何外部数据块"""
    _decoder_interface(group)
    link = group.links.new

    def node(kind, x, y, label=""):
        n = group.nodes.new(kind)
        n.location = (x, y)
        n.label = label
        return n

    def math_node(operation, x, y, a, b=None):
        n = node("ShaderNodeMath", x, y)
        n.operation = operation
        link(a, n.inputs[0])
        if isinstance(b, float):
            n.inputs[1].default_value = b
        elif b is not None:
            link(b, n.inputs[1])
        return n.outputs[0]

    inputs = node("NodeGroupInput", -1500, 500).outputs
    time = node("GeometryNodeInputSceneTime", -1500, -100)
    relative = math_node("SUBTRACT", -1300, -100, time.outputs["Frame"], inputs["frame_start"])
    local = math_node("FLOORED_MODULO", -1100, -100, relative, inputs["framecount"])
    current = math_node("FLOOR", -900, -100, local)
    fraction = math_node("FRACT", -900, -570, local)
    next_frame = math_node("ADD", -700, -340, current, 1.0)
    following = math_node("MODULO", -500, -340, next_frame, inputs["framecount"])

    def sample(frame, y, label):
        # VAT_UV 已指向该顶点所在折行的首帧像素中心, 帧号只改变 V 分量
        shift = math_node("DIVIDE", -300, y, frame, inputs["resY"])
        delta = node("ShaderNodeCombineXYZ", -100, y)
        link(shift, delta.inputs["Y"])
        uv = node("ShaderNodeVectorMath", 100, y)
        uv.operation = "SUBTRACT"
        link(inputs["UV"], uv.inputs[0])
        link(delta.outputs["Vector"], uv.inputs[1])
        texture = node("GeometryNodeImageTexture", 310, y, label)
        texture.interpolation = "Closest"
        texture.extension = "EXTEND"
        link(inputs["Image"], texture.inputs["Image"])
        link(uv.outputs["Vector"], texture.inputs["Vector"])
        return texture.outputs["Color"]

    # 两个整数采样点分别取模, 循环处不能让纹理线性过滤跨进相邻折行或法线区
    first = sample(current, 130, "当前帧")
    second = sample(following, -340, "下一帧")
    mix = node("ShaderNodeMix", 540, -330, "子帧插值")
    mix.data_type = "VECTOR"
    link(fraction, mix.inputs["Factor"])
    link(first, mix.inputs["A"])
    link(second, mix.inputs["B"])
    # 整帧只需求值第一条采样路径
    has_fraction = math_node("GREATER_THAN", -680, -570, fraction, 0.0)
    switch = node("GeometryNodeSwitch", 750, 100)
    switch.input_type = "VECTOR"
    link(has_fraction, switch.inputs["Switch"])
    link(first, switch.inputs["False"])
    link(mix.outputs["Result"], switch.inputs["True"])

    # 各轴各自解码, 不钳制负数和大于 1 的 EXR32 原始位移
    remap = node("ShaderNodeMapRange", 980, 120, "还原局部位移")
    remap.data_type = "FLOAT_VECTOR"
    remap.clamp = False
    link(switch.outputs["Output"], remap.inputs["Vector"])
    bounds = node("NodeGroupInput", 290, 780).outputs
    for suffix, target, y in (("min", "To Min", 750), ("max", "To Max", 500)):
        vector = node("ShaderNodeCombineXYZ", 550, y, target)
        for axis in "xyz":
            link(bounds[f"{axis}_{suffix}"], vector.inputs[axis.upper()])
        link(vector.outputs["Vector"], remap.inputs[target])
    position = node("GeometryNodeSetPosition", 1210, 440)
    link(inputs["Geometry"], position.inputs["Geometry"])
    link(remap.outputs["Vector"], position.inputs["Offset"])
    output = node("NodeGroupOutput", 1430, 440)
    link(position.outputs["Geometry"], output.inputs["Geometry"])


def _compatible_decoder(group):
    """旧工程可含同名自定义组, 无本插件标记或接口已失效时单独新建"""
    if not (
        group
        and group.library is None
        and group.bl_idname == "GeometryNodeTree"
        and group.get("_openvat_decoder") == _DECODER_VERSION
        and group.is_modifier
        and len(group.nodes) == group.get("_openvat_nodes")
        and len(group.links) == group.get("_openvat_links")
    ):
        return False
    sockets = {
        s.identifier: (s.name, s.socket_type, s.in_out)
        for s in group.interface.items_tree
        if s.item_type == "SOCKET"
    }
    return (
        sockets == _DECODER_SCHEMA
        and group.interface.items_tree["UV"].default_attribute_name == "VAT_UV"
    )


def ensure_preview_decoder():
    """返回 (解码器, 本次是否新建), 使用当前文件的数据块缓存而不跨文件持有 RNA 引用"""
    groups = bpy.data.node_groups
    group = groups.get(PREVIEW_DECODER_NAME)
    if _compatible_decoder(group):
        return group, False
    # 同名冲突时 Blender 会分配 .001 等后缀, 后续烘焙仍应找到插件自己的组
    for candidate in groups:
        if candidate.name.startswith(PREVIEW_DECODER_NAME + ".") and _compatible_decoder(candidate):
            return candidate, False
    group = groups.new(PREVIEW_DECODER_NAME, "GeometryNodeTree")
    try:
        _build_preview_decoder(group)
        group["_openvat_nodes"] = len(group.nodes)
        group["_openvat_links"] = len(group.links)
        group["_openvat_decoder"] = _DECODER_VERSION
    except BaseException:
        groups.remove(group)
        raise
    return group, True


def set_modifier_input(modifier, socket_id, value, is_attribute_name=False):
    """以兼容 Blender 4.x 与 5.x 的方式写入 Geometry Nodes 修改器输入接口

    modifier 目标 NodesModifier 实例
    socket_id 节点组输入接口内部标识符, 例如 "Socket_2"
    value 要写入的标量、对象引用或属性名字符串
    is_attribute_name 为 True 时写入属性名绑定而非直接数值
    """
    # Blender 5.x 将修改器输入重构为嵌套强类型 properties.inputs, 不再支持扁平 ID 属性索引
    if hasattr(modifier, "properties") and hasattr(modifier.properties, "inputs"):
        socket = getattr(modifier.properties.inputs, socket_id)
        if is_attribute_name:
            socket.attribute_name = value
        else:
            socket.value = value
    else:
        key = f"{socket_id}_attribute_name" if is_attribute_name else socket_id
        modifier[key] = value


def get_evaluated_mesh(eval_obj, expected_verts=None):
    """优先返回零深拷贝的 eval_obj.data, 必要时回退为 to_mesh()

    eval_obj 依赖图求值后的对象
    expected_verts 可选的预期顶点数, 传入时用于校验顶点数一致
    返回 (Mesh 对象, 是否需要调用 eval_obj.to_mesh_clear())
    """
    data = eval_obj.data
    if isinstance(data, bpy.types.Mesh) and (
        expected_verts is None or len(data.vertices) == expected_verts
    ):
        return data, False
    return eval_obj.to_mesh(), True


def read_point_float_attribute(mesh, attribute_name, *, out=None):
    """通过 foreach_get 读取与求值网格顶点一一对应的标量浮点属性

    mesh 求值后的 Blender Mesh 数据块
    attribute_name 标量浮点属性名称
    out 可复用的连续 float32 单通道缓冲
    返回 shape=(N,) 的 float32 数组, 缺失、类型或长度不符、空网格返回 None
    """
    attr = mesh.attributes.get(attribute_name)
    if attr is None or attr.domain != "POINT" or attr.data_type != "FLOAT":
        return None
    count = len(mesh.vertices)
    if not count or len(attr.data) != count:
        return None
    if out is None:
        out = np.empty(count, dtype=np.float32)
    attr.data.foreach_get("value", out)
    return out


def clean_mesh_data(obj):
    """清理导出代理网格上的顶点色属性、形态键与顶点组, 源模型不受影响

    obj 待清理的导出代理网格物体
    """
    if not obj or obj.type != "MESH":
        return
    # 直接使用 obj.data, 避免链接外部库存在同名 Mesh 时按名称查找命中错误数据块
    mesh = obj.data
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
    eval_mesh, needs_clear = get_evaluated_mesh(eval_obj)
    try:
        return [
            (attr.name, attr.name, "")
            for attr in eval_mesh.attributes
            if attr.domain == "POINT" and attr.data_type == "FLOAT"
        ]
    finally:
        if needs_clear:
            eval_obj.to_mesh_clear()
