import sys
import re
import json
import time
import shutil
import subprocess
from collections import deque

import psutil

from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTimer
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QHBoxLayout, QVBoxLayout,
    QLabel, QFrame, QGridLayout, QPushButton, QStackedWidget, QTextEdit,
    QDialog, QComboBox, QSpinBox, QCheckBox, QPlainTextEdit, QDialogButtonBox
)
from PyQt6.QtCore import QSettings

import pyqtgraph as pg


# ============================================================
# HARDWARE AND CLI DETECTION
# ============================================================

# LM Studio CLI
LMS_PATH = shutil.which("lms")
HAS_LMS_CLI = LMS_PATH is not None

# NVIDIA GPU support
try:
    import pynvml

    pynvml.nvmlInit()
    HAS_NVML = True

except Exception:
    HAS_NVML = False

# AMD GPU support
AMD_SMI_PATH = shutil.which("amd-smi")
HAS_AMD_SMI = AMD_SMI_PATH is not None


def run_json_command(command, timeout=5):
    """Runs a command and returns its JSON output."""

    startupinfo = None
    creationflags = 0

    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        creationflags = subprocess.CREATE_NO_WINDOW

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            startupinfo=startupinfo,
            creationflags=creationflags
        )

        if result.returncode != 0:
            return None

        return json.loads(result.stdout)

    except (
        subprocess.TimeoutExpired,
        json.JSONDecodeError,
        FileNotFoundError,
        OSError
    ):
        return None


def numeric_value(value):
    """Converts a numeric value or a numeric string into float."""

    if isinstance(value, (int, float)):
        return float(value)

    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)

        if match:
            try:
                return float(match.group())
            except ValueError:
                pass

    return None


