"""
Real-Time Bilingual Church Translation System - Server
======================================================
A Flask-SocketIO server that manages multiple simultaneous translation sessions,
integrates with Soniox Real-Time API, and broadcasts translations to connected clients.

Author: Church Translation System
License: MIT
"""


import os
import sys
import time
import json
import base64
import queue
import threading
import logging
import logging.handlers
import signal
from datetime import datetime, timedelta
from typing import Dict, Optional, Any
from collections import defaultdict

import pyaudio
from flask import Flask, render_template, send_from_directory, jsonify, request, redirect
from flask_socketio import SocketIO, emit, join_room, leave_room
from flask_cors import CORS

from dotenv import load_dotenv
import re

# Load the .env file
load_dotenv()

# Configure logging. Use DEBUG level only when DEBUG env var is true; otherwise reduce noise.
log_level = logging.DEBUG if os.getenv('DEBUG', 'false').lower() == 'true' else logging.WARNING
_log_format = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
_rotating_handler = logging.handlers.RotatingFileHandler(
    'translation_server.log',
    maxBytes=5 * 1024 * 1024,  # 5 MB per file
    backupCount=3               # Keep 3 backups = 15 MB max on disk
)
_rotating_handler.setFormatter(logging.Formatter(_log_format))
_stream_handler = logging.StreamHandler(sys.stdout)
_stream_handler.setFormatter(logging.Formatter(_log_format))
logging.basicConfig(level=log_level, handlers=[_stream_handler, _rotating_handler])
logger = logging.getLogger(__name__)

# ============================================================================
# CONFIGURATION
# ============================================================================

class Config:
    """Server configuration"""
    # Soniox API Configuration
    SONIOX_API_KEY = os.getenv('SONIOX_API_KEY', '')
    SONIOX_ENABLED = SONIOX_API_KEY != ''
    
    # Testing Mode (no audio, no Soniox)
    TESTING_MODE = os.getenv('TESTING_MODE', 'false').lower() == 'true'
    
    # Audio Configuration
    AUDIO_RATE = 16000 # Soniox requires 16kHz
    AUDIO_CHUNK = 1024
    AUDIO_CHANNELS = 1
    AUDIO_FORMAT = pyaudio.paInt16
    
    # Server Configuration
    HOST = '0.0.0.0'
    PORT = 5000        # HTTP - used by projector, personal, index
    PORT_HTTPS = 5443  # HTTPS - used by audio streamer (requires microphone)
    DEBUG = os.getenv('DEBUG', 'false').lower() == 'true'
    
    # Session Configuration
    MAX_SESSIONS = 10
    DEFAULT_SESSION_DURATION = 90  # minutes
    MAX_SESSION_HOURS = 8          # Auto-stop sessions older than this (prevents runaway memory)
    COUNCIL_PASSWORD = os.getenv('COUNCIL_PASSWORD', '')

    # Translation Language Configuration
    # Language A is always English. Language B is configurable.
    LANGUAGE_A = 'en'
    LANGUAGE_B = os.getenv('LANGUAGE_B', 'es')  # Default: Spanish

    # Soniox Text-to-Speech configuration
    TTS_ENABLED = os.getenv('TTS_ENABLED', 'true').lower() == 'true'
    TTS_VOICE = os.getenv('TTS_VOICE', 'Maya')
    TTS_VOICES = {
        'Adrian', 'Claire', 'Daniel', 'Emma', 'Grace', 'Jack',
        'Kenji', 'Maya', 'Mina', 'Nina', 'Noah', 'Owen','Duarte','349f9a4b-585c-4648-916f-62ebf8805cf4'
    }
    TTS_SAMPLE_RATE = 24000

    # Supported translation languages (Soniox 2-letter codes)
    SUPPORTED_LANGUAGES = ['zh', 'en', 'fr', 'it', 'ko', 'pt', 'es', 'vi','nl']


_VULGARITY_EN_RE = re.compile(
    r'\b(fuck|shit|damn|bastard|penis|ass|bitch|dick|piss)\b',
    re.IGNORECASE,
)
_VULGARITY_ES_RE = re.compile(
    r'\b(joder|mierda|maldita sea|cabron|pene|culo|perra|polla|meada)\b',
    re.IGNORECASE,
)


def _clean_translation_text(text: str) -> str:
    """Clean spacing and filter profanity using precompiled regexes."""
    if not text:
        return text
    text = _VULGARITY_EN_RE.sub('#$%!', text)
    text = _VULGARITY_ES_RE.sub('#$%!', text)
    return text.strip()


# ============================================================================
# SONIOX CLIENT (Real-Time Translation)
# ============================================================================

