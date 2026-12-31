# cython: language_level=3
# cython: binding=True
# cython: boundscheck=False
# cython: wraparound=False
"""Unified ownership and marshalling layer for the native engine/search APIs.

Gameplay and traversal logic belong in the hand-written C units. This module
owns opaque handles and result buffers, converts Python plans and replay inputs
to their compact C representations, releases the GIL while C runs, and converts
snapshots/results back to ordinary Python values.
"""

from cpython.exc cimport PyErr_CheckSignals
from cpython.bytes cimport PyBytes_AS_STRING, PyBytes_FromStringAndSize
from cpython.mem cimport PyMem_Free, PyMem_Malloc
from cpython.ref cimport PyObject
from libc.stddef cimport size_t
import math

from libc.stdint cimport int32_t, int64_t, int8_t, uint8_t, uint16_t, uint32_t, uint64_t
from libc.string cimport memcpy, memset

from collections.abc import Mapping as _Mapping
import operator as _operator


cdef extern from "nv14_core.h":
    cdef unsigned int NV14_CORE_ABI_VERSION

    ctypedef struct nv14_level:
        pass

    ctypedef struct nv14_state:
        pass

    ctypedef enum nv14_status:
        NV14_STATUS_OK
        NV14_STATUS_INVALID_ARGUMENT
        NV14_STATUS_OUT_OF_MEMORY
        NV14_STATUS_INVALID_LEVEL
        NV14_STATUS_UNSUPPORTED_TILE
        NV14_STATUS_UNSUPPORTED_OBJECTS
        NV14_STATUS_OUT_OF_BOUNDS
        NV14_STATUS_BUFFER_TOO_SMALL
        NV14_STATUS_HOOK_ERROR
        NV14_STATUS_PHASE_ERROR

    ctypedef enum nv14_mask_kind:
        NV14_MASK_COLLECTED_GOLD
        NV14_MASK_EXPLODED_MINE
        NV14_MASK_OPEN_EXIT

    ctypedef enum nv14_capability:
        NV14_CAP_TILE_COLLISION
        NV14_CAP_STATIC_OBJECTS
        NV14_CAP_ONEWAY_PLATFORM
        NV14_CAP_LAUNCH_PAD
        NV14_CAP_COMPLETE_STEP
        NV14_CAP_OBJECT_HOOKS

    ctypedef uint32_t nv14_object_type_mask

    ctypedef struct nv14_error:
        nv14_status code
        size_t byte_offset
        int object_type
        int tile_id
        int tile_i
        int tile_j
        char message[192]

    ctypedef struct nv14_input:
        uint8_t left
        uint8_t right
        uint8_t jump
        int8_t jump_trigger

    ctypedef struct nv14_vec2:
        double x
        double y

    ctypedef struct nv14_player_snapshot:
        nv14_vec2 pos
        nv14_vec2 oldpos
        double r
        double xw
        double yw
        double maxspeed_air
        double maxspeed_ground
        double ground_accel
        double air_accel
        double norm_grav
        double jump_grav
        double norm_drag
        double win_drag
        double wall_friction
        double skid_friction
        double stand_friction
        double jump_amt
        double jump_y_bias
        int32_t max_jump_time
        double terminal_vel
        double g
        double d
        int32_t state
        int32_t jump_timer
        uint8_t was_in_air
        uint8_t in_air
        uint8_t near_wall
        uint8_t dead
        nv14_vec2 wall_n
        nv14_vec2 floor_n
        nv14_vec2 floor_n0
        nv14_vec2 floor_n1
        nv14_vec2 old_v
        int32_t floor_count
        uint8_t previous_jump_held
        uint8_t celeb_was_in_air
        uint16_t reserved_flags
        uint64_t jump_events
        int32_t cell_i
        int32_t cell_j

    ctypedef struct nv14_object_descriptor:
        int32_t object_type
        uint32_t load_index
        uint32_t parameter_count
        double parameters[10]

    ctypedef struct nv14_step_result:
        uint64_t frame_before
        uint64_t frame_after
        uint64_t jump_events_before
        uint64_t jump_events_after
        uint8_t dead
        uint8_t level_complete
        uint8_t jumped
        uint8_t collected_gold
        uint8_t exploded_mine
        uint8_t opened_exit
        uint8_t unsupported
        uint8_t jump_callable
        double jump_origin_x, jump_origin_y

    nv14_level *nv14_level_create(
        const char *level_string,
        size_t level_length,
        int simulate_enemies,
        nv14_error *error_out,
    ) nogil
    void nv14_level_retain(nv14_level *level) noexcept nogil
    void nv14_level_release(nv14_level *level) noexcept nogil
    uint32_t nv14_level_capabilities(const nv14_level *level) noexcept nogil
    nv14_object_type_mask nv14_level_unsupported_object_mask(
        const nv14_level *level,
    ) noexcept nogil
    size_t nv14_level_object_count(const nv14_level *level) noexcept nogil
    nv14_status nv14_level_object_descriptor_at(
        const nv14_level *level,
        size_t index,
        nv14_object_descriptor *descriptor_out,
    ) noexcept nogil
    size_t nv14_level_gold_count(const nv14_level *level) noexcept nogil
    size_t nv14_level_mine_count(const nv14_level *level) noexcept nogil
    size_t nv14_level_exit_count(const nv14_level *level) noexcept nogil

    nv14_state *nv14_state_create(
        const nv14_level *level,
        nv14_error *error_out,
    ) nogil
    nv14_state *nv14_state_clone(
        const nv14_state *state,
        nv14_error *error_out,
    ) nogil
    void nv14_state_destroy(nv14_state *state) noexcept nogil
    nv14_status nv14_state_step(
        nv14_state *state,
        nv14_input input_frame,
        nv14_step_result *result_out,
    ) noexcept nogil
    nv14_status nv14_state_step_many(
        nv14_state *state,
        const nv14_input *inputs,
        size_t input_count,
        int stop_on_dead,
        int stop_on_complete,
        size_t *consumed_out,
        nv14_step_result *last_result_out,
    ) noexcept nogil
    nv14_status nv14_state_get_player(
        const nv14_state *state,
        nv14_player_snapshot *player_out,
    ) noexcept nogil
    uint64_t nv14_state_frame(const nv14_state *state) noexcept nogil
    int nv14_state_level_complete(const nv14_state *state) noexcept nogil
    uint64_t nv14_state_gold_bonus_ticks(const nv14_state *state) noexcept nogil
    int64_t nv14_state_completed_exit_index(const nv14_state *state) noexcept nogil
    size_t nv14_state_mask_word_count(
        const nv14_state *state,
        nv14_mask_kind kind,
    ) noexcept nogil
    nv14_status nv14_state_copy_mask(
        const nv14_state *state,
        nv14_mask_kind kind,
        uint64_t *words_out,
        size_t word_capacity,
    ) noexcept nogil
    size_t nv14_state_key_size(
        const nv14_state *state,
        int precision,
    ) noexcept nogil
    nv14_status nv14_state_write_key(
        const nv14_state *state,
        int precision,
        unsigned char *buffer,
        size_t buffer_size,
        size_t *written_out,
    ) noexcept nogil
    const char *nv14_status_string(nv14_status status) noexcept nogil


cdef extern from *:
    """
    static int nv14_wrapper_strict_fp(void) {
    #ifdef NV14_STRICT_FP
        return 1;
    #else
        return 0;
    #endif
    }
    """
    int nv14_wrapper_strict_fp() noexcept nogil


cdef extern from "nv14_objects_basic.h":
    ctypedef struct nv14_basic_scene_snapshot:
        int64_t door_timer
        int attacking

    nv14_status nv14_objects_basic_scene_at(
        const nv14_state *state, size_t object_index,
        nv14_basic_scene_snapshot *out,
    ) noexcept nogil

    nv14_status nv14_objects_basic_door_interactions(
        const nv14_state *state,
        uint32_t load_index,
        int *locked_open_out,
        int *trap_triggered_out,
    ) noexcept nogil


cdef extern from "nv14_objects_basic.h":
    nv14_status nv14_objects_basic_register() noexcept


cdef extern from "nv14_objects_guard.h":
    nv14_status nv14_objects_guard_register() noexcept


cdef extern from "nv14_objects_ranged.h":
    nv14_status nv14_objects_ranged_register() noexcept


cdef extern from "nv14_drone_weapons.h":
    nv14_status nv14_drone_weapons_register() noexcept


cdef extern from "nv14_objects_drones.h":
    nv14_status nv14_objects_drones_register() noexcept


cdef str _status_text(nv14_status status):
    cdef const char *message = nv14_status_string(status)
    if message == NULL:
        return f"native status {<int>status}"
    return (<bytes>message).decode("utf-8", "replace")


cdef object _raise_status(nv14_status status, str operation):
    cdef str message = f"{operation}: {_status_text(status)}"
    if status == NV14_STATUS_OUT_OF_MEMORY:
        raise MemoryError(message)
    if status in (
        NV14_STATUS_INVALID_ARGUMENT,
        NV14_STATUS_INVALID_LEVEL,
        NV14_STATUS_OUT_OF_BOUNDS,
        NV14_STATUS_BUFFER_TOO_SMALL,
        NV14_STATUS_PHASE_ERROR,
    ):
        raise ValueError(message)
    if status in (NV14_STATUS_UNSUPPORTED_TILE, NV14_STATUS_UNSUPPORTED_OBJECTS):
        raise NotImplementedError(message)
    raise RuntimeError(message)


cdef object _raise_create_error(nv14_error *error, str operation):
    cdef const char *raw_message = &error.message[0]
    cdef str message
    if raw_message[0] != 0:
        message = (<bytes>raw_message).decode("utf-8", "replace")
    else:
        message = _status_text(error.code)
    message = f"{operation}: {message} (byte offset {error.byte_offset})"
    if error.code == NV14_STATUS_OUT_OF_MEMORY:
        raise MemoryError(message)
    if error.code in (NV14_STATUS_UNSUPPORTED_TILE, NV14_STATUS_UNSUPPORTED_OBJECTS):
        raise NotImplementedError(message)
    if error.code in (NV14_STATUS_INVALID_ARGUMENT, NV14_STATUS_INVALID_LEVEL):
        raise ValueError(message)
    raise RuntimeError(message)


cdef void _register_builtin_object_modules() except *:
    """Install native gameplay modules once while Python owns the GIL."""
    cdef nv14_status status = nv14_objects_basic_register()
    if status != NV14_STATUS_OK:
        raise ImportError(
            "register native basic-object module: " + _status_text(status)
        )
    status = nv14_objects_guard_register()
    if status != NV14_STATUS_OK:
        raise ImportError(
            "register native floor-guard module: " + _status_text(status)
        )
    status = nv14_objects_ranged_register()
    if status != NV14_STATUS_OK:
        raise ImportError(
            "register native ranged-enemy module: " + _status_text(status)
        )
    status = nv14_drone_weapons_register()
    if status != NV14_STATUS_OK:
        raise ImportError(
            "register native drone-weapon callbacks: " + _status_text(status)
        )
    status = nv14_objects_drones_register()
    if status != NV14_STATUS_OK:
        raise ImportError(
            "register native drone module: " + _status_text(status)
        )


_register_builtin_object_modules()


cdef int _fill_input(object frame, nv14_input *output) except -1:
    cdef object trigger
    if hasattr(frame, "left"):
        output.left = <uint8_t>bool(frame.left)
        output.right = <uint8_t>bool(frame.right)
        output.jump = <uint8_t>bool(frame.jump)
        trigger = getattr(frame, "jump_trigger", None)
    else:
        try:
            count = len(frame)
        except TypeError as exc:
            raise TypeError(
                "native input must expose left/right/jump attributes or be a "
                "three/four-item sequence"
            ) from exc
        if count not in (3, 4):
            raise ValueError("native input sequences must contain 3 or 4 values")
        output.left = <uint8_t>bool(frame[0])
        output.right = <uint8_t>bool(frame[1])
        output.jump = <uint8_t>bool(frame[2])
        trigger = None if count == 3 else frame[3]
    output.jump_trigger = <int8_t>(-1 if trigger is None else int(bool(trigger)))
    return 0


cdef dict _step_result_dict(const nv14_step_result *result):
    return {
        "frame_before": result.frame_before,
        "frame_after": result.frame_after,
        "jump_events_before": result.jump_events_before,
        "jump_events_after": result.jump_events_after,
        "dead": bool(result.dead),
        "level_complete": bool(result.level_complete),
        "jumped": bool(result.jumped),
        "collected_gold": bool(result.collected_gold),
        "exploded_mine": bool(result.exploded_mine),
        "opened_exit": bool(result.opened_exit),
        "unsupported": bool(result.unsupported),
        "jump_callable": bool(result.jump_callable),
        "jump_origin": (result.jump_origin_x, result.jump_origin_y) if result.jumped else None,
    }


cdef dict _player_dict(const nv14_player_snapshot *player):
    return {
        "pos": (player.pos.x, player.pos.y),
        "oldpos": (player.oldpos.x, player.oldpos.y),
        "r": player.r,
        "xw": player.xw,
        "yw": player.yw,
        "maxspeed_air": player.maxspeed_air,
        "maxspeed_ground": player.maxspeed_ground,
        "ground_accel": player.ground_accel,
        "air_accel": player.air_accel,
        "norm_grav": player.norm_grav,
        "jump_grav": player.jump_grav,
        "norm_drag": player.norm_drag,
        "win_drag": player.win_drag,
        "wall_friction": player.wall_friction,
        "skid_friction": player.skid_friction,
        "stand_friction": player.stand_friction,
        "jump_amt": player.jump_amt,
        "jump_y_bias": player.jump_y_bias,
        "max_jump_time": player.max_jump_time,
        "terminal_vel": player.terminal_vel,
        "g": player.g,
        "d": player.d,
        "state": player.state,
        "jump_timer": player.jump_timer,
        "was_in_air": bool(player.was_in_air),
        "in_air": bool(player.in_air),
        "near_wall": bool(player.near_wall),
        "dead": bool(player.dead),
        "wall_n": (player.wall_n.x, player.wall_n.y),
        "floor_n": (player.floor_n.x, player.floor_n.y),
        "floor_n0": (player.floor_n0.x, player.floor_n0.y),
        "floor_n1": (player.floor_n1.x, player.floor_n1.y),
        "old_v": (player.old_v.x, player.old_v.y),
        "floor_count": player.floor_count,
        "previous_jump_held": bool(player.previous_jump_held),
        "celeb_was_in_air": bool(player.celeb_was_in_air),
        "jump_events": player.jump_events,
        "cell_i": player.cell_i,
        "cell_j": player.cell_j,
    }


cdef object _mask_as_int(const nv14_state *state, nv14_mask_kind kind):
    cdef size_t word_count = nv14_state_mask_word_count(state, kind)
    cdef uint64_t *words = NULL
    cdef nv14_status status
    cdef Py_ssize_t index
    cdef object value = 0
    if word_count == 0:
        return value
    if word_count > (<size_t>-1) // sizeof(uint64_t):
        raise OverflowError("native mask is too large to marshal")
    words = <uint64_t *>PyMem_Malloc(word_count * sizeof(uint64_t))
    if words == NULL:
        raise MemoryError("unable to allocate native mask buffer")
    try:
        status = nv14_state_copy_mask(state, kind, words, word_count)
        if status != NV14_STATUS_OK:
            _raise_status(status, "copy native state mask")
        for index in range(<Py_ssize_t>word_count - 1, -1, -1):
            value = (value << 64) | words[index]
        return value
    finally:
        PyMem_Free(words)


cdef extern from "nv14_visual.h":
    cdef unsigned int NV14_VISUAL_ABI_VERSION

    ctypedef struct nv14_visual_snapshot:
        double x
        double y
        double rotation_deg
        double run_remainder
        int32_t facing
        int32_t animation
        int32_t current_frame
        int32_t previous_frame
        int32_t run_frame
        int32_t render_mode
        uint8_t playing
        uint8_t visible
        uint8_t terminal

    nv14_status nv14_state_enable_visuals(
        nv14_state *state, uint32_t timeline_frames, int auto_draw,
        int celebration_variant,
    ) noexcept nogil
    nv14_status nv14_state_disable_visuals(nv14_state *state) noexcept nogil
    int nv14_state_visuals_enabled(const nv14_state *state) noexcept nogil
    nv14_status nv14_state_get_visual(
        const nv14_state *state, nv14_visual_snapshot *snapshot_out,
    ) noexcept nogil
    nv14_status nv14_state_advance_visual_timeline(
        nv14_state *state, uint32_t frames,
    ) noexcept nogil
    nv14_status nv14_state_draw_visual(nv14_state *state) noexcept nogil
    const char *nv14_visual_animation_name(int animation) noexcept nogil
    const char *nv14_visual_render_name(int render_mode) noexcept nogil


cdef uint32_t _visual_frame_count(object value) except *:
    value = _operator.index(value)
    if value < 0 or value > 4294967295:
        raise ValueError("visual timeline frame count must fit uint32")
    return <uint32_t>value


cdef extern from "nv14_dump.h":
    cdef unsigned int NV14_PLAYER_DUMP_ABI_VERSION

    ctypedef struct nv14_player_dump_row:
        nv14_input input
        nv14_step_result step
        nv14_player_snapshot player
        nv14_visual_snapshot visual
        uint64_t gold_bonus_ticks

    nv14_status nv14_player_dump_capture(
        nv14_state *state, const nv14_input *inputs, size_t input_count,
        nv14_player_dump_row *rows, size_t capacity, size_t *written_out,
    ) noexcept nogil

    nv14_status nv14_player_dump_capture_gold(
        nv14_state *state, const nv14_input *inputs, size_t input_count,
        nv14_player_dump_row *rows, size_t capacity, size_t *written_out,
        uint64_t *gold_ticks, size_t gold_capacity, uint64_t *gold_before,
    ) noexcept nogil


# Column order is shared with the CSV writer; no per-frame dictionaries needed.
PLAYER_DUMP_COLUMNS = (
    "frame", "elapsed_ticks", "input_left", "input_right", "jump_held",
    "jump_trigger", "x", "y", "vx", "vy", "old_x", "old_y",
    "player_state", "player_state_name", "in_air", "near_wall",
    "floor_nx", "floor_ny", "wall_nx", "wall_ny", "jump_timer", "jumped",
    "jump_callable", "jump_events", "dead", "complete", "gold_collected",
    "gold_bonus_ticks", "facing", "rotation_deg", "animation",
    "animation_frame", "animation_playing", "previous_animation_frame",
    "run_animation_frame", "run_animation_remainder", "render_mode",
    "sprite_x", "sprite_y", "sprite_visible", "visual_terminal",
)
_PLAYER_DUMP_STATE_NAMES = (
    "STANDING", "RUNNING", "SKIDDING", "JUMPING", "FALLING", "WALLSLIDING",
    "RAGDOLL", "CELEBRATING",
)


cdef tuple _player_dump_tuple(const nv14_player_dump_row *row):
    cdef const nv14_player_snapshot *p = &row.player
    cdef const nv14_visual_snapshot *v = &row.visual
    return (
        row.step.frame_before, row.step.frame_after,
        row.input.left, row.input.right, row.input.jump, row.input.jump_trigger,
        p.pos.x, p.pos.y, p.pos.x - p.oldpos.x, p.pos.y - p.oldpos.y,
        p.oldpos.x, p.oldpos.y, p.state,
        _PLAYER_DUMP_STATE_NAMES[p.state] if 0 <= p.state <= 7 else "UNKNOWN",
        p.in_air, p.near_wall, p.floor_n.x, p.floor_n.y, p.wall_n.x, p.wall_n.y,
        p.jump_timer, row.step.jumped, row.step.jump_callable, p.jump_events,
        row.step.dead, row.step.level_complete, row.gold_bonus_ticks // 80,
        row.gold_bonus_ticks, v.facing, v.rotation_deg,
        nv14_visual_animation_name(v.animation).decode("ascii"),
        v.current_frame if v.current_frame else None, v.playing,
        v.previous_frame if v.previous_frame else None,
        v.run_frame if v.run_frame else None, v.run_remainder,
        nv14_visual_render_name(v.render_mode).decode("ascii"),
        v.x, v.y, v.visible, v.terminal,
    )


cdef void _visual_store_u32(unsigned char *target, uint32_t value) noexcept nogil:
    cdef int index
    for index in range(4):
        target[index] = <unsigned char>(value >> (index * 8))


cdef void _visual_store_double(unsigned char *target, double value) noexcept nogil:
    cdef uint64_t bits
    cdef int index
    memcpy(&bits, &value, sizeof(double))
    for index in range(8):
        target[index] = <unsigned char>(bits >> (index * 8))


