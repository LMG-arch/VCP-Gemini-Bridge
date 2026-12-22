extends SceneTree
## 集中式无头 Godot 操作脚本（参考 Coding-Solo/godot-mcp 架构设计）。
## 放置于目标电脑私有缓存目录（不污染用户工程目录），通过以下方式调用：
##   godot_console.exe --headless --path "<project>" --script "<godot_operations.gd>" -- --params "<json_file>"
## 结果统一以 START/END 标记包裹 JSON 输出，便于宿主精准解析。

const START_MARK := "===VCP_GODOT_JSON_START==="
const END_MARK := "===VCP_GODOT_JSON_END==="


func _init() -> void:
	call_deferred("_run_entry")


func _run_entry() -> void:
	var params_path := _parse_params_path()
	if params_path.is_empty():
		_emit_and_quit({"ok": false, "error": "缺少 --params 参数文件路径。"}, 2)
		return

	if not FileAccess.file_exists(params_path):
		_emit_and_quit({"ok": false, "error": "参数文件不存在：%s" % params_path}, 2)
		return

	var raw_text := FileAccess.get_file_as_string(params_path)
	var payload = JSON.parse_string(raw_text)
	if typeof(payload) != TYPE_DICTIONARY:
		_emit_and_quit({"ok": false, "error": "参数文件不是合法 JSON 对象。"}, 2)
		return

	var command := str(payload.get("command", "")).strip_edges()
	var params: Dictionary = payload.get("params", {}) if typeof(payload.get("params", {})) == TYPE_DICTIONARY else {}
	var result := _dispatch(command, params)
	var exit_code := 0 if bool(result.get("ok", false)) else 1
	_emit_and_quit(result, exit_code)


func _parse_params_path() -> String:
	var args := OS.get_cmdline_user_args()
	for i in range(args.size()):
		if args[i] == "--params" and i + 1 < args.size():
			return args[i + 1]
	# 兼容未加 `--` 分隔符的极端调用
	var all_args := OS.get_cmdline_args()
	for i in range(all_args.size()):
		if all_args[i] == "--params" and i + 1 < all_args.size():
			return all_args[i + 1]
	return ""


func _emit_and_quit(payload: Dictionary, code: int) -> void:
	print(START_MARK)
	print(JSON.stringify(payload))
	print(END_MARK)
	quit(code)


func _dispatch(command: String, params: Dictionary) -> Dictionary:
	match command:
		"version":
			return {"ok": true, "mode": "headless", "version": Engine.get_version_info()}
		"get_scene_tree":
			return _op_get_scene_tree(params)
		"create_scene":
			return _op_create_scene(params)
		"add_node":
			return _op_add_node(params)
		"update_node":
			return _op_update_node(params)
		"remove_node":
			return _op_remove_node(params)
		"attach_script":
			return _op_attach_script(params)
		"instantiate_scene":
			return _op_instantiate_scene(params)
		"load_sprite":
			return _op_load_sprite(params)
		"export_mesh_library":
			return _op_export_mesh_library(params)
		"save_scene":
			return _op_save_scene(params)
		"get_uid":
			return _op_get_uid(params)
		"update_project_uids":
			return _op_update_project_uids(params)
		"eval_script":
			return _op_eval_script(params)
		_:
			return {"ok": false, "error": "不支持的无头命令：%s" % command}


func _normalize_res_path(raw: String) -> String:
	var p := raw.strip_edges().replace("\\", "/")
	if p.is_empty():
		return ""
	if p.begins_with("res://"):
		return p
	return "res://" + p.trim_prefix("/")


func _load_scene_instance(scene_path: String) -> Dictionary:
	var res_path := _normalize_res_path(scene_path)
	if res_path.is_empty() or not ResourceLoader.exists(res_path):
		return {"ok": false, "error": "场景文件不存在：%s" % res_path}
	var packed = load(res_path)
	if not (packed is PackedScene):
		return {"ok": false, "error": "资源不是 PackedScene：%s" % res_path}
	var root: Node = packed.instantiate()
	if root == null:
		return {"ok": false, "error": "实例化场景失败：%s" % res_path}
	return {"ok": true, "root": root, "res_path": res_path}


