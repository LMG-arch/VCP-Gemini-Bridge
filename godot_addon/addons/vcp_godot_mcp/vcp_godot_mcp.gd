@tool
extends EditorPlugin
## 轻量级 Godot 4.x 实时编辑器 MCP 桥接插件（仅监听 127.0.0.1）。
## 通过内置 TCPServer 提供极简 HTTP/1.1 + JSON 接口：
## - GET  /health : 返回插件版本、Godot 版本、当前打开场景与运行状态
## - POST /rpc    : {"command": "...", "params": {...}}，可选校验 X-VCP-Godot-Token

const PLUGIN_VERSION := "0.1.0"
const DEFAULT_PORT := 6505
const MAX_BODY_BYTES := 2 * 1024 * 1024
const BIND_ADDRESS := "127.0.0.1"
const CONFIG_PATH := "user://vcp_godot_mcp.json"

var _server: TCPServer = null
var _clients: Array[Dictionary] = []
var _port: int = DEFAULT_PORT
var _token: String = ""


func _enter_tree() -> void:
	_load_config()
	_start_server()


func _exit_tree() -> void:
	_stop_server()


func _load_config() -> void:
	_port = DEFAULT_PORT
	_token = ""
	if FileAccess.file_exists(CONFIG_PATH):
		var raw := FileAccess.get_file_as_string(CONFIG_PATH)
		var parsed = JSON.parse_string(raw)
		if typeof(parsed) == TYPE_DICTIONARY:
			var p := int(parsed.get("port", DEFAULT_PORT))
			if p >= 1024 and p <= 65535:
				_port = p
			_token = str(parsed.get("token", "")).strip_edges()
	var env_port := OS.get_environment("VCP_GODOT_MCP_PORT").strip_edges()
	if env_port.is_valid_int():
		var ep := env_port.to_int()
		if ep >= 1024 and ep <= 65535:
			_port = ep
	var env_token := OS.get_environment("VCP_GODOT_MCP_TOKEN").strip_edges()
	if not env_token.is_empty():
		_token = env_token


func _start_server() -> void:
	_stop_server()
	_server = TCPServer.new()
	var err := _server.listen(_port, BIND_ADDRESS)
	if err != OK:
		push_warning("[VCP Godot MCP] 无法监听 %s:%d（错误码 %d）" % [BIND_ADDRESS, _port, err])
		_server = null
		return
	print("[VCP Godot MCP] 已启动实时桥接服务：%s:%d (auth=%s)" % [BIND_ADDRESS, _port, str(not _token.is_empty())])


func _stop_server() -> void:
	for entry in _clients:
		var peer: StreamPeerTCP = entry.get("peer")
		if peer != null:
			peer.disconnect_from_host()
	_clients.clear()
	if _server != null:
		_server.stop()
		_server = null


func _process(_delta: float) -> void:
	if _server == null:
		return
	while _server.is_connection_available():
		var peer := _server.take_connection()
		if peer != null:
			peer.set_no_delay(true)
			_clients.append({
				"peer": peer,
				"buffer": PackedByteArray(),
				"created_ms": Time.get_ticks_msec(),
			})

	var i := _clients.size() - 1
	while i >= 0:
		var entry: Dictionary = _clients[i]
		var peer: StreamPeerTCP = entry["peer"]
		peer.poll()
		var status := peer.get_status()
		if status == StreamPeerTCP.STATUS_ERROR or status == StreamPeerTCP.STATUS_NONE:
			_clients.remove_at(i)
			i -= 1
			continue
		if Time.get_ticks_msec() - int(entry["created_ms"]) > 15000:
			peer.disconnect_from_host()
			_clients.remove_at(i)
			i -= 1
			continue

		var available := peer.get_available_bytes()
		if available > 0:
			var res := peer.get_partial_data(available)
			if res[0] == OK and res[1] is PackedByteArray:
				var buf: PackedByteArray = entry["buffer"]
				buf.append_array(res[1])
				entry["buffer"] = buf
				if buf.size() > MAX_BODY_BYTES + 65536:
					_send_http_json(peer, 413, {"ok": false, "error": "请求体超过大小限制。"})
					peer.disconnect_from_host()
					_clients.remove_at(i)
					i -= 1
					continue

		if _try_handle_request(entry):
			peer.disconnect_from_host()
			_clients.remove_at(i)
		i -= 1


