#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <tlhelp32.h>
#include <stdint.h>
#include <stdio.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <ctype.h>
#include <math.h>
#include <vector>
#include <string>
#include <atomic>

#include "bridge_protocol.h"

static HANDLE g_mapping = nullptr;
static HANDLE g_command_event = nullptr;
static XyjzBridgeShared* g_shared = nullptr;
static volatile LONG g_stop = 0;
static std::vector<void*> g_marker_objects[2];
static volatile int g_marker_step = 0;
static volatile LONG g_packet_lock = 0;
static volatile ULONGLONG g_last_patch_tick = 0;

using SendFn = int (WSAAPI *)(SOCKET, const char*, int, int);
using RecvFn = int (WSAAPI *)(SOCKET, char*, int, int);
using WsaSendFn = int (WSAAPI *)(SOCKET, LPWSABUF, DWORD, LPDWORD, DWORD,
                                 LPWSAOVERLAPPED, LPWSAOVERLAPPED_COMPLETION_ROUTINE);
using WsaRecvFn = int (WSAAPI *)(SOCKET, LPWSABUF, DWORD, LPDWORD, LPDWORD,
                                 LPWSAOVERLAPPED, LPWSAOVERLAPPED_COMPLETION_ROUTINE);
using SendToFn = int (WSAAPI *)(SOCKET, const char*, int, int, const sockaddr*, int);
using RecvFromFn = int (WSAAPI *)(SOCKET, char*, int, int, sockaddr*, int*);
using WsaSendToFn = int (WSAAPI *)(SOCKET, LPWSABUF, DWORD, LPDWORD, DWORD,
                                   const sockaddr*, int, LPWSAOVERLAPPED,
                                   LPWSAOVERLAPPED_COMPLETION_ROUTINE);
using WsaRecvFromFn = int (WSAAPI *)(SOCKET, LPWSABUF, DWORD, LPDWORD, LPDWORD,
                                     sockaddr*, LPINT, LPWSAOVERLAPPED,
                                     LPWSAOVERLAPPED_COMPLETION_ROUTINE);
using ConnectFn = int (WSAAPI *)(SOCKET, const sockaddr*, int);
using WsaConnectFn = int (WSAAPI *)(SOCKET, const sockaddr*, int, LPWSABUF,
                                    LPWSABUF, LPQOS, LPQOS);
using AcceptFn = SOCKET (WSAAPI *)(SOCKET, sockaddr*, int*);
using WsaAcceptFn = SOCKET (WSAAPI *)(SOCKET, sockaddr*, LPINT,
                                      LPCONDITIONPROC, DWORD);
using CloseSocketFn = int (WSAAPI *)(SOCKET);

static SendFn g_original_send = nullptr;
static RecvFn g_original_recv = nullptr;
static WsaSendFn g_original_wsasend = nullptr;
static WsaRecvFn g_original_wsarecv = nullptr;
static SendToFn g_original_sendto = nullptr;
static RecvFromFn g_original_recvfrom = nullptr;
static WsaSendToFn g_original_wsasendto = nullptr;
static WsaRecvFromFn g_original_wsarecvfrom = nullptr;
static ConnectFn g_original_connect = nullptr;
static WsaConnectFn g_original_wsaconnect = nullptr;
static AcceptFn g_original_accept = nullptr;
static WsaAcceptFn g_original_wsaaccept = nullptr;
static CloseSocketFn g_original_closesocket = nullptr;

static void CapturePacket(uint32_t direction, uint32_t api, SOCKET socket,
                          const void* payload, size_t payload_len,
                          int64_t return_value, int error_code, uint32_t flags,
                          const sockaddr* remote_hint = nullptr,
                          int remote_hint_len = 0);

template <typename T>
static T Resolve(HMODULE module, const char* name);

using DomainGet = void* (*)();
using ThreadAttach = void* (*)(void*);
using ThreadDetach = void (*)(void*);
using DomainGetAssemblies = const void** (*)(void*, size_t*);
using AssemblyGetImage = void* (*)(const void*);
using ImageGetName = const char* (*)(const void*);
using ImageGetClassCount = size_t (*)(const void*);
using ImageGetClass = void* (*)(const void*, size_t);
using ClassGetName = const char* (*)(void*);
using ClassGetNamespace = const char* (*)(void*);
using ClassGetParent = void* (*)(void*);
using ClassGetFields = void* (*)(void*, void**);
using FieldGetName = const char* (*)(void*);
using FieldGetOffset = int32_t (*)(void*);
using FieldGetType = const void* (*)(void*);
using TypeGetName = char* (*)(const void*);
using ClassGetType = const void* (*)(void*);
using ClassFromType = void* (*)(const void*);
using TypeGetObject = void* (*)(const void*);
using ClassGetMethods = void* (*)(void*, void**);
using MethodGetName = const char* (*)(void*);
using MethodGetParamCount = uint32_t (*)(void*);
using MethodGetParamName = const char* (*)(void*, uint32_t);
using MethodGetParam = const void* (*)(void*, uint32_t);
using RuntimeInvoke = void* (*)(void*, void*, void**, void**);
using FormatException = void (*)(void*, char*, int);
using ObjectGetClass = void* (*)(void*);
using StringLength = int32_t (*)(void*);
using StringChars = const wchar_t* (*)(void*);
using ObjectNew = void* (*)(void*);
using ClassIsValueType = bool (*)(void*);
using ClassValueSize = int32_t (*)(void*, uint32_t*);
using ArrayNew = void* (*)(void*, uintptr_t);
using ArrayNewSpecific = void* (*)(void*, uintptr_t);
using GcWbarrierSetField = void (*)(void*, void**, void*);
using StringNew = void* (*)(const char*);
using FieldGetFlags = int32_t (*)(void*);
using ClassGetStaticFieldData = void* (*)(void*);
using GcHandleNew = uint32_t (*)(void*, bool);
using GcHandleFree = void (*)(uint32_t);

struct Il2CppApi {
  DomainGet domain_get = nullptr;
  ThreadAttach thread_attach = nullptr;
  ThreadDetach thread_detach = nullptr;
  DomainGetAssemblies domain_get_assemblies = nullptr;
  AssemblyGetImage assembly_get_image = nullptr;
  ImageGetName image_get_name = nullptr;
  ImageGetClassCount image_get_class_count = nullptr;
  ImageGetClass image_get_class = nullptr;
  ClassGetName class_get_name = nullptr;
  ClassGetNamespace class_get_namespace = nullptr;
  ClassGetParent class_get_parent = nullptr;
  ClassGetFields class_get_fields = nullptr;
  FieldGetName field_get_name = nullptr;
  FieldGetOffset field_get_offset = nullptr;
  FieldGetType field_get_type = nullptr;
  TypeGetName type_get_name = nullptr;
  ClassGetType class_get_type = nullptr;
  ClassFromType class_from_type = nullptr;
  TypeGetObject type_get_object = nullptr;
  ClassGetMethods class_get_methods = nullptr;
  MethodGetName method_get_name = nullptr;
  MethodGetParamCount method_get_param_count = nullptr;
  MethodGetParamName method_get_param_name = nullptr;
  MethodGetParam method_get_param = nullptr;
  RuntimeInvoke runtime_invoke = nullptr;
  FormatException format_exception = nullptr;
  FormatException format_stack_trace = nullptr;
  ObjectNew object_new = nullptr;
  ClassIsValueType class_is_valuetype = nullptr;
  ClassValueSize class_value_size = nullptr;
  ArrayNew array_new = nullptr;
  ArrayNewSpecific array_new_specific = nullptr;
  GcWbarrierSetField gc_wbarrier_set_field = nullptr;
  StringNew string_new = nullptr;
  FieldGetFlags field_get_flags = nullptr;
  ClassGetStaticFieldData class_get_static_field_data = nullptr;
  GcHandleNew gchandle_new = nullptr;
  GcHandleFree gchandle_free = nullptr;
};

// Unity/IL2CPP 实例接口必须在游戏主线程调用。命令线程会把这类指令投递到
// 游戏窗口消息泵执行；主线程本来就挂在 IL2CPP 域上，不能再 attach/detach，
// 否则引擎的线程状态会被破坏（表现为贴图/模型错乱、长时间运行后卡死）。
static std::atomic<DWORD> g_main_thread_id{0};

static void* BridgeAttachThread(Il2CppApi& api, void* domain) {
  if (!domain) return nullptr;
  if (g_main_thread_id && GetCurrentThreadId() == g_main_thread_id) {
    // 主线程已挂接：返回一个非空哨兵，调用方只用于判空与 detach。
    return reinterpret_cast<void*>(1);
  }
  return api.thread_attach(domain);
}

static void BridgeDetachThread(Il2CppApi& api, void* thread) {
  if (!thread) return;
  if (g_main_thread_id && GetCurrentThreadId() == g_main_thread_id) return;
  api.thread_detach(thread);
}

struct UnityVector3 {
  float x;
  float y;
  float z;
};

struct UnityQuaternion {
  float x;
  float y;
  float z;
  float w;
};

static void SetNote(const char* value) {
  auto* shared = g_shared;
  if (!shared) return;
  SecureZeroMemory(shared->note, sizeof(shared->note));
  if (value) {
    strncpy_s(shared->note, sizeof(shared->note), value, _TRUNCATE);
  }
}

static void ClearResponse() {
  auto* shared = g_shared;
  if (!shared) return;
  shared->response_len = 0;
  SecureZeroMemory(shared->response, sizeof(shared->response));
}

static void AppendResponse(const char* format, ...) {
  auto* shared = g_shared;
  if (!shared) return;
  const uint32_t used = shared->response_len;
  if (used >= sizeof(shared->response) - 1) return;
  va_list args;
  va_start(args, format);
  const int written = vsnprintf_s(shared->response + used,
                                  sizeof(shared->response) - used,
                                  _TRUNCATE, format, args);
  va_end(args);
  if (written > 0) {
    shared->response_len = used + static_cast<uint32_t>(written);
  }
}

static uint64_t NowMicros() {
  FILETIME file_time{};
  GetSystemTimeAsFileTime(&file_time);
  ULARGE_INTEGER value{};
  value.LowPart = file_time.dwLowDateTime;
  value.HighPart = file_time.dwHighDateTime;
  return value.QuadPart / 10ULL;
}

static void CopySockaddr(uint8_t* destination, const sockaddr* address, int length) {
  if (!destination) return;
  SecureZeroMemory(destination, 128);
  if (!address || length <= 0) return;
  const size_t copy_length = min(static_cast<size_t>(length), static_cast<size_t>(128));
  memcpy(destination, address, copy_length);
}

static void CopyEndpoint(uint8_t* destination, SOCKET socket, bool local,
                         const sockaddr* hint, int hint_length) {
  if (hint) {
    CopySockaddr(destination, hint, hint_length);
    return;
  }
  sockaddr_storage storage{};
  int length = sizeof(storage);
  const int result = local ? getsockname(socket, reinterpret_cast<sockaddr*>(&storage), &length)
                           : getpeername(socket, reinterpret_cast<sockaddr*>(&storage), &length);
  if (result == 0) CopySockaddr(destination, reinterpret_cast<sockaddr*>(&storage), length);
}

static void CapturePacket(uint32_t direction, uint32_t api, SOCKET socket,
                          const void* payload, size_t payload_len,
                          int64_t return_value, int error_code, uint32_t flags,
                          const sockaddr* remote_hint, int remote_hint_len) {
  if (!g_shared || g_shared->magic != XYJZ_BRIDGE_MAGIC) return;
  const bool wants_payload = (g_shared->packet_flags & XYJZ_PACKET_CAPTURE_PAYLOAD) != 0;
  const bool is_connection = (flags & XYJZ_PACKET_EVENT_CONNECTION) != 0;
  const bool is_failed = (flags & XYJZ_PACKET_EVENT_FAILED) != 0;
  if (!g_shared->packet_enabled ||
      (wants_payload == false && is_connection == false && is_failed == false) ||
      (is_connection && (g_shared->packet_flags & XYJZ_PACKET_CAPTURE_CONNECTIONS) == 0) ||
      (is_failed && (g_shared->packet_flags & XYJZ_PACKET_CAPTURE_ERRORS) == 0)) return;

  if (InterlockedCompareExchange(&g_packet_lock, 1, 0) != 0) {
    g_shared->packet_dropped += 1;
    return;
  }
  const uint64_t next = g_shared->packet_write_seq + 1;
  if (next > g_shared->packet_read_seq + XYJZ_PACKET_EVENT_CAPACITY) {
    g_shared->packet_dropped += 1;
  }
  const uint32_t index = static_cast<uint32_t>(next % XYJZ_PACKET_EVENT_CAPACITY);
  XyjzPacketEvent* event = &g_shared->packet_events[index];
  const size_t cap = min(static_cast<size_t>(g_shared->packet_max_payload),
                         static_cast<size_t>(XYJZ_PACKET_MAX_PAYLOAD));
  const size_t copied = wants_payload && payload ? min(payload_len, cap) : 0;
  SecureZeroMemory(event, sizeof(*event));
  event->timestamp_us = NowMicros();
  event->direction = direction;
  event->api = api;
  event->flags = flags | (copied < payload_len ? XYJZ_PACKET_EVENT_TRUNCATED : 0);
  event->socket = static_cast<uint64_t>(socket);
  event->thread_id = GetCurrentThreadId();
  event->payload_len = static_cast<uint32_t>(min(payload_len, static_cast<size_t>(UINT32_MAX)));
  event->captured_len = static_cast<uint32_t>(copied);
  event->return_value = return_value;
  event->error_code = error_code;
  if (copied) memcpy(event->payload, payload, copied);
  CopyEndpoint(event->local_addr, socket, true, nullptr, 0);
  CopyEndpoint(event->remote_addr, socket, false, remote_hint, remote_hint_len);
  MemoryBarrier();
  event->sequence = next;
  g_shared->packet_last_timestamp_us = event->timestamp_us;
  g_shared->packet_write_seq = next;
  InterlockedIncrement(reinterpret_cast<volatile LONG*>(&g_shared->packet_hook_count));
  InterlockedExchange(&g_packet_lock, 0);
}

template <typename T>
static T ResolveWs2(const char* name) {
  HMODULE module = GetModuleHandleW(L"ws2_32.dll");
  if (!module) module = LoadLibraryW(L"ws2_32.dll");
  return module ? Resolve<T>(module, name) : nullptr;
}

static bool ResolvePacketApis() {
  g_original_send = ResolveWs2<SendFn>("send");
  g_original_recv = ResolveWs2<RecvFn>("recv");
  g_original_wsasend = ResolveWs2<WsaSendFn>("WSASend");
  g_original_wsarecv = ResolveWs2<WsaRecvFn>("WSARecv");
  g_original_sendto = ResolveWs2<SendToFn>("sendto");
  g_original_recvfrom = ResolveWs2<RecvFromFn>("recvfrom");
  g_original_wsasendto = ResolveWs2<WsaSendToFn>("WSASendTo");
  g_original_wsarecvfrom = ResolveWs2<WsaRecvFromFn>("WSARecvFrom");
  g_original_connect = ResolveWs2<ConnectFn>("connect");
  g_original_wsaconnect = ResolveWs2<WsaConnectFn>("WSAConnect");
  g_original_accept = ResolveWs2<AcceptFn>("accept");
  g_original_wsaaccept = ResolveWs2<WsaAcceptFn>("WSAAccept");
  g_original_closesocket = ResolveWs2<CloseSocketFn>("closesocket");
  return g_original_send && g_original_recv && g_original_wsasend && g_original_wsarecv &&
      g_original_sendto && g_original_recvfrom && g_original_wsasendto &&
      g_original_wsarecvfrom && g_original_connect && g_original_wsaconnect &&
      g_original_accept && g_original_wsaaccept && g_original_closesocket;
}

extern "C" int WSAAPI XyjzHookSend(SOCKET, const char*, int, int);
extern "C" int WSAAPI XyjzHookRecv(SOCKET, char*, int, int);
extern "C" int WSAAPI XyjzHookWSASend(SOCKET, LPWSABUF, DWORD, LPDWORD, DWORD,
                                        LPWSAOVERLAPPED, LPWSAOVERLAPPED_COMPLETION_ROUTINE);
extern "C" int WSAAPI XyjzHookWSARecv(SOCKET, LPWSABUF, DWORD, LPDWORD, LPDWORD,
                                        LPWSAOVERLAPPED, LPWSAOVERLAPPED_COMPLETION_ROUTINE);
extern "C" int WSAAPI XyjzHookSendTo(SOCKET, const char*, int, int, const sockaddr*, int);
extern "C" int WSAAPI XyjzHookRecvFrom(SOCKET, char*, int, int, sockaddr*, int*);
extern "C" int WSAAPI XyjzHookWSASendTo(SOCKET, LPWSABUF, DWORD, LPDWORD, DWORD,
                                          const sockaddr*, int, LPWSAOVERLAPPED,
                                          LPWSAOVERLAPPED_COMPLETION_ROUTINE);
extern "C" int WSAAPI XyjzHookWSARecvFrom(SOCKET, LPWSABUF, DWORD, LPDWORD, LPDWORD,
                                            sockaddr*, LPINT, LPWSAOVERLAPPED,
                                            LPWSAOVERLAPPED_COMPLETION_ROUTINE);
extern "C" int WSAAPI XyjzHookConnect(SOCKET, const sockaddr*, int);
extern "C" int WSAAPI XyjzHookWSAConnect(SOCKET, const sockaddr*, int, LPWSABUF,
                                           LPWSABUF, LPQOS, LPQOS);
extern "C" SOCKET WSAAPI XyjzHookAccept(SOCKET, sockaddr*, int*);
extern "C" SOCKET WSAAPI XyjzHookWSAAccept(SOCKET, sockaddr*, LPINT,
                                            LPCONDITIONPROC, DWORD);
extern "C" int WSAAPI XyjzHookCloseSocket(SOCKET);

static bool WriteImportSlot(void** slot, void* replacement) {
  if (!slot || !replacement) return false;
  DWORD old_protection = 0;
  if (!VirtualProtect(slot, sizeof(void*), PAGE_READWRITE, &old_protection)) return false;
  *slot = replacement;
  FlushInstructionCache(GetCurrentProcess(), slot, sizeof(void*));
  DWORD ignored = 0;
  VirtualProtect(slot, sizeof(void*), old_protection, &ignored);
  return true;
}

static void PatchWs2Import(HMODULE module) {
  if (!module) return;
  auto* base = reinterpret_cast<uint8_t*>(module);
  __try {
    const auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return;
    const auto* nt = reinterpret_cast<const IMAGE_NT_HEADERS64*>(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE ||
        nt->OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR64_MAGIC) return;
    const IMAGE_DATA_DIRECTORY& directory =
        nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    if (!directory.VirtualAddress) return;
    auto* descriptor = reinterpret_cast<IMAGE_IMPORT_DESCRIPTOR*>(
        base + directory.VirtualAddress);
    for (; descriptor->Name; ++descriptor) {
      const char* library = reinterpret_cast<const char*>(base + descriptor->Name);
      if (_stricmp(library, "ws2_32.dll") != 0) continue;
      auto* names = reinterpret_cast<IMAGE_THUNK_DATA64*>(
          base + (descriptor->OriginalFirstThunk ? descriptor->OriginalFirstThunk
                                                  : descriptor->FirstThunk));
      auto* slots = reinterpret_cast<IMAGE_THUNK_DATA64*>(base + descriptor->FirstThunk);
      for (; names->u1.AddressOfData; ++names, ++slots) {
        void* replacement = nullptr;
        if (IMAGE_SNAP_BY_ORDINAL64(names->u1.Ordinal)) {
          // ws2_32 keeps the classic Berkeley socket exports at stable
          // ordinals; CPython's _socket.pyd imports these by ordinal.
          const WORD ordinal = static_cast<WORD>(IMAGE_ORDINAL64(names->u1.Ordinal));
          if (ordinal == 1) replacement = reinterpret_cast<void*>(XyjzHookAccept);
          else if (ordinal == 3) replacement = reinterpret_cast<void*>(XyjzHookCloseSocket);
          else if (ordinal == 4) replacement = reinterpret_cast<void*>(XyjzHookConnect);
          else if (ordinal == 16) replacement = reinterpret_cast<void*>(XyjzHookRecv);
          else if (ordinal == 17) replacement = reinterpret_cast<void*>(XyjzHookRecvFrom);
          else if (ordinal == 19) replacement = reinterpret_cast<void*>(XyjzHookSend);
          else if (ordinal == 20) replacement = reinterpret_cast<void*>(XyjzHookSendTo);
        } else {
          const auto* import_name = reinterpret_cast<const IMAGE_IMPORT_BY_NAME*>(
              base + names->u1.AddressOfData);
          const char* name = reinterpret_cast<const char*>(import_name->Name);
          if (strcmp(name, "send") == 0) replacement = reinterpret_cast<void*>(XyjzHookSend);
          else if (strcmp(name, "recv") == 0) replacement = reinterpret_cast<void*>(XyjzHookRecv);
          else if (strcmp(name, "WSASend") == 0) replacement = reinterpret_cast<void*>(XyjzHookWSASend);
          else if (strcmp(name, "WSARecv") == 0) replacement = reinterpret_cast<void*>(XyjzHookWSARecv);
          else if (strcmp(name, "sendto") == 0) replacement = reinterpret_cast<void*>(XyjzHookSendTo);
          else if (strcmp(name, "recvfrom") == 0) replacement = reinterpret_cast<void*>(XyjzHookRecvFrom);
          else if (strcmp(name, "WSASendTo") == 0) replacement = reinterpret_cast<void*>(XyjzHookWSASendTo);
          else if (strcmp(name, "WSARecvFrom") == 0) replacement = reinterpret_cast<void*>(XyjzHookWSARecvFrom);
          else if (strcmp(name, "connect") == 0) replacement = reinterpret_cast<void*>(XyjzHookConnect);
          else if (strcmp(name, "WSAConnect") == 0) replacement = reinterpret_cast<void*>(XyjzHookWSAConnect);
          else if (strcmp(name, "accept") == 0) replacement = reinterpret_cast<void*>(XyjzHookAccept);
          else if (strcmp(name, "WSAAccept") == 0) replacement = reinterpret_cast<void*>(XyjzHookWSAAccept);
          else if (strcmp(name, "closesocket") == 0) replacement = reinterpret_cast<void*>(XyjzHookCloseSocket);
        }
        if (replacement && slots->u1.Function != reinterpret_cast<ULONGLONG>(replacement)) {
          if (WriteImportSlot(reinterpret_cast<void**>(&slots->u1.Function), replacement) && g_shared) {
            g_shared->packet_reserved += 1;
          }
        }
      }
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    // A third-party module can expose malformed or guarded import data.  Skip it.
  }
}

static uint32_t PatchLoadedModules() {
  uint32_t patched_modules = 0;
  HANDLE snapshot = INVALID_HANDLE_VALUE;
  for (int attempt = 0; attempt < 3 && snapshot == INVALID_HANDLE_VALUE; ++attempt) {
    snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32,
                                         GetCurrentProcessId());
    if (snapshot == INVALID_HANDLE_VALUE) Sleep(10);
  }
  if (snapshot == INVALID_HANDLE_VALUE) return 0;
  MODULEENTRY32W entry{};
  entry.dwSize = sizeof(entry);
  if (Module32FirstW(snapshot, &entry)) {
    do {
      PatchWs2Import(entry.hModule);
      ++patched_modules;
    } while (Module32NextW(snapshot, &entry));
  }
  CloseHandle(snapshot);
  return patched_modules;
}

static size_t CopyWsaBuffers(const WSABUF* buffers, DWORD count, DWORD limit,
                             uint8_t* destination, size_t capacity) {
  if (!buffers || !destination || !capacity) return 0;
  size_t copied = 0;
  size_t remaining = min(static_cast<size_t>(limit), capacity);
  for (DWORD index = 0; index < count && remaining; ++index) {
    const size_t length = min(static_cast<size_t>(buffers[index].len), remaining);
    if (length && buffers[index].buf) {
      memcpy(destination + copied, buffers[index].buf, length);
      copied += length;
      remaining -= length;
    }
  }
  return copied;
}

static void CaptureSocketResult(uint32_t direction, uint32_t api, SOCKET socket,
                                const void* payload, size_t payload_len,
                                int result, uint32_t flags,
                                const sockaddr* remote_hint = nullptr,
                                int remote_hint_len = 0) {
  const int error = result == SOCKET_ERROR ? WSAGetLastError() : 0;
  if (result == SOCKET_ERROR) flags |= XYJZ_PACKET_EVENT_FAILED;
  CapturePacket(direction, api, socket, payload, payload_len, result, error, flags,
                remote_hint, remote_hint_len);
  // 地址查询可能改写线程的 Winsock 错误码，不能让观察影响游戏的错误处理。
  if (result == SOCKET_ERROR) WSASetLastError(error);
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookSend(SOCKET socket, const char* buffer,
                                                          int length, int flags) {
  const int result = g_original_send ? g_original_send(socket, buffer, length, flags) : SOCKET_ERROR;
  const size_t captured = result > 0 ? static_cast<size_t>(result) : 0;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_SEND, XYJZ_PACKET_API_SEND, socket,
                      buffer, captured, result, 0);
  return result;
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookRecv(SOCKET socket, char* buffer,
                                                          int length, int flags) {
  const int result = g_original_recv ? g_original_recv(socket, buffer, length, flags) : SOCKET_ERROR;
  const size_t captured = result > 0 ? static_cast<size_t>(result) : 0;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_RECV, XYJZ_PACKET_API_RECV, socket,
                      buffer, captured, result, 0);
  return result;
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookWSASend(
    SOCKET socket, LPWSABUF buffers, DWORD count, LPDWORD sent, DWORD flags,
    LPWSAOVERLAPPED overlapped, LPWSAOVERLAPPED_COMPLETION_ROUTINE completion) {
  const int result = g_original_wsasend
      ? g_original_wsasend(socket, buffers, count, sent, flags, overlapped, completion)
      : SOCKET_ERROR;
  uint8_t copy[XYJZ_PACKET_MAX_PAYLOAD]{};
  const DWORD bytes = sent ? *sent : 0;
  const size_t copied = overlapped ? 0 : CopyWsaBuffers(buffers, count, bytes, copy, sizeof(copy));
  const uint32_t event_flags = overlapped ? XYJZ_PACKET_EVENT_ASYNC : 0;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_SEND, XYJZ_PACKET_API_WSASEND, socket,
                      copy, copied, result, event_flags);
  return result;
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookWSARecv(
    SOCKET socket, LPWSABUF buffers, DWORD count, LPDWORD received, LPDWORD flags,
    LPWSAOVERLAPPED overlapped, LPWSAOVERLAPPED_COMPLETION_ROUTINE completion) {
  const int result = g_original_wsarecv
      ? g_original_wsarecv(socket, buffers, count, received, flags, overlapped, completion)
      : SOCKET_ERROR;
  uint8_t copy[XYJZ_PACKET_MAX_PAYLOAD]{};
  const DWORD bytes = received ? *received : 0;
  const size_t copied = overlapped ? 0 : CopyWsaBuffers(buffers, count, bytes, copy, sizeof(copy));
  const uint32_t event_flags = overlapped ? XYJZ_PACKET_EVENT_ASYNC : 0;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_RECV, XYJZ_PACKET_API_WSARECV, socket,
                      copy, copied, result, event_flags);
  return result;
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookSendTo(
    SOCKET socket, const char* buffer, int length, int flags,
    const sockaddr* to, int to_length) {
  const int result = g_original_sendto
      ? g_original_sendto(socket, buffer, length, flags, to, to_length) : SOCKET_ERROR;
  const size_t captured = result > 0 ? static_cast<size_t>(result) : 0;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_SEND, XYJZ_PACKET_API_SENDTO, socket,
                      buffer, captured, result, 0, to, to_length);
  return result;
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookRecvFrom(
    SOCKET socket, char* buffer, int length, int flags, sockaddr* from, int* from_length) {
  const int result = g_original_recvfrom
      ? g_original_recvfrom(socket, buffer, length, flags, from, from_length) : SOCKET_ERROR;
  const size_t captured = result > 0 ? static_cast<size_t>(result) : 0;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_RECV, XYJZ_PACKET_API_RECVFROM, socket,
                      buffer, captured, result, 0, from, from_length ? *from_length : 0);
  return result;
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookWSASendTo(
    SOCKET socket, LPWSABUF buffers, DWORD count, LPDWORD sent, DWORD flags,
    const sockaddr* to, int to_length, LPWSAOVERLAPPED overlapped,
    LPWSAOVERLAPPED_COMPLETION_ROUTINE completion) {
  const int result = g_original_wsasendto
      ? g_original_wsasendto(socket, buffers, count, sent, flags, to, to_length,
                             overlapped, completion) : SOCKET_ERROR;
  uint8_t copy[XYJZ_PACKET_MAX_PAYLOAD]{};
  const DWORD bytes = sent ? *sent : 0;
  const size_t copied = overlapped ? 0 : CopyWsaBuffers(buffers, count, bytes, copy, sizeof(copy));
  const uint32_t event_flags = overlapped ? XYJZ_PACKET_EVENT_ASYNC : 0;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_SEND, XYJZ_PACKET_API_WSASENDTO, socket,
                      copy, copied, result, event_flags, to, to_length);
  return result;
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookWSARecvFrom(
    SOCKET socket, LPWSABUF buffers, DWORD count, LPDWORD received, LPDWORD flags,
    sockaddr* from, LPINT from_length, LPWSAOVERLAPPED overlapped,
    LPWSAOVERLAPPED_COMPLETION_ROUTINE completion) {
  const int result = g_original_wsarecvfrom
      ? g_original_wsarecvfrom(socket, buffers, count, received, flags, from, from_length,
                               overlapped, completion) : SOCKET_ERROR;
  uint8_t copy[XYJZ_PACKET_MAX_PAYLOAD]{};
  const DWORD bytes = received ? *received : 0;
  const size_t copied = overlapped ? 0 : CopyWsaBuffers(buffers, count, bytes, copy, sizeof(copy));
  const uint32_t event_flags = overlapped ? XYJZ_PACKET_EVENT_ASYNC : 0;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_RECV, XYJZ_PACKET_API_WSARECVFROM, socket,
                      copy, copied, result, event_flags, from,
                      from_length ? *from_length : 0);
  return result;
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookConnect(
    SOCKET socket, const sockaddr* name, int name_length) {
  const int result = g_original_connect
      ? g_original_connect(socket, name, name_length) : SOCKET_ERROR;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_META, XYJZ_PACKET_API_CONNECT, socket,
                      nullptr, 0, result, XYJZ_PACKET_EVENT_CONNECTION,
                      name, name_length);
  return result;
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookWSAConnect(
    SOCKET socket, const sockaddr* name, int name_length, LPWSABUF caller_data,
    LPWSABUF callee_data, LPQOS caller_qos, LPQOS callee_qos) {
  const int result = g_original_wsaconnect
      ? g_original_wsaconnect(socket, name, name_length, caller_data, callee_data,
                              caller_qos, callee_qos) : SOCKET_ERROR;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_META, XYJZ_PACKET_API_WSACONNECT, socket,
                      nullptr, 0, result, XYJZ_PACKET_EVENT_CONNECTION,
                      name, name_length);
  return result;
}

extern "C" __declspec(noinline) SOCKET WSAAPI XyjzHookAccept(
    SOCKET socket, sockaddr* address, int* address_length) {
  const SOCKET result = g_original_accept
      ? g_original_accept(socket, address, address_length) : INVALID_SOCKET;
  const int error = result == INVALID_SOCKET ? WSAGetLastError() : 0;
  uint32_t flags = XYJZ_PACKET_EVENT_CONNECTION;
  if (result == INVALID_SOCKET) flags |= XYJZ_PACKET_EVENT_FAILED;
  CapturePacket(XYJZ_PACKET_DIRECTION_META, XYJZ_PACKET_API_ACCEPT, result,
                nullptr, 0, static_cast<int64_t>(result), error, flags,
                address, address_length ? *address_length : 0);
  if (result == INVALID_SOCKET) WSASetLastError(error);
  return result;
}

extern "C" __declspec(noinline) SOCKET WSAAPI XyjzHookWSAAccept(
    SOCKET socket, sockaddr* address, LPINT address_length,
    LPCONDITIONPROC condition, DWORD callback_data) {
  const SOCKET result = g_original_wsaaccept
      ? g_original_wsaaccept(socket, address, address_length, condition, callback_data)
      : INVALID_SOCKET;
  const int error = result == INVALID_SOCKET ? WSAGetLastError() : 0;
  uint32_t flags = XYJZ_PACKET_EVENT_CONNECTION;
  if (result == INVALID_SOCKET) flags |= XYJZ_PACKET_EVENT_FAILED;
  CapturePacket(XYJZ_PACKET_DIRECTION_META, XYJZ_PACKET_API_WSAACCEPT, result,
                nullptr, 0, static_cast<int64_t>(result), error, flags,
                address, address_length ? *address_length : 0);
  if (result == INVALID_SOCKET) WSASetLastError(error);
  return result;
}

extern "C" __declspec(noinline) int WSAAPI XyjzHookCloseSocket(SOCKET socket) {
  const int result = g_original_closesocket
      ? g_original_closesocket(socket) : SOCKET_ERROR;
  CaptureSocketResult(XYJZ_PACKET_DIRECTION_META, XYJZ_PACKET_API_CLOSESOCKET, socket,
                      nullptr, 0, result, XYJZ_PACKET_EVENT_CONNECTION);
  return result;
}

template <typename T>
static T Resolve(HMODULE module, const char* name) {
  return reinterpret_cast<T>(GetProcAddress(module, name));
}

static bool LoadIl2Cpp(Il2CppApi* api) {
  if (!api) return false;
  HMODULE game = GetModuleHandleW(L"GameAssembly.dll");
  if (!game) return false;
  api->domain_get = Resolve<DomainGet>(game, "il2cpp_domain_get");
  api->thread_attach = Resolve<ThreadAttach>(game, "il2cpp_thread_attach");
  api->thread_detach = Resolve<ThreadDetach>(game, "il2cpp_thread_detach");
  api->domain_get_assemblies = Resolve<DomainGetAssemblies>(game, "il2cpp_domain_get_assemblies");
  api->assembly_get_image = Resolve<AssemblyGetImage>(game, "il2cpp_assembly_get_image");
  api->image_get_name = Resolve<ImageGetName>(game, "il2cpp_image_get_name");
  api->image_get_class_count = Resolve<ImageGetClassCount>(game, "il2cpp_image_get_class_count");
  api->image_get_class = Resolve<ImageGetClass>(game, "il2cpp_image_get_class");
  api->class_get_name = Resolve<ClassGetName>(game, "il2cpp_class_get_name");
  api->class_get_namespace = Resolve<ClassGetNamespace>(game, "il2cpp_class_get_namespace");
  api->class_get_parent = Resolve<ClassGetParent>(game, "il2cpp_class_get_parent");
  api->class_get_fields = Resolve<ClassGetFields>(game, "il2cpp_class_get_fields");
  api->field_get_name = Resolve<FieldGetName>(game, "il2cpp_field_get_name");
  api->field_get_offset = Resolve<FieldGetOffset>(game, "il2cpp_field_get_offset");
  api->field_get_type = Resolve<FieldGetType>(game, "il2cpp_field_get_type");
  api->type_get_name = Resolve<TypeGetName>(game, "il2cpp_type_get_name");
  api->class_get_methods = Resolve<ClassGetMethods>(game, "il2cpp_class_get_methods");
  api->method_get_name = Resolve<MethodGetName>(game, "il2cpp_method_get_name");
  api->method_get_param_count = Resolve<MethodGetParamCount>(game, "il2cpp_method_get_param_count");
  api->method_get_param_name = Resolve<MethodGetParamName>(game, "il2cpp_method_get_param_name");
  api->method_get_param = Resolve<MethodGetParam>(game, "il2cpp_method_get_param");
  api->class_get_type = Resolve<ClassGetType>(game, "il2cpp_class_get_type");
  api->class_from_type = Resolve<ClassFromType>(game, "il2cpp_class_from_type");
  api->type_get_object = Resolve<TypeGetObject>(game, "il2cpp_type_get_object");
  api->runtime_invoke = Resolve<RuntimeInvoke>(game, "il2cpp_runtime_invoke");
  api->format_exception = Resolve<FormatException>(game, "il2cpp_format_exception");
  api->format_stack_trace = Resolve<FormatException>(game, "il2cpp_format_stack_trace");
  api->object_new = Resolve<ObjectNew>(game, "il2cpp_object_new");
  api->class_is_valuetype = Resolve<ClassIsValueType>(game, "il2cpp_class_is_valuetype");
  api->class_value_size = Resolve<ClassValueSize>(game, "il2cpp_class_value_size");
  api->array_new = Resolve<ArrayNew>(game, "il2cpp_array_new");
  api->array_new_specific = Resolve<ArrayNewSpecific>(game, "il2cpp_array_new_specific");
  api->gc_wbarrier_set_field = Resolve<GcWbarrierSetField>(game, "il2cpp_gc_wbarrier_set_field");
  api->string_new = Resolve<StringNew>(game, "il2cpp_string_new");
  api->field_get_flags = Resolve<FieldGetFlags>(game, "il2cpp_field_get_flags");
  api->class_get_static_field_data = Resolve<ClassGetStaticFieldData>(
      game, "il2cpp_class_get_static_field_data");
  // Optional for the bridge generally, mandatory for operations creating managed lists.
  api->gchandle_new = Resolve<GcHandleNew>(game, "il2cpp_gchandle_new");
  api->gchandle_free = Resolve<GcHandleFree>(game, "il2cpp_gchandle_free");
  return api->domain_get && api->thread_attach && api->thread_detach &&
      api->domain_get_assemblies && api->assembly_get_image &&
      api->image_get_name && api->image_get_class_count && api->image_get_class &&
      api->class_get_name && api->class_get_namespace && api->class_get_parent &&
      api->class_get_fields &&
      api->field_get_name && api->field_get_offset && api->field_get_type && api->type_get_name &&
      api->class_get_methods &&
      api->method_get_name && api->method_get_param_count && api->method_get_param_name &&
      api->method_get_param &&
      api->class_get_type && api->type_get_object &&
      api->runtime_invoke && api->object_new && api->array_new && api->array_new_specific &&
      api->gc_wbarrier_set_field;
}

static bool IsMailClass(const char* name) {
  if (!name) return false;
  return strcmp(name, "MailComponent") == 0 ||
      strcmp(name, "MailItem") == 0 ||
      strcmp(name, "MailItemInfo") == 0 ||
      strcmp(name, "UIMailMainScene") == 0 ||
      strcmp(name, "UIMailContentScene") == 0;
}

static bool ContainsInsensitive(const char* text, const char* needle) {
  if (!text || !needle || !*needle) return false;
  const size_t length = strlen(needle);
  for (const char* cursor = text; *cursor; ++cursor) {
    size_t index = 0;
    while (index < length && cursor[index] &&
           tolower(static_cast<unsigned char>(cursor[index])) ==
               tolower(static_cast<unsigned char>(needle[index]))) {
      ++index;
    }
    if (index == length) return true;
  }
  return false;
}

static bool IsMailRelatedClass(const char* name) {
  return IsMailClass(name) || ContainsInsensitive(name, "mail") ||
      ContainsInsensitive(name, "annex");
}

static bool IsTaskResearchClass(const char* name) {
  return ContainsInsensitive(name, "quest") || ContainsInsensitive(name, "task") ||
      ContainsInsensitive(name, "mission") || ContainsInsensitive(name, "npc") ||
      ContainsInsensitive(name, "monster") || ContainsInsensitive(name, "enemy") ||
      ContainsInsensitive(name, "navigation") || ContainsInsensitive(name, "path") ||
      ContainsInsensitive(name, "dialog") || ContainsInsensitive(name, "interact");
}

static bool IsTaskRuntimeRootClass(const char* name) {
  if (!name) return false;
  static const char* kRoots[] = {
      "Scene", "ClientScene", "GameScene", "Entity", "Unit", "UnitComponent",
      "AUnitComponent", "UnitConfig", "Player", "PlayerComponent", "UserInfoComponent",
      "MapComponent", "SessionComponent", "TaskComponent", "TaskInfo", "TaskState",
      "TaskData", "TaskProgress", "MoveComponent", "PathfindingComponent",
  };
  for (const char* root : kRoots) {
    if (strcmp(name, root) == 0) return true;
  }
  return false;
}

static bool IsGameResearchImage(const char* image_name) {
  return ContainsInsensitive(image_name, "Game.") ||
      ContainsInsensitive(image_name, "Hotfix") || ContainsInsensitive(image_name, "Model");
}

static bool IsTaskResearchField(const char* name) {
  return ContainsInsensitive(name, "id") || ContainsInsensitive(name, "name") ||
      ContainsInsensitive(name, "title") || ContainsInsensitive(name, "content") ||
      ContainsInsensitive(name, "desc") || ContainsInsensitive(name, "state") ||
      ContainsInsensitive(name, "status") || ContainsInsensitive(name, "type") ||
      ContainsInsensitive(name, "pos") || ContainsInsensitive(name, "coord") ||
      ContainsInsensitive(name, "target") || ContainsInsensitive(name, "map");
}

static bool IsFlightPrimaryClass(const char* name) {
  if (!name || ContainsInsensitive(name, "ui") || ContainsInsensitive(name, "event") ||
      ContainsInsensitive(name, "message") || ContainsInsensitive(name, "prefs") ||
      ContainsInsensitive(name, "setting") || ContainsInsensitive(name, "config") ||
      ContainsInsensitive(name, "binder") || ContainsInsensitive(name, "data")) {
    return false;
  }
  return ContainsInsensitive(name, "player") || ContainsInsensitive(name, "role") ||
      ContainsInsensitive(name, "avatar") || ContainsInsensitive(name, "character") ||
      ContainsInsensitive(name, "actor");
}

static bool IsFlightSecondaryClass(const char* name) {
  if (!name || ContainsInsensitive(name, "ui") || ContainsInsensitive(name, "event") ||
      ContainsInsensitive(name, "message") || ContainsInsensitive(name, "prefs") ||
      ContainsInsensitive(name, "setting") || ContainsInsensitive(name, "config") ||
      ContainsInsensitive(name, "binder") || ContainsInsensitive(name, "data")) {
    return false;
  }
  return ContainsInsensitive(name, "move") || ContainsInsensitive(name, "flight") ||
      ContainsInsensitive(name, "fly") || ContainsInsensitive(name, "camera") ||
      ContainsInsensitive(name, "controller") || ContainsInsensitive(name, "transform") ||
      ContainsInsensitive(name, "locomotion") || ContainsInsensitive(name, "kinematic") ||
      ContainsInsensitive(name, "unit");
}

static bool IsFlightPreferredClass(const char* name) {
  if (!name) return false;
  static const char* kPreferred[] = {
      "Unit", "MoveComponent", "AUnitComponent", "UCharacterControllerComponent",
      "UPlayerComponent", "CameraSmoothFollow",
  };
  for (const char* preferred : kPreferred) {
    if (strcmp(name, preferred) == 0) return true;
  }
  return false;
}

static bool IsFlightResearchField(const char* name) {
  return ContainsInsensitive(name, "position") || ContainsInsensitive(name, "pos") ||
      ContainsInsensitive(name, "coord") || ContainsInsensitive(name, "velocity") ||
      ContainsInsensitive(name, "acceleration") || ContainsInsensitive(name, "speed") ||
      ContainsInsensitive(name, "move") || ContainsInsensitive(name, "flight") ||
      ContainsInsensitive(name, "fly") || ContainsInsensitive(name, "camera") ||
      ContainsInsensitive(name, "unit") || ContainsInsensitive(name, "transform") ||
      ContainsInsensitive(name, "height") || ContainsInsensitive(name, "distance") ||
      ContainsInsensitive(name, "fov") ||
      ContainsInsensitive(name, "rotation") || ContainsInsensitive(name, "gravity") ||
      ContainsInsensitive(name, "jump") || ContainsInsensitive(name, "fall");
}

static bool IsFlightResearchMethod(const char* name) {
  return IsFlightResearchField(name) || ContainsInsensitive(name, "teleport") ||
      ContainsInsensitive(name, "warp") || ContainsInsensitive(name, "reset");
}

static void AppendResearchClass(Il2CppApi* api, const char* image_name, void* klass,
                                bool* first) {
  const char* name = api->class_get_name(klass);
  if (!IsTaskResearchClass(name) && !IsTaskRuntimeRootClass(name)) return;
  const char* name_space = api->class_get_namespace(klass);
  void* parent = api->class_get_parent(klass);
  const char* parent_name = parent ? api->class_get_name(parent) : "";
  AppendResponse("%s{\"image\":\"%s\",\"namespace\":\"%s\",\"class\":\"%s\",\"class_address\":\"0x%llX\",\"parent\":\"%s\",\"fields\":[",
                 *first ? "" : ",", image_name ? image_name : "",
                 name_space ? name_space : "", name ? name : "",
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(klass)),
                 parent_name ? parent_name : "");
  *first = false;
  bool first_field = true;
  void* field_iter = nullptr;
  while (void* field = api->class_get_fields(klass, &field_iter)) {
    const char* field_name = api->field_get_name(field);
    AppendResponse("%s{\"name\":\"%s\",\"offset\":%d}", first_field ? "" : ",",
                   field_name ? field_name : "", api->field_get_offset(field));
    first_field = false;
  }
  AppendResponse("],\"methods\":[");
  bool first_method = true;
  void* method_iter = nullptr;
  while (void* method = api->class_get_methods(klass, &method_iter)) {
    const char* method_name = api->method_get_name(method);
    const uint32_t count = api->method_get_param_count(method);
    AppendResponse("%s{\"name\":\"%s\",\"params\":[", first_method ? "" : ",",
                   method_name ? method_name : "");
    first_method = false;
    for (uint32_t i = 0; i < count; ++i) {
      const char* param = api->method_get_param_name(method, i);
      AppendResponse("%s\"%s\"", i ? "," : "", param ? param : "");
    }
    AppendResponse("]}");
  }
  AppendResponse("]}");
}

static void AppendFlightResearchClass(Il2CppApi* api, const char* image_name, void* klass,
                                      bool* first, bool force_all_fields = false) {
  const char* name = api->class_get_name(klass);
  const bool primary = IsFlightPrimaryClass(name);
  const bool preferred = IsFlightPreferredClass(name);
  if (!primary && !preferred && !IsFlightSecondaryClass(name)) return;
  const char* name_space = api->class_get_namespace(klass);
  void* parent = api->class_get_parent(klass);
  const char* parent_name = parent ? api->class_get_name(parent) : "";
  AppendResponse(
      "%s{\"image\":\"%s\",\"namespace\":\"%s\",\"class\":\"%s\",\"class_address\":\"0x%llX\",\"parent\":\"%s\",\"fields\":[",
      *first ? "" : ",", image_name ? image_name : "", name_space ? name_space : "",
      name ? name : "", static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(klass)),
      parent_name ? parent_name : "");
  *first = false;

  bool first_field = true;
  void* field_iter = nullptr;
  while (void* field = api->class_get_fields(klass, &field_iter)) {
    const char* field_name = api->field_get_name(field);
    if (!primary && !preferred && !force_all_fields && !IsFlightResearchField(field_name)) continue;
    const void* field_type = api->field_get_type(field);
    const char* type_name = field_type ? api->type_get_name(field_type) : "";
    AppendResponse(
        "%s{\"name\":\"%s\",\"offset\":%d,\"type\":\"%s\"}",
        first_field ? "" : ",", field_name ? field_name : "", api->field_get_offset(field),
        type_name ? type_name : "");
    first_field = false;
  }

  AppendResponse("],\"bases\":[");
  bool first_base = true;
  void* base = api->class_get_parent(klass);
  for (uint32_t depth = 0; base && depth < 8; ++depth, base = api->class_get_parent(base)) {
    const char* base_name = api->class_get_name(base);
    AppendResponse("%s{\"class\":\"%s\",\"fields\":[", first_base ? "" : ",",
                   base_name ? base_name : "");
    first_base = false;
    bool first_base_field = true;
    void* base_field_iter = nullptr;
    while (void* field = api->class_get_fields(base, &base_field_iter)) {
      const char* field_name = api->field_get_name(field);
      if (!primary && !preferred && !force_all_fields && !IsFlightResearchField(field_name)) continue;
      const void* field_type = api->field_get_type(field);
      const char* type_name = field_type ? api->type_get_name(field_type) : "";
      AppendResponse(
          "%s{\"name\":\"%s\",\"offset\":%d,\"type\":\"%s\"}",
          first_base_field ? "" : ",", field_name ? field_name : "",
          api->field_get_offset(field), type_name ? type_name : "");
      first_base_field = false;
    }
    AppendResponse("]}");
  }

  AppendResponse("],\"methods\":[");
  bool first_method = true;
  void* method_iter = nullptr;
  while (void* method = api->class_get_methods(klass, &method_iter)) {
    const char* method_name = api->method_get_name(method);
    if (!primary && !preferred && !force_all_fields && !IsFlightResearchMethod(method_name)) continue;
    const uint32_t count = api->method_get_param_count(method);
    AppendResponse("%s{\"name\":\"%s\",\"params\":[", first_method ? "" : ",",
                   method_name ? method_name : "");
    first_method = false;
    for (uint32_t i = 0; i < count; ++i) {
      const char* param = api->method_get_param_name(method, i);
      AppendResponse("%s\"%s\"", i ? "," : "", param ? param : "");
    }
    AppendResponse("]}");
  }
  AppendResponse("]}");
}

static bool ReflectFlightRuntime() {
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("flight reflection unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  if (!domain) {
    SetNote("flight reflection unavailable: il2cpp domain is null");
    return false;
  }
  void* thread = BridgeAttachThread(api, domain);
  if (!thread) {
    SetNote("flight reflection unavailable: il2cpp thread attach failed");
    return false;
  }
  size_t assembly_count = 0;
  const void** assemblies = api.domain_get_assemblies(domain, &assembly_count);
  if (!assemblies) {
    SetNote("flight reflection unavailable: no assemblies");
    BridgeDetachThread(api, thread);
    return false;
  }

  AppendResponse("{\"classes\":[");
  bool first = true;
  uint32_t matched = 0;
  // Emit the small, high-value object graph first.  The response is shared
  // memory with a fixed 64 KiB capacity; a broad class dump can otherwise
  // consume the response before Unit/MoveComponent are reached.
  static const char* kPreferredOrder[] = {
      "Unit", "MoveComponent", "AUnitComponent", "UPlayerComponent",
      "UCharacterControllerComponent", "CameraSmoothFollow",
  };
  for (const char* preferred_name : kPreferredOrder) {
    bool emitted = false;
    for (size_t a = 0; a < assembly_count && !emitted; ++a) {
      void* image = api.assembly_get_image(assemblies[a]);
      if (!image) continue;
      const char* image_name = api.image_get_name(image);
      if (!IsGameResearchImage(image_name)) continue;
      const size_t count = api.image_get_class_count(image);
      for (size_t c = 0; c < count; ++c) {
        void* klass = api.image_get_class(image, c);
        const char* class_name = klass ? api.class_get_name(klass) : nullptr;
        if (!klass || !class_name || strcmp(class_name, preferred_name) != 0) continue;
        AppendFlightResearchClass(&api, image_name, klass, &first, true);
        ++matched;
        emitted = true;
        break;
      }
    }
    if (g_shared->response_len > sizeof(g_shared->response) - 4096) break;
  }
  for (int pass = 0; pass < 2 && matched < 96; ++pass) {
    for (size_t a = 0; a < assembly_count && matched < 96; ++a) {
      void* image = api.assembly_get_image(assemblies[a]);
      if (!image) continue;
      const char* image_name = api.image_get_name(image);
      if (!IsGameResearchImage(image_name)) continue;
      const size_t count = api.image_get_class_count(image);
      for (size_t c = 0; c < count && matched < 96; ++c) {
        void* klass = api.image_get_class(image, c);
        const char* class_name = klass ? api.class_get_name(klass) : nullptr;
        if (!klass || IsFlightPreferredClass(class_name) ||
            (pass == 0 ? !IsFlightPrimaryClass(class_name)
                       : (!IsFlightSecondaryClass(class_name) ||
                          IsFlightPrimaryClass(class_name)))) {
          continue;
        }
        AppendFlightResearchClass(&api, image_name, klass, &first);
        ++matched;
        if (g_shared->response_len > sizeof(g_shared->response) - 4096) break;
      }
      if (g_shared->response_len > sizeof(g_shared->response) - 4096) break;
    }
  }
  AppendResponse("],\"matched\":%u}", matched);
  BridgeDetachThread(api, thread);
  SetNote("flight reflection complete");
  return true;
}

static bool IsMoveChainClass(const char* name) {
  if (!name) return false;
  static const char* kNames[] = {
      "UTransformComponent", "UMoveComponent", "UMoveDataComponent",
      "UMoveMessageSendComponent", "UNavAgentComponent",
      "UHeroPcContinueMoveComponent", "UCharacterControllerComponent",
      "H_C2M_MovePath", "H_C2M_MoveStop",
  };
  for (const char* candidate : kNames) {
    if (strcmp(name, candidate) == 0) return true;
  }
  return false;
}

static void AppendMoveChainClass(Il2CppApi* api, const char* image_name, void* klass,
                                 bool* first) {
  const char* name = api->class_get_name(klass);
  const char* name_space = api->class_get_namespace(klass);
  void* parent = api->class_get_parent(klass);
  const char* parent_name = parent ? api->class_get_name(parent) : "";
  // Deliberately omit inherited fields here.  The full Entity/AUnitComponent
  // graph alone is large enough to truncate the methods we need to inspect.
  AppendResponse("%s{\"image\":\"%s\",\"namespace\":\"%s\",\"class\":\"%s\",\"class_address\":\"0x%llX\",\"parent\":\"%s\",\"fields\":[",
                 *first ? "" : ",", image_name ? image_name : "",
                 name_space ? name_space : "", name ? name : "",
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(klass)),
                 parent_name ? parent_name : "");
  *first = false;
  bool first_field = true;
  void* field_iter = nullptr;
  while (void* field = api->class_get_fields(klass, &field_iter)) {
    const char* field_name = api->field_get_name(field);
    const void* field_type = api->field_get_type(field);
    const char* type_name = field_type ? api->type_get_name(field_type) : "";
    AppendResponse("%s{\"name\":\"%s\",\"offset\":%d,\"type\":\"%s\"}",
                   first_field ? "" : ",", field_name ? field_name : "",
                   api->field_get_offset(field), type_name ? type_name : "");
    first_field = false;
  }
  AppendResponse("],\"methods\":[");
  bool first_method = true;
  void* method_iter = nullptr;
  while (void* method = api->class_get_methods(klass, &method_iter)) {
    const char* method_name = api->method_get_name(method);
    const uint32_t count = api->method_get_param_count(method);
    AppendResponse("%s{\"name\":\"%s\",\"params\":[", first_method ? "" : ",",
                   method_name ? method_name : "");
    first_method = false;
    for (uint32_t index = 0; index < count; ++index) {
      const char* parameter = api->method_get_param_name(method, index);
      AppendResponse("%s\"%s\"", index ? "," : "", parameter ? parameter : "");
    }
    AppendResponse("]}");
  }
  AppendResponse("]}");
}

static bool ReflectMoveChainRuntime() {
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("move-chain reflection unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("move-chain reflection unavailable: il2cpp thread attach failed");
    return false;
  }
  size_t assembly_count = 0;
  const void** assemblies = api.domain_get_assemblies(domain, &assembly_count);
  if (!assemblies) {
    BridgeDetachThread(api, thread);
    SetNote("move-chain reflection unavailable: no assemblies");
    return false;
  }
  AppendResponse("{\"classes\":[");
  bool first = true;
  uint32_t matched = 0;
  for (size_t a = 0; a < assembly_count; ++a) {
    void* image = api.assembly_get_image(assemblies[a]);
    if (!image || !IsGameResearchImage(api.image_get_name(image))) continue;
    const size_t count = api.image_get_class_count(image);
    for (size_t c = 0; c < count; ++c) {
      void* klass = api.image_get_class(image, c);
      const char* name = klass ? api.class_get_name(klass) : nullptr;
      if (!IsMoveChainClass(name)) continue;
      AppendMoveChainClass(&api, api.image_get_name(image), klass, &first);
      ++matched;
    }
  }
  AppendResponse("],\"matched\":%u}", matched);
  BridgeDetachThread(api, thread);
  SetNote("move-chain reflection complete");
  return matched > 0;
}

static bool IsDispatchMethodName(const char* name) {
  return name && (ContainsInsensitive(name, "send") || ContainsInsensitive(name, "call") ||
                  ContainsInsensitive(name, "dispatch") || ContainsInsensitive(name, "request"));
}

static bool ReflectMoveDispatchRuntime() {
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("move-dispatch reflection unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("move-dispatch reflection unavailable: il2cpp thread attach failed");
    return false;
  }
  size_t assembly_count = 0;
  const void** assemblies = api.domain_get_assemblies(domain, &assembly_count);
  if (!assemblies) {
    BridgeDetachThread(api, thread);
    SetNote("move-dispatch reflection unavailable: no assemblies");
    return false;
  }
  AppendResponse("{\"methods\":[");
  bool first = true;
  uint32_t matched = 0;
  for (size_t a = 0; a < assembly_count; ++a) {
    void* image = api.assembly_get_image(assemblies[a]);
    const char* image_name = image ? api.image_get_name(image) : nullptr;
    if (!image_name || strcmp(image_name, "Game.Hotfix.dll") != 0) continue;
    const size_t class_count = api.image_get_class_count(image);
    for (size_t c = 0; c < class_count; ++c) {
      void* klass = api.image_get_class(image, c);
      if (!klass) continue;
      const char* class_name = api.class_get_name(klass);
      const char* class_namespace = api.class_get_namespace(klass);
      void* method_iter = nullptr;
      while (void* method = api.class_get_methods(klass, &method_iter)) {
        const char* method_name = api.method_get_name(method);
        const uint32_t parameter_count = api.method_get_param_count(method);
        bool carries_move_message = false;
        for (uint32_t index = 0; index < parameter_count; ++index) {
          const void* type = api.method_get_param(method, index);
          const char* type_name = type ? api.type_get_name(type) : "";
          if (type_name && (strstr(type_name, "H_C2M_MovePath") ||
                            strstr(type_name, "H_C2M_MoveStop"))) {
            carries_move_message = true;
            break;
          }
        }
        if (!carries_move_message && !IsDispatchMethodName(method_name)) continue;
        if (!carries_move_message && !(ContainsInsensitive(class_name, "session") ||
                                      ContainsInsensitive(class_name, "message") ||
                                      ContainsInsensitive(class_name, "network") ||
                                      ContainsInsensitive(class_name, "client"))) continue;
        AppendResponse("%s{\"namespace\":\"%s\",\"class\":\"%s\",\"method\":\"%s\",\"params\":[",
                       first ? "" : ",", class_namespace ? class_namespace : "",
                       class_name ? class_name : "", method_name ? method_name : "");
        first = false;
        for (uint32_t index = 0; index < parameter_count; ++index) {
          const void* type = api.method_get_param(method, index);
          const char* type_name = type ? api.type_get_name(type) : "";
          const char* parameter_name = api.method_get_param_name(method, index);
          AppendResponse("%s{\"name\":\"%s\",\"type\":\"%s\"}", index ? "," : "",
                         parameter_name ? parameter_name : "", type_name ? type_name : "");
        }
        AppendResponse("]}");
        ++matched;
        if (g_shared->response_len > sizeof(g_shared->response) - 4096) break;
      }
      if (g_shared->response_len > sizeof(g_shared->response) - 4096) break;
    }
    if (g_shared->response_len > sizeof(g_shared->response) - 4096) break;
  }
  AppendResponse("],\"matched\":%u}", matched);
  BridgeDetachThread(api, thread);
  SetNote("move-dispatch reflection complete");
  return true;
}

static bool IsMoveControlSystemClass(const char* name) {
  if (!name) return false;
  static const char* kNames[] = {
      "UNavAgentComponentSystem", "UMoveComponentSystem", "UMoveDataComponentSystem",
      "UTransformComponentSystem", "UCharacterControllerComponentSystem",
      "UHeroPcContinueMoveComponentSystem", "HeroMoveControlManager",
      "UnitMoveControl", "DPAStarPath", "DPAStarPathSystem",
      "SceneClickNpcEvent", "MapClickUnitEvent", "OnMouseInputEvent",
  };
  for (const char* candidate : kNames) {
    if (strcmp(name, candidate) == 0) return true;
  }
  return false;
}

static bool ReflectMoveControlRuntime() {
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("move-control reflection unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("move-control reflection unavailable: il2cpp thread attach failed");
    return false;
  }
  size_t assembly_count = 0;
  const void** assemblies = api.domain_get_assemblies(domain, &assembly_count);
  if (!assemblies) {
    BridgeDetachThread(api, thread);
    SetNote("move-control reflection unavailable: no assemblies");
    return false;
  }
  AppendResponse("{\"classes\":[");
  bool first = true;
  uint32_t matched = 0;
  for (size_t a = 0; a < assembly_count; ++a) {
    void* image = api.assembly_get_image(assemblies[a]);
    const char* image_name = image ? api.image_get_name(image) : nullptr;
    if (!image_name || !IsGameResearchImage(image_name)) continue;
    const size_t class_count = api.image_get_class_count(image);
    for (size_t c = 0; c < class_count; ++c) {
      void* klass = api.image_get_class(image, c);
      const char* class_name = klass ? api.class_get_name(klass) : nullptr;
      if (!IsMoveControlSystemClass(class_name)) continue;
      const char* name_space = api.class_get_namespace(klass);
      void* parent = api.class_get_parent(klass);
      const char* parent_name = parent ? api.class_get_name(parent) : "";
      AppendResponse("%s{\"image\":\"%s\",\"namespace\":\"%s\",\"class\":\"%s\",\"class_address\":\"0x%llX\",\"parent\":\"%s\",\"fields\":[",
                     first ? "" : ",", image_name, name_space ? name_space : "", class_name,
                     static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(klass)),
                     parent_name ? parent_name : "");
      first = false;
      bool first_field = true;
      void* field_iter = nullptr;
      while (void* field = api.class_get_fields(klass, &field_iter)) {
        const char* field_name = api.field_get_name(field);
        const void* field_type = api.field_get_type(field);
        const char* type_name = field_type ? api.type_get_name(field_type) : "";
        AppendResponse("%s{\"name\":\"%s\",\"offset\":%d,\"type\":\"%s\"}",
                       first_field ? "" : ",", field_name ? field_name : "",
                       api.field_get_offset(field), type_name ? type_name : "");
        first_field = false;
      }
      AppendResponse("],\"methods\":[");
      bool first_method = true;
      void* method_iter = nullptr;
      while (void* method = api.class_get_methods(klass, &method_iter)) {
        const char* method_name = api.method_get_name(method);
        const uint32_t parameter_count = api.method_get_param_count(method);
        AppendResponse("%s{\"name\":\"%s\",\"params\":[", first_method ? "" : ",",
                       method_name ? method_name : "");
        first_method = false;
        for (uint32_t index = 0; index < parameter_count; ++index) {
          const char* parameter_name = api.method_get_param_name(method, index);
          const void* type = api.method_get_param(method, index);
          const char* type_name = type ? api.type_get_name(type) : "";
          AppendResponse("%s{\"name\":\"%s\",\"type\":\"%s\"}", index ? "," : "",
                         parameter_name ? parameter_name : "", type_name ? type_name : "");
        }
        AppendResponse("]}");
      }
      AppendResponse("]}");
      ++matched;
    }
  }
  AppendResponse("],\"matched\":%u}", matched);
  BridgeDetachThread(api, thread);
  SetNote("move-control reflection complete");
  return true;
}

static bool ReflectTaskRuntime() {
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("task reflection unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  if (!domain) {
    SetNote("task reflection unavailable: il2cpp domain is null");
    return false;
  }
  void* thread = BridgeAttachThread(api, domain);
  if (!thread) {
    SetNote("task reflection unavailable: il2cpp thread attach failed");
    return false;
  }
  size_t assembly_count = 0;
  const void** assemblies = api.domain_get_assemblies(domain, &assembly_count);
  if (!assemblies) {
    SetNote("task reflection unavailable: no assemblies");
    BridgeDetachThread(api, thread);
    return false;
  }
  AppendResponse("{\"classes\":[");
  bool first = true;
  uint32_t matched = 0;
  for (size_t a = 0; a < assembly_count; ++a) {
    void* image = api.assembly_get_image(assemblies[a]);
    if (!image) continue;
    const char* image_name = api.image_get_name(image);
    if (!IsGameResearchImage(image_name)) continue;
    for (size_t c = 0, count = api.image_get_class_count(image); c < count; ++c) {
      void* klass = api.image_get_class(image, c);
      if (!klass || !IsTaskRuntimeRootClass(api.class_get_name(klass))) continue;
      AppendResearchClass(&api, image_name, klass, &first);
      ++matched;
    }
  }
  for (size_t a = 0; a < assembly_count; ++a) {
    void* image = api.assembly_get_image(assemblies[a]);
    if (!image) continue;
    const char* image_name = api.image_get_name(image);
    if (!IsGameResearchImage(image_name)) continue;
    for (size_t c = 0, count = api.image_get_class_count(image); c < count; ++c) {
      void* klass = api.image_get_class(image, c);
      if (!klass || IsTaskRuntimeRootClass(api.class_get_name(klass)) ||
          !IsTaskResearchClass(api.class_get_name(klass))) continue;
      AppendResearchClass(&api, image_name, klass, &first);
      ++matched;
      if (matched >= 180 || g_shared->response_len > sizeof(g_shared->response) - 4096) break;
    }
    if (matched >= 180 || g_shared->response_len > sizeof(g_shared->response) - 4096) break;
  }
  AppendResponse("],\"matched\":%u}", matched);
  BridgeDetachThread(api, thread);
  SetNote("task reflection complete");
  return true;
}

static void AppendMailClass(Il2CppApi* api, const char* image_name, void* klass, bool* first) {
  const char* name = api->class_get_name(klass);
  if (!IsMailClass(name)) return;
  const char* name_space = api->class_get_namespace(klass);
  AppendResponse("%s{\"image\":\"%s\",\"namespace\":\"%s\",\"class\":\"%s\",\"class_address\":\"0x%llX\",\"fields\":[",
                 *first ? "" : ",", image_name ? image_name : "", name_space ? name_space : "", name,
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(klass)));
  *first = false;
  bool first_field = true;
  void* field_iter = nullptr;
  while (void* field = api->class_get_fields(klass, &field_iter)) {
    const char* field_name = api->field_get_name(field);
    const void* field_type = api->field_get_type(field);
    const char* type_name = field_type ? api->type_get_name(field_type) : "";
    AppendResponse("%s{\"name\":\"%s\",\"offset\":%d,\"type\":\"%s\"}", first_field ? "" : ",",
                   field_name ? field_name : "", api->field_get_offset(field), type_name ? type_name : "");
    first_field = false;
  }
  AppendResponse("],\"bases\":[");
  bool first_base = true;
  void* base = api->class_get_parent(klass);
  for (uint32_t depth = 0; base && depth < 8; ++depth, base = api->class_get_parent(base)) {
    const char* base_name = api->class_get_name(base);
    const char* base_namespace = api->class_get_namespace(base);
    AppendResponse("%s{\"namespace\":\"%s\",\"class\":\"%s\",\"fields\":[",
                   first_base ? "" : ",", base_namespace ? base_namespace : "",
                   base_name ? base_name : "");
    first_base = false;
    bool first_base_field = true;
    void* base_field_iter = nullptr;
    while (void* field = api->class_get_fields(base, &base_field_iter)) {
      const char* field_name = api->field_get_name(field);
      const void* field_type = api->field_get_type(field);
      const char* type_name = field_type ? api->type_get_name(field_type) : "";
      AppendResponse("%s{\"name\":\"%s\",\"offset\":%d,\"type\":\"%s\"}",
                     first_base_field ? "" : ",", field_name ? field_name : "",
                     api->field_get_offset(field), type_name ? type_name : "");
      first_base_field = false;
    }
    AppendResponse("]}");
  }
  AppendResponse("],\"methods\":[");
  bool first_method = true;
  void* method_iter = nullptr;
  while (void* method = api->class_get_methods(klass, &method_iter)) {
    const char* method_name = api->method_get_name(method);
    const uint32_t count = api->method_get_param_count(method);
    AppendResponse("%s{\"name\":\"%s\",\"params\":[", first_method ? "" : ",", method_name ? method_name : "");
    first_method = false;
    for (uint32_t i = 0; i < count; ++i) {
      const char* param = api->method_get_param_name(method, i);
      AppendResponse("%s\"%s\"", i ? "," : "", param ? param : "");
    }
    AppendResponse("]}");
  }
  AppendResponse("]}");
}

static void AppendMailRelatedClass(Il2CppApi* api, const char* image_name, void* klass,
                                   bool* first) {
  const char* name = api->class_get_name(klass);
  if (!name || IsMailClass(name) || !IsMailRelatedClass(name)) return;
  const char* name_space = api->class_get_namespace(klass);
  AppendResponse("%s{\"image\":\"%s\",\"namespace\":\"%s\",\"class\":\"%s\",\"methods\":[",
                 *first ? "" : ",", image_name ? image_name : "",
                 name_space ? name_space : "", name);
  *first = false;
  bool first_method = true;
  void* method_iter = nullptr;
  while (void* method = api->class_get_methods(klass, &method_iter)) {
    const char* method_name = api->method_get_name(method);
    if (!method_name) continue;
    AppendResponse("%s{\"name\":\"%s\",\"params\":[", first_method ? "" : ",", method_name);
    const uint32_t count = api->method_get_param_count(method);
    for (uint32_t i = 0; i < count; ++i) {
      const char* param = api->method_get_param_name(method, i);
      AppendResponse("%s\"%s\"", i ? "," : "", param ? param : "");
    }
    AppendResponse("]}");
    first_method = false;
  }
  AppendResponse("]}");
}

static bool ReflectMailRuntime() {
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("mail reflection unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  if (!domain) {
    SetNote("mail reflection unavailable: il2cpp domain is null");
    return false;
  }
  // This is a bridge-owned worker thread, not a Unity/IL2CPP thread.  Attach
  // before touching domain metadata so the runtime can establish thread-local
  // state.  This command only reads metadata and never enumerates the GC heap.
  void* thread = BridgeAttachThread(api, domain);
  if (!thread) {
    SetNote("mail reflection unavailable: il2cpp thread attach failed");
    return false;
  }
  size_t assembly_count = 0;
  const void** assemblies = api.domain_get_assemblies(domain, &assembly_count);
  if (!assemblies) {
    SetNote("mail reflection unavailable: no assemblies");
    BridgeDetachThread(api, thread);
    return false;
  }
  AppendResponse("{\"assemblies\":[");
  bool first = true;
  uint32_t matched = 0;
  for (size_t a = 0; a < assembly_count; ++a) {
    void* image = api.assembly_get_image(assemblies[a]);
    if (!image) continue;
    const char* image_name = api.image_get_name(image);
    const size_t class_count = api.image_get_class_count(image);
    for (size_t c = 0; c < class_count; ++c) {
      void* klass = api.image_get_class(image, c);
      if (!klass || !IsMailClass(api.class_get_name(klass))) continue;
      AppendMailClass(&api, image_name, klass, &first);
      ++matched;
      if (g_shared->response_len > sizeof(g_shared->response) - 2048) break;
    }
    if (g_shared->response_len > sizeof(g_shared->response) - 2048) break;
  }
  AppendResponse("],\"related\":[");
  bool first_related = true;
  uint32_t related = 0;
  for (size_t a = 0; a < assembly_count && related < 48; ++a) {
    void* image = api.assembly_get_image(assemblies[a]);
    if (!image) continue;
    const char* image_name = api.image_get_name(image);
    if (!IsGameResearchImage(image_name)) continue;
    for (size_t c = 0, count = api.image_get_class_count(image); c < count && related < 48; ++c) {
      void* klass = api.image_get_class(image, c);
      if (!klass || IsMailClass(api.class_get_name(klass)) ||
          !IsMailRelatedClass(api.class_get_name(klass))) continue;
      AppendMailRelatedClass(&api, image_name, klass, &first_related);
      ++related;
      if (g_shared->response_len > sizeof(g_shared->response) - 4096) break;
    }
    if (g_shared->response_len > sizeof(g_shared->response) - 4096) break;
  }
  AppendResponse("],\"matched\":%u,\"related_matched\":%u}", matched, related);
  BridgeDetachThread(api, thread);
  SetNote("mail reflection complete");
  return true;
}

struct MailClaimBurstContext {
  Il2CppApi api;
  void* method;
  uint64_t scene;
  int64_t mail_id;
  HANDLE start_event;
  volatile LONG failures;
};

static DWORD WINAPI InvokeMailClaimWorker(void* parameter) {
  auto* context = static_cast<MailClaimBurstContext*>(parameter);
  if (!context || WaitForSingleObject(context->start_event, INFINITE) != WAIT_OBJECT_0) {
    if (context) InterlockedIncrement(&context->failures);
    return 1;
  }
  void* attached = nullptr;
  bool succeeded = false;
  __try {
    void* domain = context->api.domain_get();
    attached = BridgeAttachThread(context->api, domain);
    if (attached) {
      const int64_t mail_id = context->mail_id;
      void* arguments[] = {
          reinterpret_cast<void*>(static_cast<uintptr_t>(context->scene)),
          const_cast<int64_t*>(&mail_id),
          nullptr,
      };
      void* exception = nullptr;
      context->api.runtime_invoke(context->method, nullptr, arguments, &exception);
      succeeded = exception == nullptr;
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    succeeded = false;
  }
  BridgeDetachThread(context->api, attached);
  if (!succeeded) InterlockedIncrement(&context->failures);
  return succeeded ? 0 : 1;
}

static bool InvokeMailClaim() {
  ClearResponse();
  if (!g_shared || g_shared->argument0 < 0x10000 || g_shared->argument1 <= 0 ||
      g_shared->argument2 < 1 || g_shared->argument2 > 64) {
    SetNote("mail claim rejected: invalid scene, mail id, or burst count");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("mail claim unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("mail claim unavailable: il2cpp thread attach failed");
    return false;
  }
  void* target_method = nullptr;
  size_t assembly_count = 0;
  const void** assemblies = api.domain_get_assemblies(domain, &assembly_count);
  for (size_t a = 0; assemblies && a < assembly_count && !target_method; ++a) {
    void* image = api.assembly_get_image(assemblies[a]);
    const char* image_name = image ? api.image_get_name(image) : nullptr;
    if (!image_name || strcmp(image_name, "Game.Hotfix.dll") != 0) continue;
    for (size_t c = 0, count = api.image_get_class_count(image); c < count; ++c) {
      void* klass = api.image_get_class(image, c);
      if (!klass || strcmp(api.class_get_name(klass), "MailMessage") != 0 ||
          strcmp(api.class_get_namespace(klass), "Sining") != 0) continue;
      void* method_iter = nullptr;
      while (void* method = api.class_get_methods(klass, &method_iter)) {
        const char* name = api.method_get_name(method);
        if (name && strcmp(name, "GetMailItem") == 0 &&
            api.method_get_param_count(method) == 3) {
          target_method = method;
          break;
        }
      }
      break;
    }
  }
  if (!target_method) {
    BridgeDetachThread(api, thread);
    SetNote("mail claim unavailable: MailMessage.GetMailItem not found");
    return false;
  }
  const uint64_t scene = g_shared->argument0;
  const int64_t mail_id = g_shared->argument1;
  const uint32_t count = g_shared->argument2;
  if (count == 1) {
    void* arguments[] = {reinterpret_cast<void*>(static_cast<uintptr_t>(scene)),
                         const_cast<int64_t*>(&mail_id), nullptr};
    void* exception = nullptr;
    api.runtime_invoke(target_method, nullptr, arguments, &exception);
    if (exception) {
      BridgeDetachThread(api, thread);
      SetNote("mail claim raised managed exception");
      return false;
    }
    AppendResponse("{\"mail_id\":\"%lld\",\"requested\":1,\"dispatched\":1}",
                   static_cast<long long>(mail_id));
    BridgeDetachThread(api, thread);
    SetNote("MailMessage.GetMailItem dispatched");
    return true;
  }

  HANDLE start_event = CreateEventW(nullptr, TRUE, FALSE, nullptr);
  if (!start_event) {
    BridgeDetachThread(api, thread);
    SetNote("mail claim unavailable: cannot create burst event");
    return false;
  }
  MailClaimBurstContext context{api, target_method, scene, mail_id, start_event, 0};
  HANDLE workers[64] = {};
  uint32_t created = 0;
  for (uint32_t index = 0; index < count; ++index) {
    HANDLE worker = CreateThread(nullptr, 0, InvokeMailClaimWorker, &context, 0, nullptr);
    if (!worker) {
      InterlockedIncrement(&context.failures);
      continue;
    }
    workers[created++] = worker;
  }
  SetEvent(start_event);
  if (created) WaitForMultipleObjects(created, workers, TRUE, INFINITE);
  for (uint32_t index = 0; index < created; ++index) CloseHandle(workers[index]);
  CloseHandle(start_event);
  const LONG failures = InterlockedCompareExchange(&context.failures, 0, 0);
  if (failures) {
    BridgeDetachThread(api, thread);
    SetNote("mail claim burst had failed workers");
    return false;
  }
  AppendResponse("{\"mail_id\":\"%lld\",\"requested\":%u,\"dispatched\":%u}",
                 static_cast<long long>(mail_id), count, created);
  BridgeDetachThread(api, thread);
  SetNote("MailMessage.GetMailItem concurrent burst dispatched");
  return true;
}

static void CopySharedNote(char* out, size_t out_size) {
  auto* shared = g_shared;
  if (!out || out_size == 0) return;
  out[0] = '\0';
  if (!shared) return;
  size_t length = 0;
  while (length + 1 < out_size && shared->note[length]) ++length;
  memcpy(out, shared->note, length);
  out[length] = '\0';
}

static void* FindClassByName(Il2CppApi* api, const char* preferred_image,
                             const char* name_space, const char* class_name) {
  if (!api || !class_name) return nullptr;
  void* domain = api->domain_get();
  if (!domain) return nullptr;
  size_t count = 0;
  const void** assemblies = api->domain_get_assemblies(domain, &count);
  if (!assemblies) return nullptr;
  for (int pass = 0; pass < 2; ++pass) {
    for (size_t a = 0; a < count; ++a) {
      void* image = api->assembly_get_image(assemblies[a]);
      if (!image) continue;
      const char* image_name = api->image_get_name(image);
      const bool preferred = preferred_image && image_name &&
          strcmp(image_name, preferred_image) == 0;
      if (pass == 0 && !preferred) continue;
      if (pass == 1 && preferred) continue;
      for (size_t c = 0, total = api->image_get_class_count(image); c < total; ++c) {
        void* klass = api->image_get_class(image, c);
        if (!klass) continue;
        const char* name = api->class_get_name(klass);
        if (!name || strcmp(name, class_name) != 0) continue;
        const char* ns = api->class_get_namespace(klass);
        if (name_space && *name_space) {
          if (!ns || strcmp(ns, name_space) != 0) continue;
        }
        return klass;
      }
    }
  }
  return nullptr;
}

static bool ReflectClassRuntime() {
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("class reflection unavailable: required il2cpp exports missing");
    return false;
  }
  char spec[192] = {};
  CopySharedNote(spec, sizeof(spec));
  if (!spec[0]) {
    SetNote("class reflection rejected: empty class name");
    return false;
  }
  char class_name[192] = {};
  const char* name_space = "";
  char* dot = strrchr(spec, '.');
  if (dot) {
    *dot = '\0';
    name_space = spec;
    strncpy_s(class_name, sizeof(class_name), dot + 1, _TRUNCATE);
  } else {
    strncpy_s(class_name, sizeof(class_name), spec, _TRUNCATE);
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("class reflection unavailable: il2cpp thread attach failed");
    return false;
  }
  void* klass = FindClassByName(&api, "Game.Hotfix.dll", name_space, class_name);
  if (!klass) {
    BridgeDetachThread(api, thread);
    SetNote("class reflection: class not found");
    return false;
  }
  void* parent = api.class_get_parent(klass);
  const char* parent_name = parent ? api.class_get_name(parent) : "";
  const char* klass_namespace = api.class_get_namespace(klass);
  AppendResponse(
      "{\"class\":\"%s\",\"namespace\":\"%s\",\"class_address\":\"0x%llx\","
      "\"parent\":\"%s\",\"fields\":[",
      class_name, klass_namespace ? klass_namespace : "",
      static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(klass)),
      parent_name ? parent_name : "");
  bool first = true;
  void* chain[16] = {};
  size_t depth = 0;
  for (void* cursor = klass; cursor && depth < 16; cursor = api.class_get_parent(cursor)) {
    chain[depth++] = cursor;
  }
  for (size_t index = depth; index > 0; --index) {
    void* field_iter = nullptr;
    while (void* field = api.class_get_fields(chain[index - 1], &field_iter)) {
      const char* field_name = api.field_get_name(field);
      if (!field_name) continue;
      const void* field_type = api.field_get_type ? api.field_get_type(field) : nullptr;
      const char* type_name =
          field_type && api.type_get_name ? api.type_get_name(field_type) : "";
      const bool is_static = api.field_get_flags &&
          (api.field_get_flags(field) & 0x10) != 0;
      const int32_t field_offset = api.field_get_offset(field);
      char static_address[32] = {};
      if (is_static && field_offset >= 0 && api.class_get_static_field_data) {
        void* data = api.class_get_static_field_data(chain[index - 1]);
        if (data) {
          sprintf_s(static_address, sizeof(static_address), "0x%llX",
                    static_cast<unsigned long long>(
                        reinterpret_cast<uintptr_t>(data) + field_offset));
        }
      }
      AppendResponse(
          "%s{\"name\":\"%s\",\"offset\":%d,\"type\":\"%s\",\"static\":%s,"
          "\"static_address\":\"%s\"}",
          first ? "" : ",", field_name, field_offset,
          type_name ? type_name : "", is_static ? "true" : "false",
          static_address);
      first = false;
    }
  }
  AppendResponse("],\"methods\":[");
  bool first_method = true;
  bool method_truncated = false;
  void* method_iter = nullptr;
  while (void* method = api.class_get_methods(klass, &method_iter)) {
    if (g_shared->response_len > sizeof(g_shared->response) - 2048) {
      method_truncated = true;
      break;
    }
    const char* method_name = api.method_get_name(method);
    if (!method_name) continue;
    const uint32_t param_count = api.method_get_param_count(method);
    AppendResponse("%s{\"name\":\"%s\",\"params\":[", first_method ? "" : ",", method_name);
    first_method = false;
    for (uint32_t index = 0; index < param_count; ++index) {
      const void* type = api.method_get_param(method, index);
      const char* type_name = type ? api.type_get_name(type) : "";
      AppendResponse("%s\"%s\"", index ? "," : "", type_name ? type_name : "");
    }
    AppendResponse("],\"param_names\":[");
    for (uint32_t index = 0; index < param_count; ++index) {
      const char* param_name = api.method_get_param_name(method, index);
      AppendResponse("%s\"%s\"", index ? "," : "", param_name ? param_name : "");
    }
    AppendResponse("]}");
  }
  AppendResponse("],\"methods_truncated\":%s}", method_truncated ? "true" : "false");
  BridgeDetachThread(api, thread);
  SetNote("class reflection complete");
  return true;
}

static bool EnumClassesRuntime() {
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("class enumeration unavailable: required il2cpp exports missing");
    return false;
  }
  char keyword[192] = {};
  CopySharedNote(keyword, sizeof(keyword));
  if (!keyword[0]) {
    SetNote("class enumeration rejected: empty keyword");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("class enumeration unavailable: il2cpp thread attach failed");
    return false;
  }
  size_t assembly_count = 0;
  const void** assemblies = api.domain_get_assemblies(domain, &assembly_count);
  AppendResponse("{\"keyword\":\"%s\",\"classes\":[", keyword);
  bool first = true;
  bool full = false;
  uint32_t written = 0;
  for (size_t a = 0; assemblies && a < assembly_count && !full; ++a) {
    void* image = api.assembly_get_image(assemblies[a]);
    if (!image) continue;
    const char* image_name = api.image_get_name(image);
    const size_t class_count = api.image_get_class_count(image);
    for (size_t c = 0; c < class_count && !full; ++c) {
      void* klass = api.image_get_class(image, c);
      if (!klass) continue;
      const char* name = api.class_get_name(klass);
      const char* name_space = api.class_get_namespace(klass);
      if (!name) continue;
      if (!ContainsInsensitive(name, keyword) &&
          !ContainsInsensitive(name_space, keyword)) {
        continue;
      }
      AppendResponse(
          "%s{\"image\":\"%s\",\"namespace\":\"%s\",\"class\":\"%s\","
          "\"class_address\":\"0x%llX\"}",
          first ? "" : ",", image_name ? image_name : "",
          name_space ? name_space : "", name,
          static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(klass)));
      first = false;
      if (++written >= 800) full = true;
    }
  }
  AppendResponse("],\"count\":%u}", written);
  BridgeDetachThread(api, thread);
  SetNote("class enumeration complete");
  return true;
}

static unsigned long long UtcFileTime() {
  FILETIME ft{};
  GetSystemTimeAsFileTime(&ft);
  return (static_cast<unsigned long long>(ft.dwHighDateTime) << 32) | ft.dwLowDateTime;
}

static bool InvokeUnitSetPosition() {  ClearResponse();
  if (!g_shared || g_shared->argument0 < 0x10000 ||
      g_shared->argument0 >= 0x0000800000000000ULL) {
    SetNote("Unit.SetPosition rejected: invalid HeroUnit address");
    return false;
  }

  UnityVector3 position{};
  const uint64_t xy_bits = static_cast<uint64_t>(g_shared->argument1);
  const uint32_t x_bits = static_cast<uint32_t>(xy_bits & 0xFFFFFFFFULL);
  const uint32_t y_bits = static_cast<uint32_t>(xy_bits >> 32);
  const uint32_t z_bits = g_shared->argument2;
  memcpy(&position.x, &x_bits, sizeof(position.x));
  memcpy(&position.y, &y_bits, sizeof(position.y));
  memcpy(&position.z, &z_bits, sizeof(position.z));
  if (!isfinite(position.x) || !isfinite(position.y) || !isfinite(position.z) ||
      fabsf(position.x) > 1000000.0f || fabsf(position.y) > 1000000.0f ||
      fabsf(position.z) > 1000000.0f) {
    SetNote("Unit.SetPosition rejected: invalid Vector3");
    return false;
  }

  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("Unit.SetPosition unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("Unit.SetPosition unavailable: il2cpp thread attach failed");
    return false;
  }

  void* unit_class = nullptr;
  void* target_method = nullptr;
  size_t assembly_count = 0;
  const void** assemblies = api.domain_get_assemblies(domain, &assembly_count);
  for (size_t a = 0; assemblies && a < assembly_count && !target_method; ++a) {
    void* image = api.assembly_get_image(assemblies[a]);
    const char* image_name = image ? api.image_get_name(image) : nullptr;
    if (!image_name || strcmp(image_name, "Game.Hotfix.dll") != 0) continue;
    const size_t count = api.image_get_class_count(image);
    for (size_t c = 0; c < count; ++c) {
      void* klass = api.image_get_class(image, c);
      if (!klass || strcmp(api.class_get_name(klass), "Unit") != 0 ||
          strcmp(api.class_get_namespace(klass), "Sining") != 0) continue;
      unit_class = klass;
      void* method_iter = nullptr;
      while (void* method = api.class_get_methods(klass, &method_iter)) {
        const char* name = api.method_get_name(method);
        if (name && strcmp(name, "SetPosition") == 0 &&
            api.method_get_param_count(method) == 1) {
          target_method = method;
          break;
        }
      }
      break;
    }
  }
  if (!unit_class || !target_method) {
    BridgeDetachThread(api, thread);
    SetNote("Unit.SetPosition unavailable: Sining.Unit.SetPosition not found");
    return false;
  }

  void* hero = reinterpret_cast<void*>(static_cast<uintptr_t>(g_shared->argument0));
  bool object_matches = false;
  __try {
    object_matches = *reinterpret_cast<void**>(hero) == unit_class;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    object_matches = false;
  }
  if (!object_matches) {
    BridgeDetachThread(api, thread);
    SetNote("Unit.SetPosition rejected: HeroUnit class validation failed");
    return false;
  }

  void* arguments[] = {&position};
  void* exception = nullptr;
  void* result = api.runtime_invoke(target_method, hero, arguments, &exception);
  (void)result;
  if (exception) {
    BridgeDetachThread(api, thread);
    SetNote("Unit.SetPosition raised managed exception");
    return false;
  }
  AppendResponse(
      "{\"hero\":\"0x%llX\",\"position\":[%.4f,%.4f,%.4f],\"method\":\"Sining.Unit.SetPosition\"}",
      static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(hero)),
      position.x, position.y, position.z);
  BridgeDetachThread(api, thread);
  SetNote("Sining.Unit.SetPosition dispatched");
  return true;
}

static bool ReadCommandPosition(UnityVector3* position) {
  if (!g_shared || !position) return false;
  const uint64_t xy_bits = static_cast<uint64_t>(g_shared->argument1);
  const uint32_t x_bits = static_cast<uint32_t>(xy_bits & 0xFFFFFFFFULL);
  const uint32_t y_bits = static_cast<uint32_t>(xy_bits >> 32);
  const uint32_t z_bits = g_shared->argument2;
  memcpy(&position->x, &x_bits, sizeof(position->x));
  memcpy(&position->y, &y_bits, sizeof(position->y));
  memcpy(&position->z, &z_bits, sizeof(position->z));
  return isfinite(position->x) && isfinite(position->y) && isfinite(position->z) &&
      fabsf(position->x) <= 1000000.0f && fabsf(position->y) <= 1000000.0f &&
      fabsf(position->z) <= 1000000.0f;
}

static void* FindRuntimeClass(Il2CppApi* api, void* domain, const char* name,
                              const char* name_space) {
  if (!api || !domain || !name || !name_space) return nullptr;
  size_t assembly_count = 0;
  const void** assemblies = api->domain_get_assemblies(domain, &assembly_count);
  for (size_t a = 0; assemblies && a < assembly_count; ++a) {
    void* image = api->assembly_get_image(assemblies[a]);
    if (!image) continue;
    const size_t count = api->image_get_class_count(image);
    for (size_t c = 0; c < count; ++c) {
      void* klass = api->image_get_class(image, c);
      if (klass && strcmp(api->class_get_name(klass), name) == 0 &&
          strcmp(api->class_get_namespace(klass), name_space) == 0) {
        return klass;
      }
    }
  }
  return nullptr;
}

static void* FindPlayerModelTransform(void* hero, void* role_model_class,
                                      void* transform_class, void** role_model) {
  if (!hero || !role_model_class || !transform_class) return nullptr;
  // RoleModelComponent is an AUnitComponent.  It keeps the owning Unit at
  // +0x50 and TargetTransform at +0x70.  Search only the local Unity heap
  // neighbourhood around the verified HeroUnit, never the entire process.
  const uintptr_t hero_address = reinterpret_cast<uintptr_t>(hero);
  const uintptr_t radius = 64ULL * 1024ULL * 1024ULL;
  const uintptr_t lower = hero_address > radius ? hero_address - radius : 0x10000ULL;
  const uintptr_t upper = hero_address > UINTPTR_MAX - radius ? UINTPTR_MAX : hero_address + radius;
  uintptr_t cursor = lower;
  while (cursor < upper) {
    MEMORY_BASIC_INFORMATION information{};
    if (!VirtualQuery(reinterpret_cast<const void*>(cursor), &information, sizeof(information))) break;
    const uintptr_t region_base = reinterpret_cast<uintptr_t>(information.BaseAddress);
    const uintptr_t region_end = region_base > UINTPTR_MAX - information.RegionSize
        ? UINTPTR_MAX : region_base + information.RegionSize;
    const uintptr_t begin = region_base > cursor ? region_base : cursor;
    const uintptr_t end = region_end < upper ? region_end : upper;
    const DWORD blocked = PAGE_NOACCESS | PAGE_GUARD;
    if (information.State == MEM_COMMIT && information.Type == MEM_PRIVATE &&
        !(information.Protect & blocked) && end > begin + 120) {
      uintptr_t candidate = (begin + 7ULL) & ~7ULL;
      for (; candidate + 120 <= end; candidate += 8) {
        void* object_class = nullptr;
        void* owner = nullptr;
        void* transform = nullptr;
        __try {
          object_class = *reinterpret_cast<void**>(candidate);
          if (object_class != role_model_class) continue;
          owner = *reinterpret_cast<void**>(candidate + 80);
          if (owner != hero) continue;
          transform = *reinterpret_cast<void**>(candidate + 112);
          if (!transform || *reinterpret_cast<void**>(transform) != transform_class) continue;
        } __except (EXCEPTION_EXECUTE_HANDLER) {
          continue;
        }
        if (role_model) *role_model = reinterpret_cast<void*>(candidate);
        return transform;
      }
    }
    if (region_end <= cursor) break;
    cursor = region_end;
  }
  return nullptr;
}

static bool ResolvePlayerTransform(Il2CppApi* api, void* domain, void* hero,
                                   void** transform, void** role_model) {
  void* role_model_class = FindRuntimeClass(api, domain, "RoleModelComponent", "Sining");
  void* transform_class = FindRuntimeClass(api, domain, "Transform", "UnityEngine");
  if (!role_model_class || !transform_class) {
    SetNote("player Transform unavailable: runtime classes not found");
    return false;
  }
  *transform = FindPlayerModelTransform(hero, role_model_class, transform_class, role_model);
  if (!*transform) {
    SetNote("player Transform unavailable: RoleModelComponent not found near HeroUnit");
    return false;
  }
  return true;
}

static bool InvokePlayerTransformSetPosition() {
  ClearResponse();
  if (!g_shared || g_shared->argument0 < 0x10000 ||
      g_shared->argument0 >= 0x0000800000000000ULL) {
    SetNote("player Transform rejected: invalid HeroUnit address");
    return false;
  }
  UnityVector3 position{};
  if (!ReadCommandPosition(&position)) {
    SetNote("player Transform rejected: invalid Vector3");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("player Transform unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("player Transform unavailable: il2cpp thread attach failed");
    return false;
  }
  void* hero = reinterpret_cast<void*>(static_cast<uintptr_t>(g_shared->argument0));
  void* transform = nullptr;
  void* role_model = nullptr;
  if (!ResolvePlayerTransform(&api, domain, hero, &transform, &role_model)) {
    BridgeDetachThread(api, thread);
    return false;
  }
  void* transform_class = *reinterpret_cast<void**>(transform);
  void* target_method = nullptr;
  void* method_iter = nullptr;
  while (void* method = api.class_get_methods(transform_class, &method_iter)) {
    const char* name = api.method_get_name(method);
    if (name && strcmp(name, "set_position") == 0 && api.method_get_param_count(method) == 1) {
      target_method = method;
      break;
    }
  }
  if (!target_method) {
    BridgeDetachThread(api, thread);
    SetNote("player Transform unavailable: Transform.set_position not found");
    return false;
  }
  void* arguments[] = {&position};
  void* exception = nullptr;
  api.runtime_invoke(target_method, transform, arguments, &exception);
  if (exception) {
    BridgeDetachThread(api, thread);
    SetNote("player Transform set_position raised managed exception");
    return false;
  }
  AppendResponse("{\"hero\":\"0x%llX\",\"role_model\":\"0x%llX\",\"transform\":\"0x%llX\",\"position\":[%.4f,%.4f,%.4f],\"method\":\"UnityEngine.Transform.set_position\"}",
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(hero)),
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(role_model)),
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(transform)),
                 position.x, position.y, position.z);
  BridgeDetachThread(api, thread);
  SetNote("RoleModelComponent.TargetTransform set_position dispatched");
  return true;
}

static bool InvokePlayerTransformGetPosition() {
  ClearResponse();
  if (!g_shared || g_shared->argument0 < 0x10000 ||
      g_shared->argument0 >= 0x0000800000000000ULL) {
    SetNote("player Transform rejected: invalid HeroUnit address");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("player Transform unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("player Transform unavailable: il2cpp thread attach failed");
    return false;
  }
  void* hero = reinterpret_cast<void*>(static_cast<uintptr_t>(g_shared->argument0));
  void* transform = nullptr;
  void* role_model = nullptr;
  if (!ResolvePlayerTransform(&api, domain, hero, &transform, &role_model)) {
    BridgeDetachThread(api, thread);
    return false;
  }
  void* transform_class = *reinterpret_cast<void**>(transform);
  void* target_method = nullptr;
  void* method_iter = nullptr;
  while (void* method = api.class_get_methods(transform_class, &method_iter)) {
    const char* name = api.method_get_name(method);
    if (name && strcmp(name, "get_position") == 0 && api.method_get_param_count(method) == 0) {
      target_method = method;
      break;
    }
  }
  if (!target_method) {
    BridgeDetachThread(api, thread);
    SetNote("player Transform unavailable: Transform.get_position not found");
    return false;
  }
  void* exception = nullptr;
  void* boxed = api.runtime_invoke(target_method, transform, nullptr, &exception);
  UnityVector3 position{};
  bool valid_result = false;
  __try {
    if (boxed && !exception) {
      position = *reinterpret_cast<UnityVector3*>(reinterpret_cast<uint8_t*>(boxed) + 16);
      valid_result = isfinite(position.x) && isfinite(position.y) && isfinite(position.z) &&
          fabsf(position.x) <= 1000000.0f && fabsf(position.y) <= 1000000.0f &&
          fabsf(position.z) <= 1000000.0f;
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    valid_result = false;
  }
  if (!valid_result) {
    BridgeDetachThread(api, thread);
    SetNote(exception ? "player Transform get_position raised managed exception"
                      : "player Transform get_position returned invalid Vector3");
    return false;
  }
  AppendResponse("{\"hero\":\"0x%llX\",\"role_model\":\"0x%llX\",\"transform\":\"0x%llX\",\"position\":[%.4f,%.4f,%.4f],\"method\":\"UnityEngine.Transform.get_position\"}",
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(hero)),
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(role_model)),
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(transform)),
                 position.x, position.y, position.z);
  BridgeDetachThread(api, thread);
  SetNote("RoleModelComponent.TargetTransform get_position completed");
  return true;
}

static bool ResolveRawTransform(Il2CppApi* api, void* domain, void* transform,
                                void** transform_class) {
  *transform_class = FindRuntimeClass(api, domain, "Transform", "UnityEngine");
  if (!*transform_class) {
    SetNote("Transform unavailable: UnityEngine.Transform class not found");
    return false;
  }
  bool valid = false;
  __try {
    valid = *reinterpret_cast<void**>(transform) == *transform_class;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    valid = false;
  }
  if (!valid) SetNote("Transform rejected: class validation failed");
  return valid;
}

static void* FindTransformMethod(Il2CppApi* api, void* transform_class,
                                 const char* name, uint32_t parameter_count) {
  void* method_iter = nullptr;
  while (void* method = api->class_get_methods(transform_class, &method_iter)) {
    const char* method_name = api->method_get_name(method);
    if (method_name && strcmp(method_name, name) == 0 &&
        api->method_get_param_count(method) == parameter_count) return method;
  }
  return nullptr;
}

static bool ReadTransformPosition(Il2CppApi* api, void* transform_class,
                                  void* transform, UnityVector3* position) {
  void* method = FindTransformMethod(api, transform_class, "get_position", 0);
  if (!method) {
    SetNote("Transform unavailable: get_position not found");
    return false;
  }
  void* exception = nullptr;
  void* boxed = api->runtime_invoke(method, transform, nullptr, &exception);
  bool valid = false;
  __try {
    if (boxed && !exception) {
      *position = *reinterpret_cast<UnityVector3*>(reinterpret_cast<uint8_t*>(boxed) + 16);
      valid = isfinite(position->x) && isfinite(position->y) && isfinite(position->z) &&
          fabsf(position->x) <= 1000000.0f && fabsf(position->y) <= 1000000.0f &&
          fabsf(position->z) <= 1000000.0f;
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    valid = false;
  }
  if (!valid) SetNote(exception ? "Transform get_position raised managed exception"
                                 : "Transform get_position returned invalid Vector3");
  return valid;
}

static bool InvokeTransformSetPosition() {
  ClearResponse();
  if (!g_shared || g_shared->argument0 < 0x10000 ||
      g_shared->argument0 >= 0x0000800000000000ULL) {
    SetNote("Transform rejected: invalid address");
    return false;
  }
  UnityVector3 position{};
  if (!ReadCommandPosition(&position)) {
    SetNote("Transform rejected: invalid Vector3");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("Transform unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("Transform unavailable: il2cpp thread attach failed");
    return false;
  }
  void* transform = reinterpret_cast<void*>(static_cast<uintptr_t>(g_shared->argument0));
  void* transform_class = nullptr;
  if (!ResolveRawTransform(&api, domain, transform, &transform_class)) {
    BridgeDetachThread(api, thread);
    return false;
  }
  void* method = FindTransformMethod(&api, transform_class, "set_position", 1);
  if (!method) {
    BridgeDetachThread(api, thread);
    SetNote("Transform unavailable: set_position not found");
    return false;
  }
  void* arguments[] = {&position};
  void* exception = nullptr;
  api.runtime_invoke(method, transform, arguments, &exception);
  if (exception) {
    BridgeDetachThread(api, thread);
    SetNote("Transform set_position raised managed exception");
    return false;
  }
  AppendResponse("{\"transform\":\"0x%llX\",\"position\":[%.4f,%.4f,%.4f],\"method\":\"UnityEngine.Transform.set_position\"}",
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(transform)),
                 position.x, position.y, position.z);
  BridgeDetachThread(api, thread);
  SetNote("Transform.set_position dispatched");
  return true;
}

static bool InvokeTransformGetPosition() {
  ClearResponse();
  if (!g_shared || g_shared->argument0 < 0x10000 ||
      g_shared->argument0 >= 0x0000800000000000ULL) {
    SetNote("Transform rejected: invalid address");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("Transform unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("Transform unavailable: il2cpp thread attach failed");
    return false;
  }
  void* transform = reinterpret_cast<void*>(static_cast<uintptr_t>(g_shared->argument0));
  void* transform_class = nullptr;
  if (!ResolveRawTransform(&api, domain, transform, &transform_class)) {
    BridgeDetachThread(api, thread);
    return false;
  }
  UnityVector3 position{};
  if (!ReadTransformPosition(&api, transform_class, transform, &position)) {
    BridgeDetachThread(api, thread);
    return false;
  }
  AppendResponse("{\"transform\":\"0x%llX\",\"position\":[%.4f,%.4f,%.4f],\"method\":\"UnityEngine.Transform.get_position\"}",
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(transform)),
                 position.x, position.y, position.z);
  BridgeDetachThread(api, thread);
  SetNote("Transform.get_position completed");
  return true;
}

static bool ReadTransformRotation(Il2CppApi* api, void* transform_class,
                                  void* transform, UnityQuaternion* rotation) {
  void* method = FindTransformMethod(api, transform_class, "get_rotation", 0);
  if (!method) {
    SetNote("Transform unavailable: get_rotation not found");
    return false;
  }
  void* exception = nullptr;
  void* boxed = api->runtime_invoke(method, transform, nullptr, &exception);
  bool valid = false;
  __try {
    if (boxed && !exception) {
      *rotation = *reinterpret_cast<UnityQuaternion*>(reinterpret_cast<uint8_t*>(boxed) + 16);
      const float norm = rotation->x * rotation->x + rotation->y * rotation->y +
          rotation->z * rotation->z + rotation->w * rotation->w;
      valid = isfinite(rotation->x) && isfinite(rotation->y) &&
          isfinite(rotation->z) && isfinite(rotation->w) &&
          norm > 0.5f && norm < 1.5f;
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    valid = false;
  }
  if (!valid) SetNote(exception ? "Transform get_rotation raised managed exception"
                                 : "Transform get_rotation returned invalid Quaternion");
  return valid;
}

static bool InvokeTransformGetRotation() {
  ClearResponse();
  if (!g_shared || g_shared->argument0 < 0x10000 ||
      g_shared->argument0 >= 0x0000800000000000ULL) {
    SetNote("Transform rejected: invalid address");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("Transform unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("Transform unavailable: il2cpp thread attach failed");
    return false;
  }
  void* transform = reinterpret_cast<void*>(static_cast<uintptr_t>(g_shared->argument0));
  void* transform_class = nullptr;
  if (!ResolveRawTransform(&api, domain, transform, &transform_class)) {
    BridgeDetachThread(api, thread);
    return false;
  }
  UnityQuaternion rotation{};
  if (!ReadTransformRotation(&api, transform_class, transform, &rotation)) {
    BridgeDetachThread(api, thread);
    return false;
  }
  AppendResponse("{\"transform\":\"0x%llX\",\"rotation\":[%.4f,%.4f,%.4f,%.4f],\"method\":\"UnityEngine.Transform.get_rotation\"}",
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(transform)),
                 rotation.x, rotation.y, rotation.z, rotation.w);
  BridgeDetachThread(api, thread);
  SetNote("Transform.get_rotation completed");
  return true;
}

static bool ReadNavigateTarget(float* x, float* z) {
  if (!g_shared || !x || !z) return false;
  const uint32_t x_bits = static_cast<uint32_t>(g_shared->argument1);
  const uint32_t z_bits = g_shared->argument2;
  memcpy(x, &x_bits, sizeof(*x));
  memcpy(z, &z_bits, sizeof(*z));
  return isfinite(*x) && isfinite(*z) && fabsf(*x) <= 100000.0f &&
      fabsf(*z) <= 100000.0f;
}

static void* FindMethod(Il2CppApi* api, void* klass, const char* name,
                        uint32_t parameter_count) {
  if (!api || !klass || !name) return nullptr;
  // 沿类继承链向上查找；UnityEngine 的 getter 常定义在基类（如 Renderer）。
  for (void* current = klass; current; current = api->class_get_parent(current)) {
    void* iterator = nullptr;
    while (void* method = api->class_get_methods(current, &iterator)) {
      const char* method_name = api->method_get_name(method);
      if (method_name && strcmp(method_name, name) == 0 &&
          api->method_get_param_count(method) == parameter_count) return method;
    }
  }
  return nullptr;
}

static bool InvokeNavigateTo() {
  ClearResponse();
  if (!g_shared || g_shared->argument0 < 0x10000 ||
      g_shared->argument0 >= 0x0000800000000000ULL) {
    SetNote("navigate rejected: invalid UNavAgentComponent address");
    return false;
  }
  float target_x = 0.0f;
  float target_z = 0.0f;
  if (!ReadNavigateTarget(&target_x, &target_z)) {
    SetNote("navigate rejected: invalid target Vector2");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("navigate unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("navigate unavailable: il2cpp thread attach failed");
    return false;
  }

  void* nav_class = FindRuntimeClass(&api, domain, "UNavAgentComponent", "Sining");
  void* nav_system_class = FindRuntimeClass(&api, domain, "UNavAgentComponentSystem", "Sining");
  if (!nav_class || !nav_system_class) {
    BridgeDetachThread(api, thread);
    SetNote("navigate unavailable: required runtime classes not found");
    return false;
  }
  void* nav_agent = reinterpret_cast<void*>(static_cast<uintptr_t>(g_shared->argument0));
  bool valid_agent = false;
  __try { valid_agent = *reinterpret_cast<void**>(nav_agent) == nav_class; }
  __except (EXCEPTION_EXECUTE_HANDLER) { valid_agent = false; }
  if (!valid_agent) {
    BridgeDetachThread(api, thread);
    SetNote("navigate rejected: UNavAgentComponent class validation failed");
    return false;
  }
  void* navigation_method = FindMethod(&api, nav_system_class, "NavToTargetPosition", 3);
  if (!navigation_method) {
    BridgeDetachThread(api, thread);
    SetNote("navigate unavailable: NavToTargetPosition not found");
    return false;
  }

  // Reuse the live PathPositionList's constructed generic class and array
  // class.  Creating an object from the List`1 generic definition would be
  // invalid; using the live instance avoids guessing its generic instantiation.
  void* live_list = nullptr;
  void* live_items = nullptr;
  void* list_class = nullptr;
  void* array_class = nullptr;
  __try {
    live_list = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(nav_agent) + 0x60);
    live_items = live_list ? *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(live_list) + 0x10) : nullptr;
    list_class = live_list ? *reinterpret_cast<void**>(live_list) : nullptr;
    array_class = live_items ? *reinterpret_cast<void**>(live_items) : nullptr;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    live_list = nullptr;
  }
  if (!live_list || !live_items || !list_class || !array_class) {
    BridgeDetachThread(api, thread);
    SetNote("navigate unavailable: live PathPositionList is not initialized");
    return false;
  }
  // List<T> is a reference type whose backing Vector2[] is an IL2CPP array.
  // These offsets are the standard generic List layout verified by the live
  // readers: _items +0x10, _size +0x18, _version +0x1C.
  void* list = api.object_new(list_class);
  void* array = api.array_new_specific(array_class, 1);
  if (!list || !array) {
    BridgeDetachThread(api, thread);
    SetNote("navigate unavailable: managed path allocation failed");
    return false;
  }
  UnityVector3 unused{};
  (void)unused;
  struct UnityVector2 { float x; float y; } target{target_x, target_z};
  __try {
    *reinterpret_cast<UnityVector2*>(reinterpret_cast<uint8_t*>(array) + 0x20) = target;
    api.gc_wbarrier_set_field(list, reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(list) + 0x10), array);
    *reinterpret_cast<int32_t*>(reinterpret_cast<uint8_t*>(list) + 0x18) = 1;
    *reinterpret_cast<int32_t*>(reinterpret_cast<uint8_t*>(list) + 0x1C) = 1;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    BridgeDetachThread(api, thread);
    SetNote("navigate unavailable: managed path initialization failed");
    return false;
  }
  void* arguments[] = {nav_agent, list, nullptr};
  void* exception = nullptr;
  api.runtime_invoke(navigation_method, nullptr, arguments, &exception);
  if (exception) {
    BridgeDetachThread(api, thread);
    SetNote("navigate raised managed exception");
    return false;
  }
  AppendResponse("{\"nav_agent\":\"0x%llX\",\"target_xz\":[%.4f,%.4f],\"method\":\"Sining.UNavAgentComponentSystem.NavToTargetPosition\"}",
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(nav_agent)),
                 target_x, target_z);
  BridgeDetachThread(api, thread);
  SetNote("NavToTargetPosition dispatched; check model movement and H_C2M_MovePath");
  return true;
}

static bool InvokeHeroStartMoveByPoint() {
  ClearResponse();
  if (!g_shared || g_shared->argument0 < 0x10000 ||
      g_shared->argument0 >= 0x0000800000000000ULL) {
    SetNote("hero move rejected: invalid HeroMoveControlManager address");
    return false;
  }
  UnityVector3 target{};
  if (!ReadCommandPosition(&target)) {
    SetNote("hero move rejected: invalid target Vector3");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("hero move unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("hero move unavailable: il2cpp thread attach failed");
    return false;
  }
  void* manager_class = FindRuntimeClass(&api, domain, "HeroMoveControlManager", "Sining");
  void* manager = reinterpret_cast<void*>(static_cast<uintptr_t>(g_shared->argument0));
  bool valid_manager = false;
  __try { valid_manager = manager_class && *reinterpret_cast<void**>(manager) == manager_class; }
  __except (EXCEPTION_EXECUTE_HANDLER) { valid_manager = false; }
  if (!valid_manager) {
    BridgeDetachThread(api, thread);
    SetNote("hero move rejected: HeroMoveControlManager class validation failed");
    return false;
  }
  void* method = FindMethod(&api, manager_class, "StartMoveByPoint", 3);
  if (!method) {
    BridgeDetachThread(api, thread);
    SetNote("hero move unavailable: StartMoveByPoint not found");
    return false;
  }
  int64_t attack_unit_id = 0;
  void* arguments[] = {&target, nullptr, &attack_unit_id};
  // StartMoveByPoint 只有在 IsActiveState=true 时才会驱动 Transform 移动；
  // 游戏自己的右键路径会在调用前把该标志置 1（结束后由 update 复位）。
  uint8_t active_before = 0;
  uint8_t* active_flag = nullptr;
  __try {
    active_flag = reinterpret_cast<uint8_t*>(manager) + 16;
    active_before = *active_flag;
    *active_flag = 1;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    active_flag = nullptr;
  }
  if (!active_flag) {
    BridgeDetachThread(api, thread);
    SetNote("hero move rejected: IsActiveState unavailable");
    return false;
  }
  void* exception = nullptr;
  api.runtime_invoke(method, manager, arguments, &exception);
  if (exception) {
    __try { *active_flag = active_before; } __except (EXCEPTION_EXECUTE_HANDLER) {}
    BridgeDetachThread(api, thread);
    SetNote("HeroMoveControlManager.StartMoveByPoint raised managed exception");
    return false;
  }
  AppendResponse("{\"manager\":\"0x%llX\",\"target\":[%.4f,%.4f,%.4f],"
                 "\"active_before\":%u,\"active\":%u,"
                 "\"method\":\"Sining.HeroMoveControlManager.StartMoveByPoint\"}",
                 static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(manager)),
                 target.x, target.y, target.z,
                 static_cast<unsigned>(active_before),
                 static_cast<unsigned>(*active_flag));
  BridgeDetachThread(api, thread);
  SetNote("HeroMoveControlManager.StartMoveByPoint dispatched");
  return true;
}

// ── 强制场景切换实验（跨地图调研）──────────────────────────────────────

static const int32_t FIELD_ATTRIBUTE_STATIC = 0x10;
static void* g_scene_manager_override = nullptr;
static int32_t g_scene_map_id = 0;

static void* ReadObjectClass(void* object) {
  if (!object) return nullptr;
  __try {
    return *reinterpret_cast<void**>(object);
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return nullptr;
  }
}

static const char* SafeClassName(Il2CppApi* api, void* object) {
  void* klass = ReadObjectClass(object);
  if (!klass || !api || !api->class_get_name) return "";
  __try {
    return api->class_get_name(klass);
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return "";
  }
}

// ── 按 unit_id 选中目标（客户端 TargetUnit + 服务器锁定消息）──────────────

static bool InvokeSelectUnit() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t component_bits = static_cast<uint64_t>(g_shared->argument0);
  const int64_t unit_bits = g_shared->argument1;
  const bool clear_selection = unit_bits == 0;
  if (component_bits < 0x10000 || component_bits >= 0x0000800000000000ULL ||
      unit_bits < 0 || static_cast<uint64_t>(unit_bits) >= 0x0000800000000000ULL ||
      (clear_selection && g_shared->argument2 != 0)) {
    SetNote("select unit rejected: invalid component/unit address");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("select unit unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("select unit unavailable: il2cpp thread attach failed");
    return false;
  }
  void* component_class = FindRuntimeClass(&api, domain, "SelectTargetComponent", "Sining");
  void* unit_class = FindRuntimeClass(&api, domain, "Unit", "Sining");
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* system_class = FindRuntimeClass(&api, domain, "SelectTargetEffectComponentSystem", "Sining");
  void* battle_class = FindRuntimeClass(&api, domain, "BattleMessage", "Sining");
  void* keymap_class = FindRuntimeClass(&api, domain, "PcKeyMapDispatcher", "Sining");
  if (!component_class || !unit_class || !scene_class || !system_class || !battle_class ||
      !keymap_class) {
    BridgeDetachThread(api, thread);
    SetNote("select unit unavailable: runtime classes not found");
    return false;
  }
  void* component = reinterpret_cast<void*>(static_cast<uintptr_t>(component_bits));
  void* unit = reinterpret_cast<void*>(static_cast<uintptr_t>(unit_bits));
  void* scene = nullptr;
  int64_t unit_id = 0;
  bool valid = false;
  __try {
    valid = ReadObjectClass(component) == component_class &&
            (clear_selection || ReadObjectClass(unit) == unit_class);
    if (valid) {
      // SelectTargetComponent.scene @ +0x38，Unit.Id @ +0x10
      scene = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(component) + 56);
      if (!clear_selection)
        unit_id = *reinterpret_cast<int64_t*>(reinterpret_cast<uint8_t*>(unit) + 16);
      valid = scene && ReadObjectClass(scene) == scene_class && (clear_selection || unit_id > 0);
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    valid = false;
  }
  if (!valid) {
    BridgeDetachThread(api, thread);
    SetNote("select unit rejected: class/scene/unit validation failed");
    return false;
  }

  if (clear_selection) {
    // 已由运行时反射核实的方法；先通知服务器，再清理本地目标及选中特效。
    void* server_method = FindMethod(&api, system_class, "SendToServerClearTarget", 1);
    void* clear_method = FindMethod(&api, system_class, "ClearTarget", 1);
    if (!server_method || !clear_method) {
      BridgeDetachThread(api, thread);
      SetNote("clear selection failed: methods not found");
      return false;
    }
    void* arguments[] = {component};
    void* exception = nullptr;
    api.runtime_invoke(server_method, nullptr, arguments, &exception);
    const bool server_ok = exception == nullptr;
    exception = nullptr;
    api.runtime_invoke(clear_method, nullptr, arguments, &exception);
    const bool clear_ok = exception == nullptr;
    bool cleared = false;
    __try {
      cleared = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(component) + 88) == nullptr;
    } __except (EXCEPTION_EXECUTE_HANDLER) { cleared = false; }
    AppendResponse("{\"clear_target\":%s,\"clear_server\":%s,\"cleared\":%s}",
                   clear_ok ? "true" : "false", server_ok ? "true" : "false",
                   cleared ? "true" : "false");
    BridgeDetachThread(api, thread);
    const bool ok = server_ok && clear_ok && cleared;
    SetNote(ok ? "clear selection dispatched" : "clear selection failed");
    return ok;
  }

  // 客户端选中：SelectTargetEffectComponentSystem.SetSelectTarget(component, unit)
  bool set_ok = false;
  if (void* set_method = FindMethod(&api, system_class, "SetSelectTarget", 2)) {
    void* arguments[] = {component, unit};
    void* exception = nullptr;
    api.runtime_invoke(set_method, nullptr, arguments, &exception);
    set_ok = exception == nullptr;
  }

  // 服务器锁定：BattleMessage.SelectLockUnit(scene, unitId) -> H_C2M_SelectLockUnit
  bool lock_ok = false;
  if (void* lock_method = FindMethod(&api, battle_class, "SelectLockUnit", 2)) {
    void* arguments[] = {scene, &unit_id};
    void* exception = nullptr;
    api.runtime_invoke(lock_method, nullptr, arguments, &exception);
    lock_ok = exception == nullptr;
  }

  // 普攻：直接调用 Space 按键的处理函数
  // PcKeyMapDispatcher.KeyCodeChangeState(scene, KeyCode.Space, Press/Exit, null)
  // 先 Press 触发一次攻击，再 Exit 复位 keymap 的 m_enter，否则后续 Press 会被忽略。
  bool attack_ok = false;
  const bool auto_attack = g_shared->argument2 != 0;
  if (auto_attack) {
    if (void* key_method = FindMethod(&api, keymap_class, "KeyCodeChangeState", 4)) {
      int32_t key_code = 32;  // UnityEngine.KeyCode.Space
      int32_t press_state = 1;  // KeyCodeStateEnum.Press
      void* press_args[] = {scene, &key_code, &press_state, nullptr};
      void* exception = nullptr;
      api.runtime_invoke(key_method, nullptr, press_args, &exception);
      attack_ok = exception == nullptr;
      if (attack_ok) {
        int32_t exit_state = 2;  // KeyCodeStateEnum.Exit
        void* exit_args[] = {scene, &key_code, &exit_state, nullptr};
        void* exit_exception = nullptr;
        api.runtime_invoke(key_method, nullptr, exit_args, &exit_exception);
      }
    }
  }

  AppendResponse(
      "{\"component\":\"0x%llX\",\"unit\":\"0x%llX\",\"unit_id\":%lld,"
      "\"set_target\":%s,\"lock_target\":%s,\"attack\":%s,"
      "\"method\":\"Sining.PcKeyMapDispatcher.KeyCodeChangeState\"}",
      static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(component)),
      static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(unit)),
      static_cast<long long>(unit_id),
      set_ok ? "true" : "false", lock_ok ? "true" : "false",
      attack_ok ? "true" : "false");
  BridgeDetachThread(api, thread);
  if (set_ok && lock_ok && (!auto_attack || attack_ok)) {
    SetNote(auto_attack ? "select unit and key press dispatched" : "select unit dispatched");
  } else if (set_ok || lock_ok || attack_ok) {
    SetNote("select unit partially dispatched");
  } else {
    SetNote("select unit failed: methods not found or raised");
    return false;
  }
  return true;
}

// ── DPAStarPathSystem.FindPath（客户端 A* 网格寻路）────────────────────

// 调用游戏自身的 H 键处理路径，既不模拟物理按键也不要求窗口在前台。
// 翻滚只走客户端已装备技能入口；查询不改状态，施放仍由客户端校验资源/控制状态。
static void* RollPtr(void* object, size_t offset) {
  if (!object) return nullptr;
  __try { return *reinterpret_cast<void**>(static_cast<uint8_t*>(object) + offset); }
  __except (EXCEPTION_EXECUTE_HANDLER) { return nullptr; }
}

static int64_t RollInt(void* object, size_t offset, bool wide = false) {
  if (!object) return -1;
  __try {
    auto* p = static_cast<uint8_t*>(object) + offset;
    return wide ? *reinterpret_cast<int64_t*>(p) : *reinterpret_cast<int32_t*>(p);
  } __except (EXCEPTION_EXECUTE_HANDLER) { return -1; }
}

static bool RollAlive(void* object) {
  if (!object) return false;
  __try { return !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(object) + 32); }
  __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
}

static void* RollClass(Il2CppApi* api, void* domain, const char* name, const char* ns) {
  // 高频躲避不能每次查询都全量枚举程序集；同一运行域只解析一次。
  struct Entry { const char* name; void* klass; };
  static Entry cache[20]{};
  static size_t size = 0;
  static void* cached_domain = nullptr;
  if (domain != cached_domain) { size = 0; cached_domain = domain; }
  for (size_t i = 0; i < size; ++i) if (strcmp(cache[i].name, name) == 0) return cache[i].klass;
  void* klass = FindRuntimeClass(api, domain, name, ns);
  if (klass && size < 20) cache[size++] = {name, klass};
  return klass;
}

static bool RollList(void* list, void** array, int32_t* count) {
  *array = RollPtr(list, 16);
  *count = static_cast<int32_t>(RollInt(list, 24));
  int64_t capacity = RollInt(*array, 24, true);
  return *array && *count >= 0 && *count <= capacity && capacity <= 4096;
}

static bool RollDictionary(void* dictionary, void** entries, int32_t* count) {
  *entries = RollPtr(dictionary, 24);
  *count = static_cast<int32_t>(RollInt(dictionary, 32));
  int64_t capacity = RollInt(*entries, 24, true);
  return *entries && *count >= 0 && *count <= capacity && capacity <= 4096;
}

static void* RollSceneComponent(void* scene, void* klass) {
  void* entries = nullptr;
  int32_t count = 0;
  if (!klass || !RollDictionary(RollPtr(scene, 96), &entries, &count)) return nullptr;
  void* found = nullptr;
  for (int32_t i = 0; i < count; ++i) {
    auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
    if (RollInt(entry, 0) < 0) continue;
    void* array = nullptr;
    int32_t size = 0;
    if (!RollList(RollPtr(entry, 16), &array, &size)) return nullptr;
    for (int32_t j = 0; j < size; ++j) {
      void* item = RollPtr(array, 32 + j * 8);
      if (ReadObjectClass(item) != klass) continue;
      if (found || RollPtr(item, 56) != scene || !RollAlive(item)) return nullptr;
      found = item;
    }
  }
  return found;
}

static bool InvokeEquippedSkill(bool healing) {
  const int32_t first_id = healing ? 11510101 : 11700501;
  int32_t skill_type = healing ? 4 : 5;
  ClearResponse();
  Il2CppApi api{};
  if (!g_shared || !LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(g_shared->argument0));
  void* scene_class = RollClass(&api, domain, "Scene", "Sining");
  void* unit_class = RollClass(&api, domain, "Unit", "Sining");
  void* martial_class = RollClass(&api, domain, "MartialComponent", "Sining");
  void* item_class = RollClass(&api, domain, "MartialItem", "Sining");
  void* config_class = RollClass(&api, domain, "SkillConfig", "Sining");
  void* hero = RollPtr(scene, 104);
  bool ok = scene_class && unit_class && ReadObjectClass(scene) == scene_class &&
      ReadObjectClass(hero) == unit_class && RollInt(hero, 16, true) > 0;
  __try { ok = ok && !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(hero) + 127); }
  __except (EXCEPTION_EXECUTE_HANDLER) { ok = false; }
  void* martial = ok ? RollSceneComponent(scene, martial_class) : nullptr;
  void* entries = nullptr;
  int32_t count = 0;
  // 气功位在 ShortcutBarCategory；翻滚是 JHJLShortcutBar 的江湖伎俩。
  ok = ok && martial && RollDictionary(RollPtr(martial, healing ? 88 : 96), &entries, &count);
  void* equipped = nullptr;
  for (int32_t i = 0; ok && i < count; ++i) {
    auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
    if (RollInt(entry, 0) < 0) continue;
    void* candidate = RollPtr(entry, 16);
    int64_t id = RollInt(candidate, 88);
    if (id < first_id || id > first_id + 15) continue;
    if (equipped || ReadObjectClass(candidate) != item_class || RollPtr(candidate, 56) != scene ||
        !RollAlive(candidate) || RollInt(candidate, 92) != skill_type) { ok = false; break; }
    equipped = candidate;
  }
  if (!ok || !equipped) {
    AppendResponse("{\"ready\":false,\"dispatched\":false,\"reason\":\"%s\"}",
        healing ? "skill_not_equipped_or_unreadable" : "roll_not_equipped_or_unreadable");
    BridgeDetachThread(api, thread);
    return true;
  }
  int32_t config_id = static_cast<int32_t>(RollInt(equipped, 88));
  int64_t have_id = RollInt(equipped, 80, true);
  void* config = RollPtr(equipped, 96);
  int32_t group = static_cast<int32_t>(RollInt(config, 20));
  ok = ReadObjectClass(config) == config_class && RollInt(config, 16) == config_id &&
      RollInt(config, 56) == skill_type && group == first_id && have_id > 0;
  void* time_class = RollClass(&api, domain, "TimeHelper", "Sining");
  void* now_method = FindMethod(&api, time_class, "get_Now", 0);
  void* exception = nullptr;
  void* boxed = now_method ? api.runtime_invoke(now_method, nullptr, nullptr, &exception) : nullptr;
  int64_t now = boxed && !exception ? RollInt(boxed, 16, true) : -1;
  ok = ok && now > 1000000000000LL;
  int64_t remaining = 0;
  void* cd_class = RollClass(&api, domain, "MartialCDComponent", "Sining");
  void* cd = RollSceneComponent(scene, cd_class);
  void* array = nullptr;
  int32_t size = 0;
  ok = ok && cd && RollList(RollPtr(cd, 80), &array, &size);
  void* cd_item_class = RollClass(&api, domain, "MartialCDItem", "Sining");
  for (int32_t i = 0; ok && i < size; ++i) {
    void* item = RollPtr(array, 32 + i * 8);
    if (ReadObjectClass(item) != cd_item_class || RollPtr(item, 56) != scene) { ok = false; break; }
    if (RollInt(item, 80, true) == have_id) {
      int64_t expires = RollInt(item, 88, true);
      if (expires < 0) { ok = false; break; }
      if (expires - now > remaining) remaining = expires - now;
    }
  }
  if (healing) {
    const bool ready = ok && remaining <= 0;
    bool dispatched = false;
    const char* reason = !ok ? "skill_state_unreadable" : !ready ? "cooldown" : "target_unavailable";
    if (ready) {
      auto* selected = RollSceneComponent(scene, RollClass(&api, domain, "SelectTargetComponent", "Sining"));
      unsigned long long bits = 0;
      void* unit = nullptr;
      if (sscanf_s(g_shared->note, "%llu", &bits) == 1 && bits >= 0x10000 && bits < 0x0000800000000000ULL)
        unit = reinterpret_cast<void*>(static_cast<uintptr_t>(bits));
      int64_t target = 0;
      if (unit && unit != hero && unit == RollPtr(selected, 88) &&
          ReadObjectClass(unit) == unit_class && RollPtr(unit, 56) == scene && RollAlive(unit)) {
        __try {
          if (!*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(unit) + 127))
            target = RollInt(unit, 16, true);
        } __except (EXCEPTION_EXECUTE_HANDLER) { target = 0; }
      }
      if (target > 0) {
        void* play_class = RollClass(&api, domain, "PlaySkillHelper", "Sining");
        void* play = FindMethod(&api, play_class, "HeroPlaySkill", 5);
        reason = "handler_unavailable";
        if (play) {
          // 一气吞元功攻击选中的敌人，护盾是施放后的自身效果。
          void* args[] = {scene, &skill_type, &group, &target, nullptr};
          exception = nullptr;
          api.runtime_invoke(play, nullptr, args, &exception);
          dispatched = exception == nullptr;
          reason = dispatched ? "submitted" : "handler_rejected";
        }
      }
    }
    AppendResponse("{\"ready\":%s,\"dispatched\":%s,\"skill_id\":%d,\"cooldown_ms\":%lld,\"skill_cd_ms\":%lld,\"reason\":\"%s\"}",
        ready ? "true" : "false", dispatched ? "true" : "false", config_id, remaining,
        static_cast<long long>(RollInt(config, 64)), reason);
    BridgeDetachThread(api, thread);
    return true;
  }
  // 全局翻滚冷却的枚举值从客户端字面量读取，不能猜序号。
  using FieldStaticValue = void (*)(void*, void*);
  auto field_value = Resolve<FieldStaticValue>(GetModuleHandleW(L"GameAssembly.dll"), "il2cpp_field_static_get_value");
  void* names = RollClass(&api, domain, "CdName", "Sining");
  int32_t fangun = -1;
  void* iter = nullptr;
  while (field_value && names) {
    void* field = api.class_get_fields(names, &iter);
    if (!field) break;
    if (strcmp(api.field_get_name(field), "Fangun") == 0) { field_value(field, &fangun); break; }
  }
  void* global = RollSceneComponent(scene, RollClass(&api, domain, "CDComponent", "Sining"));
  ok = ok && fangun >= 0 && global && RollDictionary(RollPtr(global, 80), &entries, &count);
  void* cooldown_class = RollClass(&api, domain, "CoolDown", "Sining");
  for (int32_t i = 0; ok && i < count; ++i) {
    auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
    if (RollInt(entry, 0) < 0 || RollInt(entry, 8) != fangun) continue;
    void* item = RollPtr(entry, 16);
    int64_t expires = RollInt(item, 96, true);
    if (ReadObjectClass(item) != cooldown_class || RollPtr(item, 56) != scene || expires < 0) { ok = false; break; }
    if (expires - now > remaining) remaining = expires - now;
  }
  static ULONGLONG last_dispatch = 0;
  bool ready = ok && remaining <= 0 && (!last_dispatch || GetTickCount64() - last_dispatch >= 1200);
  bool dispatched = false;
  bool aligned = false;
  if (ready && g_shared->argument2 == 1) {
    unsigned long long manager_bits = 0;
    float dx = 0, dz = 0;
    ok = sscanf_s(g_shared->note, "%llu %f %f", &manager_bits, &dx, &dz) == 3 &&
        isfinite(dx) && isfinite(dz) && fabsf(dx * dx + dz * dz - 1.0f) < 0.01f;
    void* manager = reinterpret_cast<void*>(static_cast<uintptr_t>(manager_bits));
    void* manager_class = RollClass(&api, domain, "HeroMoveControlManager", "Sining");
    void* transform = ok && ReadObjectClass(manager) == manager_class ? RollPtr(manager, 24) : nullptr;
    void* forward_method = FindMethod(&api, ReadObjectClass(transform), "get_forward", 0);
    exception = nullptr;
    boxed = forward_method ? api.runtime_invoke(forward_method, transform, nullptr, &exception) : nullptr;
    if (boxed && !exception) {
      __try {
        auto* vector = reinterpret_cast<float*>(static_cast<uint8_t*>(boxed) + 16);
        float norm = sqrtf(vector[0] * vector[0] + vector[2] * vector[2]);
        aligned = norm > 0.1f && (vector[0] * dx + vector[2] * dz) / norm >= 0.995f;
      } __except (EXCEPTION_EXECUTE_HANDLER) { aligned = false; }
    }
    void* play_class = RollClass(&api, domain, "PlaySkillHelper", "Sining");
    void* play = FindMethod(&api, play_class, "HeroPlaySkill", 5);
    void* key_class = RollClass(&api, domain, "PcKeyMapDispatcher", "Sining");
    void* key_method = FindMethod(&api, key_class, "KeyCodeChangeState", 4);
    void* stop_method = FindMethod(&api, manager_class, "EndMove", 0);
    if (aligned && play && key_method && stop_method) {
      int32_t key = 104, state = 1;
      int64_t target = 0;
      void* key_args[] = {scene, &key, &state, nullptr};
      exception = nullptr;
      api.runtime_invoke(key_method, nullptr, key_args, &exception);
      if (!exception) { state = 2; api.runtime_invoke(key_method, nullptr, key_args, &exception); }
      if (!exception) api.runtime_invoke(stop_method, manager, nullptr, &exception);
      void* play_args[] = {scene, &skill_type, &group, &target, nullptr};
      if (!exception) {
        last_dispatch = GetTickCount64();
        api.runtime_invoke(play, nullptr, play_args, &exception);
        dispatched = exception == nullptr;
      }
    }
  }
  AppendResponse("{\"ready\":%s,\"dispatched\":%s,\"aligned\":%s,\"skill_id\":%d,\"cooldown_ms\":%lld}",
      ready ? "true" : "false", dispatched ? "true" : "false", aligned ? "true" : "false",
      config_id, remaining > 0 ? remaining : 0);
  BridgeDetachThread(api, thread);
  SetNote("roll query/dispatch complete; dispatch is not skill confirmation");
  return true;
}

// ListPool<T> 在客户端存在三种已验证排布（元素数组指针, 数量），
// 用元素对象类指针校验，避免把其它字段误当成物品数组。
static bool ReadDropItemArray(void* pool, void* item_class, void** items, int32_t* count) {
  if (!pool || !item_class || !items || !count) return false;
  static const size_t offsets[3][2] = {{16, 24}, {24, 32}, {32, 40}};
  bool have_empty = false;
  void* empty_array = nullptr;
  for (int layout = 0; layout < 3; ++layout) {
    void* array = RollPtr(pool, offsets[layout][0]);
    int32_t size = static_cast<int32_t>(RollInt(pool, offsets[layout][1]));
    if (!array) continue;
    int64_t capacity = RollInt(array, 24, true);
    if (size < 0 || capacity < size || capacity > 4096) continue;
    bool valid = true;
    for (int32_t index = 0; index < size; ++index) {
      void* item = RollPtr(array, 32 + static_cast<size_t>(index) * 8);
      if (ReadObjectClass(item) != item_class) { valid = false; break; }
    }
    if (!valid) continue;
    if (size > 0) {
      *items = array;
      *count = size;
      return true;
    }
    if (!have_empty) {
      have_empty = true;
      empty_array = array;
    }
  }
  if (have_empty) {
    *items = empty_array;
    *count = 0;
    return true;
  }
  return false;
}

// 直接调用游戏自身的拾取函数：F 键第一次只是打开拾取面板，第二次才真正拾取；
// 面板最终走 DropGroupComponentSystem.PickUpBox 发送拾取请求，这里直接调用它，
// 不再依赖快捷键状态或窗口焦点。
static bool InvokePickupDrop() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t scene_bits = static_cast<uint64_t>(g_shared->argument0);
  const int64_t unit_bits = g_shared->argument1;
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL ||
      unit_bits <= 0 || static_cast<uint64_t>(unit_bits) >= 0x0000800000000000ULL) {
    SetNote("pickup rejected: invalid scene/drop unit address");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("pickup unavailable: IL2CPP exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("pickup unavailable: thread attach failed");
    return false;
  }
  void* scene_class = RollClass(&api, domain, "Scene", "Sining");
  void* unit_class = RollClass(&api, domain, "Unit", "Sining");
  void* drop_group_class = RollClass(&api, domain, "UDropGroupDataComponent", "Sining");
  void* drop_box_class = RollClass(&api, domain, "DropBox", "Sining");
  void* drop_item_class = RollClass(&api, domain, "DropItem", "Sining");
  void* drop_message_class = RollClass(&api, domain, "DropMessage", "Sining");
  void* group_message_class = RollClass(&api, domain, "DropGroupMessage", "Sining");
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  void* unit = reinterpret_cast<void*>(static_cast<uintptr_t>(static_cast<uint64_t>(unit_bits)));
  bool valid = scene_class && unit_class && drop_group_class && drop_box_class &&
      drop_item_class && drop_message_class && group_message_class &&
      ReadObjectClass(scene) == scene_class && ReadObjectClass(unit) == unit_class;
  void* component = nullptr;
  void* hero = nullptr;
  int64_t hero_id = 0;
  if (valid) {
    hero = RollPtr(scene, 104);
    valid = hero && ReadObjectClass(hero) == unit_class;
    if (valid) hero_id = RollInt(hero, 16, true);
    void* entries = nullptr;
    int32_t entry_count = 0;
    if (valid && RollDictionary(RollPtr(unit, 64), &entries, &entry_count)) {
      for (int32_t index = 0; index < entry_count; ++index) {
        auto* entry = static_cast<uint8_t*>(entries) + 32 + index * 24;
        if (RollInt(entry, 0) < 0) continue;
        void* candidate = RollPtr(entry, 16);
        if (ReadObjectClass(candidate) != drop_group_class) continue;
        if (component) { component = nullptr; break; }
        component = candidate;
      }
    }
    valid = component != nullptr;
  }
  if (!valid) {
    BridgeDetachThread(api, thread);
    SetNote("pickup rejected: drop group component unavailable on target box");
    return false;
  }
  // H_C2M_PickUpDrop.DropUnitId 要的是场景掉落盒单位的 Unit.Id，
  // 不是 DropBox.Id；之前传 DropBox.Id 会被服务端判为宝箱已过期。
  void* drop_unit = RollPtr(component, 80);
  int64_t drop_unit_id = 0;
  if (drop_unit && ReadObjectClass(drop_unit) == unit_class) {
    drop_unit_id = RollInt(drop_unit, 16, true);
  }
  if (drop_unit_id <= 0) {
    BridgeDetachThread(api, thread);
    SetNote("pickup rejected: drop unit id unavailable");
    return false;
  }
  void* pick_item_method = FindMethod(&api, drop_message_class, "PickItem", 4);
  void* pick_box_method = FindMethod(&api, group_message_class, "PickUpBox", 4);
  if (!pick_item_method && !pick_box_method) {
    BridgeDetachThread(api, thread);
    SetNote("pickup failed: DropMessage.PickItem not found");
    return false;
  }
  const bool is_team = (RollInt(component, 104) & 0xFF) != 0;
  void* boxes_array = nullptr;
  int32_t box_count = 0;
  const bool boxes_ok = RollList(RollPtr(component, 112), &boxes_array, &box_count);
  int32_t total_items = 0, dispatched = 0, already_picked = 0, failed = 0;
  int64_t first_box_id = 0, first_item_id = 0;
  bool has_pickable = false;
  if (boxes_ok) {
    for (int32_t box_index = 0; box_index < box_count; ++box_index) {
      void* box = RollPtr(boxes_array, 32 + static_cast<size_t>(box_index) * 8);
      if (ReadObjectClass(box) != drop_box_class) continue;
      const int64_t owner_id = RollInt(box, 80, true);
      if (!is_team && hero_id > 0 && owner_id != hero_id) continue;
      int64_t box_id = RollInt(box, 16, true);
      if (first_box_id == 0) first_box_id = box_id;
      void* items_array = nullptr;
      int32_t item_count = 0;
      if (!ReadDropItemArray(RollPtr(box, 96), drop_item_class, &items_array, &item_count)) {
        continue;
      }
      for (int32_t item_index = 0; item_index < item_count; ++item_index) {
        void* item = RollPtr(items_array, 32 + static_cast<size_t>(item_index) * 8);
        if (ReadObjectClass(item) != drop_item_class) continue;
        ++total_items;
        if ((RollInt(item, 104) & 0xFF) != 0) {
          ++already_picked;
          continue;
        }
        int64_t item_id = RollInt(item, 16, true);
        if (item_id <= 0) { ++failed; continue; }
        if (first_item_id == 0) first_item_id = item_id;
        has_pickable = true;
      }
    }
  }
  if (has_pickable) {
    // 和界面「全部拾取」一致：只发一次 PickItem(DropUnitId, 0)。
    // 注意 IL2CPP runtime_invoke 的引用类型参数直接传对象指针；之前把
    // nullptr 的地址 (&callback) 传成 Action<bool>，服务端回包后在
    // 回调里当作非空委托调用，直接把游戏打崩。
    int64_t pick_item_id = 0;
    void* exception = nullptr;
    void* arguments[] = {scene, &drop_unit_id, &pick_item_id, nullptr};
    if (pick_item_method) {
      api.runtime_invoke(pick_item_method, nullptr, arguments, &exception);
    } else {
      api.runtime_invoke(pick_box_method, nullptr, arguments, &exception);
    }
    if (exception) ++failed; else ++dispatched;
  }
  BridgeDetachThread(api, thread);
  const char* method_name =
      pick_item_method ? "DropMessage.PickItem" : "DropGroupMessage.PickUpBox";
  AppendResponse(
      "{\"component\":\"0x%llX\",\"drop_unit_id\":%lld,\"hero_id\":%lld,\"is_team\":%s,"
      "\"boxes\":%d,\"first_box_id\":%lld,\"items\":%d,\"first_item_id\":%lld,"
      "\"dispatched\":%d,\"already_picked\":%d,\"failed\":%d,\"method\":\"%s\"}",
      static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(component)),
      static_cast<long long>(drop_unit_id), static_cast<long long>(hero_id),
      is_team ? "true" : "false", box_count, static_cast<long long>(first_box_id),
      total_items, static_cast<long long>(first_item_id), dispatched, already_picked,
      failed, method_name);
  if (!boxes_ok) {
    SetNote("pickup failed: drop boxes unreadable");
    return false;
  }
  if (box_count > 0 && total_items == 0) {
    SetNote("pickup failed: no drop items readable");
    return false;
  }
  if (failed > 0 && dispatched == 0) {
    SetNote("pickup failed: PickItem raised managed exception");
    return false;
  }
  char note[192] = {};
  snprintf(note, sizeof(note), "pickup dispatched=%d items=%d unit=%lld already=%d failed=%d",
           dispatched, total_items, static_cast<long long>(drop_unit_id),
           already_picked, failed);
  SetNote(note);
  return true;
}

static bool SetIdleAfterMeditationStop(Il2CppApi* api, void* domain, void* scene) {
  // Z normalizes the hero's animation before OpenSit. Only do that for the
  // run animation left over after stopping the old route, not for a skill or a hit.
  void* hero = RollPtr(scene, 104);
  void* unit_class = RollClass(api, domain, "Unit", "Sining");
  void* anim_class = RollClass(api, domain, "UAnimationComponent", "Sining");
  void* entries = nullptr;
  int32_t count = 0;
  if (!unit_class || ReadObjectClass(hero) != unit_class || !RollAlive(hero) || !anim_class ||
      !RollDictionary(RollPtr(hero, 64), &entries, &count)) return true;
  for (int32_t i = 0; i < count; ++i) {
    auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
    if (RollInt(entry, 0) < 0) continue;
    void* animation = RollPtr(entry, 16);
    if (ReadObjectClass(animation) != anim_class || RollPtr(animation, 40) != hero ||
        !RollAlive(animation)) continue;
    if (RollInt(animation, 208) != 2) return true;  // AnimTypeState.Run
    void* system = RollClass(api, domain, "UAnimationComponentSystem", "Sining");
    void* idle = FindMethod(api, system, "Idle", 3);
    if (!idle) return true;  // OpenSit still enforces its own animation check.
    bool force = true;
    void* exception = nullptr;
    void* args[] = {animation, nullptr, &force};
    api->runtime_invoke(idle, nullptr, args, &exception);
    return exception == nullptr;
  }
  return true;
}

static bool InvokeMeditate() {
  ClearResponse();
  const uint64_t scene_bits = static_cast<uint64_t>(g_shared->argument0);
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL) {
    SetNote("meditate: invalid scene");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) { SetNote("meditate: IL2CPP unavailable"); return false; }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) { SetNote("meditate: thread attach failed"); return false; }
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  void* scene_class = RollClass(&api, domain, "Scene", "Sining");
  void* sit_class = RollClass(&api, domain, "MartialSkillHelper", "Sining");
  void* sit = FindMethod(&api, sit_class, "OpenSit", 1);
  if (!scene_class || ReadObjectClass(scene) != scene_class || !RollAlive(scene) || !sit ||
      !api.method_get_param || !api.class_from_type ||
      api.class_from_type(api.method_get_param(sit, 0)) != scene_class) {
    BridgeDetachThread(api, thread);
    SetNote("meditate: scene or MartialSkillHelper.OpenSit unavailable");
    return false;
  }
  void* exception = nullptr;
  if (g_shared->note[0]) {
    unsigned long long manager_bits = 0;
    void* manager_class = RollClass(&api, domain, "HeroMoveControlManager", "Sining");
    void* end_move = FindMethod(&api, manager_class, "EndMove", 0);
    const bool parsed = sscanf_s(g_shared->note, "%llu", &manager_bits) == 1 &&
        manager_bits >= 0x10000 && manager_bits < 0x0000800000000000ULL;
    auto* manager = parsed ? reinterpret_cast<void*>(static_cast<uintptr_t>(manager_bits)) : nullptr;
    if (!manager || !end_move || ReadObjectClass(manager) != manager_class) {
      BridgeDetachThread(api, thread);
      SetNote("meditate: movement manager unavailable");
      return false;
    }
    if ((RollInt(manager, 16) & 0xff) != 0) {
      api.runtime_invoke(end_move, manager, nullptr, &exception);
      if (exception) {
        BridgeDetachThread(api, thread);
        SetNote("meditate: stop movement raised exception");
        return false;
      }
      if (!SetIdleAfterMeditationStop(&api, domain, scene)) {
        BridgeDetachThread(api, thread);
        SetNote("meditate: idle after stop raised exception");
        return false;
      }
    }
  }
  // Z and the game UI both use this entry; it retains the game's sit restrictions.
  void* args[] = {scene};
  api.runtime_invoke(sit, nullptr, args, &exception);
  BridgeDetachThread(api, thread);
  if (exception) { SetNote("meditate: OpenSit raised exception"); return false; }
  AppendResponse("{\"method\":\"Sining.MartialSkillHelper.OpenSit\"}");
  SetNote("meditate: OpenSit invoked");
  return true;
}

// This flag reflects animation state. Only the native skill request can
// start a real mount sprint and let the game apply its speed and cooldown.
static int ReadMountSprintState(void* component) {
  __try { return *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(component) + 96); }
  __except (EXCEPTION_EXECUTE_HANDLER) { return -1; }
}

// CdConfig calls this cooldown ZuoQiChong. Use its live entry and the
// same server-aligned clock as the skill checks; the active flag is not CD.
static bool ReadMountSprintCooldown(Il2CppApi* api, void* domain, void* scene,
                                    int64_t* remaining_ms) {
  using FieldStaticValue = void (*)(void*, void*);
  auto field_value = Resolve<FieldStaticValue>(GetModuleHandleW(L"GameAssembly.dll"),
                                               "il2cpp_field_static_get_value");
  void* names = RollClass(api, domain, "CdName", "Sining");
  int32_t sprint_cd = -1;
  void* iter = nullptr;
  while (field_value && names) {
    void* field = api->class_get_fields(names, &iter);
    if (!field) break;
    if (strcmp(api->field_get_name(field), "ZuoQiChong") == 0) {
      field_value(field, &sprint_cd);
      break;
    }
  }
  if (sprint_cd <= 0) return false;
  void* cd = RollSceneComponent(scene, RollClass(api, domain, "CDComponent", "Sining"));
  void* entries = nullptr;
  int32_t count = 0;
  if (!cd || !RollDictionary(RollPtr(cd, 80), &entries, &count)) return false;

  void* cooldown_class = RollClass(api, domain, "CoolDown", "Sining");
  void* now_method = FindMethod(api, RollClass(api, domain, "TimeHelper", "Sining"), "get_Now", 0);
  void* exception = nullptr;
  void* boxed = now_method ? api->runtime_invoke(now_method, nullptr, nullptr, &exception) : nullptr;
  const int64_t now = boxed && !exception ? RollInt(boxed, 16, true) : -1;
  if (!cooldown_class || now < 1000000000000LL) return false;

  int64_t expires = 0;
  bool found = false;
  __try {
    for (int32_t i = 0; i < count; ++i) {
      auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(entry) < 0 ||
          *reinterpret_cast<int32_t*>(entry + 8) != sprint_cd) continue;
      void* item = RollPtr(entry, 16);
      if (found || ReadObjectClass(item) != cooldown_class || !RollAlive(item) ||
          RollPtr(item, 56) != scene || RollInt(item, 80) != sprint_cd) return false;
      expires = RollInt(item, 96, true);
      if (expires != 0 && expires < 1000000000000LL) return false;
      found = true;
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
  *remaining_ms = expires > now ? expires - now : 0;
  return true;
}

static int32_t ReadRealMountConfig(Il2CppApi* api, void* hero, void* scene);
static bool ClearPreviewBeforeMountToggle(Il2CppApi* api, void* scene);

static bool InvokeMountSprint() {
  ClearResponse();
  if (!g_shared || !g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("mount sprint: game main thread unavailable"); return false;
  }
  const uint64_t bits = static_cast<uint64_t>(g_shared->argument0);
  if (bits < 0x10000 || bits >= 0x0000800000000000ULL || g_shared->argument2 != 1) {
    SetNote("mount sprint: invalid scene or request"); return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) { SetNote("mount sprint: IL2CPP unavailable"); return false; }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) { SetNote("mount sprint: thread attach failed"); return false; }
  auto* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(bits));
  void* scene_class = RollClass(&api, domain, "Scene", "Sining");
  void* unit_class = RollClass(&api, domain, "Unit", "Sining");
  void* mount_class = RollClass(&api, domain, "UMountControlComponent", "Sining");
  void* message = RollClass(&api, domain, "MountQiMessage", "Sining");
  void* release = message ? FindMethod(&api, message, "ZuoQiReleaseSkill", 2) : nullptr;
  void* hero = scene_class && ReadObjectClass(scene) == scene_class && RollAlive(scene)
      ? RollPtr(scene, 104) : nullptr;
  void* entries = nullptr;
  int32_t count = 0;
  void* component = nullptr;
  if (release && unit_class && mount_class && ReadObjectClass(hero) == unit_class && RollAlive(hero) &&
      RollPtr(hero, 56) == scene && RollDictionary(RollPtr(hero, 64), &entries, &count)) {
    for (int32_t i = 0; i < count; ++i) {
      auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (RollInt(entry, 0) < 0) continue;
      void* candidate = RollPtr(entry, 16);
      if (ReadObjectClass(candidate) != mount_class || !RollAlive(candidate) ||
          RollPtr(candidate, 56) != scene || RollPtr(candidate, 80) != hero) continue;
      if (component) { component = nullptr; break; }
      component = candidate;
    }
  }
  void* mount = component ? RollPtr(component, 88) : nullptr;
  const bool mounted = mount && ReadObjectClass(mount) == unit_class && RollAlive(mount);
  if (!release || !mounted || ReadRealMountConfig(&api, hero, scene) <= 0) {
    BridgeDetachThread(api, thread);
    SetNote("mount sprint: current mounted hero or skill entry unavailable"); return false;
  }
  const int before = ReadMountSprintState(component);
  if (before != 0 && before != 1) {
    BridgeDetachThread(api, thread);
    SetNote("mount sprint: current state unreadable"); return false;
  }
  int64_t remaining_ms = -1;
  const char* reason = "already_active";
  bool dispatched = false;
  void* exception = nullptr;
  if (!before) {
    if (!ReadMountSprintCooldown(&api, domain, scene, &remaining_ms)) {
      reason = "cooldown_unknown";
    } else if (remaining_ms > 0) {
      reason = "cooldown";
    } else {
      // Same call as the mount sprint button: scene and an optional callback.
      // Server-driven state/cooldown may arrive after this function returns.
      void* args[] = {scene, nullptr};
      api.runtime_invoke(release, nullptr, args, &exception);
      dispatched = exception == nullptr;
      reason = "requested";
    }
  }
  BridgeDetachThread(api, thread);
  if (exception) {
    SetNote("mount sprint: skill call raised exception"); return false;
  }
  AppendResponse("{\"method\":\"MountQiMessage.ZuoQiReleaseSkill\","
                 "\"active_before\":%s,\"dispatched\":%s,\"cooldown_ms\":%lld,\"reason\":\"%s\"}",
                 before ? "true" : "false", dispatched ? "true" : "false",
                 static_cast<long long>(remaining_ms), reason);
  SetNote(reason);
  return true;
}

static bool InvokePauseAutoAttack() {
  if (g_shared && g_shared->argument1 == 117005) return InvokeEquippedSkill(false);
  if (g_shared && g_shared->argument1 == 115101) return InvokeEquippedSkill(true);
  if (g_shared && g_shared->argument1 == 122) return InvokeMeditate();
  if (g_shared && g_shared->argument1 == 120) return InvokeMountSprint();
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t bits = static_cast<uint64_t>(g_shared->argument0);
  if (bits < 0x10000 || bits >= 0x0000800000000000ULL) {
    SetNote("pause auto attack rejected: invalid scene");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) { SetNote("pause auto attack: IL2CPP unavailable"); return false; }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) { SetNote("pause auto attack: thread attach failed"); return false; }
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(bits));
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* key_class = FindRuntimeClass(&api, domain, "PcKeyMapDispatcher", "Sining");
  bool valid = false;
  __try { valid = scene_class && *reinterpret_cast<void**>(scene) == scene_class; }
  __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  void* method = key_class ? FindMethod(&api, key_class, "KeyCodeChangeState", 4) : nullptr;
  if (!valid || !method) {
    BridgeDetachThread(api, thread);
    SetNote("pause auto attack: scene or key dispatcher unavailable");
    return false;
  }
  const int64_t requested_key = g_shared->argument1;
  if (requested_key != 0 && requested_key != 101 &&
      requested_key != 104 && requested_key != 102) {
    BridgeDetachThread(api, thread);
    SetNote("key dispatch rejected: unsupported key");
    return false;
  }
  int32_t key = 104;
  if (requested_key == 101) {
    if (!g_main_thread_id || GetCurrentThreadId() != g_main_thread_id ||
        !ClearPreviewBeforeMountToggle(&api, scene)) {
      BridgeDetachThread(api, thread);
      SetNote("mount toggle: cannot safely clear local preview"); return false;
    }
    key = 101;  // E 上下马
  }
  else if (requested_key == 102) key = 102;  // F 拾取掉落
  // 0/104 都走 H 翻滚/停自动攻击
  int32_t press = 1;
  int32_t exit = 2;
  void* exception = nullptr;
  void* args[] = {scene, &key, &press, nullptr};
  api.runtime_invoke(method, nullptr, args, &exception);
  bool ok = exception == nullptr;
  if (ok) {
    void* release_args[] = {scene, &key, &exit, nullptr};
    api.runtime_invoke(method, nullptr, release_args, &exception);
    ok = exception == nullptr;
  }
  BridgeDetachThread(api, thread);
  if (!ok) { SetNote("pause auto attack: handler raised exception"); return false; }
  AppendResponse("{\"method\":\"PcKeyMapDispatcher.KeyCodeChangeState\",\"key\":%d}", key);
  SetNote("pause auto attack dispatched");
  return true;
}

static bool InvokePathfind() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t path_bits = static_cast<uint64_t>(g_shared->argument0);
  const int64_t nav_bits = g_shared->argument1;
  const bool also_navigate = g_shared->argument2 != 0;
  if (path_bits < 0x10000 || path_bits >= 0x0000800000000000ULL ||
      nav_bits <= 0 || static_cast<uint64_t>(nav_bits) >= 0x0000800000000000ULL) {
    SetNote("pathfind rejected: invalid DPAStarPath/UNavAgentComponent address");
    return false;
  }
  char spec[192] = {};
  CopySharedNote(spec, sizeof(spec));
  float sx = 0.0f, sy = 0.0f, ex = 0.0f, ey = 0.0f;
  if (sscanf_s(spec, "%f,%f,%f,%f", &sx, &sy, &ex, &ey) != 4 ||
      !isfinite(sx) || !isfinite(sy) || !isfinite(ex) || !isfinite(ey)) {
    SetNote("pathfind rejected: invalid start/end coordinates");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("pathfind unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("pathfind unavailable: il2cpp thread attach failed");
    return false;
  }
  void* path_class = FindRuntimeClass(&api, domain, "DPAStarPath", "Sining");
  void* system_class = FindRuntimeClass(&api, domain, "DPAStarPathSystem", "Sining");
  void* nav_class = FindRuntimeClass(&api, domain, "UNavAgentComponent", "Sining");
  void* nav_system_class = FindRuntimeClass(&api, domain, "UNavAgentComponentSystem", "Sining");
  if (!path_class || !system_class || !nav_class || (also_navigate && !nav_system_class)) {
    BridgeDetachThread(api, thread);
    SetNote("pathfind unavailable: runtime classes not found");
    return false;
  }
  void* path_obj = reinterpret_cast<void*>(static_cast<uintptr_t>(path_bits));
  void* nav = reinterpret_cast<void*>(static_cast<uintptr_t>(nav_bits));
  bool valid = false;
  __try {
    valid = *reinterpret_cast<void**>(path_obj) == path_class &&
            *reinterpret_cast<void**>(nav) == nav_class;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    valid = false;
  }
  if (!valid) {
    BridgeDetachThread(api, thread);
    SetNote("pathfind rejected: class validation failed");
    return false;
  }
  // 复用导航组件里已构造好的 List<Vector2>，避免直接 new 泛型定义。
  void* live_list = nullptr;
  void* list_class = nullptr;
  void* array_class = nullptr;
  __try {
    live_list = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(nav) + 0x60);
    void* live_items = live_list
        ? *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(live_list) + 0x10) : nullptr;
    list_class = live_list ? *reinterpret_cast<void**>(live_list) : nullptr;
    array_class = live_items ? *reinterpret_cast<void**>(live_items) : nullptr;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    live_list = nullptr;
  }
  if (!live_list || !list_class || !array_class) {
    BridgeDetachThread(api, thread);
    SetNote("pathfind unavailable: live PathPositionList is not initialized");
    return false;
  }
  void* list = api.object_new(list_class);
  void* array = api.array_new_specific(array_class, 8);
  if (!list || !array) {
    BridgeDetachThread(api, thread);
    SetNote("pathfind unavailable: managed path allocation failed");
    return false;
  }
  __try {
    api.gc_wbarrier_set_field(list, reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(list) + 0x10), array);
    *reinterpret_cast<int32_t*>(reinterpret_cast<uint8_t*>(list) + 0x18) = 0;
    *reinterpret_cast<int32_t*>(reinterpret_cast<uint8_t*>(list) + 0x1C) = 0;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    BridgeDetachThread(api, thread);
    SetNote("pathfind unavailable: managed path initialization failed");
    return false;
  }
  // 优先 7 参数重载：第二个 List 是 Floyd 平滑后的“分段路径”，点更少。
  void* method = FindMethod(&api, system_class, "FindPath", 7);
  if (!method) method = FindMethod(&api, system_class, "FindPath", 6);
  if (!method) {
    BridgeDetachThread(api, thread);
    SetNote("pathfind unavailable: FindPath not found");
    return false;
  }
  const bool needs_floyd = api.method_get_param_count(method) == 7;
  void* floyd = nullptr;
  if (needs_floyd) {
    floyd = api.object_new(list_class);
    void* floyd_array = api.array_new_specific(array_class, 8);
    if (floyd && floyd_array) {
      __try {
        api.gc_wbarrier_set_field(floyd, reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(floyd) + 0x10), floyd_array);
        *reinterpret_cast<int32_t*>(reinterpret_cast<uint8_t*>(floyd) + 0x18) = 0;
        *reinterpret_cast<int32_t*>(reinterpret_cast<uint8_t*>(floyd) + 0x1C) = 0;
      } __except (EXCEPTION_EXECUTE_HANDLER) {
        floyd = nullptr;
      }
    }
  }
  void* arguments6[] = {path_obj, &sx, &sy, &ex, &ey, list};
  void* arguments7[] = {path_obj, &sx, &sy, &ex, &ey, list, floyd};
  void* exception = nullptr;
  api.runtime_invoke(method, nullptr, needs_floyd ? arguments7 : arguments6, &exception);
  if (exception) {
    BridgeDetachThread(api, thread);
    SetNote("DPAStarPathSystem.FindPath raised managed exception");
    return false;
  }
  void* items = nullptr;
  int32_t count = 0;
  __try {
    items = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(list) + 0x10);
    count = *reinterpret_cast<int32_t*>(reinterpret_cast<uint8_t*>(list) + 0x18);
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    items = nullptr;
    count = 0;
  }
  if (!items || count < 0) count = 0;
  if (count > 512) count = 512;
  void* floyd_items = nullptr;
  int32_t floyd_count = 0;
  if (floyd) {
    __try {
      floyd_items = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(floyd) + 0x10);
      floyd_count = *reinterpret_cast<int32_t*>(reinterpret_cast<uint8_t*>(floyd) + 0x18);
    } __except (EXCEPTION_EXECUTE_HANDLER) {
      floyd_items = nullptr;
      floyd_count = 0;
    }
  }
  if (!floyd_items || floyd_count < 0) floyd_count = 0;
  if (floyd_count > 512) floyd_count = 512;
  // Floyd 列表可能是反序（终点->起点）。只有确认它是起点->终点时才用于导航。
  void* nav_list = list;
  if (floyd_count >= 1) {
    float fx0 = 0.0f, fy0 = 0.0f, fx1 = 0.0f, fy1 = 0.0f;
    __try {
      fx0 = *reinterpret_cast<float*>(reinterpret_cast<uint8_t*>(floyd_items) + 0x20);
      fy0 = *reinterpret_cast<float*>(reinterpret_cast<uint8_t*>(floyd_items) + 0x24);
      const int32_t last = floyd_count - 1;
      fx1 = *reinterpret_cast<float*>(reinterpret_cast<uint8_t*>(floyd_items) + 0x20 + last * 8);
      fy1 = *reinterpret_cast<float*>(reinterpret_cast<uint8_t*>(floyd_items) + 0x20 + last * 8 + 4);
    } __except (EXCEPTION_EXECUTE_HANDLER) {
      fx0 = fy0 = fx1 = fy1 = 0.0f;
    }
    const float d0 = sqrtf((fx0 - sx) * (fx0 - sx) + (fy0 - sy) * (fy0 - sy));
    const float d1 = sqrtf((fx1 - sx) * (fx1 - sx) + (fy1 - sy) * (fy1 - sy));
    if (d0 <= d1) nav_list = floyd;
  }
  bool navigated = false;
  if (also_navigate && nav_system_class) {
    if (void* nav_method = FindMethod(&api, nav_system_class, "NavToTargetPosition", 3)) {
      void* nav_arguments[] = {nav, nav_list, nullptr};
      void* nav_exception = nullptr;
      api.runtime_invoke(nav_method, nullptr, nav_arguments, &nav_exception);
      navigated = nav_exception == nullptr;
    }
  }
  AppendResponse("{\"count\":%d,\"floyd_count\":%d,\"navigate\":%s,\"points\":[",
                 count, floyd_count, navigated ? "true" : "false");
  for (int32_t index = 0; index < count; ++index) {
    float px = 0.0f, py = 0.0f;
    __try {
      px = *reinterpret_cast<float*>(reinterpret_cast<uint8_t*>(items) + 0x20 + index * 8);
      py = *reinterpret_cast<float*>(reinterpret_cast<uint8_t*>(items) + 0x20 + index * 8 + 4);
    } __except (EXCEPTION_EXECUTE_HANDLER) {
      px = 0.0f;
      py = 0.0f;
    }
    AppendResponse("%s[%.2f,%.2f]", index ? "," : "", px, py);
  }
  AppendResponse("],\"floyd\":[");
  for (int32_t index = 0; index < floyd_count; ++index) {
    float px = 0.0f, py = 0.0f;
    __try {
      px = *reinterpret_cast<float*>(reinterpret_cast<uint8_t*>(floyd_items) + 0x20 + index * 8);
      py = *reinterpret_cast<float*>(reinterpret_cast<uint8_t*>(floyd_items) + 0x20 + index * 8 + 4);
    } __except (EXCEPTION_EXECUTE_HANDLER) {
      px = 0.0f;
      py = 0.0f;
    }
    AppendResponse("%s[%.2f,%.2f]", index ? "," : "", px, py);
  }
  AppendResponse("],\"method\":\"Sining.DPAStarPathSystem.FindPath\"}");
  BridgeDetachThread(api, thread);
  SetNote("DPAStarPathSystem.FindPath dispatched");
  return true;
}

// ── 当前战斗形态（近战/远程）查询 ─────────────────────────────────────

static bool InvokeCombatMode() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t scene_bits = static_cast<uint64_t>(g_shared->argument0);
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL) {
    SetNote("combat mode rejected: invalid Scene address");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("combat mode unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("combat mode unavailable: il2cpp thread attach failed");
    return false;
  }
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* helper_class = FindRuntimeClass(&api, domain, "AttackTargetPriorityHelper", "Sining");
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  bool valid = false;
  __try { valid = scene_class && helper_class && *reinterpret_cast<void**>(scene) == scene_class; }
  __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  if (!valid) {
    BridgeDetachThread(api, thread);
    SetNote("combat mode rejected: class validation failed");
    return false;
  }
  bool queried = false;
  bool melee = false;
  int32_t combat_mode = -1;
  if (void* method = FindMethod(&api, helper_class, "IsMeleeMode", 1)) {
    void* arguments[] = {scene};
    void* exception = nullptr;
    void* result = api.runtime_invoke(method, nullptr, arguments, &exception);
    if (!exception && result) {
      __try {
        melee = *reinterpret_cast<uint8_t*>(reinterpret_cast<uint8_t*>(result) + 0x10) != 0;
        queried = true;
      } __except (EXCEPTION_EXECUTE_HANDLER) {
        queried = false;
      }
    }
  }
  if (void* method = FindMethod(&api, helper_class, "GetCombatMode", 1)) {
    void* arguments[] = {scene};
    void* exception = nullptr;
    void* result = api.runtime_invoke(method, nullptr, arguments, &exception);
    if (!exception && result) {
      __try {
        combat_mode = *reinterpret_cast<int32_t*>(reinterpret_cast<uint8_t*>(result) + 0x10);
        queried = true;
      } __except (EXCEPTION_EXECUTE_HANDLER) {
      }
    }
  }
  if (!queried) {
    BridgeDetachThread(api, thread);
    SetNote("combat mode unavailable: methods not found or raised");
    return false;
  }
  AppendResponse("{\"melee\":%s,\"combat_mode\":%d,\"method\":\"Sining.AttackTargetPriorityHelper.IsMeleeMode\"}",
                 melee ? "true" : "false", combat_mode);
  BridgeDetachThread(api, thread);
  SetNote("combat mode queried");
  return true;
}

static bool IsPrimitiveTypeName(const char* name) {
  if (!name || !*name) return true;
  static const char* kPrimitives[] = {
      "System.Int32", "System.UInt32", "System.Int16", "System.UInt16",
      "System.Int64", "System.UInt64", "System.Byte", "System.SByte",
      "System.Single", "System.Double", "System.Boolean", "System.Char",
      "System.Decimal", "System.DateTime", "System.TimeSpan",
      "UnityEngine.Vector2", "UnityEngine.Vector3", "UnityEngine.Vector4",
      "UnityEngine.Quaternion", "UnityEngine.Color", "UnityEngine.Rect",
  };
  for (const char* item : kPrimitives) {
    if (strcmp(name, item) == 0) return true;
  }
  return false;
}

static bool IsStaticField(Il2CppApi* api, void* field) {
  if (!api || !api->field_get_flags || !field) return false;
  __try {
    return (api->field_get_flags(field) & FIELD_ATTRIBUTE_STATIC) != 0;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return false;
  }
}

static const char* FieldTypeName(Il2CppApi* api, void* field) {
  if (!api || !api->field_get_type || !api->type_get_name || !field) return "";
  const void* type = nullptr;
  __try {
    type = api->field_get_type(field);
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return "";
  }
  return type ? api->type_get_name(type) : "";
}

static void* ReadStaticReference(Il2CppApi* api, void* klass, void* field) {
  if (!api || !api->class_get_static_field_data || !klass || !field) return nullptr;
  void* data = nullptr;
  __try {
    data = api->class_get_static_field_data(klass);
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return nullptr;
  }
  if (!data) return nullptr;
  const int32_t offset = api->field_get_offset(field);
  if (offset < 0 || offset > 0x100000) return nullptr;
  __try {
    return *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(data) + offset);
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return nullptr;
  }
}

static void AppendDiag(std::string* diag, const char* label, const char* field,
                       const char* type, const char* value_class) {
  if (!diag) return;
  if (diag->size() > 900) return;
  *diag += label ? label : "";
  *diag += field ? field : "";
  *diag += ":";
  *diag += type ? type : "";
  if (value_class && *value_class) {
    *diag += "=>";
    *diag += value_class;
  }
  *diag += ";";
}

static void* FindInManagedList(Il2CppApi* api, void* list, void* target_class,
                               std::string* diag, const char* label) {
  if (!list || !target_class) return nullptr;
  void* items = nullptr;
  int32_t size = 0;
  __try {
    items = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(list) + 0x10);
    size = *reinterpret_cast<int32_t*>(reinterpret_cast<uint8_t*>(list) + 0x18);
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return nullptr;
  }
  if (!items || size <= 0 || size > 1024) return nullptr;
  for (int32_t index = 0; index < size; ++index) {
    void* element = nullptr;
    __try {
      element = *reinterpret_cast<void**>(
          reinterpret_cast<uint8_t*>(items) + 0x20 + index * sizeof(void*));
    } __except (EXCEPTION_EXECUTE_HANDLER) {
      break;
    }
    if (!element) continue;
    if (ReadObjectClass(element) == target_class) return element;
  }
  AppendDiag(diag, label, "list", "list", "");
  return nullptr;
}

static void* FindInObjectFields(Il2CppApi* api, void* object, void* target_class,
                                std::string* diag, const char* label) {
  if (!object || !target_class) return nullptr;
  void* klass = ReadObjectClass(object);
  for (void* current = klass; current; current = api->class_get_parent(current)) {
    void* iterator = nullptr;
    while (void* field = api->class_get_fields(current, &iterator)) {
      if (IsStaticField(api, field)) continue;
      const char* name = api->field_get_name(field);
      const char* type = FieldTypeName(api, field);
      if (IsPrimitiveTypeName(type)) continue;
      const int32_t offset = api->field_get_offset(field);
      if (offset < 0 || offset > 0x10000) continue;
      void* value = nullptr;
      __try {
        value = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(object) + offset);
      } __except (EXCEPTION_EXECUTE_HANDLER) {
        continue;
      }
      if (!value) continue;
      if (ReadObjectClass(value) == target_class) return value;
      const char* value_class = SafeClassName(api, value);
      AppendDiag(diag, label, name, type, value_class);
      if (type && (strstr(type, "List`1") || strstr(type, "ICollection") ||
                   strstr(type, "IList"))) {
        if (void* found = FindInManagedList(api, value, target_class, diag, name)) {
          return found;
        }
      }
    }
  }
  return nullptr;
}

static void* FindInClassStatics(Il2CppApi* api, void* klass, void* target_class) {
  if (!klass || !target_class) return nullptr;
  for (void* current = klass; current; current = api->class_get_parent(current)) {
    void* iterator = nullptr;
    while (void* field = api->class_get_fields(current, &iterator)) {
      if (!IsStaticField(api, field)) continue;
      const char* type = FieldTypeName(api, field);
      if (IsPrimitiveTypeName(type)) continue;
      void* value = ReadStaticReference(api, current, field);
      if (value && ReadObjectClass(value) == target_class) return value;
    }
  }
  return nullptr;
}

static void* FindInstanceAcrossDomain(Il2CppApi* api, void* domain, void* target_class,
                                      std::string* diag) {
  if (!api || !domain || !target_class) return nullptr;
  size_t assembly_count = 0;
  const void** assemblies = api->domain_get_assemblies(domain, &assembly_count);
  if (!assemblies) return nullptr;
  for (size_t a = 0; a < assembly_count; ++a) {
    void* image = api->assembly_get_image(assemblies[a]);
    if (!image) continue;
    const size_t class_count = api->image_get_class_count(image);
    for (size_t c = 0; c < class_count; ++c) {
      void* klass = api->image_get_class(image, c);
      if (!klass) continue;
      const char* name = api->class_get_name(klass);
      if (!name) continue;
      if (!strstr(name, "Module") && !strstr(name, "Scene") &&
          !strstr(name, "GameApp") && !strstr(name, "Manager")) {
        continue;
      }
      if (void* found = FindInClassStatics(api, klass, target_class)) return found;
    }
  }
  AppendDiag(diag, "domain", "statics", "", "not-found");
  return nullptr;
}

static void* GetGameAppInstance(Il2CppApi* api) {
  void* klass = FindClassByName(api, nullptr, "Sining", "GameApp");
  if (!klass) return nullptr;
  void* method = FindMethod(api, klass, "get_Instance", 0);
  if (!method) return nullptr;
  void* exception = nullptr;
  void* app = nullptr;
  __try {
    app = api->runtime_invoke(method, nullptr, nullptr, &exception);
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return nullptr;
  }
  return exception ? nullptr : app;
}

static void* DiscoverManager(Il2CppApi* api, void* domain, void* candidate_class,
                             std::string* diag) {
  if (!candidate_class) return nullptr;
  if (void* found = FindInClassStatics(api, candidate_class, candidate_class)) {
    return found;
  }
  void* game_app = GetGameAppInstance(api);
  if (game_app) {
    AppendDiag(diag, "GameApp", "", "instance", SafeClassName(api, game_app));
    if (void* found = FindInObjectFields(api, game_app, candidate_class, diag, "app.")) {
      return found;
    }
  }
  return FindInstanceAcrossDomain(api, domain, candidate_class, diag);
}

static bool InvokeManagedGuarded(Il2CppApi* api, void* method, void* instance,
                                 void** arguments, void** exception) {
  if (!api || !api->runtime_invoke) return false;
  __try {
    api->runtime_invoke(method, instance, arguments, exception);
    return true;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return false;
  }
}

// 进门复用客户端的“点击单位 -> 门对话 -> 进入按钮”路径。
// 只接受刚对话的同一扇门；不调用实验性的本地 LoadScene。
static uint64_t g_dungeon_dialog_unit = 0;
static uint64_t g_dungeon_dialog_scene = 0;
static ULONGLONG g_dungeon_dialog_at = 0;
static bool g_treasure_waiting = false;

static void* DoorInvoke(Il2CppApi* api, void* method, void* instance,
                        void** args, bool* ok) {
  if (!method || !*ok) { *ok = false; return nullptr; }
  void* exception = nullptr;
  void* result = nullptr;
  __try {
    result = api->runtime_invoke(method, instance, args, &exception);
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    *ok = false;
  }
  if (exception) *ok = false;
  return result;
}

static bool DoorBool(void* boxed) {
  __try { return boxed && *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(boxed) + 16); }
  __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
}

// ── 登录 / 公告 / 选角 UI 控制 ───────────────────────────────────────────
// Current UI layout is tied to the 2026121601 client. These commands are gated by
// bridge build ID so stale DLLs cannot interpret a changed component layout.
static bool ReadManagedStringLayout(void* managed_string, int32_t* length,
                                    const wchar_t** chars) {
  __try {
    *length = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(managed_string) + 16);
    *chars = reinterpret_cast<const wchar_t*>(static_cast<uint8_t*>(managed_string) + 20);
    return true;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return false;
  }
}

static std::string ReadManagedUtf8(void* managed_string, size_t max_chars = 4096) {
  if (!managed_string) return {};
  int32_t length = 0;
  const wchar_t* chars = nullptr;
  if (!ReadManagedStringLayout(managed_string, &length, &chars)) return {};
  if (length <= 0 || !chars) return {};
  const int32_t limited = static_cast<int32_t>(
      static_cast<size_t>(length) < max_chars ? static_cast<size_t>(length) : max_chars);
  const int needed = WideCharToMultiByte(CP_UTF8, 0, chars, limited, nullptr, 0, nullptr, nullptr);
  if (needed <= 0) return {};
  std::string output(static_cast<size_t>(needed), '\0');
  if (!WideCharToMultiByte(CP_UTF8, 0, chars, limited, &output[0], needed, nullptr, nullptr)) {
    return {};
  }
  return output;
}

static bool ReadPointerField(void* object, size_t offset, void** value) {
  if (!object || !value) return false;
  __try {
    *value = *reinterpret_cast<void**>(static_cast<uint8_t*>(object) + offset);
    return true;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    *value = nullptr;
    return false;
  }
}

static bool ReadPointerArrayValue(void** values, int32_t index, void** value) {
  if (!values || index < 0 || !value) return false;
  __try {
    *value = values[index];
    return true;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    *value = nullptr;
    return false;
  }
}

static void AppendJsonEscaped(std::string* output, const std::string& value) {
  if (!output) return;
  for (unsigned char ch : value) {
    switch (ch) {
      case '"': output->append("\\\""); break;
      case '\\': output->append("\\\\"); break;
      case '\b': output->append("\\b"); break;
      case '\f': output->append("\\f"); break;
      case '\n': output->append("\\n"); break;
      case '\r': output->append("\\r"); break;
      case '\t': output->append("\\t"); break;
      default:
        if (ch < 0x20) {
          char escaped[8] = {};
          sprintf_s(escaped, sizeof(escaped), "\\u%04X", static_cast<unsigned>(ch));
          output->append(escaped);
        } else {
          output->push_back(static_cast<char>(ch));
        }
    }
  }
}

static std::string StripFairyMarkup(const std::string& value) {
  std::string output;
  output.reserve(value.size());
  for (size_t index = 0; index < value.size();) {
    if (value[index] == '[') {
      const size_t close = value.find(']', index + 1);
      if (close != std::string::npos) {
        index = close + 1;
        continue;
      }
    }
    output.push_back(value[index++]);
  }
  return output;
}

static bool UINodeLive(Il2CppApi* api, void* node, bool* ok) {
  if (!api || !node || !ok || !*ok) return false;
  void* klass = ReadObjectClass(node);
  void* visible_method = FindMethod(api, klass, "get_visible", 0);
  if (visible_method && !DoorBool(DoorInvoke(api, visible_method, node, nullptr, ok))) return false;
  void* stage_method = FindMethod(api, klass, "get_onStage", 0);
  if (stage_method && !DoorBool(DoorInvoke(api, stage_method, node, nullptr, ok))) return false;
  return *ok;
}

static void* GetUISceneByName(Il2CppApi* api, void* domain, const char* scene_name,
                              void** ui_root, bool* ok) {
  if (ui_root) *ui_root = nullptr;
  if (!api || !domain || !scene_name || !ok || !*ok || !api->string_new) return nullptr;
  void* ui_class = FindRuntimeClass(api, domain, "UIComponent", "Sining");
  void* instance = ui_class
      ? DoorInvoke(api, FindMethod(api, ui_class, "get_Instance", 0), nullptr, nullptr, ok)
      : nullptr;
  void* name = instance ? api->string_new(scene_name) : nullptr;
  void* lookup = instance ? FindMethod(api, ui_class, "GetUISceneByName", 1) : nullptr;
  void* args[] = {name};
  void* scene = lookup ? DoorInvoke(api, lookup, instance, args, ok) : nullptr;
  if (!*ok || !scene) return nullptr;
  void* root = DoorInvoke(api, FindMethod(api, ReadObjectClass(scene), "GetUIRoot", 0),
                          scene, nullptr, ok);
  if (!*ok || !root || !UINodeLive(api, root, ok)) return nullptr;
  if (ui_root) *ui_root = root;
  return scene;
}

static std::string ReadUIText(Il2CppApi* api, void* text_node, bool* ok) {
  if (!api || !text_node || !ok || !*ok) return {};
  void* text = DoorInvoke(api, FindMethod(api, ReadObjectClass(text_node), "get_text", 0),
                          text_node, nullptr, ok);
  return *ok ? ReadManagedUtf8(text) : std::string();
}

struct UIRoleRow {
  void* object = nullptr;
  int64_t role_id = 0;
  int32_t sex = 0;
  int32_t vitality = 0;
  int32_t realm = 0;
  int32_t icon = 0;
  int32_t icon_frame = 0;
  bool to_be_delete = false;
  std::string name;
};

struct RawUIRoleRow {
  void* name_string = nullptr;
  int64_t role_id = 0;
  int32_t sex = 0;
  int32_t vitality = 0;
  int32_t realm = 0;
  int32_t icon = 0;
  int32_t icon_frame = 0;
  bool to_be_delete = false;
};

struct UIRoleSnapshot {
  std::vector<UIRoleRow> roles;
  std::vector<void*> role_items;
  void* selected = nullptr;
  size_t selected_index = static_cast<size_t>(-1);
};

static bool ReadManagedList(Il2CppApi* api, void* list, void*** values,
                            int32_t* count, void* expected_class) {
  if (!api || !list || !values || !count) return false;
  __try {
    void* items = *reinterpret_cast<void**>(static_cast<uint8_t*>(list) + 16);
    const int32_t size = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(list) + 24);
    if (!items || size < 0 || size > 64) return false;
    if (expected_class && ReadObjectClass(list) != expected_class) return false;
    *values = reinterpret_cast<void**>(static_cast<uint8_t*>(items) + 32);
    *count = size;
    return true;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return false;
  }
}

static bool ReadRawRoleRow(void* role, void* role_class, RawUIRoleRow* row) {
  if (!role || !role_class || !row) return false;
  __try {
    if (ReadObjectClass(role) != role_class) return false;
    row->role_id = *reinterpret_cast<int64_t*>(static_cast<uint8_t*>(role) + 16);
    row->name_string = *reinterpret_cast<void**>(static_cast<uint8_t*>(role) + 80);
    row->sex = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(role) + 88);
    row->vitality = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(role) + 92);
    row->realm = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(role) + 96);
    row->icon = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(role) + 100);
    row->icon_frame = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(role) + 104);
    row->to_be_delete = *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(role) + 108) != 0;
    return true;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return false;
  }
}

static void AddRoleButtonCandidate(std::vector<void*>* buttons,
                                   void* button, void* item_class) {
  if (!buttons || !button || !item_class) return;
  if (ReadObjectClass(button) != item_class) return;
  for (void* existing : *buttons) {
    if (existing == button) return;
  }
  buttons->push_back(button);
}

static bool ResolveRoleButtons(Il2CppApi* api, void* domain, void* scene,
                               void* item_list, void* item_class,
                               std::vector<void*>* buttons) {
  if (!api || !domain || !scene || !item_class || !buttons) return false;
  // The live scene exposes three fixed FairyGUI buttons on
  // UI_SelectRole_Main. Use those buttons as the primary source so selection
  // never depends on the ItemRoles list having been populated yet.
  void* root_class = FindRuntimeClass(api, domain, "UI_SelectRole_Main", "z_UISelectRole");
  void* root = nullptr;
  if (root_class && ReadPointerField(scene, 144, &root) && root &&
      ReadObjectClass(root) == root_class) {
    const size_t offsets[] = {664, 672, 680};
    for (size_t offset : offsets) {
      void* button = nullptr;
      if (ReadPointerField(root, offset, &button)) {
        AddRoleButtonCandidate(buttons, button, item_class);
      }
    }
  }

  // Retain ItemRoles as a secondary source for a future client build that
  // starts populating the list. Duplicates are ignored above.
  void** item_values = nullptr;
  int32_t item_count = 0;
  if (item_list && ReadManagedList(api, item_list, &item_values, &item_count, nullptr)) {
    for (int32_t index = 0; index < item_count; ++index) {
      void* button = nullptr;
      if (ReadPointerArrayValue(item_values, index, &button)) {
        AddRoleButtonCandidate(buttons, button, item_class);
      }
    }
  }
  return true;
}

static bool ReadRoleSnapshot(Il2CppApi* api, void* domain, void* scene,
                             UIRoleSnapshot* snapshot) {
  if (!api || !domain || !scene || !snapshot) return false;
  void* role_class = FindRuntimeClass(api, domain, "GameRoleItem", "Sining");
  void* item_class = FindRuntimeClass(api, domain, "UI_create_role_item", "z_UISelectRole");
  if (!role_class) return false;
  void* role_list = nullptr;
  void* item_list = nullptr;
  if (!ReadPointerField(scene, 160, &role_list) ||
      !ReadPointerField(scene, 152, &item_list) ||
      !ReadPointerField(scene, 168, &snapshot->selected)) return false;
  void** role_values = nullptr;
  int32_t role_count = 0;
  if (!ReadManagedList(api, role_list, &role_values, &role_count, nullptr)) return false;
  std::vector<void*> buttons;
  ResolveRoleButtons(api, domain, scene, item_list, item_class, &buttons);
  snapshot->roles.reserve(static_cast<size_t>(role_count));
  snapshot->role_items.reserve(static_cast<size_t>(role_count));
  for (int32_t index = 0; index < role_count; ++index) {
    void* role = nullptr;
    UIRoleRow row;
    if (!ReadPointerArrayValue(role_values, index, &role)) continue;
    RawUIRoleRow raw;
    if (!ReadRawRoleRow(role, role_class, &raw)) continue;
    row.object = role;
    row.role_id = raw.role_id;
    row.name = ReadManagedUtf8(raw.name_string);
    row.sex = raw.sex;
    row.vitality = raw.vitality;
    row.realm = raw.realm;
    row.icon = raw.icon;
    row.icon_frame = raw.icon_frame;
    row.to_be_delete = raw.to_be_delete;
    if (role == snapshot->selected) snapshot->selected_index = snapshot->roles.size();
    snapshot->roles.push_back(std::move(row));
    snapshot->role_items.push_back(nullptr);
  }

  // Prefer the exact GameRoleItem reference stored in the button's data
  // field. This keeps the mapping correct if a future UI reorders the slots.
  std::vector<bool> used(buttons.size(), false);
  for (size_t role_index = 0; role_index < snapshot->roles.size(); ++role_index) {
    for (size_t button_index = 0; button_index < buttons.size(); ++button_index) {
      if (used[button_index]) continue;
      void* data = nullptr;
      if (ReadPointerField(buttons[button_index], 40, &data) &&
          data == snapshot->roles[role_index].object) {
        snapshot->role_items[role_index] = buttons[button_index];
        used[button_index] = true;
        break;
      }
    }
  }
  // The live client assigns visible buttons to CurrentShowRole in display
  // order. Use that order for any remaining rows whose data is not a direct
  // role reference (or when the client rebuilds the button without assigning
  // GObject.data).
  size_t next_button = 0;
  for (size_t role_index = 0; role_index < snapshot->roles.size(); ++role_index) {
    if (snapshot->role_items[role_index]) continue;
    while (next_button < buttons.size() && used[next_button]) ++next_button;
    if (next_button < buttons.size()) {
      snapshot->role_items[role_index] = buttons[next_button];
      used[next_button] = true;
    }
  }
  return true;
}

static const char* DetectUIStage(Il2CppApi* api, void* domain, void** notice_scene,
                                 void** role_scene, bool* ok) {
  if (notice_scene) *notice_scene = nullptr;
  if (role_scene) *role_scene = nullptr;
  void* notice = GetUISceneByName(api, domain, "UIGameNoticeScene", nullptr, ok);
  if (*ok && notice) {
    if (notice_scene) *notice_scene = notice;
    return "notice";
  }
  void* roles = GetUISceneByName(api, domain, "UISelectRoleScene", nullptr, ok);
  if (*ok && roles) {
    if (role_scene) *role_scene = roles;
    return "role_select";
  }
  void* login = GetUISceneByName(api, domain, "UILoginGameSceneByUserName", nullptr, ok);
  if (*ok && login) return "login";
  void* server = GetUISceneByName(api, domain, "UISelectGameServerScene", nullptr, ok);
  if (*ok && server) return "server_select";
  // UILoginMainScene hosts both the illustrated title page (注册/登录) and
  // the post-login server list (区服/开始游戏) in one root component. Read
  // which exclusive button is live instead of guessing from the scene name.
  void* main_root = nullptr;
  void* title = GetUISceneByName(api, domain, "UILoginMainScene", &main_root, ok);
  if (*ok && title && main_root) {
    void* login_button = nullptr;
    void* start_button = nullptr;
    if (ReadPointerField(main_root, 640, &login_button) &&
        ReadPointerField(main_root, 696, &start_button)) {
      const bool login_live = UINodeLive(api, login_button, ok);
      const bool start_live = *ok && UINodeLive(api, start_button, ok);
      if (login_live) return "title";
      if (start_live) return "server_select";
    }
  }
  // UI scenes above are absent on the title screen and during normal gameplay.
  // GameApp.IsEnterMainGame is a static bool, so reading it through an
  // instance offset always returned false even in the live game scene.
  void* app_class = FindRuntimeClass(api, domain, "GameApp", "Sining");
  void* enter_getter = app_class ? FindMethod(api, app_class, "get_IsEnterMainGame", 0) : nullptr;
  if (enter_getter) {
    void* boxed = DoorInvoke(api, enter_getter, nullptr, nullptr, ok);
    if (*ok && DoorBool(boxed)) return "game";
  }
  return "loading";
}

static bool InvokeUIState() {
  ClearResponse();
  if (!g_shared || !g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("ui state rejected: game main thread unavailable");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("ui state unavailable: il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("ui state unavailable: il2cpp thread attach failed");
    return false;
  }
  bool ok = true;
  void* notice_scene = nullptr;
  void* role_scene = nullptr;
  const char* stage = DetectUIStage(&api, domain, &notice_scene, &role_scene, &ok);
  std::string notice_title;
  std::string notice_time;
  if (notice_scene) {
    void* title_node = nullptr;
    void* time_node = nullptr;
    ok = ReadPointerField(notice_scene, 176, &title_node) &&
         ReadPointerField(notice_scene, 160, &time_node);
    if (ok) notice_title = StripFairyMarkup(ReadUIText(&api, title_node, &ok));
    if (ok) notice_time = StripFairyMarkup(ReadUIText(&api, time_node, &ok));
  }
  UIRoleSnapshot roles;
  if (ok && role_scene && !ReadRoleSnapshot(&api, domain, role_scene, &roles)) ok = false;
  if (!ok) {
    BridgeDetachThread(api, thread);
    SetNote("ui state: FairyGUI scene became unstable");
    return false;
  }

  std::string title_json;
  std::string time_json;
  std::string selected_json;
  AppendJsonEscaped(&title_json, notice_title);
  AppendJsonEscaped(&time_json, notice_time);
  if (roles.selected_index < roles.roles.size()) {
    AppendJsonEscaped(&selected_json, roles.roles[roles.selected_index].name);
  }
  AppendResponse("{\"stage\":\"%s\",\"notice_title\":\"%s\","
                 "\"notice_time\":\"%s\",\"selected_role\":\"%s\",\"roles\":[",
                 stage, title_json.c_str(), time_json.c_str(), selected_json.c_str());
  for (size_t index = 0; index < roles.roles.size(); ++index) {
    const auto& row = roles.roles[index];
    std::string name_json;
    AppendJsonEscaped(&name_json, row.name);
    AppendResponse("%s{\"index\":%zu,\"role_id\":%lld,\"name\":\"%s\","
                   "\"sex\":%d,\"vitality\":%d,\"realm\":%d,\"icon\":%d,"
                   "\"icon_frame\":%d,\"to_be_delete\":%s,\"selected\":%s}",
                   index ? "," : "", index, static_cast<long long>(row.role_id),
                   name_json.c_str(), row.sex, row.vitality, row.realm, row.icon,
                   row.icon_frame, row.to_be_delete ? "true" : "false",
                   roles.selected_index == index ? "true" : "false");
  }
  size_t available_role_buttons = 0;
  for (void* button : roles.role_items) {
    if (button) ++available_role_buttons;
  }
  AppendResponse("],\"notice_visible\":%s,\"role_select_visible\":%s,"
                 "\"role_action_count\":%zu}",
                 notice_scene ? "true" : "false", role_scene ? "true" : "false",
                 available_role_buttons);
  BridgeDetachThread(api, thread);
  SetNote("ui state read completed");
  return true;
}

static bool InvokeUILogin() {
  ClearResponse();
  if (!g_shared || !g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("ui login rejected: game main thread unavailable");
    return false;
  }
  char credentials[192] = {};
  CopySharedNote(credentials, sizeof(credentials));
  SecureZeroMemory(g_shared->note, sizeof(g_shared->note));
  char* separator = strchr(credentials, '\x1f');
  if (!separator) {
    SecureZeroMemory(credentials, sizeof(credentials));
    SetNote("ui login rejected: malformed credentials payload");
    return false;
  }
  *separator = '\0';
  const char* account = credentials;
  const char* password = separator + 1;
  if (!*account || !*password) {
    SecureZeroMemory(credentials, sizeof(credentials));
    SetNote("ui login rejected: empty account or password");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SecureZeroMemory(credentials, sizeof(credentials));
    SetNote("ui login unavailable: il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SecureZeroMemory(credentials, sizeof(credentials));
    SetNote("ui login unavailable: il2cpp thread attach failed");
    return false;
  }
  bool ok = true;
  void* root = nullptr;
  void* scene = GetUISceneByName(&api, domain, "UILoginGameSceneByUserName", &root, &ok);
  void* input_class = ok ? FindRuntimeClass(&api, domain, "GTextInput", "FairyGUI") : nullptr;
  void* user = nullptr;
  void* secret = nullptr;
  void* button = nullptr;
  if (scene && root) {
    ok = ReadPointerField(root, 576, &user) &&
         ReadPointerField(root, 592, &secret) &&
         ReadPointerField(root, 640, &button);
  } else {
    ok = false;
  }
  void* set_text = ok ? FindMethod(&api, input_class, "set_text", 1) : nullptr;
  void* login_event = ok
      ? FindMethod(&api, ReadObjectClass(scene), "OnLoginGameEvent", 1)
      : nullptr;
  if (!ok || !input_class || !user || !secret || !button || !set_text ||
      !login_event || !api.string_new || !UINodeLive(&api, button, &ok)) {
    BridgeDetachThread(api, thread);
    SecureZeroMemory(credentials, sizeof(credentials));
    SetNote("ui login: required controls are unavailable");
    return false;
  }
  void* account_string = api.string_new(account);
  void* password_string = api.string_new(password);
  void* user_args[] = {account_string};
  void* password_args[] = {password_string};
  DoorInvoke(&api, set_text, user, user_args, &ok);
  if (ok) DoorInvoke(&api, set_text, secret, password_args, &ok);
  account_string = nullptr;
  password_string = nullptr;
  // Verify both GTextInput input widgets, whose _text field at +0x228 is authoritative.
  std::string account_value;
  std::string password_value;
  if (ok) {
    void* account_widget = nullptr;
    void* password_widget = nullptr;
    void* account_text = nullptr;
    void* password_text = nullptr;
    ok = ReadPointerField(user, 464, &account_widget) &&
         ReadPointerField(secret, 464, &password_widget) &&
         ReadPointerField(account_widget, 552, &account_text) &&
         ReadPointerField(password_widget, 552, &password_text);
    if (ok) account_value = ReadManagedUtf8(account_text);
    if (ok) password_value = ReadManagedUtf8(password_text);
  }
  const size_t account_length = strlen(account);
  const size_t password_length = strlen(password);
  const bool filled = ok && account_value.size() == account_length &&
      password_value.size() == password_length &&
      memcmp(account_value.data(), account, account_length) == 0 &&
      memcmp(password_value.data(), password, password_length) == 0;
  SecureZeroMemory(credentials, sizeof(credentials));
  bool clicked = false;
  if (ok && filled) {
    // FireClick returning normally did not reliably prove that the bound
    // handler was reached. The reflected method is the button's concrete
    // login handler; invoke it once with a null EventContext because the
    // handler does not use event metadata.
    void* event_context = nullptr;
    void* event_args[] = {event_context};
    DoorInvoke(&api, login_event, scene, event_args, &ok);
    clicked = ok;
  }
  if (!account_value.empty()) SecureZeroMemory(&account_value[0], account_value.size());
  if (!password_value.empty()) SecureZeroMemory(&password_value[0], password_value.size());
  account_value.clear();
  password_value.clear();
  BridgeDetachThread(api, thread);
  if (!ok || !filled) {
    SetNote(clicked ? "ui login click dispatched" : "ui login: component fill failed");
    return false;
  }
  AppendResponse("{\"stage\":\"login\",\"account_length\":%zu,"
                 "\"password_length\":%zu,\"filled\":true,\"clicked\":%s}",
                 account_length, password_length, clicked ? "true" : "false");
  SetNote("ui login event dispatched");
  return clicked;
}

static bool InvokeUIOpenLogin() {
  ClearResponse();
  if (!g_shared || !g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("ui title login rejected: game main thread unavailable");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("ui title login unavailable: il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("ui title login unavailable: il2cpp thread attach failed");
    return false;
  }
  bool ok = true;
  void* root = nullptr;
  void* scene = GetUISceneByName(&api, domain, "UILoginMainScene", &root, &ok);
  void* button = nullptr;
  if (scene && root) {
    // z_UILogin.UI_Login_Main.m_btn_login (+640). The title screen exposes
    // 注册 and 登录 as separate buttons; invoke the login button directly so
    // text matching and screen coordinates are unnecessary.
    ok = ReadPointerField(root, 640, &button);
  } else {
    ok = false;
  }
  void* button_class = ok ? FindRuntimeClass(&api, domain, "GButton", "FairyGUI") : nullptr;
  void* fire_click = ok ? FindMethod(&api, button_class, "FireClick", 2) : nullptr;
  bool clicked = false;
  if (ok && button && fire_click && UINodeLive(&api, button, &ok)) {
    bool down_effect = false, click_call = true;
    void* args[] = {&down_effect, &click_call};
    DoorInvoke(&api, fire_click, button, args, &ok);
    clicked = ok;
  }
  BridgeDetachThread(api, thread);
  if (!clicked) {
    SetNote(ok ? "ui title login: login button is unavailable"
               : "ui title login: title scene is not ready");
    return false;
  }
  AppendResponse("{\"stage_before\":\"title\",\"clicked\":true}");
  SetNote("ui title login click dispatched");
  return true;
}

static bool InvokeUIStartGame() {
  ClearResponse();
  if (!g_shared || !g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("ui start game rejected: game main thread unavailable");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("ui start game unavailable: il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("ui start game unavailable: il2cpp thread attach failed");
    return false;
  }
  bool ok = true;
  void* root = nullptr;
  void* scene = GetUISceneByName(&api, domain, "UILoginMainScene", &root, &ok);
  void* button = nullptr;
  if (scene && root) {
    // z_UILogin.UI_Login_Main.m_btn_start_game (+696), shown exclusively on
    // the post-login server page after 登录 gives way to 开始游戏.
    ok = ReadPointerField(root, 696, &button);
  } else {
    ok = false;
  }
  void* start_event = ok && scene
      ? FindMethod(&api, ReadObjectClass(scene), "OnStartGameEvent", 1)
      : nullptr;
  bool clicked = false;
  if (ok && button && start_event && UINodeLive(&api, button, &ok)) {
    // Invoke the concrete handler bound to m_btn_start_game instead of
    // relying on FairyGUI's FireClick dispatch path.
    void* event_context = nullptr;
    void* args[] = {event_context};
    DoorInvoke(&api, start_event, scene, args, &ok);
    clicked = ok;
  }
  BridgeDetachThread(api, thread);
  if (!clicked) {
    SetNote(ok ? "ui start game: start button is unavailable"
               : "ui start game: server page is not ready");
    return false;
  }
  AppendResponse("{\"stage_before\":\"server_select\",\"clicked\":true}");
  SetNote("ui start game event dispatched");
  return true;
}

static bool InvokeUICloseNotice() {
  ClearResponse();
  if (!g_shared || !g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("ui notice rejected: game main thread unavailable");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("ui notice unavailable: il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("ui notice unavailable: il2cpp thread attach failed");
    return false;
  }
  bool ok = true;
  void* scene = GetUISceneByName(&api, domain, "UIGameNoticeScene", nullptr, &ok);
  void* close = nullptr;
  void* title_node = nullptr;
  if (scene) {
    ok = ReadPointerField(scene, 184, &close) &&
         ReadPointerField(scene, 176, &title_node);
  } else {
    ok = false;
  }
  std::string title = StripFairyMarkup(ReadUIText(&api, title_node, &ok));
  void* button_class = ok ? FindRuntimeClass(&api, domain, "GButton", "FairyGUI") : nullptr;
  void* fire_click = ok ? FindMethod(&api, button_class, "FireClick", 2) : nullptr;
  bool clicked = false;
  if (ok && close && fire_click) {
    bool down_effect = false, click_call = true;
    void* args[] = {&down_effect, &click_call};
    DoorInvoke(&api, fire_click, close, args, &ok);
    clicked = ok;
  }
  BridgeDetachThread(api, thread);
  if (!clicked) {
    SetNote("ui notice: close button unavailable");
    return false;
  }
  std::string title_json;
  AppendJsonEscaped(&title_json, title);
  AppendResponse("{\"stage_before\":\"notice\",\"notice_title\":\"%s\",\"clicked\":true}",
                 title_json.c_str());
  SetNote("ui notice close dispatched");
  return true;
}

static bool InvokeUISelectRole() {
  ClearResponse();
  if (!g_shared || !g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("ui role action rejected: game main thread unavailable");
    return false;
  }
  const uint32_t mode = g_shared->argument2;
  const bool select_by_index = g_shared->argument1 == 1;
  const bool select_by_name = g_shared->argument1 == 0;
  if (mode != 0 && mode != 1) {
    SetNote("ui role action: selector mode is invalid");
    return false;
  }
  char selector[192] = {};
  if (mode == 0 && select_by_name) CopySharedNote(selector, sizeof(selector));
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SecureZeroMemory(selector, sizeof(selector));
    SetNote("ui role action unavailable: il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SecureZeroMemory(selector, sizeof(selector));
    SetNote("ui role action unavailable: il2cpp thread attach failed");
    return false;
  }
  bool ok = true;
  void* scene = GetUISceneByName(&api, domain, "UISelectRoleScene", nullptr, &ok);
  UIRoleSnapshot snapshot;
  if (!scene || !ReadRoleSnapshot(&api, domain, scene, &snapshot)) {
    BridgeDetachThread(api, thread);
    SecureZeroMemory(selector, sizeof(selector));
    SetNote("ui role action: role selection scene not ready");
    return false;
  }
  if (mode == 1) {
    void* begin = FindMethod(&api, ReadObjectClass(scene), "BeginGameEvent", 0);
    if (!begin) {
      BridgeDetachThread(api, thread);
      SetNote("ui enter game: BeginGameEvent unavailable");
      return false;
    }
    DoorInvoke(&api, begin, scene, nullptr, &ok);
    BridgeDetachThread(api, thread);
    if (!ok) {
      SetNote("ui enter game: current role was rejected");
      return false;
    }
    AppendResponse("{\"dispatched\":true,\"mode\":\"enter_game\"}");
    SetNote("ui enter game dispatched");
    return true;
  }

  if (!select_by_name && !select_by_index) {
    BridgeDetachThread(api, thread);
    SetNote("ui select role: selector mode is invalid");
    return false;
  }

  size_t target = static_cast<size_t>(-1);
  if (select_by_name) {
    for (size_t index = 0; index < snapshot.roles.size(); ++index) {
      if (snapshot.roles[index].name == selector) {
        if (target != static_cast<size_t>(-1)) {
          target = static_cast<size_t>(-2);
          break;
        }
        target = index;
      }
    }
  } else {
    const uint64_t requested = g_shared->argument0;
    if (requested < snapshot.roles.size()) target = static_cast<size_t>(requested);
  }
  SecureZeroMemory(selector, sizeof(selector));
  if (target == static_cast<size_t>(-2)) {
    BridgeDetachThread(api, thread);
    SetNote("ui select role: role name is ambiguous");
    return false;
  }
  if (target >= snapshot.roles.size()) {
    BridgeDetachThread(api, thread);
    SetNote("ui select role: role was not found");
    return false;
  }
  const bool has_role_button = target < snapshot.role_items.size() &&
      snapshot.role_items[target] != nullptr;
  if (snapshot.selected_index == target && !has_role_button) {
    std::string name_json;
    AppendJsonEscaped(&name_json, snapshot.roles[target].name);
    BridgeDetachThread(api, thread);
    AppendResponse("{\"selected\":true,\"index\":%zu,\"role_id\":%lld,"
                   "\"name\":\"%s\",\"method\":\"already_selected\"}",
                   target, static_cast<long long>(snapshot.roles[target].role_id),
                   name_json.c_str());
    SetNote("ui select role already selected");
    return true;
  }
  if (!has_role_button) {
    BridgeDetachThread(api, thread);
    SetNote("ui select role: role was not found");
    return false;
  }
  void* click = FindMethod(&api, ReadObjectClass(scene), "OnRoleOnClickEvent", 1);
  void* args[] = {snapshot.role_items[target]};
  if (!click) ok = false;
  if (ok) DoorInvoke(&api, click, scene, args, &ok);
  UIRoleSnapshot after;
  const bool verified = ok && ReadRoleSnapshot(&api, domain, scene, &after) &&
      after.selected == snapshot.roles[target].object;
  BridgeDetachThread(api, thread);
  if (!ok || !verified) {
    SetNote("ui select role: click was not reflected by the scene");
    return false;
  }
  std::string name_json;
  AppendJsonEscaped(&name_json, snapshot.roles[target].name);
  AppendResponse("{\"selected\":true,\"index\":%zu,\"role_id\":%lld,"
                 "\"name\":\"%s\",\"method\":\"OnRoleOnClickEvent\"}",
                 target, static_cast<long long>(snapshot.roles[target].role_id),
                 name_json.c_str());
  SetNote("ui select role dispatched");
  return true;
}

static bool DoorEnterTitle(void* text, int action = 0) {
  __try {
    if (!text) return false;
    int32_t length = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(text) + 16);
    const wchar_t* chars = reinterpret_cast<wchar_t*>(static_cast<uint8_t*>(text) + 20);
    // 不把任意“确定”按钮当入口；歧义或未知文案由调用方报告失败。
    for (const wchar_t* label : {L"进入", L"进入副本", L"确定进入", L"确定", L"确认", L"离开", L"退出"}) {
      bool is_enter = wcscmp(label, L"进入") == 0 || wcscmp(label, L"进入副本") == 0 || wcscmp(label, L"确定进入") == 0;
      bool is_leave = wcscmp(label, L"离开") == 0 || wcscmp(label, L"退出") == 0;
      // action 0/1 保持原有语义；action 2 用于正文已核对为进入确认的弹窗
      //（如血色巢穴次数提示 UITipsPanelScene），接受“确定/确认”这类通用确认按钮。
      if (action == 2 ? is_leave : ((action == 0) != is_enter)) continue;
      if (length == static_cast<int32_t>(wcslen(label)) &&
          wmemcmp(chars, label, length) == 0) return true;
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
  return false;
}

static void FindDoorEnterButton(Il2CppApi* api, void* node, void* button_class,
                                void* component_class, void** found, int* matches,
                                int* budget, int depth, bool* ok, int action = 0) {
  if (!node || !*ok || --*budget < 0 || depth > 30) { *ok = false; return; }
  void* klass = ReadObjectClass(node);
  bool visible = DoorBool(DoorInvoke(api, FindMethod(api, klass, "get_visible", 0), node, nullptr, ok));
  if (!*ok || !visible) return;
  bool is_button = false, is_component = false;
  for (void* current = klass; current; current = api->class_get_parent(current)) {
    if (current == button_class) is_button = true;
    if (current == component_class) is_component = true;
  }
  if (is_button) {
    void* text = DoorInvoke(api, FindMethod(api, klass, "get_title", 0), node, nullptr, ok);
    bool touchable = DoorBool(DoorInvoke(api, FindMethod(api, klass, "get_touchable", 0), node, nullptr, ok));
    bool on_stage = DoorBool(DoorInvoke(api, FindMethod(api, klass, "get_onStage", 0), node, nullptr, ok));
    if (touchable && on_stage && DoorEnterTitle(text, action)) { *found = node; ++*matches; }
  }
  if (!is_component || !*ok) return;
  void* boxed = DoorInvoke(api, FindMethod(api, klass, "get_numChildren", 0), node, nullptr, ok);
  int32_t count = 0;
  __try { if (boxed) count = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(boxed) + 16); }
  __except (EXCEPTION_EXECUTE_HANDLER) { *ok = false; }
  if (count < 0 || count > 1000) { *ok = false; return; }
  void* get_child = FindMethod(api, klass, "GetChildAt", 1);
  for (int32_t i = 0; i < count && *ok; ++i) {
    void* args[] = {&i};
    void* child = DoorInvoke(api, get_child, node, args, ok);
    FindDoorEnterButton(api, child, button_class, component_class, found, matches, budget, depth + 1, ok, action);
  }
}

static uint64_t g_dungeon_exit_ui = 0;
static uint64_t g_dungeon_exit_scene = 0;
static ULONGLONG g_dungeon_exit_at = 0;

static void AppendDungeonExitText(void* text, std::wstring* output) {
  __try {
    if (!text || !output) return;
    int32_t length = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(text) + 16);
    if (length > 0 && length <= 4096)
      output->append(reinterpret_cast<wchar_t*>(static_cast<uint8_t*>(text) + 20), length);
  } __except (EXCEPTION_EXECUTE_HANDLER) { return; }
}

static void CollectDungeonExitText(Il2CppApi* api, void* node, void* component_class,
                                    void* text_class, std::wstring* text, int* budget, int depth, bool* ok) {
  if (!node || !*ok || --*budget < 0 || depth > 30) { *ok = false; return; }
  void* klass = ReadObjectClass(node);
  if (!DoorBool(DoorInvoke(api, FindMethod(api, klass, "get_visible", 0), node, nullptr, ok))) return;
  bool is_text = false, is_component = false;
  for (void* parent = klass; parent; parent = api->class_get_parent(parent)) {
    if (parent == text_class) is_text = true;
    if (parent == component_class) is_component = true;
  }
  if (is_text) AppendDungeonExitText(DoorInvoke(api, FindMethod(api, klass, "get_text", 0), node, nullptr, ok), text);
  if (!is_component || !*ok) return;
  void* boxed = DoorInvoke(api, FindMethod(api, klass, "get_numChildren", 0), node, nullptr, ok);
  int32_t count = 0;
  // 复用布尔读取以外的装箱整数，限定 UI 遍历预算。
  if (boxed) memcpy(&count, static_cast<uint8_t*>(boxed) + 16, sizeof(count));
  if (count < 0 || count > 1000) { *ok = false; return; }
  for (int32_t i = 0; i < count && *ok; ++i) {
    void* args[] = {&i};
    void* child = DoorInvoke(api, FindMethod(api, klass, "GetChildAt", 1), node, args, ok);
    CollectDungeonExitText(api, child, component_class, text_class, text, budget, depth + 1, ok);
  }
}

static bool ConfirmDungeonExit(Il2CppApi* api, void* domain) {
  void* ui_class = FindRuntimeClass(api, domain, "UIComponent", "Sining");
  bool ok = true;
  void* ui = DoorInvoke(api, FindMethod(api, ui_class, "get_Instance", 0), nullptr, nullptr, &ok);
  void* component_class = FindRuntimeClass(api, domain, "GComponent", "FairyGUI");
  void* text_class = FindRuntimeClass(api, domain, "GTextField", "FairyGUI");
  void* button_class = FindRuntimeClass(api, domain, "GButton", "FairyGUI");
  if (!ok || !ui || !api->string_new || !component_class || !text_class || !button_class) return false;
  void* found = nullptr;
  int matches = 0;
  for (const char* name : {"UITipsNewScene", "UITipsPanelScene"}) {
    void* args[] = {api->string_new(name)};
    void* dialog = DoorInvoke(api, FindMethod(api, ui_class, "GetUISceneByName", 1), ui, args, &ok);
    if (!ok || !dialog) continue;
    void* klass = ReadObjectClass(dialog);
    void* root = DoorInvoke(api, FindMethod(api, klass, "GetUIRoot", 0), dialog, nullptr, &ok);
    if (!ok || !root) continue;
    std::wstring text;
    int budget = 1000;
    CollectDungeonExitText(api, root, component_class, text_class, &text, &budget, 0, &ok);
    // 只处理退本动作刚刚打开、并且正文明确提及离开/退出副本的确认框。
    if (!ok || text.find(L"副本") == std::wstring::npos ||
        (text.find(L"离开") == std::wstring::npos && text.find(L"退出") == std::wstring::npos)) continue;
    budget = 1000;
    FindDoorEnterButton(api, root, button_class, component_class, &found, &matches, &budget, 0, &ok, 1);
  }
  if (!ok || matches != 1 || !found) return false;
  bool down_effect = false, click_call = true;
  void* args[] = {&down_effect, &click_call};
  DoorInvoke(api, FindMethod(api, button_class, "FireClick", 2), found, args, &ok);
  if (ok) g_dungeon_exit_ui = 0;
  return ok;
}

static std::string TreasureWideToUtf8(const std::wstring& text, size_t max_chars = 160) {
  if (text.empty()) return {};
  const size_t limited = text.size() < max_chars ? text.size() : max_chars;
  const int needed = WideCharToMultiByte(CP_UTF8, 0, text.data(), static_cast<int>(limited),
                                         nullptr, 0, nullptr, nullptr);
  if (needed <= 0) return {};
  std::string output(static_cast<size_t>(needed), '\0');
  if (!WideCharToMultiByte(CP_UTF8, 0, text.data(), static_cast<int>(limited),
                           &output[0], needed, nullptr, nullptr)) {
    return {};
  }
  return output;
}

// 奇遇宝藏第一层是副本条件面板，不是 UITips 次数确认框。
// 按生成的组件字段定位「进入」，避免全屏搜索受聊天、弹幕或其他入口干扰。
static void* ReplicaUIChild(Il2CppApi* api, void* node, const char* name) {
  if (!node) return nullptr;
  void* klass = ReadObjectClass(node);
  if (!klass) return nullptr;
  void* iter = nullptr;
  while (void* field = api->class_get_fields(klass, &iter)) {
    const char* key = api->field_get_name(field);
    if (!key || strcmp(key, name) != 0 || IsStaticField(api, field)) continue;
    int32_t offset = api->field_get_offset(field);
    void* child = nullptr;
    if (offset >= 16 && offset < 0x10000 && ReadPointerField(node, offset, &child)) return child;
  }
  return nullptr;
}

static void* TreasureEntryButton(Il2CppApi* api, void* domain, void* button_class,
                                 bool* ok, std::string* diag = nullptr) {
  auto fail = [diag](const char* reason) {
    if (diag && diag->empty()) *diag = reason;
  };
  void* root = nullptr;
  void* panel = GetUISceneByName(api, domain, "UIReplicaScene_Tips", &root, ok);
  if (!*ok) { fail("tips_scene_read_error"); return nullptr; }
  if (!panel || !root || !button_class) { fail("tips_scene_missing"); return nullptr; }
  void* tips = ReplicaUIChild(api, root, "m_c_Tips");
  if (!UINodeLive(api, tips, ok)) { fail("tips_component_missing"); return nullptr; }
  void* config = DoorInvoke(api, FindMethod(api, ReadObjectClass(panel), "get_MapConfig", 0),
                            panel, nullptr, ok);
  if (!*ok) { fail("map_config_read_error"); return nullptr; }
  if (config) {
    void* id = DoorInvoke(api, FindMethod(api, ReadObjectClass(config), "get_Id", 0), config, nullptr, ok);
    int32_t map_id = 0;
    if (!*ok || !id) { fail("map_config_id_unreadable"); return nullptr; }
    memcpy(&map_id, static_cast<uint8_t*>(id) + 16, sizeof(map_id));
    if (map_id != 1631) {
      if (diag && diag->empty()) *diag = "map_config_id_" + std::to_string(map_id);
      return nullptr;
    }
  } else {
    // 动态门可能尚未绑定 MapConfig，仍须从该面板自身核对名称。
    void* title = ReplicaUIChild(api, tips, "m_label_title");
    if (!title || !UINodeLive(api, title, ok)) { fail("tips_title_missing"); return nullptr; }
    void* text = DoorInvoke(api, FindMethod(api, ReadObjectClass(title), "get_title", 0), title, nullptr, ok);
    if (!*ok) { fail("tips_title_read_error"); return nullptr; }
    std::string title_text = StripFairyMarkup(ReadManagedUtf8(text));
    if (title_text != "奇遇宝藏") {
      if (diag && diag->empty()) *diag = "tips_title_mismatch:" + title_text;
      return nullptr;
    }
  }
  void* button = ReplicaUIChild(api, tips, "m_btn_begin");
  if (!UINodeLive(api, button, ok)) { fail("begin_button_missing"); return nullptr; }
  void* klass = ReadObjectClass(button);
  void* base = klass;
  while (base && base != button_class) base = api->class_get_parent(base);
  if (!base) { fail("begin_button_not_gbutton"); return nullptr; }
  if (!DoorBool(DoorInvoke(api, FindMethod(api, klass, "get_touchable", 0), button, nullptr, ok)))
  {
    fail("begin_button_not_touchable");
    return nullptr;
  }
  if (DoorBool(DoorInvoke(api, FindMethod(api, klass, "get_grayed", 0), button, nullptr, ok)))
  {
    fail("begin_button_grayed");
    return nullptr;
  }
  if (!*ok) { fail("begin_button_read_error"); return nullptr; }
  return button;
}

// MapEnter_LvDong1631_Tips：只读“剩余”后的数字，不能误用每天的上限 5。
// FairyGUI 可能保留颜色标签。负值表示未识别，绝不能据此点击。
static int TreasureEntriesLeft(const std::wstring& raw) {
  std::wstring text;
  for (size_t i = 0; i < raw.size(); ++i) {
    const wchar_t ch = raw[i];
    if (ch == L'[' || ch == L'<') {
      const size_t end = raw.find(ch == L'[' ? L']' : L'>', i + 1);
      if (end == std::wstring::npos) return -1;
      i = end;
    } else if (ch > L' ' && ch != L'　') text += ch;
  }
  if (text.find(L"【奇遇宝藏】") == std::wstring::npos) return -1;
  if (text.find(L"本日【奇遇宝藏】次数已用尽") != std::wstring::npos) return 0;
  const std::wstring key = L"本日剩余进入次数";
  size_t i = text.find(key);
  if (i == std::wstring::npos || text.find(key, i + 1) != std::wstring::npos) return -1;
  i += key.size();
  if (i >= text.size() || (text[i] != L'：' && text[i] != L':')) return -1;
  ++i;
  int total = 0;
  for (int part = 0; part < 2; ++part) {
    const size_t start = i;
    int n = 0;
    while (i < text.size() && text[i] >= L'0' && text[i] <= L'9') {
      if (i - start >= 3) return -1;
      n = 10 * n + (text[i++] - L'0');
    }
    if (i == start || i == text.size()) return -1;
    total += n;
    if (text[i] == L'次') return total;
    if (text[i++] != L'+') return -1;
  }
  return -1;
}

// 有每日次数限制的副本（如血色巢穴）点击传送门后不会弹出对话选项，而是打开
// UITipsPanelScene 确认框，正文含“每日可挑战 N 次 本日剩余进入次数：X+Y 次”，
// 确认按钮标题为“确定”。只在提示弹窗子树内匹配，避免全局误点无关的“确定”。
static void ConfirmDoorEnterDialog(Il2CppApi* api, void* domain, bool* ok,
                                   bool* saw_dialog, bool* clicked, int* matches_out,
                                   int* treasure_left = nullptr, std::string* diag = nullptr) {
  if (!api || !domain || !ok || !*ok || !saw_dialog || !clicked || !matches_out) return;
  void* component_class = FindRuntimeClass(api, domain, "GComponent", "FairyGUI");
  void* text_class = FindRuntimeClass(api, domain, "GTextField", "FairyGUI");
  void* button_class = FindRuntimeClass(api, domain, "GButton", "FairyGUI");
  if (!component_class || !text_class || !button_class) return;
  for (const char* name : {"UITipsPanelScene", "UITipsNewScene"}) {
    void* root = nullptr;
    GetUISceneByName(api, domain, name, &root, ok);
    if (!*ok) return;
    if (!root) continue;
    std::wstring text;
    int budget = 2000;
    CollectDungeonExitText(api, root, component_class, text_class, &text, &budget, 0, ok);
    if (!*ok) return;
    if (treasure_left) {
      // 只有正文确实提到奇遇宝藏/剩余进入次数，才认定是次数确认框；
      // 无关的提示弹窗不能阻断第一层入口面板的「进入」按钮。
      const bool treasure_hint =
          text.find(L"本日剩余进入次数") != std::wstring::npos ||
          text.find(L"奇遇宝藏") != std::wstring::npos;
      if (!treasure_hint) continue;
      *saw_dialog = true;
      if (diag && diag->empty()) *diag = std::string("confirm_dialog:") + name;
      *treasure_left = TreasureEntriesLeft(text);
      if (*treasure_left < 0) {
        if (diag && !diag->empty()) {
          // 保留弹窗名，追加未识别的正文，便于定位文案格式变化。
          *diag += "|text_unparsed:" + TreasureWideToUtf8(text);
        }
        return;
      }
      if (*treasure_left == 0) return;
    } else if (text.find(L"进入") == std::wstring::npos &&
        text.find(L"挑战") == std::wstring::npos &&
        text.find(L"次数") == std::wstring::npos) continue;
    *saw_dialog = true;
    void* found = nullptr;
    int matches = 0;
    budget = 2000;
    FindDoorEnterButton(api, root, button_class, component_class, &found, &matches,
                        &budget, 0, ok, 2);
    if (!*ok) return;
    *matches_out = matches;
    if (matches != 1 || !found) {
      if (diag && diag->empty()) *diag = "confirm_button_matches_" + std::to_string(matches);
      continue;
    }
    bool down_effect = false, click_call = true;
    void* args[] = {&down_effect, &click_call};
    *clicked = true;
    DoorInvoke(api, FindMethod(api, button_class, "FireClick", 2), found, args, ok);
    return;
  }
}

static bool ReadDungeonPanelFields(void* root, void** panel, void** text) {
  if (!root || !panel || !text) return false;
  __try {
    *panel = *reinterpret_cast<void**>(static_cast<uint8_t*>(root) + 608);
    if (!*panel) return false;
    auto* bytes = static_cast<uint8_t*>(*panel);
    if (!bytes[176] || !bytes[177] || bytes[404]) return false;
    *text = *reinterpret_cast<void**>(bytes + 592);
  } __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
  return *text != nullptr;
}

static bool ParseDungeonCountText(const std::wstring& value, int32_t* remaining, int32_t* total) {
  size_t i = 0;
  auto spaces = [&]() { while (i < value.size() && wcschr(L" \t\r\n", value[i]) && value[i]) ++i; };
  auto read_number = [&](int32_t* output) {
    spaces();
    if (i == value.size() || value[i] < L'0' || value[i] > L'9') return false;
    int32_t number = 0;
    while (i < value.size() && value[i] >= L'0' && value[i] <= L'9') {
      number = number * 10 + (value[i++] - L'0');
      if (number > 100000) return false;
    }
    *output = number;
    spaces();
    return true;
  };
  return read_number(remaining) && i < value.size() && value[i++] == L'/' &&
    read_number(total) && i == value.size() && *total > 0 && *remaining <= *total;
}

static void* ReadDungeonTemplateVariables(void* text) {
  __try { return *reinterpret_cast<void**>(static_cast<uint8_t*>(text) + 456); }
  __except (EXCEPTION_EXECUTE_HANDLER) { return nullptr; }
}

static bool ReadDungeonPanelCount(Il2CppApi* api, void* domain, void* ui, int32_t* remaining,
                                  int32_t* total) {
  if (!remaining || !total) return false;
  bool ok = true;
  void* scene_class = ReadObjectClass(ui);
  void* root = DoorInvoke(api, FindMethod(api, scene_class, "GetUIRoot", 0), ui, nullptr, &ok);
  void* root_class = root ? ReadObjectClass(root) : nullptr;
  if (!ok || !root_class || strcmp(api->class_get_name(root_class), "UI_c_UIReplicaMain") != 0 ||
      !DoorBool(DoorInvoke(api, FindMethod(api, root_class, "get_visible", 0), root, nullptr, &ok)) ||
      !DoorBool(DoorInvoke(api, FindMethod(api, root_class, "get_onStage", 0), root, nullptr, &ok))) return false;
  void* panel = nullptr;
  void* text = nullptr;
  void* panel_class = FindRuntimeClass(api, domain, "UI_c_landongScene", "z_UIGameMain");
  void* text_class = FindRuntimeClass(api, domain, "GTextField", "FairyGUI");
  if (!ReadDungeonPanelFields(root, &panel, &text)) return false;
  if (!panel || !panel_class || !text_class || ReadObjectClass(panel) != panel_class) return false;
  if (!text || ReadObjectClass(text) != text_class) return false;
  void* boxed = DoorInvoke(api, FindMethod(api, text_class, "get_text", 0), text, nullptr, &ok);
  if (!ok || !boxed) return false;
  std::wstring value;
  AppendDungeonExitText(boxed, &value);
  if (ParseDungeonCountText(value, remaining, total)) return true;
  if (value.find(L"{key") == std::wstring::npos || value.find(L"{value") == std::wstring::npos ||
      !api->string_new) return false;
  void* variables = ReadDungeonTemplateVariables(text);
  void* dictionary_class = variables ? ReadObjectClass(variables) : nullptr;
  void* getter = dictionary_class ? FindMethod(api, dictionary_class, "get_Item", 1) : nullptr;
  if (!getter) return false;
  void* key_name = api->string_new("key");
  void* value_name = api->string_new("value");
  void* key_args[] = {key_name};
  void* value_args[] = {value_name};
  void* key_text = DoorInvoke(api, getter, variables, key_args, &ok);
  void* value_text = DoorInvoke(api, getter, variables, value_args, &ok);
  if (!ok || !key_text || !value_text) return false;
  std::wstring resolved;
  AppendDungeonExitText(key_text, &resolved);
  resolved.append(L"/");
  AppendDungeonExitText(value_text, &resolved);
  return ParseDungeonCountText(resolved, remaining, total);
}

static bool InvokeDungeonExit() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t scene_bits = g_shared->argument0;
  const uint64_t ui_bits = static_cast<uint64_t>(g_shared->argument1);
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL ||
      ui_bits < 0x10000 || ui_bits >= 0x0000800000000000ULL) return false;
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene = reinterpret_cast<void*>(scene_bits);
  void* ui = reinterpret_cast<void*>(ui_bits);
  void* klass = FindRuntimeClass(&api, domain, "UIGameMainReplicaScene", "Sining");
  bool ok = klass && ReadObjectClass(ui) == klass;
  __try {
    ok = ok && *reinterpret_cast<void**>(static_cast<uint8_t*>(ui) + 56) == scene &&
      !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(ui) + 32);
  } __except (EXCEPTION_EXECUTE_HANDLER) { ok = false; }
  if (g_shared->argument2 == 3) {
    ok = ok && g_dungeon_exit_ui == ui_bits && g_dungeon_exit_scene == scene_bits &&
      GetTickCount64() - g_dungeon_exit_at <= 15000;
    if (ok) ok = ConfirmDungeonExit(&api, domain);
    BridgeDetachThread(api, thread);
    AppendResponse("{\"dispatched\":%s,\"mode\":\"exit_confirm\"}", ok ? "true" : "false");
    return true;  // A matching dialog may not have appeared yet.
  }
  void* info = DoorInvoke(&api, FindMethod(&api, klass, "get_ReplicaInfoComponent", 0), ui, nullptr, &ok);
  void* info_class = FindRuntimeClass(&api, domain, "ReplicaInfoComponent", "Sining");
  int32_t killed = -1, total = 0, remaining = -1;
  bool stats_valid = false;
  if (info && info_class && ReadObjectClass(info) == info_class) {
    __try {
      stats_valid = *reinterpret_cast<void**>(static_cast<uint8_t*>(info) + 56) == scene &&
        !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(info) + 32);
    } __except (EXCEPTION_EXECUTE_HANDLER) { stats_valid = false; }
  }
  if (stats_valid) {
    void* killed_box = DoorInvoke(&api, FindMethod(&api, info_class, "get_MonsterCount", 0), info, nullptr, &ok);
    void* total_box = DoorInvoke(&api, FindMethod(&api, info_class, "get_MonsterMaxCount", 0), info, nullptr, &ok);
    __try {
      if (killed_box) killed = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(killed_box) + 16);
      if (total_box) total = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(total_box) + 16);
    } __except (EXCEPTION_EXECUTE_HANDLER) { stats_valid = false; }
  }
  int32_t display_total = 0;
  bool panel_valid = ReadDungeonPanelCount(&api, domain, ui, &remaining, &display_total);
  ok = ok && panel_valid && remaining == 0 && display_total > 0 &&
    (!stats_valid || (total == display_total && killed == total));
  ok = ok && DoorBool(DoorInvoke(&api, FindMethod(&api, klass, "GetIsCopy", 0), ui, nullptr, &ok));
  if (ok) {
    DoorInvoke(&api, FindMethod(&api, klass, "OutCopy", 0), ui, nullptr, &ok);
    if (ok) {
      g_dungeon_exit_ui = ui_bits;
      g_dungeon_exit_scene = scene_bits;
      g_dungeon_exit_at = GetTickCount64();
    }
  }
  BridgeDetachThread(api, thread);
  AppendResponse("{\"dispatched\":%s,\"mode\":\"exit\",\"remaining\":%d,\"killed\":%d,\"total\":%d}",
                 ok ? "true" : "false", remaining, killed, display_total);
  SetNote(ok ? "dungeon exit OutCopy dispatched" : "dungeon exit rejected: stale panel or monsters remain");
  return ok;
}

// 复活请求只在当前英雄仍死亡且场景/角色身份未变化时执行。
// 游戏死亡后先打开 UIReviveScene 倒计时（地图 ReviveTime / 红名 RedReviveTime），
// 倒计时结束前直接发 Revive 会被当成付费立即复活；这里只在倒计时结束
//（或控制复活确认面板已就绪）后发起免费复活，并回报当前倒计时状态。
static bool InvokeRevive() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t scene_bits = g_shared->argument0;
  const uint64_t hero_bits = static_cast<uint64_t>(g_shared->argument1);
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL ||
      hero_bits < 0x10000 || hero_bits >= 0x0000800000000000ULL) return false;
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene = reinterpret_cast<void*>(scene_bits);
  void* hero = reinterpret_cast<void*>(hero_bits);
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* unit_class = FindRuntimeClass(&api, domain, "Unit", "Sining");
  bool valid = false;
  bool dead = false;
  __try {
    valid = scene_class && unit_class && ReadObjectClass(scene) == scene_class &&
      ReadObjectClass(hero) == unit_class &&
      *reinterpret_cast<void**>(static_cast<uint8_t*>(scene) + 104) == hero &&
      *reinterpret_cast<void**>(static_cast<uint8_t*>(hero) + 56) == scene &&
      !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(hero) + 32);
    if (valid) dead = *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(hero) + 127) == 1;
  } __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  if (!valid) {
    BridgeDetachThread(api, thread);
    AppendResponse("{\"alive\":false,\"dead\":false,\"window\":false,\"ready\":false,"
                   "\"countdown_ms\":0,\"dispatched\":false,\"mode\":\"revive\"}");
    SetNote("revive rejected: invalid scene or hero identity");
    return false;
  }
  if (!dead) {
    BridgeDetachThread(api, thread);
    AppendResponse("{\"alive\":true,\"dead\":false,\"window\":false,\"ready\":false,"
                   "\"countdown_ms\":0,\"dispatched\":false,\"mode\":\"revive\"}");
    SetNote("revive skipped: hero already alive");
    return true;
  }
  bool ok = true;
  void* dialog_root = nullptr;
  bool lookup_ok = true;
  void* revive_scene = GetUISceneByName(&api, domain, "UIReviveScene", &dialog_root, &lookup_ok);
  const bool window = lookup_ok && revive_scene && dialog_root;
  bool ready = false;
  int64_t countdown_ms = 0;
  if (window) {
    // 读取倒计时/面板状态属于探测信息，探测失败不能把整次调用判为拒绝，
    // 否则上层会误判“复活请求结果未知”并暂停保障。
    bool probe_ok = true;
    int64_t expire = 0;
    void* expire_getter = FindMethod(&api, ReadObjectClass(revive_scene), "get_ExpireTime", 0);
    void* expire_box = expire_getter
        ? DoorInvoke(&api, expire_getter, revive_scene, nullptr, &probe_ok) : nullptr;
    __try {
      if (expire_box) expire = *reinterpret_cast<int64_t*>(static_cast<uint8_t*>(expire_box) + 16);
    } __except (EXCEPTION_EXECUTE_HANDLER) { probe_ok = false; }
    int64_t now = -1;
    bool now_ok = true;
    void* time_class = FindRuntimeClass(&api, domain, "TimeHelper", "Sining");
    void* now_method = time_class ? FindMethod(&api, time_class, "get_Now", 0) : nullptr;
    void* now_box = now_method ? DoorInvoke(&api, now_method, nullptr, nullptr, &now_ok) : nullptr;
    __try {
      if (now_box) now = *reinterpret_cast<int64_t*>(static_cast<uint8_t*>(now_box) + 16);
    } __except (EXCEPTION_EXECUTE_HANDLER) { now_ok = false; }
    int32_t state_show = -1;
    bool state_ok = true;
    if (api.string_new) {
      void* controller_name = api.string_new("state_show");
      void* get_controller = FindMethod(&api, ReadObjectClass(dialog_root), "GetController", 1);
      void* controller_args[] = {controller_name};
      void* controller = get_controller && controller_name
          ? DoorInvoke(&api, get_controller, dialog_root, controller_args, &state_ok) : nullptr;
      if (state_ok && controller) {
        void* selected_getter = FindMethod(&api, ReadObjectClass(controller), "get_selectedIndex", 0);
        void* index_box = selected_getter
            ? DoorInvoke(&api, selected_getter, controller, nullptr, &state_ok) : nullptr;
        __try {
          if (index_box) state_show = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(index_box) + 16);
        } __except (EXCEPTION_EXECUTE_HANDLER) { state_ok = false; }
      }
    }
    if (probe_ok && now_ok && expire > 0 && now > 1000000000000LL) {
      countdown_ms = expire > now ? expire - now : 0;
      if (countdown_ms <= 0) ready = true;
    }
    // 控制复活地图（如 PK 图）倒计时结束后会把 ExpireTime 清零并切到
    // state_show=2 的“确认现在复活么？”面板。
    if (state_ok && state_show == 2) {
      ready = true;
      countdown_ms = 0;
    }
  }
  bool dispatched = false;
  if (ok && ready) {
    void* klass = FindRuntimeClass(&api, domain, "ReviveMessage", "Sining");
    void* method = klass ? FindMethod(&api, klass, "Revive", 1) : nullptr;
    const void* type = method ? api.method_get_param(method, 0) : nullptr;
    const char* type_name = type ? api.type_get_name(type) : nullptr;
    if (method && type_name && strcmp(type_name, "Sining.Scene") == 0) {
      void* args[] = {scene};
      DoorInvoke(&api, method, nullptr, args, &ok);
      dispatched = ok;
    } else {
      ok = false;
    }
  }
  BridgeDetachThread(api, thread);
  AppendResponse("{\"alive\":false,\"dead\":true,\"window\":%s,\"ready\":%s,"
                 "\"countdown_ms\":%lld,\"dispatched\":%s,\"mode\":\"revive\"}",
                 window ? "true" : "false", ready ? "true" : "false",
                 static_cast<long long>(countdown_ms > 0 ? countdown_ms : 0),
                 dispatched ? "true" : "false");
  SetNote(!ok ? "revive rejected: revive window or method unavailable"
          : dispatched ? "free revive request dispatched after countdown"
          : window ? "revive waiting for game revive countdown"
          : "revive waiting for game revive window");
  return ok;
}

// Follow the current Scene registry and bag container on the game thread.
// Malformed collections or ambiguous objects fail closed.
static bool BagContainsItem(void* scene, void* container_class, void* item, void** found_bag = nullptr) {
  if (!scene || !container_class || !item) return false;
  __try {
    auto ptr = [](void* object, size_t offset) -> void* {
      return *reinterpret_cast<void**>(static_cast<uint8_t*>(object) + offset);
    };
    auto i32 = [](void* object, size_t offset) -> int32_t {
      return *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(object) + offset);
    };
    auto length = [](void* array) -> uint64_t {
      return *reinterpret_cast<uint64_t*>(static_cast<uint8_t*>(array) + 24);
    };
    void* registry = ptr(scene, 96);
    if (!registry) return false;
    void* entries = ptr(registry, 24);
    int32_t count = i32(registry, 32);
    if (!entries || count < 0 || length(entries) > 4096 ||
        static_cast<uint64_t>(count) > length(entries)) return false;
    void* component = nullptr;
    for (int32_t i = 0; i < count; ++i) {
      auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(entry) < 0) continue;
      void* list = *reinterpret_cast<void**>(entry + 16);
      if (!list) continue;
      void* array = ptr(list, 16);
      int32_t size = i32(list, 24);
      if (!array || size < 0 || length(array) > 4096 ||
          static_cast<uint64_t>(size) > length(array)) return false;
      for (int32_t j = 0; j < size; ++j) {
        void* candidate = ptr(array, 32 + j * sizeof(void*));
        if (candidate && ReadObjectClass(candidate) == container_class) {
          if (component) return false;
          component = candidate;
        }
      }
    }
    if (!component || ptr(component, 56) != scene ||
        *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(component) + 32)) return false;
    void* containers = ptr(component, 88);
    if (!containers) return false;
    entries = ptr(containers, 24);
    count = i32(containers, 32);
    if (!entries || count < 0 || length(entries) > 4096 ||
        static_cast<uint64_t>(count) > length(entries)) return false;
    void* bag = nullptr;
    for (int32_t i = 0; i < count; ++i) {
      auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(entry) >= 0 &&
          *reinterpret_cast<int64_t*>(entry + 8) == 1) {
        if (bag) return false;
        bag = *reinterpret_cast<void**>(entry + 16);
        if (!bag) return false;
      }
    }
    if (!bag) return false;
    void* list = ptr(bag, 96);
    if (!list) return false;
    void* array = ptr(list, 16);
    int32_t size = i32(list, 24);
    if (!array || size < 0 || length(array) > 600 ||
        static_cast<uint64_t>(size) > length(array)) return false;
    int matches = 0;
    for (int32_t i = 0; i < size; ++i)
      if (ptr(array, 32 + i * sizeof(void*)) == item) ++matches;
    if (matches == 1 && found_bag) *found_bag = bag;
    return matches == 1;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return false;
  }
}

// Require the exact sale scene to remain the only live sale scene registered
// in the current scene's UI component. Run on the game's main thread.
static bool IsCurrentSaleWindow(void* scene, void* target, void* component_class, void* sale_class) {
  if (!scene || !target || !component_class || !sale_class) return false;
  __try {
    auto ptr = [](void* p, size_t o) -> void* { return *reinterpret_cast<void**>(static_cast<uint8_t*>(p) + o); };
    auto i32 = [](void* p, size_t o) -> int32_t { return *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(p) + o); };
    auto len = [](void* p) -> uint64_t { return *reinterpret_cast<uint64_t*>(static_cast<uint8_t*>(p) + 24); };
    void* registry = ptr(scene, 96);
    if (!registry) return false;
    void* entries = ptr(registry, 24);
    int count = i32(registry, 32);
    if (!entries || count < 0 || len(entries) > 4096 || static_cast<uint64_t>(count) > len(entries)) return false;
    void* component = nullptr;
    for (int i = 0; i < count; ++i) {
      auto* e = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(e) < 0) continue;
      void* list = *reinterpret_cast<void**>(e + 16);
      if (!list) continue;
      void* array = ptr(list, 16);
      int size = i32(list, 24);
      if (!array || size < 0 || len(array) > 4096 || static_cast<uint64_t>(size) > len(array)) return false;
      for (int j = 0; j < size; ++j) {
        void* candidate = ptr(array, 32 + j * sizeof(void*));
        if (candidate && ReadObjectClass(candidate) == component_class) {
          if (component) return false;
          component = candidate;
        }
      }
    }
    if (!component || ptr(component, 56) != scene ||
        *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(component) + 32)) return false;
    void* open = ptr(component, 120);
    if (!open) return false;
    entries = ptr(open, 24);
    count = i32(open, 32);
    if (!entries || count < 0 || len(entries) > 4096 || static_cast<uint64_t>(count) > len(entries)) return false;
    int matches = 0;
    for (int i = 0; i < count; ++i) {
      auto* e = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(e) < 0) continue;
      void* candidate = *reinterpret_cast<void**>(e + 16);
      if (!candidate || ReadObjectClass(candidate) != sale_class ||
          *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(candidate) + 32) ||
          ptr(candidate, 56) != scene || i32(candidate, 140) != 2) continue;
      if (candidate != target || ++matches != 1) return false;
    }
    return matches == 1;
  } __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
}

struct RepairState {
  int64_t ids[64];
  int count;
  uint64_t hash;
};

// This reads only the current scene's component registry and containers.
static bool ReadRepairState(void* scene, void* container_class, void* map_class,
                            void* map_config_class, void* item_class, RepairState* out) {
  if (!scene || !container_class || !map_class || !map_config_class || !item_class || !out) return false;
  __try {
    auto ptr = [](void* p, size_t o) -> void* { return *reinterpret_cast<void**>(static_cast<uint8_t*>(p) + o); };
    auto i32 = [](void* p, size_t o) -> int32_t { return *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(p) + o); };
    auto len = [](void* p) -> uint64_t { return *reinterpret_cast<uint64_t*>(static_cast<uint8_t*>(p) + 24); };
    void* registry = ptr(scene, 96);
    if (!registry) return false;
    void* entries = ptr(registry, 24);
    int count = i32(registry, 32);
    if (!entries || count < 0 || len(entries) > 4096 || static_cast<uint64_t>(count) > len(entries)) return false;
    void* container = nullptr;
    void* map = nullptr;
    for (int i = 0; i < count; ++i) {
      auto* e = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(e) < 0) continue;
      void* list = *reinterpret_cast<void**>(e + 16);
      if (!list) continue;
      void* array = ptr(list, 16);
      int size = i32(list, 24);
      if (!array || size < 0 || len(array) > 4096 || static_cast<uint64_t>(size) > len(array)) return false;
      for (int j = 0; j < size; ++j) {
        void* obj = ptr(array, 32 + j * sizeof(void*));
        if (!obj) continue;
        void* klass = ReadObjectClass(obj);
        if (klass == container_class) { if (container) return false; container = obj; }
        if (klass == map_class) { if (map) return false; map = obj; }
      }
    }
    if (!container || !map || ptr(container, 56) != scene || ptr(map, 56) != scene ||
        *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(container) + 32) ||
        *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(map) + 32)) return false;
    void* config = ptr(map, 80);
    if (!config || ReadObjectClass(config) != map_config_class ||
        *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(config) + 359) != 1) return false;
    void* dict = ptr(container, 88);
    if (!dict) return false;
    entries = ptr(dict, 24);
    count = i32(dict, 32);
    if (!entries || count < 0 || len(entries) > 4096 || static_cast<uint64_t>(count) > len(entries)) return false;
    void* bags[2] = {};
    for (int i = 0; i < count; ++i) {
      auto* e = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(e) < 0) continue;
      int64_t key = *reinterpret_cast<int64_t*>(e + 8);
      if (key == 1 || key == 2) {
        if (bags[key - 1]) return false;
        bags[key - 1] = *reinterpret_cast<void**>(e + 16);
      }
    }
    if (!bags[0] || !bags[1]) return false;
    int64_t hammer_count = 0;
    out->count = 0;
    out->hash = 14695981039346656037ULL;
    bool damaged = false;
    for (int group = 0; group < 2; ++group) {
      void* list = ptr(bags[group], 96);
      if (!list) return false;
      void* array = ptr(list, 16);
      int size = i32(list, 24);
      if (!array || size < 0 || len(array) > 600 || static_cast<uint64_t>(size) > len(array)) return false;
      for (int j = 0; j < size; ++j) {
        void* item = ptr(array, 32 + j * sizeof(void*));
        if (!item) continue;
        auto* data = static_cast<uint8_t*>(item);
        if (ReadObjectClass(item) != item_class || data[32] || ptr(item, 56) != scene || data[80] != group + 1) return false;
        int64_t id = *reinterpret_cast<int64_t*>(data + 16);
        int32_t cid = i32(item, 84);
        if (id <= 0) return false;
        if (group == 0 && cid == 416042) {
          int32_t n = i32(item, 88);
          if (n <= 0) return false;
          hammer_count += n;
        }
        if (group == 1) {
          if (out->count >= 64 || !ptr(item, 104)) return false;
          int32_t now = i32(item, 148), max = i32(item, 152);
          if (max <= 0 || now < 0 || now > max) return false;
          for (int k = 0; k < out->count; ++k) if (out->ids[k] == id) return false;
          out->ids[out->count++] = id;
          damaged |= now < max;
          uint64_t values[] = {static_cast<uint64_t>(id), static_cast<uint32_t>(cid),
                               static_cast<uint32_t>(now), static_cast<uint32_t>(max)};
          for (uint64_t value : values) { out->hash ^= value; out->hash *= 1099511628211ULL; }
        }
      }
    }
    out->hash ^= static_cast<uint64_t>(hammer_count);
    out->hash *= 1099511628211ULL;
    return hammer_count > 0 && damaged && out->count > 0;
  } __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
}

static bool RepairHeroMatches(void* scene, void* scene_class, void* unit_class, int64_t role_id) {
  __try {
    void* hero = *reinterpret_cast<void**>(static_cast<uint8_t*>(scene) + 104);
    return scene_class && unit_class && ReadObjectClass(scene) == scene_class && hero &&
      ReadObjectClass(hero) == unit_class && !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(hero) + 32) &&
      !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(hero) + 127) &&
      *reinterpret_cast<void**>(static_cast<uint8_t*>(hero) + 56) == scene &&
      *reinterpret_cast<int64_t*>(static_cast<uint8_t*>(hero) + 16) == role_id;
  } __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
}

static bool InvokeRepairAll() {
  if (!g_shared) return false;
  uint64_t scene_bits = g_shared->argument0;
  int64_t role_id = g_shared->argument1;
  unsigned long long expected_hash = 0;
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL || role_id <= 0 ||
      sscanf_s(g_shared->note, "%llu", &expected_hash) != 1) return false;
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene = reinterpret_cast<void*>(scene_bits);
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* unit_class = FindRuntimeClass(&api, domain, "Unit", "Sining");
  void* container_class = FindRuntimeClass(&api, domain, "ContainerComponent", "Sining");
  void* map_class = FindRuntimeClass(&api, domain, "MapSceneComponent", "Sining");
  void* map_config = FindRuntimeClass(&api, domain, "MapConfig", "Sining");
  void* item_class = FindRuntimeClass(&api, domain, "Item", "Sining");
  void* message_class = FindRuntimeClass(&api, domain, "ContainerMessage", "Sining");
  bool valid = RepairHeroMatches(scene, scene_class, unit_class, role_id);
  RepairState state{};
  valid = valid && ReadRepairState(scene, container_class, map_class, map_config, item_class, &state) && state.hash == expected_hash;
  void* method = message_class ? FindMethod(&api, message_class, "HeightEquipPair", 5) : nullptr;
  const char* wanted[] = {"Sining.Scene", "System.Collections.Generic.List<System.Int64>", "System.Int32", "System.Int64", "System.Action<Sining.H_M2C_HighEquipPair>"};
  bool ok = valid && method && api.gchandle_new && api.gchandle_free;
  for (uint32_t i = 0; ok && i < 5; ++i) {
    const void* type = api.method_get_param(method, i);
    const char* name = type ? api.type_get_name(type) : nullptr;
    ok = name && strcmp(name, wanted[i]) == 0;
  }
  void* list_class = ok ? api.class_from_type(api.method_get_param(method, 1)) : nullptr;
  void* list = list_class ? api.object_new(list_class) : nullptr;
  uint32_t list_handle = list ? api.gchandle_new(list, true) : 0;
  void* ctor = list_class ? FindMethod(&api, list_class, ".ctor", 0) : nullptr;
  void* add = list_class ? FindMethod(&api, list_class, "Add", 1) : nullptr;
  ok = ok && list && list_handle && ctor && add;
  if (ok) DoorInvoke(&api, ctor, list, nullptr, &ok);
  for (int i = 0; ok && i < state.count; ++i) {
    void* args[] = {&state.ids[i]};
    DoorInvoke(&api, add, list, args, &ok);
  }
  RepairState final_state{};
  if (ok) ok = RepairHeroMatches(scene, scene_class, unit_class, role_id) &&
    ReadRepairState(scene, container_class, map_class, map_config, item_class, &final_state) &&
    final_state.hash == expected_hash && final_state.count == state.count &&
    memcmp(final_state.ids, state.ids, state.count * sizeof(state.ids[0])) == 0;
  if (ok) {
    int32_t action = 0;
    int64_t npc = 0;
    void* args[] = {scene, list, &action, &npc, nullptr};
    DoorInvoke(&api, method, nullptr, args, &ok);
  }
  if (list_handle) api.gchandle_free(list_handle);
  BridgeDetachThread(api, thread);
  AppendResponse("{\"dispatched\":%s,\"mode\":\"repair_all\"}", ok ? "true" : "false");
  SetNote(ok ? "repair dispatched; verify state" : "repair rejected or invocation failed");
  return ok;
}

static bool ValidateSaleItem(void* scene, void* item, void* ui, int64_t item_id,
                             uint64_t expected_hash, void* item_class, void* ui_class,
                             void* equip_class, void* prop_class, void* numeric_class) {
  __try {
    if (!scene || !item || !item_class || !equip_class || !prop_class || !numeric_class) return false;
    auto ptr = [](void* p, size_t o) -> void* { return *reinterpret_cast<void**>(static_cast<uint8_t*>(p) + o); };
    auto i32 = [](void* p, size_t o) -> int32_t { return *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(p) + o); };
    auto len = [](void* p) -> uint64_t { return *reinterpret_cast<uint64_t*>(static_cast<uint8_t*>(p) + 24); };
    auto* data = static_cast<uint8_t*>(item);
    if (ReadObjectClass(item) != item_class || data[32] || data[80] != 1 || data[144] != 0 ||
        ptr(item, 56) != scene || *reinterpret_cast<int64_t*>(data + 16) != item_id ||
        i32(item, 88) != 1) return false;
    void* list = nullptr;
    void* array = nullptr;
    int size = 0;
    if (ui) {
      if (!ui_class || ReadObjectClass(ui) != ui_class || *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(ui) + 32) ||
          ptr(ui, 56) != scene || i32(ui, 140) != 2) return false;
      list = ptr(ui, 160);
      if (!list) return false;
      array = ptr(list, 16);
      size = i32(list, 24);
      int matches = 0;
      if (!array || size < 0 || len(array) > 600 || static_cast<uint64_t>(size) > len(array)) return false;
      for (int i = 0; i < size; ++i) if (ptr(array, 32 + i * sizeof(void*)) == item) ++matches;
      if (matches != 1) return false;
    }
    void* equip = ptr(item, 104);
    if (!equip || ReadObjectClass(equip) != equip_class) return false;
    list = ptr(equip, 152);
    if (!list) return false;
    array = ptr(list, 16);
    size = i32(list, 24);
    if (!array || size < 0 || len(array) > 64 || static_cast<uint64_t>(size) > len(array)) return false;
    uint64_t hash = 14695981039346656037ULL;
    hash = (hash ^ static_cast<uint32_t>(i32(item, 84))) * 1099511628211ULL;
    for (int i = 0; i < size; ++i) {
      void* prop = ptr(array, 32 + i * sizeof(void*));
      if (!prop || ReadObjectClass(prop) != prop_class) return false;
      void* config = ptr(prop, 88);
      if (!config || ReadObjectClass(config) != numeric_class || i32(config, 16) <= 0) return false;
      hash = (hash ^ static_cast<uint32_t>(i32(config, 16))) * 1099511628211ULL;
    }
    return hash == expected_hash;
  } __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
}

static bool HasFieldOffset(Il2CppApi* api, void* klass, const char* name, int offset);
static bool LockSuccessCode(Il2CppApi* api, void* domain, int32_t* value);
static void* FindTypedMethod(Il2CppApi* api, void* klass, const char* name,
                             const char* const* types, uint32_t count);
static bool IsDirectlySellable(Il2CppApi* api, void* domain, void* scene, void* item, void* container_class) {
  void* bag = nullptr;
  if (!BagContainsItem(scene, container_class, item, &bag)) return false;
  void* system = FindRuntimeClass(api, domain, "ItemContainerSystem", "Sining");
  const char* types[] = {"Sining.ItemContainer"};
  void* method = system ? FindTypedMethod(api, system, "GetsIsSellQuicklyItems", types, 1) : nullptr;
  if (!method) return false;
  bool ok = true;
  void* args[] = {bag};
  void* list = DoorInvoke(api, method, nullptr, args, &ok);
  if (!ok || !list) return false;
  __try {
    void* array = *reinterpret_cast<void**>(static_cast<uint8_t*>(list) + 16);
    int size = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(list) + 24);
    if (!array || size < 0 || size > 600 ||
        static_cast<uint64_t>(size) > *reinterpret_cast<uint64_t*>(static_cast<uint8_t*>(array) + 24)) return false;
    int matches = 0;
    for (int i = 0; i < size; ++i)
      if (*reinterpret_cast<void**>(static_cast<uint8_t*>(array) + 32 + i * sizeof(void*)) == item) ++matches;
    return matches == 1 && BagContainsItem(scene, container_class, item);
  } __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
}
static uint32_t g_sale_receiver = 0;
static uint32_t g_sale_callback = 0;

static bool InvokeSaleStatus() {
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api) || !api.gchandle_free || !g_sale_receiver) {
    SetNote("sale: no outstanding request or runtime unavailable"); return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* receiver_class = FindRuntimeClass(&api, domain, "H_C2M_ItemSell", "Sining");
  void* response_class = FindRuntimeClass(&api, domain, "H_M2C_ItemSell", "Sining");
  using HandleTarget = void* (*)(uint32_t);
  HMODULE game = GetModuleHandleW(L"GameAssembly.dll");
  auto get_target = game ? Resolve<HandleTarget>(game, "il2cpp_gchandle_get_target") : nullptr;
  int32_t success_code = 0;
  if (!receiver_class || !response_class || !get_target ||
      !HasFieldOffset(&api, receiver_class, "<ResponseType>k__BackingField", 16) ||
      !HasFieldOffset(&api, response_class, "<ErrorCode>k__BackingField", 24) ||
      !LockSuccessCode(&api, domain, &success_code)) {
    BridgeDetachThread(api, thread); SetNote("sale: response layout unavailable"); return false;
  }
  void* response = nullptr;
  int32_t error = -1;
  __try {
    void* receiver = get_target(g_sale_receiver);
    if (receiver && ReadObjectClass(receiver) == receiver_class)
      response = *reinterpret_cast<void**>(static_cast<uint8_t*>(receiver) + 16);
    if (response && ReadObjectClass(response) == response_class)
      error = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(response) + 24);
    else response = nullptr;
  } __except (EXCEPTION_EXECUTE_HANDLER) { response = nullptr; }
  if (!response) {
    AppendResponse("{\"state\":\"pending\"}");
    BridgeDetachThread(api, thread); SetNote("sale: waiting for response"); return true;
  }
  api.gchandle_free(g_sale_callback);
  api.gchandle_free(g_sale_receiver);
  g_sale_callback = g_sale_receiver = 0;
  AppendResponse("{\"state\":\"responded\",\"error_code\":%d,\"success\":%s}", error,
                 error == success_code ? "true" : "false");
  BridgeDetachThread(api, thread); SetNote("sale: response observed"); return true;
}

static bool InvokeSellItem() {
  if (!g_shared) return false;
  uint64_t scene_bits = g_shared->argument0;
  uint64_t item_bits = static_cast<uint64_t>(g_shared->argument1);
  unsigned long long ui_bits = 0, fingerprint = 0;
  long long role_id = 0, item_id = 0;
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL ||
      item_bits < 0x10000 || item_bits >= 0x0000800000000000ULL ||
      sscanf_s(g_shared->note, "%lld,%lld,%llu,%llu", &role_id, &item_id, &ui_bits, &fingerprint) != 4 ||
      role_id <= 0 || item_id <= 0 || (ui_bits && (ui_bits < 0x10000 || ui_bits >= 0x0000800000000000ULL))) return false;
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene = reinterpret_cast<void*>(scene_bits);
  void* item = reinterpret_cast<void*>(item_bits);
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* unit_class = FindRuntimeClass(&api, domain, "Unit", "Sining");
  void* container_class = FindRuntimeClass(&api, domain, "ContainerComponent", "Sining");
  void* item_class = FindRuntimeClass(&api, domain, "Item", "Sining");
  void* ui_class = FindRuntimeClass(&api, domain, "UISellInBulkScene", "Sining");
  void* ui_component_class = FindRuntimeClass(&api, domain, "UIComponent", "Sining");
  void* equip_class = FindRuntimeClass(&api, domain, "Equip", "Sining");
  void* prop_class = FindRuntimeClass(&api, domain, "ItemEquipProperItem", "Sining");
  void* numeric_class = FindRuntimeClass(&api, domain, "NumericConfig", "Sining");
  void* message_class = FindRuntimeClass(&api, domain, "ShopMessage", "Sining");
  bool valid = false;
  __try {
    void* hero = *reinterpret_cast<void**>(static_cast<uint8_t*>(scene) + 104);
    valid = scene_class && unit_class && ReadObjectClass(scene) == scene_class && hero &&
      ReadObjectClass(hero) == unit_class && !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(hero) + 32) &&
      *reinterpret_cast<void**>(static_cast<uint8_t*>(hero) + 56) == scene &&
      *reinterpret_cast<int64_t*>(static_cast<uint8_t*>(hero) + 16) == role_id;
  } __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  valid = valid && BagContainsItem(scene, container_class, item) &&
    (ui_bits ? IsCurrentSaleWindow(scene, reinterpret_cast<void*>(ui_bits), ui_component_class, ui_class)
             : IsDirectlySellable(&api, domain, scene, item, container_class)) &&
    ValidateSaleItem(scene, item, reinterpret_cast<void*>(ui_bits), item_id, fingerprint,
                     item_class, ui_class, equip_class, prop_class, numeric_class);
  void* method = nullptr;
  if (message_class) {
    void* it = nullptr;
    while (void* m = api.class_get_methods(message_class, &it)) {
      const char* n = api.method_get_name(m);
      if (!n || strcmp(n, "SellGoods") || api.method_get_param_count(m) != 5) continue;
      const char* wanted[] = {"Sining.Scene", "System.Int64", "System.Collections.Generic.List<System.Int64>",
                              "System.Collections.Generic.List<System.Int32>", "System.Action<Sining.H_M2C_ItemSell>"};
      bool match = true;
      for (uint32_t i = 0; match && i < 5; ++i) {
        const void* type = api.method_get_param(m, i);
        const char* type_name = type ? api.type_get_name(type) : nullptr;
        match = type_name && strcmp(type_name, wanted[i]) == 0;
      }
      if (match) { method = m; break; }
    }
  }
  bool ok = valid && method && api.gchandle_new && api.gchandle_free && !g_sale_receiver;
  void* receiver_class = FindRuntimeClass(&api, domain, "H_C2M_ItemSell", "Sining");
  void* response_class = FindRuntimeClass(&api, domain, "H_M2C_ItemSell", "Sining");
  void* delegate_class = FindRuntimeClass(&api, domain, "Delegate", "System");
  const char* create_types[] = {"System.Type", "System.Object", "System.String"};
  const char* response_arg[] = {"Sining.H_M2C_ItemSell"};
  void* create = delegate_class ? FindTypedMethod(&api, delegate_class, "CreateDelegate", create_types, 3) : nullptr;
  const void* callback_type = method ? api.method_get_param(method, 4) : nullptr;
  void* type_obj = callback_type ? api.type_get_object(callback_type) : nullptr;
  void* receiver = ok && receiver_class ? api.object_new(receiver_class) : nullptr;
  uint32_t receiver_handle = receiver ? api.gchandle_new(receiver, true) : 0;
  void* name = api.string_new("set_ResponseType");
  void* receiver_ctor = receiver_class ? FindMethod(&api, receiver_class, ".ctor", 0) : nullptr;
  ok = ok && receiver_class && response_class && create && type_obj && receiver_handle && name && receiver_ctor &&
    HasFieldOffset(&api, receiver_class, "<ResponseType>k__BackingField", 16) &&
    HasFieldOffset(&api, response_class, "<ErrorCode>k__BackingField", 24);
  if (ok) DoorInvoke(&api, receiver_ctor, receiver, nullptr, &ok);
  void* create_args[] = {type_obj, receiver, name};
  void* callback = ok ? DoorInvoke(&api, create, nullptr, create_args, &ok) : nullptr;
  uint32_t callback_handle = callback ? api.gchandle_new(callback, true) : 0;
  void* response_test = ok && response_class ? api.object_new(response_class) : nullptr;
  uint32_t test_handle = response_test ? api.gchandle_new(response_test, true) : 0;
  void* action_class = callback_type ? api.class_from_type(callback_type) : nullptr;
  void* invoke = action_class ? FindTypedMethod(&api, action_class, "Invoke", response_arg, 1) : nullptr;
  void* setter = receiver_class ? FindTypedMethod(&api, receiver_class, "set_ResponseType", response_arg, 1) : nullptr;
  ok = ok && callback_handle && test_handle && invoke && setter;
  void* invoke_args[] = {response_test};
  if (ok) DoorInvoke(&api, invoke, callback, invoke_args, &ok);
  __try { ok = ok && *reinterpret_cast<void**>(static_cast<uint8_t*>(receiver) + 16) == response_test; }
  __except (EXCEPTION_EXECUTE_HANDLER) { ok = false; }
  void* clear_args[] = {nullptr};
  if (ok) DoorInvoke(&api, setter, receiver, clear_args, &ok);
  __try { ok = ok && *reinterpret_cast<void**>(static_cast<uint8_t*>(receiver) + 16) == nullptr; }
  __except (EXCEPTION_EXECUTE_HANDLER) { ok = false; }
  if (test_handle) api.gchandle_free(test_handle);
  void* id_class = ok ? api.class_from_type(api.method_get_param(method, 2)) : nullptr;
  void* count_class = ok ? api.class_from_type(api.method_get_param(method, 3)) : nullptr;
  void* ids = id_class ? api.object_new(id_class) : nullptr;
  uint32_t ids_handle = ids ? api.gchandle_new(ids, true) : 0;
  void* counts = ids_handle && count_class ? api.object_new(count_class) : nullptr;
  uint32_t counts_handle = counts ? api.gchandle_new(counts, true) : 0;
  void* id_ctor = id_class ? FindMethod(&api, id_class, ".ctor", 0) : nullptr;
  void* count_ctor = count_class ? FindMethod(&api, count_class, ".ctor", 0) : nullptr;
  void* id_add = id_class ? FindMethod(&api, id_class, "Add", 1) : nullptr;
  void* count_add = count_class ? FindMethod(&api, count_class, "Add", 1) : nullptr;
  ok = ok && ids && ids_handle && counts && counts_handle && id_ctor && count_ctor && id_add && count_add;
  if (ok) DoorInvoke(&api, id_ctor, ids, nullptr, &ok);
  if (ok) DoorInvoke(&api, count_ctor, counts, nullptr, &ok);
  int64_t id = item_id, npc = 0;
  int32_t quantity = 1;
  if (ok) { void* a[] = {&id}; DoorInvoke(&api, id_add, ids, a, &ok); }
  if (ok) { void* a[] = {&quantity}; DoorInvoke(&api, count_add, counts, a, &ok); }
  if (ok) ok = BagContainsItem(scene, container_class, item) &&
    (ui_bits ? IsCurrentSaleWindow(scene, reinterpret_cast<void*>(ui_bits), ui_component_class, ui_class)
             : IsDirectlySellable(&api, domain, scene, item, container_class)) &&
    ValidateSaleItem(scene, item, reinterpret_cast<void*>(ui_bits), item_id, fingerprint,
                     item_class, ui_class, equip_class, prop_class, numeric_class);
  if (ok) {
    g_sale_receiver = receiver_handle; g_sale_callback = callback_handle;
    void* a[] = {scene, &npc, ids, counts, callback}; DoorInvoke(&api, method, nullptr, a, &ok);
  } else {
    if (callback_handle) api.gchandle_free(callback_handle);
    if (receiver_handle) api.gchandle_free(receiver_handle);
  }
  if (counts_handle) api.gchandle_free(counts_handle);
  if (ids_handle) api.gchandle_free(ids_handle);
  BridgeDetachThread(api, thread);
  bool retained = g_sale_receiver != 0;
  AppendResponse("{\"dispatched\":%s,\"state\":\"%s\"}", ok ? "true" : "false", ok ? "dispatched" : (retained ? "unknown" : "rejected"));
  SetNote(ok ? "sale dispatched; inspect response" : "sale rejected or invocation failed");
  return true;  // rejected means no invocation occurred; unknown retains its callback.
}

// 只允许锁定仍属于当前场景背包的装备；解锁不由此入口提供。
static void* FindCurrentGoodsTips(void* scene, void* component_class, void* tips_class, void* item) {
  if (!scene || !component_class || !tips_class || !item) return nullptr;
  __try {
    auto ptr = [](void* p, size_t o) -> void* { return *reinterpret_cast<void**>(static_cast<uint8_t*>(p) + o); };
    auto i32 = [](void* p, size_t o) -> int32_t { return *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(p) + o); };
    auto len = [](void* p) -> uint64_t { return *reinterpret_cast<uint64_t*>(static_cast<uint8_t*>(p) + 24); };
    void* registry = ptr(scene, 96);
    if (!registry) return nullptr;
    void* entries = ptr(registry, 24);
    int count = i32(registry, 32);
    if (!entries || count < 0 || len(entries) > 4096 || static_cast<uint64_t>(count) > len(entries)) return nullptr;
    void* component = nullptr;
    for (int i = 0; i < count; ++i) {
      auto* e = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(e) < 0) continue;
      void* list = *reinterpret_cast<void**>(e + 16);
      if (!list) continue;
      void* array = ptr(list, 16);
      int size = i32(list, 24);
      if (!array || size < 0 || len(array) > 4096 || static_cast<uint64_t>(size) > len(array)) return nullptr;
      for (int j = 0; j < size; ++j) {
        void* obj = ptr(array, 32 + j * sizeof(void*));
        if (obj && ReadObjectClass(obj) == component_class) {
          if (component) return nullptr;
          component = obj;
        }
      }
    }
    if (!component || ptr(component, 56) != scene || *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(component) + 32)) return nullptr;
    void* dict = ptr(component, 120);
    if (!dict) return nullptr;
    entries = ptr(dict, 24);
    count = i32(dict, 32);
    if (!entries || count < 0 || len(entries) > 4096 || static_cast<uint64_t>(count) > len(entries)) return nullptr;
    void* found = nullptr;
    for (int i = 0; i < count; ++i) {
      auto* e = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(e) < 0) continue;
      void* obj = *reinterpret_cast<void**>(e + 16);
      if (!obj || ReadObjectClass(obj) != tips_class || *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(obj) + 32) ||
          ptr(obj, 56) != scene || i32(obj, 140) != 2) continue;
      if (found || ptr(obj, 168) != item) return nullptr;
      found = obj;
    }
    return found;
  } __except (EXCEPTION_EXECUTE_HANDLER) { return nullptr; }
}

static bool InvokeBagLock() {
  if (!g_shared) return false;
  const uint64_t scene_bits = g_shared->argument0;
  const uint64_t item_bits = static_cast<uint64_t>(g_shared->argument1);
  long long expected = 0;
  long long expected_role = 0;
  if (sscanf_s(g_shared->note, "%lld,%lld", &expected, &expected_role) != 2 ||
      expected <= 0 || expected_role <= 0 ||
      scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL ||
      item_bits < 0x10000 || item_bits >= 0x0000800000000000ULL) {
    SetNote("bag lock rejected: invalid arguments");
    return false;
  }
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene = reinterpret_cast<void*>(scene_bits);
  void* item = reinterpret_cast<void*>(item_bits);
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* unit_class = FindRuntimeClass(&api, domain, "Unit", "Sining");
  void* item_class = FindRuntimeClass(&api, domain, "Item", "Sining");
  void* container_class = FindRuntimeClass(&api, domain, "ContainerComponent", "Sining");
  void* ui_class = FindRuntimeClass(&api, domain, "UIComponent", "Sining");
  void* tips_class = FindRuntimeClass(&api, domain, "UIGoodsTipsMainScene", "Sining");
  bool valid = false;
  __try {
    auto* data = static_cast<uint8_t*>(item);
    void* hero = *reinterpret_cast<void**>(static_cast<uint8_t*>(scene) + 104);
    valid = scene_class && unit_class && item_class && ReadObjectClass(scene) == scene_class &&
      hero && ReadObjectClass(hero) == unit_class &&
      !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(hero) + 32) &&
      *reinterpret_cast<void**>(static_cast<uint8_t*>(hero) + 56) == scene &&
      *reinterpret_cast<int64_t*>(static_cast<uint8_t*>(hero) + 16) == expected_role &&
      ReadObjectClass(item) == item_class && !data[32] &&
      *reinterpret_cast<void**>(data + 56) == scene &&
      *reinterpret_cast<int64_t*>(data + 16) == expected &&
      data[80] == 1 &&
      *reinterpret_cast<void**>(data + 104) != nullptr && data[144] == 0;
  } __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  valid = valid && BagContainsItem(scene, container_class, item);
  void* tips = valid ? FindCurrentGoodsTips(scene, ui_class, tips_class, item) : nullptr;
  void* method = tips_class ? FindMethod(&api, tips_class, "UnLock", 0) : nullptr;
  bool ok = valid && tips && method;
  if (ok) DoorInvoke(&api, method, tips, nullptr, &ok);
  BridgeDetachThread(api, thread);
  AppendResponse("{\"dispatched\":%s,\"mode\":\"bag_lock\"}", ok ? "true" : "false");
  SetNote(ok ? "bag lock dispatched; verify server state" : "bag lock rejected or invocation failed");
  return ok;
}

// One outstanding request per process. Keep the managed receiver alive until a
// response is observed; an unknown outcome must never trigger another request.
static uint32_t g_lock_receiver = 0;
static uint32_t g_lock_callback = 0;
static void* g_lock_scene = nullptr;
static void* g_lock_item = nullptr;
static int64_t g_lock_item_id = 0;
static int64_t g_lock_role_id = 0;

static bool HasFieldOffset(Il2CppApi* api, void* klass, const char* name, int offset) {
  void* it = nullptr;
  while (void* field = api->class_get_fields(klass, &it)) {
    const char* n = api->field_get_name(field);
    if (n && strcmp(n, name) == 0) return api->field_get_offset(field) == offset;
  }
  return false;
}

static bool LockSuccessCode(Il2CppApi* api, void* domain, int32_t* value) {
  void* klass = FindRuntimeClass(api, domain, "RequestResult", "Sining");
  if (!klass || !api->class_get_static_field_data || !api->field_get_flags) return false;
  void* it = nullptr;
  while (void* field = api->class_get_fields(klass, &it)) {
    const char* name = api->field_get_name(field);
    if (!name || strcmp(name, "SUCCESS") || !(api->field_get_flags(field) & 0x10)) continue;
    int32_t offset = api->field_get_offset(field);
    __try {
      void* data = api->class_get_static_field_data(klass);
      if (!data || offset < 0) return false;
      *value = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(data) + offset);
      return true;
    } __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
  }
  return false;
}

static void* FindTypedMethod(Il2CppApi* api, void* klass, const char* name,
                             const char* const* types, uint32_t count) {
  void* it = nullptr;
  while (void* method = api->class_get_methods(klass, &it)) {
    const char* n = api->method_get_name(method);
    if (!n || strcmp(n, name) || api->method_get_param_count(method) != count) continue;
    bool match = true;
    for (uint32_t i = 0; i < count; ++i) {
      const void* type = api->method_get_param(method, i);
      const char* actual = type ? api->type_get_name(type) : nullptr;
      if (!actual || strcmp(actual, types[i])) { match = false; break; }
    }
    if (match) return method;
  }
  return nullptr;
}

static bool LockItemMatches(void* scene, void* item, int64_t item_id, int64_t role_id,
                            void* scene_class, void* unit_class, void* item_class,
                            void* container_class) {
  bool valid = false;
  __try {
    auto* data = static_cast<uint8_t*>(item);
    valid = RepairHeroMatches(scene, scene_class, unit_class, role_id) && item_class &&
      item && ReadObjectClass(item) == item_class && !data[32] && data[80] == 1 &&
      *reinterpret_cast<void**>(data + 56) == scene &&
      *reinterpret_cast<int64_t*>(data + 16) == item_id &&
      *reinterpret_cast<void**>(data + 104) != nullptr && data[144] == 0;
  } __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  return valid && BagContainsItem(scene, container_class, item);
}

static bool InvokeBagLockDirect(bool poll) {
  if (!g_shared) return false;
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api) || !api.class_from_type || !api.gchandle_new || !api.gchandle_free) {
    SetNote("direct lock: required runtime APIs unavailable"); return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* receiver_class = FindRuntimeClass(&api, domain, "H_C2M_LockItem", "Sining");
  void* response_class = FindRuntimeClass(&api, domain, "H_M2C_LockItem", "Sining");
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* unit_class = FindRuntimeClass(&api, domain, "Unit", "Sining");
  void* item_class = FindRuntimeClass(&api, domain, "Item", "Sining");
  void* container_class = FindRuntimeClass(&api, domain, "ContainerComponent", "Sining");
  bool layout = receiver_class && response_class && item_class &&
    HasFieldOffset(&api, receiver_class, "<ResponseType>k__BackingField", 16) &&
    HasFieldOffset(&api, response_class, "<ErrorCode>k__BackingField", 24) &&
    HasFieldOffset(&api, item_class, "<isLock>k__BackingField", 144);
  using HandleTarget = void* (*)(uint32_t);
  HMODULE game = GetModuleHandleW(L"GameAssembly.dll");
  auto get_target = game ? Resolve<HandleTarget>(game, "il2cpp_gchandle_get_target") : nullptr;
  if (!layout || !get_target) {
    BridgeDetachThread(api, thread); SetNote("direct lock: response layout unavailable"); return false;
  }
  int32_t success_code = 0;
  if (!LockSuccessCode(&api, domain, &success_code)) {
    BridgeDetachThread(api, thread); SetNote("direct lock: success code unavailable"); return false;
  }
  if (poll) {
    if (!g_lock_receiver) {
      BridgeDetachThread(api, thread); SetNote("direct lock: no outstanding request"); return false;
    }
    void* receiver = get_target(g_lock_receiver);
    void* response = nullptr;
    int32_t error = -1;
    __try {
      if (receiver && ReadObjectClass(receiver) == receiver_class)
        response = *reinterpret_cast<void**>(static_cast<uint8_t*>(receiver) + 16);
      if (response && ReadObjectClass(response) == response_class)
        error = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(response) + 24);
      else response = nullptr;
    } __except (EXCEPTION_EXECUTE_HANDLER) { response = nullptr; }
    if (!response) {
      AppendResponse("{\"state\":\"pending\"}");
      BridgeDetachThread(api, thread); SetNote("direct lock: waiting for response"); return true;
    }
    bool synced = false;
    if (error == success_code && LockItemMatches(g_lock_scene, g_lock_item, g_lock_item_id, g_lock_role_id,
                                     scene_class, unit_class, item_class, container_class)) {
      const char* setter_types[] = {"System.Boolean"};
      void* setter = FindTypedMethod(&api, item_class, "set_isLock", setter_types, 1);
      uint8_t locked = 1;
      void* args[] = {&locked};
      bool ok = setter != nullptr;
      if (ok) DoorInvoke(&api, setter, g_lock_item, args, &ok);
      __try { synced = ok && *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(g_lock_item) + 144) == 1; }
      __except (EXCEPTION_EXECUTE_HANDLER) { synced = false; }
    }
    api.gchandle_free(g_lock_callback);
    api.gchandle_free(g_lock_receiver);
    g_lock_callback = 0;
    g_lock_receiver = 0;
    AppendResponse("{\"state\":\"responded\",\"error_code\":%d,\"success\":%s,\"synced\":%s}", error, error == success_code ? "true" : "false", synced ? "true" : "false");
    BridgeDetachThread(api, thread); SetNote("direct lock: response observed"); return true;
  }
  long long id = 0, role = 0;
  void* scene = reinterpret_cast<void*>(g_shared->argument0);
  void* item = reinterpret_cast<void*>(g_shared->argument1);
  if (g_lock_receiver || sscanf_s(g_shared->note, "%lld,%lld", &id, &role) != 2 || id <= 0 || role <= 0 ||
      !LockItemMatches(scene, item, id, role, scene_class, unit_class, item_class, container_class)) {
    BridgeDetachThread(api, thread); SetNote("direct lock rejected: pending request or invalid item"); return false;
  }
  void* message_class = FindRuntimeClass(&api, domain, "ContainerMessage", "Sining");
  void* delegate_class = FindRuntimeClass(&api, domain, "Delegate", "System");
  const char* lock_types[] = {"Sining.Scene", "System.Int64", "System.Boolean", "System.Action<Sining.H_M2C_LockItem>"};
  const char* create_types[] = {"System.Type", "System.Object", "System.String"};
  void* method = message_class ? FindTypedMethod(&api, message_class, "UnLock", lock_types, 4) : nullptr;
  void* create = delegate_class ? FindTypedMethod(&api, delegate_class, "CreateDelegate", create_types, 3) : nullptr;
  const void* callback_type = method ? api.method_get_param(method, 3) : nullptr;
  void* type_obj = callback_type ? api.type_get_object(callback_type) : nullptr;
  void* receiver = api.object_new(receiver_class);
  uint32_t receiver_handle = receiver ? api.gchandle_new(receiver, true) : 0;
  void* name = api.string_new("set_ResponseType");
  bool ok = method && create && type_obj && receiver_handle && name;
  void* ctor = FindMethod(&api, receiver_class, ".ctor", 0);
  if (ok) DoorInvoke(&api, ctor, receiver, nullptr, &ok);
  void* create_args[] = {type_obj, receiver, name};
  void* callback = ok ? DoorInvoke(&api, create, nullptr, create_args, &ok) : nullptr;
  uint32_t callback_handle = callback ? api.gchandle_new(callback, true) : 0;
  // Exercise the actual delegate on a local synthetic response before sending.
  // This checks HybridCLR delegate construction without touching network state.
  void* response_test = api.object_new(response_class);
  uint32_t test_handle = response_test ? api.gchandle_new(response_test, true) : 0;
  void* action_class = callback_type ? api.class_from_type(callback_type) : nullptr;
  const char* response_arg[] = {"Sining.H_M2C_LockItem"};
  void* invoke = action_class ? FindTypedMethod(&api, action_class, "Invoke", response_arg, 1) : nullptr;
  void* setter = FindTypedMethod(&api, receiver_class, "set_ResponseType", response_arg, 1);
  ok = ok && callback_handle && test_handle && invoke && setter;
  void* invoke_args[] = {response_test};
  if (ok) DoorInvoke(&api, invoke, callback, invoke_args, &ok);
  __try {
    ok = ok && *reinterpret_cast<void**>(static_cast<uint8_t*>(receiver) + 16) == response_test;
  } __except (EXCEPTION_EXECUTE_HANDLER) { ok = false; }
  void* clear_args[] = {nullptr};
  if (ok) DoorInvoke(&api, setter, receiver, clear_args, &ok);
  __try {
    ok = ok && *reinterpret_cast<void**>(static_cast<uint8_t*>(receiver) + 16) == nullptr;
  } __except (EXCEPTION_EXECUTE_HANDLER) { ok = false; }
  if (test_handle) api.gchandle_free(test_handle);
  ok = ok && callback_handle && LockItemMatches(scene, item, id, role, scene_class, unit_class, item_class, container_class);
  if (!ok) {
    if (callback_handle) api.gchandle_free(callback_handle);
    if (receiver_handle) api.gchandle_free(receiver_handle);
    BridgeDetachThread(api, thread); SetNote("direct lock rejected: callback setup failed"); return false;
  }
  // Retain even if invoke fails: the request could already be in flight.
  g_lock_receiver = receiver_handle; g_lock_scene = scene; g_lock_item = item;
  g_lock_callback = callback_handle;
  g_lock_item_id = id; g_lock_role_id = role;
  uint8_t desired = 1;
  void* args[] = {scene, &id, &desired, callback};
  DoorInvoke(&api, method, nullptr, args, &ok);
  AppendResponse("{\"state\":\"%s\"}", ok ? "dispatched" : "unknown");
  BridgeDetachThread(api, thread); SetNote("direct lock: inspect response; do not retry"); return true;
}

// One narrowly scoped research request. The caller must capture its RPC before
// invoking this and must never retry on an unknown outcome.
static bool g_battle_synthesis_research_attempted = false;
static bool InvokeBattleSynthesisResearch() {
  if (!g_shared) return false;
  ClearResponse();
  if (g_battle_synthesis_research_attempted || !g_shared->packet_enabled ||
      g_shared->packet_hook_status != 3 || !g_shared->packet_reserved) {
    SetNote("synthesis: already attempted or RPC capture unavailable"); return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) { SetNote("synthesis: runtime unavailable"); return false; }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) { SetNote("synthesis: thread unavailable"); return false; }
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* session_class = FindRuntimeClass(&api, domain, "Session", "Sining");
  void* request_class = FindRuntimeClass(&api, domain, "H_C2M_SynthesisItem", "Sining");
  void* scene = reinterpret_cast<void*>(g_shared->argument0);
  bool valid = scene_class && session_class && request_class &&
    HasFieldOffset(&api, scene_class, "<Session>k__BackingField", 120) &&
    HasFieldOffset(&api, request_class, "<ItemId>k__BackingField", 32) &&
    HasFieldOffset(&api, request_class, "<Count>k__BackingField", 36) &&
    HasFieldOffset(&api, request_class, "<IsBind>k__BackingField", 40);
  void* session = nullptr;
  __try {
    if (valid && scene && ReadObjectClass(scene) == scene_class) {
      session = *reinterpret_cast<void**>(static_cast<uint8_t*>(scene) + 120);
      valid = session && ReadObjectClass(session) == session_class &&
        !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(session) + 32) &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 40) == scene &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 56) == scene &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 120) &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 128);
    } else valid = false;
  } __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  const char* call_types[] = {"Sining.IRequest", "System.Action<Sining.IResponse,Sining.Session>"};
  void* call = valid ? FindTypedMethod(&api, session_class, "Call", call_types, 2) : nullptr;
  void* ctor = valid ? FindMethod(&api, request_class, ".ctor", 0) : nullptr;
  void* request = call && ctor ? api.object_new(request_class) : nullptr;
  bool ok = request != nullptr;
  if (ok) DoorInvoke(&api, ctor, request, nullptr, &ok);
  __try {
    if (ok) {
      *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(request) + 32) = 661004;
      *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(request) + 36) = 1;
      *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(request) + 40) = 1;
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) { ok = false; }
  if (!ok) { BridgeDetachThread(api, thread); SetNote("synthesis: validation failed before send"); return false; }
  void* args[] = {request, nullptr};
  g_battle_synthesis_research_attempted = true;
  DoorInvoke(&api, call, session, args, &ok);
  AppendResponse("{\"state\":\"%s\"}", ok ? "dispatched" : "unknown");
  BridgeDetachThread(api, thread);
  SetNote("synthesis: inspect RPC; do not retry");
  return true;
}

static bool InvokeBattleSynthesis() {
  if (!g_shared) return false;
  ClearResponse();
  const int32_t config = static_cast<int32_t>(g_shared->argument1);
  int32_t count = 0;
  const bool remote = g_shared->argument2 == 15;
  int bind = 1;
  if ((remote ? sscanf_s(g_shared->note, "%d %d", &count, &bind) != 2 :
                sscanf_s(g_shared->note, "%d", &count) != 1) || (bind != 0 && bind != 1)) return false;
  int max_count = 0;
  switch (config) {
    // 积分券商品：具体限购由 Python 侧按客户端配置校验，这里只校验已知商品并放宽上限，
    // 避免游戏限购调整后桥接仍用旧上限把合法数量拒掉。
    case 331003: case 331004: case 331005: case 331006: case 331007:
    case 331008: case 331012: case 331013:
    case 333001: case 333002: case 333003: case 333004: case 333005:
    case 333006: case 333007: case 333008: case 333009: case 333010:
    case 334001: case 334002: case 334003: case 334004: case 334005:
    case 334006: case 334007: case 334008: case 334009: case 334010:
    case 334011: case 334012: case 334013: max_count = 999; break;
    case 661003: case 661004: case 661005: case 661006: case 661007: max_count = 6; break;
    case 661008: max_count = 5; break;
    case 661017: case 661018: max_count = 37; break;
    default: break;
  }
  if (remote) {
    max_count = 0;
    switch (config) {
      case 1002: case 1003: case 1004: case 1005: case 1006: case 1007: case 1008: case 1009:
      case 1010: case 1011: case 1012: case 2002: case 2003: case 2004: case 2005: case 2006:
      case 2007: case 2008: case 2009: case 2010: case 2011: case 2012: case 3002: case 3003:
      case 3004: case 3005: case 3006: case 3007: case 3008: case 3009: case 3010: case 3011:
      case 3012: case 4002: case 4003: case 4004: case 4005: case 4006: case 4007: case 4008:
      case 4009: case 4010: case 4011: case 4012: case 5002: case 5003: case 5004: case 5005:
      case 5006: case 5007: case 5008: case 5009: case 5010: case 5011: case 5012: case 6002:
      case 6003: case 6004: case 6005: case 6006: case 6007: case 6008: case 6009: case 6010:
      case 6011: case 6012: case 7002: case 7003: case 7004: case 7005: case 7006: case 7007:
      case 7008: case 7009: case 7010: case 7011: case 7012: case 8002: case 8003: case 8004:
      case 8005: case 8006: case 8007: case 8008: case 8009: case 8010: case 8011: case 8012:
      case 9002: case 9003: case 9004: case 9005: case 9006: case 9007: case 9008: case 9009:
      case 9010: case 9011: case 9012: case 132001: case 132002: case 132003: case 132004: case 132005:
      case 132006: case 132007: case 132008: case 132009: case 132010: case 152001: case 152002: case 152003:
      case 152004: case 152005: case 152006: case 152007: case 152008: case 152009: case 152010: case 152011:
      case 152012: case 152013: case 152014: case 152015: case 152016: case 152017: case 152018: case 152019:
      case 152020: case 152021: case 152022: case 152023: case 152024: case 152025: case 152026: case 152027:
      case 152028: case 152029: case 152030: case 152031: case 152032:
        max_count = 99; break;
      case 301001: case 301002: case 301003: case 301004: case 301005:
        max_count = 999; break;
      default: break;
    }
  }
  if (!max_count || count <= 0 || count > max_count) {
    SetNote("synthesis rejected: invalid product or quantity"); return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* session_class = FindRuntimeClass(&api, domain, "Session", "Sining");
  void* request_class = FindRuntimeClass(&api, domain, "H_C2M_SynthesisItem", "Sining");
  void* scene = reinterpret_cast<void*>(g_shared->argument0);
  bool valid = scene_class && session_class && request_class &&
    HasFieldOffset(&api, scene_class, "<Session>k__BackingField", 120) &&
    HasFieldOffset(&api, request_class, "<ItemId>k__BackingField", 32) &&
    HasFieldOffset(&api, request_class, "<Count>k__BackingField", 36) &&
    HasFieldOffset(&api, request_class, "<IsBind>k__BackingField", 40);
  void* session = nullptr;
  __try {
    if (valid && scene && ReadObjectClass(scene) == scene_class &&
        !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(scene) + 32)) {
      session = *reinterpret_cast<void**>(static_cast<uint8_t*>(scene) + 120);
      valid = session && ReadObjectClass(session) == session_class &&
        !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(session) + 32) &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 40) == scene &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 56) == scene &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 120) &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 128);
    } else valid = false;
  } __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  const char* types[] = {"Sining.IRequest", "System.Action<Sining.IResponse,Sining.Session>"};
  void* call = valid ? FindTypedMethod(&api, session_class, "Call", types, 2) : nullptr;
  void* ctor = valid ? FindMethod(&api, request_class, ".ctor", 0) : nullptr;
  void* request = call && ctor ? api.object_new(request_class) : nullptr;
  bool ok = request != nullptr;
  if (ok) DoorInvoke(&api, ctor, request, nullptr, &ok);
  __try {
    if (ok) {
      *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(request) + 32) = config;
      *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(request) + 36) = count;
      *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(request) + 40) = bind;
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) { ok = false; }
  if (!ok) { BridgeDetachThread(api, thread); SetNote("synthesis rejected before dispatch"); return false; }
  void* args[] = {request, nullptr};
  DoorInvoke(&api, call, session, args, &ok);
  AppendResponse("{\"state\":\"%s\"}", ok ? "dispatched" : "unknown");
  BridgeDetachThread(api, thread);
  SetNote("synthesis request attempted; do not retry on unknown");
  return true;
}

static bool InvokeRemoteGroceryBuy() {
  if (!g_shared) return false;
  ClearResponse();
  const int32_t config = static_cast<int32_t>(g_shared->argument1);
  int32_t count = 0;
  int64_t npc = 0;
  if (sscanf_s(g_shared->note, "%d %lld", &count, &npc) != 2 || count < 1 || count > 999 || npc <= 0) return false;
  switch (config) {
    case 90040202: case 90040203: case 90040204: case 90040206: case 90040207: case 90040208:
    case 91040203: case 91040204: case 91040206: case 91040207: case 91040208: break;
    default: SetNote("grocery: unknown product"); return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* session_class = FindRuntimeClass(&api, domain, "Session", "Sining");
  void* message_class = FindRuntimeClass(&api, domain, "ShopMessage", "Sining");
  void* scene = reinterpret_cast<void*>(g_shared->argument0);
  bool valid = false;
  __try {
    if (scene && scene_class && session_class && ReadObjectClass(scene) == scene_class &&
        !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(scene) + 32)) {
      void* session = *reinterpret_cast<void**>(static_cast<uint8_t*>(scene) + 120);
      valid = session && ReadObjectClass(session) == session_class &&
        !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(session) + 32) &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 40) == scene &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 56) == scene &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 120) &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 128);
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  const char* types[] = {"Sining.Scene", "System.Int32", "System.Int32", "System.Int64", "System.Action<Sining.H_M2C_ItemBuy>"};
  void* method = valid && message_class ? FindTypedMethod(&api, message_class, "BuyGoods", types, 5) : nullptr;
  if (!method) { BridgeDetachThread(api, thread); SetNote("grocery: scene or method unavailable"); return false; }
  void* args[] = {scene, const_cast<int32_t*>(&config), &count, &npc, nullptr};
  bool ok = true;
  DoorInvoke(&api, method, nullptr, args, &ok);
  AppendResponse("{\"state\":\"%s\"}", ok ? "dispatched" : "unknown");
  BridgeDetachThread(api, thread);
  SetNote("grocery request attempted; inspect game result");
  return true;
}

static bool InvokePrivilegeClaimResearch() {
  if (!g_shared) return false;
  ClearResponse();
  const int32_t config = static_cast<int32_t>(g_shared->argument1);
  if (config < 101 || config > 104) { SetNote("privilege claim: invalid config"); return false; }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* message_class = FindRuntimeClass(&api, domain, "SkinMallMessage", "Sining");
  void* scene = reinterpret_cast<void*>(g_shared->argument0);
  bool valid = false;
  __try {
    valid = scene && scene_class && ReadObjectClass(scene) == scene_class &&
      !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(scene) + 32);
  } __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  const char* types[] = {"Sining.Scene", "System.Int32", "System.Action<Sining.H_M2C_ReceiveVipDailyReward>"};
  void* method = valid && message_class ? FindTypedMethod(&api, message_class, "ReceiveVipDailyReward", types, 3) : nullptr;
  if (!method) { BridgeDetachThread(api, thread); SetNote("privilege claim: invalid scene or method"); return false; }
  void* args[] = {scene, const_cast<int32_t*>(&config), nullptr};
  bool ok = true;
  DoorInvoke(&api, method, nullptr, args, &ok);
  AppendResponse("{\"state\":\"%s\"}", ok ? "dispatched" : "unknown");
  BridgeDetachThread(api, thread);
  SetNote("privilege claim attempted; do not retry on unknown");
  return true;
}

static bool InvokeMailClaimAll() {
  if (!g_shared) return false;
  ClearResponse();
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api) || !api.string_new) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* ui_class = FindRuntimeClass(&api, domain, "UIComponent", "Sining");
  void* mail_class = FindRuntimeClass(&api, domain, "UIMailMainScene", "Sining");
  bool ok = ui_class && mail_class;
  void* ui = ok ? DoorInvoke(&api, FindMethod(&api, ui_class, "get_Instance", 0), nullptr, nullptr, &ok) : nullptr;
  void* args[] = {api.string_new("UIMailMainScene")};
  void* mail = ok && ui ? DoorInvoke(&api, FindMethod(&api, ui_class, "GetUISceneByName", 1), ui, args, &ok) : nullptr;
  if (!ok || !mail || ReadObjectClass(mail) != mail_class) {
    BridgeDetachThread(api, thread);
    SetNote("mail claim all: open mail window first");
    return false;
  }
  void* method = FindMethod(&api, mail_class, "GetBtnOnClick", 0);
  if (!method) { BridgeDetachThread(api, thread); SetNote("mail claim all method unavailable"); return false; }
  DoorInvoke(&api, method, mail, nullptr, &ok);
  AppendResponse("{\"state\":\"%s\"}", ok ? "dispatched" : "unknown");
  BridgeDetachThread(api, thread);
  SetNote("mail claim all attempted; do not retry on unknown");
  return true;
}

static bool InvokeChangeMapLine() {
  if (!g_shared || !g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("change line: game main thread unavailable"); return false;
  }
  ClearResponse();
  const int64_t line_arg = g_shared->argument1;
  if (line_arg <= 0 || line_arg > INT32_MAX) { SetNote("change line: invalid line"); return false; }
  int32_t line = static_cast<int32_t>(line_arg);
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene = reinterpret_cast<void*>(g_shared->argument0);
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* session_class = FindRuntimeClass(&api, domain, "Session", "Sining");
  void* message_class = FindRuntimeClass(&api, domain, "TransferMessage", "Sining");
  bool valid = false;
  __try {
    if (scene && scene_class && session_class && ReadObjectClass(scene) == scene_class &&
        !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(scene) + 32)) {
      void* session = *reinterpret_cast<void**>(static_cast<uint8_t*>(scene) + 120);
      valid = session && ReadObjectClass(session) == session_class &&
        !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(session) + 32) &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 40) == scene &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 56) == scene &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 120) &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(session) + 128);
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) { valid = false; }
  const char* types[] = {"Sining.Scene", "System.Int32"};
  void* method = valid && message_class ? FindTypedMethod(&api, message_class, "ChangeMapLine", types, 2) : nullptr;
  if (!method) { BridgeDetachThread(api, thread); SetNote("change line: scene, session or method unavailable"); return false; }
  void* args[] = {scene, &line};
  bool ok = true;
  DoorInvoke(&api, method, nullptr, args, &ok);
  AppendResponse("{\"state\":\"%s\",\"line\":%d}", ok ? "dispatched" : "unknown", line);
  BridgeDetachThread(api, thread);
  SetNote(ok ? "ChangeMapLine dispatched; verify result" : "ChangeMapLine result unknown");
  return true;
}

// ── 聊天发送（调用热更 ChatMessage.SendMessage）──────────────────────────
// 参数约定：
//   argument0 = GameScene 地址
//   argument2 = 18（XYJZ_CMD_DUNGEON_DOOR 子命令）
//   note      = "channel|target|text"（UTF-8，最长 190 字节）
//               target=0 表示公共频道；私聊填对方 unit_id。
static bool InvokeChatSend() {
  ClearResponse();
  if (!g_shared) return false;
  if (!g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("chat send rejected: game main thread unavailable");
    return false;
  }
  const uint64_t scene_bits = static_cast<uint64_t>(g_shared->argument0);
  char spec[192] = {};
  CopySharedNote(spec, sizeof(spec));
  char* first = strchr(spec, '|');
  if (!first) {
    SetNote("chat send rejected: note must be channel|target|text");
    return false;
  }
  *first = '\0';
  const int32_t channel = atoi(spec);
  char* rest = first + 1;
  int64_t target_unit = 0;
  char* second = strchr(rest, '|');
  const char* text = rest;
  if (second) {
    *second = '\0';
    target_unit = _atoi64(rest);
    text = second + 1;
  }
  if (channel <= 0 || !*text || target_unit < 0) {
    SetNote("chat send rejected: invalid channel, target or empty text");
    return false;
  }
  const bool private_send = channel == 8;
  if (private_send && target_unit <= 0) {
    SetNote("chat send rejected: private chat needs target unit id");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api) || !api.string_new) {
    SetNote("chat send unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("chat send unavailable: il2cpp thread attach failed");
    return false;
  }
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* chat_class = FindClassByName(&api, "Game.Hotfix.dll", "Sining", "ChatMessage");
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  bool scene_valid = false;
  __try {
    scene_valid = scene_class && scene_bits >= 0x10000 &&
                  scene_bits < 0x0000800000000000ULL &&
                  *reinterpret_cast<void**>(scene) == scene_class;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    scene_valid = false;
  }
  if (!chat_class || !scene_valid) {
    BridgeDetachThread(api, thread);
    SetNote(!chat_class ? "chat send: Sining.ChatMessage not found"
                        : "chat send rejected: invalid Scene address");
    return false;
  }
  void* content = api.string_new(text);
  bool is_gm = false;
  bool dispatched = false;
  void* exception = nullptr;
  const char* method_name = "";
  if (!private_send) {
    // 公共频道签名：
    //   SendMessage(Sining.Scene, Sining.ChatChannelType, System.String,
    //               System.Action<H_C2Chat_SendChatMessage_Res>, System.Boolean)
    void* target = nullptr;
    void* iterator = nullptr;
    while (void* method = api.class_get_methods(chat_class, &iterator)) {
      const char* name = api.method_get_name(method);
      if (!name || strcmp(name, "SendMessage") != 0) continue;
      if (api.method_get_param_count(method) != 5) continue;
      const void* scene_type = api.method_get_param(method, 0);
      const void* channel_type = api.method_get_param(method, 1);
      const void* content_type = api.method_get_param(method, 2);
      const void* callback_type = api.method_get_param(method, 3);
      const char* scene_name = scene_type ? api.type_get_name(scene_type) : "";
      const char* channel_name = channel_type ? api.type_get_name(channel_type) : "";
      const char* content_name = content_type ? api.type_get_name(content_type) : "";
      const char* callback_name = callback_type ? api.type_get_name(callback_type) : "";
      if (!scene_name || strcmp(scene_name, "Sining.Scene") != 0) continue;
      if (!channel_name || strcmp(channel_name, "Sining.ChatChannelType") != 0) continue;
      if (!content_name || strcmp(content_name, "System.String") != 0) continue;
      if (!callback_name || !strstr(callback_name, "Action")) continue;
      target = method;
      break;
    }
    if (!target) {
      BridgeDetachThread(api, thread);
      SetNote("chat send: SendMessage(Scene,ChatChannelType,string,Action,bool) not found");
      return false;
    }
    int32_t channel_argument = channel;
    // 回调传 null：热更 SendMessage 的响应闭包会先判空，不会调用空委托。
    void* arguments[] = {scene, &channel_argument, content, nullptr, &is_gm};
    dispatched = InvokeManagedGuarded(&api, target, nullptr, arguments, &exception);
    method_name = api.method_get_name(target);
  } else {
    // 私聊签名（UI MessageDate 同路径）：
    //   ChatFactory.Private(0, targetUnitId) -> ChatInfoTree(ChatChannelType=8, Target=[目标])
    //   ChatFactory.AppendTextNode(tree, text)
    //   ChatMessage.SendMessage(Scene, ChatInfoTree, Action, Boolean)
    void* factory_class = FindClassByName(&api, "Game.Hotfix.dll", "Sining", "ChatFactory");
    const char* private_types[] = {"System.Int64", "System.Int64"};
    void* private_method = factory_class
        ? FindTypedMethod(&api, factory_class, "Private", private_types, 2) : nullptr;
    const char* append_types[] = {"Sining.ChatInfoTree", "System.String"};
    void* append_method = factory_class
        ? FindTypedMethod(&api, factory_class, "AppendTextNode", append_types, 2) : nullptr;
    void* send_method = nullptr;
    void* iterator = nullptr;
    while (void* method = api.class_get_methods(chat_class, &iterator)) {
      const char* name = api.method_get_name(method);
      if (!name || strcmp(name, "SendMessage") != 0) continue;
      if (api.method_get_param_count(method) != 4) continue;
      const void* scene_type = api.method_get_param(method, 0);
      const void* tree_type = api.method_get_param(method, 1);
      const void* callback_type = api.method_get_param(method, 2);
      const void* gm_type = api.method_get_param(method, 3);
      const char* scene_name = scene_type ? api.type_get_name(scene_type) : "";
      const char* tree_name = tree_type ? api.type_get_name(tree_type) : "";
      const char* callback_name = callback_type ? api.type_get_name(callback_type) : "";
      const char* gm_name = gm_type ? api.type_get_name(gm_type) : "";
      if (!scene_name || strcmp(scene_name, "Sining.Scene") != 0) continue;
      if (!tree_name || strcmp(tree_name, "Sining.ChatInfoTree") != 0) continue;
      if (!callback_name || !strstr(callback_name, "Action")) continue;
      if (!gm_name || strcmp(gm_name, "System.Boolean") != 0) continue;
      send_method = method;
      break;
    }
    if (!private_method || !append_method || !send_method) {
      BridgeDetachThread(api, thread);
      SetNote("chat send: private ChatFactory or SendMessage(Scene,ChatInfoTree,Action,bool) not found");
      return false;
    }
    bool ok = true;
    int64_t sender_unit = 0;
    int64_t receiver_unit = target_unit;
    void* tree_args[] = {&sender_unit, &receiver_unit};
    void* tree = DoorInvoke(&api, private_method, nullptr, tree_args, &ok);
    void* append_args[] = {tree, content};
    if (ok) DoorInvoke(&api, append_method, nullptr, append_args, &ok);
    if (ok) {
      void* send_args[] = {scene, tree, nullptr, &is_gm};
      DoorInvoke(&api, send_method, nullptr, send_args, &ok);
    }
    dispatched = ok;
    method_name = "Private+SendMessage";
  }
  const char* exception_class = exception ? SafeClassName(&api, exception) : "";
  AppendResponse(
      "{\"dispatched\":%s,\"class\":\"Sining.ChatMessage\",\"method\":\"%s\","
      "\"channel\":%d,\"target_unit\":%lld,\"text_bytes\":%u,"
      "\"scene\":\"0x%llX\",\"exception\":\"%s\"}",
      (dispatched && !exception) ? "true" : "false", method_name,
      channel, static_cast<long long>(target_unit),
      static_cast<unsigned>(strlen(text)),
      static_cast<unsigned long long>(scene_bits), exception_class);
  BridgeDetachThread(api, thread);
  if (!dispatched) {
    SetNote("chat send raised native exception");
    return false;
  }
  SetNote(exception ? "chat send raised managed exception"
                    : "chat send dispatched; verify in channel");
  return true;
}

// 只在游戏线程再次检查矿物、距离和归属后走原客户端附近采集流程。
// 100022=采集物归属 Buff；100023=角色采集 Buff（20261030 配置）。
static int MiningBuffState(void* unit, void* component_class, void* buff_class, int32_t wanted,
                           bool optional_component = false) {
  __try {
    void* dict = *reinterpret_cast<void**>(static_cast<uint8_t*>(unit) + 64);
    if (!dict) return -1;
    void* tree = dict;
    void* entries = *reinterpret_cast<void**>(static_cast<uint8_t*>(dict) + 24);
    int32_t count = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(dict) + 32);
    if (count < 0 || count > 4096 || (count && (!entries ||
        static_cast<uint64_t>(count) > *reinterpret_cast<uint64_t*>(static_cast<uint8_t*>(entries) + 24)))) return -1;
    void* component = nullptr;
    for (int32_t i = 0; i < count; ++i) {
      auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(entry) < 0) continue;
      void* value = *reinterpret_cast<void**>(entry + 16);
      void* klass = value ? ReadObjectClass(value) : nullptr;
      if (!klass) return -1;
      if (klass == component_class) {
        if (component && component != value) return -1;
        component = value;
      }
    }
    if (*reinterpret_cast<void**>(static_cast<uint8_t*>(unit) + 64) != tree ||
        *reinterpret_cast<void**>(static_cast<uint8_t*>(tree) + 24) != entries ||
        *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(tree) + 32) != count) return -1;
    // A loaded ore with a readable component tree can have no Buff component
    // until a buff is added. Absence is different from an unreadable tree.
    if (!component) return optional_component ? 0 : -1;
    if (*reinterpret_cast<void**>(static_cast<uint8_t*>(component) + 80) != unit ||
        *reinterpret_cast<void**>(static_cast<uint8_t*>(component) + 56) !=
          *reinterpret_cast<void**>(static_cast<uint8_t*>(unit) + 56) ||
        *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(component) + 32)) return -1;
    dict = *reinterpret_cast<void**>(static_cast<uint8_t*>(component) + 88);
    if (!dict) return -1;
    entries = *reinterpret_cast<void**>(static_cast<uint8_t*>(dict) + 24);
    count = *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(dict) + 32);
    if (count == 0) return 0;
    if (!entries || count < 0 || count > 4096 ||
        static_cast<uint64_t>(count) > *reinterpret_cast<uint64_t*>(static_cast<uint8_t*>(entries) + 24)) return -1;
    const int64_t now_ms = static_cast<int64_t>(UtcFileTime() / 10000ULL) - 11644473600000LL;
    for (int32_t i = 0; i < count; ++i) {
      auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
      if (*reinterpret_cast<int32_t*>(entry) < 0) continue;
      void* buff = *reinterpret_cast<void**>(entry + 16);
      if (!buff || ReadObjectClass(buff) != buff_class) return -1;
      if (!*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(buff) + 32) &&
          *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(buff) + 88) == wanted) {
        const int64_t expires = *reinterpret_cast<int64_t*>(static_cast<uint8_t*>(buff) + 136);
        if (expires <= 0 || expires > now_ms) return 1;
      }
    }
    return 0;
  } __except (EXCEPTION_EXECUTE_HANDLER) { return -1; }
}

// Bound to the nearby-collection workflow; confirmation cannot submit a different ore.
static void* g_mining_scene = nullptr;
static int64_t g_mining_unit_id = 0;
static ULONGLONG g_mining_clicked_at = 0;
static bool g_mining_confirmed = false;

static bool MiningHeroPosition(Il2CppApi* api, void* domain, UnityVector3* position) {
  void* klass = FindRuntimeClass(api, domain, "HeroMoveControlManager", "Sining");
  // Read the existing singleton only. Unit.position can remain at the spawn point.
  void* manager = FindInClassStatics(api, klass, klass);
  bool ok = manager != nullptr;
  void* transform = DoorInvoke(api, FindMethod(api, klass, "get_Transform", 0),
                               manager, nullptr, &ok);
  void* transform_class = FindRuntimeClass(api, domain, "Transform", "UnityEngine");
  return ok && transform && transform_class &&
      ReadTransformPosition(api, transform_class, transform, position);
}

static bool MiningNearbyTarget(Il2CppApi* api, void* helper_class, void* scene,
                                void* hero, int64_t* target) {
  // The real interact handler reads this target itself. Never overwrite it to
  // force a desired ore: it might currently refer to nearby loot or another ore.
  void* tree = RollPtr(hero, 64);
  void* entries = nullptr;
  int32_t count = 0;
  if (!helper_class || !RollDictionary(tree, &entries, &count)) return false;
  void* helper = nullptr;
  for (int32_t i = 0; i < count; ++i) {
    auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
    if (RollInt(entry, 0) < 0) continue;
    void* candidate = RollPtr(entry, 16);
    void* klass = ReadObjectClass(candidate);
    if (!klass) return false;
    if (klass != helper_class) continue;
    if (helper || !RollAlive(candidate) || RollPtr(candidate, 80) != hero ||
        RollPtr(candidate, 56) != scene) return false;
    helper = candidate;
  }
  if (!helper || RollPtr(hero, 64) != tree || RollPtr(tree, 24) != entries ||
      RollInt(tree, 32) != count) return false;
  bool ok = true;
  void* boxed = DoorInvoke(api, FindMethod(api, helper_class, "get_CollectionUnitId", 0),
                           helper, nullptr, &ok);
  if (!ok || !boxed) return false;
  *target = RollInt(boxed, 16, true);
  return *target >= 0;
}

static void* MiningInvokeStage(Il2CppApi* api, void* method, void* instance, void** args,
                                bool* ok, const char** reason, const char* failure,
                                char* error, size_t error_size) {
  if (!*ok) return nullptr;
  if (!method) { *ok = false; *reason = failure; return nullptr; }
  void* result = nullptr;
  void* exception = nullptr;
  __try { result = api->runtime_invoke(method, instance, args, &exception); }
  __except (EXCEPTION_EXECUTE_HANDLER) {
    *ok = false;
    if (error_size) snprintf(error, error_size, "native_exception");
  }
  if (exception) {
    *ok = false;
    if (api->format_exception && error_size) {
      api->format_exception(exception, error, static_cast<int>(error_size));
      error[error_size - 1] = '\0';
    }
  }
  if (!*ok) *reason = failure;
  return result;
}

static bool MiningPanelMatches(Il2CppApi* api, void* panel, void* klass,
                                void* scene, int64_t unit_id) {
  if (!panel || !klass || ReadObjectClass(panel) != klass || !RollAlive(panel)) return false;
  bool ok = true;
  void* panel_scene = DoorInvoke(api, FindMethod(api, klass, "get_Scene", 0), panel, nullptr, &ok);
  void* boxed_id = DoorInvoke(api, FindMethod(api, klass, "get_UnitId", 0), panel, nullptr, &ok);
  return ok && panel_scene == scene && boxed_id && RollInt(boxed_id, 16, true) == unit_id;
}

static void MiningBindInteraction(void* scene, int64_t unit_id) {
  g_mining_scene = scene;
  g_mining_unit_id = unit_id;
  g_mining_clicked_at = GetTickCount64();
  g_mining_confirmed = false;
}

static void MiningAppendError(const char* error) {
  std::string escaped;
  AppendJsonEscaped(&escaped, error);
  AppendResponse(",\"error\":\"%s\"}", escaped.c_str());
}

static bool MiningConfirm(Il2CppApi* api, void* domain, void* scene, int64_t unit_id,
                           bool* pending, bool* entered, const char** reason,
                           char* error, size_t error_size) {
  *reason = "mining_click_context_changed";
  if (g_mining_scene != scene || g_mining_unit_id != unit_id ||
      GetTickCount64() - g_mining_clicked_at > 15000 || g_mining_confirmed) return false;
  bool ok = true;
  void* root = nullptr;
  void* panel = GetUISceneByName(api, domain, "UICopyCaijiOpenTipsMainScene", &root, &ok);
  *reason = "mining_panel_unavailable";
  if (!ok) return false;
  if (!panel) {
    *pending = true;
    *reason = "mining_panel_wait";
    return false;
  }
  void* klass = FindRuntimeClass(api, domain, "UICopyCaijiOpenTipsMainScene", "Sining");
  *reason = "mining_panel_target_changed";
  if (!MiningPanelMatches(api, panel, klass, scene, unit_id)) return false;
  *reason = "mining_condition_unmet";
  if (!DoorBool(DoorInvoke(api, FindMethod(api, klass, "get_Condition", 0), panel, nullptr, &ok)) || !ok)
    return false;
  // These two fields were reflected from the actual mining popup, not the profession UI.
  void* tips = nullptr;
  void* button = nullptr;
  void* tips_class = FindRuntimeClass(api, domain, "UI_c_CopyCaijiTips", "G_CopyCaiji");
  void* root_class = FindRuntimeClass(api, domain, "UI_CopyCaijiOpenTipsMain", "G_CopyCaiji");
  *reason = "mining_button_unavailable";
  if (ReadObjectClass(root) != root_class || !ReadPointerField(root, 568, &tips) ||
      ReadObjectClass(tips) != tips_class || !ReadPointerField(tips, 592, &button) || !button ||
      !UINodeLive(api, button, &ok)) return false;
  void* button_class = ReadObjectClass(button);
  if (DoorBool(DoorInvoke(api, FindMethod(api, button_class, "get_grayed", 0), button, nullptr, &ok)) ||
      !DoorBool(DoorInvoke(api, FindMethod(api, button_class, "get_touchable", 0), button, nullptr, &ok)) || !ok)
    return false;
  void* handler = FindMethod(api, klass, "OnCollectionEvent", 1);
  if (!handler) return false;
  // Mark before invoking: an ambiguous callback must never cause a duplicate submission.
  g_mining_confirmed = true;
  *entered = true;
  void* args[] = {nullptr};
  *reason = "mining_confirm_handler_failed";
  MiningInvokeStage(api, handler, panel, args, &ok, reason,
                    "mining_confirm_handler_failed", error, error_size);
  return ok;
}

static int64_t NextMiningSyntheticId() {
  static volatile LONG64 sequence = 0;
  const LONG64 next = InterlockedIncrement64(&sequence);
  return static_cast<int64_t>(
      0x6000000000000000ULL | (static_cast<uint64_t>(next) & 0x1FFFFFFFFFFFFFFFULL));
}

static void* FindFieldInHierarchy(Il2CppApi* api, void* klass, const char* name) {
  if (!api || !klass || !name) return nullptr;
  for (void* current = klass; current; current = api->class_get_parent(current)) {
    void* iterator = nullptr;
    while (void* field = api->class_get_fields(current, &iterator)) {
      const char* field_name = api->field_get_name(field);
      if (field_name && strcmp(field_name, name) == 0) return field;
    }
  }
  return nullptr;
}

static bool WriteMiningEventId(Il2CppApi* api, void* instance, void* field, int64_t value) {
  if (!api || !api->field_get_offset || !instance || !field) return false;
  const int32_t offset = api->field_get_offset(field);
  if (offset < 0) return false;
  *reinterpret_cast<int64_t*>(static_cast<uint8_t*>(instance) + offset) = value;
  return true;
}

static bool InvokeMining() {
  ClearResponse();
  if (!g_shared) return false;
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  char mode[192] = {};
  CopySharedNote(mode, sizeof(mode));
  bool probe = strcmp(mode, "probe") == 0;
  bool confirm = strcmp(mode, "confirm") == 0;
  bool pending = false;
  bool panel_ready = false;
  bool entered = false;
  char error[2048] = {};
  void* scene = reinterpret_cast<void*>(g_shared->argument0);
  void* unit = reinterpret_cast<void*>(g_shared->argument1);
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* unit_class = FindRuntimeClass(&api, domain, "Unit", "Sining");
  void* buff_component = FindRuntimeClass(&api, domain, "UBuffDataComponent", "Sining");
  void* buff_class = FindRuntimeClass(&api, domain, "UBuffData", "Sining");
  // MapClickUnitEventHandler ignores UnitType 6 entirely. The game's interact
  // control uses OnCollectionOptionHandler, which opens the conditions popup or
  // starts collection through the game's own logic when no popup is required.
  // The handler takes the nested Sining.Args.OnCollectionOption event class,
  // not the same-named Sining.Entity subclass; resolve it from the parameter
  // so calling set_Scene cannot attach the wrong entity to the scene tree.
  void* handler_class = FindRuntimeClass(&api, domain, "OnCollectionOptionHandler", "Sining");
  void* handler_method = handler_class ? FindMethod(&api, handler_class, "Handler", 1) : nullptr;
  void* event_class = handler_method && api.method_get_param && api.class_from_type
      ? api.class_from_type(api.method_get_param(handler_method, 0)) : nullptr;
  void* helper_class = FindRuntimeClass(&api, domain, "UCollectionHelperComponent", "Sining");
  bool event_value_type = event_class && api.class_is_valuetype && api.class_is_valuetype(event_class);
  void* event_ctor = event_class ? FindMethod(&api, event_class, ".ctor", 0) : nullptr;
  void* event_scene_setter = event_class ? FindMethod(&api, event_class, "set_Scene", 1) : nullptr;
  bool ok = scene_class && unit_class && buff_component && buff_class && handler_class &&
      event_class && helper_class && handler_method && event_scene_setter &&
      (event_value_type || event_ctor);
  void* panel_class = FindRuntimeClass(&api, domain, "UICopyCaijiOpenTipsMainScene", "Sining");
  ok = ok && panel_class && FindMethod(&api, panel_class, "OnCollectionEvent", 1) &&
       FindMethod(&api, panel_class, "get_UnitId", 0) && FindMethod(&api, panel_class, "get_Condition", 0);
  const char* reason = "mining_entry_unavailable";
  void* hero = nullptr;
  int64_t unit_id = 0;
  int64_t nearby_target_id = -1;
  int occupied = -1;
  int collecting = -1;
  float distance_sq = -1.0f;
  UnityVector3 hero_position{};
  __try {
    if (ok) reason = "scene_invalid";
    ok = ok && scene && ReadObjectClass(scene) == scene_class;
    if (ok) hero = *reinterpret_cast<void**>(static_cast<uint8_t*>(scene) + 104);
    if (ok) reason = "hero_invalid_or_dead";
    ok = ok && hero && ReadObjectClass(hero) == unit_class &&
      !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(hero) + 32) &&
      !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(hero) + 127);
    if (ok && !confirm) {
      reason = "mining_nearby_target_unreadable";
      ok = MiningNearbyTarget(&api, helper_class, scene, hero, &nearby_target_id);
    }
    if (ok && !probe) {
      reason = "ore_invalid_or_gone";
      void* config = unit ? *reinterpret_cast<void**>(static_cast<uint8_t*>(unit) + 192) : nullptr;
      ok = unit && ReadObjectClass(unit) == unit_class && config &&
        *reinterpret_cast<void**>(static_cast<uint8_t*>(unit) + 56) == scene &&
        !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(unit) + 32) &&
        !*reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(unit) + 127) &&
        *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(config) + 20) == 6;
      if (ok) {
        unit_id = *reinterpret_cast<int64_t*>(static_cast<uint8_t*>(unit) + 16);
        reason = "hero_render_position_unavailable";
        ok = MiningHeroPosition(&api, domain, &hero_position);
        if (ok) {
          float dx = hero_position.x - *reinterpret_cast<float*>(static_cast<uint8_t*>(unit) + 160);
          float dz = hero_position.z - *reinterpret_cast<float*>(static_cast<uint8_t*>(unit) + 168);
          distance_sq = dx * dx + dz * dz;
          reason = unit_id <= 0 ? "ore_id_invalid" : "ore_out_of_range";
          ok = unit_id > 0 && isfinite(distance_sq) && distance_sq <= 2.25f;
        }
        if (ok) {
          occupied = MiningBuffState(unit, buff_component, buff_class, 100022, true);
          reason = occupied < 0 ? "ore_buff_unreadable" : "ore_occupied";
          ok = occupied == 0;
        }
        if (ok) {
          collecting = MiningBuffState(hero, buff_component, buff_class, 100023);
          reason = collecting < 0 ? "hero_buff_unreadable" : "hero_already_collecting";
          ok = collecting == 0;
        }
      }
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) { ok = false; reason = "mining_state_unreadable"; }
  if (ok && confirm) {
    ok = MiningConfirm(&api, domain, scene, unit_id, &pending, &entered, &reason, error, sizeof(error));
  } else if (ok && !probe) {
    // A rejected previous collection can leave its popup open. Reuse the exact
    // live panel instead of asking UIComponent.Open to initialize it a second time.
    void* panel = GetUISceneByName(&api, domain, "UICopyCaijiOpenTipsMainScene", nullptr, &ok);
    reason = "mining_existing_panel_unreadable";
    if (ok && panel) {
      reason = "mining_panel_target_changed";
      ok = MiningPanelMatches(&api, panel, panel_class, scene, unit_id);
      if (ok) { MiningBindInteraction(scene, unit_id); panel_ready = true; }
    } else if (ok && nearby_target_id != unit_id) {
      reason = "mining_nearby_target_wait";
      pending = true; // No action dispatched; allow a short wait for the game's selector.
      ok = false;
    } else if (ok) {
      uint32_t value_align = 0;
      int32_t value_size = event_value_type && api.class_value_size
          ? api.class_value_size(event_class, &value_align) : 0;
      alignas(16) uint8_t event_storage[256] = {};
      reason = "mining_event_allocation_failed";
      void* event = event_value_type
          ? (value_size > 0 && value_size <= static_cast<int32_t>(sizeof(event_storage))
              ? event_storage : nullptr)
          : api.object_new(event_class);
      void* handler = api.object_new(handler_class);
      ok = event && handler;
      if (!event_value_type && event_ctor) {
        MiningInvokeStage(&api, event_ctor, event, nullptr,
                          &ok, &reason, "mining_event_ctor_failed", error, sizeof(error));
      }
      if (ok) {
        const int64_t synthetic_id = NextMiningSyntheticId();
        WriteMiningEventId(&api, event,
                           FindFieldInHierarchy(&api, event_class, "Id"), synthetic_id);
        WriteMiningEventId(&api, event,
                           FindFieldInHierarchy(&api, event_class, "<RuntimeId>k__BackingField"),
                           synthetic_id + 1);
      }
      void* scene_args[] = {scene};
      MiningInvokeStage(&api, event_scene_setter, event, scene_args,
                        &ok, &reason, "mining_event_scene_failed", error, sizeof(error));
      if (!ok && event_class) {
        // Entity.set_Scene registers the event in the scene by entity id. A zero id
        // collides with an earlier event and throws ArgumentException; keep the scene
        // reference intact so the handler can still use the event arguments.
        void* scene_field = FindFieldInHierarchy(&api, event_class, "scene");
        if (scene_field && api.field_get_offset) {
          const int32_t scene_offset = api.field_get_offset(scene_field);
          if (scene_offset >= 0) {
            *reinterpret_cast<void**>(static_cast<uint8_t*>(event) + scene_offset) = scene;
            bool check_ok = true;
            const char* check_reason = "mining_event_scene_failed";
            void* getter = FindMethod(&api, event_class, "get_Scene", 0);
            void* actual = getter
                ? MiningInvokeStage(&api, getter, event, nullptr, &check_ok, &check_reason,
                                    "mining_event_scene_failed", error, sizeof(error))
                : nullptr;
            if (check_ok && actual == scene) {
              ok = true;
              error[0] = '\0';
            }
          }
        }
      }
      MiningInvokeStage(&api, FindMethod(&api, handler_class, ".ctor", 0), handler, nullptr,
                        &ok, &reason, "mining_handler_ctor_failed", error, sizeof(error));
      void* handler_args[] = {event};
      if (ok && handler_method) { MiningBindInteraction(scene, unit_id); entered = true; }
      MiningInvokeStage(&api, handler_method, handler, handler_args,
                        &ok, &reason, "mining_interact_handler_failed", error, sizeof(error));
    }
  }
  if (ok) reason = probe ? "probe_ok" : (panel_ready ? "mining_panel_reused" :
                                       (confirm ? "confirm_dispatched" : "interact_dispatched"));
  BridgeDetachThread(api, thread);
  // 距离可能因失效对象变成 NaN；只输出有效 JSON 数字。
  if (!(distance_sq >= 0.0f && distance_sq <= 1.0e12f)) distance_sq = -1.0f;
  if (!isfinite(hero_position.x) || !isfinite(hero_position.y) || !isfinite(hero_position.z))
    hero_position = UnityVector3{};
  // Handler exceptions can occur after UI side effects. null means ambiguous,
  // never "not dispatched", so Python will observe without sending it again.
  const char* dispatched = !ok && entered ? "null" : ok && entered ? "true" : "false";
  AppendResponse("{\"available\":%s,\"dispatched\":%s,\"panel_ready\":%s,\"pending\":%s,\"nearby_target_id\":%lld,\"occupied\":%d,\"collecting\":%d,\"distance_sq\":%.3f,\"hero_position\":[%.3f,%.3f,%.3f],\"reason\":\"%s\"",
                 ok ? "true" : "false", dispatched, panel_ready ? "true" : "false", pending ? "true" : "false",
                 static_cast<long long>(nearby_target_id), occupied, collecting, distance_sq,
                 hero_position.x, hero_position.y, hero_position.z, reason);
  MiningAppendError(error);
  SetNote(reason);
  return true; // 明确拒绝也返回结构化结果，不产生重发歧义。
}

// ── 自动交易（调用热更 DealMessage 的客户端动作）──────────────────────────
// 参数约定（XYJZ_CMD_DUNGEON_DOOR 子命令）：
//   argument0 = GameScene 地址
//   argument2 = 20 接受/拒绝交易请求 / 21 会话操作（锁定/解锁/确认/取消）
//               22 放入物品 / 23 取回物品
//   argument1 = 20/21 时的状态枚举、22/23 时的物品 Id
//   note      = 21 锁定/解锁/确认时是对方 UnitID，22 时是放入数量（ASCII）
static bool InvokeDealPanelAction(Il2CppApi* api, void* domain, void* scene,
                                  int32_t state, int64_t partner) {
  bool ok = true;
  void* panel = GetUISceneByName(api, domain, "UIDealMainScene", nullptr, &ok);
  void* panel_class = FindRuntimeClass(api, domain, "UIDealMainScene", "Sining");
  if (!ok || !panel || !panel_class || ReadObjectClass(panel) != panel_class) {
    SetNote("交易面板未打开或已关闭");
    return false;
  }
  void* panel_scene = DoorInvoke(api, FindMethod(api, panel_class, "get_Scene", 0),
                                panel, nullptr, &ok);
  void* deal = DoorInvoke(api, FindMethod(api, panel_class, "get_DealComponent", 0),
                          panel, nullptr, &ok);
  if (!ok || panel_scene != scene || !deal) {
    SetNote("交易场景已变化");
    return false;
  }
  void* klass = ReadObjectClass(deal);
  auto get = [&](const char* name) {
    return DoorInvoke(api, FindMethod(api, klass, name, 0), deal, nullptr, &ok);
  };
  void* unit = get("get_UnitID");
  void* phase = get("get_State");
  void* my_lock = get("get_MyLock");
  void* he_lock = get("get_HeLock");
  void* my_confirm = get("get_MyConfirm");
  void* he_confirm = get("get_HeConfirm");
  int64_t current_partner = 0;
  int32_t current_phase = 0;
  if (unit) memcpy(&current_partner, static_cast<uint8_t*>(unit) + 16, sizeof(current_partner));
  if (phase) memcpy(&current_phase, static_cast<uint8_t*>(phase) + 16, sizeof(current_phase));
  if (!ok || !my_lock || !he_lock || !my_confirm || !he_confirm ||
      partner != current_partner || current_phase != 2 || DoorBool(my_confirm)) {
    SetNote("交易对象或状态已变化");
    return false;
  }
  const bool locked = DoorBool(my_lock), other_locked = DoorBool(he_lock);
  if ((state == 1 && locked) || (state == 2 && (!locked || other_locked || DoorBool(he_confirm))) ||
      (state == 3 && (!locked || !other_locked))) {
    SetNote("交易锁定状态已变化，将重新对账");
    return false;
  }
  // 使用与手动点击相同的回调；直接派发 AgreeOrRefuseSeesion 不刷新我方锁定状态。
  DoorInvoke(api, FindMethod(api, panel_class, "LockDealEvent", 0), panel, nullptr, &ok);
  if (!ok) {
    SetNote("交易面板操作失败");
    return false;
  }
  AppendResponse("{\"action\":21,\"dispatched\":true}");
  SetNote("deal panel action dispatched; verify trade state");
  return true;
}

static bool InvokeDealAction() {
  ClearResponse();
  if (!g_shared) return false;
  if (!g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("deal action rejected: game main thread unavailable");
    return false;
  }
  const int32_t action = g_shared->argument2;
  const uint64_t scene_bits = g_shared->argument0;
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL) {
    SetNote("deal action rejected: invalid scene");
    return false;
  }
  const char* method_name = nullptr;
  uint32_t param_count = 0;
  switch (action) {
    case 20: method_name = "AgreeOrRefuse"; param_count = 3; break;
    case 21: method_name = "AgreeOrRefuseSeesion"; param_count = 3; break;
    case 22: method_name = "PutInItemOrDealList"; param_count = 4; break;
    case 23: method_name = "RemoveInItemOrDealList"; param_count = 3; break;
    default:
      SetNote("deal action rejected: unknown action");
      return false;
  }
  int32_t state = 0;
  if (action == 20 || action == 21) {
    state = static_cast<int32_t>(g_shared->argument1);
    if (state < 0 || state > 7) {
      SetNote("deal action rejected: invalid state");
      return false;
    }
  }
  const int64_t item_id = static_cast<int64_t>(g_shared->argument1);
  if ((action == 22 || action == 23) && item_id <= 0) {
    SetNote("deal action rejected: invalid item id");
    return false;
  }
  int32_t count = 0;
  if (action == 22) {
    char spec[32] = {};
    CopySharedNote(spec, sizeof(spec));
    count = atoi(spec);
    if (count <= 0 || count > 999999) {
      SetNote("deal action rejected: invalid count");
      return false;
    }
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("deal action unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("deal action unavailable: il2cpp thread attach failed");
    return false;
  }
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  if (action == 21 && state >= 1 && state <= 3) {
    char spec[32] = {};
    CopySharedNote(spec, sizeof(spec));
    char* end = nullptr;
    const int64_t partner = _strtoi64(spec, &end, 10);
    const bool valid = partner > 0 && end && !*end;
    if (!valid) SetNote("交易对象无效");
    const bool dispatched = valid && InvokeDealPanelAction(&api, domain, scene, state, partner);
    BridgeDetachThread(api, thread);
    return dispatched;
  }
  void* message_class = FindRuntimeClass(&api, domain, "DealMessage", "Sining");
  void* method = message_class ? FindMethod(&api, message_class, method_name, param_count) : nullptr;
  if (!method) {
    BridgeDetachThread(api, thread);
    SetNote("deal action unavailable: DealMessage method not found");
    return false;
  }
  bool ok = true;
  if (action == 20 || action == 21) {
    void* args[] = {scene, &state, nullptr};
    DoorInvoke(&api, method, nullptr, args, &ok);
  } else if (action == 22) {
    int64_t id = item_id;
    void* args[] = {scene, &id, &count, nullptr};
    DoorInvoke(&api, method, nullptr, args, &ok);
  } else {
    int64_t id = item_id;
    void* args[] = {scene, &id, nullptr};
    DoorInvoke(&api, method, nullptr, args, &ok);
  }
  BridgeDetachThread(api, thread);
  AppendResponse("{\"action\":%d,\"dispatched\":%s}", action, ok ? "true" : "false");
  SetNote(ok ? "deal action dispatched; verify trade state"
             : "deal action raised managed exception");
  return ok;
}

static bool ReadDoorUnitId(void* unit, void* scene, void* unit_class, int64_t* unit_id) {
  __try {
    void* config = *reinterpret_cast<void**>(static_cast<uint8_t*>(unit) + 192);
    if (ReadObjectClass(unit) != unit_class || !config ||
        *reinterpret_cast<int32_t*>(static_cast<uint8_t*>(config) + 20) != 7 ||
        *reinterpret_cast<void**>(static_cast<uint8_t*>(unit) + 56) != scene) return false;
    *unit_id = *reinterpret_cast<int64_t*>(static_cast<uint8_t*>(unit) + 16);
    return *unit_id > 0;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    return false;
  }
}

static bool InvokeDungeonDoor() {
  if (g_shared && g_shared->argument2 >= 20 && g_shared->argument2 <= 23) {
    return InvokeDealAction();
  }
  if (g_shared && g_shared->argument2 == 19) return InvokeMining();
  if (g_shared && g_shared->argument2 == 18) return InvokeChatSend();
  if (g_shared && g_shared->argument2 == 17) return InvokeChangeMapLine();
  if (g_shared && g_shared->argument2 == 14) return InvokeMailClaimAll();
  if (g_shared && g_shared->argument2 == 13) return InvokePrivilegeClaimResearch();
  if (g_shared && (g_shared->argument2 == 12 || g_shared->argument2 == 15)) return InvokeBattleSynthesis();
  if (g_shared && g_shared->argument2 == 16) return InvokeRemoteGroceryBuy();
  if (g_shared && g_shared->argument2 == 11) return InvokeBattleSynthesisResearch();
  if (g_shared && g_shared->argument2 == 10) return InvokeSaleStatus();
  if (g_shared && g_shared->argument2 == 9) return InvokeBagLockDirect(true);
  if (g_shared && g_shared->argument2 == 8) return InvokeBagLockDirect(false);
  if (g_shared && g_shared->argument2 == 7) return InvokeSellItem();
  if (g_shared && g_shared->argument2 == 6) return InvokeRepairAll();
  if (g_shared && g_shared->argument2 == 5) return InvokeBagLock();
  if (g_shared && g_shared->argument2 == 4) return InvokeRevive();
  if (g_shared && (g_shared->argument2 == 2 || g_shared->argument2 == 3)) return InvokeDungeonExit();
  ClearResponse();
  if (!g_shared) return false;
  const bool treasure = g_shared->argument2 == 31 || g_shared->argument2 == 32;
  const bool confirm_only = g_shared->argument2 == 32;
  if (g_shared->argument2 > 1 && !treasure) return false;
  const uint64_t scene_bits = g_shared->argument0;
  const uint64_t unit_bits = static_cast<uint64_t>(g_shared->argument1);
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL ||
      unit_bits < 0x10000 || unit_bits >= 0x0000800000000000ULL) return false;
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) return false;
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) return false;
  void* scene = reinterpret_cast<void*>(scene_bits);
  void* unit = reinterpret_cast<void*>(unit_bits);
  void* unit_class = FindRuntimeClass(&api, domain, "Unit", "Sining");
  int64_t unit_id = 0;
  if (!ReadDoorUnitId(unit, scene, unit_class, &unit_id)) {
    BridgeDetachThread(api, thread);
    SetNote("dungeon door: stale scene or unit is not a transfer gate");
    return false;
  }
  bool ok = true;
  bool waiting_for_button = false;
  bool click_attempted = false;
  int matches = 0, treasure_left = -1;
  std::string diag;
  if (g_shared->argument2 == 0) {
    g_treasure_waiting = false;
    g_dungeon_dialog_unit = 0;
    void* event_class = FindRuntimeClass(&api, domain, "MapClickUnitEvent", "");
    void* handler_class = FindRuntimeClass(&api, domain, "MapClickUnitEventHandler", "Sining");
    void* set_data = FindMethod(&api, event_class, "SetData", 1);
    void* list_class = set_data ? api.class_from_type(api.method_get_param(set_data, 0)) : nullptr;
    if (!event_class || !handler_class || !list_class) ok = false;
    void* list = ok ? api.object_new(list_class) : nullptr;
    void* event = ok ? api.object_new(event_class) : nullptr;
    void* handler = ok ? api.object_new(handler_class) : nullptr;
    if (!list || !event || !handler) ok = false;
    DoorInvoke(&api, FindMethod(&api, list_class, ".ctor", 0), list, nullptr, &ok);
    void* add_args[] = {&unit_id};
    DoorInvoke(&api, FindMethod(&api, list_class, "Add", 1), list, add_args, &ok);
    DoorInvoke(&api, FindMethod(&api, event_class, ".ctor", 0), event, nullptr, &ok);
    void* scene_args[] = {scene};
    DoorInvoke(&api, FindMethod(&api, event_class, "set_Scene", 1), event, scene_args, &ok);
    void* data_args[] = {list};
    DoorInvoke(&api, set_data, event, data_args, &ok);
    DoorInvoke(&api, FindMethod(&api, handler_class, ".ctor", 0), handler, nullptr, &ok);
    void* handler_args[] = {event};
    DoorInvoke(&api, FindMethod(&api, handler_class, "Handler", 1), handler, handler_args, &ok);
    if (ok) {
      g_dungeon_dialog_unit = unit_bits;
      g_dungeon_dialog_scene = scene_bits;
      g_dungeon_dialog_at = GetTickCount64();
    }
  } else {
    // 对话面板可能延迟出现，正式副本会保留同一扇门持续重试。
    // 场景、门地址和传送门类型已在上方重新校验，不用短时限让状态永久失效。
    if (g_dungeon_dialog_unit != unit_bits || g_dungeon_dialog_scene != scene_bits) {
      ok = false;
      diag = "dialog_unit_mismatch";
    }
    if (g_treasure_waiting != confirm_only) {
      ok = false;
      if (diag.empty()) diag = "confirm_phase_mismatch";
    }
    if (treasure && GetTickCount64() - g_dungeon_dialog_at > 30000) {
      ok = false;
      if (diag.empty()) diag = "dialog_expired";
    }
    void* root_class = FindRuntimeClass(&api, domain, "GRoot", "FairyGUI");
    void* button_class = FindRuntimeClass(&api, domain, "GButton", "FairyGUI");
    void* component_class = FindRuntimeClass(&api, domain, "GComponent", "FairyGUI");
    void* button = nullptr;
    bool saw_dialog = false, dialog_clicked = false;
    if (ok)
      ConfirmDoorEnterDialog(&api, domain, &ok, &saw_dialog, &dialog_clicked, &matches,
                             treasure ? &treasure_left : nullptr, treasure ? &diag : nullptr);
    if (dialog_clicked) {
      // 即使调用结果不明也不能重复点击。
      g_dungeon_dialog_unit = 0;
      click_attempted = true;
    } else if (ok && !saw_dialog && !confirm_only) {
      if (treasure) {
        button = TreasureEntryButton(&api, domain, button_class, &ok, &diag);
        matches = button ? 1 : 0;
      } else {
        // 普通传送/对话面板仍沿用全局严格匹配“进入”类按钮。
        void* root = DoorInvoke(&api, FindMethod(&api, root_class, "get_inst", 0), nullptr, nullptr, &ok);
        int budget = 3000;
        matches = 0;
        if (ok && button_class && component_class)
          FindDoorEnterButton(&api, root, button_class, component_class, &button, &matches, &budget, 0, &ok, 0);
      }
      if (ok && matches == 1 && button) {
        bool down_effect = false, click_call = true;
        void* args[] = {&down_effect, &click_call};
        if (treasure) {
          // 后续只允许同一扇门的次数确认，不能再点一次“进入”。
          g_treasure_waiting = true;
          g_dungeon_dialog_at = GetTickCount64();
        } else g_dungeon_dialog_unit = 0;
        click_attempted = true;
        DoorInvoke(&api, FindMethod(&api, button_class, "FireClick", 2), button, args, &ok);
      }
    }
    if (treasure && ok) {
      const char* state = treasure_left == 0 ? "exhausted" : dialog_clicked ? "confirmed" :
                          g_treasure_waiting ? "awaiting_confirm" : "pending";
      if (treasure_left == 0 || dialog_clicked) {
        g_dungeon_dialog_unit = 0;
        g_treasure_waiting = false;
      }
      if (diag.empty() && strcmp(state, "pending") == 0) diag = "entry_not_ready";
      std::string diag_json;
      AppendJsonEscaped(&diag_json, diag);
      BridgeDetachThread(api, thread);
      AppendResponse("{\"state\":\"%s\",\"remaining\":%d,\"diag\":\"%s\"}",
                     state, treasure_left, diag_json.c_str());
      SetNote("treasure entry checked");
      return true;
    }
    waiting_for_button = ok && !click_attempted && matches == 0;
    if (!click_attempted) ok = false;
  }
  BridgeDetachThread(api, thread);
  std::string diag_json;
  AppendJsonEscaped(&diag_json, diag);
  AppendResponse("{\"dispatched\":%s,\"mode\":\"%s\",\"diag\":\"%s\"}", ok ? "true" : "false",
                 g_shared->argument2 == 0 ? "dialog" : "enter", diag_json.c_str());
  SetNote(ok ? "dungeon door action dispatched" : click_attempted
          ? "dungeon door: enter click result unknown" : waiting_for_button
          ? "dungeon door: enter button not ready" : matches > 1
          ? "dungeon door: ambiguous enter buttons" : "dungeon door: enter button unavailable");
  return ok;
}

// ── NPC 远程任务（调用热更 TaskMessage 的接取/提交）───────────────────────
// 参数约定：
//   argument0 = GameScene 地址
//   argument1 = NPC 运行时 unit_id
//   argument2 = 模式：0=探测方法签名，1=接取任务，2=提交任务
//   note      = "taskConfigId,serverTaskId,rewardItemId"（十进制，逗号分隔）
static bool FindTaskMessageMethod(Il2CppApi* api, void* klass, const char* name,
                                  uint32_t param_count, void** out) {
  if (!api || !klass || !name || !out) return false;
  void* iterator = nullptr;
  while (void* method = api->class_get_methods(klass, &iterator)) {
    const char* method_name = api->method_get_name(method);
    if (method_name && strcmp(method_name, name) == 0 &&
        api->method_get_param_count(method) == param_count) {
      *out = method;
      return true;
    }
  }
  return false;
}

// Read-only ground probe. Only a verified Unity TerrainCollider is accepted;
// other colliders (characters, roofs, props) are returned as untrusted.
static bool InvokeGroundProbe() {
  if (!g_shared || !g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("ground probe rejected: game main thread unavailable"); return false;
  }
  char spec[192] = {};
  CopySharedNote(spec, sizeof(spec));
  float x = 0, z = 0;
  if (sscanf_s(spec, "%f,%f", &x, &z) != 2 || !isfinite(x) || !isfinite(z) ||
      fabsf(x) > 100000 || fabsf(z) > 100000) {
    SetNote("ground probe rejected: invalid coordinates"); return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) { SetNote("ground probe: runtime unavailable"); return false; }
  void* domain = api.domain_get();
  void* physics = domain ? FindRuntimeClass(&api, domain, "Physics", "UnityEngine") : nullptr;
  void* hit_class = domain ? FindRuntimeClass(&api, domain, "RaycastHit", "UnityEngine") : nullptr;
  void* object_class = domain ? FindRuntimeClass(&api, domain, "Object", "UnityEngine") : nullptr;
  const char* ray_types[] = {"UnityEngine.Vector3", "UnityEngine.Vector3", "UnityEngine.RaycastHit&", "System.Single", "System.Int32", "UnityEngine.QueryTriggerInteraction"};
  const char* id_types[] = {"System.Int32"};
  void* raycast = physics ? FindTypedMethod(&api, physics, "Raycast", ray_types, 6) : nullptr;
  void* find_object = object_class ? FindTypedMethod(&api, object_class, "FindObjectFromInstanceID", id_types, 1) : nullptr;
  if (!raycast || !find_object || !hit_class ||
      !HasFieldOffset(&api, hit_class, "m_Point", 16) ||
      !HasFieldOffset(&api, hit_class, "m_Normal", 28) ||
      !HasFieldOffset(&api, hit_class, "m_FaceID", 40) ||
      !HasFieldOffset(&api, hit_class, "m_Distance", 44) ||
      !HasFieldOffset(&api, hit_class, "m_UV", 48) ||
      !HasFieldOffset(&api, hit_class, "m_Collider", 56)) {
    SetNote("ground probe: unsupported raycast layout"); return false;
  }
  struct Hit { UnityVector3 point, normal; uint32_t face; float distance, uv[2]; int32_t collider; } hit{};
  static_assert(sizeof(Hit) == 44, "unexpected Unity RaycastHit size");
  UnityVector3 origin{x, 1000.0f, z}, direction{0, -1, 0};
  float distance = 2000.0f;
  int32_t mask = -1, triggers = 1; // QueryTriggerInteraction.Ignore
  void* args[] = {&origin, &direction, &hit, &distance, &mask, &triggers};
  void* exception = nullptr;
  void* boxed = api.runtime_invoke(raycast, nullptr, args, &exception);
  bool has_hit = false;
  __try { has_hit = boxed && !exception && *reinterpret_cast<uint8_t*>(static_cast<uint8_t*>(boxed) + 16); }
  __except (EXCEPTION_EXECUTE_HANDLER) { SetNote("ground probe: invalid result"); return false; }
  if (exception || !boxed) { SetNote("ground probe: raycast failed"); return false; }
  if (!has_hit) { AppendResponse("{\"hit\":false}"); SetNote("ground probe: no collision"); return true; }
  if (!isfinite(hit.point.x) || !isfinite(hit.point.y) || !isfinite(hit.point.z) ||
      fabsf(hit.point.x - x) > 0.1f || fabsf(hit.point.z - z) > 0.1f) {
    SetNote("ground probe: invalid hit position"); return false;
  }
  void* object_args[] = {&hit.collider};
  exception = nullptr;
  void* collider = hit.collider ? api.runtime_invoke(find_object, nullptr, object_args, &exception) : nullptr;
  void* klass = collider && !exception ? ReadObjectClass(collider) : nullptr;
  const char* name = klass ? api.class_get_name(klass) : nullptr;
  const char* ns = klass ? api.class_get_namespace(klass) : nullptr;
  bool terrain = name && ns && strcmp(name, "TerrainCollider") == 0 && strcmp(ns, "UnityEngine") == 0;
  // Class names from IL2CPP are identifiers; do not emit arbitrary object names.
  bool safe_name = name && *name;
  for (const char* p = name; safe_name && *p; ++p)
    if (!((*p >= 'A' && *p <= 'Z') || (*p >= 'a' && *p <= 'z') ||
          (*p >= '0' && *p <= '9') || *p == '_')) safe_name = false;
  AppendResponse("{\"hit\":true,\"height\":%.4f,\"terrain\":%s,\"collider_type\":\"%s\",\"normal_y\":%.4f}",
                 hit.point.y, terrain ? "true" : "false", safe_name ? name : "unknown", hit.normal.y);
  SetNote("ground probe completed"); return true;
}

static bool InvokeTaskAction() {
  ClearResponse();
  if (!g_shared) return false;
  if (g_shared->argument2 == 90) return InvokeGroundProbe();
  const uint64_t scene = g_shared->argument0;
  const int64_t npc_unit_id = g_shared->argument1;
  const uint32_t mode = g_shared->argument2;
  if (mode > 5) {
    SetNote("task action rejected: invalid mode");
    return false;
  }
  if (mode != 0 && (scene < 0x10000 || scene >= 0x0000800000000000ULL)) {
    SetNote("task action rejected: invalid scene address");
    return false;
  }
  char spec[192] = {};
  CopySharedNote(spec, sizeof(spec));
  long long values[3] = {0, 0, 0};
  const char* cursor = spec;
  for (int index = 0; index < 3 && cursor && *cursor; ++index) {
    char* end = nullptr;
    values[index] = strtoll(cursor, &end, 10);
    if (!end || end == cursor) break;
    cursor = (*end == ',') ? end + 1 : nullptr;
  }
  const int32_t task_config_id = static_cast<int32_t>(values[0]);
  const int64_t server_task_id = static_cast<int64_t>(values[1]);
  const int32_t reward_item_id = static_cast<int32_t>(values[2]);

  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("task action unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  if (!domain) {
    SetNote("task action unavailable: il2cpp domain missing");
    return false;
  }
  void* thread = BridgeAttachThread(api, domain);
  if (!thread) {
    SetNote("task action unavailable: il2cpp thread attach failed");
    return false;
  }
  void* klass = FindClassByName(&api, "Game.Hotfix.dll", "Sining", "TaskMessage");
  if (!klass) {
    BridgeDetachThread(api, thread);
    SetNote("task action: Sining.TaskMessage not found");
    return false;
  }

  if (mode == 0) {
    void* get_method = nullptr;
    void* submit_method = nullptr;
    FindTaskMessageMethod(&api, klass, "TaskGet", 3, &get_method);
    FindTaskMessageMethod(&api, klass, "TaskSubmitTask", 4, &submit_method);
    AppendResponse("{\"class\":\"Sining.TaskMessage\",\"found\":1,\"methods\":[");
    bool first = true;
    for (void* method : {get_method, submit_method}) {
      if (!method) continue;
      AppendResponse("%s{\"name\":\"%s\",\"params\":[", first ? "" : ",",
                     api.method_get_name(method));
      first = false;
      const uint32_t count = api.method_get_param_count(method);
      for (uint32_t index = 0; index < count; ++index) {
        const void* type = api.method_get_param(method, index);
        const char* parameter_name = api.method_get_param_name(method, index);
        const char* type_name = type ? api.type_get_name(type) : "";
        AppendResponse("%s{\"name\":\"%s\",\"type\":\"%s\"}", index ? "," : "",
                       parameter_name ? parameter_name : "", type_name ? type_name : "");
      }
      AppendResponse("]}");
    }
    AppendResponse("],\"task_get\":%d,\"task_submit\":%d}",
                   get_method ? 1 : 0, submit_method ? 1 : 0);
    BridgeDetachThread(api, thread);
    SetNote("task action probe complete");
    return true;
  }

  if (mode == 3 && npc_unit_id != 7104 && npc_unit_id != 7006) {
    BridgeDetachThread(api, thread);
    SetNote("gang task action rejected: unsupported gang task type");
    return false;
  }
  if (mode == 5 && npc_unit_id <= 0) {
    BridgeDetachThread(api, thread);
    SetNote("task give up rejected: invalid task id");
    return false;
  }
  const char* target_name = mode == 1 ? "TaskGet" : mode == 2 ? "TaskSubmitTask" : mode == 3 ? "GangTaskReceive" : mode == 4 ? "GetGangTaskInfo" : "GiveUpTask";
  const uint32_t target_params = mode == 1 ? 3u : mode == 2 ? 4u : mode == 4 ? 1u : 2u;
  void* target = nullptr;
  if (!FindTaskMessageMethod(&api, klass, target_name, target_params, &target)) {
    BridgeDetachThread(api, thread);
    SetNote(mode == 1 ? "task action: TaskGet not found"
                      : "task action: TaskSubmitTask not found");
    return false;
  }

  void* exception = nullptr;
  bool dispatched = false;
  int64_t arg_npc = npc_unit_id;
  if (mode == 1) {
    int32_t arg_task = task_config_id;
    void* arguments[] = {
        reinterpret_cast<void*>(static_cast<uintptr_t>(scene)), &arg_npc, &arg_task};
    dispatched = InvokeManagedGuarded(&api, target, nullptr, arguments, &exception);
  } else if (mode == 2) {
    int64_t arg_task = server_task_id;
    int32_t arg_reward = reward_item_id;
    void* arguments[] = {
        reinterpret_cast<void*>(static_cast<uintptr_t>(scene)), &arg_npc, &arg_task,
        &arg_reward};
    dispatched = InvokeManagedGuarded(&api, target, nullptr, arguments, &exception);
  } else if (mode == 3) {
    int32_t type = static_cast<int32_t>(npc_unit_id);
    void* arguments[] = {reinterpret_cast<void*>(static_cast<uintptr_t>(scene)), &type};
    dispatched = InvokeManagedGuarded(&api, target, nullptr, arguments, &exception);
  } else if (mode == 4) {
    void* arguments[] = {reinterpret_cast<void*>(static_cast<uintptr_t>(scene))};
    dispatched = InvokeManagedGuarded(&api, target, nullptr, arguments, &exception);
  } else {
    int64_t task_id = npc_unit_id;
    void* arguments[] = {reinterpret_cast<void*>(static_cast<uintptr_t>(scene)), &task_id};
    dispatched = InvokeManagedGuarded(&api, target, nullptr, arguments, &exception);
  }
  const char* exception_class = exception ? SafeClassName(&api, exception) : "";
  AppendResponse(
      "{\"dispatched\":%s,\"mode\":\"%s\",\"class\":\"Sining.TaskMessage\","
      "\"method\":\"%s\",\"scene\":\"0x%llX\",\"npc_unit_id\":%lld,"
      "\"task_config_id\":%d,\"server_task_id\":%lld,\"reward_item_id\":%d,"
      "\"exception\":\"%s\"}",
      (dispatched && !exception) ? "true" : "false",
      mode == 1 ? "accept" : mode == 2 ? "submit" : mode == 3 ? "gang_receive" : mode == 4 ? "gang_info" : "give_up", target_name,
      static_cast<unsigned long long>(scene),
      static_cast<long long>(npc_unit_id), task_config_id,
      static_cast<long long>(server_task_id), reward_item_id, exception_class);
  BridgeDetachThread(api, thread);
  if (!dispatched) {
    SetNote("task action raised native exception");
    return false;
  }
  SetNote(exception ? "task action raised managed exception" : "task action dispatched");
  return true;
}

// ── 使用道具（Sining.ContainerMessage.UseItemByConfigId）─────────────────
// 参数约定：
//   argument0 = GameScene 地址（仅用于响应记录，便于排查）
//   argument1 = 道具配置 ID（例如 心镜•鹰喙龟 = 426011）
//   argument2 = 模式：0=探测 ContainerMessage 的 UseItem 方法签名，1=使用道具
static bool InvokeItemUse() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t scene_bits = static_cast<uint64_t>(g_shared->argument0);
  const int32_t config_id = static_cast<int32_t>(g_shared->argument1);
  const uint32_t mode = g_shared->argument2;
  if (mode > 1) {
    SetNote("item use rejected: invalid mode");
    return false;
  }
  if (mode == 1 && config_id <= 0) {
    SetNote("item use rejected: invalid config id");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("item use unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("item use unavailable: il2cpp thread attach failed");
    return false;
  }
  void* message_class =
      FindClassByName(&api, "Game.Hotfix.dll", "Sining", "ContainerMessage");
  if (!message_class) {
    BridgeDetachThread(api, thread);
    SetNote("item use: Sining.ContainerMessage not found");
    return false;
  }
  if (mode == 0) {
    AppendResponse("{\"class\":\"Sining.ContainerMessage\",\"methods\":[");
    bool first = true;
    void* iterator = nullptr;
    while (void* method = api.class_get_methods(message_class, &iterator)) {
      const char* name = api.method_get_name(method);
      if (!name || !strstr(name, "Item")) continue;
      AppendResponse("%s{\"name\":\"%s\",\"params\":[", first ? "" : ",", name);
      first = false;
      const uint32_t count = api.method_get_param_count(method);
      for (uint32_t index = 0; index < count; ++index) {
        const void* type = api.method_get_param(method, index);
        const char* type_name = type ? api.type_get_name(type) : "";
        AppendResponse("%s\"%s\"", index ? "," : "", type_name ? type_name : "");
      }
      AppendResponse("]}");
    }
    AppendResponse("]}");
    BridgeDetachThread(api, thread);
    SetNote("item use probe complete");
    return true;
  }
  void* scene_class = FindRuntimeClass(&api, domain, "Scene", "Sining");
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  bool scene_valid = false;
  __try {
    scene_valid = scene_class && scene_bits >= 0x10000 &&
                  scene_bits < 0x0000800000000000ULL &&
                  *reinterpret_cast<void**>(scene) == scene_class;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    scene_valid = false;
  }
  if (!scene_valid) {
    BridgeDetachThread(api, thread);
    SetNote("item use rejected: invalid Scene address");
    return false;
  }
  // 实机签名（2026111601 反射）：
  //   UseItem(Sining.Scene, System.Int32 configId,
  //           System.Action<H_M2C_UseItemByConfigId>, System.Int32 containerType)
  void* target = nullptr;
  void* iterator = nullptr;
  while (void* method = api.class_get_methods(message_class, &iterator)) {
    const char* name = api.method_get_name(method);
    if (!name || strcmp(name, "UseItem") != 0) continue;
    if (api.method_get_param_count(method) != 4) continue;
    const void* scene_type = api.method_get_param(method, 0);
    const void* config_type = api.method_get_param(method, 1);
    const void* callback_type = api.method_get_param(method, 2);
    const char* scene_name = scene_type ? api.type_get_name(scene_type) : "";
    const char* config_name = config_type ? api.type_get_name(config_type) : "";
    const char* callback_name = callback_type ? api.type_get_name(callback_type) : "";
    if (!scene_name || strcmp(scene_name, "Sining.Scene") != 0) continue;
    if (!config_name || strcmp(config_name, "System.Int32") != 0) continue;
    if (!callback_name || !strstr(callback_name, "Action")) continue;
    target = method;
    break;
  }
  if (!target) {
    BridgeDetachThread(api, thread);
    SetNote("item use: UseItem(Scene,int,Action,int) not found");
    return false;
  }
  int32_t argument_config = config_id;
  int32_t argument_container = 1;  // InventoryContainerType：1=背包
  void* arguments[] = {scene, &argument_config, nullptr, &argument_container};
  void* exception = nullptr;
  const bool dispatched =
      InvokeManagedGuarded(&api, target, nullptr, arguments, &exception);
  const char* exception_class = exception ? SafeClassName(&api, exception) : "";
  AppendResponse(
      "{\"dispatched\":%s,\"class\":\"Sining.ContainerMessage\",\"method\":\"%s\","
      "\"config_id\":%d,\"container\":%d,\"scene\":\"0x%llX\",\"exception\":\"%s\"}",
      (dispatched && !exception) ? "true" : "false", api.method_get_name(target),
      config_id, argument_container, static_cast<unsigned long long>(scene_bits),
      exception_class);
  BridgeDetachThread(api, thread);
  if (!dispatched) {
    SetNote("item use raised native exception");
    return false;
  }
  SetNote(exception ? "item use raised managed exception" : "item use dispatched");
  return true;
}

// 回城旗按地图传送：调用原生 ContainerMessage.ItemTeleportation（带响应回调包装）。
// 参数：argument0 = Scene 地址，argument1 = 背包回城旗实例 ID，argument2 = 目标 MapConfig 对象地址。
static bool InvokeItemTeleport() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t scene_bits = static_cast<uint64_t>(g_shared->argument0);
  const int64_t item_id = static_cast<int64_t>(g_shared->argument1);
  const uint64_t config_bits = static_cast<uint64_t>(g_shared->argument2);
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL ||
      item_id <= 0 || config_bits < 0x10000 || config_bits >= 0x0000800000000000ULL) {
    SetNote("item teleport rejected: invalid arguments");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("item teleport: runtime unavailable");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("item teleport: thread unavailable");
    return false;
  }
  void* message_class =
      FindClassByName(&api, "Game.Hotfix.dll", "Sining", "ContainerMessage");
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  void* config = reinterpret_cast<void*>(static_cast<uintptr_t>(config_bits));
  bool valid = message_class != nullptr;
  __try {
    void* scene_klass = ReadObjectClass(scene);
    void* config_klass = ReadObjectClass(config);
    const char* scene_klass_name = scene_klass ? api.class_get_name(scene_klass) : "";
    const char* config_klass_name = config_klass ? api.class_get_name(config_klass) : "";
    valid = valid && scene_klass_name && strcmp(scene_klass_name, "Scene") == 0 &&
            config_klass_name && strcmp(config_klass_name, "MapConfig") == 0;
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    valid = false;
  }
  if (!valid) {
    BridgeDetachThread(api, thread);
    SetNote("item teleport rejected: invalid Scene or MapConfig");
    return false;
  }
  // 实机签名：ItemTeleportation(Sining.Scene, System.Int64 itemId,
  //                             Sining.MapConfig config, Action<H_M2C_UseItemChuanSong>)
  void* target = nullptr;
  void* iterator = nullptr;
  while (void* method = api.class_get_methods(message_class, &iterator)) {
    const char* name = api.method_get_name(method);
    if (!name || strcmp(name, "ItemTeleportation") != 0) continue;
    if (api.method_get_param_count(method) != 4) continue;
    const void* arg0 = api.method_get_param(method, 0);
    const void* arg1 = api.method_get_param(method, 1);
    const void* arg2 = api.method_get_param(method, 2);
    const void* arg3 = api.method_get_param(method, 3);
    const char* n0 = arg0 ? api.type_get_name(arg0) : "";
    const char* n1 = arg1 ? api.type_get_name(arg1) : "";
    const char* n2 = arg2 ? api.type_get_name(arg2) : "";
    const char* n3 = arg3 ? api.type_get_name(arg3) : "";
    if (!n0 || strcmp(n0, "Sining.Scene") != 0) continue;
    if (!n1 || strcmp(n1, "System.Int64") != 0) continue;
    if (!n2 || strcmp(n2, "Sining.MapConfig") != 0) continue;
    if (!n3 || !strstr(n3, "Action")) continue;
    target = method;
    break;
  }
  if (!target) {
    BridgeDetachThread(api, thread);
    SetNote("item teleport: ItemTeleportation method not found");
    return false;
  }
  int64_t argument_item = item_id;
  void* arguments[] = {scene, &argument_item, config, nullptr};
  void* exception = nullptr;
  const bool dispatched =
      InvokeManagedGuarded(&api, target, nullptr, arguments, &exception);
  const char* exception_class = exception ? SafeClassName(&api, exception) : "";
  AppendResponse(
      "{\"dispatched\":%s,\"class\":\"Sining.ContainerMessage\",\"method\":\"%s\","
      "\"item_id\":%lld,\"config\":\"0x%llX\",\"scene\":\"0x%llX\",\"exception\":\"%s\"}",
      (dispatched && !exception) ? "true" : "false", api.method_get_name(target),
      static_cast<long long>(item_id), static_cast<unsigned long long>(config_bits),
      static_cast<unsigned long long>(scene_bits), exception_class);
  BridgeDetachThread(api, thread);
  if (!dispatched) {
    SetNote("item teleport raised native exception");
    return false;
  }
  SetNote(exception ? "item teleport raised managed exception" : "item teleport dispatched");
  return true;
}

// 本地切图实验：构造 H_M2C_TransferStart 并直接调用
// H_M2C_TransferStart_Handler.Run(session, message)。
// 参数：argument0 = Session 地址，argument1 = 目标 MapConfig 地址，argument2 = 线路号。
static void* TransferFindField(Il2CppApi* api, void* klass, const char* name) {
  if (!api || !klass || !name) return nullptr;
  for (void* current = klass; current; current = api->class_get_parent(current)) {
    void* iterator = nullptr;
    while (void* field = api->class_get_fields(current, &iterator)) {
      const char* field_name = api->field_get_name(field);
      if (field_name && strcmp(field_name, name) == 0) return field;
    }
  }
  return nullptr;
}

static bool TransferObjectIs(Il2CppApi* api, void* object, const char* expected) {
  if (!api || !object || !expected) return false;
  void* klass = ReadObjectClass(object);
  if (!klass) return false;
  const char* name = api->class_get_name(klass);
  return name && strcmp(name, expected) == 0;
}

static void* TransferNewObject(Il2CppApi* api, void* klass, bool* ok) {
  if (!api || !klass || !ok) {
    if (ok) *ok = false;
    return nullptr;
  }
  void* object = api->object_new(klass);
  if (!object) {
    *ok = false;
    return nullptr;
  }
  void* ctor = FindMethod(api, klass, ".ctor", 0);
  if (ctor) {
    void* exception = nullptr;
    if (!InvokeManagedGuarded(api, ctor, object, nullptr, &exception) || exception) {
      *ok = false;
      return nullptr;
    }
  }
  return object;
}

static bool TransferWriteValue(Il2CppApi* api, void* object, void* klass,
                               const char* field_name, const void* source,
                               size_t size) {
  if (!api || !object || !klass || !field_name || !source || size == 0) return false;
  void* field = TransferFindField(api, klass, field_name);
  if (!field) return false;
  const int32_t offset = api->field_get_offset(field);
  if (offset < 0x10 || offset > 0x10000) return false;
  memcpy(reinterpret_cast<uint8_t*>(object) + offset, source, size);
  return true;
}

static bool TransferWriteRef(Il2CppApi* api, void* object, void* klass,
                             const char* field_name, void* value) {
  if (!api || !object || !klass || !field_name) return false;
  void* field = TransferFindField(api, klass, field_name);
  if (!field) return false;
  const int32_t offset = api->field_get_offset(field);
  if (offset < 0x10 || offset > 0x10000) return false;
  void** slot = reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(object) + offset);
  if (api->gc_wbarrier_set_field) {
    api->gc_wbarrier_set_field(object, slot, value);
  } else {
    *slot = value;
  }
  return true;
}

static void* TransferNewListForField(Il2CppApi* api, void* owner_klass,
                                     const char* field_name, bool* ok) {
  if (!api || !owner_klass || !field_name || !ok) {
    if (ok) *ok = false;
    return nullptr;
  }
  void* field = TransferFindField(api, owner_klass, field_name);
  if (!field || !api->field_get_type || !api->class_from_type) {
    *ok = false;
    return nullptr;
  }
  const void* field_type = api->field_get_type(field);
  void* list_klass = field_type ? api->class_from_type(field_type) : nullptr;
  return TransferNewObject(api, list_klass, ok);
}

struct TransferStartResult {
  uint64_t session = 0;
  uint64_t config = 0;
  uint64_t hero = 0;
  int64_t hero_id = 0;
  int32_t map_id = 0;
  int32_t line = 0;
  void* exception = nullptr;
  const char* reason = "";
};

static bool TransferStartCore(Il2CppApi* api, uint64_t session_bits,
                              uint64_t config_bits, int32_t line,
                              TransferStartResult* result) {
  if (!api || !result) return false;
  void* session = reinterpret_cast<void*>(static_cast<uintptr_t>(session_bits));
  void* map_config = reinterpret_cast<void*>(static_cast<uintptr_t>(config_bits));
  if (!TransferObjectIs(api, session, "Session")) {
    result->reason = "invalid Session";
    return false;
  }
  if (!TransferObjectIs(api, map_config, "MapConfig")) {
    result->reason = "invalid MapConfig";
    return false;
  }
  uint8_t* session_bytes = reinterpret_cast<uint8_t*>(session);
  void* scene = *reinterpret_cast<void**>(session_bytes + 56);
  if (!TransferObjectIs(api, scene, "Scene")) {
    result->reason = "invalid Scene";
    return false;
  }
  void* hero = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(scene) + 104);
  if (!TransferObjectIs(api, hero, "Unit")) {
    result->reason = "invalid HeroUnit";
    return false;
  }
  uint8_t* hero_bytes = reinterpret_cast<uint8_t*>(hero);
  uint8_t* config_bytes = reinterpret_cast<uint8_t*>(map_config);
  const int32_t map_id = *reinterpret_cast<int32_t*>(config_bytes + 16);
  void* scene_name = *reinterpret_cast<void**>(config_bytes + 32);
  if (map_id <= 0 || map_id > 99999 || !scene_name) {
    result->reason = "invalid target MapConfig data";
    return false;
  }
  const int64_t hero_id = *reinterpret_cast<int64_t*>(hero_bytes + 16);
  const int32_t hero_config_id = *reinterpret_cast<int32_t*>(hero_bytes + 188);
  void* hero_name = *reinterpret_cast<void**>(hero_bytes + 112);
  const float pos_x = *reinterpret_cast<float*>(hero_bytes + 160);
  const float pos_z = *reinterpret_cast<float*>(hero_bytes + 168);
  const float angle_y = *reinterpret_cast<float*>(hero_bytes + 100);
  result->session = session_bits;
  result->config = config_bits;
  result->hero = reinterpret_cast<uintptr_t>(hero);
  result->hero_id = hero_id;
  result->map_id = map_id;
  result->line = line;

  void* position_class =
      FindClassByName(api, "Game.Hotfix.dll", "Sining", "PositionInfo");
  void* unit_info_class =
      FindClassByName(api, "Game.Hotfix.dll", "Sining", "UnitInfo");
  void* message_class =
      FindClassByName(api, "Game.Hotfix.dll", "Sining", "H_M2C_TransferStart");
  void* handler_class = FindClassByName(
      api, "Game.Hotfix.dll", "Sining", "H_M2C_TransferStart_Handler");
  void* run_method =
      handler_class ? FindMethod(api, handler_class, "Run", 2) : nullptr;
  if (!position_class || !unit_info_class || !message_class || !handler_class ||
      !run_method) {
    result->reason = "required transfer classes/methods not found";
    return false;
  }

  bool ok = true;
  void* position = TransferNewObject(api, position_class, &ok);
  if (!ok || !position) {
    result->reason = "PositionInfo allocation failed";
    return false;
  }
  if (!TransferWriteValue(api, position, position_class, "<X>k__BackingField",
                          &pos_x, sizeof(pos_x)) ||
      !TransferWriteValue(api, position, position_class, "<Z>k__BackingField",
                          &pos_z, sizeof(pos_z)) ||
      !TransferWriteValue(api, position, position_class, "<Y>k__BackingField",
                          &angle_y, sizeof(angle_y))) {
    result->reason = "PositionInfo field write failed";
    return false;
  }

  void* unit_info = TransferNewObject(api, unit_info_class, &ok);
  if (!ok || !unit_info) {
    result->reason = "UnitInfo allocation failed";
    return false;
  }
  const int64_t unit_id = hero_id;
  const int32_t config_id = hero_config_id;
  if (!TransferWriteValue(api, unit_info, unit_info_class,
                          "<UnitId>k__BackingField", &unit_id, sizeof(unit_id)) ||
      !TransferWriteValue(api, unit_info, unit_info_class,
                          "<ConfigId>k__BackingField", &config_id, sizeof(config_id)) ||
      !TransferWriteRef(api, unit_info, unit_info_class,
                        "<Position>k__BackingField", position) ||
      !TransferWriteRef(api, unit_info, unit_info_class,
                        "<NickName>k__BackingField", hero_name)) {
    result->reason = "UnitInfo scalar field write failed";
    return false;
  }
  const char* list_fields[] = {"Keys", "Values", "Buffs"};
  for (const char* list_field : list_fields) {
    ok = true;
    void* list = TransferNewListForField(api, unit_info_class, list_field, &ok);
    if (!ok || !list) {
      result->reason = "UnitInfo list allocation failed";
      return false;
    }
    if (!TransferWriteRef(api, unit_info, unit_info_class, list_field, list)) {
      result->reason = "UnitInfo list field write failed";
      return false;
    }
  }

  void* message = TransferNewObject(api, message_class, &ok);
  if (!ok || !message) {
    result->reason = "H_M2C_TransferStart allocation failed";
    return false;
  }
  const int64_t rpc_id = 0;
  const uint8_t false_value = 0;
  if (!TransferWriteValue(api, message, message_class, "<RpcId>k__BackingField",
                          &rpc_id, sizeof(rpc_id)) ||
      !TransferWriteValue(api, message, message_class, "<ConfigId>k__BackingField",
                          &map_id, sizeof(map_id)) ||
      !TransferWriteRef(api, message, message_class, "<SceneName>k__BackingField",
                        scene_name) ||
      !TransferWriteValue(api, message, message_class, "<IsLogin>k__BackingField",
                          &false_value, sizeof(false_value)) ||
      !TransferWriteValue(api, message, message_class, "<IsChangeLine>k__BackingField",
                          &false_value, sizeof(false_value)) ||
      !TransferWriteValue(api, message, message_class, "<Line>k__BackingField",
                          &line, sizeof(line)) ||
      !TransferWriteRef(api, message, message_class, "<UnitInfo>k__BackingField",
                        unit_info)) {
    result->reason = "H_M2C_TransferStart field write failed";
    return false;
  }

  void* handler = TransferNewObject(api, handler_class, &ok);
  if (!ok || !handler) {
    result->reason = "handler allocation failed";
    return false;
  }
  void* arguments[] = {session, message};
  void* exception = nullptr;
  const bool dispatched =
      InvokeManagedGuarded(api, run_method, handler, arguments, &exception);
  result->exception = exception;
  if (!dispatched) {
    result->reason = "native exception";
    return false;
  }
  if (exception) {
    result->reason = "managed exception";
    return false;
  }
  return true;
}

static bool InvokeTransferStart() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t session_bits = static_cast<uint64_t>(g_shared->argument0);
  const uint64_t config_bits = static_cast<uint64_t>(g_shared->argument1);
  int32_t line = static_cast<int32_t>(g_shared->argument2);
  if (line <= 0) line = 1;
  if (session_bits < 0x10000 || session_bits >= 0x0000800000000000ULL ||
      config_bits < 0x10000 || config_bits >= 0x0000800000000000ULL) {
    SetNote("transfer start rejected: invalid arguments");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("transfer start unavailable: il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("transfer start unavailable: thread attach failed");
    return false;
  }
  TransferStartResult result{};
  bool dispatched = false;
  __try {
    dispatched = TransferStartCore(&api, session_bits, config_bits, line, &result);
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    dispatched = false;
    result.reason = "native access violation";
  }
  BridgeDetachThread(api, thread);
  const char* exception_class =
      result.exception ? SafeClassName(&api, result.exception) : "";
  AppendResponse(
      "{\"dispatched\":%s,\"session\":\"0x%llX\",\"config\":\"0x%llX\","
      "\"hero\":\"0x%llX\",\"hero_id\":\"%lld\",\"map_id\":%d,\"line\":%d,"
      "\"exception\":\"%s\",\"reason\":\"%s\"}",
      dispatched ? "true" : "false",
      static_cast<unsigned long long>(result.session),
      static_cast<unsigned long long>(result.config),
      static_cast<unsigned long long>(result.hero),
      static_cast<long long>(result.hero_id), result.map_id, result.line,
      exception_class, result.reason ? result.reason : "");
  SetNote(dispatched ? "transfer start dispatched"
                     : "transfer start failed or raised exception");
  return dispatched;
}

// 本地外观：只刷新客户端角色模型，不发送服务器协议。
static void* FindUnitComponentForLocal(Il2CppApi* api, void* hero, void* scene,
                                       void* component_class) {
  if (!api || !hero || !scene || !component_class) return nullptr;
  void* entries = nullptr;
  int32_t count = 0;
  if (!RollDictionary(RollPtr(hero, 64), &entries, &count)) return nullptr;
  void* found = nullptr;
  for (int32_t i = 0; i < count; ++i) {
    auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
    if (RollInt(entry, 0) < 0) continue;
    void* candidate = RollPtr(entry, 16);
    if (ReadObjectClass(candidate) != component_class || !RollAlive(candidate)) continue;
    if (RollPtr(candidate, 56) != scene) continue;
    void* owner = RollPtr(candidate, 80);
    if (owner && owner != hero) continue;
    if (found) return nullptr;
    found = candidate;
  }
  return found;
}

// 把本地外观同步到角色属性，避免上马/下马/重建模型时被 AutoUpdate 覆盖回原外观。
static bool g_local_numeric_orig_saved[3] = {false, false, false};
static int32_t g_local_numeric_orig[3] = {0, 0, 0};
static const int32_t kLocalFashionNumericKeys[3] = {30130, 30131, 30132};

static void* LocalPropsComponent(Il2CppApi* api, void* hero, void* scene,
                                 void** system_out) {
  if (system_out) *system_out = nullptr;
  void* props_class =
      RollClass(api, api->domain_get(), "UPropertiesComponent", "Sining");
  void* props_system =
      RollClass(api, api->domain_get(), "UPropertiesComponentSystem", "Sining");
  if (!props_class || !props_system) return nullptr;
  // UPropertiesComponent 的 offset 80 是 PropertiesDict 而不是 <Unit>，不能走
  // FindUnitComponentForLocal 的 owner 检查；直接按角色 Tree 里的 class/scene 查找。
  void* entries = nullptr;
  int32_t count = 0;
  if (!RollDictionary(RollPtr(hero, 64), &entries, &count)) return nullptr;
  void* component = nullptr;
  for (int32_t i = 0; i < count; ++i) {
    auto* entry = static_cast<uint8_t*>(entries) + 32 + i * 24;
    if (RollInt(entry, 0) < 0) continue;
    void* candidate = RollPtr(entry, 16);
    if (ReadObjectClass(candidate) != props_class || !RollAlive(candidate)) continue;
    if (RollPtr(candidate, 56) != scene) continue;
    if (component) return nullptr;
    component = candidate;
  }
  if (!component) return nullptr;
  if (system_out) *system_out = props_system;
  return component;
}

static int32_t GetLocalFashionNumeric(Il2CppApi* api, void* hero, void* scene,
                                      int32_t key, int32_t unavailable = 0) {
  void* system = nullptr;
  void* component = LocalPropsComponent(api, hero, scene, &system);
  if (!component || !system) return unavailable;
  void* get_as_int = FindMethod(api, system, "GetAsInt", 2);
  if (!get_as_int) return unavailable;
  int32_t k = key;
  void* args[] = {component, &k};
  void* exception = nullptr;
  void* boxed = api->runtime_invoke(get_as_int, nullptr, args, &exception);
  if (!boxed || exception) return unavailable;
  return static_cast<int32_t>(static_cast<uint32_t>(RollInt(boxed, 16, false)));
}

static bool SetLocalFashionNumeric(Il2CppApi* api, void* hero, void* scene,
                                   int32_t key, int32_t value) {
  void* system = nullptr;
  void* component = LocalPropsComponent(api, hero, scene, &system);
  if (!component || !system) return false;
  void* set_method = FindMethod(api, system, "Set", 4);
  if (!set_method) return false;
  int32_t k = key;
  int64_t v = static_cast<int64_t>(value);
  bool publish = false;
  void* args[] = {component, &k, &v, &publish};
  void* exception = nullptr;
  bool ok = InvokeManagedGuarded(api, set_method, nullptr, args, &exception);
  return ok && exception == nullptr;
}

static int32_t ResolveLocalFashionNumeric(Il2CppApi* api, void* hero, void* scene,
                                          int slot, int32_t requested) {
  const int32_t key = kLocalFashionNumericKeys[slot];
  if (requested > 0) {
    if (!g_local_numeric_orig_saved[slot]) {
      g_local_numeric_orig[slot] = GetLocalFashionNumeric(api, hero, scene, key);
      g_local_numeric_orig_saved[slot] = true;
    }
    return requested;
  }
  if (g_local_numeric_orig_saved[slot]) return g_local_numeric_orig[slot];
  return GetLocalFashionNumeric(api, hero, scene, key);
}

// 播放/移除角色身上某件外观自带的特效（ItemConfig.EffectName）。
static bool PlayLocalSkinEffect(Il2CppApi* api, void* hero, void* scene,
                                int32_t equip_pos, int32_t item_id,
                                const char** reason) {
  if (reason) *reason = "";
  void* effect_class =
      RollClass(api, api->domain_get(), "SkinAddEffectComponent", "Sining");
  void* effect_system =
      RollClass(api, api->domain_get(), "SkinAddEffectComponentSystem", "Sining");
  void* play = effect_system
                   ? FindMethod(api, effect_system, "PlayEffectByEquipPosition", 3)
                   : nullptr;
  if (!effect_class || !effect_system || !play) {
    if (reason) *reason = "skin effect classes/methods not found";
    return false;
  }
  void* component = FindUnitComponentForLocal(api, hero, scene, effect_class);
  if (!component) {
    // 主角默认没有 SkinAddEffectComponent；按客户端正常方式通过
    // Entity.AddComponent(System.Type) 添加后再播放光效。
    void* entity_class = RollClass(api, api->domain_get(), "Entity", "Sining");
    void* add_component = nullptr;
    if (entity_class) {
      void* method_iter = nullptr;
      while (void* candidate = api->class_get_methods(entity_class, &method_iter)) {
        const char* name = api->method_get_name(candidate);
        if (!name || strcmp(name, "AddComponent") != 0 ||
            api->method_get_param_count(candidate) != 1) {
          continue;
        }
        const void* param_type = api->method_get_param(candidate, 0);
        const char* param_name = param_type ? api->type_get_name(param_type) : nullptr;
        if (param_name && (strcmp(param_name, "System.Type") == 0 ||
                           strstr(param_name, "Type") != nullptr)) {
          add_component = candidate;
          break;
        }
      }
    }
    void* exception = nullptr;
    if (add_component && api->class_get_type && api->type_get_object) {
      const void* effect_type = api->class_get_type(effect_class);
      void* type_object = effect_type ? api->type_get_object(effect_type) : nullptr;
      if (type_object) {
        void* args[] = {type_object};
        InvokeManagedGuarded(api, add_component, hero, args, &exception);
      }
    }
    if (exception) {
      if (reason) *reason = "add SkinAddEffectComponent failed";
      return false;
    }
    component = FindUnitComponentForLocal(api, hero, scene, effect_class);
    if (!component) {
      if (reason) *reason = "SkinAddEffectComponent unavailable on hero";
      return false;
    }
  }
  void* exception = nullptr;
  int32_t pos = equip_pos;
  int32_t item = item_id;
  void* args[] = {component, &pos, &item};
  bool dispatched = InvokeManagedGuarded(api, play, nullptr, args, &exception);
  if (!dispatched || exception) {
    if (reason) *reason = exception ? "managed exception" : "effect play failed";
    return false;
  }
  return true;
}

// 在指定挂载单位上补发坐骑自带光效（UnitConfig.EffectName）。
static bool ApplyLocalMountEffect(Il2CppApi* api, void* mount_unit, int32_t mount_id) {
  if (!mount_unit || mount_id <= 0) return false;
  void* effect_class =
      RollClass(api, api->domain_get(), "UMountAddEffect", "Sining");
  void* effect_system =
      RollClass(api, api->domain_get(), "UMountAddEffectSystem", "Sining");
  void* show = effect_system ? FindMethod(api, effect_system, "ShowEffect", 2)
                             : nullptr;
  if (!effect_class || !effect_system || !show) return false;
  void* scene = RollPtr(mount_unit, 56);
  void* component = FindUnitComponentForLocal(api, mount_unit, scene, effect_class);
  if (!component) {
    void* entity_class = RollClass(api, api->domain_get(), "Entity", "Sining");
    void* add_component = nullptr;
    if (entity_class) {
      void* method_iter = nullptr;
      while (void* candidate = api->class_get_methods(entity_class, &method_iter)) {
        const char* name = api->method_get_name(candidate);
        if (!name || strcmp(name, "AddComponent") != 0 ||
            api->method_get_param_count(candidate) != 1) {
          continue;
        }
        const void* param_type = api->method_get_param(candidate, 0);
        const char* param_name = param_type ? api->type_get_name(param_type) : nullptr;
        if (param_name && (strcmp(param_name, "System.Type") == 0 ||
                           strstr(param_name, "Type") != nullptr)) {
          add_component = candidate;
          break;
        }
      }
    }
    if (add_component && api->class_get_type && api->type_get_object) {
      const void* effect_type = api->class_get_type(effect_class);
      void* type_object = effect_type ? api->type_get_object(effect_type) : nullptr;
      if (type_object) {
        void* exception = nullptr;
        void* args[] = {type_object};
        InvokeManagedGuarded(api, add_component, mount_unit, args, &exception);
      }
    }
    component = FindUnitComponentForLocal(api, mount_unit, scene, effect_class);
  }
  if (!component) return false;
  int32_t id = mount_id;
  void* args[] = {component, &id};
  void* exception = nullptr;
  bool dispatched = InvokeManagedGuarded(api, show, nullptr, args, &exception);
  return dispatched && exception == nullptr;
}

static bool InvokeLocalFashion() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t scene_bits = static_cast<uint64_t>(g_shared->argument0);
  int32_t head_id = static_cast<int32_t>(g_shared->argument1);
  int32_t body_id = static_cast<int32_t>(g_shared->argument2);
  if (head_id < 0) head_id = 0;
  if (body_id < 0) body_id = 0;
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL) {
    SetNote("local fashion rejected: invalid scene");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("local fashion unavailable: il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("local fashion unavailable: thread attach failed");
    return false;
  }
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  void* scene_class = RollClass(&api, domain, "Scene", "Sining");
  void* unit_class = RollClass(&api, domain, "Unit", "Sining");
  void* skin_class = RollClass(&api, domain, "USkinMeshComponent", "Sining");
  void* skin_system =
      RollClass(&api, domain, "USkinMeshComponentSystem", "Sining");
  void* update_head =
      skin_system ? FindMethod(&api, skin_system, "UpdateHeadId", 3) : nullptr;
  void* update_body =
      skin_system ? FindMethod(&api, skin_system, "UpdateBodyId", 3) : nullptr;
  void* auto_head =
      skin_system ? FindMethod(&api, skin_system, "AutoUpdateSkinHead", 1) : nullptr;
  void* auto_body =
      skin_system ? FindMethod(&api, skin_system, "AutoUpdateSkinBody", 1) : nullptr;
  bool ok = false;
  bool head_ok = false;
  bool body_ok = false;
  bool effect_head_ok = false;
  bool effect_body_ok = false;
  void* exception = nullptr;
  const char* reason = "";
  const char* effect_head_reason = "";
  const char* effect_body_reason = "";
  if (scene_class && unit_class && skin_class && skin_system && update_head &&
      update_body && ReadObjectClass(scene) == scene_class && RollAlive(scene)) {
    void* hero = RollPtr(scene, 104);
    if (hero && ReadObjectClass(hero) == unit_class && RollAlive(hero) &&
        RollPtr(hero, 56) == scene) {
      void* skin = FindUnitComponentForLocal(&api, hero, scene, skin_class);
      if (skin) {
        head_id = ResolveLocalFashionNumeric(&api, hero, scene, 0, head_id);
        body_id = ResolveLocalFashionNumeric(&api, hero, scene, 1, body_id);
        bool numeric_head_ok =
            SetLocalFashionNumeric(&api, hero, scene, 30130, head_id);
        bool numeric_body_ok =
            SetLocalFashionNumeric(&api, hero, scene, 30131, body_id);
        if (head_id <= 0) {
          if (auto_head) {
            void* args[] = {skin};
            head_ok = InvokeManagedGuarded(&api, auto_head, nullptr, args, &exception);
          }
        } else {
          int32_t value = head_id;
          void* args[] = {skin, &value, nullptr};
          head_ok = InvokeManagedGuarded(&api, update_head, nullptr, args, &exception);
        }
        if (head_ok && !exception) {
          if (body_id <= 0) {
            if (auto_body) {
              void* args[] = {skin};
              body_ok = InvokeManagedGuarded(&api, auto_body, nullptr, args, &exception);
            }
          } else {
            int32_t value = body_id;
            void* args[] = {skin, &value, nullptr};
            body_ok = InvokeManagedGuarded(&api, update_body, nullptr, args, &exception);
          }
        }
        ok = head_ok && body_ok && exception == nullptr;
        if (!ok) reason = exception ? "managed exception" : "skin model update failed";
        if (ok) {
          // Helmet=2, Clothing=3
          effect_head_ok =
              PlayLocalSkinEffect(&api, hero, scene, 2, head_id, &effect_head_reason);
          effect_body_ok =
              PlayLocalSkinEffect(&api, hero, scene, 3, body_id, &effect_body_reason);
          if (!numeric_head_ok || !numeric_body_ok) {
            effect_head_reason = "numeric persist failed";
          }
        }
      } else {
        reason = "USkinMeshComponent unavailable on hero";
      }
    } else {
      reason = "hero unit unavailable";
    }
  } else {
    reason = "required fashion classes/methods not found";
  }
  BridgeDetachThread(api, thread);
  const char* exception_class = exception ? SafeClassName(&api, exception) : "";
  AppendResponse(
      "{\"head_id\":%d,\"body_id\":%d,\"head_ok\":%s,\"body_ok\":%s,"
      "\"effect_head_ok\":%s,\"effect_body_ok\":%s,"
      "\"effect_head_reason\":\"%s\",\"effect_body_reason\":\"%s\","
      "\"ok\":%s,\"exception\":\"%s\",\"reason\":\"%s\"}",
      head_id, body_id, head_ok ? "true" : "false", body_ok ? "true" : "false",
      effect_head_ok ? "true" : "false", effect_body_ok ? "true" : "false",
      effect_head_reason, effect_body_reason,
      ok ? "true" : "false", exception_class, reason);
  SetNote(ok ? "local fashion applied" : "local fashion failed");
  return ok;
}

// UseingMount is the game's synced riding config. MountUnit can instead be a
// local preview, so never use it alone to decide whether to toggle or sprint.
static int32_t ReadRealMountConfig(Il2CppApi* api, void* hero, void* scene) {
  void* domain = api->domain_get();
  static void* resolved_domain = nullptr;
  static int32_t key = -1;
  if (resolved_domain != domain || key < 0) {
    resolved_domain = domain;
    key = -1;
    using FieldStaticValue = void (*)(void*, void*);
    auto field_value = Resolve<FieldStaticValue>(GetModuleHandleW(L"GameAssembly.dll"),
                                                 "il2cpp_field_static_get_value");
    void* type = RollClass(api, domain, "NumericType", "Sining");
    void* iter = nullptr;
    while (field_value && type) {
      void* field = api->class_get_fields(type, &iter);
      if (!field) break;
      if (strcmp(api->field_get_name(field), "UseingMount") == 0) {
        field_value(field, &key);
        break;
      }
    }
  }
  // Python uses this verified key for its high frequency state reads.
  return key == 12750 ? GetLocalFashionNumeric(api, hero, scene, key, -1) : -1;
}

struct LocalMountVisual {
  void* scene;
  void* object;
  int64_t runtime;
};
static LocalMountVisual g_local_mount_visual{};
static ULONGLONG g_local_mount_preview_after = 0;

static bool OwnsLocalMountVisual(void* scene, void* mount) {
  return mount && g_local_mount_visual.scene == scene && g_local_mount_visual.object == mount &&
      g_local_mount_visual.runtime > 0 && g_local_mount_visual.runtime == RollInt(mount, 24, true) && RollAlive(mount);
}

static bool RemoveMountVisual(Il2CppApi* api, void* component, void* down, void** exception) {
  void* args[] = {component};
  return down && InvokeManagedGuarded(api, down, nullptr, args, exception) &&
      !*exception && !RollPtr(component, 88);
}

static bool ClearPreviewBeforeMountToggle(Il2CppApi* api, void* scene) {
  g_local_mount_preview_after = GetTickCount64() + 3500;
  if (g_local_mount_visual.scene != scene) return true;
  void* domain = api->domain_get();
  void* hero = RollPtr(scene, 104);
  if (ReadObjectClass(hero) != RollClass(api, domain, "Unit", "Sining") || !RollAlive(hero) ||
      RollPtr(hero, 56) != scene) return false;
  void* comp = FindUnitComponentForLocal(api, hero, scene, RollClass(api, domain, "UMountControlComponent", "Sining"));
  if (!comp) return false;
  if (!OwnsLocalMountVisual(scene, RollPtr(comp, 88))) return true;
  int32_t real = ReadRealMountConfig(api, hero, scene);
  if (real != 0) return real > 0;  // A real ride should be dismounted by the normal game toggle.
  void* down = FindMethod(api, RollClass(api, domain, "UMountControlComponentSystem", "Sining"), "MountDownExecute", 1);
  void* exception = nullptr;
  if (!RemoveMountVisual(api, comp, down, &exception)) return false;
  g_local_mount_visual = {};
  return true;
}

static bool InvokeLocalAppearanceStatus() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t scene_bits = static_cast<uint64_t>(g_shared->argument0);
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL) {
    SetNote("local appearance status rejected: invalid scene");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("local appearance status unavailable: il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("local appearance status unavailable: thread attach failed");
    return false;
  }
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  void* scene_class = RollClass(&api, domain, "Scene", "Sining");
  void* unit_class = RollClass(&api, domain, "Unit", "Sining");
  void* mount_class =
      RollClass(&api, domain, "UMountControlComponent", "Sining");
  bool ok = false;
  int32_t head = 0, body = 0, weapon = 0, mount_numeric = 0, mount_cfg = 0;
  bool has_mount = false;
  if (scene_class && unit_class && ReadObjectClass(scene) == scene_class &&
      RollAlive(scene)) {
    void* hero = RollPtr(scene, 104);
    if (hero && ReadObjectClass(hero) == unit_class && RollAlive(hero) &&
        RollPtr(hero, 56) == scene) {
      head = GetLocalFashionNumeric(&api, hero, scene, 30130);
      body = GetLocalFashionNumeric(&api, hero, scene, 30131);
      weapon = GetLocalFashionNumeric(&api, hero, scene, 30132);
      mount_numeric = ReadRealMountConfig(&api, hero, scene);
      if (mount_class) {
        void* component =
            FindUnitComponentForLocal(&api, hero, scene, mount_class);
        if (component) {
          void* mount_unit = RollPtr(component, 88);
          has_mount = mount_unit != nullptr && RollAlive(mount_unit);
          if (has_mount) {
            mount_cfg = static_cast<int32_t>(
                static_cast<uint32_t>(RollInt(mount_unit, 188, false)));
          }
        }
      }
      ok = true;
    }
  }
  BridgeDetachThread(api, thread);
  AppendResponse(
      "{\"head\":%d,\"body\":%d,\"weapon\":%d,\"mount_numeric\":%d,"
      "\"mount_cfg\":%d,\"has_mount\":%s,\"ok\":%s}",
      head, body, weapon, mount_numeric, mount_cfg,
      has_mount ? "true" : "false", ok ? "true" : "false");
  SetNote(ok ? "local appearance status" : "local appearance status failed");
  return ok;
}

static bool InvokeLocalWeapon() {
  ClearResponse();
  if (!g_shared) return false;
  const uint64_t scene_bits = static_cast<uint64_t>(g_shared->argument0);
  int32_t weapon_id = static_cast<int32_t>(g_shared->argument1);
  if (weapon_id < 0) weapon_id = 0;
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL) {
    SetNote("local weapon rejected: invalid scene");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("local weapon unavailable: il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) {
    SetNote("local weapon unavailable: thread attach failed");
    return false;
  }
  void* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  void* scene_class = RollClass(&api, domain, "Scene", "Sining");
  void* unit_class = RollClass(&api, domain, "Unit", "Sining");
  void* weapon_class = RollClass(&api, domain, "UWeaponComponent", "Sining");
  void* weapon_system =
      RollClass(&api, domain, "UWeaponComponentSystem", "Sining");
  void* take =
      weapon_system ? FindMethod(&api, weapon_system, "Take", 3) : nullptr;
  void* auto_update =
      weapon_system ? FindMethod(&api, weapon_system, "AutoUpdateWeapon", 1) : nullptr;
  bool ok = false;
  bool effect_ok = false;
  void* exception = nullptr;
  const char* reason = "";
  const char* effect_reason = "";
  if (scene_class && unit_class && weapon_class && weapon_system && take &&
      auto_update && ReadObjectClass(scene) == scene_class && RollAlive(scene)) {
    void* hero = RollPtr(scene, 104);
    if (hero && ReadObjectClass(hero) == unit_class && RollAlive(hero) &&
        RollPtr(hero, 56) == scene) {
      void* component = FindUnitComponentForLocal(&api, hero, scene, weapon_class);
      if (component) {
        weapon_id = ResolveLocalFashionNumeric(&api, hero, scene, 2, weapon_id);
        bool numeric_ok =
            SetLocalFashionNumeric(&api, hero, scene, 30132, weapon_id);
        if (weapon_id <= 0) {
          void* args[] = {component};
          bool dispatched =
              InvokeManagedGuarded(&api, auto_update, nullptr, args, &exception);
          ok = dispatched && exception == nullptr;
          if (!ok) reason = exception ? "managed exception" : "weapon restore failed";
        } else {
          int64_t value = static_cast<int64_t>(weapon_id);
          void* args[] = {component, &value, nullptr};
          bool dispatched =
              InvokeManagedGuarded(&api, take, nullptr, args, &exception);
          ok = dispatched && exception == nullptr;
          if (!ok) reason = exception ? "managed exception" : "weapon take failed";
        }
        if (ok) {
          // Weapon=1
          effect_ok =
              PlayLocalSkinEffect(&api, hero, scene, 1, weapon_id, &effect_reason);
          if (!numeric_ok) effect_reason = "numeric persist failed";
        }
      } else {
        reason = "UWeaponComponent unavailable on hero";
      }
    } else {
      reason = "hero unit unavailable";
    }
  } else {
    reason = "required weapon classes/methods not found";
  }
  BridgeDetachThread(api, thread);
  const char* exception_class = exception ? SafeClassName(&api, exception) : "";
  AppendResponse(
      "{\"weapon_id\":%d,\"effect_ok\":%s,\"effect_reason\":\"%s\","
      "\"ok\":%s,\"exception\":\"%s\",\"reason\":\"%s\"}",
      weapon_id, effect_ok ? "true" : "false", effect_reason,
      ok ? "true" : "false", exception_class, reason);
  SetNote(ok ? "local weapon applied" : "local weapon failed");
  return ok;
}

static bool InvokeLocalMount() {
  ClearResponse();
  if (!g_shared || !g_main_thread_id || GetCurrentThreadId() != g_main_thread_id) {
    SetNote("local mount: game main thread unavailable"); return false;
  }
  const uint64_t scene_bits = static_cast<uint64_t>(g_shared->argument0);
  const int32_t requested = static_cast<int32_t>(g_shared->argument1);
  const bool mounted_only = g_shared->argument2 == 1;
  if (scene_bits < 0x10000 || scene_bits >= 0x0000800000000000ULL || requested < 0 ||
      (g_shared->argument2 != 0 && !mounted_only)) {
    SetNote("local mount rejected: invalid scene or mode"); return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) { SetNote("local mount: IL2CPP unavailable"); return false; }
  void* domain = api.domain_get();
  void* thread = domain ? BridgeAttachThread(api, domain) : nullptr;
  if (!thread) { SetNote("local mount: thread attach failed"); return false; }
  auto* scene = reinterpret_cast<void*>(static_cast<uintptr_t>(scene_bits));
  void* scene_class = RollClass(&api, domain, "Scene", "Sining");
  void* unit_class = RollClass(&api, domain, "Unit", "Sining");
  void* hero = scene_class && ReadObjectClass(scene) == scene_class && RollAlive(scene) ? RollPtr(scene, 104) : nullptr;
  void* comp = unit_class && ReadObjectClass(hero) == unit_class && RollAlive(hero) && RollPtr(hero, 56) == scene
      ? FindUnitComponentForLocal(&api, hero, scene, RollClass(&api, domain, "UMountControlComponent", "Sining")) : nullptr;
  bool ok = false, deferred = false, effect_ok = false, changed = false;
  void* mount = comp ? RollPtr(comp, 88) : nullptr;
  const bool had_mount = mount != nullptr;
  const char* reason = "riding state unreadable";
  void* exception = nullptr;
  const bool mount_valid = !mount || (ReadObjectClass(mount) == unit_class && RollAlive(mount) && RollPtr(mount, 56) == scene);
  const int32_t real = comp && mount_valid ? ReadRealMountConfig(&api, hero, scene) : -1;
  if (real >= 0) {
    const bool owned = OwnsLocalMountVisual(scene, mount);
    const bool preview_blocked = mounted_only || GetTickCount64() < g_local_mount_preview_after;
    const bool want_local = requested > 0 && (real > 0 || !preview_blocked);
    const int32_t desired = want_local ? requested : (real > 0 ? real : 0);
    const int32_t current = mount ? static_cast<int32_t>(RollInt(mount, 188)) : 0;
    reason = "";
    if (real > 0 && !mount) {
      ok = deferred = true;  // Gameplay mount is still being created; caller retries briefly.
    } else if (!want_local) {
      if (desired <= 0) {
        if (mount && owned) {
          void* system = RollClass(&api, domain, "UMountControlComponentSystem", "Sining");
          void* down = FindMethod(&api, system, "MountDownExecute", 1);
          if (down && RemoveMountVisual(&api, comp, down, &exception)) {
            g_local_mount_visual = {};
            ok = changed = true;
          } else {
            reason = "cannot remove local mount preview";
          }
        } else {
          ok = true;
        }
        deferred = requested > 0;
      } else if (mount && !owned && current == desired) {
        g_local_mount_visual = {};
        ok = true;
      } else {
        // Restore the gameplay mount and drop the local preview.
        void* system = RollClass(&api, domain, "UMountControlComponentSystem", "Sining");
        void* up = FindMethod(&api, system, "MountUpExecute", 2);
        void* down = FindMethod(&api, system, "MountDownExecute", 1);
        if (!up || !down || (mount && !RemoveMountVisual(&api, comp, down, &exception))) {
          reason = "cannot replace mount model";
        } else {
          g_local_mount_visual = {};
          int32_t config = desired;
          void* args[] = {comp, &config};
          bool dispatched = InvokeManagedGuarded(&api, up, nullptr, args, &exception);
          void* candidate = RollPtr(comp, 88);
          const int64_t runtime = RollInt(candidate, 24, true);
          ok = dispatched && !exception &&
              ReadObjectClass(candidate) == unit_class && RollAlive(candidate) && runtime > 0;
          changed = ok;
          if (!ok) reason = "mount model refresh not confirmed";
        }
      }
    } else {
      // Always rebuild the local mount model. A preview created before the real
      // ride may not be attached to the riding state, so matching config id is
      // not enough: after mounting, the same config can still be invisible.
      const int sprint_before = ReadMountSprintState(comp);
      void* system = RollClass(&api, domain, "UMountControlComponentSystem", "Sining");
      void* up = FindMethod(&api, system, "MountUpExecute", 2);
      void* down = FindMethod(&api, system, "MountDownExecute", 1);
      if (!up || !down || (mount && !RemoveMountVisual(&api, comp, down, &exception))) {
        reason = "cannot replace mount model";
      } else {
        g_local_mount_visual = {};
        int32_t config = desired;
        void* args[] = {comp, &config};
        bool dispatched = InvokeManagedGuarded(&api, up, nullptr, args, &exception);
        void* candidate = RollPtr(comp, 88);
        const int64_t runtime = RollInt(candidate, 24, true);
        const bool created =
            ReadObjectClass(candidate) == unit_class && RollAlive(candidate) && runtime > 0;
        if (created) g_local_mount_visual = {scene, candidate, runtime};
        ok = dispatched && !exception && created && ReadRealMountConfig(&api, hero, scene) == real;
        changed = created;
        if (ok && sprint_before == 1) {
          // Propagate sprint state to the freshly created mount unit.
          void* change = FindMethod(&api, system, "ChangeChongCiState", 2);
          if (change) {
            bool enable = true;
            void* sprint_args[] = {comp, &enable};
            void* sprint_exception = nullptr;
            api.runtime_invoke(change, nullptr, sprint_args, &sprint_exception);
          }
        }
        if (ok) {
          void* renderer = FindMethod(&api, unit_class, "GetRendererTransform", 0);
          if (renderer) {
            void* renderer_exc = nullptr;
            ok = api.runtime_invoke(renderer, candidate, nullptr, &renderer_exc) && !renderer_exc;
          }
          changed = ok;
        }
        if (ok) {
          effect_ok = ApplyLocalMountEffect(&api, candidate, desired);
        } else {
          reason = "mount model refresh not confirmed";
          // Remove an incomplete preview or put the gameplay mount back.
          if (ReadRealMountConfig(&api, hero, scene) == real) {
            void* rollback = nullptr;
            if (!candidate || RemoveMountVisual(&api, comp, down, &rollback)) {
              g_local_mount_visual = {};
              if (real > 0) {
                int32_t original = current > 0 && !owned ? current : real;
                void* restore_args[] = {comp, &original};
                InvokeManagedGuarded(&api, up, nullptr, restore_args, &rollback);
              }
            }
          }
        }
      }
    }
  }
  const bool mounted_after = comp && RollPtr(comp, 88);
  const char* exception_class = exception ? SafeClassName(&api, exception) : "";
  AppendResponse(
      "{\"mount_id\":%d,\"had_mount\":%s,\"mounted\":%s,\"real_mount\":%d,\"effect_ok\":%s,"
      "\"changed\":%s,\"deferred\":%s,\"ok\":%s,\"exception\":\"%s\",\"reason\":\"%s\"}",
      requested, had_mount ? "true" : "false", mounted_after ? "true" : "false", real,
      effect_ok ? "true" : "false", changed ? "true" : "false", deferred ? "true" : "false",
      ok ? "true" : "false", exception_class, reason);
  BridgeDetachThread(api, thread);
  SetNote(deferred ? "local mount deferred" : ok ? "local mount applied" : "local mount failed");
  return ok;
}

static bool ParseScenePayload(const std::vector<uint8_t>& payload, std::string* scene,
                              std::string* resource) {
  if (!scene || !resource || payload.size() < 4) return false;
  const char* begin = reinterpret_cast<const char*>(payload.data());
  const char* end = begin + payload.size();
  const char* first_end = static_cast<const char*>(memchr(begin, '\0', payload.size()));
  if (!first_end || first_end >= end - 1) return false;
  const char* second_begin = first_end + 1;
  const char* second_end =
      static_cast<const char*>(memchr(second_begin, '\0', end - second_begin));
  if (!second_end) return false;
  *scene = std::string(begin, first_end - begin);
  *resource = std::string(second_begin, second_end - second_begin);
  return !scene->empty();
}

static bool DoLoadSceneOnMainThread(const std::vector<uint8_t>& payload) {
  std::string scene;
  std::string resource;
  if (!ParseScenePayload(payload, &scene, &resource)) {
    SetNote("load scene rejected: invalid payload");
    return false;
  }
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("load scene unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  if (!domain) {
    SetNote("load scene unavailable: il2cpp domain missing");
    return false;
  }

  std::string diag;
  void* load_manager_class = FindClassByName(&api, nullptr, "", "LoadSceneManager");
  void* framework_scene_class =
      FindClassByName(&api, nullptr, "MotionFramework.Scene", "SceneManager");
  void* manager = g_scene_manager_override;
  void* manager_class = nullptr;
  if (manager) {
    manager_class = ReadObjectClass(manager);
  } else {
    manager = DiscoverManager(&api, domain, load_manager_class, &diag);
    if (manager) {
      manager_class = ReadObjectClass(manager);
    } else {
      manager = DiscoverManager(&api, domain, framework_scene_class, &diag);
      if (manager) manager_class = ReadObjectClass(manager);
    }
  }
  if (!manager || !manager_class) {
    AppendResponse(
        "{\"dispatched\":false,\"reason\":\"LoadSceneManager not found\","
        "\"load_scene_manager_class\":\"0x%llX\",\"framework_scene_class\":\"0x%llX\","
        "\"diag\":\"%s\"}",
        static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(load_manager_class)),
        static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(framework_scene_class)),
        diag.c_str());
    SetNote("load scene: manager not found");
    return false;
  }

  void* method = FindMethod(&api, manager_class, "LoadScene", 3);
  if (!method) method = FindMethod(&api, manager_class, "ChangeMainScene", 3);
  if (!method) {
    AppendResponse(
        "{\"dispatched\":false,\"reason\":\"LoadScene/ChangeMainScene not found\","
        "\"manager\":\"0x%llX\",\"manager_class\":\"%s\",\"diag\":\"%s\"}",
        static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(manager)),
        SafeClassName(&api, manager), diag.c_str());
    SetNote("load scene: method not found");
    return false;
  }

  // 参数按类型自动适配：字符串依次填 scene/resource，int 填 map_id，
  // bool/float 填零，委托和未知引用类型传 null。
  int32_t map_id = g_scene_map_id;
  uint8_t bool_false = 0;
  float float_zero = 0.0f;
  int64_t int64_map_id = static_cast<int64_t>(map_id);
  void* arguments[3] = {nullptr, nullptr, nullptr};
  std::string params_desc;
  bool used_scene = false;
  const uint32_t param_count = api.method_get_param_count(method);
  for (uint32_t index = 0; index < param_count && index < 3; ++index) {
    const void* type = api.method_get_param(method, index);
    const char* type_name = type ? api.type_get_name(type) : "";
    if (!params_desc.empty()) params_desc += ",";
    params_desc += type_name ? type_name : "?";
    if (type_name && strcmp(type_name, "System.String") == 0) {
      arguments[index] = api.string_new(!used_scene ? scene.c_str() : resource.c_str());
      used_scene = true;
    } else if (type_name && strcmp(type_name, "System.Int32") == 0) {
      arguments[index] = &map_id;
    } else if (type_name && strcmp(type_name, "System.Int64") == 0) {
      arguments[index] = &int64_map_id;
    } else if (type_name && strcmp(type_name, "System.Boolean") == 0) {
      arguments[index] = &bool_false;
    } else if (type_name && strcmp(type_name, "System.Single") == 0) {
      arguments[index] = &float_zero;
    }
  }

  void* exception = nullptr;
  if (!InvokeManagedGuarded(&api, method, manager, arguments, &exception)) {
    AppendResponse(
        "{\"dispatched\":false,\"reason\":\"native exception\","
        "\"manager\":\"0x%llX\",\"manager_class\":\"%s\",\"params\":\"%s\"}",
        static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(manager)),
        SafeClassName(&api, manager), params_desc.c_str());
    SetNote("load scene raised native exception");
    return false;
  }
  const char* exception_class = exception ? SafeClassName(&api, exception) : "";
  AppendResponse(
      "{\"dispatched\":%s,\"manager\":\"0x%llX\",\"manager_class\":\"%s\","
      "\"params\":\"%s\",\"scene\":\"%s\",\"resource\":\"%s\",\"map_id\":%d,"
      "\"exception\":\"%s\",\"diag\":\"%s\"}",
      exception ? "false" : "true",
      static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(manager)),
      SafeClassName(&api, manager), params_desc.c_str(), scene.c_str(),
      resource.c_str(), static_cast<int>(map_id), exception_class, diag.c_str());
  SetNote(exception ? "load scene raised managed exception" : "load scene dispatched");
  return true;
}

// ── 游戏内标记（可走区色块 / Boss 仇恨圈）────────────────────────────────

// Unity 引擎 API 只能在主线程调用；注入的命令线程不是主线程，所以标记
// 创建必须借游戏窗口的消息泵切回主线程执行（子类化窗口 + PostMessage）。
static const UINT WM_MARKER_EXECUTE = WM_APP + 0x4D4B;  // 'MK'
static std::atomic<HWND> g_marker_hwnd{nullptr};
static std::atomic<WNDPROC> g_original_wndproc{nullptr};
static SRWLOCK g_window_hook_lock = SRWLOCK_INIT;
static HANDLE g_marker_done_event = nullptr;
static std::vector<uint8_t> g_marker_pending_payload;
static uint32_t g_marker_pending_kind = 0;
static bool g_marker_result = false;
static HWND FindGameWindow() {
  struct EnumData { DWORD pid; HWND found; };
  EnumData data{GetCurrentProcessId(), nullptr};
  EnumWindows([](HWND hwnd, LPARAM lparam) -> BOOL {
    EnumData* d = reinterpret_cast<EnumData*>(lparam);
    DWORD pid = 0;
    GetWindowThreadProcessId(hwnd, &pid);
    if (pid == d->pid && IsWindowVisible(hwnd) && GetWindowTextLengthW(hwnd) > 0) {
      d->found = hwnd;
      return FALSE;
    }
    return TRUE;
  }, reinterpret_cast<LPARAM>(&data));
  return data.found;
}

static LRESULT CALLBACK MarkerWindowProc(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam);

static HWND FindAndHookGameWindow() {
  HWND window = g_marker_hwnd.load();
  if (!window || !IsWindow(window)) {
    window = FindGameWindow();
    if (!window) return nullptr;
  }
  const DWORD owner_thread = GetWindowThreadProcessId(window, nullptr);
  const LONG_PTR current = GetWindowLongPtrW(window, GWLP_WNDPROC);
  if (!owner_thread || !current) return nullptr;
  g_main_thread_id = owner_thread;
  if (reinterpret_cast<WNDPROC>(current) != MarkerWindowProc) {
    g_original_wndproc = reinterpret_cast<WNDPROC>(current);
    if (!SetWindowLongPtrW(window, GWLP_WNDPROC, reinterpret_cast<LONG_PTR>(MarkerWindowProc))) {
      return nullptr;
    }
    if (g_shared) g_shared->marker_wndproc_ok = 2;
  } else if (g_shared) {
    g_shared->marker_wndproc_ok = 1;
  }
  g_marker_hwnd = window;
  return window;
}

static HWND EnsureMarkerWindow() {
  // Do not hold the window hook lock while waiting for Unity.
  AcquireSRWLockExclusive(&g_window_hook_lock);
  HWND window = FindAndHookGameWindow();
  ReleaseSRWLockExclusive(&g_window_hook_lock);
  return window;
}

// 按 kind 清理标记，避免替换一种标记时误删另一种。
static void DestroyMarkers(Il2CppApi* api, void* domain, void* destroy_method,
                           uint32_t kind = 2) {
  if (!api || !domain || !destroy_method) return;
  const size_t begin = (kind == 2) ? 0u : kind;
  const size_t end = (kind == 2) ? 2u : kind + 1u;
  __try {
    for (size_t k = begin; k < end && k < 2; ++k) {
      for (void* object : g_marker_objects[k]) {
        if (!object) continue;
        void* exception = nullptr;
        void* arguments[] = {object};
        api->runtime_invoke(destroy_method, nullptr, arguments, &exception);
      }
      g_marker_objects[k].clear();
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) {
  }
  if (kind == 2) {
    for (size_t k = 0; k < 2; ++k) g_marker_objects[k].clear();
  }
}

// 在主线程上执行标记创建（不做 thread_attach/detach，主线程已挂接）。
static bool DoMarkersSetOnMainThread(const std::vector<uint8_t>& local_payload,
                                     uint32_t kind) {
  const uint8_t* payload = local_payload.data();
  const size_t item_size = (kind == 0) ? 12u : 16u;
  const size_t count = local_payload.size() / item_size;

  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("markers unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  if (!domain) {
    SetNote("markers unavailable: il2cpp domain missing");
    return false;
  }

  void* go_class = FindRuntimeClass(&api, domain, "GameObject", "UnityEngine");
  void* transform_class = FindRuntimeClass(&api, domain, "Transform", "UnityEngine");
  void* renderer_class = FindRuntimeClass(&api, domain, "MeshRenderer", "UnityEngine");
  void* material_class = FindRuntimeClass(&api, domain, "Material", "UnityEngine");
  void* object_class = FindRuntimeClass(&api, domain, "Object", "UnityEngine");
  void* collider_class = FindRuntimeClass(&api, domain, "Collider", "UnityEngine");
  void* shader_class = FindRuntimeClass(&api, domain, "Shader", "UnityEngine");
  if (!go_class || !transform_class || !renderer_class || !material_class ||
      !object_class) {
    SetNote("markers unavailable: UnityEngine classes not found");
    return false;
  }

  void* create_method = FindMethod(&api, go_class, "CreatePrimitive", 1);
  void* get_transform = FindMethod(&api, go_class, "get_transform", 0);
  void* set_position = FindMethod(&api, transform_class, "set_position", 1);
  void* set_scale = FindMethod(&api, transform_class, "set_localScale", 1);
  void* get_component = FindMethod(&api, go_class, "GetComponent", 1);
  void* get_material = FindMethod(&api, renderer_class, "get_material", 0);
  void* set_color = FindMethod(&api, material_class, "set_color", 1);
  void* destroy = FindMethod(&api, object_class, "Destroy", 1);
  void* set_enabled = collider_class ? FindMethod(&api, collider_class, "set_enabled", 1) : nullptr;
  void* find_shader = shader_class ? FindMethod(&api, shader_class, "Find", 1) : nullptr;
  void* set_shader = FindMethod(&api, material_class, "set_shader", 1);
  if (!create_method || !get_transform || !set_position || !set_scale || !destroy) {
    SetNote("markers unavailable: UnityEngine methods not found");
    return false;
  }

  // 半透明材质：Shader.Find("Legacy Shaders/Transparent/Diffuse") + set_shader + alpha 色。
  void* transparent_shader = nullptr;
  const bool can_transparent = api.string_new && find_shader && set_shader;
  if (can_transparent) {
    void* shader_name = api.string_new("Legacy Shaders/Transparent/Diffuse");
    if (shader_name) {
      void* exception = nullptr;
      void* shader_args[] = {shader_name};
      transparent_shader = api.runtime_invoke(find_shader, nullptr, shader_args, &exception);
    }
  }

  // 先清理同类型上一次的标记，避免叠加（不同类型保留，如走可区+Boss 并存）。
  DestroyMarkers(&api, domain, destroy, kind);

  // GetComponent(Type) 需要 Type 对象；失败时跳过改色（仍创建默认白色对象）。
  void* renderer_type = nullptr;
  if (get_component && api.class_get_type && api.type_get_object) {
    renderer_type = api.type_get_object(api.class_get_type(renderer_class));
  }
  void* collider_type = nullptr;
  if (get_component && api.class_get_type && api.type_get_object && collider_class) {
    collider_type = api.type_get_object(api.class_get_type(collider_class));
  }
  const bool can_color = get_component && renderer_type && get_material && set_color;
  const bool can_no_collide = get_component && collider_type && set_enabled;
  if (!can_color || !can_no_collide) {
    char diagnostic[192] = {};
    sprintf_s(diagnostic, sizeof(diagnostic),
              "markers created without color (reflection missing: get_component=%d "
              "renderer_type=%d get_material=%d set_color=%d)",
              get_component ? 1 : 0, renderer_type ? 1 : 0,
              get_material ? 1 : 0, set_color ? 1 : 0);
    SetNote(diagnostic);
  }

  struct UnityColor { float r; float g; float b; float a; };
  // 可走区用半透明蓝色面（alpha 0.45 透出地表），Boss 用红色。
  const UnityColor walk_color = {0.20f, 0.65f, 1.00f, 0.45f};
  const UnityColor boss_color = {1.00f, 0.12f, 0.08f, 1.00f};

  size_t created = 0;
  size_t colored = 0;
  size_t failed = 0;
  const uint8_t* cursor = payload;
  for (size_t i = 0; i < count; ++i) {
    g_marker_step = 1;
    float x = 0.0f;
    float z = 0.0f;
    float height = 0.0f;
    float radius = 12.0f;
    if (kind == 0) {
      memcpy(&x, cursor, 4);
      memcpy(&z, cursor + 4, 4);
      memcpy(&height, cursor + 8, 4);
      cursor += 12;
    } else {
      memcpy(&x, cursor, 4);
      memcpy(&z, cursor + 4, 4);
      memcpy(&radius, cursor + 8, 4);
      memcpy(&height, cursor + 12, 4);
      cursor += 16;
    }
    if (!isfinite(x) || !isfinite(z) || fabsf(x) > 100000.0f ||
        fabsf(z) > 100000.0f || !isfinite(radius) || radius <= 0.0f ||
        radius > 200.0f || !isfinite(height) || fabsf(height) > 10000.0f) {
      ++failed;
      continue;
    }

    // 走可区：Cylinder 圆盘，半径 ≥ 间距/2 使相邻重叠、视觉连成一片（引擎仅 Cylinder 可见，Cube/Plane 不可见）；Boss：Cylinder 红圈。
    int32_t primitive = 2;
    void* exception = nullptr;
    void* arguments[] = {&primitive};
    g_marker_step = 2;
    void* go = api.runtime_invoke(create_method, nullptr, arguments, &exception);
    if (!go || exception) {
      ++failed;
      continue;
    }

    // 禁用碰撞体，避免标记挡路/爬坡。
    if (can_no_collide) {
      exception = nullptr;
      void* collider_args[] = {collider_type};
      void* collider = api.runtime_invoke(get_component, go, collider_args, &exception);
      if (collider && !exception) {
        exception = nullptr;
        int32_t false_value = 0;
        void* enabled_args[] = {&false_value};
        api.runtime_invoke(set_enabled, collider, enabled_args, &exception);
      }
    }

    void* transform = nullptr;
    exception = nullptr;
    g_marker_step = 3;
    if (get_transform) {
      transform = api.runtime_invoke(get_transform, go, nullptr, &exception);
    }
    if (!transform || exception) {
      ++failed;
      continue;
    }

    // 可走区贴地蓝色面（略抬高贴地表层），Boss 红圈贴地。
    UnityVector3 position{x, height + ((kind == 0) ? 0.08f : 0.03f), z};
    exception = nullptr;
    void* pos_args[] = {&position};
    g_marker_step = 4;
    api.runtime_invoke(set_position, transform, pos_args, &exception);

    // 走可区：Cylinder 大圆盘密集重叠（半径 1.2、间距 1.0 时内部连成整片，无圆点感；引擎仅 Cylinder 可见，Cube/Plane 均不渲染）；Boss：Cylinder 红圈贴地。
    const float half = (kind == 0) ? 1.2f : radius;
    const float marker_height = (kind == 0) ? 0.08f : 0.12f;
    UnityVector3 scale{half, marker_height, half};
    exception = nullptr;
    void* scale_args[] = {&scale};
    g_marker_step = 5;
    api.runtime_invoke(set_scale, transform, scale_args, &exception);

    if (can_color) {
      exception = nullptr;
      void* component_args[] = {renderer_type};
      g_marker_step = 6;
      void* renderer = api.runtime_invoke(get_component, go, component_args, &exception);
      if (renderer && !exception) {
        exception = nullptr;
        g_marker_step = 7;
        void* material = api.runtime_invoke(get_material, renderer, nullptr, &exception);
        if (material && !exception) {
          // 半透明走可区面：先换透明 shader，再用带 alpha 的颜色。
          if (kind == 0 && transparent_shader) {
            exception = nullptr;
            void* shader_args[] = {transparent_shader};
            api.runtime_invoke(set_shader, material, shader_args, &exception);
          }
          UnityColor color = (kind == 0) ? walk_color : boss_color;
          exception = nullptr;
          void* color_args[] = {&color};
          g_marker_step = 8;
          api.runtime_invoke(set_color, material, color_args, &exception);
          ++colored;
        }
      }
    }

    g_marker_objects[kind].push_back(go);
    ++created;
  }
  g_marker_step = 0;

  AppendResponse(
      "{\"kind\":%u,\"created\":%llu,\"colored\":%llu,\"failed\":%llu,\"total\":%llu}",
      kind, static_cast<unsigned long long>(created),
      static_cast<unsigned long long>(colored),
      static_cast<unsigned long long>(failed),
      static_cast<unsigned long long>(count));
  SetNote("markers set dispatched");
  return true;
}

// 在主线程上执行标记清除。
static bool DoMarkersClearOnMainThread() {
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("markers clear unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  if (!domain) {
    SetNote("markers clear unavailable: il2cpp domain missing");
    return false;
  }
  void* object_class = FindRuntimeClass(&api, domain, "Object", "UnityEngine");
  void* destroy = object_class ? FindMethod(&api, object_class, "Destroy", 1) : nullptr;
  const size_t previous = g_marker_objects[0].size() + g_marker_objects[1].size();
  if (destroy) {
    DestroyMarkers(&api, domain, destroy, 2);
  } else {
    g_marker_objects[0].clear();
    g_marker_objects[1].clear();
  }
  AppendResponse("{\"cleared\":%llu}", static_cast<unsigned long long>(previous));
  SetNote("markers cleared");
  return true;
}

// ── 测试障碍物（保留碰撞体的 Unity 圆柱）──────────────────────────────
// 与标记共用主线程通道，但故意不关闭 Collider：生成后角色/怪物会被真实挡住，
// 用于验证寻路卡住、绕行、脱困逻辑。每项 payload = (x, y, z, radius, height)，
// y 取角色脚下的地面高度，圆柱中心自动抬高 height/2。
static std::vector<void*> g_obstacle_objects;
// 角色 Transform 地址（可选）：用来复制角色所在 Layer 和可见材质，避免新对象
// 因相机 culling mask 或打包后默认材质缺失而完全不可见。
static void* g_obstacle_hero_transform = nullptr;

static bool DoObstaclesSetOnMainThread(const std::vector<uint8_t>& local_payload) {
  const size_t item_size = 20u;
  const size_t count = local_payload.size() / item_size;
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("obstacles unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  if (!domain) {
    SetNote("obstacles unavailable: il2cpp domain missing");
    return false;
  }
  void* go_class = FindRuntimeClass(&api, domain, "GameObject", "UnityEngine");
  void* transform_class = FindRuntimeClass(&api, domain, "Transform", "UnityEngine");
  void* renderer_class = FindRuntimeClass(&api, domain, "MeshRenderer", "UnityEngine");
  void* material_class = FindRuntimeClass(&api, domain, "Material", "UnityEngine");
  void* collider_class = FindRuntimeClass(&api, domain, "Collider", "UnityEngine");
  void* shader_class = FindRuntimeClass(&api, domain, "Shader", "UnityEngine");
  if (!go_class || !transform_class) {
    SetNote("obstacles unavailable: UnityEngine classes not found");
    return false;
  }
  void* create_method = FindMethod(&api, go_class, "CreatePrimitive", 1);
  void* get_transform = FindMethod(&api, go_class, "get_transform", 0);
  void* set_position = FindMethod(&api, transform_class, "set_position", 1);
  void* set_scale = FindMethod(&api, transform_class, "set_localScale", 1);
  void* get_component = FindMethod(&api, go_class, "GetComponent", 1);
  void* get_component_in_children = FindMethod(&api, go_class, "GetComponentInChildren", 1);
  void* get_material = renderer_class ? FindMethod(&api, renderer_class, "get_material", 0) : nullptr;
  void* get_shader = material_class ? FindMethod(&api, material_class, "get_shader", 0) : nullptr;
  void* set_color = material_class ? FindMethod(&api, material_class, "set_color", 1) : nullptr;
  void* set_enabled = collider_class ? FindMethod(&api, collider_class, "set_enabled", 1) : nullptr;
  void* find_shader = shader_class ? FindMethod(&api, shader_class, "Find", 1) : nullptr;
  void* set_shader = material_class ? FindMethod(&api, material_class, "set_shader", 1) : nullptr;
  void* renderer_base_class = FindRuntimeClass(&api, domain, "Renderer", "UnityEngine");
  void* get_gameobject = FindMethod(&api, transform_class, "get_gameObject", 0);
  void* get_layer = FindMethod(&api, go_class, "get_layer", 0);
  void* set_layer = FindMethod(&api, go_class, "set_layer", 1);
  void* get_shared_material =
      renderer_base_class ? FindMethod(&api, renderer_base_class, "get_sharedMaterial", 0) : nullptr;
  void* set_shared_material =
      renderer_base_class ? FindMethod(&api, renderer_base_class, "set_sharedMaterial", 1) : nullptr;
  void* get_position_method = FindMethod(&api, transform_class, "get_position", 0);
  void* get_renderer_enabled =
      renderer_base_class ? FindMethod(&api, renderer_base_class, "get_enabled", 0) : nullptr;
  void* get_bounds =
      renderer_base_class ? FindMethod(&api, renderer_base_class, "get_bounds", 0) : nullptr;
  void* go_get_active = FindMethod(&api, go_class, "get_activeSelf", 0);
  // 默认材质在部分打包版本里不可见；逐个尝试常见内置着色器，取第一个可用的。
  static const char* kObstacleShaderNames[] = {
      "Legacy Shaders/Transparent/Diffuse",
      "Legacy Shaders/Diffuse",
      "Standard",
      "Sprites/Default",
      "UI/Default",
      "Unlit/Color",
      "Mobile/Diffuse",
      "Hidden/Internal-Colored",
  };
  void* obstacle_shader = nullptr;
  int32_t obstacle_shader_index = -1;
  if (api.string_new && find_shader) {
    for (size_t index = 0; index < sizeof(kObstacleShaderNames) / sizeof(char*); ++index) {
      void* shader_name = api.string_new(kObstacleShaderNames[index]);
      if (!shader_name) continue;
      void* exception = nullptr;
      void* shader_args[] = {shader_name};
      void* shader =
          api.runtime_invoke(find_shader, nullptr, shader_args, &exception);
      if (shader && !exception) {
        obstacle_shader = shader;
        obstacle_shader_index = static_cast<int32_t>(index);
        break;
      }
    }
  }
  if (!create_method || !get_transform || !set_position || !set_scale) {
    SetNote("obstacles unavailable: UnityEngine methods not found");
    return false;
  }

  void* renderer_type = nullptr;
  void* collider_type = nullptr;
  void* renderer_base_type = nullptr;
  if (get_component && api.class_get_type && api.type_get_object) {
    if (renderer_class) renderer_type = api.type_get_object(api.class_get_type(renderer_class));
    if (collider_class) collider_type = api.type_get_object(api.class_get_type(collider_class));
    if (renderer_base_class) {
      renderer_base_type = api.type_get_object(api.class_get_type(renderer_base_class));
    }
  }

  // 复制角色所在的 Layer 与共享材质：Layer 保证主相机能看到；材质保证打包后
  // 即使默认材质/内置着色器被裁剪，新圆柱仍然能正常渲染。
  int32_t hero_layer = -1;
  void* hero_material = nullptr;
  if (g_obstacle_hero_transform) {
    __try {
      void* exception = nullptr;
      void* hero_go = get_gameobject
          ? api.runtime_invoke(get_gameobject, g_obstacle_hero_transform, nullptr, &exception)
          : nullptr;
      if (hero_go && !exception) {
        if (get_layer) {
          exception = nullptr;
          void* boxed_layer = api.runtime_invoke(get_layer, hero_go, nullptr, &exception);
          if (boxed_layer && !exception) {
            hero_layer = *reinterpret_cast<int32_t*>(
                reinterpret_cast<uint8_t*>(boxed_layer) + 16);
          }
        }
        if (renderer_base_type && get_shared_material) {
          void* renderer_args[] = {renderer_base_type};
          void* hero_renderer = nullptr;
          if (get_component) {
            exception = nullptr;
            hero_renderer =
                api.runtime_invoke(get_component, hero_go, renderer_args, &exception);
            if (exception) hero_renderer = nullptr;
          }
          // 角色模型通常挂在子节点（SkinnedMeshRenderer），根节点上取不到。
          if (!hero_renderer && get_component_in_children) {
            exception = nullptr;
            hero_renderer = api.runtime_invoke(
                get_component_in_children, hero_go, renderer_args, &exception);
            if (exception) hero_renderer = nullptr;
          }
          if (hero_renderer) {
            exception = nullptr;
            hero_material =
                api.runtime_invoke(get_shared_material, hero_renderer, nullptr, &exception);
            if (exception) hero_material = nullptr;
          }
        }
      }
    } __except (EXCEPTION_EXECUTE_HANDLER) {
      hero_layer = -1;
      hero_material = nullptr;
    }
  }

  struct UnityColor { float r; float g; float b; float a; };
  const UnityColor obstacle_color = {1.00f, 0.45f, 0.05f, 1.00f};

  size_t created = 0;
  size_t failed = 0;
  size_t collider_kept = 0;
  size_t material_ready = 0;
  size_t layer_copied = 0;
  size_t material_from_hero = 0;
  size_t renderer_enabled_count = 0;
  size_t active_count = 0;
  size_t shader_present_count = 0;
  float last_x = 0.0f, last_y = 0.0f, last_z = 0.0f, last_radius = 0.0f, last_height = 0.0f;
  UnityVector3 last_actual{};
  bool last_actual_valid = false;
  UnityVector3 last_bounds_center{};
  UnityVector3 last_bounds_extents{};
  bool last_bounds_valid = false;
  const uint8_t* cursor = local_payload.data();
  for (size_t i = 0; i < count; ++i) {
    float x = 0.0f, y = 0.0f, z = 0.0f, radius = 0.0f, height = 0.0f;
    memcpy(&x, cursor, 4);
    memcpy(&y, cursor + 4, 4);
    memcpy(&z, cursor + 8, 4);
    memcpy(&radius, cursor + 12, 4);
    memcpy(&height, cursor + 16, 4);
    cursor += item_size;
    if (!isfinite(x) || !isfinite(y) || !isfinite(z) ||
        fabsf(x) > 100000.0f || fabsf(y) > 10000.0f || fabsf(z) > 100000.0f ||
        !isfinite(radius) || radius <= 0.05f || radius > 200.0f ||
        !isfinite(height) || height <= 0.1f || height > 200.0f) {
      ++failed;
      continue;
    }

    // Cylinder 原始网格：直径 1、高 2；scale=(2r, h/2, 2r) 得到半径 r、高 h。
    int32_t primitive = 2;
    void* exception = nullptr;
    void* arguments[] = {&primitive};
    void* go = api.runtime_invoke(create_method, nullptr, arguments, &exception);
    if (!go || exception) {
      ++failed;
      continue;
    }

    // 复制角色 Layer，避免主相机 culling mask 把新对象过滤掉。
    if (set_layer && hero_layer >= 0) {
      exception = nullptr;
      int32_t layer = hero_layer;
      void* layer_args[] = {&layer};
      api.runtime_invoke(set_layer, go, layer_args, &exception);
      if (!exception) ++layer_copied;
    }

    // 先拿到 Renderer，材质与颜色都复用它。
    void* renderer = nullptr;
    if (get_component && renderer_type) {
      exception = nullptr;
      void* renderer_args[] = {renderer_type};
      renderer = api.runtime_invoke(get_component, go, renderer_args, &exception);
      if (exception) renderer = nullptr;
    }
    // 优先套用角色当前共享材质，确保打包后仍然可见（颜色稍后再做成实例色）。
    if (renderer && hero_material && set_shared_material) {
      exception = nullptr;
      void* shared_args[] = {hero_material};
      api.runtime_invoke(set_shared_material, renderer, shared_args, &exception);
      if (!exception) ++material_from_hero;
    }

    // CreatePrimitive 自带 Collider（Cylinder 为 CapsuleCollider），保持启用。
    if (get_component && collider_type && set_enabled) {
      exception = nullptr;
      void* collider_args[] = {collider_type};
      void* collider = api.runtime_invoke(get_component, go, collider_args, &exception);
      if (collider && !exception) {
        exception = nullptr;
        int32_t enabled = 1;
        void* enabled_args[] = {&enabled};
        api.runtime_invoke(set_enabled, collider, enabled_args, &exception);
        if (!exception) ++collider_kept;
      }
    }

    void* transform = nullptr;
    exception = nullptr;
    transform = api.runtime_invoke(get_transform, go, nullptr, &exception);
    if (!transform || exception) {
      ++failed;
      continue;
    }
    UnityVector3 position{x, y + height * 0.5f, z};
    exception = nullptr;
    void* pos_args[] = {&position};
    api.runtime_invoke(set_position, transform, pos_args, &exception);
    UnityVector3 scale{radius * 2.0f, height * 0.5f, radius * 2.0f};
    exception = nullptr;
    void* scale_args[] = {&scale};
    api.runtime_invoke(set_scale, transform, scale_args, &exception);

    // 橙色便于识别；没有复制到角色材质时退回透明 Diffuse 着色器。
    if (renderer && get_material && set_color) {
      exception = nullptr;
      void* material = api.runtime_invoke(get_material, renderer, nullptr, &exception);
      if (material && !exception) {
        if (!hero_material && obstacle_shader && set_shader) {
          exception = nullptr;
          void* shader_args[] = {obstacle_shader};
          api.runtime_invoke(set_shader, material, shader_args, &exception);
        }
        exception = nullptr;
        void* color_args[] = {const_cast<UnityColor*>(&obstacle_color)};
        api.runtime_invoke(set_color, material, color_args, &exception);
        if (!exception) ++material_ready;
        if (get_shader) {
          exception = nullptr;
          void* shader = api.runtime_invoke(get_shader, material, nullptr, &exception);
          if (shader && !exception) ++shader_present_count;
        }
      }
    }

    // 回读实际 Transform 坐标：能直接区分“对象没放到位”和“渲染不可见”。
    if (get_position_method) {
      __try {
        exception = nullptr;
        void* boxed =
            api.runtime_invoke(get_position_method, transform, nullptr, &exception);
        if (boxed && !exception) {
          last_actual =
              *reinterpret_cast<UnityVector3*>(reinterpret_cast<uint8_t*>(boxed) + 16);
          last_actual_valid = true;
        }
      } __except (EXCEPTION_EXECUTE_HANDLER) {
        last_actual_valid = false;
      }
    }

    // 渲染诊断：Renderer.enabled / GameObject.activeSelf / Renderer.bounds。
    if (renderer && get_renderer_enabled) {
      __try {
        exception = nullptr;
        void* boxed = api.runtime_invoke(get_renderer_enabled, renderer, nullptr, &exception);
        if (boxed && !exception &&
            *reinterpret_cast<uint8_t*>(reinterpret_cast<uint8_t*>(boxed) + 16)) {
          ++renderer_enabled_count;
        }
      } __except (EXCEPTION_EXECUTE_HANDLER) {
      }
    }
    if (go && go_get_active) {
      __try {
        exception = nullptr;
        void* boxed = api.runtime_invoke(go_get_active, go, nullptr, &exception);
        if (boxed && !exception &&
            *reinterpret_cast<uint8_t*>(reinterpret_cast<uint8_t*>(boxed) + 16)) {
          ++active_count;
        }
      } __except (EXCEPTION_EXECUTE_HANDLER) {
      }
    }
    if (renderer && get_bounds) {
      __try {
        exception = nullptr;
        void* boxed = api.runtime_invoke(get_bounds, renderer, nullptr, &exception);
        if (boxed && !exception) {
          const float* values =
              reinterpret_cast<const float*>(reinterpret_cast<uint8_t*>(boxed) + 16);
          last_bounds_center = {values[0], values[1], values[2]};
          last_bounds_extents = {values[3], values[4], values[5]};
          last_bounds_valid = true;
        }
      } __except (EXCEPTION_EXECUTE_HANDLER) {
        last_bounds_valid = false;
      }
    }

    last_x = x;
    last_y = y;
    last_z = z;
    last_radius = radius;
    last_height = height;
    g_obstacle_objects.push_back(go);
    ++created;
  }

  AppendResponse(
      "{\"created\":%llu,\"failed\":%llu,\"collider_kept\":%llu,\"material_ready\":%llu,"
      "\"layer_copied\":%llu,\"material_from_hero\":%llu,\"hero_layer\":%d,"
      "\"renderer_enabled\":%llu,\"active_self\":%llu,\"shader_present\":%llu,"
      "\"shader_index\":%d,"
      "\"total\":%llu,\"active\":%llu,\"position\":[%.3f,%.3f,%.3f],"
      "\"actual_position\":[%.3f,%.3f,%.3f],\"actual_valid\":%s,"
      "\"bounds_center\":[%.3f,%.3f,%.3f],\"bounds_extents\":[%.3f,%.3f,%.3f],"
      "\"bounds_valid\":%s,\"radius\":%.3f,\"height\":%.3f}",
      static_cast<unsigned long long>(created), static_cast<unsigned long long>(failed),
      static_cast<unsigned long long>(collider_kept),
      static_cast<unsigned long long>(material_ready),
      static_cast<unsigned long long>(layer_copied),
      static_cast<unsigned long long>(material_from_hero),
      hero_layer,
      static_cast<unsigned long long>(renderer_enabled_count),
      static_cast<unsigned long long>(active_count),
      static_cast<unsigned long long>(shader_present_count),
      obstacle_shader_index,
      static_cast<unsigned long long>(count),
      static_cast<unsigned long long>(g_obstacle_objects.size()),
      last_x, last_y, last_z,
      last_actual.x, last_actual.y, last_actual.z,
      last_actual_valid ? "true" : "false",
      last_bounds_center.x, last_bounds_center.y, last_bounds_center.z,
      last_bounds_extents.x, last_bounds_extents.y, last_bounds_extents.z,
      last_bounds_valid ? "true" : "false",
      last_radius, last_height);
  SetNote("obstacles set dispatched");
  return true;
}

static bool DoObstaclesClearOnMainThread() {
  Il2CppApi api{};
  if (!LoadIl2Cpp(&api)) {
    SetNote("obstacles clear unavailable: required il2cpp exports missing");
    return false;
  }
  void* domain = api.domain_get();
  if (!domain) {
    SetNote("obstacles clear unavailable: il2cpp domain missing");
    return false;
  }
  void* object_class = FindRuntimeClass(&api, domain, "Object", "UnityEngine");
  void* destroy = object_class ? FindMethod(&api, object_class, "Destroy", 1) : nullptr;
  const size_t previous = g_obstacle_objects.size();
  __try {
    for (void* object : g_obstacle_objects) {
      if (!object || !destroy) continue;
      void* exception = nullptr;
      void* arguments[] = {object};
      api.runtime_invoke(destroy, nullptr, arguments, &exception);
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) {
  }
  g_obstacle_objects.clear();
  AppendResponse("{\"cleared\":%llu}", static_cast<unsigned long long>(previous));
  SetNote("obstacles cleared");
  return true;
}

// 命令线程：把 payload 拷到本地缓冲，投递到主线程消息泵并等待完成。
static bool QueueMarkerRun(uint32_t kind, const uint8_t* payload, size_t payload_len) {
  HWND window = EnsureMarkerWindow();
  if (!window) {
    SetNote("markers unavailable: game window not found for main-thread dispatch");
    return false;
  }
  if (!g_marker_done_event) {
    g_marker_done_event = CreateEventW(nullptr, FALSE, FALSE, nullptr);
  }
  if (!g_marker_done_event) {
    SetNote("markers unavailable: done event create failed");
    return false;
  }
  g_marker_pending_payload.assign(payload, payload + payload_len);
  g_marker_pending_kind = kind;
  g_marker_result = false;
  ResetEvent(g_marker_done_event);
  if (g_shared) ++g_shared->marker_post_seq;
  if (!PostMessageW(window, WM_MARKER_EXECUTE, 0, 0)) {
    SetNote("markers unavailable: PostMessage failed");
    return false;
  }
  const DWORD wait = WaitForSingleObject(g_marker_done_event, 30000);
  if (wait != WAIT_OBJECT_0) {
    SetNote("markers timeout: main thread did not execute");
    return false;
  }
  return g_marker_result;
}

static bool InvokeLoadScene() {
  if (!g_shared) return false;
  const uint32_t payload_len = static_cast<uint32_t>(g_shared->argument1);
  if (payload_len < 4u || payload_len > 4096u) {
    SetNote("load scene rejected: invalid payload length");
    return false;
  }
  const uint8_t* raw_payload = reinterpret_cast<const uint8_t*>(g_shared->response);
  std::vector<uint8_t> local_payload(raw_payload, raw_payload + payload_len);
  ClearResponse();
  g_scene_manager_override = reinterpret_cast<void*>(
      static_cast<uintptr_t>(g_shared->argument0));
  g_scene_map_id = static_cast<int32_t>(g_shared->argument2);
  const bool ok = QueueMarkerRun(3u, local_payload.data(), local_payload.size());
  if (!ok) SetNote("load scene: main-thread dispatch failed");
  return ok;
}

static bool InvokeMarkersSet() {
  if (!g_shared) return false;
  const uint32_t kind = g_shared->argument0;
  const uint32_t payload_len = g_shared->argument1;
  const size_t item_size = (kind == 0) ? 12u : (kind == 1) ? 16u : 0u;
  if (item_size == 0u || payload_len == 0u || payload_len > 60000u ||
      (payload_len % item_size) != 0u) {
    SetNote("markers rejected: invalid kind or payload");
    return false;
  }
  // payload 经共享 response 缓冲传入；先拷到本地再清 response，避免被覆盖。
  const uint8_t* raw_payload = reinterpret_cast<const uint8_t*>(g_shared->response);
  std::vector<uint8_t> local_payload(raw_payload, raw_payload + payload_len);
  ClearResponse();
  const bool ok = QueueMarkerRun(kind, local_payload.data(), local_payload.size());
  if (ok) SetNote("markers set dispatched");
  return ok;
}

static bool InvokeMarkersClear() {
  ClearResponse();
  const bool ok = QueueMarkerRun(2u, nullptr, 0u);
  if (ok) SetNote("markers cleared");
  return ok;
}

static bool InvokeObstaclesSet() {
  if (!g_shared) return false;
  const uint32_t payload_len = static_cast<uint32_t>(g_shared->argument1);
  const size_t item_size = 20u;
  if (payload_len == 0u || payload_len > 60000u || (payload_len % item_size) != 0u) {
    SetNote("obstacles rejected: invalid payload");
    return false;
  }
  const uint64_t hero_transform = g_shared->argument0;
  g_obstacle_hero_transform =
      (hero_transform >= 0x10000ULL && hero_transform < 0x0000800000000000ULL)
          ? reinterpret_cast<void*>(static_cast<uintptr_t>(hero_transform))
          : nullptr;
  // payload 经共享 response 缓冲传入；先拷到本地再清 response，避免被覆盖。
  const uint8_t* raw_payload = reinterpret_cast<const uint8_t*>(g_shared->response);
  std::vector<uint8_t> local_payload(raw_payload, raw_payload + payload_len);
  ClearResponse();
  const bool ok = QueueMarkerRun(4u, local_payload.data(), local_payload.size());
  if (ok) SetNote("obstacles set dispatched");
  return ok;
}

static bool InvokeObstaclesClear() {
  ClearResponse();
  const bool ok = QueueMarkerRun(5u, nullptr, 0u);
  if (ok) SetNote("obstacles cleared");
  return ok;
}

// ── 主线程执行通道（Unity 实例接口）────────────────────────────────────
// 这些指令会改 Transform、触发攻击/寻路/道具使用，必须在游戏主线程执行；
// 在命令线程直接调用会破坏 Unity 的渲染/资源状态，长时间运行后客户端会
// 出现贴图模型错乱，最终卡死。
static const UINT WM_MAIN_COMMAND_EXECUTE = WM_APP + 0x4D4C;
struct MainCommandSlot {
  HANDLE done = nullptr;
  volatile LONG pending_seq = 0;
  uint32_t command = 0;
  bool deferred = false;  // only accessed on the game thread
};
static MainCommandSlot g_main_slot;
static bool g_main_cmd_busy = false;  // only accessed on the game thread
static bool g_marker_message_deferred = false;

#include "bigmap_marks.inc"

static bool NeedsMainThreadDispatch(uint32_t command) {
  switch (command) {
    case XYJZ_CMD_UNIT_SET_POSITION:
    case XYJZ_CMD_PLAYER_TRANSFORM_SET_POSITION:
    case XYJZ_CMD_PLAYER_TRANSFORM_GET_POSITION:
    case XYJZ_CMD_TRANSFORM_SET_POSITION:
    case XYJZ_CMD_TRANSFORM_GET_POSITION:
    case XYJZ_CMD_NAVIGATE_TO:
    case XYJZ_CMD_HERO_START_MOVE_BY_POINT:
    case XYJZ_CMD_TRANSFORM_GET_ROTATION:
    case XYJZ_CMD_TASK_ACTION:
    case XYJZ_CMD_DUNGEON_DOOR:
    case XYJZ_CMD_SELECT_UNIT:
    case XYJZ_CMD_PATHFIND:
    case XYJZ_CMD_COMBAT_MODE:
    case XYJZ_CMD_ITEM_USE:
    case XYJZ_CMD_ITEM_TELEPORT:
    case XYJZ_CMD_FORCE_TRANSFER_START:
    case XYJZ_CMD_LOCAL_FASHION:
    case XYJZ_CMD_LOCAL_MOUNT:
    case XYJZ_CMD_LOCAL_WEAPON:
    case XYJZ_CMD_LOCAL_STATUS:
    case XYJZ_CMD_PAUSE_AUTO_ATTACK:
    case XYJZ_CMD_PICKUP_DROP:
    case XYJZ_CMD_UI_STATE:
    case XYJZ_CMD_UI_LOGIN:
    case XYJZ_CMD_UI_CLOSE_NOTICE:
    case XYJZ_CMD_UI_SELECT_ROLE:
    case XYJZ_CMD_UI_OPEN_LOGIN:
    case XYJZ_CMD_UI_START_GAME:
      return true;
    default:
      return false;
  }
}

static void ExecuteBridgeCommand(uint32_t command);

// 1 = executed, 0 = not posted, -1 = cancelled before being claimed (never retry here).
static int QueueMainCommand(uint32_t command, uint32_t seq) {
  HWND window = EnsureMarkerWindow();
  if (!window) {
    SetNote("main thread unavailable: game window not found");
    return 0;
  }
  MainCommandSlot& slot = g_main_slot;
  if (!slot.done) slot.done = CreateEventW(nullptr, FALSE, FALSE, nullptr);
  if (!slot.done) {
    SetNote("main thread unavailable: event create failed");
    return 0;
  }
  slot.command = command;
  ResetEvent(slot.done);
  const LONG ticket = static_cast<LONG>(seq);
  InterlockedExchange(&slot.pending_seq, ticket);
  if (!PostMessageW(window, WM_MAIN_COMMAND_EXECUTE, seq, 0)) {
    InterlockedCompareExchange(&slot.pending_seq, 0, ticket);
    SetNote("main thread unavailable: PostMessage failed");
    return 0;
  }
  if (WaitForSingleObject(slot.done, 3500) != WAIT_OBJECT_0) {
    if (InterlockedCompareExchange(&slot.pending_seq, 0, ticket) == ticket) return -1;
    // Only this slot stays occupied after the caller's timeout if Unity already claimed it.
    WaitForSingleObject(slot.done, INFINITE);
  }
  return 1;
}

static void RepostDeferredMainCommand(HWND hwnd, UINT message, MainCommandSlot& slot) {
  if (!slot.deferred) return;
  slot.deferred = false;
  const auto ticket = InterlockedCompareExchange(&slot.pending_seq, 0, 0);
  if (ticket) PostMessageW(hwnd, message, static_cast<uint32_t>(ticket), 0);
}

static void RepostDeferredCommands(HWND hwnd) {
  RepostDeferredMainCommand(hwnd, WM_MAIN_COMMAND_EXECUTE, g_main_slot);
  if (g_marker_message_deferred) {
    g_marker_message_deferred = false;
    PostMessageW(hwnd, WM_MARKER_EXECUTE, 0, 0);
  }
}

// 主线程 WndProc：收到自定义消息时执行标记，然后唤醒命令线程。
static LRESULT CALLBACK MarkerWindowProc(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam) {
  if (msg == WM_MARKER_EXECUTE) {
    if (g_main_cmd_busy) {
      g_marker_message_deferred = true;
      return 0;
    }
    g_main_cmd_busy = true;
    if (g_shared) ++g_shared->marker_recv_count;
    if (g_marker_pending_kind == 3) {
      g_marker_result = DoLoadSceneOnMainThread(g_marker_pending_payload);
    } else if (g_marker_pending_kind == 4) {
      g_marker_result = DoObstaclesSetOnMainThread(g_marker_pending_payload);
    } else if (g_marker_pending_kind == 5) {
      g_marker_result = DoObstaclesClearOnMainThread();
    } else {
      g_marker_result = (g_marker_pending_kind == 2)
          ? DoMarkersClearOnMainThread()
          : DoMarkersSetOnMainThread(g_marker_pending_payload, g_marker_pending_kind);
    }
    g_main_cmd_busy = false;
    if (g_marker_done_event) SetEvent(g_marker_done_event);
    RepostDeferredCommands(hwnd);
    return 0;
  }
  if (msg == WM_MAIN_COMMAND_EXECUTE) {
    MainCommandSlot& slot = g_main_slot;
    const LONG ticket = static_cast<LONG>(wparam);
    if (!ticket) return 0;
    if (g_main_cmd_busy) {
      // Unity can pump messages during a callback. Repost without claiming
      // the other slot so cancellation and timeouts still work normally.
      if (InterlockedCompareExchange(&slot.pending_seq, 0, 0) == ticket) slot.deferred = true;
      return 0;
    }
    if (InterlockedCompareExchange(&slot.pending_seq, 0, ticket) != ticket) return 0;
    auto* shared = g_shared;
    if (shared) ++shared->marker_recv_count;
    g_main_cmd_busy = true;
    ExecuteBridgeCommand(slot.command);
    g_main_cmd_busy = false;
    SetEvent(slot.done);
    RepostDeferredCommands(hwnd);
    return 0;
  }
  WNDPROC original = g_original_wndproc.load();
  if (msg == WM_NCDESTROY) {
    HWND expected = hwnd;
    g_marker_hwnd.compare_exchange_strong(expected, nullptr);
  }
  if (original) return CallWindowProcW(original, hwnd, msg, wparam, lparam);
  return DefWindowProcW(hwnd, msg, wparam, lparam);
}

static void SetMetadata() {
  if (!g_shared) return;
  HMODULE exe = GetModuleHandleW(nullptr);
  HMODULE assembly = GetModuleHandleW(L"GameAssembly.dll");
  g_shared->protocol_version = XYJZ_BRIDGE_PROTOCOL_VERSION;
  g_shared->struct_size = static_cast<uint32_t>(sizeof(XyjzBridgeShared));
  g_shared->capabilities = XYJZ_CAP_READ_SESSION | XYJZ_CAP_PROCESS_METADATA |
      XYJZ_CAP_IL2CPP_REFLECTION | XYJZ_CAP_TASK_REFLECTION |
      XYJZ_CAP_FLIGHT_REFLECTION | XYJZ_CAP_UNIT_SET_POSITION |
      XYJZ_CAP_PLAYER_TRANSFORM_POSITION |
      XYJZ_CAP_TRANSFORM_POSITION |
      XYJZ_CAP_MOVE_CHAIN_REFLECTION |
      XYJZ_CAP_MOVE_DISPATCH_REFLECTION |
      XYJZ_CAP_MOVE_CONTROL_REFLECTION |
      XYJZ_CAP_NAVIGATE_TO |
      XYJZ_CAP_HERO_START_MOVE_BY_POINT |
      XYJZ_CAP_TRANSFORM_ROTATION |
      XYJZ_CAP_PACKET_CAPTURE |
      XYJZ_CAP_MARKERS |
      XYJZ_CAP_CLASS_REFLECT |
      XYJZ_CAP_LOAD_SCENE |
      XYJZ_CAP_TASK_ACTION |
      XYJZ_CAP_ENUM_CLASSES |
      XYJZ_CAP_SELECT_UNIT |
      XYJZ_CAP_PATHFIND |
      XYJZ_CAP_COMBAT_MODE |
      XYJZ_CAP_ITEM_USE |
      XYJZ_CAP_OBSTACLES |
      XYJZ_CAP_PAUSE_AUTO_ATTACK |
      XYJZ_CAP_DUNGEON_DOOR | XYJZ_CAP_DUNGEON_EXIT | XYJZ_CAP_BAG_LOCK | XYJZ_CAP_REPAIR_ALL;
  g_shared->pid = GetCurrentProcessId();
  g_shared->module_base = reinterpret_cast<uint64_t>(exe);
  g_shared->game_assembly_base = reinterpret_cast<uint64_t>(assembly);
  g_shared->packet_event_capacity = XYJZ_PACKET_EVENT_CAPACITY;
  g_shared->packet_event_size = sizeof(XyjzPacketEvent);
  g_shared->packet_max_payload = XYJZ_PACKET_MAX_PAYLOAD;
}

static bool OpenShared(XyjzBridgeShared*& shared, HANDLE& mapping, HANDLE& event) {
  wchar_t name[80] = {};
  const auto pid = static_cast<unsigned long>(GetCurrentProcessId());
  swprintf_s(name, L"Local\\XYJZBridge_%u_%lu", XYJZ_BRIDGE_BUILD_ID, pid);
  mapping = OpenFileMappingW(FILE_MAP_ALL_ACCESS, FALSE, name);
  if (!mapping) {
    mapping = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE,
                                 0, sizeof(XyjzBridgeShared), name);
  }
  if (!mapping) return false;
  shared = static_cast<XyjzBridgeShared*>(MapViewOfFile(mapping, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(XyjzBridgeShared)));
  if (!shared) {
    CloseHandle(mapping);
    return false;
  }
  SecureZeroMemory(shared, sizeof(XyjzBridgeShared));
  shared->packet_flags = XYJZ_PACKET_CAPTURE_PAYLOAD |
      XYJZ_PACKET_CAPTURE_ERRORS | XYJZ_PACKET_CAPTURE_CONNECTIONS;
  shared->packet_hook_status = ResolvePacketApis() ? 1u : 2u;
  SetMetadata();
  SetNote("bridge ready; waiting for ping");
  wchar_t event_name[80] = {};
  swprintf_s(event_name, L"Local\\XYJZBridge_%uCmd_%lu", XYJZ_BRIDGE_BUILD_ID, pid);
  event = CreateEventW(nullptr, FALSE, FALSE, event_name);
  if (!event) {
    UnmapViewOfFile(shared);
    shared = nullptr;
    CloseHandle(mapping);
    return false;
  }
  MemoryBarrier();
  shared->magic = XYJZ_BRIDGE_MAGIC;
  return true;
}

static DWORD WINAPI PacketCaptureThread(void*) {
  while (!InterlockedCompareExchange(&g_stop, 0, 0)) {
    if (g_shared->packet_enabled) {
      const ULONGLONG now = GetTickCount64();
      if (!g_last_patch_tick || now - g_last_patch_tick >= 1000) {
        g_last_patch_tick = now;
        PatchLoadedModules();
        g_shared->packet_hook_status = 3;
      }
    }
    Sleep(100);
  }
  return 0;
}

// 统一的命令分发：命令线程与游戏主线程共用，保证两条执行路径行为一致。
static void ExecuteBridgeCommand(uint32_t command) {
  if (!g_shared) return;
  __try {
    if (command == XYJZ_CMD_PING) {
      SetMetadata();
      SetNote("pong; injected bridge is alive");
      g_shared->result = static_cast<int32_t>(XYJZ_BRIDGE_BUILD_ID);
      g_shared->status = XYJZ_STATUS_OK;
    } else if (command == XYJZ_CMD_MAIL_REFLECT) {
      const bool reflected = ReflectMailRuntime();
      g_shared->result = reflected ? 0 : -5;
      g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_TASK_REFLECT) {
      const bool reflected = ReflectTaskRuntime();
      g_shared->result = reflected ? 0 : -5;
      g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_FLIGHT_REFLECT) {
      const bool reflected = ReflectFlightRuntime();
      g_shared->result = reflected ? 0 : -5;
      g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_MOVE_CHAIN_REFLECT) {
      const bool reflected = ReflectMoveChainRuntime();
      g_shared->result = reflected ? 0 : -5;
      g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_MOVE_DISPATCH_REFLECT) {
      const bool reflected = ReflectMoveDispatchRuntime();
      g_shared->result = reflected ? 0 : -5;
      g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_MOVE_CONTROL_REFLECT) {
      const bool reflected = ReflectMoveControlRuntime();
      g_shared->result = reflected ? 0 : -5;
      g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_NAVIGATE_TO) {
      const bool dispatched = InvokeNavigateTo();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_HERO_START_MOVE_BY_POINT) {
      const bool dispatched = InvokeHeroStartMoveByPoint();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_UNIT_SET_POSITION) {
      const bool dispatched = InvokeUnitSetPosition();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_PLAYER_TRANSFORM_SET_POSITION) {
      const bool dispatched = InvokePlayerTransformSetPosition();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_PLAYER_TRANSFORM_GET_POSITION) {
      const bool read = InvokePlayerTransformGetPosition();
      g_shared->result = read ? 0 : -5;
      g_shared->status = read ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_TRANSFORM_SET_POSITION) {
      const bool dispatched = InvokeTransformSetPosition();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_TRANSFORM_GET_POSITION) {
      const bool read = InvokeTransformGetPosition();
      g_shared->result = read ? 0 : -5;
      g_shared->status = read ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_TRANSFORM_GET_ROTATION) {
      const bool read = InvokeTransformGetRotation();
      g_shared->result = read ? 0 : -5;
      g_shared->status = read ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_MAIL_CLAIM) {
      const bool dispatched = InvokeMailClaim();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_MARKERS_SET) {
      const bool dispatched = g_shared->argument0 == kBigMapMarkKind
          ? InvokeBigMapMarks() : InvokeMarkersSet();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_MARKERS_CLEAR) {
      const bool dispatched = InvokeMarkersClear();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_CLASS_REFLECT) {
      const bool reflected = ReflectClassRuntime();
      g_shared->result = reflected ? 0 : -5;
      g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_LOAD_SCENE) {
      const bool dispatched = InvokeLoadScene();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_DUNGEON_DOOR) {
      const bool dispatched = InvokeDungeonDoor();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_TASK_ACTION) {
      const bool dispatched = InvokeTaskAction();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_ENUM_CLASSES) {
      const bool enumerated = EnumClassesRuntime();
      g_shared->result = enumerated ? 0 : -5;
      g_shared->status = enumerated ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_SELECT_UNIT) {
      const bool dispatched = InvokeSelectUnit();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_PATHFIND) {
      const bool dispatched = InvokePathfind();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_COMBAT_MODE) {
      const bool queried = InvokeCombatMode();
      g_shared->result = queried ? 0 : -5;
      g_shared->status = queried ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_ITEM_USE) {
      const bool dispatched = InvokeItemUse();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_ITEM_TELEPORT) {
      const bool dispatched = InvokeItemTeleport();
      g_shared->result = dispatched ? 0 : -2;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_FORCE_TRANSFER_START) {
      const bool dispatched = InvokeTransferStart();
      g_shared->result = dispatched ? 0 : -2;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_LOCAL_FASHION) {
      const bool applied = InvokeLocalFashion();
      g_shared->result = applied ? 0 : -2;
      g_shared->status = applied ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_LOCAL_MOUNT) {
      const bool applied = InvokeLocalMount();
      g_shared->result = applied ? 0 : -2;
      g_shared->status = applied ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_LOCAL_WEAPON) {
      const bool applied = InvokeLocalWeapon();
      g_shared->result = applied ? 0 : -2;
      g_shared->status = applied ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_LOCAL_STATUS) {
      const bool ok = InvokeLocalAppearanceStatus();
      g_shared->result = ok ? 0 : -2;
      g_shared->status = ok ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_PAUSE_AUTO_ATTACK) {
      const bool ok = InvokePauseAutoAttack();
      g_shared->result = ok ? 0 : -5;
      g_shared->status = ok ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_PICKUP_DROP) {
      const bool ok = InvokePickupDrop();
      g_shared->result = ok ? 0 : -5;
      g_shared->status = ok ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_OBSTACLES_SET) {
      const bool dispatched = InvokeObstaclesSet();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_OBSTACLES_CLEAR) {
      const bool dispatched = InvokeObstaclesClear();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_UI_STATE) {
      const bool read = InvokeUIState();
      g_shared->result = read ? 0 : -5;
      g_shared->status = read ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_UI_LOGIN) {
      const bool dispatched = InvokeUILogin();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_UI_CLOSE_NOTICE) {
      const bool dispatched = InvokeUICloseNotice();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_UI_SELECT_ROLE) {
      const bool dispatched = InvokeUISelectRole();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_UI_OPEN_LOGIN) {
      const bool dispatched = InvokeUIOpenLogin();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else if (command == XYJZ_CMD_UI_START_GAME) {
      const bool dispatched = InvokeUIStartGame();
      g_shared->result = dispatched ? 0 : -5;
      g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
    } else {
      SetNote("unsupported command");
      g_shared->result = -1;
      g_shared->status = XYJZ_STATUS_ERROR;
    }
  } __except (EXCEPTION_EXECUTE_HANDLER) {
    // Experimental commands must never bring down the target process.
    if (g_shared) {
      char diagnostic[192] = {};
      sprintf_s(diagnostic, sizeof(diagnostic),
                "bridge command trapped an exception (command=%u step=%d code=0x%08X)",
                static_cast<unsigned>(command), static_cast<int>(g_marker_step),
                static_cast<unsigned>(GetExceptionCode()));
      SetNote(diagnostic);
      g_shared->result = -9;
      g_shared->status = XYJZ_STATUS_ERROR;
    }
  }
}

static DWORD WINAPI CommandThread(void*) {
  if (!OpenShared(g_shared, g_mapping, g_command_event)) return 1;
  HANDLE packets = CreateThread(nullptr, 0, PacketCaptureThread, nullptr, 0, nullptr);
  if (packets) CloseHandle(packets);
  while (InterlockedCompareExchange(&g_stop, 0, 0) == 0) {
    const DWORD wait = WaitForSingleObject(g_command_event, 500);
    if (wait == WAIT_TIMEOUT) continue;
    if (wait != WAIT_OBJECT_0) {
      SetNote("bridge event wait failed");
      return 2;
    }
    if (g_shared && g_shared->magic == XYJZ_BRIDGE_MAGIC &&
        g_shared->status == XYJZ_STATUS_PENDING) {
      const uint32_t seq = g_shared->seq;
      const uint32_t command = g_shared->command;
      // Unity 实例接口不能在命令线程直接调用：投递到游戏主线程执行后再回执。
      const bool bigmap_main = command == XYJZ_CMD_MARKERS_SET && g_shared->argument0 == kBigMapMarkKind;
      if (bigmap_main || NeedsMainThreadDispatch(command)) {
        const int dispatch = QueueMainCommand(command, seq);
        if (dispatch != 0) {
          if (dispatch < 0 && g_shared) {
            g_shared->result = -10;
            g_shared->status = XYJZ_STATUS_ERROR;
            SetNote("main-thread dispatch timed out before execution; command not retried");
          }
          if (g_shared) g_shared->ack_seq = seq;
          Sleep(10);
          continue;
        }
        if (bigmap_main) {
          g_shared->result = -10;
          g_shared->status = XYJZ_STATUS_ERROR;
          SetNote("scene map render rejected: game main thread unavailable");
          g_shared->ack_seq = seq;
          continue;
        }
        // 装备操作的容器遍历和派发必须在游戏线程；窗口不可用时拒绝，
        // 不允许落回命令线程执行。其他已有命令仍沿用原行为。
        if (command == XYJZ_CMD_PICKUP_DROP || (command == XYJZ_CMD_DUNGEON_DOOR &&
            ((g_shared->argument2 >= 5 && g_shared->argument2 <= 9) ||
             (g_shared->argument2 >= 11 && g_shared->argument2 <= 14)))) {
          g_shared->result = -10;
          g_shared->status = XYJZ_STATUS_ERROR;
          SetNote(command == XYJZ_CMD_PICKUP_DROP ? "pickup rejected: game main thread unavailable"
                                                 : "equipment operation rejected: game main thread unavailable");
          g_shared->ack_seq = seq;
          Sleep(10);
          continue;
        }
        if (command == XYJZ_CMD_UI_STATE || command == XYJZ_CMD_UI_LOGIN ||
            command == XYJZ_CMD_UI_CLOSE_NOTICE || command == XYJZ_CMD_UI_SELECT_ROLE ||
            command == XYJZ_CMD_UI_OPEN_LOGIN || command == XYJZ_CMD_UI_START_GAME) {
          g_shared->result = -10;
          g_shared->status = XYJZ_STATUS_ERROR;
          SecureZeroMemory(g_shared->note, sizeof(g_shared->note));
          SetNote("ui operation rejected: game main thread unavailable");
          g_shared->ack_seq = seq;
          Sleep(10);
          continue;
        }
        // 找不到游戏窗口时退回命令线程执行，保证功能不会整块失效。
      }
      __try {
        if (command == XYJZ_CMD_PING) {
          SetMetadata();
          SetNote("pong; injected bridge is alive");
          g_shared->result = static_cast<int32_t>(XYJZ_BRIDGE_BUILD_ID);
          g_shared->status = XYJZ_STATUS_OK;
        } else if (command == XYJZ_CMD_MAIL_REFLECT) {
          const bool reflected = ReflectMailRuntime();
          g_shared->result = reflected ? 0 : -5;
          g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_TASK_REFLECT) {
          const bool reflected = ReflectTaskRuntime();
          g_shared->result = reflected ? 0 : -5;
          g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_FLIGHT_REFLECT) {
          const bool reflected = ReflectFlightRuntime();
          g_shared->result = reflected ? 0 : -5;
          g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_MOVE_CHAIN_REFLECT) {
          const bool reflected = ReflectMoveChainRuntime();
          g_shared->result = reflected ? 0 : -5;
          g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_MOVE_DISPATCH_REFLECT) {
          const bool reflected = ReflectMoveDispatchRuntime();
          g_shared->result = reflected ? 0 : -5;
          g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_MOVE_CONTROL_REFLECT) {
          const bool reflected = ReflectMoveControlRuntime();
          g_shared->result = reflected ? 0 : -5;
          g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_NAVIGATE_TO) {
          const bool dispatched = InvokeNavigateTo();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_HERO_START_MOVE_BY_POINT) {
          const bool dispatched = InvokeHeroStartMoveByPoint();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_UNIT_SET_POSITION) {
          const bool dispatched = InvokeUnitSetPosition();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_PLAYER_TRANSFORM_SET_POSITION) {
          const bool dispatched = InvokePlayerTransformSetPosition();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_PLAYER_TRANSFORM_GET_POSITION) {
          const bool read = InvokePlayerTransformGetPosition();
          g_shared->result = read ? 0 : -5;
          g_shared->status = read ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_TRANSFORM_SET_POSITION) {
          const bool dispatched = InvokeTransformSetPosition();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_TRANSFORM_GET_POSITION) {
          const bool read = InvokeTransformGetPosition();
          g_shared->result = read ? 0 : -5;
          g_shared->status = read ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_TRANSFORM_GET_ROTATION) {
          const bool read = InvokeTransformGetRotation();
          g_shared->result = read ? 0 : -5;
          g_shared->status = read ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_MAIL_CLAIM) {
          const bool dispatched = InvokeMailClaim();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_MARKERS_SET) {
          const bool dispatched = InvokeMarkersSet();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_MARKERS_CLEAR) {
          const bool dispatched = InvokeMarkersClear();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_CLASS_REFLECT) {
          const bool reflected = ReflectClassRuntime();
          g_shared->result = reflected ? 0 : -5;
          g_shared->status = reflected ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_LOAD_SCENE) {
          const bool dispatched = InvokeLoadScene();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_DUNGEON_DOOR) {
          const bool dispatched = InvokeDungeonDoor();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_TASK_ACTION) {
          const bool dispatched = InvokeTaskAction();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_ENUM_CLASSES) {
          const bool enumerated = EnumClassesRuntime();
          g_shared->result = enumerated ? 0 : -5;
          g_shared->status = enumerated ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_SELECT_UNIT) {
          const bool dispatched = InvokeSelectUnit();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_PATHFIND) {
          const bool dispatched = InvokePathfind();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_COMBAT_MODE) {
          const bool queried = InvokeCombatMode();
          g_shared->result = queried ? 0 : -5;
          g_shared->status = queried ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_ITEM_USE) {
          const bool dispatched = InvokeItemUse();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_ITEM_TELEPORT) {
          const bool dispatched = InvokeItemTeleport();
          g_shared->result = dispatched ? 0 : -2;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_PAUSE_AUTO_ATTACK) {
          const bool ok = InvokePauseAutoAttack();
          g_shared->result = ok ? 0 : -5;
          g_shared->status = ok ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_PICKUP_DROP) {
          const bool ok = InvokePickupDrop();
          g_shared->result = ok ? 0 : -5;
          g_shared->status = ok ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_OBSTACLES_SET) {
          const bool dispatched = InvokeObstaclesSet();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_OBSTACLES_CLEAR) {
          const bool dispatched = InvokeObstaclesClear();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_UI_STATE) {
          const bool read = InvokeUIState();
          g_shared->result = read ? 0 : -5;
          g_shared->status = read ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_UI_LOGIN) {
          const bool dispatched = InvokeUILogin();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_UI_CLOSE_NOTICE) {
          const bool dispatched = InvokeUICloseNotice();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_UI_SELECT_ROLE) {
          const bool dispatched = InvokeUISelectRole();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_UI_OPEN_LOGIN) {
          const bool dispatched = InvokeUIOpenLogin();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else if (command == XYJZ_CMD_UI_START_GAME) {
          const bool dispatched = InvokeUIStartGame();
          g_shared->result = dispatched ? 0 : -5;
          g_shared->status = dispatched ? XYJZ_STATUS_OK : XYJZ_STATUS_ERROR;
        } else {
          SetNote("unsupported command");
          g_shared->result = -1;
          g_shared->status = XYJZ_STATUS_ERROR;
        }
      } __except (EXCEPTION_EXECUTE_HANDLER) {
        // Experimental commands must never bring down the target process.
        if (g_shared) {
          char diagnostic[192] = {};
          sprintf_s(diagnostic, sizeof(diagnostic),
                    "bridge command trapped an exception (command=%u step=%d code=0x%08X)",
                    static_cast<unsigned>(command), static_cast<int>(g_marker_step),
                    static_cast<unsigned>(GetExceptionCode()));
          SetNote(diagnostic);
          g_shared->result = -9;
          g_shared->status = XYJZ_STATUS_ERROR;
        }
      }
      if (g_shared) g_shared->ack_seq = seq;
    }
    Sleep(10);
  }
  return 0;
}

static void CloseShared() {
  if (g_shared) {
    UnmapViewOfFile(g_shared);
    g_shared = nullptr;
  }
  if (g_mapping) {
    CloseHandle(g_mapping);
    g_mapping = nullptr;
  }
  if (g_command_event) {
    CloseHandle(g_command_event);
    g_command_event = nullptr;
  }
}

BOOL APIENTRY DllMain(HMODULE, DWORD reason, LPVOID) {
  if (reason == DLL_PROCESS_ATTACH) {
    HANDLE thread = CreateThread(nullptr, 0, CommandThread, nullptr, 0, nullptr);
    if (thread) CloseHandle(thread);
  } else if (reason == DLL_PROCESS_DETACH) {
    InterlockedExchange(&g_stop, 1);
    // DllMain runs under the loader lock.  The worker may still be using the
    // mapping, so do not unmap or close handles from the detach callback.
  }
  return TRUE;
}
