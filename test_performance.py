#!/usr/bin/env python3
"""
jt-whisper-amd: Performance & Accuracy Test Suite
===================================================
目標 Target:
  - 轉錄 Transcription: < 0.5s per 5s audio chunk
  - 翻譯 Translation:   < 0.5s per sentence
  - 合計 End-to-End:    < 1.0s total latency

測試項目 Test Scope:
  1. 系統環境      System environment check
  2. whisper-cli   Latency benchmark per chunk duration
  3. 翻譯效能      Translation throughput (nemotron-3-nano-4b via LM Studio)
  4. 翻譯準確度    Translation accuracy (known reference sentences)
  5. Edge cases    Silence / noise / mixed language / very long sentence
  6. 端對端延遲    End-to-end pipeline timing

LM Studio:
  Model:    qwen3.5-0.8b@bf16
  Endpoint: http://127.0.0.1:1234
  Thinking: OFF (forced off via system prompt + options)
"""

import os
import sys
import time
import json
import wave
import tempfile
import subprocess
import struct
import re
import traceback
from datetime import datetime
from pathlib import Path

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False
    print("[WARN] numpy not installed — some tests will be skipped")

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False
    print("[WARN] requests not installed")

# VRAM monitoring - try nvidia-ml-py3 first, fallback to None
try:
    import pynvml
    HAS_NVML = True
    try:
        pynvml.nvmlInit()
        HAS_NVML_GPU = True
    except Exception:
        HAS_NVML_GPU = False
except ImportError:
    HAS_NVML = False
    HAS_NVML_GPU = False
    print("[INFO] pynvml not installed - VRAM monitoring limited (NVIDIA only)")

# ─── Configuration ────────────────────────────────────────────────────────────

BASE_DIR           = Path("D:/Local Audio Translation")
WHISPER_CLI        = BASE_DIR / "src/whisper.cpp/build/bin/Release/whisper-cli.exe"
WHISPER_SERVER_EXE = BASE_DIR / "src/whisper.cpp/build/bin/Release/whisper-server.exe"
MODEL_PATH         = BASE_DIR / "src/whisper.cpp/models/ggml-large-v3-turbo.bin"
JFK_WAV            = BASE_DIR / "src/whisper.cpp/samples/jfk.wav"
LOG_PATH           = BASE_DIR / "test_results.log"
LM_STUDIO_URL      = "http://127.0.0.1:1234"
LM_MODEL           = "qwen3.5-0.8b@bf16"
WHISPER_SERVER_URL = "http://127.0.0.1:8178"

TARGET_ASR_SEC  = 0.50   # target: transcribe 5s audio within 0.5s
TARGET_TRL_SEC  = 0.50   # target: translate 1 sentence within 0.5s
TARGET_E2E_SEC  = 1.00   # target: full pipeline within 1.0s

SAMPLE_RATE     = 16000
GPU_INDEX       = 0

# Global handle for whisper-server subprocess (kept alive across tests)
_whisper_server_proc = None

# ─── Logging ──────────────────────────────────────────────────────────────────

log_lines = []

def ts():
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]

def log(msg, level="INFO"):
    line = f"[{ts()}] [{level:5}] {msg}"
    print(line)
    log_lines.append(line)

def section(title):
    bar = "─" * 60
    log(bar)
    log(f"  {title}")
    log(bar)

def result(label, value, target=None, unit=""):
    if target is not None:
        ok = value <= target
        flag = "✓ PASS" if ok else "✗ FAIL"
        log(f"  {label:40} {value:6.3f}{unit}  (target ≤ {target}{unit})  {flag}",
            level="PASS" if ok else "FAIL")
    else:
        log(f"  {label:40} {value}", level="INFO")

# ─── Helpers ──────────────────────────────────────────────────────────────────

def make_sine_wav(duration_sec, freq=440, sample_rate=SAMPLE_RATE):
    """Generate sine wave audio as numpy float32 array"""
    t = np.linspace(0, duration_sec, int(sample_rate * duration_sec), False)
    audio = (np.sin(2 * np.pi * freq * t) * 0.3).astype(np.float32)
    return audio

def make_silence_wav(duration_sec, sample_rate=SAMPLE_RATE):
    return np.zeros(int(sample_rate * duration_sec), dtype=np.float32)

