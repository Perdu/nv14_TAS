#include "nv14_endpoint.h"
#include "nv14_internal.h"
#include "nv14_objects_basic.h"
#include "nv14_objects_drones.h"
#include "nv14_objects_guard.h"

#include <float.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

static int satisfied(const nv14_state *s, const nv14_endpoint_atom *a, int exit_event)
{
    int locked = 0, trap = 0;
    switch (a->kind) {
    case 0: return a->index < s->level->gold_count &&
                   nv14_internal_mask_test(s->collected_gold, a->index);
    case 1: return a->index < s->level->exit_count &&
                   nv14_internal_mask_test(s->open_exit, a->index);
    case 2: case 3:
        if (a->index > UINT32_MAX) return 0;
        if (nv14_objects_basic_door_interactions(s, (uint32_t)a->index,
                                                &locked, &trap) != NV14_STATUS_OK)
            return 0;
        return a->kind == 2 ? locked : trap;
    case 4: return exit_event && s->level_complete && s->completed_exit_index >= 0 &&
                   (uint64_t)s->completed_exit_index == a->index;
    case 5: {
        int attacking = 0;
        if (a->index > UINT32_MAX ||
            nv14_objects_basic_thwomp_attacking(s, (uint32_t)a->index,
                                                 &attacking) != NV14_STATUS_OK)
            return 0;
        return attacking;
    }
    default: return 0;
    }
}

static int group_satisfied(const nv14_state *s, const nv14_endpoint_plan *p,
                           const nv14_endpoint_group *g)
{
    for (size_t i = 0; i < g->count; ++i)
        if (satisfied(s, &p->atoms[g->first + i], 0)) return 1;
    return 0;
}

static double outside(double value, double lo, double hi)
{
    return fmax(fmax(lo - value, value - hi), 0.0);
}

/* Python squares with pow(), and math.hypot may round differently from libc.
 * Preserve the expression order and flag numerically indistinguishable
 * rankings for the original Python reference scorer. The final public score
 * is always built by that scorer, even on the ordinary fast path. */
static double square(double x, int *overflow)
{
    double value = pow(x, 2.0);
    if (isfinite(x) && !isfinite(value)) *overflow = 1;
    return value;
}

typedef struct endpoint_rank {
    size_t violated, missing, pending, missing_interactions;
    int exhausted, dead, events, finite, feasible;
    size_t missing_jump;
    double penalty, frame, score;
    double values[4];
    double distances[8]; /* exact arguments to the metric's square/hypot calls */
} endpoint_rank;

static int discrete_compare(const endpoint_rank *a, const endpoint_rank *b)
{
#define CMP(field) if (a->field != b->field) return a->field < b->field ? -1 : 1
    CMP(exhausted); CMP(violated); CMP(missing); CMP(dead);
#undef CMP
    return 0;
}

static int identical_metric_inputs(const endpoint_rank *a, const endpoint_rank *b,
                                   const nv14_endpoint_plan *p,
                                   const nv14_endpoint_jump *seen_jumps)
{
    /* All interaction bits are permanent. Equal missing/pending counts on a
     * single chronological trajectory imply the same remaining identities. */
    if (a->pending != b->pending || a->events != b->events ||
        a->missing_jump != b->missing_jump) return 0;
    for (int i = 0; i < 8; ++i)
        if (a->distances[i] != b->distances[i]) return 0;
    /* Jump history is monotone: equal missing counts imply identical missing
     * requirements, even when comparing against an earlier best state. Compare
     * the actual hypot inputs, not rounded distances or summed penalties. */
    if (p->required_jump_count && a->missing_jump) {
        for (size_t i = 0; i < p->required_jump_count; ++i) {
            if (seen_jumps[i].frame >= 0) continue;
            const double *r = p->required_jumps[i].region;
            for (int j = 0; j < 2; ++j)
                if (outside(a->values[j], r[2*j], r[2*j+1]) !=
                    outside(b->values[j], r[2*j], r[2*j+1])) return 0;
        }
    }
    /* Missing drone/guard detections have no spatial penalty. Only missing
     * object interactions need the original player position as well. */
    if (a->missing_interactions != b->missing_interactions) return 0;
    if ((p->velocity_axis || p->required_jump_count ? a->missing_interactions != 0 : a->missing > a->missing_jump) ||
        (a->pending && !a->events))
        for (int i = 0; i < 2; ++i)
            if (a->values[i] != b->values[i]) return 0;
    return 1;
}

