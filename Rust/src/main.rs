
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use eframe::egui::{self, Color32, RichText, Vec2};
use egui_plot::{Line, Plot, PlotPoints};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::VecDeque,
    io::{BufRead, BufReader},
    process::{Child, Command, Stdio},
    sync::{mpsc, Arc, Mutex},
    thread,
    time::{Duration, Instant},
};
use sysinfo::System;

const BG: Color32 = Color32::from_rgb(25, 25, 25);
const PANEL: Color32 = Color32::from_rgb(32, 32, 32);
const MUTED: Color32 = Color32::from_rgb(145, 145, 145);
const GREEN: Color32 = Color32::from_rgb(16, 185, 129);
const PURPLE: Color32 = Color32::from_rgb(139, 92, 246);
const BLUE: Color32 = Color32::from_rgb(59, 130, 246);
const CYAN: Color32 = Color32::from_rgb(6, 182, 212);

// ==========================================
// SETTINGS
// ==========================================

#[derive(Clone, Serialize, Deserialize)]
#[serde(default)]
struct Settings {
    gpu_mode: String,
    refresh_ms: u64,
    startup_diagnostics: bool,
    ai_monitoring: bool,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            gpu_mode: "Mixed".into(),
            refresh_ms: 1000,
            startup_diagnostics: true,
            ai_monitoring: true,
        }
    }
}

impl Settings {
    fn path() -> std::path::PathBuf {
        dirs::config_dir()
            .unwrap_or_else(std::env::temp_dir)
            .join("Bionic")
            .join("settings.json")
    }

    fn load() -> Self {
        std::fs::read_to_string(Self::path())
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default()
    }

    fn save(&self) {
        let path = Self::path();

        if let Some(parent) = path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }

        if let Ok(json) = serde_json::to_string_pretty(self) {
            let _ = std::fs::write(path, json);
        }
    }
}

// ==========================================
// DATA STRUCTURES
// ==========================================

#[derive(Clone, Default)]
struct GpuStats {
    count: usize,
    util: f64,
    vram_used: f64,
    vram_total: f64,
    temp: Option<f64>,
    power: Option<f64>,
    names: String,
}

#[derive(Clone, Default)]
struct AiEvent {
    model: String,
    tps: f64,
    ttft: f64,
    tokens: u64,
    response: String,
    is_tool: bool,
}

enum WorkerMessage {
    Event(AiEvent),
    Status(String),
}

// ==========================================
// PROCESS UTILITIES
// ==========================================

fn hidden_command(program: &str) -> Command {
    let mut command = Command::new(program);

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000);
    }

    command
}

fn find_executable(name: &str) -> Option<String> {
    let path = std::env::var_os("PATH")?;

    for dir in std::env::split_paths(&path) {
        let candidate = dir.join(name);

        if candidate.is_file() {
            return Some(candidate.to_string_lossy().to_string());
        }

        #[cfg(windows)]
        {
            let exe = dir.join(format!("{name}.exe"));

            if exe.is_file() {
                return Some(exe.to_string_lossy().to_string());
            }
        }
    }

    None
}

fn run_json(program: &str, args: &[&str]) -> Option<Value> {
    let output = hidden_command(program)
        .args(args)
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .ok()?;

    if !output.status.success() {
        return None;
    }

    serde_json::from_slice(&output.stdout).ok()
}

// ==========================================
// JSON PARSING
// ==========================================

fn norm(s: &str) -> String {
    s.chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .flat_map(char::to_lowercase)
        .collect()
}

fn numeric(v: &Value) -> Option<f64> {
    v.as_f64().or_else(|| {
        v.as_str().and_then(|s| {
            let start = s.find(|c: char| {
                c.is_ascii_digit() || c == '-' || c == '.'
            })?;

            let tail = &s[start..];

            let end = tail
                .find(|c: char| {
                    !(c.is_ascii_digit() || c == '.' || c == '-')
                })
                .unwrap_or(tail.len());

            tail[..end].parse().ok()
        })
    })
}

fn find_metric(v: &Value, aliases: &[&str]) -> Option<f64> {
    match v {
        Value::Object(map) => {
            for (key, value) in map {
                if aliases.iter().any(|a| norm(a) == norm(key)) {
                    if let Some(n) = numeric(value) {
                        return Some(n);
                    }

                    if let Some(obj) = value.as_object() {
                        for key in ["value", "current", "used", "total"] {
                            if let Some(n) = obj.get(key).and_then(numeric) {
                                return Some(n);
                            }
                        }
                    }
                }
            }

            map.values().find_map(|x| find_metric(x, aliases))
        }

        Value::Array(array) => {
            array.iter().find_map(|x| find_metric(x, aliases))
        }

        _ => None,
    }
}

fn find_text(v: &Value, aliases: &[&str]) -> Option<String> {
    match v {
        Value::Object(map) => {
            for (key, value) in map {
                if aliases.iter().any(|a| norm(a) == norm(key)) {
                    if let Some(s) = value.as_str() {
                        if !s.trim().is_empty() {
                            return Some(s.trim().to_string());
                        }
                    }
                }

                if let Some(found) = find_text(value, aliases) {
                    return Some(found);
                }
            }

            None
        }

        Value::Array(array) => {
            array.iter().find_map(|x| find_text(x, aliases))
        }

        _ => None,
    }
}