class SonioxClient:
    """
    Thread-safe client for Soniox Real-Time Speech-to-Text and Translation API.
    Handles audio streaming, receives translations, and broadcasts to clients.
    """
    
    # Real-time buffer sizing: 125 chunks * 1024 samples / 16kHz ~= 8 seconds max
    AUDIO_QUEUE_MAXSIZE = 125
    TTS_QUEUE_MAXSIZE = 12
    TTS_MAX_UTTERANCE_AGE_S = 15.0
    TTS_COALESCE_MAX_CHARS = 350

    def __init__(self, session_id: str, socketio_instance, testing_mode: bool = False,
                 language_b: str = 'es'):
        """
        Initialize Soniox client for a specific session.
        
        Args:
            session_id: Unique identifier for this translation session
            socketio_instance: Flask-SocketIO instance for broadcasting
            testing_mode: If True, generates dummy translations instead of using API
            language_b: The non-English translation language (e.g. 'es', 'zh', 'fr')
        """
        self.session_id = session_id
        self.socketio = socketio_instance
        self.testing_mode = testing_mode
        self.language_b = language_b
        
        # Thread-safe audio & TTS queues (sized for low-latency real-time streaming)
        self.audio_queue = queue.Queue(maxsize=self.AUDIO_QUEUE_MAXSIZE)
        self.tts_queue = queue.Queue(maxsize=self.TTS_QUEUE_MAXSIZE)
        self._audio_listeners = {}
        self._audio_listener_generations = defaultdict(int)
        self._audio_listener_lock = threading.Lock()

        # TTS adaptive pacing state (tracks estimated playback end time per target language)
        self._tts_playback_until = defaultdict(float)
        self._tts_pacing_lock = threading.Lock()
        self._tts_supports_reduce_silence = True

        # Optional reference to local AudioCapture for watchdog self-healing
        self.audio_capture = None
        
        # Control flags
        self.is_active = False
        self.should_stop = threading.Event()
        
        # Threading
        self.worker_thread: Optional[threading.Thread] = None
        self.tts_thread: Optional[threading.Thread] = None
        self._watchdog_timer: Optional[threading.Timer] = None
        self._tts_utterance_id = 0
        
        # Statistics & rate-limited warning tracking
        self.bytes_sent = 0
        self.results_received = 0
        self._dropped_audio_chunks = 0
        self._last_drop_log_time = 0.0
        self._last_capture_overflow_count = 0
        
        logger.info(f"[{self.session_id}] SonioxClient initialized (testing_mode={testing_mode}, language_b={language_b})")
    
    def start(self):
        """Start the Soniox client worker thread"""
        if self.is_active:
            logger.warning(f"[{self.session_id}] Already active")
            return
        
        self.is_active = True
        self.should_stop.clear()
        
        if self.testing_mode:
            self.worker_thread = threading.Thread(
                target=self._testing_worker, daemon=True,
                name=f"soniox-test-{self.session_id}")
        else:
            self.worker_thread = threading.Thread(
                target=self._soniox_worker, daemon=True,
                name=f"soniox-worker-{self.session_id}")
        
        self.worker_thread.start()
        if not self.testing_mode and Config.TTS_ENABLED and Config.SONIOX_ENABLED:
            self.tts_thread = threading.Thread(
                target=self._tts_worker, daemon=True,
                name=f"soniox-tts-{self.session_id}")
            self.tts_thread.start()
        logger.info(f"[{self.session_id}] Worker thread started")
        self._schedule_watchdog()
    
    def stop(self):
        """Stop the Soniox client gracefully"""
        logger.info(f"[{self.session_id}] Stopping...")
        self.is_active = False
        self.should_stop.set()
        try:
            self.tts_queue.put_nowait(None)
        except queue.Full:
            try:
                self.tts_queue.get_nowait()
                self.tts_queue.put_nowait(None)
            except (queue.Empty, queue.Full):
                pass

        # Cancel watchdog so it doesn't try to restart us after we stop
        if self._watchdog_timer:
            self._watchdog_timer.cancel()
            self._watchdog_timer = None
        
        if self.worker_thread and self.worker_thread.is_alive():
            self.worker_thread.join(timeout=5)
        if self.tts_thread and self.tts_thread.is_alive():
            self.tts_thread.join(timeout=5)
        
        logger.info(f"[{self.session_id}] Stopped. Stats: {self.bytes_sent} bytes sent, {self.results_received} results received")

    # -----------------------------------------------------------------------
    # Watchdog — detects dead STT/TTS threads or stalled local audio capture
    # -----------------------------------------------------------------------
    def _schedule_watchdog(self, interval: int = 15):
        """Schedule a watchdog check after `interval` seconds."""
        if self.should_stop.is_set():
            return
        self._watchdog_timer = threading.Timer(interval, self._watchdog_check)
        self._watchdog_timer.daemon = True
        self._watchdog_timer.start()

    def _watchdog_check(self):
        """Restart dead worker threads or stalled local AudioCapture automatically."""
        if self.should_stop.is_set():
            return
        try:
            if self.worker_thread and not self.worker_thread.is_alive():
                logger.warning(f"[{self.session_id}] Worker thread died unexpectedly — restarting")
                self._broadcast_error("Translation worker restarting after unexpected failure")
                if self.testing_mode:
                    self.worker_thread = threading.Thread(
                        target=self._testing_worker, daemon=True,
                        name=f"soniox-test-{self.session_id}")
                else:
                    self.worker_thread = threading.Thread(
                        target=self._soniox_worker, daemon=True,
                        name=f"soniox-worker-{self.session_id}")
                self.worker_thread.start()
                logger.info(f"[{self.session_id}] Worker thread restarted by watchdog")

            if (not self.testing_mode and Config.TTS_ENABLED and Config.SONIOX_ENABLED
                    and self.tts_thread and not self.tts_thread.is_alive()):
                logger.warning(f"[{self.session_id}] TTS thread died unexpectedly — restarting")
                self.tts_thread = threading.Thread(
                    target=self._tts_worker, daemon=True,
                    name=f"soniox-tts-{self.session_id}")
                self.tts_thread.start()
                logger.info(f"[{self.session_id}] TTS thread restarted by watchdog")

            if self.audio_capture is not None:
                overflow_delta = self.audio_capture.overflow_count - self._last_capture_overflow_count
                if overflow_delta > 0:
                    self._last_capture_overflow_count = self.audio_capture.overflow_count
                    logger.warning(
                        f"[{self.session_id}] Local audio input reported {overflow_delta} buffer overflow(s)"
                    )
                if not self.audio_capture.is_healthy():
                    logger.warning(f"[{self.session_id}] Local audio capture stalled — restarting capture stream")
                    self._drain_audio_queue(keep_latest=0)
                    if not self.audio_capture.restart():
                        logger.error(f"[{self.session_id}] Local audio capture restart failed; will retry on next watchdog tick")
        except Exception as exc:
            logger.error(f"[{self.session_id}] Watchdog error: {exc}", exc_info=True)
        # Re-schedule the next check
        self._schedule_watchdog()

    def _drain_audio_queue(self, keep_latest: int = 0) -> int:
        """
        Discard stale buffered audio chunks (optionally preserving the newest `keep_latest`
        chunks) so Soniox reconnects resume live instead of bursting old audio.
        """
        drained = []
        while True:
            try:
                drained.append(self.audio_queue.get_nowait())
            except queue.Empty:
                break
        if keep_latest > 0 and drained:
            for chunk in drained[-keep_latest:]:
                try:
                    self.audio_queue.put_nowait(chunk)
                except queue.Full:
                    break
            return max(0, len(drained) - keep_latest)
        return len(drained)
    
    def add_audio(self, audio_chunk: bytes):
        """
        Add audio chunk to processing queue (thread-safe, non-blocking).
        
        Args:
            audio_chunk: Raw audio bytes (16kHz, 16-bit PCM)
        """
        try:
            self.audio_queue.put_nowait(audio_chunk)
        except queue.Full:
            # Queue is full (e.g. during brief reconnect). Discard oldest chunk.
            try:
                self.audio_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.audio_queue.put_nowait(audio_chunk)
            except queue.Full:
                pass
            self._dropped_audio_chunks += 1
            now = time.monotonic()
            if now - self._last_drop_log_time >= 10.0:
                self._last_drop_log_time = now
                dropped = self._dropped_audio_chunks
                self._dropped_audio_chunks = 0
                logger.warning(f"[{self.session_id}] Audio queue full, dropped {dropped} oldest chunk(s)")
    
    def _testing_worker(self):
        """
        Testing mode worker - generates dummy bilingual translations
        for testing without Soniox API or real audio.
        """
        logger.info(f"[{self.session_id}] Testing worker started")
        
        # Sample phrases for testing
        test_phrases = [
            {
                "original_lang": "en",
                "original_text": "Welcome to our church service today.",
                "translated_text": "Bienvenidos a nuestro servicio de iglesia hoy."
            },
            {
                "original_lang": "en",
                "original_text": "Let us pray together.",
                "translated_text": "Oremos juntos."
            },
            {
                "original_lang": "es",
                "original_text": "La paz de Cristo esté con ustedes.",
                "translated_text": "The peace of Christ be with you."
            },
            {
                "original_lang": "en",
                "original_text": "We gather here in faith and fellowship.",
                "translated_text": "Nos reunimos aquí en fe y compañerismo."
            },
            {
                "original_lang": "es",
                "original_text": "Dios les bendiga a todos.",
                "translated_text": "God bless you all."
            },
            {
                "original_lang": "en",
                "original_text": "Today's scripture reading is from the book of John.",
                "translated_text": "La lectura de las escrituras de hoy es del libro de Juan."
            },
        ]
        
        phrase_index = 0
        word_index = 0
        
        try:
            while not self.should_stop.is_set():
                # Simulate progressive word-by-word updates
                current_phrase = test_phrases[phrase_index]
                original_words = current_phrase["original_text"].split()
                translated_words = current_phrase["translated_text"].split()
                
                # Send partial (non-final) update
                if word_index < len(original_words):
                    partial_original = " ".join(original_words[:word_index + 1])
                    partial_translated = " ".join(translated_words[:min(word_index + 1, len(translated_words))])
                    
                    self._broadcast_translation(
                        original_lang=current_phrase["original_lang"],
                        original_text=partial_original,
                        translated_text=partial_translated,
                        is_final=False
                    )
                    
                    word_index += 1
                    time.sleep(0.3)  # Simulate speech rate
                else:
                    # Send final update
                    self._broadcast_translation(
                        original_lang=current_phrase["original_lang"],
                        original_text=current_phrase["original_text"],
                        translated_text=current_phrase["translated_text"],
                        is_final=True
                    )
                    
                    # Move to next phrase
                    phrase_index = (phrase_index + 1) % len(test_phrases)
                    word_index = 0
                    time.sleep(2.5)  # Pause between phrases
                    
        except Exception as e:
            logger.error(f"[{self.session_id}] Testing worker error: {e}", exc_info=True)
        finally:
            logger.info(f"[{self.session_id}] Testing worker stopped")

    def _queue_tts(self, original_lang: str, translated_text: str):
        """Queue one finalized translated utterance for personal-device audio."""
        if not translated_text or original_lang not in (Config.LANGUAGE_A, self.language_b):
            return

        target_language = self.language_b if original_lang == Config.LANGUAGE_A else Config.LANGUAGE_A
        listener_count, generation = self.audio_listener_state(target_language)
        if listener_count == 0:
            return

        self._tts_utterance_id += 1
        item = (self._tts_utterance_id, target_language, translated_text, generation, time.monotonic())
        try:
            self.tts_queue.put_nowait(item)
        except queue.Full:
            try:
                self.tts_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.tts_queue.put_nowait(item)
                logger.warning(f"[{self.session_id}] TTS queue full, dropping oldest utterance")
            except queue.Full:
                pass

    @staticmethod
    def audio_listener_room(session_id: str, target_language: str) -> str:
        return f"{session_id}:tts:{target_language}"

    def set_audio_listener(self, socket_id: str, target_language: Optional[str]):
        """Register or remove a socket's active translated-audio subscription."""
        if target_language not in (None, Config.LANGUAGE_A, self.language_b):
            return False, None

        reset_languages = []
        with self._audio_listener_lock:
            previous_language = self._audio_listeners.get(socket_id)
            if previous_language == target_language:
                return True, previous_language

            previous_counts = {
                language: sum(value == language for value in self._audio_listeners.values())
                for language in {previous_language, target_language} - {None}
            }
            if previous_language:
                self._audio_listeners.pop(socket_id, None)
            if target_language:
                self._audio_listeners[socket_id] = target_language

            for language, previous_count in previous_counts.items():
                current_count = sum(value == language for value in self._audio_listeners.values())
                if (previous_count == 0) != (current_count == 0):
                    self._audio_listener_generations[language] += 1
                if current_count == 0:
                    reset_languages.append(language)

        if reset_languages:
            with self._tts_pacing_lock:
                for language in reset_languages:
                    self._tts_playback_until[language] = 0.0

        return True, previous_language

    def remove_audio_listener(self, socket_id: str):
        _, previous_language = self.set_audio_listener(socket_id, None)
        return previous_language

    def clear_audio_listeners(self):
        with self._audio_listener_lock:
            listeners = list(self._audio_listeners.items())
            for _, language in listeners:
                self._audio_listener_generations[language] += 1
            self._audio_listeners.clear()
        with self._tts_pacing_lock:
            self._tts_playback_until.clear()
        return listeners

    def audio_listener_state(self, target_language: str):
        with self._audio_listener_lock:
            count = sum(language == target_language for language in self._audio_listeners.values())
            generation = self._audio_listener_generations[target_language]
            return count, generation

    def total_audio_listeners(self) -> int:
        with self._audio_listener_lock:
            return len(self._audio_listeners)

    def has_current_audio_listener(self, target_language: str, generation: int) -> bool:
        count, current_generation = self.audio_listener_state(target_language)
        return count > 0 and current_generation == generation

    def _compute_tts_pacing(self, target_language: str, queued_at: float, pending_count: int = 0):
        """
        Choose adaptive Soniox TTS speaking speed (1.0 - 1.3) and silence reduction
        based on estimated listener playback backlog, utterance age, and queue depth.
        """
        now = time.monotonic()
        with self._tts_pacing_lock:
            playback_backlog_s = max(0.0, self._tts_playback_until[target_language] - now)
        utterance_age_s = max(0.0, now - queued_at)
        effective_lag_s = playback_backlog_s + utterance_age_s + (pending_count * 1.0)

        if effective_lag_s >= 8.0:
            return 1.3, True
        if effective_lag_s >= 4.5:
            return 1.2, True
        if effective_lag_s >= 2.0:
            return 1.1, False
        return 1.0, False

    def _record_tts_audio_duration(self, target_language: str, pcm_byte_count: int):
        """Advance estimated listener playback end time for `target_language`."""
        if pcm_byte_count <= 0:
            return
        # pcm_s16le mono => 2 bytes per sample
        duration_s = pcm_byte_count / float(Config.TTS_SAMPLE_RATE * 2)
        now = time.monotonic()
        with self._tts_pacing_lock:
            current_end = self._tts_playback_until[target_language]
            self._tts_playback_until[target_language] = max(now, current_end) + duration_s

    def _drain_stale_tts_queue(self, deferred_items: list):
        """Discard utterances older than TTS_MAX_UTTERANCE_AGE_S so TTS stays near-live."""
        now = time.monotonic()
        kept = []
        dropped = 0
        for item in deferred_items:
            if item is None:
                kept.append(item)
                continue
            if now - item[4] <= self.TTS_MAX_UTTERANCE_AGE_S:
                kept.append(item)
            else:
                dropped += 1
        deferred_items[:] = kept

        requeue = []
        while True:
            try:
                item = self.tts_queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                requeue.append(None)
                break
            if now - item[4] <= self.TTS_MAX_UTTERANCE_AGE_S:
                requeue.append(item)
            else:
                dropped += 1
        for item in requeue:
            try:
                self.tts_queue.put_nowait(item)
            except queue.Full:
                break
        if dropped:
            logger.warning(f"[{self.session_id}] Dropped {dropped} stale TTS utterance(s) to stay live")

    def _coalesce_tts_item(self, first_item, deferred_items: list):
        """
        Merge consecutive queued utterances for the same language and listener generation
        to reduce stream setup overhead and keep fast speakers caught up.
        """
        utterance_id, target_language, text, generation, queued_at = first_item
        parts = [text.strip()]
        total_len = len(parts[0])
        now = time.monotonic()

        while total_len < self.TTS_COALESCE_MAX_CHARS:
            if deferred_items:
                next_item = deferred_items.pop(0)
            else:
                try:
                    next_item = self.tts_queue.get_nowait()
                except queue.Empty:
                    break

            if next_item is None:
                deferred_items.insert(0, None)
                break

            next_id, next_lang, next_text, next_gen, next_queued_at = next_item
            if now - next_queued_at > self.TTS_MAX_UTTERANCE_AGE_S:
                continue
            if next_lang != target_language or next_gen != generation:
                deferred_items.insert(0, next_item)
                break

            cleaned = next_text.strip()
            if not cleaned:
                continue
            if total_len + 1 + len(cleaned) > self.TTS_COALESCE_MAX_CHARS:
                deferred_items.insert(0, next_item)
                break

            parts.append(cleaned)
            total_len += 1 + len(cleaned)
            utterance_id = next_id
            # Track the newest timestamp's age while keeping lag awareness
            queued_at = min(queued_at, next_queued_at)

        return (utterance_id, target_language, " ".join(parts), generation, queued_at)

    def _tts_worker(self):
        """Synthesize finalized translations and broadcast binary audio chunks."""
        try:
            from websockets.sync.client import connect
            from websockets.exceptions import ConnectionClosed
        except ImportError:
            logger.warning(f"[{self.session_id}] TTS disabled: websockets library unavailable")
            return

        tts_url = "wss://tts-rt.soniox.com/tts-websocket"
        auth_headers = {'Authorization': f'Bearer {Config.SONIOX_API_KEY}'}
        deferred_items = []
        backoff = 1.0

        def next_item(timeout: float):
            if deferred_items:
                return deferred_items.pop(0)
            return self.tts_queue.get(timeout=timeout)

        while not self.should_stop.is_set():
            # Wait for an actual utterance before opening a Soniox TTS WebSocket
            pending_first = None
            while not self.should_stop.is_set() and pending_first is None:
                try:
                    candidate = next_item(timeout=0.5)
                except queue.Empty:
                    continue
                if candidate is None:
                    return
                _, target_language, _, generation, queued_at = candidate
                if not self.has_current_audio_listener(target_language, generation):
                    continue
                if time.monotonic() - queued_at > self.TTS_MAX_UTTERANCE_AGE_S:
                    continue
                pending_first = candidate

            if self.should_stop.is_set() or pending_first is None:
                return

            try:
                with connect(
                    tts_url,
                    additional_headers=auth_headers,
                    open_timeout=10,
                    close_timeout=5,
                    ping_interval=20,
                    ping_timeout=15,
                ) as ws:
                    backoff = 1.0
                    last_activity = time.monotonic()
                    last_keepalive = last_activity
                    item = pending_first

                    while not self.should_stop.is_set():
                        if item is None:
                            try:
                                item = next_item(timeout=0.5)
                            except queue.Empty:
                                now = time.monotonic()
                                if self.total_audio_listeners() == 0 and now - last_activity >= 30.0:
                                    # Close idle WebSocket when nobody is listening
                                    break
                                if now - last_keepalive >= 20.0:
                                    ws.send(json.dumps({'keep_alive': True}))
                                    last_keepalive = now
                                continue
                            if item is None:
                                return

                        current_item = item
                        item = None

                        utterance_id, target_language, text, generation, queued_at = current_item
                        if not self.has_current_audio_listener(target_language, generation):
                            continue
                        if time.monotonic() - queued_at > self.TTS_MAX_UTTERANCE_AGE_S:
                            logger.warning(f"[{self.session_id}] Skipping stale TTS utterance {utterance_id}")
                            continue

                        utterance_id, target_language, text, generation, queued_at = self._coalesce_tts_item(
                            current_item, deferred_items
                        )

                        voice = Config.TTS_VOICE
                        if voice not in Config.TTS_VOICES:
                            logger.warning(
                                f"[{self.session_id}] Unsupported TTS_VOICE '{voice}'; falling back to Maya"
                            )
                            voice = 'Maya'

                        pending_count = self.tts_queue.qsize() + len(deferred_items)
                        speed, want_reduce_silence = self._compute_tts_pacing(
                            target_language, queued_at, pending_count=pending_count
                        )

                        # Allow one automatic retry without reduce_silence if Soniox rejects it
                        for attempt in range(2):
                            use_reduce_silence = want_reduce_silence and self._tts_supports_reduce_silence
                            stream_id = f"{self.session_id}-{utterance_id}-{attempt}"
                            stream_config = {
                                "stream_id": stream_id,
                                "model": "tts-rt-v2",
                                "voice": voice,
                                "language": target_language,
                                "audio_format": "pcm_s16le",
                                "sample_rate": Config.TTS_SAMPLE_RATE,
                                "speed": speed,
                            }
                            if use_reduce_silence:
                                stream_config["reduce_silence"] = True

                            ws.send(json.dumps(stream_config))
                            ws.send(json.dumps({
                                "stream_id": stream_id,
                                "text": text,
                                "text_end": True,
                            }))
                            last_activity = time.monotonic()
                            last_keepalive = last_activity

                            retry_without_silence_reduction = False
                            while not self.should_stop.is_set():
                                raw_msg = ws.recv(timeout=15.0)
                                response = json.loads(raw_msg)
                                resp_stream_id = response.get('stream_id')
                                if resp_stream_id and resp_stream_id != stream_id:
                                    continue

                                if response.get('error_code') is not None:
                                    err_msg = response.get('error_message', 'Unknown error')
                                    logger.warning(
                                        f"[{self.session_id}] TTS error {response['error_code']}: {err_msg}"
                                    )
                                    # Drain matching terminated event so next stream stays in sync
                                    if not response.get('terminated'):
                                        drain_deadline = time.monotonic() + 2.0
                                        while time.monotonic() < drain_deadline:
                                            try:
                                                tail = json.loads(ws.recv(timeout=0.5))
                                                if tail.get('stream_id') in (None, stream_id) and tail.get('terminated'):
                                                    break
                                            except TimeoutError:
                                                break
                                    if use_reduce_silence and 'silence' in err_msg.lower() and attempt == 0:
                                        logger.warning(
                                            f"[{self.session_id}] Disabling reduce_silence for TTS and retrying"
                                        )
                                        self._tts_supports_reduce_silence = False
                                        retry_without_silence_reduction = True
                                    else:
                                        self._broadcast_error(f"TTS {response['error_code']}: {err_msg}")
                                    break

                                audio_b64 = response.get('audio')
                                if audio_b64:
                                    audio_bytes = base64.b64decode(audio_b64)
                                    if self.has_current_audio_listener(target_language, generation):
                                        self._record_tts_audio_duration(target_language, len(audio_bytes))
                                        self.socketio.emit('tts_audio', {
                                            'session_id': self.session_id,
                                            'target_language': target_language,
                                            'utterance_id': utterance_id,
                                            'sample_rate': Config.TTS_SAMPLE_RATE,
                                            'speed': speed,
                                            'audio': audio_bytes,
                                        }, room=self.audio_listener_room(self.session_id, target_language))

                                if response.get('terminated'):
                                    break

                            last_activity = time.monotonic()
                            last_keepalive = last_activity
                            if not retry_without_silence_reduction:
                                break
            except TimeoutError:
                if not self.should_stop.is_set():
                    logger.warning(f"[{self.session_id}] TTS stream timed out waiting for Soniox; reconnecting")
                    self._drain_stale_tts_queue(deferred_items)
            except ConnectionClosed:
                if not self.should_stop.is_set():
                    logger.warning(f"[{self.session_id}] TTS connection closed; reconnecting")
                    self._drain_stale_tts_queue(deferred_items)
            except Exception as e:
                if not self.should_stop.is_set():
                    logger.error(f"[{self.session_id}] TTS worker error: {e}", exc_info=True)
                    self._drain_stale_tts_queue(deferred_items)
                    self.should_stop.wait(backoff)
                    backoff = min(backoff * 2.0, 8.0)
    
    def _soniox_worker(self):
        """
        Production worker - connects to Soniox WebSocket API and processes real audio.
        """
        logger.info(f"[{self.session_id}] Soniox worker started")
        
        if not Config.SONIOX_API_KEY:
            logger.error(f"[{self.session_id}] SONIOX_API_KEY not set!")
            if hasattr(self, '_broadcast_error'):
                self._broadcast_error("API key not configured")
            return
        
        try:
            from websockets.sync.client import connect
            from websockets.exceptions import ConnectionClosedOK, ConnectionClosedError
        except ImportError as e:
            logger.error(f"[{self.session_id}] Missing required library: {e}")
            logger.error(f"[{self.session_id}] Install with: pip install websockets")
            if hasattr(self, '_broadcast_error'):
                self._broadcast_error("WebSocket library not installed")
            return
            
        SONIOX_WEBSOCKET_URL = "wss://stt-rt.soniox.com/transcribe-websocket"
        backoff = 1.0
        
        while not self.should_stop.is_set():
            try:
                # Configure transcription with translation
                # Two-way translation: English <-> Spanish
                config = {
                    "api_key": Config.SONIOX_API_KEY,
                    "model": "stt-rt-v5",
                    
                    # Enable language identification and hints
                    "language_hints": [Config.LANGUAGE_A, self.language_b],
                    "enable_language_identification": True,
                    
                    # Two-way translation between English and the configured language
                    "translation": {
                        "type": "two_way",
                        "language_a": Config.LANGUAGE_A,
                        "language_b": self.language_b,
                    },
                    
                    # Audio format - raw PCM 16-bit
                    "audio_format": "pcm_s16le",
                    "sample_rate": Config.AUDIO_RATE,
                    "num_channels": Config.AUDIO_CHANNELS,
                    
                    "context": {
                        "general": [
                            {"key": "organization", "value": "LDS Church"},
                        ],
                    "text": "These are lessons and sermons for the Church of Jesus Christ of Latter-day Saints. The content includes religious teachings, scriptures, and guidance for members of the church. The tone is spiritual, reverent and sometimes humorous, but never crude or vulgar. People may talk about hell or damnation in a religious context.",
                    "terms": [
                        "priesthood",
                        "prophet",
                        "Mormon",
                        "Latter-day",
                        "Moroni",
                        "Nephi",
                        "Alma",
                        "Mosiah",
                        "Lamanites",
                        "Nephites"
                    ],
                    "translation_terms": [
                        # English -> Spanish
                        {"source": "Stake", "target": "Estaca"},
                        {"source": "Ward", "target": "Barrio"},
                        {"source": "Ward Council", "target": "Consejo de barrio"},
                        {"source": "Stake Council", "target": "Consejo de estaca"},
                        {"source": "Branch", "target": "Rama"},
                        {"source": "District", "target": "Distrito"},
                        {"source": "Sacrament", "target": "Santa Cena"},
                        {"source": "Sacrament Meeting", "target": "Reunión Sacramental"},
                        {"source": "Relief Society", "target": "Sociedad de Socorro"},
                        {"source": "Elders Quorum", "target": "Quórum de élderes"},
                        {"source": "Primary", "target": "Primaria"},
                        {"source": "Sunday School", "target": "Escuela Dominical"},
                        {"source": "Young Men", "target": "Hombres Jóvenes"},
                        {"source": "Young Women", "target": "Mujeres Jóvenes"},
                        {"source": "Bishop", "target": "Obispo"},
                        {"source": "Bishopric", "target": "Obispado"},
                        {"source": "Stake President", "target": "Presidente de estaca"},
                        {"source": "High Council", "target": "Sumo Consejo"},
                        {"source": "Priesthood", "target": "Sacerdocio"},
                        {"source": "Aaronic Priesthood", "target": "Sacerdocio Aarónico"},
                        {"source": "Melchizedek Priesthood", "target": "Sacerdocio de Melquisedec"},
                        {"source": "Deacon", "target": "Diácono"},
                        {"source": "Teacher", "target": "Maestro"},
                        {"source": "Priest", "target": "Presbítero"},
                        {"source": "Elder", "target": "Élder"},
                        {"source": "High Priest", "target": "Sumo Sacerdote"},
                        {"source": "Seventy", "target": "Setenta"},
                        {"source": "Apostle", "target": "Apóstol"},
                        {"source": "Prophet", "target": "Profeta"},
                        {"source": "General Conference", "target": "Conferencia General"},
                        {"source": "Endowment", "target": "Investidura"},
                        {"source": "Sealing", "target": "Sellamiento"},
                        {"source": "Tithing", "target": "Diezmo"},
                        {"source": "Fast Offering", "target": "Ofrenda de ayuno"},
                        {"source": "Fast Sunday", "target": "Domingo de ayuno"},
                        {"source": "Testimony", "target": "Testimonio"},
                        {"source": "Testimony Meeting", "target": "Reunión de testimonios"},
                        {"source": "Calling", "target": "Llamamiento"},
                        {"source": "Release", "target": "Relevo"},
                        {"source": "Sustaining", "target": "Sostenimiento"},
                        {"source": "Set apart", "target": "Apartar"},
                        {"source": "Gospel", "target": "Evangelio"},
                        {"source": "Atonement", "target": "Expiación"},
                        {"source": "Covenant", "target": "Convenio"},
                        {"source": "Ordinance", "target": "Ordenanza"},
                        {"source": "Temple", "target": "Templo"},
                        {"source": "Meetinghouse", "target": "Centro de reuniones"},
                        {"source": "Chapel", "target": "Capilla"},
                        {"source": "Family History", "target": "Historia Familiar"},
                        {"source": "Missionary", "target": "Misionero"},
                        {"source": "Seminary", "target": "Seminario"},
                        {"source": "Institute", "target": "Instituto"},
                        {"source": "Book of Mormon", "target": "Libro de Mormón"},
                        {"source": "Doctrine and Covenants", "target": "Doctrina y Convenios"},
                        {"source": "Pearl of Great Price", "target": "Perla de Gran Precio"},
                        {"source": "Come, Follow Me", "target": "Ven, sígueme"},
                        {"source": "Ministering", "target": "Ministración"},
                        {"source": "Patriarchal Blessing", "target": "Bendición Patriarcal"},
                        
                        # Spanish -> English
                        {"source": "Estaca", "target": "Stake"},
                        {"source": "Barrio", "target": "Ward"},
                        {"source": "Consejo de barrio", "target": "Ward Council"},
                        {"source": "Consejo de estaca", "target": "Stake Council"},
                        {"source": "Rama", "target": "Branch"},
                        {"source": "Distrito", "target": "District"},
                        {"source": "Santa Cena", "target": "Sacrament"},
                        {"source": "Reunión Sacramental", "target": "Sacrament Meeting"},
                        {"source": "Sociedad de Socorro", "target": "Relief Society"},
                        {"source": "Quórum de élderes", "target": "Elders Quorum"},
                        {"source": "Primaria", "target": "Primary"},
                        {"source": "Escuela Dominical", "target": "Sunday School"},
                        {"source": "Hombres Jóvenes", "target": "Young Men"},
                        {"source": "Mujeres Jóvenes", "target": "Young Women"},
                        {"source": "Obispo", "target": "Bishop"},
                        {"source": "Obispado", "target": "Bishopric"},
                        {"source": "Presidente de estaca", "target": "Stake President"},
                        {"source": "Sumo Consejo", "target": "High Council"},
                        {"source": "Sacerdocio", "target": "Priesthood"},
                        {"source": "Sacerdocio Aarónico", "target": "Aaronic Priesthood"},
                        {"source": "Sacerdocio de Melquisedec", "target": "Melchizedek Priesthood"},
                        {"source": "Diácono", "target": "Deacon"},
                        {"source": "Maestro", "target": "Teacher"},
                        {"source": "Presbítero", "target": "Priest"},
                        {"source": "Élder", "target": "Elder"},
                        {"source": "Sumo Sacerdote", "target": "High Priest"},
                        {"source": "Setenta", "target": "Seventy"},
                        {"source": "Apóstol", "target": "Apostle"},
                        {"source": "Profeta", "target": "Prophet"},
                        {"source": "Conferencia General", "target": "General Conference"},
                        {"source": "Investidura", "target": "Endowment"},
                        {"source": "Sellamiento", "target": "Sealing"},
                        {"source": "Diezmo", "target": "Tithing"},
                        {"source": "Ofrenda de ayuno", "target": "Fast Offering"},
                        {"source": "Domingo de ayuno", "target": "Fast Sunday"},
                        {"source": "Testimonio", "target": "Testimony"},
                        {"source": "Reunión de testimonios", "target": "Testimony Meeting"},
                        {"source": "Llamamiento", "target": "Calling"},
                        {"source": "Relevo", "target": "Release"},
                        {"source": "Sostenimiento", "target": "Sustaining"},
                        {"source": "Apartar", "target": "Set apart"},
                        {"source": "Evangelio", "target": "Gospel"},
                        {"source": "Expiación", "target": "Atonement"},
                        {"source": "Convenio", "target": "Covenant"},
                        {"source": "Ordenanza", "target": "Ordinance"},
                        {"source": "Templo", "target": "Temple"},
                        {"source": "Centro de reuniones", "target": "Meetinghouse"},
                        {"source": "Capilla", "target": "Chapel"},
                        {"source": "Historia Familiar", "target": "Family History"},
                        {"source": "Misionero", "target": "Missionary"},
                        {"source": "Seminario", "target": "Seminary"},
                        {"source": "Instituto", "target": "Institute"},
                        {"source": "Libro de Mormón", "target": "Book of Mormon"},
                        {"source": "Doctrina y Convenios", "target": "Doctrine and Covenants"},
                        {"source": "Perla de Gran Precio", "target": "Pearl of Great Price"},
                        {"source": "Ven, sígueme", "target": "Come, Follow Me"},
                        {"source": "Ministración", "target": "Ministering"},
                        {"source": "Bendición Patriarcal", "target": "Patriarchal Blessing"}
                        ]
                    }
                }
                
                # Discard stale buffered audio before opening a new Soniox connection
                # so reconnects resume live instead of bursting old audio into Soniox.
                dropped_stale = self._drain_audio_queue(keep_latest=4)
                if dropped_stale:
                    logger.info(f"[{self.session_id}] Drained {dropped_stale} stale audio chunk(s) before connecting")

                # Connect to WebSocket (with explicit timeouts and ping/pong heartbeats)
                with connect(
                    SONIOX_WEBSOCKET_URL,
                    open_timeout=10,
                    close_timeout=5,
                    ping_interval=20,
                    ping_timeout=15,
                ) as ws:
                    logger.info(f"[{self.session_id}] Connected to Soniox API")
                    connected_at = time.monotonic()

                    # Send configuration first
                    ws.send(json.dumps(config))

                    # Per-connection close signal (NEVER set self.should_stop on a WS error!)
                    conn_closed = threading.Event()

                    # Start audio streaming thread
                    def stream_audio():
                        last_sent_at = time.monotonic()
                        try:
                            while not self.should_stop.is_set() and not conn_closed.is_set():
                                try:
                                    chunk = self.audio_queue.get(timeout=0.1)
                                    if chunk:
                                        ws.send(chunk)
                                        self.bytes_sent += len(chunk)
                                        last_sent_at = time.monotonic()
                                except queue.Empty:
                                    # Send STT keepalive during silent/paused periods so Soniox
                                    # doesn't drop the session after its 20s idle timeout.
                                    now = time.monotonic()
                                    if now - last_sent_at >= 10.0:
                                        ws.send(json.dumps({"type": "keepalive"}))
                                        last_sent_at = now
                                    continue
                        except (ConnectionClosedOK, ConnectionClosedError) as e:
                            logger.warning(f"[{self.session_id}] WebSocket closed while sending audio: {e}")
                            conn_closed.set()
                        except Exception as e:
                            logger.error(f"[{self.session_id}] Audio streaming error: {e}", exc_info=True)
                            conn_closed.set()
                        finally:
                            # Only signal end-of-audio on graceful session shutdown
                            if self.should_stop.is_set() and not conn_closed.is_set():
                                try:
                                    ws.send("")
                                    logger.info(f"[{self.session_id}] Sent end-of-audio signal")
                                except Exception:
                                    pass

                    audio_thread = threading.Thread(
                        target=stream_audio,
                        daemon=True,
                        name=f"soniox-audio-{self.session_id}",
                    )
                    audio_thread.start()

                    # Process responses
                    # Track tokens by language for aggregation
                    current_language = None
                    last_final_orig = None
                    last_final_trans = None

                    try:
                        while not self.should_stop.is_set() and not conn_closed.is_set():
                            try:
                                message = ws.recv(timeout=0.25)
                                response = json.loads(message)

                                # Check for errors
                                if response.get('error_code') is not None:
                                    error_msg = f"{response['error_code']}: {response.get('error_message', 'Unknown error')}"
                                    logger.error(f"[{self.session_id}] Soniox error: {error_msg}")
                                    if hasattr(self, '_broadcast_error'):
                                        self._broadcast_error(error_msg)
                                    conn_closed.set()
                                    break
                                # Process tokens
                                tokens = response.get('tokens', [])
                                if tokens:
                                    self.results_received += 1
                                    backoff = 1.0

                                    # Separate original and translated tokens
                                    original_tokens = []
                                    translated_tokens = []
                                    packet_source_languages = []

                                    logger.debug(f"[{self.session_id}] Tokens: {tokens}")
                                    for token in tokens:
                                        text = token.get('text', '')
                                        language = token.get('language', 'en')
                                        translation_status = token.get('translation_status', 'none')

                                        if not text or text in ['<end>', '<fin>']:
                                            continue

                                        if translation_status == 'translation':
                                            translated_tokens.append(token)
                                            source_language = token.get('source_language')
                                            if source_language:
                                                packet_source_languages.append(source_language)
                                        elif translation_status == 'original' or translation_status == 'none':
                                            original_tokens.append(token)
                                            if language:
                                                current_language = language

                                    if packet_source_languages:
                                        current_language = packet_source_languages[0]

                                    logger.debug(
                                        f"[{self.session_id}] Token grouping: "
                                        f"original_languages={[t.get('language') for t in original_tokens]}, "
                                        f"translation_sources={packet_source_languages}, "
                                        f"original_final={any(t.get('is_final') for t in original_tokens)}, "
                                        f"translation_final={any(t.get('is_final') for t in translated_tokens)}, "
                                        f"selected_source={current_language}"
                                    )

                                    # Determine if the phrase is fully final
                                    has_orig_final = any(t.get('is_final') for t in original_tokens)
                                    has_trans_final = any(t.get('is_final') for t in translated_tokens)

                                    is_fully_final = False
                                    if original_tokens and translated_tokens:
                                        is_fully_final = has_orig_final and has_trans_final
                                    elif original_tokens:
                                        is_fully_final = has_orig_final
                                    elif translated_tokens:
                                        is_fully_final = has_trans_final

                                    # Build text from tokens by concatenating token texts
                                    # (tokens may already contain leading/trailing spaces).
                                    original_text = _clean_translation_text(
                                        ''.join(t.get('text', '') for t in original_tokens if t.get('text'))
                                    )
                                    translated_text = _clean_translation_text(
                                        ''.join(t.get('text', '') for t in translated_tokens if t.get('text'))
                                    )

                                    # Broadcast if we have text
                                    if original_text or translated_text:
                                        if is_fully_final:
                                            if last_final_orig == original_text and last_final_trans == translated_text:
                                                pass  # Skip identical consecutive final broadcasts to prevent duplicate history
                                            else:
                                                last_final_orig = original_text
                                                last_final_trans = translated_text
                                                self._broadcast_translation(
                                                    original_lang=current_language or 'en',
                                                    original_text=original_text,
                                                    translated_text=translated_text,
                                                    is_final=True
                                                )
                                                if has_orig_final and has_trans_final:
                                                    current_language = None
                                        else:
                                            # If we broadcast a non-final text, a new phrase is building
                                            last_final_orig = None
                                            last_final_trans = None
                                            self._broadcast_translation(
                                                original_lang=current_language or 'en',
                                                original_text=original_text,
                                                translated_text=translated_text,
                                                is_final=False
                                            )

                                # Check if session is finished
                                if response.get('finished'):
                                    logger.info(f"[{self.session_id}] Soniox session finished")
                                    conn_closed.set()
                                    break

                            except TimeoutError:
                                # Normal timeout, continue loop
                                continue
                    except ConnectionClosedOK:
                        logger.info(f"[{self.session_id}] Soniox connection closed normally. Restarting...")
                    except ConnectionClosedError as e:
                        logger.error(f"[{self.session_id}] Soniox connection closed with error: {e}. Reconnecting...")
                        if hasattr(self, '_broadcast_error'):
                            self._broadcast_error(f"Connection error: {e}. Reconnecting...")
                    except Exception as e:
                        logger.error(f"[{self.session_id}] Soniox connection exception: {e}")
                    finally:
                        conn_closed.set()

                    # Wait for audio thread to finish cleanly before leaving `with connect(...)`
                    audio_thread.join(timeout=2)

                    if time.monotonic() - connected_at >= 10.0:
                        backoff = 1.0

                    if not self.should_stop.is_set():
                        logger.info(f"[{self.session_id}] Waiting {backoff:.1f}s before reconnecting to Soniox...")
                        self.should_stop.wait(backoff)
                        backoff = min(backoff * 2.0, 10.0)

            except Exception as e:
                logger.error(f"[{self.session_id}] Soniox worker error: {e}", exc_info=True)
                if hasattr(self, '_broadcast_error'):
                    self._broadcast_error(f"Translation error: {str(e)}")
                # Backoff and retry until session is explicitly stopped
                if not self.should_stop.is_set():
                    self.should_stop.wait(backoff)
                    backoff = min(backoff * 2.0, 10.0)
    
    def _broadcast_translation(self, original_lang: str, original_text: str, 
                             translated_text: str, is_final: bool):
        """
        Broadcast translation result to all clients in this session's room.
        
        Args:
            original_lang: Language code of original speech ('en' or 'es')
            original_text: Original transcribed text
            translated_text: Translated text
            is_final: Whether this is a final or interim result
        """
        message = {
            "session_id": self.session_id,
            "original_lang": original_lang,
            "original_text": original_text,
            "translated_text": translated_text,
            "is_final": is_final,
            "timestamp": datetime.now().isoformat()
        }
        
        try:
            # Broadcast to session room
            self.socketio.emit('translation_update', message, room=self.session_id)
            if is_final and not self.testing_mode and Config.TTS_ENABLED:
                self._queue_tts(original_lang, translated_text)
        except Exception as e:
            logger.error(f"[{self.session_id}] Error broadcasting translation: {e}")
        
        #if is_final:
        #    logger.info(f"[{self.session_id}] {original_lang.upper()}: {original_text[:50]}...")
    
    def _broadcast_error(self, error_message: str):
        """Broadcast error message to session room"""
        try:
            self.socketio.emit('translation_error', {
                "session_id": self.session_id,
                "error": error_message,
                "timestamp": datetime.now().isoformat()
            }, room=self.session_id)
        except Exception as e:
            logger.error(f"[{self.session_id}] Error broadcasting error: {e}")


