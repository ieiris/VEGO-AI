"""
Agent3Tab.py — Native PySide6 Compliance Visualizer & Interactive Human Involvement Editor.

Integrates visualize_compliance.py capabilities natively inside the master PySide6 app:
  - PlantUML model code & async diagram viewer with zoom controls.
  - Interactive compliance vector tree/table with status color-coding.
  - Details panel for guidelines, evidence, notes, and case score summaries.
  - Human Involvement Controls (3.3): Update compliance status, feedback notes, scoring weights,
    map uncovered fragments, unmap fragments, and auto-save changes back to pipeline_state.json.
"""

from __future__ import annotations

import copy
import csv
import json
import os
import re
import urllib.request
import zlib
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_GUI_DIR = Path(__file__).resolve().parent.parent
_CONTROLLER_DIR = _GUI_DIR / "Controller"
_MODEL_DIR = _GUI_DIR / "Model"
for _p in (_CONTROLLER_DIR, _MODEL_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agent_controllers import Agent3Controller


from PySide6.QtCore import QByteArray, QItemSelection, QItemSelectionModel, QTimer, Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont, QImage, QKeySequence, QPainter, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from action_logger import log_action, log_change, set_log_output_dir


_START_UML_RE = re.compile(r"^\s*@start\w+\b", re.IGNORECASE)
_END_UML_RE = re.compile(r"^\s*@end\w+\b", re.IGNORECASE)


def split_puml_diagrams(text: str) -> list[str]:
    """Split a PlantUML source string into individual @start...@end diagram blocks.

    Returns a list of non-empty diagram strings in document order.
    If the text contains no @start... directives, returns [cleaned_text].
    """
    if not text or not text.strip():
        return []

    lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
    blocks: list[str] = []
    current: list[str] | None = None

    for line in lines:
        if _START_UML_RE.match(line):
            if current:
                block_text = "\n".join(current).strip()
                if block_text:
                    blocks.append(block_text)
            current = [line]
        elif _END_UML_RE.match(line):
            if current is not None:
                current.append(line)
                block_text = "\n".join(current).strip()
                if block_text:
                    blocks.append(block_text)
                current = None
        else:
            if current is not None:
                current.append(line)

    if current:
        block_text = "\n".join(current).strip()
        if block_text:
            blocks.append(block_text)

    if blocks:
        return blocks

    cleaned = "\n".join(lines).strip()
    return [cleaned] if cleaned else []


def extract_puml_title(block: str, index: int) -> str:
    """Extract a human-readable title from a single PlantUML block."""
    for line in block.splitlines():
        m = re.match(r"^\s*title\s+(.+)$", line, re.IGNORECASE)
        if m:
            title = m.group(1).strip()
            if title:
                return title
    for line in block.splitlines():
        m = re.match(r"^\s*@start\w+\s+(.+)$", line, re.IGNORECASE)
        if m:
            name = m.group(1).strip()
            if name:
                return name
    return f"Diagram {index + 1}"


class PlantUMLDiagramWorker(QThread):
    """Asynchronously fetches PlantUML diagram(s) with multi-tier failover and error recovery.

    Supports files containing multiple @startuml...@enduml blocks by rendering each
    diagram independently (in parallel) and returning them in document order.

    If a 400 Bad Request or syntax error occurs on annotated PUML, it automatically
    sanitizes the code, strips conflicting annotations, and retries across Kroki and
    official PlantUML servers until a valid diagram is produced.
    """

    images_loaded = Signal(int, list)
    error = Signal(int, str)

    def __init__(
        self,
        puml_text: str,
        raw_puml_text: str | None = None,
        request_id: int = 0,
        parent=None,
    ):
        super().__init__(parent)
        self.puml_text = puml_text
        self.raw_puml_text = raw_puml_text or puml_text
        self.request_id = request_id
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True
        self.requestInterruption()

    def _is_cancelled(self) -> bool:
        return self._cancelled or self.isInterruptionRequested()

    def _render_single_diagram(self, puml_text: str, raw_puml_text: str) -> bytes | None:
        """Render a single PlantUML diagram block with progressive failover candidates."""
        if self._is_cancelled():
            return None

        # Prepare progressive candidate texts:
        # Candidate 1: Annotated text as requested
        # Candidate 2: Sanitized text (clean delimiters & markdown fences)
        # Candidate 3: Clean text stripped of injected colors / legend
        # Candidate 4: Normalized raw model text
        candidates: list[str] = []

        c1 = puml_text.strip()
        if c1:
            candidates.append(c1)

        c2 = self._sanitize_puml(c1)
        if c2 and c2 not in candidates:
            candidates.append(c2)

        c3 = self._strip_annotations(raw_puml_text or c1)
        c3 = self._sanitize_puml(c3)
        if c3 and c3 not in candidates:
            candidates.append(c3)

        c4 = self._strip_annotations(c1)
        if c4 and c4 not in candidates:
            candidates.append(c4)

        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            for puml in candidates:
                if self._is_cancelled():
                    return None
                raw_bytes = self._try_render_all_endpoints(puml)
                if self._is_cancelled():
                    return None
                if raw_bytes:
                    return raw_bytes

            if attempt < max_attempts and not self._is_cancelled():
                self.msleep(300 * attempt)

        return None

    def run(self):
        if self._is_cancelled():
            return
        if not self.puml_text or not self.puml_text.strip():
            self.error.emit(self.request_id, "No model text provided.")
            return

        diagrams = split_puml_diagrams(self.puml_text)
        if not diagrams:
            self.error.emit(self.request_id, "No model text provided.")
            return

        raw_diagrams = split_puml_diagrams(self.raw_puml_text)

        if len(diagrams) == 1:
            raw_block = raw_diagrams[0] if raw_diagrams else diagrams[0]
            raw_bytes = self._render_single_diagram(diagrams[0], raw_block)
            if self._is_cancelled():
                return
            if raw_bytes:
                self.images_loaded.emit(self.request_id, [QByteArray(raw_bytes)])
                return
            self.error.emit(
                self.request_id,
                "Rendering failed after retries: Unable to fetch diagram from rendering servers.",
            )
            return

        # Multiple diagrams: render each diagram independently in parallel and preserve order
        paired_inputs = [
            (
                diag,
                raw_diagrams[idx] if len(raw_diagrams) == len(diagrams) else diag,
            )
            for idx, diag in enumerate(diagrams)
        ]

        results: list[bytes | None] = [None] * len(paired_inputs)
        max_workers = min(4, len(paired_inputs))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(self._render_single_diagram, d_text, r_text): idx
                for idx, (d_text, r_text) in enumerate(paired_inputs)
            }
            for fut, idx in futures.items():
                if self._is_cancelled():
                    return
                try:
                    results[idx] = fut.result()
                except Exception:
                    results[idx] = None

        if self._is_cancelled():
            return

        if not any(results):
            self.error.emit(
                self.request_id,
                "Rendering failed after retries: Unable to fetch diagrams from rendering servers.",
            )
            return

        payloads = [QByteArray(b) if b else None for b in results]
        self.images_loaded.emit(self.request_id, payloads)

    @staticmethod
    def _is_plantuml_error_svg(data: bytes) -> bool:
        """Detect PlantUML.com HTTP-200 error SVGs so the worker falls back to clean PUML."""
        return b"Syntax Error" in data or b"[From string (line" in data

    def _try_render_all_endpoints(self, text: str) -> bytes | None:
        """Try rendering a given PUML text against Kroki.io and PlantUML.com endpoints."""
        if self._is_cancelled():
            return None
        utf8_data = text.encode("utf-8")

        # 1. Kroki.io SVG (POST)
        try:
            req = urllib.request.Request(
                "https://kroki.io/plantuml/svg",
                data=utf8_data,
                headers={
                    "Content-Type": "text/plain; charset=utf-8",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VEGO-AI",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = resp.read()
            if data and len(data) > 20:
                return data
        except Exception:
            pass

        if self._is_cancelled():
            return None

        # 2. Kroki.io PNG (POST)
        try:
            req = urllib.request.Request(
                "https://kroki.io/plantuml/png",
                data=utf8_data,
                headers={
                    "Content-Type": "text/plain; charset=utf-8",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VEGO-AI",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = resp.read()
            if data and len(data) > 20:
                return data
        except Exception:
            pass

        if self._is_cancelled():
            return None

        # 3. Official PlantUML.com SVG (GET)
        enc = self._encode_plantuml(text)
        try:
            url = f"https://www.plantuml.com/plantuml/svg/{enc}"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VEGO-AI"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = resp.read()
            if data and len(data) > 20 and not self._is_plantuml_error_svg(data):
                return data
        except Exception:
            pass

        if self._is_cancelled():
            return None

        # 4. Official PlantUML.com PNG (GET)
        try:
            url = f"https://www.plantuml.com/plantuml/png/{enc}"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VEGO-AI"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = resp.read()
            if data and len(data) > 20 and not self._is_plantuml_error_svg(data):
                return data
        except Exception:
            pass

        # 5. Alternate mirrors (HTTP / PlantText)
        for host in ["http://www.plantuml.com/plantuml/svg", "https://planttext.com/api/plantuml/svg"]:
            if self._is_cancelled():
                return None
            try:
                url = f"{host}/{enc}"
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VEGO-AI"},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = resp.read()
                if data and len(data) > 20:
                    return data
            except Exception:
                pass

        return None

    @staticmethod
    def _sanitize_puml(text: str) -> str:
        """Strip markdown wrappers and ensure proper @startuml / @enduml boundaries."""
        lines = []
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("```"):
                continue
            lines.append(line)
        cleaned = "\n".join(lines).strip()
        if not _START_UML_RE.match(cleaned):
            cleaned = "@startuml\n" + cleaned
        if not re.search(r"@end\w+\s*$", cleaned, re.IGNORECASE):
            cleaned = cleaned + "\n@enduml"
        return cleaned

    @staticmethod
    def _strip_annotations(text: str) -> str:
        """Strip color tags, legend blocks, and highlight styling to recover clean PUML."""
        lines = []
        in_legend = False
        for line in text.splitlines():
            s = line.strip().lower()
            if s.startswith("legend") or s.startswith("endlegend"):
                in_legend = s.startswith("legend")
                continue
            if in_legend:
                continue
            clean_line = re.sub(r'#(?:C8E6C9|FFB74D|FFCDD2|c8e6c9|ffb74d|ffcdd2|green|orange|red)\b', '', line)
            lines.append(clean_line)
        return "\n".join(lines)

    @staticmethod
    def _encode_plantuml(text: str) -> str:
        """Encode text using standard PlantUML 64-character alphabet deflate."""
        c = zlib.compress(text.encode("utf-8"), 9)[2:-4]
        alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-_"
        res = []
        i = 0
        while i < len(c):
            rem = len(c) - i
            if rem >= 3:
                b1, b2, b3 = c[i], c[i + 1], c[i + 2]
                res.append(alphabet[b1 >> 2])
                res.append(alphabet[((b1 & 3) << 4) | (b2 >> 4)])
                res.append(alphabet[((b2 & 15) << 2) | (b3 >> 6)])
                res.append(alphabet[b3 & 63])
                i += 3
            elif rem == 2:
                b1, b2 = c[i], c[i + 1]
                res.append(alphabet[b1 >> 2])
                res.append(alphabet[((b1 & 3) << 4) | (b2 >> 4)])
                res.append(alphabet[(b2 & 15) << 2])
                i += 2
            elif rem == 1:
                b1 = c[i]
                res.append(alphabet[b1 >> 2])
                res.append(alphabet[(b1 & 3) << 4])
                i += 1
        return "".join(res)


class ScoringSchemaDialog(QDialog):
    """Dialog to update scoring weights for Satisfied, Partially-Satisfied, and Not-Satisfied."""

    def __init__(self, sat_w: float = 1.0, part_w: float = 0.5, not_w: float = 0.0, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Scoring Schema Weights (3.3)")
        self.resize(360, 200)

        form = QFormLayout(self)

        self.sat_spin = QDoubleSpinBox()
        self.sat_spin.setRange(0.0, 10.0)
        self.sat_spin.setSingleStep(0.1)
        self.sat_spin.setValue(sat_w)

        self.part_spin = QDoubleSpinBox()
        self.part_spin.setRange(0.0, 10.0)
        self.part_spin.setSingleStep(0.1)
        self.part_spin.setValue(part_w)

        self.not_spin = QDoubleSpinBox()
        self.not_spin.setRange(0.0, 10.0)
        self.not_spin.setSingleStep(0.1)
        self.not_spin.setValue(not_w)

        form.addRow("Satisfied Weight:", self.sat_spin)
        form.addRow("Partially-Satisfied Weight:", self.part_spin)
        form.addRow("Not-Satisfied Weight:", self.not_spin)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def get_weights(self) -> tuple[float, float, float]:
        return self.sat_spin.value(), self.part_spin.value(), self.not_spin.value()


# ---------------------------------------------------------------------------
# Material Design 3 (M3) Design Tokens & Component Helpers
# ---------------------------------------------------------------------------

_M3_PRIMARY            = "#1A73E8"
_M3_PRIMARY_HOVER      = "#1557B0"
_M3_PRIMARY_PRESSED    = "#124896"
_M3_ON_PRIMARY         = "#FFFFFF"
_M3_PRIMARY_CONTAINER  = "#D3E3FD"
_M3_ON_PRIMARY_CONT    = "#041E49"

_M3_SECONDARY_CONT     = "#E8EDF5"
_M3_SECONDARY_HOVER    = "#DCE4F0"
_M3_SECONDARY_PRESSED  = "#CEDAE9"
_M3_ON_SECONDARY_CONT  = "#1D2939"

_M3_SURFACE_CONTAINER  = "#F3F6FC"
_M3_SURFACE_LOWEST     = "#FFFFFF"
_M3_ON_SURFACE         = "#1F1F1F"
_M3_ON_SURFACE_VARIANT = "#444746"
_M3_OUTLINE            = "#74777F"
_M3_OUTLINE_VARIANT    = "#D0D7DE"

_M3_SUCCESS            = "#146C2E"
_M3_SUCCESS_CONTAINER  = "#C4EED0"
_M3_ON_SUCCESS_CONT    = "#072711"
_M3_WARNING            = "#B06000"
_M3_ERROR              = "#B3261E"
_M3_ERROR_CONTAINER    = "#F9DEDC"


def _m3_divider() -> QFrame:
    """Create a subtle Material Design 3 vertical hairline divider."""
    line = QFrame()
    line.setFrameShape(QFrame.VLine)
    line.setFixedWidth(1)
    line.setFixedHeight(20)
    line.setStyleSheet(f"background-color: {_M3_OUTLINE_VARIANT}; border: none;")
    return line


def _m3_surface_card(radius: int = 12) -> QFrame:
    """Create a Material Design 3 tonal surface container card."""
    card = QFrame()
    card.setObjectName("m3Card")
    card.setStyleSheet(
        f"""
        QFrame#m3Card {{
            background-color: {_M3_SURFACE_CONTAINER};
            border: 1px solid #E1E6EE;
            border-radius: {radius}px;
        }}
        """
    )
    return card


_M3_COMBO_STYLE = f"""
    QComboBox {{
        font-family: "Segoe UI", "Inter", sans-serif;
        font-size: 12px;
        font-weight: 500;
        color: {_M3_ON_SURFACE};
        background-color: {_M3_SURFACE_LOWEST};
        border: 1px solid {_M3_OUTLINE_VARIANT};
        border-radius: 8px;
        padding: 3px 26px 3px 10px;
        min-height: 22px;
    }}
    QComboBox:hover {{
        border-color: {_M3_OUTLINE};
        background-color: #FAFBFD;
    }}
    QComboBox:focus {{
        border: 1.5px solid {_M3_PRIMARY};
    }}
    QComboBox::drop-down {{
        subcontrol-origin: padding;
        subcontrol-position: top right;
        width: 22px;
        border: none;
        border-top-right-radius: 8px;
        border-bottom-right-radius: 8px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {_M3_SURFACE_LOWEST};
        color: {_M3_ON_SURFACE};
        border: 1px solid {_M3_OUTLINE_VARIANT};
        border-radius: 8px;
        selection-background-color: {_M3_PRIMARY_CONTAINER};
        selection-color: {_M3_ON_PRIMARY_CONT};
        padding: 4px;
        outline: none;
    }}
"""

_M3_SEARCH_STYLE = f"""
    QLineEdit {{
        font-family: "Segoe UI", "Inter", sans-serif;
        font-size: 12px;
        color: {_M3_ON_SURFACE};
        background-color: {_M3_SURFACE_CONTAINER};
        border: 1px solid {_M3_OUTLINE_VARIANT};
        border-radius: 15px;
        padding: 4px 12px;
        min-height: 22px;
    }}
    QLineEdit:hover {{
        background-color: #EDF2FA;
        border-color: {_M3_OUTLINE};
    }}
    QLineEdit:focus {{
        background-color: {_M3_SURFACE_LOWEST};
        border: 1.5px solid {_M3_PRIMARY};
    }}
"""

_M3_TAB_STYLE = f"""
    QTabWidget::pane {{
        border: 1px solid #E1E6EE;
        border-radius: 12px;
        background-color: {_M3_SURFACE_LOWEST};
        top: -1px;
    }}
    QTabBar::tab {{
        font-family: "Segoe UI", "Inter", sans-serif;
        font-size: 12px;
        font-weight: 500;
        color: {_M3_ON_SURFACE_VARIANT};
        background-color: transparent;
        border: none;
        border-bottom: 2px solid transparent;
        padding: 7px 16px;
        margin-right: 4px;
    }}
    QTabBar::tab:hover {{
        color: {_M3_ON_SURFACE};
        background-color: #E8EDF5;
        border-top-left-radius: 8px;
        border-top-right-radius: 8px;
    }}
    QTabBar::tab:selected {{
        color: {_M3_PRIMARY};
        font-weight: 600;
        border-bottom: 2.5px solid {_M3_PRIMARY};
    }}
"""


def _md_btn(text: str, color: str = _M3_PRIMARY, text_color: str = _M3_ON_PRIMARY) -> QPushButton:
    """Create a Material Design 3 Filled pill button (high emphasis)."""
    btn = QPushButton(text)
    btn.setStyleSheet(
        f"""
        QPushButton {{
            font-family: "Segoe UI", "Inter", sans-serif;
            font-size: 12px;
            font-weight: 600;
            letter-spacing: 0.2px;
            padding: 0 14px;
            border-radius: 14px;
            border: none;
            min-height: 28px;
            max-height: 28px;
            background-color: {color};
            color: {text_color};
        }}
        QPushButton:hover {{
            background-color: {color}DF;
        }}
        QPushButton:pressed {{
            background-color: {color}BF;
        }}
        QPushButton:disabled {{
            color: #9AA0A6;
            background-color: #E8EAED;
        }}
        """
    )
    btn.setCursor(Qt.PointingHandCursor)
    return btn


def _md_btn_tonal(
    text: str,
    bg_color: str = _M3_SECONDARY_CONT,
    text_color: str = _M3_ON_SECONDARY_CONT,
    hover_color: str = _M3_SECONDARY_HOVER,
    pressed_color: str = _M3_SECONDARY_PRESSED,
) -> QPushButton:
    """Create a Material Design 3 Filled Tonal pill button (medium-high emphasis)."""
    btn = QPushButton(text)
    btn.setStyleSheet(
        f"""
        QPushButton {{
            font-family: "Segoe UI", "Inter", sans-serif;
            font-size: 12px;
            font-weight: 600;
            letter-spacing: 0.2px;
            padding: 0 14px;
            border-radius: 14px;
            border: none;
            min-height: 28px;
            max-height: 28px;
            background-color: {bg_color};
            color: {text_color};
        }}
        QPushButton:hover {{
            background-color: {hover_color};
        }}
        QPushButton:pressed {{
            background-color: {pressed_color};
        }}
        QPushButton:disabled {{
            color: #9AA0A6;
            background-color: #EEF0F3;
        }}
        """
    )
    btn.setCursor(Qt.PointingHandCursor)
    return btn


def _md_btn_outlined(text: str, color: str = _M3_PRIMARY) -> QPushButton:
    """Create a Material Design 3 Outlined pill button (medium emphasis)."""
    btn = QPushButton(text)
    btn.setStyleSheet(
        f"""
        QPushButton {{
            font-family: "Segoe UI", "Inter", sans-serif;
            font-size: 12px;
            font-weight: 500;
            letter-spacing: 0.2px;
            padding: 0 13px;
            border-radius: 14px;
            min-height: 26px;
            max-height: 26px;
            border: 1px solid {_M3_OUTLINE_VARIANT};
            background-color: {_M3_SURFACE_LOWEST};
            color: {color};
        }}
        QPushButton:hover {{
            background-color: {color}14;
            border-color: {color}88;
        }}
        QPushButton:pressed {{
            background-color: {color}24;
            border-color: {color};
        }}
        QPushButton:checked {{
            background-color: {_M3_PRIMARY_CONTAINER};
            color: {_M3_ON_PRIMARY_CONT};
            border-color: {_M3_PRIMARY};
            font-weight: 600;
        }}
        QPushButton:disabled {{
            color: #9AA0A6;
            border-color: #E0E3E7;
            background-color: #F6F8FA;
        }}
        """
    )
    btn.setCursor(Qt.PointingHandCursor)
    return btn


def _md_btn_segmented(
    text: str,
    position: str = "middle",
    color: str = _M3_ON_SURFACE,
    checkable: bool = False,
) -> QPushButton:
    """Create one segment of a Material Design 3 Segmented Button group.

    position: 'left' | 'middle' | 'right' | 'single'
    """
    r = "14px"
    if position == "left":
        radii = f"border-top-left-radius: {r}; border-bottom-left-radius: {r}; border-top-right-radius: 0; border-bottom-right-radius: 0;"
        border_right = "border-right: none;"
    elif position == "right":
        radii = f"border-top-left-radius: 0; border-bottom-left-radius: 0; border-top-right-radius: {r}; border-bottom-right-radius: {r};"
        border_right = ""
    elif position == "single":
        radii = f"border-radius: {r};"
        border_right = ""
    else:
        radii = "border-radius: 0;"
        border_right = "border-right: none;"

    btn = QPushButton(text)
    if checkable:
        btn.setCheckable(True)
    btn.setStyleSheet(
        f"""
        QPushButton {{
            font-family: "Segoe UI", "Inter", sans-serif;
            font-size: 12px;
            font-weight: 500;
            padding: 0 11px;
            min-height: 26px;
            max-height: 26px;
            border: 1px solid {_M3_OUTLINE_VARIANT};
            {border_right}
            {radii}
            background-color: {_M3_SURFACE_LOWEST};
            color: {color};
        }}
        QPushButton:hover {{
            background-color: {_M3_SECONDARY_CONT};
        }}
        QPushButton:pressed {{
            background-color: {_M3_SECONDARY_HOVER};
        }}
        QPushButton:checked {{
            background-color: {_M3_PRIMARY_CONTAINER};
            color: {_M3_ON_PRIMARY_CONT};
            border-color: {_M3_PRIMARY};
            font-weight: 600;
        }}
        QPushButton:disabled {{
            color: #9AA0A6;
            background-color: #F6F8FA;
        }}
        """
    )
    btn.setCursor(Qt.PointingHandCursor)
    return btn


def _md_chip_toggle(text: str) -> QPushButton:
    """Create a Material Design 3 Filter Chip toggle button."""
    btn = QPushButton(text)
    btn.setCheckable(True)
    btn.setStyleSheet(
        f"""
        QPushButton {{
            font-family: "Segoe UI", "Inter", sans-serif;
            font-size: 12px;
            font-weight: 500;
            padding: 0 12px;
            min-height: 26px;
            max-height: 26px;
            border-radius: 8px;
            border: 1px solid {_M3_OUTLINE_VARIANT};
            background-color: {_M3_SURFACE_LOWEST};
            color: {_M3_ON_SURFACE_VARIANT};
        }}
        QPushButton:hover {{
            background-color: {_M3_SECONDARY_CONT};
        }}
        QPushButton:checked {{
            background-color: {_M3_SUCCESS_CONTAINER};
            color: {_M3_ON_SUCCESS_CONT};
            border: 1px solid #81C995;
            font-weight: 600;
        }}
        QPushButton:checked:hover {{
            background-color: #B2E5C1;
        }}
        """
    )
    btn.setCursor(Qt.PointingHandCursor)
    return btn


# ---------------------------------------------------------------------------
# Folder Settings Dialog
# ---------------------------------------------------------------------------

class FolderSettingsDialog(QDialog):
    """Dialog for configuring Output Folder and Case Models Folder paths."""

    def __init__(self, output_dir: str, models_dir: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("⚙️  Folder Settings")
        self.setMinimumWidth(560)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(16, 16, 16, 12)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(10)

        # Output Folder row
        out_row = QHBoxLayout()
        self.output_edit = QLineEdit(output_dir)
        self.output_edit.setPlaceholderText("e.g. output/gui_run")
        btn_out = _md_btn_outlined("Browse…", "#1976D2")
        btn_out.setFixedWidth(72)
        btn_out.clicked.connect(self._browse_output)
        out_row.addWidget(self.output_edit)
        out_row.addWidget(btn_out)
        form.addRow("Output Folder:", out_row)

        # Case Models Folder row
        mdl_row = QHBoxLayout()
        self.models_edit = QLineEdit(models_dir)
        self.models_edit.setPlaceholderText("e.g. Cases")
        btn_mdl = _md_btn_outlined("Browse…", "#1976D2")
        btn_mdl.setFixedWidth(72)
        btn_mdl.clicked.connect(self._browse_models)
        mdl_row.addWidget(self.models_edit)
        mdl_row.addWidget(btn_mdl)
        form.addRow("Case Models Folder:", mdl_row)

        layout.addLayout(form)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_cancel = _md_btn_outlined("Cancel", "#757575")
        btn_cancel.setFixedWidth(80)
        btn_cancel.clicked.connect(self.reject)
        btn_ok = _md_btn("Apply", "#1976D2")
        btn_ok.setFixedWidth(80)
        btn_ok.clicked.connect(self.accept)
        btn_row.addWidget(btn_cancel)
        btn_row.addSpacing(8)
        btn_row.addWidget(btn_ok)
        layout.addLayout(btn_row)

    def _browse_output(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Output Folder")
        if folder:
            self.output_edit.setText(folder)

    def _browse_models(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Case Models Folder")
        if folder:
            self.models_edit.setText(folder)

    def get_values(self) -> tuple[str, str]:
        return self.output_edit.text().strip(), self.models_edit.text().strip()


# ---------------------------------------------------------------------------
# Reusable M3 Previous Notes Picker (for recurring guideline feedback)
# ---------------------------------------------------------------------------

def _build_previous_notes_bar(
    gid: str,
    previous_notes: list[tuple[str, int] | str],
    target_edit: QPlainTextEdit,
) -> tuple[QWidget, QComboBox]:
    """Build a compact M3 bar to pick & fill/append previous manual notes for a guideline."""
    container = QWidget()
    row = QHBoxLayout(container)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(6)

    combo = QComboBox()
    combo.setStyleSheet(_M3_COMBO_STYLE)
    combo.setFixedHeight(28)
    combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(24)

    n = len(previous_notes)
    combo.addItem(
        f"🕒 Reuse previous note for {gid} ({n} saved)…",
        userData="",
    )
    for entry in previous_notes:
        if isinstance(entry, tuple):
            note_text, count = entry[0], int(entry[1])
        else:
            note_text, count = str(entry), 1
        one_line = " ".join(note_text.splitlines()).strip()
        preview = (one_line[:82] + "…") if len(one_line) > 85 else one_line
        label = f"(×{count}) {preview}" if count > 1 else preview
        combo.addItem(label, userData=note_text)
        combo.setItemData(combo.count() - 1, note_text, Qt.ToolTipRole)

    btn_use = _md_btn_tonal(
        "Use",
        _M3_PRIMARY_CONTAINER,
        _M3_ON_PRIMARY_CONT,
        "#C2D7FC",
        "#B1CCFB",
    )
    btn_use.setToolTip("Replace the notes field with the selected previous note")
    btn_use.setEnabled(False)

    btn_append = _md_btn_outlined("➕ Append", _M3_ON_SURFACE)
    btn_append.setToolTip("Append the selected previous note to the current text")
    btn_append.setEnabled(False)

    def _on_combo_changed(idx: int) -> None:
        note_val = combo.itemData(idx) if idx > 0 else ""
        has_note = bool(note_val)
        btn_use.setEnabled(has_note)
        btn_append.setEnabled(has_note)
        # 1-click convenience: if the editor is currently empty, fill immediately
        if has_note and not target_edit.toPlainText().strip():
            target_edit.setPlainText(note_val)
            target_edit.setFocus()

    def _apply_replace() -> None:
        note_val = combo.currentData()
        if note_val:
            target_edit.setPlainText(note_val)
            target_edit.setFocus()

    def _apply_append() -> None:
        note_val = combo.currentData()
        if not note_val:
            return
        existing = target_edit.toPlainText().strip()
        if existing:
            target_edit.setPlainText(f"{existing}\n{note_val}")
        else:
            target_edit.setPlainText(note_val)
        target_edit.setFocus()

    combo.currentIndexChanged.connect(_on_combo_changed)
    btn_use.clicked.connect(_apply_replace)
    btn_append.clicked.connect(_apply_append)

    row.addWidget(combo, stretch=1)
    row.addWidget(btn_use)
    row.addWidget(btn_append)
    return container, combo


# ---------------------------------------------------------------------------
# Feedback Dialog
# ---------------------------------------------------------------------------

class FeedbackDialog(QDialog):
    """Resizable feedback editor with word-wrap, previous-note reuse, and comfortable reading."""

    def __init__(
        self,
        gid: str,
        current_notes: str,
        previous_notes: list[tuple[str, int] | str] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"Edit Feedback — {gid}")
        self.resize(620, 330)
        self.setMinimumSize(440, 220)

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        label = QLabel(f"Reviewer feedback for <b>{gid}</b>:")
        label.setWordWrap(True)
        layout.addWidget(label)

        self.text_edit = QPlainTextEdit()
        self.text_edit.setPlainText(current_notes)
        self.text_edit.setLineWrapMode(QPlainTextEdit.WidgetWidth)  # word wrap
        self.text_edit.setFont(QFont("Segoe UI", 10))
        self.text_edit.setPlaceholderText("Write a manual note or pick a previous note above…")

        self.prev_notes_combo: QComboBox | None = None
        if previous_notes:
            prev_bar, self.prev_notes_combo = _build_previous_notes_bar(
                gid, previous_notes, self.text_edit
            )
            layout.addWidget(prev_bar)

        layout.addWidget(self.text_edit, stretch=1)

        btn_row = QHBoxLayout()
        btn_clear = _md_btn_outlined("🗑️ Clear Note", _M3_ERROR)
        btn_clear.setToolTip("Clear all feedback text")
        btn_clear.clicked.connect(self.text_edit.clear)
        btn_row.addWidget(btn_clear)
        btn_row.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        btn_row.addWidget(buttons)
        layout.addLayout(btn_row)

    def get_text(self) -> str:
        return self.text_edit.toPlainText()


# ---------------------------------------------------------------------------
# General Note Dialog
# ---------------------------------------------------------------------------

class GeneralNoteDialog(QDialog):
    """Resizable general manual comment / note and score adjustment (factor / deduction) editor for the overall solution/case."""

    def __init__(
        self,
        case_id: str,
        current_notes: str,
        current_adjustment: float = 0.0,
        current_deduction: float | None = None,
        base_score: float = 0.0,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"📝 General Solution Note & Score Adjustment — Case {case_id}" if case_id else "📝 General Solution Note & Score Adjustment")
        self.resize(680, 460)
        self.setMinimumSize(480, 300)

        self._base_score = float(base_score)

        # If current_deduction was explicitly passed instead of current_adjustment, convert it
        if current_deduction is not None and current_deduction != 0.0 and current_adjustment == 0.0:
            current_adjustment = -float(current_deduction)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        header_lbl = QLabel(
            f"Enter general manual comments / evaluation notes and manual score adjustment (factor / deduction) for case <b>{case_id}</b>:"
            if case_id else
            "Enter general manual comments / evaluation notes and manual score adjustment (factor / deduction) for the solution:"
        )
        header_lbl.setWordWrap(True)
        header_lbl.setStyleSheet("font-size: 12px; color: #263238;")
        layout.addWidget(header_lbl)

        self.text_edit = QPlainTextEdit()
        self.text_edit.setPlainText(current_notes)
        self.text_edit.setPlaceholderText("Write overall solution feedback, evaluation rationale, or reviewer notes here…")
        self.text_edit.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.text_edit.setFont(QFont("Segoe UI", 10))
        layout.addWidget(self.text_edit, stretch=1)

        # ── Score Adjustment Section ──
        adj_box = QGroupBox("Manual Score Adjustment (Factor / Deduction)")
        adj_box.setStyleSheet("""
            QGroupBox {
                font-weight: bold;
                color: #37474F;
                border: 1px solid #CFD8DC;
                border-radius: 6px;
                margin-top: 6px;
                padding-top: 10px;
                background-color: #FAFAFA;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 4px;
            }
        """)
        adj_layout = QVBoxLayout(adj_box)
        adj_layout.setSpacing(8)
        adj_layout.setContentsMargins(10, 10, 10, 10)

        input_row = QHBoxLayout()
        input_row.setSpacing(8)

        adj_lbl = QLabel("Adjustment (%):")
        adj_lbl.setStyleSheet("font-size: 12px; font-weight: normal; color: #37474F;")
        input_row.addWidget(adj_lbl)

        self.adjustment_spin = QDoubleSpinBox()
        self.adjustment_spin.setRange(-100.0, 100.0)
        self.adjustment_spin.setSingleStep(1.0)
        self.adjustment_spin.setDecimals(1)
        self.adjustment_spin.setSuffix(" %")
        self.adjustment_spin.setFixedWidth(110)
        self.adjustment_spin.setValue(float(current_adjustment))
        input_row.addWidget(self.adjustment_spin)

        # Preset Quick Buttons
        btn_factor10 = QPushButton("+10% Factor")
        btn_factor5 = QPushButton("+5% Factor")
        btn_reset = QPushButton("Reset (0%)")
        btn_deduct5 = QPushButton("−5% Deduct")
        btn_deduct10 = QPushButton("−10% Deduct")

        btn_factor10.setStyleSheet("""
            QPushButton {
                background: #E8F5E9; color: #2E7D32; border: 1px solid #C8E6C9;
                border-radius: 4px; padding: 4px 6px; font-size: 11px; font-weight: bold;
            }
            QPushButton:hover { background: #C8E6C9; }
        """)
        btn_factor5.setStyleSheet("""
            QPushButton {
                background: #E8F5E9; color: #2E7D32; border: 1px solid #C8E6C9;
                border-radius: 4px; padding: 4px 6px; font-size: 11px;
            }
            QPushButton:hover { background: #C8E6C9; }
        """)
        btn_reset.setStyleSheet("""
            QPushButton {
                background: #ECEFF1; color: #455A64; border: 1px solid #CFD8DC;
                border-radius: 4px; padding: 4px 6px; font-size: 11px;
            }
            QPushButton:hover { background: #CFD8DC; }
        """)
        btn_deduct5.setStyleSheet("""
            QPushButton {
                background: #FFEBEE; color: #C62828; border: 1px solid #FFCDD2;
                border-radius: 4px; padding: 4px 6px; font-size: 11px;
            }
            QPushButton:hover { background: #FFCDD2; }
        """)
        btn_deduct10.setStyleSheet("""
            QPushButton {
                background: #FFEBEE; color: #C62828; border: 1px solid #FFCDD2;
                border-radius: 4px; padding: 4px 6px; font-size: 11px; font-weight: bold;
            }
            QPushButton:hover { background: #FFCDD2; }
        """)

        btn_factor10.clicked.connect(lambda: self.adjustment_spin.setValue(10.0))
        btn_factor5.clicked.connect(lambda: self.adjustment_spin.setValue(5.0))
        btn_reset.clicked.connect(lambda: self.adjustment_spin.setValue(0.0))
        btn_deduct5.clicked.connect(lambda: self.adjustment_spin.setValue(-5.0))
        btn_deduct10.clicked.connect(lambda: self.adjustment_spin.setValue(-10.0))

        input_row.addWidget(btn_factor10)
        input_row.addWidget(btn_factor5)
        input_row.addWidget(btn_reset)
        input_row.addWidget(btn_deduct5)
        input_row.addWidget(btn_deduct10)
        input_row.addStretch(1)

        adj_layout.addLayout(input_row)

        self.preview_lbl = QLabel()
        self.preview_lbl.setStyleSheet("font-size: 11px; color: #546E7A;")
        adj_layout.addWidget(self.preview_lbl)

        self.adjustment_spin.valueChanged.connect(self._update_preview)
        self._update_preview(self.adjustment_spin.value())

        layout.addWidget(adj_box)

        btn_row = QHBoxLayout()
        btn_clear = _md_btn_outlined("🗑️ Clear Note", "#D32F2F")
        btn_clear.setToolTip("Clear the general note text and reset score adjustment to 0%")
        btn_clear.clicked.connect(self._clear_all)
        btn_row.addWidget(btn_clear)
        btn_row.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        btn_row.addWidget(buttons)
        layout.addLayout(btn_row)

    def _clear_all(self) -> None:
        self.text_edit.clear()
        self.adjustment_spin.setValue(0.0)

    def _update_preview(self, val: float) -> None:
        # Dynamic spinbox styling
        if val > 0:
            self.adjustment_spin.setStyleSheet("""
                QDoubleSpinBox {
                    padding: 4px 8px; font-size: 12px; font-weight: bold;
                    color: #2E7D32; border: 1px solid #81C784; border-radius: 4px; background: #E8F5E9;
                }
            """)
        elif val < 0:
            self.adjustment_spin.setStyleSheet("""
                QDoubleSpinBox {
                    padding: 4px 8px; font-size: 12px; font-weight: bold;
                    color: #C62828; border: 1px solid #E57373; border-radius: 4px; background: #FFEBEE;
                }
            """)
        else:
            self.adjustment_spin.setStyleSheet("""
                QDoubleSpinBox {
                    padding: 4px 8px; font-size: 12px; font-weight: normal;
                    color: #37474F; border: 1px solid #B0BEC5; border-radius: 4px; background: #FFFFFF;
                }
            """)

        if self._base_score > 0:
            final_score = max(0.0, min(100.0, self._base_score + val))
            color = "#2E7D32" if final_score >= 75 else "#F57C00" if final_score >= 50 else "#C62828"
            if val > 0:
                self.preview_lbl.setText(
                    f"Base Score: <b>{self._base_score:.1f}%</b> &nbsp;➔&nbsp; "
                    f"Factor (Bonus): <span style='color:#2E7D32;'><b>+{val:.1f}%</b></span> &nbsp;➔&nbsp; "
                    f"Final Score: <span style='color:{color};'><b>{final_score:.1f}%</b></span>"
                )
            elif val < 0:
                self.preview_lbl.setText(
                    f"Base Score: <b>{self._base_score:.1f}%</b> &nbsp;➔&nbsp; "
                    f"Manual Deduction: <span style='color:#C62828;'><b>{val:.1f}%</b></span> &nbsp;➔&nbsp; "
                    f"Final Score: <span style='color:{color};'><b>{final_score:.1f}%</b></span>"
                )
            else:
                self.preview_lbl.setText(
                    f"Base Score: <b>{self._base_score:.1f}%</b> &nbsp;➔&nbsp; Final Score: <b>{self._base_score:.1f}%</b> (no manual adjustment)"
                )
        else:
            if val > 0:
                self.preview_lbl.setText(f"Factor (Bonus): <span style='color:#2E7D32;'><b>+{val:.1f}%</b></span>")
            elif val < 0:
                self.preview_lbl.setText(f"Manual Deduction: <span style='color:#C62828;'><b>{val:.1f}%</b></span>")
            else:
                self.preview_lbl.setText("No manual adjustment applied.")

    def get_text(self) -> str:
        return self.text_edit.toPlainText()

    def get_adjustment(self) -> float:
        return float(self.adjustment_spin.value())

    def get_deduction(self) -> float:
        return -float(self.adjustment_spin.value())


# ---------------------------------------------------------------------------
# Full Row Editor Dialog (Guideline / Uncovered Fragment)
# ---------------------------------------------------------------------------

class RowEditDialog(QDialog):
    """Edit all fields of a table row (Status, Matched Elements, Reference Guideline, Evidence, Notes) together."""

    def __init__(
        self,
        row_id: str,
        status: str,
        matched_elements: str,
        reference_guideline: str,
        evidence: str,
        notes: str,
        is_fragment: bool = False,
        grader_notes: str = "",
        previous_notes: list[tuple[str, int] | str] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        kind_lbl = "Uncovered Fragment" if is_fragment else "Guideline"
        self.setWindowTitle(f"📋 Edit {kind_lbl} Row — {row_id}")
        self.resize(740, 560)
        self.setMinimumSize(520, 420)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        header = QLabel(f"Editing full row for <b>{row_id}</b> ({kind_lbl}):")
        header.setStyleSheet("font-size: 12px; color: #263238;")
        layout.addWidget(header)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignTop)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)

        # Status / Label
        self.status_combo = QComboBox()
        if is_fragment:
            statuses = ["Alternative", "Domain Mistake", "Language Mistake"]
            self.status_combo.setEditable(True)
        else:
            statuses = ["Satisfied", "Partially-Satisfied", "Not-Satisfied"]
        self.status_combo.addItems(statuses)
        if status in statuses:
            self.status_combo.setCurrentText(status)
        elif status:
            self.status_combo.addItem(status)
            self.status_combo.setCurrentText(status)
        form.addRow("Label:" if is_fragment else "Status:", self.status_combo)

        # Matched Elements
        self.matched_edit = QLineEdit(matched_elements)
        self.matched_edit.setPlaceholderText("Comma-separated elements, e.g. UC: Register Customer, UC: Create Group Order")
        form.addRow("Matched Elements:", self.matched_edit)

        ui_font = QFont("Segoe UI", 10)

        # Reference Guideline
        self.ref_edit = QPlainTextEdit()
        self.ref_edit.setPlainText(reference_guideline)
        self.ref_edit.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.ref_edit.setFont(ui_font)
        self.ref_edit.setFixedHeight(68)
        self.ref_edit.setPlaceholderText(
            "Related guideline ID(s) or reference text (e.g. G1, G2)" if is_fragment else "Reference guideline text"
        )
        form.addRow("Reference Guideline:", self.ref_edit)

        # Evidence / Fragment Description
        self.evidence_edit = QPlainTextEdit()
        self.evidence_edit.setPlainText(evidence)
        self.evidence_edit.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.evidence_edit.setFont(ui_font)
        self.evidence_edit.setMinimumHeight(85)
        form.addRow("Fragment:" if is_fragment else "Evidence:", self.evidence_edit)

        # Notes / Feedback (with optional previous-notes reuse bar for guidelines)
        self.notes_edit = QPlainTextEdit()
        self.notes_edit.setPlainText(notes)
        self.notes_edit.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.notes_edit.setFont(ui_font)
        self.notes_edit.setMinimumHeight(85)
        self.notes_edit.setPlaceholderText("Reviewer notes / feedback…")

        self.prev_notes_combo: QComboBox | None = None
        if previous_notes and not is_fragment:
            notes_container = QWidget()
            notes_vlayout = QVBoxLayout(notes_container)
            notes_vlayout.setContentsMargins(0, 0, 0, 0)
            notes_vlayout.setSpacing(6)
            prev_bar, self.prev_notes_combo = _build_previous_notes_bar(
                row_id, previous_notes, self.notes_edit
            )
            notes_vlayout.addWidget(prev_bar)
            notes_vlayout.addWidget(self.notes_edit)
            form.addRow("Notes / Feedback:", notes_container)
        else:
            form.addRow("Notes / Feedback:", self.notes_edit)

        if grader_notes:
            gn_box = QPlainTextEdit()
            gn_box.setPlainText(grader_notes)
            gn_box.setReadOnly(True)
            gn_box.setLineWrapMode(QPlainTextEdit.WidgetWidth)
            gn_box.setFont(ui_font)
            gn_box.setFixedHeight(64)
            gn_box.setStyleSheet("background: #FFF8E1; color: #4E342E; border: 1px solid #FFE082;")
            form.addRow("Grader Notes (Agent 2):", gn_box)

        layout.addLayout(form, stretch=1)

        btn_row = QHBoxLayout()
        btn_clear_note = _md_btn_outlined("🗑️ Clear Note", "#D32F2F")
        btn_clear_note.setToolTip("Clear the Notes / Feedback field")
        btn_clear_note.clicked.connect(self.notes_edit.clear)
        btn_row.addWidget(btn_clear_note)
        btn_row.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        btn_row.addWidget(buttons)
        layout.addLayout(btn_row)

    def get_values(self) -> dict[str, str]:
        return {
            "status": self.status_combo.currentText().strip(),
            "matched_elements": self.matched_edit.text().strip(),
            "reference_guideline": self.ref_edit.toPlainText().strip(),
            "evidence": self.evidence_edit.toPlainText().strip(),
            "notes": self.notes_edit.toPlainText().strip(),
        }



# ---------------------------------------------------------------------------
# Floating (detached) windows & UI Constants
# ---------------------------------------------------------------------------

_COMPLIANCE_LEGEND_HTML = (
    "&nbsp;"
    "<span style='background:#C4EED0; color:#072711; padding:2px 8px; "
    "border-radius:9px; font-size:11px; font-weight:500;'>● Satisfied</span>&nbsp;"
    "<span style='background:#FEEFC3; color:#7A4100; padding:2px 8px; "
    "border-radius:9px; font-size:11px; font-weight:500;'>● Partial</span>&nbsp;"
    "<span style='background:#F9DEDC; color:#8C1D18; padding:2px 8px; "
    "border-radius:9px; font-size:11px; font-weight:500;'>● Not-Satisfied</span>&nbsp;"
    "<span style='background:#EADDFF; color:#381E72; padding:2px 8px; "
    "border-radius:9px; font-size:11px; font-weight:500;'>● Fragment</span>"
)


class DiagramFloatWindow(QDialog):
    """Non-modal floating window that mirrors the current PlantUML diagram(s)."""

    def __init__(
        self,
        pixmap: "QPixmap | None",
        case_title: str = "",
        parent=None,
        pixmaps: "list[QPixmap] | None" = None,
        titles: "list[str] | None" = None,
        composite: "QPixmap | None" = None,
        current_index: int = 0,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"🖼️  Diagram — {case_title}" if case_title else "🖼️  PlantUML Diagram")
        self.setWindowFlags(
            Qt.Window |
            Qt.WindowMinimizeButtonHint |
            Qt.WindowMaximizeButtonHint |
            Qt.WindowCloseButtonHint
        )
        self.resize(900, 650)
        self.setMinimumSize(400, 300)
        self._zoom = 1.0
        self._original_pixmap = pixmap
        self._pixmaps: list[QPixmap] = list(pixmaps) if pixmaps else ([pixmap] if pixmap else [])
        self._titles: list[str] = list(titles) if titles else [f"Diagram {i + 1}" for i in range(len(self._pixmaps))]
        self._composite: QPixmap | None = composite or pixmap
        self._current_index: int = current_index
        self._last_single_index: int = current_index if current_index >= 0 else 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # Material Design 3 Toolbar Surface Card
        toolbar_card = _m3_surface_card(radius=12)
        toolbar = QHBoxLayout(toolbar_card)
        toolbar.setContentsMargins(10, 6, 10, 6)
        toolbar.setSpacing(8)

        # M3 Segmented Zoom Control
        zoom_group = QHBoxLayout()
        zoom_group.setSpacing(0)
        btn_out   = _md_btn_segmented("−", "left", _M3_ON_SURFACE); btn_out.setFixedWidth(34)
        btn_reset = _md_btn_segmented("1:1", "middle", _M3_ON_SURFACE); btn_reset.setFixedWidth(44)
        btn_in    = _md_btn_segmented("+", "right", _M3_ON_SURFACE); btn_in.setFixedWidth(34)
        zoom_group.addWidget(btn_out)
        zoom_group.addWidget(btn_reset)
        zoom_group.addWidget(btn_in)

        self._zoom_lbl = QLabel("100%")
        self._zoom_lbl.setFixedWidth(44)
        self._zoom_lbl.setAlignment(Qt.AlignCenter)
        self._zoom_lbl.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {_M3_ON_SURFACE_VARIANT};"
        )
        btn_save = _md_btn_tonal("💾 Save PNG", _M3_PRIMARY_CONTAINER, _M3_ON_PRIMARY_CONT, "#C2D7FC", "#B1CCFB")
        btn_save.clicked.connect(self._save_png)

        # M3 Segmented Multi-diagram Pager (hidden when <= 1 diagram)
        self._nav_widget = QWidget()
        nav_layout = QHBoxLayout(self._nav_widget)
        nav_layout.setContentsMargins(0, 0, 0, 0)
        nav_layout.setSpacing(0)
        self._btn_prev = _md_btn_segmented("◀", "left", _M3_PRIMARY)
        self._btn_prev.setFixedWidth(34)
        self._btn_prev.setToolTip("Previous diagram")
        self._btn_prev.clicked.connect(self._prev_diagram)
        self._page_lbl = QLabel("1 / 1")
        self._page_lbl.setAlignment(Qt.AlignCenter)
        self._page_lbl.setMinimumWidth(56)
        self._page_lbl.setStyleSheet(
            f"font-size: 12px; font-weight: 600; color: {_M3_ON_SURFACE}; "
            f"background-color: {_M3_SURFACE_LOWEST}; "
            f"border-top: 1px solid {_M3_OUTLINE_VARIANT}; "
            f"border-bottom: 1px solid {_M3_OUTLINE_VARIANT}; "
            f"padding: 0 10px; min-height: 26px; max-height: 26px;"
        )
        self._btn_next = _md_btn_segmented("▶", "middle", _M3_PRIMARY)
        self._btn_next.setFixedWidth(34)
        self._btn_next.setToolTip("Next diagram")
        self._btn_next.clicked.connect(self._next_diagram)
        self._btn_all = _md_btn_segmented("⊞ All", "right", _M3_PRIMARY, checkable=True)
        self._btn_all.setToolTip("Toggle showing all diagrams side-by-side")
        self._btn_all.clicked.connect(self._toggle_all)
        nav_layout.addWidget(self._btn_prev)
        nav_layout.addWidget(self._page_lbl)
        nav_layout.addWidget(self._btn_next)
        nav_layout.addWidget(self._btn_all)
        self._nav_widget.setVisible(len(self._pixmaps) > 1)

        # Legend label
        self._legend_lbl = QLabel()
        self._legend_lbl.setTextFormat(Qt.RichText)
        self._legend_lbl.setText(_COMPLIANCE_LEGEND_HTML)

        btn_in.clicked.connect(self._zoom_in)
        btn_out.clicked.connect(self._zoom_out)
        btn_reset.clicked.connect(self._zoom_reset)

        toolbar.addLayout(zoom_group)
        toolbar.addWidget(self._zoom_lbl)
        toolbar.addWidget(_m3_divider())
        toolbar.addWidget(self._nav_widget)
        toolbar.addStretch(1)
        toolbar.addWidget(self._legend_lbl)
        toolbar.addStretch(1)
        toolbar.addWidget(btn_save)
        layout.addWidget(toolbar_card)

        # Scrollable image
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setStyleSheet(
            f"QScrollArea {{ border: 1px solid #E1E6EE; border-radius: 10px; background: {_M3_SURFACE_LOWEST}; }}"
        )
        self._img_label = QLabel("No diagram.")
        self._img_label.setAlignment(Qt.AlignCenter)
        self._img_label.setStyleSheet(f"background:{_M3_SURFACE_LOWEST}; color:{_M3_ON_SURFACE_VARIANT};")
        self._scroll.setWidget(self._img_label)
        layout.addWidget(self._scroll, stretch=1)

        self._sync_active_pixmap()

    def _sync_active_pixmap(self) -> None:
        n = len(self._pixmaps)
        self._nav_widget.setVisible(n > 1)
        if n == 0:
            self._apply_zoom()
            return
        if n == 1:
            self._original_pixmap = self._pixmaps[0]
            self._apply_zoom()
            return

        if self._current_index == -1:
            self._original_pixmap = self._composite or self._pixmaps[0]
            self._page_lbl.setText(f"All ({n})")
            self._page_lbl.setToolTip("Showing all diagrams side-by-side")
            self._btn_all.setChecked(True)
        else:
            idx = max(0, min(self._current_index, n - 1))
            self._current_index = idx
            self._last_single_index = idx
            self._original_pixmap = self._pixmaps[idx]
            title = self._titles[idx] if idx < len(self._titles) else f"Diagram {idx + 1}"
            self._page_lbl.setText(f"{idx + 1} / {n}")
            self._page_lbl.setToolTip(title)
            self._btn_all.setChecked(False)
        self._apply_zoom()

    def _prev_diagram(self) -> None:
        n = len(self._pixmaps)
        if n <= 1:
            return
        if self._current_index < 0:
            self._current_index = n - 1
        else:
            self._current_index = (self._current_index - 1) % n
        self._sync_active_pixmap()

    def _next_diagram(self) -> None:
        n = len(self._pixmaps)
        if n <= 1:
            return
        if self._current_index < 0:
            self._current_index = 0
        else:
            self._current_index = (self._current_index + 1) % n
        self._sync_active_pixmap()

    def _toggle_all(self, checked: bool) -> None:
        n = len(self._pixmaps)
        if n <= 1:
            return
        if checked:
            self._current_index = -1
        else:
            self._current_index = max(0, min(self._last_single_index, n - 1))
        self._sync_active_pixmap()

    def _apply_zoom(self) -> None:
        if not self._original_pixmap:
            return
        w = max(1, int(self._original_pixmap.width() * self._zoom))
        h = max(1, int(self._original_pixmap.height() * self._zoom))
        scaled = self._original_pixmap.scaled(w, h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self._img_label.setPixmap(scaled)
        self._zoom_lbl.setText(f"{int(self._zoom * 100)}%")

    def _zoom_in(self)  -> None: self._zoom = min(4.0, self._zoom + 0.1); self._apply_zoom()
    def _zoom_out(self) -> None: self._zoom = max(0.1, self._zoom - 0.1); self._apply_zoom()
    def _zoom_reset(self) -> None: self._zoom = 1.0; self._apply_zoom()

    def update_pixmap(self, pixmap: "QPixmap") -> None:
        """Live-update the floating window with a single pixmap."""
        self._pixmaps = [pixmap] if pixmap else []
        self._titles = ["Diagram 1"] if pixmap else []
        self._composite = pixmap
        self._current_index = 0
        self._original_pixmap = pixmap
        self._sync_active_pixmap()

    def update_diagrams(
        self,
        pixmaps: "list[QPixmap]",
        titles: "list[str]",
        composite: "QPixmap | None",
        current_index: int = 0,
    ) -> None:
        """Live-update the floating window with one or more diagrams."""
        self._pixmaps = list(pixmaps)
        self._titles = list(titles)
        self._composite = composite
        self._current_index = current_index
        if current_index >= 0:
            self._last_single_index = current_index
        self._sync_active_pixmap()

    def set_legend_visible(self, visible: bool) -> None:
        """Show or hide the compliance color legend in the floating window."""
        self._legend_lbl.setVisible(visible)

    def _save_png(self) -> None:
        if not self._original_pixmap:
            QMessageBox.warning(self, "No Image", "No diagram to save.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save Diagram", "", "PNG Image (*.png)")
        if path:
            self._original_pixmap.save(path, "PNG")


class TableFloatWindow(QDialog):
    """Non-modal floating window showing an interactive live view of the compliance table + summary."""

    selection_changed = Signal()
    cell_double_clicked = Signal(int, int)

    _TABLE_STYLE = """
        QTableWidget {
            selection-background-color: #1976D2; selection-color: #fff; outline: none;
        }
        QTableWidget::item:selected { background: #1976D2; color: #fff; font-weight: bold; }
        QTableWidget::item:hover    { background: #E3F2FD; }
    """

    def __init__(self, source_table: QTableWidget, summary_html: str,
                 case_title: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"📋  Compliance — {case_title}" if case_title else "📋  Compliance Vector")
        self.setWindowFlags(
            Qt.Window |
            Qt.WindowMinimizeButtonHint |
            Qt.WindowMaximizeButtonHint |
            Qt.WindowCloseButtonHint
        )
        self.resize(1000, 600)
        self.setMinimumSize(500, 300)
        self._syncing_selection: bool = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)

        # Search filter bar
        top_row = QHBoxLayout()
        self._filter_edit = QLineEdit()
        self._filter_edit.setPlaceholderText("🔍 Filter table (elements, status, evidence, notes...)...")
        self._filter_edit.setClearButtonEnabled(True)
        self._filter_edit.textChanged.connect(self._apply_float_filter)
        top_row.addWidget(self._filter_edit)
        layout.addLayout(top_row)

        # Interactive cloned table (Excel-like wrap text + resizable columns/rows)
        self._table = QTableWidget()
        self._table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._table.setSelectionBehavior(QTableWidget.SelectRows)
        self._table.setSelectionMode(QTableWidget.ExtendedSelection)
        self._table.setWordWrap(True)
        self._table.setTextElideMode(Qt.ElideNone)
        self._table.setShowGrid(True)
        self._table.setAlternatingRowColors(True)
        self._table.setStyleSheet(self._TABLE_STYLE)
        self._table.verticalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self._table.verticalHeader().setDefaultSectionSize(32)
        self._table.horizontalHeader().sectionResized.connect(
            lambda logicalIndex, oldSize, newSize: self._table.resizeRowsToContents()
        )
        self._table.itemSelectionChanged.connect(self._on_table_selection_changed)
        self._table.cellDoubleClicked.connect(self.cell_double_clicked.emit)

        self._copy_cells_from(source_table)
        layout.addWidget(self._table, stretch=1)

        # Summary bar
        self._summary = QLabel()
        self._summary.setTextFormat(Qt.RichText)
        self._summary.setWordWrap(True)
        self._summary.setStyleSheet(
            "font-size: 11px; color: #37474F; border-top: 1px solid #CFD8DC; padding: 4px 8px;"
        )
        self._summary.setText(summary_html)
        self._summary.setMaximumHeight(52)
        layout.addWidget(self._summary, stretch=0)

    def _copy_cells_from(self, source_table: QTableWidget) -> None:
        self._table.setRowCount(source_table.rowCount())
        self._table.setColumnCount(source_table.columnCount())
        headers = [source_table.horizontalHeaderItem(c).text()
                   for c in range(source_table.columnCount())
                   if source_table.horizontalHeaderItem(c)]
        self._table.setHorizontalHeaderLabels(headers)
        hdr = self._table.horizontalHeader()
        for c in range(self._table.columnCount()):
            hdr.setSectionResizeMode(c, QHeaderView.Interactive)
            w = source_table.columnWidth(c)
            if w > 0:
                self._table.setColumnWidth(c, w)
        hdr.setStretchLastSection(False)
        hdr.setSectionsMovable(True)
        hdr.setHighlightSections(True)

        for r in range(source_table.rowCount()):
            for c in range(source_table.columnCount()):
                src = source_table.item(r, c)
                if src:
                    dst = QTableWidgetItem(src.text())
                    dst.setBackground(src.background())
                    dst.setForeground(src.foreground())
                    f = src.font()
                    f.setBold(src.font().bold())
                    dst.setFont(f)
                    user_data = src.data(Qt.UserRole)
                    if user_data is not None:
                        dst.setData(Qt.UserRole, user_data)
                    self._table.setItem(r, c, dst)
        self._table.resizeRowsToContents()

    def _on_table_selection_changed(self) -> None:
        if self._syncing_selection:
            return
        self.selection_changed.emit()

    def sync_selection_from(self, source_table: QTableWidget) -> None:
        """Mirror selection from source_table into floating table without re-emitting."""
        self._syncing_selection = True
        try:
            selection = QItemSelection()
            for idx in source_table.selectionModel().selectedRows():
                row = idx.row()
                if 0 <= row < self._table.rowCount():
                    top_left = self._table.model().index(row, 0)
                    bottom_right = self._table.model().index(row, self._table.columnCount() - 1)
                    selection.select(top_left, bottom_right)
            self._table.selectionModel().select(
                selection, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows
            )
        finally:
            self._syncing_selection = False

    def set_summary_text(self, summary_html: str) -> None:
        """Update summary bar text."""
        self._summary.setText(summary_html)

    def _apply_float_filter(self, text: str) -> None:
        q = text.strip().lower()
        tokens = q.split()
        for r in range(self._table.rowCount()):
            if not tokens:
                self._table.setRowHidden(r, False)
                continue
            item0 = self._table.item(r, 0)
            if item0 and "SUMMARY" in item0.text():
                self._table.setRowHidden(r, False)
                continue
            row_text = " ".join(
                self._table.item(r, c).text().lower()
                for c in range(self._table.columnCount())
                if self._table.item(r, c) and self._table.item(r, c).text()
            )
            match = all(t in row_text for t in tokens)
            self._table.setRowHidden(r, not match)
        self._table.resizeRowsToContents()

    def refresh(self, source_table: QTableWidget, summary_html: str) -> None:
        """Refresh floating table from updated source data."""
        self._syncing_selection = True
        try:
            self._copy_cells_from(source_table)
        finally:
            self._syncing_selection = False
        self._summary.setText(summary_html)
        if self._filter_edit.text():
            self._apply_float_filter(self._filter_edit.text())


# ---------------------------------------------------------------------------
# Pre-compiled PlantUML element patterns for compliance color annotation
# ---------------------------------------------------------------------------
_PUML_PATTERNS: list[tuple] = [
    # new-style activity:  :Step Name;  or  :Step Name; #existing
    (re.compile(r'^(\s*:)([^;#\n]+?)(\s*)((?:#\w+)?)(;.*)$'), "activity_new"),
    # old-style activity/arrow label: --> "label" or --> StepName
    (re.compile(r'^(\s*.*-->\s*"?)([^",#\n]+?)("?\s*)((?:#\w+)?)$'), "arrow_label"),
    # class / interface / entity / enum
    (re.compile(r'^(\s*(?:class|interface|entity|enum|abstract)\s+\w+)(\s*)((?:#\w+)?)(\s*(?:\{.*)?)$'), "class"),
    # component / database / node / rectangle / storage / cloud
    (re.compile(r'^(\s*(?:component|database|node|rectangle|storage|cloud|queue|card|file)\s+"?)([^"{#\n]+?)("?\s*)((?:#\w+)?)(\s*(?:\[.*)?)$'), "block"),
    # usecase
    (re.compile(r'^(\s*usecase\s+"?)([^"{#\n]+?)("?\s*)((?:#\w+)?)$'), "usecase"),
    # state
    (re.compile(r'^(\s*state\s+"?)([^"{#\n]+?)("?\s*)((?:#\w+)?)(\s*(?:as\s+\w+)?.*)$'), "state"),
    # participant / actor / boundary / control (sequence diagrams)
    (re.compile(r'^(\s*(?:participant|actor|boundary|control|entity|database|collections)\s+"?)([^"{#\n]+?)("?\s+as\s+\w+|"?)(\s*)((?:#\w+)?)$'), "sequence"),
]

class Agent3Tab(QWidget):
    """
    Native PySide6 Agent 3 Tab: Compliance Visualizer & Interactive Human Involvement Editor.
    """

    evaluation_updated = Signal(str, dict, dict)
    continue_pipeline_requested = Signal()
    output_dir_changed = Signal(str)  # emitted whenever the output folder field changes

    def __init__(self, parent=None):
        super().__init__(parent)

        self.models_dir_path: str = ""
        self.output_dir_path: str = ""
        self.reference_guidelines_map: dict = {}
        self.current_raw_data: dict = {}
        self.compliance_data: list = []
        self.uncovered_data: list = []
        self.original_pixmap: QPixmap | None = None
        self.zoom_level: float = 1.0

        self.sat_weight: float = 1.0
        self.part_weight: float = 0.5
        self.not_weight: float = 0.0

        self.diagram_worker: PlantUMLDiagramWorker | None = None
        self._retiring_workers: list[PlantUMLDiagramWorker] = []
        self._render_request_id: int = 0
        self._current_rendered_text: str | None = None
        self._diagram_cache: dict[str, tuple[list[QPixmap], list[str], QPixmap]] = {}
        self._diagram_pixmaps: list[QPixmap] = []
        self._diagram_titles: list[str] = []
        self._composite_pixmap: QPixmap | None = None
        self._current_diagram_index: int = 0       # 0..N-1 for single page, -1 for All (side-by-side)
        self._last_single_diagram_index: int = 0
        self._pending_puml_text: str | None = None
        self._diag_float: DiagramFloatWindow | None = None   # floating diagram window
        self._table_float: TableFloatWindow | None = None    # floating table window
        self._syncing_selection: bool = False
        self._annotate_active: bool = True  # compliance annotation overlay toggle (enabled by default)
        self._undo_stacks: dict[str, list[dict]] = {}
        self._max_undo_history: int = 50
        self._guideline_notes_history: dict[str, list[str]] = {}

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(10, 8, 10, 10)
        main_layout.setSpacing(8)

        # ── M3 Top App Bar (Tonal Surface Container) ──────────────────────────
        top_bar_card = _m3_surface_card(radius=12)
        toolbar = QHBoxLayout(top_bar_card)
        toolbar.setContentsMargins(10, 6, 10, 6)
        toolbar.setSpacing(8)

        # Hidden line-edits kept for cross-tab compatibility (output_dir, models_dir)
        self.output_dir_edit = QLineEdit()
        self.output_dir_edit.hide()
        self.output_dir_edit.textChanged.connect(self.output_dir_changed.emit)
        self.models_dir_edit = QLineEdit()
        self.models_dir_edit.hide()

        # ⚙️ Folders — M3 Tonal button
        btn_settings = _md_btn_tonal("⚙️ Folders")
        btn_settings.setToolTip("Configure Output Folder and Case Models Folder")
        btn_settings.clicked.connect(self._open_folder_settings)
        toolbar.addWidget(btn_settings)

        toolbar.addWidget(_m3_divider())

        # Case Model selector
        _lbl_model = QLabel("Model")
        _lbl_model.setStyleSheet(f"font-size: 11px; font-weight: 600; color: {_M3_ON_SURFACE_VARIANT};")
        toolbar.addWidget(_lbl_model)
        self.model_combo = QComboBox()
        self.model_combo.setMinimumWidth(160)
        self.model_combo.setMaximumWidth(260)
        self.model_combo.setFixedHeight(28)
        self.model_combo.setStyleSheet(_M3_COMBO_STYLE)
        self.model_combo.currentTextChanged.connect(self._on_model_selected)
        toolbar.addWidget(self.model_combo)

        # Aggregate Vector (Case) selector
        _lbl_case = QLabel("Case")
        _lbl_case.setStyleSheet(f"font-size: 11px; font-weight: 600; color: {_M3_ON_SURFACE_VARIANT};")
        toolbar.addWidget(_lbl_case)
        self.aggregate_combo = QComboBox()
        self.aggregate_combo.setMinimumWidth(180)
        self.aggregate_combo.setMaximumWidth(280)
        self.aggregate_combo.setFixedHeight(28)
        self.aggregate_combo.setStyleSheet(_M3_COMBO_STYLE)
        self.aggregate_combo.currentTextChanged.connect(self._on_aggregate_selected)
        toolbar.addWidget(self.aggregate_combo)

        toolbar.addWidget(_m3_divider())

        # Utility actions — M3 Outlined pills
        btn_refresh = _md_btn_outlined("🔄 Refresh", _M3_ON_SURFACE)
        btn_refresh.setToolTip("Reload model and case lists from disk")
        btn_refresh.clicked.connect(self.refresh_file_lists)
        toolbar.addWidget(btn_refresh)

        btn_schema = _md_btn_outlined("⚖️ Weights", _M3_ON_SURFACE)
        btn_schema.setToolTip("Adjust scoring schema weights")
        btn_schema.clicked.connect(self._open_scoring_schema_dialog)
        toolbar.addWidget(btn_schema)

        btn_export_csv = _md_btn_outlined("📊 Export CSV", _M3_SUCCESS)
        btn_export_csv.setToolTip("Export all cases to a CSV table (Case/Group, Score / 100, Notes)")
        btn_export_csv.clicked.connect(self.export_all_to_csv)
        toolbar.addWidget(btn_export_csv)

        toolbar.addStretch(1)

        # Status badge — M3 Assist Pill
        self.status_label = QLabel("Ready")
        self.status_label.setStyleSheet(
            f"font-size: 11px; font-weight: 500; color: {_M3_ON_SURFACE_VARIANT}; "
            f"padding: 3px 10px; border-radius: 11px; "
            f"background-color: {_M3_SECONDARY_CONT}; border: 1px solid #DDE3EA;"
        )
        self.status_label.setMaximumWidth(380)
        toolbar.addWidget(self.status_label)

        main_layout.addWidget(top_bar_card)

        # ── Main Vertical Splitter: PlantUML viewer on top, guidelines table below ──
        main_splitter = QSplitter(Qt.Vertical)
        main_splitter.setChildrenCollapsible(False)
        main_splitter.setHandleWidth(6)
        main_splitter.setStyleSheet(
            """
            QSplitter::handle:vertical {
                background-color: transparent;
                margin: 2px 40%;
                border-top: 2px solid #D0D7DE;
            }
            QSplitter::handle:vertical:hover {
                border-top: 2px solid #1A73E8;
            }
            """
        )

        # ══════════════════════════════════════════════════════════════
        # TOP PANE — PlantUML Diagram (large, centered)
        # ══════════════════════════════════════════════════════════════
        viewer_widget = QWidget()
        viewer_layout = QVBoxLayout(viewer_widget)
        viewer_layout.setContentsMargins(0, 0, 0, 0)

        self.left_tabs = QTabWidget()
        self.left_tabs.setStyleSheet(_M3_TAB_STYLE)

        # Tab 0: Diagram — shown by default
        diag_widget = QWidget()
        diag_layout = QVBoxLayout(diag_widget)
        diag_layout.setContentsMargins(8, 8, 8, 8)
        diag_layout.setSpacing(6)

        diag_toolbar_card = _m3_surface_card(radius=10)
        diag_toolbar = QHBoxLayout(diag_toolbar_card)
        diag_toolbar.setContentsMargins(10, 5, 10, 5)
        diag_toolbar.setSpacing(8)

        # M3 Segmented Zoom Control
        zoom_group = QHBoxLayout()
        zoom_group.setSpacing(0)
        btn_zoom_out   = _md_btn_segmented("−", "left", _M3_ON_SURFACE)
        btn_zoom_out.setFixedWidth(32)
        btn_zoom_out.setToolTip("Zoom out")
        btn_zoom_reset = _md_btn_segmented("1:1", "middle", _M3_ON_SURFACE)
        btn_zoom_reset.setFixedWidth(42)
        btn_zoom_reset.setToolTip("Reset zoom to 100%")
        btn_zoom_in    = _md_btn_segmented("+", "right", _M3_ON_SURFACE)
        btn_zoom_in.setFixedWidth(32)
        btn_zoom_in.setToolTip("Zoom in")
        zoom_group.addWidget(btn_zoom_out)
        zoom_group.addWidget(btn_zoom_reset)
        zoom_group.addWidget(btn_zoom_in)

        self.zoom_label = QLabel("100%")
        self.zoom_label.setFixedWidth(42)
        self.zoom_label.setAlignment(Qt.AlignCenter)
        self.zoom_label.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {_M3_ON_SURFACE_VARIANT};"
        )

        btn_zoom_in.clicked.connect(self._zoom_in)
        btn_zoom_out.clicked.connect(self._zoom_out)
        btn_zoom_reset.clicked.connect(self._zoom_reset)

        btn_popout_diag = _md_btn_outlined("⤢ Pop Out", _M3_ON_SURFACE)
        btn_popout_diag.setToolTip("Open diagram in a separate floating window")
        btn_popout_diag.clicked.connect(self._popout_diagram)

        # M3 Segmented Multi-diagram Pager (shown only when a file has > 1 diagram)
        self._diag_nav_widget = QWidget()
        diag_nav_layout = QHBoxLayout(self._diag_nav_widget)
        diag_nav_layout.setContentsMargins(0, 0, 0, 0)
        diag_nav_layout.setSpacing(0)
        self.btn_diag_prev = _md_btn_segmented("◀", "left", _M3_PRIMARY)
        self.btn_diag_prev.setFixedWidth(34)
        self.btn_diag_prev.setToolTip("Previous diagram")
        self.btn_diag_prev.clicked.connect(self._prev_diagram)
        self.diag_page_label = QLabel("1 / 1")
        self.diag_page_label.setAlignment(Qt.AlignCenter)
        self.diag_page_label.setMinimumWidth(56)
        self.diag_page_label.setStyleSheet(
            f"font-size: 12px; font-weight: 600; color: {_M3_ON_SURFACE}; "
            f"background-color: {_M3_SURFACE_LOWEST}; "
            f"border-top: 1px solid {_M3_OUTLINE_VARIANT}; "
            f"border-bottom: 1px solid {_M3_OUTLINE_VARIANT}; "
            f"padding: 0 10px; min-height: 26px; max-height: 26px;"
        )
        self.btn_diag_next = _md_btn_segmented("▶", "middle", _M3_PRIMARY)
        self.btn_diag_next.setFixedWidth(34)
        self.btn_diag_next.setToolTip("Next diagram")
        self.btn_diag_next.clicked.connect(self._next_diagram)
        self.btn_diag_all = _md_btn_segmented("⊞ All", "right", _M3_PRIMARY, checkable=True)
        self.btn_diag_all.setToolTip("Toggle showing all diagrams side-by-side")
        self.btn_diag_all.clicked.connect(self._toggle_all_diagrams)
        diag_nav_layout.addWidget(self.btn_diag_prev)
        diag_nav_layout.addWidget(self.diag_page_label)
        diag_nav_layout.addWidget(self.btn_diag_next)
        diag_nav_layout.addWidget(self.btn_diag_all)
        self._diag_nav_widget.hide()

        # Compliance annotation toggle — M3 Filter Chip
        self.btn_annotate = _md_chip_toggle("✓ Annotated")
        self.btn_annotate.setToolTip(
            "Toggle compliance color overlay on the diagram.\n"
            "Green = Satisfied  |  Orange = Partially-Satisfied  |  Red = Not-Satisfied  |  Purple = Fragment"
        )
        self.btn_annotate.setChecked(True)
        self.btn_annotate.toggled.connect(self._on_annotate_toggled)
        self.annotate_legend_label = QLabel()
        self.annotate_legend_label.setTextFormat(Qt.RichText)
        self.annotate_legend_label.setText(_COMPLIANCE_LEGEND_HTML)
        self.annotate_legend_label.show()

        diag_toolbar.addLayout(zoom_group)
        diag_toolbar.addWidget(self.zoom_label)
        diag_toolbar.addWidget(self._diag_nav_widget)
        diag_toolbar.addStretch(1)
        diag_toolbar.addWidget(self.btn_annotate)
        diag_toolbar.addWidget(self.annotate_legend_label)
        diag_toolbar.addStretch(1)
        diag_toolbar.addWidget(btn_popout_diag)
        diag_layout.addWidget(diag_toolbar_card)

        self.diagram_scroll = QScrollArea()
        self.diagram_scroll.setWidgetResizable(True)
        self.diagram_scroll.setStyleSheet(
            f"QScrollArea {{ border: 1px solid #E1E6EE; border-radius: 10px; background: {_M3_SURFACE_LOWEST}; }}"
        )
        self.diagram_label = QLabel("No diagram rendered.")
        self.diagram_label.setAlignment(Qt.AlignCenter)
        self.diagram_label.setStyleSheet(f"background-color: {_M3_SURFACE_LOWEST}; color: {_M3_ON_SURFACE_VARIANT};")
        self.diagram_scroll.setWidget(self.diagram_label)
        diag_layout.addWidget(self.diagram_scroll, stretch=1)

        self.left_tabs.addTab(diag_widget, "🖼️ Model Diagram")

        # Tab 1: PlantUML Code editor
        code_widget = QWidget()
        code_layout = QVBoxLayout(code_widget)
        code_layout.setContentsMargins(8, 8, 8, 8)
        code_layout.setSpacing(6)

        code_toolbar_card = _m3_surface_card(radius=10)
        code_toolbar = QHBoxLayout(code_toolbar_card)
        code_toolbar.setContentsMargins(10, 5, 10, 5)
        code_toolbar.setSpacing(8)
        btn_render_model = _md_btn("▶ Render", _M3_PRIMARY)
        btn_save_model   = _md_btn_tonal("💾 Save", _M3_PRIMARY_CONTAINER, _M3_ON_PRIMARY_CONT, "#C2D7FC", "#B1CCFB")
        self.model_status_label = QLabel("Live update active")
        self.model_status_label.setStyleSheet(f"color: {_M3_ON_SURFACE_VARIANT}; font-size: 11px;")

        btn_render_model.clicked.connect(self._manual_render_model)
        btn_save_model.clicked.connect(self._save_model_file)

        code_toolbar.addWidget(btn_render_model)
        code_toolbar.addWidget(btn_save_model)
        code_toolbar.addStretch(1)
        code_toolbar.addWidget(self.model_status_label)
        code_layout.addWidget(code_toolbar_card)

        self.model_text_edit = QPlainTextEdit()
        self.model_text_edit.setFont(QFont("Consolas", 11))
        self.model_text_edit.setStyleSheet(
            f"QPlainTextEdit {{ border: 1px solid #E1E6EE; border-radius: 10px; "
            f"background-color: {_M3_SURFACE_LOWEST}; color: {_M3_ON_SURFACE}; padding: 6px; }}"
        )
        code_layout.addWidget(self.model_text_edit)
        self.left_tabs.addTab(code_widget, "📄 PlantUML Code")

        self._model_text_debounce_timer = QTimer(self)
        self._model_text_debounce_timer.setSingleShot(True)
        self._model_text_debounce_timer.setInterval(800)
        self._model_text_debounce_timer.timeout.connect(self._on_model_text_user_edited)
        self.model_text_edit.textChanged.connect(self._model_text_debounce_timer.start)

        # Default to the Diagram tab
        self.left_tabs.setCurrentIndex(0)

        viewer_layout.addWidget(self.left_tabs)
        main_splitter.addWidget(viewer_widget)

        # ══════════════════════════════════════════════════════════════
        # BOTTOM PANE — Guidelines Table + Details + HITL Controls
        # ══════════════════════════════════════════════════════════════
        bottom_widget = QWidget()
        bottom_layout = QVBoxLayout(bottom_widget)
        bottom_layout.setContentsMargins(0, 4, 0, 0)
        bottom_layout.setSpacing(6)

        # Compliance Vector Table — header row with Search, Filter & Pop-out button
        table_header_row = QHBoxLayout()
        table_header_row.setContentsMargins(2, 0, 2, 0)
        table_header_row.setSpacing(8)

        _tbl_title = QLabel("Model Reports & Summary")
        _tbl_title.setStyleSheet(f"font-weight: 600; color: {_M3_ON_SURFACE}; font-size: 13px;")
        table_header_row.addWidget(_tbl_title)

        # M3 Pill Search Field
        self.table_search_edit = QLineEdit()
        self.table_search_edit.setPlaceholderText("🔍 Search guidelines, elements, status, evidence, feedback...")
        self.table_search_edit.setClearButtonEnabled(True)
        self.table_search_edit.setMaximumWidth(380)
        self.table_search_edit.setStyleSheet(_M3_SEARCH_STYLE)
        self.table_search_edit.textChanged.connect(self._apply_table_filter)
        table_header_row.addWidget(self.table_search_edit)

        # M3 Status Filter Dropdown
        self.table_status_filter = QComboBox()
        self.table_status_filter.addItems([
            "All Statuses",
            "Satisfied",
            "Partially-Satisfied",
            "Not-Satisfied",
            "Alternative",
            "Mistake",
        ])
        self.table_status_filter.setFixedHeight(28)
        self.table_status_filter.setStyleSheet(_M3_COMBO_STYLE)
        self.table_status_filter.currentTextChanged.connect(self._apply_table_filter)
        table_header_row.addWidget(self.table_status_filter)

        # Counter Label
        self.table_filter_count_lbl = QLabel("")
        self.table_filter_count_lbl.setStyleSheet(f"font-size: 11px; color: {_M3_ON_SURFACE_VARIANT}; font-weight: 500;")
        table_header_row.addWidget(self.table_filter_count_lbl)

        table_header_row.addStretch(1)

        btn_popout_tbl = _md_btn_outlined("⤢ Pop Out", _M3_ON_SURFACE)
        btn_popout_tbl.setToolTip("Open compliance table in a separate floating window")
        btn_popout_tbl.clicked.connect(self._popout_table)
        table_header_row.addWidget(btn_popout_tbl)

        btn_export_csv_tbl = _md_btn_outlined("📊 Export CSV", _M3_SUCCESS)
        btn_export_csv_tbl.setToolTip("Export all cases to a CSV table (Case/Group, Score / 100, Notes)")
        btn_export_csv_tbl.clicked.connect(self.export_all_to_csv)
        table_header_row.addWidget(btn_export_csv_tbl)

        table_box = QWidget()   # plain widget instead of GroupBox
        table_layout = QVBoxLayout(table_box)
        table_layout.setContentsMargins(0, 2, 0, 2)
        table_layout.setSpacing(6)
        table_layout.addLayout(table_header_row)

        table_style = f"""
            QTableWidget {{
                background-color: {_M3_SURFACE_LOWEST};
                alternate-background-color: #F8FAFD;
                color: {_M3_ON_SURFACE};
                gridline-color: #EAEEF4;
                border: 1px solid #E1E6EE;
                border-radius: 10px;
                selection-background-color: {_M3_PRIMARY_CONTAINER};
                selection-color: {_M3_ON_PRIMARY_CONT};
                outline: none;
            }}
            QHeaderView::section {{
                background-color: {_M3_SURFACE_CONTAINER};
                color: {_M3_ON_SURFACE_VARIANT};
                font-size: 11px;
                font-weight: 600;
                padding: 6px 8px;
                border: none;
                border-bottom: 1px solid #DDE3EA;
                border-right: 1px solid #E8EDF4;
            }}
            QTableWidget::item {{
                padding: 4px 6px;
            }}
            QTableWidget::item:selected {{
                background-color: {_M3_PRIMARY_CONTAINER};
                color: {_M3_ON_PRIMARY_CONT};
                font-weight: 600;
            }}
            QTableWidget::item:selected:hover {{
                background-color: #C2D7FC;
                color: {_M3_ON_PRIMARY_CONT};
            }}
            QTableWidget::item:hover {{
                background-color: #EDF3FC;
            }}
        """

        self.tree_table = QTableWidget(0, 7)
        self.tree_table.setHorizontalHeaderLabels([
            "ID", "Status", "Matched Elements", "Reference Guideline", "Evidence", "Notes / Feedback", "Grader Notes"
        ])

        # Excel-like interactive column & row resizing with automatic wrap-text reflow
        tree_h_header = self.tree_table.horizontalHeader()
        for i in range(7):
            tree_h_header.setSectionResizeMode(i, QHeaderView.Interactive)
        tree_h_header.setStretchLastSection(False)
        tree_h_header.setSectionsMovable(True)
        tree_h_header.setHighlightSections(True)

        tree_v_header = self.tree_table.verticalHeader()
        tree_v_header.setVisible(True)
        tree_v_header.setSectionResizeMode(QHeaderView.Interactive)
        tree_v_header.setDefaultSectionSize(32)

        self.tree_table.setColumnWidth(0, 75)   # ID
        self.tree_table.setColumnWidth(1, 130)  # Status
        self.tree_table.setColumnWidth(2, 160)  # Matched Elements
        self.tree_table.setColumnWidth(3, 240)  # Reference Guideline
        self.tree_table.setColumnWidth(4, 240)  # Evidence
        self.tree_table.setColumnWidth(5, 220)  # Notes / Feedback
        self.tree_table.setColumnWidth(6, 220)  # Grader Notes (from Agent 2)

        self.tree_table.setShowGrid(True)
        self.tree_table.setAlternatingRowColors(True)
        self.tree_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.tree_table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.tree_table.setWordWrap(True)  # Excel-like wrap text inside cells
        self.tree_table.setTextElideMode(Qt.ElideNone)
        self.tree_table.setStyleSheet(table_style)
        tree_h_header.sectionResized.connect(
            lambda logicalIndex, oldSize, newSize: self.tree_table.resizeRowsToContents()
        )
        self.tree_table.itemSelectionChanged.connect(self._on_table_selection_changed)
        self.tree_table.cellDoubleClicked.connect(self._on_table_cell_double_clicked)
        table_layout.addWidget(self.tree_table)

        table_box.setMinimumHeight(120)
        bottom_layout.addWidget(table_box, stretch=1)

        # ── Inline Summary Strip (M3 Tonal Banner) ──
        self.summary_bar = QLabel("No case loaded.")
        self.summary_bar.setWordWrap(True)
        self.summary_bar.setTextFormat(Qt.RichText)
        self.summary_bar.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.summary_bar.setContentsMargins(10, 5, 10, 5)
        self.summary_bar.setStyleSheet(
            f"font-size: 12px; color: {_M3_ON_SURFACE}; "
            f"background-color: {_M3_SURFACE_CONTAINER}; "
            f"border: 1px solid #E1E6EE; border-radius: 10px; "
            f"padding: 5px 12px;"
        )
        self.summary_bar.setMinimumHeight(30)
        self.summary_bar.setMaximumHeight(54)
        bottom_layout.addWidget(self.summary_bar, stretch=0)

        # ── Human Involvement Controls (3.3) — M3 Grouped Action Bar ──────────
        hitl_card = _m3_surface_card(radius=12)
        hitl_layout = QHBoxLayout(hitl_card)
        hitl_layout.setContentsMargins(10, 6, 10, 6)
        hitl_layout.setSpacing(6)

        _hitl_lbl = QLabel("Review")
        _hitl_lbl.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {_M3_ON_SURFACE_VARIANT}; padding-right: 4px;"
        )
        hitl_layout.addWidget(_hitl_lbl)

        # Group 1: Edit actions (M3 Filled Tonal pills)
        btn_edit_row     = _md_btn_tonal("📋 Edit Row", _M3_PRIMARY_CONTAINER, _M3_ON_PRIMARY_CONT, "#C2D7FC", "#B1CCFB")
        btn_edit_row.setToolTip("Edit all fields of the selected row together (Status, Matched Elements, Reference Guideline, Evidence, Notes)")
        btn_status       = _md_btn_tonal("✏️ Status")
        btn_feedback     = _md_btn_tonal("💬 Feedback")
        btn_general_note = _md_btn_tonal("📝 General Note")

        # Group 2: Mapping & Revert actions (M3 Outlined pills)
        btn_map          = _md_btn_outlined("➕ Map", _M3_SUCCESS)
        btn_unmap        = _md_btn_outlined("⛔ Unmap", _M3_ERROR)
        btn_clear_note   = _md_btn_outlined("🗑️ Clear Note", _M3_WARNING)
        btn_clear_note.setToolTip("Clear/cancel the note on the selected guideline, fragment, or summary row")
        self.btn_undo    = _md_btn_outlined("↩️ Undo", _M3_ON_SURFACE_VARIANT)
        self.btn_undo.setToolTip("Undo last change (Ctrl+Z)")
        self.btn_undo.setEnabled(False)

        # Group 3: Primary Commit actions (M3 High-emphasis Filled pills, right-aligned)
        btn_save         = _md_btn("💾 Save", _M3_PRIMARY, _M3_ON_PRIMARY)
        btn_continue     = _md_btn("▶ Continue", _M3_SUCCESS, _M3_ON_PRIMARY)

        btn_edit_row.clicked.connect(self._hitl_edit_row)
        btn_status.clicked.connect(self._hitl_change_status)
        btn_feedback.clicked.connect(self._hitl_update_feedback)
        btn_general_note.clicked.connect(self._hitl_edit_general_note)
        btn_clear_note.clicked.connect(self._hitl_clear_note)
        self.btn_undo.clicked.connect(self._hitl_undo)
        btn_map.clicked.connect(self._hitl_map_fragment)
        btn_unmap.clicked.connect(self._hitl_unmap_fragment)
        btn_continue.clicked.connect(lambda: self.continue_pipeline_requested.emit())
        btn_save.clicked.connect(self._save_hitl_changes)

        for btn in (btn_edit_row, btn_status, btn_feedback, btn_general_note):
            hitl_layout.addWidget(btn)
        hitl_layout.addWidget(_m3_divider())
        for btn in (btn_map, btn_unmap, btn_clear_note, self.btn_undo):
            hitl_layout.addWidget(btn)
        hitl_layout.addStretch(1)
        hitl_layout.addWidget(btn_save)
        hitl_layout.addWidget(btn_continue)

        bottom_layout.addWidget(hitl_card, stretch=0)
        main_splitter.addWidget(bottom_widget)

        # Diagram pane ~55% height, guidelines pane ~45%
        main_splitter.setSizes([420, 340])
        main_layout.addWidget(main_splitter, stretch=1)

    # ── Hand-off from Orchestrator ──

    def receive_run_output(self, output_dir: str, case_models_dir: str | None = None) -> None:
        """Pre-fills folders when Orchestrator run completes."""
        self.output_dir_edit.setText(output_dir)
        if output_dir:
            set_log_output_dir(output_dir)
        if case_models_dir:
            self.models_dir_edit.setText(case_models_dir)
        self.refresh_file_lists()

    def select_case(self, case_id: str) -> None:
        """Programmatically select a case by ID in the Aggregate Vector combo.

        Called from Agent 4 Tab when the user clicks a case link.
        """
        target = f"{case_id}.json"
        idx = self.aggregate_combo.findText(target)
        if idx >= 0:
            self.aggregate_combo.setCurrentIndex(idx)
            self._on_aggregate_selected(target)
        else:
            QMessageBox.information(
                self,
                "Case Not Found",
                f"Aggregate vector file '{target}' was not found.\n"
                f"Make sure the pipeline has been run and case {case_id} exists.",
            )

    # ── Pop-out / Detach Windows ──

    def _popout_diagram(self) -> None:
        """Open (or raise) the floating diagram window."""
        case_id = self.current_raw_data.get("case_id", "")
        if self._diag_float and not self._diag_float.isHidden():
            # Already open — just bring to front and refresh diagrams
            if self._diagram_pixmaps:
                self._diag_float.update_diagrams(
                    self._diagram_pixmaps,
                    self._diagram_titles,
                    self._composite_pixmap,
                    self._current_diagram_index,
                )
            elif self.original_pixmap:
                self._diag_float.update_pixmap(self.original_pixmap)
            self._diag_float.set_legend_visible(self._annotate_active)
            self._diag_float.raise_()
            self._diag_float.activateWindow()
            return
        self._diag_float = DiagramFloatWindow(
            pixmap=self.original_pixmap,
            case_title=str(case_id),
            parent=None,          # top-level, not modal
            pixmaps=self._diagram_pixmaps,
            titles=self._diagram_titles,
            composite=self._composite_pixmap,
            current_index=self._current_diagram_index,
        )
        self._diag_float.set_legend_visible(self._annotate_active)
        self._diag_float.show()

    def _popout_table(self) -> None:
        """Open (or raise) the floating compliance table window."""
        case_id = self.current_raw_data.get("case_id", "")
        summary_html = self.summary_bar.text() or self._build_summary_html()
        if self._table_float and not self._table_float.isHidden():
            self._table_float.refresh(self.tree_table, summary_html)
            self._table_float.sync_selection_from(self.tree_table)
            self._table_float.raise_()
            self._table_float.activateWindow()
            return
        self._table_float = TableFloatWindow(
            source_table=self.tree_table,
            summary_html=summary_html,
            case_title=str(case_id),
            parent=None,          # top-level, not modal
        )
        self._table_float.selection_changed.connect(self._on_float_table_selection_changed)
        self._table_float.cell_double_clicked.connect(self._on_table_cell_double_clicked)
        self._table_float.sync_selection_from(self.tree_table)
        self._table_float.show()

    def _on_float_table_selection_changed(self) -> None:
        """Handle selection change inside the floating table, sync to main table & diagram."""
        if self._syncing_selection or not self._table_float:
            return
        self._syncing_selection = True
        try:
            selection = QItemSelection()
            for idx in self._table_float._table.selectionModel().selectedRows():
                row = idx.row()
                if 0 <= row < self.tree_table.rowCount():
                    top_left = self.tree_table.model().index(row, 0)
                    bottom_right = self.tree_table.model().index(row, self.tree_table.columnCount() - 1)
                    selection.select(top_left, bottom_right)
            self.tree_table.selectionModel().select(
                selection, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows
            )
        finally:
            self._syncing_selection = False
        self._on_table_selection_changed()

    # ── Folder Settings ──

    def _open_folder_settings(self) -> None:
        """Open the Folder Settings dialog to configure output & models directories."""
        dlg = FolderSettingsDialog(
            self.output_dir_edit.text(),
            self.models_dir_edit.text(),
            parent=self,
        )
        if dlg.exec():
            out_dir, models_dir = dlg.get_values()
            self.output_dir_edit.setText(out_dir)
            self.models_dir_edit.setText(models_dir)
            if out_dir:
                set_log_output_dir(out_dir)
            self.refresh_file_lists()
            log_action("Agent3", "folder_settings_applied",
                       f"output={out_dir}, models={models_dir}")

    # Legacy browse stubs (kept for any external callers / backward compat)
    def _browse_output_dir(self) -> None:
        self._open_folder_settings()

    def _browse_models_dir(self) -> None:
        self._open_folder_settings()

    # ── File List Refresh ──

    def refresh_file_lists(self) -> None:
        out_dir = self.output_dir_edit.text().strip()
        models_dir = self.models_dir_edit.text().strip()

        # Always run auto-export so any newly finished cases in pipeline_state.json or compliance_vectors.json get written to aggregate/
        if out_dir and os.path.exists(out_dir):
            self._auto_export_per_case(out_dir)

        models = []
        if models_dir and os.path.exists(models_dir):
            models = sorted([f for f in os.listdir(models_dir) if f.endswith((".txt", ".puml"))])

        aggregates = []
        agg_path = Path(out_dir) / "aggregate" if out_dir else None
        if agg_path and agg_path.exists():
            aggregates = sorted([f for f in os.listdir(agg_path) if f.endswith(".json")])

        # Remember currently selected items so refreshing doesn't disrupt user's viewing
        prev_model = self.model_combo.currentText()
        prev_agg = self.aggregate_combo.currentText()

        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_combo.addItems(models)
        if prev_model in models:
            self.model_combo.setCurrentText(prev_model)
        self.model_combo.blockSignals(False)

        self.aggregate_combo.blockSignals(True)
        self.aggregate_combo.clear()
        self.aggregate_combo.addItems(aggregates)
        if prev_agg in aggregates:
            self.aggregate_combo.setCurrentText(prev_agg)
        elif aggregates:
            self.aggregate_combo.setCurrentIndex(0)
        self.aggregate_combo.blockSignals(False)

        # Auto-load reference_guidelines.json if present
        if out_dir:
            ref_path = Path(out_dir) / "reference_guidelines.json"
            if ref_path.exists():
                self._load_reference_guidelines_map(ref_path)

        # Load currently selected aggregate file or first one if nothing was loaded yet
        curr_agg = self.aggregate_combo.currentText()
        if curr_agg and agg_path and (agg_path / curr_agg).exists():
            self._load_aggregate_file(agg_path / curr_agg)

        if self.model_combo.count() > 0:
            self._on_model_selected(self.model_combo.currentText(), sync_case=False)

    def _auto_export_per_case(self, out_dir: str) -> None:
        out_path = Path(out_dir)
        cv_file = out_path / "compliance_vectors.json"
        uf_file = out_path / "uncovered_fragments.json"
        state_file = out_path / "pipeline_state.json"

        cv_map = {}
        uf_map = {}

        # 1. Try loading from compliance_vectors.json & uncovered_fragments.json
        if cv_file.exists():
            try:
                cv_map = json.loads(cv_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        if uf_file.exists():
            try:
                uf_map = json.loads(uf_file.read_text(encoding="utf-8"))
            except Exception:
                pass

        # 2. Try loading / merging from pipeline_state.json (updated live after every completed case!)
        if state_file.exists():
            try:
                state_data = json.loads(state_file.read_text(encoding="utf-8"))
                st_cv = state_data.get("compliance_vectors", {})
                st_uf = state_data.get("uncovered_fragments", {})
                if isinstance(st_cv, dict):
                    for k, v in st_cv.items():
                        if isinstance(v, dict) and k not in cv_map:
                            cv_map[k] = v
                if isinstance(st_uf, dict):
                    for k, v in st_uf.items():
                        if isinstance(v, dict) and k not in uf_map:
                            uf_map[k] = v
            except Exception:
                pass

        if not cv_map:
            return

        try:
            dest_path = out_path / "aggregate"
            dest_path.mkdir(parents=True, exist_ok=True)

            for case_id, cv in cv_map.items():
                if not isinstance(cv, dict):
                    continue
                audit = uf_map.get(case_id, {})
                uf_list = audit.get("uncovered_fragments", []) if isinstance(audit, dict) else []
                merged = {**cv, "uncovered_fragments": uf_list}
                (dest_path / f"{case_id}.json").write_text(
                    json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8"
                )
        except Exception:
            pass

    def _load_reference_guidelines_map(self, ref_file: Path) -> None:
        try:
            data = json.loads(ref_file.read_text(encoding="utf-8"))
            guidelines = data.get("reference_guidelines", []) or []
            self.reference_guidelines_map = {g["id"]: g for g in guidelines if isinstance(g, dict) and "id" in g}
        except Exception:
            self.reference_guidelines_map = {}

    def update_reference_guidelines(self, guidelines_dict: dict | None) -> None:
        """Sync reference guidelines (including Grader Notes) live from Agent 2."""
        if not isinstance(guidelines_dict, dict):
            return
        guidelines = guidelines_dict.get("reference_guidelines", []) or []
        self.reference_guidelines_map = {g["id"]: g for g in guidelines if isinstance(g, dict) and "id" in g}
        if self.compliance_data or self.uncovered_data:
            self._populate_tree_table()

    def _get_grader_notes_for_gid(self, gid: str) -> str:
        """Look up Agent 2's grader_notes for a guideline ID."""
        if not gid:
            return ""
        ref_obj = (
            self.reference_guidelines_map.get(gid)
            or self.reference_guidelines_map.get(gid.replace("G", "G_"))
            or self.reference_guidelines_map.get(gid.replace("G_", "G"))
            or {}
        )
        return str(ref_obj.get("grader_notes") or "").strip()

    # ── Model Code Editing & Rendering Handlers ──

    def _on_model_text_user_edited(self) -> None:
        """Auto-render diagram when model text is edited by the user."""
        text = self.model_text_edit.toPlainText().strip()
        if text:
            render_text = self._build_annotated_puml(text) if self._annotate_active else text
            self._render_diagram(render_text)
            self.model_status_label.setText("Diagram updated from edited code.")

    def _manual_render_model(self) -> None:
        """Manually trigger diagram render and switch to Diagram tab."""
        text = self.model_text_edit.toPlainText().strip()
        if text:
            render_text = self._build_annotated_puml(text) if self._annotate_active else text
            self._render_diagram(render_text)
            self.left_tabs.setCurrentIndex(0)  # Diagram is now tab 0
            self.model_status_label.setText(
                "Annotated diagram rendered." if self._annotate_active else "Diagram rendering triggered."
            )

    # ── Compliance Annotation Overlay ──

    # Status → PlantUML fill color (light enough for text readability)
    _ANNOTATION_COLORS = {
        "Satisfied":           "#C8E6C9",   # light green
        "MAPPED":              "#C8E6C9",
        "Partially-Satisfied": "#FFB74D",   # distinct Material Orange
        "Partially Satisfied": "#FFB74D",
        "Partial":             "#FFB74D",
        "PARTIAL":             "#FFB74D",
        "Not-Satisfied":       "#FFCDD2",   # light red
        "Not Satisfied":       "#FFCDD2",
        "Not-satisfied":       "#FFCDD2",
        "UNOPERATIONALIZED":   "#FFCDD2",
        "Unsatisfied":         "#FFCDD2",
    }

    _STOPWORDS = {
        "that", "this", "with", "from", "have", "been", "will", "shall", "must",
        "should", "when", "each", "their", "which", "where", "rather", "than",
        "and", "the", "for", "not", "but", "all", "any", "has", "had", "use",
        "used", "using", "uses", "can", "are", "were", "did", "does", "into",
        "onto", "also", "its", "they", "them", "then", "some", "such", "only",
        "other", "both", "either", "neither", "about", "above", "after", "before",
        "being", "below", "between", "during", "more", "most", "same",
        "there", "these", "those", "through", "under", "until", "very", "while",
        "state", "states", "notes", "case", "model", "guideline", "reference"
    }

    _GENERIC_NOUNS = {
        "order", "orders", "delivery", "deliveries", "item", "items",
        "vehicle", "state", "states", "data", "info", "system", "service",
        "process", "processing", "status", "type", "types", "activity",
        "place", "view", "update", "generate", "provide", "track", "link", "assign"
    }

    def _on_annotate_toggled(self, checked: bool) -> None:
        """React to the Annotate M3 Filter Chip toggle button."""
        self._annotate_active = checked
        if checked:
            self.btn_annotate.setText("✓ Annotated")
            self.annotate_legend_label.setText(_COMPLIANCE_LEGEND_HTML)
            self.annotate_legend_label.show()
        else:
            self.btn_annotate.setText("Annotate")
            self.annotate_legend_label.hide()

        if self._diag_float and not self._diag_float.isHidden():
            self._diag_float.set_legend_visible(checked)

        # Re-render with or without annotation
        raw = self.model_text_edit.toPlainText().strip()
        if raw:
            render_text = self._build_annotated_puml(raw) if checked else raw
            self._render_diagram(render_text)
            self.model_status_label.setText(
                f"Annotation {'ON' if checked else 'OFF'} — re-rendering…"
            )

    def _get_selected_guideline_ids(self) -> set[str]:
        """Return the set of guideline IDs for all currently selected rows in the table."""
        selected_gids, _ = self._get_selected_table_items()
        return selected_gids

    def _get_selected_table_items(self) -> tuple[set[str], set[int]]:
        """Return (selected_gids, selected_uf_indices) for all currently selected rows in the table."""
        selected_gids: set[str] = set()
        selected_ufs: set[int] = set()
        for idx in self.tree_table.selectionModel().selectedRows():
            item = self.tree_table.item(idx.row(), 0)
            if item:
                meta = item.data(Qt.UserRole)
                if meta:
                    if meta[0] == "g" and meta[1] < len(self.compliance_data):
                        gid = self.compliance_data[meta[1]].get("guideline_id")
                        if gid:
                            selected_gids.add(gid)
                    elif meta[0] == "u" and meta[1] < len(self.uncovered_data):
                        selected_ufs.add(meta[1])
        return selected_gids, selected_ufs

    @staticmethod
    def _strip_quoted(text: str) -> str:
        """Replace double-quoted strings with empty quotes so inner '--' or '->' aren't treated as arrows."""
        return re.sub(r'"[^"]*"', '""', text, flags=re.DOTALL)

    def _extract_element_name(self, line: str) -> tuple[str | None, str | None, str | None]:
        """Extract (kind, name, alias) from a PlantUML element declaration (single or multi-line)."""
        line_s = line.strip()
        unquoted = self._strip_quoted(line_s)

        # Actor (e.g. actor SalesStaff as "Sales Staff" or actor :Customer: as C or actor Customer)
        m = re.match(
            r'^actor\s+(?:"([^"]+)"|:([^:]+):|([A-Za-z0-9_]+))(?:\s+as\s+(?:"([^"]+)"|([A-Za-z0-9_]+)))?',
            line_s,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            name = m.group(1) or m.group(2) or m.group(3)
            alias = m.group(4) or m.group(5)
            return "actor", name.strip(), alias.strip() if alias else None

        # Standalone UseCase (single or multi-line, e.g. usecase "Place Order" as PO or usecase PO as "Place Order\n--...")
        m = re.match(
            r'^(?:usecase\s+)?(?:\(([^)]+)\)|"([^"]+)"|([A-Za-z0-9_]+))(?:\s+as\s+(?:\(([^)]+)\)|"([^"]+)"|([A-Za-z0-9_]+)))?(?:\s+#[0-9a-fA-F]{3,8}|\s+#[a-zA-Z]+)?$',
            line_s,
            re.IGNORECASE | re.DOTALL,
        )
        if m and not re.search(r"-->|<--|->|<-|\.\.>|\.\.|--|==", unquoted):
            name = m.group(1) or m.group(2) or m.group(3)
            alias = m.group(4) or m.group(5) or m.group(6)
            if line_s.lower().startswith("usecase") or line_s.startswith("("):
                return "usecase", name.strip(), alias.strip() if alias else None

        # Class / Interface / Enum / Abstract (e.g. class Customer {)
        m = re.match(r'^(?:class|interface|enum|abstract)\s+"?([A-Za-z0-9_]+)"?(?:\s+as\s+(\w+))?', line_s, re.IGNORECASE)
        if m:
            return "class", m.group(1), m.group(2)

        # State (e.g. state "Payment Pending" as PaymentPending)
        m = re.match(r'^state\s+"?([^"{:\n<]+)"?(?:\s+as\s+(\w+))?', line_s, re.IGNORECASE)
        if m:
            return "state", m.group(1).strip(), m.group(2)

        # Component / Database / Node / Rectangle / Storage / Cloud
        m = re.match(r'^(?:component|database|node|rectangle|storage|cloud|queue|card|file)\s+"?([^"{\[\n]+)"?(?:\s+as\s+(\w+))?', line_s, re.IGNORECASE)
        if m:
            return "component", m.group(1).strip(), m.group(2)

        # Activity (e.g. :Verify order;)
        m = re.match(r'^:\s*([^;#\n]+?)\s*(?:#[^;]+)?;\s*$', line_s)
        if m:
            return "activity", m.group(1).strip(), None

        return None, None, None

    @staticmethod
    def _normalize_label(raw: str) -> tuple[str, str]:
        """Return (full_normalized, primary_title) for a PlantUML label (handling \\n, real newlines, '--', UC prefix)."""
        text = raw.strip().strip('"').replace("\\n", "\n")
        # Primary title is the part before an extension-points separator '--'
        primary = re.split(r'\n\s*--\s*(?:\n|$)|\s+--\s+', text, maxsplit=1)[0]
        full_norm = re.sub(r'\s+', ' ', text).strip().lower()
        primary_norm = re.sub(r'\s+', ' ', primary).strip().lower()
        # Strip leading UC numbering like "uc7: " if present
        primary_norm = re.sub(r'^uc\d*\s*:\s*', '', primary_norm).strip()
        return full_norm, primary_norm

    def _match_name_to_guideline(
        self,
        name: str,
        alias: str | None,
        guideline_text: str,
        explicit_elements: list[str] | None = None,
        kind: str | None = None,
    ) -> bool:
        """Check whether an element name or alias matches the guideline text or explicit matched_elements."""
        if not name:
            return False

        clean_name, primary_name = self._normalize_label(name)
        clean_alias, primary_alias = self._normalize_label(alias) if alias else ("", "")

        # 1. Direct match with explicit matched_elements if provided
        if explicit_elements:
            _PREFIX_KIND = {
                "actor": "actor",
                "uc": "usecase",
                "usecase": "usecase",
                "class": "class",
                "interface": "class",
                "enum": "class",
                "state": "state",
                "component": "component",
            }
            for elem in explicit_elements:
                if not elem:
                    continue
                elem_lower = re.sub(r'\s+', ' ', elem.strip().replace("\\n", " ")).lower()
                m_pref = re.match(r'^(actor|uc|usecase|class|state|component|interface|enum)\d*\s*:\s*', elem_lower)
                expected_kind = _PREFIX_KIND.get(m_pref.group(1)) if m_pref else None
                if kind and expected_kind and kind != expected_kind:
                    continue

                clean_elem = re.sub(r'^(?:actor|uc\d*|usecase|class|state|component|interface|enum)\s*:\s*', '', elem_lower).strip()
                if not clean_elem:
                    continue

                candidates = [c for c in (clean_name, primary_name, clean_alias, primary_alias) if c]
                for cand in candidates:
                    if cand == elem_lower or cand == clean_elem:
                        return True
                    if len(cand) >= 3 and (cand in elem_lower or cand in clean_elem):
                        return True
                    if len(clean_elem) >= 3 and re.search(r'\b' + re.escape(clean_elem) + r'\b', cand):
                        return True
            return False

        # 2. Text matching against guideline evidence / description
        g_text_lower = guideline_text.lower()
        candidates = [primary_name or name]
        if alias:
            candidates.append(primary_alias or alias)

        for cand in candidates:
            clean = cand.strip('"').lower()
            if len(clean) >= 3 and clean in g_text_lower:
                return True

            words = re.findall(r'[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\b)|[a-zA-Z]{3,}', cand)
            words = [w.lower() for w in words if len(w) >= 3 and w.lower() not in self._STOPWORDS]
            if not words:
                continue

            if len(words) == 1:
                w = words[0]
                if re.search(r'\b' + re.escape(w) + r'(?:s|es|ed|ing)?\b', g_text_lower):
                    return True
            else:
                specific_words = [w for w in words if w not in self._GENERIC_NOUNS]
                if specific_words:
                    if all(re.search(r'\b' + re.escape(w) + r'(?:s|es|ed|ing)?\b', g_text_lower) for w in specific_words):
                        return True
                else:
                    if all(re.search(r'\b' + re.escape(w) + r'(?:s|es|ed|ing)?\b', g_text_lower) for w in words):
                        return True

        return False

    def _match_element_to_guideline(self, line: str, guideline_text: str, explicit_elements: list[str] | None = None) -> bool:
        """Check whether a PlantUML element declaration specifically matches the guideline text or explicit matched_elements."""
        kind, name, alias = self._extract_element_name(line)
        if not kind or not name:
            return False
        return self._match_name_to_guideline(name, alias, guideline_text, explicit_elements, kind=kind)

    def _build_annotated_puml(self, puml_text: str, selected_gids: set[str] | None = None, selected_ufs: set[int] | None = None) -> str:
        """
        Inject PlantUML fill-color directives into model elements that match
        the compliance guideline(s) or uncovered fragments. If specific rows are selected
        in the table, highlights ONLY those rows; if no row is selected, annotates all
        satisfied and partially-satisfied guidelines.
        """
        if not self.compliance_data and not self.uncovered_data:
            return puml_text

        if selected_gids is None and selected_ufs is None:
            selected_gids, selected_ufs = self._get_selected_table_items()
        elif selected_gids is None:
            selected_gids = set()
        if selected_ufs is None:
            selected_ufs = set()

        has_explicit_selection = bool(selected_gids or selected_ufs)

        # Colors are applied ONLY when the user explicitly selects a row (guideline / fragment).
        if not has_explicit_selection:
            return puml_text

        # If the file contains multiple @startuml...@enduml diagrams, annotate each independently
        diagram_blocks = split_puml_diagrams(puml_text)
        if len(diagram_blocks) > 1:
            annotated_blocks = [
                self._build_annotated_puml(block, selected_gids=selected_gids, selected_ufs=selected_ufs)
                for block in diagram_blocks
            ]
            return "\n\n".join(annotated_blocks)

        lines = puml_text.split("\n")

        # Inline "(Name)" use-case injection is only safe in genuine Use Case diagrams.
        # In class diagrams "(A, B)" is association-class syntax, and injecting a
        # usecase line there switches PlantUML's diagram type and breaks compilation.
        _non_uc_decl = re.compile(
            r'^\s*(?:class|enum|interface|abstract|entity|state|object|map|json|participant|component|node)\b',
            re.IGNORECASE,
        )
        is_usecase_diagram = not any(_non_uc_decl.match(l) for l in lines) and any(
            re.match(r'^\s*(?:usecase\b|actor\b|\()', l, re.IGNORECASE) for l in lines
        )

        # Build: (guideline_text, fill_color, guideline_id, explicit_elements)
        targets: list[tuple[str, str, str, list[str]]] = []
        selected_items: list[dict] = []

        # 1. Guidelines
        for g in self.compliance_data:
            gid = g.get("guideline_id", "")
            # If user selected specific rows, filter to only those
            if has_explicit_selection and gid not in selected_gids:
                continue

            status_raw = g.get("compliance_status", "") or g.get("label", "")
            fill = self._ANNOTATION_COLORS.get(status_raw)
            if not fill:
                s_lower = status_raw.lower().replace("-", " ").replace("_", " ")
                if "part" in s_lower:
                    fill = "#FFB74D"
                elif "not" in s_lower or "unop" in s_lower or "unsat" in s_lower:
                    fill = "#FFCDD2"
                elif "sat" in s_lower or "map" in s_lower:
                    fill = "#C8E6C9"

            if not fill:
                continue

            selected_items.append(g)
            evidence = (g.get("evidence", "") or "").strip()
            ref_name = (g.get("guideline_name", "") or g.get("reference_guideline", "") or "").strip()
            notes    = (g.get("notes", "") or "").strip()
            # Use specific evidence as primary matching text
            target_text = evidence if evidence else (ref_name + " " + notes)
            explicit_elems = g.get("matched_elements") or g.get("matched_classes") or g.get("matched_states") or []
            if isinstance(explicit_elems, str):
                explicit_elems = [e.strip() for e in explicit_elems.split(",") if e.strip()]
            targets.append((target_text.lower(), fill, gid, explicit_elems))

        # 2. Uncovered Fragments
        if self.uncovered_data:
            for uf_idx, uf in enumerate(self.uncovered_data):
                if has_explicit_selection and uf_idx not in selected_ufs:
                    continue

                lbl = uf.get("label", "Alternative")
                fill = "#E1BEE7" if lbl == "Alternative" else "#FFCDD2"
                frag_desc = (uf.get("fragment", uf.get("fragment_description", uf.get("description", ""))) or "").strip()
                reason = (uf.get("reason", "") or "").strip()
                target_text = frag_desc if frag_desc else reason
                explicit_elems = (
                    uf.get("matched_elements")
                    or uf.get("matched_classes")
                    or uf.get("matched_states")
                    or uf.get("elements")
                    or uf.get("matched_element")
                    or uf.get("model_elements")
                    or []
                )
                if isinstance(explicit_elems, str):
                    explicit_elems = [e.strip() for e in explicit_elems.split(",") if e.strip()]

                if explicit_elems or target_text:
                    selected_items.append({"guideline_id": f"Frag #{uf_idx+1}", "compliance_status": lbl})
                    targets.append((target_text.lower(), fill, f"Frag #{uf_idx+1}", explicit_elems))

        if not targets:
            return puml_text

        # Group multi-line quoted element declarations (e.g. usecase Alias as "Title\n--\n...")
        logical_blocks: list[list[str]] = []
        i = 0
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            stripped_lower = stripped.lower()
            if (
                stripped
                and not any(stripped_lower.startswith(p) for p in self._PUML_SKIP_PREFIXES)
                and stripped.count('"') % 2 == 1
                and any(stripped_lower.startswith(k) for k in ("usecase ", "actor ", "state ", "component ", "rectangle "))
            ):
                block = [line]
                quote_count = stripped.count('"')
                j = i + 1
                while j < len(lines) and quote_count % 2 == 1:
                    block.append(lines[j])
                    quote_count += lines[j].count('"')
                    j += 1
                logical_blocks.append(block)
                i = j
            else:
                logical_blocks.append([line])
                i += 1

        # Track elements explicitly declared in standalone lines / multi-line blocks
        declared_names: set[str] = set()
        for block in logical_blocks:
            block_text = "\n".join(block)
            stripped = block_text.strip()
            if not stripped or any(stripped.lower().startswith(p) for p in self._PUML_SKIP_PREFIXES):
                continue
            if re.search(r"-->|<--|->|<-|\.\.>|\.\.|--|==", self._strip_quoted(stripped)):
                continue
            kind, name, alias = self._extract_element_name(block_text)
            if name:
                full_n, prim_n = self._normalize_label(name)
                declared_names.add(full_n)
                if prim_n:
                    declared_names.add(prim_n)
            if alias:
                full_a, prim_a = self._normalize_label(alias)
                declared_names.add(full_a)
                if prim_a:
                    declared_names.add(prim_a)

        # Inject colors into standalone lines / multi-line blocks and detect inline use cases
        annotated_lines = []
        container_stack: list[int] = []
        container_injections: dict[int | None, list[str]] = {}
        injected_names: set[str] = set()

        for block in logical_blocks:
            block_text = "\n".join(block)
            stripped = block_text.strip()
            stripped_lower = stripped.lower()

            is_container_start = False
            if len(block) == 1 and "{" in stripped and not any(stripped_lower.startswith(k) for k in ("note", "class ", "interface ", "enum ", "state ")):
                is_container_start = True

            colored_block = self._inject_puml_color(block_text, targets)
            colored_lines = colored_block.split("\n")
            annotated_idx = len(annotated_lines)
            annotated_lines.extend(colored_lines)

            if is_container_start:
                container_stack.append(annotated_idx)
            elif len(block) == 1 and "}" in stripped and container_stack:
                container_stack.pop()

            # Detect inline use cases inside relationship lines
            if is_usecase_diagram and len(block) == 1 and re.search(r"-->|<--|->|<-|\.\.>|\.\.|--|==", self._strip_quoted(stripped)):
                rel_part = stripped.split(":", 1)[0]
                inline_ucs = re.findall(r'\(([^)\n]+)\)', rel_part)
                for uc in inline_ucs:
                    uc_clean = uc.strip()
                    uc_key = uc_clean.lower()
                    if not uc_clean or "," in uc_clean or uc_key in declared_names or uc_key in injected_names:
                        continue

                    for item in targets:
                        g_text = item[0]
                        fill   = item[1]
                        explicit_elems = item[3] if len(item) > 3 else None
                        if self._match_name_to_guideline(uc_clean, None, g_text, explicit_elems, kind="usecase"):
                            current_container = container_stack[-1] if container_stack else None
                            if current_container not in container_injections:
                                container_injections[current_container] = []
                            indent = "  " if current_container is not None else ""
                            container_injections[current_container].append(f"{indent}usecase ({uc_clean}) {fill}")
                            injected_names.add(uc_key)
                            break

        final_lines = []
        for idx, line in enumerate(annotated_lines):
            final_lines.append(line)
            if idx in container_injections:
                final_lines.extend(container_injections[idx])

        if None in container_injections:
            insert_pos = 0
            for i, l in enumerate(final_lines):
                if l.strip().lower().startswith("@startuml"):
                    insert_pos = i + 1
                    break
            final_lines = final_lines[:insert_pos] + container_injections[None] + final_lines[insert_pos:]

        final_lines = self._insert_legend(final_lines, selected_items)
        return "\n".join(final_lines)

    # Lines that must NEVER be colored — PlantUML keywords / structural elements
    _PUML_SKIP_PREFIXES = (
        "'", "/'", "@", "!",
        "skinparam", "hide ", "show ", "scale ",
        "title", "header", "footer", "caption",
        "note", "end note", "rnote", "hnote",
        "legend", "endlegend",
        "if ", "else", "elseif", "endif",
        "while", "endwhile", "repeat", "backward",
        "fork", "end fork", "split", "end split",
        "start", "stop", "end",
        "-->", "<--", "->", "<-", "==>", "..>",
        "-[", "<|", "*--", "o--",
        "activate", "deactivate", "destroy",
        "group", "end group", "loop", "opt", "alt", "break",
        "ref over", "critical",
        "package", "namespace", "frame",
        "together", "partition", "swimlane",
        "#", "|",
    )

    def _inject_puml_color(self, line: str, targets: list) -> str:
        """
        Safe color injection.  Returns the original line if we cannot determine
        the correct injection point, preventing any 400 errors.
        """
        stripped = line.strip()
        if not stripped:
            return line

        stripped_lower = stripped.lower()

        # Skip any line that starts with a known keyword/directive
        if any(stripped_lower.startswith(p) for p in self._PUML_SKIP_PREFIXES):
            return line

        # Also skip lines containing arrow operators outside quoted strings
        if re.search(r"-->|<--|->|<-|\.\.>|\.\.|--|==", self._strip_quoted(stripped)):
            return line

        line_lower = stripped_lower

        # Match element against target guidelines
        color = ""
        for item in targets:
            g_text = item[0]
            fill   = item[1]
            gid    = item[2]
            explicit_elems = item[3] if len(item) > 3 else None
            if self._match_element_to_guideline(line, g_text, explicit_elems):
                color = fill
                break

        if not color:
            return line

        # ── State diagrams: state ... [as alias] [<<stereo>>] [{ or : or end] ──
        if line_lower.startswith("state "):
            m_block = re.search(r'(\s*\{|\s*:.*)$', line)
            if m_block:
                main_part = line[:m_block.start()].rstrip()
                suffix = line[m_block.start():]
            else:
                main_part = line.rstrip()
                suffix = ""
            main_part = re.sub(r'\s*#[0-9a-fA-F]{3,8}\b|\s*#[a-zA-Z]+\b', '', main_part)
            return f"{main_part} {color}{suffix}"

        # ── Activity new-style: :Step text; → :Step text #color; ──
        m_act = re.match(r'^(\s*:)([^;#\n]+?)(\s*)(?:#[0-9a-fA-F]{3,8}|#[a-zA-Z]+)?(;.*)$', line)
        if m_act:
            pre, text, sp, suffix = m_act.groups()
            return f"{pre}{text} {color}{suffix}"

        # ── Class / interface / enum / abstract ──
        if any(line_lower.startswith(k) for k in ("class ", "interface ", "enum ", "abstract ")):
            m_cls = re.match(
                r'^(\s*(?:class|interface|enum|abstract)\s+"?[^"{:\s<]+"?(?:\s+as\s+\w+)?(?:\s+<<[^>]+>>)?)(.*)$',
                line,
                re.IGNORECASE,
            )
            if m_cls:
                head, tail = m_cls.group(1), m_cls.group(2)
                head = re.sub(r'\s*#[0-9a-fA-F]{3,8}\b|\s*#[a-zA-Z]+\b', '', head)
                tail = re.sub(r'\s*#[0-9a-fA-F]{3,8}\b|\s*#[a-zA-Z]+\b', '', tail)
                return f"{head} {color}{tail}"
            m_block = re.search(r'(\s*\{.*)$', line)
            if m_block:
                main_part = line[:m_block.start()].rstrip()
                suffix = line[m_block.start():]
            else:
                main_part = line.rstrip()
                suffix = ""
            main_part = re.sub(r'\s*#[0-9a-fA-F]{3,8}\b|\s*#[a-zA-Z]+\b', '', main_part)
            return f"{main_part} {color}{suffix}"

        # ── Component / database / node / rectangle / storage / cloud / queue / card / file ──
        if any(line_lower.startswith(k) for k in ("component ", "database ", "node ", "rectangle ", "storage ", "cloud ", "queue ", "card ", "file ")):
            m_block = re.search(r'(\s*\[.*|\s*\{.*)$', line)
            if m_block:
                main_part = line[:m_block.start()].rstrip()
                suffix = line[m_block.start():]
            else:
                main_part = line.rstrip()
                suffix = ""
            main_part = re.sub(r'\s*#[0-9a-fA-F]{3,8}\b|\s*#[a-zA-Z]+\b', '', main_part)
            return f"{main_part} {color}{suffix}"

        # ── UseCase ──
        if line_lower.startswith("usecase ") or (stripped.startswith("(") and stripped.endswith(")")):
            collapsed = line
            if "\n" in collapsed:
                # PlantUML rejects trailing #color after a multi-line quoted string;
                # collapse real newlines inside the block to \n so #color is valid.
                parts = [p.strip() for p in collapsed.splitlines()]
                leading_ws = collapsed[: len(collapsed) - len(collapsed.lstrip(" \t"))]
                collapsed = leading_ws + "\\n".join(parts)
            main_part = re.sub(r'\s*#[0-9a-fA-F]{3,8}\s*$|\s*#[a-zA-Z]+\s*$', '', collapsed.rstrip())
            return f"{main_part} {color}"

        # ── Sequence participant / actor / boundary / control / collections / entity ──
        if any(line_lower.startswith(k) for k in ("participant ", "actor ", "boundary ", "control ", "collections ", "entity ")):
            collapsed = line
            if "\n" in collapsed:
                parts = [p.strip() for p in collapsed.splitlines()]
                leading_ws = collapsed[: len(collapsed) - len(collapsed.lstrip(" \t"))]
                collapsed = leading_ws + "\\n".join(parts)
            main_part = re.sub(r'\s*#[0-9a-fA-F]{3,8}\s*$|\s*#[a-zA-Z]+\s*$', '', collapsed.rstrip())
            return f"{main_part} {color}"

        # ── No safe injection found — return original unchanged ──
        return line

    def _insert_legend(self, lines: list[str], selected_items: list | None = None) -> list[str]:
        """
        Insert a plain-text color legend before @enduml showing the highlighted guideline(s).
        """
        if not selected_items:
            return lines

        g_labels = [f"{g.get('guideline_id', '')} ({g.get('compliance_status', '')})" for g in selected_items]
        g_str = ", ".join(g_labels[:4])
        if len(g_labels) > 4:
            g_str += f" +{len(g_labels)-4} more"

        legend = [
            "legend bottom right",
            f"  Highlight: {g_str}",
            "endlegend",
        ]
        for i in range(len(lines) - 1, -1, -1):
            if lines[i].strip().lower().startswith("@enduml"):
                return lines[:i] + legend + lines[i:]
        return lines + legend

    def _save_model_file(self) -> None:
        """Save edited model code back to the model file on disk."""
        model_name = self.model_combo.currentText().strip()
        m_dir = self.models_dir_edit.text().strip()
        if not model_name or not m_dir:
            QMessageBox.warning(self, "Missing Information", "No model or models directory selected.")
            return
        m_path = Path(m_dir) / model_name
        if not m_path.exists():
            candidates = list(Path(m_dir).glob(f"{model_name}*"))
            if candidates:
                m_path = candidates[0]
        try:
            m_path.write_text(self.model_text_edit.toPlainText(), encoding="utf-8")
            QMessageBox.information(self, "Saved", f"Model file saved successfully to {m_path.name}.")
            log_action("Agent3", "save_model_file", f"file={m_path.name}")
            self.model_status_label.setText(f"Saved to {m_path.name}.")
        except Exception as exc:
            QMessageBox.critical(self, "Save Error", f"Failed to save model file: {exc}")

    # ── Selection Event Handlers ──

    def _on_model_selected(self, model_name: str, sync_case: bool = True) -> None:
        if not model_name:
            return

        # Auto-select matching Case (.json) in aggregate_combo (e.g. group12.txt -> group12.json)
        if sync_case and self.aggregate_combo.count() > 0:
            model_stem = Path(model_name).stem.lower()
            matched_agg_idx = -1
            for idx in range(self.aggregate_combo.count()):
                item_text = self.aggregate_combo.itemText(idx)
                if Path(item_text).stem.lower() == model_stem:
                    matched_agg_idx = idx
                    break
            if matched_agg_idx >= 0 and matched_agg_idx != self.aggregate_combo.currentIndex():
                matched_agg_name = self.aggregate_combo.itemText(matched_agg_idx)
                self.aggregate_combo.blockSignals(True)
                self.aggregate_combo.setCurrentIndex(matched_agg_idx)
                self.aggregate_combo.blockSignals(False)
                log_action("Agent3", "case_select", f"aggregate={matched_agg_name}")
                out_dir = self.output_dir_edit.text().strip()
                agg_path = Path(out_dir) / "aggregate" / matched_agg_name
                if agg_path.exists():
                    self._load_aggregate_file(agg_path)

        m_dir = self.models_dir_edit.text().strip()
        if not m_dir:
            return

        m_path = Path(m_dir) / model_name
        if not m_path.exists():
            candidates = list(Path(m_dir).glob(f"{model_name}*"))
            if candidates:
                m_path = candidates[0]

        if m_path.exists() and m_path.is_file():
            try:
                content = m_path.read_text(encoding="utf-8")
                self._current_diagram_index = 0
                self._last_single_diagram_index = 0
                self.model_text_edit.blockSignals(True)
                self.model_text_edit.setPlainText(content)
                self.model_text_edit.blockSignals(False)
                render_text = self._build_annotated_puml(content) if self._annotate_active else content
                self._render_diagram(render_text)
            except Exception as exc:
                self.model_text_edit.blockSignals(True)
                self.model_text_edit.setPlainText(f"Error reading model file: {exc}")
                self.model_text_edit.blockSignals(False)

    def _on_aggregate_selected(self, agg_name: str) -> None:
        if not agg_name:
            return
        log_action("Agent3", "case_select", f"aggregate={agg_name}")
        out_dir = self.output_dir_edit.text().strip()
        agg_path = Path(out_dir) / "aggregate" / agg_name
        if agg_path.exists():
            self._load_aggregate_file(agg_path)

        # Auto select matching model (prefer exact stem match over prefix match)
        cid = Path(agg_name).stem
        cid_lower = cid.lower()
        matched_idx = -1
        for idx in range(self.model_combo.count()):
            item_text = self.model_combo.itemText(idx)
            if Path(item_text).stem.lower() == cid_lower:
                matched_idx = idx
                break
        if matched_idx < 0:
            for idx in range(self.model_combo.count()):
                item_text = self.model_combo.itemText(idx)
                if item_text.startswith(cid):
                    matched_idx = idx
                    break

        if matched_idx >= 0:
            self.model_combo.blockSignals(True)
            self.model_combo.setCurrentIndex(matched_idx)
            self.model_combo.blockSignals(False)
            self._on_model_selected(self.model_combo.itemText(matched_idx), sync_case=False)
        elif self.model_combo.count() > 0:
            self._on_model_selected(self.model_combo.currentText(), sync_case=False)

    # ── Load Aggregate File ──

    def _load_aggregate_file(self, agg_path: Path) -> None:
        try:
            data = json.loads(agg_path.read_text(encoding="utf-8"))
            self.current_raw_data = data
            cid = str(data.get("case_id", agg_path.stem))

            existing = data.get("existing_mapping", []) or []
            potential = data.get("potential_found", []) or []
            existing_ids = {e.get("guideline_id") for e in existing if isinstance(e, dict)}
            for p in potential:
                if isinstance(p, dict) and p.get("guideline_id") not in existing_ids:
                    existing.append(p)

            self.compliance_data = []
            for entry in existing:
                if not isinstance(entry, dict):
                    continue
                gid = entry.get("guideline_id", "")
                status = entry.get("compliance_status", "")
                ev = entry.get("evidence", "")
                ref_gl = entry.get("reference_guideline", "")
                notes = entry.get("notes", "")

                if not ref_gl:
                    ref_obj = self.reference_guidelines_map.get(gid, {}) or self.reference_guidelines_map.get(gid.replace("G", "G_"), {})
                    g_name = entry.get("guideline_name") or ref_obj.get("guideline_name") or ""
                    g_desc = ref_obj.get("description") or ref_obj.get("guideline_description") or entry.get("description", "")
                    if g_name and g_desc and not g_desc.startswith(g_name):
                        ref_gl = f"{g_name}: {g_desc}"
                    else:
                        ref_gl = g_name or g_desc or f"Guideline {gid}"

                matched_elems = entry.get("matched_elements") or entry.get("matched_classes") or entry.get("matched_states") or []
                if isinstance(matched_elems, list):
                    matched_elems_str = ", ".join(str(x) for x in matched_elems)
                else:
                    matched_elems_str = str(matched_elems) if matched_elems else ""

                self.compliance_data.append({
                    "guideline_id": gid,
                    "label": status,
                    "compliance_status": status,
                    "matched_elements": matched_elems_str,
                    "reference_guideline": ref_gl,
                    "evidence": ev,
                    "notes": notes,
                    "guideline_name": entry.get("guideline_name", ""),
                    "description": entry.get("description", entry.get("guideline_description", "")),
                })

            self.uncovered_data = data.get("uncovered_fragments", []) or []
            self._populate_tree_table()

            score_pct = data.get("score_pct", "")
            score_str = f" | Score: {score_pct}%" if score_pct != "" else ""
            self.status_label.setText(
                f"Case {cid} — {len(self.compliance_data)} guidelines"
            )

            # Re-render diagram with compliance annotations if active
            if self._annotate_active:
                raw_m = self.model_text_edit.toPlainText().strip()
                if raw_m:
                    render_text = self._build_annotated_puml(raw_m)
                    self._render_diagram(render_text)

            self._update_undo_button_state()

        except Exception as exc:
            QMessageBox.critical(self, "Load Error", str(exc))

    # ── Populate Table ──

    def _populate_tree_table(self) -> None:
        self.tree_table.setRowCount(0)
        row = 0

        # Guidelines
        for idx, g in enumerate(self.compliance_data):
            self.tree_table.insertRow(row)
            gid = str(g.get("guideline_id") or "")
            status = str(g.get("label") or g.get("compliance_status") or "")
            matched = str(g.get("matched_elements") or "")
            ref_gl = str(g.get("reference_guideline") or "")
            ev = str(g.get("evidence") or "")
            notes = str(g.get("notes") or "")
            grader_notes = self._get_grader_notes_for_gid(gid) or str(g.get("grader_notes") or "").strip()

            item_id = QTableWidgetItem(gid)
            item_status = QTableWidgetItem(status)
            item_matched = QTableWidgetItem(matched)
            item_ref = QTableWidgetItem(ref_gl)
            item_ev = QTableWidgetItem(ev)
            item_notes = QTableWidgetItem(notes)
            item_grader = QTableWidgetItem(grader_notes)
            if grader_notes:
                item_grader.setForeground(QColor("#4E342E"))
                item_grader.setToolTip(grader_notes)

            # Color coding
            if status == "Satisfied":
                item_status.setForeground(QColor("#2e7d32"))
            elif status == "Partially-Satisfied":
                item_status.setForeground(QColor("#ef6c00"))
            elif status == "Not-Satisfied":
                item_status.setForeground(QColor("#c62828"))

            if matched:
                item_matched.setForeground(QColor("#0d47a1"))
                f = item_matched.font()
                f.setBold(True)
                item_matched.setFont(f)

            self.tree_table.setItem(row, 0, item_id)
            self.tree_table.setItem(row, 1, item_status)
            self.tree_table.setItem(row, 2, item_matched)
            self.tree_table.setItem(row, 3, item_ref)
            self.tree_table.setItem(row, 4, item_ev)
            self.tree_table.setItem(row, 5, item_notes)
            self.tree_table.setItem(row, 6, item_grader)

            # Store metadata
            item_id.setData(Qt.UserRole, ("g", idx))
            row += 1

        # Section 2: Uncovered Fragments
        if self.uncovered_data:
            self.tree_table.insertRow(row)
            self.tree_table.setItem(row, 0, QTableWidgetItem("---"))
            self.tree_table.setItem(row, 1, QTableWidgetItem("UNCOVERED"))
            self.tree_table.setItem(row, 2, QTableWidgetItem("FRAGMENTS ---"))
            self.tree_table.setItem(row, 3, QTableWidgetItem(""))
            self.tree_table.setItem(row, 4, QTableWidgetItem(""))
            self.tree_table.setItem(row, 5, QTableWidgetItem(""))
            self.tree_table.setItem(row, 6, QTableWidgetItem(""))
            self._set_row_background(row, QColor("#eeeeee"), font_bold=True)
            row += 1

            for idx, uf in enumerate(self.uncovered_data):
                self.tree_table.insertRow(row)
                lbl = str(uf.get("label") or "Alternative")
                snip = str(uf.get("fragment") or uf.get("fragment_description") or uf.get("description") or "")
                matched_raw = (
                    uf.get("matched_elements")
                    or uf.get("matched_classes")
                    or uf.get("matched_states")
                    or uf.get("elements")
                    or uf.get("matched_element")
                    or uf.get("model_elements")
                    or []
                )
                if isinstance(matched_raw, list):
                    matched_str = ", ".join(str(x) for x in matched_raw if x)
                else:
                    matched_str = str(matched_raw) if matched_raw else ""

                ref_gl = str(uf.get("reference_guideline") or "").strip()
                if not ref_gl:
                    rel_ids = (
                        uf.get("related_guideline_ids")
                        or uf.get("related_guideline_id")
                        or uf.get("guideline_id")
                        or []
                    )
                    if isinstance(rel_ids, str):
                        rel_ids = [x.strip() for x in rel_ids.split(",") if x.strip()]
                    if isinstance(rel_ids, list) and rel_ids:
                        formatted_refs = []
                        for rel_gid in rel_ids:
                            rel_gid_str = str(rel_gid).strip()
                            if not rel_gid_str:
                                continue
                            ref_obj = (
                                self.reference_guidelines_map.get(rel_gid_str)
                                or self.reference_guidelines_map.get(rel_gid_str.replace("G", "G_"))
                                or {}
                            )
                            g_name = ref_obj.get("guideline_name") or ref_obj.get("name") or ""
                            formatted_refs.append(f"{rel_gid_str}: {g_name}" if g_name else rel_gid_str)
                        ref_gl = ", ".join(formatted_refs)
                notes = str(uf.get("notes") or "")

                item_id = QTableWidgetItem("Frag")
                item_lbl = QTableWidgetItem(lbl)
                item_lbl.setForeground(QColor("#6a1b9a"))

                item_matched = QTableWidgetItem(matched_str)
                if matched_str:
                    item_matched.setForeground(QColor("#6a1b9a"))
                    f = item_matched.font()
                    f.setBold(True)
                    item_matched.setFont(f)
                    item_matched.setToolTip(matched_str)

                item_snip = QTableWidgetItem(snip)
                if snip:
                    item_snip.setToolTip(snip)

                item_ref = QTableWidgetItem(ref_gl)
                item_notes = QTableWidgetItem(notes)

                # Show related guideline's Grader Notes (from Agent 2) if available
                uf_rel_ids = uf.get("related_guideline_ids") or uf.get("related_guideline_id") or uf.get("guideline_id") or []
                if isinstance(uf_rel_ids, str):
                    uf_rel_ids = [x.strip() for x in uf_rel_ids.split(",") if x.strip()]
                uf_grader_parts = []
                if isinstance(uf_rel_ids, list):
                    for rel_gid in uf_rel_ids:
                        gn = self._get_grader_notes_for_gid(str(rel_gid).strip())
                        if gn:
                            uf_grader_parts.append(f"[{rel_gid}] {gn}" if len(uf_rel_ids) > 1 else gn)
                uf_grader_str = "\n".join(uf_grader_parts)
                item_grader = QTableWidgetItem(uf_grader_str)
                if uf_grader_str:
                    item_grader.setForeground(QColor("#4E342E"))
                    item_grader.setToolTip(uf_grader_str)

                self.tree_table.setItem(row, 0, item_id)
                self.tree_table.setItem(row, 1, item_lbl)
                self.tree_table.setItem(row, 2, item_matched)
                self.tree_table.setItem(row, 3, item_ref)
                self.tree_table.setItem(row, 4, item_snip)
                self.tree_table.setItem(row, 5, item_notes)
                self.tree_table.setItem(row, 6, item_grader)

                item_id.setData(Qt.UserRole, ("u", idx))
                row += 1

        # Section 3: Summary Header
        self.tree_table.insertRow(row)
        item_sum = QTableWidgetItem("📊 SUMMARY")
        self.tree_table.setItem(row, 0, item_sum)
        self.tree_table.setItem(row, 1, QTableWidgetItem("CASE ASSESSMENT"))
        
        n_sat = sum(1 for g in self.compliance_data if g.get("compliance_status") in ("Satisfied", "MAPPED"))
        n_part = sum(1 for g in self.compliance_data if g.get("compliance_status") in ("Partially-Satisfied", "Partial"))
        n_not = sum(1 for g in self.compliance_data if g.get("compliance_status") in ("Not-Satisfied", "UNOPERATIONALIZED", "UNMAPPED", "NOT-SATISFIED", "NOT_SATISFIED", "Not Satisfied"))
        total_g = len(self.compliance_data)
        pts = n_sat * self.sat_weight + n_part * self.part_weight + n_not * self.not_weight
        max_pts = total_g * self.sat_weight if total_g > 0 else 1.0
        base_pct = (pts / max_pts * 100.0) if max_pts > 0 else 0.0

        deduction_val = float(self.current_raw_data.get("score_deduction", self.current_raw_data.get("manual_deduction", 0.0)) or 0.0)
        adjustment = float(
            self.current_raw_data.get(
                "score_adjustment",
                self.current_raw_data.get("manual_adjustment", -deduction_val)
            ) or 0.0
        )
        raw_pct = self.current_raw_data.get("score_pct")
        if raw_pct is not None:
            try:
                pct = float(raw_pct)
            except (ValueError, TypeError):
                pct = max(0.0, min(100.0, base_pct + adjustment))
        else:
            pct = max(0.0, min(100.0, base_pct + adjustment))

        if adjustment > 0:
            adj_str = f" [+{adjustment:g}% factor]"
        elif adjustment < 0:
            adj_str = f" [{adjustment:g}% manual deduction]"
        else:
            adj_str = ""
        score_info = f"Score: {pct:.1f}% ({pts:g}/{total_g} pts){adj_str} — Click for full details" if total_g > 0 else "Click to view case score & assessment"

        gen_notes = self.current_raw_data.get(
            "general_notes",
            self.current_raw_data.get("reviewer_notes", self.current_raw_data.get("general_comment", ""))
        )

        self.tree_table.setItem(row, 2, QTableWidgetItem(""))
        self.tree_table.setItem(row, 3, QTableWidgetItem(score_info))
        self.tree_table.setItem(row, 4, QTableWidgetItem(""))

        note_display = []
        if adjustment > 0:
            note_display.append(f"[+{adjustment:g}% factor]")
        elif adjustment < 0:
            note_display.append(f"[{adjustment:g}% deduction]")
        if gen_notes:
            note_display.append(gen_notes)
        note_text = " ".join(note_display)

        item_gen_note = QTableWidgetItem(f"📝 {note_text}" if note_text else "Double-click to add general note / adjustment")
        if note_text:
            item_gen_note.setForeground(QColor("#4A148C"))
            f = item_gen_note.font()
            f.setBold(True)
            item_gen_note.setFont(f)
        else:
            item_gen_note.setForeground(QColor("#9E9E9E"))
        self.tree_table.setItem(row, 5, item_gen_note)
        self.tree_table.setItem(row, 6, QTableWidgetItem(""))

        self._set_row_background(row, QColor("#e3f2fd"), font_bold=True)
        item_sum.setData(Qt.UserRole, ("summary", 0))

        # Auto-resize all row heights to fit wrapped text content (Excel-like behaviour)
        self.tree_table.resizeRowsToContents()
        # Refresh the always-visible summary bar
        self._update_summary_bar()
        if self._table_float and not self._table_float.isHidden():
            case_id = self.current_raw_data.get("case_id", "")
            self._table_float.setWindowTitle(f"📋  Compliance — {case_id}" if case_id else "📋  Compliance Vector")
            self._table_float.refresh(self.tree_table, self.summary_bar.text())
            self._table_float.sync_selection_from(self.tree_table)
        # Re-apply search / status filters if active
        self._apply_table_filter()

    def _apply_table_filter(self) -> None:
        """Filter rows in tree_table across elements, guidelines, status, evidence, feedback/notes, etc."""
        if not hasattr(self, "table_search_edit") or not hasattr(self, "table_status_filter"):
            return

        search_query = self.table_search_edit.text().strip().lower()
        status_filter = self.table_status_filter.currentText()

        total_data_rows = 0
        visible_data_rows = 0
        uncovered_header_row = -1
        visible_uncovered_rows = 0

        for r in range(self.tree_table.rowCount()):
            item_id = self.tree_table.item(r, 0)
            if not item_id:
                continue
            meta = item_id.data(Qt.UserRole)
            id_text = item_id.text().strip()

            # 1. Summary row: always keep visible
            if meta and meta[0] == "summary":
                self.tree_table.setRowHidden(r, False)
                continue

            # 2. Uncovered Fragments separator header row
            if id_text == "---":
                uncovered_header_row = r
                continue

            # Data rows (guidelines or uncovered fragments)
            total_data_rows += 1

            # Check status match
            item_status = self.tree_table.item(r, 1)
            status_text = item_status.text().strip() if item_status else ""

            status_match = True
            if status_filter != "All Statuses":
                if status_filter == "Mistake":
                    status_match = "mistake" in status_text.lower()
                else:
                    status_match = (status_filter.lower() == status_text.lower())

            # Check text search across all columns + extra metadata fields
            text_match = True
            if search_query:
                row_texts = []
                for c in range(self.tree_table.columnCount()):
                    cell_item = self.tree_table.item(r, c)
                    if cell_item and cell_item.text():
                        row_texts.append(cell_item.text().lower())

                # Also search extra fields from underlying guideline / uncovered fragment object
                if meta and meta[0] == "g" and meta[1] < len(self.compliance_data):
                    g = self.compliance_data[meta[1]]
                    row_texts.extend([
                        str(g.get("guideline_name", "")).lower(),
                        str(g.get("description", "")).lower(),
                    ])
                elif meta and meta[0] == "u" and meta[1] < len(self.uncovered_data):
                    uf = self.uncovered_data[meta[1]]
                    row_texts.extend([
                        str(uf.get("reason", "")).lower(),
                        str(uf.get("severity", "")).lower(),
                    ])

                combined_text = " ".join(row_texts)
                search_tokens = search_query.split()
                text_match = all(token in combined_text for token in search_tokens)

            row_visible = status_match and text_match
            self.tree_table.setRowHidden(r, not row_visible)

            if row_visible:
                visible_data_rows += 1
                if meta and meta[0] == "u":
                    visible_uncovered_rows += 1

        # Show / hide uncovered fragments header row based on whether any fragment is visible
        if uncovered_header_row >= 0:
            self.tree_table.setRowHidden(uncovered_header_row, visible_uncovered_rows == 0)

        # Update counter label
        if hasattr(self, "table_filter_count_lbl"):
            if search_query or status_filter != "All Statuses":
                self.table_filter_count_lbl.setText(f"Showing {visible_data_rows} of {total_data_rows}")
            else:
                self.table_filter_count_lbl.setText(f"{total_data_rows} items" if total_data_rows > 0 else "")

        self.tree_table.resizeRowsToContents()

    def _set_row_background(self, row: int, color: QColor, font_bold: bool = False) -> None:
        for col in range(self.tree_table.columnCount()):
            item = self.tree_table.item(row, col)
            if item:
                item.setBackground(color)
                if font_bold:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)

    # ── Table Selection → inline summary bar ──

    def _build_summary_html(self) -> str:
        """Compute the always-visible case score + assessment line."""
        if not self.compliance_data:
            return "No case loaded."

        n_sat  = sum(1 for g in self.compliance_data if g.get("compliance_status") in ("Satisfied", "MAPPED"))
        n_part = sum(1 for g in self.compliance_data if g.get("compliance_status") in ("Partially-Satisfied", "Partial"))
        n_not  = sum(1 for g in self.compliance_data if g.get("compliance_status") in ("Not-Satisfied", "UNOPERATIONALIZED", "UNMAPPED", "NOT-SATISFIED", "NOT_SATISFIED", "Not Satisfied"))
        total_g = len(self.compliance_data)

        pts = n_sat * self.sat_weight + n_part * self.part_weight + n_not * self.not_weight
        max_pts = total_g * self.sat_weight if total_g > 0 else 1.0
        base_pct = (pts / max_pts * 100.0) if max_pts > 0 else 0.0

        deduction_val = float(self.current_raw_data.get("score_deduction", self.current_raw_data.get("manual_deduction", 0.0)) or 0.0)
        adjustment = float(
            self.current_raw_data.get(
                "score_adjustment",
                self.current_raw_data.get("manual_adjustment", -deduction_val)
            ) or 0.0
        )
        raw_pct = self.current_raw_data.get("score_pct")
        if raw_pct is not None:
            try:
                pct = float(raw_pct)
            except (ValueError, TypeError):
                pct = max(0.0, min(100.0, base_pct + adjustment))
        else:
            pct = max(0.0, min(100.0, base_pct + adjustment))

        overall = self.current_raw_data.get("overall_assessment", "")
        if not overall:
            if pct >= 90:
                overall = "EXCELLENT"
            elif pct >= 75:
                overall = "GOOD"
            elif pct >= 50:
                overall = "MODERATE"
            else:
                overall = "POOR"

        # Colour coding
        pct_color = (
            "#2E7D32" if pct >= 75 else
            "#F57C00" if pct >= 50 else
            "#C62828"
        )
        overall_color = pct_color

        cid = self.current_raw_data.get("case_id", "")
        cid_part = f"<b>Case {cid}</b> &nbsp;|&nbsp;" if cid else ""
        uf_part  = f"  &nbsp;<span style='color:#7B1FA2;'>{len(self.uncovered_data)} uncovered</span>" if self.uncovered_data else ""

        gen_notes = self.current_raw_data.get(
            "general_notes",
            self.current_raw_data.get("reviewer_notes", self.current_raw_data.get("general_comment", ""))
        )
        notes_badge = f" &nbsp;|&nbsp; <span style='background:#EDE7F6; color:#4A148C; padding:1px 6px; border-radius:3px; font-size:10px;'>📝 {gen_notes[:50]}{'…' if len(gen_notes)>50 else ''}</span>" if gen_notes else ""
        if adjustment > 0:
            adj_badge = f" &nbsp;<span style='background:#E8F5E9; color:#2E7D32; padding:1px 6px; border-radius:3px; font-size:10px; font-weight:bold;'>+{adjustment:g}% factor</span>"
        elif adjustment < 0:
            adj_badge = f" &nbsp;<span style='background:#FFEBEE; color:#C62828; padding:1px 6px; border-radius:3px; font-size:10px; font-weight:bold;'>{adjustment:g}% deduction</span>"
        else:
            adj_badge = ""

        return (
            f"{cid_part}"
            f"Score: <b><span style='color:{pct_color};'>{pct:.1f}%</span></b>"
            f"{adj_badge}"
            f" ({n_sat}✓ {n_part}~ {n_not}✗ / {total_g}){uf_part}"
            f" &nbsp;|&nbsp; <span style='color:{overall_color};'><b>{overall}</b></span>"
            f"{notes_badge}"
        )

    def _update_summary_bar(self, extra_html: str = "") -> None:
        """Refresh the summary bar. Pass extra_html to append a selected-row detail."""
        base = self._build_summary_html()
        if extra_html:
            self.summary_bar.setText(f"{base} &nbsp;<span style='color:#546E7A;'>│</span> {extra_html}")
        else:
            self.summary_bar.setText(base)
        if self._table_float and not self._table_float.isHidden():
            self._table_float.set_summary_text(self.summary_bar.text())

    def _on_table_selection_changed(self) -> None:
        rows = self.tree_table.selectionModel().selectedRows()
        if not rows:
            self._update_summary_bar()
            if self._annotate_active:
                raw = self.model_text_edit.toPlainText().strip()
                if raw:
                    render_text = self._build_annotated_puml(raw)
                    self._render_diagram(render_text)
            if not self._syncing_selection and self._table_float and not self._table_float.isHidden():
                self._table_float.sync_selection_from(self.tree_table)
            return
        row = rows[0].row()
        item = self.tree_table.item(row, 0)
        if not item:
            self._update_summary_bar()
            return
        meta = item.data(Qt.UserRole)
        if not meta:
            self._update_summary_bar()
            return

        tag, idx = meta

        if tag == "g" and idx < len(self.compliance_data):
            g = self.compliance_data[idx]
            gid    = g.get("guideline_id", "")
            status = g.get("compliance_status", "")
            notes  = g.get("notes", "")
            ev     = g.get("evidence", "")
            status_color = (
                "#2E7D32" if status == "Satisfied" else
                "#F57C00" if status == "Partially-Satisfied" else
                "#C62828"
            )
            extra = (
                f"<b>{gid}</b>: <span style='color:{status_color};'>{status}</span>"
            )
            if notes:
                extra += f" — <i>{notes[:80]}</i>"
            elif ev:
                extra += f" — <span style='color:#546E7A;'>{ev[:80]}</span>"
            self._update_summary_bar(extra)

        elif tag == "u" and idx < len(self.uncovered_data):
            uf   = self.uncovered_data[idx]
            lbl  = uf.get("label", "Fragment")
            desc = uf.get("fragment", uf.get("fragment_description", uf.get("description", "")))
            m_raw = (
                uf.get("matched_elements")
                or uf.get("matched_classes")
                or uf.get("matched_states")
                or uf.get("elements")
                or uf.get("matched_element")
                or uf.get("model_elements")
                or ""
            )
            m_str = ", ".join(str(x) for x in m_raw if x) if isinstance(m_raw, list) else (str(m_raw) if m_raw else "")
            elems_part = f" &nbsp;|&nbsp; <b>Matched Elements:</b> <span style='color:#6a1b9a;'>{m_str}</span>" if m_str else ""
            extra = f"<span style='color:#7B1FA2;'><b>{lbl}</b></span>: {desc[:90]}{'…' if len(desc)>90 else ''}{elems_part}"
            self._update_summary_bar(extra)

        elif tag == "summary":
            # Clicking the summary row shows full breakdown
            n_sat  = sum(1 for g in self.compliance_data if g.get("compliance_status") in ("Satisfied", "MAPPED"))
            n_part = sum(1 for g in self.compliance_data if g.get("compliance_status") in ("Partially-Satisfied", "Partial"))
            n_not  = sum(1 for g in self.compliance_data if g.get("compliance_status") in ("Not-Satisfied", "UNOPERATIONALIZED", "UNMAPPED", "NOT-SATISFIED", "NOT_SATISFIED", "Not Satisfied"))
            deduction_val = float(self.current_raw_data.get("score_deduction", self.current_raw_data.get("manual_deduction", 0.0)) or 0.0)
            adjustment = float(
                self.current_raw_data.get(
                    "score_adjustment",
                    self.current_raw_data.get("manual_adjustment", -deduction_val)
                ) or 0.0
            )
            gen_notes = self.current_raw_data.get(
                "general_notes",
                self.current_raw_data.get("reviewer_notes", self.current_raw_data.get("general_comment", ""))
            )
            extra = (
                f"✓ {n_sat} Satisfied &nbsp; ~ {n_part} Partial &nbsp; ✗ {n_not} Not-Satisfied"
                f" &nbsp; | &nbsp; {len(self.uncovered_data)} uncovered fragments"
            )
            if adjustment > 0:
                extra += f" &nbsp; | &nbsp; <span style='color:#2E7D32;'><b>Factor:</b> +{adjustment:g}%</span>"
            elif adjustment < 0:
                extra += f" &nbsp; | &nbsp; <span style='color:#C62828;'><b>Manual Deduction:</b> {adjustment:g}%</span>"
            if gen_notes:
                extra += f" &nbsp; | &nbsp; 📝 <b>General Note:</b> <i>{gen_notes}</i>"
            self._update_summary_bar(extra)

        # If annotation overlay is active, re-render diagram with ONLY the selected guideline(s)
        if self._annotate_active:
            raw = self.model_text_edit.toPlainText().strip()
            if raw:
                render_text = self._build_annotated_puml(raw)
                self._render_diagram(render_text)

        # Sync selection to floating table if open
        if not self._syncing_selection and self._table_float and not self._table_float.isHidden():
            self._table_float.sync_selection_from(self.tree_table)

    # ── PlantUML Async Diagram Rendering ──

    def _render_diagram(self, puml_text: str) -> None:
        if not puml_text or not puml_text.strip():
            self.diagram_label.setText("No model text provided.")
            self._current_rendered_text = None
            self._diagram_pixmaps = []
            self._diagram_titles = []
            self._composite_pixmap = None
            self._diag_nav_widget.hide()
            return

        # 1. Skip if identical to currently displayed diagram
        if hasattr(self, "_current_rendered_text") and self._current_rendered_text == puml_text and self.original_pixmap:
            self._update_displayed_diagram()
            return

        # 2. Check in-memory diagram cache
        if hasattr(self, "_diagram_cache") and puml_text in self._diagram_cache:
            pixmaps, titles, composite = self._diagram_cache[puml_text]
            self._current_rendered_text = puml_text
            self._apply_diagram_bundle(pixmaps, titles, composite)
            return

        # 3. Skip if an in-flight render is already fetching this exact diagram
        if (
            getattr(self, "_pending_puml_text", None) == puml_text
            and self.diagram_worker
            and self.diagram_worker.isRunning()
        ):
            return

        self._pending_puml_text = puml_text
        self._render_request_id += 1
        req_id = self._render_request_id
        num_diagrams = len(split_puml_diagrams(puml_text))
        self.diagram_label.setText(
            f"Rendering {num_diagrams} diagrams…" if num_diagrams > 1 else "Rendering diagram…"
        )

        # Never call QThread.terminate() on a Python thread (causes native C++ crashes
        # on Windows when killed mid-GIL or mid-socket/SSL call). Instead, cancel
        # cooperatively and keep the retiring worker alive until it finishes cleanly.
        if self.diagram_worker and self.diagram_worker.isRunning():
            old_worker = self.diagram_worker
            old_worker.cancel()
            try:
                old_worker.images_loaded.disconnect(self._on_diagram_loaded)
                old_worker.error.disconnect(self._on_diagram_error)
            except (RuntimeError, TypeError):
                pass
            self._retiring_workers.append(old_worker)
            old_worker.finished.connect(lambda w=old_worker: self._cleanup_retiring_worker(w))

        raw_puml = self.model_text_edit.toPlainText().strip()
        worker = PlantUMLDiagramWorker(
            puml_text, raw_puml_text=raw_puml, request_id=req_id, parent=self
        )
        worker.images_loaded.connect(self._on_diagram_loaded)
        worker.error.connect(self._on_diagram_error)
        self.diagram_worker = worker
        worker.start()

    def _cleanup_retiring_worker(self, worker: PlantUMLDiagramWorker) -> None:
        if worker in self._retiring_workers:
            self._retiring_workers.remove(worker)
        worker.deleteLater()

    @staticmethod
    def _bytes_to_pixmap(raw_bytes: QByteArray | None) -> QPixmap:
        """Convert SVG or raster (PNG/JPG) bytes into a QPixmap."""
        pix = QPixmap()
        if not raw_bytes or raw_bytes.isEmpty():
            return pix

        # 1. Try rendering SVG if bytes contain XML/SVG data
        is_svg = (
            raw_bytes.startsWith(b"<svg")
            or raw_bytes.startsWith(b"<?xml")
            or b"<svg" in bytes(raw_bytes[:300])
        )
        if is_svg:
            try:
                renderer = QSvgRenderer(raw_bytes)
                if renderer.isValid():
                    size = renderer.defaultSize()
                    w = max(100, int(size.width())) if size.width() > 0 else 1200
                    h = max(100, int(size.height())) if size.height() > 0 else 900
                    img = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
                    img.fill(Qt.transparent)
                    p = QPainter(img)
                    renderer.render(p)
                    p.end()
                    pix = QPixmap.fromImage(img)
            except Exception:
                pass

        # 2. Fallback to standard raster (PNG/JPG) loader
        if pix.isNull():
            pix.loadFromData(raw_bytes)

        return pix

    @staticmethod
    def _make_diagram_error_pixmap(index: int) -> QPixmap:
        """Create a placeholder pixmap when one diagram in a multi-diagram file fails."""
        w, h = 360, 200
        img = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        img.fill(QColor("#FFF8F8"))
        p = QPainter(img)
        p.setPen(QPen(QColor("#E57373"), 2))
        p.drawRect(1, 1, w - 2, h - 2)
        p.setPen(QColor("#C62828"))
        p.setFont(QFont("Segoe UI", 11, QFont.Bold))
        p.drawText(img.rect(), Qt.AlignCenter, f"Diagram #{index + 1}\nFailed to render")
        p.end()
        return QPixmap.fromImage(img)

    @staticmethod
    def _compose_side_by_side(pixmaps: list[QPixmap]) -> QPixmap:
        """Composite multiple diagram pixmaps horizontally side-by-side onto a white canvas."""
        if not pixmaps:
            return QPixmap()
        if len(pixmaps) == 1:
            return pixmaps[0]

        margin = 16
        gap = 36
        total_w = margin * 2 + sum(p.width() for p in pixmaps) + gap * (len(pixmaps) - 1)
        max_h = max(p.height() for p in pixmaps)
        total_h = margin * 2 + max_h

        canvas = QImage(total_w, total_h, QImage.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.white)

        painter = QPainter(canvas)
        x = margin
        divider_pen = QPen(QColor("#CFD8DC"), 1)
        for idx, pm in enumerate(pixmaps):
            painter.drawPixmap(x, margin, pm)
            x += pm.width()
            if idx < len(pixmaps) - 1:
                div_x = x + gap // 2
                painter.setPen(divider_pen)
                painter.drawLine(div_x, margin, div_x, total_h - margin)
                x += gap
        painter.end()

        return QPixmap.fromImage(canvas)

    def _apply_diagram_bundle(
        self,
        pixmaps: list[QPixmap],
        titles: list[str],
        composite: QPixmap,
    ) -> None:
        """Store rendered diagram pixmaps/titles/composite and update the visible view."""
        self._diagram_pixmaps = list(pixmaps)
        self._diagram_titles = list(titles)
        self._composite_pixmap = composite
        n = len(self._diagram_pixmaps)
        if n <= 1:
            self._current_diagram_index = 0
            self._last_single_diagram_index = 0
        elif self._current_diagram_index >= n:
            self._current_diagram_index = n - 1
            self._last_single_diagram_index = n - 1
        self._update_displayed_diagram()

    def _update_displayed_diagram(self) -> None:
        """Update diagram_label, pager controls, and floating window for the active diagram index."""
        n = len(self._diagram_pixmaps)
        self._diag_nav_widget.setVisible(n > 1)
        if n == 0:
            return

        if n == 1:
            self.original_pixmap = self._diagram_pixmaps[0]
        elif self._current_diagram_index == -1:
            self.original_pixmap = self._composite_pixmap or self._diagram_pixmaps[0]
            self.diag_page_label.setText(f"All ({n})")
            self.diag_page_label.setToolTip("Showing all diagrams side-by-side")
            self.btn_diag_all.blockSignals(True)
            self.btn_diag_all.setChecked(True)
            self.btn_diag_all.blockSignals(False)
        else:
            idx = max(0, min(self._current_diagram_index, n - 1))
            self._current_diagram_index = idx
            self._last_single_diagram_index = idx
            self.original_pixmap = self._diagram_pixmaps[idx]
            title = self._diagram_titles[idx] if idx < len(self._diagram_titles) else f"Diagram {idx + 1}"
            self.diag_page_label.setText(f"{idx + 1} / {n}")
            self.diag_page_label.setToolTip(title)
            self.btn_diag_all.blockSignals(True)
            self.btn_diag_all.setChecked(False)
            self.btn_diag_all.blockSignals(False)

        self._apply_zoom()
        if self._diag_float and not self._diag_float.isHidden():
            self._diag_float.update_diagrams(
                self._diagram_pixmaps,
                self._diagram_titles,
                self._composite_pixmap,
                self._current_diagram_index,
            )

    def _prev_diagram(self) -> None:
        n = len(self._diagram_pixmaps)
        if n <= 1:
            return
        if self._current_diagram_index < 0:
            self._current_diagram_index = n - 1
        else:
            self._current_diagram_index = (self._current_diagram_index - 1) % n
        self._update_displayed_diagram()

    def _next_diagram(self) -> None:
        n = len(self._diagram_pixmaps)
        if n <= 1:
            return
        if self._current_diagram_index < 0:
            self._current_diagram_index = 0
        else:
            self._current_diagram_index = (self._current_diagram_index + 1) % n
        self._update_displayed_diagram()

    def _toggle_all_diagrams(self, checked: bool) -> None:
        n = len(self._diagram_pixmaps)
        if n <= 1:
            return
        if checked:
            self._current_diagram_index = -1
        else:
            self._current_diagram_index = max(0, min(self._last_single_diagram_index, n - 1))
        self._update_displayed_diagram()

    def _on_diagram_loaded(self, request_id: int, raw_list: list) -> None:
        if request_id != self._render_request_id:
            return

        if not raw_list:
            self.diagram_label.setText("Failed to parse diagram image.")
            return

        puml = getattr(self, "_pending_puml_text", None) or ""
        blocks = split_puml_diagrams(puml)
        titles = [
            extract_puml_title(blocks[i], i) if i < len(blocks) else f"Diagram {i + 1}"
            for i in range(len(raw_list))
        ]

        if len(raw_list) == 1:
            pix = self._bytes_to_pixmap(raw_list[0])
            pixmaps = [pix] if not pix.isNull() else []
            composite = pix
        else:
            pixmaps = []
            any_valid = False
            for idx, raw_bytes in enumerate(raw_list):
                pm = self._bytes_to_pixmap(raw_bytes)
                if not pm.isNull():
                    any_valid = True
                    pixmaps.append(pm)
                else:
                    pixmaps.append(self._make_diagram_error_pixmap(idx))
            composite = self._compose_side_by_side(pixmaps) if any_valid else QPixmap()

        if pixmaps and not composite.isNull():
            if puml:
                if not hasattr(self, "_diagram_cache"):
                    self._diagram_cache = {}
                self._diagram_cache[puml] = (pixmaps, titles, composite)
                self._current_rendered_text = puml
            self._apply_diagram_bundle(pixmaps, titles, composite)
        else:
            self.diagram_label.setText("Failed to parse diagram image.")

    def _on_diagram_error(self, request_id: int, err_text: str) -> None:
        if request_id != self._render_request_id:
            return
        self.diagram_label.setText(f"Diagram rendering error:\n{err_text}")

    def _apply_zoom(self) -> None:
        if not self.original_pixmap:
            return
        w = max(1, int(self.original_pixmap.width() * self.zoom_level))
        h = max(1, int(self.original_pixmap.height() * self.zoom_level))
        scaled = self.original_pixmap.scaled(w, h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.diagram_label.setPixmap(scaled)
        self.zoom_label.setText(f"{int(self.zoom_level * 100)}%")

    def _zoom_in(self) -> None:
        self.zoom_level = min(5.0, self.zoom_level * 1.25)
        self._apply_zoom()

    def _zoom_out(self) -> None:
        self.zoom_level = max(0.1, self.zoom_level / 1.25)
        self._apply_zoom()

    def _zoom_reset(self) -> None:
        self.zoom_level = 1.0
        self._apply_zoom()

    # ── Human Involvement Controls (3.3) ──

    def keyPressEvent(self, event) -> None:
        if event.matches(QKeySequence.Undo):
            self._hitl_undo()
            event.accept()
            return
        super().keyPressEvent(event)

    def _current_case_key(self) -> str:
        agg_name = self.aggregate_combo.currentText().strip()
        if agg_name:
            return agg_name
        return str(self.current_raw_data.get("case_id", "__default__"))

    def _push_undo_snapshot(self, label: str) -> None:
        """Save a deep-copied snapshot of the current case state before a HITL edit."""
        key = self._current_case_key()
        stack = self._undo_stacks.setdefault(key, [])
        stack.append({
            "label": label,
            "current_raw_data": copy.deepcopy(self.current_raw_data),
            "compliance_data": copy.deepcopy(self.compliance_data),
            "uncovered_data": copy.deepcopy(self.uncovered_data),
            "sat_weight": self.sat_weight,
            "part_weight": self.part_weight,
            "not_weight": self.not_weight,
        })
        if len(stack) > self._max_undo_history:
            stack.pop(0)
        self._update_undo_button_state()

    def _update_undo_button_state(self) -> None:
        if not hasattr(self, "btn_undo"):
            return
        stack = self._undo_stacks.get(self._current_case_key(), [])
        self.btn_undo.setEnabled(bool(stack))
        if stack:
            last_label = stack[-1].get("label", "last change")
            self.btn_undo.setText(f"↩️ Undo ({len(stack)})")
            self.btn_undo.setToolTip(f"Undo: {last_label} (Ctrl+Z)")
        else:
            self.btn_undo.setText("↩️ Undo")
            self.btn_undo.setToolTip("Undo last change (Ctrl+Z)")

    def _hitl_undo(self) -> None:
        """Revert the last HITL change (note edit, note clear, status change, map/unmap, weights) for the current case."""
        key = self._current_case_key()
        stack = self._undo_stacks.get(key, [])
        if not stack:
            self._update_undo_button_state()
            self.status_label.setText("Nothing to undo.")
            return

        snapshot = stack.pop()
        _score_before = {
            "score_pct": self.current_raw_data.get("score_pct"),
            "weights": [self.sat_weight, self.part_weight, self.not_weight],
            "guidelines": {str(g.get("guideline_id")): g.get("compliance_status") for g in self.compliance_data},
            "uncovered_count": len(self.uncovered_data),
        }
        self.current_raw_data = copy.deepcopy(snapshot["current_raw_data"])
        self.compliance_data = copy.deepcopy(snapshot["compliance_data"])
        self.uncovered_data = copy.deepcopy(snapshot["uncovered_data"])
        self.sat_weight = snapshot["sat_weight"]
        self.part_weight = snapshot["part_weight"]
        self.not_weight = snapshot["not_weight"]

        self._recalculate_score()
        self._populate_tree_table()
        if self._annotate_active:
            raw_m = self.model_text_edit.toPlainText().strip()
            if raw_m:
                render_text = self._build_annotated_puml(raw_m)
                self._render_diagram(render_text)

        self._update_undo_button_state()
        label = snapshot.get("label", "last change")
        log_change(
            "Agent3", "undo", f"case={key} | undone={label} | remaining={len(stack)}",
            before=_score_before,
            after={
                "score_pct": self.current_raw_data.get("score_pct"),
                "weights": [self.sat_weight, self.part_weight, self.not_weight],
                "guidelines": {str(g.get("guideline_id")): g.get("compliance_status") for g in self.compliance_data},
                "uncovered_count": len(self.uncovered_data),
            },
        )
        self._save_hitl_changes(silent=True)
        self.status_label.setText(f"↩️ Undone: {label}")

    def _hitl_clear_note(self) -> None:
        """Cancel/clear the note on the currently selected guideline, uncovered fragment, or summary row."""
        rows = self.tree_table.selectionModel().selectedRows()
        if not rows:
            QMessageBox.warning(
                self,
                "No Selection",
                "Select a guideline row, uncovered fragment row, or the SUMMARY row to clear its note.",
            )
            return

        row = rows[0].row()
        item = self.tree_table.item(row, 0)
        meta = item.data(Qt.UserRole) if item else None
        if not meta:
            QMessageBox.warning(
                self,
                "Invalid Selection",
                "Select a guideline row, uncovered fragment row, or the SUMMARY row to clear its note.",
            )
            return

        tag, idx = meta

        if tag == "g" and idx < len(self.compliance_data):
            g = self.compliance_data[idx]
            gid = g.get("guideline_id", "")
            curr_notes = (g.get("notes", "") or "").strip()
            if not curr_notes:
                QMessageBox.information(self, "No Note", f"Guideline {gid} has no note to clear.")
                return
            self._push_undo_snapshot(f"Clear Feedback ({gid})")
            g["notes"] = ""
            for entry in self.current_raw_data.get("existing_mapping", []):
                if isinstance(entry, dict) and entry.get("guideline_id") == gid:
                    entry["notes"] = ""
            for entry in self.current_raw_data.get("potential_found", []):
                if isinstance(entry, dict) and entry.get("guideline_id") == gid:
                    entry["notes"] = ""
            self._populate_tree_table()
            log_change("Agent3", "clear_feedback", f"guideline={gid}",
                       before={"notes": curr_notes}, after={"notes": ""})
            self._save_hitl_changes(silent=True)
            self.status_label.setText(f"🗑️ Cleared note for {gid}")

        elif tag == "u" and idx < len(self.uncovered_data):
            uf = self.uncovered_data[idx]
            curr_notes = (uf.get("notes", "") or "").strip()
            if not curr_notes:
                QMessageBox.information(self, "No Note", f"Fragment #{idx + 1} has no note to clear.")
                return
            self._push_undo_snapshot(f"Clear Fragment Note (#{idx + 1})")
            uf["notes"] = ""
            self.current_raw_data["uncovered_fragments"] = self.uncovered_data
            self._populate_tree_table()
            log_change("Agent3", "clear_fragment_note", f"fragment_idx={idx}",
                       before={"notes": curr_notes}, after={"notes": ""})
            self._save_hitl_changes(silent=True)
            self.status_label.setText(f"🗑️ Cleared note for Fragment #{idx + 1}")

        elif tag == "summary":
            cid = str(self.current_raw_data.get("case_id", self.aggregate_combo.currentText().replace(".json", "")))
            curr_notes = (
                self.current_raw_data.get(
                    "general_notes",
                    self.current_raw_data.get("reviewer_notes", self.current_raw_data.get("general_comment", "")),
                )
                or ""
            ).strip()
            deduction_val = float(
                self.current_raw_data.get("score_deduction", self.current_raw_data.get("manual_deduction", 0.0)) or 0.0
            )
            curr_adjustment = float(
                self.current_raw_data.get(
                    "score_adjustment",
                    self.current_raw_data.get("manual_adjustment", -deduction_val),
                )
                or 0.0
            )
            if not curr_notes and curr_adjustment == 0.0:
                QMessageBox.information(self, "No Note", "This case has no general note or manual score adjustment to clear.")
                return
            self._push_undo_snapshot("Clear General Note")
            self.current_raw_data["general_notes"] = ""
            self.current_raw_data["reviewer_notes"] = ""
            if "general_comment" in self.current_raw_data:
                self.current_raw_data["general_comment"] = ""
            self.current_raw_data["score_adjustment"] = 0.0
            self.current_raw_data["manual_adjustment"] = 0.0
            self.current_raw_data["score_deduction"] = 0.0
            self.current_raw_data["manual_deduction"] = 0.0
            self._recalculate_score()
            self._populate_tree_table()
            log_change(
                "Agent3", "clear_general_note", f"case_id={cid}",
                before={"general_notes": curr_notes, "score_adjustment": curr_adjustment},
                after={"general_notes": "", "score_adjustment": 0.0},
            )
            self._save_hitl_changes(silent=True)
            self.status_label.setText(f"🗑️ Cleared general note & adjustment for Case {cid}")

    def _open_scoring_schema_dialog(self) -> None:
        dlg = ScoringSchemaDialog(self.sat_weight, self.part_weight, self.not_weight, parent=self)
        if dlg.exec() == QDialog.Accepted:
            new_sat, new_part, new_not = dlg.get_weights()
            if (new_sat, new_part, new_not) != (self.sat_weight, self.part_weight, self.not_weight):
                old_weights = {"sat": self.sat_weight, "part": self.part_weight, "not": self.not_weight}
                self._push_undo_snapshot("Scoring Weights")
                self.sat_weight, self.part_weight, self.not_weight = new_sat, new_part, new_not
                self._recalculate_score()
                self._populate_tree_table()
                log_change("Agent3", "scoring_schema_change", before=old_weights,
                           after={"sat": self.sat_weight, "part": self.part_weight, "not": self.not_weight})

    def _calc_base_score_pct(self) -> float:
        """Calculate the raw / base guideline score percentage without manual deductions."""
        if not self.compliance_data:
            return 0.0
        total_possible = len(self.compliance_data) * self.sat_weight if self.compliance_data else 1.0
        actual = 0.0
        for g in self.compliance_data:
            st = g.get("compliance_status", "")
            if st in ("Satisfied", "MAPPED"):
                actual += self.sat_weight
            elif st in ("Partially-Satisfied", "Partial"):
                actual += self.part_weight
            else:
                actual += self.not_weight
        return (actual / total_possible * 100.0) if total_possible > 0 else 0.0

    def _recalculate_score(self) -> None:
        total_possible = len(self.compliance_data) * self.sat_weight if self.compliance_data else 1.0
        actual = 0.0
        sat_c, part_c, not_c = 0, 0, 0
        for g in self.compliance_data:
            st = g.get("compliance_status", "")
            if st in ("Satisfied", "MAPPED"):
                actual += self.sat_weight
                sat_c += 1
            elif st in ("Partially-Satisfied", "Partial"):
                actual += self.part_weight
                part_c += 1
            else:
                actual += self.not_weight
                not_c += 1

        base_pct = (actual / total_possible * 100.0) if total_possible > 0 else 0.0
        deduction_val = float(self.current_raw_data.get("score_deduction", self.current_raw_data.get("manual_deduction", 0.0)) or 0.0)
        adjustment = float(
            self.current_raw_data.get(
                "score_adjustment",
                self.current_raw_data.get("manual_adjustment", -deduction_val)
            ) or 0.0
        )
        final_pct = max(0.0, min(100.0, base_pct + adjustment))

        self.current_raw_data["score_pct"] = round(final_pct, 1)
        self.current_raw_data["base_score_pct"] = round(base_pct, 1)
        self.current_raw_data["score_adjustment"] = round(adjustment, 1)
        self.current_raw_data["manual_adjustment"] = round(adjustment, 1)
        self.current_raw_data["score_deduction"] = round(-adjustment, 1)
        self.current_raw_data["manual_deduction"] = round(-adjustment, 1)
        self.current_raw_data["total_score"] = round(actual, 2)
        self.current_raw_data["max_score"] = round(total_possible, 2)
        self.current_raw_data["coverage_summary"] = {
            "satisfied": sat_c,
            "partially_satisfied": part_c,
            "not_satisfied": not_c,
        }

        if adjustment > 0:
            adj_msg = f" (Factor: +{adjustment:g}%)"
        elif adjustment < 0:
            adj_msg = f" (Deduction: {adjustment:g}%)"
        else:
            adj_msg = ""
        self.status_label.setText(
            f"Recalculated Score: {final_pct:.1f}%{adj_msg} | Satisfied: {sat_c}, Partially: {part_c}, Not-Satisfied: {not_c}"
        )
        self._update_summary_bar()

    def _hitl_change_status(self) -> None:
        rows = self.tree_table.selectionModel().selectedRows()
        if not rows:
            QMessageBox.warning(self, "No Selection", "Select a guideline row to change compliance status.")
            return
        row = rows[0].row()
        item = self.tree_table.item(row, 0)
        meta = item.data(Qt.UserRole) if item else None
        if not meta or meta[0] != "g":
            QMessageBox.warning(self, "Invalid Selection", "Select a guideline entry to update status.")
            return

        idx = meta[1]
        g = self.compliance_data[idx]
        gid = g.get("guideline_id", "")
        statuses = ["Satisfied", "Partially-Satisfied", "Not-Satisfied"]
        curr = g.get("compliance_status", "Satisfied")
        curr_idx = statuses.index(curr) if curr in statuses else 0

        new_st, ok = QInputDialog.getItem(self, "Update Status", f"Select status for {gid}:", statuses, curr_idx, False)
        if ok and new_st and new_st != curr:
            self._push_undo_snapshot(f"Status {gid} ({curr} → {new_st})")
            g["compliance_status"] = new_st
            g["label"] = new_st
            for entry in self.current_raw_data.get("existing_mapping", []):
                if entry.get("guideline_id") == gid:
                    entry["compliance_status"] = new_st
                    entry["label"] = new_st
            for entry in self.current_raw_data.get("potential_found", []):
                if isinstance(entry, dict) and entry.get("guideline_id") == gid:
                    entry["compliance_status"] = new_st
                    entry["label"] = new_st
            self._recalculate_score()
            self._populate_tree_table()
            if self._annotate_active:
                raw_m = self.model_text_edit.toPlainText().strip()
                if raw_m:
                    render_text = self._build_annotated_puml(raw_m)
                    self._render_diagram(render_text)
            log_change("Agent3", "change_status", f"guideline={gid}",
                       before={"status": curr}, after={"status": new_st})
            self._save_hitl_changes()  # auto-save

    def _record_guideline_note(self, gid: str, note: str) -> None:
        """Remember a manual note written for a guideline in this session for quick reuse."""
        cleaned = (note or "").strip()
        if not gid or not cleaned:
            return
        hist = self._guideline_notes_history.setdefault(gid, [])
        if cleaned in hist:
            hist.remove(cleaned)
        hist.insert(0, cleaned)

    def _get_previous_notes_for_guideline(self, gid: str) -> list[tuple[str, int]]:
        """Collect all unique previous manual notes given to `gid` across all cases & this session.

        Returns a list of (note_text, usage_count) sorted by frequency desc, then session recency.
        """
        if not gid:
            return []

        counts: dict[str, int] = {}
        recency_rank: dict[str, int] = {}

        # 1. Scan all saved aggregate/*.json files in output_dir for notes on this guideline
        out_dir = self.output_dir_edit.text().strip()
        if out_dir:
            agg_dir = Path(out_dir) / "aggregate"
            if agg_dir.is_dir():
                for json_file in sorted(agg_dir.glob("*.json")):
                    try:
                        data = json.loads(json_file.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    seen_in_file: set[str] = set()
                    for lst_name in ("existing_mapping", "potential_found"):
                        for entry in data.get(lst_name, []) or []:
                            if not isinstance(entry, dict):
                                continue
                            if str(entry.get("guideline_id", "")).strip() != gid:
                                continue
                            note_txt = str(entry.get("notes") or "").strip()
                            if note_txt and note_txt not in seen_in_file:
                                seen_in_file.add(note_txt)
                                counts[note_txt] = counts.get(note_txt, 0) + 1

        # 2. Include notes entered during this session (even if not yet saved or on other cases)
        session_notes = self._guideline_notes_history.get(gid, [])
        for rank, note_txt in enumerate(session_notes):
            recency_rank[note_txt] = rank
            if note_txt not in counts:
                counts[note_txt] = 1

        # Sort by usage frequency desc, then session recency asc, then alphabetical
        return sorted(
            counts.items(),
            key=lambda kv: (-kv[1], recency_rank.get(kv[0], 10_000), kv[0].lower()),
        )

    def _hitl_update_feedback(self) -> None:
        rows = self.tree_table.selectionModel().selectedRows()
        if not rows:
            QMessageBox.warning(self, "No Selection", "Select a guideline row to edit feedback.")
            return
        row = rows[0].row()
        item = self.tree_table.item(row, 0)
        meta = item.data(Qt.UserRole) if item else None
        if not meta or meta[0] != "g":
            QMessageBox.warning(self, "Invalid Selection", "Select a guideline entry to update feedback.")
            return

        idx = meta[1]
        g = self.compliance_data[idx]
        gid = g.get("guideline_id", "")
        curr_notes = g.get("notes", "")
        prev_notes = self._get_previous_notes_for_guideline(gid)

        dlg = FeedbackDialog(gid, curr_notes, previous_notes=prev_notes, parent=self)
        if dlg.exec() == QDialog.Accepted:
            notes = dlg.get_text().strip()
            if notes == (curr_notes or "").strip():
                return
            self._push_undo_snapshot(f"Feedback ({gid})")
            self._record_guideline_note(gid, notes)
            g["notes"] = notes
            for entry in self.current_raw_data.get("existing_mapping", []):
                if entry.get("guideline_id") == gid:
                    entry["notes"] = notes
            for entry in self.current_raw_data.get("potential_found", []):
                if isinstance(entry, dict) and entry.get("guideline_id") == gid:
                    entry["notes"] = notes
            self._populate_tree_table()
            log_change("Agent3", "update_feedback", f"guideline={gid}",
                       before={"notes": curr_notes or ""}, after={"notes": notes})
            self._save_hitl_changes()  # auto-save

    def _hitl_edit_general_note(self) -> None:
        """Add or edit general manual comment/review and score adjustment (factor / deduction) for the overall solution/case."""
        if not self.current_raw_data and not self.compliance_data:
            QMessageBox.warning(self, "No Case", "Select or load a case first before adding a general note.")
            return

        cid = str(self.current_raw_data.get("case_id", self.aggregate_combo.currentText().replace(".json", "")))
        curr_notes = self.current_raw_data.get(
            "general_notes",
            self.current_raw_data.get("reviewer_notes", self.current_raw_data.get("general_comment", ""))
        )
        deduction_val = float(
            self.current_raw_data.get("score_deduction", self.current_raw_data.get("manual_deduction", 0.0)) or 0.0
        )
        curr_adjustment = float(
            self.current_raw_data.get(
                "score_adjustment",
                self.current_raw_data.get("manual_adjustment", -deduction_val)
            ) or 0.0
        )
        base_score = self._calc_base_score_pct()

        dlg = GeneralNoteDialog(cid, curr_notes, current_adjustment=curr_adjustment, base_score=base_score, parent=self)
        if dlg.exec() == QDialog.Accepted:
            notes = dlg.get_text().strip()
            adjustment = dlg.get_adjustment()
            if notes == (curr_notes or "").strip() and adjustment == curr_adjustment:
                return
            self._push_undo_snapshot("General Note")
            self.current_raw_data["general_notes"] = notes
            self.current_raw_data["reviewer_notes"] = notes
            self.current_raw_data["score_adjustment"] = adjustment
            self.current_raw_data["manual_adjustment"] = adjustment
            self.current_raw_data["score_deduction"] = -adjustment
            self.current_raw_data["manual_deduction"] = -adjustment
            self._recalculate_score()
            self._populate_tree_table()
            log_change(
                "Agent3", "update_general_note", f"case_id={cid}",
                before={"general_notes": curr_notes or "", "score_adjustment": curr_adjustment},
                after={"general_notes": notes, "score_adjustment": adjustment},
            )
            self._save_hitl_changes()  # auto-save

    def _hitl_edit_row(self) -> None:
        """Edit all fields of the selected table row together in a single dialog."""
        rows = self.tree_table.selectionModel().selectedRows()
        if not rows:
            QMessageBox.warning(self, "No Selection", "Select a row in the table to edit.")
            return
        row = rows[0].row()
        item = self.tree_table.item(row, 0)
        meta = item.data(Qt.UserRole) if item else None
        if not meta:
            QMessageBox.warning(self, "Invalid Selection", "Select a guideline, uncovered fragment, or summary row to edit.")
            return

        tag, idx = meta

        if tag == "summary":
            self._hitl_edit_general_note()
            return

        if tag == "g" and idx < len(self.compliance_data):
            g = self.compliance_data[idx]
            gid = str(g.get("guideline_id") or "")
            curr_status = str(g.get("compliance_status") or g.get("label") or "Satisfied")
            curr_matched = str(g.get("matched_elements") or "")
            curr_ref = str(g.get("reference_guideline") or "")
            curr_ev = str(g.get("evidence") or "")
            curr_notes = str(g.get("notes") or "")

            dlg = RowEditDialog(
                row_id=gid,
                status=curr_status,
                matched_elements=curr_matched,
                reference_guideline=curr_ref,
                evidence=curr_ev,
                notes=curr_notes,
                is_fragment=False,
                grader_notes=self._get_grader_notes_for_gid(gid),
                previous_notes=self._get_previous_notes_for_guideline(gid),
                parent=self,
            )
            if dlg.exec() == QDialog.Accepted:
                vals = dlg.get_values()
                if (
                    vals["status"] == curr_status
                    and vals["matched_elements"] == curr_matched.strip()
                    and vals["reference_guideline"] == curr_ref.strip()
                    and vals["evidence"] == curr_ev.strip()
                    and vals["notes"] == curr_notes.strip()
                ):
                    return

                self._push_undo_snapshot(f"Edit Row ({gid})")
                self._record_guideline_note(gid, vals["notes"])
                matched_list = [e.strip() for e in vals["matched_elements"].split(",") if e.strip()]

                g["compliance_status"] = vals["status"]
                g["label"] = vals["status"]
                g["matched_elements"] = ", ".join(matched_list)
                g["reference_guideline"] = vals["reference_guideline"]
                g["evidence"] = vals["evidence"]
                g["notes"] = vals["notes"]

                for lst_name in ("existing_mapping", "potential_found"):
                    for entry in self.current_raw_data.get(lst_name, []):
                        if isinstance(entry, dict) and entry.get("guideline_id") == gid:
                            entry["compliance_status"] = vals["status"]
                            entry["label"] = vals["status"]
                            entry["matched_elements"] = matched_list
                            entry["reference_guideline"] = vals["reference_guideline"]
                            entry["evidence"] = vals["evidence"]
                            entry["notes"] = vals["notes"]

                self._recalculate_score()
                self._populate_tree_table()
                if self._annotate_active:
                    raw_m = self.model_text_edit.toPlainText().strip()
                    if raw_m:
                        render_text = self._build_annotated_puml(raw_m)
                        self._render_diagram(render_text)
                log_change(
                    "Agent3", "edit_row", f"guideline={gid}",
                    before={
                        "status": curr_status,
                        "matched_elements": curr_matched,
                        "reference_guideline": curr_ref,
                        "evidence": curr_ev,
                        "notes": curr_notes,
                    },
                    after={
                        "status": vals["status"],
                        "matched_elements": g["matched_elements"],
                        "reference_guideline": vals["reference_guideline"],
                        "evidence": vals["evidence"],
                        "notes": vals["notes"],
                    },
                )
                self._save_hitl_changes(silent=True)
                self.status_label.setText(f"📋 Updated row {gid}")

        elif tag == "u" and idx < len(self.uncovered_data):
            uf = self.uncovered_data[idx]
            curr_lbl = str(uf.get("label") or "Alternative")
            matched_raw = (
                uf.get("matched_elements")
                or uf.get("matched_classes")
                or uf.get("matched_states")
                or uf.get("elements")
                or uf.get("matched_element")
                or uf.get("model_elements")
                or []
            )
            curr_matched = ", ".join(str(x) for x in matched_raw if x) if isinstance(matched_raw, list) else str(matched_raw or "")
            curr_ref = str(uf.get("reference_guideline") or "").strip()
            if not curr_ref:
                rel_ids = uf.get("related_guideline_ids") or uf.get("related_guideline_id") or uf.get("guideline_id") or []
                curr_ref = ", ".join(str(x) for x in rel_ids if x) if isinstance(rel_ids, list) else str(rel_ids or "")
            curr_ev = str(uf.get("fragment") or uf.get("fragment_description") or uf.get("description") or "")
            curr_notes = str(uf.get("notes") or "")

            dlg = RowEditDialog(
                row_id=f"Frag #{idx + 1}",
                status=curr_lbl,
                matched_elements=curr_matched,
                reference_guideline=curr_ref,
                evidence=curr_ev,
                notes=curr_notes,
                is_fragment=True,
                parent=self,
            )
            if dlg.exec() == QDialog.Accepted:
                vals = dlg.get_values()
                if (
                    vals["status"] == curr_lbl
                    and vals["matched_elements"] == curr_matched.strip()
                    and vals["reference_guideline"] == curr_ref.strip()
                    and vals["evidence"] == curr_ev.strip()
                    and vals["notes"] == curr_notes.strip()
                ):
                    return

                self._push_undo_snapshot(f"Edit Fragment (#{idx + 1})")
                matched_list = [e.strip() for e in vals["matched_elements"].split(",") if e.strip()]

                uf["label"] = vals["status"]
                uf["matched_elements"] = matched_list
                uf["reference_guideline"] = vals["reference_guideline"]
                if "fragment" in uf or "fragment_description" not in uf:
                    uf["fragment"] = vals["evidence"]
                if "fragment_description" in uf:
                    uf["fragment_description"] = vals["evidence"]
                uf["notes"] = vals["notes"]
                self.current_raw_data["uncovered_fragments"] = self.uncovered_data

                self._populate_tree_table()
                if self._annotate_active:
                    raw_m = self.model_text_edit.toPlainText().strip()
                    if raw_m:
                        render_text = self._build_annotated_puml(raw_m)
                        self._render_diagram(render_text)
                log_change(
                    "Agent3", "edit_fragment_row", f"fragment_idx={idx}",
                    before={
                        "label": curr_lbl,
                        "matched_elements": curr_matched,
                        "reference_guideline": curr_ref,
                        "evidence": curr_ev,
                        "notes": curr_notes,
                    },
                    after={
                        "label": vals["status"],
                        "matched_elements": ", ".join(matched_list),
                        "reference_guideline": vals["reference_guideline"],
                        "evidence": vals["evidence"],
                        "notes": vals["notes"],
                    },
                )
                self._save_hitl_changes(silent=True)
                self.status_label.setText(f"📋 Updated Fragment #{idx + 1}")

    def _on_table_cell_double_clicked(self, row: int, col: int) -> None:
        """Context-aware double click handler for guidelines, uncovered fragments, and summary row."""
        item = self.tree_table.item(row, 0)
        if not item:
            return
        meta = item.data(Qt.UserRole)
        if not meta:
            return
        tag, idx = meta
        if tag in ("g", "u"):
            self._hitl_edit_row()
        elif tag == "summary":
            self._hitl_edit_general_note()

    def _hitl_map_fragment(self) -> None:
        rows = self.tree_table.selectionModel().selectedRows()
        if not rows:
            QMessageBox.warning(self, "No Selection", "Select an uncovered fragment row (under '--- UNCOVERED FRAGMENTS ---') to map.")
            return
        row = rows[0].row()
        item = self.tree_table.item(row, 0)
        meta = item.data(Qt.UserRole) if item else None
        if not meta or meta[0] != "u":
            QMessageBox.information(
                self,
                "How to Map an Uncovered Fragment",
                "To map an uncovered fragment:\n\n"
                "1. Scroll down in the table above to the '--- UNCOVERED FRAGMENTS ---' section.\n"
                "2. Click on any fragment row (e.g. 'Frag' / 'Alternative').\n"
                "3. Click '➕ Map Fragment' to assign that fragment to a Guideline ID (e.g. G1).\n\n"
                "Note: To edit the selected guideline (G10), use '✏️ Change Status' or '💬 Edit Feedback'."
            )
            return

        idx = meta[1]
        uf = self.uncovered_data[idx]
        desc = uf.get("fragment", uf.get("fragment_description", uf.get("description", "")))

        rel_ids = uf.get("related_guideline_ids") or uf.get("related_guideline_id") or uf.get("guideline_id") or []
        if isinstance(rel_ids, list):
            default_gid = str(rel_ids[0]).strip() if rel_ids else ""
        else:
            default_gid = str(rel_ids).strip()

        gid, ok = QInputDialog.getText(
            self,
            "Map Fragment",
            f"Enter Guideline ID (e.g. G1) for:\n'{desc[:60]}...':",
            text=default_gid,
        )
        if ok and gid.strip():
            target_gid = gid.strip()
            _fields = ("compliance_status", "matched_elements", "reference_guideline", "evidence", "notes")
            _prev_g = next((g for g in self.compliance_data if g.get("guideline_id") == target_gid), None)
            before_state = {
                "fragment": copy.deepcopy(uf),
                "guideline": {k: copy.deepcopy(_prev_g.get(k)) for k in _fields} if _prev_g else None,
            }
            self._push_undo_snapshot(f"Map Fragment → {target_gid}")
            mapping = self.current_raw_data.setdefault("existing_mapping", [])
            m_elems = uf.get("matched_elements") or uf.get("elements") or []
            matched = False
            for entry in mapping:
                if entry.get("guideline_id") == target_gid:
                    entry["compliance_status"] = "Satisfied"
                    entry["label"] = "Satisfied"
                    entry["evidence"] = desc
                    if m_elems:
                        entry["matched_elements"] = m_elems
                    if "notes" in uf:
                        entry["notes"] = uf["notes"]
                    if "reference_guideline" in uf:
                        entry["reference_guideline"] = uf["reference_guideline"]
                    matched = True
                    break
            if not matched:
                mapping.append({
                    "guideline_id": target_gid,
                    "compliance_status": "Satisfied",
                    "label": "Satisfied",
                    "evidence": desc,
                    "matched_elements": m_elems,
                    "notes": uf.get("notes", "Mapped by Human Reviewer"),
                    "reference_guideline": uf.get("reference_guideline", f"Guideline {target_gid}"),
                })
            m_elems_str = ", ".join(str(x) for x in m_elems) if isinstance(m_elems, list) else str(m_elems or "")
            target_found_in_comp = False
            for g in self.compliance_data:
                if g.get("guideline_id") == target_gid:
                    g["compliance_status"] = "Satisfied"
                    g["label"] = "Satisfied"
                    g["evidence"] = desc
                    if m_elems_str:
                        g["matched_elements"] = m_elems_str
                    if "notes" in uf:
                        g["notes"] = uf["notes"]
                    if "reference_guideline" in uf:
                        g["reference_guideline"] = uf["reference_guideline"]
                    target_found_in_comp = True
                    break
            if not target_found_in_comp:
                self.compliance_data.append({
                    "guideline_id": target_gid,
                    "label": "Satisfied",
                    "compliance_status": "Satisfied",
                    "matched_elements": m_elems_str,
                    "reference_guideline": uf.get("reference_guideline", f"Guideline {target_gid}"),
                    "evidence": desc,
                    "notes": uf.get("notes", "Mapped by Human Reviewer"),
                })
            for entry in self.current_raw_data.get("potential_found", []):
                if isinstance(entry, dict) and entry.get("guideline_id") == target_gid:
                    entry["compliance_status"] = "Satisfied"
                    entry["label"] = "Satisfied"
                    entry["evidence"] = desc
                    if m_elems:
                        entry["matched_elements"] = m_elems
                    if "notes" in uf:
                        entry["notes"] = uf["notes"]
                    if "reference_guideline" in uf:
                        entry["reference_guideline"] = uf["reference_guideline"]
            
            def _sort_key(item):
                gid = item.get("guideline_id", "") if isinstance(item, dict) else ""
                m = re.search(r'\d+', gid)
                return (0, int(m.group()), gid) if m else (1, 0, gid)
                
            mapping.sort(key=_sort_key)
            self.compliance_data.sort(key=_sort_key)

            self.uncovered_data.pop(idx)
            self.current_raw_data["uncovered_fragments"] = self.uncovered_data
            self._recalculate_score()
            self._populate_tree_table()
            if self._annotate_active:
                raw_m = self.model_text_edit.toPlainText().strip()
                if raw_m:
                    render_text = self._build_annotated_puml(raw_m)
                    self._render_diagram(render_text)
            _new_g = next((g for g in self.compliance_data if g.get("guideline_id") == target_gid), None)
            log_change(
                "Agent3", "map_fragment", f"guideline={target_gid} | fragment_idx={idx}",
                before=before_state,
                after={
                    "fragment": None,
                    "guideline": {k: copy.deepcopy(_new_g.get(k)) for k in _fields} if _new_g else None,
                },
            )
            self._save_hitl_changes()

    def _hitl_unmap_fragment(self) -> None:
        rows = self.tree_table.selectionModel().selectedRows()
        if not rows:
            QMessageBox.warning(self, "No Selection", "Select a guideline row to unmap.")
            return
        row = rows[0].row()
        item = self.tree_table.item(row, 0)
        meta = item.data(Qt.UserRole) if item else None
        if not meta or meta[0] != "g":
            QMessageBox.warning(self, "Invalid Selection", "Select a guideline entry to unmap.")
            return

        idx = meta[1]
        g = self.compliance_data[idx]
        gid = g.get("guideline_id", "")
        ev = g.get("evidence", "")
        matched_elems = g.get("matched_elements", "")
        ref_gl = g.get("reference_guideline", "")
        notes = g.get("notes", "")

        reply = QMessageBox.question(
            self, "Unmap Fragment", f"Unmap evidence from {gid} and return it to uncovered fragments?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            before_state = {"guideline": copy.deepcopy(g), "fragment": None}
            self._push_undo_snapshot(f"Unmap {gid}")
            # Remove from compliance_data so it disappears from the guidelines table
            self.compliance_data.pop(idx)
            
            # Remove from underlying data lists
            for lst_name in ["existing_mapping", "potential_found"]:
                lst = self.current_raw_data.get(lst_name, [])
                if lst:
                    self.current_raw_data[lst_name] = [
                        entry for entry in lst 
                        if not (isinstance(entry, dict) and entry.get("guideline_id") == gid)
                    ]
            
            desc = ev if ev else f"Unmapped fragment from {gid}"
            uf_list = self.current_raw_data.setdefault("uncovered_fragments", [])
            uf_list.append({
                "fragment_id": f"UF_unmapped_{len(uf_list)+1}",
                "label": "Alternative",
                "fragment_description": desc,
                "matched_elements": matched_elems,
                "reference_guideline": ref_gl,
                "notes": notes,
            })
            self.uncovered_data = uf_list
            
            self._recalculate_score()
            self._populate_tree_table()
            if self._annotate_active:
                raw_m = self.model_text_edit.toPlainText().strip()
                if raw_m:
                    render_text = self._build_annotated_puml(raw_m)
                    self._render_diagram(render_text)
            log_change(
                "Agent3", "unmap_fragment", f"guideline={gid}",
                before=before_state,
                after={"guideline": None, "fragment": copy.deepcopy(uf_list[-1])},
            )
            self._save_hitl_changes()

    def _save_hitl_changes(self, silent: bool = False) -> None:
        out_dir = self.output_dir_edit.text().strip()
        agg_file = self.aggregate_combo.currentText()
        if not out_dir or not agg_file:
            if not silent:
                QMessageBox.warning(self, "Missing Destination", "Select an aggregate file to save changes.")
            return

        agg_path = Path(out_dir) / "aggregate" / agg_file
        try:
            agg_path.write_text(json.dumps(self.current_raw_data, indent=2, ensure_ascii=False), encoding="utf-8")
            # Update compliance_vectors.json and uncovered_fragments.json
            cv_file = Path(out_dir) / "compliance_vectors.json"
            uf_file = Path(out_dir) / "uncovered_fragments.json"
            state_file = Path(out_dir) / "pipeline_state.json"

            cid = self.current_raw_data.get("case_id", agg_path.stem)
            if cv_file.exists():
                cv_map = json.loads(cv_file.read_text(encoding="utf-8"))
                cv_map[cid] = self.current_raw_data
                cv_file.write_text(json.dumps(cv_map, indent=2, ensure_ascii=False), encoding="utf-8")
            if uf_file.exists():
                uf_map = json.loads(uf_file.read_text(encoding="utf-8"))
                uf_map[cid] = {"uncovered_fragments": self.uncovered_data}
                uf_file.write_text(json.dumps(uf_map, indent=2, ensure_ascii=False), encoding="utf-8")

            if state_file.exists():
                st = json.loads(state_file.read_text(encoding="utf-8"))
                if "compliance_vectors" in st and isinstance(st["compliance_vectors"], dict):
                    st["compliance_vectors"][cid] = self.current_raw_data
                    state_file.write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")

            self.evaluation_updated.emit(cid, self.current_raw_data, {"uncovered_fragments": self.uncovered_data})
            if not silent:
                QMessageBox.information(self, "Saved", f"Successfully saved human edits for case {cid}.")
            log_action("Agent3", "save_changes", f"case_id={cid}, file={agg_file}")
        except Exception as exc:
            QMessageBox.critical(self, "Save Error", str(exc))

    # ── Export All to CSV ──

    def export_all_to_csv(self) -> None:
        """Export all cases to an English CSV table with columns:
        - Case / Group
        - Score (out of 100)
        - Notes (contains only Not-Satisfied and Partially-Satisfied guidelines with point deductions out of 100, and final note)
        """
        out_dir = self.output_dir_edit.text().strip()
        if not out_dir or not os.path.exists(out_dir):
            QMessageBox.warning(self, "No Output Folder", "Please configure or select a valid output folder first.")
            return

        # Ensure latest aggregate files exist
        self._auto_export_per_case(out_dir)

        # Auto-save any in-progress edits on currently viewed case
        if self.current_raw_data and self.aggregate_combo.currentText():
            curr_agg = Path(out_dir) / "aggregate" / self.aggregate_combo.currentText()
            try:
                curr_agg.write_text(json.dumps(self.current_raw_data, indent=2, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass

        agg_dir = Path(out_dir) / "aggregate"
        if not agg_dir.exists():
            QMessageBox.warning(self, "No Cases", "Aggregate cases directory does not exist.")
            return

        def _sort_key(p: Path):
            m = re.search(r'\d+', p.stem)
            return (0, int(m.group()), p.stem) if m else (1, 0, p.stem)

        agg_files = sorted(agg_dir.glob("*.json"), key=_sort_key)
        if not agg_files:
            QMessageBox.warning(self, "No Cases Found", "No case aggregate files were found to export.")
            return

        # Load reference guidelines map if not already loaded
        if not self.reference_guidelines_map:
            ref_path = Path(out_dir) / "reference_guidelines.json"
            if ref_path.exists():
                self._load_reference_guidelines_map(ref_path)

        rows = []
        for p in agg_files:
            try:
                cid_stem = p.stem
                if self.current_raw_data and str(self.current_raw_data.get("case_id", "")) == cid_stem:
                    data = self.current_raw_data
                else:
                    data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue

            cid = str(data.get("case_id") or data.get("group_name") or data.get("group") or p.stem)
            gname = str(data.get("group_name") or data.get("group") or "").strip()
            case_col = f"{cid} - {gname}" if (gname and gname != cid) else cid

            existing = list(data.get("existing_mapping", []) or [])
            potential = list(data.get("potential_found", []) or [])
            existing_ids = {e.get("guideline_id") for e in existing if isinstance(e, dict)}
            for pot in potential:
                if isinstance(pot, dict) and pot.get("guideline_id") not in existing_ids:
                    existing.append(pot)

            total_g = len(existing)
            total_possible = total_g * self.sat_weight if total_g > 0 else 1.0

            # Score calculation
            raw_pct = data.get("score_pct")
            if raw_pct is not None and str(raw_pct).strip() != "":
                try:
                    final_score = float(raw_pct)
                except (ValueError, TypeError):
                    final_score = None
            else:
                final_score = None

            if final_score is None:
                pts = sum(
                    self.sat_weight if g.get("compliance_status") in ("Satisfied", "MAPPED")
                    else (self.part_weight if g.get("compliance_status") in ("Partially-Satisfied", "Partial") else self.not_weight)
                    for g in existing if isinstance(g, dict)
                )
                base_pct = (pts / total_possible * 100.0) if total_possible > 0 else 0.0
                ded_val = float(data.get("score_deduction", data.get("manual_deduction", 0.0)) or 0.0)
                adj_val = float(data.get("score_adjustment", data.get("manual_adjustment", -ded_val)) or 0.0)
                final_score = max(0.0, min(100.0, base_pct + adj_val))

            score_rounded = round(final_score, 1)
            score_str = f"{score_rounded:g}"

            # Filter notes: only Not-Satisfied, Partially-Satisfied, and final note
            notes_list = []
            for entry in existing:
                if not isinstance(entry, dict):
                    continue
                status = str(entry.get("compliance_status", "")).strip()
                if status not in ("Not-Satisfied", "Partially-Satisfied", "UNOPERATIONALIZED", "Partial", "Not Satisfied", "Partially Satisfied"):
                    continue

                # Point deduction for this guideline out of 100
                if status in ("Not-Satisfied", "UNOPERATIONALIZED", "Not Satisfied"):
                    pts_deducted = ((self.sat_weight - self.not_weight) / total_possible) * 100.0
                else:
                    pts_deducted = ((self.sat_weight - self.part_weight) / total_possible) * 100.0

                ded_val = round(pts_deducted, 2)
                ded_str = f"-{ded_val:g} pts"

                gid = str(entry.get("guideline_id", "")).strip()
                note_body = (entry.get("notes") or "").strip()
                if not note_body:
                    note_body = (entry.get("evidence") or "").strip()

                ref_obj = self.reference_guidelines_map.get(gid, {}) or self.reference_guidelines_map.get(gid.replace("G", "G_"), {})
                g_name = entry.get("guideline_name") or ref_obj.get("guideline_name") or ref_obj.get("name") or ""
                if g_name and not note_body.startswith(g_name):
                    header = f"[{gid} - {g_name} ({status} | {ded_str})]"
                else:
                    header = f"[{gid} ({status} | {ded_str})]"

                citation = (
                    entry.get("citation")
                    or ref_obj.get("citation")
                    or entry.get("reference_guideline")
                    or ref_obj.get("reference_guideline")
                    or ""
                ).strip()

                item_lines = [header]
                if citation:
                    item_lines.append(f'Citation: "{citation}"')
                if note_body and note_body != citation:
                    item_lines.append(f"Note: {note_body}")
                elif not citation and note_body:
                    item_lines.append(f"Note: {note_body}")

                notes_list.append("\n".join(item_lines))

            gen_notes = (data.get("general_notes") or data.get("reviewer_notes") or data.get("general_comment") or "").strip()
            ded_val = float(data.get("score_deduction", data.get("manual_deduction", 0.0)) or 0.0)
            adj_val = float(data.get("score_adjustment", data.get("manual_adjustment", -ded_val)) or 0.0)
            adj_parts = []
            if adj_val > 0:
                adj_parts.append(f"[+{adj_val:g}% factor]")
            elif adj_val < 0:
                adj_parts.append(f"[{adj_val:g}% deduction]")
            if gen_notes:
                adj_parts.append(gen_notes)
            final_note_text = " ".join(adj_parts).strip()
            if final_note_text:
                notes_list.append(f"[Final Note]: {final_note_text}")

            cell_notes = "<br>\n<br>\n".join(notes_list)
            rows.append([case_col, score_str, cell_notes])

        default_file = str(Path(out_dir) / "cases_summary.csv")
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export All Cases to CSV",
            default_file,
            "CSV Files (*.csv);;All Files (*)"
        )
        if not file_path:
            return

        try:
            with open(file_path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
                writer.writerow(["Case / Group", "Score (out of 100)", "Notes"])
                for r in rows:
                    writer.writerow(r)

            log_action("Agent3", "export_all_csv", f"file={file_path}, cases_count={len(rows)}")
            QMessageBox.information(
                self,
                "Export Successful",
                f"Successfully exported {len(rows)} cases to:\n{file_path}"
            )
        except Exception as exc:
            QMessageBox.critical(self, "Export Error", f"Failed to write CSV file:\n{exc}")