# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: restructured as openvat_extended)

"""OpenVAT 顶点动画贴图编码与预览插件"""

import bpy

from . import props, operators, panels

classes = []
classes.extend(props.classes)
classes.extend(panels.classes)
classes.extend(operators.classes)

def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.vat_settings = bpy.props.PointerProperty(type=props.VATSettings)
    bpy.types.Scene.vat_anim_data = bpy.props.CollectionProperty(type=props.VATAnimEntry)
    bpy.types.Scene.vat_anim_index = bpy.props.IntProperty(default=0)

def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    if hasattr(bpy.types.Scene, "vat_settings"):
        del bpy.types.Scene.vat_settings
    if hasattr(bpy.types.Scene, "vat_anim_data"):
        del bpy.types.Scene.vat_anim_data
    if hasattr(bpy.types.Scene, "vat_anim_index"):
        del bpy.types.Scene.vat_anim_index


if __name__ == "__main__":
    register()