"""Pure-Python UIA + OCR Fusion, Numbered Element ID, and Diff Engine.

Merges structured interactive controls from Windows UI Automation (icons,
buttons, inputs, links, tabs, menus, list items) with text lines from local
Windows OCR into one compact, deterministic, 1-indexed element list in
screenshot-pixel coordinates. Tracks state diffs across versions so AI agents
only read what changed between actions.
"""

from __future__ import annotations

import math
from typing import Any, Sequence

INTERACTIVE_ROLES = frozenset({
    "icon",
    "button",
    "input",
    "password",
    "link",
    "menu",
    "tab",
    "toggle",
    "item",
    "slider",
    "control",
})


def normalize_uia_role(
    role_raw: str,
    *,
    is_password: bool = False,
    w: int = 0,
    h: int = 0,
    label: str = "",
) -> str:
    """Map a UIA ControlType.ProgrammaticName to a concise semantic role."""
    if is_password:
        return "password"
    low = (role_raw or "").lower()
    if any(k in low for k in ("edit", "document", "combobox")):
        return "input"
    if "splitbutton" in low or "button" in low:
        if (0 < w <= 56 and 0 < h <= 56) or not (label or "").strip():
            return "icon"
        return "button"
    if "hyperlink" in low:
        return "link"
    if "menuitem" in low:
        return "menu"
    if "tabitem" in low:
        return "tab"
    if "checkbox" in low or "radiobutton" in low:
        return "toggle"
    if any(k in low for k in ("listitem", "treeitem", "dataitem")):
        return "item"
    if "slider" in low:
        return "slider"
    return "control"


def scale_uia_elements(
    raw_elements: Sequence[dict[str, Any]],
    *,
    mon_left: int,
    mon_top: int,
    orig_w: int,
    orig_h: int,
    dst_w: int,
    dst_h: int,
    sensitive_rects: Sequence[tuple[int, int, int, int]] = (),
) -> list[dict[str, Any]]:
    """Convert raw physical-pixel UIA rects to screenshot-pixel coordinates.

    Filters out elements outside the target monitor or whose center falls
    inside any sensitive (password-manager) window rectangle.
    """
    if orig_w <= 0 or orig_h <= 0 or dst_w <= 0 or dst_h <= 0:
        return []
    sx = dst_w / float(orig_w)
    sy = dst_h / float(orig_h)
    out: list[dict[str, Any]] = []

    for raw in raw_elements:
        try:
            x = float(raw.get("x", 0))
            y = float(raw.get("y", 0))
            rw = float(raw.get("w", 0))
            rh = float(raw.get("h", 0))
        except (TypeError, ValueError):
            continue
        if rw <= 0 or rh <= 0:
            continue

        # Sensitive-window guard in physical global coordinates.
        gx = x + rw / 2.0
        gy = y + rh / 2.0
        if any(l <= gx <= r and t <= gy <= b for l, t, r, b in sensitive_rects):
            continue

        rx0 = x - mon_left
        ry0 = y - mon_top
        rx1 = rx0 + rw
        ry1 = ry0 + rh

        # Skip elements completely outside the target monitor.
        if rx1 <= 0 or ry1 <= 0 or rx0 >= orig_w or ry0 >= orig_h:
            continue

        cx0 = max(0.0, rx0)
        cy0 = max(0.0, ry0)
        cx1 = min(float(orig_w), rx1)
        cy1 = min(float(orig_h), ry1)
        if cx1 <= cx0 or cy1 <= cy0:
            continue

        left = int(round(cx0 * sx))
        top = int(round(cy0 * sy))
        sw = max(1, int(round((cx1 - cx0) * sx)))
        sh = max(1, int(round((cy1 - cy0) * sy)))
        cx = min(max(int(round(((cx0 + cx1) / 2.0) * sx)), 0), dst_w - 1)
        cy = min(max(int(round(((cy0 + cy1) / 2.0) * sy)), 0), dst_h - 1)

        label = " ".join(str(raw.get("name") or "").split())
        is_pw = bool(raw.get("is_password"))
        role = normalize_uia_role(
            str(raw.get("role") or ""),
            is_password=is_pw,
            w=int(round(rw)),
            h=int(round(rh)),
            label=label,
        )
        out.append({
            "role": role,
            "label": label,
            "x": cx,
            "y": cy,
            "left": left,
            "top": top,
            "w": sw,
            "h": sh,
            "src": "uia",
            "is_password": is_pw,
            "auto_id": str(raw.get("auto_id") or "").strip(),
        })
    return out


