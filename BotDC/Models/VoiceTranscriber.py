import asyncio
import datetime
import io
import logging
import os
import threading
import time
import zipfile
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

try:
    from zoneinfo import ZoneInfo

    BRASILIA_TZ: datetime.tzinfo = ZoneInfo("America/Sao_Paulo")
except Exception:
    BRASILIA_TZ = datetime.timezone(datetime.timedelta(hours=-3))

import discord
from discord.ext import voice_recv

from .VoiceManager import DaveVoiceRecvClient, VoiceManager
from .WhisperTranscriber import (
    DISCORD_CHANNELS,
    DISCORD_SAMPLE_RATE,
    DISCORD_SAMPLE_WIDTH,
    LocalWhisperEngine,
    compute_pcm_rms,
)

log = logging.getLogger("BotDC.VoiceTranscriber")

BYTES_PER_SECOND = DISCORD_SAMPLE_RATE * DISCORD_CHANNELS * DISCORD_SAMPLE_WIDTH  # 192000 bytes/s
DEFAULT_SAFE_UPLOAD_BYTES = 8 * 1024 * 1024  # 8 MB (margem segura abaixo do limite padrão de 10 MB do Discord)

LANGUAGE_OPTIONS = [
    ("pt", "Português (pt)", "🇧🇷"),
    ("en", "Inglês (en)", "🇺🇸"),
    ("es", "Espanhol (es)", "🇪🇸"),
    ("auto", "Detectar automaticamente (auto)", "🌐"),
]


def _env_float(name: str, default: float, min_val: float, max_val: float) -> float:
    try:
        val = float(os.getenv(name, str(default)).strip())
        return max(min_val, min(max_val, val))
    except ValueError:
        return default


def _env_int(name: str, default: int, min_val: int, max_val: int) -> int:
    try:
        val = int(os.getenv(name, str(default)).strip())
        return max(min_val, min(max_val, val))
    except ValueError:
        return default


@dataclass
class UtteranceChunk:
    user_id: int
    member: Optional[discord.abc.User]
    pcm_bytes: bytes
    spoken_at: float


@dataclass
class TranscriptEntry:
    timestamp: float
    user_id: int
    display_name: str
    text: str
    latency_ms: float = 0.0

    def format_txt_line(self) -> str:
        dt = datetime.datetime.fromtimestamp(self.timestamp, tz=BRASILIA_TZ).strftime("%H:%M:%S")
        return f"[{dt}] {self.display_name}: {self.text}"

    def format_discord_line(self) -> str:
        dt = datetime.datetime.fromtimestamp(self.timestamp, tz=BRASILIA_TZ).strftime("%H:%M:%S")
        safe_name = discord.utils.escape_markdown(self.display_name)
        return f"`[{dt}]` **{safe_name}:** {self.text}"


@dataclass
class _UserAudioState:
    preroll: deque[bytes] = field(default_factory=lambda: deque(maxlen=20))
    buffer: bytearray = field(default_factory=bytearray)
    speaking: bool = False
    speech_frames: int = 0
    last_speech_time: float = 0.0
    utterance_start: float = 0.0
    member: Optional[discord.abc.User] = None


