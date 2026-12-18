# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: moved to source/ui/props.py with self-contained enum cache)

"""插件场景属性、动画片段元数据与自定义属性下拉缓存定义"""

import bpy

from .translate import CONTEXT

# 自定义浮点属性下拉菜单的模块级缓存, 防止 Blender 枚举回调引用临时列表引起悬空指针
_ENUM_CACHE = {
    "1": [("NONE", "None", "")],
    "2": [("NONE", "None", "")],
    "3": [("NONE", "None", "")],
}


def set_custom_attr_items(items):
    """刷新三个自定义属性槽位的下拉菜单缓存

    items EnumProperty 所需的 (identifier, name, description) 元组列表
    """
    normalized = list(items) if items else [("NONE", "None", "")]
    if normalized[0][0] != "NONE":
        normalized.insert(0, ("NONE", "None", ""))
    _ENUM_CACHE["1"] = list(normalized)
    _ENUM_CACHE["2"] = list(normalized)
    _ENUM_CACHE["3"] = list(normalized)


def make_dynamic_enum(idname):
    """生成自定义浮点属性下拉菜单的动态项回调

    idname 通道缓存键, 取值 "1"、"2"、"3" 对应 R/G/B 三个自定义属性槽位
    返回 符合 Blender EnumProperty items 签名要求的回调函数
    """

    def callback(_self, _context):
        """从模块缓存读取浮点属性枚举项, 确保首项始终包含 NONE 占位"""
        base = _ENUM_CACHE.get(idname, [])
        if not base or base[0][0] != "NONE":
            base.insert(0, ("NONE", "None", ""))
        return base

    return callback


class VATAnimEntry(bpy.types.PropertyGroup):
    """导出 JSON 中单条动画片段的帧范围与播放元数据"""

    # 动画片段名称, 写入 remap_info.json 的 animations 键名
    name: bpy.props.StringProperty(
        name="Name",
        description="Clip name written into the exported JSON metadata",
        default="Anim",
        translation_context=CONTEXT,
    )
    # 片段在场景时间轴上的全局起始帧
    start_frame: bpy.props.IntProperty(
        name="Start Frame",
        description="Global start frame of this animation clip",
        default=1,
        translation_context=CONTEXT,
    )
    # 片段在场景时间轴上的全局结束帧
    end_frame: bpy.props.IntProperty(
        name="End Frame",
        description="Global end frame of this animation clip",
        default=30,
        translation_context=CONTEXT,
    )
    # 保留场景帧率基数带来的小数, 兼容 23.976 等非整数帧率
    framerate: bpy.props.FloatProperty(
        name="Framerate",
        description="Playback framerate metadata for this animation clip",
        default=30.0,
        min=0.000001,
        precision=6,
        translation_context=CONTEXT,
    )
    # 标记片段在目标引擎中是否循环播放
    looping: bpy.props.BoolProperty(
        name="Looping",
        description="Whether this animation clip loops during playback",
        default=True,
        translation_context=CONTEXT,
    )


