"""Hint-driven layout. The author supplies coarse intent (region, order, flip);
this module owns every coordinate: part sizes, pin positions, channel routing,
card placement, and the final canvas bounds. No pixel bookkeeping upstream.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .connections import expand
from .library import Library
from .model import Diagram, PartDef, PartInstance
from .standards import HUE_LABEL, get_bus, wire_color, wire_hue
from .theme import DEFAULT_THEME, Theme

# tunables (px)
PIN_PITCH = 24.0
PAD_TOP = 34.0
PAD_BOTTOM = 16.0
MIN_BODY_H = 70.0
DEFAULT_W = 150.0
CHANNEL = 240.0
VGAP = 64.0
STUB = 18.0
TRACK_GAP = 19.0        # minimum elbow spacing
TRACK_GAP_MIN = 12.0    # minimum separation for crowded channels
LANE_GAP = 18.0
WRAP_GAP = 12.0
NUMPAD_W = 16.0
NUMPAD_H = 11.0
PAD_ROUTE_CLEARANCE = 4.0
WRAP_CLEAR = 30.0       # wrap clearance for parts with pin numbers
WRAP_CLEAR_MIN = 13.0   # wrap clearance for parts with nothing protruding
TRACK_MARGIN = 30.0     # keep elbow tracks this far inside the channel edges
TOP = 48.0 + 54.0 + 30.0   # margin + title band + lane band
LEFT = 48.0
CARD_W = 236.0
CARD_GAP = 24.0
ROW_H = 24.0
CARD_PAD = 14.0         # inner horizontal padding for card content
TEXT_LH = 15.0          # line height for wrapped free-text notes
FIRST_ROW = 48.0        # first content baseline below the card top (30 band + 18)
_TEXT_CHAR_W = 5.05     # ~avg glyph width at the 10.5px note font, for wrapping


def wrap_card_text(text: str) -> list[str]:
    """Greedy word-wrap a free-text note to the card's inner width. Newlines in
    the source separate paragraphs, rendered with a blank line between them."""
    max_chars = max(1, int((CARD_W - 2 * CARD_PAD) / _TEXT_CHAR_W))
    lines: list[str] = []
    paragraphs = [p for p in text.split("\n") if p.strip()]
    for pi, para in enumerate(paragraphs):
        if pi > 0:
            lines.append("")        # blank line between paragraphs
        cur = ""
        for word in para.split():
            cand = f"{cur} {word}".strip()
            if not cur or len(cand) <= max_chars:
                cur = cand
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
    return lines


@dataclass
class Box:
    x: float
    y: float
    w: float
    h: float

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2


@dataclass
class PlacedPin:
    name: str
    text: str
    number: str | None
    net: str | None
    signal: str | None
    role: str | None
    x: float
    y: float
    side: str  # effective side after flip


@dataclass
class PlacedPart:
    iid: str
    part: PartDef
    label: str
    box: Box
    pins: list[PlacedPin]
    style: str
    package: str
    color: str | None = None
    connector: str | None = None


@dataclass
class RoutedWire:
    points: list[tuple[float, float]]
    color: str
    label: str | None


@dataclass
class PlacedCard:
    box: Box
    title: str
    rows: dict[str, str]
    text: str | None


@dataclass
class Geometry:
    parts: list[PlacedPart]
    wires: list[RoutedWire]
    cards: list[PlacedCard]
    legend: list[tuple[str, str]]
    width: float
    height: float
    title: str | None
    subtitle: str | None


def _eff_side(side: str, flip: bool) -> str:
    if not flip:
        return side
    return {"left": "right", "right": "left"}.get(side, side)


def _placed_candidates(part: PlacedPart, token: str) -> list[PlacedPin]:
    t = token.strip().lower()
    for key in ("name", "text", "net"):
        hits = [p for p in part.pins
                if (getattr(p, key) or "").lower() == t]
        if hits:
            return hits
    return []


def _body_size(part: PartDef, inst: PartInstance) -> tuple[float, float]:
    left_n = sum(1 for p in part.pins if _eff_side(p.side, inst.flip) == "left")
    right_n = sum(1 for p in part.pins if _eff_side(p.side, inst.flip) == "right")
    rows = max(left_n, right_n, 1)
    computed_h = max(MIN_BODY_H, rows * PIN_PITCH + PAD_TOP + PAD_BOTTOM)
    # honour an explicit height override, but never shrink below what the pins
    # need (would crowd them)
    h = max(computed_h, float(part.height)) if part.height else computed_h
    w = inst.width if getattr(inst, "width", None) else (part.width or DEFAULT_W)
    return float(w), float(h)


def _place_pins(part: PartDef, inst: PartInstance, box: Box) -> list[PlacedPin]:
    sides: dict[str, list] = {"left": [], "right": [], "top": [], "bottom": []}
    for p in part.pins:
        sides[_eff_side(p.side, inst.flip)].append(p)
    placed: list[PlacedPin] = []
    # all pins use the same fixed pitch (matching every board); a taller body
    # just gains margin. Side pins centre vertically in the padded region;
    # top/bottom pins centre on the body width.
    pitch = PIN_PITCH
    for side, pins in sides.items():
        n = len(pins)
        if n == 0:
            continue
        if side in ("left", "right"):
            x = box.x if side == "left" else box.right
            center = box.y + box.h / 2   # true body centre, not the padded region
            for i, p in enumerate(pins):
                y = center + (i - (n - 1) / 2) * pitch
                placed.append(PlacedPin(p.name, p.text, p.number, p.net,
                                        p.signal, p.role, x, y, side))
        else:
            y = box.y if side == "top" else box.bottom
            start = box.cx - (n - 1) / 2 * pitch
            for i, p in enumerate(pins):
                x = start + i * pitch
                placed.append(PlacedPin(p.name, p.text, p.number, p.net,
                                        p.signal, p.role, x, y, side))
    return placed


def build(diagram: Diagram, lib: Library, theme: Theme = DEFAULT_THEME) -> Geometry:
    # 1. size every instance
    sized: dict[str, tuple[PartDef, PartInstance, float, float]] = {}
    for iid, inst in diagram.parts.items():
        pdef = lib.get(inst.part)
        w, h = _body_size(pdef, inst)
        sized[iid] = (pdef, inst, w, h)

    # 2. group into region columns, ordered within each
    regions: dict[str, list[str]] = {"left": [], "center": [], "right": []}
    for iid, inst in diagram.parts.items():
        regions[inst.region].append(iid)
    for r in regions:
        regions[r].sort(key=lambda iid: (
            diagram.parts[iid].order if diagram.parts[iid].order is not None
            else list(diagram.parts).index(iid)))

    present = [r for r in ("left", "center", "right") if regions[r]]
    colw = {r: max(sized[i][2] for i in regions[r]) for r in present}
    colx: dict[str, float] = {}
    cursor = LEFT
    for r in present:
        colx[r] = cursor
        cursor += colw[r] + CHANNEL

    # vertical: centre each column around a common mid
    colh = {r: sum(sized[i][3] for i in regions[r])
            + VGAP * (len(regions[r]) - 1) for r in present}
    max_h = max(colh.values()) if colh else 0.0
    mid = TOP + max_h / 2

    placed: dict[str, PlacedPart] = {}
    for r in present:
        y = mid - colh[r] / 2
        for iid in regions[r]:
            pdef, inst, w, h = sized[iid]
            x = colx[r] + (colw[r] - w) / 2
            box = Box(x + inst.offset_x, y + inst.offset_y, w, h)
            pins = _place_pins(pdef, inst, box)
            placed[iid] = PlacedPart(iid, pdef, inst.label or pdef.name,
                                     box, pins, pdef.style or "card",
                                     pdef.package, pdef.color, pdef.connector)
            y += h + VGAP

    column_ranges = {
        r: (min(placed[iid].box.x for iid in regions[r]),
            max(placed[iid].box.right for iid in regions[r]))
        for r in present
    }
    column_edges = {}
    column_clear = {}
    for i, region in enumerate(present):
        left, right = column_ranges[region]
        previous_right = column_ranges[present[i - 1]][1] if i else None
        next_left = (column_ranges[present[i + 1]][0]
                     if i + 1 < len(present) else None)
        edges = (left, right, previous_right, next_left)
        clear = (WRAP_CLEAR if any(
            pin.number for iid in regions[region]
            for pin in placed[iid].pins
        ) else WRAP_CLEAR_MIN)
        for iid in regions[region]:
            column_edges[id(placed[iid].box)] = edges
            column_clear[id(placed[iid].box)] = clear

    parts_top = min((p.box.y for p in placed.values()), default=TOP)
    parts_bottom = max((p.box.bottom for p in placed.values()), default=TOP)
    # wrap clearance per part: hug the edge unless pin numbers protrude
    part_clear = {id(p.box): (WRAP_CLEAR if any(pin.number for pin in p.pins)
                              else WRAP_CLEAR_MIN) for p in placed.values()}
    number_pads = [
        _number_pad_bounds(pin)
        for part in placed.values()
        for pin in part.pins
        if pin.number
    ]
    part_boxes = [part.box for part in placed.values()]

    # 3. resolve + route wires
    wires: list[RoutedWire] = []
    legend: dict[str, str] = {}
    specs = expand(diagram)

    # pre-resolve endpoints to placed pins (with proximity for duplicates)
    resolved: list[
        tuple[PlacedPin, PlacedPin, str, str | None, str | None, str | None, int]
    ] = []
    for w in specs:
        pa = placed.get(w.a.instance)
        pb = placed.get(w.b.instance)
        if not pa or not pb:
            continue
        ca = _placed_candidates(pa, w.a.token)
        cb = _placed_candidates(pb, w.b.token)
        if not ca or not cb:
            continue
        pin_a, pin_b = _nearest_pair(ca, cb)
        net = pin_a.net or pin_b.net
        sig = w.signal or pin_a.signal or pin_b.signal
        role = pin_a.role or pin_b.role
        color = wire_color(sig, role, net, w.color, theme)
        bus = get_bus(w.bus or sig)
        if net and net.lower() in ("gnd", "agnd"):
            legend_name = "GND"
        elif net and net.lower() == "3v3":
            legend_name = "3V3"
        elif net and net.lower() in ("5v", "vbus", "vcc", "vin"):
            legend_name = "5V / VIN"
        elif bus:
            hue = wire_hue(sig, role)
            sub = HUE_LABEL.get(hue or "")
            legend_name = f"{bus.label} {sub}" if sub else bus.label
        else:
            legend_name = None
        if w.color:
            color_priority = 3
        elif net and net.lower() in theme.nets:
            color_priority = 2
        elif bus or (wire_hue(sig, role) in theme.hues):
            color_priority = 1
        else:
            color_priority = 0
        resolved.append((pin_a, pin_b, color, w.label, w.route,
                         legend_name, color_priority))

    parents = {
        id(pin): id(pin)
        for part in placed.values()
        for pin in part.pins
    }

    def find_pin(pin_id: int) -> int:
        parent = parents[pin_id]
        if parent != pin_id:
            parents[pin_id] = find_pin(parent)
        return parents[pin_id]

    def join_pins(pin_a: PlacedPin, pin_b: PlacedPin) -> None:
        root_a = find_pin(id(pin_a))
        root_b = find_pin(id(pin_b))
        if root_a != root_b:
            parents[root_b] = root_a

    for pin_a, pin_b, *_ in resolved:
        join_pins(pin_a, pin_b)

    net_pins: dict[str, int] = {}
    for part in placed.values():
        for pin in part.pins:
            if not pin.net:
                continue
            net_name = pin.net.lower()
            if net_name in net_pins:
                parents[find_pin(id(pin))] = find_pin(net_pins[net_name])
            else:
                net_pins[net_name] = id(pin)

    net_colors: dict[int, tuple[int, str]] = {}
    for pin_a, _, color, _, _, _, priority in resolved:
        root = find_pin(id(pin_a))
        if root not in net_colors or priority > net_colors[root][0]:
            net_colors[root] = (priority, color)

    # Each connected electrical net gets one wire colour, even when its pins
    # carry different signal-role metadata.
    colored_resolved = [
        (pin_a, pin_b, net_colors[find_pin(id(pin_a))][1], label, route,
         legend_name)
        for pin_a, pin_b, _, label, route, legend_name, _ in resolved
    ]

    for _, _, color, _, _, legend_name in colored_resolved:
        if legend_name:
            legend.setdefault(legend_name, color)

    # classify every wire: jumper, local same-column route, wrap, or channel
    items = []
    for pa_pin, pb_pin, color, label, route, _ in colored_resolved:
        box_a = _owner_box(placed, pa_pin)
        box_b = _owner_box(placed, pb_pin)
        if box_a is box_b and pa_pin.side == pb_pin.side:
            kind = "jumper"
        elif column_edges[id(box_a)] == column_edges[id(box_b)]:
            kind = "local"
        elif (route is not None
              or _faces_away(pa_pin, box_a, box_b)
              or _faces_away(pb_pin, box_b, box_a)):
            kind = "wrap"
        else:
            kind = "channel"
        items.append([pa_pin, pb_pin, color, label, route, box_a, box_b, kind])

    # Channel wires with vertical runs get independent elbow tracks. Reusing a
    # column for disjoint spans makes unrelated connections look joined.
    chan = [it for it in items if it[7] == "channel"]
    straight_eps = 1.5

    def _cc(it):
        a, b = it[5], it[6]
        lo, hi = (a, b) if a.cx <= b.cx else (b, a)
        return (lo.right + hi.x) / 2

    elbow = [it for it in chan if abs(it[0].y - it[1].y) > straight_eps]
    # nested-fan order: wires to lower endpoints take outer (earlier) tracks
    elbow.sort(key=lambda it: -max(it[0].y, it[1].y))

    # Reserve local rails and wrap exits before allocating channel tracks.
    lane_top = 0
    lane_bottom = 0
    wrap_params = {}
    local_params = {}

    def reserve_wrap(it):
        nonlocal lane_top, lane_bottom
        pa_pin, pb_pin, _, _, route, box_a, box_b, _ = it
        if route == "bottom":
            lane_y = parts_bottom + 16 + lane_bottom * LANE_GAP
            lane_bottom += 1
        else:
            lane_y = parts_top - 16 - lane_top * LANE_GAP
            lane_top += 1
        off = len(wrap_params) * WRAP_GAP
        exit_xs = [
            _allocate_wrap_exit_x(
                pin, column_edges[id(box)], off, part_clear[id(box)],
                lane_y, vertical_tracks, number_pads, part_boxes)
            for pin, box in ((pa_pin, box_a), (pb_pin, box_b))
        ]
        wrap_params[id(it)] = (lane_y, exit_xs[0], exit_xs[1])
        for pin, x in ((pa_pin, exit_xs[0]), (pb_pin, exit_xs[1])):
            y0, y1 = sorted((pin.y, lane_y))
            vertical_tracks.append((x, y0, y1))

    vertical_tracks = []
    for it in items:
        if it[7] != "local":
            continue
        pa_pin, pb_pin, _, _, route, box_a, box_b, _ = it
        edges = column_edges[id(box_a)]
        clear = column_clear[id(box_a)]
        side_a = _local_rail_side(pa_pin, pb_pin, edges)
        side_b = _local_rail_side(pb_pin, pa_pin, edges)
        if route == "top":
            lane_y = min(box_a.y, box_b.y) - clear
        elif route == "bottom":
            lane_y = max(box_a.bottom, box_b.bottom) + clear
        elif box_a.bottom <= box_b.y:
            lane_y = (box_a.bottom + box_b.y) / 2
        elif box_b.bottom <= box_a.y:
            lane_y = (box_b.bottom + box_a.y) / 2
        else:
            lane_y = (pa_pin.y + pb_pin.y) / 2

        # An outer lane on a shared rail would pass both pins and retrace.
        if (side_a == side_b and route in ("top", "bottom")
                and not (min(pa_pin.y, pb_pin.y) <= lane_y
                         <= max(pa_pin.y, pb_pin.y))):
            lane_y = (pa_pin.y + pb_pin.y) / 2

        off = len(local_params) * WRAP_GAP
        if side_a == side_b:
            y0 = min(pa_pin.y, pb_pin.y, lane_y)
            y1 = max(pa_pin.y, pb_pin.y, lane_y)
            rail_x = _allocate_local_rail(
                side_a, edges, off, clear, y0, y1,
                vertical_tracks, number_pads, part_boxes)
            exit_x_a = exit_x_b = rail_x
            vertical_tracks.append((rail_x, y0, y1))
        else:
            exit_x_a = _allocate_local_rail(
                side_a, edges, off, clear, min(pa_pin.y, lane_y),
                max(pa_pin.y, lane_y), vertical_tracks, number_pads,
                part_boxes)
            vertical_tracks.append((
                exit_x_a, min(pa_pin.y, lane_y), max(pa_pin.y, lane_y)))
            exit_x_b = _allocate_local_rail(
                side_b, edges, off, clear, min(pb_pin.y, lane_y),
                max(pb_pin.y, lane_y), vertical_tracks, number_pads,
                part_boxes)
            vertical_tracks.append((
                exit_x_b, min(pb_pin.y, lane_y), max(pb_pin.y, lane_y)))
        local_params[id(it)] = (
            lane_y, exit_x_a, exit_x_b, side_a, side_b)

    for it in items:
        if it[7] == "wrap":
            reserve_wrap(it)

    # Keep channel tracks apart from wrap exits and other tracks only where
    # their vertical spans overlap.
    for it in elbow:
        a, b = it[5], it[6]
        lo, hi = (a, b) if a.cx <= b.cx else (b, a)
        cc = (lo.right + hi.x) / 2
        min_x = lo.right + TRACK_MARGIN
        max_x = hi.x - TRACK_MARGIN
        if max_x < min_x:
            min_x, max_x = lo.right + 1, hi.x - 1
        y0, y1 = sorted((it[0].y, it[1].y))

        def clear_track(x, gap):
            return (_clear_of_number_pads(x, y0, y1, number_pads)
                    and _clear_of_part_bodies(x, y0, y1, part_boxes)
                    and all(y1 < used_y0 or y0 > used_y1
                            or abs(x - used_x) >= gap
                            for used_x, used_y0, used_y1 in vertical_tracks))

        candidates = [min_x + i for i in range(max(0, int(max_x - min_x)) + 1)]
        spaced = [x for x in candidates if clear_track(x, TRACK_GAP)]
        if not spaced:
            spaced = [x for x in candidates if clear_track(x, TRACK_GAP_MIN)]
            if not spaced:
                it[7] = "wrap"
                reserve_wrap(it)
                continue
        x = min(spaced, key=lambda candidate: abs(candidate - cc))
        vertical_tracks.append((x, y0, y1))
        it.append(x)
    for it in chan:
        if it[7] == "channel" and len(it) == 8:
            # straight wire: centre track -> flat run
            it.append(_cc(it))

    for it in items:
        pa_pin, pb_pin, color, label, route, box_a, box_b, kind = it[:8]
        if kind == "jumper":
            dist = abs(pa_pin.y - pb_pin.y) + abs(pa_pin.x - pb_pin.x)
            pts = _side_jumper(pa_pin, pb_pin, box_a, 12 + dist * 0.16)
            wires.append(RoutedWire(_clean(pts), color, label))
            continue
        if kind == "channel":
            track_x = it[8]
            appr_a = _approach(pa_pin, box_a, box_b, track_x, 0,
                               column_edges[id(box_a)])
            appr_b = _approach(pb_pin, box_b, box_a, track_x, 0,
                               column_edges[id(box_b)])
            wires.append(RoutedWire(_clean(appr_a + list(reversed(appr_b))),
                                    color, label))
            continue
        if kind == "local":
            lane_y, exit_x_a, exit_x_b, side_a, side_b = local_params[id(it)]
            pts_a = _local_exit(
                pa_pin, box_a, side_a, exit_x_a, lane_y,
                column_clear[id(box_a)])
            pts_b = _local_exit(
                pb_pin, box_b, side_b, exit_x_b, lane_y,
                column_clear[id(box_b)])
            wires.append(RoutedWire(
                _clean(pts_a + list(reversed(pts_b))), color, label))
            continue
        # Wrap around the top (default) or bottom on its assigned lane.
        lane_y, exit_x_a, exit_x_b = wrap_params[id(it)]
        pts = _route_around(pa_pin, box_a, pb_pin, box_b, lane_y,
                            part_clear[id(box_a)], part_clear[id(box_b)],
                            exit_x_a, exit_x_b)
        wires.append(RoutedWire(_clean(pts), color, label))

    # 4. cards in a far-right column
    cards: list[PlacedCard] = []
    right_edge = max((p.box.right for p in placed.values()), default=LEFT)
    right_edge = max(
        right_edge,
        max((x for wire in wires for x, _ in wire.points), default=LEFT),
    )
    cx = right_edge + CHANNEL * 0.55
    cy = TOP
    for ann in diagram.annotations:
        rows = ann.rows
        n = len(rows)
        lines = wrap_card_text(ann.text) if ann.text else []
        # baseline of the last drawn line; +18 below matches the header gap above
        if lines:
            last = FIRST_ROW + n * ROW_H + (len(lines) - 1) * TEXT_LH
        else:
            last = FIRST_ROW + (n - 1) * ROW_H
        h = last + 18
        cards.append(PlacedCard(Box(cx, cy, CARD_W, h), ann.card, rows, ann.text))
        cy += h + CARD_GAP

    # 5. bounds
    xs = [p.box.x for p in placed.values()] + [p.box.right for p in placed.values()]
    ys = [p.box.y for p in placed.values()] + [p.box.bottom for p in placed.values()]
    for wr in wires:
        for (px, py) in wr.points:
            xs.append(px)
            ys.append(py)
    for c in cards:
        xs += [c.box.x, c.box.right]
        ys += [c.box.y, c.box.bottom]
    shift_x = max(0.0, LEFT - min(xs)) if xs else 0.0
    shift_y = max(0.0, TOP - min(ys)) if ys else 0.0
    if shift_x or shift_y:
        for part in placed.values():
            part.box.x += shift_x
            part.box.y += shift_y
            for pin in part.pins:
                pin.x += shift_x
                pin.y += shift_y
        for wire in wires:
            wire.points = [(x + shift_x, y + shift_y)
                           for x, y in wire.points]
        for card in cards:
            card.box.x += shift_x
            card.box.y += shift_y
        xs = [x + shift_x for x in xs]
        ys = [y + shift_y for y in ys]
    width = (max(xs) if xs else 400) + LEFT
    # leave a clear gap below the workspace, then room for the legend band
    height = (max(ys) if ys else 300) + 56 + 52

    return Geometry(
        parts=list(placed.values()),
        wires=wires,
        cards=cards,
        legend=list(legend.items()),
        width=width,
        height=height,
        title=diagram.title,
        subtitle=diagram.subtitle,
    )


def _owner_box(placed: dict[str, PlacedPart], pin: PlacedPin) -> Box:
    for p in placed.values():
        if pin in p.pins:
            return p.box
    raise KeyError("pin has no owner")


def _faces_away(pin: PlacedPin, own: Box, other: Box) -> bool:
    """True if the pin is on the side pointing away from the other part."""
    other_is_right = other.cx >= own.cx
    if pin.side == "right":
        return not other_is_right
    if pin.side == "left":
        return other_is_right
    return False  # top/bottom always need a small detour, handled in approach


def _column_rail(side: str, edges, clear: float, off: float) -> float:
    left, right, previous_right, next_left = edges
    if side == "left":
        x = left - clear - off
        return max(x, previous_right + clear) if previous_right is not None else x
    x = right + clear + off
    return min(x, next_left - clear) if next_left is not None else x


def _rail_candidates(side: str, edges, off: float, clear: float,
                     count: int) -> list[float]:
    left, right, previous_right, next_left = edges
    if side == "left":
        high = left - clear
        preferred = high - off
        if previous_right is None:
            return [preferred - i * TRACK_GAP for i in range(count)]
        low = previous_right + clear
    else:
        low = right + clear
        preferred = low + off
        if next_left is None:
            return [preferred + i * TRACK_GAP for i in range(count)]
        high = next_left - clear
    if high < low:
        return [preferred]
    candidates = [low + i for i in range(int(high - low) + 1)]
    return sorted(candidates, key=lambda x: abs(x - preferred))


def _local_rail_side(pin: PlacedPin, other: PlacedPin, edges) -> str:
    if pin.side in ("left", "right"):
        return pin.side
    if other.side in ("left", "right"):
        return other.side
    left, right, _, _ = edges
    return "left" if pin.x - left < right - pin.x else "right"


def _allocate_local_rail(side: str, edges, off: float, clear: float,
                         y0: float, y1: float, tracks, number_pads,
                         part_boxes) -> float:
    candidates = _rail_candidates(side, edges, off, clear, len(tracks) + 20)
    for gap in (TRACK_GAP, TRACK_GAP_MIN):
        available = [
            x for x in candidates
            if _clear_of_number_pads(x, y0, y1, number_pads)
            and _clear_of_part_bodies(x, y0, y1, part_boxes)
            and all(y1 < used_y0 or y0 > used_y1
                    or abs(x - used_x) >= gap
                    for used_x, used_y0, used_y1 in tracks)
        ]
        if available:
            return available[0]
    raise ValueError("Unable to allocate local track with minimum spacing")


def _local_exit(pin: PlacedPin, box: Box, side: str, rail_x: float,
                lane_y: float, clear: float) -> list[tuple[float, float]]:
    if pin.side in ("left", "right"):
        return [(pin.x, pin.y), (rail_x, pin.y), (rail_x, lane_y)]
    outward = ((pin.side == "top" and lane_y < box.y)
               or (pin.side == "bottom" and lane_y > box.bottom))
    if outward:
        return [(pin.x, pin.y), (pin.x, lane_y), (rail_x, lane_y)]
    escape_y = box.y - clear if pin.side == "top" else box.bottom + clear
    return [
        (pin.x, pin.y), (pin.x, escape_y), (rail_x, escape_y),
        (rail_x, lane_y),
    ]


def _allocate_wrap_exit_x(pin: PlacedPin, edges, off: float, clear: float,
                          lane_y: float, tracks, number_pads,
                          part_boxes) -> float:
    sides = [pin.side] if pin.side in ("left", "right") else ["left", "right"]
    count = len(tracks) + 20
    candidates = [
        x
        for side in sides
        for x in _rail_candidates(side, edges, off, clear, count)
    ]
    y0, y1 = sorted((pin.y, lane_y))

    def clear_track(x: float, gap: float) -> bool:
        return (_clear_of_number_pads(x, y0, y1, number_pads)
                and _clear_of_part_bodies(x, y0, y1, part_boxes)
                and all(y1 < used_y0 or y0 > used_y1
                        or abs(x - used_x) >= gap
                        for used_x, used_y0, used_y1 in tracks))

    for gap in (TRACK_GAP, TRACK_GAP_MIN):
        available = [x for x in candidates if clear_track(x, gap)]
        if available:
            if pin.side in ("top", "bottom"):
                return min(available, key=lambda x: abs(x - pin.x))
            return available[0]
    raise ValueError("Unable to allocate wrap exit with minimum track spacing")


def _number_pad_bounds(pin: PlacedPin) -> tuple[float, float, float, float]:
    if pin.side in ("left", "right"):
        x = pin.x - (NUMPAD_W - 4) if pin.side == "left" else pin.x - 4
        y = pin.y - NUMPAD_H / 2
        return x, y, x + NUMPAD_W, y + NUMPAD_H
    x = pin.x - NUMPAD_H / 2
    y = pin.y - (NUMPAD_W - 4) if pin.side == "top" else pin.y - 4
    return x, y, x + NUMPAD_H, y + NUMPAD_W


def _clear_of_number_pads(
        x: float, y0: float, y1: float,
        number_pads: list[tuple[float, float, float, float]]) -> bool:
    return all(
        y1 <= top - PAD_ROUTE_CLEARANCE
        or y0 >= bottom + PAD_ROUTE_CLEARANCE
        or x <= left - PAD_ROUTE_CLEARANCE
        or x >= right + PAD_ROUTE_CLEARANCE
        for left, top, right, bottom in number_pads
    )


def _clear_of_part_bodies(x: float, y0: float, y1: float,
                          part_boxes: list[Box]) -> bool:
    return all(
        y1 <= box.y or y0 >= box.bottom
        or x <= box.x - PAD_ROUTE_CLEARANCE
        or x >= box.right + PAD_ROUTE_CLEARANCE
        for box in part_boxes
    )


def _approach(pin: PlacedPin, own: Box, other: Box,
              track_x: float, lane_y: float, column_edges
              ) -> list[tuple[float, float]]:
    dir_right = other.cx >= own.cx  # channel is to the right of own part
    facing = "right" if dir_right else "left"
    pts: list[tuple[float, float]] = [(pin.x, pin.y)]
    if pin.side == facing:
        ex = own.right + STUB if dir_right else own.x - STUB
        pts.append((ex, pin.y))
        pts.append((track_x, pin.y))
        return pts
    # route around via the lane above the parts
    if pin.side == "left":
        sx = _column_rail("left", column_edges, STUB, 0)
        pts.append((sx, pin.y))
        pts.append((sx, lane_y))
    elif pin.side == "right":
        sx = _column_rail("right", column_edges, STUB, 0)
        pts.append((sx, pin.y))
        pts.append((sx, lane_y))
    else:
        escape_y = (own.y - STUB if pin.side == "top"
                    else own.bottom + STUB)
        side = "right" if dir_right else "left"
        sx = _column_rail(side, column_edges, STUB, 0)
        pts.extend([(pin.x, escape_y), (sx, escape_y), (sx, lane_y)])
    pts.append((track_x, lane_y))
    return pts


def _drop_to_lane(pin: PlacedPin, box: Box, lane_y: float,
                  clear: float, exit_x: float
                  ) -> list[tuple[float, float]]:
    """Exit the whole part column before running to the outer routing lane."""
    if pin.side in ("left", "right"):
        return [(pin.x, pin.y), (exit_x, pin.y), (exit_x, lane_y)]
    escape_y = box.y - clear if pin.side == "top" else box.bottom + clear
    return [(pin.x, pin.y), (pin.x, escape_y), (exit_x, escape_y),
            (exit_x, lane_y)]


def _route_around(pa: PlacedPin, box_a: Box, pb: PlacedPin, box_b: Box,
                  lane_y: float, clear_a: float,
                  clear_b: float, exit_x_a: float, exit_x_b: float
                  ) -> list[tuple[float, float]]:
    """Route a wire around the top/bottom: both ends drop to a shared lane near
    their own part edge, then meet along the lane (kept out of the channel)."""
    a = _drop_to_lane(pa, box_a, lane_y, clear_a, exit_x_a)
    b = _drop_to_lane(pb, box_b, lane_y, clear_b, exit_x_b)
    return a + list(reversed(b))


def _side_jumper(a: PlacedPin, b: PlacedPin, box: Box,
                 depth: float) -> list[tuple[float, float]]:
    """A short orthogonal jumper between two pins on the same edge of one part,
    bulging ``depth`` px outward from that edge."""
    if a.side == "left":
        x = box.x - depth
        return [(a.x, a.y), (x, a.y), (x, b.y), (b.x, b.y)]
    if a.side == "right":
        x = box.right + depth
        return [(a.x, a.y), (x, a.y), (x, b.y), (b.x, b.y)]
    if a.side == "top":
        y = box.y - depth
        return [(a.x, a.y), (a.x, y), (b.x, y), (b.x, b.y)]
    y = box.bottom + depth
    return [(a.x, a.y), (a.x, y), (b.x, y), (b.x, b.y)]


def _nearest_pair(ca: list[PlacedPin], cb: list[PlacedPin]):
    best = None
    best_d = None
    for a in ca:
        for b in cb:
            d = (a.x - b.x) ** 2 + (a.y - b.y) ** 2
            if best_d is None or d < best_d:
                best_d = d
                best = (a, b)
    return best


def _clean(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for p in points:
        if not out or (abs(p[0] - out[-1][0]) > 0.01 or abs(p[1] - out[-1][1]) > 0.01):
            out.append(p)
    return out
