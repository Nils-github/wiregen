from pathlib import Path
from xml.etree import ElementTree

import yaml

from wiregen.connections import expand
from wiregen.layout import NUMPAD_H, NUMPAD_W, build
from wiregen.library import Library
from wiregen.model import Diagram
from wiregen.render import render
from wiregen.table import build_rows
from wiregen.theme import DEFAULT_THEME, THEMES, get_theme
from wiregen.validate import validate

EXAMPLE = Path(__file__).parent.parent / "examples" / "pcm1808_to_dspi.yaml"
WT32_EXAMPLE = Path(__file__).parent.parent / "examples" / "wt32-eth01.yaml"
ROUTING_EXAMPLE = Path(__file__).parent.parent / "examples" / "riden-network.yaml"


def _load():
    lib = Library.load()
    diagram = Diagram.model_validate(yaml.safe_load(EXAMPLE.read_text()))
    return diagram, lib


def _shares_collinear_segment(a, b):
    for (ax1, ay1), (ax2, ay2) in zip(a, a[1:]):
        for (bx1, by1), (bx2, by2) in zip(b, b[1:]):
            if ay1 == ay2 == by1 == by2:
                overlap = min(max(ax1, ax2), max(bx1, bx2)) - max(
                    min(ax1, ax2), min(bx1, bx2))
                if overlap > 1:
                    return True
            elif ax1 == ax2 == bx1 == bx2:
                overlap = min(max(ay1, ay2), max(by1, by2)) - max(
                    min(ay1, ay2), min(by1, by2))
                if overlap > 1:
                    return True
    return False


def test_library_loads():
    lib = Library.load()
    assert "pico2" in lib.ids()
    assert "pcm1808" in lib.ids()          # bare IC
    assert "pcm1808_board" in lib.ids()    # purple breakout
    assert "wt32-eth01" in lib.ids()


def test_board_has_purple_substrate():
    lib = Library.load()
    board = lib.get("pcm1808_board")
    assert board.color and board.color.startswith("#")
    assert len(board.decorations) > 0


def test_example_validates_clean():
    diagram, lib = _load()
    issues = validate(diagram, lib)
    assert [i for i in issues if i.severity == "error"] == []


def test_wt32_example_validates_and_renders():
    lib = Library.load()
    diagram = Diagram.model_validate(yaml.safe_load(WT32_EXAMPLE.read_text()))
    assert [i for i in validate(diagram, lib) if i.severity == "error"] == []
    geometry = build(diagram, lib)
    svg = render(geometry)
    assert "WT32-ETH01" in svg

    specs = expand(diagram)
    roots = {}

    def find(node):
        roots.setdefault(node, node)
        if roots[node] != node:
            roots[node] = find(roots[node])
        return roots[node]

    for spec in specs:
        a = (spec.a.instance, spec.a.token)
        b = (spec.b.instance, spec.b.token)
        roots[find(b)] = find(a)
    net_ids = [find((spec.a.instance, spec.a.token)) for spec in specs]
    for i, wire in enumerate(geometry.wires):
        for j in range(i + 1, len(geometry.wires)):
            if net_ids[i] == net_ids[j]:
                continue
            assert not _shares_collinear_segment(
                wire.points, geometry.wires[j].points)


def test_top_and_bottom_pin_numbers_render():
    lib = Library.load()
    diagram = Diagram.model_validate({
        "parts": {
            "cap": {"part": "100uF-elco", "label": "Capacitor"},
            "led": {"part": "led", "label": "Indicator"},
        },
    })
    geo = build(diagram, lib)
    svg = render(geo)
    assert ">1</text>" in svg
    assert ">2</text>" in svg
    labels = {
        element.text: float(element.attrib["y"])
        for element in ElementTree.fromstring(svg).iter()
        if element.tag.endswith("text") and element.text
    }
    for part in geo.parts:
        edge_pins = [pin for pin in part.pins
                     if pin.side in ("top", "bottom")]
        for pin in edge_pins:
            assert abs(labels[part.label] - labels[pin.text]) > 10


def test_routes_avoid_numbered_pin_pads():
    lib = Library.load()
    diagram = Diagram.model_validate(yaml.safe_load(ROUTING_EXAMPLE.read_text()))
    geo = build(diagram, lib)
    pads = []
    for part in geo.parts:
        for pin in part.pins:
            if not pin.number:
                continue
            if pin.side in ("left", "right"):
                x = pin.x - (NUMPAD_W - 4) if pin.side == "left" else pin.x - 4
                y = pin.y - NUMPAD_H / 2
                rect = (x, y, x + NUMPAD_W, y + NUMPAD_H)
            else:
                x = pin.x - NUMPAD_H / 2
                y = pin.y - (NUMPAD_W - 4) if pin.side == "top" else pin.y - 4
                rect = (x, y, x + NUMPAD_H, y + NUMPAD_W)
            pads.append((pin.x, pin.y, rect))

    for wire in geo.wires:
        endpoints = (wire.points[0], wire.points[-1])
        for pin_x, pin_y, (left, top, right, bottom) in pads:
            if (pin_x, pin_y) in endpoints:
                continue
            for (x1, y1), (x2, y2) in zip(wire.points, wire.points[1:]):
                if y1 == y2:
                    intersects = (top <= y1 <= bottom
                                  and max(min(x1, x2), left)
                                  <= min(max(x1, x2), right))
                else:
                    intersects = (left <= x1 <= right
                                  and max(min(y1, y2), top)
                                  <= min(max(y1, y2), bottom))
                assert not intersects