nv14_status nv14_endpoint_scan(
    const nv14_endpoint_plan *p, const nv14_state *prefix,
    const uint8_t *inputs, size_t input_count, nv14_endpoint_result *out)
{
    nv14_state *state = NULL, *best = NULL;
    uint8_t *previous = NULL, *events = NULL;
    endpoint_rank best_rank = {0};
    nv14_endpoint_jump jump = {-1, 0.0, 0.0};
    nv14_endpoint_jump *seen_jumps = NULL;
    size_t missing_jumps = p ? p->required_jump_count : 0;
    int64_t *seen_drones = NULL, *forbidden_hits = NULL, *seen_guards = NULL;
    size_t *guard_indices = NULL;
    uint8_t *guard_before = NULL;
    nv14_drone_snapshot *before = NULL, *before_forbidden = NULL;
    nv14_error error = {0};
    nv14_status status = NV14_STATUS_OK;
    int ambiguous = 0, overflow = 0;
    if (!p || !prefix || !out || !inputs || p->target_frame >= input_count ||
        prefix->frame > p->target_frame + 1 || (p->target_count && !out->events) ||
        (p->velocity_axis && (p->earliest || p->target_count || p->has_circle ||
            (p->velocity_axis != 2 && p->velocity_axis != 3) ||
            p->velocity_start > p->velocity_end || p->velocity_end > p->target_frame)) ||
        (p->required_jump_count && (!out->jump_events || !p->required_jumps || p->has_jump_region)) ||
        (p->required_drone_count && (!out->drone_frames || !p->required_drones || !p->drone_starts || !p->drone_ends)) ||
        (p->required_guard_count && (!out->guard_frames || !p->required_guards)) ||
        (p->forbidden_drone_count && (!out->forbidden_drone_frames || !p->forbidden_drones)))
        return NV14_STATUS_INVALID_ARGUMENT;
    if (p->has_jump_region) jump = p->prefix_jump;
    out->jump = jump;
    out->state = NULL;
    out->eligible = out->needs_reference = out->has_pre_position = 0;
    if (p->required_jump_count) {
        seen_jumps = calloc(p->required_jump_count, sizeof(*seen_jumps));
        if (!seen_jumps) { status = NV14_STATUS_OUT_OF_MEMORY; goto done; }
        for (size_t i = 0; i < p->required_jump_count; ++i) {
            if (prefix->frame > p->required_jumps[i].start) {
                status = NV14_STATUS_INVALID_ARGUMENT; goto done;
            }
            seen_jumps[i].frame = -1;
        }
    }
    if (p->target_count) {
        previous = calloc(p->target_count, 1);
        events = calloc(p->target_count, 1);
        if (!previous || !events) { status = NV14_STATUS_OUT_OF_MEMORY; goto done; }
        memset(out->events, 0, p->target_count);
        for (size_t i = 0; i < p->target_count; ++i)
            previous[i] = (uint8_t)satisfied(prefix, &p->targets[i], 1);
    }
    if (p->required_drone_count) {
        seen_drones = malloc(p->required_drone_count * sizeof(*seen_drones));
        before = calloc(p->required_drone_count, sizeof(*before));
        if (!seen_drones || !before) { status = NV14_STATUS_OUT_OF_MEMORY; goto done; }
        for (size_t i = 0; i < p->required_drone_count; ++i)
            out->drone_frames[i] = seen_drones[i] = -1;
    }
    if (p->required_guard_count) {
        seen_guards = malloc(p->required_guard_count * sizeof(*seen_guards));
        guard_indices = malloc(p->required_guard_count * sizeof(*guard_indices));
        guard_before = calloc(p->required_guard_count, sizeof(*guard_before));
        if (!seen_guards || !guard_indices || !guard_before) {
            status = NV14_STATUS_OUT_OF_MEMORY; goto done;
        }
        for (size_t i = 0; i < p->required_guard_count; ++i) {
            size_t j;
            out->guard_frames[i] = seen_guards[i] = -1;
            for (j = 0; j < prefix->level->native_object_count; ++j)
                if (prefix->level->native_objects[j].load_index == p->required_guards[i] &&
                    prefix->level->native_objects[j].kind == NV14_NATIVE_FLOORGUARD)
                    break;
            if (j == prefix->level->native_object_count) {
                status = NV14_STATUS_INVALID_ARGUMENT; goto done;
            }
            guard_indices[i] = j;
        }
    }
    if (p->forbidden_drone_count) {
        forbidden_hits = malloc(p->forbidden_drone_count * sizeof(*forbidden_hits));
        before_forbidden = calloc(p->forbidden_drone_count, sizeof(*before_forbidden));
        if (!forbidden_hits || !before_forbidden) { status = NV14_STATUS_OUT_OF_MEMORY; goto done; }
        for (size_t i = 0; i < p->forbidden_drone_count; ++i)
            out->forbidden_drone_frames[i] = forbidden_hits[i] = -1;
    }
    state = nv14_state_clone(prefix, &error);
    if (!state) { status = error.code; goto done; }
    for (size_t frame = (size_t)state->frame; frame <= p->target_frame && !state->player.dead; ++frame) {
        /* Record the position before the physics step: oldpos is not this
         * position after wall and floor collisions adjust implicit velocity. */
        const double pre_x = state->player.pos.x;
        const double pre_y = state->player.pos.y;
        uint8_t code = inputs[frame];
        nv14_input input = {code & 1, (code >> 1) & 1, (code >> 2) & 1,
                            (int8_t)((code & 16) ? -1 : ((code >> 3) & 1))};
        nv14_step_result step;
        /* Cache only the two scalar detection signals for unsatisfied drones.
           The source drone's targeting thinker can run inside this tick. */
        if (seen_drones) {
            for (size_t i = 0; i < p->required_drone_count; ++i) {
                if (seen_drones[i] >= 0 || frame < p->drone_starts[i] || frame > p->drone_ends[i]) continue;
                status = nv14_objects_drones_snapshot(state, p->required_drones[i], &before[i]);
                if (status != NV14_STATUS_OK) goto done;
            }
        }
        if (forbidden_hits && frame >= p->no_drone_start && frame <= p->no_drone_end) {
            for (size_t i = 0; i < p->forbidden_drone_count; ++i) {
                if (forbidden_hits[i] >= 0) continue;
                status = nv14_objects_drones_snapshot(state, p->forbidden_drones[i], &before_forbidden[i]);
                if (status != NV14_STATUS_OK) goto done;
            }
        }
        if (seen_guards && frame >= p->guard_start && frame <= p->guard_end) {
            for (size_t i = 0; i < p->required_guard_count; ++i) {
                nv14_guard_scene_snapshot snapshot;
                if (seen_guards[i] >= 0) continue;
                status = nv14_objects_guard_scene_at(state, guard_indices[i], &snapshot);
                if (status != NV14_STATUS_OK) goto done;
                guard_before[i] = (uint8_t)snapshot.chasing;
            }
        }
        status = nv14_state_step(state, input, &step);
        if (status == NV14_STATUS_OK && seen_guards &&
            frame >= p->guard_start && frame <= p->guard_end) {
            for (size_t i = 0; i < p->required_guard_count; ++i) {
                nv14_guard_scene_snapshot snapshot;
                if (seen_guards[i] >= 0) continue;
                status = nv14_objects_guard_scene_at(state, guard_indices[i], &snapshot);
                if (status != NV14_STATUS_OK) break;
                if (!guard_before[i] && snapshot.chasing)
                    seen_guards[i] = (int64_t)frame;
            }
        }
        if (status == NV14_STATUS_OK && before) {
            for (size_t i = 0; i < p->required_drone_count; ++i) {
                nv14_drone_snapshot after;
                if (seen_drones[i] >= 0 || frame < p->drone_starts[i] || frame > p->drone_ends[i]) continue;
                status = nv14_objects_drones_snapshot(state, p->required_drones[i], &after);
                if (status != NV14_STATUS_OK) break;
                if ((before[i].mode == 0 && after.mode == 1) ||
                    (!before[i].is_chasing && after.is_chasing))
                    seen_drones[i] = (int64_t)frame;
            }
        }
        if (status == NV14_STATUS_OK && forbidden_hits &&
            frame >= p->no_drone_start && frame <= p->no_drone_end) {
            for (size_t i = 0; i < p->forbidden_drone_count; ++i) {
                nv14_drone_snapshot after;
                if (forbidden_hits[i] >= 0) continue;
                status = nv14_objects_drones_snapshot(state, p->forbidden_drones[i], &after);
                if (status != NV14_STATUS_OK) break;
                if (before_forbidden[i].mode == 1 || after.mode == 1 ||
                    before_forbidden[i].is_chasing || after.is_chasing)
                    forbidden_hits[i] = (int64_t)frame;
            }
        }
        if (status != NV14_STATUS_OK) goto done;
        if (step.unsupported) { status = NV14_STATUS_UNSUPPORTED_OBJECTS; goto done; }
        /* Track before endpoint eligibility filtering, including fixed-frame goals. */
        if (p->has_jump_region && jump.frame < 0 && step.jumped &&
            frame >= p->jump_start && frame <= p->jump_end &&
            isfinite(step.jump_origin_x) && isfinite(step.jump_origin_y) &&
            step.jump_origin_x >= p->jump_region[0] && step.jump_origin_x <= p->jump_region[1] &&
            step.jump_origin_y >= p->jump_region[2] && step.jump_origin_y <= p->jump_region[3]) {
            jump.frame = (int64_t)frame;
            jump.x = step.jump_origin_x;
            jump.y = step.jump_origin_y;
        }
        if (missing_jumps && step.jumped && isfinite(step.jump_origin_x) &&
            isfinite(step.jump_origin_y)) {
            for (size_t i = 0; i < p->required_jump_count; ++i) {
                const nv14_endpoint_jump_requirement *req = &p->required_jumps[i];
                if (seen_jumps[i].frame < 0 && frame >= req->start && frame <= req->end &&
                    step.jump_origin_x >= req->region[0] && step.jump_origin_x <= req->region[1] &&
                    step.jump_origin_y >= req->region[2] && step.jump_origin_y <= req->region[3]) {
                    seen_jumps[i] = (nv14_endpoint_jump){(int64_t)frame, step.jump_origin_x, step.jump_origin_y};
                    --missing_jumps;
                }
            }
        }
        if (!p->earliest && !p->velocity_axis) continue;
        /* Once a qualifying velocity tick exists, ticks outside the interval
         * cannot beat it. Still simulate to the terminal frame. */
        if (p->velocity_axis && best && best_rank.feasible && frame > p->velocity_end)
            continue;
        endpoint_rank rank = {0};
        /* Completion is terminal success even if a later collision in the
           same object scan also killed the player. Keep the actual dead flag
           in the returned state; only the endpoint rank treats this as safe. */
        rank.dead = state->player.dead && !state->level_complete;
        rank.values[0] = state->player.pos.x;
        rank.values[1] = state->player.pos.y;
        rank.values[2] = state->player.pos.x - state->player.oldpos.x;
        rank.values[3] = state->player.pos.y - state->player.oldpos.y;
        rank.finite = isfinite(rank.values[0]) && isfinite(rank.values[1]) &&
                      isfinite(rank.values[2]) && isfinite(rank.values[3]);
        rank.frame = (p->velocity_axis || rank.finite) ? (double)frame : INFINITY;
        if (p->velocity_axis)
            rank.score = rank.finite ? (p->velocity_min ? -rank.values[p->velocity_axis]
                                                        : rank.values[p->velocity_axis])
                                     : -INFINITY;
        double target_distance = INFINITY;
        for (size_t i = 0; i < p->target_count; ++i) {
            const nv14_endpoint_atom *a = &p->targets[i];
            int now = satisfied(state, a, 1);
            events[i] = (uint8_t)(now && !previous[i]);
            rank.events += events[i];
            previous[i] = (uint8_t)now;
            /* Unlike permanent pickups, a thwump can return to idle and
             * detect again. Keep it pending after an earlier activation. */
            if (!state->level_complete && (!now || a->kind == 5)) {
                ++rank.pending;
                if (rank.finite)
                    target_distance = fmin(target_distance,
                        hypot(rank.values[0] - a->x, rank.values[1] - a->y));
            }
        }
        if (frame < p->arrival_start) continue;
        int missing_jump = p->has_jump_region && jump.frame < 0;
        rank.missing_jump = missing_jump + missing_jumps;
        rank.exhausted = (p->target_count && !rank.events && !rank.pending) ||
                         (missing_jump && frame >= p->jump_end);
        rank.missing += rank.missing_jump;
        if (missing_jumps) {
            for (size_t i = 0; i < p->required_jump_count; ++i)
                if (seen_jumps[i].frame < 0 && frame >= p->required_jumps[i].end)
                    rank.exhausted = 1;
        }
        for (size_t i = 0; i < p->required_drone_count; ++i) {
            if (seen_drones[i] < 0) {
                ++rank.missing;
                if (frame >= p->drone_ends[i]) rank.exhausted = 1;
            }
        }
        for (size_t i = 0; i < p->required_guard_count; ++i) {
            if (seen_guards[i] < 0) {
                ++rank.missing;
                if (frame >= p->guard_end) rank.exhausted = 1;
            }
        }
        /* A clean prefix is not enough for earliest-arrival: observe the
           entire forbidden interval before promoting a feasible endpoint. */
        if (p->forbidden_drone_count && frame < p->no_drone_end) ++rank.missing;
        for (size_t i = 0; i < p->forbidden_drone_count; ++i) {
            if (forbidden_hits[i] >= 0) {
                ++rank.violated;
                rank.exhausted = 1;
            }
        }
        if (!p->target_count || rank.events) target_distance = 0.0;
        double missing_distance = 0.0;
        for (size_t i = 0; i < p->required_count; ++i) {
            const nv14_endpoint_group *g = &p->required[i];
            if (group_satisfied(state, p, g)) continue;
            ++rank.missing;
            ++rank.missing_interactions;
            if (!rank.finite) continue;
            double distance = INFINITY;
            int positioned = 0;
            for (size_t j = 0; j < g->count; ++j) {
                const nv14_endpoint_atom *a = &p->atoms[g->first + j];
                if (a->has_position) {
                    positioned = 1;
                    distance = fmin(distance, hypot(rank.values[0] - a->x,
                                                    rank.values[1] - a->y));
                }
            }
            if (positioned) missing_distance += distance;
        }
        for (size_t i = 0; i < p->avoided_count; ++i)
            rank.violated += group_satisfied(state, p, &p->avoided[i]);
        double constraint = 0.0, region = 0.0;
        if (rank.finite) {
            for (int i = 0; i < 4; ++i) {
                rank.distances[i] = outside(rank.values[i], p->lower[i], p->upper[i]);
                constraint += square(rank.distances[i], &overflow);
            }
            if (p->has_region) {
                rank.distances[4] = outside(rank.values[0], p->region[0], p->region[1]);
                rank.distances[5] = outside(rank.values[1], p->region[2], p->region[3]);
                region = hypot(rank.distances[4], rank.distances[5]);
            } else if (p->has_circle) {
                double distance = hypot(rank.values[0] - p->circle[0],
                                        rank.values[1] - p->circle[1]);
                region = fmax(0.0, distance - p->circle[2]);
                rank.distances[4] = region;
                rank.distances[5] = 0.0;
            }
            rank.penalty = constraint + square(region, &overflow) +
                           square(missing_distance, &overflow) + square(target_distance, &overflow);
            if (missing_jumps) {
                /* Python sums the distances first, then squares that sum. */
                double distance = 0.0;
                for (size_t i = 0; i < p->required_jump_count; ++i) {
                    if (seen_jumps[i].frame >= 0) continue;
                    const double *r = p->required_jumps[i].region;
                    distance += hypot(outside(rank.values[0], r[0], r[1]),
                                      outside(rank.values[1], r[2], r[3]));
                }
                rank.penalty += square(distance, &overflow);
            }
            if (missing_jump) {
                rank.distances[6] = outside(rank.values[0], p->jump_region[0], p->jump_region[1]);
                rank.distances[7] = outside(rank.values[1], p->jump_region[2], p->jump_region[3]);
                rank.penalty += square(hypot(rank.distances[6], rank.distances[7]), &overflow);
            }
        } else rank.penalty = INFINITY;
        int feasible = rank.finite && !rank.dead && !rank.missing && !rank.violated &&
                       constraint == 0.0 && region == 0.0 &&
                       (!p->target_count || rank.events);
        if (p->velocity_axis && (frame < p->velocity_start || frame > p->velocity_end))
            feasible = 0;
        rank.feasible = feasible;
        int comparison = best ? discrete_compare(&rank, &best_rank) : -1;
        int better = !best || comparison < 0;
        if (p->velocity_axis && (feasible || (best && best_rank.feasible))) {
            /* Feasible velocity ticks outrank every near miss. A strict score
             * comparison keeps the first tick on equal primary scores, just
             * like the reference evaluator. */
            better = feasible && (!best || !best_rank.feasible || rank.score > best_rank.score);
            if (better) ambiguous = 0;
        } else if (best && comparison == 0) {
            /* Infeasible velocity objectives rank ALL simulated ticks, not
             * just the requested velocity interval. Equal penalties prefer
             * proximity to target_frame, then the signed velocity score. */
            better = rank.penalty < best_rank.penalty ||
                (rank.penalty == best_rank.penalty &&
                 (p->velocity_axis ? (rank.frame > best_rank.frame ||
                    (rank.frame == best_rank.frame && rank.score > best_rank.score))
                  : rank.frame < best_rank.frame));
            double scale = fmax(fabs(rank.penalty), fabs(best_rank.penalty));
            double tolerance = 64.0 * (double)(p->required_count + p->required_jump_count + 1) * DBL_EPSILON * scale;
            tolerance = fmax(tolerance, 64.0 * (DBL_MIN * DBL_EPSILON));
            int close = isfinite(scale) &&
                fabs(rank.penalty - best_rank.penalty) <= tolerance;
            if (close && !identical_metric_inputs(&rank, &best_rank, p, seen_jumps)) ambiguous = 1;
            else if (better && !close) ambiguous = 0;
        } else if (better) ambiguous = 0;
        if ((!p->velocity_axis && feasible) || better) {
            if (!best) {
                best = nv14_state_clone(state, &error);
                if (!best) { status = error.code; goto done; }
            } else {
                status = nv14_state_copy_into(best, state, &error);
                if (status != NV14_STATUS_OK) goto done;
            }
            best_rank = rank;
            out->pre_x = pre_x;
            out->pre_y = pre_y;
            out->has_pre_position = 1;
            out->jump = jump;
            if (seen_jumps) {
                memcpy(out->jump_events, seen_jumps, p->required_jump_count * sizeof(*seen_jumps));
                out->jump = seen_jumps[0];
            }
            out->eligible = 1;
            if (p->target_count) memcpy(out->events, events, p->target_count);
            if (seen_drones)
                memcpy(out->drone_frames, seen_drones, p->required_drone_count * sizeof(*seen_drones));
            if (seen_guards)
                memcpy(out->guard_frames, seen_guards, p->required_guard_count * sizeof(*seen_guards));
            if (forbidden_hits)
                memcpy(out->forbidden_drone_frames, forbidden_hits, p->forbidden_drone_count * sizeof(*forbidden_hits));
        }
        if (feasible && !p->velocity_axis) { ambiguous = 0; break; }
    }
    out->terminal_frame = (int64_t)state->frame - 1;
    out->terminal_dead = state->player.dead;
    out->needs_reference = (uint8_t)(ambiguous || overflow);
    if (!best) {
        best = state; state = NULL; out->jump = jump;
        if (seen_jumps) {
            memcpy(out->jump_events, seen_jumps, p->required_jump_count * sizeof(*seen_jumps));
            out->jump = seen_jumps[0];
        }
        if (seen_drones)
            memcpy(out->drone_frames, seen_drones, p->required_drone_count * sizeof(*seen_drones));
        if (seen_guards)
            memcpy(out->guard_frames, seen_guards, p->required_guard_count * sizeof(*seen_guards));
        if (forbidden_hits)
            memcpy(out->forbidden_drone_frames, forbidden_hits, p->forbidden_drone_count * sizeof(*forbidden_hits));
    }
    out->state = best;
    best = NULL;
done:
    nv14_state_destroy(state);
    nv14_state_destroy(best);
    free(seen_jumps);
    free(previous);
    free(events);
    free(seen_drones);
    free(before);
    free(forbidden_hits);
    free(before_forbidden);
    free(seen_guards);
    free(guard_indices);
    free(guard_before);
    return status;
}