def normalize_key(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def find_metric(data, possible_names):
    """Recursively searches JSON data for a numeric metric."""

    possible_names = {
        normalize_key(name) for name in possible_names
    }

    if isinstance(data, dict):

        # Check direct matches first.
        for key, value in data.items():

            if normalize_key(key) in possible_names:
                result = numeric_value(value)

                if result is not None:
                    return result

                if isinstance(value, dict):
                    for subkey in (
                        "value", "current", "used", "total"
                    ):
                        if subkey in value:
                            result = numeric_value(value[subkey])

                            if result is not None:
                                return result

        # Search nested objects.
        for value in data.values():
            result = find_metric(value, possible_names)

            if result is not None:
                return result

    elif isinstance(data, list):

        for item in data:
            result = find_metric(item, possible_names)

            if result is not None:
                return result

    return None


def find_text(data, possible_names):
    """Recursively searches JSON data for a text value."""

    possible_names = {
        normalize_key(name) for name in possible_names
    }

    if isinstance(data, dict):

        for key, value in data.items():

            if normalize_key(key) in possible_names:
                if isinstance(value, str) and value.strip():
                    return value.strip()

            if isinstance(value, (dict, list)):
                result = find_text(value, possible_names)

                if result:
                    return result

    elif isinstance(data, list):

        for item in data:
            result = find_text(item, possible_names)

            if result:
                return result

    return None


# ============================================================
# AMD GPU MONITORING
# ============================================================

def get_amd_gpu_stats():
    """
    Collects AMD GPU metrics through AMD SMI.

    Requires amd-smi to be installed and accessible through PATH.
    """

    if not HAS_AMD_SMI:
        return []

    data = run_json_command([
        AMD_SMI_PATH,
        "metric",
        "--json"
    ])

    if not data:
        return []

    # Find the GPU records.
    if isinstance(data, list):
        gpu_entries = [
            item for item in data
            if isinstance(item, dict)
        ]

    elif isinstance(data, dict):

        gpu_entries = None

        # Check common GPU collection names.
        for key, value in data.items():

            if normalize_key(key) in {
                "gpu", "gpus", "gpumetrics"
            } and isinstance(value, list):

                gpu_entries = [
                    item for item in value
                    if isinstance(item, dict)
                ]
                break

        # Fallback for other AMD SMI JSON layouts.
        if gpu_entries is None:

            candidates = []

            def find_gpu_lists(obj):

                if isinstance(obj, dict):
                    for value in obj.values():
                        find_gpu_lists(value)

                elif isinstance(obj, list):

                    dictionaries = [
                        item for item in obj
                        if isinstance(item, dict)
                    ]

                    if dictionaries:
                        candidates.append(dictionaries)

                    for item in obj:
                        find_gpu_lists(item)

            find_gpu_lists(data)

            if candidates:
                gpu_entries = max(
                    candidates,
                    key=len
                )
            else:
                gpu_entries = [data]

    else:
        return []

    results = []

    for index, entry in enumerate(gpu_entries):

        # GPU utilization
        util = find_metric(entry, {
            "gpu_usage",
            "gpu_util",
            "gpu_utilization",
            "gfx_activity",
            "gfx_usage",
            "usage"
        })

        # VRAM
        vram_used = find_metric(entry, {
            "vram_used",
            "memory_used",
            "used_vram",
            "vram_used_bytes"
        })

        vram_total = find_metric(entry, {
            "vram_total",
            "memory_total",
            "total_vram",
            "vram_total_bytes"
        })

        # Temperature
        temp = find_metric(entry, {
            "temperature",
            "gpu_temperature",
            "temperature_edge",
            "edge",
            "hotspot"
        })

        # Power
        power = find_metric(entry, {
            "power",
            "socket_power",
            "average_power",
            "average_socket_power",
            "power_usage"
        })

        # Name
        name = find_text(entry, {
            "product_name",
            "market_name",
            "gpu_name",
            "name"
        })

        # Skip completely unrecognized entries.
        if all(value is None for value in (
            util,
            vram_used,
            vram_total,
            temp,
            power
        )):
            continue

        # Convert VRAM to GB.
        #
        # AMD SMI versions may report memory in different units.
        # Large values are treated as bytes, smaller values as MB.

        if vram_used is not None:

            if vram_used >= 1024 ** 3:
                vram_used /= 1024 ** 3

            elif vram_used >= 1024:
                vram_used /= 1024

        if vram_total is not None:

            if vram_total >= 1024 ** 3:
                vram_total /= 1024 ** 3

            elif vram_total >= 1024:
                vram_total /= 1024

        results.append({
            "name": name or f"AMD GPU {index}",
            "util": util if util is not None else 0.0,
            "vram_used": vram_used or 0.0,
            "vram_cap": vram_total or 0.0,
            "temp": temp,
            "power": power
        })

    return results



# ============================================================
# BIONIC DIALOGS AND STARTUP DIAGNOSTICS
# ============================================================

DIALOG_STYLE = """
QDialog, QWidget {
    background: #191919;
    color: #eeeeee;
    font-family: 'Segoe UI';
}
QLabel#dialogTitle {
    color: #ffffff;
    font-size: 18px;
    font-weight: 700;
}
QLabel#muted {
    color: #999999;
}
QPushButton {
    background: #292929;
    color: #eeeeee;
    border: 1px solid #3b3b3b;
    border-radius: 5px;
    padding: 7px 14px;
}
QPushButton:hover { background: #353535; border-color: #10b981; }
QPushButton:default { background: #087f5b; border-color: #10b981; }
QComboBox, QSpinBox, QPlainTextEdit {
    background: #222222;
    color: #eeeeee;
    border: 1px solid #3b3b3b;
    border-radius: 4px;
    padding: 5px;
}
QCheckBox { spacing: 8px; }
"""

class BionicMessageDialog(QDialog):
    """Themed diagnostic/error dialog with expandable technical details."""

    def __init__(self, title, message, details="", severity="error", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(470)
        self.setStyleSheet(DIALOG_STYLE)

        layout = QVBoxLayout(self)
        heading = QHBoxLayout()

        symbol = QLabel("!" if severity == "error" else "i")
        symbol.setFixedSize(38, 38)
        symbol.setAlignment(Qt.AlignmentFlag.AlignCenter)
        symbol.setStyleSheet(
            "background:#3a2020; color:#ff7777; border:1px solid #754040;"
            "border-radius:19px; font-size:22px; font-weight:bold;"
            if severity == "error" else
            "background:#20352f; color:#10b981; border:1px solid #28634e;"
            "border-radius:19px; font-size:22px; font-weight:bold;"
        )
        heading.addWidget(symbol)

        title_label = QLabel(title)
        title_label.setObjectName("dialogTitle")
        heading.addWidget(title_label, 1)
        layout.addLayout(heading)

        body = QLabel(message)
        body.setWordWrap(True)
        body.setStyleSheet("font-size:13px; padding:5px 0 8px 0;")
        layout.addWidget(body)

        self.details_box = QPlainTextEdit()
        self.details_box.setReadOnly(True)
        self.details_box.setPlainText(details or "No additional technical details.")
        self.details_box.setMaximumHeight(125)
        self.details_box.setVisible(False)
        layout.addWidget(self.details_box)

        buttons = QHBoxLayout()
        details_button = QPushButton("Show details")
        details_button.clicked.connect(self.toggle_details)
        buttons.addWidget(details_button)
        buttons.addStretch()

        close_button = QPushButton("Close")
        close_button.setDefault(True)
        close_button.clicked.connect(self.accept)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)

        self.details_button = details_button

    def toggle_details(self):
        visible = not self.details_box.isVisible()
        self.details_box.setVisible(visible)
        self.details_button.setText("Hide details" if visible else "Show details")
        self.adjustSize()


class StartupDiagnosticsDialog(QDialog):
    """Runs lightweight dependency/device checks before opening the main UI."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("BionicTaskManager — Startup Check")
        self.setMinimumWidth(520)
        self.setStyleSheet(DIALOG_STYLE)

        layout = QVBoxLayout(self)
        title = QLabel("System diagnostics")
        title.setObjectName("dialogTitle")
        layout.addWidget(title)
        intro = QLabel("Checking the monitoring components available on this PC.")
        intro.setObjectName("muted")
        layout.addWidget(intro)

        self.status_labels = {}
        checks = [
            ("LM Studio CLI", HAS_LMS_CLI, LMS_PATH or "The 'lms' command was not found in PATH."),
            ("NVIDIA monitoring", HAS_NVML, "Python NVML binding / NVIDIA driver availability."),
            ("AMD monitoring tool", HAS_AMD_SMI, AMD_SMI_PATH or "The 'amd-smi' command was not found in PATH."),
        ]

        for name, available, detail in checks:
            row = QHBoxLayout()
            name_label = QLabel(name)
            row.addWidget(name_label, 1)
            status = QLabel("AVAILABLE" if available else "NOT FOUND")
            status.setAlignment(Qt.AlignmentFlag.AlignRight)
            status.setStyleSheet(
                "color:#10b981; font-weight:bold;" if available
                else "color:#e0a34a; font-weight:bold;"
            )
            row.addWidget(status)
            layout.addLayout(row)
            note = QLabel(str(detail))
            note.setObjectName("muted")
            note.setWordWrap(True)
            layout.addWidget(note)

        gpu_count = 0
        nvidia_detail = "NVML is unavailable."
        if HAS_NVML:
            try:
                gpu_count = pynvml.nvmlDeviceGetCount()
                nvidia_detail = f"{gpu_count} NVIDIA GPU(s) detected through NVML."
            except Exception as exc:
                nvidia_detail = f"NVML could not query devices: {exc}"

        nvidia_row = QHBoxLayout()
        nvidia_row.addWidget(QLabel("NVIDIA device detection"), 1)
        nvidia_status = QLabel(f"{gpu_count} FOUND" if gpu_count else "NONE FOUND")
        nvidia_status.setStyleSheet(
            "color:#10b981; font-weight:bold;" if gpu_count else
            "color:#e0a34a; font-weight:bold;"
        )
        nvidia_row.addWidget(nvidia_status)
        layout.addLayout(nvidia_row)
        nvidia_note = QLabel(nvidia_detail)
        nvidia_note.setObjectName("muted")
        nvidia_note.setWordWrap(True)
        layout.addWidget(nvidia_note)

        amd_detail = "AMD SMI was not found."
        amd_ok = False
        if HAS_AMD_SMI:
            amd_data = run_json_command([AMD_SMI_PATH, "metric", "--json"], timeout=4)
            amd_ok = amd_data is not None
            amd_detail = "AMD SMI returned readable JSON metrics." if amd_ok else (
                "AMD SMI is installed, but its metric command did not return valid JSON."
            )
        amd_row = QHBoxLayout()
        amd_row.addWidget(QLabel("AMD metric query"), 1)
        amd_status = QLabel("READY" if amd_ok else ("NOT VERIFIED" if HAS_AMD_SMI else "UNAVAILABLE"))
        amd_status.setStyleSheet(
            "color:#10b981; font-weight:bold;" if amd_ok else
            "color:#e0a34a; font-weight:bold;"
        )
        amd_row.addWidget(amd_status)
        layout.addLayout(amd_row)
        amd_note = QLabel(amd_detail)
        amd_note.setObjectName("muted")
        amd_note.setWordWrap(True)
        layout.addWidget(amd_note)

        footer = QLabel("Missing optional tools will disable only their related monitoring features.")
        footer.setObjectName("muted")
        footer.setWordWrap(True)
        layout.addWidget(footer)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)


class BionicSettingsDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("BionicTaskManager — Settings")
        self.setMinimumWidth(440)
        self.setStyleSheet(DIALOG_STYLE)
        self.settings = settings

        layout = QVBoxLayout(self)
        title = QLabel("Settings")
        title.setObjectName("dialogTitle")
        layout.addWidget(title)

        layout.addWidget(QLabel("GPU monitoring mode"))
        self.gpu_mode = QComboBox()
        self.gpu_mode.addItems(["NVIDIA", "AMD", "Mixed"])
        current_mode = settings.value("gpu_mode", "Mixed")
        self.gpu_mode.setCurrentText(current_mode)
        layout.addWidget(self.gpu_mode)

        layout.addWidget(QLabel("Monitoring refresh interval"))
        self.interval = QSpinBox()
        self.interval.setRange(500, 10000)
        self.interval.setSingleStep(500)
        self.interval.setSuffix(" ms")
        self.interval.setValue(int(settings.value("refresh_ms", 1000)))
        layout.addWidget(self.interval)

        self.startup_checks = QCheckBox("Show startup diagnostics when the app launches")
        self.startup_checks.setChecked(settings.value("startup_diagnostics", True, type=bool))
        layout.addWidget(self.startup_checks)

        self.ai_monitoring = QCheckBox("Enable LM Studio monitoring")
        self.ai_monitoring.setChecked(settings.value("ai_monitoring", True, type=bool))
        layout.addWidget(self.ai_monitoring)

        hint = QLabel("Changes are saved immediately when you press Apply. GPU mode changes take effect on the next refresh.")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Apply |
            QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def save(self):
        self.settings.setValue("gpu_mode", self.gpu_mode.currentText())
        self.settings.setValue("refresh_ms", self.interval.value())
        self.settings.setValue("startup_diagnostics", self.startup_checks.isChecked())
        self.settings.setValue("ai_monitoring", self.ai_monitoring.isChecked())


class CreditsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("BionicTaskManager — Credits")
        self.setStyleSheet(DIALOG_STYLE)
        layout = QVBoxLayout(self)
        title = QLabel("Credits")
        title.setObjectName("dialogTitle")
        layout.addWidget(title)
        layout.addWidget(QLabel(
            "BionicTaskManager\n\n"
            "Application design and integration: Project developer\n\n"
            "Built with:\n"
            "• Python\n• PyQt6 — desktop interface\n• pyqtgraph — live performance graphs\n"
            "• psutil — CPU and memory statistics\n"
            "• pynvml / NVIDIA Management Library — NVIDIA telemetry\n"
            "• AMD SMI — AMD telemetry (when installed)\n"
            "• LM Studio CLI — local model output monitoring"
        ))
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.accept)
        layout.addWidget(close_button)


# ============================================================
# PYQTGRAPH CONFIGURATION
# ============================================================

pg.setConfigOption("background", "#191919")
pg.setConfigOption("foreground", "#a0a0a0")
pg.setConfigOptions(antialias=True)


# ============================================================
# LM STUDIO TOOL CALL DETECTION
# ============================================================

def extract_tool_calls(data, raw_content):
    """Detects tool calls from JSON fields or XML tags."""

    detected_tools = []

    # Structured tool_calls fields.
    msg = data.get("message", data.get("output", data))

    if isinstance(msg, dict):

        tool_calls = (
            msg.get("tool_calls")
            or data.get("tool_calls")
        )

        if isinstance(tool_calls, list):

            for tc in tool_calls:

                if not isinstance(tc, dict):
                    continue

                func = tc.get("function", tc)

                if isinstance(func, dict):
                    name = func.get("name")

                    if name:
                        detected_tools.append(name)

    # XML-style tool calls.
    if not detected_tools and isinstance(raw_content, str):

        xml_matches = re.findall(
            r"<tool_call>\s*(\{.*?\})\s*</tool_call>",
            raw_content,
            re.DOTALL
        )

        for match in xml_matches:

            try:
                parsed = json.loads(match)

                if "name" in parsed:
                    detected_tools.append(parsed["name"])

            except json.JSONDecodeError:
                pass

        # Fallback regex.
        if not detected_tools and "<tool_call>" in raw_content:

            name_match = re.search(
                r'"name"\s*:\s*"([^"]+)"',
                raw_content
            )

            if name_match:
                detected_tools.append(name_match.group(1))

    return detected_tools


# ============================================================
# LM STUDIO BACKGROUND WORKER
# ============================================================

def _lookup_value(data, aliases, default=None):
    """Find a value by normalized key, including nested LM Studio stats."""
    wanted = {normalize_key(name) for name in aliases}

    if isinstance(data, dict):
        for key, value in data.items():
            if normalize_key(key) in wanted and value is not None:
                return value
        for value in data.values():
            found = _lookup_value(value, aliases, default=None)
            if found is not None:
                return found
    elif isinstance(data, list):
        for value in data:
            found = _lookup_value(value, aliases, default=None)
            if found is not None:
                return found
    return default


def _as_float(value, default=0.0):
    if isinstance(value, (int, float)):
        return float(value)
    parsed = numeric_value(value)
    return parsed if parsed is not None else default


def parse_lms_log_event(envelope):
    """Parse the DiagnosticsLogEvent shape emitted by `lms log stream --json`.

    Current LM Studio CLI wraps the actual model event in `data`, e.g.
    {"timestamp": ..., "data": {"type": "llm.prediction.output", ...}}.
    Older/alternate builds may emit the event fields at the top level, so
    both shapes are accepted.
    """
    if not isinstance(envelope, dict):
        return None

    payload = envelope.get("data", envelope)
    if not isinstance(payload, dict):
        return None

    event_type = str(payload.get("type", "")).lower()
    # The output filter should only send output events, but verify the type
    # where the CLI includes it so input/server events aren't counted.
    if event_type and event_type not in {
        "llm.prediction.output", "llm.prediction.complete", "prediction.output"
    }:
        return None

    raw_output = payload.get("output", payload.get("content", payload.get("text", "")))
    if isinstance(raw_output, dict):
        raw_output = raw_output.get("content", raw_output.get("text", ""))
    if isinstance(raw_output, list):
        raw_output = "".join(str(part) for part in raw_output)
    raw_text = str(raw_output or "").strip()

    stats = payload.get("stats")
    if not isinstance(stats, (dict, list)):
        stats = envelope.get("stats", {})
    if not isinstance(stats, (dict, list)):
        stats = {}

    # LM Studio's stats are included in the nested event data. Accept common
    # naming variants to avoid silently dropping values across CLI versions.
    tps = _as_float(_lookup_value(stats, [
        "tokensPerSecond", "tokens_per_second", "tokPerSec", "generationSpeed"
    ]))
    ttft = _as_float(_lookup_value(stats, [
        "timeToFirstTokenSec", "time_to_first_token_sec", "ttft", "timeToFirstToken"
    ]))
    token_count = _as_float(_lookup_value(stats, [
        "predictedTokensCount", "predicted_tokens_count", "outputTokens", "completionTokens"
    ]))

    model = payload.get("modelIdentifier") or payload.get("model") or "Active Model"
    model = str(model)

    tools = extract_tool_calls(payload, raw_text)
    if tools:
        response = "\n".join(f"AI used tool: {tool}" for tool in tools)
    else:
        response = raw_text or "(LM Studio reported an output event without response text)"

    # An output event is useful even if this CLI version doesn't provide stats.
    if not raw_text and not tools and not stats:
        return None

    return {
        "model": model,
        "tps": tps,
        "ttft": ttft,
        "tokens": int(token_count),
        "response": response,
        "is_tool": bool(tools),
    }


class LMSLogWorker(QThread):
    """Background listener for LM Studio's newline-delimited JSON diagnostics."""

    new_event = pyqtSignal(dict)
    status_update = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._process = None
        self._stop_requested = False

    def request_stop(self):
        self._stop_requested = True
        if self._process is not None:
            try:
                self._process.terminate()
            except Exception:
                pass

    def run(self):
        if not HAS_LMS_CLI:
            self.status_update.emit("LM Studio CLI not installed or not in PATH")
            return

        cmd = [
            LMS_PATH, "log", "stream",
            "--source", "model",
            "--filter", "output",
            "--stats", "--json",
        ]

        startupinfo = None
        creationflags = 0
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            creationflags = subprocess.CREATE_NO_WINDOW

        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                startupinfo=startupinfo,
                creationflags=creationflags,
            )
            self._process = process
            stderr_lines = deque(maxlen=30)

            # Drain stderr separately so the child process cannot block if it
            # writes diagnostics there. Keep a short tail for useful errors.
            import threading
            def drain_stderr():
                try:
                    for err_line in process.stderr:
                        if err_line.strip():
                            stderr_lines.append(err_line.strip())
                except Exception:
                    pass

            stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
            stderr_thread.start()
            self.status_update.emit("Listener started — waiting for LM Studio model output")

            for line in process.stdout:
                if self._stop_requested:
                    break
                line = line.strip()
                if not line:
                    continue

                try:
                    envelope = json.loads(line)
                except json.JSONDecodeError:
                    # Some CLI builds may print a non-JSON startup line.
                    continue

                event = parse_lms_log_event(envelope)
                if event is not None:
                    self.new_event.emit(event)
                    self.status_update.emit("Receiving LM Studio model output")

            if self._stop_requested and process.poll() is None:
                process.terminate()

            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)

            stderr_thread.join(timeout=0.5)
            self._process = None

            if not self._stop_requested:
                if process.returncode == 0:
                    self.status_update.emit("LM Studio log stream ended")
                else:
                    detail = " | ".join(stderr_lines) or f"lms exited with code {process.returncode}"
                    self.status_update.emit(f"LM Studio stream error: {detail[-300:]}")

        except FileNotFoundError:
            self.status_update.emit("LM Studio CLI executable not found")
        except Exception as exc:
            self.status_update.emit(f"LM Studio stream error: {exc}")
        finally:
            self._process = None