class TranscriptionAudioSink(voice_recv.AudioSink):
    """Sink por usuário que segmenta falas em tempo real usando gate RMS + pré-buffer + detecção de silêncio."""

    def __init__(
        self,
        *,
        bot_user_id: Optional[int],
        on_utterance: Callable[[UtteranceChunk], None],
        ignore_bots: bool = True,
    ) -> None:
        super().__init__()
        self.bot_user_id = bot_user_id
        self._on_utterance = on_utterance
        self.ignore_bots = ignore_bots

        self.rms_threshold: float = _env_float("WHISPER_RMS_THRESHOLD", 120.0, 30.0, 5000.0)
        self.silence_sec: float = _env_int("WHISPER_SILENCE_MS", 1150, 300, 4000) / 1000.0
        self.min_speech_sec: float = _env_int("WHISPER_MIN_SPEECH_MS", 450, 200, 3000) / 1000.0
        self.max_utterance_sec: float = _env_float("WHISPER_MAX_UTTERANCE_SEC", 24.0, 5.0, 29.0)
        self.min_active_frames: int = 5  # ~100ms acima do gate de ruído

        self._lock = threading.Lock()
        self._users: dict[int, _UserAudioState] = {}
        self._closed = False

    def wants_opus(self) -> bool:
        return False

    def _seal_state_locked(self, user_id: int, state: _UserAudioState) -> Optional[UtteranceChunk]:
        if not state.buffer:
            state.speaking = False
            state.speech_frames = 0
            return None

        raw_pcm = bytes(state.buffer)
        active_frames = state.speech_frames

        state.buffer.clear()
        state.speaking = False
        state.speech_frames = 0
        state.utterance_start = 0.0

        duration_sec = len(raw_pcm) / float(BYTES_PER_SECOND)
        if duration_sec < self.min_speech_sec or active_frames < self.min_active_frames:
            return None

        return UtteranceChunk(
            user_id=user_id,
            member=state.member,
            pcm_bytes=raw_pcm,
            spoken_at=time.time(),
        )

    def write(self, user: Optional[discord.abc.User], data: voice_recv.VoiceData) -> None:
        if self._closed:
            return

        pcm = data.pcm
        if not pcm:
            return

        user_id = getattr(user, "id", None)
        if user_id is None and self.voice_client is not None:
            user_id = self.voice_client._get_id_from_ssrc(data.packet.ssrc)
        if user_id is None:
            return

        if self.bot_user_id and user_id == self.bot_user_id:
            return
        if self.ignore_bots and getattr(user, "bot", False):
            return

        rms = compute_pcm_rms(pcm)
        now = time.monotonic()
        chunk_to_emit: Optional[UtteranceChunk] = None

        with self._lock:
            state = self._users.get(user_id)
            if state is None:
                state = _UserAudioState()
                self._users[user_id] = state

            if user is not None:
                state.member = user

            if rms >= self.rms_threshold:
                if not state.speaking:
                    state.speaking = True
                    state.utterance_start = now
                    state.speech_frames = 0
                    while state.preroll:
                        state.buffer.extend(state.preroll.popleft())
                state.buffer.extend(pcm)
                state.speech_frames += 1
                state.last_speech_time = now
            else:
                if state.speaking:
                    state.buffer.extend(pcm)
                else:
                    state.preroll.append(pcm)

            if state.speaking and (now - state.utterance_start) >= self.max_utterance_sec:
                chunk_to_emit = self._seal_state_locked(user_id, state)

        if chunk_to_emit is not None:
            self._on_utterance(chunk_to_emit)

    def collect_timed_out(self, *, force_all: bool = False) -> list[UtteranceChunk]:
        """Retorna falas finalizadas por silêncio (ou força o flush de todos os usuários)."""
        now = time.monotonic()
        ready: list[UtteranceChunk] = []

        with self._lock:
            for user_id, state in list(self._users.items()):
                if not state.speaking:
                    continue
                if force_all or (now - state.last_speech_time) >= self.silence_sec:
                    chunk = self._seal_state_locked(user_id, state)
                    if chunk is not None:
                        ready.append(chunk)
                elif len(state.buffer) >= int(BYTES_PER_SECOND * self.max_utterance_sec):
                    chunk = self._seal_state_locked(user_id, state)
                    if chunk is not None:
                        ready.append(chunk)

        return ready

    def flush_user(self, user_id: int) -> Optional[UtteranceChunk]:
        with self._lock:
            state = self._users.pop(user_id, None)
            if state is None or not state.speaking:
                return None
            return self._seal_state_locked(user_id, state)

    def cleanup(self) -> None:
        self._closed = True
        with self._lock:
            self._users.clear()


