# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""翻译目录加载器 - 读取语言 JSON 并合并为 Blender 翻译字典, 不依赖 bpy

语言文件格式: {"locale": 语言, "interface": {英文: 译文}, "tooltips": {英文: 译文}}
interface 注册到插件独立上下文, tooltips 注册到 Blender 默认上下文 "*"
"""

import json
from collections import Counter
from pathlib import Path
from string import Formatter

# Blender 查找悬停提示与全局侧栏名称时使用的默认上下文
DEFAULT_CONTEXT = "*"


def format_fields(message):
    """统计消息里的格式化占位符, 保证译文与原文占位符完全一致

    message 含 {name} 形式占位符的消息字符串
    返回 Counter, 键为 (字段名, 格式说明, 转换符), 值为出现次数
    """
    # field 为 None 表示纯文本字面量, 只收集真正的格式化占位符
    return Counter(
        (field, spec, conversion)
        for _text, field, spec, conversion in Formatter().parse(message)
        if field is not None
    )


def read_catalog(path):
    """读取并校验单个语言 JSON 文件的顶层结构

    path 语言 JSON 文件路径
    返回 (locale, interface_dict, tooltips_dict), 结构不合法时抛 ValueError
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    # 顶层必须是包含字符串 locale 字段的 JSON 对象
    if not isinstance(data, dict) or not isinstance(data.get("locale"), str):
        raise ValueError("expected an object with a string 'locale'")
    # 缺失 interface 或 tooltips 时按空字典处理, 类型非对象才判为损坏
    sections = [data.get(name, {}) for name in ("interface", "tooltips")]
    if not all(isinstance(section, dict) for section in sections):
        raise ValueError("'interface' and 'tooltips' must be objects")
    return data["locale"], *sections


def usable(source, translated):
    """校验单条译文是否可安全注册到翻译表

    source 英文原文
    translated 目标语言译文
    返回 两者均为字符串、译文非空且占位符一致时为 True
    """
    try:
        return (
            isinstance(source, str)
            and isinstance(translated, str)
            and bool(translated)
            and format_fields(source) == format_fields(translated)
        )
    except ValueError:
        # 花括号不成对时 Formatter 会抛出 ValueError, 跳过该条目以免运行期 format 崩溃
        return False


def build_translations(modules):
    """合并一个或多个语言目录, 损坏文件与非法条目仅告警跳过并回退英文

    modules (翻译上下文, 语言目录路径) 二元组序列
    返回 {locale: {(上下文, 英文原文): 译文}}
    """
    result = {}
    for context, directory in modules:
        # 排序遍历文件, 确保同语言多文件合并顺序与操作系统无关
        for path in sorted(Path(directory).glob("*.json")):
            try:
                locale, interface, tooltips = read_catalog(path)
            except (OSError, ValueError) as error:
                # 单个坏文件不能阻断整个插件启动, 打印日志后回退英文
                print(f"OpenVAT: skipped translation file {path}: {error}")
                continue
            table = result.setdefault(locale, {})
            # interface 归属本插件上下文, tooltips 归属默认上下文 "*" 供悬停提示查找
            for target, section in ((context, interface), (DEFAULT_CONTEXT, tooltips)):
                for source, translated in section.items():
                    if usable(source, translated):
                        table[target, source] = translated
                    else:
                        print(f"OpenVAT: skipped translation {source!r} in {path}")
    return result