func _save_packed_scene(root: Node, res_path: String) -> Dictionary:
	var packed := PackedScene.new()
	var pack_err := packed.pack(root)
	if pack_err != OK:
		return {"ok": false, "error": "打包场景失败（错误码 %d）。" % pack_err}
	var abs_dir := ProjectSettings.globalize_path(res_path.get_base_dir())
	DirAccess.make_dir_recursive_absolute(abs_dir)
	var save_err := ResourceSaver.save(packed, res_path)
	if save_err != OK:
		return {"ok": false, "error": "保存场景失败（错误码 %d）。" % save_err}
	return {"ok": true, "scenePath": res_path}


func _resolve_node(root: Node, node_path: String) -> Node:
	var p := node_path.strip_edges()
	if p.is_empty() or p == "." or p == "/":
		return root
	return root.get_node_or_null(NodePath(p))


func _set_owner_recursive(node: Node, owner: Node) -> void:
	for child in node.get_children():
		child.owner = owner
		_set_owner_recursive(child, owner)


func _has_property(obj: Object, prop_name: String) -> bool:
	for p in obj.get_property_list():
		if p.get("name", "") == prop_name:
			return true
	return false


func _serialize_tree(node: Node, root: Node, depth: int, max_depth: int, include_props: bool) -> Dictionary:
	var item := {
		"name": String(node.name),
		"type": node.get_class(),
		"path": "." if node == root else str(root.get_path_to(node)),
		"script": "",
		"children": [],
	}
	var scr = node.get_script()
	if scr is Script:
		item["script"] = scr.resource_path
	if include_props:
		var props: Dictionary = {}
		for key in ["position", "rotation", "scale", "visible", "text", "modulate"]:
			if _has_property(node, key):
				props[key] = _serialize_value(node.get(key))
		item["properties"] = props
	if depth < max_depth:
		var children: Array = []
		for child in node.get_children():
			children.append(_serialize_tree(child, root, depth + 1, max_depth, include_props))
		item["children"] = children
	return item


func _op_get_scene_tree(params: Dictionary) -> Dictionary:
	var scene_path := str(params.get("scene_path", ""))
	if scene_path.strip_edges().is_empty():
		scene_path = str(ProjectSettings.get_setting("application/run/main_scene", ""))
	var loaded := _load_scene_instance(scene_path)
	if not bool(loaded.get("ok", false)):
		return loaded
	var root: Node = loaded["root"]
	var max_depth := clampi(int(params.get("max_depth", 8)), 1, 24)
	var include_props := bool(params.get("include_properties", false))
	var tree := _serialize_tree(root, root, 0, max_depth, include_props)
	root.free()
	return {
		"ok": true,
		"mode": "headless",
		"scenePath": loaded["res_path"],
		"tree": tree,
	}


func _op_create_scene(params: Dictionary) -> Dictionary:
	var res_path := _normalize_res_path(str(params.get("scene_path", "")))
	var root_type := str(params.get("root_type", "Node3D")).strip_edges()
	var root_name := str(params.get("root_name", "")).strip_edges()
	if res_path.is_empty():
		return {"ok": false, "error": "缺少 scene_path 参数。"}
	if not ClassDB.class_exists(root_type) or not ClassDB.can_instantiate(root_type):
		return {"ok": false, "error": "无法实例化的节点类型：%s" % root_type}
	var root = ClassDB.instantiate(root_type)
	if not (root is Node):
		return {"ok": false, "error": "%s 不是 Node 子类。" % root_type}
	root.name = root_name if not root_name.is_empty() else res_path.get_file().get_basename()
	var saved := _save_packed_scene(root, res_path)
	root.free()
	if not bool(saved.get("ok", false)):
		return saved
	return {"ok": true, "mode": "headless", "scenePath": res_path, "rootType": root_type}


