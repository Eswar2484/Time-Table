import base64
import copy
import difflib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

try:
    import cv2
    import numpy as np
    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


SWIFT_OCR_SOURCE = r"""
import Vision
import AppKit
import Foundation

if CommandLine.arguments.count < 2 {
    exit(1)
}
let path = CommandLine.arguments[1]
let url = URL(fileURLWithPath: path)
guard let img = NSImage(contentsOf: url),
      let cgImg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    exit(1)
}
let req = VNRecognizeTextRequest { request, error in
    guard let obs = request.results as? [VNRecognizedTextObservation] else { return }
    for o in obs {
        if let top = o.topCandidates(1).first {
            let box = o.boundingBox
            print(String(format: "%.5f|%.5f|%.5f|%.5f|%@", box.origin.x, box.origin.y, box.size.width, box.size.height, top.string))
        }
    }
}
req.recognitionLevel = .accurate
req.usesLanguageCorrection = false
let handler = VNImageRequestHandler(cgImage: cgImg, options: [:])
try? handler.perform([req])
"""

_OCR_BIN_PATH = "/tmp/timetable_vision_ocr"


def _ensure_mac_ocr_binary() -> Optional[str]:
    """Compiles a tiny macOS Vision OCR helper binary once into /tmp if swiftc is available."""
    if os.path.exists(_OCR_BIN_PATH) and os.access(_OCR_BIN_PATH, os.X_OK):
        return _OCR_BIN_PATH
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None
    swift_src = "/tmp/timetable_vision_ocr.swift"
    with open(swift_src, "w", encoding="utf-8") as f:
        f.write(SWIFT_OCR_SOURCE)
    try:
        subprocess.run([swiftc, "-O", swift_src, "-o", _OCR_BIN_PATH], check=True, capture_output=True)
        return _OCR_BIN_PATH
    except Exception:
        return None


def _run_vision_ocr_boxes(pil_img: "Image.Image", scale: int = 3, pad: int = 45) -> List[Tuple[float, float, str]]:
    """
    Runs macOS Vision OCR on an upscaled, padded RGB image and returns
    (center_x, center_y, text) mapped back to original pil_img pixel coordinates.
    """
    ocr_bin = _ensure_mac_ocr_binary()
    if not ocr_bin or not HAS_PIL:
        return []
    w, h = pil_img.size
    if w < 2 or h < 2:
        return []
    up = pil_img.convert("RGB").resize((w * scale, h * scale), Image.Resampling.LANCZOS)
    padded = Image.new("RGB", (up.width + pad * 2, up.height + pad * 2), (255, 255, 255))
    padded.paste(up, (pad, pad))
    pw, ph = padded.size

    fd, tmp_path = tempfile.mkstemp(suffix=".png", prefix="tt_ocr_")
    os.close(fd)
    try:
        padded.save(tmp_path)
        res = subprocess.run([ocr_bin, tmp_path], capture_output=True, text=True, timeout=30)
        boxes = []
        for line in res.stdout.splitlines():
            parts = line.split("|", 4)
            if len(parts) != 5:
                continue
            nx, ny, nw, nh, txt = (
                float(parts[0]),
                float(parts[1]),
                float(parts[2]),
                float(parts[3]),
                parts[4].strip(),
            )
            if not txt:
                continue
            px_left = (nx * pw - pad) / float(scale)
            px_w = (nw * pw) / float(scale)
            py_top = ((1.0 - (ny + nh)) * ph - pad) / float(scale)
            py_bot = ((1.0 - ny) * ph - pad) / float(scale)
            boxes.append((px_left + px_w / 2.0, (py_top + py_bot) / 2.0, txt))
        return boxes
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _find_horizontal_lines(thr_full: "np.ndarray", x1: int, x2: int, min_ratio: float = 0.55) -> List[int]:
    """
    Uses morphological horizontal line extraction to erase text glyphs and keep ONLY
    actual horizontal table grid borders inside [x1:x2], returning clustered Y-coordinates.
    """
    h, w = thr_full.shape
    col_w = max(1, x2 - x1)
    if h <= 0 or col_w <= 4:
        return [0, max(0, h - 1)]
    sub = thr_full[:, x1:x2]
    k_len = max(12, int(col_w * min_ratio))
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k_len, 1))
    lines_img = cv2.morphologyEx(sub, cv2.MORPH_OPEN, h_kernel)
    row_sums = lines_img.sum(axis=1) / 255.0
    ys = [y for y in range(h) if row_sums[y] >= col_w * (min_ratio * 0.65)]
    groups: List[List[int]] = []
    for y in ys:
        if not groups or y - groups[-1][-1] > 5:
            groups.append([y])
        else:
            groups[-1].append(y)
    bounds = [int(np.mean(g)) for g in groups]
    if not bounds or bounds[0] > 10:
        bounds.insert(0, 0)
    if bounds[-1] < h - 10:
        bounds.append(h - 1)
    return bounds


def _clean_course_code(raw_code: str) -> str:
    """Cleans common OCR errors in university course codes (e.g. U26TCC202TA, P24NCC010PA)."""
    code = re.sub(r"[^A-Za-z0-9]", "", raw_code.upper())
    if not code:
        return ""
    # Typical pattern: [U|P] + 2 digits + 2-3 letters + 3 digits + 2 letters (TA/PA/JA)
    m = re.match(r"^([UP])([0-9OISZ]{2})([A-Z0-9]{2,3})([0-9OISZ]{3})([A-Z]{2})$", code)
    if m:
        p1, d1, mid, d2, suf = m.groups()
        trans = str.maketrans({"O": "0", "I": "1", "S": "5", "Z": "2"})
        d1 = d1.translate(trans)
        d2 = d2.translate(trans)
        mid = mid.translate(str.maketrans({"0": "O", "1": "I"}))
        return f"{p1}{d1}{mid}{d2}{suf}"
    return code


def _clean_subject_title(raw_title: str) -> str:
    """Normalizes common OCR quirks in subject titles."""
    t = re.sub(r"\s+", " ", raw_title).strip()
    t = re.sub(r"\bAl\b", "AI", t)
    t = re.sub(r"\bloT\b", "IoT", t)
    t = re.sub(r"\bNaturai\b", "Natural", t, flags=re.IGNORECASE)
    t = re.sub(r"\bPoctry\b", "Poetry", t, flags=re.IGNORECASE)
    t = re.sub(r"\bPrograaming\b", "Programming", t, flags=re.IGNORECASE)
    t = re.sub(r"\bIl\b", "II", t)
    t = re.sub(r"\b11\b", "II", t)
    t = re.sub(r"^Net Programming\b", ".Net Programming", t)
    t = t.replace(" - ", " - ").strip()
    return t


def _parse_hours_token(raw_hrs: str) -> Optional[int]:
    """Extracts an integer hours value from OCR hours text."""
    s = raw_hrs.strip().upper()
    if not s or s in ("-", "TH", "IH", "HOURS", "HRS"):
        return None
    if s in ("S",):
        return 5
    if s in ("Z",):
        return 2
    if s in ("I", "L"):
        return 1
    if s in ("B",):
        return 8
    s_norm = s.replace("O", "0").replace("S", "5").replace("I", "1")
    m = re.search(r"\d+", s_norm)
    if m:
        val = int(m.group(0))
        if 1 <= val <= 15:
            return val
    return None


def _infer_subject_type(code: str, name: str) -> str:
    """Infers Theory / Lab / Project from subject code suffix and title."""
    c_up = (code or "").upper()
    n_low = (name or "").lower()
    if c_up.endswith("JA") or "project" in n_low:
        return "Project"
    if c_up.endswith("PA") or " lab" in n_low or n_low.endswith("lab") or "practical" in n_low:
        return "Lab"
    return "Theory"


def infer_subject_department(code: str, name: str, default_dept: str) -> str:
    """
    Infers whether a curriculum photo subject belongs to an external common department
    (Tamil, English, Maths, Physics, NME, Softskill, General) or the primary department.
    """
    c_up = (code or "").upper()
    n_low = (name or "").lower()

    if any(k in n_low for k in ["basic tamil", "special tamil", "energy economy"]) or re.match(r"^[UP]\d{2}(NCC|YCC|ZCC)", c_up):
        return "NME"
    if any(k in n_low for k in ["thamizh", "tamil", "ramodantam", "alankara"]) or re.match(r"^[UP]\d{2}(TCC|SCC)", c_up):
        return "Tamil"
    if "english" in n_low or re.match(r"^[UP]\d{2}ECC", c_up):
        return "English"
    if any(k in n_low for k in ["discrete math", "numerical methods", "mathematics", "statistics"]) or re.match(r"^[UP]\d{2}AMC", c_up):
        return "Maths"
    if "physics" in n_low or re.match(r"^[UP]\d{2}ACS", c_up):
        return "Physics"
    if "soft skill" in n_low or "softskill" in n_low:
        return "Softskill"
    if any(k in n_low for k in ["environmental studies", "gender studies", "value education", "extension"]) or re.match(r"^[UP]\d{2}UCC", c_up):
        return "General"
    return default_dept


def guess_year_label_from_filename_or_text(filename: str, boxes_text: str, default_term: str = "even") -> str:
    """Guesses academic year label (e.g. 'UG 1st year even') from filename or photo text."""
    fn = (filename or "").lower()
    txt = (boxes_text or "").lower()
    is_pg = ("pg" in fn) or ("msc" in fn) or ("m.sc" in fn) or bool(re.search(r"\bp\d{2}[a-z]{2,3}\d{3}", txt))
    level = "PG" if is_pg else "UG"

    year_num = 1
    if any(k in fn for k in ["3rd", "iii", "year3", "sem5", "sem6", "sem 5", "sem 6"]) or "vi semester" in txt or "v semester" in txt or "semester vi" in txt:
        year_num = 3
    elif any(k in fn for k in ["2nd", "ii", "year2", "sem3", "sem4", "sem 3", "sem 4"]) or "iv semester" in txt or "iii semester" in txt or "semester iv" in txt:
        year_num = 2
    elif any(k in fn for k in ["1st", "i ", "year1", "sem1", "sem2", "sem 1", "sem 2"]) or "semester ii" in txt or "semester i" in txt or "ii semester" in txt:
        year_num = 1
    else:
        # Infer from first code digit (2xx -> yr 1, 4xx -> yr 2, 6xx -> yr 3)
        m = re.search(r"[up]\d{2}[a-z]{2,3}(\d)\d{2}", txt)
        if m:
            sem_digit = int(m.group(1))
            if sem_digit in (5, 6):
                year_num = 3
            elif sem_digit in (3, 4):
                year_num = 2
            else:
                year_num = 1

    if level == "PG" and year_num > 2:
        year_num = 2
    ord_map = {1: "1st", 2: "2nd", 3: "3rd"}
    return f"{level} {ord_map[year_num]} year {default_term}"


def _extract_curriculum_gemini(image_bytes: bytes, api_key: str, department: str, year_label: str) -> Optional[List[Dict[str, Any]]]:
    """Optional Gemini Vision API fallback if user supplies a Gemini API key."""
    if not api_key:
        return None
    b64 = base64.b64encode(image_bytes).decode("ascii")
    prompt = (
        "Extract the university curriculum table from this image into strict JSON.\n"
        "Return a JSON array of curriculum slots (each slot corresponds to one row or merged elective group sharing an Hours value).\n"
        "Format:\n"
        '[{"hours": 5, "options": [{"code": "U23LCS608TA", "name": "Artificial Intelligence", "type": "Theory"}]}]\n'
        "Rules:\n"
        "- Skip TOTAL, Extension, and Comprehensive Examination rows that have '-' or no weekly hours.\n"
        "- Code ending in PA or title containing Lab -> type='Lab'; code ending in JA or title containing Project -> type='Project'; else type='Theory'.\n"
        "- When multiple elective/language subjects share ONE merged hours cell (like 3 electives under 5 hours, or Tamil/Sanskrit under 4 hours), put them together in 'options' of that single slot.\n"
        "- If a course has no printed code, generate a clean empty string '' for code.\n"
        "Return ONLY raw JSON array."
    )
    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "image/jpeg", "data": b64}}
            ]
        }]
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key.strip()}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        text = body["candidates"][0]["content"]["parts"][0]["text"]
        text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
        groups = json.loads(text)
        cleaned_groups = []
        idx_auto = 1
        for g in groups:
            hrs = int(g.get("hours") or 0)
            if hrs <= 0:
                continue
            opts = []
            for o in g.get("options", []):
                name = _clean_subject_title(o.get("name", ""))
                if not name:
                    continue
                code = _clean_course_code(o.get("code", ""))
                if not code:
                    code = _make_auto_subject_code(department, year_label, name, idx_auto)
                    idx_auto += 1
                stype = o.get("type") or _infer_subject_type(code, name)
                sdept = infer_subject_department(code, name, department)
                opts.append({"code": code, "name": name, "type": stype, "department": sdept})
            if opts:
                cleaned_groups.append({"hours": hrs, "options": opts})
        return cleaned_groups
    except Exception:
        return None


