# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""独立 UE4/UE5 导入脚本 scripts/ue_import_vat.py 的离线单元测试与解耦守卫"""

import ast
import hashlib
import json
import struct
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from scripts import ue_import_vat

ROOT = Path(__file__).resolve().parents[2]
IMPORTER_PATH = ROOT / "scripts" / "ue_import_vat.py"


def test_ue_importer_has_zero_source_or_blender_imports():
    """scripts/ue_import_vat.py 必须零依赖 source/ 与 bpy, 保证 UE 侧独立分发不受 GPL 耦合"""
    tree = ast.parse(IMPORTER_PATH.read_text(encoding="utf-8"), feature_version=(3, 7))
    forbidden = {"source", "bpy", "bmesh", "mathutils", "numpy"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden


def test_ue_importer_bounds_decoder_matches_core_packer():
    """导入脚本内置的 Bounds 解码器与 core 编码协议在单行与多行 POT 下严格一致"""
    from source.core.profiles import ue_vat3_sbd

    bmin, bmax = ue_vat3_sbd.pack_ue_vat3_bounds(
        (-120.5, -5.0, -2.0),
        (120.5, 10.0, 320.0),
        num_rows=3,
        u_pad=1.0,
        v_pad=360.0 / 512.0,
        is_hdr=True,
    )
    # 模拟 10 cm 对齐后的 HDR Bounds 扩展 (既防剔除又不破坏小数位)
    bmin_ext = (bmin[0] - 200.0, bmin[1] - 50.0, bmin[2] - 300.0)
    bmax_ext = (bmax[0] + 200.0, bmax[1] + 100.0, bmax[2] + 400.0)
    dec = ue_import_vat.decode_ue_vat3_bounds(bmin_ext, bmax_ext, 512)
    assert dec["is_hdr"] is True
    assert dec["num_rows"] == 3
    assert abs(dec["num_frames"] - 120.0) < 1e-4


def _manifest(*, fmt="EXR16", compressed=False, legacy=False):
    """最小完整清单, 保留旧版没有 frame_count 的测试入口"""
    hdr = fmt.startswith("EXR")
    ext = fmt[:3].lower()
    meta = {
        "width": 128,
        "height": 60,
        "num_rows": 2,
        "u_pad": 1,
        "v_pad": 1,
        "hdr": hdr,
        "format": fmt,
    }
    textures = {
        "position": dict(
            meta,
            file=f"Demo_pos.{ext}",
            alpha_semantic="lambert_10bit_normal" if compressed else "opaque",
        )
    }
    if not compressed:
        textures["rotation"] = dict(meta, file=f"Demo_rot.{ext}", semantic="quaternion_xyzw_tbn")
    low, high = [-10.002, -20.002, -10.2], [10, 17 if hdr else 12, 10]
    return {
        "schema_version": "1.0",
        "protocol": "houdini_vat3_sbd",
        "mesh": {"file": "Demo.fbx", "embedded_bounds_geo": not legacy, "vertex_count": 245},
        "textures": textures,
        "remap": {
            "min": [0, 0, 0],
            "max": [1, 1, 1],
            "packed_bound_min": low,
            "packed_bound_max": high,
        },
        "engine_presets": {
            "ue_vat3_sbd": {
                "Houdini FPS": 30.0,
                "Display Frame": 1.0,
                "Bound Min": low.copy(),
                "Bound Max": high.copy(),
                "static_switches": {
                    "Auto Playback": True,
                    "Support Legacy Parameters and Instancing": legacy,
                    "Use Compressed Normals": compressed,
                    "Compressed Normals Are in Position Alpha": compressed,
                    "Interframe Interpolation": True,
                },
            }
        },
    }


def _write_package(folder, manifest):
    """构造源文件头, 像素解压和 FBX 解析由 UE 模拟对象接管"""
    path = folder / "Demo.vat.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    (folder / "Demo.fbx").write_bytes(b"Kaydara FBX Binary  \0\x1a\0")
    for meta in manifest["textures"].values():
        fmt = meta["format"]
        if fmt.startswith("EXR"):
            kind = 1 if fmt == "EXR16" else 2
            channels = b"".join(bytes([c, 0]) + struct.pack("<i12x", kind) for c in b"RGBA") + b"\0"
            header = (
                b"\x76\x2f\x31\x01\x02\x00\x00\x00"
                b"dataWindow\0box2i\0"
                + struct.pack("<Iiiii", 16, 0, 0, 127, 59)
                + b"channels\0chlist\0"
                + struct.pack("<I", len(channels))
                + channels
                + b"\0"
            )
        else:
            header = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(
                ">IIBB", 128, 60, int(fmt[3:]), 6
            )
        (folder / meta["file"]).write_bytes(header)
    return path


def test_load_vat_manifest_validation(tmp_path):
    """load_vat_manifest 正常读取合法清单并拒绝缺失字段或未知协议"""
    valid = _manifest()
    ok_path = tmp_path / "Demo.vat.json"
    ok_path.write_text(json.dumps(valid), encoding="utf-8")
    manifest, base_dir = ue_import_vat.load_vat_manifest(ok_path)
    assert manifest["protocol"] == "houdini_vat3_sbd"
    assert manifest["frame_count"] == 30
    assert base_dir == tmp_path.resolve()

    bad = dict(valid, protocol="openvat")
    bad_path = tmp_path / "Bad.vat.json"
    bad_path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported VAT protocol"):
        ue_import_vat.load_vat_manifest(bad_path)

    with pytest.raises(FileNotFoundError):
        ue_import_vat.load_vat_manifest(tmp_path / "Missing.vat.json")


def test_import_vat_asset_guards_outside_unreal():
    """在非 Unreal 环境下调用 import_vat_asset 时清晰抛出 RuntimeError"""
    with pytest.raises(RuntimeError, match="Unreal Engine Python"):
        ue_import_vat.import_vat_asset("a.vat.json", "/Game/Test", "/Game/M_Parent")


def test_manifest_file_and_content_folder_path_security(tmp_path):
    """拦截 *.vat.json 中的路径穿越文件名以及非 /Game/ 或含 .. 的 UE Content 目标路径"""
    valid_file = tmp_path / "Demo.fbx"
    valid_file.write_text("stub", encoding="utf-8")
    assert (
        ue_import_vat._resolve_manifest_file(tmp_path, "Demo.fbx", "mesh") == valid_file.resolve()
    )

    outside = tmp_path.parent / "outside.fbx"
    for bad_rel in ("../outside.fbx", str(outside), "../../Windows/win.ini"):
        with pytest.raises(ValueError, match="Unsafe mesh path"):
            ue_import_vat._resolve_manifest_file(tmp_path, bad_rel, "mesh")

    assert ue_import_vat._normalize_content_folder("/Game/VFX/VAT/") == "/Game/VFX/VAT"
    assert ue_import_vat._normalize_content_folder("Game/VFX/VAT") == "/Game/VFX/VAT"
    for bad_folder in ("/Engine/Materials", "/Game/../Engine", "", "C:/Temp"):
        with pytest.raises(ValueError, match="Invalid UE Content destination folder"):
            ue_import_vat._normalize_content_folder(bad_folder)


def test_fs_path_to_game_path_and_subfolder_validation(tmp_path):
    """目录树路径换算正确且拦截越界目录与非法新建子目录名"""
    content = tmp_path / "Content"
    sub = content / "Developers" / "soryuzhang" / "Collections"
    sub.mkdir(parents=True)

    assert ue_import_vat._fs_path_to_game_path(content, content) == "/Game"
    assert (
        ue_import_vat._fs_path_to_game_path(sub, content)
        == "/Game/Developers/soryuzhang/Collections"
    )
    with pytest.raises(ValueError, match="inside UE Content"):
        ue_import_vat._fs_path_to_game_path(tmp_path, content)

    assert ue_import_vat._validate_subfolder_name("VAT_Glass_01") == "VAT_Glass_01"
    for bad_name in ("", "../evil", "a/b", "has space", "bad:name"):
        with pytest.raises(ValueError, match="文件夹名"):
            ue_import_vat._validate_subfolder_name(bad_name)


_DEST = "/Game/VAT"
_PARENT = "/Game/M_VAT"


class _Object:
    """未知属性不能静默返回成功, 便于测试 UE4 缺少接口时的行为"""

    def __init__(self, package="", **props):
        self.package = package
        self.props = props
        self.tags = {}

    def get_path_name(self):
        return self.package + "." + self.package.rsplit("/", 1)[1]

    def get_editor_property(self, name):
        return self.props[name]

    def set_editor_property(self, name, value):
        self.props[name] = value


class _Material(_Object):
    pass


class _Instance(_Object):
    def __init__(self, package):
        super().__init__(package, texture_parameter_values=[])
        self.params = {}

    def set_texture(self, key, value):
        overrides = self.props["texture_parameter_values"]
        for override in overrides:
            if override.props["parameter_info"].props["name"] == key:
                override.props["value"] = value
                return True
        overrides.append(_Object(parameter_info=_Object(name=key), value=value))
        return True

    def get_texture(self, key):
        return next(
            (
                v.props["value"]
                for v in self.props["texture_parameter_values"]
                if v.props["parameter_info"].props["name"] == key
            ),
            None,
        )


def _vec(x, y, z):
    return NS(x=x, y=y, z=z)


class _Mesh(_Object):
    def __init__(self, package):
        super().__init__(package, static_materials=[None] * 3)
        self.box = NS(min=_vec(-10.002, -20.002, -10.2), max=_vec(10, 17, 10))
        self.settings = _Object()

    def get_bounding_box(self):
        return self.box

    def get_material(self, i):
        return self.props["static_materials"][i]

    def set_material(self, i, mi):
        self.props["static_materials"][i] = mi


class _Texture(_Object):
    def blueprint_get_size_x(self):
        return 128

    def blueprint_get_size_y(self):
        return 60


class _Editor:
    """模拟导入任务、包注册表、材质和静态网格 API, 不需要本机安装 Unreal"""

    def __init__(self):
        self.assets = {_PARENT: _Material(_PARENT)}
        self.tasks = []
        self.make_directory = Mock(return_value=True)
        self.save_asset = Mock(return_value=True)
        self.sync_browser_to_objects = Mock()
        self.delete_asset = Mock()
        self.mesh = NS(
            get_lod_build_settings=lambda mesh, _lod: mesh.settings,
            set_lod_build_settings=Mock(return_value=True),
            get_num_uv_channels=Mock(return_value=2),
        )
        self.material = NS(
            get_scalar_parameter_names=lambda _p: [
                "Houdini FPS",
                "Display Frame",
                "Playback Speed",
                *(f"Bound {k} {a}" for k in ("Min", "Max") for a in "XYZ"),
            ],
            get_texture_parameter_names=lambda _p: ["Position Texture", "Rotation Texture"],
            get_static_switch_parameter_names=lambda _p: list(
                _manifest()["engine_presets"]["ue_vat3_sbd"]["static_switches"]
            ),
            set_material_instance_parent=lambda mi, parent: mi.set_editor_property(
                "parent", parent
            ),
            set_material_instance_texture_parameter_value=_Instance.set_texture,
            set_material_instance_scalar_parameter_value=lambda mi, key, val: mi.params.update(
                {key: val}
            ),
            set_material_instance_static_switch_parameter_value=lambda mi, key, val: (
                mi.params.update({key: val})
            ),
            get_material_instance_texture_parameter_value=_Instance.get_texture,
            get_material_instance_scalar_parameter_value=lambda mi, key: mi.params[key],
            get_material_instance_static_switch_parameter_value=lambda mi, key: mi.params[key],
            update_material_instance=Mock(),
        )
        self.api = NS(
            EditorAssetLibrary=self,
            StaticMesh=_Mesh,
            Texture2D=_Texture,
            Material=_Material,
            MaterialInstanceConstant=_Instance,
            MaterialInstanceConstantFactoryNew=NS,
            AssetImportTask=NS,
            FbxImportUI=lambda: NS(static_mesh_import_data=_Object()),
            FBXNormalImportMethod=NS(FBXNIM_IMPORT_NORMALS_AND_TANGENTS=1),
            AssetToolsHelpers=NS(get_asset_tools=lambda: self),
            EditorStaticMeshLibrary=self.mesh,
            MaterialEditingLibrary=self.material,
            TextureAddress=NS(TA_CLAMP="clamp"),
            TextureFilter=NS(TF_NEAREST="point"),
            TextureMipGenSettings=NS(TMGS_NO_MIPMAPS="none"),
            TextureCompressionSettings=NS(TC_HDR="hdr", TC_VECTOR_DISPLACEMENTMAP="ldr"),
            Vector=_vec,
        )

    def does_directory_exist(self, _folder):
        return False

    def does_asset_exist(self, package):
        return package in self.assets

    def load_asset(self, path):
        return self.assets.get(path.split(".")[0])

    def get_metadata_tag(self, asset, key):
        return asset.tags.get(key)

    def set_metadata_tag(self, asset, key, value):
        asset.tags[key] = value

    def create_asset(self, name, folder, cls, _factory):
        package = folder + "/" + name
        assert package not in self.assets
        self.assets[package] = cls(package)
        return self.assets[package]

    def import_asset_tasks(self, tasks):
        (task,) = tasks
        self.tasks.append(task)
        package = task.destination_path + "/" + task.destination_name
        assert task.replace_existing == (package in self.assets)
        assert task.save is False
        cls = _Mesh if task.filename.endswith(".fbx") else _Texture
        asset = self.assets.setdefault(package, cls(package))
        task.imported_object_paths = [asset.get_path_name()]
        task.get_objects = lambda: [asset]


@pytest.fixture
def editor(monkeypatch):
    stub = _Editor()
    monkeypatch.setattr(ue_import_vat, "unreal", stub.api)
    return stub


def _run(path, **options):
    return ue_import_vat.import_vat_asset(path, _DEST, _PARENT, **options)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("schema_version", "2.0"),
        ("frame_count", 29),
        ("frame_count", 30.0),
        ("frame_end", 10),
        ("mesh.file", None),
        ("mesh.file", "Demo.gltf"),
        ("mesh.file", "Demo.glb"),
        ("mesh.vertex_count", 300),
        ("mesh.vat_uv_channel", 0),
        ("mesh.row_layout", "wrap_major"),
        ("mesh.positive_bounds_extension", [0, -1, 0]),
        ("textures.position.hdr", 1),
        ("textures.position.width", 0),
        ("textures.position.height", False),
        ("textures.position.format", "EXR8"),
        ("textures.position.num_rows", 1981),
        ("textures.position.u_pad", 1.1),
        ("textures.position.v_pad", float("nan")),
        ("textures.rotation.width", 64),
        ("textures.rotation.file", "Demo_rot.png"),
        ("textures.rotation.file", "Demo_pos.exr"),
        ("textures.rotation.file", "Bad Name.exr"),
        ("textures.rotation.semantic", "normal"),
        ("textures.rotation", None),
        ("textures.extra", {}),
        ("textures.position.alpha_semantic", "lambert_10bit_normal"),
        ("engine_presets.ue_vat3_sbd.static_switches.Use Compressed Normals", True),
        ("engine_presets.ue_vat3_sbd.static_switches.Auto Playback", "false"),
        ("engine_presets.ue_vat3_sbd.Houdini FPS", 0),
        ("remap.packed_bound_min", [0, 0, -10.4]),
    ],
)
def test_invalid_packages_do_not_start_import(editor, tmp_path, key, value):
    manifest = _manifest()
    path = _write_package(tmp_path, manifest)
    target = manifest
    parts = key.split(".")
    for part in parts[:-1]:
        target = target[part]
    target[parts[-1]] = value
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError):
        _run(path)
    editor.make_directory.assert_not_called()
    assert not editor.tasks


