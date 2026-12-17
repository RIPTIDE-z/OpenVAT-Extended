"""语言文件与纯 Python 翻译加载器单元测试 - 脱离 Blender 运行

测试目的:
    1. 运行期加载器容错: 损坏文件与非法占位符条目被安全跳过, 正常条目正确合并
    2. 语言文件结构: 无重复键, 仅含 locale/interface/tooltips, 译文非空且占位符一致
    3. 源码覆盖与写法规范: 所有可见 UI 标签/提示均有译文, 带 bl_label 的类必带 bl_description

运行方式 (仓库根目录):
    uv run pytest tests/unit/test_locales.py
"""

import ast
import json
import logging
from pathlib import Path

from source.localization import (
    DEFAULT_CONTEXT,
    build_translations,
    format_fields,
    read_catalog,
    usable,
)

LOG = logging.getLogger(__name__)
SOURCE = Path(__file__).resolve().parents[2] / "source"
LOCALES = SOURCE / "locales"
# 遗留未在 UI 展示的属性名, 不强制要求出现在界面翻译表中
LEGACY_HIDDEN_PROPS = frozenset(
    {
        "Use Custom Proxy",
        "Custom Vector (RGB)",
        "Custom Float (A)",
        "Force 0-1 Range",
        "Bake World Transform",
    }
)


def _literal_str(node):
    """提取 AST 常量字符串节点的值, 非字符串返回 None

    node AST 表达式节点
    返回 字符串值或 None
    """
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _collect_class_strings(node, filename, interface, tooltips, violations):
    """收集类定义上的 bl_label 与 bl_description 并校验成对出现"""
    assigns = {
        target.id: _literal_str(item.value)
        for item in node.body
        if isinstance(item, ast.Assign)
        for target in item.targets
        if isinstance(target, ast.Name)
    }
    if assigns.get("bl_label"):
        interface.add(assigns["bl_label"])
        if not assigns.get("bl_description"):
            violations.append(f"{filename}:{node.lineno} {node.name} 缺少 bl_description")
    if assigns.get("bl_description"):
        tooltips.add(assigns["bl_description"])


def _collect_call_strings(node, interface, tooltips):
    """收集属性声明、枚举项与界面绘制调用中的字面量文案与悬停说明"""
    kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg}
    translate_flag = kw_map.get("translate")
    is_untranslated = isinstance(translate_flag, ast.Constant) and translate_flag.value is False

    desc = _literal_str(kw_map.get("description"))
    if desc:
        tooltips.add(desc)

    text_val = _literal_str(kw_map.get("text"))
    if text_val and not is_untranslated:
        interface.add(text_val)

    func = node.func
    func_name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if func_name.endswith("Property"):
        prop_name = _literal_str(kw_map.get("name"))
        if prop_name and prop_name not in LEGACY_HIDDEN_PROPS:
            interface.add(prop_name)
    if func_name == "EnumProperty" and isinstance(kw_map.get("items"), ast.List):
        for elt in kw_map["items"].elts:
            if isinstance(elt, ast.Tuple) and len(elt.elts) >= 3:
                lbl = _literal_str(elt.elts[1])
                tip = _literal_str(elt.elts[2])
                if lbl:
                    interface.add(lbl)
                if tip:
                    tooltips.add(tip)


def _extract_ui_strings():
    """静态扫描 props.py、panels.py、operators.py 提取全部 UI 文案与写法违规项

    返回 (interface 集合, tooltips 集合, 违规描述列表)
    """
    interface = set()
    tooltips = set()
    violations = []

    for filename in ("props.py", "panels.py", "operators.py"):
        path = SOURCE / filename
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                _collect_class_strings(node, filename, interface, tooltips, violations)
            elif isinstance(node, ast.Call):
                _collect_call_strings(node, interface, tooltips)

    return interface, tooltips, violations


