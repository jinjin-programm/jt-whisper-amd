#!/usr/bin/env python3
"""
jt-whisper-amd: Real-time audio transcription + translation
With PyQt6 floating subtitle overlay from jt-live-whisper

This script:
1. Captures audio from system (via VB-Audio Cable or WASAPI)
2. Runs faster-whisper for ASR (fallback to CPU if GPU unavailable)
3. Translates via Ollama/LM Studio
4. Displays subtitles via PyQt6 overlay
"""

import sys
import os
import json
import argparse

# Ensure stdout supports UTF-8
if sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except AttributeError:
        pass
import signal
import queue
import threading
import time
import subprocess
from pathlib import Path

# Audio capture
try:
    import sounddevice as sd
    HAS_SOUNDDEVICE = True
except ImportError:
    HAS_SOUNDDEVICE = False
    print("Warning: sounddevice not installed. Audio capture will use subprocess method.")

# PyQt6
try:
    from PyQt6.QtCore import Qt, QTimer, QPropertyAnimation, QEasingCurve, pyqtSignal, QThread
    from PyQt6.QtGui import QFont, QColor, QPainter, QBrush, QPen, QFontMetrics, QCursor, QAction, QIcon
    from PyQt6.QtWidgets import QApplication, QWidget, QLabel, QVBoxLayout, QSystemTrayIcon, QMenu, QGraphicsOpacityEffect, QPushButton
    HAS_PYQT6 = True
except ImportError:
    HAS_PYQT6 = False

# faster-whisper
try:
    from faster_whisper import WhisperModel
    HAS_FASTER_WHISPER = True
except ImportError:
    HAS_FASTER_WHISPER = False

# LLM clients
try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False


# ============================================================
# Discord Webhook Integration
# ============================================================
class DiscordWebhook:
    """
    Discord webhook sender with rate limiting and retry logic.
    Supports dry-run mode for testing without sending to Discord.
    """
    
    def __init__(self, webhook_url: str = None, rate_limit_ms: int = 200, dry_run: bool = False):
        self.webhook_url = webhook_url
        self.rate_limit_ms = rate_limit_ms
        self.dry_run = dry_run
        self._last_request_time = 0
        self._min_interval = rate_limit_ms / 1000.0
        
        # Discord embed color (green for success)
        self.EMBED_COLOR = 65280
    
    def _rate_limit_wait(self):
        """Apply rate limiting to prevent 429 errors."""
        import time
        now = time.time()
        elapsed = now - self._last_request_time
        if elapsed < self._min_interval:
            time.sleep(self._min_interval - elapsed)
        self._last_request_time = time.time()
    
    def send_message(self, content: str = None, embed_title: str = None, 
                     embed_description: str = None, embed_color: int = None) -> bool:
        """
        Send message to Discord via webhook.
        
        Args:
            content: Plain text content (shown before embeds)
            embed_title: Embed title
            embed_description: Embed description body
            embed_color: Embed color (int, default green 65280)
        
        Returns:
            bool: True if sent successfully (or dry-run simulated)
        """
        if not self.webhook_url:
            return False
        
        if self.dry_run:
            print(f"[Discord Dry-Run] Would send:")
            if content:
                print(f"  Content: {content[:200]}...")
            if embed_title:
                print(f"  Embed Title: {embed_title}")
            if embed_description:
                print(f"  Embed Description: {embed_description[:200]}...")
            return True
        
        if not HAS_REQUESTS:
            print("[DiscordWebhook] requests library not available")
            return False
        
        self._rate_limit_wait()
        
        payload = {}
        if content:
            payload["content"] = content
        
        if embed_title or embed_description:
            embed = {}
            if embed_title:
                embed["title"] = embed_title
            if embed_description:
                embed["description"] = embed_description[:2000]  # Discord limit
            embed["color"] = embed_color if embed_color is not None else self.EMBED_COLOR
            payload["embeds"] = [embed]
        
        if not payload:
            return False
        
        # Retry with exponential backoff
        for attempt in range(3):
            try:
                resp = requests.post(
                    self.webhook_url,
                    json=payload,
                    timeout=10
                )
                if resp.status_code == 204:
                    return True
                elif resp.status_code == 429:
                    # Rate limited - wait and retry
                    retry_after = int(resp.headers.get('Retry-After', 1))
                    print(f"[DiscordWebhook] Rate limited, waiting {retry_after}s...")
                    time.sleep(retry_after)
                    continue
                else:
                    print(f"[DiscordWebhook] HTTP {resp.status_code}: {resp.text[:100]}")
                    return False
            except requests.exceptions.RequestException as e:
                print(f"[DiscordWebhook] Request error (attempt {attempt+1}): {e}")
                if attempt < 2:
                    time.sleep(2 ** attempt)  # Exponential backoff
                continue
        
        return False
    
    def send_transcription(self, source_lang: str, source_text: str, 
                          translated_text: str = None, target_lang: str = None) -> bool:
        """
        Send transcription and optional translation to Discord.
        
        Args:
            source_lang: Detected source language code
            source_text: Original transcribed text
            translated_text: Translated text (optional)
            target_lang: Target language code (optional)
        
        Returns:
            bool: True if sent successfully
        """
        if not self.webhook_url and not self.dry_run:
            return False
        
        # Content shows source text
        content = f"[{source_lang.upper()}] {source_text[:500]}"
        
        # Embed shows translation if available
        embed_title = None
        embed_desc = None
        
        if translated_text and target_lang:
            embed_title = f"Translation → {target_lang.upper()}"
            embed_desc = translated_text[:2000]
        
        return self.send_message(
            content=content,
            embed_title=embed_title,
            embed_description=embed_desc
        )


# ============================================================
# Configuration
# ============================================================
DEFAULT_WS_URL = "ws://127.0.0.1:19781/ws"
CONFIG_SECTION = "subtitle_overlay"
WHISPER_MODEL = "large-v3-turbo"
CHUNK_DURATION_SEC = 1.5  # 更即時，搭配語音門檻減少延遲
SILENCE_RMS_THRESHOLD = 0.015
SAMPLE_RATE = 16000