cdef void _visual_pack_row(unsigned char *target, const nv14_player_dump_row *row) noexcept nogil:
    # Stable little-endian 64-byte record; no native struct padding is exposed.
    cdef const nv14_visual_snapshot *v = &row.visual
    _visual_store_double(target, v.x)
    _visual_store_double(target + 8, v.y)
    _visual_store_double(target + 16, v.rotation_deg)
    _visual_store_double(target + 24, v.run_remainder)
    _visual_store_u32(target + 32, <uint32_t>v.facing)
    _visual_store_u32(target + 36, <uint32_t>v.animation)
    _visual_store_u32(target + 40, <uint32_t>v.current_frame)
    _visual_store_u32(target + 44, <uint32_t>v.previous_frame)
    _visual_store_u32(target + 48, <uint32_t>v.run_frame)
    _visual_store_u32(target + 52, <uint32_t>v.render_mode)
    target[56] = v.playing
    target[57] = v.visible
    target[58] = v.terminal
    target[59] = <unsigned char>row.step.dead
    target[60] = <unsigned char>row.step.level_complete
    target[61] = target[62] = target[63] = 0


cdef extern from "nv14_scene.h":
    cdef unsigned int NV14_SCENE_ABI_VERSION
    ctypedef struct nv14_scene_object:
        size_t id
        uint32_t state_index
        int kind
        nv14_object_descriptor descriptor
        nv14_vec2 position
        nv14_vec2 base_position
        double radius
        int active, visible, updating, thinking, grid_active
        int mode, asleep, moving, is_open, is_locked, is_trap
        int trigger_active, horizontal, chasing, direction_index, weapon_type
        int rocket_visible, crosshair_visible, beam_visible, shot_visible
        nv14_vec2 previous_position, direction, door_position, rocket_position
        nv14_vec2 goal, view, target, aim, vector, shot_target, beam_end
        double rocket_rotation_deg, speed, shot_timer, laser_length
        int64_t fire_delay_timer, weapon_timer, shot_index, maximum_shot_index

    size_t nv14_scene_object_count(const nv14_state *state) noexcept nogil
    const char *nv14_scene_kind_name(int kind) noexcept nogil
    nv14_status nv14_scene_object_at(
        const nv14_state *state, size_t object_index, nv14_scene_object *out,
    ) noexcept nogil


cdef dict _scene_object_dict(const nv14_scene_object *o):
    cdef uint32_t index
    return {
        "id": o.id, "load_index": o.descriptor.load_index,
        "state_index": o.state_index,
        "kind": nv14_scene_kind_name(o.kind).decode("ascii"),
        "type": o.descriptor.object_type,
        "parameters": [o.descriptor.parameters[index]
                       for index in range(o.descriptor.parameter_count)],
        "x": o.position.x, "y": o.position.y,
        "base_x": o.base_position.x, "base_y": o.base_position.y,
        "radius": o.radius, "active": bool(o.active), "visible": bool(o.visible),
        "updating": bool(o.updating), "thinking": bool(o.thinking),
        "grid_active": bool(o.grid_active), "mode": o.mode,
        "asleep": bool(o.asleep), "moving": bool(o.moving),
        "is_open": bool(o.is_open), "is_locked": bool(o.is_locked),
        "is_trap": bool(o.is_trap), "trigger_active": bool(o.trigger_active),
        "horizontal": bool(o.horizontal), "chasing": bool(o.chasing),
        "direction_index": o.direction_index, "weapon_type": o.weapon_type,
        "old_x": o.previous_position.x, "old_y": o.previous_position.y,
        "direction": (o.direction.x, o.direction.y),
        "door_x": o.door_position.x, "door_y": o.door_position.y,
        "rocket_x": o.rocket_position.x, "rocket_y": o.rocket_position.y,
        "rocket_direction": (o.direction.x, o.direction.y),
        "rocket_rotation_deg": o.rocket_rotation_deg,
        "rocket_visible": bool(o.rocket_visible),
        "crosshair_visible": bool(o.crosshair_visible),
        "goal": (o.goal.x, o.goal.y), "view": (o.view.x, o.view.y),
        "target": (o.target.x, o.target.y), "aim": (o.aim.x, o.aim.y),
        "vector": (o.vector.x, o.vector.y),
        "shot_target": (o.shot_target.x, o.shot_target.y),
        "beam_start": (o.position.x, o.position.y),
        "beam_end": (o.beam_end.x, o.beam_end.y),
        "beam_visible": bool(o.beam_visible), "shot_visible": bool(o.shot_visible),
        "speed": o.speed, "shot_timer": o.shot_timer,
        "laser_length": o.laser_length, "fire_delay_timer": o.fire_delay_timer,
        "weapon_timer": o.weapon_timer, "shot_index": o.shot_index,
        "maximum_shot_index": o.maximum_shot_index,
    }


cdef class NativeLevel:
    """Owned immutable handle to a level fully supported by the C core."""

    cdef nv14_level *_handle
    cdef bytes _encoded_level
    cdef bint _simulate_enemies

    def __cinit__(self):
        self._handle = NULL

    def __dealloc__(self):
        if self._handle != NULL:
            nv14_level_release(self._handle)
            self._handle = NULL

    @property
    def backend(self):
        return "native-core"

    @property
    def level_string(self):
        return self._encoded_level.decode("utf-8")

    @property
    def simulate_enemies(self):
        return bool(self._simulate_enemies)

    @property
    def capabilities(self):
        return nv14_level_capabilities(self._handle)

    @property
    def unsupported_object_mask(self):
        return nv14_level_unsupported_object_mask(self._handle)

    @property
    def object_count(self):
        return nv14_level_object_count(self._handle)

    @property
    def gold_count(self):
        return nv14_level_gold_count(self._handle)

    @property
    def mine_count(self):
        return nv14_level_mine_count(self._handle)

    @property
    def exit_count(self):
        return nv14_level_exit_count(self._handle)

    def object_descriptors(self):
        cdef size_t count = nv14_level_object_count(self._handle)
        cdef size_t index
        cdef size_t parameter_index
        cdef nv14_object_descriptor descriptor
        cdef nv14_status status
        result = []
        parameters = None
        for index in range(count):
            status = nv14_level_object_descriptor_at(
                self._handle,
                index,
                &descriptor,
            )
            if status != NV14_STATUS_OK:
                _raise_status(status, "read native object descriptor")
            if descriptor.parameter_count > 10:
                raise RuntimeError(
                    "native object descriptor exceeds the wrapper ABI capacity"
                )
            parameters = []
            for parameter_index in range(descriptor.parameter_count):
                parameters.append(descriptor.parameters[parameter_index])
            result.append(
                {
                    "object_type": descriptor.object_type,
                    "load_index": descriptor.load_index,
                    "parameters": tuple(parameters),
                }
            )
        return tuple(result)

    def initial_state(
        self, *, track_visuals=False, visual_timeline_frames=3,
        visual_auto_draw=True, celebration_variant=0,
    ):
        cdef nv14_error error
        cdef nv14_state *state_handle
        memset(&error, 0, sizeof(nv14_error))
        state_handle = nv14_state_create(self._handle, &error)
        if state_handle == NULL:
            _raise_create_error(&error, "create native simulation state")
        state = NativeState._from_handle(self, state_handle)
        if track_visuals:
            state.enable_visuals(
                timeline_frames=visual_timeline_frames,
                auto_draw=visual_auto_draw,
                celebration_variant=celebration_variant,
            )
        return state

    def simulate(
        self, frames, *, stop_on_dead=True, stop_on_complete=False,
        track_visuals=False, visual_timeline_frames=3, visual_auto_draw=True,
        celebration_variant=0,
    ):
        state = self.initial_state(
            track_visuals=track_visuals,
            visual_timeline_frames=visual_timeline_frames,
            visual_auto_draw=visual_auto_draw,
            celebration_variant=celebration_variant,
        )
        return state.step_many(
            frames,
            stop_on_dead=stop_on_dead,
            stop_on_complete=stop_on_complete,
        )

    def __reduce__(self):
        return (
            _rebuild_native_level,
            (self.level_string, bool(self._simulate_enemies)),
        )