func _try_handle_request(entry: Dictionary) -> bool:
	var buf: PackedByteArray = entry["buffer"]
	if buf.is_empty():
		return false
	var text := buf.get_string_from_utf8()
	var header_end := text.find("\r\n\r\n")
	var sep_len := 4
	if header_end < 0:
		header_end = text.find("\n\n")
		sep_len = 2
	if header_end < 0:
		return false

	var header_text := text.substr(0, header_end)
	var lines := header_text.replace("\r\n", "\n").split("\n")
	if lines.is_empty():
		_send_http_json(entry["peer"], 400, {"ok": false, "error": "无效的 HTTP 请求头。"})
		return true

	var req_parts := lines[0].split(" ")
	if req_parts.size() < 2:
		_send_http_json(entry["peer"], 400, {"ok": false, "error": "无效的请求行。"})
		return true

	var method := req_parts[0].to_upper()
	var raw_path := req_parts[1].split("?")[0]
	var headers: Dictionary = {}
	for idx in range(1, lines.size()):
		var colon := lines[idx].find(":")
		if colon > 0:
			var k := lines[idx].substr(0, colon).strip_edges().to_lower()
			var v := lines[idx].substr(colon + 1).strip_edges()
			headers[k] = v

	var content_length := int(headers.get("content-length", "0"))
	var header_bytes := text.substr(0, header_end + sep_len).to_utf8_buffer().size()
	if buf.size() < header_bytes + content_length:
		return false

	var body_bytes := buf.slice(header_bytes, header_bytes + content_length)
	var body_text := body_bytes.get_string_from_utf8() if content_length > 0 else ""

	# 鉴权校验：/health 无需令牌时仅暴露基本探活，/rpc 在配置了 token 时严格校验
	if raw_path == "/health" and method == "GET":
		_send_http_json(entry["peer"], 200, _cmd_health())
		return true

	if not _token.is_empty():
		var provided := str(headers.get("x-vcp-godot-token", ""))
		if provided != _token:
			_send_http_json(entry["peer"], 401, {"ok": false, "error": "X-VCP-Godot-Token 鉴权失败。"})
			return true

	if raw_path != "/rpc" or method != "POST":
		_send_http_json(entry["peer"], 404, {"ok": false, "error": "未知接口路径。"})
		return true

	var payload = JSON.parse_string(body_text)
	if typeof(payload) != TYPE_DICTIONARY:
		_send_http_json(entry["peer"], 400, {"ok": false, "error": "请求体必须是合法 JSON 对象。"})
		return true

	var cmd := str(payload.get("command", "")).strip_edges()
	var params: Dictionary = payload.get("params", {}) if typeof(payload.get("params", {})) == TYPE_DICTIONARY else {}
	var result := _dispatch_command(cmd, params)
	var code := 200 if bool(result.get("ok", false)) else 400
	_send_http_json(entry["peer"], code, result)
	return true


func _send_http_json(peer: StreamPeerTCP, status_code: int, payload: Dictionary) -> void:
	var reason := "OK" if status_code == 200 else ("Bad Request" if status_code == 400 else ("Unauthorized" if status_code == 401 else "Error"))
	var body := JSON.stringify(payload).to_utf8_buffer()
	var head := (
		"HTTP/1.1 %d %s\r\n" % [status_code, reason]
		+ "Content-Type: application/json; charset=utf-8\r\n"
		+ "Content-Length: %d\r\n" % body.size()
		+ "Cache-Control: no-store\r\n"
		+ "Connection: close\r\n\r\n"
	).to_utf8_buffer()
	peer.put_data(head)
	peer.put_data(body)


func _dispatch_command(cmd: String, params: Dictionary) -> Dictionary:
	match cmd:
		"health":
			return _cmd_health()
		"get_editor_state":
			return _cmd_editor_state()
		"get_scene_tree":
			return _cmd_get_scene_tree(params)
		"create_scene":
			return _cmd_create_scene(params)
		"add_node":
			return _cmd_add_node(params)
		"update_node":
			return _cmd_update_node(params)
		"remove_node":
			return _cmd_remove_node(params)
		"attach_script":
			return _cmd_attach_script(params)
		"instantiate_scene":
			return _cmd_instantiate_scene(params)
		"load_sprite":
			return _cmd_load_sprite(params)
		"save_scene":
			return _cmd_save_scene(params)
		"play_scene":
			return _cmd_play_scene(params)
		"stop_scene":
			return _cmd_stop_scene()
		"capture_screenshot":
			return _cmd_capture_screenshot(params)
		"eval_expression":
			return _cmd_eval_expression(params)
		_:
			return {"ok": false, "error": "不支持的实时命令：%s" % cmd}