# ============================================================================
# AUDIO CAPTURE (Local Microphone/Line-In)
# ============================================================================

class AudioCapture:
    """
    Captures audio from local microphone/line-in and feeds to a SonioxClient.
    Cleanly releases ALSA/PortAudio handles on stop and supports automatic recovery.
    """
    
    def __init__(self, soniox_client: SonioxClient):
        """
        Initialize audio capture.
        
        Args:
            soniox_client: SonioxClient instance to receive audio data
        """
        self.soniox_client = soniox_client
        self.audio = None
        self.stream: Optional[pyaudio.Stream] = None
        self.is_active = False
        self.should_stop = threading.Event()
        self._lock = threading.Lock()
        self.last_audio_time = 0.0
        self.overflow_count = 0
        
        logger.info(f"[{soniox_client.session_id}] AudioCapture initialized")
    
    def start(self, retries: int = 3) -> bool:
        """Start audio capture, retrying up to `retries` times on failure."""
        with self._lock:
            if self.is_active:
                logger.warning(f"[{self.soniox_client.session_id}] Audio capture already active")
                return True

            self.should_stop.clear()

            for attempt in range(retries):
                try:
                    self._cleanup_locked()
                    self.audio = pyaudio.PyAudio()
                    self.stream = self.audio.open(
                        format=Config.AUDIO_FORMAT,
                        channels=Config.AUDIO_CHANNELS,
                        rate=Config.AUDIO_RATE,
                        input=True,
                        frames_per_buffer=Config.AUDIO_CHUNK,
                        stream_callback=self._audio_callback
                    )
                    self.is_active = True
                    self.last_audio_time = time.monotonic()
                    self.stream.start_stream()
                    logger.info(f"[{self.soniox_client.session_id}] Audio capture started (attempt {attempt + 1})")
                    return True
                except Exception as e:
                    self.is_active = False
                    self._cleanup_locked()
                    logger.warning(
                        f"[{self.soniox_client.session_id}] Audio start attempt {attempt + 1} failed: {e}"
                    )
                    if attempt < retries - 1:
                        logger.info(f"[{self.soniox_client.session_id}] Retrying audio in 2s...")
                        time.sleep(2)

            logger.error(f"[{self.soniox_client.session_id}] All audio start attempts failed")
            self.is_active = False
            return False

    def _cleanup_locked(self):
        """Close PortAudio stream and terminate PyAudio instance. Caller must hold self._lock."""
        if self.stream is not None:
            try:
                if self.stream.is_active():
                    self.stream.stop_stream()
            except Exception as e:
                logger.error(f"Error stopping audio stream: {e}")
            try:
                self.stream.close()
            except Exception as e:
                logger.error(f"Error closing audio stream: {e}")
            self.stream = None

        if self.audio is not None:
            try:
                self.audio.terminate()
            except Exception as e:
                logger.error(f"Error terminating PyAudio: {e}")
            self.audio = None
    
    def stop(self):
        """Stop audio capture and immediately release ALSA/PortAudio resources."""
        logger.info(f"[{self.soniox_client.session_id}] Stopping audio capture...")
        with self._lock:
            self.is_active = False
            self.should_stop.set()
            self._cleanup_locked()
        logger.info(f"[{self.soniox_client.session_id}] Audio capture stopped")

    def is_healthy(self, max_silence_seconds: float = 10.0) -> bool:
        """Return False if capture stopped delivering audio chunks or PortAudio stream stopped."""
        if not self.is_active or self.stream is None:
            return False
        try:
            if not self.stream.is_active():
                return False
        except Exception:
            return False
        if self.last_audio_time and (time.monotonic() - self.last_audio_time) > max_silence_seconds:
            return False
        return True

    def restart(self) -> bool:
        """Tear down and cleanly reopen the local audio capture stream."""
        self.stop()
        time.sleep(0.5)
        return self.start(retries=2)
    
    def _audio_callback(self, in_data, frame_count, time_info, status):
        """PyAudio real-time callback — keep strictly non-blocking (no logging or network I/O)."""
        if status:
            self.overflow_count += 1
        
        if self.is_active and in_data:
            self.last_audio_time = time.monotonic()
            self.soniox_client.add_audio(in_data)
        
        return (None, pyaudio.paContinue)
    
    def __del__(self):
        """Fallback cleanup if stop() was not called."""
        try:
            self.stop()
        except Exception:
            pass


