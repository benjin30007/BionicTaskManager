> [!NOTE]
> **Open Source Software:** This project is completely open source under the MIT License. You are free to inspect, modify, fork, and distribute the source code as you wish.

# Bionic AI Performance Viewer

A native, Windows Task Manager-style performance dashboard built with **PyQt6** and **pyqtgraph** for monitoring local and hosted **LM Studio Bionic** inference alongside real-time system hardware metrics.

## Features

* **4 Dedicated Performance Pages** with live scrolling charts and sidebar sparklines:
  * **GPU (Combined Multi-GPU):** Automatically detects all installed NVIDIA GPUs via NVML, averaging compute utilization and summing VRAM usage/capacity into a unified view.
  * **Memory (RAM):** Tracks live RAM utilization percentage, in-use/available memory, committed memory, and swap usage.
  * **CPU:** Monitors overall processor utilization, clock speed, core/thread counts, active processes, and system uptime.
  * **AI Model (LM Studio Bionic):** Streams real-time inference telemetry (`tokens/sec`, time to first token, token counts, and active model name) directly from `lms log stream`.
* **Smart Tool-Call Formatting:** Automatically detects structured JSON `tool_calls` and `<tool_call>` XML blocks in model output, displaying clean summaries (e.g., `AI used tool: GetGameTree`) instead of raw tool payloads.
* **Standalone Executable Support:** Ready to bundle into a single `.exe` file with PyInstaller.

---

## Prerequisites

1. **Python 3.10+**
2. **LM Studio Bionic** with the `lms` CLI available in your system `PATH`.
   * *Tip:* If `lms` is not recognized in your terminal, open LM Studio or run `lms bootstrap` to register the CLI globally.
3. **NVIDIA Drivers** (required for GPU/VRAM telemetry via `nvidia-ml-py`).

---

## Installation

1. **Clone the repository:**
   ```bash
   git clone https://github.com
   cd bionic-performance-viewer
   ```

2. **Install the required dependencies:**
   ```bash
   pip install PyQt6 pyqtgraph psutil nvidia-ml-py
   ```

---

## Usage

Run the dashboard directly with Python:

```bash
python bionic_monitor.py
```

Start generating responses or running agents in **LM Studio Bionic**—the **AI Model** page will automatically connect to `lms log stream` and update live metrics and tool calls as completions finish.

---

## Project Structure

```text
bionic-performance-viewer/
├── bionic_monitor.py   # Main PyQt6 GUI, hardware pollers, and LMS log stream worker
└── README.md           # Project documentation
```

---

## Troubleshooting

* **`Error: 'lms' CLI not found in PATH`:** Ensure LM Studio's CLI tools are installed and added to your system environment variables, then restart the app.
* **GPU metrics show `N/A`:** Verify that `nvidia-ml-py` is installed (`pip install nvidia-ml-py`) and that `nvidia-smi` works in your terminal.
* **PyInstaller fails to launch:** Make sure you include `--collect-submodules pyqtgraph` in your build command so all plotting components are bundled properly.

---

## License

MIT License — feel free to modify and distribute.
