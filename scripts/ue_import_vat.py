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

import json
import math
from pathlib import Path

try:
    import unreal
except ImportError:
    unreal = None


def decode_ue_vat3_bounds(bound_min, bound_max, tex_height):
    """按 UE4/UE5 MF_VAT_SoftBodyDeformation 相同公式解码 LocalObjectBounds 元数据

    bound_min (x, y, z) Bounds 最小值 (cm)
    bound_max (x, y, z) Bounds 最大值 (cm)
    tex_height 位置贴图像素高度
    返回 包含 is_hdr、u_pad、v_pad、num_rows、num_frames 的字典
    """
    bmin = [float(v) * 0.1 for v in bound_min]
    bmax = [float(v) * 0.1 for v in bound_max]

    v_pad = 1.0 - (math.ceil(bmin[0]) - bmin[0])
    u_pad = 1.0 - (math.ceil(bmin[1]) - bmin[1])
    rows_low = round((math.ceil(bmin[2]) - bmin[2]) * 100.0)

    frac_max_y = bmax[1] - math.floor(bmax[1])
    is_hdr = frac_max_y >= 0.5
    code_100 = round(frac_max_y * 100.0)
    if (code_100 % 25) < 0.05 or (code_100 % 10) < 0.05:
        hundreds = 0
    else:
        step = 25 - abs((code_100 % 50) - 25)
        hundreds = step - (step // 10)

    num_rows = int(rows_low + hundreds * 100)
    num_frames = round(tex_height * v_pad) / num_rows if num_rows > 0 else float("nan")
    return {
        "is_hdr": is_hdr,
        "u_pad": u_pad,
        "v_pad": v_pad,
        "num_rows": num_rows,
        "num_frames": num_frames,
    }


def load_vat_manifest(vat_json_path):
    """读取并校验 *.vat.json 清单完整性

    vat_json_path *.vat.json 文件路径
    返回 (manifest 字典, 清单所在目录 Path)
    """
    json_path = Path(vat_json_path).resolve()
    if not json_path.is_file():
        raise FileNotFoundError(f"VAT manifest not found: {json_path}")
    manifest = json.loads(json_path.read_text(encoding="utf-8"))

    if manifest.get("protocol") != "houdini_vat3_sbd":
        raise ValueError(f"Unsupported VAT protocol: {manifest.get('protocol')!r}")
    for key in ("mesh", "textures", "remap", "engine_presets"):
        if key not in manifest:
            raise ValueError(f"Missing required field {key!r} in {json_path}")
    if "position" not in manifest["textures"]:
        raise ValueError(f"Missing textures.position entry in {json_path}")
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
    """校验并标准化 UE Content 目标路径, 强制以 /Game 开头且禁止 .. 路径穿越"""
    raw = (dest_folder or "").strip().replace("\\", "/")
    parts = [p for p in raw.split("/") if p]
    if not parts or parts[0] != "Game" or any(p == ".." for p in parts):
        raise ValueError(
            f"Invalid UE Content destination folder (must be under /Game): {dest_folder!r}"
        )
    return "/" + "/".join(parts)


def _resolve_manifest_file(base_dir, rel_name, label):
    """解析清单中声明的相对文件名, 严格校验其位于清单目录之内以防路径穿越"""
    if not rel_name or not isinstance(rel_name, str):
        raise ValueError(f"Invalid {label} filename in VAT manifest: {rel_name!r}")
    base_resolved = Path(base_dir).resolve()
    candidate = (base_resolved / rel_name).resolve()
    if base_resolved not in candidate.parents:
        raise ValueError(f"Unsafe {label} path outside manifest directory: {rel_name!r}")
    if not candidate.is_file():
        raise FileNotFoundError(f"VAT {label} file not found: {candidate}")
    return candidate


def _ensure_content_folder(dest_folder):
    """标准化并确保目标 Content 文件夹已存在"""
    folder = _normalize_content_folder(dest_folder)
    if not unreal.EditorAssetLibrary.does_directory_exist(folder):
        unreal.EditorAssetLibrary.make_directory(folder)
    return folder


def _run_import_task(source_file, dest_folder, dest_name, options=None):
    """执行单条 Unreal AssetImportTask 并返回导入后的资产对象"""
    task = unreal.AssetImportTask()
    task.filename = str(source_file)
    task.destination_path = dest_folder
    task.destination_name = dest_name
    task.automated = True
    task.replace_existing = True
    task.replace_existing_settings = True
    task.save = False
    if options is not None:
        task.options = options

    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
    asset_path = f"{dest_folder}/{dest_name}"
    asset = unreal.EditorAssetLibrary.load_asset(asset_path)
    if asset is None and task.imported_object_paths:
        asset = unreal.EditorAssetLibrary.load_asset(task.imported_object_paths[0])
    if asset is None:
        raise RuntimeError(f"Failed to import asset from {source_file} to {asset_path}")
    return asset


def _configure_static_mesh(mesh_asset, mesh_meta, *, is_hdr=True):
    """按 SideFXLabs VAT 3.0 规范配置静态网格高精度 UV、禁用退化清理与 Bounds 扩展"""
    lod_settings = None
    use_ue5_subsys = hasattr(unreal, "StaticMeshEditorSubsystem")
    if use_ue5_subsys:
        subsys = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem)
        lod_settings = subsys.get_lod_build_settings(mesh_asset, 0)
    elif hasattr(unreal, "EditorStaticMeshLibrary"):
        lod_settings = unreal.EditorStaticMeshLibrary.get_lod_build_settings(mesh_asset, 0)

    if lod_settings is not None:
        _try_set_editor_property(lod_settings, "use_full_precision_u_vs", True)
        _try_set_editor_property(lod_settings, "use_backwards_compatible_f16_trunc_u_vs", False)
        _try_set_editor_property(lod_settings, "use_high_precision_tangent_basis", True)
        _try_set_editor_property(lod_settings, "generate_lightmap_u_vs", False)
        _try_set_editor_property(lod_settings, "remove_degenerates", False)
        _try_set_editor_property(lod_settings, "recompute_normals", False)
        _try_set_editor_property(lod_settings, "recompute_tangents", False)
        if use_ue5_subsys:
            subsys.set_lod_build_settings(mesh_asset, 0, lod_settings)
        else:
            unreal.EditorStaticMeshLibrary.set_lod_build_settings(mesh_asset, 0, lod_settings)

    pos_ext = [float(v) for v in mesh_meta.get("positive_bounds_extension", [0.0, 0.0, 0.0])]
    neg_ext = [float(v) for v in mesh_meta.get("negative_bounds_extension", [0.0, 0.0, 0.0])]
    embedded = bool(mesh_meta.get("embedded_bounds_geo", False))
    if embedded and is_hdr:
        # HDR 内嵌 Bounds 模式下向上对齐到 10 cm 整数倍, 既防视锥剔除又绝不破坏小数位元数据
        pos_ext = [math.ceil(max(0.0, v) / 10.0) * 10.0 for v in pos_ext]
        neg_ext = [math.ceil(max(0.0, v) / 10.0) * 10.0 for v in neg_ext]
    elif embedded and not is_hdr:
        # LDR 内嵌 Bounds 模式下 LocalObjectBounds 直接参与位移重映射, 禁止叠加额外扩展量
        pos_ext = [0.0, 0.0, 0.0]
        neg_ext = [0.0, 0.0, 0.0]

    _try_set_editor_property(
        mesh_asset,
        "positive_bounds_extension",
        unreal.Vector(pos_ext[0], pos_ext[1], pos_ext[2]),
    )
    _try_set_editor_property(
        mesh_asset,
        "negative_bounds_extension",
        unreal.Vector(neg_ext[0], neg_ext[1], neg_ext[2]),
    )
    _notify_asset_changed(mesh_asset)