class VATSettings(bpy.types.PropertyGroup):
    """场景级 OpenVAT 编码、代理网格与导出输出配置"""

    # 目标编码协议: OpenVAT 通用格式或 UE4/UE5 Houdini VAT 3.0 SBD 协议
    vat_protocol: bpy.props.EnumProperty(
        name="Protocol",
        description="Select target VAT encoding protocol and coordinate convention",
        items=[
            (
                "openvat",
                "OpenVAT (Standard)",
                "OpenVAT with remap_info.json and Blender preview for standard displacement only",
            ),
            (
                "ue_vat3_sbd",
                "UE4/UE5 VAT 3.0 (Soft Body)",
                "SideFX Houdini VAT 3.0 Soft Body Deformation format for UE4/UE5 "
                "MF_VAT_SoftBodyDeformation",
            ),
        ],
        default="ue_vat3_sbd",
        translation_context=CONTEXT,
    )

    # UE VAT 3.0 SBD 法线模式: 默认四元数旋转贴图, 与当前项目母材质 M_SBD_VAT 默认开关完全对齐
    ue_normal_mode: bpy.props.EnumProperty(
        name="UE Normal Mode",
        description="Choose how normals or TBN rotations are encoded for UE4/UE5 VAT 3.0",
        items=[
            (
                "COMPRESSED_ALPHA",
                "Compressed Alpha (1 Texture)",
                "Pack 10-bit Lambert normals into Position.A for single-texture UE VAT 3.0 playback",
            ),
            (
                "QUATERNION",
                "Quaternion Rotation Map (2 Textures)",
                "Export separate *_rot RGBA quaternion texture supporting surface normal maps",
            ),
        ],
        default="QUATERNION",
        translation_context=CONTEXT,
    )

    # 只控制位移的厘米换算, 场景单位倍率在构造烘焙配置时统一计入
    ue_unit_scale: bpy.props.FloatProperty(
        name="UE Centimeters per Meter",
        description=(
            "UE displacement in centimeters per meter (default 100). Scene Unit Scale applies "
            "unless Unit System is None. FBX always uses 100 cm per meter"
        ),
        default=100.0,
        min=0.001,
        max=10000.0,
        translation_context=CONTEXT,
    )

    # 是否向导出的 FBX 静态网格写入 2 个隐藏角点三角形承载 LocalObjectBounds 元数据
    ue_embed_bounds_geo: bpy.props.BoolProperty(
        name="Embed Bounds Geometry",
        description=(
            "Append 2 hidden corner triangles carrying LocalObjectBounds metadata "
            "(no Legacy parameters required)"
        ),
        default=True,
        translation_context=CONTEXT,
    )

    # 将帧间插值开关写入 UE 材质预设
    ue_interframe_interpolation: bpy.props.BoolProperty(
        name="Interframe Interpolation",
        description=(
            "Enable Interframe Interpolation in exported UE VAT 3.0 material preset for smooth "
            "playback at lower baked framerates"
        ),
        default=True,
        translation_context=CONTEXT,
    )

    # 默认仍为 1024 定宽, 将 AUTO 追加到末尾以保留旧工程已存的枚举序号
    ue_layout_mode: bpy.props.EnumProperty(
        name="UE Texture Layout",
        description="Choose texture packing strategy for UE4/UE5 VAT 3.0",
        items=[
            (
                "CUSTOM_WIDTH",
                "CustomSize Fixed Width",
                "Use a maximum width (default 1024), exact height (frames x rows) "
                "and the _CustomSize filename tag",
            ),
            (
                "POT",
                "Power of Two (Multi-Row)",
                "Pack into 64-8192 Power-of-Two dimensions with automatic U/V padding",
            ),
            (
                "SINGLE_ROW",
                "Single Row (Width = Vertices)",
                "Width equals vertex count and height equals frame count",
            ),
            (
                "AUTO",
                "Auto (Fewest Pixels)",
                "Choose the UE layout with the fewest pixels among valid candidates",
            ),
        ],
        default="CUSTOM_WIDTH",
        translation_context=CONTEXT,
    )

    # UE 定宽 CustomSize 模式下的最大贴图宽度 (默认 1024, 与项目上线 Houdini VAT 3.0 资产一致)
    ue_target_width: bpy.props.EnumProperty(
        name="Max Texture Width",
        description="Maximum texture width in pixels for UE CustomSize fixed-width layout",
        items=[
            ("256", "256", "Maximum width of 256 pixels"),
            ("512", "512", "Maximum width of 512 pixels"),
            ("1024", "1024", "Maximum width of 1024 pixels (project default)"),
            ("2048", "2048", "Maximum width of 2048 pixels"),
            ("4096", "4096", "Maximum width of 4096 pixels"),
            ("8192", "8192", "Maximum width of 8192 pixels"),
        ],
        default="1024",
        translation_context=CONTEXT,
    )

    # 导出目录路径, 烘焙结果会写入该目录下的 <物体名>_vat 子文件夹
    vat_output_directory: bpy.props.StringProperty(
        name="Output Directory",
        description="Directory (folder) to save exported content",
        subtype="DIR_PATH",
        default="",
        translation_context=CONTEXT,
    )

    # 控制输出面板底部是否展开显示预估顶点数与分辨率详情
    show_encoding_info: bpy.props.BoolProperty(
        name="Encoding Details",
        description="Show encoding details based on your current settings",
        default=False,
        translation_context=CONTEXT,
    )

    # 自定义属性模式下编码到 R/G/B 通道的三个浮点顶点属性
    custom_attr_1: bpy.props.EnumProperty(
        name="Attribute 1",
        description="First scalar float attribute",
        items=make_dynamic_enum("1"),
        translation_context=CONTEXT,
    )
    custom_attr_2: bpy.props.EnumProperty(
        name="Attribute 2",
        description="Second scalar float attribute",
        items=make_dynamic_enum("2"),
        translation_context=CONTEXT,
    )
    custom_attr_3: bpy.props.EnumProperty(
        name="Attribute 3",
        description="Third scalar float attribute",
        items=make_dynamic_enum("3"),
        translation_context=CONTEXT,
    )

    # 编码空间: ORIGINAL 仅编码局部形变, RELATIVE 将物体世界变换一并烘入贴图
    vat_transform: bpy.props.EnumProperty(
        name="Transform Space",
        description="Interpret options for object transforms (world location of object)",
        items=[
            (
                "ORIGINAL",
                "Object",
                "Resulting mesh does not take object transforms into account, "
                "apply transforms on target object for best results",
            ),
            (
                "RELATIVE",
                "World",
                "Target object's world transforms are baked into VAT data, "
                "origin of VAT mesh is (0,0,0). Animated or current world transforms "
                "become deformation data",
            ),
        ],
        default="ORIGINAL",
        translation_context=CONTEXT,
    )

    # 静态代理网格 (位移差值参考基准) 的生成方式
    proxy_method: bpy.props.EnumProperty(
        name="Proxy Method (Mesh Basis)",
        description=(
            "Select whether the proxy is generated by the target "
            "(as the start frame or current frame), or use another object as the proxy"
        ),
        items=[
            (
                "START_FRAME",
                "Start Frame",
                "The target's deformation as it appears in the first encoded frame "
                "becomes the Proxy",
            ),
            (
                "CURRENT_FRAME",
                "Current Frame",
                "The target's deformation as it appears in the scene's current frame "
                "becomes the Proxy",
            ),
            (
                "SELECTED_OBJECT",
                "Selected Object",
                "A single selected object in scene may be chosen to be used as the proxy, "
                "valid only when Target and Proxy share exact vert/face count",
            ),
        ],
        default="START_FRAME",
        translation_context=CONTEXT,
    )

    # 烘焙结束后是否自动删除临时代理对象与孤立数据块
    vat_cleanup_enabled: bpy.props.BoolProperty(
        name="Perform Cleanup",
        description="Removes all generated data",
        default=True,
        translation_context=CONTEXT,
    )

    # 是否按硬边拆点以保留锐利顶点法线
    rip_edges: bpy.props.BoolProperty(
        name="Create Normal-Safe Edges",
        description=(
            "Splits the resulting mesh on all sharp edges to provide proper per-vertex "
            "normal data (does not affect face count, increases final mesh vertex count "
            "along identified edges). Target geometry (source) is unaffected"
        ),
        default=False,
        translation_context=CONTEXT,
    )

    # 编码数据类型: 标准位置/法线或三个自定义标量浮点属性
    encode_type: bpy.props.EnumProperty(
        name="Encoding Mode",
        description="Choose standard position/normal encoding or custom float attributes",
        items=[
            ("DEFAULT", "Standard (Position/Normal)", "Standard (Position/Normal)"),
            ("CUSTOM", "Custom Attributes (float[3])", "Choose custom attributes to encode to RGB"),
        ],
        default="DEFAULT",
        translation_context=CONTEXT,
    )

    # 是否随贴图一并导出带 VAT_UV 的静态代理网格文件
    export_mesh: bpy.props.BoolProperty(
        name="Include Mesh Export",
        description="Export proxy mesh alongside the VAT textures",
        default=True,
        translation_context=CONTEXT,
    )

    # 导出代理网格前是否移除顶点组、形态键与顶点色以减小体积
    clean_mesh: bpy.props.BoolProperty(
        name="Strip Data",
        description=(
            "Remove vertex groups, shape keys and vertex colors from the resulting model. "
            "Target geometry (source) is unaffected"
        ),
        default=True,
        translation_context=CONTEXT,
    )

    # 导出代理网格的目标文件格式
    mesh_format: bpy.props.EnumProperty(
        name="Mesh Format",
        description="Choose a format to export, always in Blender transform space (-Z Forward, Y Up)",
        items=[
            ("FBX", "FBX", "Export vat-compatible mesh as .fbx"),
            ("GLB", "glTF Binary", "Export vat-compatible mesh as .glb"),
            ("GLTF", "glTF Separate", "Export vat-compatible as .gltf + .bin + textures"),
        ],
        default="FBX",
        translation_context=CONTEXT,
    )

    # 烘焙目标来源: 单个活动物体或合并指定集合内全部网格
    encode_target: bpy.props.EnumProperty(
        name="Encode Target Type",
        description="Choose a target to encode",
        items=[
            ("ACTIVE_OBJECT", "Active Object", "Encode the active object's Animation to VAT"),
            (
                "COLLECTION_COMBINE",
                "Collection (combined)",
                "Encode all the objects in a specified collection, combined into a single object",
            ),
        ],
        default="ACTIVE_OBJECT",
        translation_context=CONTEXT,
    )

    # 输出 VAT 贴图的文件格式与位深
    image_format: bpy.props.EnumProperty(
        name="Image Format",
        description="Choose VAT texture format and bit depth",
        items=[
            ("PNG8", "PNG8", "PNG with 8 bit color-depth | RGB8"),
            ("PNG16", "PNG16", "PNG with 16 bit color-depth | RGB16"),
            (
                "EXR16",
                "EXR16",
                "Recommended | OpenEXR Float (half) in ZIP Codec with 16 bit color-depth "
                "| RGB16(half)",
            ),
            (
                "EXR32",
                "EXR32",
                "OpenEXR Float (full) uncompressed with 32 bit color-channels | RGBA32(full)",
            ),
        ],
        default="EXR16",
        translation_context=CONTEXT,
    )

    # 集合合并模式下指向的目标 Blender 集合
    vat_collection: bpy.props.PointerProperty(
        name="Target Collection",
        description="Reference to a Blender collection",
        type=bpy.types.Collection,
        translation_context=CONTEXT,
    )

    # 顶点法线存储策略: 不输出、与位置上下打包同图、或输出独立法线图
    vat_normal_encoding: bpy.props.EnumProperty(
        name="Normal Encoding",
        description="Choose how vertex normals are stored",
        items=[
            ("NONE", "None", "Only encode position data, do not export vertex normals data"),
            ("PACKED", "Packed", "Pack vertex normals into the same VAT as position"),
            ("SEPARATE", "Separate Map", "Use a separate texture output for vertex normals"),
        ],
        default="PACKED",
        translation_context=CONTEXT,
    )

    # OpenVAT 默认使用 2 的幂多行排布, 开启后每个顶点占一列
    use_single_row: bpy.props.BoolProperty(
        name="Use Single Row",
        description="Width of VAT in pixels becomes vertex count, height of VAT becomes frame count (exact)",
        default=False,
        translation_context=CONTEXT,
    )

    # 仅 OpenVAT 标准模式的 EXR32 可跳过归一化
    no_remap: bpy.props.BoolProperty(
        name="No Remap",
        description="Write raw displacement to OpenVAT EXR32 without normalization, with Blender preview",
        default=False,
        translation_context=CONTEXT,
    )


# 供扩展入口统一注册的属性组类列表
classes = [VATSettings, VATAnimEntry]