def test_wire_tracks_stay_inside_canvas():
    lib = Library.load()
    diagram = Diagram.model_validate(yaml.safe_load(ROUTING_EXAMPLE.read_text()))
    geo = build(diagram, lib)

    for wire in geo.wires:
        for x, y in wire.points:
            assert 0 <= x < geo.width
            assert 0 <= y < geo.height


def test_tracks_on_the_same_net_share_a_color():
    lib = Library.load()
    diagram = Diagram.model_validate({
        "parts": {
            "r": {"part": "resistor", "region": "left"},
            "adc": {"part": "pcm1808_board", "region": "right"},
        },
        "connections": [
            {"from": "r.1", "to": "adc.BCK", "color": "#123456"},
            {"from": "r.1", "to": "adc.LRC"},
        ],
    })
    geo = build(diagram, lib)

    assert len(geo.wires) == 2
    assert {wire.color for wire in geo.wires} == {"#123456"}


def test_riden_header_gnd_track_is_not_hidden_by_parallel_tracks():
    lib = Library.load()
    diagram = Diagram.model_validate(yaml.safe_load(ROUTING_EXAMPLE.read_text()))
    specs = expand(diagram)
    geo = build(diagram, lib)
    target_index = next(
        i for i, spec in enumerate(specs)
        if (spec.a.instance, spec.a.token, spec.b.instance, spec.b.token)
        == ("j1", "GND", "wt32", "GND")
    )
    target = geo.wires[target_index]

    for i, wire in enumerate(geo.wires):
        if i == target_index:
            continue
        for (x1, y1), (x2, y2) in zip(target.points, target.points[1:]):
            if x1 != x2:
                continue
            for (other_x1, other_y1), (other_x2, other_y2) in zip(
                    wire.points, wire.points[1:]):
                if other_x1 != other_x2:
                    continue
                overlap = min(max(y1, y2), max(other_y1, other_y2)) - max(
                    min(y1, y2), min(other_y1, other_y2))
                if overlap > 0:
                    assert abs(x1 - other_x1) >= DEFAULT_THEME.wire_casing_w


def test_stacked_part_connections_use_local_routes():
    lib = Library.load()
    diagram = Diagram.model_validate(yaml.safe_load(ROUTING_EXAMPLE.read_text()))
    geo = build(diagram, lib)
    targets = {
        ("SD1", "CS", "R2", "2"),
        ("R2", "1", "SD1", "3V3"),
        ("j1", "GND", "C1", "-"),
        ("R3", "2", "led1", "A"),
        ("j1", "5V", "C1", "+"),
    }
    found = set()
    for spec, wire in zip(expand(diagram), geo.wires):
        key = (spec.a.instance, spec.a.token, spec.b.instance, spec.b.token)
        if key not in targets:
            continue
        found.add(key)
        endpoint_ys = (wire.points[0][1], wire.points[-1][1])
        route_ys = [y for _, y in wire.points]
        if key == ("SD1", "CS", "R2", "2"):
            assert min(route_ys) == min(endpoint_ys)
            assert max(route_ys) == max(endpoint_ys)
            for (x1, y1), (x2, y2), (x3, y3) in zip(
                    wire.points, wire.points[1:], wire.points[2:]):
                if x1 == x2 == x3:
                    assert (y2 - y1) * (y3 - y2) >= 0
        else:
            assert min(route_ys) >= min(endpoint_ys) - 40
            assert max(route_ys) <= max(endpoint_ys) + 40
    assert found == targets


def test_example_renders_svg():
    diagram, lib = _load()
    svg = render(build(diagram, lib))
    assert svg.startswith("<svg")
    assert svg.rstrip().endswith("</svg>")
    assert "PCM1808" in svg


def test_annotation_cards_do_not_cover_tracks():
    lib = Library.load()
    diagram = Diagram.model_validate(yaml.safe_load(ROUTING_EXAMPLE.read_text()))
    geo = build(diagram, lib)
    rightmost_track = max(x for wire in geo.wires for x, _ in wire.points)

    assert geo.cards
    assert all(card.box.x > rightmost_track for card in geo.cards)


def test_bus_expands_to_four_wires():
    diagram, lib = _load()
    geo = build(diagram, lib)
    # 4 i2s + 5v + 3v3 + gnd + 3 strapping jumpers = 10 wires
    assert len(geo.wires) == 10


def test_connection_table_has_rows():
    diagram, lib = _load()
    rows = build_rows(diagram, lib)
    pairs = {(a_pin, b_pin) for _, a_pin, _, b_pin, _ in rows}
    assert ("GP14", "BCK") in pairs
    assert ("GP4", "OUT") in pairs


def test_themes_render_and_adapt():
    diagram, lib = _load()
    for name, theme in THEMES.items():
        svg = render(build(diagram, lib, theme), theme)
        assert f'fill="{theme.bg}"' in svg
    # default (dark) has a light ground wire; light theme a dark one
    assert get_theme("neutral-dark").nets["gnd"] != get_theme("light").nets["gnd"]


def test_unknown_theme_raises():
    try:
        get_theme("does-not-exist")
    except KeyError as e:
        assert "does-not-exist" in str(e)
    else:
        raise AssertionError("expected KeyError")


def test_unknown_pin_is_error():
    lib = Library.load()
    d = Diagram.model_validate({
        "parts": {"pico": {"part": "pico2", "region": "left"},
                  "adc": {"part": "pcm1808", "region": "right"}},
        "connections": [{"from": "pico.GP999", "to": "adc.BCK"}],
    })
    issues = validate(d, lib)
    assert any(i.severity == "error" and "GP999" in i.message for i in issues)