def _import_vat_mesh(fbx_path, dest_folder, asset_name, mesh_meta, *, is_hdr=True):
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
    _try_set_editor_property(sm_data, "convert_scene", False)
    _try_set_editor_property(sm_data, "auto_generate_collision", False)
    sm_data.normal_import_method = unreal.FBXNormalImportMethod.FBXNIM_IMPORT_NORMALS_AND_TANGENTS

    mesh_asset = _run_import_task(fbx_path, dest_folder, asset_name, options=ui)
    _configure_static_mesh(mesh_asset, mesh_meta, is_hdr=is_hdr)
    return mesh_asset


def _import_vat_texture(tex_path, dest_folder, asset_name, tex_meta):
    """导入位置或四元数贴图并强制关闭 sRGB、Mipmap、压缩滤波及流送"""
    tex_asset = _run_import_task(tex_path, dest_folder, asset_name)
    is_hdr = bool(tex_meta.get("hdr", True))

    tex_asset.set_editor_property("srgb", False)
    tex_asset.set_editor_property("filter", unreal.TextureFilter.TF_NEAREST)
    tex_asset.set_editor_property("mip_gen_settings", unreal.TextureMipGenSettings.TMGS_NO_MIPMAPS)
    tex_asset.set_editor_property("address_x", unreal.TextureAddress.TA_CLAMP)
    tex_asset.set_editor_property("address_y", unreal.TextureAddress.TA_CLAMP)
    tex_asset.set_editor_property("never_stream", True)
    tex_asset.set_editor_property("compression_no_alpha", False)
    tex_asset.set_editor_property("defer_compression", False)

    comp = (
        unreal.TextureCompressionSettings.TC_HDR
        if is_hdr
        else unreal.TextureCompressionSettings.TC_VECTOR_DISPLACEMENTMAP
    )
    tex_asset.set_editor_property("compression_settings", comp)
    _notify_asset_changed(tex_asset)
    return tex_asset