func _cmd_health() -> Dictionary:
	var root := EditorInterface.get_edited_scene_root()
	return {
		"ok": true,
		"mode": "live_editor",
		"pluginVersion": PLUGIN_VERSION,
		"godotVersion": Engine.get_version_info().get("string", ""),
		"port": _port,
		"authRequired": not _token.is_empty(),
		"projectPath": ProjectSettings.globalize_path("res://"),
		"currentScene": root.scene_file_path if root != null else "",
		"isPlaying": EditorInterface.is_playing_scene(),
	}


func _cmd_editor_state() -> Dictionary:
	var root := EditorInterface.get_edited_scene_root()
	var selected: Array[String] = []
	var sel := EditorInterface.get_selection()
	if sel != null:
		for node in sel.get_selected_nodes():
			if root != null:
				selected.append(str(root.get_path_to(node)))
			else:
				selected.append(node.name)
	return {
		"ok": true,
		"mode": "live_editor",
		"currentScene": root.scene_file_path if root != null else "",
		"rootName": root.name if root != null else "",
		"rootType": root.get_class() if root != null else "",
		"selectedNodes": selected,
		"isPlaying": EditorInterface.is_playing_scene(),
		"playingScene": EditorInterface.get_playing_scene(),
	}


func _ensure_scene_loaded(scene_path: String) -> Node:
	var clean := scene_path.strip_edges()
	var root := EditorInterface.get_edited_scene_root()
	if clean.is_empty():
		return root
	if not clean.begins_with("res://"):
		clean = "res://" + clean.trim_prefix("/")
	if root != null and root.scene_file_path == clean:
		return root
	if ResourceLoader.exists(clean):
		EditorInterface.open_scene_from_path(clean)
		return EditorInterface.get_edited_scene_root()
	return null


func _resolve_node(root: Node, node_path: String) -> Node:
	var p := node_path.strip_edges()
	if p.is_empty() or p == "." or p == "/":
		return root
	return root.get_node_or_null(NodePath(p))


func _serialize_node_tree(node: Node, root: Node, depth: int, max_depth: int, include_props: bool) -> Dictionary:
	var info := {
		"name": String(node.name),
		"type": node.get_class(),
		"path": "." if node == root else str(root.get_path_to(node)),
		"script": "",
		"children": [],
	}
	var scr = node.get_script()
	if scr is Script:
		info["script"] = scr.resource_path
	if include_props:
		var props: Dictionary = {}
		for key in ["position", "rotation", "scale", "visible", "text", "modulate"]:
			if _has_property(node, key):
				props[key] = _serialize_value(node.get(key))
		info["properties"] = props
	if depth < max_depth:
		var children: Array = []
		for child in node.get_children():
			children.append(_serialize_node_tree(child, root, depth + 1, max_depth, include_props))
		info["children"] = children
	return info


func _has_property(obj: Object, prop_name: String) -> bool:
	for p in obj.get_property_list():
		if p.get("name", "") == prop_name:
			return true
	return false


func _cmd_get_scene_tree(params: Dictionary) -> Dictionary:
	var root := _ensure_scene_loaded(str(params.get("scene_path", "")))
	if root == null:
		return {"ok": false, "error": "当前无已打开场景或目标场景不存在。"}
	var max_depth := clampi(int(params.get("max_depth", 8)), 1, 24)
	var include_props := bool(params.get("include_properties", false))
	return {
		"ok": true,
		"mode": "live_editor",
		"scenePath": root.scene_file_path,
		"tree": _serialize_node_tree(root, root, 0, max_depth, include_props),
	}