// ==========================================
// AMD GPU MONITORING
// ==========================================

fn amd_stats() -> Vec<GpuStats> {
    let Some(path) = find_executable("amd-smi") else {
        return vec![];
    };

    let Some(data) = run_json(&path, &["metric", "--json"]) else {
        return vec![];
    };

    let mut entries: Vec<&Value> = Vec::new();

    if let Some(array) = data.as_array() {
        entries = array.iter().collect();
    } else if let Some(object) = data.as_object() {
        for (key, value) in object {
            if ["gpu", "gpus", "gpumetrics"].contains(&norm(key).as_str()) {
                if let Some(array) = value.as_array() {
                    entries = array.iter().collect();
                    break;
                }
            }
        }

        if entries.is_empty() {
            for value in object.values() {
                if let Some(array) = value.as_array() {
                    if array.iter().any(Value::is_object) {
                        entries = array.iter().collect();
                        break;
                    }
                }
            }
        }

        if entries.is_empty() {
            entries.push(&data);
        }
    }

    entries
        .into_iter()
        .enumerate()
        .filter_map(|(i, entry)| {
            let util = find_metric(
                entry,
                &[
                    "gpu_usage",
                    "gpu_util",
                    "gpu_utilization",
                    "gfx_activity",
                    "gfx_usage",
                    "usage",
                ],
            )?;

            let mut used = find_metric(
                entry,
                &[
                    "vram_used",
                    "memory_used",
                    "used_vram",
                    "vram_used_bytes",
                ],
            )
            .unwrap_or(0.0);

            let mut total = find_metric(
                entry,
                &[
                    "vram_total",
                    "memory_total",
                    "total_vram",
                    "vram_total_bytes",
                ],
            )
            .unwrap_or(0.0);

            if used >= 1024.0_f64.powi(3) {
                used /= 1024.0_f64.powi(3);
            } else if used >= 1024.0 {
                used /= 1024.0;
            }

            if total >= 1024.0_f64.powi(3) {
                total /= 1024.0_f64.powi(3);
            } else if total >= 1024.0 {
                total /= 1024.0;
            }

            Some(GpuStats {
                count: 1,
                util,
                vram_used: used,
                vram_total: total,
                temp: find_metric(
                    entry,
                    &[
                        "temperature",
                        "gpu_temperature",
                        "temperature_edge",
                        "edge",
                        "hotspot",
                    ],
                ),
                power: find_metric(
                    entry,
                    &[
                        "power",
                        "socket_power",
                        "average_power",
                        "average_socket_power",
                        "power_usage",
                    ],
                ),
                names: find_text(
                    entry,
                    &["product_name", "market_name", "gpu_name", "name"],
                )
                .unwrap_or(format!("AMD GPU {i}")),
            })
        })
        .collect()
}

// ==========================================
// NVIDIA GPU MONITORING
// ==========================================

fn nvidia_stats() -> Vec<GpuStats> {
    let Some(path) = find_executable("nvidia-smi") else {
        return vec![];
    };

    let output = hidden_command(&path)
        .args([
            "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
            "--format=csv,noheader,nounits",
        ])
        .output()
        .ok();

    let Some(output) = output else {
        return vec![];
    };

    if !output.status.success() {
        return vec![];
    }

    String::from_utf8_lossy(&output.stdout)
        .lines()
        .filter_map(|line| {
            let parts: Vec<&str> =
                line.split(',').map(str::trim).collect();

            if parts.len() < 6 {
                return None;
            }

            let parse = |i: usize| parts[i].parse::<f64>().ok();

            Some(GpuStats {
                count: 1,
                names: parts[0].to_string(),
                util: parse(1).unwrap_or(0.0),
                vram_used: parse(2).unwrap_or(0.0) / 1024.0,
                vram_total: parse(3).unwrap_or(0.0) / 1024.0,
                temp: parse(4),
                power: parse(5),
            })
        })
        .collect()
}

// ==========================================
// COMBINED GPU MONITORING
// ==========================================

fn combined_gpu(mode: &str) -> GpuStats {
    let mut all = Vec::new();

    if mode == "NVIDIA" || mode == "Mixed" {
        all.extend(nvidia_stats());
    }

    if mode == "AMD" || mode == "Mixed" {
        all.extend(amd_stats());
    }

    if all.is_empty() {
        return GpuStats {
            names: "No supported GPU detected".into(),
            ..Default::default()
        };
    }

    let count = all.len();

    let util =
        all.iter().map(|g| g.util).sum::<f64>() / count as f64;

    let temps: Vec<f64> =
        all.iter().filter_map(|g| g.temp).collect();

    let powers: Vec<f64> =
        all.iter().filter_map(|g| g.power).collect();

    GpuStats {
        count,
        util,
        vram_used: all.iter().map(|g| g.vram_used).sum(),
        vram_total: all.iter().map(|g| g.vram_total).sum(),

        temp: if temps.is_empty() {
            None
        } else {
            Some(temps.iter().sum::<f64>() / temps.len() as f64)
        },

        power: if powers.is_empty() {
            None
        } else {
            Some(powers.iter().sum())
        },

        names: all
            .iter()
            .map(|g| g.names.clone())
            .collect::<Vec<_>>()
            .join(", "),
    }
}

