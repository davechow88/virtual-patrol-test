import pytest
from conftest import person

from vpatrol.contracts import CameraState, ZoneEmpty
from vpatrol.patrol.checks import evaluate, to_view


def st(dets, online=True):
    return CameraState(camera="x", online=online, last_frame_at=1.0, detections=dets)


def test_person_standing_in_zone_fails_zone_empty(site):
    cam = site.camera("cam1")  # lobby_floor = lower part of frame
    res = evaluate([ZoneEmpty(zone_empty="lobby_floor")], [st([person(0.4, 0.3, 0.5, 0.8)])], cam, None)
    assert not res[0].passed and "1 person" in res[0].detail


def test_person_outside_zone_passes(site):
    cam = site.camera("cam1")
    res = evaluate([ZoneEmpty(zone_empty="lobby_floor")], [st([person(0.4, 0.05, 0.5, 0.3)])], cam, None)
    assert res[0].passed


def test_preset_only_sees_its_own_part_of_the_frame(site):
    cam = site.camera("cam4")  # left preset covers x 0.0-0.55
    far_right = [st([person(0.8, 0.2, 0.9, 0.9)])]
    assert evaluate([ZoneEmpty(zone_empty="fence_line")], far_right, cam, "left")[0].passed
    assert not evaluate([ZoneEmpty(zone_empty="fence_line")], far_right, cam, "right")[0].passed


def test_offline_sample_fails_camera_online(site):
    res = evaluate(["camera_online"], [st([]), st([], online=False)], site.camera("cam2"), None)
    assert not res[0].passed


def test_brief_motion_passes_but_sustained_motion_fails(site):
    cam, z = site.camera("cam3"), [ZoneEmpty(zone_empty="corridor")]
    m = person(0.2, 0.2, 0.4, 0.9, label="motion")
    assert evaluate(z, [st([m]), st([]), st([])], cam, None)[0].passed
    assert not evaluate(z, [st([m]), st([m]), st([])], cam, None)[0].passed


def test_vehicle_counts_as_an_object(site):
    res = evaluate([ZoneEmpty(zone_empty="driveway")], [st([person(0.1, 0.4, 0.4, 0.9, label="car")])],
                   site.camera("cam2"), None)
    assert not res[0].passed and "car" in res[0].detail


def test_to_view_maps_into_crop():
    assert to_view((0.5, 0.0, 0.6, 1.0), (0.5, 0.0, 1.0, 1.0)) == pytest.approx((0.0, 0.0, 0.2, 1.0))
    assert to_view((0.0, 0.0, 0.1, 1.0), (0.5, 0.0, 1.0, 1.0)) is None