# ============================================================================
# SESSION MANAGER
# ============================================================================

class SessionManager:
    """
    Manages multiple simultaneous translation sessions.
    Each session has its own SonioxClient and optional AudioCapture.
    """
    
    def __init__(self, socketio_instance):
        """
        Initialize session manager.
        
        Args:
            socketio_instance: Flask-SocketIO instance
        """
        self.socketio = socketio_instance
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.room_clients: Dict[str, Dict[str, str]] = defaultdict(dict)
        self.sid_rooms: Dict[str, set] = defaultdict(set)
        self.lock = threading.Lock()
        
        logger.info("SessionManager initialized")

    def _is_sid_connected(self, sid: str) -> bool:
        """Check whether a Socket.IO session ID is still actively connected."""
        server = getattr(self.socketio, 'server', None)
        manager = getattr(server, 'manager', None)
        if manager is None or not hasattr(manager, 'is_connected'):
            return True
        if not manager.is_connected(sid, '/'):
            return False
        eio = getattr(server, 'eio', None)
        eio_sockets = getattr(eio, 'sockets', None)
        if eio_sockets:
            eio_sid = manager.eio_sid_from_sid(sid, '/')
            eio_sock = eio_sockets.get(eio_sid)
            if eio_sock is None or getattr(eio_sock, 'closed', False) or getattr(eio_sock, 'closing', False):
                return False
        return True

    def _prune_disconnected_clients_locked(self, session_id: Optional[str] = None):
        """Remove any tracked sockets that are no longer connected. Caller must hold self.lock."""
        room_ids = [session_id] if session_id is not None else list(self.room_clients.keys())
        for room_id in room_ids:
            clients = self.room_clients.get(room_id)
            if not clients:
                continue
            stale_sids = [sid for sid in list(clients.keys()) if not self._is_sid_connected(sid)]
            for sid in stale_sids:
                clients.pop(sid, None)
                rooms = self.sid_rooms.get(sid)
                if rooms is not None:
                    rooms.discard(room_id)
                    if not rooms:
                        self.sid_rooms.pop(sid, None)
                session = self.sessions.get(room_id)
                if session:
                    session['soniox_client'].remove_audio_listener(sid)
            if not clients:
                self.room_clients.pop(room_id, None)

    def add_client(self, session_id: str, sid: str, client_id: Optional[str] = None) -> list:
        """
        Register a socket as a member of a session room.
        Idempotent for repeated joins to the same room, and removes membership
        from any other session rooms previously joined by this socket.

        Returns:
            List of previous session IDs the socket was removed from.
        """
        effective_client_id = client_id.strip() if isinstance(client_id, str) and client_id.strip() else sid
        with self.lock:
            previous_sessions = [r for r in self.sid_rooms.get(sid, set()) if r != session_id]
            for old_session_id in previous_sessions:
                old_clients = self.room_clients.get(old_session_id)
                if old_clients is not None:
                    old_clients.pop(sid, None)
                    if not old_clients:
                        self.room_clients.pop(old_session_id, None)
                self.sid_rooms[sid].discard(old_session_id)

            self.room_clients[session_id][sid] = effective_client_id
            self.sid_rooms[sid].add(session_id)
            return previous_sessions

    def remove_client(self, sid: str, session_id: Optional[str] = None) -> list:
        """
        Remove a socket from one specific session room or from all session rooms.
        Idempotent and thread-safe.

        Returns:
            List of session IDs the socket was removed from.
        """
        removed_sessions = []
        with self.lock:
            if session_id is not None:
                clients = self.room_clients.get(session_id)
                if clients is not None and sid in clients:
                    clients.pop(sid, None)
                    removed_sessions.append(session_id)
                    if not clients:
                        self.room_clients.pop(session_id, None)
                rooms = self.sid_rooms.get(sid)
                if rooms is not None:
                    rooms.discard(session_id)
                    if not rooms:
                        self.sid_rooms.pop(sid, None)
                return removed_sessions

            tracked_rooms = self.sid_rooms.pop(sid, set())
            for room_id in list(tracked_rooms):
                clients = self.room_clients.get(room_id)
                if clients is not None and sid in clients:
                    clients.pop(sid, None)
                    removed_sessions.append(room_id)
                    if not clients:
                        self.room_clients.pop(room_id, None)
            # Defensive cleanup in case room_clients and sid_rooms ever diverged
            for room_id in list(self.room_clients.keys()):
                clients = self.room_clients[room_id]
                if sid in clients:
                    clients.pop(sid, None)
                    if room_id not in removed_sessions:
                        removed_sessions.append(room_id)
                    if not clients:
                        self.room_clients.pop(room_id, None)
            return removed_sessions

    def get_client_count(self, session_id: str) -> int:
        """Return the number of unique connected devices in a session room."""
        with self.lock:
            self._prune_disconnected_clients_locked(session_id)
            clients = self.room_clients.get(session_id, {})
            return len(set(clients.values()))

    def is_client_in_session(self, sid: str, session_id: str) -> bool:
        """Return True if the given socket is tracked and connected in session_id."""
        with self.lock:
            return sid in self.room_clients.get(session_id, {}) and self._is_sid_connected(sid)

    def get_health_data(self) -> Dict[str, Any]:
        """Thread-safe snapshot of active sessions and connected device counts for /health."""
        with self.lock:
            self._prune_disconnected_clients_locked()
            session_names = list(self.sessions.keys())
            session_details = {
                sid: {'client_count': len(set(self.room_clients.get(sid, {}).values()))}
                for sid in session_names
            }
            waiting_rooms = {
                room_id: len(set(clients.values()))
                for room_id, clients in self.room_clients.items()
                if room_id not in self.sessions and clients
            }
            all_client_ids = set()
            for clients in self.room_clients.values():
                all_client_ids.update(clients.values())
            return {
                'active_sessions': len(session_names),
                'session_names': session_names,
                'session_details': session_details,
                'waiting_rooms': waiting_rooms,
                'total_connected_devices': len(all_client_ids),
            }
    
    STREAMER_TAKEOVER_GRACE_SECONDS = 20.0

    def _broadcast_sessions_updated(self):
        """Notify connected clients (e.g. open /streamer pages) that session states changed."""
        try:
            self.socketio.emit('sessions_updated', {
                'sessions': self.get_all_sessions()
            })
        except Exception as e:
            logger.error(f"Error broadcasting sessions_updated: {e}")

    def _refresh_streamer_state_locked(self, session: Dict[str, Any]):
        """Update streamer_connected if the owning socket is no longer live. Caller must hold self.lock."""
        if session.get('use_local_audio'):
            return
        streamer_sid = session.get('streamer_sid')
        if session.get('streamer_connected') and streamer_sid:
            if not self._is_sid_connected(streamer_sid):
                session['streamer_connected'] = False
                if session.get('streamer_disconnected_at') is None:
                    session['streamer_disconnected_at'] = time.monotonic()

    def _serialize_session_locked(self, session: Dict[str, Any],
                                  requester_streamer_id: Optional[str] = None) -> Dict[str, Any]:
        """Serialize one session safely (never exposing raw streamer_id). Caller must hold self.lock."""
        self._refresh_streamer_state_locked(session)
        sid = session['session_id']
        owner_id = session.get('streamer_id')
        has_streamer = bool(owner_id)
        streamer_connected = bool(session.get('streamer_connected'))
        owned_by_me = bool(
            requester_streamer_id and owner_id and owner_id == requester_streamer_id
        )
        can_takeover = False
        takeover_wait_seconds = 0

        if not session['use_local_audio']:
            if not has_streamer:
                can_takeover = True
            elif not streamer_connected:
                disconnected_at = session.get('streamer_disconnected_at')
                elapsed = (time.monotonic() - disconnected_at) if disconnected_at is not None else self.STREAMER_TAKEOVER_GRACE_SECONDS
                remaining = max(0.0, self.STREAMER_TAKEOVER_GRACE_SECONDS - elapsed)
                can_takeover = remaining <= 0.0
                takeover_wait_seconds = int(remaining + 0.999) if remaining > 0.0 else 0

        return {
            'session_id': sid,
            'use_local_audio': session['use_local_audio'],
            'testing_mode': session['testing_mode'],
            'language_b': session.get('language_b', Config.LANGUAGE_B),
            'created_at': session['created_at'].isoformat(),
            'client_count': len(set(self.room_clients.get(sid, {}).values())),
            'has_streamer': has_streamer,
            'streamer_connected': streamer_connected,
            'owned_by_me': owned_by_me,
            'can_takeover': can_takeover,
            'takeover_wait_seconds': takeover_wait_seconds,
        }

    def _create_session_locked(self, session_id: str, use_local_audio: bool,
                               testing_mode: bool, language_b: str,
                               streamer_id: Optional[str] = None,
                               streamer_sid: Optional[str] = None) -> bool:
        """Create and register a session while holding self.lock."""
        if session_id in self.sessions:
            logger.warning(f"Session '{session_id}' already exists")
            return False

        if len(self.sessions) >= Config.MAX_SESSIONS:
            logger.error(f"Maximum sessions ({Config.MAX_SESSIONS}) reached")
            return False

        try:
            soniox_client = SonioxClient(
                session_id=session_id,
                socketio_instance=self.socketio,
                testing_mode=testing_mode,
                language_b=language_b
            )
            soniox_client.start()

            normalized_streamer_id = (
                streamer_id.strip() if isinstance(streamer_id, str) and streamer_id.strip() else None
            )
            if use_local_audio:
                normalized_streamer_id = None
                streamer_sid = None

            session = {
                'session_id': session_id,
                'soniox_client': soniox_client,
                'audio_capture': None,
                'use_local_audio': use_local_audio,
                'testing_mode': testing_mode,
                'language_b': language_b,
                'created_at': datetime.now(),
                'streamer_id': normalized_streamer_id,
                'streamer_sid': streamer_sid,
                'streamer_connected': bool(streamer_sid),
                'streamer_disconnected_at': None,
                'last_audio_at': None,
            }

            if use_local_audio and not testing_mode:
                audio_capture = AudioCapture(soniox_client)
                if not audio_capture.start():
                    logger.error(f"Audio capture failed for session '{session_id}'. Aborting creation.")
                    soniox_client.stop()
                    return False
                session['audio_capture'] = audio_capture
                soniox_client.audio_capture = audio_capture

            self.sessions[session_id] = session
            logger.info(
                f"Session '{session_id}' created "
                f"(local_audio={use_local_audio}, testing={testing_mode}, has_streamer={bool(normalized_streamer_id)})"
            )
            return True
        except Exception as e:
            logger.error(f"Failed to create session '{session_id}': {e}", exc_info=True)
            return False

    def create_session(self, session_id: str, use_local_audio: bool = False,
                      testing_mode: bool = False, language_b: Optional[str] = None,
                      streamer_id: Optional[str] = None,
                      streamer_sid: Optional[str] = None) -> bool:
        """
        Create a new translation session.
        
        Args:
            session_id: Unique identifier for the session
            use_local_audio: If True, capture from local microphone
            testing_mode: If True, use dummy translations
            language_b: Translation language (defaults to Config.LANGUAGE_B)
            streamer_id: Persistent browser streamer identifier (for ownership locking)
            streamer_sid: Socket.IO SID of the owning browser streamer
            
        Returns:
            True if session created successfully, False otherwise
        """
        if language_b is None:
            language_b = Config.LANGUAGE_B

        with self.lock:
            created = self._create_session_locked(
                session_id=session_id,
                use_local_audio=use_local_audio,
                testing_mode=testing_mode,
                language_b=language_b,
                streamer_id=streamer_id,
                streamer_sid=streamer_sid,
            )

        if not created:
            return False

        # Notify any clients already waiting in this room so they can sync language/audio state
        try:
            self.socketio.emit('session_started', {
                'session_id': session_id,
                'language_b': language_b
            }, room=session_id)
        except Exception as e:
            logger.error(f"Error broadcasting session_started: {e}")

        self._broadcast_sessions_updated()
        return True

    def start_or_claim_streamer_session(self, session_id: str, streamer_id: Optional[str],
                                        streamer_sid: str, use_local_audio: bool = False,
                                        testing_mode: bool = False,
                                        language_b: Optional[str] = None,
                                        takeover: bool = False) -> Dict[str, Any]:
        """
        Atomically create a new browser-streamed session, resume the caller's own session,
        or take over an abandoned session whose previous streamer disconnected past the grace window.
        """
        if language_b is None:
            language_b = Config.LANGUAGE_B
        effective_streamer_id = (
            streamer_id.strip() if isinstance(streamer_id, str) and streamer_id.strip() else streamer_sid
        )

        notify_started = False
        notify_superseded_sid = None
        result: Dict[str, Any]

        with self.lock:
            existing = self.sessions.get(session_id)
            if existing is None:
                created = self._create_session_locked(
                    session_id=session_id,
                    use_local_audio=use_local_audio,
                    testing_mode=testing_mode,
                    language_b=language_b,
                    streamer_id=effective_streamer_id,
                    streamer_sid=streamer_sid,
                )
                if not created:
                    return {
                        'success': False,
                        'session_id': session_id,
                        'reason': 'create_failed',
                        'message': f"Could not create session '{session_id}'."
                    }
                notify_started = True
                result = {
                    'success': True,
                    'session_id': session_id,
                    'action': 'created',
                    'message': f"Session '{session_id}' created"
                }
            else:
                self._refresh_streamer_state_locked(existing)
                owner_id = existing.get('streamer_id')
                if not existing['use_local_audio'] and owner_id and owner_id == effective_streamer_id:
                    existing['streamer_sid'] = streamer_sid
                    existing['streamer_connected'] = True
                    existing['streamer_disconnected_at'] = None
                    result = {
                        'success': True,
                        'session_id': session_id,
                        'action': 'resumed',
                        'message': f"Resumed your active session '{session_id}'"
                    }
                elif existing['use_local_audio']:
                    return {
                        'success': False,
                        'session_id': session_id,
                        'reason': 'local_audio_active',
                        'message': f"Session '{session_id}' is already active using the server microphone. Stop it from the home page first."
                    }
                elif owner_id and existing.get('streamer_connected'):
                    return {
                        'success': False,
                        'session_id': session_id,
                        'reason': 'already_active',
                        'message': f"Session '{session_id}' is already active on another device. Stop the existing session before starting a new one."
                    }
                else:
                    # Existing browser-streamed session whose owner disconnected (or unassigned HTTP session)
                    if owner_id:
                        disconnected_at = existing.get('streamer_disconnected_at')
                        elapsed = (time.monotonic() - disconnected_at) if disconnected_at is not None else self.STREAMER_TAKEOVER_GRACE_SECONDS
                        remaining = max(0.0, self.STREAMER_TAKEOVER_GRACE_SECONDS - elapsed)
                        if remaining > 0.0:
                            wait_s = int(remaining + 0.999)
                            return {
                                'success': False,
                                'session_id': session_id,
                                'reason': 'streamer_reconnecting',
                                'takeover_wait_seconds': wait_s,
                                'message': f"The current streamer for '{session_id}' just disconnected and may be reconnecting. Wait {wait_s}s to take over."
                            }
                    if not takeover:
                        return {
                            'success': False,
                            'session_id': session_id,
                            'reason': 'takeover_available',
                            'can_takeover': True,
                            'message': f"Session '{session_id}' is already open, but its previous streamer disconnected. Confirm takeover to stream to it."
                        }

                    old_sid = existing.get('streamer_sid')
                    if old_sid and old_sid != streamer_sid:
                        notify_superseded_sid = old_sid
                    existing['streamer_id'] = effective_streamer_id
                    existing['streamer_sid'] = streamer_sid
                    existing['streamer_connected'] = True
                    existing['streamer_disconnected_at'] = None
                    existing['soniox_client']._drain_audio_queue(keep_latest=0)
                    logger.warning(f"Session '{session_id}' streamer ownership taken over by {streamer_sid}")
                    result = {
                        'success': True,
                        'session_id': session_id,
                        'action': 'taken_over',
                        'message': f"Took over streaming for session '{session_id}'"
                    }

        if notify_started:
            try:
                self.socketio.emit('session_started', {
                    'session_id': session_id,
                    'language_b': language_b
                }, room=session_id)
            except Exception as e:
                logger.error(f"Error broadcasting session_started: {e}")

        if notify_superseded_sid:
            try:
                self.socketio.emit('stream_audio_rejected', {
                    'session_id': session_id,
                    'reason': 'taken_over',
                    'message': 'Another device took over streaming for this session.'
                }, room=notify_superseded_sid)
            except Exception as e:
                logger.error(f"Error notifying superseded streamer: {e}")

        self._broadcast_sessions_updated()
        return result

    def reclaim_streamer(self, session_id: str, streamer_id: Optional[str],
                         streamer_sid: str) -> Dict[str, Any]:
        """Re-attach a reconnecting owner streamer to its active session."""
        if not session_id or not streamer_id:
            return {'success': False, 'reason': 'invalid_request', 'message': 'Missing session or streamer ID'}

        with self.lock:
            session = self.sessions.get(session_id)
            if not session:
                return {
                    'success': False,
                    'session_id': session_id,
                    'reason': 'session_stopped',
                    'message': 'This session has ended.'
                }
            if session['use_local_audio']:
                return {
                    'success': False,
                    'session_id': session_id,
                    'reason': 'local_audio_active',
                    'message': 'This session is using the server microphone.'
                }
            if session.get('streamer_id') != streamer_id:
                return {
                    'success': False,
                    'session_id': session_id,
                    'reason': 'taken_over',
                    'message': 'Another device has taken over streaming for this session.'
                }
            session['streamer_sid'] = streamer_sid
            session['streamer_connected'] = True
            session['streamer_disconnected_at'] = None

        self._broadcast_sessions_updated()
        return {'success': True, 'session_id': session_id, 'message': 'Streamer reconnected'}

    def mark_streamer_disconnected(self, sid: str) -> list:
        """Mark any session actively owned by `sid` as disconnected so grace-period takeover can arm."""
        affected = []
        with self.lock:
            for session_id, session in self.sessions.items():
                if not session.get('use_local_audio') and session.get('streamer_sid') == sid:
                    session['streamer_connected'] = False
                    session['streamer_disconnected_at'] = time.monotonic()
                    affected.append(session_id)

        if affected:
            logger.info(f"Streamer {sid} disconnected from session(s): {affected}")
            self._broadcast_sessions_updated()
            # Broadcast again right after the grace period so waiting streamer UIs unlock takeover automatically
            timer = threading.Timer(
                self.STREAMER_TAKEOVER_GRACE_SECONDS + 0.5,
                self._broadcast_sessions_updated,
            )
            timer.daemon = True
            timer.start()

        return affected

    def verify_streamer_audio(self, session_id: str, sid: str,
                              streamer_id: Optional[str] = None):
        """
        Verify that `sid` / `streamer_id` is authorized to push audio to `session_id`.
        Returns (allowed: bool, reason: Optional[str], session: Optional[dict]).
        """
        with self.lock:
            session = self.sessions.get(session_id)
            if not session:
                return False, 'session_stopped', None
            if session['use_local_audio']:
                return False, 'local_audio_session', None

            owner_id = session.get('streamer_id')
            owner_sid = session.get('streamer_sid')
            if owner_id:
                if streamer_id and streamer_id == owner_id:
                    if owner_sid != sid or not session.get('streamer_connected'):
                        session['streamer_sid'] = sid
                        session['streamer_connected'] = True
                        session['streamer_disconnected_at'] = None
                elif owner_sid == sid:
                    session['streamer_connected'] = True
                    session['streamer_disconnected_at'] = None
                else:
                    return False, 'not_owner', None

            session['last_audio_at'] = time.monotonic()
            return True, None, session

    def can_stop_session_from_socket(self, session_id: str, sid: str,
                                     streamer_id: Optional[str] = None):
        """Verify that a Socket.IO client is allowed to stop `session_id`."""
        with self.lock:
            session = self.sessions.get(session_id)
            if not session:
                return False, f"Session '{session_id}' not found"
            if session['use_local_audio']:
                return False, "Use the home page to stop a server-microphone session."
            owner_id = session.get('streamer_id')
            owner_sid = session.get('streamer_sid')
            if owner_id and streamer_id != owner_id and sid != owner_sid:
                return False, "Only the active streaming device (or the home page) can stop this session."
            return True, ''
    
    def stop_session(self, session_id: str) -> bool:
        """
        Stop and remove a translation session.
        
        Args:
            session_id: Session to stop
            
        Returns:
            True if stopped successfully, False if session not found
        """
        with self.lock:
            if session_id not in self.sessions:
                logger.warning(f"Session '{session_id}' not found")
                return False
            
            session = self.sessions.pop(session_id)
            owner_sid = session.get('streamer_sid')
            
        # Outside the lock, clean up threads so we don't block /health requests for 5 seconds
        session['soniox_client'].audio_capture = None
        for socket_id, language in session['soniox_client'].clear_audio_listeners():
            room = session['soniox_client'].audio_listener_room(session_id, language)
            self.socketio.server.leave_room(socket_id, room, namespace='/')

        # Stop audio capture if active
        if session['audio_capture']:
            session['audio_capture'].stop()
        
        # Stop Soniox client
        session['soniox_client'].stop()
        
        # Notify viewing clients and the owning browser streamer that the session has ended
        try:
            self.socketio.emit('session_stopped', {'session_id': session_id}, room=session_id)
            if owner_sid and owner_sid != session_id:
                self.socketio.emit('session_stopped', {'session_id': session_id}, room=owner_sid)
        except Exception as e:
            logger.error(f"Error broadcasting session_stopped: {e}")

        self._broadcast_sessions_updated()
        logger.info(f"Session '{session_id}' stopped and removed")
        return True
    
    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Get session by ID"""
        with self.lock:
            return self.sessions.get(session_id)
    
    def get_all_sessions(self, requester_streamer_id: Optional[str] = None) -> Dict[str, Any]:
        """Get summary of all active sessions (with per-caller ownership flags when requested)."""
        with self.lock:
            self._prune_disconnected_clients_locked()
            return {
                sid: self._serialize_session_locked(s, requester_streamer_id=requester_streamer_id)
                for sid, s in self.sessions.items()
            }

    def purge_expired_sessions(self):
        """Stop any sessions older than MAX_SESSION_HOURS (called by background monitor)."""
        cutoff = datetime.now() - timedelta(hours=Config.MAX_SESSION_HOURS)
        with self.lock:
            expired = [
                sid for sid, s in self.sessions.items()
                if s['created_at'] < cutoff
            ]
        for sid in expired:
            logger.warning(f"Session '{sid}' exceeded {Config.MAX_SESSION_HOURS}h max age — auto-stopping")
            self.stop_session(sid)


# ============================================================================
# SSL CERTIFICATE (Self-Signed for Local HTTPS)
# ============================================================================

def ensure_ssl_cert(cert_file: str = 'cert.pem', key_file: str = 'key.pem'):
    """
    Ensure a self-signed SSL certificate exists for HTTPS.
    Generates one automatically on first run using pyOpenSSL.
    The cert is valid for 10 years and covers all IP/hostname combinations.

    Returns:
        Tuple (cert_file, key_file) paths, or (None, None) if pyOpenSSL unavailable.
    """
    if os.path.exists(cert_file) and os.path.exists(key_file):
        logger.info(f"SSL: Using existing cert at '{cert_file}'")
        return cert_file, key_file

    try:
        from OpenSSL import crypto
        import socket as _socket

        logger.info("SSL: Generating new self-signed certificate...")

        # Create key pair
        k = crypto.PKey()
        k.generate_key(crypto.TYPE_RSA, 2048)

        # Create self-signed cert
        cert = crypto.X509()
        cert.get_subject().CN = _socket.gethostname()
        cert.set_serial_number(1)
        cert.gmtime_adj_notBefore(0)
        cert.gmtime_adj_notAfter(10 * 365 * 24 * 60 * 60)  # 10 years
        cert.set_issuer(cert.get_subject())
        cert.set_pubkey(k)

        # Add Subject Alternative Names so the cert matches by IP as well
        try:
            local_ip = _socket.gethostbyname(_socket.gethostname())
        except Exception:
            local_ip = '127.0.0.1'

        san = f'DNS:localhost,DNS:{_socket.gethostname()},IP:127.0.0.1,IP:{local_ip}'
        cert.add_extensions([
            crypto.X509Extension(b'subjectAltName', False, san.encode())
        ])

        cert.sign(k, 'sha256')

        # Write cert and key to disk
        with open(cert_file, 'wb') as f:
            f.write(crypto.dump_certificate(crypto.FILETYPE_PEM, cert))
        with open(key_file, 'wb') as f:
            f.write(crypto.dump_privatekey(crypto.FILETYPE_PEM, k))

        logger.info(f"SSL: Self-signed certificate generated (SAN: {san})")
        return cert_file, key_file

    except ImportError:
        logger.warning("SSL: pyOpenSSL not installed. Running over plain HTTP.")
        logger.warning("SSL: Install with: pip install pyOpenSSL")
        return None, None
    except Exception as e:
        logger.error(f"SSL: Failed to generate certificate: {e}")
        return None, None


# ============================================================================
# FLASK APP & SOCKETIO SETUP
# ============================================================================

app = Flask(__name__, static_folder='static', template_folder='templates')
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'church-translation-secret-key-change-in-production')
CORS(app)

socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode='threading',
    ping_interval=10,
    ping_timeout=10,
    logger=Config.DEBUG,
    engineio_logger=Config.DEBUG
)

# When not debugging, reduce verbosity of the socketio/engineio loggers
if not Config.DEBUG:
    logging.getLogger('socketio.server').setLevel(logging.WARNING)
    logging.getLogger('engineio.server').setLevel(logging.WARNING)

# Initialize session manager
session_manager = SessionManager(socketio)


# ============================================================================
# HTTP ROUTES
# ============================================================================

@app.route('/')
def index():
    """Main landing page"""
    return send_from_directory('static', 'index.html')

@app.route('/projector')
def projector():
    """Projector display client"""
    return send_from_directory('static', 'projector.html')

@app.route('/personal')
def personal():
    """Personal phone client"""
    return send_from_directory('static', 'personal.html')

@app.route('/streamer')
def streamer():
    """
    Audio streamer client (browser-based audio input).
    Requires HTTPS for microphone access - redirect HTTP requests to HTTPS port.
    """
    # If request came over plain HTTP, redirect to the HTTPS port
    if request.scheme == 'http':
        https_url = request.url.replace('http://', 'https://', 1)
        # Replace the HTTP port with the HTTPS port
        https_url = https_url.replace(
            f':{Config.PORT}/', f':{Config.PORT_HTTPS}/', 1
        )
        return redirect(https_url, code=302)
    return send_from_directory('static', 'audio_streamer.html')

@app.route('/api/sessions', methods=['GET'])
def get_sessions():
    """Get list of all active sessions"""
    requester_streamer_id = request.args.get('streamer_id')
    return jsonify({
        'success': True,
        'sessions': session_manager.get_all_sessions(requester_streamer_id=requester_streamer_id)
    })

@app.route('/api/sessions/<session_id>', methods=['POST'])
def create_session_http(session_id):
    """
    Create a new session via HTTP.
    Body: { "use_local_audio": bool, "testing_mode": bool }
    """
    data = request.get_json(silent=True) or {}
    use_local_audio = data.get('use_local_audio', False)
    testing_mode = data.get('testing_mode', Config.TESTING_MODE)
    language_b = str(data.get('language_b', Config.LANGUAGE_B))
    
    success = session_manager.create_session(session_id, use_local_audio, testing_mode, language_b)
    
    return jsonify({
        'success': success,
        'session_id': session_id,
        'message': f"Session '{session_id}' {'created' if success else 'failed to create'}"
    }), 201 if success else 400

@app.route('/api/sessions/<session_id>', methods=['DELETE'])
def stop_session_http(session_id):
    """Stop a session via HTTP"""
    success = session_manager.stop_session(session_id)
    
    return jsonify({
        'success': success,
        'session_id': session_id,
        'message': f"Session '{session_id}' {'stopped' if success else 'not found'}"
    }), 200 if success else 404


@app.route('/api/config', methods=['GET', 'POST'])
def config_endpoint():
    """
    GET: Return current translation language configuration.
    POST: Update translation language and/or the Soniox TTS voice.
    Body (POST): { "language_b": "fr", "tts_voice": "Maya" }
    """
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        if 'language_b' not in data and 'tts_voice' not in data:
            return jsonify({'success': False, 'error': 'No configuration values provided'}), 400

        if 'language_b' in data:
            lang = data.get('language_b', '').strip().lower()
            if lang not in Config.SUPPORTED_LANGUAGES:
                return jsonify({
                    'success': False,
                    'error': f"Unsupported language '{lang}'. Supported: {Config.SUPPORTED_LANGUAGES}"
                }), 400
            Config.LANGUAGE_B = lang
            logger.info(f"Language B updated to '{lang}'")

        if 'tts_voice' in data:
            voice = data.get('tts_voice')
            if not isinstance(voice, str) or voice not in Config.TTS_VOICES:
                return jsonify({
                    'success': False,
                    'error': f"Unsupported TTS voice '{voice}'. Supported: {sorted(Config.TTS_VOICES)}"
                }), 400
            Config.TTS_VOICE = voice
            logger.info(f"TTS voice updated to '{voice}'")

        return jsonify({
            'success': True,
            'language_b': Config.LANGUAGE_B,
            'tts_voice': Config.TTS_VOICE
        })

    # GET
    return jsonify({
        'language_a': Config.LANGUAGE_A,
        'language_b': Config.LANGUAGE_B,
        'supported_languages': Config.SUPPORTED_LANGUAGES,
        'tts_voice': Config.TTS_VOICE,
        'supported_tts_voices': sorted(Config.TTS_VOICES)
    })

@app.route('/health')
def health():
    """Health check endpoint"""
    health_data = session_manager.get_health_data()
    return jsonify({
        'status': 'healthy',
        'active_sessions': health_data['active_sessions'],
        'session_names': health_data['session_names'],
        'session_details': health_data['session_details'],
        'waiting_rooms': health_data['waiting_rooms'],
        'total_connected_devices': health_data['total_connected_devices'],
        'language_b': Config.LANGUAGE_B,
        'testing_mode': Config.TESTING_MODE,
        'soniox_enabled': Config.SONIOX_ENABLED
    })


# ============================================================================
# SOCKETIO EVENT HANDLERS
# ============================================================================

@socketio.on('connect')
def handle_connect():
    """Client connected"""
    logger.info(f"Client connected: {request.sid}")
    emit('connection_response', {'status': 'connected', 'sid': request.sid})

@socketio.on('disconnect')
def handle_disconnect():
    """Client disconnected — clean up room membership, client counts, and streamer ownership state."""
    sid = request.sid
    logger.info(f"Client disconnected: {sid}")
    try:
        session_manager.mark_streamer_disconnected(sid)
        tracked_rooms = set(session_manager.remove_client(sid))
        socketio_rooms = {
            room for room in socketio.server.rooms(sid, '/')
            if room != sid and ':tts:' not in room
        }
        for room in tracked_rooms | socketio_rooms:
            session = session_manager.get_session(room)
            if session:
                session['soniox_client'].remove_audio_listener(sid)
    except Exception as e:
        logger.error(f"Error handling disconnect cleanup for {sid}: {e}")

@socketio.on('client_ping')
def handle_client_ping(data=None):
    """Lightweight application-level health check for zombie-socket detection."""
    data = data or {}
    session_id = data.get('session_id')
    in_session = False
    session_active = False
    if session_id:
        in_session = (
            session_id in socketio.server.rooms(request.sid, '/')
            and session_manager.is_client_in_session(request.sid, session_id)
        )
        session_active = session_manager.get_session(session_id) is not None
    return {
        'ok': True,
        'in_session': in_session,
        'session_active': session_active
    }

@socketio.on('join_session')
def handle_join_session(data):
    """
    Client requests to join a specific session room.
    Data: { "session_id": "main", "client_id": "..." }
    """
    data = data or {}
    session_id = data.get('session_id', 'main')

    if session_id == 'council':
        if not Config.COUNCIL_PASSWORD:
            emit('join_response', {
                'success': False,
                'session_id': session_id,
                'message': 'Council access is not configured'
            })
            return
        if data.get('password', '') != Config.COUNCIL_PASSWORD:
            emit('join_response', {
                'success': False,
                'session_id': session_id,
                'message': 'Invalid council password'
            })
            return
    
    # Leave any other session rooms this socket was previously in
    client_id = data.get('client_id')
    previous_sessions = session_manager.add_client(session_id, request.sid, client_id=client_id)
    for old_session_id in previous_sessions:
        old_session = session_manager.get_session(old_session_id)
        if old_session:
            old_lang = old_session['soniox_client'].remove_audio_listener(request.sid)
            if old_lang:
                leave_room(old_session['soniox_client'].audio_listener_room(old_session_id, old_lang))
        leave_room(old_session_id)

    # Join the session room
    join_room(session_id)
    session = session_manager.get_session(session_id)
    language_b = session.get('language_b', Config.LANGUAGE_B) if session else Config.LANGUAGE_B
    audio_enabled = bool(data.get('audio_enabled'))
    preferred_language = data.get('preferred_language')
    target_language = preferred_language if audio_enabled else None
    audio_listening = False
    if session:
        soniox_client = session['soniox_client']
        valid, previous_language = soniox_client.set_audio_listener(
            request.sid,
            target_language
        )
        if valid:
            if previous_language and previous_language != target_language:
                leave_room(soniox_client.audio_listener_room(session_id, previous_language))
            if target_language and target_language in (Config.LANGUAGE_A, language_b):
                join_room(soniox_client.audio_listener_room(session_id, target_language))
                audio_listening = True
    
    logger.info(f"Client {request.sid} joined session '{session_id}'")
    
    emit('join_response', {
        'success': True,
        'session_id': session_id,
        'language_b': language_b,
        'audio_listening': audio_listening,
        'session_active': session is not None,
        'message': f"Joined session '{session_id}'"
    })

@socketio.on('set_audio_subscription')
def handle_set_audio_subscription(data):
    """Update a joined socket's translated-audio preference and language."""
    data = data or {}
    session_id = data.get('session_id')
    if not session_id or session_id not in socketio.server.rooms(request.sid, '/'):
        emit('audio_subscription_response', {
            'success': False,
            'session_id': session_id,
            'message': 'Join the session before subscribing to audio'
        })
        return

    session = session_manager.get_session(session_id)
    if not session:
        emit('audio_subscription_response', {
            'success': False,
            'session_id': session_id,
            'message': 'Session is not active'
        })
        return

    soniox_client = session['soniox_client']
    requested_language = data.get('preferred_language')
    enabled = bool(data.get('enabled'))
    target_language = requested_language if enabled else None
    valid, previous_language = soniox_client.set_audio_listener(request.sid, target_language)
    if not valid:
        emit('audio_subscription_response', {
            'success': False,
            'session_id': session_id,
            'message': 'Unsupported audio language'
        })
        return

    if previous_language and previous_language != target_language:
        leave_room(soniox_client.audio_listener_room(session_id, previous_language))
    if target_language:
        join_room(soniox_client.audio_listener_room(session_id, target_language))

    emit('audio_subscription_response', {
        'success': True,
        'session_id': session_id,
        'enabled': bool(target_language),
        'target_language': target_language
    })

