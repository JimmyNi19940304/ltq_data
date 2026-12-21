"""The saved standard ladder, and the transform from a local ladder onto it.

The calibration app nominates one ladder run as the standard and saves its index
to retention-time table here. The main app then reads it, fits a transform from
whatever ladder was run alongside a compound onto that standard, and reports the
compound's retention times on the standard's time axis.

Folder layout, created beside the `ladder_dir` from config.json:

    <parent>/standard_ladder/<ladder>_<saved>.json   one file per saved standard
    <parent>/compound/<compound>/...                 normalized compound results

Every save is kept, and the main app chooses which standard to fit onto. The
single standard.json (plus archive/) of earlier versions is still read.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import numpy as np

from .calibration import MODELS, coefficient_names, fit_polynomial

STANDARD_DIRNAME = "standard_ladder"
COMPOUND_DIRNAME = "compound"
STANDARD_FILE = "standard.json"
FORMAT_VERSION = 2


class StandardError_(RuntimeError):
    """Raised when a standard cannot be read or written."""


def folders(ladder_dir, create=False):
    """Where the standard and compound folders live, given the ladder folder."""
    parent = Path(ladder_dir).expanduser().resolve().parent
    paths = {
        "parent": parent,
        "standard_dir": parent / STANDARD_DIRNAME,
        "compound_dir": parent / COMPOUND_DIRNAME,
    }
    # the single-file layout of earlier versions, still read so nothing is lost
    paths["standard_file"] = paths["standard_dir"] / STANDARD_FILE
    paths["archive_dir"] = paths["standard_dir"] / "archive"
    if create:
        for key in ("standard_dir", "compound_dir"):
            paths[key].mkdir(parents=True, exist_ok=True)
    return paths


def _safe(text):
    return "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(text)) or "standard"


def save_standard(ladder_dir, *, name, peaks, masses, params, selected_indexes=None,
                  source_file=None, n_ladder_peaks=None, note=None,
                  manual_indexes=None, absent_indexes=None):
    """Write a standard to its own file in standard_ladder/.

    Every save is kept: the file is named after the ladder and the time it was
    saved, so saving another standard, or the same ladder again with other
    ticks, never overwrites an earlier one. The main app chooses among them.

    `peaks` maps ladder index -> retention time. Only the indexes in
    `selected_indexes` are recorded as usable for fitting, so an index the
    operator judged bad on page 1 cannot quietly come back later.
    """
    paths = folders(ladder_dir, create=True)
    peaks = {int(k): float(v) for k, v in peaks.items()}
    if len(peaks) < 2:
        raise StandardError_("A standard needs at least two ladder peaks.")
    usable = (sorted(int(i) for i in selected_indexes if int(i) in peaks)
              if selected_indexes is not None else sorted(peaks))
    if len(usable) < 2:
        raise StandardError_(
            "At least two ladder indexes must be ticked for the standard to be usable."
        )

    now = datetime.now().astimezone()
    record = {
        "format_version": FORMAT_VERSION,
        "name": name,
        "saved_at": now.isoformat(timespec="seconds"),
        "source_file": str(source_file) if source_file else None,
        "ladder_masses": [float(m) for m in masses],
        "params": params.to_dict() if hasattr(params, "to_dict") else dict(params or {}),
        "peaks": {str(k): round(v, 6) for k, v in sorted(peaks.items())},
        "usable_indexes": usable,
        "n_ladder_peaks": int(n_ladder_peaks if n_ladder_peaks is not None else len(peaks)),
        "note": note,
        # peaks placed by hand on page 1, and indexes marked as having no peak
        "manual_indexes": sorted(int(i) for i in (manual_indexes or [])),
        "absent_indexes": sorted(int(i) for i in (absent_indexes or [])),
    }

    stem = f"{_safe(name)}_{now.strftime('%Y%m%d-%H%M%S')}"
    path = paths["standard_dir"] / f"{stem}.json"
    k = 2
    while path.exists():                     # two saves within the same second
        path = paths["standard_dir"] / f"{stem}_{k}.json"
        k += 1
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, indent=2))
    tmp.replace(path)
    return {"record": record, "path": str(path), "file": path.name,
            "standard_dir": str(paths["standard_dir"]),
            "compound_dir": str(paths["compound_dir"]),
            "n_standards": len(list_standards(ladder_dir))}


def list_standards(ladder_dir):
    """Every standard saved in standard_ladder/, newest first.

    Each entry's `file` is its path inside the folder, which is what
    load_standard takes. The older standard.json and archive/ files are listed
    too; a standard found in both places is listed once.
    """
    if not ladder_dir:
        return []
    paths = folders(ladder_dir)
    root = paths["standard_dir"]
    if not root.is_dir():
        return []
    legacy = [paths["standard_file"]] + sorted(paths["archive_dir"].glob("*.json"))
    current = [f for f in sorted(root.glob("*.json")) if f != paths["standard_file"]]
    out, seen = [], set()
    for f in current + legacy:
        try:
            rec = json.loads(f.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict) or "peaks" not in rec:
            continue
        key = (rec.get("name"), rec.get("saved_at"))
        if f in legacy and key in seen:
            continue                 # the old layout kept a copy in two places
        seen.add(key)
        peaks = rec.get("peaks") or {}
        out.append({
            "file": f.relative_to(root).as_posix(),
            "name": rec.get("name"),
            "saved_at": rec.get("saved_at"),
            "n_peaks": len(peaks),
            "n_usable": len(rec.get("usable_indexes") or peaks),
            "note": rec.get("note"),
        })
    out.sort(key=lambda e: (str(e.get("saved_at") or ""), e["file"]), reverse=True)
    return out


def load_standard(ladder_dir, file=None):
    """A saved standard: the one in `file` (as list_standards gives it), or the
    newest when `file` is None. None when none has been saved yet."""
    if not ladder_dir:
        return None
    root = folders(ladder_dir)["standard_dir"]
    if file is None:
        listing = list_standards(ladder_dir)
        if not listing:
            return None
        file = listing[0]["file"]
    path = (root / str(file)).resolve()
    if path.suffix != ".json" or root.resolve() not in path.parents:
        raise StandardError_(f"'{file}' is not a standard in {root}.")
    if not path.is_file():
        raise StandardError_(f"The standard {file} is no longer in {root}.")
    try:
        record = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise StandardError_(f"{path} could not be read: {exc}") from exc
    record["peaks"] = {int(k): float(v) for k, v in record.get("peaks", {}).items()}
    record.setdefault("usable_indexes", sorted(record["peaks"]))
    record["path"] = str(path)
    record["file"] = path.relative_to(root.resolve()).as_posix()
    return record


def index_scale(standard):
    """The standard ladder as (retention times, indexes), in index order, from the
    indexes it was saved with as usable. None with fewer than two points."""
    if not standard:
        return None
    usable = {int(i) for i in (standard.get("usable_indexes") or standard["peaks"])}
    points = sorted((int(i), float(rt)) for i, rt in standard["peaks"].items()
                    if int(i) in usable)
    if len(points) < 2:
        return None
    return ([rt for _, rt in points], [float(i) for i, _ in points])


# --------------------------------------------------------------- the transform
class Transform:
    """Maps retention times in a local run onto the standard's time axis.

    Fitted on the ladder indexes the two runs share, then applied to the
    compound acquired alongside that local ladder. It is a relabelling of the
    time axis: no scan is moved, resampled or dropped.
    """

    def __init__(self, model, coefficients, indexes, points, metrics, standard_name,
                 valid_range, monotonic_range=None):
        self.model = model
        self.coefficients = list(coefficients)
        self.indexes = list(indexes)
        self.points = points
        self.metrics = metrics
        self.standard_name = standard_name
        self.valid_range = valid_range            # (min, max) local rt actually fitted
        self.monotonic_range = monotonic_range    # where the curve still increases

    def __call__(self, rt):
        return np.polyval(self.coefficients, np.asarray(rt, float))

    def apply(self, rt):
        return self(rt)

    def is_inside(self, rt):
        lo, hi = self.valid_range
        return bool(lo <= rt <= hi)

    def check_monotonic(self, lo, hi, samples=2000):
        """Is the mapping still one-to-one across [lo, hi]?

        Called with the span actually being mapped, which reaches beyond the
        ladder peaks. A curve that has turned over would reorder the
        chromatogram, so the caller needs to know before trusting it.
        """
        grid = np.linspace(float(lo), float(hi), samples)
        values = np.polyval(self.coefficients, grid)
        falling = np.diff(values) <= 0
        if not falling.any():
            return {"monotonic": True, "turns_at": None}
        first = int(np.argmax(falling))
        return {"monotonic": False, "turns_at": round(float(grid[first]), 4)}

    def to_dict(self):
        names = coefficient_names(len(self.coefficients) - 1)
        return {
            "model": self.model,
            "standard": self.standard_name,
            "coefficients": dict(zip(names, [float(c) for c in self.coefficients])),
            "coefficients_desc": [float(c) for c in self.coefficients],
            "indexes": self.indexes,
            "n_indexes": len(self.indexes),
            "fitted_rt_range": [round(v, 5) for v in self.valid_range],
            "monotonic_rt_range": ([round(v, 5) for v in self.monotonic_range]
                                   if self.monotonic_range else None),
            "metrics": self.metrics,
            "points": self.points,
        }


def _monotonic_span(coefficients, lo, hi, samples=800):
    """The largest stretch around the fitted range where the curve still rises.

    A cubic fitted over 10-50 min can turn over outside it. Mapping times through
    a curve that has turned would reorder the chromatogram, so the caller is told
    where the mapping is still one-to-one.
    """
    # probe well beyond the ladder peaks: a compound chromatogram runs from zero
    # to the retention-time limit, which is wider than the ladder's own span
    pad = max(hi - lo, 30.0)
    grid = np.linspace(min(lo - pad, 0.0), hi + pad, samples)
    values = np.polyval(coefficients, grid)
    rising = np.diff(values) > 0
    centre = int(np.searchsorted(grid, (lo + hi) / 2))
    centre = min(max(centre, 0), rising.size - 1)
    if not rising[centre]:
        return None
    start = centre
    while start > 0 and rising[start - 1]:
        start -= 1
    end = centre
    while end < rising.size - 1 and rising[end + 1]:
        end += 1
    return float(grid[start]), float(grid[end + 1])


def build_transform(local_peaks, standard, model="quadratic", indexes=None):
    """Fit `model` mapping local ladder retention times onto the standard's."""
    degrees = {key: degree for key, degree, _ in MODELS}
    if model not in degrees:
        raise StandardError_(f"Unknown model '{model}'. Choose one of {sorted(degrees)}.")
    degree = degrees[model]

    standard_peaks = {int(k): float(v) for k, v in standard["peaks"].items()}
    allowed = set(standard.get("usable_indexes") or standard_peaks)
    if indexes is not None:
        allowed &= {int(i) for i in indexes}
    local_peaks = {int(k): float(v) for k, v in local_peaks.items()}
    shared = sorted(set(local_peaks) & set(standard_peaks) & allowed)

    if len(shared) < degree + 1:
        raise StandardError_(
            f"The compound's ladder shares {len(shared)} usable index(es) with the "
            f"standard, but a {model} fit needs {degree + 1}."
        )

    x = np.array([local_peaks[i] for i in shared], float)
    y = np.array([standard_peaks[i] for i in shared], float)
    fit = fit_polynomial(x, y, degree)

    points = [
        {"index": i, "local_rt": round(float(xi), 5), "standard_rt": round(float(yi), 5),
         "fitted_rt": round(float(fi), 5), "residual": round(float(ri), 5)}
        for i, xi, yi, fi, ri in zip(shared, x, y, fit["fitted"], fit["residual"])
    ]
    raw_residual = y - x
    metrics = {
        "rmse": fit["rmse"],
        "std_error": fit["std_error"],
        "max_abs_residual": fit["max_abs_residual"],
        "r2": fit["r2"],
        "adjusted_r2": fit["adjusted_r2"],
        "exact": fit["exact"],
        "uncalibrated_rmse": float(np.sqrt((raw_residual ** 2).mean())),
    }
    lo, hi = float(x.min()), float(x.max())
    return Transform(
        model=model,
        coefficients=fit["coefficients"],
        indexes=shared,
        points=points,
        metrics=metrics,
        standard_name=standard.get("name", "standard"),
        valid_range=(lo, hi),
        monotonic_range=_monotonic_span(fit["coefficients"], lo, hi),
    )


def compound_output_dir(ladder_dir, compound_name, create=True):
    """Where one compound's normalized results are written."""
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(compound_name))
    path = folders(ladder_dir, create=create)["compound_dir"] / (safe or "compound")
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path
