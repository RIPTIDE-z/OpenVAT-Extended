# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: wired modular core/blender/ui architecture)

"""OpenVAT 顶点动画贴图编码与预览插件 - 扩展入口, 延迟导入 bpy 依赖以便纯 Python 单元测试"""

from contextlib import ExitStack

# 只在全部注册成功后保留清理栈和属性对象, 供注销及安装校验核对所有权
_registration = None
_registered_properties = {}


def _collect_classes():
    """收集需要注册到 Blender 的全部 RNA 类, 按属性组、面板、算子顺序排列

    返回 按注册顺序排列的 RNA 类列表
    """
    from .ui import operators, panels, props

    return [*props.classes, *panels.classes, *operators.classes]


def _build_translations():
    """构建插件翻译字典, 并将侧栏分类名同步注册到默认上下文

    返回 符合 bpy.app.translations.register 格式的 {locale: {(context, msgid): text}} 字典
    """
    from .core.localization import DEFAULT_CONTEXT, build_translations
    from .ui.translate import CONTEXT, LOCALES_DIR, SIDEBAR_CATEGORY

    translations = build_translations([(CONTEXT, LOCALES_DIR)])
    # Blender 绘制 3D 视图侧栏标签时在默认上下文 "*" 中查词, 需额外镜像一份侧栏名称
    for table in translations.values():
        if (CONTEXT, SIDEBAR_CATEGORY) in table:
            table[DEFAULT_CONTEXT, SIDEBAR_CATEGORY] = table[CONTEXT, SIDEBAR_CATEGORY]
    return translations


def _check_conflicts(classes, properties):
    """Blender 会直接替换同标识的算子和面板, 必须在注册任何类之前排查冲突"""
    import bpy

    scene = bpy.types.Scene
    for name in properties:
        if hasattr(scene, name) or name in scene.bl_rna.properties:
            raise RuntimeError(f"OpenVAT: Scene.{name} 已存在, 请先禁用冲突的扩展")
    for cls in classes:
        identifier = getattr(cls, "bl_idname", cls.__name__)
        if issubclass(cls, bpy.types.Operator):
            # bpy.ops 对不存在的名称也会返回代理, 须查询实际注册的算子列表
            category, name = identifier.split(".")
            occupied = name in dir(getattr(bpy.ops, category))
        else:
            # PropertyGroup 不一定暴露在 bpy.types 的同名属性下
            occupied = cls.__base__.bl_rna_get_subclass_py(identifier, None) is not None
        if occupied or cls.is_registered:
            raise RuntimeError(f"OpenVAT: RNA {identifier} 已注册, 请先禁用冲突的扩展")


def _remove_class(cls, identifier):
    """其他扩展可能已接管同名类, 仅注销本次实际注册的类"""
    import bpy

    if cls.is_registered and cls.__base__.bl_rna_get_subclass_py(identifier, None) is cls:
        bpy.utils.unregister_class(cls)


def _remove_property(scene, name, prop):
    """同名属性重建时底层地址可能复用, 按 Python 属性对象身份判断归属"""
    if getattr(scene, name, None) is prop:
        delattr(scene, name)


def register():
    """注册翻译、RNA 类与场景属性, 失败时只逆序撤销本次成功创建的项"""
    global _registration, _registered_properties
    if _registration is not None:
        raise RuntimeError("OpenVAT 已注册, 请勿重复注册")

    # 延迟导入 bpy 与插件子模块, 保留纯 Python 单元测试入口
    import bpy

    from .ui import props

    classes = _collect_classes()
    properties = {
        "vat_settings": bpy.props.PointerProperty(type=props.VATSettings),
        "vat_anim_data": bpy.props.CollectionProperty(type=props.VATAnimEntry),
        "vat_anim_index": bpy.props.IntProperty(default=0),
    }
    _check_conflicts(classes, properties)
    with ExitStack() as rollback:
        bpy.app.translations.register(__package__, _build_translations())
        rollback.callback(bpy.app.translations.unregister, __package__)

        for cls in classes:
            bpy.utils.register_class(cls)
            rollback.callback(_remove_class, cls, cls.bl_rna.identifier)

        for name, prop in properties.items():
            setattr(bpy.types.Scene, name, prop)
            rollback.callback(_remove_property, bpy.types.Scene, name, prop)
        _registration = rollback.pop_all()
        _registered_properties = properties


def unregister():
    """未注册或已经回滚时无需清理, 禁止按固定名称删除其他扩展的 RNA"""
    global _registration
    if _registration is not None:
        try:
            _registration.close()
        finally:
            _registration = None
            _registered_properties.clear()


if __name__ == "__main__":
    register()