class TranscriptionSession:
    """Gerencia uma sessão silenciosa de transcrição em memória (sem spammar o canal de texto)."""

    def __init__(
        self,
        *,
        bot: discord.Client,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel,
        engine: LocalWhisperEngine,
        language: Optional[str] = None,
        ignore_bots: bool = True,
    ) -> None:
        self.bot = bot
        self.guild = guild
        self.voice_channel = voice_channel
        self.engine = engine
        self.language = language or os.getenv("WHISPER_LANGUAGE", "pt").strip().lower() or "pt"
        self.ignore_bots = ignore_bots

        self.started_at: float = time.time()
        self.ended_at: Optional[float] = None
        self.active: bool = False
        self.history: list[TranscriptEntry] = []
        self.speakers_seen: set[int] = set()

        self._loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        self._audio_queue: asyncio.Queue[Optional[UtteranceChunk]] = asyncio.Queue(maxsize=64)
        self._name_cache: dict[int, str] = {}

        self._sink: Optional[TranscriptionAudioSink] = None
        self._tasks: list[asyncio.Task] = []
        self._empty_task: Optional[asyncio.Task] = None

    def _enqueue_from_thread(self, chunk: UtteranceChunk) -> None:
        if not self.active:
            return
        try:
            self._loop.call_soon_threadsafe(self._push_audio_chunk, chunk)
        except RuntimeError:
            pass

    def _push_audio_chunk(self, chunk: UtteranceChunk) -> None:
        if not self.active:
            return
        if self._audio_queue.full():
            try:
                self._audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._audio_queue.put_nowait(chunk)
        except asyncio.QueueFull:
            pass

    async def start(self, vc: DaveVoiceRecvClient) -> None:
        self.active = True
        self.ended_at = None
        bot_uid = self.bot.user.id if self.bot.user else None
        self._sink = TranscriptionAudioSink(
            bot_user_id=bot_uid,
            on_utterance=self._enqueue_from_thread,
            ignore_bots=self.ignore_bots,
        )

        vc.listen(self._sink)

        self._tasks = [
            asyncio.create_task(self._silence_ticker_loop(), name=f"tx-silence-{self.guild.id}"),
            asyncio.create_task(self._whisper_worker_loop(), name=f"tx-whisper-{self.guild.id}"),
        ]

    async def stop(self, vc: Optional[discord.VoiceProtocol] = None) -> None:
        if not self.active:
            return
        self.active = False
        self.ended_at = time.time()

        if self._empty_task and not self._empty_task.done():
            self._empty_task.cancel()
            self._empty_task = None

        # Faz flush das últimas palavras antes de encerrar o sink
        if self._sink is not None:
            remaining = self._sink.collect_timed_out(force_all=True)
            for chunk in remaining:
                try:
                    self._audio_queue.put_nowait(chunk)
                except asyncio.QueueFull:
                    break

        if vc is not None and hasattr(vc, "is_listening") and vc.is_listening():
            try:
                vc.stop_listening()
            except Exception as exc:
                log.debug("Aviso ao encerrar escuta de voz: %s", exc)

        # Garante inserção do sentinela de parada mesmo se a fila estiver cheia
        if self._audio_queue.full():
            try:
                self._audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._audio_queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

        for task in self._tasks:
            if task.get_name().startswith("tx-silence-"):
                task.cancel()

        pending_workers = [t for t in self._tasks if not t.get_name().startswith("tx-silence-")]
        if pending_workers:
            _, pending = await asyncio.wait(pending_workers, timeout=4.0)
            for t in pending:
                t.cancel()
        self._tasks.clear()

        if self._sink is not None:
            self._sink.cleanup()
            self._sink = None

    def flush_departing_user(self, user_id: int) -> None:
        if not self.active or self._sink is None:
            return
        chunk = self._sink.flush_user(user_id)
        if chunk is not None:
            self._push_audio_chunk(chunk)

    async def _resolve_display_name(self, user_id: int, member: Optional[discord.abc.User]) -> str:
        if member is not None:
            name = getattr(member, "display_name", None) or getattr(member, "name", None)
            if name:
                self._name_cache[user_id] = name
                return name

        if user_id in self._name_cache:
            return self._name_cache[user_id]

        if self.voice_channel:
            for m in self.voice_channel.members:
                if m.id == user_id:
                    self._name_cache[user_id] = m.display_name
                    return m.display_name

        m_cached = self.guild.get_member(user_id)
        if m_cached is not None:
            self._name_cache[user_id] = m_cached.display_name
            return m_cached.display_name

        u_cached = self.bot.get_user(user_id)
        if u_cached is not None:
            name = u_cached.display_name or u_cached.name
            self._name_cache[user_id] = name
            return name

        try:
            fetched = await self.guild.fetch_member(user_id)
            if fetched is not None:
                self._name_cache[user_id] = fetched.display_name
                return fetched.display_name
        except Exception:
            pass

        fallback = f"Usuário {user_id}"
        self._name_cache[user_id] = fallback
        return fallback

    async def _silence_ticker_loop(self) -> None:
        try:
            while self.active:
                await asyncio.sleep(0.15)
                if self._sink is None:
                    continue
                ready_chunks = self._sink.collect_timed_out(force_all=False)
                for chunk in ready_chunks:
                    self._push_audio_chunk(chunk)
        except asyncio.CancelledError:
            pass

    async def _whisper_worker_loop(self) -> None:
        try:
            while True:
                chunk = await self._audio_queue.get()
                if chunk is None:
                    break

                try:
                    result = await asyncio.to_thread(
                        self.engine.transcribe_pcm,
                        chunk.pcm_bytes,
                        self.language,
                    )
                    if result is None or not result.text:
                        continue

                    display_name = await self._resolve_display_name(chunk.user_id, chunk.member)
                    entry = TranscriptEntry(
                        timestamp=chunk.spoken_at,
                        user_id=chunk.user_id,
                        display_name=display_name,
                        text=result.text,
                        latency_ms=result.latency_ms,
                    )
                    self.history.append(entry)
                    self.speakers_seen.add(chunk.user_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.exception("Erro ao transcrever fala do usuário %s: %s", chunk.user_id, exc)
        except asyncio.CancelledError:
            pass

    def build_txt_payload(self) -> tuple[str, bytes]:
        started_brt = datetime.datetime.fromtimestamp(self.started_at, tz=BRASILIA_TZ)
        dt_str = started_brt.strftime("%Y-%m-%d_%H-%M")
        safe_ch = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in self.voice_channel.name)[:30]
        base_name = f"transcricao_{safe_ch}_{dt_str}"

        header = [
            f"Transcrição da call: {self.voice_channel.name} ({self.guild.name})",
            f"Início (Brasília): {started_brt.strftime('%d/%m/%Y %H:%M:%S')}",
            f"Duração: {self.elapsed_str()}",
            f"Total de falas: {len(self.history)} | Participantes: {len(self.speakers_seen)}",
            "=" * 60,
            "",
        ]
        lines = [entry.format_txt_line() for entry in self.history]
        if not lines:
            lines = ["(Nenhuma fala captada até o momento.)"]

        payload = "\n".join(header + lines).encode("utf-8")
        return base_name, payload

    def export_files(self, max_bytes: int = DEFAULT_SAFE_UPLOAD_BYTES) -> list[tuple[str, bytes]]:
        """
        Exportação à prova de estouro do limite de upload do Discord:
        1) Envia .txt direto se couber no limite (cobre ~90+ horas de conversa contínua em 8 MB!).
        2) Compacta em .zip se passar do limite (~3,5x menor).
        3) Se até o .zip exceder o limite, divide em múltiplos .txt numerados.
        """
        base_name, raw_txt = self.build_txt_payload()
        safe_limit = max(64 * 1024, max_bytes)

        if len(raw_txt) <= safe_limit:
            return [(f"{base_name}.txt", raw_txt)]

        # Tenta compactar em ZIP (DEFLATE)
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            zf.writestr(f"{base_name}.txt", raw_txt)
        zip_bytes = zip_buf.getvalue()

        if len(zip_bytes) <= safe_limit:
            return [(f"{base_name}.zip", zip_bytes)]

        # Caso extremo: divide em múltiplos arquivos .txt respeitando quebras de linha
        lines = raw_txt.decode("utf-8").splitlines(keepends=True)
        parts: list[tuple[str, bytes]] = []
        current_buf = bytearray()
        part_idx = 1

        for line in lines:
            line_bytes = line.encode("utf-8")
            if current_buf and len(current_buf) + len(line_bytes) > safe_limit:
                parts.append((f"{base_name}_parte_{part_idx:02d}.txt", bytes(current_buf)))
                part_idx += 1
                current_buf = bytearray()
            current_buf.extend(line_bytes)

        if current_buf:
            parts.append((f"{base_name}_parte_{part_idx:02d}.txt", bytes(current_buf)))

        return parts

    def format_recent_lines(self, max_entries: int = 20, max_chars: int = 3800) -> str:
        if not self.history:
            return "*(Nenhuma fala captada ainda.)*"

        selected = self.history[-max_entries:]
        lines = [entry.format_discord_line() for entry in selected]
        joined = "\n".join(lines)
        while len(joined) > max_chars and len(lines) > 1:
            lines.pop(0)
            joined = "\n".join(lines)
        return joined[:max_chars]

    def estimate_size_str(self) -> str:
        if not self.history:
            return "0 KB"
        total_bytes = sum(len(e.format_txt_line().encode("utf-8")) + 1 for e in self.history) + 220
        if total_bytes >= 1024 * 1024:
            return f"{total_bytes / (1024 * 1024):.2f} MB"
        return f"{max(1, round(total_bytes / 1024, 1))} KB"

    def get_chunked_transcript_blocks(self, max_chars_per_block: int = 8000) -> list[str]:
        """Divide toda a transcrição em blocos coesos para resumo hierárquico de calls longas (2–3h+)."""
        blocks: list[str] = []
        current: list[str] = []
        current_len = 0

        for e in self.history:
            line = f"{e.display_name}: {e.text}"
            if current and current_len + len(line) + 1 > max_chars_per_block:
                blocks.append("\n".join(current))
                current = [line]
                current_len = len(line)
            else:
                current.append(line)
                current_len += len(line) + 1

        if current:
            blocks.append("\n".join(current))
        return blocks

    def elapsed_str(self) -> str:
        end_ts = time.time() if self.active or self.ended_at is None else self.ended_at
        secs = int(max(0, end_ts - self.started_at))
        mins, rem = divmod(secs, 60)
        hrs, mins = divmod(mins, 60)
        if hrs > 0:
            return f"{hrs}h {mins:02d}m {rem:02d}s"
        return f"{mins}m {rem:02d}s"


