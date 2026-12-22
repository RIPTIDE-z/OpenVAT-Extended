"""独立 UE4/UE5 VAT 3.0 SBD 参数化导入与入库验收脚本 (零 Blender/GPL 依赖, 仅消费 *.vat.json)

典型用法 (在 Unreal Engine Python 环境中):
    import sys
    sys.path.insert(0, r"F:/Blender/openvat/scripts")
    import ue_import_vat

    report = ue_import_vat.import_vat_asset(
        vat_json_path=r"F:/Exports/Glass_vat/Glass.vat.json",
        dest_content_folder="/Game/VFX/VAT/Glass",
        parent_material_path="/Game/ArtResourceHD/MaterialLibrary/Effect/Master/M_SBD_VAT",
    )
    print(report["passed"], report["checks"])
"""

import gc
import hashlib
import json
import math
import os
import queue
import re
import struct
import sys
import threading
import traceback
from pathlib import Path, PureWindowsPath

try:
    import unreal
except ImportError:
    unreal = None


_LEGACY = "Support Legacy Parameters and Instancing"
_AUTO = "Auto Playback"
_COMPRESSED = "Use Compressed Normals"
_ALPHA = "Compressed Normals Are in Position Alpha"
_SWITCHES = (_LEGACY, _AUTO, _COMPRESSED, _ALPHA, "Interframe Interpolation")
_TEXTURE_PARAMS = {"position": "Position Texture", "rotation": "Rotation Texture"}
_OWNER_TAG = "OpenVAT.SourceRole"
_F32 = struct.Struct("<f")
# Tk 窗口属于后台线程; 游戏线程只登记任务, 不调用 root.update 或 mainloop
# schedule 非空时, 任务改由计时器在 Slate 回调返回后执行, 避免导入重入该回调
_ui_bridge = {
    "thread": None,
    "tick": None,
    "jobs": None,
    "commands": None,
    "busy": False,
    "root": None,
    "schedule": None,
    "timer": None,
    "timer_proc": None,
    "in_tick": False,
    "again": False,
}


def _f32(value):
    """在运算边界舍入为着色器单精度, 不依赖 UE 环境之外的数值库"""
    return _F32.unpack(_F32.pack(value))[0]