@socketio.on('leave_session')
def handle_leave_session(data):
    """
    Client leaves a session room.
    Data: { "session_id": "main" }
    """
    data = data or {}
    session_id = data.get('session_id', 'main')

    session = session_manager.get_session(session_id)
    if session:
        previous_language = session['soniox_client'].remove_audio_listener(request.sid)
        if previous_language:
            leave_room(session['soniox_client'].audio_listener_room(session_id, previous_language))
    
    leave_room(session_id)
    session_manager.remove_client(request.sid, session_id)
    
    logger.info(f"Client {request.sid} left session '{session_id}'")
    
    emit('leave_response', {
        'success': True,
        'session_id': session_id,
        'message': f"Left session '{session_id}'"
    })

@socketio.on('get_streamer_sessions')
def handle_get_streamer_sessions(data=None):
    """Return active session states tailored with owned_by_me flags for this streamer."""
    data = data or {}
    streamer_id = data.get('streamer_id')
    return {
        'success': True,
        'sessions': session_manager.get_all_sessions(requester_streamer_id=streamer_id)
    }

@socketio.on('start_session')
def handle_start_session(data):
    """
    Client requests to start a new session, resume its own active session,
    or take over an abandoned session whose previous streamer disconnected.
    Data: { 
        "session_id": "youth", 
        "use_local_audio": false,
        "testing_mode": false,
        "streamer_id": "streamer-...",
        "takeover": false
    }
    """
    data = data or {}
    session_id = str(data.get('session_id', 'main')).strip()
    use_local_audio = bool(data.get('use_local_audio', False))
    testing_mode = bool(data.get('testing_mode', Config.TESTING_MODE))
    streamer_id = data.get('streamer_id')
    takeover = bool(data.get('takeover', False))

    if not session_id:
        emit('start_session_response', {
            'success': False,
            'session_id': session_id,
            'reason': 'invalid_session_id',
            'message': 'session_id is required'
        })
        return

    result = session_manager.start_or_claim_streamer_session(
        session_id=session_id,
        streamer_id=streamer_id,
        streamer_sid=request.sid,
        use_local_audio=use_local_audio,
        testing_mode=testing_mode,
        takeover=takeover,
    )
    emit('start_session_response', result)