def _load_json_checking_duplicates(path):
    """读取 JSON 文件并同步收集重复键列表"""
    duplicates = []

    def _reject_dups(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                duplicates.append(key)
            obj[key] = value
        return obj

    raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_reject_dups)
    return raw, duplicates


def test_loader_skips_bad_files_and_bad_entries(tmp_path):
    """验证翻译加载器能够安全跳过坏文件、缺键文件与占位符不匹配的条目

    tmp_path pytest 提供的临时目录
    """
    LOG.info("验证 localization.build_translations 的容错加载与上下文分流")
    # 写入一个合法文件与一个损坏 JSON 文件
    good = tmp_path / "zh_HANS.json"
    good.write_text(
        json.dumps(
            {
                "locale": "zh_HANS",
                "interface": {
                    "Hello {name}": "你好 {name}",
                    "Bad {count}": "缺少占位符",
                    "Empty": "",
                },
                "tooltips": {
                    "Hover tip": "悬停说明",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (tmp_path / "broken.json").write_text("{not valid json", encoding="utf-8")

    table = build_translations([("OpenVAT", tmp_path)])
    assert "zh_HANS" in table
    zh = table["zh_HANS"]
    # 合法 interface 进入插件上下文, 合法 tooltip 进入默认上下文 "*"
    assert zh["OpenVAT", "Hello {name}"] == "你好 {name}"
    assert zh[DEFAULT_CONTEXT, "Hover tip"] == "悬停说明"
    # 占位符不匹配与空译文必须被丢弃
    assert ("OpenVAT", "Bad {count}") not in zh
    assert ("OpenVAT", "Empty") not in zh


def test_format_fields_and_usable_validation():
    """验证占位符统计与 usable() 对顺序调换、格式不匹配和非法花括号的判定"""
    assert format_fields("{a} -> {b:.2f}") == format_fields("{b:.2f} <- {a}")
    assert usable("Total {count} items", "共 {count} 项")
    assert not usable("Total {count} items", "共 {num} 项")
    assert not usable("Broken {brace", "坏括号 {brace")


def test_catalog_structure_no_duplicates_and_usable():
    """校验 source/locales 下每个语言 JSON 文件结构合法、无重复键且条目全部可用"""
    files = sorted(LOCALES.glob("*.json"))
    assert files, "source/locales 下至少应存在一个语言文件"

    for path in files:
        LOG.info("校验语言文件结构: %s", path.name)
        raw, duplicates = _load_json_checking_duplicates(path)
        assert not duplicates, f"{path.name} 存在重复键: {duplicates}"
        assert set(raw.keys()) <= {"locale", "interface", "tooltips"}
        assert raw["locale"] == path.stem

        locale, interface, tooltips = read_catalog(path)
        assert locale == path.stem
        bad_iface = [k for k, v in interface.items() if not usable(k, v)]
        bad_tips = [k for k, v in tooltips.items() if not usable(k, v)]
        assert not bad_iface, f"{path.name} 存在非法 interface 译文: {bad_iface}"
        assert not bad_tips, f"{path.name} 存在非法 tooltips 译文: {bad_tips}"


def test_zh_hans_covers_all_ui_strings():
    """校验 zh_HANS.json 完整覆盖源码中的所有可见 UI 标签、悬停说明与类写法规范"""
    LOG.info("扫描源码 UI 字符串并核对 zh_HANS.json 覆盖率")
    interface_used, tooltips_used, violations = _extract_ui_strings()
    assert not violations, f"UI 写法违规: {violations}"

    _locale, iface_cat, tip_cat = read_catalog(LOCALES / "zh_HANS.json")
    missing_iface = sorted(interface_used - set(iface_cat.keys()))
    missing_tips = sorted(tooltips_used - set(tip_cat.keys()))
    assert not missing_iface, f"zh_HANS.json 缺少 interface 译文: {missing_iface}"
    assert not missing_tips, f"zh_HANS.json 缺少 tooltips 译文: {missing_tips}"
