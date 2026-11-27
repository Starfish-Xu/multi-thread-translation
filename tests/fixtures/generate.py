from __future__ import annotations

import io
import sys
from pathlib import Path

import pymupdf as fitz
from PIL import Image, ImageDraw


def small(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((54, 66), "Chapter 1. Reading a flow sensor", fontsize=20)
        page.insert_text((54, 132), "Calibrate the flow sensor before taking a reading.")
        page.insert_text((54, 166), "Keep the inlet dry during calibration.")
        page.insert_text((318, 132), "Record the volume after the buzzer sounds.")
        page.insert_text((318, 166), "A wet inlet can cause an unstable reading.")
        page.insert_text((55, 728), "Note. Repeat the measurement if the reading varies.", fontsize=8)
        page = doc.new_page(width=612, height=792)
        page.insert_text((54, 68), "Chapter 2. Controlled measurements", fontsize=20)
        page.insert_text((54, 114), "Example 2.1. Inspecting the reading", fontsize=14)
        page.insert_text((54, 147), "The sensor reports 12.5 mL only if the valve is open.")
        page.insert_text((54, 173), "The working relation is shown below.")
        page.insert_text((74, 201), "Q = V / t")
        page.insert_text((54, 228), "Table 2.1. Control values")
        shape = page.new_shape()
        xs, ys = (54, 252, 510), (245, 280, 315, 350)
        for x in xs:
            shape.draw_line((x, ys[0]), (x, ys[-1]))
        for y in ys:
            shape.draw_line((xs[0], y), (xs[-1], y))
        shape.finish(color=(0, 0, 0), width=0.85)
        shape.commit()
        for row, values in enumerate((("Parameter", "Value"), ("Volume", "12.5 mL"), ("Temperature", "299 K"))):
            for col, value in enumerate(values):
                page.insert_text((xs[col] + 22, ys[row] + 23), value)
        page.insert_text((54, 405), "Answer. Close the valve after recording the value.")
        page = doc.new_page(width=612, height=792)
        page.insert_text((54, 66), "Chapter 3. Sensor layout", fontsize=20)
        drawing = Image.new("RGB", (720, 290), (236, 241, 245))
        pen = ImageDraw.Draw(drawing)
        pen.rounded_rectangle((176, 80, 530, 214), radius=20, fill=(70, 108, 136), outline=(30, 53, 70), width=4)
        pen.line([(50, 147), (175, 147)], fill=(25, 71, 108), width=8)
        pen.line([(530, 147), (665, 147)], fill=(25, 71, 108), width=8)
        pen.text((55, 106), "INLET", fill=(22, 42, 60), font_size=26)
        pen.text((558, 106), "OUTLET", fill=(22, 42, 60), font_size=26)
        stream = io.BytesIO()
        drawing.save(stream, "PNG")
        page.insert_image(fitz.Rect(54, 110, 512, 296), stream=stream.getvalue())
        page.insert_text((54, 316), "Figure 3.1. The sensor body has two flow ports.")
        page.insert_text((54, 379), "Flow moves from the inlet to the outlet.")
        page.draw_rect(fitz.Rect(104, 440, 210, 493), color=(0.1, 0.4, 0.6), fill=(0.78, 0.87, 0.93), width=2)
        page.insert_text((54, 519), "Figure 3.2. The status panel is shown as a blue rectangle.")
        doc.set_toc([[1, "Reading a flow sensor", 1], [1, "Controlled measurements", 2], [1, "Sensor layout", 3]])
        doc.save(path, garbage=3, deflate=True)
    return path


def capacity(path: Path, count: int = 1003) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as doc:
        for index in range(count):
            page = doc.new_page(width=450, height=570)
            page.insert_text((32, 85), f"Page {index + 1}. The bench reading remained at 12.5 mL.")
        doc.set_toc([[1, f"Section {offset + 1}", offset + 1] for offset in range(0, count, 50)])
        doc.save(path, garbage=3, deflate=True)
    return path


if __name__ == "__main__":
    root = Path(sys.argv[1])
    small(root / "sensor-reference.pdf")
    if len(sys.argv) > 2:
        capacity(root / "capacity-1003.pdf")
