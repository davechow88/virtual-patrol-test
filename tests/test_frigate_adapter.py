import json

from vpatrol.detection.frigate import FrigateDetector


def make(site, tmp_path):
    dims = tmp_path / "dims.json"
    dims.write_text(json.dumps({c.id: [800, 400] for c in site.cameras}))
    d = FrigateDetector(site, dims_file=str(dims))
    for w in d._frames.values():  # pretend video is flowing
        w.last_frame_at = 9e12
    d.pipeline_ok = lambda: True  # pretend MQTT + Frigate are up
    return d


def ev(t, oid, cam="cam1", label="person", box=(80, 40, 160, 360), fp=False):
    return {"type": t, "after": {"id": oid, "camera": cam, "label": label, "box": list(box),
                                 "score": 0.9, "false_positive": fp}}


def test_event_box_is_normalised_and_end_removes_it(site, tmp_path):
    d = make(site, tmp_path)
    d.handle_event(ev("new", "a"))
    assert d.state("cam1").detections[0].box == (0.1, 0.1, 0.2, 0.9)
    d.handle_event(ev("end", "a"))
    assert d.state("cam1").detections == []


def test_false_positive_is_ignored(site, tmp_path):
    d = make(site, tmp_path)
    d.handle_event(ev("new", "a", fp=True))
    assert d.state("cam1").detections == []


def test_live_count_zero_clears_lingering_objects_of_that_label_only(site, tmp_path):
    d = make(site, tmp_path)
    d.handle_event(ev("new", "a"))
    d.handle_event(ev("new", "b", label="car"))
    d.handle_count("cam1", "person", 0)
    assert [x.label for x in d.state("cam1").detections] == ["car"]


def test_frigate_down_marks_cameras_offline(site, tmp_path):
    d = make(site, tmp_path)
    d.handle_event(ev("new", "a"))
    d.pipeline_ok = lambda: False
    st = d.state("cam1")
    assert not st.online and st.detections == []