# ============================================================
# SIDEBAR CARD
# ============================================================

class SidebarCard(QPushButton):

    """Left navigation card with live mini-sparkline."""

    def __init__(self, title, accent_color):

        super().__init__()

        self.setCheckable(True)
        self.setFixedHeight(88)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)

        self.spark = pg.PlotWidget()
        self.spark.setFixedSize(78, 58)
        self.spark.setMouseEnabled(x=False, y=False)
        self.spark.hideAxis("bottom")
        self.spark.hideAxis("left")
        self.spark.setBackground("#202020")

        self.curve = self.spark.plot(
            pen=pg.mkPen(accent_color, width=1.5),
            fillLevel=0,
            brush=pg.mkBrush(accent_color + "33")
        )

        layout.addWidget(self.spark)

        text_layout = QVBoxLayout()
        text_layout.setSpacing(2)

        self.title_lbl = QLabel(title)
        self.title_lbl.setStyleSheet(
            "font-weight: bold; font-size: 13px; "
            "color: #ffffff; background: transparent;"
        )

        self.val_lbl = QLabel("0%")
        self.val_lbl.setStyleSheet(
            "font-size: 12px; color: #dddddd; "
            "background: transparent;"
        )

        self.sub_lbl = QLabel("Initializing...")
        self.sub_lbl.setStyleSheet(
            "font-size: 11px; color: #888888; "
            "background: transparent;"
        )

        text_layout.addWidget(self.title_lbl)
        text_layout.addWidget(self.val_lbl)
        text_layout.addWidget(self.sub_lbl)

        layout.addLayout(text_layout)

        self.setStyleSheet("""
            QPushButton {
                background-color: #202020;
                border: 1px solid #2d2d2d;
                border-radius: 6px;
                text-align: left;
            }

            QPushButton:hover {
                background-color: #2a2a2a;
            }

            QPushButton:checked {
                background-color: #2d2d2d;
                border: 1px solid #555555;
            }
        """)

    def update_card(self, history, primary_text, sub_text):

        self.curve.setData(list(history))
        self.val_lbl.setText(primary_text)
        self.sub_lbl.setText(sub_text)