def decode_ue_vat3_bounds(bound_min, bound_max, tex_height):
    """按 UE4/UE5 MF_VAT_SoftBodyDeformation 相同公式解码 LocalObjectBounds 元数据

    bound_min (x, y, z) Bounds 最小值 (cm)
    bound_max (x, y, z) Bounds 最大值 (cm)
    tex_height 位置贴图像素高度
    返回 包含 is_hdr、u_pad、v_pad、num_rows、num_frames 的字典
    """
    # 必须先舍入输入与常量, 再舍入乘积; 双精度乘法会掩盖 ceil 跳变
    scale = _f32(0.1)
    x, y, z = (_f32(_f32(v) * scale) for v in bound_min)
    max_y = _f32(_f32(bound_max[1]) * scale)
    v_pad = _f32(1.0 - _f32(math.ceil(x) - x))
    u_pad = _f32(1.0 - _f32(math.ceil(y) - y))
    rows_low = round(_f32(_f32(math.ceil(z) - z) * 100.0))

    frac_max_y = _f32(max_y - math.floor(max_y))
    is_hdr = frac_max_y >= 0.5
    code_100 = round(_f32(frac_max_y * 100.0))
    if (code_100 % 25) < 0.05 or (code_100 % 10) < 0.05:
        hundreds = 0
    else:
        step = 25 - abs((code_100 % 50) - 25)
        hundreds = step - (step // 10)

    num_rows = int(rows_low + hundreds * 100)
    num_frames = round(_f32(tex_height * v_pad)) / num_rows if num_rows > 0 else float("nan")
    return {
        "is_hdr": is_hdr,
        "u_pad": u_pad,
        "v_pad": v_pad,
        "num_rows": num_rows,
        "num_frames": num_frames,
    }


def _number(value, name):
    """拒绝 JSON 布尔、NaN、无穷及无法写入 UE float 的数值"""
    if (
        type(value) not in (int, float)
        or not -3.4028234663852886e38 <= value <= 3.4028234663852886e38
    ):
        raise ValueError(f"Invalid finite float {name}: {value!r}")
    return value


def _vector(obj, key):
    value = obj.get(key)
    if not isinstance(value, list) or len(value) != 3:
        raise ValueError(f"Expected three numbers for {key}")
    return [_number(x, key) for x in value]


def _bounds(obj, lo, hi):
    lower, upper = _vector(obj, lo), _vector(obj, hi)
    if any(_f32(lower[i]) >= _f32(upper[i]) for i in range(3)):
        raise ValueError(f"Invalid bounds: {lo}, {hi}")
    return lower, upper


def _packed_bounds(manifest):
    return _bounds(manifest["remap"], "packed_bound_min", "packed_bound_max")


def _same_range(actual, expected):
    # FBox 用中心与半径重构角点, 可有数个单精度舍入单位的误差
    return all(
        math.isclose(_f32(actual[i][j]), _f32(expected[i][j]), rel_tol=5e-7, abs_tol=1e-4)
        for i in range(2)
        for j in range(3)
    )


def _check_bounds(bounds, manifest):
    """一并验证帧数与采样误差, 整帧取整正确也不能容忍横向跨像素"""
    meta = manifest["textures"]["position"]
    decoded = decode_ue_vat3_bounds(*bounds, meta["height"])
    valid = (
        decoded["is_hdr"] is meta["hdr"]
        and decoded["num_rows"] == meta["num_rows"]
        and decoded["num_frames"] == manifest["frame_count"]
        and abs(decoded["u_pad"] - meta["u_pad"]) * meta["width"] < 0.49
        and abs(decoded["v_pad"] - meta["v_pad"]) * meta["height"] < 0.49
        and (meta["hdr"] or _same_range(bounds, _packed_bounds(manifest)))
    )
    return valid, decoded


def _validate_texture(role, tex):
    if not isinstance(tex, dict):
        raise ValueError(f"Invalid textures.{role}")
    for key, limit in (("width", 8192), ("height", 8192), ("num_rows", 1980)):
        n = tex.get(key)
        if type(n) is not int or not 1 <= n <= limit:
            raise ValueError(f"Invalid {role}.{key}: {n!r}")
    for key, size in (("u_pad", tex["width"]), ("v_pad", tex["height"])):
        pad = _number(tex.get(key), f"{role}.{key}")
        # 旧版清单将比例保留六位小数
        if (
            not 0 < pad <= 1
            or round(pad * size) < 1
            or abs(pad - round(pad * size) / size) > 5.01e-7
        ):
            raise ValueError(f"Invalid {role}.{key}: {pad!r}")
    fmt = tex.get("format")
    if fmt not in ("PNG8", "PNG16", "EXR16", "EXR32") or tex.get("hdr") is not fmt.startswith(
        "EXR"
    ):
        raise ValueError(f"Inconsistent {role} format/hdr: {fmt!r}")
    name = tex.get("file")
    if not isinstance(name, str) or Path(name).suffix.lower() != "." + fmt[:3].lower():
        raise ValueError(f"Invalid {role} filename for {fmt}: {name!r}")


def _validate_texture_roles(textures):
    if set(textures) not in ({"position"}, {"position", "rotation"}):
        raise ValueError("Expected position and optional rotation textures")
    for role, tex in textures.items():
        _validate_texture(role, tex)
    pos = textures["position"]
    rot = textures.get("rotation")
    if rot is not None:
        for key in ("width", "height", "num_rows", "u_pad", "v_pad", "format", "hdr"):
            if pos[key] != rot[key]:
                raise ValueError(f"Inconsistent rotation.{key}")
        if rot.get("semantic", "quaternion_xyzw_tbn") != "quaternion_xyzw_tbn":
            raise ValueError("Invalid rotation semantic")
    elif pos["format"] == "PNG8":
        raise ValueError("PNG8 cannot preserve 10-bit compressed normals")
    alpha = "opaque" if rot is not None else "lambert_10bit_normal"
    if pos.setdefault("alpha_semantic", alpha) != alpha:
        raise ValueError("Inconsistent position.alpha_semantic")


def _validate_layout(manifest):
    _validate_texture_roles(manifest["textures"])
    pos = manifest["textures"]["position"]
    rows = pos["num_rows"]
    frames, remainder = divmod(round(pos["height"] * pos["v_pad"]), rows)
    # 1.0 早期包没有 frame_count, 不能用非整帧或不一致的声明覆盖推导结果
    count = manifest.setdefault("frame_count", frames)
    if remainder or frames < 2 or type(count) is not int or count != frames:
        raise ValueError("Inconsistent frame_count, num_rows or v_pad")
    if "frame_start" in manifest or "frame_end" in manifest:
        start, end = manifest.get("frame_start"), manifest.get("frame_end")
        if type(start) is not int or type(end) is not int or end - start + 1 != count:
            raise ValueError("Inconsistent frame_start, frame_end or frame_count")
    vertices = manifest["mesh"].get("vertex_count")
    if vertices is not None and (
        type(vertices) is not int
        or not (rows - 1) * pos["width"] < vertices <= rows * pos["width"]
        or min(vertices, pos["width"]) != round(pos["u_pad"] * pos["width"])
    ):
        raise ValueError("Invalid mesh.vertex_count for texture layout")


def _validate_mesh(mesh):
    name = mesh.get("file")
    if name is None:
        raise ValueError("mesh.file is null: no mesh exported; UE import requires an FBX")
    if not isinstance(name, str) or Path(name).suffix.lower() != ".fbx":
        raise ValueError("Only FBX meshes are supported")
    if type(mesh.get("embedded_bounds_geo")) is not bool:
        raise ValueError("Invalid mesh.embedded_bounds_geo")
    uv = mesh.get("vat_uv_channel", 1)
    if (
        type(uv) is not int
        or uv != 1
        or mesh.get("vertex_order", "ascending") != "ascending"
        or mesh.get("row_layout", "frame_major") != "frame_major"
    ):
        raise ValueError("Expected VAT UV1, ascending vertex order and frame_major layout")
    for key in ("positive_bounds_extension", "negative_bounds_extension"):
        if key in mesh and min(_vector(mesh, key)) < 0:
            raise ValueError(f"Negative mesh.{key}")


def _validate_preset(manifest):
    preset = manifest["engine_presets"].get("ue_vat3_sbd")
    if not isinstance(preset, dict):
        raise ValueError("Missing ue_vat3_sbd preset")
    switches = preset.get("static_switches")
    if not isinstance(switches, dict) or not all(
        type(switches.get(key)) is bool for key in _SWITCHES
    ):
        raise ValueError("Missing or invalid VAT static_switches")
    compressed = "rotation" not in manifest["textures"]
    if switches[_COMPRESSED] != compressed or switches[_ALPHA] != compressed:
        raise ValueError("Normal switches do not match texture roles")
    if switches[_LEGACY] == manifest["mesh"]["embedded_bounds_geo"]:
        raise ValueError("Legacy switch does not match mesh.embedded_bounds_geo")
    if _number(preset.get("Houdini FPS"), "Houdini FPS") <= 0:
        raise ValueError("Houdini FPS must be positive")
    _number(preset.get("Display Frame"), "Display Frame")
    legacy = _bounds(preset, "Bound Min", "Bound Max")
    if not _check_bounds(_packed_bounds(manifest), manifest)[0]:
        raise ValueError("Invalid packed bounds: check frame_count, rows, hdr and pixel padding")
    if switches[_LEGACY] and not _check_bounds(legacy, manifest)[0]:
        raise ValueError("Legacy bounds disagree with packed bounds")


def load_vat_manifest(vat_json_path):
    """读取并校验 *.vat.json 清单完整性

    vat_json_path *.vat.json 文件路径
    返回 (manifest 字典, 清单所在目录 Path)
    """
    json_path = Path(vat_json_path).resolve()
    if not json_path.is_file():
        raise FileNotFoundError(f"VAT manifest not found: {json_path}")
    manifest = json.loads(json_path.read_text(encoding="utf-8"))

    if not isinstance(manifest, dict) or manifest.get("schema_version") != "1.0":
        raise ValueError("Expected VAT schema_version '1.0'")
    if manifest.get("protocol") != "houdini_vat3_sbd":
        raise ValueError(f"Unsupported VAT protocol: {manifest.get('protocol')!r}")
    for key in ("mesh", "textures", "remap", "engine_presets"):
        if not isinstance(manifest.get(key), dict):
            raise ValueError(f"Missing required field {key!r} in {json_path}")
    _validate_mesh(manifest["mesh"])
    _validate_layout(manifest)
    _validate_preset(manifest)
    return manifest, json_path.parent


def _try_set_editor_property(obj, name, value):
    """兼容 UE4/UE5 版本差异的安全属性写入, 写入成功返回 True"""
    try:
        obj.set_editor_property(name, value)
        return True
    except Exception:
        return False


def _notify_asset_changed(asset):
    """兼容 UE4/UE5 通知资产属性变更 (UE5 暴露 post_edit_change, UE4 通过编辑器属性写入自动触发)"""
    if hasattr(asset, "post_edit_change"):
        asset.post_edit_change()


def _normalize_content_folder(dest_folder):
    """仅接受 /Game 下可直接组成 UE 包名的路径"""
    raw = (dest_folder or "").strip().replace("\\", "/").rstrip("/")
    if not re.fullmatch(r"/?Game(?:/[\w-]+)*", raw):
        raise ValueError(
            f"Invalid UE Content destination folder (must be under /Game): {dest_folder!r}"
        )
    return "/" + raw.lstrip("/")


def _resolve_manifest_file(base_dir, rel_name, label):
    """解析清单中声明的相对文件名, 严格校验其位于清单目录之内以防路径穿越"""
    if not rel_name or not isinstance(rel_name, str):
        raise ValueError(f"Invalid {label} filename in VAT manifest: {rel_name!r}")
    rel = PureWindowsPath(rel_name)
    if rel.anchor or ".." in rel.parts or ":" in rel_name:
        raise ValueError(f"Unsafe {label} path outside manifest directory: {rel_name!r}")
    base_resolved = Path(base_dir).resolve()
    candidate = base_resolved.joinpath(*rel.parts).resolve()
    if base_resolved not in candidate.parents:
        raise ValueError(f"Unsafe {label} path outside manifest directory: {rel_name!r}")
    if not candidate.is_file():
        raise FileNotFoundError(f"VAT {label} file not found: {candidate}")
    return candidate


def _exr_name(stream):
    buf = bytearray()
    while len(buf) <= 255:
        c = stream.read(1)
        if c == b"\0":
            return bytes(buf)
        if not c:
            break
        buf.extend(c)
    raise ValueError("Invalid EXR header")


def _exr_info(stream):
    """只检查 Blender 单层 EXR 的头部, 不解压图像或信任外部指定的块长度"""
    if stream.read(4) != b"\x76\x2f\x31\x01":
        raise ValueError("Invalid EXR signature")
    stream.read(4)

    channels = {}
    size = None
    while stream.tell() < 1024 * 1024:
        name = _exr_name(stream)
        if not name:
            break
        kind = _exr_name(stream)
        length = struct.unpack("<I", stream.read(4))[0]
        end = stream.tell() + length
        if name == b"dataWindow" and kind == b"box2i" and length == 16:
            x0, y0, x1, y1 = struct.unpack("<iiii", stream.read(16))
            size = (x1 - x0 + 1, y1 - y0 + 1)
        elif name == b"channels" and kind == b"chlist" and length <= 4096:
            while stream.tell() < end:
                channel = _exr_name(stream)
                if not channel:
                    break
                channels[channel] = struct.unpack("<i12x", stream.read(16))[0]
        stream.seek(end)
    return size, channels


def _check_source_header(path, meta, role):
    """防止扩展名、清单位深与实际源文件不符, 尤其是伪装成 PNG16 的 PNG8"""
    with path.open("rb") as stream:
        if role == "mesh":
            header = stream.read(64)
            if not header.startswith((b"Kaydara FBX Binary  \0\x1a\0", b"; FBX ")):
                raise ValueError(f"Invalid FBX header: {path}")
            return
        alpha = role == "rotation" or meta["alpha_semantic"] != "opaque"
        expected = (meta["width"], meta["height"])
        if meta["hdr"]:
            size, channels = _exr_info(stream)
            kind = 1 if meta["format"] == "EXR16" else 2
            required = (b"R", b"G", b"B", b"A") if alpha else (b"R", b"G", b"B")
            ok = size == expected and all(channels.get(c) == kind for c in required)
        else:
            header = stream.read(16)
            width, height, depth, mode = struct.unpack(">IIBB", stream.read(10))
            ok = (
                header == b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"
                and (width, height) == expected
                and f"PNG{depth}" == meta["format"]
                and (mode == 6 or (mode == 2 and not alpha))
            )
        if not ok:
            raise ValueError(f"Texture format, size or channels disagree with manifest: {path}")


def _verify_batch(manifest, files):
    """新版清单按批次核对源文件, 避免混用尺寸一致的不同动画或旧模型"""
    if "_openvat" not in manifest:
        return
    record = manifest["_openvat"]
    hashes = record.get("files") if isinstance(record, dict) else None
    if not isinstance(hashes, dict) or set(hashes) != {path.name for path in files.values()}:
        raise ValueError("VAT batch file list does not match manifest")
    # 编辑器 Python 3.7 无 hashlib.file_digest
    for path in files.values():
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != hashes[path.name]:
            raise ValueError(f"VAT batch checksum mismatch: {path.name}")


def _source_files(manifest, base_dir):
    files = {}
    for role, data in (("mesh", manifest["mesh"]), *manifest["textures"].items()):
        if not re.fullmatch(r"[\w-]+", PureWindowsPath(data["file"]).stem):
            raise ValueError(f"Invalid UE asset name for {role}: {data['file']}")
        path = _resolve_manifest_file(base_dir, data["file"], role)
        if path in files.values() or path.suffix.lower() != Path(data["file"]).suffix.lower():
            raise ValueError(f"Invalid or duplicate {role} source: {path}")
        try:
            _check_source_header(path, data, role)
        except struct.error as exc:
            raise ValueError(f"Truncated texture header: {path}") from exc
        files[role] = path
    _verify_batch(manifest, files)
    return files


def _matches_path(path, package):
    """UE 的任务结果可能使用包名或完整对象名, 拒绝同包子对象与重定向"""
    return str(path) in (package, package + "." + package.rsplit("/", 1)[-1])


def _require_asset(asset, package, expected_type):
    if not isinstance(asset, expected_type) or not _matches_path(asset.get_path_name(), package):
        raise RuntimeError(f"Wrong asset type or path for {package}: {asset!r}")
    return asset


def _asset_targets(files, folder, parent, source):
    """先建立所有目标, 检查大小写冲突、类型及归属后才允许修改 Content"""
    names = {"mesh": ("SM_" + files["mesh"].stem, unreal.StaticMesh)}
    for role, path in files.items():
        if role != "mesh":
            names[role] = ("T_" + path.stem, unreal.Texture2D)
    if parent is not None:
        names["mi"] = ("MI_" + files["mesh"].stem, unreal.MaterialInstanceConstant)
    library = unreal.EditorAssetLibrary
    if not all(
        callable(getattr(library, k, None)) for k in ("get_metadata_tag", "set_metadata_tag")
    ):
        raise RuntimeError("UNVERIFIED: missing UE asset ownership metadata API")
    targets = {}
    seen = set()
    for role, (name, cls) in names.items():
        package = folder + "/" + name
        if not re.fullmatch(r"[\w-]+", name) or package.casefold() in seen or len(package) >= 1024:
            raise ValueError(f"Invalid or duplicate UE asset name: {package}")
        seen.add(package.casefold())
        # 同一清单的不同角色也不能复用同一资产
        owner = f"{source}|{role}"
        existing = None
        if library.does_asset_exist(package):
            existing = _require_asset(library.load_asset(package), package, cls)
            if existing == parent or library.get_metadata_tag(existing, _OWNER_TAG) != owner:
                raise FileExistsError(
                    f"Refusing to replace asset not owned by this VAT role: {package}"
                )
        targets[role] = {"package": package, "owner": owner, "existing": existing}
    return targets


class _ImportCancelled(Exception):
    """仅用于用户主动取消, 不吞掉引擎和文件系统中断"""


def _authorize_overwrite(targets, overwrite, confirm):
    conflicts = [target["package"] for target in targets.values() if target["existing"] is not None]
    if conflicts and not overwrite:
        if confirm is None:
            raise FileExistsError(
                "Set overwrite=True to replace matching VAT assets: " + ", ".join(conflicts)
            )
        if confirm(conflicts) is not True:
            raise _ImportCancelled("VAT overwrite cancelled")


def _ensure_content_folder(dest_folder):
    """标准化并确保目标 Content 文件夹已存在"""
    folder = _normalize_content_folder(dest_folder)
    if not unreal.EditorAssetLibrary.does_directory_exist(folder):
        if not unreal.EditorAssetLibrary.make_directory(folder):
            raise RuntimeError(f"Failed to create Content folder: {folder}")
    return folder


def _run_import_task(source_file, target, expected_type, options=None):
    """只接受当前任务明确报告的目标, 空结果绝不回退加载旧包"""
    package = target["package"]
    dest_folder, dest_name = package.rsplit("/", 1)
    task = unreal.AssetImportTask()
    task.filename = str(source_file)
    task.destination_path = dest_folder
    task.destination_name = dest_name
    task.automated = True
    task.replace_existing = target["existing"] is not None
    task.replace_existing_settings = task.replace_existing
    task.save = False
    if options is not None:
        task.options = options

    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
    objects = list(task.get_objects() or ()) if hasattr(task, "get_objects") else []
    paths = list(getattr(task, "imported_object_paths", ()) or ())
    if not (paths or objects) or any(not _matches_path(p, package) for p in paths):
        raise RuntimeError(f"Unexpected import results for {package}: {paths!r}")
    if objects:
        if len(objects) != 1:
            raise RuntimeError(f"Unexpected imported objects for {package}: {objects!r}")
        asset = objects[0]
    else:
        asset = unreal.EditorAssetLibrary.load_asset(str(paths[0]))
    return _require_asset(asset, package, expected_type)


_BUILD_SETTINGS = {
    "use_full_precision_u_vs": True,
    "use_high_precision_tangent_basis": True,
    "generate_lightmap_u_vs": False,
    "remove_degenerates": False,
    "recompute_normals": False,
    "recompute_tangents": False,
}


def _mesh_api(method):
    """部分 UE5 版本仅迁移了部分接口, 逐方法兼容 UE4 编辑器库"""
    if hasattr(unreal, "StaticMeshEditorSubsystem") and hasattr(unreal, "get_editor_subsystem"):
        api = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem)
        if hasattr(api, method):
            return getattr(api, method)
    return getattr(getattr(unreal, "EditorStaticMeshLibrary", None), method, None)


