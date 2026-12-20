"""Paired incremental detection on a single, explicitly eligible population."""


def compare(rows, methods, unit="unit"):
    """Rows are independent defects; True detected, False missed, None unavailable."""
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("duplicate evaluation identity")
    valid = [r for r in rows if all(type(r.get(m)) is bool for m in methods)]
    ids = {r["id"] for r in valid}
    n = len(ids)
    detections = {m: {r["id"] for r in valid if r[m]} for m in methods}
    result = dict(
        comparable=sorted(ids),
        excluded=sorted({r["id"] for r in rows} - ids),
        detected={m: sorted(d) for m, d in detections.items()},
        rates={m: len(d) / n if n else None for m, d in detections.items()},
    )
    if unit in detections:
        u = detections[unit]
        result["vs_unit"] = {
            m: dict(
                additional=sorted(d - u),
                unit_only=sorted(u - d),
                missed=sorted(ids - u - d),
                shared=sorted(d & u),
                combined=len(u | d) / n if n else None,
                gain_points=100 * len(d - u) / n if n else None,
                recovered=len(d - u) / len(ids - u) if ids - u else None,
            )
            for m, d in detections.items()
            if m != unit
        }
    return result
