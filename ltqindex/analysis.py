"""Chromatogram peak picking, ladder index calibration and spectrum averaging."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields as dataclass_fields, replace
from typing import List, Optional

import numpy as np
from scipy.signal import find_peaks, peak_widths

from .msdata import Run, channel_key, describe_chain, parse_filter

DEFAULT_LADDER_MASSES = [365, 527, 689, 851, 1013, 1175, 1337, 1499]


@dataclass
class Params:
    rt_max: float = 70.0            # ignore every scan after this retention time; 0 = no cut
    mz_tolerance: float = 0.5       # +/- Da window for a ladder extracted-ion trace
    smooth_window: int = 3          # moving-average width in scans (1 = off)
    min_rel_height: float = 0.05    # peak height, as a fraction of the trace maximum
    min_rel_prominence: float = 0.05
    min_separation: int = 3         # minimum scans between two peaks
    window_rel_height: float = 0.9  # ladder peak edges: 0.9 = almost the whole peak
    window_fwhm: float = 2.0        # compound spectrum window, in FWHMs centred on the top
    precursor_tolerance: float = 0.5  # MS2/MSn scans count for a compound when their
                                      # first precursor is this close to its monoisotopic mass
    spectrum_mz_tolerance: float = 0.3   # merge peaks this close when averaging scans
    spectrum_label_count: int = 12
    spectrum_label_min_rel: float = 0.02

    @classmethod
    def from_dict(cls, d):
        """Build settings from form or JSON values, keeping defaults for anything
        missing or unparseable. Types come from the defaults, not the annotations,
        which `from __future__ import annotations` turns into strings."""
        d = d or {}
        defaults = cls()
        kwargs = {}
        for field in dataclass_fields(cls):
            value = d.get(field.name)
            if value in (None, ""):
                continue
            caster = type(getattr(defaults, field.name))
            try:
                kwargs[field.name] = int(float(value)) if caster is int else caster(value)
            except (TypeError, ValueError):
                continue
        p = cls(**kwargs)
        p.smooth_window = max(1, p.smooth_window)
        p.min_separation = max(1, p.min_separation)
        p.window_rel_height = min(0.95, max(0.05, p.window_rel_height))
        p.window_fwhm = min(10.0, max(0.1, p.window_fwhm))
        p.precursor_tolerance = min(5.0, max(0.05, p.precursor_tolerance))
        return p

    to_dict = asdict


@dataclass
class Peak:
    rt: float
    height: float
    area: float
    rt_start: float
    rt_end: float
    scan_index: int
    index: Optional[float] = None
    index_extrapolated: bool = False
    rt_standard: Optional[float] = None
    rt_standard_start: Optional[float] = None
    rt_standard_end: Optional[float] = None
    rt_extrapolated: bool = False
    slot: Optional[int] = None      # 0 or 1: first or second peak of its ladder mass
    manual: bool = False            # placed by hand rather than by peak picking
    exact: bool = False             # placed on the clicked scan, without snapping
    fwhm: Optional[float] = None    # compound peaks: full width at half maximum, min
    auto_window: Optional[tuple] = None  # compound peaks: the N x FWHM window
    window_manual: bool = False     # compound peaks: window edges set by hand

    to_dict = asdict


def smooth(y, window):
    if window <= 1 or y.size < window:
        return y.astype(float)
    kernel = np.ones(window) / window
    return np.convolve(y.astype(float), kernel, mode="same")


def pick_peaks(rt, y, params: Params, n_peaks=2) -> List[Peak]:
    """Return the n tallest peaks of a trace, ordered by retention time."""
    y = np.asarray(y, float)
    if y.size == 0 or y.max() <= 0:
        return []
    ys = smooth(y, params.smooth_window)
    ceiling = ys.max()
    idx, props = find_peaks(
        ys,
        height=params.min_rel_height * ceiling,
        prominence=params.min_rel_prominence * ceiling,
        distance=params.min_separation,
    )
    if idx.size == 0:
        idx = np.array([int(np.argmax(ys))])
        props = {"prominences": np.array([ceiling])}

    order = np.argsort(props["peak_heights"] if "peak_heights" in props else ys[idx])[::-1]
    chosen = np.sort(idx[order[:n_peaks]])
    if chosen.size == 0:
        return []

    return [_measure_peak(rt, y, ys, int(apex), params) for apex in chosen]


def _measure_peak(rt, y, ys, apex, params: Params, raw_apex=None) -> Peak:
    """Edges, apex and area of the peak whose smoothed top is at scan `apex`.

    The reported time and height come from the raw trace. Smoothing can move a
    narrow peak's top by a scan or two, so unless `raw_apex` fixes the scan, the
    raw top is found by walking uphill on the raw trace from the smoothed top.
    The walk cannot cross a dip, so on sparse data it never lands on the shoulder
    of a neighbouring peak, as a "tallest point within a few scans" rule could.
    """
    widths = peak_widths(ys, [apex], rel_height=params.window_rel_height)
    left = float(np.interp(widths[2][0], np.arange(rt.size), rt))
    right = float(np.interp(widths[3][0], np.arange(rt.size), rt))
    if right <= left:
        span = float(np.median(np.diff(rt))) if rt.size > 1 else 0.01
        left, right = rt[apex] - span, rt[apex] + span

    i = int(raw_apex) if raw_apex is not None else climb(y, apex)
    left = min(left, float(rt[i]))
    right = max(right, float(rt[i]))
    mask = (rt >= left) & (rt <= right)
    area = float(np.trapezoid(y[mask], rt[mask])) if mask.sum() > 1 else 0.0
    return Peak(rt=float(rt[i]), height=float(y[i]), area=area,
                rt_start=left, rt_end=right, scan_index=int(i))


def climb(ys, start):
    """Walk uphill on a trace from scan `start` to the top of the peak it is on.

    The browser editor runs the same walk, so where a click lands on screen is
    where the server puts the peak.
    """
    i = int(min(max(start, 0), ys.size - 1))
    while True:
        left = ys[i - 1] if i > 0 else -np.inf
        right = ys[i + 1] if i + 1 < ys.size else -np.inf
        if right > ys[i] and right >= left:
            i += 1
        elif left > ys[i]:
            i -= 1
        else:
            return i


def fwhm_at(rt, ys, apex):
    """Full width at half maximum of the smoothed peak whose top is scan `apex`.

    Each side is walked down until the trace drops to half the top, and the
    crossing is interpolated between scans. A side that reaches a valley first,
    where the trace starts to rise again, stops at the valley, so the width never
    runs into a neighbouring peak. The browser editor runs the same walk.
    """
    half = ys[apex] / 2.0

    def edge(step):
        i = apex
        while 0 <= i + step < ys.size:
            j = i + step
            if ys[j] <= half:
                drop = ys[i] - ys[j]
                f = (ys[i] - half) / drop if drop > 0 else 0.0
                return rt[i] + f * (rt[j] - rt[i])
            if ys[j] > ys[i]:
                return rt[i]
            i = j
        return rt[i]

    return float(edge(1) - edge(-1))


def fwhm_window(rt, ys, top, n_fwhm):
    """(start, end, fwhm): a window n_fwhm x FWHM wide, centred on scan `top`.

    The width is measured on the smoothed peak under `top`; the centre is the
    reported (raw) top itself. Clipped to the trace.
    """
    width = fwhm_at(rt, ys, climb(ys, top))
    if width <= 0:
        width = 2 * (float(np.median(np.diff(rt))) if rt.size > 1 else 0.01)
    half = n_fwhm * width / 2.0
    centre = float(rt[top])
    return max(float(rt[0]), centre - half), min(float(rt[-1]), centre + half), width


def interp_index(rts, idx, rt):
    """(index, extrapolated) for a retention time, by linear interpolation
    between the bracketing ladder points: halfway between index 9 and 10 is 9.5.
    Outside the points the two nearest are extrapolated and the result flagged."""
    rts, idx = np.asarray(rts, float), np.asarray(idx, float)
    if rts.size < 2 or rt is None:
        return None, False
    if rts[0] <= rt <= rts[-1]:
        return float(np.interp(rt, rts, idx)), False
    if rt < rts[0]:
        slope = (idx[1] - idx[0]) / (rts[1] - rts[0])
        return float(idx[0] + slope * (rt - rts[0])), True
    slope = (idx[-1] - idx[-2]) / (rts[-1] - rts[-2])
    return float(idx[-1] + slope * (rt - rts[-1])), True


def snap_peak(rt, y, params: Params, target_rt, exact=False) -> Optional[Peak]:
    """A hand-placed peak at `target_rt`.

    The walk uphill is on the raw trace, the one the editor draws, so a click
    lands on the top of the peak it was made on. With `exact` the peak is put on
    the scan nearest `target_rt` with no walk at all. None when the time lies
    outside the trace, for instance past rt_max.
    """
    y = np.asarray(y, float)
    if y.size < 3 or target_rt is None:
        return None
    step = float(np.median(np.diff(rt))) if rt.size > 1 else 0.0
    if target_rt < rt[0] - step or target_rt > rt[-1] + step:
        return None
    ys = smooth(y, params.smooth_window)
    start = int(np.argmin(np.abs(rt - float(target_rt))))
    top = start if exact else climb(y, start)
    # edges and area come from the smoothed peak this scan sits on
    peak = _measure_peak(rt, y, ys, climb(ys, top), params, raw_apex=top)
    peak.manual = True
    peak.exact = bool(exact)
    return peak


def candidate_peaks(rt, y, params: Params, n=6):
    """The n tallest peaks of a trace as (rt, height), for the editor to offer."""
    y = np.asarray(y, float)
    if y.size < 3 or y.max() <= 0:
        return []
    ys = smooth(y, params.smooth_window)
    ceiling = ys.max()
    idx, props = find_peaks(ys, height=0.02 * ceiling, prominence=0.02 * ceiling,
                            distance=params.min_separation)
    order = np.argsort(props["peak_heights"])[::-1][:n]
    out = []
    for k in np.sort(idx[order]):
        top = _measure_peak(rt, y, ys, int(k), params)
        out.append((round(top.rt, 4), float(top.height)))
    return out


def ms2_precursors(level):
    """The first precursor m/z of every scan of an MSn level, NaN where the
    filter string names none."""
    out = np.full(len(level), np.nan)
    for i, f in enumerate(level.filters):
        chain = parse_filter(f)
        if chain:
            out[i] = chain[0][0]
    return out


# ------------------------------------------------------------------- ladder
class Ladder:
    """The retention-time to index calibration built from the ladder run.

    `limit` caps how far up the ladder the calibration reaches. Peaks above it are
    still found and drawn, they just take no part in interpolating compound
    indices, which matters when the top of the ladder is weak or poorly resolved.
    """

    def __init__(self, traces, params: Params, limit=None, fixed_slots=False):
        """`fixed_slots` numbers every peak by its place in the full ladder,
        index = 2 x (mass position) + slot + 1, so a missing peak leaves a gap
        instead of pulling every later index down by one. Without it the peaks
        found are simply counted 1, 2, 3..."""
        self.traces = traces          # [{mass, rt, intensity, peaks:[Peak, Peak]}]
        self.params = params
        self.fixed_slots = fixed_slots
        rts, indices = [], []
        n = 1
        for m, tr in enumerate(traces):
            for k, pk in enumerate(tr["peaks"]):
                if fixed_slots:
                    if pk.slot is None:
                        pk.slot = k
                    pk.index = float(2 * m + pk.slot + 1)
                else:
                    pk.index = float(n)
                    n += 1
                rts.append(pk.rt)
                indices.append(pk.index)
        order = np.argsort(indices, kind="stable")
        self.rt_points = np.asarray(rts, float)[order]
        self.index_points = np.asarray(indices, float)[order]
        self.limit = self.set_limit(limit)
        # indexes the operator unticked: drawn, but kept out of the calibration
        self.excluded = set()

    def uses(self, index):
        """Does this index take part in the calibration?"""
        return int(index) <= self.limit and int(index) not in self.excluded

    @property
    def max_index(self):
        return int(self.index_points.max()) if self.index_points.size else 0

    @property
    def missing_indexes(self):
        """Ladder positions with no peak; only meaningful with fixed slots."""
        if not self.fixed_slots:
            return []
        present = {int(i) for i in self.index_points}
        return [i for i in range(1, 2 * len(self.traces) + 1) if i not in present]

    def set_limit(self, limit):
        if limit in (None, "", "all"):
            self.limit = self.max_index
        else:
            self.limit = max(2, min(int(limit), self.max_index))
        return self.limit

    @property
    def calibration(self):
        """The (retention times, indices) actually used for interpolation."""
        keep = (self.index_points <= self.limit) & ~np.isin(
            self.index_points, sorted(self.excluded))
        return self.rt_points[keep], self.index_points[keep]

    @property
    def n_points(self):
        return self.rt_points.size

    @property
    def is_monotonic(self):
        rts = self.calibration[0]
        return bool(rts.size > 1 and np.all(np.diff(rts) > 0))

    def warnings(self):
        out = []
        expected = 2 * len(self.traces)
        if self.n_points < expected and self.fixed_slots:
            out.append(
                f"{self.n_points} of {expected} ladder peaks in use; no peak for index "
                + ", ".join(str(i) for i in self.missing_indexes) + "."
            )
        elif self.n_points < expected:
            out.append(
                f"Only {self.n_points} of {expected} ladder peaks were found. "
                "Lower the minimum peak height, or check the ladder file."
            )
        # indexes are numbered in order across the peaks found, so a mass short of
        # a peak pushes every later index down by one
        counts = [len(tr["peaks"]) for tr in self.traces]
        for k, tr in enumerate(self.traces):
            if self.fixed_slots:
                break
            if counts[k] < 2 and any(c > 0 for c in counts[k + 1:]):
                out.append(
                    f"m/z {tr['mass']:g} has {counts[k]} peak(s) instead of 2, so every "
                    "index after it is numbered lower than in a complete ladder."
                )
                break
        if not self.is_monotonic:
            rts, idx = self.calibration
            bad = [
                f"index {int(idx[i])} at {rts[i]:.2f} min"
                for i in range(1, rts.size)
                if rts[i] <= rts[i - 1]
            ]
            out.append(
                "Ladder retention times do not increase with index: "
                + ", ".join(bad)
                + ". Indices assigned from this ladder will be unreliable."
            )
        return out

    def to_index(self, rt):
        """Linear interpolation between bracketing ladder peaks.

        Outside the calibrated range the two nearest points are extrapolated, and
        the result is flagged so the figures can mark it.
        """
        return interp_index(*self.calibration, rt)

    def table(self):
        rows = []
        for tr in self.traces:
            for pk in tr["peaks"]:
                rows.append(
                    {
                        "mass": tr["mass"],
                        "index": int(pk.index),
                        "rt": round(pk.rt, 4),
                        "height": pk.height,
                        "area": pk.area,
                        "rt_start": round(pk.rt_start, 4),
                        "rt_end": round(pk.rt_end, 4),
                        "calibrating": self.uses(pk.index),
                        "manual": pk.manual,
                    }
                )
        return sorted(rows, key=lambda r: r["index"])


def analyse_ladder(run: Run, masses, params: Params, limit=None, manual=None,
                   fixed_slots=False) -> Ladder:
    """Extract and peak-pick every ladder mass.

    `manual` maps ladder index -> retention time to place that peak by hand
    (snapped to the top of the peak it lies on), {"rt": t, "exact": True} to put
    it on that scan as is, or
    None to say the index has no peak. It implies fixed slots. Picks that land
    outside the trace (past rt_max) are ignored and listed in `ladder.dropped`.
    """
    ms1 = run.level(1)
    if not len(ms1):
        raise ValueError(
            f"{run.source_name} contains no MS1 scans, so ladder traces cannot be extracted."
        )
    n = ms1.scans_until(params.rt_max)
    if n < 3:
        raise ValueError(
            f"{run.source_name} has {n} MS1 scan(s) at or before "
            f"{params.rt_max:g} min. Raise the retention-time limit."
        )
    manual = {int(k): v for k, v in (manual or {}).items()}
    fixed_slots = fixed_slots or bool(manual)
    rt = ms1.rt[:n]
    traces, auto_rt, absent, dropped = [], {}, [], []
    for m, mass in enumerate(masses):
        y = ms1.xic(float(mass), params.mz_tolerance)[:n]
        found = pick_peaks(rt, y, params, n_peaks=2)
        slots = {}
        for k, pk in enumerate(found):
            pk.slot = k
            slots[k] = pk
            auto_rt[2 * m + k + 1] = pk.rt
        for k in (0, 1):
            index = 2 * m + k + 1
            if index not in manual:
                continue
            if manual[index] is None:
                slots.pop(k, None)
                absent.append(index)
                continue
            pick = manual[index]
            if isinstance(pick, dict):        # {"rt": minutes, "exact": true}
                picked = snap_peak(rt, y, params, pick.get("rt"),
                                   exact=bool(pick.get("exact")))
            else:
                picked = snap_peak(rt, y, params, pick)
            if picked is None:
                dropped.append(index)
                continue
            picked.slot = k
            slots[k] = picked
        traces.append(
            {
                "mass": float(mass),
                "rt": rt,
                "intensity": y,
                "smoothed": smooth(y, params.smooth_window),
                "peaks": [slots[k] for k in sorted(slots)],
            }
        )
    ladder = Ladder(traces, params, limit=limit, fixed_slots=fixed_slots)
    ladder.auto_rt = auto_rt
    ladder.absent = sorted(absent)
    ladder.dropped = sorted(dropped)
    return ladder


# ----------------------------------------------------------------- compound
class Compound:
    """One compound run: its MS2 chromatogram, its two peaks and their windows.

    The two peaks are numbered 1 and 2 by the tallest-peak pick, in retention
    time order. Either can be placed by hand or marked as absent, and each one's
    spectrum window is `window_fwhm` x FWHM centred on its top unless its edges
    were set by hand. Times are kept on the instrument's own axis throughout;
    the standard axis is only a relabelling for display and indexing.
    """

    def __init__(self, run: Run, name, nominal_mass, params: Params, ladder: Ladder,
                 manual=None, windows=None, monoisotopic_mass=None):
        self.run = run
        self.name = name
        # the monoisotopic mass selects the scans; the nominal mass only names
        # the saved files. Without a monoisotopic mass the nominal one is used.
        self.nominal_mass = nominal_mass
        self.monoisotopic_mass = (monoisotopic_mass if monoisotopic_mass is not None
                                  else nominal_mass)
        self.params = params
        target = self.monoisotopic_mass

        ms2 = run.level(2)
        if not len(ms2):
            raise ValueError(
                f"{run.source_name} contains no MS2 scans, so no MS2 chromatogram can be built."
            )
        if target is None:
            raise ValueError(f"Enter the monoisotopic mass for {name}.")
        # A run interleaves MS2 scans of several precursors. Only those of this
        # compound's monoisotopic mass make its chromatogram; summing every MS2
        # scan would add the other precursors' ion current to it.
        precursors = ms2_precursors(ms2)
        match = np.abs(precursors - float(target)) <= params.precursor_tolerance
        others = sorted({round(float(p), 1) for p in precursors[~match]
                         if np.isfinite(p)})
        if not match.any():
            raise ValueError(
                f"{run.source_name} has no MS2 scans of precursor m/z {target:g} "
                f"(within \u00b1{params.precursor_tolerance:g}). Its MS2 precursors are "
                + (", ".join(f"{p:g}" for p in others) or "not recorded")
                + f". Check the monoisotopic mass of {name}.")
        n = ms2.scans_until(params.rt_max)
        scans = np.flatnonzero(match[:n])
        if scans.size < 3:
            raise ValueError(
                f"{run.source_name} has {scans.size} MS2 scan(s) of m/z {target:g} at "
                f"or before {params.rt_max:g} min. Raise the retention-time limit."
            )
        self.ms2_scans = scans            # which MS2 scans of the run are this compound's
        self.other_precursors = others    # MS2 precursors in the file that were left out
        self.rt = ms2.rt[scans]
        self.tic = ms2.tic[scans]
        self.smoothed = smooth(self.tic, params.smooth_window)
        self.ladder = ladder
        self.auto_peaks = pick_peaks(self.rt, self.tic, params, n_peaks=2)
        for slot, pk in enumerate(self.auto_peaks, start=1):
            pk.slot = slot

        self.ms2_filter = ms2.filters[scans[0]] if ms2.filters else ""
        chain = parse_filter(self.ms2_filter)
        self.precursor_mz = chain[0][0] if chain else None
        self.activation = f"{chain[0][1].upper()} {chain[0][2]:g}" if chain else ""

        # set by set_transform when a standard ladder is available
        self.transform = None
        self.index_scale = None       # the standard ladder's (rts, indexes)
        self.rt_standard = None
        self.transform_warning = None

        self.manual = {}              # slot -> hand pick, or None for "no peak"
        self.windows = {}             # slot -> (start, end) set by hand, own times
        self.dropped = []
        self.peaks = []
        self.set_edits(manual, windows)

    # ---------------------------------------------------------- hand edits
    def set_edits(self, manual=None, windows=None):
        """Rebuild both peaks from the automatic pick plus any hand edits.

        `manual` maps a slot (1 or 2) to a pick as the ladder editor makes them:
        a time to snap to, {"rt": t, "exact": True}, or None for no peak.
        `windows` maps a slot to (start, end) in this run's own minutes. A window
        set by hand decides its peak: the peak is the tallest raw scan inside it,
        so sliding the window along the chromatogram carries the peak with it,
        and any pick for that slot is set aside. Raises ValueError, leaving the
        peaks as they were, when a window holds no scans.
        """
        manual = {int(k): v for k, v in (manual or {}).items()}
        windows = {int(k): (float(v[0]), float(v[1])) for k, v in (windows or {}).items()
                   if v is not None}
        peaks, dropped = [], []
        for slot in (1, 2):
            auto = next((a for a in self.auto_peaks if a.slot == slot), None)
            if slot in manual and manual[slot] is None:
                continue                               # marked as no peak
            if slot in windows:
                start, end = windows[slot]
                inside = np.flatnonzero((self.rt >= start) & (self.rt <= end))
                if inside.size == 0:
                    raise ValueError(
                        f"The window for peak {slot} ({start:.2f}-{end:.2f} min) holds "
                        "no scans. Move it onto the chromatogram.")
                top = int(inside[np.argmax(self.tic[inside])])
                pk = _measure_peak(self.rt, self.tic, self.smoothed,
                                   climb(self.smoothed, top), self.params, raw_apex=top)
                # still "automatic" if it is the automatic peak's own top
                pk.manual = auto is None or auto.scan_index != top
                pk.exact = False
            elif slot in manual:
                pick = manual[slot]
                exact = isinstance(pick, dict)
                pk = snap_peak(self.rt, self.tic, self.params,
                               pick["rt"] if exact else pick, exact=exact)
                if pk is None:
                    dropped.append(slot)
                    continue
            else:
                if auto is None:
                    continue
                pk = replace(auto)
            pk.slot = slot
            start, end, pk.fwhm = fwhm_window(self.rt, self.smoothed, pk.scan_index,
                                              self.params.window_fwhm)
            pk.auto_window = (start, end)
            if slot in windows:
                start, end = windows[slot]
                pk.window_manual = True
            pk.rt_start, pk.rt_end = float(start), float(end)
            inside = (self.rt >= pk.rt_start) & (self.rt <= pk.rt_end)
            pk.area = (float(np.trapezoid(self.tic[inside], self.rt[inside]))
                       if inside.sum() > 1 else 0.0)
            peaks.append(pk)

        kept = {pk.slot for pk in peaks}
        # a window set by hand carries its peak, so a pick under it is dropped
        self.manual = {k: v for k, v in manual.items()
                       if k not in dropped and (v is None or k not in windows)}
        self.windows = {k: v for k, v in windows.items() if k in kept}
        self.dropped = dropped
        self.peaks = peaks
        self._place()

    @property
    def absent(self):
        """Slots the operator marked as having no peak."""
        return [k for k, v in self.manual.items() if v is None]

    def _place(self):
        """Standard-axis times and ladder index for every peak.

        With a standard, a peak's time is put on the standard's axis and its
        index is read off the standard ladder there; without one, the index comes
        from this run's own ladder.
        """
        t = self.transform
        for pk in self.peaks:
            if t is None:
                pk.rt_standard = pk.rt_standard_start = pk.rt_standard_end = None
                pk.rt_extrapolated = False
            else:
                pk.rt_standard = float(t(pk.rt))
                pk.rt_standard_start = float(t(pk.rt_start))
                pk.rt_standard_end = float(t(pk.rt_end))
                pk.rt_extrapolated = not t.is_inside(pk.rt)
            if t is not None and self.index_scale is not None:
                pk.index, pk.index_extrapolated = interp_index(*self.index_scale,
                                                               pk.rt_standard)
            else:
                pk.index, pk.index_extrapolated = self.ladder.to_index(pk.rt)

    # ----------------------------------------------------- standard time axis
    def set_transform(self, transform, index_scale=None):
        """Put this compound on the standard ladder's time axis.

        Only the reported times move. Scan selection for the mass spectra still
        uses the instrument's own retention times, so which scans go into a
        spectrum is unchanged. `index_scale` is the standard ladder's
        (retention times, indexes), from which each peak's index is read.
        """
        self.transform = transform
        self.index_scale = index_scale
        self.transform_warning = None
        if transform is None:
            self.rt_standard = None
            self._place()
            return

        check = transform.check_monotonic(float(self.rt[0]), float(self.rt[-1]))
        if not check["monotonic"]:
            self.transform_warning = (
                f"{self.name}: the {transform.model} transform stops increasing at "
                f"{check['turns_at']:g} min, inside this run's retention-time range. "
                "Times past that point would be out of order. Use a lower-degree model."
            )
        self.rt_standard = transform(self.rt)
        self._place()

    @property
    def on_standard_axis(self):
        return self.transform is not None

    @property
    def axis_rt(self):
        """Retention times to plot against: standard axis when one is available."""
        return self.rt_on(own=False)

    def axis_peak(self, pk):
        """(apex, window start, window end) on whichever axis is in use."""
        return self.peak_on(pk, own=False)

    # `own` draws the run on its own time axis with its own ladder's indexes,
    # not normalized to the standard, which is what the debugging figure shows
    def rt_on(self, own):
        return self.rt if own or not self.on_standard_axis else self.rt_standard

    def peak_on(self, pk, own):
        if self.on_standard_axis and not own:
            return pk.rt_standard, pk.rt_standard_start, pk.rt_standard_end
        return pk.rt, pk.rt_start, pk.rt_end

    def own_index(self, pk):
        """(index, extrapolated) of a peak on this run's own ladder."""
        return self.ladder.to_index(pk.rt)

    def warnings(self):
        out = []
        if self.transform_warning:
            out.append(self.transform_warning)
        for pk in self.peaks:
            if self.on_standard_axis and getattr(pk, "rt_extrapolated", False):
                out.append(
                    f"{self.name}: the peak at {pk.rt:.2f} min sits outside the "
                    f"{self.transform.valid_range[0]:.2f}-{self.transform.valid_range[1]:.2f} min "
                    "range the transform was fitted over, so its standard-axis time is "
                    "extrapolated."
                )
        for slot in self.dropped:
            out.append(f"{self.name}: the hand-placed peak {slot} lies past the "
                       "retention-time limit, so its automatic peak is used.")
        if len(self.peaks) == 2 and self.peaks[0].rt >= self.peaks[1].rt:
            out.append(f"{self.name}: peak 1 is not earlier than peak 2.")
        if len(self.peaks) + len(self.absent) < 2:
            out.append(
                f"{self.name}: only {len(self.peaks)} peak(s) found in the MS2 chromatogram. "
                "Lower the minimum peak height or check the file."
            )
        for pk in self.peaks:
            if pk.index_extrapolated and self.on_standard_axis and self.index_scale:
                out.append(
                    f"{self.name}: peak {pk.slot} lies outside the standard ladder's "
                    "indexes, so its index is extrapolated."
                )
            elif pk.index_extrapolated and not self.on_standard_axis:
                out.append(
                    f"{self.name}: the peak at {pk.rt:.2f} min falls outside the ladder "
                    "retention-time range, so its index is extrapolated."
                )
        return out

    def peak_label(self, pk: Peak, own=False):
        """What goes above a peak: standard-axis time, or the ladder index when
        no standard has been saved yet. With `own`, this run's own time and its
        own ladder's index."""
        if own:
            idx, extra = self.own_index(pk)
            return (f"{pk.rt:.2f} min\nindex "
                    + ("n/a" if idx is None else f"{idx:.2f}" + ("*" if extra else "")))
        if self.on_standard_axis:
            flag = "*" if getattr(pk, "rt_extrapolated", False) else ""
            label = f"{pk.rt_standard:.2f} min{flag}"
            if pk.index is not None:
                label += f"\nindex {pk.index:.2f}" + ("*" if pk.index_extrapolated else "")
            return label
        if pk.index is None:
            return "index n/a"
        return f"index {pk.index:.2f}" + ("*" if pk.index_extrapolated else "")

    def ms1_xic(self):
        """MS1 trace at the monoisotopic mass, so the precursor can be checked later."""
        ms1 = self.run.level(1)
        if not len(ms1) or not self.monoisotopic_mass:
            return None
        n = ms1.scans_until(self.params.rt_max)
        return ms1.rt[:n], ms1.xic(float(self.monoisotopic_mass), self.params.mz_tolerance)[:n]

    def window_of(self, rt):
        """Which chromatogram peak window a retention time falls in, 0 if none."""
        for pk in self.peaks:
            if pk.rt_start <= rt <= pk.rt_end:
                return pk.slot
        return 0

    def _channels(self):
        """Every MS1 channel, and the MSn channels that start from this
        compound's precursor; MSn of the other precursors in the run is left out."""
        tol = self.params.precursor_tolerance
        for level in self.run.available_levels:
            lv = self.run.level(level)
            for key, scan_idx in lv.channels().items():
                if level > 1:
                    chain = parse_filter(key)
                    if not chain or abs(chain[0][0] - float(self.monoisotopic_mass)) > tol:
                        continue
                yield level, lv, key, scan_idx

    def _spectrum(self, level, lv, key, scan_idx, windows, indices, scope):
        rt = lv.rt[scan_idx]
        inside = np.zeros(rt.size, bool)
        for start, end in windows:
            inside |= (rt >= start) & (rt <= end)
        if self.params.rt_max and self.params.rt_max > 0:
            inside &= rt <= self.params.rt_max
        sel = scan_idx[inside]
        if sel.size == 0:
            return None
        mz, inten = sum_scans(lv, sel, self.params.spectrum_mz_tolerance)
        if mz.size == 0:
            return None
        return {
            "compound": self.name,
            "level": level,
            "filter": key,
            "chain": describe_chain(key),
            "chain_mz": [c[0] for c in parse_filter(key)],
            "n_scans": int(sel.size),
            "windows": windows,
            "indices": indices,
            "scope": scope,
            "mz": mz,
            "intensity": inten,
        }

    def spectra(self):
        """One spectrum per MSn channel, summed over both chromatogram peaks.

        Both peaks are the same compound eluting as two anomers, so their scans are
        pooled rather than plotted separately: every scan falling inside either peak
        window contributes, and the intensities are summed.
        """
        if not self.peaks:
            return []
        windows = [(pk.rt_start, pk.rt_end) for pk in self.peaks]
        indices = [pk.index for pk in self.peaks]
        out = []
        for level, lv, key, scan_idx in self._channels():
            spec = self._spectrum(level, lv, key, scan_idx, windows, indices, "both")
            if spec:
                out.append(spec)
        return out

    def peak_spectra(self):
        """The same channels, but one spectrum per chromatogram peak.

        These are not plotted; they exist so the two anomers can be compared
        against each other, and against the same compound in another run.
        """
        out = []
        for pk in self.peaks:
            n = pk.slot
            for level, lv, key, scan_idx in self._channels():
                spec = self._spectrum(
                    level, lv, key, scan_idx,
                    [(pk.rt_start, pk.rt_end)], [pk.index], f"peak{n}",
                )
                if spec:
                    spec["peak_no"] = n
                    out.append(spec)
        return out

    def peak_ratios(self):
        """Relative size of the two chromatogram peaks, for run-to-run matching."""
        if len(self.peaks) != 2:
            return None
        first, second = self.peaks
        total_area = first.area + second.area
        total_height = first.height + second.height
        return {
            "peak1_rt": round(first.rt, 4),
            "peak2_rt": round(second.rt, 4),
            "delta_rt": round(second.rt - first.rt, 4),
            "peak1_index": round(first.index, 4) if first.index is not None else None,
            "peak2_index": round(second.index, 4) if second.index is not None else None,
            "delta_index": (
                round(second.index - first.index, 4)
                if None not in (first.index, second.index) else None
            ),
            "peak1_height": first.height,
            "peak2_height": second.height,
            "peak1_area": first.area,
            "peak2_area": second.area,
            "height_ratio_1_over_2": (first.height / second.height) if second.height else None,
            "area_ratio_1_over_2": (first.area / second.area) if second.area else None,
            "peak1_area_fraction": (first.area / total_area) if total_area else None,
            "peak2_area_fraction": (second.area / total_area) if total_area else None,
            "peak1_height_fraction": (first.height / total_height) if total_height else None,
            "peak2_height_fraction": (second.height / total_height) if total_height else None,
        }