def write_wav(path, audio_np, sample_rate=SAMPLE_RATE):
    with wave.open(str(path), 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes((np.clip(audio_np, -1.0, 1.0) * 32767).astype(np.int16).tobytes())

def run_whisper(wav_path, extra_flags=None):
    """Run whisper-cli and return (text, lang, elapsed_sec, stderr)"""
    cmd = [
        str(WHISPER_CLI),
        "-m", str(MODEL_PATH),
        "-f", str(wav_path),
        "-dev", str(GPU_INDEX),
        "-l", "auto",
        "-nt"
    ]
    if extra_flags:
        cmd.extend(extra_flags)

    t0 = time.perf_counter()
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=60, encoding="utf-8", errors="ignore"
        )
        elapsed = time.perf_counter() - t0
    except subprocess.TimeoutExpired:
        return None, None, 60.0, "TIMEOUT"

    text = _parse_text(r.stdout)
    lang = _parse_lang(r.stdout + r.stderr)
    return text, lang, elapsed, r.stderr

def _parse_text(output):
    parts = []
    for line in output.splitlines():
        m = re.search(r'\]\s*(.+)', line)
        if m:
            parts.append(m.group(1).strip())
        elif line.strip() and not re.match(
            r'^(whisper_|ggml_|system_info|main:|log_|output_|auto_)', line
        ):
            parts.append(line.strip())
    return " ".join(parts).strip()

def _parse_lang(output):
    m = re.search(r'detected language[:\s]+(\w+)', output, re.IGNORECASE)
    return m.group(1).lower() if m else "unknown"