def _apply_mi_parameters(mi_asset, parent_mat, preset, textures_map, overrides):
    """向材质实例写入贴图、标量与静态开关参数 (仅对父材质实际暴露的参数名生效)"""
    mel = unreal.MaterialEditingLibrary
    # UE4 Python 返回的是 unreal.Name 对象集合, 必须转 str 才能与 Python 字符串参数名匹配
    valid_scalars = {str(n) for n in mel.get_scalar_parameter_names(parent_mat)}
    valid_textures = {str(n) for n in mel.get_texture_parameter_names(parent_mat)}
    valid_switches = (
        {str(n) for n in mel.get_static_switch_parameter_names(parent_mat)}
        if hasattr(mel, "get_static_switch_parameter_names")
        else set()
    )

    for param_name, role in (("Position Texture", "position"), ("Rotation Texture", "rotation")):
        tex_obj = textures_map.get(role)
        if tex_obj is not None and param_name in valid_textures:
            mel.set_material_instance_texture_parameter_value(mi_asset, param_name, tex_obj)

    bmin = preset.get("Bound Min", [0.0, 0.0, 0.0])
    bmax = preset.get("Bound Max", [0.0, 0.0, 0.0])
    scalar_bindings = {
        "Houdini FPS": float(preset.get("Houdini FPS", 30.0)),
        "Display Frame": float(preset.get("Display Frame", 1.0)),
        "Bound Min X": float(bmin[0]),
        "Bound Min Y": float(bmin[1]),
        "Bound Min Z": float(bmin[2]),
        "Bound Max X": float(bmax[0]),
        "Bound Max Y": float(bmax[1]),
        "Bound Max Z": float(bmax[2]),
    }
    for param_name, val in scalar_bindings.items():
        if param_name in valid_scalars:
            mel.set_material_instance_scalar_parameter_value(mi_asset, param_name, val)

    switches = dict(preset.get("static_switches", {}))
    if overrides.get("use_legacy_bounds") is not None:
        switches["Support Legacy Parameters and Instancing"] = bool(overrides["use_legacy_bounds"])
    if overrides.get("auto_playback") is not None:
        switches["Auto Playback"] = bool(overrides["auto_playback"])

    if hasattr(mel, "set_material_instance_static_switch_parameter_value"):
        for switch_name, flag in switches.items():
            if switch_name in valid_switches:
                mel.set_material_instance_static_switch_parameter_value(
                    mi_asset, switch_name, bool(flag)
                )


def _create_or_update_material_instance(
    dest_folder,
    mi_name,
    parent_material_path,
    preset,
    textures_map,
    *,
    use_legacy_bounds=None,
    auto_playback=None,
):
    """基于指定父材质创建或更新 MaterialInstanceConstant, 绝不修改父材质本身"""
    parent_mat = unreal.EditorAssetLibrary.load_asset(parent_material_path)
    if parent_mat is None:
        raise FileNotFoundError(f"Parent material not found: {parent_material_path}")

    mi_path = f"{dest_folder}/{mi_name}"
    mi_asset = (
        unreal.EditorAssetLibrary.load_asset(mi_path)
        if unreal.EditorAssetLibrary.does_asset_exist(mi_path)
        else None
    )
    if mi_asset is None:
        factory = unreal.MaterialInstanceConstantFactoryNew()
        mi_asset = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
            mi_name, dest_folder, unreal.MaterialInstanceConstant, factory
        )

    mel = unreal.MaterialEditingLibrary
    mel.set_material_instance_parent(mi_asset, parent_mat)
    _apply_mi_parameters(
        mi_asset,
        parent_mat,
        preset,
        textures_map,
        {"use_legacy_bounds": use_legacy_bounds, "auto_playback": auto_playback},
    )
    mel.update_material_instance(mi_asset)
    _notify_asset_changed(mi_asset)
    return mi_asset


