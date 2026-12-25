# -*- coding: utf-8 -*-
"""Local dodge planning using read-only samples of the client's current navigation map."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable

Point = tuple[float, float]
Route = tuple[Point, ...]
# Sweep both sides of the fighting area before filling in diagonals. Further
# samples describe whether a short escape leaves room to keep moving.
PROBES = tuple(
    (math.cos(i * math.pi / 8) * radius, math.sin(i * math.pi / 8) * radius)
    for radius, indices in ((8.0, (0, 8, 4, 12, 2, 10, 6, 14)),
                            (5.0, (0, 8, 4, 12, 2, 10, 6, 14)),
                            (8.0, range(1, 16, 2)))
    for i in indices
)
JOIN_DISTANCE = 0.40


def _project(point: Point, a: Point, b: Point) -> tuple[float, Point]:
    dx, dz = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dz * dz
    t = max(0.0, min(1.0, ((point[0] - a[0]) * dx + (point[1] - a[1]) * dz) / length2)) if length2 else 0.0
    return t, (a[0] + t * dx, a[1] + t * dz)


def read_route(data: dict, start: Point, goal: Point) -> Route:
    """Use returned navigation segments only; never append a missing destination."""
    for entries in (data.get("floyd"), data.get("points")):
        try:
            points = [(float(x), float(z)) for x, z in entries or ()]
        except (TypeError, ValueError):
            continue
        if not points or not all(math.isfinite(v) for pt in points for v in pt):
            continue
        if math.dist(points[0], start) > math.dist(points[-1], start):
            points.reverse()
        if math.dist(points[0], start) > 1.5 or math.dist(points[-1], goal) > 1.5:
            # An empty, distant, or substantially clipped result is not a route.
            continue
        if math.dist(start, points[0]) > JOIN_DISTANCE:
            # Cell snapping may place the first cell centre away from the exact
            # position. Include that reported first waypoint explicitly.
            points.insert(0, start)
        elif points[0] != start:
            points[0] = start
        route = tuple(pt for i, pt in enumerate(points) if i == 0 or pt != points[i - 1])
        if len(route) > 1:
            return route
    return ()


@dataclass(frozen=True)
class Escape:
    path: Route
    length: float
    room: int

    @property
    def waypoint(self) -> Point:
        return self.path[1]

    @property
    def end(self) -> Point:
        return self.path[-1]


def distance_to_leg(point: Point, a: Point, b: Point) -> float:
    return math.dist(point, _project(point, a, b)[1])


def _append_waypoint(path: list[Point], point: Point) -> None:
    # Merge straight legs only. In particular, do not replace a tight turn with
    # a diagonal that A* never verified or merge legs that double back.
    if len(path) >= 2:
        a, b = path[-2:]
        t, projected = _project(b, a, point)
        if 0.0 < t < 1.0 and math.dist(b, projected) <= 1e-6:
            path[-1] = point
            return
    path.append(point)


class ArenaRoutes:
    """Bounded collection of directed paths, populated before a skill is seen."""

    def __init__(self) -> None:
        self.anchor: Point | None = None
        self.probe = 0
        self.paths: list[Route] = []

    def next_probe(self, player: Point) -> tuple[Point, Point] | None:
        if self.anchor is None or math.dist(player, self.anchor) > 1.25:
            self.anchor = player
            self.probe = 0
        if self.probe >= len(PROBES):
            return None
        dx, dz = PROBES[self.probe]
        self.probe += 1
        return self.anchor, (self.anchor[0] + dx, self.anchor[1] + dz)

    def remember(self, route: Route) -> None:
        if route:
            self.paths.append(route)
            del self.paths[:-48]

    def from_player(self, player: Point) -> list[Route]:
        return _nearby_routes(self.paths, player)


def _nearby_routes(paths: list[Route], point: Point) -> list[Route]:
    """Reuse only routes the point is on (or immediately beside), either way."""
    output = []
    for path in paths:
        near = []
        for i, (a, b) in enumerate(zip(path, path[1:])):
            _, joined = _project(point, a, b)
            distance = math.dist(point, joined)
            if distance <= JOIN_DISTANCE:
                near.append((distance, i, joined))
        if near:
            _, i, joined = min(near)
            prefix = (point,) if math.dist(point, joined) <= 0.10 else (point, joined)
            output.extend(((*prefix, *path[i + 1:]), (*prefix, *path[i::-1])))
    return list(dict.fromkeys(output))


def _exit_room(paths: list[Route], endpoint: Point) -> int:
    """Count local continuations connected to the exit, ignoring nearby paths across walls."""
    headings = set()
    for route in _nearby_routes(paths, endpoint):
        remaining = 2.0
        for a, b in zip(route, route[1:]):
            length = math.dist(a, b)
            if length >= remaining:
                t = remaining / length
                x = a[0] + t * (b[0] - a[0]) - endpoint[0]
                z = a[1] + t * (b[1] - a[1]) - endpoint[1]
                if math.hypot(x, z) >= 1.25:
                    headings.add(round(math.atan2(z, x) * 4 / math.pi) % 8)
                break
            remaining -= length
    return len(headings)


def choose_escape(
    routes: list[Route],
    paths: list[Route],
    is_safe: Callable[[Point], bool],
    segment_ok: Callable[[Point, Point], bool],
    *,
    origin: Point | None = None,
    previous: Point | None = None,
    room_budget: float = 1.25,
    prefer_path: Callable[[Route], bool] | None = None,
) -> Escape | None:
    """Pick an already routed safe exit; favour nearby room only within a short detour."""
    exits: list[tuple[Route, float]] = []
    for route in routes:
        if len(route) < 2:
            continue
        walked = 0.0
        path = [route[0]]
        for a, b in zip(route, route[1:]):
            length = math.dist(a, b)
            if not length:
                continue
            n = min(96, max(1, math.ceil(length / 0.25)))
            endpoint = next((pt for i in range(1, n + 1)
                             if is_safe(pt := (a[0] + (b[0] - a[0]) * i / n,
                                               a[1] + (b[1] - a[1]) * i / n))), None)
            leg_end = endpoint if endpoint is not None else b
            if not segment_ok(a, leg_end):
                break
            _append_waypoint(path, leg_end)
            walked += math.dist(a, leg_end)
            if endpoint is not None:
                exits.append((tuple(path), walked))
                break
    if not exits:
        return None
    if prefer_path is not None:
        # Rank the path as actually walked up to the first safe point, not the
        # requested A* destination (which may have required a detour).
        exits = [item for item in exits if prefer_path(item[0])] or exits
    shortest = min(length for _, length in exits)
    room_cache: dict[Point, int] = {}
    def score(exit: Escape) -> float:
        # Small bias for an already issued leg, never for the direction of a
        # previous skill. It cannot keep us going further into a corridor.
        stable = 0.18 if previous is not None and math.dist(previous, exit.waypoint) <= 0.6 else 0.0
        home = min(0.50, math.dist(exit.end, origin) * 0.07) if origin is not None else 0.0
        return exit.length + home - 0.30 * exit.room - stable
    candidates = []
    for path, length in exits:
        if length <= shortest + room_budget:
            end = path[-1]
            if end not in room_cache:
                room_cache[end] = _exit_room(paths, end)
            candidates.append(Escape(path, length, room_cache[end]))
    return min(candidates, key=score)