class _LanguageSelect(discord.ui.Select):
    def __init__(self, current_lang: str) -> None:
        options = [
            discord.SelectOption(
                label=label,
                value=code,
                emoji=emoji,
                default=(code == current_lang),
            )
            for code, label, emoji in LANGUAGE_OPTIONS
        ]
        super().__init__(
            placeholder="🌐 Selecione o idioma da transcrição...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        view: TranscriberPanelView = self.view  # type: ignore[assignment]
        chosen = self.values[0]
        view.manager.set_guild_language(view.guild_id, chosen)

        session = view.manager.get_session(view.guild_id)
        if session is not None:
            session.language = chosen

        view.sync_state()
        embed = view.manager.build_panel_embed(interaction.guild)
        await interaction.response.edit_message(embed=embed, view=view)


class TranscriberPanelView(discord.ui.View):
    """Painel único unificado com todos os controles da transcrição de voz."""

    def __init__(self, manager: "VoiceTranscriberManager", guild_id: int) -> None:
        super().__init__(timeout=None)
        self.manager = manager
        self.guild_id = guild_id

        self.lang_select = _LanguageSelect(manager.get_guild_language(guild_id))
        self.add_item(self.lang_select)
        self.sync_state()

    def sync_state(self) -> None:
        active_session = self.manager.get_session(self.guild_id)
        latest_session = self.manager.get_latest_session(self.guild_id)
        is_running = active_session is not None
        has_data = bool(latest_session and latest_session.history)

        current_lang = self.manager.get_guild_language(self.guild_id)
        for opt in self.lang_select.options:
            opt.default = (opt.value == current_lang)

        self.btn_start.disabled = is_running
        self.btn_stop.disabled = not is_running
        self.btn_recent.disabled = not has_data
        self.btn_export.disabled = not has_data
        self.btn_summary.disabled = not has_data

    async def _refresh_panel(self, interaction: discord.Interaction) -> None:
        self.sync_state()
        embed = self.manager.build_panel_embed(interaction.guild)
        if interaction.message is not None:
            try:
                await interaction.message.edit(embed=embed, view=self)
            except discord.DiscordException:
                pass

    @discord.ui.button(label="Iniciar", style=discord.ButtonStyle.success, emoji="🎙️", row=1)
    async def btn_start(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild:
            await interaction.response.send_message("Este painel só funciona dentro de um servidor.", ephemeral=True)
            return

        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(
                "Entre primeiro em um canal de voz para eu iniciar a transcrição! 🎙️",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        voice_ch = interaction.user.voice.channel
        lang = self.manager.get_guild_language(interaction.guild.id)

        ok, msg, _ = await self.manager.start_session(
            guild=interaction.guild,
            voice_channel=voice_ch,
            language=lang,
        )
        await self._refresh_panel(interaction)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="Parar", style=discord.ButtonStyle.danger, emoji="⏹", row=1)
    async def btn_stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        _, msg = await self.manager.stop_session(interaction.guild, disconnect=True)
        await self._refresh_panel(interaction)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="Atualizar", style=discord.ButtonStyle.secondary, emoji="🔄", row=1)
    async def btn_refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.sync_state()
        embed = self.manager.build_panel_embed(interaction.guild)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Ver Últimas", style=discord.ButtonStyle.secondary, emoji="💬", row=2)
    async def btn_recent(self, interaction: discord.Interaction, button: discord.ui.Button):
        session = self.manager.get_latest_session(self.guild_id)
        if not session or not session.history:
            await interaction.response.send_message("Ainda não há falas captadas para exibir.", ephemeral=True)
            return

        embed = discord.Embed(
            title=f"💬 Últimas Falas — {session.voice_channel.name}",
            description=session.format_recent_lines(max_entries=20),
            color=0x38BDF8,
        )
        embed.set_footer(
            text=f"Total gravado na sessão: {len(session.history)} fala(s) ({session.estimate_size_str()}) • Use Exportar para baixar tudo"
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Exportar .txt", style=discord.ButtonStyle.primary, emoji="📄", row=2)
    async def btn_export(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=False, thinking=True)

        guild_limit = getattr(interaction.guild, "filesize_limit", 10 * 1024 * 1024)
        safe_limit = min(max(1 * 1024 * 1024, guild_limit - 256 * 1024), 24 * 1024 * 1024)

        files_data = self.manager.export_session_files(self.guild_id, max_bytes=safe_limit)
        if not files_data:
            await interaction.followup.send("Não há transcrição disponível neste servidor para exportar.", ephemeral=True)
            return

        session = self.manager.get_latest_session(self.guild_id)
        total_lines = len(session.history) if session else 0
        total_kb = sum(len(data) for _, data in files_data) / 1024.0
        size_label = f"{total_kb / 1024:.2f} MB" if total_kb >= 1024 else f"{total_kb:.1f} KB"

        # Discord aceita até 10 anexos por mensagem
        for batch_start in range(0, len(files_data), 10):
            batch = files_data[batch_start : batch_start + 10]
            discord_files = [discord.File(io.BytesIO(data), filename=fname) for fname, data in batch]
            header = (
                f"📄 **Transcrição exportada** — `{total_lines}` fala(s) (`{size_label}`)"
                if batch_start == 0
                else f"📄 **Continuação da transcrição** (arquivos {batch_start + 1}–{batch_start + len(batch)}):"
            )
            await interaction.followup.send(content=header, files=discord_files)

    @discord.ui.button(label="Resumir Call", style=discord.ButtonStyle.primary, emoji="🧠", row=2)
    async def btn_summary(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=False, thinking=True)
        resumo = await self.manager.summarize_session(self.guild_id)
        if not resumo:
            await interaction.followup.send("Ainda não há falas suficientes captadas para gerar um resumo!", ephemeral=True)
            return

        session = self.manager.get_latest_session(self.guild_id)
        call_name = session.voice_channel.name if session else "Call"
        embed = discord.Embed(
            title=f"🧠 Resumo da Call — {call_name}",
            description=resumo[:4000],
            color=0x00E5FF,
        )
        if session:
            embed.set_footer(
                text=f"{len(session.history)} fala(s) • {len(session.speakers_seen)} participante(s) • Solicitado por {interaction.user.display_name}"
            )
        await interaction.followup.send(embed=embed)


class VoiceTranscriberManager:
    """Coordena sessões silenciosas de transcrição por servidor, Whisper local e ciclo de vida na call."""

    def __init__(
        self,
        bot: discord.Client,
        voice_manager: VoiceManager,
        summary_generator: Optional[Callable[[str], asyncio.Future]] = None,
    ) -> None:
        self.bot = bot
        self.voice_manager = voice_manager
        self.summary_generator = summary_generator
        self.engine = LocalWhisperEngine()

        self.sessions: dict[int, TranscriptionSession] = {}
        self.last_finished_sessions: dict[int, TranscriptionSession] = {}
        self.guild_languages: dict[int, str] = {}

    def get_guild_language(self, guild_id: int) -> str:
        default_lang = os.getenv("WHISPER_LANGUAGE", "pt").strip().lower() or "pt"
        return self.guild_languages.get(guild_id, default_lang)

    def set_guild_language(self, guild_id: int, language: str) -> None:
        self.guild_languages[guild_id] = language.strip().lower() or "pt"

    def get_session(self, guild_id: int) -> Optional[TranscriptionSession]:
        return self.sessions.get(guild_id)

    def get_latest_session(self, guild_id: int) -> Optional[TranscriptionSession]:
        return self.sessions.get(guild_id) or self.last_finished_sessions.get(guild_id)

    def build_panel_embed(self, guild: Optional[discord.Guild]) -> discord.Embed:
        guild_id = guild.id if guild else 0
        st = self.engine.get_status()
        active_session = self.get_session(guild_id)
        latest_session = self.get_latest_session(guild_id)
        lang_code = self.get_guild_language(guild_id).upper()

        if active_session is not None:
            title = "🎙️ Central de Transcrição — ATIVA (Modo Silencioso)"
            desc = (
                f"Ouvindo a call **{active_session.voice_channel.name}** silenciosamente em memória.\n"
                "Nenhuma fala é enviada no chat automaticamente — use **Ver Últimas**, **Exportar .txt** ou **Resumir Call** quando quiser."
            )
            color = 0x10B981
        else:
            title = "🎙️ Central de Transcrição — Pronta"
            desc = (
                "Entre em um canal de voz e clique em **Iniciar** para gravar e transcrever tudo silenciosamente em memória.\n"
                "Todas as opções de controle, leitura, exportação `.txt` e resumo com IA estão nos botões abaixo."
            )
            color = 0x5865F2

        embed = discord.Embed(title=title, description=desc, color=color)

        embed.add_field(
            name="⚙️ Motor Local",
            value=f"`{st['backend']}` • `{st['model_name']}`",
            inline=True,
        )
        embed.add_field(
            name="⚡ Hardware",
            value=f"`{str(st['device']).upper()}` (`{st['compute_type']}`)",
            inline=True,
        )
        embed.add_field(name="🌐 Idioma", value=f"`{lang_code}`", inline=True)

        if active_session is not None:
            lat = f"`{st['last_latency_ms']} ms`" if st["last_latency_ms"] else "`aguardando fala`"
            embed.add_field(
                name="📊 Sessão em Andamento",
                value=(
                    f"• **Call:** {active_session.voice_channel.name}\n"
                    f"• **Tempo ativo:** `{active_session.elapsed_str()}` | **Última latência:** {lat}\n"
                    f"• **Falas captadas:** `{len(active_session.history)}` ({len(active_session.speakers_seen)} participante(s)) | **Tamanho aprox.:** `{active_session.estimate_size_str()}`"
                ),
                inline=False,
            )
        elif latest_session is not None and latest_session.history:
            embed.add_field(
                name="🗂️ Última Sessão Salva em Memória",
                value=(
                    f"• **Call:** {latest_session.voice_channel.name} (`{latest_session.elapsed_str()}`)\n"
                    f"• **Falas captadas:** `{len(latest_session.history)}` ({len(latest_session.speakers_seen)} participante(s)) | **Tamanho aprox.:** `{latest_session.estimate_size_str()}`\n"
                    "• Disponível para **Ver Últimas**, **Exportar .txt** ou **Resumir Call**."
                ),
                inline=False,
            )
        else:
            embed.add_field(
                name="📊 Sessão",
                value="Nenhuma transcrição gravada ainda neste servidor.",
                inline=False,
            )

        embed.set_footer(text="Clique em 🔄 Atualizar para ver a contagem atual de falas • Áudio processado 100% localmente")
        return embed

    async def start_session(
        self,
        *,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel,
        language: Optional[str] = None,
        ignore_bots: bool = True,
    ) -> tuple[bool, str, Optional[TranscriptionSession]]:
        if guild.id in self.sessions:
            existing = self.sessions[guild.id]
            return (
                False,
                f"🎙️ Já existe uma transcrição ativa na call **{existing.voice_channel.name}**. Clique em **Parar** primeiro.",
                existing,
            )

        try:
            model_name, device, compute_type = await asyncio.to_thread(self.engine.ensure_loaded)
        except Exception as exc:
            return False, f"❌ Erro ao inicializar o Whisper local: `{exc}`", None

        vc, err = await self.voice_manager.ensure_connected(
            guild,
            voice_channel,
            for_transcription=True,
            allow_move_while_transcribing=True,
        )
        if err or vc is None:
            return False, f"❌ {err or 'Não foi possível entrar na call.'}", None

        if vc.is_listening():
            try:
                vc.stop_listening()
                await asyncio.sleep(0.2)
            except Exception:
                pass

        chosen_lang = (language or self.get_guild_language(guild.id)).strip().lower() or "pt"
        self.set_guild_language(guild.id, chosen_lang)

        session = TranscriptionSession(
            bot=self.bot,
            guild=guild,
            voice_channel=voice_channel,
            engine=self.engine,
            language=chosen_lang,
            ignore_bots=ignore_bots,
        )

        try:
            await session.start(vc)
        except Exception as exc:
            self.voice_manager.clear_transcribing(guild.id)
            return False, f"❌ Não foi possível iniciar a captura de voz: `{exc}`", None

        self.sessions[guild.id] = session
        self.voice_manager.mark_transcribing(guild.id, voice_channel.id)

        backend = self.engine.active_backend or "local"
        info_msg = (
            f"✅ Transcrição silenciosa iniciada em **{voice_channel.name}**!\n"
            f"• **Motor:** `{backend}` | **Modelo:** `{model_name}` (`{device.upper()}` / `{compute_type}`)\n"
            f"• **Idioma:** `{chosen_lang.upper()}` — nada será escrito no chat; use o painel para consultar, exportar ou resumir."
        )
        return True, info_msg, session

    async def stop_session(
        self,
        guild: Optional[discord.Guild],
        *,
        disconnect: bool = True,
        reason: Optional[str] = None,
    ) -> tuple[bool, str]:
        if guild is None:
            return False, "Este comando só funciona dentro de um servidor."

        session = self.sessions.pop(guild.id, None)
        self.voice_manager.clear_transcribing(guild.id)

        if session is None:
            return False, "Não há nenhuma transcrição ativa neste servidor."

        vc = guild.voice_client
        await session.stop(vc=vc)
        self.last_finished_sessions[guild.id] = session

        if disconnect and vc is not None:
            is_playing = hasattr(vc, "is_playing") and (vc.is_playing() or vc.is_paused())
            if not is_playing:
                await self.voice_manager.disconnect_if_idle(guild, force=True)

        extra = f" ({reason})" if reason else ""
        return (
            True,
            f"⏹ Transcrição encerrada em **{session.voice_channel.name}**{extra}.\n"
            f"• **Duração:** `{session.elapsed_str()}` | **Falas captadas:** `{len(session.history)}` "
            f"({session.estimate_size_str()}) | **Participantes:** `{len(session.speakers_seen)}`\n"
            f"💡 Os dados continuam salvos em memória — use **Ver Últimas**, **Exportar .txt** ou **Resumir Call** no painel.",
        )

    def export_session(self, guild_id: int) -> Optional[tuple[str, bytes]]:
        session = self.get_latest_session(guild_id)
        if session is None:
            return None
        base_name, raw = session.build_txt_payload()
        return f"{base_name}.txt", raw

    def export_session_files(
        self,
        guild_id: int,
        max_bytes: int = DEFAULT_SAFE_UPLOAD_BYTES,
    ) -> list[tuple[str, bytes]]:
        session = self.get_latest_session(guild_id)
        if session is None or not session.history:
            return []
        return session.export_files(max_bytes=max_bytes)

    async def summarize_session(self, guild_id: int) -> Optional[str]:
        session = self.get_latest_session(guild_id)
        if session is None or not session.history:
            return None

        blocks = session.get_chunked_transcript_blocks(max_chars_per_block=8000)
        if not blocks:
            return None

        if self.summary_generator is None:
            return blocks[-1][:3500]

        if len(blocks) == 1:
            prompt = (
                "Você recebeu a transcrição automática de uma chamada de voz no Discord. "
                "Faça um resumo claro, organizado em tópicos curtos em português do Brasil, destacando:\n"
                "1. Principais assuntos discutidos\n"
                "2. Decisões, combinados ou momentos marcantes\n"
                "Seja direto e fiel ao que foi dito:\n\n"
                f"{blocks[0]}"
            )
            return await self.summary_generator(prompt)

        # Call longa (ex.: 1h a 3h+): resumo hierárquico em blocos para não perder o início da conversa
        # Limita a 12 blocos (~96k chars de cada bloco se consolidado; para calls gigantes amostra blocos uniformemente)
        selected_blocks = blocks
        if len(blocks) > 12:
            step = len(blocks) / 12.0
            selected_blocks = [blocks[int(i * step)] for i in range(12)]

        partial_summaries: list[str] = []
        for idx, block in enumerate(selected_blocks, start=1):
            part_prompt = (
                f"Resuma brevemente em 3 a 5 tópicos curtos (português do Brasil) a parte {idx}/{len(selected_blocks)} "
                f"desta chamada de voz no Discord, preservando decisões, nomes e assuntos principais:\n\n{block}"
            )
            part_res = await self.summary_generator(part_prompt)
            partial_summaries.append(f"[Parte {idx}]\n{part_res}")

        combined = "\n\n".join(partial_summaries)[:10000]
        final_prompt = (
            "Abaixo estão os resumos parciais de uma chamada longa no Discord. "
            "Consolide tudo em um único resumo final limpo e bem estruturado em português do Brasil, destacando:\n"
            "1. Visão geral da call\n"
            "2. Principais assuntos debatidos\n"
            "3. Decisões, combinados ou momentos marcantes\n\n"
            f"{combined}"
        )
        return await self.summary_generator(final_prompt)

    async def handle_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild
        session = self.sessions.get(guild.id)
        if session is None:
            return

        if self.bot.user and member.id == self.bot.user.id:
            if after.channel is None:
                await self.stop_session(guild, disconnect=False, reason="bot desconectado da call")
                return

            if before.channel and after.channel and before.channel.id != after.channel.id:
                session.voice_channel = after.channel
                self.voice_manager.mark_transcribing(guild.id, after.channel.id)
                return

        if before.channel and before.channel.id == session.voice_channel.id:
            if after.channel is None or after.channel.id != session.voice_channel.id:
                session.flush_departing_user(member.id)

        humans = [m for m in session.voice_channel.members if not m.bot]
        if not humans:
            if session._empty_task is None or session._empty_task.done():
                session._empty_task = asyncio.create_task(self._auto_stop_when_empty(guild, session))
        else:
            if session._empty_task and not session._empty_task.done():
                session._empty_task.cancel()
                session._empty_task = None

    async def _auto_stop_when_empty(self, guild: discord.Guild, session: TranscriptionSession) -> None:
        try:
            await asyncio.sleep(15.0)
            if self.sessions.get(guild.id) is not session:
                return
            humans = [m for m in session.voice_channel.members if not m.bot]
            if not humans:
                await self.stop_session(
                    guild,
                    disconnect=True,
                    reason="todos os membros saíram da call",
                )
        except asyncio.CancelledError:
            pass
