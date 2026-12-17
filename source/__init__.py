# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: restructured as openvat_extended)

"""OpenVAT 顶点动画贴图编码与预览插件 - 扩展入口, 延迟导入 bpy 依赖以便纯 Python 单元测试"""


def _collect_classes():
    """收集需要注册到 Blender 的全部 RNA 类, 按属性组、面板、算子顺序排列

    返回 按注册顺序排列的 RNA 类列表
    """
    from . import operators, panels, props

    return [*props.classes, *panels.classes, *operators.classes]


def _build_translations():
    """构建插件翻译字典, 并将侧栏分类名同步注册到默认上下文

    返回 符合 bpy.app.translations.register 格式的 {locale: {(context, msgid): text}} 字典
    """
    from .localization import DEFAULT_CONTEXT, build_translations
    from .translate import CONTEXT, LOCALES_DIR, SIDEBAR_CATEGORY

    translations = build_translations([(CONTEXT, LOCALES_DIR)])
    # Blender 绘制 3D 视图侧栏标签时在默认上下文 "*" 中查词, 需额外镜像一份侧栏名称
    for table in translations.values():
        if (CONTEXT, SIDEBAR_CATEGORY) in table:
            table[DEFAULT_CONTEXT, SIDEBAR_CATEGORY] = table[CONTEXT, SIDEBAR_CATEGORY]
    return translations


def register():
    """注册翻译表、RNA 类与场景属性, 任一步失败时逆序回滚以免残留半注册状态"""
    # 延迟导入 bpy 与插件子模块: 单元测试导入纯 Python 子模块时不会连带要求 bpy 环境
    import bpy

    from . import props

    classes = _collect_classes()
    translations = _build_translations()
    registered_translations = False
    registered_classes = []
    try:
        # 先注册翻译表, 确保后续注册类与属性时界面立即生效
        bpy.app.translations.register(__package__, translations)
        registered_translations = True

        # 逐个注册属性组、面板与算子类, 并记录成功列表供异常回滚
        for cls in classes:
            bpy.utils.register_class(cls)
            registered_classes.append(cls)

        # 将插件配置与动画片段列表挂载到 Scene, 随 .blend 场景一并保存
        bpy.types.Scene.vat_settings = bpy.props.PointerProperty(type=props.VATSettings)
        bpy.types.Scene.vat_anim_data = bpy.props.CollectionProperty(type=props.VATAnimEntry)
        bpy.types.Scene.vat_anim_index = bpy.props.IntProperty(default=0)
    except Exception:
        # 任一步抛错时按注册逆序清理已写入的场景属性、类与翻译表
        for attr in ("vat_anim_index", "vat_anim_data", "vat_settings"):
            if hasattr(bpy.types.Scene, attr):
                delattr(bpy.types.Scene, attr)
        for cls in reversed(registered_classes):
            bpy.utils.unregister_class(cls)
        if registered_translations:
            bpy.app.translations.unregister(__package__)
        raise


def unregister():
    """按注册逆序注销场景属性、RNA 类与翻译表"""
    import bpy

    classes = _collect_classes()
    # 使用 hasattr 防护, 避免重复注销或外部异常导致 AttributeError
    for attr in ("vat_anim_index", "vat_anim_data", "vat_settings"):
        if hasattr(bpy.types.Scene, attr):
            delattr(bpy.types.Scene, attr)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    bpy.app.translations.unregister(__package__)


if __name__ == "__main__":
    register()