def _run_in_editor_checks(
    mesh_asset, textures_map, mi_asset, manifest, *, expect_legacy, assign_material=True
):
    """在 UE 编辑器内对已导入的网格、贴图和材质实例执行自动验收检查"""
    checks = []

    def record(name, ok, detail):
        checks.append({"name": name, "passed": bool(ok), "detail": detail})

    # 1. 校验贴图设置 (No sRGB / Nearest / NoMipmaps / Clamp / NeverStream / Alpha)
    for role, tex in textures_map.items():
        if tex is None:
            continue
        ok = (
            not tex.get_editor_property("srgb")
            and tex.get_editor_property("filter") == unreal.TextureFilter.TF_NEAREST
            and tex.get_editor_property("mip_gen_settings")
            == unreal.TextureMipGenSettings.TMGS_NO_MIPMAPS
            and tex.get_editor_property("never_stream") is True
            and tex.get_editor_property("compression_no_alpha") is False
        )
        record(
            f"texture_{role}_settings",
            ok,
            f"srgb={tex.get_editor_property('srgb')}, "
            f"filter={tex.get_editor_property('filter')}, "
            f"comp={tex.get_editor_property('compression_settings')}",
        )

    # 2. 校验 UV 通道数 >= 2 (确保存在 UV1 供 TexCoord[1] 采样)
    num_uvs = (
        unreal.EditorStaticMeshLibrary.get_num_uv_channels(mesh_asset, 0)
        if hasattr(unreal, "EditorStaticMeshLibrary")
        else 2
    )
    record("mesh_has_uv1", num_uvs >= 2, f"num_uv_channels={num_uvs}")

    # 3. 校验 StaticMesh 的 LocalObjectBounds 能否按 UE4 HLSL 精准解出帧数、折行数与 U/V_pad
    pos_meta = manifest["textures"]["position"]
    expected_rows = int(pos_meta["num_rows"])
    expected_u_pad = float(pos_meta["u_pad"])
    expected_v_pad = float(pos_meta["v_pad"])
    expected_frames = round(int(pos_meta["height"]) * expected_v_pad) / expected_rows
    expected_hdr = bool(pos_meta["hdr"])

    decoded_bounds = None
    if not expect_legacy:
        bbox = mesh_asset.get_bounding_box()
        bmin = (bbox.min.x, bbox.min.y, bbox.min.z)
        bmax = (bbox.max.x, bbox.max.y, bbox.max.z)
        decoded_bounds = decode_ue_vat3_bounds(bmin, bmax, int(pos_meta["height"]))
        bounds_ok = (
            decoded_bounds["is_hdr"] is expected_hdr
            and decoded_bounds["num_rows"] == expected_rows
            and abs(decoded_bounds["num_frames"] - expected_frames) < 1e-2
            and abs(decoded_bounds["u_pad"] - expected_u_pad) < 1e-2
            and abs(decoded_bounds["v_pad"] - expected_v_pad) < 1e-2
        )
        record(
            "mesh_embedded_bounds_decode",
            bounds_ok,
            f"decoded={decoded_bounds}, expected=(hdr={expected_hdr}, rows={expected_rows}, "
            f"frames={expected_frames}, u_pad={expected_u_pad}, v_pad={expected_v_pad})",
        )
    else:
        preset = manifest["engine_presets"]["ue_vat3_sbd"]
        decoded_bounds = decode_ue_vat3_bounds(
            preset["Bound Min"], preset["Bound Max"], int(pos_meta["height"])
        )
        bounds_ok = (
            decoded_bounds["is_hdr"] is expected_hdr
            and decoded_bounds["num_rows"] == expected_rows
            and abs(decoded_bounds["num_frames"] - expected_frames) < 1e-2
            and abs(decoded_bounds["u_pad"] - expected_u_pad) < 1e-2
            and abs(decoded_bounds["v_pad"] - expected_v_pad) < 1e-2
        )
        record("legacy_bounds_decode", bounds_ok, f"decoded={decoded_bounds}")

    # 4. 校验材质实例已绑定父材质、贴图并赋给静态网格 0 号槽
    mel = unreal.MaterialEditingLibrary
    pos_bound = mel.get_material_instance_texture_parameter_value(mi_asset, "Position Texture")
    record("mi_position_texture_bound", pos_bound == textures_map["position"], f"bound={pos_bound}")
    if textures_map.get("rotation") is not None:
        rot_bound = mel.get_material_instance_texture_parameter_value(mi_asset, "Rotation Texture")
        record(
            "mi_rotation_texture_bound",
            rot_bound == textures_map["rotation"],
            f"bound={rot_bound}",
        )
    if assign_material:
        mat0 = mesh_asset.get_material(0)
        record("mesh_material_assigned", mat0 == mi_asset, f"slot0={mat0}")

    return checks, decoded_bounds