def _bounds_extensions(mesh_meta, is_hdr):
    """内嵌 HDR 向外对齐到 10 cm, 内嵌 LDR 禁止改变实际重映射区间"""
    extensions = {}
    for key in ("positive_bounds_extension", "negative_bounds_extension"):
        values = mesh_meta.get(key, (0, 0, 0))
        if mesh_meta["embedded_bounds_geo"]:
            values = [math.ceil(v / 10.0) * 10.0 for v in values] if is_hdr else (0, 0, 0)
        extensions[key] = tuple(_f32(v) for v in values)
    return extensions


def _configure_static_mesh(mesh_asset, mesh_meta, *, is_hdr=True):
    """按 SideFXLabs VAT 3.0 规范配置静态网格高精度 UV、禁用退化清理与 Bounds 扩展"""
    getter = _mesh_api("get_lod_build_settings")
    setter = _mesh_api("set_lod_build_settings")
    lod_settings = getter(mesh_asset, 0) if getter and setter else None

    if lod_settings is not None:
        for name, value in _BUILD_SETTINGS.items():
            lod_settings.set_editor_property(name, value)
        # 该兼容开关在 UE4 不存在, 开启全精度 UV 后无需半精度截断
        _try_set_editor_property(lod_settings, "use_backwards_compatible_f16_trunc_u_vs", False)
        if setter(mesh_asset, 0, lod_settings) is False:
            raise RuntimeError("Failed to set LOD0 build settings")

    for key, values in _bounds_extensions(mesh_meta, is_hdr).items():
        mesh_asset.set_editor_property(key, unreal.Vector(*values))
    _notify_asset_changed(mesh_asset)


def _import_vat_mesh(fbx_path, target, mesh_meta, *, is_hdr=True):
    """导入静态代理 FBX 并应用 VAT 3.0 静态网格构建选项"""
    ui = unreal.FbxImportUI()
    ui.import_mesh = True
    ui.import_as_skeletal = False
    ui.import_materials = False
    ui.import_textures = False
    ui.import_animations = False

    sm_data = ui.static_mesh_import_data
    sm_data.combine_meshes = True
    sm_data.generate_lightmap_u_vs = False
    sm_data.remove_degenerates = False
    # 关闭 Convert Scene 使 Blender 导出的 FBX 按精确 (x, -y, z) * 100 落入 UE 左手 Z-up 空间
    sm_data.set_editor_property("convert_scene", False)
    _try_set_editor_property(sm_data, "auto_generate_collision", False)
    sm_data.normal_import_method = unreal.FBXNormalImportMethod.FBXNIM_IMPORT_NORMALS_AND_TANGENTS

    mesh_asset = _run_import_task(fbx_path, target, unreal.StaticMesh, options=ui)
    _configure_static_mesh(mesh_asset, mesh_meta, is_hdr=is_hdr)
    return mesh_asset


def _texture_settings(tex_meta):
    # 8 位向量位移格式会破坏 PNG16 的 10 位压缩法线, 改用半浮点存储, 仍按 LDR 解码
    comp = (
        unreal.TextureCompressionSettings.TC_HDR
        if tex_meta["hdr"] or tex_meta.get("alpha_semantic") == "lambert_10bit_normal"
        else unreal.TextureCompressionSettings.TC_VECTOR_DISPLACEMENTMAP
    )
    return {
        "srgb": False,
        "filter": unreal.TextureFilter.TF_NEAREST,
        "mip_gen_settings": unreal.TextureMipGenSettings.TMGS_NO_MIPMAPS,
        "address_x": unreal.TextureAddress.TA_CLAMP,
        "address_y": unreal.TextureAddress.TA_CLAMP,
        "never_stream": True,
        "compression_no_alpha": False,
        "defer_compression": False,
        "compression_settings": comp,
    }


def _import_vat_texture(tex_path, target, tex_meta):
    """导入位置或四元数贴图并强制关闭 sRGB、Mipmap、压缩滤波及流送"""
    tex_asset = _run_import_task(tex_path, target, unreal.Texture2D)
    for name, value in _texture_settings(tex_meta).items():
        tex_asset.set_editor_property(name, value)
    _notify_asset_changed(tex_asset)
    return tex_asset


def _material_parameters(manifest, legacy, auto, speed):
    """预检、写入及回读共用一份参数, 保持清单默认开关与显式覆盖的区别"""
    preset = manifest["engine_presets"]["ue_vat3_sbd"]
    switches = {key: preset["static_switches"][key] for key in _SWITCHES}
    for key, flag in ((_LEGACY, legacy), (_AUTO, auto)):
        if flag is not None:
            if type(flag) is not bool:
                raise ValueError(f"{key} override must be bool or None")
            switches[key] = flag
    if switches[_LEGACY]:
        if not _check_bounds((preset["Bound Min"], preset["Bound Max"]), manifest)[0]:
            raise ValueError("Legacy override changes the encoded bounds or LDR remap range")
    elif not manifest["mesh"]["embedded_bounds_geo"]:
        raise ValueError("Cannot disable Legacy without embedded bounds")
    scalars = {
        "Houdini FPS": preset["Houdini FPS"],
        "Display Frame": preset["Display Frame"],
        "Playback Speed": _number(speed if speed is not None else 1.0, "Playback Speed"),
    }
    for key in ("Bound Min", "Bound Max"):
        for i, axis in enumerate("XYZ"):
            scalars[f"{key} {axis}"] = preset[key][i]
    return {
        "scalar": {k: _f32(v) for k, v in scalars.items()},
        "static_switch": switches,
        "texture": {_TEXTURE_PARAMS[role]: role for role in manifest["textures"]},
    }


def _preflight_parent(path, parameters):
    """写入前确认父级资产及暴露的真实参数, UE Name 集合需转 str"""
    package = path.split(".")[0]
    if not re.fullmatch(r"/[\w-]+(?:/[\w-]+)+", package) or not _matches_path(path, package):
        raise ValueError(f"Invalid parent material path: {path}")
    parent = unreal.EditorAssetLibrary.load_asset(package)
    if parent is None:
        raise FileNotFoundError(f"Parent material not found: {path}")
    _require_asset(parent, package, (unreal.Material, unreal.MaterialInstanceConstant))
    mel = unreal.MaterialEditingLibrary
    for kind, params in parameters.items():
        names = getattr(mel, f"get_{kind}_parameter_names", None)
        setter = getattr(mel, f"set_material_instance_{kind}_parameter_value", None)
        if not names or not setter:
            raise RuntimeError(f"UNVERIFIED: missing UE {kind} parameter API")
        exposed = {str(n) for n in names(parent)}
        missing = set(params) - exposed
        # 不使用 Legacy 时允许纯嵌入材质省略六个边界标量
        if kind == "scalar" and not parameters["static_switch"][_LEGACY]:
            for key in list(missing):
                if key.startswith("Bound "):
                    del params[key]
                    missing.remove(key)
        if missing:
            raise ValueError(f"Parent material missing {kind} parameters: {sorted(missing)}")
    return parent


def _check_parent_chain(parent, target):
    """重导时拒绝把目标实例自身或其派生实例设为父级"""
    seen = {target["package"].casefold()}
    while isinstance(parent, unreal.MaterialInstanceConstant):
        package = parent.get_path_name().split(".")[0].casefold()
        if package in seen:
            raise ValueError(f"Material parent cycle: {package}")
        seen.add(package)
        parent = parent.get_editor_property("parent")
    if not isinstance(parent, unreal.Material):
        raise ValueError("Invalid material parent chain")


def _texture_override_name(value):
    info = value.get_editor_property("parameter_info")
    return str(info.get_editor_property("name"))