@pytest.mark.parametrize(
    "failure",
    [
        "rotation",
        "fbx",
        "header",
        "parent",
        "class",
        "scalar",
        "switch",
        "texture",
        "api",
        "speed",
        "overwrite",
        "metadata",
    ],
)
def test_preflight_before_first_import(editor, tmp_path, failure):
    path = _write_package(tmp_path, _manifest())
    options = {}
    if failure == "rotation":
        (tmp_path / "Demo_rot.exr").unlink()
    elif failure == "fbx":
        (tmp_path / "Demo.fbx").write_bytes(b"glTF")
    elif failure == "header":
        (tmp_path / "Demo_rot.exr").write_bytes(b"\x76\x2f\x31\x01")
    elif failure == "parent":
        editor.assets.clear()
    elif failure == "class":
        editor.assets[_PARENT] = _Texture(_PARENT)
    elif failure in ("scalar", "texture", "switch"):
        kind = "static_switch" if failure == "switch" else failure
        setattr(editor.material, f"get_{kind}_parameter_names", lambda _p: ["Position Texture"])
    elif failure == "api":
        del editor.material.set_material_instance_static_switch_parameter_value
    elif failure == "metadata":
        editor.get_metadata_tag = None
    elif failure == "speed":
        options["playback_speed"] = float("inf")
    else:
        options["overwrite"] = "False"
    with pytest.raises((ValueError, RuntimeError, TypeError, FileNotFoundError)):
        _run(path, **options)
    editor.make_directory.assert_not_called()
    assert not editor.tasks