func _op_add_node(params: Dictionary) -> Dictionary:
	var loaded := _load_scene_instance(str(params.get("scene_path", "")))
	if not bool(loaded.get("ok", false)):
		return loaded
	var root: Node = loaded["root"]
	var parent := _resolve_node(root, str(params.get("parent_path", ".")))
	if parent == null:
		root.free()
		return {"ok": false, "error": "未找到父节点。"}
	var node_type := str(params.get("node_type", "")).strip_edges()
	if not ClassDB.class_exists(node_type) or not ClassDB.can_instantiate(node_type):
		root.free()
		return {"ok": false, "error": "无法实例化的节点类型：%s" % node_type}
	var node = ClassDB.instantiate(node_type)
	if not (node is Node):
		root.free()
		return {"ok": false, "error": "%s 不是 Node 子类。" % node_type}
	var node_name := str(params.get("node_name", "")).strip_edges()
	if not node_name.is_empty():
		node.name = node_name
	var props = params.get("properties", {})
	if typeof(props) == TYPE_DICTIONARY:
		for k in props.keys():
			node.set(str(k), _deserialize_value(props[k]))
	var script_path := _normalize_res_path(str(params.get("script_path", "")))
	if not script_path.is_empty():
		if not ResourceLoader.exists(script_path):
			root.free()
			return {"ok": false, "error": "脚本不存在：%s" % script_path}
		node.set_script(load(script_path))
	parent.add_child(node, true)
	node.owner = root
	var node_path := str(root.get_path_to(node))
	var saved := _save_packed_scene(root, loaded["res_path"])
	root.free()
	if not bool(saved.get("ok", false)):
		return saved
	return {"ok": true, "mode": "headless", "scenePath": loaded["res_path"], "nodePath": node_path, "nodeType": node_type}


func _op_update_node(params: Dictionary) -> Dictionary:
	var loaded := _load_scene_instance(str(params.get("scene_path", "")))
	if not bool(loaded.get("ok", false)):
		return loaded
	var root: Node = loaded["root"]
	var node := _resolve_node(root, str(params.get("node_path", ".")))
	if node == null:
		root.free()
		return {"ok": false, "error": "未找到目标节点。"}
	var props = params.get("properties", {})
	if typeof(props) != TYPE_DICTIONARY or props.is_empty():
		root.free()
		return {"ok": false, "error": "properties 必须为非空字典。"}
	var updated: Array[String] = []
	for k in props.keys():
		var prop_name := str(k)
		node.set(prop_name, _deserialize_value(props[k]))
		updated.append(prop_name)
	var saved := _save_packed_scene(root, loaded["res_path"])
	root.free()
	if not bool(saved.get("ok", false)):
		return saved
	return {"ok": true, "mode": "headless", "scenePath": loaded["res_path"], "updated": updated}


func _op_remove_node(params: Dictionary) -> Dictionary:
	var loaded := _load_scene_instance(str(params.get("scene_path", "")))
	if not bool(loaded.get("ok", false)):
		return loaded
	var root: Node = loaded["root"]
	var node_path := str(params.get("node_path", "")).strip_edges()
	var node := _resolve_node(root, node_path)
	if node == null or node == root:
		root.free()
		return {"ok": false, "error": "未找到目标节点或禁止删除根节点。"}
	var parent := node.get_parent()
	parent.remove_child(node)
	node.free()
	var saved := _save_packed_scene(root, loaded["res_path"])
	root.free()
	if not bool(saved.get("ok", false)):
		return saved
	return {"ok": true, "mode": "headless", "scenePath": loaded["res_path"], "removed": node_path}


func _op_attach_script(params: Dictionary) -> Dictionary:
	var loaded := _load_scene_instance(str(params.get("scene_path", "")))
	if not bool(loaded.get("ok", false)):
		return loaded
	var root: Node = loaded["root"]
	var node := _resolve_node(root, str(params.get("node_path", ".")))
	if node == null:
		root.free()
		return {"ok": false, "error": "未找到目标节点。"}
	var script_path := _normalize_res_path(str(params.get("script_path", "")))
	if script_path.is_empty() or not ResourceLoader.exists(script_path):
		root.free()
		return {"ok": false, "error": "脚本不存在：%s" % script_path}
	node.set_script(load(script_path))
	var saved := _save_packed_scene(root, loaded["res_path"])
	root.free()
	if not bool(saved.get("ok", false)):
		return saved
	return {"ok": true, "mode": "headless", "scenePath": loaded["res_path"], "scriptPath": script_path}