def _remove_rotation_override(mi):
    # 双图切到单图时只移除旧 Rotation 覆盖, 保留其他自定义参数和原贴图资产
    overrides = list(mi.get_editor_property("texture_parameter_values"))
    kept = [v for v in overrides if _texture_override_name(v) != _TEXTURE_PARAMS["rotation"]]
    if len(kept) != len(overrides):
        mi.set_editor_property("texture_parameter_values", kept)


def _create_or_update_material_instance(target, parent, parameters, assets):
    """仅操作预检通过的目标实例, 检查创建结果后才能写参数"""
    mi = target["existing"]
    package = target["package"]
    if mi is None:
        folder, name = package.rsplit("/", 1)
        mi = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
            name,
            folder,
            unreal.MaterialInstanceConstant,
            unreal.MaterialInstanceConstantFactoryNew(),
        )
        _require_asset(mi, package, unreal.MaterialInstanceConstant)
    elif "rotation" not in assets:
        _remove_rotation_override(mi)

    mel = unreal.MaterialEditingLibrary
    if mel.set_material_instance_parent(mi, parent) is False:
        raise RuntimeError(f"Cannot set parent material: {package}")
    for kind, bindings in parameters.items():
        setter = getattr(mel, f"set_material_instance_{kind}_parameter_value")
        for name, value in bindings.items():
            if setter(mi, name, assets[value] if kind == "texture" else value) is False:
                raise RuntimeError(f"Failed to set material parameter {name}")
    mel.update_material_instance(mi)
    _notify_asset_changed(mi)
    return mi


def _record(checks, name, passed, detail):
    status = "UNVERIFIED" if passed is None else ("PASS" if passed else "FAIL")
    checks.append({"name": name, "passed": bool(passed), "status": status, "detail": str(detail)})


def _verify(checks, name, read, expected):
    """读取失败与值不匹配分别报告, 二者均不得放行保存"""
    try:
        value = read()
        if value is None:
            raise RuntimeError("UE returned no value")
        ok = expected(value) if callable(expected) else value == expected
        detail = repr(value) if callable(expected) else f"actual={value!r}, expected={expected!r}"
        _record(checks, name, ok, detail)
        return value
    except Exception as exc:
        _record(checks, name, None, exc)
        return None


def _texture_size(texture):
    if hasattr(texture, "blueprint_get_size_x"):
        return texture.blueprint_get_size_x(), texture.blueprint_get_size_y()
    return texture.get_size_x(), texture.get_size_y()


def _read_properties(asset, names):
    return {key: asset.get_editor_property(key) for key in names}


def _read_mesh(mesh, method):
    getter = _mesh_api(method)
    if getter is None:
        raise RuntimeError(f"UE API missing: {method}")
    return getter(mesh, 0)


def _slot_count(mesh):
    if hasattr(mesh, "get_num_materials"):
        return mesh.get_num_materials()
    return len(mesh.get_editor_property("static_materials"))


def _verify_material(checks, assets, parent, parameters, assign):
    mi, mesh = assets["mi"], assets["mesh"]
    _verify(checks, "mi_parent", lambda: mi.get_editor_property("parent"), parent)
    scalars = {}
    for kind, bindings in parameters.items():
        method = f"get_material_instance_{kind}_parameter_value"
        for name, value in bindings.items():
            expected = assets[value] if kind == "texture" else value
            actual = _verify(
                checks,
                f"mi_{kind}_{name}",
                lambda k=method, n=name: getattr(unreal.MaterialEditingLibrary, k)(mi, n),
                expected,
            )
            if kind == "scalar" and actual is not None:
                scalars[name] = actual
    if "rotation" not in assets:
        _verify(
            checks,
            "mi_no_rotation_override",
            lambda: [
                _texture_override_name(v)
                for v in mi.get_editor_property("texture_parameter_values")
            ],
            lambda names: _TEXTURE_PARAMS["rotation"] not in names,
        )
    if assign:
        _verify(
            checks,
            "mesh_material_assigned",
            lambda: [mesh.get_material(i) for i in range(_slot_count(mesh))],
            lambda slots: bool(slots) and all(material == mi for material in slots),
        )
    return scalars


def _verify_bounds(checks, mesh, manifest, legacy, scalars):
    """Legacy 仅从已写入的 MI 读回, 严禁用清单期望值自证"""
    name = "legacy_bounds_decode" if legacy else "mesh_embedded_bounds_decode"
    try:
        if legacy:
            if not scalars:
                raise RuntimeError("Legacy requires material instance scalar readback")
            bounds = [
                [scalars[f"{key} {axis}"] for axis in "XYZ"] for key in ("Bound Min", "Bound Max")
            ]
        else:
            bbox = mesh.get_bounding_box()
            bounds = [(p.x, p.y, p.z) for p in (bbox.min, bbox.max)]
        ok, decoded = _check_bounds(bounds, manifest)
        _record(checks, name, ok, f"actual bounds={bounds}, decoded={decoded}")
        return decoded
    except Exception as exc:
        _record(checks, name, None, exc)
        return None


def _run_in_editor_checks(assets, manifest, parent, parameters, assign):
    """读取引擎最终状态, 不假定属性写入成功或 UE4/5 接口一定存在"""
    checks = []
    for role, meta in manifest["textures"].items():
        texture = assets[role]
        settings = _texture_settings(meta)
        _verify(
            checks,
            f"texture_{role}_settings",
            lambda t=texture, s=settings: _read_properties(t, s),
            settings,
        )
        _verify(
            checks,
            f"texture_{role}_size",
            lambda t=texture: _texture_size(t),
            (meta["width"], meta["height"]),
        )
    mesh = assets["mesh"]
    _verify(
        checks, "mesh_has_uv1", lambda: _read_mesh(mesh, "get_num_uv_channels"), lambda n: n >= 2
    )
    _verify(
        checks,
        "mesh_build_settings",
        lambda: _read_properties(_read_mesh(mesh, "get_lod_build_settings"), _BUILD_SETTINGS),
        _BUILD_SETTINGS,
    )
    extensions = _bounds_extensions(manifest["mesh"], manifest["textures"]["position"]["hdr"])
    _verify(
        checks,
        "mesh_bounds_extensions",
        lambda: {k: (v.x, v.y, v.z) for k, v in _read_properties(mesh, extensions).items()},
        extensions,
    )
    scalars = (
        _verify_material(checks, assets, parent, parameters, assign) if parent is not None else {}
    )
    # 仅导入模型和贴图时不存在可回读的 Legacy 标量, 不将清单值冒充引擎实测
    legacy = parameters["static_switch"][_LEGACY]
    decoded = (
        None
        if parent is None and legacy
        else _verify_bounds(checks, mesh, manifest, legacy, scalars)
    )
    return checks, decoded


def _save_checked_assets(paths, checks, save_assets):
    """UE 保存非原子操作, 逐个记录结果, 不删除或回滚用户资产"""
    results = {}
    if not save_assets:
        return "not_requested", results
    if not all(check["passed"] for check in checks):
        return "skipped", results
    for path in paths:
        try:
            ok = unreal.EditorAssetLibrary.save_asset(path, only_if_is_dirty=False) is True
            detail = f"save_asset({path}) = {ok}"
        except Exception as exc:
            ok, detail = False, f"{path}: {exc}"
        results[path] = ok
        _record(checks, f"save_{path}", ok, detail)
    if all(results.values()):
        return "saved", results
    return ("partial" if any(results.values()) else "failed"), results


def _import_assets(files, targets, manifest, parent, parameters, assign):
    """先导入并标识输入资产, 最后创建实例, 避免重导时丢失角色归属"""
    assets = {}
    library = unreal.EditorAssetLibrary
    for role, target in targets.items():
        if role == "mesh":
            asset = _import_vat_mesh(
                files[role],
                target,
                manifest["mesh"],
                is_hdr=manifest["textures"]["position"]["hdr"],
            )
        elif role == "mi":
            asset = _create_or_update_material_instance(target, parent, parameters, assets)
        else:
            asset = _import_vat_texture(files[role], target, manifest["textures"][role])
        library.set_metadata_tag(asset, _OWNER_TAG, target["owner"])
        if library.get_metadata_tag(asset, _OWNER_TAG) != target["owner"]:
            raise RuntimeError(f"Failed to record VAT asset ownership: {target['package']}")
        assets[role] = asset
    if assign and "mi" in assets:
        mesh = assets["mesh"]
        for index in range(_slot_count(mesh)):
            if mesh.set_material(index, assets["mi"]) is False:
                raise RuntimeError(f"Cannot assign material slot {index}")
        _notify_asset_changed(mesh)
    return assets