# ============================================================
# Subtitle Overlay (from jt-live-whisper)
# ============================================================
if HAS_PYQT6:
    class SubtitleOverlay(QWidget):
        new_text_signal = pyqtSignal(str, str)
        _bg_opacity = 1.0
        
        def __init__(self, cfg: dict):
            super().__init__()
            self._cfg = cfg
            self._drag_pos = None
            self._hover = False
            self._click_through = cfg.get("click_through", False) # 改為預設 False，方便測試拖曳
            self._single_line = cfg.get("single_line", False)
            self._font_preset = cfg.get("font_preset", "medium")
            self._bg_alpha = cfg.get("opacity", 65) / 100.0
            self._target_bg_alpha = self._bg_alpha
            self._idle = False
            self._pending_src = ""
            self._pending_dst = ""
            self._is_bilingual = False
            self._border_color = None
            self._flash_on = False
            self._flash_count = 0
            
            self._init_ui()
            self._init_tray()
            self._init_timers()
            self._restore_position()
            self._apply_click_through()
            
            self.new_text_signal.connect(self.show_subtitle)
            
        FONT_PRESETS = {
            "small": {"src": 13, "dst": 17},
            "medium": {"src": 16, "dst": 22},
            "large": {"src": 20, "dst": 28},
        }
        
        def _init_ui(self):
            flags = (
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
            )
            self.setWindowFlags(flags)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            
            screen = QApplication.primaryScreen().geometry()
            w = min(int(screen.width() * 0.7), 1000)
            h = 42
            x = (screen.width() - w) // 2
            y = screen.height() - h - 60
            self.setGeometry(x, y, w, h)
            self.setMinimumWidth(300)
            self.setMinimumHeight(20) # 降低最小高度限制
            self.setMouseTracking(True)
            
            layout = QVBoxLayout(self)
            layout.setContentsMargins(16, 4, 16, 4)
            layout.setSpacing(0)
            
            self._src_label = QLabel("")
            self._src_label.setWordWrap(True)
            self._src_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(self._src_label)
            
            self._dst_label = QLabel("等待音訊...")
            self._dst_label.setWordWrap(True)
            self._dst_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(self._dst_label)
            
            self._close_btn = QPushButton("✕", self)
            self._close_btn.setFixedSize(24, 24)
            self._close_btn.setStyleSheet(
                "QPushButton { background: rgba(255,255,255,0.15); color: white;"
                " border: none; border-radius: 12px; font-size: 14px; }"
                "QPushButton:hover { background: rgba(255,80,80,0.7); }"
            )
            self._close_btn.hide()
            self._close_btn.clicked.connect(self.close)
            
            self._apply_fonts()
            
            # Opacity effects
            self._src_effect = QGraphicsOpacityEffect(self._src_label)
            self._src_label.setGraphicsEffect(self._src_effect)
            self._dst_effect = QGraphicsOpacityEffect(self._dst_label)
            self._dst_label.setGraphicsEffect(self._dst_effect)
        
        def _apply_fonts(self):
            preset = self.FONT_PRESETS.get(self._font_preset, self.FONT_PRESETS["medium"])
            src_size = self._cfg.get("src_font_size", preset["src"])
            dst_size = self._cfg.get("dst_font_size", preset["dst"])
            font_family = self._cfg.get("font_family", "")
            
            src_font = QFont(font_family) if font_family else QFont()
            src_font.setPointSize(src_size)
            self._src_label.setFont(src_font)
            self._src_label.setStyleSheet("color: rgba(255,255,255,0.70); margin: 0; padding: 0;")
            
            dst_font = QFont(font_family) if font_family else QFont()
            dst_font.setPointSize(dst_size)
            dst_font.setBold(True)
            self._dst_label.setFont(dst_font)
            self._dst_label.setStyleSheet("color: #66FFB2; margin: 0; padding: 0;")
        
        def _init_tray(self):
            self._tray = QSystemTrayIcon(self)
            icon = self.style().standardIcon(self.style().StandardPixmap.SP_ComputerIcon)
            self._tray.setIcon(icon)
            self._tray.setToolTip("jt-whisper-amd 字幕浮層")
            
            menu = QMenu()
            self._ct_action = QAction("滑鼠穿透模式", self)
            self._ct_action.setCheckable(True)
            self._ct_action.setChecked(self._click_through)
            self._ct_action.triggered.connect(self._toggle_click_through)
            menu.addAction(self._ct_action)
            menu.addSeparator()
            quit_act = QAction("結束", self)
            quit_act.triggered.connect(self.close)
            menu.addAction(quit_act)
            self._tray.setContextMenu(menu)
            self._tray.show()
        
        def _init_timers(self):
            self._idle_timer = QTimer(self)
            self._idle_timer.setSingleShot(True)
            self._idle_timer.setInterval(10000)
            self._idle_timer.timeout.connect(self._on_idle)

        def update_subtitle(self, src_text: str, dst_text: str):
            self.new_text_signal.emit(src_text, dst_text)

        def show_subtitle(self, src_text: str, dst_text: str):
            if not src_text and not dst_text:
                return
            has_both = bool(src_text and dst_text)
            if has_both != self._is_bilingual:
                self._is_bilingual = has_both
                geo = self.geometry()
                geo.setHeight(80 if has_both else 42)
                self.setGeometry(geo)
            self._temp_new_src = src_text
            self._temp_new_dst = dst_text
            self._src_label.setText(src_text)
            self._dst_label.setText(dst_text)
            self._src_label.setVisible(bool(src_text))
            self._dst_label.setVisible(bool(dst_text) or not src_text)
            self._src_effect.setOpacity(0.0)
            self._dst_effect.setOpacity(0.0)
            self._fade_in_anim_src = QPropertyAnimation(self._src_effect, b"opacity")
            self._fade_in_anim_src.setDuration(180)
            self._fade_in_anim_src.setStartValue(0.0)
            self._fade_in_anim_src.setEndValue(1.0)
            self._fade_in_anim_dst = QPropertyAnimation(self._dst_effect, b"opacity")
            self._fade_in_anim_dst.setDuration(180)
            self._fade_in_anim_dst.setStartValue(0.0)
            self._fade_in_anim_dst.setEndValue(1.0)
            self._fade_in_anim_src.start()
            self._fade_in_anim_dst.start()
            self._idle = False
            self._target_bg_alpha = self._bg_alpha
            self.update()
            self._idle_timer.start()
        
        def _crossfade_out(self, new_src, new_dst):
            self._temp_new_src = new_src
            self._temp_new_dst = new_dst
            self._fade_out_anim_src = QPropertyAnimation(self._src_effect, b"opacity")
            self._fade_out_anim_src.setDuration(150)
            self._fade_out_anim_src.setStartValue(self._src_effect.opacity())
            self._fade_out_anim_src.setEndValue(0.0)
            
            self._fade_out_anim_dst = QPropertyAnimation(self._dst_effect, b"opacity")
            self._fade_out_anim_dst.setDuration(150)
            self._fade_out_anim_dst.setStartValue(self._dst_effect.opacity())
            self._fade_out_anim_dst.setEndValue(0.0)
            self._fade_out_anim_dst.finished.connect(self._crossfade_update)
            
            self._fade_out_anim_src.start()
            self._fade_out_anim_dst.start()
        
        def _crossfade_update(self):
            self._src_label.setText(self._temp_new_src)
            self._dst_label.setText(self._temp_new_dst)
            self._src_label.setVisible(bool(self._temp_new_src))
            self._adjust_height()
            
            self._fade_in_anim_src = QPropertyAnimation(self._src_effect, b"opacity")
            self._fade_in_anim_src.setDuration(250)
            self._fade_in_anim_src.setStartValue(0.0)
            self._fade_in_anim_src.setEndValue(1.0)
            
            self._fade_in_anim_dst = QPropertyAnimation(self._dst_effect, b"opacity")
            self._fade_in_anim_dst.setDuration(250)
            self._fade_in_anim_dst.setStartValue(0.0)
            self._fade_in_anim_dst.setEndValue(1.0)
            
            self._fade_in_anim_src.start()
            self._fade_in_anim_dst.start()
        
        def _adjust_height(self):
            MIN_SRC_FONT = 10
            MIN_DST_FONT = 12
            avail_h = self.height() - 8
            avail_w = self.width() - 40
            
            dst_base = max(MIN_DST_FONT, int(self.height() * 0.22))
            src_base = max(MIN_SRC_FONT, int(dst_base * 0.7))
            
            font_family = self._cfg.get("font_family", "")
            
            for shrink in range(0, dst_base - MIN_DST_FONT + 1):
                src_size = max(MIN_SRC_FONT, src_base - shrink)
                dst_size = max(MIN_DST_FONT, dst_base - shrink)
                _mk_font = lambda sz: QFont(font_family, sz) if font_family else QFont(QFont().family(), sz)
                src_fm = QFontMetrics(_mk_font(src_size))
                dst_fm = QFontMetrics(_mk_font(dst_size))
                src_h = src_fm.boundingRect(0, 0, avail_w, 0, Qt.TextFlag.TextWordWrap, self._src_label.text() or "X").height() if self._src_label.text() else 0
                dst_h = dst_fm.boundingRect(0, 0, avail_w, 0, Qt.TextFlag.TextWordWrap, self._dst_label.text() or "X").height()
                if src_h + dst_h <= avail_h:
                    break
            
            sf = self._src_label.font()
            sf.setPointSize(src_size)
            self._src_label.setFont(sf)
            df = self._dst_label.font()
            df.setPointSize(dst_size)
            self._dst_label.setFont(df)
        
        def _on_idle(self):
            self._idle = True
            self._target_bg_alpha = 0.30
            self.update()

        def set_click_through(self, enabled: bool):
            self._click_through = enabled
            self._apply_click_through()
        
        def paintEvent(self, event):
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            alpha = self._target_bg_alpha * self._bg_opacity
            color = QColor(20, 20, 25, int(255 * alpha))
            painter.setBrush(QBrush(color))
            
            border_color = getattr(self, '_border_color', None)
            if border_color and getattr(self, '_flash_on', False):
                painter.setPen(QPen(border_color, 3))
            else:
                painter.setPen(Qt.PenStyle.NoPen)
            
            from PyQt6.QtCore import QRectF
            rect = QRectF(0, 0, self.width(), self.height())
            painter.drawRoundedRect(rect, 12, 12)
            painter.end()
        
        def mousePressEvent(self, event):
            if event.button() == Qt.MouseButton.LeftButton:
                self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
        
        def mouseMoveEvent(self, event):
            if not (event.buttons() & Qt.MouseButton.LeftButton):
                return
            if self._drag_pos is not None:
                self.move(event.globalPosition().toPoint() - self._drag_pos)
                event.accept()
                return

        def mouseReleaseEvent(self, event):
            self._drag_pos = None
            event.accept()
        
        def enterEvent(self, event):
            self._hover = True
            self._close_btn.move(self.width() - 30, 6)
            if not self._click_through:
                self._close_btn.show()
        
        def leaveEvent(self, event):
            self._hover = False
            self._close_btn.hide()
        
        def _toggle_click_through(self, checked):
            self._click_through = checked
            self._apply_click_through()
        
        def _apply_click_through(self):
            import ctypes
            hwnd = int(self.winId())
            GWL_EXSTYLE = -20
            WS_EX_TRANSPARENT = 0x00000020
            user32 = ctypes.windll.user32
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if self._click_through:
                style |= WS_EX_TRANSPARENT
            else:
                style &= ~WS_EX_TRANSPARENT
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
            self._close_btn.hide()
        
        def _config_path(self):
            return self._cfg.get("config_path", os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"))
        
        def _restore_position(self):
            try:
                path = self._config_path()
                if not os.path.isfile(path):
                    return
                with open(path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                section = cfg.get(CONFIG_SECTION, {})
                if "x" in section and "y" in section:
                    self.move(section["x"], section["y"])
            except Exception:
                pass
        
        def closeEvent(self, event):
            self._idle_timer.stop()
            self._tray.hide()
            event.accept()
            QApplication.quit()


# ============================================================
# Audio Capture (using sounddevice)
# ============================================================
class AudioCapture:
    def __init__(self, device=None, sample_rate=SAMPLE_RATE, chunk_duration=CHUNK_DURATION_SEC):
        self.device = device
        self.sample_rate = sample_rate
        self.chunk_duration = chunk_duration
        self.running = False
        self.stream = None
        
    def list_devices(self):
        if not HAS_SOUNDDEVICE:
            return []
        try:
            devices = sd.query_devices()
            return devices
        except Exception as e:
            print(f"Error listing devices: {e}")
            return []
    
    def start(self, callback):
        if not HAS_SOUNDDEVICE:
            print("sounddevice not available")
            return False
        
        self.running = True
        
        def audio_callback(indata, frames, time, status):
            if status:
                print(f"Audio status: {status}")
            # Process audio chunk
            audio_data = indata.copy()
            callback(audio_data)
        
        try:
            self.stream = sd.InputStream(
                device=self.device,
                channels=1,
                samplerate=self.sample_rate,
                dtype='float32',
                blocksize=int(self.sample_rate * self.chunk_duration),
                callback=audio_callback
            )
            self.stream.start()
            print(f"Audio capture started on device: {self.device}")
            return True
        except Exception as e:
            print(f"Failed to start audio capture: {e}")
            self.running = False
            return False
    
    def stop(self):
        self.running = False
        if self.stream:
            self.stream.stop()
            self.stream.close()
            self.stream = None
        print("Audio capture stopped")


# ============================================================
# Transcription Engine (faster-whisper - AMD GPU FAILS)
# ============================================================
class TranscriptionEngine:
    def __init__(self, model_size=WHISPER_MODEL, device="auto", compute_type="default"):
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self.model = None
    
    def load(self):
        if not HAS_FASTER_WHISPER:
            print("faster-whisper not installed")
            return False
        
        try:
            print(f"Loading Whisper model: {self.model_size}, device={self.device}, compute_type={self.compute_type}")
            self.model = WhisperModel(
                self.model_size,
                device=self.device,
                compute_type=self.compute_type
            )
            print("Model loaded successfully")
            return True
        except Exception as e:
            print(f"Failed to load model: {e}")
            return False
    
    def transcribe(self, audio_data):
        if self.model is None:
            return None
        
        try:
            segments, info = self.model.transcribe(
                audio_data,
                language="auto",
                task="transcribe",
                vad_filter=True
            )
            
            text_parts = []
            for segment in segments:
                text_parts.append(segment.text)
            
            full_text = "".join(text_parts).strip()
            detected_lang = info.language if hasattr(info, 'language') else 'en'
            
            return {
                'text': full_text,
                'language': detected_lang,
                'segments': list(segments)
            }
        except Exception as e:
            print(f"Transcription error: {e}")
            return None


# ============================================================
# WhisperCppEngine (whisper-cli subprocess - AMD GPU WORKS)
# ============================================================
import tempfile
import struct
import wave
import re
import numpy as np

class WhisperCppEngine:
    WHISPER_CLI_PATH = "D:/Local Audio Translation/src/whisper.cpp/build/bin/Release/whisper-cli.exe"
    MODEL_PATH = "D:/Local Audio Translation/src/whisper.cpp/models/ggml-large-v3-turbo.bin"
    RMS_SILENCE_THRESHOLD = 0.005

    def __init__(self, model_size=None, gpu=0):
        self.model_size = model_size or "large-v3-turbo"
        self.gpu = gpu
        self._cli_path = os.environ.get('WHISPER_CLI_PATH', self.WHISPER_CLI_PATH)
        self._model_path = os.environ.get('WHISPER_MODEL_PATH', self.MODEL_PATH)
    
    def load(self):
        if not os.path.exists(self._cli_path):
            print(f"whisper-cli.exe not found at: {self._cli_path}")
            return False
        if not os.path.exists(self._model_path):
            print(f"Model not found at: {self._model_path}")
            return False
        print(f"WhisperCppEngine ready (GPU: {self.gpu})")
        return True
    
    def transcribe(self, audio_np):
        if audio_np is None or len(audio_np) == 0:
            return None

        # RMS silence gate — skip silent chunks to avoid hallucinations
        rms = float(np.sqrt(np.mean(audio_np ** 2)))
        if rms < self.RMS_SILENCE_THRESHOLD:
            return None

        try:
            temp_wav = tempfile.NamedTemporaryFile(suffix='.wav', delete=False)
            temp_wav_path = temp_wav.name
            temp_wav.close()
            
            with wave.open(temp_wav_path, 'wb') as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes((audio_np * 32767).astype(np.int16).tobytes())
            
            cmd = [
                self._cli_path,
                "-m", self._model_path,
                "-f", temp_wav_path,
                "-dev", str(self.gpu),
                "-l", "auto",  # 使用 -l auto 代替 --auto-detect-language
                "-nt"          # 不顯示時間戳，簡化解析
            ]

            
            # Debug: 印出執行指令
            print(f"\nExecuting: {' '.join(cmd)}")
            
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                encoding='utf-8',
                errors='ignore'
            )
            
            # Debug: 印出 CLI 輸出
            if result.stdout:
                print(f"CLI Output: {result.stdout}")
            if result.stderr:
                print(f"CLI Error: {result.stderr}")
            
            os.unlink(temp_wav_path)
            
            if result.returncode != 0:
                print(f"whisper-cli error: {result.stderr}")
                return None
            
            output = result.stdout
            text = self._parse_output(output)
            lang = self._parse_language(output)
            
            if not text:
                return None

            if len(text.strip()) < 1:
                return None
            
            return {'text': text, 'language': lang}
            
        except subprocess.TimeoutExpired:
            print("whisper-cli timeout")
            return None
        except Exception as e:
            print(f"whisper-cli transcription error: {e}")
            return None
    
    def _parse_output(self, output):
        lines = output.strip().split('\n')
        text_parts = []
        for line in lines:
            # 如果有時間戳格式 [00:00:00.000 --> 00:00:10.000] 則提取後方文字
            match = re.search(r'\]\s*(.+)', line)
            if match:
                text_parts.append(match.group(1).strip())
            # 如果沒有時間戳且不是以 whisper_ 或 ggml_ 開頭的日誌行
            elif line.strip() and not re.match(r'^(whisper_|ggml_|system_info|main:)', line):
                text_parts.append(line.strip())
        return ' '.join(text_parts)
    
    def _parse_language(self, output):
        lang_match = re.search(r'detected language:\s*(\w+)', output, re.IGNORECASE)
        if lang_match:
            return lang_match.group(1).lower()
        return 'en'


# ============================================================
# whisper-server helpers (keeps model warm in memory)
# ============================================================
WHISPER_SERVER_HOST = "127.0.0.1"
WHISPER_SERVER_PORT = 8178
WHISPER_SERVER_URL  = f"http://{WHISPER_SERVER_HOST}:{WHISPER_SERVER_PORT}"
_whisper_server_proc = None

def start_whisper_server(cli_path=None, model_path=None, gpu=0, wait_sec=30):
    """Launch whisper-server.exe as background process. Returns True if ready."""
    global _whisper_server_proc

    cli  = cli_path   or WhisperCppEngine.WHISPER_CLI_PATH.replace("whisper-cli.exe", "whisper-server.exe")
    mdl  = model_path or WhisperCppEngine.MODEL_PATH

    # Already running?
    try:
        import requests as _req
        r = _req.get(f"{WHISPER_SERVER_URL}/health", timeout=2)
        if r.status_code == 200:
            print(f"[whisper-server] Already running at {WHISPER_SERVER_URL}")
            return True
    except Exception:
        pass

    if not os.path.exists(cli):
        print(f"[whisper-server] Not found: {cli}")
        return False

    print(f"[whisper-server] Starting {cli} ...")
    _whisper_server_proc = subprocess.Popen(
        [cli, "-m", mdl,
         "--host", WHISPER_SERVER_HOST,
         "--port", str(WHISPER_SERVER_PORT),
         "-dev", str(gpu)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )

    deadline = time.time() + wait_sec
    while time.time() < deadline:
        time.sleep(1)
        try:
            import requests as _req
            r = _req.get(f"{WHISPER_SERVER_URL}/health", timeout=2)
            if r.status_code == 200:
                print(f"[whisper-server] Ready at {WHISPER_SERVER_URL}")
                return True
        except Exception:
            pass

    print("[whisper-server] Timed out waiting for server")
    return False


class WhisperServerEngine:
    """HTTP client for whisper-server.exe — model stays loaded in RAM/VRAM."""

    RMS_SILENCE_THRESHOLD = 0.005

    def __init__(self, server_url=None, gpu=0):
        self.server_url = server_url or WHISPER_SERVER_URL
        self.gpu = gpu

    def load(self):
        try:
            import requests as _req
            r = _req.get(f"{self.server_url}/health", timeout=3)
            if r.status_code == 200:
                print(f"[WhisperServerEngine] Connected to {self.server_url}")
                return True
        except Exception as e:
            print(f"[WhisperServerEngine] Server not available: {e}")
        return False

    def transcribe(self, audio_np):
        if audio_np is None or len(audio_np) == 0:
            return None

        # RMS silence gate
        rms = float(np.sqrt(np.mean(audio_np ** 2)))
        if rms < self.RMS_SILENCE_THRESHOLD:
            return None   # silent — skip

        try:
            import requests as _req

            tmp = tempfile.NamedTemporaryFile(suffix='.wav', delete=False)
            tmp_path = tmp.name
            tmp.close()
            with wave.open(tmp_path, 'wb') as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes((np.clip(audio_np, -1, 1) * 32767).astype(np.int16).tobytes())

            with open(tmp_path, 'rb') as f:
                resp = _req.post(
                    f"{self.server_url}/inference",
                    files={"file": ("audio.wav", f, "audio/wav")},
                    data={"language": "auto", "response_format": "json"},
                    timeout=30
                )

            os.unlink(tmp_path)

            if resp.status_code != 200:
                print(f"[WhisperServerEngine] HTTP {resp.status_code}")
                return None

            data = resp.json()
            text = data.get("text", "").strip()
            lang = data.get("language", "en")
            return {"text": text, "language": lang} if text else None

        except Exception as e:
            print(f"[WhisperServerEngine] Error: {e}")
            return None


# ============================================================
# Translation Engine (auto-detects Ollama or LM Studio)
# ============================================================
class TranslationEngine:
    LANG_MAP = {
        'en': 'English', 'zh': 'Chinese (Traditional)',
        'ja': 'Japanese', 'ko': 'Korean',
        'fr': 'French',  'de': 'German', 'es': 'Spanish',
    }
    LMSTUDIO_DEFAULT = "http://127.0.0.1:1234"
    OLLAMA_DEFAULT   = "http://localhost:11434"

    def __init__(self, llm_host=None, model=None):
        # Auto-detect backend if host not specified
        self._backend, self.llm_host = self._detect_backend(llm_host)
        self.model = model or self._default_model()
        print(f"[TranslationEngine] Backend: {self._backend} at {self.llm_host}  model={self.model}")
        # Pre-warm in background so first real call is fast
        t = threading.Thread(target=self._prewarm, daemon=True)
        t.start()

    def _detect_backend(self, override_host):
        if override_host:
            if "1234" in override_host:
                return "lmstudio", override_host
            return "ollama", override_host
        try:
            import requests as _r
            r = _r.get(f"{self.LMSTUDIO_DEFAULT}/v1/models", timeout=2)
            if r.status_code == 200:
                return "lmstudio", self.LMSTUDIO_DEFAULT
        except Exception:
            pass
        try:
            import requests as _r
            r = _r.get(f"{self.OLLAMA_DEFAULT}/api/tags", timeout=2)
            if r.status_code == 200:
                return "ollama", self.OLLAMA_DEFAULT
        except Exception:
            pass
        return "none", self.OLLAMA_DEFAULT

    def _default_model(self):
        if self._backend == "lmstudio":
            try:
                import requests as _r
                r = _r.get(f"{self.llm_host}/v1/models", timeout=2)
                if r.status_code == 200:
                    models = r.json().get("data", [])
                    if models:
                        return models[0]["id"]
            except Exception:
                pass
            return "qwen3.5-0.8b@bf16"
        return "qwen2.5:14b"

    def _prewarm(self):
        """Send dummy request to eliminate first-call cold start."""
        try:
            self.translate("hi", "en", "zh")
            print("[TranslationEngine] Pre-warm complete")
        except Exception:
            pass

    def translate(self, text, source_lang="en", target_lang="zh"):
        if not text or not text.strip():
            return ""
        if self._backend == "lmstudio":
            return self._translate_lmstudio(text, source_lang, target_lang)
        elif self._backend == "ollama":
            return self._translate_ollama(text, source_lang, target_lang)
        return text   # no backend available

    def _build_prompt(self, text, src_lang, tgt_lang):
        src = self.LANG_MAP.get(src_lang, src_lang)
        tgt = self.LANG_MAP.get(tgt_lang, tgt_lang)
        return f"Translate the following {src} text to {tgt}. Output ONLY the translated text.\n\n{text}"

    def _translate_lmstudio(self, text, source_lang, target_lang):
        try:
            import requests
            payload = {
                "model": self.model,
                "messages": [
                    {"role": "system",
                     "content": "You are a fast translator. Output ONLY the translated text, no explanation, no thinking."},
                    {"role": "user", "content": self._build_prompt(text, source_lang, target_lang)}
                ],
                "temperature": 0.1,
                "max_tokens": 512,
                "stream": False,
                "thinking": False,
                "chat_template_kwargs": {"thinking": False}
            }
            for attempt in range(2):
                resp = requests.post(
                    f"{self.llm_host}/v1/chat/completions",
                    json=payload, timeout=30
                )
                if resp.status_code == 200:
                    result = resp.json()["choices"][0]["message"]["content"].strip()
                    if result:
                        return result
                    print(f"[TranslationEngine] Empty response (attempt {attempt+1}), retrying...")
            return text
        except Exception as e:
            print(f"[TranslationEngine] LM Studio error: {e}")
            return text

    def _translate_ollama(self, text, source_lang, target_lang):
        try:
            import requests
            prompt = self._build_prompt(text, source_lang, target_lang)
            response = requests.post(
                f"{self.llm_host}/api/generate",
                json={"model": self.model, "prompt": prompt,
                      "stream": False, "options": {"temperature": 0.1}},
                timeout=30
            )
            if response.status_code == 200:
                return response.json().get('response', text).strip()
            print(f"[TranslationEngine] Ollama error: {response.status_code}")
            return text
        except Exception as e:
            print(f"[TranslationEngine] Ollama error: {e}")
            return text


# ============================================================
# Subtitle Timestamp Tracker (for SRT/VTT export)
# ============================================================
class SubtitleTimestampTracker:
    """Tracks subtitle segments with timestamps for SRT/VTT export."""
    
    def __init__(self, chunk_duration: float = 1.5):
        self.chunk_duration = chunk_duration
        self._segments = []  # List of dicts: {start_time, end_time, src_text, dst_text}
        self._current_start = 0.0
    
    def add_segment(self, src_text: str, dst_text: str = ""):
        """Add a new subtitle segment with auto-incrementing timestamps."""
        if not src_text:
            return
        
        start_time = self._current_start
        end_time = start_time + self.chunk_duration
        
        self._segments.append({
            "start_time": start_time,
            "end_time": end_time,
            "src_text": src_text.strip(),
            "dst_text": dst_text.strip() if dst_text else ""
        })
        
        # Increment start time for next segment
        self._current_start = end_time
    
    def get_segments(self) -> list:
        """Return all recorded segments."""
        return self._segments.copy()
    
    def clear(self):
        """Reset tracker for new session."""
        self._segments.clear()
        self._current_start = 0.0
    
    def __len__(self):
        return len(self._segments)


def _format_srt_time(seconds: float) -> str:
    """Format seconds to SRT timestamp: HH:MM:SS,mmm"""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds - int(seconds)) * 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _format_vtt_time(seconds: float) -> str:
    """Format seconds to VTT timestamp: HH:MM:SS.mmm"""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds - int(seconds)) * 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