func _cmd_create_scene(params: Dictionary) -> Dictionary:
	var scene_path := str(params.get("scene_path", "")).strip_edges()
	var root_type := str(params.get("root_type", "Node3D")).strip_edges()
	var root_name := str(params.get("root_name", "")).strip_edges()
	if scene_path.is_empty():
		return {"ok": false, "error": "缺少 scene_path 参数。"}
	if not scene_path.begins_with("res://"):
		scene_path = "res://" + scene_path.trim_prefix("/")
	if not ClassDB.class_exists(root_type) or not ClassDB.can_instantiate(root_type):
		return {"ok": false, "error": "无法实例化的节点类型：%s" % root_type}
	var root = ClassDB.instantiate(root_type)
	if not (root is Node):
		return {"ok": false, "error": "%s 不是 Node 子类。" % root_type}
	if not root_name.is_empty():
		root.name = root_name
	else:
		root.name = scene_path.get_file().get_basename()
	var packed := PackedScene.new()
	var pack_err := packed.pack(root)
	if pack_err != OK:
		root.free()
		return {"ok": false, "error": "打包场景失败（错误码 %d）。" % pack_err}
	var dir_path := ProjectSettings.globalize_path(scene_path.get_base_dir())
	DirAccess.make_dir_recursive_absolute(dir_path)
	var save_err := ResourceSaver.save(packed, scene_path)
	root.free()
	if save_err != OK:
		return {"ok": false, "error": "保存场景失败（错误码 %d）。" % save_err}
	EditorInterface.open_scene_from_path(scene_path)
	return {"ok": true, "mode": "live_editor", "scenePath": scene_path, "rootType": root_type}


func _cmd_add_node(params: Dictionary) -> Dictionary:
	var root := _ensure_scene_loaded(str(params.get("scene_path", "")))
	if root == null:
		return {"ok": false, "error": "目标场景未打开或不存在。"}
	var parent := _resolve_node(root, str(params.get("parent_path", ".")))
	if parent == null:
		return {"ok": false, "error": "未找到父节点。"}
	var node_type := str(params.get("node_type", "")).strip_edges()
	var node_name := str(params.get("node_name", "")).strip_edges()
	if not ClassDB.class_exists(node_type) or not ClassDB.can_instantiate(node_type):
		return {"ok": false, "error": "无法实例化的节点类型：%s" % node_type}
	var node = ClassDB.instantiate(node_type)
	if not (node is Node):
		return {"ok": false, "error": "%s 不是 Node 子类。" % node_type}
	if not node_name.is_empty():
		node.name = node_name
	var props = params.get("properties", {})
	if typeof(props) == TYPE_DICTIONARY:
		for k in props.keys():
			node.set(str(k), _deserialize_value(props[k]))
	var script_path := str(params.get("script_path", "")).strip_edges()
	if not script_path.is_empty() and ResourceLoader.exists(script_path):
		node.set_script(load(script_path))

	var undo := get_undo_redo()
	undo.create_action("VCP MCP: 添加节点 %s" % node.name)
	undo.add_do_method(parent, "add_child", node, true)
	undo.add_do_method(node, "set_owner", root)
	undo.add_do_reference(node)
	undo.add_undo_method(parent, "remove_child", node)
	undo.commit_action()
	if bool(params.get("save", true)):
		EditorInterface.save_scene()
	return {
		"ok": true,
		"mode": "live_editor",
		"nodeName": String(node.name),
		"nodePath": str(root.get_path_to(node)),
		"nodeType": node_type,
		"saved": bool(params.get("save", true)),
	}


func _cmd_update_node(params: Dictionary) -> Dictionary:
	var root := _ensure_scene_loaded(str(params.get("scene_path", "")))
	if root == null:
		return {"ok": false, "error": "目标场景未打开或不存在。"}
	var node := _resolve_node(root, str(params.get("node_path", ".")))
	if node == null:
		return {"ok": false, "error": "未找到目标节点。"}
	var props = params.get("properties", {})
	if typeof(props) != TYPE_DICTIONARY or props.is_empty():
		return {"ok": false, "error": "properties 必须为非空字典。"}
	var undo := get_undo_redo()
	undo.create_action("VCP MCP: 更新节点属性 %s" % node.name)
	var updated: Array[String] = []
	for k in props.keys():
		var prop_name := str(k)
		var old_val = node.get(prop_name)
		var new_val = _deserialize_value(props[k])
		undo.add_do_property(node, prop_name, new_val)
		undo.add_undo_property(node, prop_name, old_val)
		updated.append(prop_name)
	undo.commit_action()
	if bool(params.get("save", true)):
		EditorInterface.save_scene()
	return {
		"ok": true,
		"mode": "live_editor",
		"nodePath": "." if node == root else str(root.get_path_to(node)),
		"updated": updated,
		"saved": bool(params.get("save", true)),
	}