def sum_scans(level, scan_indices, tolerance):
    """Pool centroid peaks from several scans into one summed spectrum.

    Peaks within `tolerance` of each other collapse to their intensity-weighted
    centre, and their intensities add up.
    """
    mzs, ints = [], []
    for i in scan_indices:
        mz, inten = level.peaks(int(i))
        if mz.size:
            mzs.append(mz.astype(np.float64))
            ints.append(inten.astype(np.float64))
    if not mzs:
        return np.zeros(0), np.zeros(0)

    mz = np.concatenate(mzs)
    inten = np.concatenate(ints)
    order = np.argsort(mz)
    mz, inten = mz[order], inten[order]

    # start a new cluster on a large gap, or once a cluster gets too wide
    starts = np.zeros(mz.size, bool)
    starts[0] = True
    anchor = mz[0]
    for i in range(1, mz.size):
        if mz[i] - mz[i - 1] > tolerance or mz[i] - anchor > 2 * tolerance:
            starts[i] = True
            anchor = mz[i]
    groups = np.cumsum(starts) - 1
    n_groups = groups[-1] + 1

    weight = np.bincount(groups, weights=inten, minlength=n_groups)
    centre = np.bincount(groups, weights=inten * mz, minlength=n_groups)
    out_mz = centre / np.where(weight > 0, weight, 1.0)
    empty = weight <= 0
    if empty.any():  # all-zero-intensity clusters keep their plain mean
        counts = np.maximum(np.bincount(groups, minlength=n_groups)[empty], 1)
        out_mz[empty] = np.bincount(groups, weights=mz, minlength=n_groups)[empty] / counts
    return out_mz, weight


def label_spectrum_peaks(mz, intensity, params: Params, min_gap=None):
    """Choose which spectrum peaks get an m/z label.

    The minimum gap defaults to a fraction of the plotted mass range rather than a
    fixed number of daltons, because an MS1 survey scan spans 250-2000 and would
    otherwise stack isotope labels on top of each other.
    """
    if mz.size == 0 or intensity.max() <= 0:
        return []
    if min_gap is None:
        span = float(mz.max() - mz.min()) or 1.0
        min_gap = max(1.0, 0.006 * span)
    threshold = params.spectrum_label_min_rel * intensity.max()
    order = np.argsort(intensity)[::-1]
    picked = []
    for i in order:
        if intensity[i] < threshold or len(picked) >= params.spectrum_label_count:
            break
        if all(abs(mz[i] - mz[j]) >= min_gap for j in picked):
            picked.append(i)
    return sorted(picked, key=lambda i: mz[i])