// ==========================================
// LM STUDIO MONITORING
// ==========================================

fn nested_get<'a>(v: &'a Value, keys: &[&str]) -> Option<&'a Value> {
    if let Some(object) = v.as_object() {
        for key in keys {
            if let Some(value) = object.get(*key) {
                return Some(value);
            }
        }

        for value in object.values() {
            if let Some(found) = nested_get(value, keys) {
                return Some(found);
            }
        }
    }

    if let Some(array) = v.as_array() {
        for value in array {
            if let Some(found) = nested_get(value, keys) {
                return Some(found);
            }
        }
    }

    None
}

fn extract_tools(data: &Value, raw: &str) -> Vec<String> {
    let mut names = Vec::new();

    if let Some(array) =
        nested_get(data, &["tool_calls"]).and_then(Value::as_array)
    {
        for tool in array {
            if let Some(name) = tool
                .pointer("/function/name")
                .or_else(|| tool.get("name"))
                .and_then(Value::as_str)
            {
                names.push(name.to_string());
            }
        }
    }

    if names.is_empty() {
        let mut rest = raw;

        while let Some(i) = rest.find("<tool_call>") {
            rest = &rest[i + 11..];

            if let Some(end) = rest.find("</tool_call>") {
                let chunk = &rest[..end];

                if let Ok(value) = serde_json::from_str::<Value>(chunk) {
                    if let Some(name) =
                        value.get("name").and_then(Value::as_str)
                    {
                        names.push(name.into());
                    }
                }

                rest = &rest[end + 12..];
            } else {
                break;
            }
        }
    }

    names
}

fn parse_ai_event(envelope: Value) -> Option<AiEvent> {
    let payload = envelope.get("data").unwrap_or(&envelope);

    let raw_value = payload
        .get("output")
        .or_else(|| payload.get("content"))
        .or_else(|| payload.get("text"));

    let raw = match raw_value {
        Some(Value::String(s)) => s.clone(),

        Some(value) => value
            .get("content")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),

        None => String::new(),
    };

    let stats = payload
        .get("stats")
        .or_else(|| envelope.get("stats"))
        .unwrap_or(payload);

    let tps = find_metric(
        stats,
        &[
            "tokensPerSecond",
            "tokens_per_second",
            "tokPerSec",
            "generationSpeed",
        ],
    )
    .unwrap_or(0.0);

    let ttft = find_metric(
        stats,
        &[
            "timeToFirstTokenSec",
            "time_to_first_token_sec",
            "ttft",
            "timeToFirstToken",
        ],
    )
    .unwrap_or(0.0);

    let tokens = find_metric(
        stats,
        &[
            "predictedTokensCount",
            "predicted_tokens_count",
            "outputTokens",
            "completionTokens",
        ],
    )
    .unwrap_or(0.0) as u64;

    let tools = extract_tools(payload, &raw);

    if raw.is_empty() && tools.is_empty() && tps == 0.0 && tokens == 0 {
        return None;
    }

    let response = if !tools.is_empty() {
        tools
            .iter()
            .map(|t| format!("AI used tool: {t}"))
            .collect::<Vec<_>>()
            .join("\n")
    } else if raw.trim().is_empty() {
        "(No text output)".into()
    } else {
        raw.trim().into()
    };

    Some(AiEvent {
        model: find_text(payload, &["modelIdentifier", "model"])
            .or_else(|| find_text(stats, &["model"]))
            .unwrap_or("Active Model".into()),

        tps,
        ttft,
        tokens,
        response,
        is_tool: !tools.is_empty(),
    })
}

// ==========================================
// APPLICATION
// ==========================================

struct BionicApp {
    settings: Settings,
    page: usize,

    system: System,
    last_poll: Instant,

    histories: [VecDeque<f64>; 4],
    gpu: GpuStats,

    ai_rx: mpsc::Receiver<WorkerMessage>,
    ai_tx: mpsc::Sender<WorkerMessage>,

    child: Arc<Mutex<Option<Child>>>,

    ai_status: String,
    ai: AiEvent,
    completions: u64,

    show_settings: bool,
    show_credits: bool,
    show_diagnostics: bool,
    show_error: Option<(String, String, String)>,

    startup_checked: bool,
}