func _cmd_remove_node(params: Dictionary) -> Dictionary:
	var root := _ensure_scene_loaded(str(params.get("scene_path", "")))
	if root == null:
		return {"ok": false, "error": "目标场景未打开或不存在。"}
	var node_path := str(params.get("node_path", "")).strip_edges()
	var node := _resolve_node(root, node_path)
	if node == null or node == root:
		return {"ok": false, "error": "未找到目标节点或禁止删除根节点。"}
	var parent := node.get_parent()
	if parent == null:
		return {"ok": false, "error": "目标节点无父节点。"}
	var undo := get_undo_redo()
	undo.create_action("VCP MCP: 删除节点 %s" % node.name)
	undo.add_do_method(parent, "remove_child", node)
	undo.add_undo_method(parent, "add_child", node)
	undo.add_undo_method(node, "set_owner", root)
	undo.add_undo_reference(node)
	undo.commit_action()
	if bool(params.get("save", true)):
		EditorInterface.save_scene()
	return {"ok": true, "mode": "live_editor", "removed": node_path}


func _cmd_attach_script(params: Dictionary) -> Dictionary:
	var root := _ensure_scene_loaded(str(params.get("scene_path", "")))
	if root == null:
		return {"ok": false, "error": "目标场景未打开或不存在。"}
	var node := _resolve_node(root, str(params.get("node_path", ".")))
	if node == null:
		return {"ok": false, "error": "未找到目标节点。"}
	var script_path := str(params.get("script_path", "")).strip_edges()
	if not script_path.begins_with("res://"):
		script_path = "res://" + script_path.trim_prefix("/")
	if not ResourceLoader.exists(script_path):
		return {"ok": false, "error": "脚本不存在：%s" % script_path}
	var scr = load(script_path)
	var old_scr = node.get_script()
	var undo := get_undo_redo()
	undo.create_action("VCP MCP: 挂载脚本 %s" % script_path)
	undo.add_do_method(node, "set_script", scr)
	undo.add_undo_method(node, "set_script", old_scr)
	undo.commit_action()
	if bool(params.get("save", true)):
		EditorInterface.save_scene()
	return {"ok": true, "mode": "live_editor", "scriptPath": script_path}


func _cmd_instantiate_scene(params: Dictionary) -> Dictionary:
	var root := _ensure_scene_loaded(str(params.get("scene_path", "")))
	if root == null:
		return {"ok": false, "error": "目标场景未打开或不存在。"}
	var parent := _resolve_node(root, str(params.get("parent_path", ".")))
	if parent == null:
		return {"ok": false, "error": "未找到父节点。"}
	var instance_path := str(params.get("instance_path", "")).strip_edges()
	if not instance_path.begins_with("res://"):
		instance_path = "res://" + instance_path.trim_prefix("/")
	var packed = load(instance_path)
	if not (packed is PackedScene):
		return {"ok": false, "error": "子场景加载失败：%s" % instance_path}
	var inst: Node = packed.instantiate()
	var custom_name := str(params.get("node_name", "")).strip_edges()
	if not custom_name.is_empty():
		inst.name = custom_name
	var undo := get_undo_redo()
	undo.create_action("VCP MCP: 实例化子场景 %s" % inst.name)
	undo.add_do_method(parent, "add_child", inst, true)
	undo.add_do_method(inst, "set_owner", root)
	undo.add_do_reference(inst)
	undo.add_undo_method(parent, "remove_child", inst)
	undo.commit_action()
	if bool(params.get("save", true)):
		EditorInterface.save_scene()
	return {"ok": true, "mode": "live_editor", "nodePath": str(root.get_path_to(inst)), "instancePath": instance_path}