def test_ldr_legacy_override_and_png8_guard(editor, tmp_path):
    manifest = _manifest(fmt="PNG16")
    manifest["engine_presets"]["ue_vat3_sbd"]["Bound Max"][0] += 10
    with pytest.raises(ValueError, match="Legacy"):
        _run(_write_package(tmp_path, manifest), use_legacy_bounds=True)
    with pytest.raises(ValueError, match="PNG8"):
        _run(_write_package(tmp_path, _manifest(fmt="PNG8", compressed=True)))
    # 清单声称 PNG16, 源文件却是 PNG8
    path = _write_package(tmp_path, _manifest(fmt="PNG16", compressed=True))
    pos = tmp_path / "Demo_pos.png"
    pos.write_bytes(pos.read_bytes()[:24] + b"\x08\x06")
    with pytest.raises(ValueError, match="Texture format"):
        _run(path)
    assert not editor.tasks


@pytest.mark.parametrize("fmt", ["EXR16", "EXR32", "PNG16", "PNG8"])
def test_import_checks_assign_all_slots_and_save(editor, tmp_path, fmt):
    # UE5 仅暴露子系统, UE4 回退路径由其余测试覆盖
    editor.api.StaticMeshEditorSubsystem = object
    editor.api.get_editor_subsystem = lambda _cls: editor.mesh
    del editor.api.EditorStaticMeshLibrary
    manifest = _manifest(fmt=fmt, legacy=fmt.startswith("PNG"))
    manifest["frame_count"] = 30
    report = _run(_write_package(tmp_path, manifest), auto_playback=False, playback_speed=0.75)
    assert report["passed"] and report["save_status"] == "saved"
    assert report["decoded_bounds"]["num_frames"] == 30
    assert all(c["status"] == "PASS" for c in report["checks"])
    assert len(report["save_results"]) == editor.save_asset.call_count == 4
    mesh = editor.load_asset(report["assets"]["mesh"])
    mi = editor.load_asset(report["assets"]["material_instance"])
    assert mesh.props["static_materials"] == [mi] * 3
    assert mi.props["parent"] is editor.assets[_PARENT]
    assert mi.params["Auto Playback"] is False and mi.params["Playback Speed"] == 0.75
    assert mi.get_texture("Rotation Texture") is editor.load_asset(
        report["assets"]["rotation_texture"]
    )
    assert not any(t.replace_existing for t in editor.tasks)
    editor.delete_asset.assert_not_called()