func _op_instantiate_scene(params: Dictionary) -> Dictionary:
	var loaded := _load_scene_instance(str(params.get("scene_path", "")))
	if not bool(loaded.get("ok", false)):
		return loaded
	var root: Node = loaded["root"]
	var parent := _resolve_node(root, str(params.get("parent_path", ".")))
	if parent == null:
		root.free()
		return {"ok": false, "error": "未找到父节点。"}
	var inst_path := _normalize_res_path(str(params.get("instance_path", "")))
	var sub_packed = load(inst_path)
	if not (sub_packed is PackedScene):
		root.free()
		return {"ok": false, "error": "子场景不存在或加载失败：%s" % inst_path}
	var inst: Node = sub_packed.instantiate()
	var node_name := str(params.get("node_name", "")).strip_edges()
	if not node_name.is_empty():
		inst.name = node_name
	parent.add_child(inst, true)
	inst.owner = root
	var node_path := str(root.get_path_to(inst))
	var saved := _save_packed_scene(root, loaded["res_path"])
	root.free()
	if not bool(saved.get("ok", false)):
		return saved
	return {"ok": true, "mode": "headless", "scenePath": loaded["res_path"], "nodePath": node_path, "instancePath": inst_path}


func _op_load_sprite(params: Dictionary) -> Dictionary:
	var loaded := _load_scene_instance(str(params.get("scene_path", "")))
	if not bool(loaded.get("ok", false)):
		return loaded
	var root: Node = loaded["root"]
	var node := _resolve_node(root, str(params.get("node_path", ".")))
	if node == null:
		root.free()
		return {"ok": false, "error": "未找到目标节点。"}
	var tex_path := _normalize_res_path(str(params.get("texture_path", "")))
	if tex_path.is_empty() or not ResourceLoader.exists(tex_path):
		root.free()
		return {"ok": false, "error": "纹理不存在：%s" % tex_path}
	var tex = load(tex_path)
	if not (tex is Texture2D):
		root.free()
		return {"ok": false, "error": "资源不是 Texture2D：%s" % tex_path}
	node.set("texture", tex)
	var saved := _save_packed_scene(root, loaded["res_path"])
	root.free()
	if not bool(saved.get("ok", false)):
		return saved
	return {"ok": true, "mode": "headless", "scenePath": loaded["res_path"], "texturePath": tex_path}


func _op_export_mesh_library(params: Dictionary) -> Dictionary:
	var loaded := _load_scene_instance(str(params.get("scene_path", "")))
	if not bool(loaded.get("ok", false)):
		return loaded
	var output_path := _normalize_res_path(str(params.get("output_path", "")))
	if output_path.is_empty():
		loaded["root"].free()
		return {"ok": false, "error": "缺少 output_path 参数。"}
	var root: Node = loaded["root"]
	var lib := MeshLibrary.new()
	var item_id := 0
	for child in root.get_children():
		if child is MeshInstance3D and child.mesh != null:
			lib.create_item(item_id)
			lib.set_item_name(item_id, String(child.name))
			lib.set_item_mesh(item_id, child.mesh)
			lib.set_item_mesh_transform(item_id, child.transform)
			item_id += 1
	root.free()
	var err := ResourceSaver.save(lib, output_path)
	if err != OK:
		return {"ok": false, "error": "保存 MeshLibrary 失败（错误码 %d）。" % err}
	return {"ok": true, "mode": "headless", "outputPath": output_path, "itemCount": item_id}


func _op_save_scene(params: Dictionary) -> Dictionary:
	var loaded := _load_scene_instance(str(params.get("scene_path", "")))
	if not bool(loaded.get("ok", false)):
		return loaded
	var save_as := _normalize_res_path(str(params.get("save_as", "")))
	var target: String = save_as if not save_as.is_empty() else str(loaded["res_path"])
	var saved := _save_packed_scene(loaded["root"], target)
	loaded["root"].free()
	if not bool(saved.get("ok", false)):
		return saved
	return {"ok": true, "mode": "headless", "scenePath": target}


func _op_get_uid(params: Dictionary) -> Dictionary:
	var res_path := _normalize_res_path(str(params.get("file_path", "")))
	if res_path.is_empty():
		return {"ok": false, "error": "缺少 file_path 参数。"}
	var uid := ResourceLoader.get_resource_uid(res_path)
	return {
		"ok": true,
		"mode": "headless",
		"filePath": res_path,
		"uid": ResourceUID.id_to_text(uid) if uid != ResourceUID.INVALID_ID else "",
		"valid": uid != ResourceUID.INVALID_ID,
	}