# ============================================================
# PERFORMANCE DETAIL PAGE
# ============================================================

class PerformancePage(QWidget):

    """Reusable Task Manager detail page."""

    def __init__(
        self,
        title,
        subtitle,
        y_label,
        color,
        stat_keys,
        y_range=None,
        include_log_box=False
    ):

        super().__init__()

        layout = QVBoxLayout(self)

        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # Header
        header = QHBoxLayout()

        self.title_lbl = QLabel(title)
        self.title_lbl.setStyleSheet(
            "font-size: 22px; font-weight: bold; color: #ffffff;"
        )

        self.sub_lbl = QLabel(subtitle)
        self.sub_lbl.setStyleSheet(
            "font-size: 13px; color: #999999;"
        )

        header.addWidget(self.title_lbl)
        header.addStretch()
        header.addWidget(self.sub_lbl)

        layout.addLayout(header)

        # Main graph
        self.plot = pg.PlotWidget()

        self.plot.showGrid(
            x=True,
            y=True,
            alpha=0.25
        )

        self.plot.setMouseEnabled(
            x=False,
            y=False
        )

        self.plot.getAxis("bottom").setStyle(
            showValues=False
        )

        self.plot.setLabel(
            "left",
            y_label
        )

        if y_range:
            self.plot.setYRange(
                y_range[0],
                y_range[1]
            )

        self.curve = self.plot.plot(
            pen=pg.mkPen(color, width=2),
            fillLevel=0,
            brush=pg.mkBrush(color + "33")
        )

        layout.addWidget(
            self.plot,
            stretch=3
        )

        # AI response log
        self.response_box = None

        if include_log_box:

            resp_label = QLabel(
                "Latest AI Response / Tool Execution"
            )

            resp_label.setStyleSheet(
                "font-size: 12px; font-weight: bold; "
                "color: #bbbbbb;"
            )

            layout.addWidget(resp_label)

            self.response_box = QTextEdit()
            self.response_box.setReadOnly(True)
            self.response_box.setFixedHeight(110)

            self.response_box.setPlaceholderText(
                "Waiting for a completed LM Studio model output..."
            )

            self.response_box.setStyleSheet("""
                QTextEdit {
                    background-color: #202020;
                    border: 1px solid #333333;
                    border-radius: 6px;
                    padding: 8px;
                    color: #e0e0e0;
                    font-family: 'Consolas', 'Segoe UI', monospace;
                    font-size: 12px;
                }
            """)

            layout.addWidget(self.response_box)

        # Bottom telemetry grid
        stats_frame = QFrame()

        stats_frame.setStyleSheet(
            "background-color: #202020; "
            "border-radius: 6px; padding: 10px;"
        )

        grid = QGridLayout(stats_frame)

        self.stat_labels = {}

        for idx, key in enumerate(stat_keys):

            row, col = divmod(idx, 3)

            box = QVBoxLayout()

            lbl = QLabel(key)
            lbl.setStyleSheet(
                "color: #888888; font-size: 11px;"
            )

            val = QLabel("—")
            val.setStyleSheet(
                "color: #ffffff; font-size: 15px; "
                "font-weight: bold;"
            )

            box.addWidget(lbl)
            box.addWidget(val)

            grid.addLayout(
                box,
                row,
                col
            )

            self.stat_labels[key] = val

        layout.addWidget(
            stats_frame,
            stretch=1
        )