def test_reimport_requires_owner_and_clears_only_rotation_override(editor, tmp_path):
    path = _write_package(tmp_path, _manifest())
    first = _run(path)
    mi = editor.load_asset(first["assets"]["material_instance"])
    old_rotation = editor.load_asset(first["assets"]["rotation_texture"])
    other = _Texture("/Game/Albedo")
    mi.set_texture("Albedo", other)
    with pytest.raises(FileExistsError, match="overwrite=True"):
        _run(path)
    assert len(editor.tasks) == 3
    _write_package(tmp_path, _manifest(compressed=True))
    report = _run(path, overwrite=True, save_assets=False)
    assert report["passed"] and report["save_status"] == "not_requested"
    assert report["assets"]["rotation_texture"] is None
    assert mi.get_texture("Rotation Texture") is None and mi.get_texture("Albedo") is other
    assert old_rotation in editor.assets.values()
    assert all(t.replace_existing for t in editor.tasks[3:])
    editor.delete_asset.assert_not_called()


@pytest.mark.parametrize("conflict", ["unknown", "wrong_owner", "wrong_type", "wrong_path"])
def test_never_replace_unrelated_asset(editor, tmp_path, conflict):
    path = _write_package(tmp_path, _manifest())
    package = _DEST + "/MI_Demo"
    existing = _Mesh(package) if conflict == "wrong_type" else _Instance(package)
    if conflict == "wrong_owner":
        existing.tags["OpenVAT.SourceRole"] = "elsewhere|mi"
    if conflict == "wrong_path":
        existing.package = "/Game/Redirected"
    editor.assets[package] = existing
    with pytest.raises((FileExistsError, RuntimeError)):
        _run(path, overwrite=True)
    assert not editor.tasks
    editor.delete_asset.assert_not_called()