@socketio.on('reclaim_streamer')
def handle_reclaim_streamer(data):
    """Re-attach a reconnecting owner streamer socket to its active session."""
    data = data or {}
    session_id = data.get('session_id')
    streamer_id = data.get('streamer_id')
    result = session_manager.reclaim_streamer(session_id, streamer_id, request.sid)
    emit('reclaim_streamer_response', result)

@socketio.on('stop_session')
def handle_stop_session(data):
    """
    Client requests to stop a session.
    Data: { "session_id": "youth", "streamer_id": "streamer-..." }
    """
    data = data or {}
    session_id = data.get('session_id')
    streamer_id = data.get('streamer_id')
    
    if not session_id:
        emit('stop_session_response', {
            'success': False,
            'message': 'session_id required'
        })
        return

    allowed, error_msg = session_manager.can_stop_session_from_socket(
        session_id, request.sid, streamer_id=streamer_id
    )
    if not allowed:
        emit('stop_session_response', {
            'success': False,
            'session_id': session_id,
            'message': error_msg
        })
        return
    
    success = session_manager.stop_session(session_id)
    
    emit('stop_session_response', {
        'success': success,
        'session_id': session_id,
        'message': f"Session '{session_id}' {'stopped' if success else 'not found'}"
    })

@socketio.on('stream_audio')
def handle_stream_audio(data):
    """
    Client streams audio data to a specific session.
    Data: { 
        "session_id": "youth", 
        "streamer_id": "streamer-...",
        "audio": <binary_data_base64_or_arraybuffer> 
    }
    """
    data = data or {}
    session_id = data.get('session_id')
    audio_data = data.get('audio')
    streamer_id = data.get('streamer_id')
    
    if not session_id or not audio_data:
        logger.warning("stream_audio: missing session_id or audio data")
        return
    
    allowed, reason, session = session_manager.verify_streamer_audio(
        session_id, request.sid, streamer_id=streamer_id
    )
    if not allowed or session is None:
        if reason == 'not_owner':
            msg = 'Another device is currently streaming to this session.'
        elif reason == 'local_audio_session':
            msg = 'This session is using the server microphone.'
        else:
            msg = 'This translation session has ended.'
        emit('stream_audio_rejected', {
            'session_id': session_id,
            'reason': reason,
            'message': msg
        })
        return
    
    # Handle different audio data formats
    if isinstance(audio_data, str):
        # Base64 encoded
        try:
            audio_bytes = base64.b64decode(audio_data)
        except Exception as e:
            logger.error(f"Failed to decode audio: {e}")
            return
    elif isinstance(audio_data, (bytes, bytearray)):
        audio_bytes = bytes(audio_data)
    else:
        # Legacy list of uint8 integers
        audio_bytes = bytes(audio_data)
    
    # Feed audio to Soniox client
    session['soniox_client'].add_audio(audio_bytes)


