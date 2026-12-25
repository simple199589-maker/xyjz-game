#pragma once

#include <stdint.h>

#define XYJZ_BRIDGE_MAGIC 0x5A4A5958u
#define XYJZ_BRIDGE_PROTOCOL_VERSION 10u
#define XYJZ_BRIDGE_BUILD_ID 2026122501u
#define XYJZ_PACKET_MAX_PAYLOAD 8192u
#define XYJZ_PACKET_EVENT_CAPACITY 512u

enum XyjzBridgeCommand : uint32_t {
  XYJZ_CMD_IDLE = 0,
  XYJZ_CMD_PING = 1,
  XYJZ_CMD_MAIL_REFLECT = 2,
  XYJZ_CMD_TASK_REFLECT = 4,
  XYJZ_CMD_MAIL_CLAIM = 8,
  XYJZ_CMD_FLIGHT_REFLECT = 16,
  XYJZ_CMD_UNIT_SET_POSITION = 32,
  XYJZ_CMD_PLAYER_TRANSFORM_SET_POSITION = 64,
  XYJZ_CMD_PLAYER_TRANSFORM_GET_POSITION = 128,
  XYJZ_CMD_TRANSFORM_SET_POSITION = 256,
  XYJZ_CMD_TRANSFORM_GET_POSITION = 512,
  XYJZ_CMD_MOVE_CHAIN_REFLECT = 1024,
  XYJZ_CMD_MOVE_DISPATCH_REFLECT = 2048,
  XYJZ_CMD_MOVE_CONTROL_REFLECT = 4096,
  XYJZ_CMD_NAVIGATE_TO = 8192,
  XYJZ_CMD_HERO_START_MOVE_BY_POINT = 16384,
  XYJZ_CMD_TRANSFORM_GET_ROTATION = 32768,
  XYJZ_CMD_MARKERS_SET = 1u << 16,
  XYJZ_CMD_MARKERS_CLEAR = 1u << 17,
  XYJZ_CMD_CLASS_REFLECT = 1u << 18,
  XYJZ_CMD_LOAD_SCENE = 1u << 20,
  XYJZ_CMD_TASK_ACTION = 1u << 21,
  XYJZ_CMD_ENUM_CLASSES = 1u << 22,
  XYJZ_CMD_SELECT_UNIT = 1u << 23,
  XYJZ_CMD_PATHFIND = 1u << 24,
  XYJZ_CMD_COMBAT_MODE = 1u << 25,
  XYJZ_CMD_ITEM_USE = 1u << 26,
  XYJZ_CMD_OBSTACLES_SET = 1u << 27,
  XYJZ_CMD_OBSTACLES_CLEAR = 1u << 28,
  XYJZ_CMD_PAUSE_AUTO_ATTACK = 1u << 29,
  XYJZ_CMD_DUNGEON_DOOR = 1u << 30,
  // Capability bits are fully allocated; these commands are gated by BUILD_ID.
  XYJZ_CMD_UI_STATE = 33,
  XYJZ_CMD_UI_LOGIN = 34,
  XYJZ_CMD_UI_CLOSE_NOTICE = 35,
  XYJZ_CMD_UI_SELECT_ROLE = 36,
  XYJZ_CMD_UI_OPEN_LOGIN = 37,
  XYJZ_CMD_UI_START_GAME = 38,
  XYJZ_CMD_PICKUP_DROP = 39,
  XYJZ_CMD_ITEM_TELEPORT = 40,
  XYJZ_CMD_FORCE_TRANSFER_START = 41,
  XYJZ_CMD_LOCAL_FASHION = 42,
  XYJZ_CMD_LOCAL_MOUNT = 43,
  XYJZ_CMD_LOCAL_WEAPON = 44,
  XYJZ_CMD_LOCAL_STATUS = 45,
};

enum XyjzBridgeStatus : int32_t {
  XYJZ_STATUS_IDLE = 0,
  XYJZ_STATUS_PENDING = 1,
  XYJZ_STATUS_OK = 2,
  XYJZ_STATUS_ERROR = 3,
};

enum XyjzBridgeCapability : uint32_t {
  XYJZ_CAP_READ_SESSION = 1u << 0,
  XYJZ_CAP_PROCESS_METADATA = 1u << 1,
  XYJZ_CAP_IL2CPP_REFLECTION = 1u << 2,
  XYJZ_CAP_TASK_REFLECTION = 1u << 4,
  XYJZ_CAP_PACKET_CAPTURE = 1u << 5,
  XYJZ_CAP_FLIGHT_REFLECTION = 1u << 6,
  XYJZ_CAP_UNIT_SET_POSITION = 1u << 7,
  XYJZ_CAP_PLAYER_TRANSFORM_POSITION = 1u << 8,
  XYJZ_CAP_TRANSFORM_POSITION = 1u << 9,
  XYJZ_CAP_MOVE_CHAIN_REFLECTION = 1u << 10,
  XYJZ_CAP_MOVE_DISPATCH_REFLECTION = 1u << 11,
  XYJZ_CAP_MOVE_CONTROL_REFLECTION = 1u << 12,
  XYJZ_CAP_NAVIGATE_TO = 1u << 13,
  XYJZ_CAP_HERO_START_MOVE_BY_POINT = 1u << 14,
  XYJZ_CAP_TRANSFORM_ROTATION = 1u << 15,
  XYJZ_CAP_MARKERS = 1u << 16,
  XYJZ_CAP_CLASS_REFLECT = 1u << 17,
  XYJZ_CAP_LOAD_SCENE = 1u << 19,
  XYJZ_CAP_TASK_ACTION = 1u << 20,
  XYJZ_CAP_ENUM_CLASSES = 1u << 21,
  XYJZ_CAP_SELECT_UNIT = 1u << 22,
  XYJZ_CAP_PATHFIND = 1u << 23,
  XYJZ_CAP_COMBAT_MODE = 1u << 24,
  XYJZ_CAP_ITEM_USE = 1u << 25,
  XYJZ_CAP_OBSTACLES = 1u << 26,
  XYJZ_CAP_PAUSE_AUTO_ATTACK = 1u << 27,
  XYJZ_CAP_DUNGEON_DOOR = 1u << 28,
  XYJZ_CAP_DUNGEON_EXIT = 1u << 29,
  XYJZ_CAP_BAG_LOCK = 1u << 30,
  XYJZ_CAP_REPAIR_ALL = 1u << 31,
};

