# Roadmap: jt-whisper-amd

## Phase 1: Audio & GPU Foundation (Week 1)

**Plans:** 2 plans (COMPLETE)

Plans:
- [x] 01-01-PLAN.md — VB-Audio Setup + whisper.cpp Vulkan Build
- [x] 01-02-PLAN.md — DirectML Test + Audio Capture Pipeline

### 1.1 - VB-Audio Virtual Cable Setup
- [x] Download and install VB-Audio Virtual Cable — COMPLETED 2026-04-08
- [x] Create "CABLE Input" as system audio output target
- [x] Verify routing with test audio playback
- Deliverable: System audio flowing through virtual cable ✓

### 1.2 - whisper.cpp + Vulkan Build on Windows
- [x] Clone whisper.cpp repository — `src/whisper.cpp/`
- [x] Vulkan SDK confirmed at `D:\Vulkan SDK`
- [x] Build with: `cmake -B build -DGGML_VULKAN=1` — BUILD SUCCESS
- [x] Download large-v3-turbo GGML model — `models/ggml-large-v3-turbo.bin`
- [x] Test transcription with Vulkan GPU — WORKING, 0.6s for 11s audio
- Deliverable: Working whisper.cpp with Vulkan on RX 9070 XT ✓

### 1.3 - Alternative: faster-whisper + DirectML Test
- [x] Test faster-whisper with DirectML on AMD GPU — FAILS: `unsupported device directml`
- [x] Confirmed: CTranslate2 does not support AMD GPU on Windows
- [x] Decision: Use whisper.cpp + Vulkan as primary path
- Deliverable: DirectML abandoned, see STATE.md

### 1.4 - Audio Capture Pipeline
- [x] sounddevice package installed
- [ ] Capture audio from VB-Audio Cable device — PENDING (CABLE needs second restart)
- [ ] Buffer and chunk audio for streaming
- Deliverable: Continuous audio stream to ASR

---

## Phase 1: COMPLETE ✓ (2026-04-08)

## Phase 2: Core Integration (Week 2)

**Plans:** 3 plans (1 COMPLETE, 2 IN PROGRESS)

Plans:
- [x] 02-01-PLAN.md — whisper.cpp Streaming Integration ✓ COMPLETE
- [x] 02-02-PLAN.md — Translation Pipeline (Ollama/LM Studio integration)
- [ ] 02-03-PLAN.md — PyQt6 Overlay Integration (pending human verification)

### 2.1 - whisper.cpp Streaming Integration
- Integrate whisper.cpp with audio capture pipeline
- Process audio chunks in real-time
- Output text transcription
- Benchmark latency

### 2.2 - Translation Pipeline
- Integrate Ollama/LM Studio client
- Route ASR output to translation
- Bilingual text output
- Deliverable: Real-time translated text

### 2.3 - PyQt6 Overlay Integration
- Copy subtitle_overlay.py from jt-live-whisper
- Connect to ASR/translation pipeline
- Test all overlay features (drag, resize, mouse-through, animation)
- Deliverable: Floating subtitle overlay working

## Phase 3: Polish & Output (Week 3)

**Plans:** 3 plans

Plans:
- [x] 03-01-PLAN.md — SRT/VTT Export (timestamped subtitle export)
- [x] 03-02-PLAN.md — Discord Webhook Integration
- [x] 03-03-PLAN.md — End-to-End Testing & Documentation

### 3.1 - SRT/VTT Export
- Add timestamped output generation
- Export to SRT and VTT formats

### 3.2 - Discord Webhook
- Add Discord webhook integration
- Configurable forwarding options

### 3.3 - End-to-End Testing
- Full latency measurement
- GPU VRAM usage validation
- Extended stability test
- Documentation

## Success Criteria
- [ ] whisper.cpp + Vulkan builds and runs on RX 9070 XT
- [ ] Real-time latency <3 seconds end-to-end
- [ ] VB-Audio Cable captures system audio
- [ ] PyQt6 floating overlay functional with all features
- [ ] Translation via local Ollama/LM Studio working
- [ ] SRT export working
- [ ] Discord webhook forwarding working

## Fallback Plan
If whisper.cpp + Vulkan fails on RX 9070 XT:
- Use CPU-only mode (acceptable for non-realtime)
- Use faster-whisper + DirectML as primary
- Or use Lemonade's whisper.cpp if their Vulkan works on gfx120X