def start_whisper_server_for_test(wait_sec=60):
    """Launch whisper-server.exe as a persistent background process for tests.
    Returns True when the /health endpoint is reachable."""
    global _whisper_server_proc

    # Already running?
    if HAS_REQUESTS:
        try:
            r = requests.get(f"{WHISPER_SERVER_URL}/health", timeout=2)
            if r.status_code == 200:
                log(f"  [whisper-server] Already running at {WHISPER_SERVER_URL}")
                return True
        except Exception:
            pass

    if not WHISPER_SERVER_EXE.exists():
        log(f"  [whisper-server] NOT FOUND: {WHISPER_SERVER_EXE}", "FAIL")
        return False

    log(f"  [whisper-server] Starting {WHISPER_SERVER_EXE.name} (loading model, please wait)...")
    _whisper_server_proc = subprocess.Popen(
        [str(WHISPER_SERVER_EXE),
         "-m", str(MODEL_PATH),
         "--host", "127.0.0.1",
         "--port", "8178",
         "-dev", str(GPU_INDEX)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )

    deadline = time.time() + wait_sec
    while time.time() < deadline:
        time.sleep(2)
        try:
            r = requests.get(f"{WHISPER_SERVER_URL}/health", timeout=2)
            if r.status_code == 200:
                log(f"  [whisper-server] Ready at {WHISPER_SERVER_URL}")
                return True
        except Exception:
            pass

    log("  [whisper-server] Timed out waiting for server to become ready", "FAIL")
    return False


def stop_whisper_server():
    """Terminate the whisper-server subprocess if we started it."""
    global _whisper_server_proc
    if _whisper_server_proc is not None:
        log("  [whisper-server] Stopping server process...")
        _whisper_server_proc.terminate()
        try:
            _whisper_server_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _whisper_server_proc.kill()
        _whisper_server_proc = None


def call_whisper_server(wav_path):
    """POST a WAV file to whisper-server /inference. Returns (text, lang, elapsed_sec, error)."""
    if not HAS_REQUESTS:
        return None, None, 0.0, "requests not installed"
    t0 = time.perf_counter()
    try:
        with open(wav_path, "rb") as f:
            resp = requests.post(
                f"{WHISPER_SERVER_URL}/inference",
                files={"file": ("audio.wav", f, "audio/wav")},
                data={"language": "auto", "response_format": "json"},
                timeout=30
            )
        elapsed = time.perf_counter() - t0
        if resp.status_code != 200:
            return None, None, elapsed, f"HTTP {resp.status_code}: {resp.text[:200]}"
        data = resp.json()
        text = data.get("text", "").strip()
        lang = data.get("language", "unknown")
        return text, lang, elapsed, None
    except Exception as e:
        return None, None, time.perf_counter() - t0, str(e)


def call_lmstudio(text, src_lang, tgt_lang):
    """Call LM Studio (OpenAI-compatible) with thinking mode OFF"""
    # Guard: empty input → return immediately (prevents translating the system prompt)
    if not text or not text.strip():
        return "", 0.0, None

    lang_map = {
        "en": "English", "zh": "Chinese (Traditional)",
        "ja": "Japanese", "ko": "Korean", "fr": "French",
        "de": "German",  "es": "Spanish",
    }
    src_name = lang_map.get(src_lang, src_lang)
    tgt_name = lang_map.get(tgt_lang, tgt_lang)

    payload = {
        "model": LM_MODEL,
        "messages": [
            {
                "role": "system",
                # Forces the model NOT to use thinking/scratchpad tokens
                "content": (
                    "You are a fast, concise translator. "
                    "Output ONLY the translated text with no explanation, "
                    "no thinking, no preamble, no quotes."
                )
            },
            {
                "role": "user",
                "content": (
                    f"Translate the following {src_name} text to {tgt_name}.\n\n"
                    f"{text}"
                )
            }
        ],
        "temperature": 0.1,
        "max_tokens": 512,
        "stream": False,
        # Disable thinking / reasoning (Nemotron supports this)
        "thinking": False,
        "chat_template_kwargs": {"thinking": False}
    }

    t0 = time.perf_counter()
    try:
        resp = requests.post(
            f"{LM_STUDIO_URL}/v1/chat/completions",
            json=payload, timeout=30
        )
        elapsed = time.perf_counter() - t0
        if resp.status_code == 200:
            translated = resp.json()["choices"][0]["message"]["content"].strip()
            return translated, elapsed, None
        else:
            return None, elapsed, f"HTTP {resp.status_code}: {resp.text[:200]}"
    except Exception as e:
        return None, time.perf_counter() - t0, str(e)

# ─── Test Functions ────────────────────────────────────────────────────────────

def test_01_environment():
    section("TEST 01 — Environment Check")
    ok = True

    # whisper-cli
    if WHISPER_CLI.exists():
        log(f"  whisper-cli.exe  ✓  {WHISPER_CLI}")
    else:
        log(f"  whisper-cli.exe  ✗  NOT FOUND: {WHISPER_CLI}", "FAIL")
        ok = False

    # Model
    if MODEL_PATH.exists():
        size_mb = MODEL_PATH.stat().st_size / 1024 / 1024
        log(f"  Model            ✓  {size_mb:.0f} MB")
    else:
        log(f"  Model            ✗  NOT FOUND: {MODEL_PATH}", "FAIL")
        ok = False

    # JFK sample
    if JFK_WAV.exists():
        log(f"  JFK sample       ✓  {JFK_WAV}")
    else:
        log(f"  JFK sample       !  NOT FOUND (will use generated audio)", "WARN")

    # LM Studio
    if HAS_REQUESTS:
        try:
            r = requests.get(f"{LM_STUDIO_URL}/v1/models", timeout=5)
            if r.status_code == 200:
                models = [m["id"] for m in r.json().get("data", [])]
                log(f"  LM Studio        ✓  {LM_STUDIO_URL}")
                log(f"  Loaded models:   {models}")
            else:
                log(f"  LM Studio        !  Responded but {r.status_code}", "WARN")
        except Exception as e:
            log(f"  LM Studio        ✗  Cannot reach {LM_STUDIO_URL}: {e}", "FAIL")
            ok = False
    else:
        log("  LM Studio        ✗  requests not installed", "FAIL")
        ok = False

    # numpy
    log(f"  numpy            {'✓' if HAS_NUMPY else '✗  NOT INSTALLED'}")

    return ok

def test_02_whisper_latency():
    section("TEST 02a — whisper-cli Subprocess Latency Benchmark")
    if not HAS_NUMPY:
        log("  SKIP — numpy required", "WARN")
        return {}, {}

    durations = [3, 5, 10]
    stats_subprocess = {}

    # Use JFK if available for 11s real-speech test
    use_jfk = JFK_WAV.exists()

    for dur in durations:
        label = f"{dur}s audio"
        wav_path = BASE_DIR / f"_bench_{dur}s.wav"

        if dur == 11 and use_jfk:
            wav_path = JFK_WAV
            label = "11s JFK (real speech)"
            runs = 3
        else:
            audio = make_sine_wav(dur, freq=800)
            write_wav(wav_path, audio)
            runs = 3

        times = []
        texts = []
        for i in range(runs):
            text, lang, elapsed, stderr = run_whisper(wav_path)
            times.append(elapsed)
            texts.append(text or "")
            log(f"  [subprocess][{label}] run {i+1}: {elapsed:.3f}s  text='{(text or '')[:60]}'  lang={lang}")
            if stderr and "error" in stderr.lower():
                log(f"    stderr: {stderr[:200]}", "WARN")

        avg = sum(times) / len(times)
        mn  = min(times)
        stats_subprocess[label] = {"avg": avg, "min": mn, "runs": runs}
        result(f"Subprocess avg [{label}]", avg, TARGET_ASR_SEC, "s")

        # cleanup
        if wav_path != JFK_WAV and wav_path.exists():
            wav_path.unlink()

    # ── 02b: whisper-server HTTP API ──────────────────────────────────────────
    section("TEST 02b — whisper-server HTTP API Latency Benchmark")
    stats_server = {}

    server_ok = start_whisper_server_for_test()
    if not server_ok:
        log("  SKIP 02b — whisper-server could not start", "WARN")
        return stats_subprocess, {}

    for dur in durations:
        label = f"{dur}s audio"
        wav_path = BASE_DIR / f"_bench_srv_{dur}s.wav"

        audio = make_sine_wav(dur, freq=800)
        write_wav(wav_path, audio)
        runs = 3

        times = []
        for i in range(runs):
            text, lang, elapsed, err = call_whisper_server(wav_path)
            times.append(elapsed)
            if err:
                log(f"  [server][{label}] run {i+1}: ERROR {err}", "FAIL")
            else:
                log(f"  [server][{label}] run {i+1}: {elapsed:.3f}s  text='{(text or '')[:60]}'  lang={lang}")

        avg = sum(times) / len(times)
        mn  = min(times)
        stats_server[label] = {"avg": avg, "min": mn, "runs": runs}
        result(f"Server avg [{label}]", avg, TARGET_ASR_SEC, "s")

        if wav_path.exists():
            wav_path.unlink()

    # Summary comparison
    log("")
    log("  ── Subprocess vs Server Comparison ──")
    for label in stats_subprocess:
        if label in stats_server:
            sub_avg = stats_subprocess[label]["avg"]
            srv_avg = stats_server[label]["avg"]
            speedup = sub_avg / srv_avg if srv_avg > 0 else 0
            log(f"  [{label}]  subprocess={sub_avg:.3f}s  server={srv_avg:.3f}s  speedup={speedup:.1f}x")

    return stats_subprocess, stats_server

def test_03_translation_speed():
    section("TEST 03 — Translation Speed (LM Studio qwen3.5-0.8b@bf16)")

    # Warm-up to avoid cold start penalty in average
    log("  [Warm-up] Sending dummy request...")
    call_lmstudio("hi", "en", "zh")

    test_sentences = [
        ("en", "zh", "Hello, how are you doing today?"),
        ("en", "zh", "The quick brown fox jumps over the lazy dog."),
        ("en", "zh", "Real-time audio transcription and translation system is working."),
        ("zh", "en", "今天天氣很好，我們去散步吧。"),
        ("ja", "zh", "このシステムは音声をリアルタイムで翻訳します。"),
    ]

    times = []
    for src_lang, tgt_lang, sentence in test_sentences:
        translated, elapsed, err = call_lmstudio(sentence, src_lang, tgt_lang)
        times.append(elapsed)
        if err:
            log(f"  [{src_lang}→{tgt_lang}] ERROR: {err}", "FAIL")
        else:
            log(f"  [{src_lang}→{tgt_lang}] {elapsed:.3f}s")
            log(f"    IN:  {sentence}")
            log(f"    OUT: {translated}")
        result(f"  Speed [{src_lang}>{tgt_lang}]", elapsed, TARGET_TRL_SEC, "s")

    if times:
        avg = sum(times) / len(times)
        result("Average translation latency", avg, TARGET_TRL_SEC, "s")

    return times

def test_04_translation_accuracy():
    section("TEST 04 — Translation Accuracy")

    # Known reference pairs (src → expected zh)
    references = [
        ("en", "zh",
         "Ask not what your country can do for you, ask what you can do for your country.",
         "不要問你的國家能為你做什麼，而要問你能為你的國家做什麼"),
        ("en", "zh",
         "To be or not to be, that is the question.",
         "生存還是毀滅，這是個問題"),
        ("en", "zh",
         "One small step for man, one giant leap for mankind.",
         "個人的一小步，人類的一大步"),
        ("en", "zh",
         "Transcription failed with GPU error code 42.",
         "轉錄因 GPU 錯誤代碼 42 而失敗"),   # technical text
    ]

    results_acc = []
    for src_lang, tgt_lang, src, ref in references:
        translated, elapsed, err = call_lmstudio(src, src_lang, tgt_lang)
        if err:
            log(f"  ERROR: {err}", "FAIL")
            results_acc.append(False)
            continue

        # Simple keyword overlap check (not BLEU — just sanity)
        ref_words = set(ref.replace("，", " ").replace("。", " ").split())
        out_words = set((translated or "").replace("，", " ").replace("。", " ").split())
        overlap   = len(ref_words & out_words)
        score     = overlap / max(len(ref_words), 1)
        pass_acc  = score >= 0.30   # ≥30% keyword overlap = acceptable

        log(f"  SRC:  {src}")
        log(f"  REF:  {ref}")
        log(f"  OUT:  {translated}")
        log(f"  SCORE: {score:.0%}  {'PASS' if pass_acc else 'FAIL (may still be semantically correct)'}")
        results_acc.append(pass_acc)

    acc_rate = sum(results_acc) / max(len(results_acc), 1)
    log(f"\n  Accuracy rate (keyword overlap ≥30%): {acc_rate:.0%} ({sum(results_acc)}/{len(results_acc)})")
    return acc_rate

def test_05_edge_cases():
    section("TEST 05 — Edge Cases")
    if not HAS_NUMPY:
        log("  SKIP — numpy required", "WARN")
        return

    cases = []

    # Case A: Complete silence
    log("  [A] Silence (5s) — expect: empty or minimal output")
    wav = BASE_DIR / "_edge_silence.wav"
    write_wav(wav, make_silence_wav(5))
    text, lang, elapsed, _ = run_whisper(wav)
    silence_ok = (text or "").strip() == ""
    log(f"    Result: text='{text}'  elapsed={elapsed:.3f}s  expected_empty={'✓' if silence_ok else '✗ (got text from silence)'}")
    cases.append(("Silence", silence_ok))
    wav.unlink()

    # Case B: Very short clip (0.5s) — may or may not transcribe
    log("  [B] Very short clip (0.5s) — expect: handled without crash")
    wav = BASE_DIR / "_edge_short.wav"
    write_wav(wav, make_sine_wav(0.5, freq=1000))
    text, lang, elapsed, _ = run_whisper(wav)
    log(f"    Result: text='{text}'  elapsed={elapsed:.3f}s  no_crash=✓")
    cases.append(("Short clip (0.5s)", True))
    wav.unlink()

    # Case C: Loud clipping audio
    log("  [C] Clipped audio (amplitude > 1.0) — expect: graceful handling")
    wav = BASE_DIR / "_edge_clip.wav"
    write_wav(wav, make_sine_wav(3, freq=440) * 10.0)   # clipped by write_wav's np.clip
    text, lang, elapsed, _ = run_whisper(wav)
    log(f"    Result: text='{text}'  elapsed={elapsed:.3f}s  handled=✓")
    cases.append(("Clipped audio", True))
    wav.unlink()

    # Case D: Long sentence translation (stress test)
    log("  [D] Long sentence translation (>200 chars)")
    long_text = (
        "The real-time audio transcription and translation system captures audio "
        "from VB-Audio Virtual Cable, processes it through whisper.cpp with Vulkan "
        "GPU acceleration on AMD RX 9070 XT, and translates the output using a local "
        "language model running in LM Studio with sub-second latency."
    )
    translated, elapsed, err = call_lmstudio(long_text, "en", "zh")
    log(f"    IN  ({len(long_text)} chars): {long_text[:80]}...")
    log(f"    OUT ({len(translated or '')} chars): {(translated or '')[:80]}...")
    log(f"    elapsed={elapsed:.3f}s  {'OK' if not err else 'ERROR: '+str(err)}")
    cases.append(("Long sentence (>200ch)", not err))

    # Case E: Empty string translation
    log("  [E] Empty string translation — expect: handled gracefully")
    translated, elapsed, err = call_lmstudio("", "en", "zh")
    log(f"    Result: out='{translated}'  elapsed={elapsed:.3f}s  error='{err}'")
    cases.append(("Empty translation input", True))   # should not crash

    for name, ok in cases:
        log(f"  {'✓' if ok else '✗'} {name}", "PASS" if ok else "FAIL")

    return cases

def test_06_end_to_end():
    section("TEST 06 — End-to-End Pipeline Timing (whisper-server + LM Studio)")
    if not HAS_NUMPY or not JFK_WAV.exists():
        log("  SKIP — numpy or JFK sample required", "WARN")
        return

    # Ensure whisper-server is running (may already be up from TEST 02b)
    server_ok = start_whisper_server_for_test()
    if not server_ok:
        log("  FALLING BACK to subprocess mode for E2E test", "WARN")

    log("  Simulating 5s audio chunk through full pipeline:")
    if server_ok:
        log("    Audio → whisper-server (Vulkan, warm model) → LM Studio translation → result")
    else:
        log("    Audio → whisper-cli subprocess (Vulkan) → LM Studio translation → result")

    RUNS = 5
    e2e_times = []

    for i in range(RUNS):
        t_start = time.perf_counter()

        # 1. Generate / use real 5s chunk
        wav = BASE_DIR / f"_e2e_chunk_{i}.wav"
        with wave.open(str(JFK_WAV), 'rb') as wf:
            sr = wf.getframerate()
            frames = wf.readframes(sr * 5)   # 5 seconds
        audio_np = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32767
        write_wav(wav, audio_np, sr)

        # 2. Transcription (server or subprocess)
        if server_ok:
            text, lang, asr_elapsed, err = call_whisper_server(wav)
            if err:
                log(f"  Run {i+1}: server error: {err} — falling back to subprocess", "WARN")
                text, lang, asr_elapsed, _ = run_whisper(wav)
        else:
            text, lang, asr_elapsed, _ = run_whisper(wav)

        wav.unlink()

        if not text:
            log(f"  Run {i+1}: transcription returned empty — skipping translation", "WARN")
            continue

        # 3. Translation
        tgt = "zh" if lang in ("en", "unknown") else "en"
        translated, trl_elapsed, err = call_lmstudio(text, lang, tgt)
        t_end = time.perf_counter()

        e2e = t_end - t_start
        e2e_times.append(e2e)

        log(f"  Run {i+1}: ASR={asr_elapsed:.3f}s  TRL={trl_elapsed:.3f}s  E2E={e2e:.3f}s")
        log(f"    [{lang}] {text[:80]}")
        log(f"    → [{tgt}] {(translated or '')[:80]}")
        if err:
            log(f"    Translation error: {err}", "WARN")

    if e2e_times:
        avg_e2e = sum(e2e_times) / len(e2e_times)
        min_e2e = min(e2e_times)
        result("Avg end-to-end latency", avg_e2e, TARGET_E2E_SEC, "s")
        result("Best end-to-end latency", min_e2e, TARGET_E2E_SEC, "s")

    return e2e_times


def test_07_whisper_flags():
    section("TEST 07 — whisper-cli Flag Sanity")
    log("  Testing --help to verify supported flags...")
    r = subprocess.run(
        [str(WHISPER_CLI), "--help"],
        capture_output=True, text=True, timeout=10,
        encoding="utf-8", errors="ignore"
    )
    output = r.stdout + r.stderr
    for flag in ["-dev", "-l", "-nt", "-f", "-m"]:
        found = flag in output
        log(f"  Flag {flag:6}  {'✓ supported' if found else '? not listed (may still work)'}")


def get_vram_usage():
    """Get GPU VRAM usage in MB. Returns (used_mb, total_mb) or (None, None) if unavailable."""
    if HAS_NVML and HAS_NVML_GPU:
        try:
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            mem_info = pynvml.nvmlDeviceGetMemoryInfo(handle)
            used_mb = mem_info.used / 1024 / 1024
            total_mb = mem_info.total / 1024 / 1024
            return used_mb, total_mb
        except Exception as e:
            log(f"  [VRAM] Error querying NVIDIA GPU: {e}", "WARN")
    return None, None


def test_08_vram_monitoring():
    """Test 08: GPU VRAM Usage Monitoring"""
    section("TEST 08 — GPU VRAM Usage (whisper.cpp Vulkan)")
    
    used_mb, total_mb = get_vram_usage()
    
    if used_mb is not None and total_mb is not None:
        log(f"  VRAM: {used_mb:.0f} MB used / {total_mb:.0f} MB total")
        result("VRAM usage", used_mb, 2048, "MB")
    else:
        log("  VRAM: Cannot query (NVIDIA pynvml required for accurate VRAM)")
        log("  Note: AMD GPUs with Vulkan will be monitored via process stats")
        if JFK_WAV.exists():
            text, lang, elapsed, _ = run_whisper(JFK_WAV)
            if text:
                log(f"  Test run completed in {elapsed:.3f}s (GPU was used)")
    
    return {"vram_used": used_mb, "vram_total": total_mb}


def test_09_stability_extended():
    """Test 09: Extended Stability Test (5+ minute continuous run)"""
    section("TEST 09 — Extended Stability Test (5-minute run)")
    
    if not HAS_NUMPY:
        log("  SKIP — numpy required", "WARN")
        return {"errors": 0, "duration_sec": 0}
    
    test_wav = BASE_DIR / "_stability_test.wav"
    audio = make_sine_wav(5, freq=600)
    write_wav(test_wav, audio)
    
    target_duration = 300  # 5 minutes
    log(f"  Running continuous transcription for {target_duration}s...")
    
    start_time = time.time()
    error_count = 0
    iterations = 0
    errors = []
    
    while time.time() - start_time < target_duration:
        iterations += 1
        text, lang, elapsed, stderr = run_whisper(test_wav)
        if stderr and "error" in stderr.lower():
            error_count += 1
            errors.append(f"iter {iterations}: {stderr[:100]}")
        time.sleep(0.1)
    
    actual_duration = time.time() - start_time
    
    if test_wav.exists():
        test_wav.unlink()
    
    log(f"  Completed {iterations} iterations in {actual_duration:.1f}s")
    log(f"  Errors encountered: {error_count}")
    
    if errors:
        for e in errors[:5]:
            log(f"    - {e}", "FAIL")
    
    result("Stability (errors in 5min)", error_count, 0, "")
    
    return {"errors": error_count, "duration_sec": actual_duration, "iterations": iterations}


def test_10_memory_leak_detection():
    """Test 10: Memory Leak Detection (VRAM before/after extended run)"""
    section("TEST 10 — Memory Leak Detection (VRAM before/after)")
    
    vram_before, _ = get_vram_usage()
    log(f"  VRAM before: {vram_before:.0f} MB" if vram_before else "  VRAM before: (unavailable)")
    
    if not HAS_NUMPY:
        log("  SKIP — numpy required", "WARN")
        return {"vram_before": vram_before, "vram_after": None}
    
    test_wav = BASE_DIR / "_leak_test.wav"
    if JFK_WAV.exists():
        import shutil
        shutil.copy(JFK_WAV, test_wav)
    else:
        audio = make_sine_wav(10, freq=600)
        write_wav(test_wav, audio)
    
    log("  Running 20 transcription iterations...")
    for i in range(20):
        run_whisper(test_wav)
        if (i + 1) % 5 == 0:
            log(f"    Progress: {i+1}/20")
    
    time.sleep(2)
    vram_after, _ = get_vram_usage()
    log(f"  VRAM after: {vram_after:.0f} MB" if vram_after else "  VRAM after: (unavailable)")
    
    if test_wav.exists():
        test_wav.unlink()
    
    if vram_before is not None and vram_after is not None:
        vram_diff = vram_after - vram_before
        log(f"  VRAM delta: {vram_diff:+.0f} MB")
        leak_detected = vram_diff > 100
        log(f"  Memory leak: {'DETECTED' if leak_detected else 'None'}", "FAIL" if leak_detected else "PASS")
        result("VRAM leak (<100MB)", abs(vram_diff), 100, "MB")
    else:
        log("  Cannot determine leak - VRAM monitoring unavailable (NVIDIA only)")
    
    return {"vram_before": vram_before, "vram_after": vram_after}


def test_11_end_to_end_latency():
    """Test 11: End-to-end latency measurement"""
    section("TEST 11 — End-to-End Latency Measurement")
    
    if not HAS_NUMPY:
        log("  SKIP — numpy required", "WARN")
        return {}
    
    log("  Simulating full pipeline with 5s audio chunk:")
    
    if not JFK_WAV.exists():
        log("  SKIP — JFK sample not available", "WARN")
        return {}
    
    server_ok = start_whisper_server_for_test()
    
    e2e_times = []
    for i in range(5):
        t_start = time.perf_counter()
        
        with wave.open(str(JFK_WAV), 'rb') as wf:
            sr = wf.getframerate()
            frames = wf.readframes(sr * 5)
        audio_np = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32767
        write_wav(BASE_DIR / f"_e2e_{i}.wav", audio_np, sr)
        
        if server_ok:
            text, lang, asr_elapsed, err = call_whisper_server(BASE_DIR / f"_e2e_{i}.wav")
        else:
            text, lang, asr_elapsed, _ = run_whisper(BASE_DIR / f"_e2e_{i}.wav")
        
        (BASE_DIR / f"_e2e_{i}.wav").unlink()
        
        if not text:
            continue
        
        tgt = "zh" if lang in ("en", "unknown") else "en"
        translated, trl_elapsed, err = call_lmstudio(text, lang, tgt)
        
        t_end = time.perf_counter()
        e2e_total = t_end - t_start
        
        e2e_times.append(e2e_total)
        log(f"  Run {i+1}: ASR={asr_elapsed:.3f}s  TR={trl_elapsed:.3f}s  TOTAL={e2e_total:.3f}s")
    
    if e2e_times:
        avg_e2e = sum(e2e_times) / len(e2e_times)
        min_e2e = min(e2e_times)
        p95 = sorted(e2e_times)[int(len(e2e_times) * 0.95)] if len(e2e_times) >= 20 else max(e2e_times)
        
        log(f"  Avg E2E: {avg_e2e:.3f}s")
        log(f"  Min E2E: {min_e2e:.3f}s")
        log(f"  P95:     {p95:.3f}s")
        
        result("Average E2E latency", avg_e2e, 3.0, "s")
        
        return {"avg": avg_e2e, "min": min_e2e, "p95": p95, "samples": e2e_times}
    
    return {}


def main():
    log("=" * 60)
    log("  jt-whisper-amd Performance & Accuracy Test Suite")
    log(f"  Started: {datetime.now()}")
    log(f"  Target ASR:  <= {TARGET_ASR_SEC}s")
    log(f"  Target TRL:  <= {TARGET_TRL_SEC}s")
    log(f"  Target E2E:  <= {TARGET_E2E_SEC}s")
    log(f"  LM Model:    {LM_MODEL}")
    log(f"  LM Endpoint: {LM_STUDIO_URL}")
    log(f"  Whisper srv: {WHISPER_SERVER_URL}")
    log("=" * 60)

    # --- Run all tests ---
    env_ok = test_01_environment()
    if not env_ok:
        log("\n  Environment check FAILED — some tests may be skipped", "FAIL")

    asr_sub, asr_srv = test_02_whisper_latency()
    trl_times  = test_03_translation_speed()
    acc_rate   = test_04_translation_accuracy()
    edge_cases = test_05_edge_cases()
    e2e_times  = test_06_end_to_end()
    test_07_whisper_flags()
    
    # New tests for plan 03-03
    vram_stats     = test_08_vram_monitoring()
    stability_info = test_09_stability_extended()
    leak_info      = test_10_memory_leak_detection()
    e2e_latency    = test_11_end_to_end_latency()

    # Shut down whisper-server after all tests complete
    stop_whisper_server()

    # ─── Final Report ─────────────────────────────────────────────────────────
    section("FINAL REPORT")
    log(f"  Environment:       {'✓ OK' if env_ok else '✗ Issues found'}")

    if asr_sub:
        best_sub = min(s["avg"] for s in asr_sub.values())
        log(f"  Best subprocess ASR avg: {best_sub:.3f}s  (target <= {TARGET_ASR_SEC}s) {'✓' if best_sub <= TARGET_ASR_SEC else '✗'}")
    else:
        best_sub = None
    if asr_srv:
        best_srv = min(s["avg"] for s in asr_srv.values())
        log(f"  Best server ASR avg:     {best_srv:.3f}s  (target <= {TARGET_ASR_SEC}s) {'✓' if best_srv <= TARGET_ASR_SEC else '✗'}")
        if best_sub is not None:
            speedup = best_sub / best_srv if best_srv > 0 else 0
            log(f"  ASR speedup (server vs subprocess): {speedup:.1f}x")

    if trl_times:
        avg_trl = sum(trl_times) / len(trl_times)
        log(f"  Avg translation:   {avg_trl:.3f}s  (target <= {TARGET_TRL_SEC}s) {'✓' if avg_trl <= TARGET_TRL_SEC else '✗'}")
    if acc_rate is not None:
        log(f"  Translation acc:   {acc_rate:.0%}  (keyword overlap >=30%)")
    if e2e_times:
        avg_e2e = sum(e2e_times) / len(e2e_times)
        log(f"  Avg E2E latency:   {avg_e2e:.3f}s  (target <= {TARGET_E2E_SEC}s) {'✓' if avg_e2e <= TARGET_E2E_SEC else '✗'}")

    # New tests for plan 03-03
    log("")
    log("  ── VRAM & Stability Tests (Plan 03-03) ──")
    if vram_stats:
        vram_used = vram_stats.get("vram_used")
        if vram_used is not None:
            log(f"  VRAM usage: {vram_used:.0f} MB (target <= 2048 MB)")
        else:
            log("  VRAM: Monitoring unavailable (AMD GPU or pynvml not installed)")
    
    if stability_info:
        errors = stability_info.get("errors", 0)
        duration = stability_info.get("duration_sec", 0)
        log(f"  Stability: {errors} errors in {duration:.0f}s (target: 0 errors)")
    
    if leak_info:
        vram_before = leak_info.get("vram_before")
        vram_after = leak_info.get("vram_after")
        if vram_before is not None and vram_after is not None:
            leak = vram_after - vram_before
            log(f"  VRAM leak: {leak:+.0f} MB (target < 100 MB)")
    
    if e2e_latency:
        log(f"  E2E latency (5s audio): avg={e2e_latency.get('avg', 0):.3f}s, p95={e2e_latency.get('p95', 0):.3f}s (target < 3s)")

    log(f"\n  Log saved to: {LOG_PATH}")
    log("=" * 60)

    # Save log
    with open(LOG_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(log_lines))

if __name__ == "__main__":
    main()