enum XyjzPacketDirection : uint32_t {
  XYJZ_PACKET_DIRECTION_UNKNOWN = 0,
  XYJZ_PACKET_DIRECTION_SEND = 1,
  XYJZ_PACKET_DIRECTION_RECV = 2,
  XYJZ_PACKET_DIRECTION_META = 3,
};

enum XyjzPacketApi : uint32_t {
  XYJZ_PACKET_API_UNKNOWN = 0,
  XYJZ_PACKET_API_SEND = 1,
  XYJZ_PACKET_API_RECV = 2,
  XYJZ_PACKET_API_WSASEND = 3,
  XYJZ_PACKET_API_WSARECV = 4,
  XYJZ_PACKET_API_SENDTO = 5,
  XYJZ_PACKET_API_RECVFROM = 6,
  XYJZ_PACKET_API_WSASENDTO = 7,
  XYJZ_PACKET_API_WSARECVFROM = 8,
  XYJZ_PACKET_API_CONNECT = 9,
  XYJZ_PACKET_API_WSACONNECT = 10,
  XYJZ_PACKET_API_ACCEPT = 11,
  XYJZ_PACKET_API_WSAACCEPT = 12,
  XYJZ_PACKET_API_CLOSESOCKET = 13,
};

enum XyjzPacketCaptureFlag : uint32_t {
  XYJZ_PACKET_CAPTURE_PAYLOAD = 1u << 0,
  XYJZ_PACKET_CAPTURE_ERRORS = 1u << 1,
  XYJZ_PACKET_CAPTURE_CONNECTIONS = 1u << 2,
};

enum XyjzPacketEventFlag : uint32_t {
  XYJZ_PACKET_EVENT_TRUNCATED = 1u << 0,
  XYJZ_PACKET_EVENT_FAILED = 1u << 1,
  XYJZ_PACKET_EVENT_ASYNC = 1u << 2,
  XYJZ_PACKET_EVENT_CONNECTION = 1u << 3,
};

#pragma pack(push, 1)
struct XyjzPacketEvent {
  volatile uint64_t sequence;
  volatile uint64_t timestamp_us;
  volatile uint32_t direction;
  volatile uint32_t api;
  volatile uint32_t flags;
  volatile uint64_t socket;
  volatile uint32_t thread_id;
  volatile uint32_t payload_len;
  volatile uint32_t captured_len;
  volatile int64_t return_value;
  volatile int32_t error_code;
  volatile uint32_t reserved;
  uint8_t local_addr[128];
  uint8_t remote_addr[128];
  uint8_t payload[XYJZ_PACKET_MAX_PAYLOAD];
};

struct XyjzBridgeShared {
  volatile uint32_t magic;
  volatile uint32_t seq;
  volatile uint32_t command;
  volatile int32_t status;
  volatile int32_t result;
  volatile uint32_t protocol_version;
  volatile uint32_t struct_size;
  volatile uint32_t capabilities;
  volatile uint32_t pid;
  volatile uint64_t module_base;
  volatile uint64_t game_assembly_base;
  char note[192];
  volatile uint32_t ack_seq;
  volatile uint32_t response_len;
  char response[65536];
  volatile uint64_t argument0;
  volatile int64_t argument1;
  volatile uint32_t argument2;
  volatile uint32_t packet_enabled;
  volatile uint32_t packet_flags;
  volatile uint32_t packet_max_payload;
  volatile uint32_t packet_event_capacity;
  volatile uint32_t packet_event_size;
  volatile uint32_t packet_hook_status;
  volatile uint32_t packet_hook_count;
  volatile uint32_t packet_reserved;
  volatile uint64_t packet_write_seq;
  volatile uint64_t packet_read_seq;
  volatile uint64_t packet_dropped;
  volatile uint64_t packet_last_timestamp_us;
  XyjzPacketEvent packet_events[XYJZ_PACKET_EVENT_CAPACITY];
  volatile uint32_t marker_post_seq;
  volatile uint32_t marker_recv_count;
  volatile uint32_t marker_wndproc_ok;
};
#pragma pack(pop)

static_assert(sizeof(XyjzPacketEvent) == 8512,
              "XYJZ packet event layout changed");
static_assert(sizeof(XyjzBridgeShared) == 4424028,
              "XYJZ bridge shared memory layout changed");
