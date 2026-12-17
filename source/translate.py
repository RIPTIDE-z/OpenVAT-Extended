# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""译文取词 - 界面文案与报告消息的统一翻译入口"""

from pathlib import Path

import bpy

# 插件统一的 Blender 翻译上下文
CONTEXT = "OpenVAT"
# 3D 视图侧栏标签页名称
SIDEBAR_CATEGORY = "OpenVAT"
# 语言 JSON 文件所在目录
LOCALES_DIR = Path(__file__).resolve().parent / "locales"


def tr(message, /, **values):
    """按插件上下文取界面译文, 再填入格式化参数

    message 英文原文, 占位符由原文定义
    values 用于替换占位符的关键字参数
    返回 译文字符串, 无匹配译文时返回填好参数的英文原文
    """
    # 先查词再 format, 允许中文译文按语序自由重排占位符
    translated = bpy.app.translations.pgettext_iface(message, CONTEXT)
    return translated.format(**values) if values else translated


def tr_report(message, /, **values):
    """按插件上下文取算子报告译文, 遵守 Blender 独立的报告翻译开关

    message 英文原文, 占位符由原文定义
    values 用于替换占位符的关键字参数
    返回 译文字符串, 关闭报告翻译或无译文时返回填好参数的英文原文
    """
    # 使用 pgettext_rpt 而非 pgettext_iface, 以便用户单独关闭"翻译报告"时保留英文日志
    translated = bpy.app.translations.pgettext_rpt(message, CONTEXT)
    return translated.format(**values) if values else translated