impl BionicApp {
    fn new(cc: &eframe::CreationContext<'_>) -> Self {
        let settings = Settings::load();
        let (tx, rx) = mpsc::channel();
        let child = Arc::new(Mutex::new(None));

        let mut app = Self {
            settings,
            page: 0,

            system: System::new_all(),
            last_poll: Instant::now() - Duration::from_secs(2),

            histories: std::array::from_fn(|_| {
                VecDeque::from(vec![0.0; 60])
            }),

            gpu: GpuStats::default(),

            ai_rx: rx,
            ai_tx: tx,
            child,

            ai_status: "Starting listener...".into(),
            ai: AiEvent::default(),
            completions: 0,

            show_settings: false,
            show_credits: false,
            show_diagnostics: false,
            show_error: None,

            startup_checked: false,
        };

        let mut style = (*cc.egui_ctx.style()).clone();

        style.visuals.dark_mode = true;
        style.visuals.window_fill = BG;
        style.visuals.panel_fill = BG;
        style.visuals.widgets.inactive.bg_fill = PANEL;

        style.visuals.widgets.hovered.bg_fill =
            Color32::from_rgb(48, 48, 48);

        cc.egui_ctx.set_style(style);

        if app.settings.ai_monitoring {
            app.start_ai_worker();
        } else {
            app.ai_status = "LM Studio monitoring disabled".into();
        }

        app
    }

    // ======================================
    // AI WORKER
    // ======================================

    fn start_ai_worker(&mut self) {
        let Some(lms) = find_executable("lms") else {
            self.ai_status =
                "LM Studio CLI not installed / not in PATH".into();
            return;
        };

        self.ai_status =
            "Listener started — waiting for model output".into();

        let tx = self.ai_tx.clone();
        let child_slot = self.child.clone();

        thread::spawn(move || {
            let mut cmd = hidden_command(&lms);

            cmd.args([
                "log",
                "stream",
                "--source",
                "model",
                "--filter",
                "output",
                "--stats",
                "--json",
            ])
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

            match cmd.spawn() {
                Ok(mut child) => {
                    let stdout = child.stdout.take();
                    let stderr = child.stderr.take();

                    if let Ok(mut slot) = child_slot.lock() {
                        *slot = Some(child);
                    }

                    if let Some(err) = stderr {
                        thread::spawn(move || {
                            let mut reader = BufReader::new(err);
                            let mut line = String::new();

                            while reader
                                .read_line(&mut line)
                                .unwrap_or(0)
                                > 0
                            {
                                line.clear();
                            }
                        });
                    }

                    if let Some(out) = stdout {
                        let reader = BufReader::new(out);

                        for line in reader.lines() {
                            let Ok(line) = line else {
                                break;
                            };

                            if let Ok(value) =
                                serde_json::from_str::<Value>(&line)
                            {
                                if let Some(event) = parse_ai_event(value) {
                                    let _ = tx.send(
                                        WorkerMessage::Event(event),
                                    );

                                    let _ = tx.send(
                                        WorkerMessage::Status(
                                            "Output received".into(),
                                        ),
                                    );
                                }
                            }
                        }
                    }

                    if let Ok(mut slot) = child_slot.lock() {
                        if let Some(mut child) = slot.take() {
                            let _ = child.kill();
                            let _ = child.wait();
                        }
                    }

                    let _ = tx.send(WorkerMessage::Status(
                        "LM Studio log stream stopped".into(),
                    ));
                }

                Err(e) => {
                    let _ = tx.send(WorkerMessage::Status(
                        format!("Could not start LM Studio: {e}"),
                    ));
                }
            }
        });
    }

    fn stop_ai(&mut self) {
        if let Ok(mut slot) = self.child.lock() {
            if let Some(child) = slot.as_mut() {
                let _ = child.kill();
            }
        }
    }

    // ======================================
    // SYSTEM MONITORING
    // ======================================

    fn poll_system(&mut self) {
        self.system.refresh_cpu();
        self.system.refresh_memory();
        self.system.refresh_processes();

        let gpu = combined_gpu(&self.settings.gpu_mode);

        self.push(0, gpu.util);
        self.gpu = gpu;

        let used =
            self.system.used_memory() as f64 / 1_073_741_824.0;

        let total =
            self.system.total_memory() as f64 / 1_073_741_824.0;

        let mem_pct = if total > 0.0 {
            used / total * 100.0
        } else {
            0.0
        };

        self.push(1, mem_pct);

        let cpu = self.system.global_cpu_info().cpu_usage() as f64;

        self.push(2, cpu);

        self.last_poll = Instant::now();
    }

    fn push(&mut self, index: usize, value: f64) {
        let history = &mut self.histories[index];

        history.push_back(value);

        while history.len() > 60 {
            history.pop_front();
        }
    }

    fn drain_ai(&mut self) {
        while let Ok(message) = self.ai_rx.try_recv() {
            match message {
                WorkerMessage::Event(event) => {
                    self.completions += 1;
                    self.push(3, event.tps);
                    self.ai = event;
                }

                WorkerMessage::Status(status) => {
                    self.ai_status = status;
                }
            }
        }
    }

    // ======================================
    // UI COMPONENTS
    // ======================================