# ============================================================
# MAIN APPLICATION
# ============================================================

class BionicTaskManager(QMainWindow):

    def __init__(self):

        super().__init__()

        self.setWindowTitle(
            "Bionic AI Performance Viewer"
        )

        self.resize(1040, 660)

        self.setStyleSheet(
            "background-color: #191919; "
            "color: #ffffff; "
            "font-family: 'Segoe UI', sans-serif;"
        )

        self.settings = QSettings('Bionic', 'BionicTaskManager')
        self.gpu_mode = self.settings.value('gpu_mode', 'Mixed')
        self.refresh_ms = int(self.settings.value('refresh_ms', 1000))
        self.ai_monitoring_enabled = self.settings.value('ai_monitoring', True, type=bool)
        self.max_points = 60

        self.buffers = {

            "gpu": deque(
                [0.0] * self.max_points,
                maxlen=self.max_points
            ),

            "ram": deque(
                [0.0] * self.max_points,
                maxlen=self.max_points
            ),

            "cpu": deque(
                [0.0] * self.max_points,
                maxlen=self.max_points
            ),

            "ai": deque(
                [0.0] * self.max_points,
                maxlen=self.max_points
            )

        }

        self.total_requests = 0
        self.reported_errors = set()

        self.colors = {

            "gpu": "#10b981",
            "ram": "#8b5cf6",
            "cpu": "#3b82f6",
            "ai": "#06b6d4"

        }

        self._init_ui()
        self._init_workers()

    # ========================================================
    # UI INITIALIZATION
    # ========================================================

    def _init_ui(self):

        central = QWidget()
        self.setCentralWidget(central)

        root = QHBoxLayout(central)

        root.setContentsMargins(
            14, 14, 14, 14
        )

        root.setSpacing(16)

        # Sidebar
        sidebar_layout = QVBoxLayout()
        sidebar_layout.setSpacing(8)

        self.cards = {

            "gpu": SidebarCard(
                "GPU (Combined)",
                self.colors["gpu"]
            ),

            "ram": SidebarCard(
                "Memory",
                self.colors["ram"]
            ),

            "cpu": SidebarCard(
                "CPU",
                self.colors["cpu"]
            ),

            "ai": SidebarCard(
                "AI Model",
                self.colors["ai"]
            )

        }

        self.page_index_map = {

            "gpu": 0,
            "ram": 1,
            "cpu": 2,
            "ai": 3

        }

        for key, card in self.cards.items():

            card.clicked.connect(
                lambda checked, k=key: self.select_page(k)
            )

            sidebar_layout.addWidget(card)

        sidebar_layout.addStretch()

        # Persistent sidebar footer: settings bottom-left, credits bottom-right.
        footer = QHBoxLayout()
        self.settings_button = QPushButton('⚙ Settings')
        self.settings_button.clicked.connect(self.open_settings)
        self.credits_button = QPushButton('Credits')
        self.credits_button.clicked.connect(self.open_credits)
        for footer_button in (self.settings_button, self.credits_button):
            footer_button.setCursor(Qt.CursorShape.PointingHandCursor)
            footer_button.setStyleSheet(
                'QPushButton { background:#222222; color:#bdbdbd; border:1px solid #383838; '
                'border-radius:5px; padding:8px 10px; } '
                'QPushButton:hover { color:#ffffff; border-color:#10b981; }'
            )
        footer.addWidget(self.settings_button)
        footer.addStretch()
        footer.addWidget(self.credits_button)
        sidebar_layout.addLayout(footer)

        sidebar_widget = QWidget()
        sidebar_widget.setFixedWidth(255)
        sidebar_widget.setLayout(sidebar_layout)

        root.addWidget(sidebar_widget)

        # Right pages
        self.stack = QStackedWidget()

        self.gpu_page = PerformancePage(
            "GPU",
            "Detecting GPUs...",
            "% Utilization",
            self.colors["gpu"],

            [
                "Combined Utilization",
                "Combined VRAM",
                "GPU Count",
                "Avg Temperature",
                "Total Power Draw",
                "Active GPUs"
            ],

            y_range=(0, 100)
        )

        self.ram_page = PerformancePage(
            "Memory",

            f"{psutil.virtual_memory().total / (1024**3):.1f} GB DDR",

            "% Memory Usage",
            self.colors["ram"],

            [
                "In Use",
                "Available",
                "Committed",
                "Cached",
                "Usage Percent",
                "Swap Used"
            ],

            y_range=(0, 100)
        )

        self.cpu_page = PerformancePage(
            "CPU",

            f"{psutil.cpu_count(logical=True)} Logical Processors",

            "% Utilization",
            self.colors["cpu"],

            [
                "Utilization",
                "Base / Current Speed",
                "Physical Cores",
                "Logical Threads",
                "Active Processes",
                "System Uptime"
            ],

            y_range=(0, 100)
        )

        self.ai_page = PerformancePage(
            "AI Model (LM Studio)",
            "Waiting for model...",
            "Tokens / Sec",
            self.colors["ai"],

            [
                "Generation Speed",
                "Time to First Token",
                "Last Output Tokens",
                "Total Completions",
                "Active Model",
                "Stream Status"
            ],

            include_log_box=True
        )

        self.stack.addWidget(self.gpu_page)
        self.stack.addWidget(self.ram_page)
        self.stack.addWidget(self.cpu_page)
        self.stack.addWidget(self.ai_page)

        root.addWidget(
            self.stack,
            stretch=1
        )

        self.select_page("gpu")

    def closeEvent(self, event):
        worker = getattr(self, "lms_worker", None)
        if worker is not None and worker.isRunning():
            worker.request_stop()
            worker.wait(2500)
        event.accept()

    def show_runtime_error(self, title, message, details):
        key = f"{title}:{message}"
        if key in self.reported_errors:
            return
        self.reported_errors.add(key)
        BionicMessageDialog(title, message, details, "error", self).exec()

    def open_settings(self):
        dialog = BionicSettingsDialog(self.settings, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            dialog.save()
            self.gpu_mode = self.settings.value("gpu_mode", "Mixed")
            self.refresh_ms = int(self.settings.value("refresh_ms", 1000))
            self.ai_monitoring_enabled = self.settings.value("ai_monitoring", True, type=bool)
            self.timer.setInterval(self.refresh_ms)
            if self.ai_monitoring_enabled and self.lms_worker is None and HAS_LMS_CLI:
                self.lms_worker = LMSLogWorker()
                self.lms_worker.new_event.connect(self.on_ai_event)
                self.lms_worker.status_update.connect(self.on_ai_status)
                self.lms_worker.start()
            elif not self.ai_monitoring_enabled and self.lms_worker is not None:
                self.lms_worker.request_stop()
                self.lms_worker.wait(2500)
                self.lms_worker = None
                self.on_ai_status("LM Studio monitoring disabled")
            self.poll_system_metrics()

    def open_credits(self):
        CreditsDialog(self).exec()

    # ========================================================
    # PAGE SELECTION
    # ========================================================

    def select_page(self, key):

        for k, card in self.cards.items():
            card.setChecked(k == key)

        self.stack.setCurrentIndex(
            self.page_index_map[key]
        )

    # ========================================================
    # WORKER INITIALIZATION
    # ========================================================

    def _init_workers(self):

        # LM Studio
        if HAS_LMS_CLI and self.ai_monitoring_enabled:

            self.lms_worker = LMSLogWorker()

            self.lms_worker.new_event.connect(
                self.on_ai_event
            )

            self.lms_worker.status_update.connect(
                self.on_ai_status
            )

            self.lms_worker.start()

        else:

            self.lms_worker = None

            self.on_ai_status(
                "LM Studio monitoring disabled" if not self.ai_monitoring_enabled
                else "LM Studio CLI not installed / not in PATH"
            )

        # System monitoring
        self.timer = QTimer()

        self.timer.timeout.connect(
            self.poll_system_metrics
        )

        self.timer.start(self.refresh_ms)

    # ========================================================
    # COMBINED NVIDIA + AMD GPU STATISTICS
    # ========================================================

    def get_combined_gpu_stats(self):

        """Combines statistics across NVIDIA and AMD GPUs."""

        total_util = 0.0
        total_vram_used = 0.0
        total_vram_cap = 0.0

        total_temp = 0.0
        total_power = 0.0

        temp_count = 0
        power_count = 0

        count = 0
        names = []

        # ----------------------------------------------------
        # NVIDIA
        # ----------------------------------------------------

        if HAS_NVML and self.gpu_mode in ('NVIDIA', 'Mixed'):

            try:

                nvidia_count = pynvml.nvmlDeviceGetCount()

                for i in range(nvidia_count):

                    handle = pynvml.nvmlDeviceGetHandleByIndex(i)

                    raw_name = pynvml.nvmlDeviceGetName(handle)

                    name = (
                        raw_name.decode("utf-8")
                        if isinstance(raw_name, bytes)
                        else str(raw_name)
                    )

                    util = pynvml.nvmlDeviceGetUtilizationRates(
                        handle
                    )

                    mem = pynvml.nvmlDeviceGetMemoryInfo(
                        handle
                    )

                    total_util += util.gpu

                    total_vram_used += (
                        mem.used / (1024 ** 3)
                    )

                    total_vram_cap += (
                        mem.total / (1024 ** 3)
                    )

                    # Temperature
                    try:

                        temp = pynvml.nvmlDeviceGetTemperature(
                            handle,
                            pynvml.NVML_TEMPERATURE_GPU
                        )

                        total_temp += temp
                        temp_count += 1

                    except Exception:
                        pass

                    # Power
                    try:

                        power = (
                            pynvml.nvmlDeviceGetPowerUsage(handle)
                            / 1000.0
                        )

                        total_power += power
                        power_count += 1

                    except Exception:
                        pass

                    names.append(
                        name.replace("NVIDIA ", "")
                    )

                    count += 1

            except Exception as e:
                self.show_runtime_error(
                    "NVIDIA monitoring issue",
                    "BionicTaskManager could not read NVIDIA GPU metrics.",
                    repr(e)
                )

        # ----------------------------------------------------
        # AMD
        # ----------------------------------------------------

        if HAS_AMD_SMI and self.gpu_mode in ('AMD', 'Mixed'):

            try:

                amd_gpus = get_amd_gpu_stats()

                for gpu in amd_gpus:

                    total_util += gpu["util"]

                    total_vram_used += gpu["vram_used"]
                    total_vram_cap += gpu["vram_cap"]

                    if gpu["temp"] is not None:

                        total_temp += gpu["temp"]
                        temp_count += 1

                    if gpu["power"] is not None:

                        total_power += gpu["power"]
                        power_count += 1

                    names.append(gpu["name"])

                    count += 1

            except Exception as e:
                self.show_runtime_error(
                    "AMD monitoring issue",
                    "BionicTaskManager could not read AMD GPU metrics.",
                    repr(e)
                )

        # ----------------------------------------------------
        # Combined results
        # ----------------------------------------------------

        avg_util = (
            total_util / count
            if count else 0.0
        )

        avg_temp = (
            total_temp / temp_count
            if temp_count else None
        )

        return {

            "count": count,

            "util": avg_util,

            "vram_used": total_vram_used,
            "vram_cap": total_vram_cap,

            "temp": (
                f"{avg_temp:.0f}°C"
                if avg_temp is not None
                else "N/A"
            ),

            "power": (
                f"{total_power:.0f} W"
                if power_count
                else "N/A"
            ),

            "names": (
                ", ".join(dict.fromkeys(names))
                if names
                else "No supported GPU detected"
            )

        }

    # ========================================================
    # SYSTEM METRICS
    # ========================================================

    def poll_system_metrics(self):

        # ----------------------------------------------------
        # 1. GPU
        # ----------------------------------------------------

        gpu = self.get_combined_gpu_stats()

        self.buffers["gpu"].append(
            gpu["util"]
        )

        vram_str = (

            f"{gpu['vram_used']:.1f}/"
            f"{gpu['vram_cap']:.1f} GB"

            if gpu["vram_cap"] > 0
            else "N/A"

        )

        self.cards["gpu"].update_card(

            self.buffers["gpu"],

            f"{gpu['util']:.0f}% ({vram_str})",

            f"{gpu['count']} GPU(s) Combined"

        )

        self.gpu_page.sub_lbl.setText(
            gpu["names"]
        )

        self.gpu_page.curve.setData(
            list(self.buffers["gpu"])
        )

        self.gpu_page.stat_labels[
            "Combined Utilization"
        ].setText(
            f"{gpu['util']:.1f}%"
        )

        self.gpu_page.stat_labels[
            "Combined VRAM"
        ].setText(vram_str)

        self.gpu_page.stat_labels[
            "GPU Count"
        ].setText(
            str(gpu["count"])
        )

        self.gpu_page.stat_labels[
            "Avg Temperature"
        ].setText(
            gpu["temp"]
        )

        self.gpu_page.stat_labels[
            "Total Power Draw"
        ].setText(
            gpu["power"]
        )

        self.gpu_page.stat_labels[
            "Active GPUs"
        ].setText(
            gpu["names"]
        )

        # ----------------------------------------------------
        # 2. RAM
        # ----------------------------------------------------

        mem = psutil.virtual_memory()
        swap = psutil.swap_memory()

        used_gb = mem.used / (1024 ** 3)
        avail_gb = mem.available / (1024 ** 3)
        tot_gb = mem.total / (1024 ** 3)

        cached_gb = (
            getattr(mem, "cached", 0) / (1024 ** 3)
        )

        self.buffers["ram"].append(
            mem.percent
        )

        self.cards["ram"].update_card(

            self.buffers["ram"],

            f"{used_gb:.1f}/{tot_gb:.1f} GB "
            f"({mem.percent:.0f}%)",

            "System Memory"

        )

        self.ram_page.curve.setData(
            list(self.buffers["ram"])
        )

        self.ram_page.stat_labels[
            "In Use"
        ].setText(
            f"{used_gb:.1f} GB"
        )

        self.ram_page.stat_labels[
            "Available"
        ].setText(
            f"{avail_gb:.1f} GB"
        )

        self.ram_page.stat_labels[
            "Committed"
        ].setText(
            f"{(mem.used + swap.used) / (1024**3):.1f} GB"
        )

        self.ram_page.stat_labels[
            "Cached"
        ].setText(
            f"{cached_gb:.1f} GB"
            if cached_gb > 0
            else "N/A"
        )

        self.ram_page.stat_labels[
            "Usage Percent"
        ].setText(
            f"{mem.percent:.1f}%"
        )

        self.ram_page.stat_labels[
            "Swap Used"
        ].setText(
            f"{swap.used / (1024**3):.1f} GB"
        )

        # ----------------------------------------------------
        # 3. CPU
        # ----------------------------------------------------

        cpu_pct = psutil.cpu_percent()

        freq = psutil.cpu_freq()

        freq_str = (
            f"{freq.current / 1000:.2f} GHz"
            if freq else "N/A"
        )

        self.buffers["cpu"].append(
            cpu_pct
        )

        self.cards["cpu"].update_card(

            self.buffers["cpu"],

            f"{cpu_pct:.0f}%  {freq_str}",

            f"{psutil.cpu_count()} Threads"

        )

        self.cpu_page.curve.setData(
            list(self.buffers["cpu"])
        )

        self.cpu_page.stat_labels[
            "Utilization"
        ].setText(
            f"{cpu_pct:.1f}%"
        )

        self.cpu_page.stat_labels[
            "Base / Current Speed"
        ].setText(
            freq_str
        )

        self.cpu_page.stat_labels[
            "Physical Cores"
        ].setText(
            str(psutil.cpu_count(logical=False))
        )

        self.cpu_page.stat_labels[
            "Logical Threads"
        ].setText(
            str(psutil.cpu_count(logical=True))
        )

        self.cpu_page.stat_labels[
            "Active Processes"
        ].setText(
            str(len(psutil.pids()))
        )

        uptime_sec = int(
            time.time() - psutil.boot_time()
        )

        hrs, rem = divmod(
            uptime_sec,
            3600
        )

        mins, _ = divmod(
            rem,
            60
        )

        self.cpu_page.stat_labels[
            "System Uptime"
        ].setText(
            f"{hrs}h {mins}m"
        )

    # ========================================================
    # AI STATUS
    # ========================================================

    def on_ai_status(self, status):

        self.ai_page.stat_labels[
            "Stream Status"
        ].setText(status)

        self.cards["ai"].sub_lbl.setText(
            status
        )

    # ========================================================
    # AI EVENTS
    # ========================================================

    def on_ai_event(self, event):

        self.total_requests += 1

        tps = event["tps"]

        self.buffers["ai"].append(
            tps
        )

        self.cards["ai"].update_card(

            self.buffers["ai"],

            f"{tps:.1f} tok/s",

            event["model"][:24]

        )

        self.ai_page.sub_lbl.setText(
            event["model"]
        )

        self.ai_page.curve.setData(
            list(self.buffers["ai"])
        )

        self.ai_page.stat_labels[
            "Generation Speed"
        ].setText(
            f"{tps:.2f} tok/s"
        )

        self.ai_page.stat_labels[
            "Time to First Token"
        ].setText(
            f"{event['ttft']:.2f} s"
        )

        self.ai_page.stat_labels[
            "Last Output Tokens"
        ].setText(
            str(event["tokens"])
        )

        self.ai_page.stat_labels[
            "Total Completions"
        ].setText(
            str(self.total_requests)
        )

        self.ai_page.stat_labels[
            "Active Model"
        ].setText(
            event["model"]
        )

        self.ai_page.stat_labels[
            "Stream Status"
        ].setText(
            "Output received"
        )

        if event["is_tool"]:

            self.ai_page.response_box.setStyleSheet(
                self.ai_page.response_box.styleSheet().replace(
                    "color: #e0e0e0;",
                    "color: #10b981; font-weight: bold;"
                )
            )

        else:

            self.ai_page.response_box.setStyleSheet(
                self.ai_page.response_box.styleSheet().replace(
                    "color: #10b981; font-weight: bold;",
                    "color: #e0e0e0;"
                )
            )

        self.ai_page.response_box.setPlainText(
            event["response"]
        )


# ============================================================
# APPLICATION ENTRY POINT
# ============================================================

def bionic_exception_hook(exc_type, exc_value, exc_traceback):
    """Show unexpected application errors in the themed dialog."""
    import traceback
    details = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    try:
        BionicMessageDialog(
            "BionicTaskManager encountered an error",
            "An unexpected error occurred. The application may not behave correctly.",
            details,
            "error"
        ).exec()
    except Exception:
        sys.__excepthook__(exc_type, exc_value, exc_traceback)


if __name__ == "__main__":

    app = QApplication(sys.argv)
    app.setApplicationName("BionicTaskManager")
    sys.excepthook = bionic_exception_hook

    settings = QSettings("Bionic", "BionicTaskManager")
    if settings.value("startup_diagnostics", True, type=bool):
        StartupDiagnosticsDialog().exec()

    try:
        window = BionicTaskManager()
        window.show()
        sys.exit(app.exec())
    except Exception as exc:
        BionicMessageDialog(
            "Startup error",
            "BionicTaskManager could not finish starting.",
            repr(exc),
            "error"
        ).exec()
        raise