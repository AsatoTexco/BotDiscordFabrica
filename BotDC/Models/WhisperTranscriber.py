import io
import logging
import os
import re
import threading
import time
import wave
from dataclasses import dataclass
from typing import Optional

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

import httpx
import numpy as np

try:
    import ctranslate2
except ImportError:
    ctranslate2 = None

try:
    from faster_whisper import WhisperModel

    HAS_FASTER_WHISPER = True
except ImportError:
    WhisperModel = None  # type: ignore
    HAS_FASTER_WHISPER = False


log = logging.getLogger("BotDC.WhisperTranscriber")

DISCORD_SAMPLE_RATE = 48000
DISCORD_CHANNELS = 2
DISCORD_SAMPLE_WIDTH = 2  # int16
WHISPER_SAMPLE_RATE = 16000


def _build_lowpass_kernel(num_taps: int = 15, cutoff_ratio: float = 0.31) -> np.ndarray:
    """Filtro passa-baixa FIR (Hann-windowed sinc) para decimação limpa 48 kHz -> 16 kHz."""
    n = np.arange(num_taps, dtype=np.float32) - (num_taps - 1) / 2.0
    h = np.sinc(cutoff_ratio * n) * np.hanning(num_taps)
    h /= np.sum(h)
    return h.astype(np.float32)


_LOWPASS_KERNEL = _build_lowpass_kernel()

# Alucinações clássicas do Whisper em trechos curtos de ruído/respiração (PT/EN)
_PHANTOM_PHRASES = {
    "obrigado por assistir",
    "obrigada por assistir",
    "obrigado por assistirem",
    "obrigado por assistir ao video",
    "obrigado por assistir ao vídeo",
    "obrigado por assistir este video",
    "obrigado por assistir este vídeo",
    "inscreva-se no canal",
    "inscreva-se",
    "curta e compartilhe",
    "deixe seu like",
    "legendas pela comunidade amara.org",
    "legendas por",
    "amara.org",
    "thank you for watching",
    "thanks for watching",
    "subtitles by",
    "musica",
    "música",
    "aplausos",
    "applause",
    "you",
    "blank_audio",
    "conversa informal em portugues do brasil entre amigos no discord",
    "conversa informal em português do brasil entre amigos no discord",
}

DEFAULT_PT_PROMPT = "Conversa informal em português do Brasil entre amigos no Discord."

_BRACKET_NOISE_RE = re.compile(r"^\s*[\[\(].*?[\]\)]\s*$")
_NON_WORD_RE = re.compile(r"[^\w\sáàâãéêíóôõúüçÁÀÂÃÉÊÍÓÔÕÚÜÇ-]+")
_SPACES_RE = re.compile(r"\s{2,}")


