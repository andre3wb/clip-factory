"""CPU-friendly OpenCV Haar-cascade face tracking and webcam box detection."""

from __future__ import annotations

from pathlib import Path

import cv2


def _load_face_cascade() -> cv2.CascadeClassifier:
    cascade_path = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
    cascade = cv2.CascadeClassifier(str(cascade_path))
    if cascade.empty():
        raise RuntimeError(f"Failed to load Haar cascade from {cascade_path}")
    return cascade


def _detect_largest_face(
    cascade: cv2.CascadeClassifier, frame_bgr
) -> tuple[float, float, float, float] | None:
    h, w = frame_bgr.shape[:2]
    scale = min(1.0, 480.0 / max(1, w))
    if scale < 1.0:
        resized = cv2.resize(frame_bgr, (int(w * scale), int(h * scale)))
    else:
        resized = frame_bgr

    gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
    faces = cascade.detectMultiScale(
        gray,
        scaleFactor=1.15,
        minNeighbors=4,
        minSize=(24, 24),
    )
    if len(faces) == 0:
        return None

    best = max(faces, key=lambda rect: int(rect[2]) * int(rect[3]))
    fx, fy, fw, fh = [float(v) / scale for v in best]
    return fx, fy, fw, fh


def _build_piecewise_expr(keyframes: list[tuple[float, float]], max_x: int) -> str:
    if len(keyframes) <= 1:
        val = int(round(keyframes[0][1])) if keyframes else max_x // 2
        return str(max(0, min(max_x, val)))

    # Build nested if(lt(t, t_next), lerp, ...) from right to left.
    expr = f"{round(keyframes[-1][1], 1)}"
    for idx in range(len(keyframes) - 2, -1, -1):
        t0, x0 = keyframes[idx]
        t1, x1 = keyframes[idx + 1]
        dt = max(0.05, t1 - t0)
        dx = x1 - x0
        if abs(dx) < 0.5:
            seg_expr = f"{round(x0, 1)}"
        else:
            seg_expr = f"({round(x0, 1)}+({round(dx, 2)})*(t-{round(t0, 2)})/{round(dt, 2)})"
        expr = f"if(lt(t,{round(t1, 2)}),{seg_expr},{expr})"

    return f"min({max_x},max(0,{expr}))"


def compute_face_track_crop_expr(
    video_path: Path,
    src_w: int,
    src_h: int,
    crop_w: int,
    sample_fps: float = 2.5,
) -> str:
    """Compute a smoothed FFmpeg crop x expression following the main speaker's face."""
    max_x = max(0, src_w - crop_w)
    if max_x == 0:
        return "0"

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return str(max_x // 2)

    cascade = _load_face_cascade()
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    step = max(1, int(round(fps / max(0.5, sample_fps))))

    samples: list[tuple[float, float]] = []
    seen_face = False
    last_cx = src_w / 2.0
    frame_idx = 0

    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            if frame_idx % step == 0:
                t = frame_idx / fps
                face = _detect_largest_face(cascade, frame)
                if face is not None:
                    fx, _, fw, _ = face
                    last_cx = fx + fw / 2.0
                    seen_face = True
                samples.append((t, last_cx))
            frame_idx += 1
    finally:
        cap.release()

    if not seen_face or not samples:
        return str(max_x // 2)

    # Convert face center to clamped crop_x and smooth with deadzone + EMA.
    deadzone = 0.04 * src_w
    alpha = 0.25
    smoothed: list[tuple[float, float]] = []
    curr_x = max(0.0, min(float(max_x), samples[0][1] - crop_w / 2.0))

    for t, cx in samples:
        target_x = max(0.0, min(float(max_x), cx - crop_w / 2.0))
        if abs(target_x - curr_x) > deadzone:
            curr_x = curr_x + alpha * (target_x - curr_x)
        smoothed.append((t, curr_x))

    # Reduce to keyframes with >= 3% change, capped at 18 points.
    min_delta = 0.03 * src_w
    keyframes: list[tuple[float, float]] = [smoothed[0]]
    for t, x in smoothed[1:]:
        if abs(x - keyframes[-1][1]) >= min_delta:
            keyframes.append((t, x))

    if len(keyframes) > 18:
        indices = [round(i * (len(keyframes) - 1) / 17) for i in range(18)]
        keyframes = [keyframes[i] for i in dict.fromkeys(indices)]

    return _build_piecewise_expr(keyframes, max_x)


def detect_webcam_box(video_path: Path) -> list[float]:
    """Estimate normalized [x, y, w, h] of a corner webcam overlay, or fallback top-right."""
    fallback = [0.70, 0.02, 0.28, 0.36]
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return fallback

    cascade = _load_face_cascade()
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    if total_frames <= 0 or src_w <= 0 or src_h <= 0:
        cap.release()
        return fallback

    corner_hits: list[tuple[float, float, float, float]] = []
    try:
        for i in range(5):
            idx = min(total_frames - 1, int(total_frames * (0.1 + 0.2 * i)))
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ret, frame = cap.read()
            if not ret:
                continue
            face = _detect_largest_face(cascade, frame)
            if face is None:
                continue
            fx, fy, fw, fh = face
            cx_norm = (fx + fw / 2.0) / src_w
            cy_norm = (fy + fh / 2.0) / src_h
            in_left_or_right = cx_norm < 0.35 or cx_norm > 0.65
            in_top_or_bottom = cy_norm < 0.40 or cy_norm > 0.60
            if in_left_or_right and in_top_or_bottom:
                corner_hits.append((cx_norm, cy_norm, fw / src_w, fh / src_h))
    finally:
        cap.release()

    if not corner_hits:
        return fallback

    corner_hits.sort(key=lambda item: item[0])
    mid = corner_hits[len(corner_hits) // 2]
    cx, cy, fw, fh = mid
    box_w = max(0.24, min(0.40, fw * 2.8))
    box_h = max(0.28, min(0.45, fh * 2.8))
    bx = max(0.0, min(1.0 - box_w, cx - box_w / 2.0))
    by = max(0.0, min(1.0 - box_h, cy - box_h / 2.0))
    return [round(bx, 3), round(by, 3), round(box_w, 3), round(box_h, 3)]
