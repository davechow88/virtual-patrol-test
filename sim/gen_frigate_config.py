"""Generate frigate/config.yml from config/site.yaml (probes each stream's size)."""
import json
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vpatrol.contracts import load_site

site = load_site("config/site.yaml")
cams = {}
dims = {}
for c in site.cameras:
    url = f"{site.rtsp_base}/{c.id}".replace("localhost", "127.0.0.1")
    out = subprocess.run(["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height", "-of", "json", url],
                         capture_output=True, text=True, check=True)
    s = json.loads(out.stdout)["streams"][0]
    dims[c.id] = [s["width"], s["height"]]
    cams[c.id] = {
        "ffmpeg": {"inputs": [{"path": url, "input_args": "preset-rtsp-restream", "roles": ["detect"]}]},
        "detect": {"enabled": True, "width": s["width"], "height": s["height"], "fps": 5},
        "objects": {"track": ["person", "car", "bicycle"]},
        "snapshots": {"enabled": True, "retain": {"default": 7}},
        "record": {"enabled": False},
    }
cfg = {"mqtt": {"host": "127.0.0.1", "port": 1883},
       "detectors": {"cpu1": {"type": "cpu", "num_threads": 3}},
       "cameras": cams}
Path("frigate/config.yml").write_text(yaml.safe_dump(cfg, sort_keys=False))
Path("frigate/dims.json").write_text(json.dumps(dims))
print(json.dumps(dims))