def import_vat_asset(
    vat_json_path,
    dest_content_folder,
    parent_material_path="",
    *,
    create_material=True,
    auto_playback=None,
    playback_speed=1.0,
    save_assets=True,
    overwrite=False,
    **options,
):
    """消费 *.vat.json 在 UE4/UE5 中一键导入模型、贴图、生成材质实例并执行验收检查

    vat_json_path Blender 导出的 *.vat.json 清单绝对路径
    dest_content_folder UE Content 目标目录 (如 "/Game/VFX/VAT/Glass")
    parent_material_path 父材质资产路径 (create_material=True 时必填, 脚本不修改父材质)
    create_material 为 True 时基于父材质创建并配置 MaterialInstanceConstant
    auto_playback 可选布尔覆写, 控制材质实例是否开启 Auto Playback
    playback_speed 写入材质实例的 Playback Speed 初始播放倍率 (默认 1.0)
    save_assets 为 True 且验收全部通过时逐个保存, 失败不删除或回滚已改动的资产
    overwrite 仅允许显式覆盖同一清单路径、同一角色且类型一致的 OpenVAT 资产
    options 可选关键字项: use_legacy_bounds (bool|None)、assign_material (bool, 默认 True)、
        sync_browser (bool, 默认 False)
    返回 passed、assets、decoded_bounds、checks、save_status 与逐资产 save_results
    """
    use_legacy_bounds = options.pop("use_legacy_bounds", None)
    assign_material = options.pop("assign_material", True)
    sync_browser = options.pop("sync_browser", False)
    confirm = options.pop("_confirm_overwrite", None)
    if options:
        raise TypeError(f"Unexpected keyword argument(s): {', '.join(sorted(options))}")
    if unreal is None:
        raise RuntimeError("import_vat_asset must be executed inside Unreal Engine Python")
    if create_material and not parent_material_path:
        raise ValueError(
            "parent_material_path must be explicitly provided when create_material=True"
        )

    if not all(
        type(v) is bool
        for v in (create_material, assign_material, save_assets, sync_browser, overwrite)
    ):
        raise TypeError(
            "create_material, assign_material, save_assets, sync_browser and overwrite must be bool"
        )
    # 预检无副作用, 缺失最后一张贴图或任一目标冲突时也不创建目录或启动任务
    folder = _normalize_content_folder(dest_content_folder)
    manifest, base_dir = load_vat_manifest(vat_json_path)
    files = _source_files(manifest, base_dir)
    parameters = _material_parameters(manifest, use_legacy_bounds, auto_playback, playback_speed)
    parent = _preflight_parent(parent_material_path, parameters) if create_material else None
    source = os.path.normcase(str(Path(vat_json_path).resolve()))
    targets = _asset_targets(files, folder, parent, source)
    if create_material:
        _check_parent_chain(parent, targets["mi"])
    _authorize_overwrite(targets, overwrite, confirm)

    _ensure_content_folder(folder)
    assets = _import_assets(files, targets, manifest, parent, parameters, assign_material)
    checks, decoded_bounds = _run_in_editor_checks(
        assets, manifest, parent, parameters, assign_material
    )
    paths = {role: asset.get_path_name() for role, asset in assets.items()}
    save_status, save_results = _save_checked_assets(paths.values(), checks, save_assets)
    if sync_browser and all(c["passed"] for c in checks):
        try:
            unreal.EditorAssetLibrary.sync_browser_to_objects(list(paths.values()))
        except Exception as exc:
            _record(checks, "sync_browser", None, exc)

    return {
        "passed": all(c["passed"] for c in checks),
        "assets": {
            "mesh": paths["mesh"],
            "material_instance": paths.get("mi"),
            "position_texture": paths["position"],
            "rotation_texture": paths.get("rotation"),
        },
        "save_status": save_status,
        "material_status": "checked" if create_material else "not_requested",
        "save_results": save_results,
        "decoded_bounds": decoded_bounds,
        "checks": checks,
    }


def _fs_path_to_game_path(fs_path, content_root):
    """将 UE Content 目录下的本地文件夹路径转换为 /Game/... 资产目录路径

    fs_path 用户在系统文件夹选择器中选中的本地目录路径
    content_root UE 工程的本地 Content 根目录绝对路径
    返回 标准化后的 /Game 或 /Game/... 路径, 不在 Content 内时抛出 ValueError
    """
    root = Path(content_root).resolve()
    target = Path(fs_path).resolve()
    try:
        rel = target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Selected folder must be inside UE Content directory: {root}") from exc
    parts = [p for p in rel.parts if p and p != "."]
    return "/Game" if not parts else "/Game/" + "/".join(parts)


def _validate_subfolder_name(name):
    """校验新建 UE Content 子文件夹名仅含字母/数字/下划线, 拦截路径穿越与 UE 非法包名字符"""
    cleaned = (name or "").strip()
    if not cleaned or not re.fullmatch(r"[A-Za-z0-9_]+", cleaned):
        raise ValueError("文件夹名仅允许字母、数字与下划线 (不可含空格、斜杠或 ..)")
    return cleaned


def _get_content_root():
    """获取当前 UE 工程本地 Content 根目录绝对 Path"""
    raw = unreal.Paths.project_content_dir()
    if hasattr(unreal.Paths, "convert_relative_path_to_full"):
        raw = unreal.Paths.convert_relative_path_to_full(raw)
    return Path(raw).resolve()


def _normalize_cb_folder(raw_path):
    """把 UE Content Browser 返回的 /All/Game/... 或 /Game/... 标准化为 /Game/..."""
    p = str(raw_path or "").strip()
    if p.startswith("/All/Game"):
        p = p[len("/All") :]
    if p.startswith("/Game"):
        try:
            return _normalize_content_folder(p)
        except ValueError:
            return ""
    return ""


def _emit_warning(message):
    """只在游戏线程写 UE 日志"""
    getattr(unreal, "log_warning", print)(f"OpenVAT: {message}")


def _on_dialog_thread():
    """当前调用是否位于 Tk 窗口线程"""
    thread = _ui_bridge["thread"]
    return thread is not None and thread is threading.current_thread()


def _warn(message):
    # 目录扫描在 Tk 线程, 再把日志送回游戏线程会卡住窗口, 也可能和 Tcl 回收死锁
    if _on_dialog_thread():
        sys.stderr.write(f"OpenVAT: {message}\n")
    else:
        _emit_warning(message)


def _detect_cb_folder(eul):
    """兼容 UE4.26/UE5 读取 Content Browser 当前选中目录"""
    for getter in (
        "get_current_content_browser_path",
        "get_selected_folder_paths",
        "get_selected_path_view_folder_paths",
    ):
        fn = getattr(eul, getter, None)
        if fn is None:
            continue
        try:
            val = fn()
            # UE Array 不继承 list, 单个 Name 和 str 又不能按字符遍历
            try:
                values = (val,) if isinstance(val, str) else iter(val)
            except TypeError:
                values = (val,)
            for value in values:
                norm = _normalize_cb_folder(value)
                if norm:
                    return norm
        except Exception as exc:
            _warn(f"{getter}: {exc}")
    return ""


def _detect_editor_defaults():
    """读取 UE Content Browser 当前选中目录或选中资产所在目录与父材质, 兼容 UE4/UE5"""
    dest = "/Game/VAT"
    parent_mat = ""
    if unreal is None:
        return dest, parent_mat
    eul = getattr(unreal, "EditorUtilityLibrary", None)
    if eul is None:
        return dest, parent_mat

    dest = _detect_cb_folder(eul)
    # 只查 AssetData, 缺失 API 时也不调用 get_selected_assets 触发大批资产加载
    try:
        for data in getattr(eul, "get_selected_asset_data", lambda: ())() or ():
            pkg_path = str(data.package_name)
            if not dest:
                dest = _normalize_cb_folder(pkg_path.rsplit("/", 1)[0])
            class_path = getattr(data, "asset_class_path", None)
            cls = getattr(class_path, "asset_name", None) or getattr(data, "asset_class", "")
            if str(cls) in ("Material", "MaterialInstanceConstant"):
                parent_mat = pkg_path
                break
    except Exception as exc:
        _warn(f"get_selected_asset_data: {exc}")
    return dest or "/Game/VAT", parent_mat


_PLAYBACK_MODES = {"按清单": None, "自动": True, "手动": False}


def _speed_enabled(state):
    return state["create_mi"].get() and _PLAYBACK_MODES[state["auto_play"].get()] is not False


def _execute_dialog_import(root, messagebox, state):
    """校验弹窗表单并执行 import_vat_asset, 成功返回验收报告, 失败弹窗提示并返回 None"""
    jpath = state["json"].get().strip()
    if not jpath:
        messagebox.showwarning("Missing File", "请先选择 *.vat.json 清单文件。", parent=root)
        return None
    create_mi = bool(state["create_mi"].get())
    parent_path = state["mat"].get().strip()
    if create_mi and not parent_path:
        messagebox.showwarning(
            "Missing Parent Material",
            "勾选创建材质实例时请填写父材质路径, 或取消勾选仅导入模型与贴图。",
            parent=root,
        )
        return None
    try:
        speed = float(state["speed"].get().strip() or "1.0") if _speed_enabled(state) else 1.0
        _number(speed, "Playback Speed")
    except ValueError:
        messagebox.showerror("Invalid Speed", "播放速度倍率必须为数字。", parent=root)
        return None

    # 先在 Tk 线程读完变量, 游戏线程不能访问 StringVar
    dest = state["dest"].get().strip()
    playback = _PLAYBACK_MODES[state["auto_play"].get()] if create_mi else None

    def run_import():
        # 覆盖确认发生在游戏线程, 使用引擎对话框, 不再从该线程调用 Tk
        return import_vat_asset(
            vat_json_path=jpath,
            dest_content_folder=dest,
            parent_material_path=parent_path,
            create_material=create_mi,
            auto_playback=playback,
            playback_speed=speed,
            assign_material=create_mi,
            save_assets=True,
            sync_browser=True,
            _confirm_overwrite=lambda paths: _editor_confirm(
                "确认覆盖 OpenVAT 资产",
                "以下资产属于同一清单, 覆盖将修改当前资产, 无法自动回滚。是否继续?\n"
                + "\n".join(paths),
            ),
        )

    try:
        rep = _call_editor(run_import)
    except _ImportCancelled:
        return None
    except Exception as exc:
        messagebox.showerror(
            "Import Failed", f"{exc}\n已导入的资产可能仍有未保存的改动。", parent=root
        )
        return None
    summary = f"Mesh: {rep['assets']['mesh']}\n保存状态: {rep['save_status']}"
    if rep["passed"]:
        messagebox.showinfo("Import Succeeded", summary, parent=root)
    else:
        errors = [
            f"[{c['status']}] {c['name']}: {c['detail']}" for c in rep["checks"] if not c["passed"]
        ]
        _warn("\n".join(errors))
        messagebox.showerror("Import Failed", summary + "\n" + "\n".join(errors[:5]), parent=root)
    return rep


def _browse_manifest(root, filedialog, state, default_json_dir):
    """选择 *.vat.json 清单: 优先调用 UE 原生 C++ 文件选择框 (规避 Windows COM 冲突), 否则回退 Tk"""
    picked = ""
    try:

        def use_native_picker():
            picker = getattr(unreal, "CAFilePickerStatics", None) if unreal is not None else None
            if picker is None or not hasattr(picker, "ca_open_file_picker"):
                return None
            return str(
                picker.ca_open_file_picker(
                    "OpenVAT Manifest (*.vat.json)|*.vat.json|JSON Files (*.json)|*.json"
                )
                or ""
            ).strip()

        picked = _call_editor(use_native_picker)
        if picked is None:
            cur = state["json"].get().strip()
            init_dir = (
                str(Path(cur).parent)
                if cur and Path(cur).parent.is_dir()
                else (default_json_dir or None)
            )
            picked = filedialog.askopenfilename(
                parent=root,
                title="选择 OpenVAT *.vat.json 清单文件",
                initialdir=init_dir,
                filetypes=[("OpenVAT Manifest", "*.vat.json"), ("JSON Files", "*.json")],
            )
    finally:
        root.deiconify()
    if picked:
        state["json"].set(picked)


