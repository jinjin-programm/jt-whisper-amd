#!/usr/bin/env python3
"""
jt-whisper-amd: End-to-End Benchmark Script
============================================
Runs continuous transcription + translation benchmark and outputs CSV report.

Usage:
    python benchmark_e2e.py --duration 60       # Run for 60 seconds
    python benchmark_e2e.py --duration 600      # Run for 10 minutes
    python benchmark_e2e.py --chunks 100        # Run 100 chunks
    python benchmark_e2e.py --output custom.csv # Custom output file

Output:
    e2e_benchmark_YYYYMMDD_HHMMSS.csv with columns:
    - timestamp, chunk_duration, asr_latency, trl_latency, total_latency, error
"""

import os
import sys
import time
import json
import wave
import argparse
import subprocess
import csv
from datetime import datetime
from pathlib import Path
from collections import defaultdict

# Add parent dir to path for imports
BASE_DIR = Path(__file__).parent
sys.path.insert(0, str(BASE_DIR))

# Import from test_performance.py
from test_performance import (
    WHISPER_CLI, MODEL_PATH, JFK_WAV, LM_STUDIO_URL, LM_MODEL,
    HAS_NUMPY, HAS_REQUESTS, make_sine_wav, write_wav, run_whisper,
    start_whisper_server_for_test, call_whisper_server, call_lmstudio
)

# Configuration
DEFAULT_DURATION_SEC = 300  # 5 minutes default
DEFAULT_CHUNK_DURATION = 5.0  # 5 seconds per chunk
DEFAULT_OUTPUT_DIR = BASE_DIR


def generate_test_audio(duration_sec, sample_rate=16000):
    """Generate test audio for benchmarking."""
    if HAS_NUMPY:
        import numpy as np
        # Mix of frequencies to simulate speech-like audio
        t = np.linspace(0, duration_sec, int(sample_rate * duration_sec), False)
        audio = (
            np.sin(2 * np.pi * 200 * t) * 0.3 +
            np.sin(2 * np.pi * 400 * t) * 0.2 +
            np.sin(2 * np.pi * 600 * t) * 0.1
        ).astype(np.float32)
        return audio
    else:
        # Fallback: return empty
        return None