def compute_pcm_rms(pcm_bytes: bytes) -> float:
    """Calcula energia RMS (escala int16: 0..32768) preservando microfones mono de um único canal."""
    frame_bytes = DISCORD_CHANNELS * DISCORD_SAMPLE_WIDTH
    usable = len(pcm_bytes) - (len(pcm_bytes) % frame_bytes)
    if usable <= 0:
        return 0.0
    stereo = np.frombuffer(pcm_bytes, dtype=np.int16, count=usable // 2).reshape(-1, DISCORD_CHANNELS).astype(np.float32)
    if stereo.size == 0:
        return 0.0
    left = stereo[:, 0]
    right = stereo[:, 1]
    rms_l = float(np.sqrt(np.mean((left - float(np.mean(left))) ** 2)))
    rms_r = float(np.sqrt(np.mean((right - float(np.mean(right))) ** 2)))
    return max(rms_l, rms_r)


def pcm48k_stereo_to_float16k_mono(pcm_bytes: bytes) -> np.ndarray:
    """
    Converte PCM 48 kHz estéreo int16 (Discord) em float32 16 kHz mono [-1.0, 1.0]:
    - Detecta microfones de canal único (L ou R mudo) para não cortar o volume pela metade.
    - Remove DC offset e aplica normalização suave para microfones baixos.
    - Aplica filtro passa-baixa anti-aliasing + decimação 3:1 e padding de silêncio nas bordas.
    """
    frame_bytes = DISCORD_CHANNELS * DISCORD_SAMPLE_WIDTH  # 4 bytes por amostra estéreo
    usable = len(pcm_bytes) - (len(pcm_bytes) % frame_bytes)
    if usable <= 0:
        return np.empty(0, dtype=np.float32)

    stereo = np.frombuffer(pcm_bytes, dtype=np.int16, count=usable // 2).reshape(-1, DISCORD_CHANNELS).astype(np.float32)
    left = stereo[:, 0]
    right = stereo[:, 1]
    rms_l = float(np.sqrt(np.mean(left * left)))
    rms_r = float(np.sqrt(np.mean(right * right)))

    if rms_l > rms_r * 4.0 and rms_l > 50.0:
        mono = left * (1.0 / 32768.0)
    elif rms_r > rms_l * 4.0 and rms_r > 50.0:
        mono = right * (1.0 / 32768.0)
    else:
        mono = ((left + right) * 0.5) * (1.0 / 32768.0)

    if mono.size < 3:
        return np.empty(0, dtype=np.float32)

    # Remove DC offset de microfones baratos/interfaces
    mono = mono - float(np.mean(mono))

    # Normalização suave de ganho (ajuda muito microfones baixos sem amplificar silêncio puro)
    peak = float(np.max(np.abs(mono)))
    if 0.008 < peak < 0.70:
        gain = min(0.85 / peak, 8.0)
        mono = np.clip(mono * gain, -1.0, 1.0)

    filtered = np.convolve(mono, _LOWPASS_KERNEL, mode="same")
    audio_16k = filtered[::3].astype(np.float32, copy=False)

    # Padding de 160 ms de silêncio nas bordas ajuda o Whisper a não cortar a 1ª/última sílaba
    edge_pad = np.zeros(WHISPER_SAMPLE_RATE // 6, dtype=np.float32)
    return np.ascontiguousarray(np.concatenate([edge_pad, audio_16k, edge_pad]), dtype=np.float32)


def float16k_to_wav_bytes(audio_16k: np.ndarray) -> bytes:
    """Empacota áudio float32 mono 16 kHz em WAV PCM 16-bit totalmente em memória (zero disco)."""
    clipped = np.clip(audio_16k, -1.0, 1.0)
    pcm_i16 = (clipped * 32767.0).astype(np.int16)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(WHISPER_SAMPLE_RATE)
        wf.writeframes(pcm_i16.tobytes())
    return buf.getvalue()


def is_phantom_transcription(text: str) -> bool:
    """Filtra transcrições vazias, tags de ruído ([BLANK_AUDIO], (música)) ou alucinações conhecidas."""
    cleaned = text.strip()
    if not cleaned:
        return True

    # Descarta marcações puras do whisper.cpp como [BLANK_AUDIO], [Música], (risos)
    if _BRACKET_NOISE_RE.match(cleaned):
        return True

    normalized = _NON_WORD_RE.sub("", cleaned.lower()).strip()
    if not normalized or len(normalized) < 2:
        return True

    if normalized in _PHANTOM_PHRASES:
        return True

    if normalized.startswith("legendas pela comunidade") or normalized.startswith("obrigado por assistir"):
        return True

    return False


@dataclass
class TranscriptionResult:
    text: str
    language: str
    language_probability: float
    duration_sec: float
    latency_ms: float


class LocalWhisperEngine:
    """
    Motor híbrido de Whisper local:
    - Backend 'vulkan' (whisper.cpp / whisper-server via HTTP): aceleração Vulkan para AMD RX 580 / NVIDIA / CPU AVX2 no Docker.
    - Backend 'faster-whisper': aceleração CUDA (NVIDIA) ou CPU int8 direto no processo Python.
    - Backend 'auto': prioriza WHISPER_SERVER_URL (Vulkan) se configurado e saudável; caso contrário usa faster-whisper.
    """

    def __init__(self) -> None:
        self._model: Optional[WhisperModel] = None
        self._lock = threading.Lock()
        self._loaded_signature: Optional[tuple] = None

        self.active_backend: str = ""
        self.active_model_name: str = ""
        self.active_device: str = ""
        self.active_compute_type: str = ""
        self.active_server_url: str = ""
        self.last_latency_ms: float = 0.0
        self.total_transcriptions: int = 0

    def _read_config(self) -> dict:
        backend = os.getenv("WHISPER_BACKEND", "auto").strip().lower() or "auto"
        server_url = os.getenv("WHISPER_SERVER_URL", "").strip().rstrip("/")
        model_name = os.getenv("WHISPER_MODEL", "large-v3-turbo").strip() or "large-v3-turbo"
        device = os.getenv("WHISPER_DEVICE", "auto").strip().lower() or "auto"
        compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "auto").strip().lower() or "auto"
        language = os.getenv("WHISPER_LANGUAGE", "pt").strip().lower() or "pt"
        initial_prompt = os.getenv("WHISPER_INITIAL_PROMPT", "").strip()
        try:
            beam_size = max(1, min(10, int(os.getenv("WHISPER_BEAM_SIZE", "5").strip())))
        except ValueError:
            beam_size = 5
        try:
            cpu_threads = max(1, min(16, int(os.getenv("WHISPER_CPU_THREADS", "6").strip())))
        except ValueError:
            cpu_threads = max(2, min(6, (os.cpu_count() or 4)))

        return {
            "backend": backend,
            "server_url": server_url,
            "model_name": model_name,
            "device": device,
            "compute_type": compute_type,
            "language": language,
            "initial_prompt": initial_prompt,
            "beam_size": beam_size,
            "cpu_threads": cpu_threads,
        }

    def _resolve_initial_prompt(self, lang: str, custom_prompt: str) -> str:
        if custom_prompt:
            return custom_prompt
        if lang == "pt":
            return DEFAULT_PT_PROMPT
        return ""

    def _cuda_available(self) -> bool:
        if ctranslate2 is None:
            return False
        try:
            return ctranslate2.get_cuda_device_count() > 0
        except Exception:
            return False

    def _check_vulkan_server(self, server_url: str, retries: int = 3) -> tuple[bool, str]:
        if not server_url:
            return False, "WHISPER_SERVER_URL não configurado"

        health_url = f"{server_url}/health"
        last_err = ""
        for attempt in range(retries):
            try:
                with httpx.Client(timeout=4.0) as client:
                    resp = client.get(health_url)
                    if resp.status_code == 200:
                        return True, "ok"
                    last_err = f"HTTP {resp.status_code}"
            except Exception as exc:
                last_err = str(exc)
            if attempt < retries - 1:
                time.sleep(0.8)
        return False, last_err

    def _resolve_faster_whisper_candidates(self, device: str, compute_type: str) -> list[tuple[str, str]]:
        if device == "cuda":
            ct = "float16" if compute_type == "auto" else compute_type
            return [("cuda", ct), ("cpu", "int8")]
        if device == "cpu":
            ct = "int8" if compute_type == "auto" else compute_type
            return [("cpu", ct)]

        candidates: list[tuple[str, str]] = []
        if self._cuda_available():
            cuda_ct = "float16" if compute_type == "auto" else compute_type
            candidates.append(("cuda", cuda_ct))
        cpu_ct = "int8" if compute_type == "auto" else compute_type
        candidates.append(("cpu", cpu_ct))
        return candidates

    def _load_faster_whisper_locked(self, cfg: dict) -> tuple[str, str, str]:
        if not HAS_FASTER_WHISPER:
            raise RuntimeError(
                "A biblioteca 'faster-whisper' não está instalada e o servidor Vulkan não está disponível."
            )

        model_name = cfg["model_name"]
        device_pref = cfg["device"]
        compute_pref = cfg["compute_type"]
        cpu_threads = cfg["cpu_threads"]

        self._model = None
        last_err: Optional[Exception] = None
        candidates = self._resolve_faster_whisper_candidates(device_pref, compute_pref)

        for cand_device, cand_compute in candidates:
            try:
                t0 = time.perf_counter()
                print(
                    f"🧠 Carregando faster-whisper local: modelo='{model_name}' "
                    f"device='{cand_device}' compute='{cand_compute}'..."
                )
                kwargs = {
                    "device": cand_device,
                    "compute_type": cand_compute,
                }
                if cand_device == "cpu":
                    kwargs["cpu_threads"] = cpu_threads

                model = WhisperModel(model_name, **kwargs)

                # Warmup rápido de 0.5s para inicializar kernels CUDA/cuDNN antes da 1ª fala
                warmup_audio = np.zeros(WHISPER_SAMPLE_RATE // 2, dtype=np.float32)
                segs, _ = model.transcribe(
                    warmup_audio,
                    language="pt",
                    beam_size=1,
                    vad_filter=False,
                    condition_on_previous_text=False,
                )
                list(segs)

                elapsed = time.perf_counter() - t0
                self._model = model
                self.active_backend = "faster-whisper"
                self.active_model_name = model_name
                self.active_device = cand_device
                self.active_compute_type = cand_compute
                self.active_server_url = ""
                print(
                    f"✅ faster-whisper pronto em {elapsed:.2f}s "
                    f"({model_name} | {cand_device.upper()} | {cand_compute})"
                )
                return self.active_model_name, self.active_device, self.active_compute_type
            except Exception as exc:
                last_err = exc
                log.warning(
                    "Falha ao inicializar faster-whisper em %s/%s (%s); tentando fallback...",
                    cand_device,
                    cand_compute,
                    exc,
                )

        raise RuntimeError(f"Não foi possível carregar o faster-whisper '{model_name}': {last_err}")

    def ensure_loaded(self) -> tuple[str, str, str]:
        """Garante que o backend ativo (whisper.cpp Vulkan ou faster-whisper) esteja pronto."""
        cfg = self._read_config()
        backend_pref = cfg["backend"]
        server_url = cfg["server_url"]
        desired_sig = (
            backend_pref,
            server_url,
            cfg["model_name"],
            cfg["device"],
            cfg["compute_type"],
        )

        with self._lock:
            if self._loaded_signature == desired_sig and self.active_backend:
                if self.active_backend == "whisper.cpp (Vulkan)":
                    ok, _ = self._check_vulkan_server(self.active_server_url, retries=1)
                    if ok:
                        return self.active_model_name, self.active_device, self.active_compute_type
                elif self._model is not None:
                    return self.active_model_name, self.active_device, self.active_compute_type

            wants_vulkan = backend_pref in ("vulkan", "whisper.cpp", "server")
            auto_with_server = backend_pref == "auto" and bool(server_url)

            if wants_vulkan or auto_with_server:
                target_url = server_url or "http://whisper:8080"
                ok, reason = self._check_vulkan_server(target_url, retries=3)
                if ok:
                    self._model = None
                    self.active_backend = "whisper.cpp (Vulkan)"
                    self.active_model_name = cfg["model_name"]
                    self.active_device = "vulkan"
                    self.active_compute_type = "ggml"
                    self.active_server_url = target_url
                    self._loaded_signature = desired_sig
                    print(
                        f"✅ Conectado ao servidor whisper.cpp Vulkan em {target_url} "
                        f"(modelo='{cfg['model_name']}')"
                    )
                    return self.active_model_name, self.active_device, self.active_compute_type

                if wants_vulkan:
                    raise RuntimeError(
                        f"Servidor whisper.cpp (Vulkan) indisponível em '{target_url}' ({reason}). "
                        f"Se acabou de subir o Docker, aguarde o download inicial do modelo ggml-{cfg['model_name']}.bin."
                    )

                log.warning(
                    "Servidor Vulkan em '%s' indisponível (%s); usando fallback faster-whisper local.",
                    target_url,
                    reason,
                )

            result = self._load_faster_whisper_locked(cfg)
            self._loaded_signature = desired_sig
            return result

    def transcribe_pcm(
        self,
        pcm_bytes: bytes,
        language_override: Optional[str] = None,
    ) -> Optional[TranscriptionResult]:
        """Transcreve um bloco PCM 48 kHz estéreo int16 vindo do Discord."""
        audio_16k = pcm48k_stereo_to_float16k_mono(pcm_bytes)
        if audio_16k.size < WHISPER_SAMPLE_RATE // 5:  # < 0.2s
            return None

        return self.transcribe_float16k(audio_16k, language_override=language_override)

    def _transcribe_via_vulkan_server(
        self,
        audio_16k: np.ndarray,
        lang: str,
        initial_prompt: str = "",
    ) -> Optional[TranscriptionResult]:
        wav_bytes = float16k_to_wav_bytes(audio_16k)
        inference_url = f"{self.active_server_url}/inference"
        whisper_lang = "auto" if lang in ("", "auto") else lang

        form_data = {
            "language": whisper_lang,
            "temperature": "0.0",
            "temperature_inc": "0.2",
            "response_format": "verbose_json",
        }
        if initial_prompt:
            form_data["prompt"] = initial_prompt

        t0 = time.perf_counter()
        with httpx.Client(timeout=45.0) as client:
            resp = client.post(
                inference_url,
                files={"file": ("audio.wav", wav_bytes, "audio/wav")},
                data=form_data,
            )
            resp.raise_for_status()
            payload = resp.json()

        latency_ms = (time.perf_counter() - t0) * 1000.0

        parts: list[str] = []
        segments = payload.get("segments")
        if isinstance(segments, list) and segments:
            for seg in segments:
                if not isinstance(seg, dict):
                    continue
                if float(seg.get("no_speech_prob", 0.0) or 0.0) > 0.78:
                    continue
                seg_text = str(seg.get("text", "")).strip()
                if not seg_text or is_phantom_transcription(seg_text):
                    continue
                parts.append(seg_text)
        else:
            raw_text = str(payload.get("text", "")).strip()
            if raw_text and not is_phantom_transcription(raw_text):
                parts.append(raw_text)

        full_text = _SPACES_RE.sub(" ", " ".join(parts)).strip()
        if is_phantom_transcription(full_text):
            return None

        self.last_latency_ms = latency_ms
        self.total_transcriptions += 1

        return TranscriptionResult(
            text=full_text,
            language=str(payload.get("language") or whisper_lang or "pt"),
            language_probability=1.0,
            duration_sec=float(audio_16k.size) / float(WHISPER_SAMPLE_RATE),
            latency_ms=latency_ms,
        )

    def _transcribe_via_faster_whisper(
        self,
        audio_16k: np.ndarray,
        lang: str,
        beam_size: int,
        initial_prompt: str = "",
    ) -> Optional[TranscriptionResult]:
        whisper_lang = None if lang in ("", "auto") else lang

        t0 = time.perf_counter()
        with self._lock:
            if self._model is None:
                return None

            segments_gen, info = self._model.transcribe(
                audio_16k,
                language=whisper_lang,
                beam_size=beam_size,
                initial_prompt=initial_prompt or None,
                vad_filter=True,
                vad_parameters={
                    "threshold": 0.42,
                    "min_speech_duration_ms": 200,
                    "min_silence_duration_ms": 500,
                    "speech_pad_ms": 250,
                },
                condition_on_previous_text=False,
                no_speech_threshold=0.6,
                log_prob_threshold=-1.0,
                compression_ratio_threshold=2.2,
                temperature=[0.0, 0.2],
            )

            parts: list[str] = []
            for seg in segments_gen:
                if getattr(seg, "no_speech_prob", 0.0) > 0.78:
                    continue
                seg_text = (seg.text or "").strip()
                if not seg_text or is_phantom_transcription(seg_text):
                    continue
                parts.append(seg_text)

        latency_ms = (time.perf_counter() - t0) * 1000.0
        full_text = _SPACES_RE.sub(" ", " ".join(parts)).strip()

        if is_phantom_transcription(full_text):
            return None

        self.last_latency_ms = latency_ms
        self.total_transcriptions += 1

        return TranscriptionResult(
            text=full_text,
            language=getattr(info, "language", whisper_lang or "pt"),
            language_probability=float(getattr(info, "language_probability", 1.0)),
            duration_sec=float(audio_16k.size) / float(WHISPER_SAMPLE_RATE),
            latency_ms=latency_ms,
        )

    def transcribe_float16k(
        self,
        audio_16k: np.ndarray,
        language_override: Optional[str] = None,
    ) -> Optional[TranscriptionResult]:
        """Transcreve um array float32 mono 16 kHz usando o backend ativo (Vulkan ou faster-whisper)."""
        self.ensure_loaded()
        cfg = self._read_config()
        lang = (language_override or cfg["language"]).strip().lower()
        prompt = self._resolve_initial_prompt(lang, cfg["initial_prompt"])

        if self.active_backend == "whisper.cpp (Vulkan)" and self.active_server_url:
            return self._transcribe_via_vulkan_server(audio_16k, lang, initial_prompt=prompt)

        return self._transcribe_via_faster_whisper(audio_16k, lang, cfg["beam_size"], initial_prompt=prompt)

    def get_status(self) -> dict:
        cfg = self._read_config()
        vulkan_url = self.active_server_url or cfg["server_url"]
        return {
            "loaded": bool(self.active_backend),
            "backend": self.active_backend or cfg["backend"],
            "model_name": self.active_model_name or cfg["model_name"],
            "device": self.active_device or cfg["device"],
            "compute_type": self.active_compute_type or cfg["compute_type"],
            "server_url": vulkan_url,
            "language": cfg["language"],
            "beam_size": cfg["beam_size"],
            "cuda_available": self._cuda_available(),
            "last_latency_ms": round(self.last_latency_ms, 1),
            "total_transcriptions": self.total_transcriptions,
        }