def test_legacy_without_material_skips_only_material_checks(editor, tmp_path):
    """纯资源导入仍验收模型及纹理, 没有实例时不得伪造 Legacy 回读"""
    path = _write_package(tmp_path, _manifest(legacy=True))
    report = _run(path, create_material=False)
    assert report["passed"] and report["save_status"] == "saved"
    assert report["decoded_bounds"] is None and report["material_status"] == "not_requested"
    assert report["assets"]["material_instance"] is None
    assert editor.save_asset.call_count == 3
    assert all(c["name"] != "legacy_bounds_decode" for c in report["checks"])


def test_batch_hash_before_import(editor, tmp_path):
    """同名且文件头相同的不同批次也不能混用"""
    manifest = _manifest()
    path = _write_package(tmp_path, manifest)
    hashes = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir() if p != path
    }
    manifest["_openvat"] = {"files": hashes}
    path.write_text(json.dumps(manifest), encoding="utf-8")
    file = tmp_path / "Demo_rot.exr"
    file.write_bytes(file.read_bytes() + b"old version")
    with pytest.raises(ValueError, match="checksum"):
        _run(path)
    assert not editor.tasks


def test_preflight_blocks_material_cycles(editor, tmp_path):
    path = _write_package(tmp_path, _manifest(legacy=True))
    first = _run(path)
    child = _Instance("/Game/MI_Child")
    child.props["parent"] = editor.load_asset(first["assets"]["material_instance"])
    editor.assets[child.package] = child
    with pytest.raises(ValueError, match="parent cycle"):
        ue_import_vat.import_vat_asset(path, _DEST, child.package, overwrite=True)
    assert len(editor.tasks) == 3


def test_failed_setter_is_not_saved_or_suppressed(editor, tmp_path):
    editor.material.set_material_instance_texture_parameter_value = Mock(return_value=False)
    with pytest.raises(RuntimeError, match="Position Texture"):
        _run(_write_package(tmp_path, _manifest()))
    editor.save_asset.assert_not_called()
    editor.delete_asset.assert_not_called()


def test_png16_compressed_preserves_normal_bits_and_legacy_range(editor, tmp_path):
    manifest = _manifest(fmt="PNG16", compressed=True)
    manifest["mesh"]["positive_bounds_extension"] = [1, 5, 11]
    manifest["engine_presets"]["ue_vat3_sbd"]["static_switches"]["Auto Playback"] = False
    report = _run(_write_package(tmp_path, manifest), use_legacy_bounds=True)
    assert report["passed"] and not report["decoded_bounds"]["is_hdr"]
    assert (
        editor.load_asset(report["assets"]["position_texture"]).props["compression_settings"]
        == "hdr"
    )
    assert editor.load_asset(report["assets"]["mesh"]).props["positive_bounds_extension"] == _vec(
        0, 0, 0
    )
    assert editor.load_asset(report["assets"]["material_instance"]).params["Auto Playback"] is False


@pytest.mark.parametrize(
    "result", ["empty", "wrong_path", "wrong_object", "wrong_type", "extra_object"]
)
def test_import_task_does_not_fall_back_to_old_asset(editor, result):
    package = "/Game/SM_Demo"
    old = _Mesh(package)
    editor.assets[package] = old

    def import_tasks(tasks):
        task = tasks[0]
        task.imported_object_paths = [package] if result != "empty" else []
        if result == "wrong_path":
            task.imported_object_paths = [package + ".Different"]
            task.get_objects = lambda: [old]
        elif result == "wrong_object":
            task.get_objects = lambda: [_Mesh("/Game/Bad")]
        elif result == "wrong_type":
            task.get_objects = lambda: [_Texture(package)]
        elif result == "extra_object":
            task.get_objects = lambda: [old, _Mesh("/Game/Bad")]

    editor.import_asset_tasks = import_tasks
    with pytest.raises(RuntimeError):
        ue_import_vat._run_import_task("Demo.fbx", {"package": package, "existing": old}, _Mesh)
    editor.save_asset.assert_not_called()