def export_srt(segments: list, output_path: str):
    """Export segments to SRT subtitle format."""
    lines = []
    for i, seg in enumerate(segments, 1):
        lines.append(str(i))
        start_ts = _format_srt_time(seg["start_time"])
        end_ts = _format_srt_time(seg["end_time"])
        lines.append(f"{start_ts} --> {end_ts}")
        lines.append(seg["src_text"])
        if seg["dst_text"]:
            lines.append(seg["dst_text"])
        lines.append("")  # Empty line between entries
    
    content = "\n".join(lines)
    # Write with UTF-8 BOM for compatibility
    with open(output_path, "w", encoding="utf-8-sig") as f:
        f.write(content)


def export_vtt(segments: list, output_path: str):
    """Export segments to WebVTT subtitle format."""
    lines = ["WEBVTT", ""]  # VTT header
    for i, seg in enumerate(segments, 1):
        lines.append(str(i))  # Cue identifier
        start_ts = _format_vtt_time(seg["start_time"])
        end_ts = _format_vtt_time(seg["end_time"])
        lines.append(f"{start_ts} --> {end_ts}")
        lines.append(seg["src_text"])
        if seg["dst_text"]:
            lines.append(f"- {seg['dst_text']}")
        lines.append("")  # Empty line between entries
    
    content = "\n".join(lines)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(content)


