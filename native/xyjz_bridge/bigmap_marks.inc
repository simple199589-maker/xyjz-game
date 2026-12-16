// Only this layer is owned by the bridge. Do not alter UIMapScene's flag dictionary/handlers.
static constexpr uint32_t kBigMapMarkKind = 6;
static constexpr size_t kMaxBigMapMarks = 512;
enum BigMapIcon : uint32_t { kMonsterArea, kMineral, kOtherGate, kGreenGate, kBlueGate, kBigMapIconCount };
static uint32_t g_bigmap_layer_handle = 0;
static uint32_t g_bigmap_layer_map = 0;

struct BigMapMark { uint32_t kind; float x, z; };
struct BigMapPosition { float x, y; };
static_assert(sizeof(BigMapMark) == 12, "big map marker wire layout");

template<typename T>
static T ReadMapUiField(Il2CppApi* api, void* object, const char* name) {
  void* klass = ReadObjectClass(object);
  void* iter = nullptr;
  if (!klass) return {};
  while (void* field = api->class_get_fields(klass, &iter)) {
    const char* field_name = api->field_get_name(field);
    if (!field_name || strcmp(field_name, name) != 0 || IsStaticField(api, field)) continue;
    int32_t offset = api->field_get_offset(field);
    if (offset < 16 || offset >= 0x2000) return {};
    T value{};
    memcpy(&value, static_cast<uint8_t*>(object) + offset, sizeof(value));
    return value;
  }
  return {};
}

static void* InvokeMapUi(Il2CppApi* api, void* object, const char* method,
                         uint32_t count, void** args, bool* ok) {
  return DoorInvoke(api, FindMethod(api, ReadObjectClass(object), method, count), object, args, ok);
}

static bool MapUiIsShown(Il2CppApi* api, void* object, bool* ok) {
  return object && DoorBool(InvokeMapUi(api, object, "get_visible", 0, nullptr, ok)) &&
      DoorBool(InvokeMapUi(api, object, "get_onStage", 0, nullptr, ok));
}

static float MapUiFloat(Il2CppApi* api, void* object, const char* getter, bool* ok) {
  void* boxed = InvokeMapUi(api, object, getter, 0, nullptr, ok);
  float value = 0.0f;
  if (!boxed) *ok = false;
  if (*ok) {
    memcpy(&value, static_cast<uint8_t*>(boxed) + 16, sizeof(value));
    if (!isfinite(value)) *ok = false;
  }
  return value;
}

static bool DisposeMapUiLayer(Il2CppApi* api, void* object) {
  if (!object) return true;
  bool ok = true;
  if (DoorBool(InvokeMapUi(api, object, "get_isDisposed", 0, nullptr, &ok))) return true;
  void* parent = ok ? InvokeMapUi(api, object, "get_parent", 0, nullptr, &ok) : nullptr;
  if (parent && ok) {
    bool dispose = true;
    void* args[] = {object, &dispose};
    InvokeMapUi(api, parent, "RemoveChild", 2, args, &ok);
  } else if (ok) {
    InvokeMapUi(api, object, "Dispose", 0, nullptr, &ok);
  }
  return ok;
}

static bool ClearMapUiLayer(Il2CppApi* api, void* (*get_target)(uint32_t)) {
  if (!g_bigmap_layer_handle) return true;
  if (!DisposeMapUiLayer(api, get_target(g_bigmap_layer_handle))) return false;
  api->gchandle_free(g_bigmap_layer_handle);
  g_bigmap_layer_handle = g_bigmap_layer_map = 0;
  return true;
}

static bool ProjectBigMapPoint(Il2CppApi* api, void* project, void* data, BigMapPosition scene_pos,
                               BigMapPosition* origin, BigMapPosition* result, bool* ok) {
  void* args[] = {data, &scene_pos, origin};
  void* boxed = DoorInvoke(api, project, nullptr, args, ok);
  if (!boxed) *ok = false;
  if (!*ok) return false;
  memcpy(result, static_cast<uint8_t*>(boxed) + 16, sizeof(*result));
  return isfinite(result->x) && isfinite(result->y);
}

static bool HasOtherGateAt(const BigMapMark& point, const BigMapMark* points, size_t count) {
  const auto other = point.kind == kGreenGate ? kBlueGate : kGreenGate;
  for (size_t i = 0; i < count; ++i) {
    if (points[i].kind == other && fabsf(points[i].x - point.x) <= 0.01f &&
        fabsf(points[i].z - point.z) <= 0.01f) return true;
  }
  return false;
}

