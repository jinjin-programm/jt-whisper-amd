# jt-whisper-amd Quick Reference

## CLI Flags

| Flag | Example | Description |
|------|---------|-------------|
| `--device` | `--device 2` | Audio device index |
| `--model` | `--model large-v3-turbo` | Whisper model size |
| `--gpu` | `--gpu 0` | GPU device index |
| `--llm-host` | `--llm-host http://127.0.0.1:1234` | LLM server URL |
| `--llm-model` | `--llm-model qwen3.5-0.8b@bf16` | LLM model name |
| `--chunk-duration` | `--chunk-duration 1.5` | Audio chunk seconds |
| `--export-srt` | `--export-srt output.srt` | Export to SRT |
| `--export-vtt` | `--export-vtt output.vtt` | Export to VTT |
| `--discord-webhook` | `--discord-webhook https://...` | Discord webhook URL |
| `--no-discord-webhook` | flag | Disable Discord |
| `--discord-dry-run` | flag | Test Discord (no send) |

## Config File (config.json)

```json
{
  "subtitle_overlay": {
    "opacity": 65,        // 0-100
    "click_through": false,
    "font_preset": "medium",  // small/medium/large
    "x": 100,             // saved position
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

## Keyboard Shortcuts

| Action | How |
|--------|-----|
| Move overlay | Drag with mouse |
| Toggle click-through | Right-click → 滑鼠穿透模式 |
| Exit | Click ✕ button or tray menu |

## Troubleshooting

| Problem | Solution |
|---------|----------|
| No audio device | Install VB-Audio, restart PC |
| whisper-cli not found | Check path in error, rebuild if needed |
| LLM connection failed | Ensure LM Studio/Ollama running on port |
| High latency | Use smaller LLM model, enable whisper-server |
| GPU not used | Verify Vulkan drivers, check `test_performance.py` |

## Performance Targets

| Metric | Target |
|--------|--------|
| ASR latency (5s audio) | < 0.5s |
| Translation latency | < 0.5s |
| End-to-end latency | < 3s |
| VRAM usage | < 2GB |
| Stability | 0 errors in 5min |

## Run Commands

```bash
# Basic run
python whisper_translate.py

# With custom audio device
python whisper_translate.py --device 2

# Export subtitles
python whisper_translate.py --export-srt output.srt

# Test Discord (dry-run)
python whisper_translate.py --discord-dry-run

# Run performance tests
python test_performance.py

# Run 60-second benchmark
python benchmark_e2e.py --duration 60
```

## File Locations

| File | Path |
|------|------|
| whisper-cli.exe | `src/whisper.cpp/build/bin/Release/whisper-cli.exe` |
| Model | `src/whisper.cpp/models/ggml-large-v3-turbo.bin` |
| Config | `config.json` (project root) |
| Log | `test_results.log` |

## Links

- [Full Documentation](README.md)
- [whisper.cpp](https://github.com/ggerganov/whisper.cpp)
- [VB-Audio](https://vb-audio.com/Cable/)
- [LM Studio](https://lmstudio.ai/)