cdef class NativeState:
    """Owned mutable state used by the native fixed-input batch API."""

    cdef nv14_state *_handle
    cdef NativeLevel _level

    def __cinit__(self):
        self._handle = NULL

    @staticmethod
    cdef NativeState _from_handle(NativeLevel level, nv14_state *handle):
        cdef NativeState result
        try:
            result = NativeState.__new__(NativeState)
            result._level = level
        except BaseException:
            nv14_state_destroy(handle)
            raise
        result._handle = handle
        return result

    def __dealloc__(self):
        if self._handle != NULL:
            nv14_state_destroy(self._handle)
            self._handle = NULL

    @property
    def backend(self):
        return "native-core"

    @property
    def level(self):
        return self._level

    @property
    def frame(self):
        return nv14_state_frame(self._handle)

    @property
    def level_complete(self):
        return bool(nv14_state_level_complete(self._handle))

    def clone(self):
        cdef nv14_error error
        cdef nv14_state *state_handle
        memset(&error, 0, sizeof(nv14_error))
        state_handle = nv14_state_clone(self._handle, &error)
        if state_handle == NULL:
            _raise_create_error(&error, "clone native simulation state")
        return NativeState._from_handle(self._level, state_handle)

    def player_snapshot(self):
        cdef nv14_player_snapshot player
        cdef nv14_status status = nv14_state_get_player(self._handle, &player)
        if status != NV14_STATUS_OK:
            _raise_status(status, "read native player state")
        return _player_dict(&player)

    @property
    def visuals_enabled(self):
        return bool(nv14_state_visuals_enabled(self._handle))

    def enable_visuals(self, *, timeline_frames=3, auto_draw=True, celebration_variant=0):
        """Opt in before the first tick; animation never affects gameplay."""
        cdef uint32_t native_frames = _visual_frame_count(timeline_frames)
        cdef int variant
        cdef nv14_status status
        celebration_variant = _operator.index(celebration_variant)
        if celebration_variant < 0 or celebration_variant > 9:
            raise ValueError("celebration_variant must be 0 (unresolved) or 1..9")
        variant = celebration_variant
        status = nv14_state_enable_visuals(
            self._handle, native_frames, bool(auto_draw), variant,
        )
        if status == NV14_STATUS_INVALID_ARGUMENT:
            raise ValueError("visual tracking must be enabled once on a fresh, unstepped state")
        if status != NV14_STATUS_OK:
            _raise_status(status, "enable native visual tracking")

    def disable_visuals(self):
        cdef nv14_status status = nv14_state_disable_visuals(self._handle)
        if status != NV14_STATUS_OK:
            _raise_status(status, "disable native visual tracking")

    def visual_snapshot(self):
        """Return animation metadata, or None when tracking is disabled.

        SWF frame numbers are 1-based. A None frame marks an unresolved
        random celebration or a ragdoll whose limbs are not simulated.
        """
        cdef nv14_visual_snapshot visual
        cdef nv14_status status
        if not nv14_state_visuals_enabled(self._handle):
            return None
        status = nv14_state_get_visual(self._handle, &visual)
        if status != NV14_STATUS_OK:
            _raise_status(status, "read native visual state")
        return {
            "x": visual.x,
            "y": visual.y,
            "facing": visual.facing,
            "rotation_deg": visual.rotation_deg,
            "animation": nv14_visual_animation_name(visual.animation).decode("ascii"),
            "frame": visual.current_frame if visual.current_frame else None,
            "previous_frame": visual.previous_frame if visual.previous_frame else None,
            "playing": bool(visual.playing),
            "run_frame": visual.run_frame if visual.run_frame else None,
            "run_remainder": visual.run_remainder,
            "render_mode": nv14_visual_render_name(visual.render_mode).decode("ascii"),
            "visible": bool(visual.visible),
            "terminal": bool(visual.terminal),
        }

    def advance_visual_timeline(self, frames=1):
        """Advance only the MovieClip clock, for a supplied render schedule."""
        cdef uint32_t count = _visual_frame_count(frames)
        cdef nv14_status status = nv14_state_advance_visual_timeline(self._handle, count)
        if status != NV14_STATUS_OK:
            _raise_status(status, "advance native visual timeline")
        return self.visual_snapshot()

    def draw_visual(self):
        """Apply Draw_Normal/Render without a physics tick or timeline advance."""
        cdef nv14_status status = nv14_state_draw_visual(self._handle)
        if status != NV14_STATUS_OK:
            _raise_status(status, "draw native visual state")
        return self.visual_snapshot()

    def static_state(self):
        return {
            "collected_gold_mask": _mask_as_int(
                self._handle,
                NV14_MASK_COLLECTED_GOLD,
            ),
            "exploded_mine_mask": _mask_as_int(
                self._handle,
                NV14_MASK_EXPLODED_MINE,
            ),
            "open_exit_mask": _mask_as_int(
                self._handle,
                NV14_MASK_OPEN_EXIT,
            ),
            "level_complete": bool(nv14_state_level_complete(self._handle)),
            "gold_bonus_ticks": nv14_state_gold_bonus_ticks(self._handle),
            "completed_exit_index": nv14_state_completed_exit_index(self._handle),
        }

    def snapshot(self):
        result = {
            "backend": "native-core",
            "frame": nv14_state_frame(self._handle),
            "player": self.player_snapshot(),
            "static_state": self.static_state(),
        }
        if nv14_state_visuals_enabled(self._handle):
            result["visual"] = self.visual_snapshot()
        return result

    def door_control_masks(self):
        """Return permanent locked-door/trapdoor bits by serialized load id.

        This additive query deliberately leaves the existing snapshot ABI
        unchanged. Endpoint search uses it to honour Local's exact interaction
        identities without a second simulation in the Python emulator.
        """
        cdef size_t index
        cdef size_t count = nv14_level_object_count(self._level._handle)
        cdef nv14_object_descriptor descriptor
        cdef nv14_status status
        cdef int locked_open
        cdef int trap_triggered
        cdef object locked_mask = 0
        cdef object trap_mask = 0
        for index in range(count):
            status = nv14_level_object_descriptor_at(
                self._level._handle, index, &descriptor
            )
            if status != NV14_STATUS_OK:
                _raise_status(status, "read native door descriptor")
            if descriptor.object_type != 9:
                continue
            locked_open = 0
            trap_triggered = 0
            status = nv14_objects_basic_door_interactions(
                self._handle, descriptor.load_index,
                &locked_open, &trap_triggered,
            )
            if status != NV14_STATUS_OK:
                _raise_status(status, "read native permanent door interactions")
            if locked_open:
                locked_mask |= (<object>1) << descriptor.load_index
            if trap_triggered:
                trap_mask |= (<object>1) << descriptor.load_index
        return locked_mask, trap_mask

    def scene_snapshot(self, *, include_object_visuals=False):
        """Copy the current scene for optional rendering, without advancing it.

        ``visual`` is None unless player animation was explicitly enabled.
        Object ids are stable native indices; load_index identifies the input
        descriptor (an exit has separate switch/door ids). Enemies omitted by
        simulate_enemies=False are absent here. This is post-step state, not
        an event log: gauss flashes, particles and historic cosmetic timelines
        are not reconstructed. Calling this query never changes state keys.
        ``include_object_visuals=True`` adds presentation-only query fields,
        including the existing door timer used to detect interrupted tweens.
        """
        cdef size_t index
        cdef size_t count = nv14_scene_object_count(self._handle)
        cdef nv14_scene_object native_object
        cdef nv14_basic_scene_snapshot basic_object
        cdef nv14_status status
        if not isinstance(include_object_visuals, bool):
            raise ValueError("include_object_visuals must be a boolean")
        objects = []
        for index in range(count):
            status = nv14_scene_object_at(self._handle, index, &native_object)
            if status != NV14_STATUS_OK:
                _raise_status(status, "read native scene object")
            obj = _scene_object_dict(&native_object)
            if obj["kind"] == "thwomp" or (include_object_visuals and obj["kind"] == "testdoor"):
                status = nv14_objects_basic_scene_at(
                    self._handle, index, &basic_object)
                if status != NV14_STATUS_OK:
                    _raise_status(status, "read native object visual query")
                if obj["kind"] == "thwomp":
                    obj["attacking"] = bool(basic_object.attacking)
                else:
                    obj["door_timer"] = basic_object.door_timer
            objects.append(obj)
        return {
            "backend": "native-core",
            "frame": nv14_state_frame(self._handle),
            "player": self.player_snapshot(),
            "visual": self.visual_snapshot(),
            "static_state": self.static_state(),
            "simulate_enemies": bool(self._level._simulate_enemies),
            "objects": objects,
        }

    def step(self, *args):
        """Advance once from an input object or 3/4 individual input values."""
        cdef nv14_input input_frame
        cdef nv14_step_result result
        cdef nv14_status status
        if len(args) == 1:
            frame = args[0]
        elif len(args) in (3, 4):
            frame = args
        else:
            raise TypeError(
                "step expects one InputFrame-like object or "
                "left, right, jump[, jump_trigger]"
            )
        _fill_input(frame, &input_frame)
        memset(&result, 0, sizeof(nv14_step_result))
        with nogil:
            status = nv14_state_step(self._handle, input_frame, &result)
        if status != NV14_STATUS_OK:
            _raise_status(status, "step native simulation state")
        if result.unsupported:
            raise NotImplementedError("native state encountered an unsupported object")
        return _step_result_dict(&result)

    def step_many(self, frames, *, stop_on_dead=True, stop_on_complete=False):
        cdef tuple materialized = tuple(frames)
        cdef Py_ssize_t count = len(materialized)
        cdef Py_ssize_t index
        cdef nv14_input *inputs = NULL
        cdef size_t consumed = 0
        cdef nv14_step_result last_result
        cdef nv14_status status
        cdef int native_stop_on_dead = 1 if stop_on_dead else 0
        cdef int native_stop_on_complete = 1 if stop_on_complete else 0
        if count > 0:
            if <size_t>count > (<size_t>-1) // sizeof(nv14_input):
                raise OverflowError("native input batch is too large")
            inputs = <nv14_input *>PyMem_Malloc(count * sizeof(nv14_input))
            if inputs == NULL:
                raise MemoryError("unable to allocate native input batch")
        try:
            for index in range(count):
                _fill_input(materialized[index], &inputs[index])
            memset(&last_result, 0, sizeof(nv14_step_result))
            with nogil:
                status = nv14_state_step_many(
                    self._handle,
                    inputs,
                    <size_t>count,
                    native_stop_on_dead,
                    native_stop_on_complete,
                    &consumed,
                    &last_result,
                )
            if status != NV14_STATUS_OK:
                _raise_status(status, "step native simulation batch")
            if last_result.unsupported:
                raise NotImplementedError(
                    "native state encountered an unsupported object"
                )
            return {
                "consumed": consumed,
                "last_step": (
                    None if consumed == 0 else _step_result_dict(&last_result)
                ),
                "state": self.snapshot(),
            }
        finally:
            if inputs != NULL:
                PyMem_Free(inputs)

    def capture_player_frames(self, frames):
        """Capture a bounded chunk in C; return tuples in PLAYER_DUMP_COLUMNS order.

        Tracking must already be enabled. Includes the first terminal frame;
        later inputs are not executed. Calls can be repeated on the same state
        to stream a long replay without losing jump/animation history.
        """
        cdef tuple materialized = tuple(frames)
        cdef size_t count = len(materialized)
        cdef size_t index
        cdef size_t written = 0
        cdef nv14_input *inputs = NULL
        cdef nv14_player_dump_row *rows = NULL
        cdef nv14_status status
        if not nv14_state_visuals_enabled(self._handle):
            raise ValueError("player capture requires track_visuals=True")
        if count == 0:
            return []
        if count > (<size_t>-1) // sizeof(nv14_player_dump_row):
            raise OverflowError("native player capture chunk is too large")
        try:
            inputs = <nv14_input *>PyMem_Malloc(count * sizeof(nv14_input))
            rows = <nv14_player_dump_row *>PyMem_Malloc(count * sizeof(nv14_player_dump_row))
            if inputs == NULL or rows == NULL:
                raise MemoryError("unable to allocate native player capture chunk")
            for index in range(count):
                _fill_input(materialized[index], &inputs[index])
            with nogil:
                status = nv14_player_dump_capture(
                    self._handle, inputs, count, rows, count, &written,
                )
            if status != NV14_STATUS_OK:
                _raise_status(status, "capture native player frames")
            return [_player_dump_tuple(&rows[index]) for index in range(written)]
        finally:
            PyMem_Free(inputs)
            PyMem_Free(rows)

    def capture_gold_visual_frames(self, frames):
        """Return (pose bytes, [(chunk-local tick, gold index), ...]).

        Events are exact, sorted, 1-based and include terminal-tick pickups.
        The caller may concatenate chunks without duplicating earlier pickups.
        """
        return self.capture_visual_frames(frames, _collect_gold=True)

    def capture_visual_frames(self, frames, *, bint _collect_gold=False):
        """Capture compact 64-byte little-endian visual records in native code.

        The layout is ``<4d6i5B3x``: x/y/rotation/run remainder, facing/
        animation/frame/previous frame/run frame/render mode, playing/visible/
        terminal/dead/complete. Includes the first terminal tick and preserves
        explicit jump triggers. Tracking must already be enabled.
        """
        cdef tuple materialized = tuple(frames)
        cdef size_t count = len(materialized)
        cdef size_t index
        cdef size_t written = 0
        cdef nv14_input *inputs = NULL
        cdef nv14_player_dump_row *rows = NULL
        cdef unsigned char *packed = NULL
        cdef uint64_t *gold_ticks = NULL
        cdef uint64_t *gold_before = NULL
        cdef size_t gold_count = nv14_level_gold_count(self._level._handle)
        cdef nv14_status status
        if not nv14_state_visuals_enabled(self._handle):
            raise ValueError("visual capture requires track_visuals=True")
        if count == 0:
            return (b"", []) if _collect_gold else b""
        if count > (<size_t>-1) // sizeof(nv14_player_dump_row):
            raise OverflowError("native visual capture chunk is too large")
        try:
            inputs = <nv14_input *>PyMem_Malloc(count * sizeof(nv14_input))
            rows = <nv14_player_dump_row *>PyMem_Malloc(count * sizeof(nv14_player_dump_row))
            packed = <unsigned char *>PyMem_Malloc(count * 64)
            if inputs == NULL or rows == NULL or packed == NULL:
                raise MemoryError("unable to allocate native visual capture chunk")
            if _collect_gold:
                gold_ticks = <uint64_t *>PyMem_Malloc((gold_count + 1) * sizeof(uint64_t))
                gold_before = <uint64_t *>PyMem_Malloc(((gold_count + 63) // 64 + 1) * sizeof(uint64_t))
                if gold_ticks == NULL or gold_before == NULL:
                    raise MemoryError("unable to allocate native gold capture chunk")
            for index in range(count):
                _fill_input(materialized[index], &inputs[index])
            with nogil:
                if _collect_gold:
                    status = nv14_player_dump_capture_gold(
                        self._handle, inputs, count, rows, count, &written,
                        gold_ticks, gold_count, gold_before,
                    )
                else:
                    status = nv14_player_dump_capture(
                        self._handle, inputs, count, rows, count, &written,
                    )
                if status == NV14_STATUS_OK:
                    for index in range(written):
                        _visual_pack_row(packed + index * 64, &rows[index])
            if status != NV14_STATUS_OK:
                _raise_status(status, "capture native visual frames")
            if _collect_gold:
                return (bytes((<char *>packed)[:written * 64]),
                        sorted((gold_ticks[index], index) for index in range(gold_count)
                               if gold_ticks[index]))
            return bytes((<char *>packed)[:written * 64])
        finally:
            PyMem_Free(inputs)
            PyMem_Free(rows)
            PyMem_Free(packed)
            PyMem_Free(gold_ticks)
            PyMem_Free(gold_before)

    def state_key(self, *, precision=None):
        """Return an exact key scoped to this state's immutable level."""
        cdef int native_precision
        if precision is not None:
            raise NotImplementedError(
                "rounded native state keys are not implemented"
            )
        native_precision = -1
        cdef size_t key_size = nv14_state_key_size(self._handle, native_precision)
        cdef unsigned char *buffer = NULL
        cdef size_t written = 0
        cdef nv14_status status
        if key_size == 0:
            raise RuntimeError("native core returned an invalid empty state key")
        buffer = <unsigned char *>PyMem_Malloc(key_size)
        if buffer == NULL:
            raise MemoryError("unable to allocate native state-key buffer")
        try:
            status = nv14_state_write_key(
                self._handle,
                native_precision,
                buffer,
                key_size,
                &written,
            )
            if status != NV14_STATUS_OK:
                _raise_status(status, "write native state key")
            return bytes((<char *>buffer)[:written])
        finally:
            PyMem_Free(buffer)


def parse_level_string(
    str level_string,
    *,
    bint strict_shapes=True,
    bint simulate_enemies=False,
):
    """Return a native level or raise ``NotImplementedError`` if ineligible."""
    cdef bytes encoded = level_string.encode("utf-8")
    cdef nv14_error error
    cdef nv14_level *level_handle
    cdef uint32_t capabilities
    cdef uint32_t unsupported_mask
    cdef NativeLevel result
    cdef const char *level_bytes = <const char *>encoded
    cdef size_t level_length = <size_t>len(encoded)
    cdef int native_simulate_enemies = 1 if simulate_enemies else 0
    memset(&error, 0, sizeof(nv14_error))
    with nogil:
        level_handle = nv14_level_create(
            level_bytes,
            level_length,
            native_simulate_enemies,
            &error,
        )
    if level_handle == NULL:
        _raise_create_error(&error, "parse native level")

    capabilities = nv14_level_capabilities(level_handle)
    unsupported_mask = nv14_level_unsupported_object_mask(level_handle)
    if unsupported_mask != 0 or not (capabilities & NV14_CAP_COMPLETE_STEP):
        nv14_level_release(level_handle)
        raise NotImplementedError(
            "level is outside the native core's complete-step capability "
            f"(capabilities=0x{capabilities:x}, "
            f"unsupported_object_mask=0x{unsupported_mask:x})"
        )

    try:
        result = NativeLevel.__new__(NativeLevel)
        # Transfer ownership only after all Python-reference assignments have
        # succeeded, so an allocation failure cannot leak or double-release.
        result._encoded_level = encoded
        result._simulate_enemies = simulate_enemies
    except BaseException:
        nv14_level_release(level_handle)
        raise
    result._handle = level_handle
    return result


def _rebuild_native_level(str level_string, bint simulate_enemies):
    """Pickle reconstruction helper kept at extension-module scope."""
    return parse_level_string(
        level_string,
        simulate_enemies=simulate_enemies,
    )


def simulate_batch(
    str level_string,
    frames,
    *,
    bint simulate_enemies=False,
    bint stop_on_dead=True,
    bint stop_on_complete=False,
    bint track_visuals=False,
    visual_timeline_frames=3,
    bint visual_auto_draw=True,
    celebration_variant=0,
):
    """Parse and simulate one eligible fixed-input batch entirely in C."""
    level = parse_level_string(
        level_string,
        simulate_enemies=simulate_enemies,
    )
    return level.simulate(
        frames,
        stop_on_dead=stop_on_dead,
        stop_on_complete=stop_on_complete,
        track_visuals=track_visuals,
        visual_timeline_frames=visual_timeline_frames,
        visual_auto_draw=visual_auto_draw,
        celebration_variant=celebration_variant,
    )


def backend_info():
    return {
        "wrapper_api": 1,
        "core_abi": NV14_CORE_ABI_VERSION,
        "visual_abi": NV14_VISUAL_ABI_VERSION,
        "player_dump_abi": NV14_PLAYER_DUMP_ABI_VERSION,
        "scene_abi": NV14_SCENE_ABI_VERSION,
        "object_visual_queries": True,
        "optional_visual_tracker": True,
        "compact_visual_capture": 1,
        # API 4 adds circular arrival geometry to the compiled endpoint plan.
        # The altered struct and constructor require a native rebuild.
        "population_endpoint_api": 9,
        "implementation": "cython-unified-native",
        "strict_fp": bool(nv14_wrapper_strict_fp()),
        "complete_step_capability": NV14_CAP_COMPLETE_STEP,
        "complete_enemy_engine": True,
        "native_object_type_mask": (1 << 13) - 1,
        "native_tile_id_count": 34,
    }


cdef extern from "nv14_search.h":
    cdef unsigned int NV14_SEARCH_ABI_VERSION

    ctypedef enum nv14_search_status:
        NV14_SEARCH_OK
        NV14_SEARCH_INVALID_ARGUMENT
        NV14_SEARCH_OUT_OF_MEMORY
        NV14_SEARCH_CORE_ERROR
        NV14_SEARCH_CANCELLED

    ctypedef enum nv14_search_objective:
        NV14_SEARCH_MAX_X
        NV14_SEARCH_MIN_X
        NV14_SEARCH_MAX_Y
        NV14_SEARCH_MIN_Y
        NV14_SEARCH_MIN_DISTANCE
        NV14_SEARCH_TRACE_DISTANCE
        NV14_SEARCH_CONSTANT

    ctypedef enum nv14_search_interaction_kind:
        NV14_SEARCH_INTERACTION_GOLD
        NV14_SEARCH_INTERACTION_EXIT_SWITCH
        NV14_SEARCH_INTERACTION_LOCKED_DOOR
        NV14_SEARCH_INTERACTION_TRAPDOOR

    ctypedef struct nv14_search_trace_target:
        double x
        double y
        double vx
        double vy
        int32_t player_state
        int8_t wall_x
        int8_t floor_x
        int8_t floor_y
        uint8_t in_air
        uint8_t near_wall
        uint8_t previous_jump_held
        double position_weight
        double velocity_weight
        double contact_mismatch_penalty
        double in_air_mismatch_penalty
        double near_wall_mismatch_penalty
        double gold_bit_penalty
        double mine_bit_penalty
        double exit_bit_penalty
        double locked_door_bit_penalty
        double trapdoor_bit_penalty
        const uint64_t *collected_gold
        size_t collected_gold_word_count
        const uint64_t *exploded_mine
        size_t exploded_mine_word_count
        const uint64_t *open_exit
        size_t open_exit_word_count
        const uint64_t *opened_locked_door
        size_t opened_locked_door_word_count
        const uint64_t *triggered_trapdoor
        size_t triggered_trapdoor_word_count

    ctypedef struct nv14_search_target:
        double x
        double y

    ctypedef struct nv14_search_interaction_atom:
        uint8_t kind
        size_t index

    ctypedef struct nv14_search_interaction_group:
        size_t first_atom
        size_t atom_count

    ctypedef int (*nv14_search_cancel_fn)(void *userdata) noexcept nogil

    ctypedef struct nv14_search_spec:
        uint32_t abi_version
        uint32_t struct_size
        const nv14_input *replay
        size_t replay_count
        size_t target_frame
        const size_t *mutable_frames
        size_t mutable_count
        const size_t *choices_begin
        const nv14_input *choices
        size_t choice_count
        nv14_search_objective objective
        const nv14_search_target *targets
        size_t target_count
        const nv14_search_trace_target *trace_target
        uint8_t has_x_window
        uint8_t has_y_window
        uint8_t has_vx_window
        uint8_t has_vy_window
        uint8_t prune_inactive_jump
        uint8_t physics_prune
        uint8_t skip_unchanged_final_step
        uint8_t require_all_constraints
        uint8_t required_jump_any
        uint8_t tie_break_low_edit_lex
        double x_minimum
        double x_maximum
        double y_minimum
        double y_maximum
        double vx_minimum
        double vx_maximum
        double vy_minimum
        double vy_maximum
        const nv14_search_interaction_atom *required_atoms
        size_t required_atom_count
        const nv14_search_interaction_group *required_groups
        size_t required_group_count
        const nv14_search_interaction_atom *avoided_atoms
        size_t avoided_atom_count
        const nv14_search_interaction_group *avoided_groups
        size_t avoided_group_count
        const uint8_t *incumbent_missing_requirements
        const uint8_t *incumbent_violated_avoidances
        const size_t *required_jump_frames
        size_t required_jump_count
        const uint8_t *incumbent_missing_jumps
        const size_t *ignored_jump_frames
        size_t ignored_jump_count
        uint64_t minimum_jump_events
        double incumbent_score
        uint8_t incumbent_feasible
        uint64_t max_simulated_ticks
        const nv14_state *prefix_state
        size_t prefix_frame
        nv14_search_cancel_fn cancel
        void *cancel_userdata
        uint64_t cancel_poll_interval
        size_t beam_width
        double beam_edit_penalty
        uint8_t beam_adaptive_inputs

    ctypedef struct nv14_search_stats:
        uint64_t visited_nodes
        uint64_t evaluated_leaves
        uint64_t simulated_ticks
        uint64_t cloned_states
        uint64_t inactive_jump_prunes
        uint64_t missed_jump_prunes
        uint64_t dead_prunes
        uint64_t deduplicated_prunes
        uint64_t physics_prunes
        uint64_t avoided_interaction_prunes
        uint64_t beam_width_prunes

    ctypedef struct nv14_search_result:
        uint8_t improved
        uint8_t feasible
        uint8_t budget_exhausted
        double score
        nv14_input *best_inputs
        size_t best_input_count
        uint8_t *missing_requirements
        size_t missing_requirement_count
        uint8_t *violated_avoidances
        size_t violated_avoidance_count
        uint8_t *missing_jumps
        size_t missing_jump_count
        nv14_player_snapshot player
        uint8_t has_player_snapshot
        nv14_search_stats stats

    ctypedef struct nv14_pattern_span:
        size_t start_frame
        size_t length

    ctypedef struct nv14_pattern_search_spec:
        uint32_t abi_version
        uint32_t struct_size
        const nv14_input *replay
        size_t replay_count
        size_t target_frame
        size_t range_start
        size_t range_end
        const nv14_input *inactive_inputs
        const nv14_input *active_inputs
        size_t pattern_input_count
        nv14_search_objective objective
        const nv14_search_target *targets
        size_t target_count
        uint8_t has_x_window
        uint8_t has_y_window
        double x_minimum
        double x_maximum
        double y_minimum
        double y_maximum
        size_t run_count_min
        size_t run_count_max
        size_t run_length_min
        const size_t *start_max_lengths
        size_t start_max_length_count
        size_t minimum_gap
        const size_t *fixed_starts
        size_t fixed_start_count
        uint32_t required_start_event_mask
        size_t top_results
        size_t shard_index
        size_t shard_count
        const nv14_state *prefix_state
        size_t prefix_frame
        nv14_search_cancel_fn cancel
        void *cancel_userdata
        uint64_t cancel_poll_interval

    ctypedef struct nv14_pattern_search_stats:
        uint64_t attempted_starts
        uint64_t successful_starts
        uint64_t evaluated_candidates
        uint64_t deduplicated_branches
        uint64_t simulated_ticks
        uint64_t cloned_states

    ctypedef struct nv14_pattern_search_candidate:
        double score
        nv14_pattern_span *spans
        size_t span_count
        nv14_player_snapshot player

    ctypedef struct nv14_pattern_search_result:
        nv14_pattern_search_candidate *candidates
        size_t candidate_count
        nv14_pattern_search_stats stats

    int nv14_search_result_init(
        nv14_search_result *result,
        size_t caller_size,
    ) noexcept nogil
    nv14_search_status nv14_search_run(
        const nv14_level *level,
        const nv14_search_spec *spec,
        nv14_search_result *result_out,
        nv14_error *error_out,
    ) noexcept nogil
    void nv14_search_result_destroy(nv14_search_result *result) noexcept nogil
    int nv14_pattern_search_result_init(
        nv14_pattern_search_result *result,
        size_t caller_size,
    ) noexcept nogil
    nv14_search_status nv14_pattern_search_run(
        const nv14_level *level,
        const nv14_pattern_search_spec *spec,
        nv14_pattern_search_result *result_out,
        nv14_error *error_out,
    ) noexcept nogil
    void nv14_pattern_search_result_destroy(
        nv14_pattern_search_result *result,
    ) noexcept nogil


cdef extern from "nv14_auto.h":
    cdef unsigned int NV14_REPLAY_TRACE_ABI_VERSION
    cdef unsigned int NV14_REPLAY_ANALYSIS_ABI_VERSION

    ctypedef enum nv14_replay_trace_status:
        NV14_REPLAY_TRACE_OK
        NV14_REPLAY_TRACE_INVALID_ARGUMENT
        NV14_REPLAY_TRACE_OUT_OF_MEMORY
        NV14_REPLAY_TRACE_CORE_ERROR

    ctypedef struct nv14_replay_trace_point:
        uint64_t tick
        double x
        double y
        double vx
        double vy
        uint64_t jump_events
        uint64_t gold_bonus_ticks
        int32_t player_state
        int8_t wall_x
        int8_t floor_x
        int8_t floor_y
        uint8_t in_air
        uint8_t near_wall
        uint8_t previous_jump_held
        uint8_t complete
        uint8_t dead

    ctypedef struct nv14_replay_gold_event:
        size_t gold_index
        uint64_t tick

    ctypedef struct nv14_replay_tick_window:
        uint64_t start_tick
        uint64_t end_tick

    ctypedef struct nv14_replay_route_event:
        size_t index
        uint64_t tick
        uint8_t kind

    ctypedef struct nv14_replay_trace_result:
        uint8_t populated
        uint8_t unsupported
        uint8_t has_pre_finish_exit_distance
        int64_t finish_tick
        int64_t dead_tick
        int64_t last_tick
        int64_t completed_exit_index
        double pre_finish_exit_distance
        uint64_t gold_bonus_ticks
        nv14_replay_trace_point *trace
        size_t trace_count
        uint64_t *trace_collected_gold_words
        uint64_t *trace_exploded_mine_words
        uint64_t *trace_open_exit_words
        uint64_t *trace_opened_locked_door_words
        uint64_t *trace_triggered_trapdoor_words
        size_t collected_gold_word_count
        size_t exploded_mine_word_count
        size_t open_exit_word_count
        size_t door_word_count
        uint64_t *final_collected_gold_words
        uint64_t *final_exploded_mine_words
        uint64_t *final_open_exit_words
        uint64_t *final_opened_locked_door_words
        uint64_t *final_triggered_trapdoor_words
        uint64_t *successful_jumps
        size_t successful_jump_count
        uint64_t *jump_edges
        size_t jump_edge_count
        uint64_t *missed_jump_edges
        size_t missed_jump_edge_count
        nv14_replay_tick_window *jump_callable_windows
        size_t jump_callable_window_count
        nv14_replay_gold_event *gold_events
        size_t gold_event_count
        nv14_replay_route_event *route_control_events
        size_t route_control_event_count

    ctypedef enum nv14_replay_alignment_objective:
        NV14_REPLAY_ALIGNMENT_SPEEDRUN
        NV14_REPLAY_ALIGNMENT_HIGHSCORE

    ctypedef struct nv14_replay_alignment_spec:
        uint32_t abi_version
        uint32_t struct_size
        uint64_t max_alignment
        uint64_t max_negative_alignment
        uint64_t scan_limit
        int64_t reference_completion_exit_index
        double position_tolerance
        double velocity_tolerance
        double position_weight
        double velocity_weight
        double contact_mismatch_penalty
        double in_air_mismatch_penalty
        double near_wall_mismatch_penalty
        double gold_bit_penalty
        double mine_bit_penalty
        double exit_bit_penalty
        double locked_door_bit_penalty
        double trapdoor_bit_penalty
        uint8_t objective

    ctypedef struct nv14_replay_alignment_result:
        uint32_t abi_version
        uint32_t struct_size
        uint8_t found
        uint8_t contact_matches
        uint8_t static_matches
        int64_t candidate_tick
        int64_t reference_tick
        int64_t offset
        int64_t score_lead
        double distance

    ctypedef struct nv14_replay_splice_alignment_spec:
        uint32_t abi_version
        uint32_t struct_size
        uint64_t candidate_start_tick
        uint64_t candidate_end_tick
        uint64_t minimum_run_length
        int64_t minimum_offset
        int64_t maximum_offset
        double position_tolerance
        double velocity_tolerance
        double position_weight
        double velocity_weight
        double contact_mismatch_penalty
        double in_air_mismatch_penalty
        double near_wall_mismatch_penalty
        double gold_bit_penalty
        double mine_bit_penalty
        double exit_bit_penalty
        double locked_door_bit_penalty
        double trapdoor_bit_penalty

    ctypedef struct nv14_replay_splice_alignment_result:
        uint32_t abi_version
        uint32_t struct_size
        uint8_t found
        uint8_t contact_matches
        uint8_t static_matches
        int64_t candidate_tick
        int64_t reference_tick
        int64_t offset
        int64_t score_lead
        uint64_t run_length
        double distance

    int nv14_replay_trace_result_init(
        nv14_replay_trace_result *result,
        size_t caller_size,
    ) noexcept nogil
    void nv14_replay_trace_result_destroy(
        nv14_replay_trace_result *result,
    ) noexcept nogil
    int nv14_replay_trace_find_point_index(
        const nv14_replay_trace_result *result,
        uint64_t tick,
        size_t *index_out,
    ) noexcept nogil
    int nv14_replay_trace_find_alignment(
        const nv14_replay_trace_result *candidate,
        const nv14_replay_trace_result *reference,
        const nv14_replay_alignment_spec *spec,
        nv14_replay_alignment_result *result_out,
    ) noexcept nogil
    int nv14_replay_trace_find_splice_alignment(
        const nv14_replay_trace_result *candidate,
        const nv14_replay_trace_result *reference,
        const nv14_replay_splice_alignment_spec *spec,
        nv14_replay_splice_alignment_result *result_out,
    ) noexcept nogil
    int nv14_replay_trace_find_route_divergence(
        const nv14_replay_trace_result *candidate,
        const nv14_replay_trace_result *reference,
        int64_t reference_offset,
        int64_t reference_completion_exit_index,
        size_t *candidate_index_out,
        size_t *reference_index_out,
    ) noexcept nogil
    int nv14_replay_trace_find_route_divergence_bounded(
        const nv14_replay_trace_result *candidate,
        const nv14_replay_trace_result *reference,
        int64_t reference_offset,
        int64_t reference_completion_exit_index,
        uint64_t candidate_start_tick,
        uint64_t candidate_end_tick,
        size_t *candidate_index_out,
        size_t *reference_index_out,
    ) noexcept nogil
    nv14_replay_trace_status nv14_replay_trace_run(
        const nv14_level *level,
        const nv14_input *inputs,
        size_t input_count,
        size_t trace_stride,
        nv14_replay_trace_result *result_out,
        nv14_error *error_out,
    ) noexcept nogil


cdef extern from "nv14_patch.h":
    cdef unsigned int NV14_PATCH_ABI_VERSION

    ctypedef enum nv14_patch_tie_policy:
        NV14_PATCH_TIE_SUPPLIED_ORDER
        NV14_PATCH_TIE_LOW_EDIT_LEX

    ctypedef struct nv14_patch_assignment:
        size_t frame
        nv14_input input

    ctypedef struct nv14_patch_span:
        size_t first_assignment
        size_t assignment_count

    ctypedef struct nv14_patch_spec:
        uint32_t abi_version
        uint32_t struct_size
        const nv14_input *replay
        size_t replay_count
        size_t target_frame
        const nv14_patch_assignment *assignments
        size_t assignment_count
        const nv14_patch_span *patches
        size_t patch_count
        const nv14_search_trace_target *trace_target
        const nv14_search_interaction_atom *required_atoms
        size_t required_atom_count
        const nv14_search_interaction_group *required_groups
        size_t required_group_count
        const nv14_search_interaction_atom *avoided_atoms
        size_t avoided_atom_count
        const nv14_search_interaction_group *avoided_groups
        size_t avoided_group_count
        const size_t *required_jump_frames
        size_t required_jump_count
        const size_t *ignored_jump_frames
        size_t ignored_jump_count
        uint8_t required_jump_any
        uint8_t prune_inactive_jump
        uint8_t tie_policy
        uint8_t capture_endpoints
        uint64_t minimum_jump_events
        uint64_t max_simulated_ticks
        const nv14_state *prefix_state
        size_t prefix_frame
        nv14_search_cancel_fn cancel
        void *cancel_userdata
        uint64_t cancel_poll_interval

    ctypedef struct nv14_patch_candidate_result:
        uint8_t feasible
        uint8_t has_endpoint
        uint8_t dead
        uint8_t inactive_jump_pruned
        uint8_t avoided_interaction_pruned
        double score
        nv14_player_snapshot endpoint

    ctypedef struct nv14_patch_stats:
        uint64_t branches
        uint64_t simulated_ticks
        uint64_t cloned_states
        uint64_t inactive_jump_prunes
        uint64_t dead_prunes
        uint64_t avoided_interaction_prunes

    ctypedef struct nv14_patch_result:
        nv14_patch_candidate_result *candidates
        size_t candidate_count
        size_t best_patch_index
        uint8_t budget_exhausted
        nv14_patch_stats stats

    int nv14_patch_result_init(
        nv14_patch_result *result,
        size_t caller_size,
    ) noexcept nogil
    nv14_search_status nv14_patch_run(
        const nv14_level *level,
        const nv14_patch_spec *spec,
        nv14_patch_result *result_out,
        nv14_error *error_out,
    ) noexcept nogil
    void nv14_patch_result_destroy(nv14_patch_result *result) noexcept nogil


cdef void *_checked_alloc(
    size_t count,
    size_t item_size,
    str description,
) except NULL:
    cdef void *result
    if count == 0:
        raise RuntimeError("zero-sized native allocation was requested")
    if item_size != 0 and count > (<size_t>-1) // item_size:
        raise OverflowError(f"{description} is too large")
    result = PyMem_Malloc(count * item_size)
    if result == NULL:
        raise MemoryError(f"unable to allocate {description}")
    return result


cdef void *_checked_calloc(
    size_t count,
    size_t item_size,
    str description,
) except NULL:
    cdef void *result = _checked_alloc(count, item_size, description)
    memset(result, 0, count * item_size)
    return result


cdef int _as_size(object value, size_t *output, str description) except -1:
    cdef object converted
    try:
        converted = _operator.index(value)
    except TypeError as exc:
        raise TypeError(f"{description} must be an integer") from exc
    if converted < 0:
        raise OverflowError(f"{description} must be non-negative")
    output[0] = converted
    return 0


cdef int _as_u64(object value, uint64_t *output, str description) except -1:
    cdef object converted
    try:
        converted = _operator.index(value)
    except TypeError as exc:
        raise TypeError(f"{description} must be an integer") from exc
    if converted < 0:
        raise OverflowError(f"{description} must be non-negative")
    output[0] = converted
    return 0


cdef int _as_i64(object value, int64_t *output, str description) except -1:
    cdef object converted
    try:
        converted = _operator.index(value)
    except TypeError as exc:
        raise TypeError(f"{description} must be an integer") from exc
    if converted < -(1 << 63) or converted > (1 << 63) - 1:
        raise OverflowError(f"{description} exceeds signed 64-bit range")
    output[0] = converted
    return 0


cdef long _as_long(object value, str description) except? -1:
    cdef object converted
    try:
        converted = _operator.index(value)
    except TypeError as exc:
        raise TypeError(f"{description} must be an integer") from exc
    return converted


cdef object _required(object mapping, str key, object alias=None):
    try:
        return mapping[key]
    except KeyError:
        if alias is not None:
            try:
                return mapping[alias]
            except KeyError:
                pass
    raise KeyError(f"native search payload is missing {key}")


cdef int _marshal_inputs(
    object frames,
    nv14_input **inputs_out,
    size_t *count_out,
    str description,
    bint require_nonempty,
) except -1:
    cdef tuple sequence = tuple(frames)
    cdef Py_ssize_t count = len(sequence)
    cdef Py_ssize_t index
    cdef nv14_input *inputs = NULL
    if require_nonempty and count == 0:
        raise ValueError(f"{description} must not be empty")
    if count > 0:
        inputs = <nv14_input *>_checked_alloc(
            <size_t>count,
            sizeof(nv14_input),
            description,
        )
    try:
        for index in range(count):
            _fill_input(sequence[index], &inputs[index])
    except BaseException:
        PyMem_Free(inputs)
        raise
    inputs_out[0] = inputs
    count_out[0] = <size_t>count
    return 0


cdef int _marshal_sizes(
    object values,
    size_t **values_out,
    size_t *count_out,
    str description,
) except -1:
    cdef tuple sequence = tuple(values)
    cdef Py_ssize_t count = len(sequence)
    cdef Py_ssize_t index
    cdef size_t *result = NULL
    if count > 0:
        result = <size_t *>_checked_alloc(
            <size_t>count,
            sizeof(size_t),
            description,
        )
    try:
        for index in range(count):
            _as_size(sequence[index], &result[index], description)
    except BaseException:
        PyMem_Free(result)
        raise
    values_out[0] = result
    count_out[0] = <size_t>count
    return 0


cdef int _marshal_targets(
    object values,
    nv14_search_target **targets_out,
    size_t *count_out,
    str description,
) except -1:
    cdef tuple sequence = tuple(values)
    cdef Py_ssize_t count = len(sequence)
    cdef Py_ssize_t index
    cdef tuple pair
    cdef nv14_search_target *targets = NULL
    if count > 0:
        targets = <nv14_search_target *>_checked_alloc(
            <size_t>count,
            sizeof(nv14_search_target),
            description,
        )
    try:
        for index in range(count):
            pair = tuple(sequence[index])
            if len(pair) != 2:
                raise ValueError("each native target must be an (x, y) pair")
            targets[index].x = float(pair[0])
            targets[index].y = float(pair[1])
    except BaseException:
        PyMem_Free(targets)
        raise
    targets_out[0] = targets
    count_out[0] = <size_t>count
    return 0


cdef int _marshal_window(
    object value,
    uint8_t *present_out,
    double *minimum_out,
    double *maximum_out,
    str description,
) except -1:
    cdef tuple pair
    if value is None:
        present_out[0] = 0
        return 0
    pair = tuple(value)
    if len(pair) != 2:
        raise ValueError(f"{description} must contain minimum and maximum")
    minimum_out[0] = float(pair[0])
    maximum_out[0] = float(pair[1])
    present_out[0] = 1
    return 0


cdef int _marshal_groups(
    object values,
    nv14_search_interaction_atom **atoms_out,
    size_t *atom_count_out,
    nv14_search_interaction_group **groups_out,
    size_t *group_count_out,
    str description,
) except -1:
    cdef tuple outer = tuple(values)
    cdef list materialized = []
    cdef tuple group
    cdef tuple pair
    cdef Py_ssize_t group_count = len(outer)
    cdef Py_ssize_t group_index
    cdef Py_ssize_t atom_index = 0
    cdef Py_ssize_t current_index
    cdef size_t flat_count = 0
    cdef long kind
    cdef nv14_search_interaction_atom *atoms = NULL
    cdef nv14_search_interaction_group *groups = NULL

    for group_index in range(group_count):
        group = tuple(outer[group_index])
        if not group:
            raise ValueError("interaction groups must not be empty")
        materialized.append(group)
        if <size_t>len(group) > (<size_t>-1) - flat_count:
            raise OverflowError("interaction atom array is too large")
        flat_count += <size_t>len(group)

    if group_count > 0:
        groups = <nv14_search_interaction_group *>_checked_alloc(
            <size_t>group_count,
            sizeof(nv14_search_interaction_group),
            "native interaction groups",
        )
    if flat_count > 0:
        atoms = <nv14_search_interaction_atom *>_checked_calloc(
            flat_count,
            sizeof(nv14_search_interaction_atom),
            "native interaction atoms",
        )
    try:
        for group_index in range(group_count):
            group = materialized[group_index]
            groups[group_index].first_atom = <size_t>atom_index
            groups[group_index].atom_count = <size_t>len(group)
            for current_index in range(len(group)):
                pair = tuple(group[current_index])
                if len(pair) != 2:
                    raise ValueError(
                        "interaction atoms must be (kind, index) pairs"
                    )
                kind = _as_long(pair[0], "interaction kind")
                if (
                    kind < NV14_SEARCH_INTERACTION_GOLD
                    or kind > NV14_SEARCH_INTERACTION_TRAPDOOR
                ):
                    raise ValueError(f"unknown native interaction kind {kind}")
                atoms[atom_index].kind = <uint8_t>kind
                _as_size(pair[1], &atoms[atom_index].index, "interaction index")
                atom_index += 1
    except BaseException:
        PyMem_Free(atoms)
        PyMem_Free(groups)
        raise

    atoms_out[0] = atoms
    atom_count_out[0] = flat_count
    groups_out[0] = groups
    group_count_out[0] = <size_t>group_count
    return 0


cdef int _marshal_index_flags(
    object values,
    size_t flag_count,
    uint8_t **flags_out,
    str description,
) except -1:
    cdef tuple sequence = tuple(values)
    cdef Py_ssize_t index
    cdef size_t flag_index
    cdef uint8_t *flags = NULL
    if flag_count > 0:
        flags = <uint8_t *>_checked_calloc(flag_count, 1, description)
    try:
        for index in range(len(sequence)):
            _as_size(sequence[index], &flag_index, description)
            if flag_index >= flag_count:
                raise ValueError(f"{description} contains an out-of-range index")
            flags[flag_index] = 1
    except BaseException:
        PyMem_Free(flags)
        raise
    flags_out[0] = flags
    return 0


cdef int _marshal_missing_jump_flags(
    object values,
    const size_t *required_frames,
    size_t required_count,
    uint8_t **flags_out,
) except -1:
    cdef tuple sequence = tuple(values)
    cdef Py_ssize_t index
    cdef size_t required_index
    cdef size_t frame
    cdef bint found
    cdef uint8_t *flags = NULL
    if required_count > 0:
        flags = <uint8_t *>_checked_calloc(
            required_count,
            1,
            "incumbent missing-jump flags",
        )
    try:
        for index in range(len(sequence)):
            _as_size(sequence[index], &frame, "missing jump frame")
            found = False
            for required_index in range(required_count):
                if required_frames[required_index] == frame:
                    flags[required_index] = 1
                    found = True
                    break
            if not found:
                raise ValueError(
                    f"incumbent missing jump frame {frame} is not required"
                )
    except BaseException:
        PyMem_Free(flags)
        raise
    flags_out[0] = flags
    return 0


cdef int _marshal_nonnegative_mask(
    object value,
    uint64_t **words_out,
    size_t *word_count_out,
    str description,
) except -1:
    cdef object integer
    cdef object current
    cdef size_t word_count
    cdef size_t index
    cdef uint64_t *words = NULL
    try:
        integer = _operator.index(value)
    except TypeError as exc:
        raise TypeError(f"{description} must be a non-negative integer") from exc
    if integer < 0:
        raise ValueError(f"{description} must be non-negative")
    word_count = <size_t>((integer.bit_length() + 63) // 64)
    if word_count > 0:
        words = <uint64_t *>_checked_calloc(
            word_count,
            sizeof(uint64_t),
            description,
        )
    current = integer
    try:
        for index in range(word_count):
            words[index] = current & ((1 << 64) - 1)
            current >>= 64
    except BaseException:
        PyMem_Free(words)
        raise
    words_out[0] = words
    word_count_out[0] = word_count
    return 0


cdef class _SearchMarshal:
    cdef nv14_search_spec spec
    cdef nv14_search_trace_target trace_target
    cdef nv14_input *replay
    cdef size_t *mutable_frames
    cdef size_t *choices_begin
    cdef nv14_input *choices
    cdef nv14_search_target *targets
    cdef nv14_search_interaction_atom *required_atoms
    cdef nv14_search_interaction_group *required_groups
    cdef nv14_search_interaction_atom *avoided_atoms
    cdef nv14_search_interaction_group *avoided_groups
    cdef uint8_t *incumbent_missing_requirements
    cdef uint8_t *incumbent_violated_avoidances
    cdef size_t *required_jump_frames
    cdef uint8_t *incumbent_missing_jumps
    cdef size_t *ignored_jump_frames
    cdef uint64_t *trace_collected_gold
    cdef uint64_t *trace_exploded_mine
    cdef uint64_t *trace_open_exit
    cdef uint64_t *trace_opened_locked_door
    cdef uint64_t *trace_triggered_trapdoor

    def __cinit__(self):
        memset(&self.spec, 0, sizeof(nv14_search_spec))
        memset(&self.trace_target, 0, sizeof(nv14_search_trace_target))
        self.replay = NULL
        self.mutable_frames = NULL
        self.choices_begin = NULL
        self.choices = NULL
        self.targets = NULL
        self.required_atoms = NULL
        self.required_groups = NULL
        self.avoided_atoms = NULL
        self.avoided_groups = NULL
        self.incumbent_missing_requirements = NULL
        self.incumbent_violated_avoidances = NULL
        self.required_jump_frames = NULL
        self.incumbent_missing_jumps = NULL
        self.ignored_jump_frames = NULL
        self.trace_collected_gold = NULL
        self.trace_exploded_mine = NULL
        self.trace_open_exit = NULL
        self.trace_opened_locked_door = NULL
        self.trace_triggered_trapdoor = NULL

    def __dealloc__(self):
        PyMem_Free(self.replay)
        PyMem_Free(self.mutable_frames)
        PyMem_Free(self.choices_begin)
        PyMem_Free(self.choices)
        PyMem_Free(self.targets)
        PyMem_Free(self.required_atoms)
        PyMem_Free(self.required_groups)
        PyMem_Free(self.avoided_atoms)
        PyMem_Free(self.avoided_groups)
        PyMem_Free(self.incumbent_missing_requirements)
        PyMem_Free(self.incumbent_violated_avoidances)
        PyMem_Free(self.required_jump_frames)
        PyMem_Free(self.incumbent_missing_jumps)
        PyMem_Free(self.ignored_jump_frames)
        PyMem_Free(self.trace_collected_gold)
        PyMem_Free(self.trace_exploded_mine)
        PyMem_Free(self.trace_open_exit)
        PyMem_Free(self.trace_opened_locked_door)
        PyMem_Free(self.trace_triggered_trapdoor)

    cdef int _load_choices(self, object values) except -1:
        cdef tuple outer = tuple(values)
        cdef list groups = []
        cdef tuple group
        cdef Py_ssize_t group_index
        cdef Py_ssize_t item_index
        cdef Py_ssize_t flat_index = 0
        cdef size_t flat_count = 0
        if <size_t>len(outer) != self.spec.mutable_count:
            raise ValueError(
                "native search requires one choice group per mutable frame"
            )
        self.choices_begin = <size_t *>_checked_alloc(
            self.spec.mutable_count + 1,
            sizeof(size_t),
            "native choice offsets",
        )
        self.choices_begin[0] = 0
        for group_index in range(len(outer)):
            group = tuple(outer[group_index])
            if not group:
                raise ValueError("native search choice groups must not be empty")
            groups.append(group)
            if <size_t>len(group) > (<size_t>-1) - flat_count:
                raise OverflowError("native choice array is too large")
            flat_count += <size_t>len(group)
            self.choices_begin[group_index + 1] = flat_count
        if flat_count > 0:
            self.choices = <nv14_input *>_checked_alloc(
                flat_count,
                sizeof(nv14_input),
                "native choice array",
            )
        for group_index in range(len(groups)):
            group = groups[group_index]
            for item_index in range(len(group)):
                _fill_input(group[item_index], &self.choices[flat_index])
                flat_index += 1
        self.spec.choices_begin = self.choices_begin
        self.spec.choices = self.choices
        self.spec.choice_count = flat_count
        return 0

    cdef int _load_trace_target(self, object mapping) except -1:
        cdef long player_state
        cdef long wall_x
        cdef long floor_x
        cdef long floor_y
        cdef nv14_search_trace_target *target = &self.trace_target
        if not isinstance(mapping, _Mapping):
            raise TypeError("trace_target must be a mapping")

        target.x = float(_required(mapping, "x"))
        target.y = float(_required(mapping, "y"))
        target.vx = float(_required(mapping, "vx"))
        target.vy = float(_required(mapping, "vy"))
        player_state = _as_long(
            _required(mapping, "player_state"),
            "player_state",
        )
        wall_x = _as_long(_required(mapping, "wall_x"), "wall_x")
        floor_x = _as_long(_required(mapping, "floor_x"), "floor_x")
        floor_y = _as_long(_required(mapping, "floor_y"), "floor_y")
        # Validate the semantic domain, not merely the backing C integer
        # width.  Apart from rejecting states the native scorer cannot use,
        # this avoids Cython spelling INT32_MIN as ``-2147483648L``.  MSVC's
        # 32-bit ``long`` gives that expression unsigned comparison semantics,
        # which made every ordinary non-negative player state look too small
        # on Windows.
        if player_state < 0 or player_state > 7:
            raise ValueError("trace_target player_state is out of range")
        if (
            wall_x < -1
            or wall_x > 1
            or floor_x < -1
            or floor_x > 1
            or floor_y < -1
            or floor_y > 1
        ):
            raise ValueError("trace_target normal bin is out of range")
        target.player_state = <int32_t>player_state
        target.wall_x = <int8_t>wall_x
        target.floor_x = <int8_t>floor_x
        target.floor_y = <int8_t>floor_y
        target.in_air = <uint8_t>bool(_required(mapping, "in_air"))
        target.near_wall = <uint8_t>bool(_required(mapping, "near_wall"))
        target.previous_jump_held = <uint8_t>bool(
            _required(mapping, "previous_jump_held")
        )
        target.position_weight = float(_required(mapping, "position_weight"))
        target.velocity_weight = float(_required(mapping, "velocity_weight"))
        target.contact_mismatch_penalty = float(
            _required(mapping, "contact_mismatch_penalty")
        )
        target.in_air_mismatch_penalty = float(
            _required(mapping, "in_air_mismatch_penalty")
        )
        target.near_wall_mismatch_penalty = float(
            _required(mapping, "near_wall_mismatch_penalty")
        )
        target.gold_bit_penalty = float(_required(mapping, "gold_bit_penalty"))
        target.mine_bit_penalty = float(_required(mapping, "mine_bit_penalty"))
        target.exit_bit_penalty = float(_required(mapping, "exit_bit_penalty"))
        target.locked_door_bit_penalty = float(
            _required(mapping, "locked_door_bit_penalty")
        )
        target.trapdoor_bit_penalty = float(
            _required(mapping, "trapdoor_bit_penalty")
        )

        _marshal_nonnegative_mask(
            _required(mapping, "collected_gold_mask"),
            &self.trace_collected_gold,
            &target.collected_gold_word_count,
            "collected_gold_mask",
        )
        _marshal_nonnegative_mask(
            _required(mapping, "exploded_mine_mask"),
            &self.trace_exploded_mine,
            &target.exploded_mine_word_count,
            "exploded_mine_mask",
        )
        _marshal_nonnegative_mask(
            _required(mapping, "open_exit_mask"),
            &self.trace_open_exit,
            &target.open_exit_word_count,
            "open_exit_mask",
        )
        _marshal_nonnegative_mask(
            _required(mapping, "opened_locked_door_mask"),
            &self.trace_opened_locked_door,
            &target.opened_locked_door_word_count,
            "opened_locked_door_mask",
        )
        _marshal_nonnegative_mask(
            _required(mapping, "triggered_trapdoor_mask"),
            &self.trace_triggered_trapdoor,
            &target.triggered_trapdoor_word_count,
            "triggered_trapdoor_mask",
        )
        target.collected_gold = self.trace_collected_gold
        target.exploded_mine = self.trace_exploded_mine
        target.open_exit = self.trace_open_exit
        target.opened_locked_door = self.trace_opened_locked_door
        target.triggered_trapdoor = self.trace_triggered_trapdoor
        self.spec.trace_target = target
        return 0

    cdef int load(self, object frames, object payload) except -1:
        cdef object value
        cdef long objective
        if not isinstance(payload, _Mapping):
            raise TypeError("native search payload must be a mapping")
        self.spec.abi_version = NV14_SEARCH_ABI_VERSION
        self.spec.struct_size = sizeof(nv14_search_spec)

        _marshal_inputs(
            frames,
            &self.replay,
            &self.spec.replay_count,
            "native search replay",
            True,
        )
        self.spec.replay = self.replay
        _as_size(
            _required(payload, "target_frame"),
            &self.spec.target_frame,
            "target_frame",
        )
        _marshal_sizes(
            _required(payload, "mutable_frames"),
            &self.mutable_frames,
            &self.spec.mutable_count,
            "mutable_frames must be a sequence of integers",
        )
        self.spec.mutable_frames = self.mutable_frames
        if self.spec.mutable_count == 0:
            raise ValueError("native search requires mutable frames")
        if (
            self.spec.target_frame >= self.spec.replay_count
            or self.mutable_frames[0] >= self.spec.replay_count
        ):
            raise ValueError("native search frames exceed the supplied replay")
        self._load_choices(_required(payload, "choices"))

        objective = _as_long(_required(payload, "objective"), "objective")
        if objective < NV14_SEARCH_MAX_X or objective > NV14_SEARCH_CONSTANT:
            raise ValueError("unknown native search objective")
        self.spec.objective = <nv14_search_objective>objective

        value = _required(payload, "trace_target")
        if value is not None:
            self._load_trace_target(value)
        elif objective == NV14_SEARCH_TRACE_DISTANCE:
            raise ValueError(
                "trace-distance native search requires trace_target"
            )

        _marshal_targets(
            _required(payload, "targets"),
            &self.targets,
            &self.spec.target_count,
            "native target array",
        )
        self.spec.targets = self.targets
        _marshal_window(
            _required(payload, "x_window"),
            &self.spec.has_x_window,
            &self.spec.x_minimum,
            &self.spec.x_maximum,
            "x_window",
        )
        _marshal_window(
            _required(payload, "y_window"),
            &self.spec.has_y_window,
            &self.spec.y_minimum,
            &self.spec.y_maximum,
            "y_window",
        )
        _marshal_window(
            payload.get("vx_window"),
            &self.spec.has_vx_window,
            &self.spec.vx_minimum,
            &self.spec.vx_maximum,
            "vx_window",
        )
        _marshal_window(
            payload.get("vy_window"),
            &self.spec.has_vy_window,
            &self.spec.vy_minimum,
            &self.spec.vy_maximum,
            "vy_window",
        )
        _marshal_groups(
            _required(payload, "required_groups", "required_interactions"),
            &self.required_atoms,
            &self.spec.required_atom_count,
            &self.required_groups,
            &self.spec.required_group_count,
            "required_groups must be a sequence of interaction groups",
        )
        self.spec.required_atoms = self.required_atoms
        self.spec.required_groups = self.required_groups
        _marshal_groups(
            _required(payload, "avoided_groups", "avoided_interactions"),
            &self.avoided_atoms,
            &self.spec.avoided_atom_count,
            &self.avoided_groups,
            &self.spec.avoided_group_count,
            "avoided_groups must be a sequence of interaction groups",
        )
        self.spec.avoided_atoms = self.avoided_atoms
        self.spec.avoided_groups = self.avoided_groups
        _marshal_index_flags(
            _required(payload, "incumbent_missing_requirements"),
            self.spec.required_group_count,
            &self.incumbent_missing_requirements,
            "incumbent_missing_requirements",
        )
        self.spec.incumbent_missing_requirements = (
            self.incumbent_missing_requirements
        )
        _marshal_index_flags(
            _required(payload, "incumbent_violated_avoidances"),
            self.spec.avoided_group_count,
            &self.incumbent_violated_avoidances,
            "incumbent_violated_avoidances",
        )
        self.spec.incumbent_violated_avoidances = (
            self.incumbent_violated_avoidances
        )
        _marshal_sizes(
            _required(payload, "required_jump_frames"),
            &self.required_jump_frames,
            &self.spec.required_jump_count,
            "required_jump_frames must be a sequence of integers",
        )
        self.spec.required_jump_frames = self.required_jump_frames
        _marshal_missing_jump_flags(
            _required(
                payload,
                "incumbent_missing_jump_frames",
                "incumbent_missing_jumps",
            ),
            self.required_jump_frames,
            self.spec.required_jump_count,
            &self.incumbent_missing_jumps,
        )
        self.spec.incumbent_missing_jumps = self.incumbent_missing_jumps
        _marshal_sizes(
            _required(payload, "ignored_jump_frames"),
            &self.ignored_jump_frames,
            &self.spec.ignored_jump_count,
            "ignored_jump_frames must be a sequence of integers",
        )
        self.spec.ignored_jump_frames = self.ignored_jump_frames
        _as_u64(
            _required(payload, "minimum_jump_events"),
            &self.spec.minimum_jump_events,
            "minimum_jump_events",
        )
        _as_size(payload.get("beam_width", 0), &self.spec.beam_width, "beam_width")
        self.spec.beam_edit_penalty = float(payload.get("beam_edit_penalty", 0.0))
        self.spec.beam_adaptive_inputs = <uint8_t>bool(
            payload.get("beam_adaptive_inputs", False)
        )
        self.spec.incumbent_score = float(_required(payload, "incumbent_score"))
        self.spec.incumbent_feasible = <uint8_t>bool(
            _required(payload, "incumbent_feasible")
        )
        self.spec.prune_inactive_jump = <uint8_t>bool(
            _required(payload, "prune_inactive_jump")
        )
        self.spec.physics_prune = <uint8_t>bool(
            _required(payload, "physics_prune")
        )
        self.spec.require_all_constraints = <uint8_t>bool(
            _required(payload, "require_all_constraints")
        )
        self.spec.required_jump_any = <uint8_t>bool(
            _required(payload, "required_jump_any")
        )
        self.spec.tie_break_low_edit_lex = <uint8_t>bool(
            _required(payload, "tie_break_low_edit_lex")
        )
        _as_u64(
            _required(payload, "max_simulated_ticks"),
            &self.spec.max_simulated_ticks,
            "max_simulated_ticks",
        )
        try:
            value = payload["skip_unchanged_final_step"]
        except KeyError:
            self.spec.skip_unchanged_final_step = 0
        else:
            self.spec.skip_unchanged_final_step = <uint8_t>bool(value)
        return 0


cdef class _PatchMarshal:
    cdef nv14_patch_spec spec
    cdef _SearchMarshal common
    cdef nv14_patch_assignment *assignments
    cdef nv14_patch_span *patches

    def __cinit__(self):
        memset(&self.spec, 0, sizeof(nv14_patch_spec))
        self.common = _SearchMarshal()
        self.assignments = NULL
        self.patches = NULL

    def __dealloc__(self):
        PyMem_Free(self.assignments)
        PyMem_Free(self.patches)

    cdef int _load_patches(self, object values) except -1:
        cdef tuple outer = tuple(values)
        cdef list materialized = []
        cdef tuple patch
        cdef tuple pair
        cdef Py_ssize_t patch_index
        cdef Py_ssize_t assignment_index = 0
        cdef Py_ssize_t current_index
        cdef size_t assignment_count = 0
        if len(outer) > 0:
            self.patches = <nv14_patch_span *>_checked_alloc(
                <size_t>len(outer),
                sizeof(nv14_patch_span),
                "native patch spans",
            )
        for patch_index in range(len(outer)):
            patch = tuple(outer[patch_index])
            if not patch:
                raise ValueError("native patches must not be empty")
            materialized.append(patch)
            if <size_t>len(patch) > (<size_t>-1) - assignment_count:
                raise OverflowError("native patch assignment array is too large")
            self.patches[patch_index].first_assignment = assignment_count
            self.patches[patch_index].assignment_count = <size_t>len(patch)
            assignment_count += <size_t>len(patch)
        if assignment_count > 0:
            self.assignments = <nv14_patch_assignment *>_checked_alloc(
                assignment_count,
                sizeof(nv14_patch_assignment),
                "native patch assignments",
            )
        for patch_index in range(len(materialized)):
            patch = materialized[patch_index]
            for current_index in range(len(patch)):
                pair = tuple(patch[current_index])
                if len(pair) != 2:
                    raise ValueError(
                        "patch assignments must be (frame, input) pairs"
                    )
                _as_size(
                    pair[0],
                    &self.assignments[assignment_index].frame,
                    "patch assignment frame",
                )
                _fill_input(
                    pair[1],
                    &self.assignments[assignment_index].input,
                )
                assignment_index += 1
        self.spec.assignments = self.assignments
        self.spec.assignment_count = assignment_count
        self.spec.patches = self.patches
        self.spec.patch_count = <size_t>len(outer)
        return 0

    cdef int load(self, object frames, object payload) except -1:
        cdef object value
        cdef long tie_policy
        if not isinstance(payload, _Mapping):
            raise TypeError("native patch payload must be a mapping")
        self.spec.abi_version = NV14_PATCH_ABI_VERSION
        self.spec.struct_size = sizeof(nv14_patch_spec)
        _marshal_inputs(
            frames,
            &self.common.replay,
            &self.spec.replay_count,
            "native patch replay",
            True,
        )
        self.spec.replay = self.common.replay
        _as_size(
            _required(payload, "target_frame"),
            &self.spec.target_frame,
            "target_frame",
        )
        self._load_patches(_required(payload, "patches"))
        value = _required(payload, "trace_target")
        if value is not None:
            self.common._load_trace_target(value)
            self.spec.trace_target = &self.common.trace_target
        _marshal_groups(
            _required(payload, "required_groups", "required_interactions"),
            &self.common.required_atoms,
            &self.spec.required_atom_count,
            &self.common.required_groups,
            &self.spec.required_group_count,
            "required_groups must be a sequence of interaction groups",
        )
        self.spec.required_atoms = self.common.required_atoms
        self.spec.required_groups = self.common.required_groups
        _marshal_groups(
            _required(payload, "avoided_groups", "avoided_interactions"),
            &self.common.avoided_atoms,
            &self.spec.avoided_atom_count,
            &self.common.avoided_groups,
            &self.spec.avoided_group_count,
            "avoided_groups must be a sequence of interaction groups",
        )
        self.spec.avoided_atoms = self.common.avoided_atoms
        self.spec.avoided_groups = self.common.avoided_groups
        _marshal_sizes(
            _required(payload, "required_jump_frames"),
            &self.common.required_jump_frames,
            &self.spec.required_jump_count,
            "required_jump_frames must be a sequence of integers",
        )
        self.spec.required_jump_frames = self.common.required_jump_frames
        _marshal_sizes(
            _required(payload, "ignored_jump_frames"),
            &self.common.ignored_jump_frames,
            &self.spec.ignored_jump_count,
            "ignored_jump_frames must be a sequence of integers",
        )
        self.spec.ignored_jump_frames = self.common.ignored_jump_frames
        self.spec.required_jump_any = <uint8_t>bool(
            _required(payload, "required_jump_any")
        )
        self.spec.prune_inactive_jump = <uint8_t>bool(
            _required(payload, "prune_inactive_jump")
        )
        self.spec.capture_endpoints = <uint8_t>bool(
            _required(payload, "capture_endpoints")
        )
        tie_policy = _as_long(_required(payload, "tie_policy"), "tie_policy")
        if (
            tie_policy < NV14_PATCH_TIE_SUPPLIED_ORDER
            or tie_policy > NV14_PATCH_TIE_LOW_EDIT_LEX
        ):
            raise ValueError("unknown native patch tie policy")
        self.spec.tie_policy = <uint8_t>tie_policy
        _as_u64(
            _required(payload, "minimum_jump_events"),
            &self.spec.minimum_jump_events,
            "minimum_jump_events",
        )
        _as_u64(
            _required(payload, "max_simulated_ticks"),
            &self.spec.max_simulated_ticks,
            "max_simulated_ticks",
        )
        return 0


cdef class _PatternMarshal:
    cdef nv14_pattern_search_spec spec
    cdef nv14_input *replay
    cdef nv14_input *inactive_inputs
    cdef nv14_input *active_inputs
    cdef nv14_search_target *targets
    cdef size_t *start_max_lengths
    cdef size_t *fixed_starts

    def __cinit__(self):
        memset(&self.spec, 0, sizeof(nv14_pattern_search_spec))
        self.replay = NULL
        self.inactive_inputs = NULL
        self.active_inputs = NULL
        self.targets = NULL
        self.start_max_lengths = NULL
        self.fixed_starts = NULL

    def __dealloc__(self):
        PyMem_Free(self.replay)
        PyMem_Free(self.inactive_inputs)
        PyMem_Free(self.active_inputs)
        PyMem_Free(self.targets)
        PyMem_Free(self.start_max_lengths)
        PyMem_Free(self.fixed_starts)

    cdef int load(self, object frames, object payload) except -1:
        cdef size_t inactive_count = 0
        cdef size_t active_count = 0
        cdef long objective
        cdef object event_value
        cdef uint64_t event_mask
        if not isinstance(payload, _Mapping):
            raise TypeError("native pattern-search payload must be a mapping")
        self.spec.abi_version = NV14_SEARCH_ABI_VERSION
        self.spec.struct_size = sizeof(nv14_pattern_search_spec)
        _marshal_inputs(
            frames,
            &self.replay,
            &self.spec.replay_count,
            "native pattern replay",
            True,
        )
        self.spec.replay = self.replay
        _as_size(_required(payload, "range_start"), &self.spec.range_start, "range_start")
        _as_size(_required(payload, "range_end"), &self.spec.range_end, "range_end")
        _as_size(_required(payload, "target_frame"), &self.spec.target_frame, "target_frame")
        _as_size(_required(payload, "run_count_min"), &self.spec.run_count_min, "run_count_min")
        _as_size(_required(payload, "run_count_max"), &self.spec.run_count_max, "run_count_max")
        _as_size(_required(payload, "run_length_min"), &self.spec.run_length_min, "run_length_min")
        _as_size(_required(payload, "minimum_gap"), &self.spec.minimum_gap, "minimum_gap")
        _as_size(_required(payload, "top_results"), &self.spec.top_results, "top_results")
        _as_size(_required(payload, "shard_index"), &self.spec.shard_index, "shard_index")
        _as_size(_required(payload, "shard_count"), &self.spec.shard_count, "shard_count")
        _marshal_inputs(
            _required(payload, "inactive_inputs"),
            &self.inactive_inputs,
            &inactive_count,
            "inactive_inputs",
            True,
        )
        _marshal_inputs(
            _required(payload, "active_inputs"),
            &self.active_inputs,
            &active_count,
            "active_inputs",
            True,
        )
        if inactive_count != active_count:
            raise ValueError(
                "inactive_inputs and active_inputs must have equal lengths"
            )
        self.spec.inactive_inputs = self.inactive_inputs
        self.spec.active_inputs = self.active_inputs
        self.spec.pattern_input_count = inactive_count
        objective = _as_long(_required(payload, "objective"), "objective")
        if objective < NV14_SEARCH_MAX_X or objective > NV14_SEARCH_MIN_DISTANCE:
            raise ValueError("unknown native pattern objective")
        self.spec.objective = <nv14_search_objective>objective
        _marshal_targets(
            _required(payload, "targets"),
            &self.targets,
            &self.spec.target_count,
            "native pattern target array",
        )
        self.spec.targets = self.targets
        _marshal_window(
            _required(payload, "x_window"),
            &self.spec.has_x_window,
            &self.spec.x_minimum,
            &self.spec.x_maximum,
            "x_window",
        )
        _marshal_window(
            _required(payload, "y_window"),
            &self.spec.has_y_window,
            &self.spec.y_minimum,
            &self.spec.y_maximum,
            "y_window",
        )
        _marshal_sizes(
            _required(payload, "start_max_lengths"),
            &self.start_max_lengths,
            &self.spec.start_max_length_count,
            "start_max_lengths must be a sequence of integers",
        )
        self.spec.start_max_lengths = self.start_max_lengths
        _marshal_sizes(
            _required(payload, "fixed_starts"),
            &self.fixed_starts,
            &self.spec.fixed_start_count,
            "fixed_starts must be a sequence of integers",
        )
        self.spec.fixed_starts = self.fixed_starts
        event_value = _required(payload, "required_start_event_mask")
        _as_u64(event_value, &event_mask, "required_start_event_mask")
        if event_mask > (<uint32_t>-1):
            raise OverflowError("required_start_event_mask exceeds uint32")
        self.spec.required_start_event_mask = <uint32_t>event_mask
        return 0


cdef object _words_to_int(const uint64_t *words, size_t word_count):
    cdef object value = 0
    cdef size_t index = word_count
    while index > 0:
        index -= 1
        value = (value << 64) | words[index]
    return value


cdef tuple _u64_tuple(const uint64_t *values, size_t count):
    cdef list result = []
    cdef size_t index
    for index in range(count):
        result.append(values[index])
    return tuple(result)


cdef tuple _trace_point_tuple(
    const nv14_replay_trace_result *result,
    size_t index,
):
    cdef const nv14_replay_trace_point *point = &result.trace[index]
    cdef const uint64_t *gold = NULL
    cdef const uint64_t *mines = NULL
    cdef const uint64_t *exits = NULL
    cdef const uint64_t *locked = NULL
    cdef const uint64_t *traps = NULL
    if result.collected_gold_word_count > 0:
        gold = (
            result.trace_collected_gold_words
            + index * result.collected_gold_word_count
        )
    if result.exploded_mine_word_count > 0:
        mines = (
            result.trace_exploded_mine_words
            + index * result.exploded_mine_word_count
        )
    if result.open_exit_word_count > 0:
        exits = (
            result.trace_open_exit_words
            + index * result.open_exit_word_count
        )
    if result.door_word_count > 0:
        locked = (
            result.trace_opened_locked_door_words
            + index * result.door_word_count
        )
        traps = (
            result.trace_triggered_trapdoor_words
            + index * result.door_word_count
        )
    return (
        point.tick,
        point.x,
        point.y,
        point.vx,
        point.vy,
        point.player_state,
        bool(point.in_air),
        bool(point.near_wall),
        point.wall_x,
        point.floor_x,
        point.floor_y,
        bool(point.previous_jump_held),
        point.jump_events,
        _words_to_int(gold, result.collected_gold_word_count),
        _words_to_int(mines, result.exploded_mine_word_count),
        _words_to_int(exits, result.open_exit_word_count),
        _words_to_int(locked, result.door_word_count),
        _words_to_int(traps, result.door_word_count),
        bool(point.complete),
        bool(point.dead),
        point.gold_bonus_ticks,
    )


cdef tuple _trace_masks_tuple(
    const nv14_replay_trace_result *result,
    size_t index,
):
    cdef const uint64_t *gold = NULL
    cdef const uint64_t *mines = NULL
    cdef const uint64_t *exits = NULL
    cdef const uint64_t *locked = NULL
    cdef const uint64_t *traps = NULL
    if result.collected_gold_word_count > 0:
        gold = (
            result.trace_collected_gold_words
            + index * result.collected_gold_word_count
        )
    if result.exploded_mine_word_count > 0:
        mines = (
            result.trace_exploded_mine_words
            + index * result.exploded_mine_word_count
        )
    if result.open_exit_word_count > 0:
        exits = (
            result.trace_open_exit_words
            + index * result.open_exit_word_count
        )
    if result.door_word_count > 0:
        locked = (
            result.trace_opened_locked_door_words
            + index * result.door_word_count
        )
        traps = (
            result.trace_triggered_trapdoor_words
            + index * result.door_word_count
        )
    return (
        _words_to_int(gold, result.collected_gold_word_count),
        _words_to_int(mines, result.exploded_mine_word_count),
        _words_to_int(exits, result.open_exit_word_count),
        _words_to_int(locked, result.door_word_count),
        _words_to_int(traps, result.door_word_count),
    )


cdef class NativeTrace:
    """Owned C replay-analysis buffer with lazy Python materialisation."""

    cdef nv14_replay_trace_result _result
    cdef bint _ready

    def __cinit__(self):
        memset(&self._result, 0, sizeof(nv14_replay_trace_result))
        self._ready = bool(
            nv14_replay_trace_result_init(
                &self._result,
                sizeof(nv14_replay_trace_result),
            )
        )
        if not self._ready:
            raise RuntimeError("initialise native replay trace result")

    def __dealloc__(self):
        if self._ready:
            nv14_replay_trace_result_destroy(&self._result)
            self._ready = False

    cdef nv14_replay_trace_result *pointer(self) noexcept:
        return &self._result

    @property
    def trace_count(self):
        return self._result.trace_count

    def point_at(self, index):
        """Materialise one trace row by sequence index."""
        cdef object converted = _operator.index(index)
        cdef object count = self._result.trace_count
        cdef size_t native_index
        if converted < 0:
            converted += count
        if converted < 0 or converted >= count:
            raise IndexError("native replay-analysis point index out of range")
        native_index = converted
        return _trace_point_tuple(&self._result, native_index)

    def point(self, tick):
        """Materialise the captured point at an exact frame, if present."""
        cdef uint64_t native_tick
        cdef size_t index = 0
        cdef int status
        _as_u64(tick, &native_tick, "trace tick")
        with nogil:
            status = nv14_replay_trace_find_point_index(
                &self._result, native_tick, &index
            )
        if status < 0:
            raise RuntimeError("query native replay-analysis point")
        if status == 0:
            return None
        return _trace_point_tuple(&self._result, index)

    def masks(self, tick):
        """Return the five persistent masks captured at an exact frame."""
        cdef uint64_t native_tick
        cdef size_t index = 0
        cdef int status
        _as_u64(tick, &native_tick, "trace tick")
        with nogil:
            status = nv14_replay_trace_find_point_index(
                &self._result, native_tick, &index
            )
        if status < 0:
            raise RuntimeError("query native replay-analysis masks")
        if status == 0:
            return None
        return _trace_masks_tuple(&self._result, index)

    def terminal_flags(self):
        """Return ``(complete, dead)`` without constructing a trace point."""
        cdef size_t count = self._result.trace_count
        cdef const nv14_replay_trace_point *point
        if count == 0:
            return None
        point = &self._result.trace[count - 1]
        return (bool(point.complete), bool(point.dead))

    def terminal_summary(self):
        """Return terminal ranking fields and masks without a point object."""
        cdef size_t count = self._result.trace_count
        cdef size_t index
        cdef const nv14_replay_trace_point *point
        cdef tuple masks
        if count == 0:
            return None
        index = count - 1
        point = &self._result.trace[index]
        masks = _trace_masks_tuple(&self._result, index)
        return (
            point.tick,
            point.x,
            point.y,
            point.player_state,
            bool(point.dead),
            bool(point.complete),
            masks[0],
            masks[1],
            masks[2],
            masks[3],
            masks[4],
        )

    def summary(self):
        """Return the terminal replay summary, excluding trajectory rows."""
        cdef nv14_replay_trace_result *result = &self._result
        return (
            result.finish_tick,
            result.dead_tick,
            result.last_tick,
            bool(result.unsupported),
            result.completed_exit_index,
            bool(result.has_pre_finish_exit_distance),
            result.pre_finish_exit_distance,
            result.gold_bonus_ticks,
            _words_to_int(
                result.final_collected_gold_words,
                result.collected_gold_word_count,
            ),
            _words_to_int(
                result.final_exploded_mine_words,
                result.exploded_mine_word_count,
            ),
            _words_to_int(
                result.final_open_exit_words,
                result.open_exit_word_count,
            ),
            _words_to_int(
                result.final_opened_locked_door_words,
                result.door_word_count,
            ),
            _words_to_int(
                result.final_triggered_trapdoor_words,
                result.door_word_count,
            ),
        )

    def successful_jumps(self):
        return _u64_tuple(
            self._result.successful_jumps,
            self._result.successful_jump_count,
        )

    def jump_edges(self):
        return _u64_tuple(
            self._result.jump_edges,
            self._result.jump_edge_count,
        )

    def missed_jump_edges(self):
        return _u64_tuple(
            self._result.missed_jump_edges,
            self._result.missed_jump_edge_count,
        )

    def jump_opportunity_windows(self):
        """Return exact inclusive pre-Think ranges that can invoke ``jump()``."""
        cdef list windows = []
        cdef size_t index
        for index in range(self._result.jump_callable_window_count):
            windows.append((
                self._result.jump_callable_windows[index].start_tick,
                self._result.jump_callable_windows[index].end_tick,
            ))
        return tuple(windows)

    def gold_events(self):
        cdef list events = []
        cdef size_t index
        for index in range(self._result.gold_event_count):
            events.append(
                (
                    self._result.gold_events[index].gold_index,
                    self._result.gold_events[index].tick,
                )
            )
        return tuple(events)

    def route_control_events(self):
        cdef list events = []
        cdef size_t index
        for index in range(self._result.route_control_event_count):
            events.append(
                (
                    self._result.route_control_events[index].kind,
                    self._result.route_control_events[index].index,
                    self._result.route_control_events[index].tick,
                )
            )
        return tuple(events)

    def materialize_trace(self):
        """Explicitly convert every captured row for reporting/debugging."""
        cdef list trace = []
        cdef size_t index
        for index in range(self._result.trace_count):
            trace.append(_trace_point_tuple(&self._result, index))
        return tuple(trace)

    def find_alignment(
        self,
        NativeTrace reference,
        *,
        objective,
        max_alignment,
        max_negative_alignment,
        scan_limit,
        reference_completion_exit_index,
        position_tolerance,
        velocity_tolerance,
        position_weight,
        velocity_weight,
        contact_mismatch_penalty,
        in_air_mismatch_penalty,
        near_wall_mismatch_penalty,
        gold_bit_penalty,
        mine_bit_penalty,
        exit_bit_penalty,
        locked_door_bit_penalty,
        trapdoor_bit_penalty,
    ):
        """Run the allocation-free generic trajectory alignment query."""
        cdef nv14_replay_alignment_spec spec
        cdef nv14_replay_alignment_result result
        cdef uint64_t native_objective
        cdef int status
        memset(&spec, 0, sizeof(nv14_replay_alignment_spec))
        memset(&result, 0, sizeof(nv14_replay_alignment_result))
        spec.abi_version = NV14_REPLAY_ANALYSIS_ABI_VERSION
        spec.struct_size = sizeof(nv14_replay_alignment_spec)
        result.abi_version = NV14_REPLAY_ANALYSIS_ABI_VERSION
        result.struct_size = sizeof(nv14_replay_alignment_result)
        _as_u64(objective, &native_objective, "alignment objective")
        if native_objective > NV14_REPLAY_ALIGNMENT_HIGHSCORE:
            raise ValueError("alignment objective is invalid")
        spec.objective = <uint8_t>native_objective
        _as_u64(max_alignment, &spec.max_alignment, "max alignment")
        _as_u64(
            max_negative_alignment,
            &spec.max_negative_alignment,
            "max negative alignment",
        )
        _as_u64(scan_limit, &spec.scan_limit, "alignment scan limit")
        _as_i64(
            reference_completion_exit_index,
            &spec.reference_completion_exit_index,
            "reference completion exit index",
        )
        spec.position_tolerance = float(position_tolerance)
        spec.velocity_tolerance = float(velocity_tolerance)
        spec.position_weight = float(position_weight)
        spec.velocity_weight = float(velocity_weight)
        spec.contact_mismatch_penalty = float(contact_mismatch_penalty)
        spec.in_air_mismatch_penalty = float(in_air_mismatch_penalty)
        spec.near_wall_mismatch_penalty = float(near_wall_mismatch_penalty)
        spec.gold_bit_penalty = float(gold_bit_penalty)
        spec.mine_bit_penalty = float(mine_bit_penalty)
        spec.exit_bit_penalty = float(exit_bit_penalty)
        spec.locked_door_bit_penalty = float(locked_door_bit_penalty)
        spec.trapdoor_bit_penalty = float(trapdoor_bit_penalty)
        with nogil:
            status = nv14_replay_trace_find_alignment(
                &self._result,
                &reference._result,
                &spec,
                &result,
            )
        if status < 0:
            raise RuntimeError("query native replay-analysis alignment")
        if status == 0 or not result.found:
            return None
        return (
            result.candidate_tick,
            result.reference_tick,
            result.offset,
            result.distance,
            bool(result.contact_matches),
            bool(result.static_matches),
            result.score_lead,
        )

    def find_splice_alignment(
        self,
        NativeTrace reference,
        *,
        candidate_start_tick,
        candidate_end_tick,
        minimum_offset,
        maximum_offset,
        minimum_run_length,
        position_tolerance,
        velocity_tolerance,
        position_weight,
        velocity_weight,
        contact_mismatch_penalty,
        in_air_mismatch_penalty,
        near_wall_mismatch_penalty,
        gold_bit_penalty,
        mine_bit_penalty,
        exit_bit_penalty,
        locked_door_bit_penalty,
        trapdoor_bit_penalty,
    ):
        """Find the best exact-route match in bounded splice tick ranges."""
        cdef nv14_replay_splice_alignment_spec spec
        cdef nv14_replay_splice_alignment_result result
        cdef int status
        memset(&spec, 0, sizeof(nv14_replay_splice_alignment_spec))
        memset(&result, 0, sizeof(nv14_replay_splice_alignment_result))
        spec.abi_version = NV14_REPLAY_ANALYSIS_ABI_VERSION
        spec.struct_size = sizeof(nv14_replay_splice_alignment_spec)
        result.abi_version = NV14_REPLAY_ANALYSIS_ABI_VERSION
        result.struct_size = sizeof(nv14_replay_splice_alignment_result)
        _as_u64(
            candidate_start_tick,
            &spec.candidate_start_tick,
            "splice candidate start tick",
        )
        _as_u64(
            candidate_end_tick,
            &spec.candidate_end_tick,
            "splice candidate end tick",
        )
        _as_u64(
            minimum_run_length,
            &spec.minimum_run_length,
            "splice minimum run length",
        )
        _as_i64(minimum_offset, &spec.minimum_offset, "splice minimum offset")
        _as_i64(maximum_offset, &spec.maximum_offset, "splice maximum offset")
        spec.position_tolerance = float(position_tolerance)
        spec.velocity_tolerance = float(velocity_tolerance)
        spec.position_weight = float(position_weight)
        spec.velocity_weight = float(velocity_weight)
        spec.contact_mismatch_penalty = float(contact_mismatch_penalty)
        spec.in_air_mismatch_penalty = float(in_air_mismatch_penalty)
        spec.near_wall_mismatch_penalty = float(near_wall_mismatch_penalty)
        spec.gold_bit_penalty = float(gold_bit_penalty)
        spec.mine_bit_penalty = float(mine_bit_penalty)
        spec.exit_bit_penalty = float(exit_bit_penalty)
        spec.locked_door_bit_penalty = float(locked_door_bit_penalty)
        spec.trapdoor_bit_penalty = float(trapdoor_bit_penalty)
        with nogil:
            status = nv14_replay_trace_find_splice_alignment(
                &self._result,
                &reference._result,
                &spec,
                &result,
            )
        if status < 0:
            raise RuntimeError("query native replay-analysis splice alignment")
        if status == 0 or not result.found:
            return None
        return (
            result.candidate_tick,
            result.reference_tick,
            result.offset,
            result.distance,
            bool(result.contact_matches),
            bool(result.static_matches),
            result.score_lead,
            result.run_length,
        )

    def find_route_divergence(
        self,
        NativeTrace reference,
        *,
        reference_offset=0,
        reference_completion_exit_index=-1,
        candidate_start_tick=None,
        candidate_end_tick=None,
    ):
        """Return the first persistent route-control mask divergence."""
        cdef int64_t native_offset
        cdef int64_t native_exit_index
        cdef uint64_t native_start_tick = 0
        cdef uint64_t native_end_tick = 0
        cdef size_t candidate_index = 0
        cdef size_t reference_index = 0
        cdef int status
        cdef tuple candidate_masks
        cdef tuple reference_masks
        cdef object completion_bit
        _as_i64(reference_offset, &native_offset, "reference offset")
        _as_i64(
            reference_completion_exit_index,
            &native_exit_index,
            "reference completion exit index",
        )
        if candidate_start_tick is not None:
            _as_u64(
                candidate_start_tick,
                &native_start_tick,
                "route candidate start tick",
            )
        if candidate_end_tick is None:
            if self._result.last_tick >= 0:
                native_end_tick = <uint64_t>self._result.last_tick
        else:
            _as_u64(
                candidate_end_tick,
                &native_end_tick,
                "route candidate end tick",
            )
        if native_end_tick < native_start_tick:
            return None
        with nogil:
            status = nv14_replay_trace_find_route_divergence_bounded(
                &self._result,
                &reference._result,
                native_offset,
                native_exit_index,
                native_start_tick,
                native_end_tick,
                &candidate_index,
                &reference_index,
            )
        if status < 0:
            raise RuntimeError("query native replay-analysis route divergence")
        if status == 0:
            return None
        candidate_masks = _trace_masks_tuple(&self._result, candidate_index)
        reference_masks = _trace_masks_tuple(
            &reference._result, reference_index
        )
        completion_bit = (
            0 if native_exit_index < 0 else (<object>1) << native_exit_index
        )
        return (
            self._result.trace[candidate_index].tick,
            reference._result.trace[reference_index].tick,
            completion_bit
            if (
                reference_masks[2] & completion_bit
                and not candidate_masks[2] & completion_bit
            )
            else 0,
            reference_masks[3] & ~candidate_masks[3],
            candidate_masks[4] & ~reference_masks[4],
        )

    def to_dict(self):
        """Explicit compatibility/debug materialisation of the full result."""
        cdef nv14_replay_trace_result *result = &self._result
        return {
            "finish_tick": result.finish_tick,
            "dead_tick": result.dead_tick,
            "last_tick": result.last_tick,
            "unsupported": bool(result.unsupported),
            "completed_exit_index": result.completed_exit_index,
            "has_pre_finish_exit_distance": bool(
                result.has_pre_finish_exit_distance
            ),
            "pre_finish_exit_distance": result.pre_finish_exit_distance,
            "gold_bonus_ticks": result.gold_bonus_ticks,
            "trace": self.materialize_trace(),
            "successful_jumps": self.successful_jumps(),
            "jump_edges": self.jump_edges(),
            "missed_jump_edges": self.missed_jump_edges(),
            "jump_opportunity_windows": self.jump_opportunity_windows(),
            "gold_events": self.gold_events(),
            "route_control_events": self.route_control_events(),
            "final_gold_mask": _words_to_int(
                result.final_collected_gold_words,
                result.collected_gold_word_count,
            ),
            "final_exploded_mine_mask": _words_to_int(
                result.final_exploded_mine_words,
                result.exploded_mine_word_count,
            ),
            "final_open_exit_mask": _words_to_int(
                result.final_open_exit_words,
                result.open_exit_word_count,
            ),
            "final_opened_locked_door_mask": _words_to_int(
                result.final_opened_locked_door_words,
                result.door_word_count,
            ),
            "final_triggered_trapdoor_mask": _words_to_int(
                result.final_triggered_trapdoor_words,
                result.door_word_count,
            ),
        }


# Public descriptive name for the v2.81 owner API.  Keep NativeTrace itself
# for source and third-party compatibility with the unified v2.79/v2.80 module.
NativeReplayAnalysis = NativeTrace


cdef tuple _inputs_to_tuple(const nv14_input *inputs, size_t count):
    cdef list result = []
    cdef size_t index
    cdef object trigger
    for index in range(count):
        trigger = (
            None
            if inputs[index].jump_trigger < 0
            else bool(inputs[index].jump_trigger)
        )
        result.append(
            (
                bool(inputs[index].left),
                bool(inputs[index].right),
                bool(inputs[index].jump),
                trigger,
            )
        )
    return tuple(result)


cdef tuple _flag_indices(const uint8_t *flags, size_t count):
    cdef list result = []
    cdef size_t index
    for index in range(count):
        if flags[index]:
            result.append(index)
    return tuple(result)


cdef tuple _missing_jump_frames(
    const uint8_t *flags,
    const size_t *frames,
    size_t count,
):
    cdef list result = []
    cdef size_t index
    for index in range(count):
        if flags[index]:
            result.append(frames[index])
    return tuple(result)


cdef dict _search_stats_dict(const nv14_search_stats *stats):
    return {
        "visited_nodes": stats.visited_nodes,
        "evaluated_leaves": stats.evaluated_leaves,
        "simulated_ticks": stats.simulated_ticks,
        "cloned_states": stats.cloned_states,
        "inactive_jump_prunes": stats.inactive_jump_prunes,
        "missed_jump_prunes": stats.missed_jump_prunes,
        "dead_prunes": stats.dead_prunes,
        "deduplicated_prunes": stats.deduplicated_prunes,
        "physics_prunes": stats.physics_prunes,
        "avoided_interaction_prunes": stats.avoided_interaction_prunes,
        "beam_width_prunes": stats.beam_width_prunes,
    }


cdef dict _search_result_dict(
    const nv14_search_result *result,
    _SearchMarshal marshal,
):
    return {
        "player": (
            _player_dict(&result.player)
            if result.has_player_snapshot
            else None
        ),
        "improved": bool(result.improved),
        "feasible": bool(result.feasible),
        "budget_exhausted": bool(result.budget_exhausted),
        "score": result.score,
        "best_inputs": _inputs_to_tuple(
            result.best_inputs,
            result.best_input_count,
        ),
        "missing_requirement_indices": _flag_indices(
            result.missing_requirements,
            result.missing_requirement_count,
        ),
        "violated_avoidance_indices": _flag_indices(
            result.violated_avoidances,
            result.violated_avoidance_count,
        ),
        "missing_jump_frames": _missing_jump_frames(
            result.missing_jumps,
            marshal.spec.required_jump_frames,
            result.missing_jump_count,
        ),
        "stats": _search_stats_dict(&result.stats),
    }


cdef dict _patch_stats_dict(const nv14_patch_stats *stats):
    return {
        "branches": stats.branches,
        "simulated_ticks": stats.simulated_ticks,
        "cloned_states": stats.cloned_states,
        "inactive_jump_prunes": stats.inactive_jump_prunes,
        "dead_prunes": stats.dead_prunes,
        "avoided_interaction_prunes": stats.avoided_interaction_prunes,
    }


cdef dict _patch_result_dict(const nv14_patch_result *result):
    cdef list candidates = []
    cdef size_t index
    cdef const nv14_patch_candidate_result *candidate
    for index in range(result.candidate_count):
        candidate = &result.candidates[index]
        candidates.append(
            {
                "player": (
                    _player_dict(&candidate.endpoint)
                    if candidate.has_endpoint
                    else None
                ),
                "feasible": bool(candidate.feasible),
                "has_endpoint": bool(candidate.has_endpoint),
                "dead": bool(candidate.dead),
                "inactive_jump_pruned": bool(candidate.inactive_jump_pruned),
                "avoided_interaction_pruned": bool(
                    candidate.avoided_interaction_pruned
                ),
                "score": candidate.score,
            }
        )
    return {
        "best_patch_index": (
            None if result.best_patch_index == (<size_t>-1)
            else result.best_patch_index
        ),
        "budget_exhausted": bool(result.budget_exhausted),
        "candidates": tuple(candidates),
        "stats": _patch_stats_dict(&result.stats),
    }


cdef dict _pattern_stats_dict(const nv14_pattern_search_stats *stats):
    return {
        "attempted_starts": stats.attempted_starts,
        "successful_starts": stats.successful_starts,
        "evaluated_candidates": stats.evaluated_candidates,
        "deduplicated_branches": stats.deduplicated_branches,
        "simulated_ticks": stats.simulated_ticks,
        "cloned_states": stats.cloned_states,
    }


cdef dict _pattern_result_dict(const nv14_pattern_search_result *result):
    cdef list candidates = []
    cdef list spans
    cdef size_t candidate_index
    cdef size_t span_index
    cdef const nv14_pattern_search_candidate *candidate
    for candidate_index in range(result.candidate_count):
        candidate = &result.candidates[candidate_index]
        spans = []
        for span_index in range(candidate.span_count):
            spans.append(
                (
                    candidate.spans[span_index].start_frame,
                    candidate.spans[span_index].length,
                )
            )
        candidates.append(
            {
                "spans": tuple(spans),
                "score": candidate.score,
                "player": _player_dict(&candidate.player),
            }
        )
    return {
        "candidates": tuple(candidates),
        "stats": _pattern_stats_dict(&result.stats),
    }


cdef str _native_error_text(nv14_error *error, nv14_status fallback):
    cdef const char *raw
    if error != NULL:
        raw = &error.message[0]
        if raw[0] != 0:
            return (<bytes>raw).decode("utf-8", "replace")
        if error.code != NV14_STATUS_OK:
            return _status_text(error.code)
    return _status_text(fallback)


cdef object _raise_search_status(
    nv14_search_status status,
    nv14_error *error,
    str operation,
):
    cdef str message
    if status == NV14_SEARCH_OUT_OF_MEMORY:
        raise MemoryError(f"{operation} exhausted memory")
    if status == NV14_SEARCH_INVALID_ARGUMENT:
        message = _native_error_text(error, NV14_STATUS_INVALID_ARGUMENT)
        raise ValueError(f"{operation}: {message}")
    if status == NV14_SEARCH_CORE_ERROR:
        if error != NULL and error.code != NV14_STATUS_OK:
            _raise_status(error.code, operation)
        raise RuntimeError(f"{operation}: native core error")
    if status == NV14_SEARCH_CANCELLED:
        raise KeyboardInterrupt(f"{operation} cancelled")
    raise RuntimeError(f"{operation}: native search status {<int>status}")


cdef class SearchSession:
    """Owned level and replay-prefix cache shared by every search kernel."""

    cdef nv14_level *_level
    cdef nv14_state *_prefix_state
    cdef size_t _prefix_frame
    cdef nv14_input *_cached_replay
    cdef size_t _cached_replay_count
    cdef bint _simulate_enemies
    cdef bint _searching
    cdef object _cancel_event
    cdef object _cancel_error

    def __cinit__(self):
        self._level = NULL
        self._prefix_state = NULL
        self._prefix_frame = 0
        self._cached_replay = NULL
        self._cached_replay_count = 0
        self._simulate_enemies = False
        self._searching = False
        self._cancel_event = None
        self._cancel_error = None

    def __init__(
        self,
        str level_string,
        *,
        bint simulate_enemies=False,
    ):
        cdef bytes encoded = level_string.encode("utf-8")
        cdef const char *level_bytes = <const char *>encoded
        cdef size_t level_length = <size_t>len(encoded)
        cdef nv14_level *level
        cdef nv14_error error
        if self._searching:
            raise RuntimeError(
                "a native search session cannot be reinitialised during a search"
            )
        memset(&error, 0, sizeof(nv14_error))
        with nogil:
            level = nv14_level_create(
                level_bytes,
                level_length,
                1 if simulate_enemies else 0,
                &error,
            )
        if level == NULL:
            _raise_create_error(&error, "parse native search level")
        nv14_state_destroy(self._prefix_state)
        nv14_level_release(self._level)
        PyMem_Free(self._cached_replay)
        self._level = level
        self._prefix_state = NULL
        self._prefix_frame = 0
        self._cached_replay = NULL
        self._cached_replay_count = 0
        self._simulate_enemies = simulate_enemies

    def __dealloc__(self):
        nv14_state_destroy(self._prefix_state)
        nv14_level_release(self._level)
        PyMem_Free(self._cached_replay)

    cdef int _guard_idle(self) except -1:
        if self._level == NULL:
            raise RuntimeError("uninitialised native search session")
        if self._searching:
            raise RuntimeError(
                "a native search session cannot run concurrent searches"
            )
        return 0

    cdef int _refresh_prefix(
        self,
        const nv14_input *replay,
        size_t replay_count,
        size_t prefix_frame,
    ) except -1:
        cdef size_t common_count
        cdef size_t first_difference = 0
        cdef size_t start_frame = 0
        cdef size_t step_count
        cdef size_t consumed = 0
        cdef bint cached_prefix_valid = False
        cdef nv14_input *new_replay = NULL
        cdef nv14_state *new_state = NULL
        cdef nv14_error error
        cdef nv14_step_result last_result
        cdef nv14_status status

        common_count = min(self._cached_replay_count, replay_count)
        while (
            first_difference < common_count
            and self._cached_replay[first_difference].left
                == replay[first_difference].left
            and self._cached_replay[first_difference].right
                == replay[first_difference].right
            and self._cached_replay[first_difference].jump
                == replay[first_difference].jump
            and self._cached_replay[first_difference].jump_trigger
                == replay[first_difference].jump_trigger
        ):
            first_difference += 1
        if (
            first_difference == common_count
            and self._cached_replay_count == replay_count
        ):
            first_difference = <size_t>-1
        if (
            self._prefix_state != NULL
            and prefix_frame >= self._prefix_frame
            and first_difference >= self._prefix_frame
        ):
            cached_prefix_valid = True

        if replay_count > 0:
            new_replay = <nv14_input *>_checked_alloc(
                replay_count,
                sizeof(nv14_input),
                "native replay cache",
            )
            memcpy(new_replay, replay, replay_count * sizeof(nv14_input))
        if cached_prefix_valid and prefix_frame == self._prefix_frame:
            PyMem_Free(self._cached_replay)
            self._cached_replay = new_replay
            self._cached_replay_count = replay_count
            return 0

        memset(&error, 0, sizeof(nv14_error))
        if cached_prefix_valid:
            new_state = nv14_state_clone(self._prefix_state, &error)
            start_frame = self._prefix_frame
        else:
            new_state = nv14_state_create(self._level, &error)
            start_frame = 0
        if new_state == NULL:
            PyMem_Free(new_replay)
            _raise_create_error(
                &error,
                (
                    "clone native prefix search state"
                    if cached_prefix_valid
                    else "create native prefix search state"
                ),
            )
        step_count = prefix_frame - start_frame
        memset(&last_result, 0, sizeof(nv14_step_result))
        status = nv14_state_step_many(
            new_state,
            replay + start_frame,
            step_count,
            0,
            0,
            &consumed,
            &last_result,
        )
        if (
            status != NV14_STATUS_OK
            or consumed != step_count
            or last_result.unsupported
        ):
            nv14_state_destroy(new_state)
            PyMem_Free(new_replay)
            if status == NV14_STATUS_OK:
                status = NV14_STATUS_UNSUPPORTED_OBJECTS
            _raise_status(status, "simulate native search prefix")

        nv14_state_destroy(self._prefix_state)
        PyMem_Free(self._cached_replay)
        self._prefix_state = new_state
        self._prefix_frame = prefix_frame
        self._cached_replay = new_replay
        self._cached_replay_count = replay_count
        return 0

    cdef void _start(self, object cancel_event) except *:
        self._searching = True
        self._cancel_event = cancel_event
        self._cancel_error = None

    cdef void _finish(self):
        self._searching = False
        self._cancel_event = None

    cdef object _take_cancel_error(self):
        cdef object error = self._cancel_error
        self._cancel_error = None
        return error

    def evaluate_replay(self, frames, *, trace_stride=1):
        cdef nv14_input *inputs = NULL
        cdef size_t input_count = 0
        cdef size_t native_stride
        cdef nv14_error error
        cdef nv14_replay_trace_status status
        cdef NativeTrace trace
        cdef nv14_replay_trace_result *trace_result
        self._guard_idle()
        _as_size(trace_stride, &native_stride, "trace_stride")
        if native_stride < 1:
            raise ValueError("trace_stride must be positive")
        _marshal_inputs(
            frames,
            &inputs,
            &input_count,
            "native replay trace",
            True,
        )
        trace = NativeTrace()
        trace_result = trace.pointer()
        memset(&error, 0, sizeof(nv14_error))
        self._start(None)
        try:
            with nogil:
                status = nv14_replay_trace_run(
                    self._level,
                    inputs,
                    input_count,
                    native_stride,
                    trace_result,
                    &error,
                )
            if status == NV14_REPLAY_TRACE_OK:
                return trace
            if status == NV14_REPLAY_TRACE_OUT_OF_MEMORY:
                raise MemoryError("native replay trace exhausted memory")
            if status == NV14_REPLAY_TRACE_INVALID_ARGUMENT:
                raise ValueError(
                    "evaluate native replay trace: "
                    + _native_error_text(&error, NV14_STATUS_INVALID_ARGUMENT)
                )
            if error.code != NV14_STATUS_OK:
                _raise_status(error.code, "evaluate native replay trace")
            raise RuntimeError("evaluate native replay trace: native core error")
        finally:
            self._finish()
            PyMem_Free(inputs)

    def search(self, frames, payload):
        cdef _SearchMarshal marshal
        cdef nv14_search_result result
        cdef nv14_error error
        cdef nv14_search_status status
        cdef object cancel_error
        self._guard_idle()
        marshal = _SearchMarshal()
        marshal.load(frames, payload)
        self._refresh_prefix(
            marshal.spec.replay,
            marshal.spec.replay_count,
            marshal.spec.mutable_frames[0],
        )
        marshal.spec.prefix_state = self._prefix_state
        marshal.spec.prefix_frame = self._prefix_frame
        marshal.spec.cancel = _cancel_search
        marshal.spec.cancel_userdata = <void *><PyObject *>self
        marshal.spec.cancel_poll_interval = 16384
        memset(&result, 0, sizeof(nv14_search_result))
        if not nv14_search_result_init(&result, sizeof(nv14_search_result)):
            raise RuntimeError("initialise native search result")
        memset(&error, 0, sizeof(nv14_error))
        self._start(None)
        try:
            with nogil:
                status = nv14_search_run(
                    self._level,
                    &marshal.spec,
                    &result,
                    &error,
                )
            cancel_error = self._take_cancel_error()
            if cancel_error is not None:
                raise cancel_error
            if status != NV14_SEARCH_OK:
                _raise_search_status(status, &error, "run native search")
            return _search_result_dict(&result, marshal)
        finally:
            self._finish()
            nv14_search_result_destroy(&result)

    def evaluate_patches(self, frames, payload, cancel_event=None):
        cdef _PatchMarshal marshal
        cdef nv14_patch_result result
        cdef nv14_error error
        cdef nv14_search_status status
        cdef object cancel_error
        cdef size_t patch_index
        cdef size_t first_assignment
        cdef size_t prefix_frame
        self._guard_idle()
        marshal = _PatchMarshal()
        marshal.load(frames, payload)
        if marshal.spec.patch_count != 0:
            first_assignment = marshal.spec.patches[0].first_assignment
            prefix_frame = marshal.spec.assignments[first_assignment].frame
            for patch_index in range(1, marshal.spec.patch_count):
                first_assignment = marshal.spec.patches[patch_index].first_assignment
                if marshal.spec.assignments[first_assignment].frame < prefix_frame:
                    prefix_frame = marshal.spec.assignments[first_assignment].frame
            if (
                marshal.spec.required_jump_count != 0
                and marshal.spec.required_jump_frames[0] < prefix_frame
            ):
                prefix_frame = marshal.spec.required_jump_frames[0]
            self._refresh_prefix(
                marshal.spec.replay,
                marshal.spec.replay_count,
                prefix_frame,
            )
            marshal.spec.prefix_state = self._prefix_state
            marshal.spec.prefix_frame = self._prefix_frame
        marshal.spec.cancel = _cancel_search
        marshal.spec.cancel_userdata = <void *><PyObject *>self
        marshal.spec.cancel_poll_interval = 16384
        memset(&result, 0, sizeof(nv14_patch_result))
        if not nv14_patch_result_init(&result, sizeof(nv14_patch_result)):
            raise RuntimeError("initialise native patch result")
        memset(&error, 0, sizeof(nv14_error))
        self._start(cancel_event)
        try:
            with nogil:
                status = nv14_patch_run(
                    self._level,
                    &marshal.spec,
                    &result,
                    &error,
                )
            cancel_error = self._take_cancel_error()
            if cancel_error is not None:
                raise cancel_error
            if status != NV14_SEARCH_OK:
                _raise_search_status(
                    status,
                    &error,
                    "run native patch evaluation",
                )
            return _patch_result_dict(&result)
        finally:
            self._finish()
            nv14_patch_result_destroy(&result)

    def search_patterns(self, frames, payload, cancel_event=None):
        cdef _PatternMarshal marshal
        cdef nv14_pattern_search_result result
        cdef nv14_error error
        cdef nv14_search_status status
        cdef object cancel_error
        self._guard_idle()
        marshal = _PatternMarshal()
        marshal.load(frames, payload)
        self._refresh_prefix(
            marshal.spec.replay,
            marshal.spec.replay_count,
            marshal.spec.range_start,
        )
        marshal.spec.prefix_state = self._prefix_state
        marshal.spec.prefix_frame = self._prefix_frame
        marshal.spec.cancel = _cancel_search
        marshal.spec.cancel_userdata = <void *><PyObject *>self
        marshal.spec.cancel_poll_interval = 16384
        memset(&result, 0, sizeof(nv14_pattern_search_result))
        if not nv14_pattern_search_result_init(
            &result,
            sizeof(nv14_pattern_search_result),
        ):
            raise RuntimeError("initialise native pattern-search result")
        memset(&error, 0, sizeof(nv14_error))
        self._start(cancel_event)
        try:
            with nogil:
                status = nv14_pattern_search_run(
                    self._level,
                    &marshal.spec,
                    &result,
                    &error,
                )
            cancel_error = self._take_cancel_error()
            if cancel_error is not None:
                raise cancel_error
            if status != NV14_SEARCH_OK:
                _raise_search_status(
                    status,
                    &error,
                    "run native pattern search",
                )
            return _pattern_result_dict(&result)
        finally:
            self._finish()
            nv14_pattern_search_result_destroy(&result)


cdef int _cancel_search_with_gil(PyObject *userdata) noexcept:
    cdef SearchSession session
    cdef object error
    session = <SearchSession><object>userdata
    try:
        PyErr_CheckSignals()
        if (
            session._cancel_event is not None
            and bool(session._cancel_event.is_set())
        ):
            return 1
    except BaseException as error:
        session._cancel_error = error
        return 1
    return 0


cdef int _cancel_search(void *userdata) noexcept nogil:
    with gil:
        return _cancel_search_with_gil(<PyObject *>userdata)


def search_backend_info():
    """Return ABI metadata for search APIs in this unified extension."""
    return {
        "available": True,
        "wrapper_api": 8,
        "search_abi": NV14_SEARCH_ABI_VERSION,
        "patch_abi": NV14_PATCH_ABI_VERSION,
        "trace_abi": NV14_REPLAY_TRACE_ABI_VERSION,
        "analysis_abi": NV14_REPLAY_ANALYSIS_ABI_VERSION,
        "core_abi": NV14_CORE_ABI_VERSION,
        "implementation": "cython-unified-native",
        "strict_fp": bool(nv14_wrapper_strict_fp()),
    }


cdef extern from "nv14_endpoint.h":
    ctypedef struct nv14_endpoint_atom:
        size_t index
        double x, y
        uint8_t kind, has_position
    ctypedef struct nv14_endpoint_group:
        size_t first, count
    ctypedef struct nv14_endpoint_jump:
        int64_t frame
        double x, y
    ctypedef struct nv14_endpoint_jump_requirement:
        double region[4]
        size_t start, end
    ctypedef struct nv14_endpoint_plan:
        size_t target_frame, arrival_start
        uint8_t earliest, has_region, has_circle
        uint8_t velocity_axis, velocity_min
        size_t velocity_start, velocity_end
        double lower[4]
        double upper[4]
        double region[4]
        double circle[3]
        nv14_endpoint_atom *atoms
        nv14_endpoint_group *required
        nv14_endpoint_group *avoided
        size_t required_count, avoided_count
        nv14_endpoint_atom *targets
        size_t target_count
        uint8_t has_jump_region
        double jump_region[4]
        size_t jump_start, jump_end
        nv14_endpoint_jump prefix_jump
        nv14_endpoint_jump_requirement *required_jumps
        size_t required_jump_count
        uint32_t *required_drones
        size_t required_drone_count
        size_t *drone_starts
        size_t *drone_ends
        uint32_t *required_guards
        size_t required_guard_count, guard_start, guard_end
        uint32_t *forbidden_drones
        size_t forbidden_drone_count, no_drone_start, no_drone_end
    ctypedef struct nv14_endpoint_result:
        nv14_state *state
        uint8_t *events
        int64_t terminal_frame
        uint8_t terminal_dead, eligible, needs_reference
        nv14_endpoint_jump jump
        nv14_endpoint_jump *jump_events
        int64_t *drone_frames
        int64_t *guard_frames
        int64_t *forbidden_drone_frames
        double pre_x, pre_y
        uint8_t has_pre_position
    nv14_status nv14_endpoint_scan(
        const nv14_endpoint_plan *, const nv14_state *,
        const uint8_t *, size_t, nv14_endpoint_result *,
    ) noexcept nogil



# Route-scale Auto mutations run in the same Cython module as input packing.
# Random decisions still use the caller's Python Random object so native and
# reference searches consume the same random stream and remain reproducible.
def route_structural_propose(str name, tuple parent, object rng, int start, int end):
    """Return a route-scale candidate, or None (zero extra simulations)."""
    cdef Py_ssize_t count = len(parent), i, j, k, left, right, seam, new_seam
    cdef int d, direction, shift, width, destination, length, limit
    cdef bytes packed
    cdef const unsigned char[:] src
    cdef unsigned char[:] dst
    cdef object choices = [], chosen, obj
    cdef list result
    cdef bytearray updated
    cdef bint modified = False
    if not (0 <= start <= end < count):
        raise ValueError('invalid route mutation range')
    packed, _ = population_input_key(parent)
    src = packed
    updated = bytearray(packed)
    dst = updated
    if name == 'direction-flip':
        i = start
        while i <= end:
            d = (1 if src[i] & 2 else 0) - (1 if src[i] & 1 else 0)
            j = i + 1
            while j <= end and (1 if src[j] & 2 else 0) - (1 if src[j] & 1 else 0) == d:
                j += 1
            if d != 0 and j - i >= 8:
                choices.append((i, j, d))
            i = j
        if not choices:
            return None
        left, right, direction = rng.choice(choices)
        if right - left > 32 and rng.randrange(2):
            length = rng.randint(16, right - left)
            left = rng.randint(left, right - length)
            right = left + length
        for i in range(left, right):
            dst[i] = (src[i] & 4) | (1 if direction > 0 else 2) | 16
    elif name in ('gap-repair', 'direction-simplify'):
        limit = 6 if name == 'gap-repair' else 12
        for i in range(start + 1, end):
            direction = (1 if src[i-1] & 2 else 0) - (1 if src[i-1] & 1 else 0)
            if direction == 0 or (1 if src[i] & 2 else 0) - (1 if src[i] & 1 else 0) == direction:
                continue
            j = i + 1
            while j <= end and ((1 if src[j] & 2 else 0) - (1 if src[j] & 1 else 0)) != direction and j - i < limit:
                j += 1
            if j <= end and (1 if src[j] & 2 else 0) - (1 if src[j] & 1 else 0) == direction and j > i:
                if name == 'gap-repair':
                    modified = False
                    for k in range(i, j):
                        if (1 if src[k] & 2 else 0) - (1 if src[k] & 1 else 0) != 0:
                            modified = True
                            break
                    if modified:
                        continue
                choices.append((i, j, direction))
        if not choices:
            return None
        left, right, direction = rng.choice(choices)
        for i in range(left, right):
            dst[i] = (src[i] & 4) | (1 if direction < 0 else 2) | 16
    elif name == 'boundary-shift':
        for i in range(start + 1, end + 1):
            if ((1 if src[i-1] & 2 else 0) - (1 if src[i-1] & 1 else 0)) != ((1 if src[i] & 2 else 0) - (1 if src[i] & 1 else 0)):
                choices.append(i)
        if not choices:
            return None
        seam = rng.choice(choices)
        shift = rng.choice((-96, -64, -32, -16, -8, 8, 16, 32, 64, 96))
        new_seam = max(start + 1, min(end + 1, seam + shift))
        if new_seam == seam:
            return None
        k = seam - 1 if new_seam > seam else seam
        direction = (1 if src[k] & 2 else 0) - (1 if src[k] & 1 else 0)
        for i in range(min(seam, new_seam), max(seam, new_seam)):
            dst[i] = (src[i] & 4) | (1 if direction < 0 else 2 if direction > 0 else 0) | 16
    elif name == 'jump-rewrite':
        i = start
        while i <= end:
            if not src[i] & 4 or (i > 0 and src[i-1] & 4):
                i += 1
                continue
            j = i + 1
            while j <= end and src[j] & 4:
                j += 1
            choices.append((i, j))
            i = j
        if not choices:
            return None
        left, right = rng.choice(choices)
        if rng.randrange(4) == 0:
            for i in range(left, right):
                dst[i] = (src[i] & 3) | 16
        else:
            width = right - left
            destination = max(start, min(end + 1 - width,
                                         left + rng.choice((-32, -16, -8, 8, 16, 32))))
            if destination == left:
                return None
            for i in range(left, right):
                dst[i] = (src[i] & 3) | 16
            for i in range(destination, destination + width):
                dst[i] = (dst[i] & 3) | 4 | 16
    elif name == 'passage-rewrite':
        for i in range(start, end + 1):
            if src[i] & 4 and (i == 0 or not src[i - 1] & 4):
                choices.append(i)
        if len(choices) < 2:
            return None
        left, right = sorted(rng.sample(choices, 2))
        if right - left < 8:
            return None
        d = rng.choice((-1, 0, 1))
        for i in range(left, right):
            dst[i] = (src[i] & 4) | (1 if d < 0 else 2 if d > 0 else 0) | 16
    else:
        raise ValueError('unknown native route mutation operator')
    if updated == packed:
        return None
    from nv14_engine import InputFrame
    result = list(parent)
    for i in range(start, end + 1):
        if src[i] != dst[i]:
            result[i] = InputFrame(bool(dst[i] & 1), bool(dst[i] & 2), bool(dst[i] & 4), None)
    return tuple(result)


def route_crossover_seam(NativeTrace parent, NativeTrace donor, object seams):
    """Find the same closest compatible seam as the Python reference in C."""
    cdef size_t pi, di
    cdef int pa_status, pb_status
    cdef nv14_replay_trace_point pa, pb
    cdef double dx, dy, dvx, dvy, distance, velocity, score
    cdef double best_score = 1e300
    cdef object best_seam = None
    cdef object seam
    cdef uint64_t tick
    for seam in seams:
        tick = <uint64_t>seam - 1
        with nogil:
            pa_status = nv14_replay_trace_find_point_index(&parent._result, tick, &pi)
            pb_status = nv14_replay_trace_find_point_index(&donor._result, tick, &di)
        if pa_status != 1 or pb_status != 1:
            continue
        pa = parent._result.trace[pi]
        pb = donor._result.trace[di]
        if pa.dead or pb.dead or pa.in_air != pb.in_air or pa.player_state != pb.player_state:
            continue
        dx = pa.x - pb.x
        dy = pa.y - pb.y
        distance = dx * dx + dy * dy
        dvx = pa.vx - pb.vx
        dvy = pa.vy - pb.vy
        velocity = dvx * dvx + dvy * dvy
        if distance > 576.0 or velocity > 2.25:
            continue
        score = distance + 20.0 * velocity
        if score < best_score:
            best_score = score
            best_seam = seam
    return best_seam

def population_input_key(tuple frames, tuple source=(), bytes mutable=b""):
    """Pack inputs and, when supplied, validate bounds/count edits in one pass.

    Unchanged immutable InputFrame objects take an identity comparison. The
    lossless byte format remains identical to population checkpoint format 1.
    """
    cdef Py_ssize_t count = len(frames), index, edits = 0
    cdef bint checked = len(source) != 0 or len(mutable) != 0
    cdef object frame
    cdef object original
    cdef nv14_input item
    cdef bytes key = PyBytes_FromStringAndSize(NULL, count)
    cdef unsigned char *output = <unsigned char *>PyBytes_AS_STRING(key)
    cdef const unsigned char *allowed = <const unsigned char *>PyBytes_AS_STRING(mutable)
    if checked and (len(source) != count or len(mutable) != count):
        raise ValueError("population candidate changed the fixed replay length")
    for index in range(count):
        frame = frames[index]
        if checked:
            original = source[index]
            if frame is not original and frame != original:
                if not allowed[index]:
                    raise ValueError("population candidate changed an input outside the editable ranges")
                edits += 1
        _fill_input(frame, &item)
        output[index] = (item.left | (item.right << 1) | (item.jump << 2)
                         | (16 if item.jump_trigger < 0 else (item.jump_trigger << 3)))
    return key, edits


cdef int _fill_endpoint_atom(object value, nv14_endpoint_atom *atom) except -1:
    cdef int kind
    if len(value) != 4:
        raise ValueError("endpoint atoms require kind, index, x, y")
    kind = _operator.index(value[0])
    if kind < 0 or kind > 5:
        raise ValueError("invalid endpoint interaction kind")
    atom.kind = <uint8_t>kind
    _as_size(value[1], &atom.index, "endpoint interaction index")
    atom.has_position = value[2] is not None and value[3] is not None
    atom.x = float(value[2]) if atom.has_position else 0.0
    atom.y = float(value[3]) if atom.has_position else 0.0
    return 0


cdef class NativeEndpointPlan:
    """Immutable compiled goal; one native call scans a candidate's ticks."""
    cdef nv14_endpoint_plan _plan
    cdef bint _initialised
    cdef bint _construction_started

    def __cinit__(self):
        memset(&self._plan, 0, sizeof(nv14_endpoint_plan))
        self._initialised = False
        self._construction_started = False

    def __init__(self, *, target_frame, arrival_start=0, earliest=False,
                 windows, region=None, circle=None, required=(), avoided=(), targets=(),
                 jump_region=None, jump_frames=None,
                 required_drones=(), drone_frames=None,
                 required_guards=(), guard_frames=None,
                 forbidden_drones=(), no_drone_frames=None, drone_requirements=(),
                 jump_requirements=(), velocity_frames=None, velocity_objective=None):
        cdef Py_ssize_t i
        cdef size_t cursor = 0
        cdef nv14_endpoint_group *group
        if self._construction_started:
            raise RuntimeError("native endpoint plan is already initialised")
        self._construction_started = True
        _as_size(target_frame, &self._plan.target_frame, "endpoint target frame")
        _as_size(arrival_start, &self._plan.arrival_start, "endpoint arrival start")
        if self._plan.arrival_start > self._plan.target_frame:
            raise ValueError("endpoint arrival start exceeds deadline")
        self._plan.earliest = bool(earliest)
        if velocity_frames is not None:
            if (earliest or targets or circle is not None
                    or velocity_objective not in ("min-vx", "max-vx", "min-vy", "max-vy")
                    or len(velocity_frames) != 2):
                raise ValueError("invalid native velocity interval objective")
            _as_size(velocity_frames[0], &self._plan.velocity_start, "velocity start")
            _as_size(velocity_frames[1], &self._plan.velocity_end, "velocity end")
            if not self._plan.velocity_start <= self._plan.velocity_end <= self._plan.target_frame:
                raise ValueError("velocity interval lies outside endpoint horizon")
            self._plan.velocity_axis = 2 if velocity_objective.endswith("vx") else 3
            self._plan.velocity_min = velocity_objective.startswith("min-")
        elif velocity_objective is not None:
            raise ValueError("velocity objective requires an interval")
        if len(windows) != 4 or any(len(pair) != 2 for pair in windows):
            raise ValueError("endpoint needs four inclusive windows")
        for i in range(4):
            self._plan.lower[i], self._plan.upper[i] = windows[i]
        if region is not None and circle is not None:
            raise ValueError("endpoint region and circle are mutually exclusive")
        if region is not None:
            if len(region) != 4:
                raise ValueError("endpoint region needs four bounds")
            self._plan.has_region = 1
            for i in range(4):
                self._plan.region[i] = region[i]
        if circle is not None:
            if (len(circle) != 3 or not all(math.isfinite(v) for v in circle)
                    or circle[2] <= 0):
                raise ValueError("endpoint circle needs finite X,Y and positive radius")
            self._plan.has_circle = 1
            for i in range(3):
                self._plan.circle[i] = circle[i]
        self._plan.prefix_jump.frame = -1
        if jump_frames is not None and jump_region is None:
            raise ValueError("jump frames require a jump region")
        if jump_region is not None:
            if (len(jump_region) != 4 or not all(math.isfinite(v) for v in jump_region)
                    or jump_region[0] > jump_region[1] or jump_region[2] > jump_region[3]):
                raise ValueError("jump region needs four finite ordered bounds")
            self._plan.has_jump_region = 1
            for i in range(4):
                self._plan.jump_region[i] = jump_region[i]
            if jump_frames is None:
                jump_frames = (0, target_frame)
            if len(jump_frames) != 2:
                raise ValueError("jump frames need two inclusive bounds")
            _as_size(jump_frames[0], &self._plan.jump_start, "jump start")
            _as_size(jump_frames[1], &self._plan.jump_end, "jump end")
            if self._plan.jump_start > self._plan.jump_end or self._plan.jump_end > self._plan.target_frame:
                raise ValueError("jump frames must be ordered and within the deadline")
        jump_requirements = tuple(jump_requirements)
        if jump_requirements:
            if jump_region is not None:
                raise ValueError("cannot mix legacy and independent jump requirements")
            self._plan.required_jump_count = len(jump_requirements)
            self._plan.required_jumps = <nv14_endpoint_jump_requirement *>_checked_alloc(
                len(jump_requirements), sizeof(nv14_endpoint_jump_requirement), "jump requirements")
            for i, (bounds, interval) in enumerate(jump_requirements):
                if (len(bounds) != 4 or not all(math.isfinite(v) for v in bounds)
                        or bounds[0] > bounds[1] or bounds[2] > bounds[3]):
                    raise ValueError("jump region needs four finite ordered bounds")
                for j in range(4):
                    self._plan.required_jumps[i].region[j] = bounds[j]
                if len(interval) != 2:
                    raise ValueError("jump frames need two inclusive bounds")
                _as_size(interval[0], &self._plan.required_jumps[i].start, "jump start")
                _as_size(interval[1], &self._plan.required_jumps[i].end, "jump end")
                if (self._plan.required_jumps[i].start > self._plan.required_jumps[i].end
                        or self._plan.required_jumps[i].end > self._plan.target_frame):
                    raise ValueError("jump frames must be ordered and within the deadline")
        required_drones = tuple(required_drones)
        if drone_frames is not None and not required_drones:
            raise ValueError("drone detection frames require a drone")
        drone_requirements = tuple(drone_requirements)
        if required_drones:
            if drone_requirements:
                raise ValueError("cannot mix timed and shared drone requirements")
            if drone_frames is None: drone_frames = (0, target_frame)
            drone_requirements = tuple((index, drone_frames) for index in required_drones)
        if drone_requirements:
            self._plan.required_drone_count = len(drone_requirements)
            self._plan.required_drones = <uint32_t *>_checked_alloc(len(drone_requirements), sizeof(uint32_t), "drone requirements")
            self._plan.drone_starts = <size_t *>_checked_alloc(len(drone_requirements), sizeof(size_t), "drone starts")
            self._plan.drone_ends = <size_t *>_checked_alloc(len(drone_requirements), sizeof(size_t), "drone ends")
            for i in range(len(drone_requirements)):
                index, interval = drone_requirements[i]
                if not isinstance(index, int) or index < 0 or index > 0xffffffff:
                    raise ValueError("invalid drone load index")
                if len(interval) != 2:
                    raise ValueError("drone detection frames need two bounds")
                _as_size(interval[0], &self._plan.drone_starts[i], "drone start")
                _as_size(interval[1], &self._plan.drone_ends[i], "drone end")
                if self._plan.drone_starts[i] > self._plan.drone_ends[i] or self._plan.drone_ends[i] > self._plan.target_frame:
                    raise ValueError("drone detection frames outside endpoint")
                self._plan.required_drones[i] = index
        required_guards = tuple(required_guards)
        if guard_frames is not None and not required_guards:
            raise ValueError("floorguard detection frames require a floorguard")
        if required_guards:
            if guard_frames is None: guard_frames = (0, target_frame)
            if len(guard_frames) != 2:
                raise ValueError("floorguard detection frames need two bounds")
            _as_size(guard_frames[0], &self._plan.guard_start, "floorguard start")
            _as_size(guard_frames[1], &self._plan.guard_end, "floorguard end")
            if self._plan.guard_start > self._plan.guard_end or self._plan.guard_end > self._plan.target_frame:
                raise ValueError("floorguard detection frames outside endpoint")
            self._plan.required_guard_count = len(required_guards)
            self._plan.required_guards = <uint32_t *>_checked_alloc(len(required_guards), sizeof(uint32_t), "floorguard requirements")
            for i in range(len(required_guards)):
                if not isinstance(required_guards[i], int) or required_guards[i] < 0 or required_guards[i] > 0xffffffff:
                    raise ValueError("invalid floorguard load index")
                self._plan.required_guards[i] = required_guards[i]
        forbidden_drones = tuple(forbidden_drones)
        if no_drone_frames is not None and not forbidden_drones:
            raise ValueError("no-drone frames require a selected drone")
        if forbidden_drones:
            if no_drone_frames is None: no_drone_frames = (0, target_frame)
            if len(no_drone_frames) != 2:
                raise ValueError("no-drone frames need two bounds")
            _as_size(no_drone_frames[0], &self._plan.no_drone_start, "no-drone start")
            _as_size(no_drone_frames[1], &self._plan.no_drone_end, "no-drone end")
            if self._plan.no_drone_start > self._plan.no_drone_end or self._plan.no_drone_end > self._plan.target_frame:
                raise ValueError("no-drone frames outside endpoint")
            self._plan.forbidden_drone_count = len(forbidden_drones)
            self._plan.forbidden_drones = <uint32_t *>_checked_alloc(len(forbidden_drones), sizeof(uint32_t), "forbidden drones")
            for i in range(len(forbidden_drones)):
                if not isinstance(forbidden_drones[i], int) or forbidden_drones[i] < 0 or forbidden_drones[i] > 0xffffffff:
                    raise ValueError("invalid forbidden drone load index")
                self._plan.forbidden_drones[i] = forbidden_drones[i]
        required = tuple(tuple(items) for items in required)
        avoided = tuple(tuple(items) for items in avoided)
        targets = tuple(targets)
        groups = required + avoided
        atoms = tuple(atom for items in groups for atom in items)
        self._plan.required_count = len(required)
        self._plan.avoided_count = len(avoided)
        self._plan.target_count = len(targets)
        if atoms:
            self._plan.atoms = <nv14_endpoint_atom *>_checked_alloc(len(atoms), sizeof(nv14_endpoint_atom), "endpoint atoms")
        if required:
            self._plan.required = <nv14_endpoint_group *>_checked_alloc(len(required), sizeof(nv14_endpoint_group), "endpoint requirements")
        if avoided:
            self._plan.avoided = <nv14_endpoint_group *>_checked_alloc(len(avoided), sizeof(nv14_endpoint_group), "endpoint avoidances")
        if targets:
            self._plan.targets = <nv14_endpoint_atom *>_checked_alloc(len(targets), sizeof(nv14_endpoint_atom), "endpoint targets")
        for i in range(len(atoms)):
            _fill_endpoint_atom(atoms[i], &self._plan.atoms[i])
        for i in range(len(groups)):
            group = (&self._plan.required[i] if i < len(required)
                     else &self._plan.avoided[i - len(required)])
            group.first, group.count = cursor, len(groups[i])
            cursor += group.count
        for i in range(len(targets)):
            _fill_endpoint_atom(targets[i], &self._plan.targets[i])
        self._initialised = True

    def __dealloc__(self):
        PyMem_Free(self._plan.required_jumps)
        PyMem_Free(self._plan.atoms)
        PyMem_Free(self._plan.required)
        PyMem_Free(self._plan.avoided)
        PyMem_Free(self._plan.targets)
        PyMem_Free(self._plan.required_drones)
        PyMem_Free(self._plan.drone_starts)
        PyMem_Free(self._plan.drone_ends)
        PyMem_Free(self._plan.required_guards)
        PyMem_Free(self._plan.forbidden_drones)

    def scan(self, NativeState prefix not None, bytes inputs not None,
             jump_event=None, prefix_frames=None, with_pre_position=False,
             with_drone_detection=False, with_floorguard_detection=False,
             with_no_drone_detection=False, with_jump_events=False):
        cdef nv14_endpoint_plan plan = self._plan
        cdef nv14_endpoint_result result
        cdef nv14_status status
        cdef size_t count = len(inputs), i
        cdef const uint8_t *data = <const uint8_t *>PyBytes_AS_STRING(inputs)
        cdef nv14_state *selected
        memset(&result, 0, sizeof(nv14_endpoint_result))
        if not self._initialised:
            raise RuntimeError("native endpoint plan is not initialised")
        if prefix_frames is not None:
            _as_size(prefix_frames, &plan.target_frame, "prefix frame count")
            if plan.target_frame == 0 or plan.target_frame > self._plan.target_frame + 1:
                raise ValueError("prefix frame count must be within the endpoint horizon")
            plan.target_frame -= 1
            plan.earliest = 0
            plan.velocity_axis = 0
        if jump_event is not None:
            if (not plan.has_jump_region or len(jump_event) != 3
                    or not isinstance(jump_event[0], int) or isinstance(jump_event[0], bool)
                    or not plan.jump_start <= jump_event[0] <= plan.jump_end
                    or jump_event[0] >= prefix.frame
                    or not all(math.isfinite(v) for v in jump_event[1:])
                    or not plan.jump_region[0] <= jump_event[1] <= plan.jump_region[1]
                    or not plan.jump_region[2] <= jump_event[2] <= plan.jump_region[3]):
                raise ValueError("invalid cached prefix jump event")
            plan.prefix_jump.frame, plan.prefix_jump.x, plan.prefix_jump.y = jump_event
        if plan.target_frame >= count:
            raise ValueError("endpoint deadline lies outside replay")
        for i in range(count):
            if data[i] > 31:
                raise ValueError("invalid packed endpoint input")
        if self._plan.required_drone_count:
            result.drone_frames = <int64_t *>_checked_alloc(self._plan.required_drone_count, sizeof(int64_t), "drone events")
        if self._plan.required_guard_count:
            result.guard_frames = <int64_t *>_checked_alloc(self._plan.required_guard_count, sizeof(int64_t), "floorguard events")
        if self._plan.forbidden_drone_count:
            result.forbidden_drone_frames = <int64_t *>_checked_alloc(self._plan.forbidden_drone_count, sizeof(int64_t), "forbidden drone events")
        if self._plan.target_count:
            result.events = <uint8_t *>_checked_alloc(self._plan.target_count, 1, "endpoint events")
        try:
            if self._plan.required_jump_count:
                result.jump_events = <nv14_endpoint_jump *>_checked_alloc(
                    self._plan.required_jump_count, sizeof(nv14_endpoint_jump), "jump events")
            with nogil:
                status = nv14_endpoint_scan(&plan, prefix._handle, data, count, &result)
            if status != NV14_STATUS_OK:
                _raise_status(status, "scan native population endpoint")
            PyErr_CheckSignals()
            event_indices = tuple(i for i in range(self._plan.target_count) if result.events[i])
            selected = result.state
            result.state = NULL  # _from_handle owns cleanup, including on failure
            state = NativeState._from_handle(prefix._level, selected)
            output = (state, event_indices, bool(result.eligible), result.terminal_frame,
                      bool(result.terminal_dead),
                      None if result.jump.frame < 0 else (result.jump.frame, result.jump.x, result.jump.y),
                      bool(result.needs_reference))
            if with_pre_position:
                output += (((result.pre_x, result.pre_y),)
                           if result.has_pre_position else (None,))
            if with_drone_detection:
                output += (tuple(None if result.drone_frames[i] < 0 else result.drone_frames[i]
                                 for i in range(self._plan.required_drone_count)),)
            if with_floorguard_detection:
                output += (tuple(None if result.guard_frames[i] < 0 else result.guard_frames[i]
                                 for i in range(self._plan.required_guard_count)),)
            if with_no_drone_detection:
                output += (tuple(None if result.forbidden_drone_frames[i] < 0 else result.forbidden_drone_frames[i]
                                 for i in range(self._plan.forbidden_drone_count)),)
            if with_jump_events:
                output += (tuple(None if result.jump_events[i].frame < 0 else
                                 (result.jump_events[i].frame, result.jump_events[i].x,
                                  result.jump_events[i].y)
                                 for i in range(self._plan.required_jump_count)),)
            return output
        finally:
            PyMem_Free(result.jump_events)
            nv14_state_destroy(result.state)
            PyMem_Free(result.events)
            PyMem_Free(result.drone_frames)
            PyMem_Free(result.guard_frames)
            PyMem_Free(result.forbidden_drone_frames)