func _cmd_load_sprite(params: Dictionary) -> Dictionary:
	var root := _ensure_scene_loaded(str(params.get("scene_path", "")))
	if root == null:
		return {"ok": false, "error": "目标场景未打开或不存在。"}
	var node := _resolve_node(root, str(params.get("node_path", ".")))
	if node == null:
		return {"ok": false, "error": "未找到目标节点。"}
	var tex_path := str(params.get("texture_path", "")).strip_edges()
	if not tex_path.begins_with("res://"):
		tex_path = "res://" + tex_path.trim_prefix("/")
	var tex = load(tex_path)
	if not (tex is Texture2D):
		return {"ok": false, "error": "纹理资源无效：%s" % tex_path}
	var undo := get_undo_redo()
	undo.create_action("VCP MCP: 设置纹理 %s" % node.name)
	undo.add_do_property(node, "texture", tex)
	undo.add_undo_property(node, "texture", node.get("texture"))
	undo.commit_action()
	if bool(params.get("save", true)):
		EditorInterface.save_scene()
	return {"ok": true, "mode": "live_editor", "texturePath": tex_path}


func _cmd_save_scene(params: Dictionary) -> Dictionary:
	var save_as := str(params.get("save_as", "")).strip_edges()
	if not save_as.is_empty():
		if not save_as.begins_with("res://"):
			save_as = "res://" + save_as.trim_prefix("/")
		EditorInterface.save_scene_as(save_as)
		return {"ok": true, "mode": "live_editor", "saved": true, "saveAs": save_as}
	var err: Error = EditorInterface.save_scene()
	if err != OK:
		return {"ok": false, "error": "保存场景失败（错误码 %d）。" % err}
	return {"ok": true, "mode": "live_editor", "saved": true}


func _cmd_play_scene(params: Dictionary) -> Dictionary:
	var scene_path := str(params.get("scene_path", "")).strip_edges()
	if scene_path.is_empty():
		EditorInterface.play_main_scene()
	else:
		if not scene_path.begins_with("res://"):
			scene_path = "res://" + scene_path.trim_prefix("/")
		EditorInterface.play_custom_scene(scene_path)
	return {"ok": true, "mode": "live_editor", "playing": true, "scenePath": scene_path}


func _cmd_stop_scene() -> Dictionary:
	EditorInterface.stop_playing_scene()
	return {"ok": true, "mode": "live_editor", "playing": false}


func _cmd_capture_screenshot(params: Dictionary) -> Dictionary:
	var output_path := str(params.get("output_path", "")).strip_edges()
	var mode := str(params.get("viewport", "3d")).to_lower()
	var vp: Viewport = null
	if mode == "2d":
		vp = EditorInterface.get_editor_viewport_2d()
	elif mode == "main":
		vp = EditorInterface.get_base_control().get_viewport()
	else:
		vp = EditorInterface.get_editor_viewport_3d(0)
	if vp == null:
		vp = EditorInterface.get_base_control().get_viewport()
	var tex := vp.get_texture()
	if tex == null:
		return {"ok": false, "error": "无法获取视口纹理。"}
	var img := tex.get_image()
	if img == null or img.is_empty():
		return {"ok": false, "error": "视口图像为空。"}
	if output_path.is_empty():
		output_path = OS.get_cache_dir().path_join("vcp_godot_screenshot.png")
	var err := img.save_png(output_path)
	if err != OK:
		return {"ok": false, "error": "保存截图失败（错误码 %d）。" % err}
	return {
		"ok": true,
		"mode": "live_editor",
		"path": output_path,
		"width": img.get_width(),
		"height": img.get_height(),
	}


func _cmd_eval_expression(params: Dictionary) -> Dictionary:
	var expr_text := str(params.get("expression", "")).strip_edges()
	if expr_text.is_empty():
		return {"ok": false, "error": "缺少 expression 参数。"}
	var expr := Expression.new()
	var parse_err := expr.parse(expr_text)
	if parse_err != OK:
		return {"ok": false, "error": "表达式解析失败：%s" % expr.get_error_text()}
	var root := EditorInterface.get_edited_scene_root()
	var result = expr.execute([], root if root != null else self)
	if expr.has_execute_failed():
		return {"ok": false, "error": "表达式执行失败：%s" % expr.get_error_text()}
	return {"ok": true, "mode": "live_editor", "value": _serialize_value(result)}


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
				var res_path := str(val.get("path", "")).strip_edges()
				if not res_path.begins_with("res://"):
					res_path = "res://" + res_path.trim_prefix("/")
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
