import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "tolerances.toml"


@dataclass(frozen=True, slots=True)
class Tolerances:
    """Hold the versioned absolute render-oracle tolerances."""

    t1_box_pt: float
    t1_canvas_alpha: int
    t2_channel: int
    t2_edge_erosion_px: int
    t2_output_edge_channel: int
    t3_channel: int


@cache
def tolerances() -> Tolerances:
    """Load tolerances and require a rationale for every value."""
    payload = tomllib.loads(_PATH.read_text())
    if set(payload) != set(Tolerances.__dataclass_fields__):
        raise ValueError("tolerance file does not match the oracle")
    for name, entry in payload.items():
        if not isinstance(entry.get("rationale"), str) or not entry["rationale"].strip():
            raise ValueError(f"tolerance {name} has no rationale")
    return Tolerances(
        t1_box_pt=float(payload["t1_box_pt"]["value"]),
        t1_canvas_alpha=int(payload["t1_canvas_alpha"]["value"]),
        t2_channel=int(payload["t2_channel"]["value"]),
        t2_edge_erosion_px=int(payload["t2_edge_erosion_px"]["value"]),
        t2_output_edge_channel=int(payload["t2_output_edge_channel"]["value"]),
        t3_channel=int(payload["t3_channel"]["value"]),
    )
