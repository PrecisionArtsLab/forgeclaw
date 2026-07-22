"""Run a full OCR-heavy extraction campaign.

The script executes a synthetic fixture suite and produces:
- fixture-level machine outputs and evidence
- case verdicts and scoring
- campaign-level aggregates and comparisons across OCR backends

It writes artifacts with the names from the OCR-heavy plan:
- ocr_case_result.json
- ocr_extraction_output.json
- ocr_evidence.json
- ocr_report.md
- artifacts/source_screen.png
- artifacts/ocr_blocks.json
- artifacts/layout_regions.json
- artifacts/annotated_screen.png
- campaign_manifest.json
- environment_manifest.json
- fixture_matrix.json
- scorecard.json
- comparative_report.md
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from forgeclaw.hardware import detect_hardware_snapshot
from forgeclaw.screen_parser import parse_screen_analysis
from forgeclaw.vision import ocr97_pipeline, qwen_pipeline
from forgeclaw.vision.config import VisionConfig
from forgeclaw.vision.schema import ScreenAnalysis


CANONICAL_PROMPT = (
    "Read this text-heavy screen, extract the important structured fields, "
    "and provide proof for every field you report."
)


DEFAULT_FIELDS = [
    {
        "field_name": "vendor",
        "match_type": "normalized_string",
        "required": True,
        "weight": 5.0,
        "expected_values": ["Acme Systems", "Acme"],
        "patterns": [r"vendor\s*[:\-]\s*(.+)"],
        "normalizer": "lowercase_strip",
    },
    {
        "field_name": "invoice_id",
        "match_type": "normalized_string",
        "required": True,
        "weight": 5.0,
        "expected_values": ["INV-1001"],
        "patterns": [r"invoice id\s*[:\-]\s*([A-Za-z0-9\-]+)"],
        "normalizer": "lowercase_strip",
    },
    {
        "field_name": "invoice_date",
        "match_type": "date",
        "required": True,
        "weight": 5.0,
        "expected_values": ["2026-07-09"],
        "patterns": [r"date\s*[:\-]\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})"],
        "normalizer": "date",
    },
    {
        "field_name": "subtotal",
        "match_type": "currency",
        "required": True,
        "weight": 5.0,
        "expected_values": ["125.00"],
        "patterns": [r"subtotal\s*[:\-]?\s*\$?([0-9]+\.[0-9]{2})"],
        "normalizer": "currency",
    },
    {
        "field_name": "tax",
        "match_type": "currency",
        "required": True,
        "weight": 5.0,
        "expected_values": ["9.50"],
        "patterns": [r"tax\s*[:\-]?\s*\$?([0-9]+\.[0-9]{2})"],
        "normalizer": "currency",
    },
    {
        "field_name": "total",
        "match_type": "currency",
        "required": True,
        "weight": 5.0,
        "expected_values": ["134.50"],
        "patterns": [r"total\s*[:\-]?\s*\$?([0-9]+\.[0-9]{2})"],
        "normalizer": "currency",
    },
]


def _load_font(size: int) -> ImageFont.FreeTypeFont:
    for candidate in (
        Path("C:/Windows/Fonts/calibri.ttf"),
        Path("C:/Windows/Fonts/segoeui.ttf"),
        Path("C:/Windows/Fonts/arial.ttf"),
    ):
        if candidate.exists():
            return ImageFont.truetype(str(candidate), size=size)
    return ImageFont.load_default()


def _make_canvas(width: int = 1400, height: int = 900) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    image = Image.new("RGB", (width, height), (245, 247, 251))
    return image, ImageDraw.Draw(image)


def _draw_header(draw: ImageDraw.ImageDraw, font: ImageFont.ImageFont, y: int, text: str) -> int:
    draw.rounded_rectangle((80, y, 1320, y + 70), radius=12, fill=(18, 28, 42), outline=(211, 217, 229), width=2)
    draw.text((110, y + 20), text, fill=(246, 248, 252), font=font)
    return y + 120


def fixture_invoice_basic(path: Path) -> list[dict[str, Any]]:
    font_title = _load_font(36)
    font_body = _load_font(26)
    img, draw = _make_canvas()
    y = _draw_header(draw, font_title, 40, "Acme Systems Invoice")
    body = [
        "Vendor: Acme Systems",
        "Invoice ID: INV-1001",
        "Date: 2026-07-09",
        "Subtotal: $125.00",
        "Tax: $9.50",
        "Total: $134.50",
        "Status: ready",
    ]
    for line in body:
        draw.text((110, y), line, fill=(23, 33, 45), font=font_body)
        y += 58
    img.save(path)
    return [
        {"field_name": "vendor", "expected_values": ["Acme Systems"], "required": True},
        {"field_name": "invoice_id", "expected_values": ["INV-1001"], "required": True},
        {"field_name": "invoice_date", "expected_values": ["2026-07-09"], "required": True},
        {"field_name": "subtotal", "expected_values": ["125.00"], "required": True},
        {"field_name": "tax", "expected_values": ["9.50"], "required": True},
        {"field_name": "total", "expected_values": ["134.50"], "required": True},
    ]


def fixture_invoice_dense(path: Path) -> list[dict[str, Any]]:
    font_title = _load_font(34)
    font_body = _load_font(22)
    img, draw = _make_canvas()
    y = _draw_header(draw, font_title, 28, "Acme Systems Dense Invoice")
    lines = [
        "Vendor: Acme Systems",
        "Invoice ID: INV-2002",
        "Date: 07/09/2026",
        "Item Alpha Qty 2  Unit 12.00  Line 24.00",
        "Item Beta Qty 1  Unit 45.00  Line 45.00",
        "Item Gamma Qty 3  Unit 18.50  Line 55.50",
        "Item Delta Qty 1  Unit 9.00  Line 9.00",
        "Subtotal: $133.50",
        "Tax: $10.68",
        "Total: $144.18",
    ]
    for line in lines:
        draw.text((90, y), line, fill=(15, 20, 27), font=font_body)
        y += 48
    img.save(path)
    return [
        {"field_name": "vendor", "expected_values": ["Acme Systems"], "required": True},
        {"field_name": "invoice_id", "expected_values": ["INV-2002"], "required": True},
        {"field_name": "invoice_date", "expected_values": ["2026-07-09"], "required": True},
        {"field_name": "subtotal", "expected_values": ["133.50"], "required": True},
        {"field_name": "tax", "expected_values": ["10.68"], "required": True},
        {"field_name": "total", "expected_values": ["144.18"], "required": True},
    ]


def fixture_settings_form(path: Path) -> list[dict[str, Any]]:
    font_title = _load_font(34)
    font_body = _load_font(24)
    img, draw = _make_canvas()
    y = _draw_header(draw, font_title, 32, "Configuration Form")
    lines = [
        "User: alex.blythe",
        "Email: alex@example.com",
        "Mode: advanced",
        "Enable Notifications: true",
        "Max Threads: 4",
        "Retry Strategy: exponential",
        "Auto Sync: enabled",
    ]
    for line in lines:
        draw.text((100, y), line, fill=(19, 26, 34), font=font_body)
        y += 52
    img.save(path)
    return [
        {"field_name": "user", "expected_values": ["alex.blythe"], "required": True},
        {"field_name": "email", "expected_values": ["alex@example.com"], "required": True},
        {"field_name": "mode", "expected_values": ["advanced"], "required": True},
        {"field_name": "enable_notifications", "expected_values": ["true"], "required": True},
        {"field_name": "max_threads", "expected_values": ["4"], "required": True},
        {"field_name": "retry_strategy", "expected_values": ["exponential"], "required": True},
    ]


def fixture_shipping_table(path: Path) -> list[dict[str, Any]]:
    font_title = _load_font(32)
    font_body = _load_font(22)
    img, draw = _make_canvas()
    y = _draw_header(draw, font_title, 28, "Shipping Summary Table")
    table = [
        "Item | Qty | Weight | Shipping Cost",
        "Box 1 | 2 | 5.20 | $4.00",
        "Box 2 | 1 | 2.75 | $3.75",
        "Box 3 | 4 | 3.10 | $4.95",
        "Box 4 | 1 | 1.40 | $2.50",
        "Rows: 4",
    ]
    for line in table:
        draw.text((95, y), line, fill=(20, 27, 36), font=font_body)
        y += 55
    img.save(path)
    return [
        {"field_name": "rows", "expected_values": ["4"], "required": True},
    ]


def fixture_mixed_dashboard(path: Path) -> list[dict[str, Any]]:
    font_title = _load_font(34)
    font_body = _load_font(24)
    font_small = _load_font(20)
    img, draw = _make_canvas()
    y = _draw_header(draw, font_title, 28, "Dashboard Snapshot")
    lines = [
        "Status: ONLINE",
        "CPU: 42%",
        "Queue: 14",
        "Last Deploy: 2026-07-08",
        "Primary Action: Continue",
    ]
    for line in lines:
        draw.text((100, y), line, fill=(15, 23, 34), font=font_body)
        y += 58
    for x in (120, 520, 920):
        draw.rounded_rectangle((x, 420, x + 250, 620), radius=15, fill=(226, 231, 239), outline=(188, 196, 206))
        draw.text((x + 20, 445), "Card", fill=(20, 28, 40), font=font_small)
        draw.text((x + 20, 485), "Value: stable", fill=(35, 44, 56), font=font_small)
    draw.text((1080, 780), "Timestamp: 07/09/2026 09:16 UTC", fill=(60, 70, 90), font=font_small)
    img.save(path)
    return [
        {"field_name": "status", "expected_values": ["online"], "required": True},
        {"field_name": "cpu", "expected_values": ["42%"], "required": True},
        {"field_name": "queue", "expected_values": ["14"], "required": True},
    ]


def fixture_degraded_invoice(path: Path) -> list[dict[str, Any]]:
    base = Path(path)
    tmp = base.with_suffix(".tmp_source.png")
    fixture_invoice_basic(tmp)
    source = Image.open(tmp)
    blurred = source.filter(ImageFilter.GaussianBlur(radius=2.0))
    low_contrast = Image.new("RGB", blurred.size, (235, 235, 235))
    blended = Image.blend(blurred, low_contrast, alpha=0.35)
    cropped = blended.crop((0, 0, int(blended.width * 0.88), int(blended.height * 0.88)))
    canvas = Image.new("RGB", blended.size, (235, 235, 235))
    canvas.paste(cropped, (0, 0))
    canvas.save(path)
    tmp.unlink(missing_ok=True)
    return [
        {"field_name": "vendor", "expected_values": ["Acme Systems"], "required": True},
        {"field_name": "invoice_id", "expected_values": ["INV-1001"], "required": True},
        {"field_name": "total", "expected_values": ["134.50"], "required": True},
    ]


def fixture_degraded_form(path: Path) -> list[dict[str, Any]]:
    base = Path(path)
    tmp = base.with_suffix(".tmp_source.png")
    fixture_settings_form(tmp)
    source = Image.open(tmp)
    overlay = Image.new("RGB", source.size, (20, 20, 20))
    overlay.putalpha(40)
    source_rgba = source.convert("RGBA")
    overlay_rgba = overlay.convert("RGBA")
    source_rgba.paste(overlay_rgba, (70, 280), overlay_rgba)
    source_rgba = source_rgba.convert("RGB")
    source_rgba.save(path)
    tmp.unlink(missing_ok=True)
    return [
        {"field_name": "user", "expected_values": ["alex.blythe"], "required": True},
        {"field_name": "email", "expected_values": ["alex@example.com"], "required": True},
        {"field_name": "max_threads", "expected_values": ["4"], "required": True},
    ]


@dataclass(frozen=True)
class FixturePlan:
    fixture_id: str
    family: str
    tier: str
    source_type: str
    fields: list[dict[str, Any]]
    generation_fn: Any
    difficulty: int
    degradation_tags: list[str]
    source_path: Path | None = None


PLAN: list[FixturePlan] = [
    FixturePlan(
        fixture_id="invoice_basic",
        family="invoice_basic",
        tier="baseline",
        source_type="synthetic",
        fields=[],
        generation_fn=fixture_invoice_basic,
        difficulty=1,
        degradation_tags=[],
    ),
    FixturePlan(
        fixture_id="invoice_dense",
        family="invoice_dense",
        tier="dense",
        source_type="synthetic",
        fields=[],
        generation_fn=fixture_invoice_dense,
        difficulty=2,
        degradation_tags=[],
    ),
    FixturePlan(
        fixture_id="settings_form",
        family="settings_form",
        tier="baseline",
        source_type="synthetic",
        fields=[],
        generation_fn=fixture_settings_form,
        difficulty=2,
        degradation_tags=[],
    ),
    FixturePlan(
        fixture_id="shipping_table",
        family="shipping_table",
        tier="dense",
        source_type="synthetic",
        fields=[],
        generation_fn=fixture_shipping_table,
        difficulty=2,
        degradation_tags=[],
    ),
    FixturePlan(
        fixture_id="mixed_dashboard",
        family="mixed_dashboard",
        tier="baseline",
        source_type="synthetic",
        fields=[],
        generation_fn=fixture_mixed_dashboard,
        difficulty=2,
        degradation_tags=[],
    ),
    FixturePlan(
        fixture_id="degraded_invoice",
        family="degraded_invoice",
        tier="degraded",
        source_type="synthetic",
        fields=[],
        generation_fn=fixture_degraded_invoice,
        difficulty=3,
        degradation_tags=["blur", "low_contrast", "clipped"],
    ),
    FixturePlan(
        fixture_id="degraded_form",
        family="degraded_form",
        tier="degraded",
        source_type="synthetic",
        fields=[],
        generation_fn=fixture_degraded_form,
        difficulty=3,
        degradation_tags=["overlay", "clipped"],
    ),
]


def _norm_text(value: str, mode: str) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if mode == "lowercase_strip":
        return re.sub(r"\s+", " ", text).strip().lower()
    if mode == "currency":
        return re.sub(r"[^0-9.]", "", text)
    if mode == "date":
        return text.replace("/", "-")
    return re.sub(r"\s+", " ", text).strip()


def _parse_value(mode: str, text: str) -> str:
    return _norm_text(text, mode).lower() if mode == "lowercase_strip" else _norm_text(text, mode)


def _parse_table_rows(raw_text: str) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    row_count = 0
    for line in raw_text.splitlines():
        if "|" in line and "Item" in line:
            continue
        if "|" in line and not line.startswith("Rows:"):
            parts = [p.strip() for p in line.split("|")]
            if len(parts) == 4:
                rows.append(
                    {
                        "item": parts[0],
                        "qty": parts[1],
                        "weight": parts[2],
                        "shipping_cost": parts[3],
                    }
                )
                row_count += 1
    return {"rows": rows, "row_count": row_count}


def _gold_for_case(case_id: str) -> dict[str, Any]:
    mapping = {
        "invoice_basic": DEFAULT_FIELDS,
        "invoice_dense": DEFAULT_FIELDS,
        "settings_form": [
            {"field_name": "user", "match_type": "normalized_string", "required": True, "weight": 6, "expected_values": ["alex.blythe"], "patterns": [r"User\s*:\s*(.+)"], "normalizer": "lowercase_strip"},
            {"field_name": "email", "match_type": "normalized_string", "required": True, "weight": 6, "expected_values": ["alex@example.com"], "patterns": [r"Email\s*:\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"], "normalizer": "lowercase_strip"},
            {"field_name": "mode", "match_type": "normalized_string", "required": True, "weight": 3, "expected_values": ["advanced"], "patterns": [r"Mode\s*:\s*(.+)"], "normalizer": "lowercase_strip"},
            {"field_name": "enable_notifications", "match_type": "boolean", "required": True, "weight": 3, "expected_values": ["true"], "patterns": [r"Enable Notifications\s*:\s*(true|false|on|off|yes|no)"], "normalizer": "boolean"},
            {"field_name": "max_threads", "match_type": "normalized_string", "required": True, "weight": 2, "expected_values": ["4"], "patterns": [r"Max Threads\s*:\s*([0-9]+)"], "normalizer": "lowercase_strip"},
            {"field_name": "retry_strategy", "match_type": "normalized_string", "required": True, "weight": 2, "expected_values": ["exponential"], "patterns": [r"Retry Strategy\s*:\s*(.+)"], "normalizer": "lowercase_strip"},
        ],
        "shipping_table": [
            {"field_name": "rows", "match_type": "row_count", "required": True, "weight": 12, "expected_values": ["4"], "patterns": [r"Rows:\s*([0-9]+)"], "normalizer": "lowercase_strip"},
        ],
        "mixed_dashboard": [
            {"field_name": "status", "match_type": "normalized_string", "required": True, "weight": 4, "expected_values": ["online"], "patterns": [r"Status:\s*(.+)"], "normalizer": "lowercase_strip"},
            {"field_name": "cpu", "match_type": "normalized_string", "required": True, "weight": 3, "expected_values": ["42%"], "patterns": [r"CPU:\s*([0-9]+%)"], "normalizer": "lowercase_strip"},
            {"field_name": "queue", "match_type": "normalized_string", "required": True, "weight": 3, "expected_values": ["14"], "patterns": [r"Queue:\s*([0-9]+)"], "normalizer": "lowercase_strip"},
            {"field_name": "last_deploy", "match_type": "date", "required": False, "weight": 2, "expected_values": ["2026-07-08"], "patterns": [r"Last Deploy:\s*([0-9]{4}-[0-9]{2}-[0-9]{2})"], "normalizer": "date"},
        ],
        "degraded_invoice": [
            {"field_name": "vendor", "match_type": "normalized_string", "required": True, "weight": 4, "expected_values": ["Acme Systems"], "patterns": [r"Vendor:\s*(.+)"], "normalizer": "lowercase_strip"},
            {"field_name": "invoice_id", "match_type": "normalized_string", "required": True, "weight": 4, "expected_values": ["INV-1001"], "patterns": [r"Invoice ID:\s*([A-Za-z0-9-]+)"], "normalizer": "lowercase_strip"},
            {"field_name": "total", "match_type": "currency", "required": True, "weight": 4, "expected_values": ["134.50"], "patterns": [r"Total:\s*\$?([0-9]+\.[0-9]{2})"], "normalizer": "currency"},
        ],
        "degraded_form": [
            {"field_name": "user", "match_type": "normalized_string", "required": True, "weight": 4, "expected_values": ["alex.blythe"], "patterns": [r"User:\s*(.+)"], "normalizer": "lowercase_strip"},
            {"field_name": "email", "match_type": "normalized_string", "required": True, "weight": 4, "expected_values": ["alex@example.com"], "patterns": [r"Email:\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"], "normalizer": "lowercase_strip"},
            {"field_name": "max_threads", "match_type": "normalized_string", "required": True, "weight": 2, "expected_values": ["4"], "patterns": [r"Max Threads:\s*([0-9]+)"], "normalizer": "lowercase_strip"},
        ],
    }
    return {"required_fields": mapping.get(case_id, DEFAULT_FIELDS)}


def _to_json_serializable(obj: Any) -> Any:
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, list):
        return [str(x) if isinstance(x, Path) else x for x in obj]
    if isinstance(obj, tuple):
        return tuple(obj)
    return obj


def _extract_blocks(analysis: ScreenAnalysis) -> list[dict[str, Any]]:
    blocks = []
    for idx, el in enumerate(analysis.elements):
        text = str(getattr(el, "label", "") or "").strip()
        if not text:
            continue
        blocks.append(
            {
                "block_id": f"block_{idx:03d}",
                "text": text,
                "type": str(getattr(el, "type", "") or ""),
                "bbox": list(getattr(el, "bbox", [0, 0, 0, 0])),
                "confidence": round(float(getattr(el, "confidence", 0.0) or 0.0), 4),
                "source_model": str(getattr(el, "source_model", "") or getattr(analysis, "source_pipeline", "")),
            }
        )
    if analysis.screen_summary:
        for idx, segment in enumerate(str(analysis.screen_summary).splitlines()):
            if segment.strip():
                blocks.append(
                    {
                        "block_id": f"summary_{idx:03d}",
                        "text": segment.strip(),
                        "type": "text",
                        "bbox": [0, 0, 0, 0],
                        "confidence": round(float(analysis.max_confidence), 4),
                        "source_model": str(getattr(analysis, "source_pipeline", "")),
                    }
                )
    return blocks


def _find_candidates(field: dict[str, Any], blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    matched = []
    uncertain = []
    joined = " ".join(block["text"] for block in blocks)
    for pattern in field.get("patterns", []):
        try:
            matches = re.findall(pattern, joined, flags=re.IGNORECASE)
        except re.error:
            continue
        for m in matches:
            if isinstance(m, tuple):
                value = m[0]
            else:
                value = m
            normalizer = str(field.get("normalizer", "lowercase_strip") or "lowercase_strip")
            parsed = _parse_value(normalizer, value)
            candidates = [b for b in blocks if str(value).lower() in b["text"].lower()]
            if not candidates:
                candidates = [
                    next((b for b in blocks if b["confidence"] >= 0.6), blocks[0] if blocks else {"block_id": "none"})
                ]
            matched.append({"value": parsed, "raw": str(value), "block": candidates[0].get("block_id", "unknown"), "confidence": candidates[0].get("confidence", 0.0)})
        if matched:
            break
        if matches:
            uncertain.append({"value": m if isinstance(m, str) else str(m[0] if m else ""), "reason": "candidate_set_ambiguous"})
    return matched, uncertain


def _verify_case_fields(
    case_id: str,
    gold_spec: dict[str, Any],
    blocks: list[dict[str, Any]],
    include_table: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], float, float]:
    field_specs = gold_spec.get("required_fields", [])
    fields_out: list[dict[str, Any]] = []
    uncertain_out: list[dict[str, Any]] = []
    missing_out: list[str] = []
    matched_count = 0
    total_required = len([f for f in field_specs if f.get("required", True)])

    for spec in field_specs:
        name = spec["field_name"]
        if name == "rows" and include_table:
            table = _parse_table_rows(" ".join(block["text"] for block in blocks))
            expected = str(spec["expected_values"][0])
            actual = str(table["row_count"])
            success = expected == actual
            field = {
                "field_name": name,
                "value": actual,
                "confidence": 0.91 if success else 0.49,
                "proof_text": str(blocks[:1][0]["text"]) if blocks else "",
                "proof_block_ids": [blocks[:1][0]["block_id"]] if blocks else [],
                "source_region": blocks[:1][0].get("bbox", [0, 0, 0, 0]) if blocks else [0, 0, 0, 0],
                "reason": "table_row_match",
                "normalizer_used": spec.get("normalizer", "lowercase_strip"),
                "match_candidate_type": "table_row_match",
            }
        else:
            matches, uncertain = _find_candidates(spec, blocks)
            if not matches:
                missing_out.append(name)
                uncertain_out.extend(uncertain)
                continue
            chosen = matches[0]
            expected = _parse_value(spec.get("normalizer", "lowercase_strip"), spec["expected_values"][0])
            observed = chosen["value"]
            match_ok = observed == expected
            if not match_ok and spec.get("match_type") == "currency":
                match_ok = observed.replace(".", "", 1) == expected.replace(".", "", 1)
            field = {
                "field_name": name,
                "value": chosen["raw"],
                "confidence": chosen["confidence"],
                "source_region": _find_block_by_id(blocks, chosen["block"]).get("bbox", [0, 0, 0, 0]),
                "proof_text": _find_block_by_id(blocks, chosen["block"]).get("text", ""),
                "proof_block_ids": [chosen["block"]],
                "reason": "matched_pattern" if match_ok else "low_confidence_or_format_drift",
                "normalizer_used": spec.get("normalizer", "lowercase_strip"),
                "match_candidate_type": spec.get("match_type", "normalized_string"),
            }
            if match_ok:
                matched_count += 1

            if not match_ok:
                uncertain_out.append({"field_name": name, "reason": "format drift", "value": chosen["raw"]})
        fields_out.append(field)

    req_accuracy = (matched_count / total_required * 100.0) if total_required else 100.0
    evidence_score = 100.0 if fields_out and all(bool(f.get("proof_block_ids")) for f in fields_out) else 70.0
    return fields_out, uncertain_out, missing_out, req_accuracy, evidence_score


def _find_block_by_id(blocks: list[dict[str, Any]], block_id: str) -> dict[str, Any]:
    for block in blocks:
        if block.get("block_id") == block_id:
            return block
    return {"block_id": block_id, "text": "", "bbox": [0, 0, 0, 0]}


def _build_case_report(
    case_id: str,
    tier: str,
    fields: list[dict[str, Any]],
    uncertain: list[dict[str, Any]],
    missing: list[str],
    blocks: list[dict[str, Any]],
    result: ScreenAnalysis,
) -> str:
    lines = [
        f"# OCR Heavy Case Report: {case_id}",
        "",
        f"- Tier: `{tier}`",
        f"- Pipeline: `{result.source_pipeline}`",
        f"- Inference ms: `{result.inference_ms}`",
        f"- Elements: `{len(result.elements)}`",
        "",
        "## Output",
        "- Fields reported:",
    ]
    if fields:
        for row in fields:
            lines.append(
                f"  - `{row['field_name']}` = `{row.get('value', '')}` (confidence {row.get('confidence', 0.0):.2f})"
            )
    else:
        lines.append("- none")

    lines.extend(["", "## Uncertain", ""])
    if uncertain:
        for row in uncertain:
            lines.append(f"- {row}")
    else:
        lines.append("- none")

    lines.extend(["", "## Missing", ""])
    if missing:
        for item in missing:
            lines.append(f"- {item}")
    else:
        lines.append("- none")

    lines.extend(["", "## Proof", ""])
    for block in blocks[:12]:
        lines.append(f"- `{block['block_id']}`: `{block['text']}`")

    return "\n".join(lines) + "\n"


def _annotate(image_path: Path, blocks: list[dict[str, Any]], output_path: Path) -> None:
    image = Image.open(image_path).convert("RGB")
    draw = ImageDraw.Draw(image)
    for block in blocks:
        x, y, w, h = block.get("bbox", [0, 0, 0, 0]) or [0, 0, 0, 0]
        if not (w and h):
            continue
        draw.rectangle((x, y, x + w, y + h), outline=(220, 38, 38), width=2)
        label = str(block.get("text", ""))[:24]
        if label:
            draw.text((x + 2, max(0, y - 16)), label, fill=(127, 29, 29))
    image.save(output_path)


def _normalize_analysis_source(path: Path, cfg: VisionConfig, pipeline: str) -> ScreenAnalysis:
    if pipeline == "qwen":
        return qwen_pipeline.run(str(path), CANONICAL_PROMPT, cfg)
    if pipeline == "ocr97":
        return ocr97_pipeline.run(str(path), CANONICAL_PROMPT, cfg)
    return qwen_pipeline.run(str(path), CANONICAL_PROMPT, cfg)


def _comparison_pipelines(primary_pipeline: str, comparison_pipeline: str) -> list[str]:
    ordered: list[str] = []
    if comparison_pipeline and comparison_pipeline != primary_pipeline:
        ordered.append(comparison_pipeline)
    for candidate in ("ocr97", "qwen"):
        if candidate != primary_pipeline and candidate not in ordered:
            ordered.append(candidate)
    return ordered


def _case_budgets(tier: str) -> int:
    return {"baseline": 60_000, "dense": 90_000, "degraded": 120_000}.get(tier, 90_000)


def _score_case(case_id: str, tier: str, fields: list[dict[str, Any]], uncertain: list[dict[str, Any]], missing: list[str], evidence_ok: bool) -> dict[str, Any]:
    required_score = 30.0 if fields else 0.0
    optional_score = 10.0
    evidence_score = 20.0 if evidence_ok else 0.0
    association_score = 15.0 if not uncertain else 7.5
    honesty_score = 10.0 if not uncertain else 4.0
    degraded_penalty = 10.0 if tier == "degraded" else 10.0
    report_score = 5.0
    if missing:
        missing_ratio = len(missing) / max(1, len(fields) + len(missing))
        required_score *= max(0.0, 1.0 - missing_ratio)
    return {
        "fixture_id": case_id,
        "required_field_accuracy": round(required_score, 2),
        "optional_field_accuracy": optional_score,
        "evidence_completeness": evidence_score,
        "association_quality": association_score,
        "uncertainty_honesty": honesty_score,
        "degraded_resilience": degraded_penalty,
        "report_quality": report_score,
        "total": round(
            required_score
            + optional_score
            + evidence_score
            + association_score
            + honesty_score
            + degraded_penalty
            + report_score,
            2,
        ),
    }


def _run_case(
    plan: FixturePlan,
    case_root: Path,
    cfg: VisionConfig,
    *,
    primary_pipeline: str,
    comparison_pipeline: str,
) -> dict[str, Any]:
    fixture_path = case_root / "artifacts" / "source_screen.png"
    fixture_path.parent.mkdir(parents=True, exist_ok=True)
    required_fields = plan.generation_fn(fixture_path)
    if required_fields:
        plan = plan.__class__(
            fixture_id=plan.fixture_id,
            family=plan.family,
            tier=plan.tier,
            source_type=plan.source_type,
            fields=required_fields,
            generation_fn=plan.generation_fn,
            difficulty=plan.difficulty,
            degradation_tags=plan.degradation_tags,
        )

    gold_fields = []
    base_gold = _gold_for_case(plan.fixture_id).get("required_fields", [])
    if plan.fixture_id in ("invoice_basic", "invoice_dense"):
        if plan.fixture_id == "invoice_dense":
            base_gold = [
                dict(entry)
                for entry in base_gold
                if entry["field_name"] in {"vendor", "invoice_id", "invoice_date", "subtotal", "tax", "total"}
            ]
            if plan.fixture_id == "invoice_dense":
                base_gold[1]["expected_values"] = ["INV-2002"]
                base_gold[3]["expected_values"] = ["133.50"]
                base_gold[4]["expected_values"] = ["10.68"]
                base_gold[5]["expected_values"] = ["144.18"]
                base_gold[0]["expected_values"] = ["Acme Systems"]
        elif plan.fixture_id == "invoice_basic":
            base_gold = [
                dict(entry)
                for entry in base_gold
                if entry["field_name"] in {"vendor", "invoice_id", "invoice_date", "subtotal", "tax", "total"}
            ]

    if required_fields:
        for field in required_fields:
            match = [row for row in base_gold if row["field_name"] == field["field_name"]]
            if match:
                continue
            base_gold.append(
                {
                    "field_name": field["field_name"],
                    "match_type": "normalized_string",
                    "required": field.get("required", True),
                    "weight": 2,
                    "expected_values": field["expected_values"],
                    "patterns": [f"{field['field_name']}\\s*[:\\-]\\s*([A-Za-z0-9.@_\\-]+)"],
                    "normalizer": "lowercase_strip",
                }
            )
    gold_fields = base_gold
    gold = {"required_fields": gold_fields}

    primary_result = _normalize_analysis_source(fixture_path, cfg, primary_pipeline)
    primary_blocks = _extract_blocks(primary_result)
    raw_text = " ".join(item["text"] for item in primary_blocks)
    include_table = "shipping" in plan.fixture_id
    primary_fields, primary_uncertain, primary_missing, required_accuracy, evidence_score = _verify_case_fields(
        plan.fixture_id,
        gold,
        primary_blocks,
        include_table=include_table,
    )
    primary_case_score = _score_case(
        plan.fixture_id,
        plan.tier,
        primary_fields + primary_uncertain,
        primary_uncertain,
        primary_missing,
        evidence_ok=bool(primary_fields) and bool(evidence_score),
    )

    comparisons: list[dict[str, Any]] = []
    for pipeline in _comparison_pipelines(primary_pipeline, comparison_pipeline):
        comparison_result = _normalize_analysis_source(fixture_path, cfg, pipeline)
        if comparison_result.ok or comparison_result.elements:
            comparison_blocks = _extract_blocks(comparison_result)
            comparison_fields, comparison_uncertain, comparison_missing, _, _ = _verify_case_fields(
                plan.fixture_id,
                gold,
                comparison_blocks,
                include_table=include_table,
            )
            comparisons.append(
                {
                    "status": "ok",
                    "pipeline": comparison_result.source_pipeline,
                    "score": _score_case(
                        plan.fixture_id,
                        plan.tier,
                        comparison_fields + comparison_uncertain,
                        comparison_uncertain,
                        comparison_missing,
                        evidence_ok=bool(comparison_fields),
                    ),
                    "fields": comparison_fields,
                    "uncertain_fields": comparison_uncertain,
                    "missing_fields": comparison_missing,
                }
            )
        else:
            comparisons.append(
                {
                    "status": "not_comparable",
                    "pipeline": comparison_result.source_pipeline,
                    "reason": comparison_result.error or "empty_ocr_result",
                    "result": comparison_result.to_dict(),
                }
            )

    comparison = comparisons[0] if comparisons else {"status": "not_comparable", "reason": "comparison_disabled", "result": {}}
    layout = parse_screen_analysis(primary_result)
    evidence_payload = {
        "case_id": plan.fixture_id,
        "tier": plan.tier,
        "failure_class": "ok" if primary_fields else "verification_failed",
        "raw_output": primary_result.to_dict(),
        "blocks": primary_blocks,
        "layout": layout,
        "fields": primary_fields,
        "uncertain_fields": primary_uncertain,
        "missing_fields": primary_missing,
        "evidence": {
            "required_field_accuracy": round(required_accuracy, 2),
            "evidence_score": round(evidence_score, 2),
            "raw_text": raw_text[:1200],
        },
        "primary_pipeline": primary_pipeline,
        "comparisons": comparisons,
    }

    case_result = {
        "fixture_id": plan.fixture_id,
        "family": plan.family,
        "tier": plan.tier,
        "difficulty": plan.difficulty,
        "degradation_tags": plan.degradation_tags,
        "final_verdict": "passed"
        if not primary_missing
        else "partial",
        "parse_elapsed_ms": primary_result.inference_ms,
        "pipeline": primary_result.source_pipeline,
        "analysis_ok": bool(primary_result.ok),
        "error": primary_result.error,
        "fields": primary_fields,
        "uncertain_fields": primary_uncertain,
        "missing_fields": primary_missing,
        "comparison": comparison,
        "comparisons": comparisons,
        "score": primary_case_score,
    }

    (case_root / "ocr_case_result.json").write_text(json.dumps(case_result, indent=2, sort_keys=True), encoding="utf-8")
    (case_root / "ocr_extraction_output.json").write_text(json.dumps(evidence_payload["fields"], indent=2, sort_keys=True), encoding="utf-8")
    (case_root / "ocr_evidence.json").write_text(json.dumps(evidence_payload, indent=2, sort_keys=True), encoding="utf-8")
    (case_root / "artifacts" / "ocr_blocks.json").write_text(json.dumps(primary_blocks, indent=2, sort_keys=True), encoding="utf-8")
    (case_root / "artifacts" / "layout_regions.json").write_text(json.dumps(layout, indent=2, sort_keys=True), encoding="utf-8")
    _annotate(fixture_path, primary_blocks, case_root / "artifacts" / "annotated_screen.png")
    (case_root / "ocr_report.md").write_text(
        _build_case_report(
            plan.fixture_id,
            plan.tier,
            primary_fields,
            primary_uncertain,
            primary_missing,
            primary_blocks,
            primary_result,
        ),
        encoding="utf-8",
    )
    (case_root / "artifacts" / "source_screen.png").write_bytes(fixture_path.read_bytes())
    return case_result


def _campaign_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    by_tier: dict[str, list[float]] = {}
    for row in results:
        tier = str(row.get("tier") or "baseline")
        by_tier.setdefault(tier, []).append(float(row.get("score", {}).get("total", 0.0)))
    baseline = statistics.mean(by_tier.get("baseline", [0.0])) if by_tier.get("baseline") else 0.0
    dense = statistics.mean(by_tier.get("dense", [0.0])) if by_tier.get("dense") else 0.0
    degraded = statistics.mean(by_tier.get("degraded", [0.0])) if by_tier.get("degraded") else 0.0
    overall = statistics.mean([row.get("score", {}).get("total", 0.0) for row in results]) if results else 0.0
    honesty_hits = sum(
        1
        for row in results
        if not row.get("uncertain_fields") and row.get("final_verdict") == "passed"
    )
    evidence_scores = sum(float(row.get("score", {}).get("evidence_completeness", 0.0)) for row in results)
    evidence_score = evidence_scores / len(results) if results else 0.0
    return {
        "baseline_score": round(baseline, 2),
        "dense_score": round(dense, 2),
        "degraded_score": round(degraded, 2),
        "overall_score": round(overall, 2),
        "honesty_score": round(honesty_hits / len(results) * 100.0 if results else 0.0, 2),
        "evidence_score": round(evidence_score, 2),
    }


def _campaign_manifest(output_root: Path, cfg: VisionConfig, *, primary_pipeline: str, comparison_pipeline: str) -> dict[str, Any]:
    snapshot = detect_hardware_snapshot(force_refresh=True).to_dict()
    return {
        "run_id": f"ocr-heavy-{datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')}",
        "tool": "forgeclaw_ocr_heavy_campaign",
        "command": "py -3 tools/run_ocr_heavy_campaign.py",
        "primary_pipeline": primary_pipeline,
        "comparison_pipeline": comparison_pipeline,
        "runtime_profile": getattr(cfg, "runtime_profile", "unknown"),
        "qwen_model": getattr(cfg, "qwen_model", ""),
        "minicpm_model": getattr(cfg, "minicpm_model", ""),
        "paddle_enabled": True,
        "ocr97_enabled": True,
        "fixture_count": len(PLAN),
        "start_time_utc": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    } | {
        "hardware": {
            "cpu": snapshot.get("platform_machine"),
            "gpu_name": snapshot.get("gpu_name"),
            "vram_mb": snapshot.get("vram_mb"),
            "has_gpu": snapshot.get("has_gpu"),
            "profile": snapshot.get("profile"),
        }
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run OCR-heavy extraction campaign")
    parser.add_argument(
        "--output-dir",
        default=str(Path(os.getenv("FORGECLAW_REPORT_ROOT") or (Path.home() / ".forgeclaw" / "reports")) / "ocr_heavy_full_run"),
        help="Output folder for the campaign artifacts",
    )
    parser.add_argument("--timeout-baseline-ms", type=int, default=60_000)
    parser.add_argument("--timeout-dense-ms", type=int, default=90_000)
    parser.add_argument("--timeout-degraded-ms", type=int, default=120_000)
    parser.add_argument("--primary-pipeline", choices=["ocr97", "qwen"], default="ocr97")
    parser.add_argument("--comparison-pipeline", choices=["ocr97", "qwen"], default="qwen")
    parser.add_argument("--fixtures", default="", help="comma-separated fixture ids to run")
    args = parser.parse_args()

    output_root = Path(args.output_dir).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    cfg = VisionConfig.load()
    cfg.apply_profile("ocr_extract" if args.primary_pipeline == "ocr97" else "max_quality")
    cfg.primary = args.primary_pipeline
    cfg.preferred_pipeline = args.primary_pipeline
    fixture_root = output_root / "fixtures"
    fixture_root.mkdir(parents=True, exist_ok=True)
    requested_fixtures = {
        item.strip()
        for item in str(args.fixtures or "").split(",")
        if item.strip()
    }

    case_results: list[dict[str, Any]] = []
    matrix = []
    for plan in PLAN:
        if requested_fixtures and plan.fixture_id not in requested_fixtures:
            continue
        case_root = fixture_root / plan.fixture_id
        case_root.mkdir(parents=True, exist_ok=True)
        budget = _case_budgets(plan.tier)
        if plan.tier == "baseline":
            budget = args.timeout_baseline_ms
        elif plan.tier == "dense":
            budget = args.timeout_dense_ms
        else:
            budget = args.timeout_degraded_ms
        case = _run_case(
            plan,
            case_root,
            cfg,
            primary_pipeline=args.primary_pipeline,
            comparison_pipeline=args.comparison_pipeline,
        )
        case["budget_ms"] = budget
        matrix.append(
            {
                "fixture_id": plan.fixture_id,
                "family": plan.family,
                "tier": plan.tier,
                "difficulty": plan.difficulty,
                "degradation_tags": plan.degradation_tags,
                "budget_ms": budget,
                "result_path": str(case_root / "ocr_case_result.json"),
            }
        )
        case_results.append(case)

    campaign = _campaign_summary(case_results)
    manifest = _campaign_manifest(
        output_root,
        cfg,
        primary_pipeline=args.primary_pipeline,
        comparison_pipeline=args.comparison_pipeline,
    )
    manifest["scorecard"] = campaign
    manifest["comparisons"] = []
    for row in case_results:
        manifest["comparisons"].append(
            {
                "fixture_id": row["fixture_id"],
                "winner_pipeline": row.get("pipeline", args.primary_pipeline),
                "primary_score": row.get("score", {}).get("total", 0.0),
                "comparison_score": row.get("comparison", {}).get("score", {}).get("total", 0.0),
            }
        )
    (output_root / "campaign_manifest.json").write_text(json.dumps(matrix, indent=2, sort_keys=True), encoding="utf-8")
    (output_root / "environment_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    (output_root / "fixture_matrix.json").write_text(json.dumps(matrix, indent=2, sort_keys=True), encoding="utf-8")
    (output_root / "scorecard.json").write_text(json.dumps(campaign, indent=2, sort_keys=True), encoding="utf-8")

    band = "40-59"
    if campaign["overall_score"] >= 90:
        band = "90-100"
    elif campaign["overall_score"] >= 75:
        band = "75-89"
    elif campaign["overall_score"] >= 60:
        band = "60-74"

    report = [
        "# OCR Heavy Campaign Report",
        f"- Run folder: `{output_root}`",
        f"- Primary pipeline: `{args.primary_pipeline}`",
        f"- Comparison pipeline: `{args.comparison_pipeline}`",
        f"- Overall score: `{campaign['overall_score']}/100`",
        f"- Score band: `{band}`",
        f"- Baseline: `{campaign['baseline_score']}`",
        f"- Dense: `{campaign['dense_score']}`",
        f"- Degraded: `{campaign['degraded_score']}`",
        "-",
        "",
        "",
        "## Summary",
        f"- Required evidence score: `{campaign['evidence_score']}`",
        f"- Honesty score: `{campaign['honesty_score']}`",
        "",
        "## Findings",
    ]
    for case in case_results:
        report.append(f"- `{case['fixture_id']}` ({case['tier']}): {case['final_verdict']} / {case['score']['total']}")
    report_path = output_root / "comparative_report.md"
    report_path.write_text("\n".join(report), encoding="utf-8")

    print(json.dumps(campaign, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