@pytest.mark.parametrize("objects_only", [False, True])
def test_task_accepts_ue4_paths_or_ue5_objects(editor, objects_only):
    package = "/Game/SM_Demo"
    mesh = _Mesh(package)

    def import_tasks(tasks):
        if objects_only:
            tasks[0].get_objects = lambda: [mesh]
        else:
            tasks[0].imported_object_paths = [mesh.get_path_name()]
            editor.assets[package] = mesh

    editor.import_asset_tasks = import_tasks
    assert (
        ue_import_vat._run_import_task("Demo.fbx", {"package": package, "existing": None}, _Mesh)
        is mesh
    )


@pytest.mark.parametrize(
    ("problem", "check"),
    [
        ("size", "texture_rotation_size"),
        ("clamp", "texture_position_settings"),
        ("compression", "texture_rotation_settings"),
        ("uv", "mesh_has_uv1"),
        ("precision", "mesh_build_settings"),
        ("build", "mesh_build_settings"),
        ("extension", "mesh_bounds_extensions"),
        ("slot", "mesh_material_assigned"),
        ("parent", "mi_parent"),
        ("speed", "mi_scalar_Playback Speed"),
        ("auto", "mi_static_switch_Auto Playback"),
        ("bounds", "mesh_embedded_bounds_decode"),
        ("legacy", "legacy_bounds_decode"),
        ("ldr", "mesh_embedded_bounds_decode"),
    ],
)
def test_failed_readback_prevents_all_saves(editor, tmp_path, problem, check):
    """模拟 UE 写入后重建资产又改回默认值, 确保验收确实读回引擎结果"""
    manifest = _manifest(fmt="PNG16" if problem == "ldr" else "EXR16", legacy=problem == "legacy")

    def mutate(mi):
        mesh = editor.assets[_DEST + "/SM_Demo"]
        rotation = mi.get_texture("Rotation Texture")
        changed = {
            "clamp": (mi.get_texture("Position Texture").props, "address_y", "wrap"),
            "compression": (rotation.props, "compression_settings", "BC1"),
            "precision": (mesh.settings.props, "use_full_precision_u_vs", False),
            "build": (mesh.settings.props, "remove_degenerates", True),
            "extension": (mesh.props, "negative_bounds_extension", _vec(10, 0, 0)),
            "parent": (mi.props, "parent", _Material("/Game/M_Wrong")),
            "speed": (mi.params, "Playback Speed", 99),
            "auto": (mi.params, "Auto Playback", False),
            "legacy": (mi.params, "Bound Min Z", -10.4),
        }
        if problem in changed:
            props, name, value = changed[problem]
            props[name] = value
        elif problem == "size":
            rotation.blueprint_get_size_y = lambda: 61
        elif problem == "uv":
            editor.mesh.get_num_uv_channels.return_value = 1
        elif problem == "slot":
            mesh.set_material = lambda i, val: _Mesh.set_material(mesh, i, val if i != 2 else None)
        elif problem == "bounds":
            # 比例偏差只有 0.4%, 但横向已偏移超过 0.49 像素
            mesh.box.min.y = -20.04
        else:
            # 帧数、折行和 HDR 位仍匹配, 唯独 LDR 的实际跨度错误
            mesh.box.max = _vec(20, 12, 10)

    editor.material.update_material_instance.side_effect = mutate
    report = _run(_write_package(tmp_path, manifest), sync_browser=True)
    assert not report["passed"] and report["save_status"] == "skipped"
    assert any(c["name"] == check and c["status"] == "FAIL" for c in report["checks"])
    editor.save_asset.assert_not_called()
    editor.sync_browser_to_objects.assert_not_called()


def test_unavailable_readback_is_not_success(editor, tmp_path):
    del editor.api.EditorStaticMeshLibrary
    del editor.material.get_material_instance_static_switch_parameter_value
    report = _run(_write_package(tmp_path, _manifest()))
    assert not report["passed"]
    unverified = {c["name"] for c in report["checks"] if c["status"] == "UNVERIFIED"}
    assert {"mesh_has_uv1", "mesh_build_settings", "mi_static_switch_Auto Playback"} <= unverified
    editor.save_asset.assert_not_called()


def test_save_failures_and_partial_report(editor, tmp_path):
    editor.save_asset.side_effect = [True, False, OSError("disk full"), True]
    report = _run(_write_package(tmp_path, _manifest()))
    assert not report["passed"] and report["save_status"] == "partial"
    assert list(report["save_results"].values()) == [True, False, False, True]
    assert any("disk full" in c["detail"] for c in report["checks"])
    editor.save_asset.side_effect = None
    editor.save_asset.return_value = False
    second = _run(tmp_path / "Demo.vat.json", overwrite=True)
    assert not second["passed"] and second["save_status"] == "failed"
    editor.delete_asset.assert_not_called()


def test_decode_uses_f32_product_and_integer_frames():
    # 0.1f 乘法会将 100000.01 量化到 10000.0009765625
    dec = ue_import_vat.decode_ue_vat3_bounds([100000.01, -20, -10.2], [100100, 17, 20], 4096)
    assert dec["v_pad"] == 0.0009765625
    assert dec["num_frames"] == 2
    manifest = _manifest()
    manifest["frame_count"] = 30
    valid, dec = ue_import_vat._check_bounds(([-10.1, -20, -10.2], [10, 17, 10]), manifest)
    assert dec["num_frames"] == 29.5 and not valid


