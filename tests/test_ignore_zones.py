"""Exact-pixel semantics for ignore zones."""
import importlib.util
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("ignore_zones_plugin", ROOT / "plugins/ignore_zones/plugin.py")
Z = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = Z
spec.loader.exec_module(Z)


def payload(mask, left=0, top=0):
    return {"box": [left, top, mask.shape[1], mask.shape[0]], "rle": Z.CODEC.encode_rle(mask)}


def test_only_a_fully_contained_mask_is_ignored():
    zone = np.zeros((6, 6), dtype=bool); zone[1:5, 1:5] = True
    inside = np.ones((2, 2), dtype=bool)
    crossing = np.ones((2, 2), dtype=bool)
    assert Z.contains(payload(zone), payload(inside, 2, 2))
    assert not Z.contains(payload(zone), payload(crossing, 4, 4))


def test_zone_keyframes_hold_per_camera_without_replacing_other_cameras():
    zones = {"cam1": {"5": {"name": "first"}, "20": {"name": "later"}},
             "cam2": {"7": {"name": "other camera"}}}
    assert Z.zone_from_state(zones, "cam1", 6)["name"] == "first"
    assert Z.zone_from_state(zones, "cam1", 20)["name"] == "later"
    assert Z.zone_from_state(zones, "cam2", 99)["name"] == "other camera"


def test_portable_export_keeps_source_geometry_and_orders_keyframes():
    class DB:
        @staticmethod
        def one(_sql, _capture_id):
            return {"id": 7, "key": "session", "name": "Session"}

        @staticmethod
        def all(_sql, _capture_id):
            return [
                {"key": "cam1", "width": 1920, "height": 1080},
                {"key": "cam2", "width": 1920, "height": 1080},
            ]

    class Host:
        db = DB()

        @staticmethod
        def replay_ops(_capture_id, _namespace):
            return [
                {"kind": "ignore_zones.set", "payload": {
                    "stream": "cam1", "frame": 20,
                    "payload": {"box": [2, 3, 1, 1], "rle": "0,1"}}},
                {"kind": "ignore_zones.set", "payload": {
                    "stream": "cam1", "frame": 0,
                    "payload": {"box": [0, 0, 1, 1], "rle": "0,1"}}},
            ]

    doc = Z.export_document(Host(), 7)
    assert doc["format"] == "quorum.ignore-zones/v1"
    assert doc["coordinate_space"] == "source_pixels"
    assert doc["streams"]["cam1"]["width"] == 1920
    assert [z["frame"] for z in doc["streams"]["cam1"]["keyframes"]] == [0, 20]
    assert doc["streams"]["cam2"]["keyframes"] == []


if __name__ == "__main__":
    test_only_a_fully_contained_mask_is_ignored()
    print("ignore-zone containment passed")