    fn card(
        &mut self,
        ui: &mut egui::Ui,
        index: usize,
        title: &str,
        value: &str,
        sub: &str,
        color: Color32,
    ) {
        let selected = self.page == index;

        let card_width = ui.available_width();
        let card_height = 80.0;

        // Reserve exactly the same dimensions for every card.
        let (rect, _) = ui.allocate_exact_size(
            Vec2::new(card_width, card_height),
            egui::Sense::hover(),
        );

        let fill = if selected {
            Color32::from_rgb(45, 45, 45)
        } else {
            PANEL
        };

        let stroke = if selected {
            color
        } else {
            Color32::from_rgb(48, 48, 48)
        };

        // Draw the card background.
        ui.painter().rect(
            rect,
            egui::Rounding::same(6.0),
            fill,
            egui::Stroke::new(1.0_f32, stroke),
        );

        // Content area inside the card.
        let content_rect = rect.shrink(10.0);

        ui.allocate_ui_at_rect(content_rect, |ui| {
            ui.set_min_height(content_rect.height());

            ui.horizontal_centered(|ui| {
                // Fixed-size graph area.
                let points: PlotPoints = self.histories[index]
                    .iter()
                    .enumerate()
                    .map(|(i, v)| [i as f64, *v])
                    .collect();

                Plot::new(format!("spark{index}"))
                    .height(48.0)
                    .width(75.0)
                    .show_axes(false)
                    .show_grid(false)
                    .allow_zoom(false)
                    .allow_drag(false)
                    .allow_scroll(false)
                    .show(ui, |plot_ui| {
                        plot_ui.line(
                            Line::new(points)
                                .color(color)
                                .width(1.5_f32),
                        );
                    });

                // Text area takes up the remaining space.
                ui.vertical(|ui| {
                    ui.label(
                        RichText::new(title)
                            .strong()
                            .color(Color32::WHITE),
                    );

                    ui.label(
                        RichText::new(value)
                            .color(Color32::from_rgb(220, 220, 220)),
                    );

                    ui.label(
                        RichText::new(sub)
                            .size(11.0)
                            .color(MUTED),
                    );
                });
            });
        });

        // Make the entire card clickable.
        let response = ui.interact(
            rect,
            ui.id().with(("sidebar_card", index)),
            egui::Sense::click(),
        );

        if response.clicked() {
            self.page = index;
        }

        if response.hovered() {
            ui.ctx().set_cursor_icon(egui::CursorIcon::PointingHand);
        }
    }

    fn metric(
        ui: &mut egui::Ui,
        label: &str,
        value: impl ToString,
    ) {
        ui.vertical(|ui| {
            ui.label(
                RichText::new(label)
                    .size(11.0)
                    .color(MUTED),
            );

            ui.label(
                RichText::new(value.to_string())
                    .size(15.0)
                    .strong()
                    .color(Color32::WHITE),
            );
        });
    }

    fn metrics_panel(
        ui: &mut egui::Ui,
        id: &str,
        metrics: &[(&str, String)],
    ) {
        egui::Frame::none()
            .fill(PANEL)
            .rounding(egui::Rounding::same(6.0))
            .inner_margin(14.0)
            .show(ui, |ui| {
                let width = ui.available_width();
                ui.set_min_width(width);
                ui.set_max_width(width);

                ui.push_id(id, |ui| {
                    for (row_index, chunk) in
                        metrics.chunks(3).enumerate()
                    {
                        if row_index > 0 {
                            ui.add_space(14.0);
                        }

                        ui.columns(3, |columns| {
                            for (i, (label, value)) in
                                chunk.iter().enumerate()
                            {
                                Self::metric(
                                    &mut columns[i],
                                    label,
                                    value,
                                );
                            }
                        });
                    }
                });
            });
    }

    fn graph(
        &self,
        ui: &mut egui::Ui,
        index: usize,
        color: Color32,
        label: &str,
    ) {
        let points: PlotPoints = self.histories[index]
            .iter()
            .enumerate()
            .map(|(i, v)| [i as f64, *v])
            .collect();

        let graph_height = (ui.available_height() * 0.48)
            .clamp(180.0, 420.0);

        Plot::new(format!("main{index}"))
            .height(graph_height)
            .allow_zoom(false)
            .allow_drag(false)
            .show_grid(true)
            .include_y(0.0)
            .include_y(100.0)
            .y_axis_label(label)
            .show(ui, |plot_ui| {
                plot_ui.line(
                    Line::new(points)
                        .color(color)
                        .width(2.0_f32),
                );
            });
    }

    // ======================================
    // DIAGNOSTICS
    // ======================================

    fn diagnostics(&self) -> String {
        let lms = find_executable("lms")
            .unwrap_or_else(|| "Not found in PATH".into());

        let amd = find_executable("amd-smi")
            .unwrap_or_else(|| "Not found in PATH".into());

        let nv = find_executable("nvidia-smi")
            .unwrap_or_else(|| "Not found in PATH".into());

        format!(
            "LM Studio CLI: {lms}\n\
             NVIDIA SMI: {nv}\n\
             AMD SMI: {amd}\n\
             CPU threads: {}\n\
             Total memory: {:.1} GB",
            self.system.cpus().len(),
            self.system.total_memory() as f64 / 1_073_741_824.0
        )
    }
}

// ==========================================
// APPLICATION CLEANUP
// ==========================================

impl Drop for BionicApp {
    fn drop(&mut self) {
        self.stop_ai();
        self.settings.save();
    }
}