static bool InvokeBigMapMarks() {
  if (!g_shared || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("big map marks require the game main thread");
    return false;
  }
  const uint64_t size = g_shared->argument1;
  const uint64_t map_id = g_shared->argument2;
  if ((size % sizeof(BigMapMark)) || size > kMaxBigMapMarks * sizeof(BigMapMark) ||
      map_id > INT32_MAX || (size && !map_id)) {
    SetNote("invalid big map mark payload");
    return false;
  }
  const size_t count = static_cast<size_t>(size / sizeof(BigMapMark));
  BigMapMark points[kMaxBigMapMarks]{};
  memcpy(points, (const void*)g_shared->response, static_cast<size_t>(size));
  ClearResponse();
  bool used[kBigMapIconCount]{};
  for (size_t i = 0; i < count; ++i) {
    const auto& mark = points[i];
    if (mark.kind >= kBigMapIconCount || !isfinite(mark.x) || !isfinite(mark.z) ||
        fabsf(mark.x) > 100000.0f || fabsf(mark.z) > 100000.0f) {
      SetNote("invalid big map mark coordinate or category");
      return false;
    }
    used[mark.kind] = true;
  }
  Il2CppApi api{};
  HMODULE game = GetModuleHandleW(L"GameAssembly.dll");
  using HandleTarget = void* (*)(uint32_t);
  auto get_target = game ? Resolve<HandleTarget>(game, "il2cpp_gchandle_get_target") : nullptr;
  if (!LoadIl2Cpp(&api) || !get_target || !api.gchandle_new || !api.gchandle_free || !api.string_new) {
    SetNote("big map rendering unavailable: managed API missing");
    return false;
  }
  if (!count) {
    const bool cleared = (!map_id || map_id == g_bigmap_layer_map) && g_bigmap_layer_handle;
    if (cleared && !ClearMapUiLayer(&api, get_target)) {
      SetNote("could not dispose the previous big map marks");
      return false;
    }
    AppendResponse("{\"cleared\":%s,\"created\":0}", cleared ? "true" : "false");
    return true;
  }
  void* domain = api.domain_get();
  if (!domain) { SetNote("managed domain unavailable"); return false; }
  void* ui_class = FindRuntimeClass(&api, domain, "UIComponent", "Sining");
  void* scene_class = FindRuntimeClass(&api, domain, "UIMapScene", "Sining");
  void* root_class = FindRuntimeClass(&api, domain, "UI_c_miniMapIcon", "z_UIMap");
  void* component_class = FindRuntimeClass(&api, domain, "GComponent", "FairyGUI");
  void* flag_class = FindRuntimeClass(&api, domain, "UI_c_flagIcon", "z_UIMap");
  void* package_class = FindRuntimeClass(&api, domain, "UIPackage", "FairyGUI");
  bool ok = true;
  void* ui = DoorInvoke(&api, FindMethod(&api, ui_class, "get_Instance", 0), nullptr, nullptr, &ok);
  void* name_args[] = {api.string_new("UIMapScene")};
  void* scene = ui ? DoorInvoke(&api, FindMethod(&api, ui_class, "GetUISceneByName", 1), ui, name_args, &ok) : nullptr;
  if (!ok || !scene_class || !scene || ReadObjectClass(scene) != scene_class) {
    SetNote("scene map is not open");
    return false;
  }
  void* ui_root = InvokeMapUi(&api, scene, "GetUIRoot", 0, nullptr, &ok);
  void* flags = ReadMapUiField<void*>(&api, scene, "FlagIconRoot");
  if (!root_class || !flags || ReadObjectClass(flags) != root_class ||
      !MapUiIsShown(&api, ui_root, &ok) || !MapUiIsShown(&api, flags, &ok)) {
    SetNote("scene map content is not visible (world view or closed)");
    return false;
  }
  void* pane = ReadMapUiField<void*>(&api, ui_root, "m_c_UIMap");
  void* map_mode = ReadMapUiField<void*>(&api, pane, "m_state_showWorld");
  void* boxed_mode = map_mode ? InvokeMapUi(&api, map_mode, "get_selectedIndex", 0, nullptr, &ok) : nullptr;
  int32_t mode = -1;
  if (ok && boxed_mode) memcpy(&mode, static_cast<uint8_t*>(boxed_mode) + 16, sizeof(mode));
  if (mode != 0 || ReadMapUiField<void*>(&api, pane, "m_miniMapIcon") != flags) {
    SetNote("scene map content is not visible (world view or closed)");
    return false;
  }
  void* config = ReadMapUiField<void*>(&api, scene, "m_mapConfig");
  void* data = InvokeMapUi(&api, scene, "get_m_miniMapDataCom", 0, nullptr, &ok);
  void* active_config = data ? InvokeMapUi(&api, data, "get_CurMapConfig", 0, nullptr, &ok) : nullptr;
  void* boxed_id = active_config ? InvokeMapUi(&api, active_config, "get_Id", 0, nullptr, &ok) : nullptr;
  int32_t current_id = 0, ui_id = 0;
  if (ok && boxed_id) memcpy(&current_id, static_cast<uint8_t*>(boxed_id) + 16, sizeof(current_id));
  void* boxed_ui_id = config ? InvokeMapUi(&api, config, "get_Id", 0, nullptr, &ok) : nullptr;
  if (ok && boxed_ui_id) memcpy(&ui_id, static_cast<uint8_t*>(boxed_ui_id) + 16, sizeof(ui_id));
  if (current_id <= 0 || current_id != ui_id || static_cast<uint64_t>(current_id) != map_id) {
    SetNote("scene map changed before rendering");
    return false;
  }
  // This is the first scene-map tile, even on maps with a second tile.
  void* loader = ReadMapUiField<void*>(&api, flags, "m_loader_icon1");
  void* loader_class = FindRuntimeClass(&api, domain, "GLoader", "FairyGUI");
  if (!loader_class || !loader || ReadObjectClass(loader) != loader_class) {
    SetNote("scene map image component unavailable");
    return false;
  }
  const bool shown = MapUiIsShown(&api, loader, &ok);
  const float width = MapUiFloat(&api, loader, "get_width", &ok);
  const float height = MapUiFloat(&api, loader, "get_height", &ok);
  void* texture = InvokeMapUi(&api, loader, "get_texture", 0, nullptr, &ok);
  if (!ok) {
    SetNote("scene map image component unavailable");
    return false;
  }
  if (!shown || !texture || width <= 1.0f || height <= 1.0f) {
    SetNote("scene map image is still loading");
    return false;
  }
  // UIMapScene's wrapper passes a cached offset. Call the same native projection
  // with the live tile origin in FlagIconRoot, which scrolls together with the layer.
  BigMapPosition image_origin{MapUiFloat(&api, loader, "get_x", &ok),
                              MapUiFloat(&api, loader, "get_y", &ok)};
  void* map_system_class = FindRuntimeClass(&api, domain, "MapMiniMapDataComponentSystem", "Sining");
  void* create_flag = FindMethod(&api, flag_class, "CreateInstance", 0);
  void* project = FindMethod(&api, map_system_class, "SceneToUIPosition", 3);
  void* icon_url = FindMethod(&api, package_class, "GetItemURL", 2);
  void* ctor = FindMethod(&api, component_class, ".ctor", 0);
  void* create_image = FindMethod(&api, package_class, "CreateObjectFromURL", 1);
  if (!ok || !create_flag || !project || !icon_url || !ctor || (used[kMonsterArea] && !create_image)) {
    SetNote("native scene map renderer unavailable");
    return false;
  }

  // Native z_UIMap art: range circle, mineral crystal, ordinary/green/blue gates.
  const char* assets[kBigMapIconCount] = {"fanwei", "122", "411", "303", "304"};
  void* icons[kBigMapIconCount]{};
  uint32_t icon_handles[kBigMapIconCount]{};
  for (size_t i = 0; i < kBigMapIconCount && ok; ++i) {
    if (!used[i]) continue;
    void* args[] = {api.string_new("z_UIMap"), api.string_new(assets[i])};
    icons[i] = DoorInvoke(&api, icon_url, nullptr, args, &ok);
    if (icons[i]) icon_handles[i] = api.gchandle_new(icons[i], true);
    if (!icon_handles[i]) ok = false;
  }
  void* layer = ok ? api.object_new(component_class) : nullptr;
  uint32_t layer_handle = layer ? api.gchandle_new(layer, true) : 0;
  ok = ok && layer_handle != 0;
  if (ok) DoorInvoke(&api, ctor, layer, nullptr, &ok);
  bool touchable = false;
  void* touch_args[] = {&touchable};
  int32_t sorting_order = 95;
  void* order_args[] = {&sorting_order};
  if (ok) InvokeMapUi(&api, layer, "set_touchable", 1, touch_args, &ok);
  if (ok) InvokeMapUi(&api, layer, "set_sortingOrder", 1, order_args, &ok);
  // The learned centers merge nearby observations within 15 scene units.
  // Project that diameter into map coordinates and retain a readable minimum size.
  float diameter = 24.0f;
  if (used[kMonsterArea] && ok) {
    BigMapPosition start{}, end{};
    if (ProjectBigMapPoint(&api, project, data, {0.0f, 0.0f}, &image_origin, &start, &ok) &&
        ProjectBigMapPoint(&api, project, data, {30.0f, 30.0f}, &image_origin, &end, &ok)) {
      diameter = fmaxf(diameter, fmaxf(fabsf(end.x - start.x), fabsf(end.y - start.y)));
    }
  }
  size_t created[kBigMapIconCount]{};
  size_t total = 0;
  for (size_t i = 0; i < count && ok; ++i) {
    const auto& point = points[i];
    BigMapPosition pos{};
    if (!ProjectBigMapPoint(&api, project, data, {point.x, point.z}, &image_origin, &pos, &ok) ||
        fabsf(pos.x) > 16384 || fabsf(pos.y) > 16384) continue;
    const bool area = point.kind == kMonsterArea;
    void* icon_args[] = {icons[point.kind]};
    void* marker = DoorInvoke(&api, area ? create_image : create_flag, nullptr,
                              area ? icon_args : nullptr, &ok);
    if (!ok || !marker) { ok = false; break; }
    if (area) {
      // Draw translucent areas behind the point icons, centered on the old dot.
      int32_t back = 0;
      void* add_args[] = {marker, &back};
      InvokeMapUi(&api, layer, "AddChildAt", 2, add_args, &ok);
    } else {
      void* add_args[] = {marker};
      InvokeMapUi(&api, layer, "AddChild", 1, add_args, &ok);
    }
    if (!ok) { DisposeMapUiLayer(&api, marker); break; }
    InvokeMapUi(&api, marker, "set_touchable", 1, touch_args, &ok);
    if (area) {
      float half = 0.5f;
      bool as_anchor = true;
      void* pivot_args[] = {&half, &half, &as_anchor};
      InvokeMapUi(&api, marker, "SetPivot", 3, pivot_args, &ok);
      void* size_args[] = {&diameter, &diameter};
      InvokeMapUi(&api, marker, "SetSize", 2, size_args, &ok);
    } else {
      InvokeMapUi(&api, marker, "set_icon", 1, icon_args, &ok);
      BigMapPosition scale{0.85f, 0.85f};
      void* scale_args[] = {&scale};
      InvokeMapUi(&api, marker, "set_scale", 1, scale_args, &ok);
      if ((point.kind == kGreenGate || point.kind == kBlueGate) && HasOtherGateAt(point, points, count)) {
        pos.x += point.kind == kGreenGate ? -10.0f : 10.0f;
      }
    }
    void* set_args[] = {&pos.x, &pos.y};
    InvokeMapUi(&api, marker, "SetXY", 2, set_args, &ok);
    if (ok) { ++created[point.kind]; ++total; }
  }
  for (auto handle : icon_handles) if (handle) api.gchandle_free(handle);
  if (ok && total) {
    void* add_args[] = {layer};
    InvokeMapUi(&api, flags, "AddChild", 1, add_args, &ok);
    if (ok) ok = ClearMapUiLayer(&api, get_target);
  } else {
    ok = false;
  }
  if (!ok) {
    if (layer_handle) { DisposeMapUiLayer(&api, layer); api.gchandle_free(layer_handle); }
    SetNote("native scene map icon creation failed");
    return false;
  }
  g_bigmap_layer_handle = layer_handle;
  g_bigmap_layer_map = static_cast<uint32_t>(map_id);
  AppendResponse("{\"map_id\":%u,\"monster\":%zu,\"mineral\":%zu,\"gate\":%zu,"
                 "\"green_gate\":%zu,\"blue_gate\":%zu,\"other_gate\":%zu}",
                 g_bigmap_layer_map, created[kMonsterArea], created[kMineral],
                 created[kOtherGate] + created[kGreenGate] + created[kBlueGate],
                 created[kGreenGate], created[kBlueGate], created[kOtherGate]);
  SetNote("scene map marks rendered");
  return true;
}
