# jt-whisper-amd

GPU-Accelerated Real-Time Audio Translation System with PyQt6 Subtitle Overlay

## Overview

This project enables real-time audio transcription and translation using AMD RX 9070 XT GPU acceleration. It captures system audio via VB-Audio Virtual Cable, processes speech through whisper.cpp with Vulkan GPU acceleration, and translates in real-time using local LLMs (Ollama/LM Studio).

### Key Features

- **AMD GPU Acceleration**: whisper.cpp + Vulkan (no ROCm needed)
- **Real-time Processing**: Sub-second latency for transcription + translation
- **PyQt6 Overlay**: Floating bilingual subtitle display with animation
- **Local LLM**: Privacy-first translation via Ollama or LM Studio
- **Export Formats**: SRT/VTT subtitle export with timestamps
- **Discord Integration**: Real-time webhook forwarding

## Hardware Requirements

| Component | Specification |
|-----------|---------------|
| GPU | AMD RX 9070 XT (16GB VRAM, gfx120X) |
| Audio | VB-Audio Virtual Cable |
| OS | Windows 10/11 |

## Prerequisites

### 1. VB-Audio Virtual Cable

Download and install from: https://vb-audio.com/Cable/

After installation:
1. Set "CABLE Output" as your system audio output device
2. This routes system audio to the application

### 2. Python Dependencies

```bash
pip install sounddevice PyQt6 requests numpy
```

Optional (for VRAM monitoring):
```bash
pip install nvidia-ml-py3  # NVIDIA GPUs only
```

### 3. LLM Backend (Choose One)

**Option A: LM Studio (Recommended)**
- Download from: https://lmstudio.ai/
- Load model: `qwen3.5-0.8b@bf16` (or any OpenAI-compatible model)
- Ensure server runs at `http://127.0.0.1:1234`

**Option B: Ollama**
- Install from: https://ollama.ai/
- Start server: `ollama serve`
- Default: `http://localhost:11434`

### 4. whisper.cpp + Vulkan

The application requires:
- `whisper-cli.exe` from `src/whisper.cpp/build/bin/Release/`
- Model: `src/whisper.cpp/models/ggml-large-v3-turbo.bin`

These are pre-built in this repository.

## Quick Start

### Step 1: Configure Audio

1. Install VB-Audio Virtual Cable
2. Set system output to "CABLE Output (VB-Audio)"
3. Ensure "CABLE Input" appears in audio device list

### Step 2: Start LLM Server

**Using LM Studio:**
1. Open LM Studio
2. Download `qwen3.5-0.8b` or similar
3. Click "Start Server" (port 1234)

**Using Ollama:**
```bash
ollama serve
```

### Step 3: Run the Application

```bash
python whisper_translate.py
```

### Step 4: Configure Overlay (Optional)

The overlay appears automatically. Use the system tray:
- **Right-click** → Toggle "滑鼠穿透模式" (Click-through mode)
- **Drag** to reposition
- **Close button** (✕) to exit

## Command-Line Options

```bash
python whisper_translate.py [OPTIONS]

Options:
  --device INDEX           Audio device index (default: auto-detect)
  --model MODEL            Whisper model (default: large-v3-turbo)
  --gpu INDEX              GPU device index (default: 0)
  --llm-host URL           LLM server URL (auto-detect if omitted)
  --llm-model MODEL        LLM model name
  --chunk-duration SEC     Audio chunk duration (default: 1.5s)
  --export-srt PATH        Export to SRT file
  --export-vtt PATH        Export to VTT file
  --discord-webhook URL    Discord webhook URL
  --no-discord-webhook     Disable Discord integration
  --discord-dry-run       Test Discord without sending
```

## Configuration File

Create `config.json` in the project root:

```json
{
  "subtitle_overlay": {
    "opacity": 65,
    "click_through": false,
    "font_preset": "medium",
    "x": 100,
    "y": 500
  },
  "discord_webhook": {
    "enabled": true,
    "url": "https://discord.com/api/webhooks/...",
    "dry_run": false,
    "rate_limit_ms": 200
  },
  "llm": {
    "host": "http://127.0.0.1:1234",
    "model": "qwen3.5-0.8b@bf16"
  }
}
```

## Features

### SRT/VTT Export