def test_non_material_import_has_no_parent_dependency(editor, tmp_path):
    del editor.api.MaterialEditingLibrary
    report = ue_import_vat.import_vat_asset(
        _write_package(tmp_path, _manifest()), _DEST, create_material=False
    )
    assert report["passed"] and report["assets"]["material_instance"] is None
    assert editor.save_asset.call_count == 3


def _var(initial):
    variable = Mock()
    variable.value = initial
    variable.get.side_effect = lambda: variable.value
    variable.set.side_effect = lambda val: setattr(variable, "value", val)
    return variable


@pytest.mark.parametrize(("mode", "expected"), [("按清单", True), ("自动", True), ("手动", False)])
def test_dialog_playback_and_explicit_overwrite(editor, tmp_path, mode, expected):
    path = _write_package(tmp_path, _manifest())
    state = {
        k: _var(v)
        for k, v in {
            "json": str(path),
            "mat": _PARENT,
            "dest": _DEST,
            "create_mi": True,
            "auto_play": mode,
            "speed": "1.25" if expected else "invalid",
        }.items()
    }
    box = Mock()
    assert ue_import_vat._speed_enabled(state) == expected
    report = ue_import_vat._execute_dialog_import(None, box, state)
    assert report["passed"]
    mi = editor.load_asset(report["assets"]["material_instance"])
    assert mi.params["Auto Playback"] is expected
    assert mi.params["Playback Speed"] == (1.25 if expected else 1.0)
    # 覆盖确认走引擎对话框, 没有该接口时拒绝覆盖, 也不再调用 Tk
    assert ue_import_vat._execute_dialog_import(None, box, state) is None
    assert len(editor.tasks) == 3
    box.askyesno.assert_not_called()
    yes_no, yes = object(), object()
    answers = []

    def show_message(_title, message, msg_type):
        assert msg_type is yes_no and "/Game/VAT/SM_Demo" in message
        answers.append(True)
        return yes if len(answers) > 1 else object()

    editor.api.AppMsgType = NS(YES_NO=yes_no)
    editor.api.AppReturnType = NS(YES=yes)
    editor.api.EditorDialog = NS(show_message=show_message)
    assert ue_import_vat._execute_dialog_import(None, box, state) is None
    assert len(editor.tasks) == 3 and answers == [True]
    assert ue_import_vat._execute_dialog_import(None, box, state)["passed"]
    assert len(editor.tasks) == 6 and len(answers) == 2


def test_browser_defaults_use_data_only_and_ue_array(editor):
    class Array:
        def __iter__(self):
            return iter(["/Gameplay/Invalid", "/All/Game/VAT"])

    util = NS(
        get_current_content_browser_path=Mock(side_effect=RuntimeError("unsupported")),
        get_selected_folder_paths=Array,
        get_selected_assets=Mock(side_effect=AssertionError("Should not load assets")),
        get_selected_asset_data=lambda: [
            NS(package_name="/Game/Other/M_VAT", asset_class_path=NS(asset_name="Material"))
        ],
    )
    editor.api.EditorUtilityLibrary = util
    assert ue_import_vat._detect_editor_defaults() == ("/Game/VAT", "/Game/Other/M_VAT")
    del util.get_selected_folder_paths
    assert ue_import_vat._detect_editor_defaults() == ("/Game/Other", "/Game/Other/M_VAT")
    del util.get_selected_asset_data
    assert ue_import_vat._detect_editor_defaults() == ("/Game/VAT", "")
    util.get_selected_assets.assert_not_called()


def test_material_priority_only_matches_vat_token(editor):
    materials = ["/Game/VAT/Private", "/Game/A_VAT2", "/Game/Z_vAt_Mat", "/Game/Y_VAT"]
    registry = NS(get_assets=lambda _flt: [NS(package_name=p) for p in materials])
    editor.api.AssetRegistryHelpers = NS(get_asset_registry=lambda: registry)
    editor.api.ARFilter = NS
    assert ue_import_vat._list_project_materials()[:2] == ["/Game/Y_VAT", "/Game/Z_vAt_Mat"]


class _Tree:
    """模拟 Tk 的焦点、选择和级联删除, 不创建桌面窗口"""

    def __init__(self):
        self.events = {}
        self.nodes = {}
        self.selected = self.focused = ""
        self.serial = 0

    def bind(self, event, callback, add=None):
        assert add in (None, "+")
        self.events[event] = callback

    def insert(self, parent, _position, *, text, **_kwargs):
        self.serial += 1
        node = str(self.serial)
        self.nodes[node] = (parent, text)
        return node

    def get_children(self, parent):
        return [n for n, (p, _text) in self.nodes.items() if p == parent]

    def delete(self, *nodes):
        for node in nodes:
            self.delete(*self.get_children(node))
            del self.nodes[node]

    def focus(self, node=None):
        if node is not None:
            self.focused = node
        return self.focused

    def selection_set(self, node):
        self.selected = node

    def selection(self):
        return (self.selected,)

    def see(self, node):
        assert node in self.nodes