def _point_in_box(px: float, py: float, box: dict[str, Any], pad: float = 0.0) -> bool:
    left = float(box.get("left", 0)) - pad
    top = float(box.get("top", 0)) - pad
    right = left + float(box.get("w", 0)) + 2.0 * pad
    bottom = top + float(box.get("h", 0)) + 2.0 * pad
    return left <= px <= right and top <= py <= bottom


def fuse_elements(
    uia_elements: Sequence[dict[str, Any]],
    ocr_lines: Sequence[dict[str, Any]],
    *,
    max_elements: int = 100,
) -> list[dict[str, Any]]:
    """Fuse UIA interactive elements and OCR lines into 1-indexed reading order."""
    # 1. Deduplicate near-identical UIA controls (keep smaller bounding box).
    deduped_uia: list[dict[str, Any]] = []
    for raw in uia_elements:
        item = dict(raw)
        item["label"] = " ".join(str(item.get("label") or "").split())
        item["src"] = "uia"
        lbl_low = item["label"].lower()
        area = max(1, int(item.get("w", 1))) * max(1, int(item.get("h", 1)))
        dup_idx = -1
        for i, existing in enumerate(deduped_uia):
            if existing["label"].lower() == lbl_low:
                dist = math.hypot(item["x"] - existing["x"], item["y"] - existing["y"])
                if dist <= 10.0:
                    dup_idx = i
                    break
        if dup_idx >= 0:
            ex = deduped_uia[dup_idx]
            ex_area = max(1, int(ex.get("w", 1))) * max(1, int(ex.get("h", 1)))
            if area < ex_area:
                deduped_uia[dup_idx] = item
        else:
            deduped_uia.append(item)

    # 2. Enrich unlabeled UIA controls with OCR text lying inside their box.
    normalized_ocr: list[dict[str, Any]] = []
    for ln in ocr_lines:
        txt = " ".join(str(ln.get("text") if "text" in ln else ln.get("label", "")).split())
        if not txt:
            continue
        ox = int(ln.get("x", 0))
        oy = int(ln.get("y", 0))
        ow = max(1, int(ln.get("w", 1)))
        oh = max(1, int(ln.get("h", 1)))
        ol = int(ln.get("left", ox - ow // 2))
        ot = int(ln.get("top", oy - oh // 2))
        normalized_ocr.append({
            "role": "text",
            "label": txt,
            "x": ox,
            "y": oy,
            "left": ol,
            "top": ot,
            "w": ow,
            "h": oh,
            "src": "ocr",
            "is_password": False,
        })

    for u in deduped_uia:
        if u["label"]:
            continue
        hits: list[str] = []
        for o in normalized_ocr:
            if _point_in_box(o["x"], o["y"], u):
                hits.append(o["label"])
                if len(hits) >= 2:
                    break
        if hits:
            u["label"] = " ".join(hits)[:80].strip()

    # 3. Append OCR lines not already represented by a matching UIA element.
    combined: list[dict[str, Any]] = list(deduped_uia)
    for o in normalized_ocr:
        olow = o["label"].lower()
        covered = False
        for u in deduped_uia:
            ulow = u["label"].lower()
            if not ulow:
                continue
            text_overlap = (olow == ulow) or (olow in ulow) or (ulow in olow)
            if not text_overlap:
                continue
            if _point_in_box(o["x"], o["y"], u, pad=2.0) or math.hypot(o["x"] - u["x"], o["y"] - u["y"]) <= 14.0:
                covered = True
                break
        if not covered:
            combined.append(o)

    # 4. Sort deterministically in visual reading order and assign 1-based IDs.
    combined.sort(key=lambda el: (int(el["y"]) // 16, int(el["x"]), 0 if el.get("src") == "uia" else 1))
    capped = combined[: max(0, int(max_elements))]
    result: list[dict[str, Any]] = []
    for idx, el in enumerate(capped, start=1):
        entry = dict(el)
        entry["id"] = idx
        result.append(entry)
    return result


def _compact_label(raw: Any, limit: int = 64) -> str:
    label = " ".join(str(raw or "").split()) or "(unlabeled)"
    if len(label) > limit:
        return label[: limit - 3] + "..."
    return label


def format_element_compact(el: dict[str, Any]) -> str:
    """Format one fused element as `#ID [role] label (x,y)`."""
    label = _compact_label(el.get("label"))
    return f"#{el.get('id', 0)} [{el.get('role', 'control')}] {label} ({el.get('x', 0)},{el.get('y', 0)})"


def format_elements_compact(elements: Sequence[dict[str, Any]]) -> list[str]:
    return [format_element_compact(el) for el in elements]


def _element_key(el: dict[str, Any]) -> tuple[str, str]:
    return (str(el.get("role") or ""), " ".join(str(el.get("label") or "").split()).lower())


def compute_element_diff(
    prev_elements: Sequence[dict[str, Any]],
    curr_elements: Sequence[dict[str, Any]],
    *,
    move_threshold_px: float = 12.0,
) -> dict[str, Any]:
    """Diff two fused element snapshots by (role, label) using closest-center matching."""
    prev_buckets: dict[tuple[str, str], list[int]] = {}
    for i, el in enumerate(prev_elements):
        prev_buckets.setdefault(_element_key(el), []).append(i)

    used_prev: set[int] = set()
    added: list[str] = []
    moved: list[str] = []
    unchanged_count = 0

    for curr in curr_elements:
        key = _element_key(curr)
        candidates = [pi for pi in prev_buckets.get(key, ()) if pi not in used_prev]
        if not candidates:
            added.append(format_element_compact(curr))
            continue
        cx, cy = int(curr.get("x", 0)), int(curr.get("y", 0))
        best_pi = min(
            candidates,
            key=lambda pi: math.hypot(cx - int(prev_elements[pi].get("x", 0)), cy - int(prev_elements[pi].get("y", 0))),
        )
        used_prev.add(best_pi)
        prev = prev_elements[best_pi]
        px, py = int(prev.get("x", 0)), int(prev.get("y", 0))
        if math.hypot(cx - px, cy - py) >= move_threshold_px:
            label = _compact_label(curr.get("label"))
            moved.append(f"#{curr.get('id', 0)} [{curr.get('role', 'control')}] {label} ({px},{py}->{cx},{cy})")
        else:
            unchanged_count += 1

    removed = [format_element_compact(prev) for i, prev in enumerate(prev_elements) if i not in used_prev]
    return {
        "added": added,
        "removed": removed,
        "moved": moved,
        "unchanged_count": unchanged_count,
        "changed": bool(added or removed or moved),
    }


def find_element_by_id(elements: Sequence[dict[str, Any]], elem_id: int) -> dict[str, Any] | None:
    """Return the fused element with matching 1-based integer `id`, or None."""
    for el in elements:
        if el.get("id") == elem_id:
            return el
    return None


def find_element_by_label(elements: Sequence[dict[str, Any]], query: str) -> dict[str, Any] | None:
    """Find the best fused element matching `query` (case-insensitive).

    Preference order: exact > prefix > shortest substring; within each tier,
    interactive UIA controls (`src == "uia"`) beat plain OCR text (`src == "ocr"`).
    """
    q = " ".join((query or "").split()).lower()
    if not q:
        return None
    exact: list[dict[str, Any]] = []
    prefix: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    for el in elements:
        label = " ".join(str(el.get("label") or "").split())
        low = label.lower()
        if not low:
            continue
        if low == q:
            exact.append(el)
        elif low.startswith(q):
            prefix.append(el)
        elif q in low:
            partial.append(el)
    for bucket in (exact, prefix, partial):
        if bucket:
            return min(
                bucket,
                key=lambda item: (0 if item.get("src") == "uia" else 1, len(str(item.get("label") or ""))),
            )
    return None