# ============================================================
# Main Application
# ============================================================
class JtWhisperApp:
    def __init__(self, args):
        self.args = args
        self.audio_capture = None
        self.transcription_engine = None
        self.translation_engine = None
        self.overlay = None
        self.app = None
        self.discord_webhook = None  # Discord webhook handler
        
        # Subtitle timestamp tracker
        self.timestamp_tracker = SubtitleTimestampTracker(
            chunk_duration=args.get('chunk_duration', CHUNK_DURATION_SEC)
        )
        
        self.audio_buffer = []
        self.buffer_lock = threading.Lock()
        self.running = False
        self._worker_thread = None
    
    def _do_export(self):
        """Export recorded segments if paths configured."""
        export_srt_path = self.args.get('export_srt')
        export_vtt_path = self.args.get('export_vtt')
        
        segments = self.timestamp_tracker.get_segments()
        if not segments:
            return
        
        if export_srt_path:
            try:
                export_srt(segments, export_srt_path)
                print(f"Exported {len(segments)} segments to SRT: {export_srt_path}")
            except Exception as e:
                print(f"Failed to export SRT: {e}")
        
        if export_vtt_path:
            try:
                export_vtt(segments, export_vtt_path)
                print(f"Exported {len(segments)} segments to VTT: {export_vtt_path}")
            except Exception as e:
                print(f"Failed to export VTT: {e}")
    
    def _init_discord_webhook(self):
        """Initialize Discord webhook from config or CLI args."""
        # Check CLI args first (highest priority)
        discord_url = self.args.get('discord_webhook')
        discord_no = self.args.get('no_discord_webhook', False)
        discord_dry = self.args.get('discord_dry_run', False)
        
        # If CLI says disable, skip entirely
        if discord_no:
            return
        
        # If CLI provides URL, use it
        if not discord_url:
            # Load from config file
            config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.planning', 'config.json')
            if os.path.exists(config_path):
                try:
                    with open(config_path, 'r', encoding='utf-8') as f:
                        cfg = json.load(f)
                    discord_cfg = cfg.get('discord_webhook', {})
                    if discord_cfg.get('enabled') and discord_cfg.get('url'):
                        discord_url = discord_cfg.get('url')
                        if not discord_dry:
                            discord_dry = discord_cfg.get('dry_run', False)
                except Exception as e:
                    print(f"[Discord] Failed to load config: {e}")
        
        # Initialize webhook if URL provided
        if discord_url:
            rate_limit = self.args.get('discord_rate_limit_ms', 200)
            self.discord_webhook = DiscordWebhook(
                webhook_url=discord_url,
                rate_limit_ms=rate_limit,
                dry_run=discord_dry
            )
            if discord_dry:
                print("[Discord] Dry-run mode enabled - will simulate sends")
            else:
                print(f"[Discord] Webhook configured: {discord_url[:50]}...")
    
    def run(self):
        # Setup signal handlers
        signal.signal(signal.SIGINT, self._signal_handler)
        
        # Step 1: Initialize audio capture object
        self.audio_capture = AudioCapture()
        
        # Step 2: List audio devices
        print("\n=== jt-whisper-amd ===")
        print("Step 1: Listing audio devices...")
        if HAS_SOUNDDEVICE:
            devices = self.audio_capture.list_devices()
            print(f"Found {len(devices)} audio devices")
            for i, dev in enumerate(devices):
                if isinstance(dev, dict):
                    print(f"  [{i}] {dev.get('name', 'Unknown')}")
        
        # Step 2: Determine device
        device = self.args.get('device')
        if device is None:
            # Try to find VB-Audio Cable or WASAPI loopback
            if HAS_SOUNDDEVICE:
                devices = sd.query_devices()
                for i, dev in enumerate(devices):
                    if isinstance(dev, dict):
                        name = dev.get('name', '').lower()
                        if 'cable' in name or 'loopback' in name or 'stereo mix' in name:
                            device = i
                            print(f"Found audio cable device: {i} - {dev.get('name')}")
                            break
        
        if device is None and HAS_SOUNDDEVICE:
            # Use default input
            default = sd.query_devices(kind='input')
            if default:
                device = default.get('default_input_device')
                print(f"Using default input device: {device}")
        
        # Step 3: Initialize whisper engine (prefer server mode for speed)
        print("\nStep 2: Initializing Whisper engine...")
        gpu = self.args.get('gpu', 0)

        server_ok = start_whisper_server(gpu=gpu)
        if server_ok:
            self.transcription_engine = WhisperServerEngine(gpu=gpu)
            if not self.transcription_engine.load():
                print("[run] whisper-server not reachable, falling back to subprocess")
                server_ok = False

        if not server_ok:
            print("[run] Using WhisperCppEngine (subprocess mode)")
            self.transcription_engine = WhisperCppEngine(
                model_size=self.args.get('model', WHISPER_MODEL),
                gpu=gpu
            )
            if not self.transcription_engine.load():
                print("Failed to load Whisper model, exiting")
                return 1

        # Step 4: Initialize translation engine (auto-detect backend, pre-warm)
        print("\nStep 3: Setting up translation engine...")
        self.translation_engine = TranslationEngine(
            llm_host=self.args.get('llm_host'),
            model=self.args.get('llm_model')
        )
        
        # Step 4b: Initialize Discord webhook (if configured)
        self._init_discord_webhook()
        
        # Step 5: Initialize PyQt6 overlay
        if HAS_PYQT6:
            print("\nStep 4: Starting subtitle overlay...")
            self.app = QApplication([])
            self.app.setQuitOnLastWindowClosed(False)
            
            cfg = {
                'opacity': 65,
                'click_through': False, # 改為 False 方便初次測試拖曳
                'font_preset': 'medium',
                'single_line': False
            }
            
            self.overlay = SubtitleOverlay(cfg)
            self.overlay.show()
            self.overlay.raise_()
        else:
            print("\nPyQt6 not available, subtitles will only print to console")
        
        # Step 6: Start audio capture
        print("\nStep 5: Starting audio capture...")
        
        if HAS_SOUNDDEVICE:
            self.audio_capture = AudioCapture(device=device)
            self.audio_buffer = []
            
            def audio_callback(audio_data):
                # audio_data is (frames, channels) numpy array
                if len(audio_data.shape) > 1 and audio_data.shape[1] > 1:
                    audio_data = audio_data[:, 0:1].mean(axis=1)
                
                # 直接儲存為 float32
                with self.buffer_lock:
                    self.audio_buffer.append(audio_data.flatten())
                    # 限制緩衝區大小 (約 20 秒音訊)
                    if len(self.audio_buffer) > 10:
                        self.audio_buffer.pop(0)
                
                # Debug: 印出音量大小
                rms = np.sqrt(np.mean(audio_data**2))
                if rms > 0.01:
                    print(f"Audio detected! RMS: {rms:.4f}")
            
            if not self.audio_capture.start(audio_callback):
                print("Failed to start audio capture")
        else:
            print("sounddevice not available, cannot capture audio")
            print("Install with: pip install sounddevice")
        
        # Step 7: Start processing loop
        self.running = True
        self._worker_thread = threading.Thread(target=self._processing_loop, daemon=True)
        self._worker_thread.start()
        print("\n=== Running ===")
        print("Press Ctrl+C to stop")
        if self.app:
            try:
                return self.app.exec()
            finally:
                self.running = False
        try:
            while self.running:
                time.sleep(0.1)
        except KeyboardInterrupt:
            print("\n\nStopping...")
            self.running = False
        
        # Cleanup - auto-export if paths configured
        if self.audio_capture:
            self.audio_capture.stop()
        
        self._do_export()
        
        return 0

    def _processing_loop(self):
        import numpy as np
        chunk_duration = self.args.get('chunk_duration', CHUNK_DURATION_SEC)
        while self.running:
            time.sleep(0.1)

            with self.buffer_lock:
                if not self.audio_buffer:
                    continue
                total_samples = sum(len(chunk) for chunk in self.audio_buffer)
                current_duration = total_samples / 16000
                if current_duration < chunk_duration:
                    continue
                audio_np = np.concatenate(self.audio_buffer)
                self.audio_buffer.clear()

            result = self.transcription_engine.transcribe(audio_np)
            if result and result.get('text'):
                src_text = result['text']
                detected_lang = result.get('language', 'en')
                print(f"\n[{detected_lang}] {src_text}")
                tgt_lang = 'zh' if detected_lang == 'en' else 'en'
                dst_text = self.translation_engine.translate(src_text, detected_lang, tgt_lang)
                if dst_text != src_text:
                    print(f"  → [{tgt_lang}] {dst_text}")
                
                # Add to timestamp tracker for export
                self.timestamp_tracker.add_segment(src_text, dst_text)
                
                if self.overlay:
                    self.overlay.update_subtitle(src_text, dst_text)
                
                # Send to Discord webhook if configured
                if self.discord_webhook:
                    self.discord_webhook.send_transcription(
                        source_lang=detected_lang,
                        source_text=src_text,
                        translated_text=dst_text if dst_text != src_text else None,
                        target_lang=tgt_lang
                    )
    
    def _signal_handler(self, signum, frame):
        print("\n\nReceived interrupt signal...")
        self._do_export()
        sys.exit(0)


