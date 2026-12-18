"""安装验证 - 由 install.bat 在 Blender 后台调用, 判定扩展是否按刚打出的包完整安装并成功启用

Blender 自带的 extension install-file 出错时只打印信息, 退出码仍为 0, 所以安装结果由这里判定:
    1. 包里的每个文件都已安装且逐字节一致, 安装目录里没有包外的陈旧文件
    2. 扩展在偏好设置里已启用, 且实际生效的场景属性和算子归属于本扩展
运行方式:
    <Blender 可执行文件> -b --python-exit-code 1 --python scripts/install_verify.py -- <扩展包>
输出:
    每项检查一行 [PASS] 或 [FAIL], 任一项失败时以非零退出码结束
"""

import sys
import tomllib
import zipfile
from pathlib import Path

import addon_utils
import bpy

# 运行时生成的缓存目录, 不属于扩展包内容, 比对多余文件时需排除
CACHE_PARTS = frozenset({"__pycache__"})


def check(label, condition, detail=""):
    """打印单项校验结果并实时刷新输出缓冲

    label 检查项名称
    condition 是否通过
    detail 失败或补充说明信息
    返回 condition 本身, 方便调用方汇总判断
    """
    print(
        f"[{'PASS' if condition else 'FAIL'}] {label}{f' | {detail}' if detail else ''}",
        flush=True,
    )
    return condition


def _same(archive, root, name):
    """判断安装目录中的单个文件是否与 zip 包内对应文件逐字节一致

    archive 已打开的扩展 ZipFile 对象
    root 扩展安装根目录 Path
    name 包内相对路径字符串
    返回 内容完全一致为 True, 缺失或读取失败为 False
    """
    try:
        return (root / name).read_bytes() == archive.read(name)
    except OSError:
        return False


def compare_files(archive, root):
    """比对扩展包与目标安装目录的文件集合

    archive 已打开的扩展 ZipFile 对象
    root 扩展安装根目录 Path
    返回 (缺失或内容不一致的文件列表, 安装目录中残留的包外文件列表)
    """
    # 过滤目录条目, 只收集包内真实文件路径
    packaged = {name for name in archive.namelist() if not name.endswith("/")}
    different = sorted(name for name in packaged if not _same(archive, root, name))
    # 扫描安装目录并排除 __pycache__, 检测旧版本残留的孤儿文件
    installed = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and not CACHE_PARTS & set(path.parts)
    }
    return different, sorted(installed - packaged)


def _owns_operator(cls):
    """从当前生效的算子反查注册类, 不能只判断 bpy.ops 是否返回代理"""
    category, name = cls.bl_idname.split(".")
    try:
        rna = getattr(getattr(bpy.ops, category), name).get_rna_type()
    except (AttributeError, KeyError, RuntimeError):
        return False
    return (
        cls.is_registered and bpy.types.Operator.bl_rna_get_subclass_py(rna.identifier, None) is cls
    )


def registration_errors(module):
    """只检查已加载模块, 避免导入或重新注册掩盖安装时的失败"""
    extension = sys.modules.get(module)
    props = sys.modules.get(f"{module}.ui.props")
    operators = sys.modules.get(f"{module}.ui.operators")
    if not extension or not props or not operators:
        return [f"{module} UI modules not loaded"]

    # 类型相同的外部 IntProperty 也可能覆盖索引, 所以同时核对注册时的属性对象
    scene = bpy.types.Scene
    owned = getattr(extension, "_registered_properties", {})
    errors = []
    for name, kind, cls in (
        ("vat_settings", "POINTER", props.VATSettings),
        ("vat_anim_data", "COLLECTION", props.VATAnimEntry),
        ("vat_anim_index", "INT", None),
    ):
        prop = scene.bl_rna.properties.get(name)
        if (
            prop is None
            or prop.type != kind
            or name not in owned
            or getattr(scene, name, None) is not owned[name]
            or (cls is not None and (not cls.is_registered or prop.fixed_type != cls.bl_rna))
        ):
            errors.append(f"Scene.{name}")
    errors.extend(cls.bl_idname for cls in operators.classes if not _owns_operator(cls))
    return errors


def main():
    """解析命令行传入的扩展包路径, 依次校验文件内容与扩展启用注册状态"""
    # 取 Blender 命令行 "--" 之后的第一个脚本参数作为扩展 zip 路径
    package = Path(sys.argv[sys.argv.index("--") + 1])
    with zipfile.ZipFile(package) as archive:
        manifest = tomllib.loads(archive.read("blender_manifest.toml").decode("utf-8"))
        extension_id = manifest["id"]
        root = Path(bpy.utils.user_resource("EXTENSIONS", path=f"user_default/{extension_id}"))
        different, extra = compare_files(archive, root)

    # 通过 addon_utils.check 确认扩展在当前 Blender 配置中处于已启用且已加载状态
    module = f"bl_ext.user_default.{extension_id}"
    enabled, loaded = addon_utils.check(module)
    errors = registration_errors(module)
    results = [
        check("installed files match the package", not different, ", ".join(different[:5])),
        check("no stale files left in the install", not extra, ", ".join(extra[:5])),
        check("extension is enabled and registered", enabled and loaded, module),
        check(
            "scene properties and operators belong to the extension", not errors, ", ".join(errors)
        ),
    ]
    print(f"Installed {extension_id} {manifest['version']} at {root}", flush=True)
    if not all(results):
        sys.exit(1)


if __name__ == "__main__":
    main()
