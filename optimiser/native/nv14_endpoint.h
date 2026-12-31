#ifndef NV14_ENDPOINT_H
#define NV14_ENDPOINT_H

#include "nv14_core.h"

/* A compiled, immutable endpoint plan. Indices are static-state indices for
 * gold/exits and serialized load indices for doors; they are never bit counts. */
typedef struct nv14_endpoint_atom {
    size_t index;
    double x, y;
    uint8_t kind; /* gold, exit switch, locked door, trapdoor, exit door */
    uint8_t has_position;
} nv14_endpoint_atom;

typedef struct nv14_endpoint_group {
    size_t first, count;
} nv14_endpoint_group;

/* Evaluator history, separate from the physical state/key. frame=-1 means missing. */
typedef struct nv14_endpoint_jump {
    int64_t frame;
    double x, y;
} nv14_endpoint_jump;

typedef struct nv14_endpoint_jump_requirement {
    double region[4];
    size_t start, end;
} nv14_endpoint_jump_requirement;

typedef struct nv14_endpoint_plan {
    size_t target_frame, arrival_start;
    uint8_t earliest, has_region, has_circle;
    /* Optional inclusive velocity-objective interval. Axis 0 disables it;
       2 = vx, 3 = vy. Sign selects the minimum or maximum. */
    uint8_t velocity_axis, velocity_min;
    size_t velocity_start, velocity_end;
    double lower[4], upper[4]; /* x, y, vx, vy; absent windows use infinities */
    double region[4];
    double circle[3]; /* centre x/y and inclusive radius */
    nv14_endpoint_atom *atoms;
    nv14_endpoint_group *required, *avoided;
    size_t required_count, avoided_count;
    nv14_endpoint_atom *targets;
    size_t target_count;
    uint8_t has_jump_region;
    double jump_region[4];
    size_t jump_start, jump_end;
    nv14_endpoint_jump prefix_jump;
    /* Independent requirements; prefix must precede every allowed interval. */
    nv14_endpoint_jump_requirement *required_jumps;
    size_t required_jump_count;
    /* Each selected drone must transition to PREFIRE or begin chasing during
       [drone_starts[i],drone_ends[i]]. Indices are serialized level load indices. */
    uint32_t *required_drones;
    size_t required_drone_count;
    size_t *drone_starts, *drone_ends;
    /* Floor guard activation is the idle->chasing transition. */
    uint32_t *required_guards;
    size_t required_guard_count, guard_start, guard_end;
    /* Reject if any selected drone is already in prefire or chasing, or
       enters either state, on a tick within the inclusive forbidden interval. */
    uint32_t *forbidden_drones;
    size_t forbidden_drone_count, no_drone_start, no_drone_end;
} nv14_endpoint_plan;

typedef struct nv14_endpoint_result {
    nv14_state *state; /* owned selected state; caller destroys it */
    uint8_t *events;   /* caller allocates target_count bytes */
    int64_t terminal_frame;
    uint8_t terminal_dead, eligible, needs_reference;
    nv14_endpoint_jump jump; /* history at the selected state, not the terminal state */
    nv14_endpoint_jump *jump_events; /* caller allocates required_jump_count items */
    int64_t *drone_frames; /* caller allocated required_drone_count items, -1 means missing */
    int64_t *guard_frames; /* caller allocated required_guard_count items */
    int64_t *forbidden_drone_frames; /* first forbidden tick, -1 if clean */
    /* Position immediately BEFORE the selected tick, exact native double. */
    double pre_x, pre_y;
    uint8_t has_pre_position;
} nv14_endpoint_result;

/* Packed inputs use PopulationCandidate.input_key's lossless five-bit format.
 * No Python objects, snapshots, dictionaries or state keys in the tick loop. */
nv14_status nv14_endpoint_scan(
    const nv14_endpoint_plan *plan, const nv14_state *prefix,
    const uint8_t *inputs, size_t input_count, nv14_endpoint_result *out
);

#endif