def _list_subfolders(fs_dir):
    """使用 os.scandir 零额外 stat 枚举单层子目录名 (跳过隐藏与 _svn 目录, 毫秒级响应)"""
    names = []
    try:
        with os.scandir(fs_dir) as it:
            for entry in it:
                if not entry.name.startswith((".", "_svn")) and entry.is_dir(follow_symlinks=False):
                    names.append(entry.name)
    except OSError as exc:
        _warn(f"无法读取目录 {fs_dir}: {exc}")
        raise
    return sorted(names, key=str.lower)


def _populate_tree_node(tree, node_fs, parent_id, fs_dir, loaded_nodes):
    """纯懒加载展开单层子节点, 绝不预扫描孙目录以免在大项目中触发海量磁盘 IO"""
    names = _list_subfolders(fs_dir)
    # Tk 会级联删除子树, Python 侧索引和焦点也必须同步清除
    children = tree.get_children(parent_id)
    pending = list(children)
    removed = set()
    while pending:
        node = pending.pop()
        pending.extend(tree.get_children(node))
        removed.add(node)
        node_fs.pop(node, None)
    loaded_nodes.difference_update(removed)
    if removed.intersection(tree.selection()) or tree.focus() in removed:
        tree.selection_set(parent_id)
        tree.focus(parent_id)
    if children:
        tree.delete(*children)
    for sub_name in names:
        sub_fs = fs_dir / sub_name
        cid = tree.insert(parent_id, "end", text=sub_name)
        node_fs[cid] = sub_fs
        # 仅放轻量占位节点而不提前扫描 sub_fs, 等用户真正点击展开该目录时再加载
        tree.insert(cid, "end", text="...")
    loaded_nodes.add(parent_id)


def _expand_tree_to_game_path(tree, node_fs, root_id, content_root, game_path, loaded_nodes):
    """沿当前目标路径逐级展开目录树并高亮定位 (仅扫描路径上的少数层级, 不碰其他大目录)"""
    try:
        norm = _normalize_content_folder(game_path)
    except ValueError:
        return root_id
    parts = [p for p in norm[len("/Game") :].split("/") if p]
    cur_id = root_id
    cur_fs = content_root
    for part in parts:
        if cur_id not in loaded_nodes:
            _populate_tree_node(tree, node_fs, cur_id, cur_fs, loaded_nodes)
        match_id = None
        for cid in tree.get_children(cur_id):
            if tree.item(cid, "text").lower() == part.lower():
                match_id = cid
                break
        if match_id is None:
            break
        tree.item(cur_id, open=True)
        cur_id = match_id
        cur_fs = node_fs[cur_id]
    tree.selection_set(cur_id)
    tree.focus(cur_id)
    tree.see(cur_id)
    return cur_id


def _create_scrolled_treeview(win, tk, ttk, style_name, row_h, *, fix_tag_map=False):
    """创建带高分屏自适应行高与纵横双滚动条的 Treeview 容器 (供目录树与材质树复用)"""
    from tkinter import font as tkfont

    style = ttk.Style(win)
    style.configure(style_name, rowheight=row_h)
    if fix_tag_map:
        # 兼容 UE4.26 内置 Tcl/Tk 8.6.9: 移除 !disabled/!selected 覆盖项使 tag background 浅灰底色生效
        for opt in ("foreground", "background"):
            kept = [
                e
                for e in style.map("Treeview", query_opt=opt)
                if e[:2] != ("!disabled", "!selected")
            ]
            style.map(style_name, **{opt: kept})

    frame = tk.Frame(win)
    frame.pack(fill="both", expand=True, padx=10, pady=4)
    tree = ttk.Treeview(frame, show="tree", style=style_name, selectmode="browse")
    font = tkfont.Font(root=win, name="TkDefaultFont", exists=True)

    def fit_selected(_event):
        # Treeview 不会随文本自动加宽 #0 列, 只测选中行以免遍历整棵项目树
        item = tree.focus()
        if not item:
            return
        width = font.measure(tree.item(item, "text")) + row_h
        while item:
            width += row_h
            item = tree.parent(item)
        if width > tree.column("#0", "minwidth"):
            tree.column("#0", minwidth=width, width=max(width, tree.column("#0", "width")))

    tree.bind("<<TreeviewSelect>>", fit_selected)
    ybar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    xbar = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
    tree.grid(row=0, column=0, sticky="nsew")
    ybar.grid(row=0, column=1, sticky="ns")
    xbar.grid(row=1, column=0, sticky="ew")
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    return tree


def _ask_subfolder(win, simpledialog, messagebox):
    raw_name = simpledialog.askstring(
        "新建子目录", "请输入新文件夹名称 (字母/数字/下划线):", parent=win
    )
    if raw_name is not None:
        try:
            return _validate_subfolder_name(raw_name)
        except ValueError as exc:
            messagebox.showwarning("文件夹名称无效", str(exc), parent=win)
    return None


def _pick_ue_folder_popup(root, tk, ttk, simpledialog, messagebox, state, content_root):
    """在窗口内弹出极速懒加载 UE /Game 目录树浏览器 (自适应高分屏行高, 零孙目录预扫)"""
    from tkinter import font as tkfont

    line_h = tkfont.Font(root=root, name="TkDefaultFont", exists=True).metrics("linespace")
    row_h = max(28, int(line_h * 1.6))

    win = tk.Toplevel(root)
    win.title("选择 UE Content 目标目录 (/Game)")
    win.geometry(f"{max(600, line_h * 28)}x{max(480, line_h * 22)}")
    win.transient(root)
    win.lift()

    cur_label = tk.StringVar(win, value=state["dest"].get().strip() or "/Game")
    tk.Label(win, textvariable=cur_label, anchor="w").pack(fill="x", padx=10, pady=(8, 4))

    tree = _create_scrolled_treeview(win, tk, ttk, "VATFolder.Treeview", row_h)

    root_id = tree.insert("", "end", text="/Game", open=True)
    node_fs = {root_id: content_root}
    loaded_nodes = set()
    _populate_tree_node(tree, node_fs, root_id, content_root, loaded_nodes)
    _expand_tree_to_game_path(tree, node_fs, root_id, content_root, cur_label.get(), loaded_nodes)

    def on_open(_event):
        sel = tree.focus()
        if sel in node_fs and sel not in loaded_nodes:
            _populate_tree_node(tree, node_fs, sel, node_fs[sel], loaded_nodes)

    def on_select(_event):
        sel = tree.focus()
        if sel in node_fs:
            cur_label.set(_fs_path_to_game_path(node_fs[sel], content_root))

    def create_subfolder():
        sel = tree.focus()
        if sel not in node_fs:
            return
        base_fs = node_fs[sel]
        safe_name = _ask_subfolder(win, simpledialog, messagebox)
        if not safe_name:
            return
        new_fs = base_fs / safe_name
        new_path = _fs_path_to_game_path(new_fs, content_root)
        new_fs.mkdir(exist_ok=True)
        _populate_tree_node(tree, node_fs, sel, base_fs, loaded_nodes)
        _expand_tree_to_game_path(tree, node_fs, root_id, content_root, new_path, loaded_nodes)
        cur_label.set(new_path)

    def confirm():
        sel = tree.focus()
        if sel in node_fs and sel in tree.selection():
            state["dest"].set(_fs_path_to_game_path(node_fs[sel], content_root))
            win.destroy()

    # 保持双击自然展开/收起文件夹, 点击“确定”按钮确认最终目标目录
    tree.bind("<<TreeviewOpen>>", on_open)
    tree.bind("<<TreeviewSelect>>", on_select, add="+")

    btns = tk.Frame(win)
    btns.pack(fill="x", padx=10, pady=8)
    tk.Button(btns, text="新建子目录...", command=create_subfolder).pack(side="left")
    tk.Button(btns, text="取消", width=10, command=win.destroy).pack(side="right", padx=(6, 0))
    tk.Button(btns, text="确定", width=12, command=confirm).pack(side="right")


def _list_project_materials():
    """只根据材质名中的 VAT 单词排序, 不将 Private 等子串误判为 VAT"""
    ar = unreal.AssetRegistryHelpers.get_asset_registry()
    if hasattr(unreal, "TopLevelAssetPath"):
        classes = {"class_paths": [unreal.TopLevelAssetPath("/Script/Engine", "Material")]}
    else:
        classes = {"class_names": ["Material"]}
    flt = unreal.ARFilter(package_paths=["/Game"], recursive_paths=True, **classes)
    paths = {str(ad.package_name) for ad in ar.get_assets(flt)}
    token = re.compile(r"(?:^|[\W_])vat(?:$|[\W_])", re.IGNORECASE)
    return sorted(
        paths,
        key=lambda p: (not token.search(p.rsplit("/", 1)[-1]), p.lower()),
    )


class _MaterialTree:
    """仅对展开的目录创建 Tcl 节点, 超大平铺目录按页展开"""

    page_size = 150

    def __init__(self, tree):
        self.tree = tree
        self.leaves = {}
        self.pending = {}
        tree.bind("<<TreeviewOpen>>", self.open_folder)

    def clear(self):
        self.leaves.clear()
        self.pending.clear()
        children = self.tree.get_children("")
        if children:
            self.tree.delete(*children)
        self.tree.focus("")

    def open_folder(self, _event):
        node = self.tree.focus()
        if node in self.pending:
            self.tree.delete(*self.tree.get_children(node))
            self._populate(node, self.pending.pop(node), False)

    def _populate(self, parent, entries, expand):
        for i, ((label, folder), item) in enumerate(entries):
            if i == self.page_size:
                more = self.tree.insert(parent, "end", text="更多...")
                self.pending[more] = entries[i:]
                self.tree.insert(more, "end", text="...")
                break
            if not folder:
                node = self.tree.insert(parent, "end", text=label, tags=("mat_file",))
                self.leaves[node] = item
            else:
                node = self.tree.insert(parent, "end", text=label, open=expand)
                if expand:
                    self._populate(node, list(item.items()), True)
                else:
                    self.pending[node] = list(item.items())
                    self.tree.insert(node, "end", text="...")

    def refresh(self, paths, keyword):
        self.clear()
        kw = keyword.strip().lower()
        folders = {}
        matches = [p for p in paths if not kw or kw in p.lower()]
        if not matches:
            return
        for path in matches:
            branch = folders
            parts = path.split("/")[2:]
            for name in parts[:-1]:
                branch = branch.setdefault((name, True), {})
            branch[(parts[-1], False)] = path
        # 允许同一层的包与子目录同名
        root = self.tree.insert("", "end", text="/Game", open=True)
        expand = bool(kw) and len(matches) <= self.page_size
        self._populate(root, list(folders.items()), expand)
        if expand and self.leaves:
            first = next(iter(self.leaves))
            self.tree.selection_set(first)
            self.tree.focus(first)
            self.tree.see(first)

    def selection(self, event=None):
        node = self.tree.focus()
        if event is not None and self.tree.identify_row(event.y) != node:
            return None
        return self.leaves.get(node) if node in self.tree.selection() else None