# ============================================================================
# STARTUP & INITIALIZATION
# ============================================================================

def start_main_session(duration_minutes: int = 90):
    """
    Start the main meeting session with local audio capture.
    This is the primary session for the main church service.
    
    Args:
        duration_minutes: Expected duration (for logging/scheduling)
    """
    logger.info(f"Starting MAIN session (duration: {duration_minutes} min)")
    
    success = session_manager.create_session(
        session_id='main',
        use_local_audio=not Config.TESTING_MODE,  # Use local audio unless in testing mode
        testing_mode=Config.TESTING_MODE
    )
    
    if success:
        logger.info("MAIN session started successfully")
    else:
        logger.error("Failed to start MAIN session")
    
    return success


# ============================================================================
# MAIN ENTRY POINT
# ============================================================================

if __name__ == '__main__':
    logger.warning("=" * 70)
    logger.warning("Church Translation System - Server Starting")
    logger.warning("=" * 70)
    logger.warning(f"Testing Mode: {Config.TESTING_MODE}")
    logger.warning(f"Soniox Enabled: {Config.SONIOX_ENABLED}")
    logger.warning(f"HTTP  port: {Config.PORT}  (projector, personal, index)")
    logger.warning(f"HTTPS port: {Config.PORT_HTTPS} (audio streamer - microphone)")
    logger.warning(f"Log file: translation_server.log (rotating, 5 MB × 3)")
    logger.warning("=" * 70)

    # -----------------------------------------------------------------------
    # Graceful shutdown helper
    # -----------------------------------------------------------------------
    def _shutdown(reason: str = "shutdown"):
        logger.warning(f"Server shutting down ({reason})...")
        for sid in list(session_manager.sessions.keys()):
            try:
                session_manager.stop_session(sid)
            except Exception as exc:
                logger.error(f"Error stopping session '{sid}' during {reason}: {exc}")
        logger.warning("Server stopped")

    # Handle SIGTERM (systemctl stop / kill) gracefully
    def _handle_sigterm(*_):
        _shutdown("SIGTERM")
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sigterm)

    # -----------------------------------------------------------------------
    # Background session age monitor — prevents zombie sessions all week
    # -----------------------------------------------------------------------
    def _session_age_monitor():
        while True:
            time.sleep(300)  # check every 5 minutes
            try:
                session_manager.purge_expired_sessions()
            except Exception as exc:
                logger.error(f"Session age monitor error: {exc}")

    _monitor_thread = threading.Thread(target=_session_age_monitor, daemon=True, name="session-age-monitor")
    _monitor_thread.start()

    # -----------------------------------------------------------------------
    # SSL certificate for HTTPS streamer port
    # -----------------------------------------------------------------------
    ssl_cert, ssl_key = ensure_ssl_cert()
    if not ssl_cert:
        logger.warning("pyOpenSSL unavailable — HTTPS port will not start. Streamer may not work on remote devices.")

    # -----------------------------------------------------------------------
    # Auto-start main session
    # -----------------------------------------------------------------------
    if Config.TESTING_MODE or Config.SONIOX_ENABLED:
        start_main_session(duration_minutes=90)
    else:
        logger.warning("Soniox API key not set. Set SONIOX_API_KEY or enable TESTING_MODE=true")

    # -----------------------------------------------------------------------
    # Dual-port WebSocket-aware server
    # -----------------------------------------------------------------------
    # We use socketio.run() (not werkzeug make_server) because only socketio.run()
    # correctly handles the HTTP→WebSocket Upgrade handshake in threading mode.
    # plain make_server is a WSGI-only server and silently rejects WebSocket upgrades.
    #
    # Strategy:
    #   • HTTP  (port 5000) — run in a daemon thread via socketio.run()
    #   • HTTPS (port 5443) — run on the main thread via socketio.run() with ssl_context
    # Both calls share the same `app` and `socketio` objects, so all rooms/sessions
    # are visible to clients on either port.
    # -----------------------------------------------------------------------

    try:
        import ssl as _ssl

        # --- HTTP listener (port 5000) ---
        def _run_http():
            logger.warning(f"HTTP server listening on http://0.0.0.0:{Config.PORT}")
            socketio.run(
                app,
                host=Config.HOST,
                port=Config.PORT,
                debug=False,
                use_reloader=False,
                log_output=Config.DEBUG,
                allow_unsafe_werkzeug=True,   # allow production use of built-in server
            )

        http_thread = threading.Thread(target=_run_http, daemon=True, name="http-server")
        http_thread.start()

        # --- HTTPS listener (port 5443) ---
        if ssl_cert and ssl_key:
            ssl_ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.load_cert_chain(certfile=ssl_cert, keyfile=ssl_key)

            logger.warning(f"HTTPS server listening on https://0.0.0.0:{Config.PORT_HTTPS}")
            logger.warning("NOTE: Remote devices must accept the self-signed cert once in their browser.")

            # Block main thread here; HTTP runs in daemon thread above.
            socketio.run(
                app,
                host=Config.HOST,
                port=Config.PORT_HTTPS,
                debug=False,
                use_reloader=False,
                log_output=Config.DEBUG,
                ssl_context=ssl_ctx,
                allow_unsafe_werkzeug=True,
            )
        else:
            # No SSL — just keep the HTTP thread alive
            http_thread.join()

    except KeyboardInterrupt:
        _shutdown("KeyboardInterrupt")