def _make_auto_subject_code(department: str, year_label: str, name: str, seq: int) -> str:
    dept_tag = re.sub(r"[^A-Z]", "", department.upper())[:3] or "SUB"
    lvl = "P" if "PG" in year_label.upper() else "U"
    yr_m = re.search(r"(\d)", year_label)
    yr = yr_m.group(1) if yr_m else "1"
    suf = "JA" if "project" in name.lower() else ("PA" if "lab" in name.lower() else "TA")
    return f"{lvl}{dept_tag}{yr}0{seq:02d}{suf}"


def parse_curriculum_photo(
    image_bytes: bytes,
    filename: str = "",
    department: str = "Computer Science",
    year_label: Optional[str] = None,
    default_term: str = "even",
    gemini_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Extracts curriculum subject groups (code, name, type, department, hours) from an image.
    Uses Gemini Vision if api_key is provided, otherwise macOS Vision OCR + OpenCV grid detection.
    """
    if not HAS_PIL:
        return {"year_label": year_label or f"UG 1st year {default_term}", "groups": [], "engine": "unavailable"}

    im = Image.open(io.BytesIO(image_bytes))
    W, H = im.size

    # Initial OCR scan (or Gemini)
    boxes = _run_vision_ocr_boxes(im, scale=3, pad=45)
    all_text = "\n".join(t for _, _, t in boxes)
    resolved_year = year_label or guess_year_label_from_filename_or_text(filename, all_text, default_term=default_term)

    if gemini_api_key:
        g_groups = _extract_curriculum_gemini(image_bytes, gemini_api_key, department, resolved_year)
        if g_groups is not None:
            return {"year_label": resolved_year, "groups": g_groups, "engine": "gemini-vision"}

    if not boxes:
        return {"year_label": resolved_year, "groups": [], "engine": "no-ocr"}

    # Detect grid column and row lines with OpenCV
    c1, c2, c3 = int(W * 0.34), int(W * 0.87), W
    h_name = [0, H]
    h_hrs = [0, H]

    if HAS_CV2:
        arr = cv2.cvtColor(np.array(im.convert("RGB")), cv2.COLOR_RGB2GRAY)
        inv = 255 - arr
        thr = cv2.adaptiveThreshold(inv, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, 15, -5)
        v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(H // 4, 20)))
        v_lines = cv2.morphologyEx(thr, cv2.MORPH_OPEN, v_kernel)
        v_sum = v_lines.sum(axis=0) / 255.0
        v_cols = [x for x in range(W) if v_sum[x] > H * 0.25]
        col_xs: List[List[int]] = []
        for x in v_cols:
            if not col_xs or x - col_xs[-1][-1] > 10:
                col_xs.append([x])
            else:
                col_xs[-1].append(x)
        bounds = [int(np.mean(g)) for g in col_xs]
        inner = [x for x in bounds if 20 < x < W - 12]
        if len(inner) >= 2:
            c1, c2 = inner[0], inner[1]
            if len(inner) >= 3:
                c3 = inner[2]
        h_name = _find_horizontal_lines(thr, c1 + 4, max(c1 + 6, c2 - 4), min_ratio=0.55)
        h_hrs = _find_horizontal_lines(thr, c2 + 3, max(c2 + 5, c3 - 3), min_ratio=0.45)

    # Filter out header & TOTAL noise boxes and classify into columns
    code_boxes = []
    name_boxes = []
    hrs_boxes = []
    for cx, cy, txt in boxes:
        t_low = txt.lower().strip()
        if any(h in t_low for h in ["semester", "course code", "course title", "course", "total"]):
            if t_low in ("course", "code", "course title", "ih", "th", "total") or "semester" in t_low:
                continue
        if cx < c1:
            code_boxes.append((cx, cy, txt))
        elif cx < c2:
            name_boxes.append((cx, cy, txt))
        else:
            hrs_boxes.append((cx, cy, txt))

    # Build individual rows from h_name bands
    raw_rows = []
    for i in range(len(h_name) - 1):
        y1, y2 = h_name[i], h_name[i + 1]
        if y2 - y1 < 10:
            continue
        r_codes = [b for b in code_boxes if y1 - 4 <= b[1] <= y2 + 4]
        r_names = [b for b in name_boxes if y1 - 4 <= b[1] <= y2 + 4]
        r_codes.sort(key=lambda b: b[1])
        r_names.sort(key=lambda b: b[1])

        joined_name = _clean_subject_title(" ".join(b[2] for b in r_names))
        joined_code = _clean_course_code("".join(b[2] for b in r_codes))

        n_low = joined_name.lower()
        if not joined_name and not joined_code:
            continue
        if any(skip in n_low for skip in ["semester", "course title", "total", "extension", "comprehensive examination"]):
            continue
        if joined_code == "TOTAL" or joined_code.startswith("COURSE"):
            continue

        raw_rows.append({
            "y1": y1,
            "y2": y2,
            "mid": (y1 + y2) / 2.0,
            "code": joined_code,
            "name": joined_name,
        })

    # Match each hours band in h_hrs to an hours value; if missing, run targeted uncontrasted crop OCR
    hrs_bands = []
    for j in range(len(h_hrs) - 1):
        hy1, hy2 = h_hrs[j], h_hrs[j + 1]
        if hy2 - hy1 < 12:
            continue
        # Skip TOTAL band if all matched boxes are near TOTAL text
        matched_rows = [r for r in raw_rows if hy1 - 4 <= r["mid"] <= hy2 + 4]
        if not matched_rows:
            continue

        b_hrs = [b for b in hrs_boxes if hy1 - 4 <= b[1] <= hy2 + 4]
        hrs_val = None
        if len(b_hrs) == 1:
            hrs_val = _parse_hours_token(b_hrs[0][2])
        elif len(b_hrs) > 1:
            # Multiple numbers detected inside one h_hrs band -> assign each row to its nearest hours box!
            valid_hbs = [(hb[1], _parse_hours_token(hb[2])) for hb in sorted(b_hrs, key=lambda x: x[1])]
            valid_hbs = [(y, v) for y, v in valid_hbs if v and v != 30]
            if valid_hbs:
                sub_groups = {idx: [] for idx in range(len(valid_hbs))}
                for mr in matched_rows:
                    best_idx = min(range(len(valid_hbs)), key=lambda idx: abs(mr["mid"] - valid_hbs[idx][0]))
                    sub_groups[best_idx].append(mr)
                for idx, (_, v) in enumerate(valid_hbs):
                    if sub_groups[idx]:
                        hrs_bands.append({"hours": v, "rows": sub_groups[idx]})
                continue

        if hrs_val is None and b_hrs == []:
            # Retry 1: Full-row crop with scale=3, pad=30 (gives Vision full text baseline)
            row_crop = im.crop((0, max(0, hy1 - 2), W, min(H, hy2 + 2)))
            for sc, pd in [(3, 30), (2, 20)]:
                rc_boxes = _run_vision_ocr_boxes(row_crop, scale=sc, pad=pd)
                for cx_r, _, ctxt in rc_boxes:
                    if cx_r >= c2 - 5:
                        v = _parse_hours_token(ctxt)
                        if v and v != 30:
                            hrs_val = v
                            break
                if hrs_val:
                    break

        if hrs_val and hrs_val > 0 and hrs_val != 30:
            hrs_bands.append({"hours": hrs_val, "rows": matched_rows})
        elif hrs_val is None:
            # Check if the hours cell has significant non-dash ink (missed tiny digit like '1')
            cell_arr = np.array(im.crop((min(W - 1, c2 + 4), min(H - 1, hy1 + 4), max(c2 + 5, c3 - 4), max(hy1 + 5, hy2 - 4))).convert("L")) if HAS_PIL else None
            has_ink = False
            if cell_arr is not None and cell_arr.size > 0:
                dark_pixels = int((cell_arr < 140).sum())
                # Small dash '-' is wide & very short; digits span > 3px height
                ys_dark = np.where(cell_arr < 140)[0]
                span_h = int(ys_dark.max() - ys_dark.min()) if ys_dark.size > 0 else 0
                if dark_pixels >= 8 and span_h >= 4:
                    has_ink = True
            if has_ink:
                hrs_bands.append({"hours": None, "rows": matched_rows})

    # Residual inference: if exactly 1 ink-bearing band missed OCR and sum of known bands < 30
    missing_indices = [idx for idx, b in enumerate(hrs_bands) if b["hours"] is None]
    if len(missing_indices) == 1:
        known_sum = sum(b["hours"] for b in hrs_bands if b["hours"] is not None)
        if 20 <= known_sum < 30:
            hrs_bands[missing_indices[0]]["hours"] = 30 - known_sum
    hrs_bands = [b for b in hrs_bands if b["hours"] and b["hours"] > 0]

    # Convert into clean groups
    groups = []
    auto_seq = 1
    for band in hrs_bands:
        rows = band["rows"]
        # Special case: rows without a code listed sequentially (e.g. R Programming Lab / Shell Scripting Lab / MS-Excel Lab)
        # Merge or keep as choice options cleanly
        opts = []
        # Detect if multiple lines without codes are alternatives vs single multi-line title
        for r in rows:
            code = r["code"]
            name = r["name"]
            if not name:
                continue
            if not code:
                code = _make_auto_subject_code(department, resolved_year, name, auto_seq)
                auto_seq += 1
            stype = _infer_subject_type(code, name)
            sdept = infer_subject_department(code, name, department)
            opts.append({
                "code": code,
                "name": name,
                "type": stype,
                "department": sdept,
            })
        if opts:
            groups.append({
                "hours": band["hours"],
                "options": opts,
            })

    return {
        "year_label": resolved_year,
        "groups": groups,
        "engine": "macos-vision-opencv",
    }


def _clean_staff_name(raw_name: str) -> Tuple[str, Optional[int]]:
    """
    Extracts clean staff display name and optional workload hours from formats like:
    'Dr.V.UPENDRAN( 5 T+ 6 P=11)' -> ('Dr. V. Upendran', 11)
    """
    s = str(raw_name or "").strip()
    hours = None
    m = re.search(r"\([^)]*=\s*(\d+)\s*\)", s)
    if m:
        hours = int(m.group(1))
    s = re.sub(r"\([^)]*\)", "", s).strip()
    # Normalize spacing after titles/dots like Dr.V.UPENDRAN -> Dr. V. Upendran
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\.(?=[A-Za-z])", ". ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Title-case words nicely while keeping initial letters uppercase
    words = []
    for w in s.split(" "):
        if re.match(r"^(dr|mr|mrs|ms)\.?$", w, flags=re.IGNORECASE):
            prefix = w.rstrip(".")
            words.append(prefix.capitalize() + ".")
        elif len(w) <= 2 and "." in w:
            words.append(w.upper())
        elif w.isupper() and len(w) > 2:
            words.append(w.title())
        else:
            words.append(w)
    return " ".join(words), hours


def _staff_match_key(name: str) -> str:
    """Fuzzy normalized key for matching staff across sheets (ignores title Dr/Mr/Ms and punctuation)."""
    s = re.sub(r"\([^)]*\)", "", str(name or ""))
    s = re.sub(r"\b(dr|mr|mrs|ms|prof)\.?\b", "", s, flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _canonical_class_name(raw_name: str) -> str:
    """Normalizes varied Excel class spellings into consistent display names."""
    s = re.sub(r"\s+", " ", str(raw_name or "").strip())
    up = s.upper().replace(".", " ")
    up = re.sub(r"\s+", " ", up).strip()

    # Check common aliases
    comp = re.sub(r"[^A-Z0-9]", "", up)
    if comp in ("IBSCMB", "IBSCMICROBIO"):
        return "I B.Sc (MICRO BIO)"
    if comp in ("IIBCOMCA",):
        return "II B.COM CA"
    if comp in ("IBSCAIML",):
        return "I B.Sc AI&ML"
    if comp in ("IMSCCS",):
        return "I M.Sc CS"
    if comp in ("IIMSCCS",):
        return "II M.Sc CS"
    m_cs = re.match(r"^(I|II|III)(?:BSC)?CS([ABC])$", comp)
    if m_cs:
        yr, sec = m_cs.groups()
        return f"{yr} B.Sc CS {sec}"
    return s


def _class_match_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _canonical_class_name(name).lower())


def _infer_class_level_and_sem(class_name: str) -> Tuple[str, int]:
    """Returns ('UG'|'PG', odd_base_semester 1|3|5) for a class name."""
    up = class_name.upper()
    is_pg = any(k in up for k in ["M.SC", "MSC", "PG", "MCA", "MBA", "M.COM", "MCOM", "MA "])
    level = "PG" if is_pg else "UG"
    if re.search(r"\bIII\b|^3\b", up):
        sem = 5
    elif re.search(r"\bII\b|^2\b", up):
        sem = 3
    else:
        sem = 1
    if level == "PG" and sem > 3:
        sem = 3
    return level, sem


def _read_workbook_sheets(file_bytes: bytes, filename: str) -> Dict[str, List[List[Any]]]:
    """Reads all sheets from .xls (xlrd), .xlsx (openpyxl), or .csv into raw row lists."""
    fn_lower = (filename or "").lower()
    sheets: Dict[str, List[List[Any]]] = {}
    if fn_lower.endswith(".csv"):
        import csv
        text = file_bytes.decode("utf-8-sig", errors="replace")
        sheets["Sheet1"] = list(csv.reader(io.StringIO(text)))
    elif fn_lower.endswith(".xls"):
        import xlrd
        wb = xlrd.open_workbook(file_contents=file_bytes)
        for sname in wb.sheet_names():
            ws = wb.sheet_by_name(sname)
            rows = []
            for r in range(ws.nrows):
                rows.append([ws.cell_value(r, c) for c in range(ws.ncols)])
            sheets[sname] = rows
    else:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        for sname in wb.sheetnames:
            ws = wb[sname]
            rows = []
            for r in range(1, ws.max_row + 1):
                rows.append([ws.cell(row=r, column=c).value for c in range(1, ws.max_column + 1)])
            sheets[sname] = rows
    return sheets


def parse_workload_excel(file_bytes: bytes, filename: str, department_name: str = "Computer Science", term: str = "even") -> Dict[str, Any]:
    """
    Parses a department Workload Excel workbook (.xls or .xlsx) containing
    Staff Workload, Class Workload / Strength, and Subject Allocation sheets.
    """
    sheets = _read_workbook_sheets(file_bytes, filename)
    staff_totals: Dict[str, Tuple[str, int]] = {}  # match_key -> (display_name, max_hours)
    staff_order: List[str] = []
    class_list: Dict[str, str] = {}  # class_key -> canonical_name
    class_incharges: Dict[str, str] = {}  # class_key -> staff_match_key
    class_workload_hours: Dict[str, float] = {}  # class_key -> dept hours
    allocations: List[Dict[str, Any]] = []

    # 1. Inspect Staff Workload sheet (if present) for exact staff display names & totals
    for sname, rows in sheets.items():
        if "staff" in sname.lower() and "allocation" not in sname.lower():
            hdr_idx = None
            col_name = col_tot = None
            for idx, r in enumerate(rows):
                cells = [str(c or "").strip().lower() for c in r]
                if any("name" == c or "name of" in c for c in cells) and any("total" in c for c in cells):
                    hdr_idx = idx
                    for ci, c in enumerate(cells):
                        if "name" in c and col_name is None:
                            col_name = ci
                        if "total" in c:
                            col_tot = ci
                    break
            if hdr_idx is not None and col_name is not None:
                for r in rows[hdr_idx + 1:]:
                    raw_n = str(r[col_name] or "").strip() if col_name < len(r) else ""
                    if not raw_n or raw_n.lower() in ("total", "hod", "dean", "principal"):
                        continue
                    if "hod" in raw_n.lower() and "dean" in raw_n.lower():
                        continue
                    tot_val = r[col_tot] if (col_tot is not None and col_tot < len(r)) else None
                    try:
                        max_h = int(round(float(tot_val)))
                    except (ValueError, TypeError):
                        max_h = None
                    disp_name, embedded_h = _clean_staff_name(raw_n)
                    key = _staff_match_key(disp_name)
                    if key:
                        final_h = max_h or embedded_h or 20
                        staff_totals[key] = (disp_name, final_h)
                        if key not in staff_order:
                            staff_order.append(key)

    # 2. Inspect Class Workload / Strength sheets for canonical class names & dept load
    for sname, rows in sheets.items():
        s_low = sname.lower()
        if "class" in s_low or "strength" in s_low:
            hdr_idx = None
            col_cls = col_tot = None
            for idx, r in enumerate(rows):
                cells = [str(c or "").strip().lower() for c in r]
                if "class" in cells:
                    hdr_idx = idx
                    for ci, c in enumerate(cells):
                        if c == "class":
                            col_cls = ci
                        if c == "total":
                            col_tot = ci
                    break
            if hdr_idx is not None and col_cls is not None:
                for r in rows[hdr_idx + 1:]:
                    raw_c = str(r[col_cls] or "").strip() if col_cls < len(r) else ""
                    if not raw_c or raw_c.lower() in ("total", ""):
                        continue
                    canon = _canonical_class_name(raw_c)
                    ckey = _class_match_key(canon)
                    if ckey not in class_list:
                        class_list[ckey] = canon
                    if col_tot is not None and col_tot < len(r):
                        try:
                            class_workload_hours[ckey] = float(r[col_tot])
                        except (ValueError, TypeError):
                            pass

    # 3. Inspect Subject Allocation sheet (primary mapping of staff -> incharge, class, subject, hrs)
    alloc_sheet = None
    for sname, rows in sheets.items():
        for idx, r in enumerate(rows[:10]):
            cells = [str(c or "").strip().lower() for c in r]
            if any("faculty" in c for c in cells) and any("subject" in c for c in cells) and any("class" == c for c in cells):
                alloc_sheet = (sname, rows, idx, cells)
                break
        if alloc_sheet:
            break

    if alloc_sheet:
        _, rows, hdr_idx, hdr_cells = alloc_sheet
        col_fac = next((i for i, c in enumerate(hdr_cells) if "faculty" in c or "staff" in c), 1)
        col_inc = next((i for i, c in enumerate(hdr_cells) if "incharge" in c), 2)
        col_cls = next((i for i, c in enumerate(hdr_cells) if c == "class"), 3)
        col_sub = next((i for i, c in enumerate(hdr_cells) if "subject" in c), 4)
        col_hrs = next((i for i, c in enumerate(hdr_cells) if "hr" in c), 5)

        curr_staff_key = None
        for r in rows[hdr_idx + 1:]:
            raw_fac = str(r[col_fac] or "").strip() if col_fac < len(r) else ""
            raw_inc = str(r[col_inc] or "").strip() if col_inc < len(r) else ""
            raw_cls = str(r[col_cls] or "").strip() if col_cls < len(r) else ""
            raw_sub = str(r[col_sub] or "").strip() if col_sub < len(r) else ""
            raw_hrs = r[col_hrs] if col_hrs < len(r) else None

            if raw_fac:
                disp_name, emb_h = _clean_staff_name(raw_fac)
                key = _staff_match_key(disp_name)
                if key:
                    curr_staff_key = key
                    if key not in staff_totals:
                        staff_totals[key] = (disp_name, emb_h or 20)
                    elif emb_h and staff_totals[key][1] == 20:
                        staff_totals[key] = (staff_totals[key][0], emb_h)
                    if key not in staff_order:
                        staff_order.append(key)

            if raw_inc and curr_staff_key:
                inc_canon = _canonical_class_name(raw_inc)
                inc_key = _class_match_key(inc_canon)
                # Do NOT register Class Incharge alone as a timetable class unless it appears in Class column
                class_incharges[inc_key] = curr_staff_key

            if not raw_cls or raw_cls.lower() == "total" or not raw_sub:
                continue

            try:
                hrs_val = int(round(float(raw_hrs)))
            except (ValueError, TypeError):
                continue
            if hrs_val <= 0:
                continue

            cls_canon = _canonical_class_name(raw_cls)
            cls_key = _class_match_key(cls_canon)
            class_list.setdefault(cls_key, cls_canon)

            if curr_staff_key:
                allocations.append({
                    "staff_key": curr_staff_key,
                    "staff_name": staff_totals[curr_staff_key][0],
                    "class_key": cls_key,
                    "class_name": class_list[cls_key],
                    "subject_raw": raw_sub.strip(),
                    "hours": hrs_val,
                })

    # Recompute staff max_hours from sum of allocations if needed
    alloc_sums: Dict[str, int] = {}
    for a in allocations:
        alloc_sums[a["staff_key"]] = alloc_sums.get(a["staff_key"], 0) + a["hours"]
    for sk in staff_order:
        disp, max_h = staff_totals[sk]
        if sk in alloc_sums and alloc_sums[sk] > max_h:
            staff_totals[sk] = (disp, alloc_sums[sk])

    staffs_parsed = []
    for idx, sk in enumerate(staff_order, start=1):
        disp, max_h = staff_totals[sk]
        inc_cls = next((class_list[ck] for ck, v in class_incharges.items() if v == sk and ck in class_list), "")
        staffs_parsed.append({
            "key": sk,
            "seq": idx,
            "name": disp,
            "department": department_name,
            "max_hours": max_h,
            "incharge_class": inc_cls,
        })

    classes_parsed = []
    dept_low = (department_name or "").strip().lower()
    dept_words = [
        w for w in re.split(r"[^a-z]+", dept_low)
        if len(w) >= 2 and w not in ("and", "of", "the", "department", "science", "arts", "studies")
    ]
    is_cs_dept = ("computer science" in dept_low) or (dept_low in ("cs", "ai&ml", "aiml", "cs & ai"))
    is_bca_dept = ("computer application" in dept_low) or (dept_low == "bca")
    for ckey, cname in class_list.items():
        level, sem = _infer_class_level_and_sem(cname)
        inc_sk = class_incharges.get(ckey)
        # Heuristic: a class without incharge here AND <= 6h of dept hours and not named after dept is external
        dept_h = sum(a["hours"] for a in allocations if a["class_key"] == ckey)
        if dept_h <= 0:
            continue
        c_low = cname.lower()
        looks_dept = (
            (is_cs_dept and bool(re.search(r"\b(cs|ai|ai&ml|aiml)\b", c_low)))
            or (is_bca_dept and bool(re.search(r"\bbca\b", c_low)))
            or any(re.search(rf"\b{re.escape(w)}\b", c_low) for w in dept_words)
        )
        is_external = (not inc_sk) and (dept_h > 0 and dept_h <= 6) and (not looks_dept)
        classes_parsed.append({
            "key": ckey,
            "name": cname,
            "department": department_name,
            "level": level,
            "semester": sem,
            "incharge_key": inc_sk,
            "is_external": is_external,
        })

    return {
        "department": department_name,
        "term": term,
        "staffs": staffs_parsed,
        "classes": classes_parsed,
        "allocations": allocations,
    }


def _subject_match_score(excel_sub: str, opt_name: str, opt_code: str) -> float:
    """Computes match confidence [0..1] between an Excel subject name and a curriculum photo subject."""
    e = re.sub(r"\s+", " ", excel_sub.lower().replace("&", " and ").strip())
    o = re.sub(r"\s+", " ", opt_name.lower().replace("&", " and ").strip())
    e_clean = re.sub(r"[^a-z0-9 ]", "", e)
    o_clean = re.sub(r"[^a-z0-9 ]", "", o)

    if e_clean == o_clean:
        return 1.0
    # Common known college abbreviations
    if e_clean == "sd lab" and any(k in o_clean for k in ["r programming lab", "shell scripting lab", "ms excel lab", "sd lab"]):
        return 0.96
    if e_clean == "project" and "project" in o_clean:
        return 0.95
    if e_clean == "java programming" and o_clean == "programming in java":
        return 0.97
    if e_clean == "java programming lab" and o_clean == "programming in java lab":
        return 0.97
    if "database using java" in e_clean and "database using java" in o_clean:
        return 0.98
    if "php" in e_clean and "mysql" not in e_clean and "php framework" in o_clean:
        return 0.95
    if e_clean in o_clean or o_clean in e_clean:
        # Careful: Lab vs non-Lab mismatch check
        if ("lab" in e_clean) != ("lab" in o_clean):
            return 0.3
        return 0.90

    # Token Jaccard similarity + difflib fuzzy match (with strict Lab equivalence)
    if ("lab" in e_clean) != ("lab" in o_clean):
        return 0.0
    e_toks = set(e_clean.split()) - {"in", "for", "and", "of", "the"}
    o_toks = set(o_clean.split()) - {"in", "for", "and", "of", "the"}
    if not e_toks or not o_toks:
        return 0.0
    inter = len(e_toks & o_toks)
    union = len(e_toks | o_toks)
    jacc = inter / float(union)
    seq_ratio = difflib.SequenceMatcher(None, e_clean, o_clean).ratio()
    # Only allow SequenceMatcher to boost if there's token overlap OR very high string similarity (handles typos like Prograaming)
    if inter >= 1 or seq_ratio >= 0.72:
        return max(jacc, seq_ratio)
    return jacc


def _generate_unique_staff_id(department: str, seq: int, existing_ids: set) -> str:
    prefix = re.sub(r"[^A-Z0-9]", "", department.upper())
    if prefix in ("COMPUTERSCIENCE", "COMPUTERSCIENCEAIML", "CS"):
        # Clean short numeric or CS prefix that doesn't collide
        cand = str(seq)
        if cand not in existing_ids:
            return cand
    base = f"{prefix[:6] or 'ST'}_{seq}"
    cand = base
    c = 1
    while cand in existing_ids:
        cand = f"{base}_{c}"
        c += 1
    return cand


def _format_title_case(raw_name: str) -> str:
    t = re.sub(r"\s+", " ", str(raw_name or "")).strip().title()
    t = re.sub(r"\bAi\b", "AI", t)
    t = re.sub(r"\bPhp\b", "PHP", t)
    t = re.sub(r"\bIot\b", "IoT", t)
    return t


def _infer_legacy_subject_hours(sub: Dict[str, Any], lvl: str) -> int:
    """Fallback weekly hours when a saved subject lacks explicit curriculum photo `hours`."""
    nl = (sub.get("name") or "").lower()
    dl = (sub.get("department") or "").strip().lower()
    if dl in ("nme", "softskill") or any(k in nl for k in ("environmental", "gender", "soft skill", "energy economy", "basic tamil", "special tamil")):
        return 2
    if dl == "tamil" or "thamizh" in nl or "tamil" in nl:
        return 4
    if dl == "english":
        return 4 if lvl == "UG" else 4  # adjusted up to 5 when 30h budget allows
    if lvl == "PG":
        return 5
    return 4


def _reconstruct_groups_from_saved_subjects(
    subjects_by_code: Dict[str, Dict[str, Any]],
    lvl: str,
    base_sem: int,
    term: str,
    department_name: str,
    cls_allocs: List[Dict[str, Any]],
    prior_sub_hours_by_yr: Dict[Tuple[str, int, str], int],
    prior_sub_hours_any: Dict[str, int],
) -> List[Dict[str, Any]]:
    """
    Rebuilds curriculum option groups from already-saved `subjects` when uploading Workload Excel
    without re-uploading curriculum photos in the same request.
    """
    yr_ord = "1st" if base_sem == 1 else ("2nd" if base_sem == 3 else "3rd")
    target_sem = f"{lvl} {yr_ord} year {term}".strip().lower()
    cand_subs = [
        s for s in subjects_by_code.values()
        if (s.get("semester") or "").strip().lower() == target_sem
    ]
    if not cand_subs:
        return []

    # 1. Exact photo metadata available (elective_group & hours saved on subjects)
    if any(s.get("elective_group") for s in cand_subs):
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for s in cand_subs:
            gtag = s.get("elective_group") or s["code"]
            grouped.setdefault(gtag, []).append(s)
        groups: List[Dict[str, Any]] = []
        for opts in grouped.values():
            hrs = max(
                (int(o.get("hours") or prior_sub_hours_by_yr.get((lvl, base_sem, o["code"]), 0) or prior_sub_hours_any.get(o["code"], 0)) for o in opts),
                default=0,
            )
            groups.append({"hours": hrs, "options": [dict(o) for o in opts]})
        return groups

    # 2. Legacy saved subjects (saved before elective_group/hours metadata existed):
    #    Match Excel allocations directly so unchosen primary-dept electives are NOT duplicated,
    #    and group mutually exclusive non-dept service options (e.g. Tamil/Sanskrit, NME options).
    dept_low = (department_name or "").strip().lower()
    matched_hours_by_code: Dict[str, int] = {}
    matched_alloc_groups: Dict[str, List[Dict[str, Any]]] = {}
    for a in cls_allocs:
        best_score = 0.0
        best_sub = None
        for s in cand_subs:
            sc = _subject_match_score(a["subject_raw"], s.get("name", ""), s["code"])
            if sc > best_score:
                best_score = sc
                best_sub = s
        if best_sub and best_score >= 0.45:
            code = best_sub["code"]
            matched_hours_by_code[code] = matched_hours_by_code.get(code, 0) + int(a.get("hours") or 0)
            matched_alloc_groups.setdefault(code, []).append(best_sub)

    groups = []
    seen_codes = set()
    for code, hrs in matched_hours_by_code.items():
        sub = subjects_by_code[code]
        seen_codes.add(code)
        groups.append({"hours": hrs, "options": [dict(sub)]})

    # Add non-primary-dept subjects from that year/semester (external service courses)
    ext_buckets: Dict[str, List[Dict[str, Any]]] = {}
    for s in cand_subs:
        code = s["code"]
        if code in seen_codes:
            continue
        s_dept = (s.get("department") or "").strip().lower()
        # Exclude unchosen primary-department electives not allocated in the Excel sheet
        if not s_dept or s_dept == dept_low:
            continue
        if s_dept == "tamil":
            bkey = "tamil_lang"
        elif s_dept == "nme":
            bkey = "nme_elective"
        elif s.get("type", "Theory") == "Theory":
            bkey = f"{s_dept}:{code[:6]}"
        else:
            bkey = code
        ext_buckets.setdefault(bkey, []).append(s)

    ext_groups: List[Dict[str, Any]] = []
    english_idx = None
    non_eng_total = sum(g["hours"] for g in groups)
    for bkey, opts in ext_buckets.items():
        # Pick representative option cleanly (prefer Tamil over Sanskrit, Computer Org over Parallel Processing)
        rep = opts[0]
        for o in opts:
            nl = (o.get("name") or "").lower()
            if any(k in nl for k in ("pothu", "thamizh", "soft skill", "computer organization", "energy economy")):
                rep = o
                break
        saved_h = max(
            (int(o.get("hours") or prior_sub_hours_by_yr.get((lvl, base_sem, o["code"]), 0) or prior_sub_hours_any.get(o["code"], 0)) for o in opts),
            default=0,
        )
        hrs = saved_h or _infer_legacy_subject_hours(rep, lvl)
        grp_entry = {"hours": hrs, "options": [dict(o) for o in opts], "_is_english": (rep.get("department") or "").strip().lower() == "english"}
        if grp_entry["_is_english"] and not saved_h:
            english_idx = len(ext_groups)
        else:
            non_eng_total += hrs
        ext_groups.append(grp_entry)

    # Fit English between 4h and 5h to land cleanly at 30h when legacy hours weren't saved
    if english_idx is not None:
        rem = 30 - non_eng_total
        if rem in (4, 5):
            ext_groups[english_idx]["hours"] = rem
        else:
            ext_groups[english_idx]["hours"] = 5 if non_eng_total <= 25 else 4

    for g in ext_groups:
        g.pop("_is_english", None)
        groups.append(g)

    return groups


def build_import_preview(
    existing_data: Dict[str, Any],
    department_name: str,
    term: str,
    excel_parsed: Optional[Dict[str, Any]],
    curriculum_docs: List[Dict[str, Any]],
    mode: str = "replace_dept",
) -> Dict[str, Any]:
    """
    Combines optional parsed Workload Excel + Curriculum Photos into an importable preview dataset.
    If excel_parsed is None (photos-only mode), only subjects and new departments are extracted/merged,
    preserving all existing classes, staffs, fixed slots, and timetables.
    """
    photos_only = excel_parsed is None
    excel_parsed = excel_parsed or {"staffs": [], "classes": [], "allocations": []}

    base = copy.deepcopy(existing_data or {})
    if photos_only:
        mode = "merge"
    prior_classes_by_name: Dict[str, Dict[str, Any]] = {
        cl["name"]: copy.deepcopy(cl) for cl in base.get("classes", []) if cl.get("name")
    }
    term_key = "even_syllabus" if term == "even" else "syllabus"
    prior_sub_hours_by_yr: Dict[Tuple[str, int, str], int] = {}
    prior_sub_hours_any: Dict[str, int] = {}
    for pcl in prior_classes_by_name.values():
        for it in pcl.get(term_key, []):
            sc = it.get("subject_code")
            ch = it.get("curriculum_hours") or it.get("hours")
            if sc and ch:
                prior_sub_hours_any[sc] = int(ch)
                prior_sub_hours_by_yr[(pcl.get("level", "UG"), int(pcl.get("semester", 1)), sc)] = int(ch)

    if mode == "replace_all":
        base = {"departments": [], "staffs": [], "subjects": [], "classes": [], "fixed_slots": [], "timetable": None, "timetable_odd": None, "timetable_even": None}
    elif mode == "replace_dept" and department_name:
        dept_low = department_name.strip().lower()
        base["staffs"] = [s for s in base.get("staffs", []) if (s.get("department") or "").strip().lower() != dept_low]
        # Only replace existing department subjects when new curriculum photos are provided;
        # when uploading Workload Excel alone, preserve previously saved subjects so allocations match them!
        if curriculum_docs:
            uploaded_semesters = {
                (d.get("year_label") or "").strip().lower() for d in curriculum_docs if d.get("year_label")
            }
            base["subjects"] = [
                s for s in base.get("subjects", [])
                if not (
                    (s.get("department") or "").strip().lower() == dept_low
                    and (not uploaded_semesters or (s.get("semester") or "").strip().lower() in uploaded_semesters)
                )
            ]
        kept_classes = []
        for cl in base.get("classes", []):
            if (cl.get("department") or "").strip().lower() != dept_low:
                kept_classes.append(cl)
        base["classes"] = kept_classes

    warnings: List[str] = []

    # 1. Index curriculum groups by (level, base_sem) -> groups
    # Note: 'UG 1st year even' -> ('UG', 1), 'UG 2nd year even' -> ('UG', 3), 'UG 3rd year even' -> ('UG', 5)
    curr_by_yr: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    subjects_by_code: Dict[str, Dict[str, Any]] = {s["code"]: dict(s) for s in base.get("subjects", [])}
    extracted_subjects: List[Dict[str, Any]] = []
    seen_extracted = set()

    for doc in curriculum_docs:
        yl = doc.get("year_label", f"UG 1st year {term}")
        lvl = "PG" if "PG" in yl.upper() else "UG"
        yr_num = 3 if "3rd" in yl.lower() else (2 if "2nd" in yl.lower() else 1)
        base_sem = (yr_num - 1) * 2 + 1  # 1, 3, 5
        curr_by_yr[(lvl, base_sem)] = doc.get("groups", [])

        # Register ALL extracted subjects in master subjects registry (preserving hours & elective group)
        for g_idx, grp in enumerate(doc.get("groups", [])):
            grp_hrs = grp.get("hours", 0)
            grp_tag = f"{yl}::g{g_idx}"
            for opt in grp.get("options", []):
                code = opt["code"]
                sugg_dept = opt.get("department") or infer_subject_department(code, opt["name"], department_name)
                sub_obj = {
                    "code": code,
                    "name": opt["name"],
                    "department": sugg_dept,
                    "type": opt.get("type") or _infer_subject_type(code, opt["name"]),
                    "semester": yl,
                    "hours": grp_hrs,
                    "elective_group": grp_tag,
                }
                subjects_by_code[code] = sub_obj
                if code not in seen_extracted:
                    seen_extracted.add(code)
                    extracted_subjects.append(dict(sub_obj))

    # 2. Build/merge staff IDs
    existing_ids = {str(s["id"]) for s in base.get("staffs", [])}
    staff_key_to_id: Dict[str, str] = {}
    new_staffs_by_id: Dict[str, Dict[str, Any]] = {str(s["id"]): dict(s) for s in base.get("staffs", [])}

    for st in excel_parsed.get("staffs", []):
        sk = st["key"]
        # Check if already exists in base (for merge mode)
        matched_id = None
        for sid, ex in new_staffs_by_id.items():
            if _staff_match_key(ex.get("name", "")) == sk and (ex.get("department") or "").lower() == department_name.lower():
                matched_id = sid
                break
        if matched_id is None:
            matched_id = _generate_unique_staff_id(department_name, st["seq"], existing_ids)
            existing_ids.add(matched_id)
        staff_key_to_id[sk] = matched_id
        ex_subjs = list(new_staffs_by_id.get(matched_id, {}).get("subjects", []))
        new_staffs_by_id[matched_id] = {
            "id": matched_id,
            "name": st["name"],
            "department": department_name,
            "max_hours": st["max_hours"],
            "subjects": ex_subjs,
        }

    # 3. Match Excel allocations to subjects and build class syllabi
    term_key = "even_syllabus" if term == "even" else "syllabus"
    other_term_key = "syllabus" if term == "even" else "even_syllabus"
    classes_by_name: Dict[str, Dict[str, Any]] = {cl["name"]: dict(cl) for cl in base.get("classes", [])}

    for cl_meta in excel_parsed.get("classes", []):
        cname = cl_meta["name"]
        lvl = cl_meta["level"]
        base_sem = cl_meta["semester"]
        is_ext = cl_meta["is_external"]
        inc_key = cl_meta.get("incharge_key")
        inc_id = staff_key_to_id.get(inc_key, "") if inc_key else ""

        # Check if class already exists via match key (e.g. external '1st MB' vs 'I B.Sc (MICRO BIO)')
        existing_cl = None
        for ec_name, ec_obj in classes_by_name.items():
            if _class_match_key(ec_name) == cl_meta["key"]:
                existing_cl = ec_obj
                cname = ec_name
                break

        cls_allocs = [a for a in excel_parsed.get("allocations", []) if a["class_key"] == cl_meta["key"]]
        # If this class ALREADY belongs to a different department and this Excel only allocates partial service hours
        # without an incharge here (e.g. BCA teaching 5h or Physics teaching 10h inside a CS class), treat as external update!
        if (
            existing_cl
            and (existing_cl.get("department") or "").strip().lower() != (department_name or "").strip().lower()
            and not inc_key
            and sum(a["hours"] for a in cls_allocs) < 25
        ):
            is_ext = True

        if is_ext:
            groups = []
        elif (lvl, base_sem) in curr_by_yr:
            groups = curr_by_yr[(lvl, base_sem)]
        else:
            groups = _reconstruct_groups_from_saved_subjects(
                subjects_by_code=subjects_by_code,
                lvl=lvl,
                base_sem=base_sem,
                term=term,
                department_name=department_name,
                cls_allocs=cls_allocs,
                prior_sub_hours_by_yr=prior_sub_hours_by_yr,
                prior_sub_hours_any=prior_sub_hours_any,
            )

        if is_ext:
            # External service allocation into an existing/external class: update ONLY these allocated subjects
            if existing_cl:
                cl_obj = copy.deepcopy(existing_cl)
            else:
                ext_dept = "Bcom" if "B.COM" in cname.upper() or "BCOM" in cname.upper() else (
                    "Microbiology" if "MICRO" in cname.upper() else "External"
                )
                cl_obj = {
                    "name": cname,
                    "department": ext_dept,
                    "level": lvl,
                    "semester": base_sem,
                    "incharge": "",
                    "syllabus": [],
                    "even_syllabus": [],
                }
            syl = list(cl_obj.get(term_key, []))
            yr_ord = "1st" if base_sem == 1 else ("2nd" if base_sem == 3 else "3rd")
            target_sem_low = f"{lvl} {yr_ord} year {term}".strip().lower()
            dept_low = (department_name or "").strip().lower()
            cl_dept_low = (cl_obj.get("department") or "").strip().lower()

            for a in cls_allocs:
                sid = staff_key_to_id[a["staff_key"]]
                matched_code = None
                best_sc = 0.0

                # 1. Highest priority: subject already present in this class's own syllabus
                for item in syl:
                    sc = item.get("subject_code")
                    sobj = subjects_by_code.get(sc, {})
                    score = _subject_match_score(a["subject_raw"], sobj.get("name", ""), sc)
                    if score >= 0.65 and score > best_sc:
                        best_sc = score
                        matched_code = sc

                # 2. Same semester & matching department in master subjects list
                if not matched_code:
                    for sc, sobj in subjects_by_code.items():
                        s_sem_low = (sobj.get("semester") or "").strip().lower()
                        s_dept_low = (sobj.get("department") or "").strip().lower()
                        if s_sem_low == target_sem_low and s_dept_low in (dept_low, cl_dept_low, "external"):
                            score = _subject_match_score(a["subject_raw"], sobj.get("name", ""), sc)
                            if score >= 0.7 and score > best_sc:
                                best_sc = score
                                matched_code = sc

                # 3. Fallback across semesters matching department
                if not matched_code:
                    for sc, sobj in subjects_by_code.items():
                        s_dept_low = (sobj.get("department") or "").strip().lower()
                        if s_dept_low in (dept_low, cl_dept_low):
                            score = _subject_match_score(a["subject_raw"], sobj.get("name", ""), sc)
                            if score >= 0.7 and score > best_sc:
                                best_sc = score
                                matched_code = sc

                if not matched_code:
                    # Clean auto code for external service course
                    ext_prefix = re.sub(r"[^A-Z0-9]", "", cl_obj["department"].upper())[:5] or "EXT"
                    matched_code = f"{ext_prefix}_{len(subjects_by_code) + 1}"
                    sem_str = f"{lvl} {yr_ord} year {term}"
                    subjects_by_code[matched_code] = {
                        "code": matched_code,
                        "name": _format_title_case(a["subject_raw"]),
                        "department": department_name,
                        "type": _infer_subject_type(matched_code, a["subject_raw"]),
                        "semester": sem_str,
                    }
                elif (subjects_by_code[matched_code].get("department") or "").strip().lower() in ("external", ""):
                    subjects_by_code[matched_code]["department"] = department_name

                if matched_code not in new_staffs_by_id[sid]["subjects"]:
                    new_staffs_by_id[sid]["subjects"].append(matched_code)

                # Preserve curriculum_hours from any existing row, and replace Pending placeholder cleanly
                existing_cur_h = next(
                    (x.get("curriculum_hours") or x.get("hours") for x in syl if x["subject_code"] == matched_code),
                    a["hours"],
                )
                syl = [
                    x for x in syl
                    if not (
                        x["subject_code"] == matched_code
                        and (not x.get("staff_id") or str(x.get("staff_id")) == "ST_DUMMY" or str(x.get("staff_id")) not in new_staffs_by_id)
                    )
                ]
                if not any(x["subject_code"] == matched_code and str(x.get("staff_id")) == sid for x in syl):
                    syl.append({"subject_code": matched_code, "hours": a["hours"], "staff_id": sid, "curriculum_hours": existing_cur_h})
            for x in syl:
                if x.get("staff_id") and str(x.get("staff_id")) not in new_staffs_by_id and str(x.get("staff_id")) != "ST_DUMMY":
                    x["staff_id"] = None
            cl_obj[term_key] = syl
            classes_by_name[cname] = cl_obj
            continue

        # Primary department class: map Excel allocations to curriculum groups
        used_groups = {}  # group_idx -> list of (option_idx, alloc)
        unmatched_allocs = []

        for a in cls_allocs:
            best_score = 0.0
            best_loc = None
            for gi, grp in enumerate(groups):
                for oi, opt in enumerate(grp.get("options", [])):
                    score = _subject_match_score(a["subject_raw"], opt["name"], opt["code"])
                    if score > best_score:
                        best_score = score
                        best_loc = (gi, oi)
            if best_loc and best_score >= 0.45:
                used_groups.setdefault(best_loc[0], []).append((best_loc[1], a))
            else:
                unmatched_allocs.append(a)

        new_syllabus = []
        # Walk curriculum groups in order so every class gets complete 30h structure
        for gi, grp in enumerate(groups):
            curr_hrs = grp["hours"]
            if gi in used_groups:
                entries = used_groups[gi]
                alloc_sum = sum(a["hours"] for _, a in entries)
                if not curr_hrs:
                    curr_hrs = alloc_sum
                # Group by chosen option (normally 1 option per group; preserve split-staff rows!)
                for oi, a in entries:
                    chosen_opt = grp["options"][oi]
                    code = chosen_opt["code"]
                    sid = staff_key_to_id[a["staff_key"]]
                    # Subject is explicitly taught by this department's faculty -> assign primary department
                    if code in subjects_by_code:
                        subjects_by_code[code]["department"] = department_name
                    if code not in new_staffs_by_id[sid]["subjects"]:
                        new_staffs_by_id[sid]["subjects"].append(code)
                    new_syllabus.append({
                        "subject_code": code,
                        "hours": a["hours"],
                        "staff_id": sid,
                        "curriculum_hours": curr_hrs,
                    })
                if alloc_sum != curr_hrs:
                    opt_name = grp["options"][entries[0][0]]["name"]
                    warnings.append(f"{cname}: '{opt_name}' has {alloc_sum}h in Excel vs {curr_hrs}h in syllabus photo.")
            else:
                # Group not in department Excel -> non-dept / pending subject (pick default option, e.g. first or Computer Org)
                chosen_opt = grp["options"][0]
                # Prefer Tamil over Sanskrit or Soft Skills over Ethical Hacking or Computer Org over Parallel Processing if multiple
                for opt in grp["options"]:
                    nl = opt["name"].lower()
                    if any(k in nl for k in ["pothu", "thamizh", "soft skill", "computer organization", "energy economy"]):
                        chosen_opt = opt
                        break
                code = chosen_opt["code"]
                # If this course had defaulted to primary department even though Excel didn't assign it,
                # it is taught by an external department (e.g. Cloud Computing by BCA, Computer Org by Physics).
                sub_entry = subjects_by_code.get(code)
                if sub_entry and (sub_entry.get("department") or "").lower() == department_name.lower():
                    # Check if any OTHER class already assigned this exact code to primary dept staff
                    used_by_dept = any(code in st.get("subjects", []) for st in new_staffs_by_id.values())
                    if not used_by_dept:
                        sub_entry["department"] = "External"
                new_syllabus.append({
                    "subject_code": code,
                    "hours": curr_hrs,
                    "staff_id": None,
                    "curriculum_hours": curr_hrs,
                    "pending_external": True,
                })

        # Before generating synthetic codes for unmatched Excel rows, check existing master subjects_by_code globally
        still_unmatched = []
        for a in unmatched_allocs:
            best_sc = 0.0
            best_code = None
            for sc, sobj in subjects_by_code.items():
                score = _subject_match_score(a["subject_raw"], sobj.get("name", ""), sc)
                if score > best_sc:
                    best_sc = score
                    best_code = sc
            if best_code and best_sc >= 0.72:
                sid = staff_key_to_id[a["staff_key"]]
                subjects_by_code[best_code]["department"] = department_name
                if best_code not in new_staffs_by_id[sid]["subjects"]:
                    new_staffs_by_id[sid]["subjects"].append(best_code)
                new_syllabus.append({
                    "subject_code": best_code,
                    "hours": a["hours"],
                    "staff_id": sid,
                    "curriculum_hours": int(subjects_by_code[best_code].get("hours") or a["hours"]),
                })
            else:
                still_unmatched.append(a)

        # Add any truly unknown Excel rows safely
        for a in still_unmatched:
            sid = staff_key_to_id[a["staff_key"]]
            auto_code = _make_auto_subject_code(department_name, f"{lvl} {base_sem}", a["subject_raw"], len(subjects_by_code) + 1)
            yl_str = f"{lvl} {'1st' if base_sem == 1 else ('2nd' if base_sem == 3 else '3rd')} year {term}"
            subjects_by_code[auto_code] = {
                "code": auto_code,
                "name": _format_title_case(a["subject_raw"]),
                "department": department_name,
                "type": _infer_subject_type(auto_code, a["subject_raw"]),
                "semester": yl_str,
            }
            if auto_code not in new_staffs_by_id[sid]["subjects"]:
                new_staffs_by_id[sid]["subjects"].append(auto_code)
            new_syllabus.append({
                "subject_code": auto_code,
                "hours": a["hours"],
                "staff_id": sid,
                "curriculum_hours": a["hours"],
            })
            warnings.append(f"{cname}: Unmatched Excel subject '{a['subject_raw']}' added as '{auto_code}'.")

        # Auto-balance if total > 30 due to Excel vs photo difference (trim only unassigned non-dept Theory subject)
        tot_h = sum(it["hours"] for it in new_syllabus)
        if tot_h > 30:
            excess = tot_h - 30
            # Find unassigned Theory items sorted by highest hours first
            unassigned_theory = sorted(
                [it for it in new_syllabus if not it.get("staff_id") and subjects_by_code.get(it["subject_code"], {}).get("type") == "Theory"],
                key=lambda x: -x["hours"],
            )
            for it in unassigned_theory:
                if excess <= 0:
                    break
                take = min(excess, it["hours"] - 1)
                if take > 0:
                    it["hours"] -= take
                    excess -= take
            warnings.append(f"{cname}: Total was {tot_h}h (due to Excel vs photo difference). Auto-adjusted unassigned non-dept hours to keep total at 30/30h.")

        if existing_cl:
            cl_obj = copy.deepcopy(existing_cl)
        elif cname in prior_classes_by_name:
            cl_obj = copy.deepcopy(prior_classes_by_name[cname])
        else:
            cl_obj = {
                "name": cname,
                "department": department_name,
                "level": lvl,
                "semester": base_sem,
                "incharge": inc_id,
                "syllabus": [],
                "even_syllabus": [],
            }
        cl_obj["department"] = department_name
        if inc_id:
            cl_obj["incharge"] = inc_id
        cl_obj[term_key] = new_syllabus
        classes_by_name[cname] = cl_obj

    # 3b. Prune orphaned fixed slots (only drop if class or subject no longer exists)
    valid_class_names = set(classes_by_name.keys())
    valid_sub_codes = set(subjects_by_code.keys())
    base["fixed_slots"] = [
        fs for fs in base.get("fixed_slots", [])
        if (not fs.get("class_name") or fs.get("class_name") in valid_class_names)
        and (not fs.get("subject_code") or fs.get("subject_code") in valid_sub_codes)
    ]

    # 4. Collect all departments referenced
    depts = list(base.get("departments", []))
    for candidate_dept in (
        [department_name]
        + [s.get("department") for s in subjects_by_code.values()]
        + [c.get("department") for c in classes_by_name.values()]
    ):
        if candidate_dept and candidate_dept not in depts:
            depts.append(candidate_dept)

    merged_data = {
        "departments": depts,
        "staffs": list(new_staffs_by_id.values()),
        "subjects": list(subjects_by_code.values()),
        "classes": list(classes_by_name.values()),
        "fixed_slots": base.get("fixed_slots", []),
        "timetable": base.get("timetable") if photos_only else None,
        "timetable_odd": base.get("timetable_odd") if photos_only else None,
        "timetable_even": base.get("timetable_even") if photos_only else None,
    }

    return {
        "status": "SUCCESS",
        "photos_only": photos_only,
        "warnings": warnings,
        "summary": {
            "department": department_name,
            "term": term,
            "staffs_added": len(excel_parsed.get("staffs", [])),
            "subjects_count": len(extracted_subjects),
            "classes_built": len(excel_parsed.get("classes", [])),
        },
        "extracted_subjects": extracted_subjects,
        "curriculum_docs": curriculum_docs,
        "data": merged_data,
    }


# ==============================================================================
# MASTER TIMETABLE (TAMIL / ENGLISH / NME / SOFTSKILL PDF & IMAGE) -> FIXED SLOTS
# ==============================================================================

SWIFT_PDF_EXTRACT_SOURCE = r"""
import PDFKit
import AppKit
import Foundation

if CommandLine.arguments.count < 3 {
    exit(1)
}
let pdfPath = CommandLine.arguments[1]
let outDir = CommandLine.arguments[2]
let url = URL(fileURLWithPath: pdfPath)
guard let doc = PDFDocument(url: url) else {
    exit(1)
}
for pIdx in 0..<doc.pageCount {
    guard let page = doc.page(at: pIdx) else { continue }
    let bounds = page.bounds(for: .mediaBox)
    let scale: CGFloat = 2.0
    let img = page.thumbnail(of: NSSize(width: bounds.width * scale, height: bounds.height * scale), for: .mediaBox)
    if let tiff = img.tiffRepresentation,
       let rep = NSBitmapImageRep(data: tiff),
       let png = rep.representation(using: .png, properties: [:]) {
        let outPng = URL(fileURLWithPath: outDir).appendingPathComponent("page_\(pIdx).png")
        try? png.write(to: outPng)
    }
    print("PAGE|\(pIdx)|\(bounds.width)|\(bounds.height)")
    let text = page.string ?? ""
    let count = page.numberOfCharacters
    if count > 0 {
        let ns = text as NSString
        for i in 0..<min(count, ns.length) {
            let ch = ns.substring(with: NSRange(location: i, length: 1))
            if ch == "\n" || ch == "\r" || ch == "\t" || ch == " " { continue }
            guard let sel = page.selection(for: NSRange(location: i, length: 1)) else { continue }
            let cb = sel.bounds(for: page)
            if cb.isEmpty || cb.width <= 0 || cb.height <= 0 { continue }
            let nx = (cb.midX - bounds.minX) / max(1.0, bounds.width)
            let nyTop = 1.0 - ((cb.midY - bounds.minY) / max(1.0, bounds.height))
            let nw = cb.width / max(1.0, bounds.width)
            let nh = cb.height / max(1.0, bounds.height)
            let safeCh = ch.replacingOccurrences(of: "|", with: " ")
            print(String(format: "CH|%d|%.5f|%.5f|%.5f|%.5f|%@", pIdx, nx, nyTop, nw, nh, safeCh))
        }
    }
}
"""

_PDF_BIN_PATH = "/tmp/timetable_pdf_extract_v2"


def _ensure_mac_pdf_helper() -> Optional[str]:
    """Compiles a macOS PDFKit page renderer + character-box extractor into /tmp once."""
    if os.path.exists(_PDF_BIN_PATH) and os.access(_PDF_BIN_PATH, os.X_OK):
        return _PDF_BIN_PATH
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None
    src_path = "/tmp/timetable_pdf_extract.swift"
    with open(src_path, "w", encoding="utf-8") as f:
        f.write(SWIFT_PDF_EXTRACT_SOURCE)
    try:
        subprocess.run([swiftc, "-O", src_path, "-o", _PDF_BIN_PATH], check=True, capture_output=True)
        return _PDF_BIN_PATH
    except Exception:
        return None


def _find_vertical_lines(thr_full: "np.ndarray", y1: int, y2: int, min_ratio: float = 0.45) -> List[int]:
    """Detects vertical table grid borders inside [y1:y2], returning clustered X-coordinates."""
    h, w = thr_full.shape
    row_h = max(1, y2 - y1)
    if w <= 0 or row_h <= 4:
        return [0, max(0, w - 1)]
    sub = thr_full[y1:y2, :]
    k_len = max(12, int(row_h * min_ratio))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, k_len))
    lines_img = cv2.morphologyEx(sub, cv2.MORPH_OPEN, v_kernel)
    col_sums = lines_img.sum(axis=0) / 255.0
    xs = [x for x in range(w) if col_sums[x] >= row_h * (min_ratio * 0.65)]
    groups: List[List[int]] = []
    for x in xs:
        if not groups or x - groups[-1][-1] > 5:
            groups.append([x])
        else:
            groups[-1].append(x)
    bounds = [int(np.mean(g)) for g in groups]
    if not bounds or bounds[0] > 10:
        bounds.insert(0, 0)
    if bounds[-1] < w - 10:
        bounds.append(w - 1)
    return bounds


def _assemble_cell_text(norm_tokens: List[Tuple[float, float, float, float, str]]) -> str:
    """Reconstructs clean reading-order text from normalized (nx, ny, nw, nh, ch) tokens inside one cell."""
    if not norm_tokens:
        return ""
    # Sort into horizontal lines cleanly by ny tolerance, then left-to-right by nx
    by_y = sorted(norm_tokens, key=lambda t: (t[1], t[0]))
    lines: List[List[Tuple[float, float, float, float, str]]] = []
    for tok in by_y:
        row_tol = max(0.010, tok[3] * 0.65)
        if not lines or abs(tok[1] - lines[-1][0][1]) > row_tol:
            lines.append([tok])
        else:
            lines[-1].append(tok)
    out_lines = []
    for ln in lines:
        ln.sort(key=lambda t: t[0])
        parts = []
        prev_end = None
        for nx, _ny, nw, _nh, txt in ln:
            if prev_end is not None:
                gap = (nx - nw * 0.5) - prev_end
                if gap > max(0.0025, nw * 0.45):
                    parts.append(" ")
            parts.append(txt)
            prev_end = nx + nw * 0.5
        s = re.sub(r"\s+", " ", "".join(parts)).strip()
        if s:
            out_lines.append(s)
    return " ".join(out_lines).strip()


def _detect_base_category(header_text: str, filename: str) -> str:
    """Determines whether the master timetable PDF/image is Tamil, English, NME, or Softskill."""
    blob = f"{header_text} {filename}".upper()
    if "ENGLISH" in blob or "PART II" in blob or "PART-II" in blob:
        return "English"
    if "TAMIL" in blob or "PART I" in blob or "PART-I" in blob:
        return "Tamil"
    if "NME" in blob:
        return "NME"
    if "SOFT" in blob:
        return "Softskill"
    return "Tamil"


def _parse_roman_or_day(raw_day: str) -> Optional[int]:
    """Maps 'I'..'VI' or 'Mon'..'Sat' to day index 0..5."""
    s = re.sub(r"[^A-Z0-9]", "", raw_day.upper())
    roman_map = {"I": 0, "1": 0, "MON": 0, "MONDAY": 0, "DAY1": 0,
                 "II": 1, "2": 1, "TUE": 1, "TUESDAY": 1, "DAY2": 1,
                 "III": 2, "3": 2, "WED": 2, "WEDNESDAY": 2, "DAY3": 2,
                 "IV": 3, "4": 3, "THU": 3, "THURSDAY": 3, "DAY4": 3,
                 "V": 4, "5": 4, "FRI": 4, "FRIDAY": 4, "DAY5": 4,
                 "VI": 5, "6": 5, "SAT": 5, "SATURDAY": 5, "DAY6": 5}
    return roman_map.get(s)


def _parse_master_cell_tag(raw_cell: str, base_category: str) -> Optional[Dict[str, Any]]:
    """
    Parses a single grid cell like 'I Arts', 'II Science', 'I NME', 'II Soft Skill'
    into {year, level, stream, subject_category, raw_cell}.
    """
    txt = re.sub(r"\s+", " ", str(raw_cell or "")).strip()
    if not txt:
        return None
    up = txt.upper()

    # Detect year (match longest Roman prefix first; handles glued OCR like 'IIArts', 'IScience', 'INME')
    year = None
    m_yr = re.match(r"^(III|II|I|3|2|1)\b|^(III|II|I)(?=[A-Z])", up)
    if m_yr:
        tok = m_yr.group(1) or m_yr.group(2)
        year = {"III": 3, "3": 3, "II": 2, "2": 2, "I": 1, "1": 1}.get(tok)
    elif re.search(r"\b(3RD|2ND|1ST)\b", up):
        year = 3 if "3RD" in up else (2 if "2ND" in up else 1)
    if year is None:
        return None

    # Detect subject category override in cell (e.g. 'I NME' inside Tamil+NME sheet!)
    subj_cat = base_category
    if "NME" in up:
        subj_cat = "NME"
    elif "SOFT" in up:
        subj_cat = "Softskill"
    elif "TAMIL" in up:
        subj_cat = "Tamil"
    elif "ENG" in up:
        subj_cat = "English"

    # Detect stream
    if "SCI" in up or "B.SC" in up or "BSC" in up:
        stream = "Science"
    elif "ART" in up or "COM" in up or "B.A" in up or "BBA" in up:
        stream = "Arts"
    else:
        stream = "Both"

    return {
        "year": year,
        "level": "UG",
        "stream": stream,
        "subject_category": subj_cat,
        "raw_cell": txt,
    }


def _parse_master_cell_entries(raw_cell: str, base_category: str) -> List[Dict[str, Any]]:
    """
    Parses a Master Timetable cell into one or more entries.
    Handles both simple stream cells ('I Arts', 'II Science', 'I NME')
    and class-specific Soft Skills cells ('III CS C - MD\\nIII CS B + BOT - BA').
    """
    raw = str(raw_cell or "").strip()
    if not raw:
        return []

    lines = [ln.strip() for ln in re.split(r"[\r\n]+", raw) if ln.strip()]
    is_class_specific = (
        base_category == "Softskill"
        or any(re.search(r"[-–—]\s*[A-Za-z]{1,6}\s*$", ln) or "+" in ln for ln in lines)
    )
    if not is_class_specific and len(lines) == 1:
        tag = _parse_master_cell_tag(lines[0], base_category)
        return [tag] if tag else []

    entries: List[Dict[str, Any]] = []
    for ln in lines:
        # Remove trailing faculty initials like '- MD', '– BA', '- RE'
        cleaned = re.sub(r"\s*[-–—]\s*[A-Za-z]{1,6}\s*$", "", ln).strip()
        if not cleaned:
            continue
        up = cleaned.upper()
        # Extract leading year token ('III', 'II', 'I') so '+' chunks inherit it (e.g. 'III CS B + BOT')
        m_yr = re.match(r"^(III|II|I|3|2|1)\b\s*(.*)$", up)
        yr_prefix = m_yr.group(1) if m_yr else "III"
        year = {"III": 3, "3": 3, "II": 2, "2": 2, "I": 1, "1": 1}.get(yr_prefix, 3)

        sub_parts = [p.strip() for p in re.split(r"\s*\+\s*", cleaned) if p.strip()]
        for idx_p, part in enumerate(sub_parts):
            cand_raw = part if (idx_p == 0 or re.match(r"^(III|II|I|1|2|3)\b", part.upper())) else f"{yr_prefix} {part}"
            canon = _canonical_class_name(cand_raw)
            ckey = _class_match_key(canon)
            if ckey:
                entries.append({
                    "year": year,
                    "level": "UG",
                    "stream": "Both",
                    "subject_category": base_category if base_category != "Tamil" else "Softskill",
                    "target_class_alias": canon,
                    "target_class_key": ckey,
                    "raw_cell": ln,
                })
    return entries


def _extract_docx_table_matrix(file_bytes: bytes, filename: str) -> Dict[str, Any]:
    """Parses a Word (.docx) master timetable table (e.g. SOFTSKILLS_MASTER_TT) cleanly via stdlib XML."""
    import zipfile
    import xml.etree.ElementTree as ET
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            xml_bytes = zf.read("word/document.xml")
    except Exception as e:
        return {"status": "ERROR", "message": f"Invalid .docx file '{filename}': {str(e)}"}

    root = ET.fromstring(xml_bytes)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    all_paras = [
        "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
        for p in root.findall("./w:body/w:p", ns)
    ]
    all_text = " ".join(p for p in all_paras if p)
    base_category = _detect_base_category(all_text, filename)

    slots: List[Dict[str, Any]] = []
    for tbl in root.findall(".//w:tbl", ns):
        rows_data: List[List[str]] = []
        for tr in tbl.findall("./w:tr", ns):
            r_cells = []
            for tc in tr.findall("./w:tc", ns):
                p_lines = []
                for p in tc.findall(".//w:p", ns):
                    txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
                    if txt:
                        p_lines.append(txt)
                r_cells.append("\n".join(p_lines))
            rows_data.append(r_cells)

        hdr_idx = None
        period_col_map: Dict[int, int] = {}
        day_col_idx = 0
        for ri, row_cells in enumerate(rows_data):
            joined = " ".join(row_cells)
            if "DAY" in joined.upper() and any(re.match(r"^\s*([1-5])(?:\b|[\s(])", c.strip()) for c in row_cells):
                hdr_idx = ri
                for ci, ctxt in enumerate(row_cells):
                    m_per = re.match(r"^\s*([1-5])(?:\b|[\s(])", ctxt.strip())
                    if m_per:
                        period_col_map[ci] = int(m_per.group(1)) - 1
                    elif "DAY" in ctxt.upper():
                        day_col_idx = ci
                break
        if hdr_idx is None or not period_col_map:
            continue

        for ri in range(hdr_idx + 1, len(rows_data)):
            row_cells = rows_data[ri]
            if day_col_idx >= len(row_cells):
                continue
            day_idx = _parse_roman_or_day(row_cells[day_col_idx])
            if day_idx is None:
                continue
            for ci, period_idx in sorted(period_col_map.items(), key=lambda x: x[1]):
                if ci >= len(row_cells):
                    continue
                for parsed_tag in _parse_master_cell_entries(row_cells[ci], base_category):
                    slots.append({"day": day_idx, "period": period_idx, **parsed_tag})

    if not slots:
        return {"status": "ERROR", "message": f"Could not find a Day Order / Hour 1..5 grid in '{filename}'."}
    return {
        "status": "SUCCESS",
        "filename": filename,
        "doc_title": all_text or filename,
        "base_category": base_category,
        "engine": "docx-xml",
        "slots": slots,
    }


def _extract_grid_matrix_from_page(
    pil_img: "Image.Image",
    norm_tokens: List[Tuple[float, float, float, float, str]],
    filename: str,
) -> Dict[str, Any]:
    """
    Uses OpenCV vertical + horizontal border detection on pil_img together with normalized
    character/word boxes to reconstruct the exact Day-Order x Period table without blank-cell shifts.
    """
    img_np = np.array(pil_img.convert("RGB"))
    gray = cv2.cvtColor(img_np, cv2.COLOR_RGB2GRAY)
    h_px, w_px = gray.shape
    _, thr = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

    # Detect full-table bounding box (outer border) to get tight x1..x2 and y1..y2
    h_lines = _find_horizontal_lines(thr, int(w_px * 0.1), int(w_px * 0.9), min_ratio=0.55)
    # Trim edges [0, h_px-1] from interior border search
    real_h = [y for y in h_lines if 5 < y < h_px - 5]
    y_top = real_h[0] if real_h else 0
    y_bot = real_h[-1] if real_h else h_px - 1
    v_lines = _find_vertical_lines(thr, y_top, y_bot, min_ratio=0.35)
    real_v = [x for x in v_lines if 5 < x < w_px - 5]
    if len(real_v) < 3 or len(real_h) < 4:
        return {"status": "ERROR", "message": f"Could not detect table grid lines in '{filename}'."}

    # Build row & col pixel intervals
    row_intervals = [(real_h[i], real_h[i + 1]) for i in range(len(real_h) - 1) if real_h[i + 1] - real_h[i] >= 8]
    col_intervals = [(real_v[i], real_v[i + 1]) for i in range(len(real_v) - 1) if real_v[i + 1] - real_v[i] >= 15]

    def cell_text_px(x1: int, y1: int, x2: int, y2: int) -> str:
        nx1, ny1 = x1 / float(w_px), y1 / float(h_px)
        nx2, ny2 = x2 / float(w_px), y2 / float(h_px)
        inside = [t for t in norm_tokens if nx1 <= t[0] <= nx2 and ny1 <= t[1] <= ny2]
        return _assemble_cell_text(inside)

    # Gather top header text above the Day Order / Period row to identify Tamil vs English vs NME
    header_texts = []
    header_row_idx = None
    period_col_map: Dict[int, int] = {}  # col_idx -> period_idx (0..4)
    day_col_idx = 0

    for ri, (ry1, ry2) in enumerate(row_intervals):
        row_cells = [cell_text_px(cx1, ry1, cx2, ry2) for (cx1, cx2) in col_intervals]
        joined = " ".join(c for c in row_cells if c)
        if "DAY" in joined.upper() and any(re.match(r"^\s*([1-5])(?:\b|[\s(])", c.strip()) for c in row_cells):
            header_row_idx = ri
            for ci, ctxt in enumerate(row_cells):
                m_per = re.match(r"^\s*([1-5])(?:\b|[\s(])", ctxt.strip())
                if m_per:
                    period_col_map[ci] = int(m_per.group(1)) - 1
                elif "DAY" in ctxt.upper():
                    day_col_idx = ci
            break
        elif joined:
            header_texts.append(joined)

    if header_row_idx is None or not period_col_map:
        return {"status": "ERROR", "message": f"Could not find 'Day Order / Hour 1..5' header row in '{filename}'."}

    # Also inspect ALL text above the header row (even outside OpenCV border lines, e.g. light-gray borders in English PDF!)
    hdr_top_norm = row_intervals[header_row_idx][0] / float(h_px)
    above_tokens = [t for t in norm_tokens if t[1] < hdr_top_norm]
    above_text = _assemble_cell_text(above_tokens)
    combined_hdr = " ".join(x for x in [above_text] + header_texts if x)
    base_category = _detect_base_category(combined_hdr, filename)
    doc_title = above_text or (" | ".join(header_texts) if header_texts else filename)

    slots: List[Dict[str, Any]] = []
    for ri in range(header_row_idx + 1, len(row_intervals)):
        ry1, ry2 = row_intervals[ri]
        day_label = cell_text_px(col_intervals[day_col_idx][0], ry1, col_intervals[day_col_idx][1], ry2)
        day_idx = _parse_roman_or_day(day_label)
        if day_idx is None:
            continue
        for ci, period_idx in sorted(period_col_map.items(), key=lambda x: x[1]):
            cx1, cx2 = col_intervals[ci]
            raw_cell = cell_text_px(cx1, ry1, cx2, ry2)
            for parsed_tag in _parse_master_cell_entries(raw_cell, base_category):
                slots.append({
                    "day": day_idx,
                    "period": period_idx,
                    **parsed_tag,
                })

    return {
        "status": "SUCCESS",
        "filename": filename,
        "doc_title": doc_title,
        "base_category": base_category,
        "slots": slots,
    }


def _gemini_extract_master_grid(image_bytes: bytes, filename: str, gemini_api_key: str) -> Dict[str, Any]:
    """Cloud Gemini Vision fallback for master timetable images/PDFs on non-Mac servers."""
    b64 = base64.b64encode(image_bytes).decode("ascii")
    mime = "application/pdf" if (filename or "").lower().endswith(".pdf") else "image/jpeg"
    if (filename or "").lower().endswith(".png"):
        mime = "image/png"
    prompt = (
        "Read this college master common timetable table (Day Order I-VI rows, Hour 1-5 columns). "
        "Return STRICT JSON only: "
        '{"doc_title": "...", "base_category": "Tamil|English|NME|Softskill", '
        '"cells": [{"day": 0, "period": 0, "raw_cell": "I Arts"}, ...]}. '
        "Days: I=0, II=1, III=2, IV=3, V=4, VI=5. Periods: Hour 1=0, 2=1, 3=2, 4=3, 5=4. "
        "Do NOT include blank/empty cells! Preserve exact column periods so empty Hour 3 does NOT shift Hour 4/5."
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}, {"inline_data": {"mime_type": mime, "data": b64}}]}],
        "generationConfig": {"response_mime_type": "application/json"},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={gemini_api_key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=45) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    txt = raw["candidates"][0]["content"]["parts"][0]["text"]
    parsed_json = json.loads(txt)
    base_cat = parsed_json.get("base_category") or _detect_base_category(parsed_json.get("doc_title", ""), filename)
    slots = []
    for cell in parsed_json.get("cells", []):
        tag = _parse_master_cell_tag(cell.get("raw_cell", ""), base_cat)
        if tag:
            slots.append({"day": int(cell["day"]), "period": int(cell["period"]), **tag})
    return {
        "status": "SUCCESS",
        "filename": filename,
        "doc_title": parsed_json.get("doc_title") or filename,
        "base_category": base_cat,
        "engine": "gemini",
        "slots": slots,
    }


def parse_master_fixed_timetable(
    file_bytes: bytes,
    filename: str = "master_timetable.pdf",
    gemini_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Parses a Master Fixed Timetable PDF or image (Part I Tamil + NME, Part II English, etc.)
    into structured (day, period, year, stream, subject_category) slot entries.
    """
    fn_lower = (filename or "").lower()
    if fn_lower.endswith(".docx"):
        return _extract_docx_table_matrix(file_bytes, filename)
    is_pdf = fn_lower.endswith(".pdf")

    if is_pdf:
        pdf_bin = _ensure_mac_pdf_helper()
        if pdf_bin and HAS_CV2 and HAS_PIL:
            with tempfile.TemporaryDirectory(prefix="tt_pdf_") as tmp_dir:
                pdf_path = os.path.join(tmp_dir, "input.pdf")
                with open(pdf_path, "wb") as f:
                    f.write(file_bytes)
                res = subprocess.run([pdf_bin, pdf_path, tmp_dir], capture_output=True, text=True, timeout=30)
                if res.returncode == 0:
                    pages_tokens: Dict[int, List[Tuple[float, float, float, float, str]]] = {}
                    page_indices = []
                    for line in res.stdout.splitlines():
                        parts = line.split("|", 6)
                        if parts[0] == "PAGE":
                            pidx = int(parts[1])
                            page_indices.append(pidx)
                            pages_tokens.setdefault(pidx, [])
                        elif parts[0] == "CH" and len(parts) == 7:
                            pidx = int(parts[1])
                            pages_tokens.setdefault(pidx, []).append((
                                float(parts[2]), float(parts[3]), float(parts[4]), float(parts[5]), parts[6]
                            ))
                    all_slots = []
                    titles = []
                    base_cat = "Tamil"
                    used_engine = "pdfkit"
                    for pidx in page_indices:
                        png_path = os.path.join(tmp_dir, f"page_{pidx}.png")
                        if not os.path.exists(png_path):
                            continue
                        pil_img = Image.open(png_path)
                        toks = pages_tokens.get(pidx, [])
                        if not toks:
                            # Scanned PDF page without vector text -> fall back to Vision OCR
                            ocr_boxes = _run_vision_ocr_boxes(pil_img, scale=2, pad=30)
                            if ocr_boxes:
                                used_engine = "mac-vision"
                                w_px, h_px = pil_img.size
                                toks = [(cx / float(w_px), cy / float(h_px), 0.01, 0.015, txt) for (cx, cy, txt) in ocr_boxes]
                        if toks:
                            parsed_page = _extract_grid_matrix_from_page(pil_img, toks, filename)
                            if parsed_page.get("status") == "SUCCESS":
                                all_slots.extend(parsed_page.get("slots", []))
                                titles.append(parsed_page.get("doc_title", ""))
                                base_cat = parsed_page.get("base_category", base_cat)
                    if all_slots:
                        return {
                            "status": "SUCCESS",
                            "filename": filename,
                            "doc_title": " | ".join(t for t in titles if t) or filename,
                            "base_category": base_cat,
                            "engine": used_engine,
                            "slots": all_slots,
                        }
        if gemini_api_key:
            return _gemini_extract_master_grid(file_bytes, filename, gemini_api_key)
        return {"status": "ERROR", "message": f"Could not extract grid cells from PDF '{filename}'."}

    # Image upload (.png, .jpg, .jpeg, .webp)
    if HAS_PIL and HAS_CV2:
        pil_img = Image.open(io.BytesIO(file_bytes))
        ocr_boxes = _run_vision_ocr_boxes(pil_img, scale=3, pad=40)
        if ocr_boxes:
            w_px, h_px = pil_img.size
            toks = [(cx / float(w_px), cy / float(h_px), 0.01, 0.015, txt) for (cx, cy, txt) in ocr_boxes]
            parsed_page = _extract_grid_matrix_from_page(pil_img, toks, filename)
            if parsed_page.get("status") == "SUCCESS":
                parsed_page["engine"] = "mac-vision"
                return parsed_page
    if gemini_api_key:
        return _gemini_extract_master_grid(file_bytes, filename, gemini_api_key)
    return {"status": "ERROR", "message": f"OCR could not read grid from '{filename}'. On non-Mac servers, enter a Gemini Vision API Key."}


def _infer_class_stream(cl: Dict[str, Any]) -> str:
    """Classifies a class into 'Science' or 'Arts' stream cleanly."""
    blob = f"{cl.get('name', '')} {cl.get('department', '')}".lower()
    if any(k in blob for k in ("b.a", "ba ", "b.com", "bcom", "b.b.a", "bba", "commerce", "arts", "history", "economics")):
        return "Arts"
    if any(k in blob for k in ("b.sc", "bsc", "m.sc", "msc", "science", "computer", "ai&ml", "aiml", "physics", "chemistry", "math", "micro", "bio")):
        return "Science"
    return "Science"


def _match_syllabus_subject_for_category(
    cl: Dict[str, Any],
    term_key: str,
    category: str,
    subjects_by_code: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Finds the syllabus entry in class `cl` belonging to 'Tamil', 'English', 'NME', or 'Softskill'."""
    cat_low = category.lower()
    best_item = None
    best_hours = 0
    for it in cl.get(term_key, []):
        hrs = int(it.get("hours") or 0)
        if hrs <= 0:
            continue
        sc = it.get("subject_code")
        sub = subjects_by_code.get(sc, {})
        dl = (sub.get("department") or "").strip().lower()
        nl = (sub.get("name") or "").strip().lower()
        sc_u = str(sc or "").upper()
        matched = False
        if cat_low == "nme":
            matched = (dl == "nme") or any(k in nl for k in ("energy economy", "basic tamil", "special tamil")) or any(k in sc_u for k in ("NCC", "YCC", "ZCC"))
        elif cat_low == "tamil":
            is_nme = (dl == "nme") or ("basic tamil" in nl) or ("special tamil" in nl) or any(k in sc_u for k in ("NCC", "YCC", "ZCC"))
            matched = (not is_nme) and ((dl == "tamil") or any(k in nl for k in ("thamizh", "tamil", "sanskrit", "ramodantam", "alankara", "poetry")) or ("TCC" in sc_u or "SCC" in sc_u))
        elif cat_low == "english":
            matched = (dl == "english") or ("english" in nl) or ("ECC" in sc_u)
        elif cat_low == "softskill":
            matched = (dl == "softskill") or ("soft skill" in nl) or ("softskill" in nl) or ("BCC" in sc_u)
        if matched and hrs > best_hours:
            best_hours = hrs
            best_item = it
    return best_item


def build_master_fixed_slots_preview(
    existing_data: Dict[str, Any],
    parsed_docs: List[Dict[str, Any]],
    term: str = "even",
    auto_distribute_parallel_staff: bool = True,
    replace_matching_subjects: bool = True,
) -> Dict[str, Any]:
    """
    Maps parsed master PDF/image cells (Year + Stream + Subject Category + Day + Period)
    to matching classes in existing_data, enforces syllabus weekly hour limits, and optionally
    auto-assigns free department teachers when parallel sections share the same fixed slot.
    """
    data = copy.deepcopy(existing_data or {})
    classes = data.get("classes", [])
    staffs = data.get("staffs", [])
    subjects_by_code = {s["code"]: s for s in data.get("subjects", [])}
    staff_map = {str(s["id"]): s for s in staffs}
    term_key = "even_syllabus" if term == "even" else "syllabus"
    if term == "all":
        term_key = "even_syllabus" if any(c.get("even_syllabus") for c in classes) else "syllabus"

    days_map = {0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday", 4: "Friday", 5: "Saturday"}
    warnings: List[str] = []
    preview_slots: List[Dict[str, Any]] = []
    imported_class_subjects = set()
    hour_counts: Dict[Tuple[str, str], int] = {}

    # Deduplicate parsed cells by (year, stream, subject_category, day, period, target_class_key)
    unique_cells = []
    seen_cells = set()
    for doc in parsed_docs:
        for sl in doc.get("slots", []):
            ck = (sl["year"], sl["stream"], sl["subject_category"], sl["day"], sl["period"], sl.get("target_class_key"))
            if ck not in seen_cells:
                seen_cells.add(ck)
                unique_cells.append(sl)

    for sl in unique_cells:
        yr = sl["year"]
        stream = sl["stream"]
        cat = sl["subject_category"]
        day = sl["day"]
        period = sl["period"]
        t_ckey = sl.get("target_class_key")

        for cl in classes:
            if t_ckey:
                if _class_match_key(cl.get("name", "")) != t_ckey:
                    continue
            else:
                if (cl.get("level") or "UG").upper() != "UG":
                    continue
                cl_yr = ((int(cl.get("semester") or 1) - 1) // 2) + 1
                if cl_yr != yr:
                    continue
                cl_stream = _infer_class_stream(cl)
                if stream != "Both" and cl_stream != stream:
                    continue
            cl_stream = _infer_class_stream(cl)
            syl_item = _match_syllabus_subject_for_category(cl, term_key, cat, subjects_by_code)
            if not syl_item:
                continue
            sub_code = syl_item["subject_code"]
            allowed_h = int(syl_item.get("hours") or 0)
            used_h = hour_counts.get((cl["name"], sub_code), 0)
            if used_h >= allowed_h:
                warnings.append(f"Skipped extra slot for {cl['name']} ({sub_code}) on {days_map.get(day)} P{period+1} to stay within {allowed_h}h/week syllabus limit.")
                continue

            hour_counts[(cl["name"], sub_code)] = used_h + 1
            imported_class_subjects.add((cl["name"], sub_code))
            sid = str(syl_item.get("staff_id") or "")
            if sid not in staff_map:
                sid = ""
            preview_slots.append({
                "id": f"fs_{day}_{period}_{re.sub(r'[^A-Za-z0-9]', '', cl['name'])}_{sub_code}",
                "pin_type": "class",
                "class_name": cl["name"],
                "subject_code": sub_code,
                "subject_name": subjects_by_code.get(sub_code, {}).get("name", sub_code),
                "stream": cl_stream,
                "category": cat,
                "staff_id": sid or None,
                "day": day,
                "period": period,
                "term": term,
            })

    # Detect and optionally resolve parallel same-time teacher conflicts across sections
    by_slot_teacher: Dict[Tuple[int, int, str], List[Dict[str, Any]]] = {}
    for ps in preview_slots:
        if ps.get("staff_id"):
            by_slot_teacher.setdefault((ps["day"], ps["period"], str(ps["staff_id"])), []).append(ps)

    reassigned_notes: List[str] = []
    if auto_distribute_parallel_staff:
        # Group class-subject bindings so each section gets a single consistent teacher across all its hours
        assigned_class_sub: Dict[Tuple[str, str], str] = {}
        cs_periods: Dict[Tuple[str, str], List[Tuple[int, int]]] = {}
        cs_hours_needed: Dict[Tuple[str, str], int] = {}
        for ps in preview_slots:
            cs_key = (ps["class_name"], ps["subject_code"])
            cs_periods.setdefault(cs_key, []).append((ps["day"], ps["period"]))
            if ps.get("staff_id"):
                assigned_class_sub[cs_key] = str(ps["staff_id"])

        for cl in classes:
            for it in cl.get(term_key, []):
                k = (cl["name"], it["subject_code"])
                if k in cs_periods:
                    cs_hours_needed[k] = cs_hours_needed.get(k, 0) + int(it.get("hours") or 0)

        # Compute base load & occupied slots per teacher from non-colliding / existing bindings
        def _staff_busy_slots(sid: str, exclude_cs: Optional[Tuple[str, str]] = None) -> set:
            busy = set()
            for ck, cur_sid in assigned_class_sub.items():
                if cur_sid == sid and ck != exclude_cs:
                    busy.update(cs_periods.get(ck, []))
            return busy

        def _staff_assigned_hours(sid: str) -> int:
            tot = 0
            for cl in classes:
                for it in cl.get(term_key, []):
                    ck = (cl["name"], it["subject_code"])
                    cur = assigned_class_sub.get(ck, str(it.get("staff_id") or ""))
                    if cur == sid:
                        tot += int(it.get("hours") or 0)
            return tot

        # Process each (class, subject) that collides with another (class, subject) sharing the same teacher at the same (day, period)
        ordered_cs = sorted(assigned_class_sub.keys())
        kept_primary = set()
        for cs_key in ordered_cs:
            cur_sid = assigned_class_sub[cs_key]
            my_slots = set(cs_periods.get(cs_key, []))
            other_busy = _staff_busy_slots(cur_sid, exclude_cs=cs_key)
            if not (my_slots & other_busy):
                kept_primary.add(cs_key)
                continue
            # Ensure first non-colliding owner stays, and only reassign if cur_sid already claimed one of these slots earlier
            # (Claim check: is any earlier cs_key in ordered_cs holding a conflicting slot with cur_sid?)
            sub_code = cs_key[1]
            sub_dept = (subjects_by_code.get(sub_code, {}).get("department") or "").strip().lower()
            explicit_cands = [
                str(st["id"]) for st in staffs
                if str(st["id"]) != "ST_DUMMY" and sub_code in st.get("subjects", [])
            ]
            if explicit_cands:
                pool_cands = explicit_cands
            else:
                pool_cands = [
                    str(st["id"]) for st in staffs
                    if str(st["id"]) != "ST_DUMMY" and sub_dept and (st.get("department") or "").strip().lower() == sub_dept
                ]

            need_h = cs_hours_needed.get(cs_key, len(my_slots))
            replacement = None
            for cand_sid in pool_cands:
                if cand_sid == cur_sid:
                    continue
                cand_busy = _staff_busy_slots(cand_sid)
                cand_max = int(staff_map.get(cand_sid, {}).get("max_hours") or 20)
                if not (my_slots & cand_busy) and (_staff_assigned_hours(cand_sid) + need_h <= cand_max):
                    replacement = cand_sid
                    break
            if replacement:
                assigned_class_sub[cs_key] = replacement
                for cl in classes:
                    if cl["name"] == cs_key[0]:
                        for it in cl.get(term_key, []):
                            if it["subject_code"] == sub_code:
                                it["staff_id"] = replacement
                        break
                for st in staffs:
                    if str(st["id"]) == replacement and sub_code not in st.get("subjects", []):
                        st.setdefault("subjects", []).append(sub_code)
                rep_name = staff_map.get(replacement, {}).get("name", replacement)
                reassigned_notes.append(f"{cs_key[0]} ({sub_code}) -> {rep_name} ({replacement})")

        for ps in preview_slots:
            cs_key = (ps["class_name"], ps["subject_code"])
            if cs_key in assigned_class_sub:
                ps["staff_id"] = assigned_class_sub[cs_key]

    # Check if any same-time same-teacher collisions STILL remain
    final_check: Dict[Tuple[int, int, str], List[str]] = {}
    for ps in preview_slots:
        ps["staff_name"] = staff_map.get(str(ps.get("staff_id") or ""), {}).get("name", "Auto-allocate")
        if ps.get("staff_id"):
            final_check.setdefault((ps["day"], ps["period"], str(ps["staff_id"])), []).append(ps["class_name"])
    for (d, p, sid), cls_list in final_check.items():
        if len(cls_list) > 1:
            sname = staff_map.get(sid, {}).get("name", sid)
            warnings.append(f"Simultaneous slot warning on {days_map.get(d)} P{p+1}: {sname} ({sid}) is assigned to multiple classes ({', '.join(cls_list)}). Add more faculty in that department.")

    if reassigned_notes:
        warnings.append("Auto-assigned free department teachers to avoid parallel clashes: " + "; ".join(sorted(set(reassigned_notes))))

    # Merge into existing fixed_slots cleanly
    existing_fixed = list(data.get("fixed_slots", []))
    if replace_matching_subjects and imported_class_subjects:
        existing_fixed = [
            fs for fs in existing_fixed
            if not (
                (fs.get("class_name"), fs.get("subject_code")) in imported_class_subjects
                and (fs.get("term") == "all" or term == "all" or fs.get("term") == term)
            )
        ]

    # Strip preview helper keys before saving into data['fixed_slots']
    clean_new_fixed = [
        {
            "id": ps["id"],
            "pin_type": "class",
            "class_name": ps["class_name"],
            "subject_code": ps["subject_code"],
            "staff_id": ps["staff_id"],
            "day": ps["day"],
            "period": ps["period"],
            "term": ps["term"],
        }
        for ps in preview_slots
    ]

    # Avoid exact slot collisions with unrelated kept fixed slots
    existing_keys = {(fs.get("class_name"), int(fs.get("day", -1)), int(fs.get("period", -1)), fs.get("term", "all")) for fs in existing_fixed}
    for nf in clean_new_fixed:
        k = (nf["class_name"], nf["day"], nf["period"], nf["term"])
        if k not in existing_keys:
            existing_fixed.append(nf)
            existing_keys.add(k)

    data["fixed_slots"] = existing_fixed
    data["timetable"] = None
    data["timetable_odd"] = None
    data["timetable_even"] = None

    return {
        "status": "SUCCESS",
        "parsed_docs": parsed_docs,
        "preview_slots": preview_slots,
        "warnings": warnings,
        "summary": {
            "docs_parsed": len(parsed_docs),
            "slots_generated": len(preview_slots),
            "classes_matched": len({p["class_name"] for p in preview_slots}),
        },
        "data": data,
    }