def _bind_material_search(win, tree, search, label, paths, destination, button):
    """输入时立即作废旧选择, 防抖仅延迟重建; 窗口销毁时注销 trace 和计时器"""
    model = _MaterialTree(tree)
    timer = None

    def on_select(_event=None):
        path = model.selection() if timer is None else None
        label.set(path or "请选择具体材质节点")
        button.configure(state="normal" if path else "disabled")

    def refresh():
        nonlocal timer
        timer = None
        model.refresh(paths, search.get())
        on_select()

    def schedule(*_args):
        nonlocal timer
        if timer is not None:
            win.after_cancel(timer)
        model.clear()
        timer = win.after(120, refresh)
        on_select()

    def confirm(event=None):
        path = model.selection(event) if timer is None else None
        if path:
            destination.set(path)
            win.destroy()

    def cleanup(event):
        if event.widget is win:
            if timer is not None:
                win.after_cancel(timer)
            search.trace_remove("write", trace)

    trace = search.trace_add("write", schedule)
    win.bind("<Destroy>", cleanup)
    tree.bind("<<TreeviewSelect>>", on_select, add="+")
    tree.bind("<Double-1>", confirm)
    button.configure(command=confirm)
    refresh()


def _pick_parent_material_popup(root, tk, ttk, state):
    """在窗口内弹出按目录层级组织的 UE 父材质树选择器 (支持 120ms 防抖搜索与浅灰文件高亮)"""
    from tkinter import font as tkfont

    line_h = tkfont.Font(root=root, name="TkDefaultFont", exists=True).metrics("linespace")
    row_h = max(28, int(line_h * 1.6))

    # 注册表查询在游戏线程执行, 失败时不创建带独占焦点的空窗口
    all_mats = _call_editor(_list_project_materials)
    win = tk.Toplevel(root)
    win.title("选择 UE 父材质 (按目录层级浏览 / 支持关键词搜索)")
    win.geometry(f"{max(680, line_h * 34)}x{max(500, line_h * 22)}")
    win.transient(root)
    win.lift()

    search_var = tk.StringVar(win, value="VAT")
    cur_label = tk.StringVar(win, value=state["mat"].get().strip() or "请选择具体材质节点")

    top = tk.Frame(win)
    top.pack(fill="x", padx=10, pady=(8, 4))
    tk.Label(top, text="搜索过滤:").pack(side="left")
    ent = tk.Entry(top, textvariable=search_var)
    ent.pack(side="left", fill="x", expand=True, padx=6)
    tk.Button(top, text="显示全部目录", command=lambda: search_var.set("")).pack(side="right")

    tk.Label(win, textvariable=cur_label, anchor="w").pack(fill="x", padx=10, pady=(0, 4))

    tree = _create_scrolled_treeview(win, tk, ttk, "VATMat.Treeview", row_h, fix_tag_map=True)
    tree.tag_configure("mat_file", background="#EFEFEF")

    ent.focus_set()

    btns = tk.Frame(win)
    btns.pack(fill="x", padx=10, pady=8)
    tk.Button(btns, text="取消", width=10, command=win.destroy).pack(side="right", padx=(6, 0))
    button = tk.Button(btns, text="确定", width=12)
    button.pack(side="right")
    _bind_material_search(win, tree, search_var, cur_label, all_mats, state["mat"], button)


def _slate_tick_api():
    """返回 (注册, 注销), UE4.26 与 UE5 都把回调放在 unreal 模块上"""
    if unreal is None:
        return None
    register = getattr(unreal, "register_slate_post_tick_callback", None)
    unregister = getattr(unreal, "unregister_slate_post_tick_callback", None)
    if callable(register) and callable(unregister):
        return register, unregister
    return None


def _call_editor(fn, *args):
    """Tk 线程把 unreal 工作交给游戏线程, 游戏线程上的调用直接执行"""
    if not _on_dialog_thread():
        return fn(*args)
    done = queue.Queue()
    _ui_bridge["jobs"].put((fn, args, done))
    value, error = done.get()
    if error is not None:
        raise error
    return value


def _jobs_pending():
    jobs = _ui_bridge["jobs"]
    return jobs is not None and not jobs.empty()


def _drain_editor_jobs():
    """执行已经排队的 unreal 任务, 异常原样交还等待中的 Tk 线程"""
    jobs = _ui_bridge["jobs"]
    if jobs is None:
        return
    while True:
        try:
            fn, args, done = jobs.get_nowait()
        except queue.Empty:
            break
        try:
            done.put((fn(*args), None))
        except Exception as exc:
            done.put((None, exc))


def _release_tick_if_dialog_closed():
    """ident 在 start 之前是 None, 线程退出后仍保留, 避免首帧误注销尚未启动的窗口"""
    thread = _ui_bridge["thread"]
    handle = _ui_bridge["tick"]
    if (
        handle is not None
        and thread is not None
        and thread.ident is not None
        and not thread.is_alive()
    ):
        _ui_bridge["tick"] = None
        _ui_bridge["thread"] = None
        unreal.unregister_slate_post_tick_callback(handle)


def _editor_user32():
    """单独加载 user32, 避免改进程里已经设置过的函数签名"""
    import ctypes
    from ctypes import wintypes

    dll = getattr(_editor_user32, "dll", None)
    if dll is None:
        dll = ctypes.WinDLL("user32", use_last_error=True)
        dll.SetTimer.argtypes = [
            wintypes.HWND,
            ctypes.c_void_p,
            wintypes.UINT,
            ctypes.c_void_p,
        ]
        dll.SetTimer.restype = ctypes.c_void_p
        dll.KillTimer.argtypes = [wintypes.HWND, ctypes.c_void_p]
        dll.KillTimer.restype = wintypes.BOOL
        _editor_user32.dll = dll
    return dll


def _kill_editor_timer():
    timer = _ui_bridge["timer"]
    _ui_bridge["timer"] = None
    if type(timer) is not int or timer == 0:
        return
    _editor_user32().KillTimer(None, timer)


def _schedule_editor_jobs():
    """用线程计时器把任务推迟到当前 Slate 回调返回之后"""
    import ctypes
    from ctypes import wintypes

    if _ui_bridge["timer_proc"] is None:
        proto = ctypes.WINFUNCTYPE(
            None, wintypes.HWND, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD
        )

        def _proc(_hwnd, _msg, _event, _elapsed):
            try:
                _editor_timer_fired()
            except Exception:
                sys.stderr.write(f"OpenVAT 编辑器任务异常:\n{traceback.format_exc()}\n")

        # 必须留住回调对象, 否则计时器触发时函数指针已经失效
        _ui_bridge["timer_proc"] = proto(_proc)
    timer_id = _editor_user32().SetTimer(None, None, 1, _ui_bridge["timer_proc"])
    if not timer_id:
        _ui_bridge["timer"] = None
        _editor_timer_fired()
        return
    if _ui_bridge["timer"] is True:
        _ui_bridge["timer"] = timer_id


def _editor_timer_fired():
    """在消息循环里执行排队任务; 若仍处于 Slate 回调则只标记下一次"""
    _kill_editor_timer()
    if _ui_bridge["in_tick"] or _ui_bridge["busy"]:
        _ui_bridge["again"] = True
        return
    _ui_bridge["busy"] = True
    try:
        _drain_editor_jobs()
    finally:
        _ui_bridge["busy"] = False
    if _jobs_pending() and _ui_bridge["schedule"] is not None:
        _ui_bridge["timer"] = True
        _ui_bridge["schedule"]()
    else:
        _release_tick_if_dialog_closed()


def _editor_confirm(title, message):
    """在游戏线程弹出是否确认, 缺少对话框接口时拒绝覆盖"""
    dialog = getattr(unreal, "EditorDialog", None)
    msg_type = getattr(getattr(unreal, "AppMsgType", None), "YES_NO", None)
    yes = getattr(getattr(unreal, "AppReturnType", None), "YES", None)
    show = getattr(dialog, "show_message", None)
    if not callable(show) or msg_type is None or yes is None:
        _emit_warning(message)
        return False
    return show(title, message, msg_type) == yes


def _run_editor_jobs(_delta):
    """Slate 回调只负责登记任务, 真正的导入留到回调返回后的计时器"""
    if _ui_bridge["busy"]:
        return
    schedule = _ui_bridge["schedule"]
    if schedule is None:
        _ui_bridge["busy"] = True
        try:
            _drain_editor_jobs()
            _release_tick_if_dialog_closed()
        finally:
            _ui_bridge["busy"] = False
        return
    _ui_bridge["in_tick"] = True
    try:
        if _jobs_pending() and not _ui_bridge["timer"]:
            _ui_bridge["timer"] = True
            schedule()
        elif not _jobs_pending():
            _release_tick_if_dialog_closed()
    finally:
        _ui_bridge["in_tick"] = False
        if _ui_bridge["again"]:
            _ui_bridge["again"] = False
            if _jobs_pending() and not _ui_bridge["timer"]:
                _ui_bridge["timer"] = True
                schedule()


def _ensure_tcl_env():
    """UE 自带 Python 未设置 Tcl 库路径时补上, 避免后台线程创建窗口失败"""
    tcl_root = Path(sys.prefix) / "tcl"
    for var, sub in (("TCL_LIBRARY", "tcl8.6"), ("TK_LIBRARY", "tk8.6")):
        path = tcl_root / sub
        if var not in os.environ and path.is_dir():
            os.environ[var] = str(path)