func _op_update_project_uids(params: Dictionary) -> Dictionary:
	var target_dir := _normalize_res_path(str(params.get("directory", "res://")))
	var updated := 0
	var files: Array[String] = []
	_collect_files(target_dir, files)
	for f in files:
		var ext := f.get_extension().to_lower()
		if ext in ["tscn", "tres", "gd", "gdshader"]:
			var res = ResourceLoader.load(f)
			if res != null and ext in ["tscn", "tres"]:
				if ResourceSaver.save(res, f) == OK:
					updated += 1
	return {"ok": true, "mode": "headless", "scanned": files.size(), "resaved": updated}


func _collect_files(dir_path: String, out_files: Array[String]) -> void:
	var da := DirAccess.open(dir_path)
	if da == null:
		return
	da.list_dir_begin()
	var entry := da.get_next()
	while entry != "":
		if not entry.begins_with("."):
			var full := dir_path.path_join(entry)
			if da.current_is_dir():
				if entry != "addons":
					_collect_files(full, out_files)
			else:
				out_files.append(full)
		entry = da.get_next()
	da.list_dir_end()


func _op_eval_script(params: Dictionary) -> Dictionary:
	var expr_text := str(params.get("expression", "")).strip_edges()
	if expr_text.is_empty():
		return {"ok": false, "error": "缺少 expression 参数。"}
	var expr := Expression.new()
	var parse_err := expr.parse(expr_text)
	if parse_err != OK:
		return {"ok": false, "error": "表达式解析失败：%s" % expr.get_error_text()}
	var result = expr.execute([], self)
	if expr.has_execute_failed():
		return {"ok": false, "error": "表达式执行失败：%s" % expr.get_error_text()}
	return {"ok": true, "mode": "headless", "value": _serialize_value(result)}


func _deserialize_value(val):
	if typeof(val) == TYPE_DICTIONARY and val.has("__type"):
		var t := str(val["__type"]).to_lower()
		match t:
			"vector2":
				return Vector2(float(val.get("x", 0.0)), float(val.get("y", 0.0)))
			"vector3":
				return Vector3(float(val.get("x", 0.0)), float(val.get("y", 0.0)), float(val.get("z", 0.0)))
			"quaternion":
				return Quaternion(float(val.get("x", 0.0)), float(val.get("y", 0.0)), float(val.get("z", 0.0)), float(val.get("w", 1.0)))
			"color":
				if val.has("html"):
					return Color.html(str(val["html"]))
				return Color(float(val.get("r", 1.0)), float(val.get("g", 1.0)), float(val.get("b", 1.0)), float(val.get("a", 1.0)))
			"rect2":
				return Rect2(float(val.get("x", 0.0)), float(val.get("y", 0.0)), float(val.get("w", 0.0)), float(val.get("h", 0.0)))
			"nodepath":
				return NodePath(str(val.get("value", "")))
			"resource":
				var res_path := _normalize_res_path(str(val.get("path", "")))
				return load(res_path)
	if typeof(val) == TYPE_STRING and val.begins_with("res://") and ResourceLoader.exists(val):
		return load(val)
	return val


func _serialize_value(val):
	match typeof(val):
		TYPE_VECTOR2:
			return {"__type": "Vector2", "x": val.x, "y": val.y}
		TYPE_VECTOR3:
			return {"__type": "Vector3", "x": val.x, "y": val.y, "z": val.z}
		TYPE_QUATERNION:
			return {"__type": "Quaternion", "x": val.x, "y": val.y, "z": val.z, "w": val.w}
		TYPE_COLOR:
			return {"__type": "Color", "r": val.r, "g": val.g, "b": val.b, "a": val.a, "html": "#" + val.to_html()}
		TYPE_RECT2:
			return {"__type": "Rect2", "x": val.position.x, "y": val.position.y, "w": val.size.x, "h": val.size.y}
		TYPE_NODE_PATH:
			return str(val)
		TYPE_OBJECT:
			if val == null:
				return null
			if val is Resource:
				return {"__type": "Resource", "path": val.resource_path, "class": val.get_class()}
			return str(val)
		_:
			return val