def test_dialog_refuses_to_block_without_slate_tick(editor):
    """没有编辑器回调时不得创建 Tk 或进入 mainloop"""
    assert ue_import_vat.unreal is editor.api
    with pytest.raises(RuntimeError, match="Slate"):
        ue_import_vat.open_import_dialog()
    assert ue_import_vat._ui_bridge["thread"] is None


def test_editor_jobs_are_serialized_and_released(editor):
    """游戏线程执行排队任务, 模态重入不再取任务, 窗口线程退出后注销回调"""
    import queue

    editor.api.unregister_slate_post_tick_callback = Mock()
    bridge = ue_import_vat._ui_bridge
    previous = dict(bridge)
    bridge.update(
        thread=None,
        tick="handle",
        jobs=queue.Queue(),
        commands=queue.Queue(),
        busy=False,
        root=None,
    )
    try:
        assert ue_import_vat._call_editor(lambda: 3) == 3
        done = queue.Queue()
        bridge["jobs"].put((lambda: 7, (), done))
        ue_import_vat._run_editor_jobs(0.0)
        assert done.get_nowait() == (7, None)

        def boom():
            raise RuntimeError("x")

        failed = queue.Queue()
        bridge["jobs"].put((boom, (), failed))
        ue_import_vat._run_editor_jobs(0.0)
        value, error = failed.get_nowait()
        assert value is None and str(error) == "x"

        calls = []

        def nested():
            calls.append("in")
            ue_import_vat._run_editor_jobs(0.0)
            calls.append("out")

        bridge["jobs"].put((nested, (), queue.Queue()))
        ue_import_vat._run_editor_jobs(0.0)
        assert calls == ["in", "out"]

        bridge["thread"] = Mock(is_alive=lambda: False, ident=None)
        bridge["tick"] = "pending"
        ue_import_vat._run_editor_jobs(0.0)
        editor.api.unregister_slate_post_tick_callback.assert_not_called()
        assert bridge["tick"] == "pending"

        bridge["thread"] = Mock(is_alive=lambda: False, ident=1)
        bridge["tick"] = "handle"
        ue_import_vat._run_editor_jobs(0.0)
        editor.api.unregister_slate_post_tick_callback.assert_called_once_with("handle")
        assert bridge["tick"] is None and bridge["thread"] is None

        armed = []
        done = queue.Queue()
        bridge.update(
            thread=None,
            tick=None,
            jobs=queue.Queue(),
            schedule=lambda: armed.append("arm"),
            timer=None,
            again=False,
            in_tick=False,
        )
        bridge["jobs"].put((lambda: 5, (), done))
        ue_import_vat._run_editor_jobs(0.0)
        assert armed == ["arm"] and done.empty()
        ue_import_vat._editor_timer_fired()
        assert done.get_nowait() == (5, None)
    finally:
        bridge.clear()
        bridge.update(previous)


def test_search_invalidates_selection_during_debounce_and_cleans_on_close():
    win, tree, button = Mock(), _Tree(), Mock()
    search, label, destination = _var("VAT"), _var(""), _var("original")
    ue_import_vat._bind_material_search(
        win, tree, search, label, ["/Game/M_VAT", "/Game/M_Water"], destination, button
    )
    assert label.get() == "/Game/M_VAT"
    schedule = search.trace_add.call_args.args[1]
    confirm = button.configure.call_args_list[0].kwargs["command"]
    search.set("Water")
    schedule()
    assert win.after.call_args.args[0] == 120
    confirm()
    tree.events["<Double-1>"](NS(y=1))
    assert destination.get() == "original" and not tree.nodes
    win.after.call_args.args[1]()
    assert label.get() == "/Game/M_Water"
    search.set("missing")
    schedule()
    schedule()
    win.bind.call_args.args[1](NS(widget=win))
    assert win.after_cancel.call_count == 2
    search.trace_remove.assert_called_once_with("write", search.trace_add.return_value)
    win.destroy.assert_not_called()


def test_lazy_large_material_tree_and_folder_index_refresh(tmp_path):
    tree = _Tree()
    model = ue_import_vat._MaterialTree(tree)
    paths = [f"/Game/Effects/M_VAT_{i}" for i in range(10000)]
    model.refresh(paths, "VAT")
    assert len(tree.nodes) == 3 and not model.leaves
    tree.focus(next(iter(model.pending)))
    tree.events["<<TreeviewOpen>>"](None)
    assert len(model.leaves) == model.page_size
    model.refresh(paths, "not_found")
    assert not tree.nodes and not model.leaves and not model.pending

    (tmp_path / "A" / "B").mkdir(parents=True)
    root = tree.insert("", "end", text="/Game")
    index, loaded = {root: tmp_path}, set()
    ue_import_vat._populate_tree_node(tree, index, root, tmp_path, loaded)
    a = tree.get_children(root)[0]
    ue_import_vat._populate_tree_node(tree, index, a, index[a], loaded)
    b = tree.get_children(a)[0]
    tree.focus(b)
    tree.selection_set(b)
    ue_import_vat._populate_tree_node(tree, index, root, tmp_path, loaded)
    assert a not in index and b not in index and loaded == {root}
    assert tree.focus() == root and tree.selection() == (root,)