# ============================================================
# Entry Point
# ============================================================
def main():
    parser = argparse.ArgumentParser(description='jt-whisper-amd: Real-time audio transcription + translation')
    parser.add_argument('--model', default=WHISPER_MODEL, help='Whisper model size')
    parser.add_argument('--device', type=int, default=None, help='Audio device index')
    parser.add_argument('--gpu', type=int, default=0, help='GPU index for whisper (default: 0)')
    parser.add_argument('--llm-host', default=None, help='LLM server host (auto-detect if omitted)')
    parser.add_argument('--llm-model', default=None, help='LLM model name (auto-detect if omitted)')
    parser.add_argument('--chunk-duration', type=int, default=CHUNK_DURATION_SEC, help='Audio chunk duration in seconds')
    parser.add_argument('--list-devices', action='store_true', help='List audio devices and exit')
    parser.add_argument('--no-server', action='store_true', help='Skip whisper-server, use subprocess mode')
    parser.add_argument('--export-srt', type=str, default=None, help='Export session to SRT file on exit')
    parser.add_argument('--export-vtt', type=str, default=None, help='Export session to VTT file on exit')
    parser.add_argument('--discord-webhook', type=str, default=None, help='Discord webhook URL for forwarding subtitles')
    parser.add_argument('--no-discord-webhook', action='store_true', help='Disable Discord webhook even if configured')
    parser.add_argument('--discord-dry-run', action='store_true', help='Simulate Discord webhook sending without actually sending')
    
    args = parser.parse_args()
    args_dict = vars(args)
    
    if args.list_devices:
        if HAS_SOUNDDEVICE:
            devices = sd.query_devices()
            for i, dev in enumerate(devices):
                if isinstance(dev, dict):
                    print(f"[{i}] {dev.get('name', 'Unknown')} - {dev.get('max_input_channels', 0)} channels")
        else:
            print("sounddevice not available")
        return 0
    
    app = JtWhisperApp(args_dict)
    return app.run()


if __name__ == "__main__":
    sys.exit(main())