def _dialog_thread(context):
    """Tk 的 mainloop 只运行在这条线程, 结束后在本线程回收 Tcl 变量"""
    try:
        _ensure_tcl_env()
        _run_dialog_window(context)
    except Exception:
        sys.stderr.write(f"OpenVAT 导入窗口异常:\n{traceback.format_exc()}\n")
    finally:
        _ui_bridge["root"] = None
        gc.collect()


def _run_dialog_window(context):
    """在 Tk 线程创建导入窗口并运行自己的消息循环, 不调用 unreal"""
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    content_root = context["content_root"]
    default_json_dir = context["default_json_dir"]
    root = tk.Tk()
    root._openvat_importer = True
    # UE 嵌入 Python 时没有可见终端, Tk 默认异常处理会让选择器看起来无响应
    root.report_callback_exception = lambda _cls, exc, _tb: messagebox.showerror(
        "OpenVAT", str(exc), parent=root
    )
    root.title("OpenVAT 3.0 One-Click Importer")
    # 允许横向拉伸并由 Tk 按当前系统 DPI 自动计算窗口尺寸, 避免高分屏 (150%/200%) 裁掉右侧按钮列
    root.resizable(True, False)
    root.columnconfigure(1, weight=1)
    root.deiconify()

    state = {
        "json": tk.StringVar(root, value=""),
        "dest": tk.StringVar(root, value=context["default_dest_folder"] or context["cb_dest"]),
        "mat": tk.StringVar(root, value=context["default_parent_material"] or context["cb_mat"]),
        "create_mi": tk.BooleanVar(root, value=True),
        "auto_play": tk.StringVar(root, value="按清单"),
        "speed": tk.StringVar(root, value="1.0"),
    }
    mat_widgets = []

    def toggle_material_fields():
        widget_state = "normal" if state["create_mi"].get() else "disabled"
        for w in mat_widgets:
            w.configure(state=widget_state)
        ent_speed.configure(state="normal" if _speed_enabled(state) else "disabled")

    def on_confirm():
        if _execute_dialog_import(root, messagebox, state) is not None:
            root.destroy()

    pad = {"padx": 6, "pady": 6}
    tk.Label(root, text="*.vat.json 清单:").grid(row=0, column=0, sticky="w", **pad)
    tk.Entry(root, textvariable=state["json"], width=38).grid(row=0, column=1, sticky="ew", **pad)
    tk.Button(
        root,
        text="选择清单...",
        command=lambda: _browse_manifest(root, filedialog, state, default_json_dir),
    ).grid(row=0, column=2, sticky="ew", **pad)

    tk.Label(root, text="UE 目标目录:").grid(row=1, column=0, sticky="w", **pad)
    tk.Entry(root, textvariable=state["dest"], width=38).grid(row=1, column=1, sticky="ew", **pad)
    tk.Button(
        root,
        text="选择目录...",
        command=lambda: _pick_ue_folder_popup(
            root, tk, ttk, simpledialog, messagebox, state, content_root
        ),
    ).grid(row=1, column=2, sticky="ew", **pad)

    chk_mi = tk.Checkbutton(
        root,
        text="同时一键创建并绑定材质实例 (取消勾选则仅导入模型与贴图)",
        variable=state["create_mi"],
        command=toggle_material_fields,
    )
    chk_mi.grid(row=2, column=0, columnspan=3, sticky="w", padx=8, pady=4)

    tk.Label(root, text="父材质路径:").grid(row=3, column=0, sticky="w", **pad)
    ent_mat = tk.Entry(root, textvariable=state["mat"], width=38)
    ent_mat.grid(row=3, column=1, sticky="ew", **pad)
    btn_mat = tk.Button(
        root,
        text="选择材质...",
        command=lambda: _pick_parent_material_popup(root, tk, ttk, state),
    )
    btn_mat.grid(row=3, column=2, sticky="ew", **pad)

    tk.Label(root, text="播放速度倍率:").grid(row=4, column=0, sticky="w", **pad)
    ent_speed = tk.Entry(root, textvariable=state["speed"], width=12)
    ent_speed.grid(row=4, column=1, sticky="w", **pad)

    modes = tk.Frame(root)
    modes.grid(row=5, column=0, columnspan=3, sticky="w", padx=8, pady=4)
    mat_widgets.extend([ent_mat, btn_mat])
    for mode in _PLAYBACK_MODES:
        choice = tk.Radiobutton(
            modes,
            text=mode,
            value=mode,
            variable=state["auto_play"],
            command=toggle_material_fields,
        )
        choice.pack(side="left", padx=6)
        mat_widgets.append(choice)
    tk.Label(
        root,
        text="手动模式: 在 Sequencer 为 Display Frame 打关键帧, 完成时选 Keep State 保留末帧。",
    ).grid(row=6, column=0, columnspan=3, sticky="w", padx=8, pady=4)
    toggle_material_fields()

    btns = tk.Frame(root)
    btns.grid(row=7, column=0, columnspan=3, pady=12)
    tk.Button(btns, text="开始导入", width=18, command=on_confirm).pack(side="left", padx=8)
    tk.Button(btns, text="取消", width=10, command=root.destroy).pack(side="left", padx=8)

    # 根据实际 DPI 计算所需最小宽高, 确保全部按钮列完整露出
    root.update_idletasks()
    req_w = root.winfo_reqwidth() + 24
    req_h = root.winfo_reqheight() + 12
    root.geometry(f"{req_w}x{req_h}")
    root.minsize(req_w, req_h)
    _ui_bridge["root"] = root
    root.after(100, lambda: _poll_dialog(root))
    root.mainloop()


def _poll_dialog(root):
    """在 Tk 线程把已打开的窗口重新带到前面, 窗口关闭后停止计时"""
    try:
        if not root.winfo_exists():
            return
        commands = _ui_bridge["commands"]
        if commands is not None:
            while True:
                try:
                    command = commands.get_nowait()
                except queue.Empty:
                    break
                if command == "lift":
                    root.deiconify()
        root.after(100, lambda: _poll_dialog(root))
    except Exception:
        return


def open_import_dialog(
    *,
    default_dest_folder="",
    default_parent_material="",
    default_json_dir="",
    non_blocking=False,
):
    """在后台线程打开导入窗口, 立即返回, 导入结果由窗口自己提示

    编辑器主线程只通过 Slate 回调执行 unreal 操作
    没有该回调时拒绝打开窗口, 避免 mainloop 占住编辑器
    non_blocking 仅为兼容已注册菜单, 两种调用都不阻塞
    """
    if unreal is None:
        raise RuntimeError("open_import_dialog must be executed inside Unreal Engine Python")
    if not non_blocking:
        _emit_warning("导入窗口在后台运行, 结果在窗口中显示, 不再阻塞编辑器")
    api = _slate_tick_api()
    if api is None:
        raise RuntimeError(
            "当前引擎没有 Slate 刷新回调, 不能打开导入窗口。请直接调用 import_vat_asset()"
        )
    thread = _ui_bridge["thread"]
    if thread is not None and thread.is_alive():
        _ui_bridge["commands"].put("lift")
        return None
    register, unregister = api
    old_tick = _ui_bridge["tick"]
    if old_tick is not None:
        unregister(old_tick)
        _ui_bridge["tick"] = None
    cb_dest, cb_mat = _detect_editor_defaults()
    context = {
        "content_root": _get_content_root(),
        "cb_dest": cb_dest,
        "cb_mat": cb_mat,
        "default_dest_folder": default_dest_folder,
        "default_parent_material": default_parent_material,
        "default_json_dir": default_json_dir,
    }
    _ui_bridge["jobs"] = queue.Queue()
    _ui_bridge["commands"] = queue.Queue()
    _ui_bridge["busy"] = False
    _ui_bridge["schedule"] = _schedule_editor_jobs
    _ui_bridge["timer"] = None
    _ui_bridge["again"] = False
    worker = threading.Thread(
        target=_dialog_thread, args=(context,), name="OpenVATImportTk", daemon=True
    )
    # 先记下线程再注册回调, 回调若在注册时立即执行也不会把未启动的窗口当成已退出
    _ui_bridge["thread"] = worker
    _ui_bridge["tick"] = register(_run_editor_jobs)
    try:
        worker.start()
    except Exception:
        handle = _ui_bridge["tick"]
        _ui_bridge["tick"] = None
        _ui_bridge["thread"] = None
        if handle is not None:
            unregister(handle)
        raise
    return None


def register_ue_menu(
    *,
    default_dest_folder="",
    default_parent_material="",
    default_json_dir="",
):
    """向 UE4/UE5 编辑器 File 菜单注册一键导入入口 (自动 reload 脚本确保始终运行最新版本)"""
    if unreal is None or not hasattr(unreal, "ToolMenus"):
        raise RuntimeError("register_ue_menu requires Unreal Engine with ToolMenus")

    menus = unreal.ToolMenus.get()
    file_menu = menus.find_menu("LevelEditor.MainMenu.File")
    if file_menu is None:
        raise RuntimeError("LevelEditor.MainMenu.File menu not found")

    if hasattr(file_menu, "remove_menu_entry"):
        file_menu.remove_menu_entry("FileLoadAndSave", "OpenVAT3ImportEntry")

    script_dir = str(Path(__file__).resolve().parent).replace("\\", "/")
    cmd = (
        f"import importlib, sys; "
        f"sys.path.insert(0, {script_dir!r}) if {script_dir!r} not in sys.path else None; "
        f"import ue_import_vat; importlib.reload(ue_import_vat); "
        f"ue_import_vat.open_import_dialog("
        f"default_dest_folder={default_dest_folder!r}, "
        f"default_parent_material={default_parent_material!r}, "
        f"default_json_dir={default_json_dir!r}, non_blocking=True)"
    )
    entry = unreal.ToolMenuEntry(
        name="OpenVAT3ImportEntry",
        type=unreal.MultiBlockType.MENU_ENTRY,
    )
    entry.set_label("Import OpenVAT 3.0 Asset...")
    entry.set_tool_tip(
        "Select a *.vat.json manifest to import mesh, textures, and optionally create Material Instance"
    )
    entry.set_string_command(
        unreal.ToolMenuStringCommandType.PYTHON,
        custom_type="",
        string=cmd,
    )
    file_menu.add_menu_entry("FileLoadAndSave", entry)
    menus.refresh_all_widgets()
    return True


if __name__ == "__main__" and unreal is not None:
    open_import_dialog(non_blocking=True)
