#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

int wmain(int argc, wchar_t** argv) {
  if (argc != 3) {
    wprintf(L"usage: xyjz_inject.exe <pid> <dll_path>\n");
    return 2;
  }
  const DWORD pid = static_cast<DWORD>(wcstoul(argv[1], nullptr, 10));
  const wchar_t* dll_path = argv[2];
  if (!pid || !dll_path[0]) return 2;
  const DWORD attrs = GetFileAttributesW(dll_path);
  if (attrs == INVALID_FILE_ATTRIBUTES || (attrs & FILE_ATTRIBUTE_DIRECTORY)) {
    wprintf(L"dll not found: %s err=%lu\n", dll_path, GetLastError());
    return 1;
  }

  HANDLE process = OpenProcess(PROCESS_CREATE_THREAD | PROCESS_QUERY_INFORMATION |
                                    PROCESS_VM_OPERATION | PROCESS_VM_WRITE |
                                    PROCESS_VM_READ,
                                FALSE, pid);
  if (!process) {
    wprintf(L"OpenProcess failed %lu\n", GetLastError());
    return 1;
  }
  const SIZE_T bytes = (wcslen(dll_path) + 1) * sizeof(wchar_t);
  void* remote = VirtualAllocEx(process, nullptr, bytes, MEM_COMMIT | MEM_RESERVE,
                                PAGE_READWRITE);
  if (!remote || !WriteProcessMemory(process, remote, dll_path, bytes, nullptr)) {
    wprintf(L"remote path allocation/write failed %lu\n", GetLastError());
    if (remote) VirtualFreeEx(process, remote, 0, MEM_RELEASE);
    CloseHandle(process);
    return 1;
  }
  HMODULE kernel32 = GetModuleHandleW(L"kernel32.dll");
  auto load_library = reinterpret_cast<LPTHREAD_START_ROUTINE>(
      GetProcAddress(kernel32, "LoadLibraryW"));
  HANDLE thread = CreateRemoteThread(process, nullptr, 0, load_library, remote, 0,
                                     nullptr);
  if (!thread) {
    wprintf(L"CreateRemoteThread failed %lu\n", GetLastError());
    VirtualFreeEx(process, remote, 0, MEM_RELEASE);
    CloseHandle(process);
    return 1;
  }
  const DWORD wait = WaitForSingleObject(thread, 10000);
  if (wait != WAIT_OBJECT_0) {
    wprintf(L"remote LoadLibrary wait failed %lu\n", wait);
    CloseHandle(thread);
    CloseHandle(process);
    return 1;
  }
  DWORD result = 0;
  GetExitCodeThread(thread, &result);
  CloseHandle(thread);
  VirtualFreeEx(process, remote, 0, MEM_RELEASE);
  CloseHandle(process);
  if (!result) {
    wprintf(L"LoadLibrary returned NULL\n");
    return 1;
  }
  wprintf(L"injected ok module_exit=0x%08lX\n",
          static_cast<unsigned long>(result));
  return 0;
}