def run_benchmark(duration_sec=None, max_chunks=None, chunk_duration=5.0):
    """Run the end-to-end benchmark."""
    
    # Validate dependencies
    if not HAS_NUMPY:
        print("[ERROR] numpy required for benchmark")
        return None
    
    if not HAS_REQUESTS:
        print("[ERROR] requests required for benchmark")
        return None
    
    # Determine run parameters
    if duration_sec and max_chunks:
        # Use whichever completes first
        target_iterations = max_chunks
        use_duration = True
    elif max_chunks:
        target_iterations = max_chunks
        use_duration = False
    elif duration_sec:
        target_iterations = int(duration_sec / chunk_duration)
        use_duration = True
    else:
        target_iterations = int(DEFAULT_DURATION_SEC / chunk_duration)
        use_duration = True
    
    print(f"=" * 60)
    print(f"  jt-whisper-amd End-to-End Benchmark")
    print(f"  Duration: {duration_sec}s" if duration_sec else f"  Chunks: {max_chunks}")
    print(f"  Chunk duration: {chunk_duration}s")
    print(f"  Target iterations: {target_iterations}")
    print(f"=" * 60)
    
    # Generate test audio
    test_wav_path = BASE_DIR / "_benchmark_test.wav"
    audio = generate_test_audio(chunk_duration)
    if audio is None:
        print("[ERROR] Failed to generate test audio")
        return None
    
    write_wav(test_wav_path, audio)
    print(f"[INFO] Test audio: {test_wav_path}")
    
    # Start whisper-server if available
    server_ok = start_whisper_server_for_test(wait_sec=60)
    if server_ok:
        print(f"[INFO] Using whisper-server (faster)")
        use_server = True
    else:
        print(f"[INFO] Using whisper-cli subprocess")
        use_server = False
    
    # Prepare CSV output
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = DEFAULT_OUTPUT_DIR / f"e2e_benchmark_{timestamp}.csv"
    
    results = []
    latencies_asr = []
    latencies_trl = []
    latencies_total = []
    errors = []
    start_time = time.time()
    
    print(f"\n[RUN] Starting benchmark...")
    
    iteration = 0
    while True:
        iteration += 1
        
        # Check stopping conditions
        if use_duration and (time.time() - start_time >= duration_sec):
            break
        if max_chunks and iteration >= max_chunks:
            break
        
        chunk_start = time.time()
        
        # ASR transcription
        asr_start = time.time()
        if use_server:
            text, lang, asr_elapsed, asr_err = call_whisper_server(test_wav_path)
        else:
            text, lang, asr_elapsed, asr_err = run_whisper(test_wav_path)
        
        asr_latency = time.time() - asr_start
        
        if asr_err or not text:
            errors.append(f"iter {iteration}: ASR failed - {asr_err or 'empty'}")
            result_row = {
                "timestamp": datetime.now().isoformat(),
                "chunk_duration": chunk_duration,
                "asr_latency": asr_latency,
                "trl_latency": 0,
                "total_latency": time.time() - chunk_start,
                "error": asr_err or "empty transcription"
            }
            results.append(result_row)
            latencies_total.append(result_row["total_latency"])
            continue
        
        # Translation
        trl_start = time.time()
        tgt_lang = "zh" if lang in ("en", "unknown") else "en"
        translated, trl_elapsed, trl_err = call_lmstudio(text, lang, tgt_lang)
        trl_latency = time.time() - trl_start
        
        total_latency = time.time() - chunk_start
        
        # Record result
        result_row = {
            "timestamp": datetime.now().isoformat(),
            "chunk_duration": chunk_duration,
            "asr_latency": asr_latency,
            "trl_latency": trl_latency,
            "total_latency": total_latency,
            "error": trl_err if trl_err else ""
        }
        results.append(result_row)
        
        latencies_asr.append(asr_latency)
        latencies_trl.append(trl_latency)
        latencies_total.append(total_latency)
        
        # Progress update every 10 iterations
        if iteration % 10 == 0:
            elapsed = time.time() - start_time
            avg_total = sum(latencies_total) / len(latencies_total)
            print(f"  Progress: {iteration} chunks, {elapsed:.0f}s elapsed, avg latency: {avg_total:.3f}s")
    
    # Cleanup
    if test_wav_path.exists():
        test_wav_path.unlink()
    
    # Calculate statistics
    total_duration = time.time() - start_time
    
    stats = {
        "iterations": iteration,
        "duration_sec": total_duration,
        "asr_avg": sum(latencies_asr) / len(latencies_asr) if latencies_asr else 0,
        "asr_min": min(latencies_asr) if latencies_asr else 0,
        "asr_max": max(latencies_asr) if latencies_asr else 0,
        "trl_avg": sum(latencies_trl) / len(latencies_trl) if latencies_trl else 0,
        "trl_min": min(latencies_trl) if latencies_trl else 0,
        "trl_max": max(latencies_trl) if latencies_trl else 0,
        "total_avg": sum(latencies_total) / len(latencies_total) if latencies_total else 0,
        "total_min": min(latencies_total) if latencies_total else 0,
        "total_max": max(latencies_total) if latencies_total else 0,
    }
    
    # Calculate p95 and p99
    if latencies_total:
        sorted_latencies = sorted(latencies_total)
        stats["total_p95"] = sorted_latencies[int(len(sorted_latencies) * 0.95)]
        stats["total_p99"] = sorted_latencies[int(len(sorted_latencies) * 0.99)]
    else:
        stats["total_p95"] = 0
        stats["total_p99"] = 0
    
    stats["errors"] = len(errors)
    stats["error_details"] = errors
    
    # Write CSV
    with open(output_file, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=[
            "timestamp", "chunk_duration", "asr_latency", "trl_latency", "total_latency", "error"
        ])
        writer.writeheader()
        writer.writerows(results)
    
    print(f"\n[BENCHMARK COMPLETE]")
    print(f"  Iterations: {stats['iterations']}")
    print(f"  Duration: {stats['duration_sec']:.1f}s")
    print(f"  Errors: {stats['errors']}")
    print(f"  ASR latency: avg={stats['asr_avg']:.3f}s, min={stats['asr_min']:.3f}s, max={stats['asr_max']:.3f}s")
    print(f"  TRL latency: avg={stats['trl_avg']:.3f}s, min={stats['trl_min']:.3f}s, max={stats['trl_max']:.3f}s")
    print(f"  Total latency: avg={stats['total_avg']:.3f}s, min={stats['total_min']:.3f}s, max={stats['total_max']:.3f}s")
    print(f"  Total p95: {stats['total_p95']:.3f}s")
    print(f"  Total p99: {stats['total_p99']:.3f}s")
    print(f"  Output: {output_file}")
    
    # Stop whisper-server
    try:
        from test_performance import stop_whisper_server
        stop_whisper_server()
    except Exception:
        pass
    
    return {
        "csv_file": str(output_file),
        "stats": stats
    }


def main():
    parser = argparse.ArgumentParser(description="End-to-end benchmark for jt-whisper-amd")
    parser.add_argument("--duration", type=int, default=300,
                        help="Run duration in seconds (default: 300)")
    parser.add_argument("--chunks", type=int, default=None,
                        help="Maximum number of chunks to process")
    parser.add_argument("--chunk-duration", type=float, default=5.0,
                        help="Duration of each audio chunk in seconds (default: 5.0)")
    parser.add_argument("--output", type=str, default=None,
                        help="Custom output CSV filename")
    
    args = parser.parse_args()
    
    # Run benchmark
    result = run_benchmark(
        duration_sec=args.duration,
        max_chunks=args.chunks,
        chunk_duration=args.chunk_duration
    )
    
    if result:
        # Save stats to JSON
        stats_file = BASE_DIR / f"e2e_benchmark_stats_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        with open(stats_file, 'w', encoding='utf-8') as f:
            json.dump(result["stats"], f, indent=2)
        print(f"  Stats: {stats_file}")
        return 0
    else:
        print("[ERROR] Benchmark failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())