// ==========================================
// MAIN UI
// ==========================================

impl eframe::App for BionicApp {
    fn update(
        &mut self,
        ctx: &egui::Context,
        _frame: &mut eframe::Frame,
    ) {
        self.drain_ai();

        if self.last_poll.elapsed()
            >= Duration::from_millis(self.settings.refresh_ms)
        {
            self.poll_system();
        }

        if !self.startup_checked {
            self.startup_checked = true;

            if self.settings.startup_diagnostics {
                self.show_diagnostics = true;
            }
        }

        // ==================================
        // SIDEBAR
        // ==================================

        egui::SidePanel::left("sidebar")
            .exact_width(255.0)
            .frame(
                egui::Frame::none()
                    .fill(BG)
                    .inner_margin(12.0),
            )
            .show(ctx, |ui| {
                ui.add_space(4.0);

                ui.label(
                    RichText::new("BIONIC")
                        .size(21.0)
                        .strong()
                        .color(Color32::WHITE),
                );

                ui.label(
                    RichText::new("AI PERFORMANCE VIEWER")
                        .size(10.0)
                        .color(MUTED),
                );

                ui.add_space(22.0);

                let gpu = self.gpu.clone();

                let used =
                    self.system.used_memory() as f64 / 1_073_741_824.0;

                let total =
                    self.system.total_memory() as f64 / 1_073_741_824.0;

                let cpu =
                    self.system.global_cpu_info().cpu_usage();

                self.card(
                    ui,
                    0,
                    "GPU (Combined)",
                    &format!(
                        "{:.0}% ({:.1}/{:.1} GB)",
                        gpu.util,
                        gpu.vram_used,
                        gpu.vram_total
                    ),
                    &format!("{} GPU(s) Combined", gpu.count),
                    GREEN,
                );

                ui.add_space(14.0);

                self.card(
                    ui,
                    1,
                    "Memory",
                    &format!("{used:.1}/{total:.1} GB"),
                    "System Memory",
                    PURPLE,
                );

                ui.add_space(14.0);

                self.card(
                    ui,
                    2,
                    "CPU",
                    &format!("{cpu:.0}%"),
                    &format!("{} Threads", self.system.cpus().len()),
                    BLUE,
                );

                ui.add_space(14.0);

                self.card(
                    ui,
                    3,
                    "AI Model",
                    &format!("{:.1} tok/s", self.ai.tps),
                    &self.ai.model.clone(),
                    CYAN,
                );

                ui.with_layout(
                    egui::Layout::bottom_up(egui::Align::LEFT),
                    |ui| {
                        ui.horizontal(|ui| {
                            if ui.button("Credits").clicked() {
                                self.show_credits = true;
                            }

                            ui.with_layout(
                                egui::Layout::right_to_left(
                                    egui::Align::Center,
                                ),
                                |ui| {
                                    if ui.button("⚙ Settings").clicked() {
                                        self.show_settings = true;
                                    }
                                },
                            );
                        });
                    },
                );
            });

        // ==================================
        // MAIN CONTENT
        // ==================================

        egui::CentralPanel::default()
            .frame(
                egui::Frame::none()
                    .fill(BG)
                    .inner_margin(egui::Margin::same(18.0)),
            )
            .show(ctx, |ui| {
                match self.page {
                    // GPU PAGE
                    0 => {
                        let gpu = self.gpu.clone();

                        ui.horizontal(|ui| {
                            ui.heading("GPU");

                            ui.with_layout(
                                egui::Layout::right_to_left(
                                    egui::Align::Center,
                                ),
                                |ui| {
                                    ui.label(
                                        RichText::new(&gpu.names)
                                            .color(MUTED),
                                    );
                                },
                            );
                        });

                        self.graph(ui, 0, GREEN, "% Utilization");

                        ui.add_space(10.0);

                        egui::Frame::none()
                            .fill(PANEL)
                            .rounding(egui::Rounding::same(6.0))
                            .inner_margin(14.0)
                            .show(ui, |ui| {
                                let width = ui.available_width();
                                ui.set_min_width(width);
                                ui.set_max_width(width);

                                ui.columns(3, |columns| {
                                    Self::metric(
                                        &mut columns[0],
                                        "Combined Utilization",
                                        format!("{:.1}%", gpu.util),
                                    );

                                    Self::metric(
                                        &mut columns[1],
                                        "Combined VRAM",
                                        format!(
                                            "{:.1}/{:.1} GB",
                                            gpu.vram_used,
                                            gpu.vram_total
                                        ),
                                    );

                                    Self::metric(
                                        &mut columns[2],
                                        "GPU Count",
                                        gpu.count,
                                    );
                                });

                                ui.add_space(14.0);

                                ui.columns(2, |columns| {
                                    Self::metric(
                                        &mut columns[0],
                                        "Avg Temperature",
                                        gpu.temp
                                            .map(|x| format!("{x:.0}°C"))
                                            .unwrap_or("N/A".into()),
                                    );

                                    Self::metric(
                                        &mut columns[1],
                                        "Total Power Draw",
                                        gpu.power
                                            .map(|x| format!("{x:.0} W"))
                                            .unwrap_or("N/A".into()),
                                    );
                                });

                                ui.add_space(14.0);

                                Self::metric(
                                    ui,
                                    "Active GPUs",
                                    gpu.names,
                                );
                            });
                    }

                    // MEMORY PAGE
                    1 => {
                        let used =
                            self.system.used_memory() as f64
                                / 1_073_741_824.0;

                        let total =
                            self.system.total_memory() as f64
                                / 1_073_741_824.0;

                        let available =
                            self.system.available_memory() as f64
                                / 1_073_741_824.0;

                        let percent = if total > 0.0 {
                            used / total * 100.0
                        } else {
                            0.0
                        };

                        ui.heading("Memory");

                        ui.label(
                            RichText::new(format!(
                                "{total:.1} GB System Memory"
                            ))
                            .color(MUTED),
                        );

                        self.graph(ui, 1, PURPLE, "% Memory Usage");

                        ui.add_space(10.0);

                        Self::metrics_panel(
                            ui,
                            "ram_metrics",
                            &[
                                ("In Use", format!("{used:.1} GB")),
                                ("Available", format!("{available:.1} GB")),
                                (
                                    "Committed",
                                    format!(
                                        "{:.1} GB",
                                        used
                                            + self.system.used_swap() as f64
                                                / 1_073_741_824.0
                                    ),
                                ),
                                ("Cached", "N/A".into()),
                                ("Usage Percent", format!("{percent:.1}%")),
                                (
                                    "Swap Used",
                                    format!(
                                        "{:.1} GB",
                                        self.system.used_swap() as f64
                                            / 1_073_741_824.0
                                    ),
                                ),
                            ],
                        );
                    }

                    // CPU PAGE
                    2 => {
                        let cpu =
                            self.system.global_cpu_info().cpu_usage();

                        let frequency = self
                            .system
                            .cpus()
                            .first()
                            .map(|c| {
                                format!(
                                    "{:.2} GHz",
                                    c.frequency() as f64 / 1000.0
                                )
                            })
                            .unwrap_or("N/A".into());

                        let uptime = System::uptime();

                        ui.heading("CPU");

                        ui.label(
                            RichText::new(format!(
                                "{} Logical Processors",
                                self.system.cpus().len()
                            ))
                            .color(MUTED),
                        );

                        self.graph(ui, 2, BLUE, "% Utilization");

                        ui.add_space(10.0);

                        Self::metrics_panel(
                            ui,
                            "cpu_metrics",
                            &[
                                ("Utilization", format!("{cpu:.1}%")),
                                ("Base / Current Speed", frequency),
                                (
                                    "Physical Cores",
                                    self.system
                                        .physical_core_count()
                                        .unwrap_or(0)
                                        .to_string(),
                                ),
                                (
                                    "Logical Threads",
                                    self.system.cpus().len().to_string(),
                                ),
                                (
                                    "Active Processes",
                                    self.system.processes().len().to_string(),
                                ),
                                (
                                    "System Uptime",
                                    format!(
                                        "{}h {}m",
                                        uptime / 3600,
                                        (uptime % 3600) / 60
                                    ),
                                ),
                            ],
                        );
                    }

                    // AI MODEL PAGE
                    _ => {
                        ui.horizontal(|ui| {
                            ui.heading("AI Model (LM Studio Bionic)");

                            ui.with_layout(
                                egui::Layout::right_to_left(
                                    egui::Align::Center,
                                ),
                                |ui| {
                                    ui.label(
                                        RichText::new(&self.ai.model)
                                            .color(MUTED),
                                    );
                                },
                            );
                        });

                        self.graph(ui, 3, CYAN, "Tokens / Sec");

                        ui.add_space(6.0);

                        ui.label(
                            RichText::new(
                                "Latest AI Response / Tool Execution",
                            )
                            .strong()
                            .color(Color32::from_rgb(190, 190, 190)),
                        );

                        egui::Frame::none()
                            .fill(PANEL)
                            .rounding(egui::Rounding::same(6.0))
                            .inner_margin(10.0)
                            .show(ui, |ui| {
                                ui.set_min_height(88.0);

                                let response_text =
                                    if self.ai.response.is_empty() {
                                        "Waiting for LM Studio output..."
                                    } else {
                                        &self.ai.response
                                    };

                                ui.label(
                                    RichText::new(response_text)
                                        .color(if self.ai.is_tool {
                                            GREEN
                                        } else {
                                            Color32::from_rgb(225, 225, 225)
                                        }),
                                );
                            });

                        ui.add_space(10.0);

                        Self::metrics_panel(
                            ui,
                            "ai_metrics",
                            &[
                                (
                                    "Generation Speed",
                                    format!("{:.2} tok/s", self.ai.tps),
                                ),
                                (
                                    "Time to First Token",
                                    format!("{:.2} s", self.ai.ttft),
                                ),
                                (
                                    "Last Output Tokens",
                                    self.ai.tokens.to_string(),
                                ),
                                (
                                    "Total Completions",
                                    self.completions.to_string(),
                                ),
                                (
                                    "Active Model",
                                    self.ai.model.clone(),
                                ),
                                (
                                    "Stream Status",
                                    self.ai_status.clone(),
                                ),
                            ],
                        );
                    }
                }
            });

        // ==================================
        // SETTINGS WINDOW
        // ==================================

        if self.show_settings {
            let mut open = true;
            let mut apply = false;

            let was_ai = self.settings.ai_monitoring;

            egui::Window::new("BionicTaskManager — Settings")
                .open(&mut open)
                .collapsible(false)
                .resizable(false)
                .show(ctx, |ui| {
                    ui.heading("Settings");
                    ui.add_space(8.0);

                    ui.label("GPU monitoring mode");

                    egui::ComboBox::from_id_source("gpu_mode")
                        .selected_text(&self.settings.gpu_mode)
                        .show_ui(ui, |ui| {
                            for mode in ["NVIDIA", "AMD", "Mixed"] {
                                ui.selectable_value(
                                    &mut self.settings.gpu_mode,
                                    mode.into(),
                                    mode,
                                );
                            }
                        });

                    ui.add_space(8.0);

                    ui.label("Monitoring refresh interval");

                    ui.add(
                        egui::Slider::new(
                            &mut self.settings.refresh_ms,
                            500..=10000,
                        )
                        .step_by(500.0)
                        .suffix(" ms"),
                    );

                    ui.checkbox(
                        &mut self.settings.startup_diagnostics,
                        "Show startup diagnostics when the app launches",
                    );

                    ui.checkbox(
                        &mut self.settings.ai_monitoring,
                        "Enable LM Studio monitoring",
                    );

                    ui.add_space(8.0);

                    if ui.button("Apply").clicked() {
                        apply = true;
                    }
                });

            self.show_settings = open;

            if apply {
                self.settings.save();

                self.last_poll =
                    Instant::now() - Duration::from_secs(2);

                if was_ai && !self.settings.ai_monitoring {
                    self.stop_ai();

                    self.ai_status =
                        "LM Studio monitoring disabled".into();
                } else if !was_ai && self.settings.ai_monitoring {
                    self.start_ai_worker();
                }
            }
        }

        // ==================================
        // STARTUP DIAGNOSTICS WINDOW
        // ==================================

        if self.show_diagnostics {
            let mut open = true;
            let mut close_clicked = false;

            egui::Window::new("BionicTaskManager — Startup Check")
                .open(&mut open)
                .collapsible(false)
                .resizable(false)
                .show(ctx, |ui| {
                    ui.heading("System diagnostics");

                    ui.label(
                        RichText::new(
                            "Checking monitoring components available on this PC.",
                        )
                        .color(MUTED),
                    );

                    ui.add_space(8.0);

                    ui.label(self.diagnostics());

                    ui.add_space(8.0);

                    ui.label(
                        RichText::new(
                            "Missing optional tools disable only their related monitoring features.",
                        )
                        .color(MUTED),
                    );

                    if ui.button("OK").clicked() {
                        close_clicked = true;
                    }
                });

            if close_clicked {
                open = false;
            }

            self.show_diagnostics = open;
        }

        // ==================================
        // CREDITS WINDOW
        // ==================================

        if self.show_credits {
            let mut open = true;

            egui::Window::new("BionicTaskManager — Credits")
                .open(&mut open)
                .collapsible(false)
                .resizable(false)
                .show(ctx, |ui| {
                    ui.heading("Credits");

                    ui.label(
                        "BionicTaskManager\n\n\
                         Application design and integration: Project developer\n\n\
                         Built with:\n\
                         • Rust — application core\n\
                         • egui — desktop interface and graphs\n\
                         • sysinfo — CPU and memory statistics\n\
                         • NVIDIA SMI — NVIDIA telemetry\n\
                         • AMD SMI — AMD telemetry (when installed)\n\
                         • LM Studio CLI — local model output monitoring",
                    );
                });

            self.show_credits = open;
        }

        // ==================================
        // ERROR WINDOW
        // ==================================

        if let Some((title, msg, details)) = self.show_error.clone() {
            let mut open = true;
            let mut close_clicked = false;

            egui::Window::new(title)
                .open(&mut open)
                .collapsible(false)
                .show(ctx, |ui| {
                    ui.label(msg);
                    ui.separator();
                    ui.label(details);

                    if ui.button("Close").clicked() {
                        close_clicked = true;
                    }
                });

            if close_clicked {
                open = false;
            }

            if !open {
                self.show_error = None;
            }
        }

        ctx.request_repaint_after(Duration::from_millis(100));
    }
}

// ==========================================
// ENTRY POINT
// ==========================================

fn main() -> eframe::Result<()> {
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size(Vec2::new(1040.0, 660.0))
            .with_min_inner_size(Vec2::new(800.0, 540.0))
            .with_title("Bionic AI Performance Viewer"),

        ..Default::default()
    };

    eframe::run_native(
        "Bionic AI Performance Viewer",
        options,
        Box::new(|cc| Box::new(BionicApp::new(cc))),
    )
}