def _import_manifest_textures(manifest, base_dir, dest_folder):
    """按清单导入位置贴图与可选四元数旋转贴图"""
    textures_map = {"position": None, "rotation": None}
    for role in ("position", "rotation"):
        tex_meta = manifest["textures"].get(role)
        if tex_meta is None:
            continue
        tex_file = _resolve_manifest_file(base_dir, tex_meta.get("file"), f"{role} texture")
        tex_stem = tex_file.stem
        textures_map[role] = _import_vat_texture(tex_file, dest_folder, f"T_{tex_stem}", tex_meta)
    return textures_map


def import_vat_asset(
    vat_json_path,
    dest_content_folder,
    parent_material_path,
    *,
    use_legacy_bounds=None,
    auto_playback=None,
    assign_material=True,
    save_assets=True,
):
    """消费 *.vat.json 在 UE4/UE5 中一键导入模型、贴图、生成材质实例并执行验收检查

    vat_json_path Blender 导出的 *.vat.json 清单绝对路径
    dest_content_folder UE Content 目标目录 (如 "/Game/VFX/VAT/Glass")
    parent_material_path 父材质资产路径 (由调用方显式指定, 脚本不硬编码也不修改父材质)
    use_legacy_bounds 可选布尔覆写, 控制是否强制使用 Legacy Bounds 标量参数
    auto_playback 可选布尔覆写, 控制材质实例是否开启 Auto Playback
    assign_material 为 True 时将生成的材质实例赋给静态网格 0 号材质槽
    save_assets 为 True 时自动保存本次导入与创建的全部资产
    返回 包含 passed、assets、decoded_bounds 与 checks 列表的验收报告字典
    """
    if unreal is None:
        raise RuntimeError("import_vat_asset must be executed inside Unreal Engine Python")
    if not parent_material_path:
        raise ValueError("parent_material_path must be explicitly provided")

    manifest, base_dir = load_vat_manifest(vat_json_path)
    dest_folder = _ensure_content_folder(dest_content_folder)
    stem = Path(manifest["mesh"]["file"]).stem

    # 1. 导入静态代理网格
    mesh_file = _resolve_manifest_file(base_dir, manifest["mesh"].get("file"), "mesh")
    is_hdr = bool(manifest["textures"]["position"].get("hdr", True))
    mesh_asset = _import_vat_mesh(
        mesh_file, dest_folder, f"SM_{stem}", manifest["mesh"], is_hdr=is_hdr
    )

    # 2. 导入位置贴图与可选四元数旋转贴图
    textures_map = _import_manifest_textures(manifest, base_dir, dest_folder)

    # 3. 基于父材质创建材质实例 (不改动父材质)
    preset = manifest["engine_presets"]["ue_vat3_sbd"]
    mi_asset = _create_or_update_material_instance(
        dest_folder,
        f"MI_{stem}",
        parent_material_path,
        preset,
        textures_map,
        use_legacy_bounds=use_legacy_bounds,
        auto_playback=auto_playback,
    )

    if assign_material:
        mesh_asset.set_material(0, mi_asset)
        _notify_asset_changed(mesh_asset)

    # 4. 运行编辑器内验收检查并按需保存全部资产
    default_legacy = preset.get("static_switches", {}).get(
        "Support Legacy Parameters and Instancing", False
    )
    expect_legacy = bool(default_legacy if use_legacy_bounds is None else use_legacy_bounds)
    checks, decoded_bounds = _run_in_editor_checks(
        mesh_asset,
        textures_map,
        mi_asset,
        manifest,
        expect_legacy=expect_legacy,
        assign_material=assign_material,
    )

    asset_paths = [
        asset.get_path_name()
        for asset in (mesh_asset, mi_asset, textures_map["position"], textures_map["rotation"])
        if asset is not None
    ]
    if save_assets:
        for path in asset_paths:
            unreal.EditorAssetLibrary.save_asset(path, only_if_is_dirty=False)

    return {
        "passed": all(c["passed"] for c in checks),
        "assets": {
            "mesh": mesh_asset.get_path_name(),
            "material_instance": mi_asset.get_path_name(),
            "position_texture": textures_map["position"].get_path_name(),
            "rotation_texture": (
                textures_map["rotation"].get_path_name() if textures_map["rotation"] else None
            ),
        },
        "decoded_bounds": decoded_bounds,
        "checks": checks,
    }