Export timestamped subtitles:

```bash
python whisper_translate.py --export-srt output.srt --export-vtt output.vtt
```

SRT format:
```
1
00:00:00,000 --> 00:00:01,500
原始文字
翻譯文字
```

### Discord Webhook

Forward subtitles to Discord channel:

```bash
python whisper_translate.py --discord-webhook https://discord.com/api/webhooks/...
```

Or via config:
```json
{
  "discord_webhook": {
    "enabled": true,
    "url": "YOUR_WEBHOOK_URL"
  }
}
```

Dry-run mode for testing:
```bash
python whisper_translate.py --discord-dry-run
```

### Overlay Customization

| Option | Values | Description |
|--------|--------|-------------|
| opacity | 0-100 | Background opacity |
| font_preset | small/medium/large | Font size preset |
| click_through | true/false | Mouse passthrough |
| src_font_size | 10-30 | Source text size |
| dst_font_size | 12-36 | Translated text size |

## Performance

### Known Latencies (RX 9070 XT)

| Operation | Typical Latency |
|-----------|-----------------|
| ASR (5s audio) | 0.3-0.6s |
| Translation | 0.3-0.5s |
| End-to-End | < 2s |
| VRAM Usage | < 2GB |

### GPU Acceleration

- **Vulkan**: Cross-vendor GPU API (works on AMD, NVIDIA, Intel)
- **No ROCm needed**: Direct Windows driver support
- Model: `ggml-large-v3-turbo.bin` (optimized for speed)

## Testing

### Run Performance Tests

```bash
python test_performance.py
```

Tests include:
- Environment check
- Whisper latency benchmark (3s, 5s, 10s audio)
- Translation speed
- Translation accuracy
- End-to-end latency
- VRAM monitoring (NVIDIA)
- 5-minute stability test

### Run E2E Benchmark

```bash
# Run for 60 seconds
python benchmark_e2e.py --duration 60

# Run for 10 minutes
python benchmark_e2e.py --duration 600

# Run specific number of chunks
python benchmark_e2e.py --chunks 100
```

Output: `e2e_benchmark_YYYYMMDD_HHMMSS.csv` with columns:
- timestamp, chunk_duration, asr_latency, trl_latency, total_latency, error

## Troubleshooting

### Audio Device Not Found

1. Install VB-Audio Virtual Cable
2. Restart computer (may require second restart)
3. Check devices: `python -c "import sounddevice; print(sd.query_devices())"`

### Whisper-cli Not Found

Ensure `whisper-cli.exe` exists at:
```
D:/Local Audio Translation/src/whisper.cpp/build/bin/Release/whisper-cli.exe
```

### LLM Connection Failed

1. Check LM Studio/Ollama is running
2. Verify port: `curl http://127.0.0.1:1234/v1/models`
3. Try `--llm-host` to override auto-detection

### GPU Not Used

- Verify Vulkan SDK installed
- Run with `-dev 0` flag (default)
- Check `test_performance.py` output for GPU detection

### High Latency

- Use whisper-server mode (faster than subprocess)
- Reduce chunk duration
- Use smaller LLM model
- Ensure GPU driver updated

## Architecture

```
┌─────────────────┐     ┌─────────────────┐     ┌─────────────────┐
│  VB-Audio Cable │────▶│  sounddevice    │────▶│  whisper.cpp    │
│  (System Audio) │     │  (Capture)      │     │  (Vulkan ASR)   │
└─────────────────┘     └─────────────────┘     └────────┬────────┘
                                                         │
                                                         ▼
┌─────────────────┐     ┌─────────────────┐     ┌─────────────────┐
│  PyQt6 Overlay  │◀────│  Translation    │◀────│  LM Studio/     │
│  (Display)      │     │  (LLM)          │     │  Ollama         │
└─────────────────┘     └─────────────────┘     └─────────────────┘
```

## License

This project is for personal use. Components have separate licenses:
- whisper.cpp: MIT
- PyQt6: GPLv3
- LM Studio: Proprietary

## References

- whisper.cpp: https://github.com/ggerganov/whisper.cpp
- VB-Audio: https://vb-audio.com/Cable/
- LM Studio: https://lmstudio.ai/
- jt-live-whisper: Original PyQt6 overlay source